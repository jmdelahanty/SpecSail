"""
Arena-to-arena scatter matrix: how much light each arena puts on every other arena's receiver.

Usage:
    python pm_scatter_matrix.py <label> [--receivers arena_1,arena_2,arena_3,arena_4]
                                [--codes 255,128] [--repeats 3] [--settle 1.0] [--n 10]
                                [--out runs/pm_scatter] [--socket /tmp/citrus_local_control.sock]

The power meter is placed at one receiver arena at a time (the operator moves it between receivers).
At each receiver it cycles these screen states, forward then reverse on alternate repeats so slow drift
cancels:
  BLACK   canvas_fill 0                         (all four arenas owned)
  A1..A4  uniform_gray code on that arena only  (the other arenas show their GUI previews: must be black)
  ALL     uniform_gray code on all four arenas, outside the arenas black
  FULL    canvas_fill code over the whole canvas
Citrus fixes a transaction's arena set, so each single-arena state gets its own transaction. Before the
first receiver, each single-arena state is shown once for the operator to confirm by eye.

Result per receiver R and code: self = A_R - BLACK; for each other arena j, scatter = A_j - BLACK, in
watts and as a fraction of self. Additivity: (ALL - BLACK) - sum_j (A_j - BLACK), which is ~0 when the
projector output does not depend on frame content. Outside: FULL - ALL, the canvas outside the arenas.
Writes <out>/scatter_<label>_<utc>/readings.jsonl and summary.json. Citrus is restored on every exit.
"""

import argparse
import json
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from calibration_run import ConsoleOperator, RunAborted, _raise_keyboard_interrupt, git_identity
from citrus_control import CitrusControl, CitrusControlError

DEFAULT_SOCKET = "/tmp/citrus_local_control.sock"
ARENAS = ["arena_1", "arena_2", "arena_3", "arena_4"]
REPO_DIR = Path(__file__).resolve().parent


def states_for(arenas):
    """Measurement states in forward order: BLACK, one per arena, ALL, FULL."""
    return ["BLACK"] + [f"A{a.split('_')[-1]}" for a in arenas] + ["ALL", "FULL"]


def state_arenas(state, arenas):
    """The arena set a state's transaction owns."""
    if state in ("BLACK", "ALL", "FULL"):
        return list(arenas)
    return [f"arena_{state[1:]}"]


class SceneDriver:
    """Shows one state at a time, opening a new Citrus transaction whenever the arena set changes."""

    def __init__(self, citrus, arenas, run_id):
        self.citrus = citrus
        self.arenas = list(arenas)
        self.run_id = run_id
        self.tx = None
        self.tx_set = None
        self.count = 0

    def restore(self):
        if self.tx:
            rid, oid = self.citrus.restore_scene(self.tx)
            self.citrus.wait_for_state(rid, oid, "restored")
            self.tx = self.tx_set = None

    def _open(self, ids):
        if self.tx_set != ids:
            self.restore()
            self.count += 1
            self.tx = f"{self.run_id}_tx{self.count:03d}"
            self.tx_set = ids

    def canvas_fill(self, code, overlay=False, receiver=None):
        self._open(list(self.arenas))
        targets = [{"target_id": f"{a}_center", "arena_id": a, "offset_mm": [0.0, 0.0]} for a in self.arenas]
        opts = {"foreground_rgba_u8": [code, code, code, 255], "placement_overlay": overlay,
                "probe_targets": targets, "active_target": f"{receiver}_center" if receiver else None}
        rid, oid = self.citrus.set_scene(self.tx, "canvas_fill", self.tx_set, opts)
        st = self.citrus.wait_for_state(rid, oid, "presented")
        shown = (st.get("canvas_fill") or {})
        if list(shown.get("foreground_rgba_u8") or []) != [code, code, code, 255] or \
                shown.get("placement_overlay") is not overlay:
            raise RunAborted(f"Citrus shows {shown.get('foreground_rgba_u8')} overlay "
                             f"{shown.get('placement_overlay')}, expected {[code, code, code, 255]} overlay {overlay}")
        return st

    def show(self, state, code):
        ids = state_arenas(state, self.arenas)
        if state in ("BLACK", "FULL"):
            return self.canvas_fill(0 if state == "BLACK" else code)
        self._open(ids)
        rid, oid = self.citrus.set_scene(self.tx, "uniform_gray", ids, {"foreground_gray_u8": code})
        st = self.citrus.wait_for_state(rid, oid, "presented")
        grays = sorted({(t.get("uniform_illumination") or {}).get("gray_u8") for t in st.get("resolved_targets", [])})
        if grays != [code]:
            raise RunAborted(f"Citrus reports grays {grays} for {state}, expected [{code}]")
        return st


