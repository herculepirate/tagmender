"""A copy missing tracks, its album found (user, 2026-12-04: Mr. Big - "Live From The Living Room",
6 files of the CD's 10, and "Next Time Around - Best Of Mr. Big", 17 of 18, both left "Recording
only" though every file's title is the release's track in order; "Ensure this is a general
solution"):

- PAR-1: files lacking more than 3 of a release's tracks are still its album (Partial) when every
  file is titled and is one of its tracks in order - 4 files at least, half the release at least;
  fewer, or a title of none of its tracks, stays refused;
- PAR-2: when one database's release is established, the release the other database links to it
  failing on its tracks alone (no lengths listed, a track count of its own) is left out with a
  note - never a refusal of the album; an artist or title of another album still refuses it."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)

TITLES = ["Undertow", "Still Ain't Enough", "As Far As I Can See", "Voodoo Kiss", "Take Cover",
          "Around The World", "Stranger In My Life", "All The Way Up", "To Be With You", "Nobody Left"]
SECS = [330.0, 205.0, 246.0, 251.0, 321.0, 263.0, 300.0, 240.0, 220.0, 280.0]


def album(n, titles=None):
    titles = titles or TITLES
    return {"artist": "Band X", "title": "Live From The Room", "year": 2012, "discs": 1,
            "tracks": [{"disc": 1, "num": k + 1, "title": titles[k], "secs": SECS[k], "artist": "Band X"}
                       for k in range(n)],
            "barcodes": set(), "catnos": set()}


def cand(source="mb", lengths=True):
    return {"source": source, "id": "r1", "artist": "Band X", "title": "Live From The Room", "year": 2012,
            "tracks": [{"disc": 1, "num": k + 1, "title": t, "secs": SECS[k] if lengths else 0}
                       for k, t in enumerate(TITLES)],
            "formats": ["cd"], "barcodes": [], "catnos": [], "label": "", "country": "", "disc_count": 1,
            "url": "", "date": "2012"}


class MissingTracks(te.Base):
    def setUp(self):
        super().setUp()
        self.eng = self.engine(te.FakeHttp())

    def test_six_of_ten_every_title_in_order(self):
        sc, miss = self.eng._established(album(6), cand(), "MusicBrainz")
        self.assertEqual(miss, "", sc)

    def test_three_of_ten_is_too_few(self):
        sc, miss = self.eng._established(album(3), cand(), "MusicBrainz")
        self.assertTrue(miss)

    def test_a_title_of_none_of_its_tracks_refuses(self):
        titles = list(TITLES)
        titles[2] = "Some Other Song"
        sc, miss = self.eng._established(album(6, titles), cand(), "MusicBrainz")
        self.assertTrue(miss)


class LinkedTwinLeftOut(unittest.TestCase):
    def test_a_twin_listing_no_lengths_cannot_speak_against_the_files(self):
        import engine
        import match_core as mc
        self.assertTrue(engine._twin_unchecked(album(9), cand("discogs", lengths=False), mc.DEFAULT_CFG))

    def test_a_twin_listing_lengths_or_other_tracks_still_can(self):
        import engine
        import match_core as mc
        self.assertFalse(engine._twin_unchecked(album(9), cand("discogs", lengths=True), mc.DEFAULT_CFG))
        titles = list(TITLES)
        titles[1] = "Some Other Song"
        self.assertFalse(engine._twin_unchecked(album(9, titles), cand("discogs", lengths=False), mc.DEFAULT_CFG))
        other = dict(cand("discogs", lengths=False), title="Another Album")
        self.assertFalse(engine._twin_unchecked(album(9), other, mc.DEFAULT_CFG))


if __name__ == "__main__":
    unittest.main(verbosity=2)
