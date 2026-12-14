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
import match_core as mc  # noqa: E402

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



class WEB7_ShopCreditNamingAnArtistTwice(unittest.TestCase):
    """WEB-7: a shop's album credit naming one artist twice ("Miles Davis & Miles Davis & The Modern
    Jazz Giants", iTunes 1442950504) is written with each name once."""

    def test_WEB7_the_repeat_dropped(self):
        import web_tag
        self.assertEqual(web_tag.credit_once("Miles Davis & Miles Davis & The Modern Jazz Giants"),
                         "Miles Davis & The Modern Jazz Giants")
        self.assertEqual(web_tag.credit_once("A, B & a"), "A, B")

    def test_WEB7_a_credit_without_repeats_unchanged(self):
        import web_tag
        for c in ("Emerson, Lake & Palmer", "Simon & Garfunkel", "Miles Davis", "", "Earth, Wind & Fire"):
            self.assertEqual(web_tag.credit_once(c), c)

    def test_WEB7_album_tags_use_it(self):
        import web_tag
        cand = {"artist": "Miles Davis & Miles Davis & The Modern Jazz Giants", "title": "Giants",
                "tracks": [{"title": "T0", "artist": "Miles Davis & The Modern Jazz Giants"}]}
        a = album(tracks=[{"disc": 1, "num": 1, "title": "T0", "secs": 200.0}])
        with mock.patch.object(web_tag, "artist_ids", return_value=("", "")), \
                mock.patch.object(web_tag, "mb_artist_id", return_value=""):
            got = web_tag.album_tags_for(a, cand, [(0, 0)], None, {})
        self.assertEqual(got[0]["albumartist"], "Miles Davis & The Modern Jazz Giants")



def box(disc7_secs=(476.0, 643.0, 321.0, 570.0, 508.0)):
    """A 14-disc box (as Discogs 2259979, All Miles - The Prestige Albums, barcode 600753217566):
    disc 7 titled as its own album, every length listed off the sleeve (a few seconds short)."""
    tracks, titles = [], {}
    for d in range(1, 15):
        secs = disc7_secs if d == 7 else tuple(200.0 + 37 * d + 11 * i for i in range(5))
        titles[d] = "Modern Giants" if d == 7 else f"Album {d}"
        tracks += [{"disc": d, "title": f"T{d}{i}", "secs": s} for i, s in enumerate(secs)]
    return cand(source="discogs", id="2259979", title="All Miles", year=2009, disc_count=14, tracks=tracks,
                disc_titles=titles, barcodes={"600753217566"})


FILES = (476.9, 647.0, 324.3, 572.2, 511.2)


def files(secs=FILES, title="Modern Giants", **kw):
    return album(title=title, year=1989, tracks=[{"disc": 1, "num": i + 1, "title": f"T7{i}", "secs": s}
                                                  for i, s in enumerate(secs)], **kw)


class BOX6_BoxDiscListedOffTheSleeve(unittest.TestCase):
    """BOX-6: one disc of a box in a folder of its own, the box listing every length of that disc
    a few seconds short of your files (LEN-1, times off the sleeve: 0.9 to 4.0 s): that disc."""

    def test_BOX6_sleeve_times_find_the_disc(self):
        got = mc._box_disc(files(), box())
        self.assertEqual(got["box_disc"], 7)
        self.assertEqual([t["secs"] for t in got["tracks"]], [476.0, 643.0, 321.0, 570.0, 508.0])

    def test_BOX6_within_3_s_unchanged(self):
        self.assertEqual(mc._box_disc(files((477.0, 644.0, 322.0, 571.0, 509.0)), box())["box_disc"], 7)

    def test_BOX6_another_edit_is_not_the_disc(self):
        self.assertIsNone(mc._box_disc(files((476.9, 658.0, 324.3, 572.2, 511.2)), box()))

    def test_BOX6_files_shorter_than_listed_are_not(self):
        self.assertIsNone(mc._box_disc(files((472.0, 639.0, 317.0, 566.0, 504.0)), box()))

    def test_BOX6_another_title_is_not(self):
        self.assertIsNone(mc._box_disc(files(title="Something Else"), box()))


