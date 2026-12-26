//! Bounded circular byte buffer with lazy growth up to capacity and exact tail extraction.

/// A bounded FIFO ring buffer storing the most recent `capacity` bytes.
///
/// Memory grows lazily as data is pushed and never exceeds `capacity` bytes.
#[derive(Debug, Clone)]
pub struct RingBuffer {
    buf: Vec<u8>,
    cap: usize,
    /// Next write offset once `buf.len() == cap` (wrapped mode).
    write_pos: usize,
}

impl RingBuffer {
    /// Creates a new empty ring buffer with the given byte capacity.
    pub fn new(capacity: usize) -> Self {
        Self {
            buf: Vec::new(),
            cap: capacity,
            write_pos: 0,
        }
    }

    /// Maximum number of bytes this ring buffer can hold.
    pub fn capacity(&self) -> usize {
        self.cap
    }

    /// Number of bytes currently buffered (`<= capacity()`).
    pub fn len(&self) -> usize {
        self.buf.len()
    }

    /// Returns `true` if no bytes are buffered.
    pub fn is_empty(&self) -> bool {
        self.buf.is_empty()
    }

    /// Appends `data` to the buffer, overwriting the oldest bytes if capacity is exceeded.
    pub fn push(&mut self, data: &[u8]) {
        if self.cap == 0 || data.is_empty() {
            return;
        }

        if data.len() >= self.cap {
            let tail = &data[data.len() - self.cap..];
            if self.buf.len() == self.cap {
                self.buf.copy_from_slice(tail);
            } else {
                self.buf.clear();
                self.buf.extend_from_slice(tail);
            }
            self.write_pos = 0;
            return;
        }

        if self.buf.len() < self.cap {
            let free = self.cap - self.buf.len();
            if data.len() <= free {
                self.buf.extend_from_slice(data);
                if self.buf.len() == self.cap {
                    self.write_pos = 0;
                }
            } else {
                self.buf.extend_from_slice(&data[..free]);
                let rem = &data[free..];
                self.buf[..rem.len()].copy_from_slice(rem);
                self.write_pos = rem.len();
            }
            return;
        }

        // Buffer is already full (`self.buf.len() == self.cap`): overwrite circularly.
        let first = (self.cap - self.write_pos).min(data.len());
        self.buf[self.write_pos..self.write_pos + first].copy_from_slice(&data[..first]);
        let rem = data.len() - first;
        if rem > 0 {
            self.buf[..rem].copy_from_slice(&data[first..]);
        }
        self.write_pos = (self.write_pos + data.len()) % self.cap;
    }

    /// Extracts up to `max_bytes` most recent bytes in chronological order.
    pub fn tail(&self, max_bytes: usize) -> Vec<u8> {
        let n = max_bytes.min(self.buf.len());
        if n == 0 {
            return Vec::new();
        }

        if self.buf.len() < self.cap {
            return self.buf[self.buf.len() - n..].to_vec();
        }

        // Buffer is full and logical stream ends at `self.write_pos` (mod `self.cap`).
        let start = (self.write_pos + self.cap - n) % self.cap;
        if start < self.write_pos {
            self.buf[start..self.write_pos].to_vec()
        } else {
            let mut out = Vec::with_capacity(n);
            out.extend_from_slice(&self.buf[start..]);
            out.extend_from_slice(&self.buf[..self.write_pos]);
            out
        }
    }

    /// Clears all buffered bytes while retaining capacity limit.
    pub fn clear(&mut self) {
        self.buf.clear();
        self.write_pos = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_and_zero_capacity() {
        let mut zero = RingBuffer::new(0);
        zero.push(b"abc");
        assert!(zero.is_empty());
        assert_eq!(zero.tail(10), b"");

        let rb = RingBuffer::new(16);
        assert!(rb.is_empty());
        assert_eq!(rb.len(), 0);
        assert_eq!(rb.tail(0), b"");
        assert_eq!(rb.tail(10), b"");
    }

    #[test]
    fn partial_fill_and_exact_fill() {
        let mut rb = RingBuffer::new(8);
        rb.push(b"abc");
        assert_eq!(rb.len(), 3);
        assert_eq!(rb.tail(0), b"");
        assert_eq!(rb.tail(2), b"bc");
        assert_eq!(rb.tail(8), b"abc");

        rb.push(b"defgh");
        assert_eq!(rb.len(), 8);
        assert_eq!(rb.tail(8), b"abcdefgh");
        assert_eq!(rb.tail(3), b"fgh");
    }

    #[test]
    fn wraparound_in_multiple_chunks() {
        let mut rb = RingBuffer::new(5);
        rb.push(b"123");
        rb.push(b"4567"); // overflows by 2 -> "34567"
        assert_eq!(rb.len(), 5);
        assert_eq!(rb.tail(5), b"34567");
        assert_eq!(rb.tail(3), b"567");
        assert_eq!(rb.tail(1), b"7");

        rb.push(b"89"); // -> "56789"
        assert_eq!(rb.tail(5), b"56789");
        assert_eq!(rb.tail(4), b"6789");
        assert_eq!(rb.tail(2), b"89");

        rb.push(b"abc"); // wraps write_pos across boundary -> "89abc"
        assert_eq!(rb.tail(5), b"89abc");
        assert_eq!(rb.tail(3), b"abc");
        assert_eq!(rb.tail(4), b"9abc");
    }

    #[test]
    fn oversized_single_push() {
        let mut rb = RingBuffer::new(4);
        rb.push(b"ab");
        rb.push(b"0123456789");
        assert_eq!(rb.len(), 4);
        assert_eq!(rb.tail(10), b"6789");
        assert_eq!(rb.tail(2), b"89");

        rb.push(b"XY");
        assert_eq!(rb.tail(4), b"89XY");
    }

    #[test]
    fn large_256k_wraparound() {
        let cap = 262_144;
        let mut rb = RingBuffer::new(cap);
        let total = 300_000usize;
        let mut full = Vec::with_capacity(total);
        for i in 0..total {
            full.push((i % 251) as u8);
        }
        for chunk in full.chunks(1031) {
            rb.push(chunk);
        }
        assert_eq!(rb.len(), cap);
        assert_eq!(rb.tail(cap), &full[total - cap..]);
        assert_eq!(rb.tail(4096), &full[total - 4096..]);
    }
}
