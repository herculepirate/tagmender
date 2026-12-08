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

import os  # noqa: E402
from unittest import mock  # noqa: E402

import test_engine as _te  # noqa: E402,F401  (isolates XDG dirs first)
import match_core as mc  # noqa: E402
import plan as pl  # noqa: E402
import test_v0971_box_accuracy as box  # noqa: E402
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


def two_linked_http():
    """MusicBrainz mb-a linking two Discogs CDs of its shape - 904 (listed first) a Japanese pressing
    of another barcode and number, 900 the German one of mb-a's barcode."""
    a = mb_release("mb-a", date="2005-03-01", discogs=900)
    a["relations"].insert(0, {"type": "discogs", "target-type": "url",
                              "url": {"resource": "https://www.discogs.com/release/904"}})
    d900, d904 = dg_release(900), dg_release(904)
    d904["country"] = "Japan"
    d904["identifiers"] = [{"type": "Barcode", "value": "4988000000000"}]
    d904["labels"] = [{"name": "Label JP", "catno": "JP-1"}]
    master = dict(dg_master(500), main_release=900)
    versions = {500: {"versions": [{"id": 900, "major_formats": ["CD"], "released": "2005"},
                                   {"id": 904, "major_formats": ["CD"], "released": "2005"}],
                      "pagination": {"pages": 1}}}
    return FakeHttp(mb=[a], dg=[d900, d904], masters=[master], versions=versions)


class DGL1_Forced(_Proven):
    """DGL-1 where Engine._forced builds the MusicBrainz pick (a release you chose, TagMender's own
    index or version pick): never the first of several linked Discogs releases."""
    def forced(self, http=None, d=None, **kw):
        http = http or two_linked_http()
        d = d or self.album()
        eng = self.engine(http)
        g = eng.albums_in(d)[0]
        p = eng._forced(g, "https://musicbrainz.org/release/mb-a", release=("mb", "mb-a"), **kw)
        self.assertEqual((p.status, p.tier), ("identified", "exact"), p.reason)
        return p

    def assertNoDiscogsPressing(self, p):
        for t in p.targets:
            self.assertFalse(t.get("discogs_release_id"), t.get("discogs_release_id"))
            self.assertNotIn("4988000000000", list(t.get("barcode") or ()) + list(t.get("discogs_identifier_barcode")
                                                                                  or ()))
            self.assertEqual(t.get("musicbrainz_albumid"), ["mb-a"])

    def test_DGL1_forced_a_release_you_chose_linking_two_discogs_writes_none(self):
        self.assertNoDiscogsPressing(self.forced(chosen_by_you=True))

    def test_DGL1_forced_tagmenders_own_pick_linking_two_discogs_writes_none(self):
        self.assertNoDiscogsPressing(self.forced())

    def test_DGL1_forced_your_barcode_proving_one_of_the_linked_writes_it(self):
        p = self.forced(d=self.album(barcode=BARCODE), chosen_by_you=True)
        self.assertEqual({str((t.get("discogs_release_id") or [""])[0]) for t in p.targets}, {"900"})

    def test_DGL1_forced_one_linked_is_kept_a_guess_writes_none(self):
        http = FakeHttp(mb=[mb_release("mb-a", discogs=900)], dg=[dg_release(900)], masters=[dg_master(500)])
        p = self.forced(http=http, chosen_by_you=True)
        self.assertEqual({str((t.get("discogs_release_id") or [""])[0]) for t in p.targets}, {"900"})
        http = FakeHttp(mb=[mb_release("mb-a", discogs=900)], dg=[dg_release(900)], masters=[dg_master(500)])
        self.assertNoDiscogsPressing(self.forced(http=http, guessed=True))
        http = FakeHttp(mb=[mb_release("mb-a", discogs=900)], dg=[dg_release(900)], masters=[dg_master(500)])
        self.assertNoDiscogsPressing(self.forced(http=http, guess_below=101.0))


