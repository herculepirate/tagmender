# ARU-1 (docs/MATCHING_RULES.md), review of accuracy wave A (2026-12-07): files naming no artist in a
# generic container ("Downloads/New folder") are held when two artists have releases of the title -
# but a rival found only by the Discogs search was missed: each database's result was classified
# alone, MusicBrainz's before the Discogs search had answered, and its sure pick was taken. The
# check is now made on both databases' answers together, whatever order they came in.
# Synthetic fixtures, no network.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

LENS = [10000, 20000, 30000, 40000]


class ARU1_DiscogsRival(te.Base):
    def identify(self, mb, dg, concurrent):
        old = ma.CONCURRENT_SOURCES
        ma.CONCURRENT_SOURCES = concurrent
        try:
            d = self.album("Downloads", "Symphony No. 5", n=4, folder="New folder", albumartist="")
            eng = self.engine(te.FakeHttp(mb=mb, dg=dg))
            return eng.identify(eng.albums_in(d)[0])
        finally:
            ma.CONCURRENT_SOURCES = old

    def bernstein(self):
        return te.mb_release("mb-b", "New York Philharmonic, Bernstein", "Symphony No. 5", lens=LENS, aid="a-b")

    def test_ARU1_rival_only_on_discogs_holds_the_musicbrainz_pick(self):
        karajan = te.dg_release(905, "Herbert von Karajan", "Symphony No. 5", durs=("0:52", "1:40", "2:30", "3:30"))
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                p = self.identify([self.bernstein()], [karajan], concurrent)
                self.assertNotEqual(p.status, "identified", (p.status, p.why))
                self.assertTrue(any("ARU-1" in w and "Karajan" in w for w in p.why), p.why)

    def test_ARU1_one_artist_in_both_databases_still_decides(self):
        same = te.dg_release(906, "New York Philharmonic, Bernstein", "Symphony No. 5",
                             durs=("0:10", "0:20", "0:30", "0:40"))
        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                p = self.identify([self.bernstein()], [same], concurrent)
                self.assertEqual(p.status, "identified", p.why)

    def test_ARU1_combine_unites_both_results(self):
        # (combine itself: a MusicBrainz result sure by ARU-1 whose own lists name one artist, and a
        # Discogs result naming another - held, in either argument order of the scores' lists)
        cfg = dict(mc.DEFAULT_CFG)
        best = {"cand": {"artist": "Bernstein", "source": "mb", "id": "mb-b", "tracks": [{}] * 4},
                "confidence": 96.0, "aru1_decided": True, "artist_unknown": True,
                "title_sim": 1.0, "artist_sim": 0.0, "title_hit_artists": ("Bernstein",), "notes": []}
        mb = {"status": "auto", "best": best, "scored": [best], "why": [], "source": "mb"}
        rival = {"cand": {"artist": "Herbert von Karajan", "source": "discogs", "id": "905", "tracks": [{}] * 4},
                 "confidence": 60.0, "artist_unknown": True, "title_sim": 1.0, "artist_sim": 0.0,
                 "title_hit_artists": ("Bernstein", "Herbert von Karajan"), "notes": []}
        dg = {"status": "nomatch", "best": rival, "scored": [rival], "why": ["low"], "source": "discogs"}
        out = mc.aru1_held(mb, dg, cfg)
        self.assertEqual(out["status"], "review")
        self.assertTrue(any("ARU-1" in w for w in out["why"]), out["why"])
        self.assertEqual(mc.aru1_held(dg, mb, cfg), dg)
        alone = mc.aru1_held(mb, None, cfg)
        self.assertEqual(alone["status"], "auto")


if __name__ == "__main__":
    unittest.main()
