"""MBW-2: an unproven album's MusicBrainz release ID is its group's original in your copy's format
(user, 2026-12-05): with recording IDs and no release ID, Picard loads every file as a standalone
recording, and saving it there writes "[standalone recordings]" as its album (moe. - This is Not,
We Are). OUT-2: a database busy while an album-only album's tags are fetched holds the album,
looked up again later - never "Recordings only" (Minco Eggersman - Unifony). No network."""
import os as _os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v0819_album_artist_and_other_kind as ok  # noqa: E402
import engine  # noqa: E402
import levels  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402


def setUpModule():
    ok.setUpModule()


def tearDownModule():
    ok.tearDownModule()


ORIG = "85f62c3f-846c-4dea-bc3c-7bc3d626df15"


class Mbw2(ok.Base):
    def album_only(self, mark):
        eng = self.engine(ok.FakeHttp(), source="discogs_preferred")
        t = {"album": ["This is Not, We Are"], "albumartist": ["moe."], "musicbrainz_albumid": [ORIG],
             "musicbrainz_releasegroupid": ["3c811cc1"], "catalognumber": ["FAT-1"], "barcode": ["123"]}
        if mark:
            t["~mbw_original"] = [ORIG]
        p = pl.Proposal(source_dir=str(self.lib), files=[], targets=[t], status="identified")
        p = eng._album_only(p, {"unproven": True, "tied": []}, pooled=True)
        return eng, p

    def test_the_originals_release_id_is_written_the_album_unproven(self):
        eng, p = self.album_only(True)
        t = p.targets[0]
        self.assertEqual(t.get("musicbrainz_albumid"), [ORIG])
        self.assertEqual(t.get("discogs_pressing"), ["unproven"])
        for k in ("catalognumber", "barcode"):
            self.assertNotIn(k, t)                       # (never the pressing's)
        self.assertIn("MBW-2", " ".join(p.why))
        kept = levels.restrict(dict(t), eng.profile, "album_only")
        self.assertEqual(kept.get("musicbrainz_albumid"), [ORIG])

    def test_without_the_mark_no_release_id(self):
        eng, p = self.album_only(False)
        self.assertNotIn("musicbrainz_albumid", p.targets[0])
        self.assertNotIn("musicbrainz_albumid", levels.restrict(
            {"album": ["x"], "musicbrainz_albumid": [ORIG]}, eng.profile, "album_only"))


class Out2(ok.OtherKind):
    # (OtherKind's own tests run in their own module, not again here)
    test_it_is_filed_as_album_known_without_media_or_ids = None
    test_an_only_entry_of_another_media_is_no_tie_and_stays_with_a_person = None
    test_the_band_still_files_under_its_member = None

    def test_a_busy_database_writes_the_closest_never_a_weaker_tier(self):
        # (OUT-2 amended, ARCHITECTURE_V2 1b: a busy database holds nothing - the best candidate so far is
        # written album-wide, marked Partial, never filed on it, and looked up again by itself)
        busy = ma.ProviderUnavailable("mb", "rate_limited", "giving up on https://musicbrainz.org/ws/2/release/x")
        with mock.patch.object(engine.Engine, "_album_only", side_effect=busy):
            p, _a = self.run_album("Vinyl", "CD")
        self.assertEqual((p.status, p.tier, p.reason_codes), ("identified", "album_only", ["rate_limited"]), p.why)
        self.assertTrue(p.kept_in_place)
        self.assertNotIn("recording", p.tier)                  # (never Recordings only)


if __name__ == "__main__":
    unittest.main()
