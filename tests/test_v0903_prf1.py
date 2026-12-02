"""PRF-1 (decided 2026-12-02 by the user, as the Picard plugin): a pressing's tags are written only
when your copy's own evidence proves that pressing - its disc ID, its barcode or catalogue number,
a download's shop tags. Confidence, a tie-break, a database's link or a format alone are no proof:
the album is tagged as an unproven one (ORG-1), with your copy's own barcode. Mocked providers."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest  # noqa: E402
from unittest import mock  # noqa: E402

import match_core as mc  # noqa: E402
import match_albums as ma  # noqa: E402
import mb_tags  # noqa: E402
from test_partial import MB_BEST  # noqa: E402
from test_v0902_org1 import _Fixture  # noqa: E402


def scored(i, source="mb", title="Album", n=3, code="", clues=None, conflict=False, tracks_ok=True,
           formats=("cd",), year=2020, label="L", country="US", **kw):
    return dict({"cand": {"source": source, "id": i, "title": title, "tracks": [{"title": f"T{k}"} for k in range(n)],
                          "formats": set(formats), "year": year, "label": label, "country": country},
                 "code": code, "clues": clues or {}, "conflict": conflict, "tracks_ok": tracks_ok,
                 "confidence": 100.0}, **kw)


class PRF1_CopyProves(unittest.TestCase):
    """match_core.copy_proves / pressing_proven: the 14 albums' shapes."""
    def test_PRF1_the_ranks(self):
        self.assertEqual(mc.copy_proves(scored("a", clues={"disc TOC": mc.EXACT_TOC_CLUE})), 3)  # Low Roar - 0
        self.assertEqual(mc.copy_proves(scored("a", code="barcode")), 2)                         # Vide Noir
        self.assertEqual(mc.copy_proves(scored("a", clues={"source link": "x"})), 2)             # a shop's page
        self.assertEqual(mc.copy_proves(scored("a", code="catalogue number (folder name)")), 1)  # Living Mirage
        # no proof: confidence alone (Hollow Coves, New Mythology), the format alone (First Mind 24-96:
        # "by digital release"), a fuzzy disc ID, another tagger's or a typed barcode
        for s in (scored("a"), scored("a", clues={"format": "digital release (hi-res audio)"}),
                  scored("a", clues={"disc TOC (fuzzy)": mc.FUZZY_TOC_CLUE}), scored("a", code=mc.TAGS_BARCODE),
                  scored("a", code=mc.NOTES_BARCODE), scored("a", code="barcode", conflict=True)):
            self.assertEqual(mc.copy_proves(s), 0, s)

    def test_PRF1_a_proof_several_pressings_share_proves_none(self):
        a, b = scored("a", code="barcode"), scored("b", code="barcode")
        self.assertEqual(mc.pressing_proven(a, [a, b]), 0)
        # (a weaker proof on the other does not stand against it; one with other tracks neither)
        b = scored("b", code="catalogue number")
        self.assertEqual(mc.pressing_proven(a, [a, b]), 2)
        b = scored("b", code="barcode", tracks_ok=False)
        self.assertEqual(mc.pressing_proven(a, [a, b]), 2)

    def test_PRF1_the_twin_on_the_other_database_proves_it(self):
        # (Discogs entry carrying your catalogue number, MusicBrainz's pick its twin)
        mb, dg = scored("m"), scored("d", source="discogs", code="catalogue number (folder name)")
        self.assertEqual(mc.pressing_proven(mb, [mb], (dg, [dg])), 1)
        self.assertEqual(mc.pressing_proven(mb, [mb], (None, [dg])), 0)

    def test_PRF1_unproven_tied_are_the_albums_pressings_of_your_kind(self):
        best = scored("a", formats=("digital",))
        rest = [scored("b", formats=("digital",), label="Other"), scored("c", formats=("vinyl",)),
                scored("d", title="Another Album"), scored("e", n=5)]
        ao = mc.unproven_album_only({"best": best}, [best] + rest, mc.DEFAULT_CFG, "digital")
        self.assertTrue(ao["unproven"])
        self.assertEqual([t["id"] for t in ao["tied"]], ["a", "b"])


class PRF1_CopyBarcode(unittest.TestCase):
    def test_PRF1_your_copys_own_barcode(self):
        self.assertEqual(ma.copy_barcode({"ocr_barcodes": ["5013929020160"]}), "5013929020160")
        self.assertEqual(ma.copy_barcode({"folder_barcodes": ["614223116013"]}), "614223116013")     # BAR-14
        self.assertEqual(ma.copy_barcode({"tag_barcodes": {"067003150354"}}), "067003150354")      # a shop's UPC
        # never another tagger's, nor a sticker read on no release, nor two different ones
        self.assertEqual(ma.copy_barcode({"tag_barcodes": {"067003150354"}, "tags_by_tagger": True}), "")
        self.assertEqual(ma.copy_barcode({"ocr_barcodes": ["7482525489318"],
                                          "unlisted_barcodes": ["7482525489318"]}), "")
        self.assertEqual(ma.copy_barcode({"ocr_barcodes": ["5013929020160", "614223116013"]}), "")


