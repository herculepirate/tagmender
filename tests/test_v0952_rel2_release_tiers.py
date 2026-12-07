"""REL-2 (owner, 2026-12-06, ARCHITECTURE_V2 1b item 4a): the release written is chosen by your
copy's barcode (or disc ID, matrix, shop tags), else its catalogue number, else the album's original
release stands in with a notes reason. PRS-1's inference from lengths, format and names is withdrawn:
nothing it would have picked is written. A pick among several pressings carrying your code is never
proof (SET-0, MOV-5b, DSC-12), nor on a second run that finds the files' own IDs (its tier and notes
kept: the run is idempotent); an inference PRS-1 wrote before is read back the same way.
Synthetic albums, mocked providers."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)

import engine as em  # noqa: E402
import executor  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402
from test_v0903_prf1 import scored  # noqa: E402
from test_v0902_org1 import _Fixture  # noqa: E402


def pressing(rid, lens, country, catno="CAT-1"):
    r = te.mb_release(rid, "Band P", "Album P", lens=lens, country=country, catno=catno)
    r["release-group"]["id"] = "rg-p"
    r["media"] = r["media"][:1]
    return r


class NoCodeTwice(te.Base):
    """Two pressings of one album, nothing of the copy naming either: PRS-1 inferred one from the
    lengths; REL-2 writes the original release, marked "original", with the owner's reason."""
    catno = "CAT-1"
    barcodes = {}

    def http(self):
        rels = [pressing("mb-p1", [10000, 20000, 30000], "DE", self.catno),
                pressing("mb-p2", [13000, 23500, 34000], "GB", self.catno)]
        for r in rels:
            r["barcode"] = self.barcodes.get(r["id"], r["barcode"])
        return te.FakeHttp(mb=rels)

    def identify(self):
        eng = self.engine(self.http())
        return eng, eng.identify(eng.albums_in(self.d)[0])

    def test_REL2_no_code_writes_the_original_with_its_reason_twice_alike(self):
        self.d = self.album("Band P", "Album P")
        eng, p = self.identify()
        self.assertEqual(pl.pressing_tier_of(p), "original", (p.tier, p.why))
        self.assertEqual(p.tier, "album_only")
        self.assertFalse(pl._proven(p))
        self.assertFalse(getattr(p, "guessed", None))
        plan = pl.build([p], eng.profile)
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertNotIn("musicbrainz_albumid", changes, "no pressing's ID: the album's tags only")
        self.assertEqual(changes.get("tagmender_notes"), [em.ORIGINAL_NOTE])
        executor.Executor(plan).run()
        f = sorted(self.d.glob("*.flac"))[0]
        written = tagio.read(f)
        self.assertEqual(written.get("tagmender_notes"), [em.ORIGINAL_NOTE])
        self.assertIn("not enough evidence to point to a pressing or a catalogue number", em.ORIGINAL_NOTE)
        eng, p2 = self.identify()
        self.assertEqual(pl.pressing_tier_of(p2), "original")
        again = pl.build([p2], eng.profile)["albums"][0]
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]),
                         "re-planned, the original release writes nothing")


    def test_REL2_your_catalogue_number_on_both_pressings_writes_one_marked_catalogue(self):
        # (end to end: the folder names the catalogue number both pressings carry)
        self.d = self.album("Band P", "Album P", folder="2005 - Album P [SRCS-8123]")
        self.catno = "SRCS-8123"
        eng, p = self.identify()
        self.assertEqual((p.tier, pl.pressing_tier_of(p)), ("exact", "catalogue"), (p.tier, p.why))
        self.assertIn(str(p.release_id), ("mb-p1", "mb-p2"))
        self.assertFalse(pl._proven(p), "a pick among the carriers of your code is no proof")
        plan = pl.build([p], eng.profile)
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertEqual(changes.get("tagmender_pressing"), ["catalogue"])
        self.assertTrue(changes["tagmender_notes"][0].startswith("release by catalogue number: musicbrainz "))
        executor.Executor(plan).run()
        eng, p2 = self.identify()
        self.assertEqual((str(p2.release_id), pl.pressing_tier_of(p2)), (str(p.release_id), "catalogue"),
                         (p2.why, p2.guessed))
        self.assertFalse(pl._proven(p2))
        again = pl.build([p2], eng.profile)["albums"][0]
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]),
                         "re-planned, the catalogue pick writes nothing")


    def test_REL2_the_barcode_written_with_a_catalogue_pick_is_no_proof_on_the_second_run(self):
        # (review 2026-12-06: each carrier has its own barcode; the pick's, written by TagMender's own
        # job, must not prove it on the next run)
        self.catno = "SRCS-8123"
        self.barcodes = {"mb-p1": "4988009812345", "mb-p2": "5099749123456"}
        self.d = self.album("Band P", "Album P", folder="2005 - Album P [SRCS-8123]")
        eng, p = self.identify()
        self.assertEqual(pl.pressing_tier_of(p), "catalogue", p.why)
        plan = pl.build([p], eng.profile)
        self.assertTrue(plan["albums"][0]["files"][0]["changes"].get("barcode"), "the pick written in full")
        executor.Executor(plan).run()
        eng, p2 = self.identify()
        self.assertEqual((str(p2.release_id), pl.pressing_tier_of(p2)), (str(p.release_id), "catalogue"),
                         (p2.why, p2.guessed))
        self.assertFalse(pl._proven(p2))
        again = pl.build([p2], eng.profile)["albums"][0]
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]))


