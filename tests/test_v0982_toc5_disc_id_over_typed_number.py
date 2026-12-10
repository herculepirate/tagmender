"""TOC-5 (mine, 2026-12-09, open to the owner): your copy's exact disc ID outranks a catalogue
number typed into the folder name or the rip log's paths. Found on the owner's real test: Blank &
Jones - So80s (So Eighties) Vol. 3 [3CD], three EAC logs with full TOCs whose disc IDs are all on
MusicBrainz e5d3936d (Soulfood SCD 0317), while the logs' output path says "(SC 0317)" - the
number MusicBrainz lists on b2ef9865, a later entry sharing the barcode and the lengths that lists
no disc ID. The typed number left the release carrying your disc IDs out ("folder catalogue number
is not on it") and the album was tagged album only. Synthetic candidates only."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import match_core as mc  # noqa: E402

UPC = "814281010050"
TITLES = ["Need You Tonight", "Fade To Grey", "I Don't Want Your Love", "Big Love", "Lost Again", "Major Tom"]
SECS = (261.0, 359.0, 231.4, 213.0, 352.8, 281.3)
TYPED = mc.norm_code("SC 0317")
LEFT_OUT = "folder catalogue number is not on it"
MIXED_PROOF = ("review", "mb-scd", "mb-none")   # (two pressings your disc IDs prove: a tie, held)


def _cand(id_, catno, **kw):
    c = {"source": "mb", "id": id_, "url": "", "artist": "Blank & Jones", "title": "So80s (So Eighties) 3",
         "year": 2010, "date": "2010-09-03", "country": "DE", "label": "Soulfood",
         "catnos": {mc.norm_code(catno)}, "barcodes": {UPC}, "disc_count": 1, "formats": {"cd"},
         "release_group": "rg", "tracks": [{"disc": 1, "title": t, "secs": s} for t, s in zip(TITLES, SECS)]}
    c.update(kw)
    return c


def _album(proven=("mb-scd",), **kw):
    # the number is the log's (CAT-13: its output folder, read as the folder name's - R3), no barcode
    a = {"artist": "Blank & Jones", "title": "So80s (So Eighties) Vol. 3", "year": 2010, "discs": 1,
         "folder": "2010 - Blank & Jones pres. So80s (So Eighties) Vol. 3 [3CD]",
         "tracks": [{"disc": 1, "num": i + 1, "title": t, "secs": s} for i, (t, s) in enumerate(zip(TITLES, SECS))],
         "barcodes": set(), "ocr_barcodes": [], "catnos": {TYPED}, "catnos_from_folder": {TYPED},
         "catnos_typed": {TYPED}, "catnos_from_logs": [TYPED], "rip_log_toc": True,
         "toc_releases": set(proven), "exact_toc_releases": set(proven)}
    a.update(kw)
    return a


CFG = dict(mc.DEFAULT_CFG, preferred_countries=["DE"])
# your scans as the live run read them (barcode, "SC 0317", label, "Made in the EU")
SCANS = "Soundcolours SC 0317 LC 15651 814281010050 Made in the EU www.soundcolours.com"


def _res(album, *cands):
    scored = [mc.score_candidate(album, c, CFG) for c in cands]
    return dict(mc.classify(scored, CFG), scored=scored)


def _left_out(res):
    """How many releases classify's note on its pick says the typed number left out (0: none)."""
    for n in res["best"]["notes"]:
        if n.endswith(f"release(s) left out: {LEFT_OUT}"):
            return int(n.split()[0])
    return 0


