# Review of accuracy wave A (2026-12-07), docs/MATCHING_RULES.md TRK-13 and ARU-1:
# - TRK-13: a title that starts with a number ("02-2 Minutes To Midnight", "08-22 Acacia Avenue")
#   was read as a two-digit disc and its track, laying a one-disc album out as several discs. A
#   two-digit disc is read only when the whole folder agrees.
# - ARU-1: an artist the album folder's own name gives ("Music/Elena Costa - Red Shoes") is known:
#   another artist's same-titled release is not written; and an unknown artist is decided only when
#   every length is within a rip's tolerance and one artist alone has releases of that title.
# Synthetic fixtures, no network.
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

TITLES = ["Aces High", "2 Minutes To Midnight", "Losfer Words", "7 Seconds", "The Duellists",
          "99 Luftballons", "Powerslave", "22 Acacia Avenue", "50_cent-in_da_club", "Rime"]


def read(names, tagged=False):
    infos = [(f"/x/{n}.flac", {"num": (k + 1 if tagged else 0), "disc": 0, "title": ("T" if tagged else "")})
             for k, n in enumerate(names)]
    ma.names_from_files(infos)
    return [(i.get("disc") or 0, i.get("num"), i.get("title")) for _p, i in infos]


class TRK13_FolderAgrees(unittest.TestCase):
    def test_TRK13_titles_starting_with_a_number_in_a_tagged_album_are_one_disc(self):
        names = [f"{k + 1:02d}-{t}" for k, t in enumerate(TITLES)]
        got = read(names, tagged=True)
        self.assertEqual([d for d, _n, _t in got], [0] * 10, got)
        self.assertEqual([n for _d, n, _t in got], list(range(1, 11)), got)

    def test_TRK13_titles_starting_with_a_number_untagged_are_one_disc(self):
        names = [f"{k + 1:02d}-{t}" for k, t in enumerate(TITLES)]
        got = read(names)
        self.assertEqual([d for d, _n, _t in got], [0] * 10, got)
        self.assertEqual([n for _d, n, _t in got], list(range(1, 11)), got)
        self.assertEqual(got[1][2], "2 Minutes To Midnight")
        self.assertEqual(got[7][2], "22 Acacia Avenue")

    def test_TRK13_one_file_whose_title_starts_with_a_number(self):
        for name, num, title in (("02-2 Minutes To Midnight", 2, "2 Minutes To Midnight"),
                                 ("08-22 Acacia Avenue", 8, "22 Acacia Avenue"),
                                 ("03-7 Seconds", 3, "7 Seconds"), ("01-99 Luftballons", 1, "99 Luftballons"),
                                 ("01-50_cent-in_da_club", 1, "50 cent-in da club")):
            self.assertEqual(read([name]), [(0, num, title)], name)

    def test_TRK13_a_folder_numbered_otherwise_is_no_disc(self):
        # ("02-1 Thing" beside "01-Intro": the folder numbers its tracks, "1 Thing" is a title)
        self.assertEqual(read(["01-Intro", "02-1 Thing", "03-Outro"]),
                         [(0, 1, "Intro"), (0, 2, "1 Thing"), (0, 3, "Outro")])

    def test_TRK13_a_track_tag_other_than_the_second_number_is_no_disc(self):
        # ("11-01 Morning", "11-02 Noon" tagged as tracks 11 and 12: the tags are not the second numbers)
        infos = [(f"/x/{n}.flac", {"num": k, "disc": 0, "title": "T"})
                 for n, k in (("11-01 Morning", 11), ("11-02 Noon", 12))]
        ma.names_from_files(infos)
        self.assertEqual([i.get("disc") or 0 for _p, i in infos], [0, 0])

    def test_TRK13_a_box_disc_still_read(self):
        # (a 12-disc box's eleventh disc, untagged and tagged with its tracks)
        names = [f"11-{k:02d} - Track {k}" for k in range(1, 9)]
        self.assertEqual(read(names), [(11, k, f"Track {k}") for k in range(1, 9)])
        self.assertEqual([d for d, _n, _t in read(names, tagged=True)], [11] * 8)
        # (two discs in one folder, each from 1)
        both = [f"{d:02d}-{k:02d} - T{d}{k}" for d in (10, 11) for k in (1, 2, 3)]
        self.assertEqual([(d, n) for d, n, _t in read(both)], [(d, k) for d in (10, 11) for k in (1, 2, 3)])