class StaleTierWithoutResolvedMark(te.Base):
    """REL-2 review 1 finding 3 (2026-12-07): a profile that writes no TAGMENDER=Resolved mark
    (mark_resolved off) still reconciles the tier - a catalogue pick written by an earlier run, now
    proven by the copy's barcode, is told "proven" and its catalogue notes go."""
    catno = "CAT-1"
    http = NoCodeTwice.http
    def test_REL2_a_proven_release_clears_an_old_catalogue_tier_without_the_resolved_mark(self):
        self.barcodes = {"mb-p1": "4988009812345", "mb-p2": "5099749123456"}
        self.d = self.album("Band P", "Album P", barcode="4988009812345")
        old = "release by catalogue number: musicbrainz mb-p1 (CD; DE; 2005; CAT-1); also on musicbrainz mb-p2"
        for f in sorted(self.d.glob("*.flac")):
            tagio.write(f, {"tagmender_pressing": ["catalogue"], "tagmender_notes": [old]})
        eng = self.engine(self.http(), mark_resolved=False)
        p = eng.identify(eng.albums_in(self.d)[0])
        self.assertEqual((str(p.release_id), pl.pressing_tier_of(p)), ("mb-p1", "proven"), p.why)
        changes = pl.build([p], eng.profile)["albums"][0]["files"][0]["changes"]
        self.assertNotIn("tagmender", changes, "no Resolved mark in this profile")
        self.assertEqual(changes.get("tagmender_pressing"), ["proven"])
        self.assertIn("tagmender_notes", changes)
        self.assertIsNone(changes["tagmender_notes"], "the old catalogue notes removed")


class KeptFromTheFiles(te.Base):
    """engine._still_guessed: the matcher kept the release the files are tagged with, TagMender's own
    inference read back - still an inference, its notes kept."""
    def test_REL2_an_old_inference_kept_from_the_files_stays_a_guess_with_its_notes(self):
        d = self.album("Band Q", "Album Q")
        files = sorted(d.glob("*.flac"))
        note = "pressing inferred: musicbrainz mb-q1 (cd); runner-up musicbrainz mb-q2; margin 9.7"
        for f in files:
            tagio.write(f, {"tagmender": ["Partial"], "tagmender_pressing": ["inferred"], "tagmender_notes": [note],
                            "tagmender_reason": ["ambiguous_release: pressing guessed: mb-q1 (inferred: by track "
                                                 "lengths +9.7; runner-up mb-q2)"]})
        eng = self.engine(te.FakeHttp())
        out = {"best": {"id": "mb-q1", "mb_id": "mb-q1", "notes": ["release your files are tagged with"]}}
        got = eng._still_guessed([str(f) for f in files], out)
        self.assertTrue(got.get("inferred"), got)
        self.assertEqual(got.get("_notes"), note)
        self.assertEqual(got["ref"], "mb-q1")
        # (a TIE-1 guess, never inferred, stays a plain guess)
        for f in files:
            tagio.write(f, {"tagmender_pressing": [], "tagmender_notes": [],
                            "tagmender_reason": ["ambiguous_release: pressing guessed: mb-q1 (your country order)"]})
        self.assertNotIn("inferred", eng._still_guessed([str(f) for f in files], out))
        # (REL-2: a pick among the carriers of your catalogue number, read back: a guess, tier kept)
        note = "release by catalogue number: musicbrainz mb-q1 (CD; DE; 1999; ABC 1); also on musicbrainz mb-q2"
        for f in files:
            tagio.write(f, {"tagmender_pressing": ["catalogue"], "tagmender_notes": [note],
                            "tagmender_reason": ["ambiguous_release: pressing guessed: mb-q1 "
                                                 "(your copy's catalogue number, on 2 pressings)"]})
        got = eng._still_guessed([str(f) for f in files], out)
        self.assertTrue(got.get("inferred"), got)
        self.assertEqual((got.get("_tier"), got.get("_notes")), ("catalogue", note))


