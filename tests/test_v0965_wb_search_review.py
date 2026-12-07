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


if __name__ == "__main__":
    unittest.main()
