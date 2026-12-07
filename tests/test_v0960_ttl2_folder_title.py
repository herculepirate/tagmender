# TTL-2 and QRY-12 (docs/MATCHING_RULES.md): the album tag names another album ("Live") while the
# folder names yours ("Back 2 Basic") - benchmark C3, 25 units. QRY-12: the folder's title is
# searched right after the tag's own title-and-artist search, before enough hits of the tag's title
# end the search, and it is kept whenever it is not the tag's title (not only when under 0.85
# similar). TTL-2: a release is scored by the better of the tag's and the folder's title when they
# disagree - only when its track lengths agree with your files too (two sources against one tag).
# Synthetic fixtures, no network.
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import executor  # noqa: E402
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402
import plan as planmod  # noqa: E402

CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])


def album(**kw):
    a = {"artist": "Band W", "title": "Live", "year": 2009, "discs": 1,
         "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": 100.0 * (i + 1)} for i in range(4)],
         "barcodes": set(), "catnos": set()}
    a.update(kw)
    return a


def cand(title, secs, artist="Band W", rid="r1"):
    return {"id": rid, "title": title, "artist": artist, "year": 2009, "country": "DE", "barcodes": set(),
            "catnos": set(), "labels": [], "formats": ["CD"], "disc_count": 1,
            "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": s} for i, s in enumerate(secs)]}


MINE = [100.0, 200.0, 300.0, 400.0]
OTHER = [250.0, 170.0, 420.0, 90.0]


class QRY12_FolderTitleSearch(unittest.TestCase):
    def test_QRY12_the_folders_title_is_asked_before_the_tags_hits_end_the_search(self):
        # (every search answers five hits titled as the tag with your track count: before, the
        # search ended there and the folder's title was never asked)
        asked = []

        class H:
            def get_json(self, url, host):
                asked.append(unquote(url))
                if "query=" in url:
                    return {"releases": [{"id": f"live{i}", "title": "Live", "track-count": 4,
                                          "media": [{"track-count": 4}]} for i in range(5)]}
                return None
        ma.mb_search(H(), album(folder_title="Back 2 Basic"), dict(CFG, mb_detail_fetch=0))
        self.assertTrue(any('release:"Back 2 Basic" AND artist:"Band W"' in u for u in asked), asked)

    def test_QRY12_no_folder_title_no_extra_search(self):
        asked = []

        class H:
            def get_json(self, url, host):
                asked.append(unquote(url))
                return {"releases": []} if "query=" in url else None
        ma.mb_search(H(), album(), CFG)
        self.assertFalse(any("Back 2 Basic" in u for u in asked))

    def test_QRY12_folder_title_kept_whenever_it_is_not_the_tags(self):
        # (similar but not the same: kept; the same title written otherwise: none)
        self.assertEqual(ma._folder_title_of("Back 2 Basics", "Back 2 Basic", "Band W"), "Back 2 Basics")
        self.assertEqual(ma._folder_title_of("Band W - Back 2 Basic [FLAC]", "Back 2 Basic", "Band W"), "")
        self.assertEqual(ma._folder_title_of("2009 - back 2 basic", "Back 2 Basic", "Band W"), "")


class TTL2_FolderTitleScore(unittest.TestCase):
    def score(self, a, c):
        return mc.score_candidate(a, c, CFG)

    def test_TTL2_the_folders_title_counts_when_the_lengths_agree(self):
        s = self.score(album(folder_title="Back 2 Basic"), cand("Back 2 Basic", MINE))
        self.assertEqual(s["title_sim"], 1.0, s["notes"])

    def test_TTL2_not_when_the_lengths_disagree(self):
        # (another album of the folder's title, other lengths: the tag's title stands)
        s = self.score(album(folder_title="Back 2 Basic"), cand("Back 2 Basic", OTHER))
        self.assertLess(s["title_sim"], 0.85, s["notes"])

    def test_TTL2_the_tags_title_still_counts_for_its_release(self):
        # (the tag's album of other lengths: scored by the tag's title as before; the folder's
        # album, the lengths agreeing, now scores above it)
        live = self.score(album(folder_title="Back 2 Basic"), cand("Live", OTHER, rid="live"))
        mine = self.score(album(folder_title="Back 2 Basic"), cand("Back 2 Basic", MINE, rid="b2b"))
        self.assertEqual(live["title_sim"], 1.0)
        self.assertGreater(mine["confidence"], live["confidence"])

    def test_TTL2_not_for_a_set_of_discs(self):
        # (a set's folder names the set, its discs' tags their own titles: DSC's to decide)
        a = album(folder_title="Back 2 Basic", discs=2,
                  tracks=[{"disc": 1 + i // 2, "num": i % 2 + 1, "title": f"T{i}", "secs": s} for i, s in enumerate(MINE)])
        c = cand("Back 2 Basic", MINE)
        c.update(disc_count=2, tracks=[dict(t, disc=1 + i // 2) for i, t in enumerate(c["tracks"])])
        self.assertLess(self.score(a, c)["title_sim"], 0.85)

    def test_TTL2_no_folder_title_as_before(self):
        s = self.score(album(), cand("Back 2 Basic", MINE))
        self.assertLess(s["title_sim"], 0.85)


class TTL2_Engine(te.Base):
    def run_it(self, d, rels):
        http = te.FakeHttp(mb=rels)
        eng = self.engine(http)
        return eng, eng.identify(eng.albums_in(d)[0])

    def test_TTL2_the_folders_album_identified_over_the_tags(self):
        d = self.album("Band W", "Live", n=3, folder="Back 2 Basic")           # (files of 10, 20, 30 s)
        mine = te.mb_release("mb-b2b", "Band W", "Back 2 Basic", lens=[10000, 20000, 30000])
        live = te.mb_release("mb-live", "Band W", "Live", lens=[45000, 61000, 77000])
        eng, p = self.run_it(d, [live, mine])
        # (nothing of the copy proves a pressing: the album's tags, PRF-1 - the folder's album, its
        # group; never the tag's "Live")
        self.assertEqual(p.status, "identified", p.why)
        self.assertEqual([c.get("id") for c in p.candidates or ()][:1], ["mb-b2b"])
        self.assertEqual({t.get("album", [""])[0] for t in p.targets}, {"Back 2 Basic"})
        self.assertEqual({t.get("musicbrainz_releasegroupid", [""])[0] for t in p.targets}, {"rg-mb-b2b"})
        # (idempotent: planned again on its own written files, the same album and nothing to change)
        executor.Executor(planmod.build([p], eng.profile, "job1")).run()
        eng2, p2 = self.run_it(d, [live, mine])
        self.assertEqual((p2.status, p2.release_id), (p.status, p.release_id), p2.why)
        self.assertEqual([c.get("id") for c in p2.candidates or ()][:1], ["mb-b2b"])
        b = planmod.build([p2], eng2.profile, "job2")["albums"][0]
        self.assertFalse(planmod.has_work(b), [fe.get("changes") for fe in b["files"]])

    def test_TTL2_the_folders_title_of_other_lengths_is_not_taken(self):
        d = self.album("Band W", "Live", n=3, folder="Back 2 Basic")
        other = te.mb_release("mb-b2b", "Band W", "Back 2 Basic", lens=[45000, 61000, 77000])
        _, p = self.run_it(d, [other])
        self.assertNotEqual(p.status, "identified", p.why)
        self.assertNotIn("rg-mb-b2b", {t.get("musicbrainz_releasegroupid", [""])[0] for t in p.targets})


if __name__ == "__main__":
    unittest.main()