class SetsKeepAnInference(unittest.TestCase):
    """SET-0 (plan._sets_split): a disc whose pressing is inferred is no proven album - it never leaves an
    unidentified sibling of a named set; a proven one is what it is."""
    def setUp(self):
        import test_v0942_set0_plan_wide as w
        self.w = w
        self.case = w.PlanWide("test_SET0_disc_numbered_siblings_by_their_stem")
        self.case.setUp()

    def tearDown(self):
        self.case.tearDown()

    def test_SET0_an_inferred_disc_never_leaves_its_named_set(self):
        w = self.w
        d1, f1 = self.case.folder("Band K", "Band K - The Box", "Alpha")
        d2, f2 = self.case.folder("Band K", "Band K - The Box", "Beta")
        inferred = w.prop(d1, f1, album="Alpha", rid="r-1")
        inferred.guessed = {"id": "r-1", "inferred": True}
        inferred.pressing_tier = "inferred"
        got = self.case.split([(inferred, w.entry(f1, "Alpha")), (w.prop(d2, f2, status="unresolved"), w.entry(f2))])
        self.assertEqual(set(got), {0, 1})


class NeverProof(unittest.TestCase):
    def prop(self, **kw):
        return pl.Proposal(**dict({"source_dir": "x", "files": [], "status": "identified", "tier": "exact"}, **kw))

    def test_REL2_a_guess_or_a_pick_among_code_carriers_is_never_proven(self):
        self.assertTrue(pl._proven(self.prop()))
        # (your catalogue number naming this release alone: proof, as PRF-1 had it; tagged "catalogue")
        self.assertTrue(pl._proven(self.prop(pressing_tier="catalogue")))
        for kw in ({"guessed": {"id": "a", "inferred": True}}, {"pressing_tier": "inferred"},
                   {"guessed": {"id": "a", "catalogue": True}, "pressing_tier": "catalogue"},
                   {"guessed": {"id": "a"}}, {"guessed_pick": True}, {"suggested": {"ref": "a"}}):
            self.assertFalse(pl._proven(self.prop(**kw)), kw)


