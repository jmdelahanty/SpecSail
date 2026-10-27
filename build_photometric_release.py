"""
Build a photometric commissioning release from sealed power-meter sessions.

A release records how much light the projector puts on each arena per drive code, under stated projector
settings and light path. Citrus H5s seal a reference to it (release_id + sha256); Palette resolves it by
digest. Design: "Photometric Commissioning Release" (Claude Doc WCDhrVcrdfXonwZ8A8tPwE).

Usage:
    python build_photometric_release.py --release-id omnifin0_shadow_photometric_r1 \
        --valid-from 2026-10-28T00:00:00Z --map RUN_DIR [--map RUN_DIR ...] --sweep RUN_DIR \
        [--scatter SCATTER_DIR] --settings-base runs/projector_settings_20261019/settings_as_found.json \
        [--settings-change runs/projector_settings_20261024/settings_change.json ...] \
        [--light-path layer=event_id ...] [--out runs/releases]

Inputs:
- map: power_session bundles with one or more positions per arena (fill ids white_NNN / red_NNN /
  green_NNN / blue_NNN / black, references refNN_white_255 / refNN_black, drift white_drift_start/_end).
  Each position is black-subtracted and drift-corrected on its own white references, then positions of
  the same arena are averaged.
- sweep: the arena 1 code sweep (every code 0-255 per channel) that gives the curve shape. Each arena's
  measured fractions of code 255 are compared with it; when they agree within --shape-tolerance at codes
  >= 16, that arena's 256-code table is the sweep shape (shape_source "arena_1_sweep").
- scatter: a pm_scatter_matrix.py result (optional).

Output: <out>/<release_id>.json, the canonical bytes (UTF-8 JSON, keys sorted, no whitespace, no NaN),
and <release_id>.json.sha256. The canonicalization is provisional until the agent-contracts note fixes it.
"""

import argparse
import csv
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from calibration_run import git_identity, sha256_file
from pm_code_sweep import load_sweep

SCHEMA_ID = "specsail.photometric_commissioning_release"
SCHEMA_VERSION = 1
CHANNELS = ("white", "red", "green", "blue")
REPO_DIR = Path(__file__).resolve().parent


