"""
Per-placement summary of a power-meter map session, and an optional wet/dry (or any A/B) comparison.

For each position (in measurement order): black, net white 255 (white_255 minus that position's black),
the white reference drift inside the placement (last refNN_white_255 / first), the fraction of net white
for every other gray and primary fill, and the largest relative std of the white 255 and reference fills. A placement is
flagged when its reference drift or its noise is above the limits, so a disturbed placement (the sensor
moved, the room changed) is not averaged in silently.

Per arena: the mean net white over the unflagged placements and the lift-and-replace spread. With
--compare, each arena's mean is divided by the same arena's mean in the other session; --factor divides
this session's values first (for example the Parafilm transmission measured by pm_material_ratio.py).

Usage:
    python pm_map_summary.py <session_dir> [--compare <other_session_dir>] [--factor 0.833]
                             [--max-drift 0.02] [--max-noise 0.005] [--json out.json]
"""

import argparse
import csv
import json
import sys
from pathlib import Path


def load(session_dir):
    """[(position_id, arena_id, {fill_id: row})] in measurement order."""
    session_dir = Path(session_dir)
    plan = json.loads((session_dir / "power_meter" / "session.json").read_text())["plan"]
    arena_of = {p["position_id"]: p["arena_id"] for p in plan["positions"]}
    positions = {}
    with open(session_dir / "power_meter" / "summary.csv", newline="") as f:
        for r in csv.DictReader(f):
            positions.setdefault(r["position_id"], {})[r["fill_id"]] = r
    return [(pid, arena_of[pid], fills) for pid, fills in positions.items()]


def _w(row, key="mean_W"):
    return float(row[key])


def summarize_position(fills, max_drift, max_noise):
    black = _w(fills["black"])
    white = _w(fills["white_255"]) - black
    refs = sorted(k for k in fills if k.startswith("ref") and k.endswith("_white_255"))
    drift = _w(fills[refs[-1]]) / _w(fills[refs[0]]) - 1 if len(refs) >= 2 else 0.0
    fractions = {k: (_w(r) - black) / white for k, r in fills.items()
                 if k not in ("black", "white_255") and not k.startswith(("ref", "white_drift"))}
    # Noise on the white 255 fill and the white references only: low codes have a fixed absolute noise
    # floor, so their relative std says nothing about whether the placement was disturbed.
    whites = [fills["white_255"]] + [fills[k] for k in refs]
    noise = max(_w(r, "std_W") / _w(r) for r in whites)
    flags = []
    if abs(drift) > max_drift:
        flags.append(f"reference drift {drift * 100:+.2f}%")
    if noise > max_noise:
        flags.append(f"noise {noise * 100:.2f}%")
    return {"black_W": black, "white_255_net_W": white, "ref_drift": drift, "max_rel_std": noise,
            "fractions": fractions, "flags": flags}


def summarize(session_dir, max_drift=0.02, max_noise=0.005):
    positions = []
    for pid, arena, fills in load(session_dir):
        s = summarize_position(fills, max_drift, max_noise)
        s.update(position_id=pid, arena_id=arena)
        positions.append(s)
    arenas = {}
    for s in positions:
        if not s["flags"]:
            arenas.setdefault(s["arena_id"], []).append(s["white_255_net_W"])
    per_arena = {a: {"mean_W": sum(v) / len(v), "n": len(v),
                     "spread": (max(v) - min(v)) / (sum(v) / len(v)) if len(v) > 1 else None}
                 for a, v in sorted(arenas.items())}
    means = [v["mean_W"] for v in per_arena.values()]
    return {"session": str(session_dir), "positions": positions, "arenas": per_arena,
            "arena_max_over_min": max(means) / min(means) if means else None}


def compare(a, b, factor=1.0):
    """Per arena: (a mean / factor) / b mean, for arenas present in both."""
    return {arena: a["arenas"][arena]["mean_W"] / factor / b["arenas"][arena]["mean_W"]
            for arena in a["arenas"] if arena in b["arenas"]}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("session")
    ap.add_argument("--compare")
    ap.add_argument("--factor", type=float, default=1.0)
    ap.add_argument("--max-drift", type=float, default=0.02)
    ap.add_argument("--max-noise", type=float, default=0.005)
    ap.add_argument("--json")
    args = ap.parse_args(argv)
    res = summarize(args.session, args.max_drift, args.max_noise)
    for s in res["positions"]:
        fr = " ".join(f"{k}={v:.4f}" for k, v in s["fractions"].items())
        print(f"{s['position_id']:44s} black {s['black_W'] * 1e6:6.3f} uW  white {s['white_255_net_W'] * 1e6:7.1f} uW"
              f"  drift {s['ref_drift'] * 100:+5.2f}%  noise {s['max_rel_std'] * 100:4.2f}%"
              f"  {'FLAGGED: ' + '; '.join(s['flags']) if s['flags'] else 'ok'}\n    {fr}")
    print()
    for a, v in res["arenas"].items():
        spread = f"{v['spread'] * 100:.1f}%" if v["spread"] is not None else "n/a"
        print(f"{a}: mean white {v['mean_W'] * 1e6:.1f} uW over {v['n']} placement(s), replace spread {spread}")
    if res["arena_max_over_min"]:
        print(f"arena max/min {res['arena_max_over_min']:.3f}")
    if args.compare:
        other = summarize(args.compare, args.max_drift, args.max_noise)
        res["compare"] = {"session": args.compare, "factor": args.factor, "ratios": compare(res, other, args.factor)}
        print(f"\nthis / {args.compare} (this divided by {args.factor} first):")
        for a, r in res["compare"]["ratios"].items():
            print(f"  {a}: {r:.3f}")
    if args.json:
        Path(args.json).write_text(json.dumps(res, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
