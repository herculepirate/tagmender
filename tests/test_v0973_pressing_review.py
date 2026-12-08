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

from unittest import mock  # noqa: E402

import match_core as mc  # noqa: E402
from test_partial import MB_BEST, FakeHttp, dg_master, dg_release, ma, mb_release  # noqa: E402
from test_v0907_proven_mb import _Proven  # noqa: E402
from test_v0972_dgl1 import BARCODE, cand, mb_by_barcode, res, run, written  # noqa: E402

# (Mr. Big - Bump Ahead, 2009 remaster: your lossless files are not whole CD sectors - said of every CD)
NOT_THIS_CD = "lossless tracks are not whole CD sectors, so not ripped from this CD"


def not_cd_read(real):
    def read(*a, **k):
        alb = real(*a, **k)
        alb["audio"] = dict(alb.get("audio") or {}, not_cd=True, lossless=True)
        alb["media_hint"] = ""
        return alb
    return read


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


class DGL1_PRF6_BothLayersAgree(_Proven):
    """A clue against the MusicBrainz pick too says nothing against its linked twin - in decide
    (match_core.discogs_beside) and in Engine._discogs_twin (PRF-6) alike."""
    def twin(self, http, album):
        eng = self.engine(http)
        against = []
        got = eng._discogs_twin({"source": "mb", "id": "mb-a", "discogs_ids": ["900"]}, http.mb["mb-a"], "900",
                                album, against)
        return got, against

    def test_DGL1_PRF6_a_clue_against_the_pick_too_keeps_the_twin_in_both_layers(self):
        mb = mb_by_barcode(links=["900"])
        mb["clues_against"] = [NOT_THIS_CD]
        dg = cand("900", source="discogs", code="barcode", barcodes=[BARCODE])
        dg["clues_against"] = [NOT_THIS_CD]
        self.assertEqual(mc.discogs_beside(mb, [dg], 2), "900")
        http = FakeHttp(mb=[mb_release("mb-a", discogs=900)], dg=[dg_release(900)], masters=[dg_master(500)])
        album = {"audio": {"not_cd": True, "lossless": True}, "tracks": [{}, {}, {}]}
        self.assertTrue(mc.format_against_copy(album, ma.mb_candidate(http.mb["mb-a"])))   # (the pick's too)
        self.assertEqual(self.twin(http, album), ("900", []))

    def test_DGL1_PRF6_mr_big_through_identify_writes_the_linked_twin(self):
        best = dict(MB_BEST, confidence=100.0, discogs_id="900", discogs_ids=["900"])    # (decide: DGL-1 gave 900)
        with mock.patch.object(ma, "read_album", side_effect=not_cd_read(ma.read_album)):
            p, _plan = self.identify(self.setup_http(with_mb=True), self.proven_out(best))
        self.assertEqual(p.tier, "exact")
        self.assertEqual(p.targets[0].get("discogs_release_id"), ["900"])
        self.assertFalse([w for w in p.why if "PRF-6" in w], p.why)

    def test_PRF6_a_clue_against_the_twin_alone_still_refuses_it(self):
        # (the MusicBrainz pick a CD, its Discogs twin an MP3 download, your files lossless: PRF-6 as ever)
        http = FakeHttp(mb=[mb_release("mb-a", discogs=900)], dg=[dg_release(900)], masters=[dg_master(500)])
        http.dg[900]["formats"] = [{"name": "File", "qty": "1", "descriptions": ["MP3", "Album"]}]
        album = {"audio": {"lossless": True}, "tracks": [{}, {}, {}]}
        got, against = self.twin(http, album)
        self.assertEqual(got, "")
        self.assertEqual([x for x, _bad in against], ["900"])


if __name__ == "__main__":
    unittest.main()
