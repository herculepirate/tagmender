#!/usr/bin/env python3
"""INV-2: MusicBrainz busy during the investigation of the scans never stops Discogs' search.

The investigation (the full reading of every scan) found a barcode; MusicBrainz answered busy
(BRK-2) to its search; the whole investigation was abandoned, so Discogs - which holds the
release under that barcode - was never asked (a disc of a 14-CD box, each disc in a folder of
its own, its scans showing the box's barcode: Discogs-only it stayed an album-only Partial with
pressings to choose from). Synthetic fixtures only; no network."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_match import album, cand, CFG  # noqa: E402  (isolates XDG dirs and Picard.ini first)
import match_albums as ma  # noqa: E402

BARCODE = "0600753217597"
TEXT = "PRESTIGE  0 600753 217597"


def busy(*a, **k):
    raise ma.ProviderUnavailable("mb", "rate_limited", "skipped: busy to 8 of its last 10 requests")


class INV2_MusicBrainzBusyStillSearchesDiscogs(unittest.TestCase):

    def run_codes(self, mb, use_discogs=True, dg_found=None):
        a = album(barcodes=set(), catno_search=[])
        notes = []
        state = {"deep": "", "tried": set(), "asked": set(), "titled": False, "codes": [], "strong": [],
                 "dg_ids": [], "mb_ids": [], "found": 0, "kept_text": " ", "rings": False}
        box = cand(source="discogs", id="2259979", barcodes={BARCODE})
        dg = mock.Mock(return_value=[box] if dg_found is None else dg_found)
        with mock.patch.object(ma, "mb_search", side_effect=mb), \
                mock.patch.object(ma, "discogs_search", dg), \
                mock.patch.object(ma, "web_engine", return_value=("none", None)), \
                mock.patch.object(ma, "variant_release_links", return_value=([], [])):
            out = ma._investigate_codes(None, Path("/nonexistent"), a, CFG, None, None, None,
                                        {"status": "review", "best": None}, TEXT, state, notes,
                                        True, use_discogs)
        return a, notes, dg, out

    def test_INV2_discogs_is_searched_and_its_release_scored(self):
        a, notes, dg, (mb_res, dg_res, final, ) = self.run_codes(busy)
        self.assertEqual(dg.call_count, 1)
        self.assertIn("2259979", [str(s["cand"]["id"]) for s in (dg_res or {}).get("scored", [])])
        self.assertTrue(any("MusicBrainz" in n and "busy" in n for n in notes), notes)
        # BAR-4: the MusicBrainz half of the search failed: recorded
        self.assertTrue(a.get("investigation_search_failed"))
        self.assertEqual(set(a["barcodes"]), {BARCODE})

    def test_INV2_musicbrainz_only_still_raises(self):
        with self.assertRaises(ma.ProviderUnavailable):
            self.run_codes(busy, use_discogs=False)

    def test_INV2_a_bug_is_not_swallowed(self):
        def bug(*a, **k):
            raise KeyError("x")
        with self.assertRaises(KeyError):
            self.run_codes(bug)

    def test_INV2_musicbrainz_answering_is_unchanged(self):
        a, notes, dg, _ = self.run_codes(lambda *x: [])
        self.assertEqual(dg.call_count, 1)
        self.assertFalse(a.get("investigation_search_failed"))
        self.assertEqual(notes, [])

    def test_INV2_a_linked_release_musicbrainz_cannot_give_is_skipped(self):
        """A MusicBrainz release ID the code's other spellings found, MusicBrainz busy to it:
        noted, the Discogs results kept."""
        a = album(barcodes=set(), catno_search=[])
        notes = []
        state = {"deep": "", "tried": set(), "asked": set(), "titled": False, "codes": [], "strong": [],
                 "dg_ids": [], "mb_ids": [], "found": 0, "kept_text": " ", "rings": False}
        box = cand(source="discogs", id="2259979")       # (the code on none: its links asked)
        http = mock.Mock()
        http.get_json.side_effect = busy
        with mock.patch.object(ma, "mb_search", return_value=[]), \
                mock.patch.object(ma, "discogs_search", return_value=[box]), \
                mock.patch.object(ma, "web_engine", return_value=("none", None)), \
                mock.patch.object(ma, "variant_release_links", return_value=([], ["mb-linked"])):
            _, dg_res, _ = ma._investigate_codes(http, Path("/nonexistent"), a, CFG, None, None, None,
                                                 {"status": "review", "best": None}, TEXT, state, notes,
                                                 True, True)
        self.assertIn("2259979", [str(s["cand"]["id"]) for s in (dg_res or {}).get("scored", [])])
        self.assertTrue(any("MusicBrainz" in n for n in notes), notes)


class WEB6_CreditSplitWhileMusicBrainzBusy(unittest.TestCase):
    """WEB-6: a web album's credit of several names ("A & B"), MusicBrainz busy to the question
    whether it is one artist: split as when it knows none - the look-up never fails on it."""

    def test_WEB6_busy_splits_and_carries_on(self):
        import web_tag
        http = mock.Mock()
        http.get_json.side_effect = busy
        got = web_tag.album_artists(http, {"artist": "Miles Davis & Thelonious Monk", "title": "X"}, {})
        self.assertEqual(got, ["Miles Davis", "Thelonious Monk"])

    def test_WEB6_known_as_one_artist_kept_whole(self):
        import web_tag
        with mock.patch.object(web_tag, "mb_artist_id", return_value="mbid-1"):
            got = web_tag.album_artists(object(), {"artist": "Emerson, Lake & Palmer", "title": "X"}, {})
        self.assertEqual(got, ["Emerson, Lake & Palmer"])


if __name__ == "__main__":
    unittest.main()
