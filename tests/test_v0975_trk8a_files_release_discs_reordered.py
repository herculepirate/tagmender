"""TRK-8a (2026-12-08, open to the owner), from the owner's real test (Pavlov's Dog - Essential
Recordings 1974-2018, Discogs 31787873, a Discogs-only 5CD box the files name: its discs 3 and 4 the
other way round in the owner's folders): the release your files' own release ID names (any tagger's)
is compared with each file at its own track wherever it is on the release (TRK-8's view) - never on
the ID alone: every file's length must fit its own track and the titles agree. Synthetic candidates
through match_core.score_candidate."""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import match_core as mc  # noqa: E402

CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])
A = [("Julia", 192.0), ("Late November", 194.5), ("Song Dance", 301.3)]
B = [("Lost In America", 239.0), ("A Hardly Innocent Mind", 289.4), ("Pantomime", 322.2), ("Brown Eyes", 340.7)]


def album(ids=("31787873",)):
    tracks = [{"disc": d, "disc_tag": d, "num": i + 1, "title": t, "secs": s, "path": f"/nowhere/{d}{i}.flac"}
              for d, rows in ((1, A), (2, B)) for i, (t, s) in enumerate(rows)]
    return {"artist": "Pavlov's Dog", "title": "Essential Recordings 1974-2018", "year": 2024, "discs": 2,
            "tracks": tracks, "barcodes": set(), "catnos": set(), "tag_release_mb": set(),
            "tag_release_discogs": set(ids)}


def box(off=0.0):
    tracks = [{"disc": 1, "title": t, "secs": s} for t, s in B] + \
             [{"disc": 2, "title": t, "secs": s + (off if i == 0 else 0)} for i, (t, s) in enumerate(A)]
    return {"source": "discogs", "id": "31787873", "url": "u", "artist": "Pavlov's Dog",
            "title": "Essential Recordings 1974 - 2018", "year": 2024, "country": "Europe", "label": "Ruf",
            "catnos": {"ruf1313"}, "barcodes": set(), "disc_count": 2, "formats": {"cd"}, "tracks": tracks}


class TRK8a_FilesReleaseDiscsReordered(unittest.TestCase):
    def test_TRK8a_the_release_your_files_name_is_compared_track_by_track(self):
        s = mc.score_candidate(album(), box(), CFG)
        self.assertTrue(s["cand"].get("slots"), s["notes"])
        self.assertEqual((s["dur_frac"], s["titles_agree"]), (1.0, 7), s["notes"])
        self.assertTrue(any("TRK-8" in n for n in s["notes"]), s["notes"])

    def test_TRK8a_not_named_by_your_files_its_order_is_not_rearranged(self):
        s = mc.score_candidate(album(ids=()), box(), CFG)
        self.assertFalse(s["cand"].get("slots"))
        self.assertLess(s["dur_frac"] or 0, 1.0)

    def test_TRK8a_discs_placed_by_every_length_whatever_version_words_the_titles_carry(self):
        # (your titles "Brown Eyes (Live 1990)", "Pantomime (Live 1990)": no track placed by its title -
        # each disc by its track count and every length; the version's words aside, the titles agree)
        a = album()
        a["tracks"] = [dict(t, title=t["title"] + " (Live 1990)") if t["disc"] == 2 else t for t in a["tracks"]]
        s = mc.score_candidate(a, box(), CFG)
        self.assertEqual(s["cand"].get("slots"), [4, 5, 6, 0, 1, 2, 3], s["notes"])
        self.assertEqual(s["dur_frac"], 1.0, s["notes"])
        s = mc.score_candidate(dict(a, tag_release_discogs=set()), box(), CFG)
        self.assertFalse(s["cand"].get("slots"), "not named by your files: never rearranged")

    def test_TRK8a_the_files_release_id_never_tags_missing_tracks(self):
        # (review 2026-12-08: the files' release ID opens the disc-order view only, never the
        # missing-tracks one - a partial rip another tagger named stays as before)
        sys.path.insert(0, str(HERE))
        import test_missing_tracks as tm
        r = tm.decide(tm.album([1, 3, 5], tag_release_mb={"x1"}),
                      [tm.cand(barcodes=set(), catnos=set()), tm.cand(id="x2", barcodes=set(), catnos=set())])
        self.assertNotEqual(r["status"], "auto", r["why"])
        self.assertNotIn("missing", r["best"])

    def test_TRK8a_a_length_off_its_track_gives_no_view(self):
        s = mc.score_candidate(album(), box(off=40.0), CFG)
        self.assertFalse(s["cand"].get("slots"), s["notes"])


if __name__ == "__main__":
    unittest.main()
