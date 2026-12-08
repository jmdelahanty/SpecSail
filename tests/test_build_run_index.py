"""
Tests for build_run_index.py on a small synthetic runs folder.

Run:  pixi run test
"""

import json
import tempfile
import unittest
from pathlib import Path

from build_run_index import black_rules, build, derive_role, display_state, parse_utc, read_events

EVENTS = """schema: {name: rig_events, version: 1}
rig: omnifin0
events:
  - event_id: e1
    kind: setting_changed
    item: projector.benq.x3100i
    setting: game_and_pic.brightness     # comment
    old: 11
    new: 50
    at_precision: window
    not_before: "2026-10-24T20:17:50Z"
    not_after: "2026-10-24T22:04:44Z"
  - event_id: e2
    kind: condition_observed
    condition_id: c1
    layer: shelf
    arenas: [arena_2, arena_3]
    condition: scratches
    at: "2026-10-27"
    at_precision: on_or_before
  - event_id: e6
    kind: setting_changed
    item: projection_path.main
    setting: display_mode
    old: {width_px: 1920, height_px: 1080, refresh_rate_hz: 119.88}
    new: {width_px: 1920, height_px: 1080, refresh_rate_hz: 240.0}
    at_precision: window
    not_before: "2026-11-10T14:55:25Z"
    not_after: "2026-11-10T15:36:45Z"
  - event_id: e7
    kind: setting_changed
    item: projection_path.main
    setting: stimulus_render_rate_hz
    old: 120
    new: 240
    at: "2026-11-10"
    at_precision: on_or_after
  - event_id: e8
    kind: correction
    corrects: e7
    at: "2026-11-10T19:33:46Z"
    at_precision: exact
"""
INSTALLS = [{"revision": 11, "installed_utc": "2026-11-10T15:53:44Z", "sha256": "a"},
            {"revision": 12, "installed_utc": "2026-11-10T19:26:19Z", "sha256": "b"}]


def fill(fid, rgb, nm):
    return {"fill_id": fid, "rgba8": list(rgb) + [255], "wavelength_nm": nm}


def write_session(root, run_id, started, positions, fills, outcome="completed"):
    bundle = root / run_id / "power_meter"
    bundle.mkdir(parents=True)
    plan = {"plan_id": run_id.rsplit("_", 1)[0], "rig_id": "omnifin0", "canvas_name": "shadow",
            "positions": positions, "fills": fills,
            "drift_fill": fill("white_drift", (255, 255, 255), 550)}
    scene = {"status": {"canvas_fill": {
        "arenas": [{"arena_id": "arena_2", "experimental_area_center_canvas_px": [714.0, 336.0],
                    "pixels_per_mm_projector": 4.2}],
        "probe_targets": [{"target_id": p["position_id"], "arena_id": p["arena_id"],
                           "canvas_px": [714.0 + 4.2 * p["offset_mm"][0], 336.0 + 4.2 * p["offset_mm"][1]]}
                          for p in positions]}}}
    records = [{"position_id": p["position_id"], "fill_id": "white_255", "scene": scene} for p in positions]
    (bundle / "session.json").write_text(json.dumps({
        "outcome": outcome, "error": None, "started_utc": started, "finished_utc": started,
        "plan": plan, "plan_sha256": "0" * 64, "instrument": {"meter_idn": {"serial": "M1"},
                                                              "sensor_info": {"serial": "S1"}},
        "aperture": {"diameter_mm": 9.5}, "specsail": {"commit": "x", "dirty": False}, "records": records}))
    (bundle / "summary.csv").write_text("position_id,fill_id\n")


class RunIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "runs"
        self.root.mkdir()
        self.events_path = Path(self.tmp.name) / "events.yml"
        self.events_path.write_text(EVENTS)
        self.events = read_events(self.events_path)
        grid = [{"position_id": "a2_g01_centre_dry", "arena_id": "arena_2", "offset_mm": [0.0, 0.0]},
                {"position_id": "a2_g02_xm05_yp00_dry", "arena_id": "arena_2", "offset_mm": [-5.0, 0.0]}]
        fills = [fill("white_255", (255, 255, 255), 550), fill("red_255", (255, 0, 0), 629), fill("black", (0, 0, 0), 550),
                 fill("black_629", (0, 0, 0), 629)]
        write_session(self.root, "grid_20261027T202422Z", "2026-10-27T20:24:22+00:00", grid, fills)
        ratio = [{"position_id": "s1_WITHOUT_bare", "arena_id": "arena_1", "offset_mm": [0.0, 0.0]},
                 {"position_id": "s2_WITH_ptfe_WET", "arena_id": "arena_1", "offset_mm": [0.0, 0.0]},
                 {"position_id": "s3_WITHOUT_bare_parafilm_off", "arena_id": "arena_1", "offset_mm": [0.0, 0.0]}]
        write_session(self.root, "old_20261024T193032Z", "2026-10-24T19:30:32+00:00", ratio, fills, outcome="interrupted")
        self.annotations = {"runs": {
            "grid_20261027T202422Z": {"group": "pm_spatial_grid_dry", "sensor": {"parafilm": False},
                                      "group_rules": [{"match": "^a2_", "set": {"group": "arena_2"}}],
                                      "links": {"wet_dry_pair": ["wet_run"]}},
            "old_20261024T193032Z": {"sensor": {"parafilm": True},
                                     "sensor_rules": [{"match": "parafilm_off", "set": {"parafilm": False}}]}}}

    def tearDown(self):
        self.tmp.cleanup()

    def _build(self):
        return build(self.root, self.annotations, self.events, {"sha256": "e"}, "/groups/x", "2026-10-28T00:00:00Z")

    def test_display_state(self):
        with tempfile.TemporaryDirectory() as td:
            ev_path = Path(td) / "events.yml"
            ev_path.write_text(EVENTS)
            ev = read_events(ev_path)

        def at(t):
            return display_state(ev, parse_utc(t), INSTALLS)
        d = at("2026-10-27T17:24:26Z")
        self.assertEqual(d["output_refresh_hz"]["hz"], 119.88)
        self.assertEqual(d["citrus_render_rate_hz"]["hz"], 120.0)
        self.assertIsNone(d["rig_geometry_revision"]["revision"])
        self.assertEqual(d["rig_geometry_revision"]["at_most"], 10)
        d = at("2026-11-10T15:00:00Z")  # inside the e6 window
        self.assertIsNone(d["output_refresh_hz"]["hz"])
        d = at("2026-11-10T16:00:00Z")  # 240 out, still 120 rendered (e8 pins e7 later)
        self.assertEqual((d["output_refresh_hz"]["hz"], d["citrus_render_rate_hz"]["hz"]), (240.0, 120.0))
        self.assertEqual(d["rig_geometry_revision"]["revision"], 11)
        self.assertIn("e8", d["citrus_render_rate_hz"]["events"])
        d = at("2026-11-19T04:21:49Z")
        self.assertEqual((d["output_refresh_hz"]["hz"], d["citrus_render_rate_hz"]["hz"]), (240.0, 240.0))
        self.assertEqual(d["rig_geometry_revision"]["revision"], 12)
        d = display_state(ev, None, INSTALLS)
        self.assertIsNone(d["output_refresh_hz"]["hz"])

    def test_real_events_file(self):
        p = Path("/etc/pancakebatter/rigs/omnifin0.events.yml")
        if not p.is_file():
            self.skipTest("installed events file absent")
        d = display_state(read_events(p), parse_utc("2026-11-19T04:21:49Z"), INSTALLS)
        self.assertEqual((d["output_refresh_hz"]["hz"], d["citrus_render_rate_hz"]["hz"]), (240.0, 240.0))

    def test_roles(self):
        self.assertEqual(derive_role("s01_WITHOUT_bare_acrylic"), "bare")
        self.assertEqual(derive_role("s02_WITH_ahrens_WET_place1"), "with_material")
        self.assertEqual(derive_role("s10_WITHOUT_bare_acrylic_parafilm_off"), "film_off")
        self.assertEqual(derive_role("a3_g07_xp20_ym20_dry"), "grid")
        self.assertEqual(derive_role("f1_PARAFILM_arena1_centre_wet"), "film_on")

    def test_black_rules(self):
        rules = {r["fill_id"]: r for r in black_rules([fill("white_255", (255,) * 3, 550), fill("red_255", (255, 0, 0), 629),
                                                       fill("black", (0, 0, 0), 550), fill("black_629", (0, 0, 0), 629)])}
        self.assertEqual((rules["red_255"]["black_fill"], rules["red_255"]["black_rule"]), ("black_629", "own_wavelength"))
        self.assertEqual(rules["white_255"]["black_fill"], "black")
        sweep = {r["fill_id"]: r for r in black_rules([fill("red_000", (0, 0, 0), 629), fill("red_179", (179, 0, 0), 629),
                                                       fill("ref00_black", (0, 0, 0), 550),
                                                       fill("ref00_white_255", (255,) * 3, 550)])}
        self.assertEqual((sweep["red_179"]["black_fill"], sweep["red_179"]["black_rule"]), ("red_000", "own_code_000"))
        self.assertEqual((sweep["ref00_white_255"]["black_fill"], sweep["ref00_white_255"]["black_rule"]),
                         ("ref00_black", "same_block_ref_black"))

    def test_entries(self):
        index, unannotated = self._build()
        self.assertEqual(unannotated, [])
        runs = {r["run_id"]: r for r in index["runs"]}
        grid, old = runs["grid_20261027T202422Z"], runs["old_20261024T193032Z"]
        self.assertEqual([r["run_id"] for r in index["runs"]], ["old_20261024T193032Z", "grid_20261027T202422Z"])
        self.assertEqual(grid["status"], "primary")
        self.assertEqual(old["status"], "interrupted")
        self.assertEqual(grid["projector_state"]["brightness"], 50)
        self.assertEqual(old["projector_state"]["brightness"], 11)
        self.assertEqual(grid["positions"][1]["group"], "arena_2")
        self.assertEqual(grid["positions"][1]["geometry"]["target_canvas_px"], [714.0 - 21.0, 336.0])
        self.assertEqual(grid["links"], {"wet_dry_pair": ["wet_run"]})
        c1 = grid["conditions"][0]
        self.assertEqual((c1["condition_id"], c1["status"], c1["affects_measured_arenas"]), ("c1", "active", ["arena_2"]))
        self.assertEqual(old["conditions"][0]["status"], "possibly_active")
        self.assertEqual([p["sensor"]["parafilm"] for p in old["positions"]], [True, True, False])
        self.assertEqual(grid["groups_path"], "/groups/x/grid_20261027T202422Z")
        self.assertEqual(len(grid["digest"]["sha256"]), 64)

    def test_deterministic(self):
        a, _ = self._build()
        b, _ = self._build()
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
