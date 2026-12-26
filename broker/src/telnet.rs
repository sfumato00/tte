//! Stateful streaming Telnet IAC helpers for `mud-broker`.
//!
//! Two focused primitives are provided:
//! - [`MccpBlocker`]: blocks Telnet MCCP1/MCCP2/MCCP3 compression negotiation
//!   (options 85, 86, 87) across arbitrary TCP chunk boundaries while leaving
//!   every other byte (including `IAC GA`, `IAC WILL ECHO`, ANSI escapes, and
//!   multi-byte GB18030/UTF-8 text) untouched.
//! - [`TelnetStripper`]: strips Telnet IAC control/negotiation/subnegotiation
//!   sequences strictly before text decoding (`ReadyPatternMatcher` and
//!   non-`raw` `tap` streams) so control bytes like `IAC GA` (`0xFF 0xF9`,
//!   where `0xF9` is a valid GB18030 lead byte) never byte-shift decoded text.

/// Telnet Interpret As Command (`255`).
pub const IAC: u8 = 0xFF;
/// Telnet DONT (`254`).
pub const DONT: u8 = 0xFE;
/// Telnet DO (`253`).
pub const DO: u8 = 0xFD;
/// Telnet WONT (`252`).
pub const WONT: u8 = 0xFC;
/// Telnet WILL (`251`).
pub const WILL: u8 = 0xFB;
/// Telnet Subnegotiation Begin (`250`).
pub const SB: u8 = 0xFA;
/// Telnet Go Ahead (`249`).
pub const GA: u8 = 0xF9;
/// Telnet NOP (`241`).
pub const NOP: u8 = 0xF1;
/// Telnet Subnegotiation End (`240`).
pub const SE: u8 = 0xF0;
/// Telnet End of Record (`239`, RFC 885).
pub const EOR: u8 = 0xEF;
/// Telnet EOF (`236`, lowest standard 2-byte Telnet command).
const TELNET_CMD_MIN: u8 = 0xEC;

/// Telnet MCCP1 option (`85`).
pub const TELOPT_MCCP1: u8 = 85;
/// Telnet MCCP2 option (`86`).
pub const TELOPT_MCCP2: u8 = 86;
/// Telnet MCCP3 option (`87`).
pub const TELOPT_MCCP3: u8 = 87;

/// Returns `true` if `opt` is a Telnet MCCP compression option (85, 86, or 87).
#[inline]
pub fn is_mccp_option(opt: u8) -> bool {
    matches!(opt, TELOPT_MCCP1 | TELOPT_MCCP2 | TELOPT_MCCP3)
}

/// Output produced by [`MccpBlocker::filter_upstream`].
#[derive(Debug, Default, PartialEq, Eq)]
pub struct UpstreamFilterResult {
    /// Bytes to store in the ring buffer, feed into matchers/taps, and forward to clients.
    pub forward: Vec<u8>,
    /// Immediate `IAC DONT <opt>` replies the broker must write and flush back upstream.
    pub replies: Vec<u8>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
enum UpstreamState {
    #[default]
    Normal,
    /// Held 1 byte: `IAC`.
    SeenIac,
    /// Held 2 bytes: `IAC WILL`.
    SeenWill,
    /// Passed `IAC WONT/DO/DONT`; next byte is the option byte to pass verbatim.
    PassOpt,
    /// Inside `IAC SB ... IAC SE`; passing bytes verbatim.
    InSubneg,
    /// Inside `IAC SB ...`, held 1 byte (`IAC`) awaiting `SE` or escaped `IAC`.
    InSubnegIac,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
enum ClientState {
    #[default]
    Normal,
    /// Held 1 byte: `IAC`.
    SeenIac,
    /// Held 2 bytes: `IAC DO`.
    SeenDo,
    /// Passed `IAC WILL/WONT/DONT`; next byte is the option byte to pass verbatim.
    PassOpt,
    /// Inside `IAC SB ... IAC SE`; passing bytes verbatim.
    InSubneg,
    /// Inside `IAC SB ...`, held 1 byte (`IAC`) awaiting `SE` or escaped `IAC`.
    InSubnegIac,
}

/// Stateful streaming Telnet MCCP1/MCCP2/MCCP3 negotiation blocker.
///
/// Holds at most 2 bytes across TCP chunk boundaries (`IAC` or `IAC WILL` / `IAC DO`).
/// Plain ASCII commands (such as `quit\r\n`) and text never contain `0xFF` and are
/// forwarded immediately with zero buffering.
#[derive(Debug, Default)]
pub struct MccpBlocker {
    upstream: UpstreamState,
    client: ClientState,
}

impl MccpBlocker {
    pub fn new() -> Self {
        Self::default()
    }