class REL3_YourBarcodeLeadsWithinTheMargin(unittest.TestCase):
    """REL-3 (1b 4a: a barcode gives the exact pressing): of the pressings scoring within the
    margin, the one your copy's barcode is on leads, though another scores higher by the folder's
    year alone (Miles Davis And The Modern Jazz Giants [Remastered Prestige], folder "1989": the 1989
    OJC LP 100, the All Miles box carrying the files' barcode 96.2)."""
    LP_SECS = (477.0, 645.0, 323.0, 571.0, 510.0)

    def lp(self, **kw):
        return cand(source="discogs", id="382701", title="Modern Giants", year=1989,
                    tracks=[{"disc": 1, "title": f"T7{i}", "secs": s} for i, s in enumerate(self.LP_SECS)], **kw)

    def classify(self, a, cands):
        scored = [mc.score_candidate(a, c, CFG, "") for c in cands]
        return mc.classify(scored, CFG)

    def test_REL3_the_box_your_barcode_is_on_is_picked(self):
        a = files(barcodes={"600753217566"}, tag_barcodes={"600753217566"})
        r = self.classify(a, [self.lp(), box()])
        self.assertEqual(str(r["best"]["cand"]["id"]), "2259979")
        self.assertEqual(r["status"], "auto")
        self.assertEqual(r["best"]["cand"].get("box_disc"), 7)

    def test_REL3_a_replica_sleeves_country_and_the_audio_do_not_outweigh_the_barcode(self):
        a = files(barcodes={"600753217566"}, tag_barcodes={"600753217566"})
        scored = [mc.score_candidate(a, c, CFG, "") for c in (self.lp(), box())]
        for x in scored:
            x["clues_against"] = list(x.get("clues_against") or []) + ["scans say made in US, this pressing is from Italy"]
        scored[1]["clues_against"].append("lossless tracks are not whole CD sectors, so not ripped from this CD")
        r = mc.classify(scored, CFG)
        self.assertEqual(str(r["best"]["cand"]["id"]), "2259979")

    def test_REL3_without_your_barcode_the_lp_stays(self):
        r = self.classify(files(), [self.lp(), box()])
        self.assertEqual(str(r["best"]["cand"]["id"]), "382701")

    def test_REL3_two_pressings_with_your_barcode_lead_nothing(self):
        a = files(barcodes={"600753217566"}, tag_barcodes={"600753217566"})
        twin = dict(box(), id="36600268")
        r = self.classify(a, [self.lp(), box(), twin])
        self.assertNotEqual(r["status"], "auto")

    def test_REL3_another_taggers_barcode_is_no_proof(self):
        a = files(barcodes={"600753217566"}, tag_barcodes={"600753217566"}, tags_by_tagger=True)
        r = self.classify(a, [self.lp(), box()])
        self.assertNotEqual((str(r["best"]["cand"]["id"]), r["status"]), ("2259979", "auto"))