def canonical_bytes(obj):
    """Provisional canonical form: sorted keys, compact separators, UTF-8, NaN refused."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def parse_fill(fill_id):
    """(channel, code) for a measured fill, None for references and drift fills."""
    if fill_id == "black":
        return ("black", 0)
    parts = fill_id.split("_")
    if len(parts) == 2 and parts[0] in CHANNELS and parts[1].isdigit():
        return (parts[0], int(parts[1]))
    return None


def load_session(run_dir):
    run_dir = Path(run_dir)
    session_path = run_dir / "power_meter" / "session.json"
    summary_path = run_dir / "power_meter" / "summary.csv"
    session = json.loads(session_path.read_text())
    if session.get("outcome") != "completed":
        raise ValueError(f"{run_dir.name}: outcome {session.get('outcome')!r}, only completed sessions go in a release")
    builds = {json.dumps(r["scene"]["status"].get("citrus_build"), sort_keys=True)
              for r in session["records"] if isinstance(r.get("scene", {}).get("status"), dict)}
    source = {
        "run_id": session["run_id"], "path": run_dir.name, "plan_id": session["plan"]["plan_id"],
        "plan_sha256": session["plan_sha256"], "session_json_sha256": sha256_file(session_path),
        "summary_csv_sha256": sha256_file(summary_path) if summary_path.exists() else None,
        "started_utc": session["started_utc"], "finished_utc": session["finished_utc"],
        "specsail_commit": session["specsail"]["commit"], "specsail_dirty": session["specsail"]["dirty"],
        "citrus_builds": [json.loads(b) for b in sorted(builds)],
        "operator": session["operator"], "meter_settings": session["instrument"].get("meter_settings"),
        "sensor_serial": (session["instrument"].get("sensor_info") or {}).get("serial"),
        "meter_serial": (session["instrument"].get("meter_idn") or {}).get("serial"),
    }
    return session, source


def position_nets(records):
    """
    Net power per fill at one position: black-subtracted and scaled to the position's mean white.

    Black readings are grouped by meter wavelength and interpolated in measurement order; each fill uses
    the black read at its own wavelength, or the 550 nm black when there is none (flagged). White
    references (drift fills and refNN_white_255) are interpolated the same way.
    Returns ({(channel, code): net_W}, drift info).
    """
    W = np.array([r["mean_W"] for r in records])
    idx = np.arange(len(records))
    blacks = {}
    for i, r in enumerate(records):
        if r["role"] == "black":
            blacks.setdefault(r["wavelength_nm"], []).append(i)
    black_at = {wl: np.interp(idx, ii, W[ii]) for wl, ii in blacks.items()}
    wi = np.array([i for i, r in enumerate(records)
                   if r["role"] in ("drift_start", "drift_end") or r["fill_id"].endswith("white_255")
                   and r["fill_id"].startswith("ref")])
    black550 = black_at[550]
    wref = W[wi] - black550[wi]
    white = np.interp(idx, wi, wref)
    w0 = wref.mean()
    nets, black_source = {}, {}
    for i, r in enumerate(records):
        key = parse_fill(r["fill_id"])
        if key is None or key[0] == "black":
            continue
        own = r["wavelength_nm"] in black_at
        nets[key] = float((W[i] - black_at[r["wavelength_nm"] if own else 550][i]) * w0 / white[i])
        black_source[key[0]] = "own_wavelength" if own else "550nm"
    b = W[blacks[550]]
    drift = {"white_refs": len(wi), "white_first_W": float(wref[0]), "white_last_W": float(wref[-1]),
             "white_peak_to_peak_fraction": float(np.ptp(wref) / wref.mean()),
             "black_550_mean_W": float(b.mean()), "black_550_peak_to_peak_W": float(np.ptp(b)),
             "black_source": black_source}
    return nets, drift


def fit_offset_gamma(codes, frac, min_code=8):
    """Grid fit frac = ((code - c0)/(255 - c0))^gamma on codes >= min_code. Returns c0, gamma, max residual."""
    codes, frac = np.asarray(codes, float), np.asarray(frac, float)
    m = codes >= min_code
    c, f = codes[m], frac[m]
    best = None
    for c0 in np.arange(-5.0, 10.0001, 0.1):
        base = np.clip((c - c0) / (255 - c0), 0, None)
        for g in np.arange(1.8, 2.8001, 0.005):
            e = np.sum((f - base ** g) ** 2)
            if best is None or e < best[0]:
                best = (e, c0, g)
    _, c0, g = best
    res = f - np.clip((c - c0) / (255 - c0), 0, None) ** g
    return {"c0": round(float(c0), 2), "gamma": round(float(g), 4), "max_residual_fraction": float(np.abs(res).max()),
            "fit_min_code": min_code}


def sweep_shape(sweep_dir):
    """
    Per channel: 256 fractions of code 255 from the arena 1 code sweep, zeroed on the channel's own code 0.

    The sweep's black references are read at 550 nm; a channel's code 0 is the same black light read at
    that channel's meter wavelength, so it is the right zero for that channel.
    """
    sweep = load_sweep(sweep_dir)
    shape = {}
    for ch, (codes, net) in sweep["curves"].items():
        net = net - net[codes == 0][0]
        full = net[codes == 255][0]
        table = np.zeros(256)
        table[codes] = net / full
        shape[ch] = table
    return shape


def arena_entries(map_sessions, shape, area_cm2, tolerance):
    by_arena = {}
    positions = []
    for session in map_sessions:
        recs = session["records"]
        for pid in dict.fromkeys(r["position_id"] for r in recs):
            prec = [r for r in recs if r["position_id"] == pid]
            nets, drift = position_nets(prec)
            arena = prec[0]["arena_id"]
            by_arena.setdefault(arena, []).append(nets)
            positions.append({"position_id": pid, "arena_id": arena, "run_id": session["run_id"],
                              "white_255_net_W": nets.get(("white", 255)), **drift})
    arenas = {}
    for arena, sets in sorted(by_arena.items()):
        keys = sorted(set.intersection(*[set(s) for s in sets]))
        mean = {k: float(np.mean([s[k] for s in sets])) for k in keys}
        whites = [s[("white", 255)] for s in sets if ("white", 255) in s]
        entry = {"positions": len(sets),
                 "placement_spread_fraction": float(np.ptp(whites) / np.mean(whites)) if len(whites) > 1 else None,
                 "channels": {}}
        for ch in CHANNELS:
            if (ch, 255) not in mean:
                continue
            level = mean[(ch, 255)]
            pts = sorted((c, mean[(k, c)] / level) for (k, c) in mean if k == ch)
            codes = [c for c, _ in pts]
            fracs = [f for _, f in pts]
            dev = [f / shape[ch][c] - 1 for c, f in pts if c >= 16 and c != 255 and shape[ch][c] > 0]
            max_dev = float(max(abs(d) for d in dev)) if dev else None
            shared = max_dev is not None and max_dev <= tolerance
            ch_entry = {
                "level_255_net_W": level,
                "level_255_irradiance_uW_per_cm2": level * 1e6 / area_cm2,
                "measured_codes": codes,
                "measured_fraction_of_255": fracs,
                "shape_check": {"compared_codes": len(dev), "max_abs_deviation_from_sweep": max_dev,
                                "tolerance": tolerance, "min_code": 16},
                "shape_source": "arena_1_sweep" if shared else "measured_codes_only",
                "table_fraction_of_255": [float(x) for x in shape[ch]] if shared else None,
            }
            if ch == "white" and len(codes) >= 6:
                ch_entry["fit"] = fit_offset_gamma(codes, fracs)
            entry["channels"][ch] = ch_entry
        arenas[arena] = entry
    return arenas, positions


def projector_state(base_path, change_paths):
    base = json.loads(Path(base_path).read_text())
    effective = {}

    def walk(node, prefix):
        for k, v in node.items():
            path = f"{prefix}.{k}" if prefix else k
            if k in ("photo", "note") or k.endswith("_note") or k.endswith("_source"):
                continue
            if isinstance(v, dict):
                walk(v, path)
            else:
                effective[path] = {"value": v, "source": "menu_photo", "as_of": base.get("recorded_utc_date")}
    for section in ("input", "game_and_pic", "display", "installation"):
        if isinstance(base.get(section), dict):
            walk(base[section], section)
        elif section in base:
            effective[section] = {"value": base[section], "source": "menu_photo", "as_of": base.get("recorded_utc_date")}
    changes = []
    for p in change_paths:
        ch = json.loads(Path(p).read_text())
        for c in ch["changes"]:
            effective[c["path"]] = {"value": c["new"], "source": "menu_photo", "as_of": ch["change_date_utc"]}
        for path, value in (ch.get("unchanged_checked_in_photo") or {}).items():
            effective[path] = {"value": value, "source": "menu_photo", "as_of": ch["change_date_utc"]}
        changes.append({"file": Path(p).name, "sha256": sha256_file(p), "change_window_utc": ch.get("change_window_utc"),
                        "changes": ch["changes"], "changed_by": ch.get("changed_by")})
    return {"projector": base.get("projector"), "base": {"file": Path(base_path).name, "sha256": sha256_file(base_path),
                                                         "recorded_utc_date": base.get("recorded_utc_date")},
            "changes": changes, "effective": effective,
            "verification": "menu photos only; unverified until RS-232 read-only polling exists"}


def build(args):
    map_loaded = [load_session(d) for d in args.map]
    sweep_session, sweep_source = load_session(args.sweep)
    area = map_loaded[0][0]["aperture"]["area_cm2"]
    shape = sweep_shape(args.sweep)
    arenas, positions = arena_entries([s for s, _ in map_loaded], shape, area, args.shape_tolerance)
    scatter = None
    sources = [dict(src, role="map") for _, src in map_loaded] + [dict(sweep_source, role="shape_sweep")]
    if args.scatter:
        scatter_dir = Path(args.scatter)
        summary = json.loads((scatter_dir / "summary.json").read_text())
        if summary.get("outcome") != "completed":
            raise ValueError(f"{scatter_dir.name}: outcome {summary.get('outcome')!r}")
        scatter = {"codes": summary["codes"], "wavelength_nm": summary["wavelength_nm"], "matrix": summary["matrix"]}
        sources.append({"role": "scatter", "run_id": summary["run_id"], "path": scatter_dir.name,
                        "summary_json_sha256": sha256_file(scatter_dir / "summary.json"),
                        "readings_jsonl_sha256": sha256_file(scatter_dir / "readings.jsonl")})
    light_path = []
    for item in args.light_path:
        layer, _, event = item.partition("=")
        light_path.append({"layer": layer, "equipment_event_id": event or None})
    limitations = [
        {"flag": "absolute_provisional", "text": "S130VC aperture 9.5 mm is the S130C family spec, unconfirmed; "
                                                  "irradiance scales with it"},
        {"flag": "single_wavelength_meter", "text": "white and gray read at 550 nm, primaries at their peaks; "
                                                     "correct with SpecSail spectra"},
        {"flag": "in_air_sensor", "text": "sensor in air above the water: light trapped in the water by total "
                                          "internal reflection is not measured"},
        {"flag": "no_spectra", "text": "no spectra at this projector setting in this release"},
        {"flag": "projector_settings_unverified", "text": "settings from menu photos; no RS-232 readback"},
        {"flag": "shape_from_sweep_session", "text": f"curve shape from {sweep_source['run_id']} (arena 1); each "
                                                      "arena's measured codes are checked against it (shape_check)"},
    ] + [{"flag": f.partition(":")[0], "text": f.partition(":")[2]} for f in args.limitation]
    release = {
        "schema_id": SCHEMA_ID, "schema_version": SCHEMA_VERSION, "status": args.status,
        "release_id": args.release_id, "rig_id": args.rig, "canvas_name": args.canvas,
        "valid_from_utc": args.valid_from, "supersedes": args.supersedes,
        "built_utc": args.built_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "builder": {"script": Path(__file__).name, **git_identity(REPO_DIR)},
        "projector_state": projector_state(args.settings_base, args.settings_change),
        "light_path": light_path or "not_yet_equipment_events",
        "measurement": {"meter_wavelength_nm": {"white": 550, "red": 629, "green": 530, "blue": 456},
                        "aperture_area_cm2": area, "plane": "arena film plane, sensor face down",
                        "positions": positions},
        "arenas": arenas,
        "scatter": scatter,
        "sources": sources,
        "limitations": limitations,
    }
    return release


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--release-id", required=True)
    ap.add_argument("--rig", default="omnifin0")
    ap.add_argument("--canvas", default="shadow")
    ap.add_argument("--valid-from", required=True, help="UTC, e.g. 2026-10-28T00:00:00Z")
    ap.add_argument("--supersedes", default=None)
    ap.add_argument("--status", default="draft", choices=["draft", "final"])
    ap.add_argument("--map", action="append", required=True)
    ap.add_argument("--sweep", required=True)
    ap.add_argument("--scatter")
    ap.add_argument("--settings-base", required=True)
    ap.add_argument("--settings-change", action="append", default=[])
    ap.add_argument("--light-path", action="append", default=[], help="layer=equipment_event_id")
    ap.add_argument("--limitation", action="append", default=[], help="flag:text")
    ap.add_argument("--shape-tolerance", type=float, default=0.02)
    ap.add_argument("--built-utc", help="fix the build time (tests, reproducible rebuilds)")
    ap.add_argument("--out", default="runs/releases")
    args = ap.parse_args(argv)
    release = build(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.release_id}.json"
    if path.exists():
        print(f"{path} exists; a release is write-once. Choose a new release id.", file=sys.stderr)
        return 1
    data = canonical_bytes(release)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    (out / f"{args.release_id}.json.sha256").write_text(f"{digest}  {path.name}\n")
    print(f"{path}\nsha256 {digest}")
    for arena, e in release["arenas"].items():
        w = e["channels"].get("white", {})
        chk = w.get("shape_check", {})
        dev = chk.get("max_abs_deviation_from_sweep")
        spread = e["placement_spread_fraction"]
        print(f"  {arena}: white 255 {w.get('level_255_net_W', float('nan')) * 1e6:.1f} uW, placement spread "
              f"{'-' if spread is None else f'{spread * 100:.2f}%'}, shape vs sweep "
              f"{'-' if dev is None else f'{dev * 100:.2f}%'} -> {w.get('shape_source')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
