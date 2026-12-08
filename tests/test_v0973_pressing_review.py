"""The independent review of DGL-1 and SET-2's disc-ID proof (2026-12-07), each finding a regression:

- DGL-1 on the paths that build the pick without decide.decide (Engine._forced: a release you chose,
  IDX-1 / SET-1 / SET-2 index picks, a version split): MusicBrainz linking several Discogs releases
  writes none unless your copy's own code proves exactly one; a guessed index pick writes none.
- DGL-1 (b): a Discogs repress of another year keeping the barcode is not the pressing; every Discogs
  entry carrying your code counts against uniqueness, whatever its tracks.
- One rule for the linked twin's format clues in both layers (match_core.discogs_beside and
  Engine._discogs_twin): a clue against the MusicBrainz pick too says nothing against its twin.
- SET-2 / REL-2: the only release carrying your disc IDs is proven only when no other holder (but a
  Pseudo-Release) lists no disc ID on its mapped media (TOC-3: unknown, not another disc); a release
  your files name is never overridden by a guess.
- TAG-3: a proven index pick over the release your files name writes its release ID
  (release_proven_over), never the old one beside the new release's tags."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import match_core as mc  # noqa: E402
from test_v0972_dgl1 import BARCODE, cand, mb_by_barcode, res, run, written  # noqa: E402


class DGL1_RepressOfAnotherYear(unittest.TestCase):
    def test_DGL1_b_a_discogs_repress_of_another_year_keeping_the_barcode_is_not_written(self):
        # (MusicBrainz: the 2005 CD your barcode proves, linking nothing; Discogs: only its 2014 repress
        # carries your barcode, same number, label and country - the 2005 entry not among the results)
        mb = mb_by_barcode(year=2005)
        rep = cand("2014", source="discogs", code="barcode", barcodes=[BARCODE], year=2014)
        mbr = res(mb)
        out = run(mbr, mbr, res(rep, status="review", source="discogs"))
        self.assertEqual((out["status"], out["proof"]), ("auto", 2), out["why"])
        self.assertEqual(written(out), ("", []))

    def test_DGL1_b_a_year_apart_with_number_and_barcode_agreeing_is_one_pressing(self):
        # (VIN-11's "near": a December release or a date typed off by one)
        mb = mb_by_barcode(year=2005)
        dg = cand("2006", source="discogs", code="barcode", barcodes=[BARCODE], year=2006)
        mbr = res(mb)
        self.assertEqual(written(run(mbr, mbr, res(dg, status="review", source="discogs"))), ("2006", ["2006"]))
        # (one of them undated: nothing says another year)
        dg = cand("2007", source="discogs", code="barcode", barcodes=[BARCODE], year=None)
        self.assertEqual(written(run(mbr, mbr, res(dg, status="review", source="discogs"))), ("2007", ["2007"]))
        # (a year apart, the numbers differing: two pressings)
        dg = cand("2008", source="discogs", code="barcode", barcodes=[BARCODE], year=2006, catnos=["XYZ-9"])
        self.assertEqual(written(run(mbr, mbr, res(dg, status="review", source="discogs"))), ("", []))

    def test_DGL1_b_every_discogs_entry_carrying_the_code_counts_whatever_its_tracks(self):
        # (the 2005 original listed without its tracks - tracks_ok False - and the 2014 repress in
        # full: two Discogs entries carry your barcode; which is yours is not proven)
        mb = mb_by_barcode(year=2005)
        orig = cand("2005", source="discogs", code="barcode", barcodes=[BARCODE], year=2005, n=0)
        orig["tracks_ok"] = False
        same = cand("2005b", source="discogs", code="barcode", barcodes=[BARCODE], year=2005)
        mbr = res(mb)
        out = run(mbr, mbr, res(same, orig, status="review", source="discogs"))
        self.assertEqual(written(out), ("", []))
        # (alone, the full 2005 entry is written: the original rule stands)
        out = run(mbr, mbr, res(same, status="review", source="discogs"))
        self.assertEqual(written(out), ("2005b", ["2005b"]))

    def test_DGL1_b_pure_years_agree(self):
        a = {"year": 2005, "catnos": ["ABC-1"], "barcodes": [BARCODE], "label": "L"}
        self.assertTrue(mc.years_agree(a, dict(a)))
        self.assertTrue(mc.years_agree(a, dict(a, year=2006)))
        self.assertTrue(mc.years_agree(a, dict(a, year=None)))
        self.assertFalse(mc.years_agree(a, dict(a, year=2014)))
        self.assertFalse(mc.years_agree(a, dict(a, year=2006, catnos=["XYZ-9"])))
        self.assertFalse(mc.years_agree(a, dict(a, year=2006, barcodes=[], label="Other")))


if __name__ == "__main__":
    unittest.main()
