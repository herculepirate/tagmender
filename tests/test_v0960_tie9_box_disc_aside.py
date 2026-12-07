# TIE-9 (docs/MATCHING_RULES.md): your album's own releases tie with a disc of a box set of another
# title (Led Zeppelin - In Through the Out Door: disc 11 of "Definitive Collection", dated 1962 in
# the index) - the "released first" tie-break (TIE-1's original pressing, then the earliest entry)
# picked the box's disc, and the box's group was written for the album (benchmark C7). Now, when
# the tie holds the album's own releases, a box disc of another title is set aside before those
# tie-breaks; a box titled as the album, or a tie of box discs alone, are as before. Synthetic.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import match_core as mc  # noqa: E402


def s(rid, date, box_title=None, title="In Through the Out Door", source="mb"):
    c = {"id": rid, "source": source, "title": title, "artist": "Led Zeppelin", "date": date,
         "year": int(date[:4]), "label": "Label", "country": "US", "release_types": ["album"],
         "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": 100.0} for i in range(7)]}
    c["release_group"] = "rg-own"
    if box_title:
        c.update(box_disc=11, box_title=box_title, release_group=f"rg-{rid}")
    return {"cand": c, "confidence": 100.0, "artist_sim": 1.0, "title_sim": 1.0, "tracks_ok": True}


BOX = s("box", "1962-01-01", box_title="Definitive Collection")
OWN79 = s("own79", "1979-08-15")
OWN94 = s("own94", "1994-01-01")


class TIE9_BoxDiscAside(unittest.TestCase):
    def test_TIE9_released_first_stays_with_the_albums_own_releases(self):
        pick, why = mc.prefer_original([BOX, OWN94, OWN79])
        self.assertEqual(pick["cand"]["id"], "own79", why)

    def test_TIE9_one_own_release_left_is_the_pick(self):
        pick, why = mc.prefer_original([BOX, OWN79])
        self.assertEqual(pick["cand"]["id"], "own79", why)

    def test_TIE9_earliest_entry_stays_with_the_albums_own_releases(self):
        # (before: the box's other group in the tie, no entry picked at all)
        pick, why = mc.earliest_entry([BOX, OWN94, s("own94b", "1994-01-01")])
        self.assertIn(pick["cand"]["id"], ("own94", "own94b"), why)

    def test_TIE9_a_box_titled_as_the_album_stays_in_the_tie(self):
        # (a deluxe box of the album itself: its disc is the album's own release, released first)
        deluxe = s("deluxe", "1962-01-01", box_title="In Through the Out Door (Deluxe Edition)")
        pick, _why = mc.prefer_original([deluxe, OWN79])
        self.assertEqual(pick["cand"]["id"], "deluxe")

    def test_TIE9_box_discs_alone_as_before(self):
        other = s("box2", "1990-01-01", box_title="Complete Studio Recordings")
        pick, _why = mc.prefer_original([BOX, other])
        self.assertEqual(pick["cand"]["id"], "box")

    def test_TIE9_same_pick_whatever_the_order(self):
        self.assertEqual(mc.prefer_original([OWN79, BOX, OWN94])[0]["cand"]["id"],
                         mc.prefer_original([OWN94, OWN79, BOX])[0]["cand"]["id"])


if __name__ == "__main__":
    unittest.main()