class TRK14_AReleaseTooShortForYourFilesTiesNothing(unittest.TestCase):
    """TRK-14: a release of fewer tracks than your files (the 13-track 2CD "Friday Night ...
    Complete (Volume I)", C2K 87097) is no pressing tied with one holding every file (the 4CD
    "Friday And Saturday Nights ... Complete", C4K 87106, 29 tracks): your scans' barcode and the
    Friday volume's catalogue number on both, the 2CD never holds the box back nor wins the tie."""

    SCANS = "COLUMBIA LEGACY C2K 87097 Miles Davis Complete"    # (the Friday volume's number printed)

    def cands(self):
        n = 29
        secs = [200.0 + 13 * i for i in range(n)]
        whole = cand(source="discogs", id="24753143", title="Complete", year=2003, disc_count=4,
                     barcodes={"696998710627", "696998709720"},
                     tracks=[{"disc": 1 + i // 8, "title": f"T{i}", "secs": s} for i, s in enumerate(secs)])
        friday = cand(source="discogs", id="2619733", title="Complete", year=2003, disc_count=2,
                      barcodes={"696998709720"}, catnos={"C2K 87097"}, label="Columbia",
                      tracks=[{"disc": 1 + i // 7, "title": f"T{i}", "secs": s} for i, s in enumerate(secs[:13])])
        a = album(title="Complete", year=2003, discs=2, barcodes={"696998709720"}, tag_barcodes={"696998709720"},
                  tracks=[{"disc": 1 + (i >= 13), "num": i + 1 - 13 * (i >= 13), "title": f"T{i}",
                           "secs": s + (25.0 if i % 3 == 2 else 1.0)}     # (a third 25 s long: 66% agree)
                          for i, s in enumerate(secs)])
        return a, whole, friday

    def test_TRK14_the_release_holding_every_file_is_picked(self):
        a, whole, friday = self.cands()
        scored = [mc.score_candidate(a, c, CFG, self.SCANS) for c in (whole, friday)]
        r = mc.classify(scored, CFG)
        self.assertEqual(str(r["best"]["cand"]["id"]), "24753143")
        self.assertFalse(any("2619733" in w for w in r["why"]), r["why"])

    def test_TRK14_a_shorter_release_your_barcode_alone_proves_stays(self):
        # (review: the 13-track CD your scans' barcode is on, two bonus files beside it; a 15-track
        # deluxe carrying no barcode of yours never wins on its track count)
        secs = [200.0 + 13 * i for i in range(15)]
        cd = cand(source="discogs", id="cd13", title="Alpha", barcodes={"0123456789012"},
                  tracks=[{"disc": 1, "title": f"T{i}", "secs": x} for i, x in enumerate(secs[:13])])
        deluxe = cand(source="discogs", id="dx15", title="Alpha", year=2019,
                      tracks=[{"disc": 1, "title": f"T{i}", "secs": x} for i, x in enumerate(secs)])
        a = album(title="Alpha", barcodes={"0123456789012"}, ocr_barcodes=["0123456789012"],
                  tracks=[{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": x} for i, x in enumerate(secs)])
        r = mc.classify([mc.score_candidate(a, c, CFG, "") for c in (deluxe, cd)], CFG)
        self.assertFalse(str(r["best"]["cand"]["id"]) == "dx15" and r["status"] == "auto", (r["status"], r["why"]))

    def test_TRK14_alone_the_short_release_is_still_compared_as_before(self):
        a, _whole, friday = self.cands()
        r = mc.classify([mc.score_candidate(a, friday, CFG, self.SCANS)], CFG)
        self.assertNotEqual(r["status"], "auto")



# The box's per-disc codes, as Discogs 2259979 lists them ("Other", "Disc N"): valid EAN-13s
DISC_CODES = {2: "0600753217610", 3: "0600753217627", 7: "0600753217696", 10: "0600753217597"}


def coded_box(**kw):
    return dict(box(), disc_codes=sorted(DISC_CODES.values()), **kw)


class BAR20_TheBoxsDiscCodesOnYourScans(unittest.TestCase):
    """BAR-20: two or more of a box's own per-disc codes on your copy (its scans print the whole
    box's art: each disc's code) are that box's codes - your copy shows that product."""

    def score(self, a, c=None):
        return mc.score_candidate(a, c or coded_box(), CFG, "")

    def test_BAR20_two_disc_codes_prove_the_box(self):
        a = files(barcodes={DISC_CODES[10], DISC_CODES[2]}, ocr_barcodes=[DISC_CODES[10], DISC_CODES[2]])
        s = self.score(a)
        self.assertEqual(s["code"], "barcode")
        self.assertEqual(mc.copy_proves(s), 2)
        self.assertFalse(s["conflict"])

    def test_BAR20_one_disc_code_alone_is_not(self):
        # (a single CD of the album may carry that code as its own barcode: no proof of the box)
        a = files(barcodes={DISC_CODES[10]}, ocr_barcodes=[DISC_CODES[10]])
        self.assertNotEqual(self.score(a)["code"], "barcode")

    def test_BAR20_disc_codes_only_in_your_tags_are_not_the_boxs_art(self):
        a = files(barcodes={DISC_CODES[10], DISC_CODES[2]}, tag_barcodes={DISC_CODES[10], DISC_CODES[2]})
        self.assertNotEqual(self.score(a)["code"], "barcode")

    def test_BAR20_without_disc_codes_listed_nothing_changes(self):
        a = files(barcodes={DISC_CODES[10], DISC_CODES[2]}, ocr_barcodes=[DISC_CODES[10], DISC_CODES[2]])
        self.assertNotEqual(self.score(a, box())["code"], "barcode")

    def test_BAR20_your_tags_barcode_stays_proof_beside_the_scans_disc_codes(self):
        a = files(barcodes={"600753217566"}, tag_barcodes={"600753217566"},
                  ocr_barcodes=[DISC_CODES[10], DISC_CODES[2]])
        s = self.score(a)
        self.assertEqual(s["code"], "barcode")
        self.assertEqual(mc.copy_proves(s), 2)

    def test_BAR20_discogs_candidate_reads_the_disc_codes(self):
        rel = {"id": 1, "title": "Box", "artists": [{"name": "A"}], "tracklist": [],
               "identifiers": [{"type": "Barcode", "value": "6 00753 21756 6"},
                               {"type": "Other", "value": "0600753217580", "description": "Disc 1"},
                               {"type": "Other", "value": "0600753217610", "description": "Disc 2"},
                               {"type": "Other", "value": "12345", "description": "Disc 3"},
                               {"type": "Matrix / Runout", "value": "06007 532 175-8 01", "description": "Disc 1"}]}
        got = ma.disc_codes_of(rel)
        self.assertEqual(got, ["0600753217580", "0600753217610"])


class BOX7_YourBarcodeAndTitlesWhereTheListingIsOff(unittest.TestCase):
    """BOX-7: your own barcode on the box, and exactly one disc of it with your track count and
    every one of your titles in order: that disc, though its listing swaps or mistypes a few
    lengths (Miles Davis And Horns: Discogs lists "Blue Room" 3:00 and its alternate take 2:47, the
    CD the other way round)."""
    TITLES = ("Tasty Pudding", "Floppy", "Willie The Wailer", "For Adults Only", "Morpheus", "Down",
              "Blue Room", "Blue Room (Alternate Take)", "Whispering")
    LISTED = (200.0, 358.0, 266.0, 333.0, 141.0, 171.0, 180.0, 167.0, 183.0)
    MINE = (200.4, 361.0, 267.8, 336.1, 142.8, 172.7, 170.3, 182.8, 185.0)

    def horns_box(self, titles=TITLES):
        tracks = [{"disc": 1, "title": f"D1-{i}", "secs": 300.0 + i} for i in range(7)]
        tracks += [{"disc": 2, "title": t, "secs": x} for t, x in zip(titles, self.LISTED)]
        tracks += [{"disc": 3, "title": f"D3-{i}", "secs": 250.0 + i} for i in range(7)]
        return cand(source="discogs", id="2259979", title="All Miles", disc_count=3, tracks=tracks,
                    disc_titles={1: "Dig", 2: "Miles Davis And Horns", 3: "Collectors' Items"},
                    barcodes={"600753217566"})

    def mine(self, **kw):
        a = dict(barcodes={"600753217566"}, tag_barcodes={"600753217566"})
        a.update(kw)
        return album(title="Miles Davis And Horns", tracks=[
            {"disc": 1, "num": i + 1, "title": t, "secs": x} for i, (t, x) in enumerate(zip(self.TITLES, self.MINE))], **a)

    def test_BOX7_the_disc_by_barcode_and_titles(self):
        got = mc._box_disc(self.mine(), self.horns_box())
        self.assertEqual(got["box_disc"], 2)
        self.assertIn("titles", got["box_proof"])

    def test_BOX7_scans_showing_the_boxs_disc_codes_do_not_contradict(self):
        c = dict(self.horns_box(), disc_codes=sorted(DISC_CODES.values()))
        got = mc._box_disc(self.mine(ocr_barcodes=[DISC_CODES[10], DISC_CODES[3]]), c)
        self.assertEqual(got["box_disc"], 2)

    def test_BOX7_without_your_barcode_none(self):
        self.assertIsNone(mc._box_disc(self.mine(barcodes=set(), tag_barcodes=set()), self.horns_box()))

    def test_BOX7_another_taggers_barcode_none(self):
        self.assertIsNone(mc._box_disc(self.mine(tags_by_tagger=True), self.horns_box()))

    def test_BOX7_titles_not_in_order_none(self):
        t = list(self.TITLES)
        t[0], t[1] = t[1], t[0]
        self.assertIsNone(mc._box_disc(self.mine(), self.horns_box(titles=tuple(t))))

    def test_BOX7_most_lengths_off_none(self):
        b = self.horns_box()
        for t in b["tracks"]:
            if t["disc"] == 2:
                t["secs"] += 40.0
        self.assertIsNone(mc._box_disc(self.mine(), b))



class BAR20_DSC12a_TheBoxYourCopyProvesStays(unittest.TestCase):
    """BAR-20 / DSC-12a: the barcodes DSC-12a reads as "the files say the box" include the pick's
    own when your copy's barcode proves it (its scans' disc codes too) - never only the folder's."""

    def test_BAR20_the_proven_picks_barcode_is_your_own(self):
        import decide
        a = files(barcodes={DISC_CODES[10], DISC_CODES[2]}, ocr_barcodes=[DISC_CODES[10], DISC_CODES[2]])
        best = mc.score_candidate(a, coded_box(), CFG, "")
        got = decide.own_barcodes_of(dict(a, folder_barcodes=[]), {"best": best})
        self.assertIn("600753217566", {mc.barcode_key(b) for b in got})

    def test_BAR20_an_unproven_pick_adds_nothing(self):
        import decide
        best = mc.score_candidate(files(), coded_box(), CFG, "")
        self.assertEqual(decide.own_barcodes_of(dict(files(), folder_barcodes=["0123"]), {"best": best}), {"0123"})


if __name__ == "__main__":
    unittest.main()