class TRK13_Engine(te.Base):
    LENS = [10000 * (i + 1) for i in range(10)]

    def mk(self):
        d = self.lib / "Iron Maiden" / "1984 - Powerslave"
        d.mkdir(parents=True)
        for i, t in enumerate(TITLES):
            meta = ["-metadata", "album=Powerslave", "-metadata", "albumartist=Iron Maiden",
                    "-metadata", f"title={t}", "-metadata", f"track={i + 1}"]
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={300 + 50 * i}:duration={10 * (i + 1)}", "-ar", "8000", "-ac", "1",
                            *meta, str(d / f"{i + 1:02d}-{t}.flac"), "-y"], check=True)
        return d

    def test_TRK13_tagged_album_whose_titles_start_with_numbers_identified_as_one_disc(self):
        d = self.mk()
        rel = te.mb_release("mb-p", "Iron Maiden", "Powerslave", lens=self.LENS)
        rel["media"][0]["tracks"] = [dict(t, title=n, recording=dict(t["recording"], title=n))
                                     for t, n in zip(rel["media"][0]["tracks"], TITLES)]
        eng = self.engine(te.FakeHttp(mb=[rel]))
        p = eng.identify(eng.albums_in(d)[0])
        self.assertEqual(p.status, "identified", p.why)
        self.assertEqual({t.get("discnumber", ["1"])[0] for t in p.targets}, {"1"})
        self.assertEqual([t.get("tracknumber", [""])[0] for t in p.targets], [str(k) for k in range(1, 11)])


class ARU1_FolderArtistOf(unittest.TestCase):
    def test_ARU1_the_head_of_an_artist_album_folder_name(self):
        self.assertEqual(ma.folder_artist_of("Elena Costa - Red Shoes", "Red Shoes"), "Elena Costa")
        self.assertEqual(ma.folder_artist_of("Band Q - Red Shoes (2007)", "Red Shoes"), "Band Q")
        self.assertEqual(ma.folder_artist_of("Band Q - 2007 - Red Shoes", "Red Shoes"), "Band Q")

    def test_ARU1_no_artist_in_a_title_folder_name(self):
        for name in ("Red Shoes", "2007 - Red Shoes", "[2007] Red Shoes", "Red Shoes - Disc 1", "CD1 - Red Shoes",
                     "New folder - Red Shoes", ""):
            self.assertEqual(ma.folder_artist_of(name, "Red Shoes"), "", name)


class ARU1_FolderNamesTheArtist(te.Base):
    def go(self, parent, folder, credit="Band P"):
        d = self.album(parent, "Red Shoes", n=4, folder=folder, albumartist="")
        other = te.mb_release("mb-p", credit, "Red Shoes", lens=[10000, 20000, 30000, 40000])
        eng = self.engine(te.FakeHttp(mb=[other]))
        album = eng.albums_in(d)[0]
        return album, eng.identify(album)

    def test_ARU1_another_artists_release_not_written_for_an_artist_folder_name(self):
        for parent, folder in (("Music", "Elena Costa - Red Shoes"), ("Downloads", "Band Q - Red Shoes (2007)")):
            _a, p = self.go(parent, folder)
            self.assertNotEqual(p.status, "identified", (folder, p.why))
            self.assertFalse({t.get("albumartist", [""])[0] for t in p.targets} & {"Band P"}, folder)

    def test_ARU1_the_artist_the_folder_names_identifies(self):
        _a, p = self.go("Music", "Elena Costa - Red Shoes", credit="Elena Costa")
        self.assertEqual(p.status, "identified", p.why)

    def test_ARU1_a_folder_named_as_the_title_alone_is_still_generic(self):
        # ("Downloads/2007 - Red Shoes": a year and the title, no artist)
        _a, p = self.go("Downloads", "2007 - Red Shoes")
        self.assertEqual(p.status, "identified", p.why)


CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])


def aru_album(**kw):
    a = {"artist": "New folder", "title": "Symphony No. 5", "year": 0, "discs": 1, "artist_unknown": True,
         "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": 100.0 * (i + 1)} for i in range(4)],
         "barcodes": set(), "catnos": set()}
    a.update(kw)
    return a


def aru_cand(secs, artist, rid="r1", title="Symphony No. 5"):
    return {"id": rid, "title": title, "artist": artist, "year": 2007, "country": "DE", "barcodes": set(),
            "catnos": set(), "labels": [], "formats": ["CD"], "disc_count": 1,
            "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": s} for i, s in enumerate(secs)]}


