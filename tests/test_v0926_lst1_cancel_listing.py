"""Cancel while the albums are being found (user, 2026-12-04: the whole library added, 1112
folders read over the network; Cancel showed "Cancelling after the current album..." and the
reading went on - and when it ended, every album would have been looked up):

- LST-1: Cancel while a folder's albums are found stops the reading at its next album; the
  albums read so far are listed, nothing is looked up, and what was not read is not forgotten."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0869_perf_listing as pl  # noqa: E402



class CancelListing(te.Base):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "lib"
        for i in range(5):
            pl.album(self.root / f"Artist {i}" / f"200{i} - Album {i}", f"Artist {i}", f"Album {i}")

    def test_whole_listing(self):
        got = self.engine(te.FakeHttp()).listing(self.root)
        self.assertEqual(len(got["albums"]), 5)
        self.assertNotIn("cancelled", got)

    def test_cancel_stops_at_the_next_album(self):
        seen = []
        got = self.engine(te.FakeHttp()).listing(self.root, on_album=seen.append, cancel=lambda: len(seen) >= 2)
        self.assertEqual(len(got["albums"]), 2)
        self.assertTrue(got["cancelled"])

    def test_what_was_not_read_is_not_forgotten(self):
        meta = {("/elsewhere/x.flac",): 1}
        meta_key = next(iter(meta))
        seen = []
        self.engine(te.FakeHttp()).listing(self.root, meta=meta, on_album=seen.append, cancel=lambda: len(seen) >= 1)
        self.assertIn(meta_key, meta)

    def test_the_gui_passes_cancel(self):
        from gui import overview
        seen = []
        got = overview.listing(self.engine(te.FakeHttp()), self.root, on_album=seen.append,
                               cancel=lambda: len(seen) >= 3)
        self.assertEqual(len(got["albums"]), 3)
        self.assertTrue(got["cancelled"])


class NothingLookedUpOnceCancelled(unittest.TestCase):
    def test_listed_after_cancel_looks_nothing_up(self):
        src = (Path(__file__).resolve().parent.parent / "gui" / "overview.py").read_text()
        body = src[src.index("    def listed(self, plan"):]
        body = body[:body.index("\n    def ", 10)]
        self.assertLess(body.index('plan.get("cancelled")'), body.index("self.look_up("))


if __name__ == "__main__":
    unittest.main(verbosity=2)