class PRF2_NoCatalogueNumber(unittest.TestCase):
    def test_PRF2_musicbrainz_none_is_no_catalogue_number(self):
        rel = {"id": "r", "title": "Long Lost", "label-info": [{"label": {"name": "Republic"}, "catalog-number": "[none]"}],
               "media": [{"position": 1, "format": "Digital Media", "track-count": 1,
                          "tracks": [{"id": "t", "position": 1, "number": "1", "title": "T", "length": 1000,
                                      "recording": {"id": "rec", "title": "T", "length": 1000}}]}],
               "artist-credit": [{"name": "Lord Huron", "joinphrase": "", "artist": {"id": "a", "name": "Lord Huron",
                                                                                   "sort-name": "Lord Huron"}}],
               "release-group": {"id": "rg", "primary-type": "Album", "title": "Long Lost"}}
        t = mb_tags.release_tags(rel)[0]
        self.assertNotIn("catalognumber", t)
        self.assertEqual(t["label"], ["Republic"])


class PRF1_Engine(_Fixture):
    """The engine: a pick nothing proves is tagged as album only, with your copy's barcode."""
    def unproven_out(self, best, copy_barcode=""):
        out = self.out(best)
        out["status"] = "auto"
        out["why"] = []
        out["album_only"] = dict(out["album_only"], unproven=True, copy_barcode=copy_barcode)
        out["copy_barcode"] = copy_barcode
        return out

    def test_PRF1_an_unproven_pick_writes_no_pressing_tag_but_your_barcode(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        out = self.unproven_out(best, copy_barcode="067003150354")
        # (the tied pressings agree on label and country: still not yours - nothing proves one)
        for t in out["album_only"]["tied"]:
            t.update(label="Label DG", country="Germany", formats=["cd"], year=2005)
        p, plan = self.identify(self.setup_http(), out)
        self.assertEqual(p.tier, "album_only")
        changes = plan["albums"][0]["files"][0]["changes"]
        for where in (p.targets[0], changes):
            for k in ("label", "releasecountry", "media", "catalognumber", "discogs_release_id"):
                self.assertNotIn(k, where)
            self.assertEqual(where.get("barcode"), ["067003150354"])          # (D: your copy's own)
        self.assertEqual(changes.get("tagmender"), ["Partial"])
        self.assertEqual(changes.get("discogs_pressing"), ["unproven"])      # (both tools' marks)
        # (the album's first release - DAT-6: its full date, the pooled original CD's, not the master's year)
        self.assertEqual(p.targets[0].get("date"), ["1999-06-01"])
        self.assertEqual(p.targets[0].get("performer:bass"), ["Jon Bass"])   # (ORG-1's pooled tags)
        self.assertTrue(any("PRF-1" in w for w in p.why), p.why)

    def test_PRF4_a_code_tie_writes_what_its_pressings_share(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        out = self.unproven_out(best)
        out["album_only"]["code_tie"] = True
        for t in out["album_only"]["tied"]:
            t.update(label="Label DG", country="Germany", formats=["cd"], year=2005)
        p, plan = self.identify(self.setup_http(), out)
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertEqual(p.tier, "album_only")
        self.assertEqual(changes.get("label"), ["Label DG"])                 # (PRF-4: shared, so yours)
        self.assertEqual(changes.get("discogs_pressing"), ["unproven"])
        self.assertNotIn("discogs_release_id", changes)

    def test_PRF1_a_download_release_never_gives_its_media_to_your_flac(self):
        # E: a "File, MP3" pick on FLAC files, unproven: no media of it written
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        http = self.setup_http()
        http.dg[900]["formats"] = [{"name": "File", "descriptions": ["MP3", "Album"], "qty": "3"}]
        out = self.unproven_out(best)
        for t in out["album_only"]["tied"]:
            t.update(formats=["digital"], label="Label DG", country="Germany")
        p, plan = self.identify(http, out)
        for where in (p.targets[0], plan["albums"][0]["files"][0]["changes"]):
            self.assertNotIn("media", where)

    def test_TIE1_a_guessed_pressing_is_suggested_only(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P",
                "tie_guess": {"by": "the earliest Discogs entry of these pressings (900)",
                              "pick": {"source": "discogs", "id": "900"},
                              "others": [{"source": "discogs", "id": "902"}]}}
        p, _plan = self.identify(self.setup_http(), self.unproven_out(best))
        self.assertEqual(p.tier, "album_only")
        self.assertNotIn("discogs_release_id", p.targets[0])
        self.assertTrue(getattr(p, "suggested", None))
        self.assertTrue(any("suggested" in w and "TIE-1" in w for w in p.why), p.why)

    def test_PRF1_a_musicbrainz_pick_with_no_discogs_link_gets_the_albums_discogs_tags(self):
        # C: MusicBrainz's release links no Discogs entry; the matcher's Discogs candidates of the
        # album fill the album's tags (pooled), never a Discogs pressing's
        best = dict(MB_BEST, confidence=100.0, discogs_id="")
        out = self.unproven_out(best)
        out["album_only"]["tied"] = [{"source": "mb", "id": "mb-a", "label": "Label MB", "country": "DE",
                                      "formats": ["cd"], "year": 2005, "layout": [3]}]
        http = self.setup_http(with_mb=True)
        for r in http.mb.values():
            r["relations"] = [x for x in r["relations"] if x.get("target-type") != "url"]
        p, plan = self.identify(http, out)
        self.assertEqual(p.tier, "album_only")
        t = p.targets[0]
        self.assertEqual(t.get("discogs_master_id"), ["500"])
        self.assertEqual(t.get("performer:bass"), ["Jon Bass"])
        for k in ("discogs_release_id", "catalognumber", "label", "barcode"):
            self.assertNotIn(k, t)

    def test_PRF1_a_proven_pick_stays_exact(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        out = {"status": "auto", "why": [], "best": best, "alts": [], "margin": 20.0, "proof": 2}
        p, _plan = self.identify(self.setup_http(), out)
        self.assertEqual((p.tier, str(p.release_id)), ("exact", "900"))


class PRF1_Matcher(unittest.TestCase):
    """match_albums.pressing_proof on a combined result: the pick's twin counts."""
    def test_PRF1_pressing_proof_of_a_combined_result(self):
        mb = scored("m", code="")
        dg = scored("d", source="discogs", code="barcode")
        final = {"best": mb, "dg_twin": "d"}
        rank, everyone = ma.pressing_proof(final, {"scored": [mb]}, {"scored": [dg]})
        self.assertEqual((rank, len(everyone)), (2, 2))
        rank, _ = ma.pressing_proof({"best": mb}, {"scored": [mb]}, {"scored": [dg]})
        self.assertEqual(rank, 0)



class PRF3_Elimination(unittest.TestCase):
    """PRF-3 (user, 2026-12-02): your copy's own evidence leaving one of the pressings carrying its
    code is proof - the plugin's only_unopposed, shared."""
    def test_PRF3_the_country_your_copy_names_leaves_one(self):
        a = scored("a", code="barcode", clues={"country": "made in the EU on your scans"})
        b = scored("b", code="barcode", clues_against=["scans say made in EU, this pressing is from Russia"])
        self.assertEqual(mc.pressing_proven(a, [a, b]), 2)
        # (nothing of your copy tells them apart: no proof)
        b = scored("b", code="barcode")
        self.assertEqual(mc.pressing_proven(a, [a, b]), 0)


class PRF4_CodeTie(unittest.TestCase):
    """PRF-4 (user, 2026-12-02): your code on several pressings - what they all share is yours."""
    def test_PRF4_the_tie_is_the_pressings_carrying_your_code(self):
        best = scored("a", code="catalogue number (folder name)", label="Vertigo", country="UK")
        best["cand"]["catnos"] = ["838 140-1"]
        twin = scored("b", code="catalogue number (folder name)", label="Vertigo", country="UK")
        twin["cand"]["catnos"] = ["838140-1"]
        other = scored("c", label="Megaforce", country="US")               # (no code of yours)
        ao = mc.unproven_album_only({"best": best}, [best, twin, other], mc.DEFAULT_CFG, "")
        self.assertTrue(ao["code_tie"])
        self.assertEqual([t["id"] for t in ao["tied"]], ["a", "b"])
        tags = {"label": ["Vertigo"], "releasecountry": ["GB"], "catalognumber": ["838 140-1"], "media": ["12\" Vinyl"],
                "barcode": ["042283814019"], "album": ["Ride The Lightning"]}
        out = mc.album_only_tags(tags, ao["tied"], code_tie=True)
        self.assertEqual(out["catalognumber"], ["838 140-1"])
        self.assertEqual(out["label"], ["Vertigo"])
        self.assertNotIn("barcode", out)                                    # (your own barcode: PRF-1 D)
        # (without your code on them: no catalogue number)
        self.assertNotIn("catalognumber", mc.album_only_tags(tags, ao["tied"]))

if __name__ == "__main__":
    unittest.main()
