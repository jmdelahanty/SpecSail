"""
Build the SpecSail run catalog (specsail.run_index v1) for a runs folder.

Usage:
    python build_run_index.py <runs_dir> --annotations <annotations.json> --rig-events <events.yml>
                              [--rig-events-source "branch@commit"] [--groups-root /groups/...]
                              [--generated-at 2026-10-28T00:00:00Z] [--out <runs_dir>/catalog/runs_index.json]

Nothing is moved or renamed: the index points at bundles where they are. It holds what each bundle says
about itself (plan, positions, fills, the scene geometry Citrus reported, instruments, file digests) and the
hand-kept annotations (status, group, sensor per position, links, corrections, notes). Derived results are
left out; readers compute them from each bundle's summary files.

Derivations, each overridable in the annotations:
- status from the bundle outcome (completed -> primary, interrupted, failed);
- position role from the position id (bare / with_material / film_on / film_off / grid / sweep / ...);
- the black fill for every measured fill (own wavelength, default black, or own code 000 for sweeps);
- the projector Brightness from the rig event e1 window, and active rig conditions from condition events;
- the display state at the run start: the installed rig_geometry_revision (from the annotations' rig_installs
  table), the projector output refresh rate (display_mode events) and the Citrus render rate
  (stimulus_render_rate_hz events, with any exact-time correction);
- log_ref from every run log that names the run.

Writes canonical JSON (sorted keys, indent 1) and <out>.sha256.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_ID = "specsail.run_index"
SCHEMA_VERSION = 1
REPO_DIR = Path(__file__).resolve().parent
KEY_FILES = {
    "power_meter_session": ["power_meter/session.json", "power_meter/summary.csv"],
    "spectral_capture": ["capture_context.json", "run_plan.json"],
    "scatter_matrix": ["summary.json", "readings.jsonl"],
    "scene_hold": ["events.jsonl", "current.json"],
}
ROLE_RULES = [  # (regex on the position id, role); first match wins
    (r"parafilm_off|film_off", "film_off"),
    (r"^f\d+(_|$)", "film_on"),
    (r"^b\d+(_|$)", "film_off"),
    (r"WITHOUT|BARE|bare_acrylic", "bare"),
    (r"WITH_", "with_material"),
    (r"(^|_)g\d\d_", "grid"),
    (r"^d\d+_(OPEN|open)", "dark_split_open"),
    (r"^d\d+_(COVERED|covered)", "dark_split_covered"),
    (r"^d\d+_(CARD|card)", "dark_split_card"),
    (r"^r\d+(_|$)", "placement_repeat"),
    (r"^p\d+_", "sweep"),
    (r"^w\d+_", "placement_repeat"),
]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def canonical_bytes(obj):
    return (json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode()


def bundle_digest(bundle):
    """sha256 over the sorted (relative path, file sha256) lines of every file in the bundle."""
    lines = []
    count = size = 0
    for p in sorted(bundle.rglob("*")):
        if p.is_file():
            lines.append(f"{p.relative_to(bundle).as_posix()}  {sha256_file(p)}\n")
            count += 1
            size += p.stat().st_size
    return {"sha256": hashlib.sha256("".join(lines).encode()).hexdigest(), "files": count, "bytes": size}


def key_files(bundle, kind):
    out = []
    for rel in KEY_FILES.get(kind, []):
        p = bundle / rel
        if p.is_file():
            out.append({"path": rel, "sha256": sha256_file(p), "bytes": p.stat().st_size})
    return out


def parse_utc(s):
    if not s:
        return None
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


# ---------- rig events (a small reader for the fields used here; the file is pancakebatter's) ----------

def read_events(path):
    """Minimal parse of rigs/<rig>/events.yml: event_id, kind, setting, old/new, windows, condition ids, arenas."""
    events, cur = [], None
    for line in Path(path).read_text().splitlines():
        m = re.match(r"\s*-\s+event_id:\s*(\S+)", line)
        if m:
            cur = {"event_id": m.group(1)}
            events.append(cur)
            continue
        if cur is None:
            continue
        m = re.match(r"\s{4}(\w+):\s*(.*?)\s*(#.*)?$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip().strip('"')
        if key in ("kind", "setting", "old", "new", "at_precision", "not_before", "not_after", "at",
                   "condition_id", "item", "layer", "condition", "corrects"):
            cur[key] = val
        elif key == "arenas":
            cur[key] = [a.strip() for a in val.strip("[]").split(",") if a.strip()]
    return events


def projector_state(events, start):
    """Brightness at the run start from the setting_changed window; Contrast from the 2026-10-19 baseline."""
    state = {"contrast": 30, "contrast_source": "projector_settings_20261019/settings_as_found.json",
             "brightness": None, "events": [], "evidence": []}
    for e in events:
        if e.get("kind") == "setting_changed" and e.get("setting") == "game_and_pic.brightness":
            nb, na = parse_utc(e.get("not_before")), parse_utc(e.get("not_after"))
            state["events"].append(e["event_id"])
            if start and nb and start <= nb:
                state["brightness"] = int(e["old"])
            elif start and na and start >= na:
                state["brightness"] = int(e["new"])
            else:
                state["brightness"] = None
                state["brightness_note"] = f"inside the {e['event_id']} window; unknown"
    state["evidence"] = [p for p in ("projector_settings_20261019", "projector_settings_20261024",
                                     "projector_settings_20261027")]
    return state


def _rate(val, key=None):
    """A rate from an event old/new value: a bare number, or a flow map holding `key`."""
    if val is None:
        return None
    m = re.search(rf"{key}:\s*([\d.]+)", val) if key else re.fullmatch(r"\s*([\d.]+)\s*", val)
    return float(m.group(1)) if m else None


def _at_rate(events, start, setting, key=None):
    """Value of one setting_changed rate at `start`: old before the change, new after, None inside its window."""
    out = {"hz": None, "events": [], "basis": None}
    corrections = {e.get("corrects"): e for e in events if e.get("kind") == "correction"}
    for e in events:
        if e.get("kind") != "setting_changed" or e.get("setting") != setting:
            continue
        out["events"].append(e["event_id"])
        fix = corrections.get(e["event_id"])
        if fix and fix.get("at_precision") == "exact" and fix.get("at"):
            nb = na = parse_utc(fix["at"])
            out["events"].append(fix["event_id"])
        elif e.get("at_precision") == "exact" and e.get("at"):
            nb = na = parse_utc(e["at"])
        else:
            nb, na = parse_utc(e.get("not_before")), parse_utc(e.get("not_after"))
        if start is None or nb is None or na is None:
            out.update(hz=None, basis=f"{e['event_id']}: no usable time")
        elif start < nb:
            out.update(hz=_rate(e.get("old"), key), basis=f"before {e['event_id']}")
        elif start >= na:
            out.update(hz=_rate(e.get("new"), key), basis=f"after {e['event_id']}")
        else:
            out.update(hz=None, basis=f"inside the {e['event_id']} window; unknown")
    return out


def display_state(events, start, installs):
    """Rig revision, projector output refresh rate and Citrus render rate in force at the run start."""
    rev = {"revision": None, "at_most": None, "installed_utc": None, "rig_sha256": None, "basis": None}
    rows = sorted((r for r in installs or [] if r.get("installed_utc")), key=lambda r: r["installed_utc"])
    if start is not None and rows:
        before = [r for r in rows if parse_utc(r["installed_utc"]) <= start]
        if before:
            r = before[-1]
            rev.update(revision=r["revision"], installed_utc=r["installed_utc"], rig_sha256=r.get("sha256"),
                       basis="last rig_installs entry at or before the run start")
        else:
            rev.update(at_most=rows[0]["revision"] - 1,
                       basis=f"before the rev {rows[0]['revision']} install ({rows[0]['installed_utc']})")
    return {"rig_geometry_revision": rev,
            "output_refresh_hz": _at_rate(events, start, "display_mode", key="refresh_rate_hz"),
            "citrus_render_rate_hz": _at_rate(events, start, "stimulus_render_rate_hz")}


def conditions(events, start, arenas):
    out = []
    for e in events:
        if e.get("kind") != "condition_observed":
            continue
        at = parse_utc((e.get("at") or "") + ("T00:00:00Z" if len(e.get("at") or "") == 10 else ""))
        on_or_before_end = at.replace(hour=23, minute=59, second=59) if at else None
        status = "active" if start and on_or_before_end and start.date() >= at.date() else "possibly_active"
        affected = sorted(set(e.get("arenas") or []) & set(arenas or []))
        out.append({"condition_id": e.get("condition_id"), "event_id": e["event_id"], "layer": e.get("layer"),
                    "condition": e.get("condition"), "arenas": e.get("arenas"), "status": status,
                    "affects_measured_arenas": affected,
                    "note": None if status == "active" else
                    f"observed on or before {e.get('at')}; whether present at this run is unknown"})
    return out


# ---------- log references ----------

def log_index(runs_dir):
    """{run_id: [{path, heading}]} for every run id named in a markdown log under runs_dir."""
    logs = []
    for p in sorted(runs_dir.rglob("*.md")):
        if "catalog" in p.parts:
            continue
        heading, lines = None, []
        for line in p.read_text(errors="replace").splitlines():
            if line.startswith("#"):
                heading = line.lstrip("#").strip()
            lines.append((heading, line))
        logs.append((p.relative_to(runs_dir).as_posix(), lines))
    return logs


def log_refs(logs, run_id):
    out, seen = [], set()
    for path, lines in logs:
        for heading, line in lines:
            if run_id in line and (path, heading) not in seen:
                seen.add((path, heading))
                out.append({"path": path, "heading": heading})
    return out


# ---------- positions, fills, sensor ----------

def derive_role(pid):
    for rx, role in ROLE_RULES:
        if re.search(rx, pid):
            return role
    return "measurement"


def apply_rules(base, rules, pid):
    out = dict(base)
    for rule in rules or []:
        if re.search(rule["match"], pid):
            out.update(rule["set"])
    return out


def nearest_ref(fills, fid):
    """The refNN_black closest to fid in plan order (the plan's run order)."""
    order = [f["fill_id"] for f in fills]
    i = order.index(fid)
    refs = [(abs(j - i), j, b) for j, b in enumerate(order) if re.match(r"ref\d+_black$", b)]
    return min(refs)[2] if refs else None


def black_rules(fills):
    """For each non-black fill: the fill id that zeros it and the rule used."""
    by_id = {f["fill_id"]: f for f in fills}
    blacks = {f["fill_id"]: f for f in fills if list(f["rgba8"][:3]) == [0, 0, 0]}
    own_zero = {}
    for f in fills:
        m = re.match(r"(white|red|green|blue)_000$", f["fill_id"])
        if m:
            own_zero[m.group(1)] = f["fill_id"]
    out = []
    for f in fills:
        fid = f["fill_id"]
        if fid in blacks:
            out.append({"fill_id": fid, "rgba8": f["rgba8"], "wavelength_nm": f.get("wavelength_nm"),
                        "is_black": True})
            continue
        ch = fid.split("_")[0]
        rule, zero = None, None
        m = re.match(r"(ref\d+)_", fid)
        if m and f"{m.group(1)}_black" in blacks:
            rule, zero = "same_block_ref_black", f"{m.group(1)}_black"
        elif ch in own_zero:
            rule, zero = "own_code_000", own_zero[ch]
        else:
            same_wl = [b for b, bf in blacks.items() if bf.get("wavelength_nm") == f.get("wavelength_nm")
                       and not b.startswith("ref")]
            if same_wl:
                rule, zero = "own_wavelength", sorted(same_wl, key=lambda b: (b != "black", b))[0]
            elif "black" in blacks:
                rule, zero = "default_black", "black"
            elif any(b.startswith("ref") for b in blacks):
                rule, zero = "nearest_periodic_ref_black", nearest_ref(fills, fid)
        out.append({"fill_id": fid, "rgba8": f["rgba8"], "wavelength_nm": f.get("wavelength_nm"),
                    "is_black": False, "black_fill": zero, "black_rule": rule})
    return out


def scene_geometry(records, pid, arena, status_key=("scene", "status")):
    for r in records:
        if r.get("position_id") != pid:
            continue
        st = r
        for k in status_key:
            st = (st or {}).get(k) or {}
        cf = st.get("canvas_fill") or {}
        arena_geo = next((a for a in cf.get("arenas") or [] if a.get("arena_id") == arena), None)
        target = next((t for t in cf.get("probe_targets") or [] if t.get("target_id") == pid), None)
        if arena_geo or target:
            return {"source": "citrus_reported_at_capture",
                    "arena_center_canvas_px": (arena_geo or {}).get("experimental_area_center_canvas_px"),
                    "pixels_per_mm_projector": (arena_geo or {}).get("pixels_per_mm_projector"),
                    "target_canvas_px": (target or {}).get("canvas_px"),
                    "scale_note": "Citrus reported the canvas-file px/mm (0.06-0.46% low vs the accepted scale, "
                                  "2026-10-27 probe_targets scale note); positional effect negligible"}
    return None


# ---------- bundle readers ----------

def pm_entry(bundle, ann, events):
    s = json.loads((bundle / "power_meter" / "session.json").read_text())
    plan = s["plan"]
    start = parse_utc(s.get("started_utc"))
    sensor_default = (ann.get("sensor") or {})
    positions = []
    for p in plan["positions"]:
        pid = p["position_id"]
        ov = (ann.get("position_overrides") or {}).get(pid, {})
        positions.append({
            "position_id": pid, "arena_id": p["arena_id"], "offset_mm": p.get("offset_mm"),
            "role": ov.get("role") or apply_rules({"role": derive_role(pid)}, ann.get("role_rules"), pid)["role"],
            "group": ov.get("group") or apply_rules({"group": ann.get("default_group")}, ann.get("group_rules"),
                                                    pid)["group"],
            "sensor": apply_rules(sensor_default, ann.get("sensor_rules"), pid),
            "geometry": scene_geometry(s["records"], pid, p["arena_id"]),
        })
    fills = list(plan["fills"]) + ([plan["drift_fill"]] if plan.get("drift_fill") else [])
    inst = s.get("instrument") or {}
    return {
        "kind": "power_meter_session", "started_utc": iso(start), "finished_utc": iso(parse_utc(s.get("finished_utc"))),
        "outcome": s.get("outcome"), "error": s.get("error"), "rig_id": plan.get("rig_id"),
        "canvas": plan.get("canvas_name"), "arena_ids": sorted({p["arena_id"] for p in plan["positions"]}),
        "plan_id": plan.get("plan_id"), "plan_sha256": s.get("plan_sha256"),
        "citrus_build": next(((r.get("scene") or {}).get("status") or {}).get("citrus_build", {}).get("git_commit_hash")
                             for r in s["records"][:1]) if s["records"] else None,
        "specsail": {k: (s.get("specsail") or {}).get(k) for k in ("commit", "dirty")},
        "instruments": {"meter": (inst.get("meter_idn") or {}).get("serial"),
                        "sensor": (inst.get("sensor_info") or {}).get("serial"),
                        "meter_settings": inst.get("meter_settings"),
                        "aperture_mm": (s.get("aperture") or {}).get("diameter_mm")},
        "positions": positions, "fills": black_rules(fills),
        "projector_state": projector_state(events, start),
        "conditions": conditions(events, start, sorted({p["arena_id"] for p in plan["positions"]})),
    }


def sp_entry(bundle, ann, events):
    c = json.loads((bundle / "capture_context.json").read_text())
    cu = c.get("captured_utc")
    if isinstance(cu, dict):
        cu = cu.get("start") or next(iter(cu.values()), None)
    start = parse_utc(cu)
    plan = c.get("plan") or {}
    rp_path = bundle / "run_plan.json"
    rp = json.loads(rp_path.read_text()) if rp_path.is_file() else {}
    arenas = rp.get("arena_ids") or []
    obs = c.get("probe_observations") or []
    positions = []
    for p in rp.get("positions", []):
        pid = p["position_id"]
        ov = (ann.get("position_overrides") or {}).get(pid, {})
        positions.append({
            "position_id": pid, "arena_id": p.get("arena_id"), "offset_mm": p.get("offset_mm"),
            "role": ov.get("role") or apply_rules({"role": "measurement"}, ann.get("role_rules"), pid)["role"],
            "group": ov.get("group") or ann.get("default_group"),
            "sensor": apply_rules(ann.get("sensor") or {}, ann.get("sensor_rules"), pid),
            "geometry": scene_geometry(obs, pid, p.get("arena_id"), status_key=("placement_scene_status",)),
        })
    return {
        "kind": "spectral_capture", "started_utc": iso(start), "outcome": c.get("outcome"), "error": c.get("error"),
        "rig_id": c.get("rig_id"), "canvas": c.get("canvas_name"), "arena_ids": arenas,
        "plan_id": plan.get("plan_id") or rp.get("plan_id"), "plan_sha256": plan.get("sha256"),
        "citrus_build": (c.get("citrus_build") or {}).get("git_commit_hash"),
        "instruments": {"spectrometer": rp.get("spectrometer_serial")},
        "target_plane": c.get("target_plane"), "measurand": c.get("measurand"),
        "positions": positions,
        "projector_state": projector_state(events, start),
        "conditions": conditions(events, start, arenas),
    }


def scatter_entry(bundle, ann, events):
    s = json.loads((bundle / "summary.json").read_text())
    first = json.loads((bundle / "readings.jsonl").read_text().splitlines()[0])
    start = parse_utc(first.get("utc"))
    arenas = first.get("arenas") or []
    return {"kind": "scatter_matrix", "started_utc": iso(start), "outcome": s.get("outcome"), "error": s.get("error"),
            "rig_id": "omnifin0", "arena_ids": arenas, "codes": s.get("codes"), "receivers": s.get("receivers"),
            "instruments": {"meter": (first.get("meter_idn") or {}).get("serial"),
                            "sensor": (first.get("sensor_info") or {}).get("serial")},
            "citrus_build": (first.get("citrus_build") or {}).get("git_commit_hash"),
            "black_rule": "BLACK state (canvas_fill 0) at the same receiver, same meter wavelength",
            "projector_state": projector_state(events, start), "conditions": conditions(events, start, arenas)}


def hold_entry(bundle, ann, events):
    ev = [json.loads(line) for line in (bundle / "events.jsonl").read_text().splitlines() if line.strip()]
    started = next((e for e in ev if e["event"] == "started"), {})
    sealed = next((e for e in ev if e["event"] == "sealed"), {})
    start = parse_utc(started.get("utc"))
    states = [{"step": e.get("step", e.get("index", 0) + 1), "state": e["state"], "scene_revision": e.get("scene_revision"),
               "content_fingerprint": e.get("content_fingerprint"), "presented_utc": e.get("presented_utc")}
              for e in ev if e["event"] == "presented"]
    return {"kind": "scene_hold", "started_utc": iso(start), "finished_utc": iso(parse_utc(sealed.get("utc"))),
            "outcome": sealed.get("outcome"), "error": sealed.get("error"), "rig_id": "omnifin0",
            "arena_ids": started.get("arenas"),
            "citrus_build": (started.get("citrus_build") or {}).get("git_commit_hash"),
            "states_presented": states, "projector_state": projector_state(events, start),
            "conditions": conditions(events, start, started.get("arenas") or [])}


def discover(runs_dir):
    """[(run_id, relative path, reader kind)] for every bundle and evidence folder."""
    out = []
    for d in sorted(runs_dir.iterdir()):
        name = d.name
        if name in ("catalog",):
            continue
        if d.is_dir() and (d / "power_meter" / "session.json").is_file():
            out.append((name, name, "power_meter_session"))
        elif d.is_dir() and (d / "capture_context.json").is_file():
            out.append((name, name, "spectral_capture"))
        elif d.is_dir() and name in ("pm_scatter", "scene_hold"):
            for sub in sorted(d.iterdir()):
                if sub.is_dir():
                    out.append((sub.name, f"{name}/{sub.name}",
                                "scatter_matrix" if name == "pm_scatter" else "scene_hold"))
        elif d.is_dir() and name.startswith("projector_settings_"):
            out.append((name, name, "projector_settings"))
        elif d.is_dir() and name.startswith("camera_flatfield_"):
            out.append((name, name, "camera_flatfield"))
        elif d.is_dir() and name == "plans":
            out.append((name, name, "plans"))
        elif d.is_dir() and (d / "RUN_LOG.md").is_file():
            out.append((name, name, "run_log"))
        elif d.is_dir():
            out.append((name, name, "evidence"))
        elif d.is_file():
            out.append((name, name, "loose_file"))
    return out


READERS = {"power_meter_session": pm_entry, "spectral_capture": sp_entry,
           "scatter_matrix": scatter_entry, "scene_hold": hold_entry}
DEFAULT_STATUS = {"completed": "primary", "interrupted": "interrupted", "failed": "failed"}


def build(runs_dir, annotations, events, rig_events_ref, groups_root, generated_at):
    runs_dir = Path(runs_dir)
    logs = log_index(runs_dir)
    entries, unannotated = [], []
    for run_id, rel, kind in discover(runs_dir):
        bundle = runs_dir / rel
        ann = annotations.get("runs", {}).get(run_id, {})
        if not ann and kind in READERS:
            unannotated.append(run_id)
        e = READERS[kind](bundle, ann, events) if kind in READERS else {"kind": kind}
        if kind in READERS:
            e["display_state"] = display_state(events, parse_utc(e.get("started_utc")),
                                               annotations.get("rig_installs"))
        if bundle.is_dir():
            e["digest"] = bundle_digest(bundle)
            e["key_files"] = key_files(bundle, kind)
        else:
            e["digest"] = {"sha256": sha256_file(bundle), "files": 1, "bytes": bundle.stat().st_size}
        e.update({
            "run_id": run_id, "path": rel, "groups_path": f"{groups_root}/{rel}" if groups_root else None,
            "status": ann.get("status") or DEFAULT_STATUS.get(e.get("outcome"), "evidence" if kind not in READERS
                                                                 else "unknown"),
            "group": ann.get("group"), "state": ann.get("state"), "material": ann.get("material"),
            "links": ann.get("links") or {}, "corrections": ann.get("corrections") or [],
            "notes": ann.get("notes"), "log_ref": ann.get("log_ref") or log_refs(logs, run_id),
        })
        for k in ("states", "compare_with", "external_paths", "evidence_for"):
            if k in ann:
                e[k] = ann[k]
        entries.append(e)
    for ext in annotations.get("external_entries", []):
        e = {k: v for k, v in ext.items()}
        e.setdefault("kind", "external")
        e.setdefault("links", {})
        e.setdefault("corrections", [])
        e["path"] = None
        e["groups_path"] = ext.get("groups_path")
        e["log_ref"] = ext.get("log_ref") or log_refs(logs, ext["run_id"])
        start = parse_utc(ext.get("started_utc"))
        e["projector_state"] = projector_state(events, start)
        e["conditions"] = conditions(events, start, ext.get("arena_ids") or [])
        e["display_state"] = display_state(events, start, annotations.get("rig_installs"))
        entries.append(e)
    entries.sort(key=lambda e: (e.get("started_utc") or "9999", e["run_id"]))
    index = {
        "schema_id": SCHEMA_ID, "schema_version": SCHEMA_VERSION, "generated_at": generated_at,
        "generator": {"script": "build_run_index.py", "specsail": git_identity_short()},
        "rig_id": annotations.get("rig_id", "omnifin0"),
        "local_root": str(runs_dir), "groups_root": groups_root,
        "references": {"rig_events": rig_events_ref},
        "corrections": annotations.get("corrections", {}),
        "caveats": annotations.get("caveats", {}),
        "rig_installs": annotations.get("rig_installs", []),
        "status_vocabulary": ["primary", "repeat", "superseded", "interrupted", "failed", "mislabelled",
                              "exploratory", "evidence"],
        "role_vocabulary": sorted({r for _, r in ROLE_RULES} | {"measurement"}),
        "runs": entries,
    }
    return index, unannotated


def git_identity_short():
    def git(*a):
        return subprocess.run(["git", "-C", str(REPO_DIR), *a], capture_output=True, text=True).stdout.strip()
    return {"commit": git("rev-parse", "HEAD") or None, "dirty": bool(git("status", "--porcelain"))}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("runs_dir")
    ap.add_argument("--annotations", required=True)
    ap.add_argument("--rig-events", required=True, help="a copy of pancakebatter rigs/<rig>/events.yml")
    ap.add_argument("--rig-events-source", default=None, help="where the copy came from, e.g. branch@commit")
    ap.add_argument("--rig-file", default=None, help="the installed pancakebatter rig file, cited by path and sha256")
    ap.add_argument("--groups-root", default=None)
    ap.add_argument("--generated-at", default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    runs_dir = Path(args.runs_dir).resolve()
    annotations = json.loads(Path(args.annotations).read_text())
    events = read_events(args.rig_events)
    ref = {"path": str(args.rig_events), "source": args.rig_events_source,
           "sha256": sha256_file(args.rig_events), "event_ids": [e["event_id"] for e in events]}
    generated_at = args.generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    index, unannotated = build(runs_dir, annotations, events, ref, args.groups_root, generated_at)
    if args.rig_file:
        rig_text = Path(args.rig_file).read_text()
        rev = re.search(r"rig_geometry_revision:\s*(\d+)", rig_text)
        index["references"]["rig_file"] = {"path": str(args.rig_file), "sha256": sha256_file(args.rig_file),
                                           "rig_geometry_revision": int(rev.group(1)) if rev else None,
                                           "source": args.rig_events_source}
    out = Path(args.out) if args.out else runs_dir / "catalog" / "runs_index.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    data = canonical_bytes(index)
    out.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    out.with_suffix(out.suffix + ".sha256").write_text(f"{digest}  {out.name}\n")
    print(f"{out}: {len(index['runs'])} entries, sha256 {digest}")
    if unannotated:
        print(f"{len(unannotated)} measurement bundles have no annotation (status from outcome only):")
        for r in unannotated:
            print(f"  {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
