"""
Hold Citrus calibration scenes one at a time while another tool (Orange's camera capture) records them.

Usage:
    python scene_hold.py <label> [--states black,white_255,red_255,green_255,blue_255,arenas_255,black]
                         [--out runs/scene_hold] [--socket /tmp/citrus_local_control.sock]
                         [--advance-dir DIR [--advance-timeout 300]]

States:
  black          canvas_fill 0 over the whole canvas
  white_N        canvas_fill [N, N, N] over the whole canvas (likewise red_N, green_N, blue_N)
  arenas_N       uniform_gray N on all four arenas, outside the arenas black (as in an experiment)

For each state: Citrus is asked for the scene and the script waits until Citrus reports it presented and
checks what it shows. It then writes <out>/hold_<label>_<utc>/current.json (atomically) naming the state and
its visible-from time, and waits for Enter. Capture while it waits; Enter moves on. current.json says
"none" between states, so a capture tool can refuse to record when the scene is not the one it expects.
Every step is also appended to events.jsonl. Citrus is restored on every exit.

With --advance-dir, the capture tool steps the hold instead of Enter. The holder watches
<DIR>/<run_id>/ (it creates it; run_id is in current.json) for <NN>_<state>.captured.json or
<NN>_<state>.stop.json, NN = current.json "step" (1-based) zero-padded to 2, written atomically. It moves on
only when a .captured.json's index, state, scene_revision and hold_sha256 (sha256 of the current.json bytes
captured against) match what it is holding. A .stop.json, a mismatch or no file within --advance-timeout
seconds stops the hold and restores Citrus. Ctrl+C still stops it.
"""

import argparse
import hashlib
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from calibration_run import ConsoleOperator, RunAborted, _raise_keyboard_interrupt, git_identity
from citrus_control import CitrusControl, CitrusControlError

DEFAULT_SOCKET = "/tmp/citrus_local_control.sock"
ARENAS = ["arena_1", "arena_2", "arena_3", "arena_4"]
DEFAULT_STATES = "black,white_255,red_255,green_255,blue_255,arenas_255,black"
REPO_DIR = Path(__file__).resolve().parent
CHANNEL_RGB = {"white": (1, 1, 1), "red": (1, 0, 0), "green": (0, 1, 0), "blue": (0, 0, 1)}


def parse_state(name):
    """Return (recipe_id, scene_options) for a state name."""
    if name == "black":
        return "canvas_fill", {"foreground_rgba_u8": [0, 0, 0, 255]}
    kind, _, code = name.rpartition("_")
    if not code.isdigit() or not 0 <= int(code) <= 255:
        raise ValueError(f"state {name!r}: expected black, <channel>_<0-255> or arenas_<0-255>")
    code = int(code)
    if kind == "arenas":
        return "uniform_gray", {"foreground_gray_u8": code}
    if kind in CHANNEL_RGB:
        return "canvas_fill", {"foreground_rgba_u8": [code * k for k in CHANNEL_RGB[kind]] + [255]}
    raise ValueError(f"state {name!r}: unknown kind {kind!r}")


def check_shown(name, recipe, options, st):
    """Raise RunAborted unless Citrus reports the scene that was asked for."""
    if recipe == "canvas_fill":
        shown = (st.get("canvas_fill") or {})
        if list(shown.get("foreground_rgba_u8") or []) != options["foreground_rgba_u8"]:
            raise RunAborted(f"{name}: Citrus shows {shown.get('foreground_rgba_u8')}, "
                             f"expected {options['foreground_rgba_u8']}")
    else:
        grays = sorted({(t.get("uniform_illumination") or {}).get("gray_u8") for t in st.get("resolved_targets", [])})
        if grays != [options["foreground_gray_u8"]]:
            raise RunAborted(f"{name}: Citrus reports grays {grays}, expected [{options['foreground_gray_u8']}]")


def write_current(path, record):
    """Write current.json atomically; returns the sha256 of the bytes written."""
    data = (json.dumps(record, indent=1) + "\n").encode()
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return hashlib.sha256(data).hexdigest()


def wait_for_ack(ack_dir, step, name, revision, hold_sha256, timeout_s, poll_s=0.2):
    """Wait for the capture tool's ack for this step. Returns it, or raises RunAborted."""
    stem = f"{step:02d}_{name}"
    captured, stop = ack_dir / f"{stem}.captured.json", ack_dir / f"{stem}.stop.json"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if stop.exists():
            ack = json.loads(stop.read_text())
            raise RunAborted(f"{name}: capture tool stopped the hold ({ack.get('outcome')}, "
                             f"{ack.get('refusal_code')})")
        if captured.exists():
            ack = json.loads(captured.read_text())
            want = {"index": step, "state": name, "scene_revision": revision, "hold_sha256": hold_sha256}
            got = {k: ack.get(k) for k in want}
            if got != want:
                raise RunAborted(f"{name}: ack {captured.name} does not match the held scene: {got} != {want}")
            return ack
        time.sleep(poll_s)
    raise RunAborted(f"{name}: no capture ack within {timeout_s:.0f} s")


