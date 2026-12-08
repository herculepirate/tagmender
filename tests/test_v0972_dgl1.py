"""DGL-1 (ARCHITECTURE_V2 decision 22 step 3): beside a MusicBrainz release your copy proves (disc ID,
barcode or catalogue number: REL-2's tiers), its Discogs release is written only when MusicBrainz
links exactly that one Discogs release, scored with nothing of your copy against it, or when your
copy's own code proves a Discogs release as strongly (match_core.copy_proves) and it is the same
pressing (same_pressing) - never by similarity. At the catalogue tier only the linked twin. Else no
Discogs pressing ID at all (the album's Discogs tags still come from PRF-5).

Synthetic results through decide.decide (pure: nothing outside reached) and match_core.discogs_beside."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import decide  # noqa: E402
import match_core as mc  # noqa: E402

BARCODE = "0123456789012"


def cand(i, source="mb", code="", catnos=("ABC-1",), barcodes=(), country="US", year=2020, n=3, links=(), **kw):
    c = {"source": source, "id": i, "url": f"https://example.invalid/{i}", "artist": "Band", "title": "Album",
         "year": year, "country": country, "label": "L", "formats": {"cd"}, "catnos": list(catnos),
         "barcodes": list(barcodes), "tracks": [{"title": f"T{k}", "disc": 1} for k in range(n)]}
    if links:
        c["discogs_id"], c["discogs_ids"] = str(links[0]), [str(x) for x in links]
    c.update(kw)
    return {"cand": c, "code": code, "clues": {}, "conflict": False, "tracks_ok": True, "confidence": 95.0,
            "artist_sim": 1.0, "title_sim": 1.0, "notes": []}


def res(*scored, status="auto", source="mb"):
    return {"status": status, "best": scored[0] if scored else None, "scored": list(scored), "why": [],
            "margin": 10.0, "source": source}


def album(**kw):
    a = {"tracks": [{"path": f"/nowhere/{k}.flac", "title": f"T{k}"} for k in range(3)], "barcodes": set(),
         "artist": "Band", "title": "Album", "year": 2020}
    a.update(kw)
    return a


def run(final, mb_res, dg_res=None, alb=None):
    alb = album() if alb is None else alb
    return decide.decide(alb, mb_res, dg_res, dict(mc.DEFAULT_CFG), "",
                         facts={"final": final, "out": {"path": "/nowhere"}, "tie": "cd", "tie_mb": "cd"})


def mb_by_barcode(**kw):
    return cand("mb-a", code="barcode", barcodes=[BARCODE], **kw)


def written(out):
    """The Discogs release written beside the pick (engine._identified reads best["discogs_id"], and
    _discogs_twin falls back on best["discogs_ids"])."""
    b = out["best"]
    return str(b.get("discogs_id") or ""), [str(x) for x in b.get("discogs_ids") or ()]


class DGL1_Linked(unittest.TestCase):
    def test_DGL1_the_one_linked_twin_scored_clean_is_written(self):
        mb = mb_by_barcode(links=["11"])
        dg = cand("11", source="discogs")
        mbr, dgr = res(mb), res(dg, status="review", source="discogs")
        out = run(mbr, mbr, dgr)
        self.assertEqual((out["status"], out["proof"]), ("auto", 2), out["why"])
        self.assertEqual(written(out), ("11", ["11"]))

    def test_DGL1_two_linked_releases_write_none(self):
        mb = mb_by_barcode(links=["11", "12"])
        d1, d2 = cand("11", source="discogs"), cand("12", source="discogs", country="DE")
        mbr = res(mb)
        out = run(mbr, mbr, res(d1, d2, status="review", source="discogs"))
        self.assertEqual(out["status"], "auto", out["why"])
        self.assertEqual(written(out), ("", []))
        # (only one of the two scored: MusicBrainz still links two - which is yours is not known)
        out = run(mbr, mbr, res(d1, status="review", source="discogs"))
        self.assertEqual(written(out), ("", []))

    def test_DGL1_a_linked_release_your_copy_is_against_writes_none(self):
        mb = mb_by_barcode(links=["11"])
        dg = cand("11", source="discogs")
        dg["clues_against"] = ["folder name says vinyl, this pressing is CD"]
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual(out["status"], "auto", out["why"])
        self.assertEqual(written(out), ("", []))

    def test_DGL1_a_clue_against_the_pick_too_tells_nothing_against_its_linked_twin(self):
        # (Mr. Big - Bump Ahead, 2009 remaster: MusicBrainz's CD your barcode proves and the Discogs CD
        # it links both "not ripped from this CD" by your audio - the barcode names the product; the
        # clue says nothing of which entry is your pressing)
        media = "lossless tracks are not whole CD sectors, so not ripped from this CD"
        mb = mb_by_barcode(links=["11"])
        mb["clues_against"] = [media]
        dg = cand("11", source="discogs", code="barcode", barcodes=[BARCODE])
        dg["clues_against"] = [media]
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual(written(out), ("11", ["11"]))
        dg["clues_against"] = [media, "tags say JP, this pressing is from Europe"]
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual(written(out), ("", []))

    def test_DGL1_a_linked_release_not_scored_writes_none(self):
        # (nothing was compared with your copy: not known to be your pressing)
        mb = mb_by_barcode(links=["11"])
        mbr = res(mb)
        out = run(mbr, mbr, res(cand("99", source="discogs", country="DE"), status="review", source="discogs"))
        self.assertEqual(written(out), ("", []))
        out = run(mbr, mbr, None)
        self.assertEqual(written(out), ("", []))


class DGL1_ProvenByCode(unittest.TestCase):
    def test_DGL1_a_discogs_release_your_barcode_proves_as_strongly_is_written(self):
        mb = mb_by_barcode()
        dg = cand("21", source="discogs", code="barcode", barcodes=[BARCODE])
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual((out["status"], out["proof"]), ("auto", 2), out["why"])
        self.assertEqual(written(out), ("21", ["21"]))

    def test_DGL1_two_discogs_releases_carrying_your_barcode_write_none(self):
        mb = mb_by_barcode()
        d1 = cand("21", source="discogs", code="barcode", barcodes=[BARCODE])
        d2 = cand("22", source="discogs", code="barcode", barcodes=[BARCODE], year=2021)
        mbr = res(mb)
        out = run(mbr, mbr, res(d1, d2, status="review", source="discogs"))
        self.assertEqual(written(out), ("", []))

    def test_DGL1_a_discogs_release_sharing_only_the_catalogue_number_is_never_written_as_proven(self):
        # (MusicBrainz proven by your barcode; Discogs's entry carries only your catalogue number,
        # same_pressing by number and country: a weaker code than the pick's proof)
        mb = mb_by_barcode()
        dg = cand("31", source="discogs", code="catalogue number (folder name)")
        self.assertTrue(mc.same_pressing(mb["cand"], dg["cand"]))
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual((out["status"], out["proof"]), ("auto", 2), out["why"])
        self.assertEqual(written(out), ("", []))

    def test_DGL1_a_similar_discogs_release_nothing_proves_is_never_written(self):
        # (same barcode in the database, but nothing of your copy on the Discogs entry)
        mb = mb_by_barcode()
        dg = cand("41", source="discogs", barcodes=[BARCODE])
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual(written(out), ("", []))

    def test_DGL1_combine_twin_by_likeness_is_not_written_beside_a_proven_pick(self):
        # (Sources "MusicBrainz preferred": Discogs's sure pick of "the same pressing" by its
        # barcode and number - but nothing of your copy proves it: no Discogs pressing ID)
        mb = mb_by_barcode()
        dg = cand("51", source="discogs", barcodes=[BARCODE])
        mbr = res(mb)
        mbr["cfg"] = {"prefer_source": "musicbrainz"}
        dgr = res(dg, source="discogs")
        final = mc.combine(mbr, dgr)
        self.assertEqual(final.get("dg_twin"), "51")                  # (combine's pairing, unchanged)
        out = run(final, mbr, dgr)
        self.assertEqual(out["best"]["source"], "mb")
        self.assertEqual(written(out), ("", []))


class DGL1_Tiers(unittest.TestCase):
    def test_DGL1_catalogue_tier_writes_the_linked_twin(self):
        mb = cand("mb-a", code="catalogue number (folder name)", links=["11"])
        dg = cand("11", source="discogs")
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual((out["status"], out["proof"]), ("auto", 1), out["why"])
        self.assertEqual(written(out), ("11", ["11"]))

    def test_DGL1_catalogue_tier_never_takes_an_unlinked_discogs_release_by_its_number(self):
        mb = cand("mb-a", code="catalogue number (folder name)")
        dg = cand("31", source="discogs", code="catalogue number (folder name)")
        mbr = res(mb)
        out = run(mbr, mbr, res(dg, status="review", source="discogs"))
        self.assertEqual((out["status"], out["proof"]), ("auto", 1), out["why"])
        self.assertEqual(written(out), ("", []))

    def test_DGL1_catalogue_pick_among_carriers_writes_only_its_linked_twin(self):
        a = cand("mb-a", code="catalogue number (folder name)", catnos=["SRCS-8123"], country="JP", links=["11"])
        b = cand("mb-b", code="catalogue number (folder name)", catnos=["SRCS-8123"], country="JP", year=2021)
        d = cand("11", source="discogs", catnos=["SRCS-8123"], country="JP")
        e = cand("31", source="discogs", code="catalogue number (folder name)", catnos=["SRCS-8123"], country="JP")
        mbr = res(a, b)
        out = run(mbr, mbr, res(d, e, status="review", source="discogs"))
        self.assertIn("pressing_catalogue", out["best"], out["why"])
        self.assertEqual(written(out), ("11", ["11"]))
        a["cand"].pop("discogs_id")
        a["cand"].pop("discogs_ids")
        out = run(mbr, mbr, res(d, e, status="review", source="discogs"))
        self.assertIn("pressing_catalogue", out["best"], out["why"])
        self.assertEqual(written(out), ("", []))

    def test_DGL1_album_only_pick_keeps_its_link_for_the_albums_tags(self):
        # (the original tier: no pressing ID is written - engine._album_only / ORG-1 (d) -, the link
        # stays the album's Discogs base, engine._from_mb_original replacing it with the original's)
        mb = cand("mb-a", links=["11"], catnos=())
        mbr = res(mb)
        out = run(mbr, mbr, res(cand("11", source="discogs", catnos=()), status="review", source="discogs"))
        self.assertIn("album_only", out, out["why"])
        self.assertEqual(written(out), ("11", ["11"]))

    def test_DGL1_idempotent_a_second_decision_is_the_same(self):
        for links, dg, want in ((["11"], cand("11", source="discogs"), ("11", ["11"])),
                                (["11", "12"], cand("21", source="discogs", code="barcode", barcodes=[BARCODE]),
                                 ("", []))):     # (MusicBrainz links others: not the same pressing)
            mbr = res(mb_by_barcode(links=links))
            dgr = res(dg, status="review", source="discogs")
            first = run(mbr, mbr, dgr)
            second = run(mbr, mbr, dgr)
            self.assertEqual(written(first), want)
            self.assertEqual(written(second), want)


class DGL1_Pure(unittest.TestCase):
    def test_DGL1_discogs_beside_needs_a_musicbrainz_pick_and_a_rank(self):
        dg = cand("11", source="discogs")
        self.assertEqual(mc.discogs_beside(mb_by_barcode(links=["11"]), [dg], 0), "")
        self.assertEqual(mc.discogs_beside(cand("x", source="discogs"), [dg], 2), "")
        self.assertEqual(mc.discogs_beside(mb_by_barcode(links=["11"]), [dg], 2), "11")
        self.assertEqual(mc.discogs_beside(mb_by_barcode(links=["11"]), [dg], 1, catalogue=True), "11")


if __name__ == "__main__":
    unittest.main()
