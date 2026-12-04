"""PRF-3: a folder of numbered category folders ("1.lossylosses", "2.extreme", "3.ambient" ...),
each full of artists and albums, is read a category at a time - its albums listed as each is read -
never as one piece. DSC-10's numbered set and DSC-14's rip-logged set need every audio folder below
the folder to be one of its own sub-folders, so audio deeper down rules both out (user, 2026-12-04:
"Takes a LONG LONG time when i dragged a large collection into TM" - nothing listed for minutes)."""
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v0869_perf_listing as perf  # noqa: E402  (isolates XDG dirs first)
from test_v0869_perf_listing import album, sig  # noqa: E402
import engine  # noqa: E402


def build_categories(top: Path):
    for cat in ("1.lossylosses", "2.extreme", "3.ambient"):
        for i in range(3):
            album(top / cat / f"Band {cat} {i}" / f"200{i} - Album {i}", f"Band {cat} {i}", f"Album {i}")
    album(top / "4.newmusic" / "Opus Collection" / "01. First Part", "Opus Band", "First Part")   # (a set below)
    album(top / "4.newmusic" / "Opus Collection" / "02. Second Part", "Opus Band", "Second Part")


class NumberedCategories(perf.Base):
    def setUp(self):
        super().setUp()
        self.top = self.tmp / "complete"
        build_categories(self.top)
        self.sc = engine._Scan(self.e)

    def plan(self, d):
        return engine._plan_folder(self.e, d, self.sc, d, self.sc.listed(d))

    def test_read_a_category_at_a_time(self):
        p = self.plan(self.top)
        self.assertIsNotNone(p)
        self.assertEqual([ms for _f, ms in p[2]], [["1.lossylosses"], ["2.extreme"], ["3.ambient"], ["4.newmusic"]])

    def test_the_same_albums_as_the_whole_scan(self):
        self.assertEqual([sig(g) for g in self.e.albums_in(self.top)],
                         [sig(g) for g in engine._albums_whole(self.e, self.top)])
        self.assertTrue([g for g in self.e.albums_in(self.top) if g.set_shape])        # (the set below: still one)

    def test_listed_as_each_is_read(self):
        """The first category's albums come before the last category is read."""
        read, order = [], []
        real = engine._Scan.listed

        def listed(sc, folder):
            read.append(Path(folder))
            return real(sc, folder)
        with mock.patch.object(engine._Scan, "listed", listed):
            self.e.listing(self.top, meta={}, on_album=lambda a: order.append((a["source_dir"], len(read))))
        first_reads = order[0][1]
        last_cat = read.index(self.top / "4.newmusic")
        self.assertLess(first_reads, last_cat + 1)

    def test_folders_dropped_together_listed_as_each_is_read(self):
        """Several artists' folders dropped at once (within): the first one's albums come before
        the last one is read, in the whole scan's order."""
        cat = self.top / "1.lossylosses"
        within = [str(cat / "Band 1.lossylosses 0"), str(cat / "Band 1.lossylosses 2")]
        read, order = [], []
        real = engine._Scan.listed

        def listed(sc, folder):
            read.append(Path(folder))
            return real(sc, folder)
        with mock.patch.object(engine._Scan, "listed", listed):
            got = self.e.listing(cat, within=within, meta={}, on_album=lambda a: order.append(len(read)))
        self.assertEqual([a["source_dir"] for a in got["albums"]],
                         sorted(a["source_dir"] for a in got["albums"]))
        self.assertEqual(len(got["albums"]), 2)
        self.assertLess(order[0], read.index(Path(within[1])) + 1)

    def test_a_numbered_set_is_still_one_piece(self):
        self.assertIsNone(self.plan(self.top / "4.newmusic" / "Opus Collection"))

    def test_a_box_whose_parts_go_deeper_is_still_one_piece(self):
        """(DSC-20: a set its notes list may hold parts under "Bonus/")"""
        box = self.top / "Band J - Complete Studio Recordings"
        album(box / "01 - First Session", "Band J", "First Session")
        album(box / "02 - Second Session", "Band J", "Second Session")
        album(box / "Bonus" / "Rehearsals", "Band J", "Rehearsals")
        self.assertIsNone(self.plan(box))


if __name__ == "__main__":
    unittest.main(verbosity=2)
