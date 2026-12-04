"""A tribute or compilation tagged with the artist it honours (user, 2026-12-04: Motörhead - "All The
Aces - Greek Motörbastards - A Tribute To Motörhead", album artist "Motörhead", its tracks by 1000
Mods, Stone Cold Dead, Kemerov ...; Discogs files it under "Various"):

- VAR-2: tracks credited to other artists than the album artist (three or more, on two thirds of the
  files, none naming it) are the album's artists, as VAR-1 has them under a "Various" album artist;
- QRY-10: a Discogs result titled exactly as your album is always compared, whoever it is credited
  to - the title ranking's artist part sank the tribute below the artist's own "All The Aces"."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

TITLE = "All The Aces - Greek Motörbastards - A Tribute To Motörhead"
BANDS = ["1000 Mods", "Stone Cold Dead", "Kemerov", "Bad Mojo", "Planet Of Zeus", "Nightfall"]


class OthersCredited(unittest.TestCase):
    def test_a_tribute(self):
        self.assertTrue(ma._others_credited("Motörhead", BANDS))

    def test_the_artists_own_album_or_guests(self):
        self.assertFalse(ma._others_credited("Motörhead", ["Motörhead"] * 6))
        self.assertFalse(ma._others_credited("Motörhead", ["Motörhead feat. Ozzy", "Motörhead", "Motörhead feat. X",
                                                           "Motörhead", "Motörhead", "Motörhead"]))
        self.assertFalse(ma._others_credited("Motörhead", ["Motörhead"] * 4 + ["A", "B"]))   # (a third only)
        self.assertFalse(ma._others_credited("Motörhead", ["A", "A", "B"]))                 # (two artists)
        self.assertFalse(ma._others_credited("", BANDS))


class Http:
    def __init__(self):
        self.urls = []

    def get_json(self, url, host):
        self.urls.append(url)
        if "database/search" in url:
            if "artist=" in url and "Greek" not in url:
                return {"results": [{"id": 100 + i, "title": "Motörhead - All The Aces", "year": "1993"}
                                    for i in range(8)]}
            if "release_title=" in url and "artist=" not in url:
                return {"results": [{"id": 8436262, "title": "Various - " + TITLE, "year": "2016"}]}
            return {"results": []}
        return None


class Tribute(te.Base):
    def setUp(self):
        super().setUp()
        from mutagen.flac import FLAC
        self.d = self.album("Motörhead", TITLE, n=3, folder="2016 - " + TITLE)
        for f, band in zip(sorted(self.d.glob("*.flac")), BANDS):
            t = FLAC(f)
            t["artist"] = band
            t.save()
        self.read = ma.read_album(self.d, "Motörhead", self.d.name)

    def test_read_with_its_track_artists(self):
        self.assertEqual(self.read["track_artists"], BANDS[:3])

    def test_the_release_under_various_scores_by_its_track_artists(self):
        cand = {"source": "discogs", "id": "8436262", "artist": "Various", "title": TITLE,
                "track_artists": BANDS[:3], "formats": ["cd"], "year": 2016,
                "tracks": [dict(t) for t in self.read["tracks"]], "barcodes": [], "catnos": [], "label": "",
                "country": "", "disc_count": 1, "url": "", "date": "2016"}
        s = mc.score_candidate(self.read, cand, dict(mc.DEFAULT_CFG))
        self.assertGreaterEqual(s["artist_sim"], 0.85, s)

    def test_the_release_titled_as_your_album_is_fetched(self):
        http = Http()
        eng = self.engine(http)
        try:
            ma.discogs_search(http, self.read, dict(eng.cfg, discogs_detail_fetch=3), eng.dm)
        except Exception:
            pass                                          # (the fake gives no release pages: only the asks matter)
        self.assertTrue(any("/releases/8436262" in u for u in http.urls), http.urls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