OTHER_DISC_ID = "AAAAAAAAAAAAAAAAAAAAAAAAAAA-"      # (a disc ID not the copy's)


def dg_box(rid, country):
    """A Discogs entry of the 5-CD box (BOX8)."""
    tl = [{"type_": "track", "position": f"{n + 1}-{i + 1}", "title": f"{box.WORDS[n]} {i}",
           "duration": f"{s // 60}:{s % 60:02d}"} for n, m in enumerate(box.BOX8) for i, s in enumerate(m)]
    return {"id": rid, "title": "Gathered", "year": 2005, "released": "2005-03-01",
            "uri": f"https://www.discogs.com/release/{rid}", "artists": [{"name": box.t10.ARTIST, "id": 77}],
            "labels": [{"name": "Label DG", "catno": f"CAT-{rid}"}], "identifiers": [], "country": country,
            "genres": ["Rock"], "styles": [], "formats": [{"name": "CD", "qty": "5", "descriptions": ["Album"]}],
            "tracklist": tl}


def links(rel, *ids):
    rel["relations"] = [{"type": "discogs", "target-type": "url",
                         "url": {"resource": f"https://www.discogs.com/release/{x}"}} for x in ids]
    return rel


class _Box(box.SET2PickAmongPressings):
    """SET-2's box disc 3 alone among pressings alike (tests/test_v0971_box_accuracy.py's fixture)."""
    def setUp(self):
        super().setUp()
        self._was = os.environ.get("TAGMENDER_TESTS_UNPROVEN_EXACT")
        os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"      # (as test_v0971: picks tested as exact)

    def tearDown(self):
        if self._was is None:
            os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        else:
            os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = self._was
        super().tearDown()

    def props(self, rels, dg=()):
        eng = self.engine(box.t10.DiscHttp(mb=rels, dg=list(dg)))
        return eng, [p for p in eng.proposals(self.lib) if p.files]

    def discogs_written(self, p):
        return {str((t.get("discogs_release_id") or [""])[0]) for t in p.targets} - {""}

    # (each test is run by the fixture's own tests too: only this file's are named here)
    test_SET2_a_disc_id_on_several_pressings_proves_none_of_them = None
    test_SET2_an_official_release_over_a_pseudo_release_still_a_guess = None
    test_SET2_set1_sibling_discs_take_the_pressing_carrying_their_disc_ids = None
    test_SET2_the_pressing_carrying_the_copys_disc_id_is_written_proven = None


class DGL1_IndexPicks(_Box):
    def test_DGL1_SET2_proven_index_pick_linking_two_discogs_writes_none(self):
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = SET2_DiscIdProof.pressings(self, self.disc_id(top), 2, {1}, other=OTHER_DISC_ID)
        rels = [box.box_release(g1), links(box.box_release(g2), 501, 502)]
        _eng, props = self.props(rels, [dg_box(501, "Germany"), dg_box(502, "UK")])
        p = props[0]
        self.assertEqual((p.status, p.release_id, pl.pressing_tier_of(p)), ("identified", g2, "proven"), p.notes)
        self.assertEqual(self.discogs_written(p), set())

    def test_DGL1_SET2_guessed_index_pick_writes_no_discogs_pressing(self):
        self.untagged_disc(self.lib / "Stuff" / "rip", 2)      # (no TOC: nothing proves a pressing)
        g1, g2 = self.two_pressings()
        rels = [links(box.box_release(g1), 601), links(box.box_release(g2), 602)]
        _eng, props = self.props(rels, [dg_box(601, "Germany"), dg_box(602, "UK")])
        p = props[0]
        self.assertEqual((p.status, pl.pressing_tier_of(p)), ("identified", "inferred"), p.notes)
        self.assertEqual(self.discogs_written(p), set())


def _named(folder, gid):
    from mutagen.flac import FLAC
    for f in sorted(folder.glob("*.flac")):
        x = FLAC(f)
        x["MUSICBRAINZ_ALBUMID"] = gid
        x.save()