class ARU1_Strict(unittest.TestCase):
    EXACT = [100.0, 200.5, 300.0, 399.5]

    def test_ARU1_every_length_within_a_second(self):
        s = mc.score_candidate(aru_album(), aru_cand(self.EXACT, "Bernstein"), CFG)
        self.assertTrue(mc.artist_unknown_fits(s, CFG))
        # (another performance of the work, every movement 2 s longer: within the album tolerance, not a rip's)
        s = mc.score_candidate(aru_album(), aru_cand([102.0, 202.0, 302.0, 402.0], "Karajan"), CFG)
        self.assertEqual(s["dur_frac"], 1.0)
        self.assertFalse(mc.artist_unknown_fits(s, CFG))

    def test_ARU1_the_title_found_by_two_artists_is_held(self):
        mine = mc.score_candidate(aru_album(), aru_cand(self.EXACT, "Bernstein"), CFG)
        other = mc.score_candidate(aru_album(), aru_cand([130.0, 260.0, 330.0, 480.0], "Karajan", "r2"), CFG)
        self.assertEqual(mc.classify([mine], CFG)["status"], "auto")
        res = mc.classify([mine, other], CFG)
        self.assertNotEqual(res["status"], "auto", res["why"])
        # (the title's search hits by another artist, never fetched: held too)
        hits = mc.score_candidate(aru_album(title_hit_artists=["Bernstein", "Karajan"]),
                                  aru_cand(self.EXACT, "Bernstein"), CFG)
        self.assertNotEqual(mc.classify([hits], CFG)["status"], "auto")
        # (the same artist credited twice is one artist)
        one = mc.score_candidate(aru_album(title_hit_artists=["Bernstein", "bernstein"]),
                                 aru_cand(self.EXACT, "Bernstein"), CFG)
        self.assertEqual(mc.classify([one], CFG)["status"], "auto")

    def test_ARU1_the_searches_record_the_titles_artists(self):
        class Http:
            def get_json(self, url, host):
                if "/ws/2/release/?" in url:
                    return {"releases": [
                        {"id": "r1", "title": "Symphony No. 5", "track-count": 4,
                         "artist-credit": [{"name": "Bernstein", "joinphrase": ""}]},
                        {"id": "r2", "title": "Symphony No. 5", "track-count": 4,
                         "artist-credit": [{"name": "Karajan", "joinphrase": ""}]},
                        {"id": "r3", "title": "Other Title", "track-count": 4,
                         "artist-credit": [{"name": "Somebody", "joinphrase": ""}]}]}
                return None
        album = aru_album(catno_search=[], label_catnos=[])
        ma.mb_search(Http(), album, CFG)
        self.assertEqual(sorted(album["title_hit_artists"]), ["Bernstein", "Karajan"])
        known = aru_album(artist_unknown=False, catno_search=[], label_catnos=[])
        ma.mb_search(Http(), known, CFG)
        self.assertNotIn("title_hit_artists", known)


class ARU1_StrictEngine(te.Base):
    def go(self, rels):
        d = self.album("Downloads", "Symphony No. 5", n=4, folder="New folder", albumartist="")
        eng = self.engine(te.FakeHttp(mb=rels))
        return eng.identify(eng.albums_in(d)[0])

    def test_ARU1_another_performer_two_seconds_off_not_written(self):
        other = te.mb_release("mb-k", "Berliner Philharmoniker, Karajan", "Symphony No. 5",
                              lens=[12000, 22000, 32000, 42000], aid="a-k")
        p = self.go([other])
        self.assertNotEqual(p.status, "identified", p.why)

    def test_ARU1_two_performers_of_the_title_not_written(self):
        other = te.mb_release("mb-k", "Berliner Philharmoniker, Karajan", "Symphony No. 5",
                              lens=[12000, 22000, 32000, 42000], aid="a-k")
        mine = te.mb_release("mb-b", "New York Philharmonic, Bernstein", "Symphony No. 5",
                             lens=[10000, 20000, 30000, 40000], aid="a-b")
        p = self.go([other, mine])
        self.assertNotEqual(p.status, "identified", p.why)

    def test_ARU1_one_artist_every_length_within_a_second_written(self):
        mine = te.mb_release("mb-b", "New York Philharmonic, Bernstein", "Symphony No. 5",
                             lens=[10000, 20500, 30000, 39500], aid="a-b")
        p = self.go([mine])
        self.assertEqual(p.status, "identified", p.why)


if __name__ == "__main__":
    unittest.main()
