"""
Read-only BenQ X3100i RS-232 query: sends only '*<item>=?#' for a fixed allowlist and logs the raw replies.

Committed copy of runs/projector_settings_20261110/rs232_projector_read.py (sha256 cf51da0a...; that copy is
left unchanged as part of its run record), with four more reads on the allowlist (Jeremy, 2026-12-11):
  pow        power state                 (*POW=ON#, verified on omnifin0)
  ltim       light-source hours          (*LTIM=4845# on 2026-12-09; total vs. weighted hours not yet known)
  lampm      light-source mode           (*LAMPM=LNOR# = Normal)
  modelname  model                       (*MODELNAME=X3100i#)

Never sends a write: every command is built as '*<item>=?#' from the allowlist and checked before sending.
Framing '\\r<cmd>\\r', 115200 8N1; the port is locked (flock) so two readers cannot interleave.

Usage (python with pyserial, e.g. ~/miniforge3/bin/python3):
    python projector_read.py                       # every allowed item
    python projector_read.py pow ltim lampm        # chosen items
    python projector_read.py --out reads.txt pow   # also write the transcript to a file
"""

import argparse
import datetime as dt
import re
import sys

PORT = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BG04X83K-if00-port0"
ALLOWED = ("sour", "appmod", "bri", "con", "sharp", "pp", "ct", "gamma", "vkeystone", "hkeystone",
           "pow", "ltim", "lampm", "modelname")
# The items a commissioning records as projector state.
STATE_ITEMS = ("pow", "ltim", "lampm", "modelname")


def command(item):
    """The query for one allowed item; refuses anything else."""
    if item not in ALLOWED:
        raise ValueError(f"refusing {item!r}: not on the read-only allowlist")
    cmd = f"*{item}=?#"
    if not re.fullmatch(r"\*[a-z0-9]+=\?#", cmd):
        raise ValueError(f"refusing {cmd!r}: not a read")
    return cmd


def parse_reply(item, raw):
    """The value in '*ITEM=VALUE#' from the raw reply, or None (an echo '>*item=?#' comes first)."""
    m = re.search(rb"\*" + item.upper().encode() + rb"=([^#]*)#", raw)
    return m.group(1).decode(errors="replace") if m else None


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def read(items, port=PORT):
    import fcntl
    import serial
    cmds = [command(i) for i in items]  # all checked before the port opens
    out = []
    with serial.Serial(port, 115200, bytesize=8, parity="N", stopbits=1, timeout=2) as s:
        fcntl.flock(s.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        out.append(f"start {now()}")
        for item, cmd in zip(items, cmds):
            s.reset_input_buffer()
            s.write(f"\r{cmd}\r".encode())
            buf = b""
            deadline = dt.datetime.now() + dt.timedelta(seconds=2.5)
            while dt.datetime.now() < deadline:
                buf += s.read(64)
                if buf.count(b"#") >= 2:
                    break
            out.append(f"{now()} {cmd} {buf!r} -> {parse_reply(item, buf)}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("items", nargs="*")
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    items = args.items or list(ALLOWED)
    try:
        for i in items:
            command(i)
    except ValueError as e:
        sys.exit(str(e))
    lines = read(items)
    print("\n".join(lines))
    if args.out:
        with open(args.out, "a") as f:
            f.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
