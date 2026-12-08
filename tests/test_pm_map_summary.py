"""
Tests for pm_map_summary.py, pm_material_ratio.py (any position ids, one-sided last WITH) and the short-map
options of pm_map_plan.py, on small synthetic sessions.

Run:  python -m unittest tests.test_pm_map_summary -v
"""

import csv
import json
import tempfile
import unittest
from pathlib import Path

import pm_map_plan
import pm_map_summary
import pm_material_ratio

FIELDS = ["position_id", "fill_id", "role", "wavelength_nm", "mean_W", "std_W", "n", "mean_minus_black_W",
          "irradiance_uW_per_cm2", "irradiance_provisional"]


def write_session(root, positions, plan_positions=None):
    """positions: [(position_id, {fill_id: (mean_W, std_W)})]. Writes summary.csv and session.json."""
    pm = Path(root) / "power_meter"
    pm.mkdir(parents=True)
    with open(pm / "summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        for pid, fills in positions:
            black = fills["black"][0]
            for fid, (mean, std) in fills.items():
                w.writerow({"position_id": pid, "fill_id": fid, "role": "fill", "wavelength_nm": 550,
                            "mean_W": mean, "std_W": std, "n": 10, "mean_minus_black_W": mean - black,
                            "irradiance_uW_per_cm2": "", "irradiance_provisional": True})
    plan_positions = plan_positions or [{"position_id": pid, "arena_id": pid.split("_")[1] + "_" + pid.split("_")[2]}
                                        for pid, _ in positions]
    (pm / "session.json").write_text(json.dumps({"plan": {"positions": plan_positions}}))
    return root


def map_fills(white, black=1e-6, ref_end=None, std=1e-8):
    ref_end = white if ref_end is None else ref_end
    return {"ref00_white_255": (white + black, std), "ref00_black": (black, std),
            "white_255": (white + black, std), "white_128": (0.219 * white + black, std),
            "black": (black, std), "ref01_white_255": (ref_end + black, std), "ref01_black": (black, std)}


class MapSummaryTest(unittest.TestCase):
    def test_flags_drift_and_averages_the_rest(self):
        with tempfile.TemporaryDirectory() as d:
            write_session(d, [("p1_arena_1_wet", map_fills(700e-6)),
                              ("p2_arena_4_wet", map_fills(650e-6, ref_end=610e-6)),  # sensor moved: -6%
                              ("p3_arena_4_wet_replace", map_fills(710e-6)),
                              ("p4_arena_1_wet_replace", map_fills(680e-6))])
            res = pm_map_summary.summarize(d)
            flagged = [p["position_id"] for p in res["positions"] if p["flags"]]
            self.assertEqual(flagged, ["p2_arena_4_wet"])
            self.assertAlmostEqual(res["arenas"]["arena_4"]["mean_W"], 710e-6)
            self.assertEqual(res["arenas"]["arena_4"]["n"], 1)
            self.assertAlmostEqual(res["arenas"]["arena_1"]["mean_W"], 690e-6)
            self.assertAlmostEqual(res["arenas"]["arena_1"]["spread"], 20 / 690)
            p1 = res["positions"][0]
            self.assertAlmostEqual(p1["fractions"]["white_128"], 0.219)
            self.assertAlmostEqual(p1["white_255_net_W"], 700e-6)

    def test_low_code_noise_does_not_flag(self):
        fills = map_fills(700e-6)
        fills["white_020"] = (2.5e-6 + 1e-6, 1e-7)  # 4% relative std at a dim code
        with tempfile.TemporaryDirectory() as d:
            write_session(d, [("p1_arena_1_dry", fills)])
            self.assertEqual(pm_map_summary.summarize(d)["positions"][0]["flags"], [])

    def test_compare_with_factor(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            write_session(a, [("p1_arena_1_wet", map_fills(666e-6))])
            write_session(b, [("p1_arena_1_dry", map_fills(750e-6))])
            r = pm_map_summary.compare(pm_map_summary.summarize(a), pm_map_summary.summarize(b), factor=0.833)
            self.assertAlmostEqual(r["arena_1"], 666 / 0.833 / 750)


class MaterialRatioTest(unittest.TestCase):
    def ratio_session(self, d, ids, values):
        return write_session(d, [(pid, {"white_255": (v + 1e-6, 1e-8), "black": (1e-6, 1e-8)})
                                 for pid, v in zip(ids, values)],
                             plan_positions=[{"position_id": pid, "arena_id": "arena_1"} for pid in ids])

    def test_named_positions_by_measurement_order(self):
        ids = ["b1_BARE", "f1_PARAFILM", "b2_BARE", "f2_PARAFILM", "b3_BARE"]
        with tempfile.TemporaryDirectory() as d:
            self.ratio_session(d, ids, [800e-6, 664e-6, 800e-6, 664e-6, 800e-6])
            self.assertEqual(pm_material_ratio.position_ids(d), ids)
            r = pm_material_ratio.ratios(pm_material_ratio.load(d))["white_255"]
            self.assertAlmostEqual(r["mean"], 0.83)
            self.assertEqual(r["one_sided"], [])
            self.assertAlmostEqual(r["without_spread"], 0.0)

    def test_trailing_with_is_one_sided(self):
        ids = ["b1", "f1", "b2", "f2", "b3", "f3"]
        with tempfile.TemporaryDirectory() as d:
            self.ratio_session(d, ids, [800e-6, 656e-6, 800e-6, 656e-6, 800e-6, 660e-6])
            r = pm_material_ratio.ratios(pm_material_ratio.load(d))["white_255"]
            self.assertEqual(r["one_sided"], ["s6"])
            self.assertAlmostEqual(r["with"]["s6"], 660 / 800)
            self.assertAlmostEqual(r["mean"], (0.82 + 0.82 + 0.825) / 3)

    def test_too_few_positions_refused(self):
        with tempfile.TemporaryDirectory() as d:
            self.ratio_session(d, ["b1", "f1"], [800e-6, 660e-6])
            with self.assertRaises(SystemExit):
                pm_material_ratio.load(d)


class MapPlanOptionsTest(unittest.TestCase):
    def test_default_plan_unchanged_by_new_options(self):
        self.assertEqual(pm_map_plan.build_plan("x", 20261027, "wet"),
                         pm_map_plan.build_plan("x", 20261027, "wet", "shadow", None, None, 20, None, False))

    def test_short_map(self):
        plan = pm_map_plan.build_plan("short", 20261208, "dry", canvas="frosted", gray_codes=[20, 60, 255],
                                      primary_codes=[255], notes=["n"], end_refs=True)
        ids = [f["fill_id"] for f in plan["fills"]]
        self.assertEqual(plan["canvas_name"], "frosted")
        self.assertEqual(plan["notes"], ["n"])
        self.assertIn("black", ids)  # code 0 always present
        self.assertEqual(sorted(i for i in ids if i.startswith("white_")), ["white_020", "white_060", "white_255"])
        self.assertEqual(sorted(i for i in ids if i.endswith("_255") and not i.startswith(("white", "ref"))),
                         ["blue_255", "green_255", "red_255"])
        self.assertEqual(ids[:2], ["ref00_white_255", "ref00_black"])
        self.assertEqual(ids[-2:], ["ref01_white_255", "ref01_black"])
        self.assertTrue(all(p["position_id"].endswith(("_dry", "_dry_lift_and_replace")) for p in plan["positions"]))


if __name__ == "__main__":
    unittest.main()
