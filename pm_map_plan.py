"""
Write a four-arena power-meter map plan (specsail.power_meter_plan v1) for power_session.py.

Usage:
    python pm_map_plan.py <out.json> [--plan-id ID] [--seed 20261027] [--state wet]
                          [--canvas shadow] [--codes 0,20,30,60,118,128,255] [--primary-codes 255]
                          [--ref-every 20] [--end-refs] [--note TEXT ...]

Per position: gray codes 0-12 every 2, every 8th code 16-248, 255, and the Brightness-11 equivalents and
protocol codes 41, 89, 130, 178, 207; red, green and blue at 64, 128, 178 and 255; black. The order is
shuffled once with the seed, so slow drift does not masquerade as curve shape, and the same order is used
at every position. White 255 and black references every 20 fills track drift and offset (named
refNN_white_255 / refNN_black, as in the code sweep).

--codes and --primary-codes replace the default gray and primary code lists (a short map, for example a
pilot's protocol codes); --canvas names the Citrus canvas; each --note replaces the default notes, so the
plan carries the conditions of the run it is written for (dish, screen, sensor, Parafilm, water depth).

Positions: arenas 1-4, then a lift-and-replace repeat in reverse order (4-1), so a placement repeat and a
time-symmetric drift check come from the same plan.
"""

import argparse
import json
import random
import sys
from pathlib import Path

GRAY_CODES = sorted(set(list(range(0, 13, 2)) + list(range(16, 249, 8)) + [255, 41, 89, 130, 178, 207]))
PRIMARY_CODES = [64, 128, 178, 255]
WAVELENGTH = {"white": 550, "red": 629, "green": 530, "blue": 456}
NOTE = {"white": "single-wavelength placeholder; correct with SpecSail spectra",
        "red": "red LED peak (SpecSail 2026-10-19)",
        "green": "green: broad hump (open-air peak about 523-531 nm); 530 kept for continuity",
        "blue": "blue LED peak (SpecSail 2026-10-19)"}
ARENAS = ["arena_1", "arena_2", "arena_3", "arena_4"]


def fill(channel, code):
    rgba = {"white": [code, code, code], "red": [code, 0, 0], "green": [0, code, 0], "blue": [0, 0, code]}[channel]
    fill_id = "black" if code == 0 else f"{channel}_{code:03d}"
    return {"fill_id": fill_id, "rgba8": rgba + [255], "wavelength_nm": WAVELENGTH[channel],
            "note": "offset: sensor dark + projector black + room light" if code == 0 else NOTE[channel]}


def build_fills(seed, ref_every=20, gray_codes=None, primary_codes=None, end_refs=False):
    # Code 0 is the position's "black", which power_session subtracts from every fill: always present.
    gray_codes = GRAY_CODES if gray_codes is None else sorted(set(gray_codes) | {0})
    primary_codes = PRIMARY_CODES if primary_codes is None else sorted(set(primary_codes))
    fills = [fill("white", c) for c in gray_codes]
    fills += [fill(ch, c) for ch in ("red", "green", "blue") for c in primary_codes]
    # Black read at each primary's meter wavelength: the same light reads differently per wavelength setting.
    fills += [{"fill_id": f"black_{WAVELENGTH[ch]}", "rgba8": [0, 0, 0, 255], "wavelength_nm": WAVELENGTH[ch],
               "note": f"offset for {ch} fills, read at their meter wavelength"} for ch in ("red", "green", "blue")]
    random.Random(seed).shuffle(fills)
    out = []
    for i, f in enumerate(fills):
        if i % ref_every == 0:
            k = i // ref_every
            out.append({"fill_id": f"ref{k:02d}_white_255", "rgba8": [255, 255, 255, 255], "wavelength_nm": 550,
                        "note": "periodic drift reference"})
            out.append({"fill_id": f"ref{k:02d}_black", "rgba8": [0, 0, 0, 255], "wavelength_nm": 550,
                        "note": "periodic offset reference"})
        out.append(f)
    if end_refs:
        k = (len(fills) - 1) // ref_every + 1
        out.append({"fill_id": f"ref{k:02d}_white_255", "rgba8": [255, 255, 255, 255], "wavelength_nm": 550,
                    "note": "periodic drift reference"})
        out.append({"fill_id": f"ref{k:02d}_black", "rgba8": [0, 0, 0, 255], "wavelength_nm": 550,
                    "note": "periodic offset reference"})
    return out