class SET2_DiscIdProof(_Box):
    """REL-2 / TOC-3: a release holding the discs alike whose media list no disc ID is unknown, not
    another disc - the only carrier of your disc IDs is then no proof; your files' release is kept."""
    def pressings(self, did, n, carry, other=None, media=box.BOX8):
        """N releases of the box, one release group; release k's disc 3 carrying DID ({disc index: disc
        ID} for several) when k in CARRY, OTHER (another disc ID) when given and k not in CARRY, else
        none. Their gids."""
        import release_index as ri
        from test_release_index import FakeDump, _quiet
        dids = did if isinstance(did, dict) else {2: did}
        d = FakeDump(seed=11)
        g = []
        for k in range(n):
            g.append(d.add_release("Gathered", [dict(lengths=[s * 1000 for s in m],
                                                     discid=(dids[i] if k in carry else other) if i in dids else None)
                                                for i, m in enumerate(media)])[1])
        rows = d.rows["release"]
        for k in range(1, n):
            rows[k][ri._COLS["release"]["release_group"]] = rows[0][ri._COLS["release"]["release_group"]]
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        return g

    def test_SET2_TOC3_sole_carrier_not_proven_while_another_holder_lists_no_disc_ids(self):
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1})
        _eng, props = self.props([box.box_release(g) for g in (g1, g2)])
        p = props[0]
        self.assertEqual(p.status, "identified", p.reason)
        self.assertNotEqual(pl.pressing_tier_of(p), "proven", p.notes)
        self.assertTrue(p.guessed_pick)

    def test_SET2_sole_carrier_proven_when_the_other_lists_another_disc_id(self):
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1}, other=OTHER_DISC_ID)
        _eng, props = self.props([box.box_release(g) for g in (g1, g2)])
        p = props[0]
        self.assertEqual((p.status, p.release_id, pl.pressing_tier_of(p)), ("identified", g2, "proven"), p.notes)

    def test_SET2_proven_and_idempotent_when_the_other_lists_another_disc_id(self):
        # (test_v0971's proven case, the other pressing listing another disc ID: excluded, not unknown)
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1}, other=OTHER_DISC_ID)
        p = self.plan_twice((g1, g2), g2)
        self.assertFalse(p.guessed_pick, p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "proven")

    def test_SET2_set1_sibling_discs_proven_when_the_other_lists_other_disc_ids(self):
        tops = [self.cd_disc(self.lib / "Stuff" / f"GatheredDisc{k + 1}", k) for k in (0, 1)]
        g1, g2 = self.pressings({k: self.disc_id(t) for k, t in enumerate(tops)}, 2, {1}, other=OTHER_DISC_ID,
                                media=box.BOX8[:4])
        p = self.plan_twice((g1, g2), g2, discs=(("1", "4"), ("2", "4")), media=box.BOX8[:4])
        self.assertFalse(p.guessed_pick, p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "proven")

    def test_SET2_TOC3_set1_sibling_discs_guessed_idempotent_when_the_other_lists_none(self):
        tops = [self.cd_disc(self.lib / "Stuff" / f"GatheredDisc{k + 1}", k) for k in (0, 1)]
        g1, g2 = self.pressings({k: self.disc_id(t) for k, t in enumerate(tops)}, 2, {1}, media=box.BOX8[:4])
        p = self.plan_twice((g1, g2), g2, discs=(("1", "4"), ("2", "4")), media=box.BOX8[:4])
        self.assertTrue(p.guessed_pick, p.notes)

    def test_SET2_files_naming_the_disc_id_less_pressing_keep_it(self):
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1})
        _named(top, g1)
        _eng, props = self.props([box.box_release(g) for g in (g1, g2)])
        self.assertTrue(props)
        self.assertTrue(all(p.release_id != g2 for p in props), [(p.release_id, p.notes) for p in props])

    def test_SET2_files_naming_a_non_carrier_among_several_carriers_keep_it(self):
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g = self.pressings(self.disc_id(top), 3, {1, 2})
        _named(top, g[0])
        _eng, props = self.props([box.box_release(x) for x in g])
        self.assertTrue(props)
        self.assertTrue(all(p.release_id not in (g[1], g[2]) for p in props),
                        [(p.release_id, p.notes) for p in props])


