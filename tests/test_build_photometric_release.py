"""
End to end: a four-arena map plan (pm_map_plan.py) run by power_session.py against a fake Citrus and a fake
PM100USB with known per-arena levels and curves, then build_photometric_release.py on the sealed bundle.

Run:  pixi run test
"""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from build_photometric_release import build, canonical_bytes, main
from citrus_control import CitrusControl
from pm_map_plan import GRAY_CODES, build_plan
from power_meter import PM100USB
from power_session import PowerSession
from tests.fakes import FakeCitrus, ScriptedOperator
from tests.test_pm_code_sweep import write_sweep
from tests.test_power_session import FakeTransport

FULL_W = {"red": 260e-6, "green": 365e-6, "blue": 220e-6}
SCALE = {"arena_1": 1.0, "arena_2": 0.93, "arena_3": 1.08, "arena_4": 0.97}
C0, GAMMA = 1.0, 2.23
RUNS = Path(__file__).resolve().parents[2] / "SpecSail" / "runs"


def curve(code, gamma=GAMMA):
    return ((code - C0) / (255 - C0)) ** gamma if code > C0 else 0.0


class MapTransport(FakeTransport):
    """Power = arena scale x sum over channels of full x curve(code) + dark, at the placed arena."""

    def __init__(self, citrus, gamma_by_arena=None):
        super().__init__(citrus, sensor_serial="260706125")
        self.arena = "arena_1"
        self.gamma_by_arena = gamma_by_arena or {}

    def query(self, command):
        if command == "MEAS:POW?":
            with self.citrus.lock:
                r, g, b, _ = self.citrus.rgba_by_arena["arena_1"]
            gamma = self.gamma_by_arena.get(self.arena, GAMMA)
            p = sum(FULL_W[ch] * curve(v, gamma) for ch, v in zip(("red", "green", "blue"), (r, g, b)))
            # the same black light reads differently at each meter wavelength setting
            dark = 1e-6 * {550: 1.0, 629: 0.85, 530: 1.03, 456: 1.2}[round(self.wavelength)]
            return f"{SCALE[self.arena] * p + dark:.9E}\n"
        return super().query(command)


class PlacingOperator(ScriptedOperator):
    def __init__(self, transport):
        super().__init__()
        self.transport = transport

    def ask(self, prompt, default=""):
        if "centred on the crosshair of" in prompt:
            self.transport.arena = next(a for a in SCALE if f"_{a}_" in prompt)
        return default


def run_map(out_dir, gamma_by_arena=None):
    plan = build_plan("test_map", 1, "wet")
    plan["readings_per_fill"] = 1
    plan["settle_s"] = 0
    citrus = FakeCitrus(present_after_polls=0)
    try:
        transport = MapTransport(citrus, gamma_by_arena)
        session = PowerSession(plan, "0" * 64, CitrusControl(citrus.socket_path, run_id="t"),
                               PM100USB(transport=transport), PlacingOperator(transport), out_dir)
        return session.run()
    finally:
        citrus.close()


def args(map_dir, sweep_dir, out, **kw):
    base = RUNS / "projector_settings_20261019" / "settings_as_found.json"
    change = RUNS / "projector_settings_20261024" / "settings_change.json"
    return SimpleNamespace(release_id="test_r1", rig="omnifin0", canvas="shadow", valid_from="2026-10-28T00:00:00Z",
                           supersedes=None, status="draft", map=[str(map_dir)], sweep=str(sweep_dir), scatter=None,
                           settings_base=str(base), settings_change=[str(change)], light_path=["disc=e1"],
                           limitation=[], shape_tolerance=0.02, built_utc="2026-10-28T00:00:00Z", out=str(out), **kw)


@unittest.skipUnless((RUNS / "projector_settings_20261019" / "settings_as_found.json").exists(),
                     "needs the omnifin0 projector settings records")
class ReleaseBuilderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.sweep = root / "sweep"
        write_sweep(self.sweep, c0=C0, gamma=GAMMA, drift=0.0)
        (self.sweep / "power_meter" / "session.json").write_text(json.dumps({
            "run_id": "sweep", "outcome": "completed", "plan": {"plan_id": "sweep"}, "plan_sha256": "0" * 64,
            "started_utc": None, "finished_utc": None, "specsail": {"commit": "x", "dirty": False},
            "instrument": {}, "operator": {}, "records": []}))
        self.root = root

    def tearDown(self):
        self.tmp.cleanup()

    def test_levels_shapes_and_placements(self):
        map_dir = run_map(self.root / "runs")
        release = build(args(map_dir, self.sweep, self.root / "out"))
        self.assertEqual(sorted(release["arenas"]), sorted(SCALE))
        for arena, e in release["arenas"].items():
            self.assertEqual(e["positions"], 2)
            self.assertLess(e["placement_spread_fraction"], 1e-9)
            red = e["channels"]["red"]
            self.assertAlmostEqual(red["level_255_net_W"], SCALE[arena] * FULL_W["red"], delta=1e-10)
            white = e["channels"]["white"]
            self.assertAlmostEqual(white["level_255_net_W"], SCALE[arena] * sum(FULL_W.values()), delta=1e-9)
            self.assertEqual(white["shape_source"], "arena_1_sweep")
            self.assertEqual(len(white["table_fraction_of_255"]), 256)
            self.assertEqual(white["measured_codes"], [c for c in GRAY_CODES if c > 0])
            self.assertAlmostEqual(white["fit"]["gamma"], GAMMA, delta=0.02)
        state = release["projector_state"]["effective"]
        self.assertEqual(state["game_and_pic.brightness"]["value"], 50)
        self.assertEqual(state["game_and_pic.contrast"]["value"], 30)

    def test_different_curve_is_not_given_the_sweep_shape(self):
        map_dir = run_map(self.root / "runs", gamma_by_arena={"arena_3": 2.5})
        release = build(args(map_dir, self.sweep, self.root / "out"))
        self.assertEqual(release["arenas"]["arena_3"]["channels"]["white"]["shape_source"], "measured_codes_only")
        self.assertIsNone(release["arenas"]["arena_3"]["channels"]["white"]["table_fraction_of_255"])
        self.assertEqual(release["arenas"]["arena_1"]["channels"]["white"]["shape_source"], "arena_1_sweep")

    def test_canonical_file_and_write_once(self):
        map_dir = run_map(self.root / "runs")
        out = self.root / "out"
        argv = ["--release-id", "test_r1", "--valid-from", "2026-10-28T00:00:00Z", "--map", str(map_dir),
                "--sweep", str(self.sweep), "--built-utc", "2026-10-28T00:00:00Z", "--out", str(out),
                "--settings-base", str(RUNS / "projector_settings_20261019" / "settings_as_found.json")]
        self.assertEqual(main(argv), 0)
        data = (out / "test_r1.json").read_bytes()
        self.assertEqual(data, canonical_bytes(json.loads(data)))
        digest = (out / "test_r1.json.sha256").read_text().split()[0]
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        self.assertEqual(main(argv), 1)          # never overwritten


if __name__ == "__main__":
    unittest.main()
