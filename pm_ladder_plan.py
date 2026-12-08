"""
Write the arena 1 dim-ladder plan (specsail.power_meter_plan v1) that checks the Brightness 50 tone curve at
240 Hz output / 240 frames/s rendered against the 120 Hz runs.

Usage:
    python pm_ladder_plan.py <out.json> [--seed 20261111]
    python pm_ladder_plan.py <out.json> --range-check

Ladder (about 330 fills, about 11 min): white every code 0-128, the four-arena map's white codes above 128,
a second read of every white code 0-110 (``rep_white_NNN``) and a third of codes 0-31 (``rep2_white_NNN``,
the dot ladder under a code-30 background) to test whether the per-code steps repeat, red,
green and blue at 64/128/178/255, and black at each primary's meter wavelength. Shuffled once with the seed;
white 255 and black references every 20 fills, as in the map.

Range check (--range-check, 17.8 mW range, about 1 min): white 255, 128, 98, 64, 41 and black. On 2026-10-20
the 1.78 and 17.8 mW ranges agreed on white to 0.1% at 120 Hz; this repeats that at 240 Hz, where the DLP pulse
pattern may differ.

Compare with omnifin0_pm_arena1_disc_in_code_sweep_brightness50_20261024_20261024T220444Z (all codes, 120 Hz)
and the map omnifin0_pm_4arena_wet_map_b50_20261027_20261027T172426Z p1/p8 (arena 1 wet, 120 Hz), as fractions
of white 255 net of black, so placement and Parafilm drop out.
"""

import argparse
import json
import random
import sys
from pathlib import Path

from pm_map_plan import GRAY_CODES, NOTE, PRIMARY_CODES, WAVELENGTH, fill

LADDER_CODES = sorted(set(range(0, 129)) | {c for c in GRAY_CODES if c > 128})
REPEAT_CODES = range(0, 111)
REPEAT2_CODES = range(0, 32)
RANGE_CHECK_CODES = [255, 128, 98, 64, 41, 0]


def refs(k):
    return [{"fill_id": f"ref{k:02d}_white_255", "rgba8": [255, 255, 255, 255], "wavelength_nm": 550,
             "note": "periodic drift reference"},
            {"fill_id": f"ref{k:02d}_black", "rgba8": [0, 0, 0, 255], "wavelength_nm": 550,
             "note": "periodic offset reference"}]


def ladder_fills(seed, ref_every=20):
    fills = [fill("white", c) for c in LADDER_CODES]
    for c in REPEAT_CODES:
        f = fill("white", c)
        f["fill_id"] = f"rep_white_{c:03d}"
        f["note"] = "second read of this code, to test whether per-code steps repeat"
        fills.append(f)
    for c in REPEAT2_CODES:
        f = fill("white", c)
        f["fill_id"] = f"rep2_white_{c:03d}"
        f["note"] = "third read of this dim code (dot ladder under a code-30 background)"
        fills.append(f)
    fills += [fill(ch, c) for ch in ("red", "green", "blue") for c in PRIMARY_CODES]
    fills += [{"fill_id": f"black_{WAVELENGTH[ch]}", "rgba8": [0, 0, 0, 255], "wavelength_nm": WAVELENGTH[ch],
               "note": f"offset for {ch} fills, read at their meter wavelength"} for ch in ("red", "green", "blue")]
    random.Random(seed).shuffle(fills)
    out = []
    for i, f in enumerate(fills):
        if i % ref_every == 0:
            out += refs(i // ref_every)
        out.append(f)
    return out


def build_plan(plan_id, seed, range_check):
    if range_check:
        fills = refs(0) + [fill("white", c) for c in RANGE_CHECK_CODES] + refs(1)
        meter = {"model": "PM100USB", "serial_expected": "M01326168", "range_upper_W": 0.0178, "lowpass": True,
                 "note": "17.8 mW range on purpose: compare with the ladder's 1.78 mW readings at the same codes."}
    else:
        fills = ladder_fills(seed)
        meter = {"model": "PM100USB", "serial_expected": "M01326168", "range_upper_W": 0.00178, "lowpass": True,
                 "note": "DLP light is pulsed: FIXED range above the pulse peaks, low-pass ON. 1.78 mW read the "
                         "wet arena 1 white (825 uW) and the bare acrylic (961 uW) consistently on 2026-10-24/25."}
    return {
        "schema_id": "specsail.power_meter_plan",
        "schema_version": 1,
        "plan_id": plan_id,
        "rig_id": "omnifin0",
        "canvas_name": "shadow",
        "arena_ids": ["arena_1", "arena_2", "arena_3", "arena_4"],
        "positions": [{"position_id": "p1_arena_1_wet_center", "arena_id": "arena_1"}],
        "drift_fill": {"fill_id": "white_drift", "rgba8": [255, 255, 255, 255], "wavelength_nm": 550,
                       "note": NOTE["white"]},
        "fills": fills,
        "readings_per_fill": 10,
        "average_count": 100,
        "settle_s": 1.5,
        "sensor": {"model": "S130VC", "serial_expected": "260706125", "aperture_diameter_mm": 9.5,
                   "aperture_provenance": "S130C family spec; S130VC unconfirmed", "nd_filter": "open"},
        "meter": meter,
        "notes": [
            "240 Hz check: omnifin0 output DP-2 1920x1080 @ 240 Hz and Citrus rendering 240 frames/s (rig.yml rev 12, "
            "events e7/e8; rig GUI 66aabf8 or newer). Every earlier SpecSail curve is at 119.88 Hz output and 120 "
            "rendered. Record the GUI commit and binary sha256, the live xrandr mode, xrandr --verbose Gamma/CTM for "
            "DP-2, and a read-only RS-232 picture-state read in the run log before the run.",
            "Projector: Brightness 50, Contrast 30, Picture Mode User, source HDMI (as restored 2026-11-10 15:32Z). "
            "Nothing on the projector is changed for this run.",
            "Arena 1 centre, experiment state: disc wet on both faces and topped up, acrylic cleaned; sensor with "
            "Parafilm, an air gap above the water, same support as the 2026-10-27 map p1. All four arenas show the "
            "same fill (canvas_fill), the outside canvas black.",
            "Room lights off; IR arrays (PDU 7, 8) off; nothing else on the shelf.",
            f"Order shuffled with seed {seed}; references every 20 fills.",
            "Pass: white fractions of white 255 (net of black) within 1% of the 120 Hz curve at codes 32-255 and "
            "within 3% at codes 8-31; black/white within 5%. Per-code steps: say whether pass 1 and the rep_/rep2_ "
            "passes agree, and whether the pattern matches 2026-10-24.",
        ],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out")
    ap.add_argument("--seed", type=int, default=20261111)
    ap.add_argument("--range-check", action="store_true")
    args = ap.parse_args(argv)
    plan_id = ("omnifin0_pm_arena1_240hz_range_check_20261111" if args.range_check
               else "omnifin0_pm_arena1_240hz_dim_ladder_20261111")
    plan = build_plan(plan_id, args.seed, args.range_check)
    Path(args.out).write_text(json.dumps(plan, indent=1) + "\n")
    n = len(plan["fills"])
    print(f"{args.out}: {plan_id}, {n} fills (+2 drift), about {(n + 2) * 2.0 / 60:.1f} min")
    return 0


if __name__ == "__main__":
    sys.exit(main())
