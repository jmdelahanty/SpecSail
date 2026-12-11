"""Tests for projector_read.py: only reads are ever built, and replies parse. No serial port needed."""

import unittest

import projector_read


class ProjectorReadTest(unittest.TestCase):
    def test_every_allowed_item_is_a_read(self):
        for item in projector_read.ALLOWED:
            self.assertRegex(projector_read.command(item), r"^\*[a-z0-9]+=\?#$")

    def test_state_items_allowed(self):
        self.assertTrue(set(projector_read.STATE_ITEMS) <= set(projector_read.ALLOWED))

    def test_refuses_unlisted_and_writes(self):
        for bad in ("appmod=isfday", "pow=on", "qcool", "bri=60", "ltim=?#", ""):
            with self.assertRaises(ValueError):
                projector_read.command(bad)

    def test_parse_real_replies(self):  # replies pancake-batter read on 2026-12-09
        self.assertEqual(projector_read.parse_reply("ltim", b">*ltim=?#\r\r\n*LTIM=4845#"), "4845")
        self.assertEqual(projector_read.parse_reply("lampm", b">*lampm=?#\r\r\n*LAMPM=LNOR#"), "LNOR")
        self.assertEqual(projector_read.parse_reply("modelname", b">*modelname=?#\r\r\n*MODELNAME=X3100i#"), "X3100i")
        self.assertEqual(projector_read.parse_reply("pow", b">*pow=?#\r\r\n*POW=ON#"), "ON")
        self.assertIsNone(projector_read.parse_reply("pow", b">*pow=?#\r\r\n"))

    def test_main_refuses_before_opening_port(self):
        with self.assertRaises(SystemExit):
            projector_read.main(["pow", "pow=on"])


if __name__ == "__main__":
    unittest.main()
