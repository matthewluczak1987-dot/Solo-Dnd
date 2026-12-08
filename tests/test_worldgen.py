"""Tests for tools/worldgen.py. Run: python3 -m unittest discover tests"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import worldgen  # noqa: E402


def run(*argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        worldgen.main(list(argv))
    return buf.getvalue()


class WorldgenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        worldgen.CAMPAIGNS_DIR = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def world(self, name):
        return json.loads((Path(self.tmp.name) / name / "world.json").read_text())

    def strip(self, w):
        w = dict(w)
        w.pop("created")
        w.pop("name")
        w.pop("log")
        return w

    def test_same_seed_same_world(self):
        run("init", "a", "--seed", "7")
        run("init", "b", "--seed", "7")
        self.assertEqual(self.strip(self.world("a")), self.strip(self.world("b")))

    def test_different_seed_different_world(self):
        run("init", "a", "--seed", "7")
        run("init", "b", "--seed", "8")
        self.assertNotEqual(self.world("a")["settlements"], self.world("b")["settlements"])

    def test_detail_is_order_independent(self):
        run("init", "a", "--seed", "11")
        run("init", "b", "--seed", "11")
        run("look", "a", "s2"); run("look", "a", "d4"); run("look", "a", "s5")
        run("look", "b", "s5"); run("look", "b", "s2"); run("look", "b", "d4")
        wa, wb = self.world("a"), self.world("b")
        for key in ("s2", "s5"):
            self.assertEqual(wa["settlements"][key], wb["settlements"][key])
        self.assertEqual(wa["sites"]["d4"], wb["sites"]["d4"])
        self.assertEqual(wa["npcs"], wb["npcs"])

    def test_detail_is_frozen_once_saved(self):
        run("init", "a", "--seed", "3")
        run("look", "a", "s1")
        run("set", "a", "n-s1-1", "status", "dead")
        run("set", "a", "party", "level", "5")
        run("look", "a", "s1")
        w = self.world("a")
        self.assertEqual(w["npcs"]["n-s1-1"]["status"], "dead")

    def test_init_refuses_to_overwrite(self):
        run("init", "a", "--seed", "3")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            run("init", "a", "--seed", "4")
        self.assertEqual(self.world("a")["seed"], 3)

    def test_rumours_point_at_real_sites(self):
        run("init", "a", "--seed", "5")
        run("look", "a", "s1")
        w = self.world("a")
        for r in w["settlements"]["s1"]["rumours"]:
            self.assertIn(r["site"], w["sites"])

    def test_encounters_respect_budget_and_cap(self):
        import random
        rng = random.Random(1)
        for theme in worldgen.MONSTERS:
            for level in (1, 3, 5, 8):
                for diff in worldgen.DIFFICULTIES:
                    enc = worldgen.build_encounter(rng, theme, level, diff, 2)
                    count = sum(m["count"] for m in enc["monsters"])
                    self.assertLessEqual(count, worldgen.MAX_ENEMIES)
                    weakest = min(worldgen.XP_BY_CR[cr] for _, cr in worldgen.MONSTERS[theme])
                    if weakest <= enc["budget"]:
                        self.assertLessEqual(enc["xp"], enc["budget"])

    def test_travel_go_moves_party_and_advances_clock(self):
        run("init", "a", "--seed", "9")
        out = run("travel", "a", "d1", "--go")
        w = self.world("a")
        self.assertEqual(w["party"]["location"], "d1")
        self.assertGreater(w["clock"]["day"], 1)
        self.assertIn("Arrived", out)

    def test_oracle_answer_is_recorded(self):
        run("init", "a", "--seed", "9")
        run("ask", "a", "Is the ferry running?", "--about", "s1")
        w = self.world("a")
        self.assertTrue(any("ferry" in n for n in w["settlements"]["s1"]["notes"]))
        self.assertEqual(w["log"][-1]["kind"], "oracle")

    def test_player_view_hides_secrets(self):
        run("init", "a", "--seed", "9")
        self.assertIn("(DM)", run("look", "a", "s1"))
        self.assertNotIn("(DM)", run("look", "a", "s1", "--player"))

    def test_nested_set_marks_room_cleared(self):
        run("init", "a", "--seed", "9")
        run("look", "a", "d2")
        run("set", "a", "d2", "rooms.d2-r1.cleared", "true")
        self.assertTrue(self.world("a")["sites"]["d2"]["rooms"][0]["cleared"])


if __name__ == "__main__":
    unittest.main()