def summarize(rows, receivers, arenas, codes):
    """Matrix and checks from reading rows (each: receiver, code, state, mean_W)."""
    out = {}
    for r in receivers:
        out[r] = {}
        for code in codes:
            m = {s: np.array([x["mean_W"] for x in rows if x["receiver"] == r and x["code"] == code
                              and x["state"] == s]) for s in states_for(arenas)}
            if any(len(v) == 0 for v in m.values()):
                continue
            black = m["BLACK"].mean()
            net = {a: m[f"A{a.split('_')[-1]}"].mean() - black for a in arenas}
            self_net = net[r]
            others = [a for a in arenas if a != r]
            all_net = m["ALL"].mean() - black
            out[r][str(code)] = {
                "black_W": float(black),
                "self_net_W": float(self_net),
                "from_arena_net_W": {a: float(net[a]) for a in others},
                "from_arena_fraction_of_self": {a: float(net[a] / self_net) for a in others},
                "others_sum_fraction_of_self": float(sum(net[a] for a in others) / self_net),
                "additivity_excess_fraction_of_self": float((all_net - sum(net.values())) / self_net),
                "outside_net_W": float(m["FULL"].mean() - m["ALL"].mean()),
                "outside_fraction_of_self": float((m["FULL"].mean() - m["ALL"].mean()) / self_net),
                "repeat_sd_fraction_of_self": {s: float(np.std(v, ddof=1) / self_net) if len(v) > 1 else None
                                               for s, v in m.items()},
            }
    return out