class CataloguePick(unittest.TestCase):
    """match_albums.catalogue_pick: your copy's code on several pressings, the pick one of them."""
    def tie(self, code):
        best = scored("a", code=code, label="Vertigo", country="UK")
        other = scored("b", code=code, label="Vertigo", country="DE")
        tied = [{"source": "mb", "id": x, "label": "Vertigo", "country": c, "formats": ["cd"], "year": 2020,
                 "layout": [3], "catnos": ["8381401"]} for x, c in (("a", "UK"), ("b", "DE"))]
        out = {"status": "auto", "why": ["nothing of your copy proves the pressing ...: the album's tags only (PRF-1)"],
               "best": {"source": "mb", "id": "a"}, "album_only": {"unproven": True, "code_tie": True, "tied": tied}}
        return out, {"best": best}, out["album_only"]

    def test_REL2_a_catalogue_number_on_two_pressings_writes_the_pick(self):
        out, final, ao = self.tie("catalogue number (folder name)")
        self.assertTrue(ma.catalogue_pick(out, final, ao))
        self.assertEqual(out["status"], "auto")
        self.assertNotIn("album_only", out)
        cat = out["best"]["pressing_catalogue"]
        self.assertEqual((cat["code"], cat["pick"]["id"], [o["id"] for o in cat["others"]]),
                         ("catalogue number", "a", ["b"]))
        self.assertIn("catalogue number", out["best"]["tie_guess"]["by"])
        self.assertFalse(any("PRF-1" in w for w in out["why"]), out["why"])
        self.assertIn("also on musicbrainz b", em.catalogue_note(cat))

    def test_REL2_a_barcode_on_another_pressing_outranks_the_catalogue_pick(self):
        out, final, ao = self.tie("catalogue number (folder name)")
        rival = scored("b", code="barcode")
        rival["clues"] = {}
        with_barcode = [final["best"], rival]
        self.assertFalse(ma.catalogue_pick(out, final, ao, with_barcode), "barcode before catalogue number")
        self.assertIn("album_only", out)
        out, final, ao = self.tie("catalogue number (folder name)")
        same = [final["best"], scored("b", code="catalogue number (folder name)")]
        self.assertTrue(ma.catalogue_pick(out, final, ao, same))

    def test_REL2_no_code_tie_or_a_box_disc_is_left_album_only(self):
        out, final, ao = self.tie("catalogue number")
        ao["code_tie"] = False
        self.assertFalse(ma.catalogue_pick(out, final, ao))
        self.assertIn("album_only", out)
        out, final, ao = self.tie("catalogue number")
        final["best"]["cand"]["box_disc"] = True
        self.assertFalse(ma.catalogue_pick(out, final, ao))
        out, final, ao = self.tie("")
        self.assertFalse(ma.catalogue_pick(out, final, ao), "no code of your copy: the original stands in")


class CatalogueEngine(_Fixture):
    """The engine writes a catalogue pick in full, tier "catalogue", a guess; a catalogue number naming
    one release alone is "catalogue" and proof."""
    BEST = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
            "discogs_id": "", "artist": "Band P", "title": "Album P"}

    def test_REL2_the_pick_among_carriers_is_written_in_full_marked_catalogue(self):
        pick = {"source": "discogs", "id": "900", "ref": "discogs:900", "catnos": ["ABC 1"], "formats": ["cd"]}
        other = {"source": "discogs", "id": "902", "ref": "discogs:902", "catnos": ["ABC 1"]}
        cat = {"code": "catalogue number", "pick": pick, "others": [other]}
        best = dict(self.BEST, tie_guess={"by": "your copy's catalogue number, on 2 pressings", "pick": pick,
                                          "others": [other]}, pressing_catalogue=cat)
        out = {"status": "auto", "why": [], "best": best, "alts": [], "margin": 20.0}
        p, plan = self.identify(self.setup_http(), out)
        self.assertEqual((p.tier, str(p.release_id)), ("exact", "900"))
        self.assertEqual(pl.pressing_tier_of(p), "catalogue")
        self.assertTrue((p.guessed or {}).get("catalogue"))
        self.assertFalse(pl._proven(p))
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertEqual(changes.get("discogs_release_id"), ["900"])
        self.assertEqual(changes.get("tagmender_pressing"), ["catalogue"])
        self.assertTrue(changes["tagmender_notes"][0].startswith("release by catalogue number: discogs 900"))

    def test_REL2_a_catalogue_number_naming_one_release_is_catalogue_and_proof(self):
        out = {"status": "auto", "why": [], "best": dict(self.BEST), "alts": [], "margin": 20.0, "proof": 1,
               "proof_facts": {"source": "discogs", "id": "900", "catnos": ["ABC 1"]}}
        p, plan = self.identify(self.setup_http(), out)
        self.assertEqual((p.tier, pl.pressing_tier_of(p)), ("exact", "catalogue"))
        self.assertTrue(pl._proven(p))
        self.assertEqual(plan["albums"][0]["files"][0]["changes"].get("tagmender_pressing"), ["catalogue"])
        # (a barcode's proof stays "proven", written as before - no new tag for it)
        out = dict(out, proof=2)
        p, plan = self.identify(self.setup_http(), out)
        self.assertEqual(pl.pressing_tier_of(p), "proven")
        self.assertNotIn("tagmender_pressing", plan["albums"][0]["files"][0]["changes"])


if __name__ == "__main__":
    unittest.main()
