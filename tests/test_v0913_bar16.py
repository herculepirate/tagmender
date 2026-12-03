# -*- coding: utf-8 -*-
"""0.9.13, BAR-16: scans of another edition. A release your disc ID is on, with as many tracks as
your files, against which only the barcode on your scans argues, is no other product when every
release a code of your scans names has another track count and none your disc ID (Martin Newell -
The Greatest Living Englishman: the 12-track US CD's scans, PIPECD 002, beside a rip of the
14-track UK CD, BAH 10, whose disc ID MusicBrainz has; the US CD had been picked by the scans)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import match_core as mc  # noqa: E402


def scored(rid, conf, *, code="", tracks_ok=True, toc=None, conflict=False, lift=None, source="mb"):
    clues = {"disc TOC": toc} if toc else {}
    return {"cand": {"source": source, "id": rid, "title": "T", "tracks": [{}] * (14 if tracks_ok else 12)},
            "confidence": conf, "code": code, "tracks_ok": tracks_ok, "clues": clues, "conflict": conflict,
            "scan_lift_conf": lift, "notes": ["barcode differs"] if conflict else []}


class BAR16(unittest.TestCase):
    def test_the_disc_id_release_is_lifted(self):
        disc = scored("uk", 80.8, toc=mc.EXACT_TOC_CLUE, conflict=True, lift=95.0)
        us = scored("us", 88.5, code="catalogue number (OCR)", tracks_ok=False)
        mc.scans_other_edition([disc, us])
        self.assertFalse(disc["conflict"])
        self.assertEqual(disc["confidence"], 95.0)
        self.assertIn(mc.SCANS_OTHER_EDITION, disc["notes"])

    def test_the_linked_discogs_twin_too(self):
        disc = scored("3535374", 80.8, toc=mc.TOC_CLUE, conflict=True, lift=94.0, source="discogs")
        mc.scans_other_edition([disc, scored("387563", 87.7, code="barcode", tracks_ok=False, source="discogs")])
        self.assertFalse(disc["conflict"])

    def test_not_when_a_scanned_code_names_a_release_of_your_track_count(self):
        disc = scored("uk", 80.8, toc=mc.EXACT_TOC_CLUE, conflict=True, lift=95.0)
        mc.scans_other_edition([disc, scored("other", 85.0, code="barcode", tracks_ok=True)])
        self.assertTrue(disc["conflict"])

    def test_not_when_the_scanned_codes_release_has_your_disc_id(self):
        disc = scored("uk", 80.8, toc=mc.EXACT_TOC_CLUE, conflict=True, lift=95.0)
        mc.scans_other_edition([disc, scored("us", 85.0, code="barcode", tracks_ok=False, toc=mc.TOC_CLUE)])
        self.assertTrue(disc["conflict"])

    def test_not_without_your_disc_id(self):
        plain = scored("uk", 80.8, conflict=True, lift=95.0)
        mc.scans_other_edition([plain, scored("us", 88.5, code="barcode", tracks_ok=False)])
        self.assertTrue(plain["conflict"])

    def test_the_scans_then_name_no_other_pressing(self):
        best = scored("3535374", 95.0, toc=mc.TOC_CLUE, source="discogs")
        best["notes"] = [mc.SCANS_OTHER_EDITION]
        final = {"best": best, "scored": [best]}
        self.assertIsNone(mc.scans_name_another(final, {"state": "differs", "found": []}))


if __name__ == "__main__":
    unittest.main()
