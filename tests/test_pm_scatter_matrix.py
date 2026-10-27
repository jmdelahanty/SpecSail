"""
Tests for pm_scatter_matrix.py against a fake Citrus and a fake meter with a known scatter matrix.

Run:  pixi run test
"""

import json
import tempfile
import unittest

from calibration_run import RunAborted
from citrus_control import CitrusControl
from pm_scatter_matrix import run, state_arenas, states_for
from tests.fakes import FakeCitrus, ScriptedOperator

ARENAS = ["arena_1", "arena_2", "arena_3", "arena_4"]
# MATRIX[receiver][source]: power at the receiver per unit drive of the source arena.
MATRIX = {r: {s: (800e-6 if s == r else 1e-6 * (1 + ARENAS.index(s))) for s in ARENAS} for r in ARENAS}
OUTSIDE_W = 5e-6
DARK_W = 1e-6


class FakeMeter:
    """PM100USB-like meter; power follows what the fake Citrus shows at the current receiver."""

    def __init__(self, citrus):
        self.citrus = citrus
        self.receiver = None
        self.closed = False

    def idn(self):
        return {"serial": "M01326168", "raw": "fake"}

    def sensor_info(self):
        return {"serial": "260706125", "raw": "fake"}

    def configure(self, average_count, range_upper_W=None, lowpass=None):
        return {"average": average_count, "range_upper_W": range_upper_W, "lowpass": lowpass}

    def set_wavelength(self, nm):
        self.nm = nm

    def read_n(self, n):
        c = self.citrus
        with c.lock:
            drive = {a: c.rgba_by_arena[a][0] / 255.0 for a in ARENAS}
            full = c.scene.get("active") and c.scene.get("recipe_id") == "canvas_fill"
        p = DARK_W + sum(MATRIX[self.receiver][s] * drive[s] for s in ARENAS)
        if full:
            p += OUTSIDE_W * drive["arena_1"]
        return [{"power_W": p, "host_time_s": 0.0} for _ in range(n)]

    def close(self):
        self.closed = True


class PlacingOperator(ScriptedOperator):
    """Moves the fake sensor when asked to place it, and answers eye checks."""

    def __init__(self, meter, eye_answer="y"):
        super().__init__()
        self.meter = meter
        self.eye_answer = eye_answer

    def ask(self, prompt, default=""):
        self.lines.append(prompt)
        if prompt.startswith("Place the sensor"):
            self.meter.receiver = next(a for a in ARENAS if f"centre of {a} " in prompt)
        if "is ONLY" in prompt:
            return self.eye_answer
        return default


class ScatterMatrixTests(unittest.TestCase):
    def setUp(self):
        self.citrus = FakeCitrus(present_after_polls=0)
        self.meter = FakeMeter(self.citrus)
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.citrus.close()
        self.tmp.cleanup()

    def _run(self, **kw):
        control = CitrusControl(self.citrus.socket_path, run_id="t")
        return run("t", control, self.meter, PlacingOperator(self.meter, **kw.pop("op", {})), self.tmp.name,
                   settle_s=0, n=2, repeats=2, **kw)

    def test_states(self):
        self.assertEqual(states_for(ARENAS), ["BLACK", "A1", "A2", "A3", "A4", "ALL", "FULL"])
        self.assertEqual(state_arenas("A3", ARENAS), ["arena_3"])
        self.assertEqual(state_arenas("FULL", ARENAS), ARENAS)

    def test_matrix_recovers_known_scatter(self):
        out = self._run(codes=(255,))
        summary = json.loads((out / "summary.json").read_text())
        self.assertEqual(summary["outcome"], "completed")
        for r in ARENAS:
            d = summary["matrix"][r]["255"]
            self.assertAlmostEqual(d["self_net_W"], 800e-6, delta=1e-12)
            for s in ARENAS:
                if s != r:
                    self.assertAlmostEqual(d["from_arena_fraction_of_self"][s], MATRIX[r][s] / 800e-6, delta=1e-9)
            self.assertAlmostEqual(d["additivity_excess_fraction_of_self"], 0.0, delta=1e-9)
            self.assertAlmostEqual(d["outside_net_W"], OUTSIDE_W, delta=1e-12)
        self.assertGreater(self.citrus.restores, 0)
        self.assertFalse(self.citrus.scene["active"])   # Citrus restored at the end

    def test_scatter_scales_with_code(self):
        out = self._run(codes=(255, 128), receivers=["arena_2"])
        d = json.loads((out / "summary.json").read_text())["matrix"]["arena_2"]
        self.assertAlmostEqual(d["128"]["self_net_W"] / d["255"]["self_net_W"], 128 / 255, delta=1e-9)
        self.assertAlmostEqual(d["128"]["from_arena_fraction_of_self"]["arena_4"],
                               d["255"]["from_arena_fraction_of_self"]["arena_4"], delta=1e-9)

    def test_failed_eye_check_stops_and_restores(self):
        with self.assertRaises(RunAborted):
            self._run(codes=(255,), op={"eye_answer": "n"})
        self.assertFalse(self.citrus.scene["active"])
        out = next(p for p in __import__("pathlib").Path(self.tmp.name).iterdir())
        self.assertEqual(json.loads((out / "summary.json").read_text())["outcome"], "failed")


if __name__ == "__main__":
    unittest.main()
