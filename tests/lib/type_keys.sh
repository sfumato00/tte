#!/bin/sh
# Type into this tt++'s own terminal, as an operator or scripts/send.sh would (tests only, via #SYSTEM).
# Safety: only the private tte tmux server named by the pane's $TMUX (e2e/tte unit, scenarios); never the
# default server, where real bots run. Task 10-25-fh-proxy-typed-input; keys / text: task 12-02-ui-keys.
#   check        print "GUARD OK <socket>" or "GUARD ABORT <why>"
#   line TEXT    send-keys -l TEXT, then Enter (scripts/send.sh -s shape)
#   keys K...    send-keys K... (tmux key names: F1, S-F1, PPage, End, C-r, Tab, Enter), no Enter added
#   text TEXT    send-keys -l TEXT, no Enter
# keys / text return once the bytes are in the pane tty's input queue (FIONREAD grew, then held for 50 ms):
# send-keys returning does not mean tmux has written them (e2e/ttekit/ttpp.py type_line). tt++ is blocked in
# #SYSTEM meanwhile, so it reads them all in its next pulse. No growth within 2 s prints TYPE_KEYS TIMEOUT.
sock="${TMUX%%,*}"
if [ -z "$TMUX" ] || [ -z "$sock" ] || [ ! -S "$sock" ]; then
    echo "GUARD ABORT no private tmux socket"
    exit 3
fi
case "$(basename "$sock")" in
    tte-*) ;;
    *) echo "GUARD ABORT $(basename "$sock") is not a tte server"; exit 3 ;;
esac

# pending TTY [BEFORE]: without BEFORE print the tty's unread byte count; with it wait until the count grew past
# BEFORE and held for 50 ms (exit 0), else print TYPE_KEYS TIMEOUT (exit 1).
pending() {
    python3 -c '
import array, fcntl, os, sys, termios, time
def n():
    try:
        fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError:
        return -1
    try:
        buf = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, buf, True)
        return buf[0]
    except OSError:
        return -1
    finally:
        os.close(fd)
if len(sys.argv) < 3:
    print(n())
    sys.exit(0)
before = int(sys.argv[2])
end = time.monotonic() + 2.0
last, since = None, None
while time.monotonic() < end:
    cur = n()
    if cur < 0 or before < 0:
        print("TYPE_KEYS TIMEOUT (tty not readable)")
        sys.exit(1)
    if cur > before:
        if cur != last:
            last, since = cur, time.monotonic()
        elif time.monotonic() - since >= 0.05:
            sys.exit(0)
    time.sleep(0.005)
print("TYPE_KEYS TIMEOUT")
sys.exit(1)
' "$@"
}

# send_and_wait SEND-KEYS-ARGS...
send_and_wait() {
    tty=$(tmux -S "$sock" display-message -p -t main '#{pane_tty}')
    before=$(pending "$tty")
    tmux -S "$sock" send-keys -t main "$@"
    pending "$tty" "$before"
}

case "$1" in
    check) echo "GUARD OK $(basename "$sock")" ;;
    line)
        tmux -S "$sock" send-keys -t main -l "$2"
        tmux -S "$sock" send-keys -t main Enter ;;
    keys)
        shift
        send_and_wait "$@" ;;
    text)
        send_and_wait -l "$2" ;;
    *) echo "usage: type_keys.sh check | line TEXT | keys K... | text TEXT"; exit 2 ;;
esac
