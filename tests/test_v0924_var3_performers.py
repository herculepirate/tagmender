"""VAR-3 (user, 2026-12-04: "Why is this partial ????" - Ghost Train Orchestra and Kronos Quartet -
Songs And Symphoniques: The Music Of Moondog, a CD rip whose barcode and catalogue number are the
Discogs CD's, held Partial at 84.5): the files' album artist is the composer MusicBrainz credits
first ("Moondog"), every track by "Ghost Train Orchestra"; Discogs credits the release "Ghost Train
Orchestra And Kronos Quartet". The track artist two thirds of the files credit, not the album
artist, is compared with the release's artist too."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

GTO = "Ghost Train Orchestra"
TITLE = "Songs And Symphoniques: The Music Of Moondog"


class LeadTrackArtist(unittest.TestCase):
    def test_the_performers_under_a_composer(self):
        self.assertEqual(ma._lead_track_artist("Moondog", [GTO] * 5 + ["Moondog"]), GTO)
        self.assertEqual(ma._lead_track_artist("Moondog; Ghost Train Orchestra, Kronos Quartet", [GTO] * 3), GTO)

    def test_none_otherwise(self):
        self.assertEqual(ma._lead_track_artist("Moondog", ["Moondog"] * 6), "")
        self.assertEqual(ma._lead_track_artist("Moondog", ["Moondog feat. X"] * 6), "")
        self.assertEqual(ma._lead_track_artist("Moondog", [GTO, GTO, "A", "B", "C", "D"]), "")   # (a third)
        self.assertEqual(ma._lead_track_artist("", [GTO] * 3), "")
        self.assertEqual(ma._lead_track_artist("Moondog", [GTO]), "")


class Scored(te.Base):
    def test_the_release_crediting_the_performers_scores_by_them(self):
        from mutagen.flac import FLAC
        d = self.album("Moondog", TITLE, n=3)
        for f in d.glob("*.flac"):
            t = FLAC(f)
            t["artist"] = GTO
            t.save()
        read = ma.read_album(d, "Moondog", d.name)
        self.assertEqual(read["lead_track_artist"], GTO)
        cand = {"source": "discogs", "id": "32214213", "artist": GTO + " And Kronos Quartet", "title": TITLE,
                "formats": ["cd"], "year": 2023, "tracks": [dict(t) for t in read["tracks"]], "barcodes": [],
                "catnos": [], "label": "", "country": "", "disc_count": 1, "url": "", "date": "2023"}
        s = mc.score_candidate(read, cand, dict(mc.DEFAULT_CFG))
        self.assertGreaterEqual(s["artist_sim"], 0.85, s)


if __name__ == "__main__":
    unittest.main(verbosity=2)