class TOC5DiscIdOverTypedNumber(unittest.TestCase):
    def cands(self):
        # e5d3936d (SCD 0317, your disc IDs), b2ef9865 (SC 0317, the typed number, no disc ID), and a
        # rival pressing of the same album with the same lengths, another barcode and other disc IDs
        return (_cand("mb-sc", "SC 0317", year=2010, date="2010"),
                _cand("mb-scd", "SCD 0317"),
                _cand("mb-rival", "EDEL 0042", barcodes={"4029759000001"}, country="AT"))

    def test_TOC5_your_disc_id_is_not_left_out_for_a_typed_number(self):
        # conflicting clues and nothing else: your disc IDs on one, the number typed on the other.
        # The release carrying your disc IDs stays a candidate (nothing left out); the matcher's
        # weights (EVI-1) still rank the number's release first, and PRF-1 proves neither - the
        # album only, the conflict never settled silently
        # (the rival, with neither your disc IDs nor the number, is left out as before)
        res = _res(_album(), *self.cands())
        self.assertEqual(_left_out(res), 1, res["best"]["notes"])
        self.assertEqual((res["best"]["cand"]["id"], res["runner_up"]["cand"]["id"]), ("mb-sc", "mb-scd"), res["why"])
        self.assertEqual(mc.pressing_proven(res["best"], res["scored"]), 0)

    def test_TOC5_the_typed_numbers_release_is_no_proof_over_your_disc_id(self):
        res = _res(_album(), *self.cands())
        sc, scd = (next(s for s in res["scored"] if s["cand"]["id"] == i) for i in ("mb-sc", "mb-scd"))
        self.assertEqual((mc.copy_proves(sc), mc.copy_proves(scd)), (1, 3))
        self.assertEqual(mc.pressing_proven(scd, res["scored"]), 3)

    def test_TOC5_with_the_rip_logs_date_the_later_entry_goes(self):
        # (the real case: b2ef9865 dated 2015, the logs 2011 - DAT-3 leaves it out now that the
        # release carrying your disc IDs is there to take its place)
        res = _res(_album(rip_log_year=2011), _cand("mb-sc", "SC 0317", year=2015, date="2015"),
                   _cand("mb-scd", "SCD 0317"), _cand("mb-rival", "EDEL 0042", barcodes={"4029759000001"}))
        self.assertEqual((res["status"], res["best"]["cand"]["id"]), ("auto", "mb-scd"), res["why"])
        self.assertEqual(mc.pressing_proven(res["best"], res["scored"]), 3)

    def later(self):
        return (_cand("mb-sc", "SC 0317", year=2015, date="2015"), _cand("mb-scd", "SCD 0317"),
                _cand("mb-rival", "EDEL 0042", barcodes={"4029759000001"}))

    def test_TOC5_tags_naming_the_release_your_disc_id_proves_hold_nothing(self):
        # (review of 1020ca6: Picard wrote e5d3936d on this EAC rip - the tags agree with the pick
        # your disc IDs prove, which the typed number did not leave out: no TAG-3 hold, as untagged)
        a = _album(rip_log_year=2011, tags_by_tagger=True, tag_release_mb={"mb-scd"})
        res = _res(a, *self.later())
        self.assertTrue(next(s for s in res["scored"] if s["cand"]["id"] == "mb-scd")["tagger_tagged"])
        self.assertEqual((res["status"], res["best"]["cand"]["id"]), ("auto", "mb-scd"), res["why"])
        self.assertFalse(any("written by another tagger" in w for w in res["why"]), res["why"])

    def test_TOC5_tags_naming_the_proven_release_the_number_outscored_keep_the_hold(self):
        # control: no log date, so the number's release is the pick; the tags name the release your
        # disc IDs prove - one of the two is wrong, a person decides (TAG-3, as before)
        a = _album(tags_by_tagger=True, tag_release_mb={"mb-scd"})
        res = _res(a, *self.cands())
        self.assertEqual((res["status"], res["best"]["cand"]["id"]), ("review", "mb-sc"), res["why"])
        held = [w for w in res["why"] if "written by another tagger" in w]
        self.assertEqual(len(held), 1, res["why"])
        # (the reason true: your disc IDs back the tags' release, the typed number the pick - never
        # "the folder name rules that out", which it did not: TOC-5 kept it)
        self.assertIn("mb-scd", held[0])
        self.assertIn("your disc ID", held[0])
        self.assertNotIn("rules that out", held[0])

    def test_TOC5_a_proven_release_listing_no_number_does_not_carry_it(self):
        # (recheck of f3404d7: your disc IDs also on a second entry listing no catalogue number - a
        # duplicate or regional entry. It carries no number, so it never lets the typed number
        # leave mb-scd out: nothing is left out by the number)
        res = _res(_album(rip_log_year=2011, proven=("mb-scd", "mb-none")), *self.later()[:2],
                   _cand("mb-none", "", catnos=set(), country="AT"))
        self.assertEqual(_left_out(res), 0, res["best"]["notes"])
        self.assertTrue(any("runner-up mb-none" in w for w in res["why"]), res["why"])
        self.assertEqual(MIXED_PROOF, (res["status"], res["best"]["cand"]["id"],
                                       (res["runner_up"] or {}).get("cand", {}).get("id")), res["why"])

    def test_TOC5_with_discogs_beside_it(self):
        # (Discogs lists SC 0317 on both its entries: 2499803 of 2010, which e5d3936d links - your
        # disc IDs through it - and the 2015 repress 8554591; combined, MusicBrainz's release
        # carrying your disc IDs and its Discogs twin, proven)
        a = _album(rip_log_year=2011, toc_discogs={"2499803"})
        mb = _res(a, _cand("mb-sc", "SC 0317", year=2015, date="2015", discogs_ids=["8554591"]),
                  _cand("mb-scd", "SCD 0317", discogs_ids=["2499803"]))
        dg = _res(a, _cand("8554591", "SC 0317", source="discogs", year=2015, date="2015-11"),
                  _cand("2499803", "SC 0317", source="discogs"))
        self.assertEqual((dg["status"], dg["best"]["cand"]["id"]), ("auto", "2499803"), dg["why"])
        self.assertEqual((mb["status"], mb["best"]["cand"]["id"]), ("auto", "mb-scd"), mb["why"])
        self.assertEqual(mc.pressing_proven(mb["best"], mb["scored"], twin=(dg["best"], dg["scored"])), 3)
        out = mc.combine(mb, dg, ["DE"])                # (the one pressing, from either database)
        self.assertIn(out["best"]["cand"]["id"], ("mb-scd", "2499803"), out["why"])

    def test_TOC5_conflict_your_disc_id_on_the_numbers_release_too(self):
        # conflicting clue: your disc IDs on both, the typed number on one: the number decides
        # between the proven ones, as before (the folder name picks among pressings your copy proves)
        res = _res(_album(proven=("mb-scd", "mb-sc")), *self.cands())
        self.assertEqual(res["best"]["cand"]["id"], "mb-sc", res["why"])
        self.assertEqual(_left_out(res), 2, res["best"]["notes"])
        self.assertEqual(mc.pressing_proven(res["best"], [res["best"]]), 3)

    def live(self, **kw):
        # (the live run of 2026-12-09, with your scans read: the barcode both MusicBrainz entries list
        # and "SC 0317" printed on them, MusicBrainz's b2ef9865 listing no disc ID - TOC-3's unknown)
        a = _album(rip_log_year=2011, barcodes={UPC}, ocr_barcodes=[UPC], discid_less={"mb-sc"}, **kw)
        cands = (_cand("mb-sc", "SC 0317", year=2015, date="2015", discogs_ids=["8554591"]),
                 _cand("mb-scd", "SCD 0317", discogs_ids=["2499803"]))
        scored = [mc.score_candidate(a, c, CFG, SCANS) for c in cands]
        return dict(mc.classify(scored, CFG), scored=scored)

    def test_TOC5_a_barcode_both_share_leaves_your_disc_id_to_decide(self):
        # the number's release is proven only by the barcode both carry; your disc IDs are on the
        # other alone - a stronger proof the number never overrules. Nothing is left out by the
        # number; DAT-3 then leaves the 2015 entry out, and the release your disc IDs prove is exact
        res = self.live()
        self.assertEqual(_left_out(res), 0, res["best"]["notes"])
        self.assertEqual((res["status"], res["best"]["cand"]["id"]), ("auto", "mb-scd"), res["why"])
        self.assertEqual(mc.pressing_proven(res["best"], res["scored"]), 3)
        self.assertTrue(mc.rip_dated_out(next(s for s in res["scored"] if s["cand"]["id"] == "mb-sc")))

    def test_TOC5_a_barcode_both_share_with_discogs_beside_it(self):
        # (Discogs: 2499803 - the one e5d3936d links, your disc IDs through it -, 13731457 alike but
        # found by CTDB's near match only, the 2015 repress 8554591; all list SC 0317 and the barcode)
        import decide
        kw = dict(toc_discogs={"2499803", "13731457", "8554591"}, toc_discogs_fuzzy={"13731457": 90, "8554591": 90})
        mb = dict(self.live(**kw), source="mb")
        # (your disc ring reads the 2010 entries' matrix, not the repress's; live, Discogs tied its two
        # 2010 entries and MusicBrainz's pick decided the album)
        a = _album(rip_log_year=2011, barcodes={UPC}, ocr_barcodes=[UPC], discid_less={"mb-sc"},
                   ring_text="www.soundcolours.com / CD1", **kw)
        ring = [("Matrix / Runout", "www.soundcolours.com / CD1")]
        dgc = (_cand("2499803", "SC 0317", source="discogs", matrix=ring),
               _cand("13731457", "SC 0317", source="discogs", matrix=ring),
               _cand("8554591", "SC 0317", source="discogs", year=2015, date="2015-11",
                     matrix=[("Matrix / Runout", "so80s Vol. 3 - CD1 - REMASTER - www.soundcolours.com")]))
        scored = [mc.score_candidate(a, c, CFG, SCANS) for c in dgc]
        dg = dict(mc.classify(scored, CFG), scored=scored, source="discogs")
        self.assertEqual(dg["best"]["cand"]["id"], "2499803", dg["why"])
        self.assertEqual((mb["status"], mb["best"]["cand"]["id"]), ("auto", "mb-scd"), mb["why"])
        out = mc.combine(mb, dg, ["DE"])
        self.assertIn(out["best"]["cand"]["id"], ("mb-scd", "2499803"), out["why"])
        self.assertEqual(decide.pressing_proof(out, mb, dg)[0], 3)

    def linked(self, fuzzy=False, **kw):
        # (review of 4d2049c: the Discogs entry MusicBrainz's disc-ID release links lists SCD 0317 as
        # MusicBrainz does; the 2015 repress lists SC 0317. Both carry the barcode on your scans)
        import decide
        dk = dict(toc_discogs={"d-scd"}, toc_discogs_fuzzy={"d-scd": 90} if fuzzy else {})
        a = _album(barcodes={UPC}, ocr_barcodes=[UPC], discid_less={"mb-sc"}, **dict(dk, **kw))
        mbc = (_cand("mb-sc", "SC 0317", year=2015, date="2015"), _cand("mb-scd", "SCD 0317", discogs_ids=["d-scd"]))
        dgc = (_cand("d-scd", "SCD 0317", source="discogs"),
               _cand("d-sc", "SC 0317", source="discogs", year=2015, date="2015-11"))
        res = []
        for cands in (mbc, dgc):
            scored = [mc.score_candidate(a, c, CFG, SCANS) for c in cands]
            res.append(dict(mc.classify(scored, CFG), scored=scored, source=cands[0]["source"]))
        mb, dg = res
        out = mc.combine(mb, dg, ["DE"])
        return mb, dg, out, decide.pressing_proof(out, mb, dg)[0]

    def test_TOC5_the_discogs_entry_your_disc_id_links_is_ranked_as_proof(self):
        # (with the logs' date: DAT-3 leaves both 2015 entries out; MusicBrainz's release and the
        # Discogs entry it links, both proven by your disc IDs, exact)
        mb, dg, out, proof = self.linked(rip_log_year=2011)
        self.assertEqual((dg["status"], dg["best"]["cand"]["id"]), ("auto", "d-scd"), dg["why"])
        self.assertEqual(mc.copy_proves(dg["best"]), 3)
        self.assertEqual(out["status"], "auto", out["why"])
        self.assertIn(out["best"]["cand"]["id"], ("mb-scd", "d-scd"))
        self.assertEqual(proof, 3)

    def test_TOC5_the_linked_discogs_entry_without_the_logs_date(self):
        # (no date: the typed number leaves out neither release your disc IDs prove - each is the
        # runner-up on its database. The matcher's weights (EVI-1) rank the number's release first,
        # and PRF-1 proves it not over your disc IDs: the conflict is left unsettled, album only)
        mb, dg, out, proof = self.linked()
        self.assertEqual((_left_out(mb), _left_out(dg)), (0, 0), (mb["best"]["notes"], dg["best"]["notes"]))
        self.assertEqual((mb["best"]["cand"]["id"], mb["runner_up"]["cand"]["id"]), ("mb-sc", "mb-scd"))
        self.assertEqual((dg["best"]["cand"]["id"], dg["runner_up"]["cand"]["id"]), ("d-sc", "d-scd"))
        self.assertEqual((out["best"]["cand"]["id"], proof), ("d-sc", 0), out["why"])

    def test_TOC5_a_fuzzy_discogs_link_is_no_proof(self):
        # (TOC-2: a link CTDB found by a near match only proves nothing: the number leaves that
        # Discogs entry out as before, and the repress carrying it is Discogs's pick)
        mb, dg, out, proof = self.linked(fuzzy=True, rip_log_year=2011)
        self.assertNotIn("disc TOC", dg["scored"][0]["clues"])
        self.assertEqual(_left_out(dg), 1, dg["best"]["notes"])
        self.assertEqual(dg["best"]["cand"]["id"], "d-sc", dg["why"])

    def two_codes(self, **kw):
        # (recheck of ab7da52: no disc ID; the typed SC 0317 and a matrix read off your copy on A, which
        # lists no barcode; your scanned barcode on B alone. Two codes of your copy name two releases)
        a = _album(proven=(), barcodes={UPC}, ocr_barcodes=[UPC], **kw.pop("album", {}))
        A = _cand("mb-sc", "SC 0317", barcodes=set(), matrix=[("Matrix / Runout", "DIDX-123456 1 A1")])
        B = _cand("mb-scd", "SCD 0317")
        scored = [mc.score_candidate(a, c, CFG, kw["scans"]) for c in (A, B)]
        return dict(mc.classify(scored, CFG), scored=scored)

    def test_TOC5_a_matrix_on_the_ring_and_your_barcode_elsewhere_are_a_conflict(self):
        # (the ring's matrix and the barcode are different codes naming different releases: the
        # number does not settle it - both stay, nothing left out; as before TOC-5 the barcode's
        # release leads, the other its runner-up, and PRF-1 proves neither: album only)
        res = self.two_codes(album={"ring_text": "DIDX-123456 1 A1"}, scans=f"Soundcolours {UPC}")
        self.assertEqual(_left_out(res), 0, res["best"]["notes"])
        self.assertEqual((res["best"]["cand"]["id"], (res["runner_up"] or {}).get("cand", {}).get("id")),
                         ("mb-scd", "mb-sc"), res["why"])
        self.assertEqual(mc.pressing_proven(res["best"], res["scored"]), 0)

    def test_TOC5_a_matrix_on_the_page_text_is_no_proof_against_the_number(self):
        # (a matrix read only in the scans' page text is a clue, never proof - matrix_clues: as
        # before TOC-5, your barcode's release B is not left out by the number; B stays the pick)
        res = self.two_codes(scans=f"Soundcolours SC 0317 {UPC} DIDX-123456 1 A1")
        self.assertEqual(_left_out(res), 0, res["best"]["notes"])
        self.assertEqual((res["best"]["cand"]["id"], (res["runner_up"] or {}).get("cand", {}).get("id")),
                         ("mb-scd", "mb-sc"), res["why"])

    def test_TOC5_your_disc_id_on_both_the_number_still_picks(self):
        # control: your disc IDs on both entries too - equally proven, the number picks between them
        res = self.live(toc_releases={"mb-scd", "mb-sc"}, exact_toc_releases={"mb-scd", "mb-sc"})
        self.assertEqual(res["best"]["cand"]["id"], "mb-sc", res["why"])
        self.assertEqual(_left_out(res), 1, res["best"]["notes"])

    def test_TOC5_no_disc_id_the_number_still_leaves_the_other_out(self):
        # without your disc IDs (a lossy rip, no log): the typed number is the copy's code, as before
        res = _res(_album(proven=()), *self.cands())
        self.assertEqual(res["best"]["cand"]["id"], "mb-sc", res["why"])
        self.assertEqual(_left_out(res), 2, res["best"]["notes"])


if __name__ == "__main__":
    unittest.main()
