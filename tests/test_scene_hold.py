"""
Tests for scene_hold.py against a fake Citrus.

Run:  pixi run test
"""

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from calibration_run import RunAborted

from citrus_control import CitrusControl
from scene_hold import parse_state, run
from tests.fakes import FakeCitrus, ScriptedOperator


class WatchingOperator(ScriptedOperator):
    """Records what current.json and the fake Citrus show at each prompt, as a capture tool would see them."""

    def __init__(self, citrus, out_root):
        super().__init__()
        self.citrus = citrus
        self.out_root = Path(out_root)
        self.seen = []
        self.records = []
        self.revisions = []

    def ask(self, prompt, default=""):
        current = json.loads(next(self.out_root.iterdir()).joinpath("current.json").read_text())
        with self.citrus.lock:
            self.seen.append((current["state"], list(self.citrus.rgba_by_arena["arena_2"])))
            self.records.append(current)
            self.revisions.append(self.citrus.scene["scene_revision"])
        return default


class SceneHoldTests(unittest.TestCase):
    def setUp(self):
        self.citrus = FakeCitrus(present_after_polls=0)
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.citrus.close()
        self.tmp.cleanup()

    def test_parse_state(self):
        self.assertEqual(parse_state("black"), ("canvas_fill", {"foreground_rgba_u8": [0, 0, 0, 255]}))
        self.assertEqual(parse_state("green_128"), ("canvas_fill", {"foreground_rgba_u8": [0, 128, 0, 255]}))
        self.assertEqual(parse_state("arenas_255"), ("uniform_gray", {"foreground_gray_u8": 255}))
        for bad in ("white", "white_256", "pink_10"):
            with self.assertRaises(ValueError):
                parse_state(bad)

    def test_holds_each_state_and_restores(self):
        op = WatchingOperator(self.citrus, self.tmp.name)
        out = run("t", CitrusControl(self.citrus.socket_path, run_id="t"), op, self.tmp.name,
                  ["black", "white_255", "red_64", "arenas_200"])
        self.assertEqual(op.seen, [("black", [0, 0, 0, 255]), ("white_255", [255, 255, 255, 255]),
                                   ("red_64", [64, 0, 0, 255]), ("arenas_200", [200, 200, 200, 255])])
        self.assertEqual([r["scene_revision"] for r in op.records], op.revisions)
        self.assertEqual(len({r["transaction_id"] for r in op.records}), 1)
        self.assertEqual([r["kind"] for r in op.records], ["projected_black"] + ["projected_fill"] * 3)
        self.assertEqual(op.records[3]["rgba8"], [200, 200, 200, 255])
        self.assertIn("content_fingerprint", op.records[0])
        self.assertEqual(json.loads((out / "current.json").read_text())["state"], "none")
        events = [json.loads(line)["event"] for line in (out / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[0], "started")
        self.assertEqual(events.count("presented"), 4)
        self.assertEqual(events[-1], "sealed")
        self.assertFalse(self.citrus.scene["active"])

    def test_refuses_while_another_scene_is_active(self):
        with self.citrus.lock:
            self.citrus.scene["active"] = True
            self.citrus.scene["transaction_id"] = "someone_else_tx"
        with self.assertRaisesRegex(RunAborted, "another calibration scene is active"):
            run("t", CitrusControl(self.citrus.socket_path, run_id="t"), ScriptedOperator(), self.tmp.name,
                ["black"])

    def test_bad_state_refused_before_citrus(self):
        with self.assertRaises(ValueError):
            run("t", CitrusControl(self.citrus.socket_path, run_id="t"), ScriptedOperator(), self.tmp.name,
                ["black", "white_999"])
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])


class FakeCapture(threading.Thread):
    """Plays Orange's capture tool: acks each presented state in <ack root>/<run_id>/."""

    def __init__(self, out_root, ack_root, stop_at=None, bad_revision_at=None):
        super().__init__(daemon=True)
        self.out_root, self.ack_root = Path(out_root), Path(ack_root)
        self.stop_at, self.bad_revision_at = stop_at, bad_revision_at
        self.done = threading.Event()
        self.acked = []

    def run(self):
        while not self.done.is_set():
            runs = list(self.out_root.iterdir()) if self.out_root.exists() else []
            if runs and (runs[0] / "current.json").exists():
                data = (runs[0] / "current.json").read_bytes()
                cur = json.loads(data)
                if cur["state"] != "none" and cur["step"] not in self.acked:
                    step = cur["step"]
                    kind = "stop" if step == self.stop_at else "captured"
                    ack = {"index": step, "state": cur["state"], "outcome": "same_scene", "refusal_code": None,
                           "scene_revision": cur["scene_revision"] + (1 if step == self.bad_revision_at else 0),
                           "hold_sha256": hashlib.sha256(data).hexdigest(), "result_path": "x", "written_utc": "t"}
                    d = self.ack_root / cur["run_id"]
                    if d.exists():
                        tmp = d / f".{step}.tmp"
                        tmp.write_text(json.dumps(ack))
                        os.replace(tmp, d / f"{step:02d}_{cur['state']}.{kind}.json")
                        self.acked.append(step)
            time.sleep(0.01)


class AutoAdvanceTests(unittest.TestCase):
    STATES = ["black", "white_048", "arenas_048", "black"]

    def setUp(self):
        self.citrus = FakeCitrus(present_after_polls=0)
        self.tmp = tempfile.TemporaryDirectory()
        self.out_root = Path(self.tmp.name) / "holds"
        self.ack_root = Path(self.tmp.name) / "acks"

    def tearDown(self):
        self.citrus.close()
        self.tmp.cleanup()

    def _run(self, timeout=5.0, **capture):
        cap = FakeCapture(self.out_root, self.ack_root, **capture)
        cap.start()
        try:
            return run("t", CitrusControl(self.citrus.socket_path, run_id="t"), ScriptedOperator(), self.out_root,
                       self.STATES, advance_dir=self.ack_root, advance_timeout_s=timeout), cap
        finally:
            cap.done.set()
            cap.join()

    def _events(self):
        out = next(self.out_root.iterdir())
        return [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]

    def test_steps_on_acks(self):
        out, cap = self._run()
        self.assertEqual(cap.acked, [1, 2, 3, 4])
        released = [e for e in self._events() if e["event"] == "released"]
        self.assertEqual([e["ack"]["state"] for e in released], self.STATES)
        self.assertEqual(self._events()[-1]["outcome"], "completed")
        self.assertFalse(self.citrus.scene["active"])

    def test_stop_ack_stops_and_restores(self):
        with self.assertRaisesRegex(RunAborted, "stopped the hold"):
            self._run(stop_at=2)
        self.assertEqual(self._events()[-1]["outcome"], "failed")
        self.assertFalse(self.citrus.scene["active"])

    def test_mismatched_ack_stops(self):
        with self.assertRaisesRegex(RunAborted, "does not match"):
            self._run(bad_revision_at=3)
        self.assertFalse(self.citrus.scene["active"])

    def test_no_ack_times_out(self):
        with self.assertRaisesRegex(RunAborted, "no capture ack"):
            run("t", CitrusControl(self.citrus.socket_path, run_id="t"), ScriptedOperator(), self.out_root,
                self.STATES, advance_dir=self.ack_root, advance_timeout_s=0.3)
        self.assertFalse(self.citrus.scene["active"])


if __name__ == "__main__":
    unittest.main()