def run(label, citrus, meter, operator, out_root, receivers=ARENAS, arenas=ARENAS, codes=(255, 128),
        repeats=3, settle_s=1.0, n=10, wavelength_nm=550.0, range_upper_W=1.78e-3, eye_check=True):
    """Run the matrix. Returns the output directory."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"scatter_{label}_{stamp}"
    out = Path(out_root) / run_id
    out.mkdir(parents=True)
    log = open(out / "readings.jsonl", "w")

    def note(event, **kw):
        log.write(json.dumps({"utc": datetime.now(timezone.utc).isoformat(), "event": event, **kw}) + "\n")
        log.flush()

    scenes = SceneDriver(citrus, arenas, run_id)
    rows = []
    outcome, error = "completed", None
    previous = signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    try:
        build = (citrus.status().get("status") or {}).get("citrus_build")
        idn, sensor = meter.idn(), meter.sensor_info()
        settings = meter.configure(100, range_upper_W=range_upper_W, lowpass=True)
        meter.set_wavelength(wavelength_nm)
        answers = {
            "room_lights": operator.ask("Room lights (off/on)", "off"),
            "ir_arrays": operator.ask("IR light arrays (off/on)", "off"),
            "nd_filter": operator.ask("Sensor sliding ND filter (open/in)", "open"),
            "dish_state": operator.ask("Dishes at every receiver arena (wet/dry), and the protection", "wet"),
        }
        note("started", label=label, receivers=list(receivers), arenas=list(arenas), codes=list(codes),
             repeats=repeats, settle_s=settle_s, n=n, wavelength_nm=wavelength_nm, meter_idn=idn,
             sensor_info=sensor, meter_settings=settings, operator=answers, citrus_build=build,
             specsail=git_identity(REPO_DIR))
        order = states_for(arenas)
        for ri, receiver in enumerate(receivers):
            scenes.canvas_fill(255, overlay=True, receiver=receiver)
            placed = operator.ask(f"Place the sensor face down at the centre of {receiver} (crosshair), in its "
                                  "protection over the wet dish. Press Enter when placed")
            note("sensor_placed", receiver=receiver, note=placed)
            if eye_check and ri == 0:
                for state in order[1:1 + len(arenas)]:
                    scenes.show(state, 255)
                    a = operator.ask(f"{state}: is ONLY {state_arenas(state, arenas)[0]} lit (the other arenas "
                                     "and everything outside black)? Look without touching anything. [y/N]", "")
                    note("visual_check", state=state, answer=a)
                    if a.strip().lower() not in ("y", "yes"):
                        raise RunAborted(f"{state} does not look right. Set the arena previews to black in the "
                                         "Citrus GUI and run again.")
            operator.ask("Step back from the rig. Press Enter to start this receiver")
            for code in codes:
                for rep in range(repeats):
                    for state in (order if rep % 2 == 0 else order[::-1]):
                        st = scenes.show(state, code)
                        time.sleep(settle_s)
                        rd = meter.read_n(n)
                        p = [x["power_W"] for x in rd]
                        row = {"receiver": receiver, "code": code, "repeat": rep, "state": state,
                               "mean_W": float(np.mean(p)), "std_W": float(np.std(p, ddof=1)) if n > 1 else 0.0}
                        rows.append(row)
                        note("reading", **row, visible_from_utc=st.get("visible_from_display_frame_swap_end_utc"),
                             readings=rd)
                        operator.say(f"  {receiver} code {code} r{rep} {state:5s} {row['mean_W'] * 1e6:10.3f} uW")
    except KeyboardInterrupt:
        outcome, error = "interrupted", "KeyboardInterrupt"
        raise
    except Exception as exc:
        outcome, error = "failed", f"{type(exc).__name__}: {exc}"
        raise
    finally:
        signal.signal(signal.SIGTERM, previous)
        try:
            scenes.restore()
        except Exception as exc:
            error = (error or "") + f"; restore failed: {exc}"
            operator.say(f"RESTORE FAILED, restore Citrus by hand: {exc}")
        summary = {"run_id": run_id, "outcome": outcome, "error": error, "codes": list(codes),
                   "receivers": list(receivers), "wavelength_nm": wavelength_nm,
                   "matrix": summarize(rows, receivers, arenas, codes)}
        (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
        note("sealed", outcome=outcome, error=error)
        log.close()
    return out


def report(summary):
    for r, by_code in summary["matrix"].items():
        for code, d in by_code.items():
            frac = "  ".join(f"{a}: {v * 100:+.3f}%" for a, v in d["from_arena_fraction_of_self"].items())
            print(f"{r} code {code}: self {d['self_net_W'] * 1e6:.2f} uW | {frac} | others "
                  f"{d['others_sum_fraction_of_self'] * 100:+.3f}% | outside {d['outside_fraction_of_self'] * 100:+.3f}% "
                  f"| additivity {d['additivity_excess_fraction_of_self'] * 100:+.3f}%")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("label")
    ap.add_argument("--receivers", default=",".join(ARENAS))
    ap.add_argument("--codes", default="255,128")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--settle", type=float, default=1.0)
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--out", default="runs/pm_scatter")
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("--meter", default=None, help="/dev/usbtmcN (default: find the PM100USB)")
    args = ap.parse_args(argv)
    from power_meter import PM100USB
    meter = PM100USB(device=args.meter)
    citrus = CitrusControl(args.socket, run_id=f"scatter_{args.label}")
    try:
        out = run(args.label, citrus, meter, ConsoleOperator(), args.out,
                  receivers=args.receivers.split(","), codes=[int(c) for c in args.codes.split(",")],
                  repeats=args.repeats, settle_s=args.settle, n=args.n)
    except (RunAborted, CitrusControlError) as exc:
        print(f"\nStopped: {exc}. Citrus restored; partial results sealed.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. Citrus restored; partial results sealed.", file=sys.stderr)
        return 130
    finally:
        meter.close()
    report(json.loads((out / "summary.json").read_text()))
    print(f"\nSaved {out}. Citrus restored.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
