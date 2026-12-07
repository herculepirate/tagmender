# Review of accuracy wave B, search side (2026-12-07, docs/ARCHITECTURE_V2.md decision 17):
#   ARU-1  a Discogs rival the search found counts even when its release details then fail
#   DSC-14 a one-disc tie keeps disc numbers only when they read 1 of 1 (never a box disc's numbering)
#   TRK-13 a disc numbered from 2 counts only with two tracks or more on it
#   ARU-1  grouping the title's artists does not depend on the order the names come in
# Synthetic fixtures, no network.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

LENS = [10000, 20000, 30000, 40000]


class DetailDown(te.FakeHttp):
    """Discogs' search answers; every release detail request fails (an outage)."""
    def get_json(self, url, host):
        if host == "discogs" and "/releases/" in url:
            raise ma.ProviderUnavailable("discogs", "outage", "HTTP 503")
        return super().get_json(url, host)


class ARU1_DiscogsDetailFailure(te.Base):
    def identify(self, http, concurrent):
        old = ma.CONCURRENT_SOURCES
        ma.CONCURRENT_SOURCES = concurrent
        try:
            d = self.album("Downloads", "Symphony No. 5", n=4, folder="New folder", albumartist="")
            eng = self.engine(http)
            return eng.identify(eng.albums_in(d)[0])
        finally:
            ma.CONCURRENT_SOURCES = old

    def test_ARU1_rival_from_discogs_search_holds_when_details_fail(self):
        bern = te.mb_release("mb-b", "New York Philharmonic, Bernstein", "Symphony No. 5", lens=LENS, aid="a-b")
        karajan = te.dg_release(905, "Herbert von Karajan", "Symphony No. 5", durs=("0:52", "1:40", "2:30", "3:30"))
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                p = self.identify(DetailDown(mb=[bern], dg=[karajan]), concurrent)
                self.assertNotEqual(p.status, "identified", (p.status, p.why))
                self.assertTrue(any("ARU-1" in w and "Karajan" in w for w in p.why), p.why)

    def test_ARU1_one_artist_with_details_failing_still_decides(self):
        bern = te.mb_release("mb-b", "New York Philharmonic, Bernstein", "Symphony No. 5", lens=LENS, aid="a-b")
        same = te.dg_release(906, "New York Philharmonic, Bernstein", "Symphony No. 5",
                             durs=("0:10", "0:20", "0:30", "0:40"))
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                p = self.identify(DetailDown(mb=[bern], dg=[same]), concurrent)
                self.assertEqual(p.status, "identified", p.why)


class DSC14_OneDiscTieKeepsOnlyOneOfOne(unittest.TestCase):
    TIED = [{"formats": ["CD"], "layout": [11]}, {"formats": ["Digital Media"], "layout": [11]}]

    def test_DSC14_box_disc_numbering_dropped_in_a_one_disc_tie(self):
        # (a box's disc renumbered to its one-disc layout, tagged "disc 3 of 5", tied with a CD and a
        # download of one disc: its set numbering is not theirs)
        tags = {"album": ["Album X"], "discnumber": ["3"], "totaldiscs": ["5"], "tracknumber": ["2"],
                "totaltracks": ["11"]}
        out = mc.album_only_tags(dict(tags), self.TIED)
        self.assertNotIn("discnumber", out)
        self.assertNotIn("totaldiscs", out)
        # (disc 1 of a side-less multi-LP: 1 of 2 is no one-disc pressing's either)
        out = mc.album_only_tags(dict(tags, discnumber=["1"], totaldiscs=["2"]), self.TIED)
        self.assertNotIn("discnumber", out)
        self.assertNotIn("totaldiscs", out)

    def test_DSC14_one_of_one_or_no_total_kept(self):
        tags = {"album": ["Album X"], "discnumber": ["1"], "totaldiscs": ["1"], "tracknumber": ["2"]}
        out = mc.album_only_tags(dict(tags), self.TIED)
        self.assertEqual((out.get("discnumber"), out.get("totaldiscs")), (["1"], ["1"]))
        out = mc.album_only_tags({"album": ["Album X"], "discnumber": ["1"]}, self.TIED)
        self.assertEqual(out.get("discnumber"), ["1"])


class TRK13_OneTrackDiscsFromTwo(unittest.TestCase):
    def read(self, names):
        infos = [(f"/x/{n}.flac", {}) for n in names]
        return ma._two_digit_discs(infos)

    def test_TRK13_a_disc_from_track_2_needs_two_tracks(self):
        # (a sonata's movements numbered within it: four files are no four discs)
        self.assertIsNone(self.read(["01-1. Allegro", "02-2. Presto", "03-1. Largo", "04-2. Vivace"]))

    def test_TRK13_no_more_discs_than_files(self):
        self.assertIsNone(self.read(["01-1 Allegro", "02-1 Largo"]))

    def test_TRK13_disc_missing_its_first_track_still_read(self):
        got = self.read(["10-01 A", "10-02 B", "11-02 C", "11-03 D"])
        self.assertEqual(sorted(v[:2] for v in got.values()), [(10, 1), (10, 2), (11, 2), (11, 3)])


class ARU1_ArtistGroupingIsSymmetric(unittest.TestCase):
    def count(self, names):
        return len(mc.aru1_title_artists({"title_hit_artists": tuple(names)}, [], dict(mc.DEFAULT_CFG)))

    def test_ARU1_both_name_orders_give_the_same_count(self):
        for names in (["Various Artists", "Various"], ["Various Artists", "Bernstein"],
                      ["Herbert von Karajan", "Karajan, Herbert von"], ["Miles Davis Quintet", "Miles Davis"]):
            with self.subTest(names=names):
                self.assertEqual(self.count(names), self.count(list(reversed(names))))
        self.assertEqual(self.count(["Various", "Various Artists"]), 1)
        self.assertEqual(self.count(["various artists", "Various"]), 1)
        self.assertEqual(self.count(["Various", "Bernstein"]), 2)


if __name__ == "__main__":
    unittest.main()