class TAG3_ProvenIndexPickOverNamed(SET2_DiscIdProof):
    """TAG-3: a pick your disc IDs prove over the release your files name replaces its release ID -
    never the old ID left beside the new release's tags (mixed IDs below replace_min_confidence)."""
    test_SET2_TOC3_sole_carrier_not_proven_while_another_holder_lists_no_disc_ids = None
    test_SET2_sole_carrier_proven_when_the_other_lists_another_disc_id = None
    test_SET2_proven_and_idempotent_when_the_other_lists_another_disc_id = None
    test_SET2_set1_sibling_discs_proven_when_the_other_lists_other_disc_ids = None
    test_SET2_TOC3_set1_sibling_discs_guessed_idempotent_when_the_other_lists_none = None
    test_SET2_files_naming_the_disc_id_less_pressing_keep_it = None
    test_SET2_files_naming_a_non_carrier_among_several_carriers_keep_it = None

    def test_TAG3_SET2_proven_index_pick_over_the_files_release_writes_its_release_id(self):
        import executor
        import tagio
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1}, other=OTHER_DISC_ID)
        _named(top, g1)
        eng, props = self.props([box.box_release(g) for g in (g1, g2)])
        p = props[0]
        self.assertEqual((p.release_id, pl.pressing_tier_of(p)), (g2, "proven"), p.notes)
        self.assertEqual(p.release_proven_over, ["musicbrainz_albumid"])
        self.assertTrue(any("TAG-3" in n for n in p.notes), p.notes)
        executor.Executor(pl.build(props, eng.profile)).run()
        for f in sorted(top.glob("*.flac")):
            self.assertEqual(tagio.read(str(f)).get("musicbrainz_albumid"), [g2], f)

    def test_TAG3_SET2_files_discogs_id_is_named_with_it(self):
        from mutagen.flac import FLAC
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1}, other=OTHER_DISC_ID)
        _named(top, g1)
        for f in sorted(top.glob("*.flac")):
            x = FLAC(f)
            x["DISCOGS_RELEASE_ID"] = "7777"
            x.save()
        _eng, props = self.props([box.box_release(g) for g in (g1, g2)])
        self.assertEqual(props[0].release_proven_over, ["discogs_release_id", "musicbrainz_albumid"])

    def test_TAG3_SET1_sibling_discs_proven_over_the_files_release(self):
        tops = [self.cd_disc(self.lib / "Stuff" / f"GatheredDisc{k + 1}", k) for k in (0, 1)]
        g1, g2 = self.pressings({k: self.disc_id(t) for k, t in enumerate(tops)}, 2, {1}, other=OTHER_DISC_ID,
                                media=box.BOX8[:4])
        for t in tops:
            _named(t, g1)
        _eng, props = self.props([box.box_release(g, media=box.BOX8[:4]) for g in (g1, g2)])
        self.assertEqual([(p.release_id, p.release_proven_over) for p in props], [(g2, ["musicbrainz_albumid"])],
                         [p.notes for p in props])

    def test_TAG3_SET2_a_pick_the_files_name_is_no_override(self):
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.pressings(self.disc_id(top), 2, {1}, other=OTHER_DISC_ID)
        _named(top, g2)
        _eng, props = self.props([box.box_release(g) for g in (g1, g2)])
        self.assertEqual(props[0].release_id, g2)
        self.assertEqual(props[0].release_proven_over, [])


if __name__ == "__main__":
    unittest.main()