def build_plan(plan_id, seed, state, canvas="shadow", gray_codes=None, primary_codes=None, ref_every=20,
               notes=None, end_refs=False):
    positions = [{"position_id": f"p{i + 1}_{a}_{state}", "arena_id": a} for i, a in enumerate(ARENAS)]
    positions += [{"position_id": f"p{i + 5}_{a}_{state}_lift_and_replace", "arena_id": a}
                  for i, a in enumerate(reversed(ARENAS))]
    return {
        "schema_id": "specsail.power_meter_plan",
        "schema_version": 1,
        "plan_id": plan_id,
        "rig_id": "omnifin0",
        "canvas_name": canvas,
        "arena_ids": ARENAS,
        "positions": positions,
        "drift_fill": {"fill_id": "white_drift", "rgba8": [255, 255, 255, 255], "wavelength_nm": 550,
                       "note": NOTE["white"]},
        "fills": build_fills(seed, ref_every, gray_codes, primary_codes, end_refs),
        "readings_per_fill": 10,
        "average_count": 100,
        "settle_s": 1.5,
        "sensor": {"model": "S130VC", "serial_expected": "260706125", "aperture_diameter_mm": 9.5,
                   "aperture_provenance": "S130C family spec; S130VC unconfirmed", "nd_filter": "open"},
        "meter": {"model": "PM100USB", "serial_expected": "M01326168", "range_upper_W": 0.00178, "lowpass": True,
                  "note": "DLP light is pulsed: FIXED range above the pulse peaks, low-pass ON. 1.78 mW read the "
                          "wet arena 1 white (825 uW) and the bare acrylic (961 uW) consistently on 2026-10-24/25."},
        "notes": list(notes) if notes else [
            "Photometric commissioning release r1: four-arena map, projector Brightness 50 (settings_change.json "
            "of 2026-10-24), Contrast 30, nothing else changed. Photograph the menu before and after.",
            f"Dish state {state.upper()} at every arena, as at arena 1 on 2026-10-24 (step 6): disc in the imaging "
            "shelf, wet on both faces; the sensor in its protection with an air gap, nothing over the sensor face, "
            "same support and height as the dry runs. Describe any difference in the placement note.",
            "Room lights off; IR arrays (PDU 7, 8) off; nothing else on the shelf.",
            f"Order shuffled with seed {seed}; references every 20 fills. Positions p1-p4 arenas 1-4, then p5-p8 "
            "lift-and-replace repeats in reverse order.",
            "Before this plan: push the sensor's sliding ND filter firmly to its open stop and confirm absolute "
            "levels with the disc-out repeatability plan (about 960.8 uW white at arena 1, bare acrylic).",
            "Tests the 2026-10-19 finding that arenas differ only by a scale factor; if it holds, the arena 1 "
            "code sweep gives every arena's curve shape.",
            "Caveat: the sensor is in air above the water, so light trapped in the water by total internal "
            "reflection is not measured.",
        ],
    }


def _codes(text):
    codes = [int(c) for c in text.split(",") if c.strip()]
    if not codes or any(not 0 <= c <= 255 for c in codes):
        raise argparse.ArgumentTypeError(f"codes must be 0-255: {text!r}")
    return codes


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out")
    ap.add_argument("--plan-id", default="omnifin0_pm_4arena_wet_map_b50_20261027")
    ap.add_argument("--seed", type=int, default=20261027)
    ap.add_argument("--state", default="wet", choices=["wet", "dry"])
    ap.add_argument("--canvas", default="shadow")
    ap.add_argument("--codes", type=_codes, help="gray codes, comma separated (default: the full map list)")
    ap.add_argument("--primary-codes", type=_codes, help="red/green/blue codes, comma separated")
    ap.add_argument("--ref-every", type=int, default=20)
    ap.add_argument("--note", action="append", help="plan note (repeat); replaces the default notes")
    ap.add_argument("--end-refs", action="store_true",
                    help="also end with a white/black reference pair, so a short map has a drift check per position")
    args = ap.parse_args(argv)
    plan = build_plan(args.plan_id, args.seed, args.state, args.canvas, args.codes, args.primary_codes,
                      args.ref_every, args.note, args.end_refs)
    Path(args.out).write_text(json.dumps(plan, indent=1) + "\n")
    n = len(plan["fills"])
    print(f"{args.out}: {len(plan['positions'])} positions x {n} fills (+2 drift) = "
          f"{len(plan['positions']) * (n + 2)} readings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