    /// Resets the client->upstream parser state when a client disconnects or a new
    /// client attaches, without disturbing continuous upstream->broker state.
    pub fn reset_client(&mut self) {
        self.client = ClientState::Normal;
    }

    /// Filters a chunk of upstream->broker bytes.
    ///
    /// Any `IAC WILL <85|86|87>` sequence is suppressed from `forward` and generates an
    /// `IAC DONT <85|86|87>` reply in `replies`. Every other byte passes through verbatim.
    pub fn filter_upstream(&mut self, input: &[u8]) -> UpstreamFilterResult {
        if self.upstream == UpstreamState::Normal && !input.contains(&IAC) {
            return UpstreamFilterResult {
                forward: input.to_vec(),
                replies: Vec::new(),
            };
        }

        let mut forward = Vec::with_capacity(input.len() + 2);
        let mut replies = Vec::new();

        for &b in input {
            match self.upstream {
                UpstreamState::Normal => {
                    if b == IAC {
                        self.upstream = UpstreamState::SeenIac;
                    } else {
                        forward.push(b);
                    }
                }
                UpstreamState::SeenIac => match b {
                    WILL => {
                        self.upstream = UpstreamState::SeenWill;
                    }
                    WONT | DO | DONT => {
                        forward.push(IAC);
                        forward.push(b);
                        self.upstream = UpstreamState::PassOpt;
                    }
                    SB => {
                        forward.push(IAC);
                        forward.push(SB);
                        self.upstream = UpstreamState::InSubneg;
                    }
                    IAC => {
                        forward.push(IAC);
                        forward.push(IAC);
                        self.upstream = UpstreamState::Normal;
                    }
                    other => {
                        forward.push(IAC);
                        forward.push(other);
                        self.upstream = UpstreamState::Normal;
                    }
                },
                UpstreamState::SeenWill => {
                    if is_mccp_option(b) {
                        replies.extend_from_slice(&[IAC, DONT, b]);
                    } else {
                        forward.extend_from_slice(&[IAC, WILL, b]);
                    }
                    self.upstream = UpstreamState::Normal;
                }
                UpstreamState::PassOpt => {
                    forward.push(b);
                    self.upstream = UpstreamState::Normal;
                }
                UpstreamState::InSubneg => {
                    if b == IAC {
                        self.upstream = UpstreamState::InSubnegIac;
                    } else {
                        forward.push(b);
                    }
                }
                UpstreamState::InSubnegIac => {
                    forward.push(IAC);
                    forward.push(b);
                    self.upstream = match b {
                        SE => UpstreamState::Normal,
                        _ => UpstreamState::InSubneg,
                    };
                }
            }
        }

        UpstreamFilterResult { forward, replies }
    }

