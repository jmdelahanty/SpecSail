"""
Bracketed with/without material ratios from a power-meter material session.

A material plan alternates positions WITHOUT, WITH, WITHOUT, WITH, ... starting WITHOUT (usually five:
s1 WITHOUT, s2 WITH, s3 WITHOUT, s4 WITH, s5 WITHOUT). Each WITH reading is divided by the mean of the
WITHOUT readings on either side (s2 by s1 and s3, s4 by s3 and s5), per fill, after subtracting that
position's black; a WITH at the end of the session has only one neighbour and is divided by it alone
(marked "one-sided"). Slow drift and placement then enter only through the WITHOUT spread, which is printed.

Positions are taken in the order the session measured them, so any position ids work (for example
b1_BARE, f1_PARAFILM, b2_BARE, f2_PARAFILM, b3_BARE); they are relabelled s1..sN by that order. A session
with fewer than three positions is refused.

Usage:
    python pm_material_ratio.py <session_dir>
"""

import csv
import sys
from pathlib import Path

def load(session_dir):
    """{s1..sN: {fill_id: mean_W}} from summary.csv, positions labelled by measurement order."""
    by_position = {}
    with open(Path(session_dir) / "power_meter" / "summary.csv", newline="") as f:
        for r in csv.DictReader(f):
            by_position.setdefault(r["position_id"], {})[r["fill_id"]] = float(r["mean_W"])
    if len(by_position) < 3:
        raise SystemExit(f"{session_dir}: {len(by_position)} positions, a material session needs at least 3 "
                         "(WITHOUT, WITH, WITHOUT)")
    return {f"s{i + 1}": fills for i, fills in enumerate(by_position.values())}


def position_ids(session_dir):
    """The session's own position ids in measurement order (s1..sN)."""
    with open(Path(session_dir) / "power_meter" / "summary.csv", newline="") as f:
        return list(dict.fromkeys(r["position_id"] for r in csv.DictReader(f)))


def pairs(n):
    """{WITH label: (WITHOUT neighbour labels)} for n alternating positions starting WITHOUT."""
    return {f"s{i}": tuple(f"s{j}" for j in (i - 1, i + 1) if 1 <= j <= n) for i in range(2, n + 1, 2)}


def ratios(data):
    """Per fill: the bracketed WITH/WITHOUT ratio for every WITH position, their mean, and the WITHOUT
    spread (fraction)."""
    fills = [f for f in data["s1"] if f != "black" and not f.startswith("white_drift")]
    net = {p: {f: v[f] - v["black"] for f in fills} for p, v in data.items()}
    with_pairs = pairs(len(data))
    without_labels = [f"s{i}" for i in range(1, len(data) + 1, 2)]
    result = {}
    for f in fills:
        without = [net[p][f] for p in without_labels]
        mean_without = sum(without) / len(without)
        per_with = {w: net[w][f] / (sum(net[o][f] for o in pair) / len(pair)) for w, pair in with_pairs.items()}
        result[f] = {
            "with": per_with,
            "one_sided": [w for w, pair in with_pairs.items() if len(pair) == 1],
            "mean": sum(per_with.values()) / len(per_with),
            "with_spread": max(per_with.values()) - min(per_with.values()),
            "without_spread": (max(without) - min(without)) / mean_without,
            # each WITH against each neighbour alone, to locate a step change in placement
            "adjacent": {f"{w}/{o}": net[w][f] / net[o][f] for w, pair in with_pairs.items() for o in pair},
        }
    return result


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print(__doc__)
        return 2
    data = load(argv[0])
    res = ratios(data)
    for i, pid in enumerate(position_ids(argv[0])):
        print(f"s{i + 1} = {pid}")
    labels = list(pairs(len(data)))
    one_sided = next(iter(res.values()))["one_sided"]
    if one_sided:
        print(f"one-sided (last position is WITH, divided by its single neighbour): {', '.join(one_sided)}")
    print(f"{'fill':20s} " + " ".join(f"{w:>8s}" for w in labels) +
          f" {'mean':>8s} {'WITH spread':>12s} {'WITHOUT spread':>15s}")
    for f, r in res.items():
        print(f"{f:20s} " + " ".join(f"{r['with'][w]:8.4f}" for w in labels) +
              f" {r['mean']:8.4f} {r['with_spread'] * 100:11.2f}% {r['without_spread'] * 100:14.2f}%")
    if any(r["without_spread"] > 0.005 for r in res.values()):
        print("\nWITHOUT spread above 0.5%: a placement changed. Ratios against each neighbour alone:")
        for f, r in res.items():
            print(f"{f:20s} " + "  ".join(f"{k} {v:.4f}" for k, v in r["adjacent"].items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
