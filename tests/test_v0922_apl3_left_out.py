"""APL-3 (user, 2026-12-04: "I applied these albums and then changed my mind by unticking them and it
still went ahead and applied"): an album you untick after Apply began, before its turn, is passed
over - nothing of it written - and its row stays as it was."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import executor  # noqa: E402

SHOW = "2017-08-27 LOCKN' Festival - Arrington, VA"


class LeftOutWhileWaiting(te.Base):
    def plan(self):
        a = self.album("moe.", SHOW, n=2, folder="2017 - " + SHOW)
        b = self.album("moe.", "2017-03-31 New Haven, CT", n=2, folder="2017 - 2017-03-31 New Haven, CT")
        p = self.engine(te.FakeHttp()).plan(self.lib)
        self.assertEqual(len(p["albums"]), 2)
        return p, {d: {f: f.read_bytes() for f in d.glob("*.flac")} for d in (a, b)}

    def test_an_album_unticked_before_its_turn_is_not_written(self):
        p, before = self.plan()
        first = p["albums"][0]["source_dir"]
        res = executor.Executor(p, left_out=lambda i: i == 0).run()
        got = {r["index"]: r["status"] for r in res["albums"]}
        self.assertEqual(got[0], "left_out", res)
        self.assertNotEqual(got[1], "left_out", res)
        self.assertEqual(res["counts"].get("left_out"), 1, res["counts"])
        for d, files in before.items():
            if str(d) == first:
                for f, data in files.items():
                    self.assertEqual(f.read_bytes(), data, f)          # (nothing written)

    def test_nothing_left_out_applies_as_before(self):
        p, _before = self.plan()
        res = executor.Executor(p).run()
        self.assertFalse(any(r["status"] == "left_out" for r in res["albums"]), res)


if __name__ == "__main__":
    unittest.main(verbosity=2)