    /// Filters a chunk of client->upstream bytes.
    ///
    /// Any `IAC DO <85|86|87>` sequence is rewritten in-place to `IAC DONT <85|86|87>`.
    /// Every other byte passes through verbatim.
    pub fn filter_client(&mut self, input: &[u8]) -> Vec<u8> {
        if self.client == ClientState::Normal && !input.contains(&IAC) {
            return input.to_vec();
        }

        let mut out = Vec::with_capacity(input.len() + 2);

        for &b in input {
            match self.client {
                ClientState::Normal => {
                    if b == IAC {
                        self.client = ClientState::SeenIac;
                    } else {
                        out.push(b);
                    }
                }
                ClientState::SeenIac => match b {
                    DO => {
                        self.client = ClientState::SeenDo;
                    }
                    WILL | WONT | DONT => {
                        out.push(IAC);
                        out.push(b);
                        self.client = ClientState::PassOpt;
                    }
                    SB => {
                        out.push(IAC);
                        out.push(SB);
                        self.client = ClientState::InSubneg;
                    }
                    IAC => {
                        out.push(IAC);
                        out.push(IAC);
                        self.client = ClientState::Normal;
                    }
                    other => {
                        out.push(IAC);
                        out.push(other);
                        self.client = ClientState::Normal;
                    }
                },
                ClientState::SeenDo => {
                    if is_mccp_option(b) {
                        out.extend_from_slice(&[IAC, DONT, b]);
                    } else {
                        out.extend_from_slice(&[IAC, DO, b]);
                    }
                    self.client = ClientState::Normal;
                }
                ClientState::PassOpt => {
                    out.push(b);
                    self.client = ClientState::Normal;
                }
                ClientState::InSubneg => {
                    if b == IAC {
                        self.client = ClientState::InSubnegIac;
                    } else {
                        out.push(b);
                    }
                }
                ClientState::InSubnegIac => {
                    out.push(IAC);
                    out.push(b);
                    self.client = match b {
                        SE => ClientState::Normal,
                        _ => ClientState::InSubneg,
                    };
                }
            }
        }

        out
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
enum StripState {
    #[default]
    Normal,
    SeenIac,
    SkipOption,
    InSubneg,
    InSubnegIac,
}

/// Stateful streaming Telnet IAC sequence stripper for text decoders (`ReadyPatternMatcher`
/// and non-`raw` `tap` streams).
///
/// Strips:
/// - `IAC WILL/WONT/DO/DONT <opt>` (3 bytes)
/// - `IAC SB ... IAC SE` (handling escaped `IAC IAC` inside subnegotiations)
/// - 2-byte Telnet commands `IAC <0xEC..=0xF9>` (including `IAC EOR`, `IAC NOP`, `IAC GA`)
///
/// Unescapes `IAC IAC` (`0xFF 0xFF`) to a single `0xFF`.
#[derive(Debug, Default)]
pub struct TelnetStripper {
    state: StripState,
}

impl TelnetStripper {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn reset(&mut self) {
        self.state = StripState::Normal;
    }

    pub fn strip(&mut self, input: &[u8]) -> Vec<u8> {
        if self.state == StripState::Normal && !input.contains(&IAC) {
            return input.to_vec();
        }

        let mut out = Vec::with_capacity(input.len());

        for &b in input {
            match self.state {
                StripState::Normal => {
                    if b == IAC {
                        self.state = StripState::SeenIac;
                    } else {
                        out.push(b);
                    }
                }
                StripState::SeenIac => match b {
                    IAC => {
                        out.push(IAC);
                        self.state = StripState::Normal;
                    }
                    WILL | WONT | DO | DONT => {
                        self.state = StripState::SkipOption;
                    }
                    SB => {
                        self.state = StripState::InSubneg;
                    }
                    TELNET_CMD_MIN..=GA => {
                        self.state = StripState::Normal;
                    }
                    other => {
                        // Drop stray IAC without consuming the following data byte.
                        out.push(other);
                        self.state = StripState::Normal;
                    }
                },
                StripState::SkipOption => {
                    self.state = StripState::Normal;
                }
                StripState::InSubneg => {
                    if b == IAC {
                        self.state = StripState::InSubnegIac;
                    }
                }
                StripState::InSubnegIac => {
                    self.state = match b {
                        SE => StripState::Normal,
                        _ => StripState::InSubneg,
                    };
                }
            }
        }

        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mccp_blocker_blocks_upstream_will_mccp_whole_and_byte_by_byte() {
        let mut wire = Vec::new();
        wire.extend_from_slice(b"HELLO");
        wire.extend_from_slice(&[IAC, WILL, TELOPT_MCCP1]);
        wire.extend_from_slice(&[IAC, WILL, 1]); // ECHO -> pass through
        wire.extend_from_slice(&[IAC, WILL, TELOPT_MCCP2]);
        wire.extend_from_slice(&[IAC, GA]); // GA -> pass through
        wire.extend_from_slice(&[IAC, WILL, TELOPT_MCCP3]);
        wire.extend_from_slice(&[IAC, DO, 31]); // NAWS -> pass through
        wire.extend_from_slice(b"WORLD\r\n");

        let mut expected_fwd = Vec::new();
        expected_fwd.extend_from_slice(b"HELLO");
        expected_fwd.extend_from_slice(&[IAC, WILL, 1]);
        expected_fwd.extend_from_slice(&[IAC, GA]);
        expected_fwd.extend_from_slice(&[IAC, DO, 31]);
        expected_fwd.extend_from_slice(b"WORLD\r\n");

        let expected_replies = vec![
            IAC,
            DONT,
            TELOPT_MCCP1,
            IAC,
            DONT,
            TELOPT_MCCP2,
            IAC,
            DONT,
            TELOPT_MCCP3,
        ];

        // Whole-chunk pass
        let mut b_whole = MccpBlocker::new();
        let res = b_whole.filter_upstream(&wire);
        assert_eq!(res.forward, expected_fwd);
        assert_eq!(res.replies, expected_replies);

        // 1-byte-at-a-time streaming pass
        let mut b_stream = MccpBlocker::new();
        let mut got_fwd = Vec::new();
        let mut got_replies = Vec::new();
        for chunk in wire.chunks(1) {
            let r = b_stream.filter_upstream(chunk);
            got_fwd.extend_from_slice(&r.forward);
            got_replies.extend_from_slice(&r.replies);
        }
        assert_eq!(got_fwd, expected_fwd);
        assert_eq!(got_replies, expected_replies);
    }

    #[test]
    fn mccp_blocker_preserves_iac_iac_and_subnegotiation_payloads() {
        // Escaped IAC IAC followed by raw 0xFB 0x56 must NOT be treated as IAC WILL 86,
        // and bytes inside IAC SB ... IAC SE (including escaped IAC IAC + WILL 86) pass verbatim.
        let mut wire = Vec::new();
        wire.extend_from_slice(&[IAC, IAC, WILL, TELOPT_MCCP2]);
        wire.extend_from_slice(&[IAC, SB, 201, IAC, IAC, WILL, TELOPT_MCCP2, IAC, SE]);
        wire.extend_from_slice(b"\x1b[32mOK\x1b[0m\r\n");

        // Whole
        let mut b1 = MccpBlocker::new();
        let r1 = b1.filter_upstream(&wire);
        assert_eq!(r1.forward, wire);
        assert!(r1.replies.is_empty());

        // Byte-by-byte
        let mut b2 = MccpBlocker::new();
        let mut fwd = Vec::new();
        let mut rep = Vec::new();
        for ch in wire.chunks(1) {
            let r = b2.filter_upstream(ch);
            fwd.extend_from_slice(&r.forward);
            rep.extend_from_slice(&r.replies);
        }
        assert_eq!(fwd, wire);
        assert!(rep.is_empty());
    }

    #[test]
    fn mccp_blocker_rewrites_client_do_mccp_and_flushes_plain_commands_immediately() {
        let mut blocker = MccpBlocker::new();

        // Plain commands never buffer.
        assert_eq!(blocker.filter_client(b"quit\r\n"), b"quit\r\n");

        // Whole client payload containing IAC DO MCCP1/2/3 plus normal Telnet options.
        let mut cli_wire = Vec::new();
        cli_wire.extend_from_slice(&[IAC, DO, TELOPT_MCCP2]);
        cli_wire.extend_from_slice(&[IAC, DO, 3]); // SGA -> untouched
        cli_wire.extend_from_slice(&[IAC, DO, TELOPT_MCCP1]);
        cli_wire.extend_from_slice(&[IAC, WILL, 31]); // NAWS -> untouched
        cli_wire.extend_from_slice(&[IAC, DO, TELOPT_MCCP3]);
        cli_wire.extend_from_slice(b"look\r\n");

        let mut expected = Vec::new();
        expected.extend_from_slice(&[IAC, DONT, TELOPT_MCCP2]);
        expected.extend_from_slice(&[IAC, DO, 3]);
        expected.extend_from_slice(&[IAC, DONT, TELOPT_MCCP1]);
        expected.extend_from_slice(&[IAC, WILL, 31]);
        expected.extend_from_slice(&[IAC, DONT, TELOPT_MCCP3]);
        expected.extend_from_slice(b"look\r\n");

        assert_eq!(blocker.filter_client(&cli_wire), expected);

        // Byte-by-byte split across chunk boundaries.
        let mut b_stream = MccpBlocker::new();
        let mut got = Vec::new();
        for ch in cli_wire.chunks(1) {
            got.extend_from_slice(&b_stream.filter_client(ch));
        }
        assert_eq!(got, expected);

        // Dangling IAC on old client does not poison new client after reset_client().
        assert!(b_stream.filter_client(&[IAC, DO]).is_empty());
        b_stream.reset_client();
        assert_eq!(b_stream.filter_client(b"quit\r\n"), b"quit\r\n");
    }

    #[test]
    fn telnet_stripper_strips_all_iac_forms_across_chunk_boundaries() {
        let mut wire = Vec::new();
        wire.extend_from_slice(b"A");
        wire.extend_from_slice(&[IAC, WILL, 1]);
        wire.extend_from_slice(&[IAC, WONT, 3]);
        wire.extend_from_slice(&[IAC, DO, 24]);
        wire.extend_from_slice(&[IAC, DONT, 86]);
        wire.extend_from_slice(&[IAC, SB, 201, b'x', IAC, IAC, SE, b'y', IAC, SE]);
        wire.extend_from_slice(b"B");
        wire.extend_from_slice(&[IAC, GA]);
        wire.extend_from_slice(&[IAC, NOP]);
        wire.extend_from_slice(&[IAC, EOR]);
        wire.extend_from_slice(&[IAC, IAC]); // -> single 0xFF
        wire.extend_from_slice(b"C");

        let expected = vec![b'A', b'B', IAC, b'C'];

        let mut s_whole = TelnetStripper::new();
        assert_eq!(s_whole.strip(&wire), expected);

        let mut s_stream = TelnetStripper::new();
        let mut got = Vec::new();
        for ch in wire.chunks(1) {
            got.extend_from_slice(&s_stream.strip(ch));
        }
        assert_eq!(got, expected);
    }

    #[test]
    fn telnet_stripper_prevents_iac_ga_gb18030_byte_shift() {
        let text = "你好世界，太阳升起了！\r\n";
        let (gb, _, _) = encoding_rs::GB18030.encode(text);

        let mut wire = Vec::new();
        wire.extend_from_slice(b"> ");
        wire.extend_from_slice(&[IAC, GA]);
        wire.extend_from_slice(&gb);

        // Single-chunk decode after stripping
        let mut stripper = TelnetStripper::new();
        let clean = stripper.strip(&wire);
        let (decoded, _, had_errors) = encoding_rs::GB18030.decode(&clean);
        assert!(!had_errors);
        assert_eq!(decoded, format!("> {text}"));
        assert!(!decoded.contains('\u{FFFD}'));

        // Split right between 0xFF and 0xF9 AND mid-character in GB18030
        let mut stream_stripper = TelnetStripper::new();
        let mut decoder = encoding_rs::GB18030.new_decoder();
        let mut out = String::new();
        for ch in wire.chunks(1) {
            let c = stream_stripper.strip(ch);
            if !c.is_empty() {
                let mut part = String::with_capacity(8);
                let (_, _, _) = decoder.decode_to_string(&c, &mut part, false);
                out.push_str(&part);
            }
        }
        assert_eq!(out, format!("> {text}"));
        assert!(!out.contains('\u{FFFD}'));
    }
}