def run(label, citrus, operator, out_root, states, arenas=ARENAS, advance_dir=None, advance_timeout_s=300.0):
    """Show each state until the operator presses Enter (or the capture tool acks it). Returns the output dir."""
    specs = [(s, *parse_state(s)) for s in states]       # refuse a bad list before touching Citrus
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"hold_{label}_{stamp}"
    out = Path(out_root) / run_id
    out.mkdir(parents=True)
    current = out / "current.json"
    log = open(out / "events.jsonl", "w")
    ack_dir = None
    if advance_dir:
        ack_dir = Path(advance_dir) / run_id
        ack_dir.mkdir(parents=True, exist_ok=True)

    def note(event, **kw):
        log.write(json.dumps({"utc": datetime.now(timezone.utc).isoformat(), "event": event, **kw}) + "\n")
        log.flush()

    # One transaction over all arenas for every state (both recipes own the same set), so Citrus never
    # falls back to the GUI previews between states.
    tx = f"{run_id}_tx001"
    opened = False
    outcome, error = "completed", None
    previous = signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    try:
        write_current(current, {"run_id": run_id, "state": "none"})
        build = (citrus.status().get("status") or {}).get("citrus_build")
        note("started", label=label, states=list(states), arenas=list(arenas), citrus_build=build,
             specsail=git_identity(REPO_DIR), ack_dir=str(ack_dir) if ack_dir else None,
             advance_timeout_s=advance_timeout_s if ack_dir else None)
        held = citrus.scene_status()
        if held.get("active"):
            raise RunAborted(f"another calibration scene is active (transaction {held.get('transaction_id')}); "
                             "finish or stop it first")
        for i, (name, recipe, options) in enumerate(specs):
            write_current(current, {"run_id": run_id, "state": "none"})
            rid, oid = citrus.set_scene(tx, recipe, arenas, options)
            opened = True
            st = citrus.wait_for_state(rid, oid, "presented")
            check_shown(name, recipe, options, st)
            # transaction_id, scene_revision and content_fingerprint exactly as Citrus reported them: Orange's
            # capture CLI checks its own calibration_scene_status reads against these.
            rgba = options.get("foreground_rgba_u8") or [options.get("foreground_gray_u8")] * 3 + [255]
            record = {"run_id": run_id, "index": i, "step": i + 1, "state": name, "recipe_id": recipe, "scene_options": options,
                      "rgba8": rgba, "kind": "projected_black" if name == "black" else "projected_fill",
                      "transaction_id": st.get("transaction_id"), "scene_revision": st.get("scene_revision"),
                      "content_fingerprint": st.get("content_fingerprint"),
                      "presented_utc": datetime.now(timezone.utc).isoformat(),
                      "visible_from_utc": st.get("visible_from_display_frame_swap_end_utc")}
            hold_sha256 = write_current(current, record)
            note("presented", hold_sha256=hold_sha256, **record)
            if ack_dir:
                operator.say(f"[{i + 1}/{len(specs)}] {name} is showing; waiting for the capture ack")
                ack = wait_for_ack(ack_dir, i + 1, name, record["scene_revision"], hold_sha256, advance_timeout_s)
                note("released", state=name, index=i, step=i + 1, ack=ack)
                continue
            answer = operator.ask(f"[{i + 1}/{len(specs)}] {name} is showing. Capture now; press Enter only after "
                                  "the capture's result file for this state is written (type a note first if "
                                  "anything was off)")
            note("released", state=name, index=i, note=answer)
    except KeyboardInterrupt:
        outcome, error = "interrupted", "KeyboardInterrupt"
        raise
    except Exception as exc:
        outcome, error = "failed", f"{type(exc).__name__}: {exc}"
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)
        write_current(current, {"run_id": run_id, "state": "none"})
        try:
            if opened:
                rid, oid = citrus.restore_scene(tx)
                citrus.wait_for_state(rid, oid, "restored")
                operator.say("Citrus restored.")
        except Exception as exc:
            if "transaction_conflict" in str(exc):
                # Our scene never became Citrus's: another transaction holds it, and it is not ours to restore.
                operator.say(f"Another calibration transaction holds Citrus; nothing of this hold to restore ({exc})")
                error = (error or "") + "; restore skipped: transaction conflict"
            else:
                error = (error or "") + f"; restore failed: {exc}"
                operator.say(f"RESTORE FAILED, restore Citrus by hand: {exc}")
        note("sealed", outcome=outcome, error=error)
        log.close()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("label")
    ap.add_argument("--states", default=DEFAULT_STATES)
    ap.add_argument("--out", default="runs/scene_hold")
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--advance-dir", default=None, help="step on the capture tool's acks in <DIR>/<run_id>/")
    ap.add_argument("--advance-timeout", type=float, default=300.0, help="seconds to wait for each ack")
    args = ap.parse_args(argv)
    citrus = CitrusControl(args.socket, run_id=f"hold_{args.label}")
    try:
        out = run(args.label, citrus, ConsoleOperator(), args.out, args.states.split(","),
                  advance_dir=args.advance_dir, advance_timeout_s=args.advance_timeout)
    except (RunAborted, CitrusControlError, ValueError) as exc:
        print(f"\nStopped: {exc}.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    print(f"\nSaved {out}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
