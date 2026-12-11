# 0.9.85 (2026-12-11), fourth review of the box-set engine change (decisions 55-60). Synthetic: the Great
# Sessions fixtures of tests/test_v0985_great_sessions.py and a lone album with its EAC log (a tiny release
# index, MusicBrainz searches busy, its disc ID look-ups busy or answered, Discogs mocked); later plans run
# over what the first wrote, through the real executor (TagMender's own job history).
#   IDX-1/TAG-3   0.9.40's unmarked lengths-only pick (written "proven", no mark) is TagMender's own pick, not
#                 "the release your files name": taken back by the album-only plan (certainty 1)
#   REL-2/OUT-4   the rip-log disc IDs MusicBrainz answers for are weighed as the index's are (certainty 2)
#   SET-3         a self-titled release is not named by its artist's part of the folder's name (certainty 3)
#   TAG-3         your field policy keeping the release ID keeps TagMender's guess mark beside it (teeth 1)
#   TAG-2/PRF-1   a release only your files' own ID names is "inferred", never "proven" (teeth 2)
#   TAG-2         an ID you put in place of TagMender's guess is yours (teeth 3)
#   (teeth 4)     tests for the lines no test held (Gaps)
#   TAG-2         a search's pick TagMender wrote with no mark stays as before (only IDX-1's index pick is read so)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v0985_great_sessions as gs  # noqa: E402  (isolates XDG dirs first, through test_engine)
import test_v0985_box_r3 as r3  # noqa: E402
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_release_index import FakeDump  # noqa: E402
import engine  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402

NOTHING_PROVES = r3.NOTHING_PROVES
LONE = gs.LONE
LONE_DID = ma.mb_discid(ma._log_toc(gs.lone_log())[0])


class _Lone(r3._Runs):
    """A lone album ("Some Artist / Lone Album", ten tracks, its EAC log); the index holding N releases of its
    lengths, none listing a disc ID; each MusicBrainz release with its own label, catalogue number, barcode."""

    def lone(self, n=1):
        d = self.lib / "Some Artist" / "Lone Album"
        for i, s in enumerate(LONE):
            gs.flac(d, f"{i + 1:02d}.flac", s, freq=300 + 20 * i, title=f"Song {i}", album="Lone Album",
                    albumartist="Some Artist", artist="Some Artist", track=str(i + 1))
        (d / "rip.log").write_bytes(gs.lone_log().encode())
        dump = FakeDump(seed=7)
        gids, rels = [], []
        for j in range(n):
            gid = dump.add_release("Lone Album", [{"lengths": [s * 1000 for s in LONE]}],
                                   barcode=f"012345678901{j}", catno=f"LA-{j}")[1]
            rel = t10.release(gid, "Lone Album", ["Song"], barcode=f"012345678901{j}", artist="Some Artist",
                              lens={0: [s * 1000 for s in LONE]})
            rel["label-info"] = [{"label": {"name": f"Label{j}"}, "catalog-number": f"LA-{j}"}]
            rel["country"] = "GB"
            gids.append(gid)
            rels.append(rel)
        r3.write_index(self.tmp, dump)
        return d, gids, rels

    def identified(self, props):
        return [w for w in self.written(props) if w[1] == "identified"]

    def notes(self, props):
        return [n for p in props for n in p.notes or ()]


class IDX1_TAG3_UnmarkedOwnLengthsPick(_Lone):
    """IDX-1 / TAG-3 / PRF-1 (fourth review, certainty finding 1): 0.9.40 wrote the one release an album's
    lengths fit in full, its pressing tier "proven" by implication - no TAGMENDER_PRESSING mark, Resolved. Its
    job history shows TagMender wrote that release ID, and no clue of the copy decided it: it is TagMender's own
    pick, never "the release your files name" - the album-only plan takes it back (as before that job; a value
    you wrote since stays), and later plans change nothing."""

    def test_IDX1_TAG3_tagmenders_unmarked_lengths_pick_is_taken_back_not_kept_as_named(self):
        d, (gid,), rels = self.lone(1)

        def http():
            return gs.BusyMB(mb=rels, discids={})
        with r3.as_0940():
            self.apply(http())
        files = sorted(d.glob("*.flac"))
        self.assertEqual(self.own(files[0]), {"musicbrainz_albumid": [gid], "label": ["Label0"],
                                              "catalognumber": ["LA-0"], "barcode": ["0123456789010"],
                                              "releasecountry": ["GB"], "musicbrainz_trackid": self.own(files[0])["musicbrainz_trackid"]})
        self.assertEqual(self.mark(files[0]), "")                 # (0.9.40: "proven" by implication)
        self.assertEqual(tagio.read(str(files[0])).get("tagmender"), ["Resolved"])
        r3.tag(files[:3], label="My Label")                       # (yours, after that job)
        self.assertEqual(ma.tagmender_via([str(f) for f in files]), "index")   # (IDX-1's pick, its job's record)
        self.assertEqual(engine._files_named(files), set())
        p = self.props(http())
        self.assertEqual([w[2:] for w in self.identified(p)], [("album_only", "", set())], self.notes(p))
        self.assertFalse([n for n in self.notes(p) if "kept as your files name it" in n], self.notes(p))
        self.assertTrue(any("TAG-3" in n and "taken back" in n for n in self.notes(p)), self.notes(p))
        self.apply(http())
        for f in files:
            self.assertEqual(self.own(f), {"label": ["My Label"]} if f in files[:3] else {}, f)
            # (album only: TAGMENDER=Partial; no tier mark where the file held none - plan.Planner writes
            # "original" only over another tier)
            self.assertEqual((self.mark(f), tagio.read(str(f)).get("tagmender")), ("", ["Partial"]), f)
        for run in (2, 3):
            p = self.props(http())
            self.assertEqual([w[2:] for w in self.identified(p)], [("album_only", "", set())], (run, self.notes(p)))
            self.assertEqual(self.changes(http()), set(), run)

    def test_IDX1_TAG2_an_id_tagmender_wrote_where_you_chose_the_release_stays_yours(self):
        # (TagMender's job wrote it, but what decided it was you - "pressing chosen by you" - or a code of your
        # copy: still the release your files name)
        d, (gid,), rels = self.lone(1)
        with r3.as_0940():
            self.apply(gs.BusyMB(mb=rels, discids={}))
        files = sorted(d.glob("*.flac"))
        for said, named in (("pressing chosen by you", {gid}), ("pressing chosen by barcode (runner-up x)", {gid}),
                            ("pressing chosen by track lengths alone; runner-up x", set()),
                            ("pressing chosen by year (runner-up x)", set()), ("", set())):
            with mock.patch.object(ma, "tagmender_decided", return_value=said):
                self.assertEqual(engine._files_named(files), named, said)
        # (a search's pick TagMender wrote with no mark - its proof not recorded - stays as before: not IDX-1's)
        with mock.patch.object(ma, "tagmender_via", return_value=""):
            self.assertEqual(engine._files_named(files), {gid})


class REL2_OnlineDiscIds(_Lone):
    """REL-2 / OUT-4 / IDX-1 / SET-1 (fourth review, certainty finding 2): a rip-log disc ID the local index
    does not list is asked of MusicBrainz; what it answers is weighed as the index's own disc IDs are - the one
    holder carrying it proven, among pressings alike the one carrying it the pick (TOC-3: a guess while another
    lists no disc ID) - never thrown away, and the notes never say nothing of the copy proves the pressing."""

    def test_IDX1_REL2_the_one_holder_musicbrainz_puts_the_rip_logs_disc_id_on_is_proven(self):
        _d, (gid,), rels = self.lone(1)
        props = self.props(gs.BusyMB(mb=rels, discids={LONE_DID: [(gid, 1, 1)]}))
        self.assertEqual([w[2:4] for w in self.identified(props)], [("exact", gid)], self.notes(props))
        self.assertEqual(pl.pressing_tier_of(props[0]), "proven", self.notes(props))
        self.assertFalse([n for n in self.notes(props) if NOTHING_PROVES in n], self.notes(props))
        self.assertTrue(any(f"is on MusicBrainz release {gid} (asked of MusicBrainz now" in n
                            for n in self.notes(props)), self.notes(props))

    def test_IDX1_REL2_of_pressings_alike_the_one_carrying_the_disc_id_online_is_the_pick(self):
        _d, (a, b), rels = self.lone(2)
        props = self.props(gs.BusyMB(mb=rels, discids={LONE_DID: [(b, 1, 1)]}))
        got = self.identified(props)
        self.assertEqual([w[2:4] for w in got], [("exact", b)], self.notes(props))
        self.assertIn("label", got[0][4])
        self.assertFalse([n for n in self.notes(props) if NOTHING_PROVES in n], self.notes(props))
        self.assertTrue(any(f"your copy's disc ID is on {b} only" in n for n in self.notes(props)), self.notes(props))

    def test_IDX1_TAG2_your_files_naming_another_pressing_than_the_disc_id_is_on_is_said(self):
        d, (a, b), rels = self.lone(2)
        r3.tag(sorted(d.glob("*.flac")), musicbrainz_albumid=a)
        props = self.props(gs.BusyMB(mb=rels, discids={LONE_DID: [(b, 1, 1)]}))
        self.assertEqual([w[2:4] for w in self.identified(props)], [("exact", a)], self.notes(props))
        notes = self.notes(props)
        self.assertFalse([n for n in notes if NOTHING_PROVES in n or "no disc ID of your copy proving" in n], notes)
        self.assertTrue(any(f"your copy's disc ID is on {b}" in n and "TAG-2" in n for n in notes), notes)
        self.assertEqual(pl.pressing_tier_of(props[0]), "inferred")

    def set_case(self, twins, discids, tag_with=None):
        top = self.great_sessions(names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False, twins=twins)
        if tag_with:
            r3.tag(sorted(top.rglob("*.flac")), musicbrainz_albumid=gids[tag_with], album="Enigma")
        on = {gs.disc_id(k): [(gids[x], k - 1, 2) for x in discids] for k in (2, 3)}
        return gids, self.props(gs.BusyMB(mb=self.releases(gids), discids=on))

    def test_SET1_REL2_the_one_holder_carrying_both_disc_ids_online_is_proven(self):
        gids, props = self.set_case(1, ["enigma"])
        self.assertEqual([w[2:4] for w in self.identified(props)], [("exact", gids["enigma"])], self.notes(props))
        self.assertEqual(pl.pressing_tier_of(props[0]), "proven")
        self.assertFalse([n for n in self.notes(props) if NOTHING_PROVES in n], self.notes(props))
        self.assertTrue(any(f"is on MusicBrainz release {gids['enigma']} (asked of MusicBrainz now" in n
                            for n in self.notes(props)), self.notes(props))

    def test_SET1_REL2_of_pressings_alike_the_one_carrying_both_disc_ids_online_is_the_pick(self):
        gids, props = self.set_case(2, ["enigma2"])
        self.assertEqual([w[2:4] for w in self.identified(props)], [("exact", gids["enigma2"])], self.notes(props))
        self.assertFalse([n for n in self.notes(props) if NOTHING_PROVES in n], self.notes(props))

    def test_SET1_TAG2_files_naming_the_other_pressing_are_told_where_the_disc_ids_are(self):
        gids, props = self.set_case(2, ["enigma"], tag_with="enigma2")
        self.assertEqual([w[2:4] for w in self.identified(props)], [("exact", gids["enigma2"])], self.notes(props))
        notes = self.notes(props)
        self.assertFalse([n for n in notes if NOTHING_PROVES in n or "no disc ID of your copy proving" in n], notes)
        self.assertTrue(any(f"your copy's disc ID is on {gids['enigma']}" in n and "TAG-2" in n for n in notes), notes)
        self.assertEqual(pl.pressing_tier_of(props[0]), "inferred")


class SET3_SelfTitled(gs.GreatSessionsBase):
    """SET-3 (fourth review, certainty finding 3): two discs, each proven its own single CD by its rip-log disc
    ID, in "Miles Davis - Great Sessions": a 2-CD release titled "Miles Davis" holding both by their lengths is
    not named by that folder - its artist's part names the artist, not a self-titled release - and is refused;
    a folder naming it beside its artist ("Miles Davis - Miles Davis") still does."""

    def run_case(self, parent, title, names):
        top = self.great_sessions(names=names, only=(2, 3))
        top.rename(top.with_name(parent))
        d = FakeDump(seed=21)
        out = {}
        for k, n in ((2, "vol1"), (3, "vol2")):
            out[n] = d.add_release(gs.DISCS[k][1], [{"lengths": gs.index_ms(k), "discid": gs.disc_id(k)}])[1]
        out["reissue"] = d.add_release(title, [{"lengths": gs.index_ms(k)} for k in (2, 3)])[1]
        r3.write_index(self.tmp, d)
        rels = [gs.mb_rel(out["reissue"], title, (2, 3))] + [
            gs.mb_rel(out[n], gs.DISCS[k][1], (k,), barcode=f"72435{k}0117{k}7") for n, k in (("vol1", 2), ("vol2", 3))]
        ans = {gs.disc_id(k): [(out[n], 1, 1)] for k, n in ((2, "vol1"), (3, "vol2"))}
        props = [p for p in self.engine(gs.BusyMB(mb=rels, discids=ans)).proposals(self.lib) if p.files]
        return [w for w in self.written(props) if w[1] == "identified" and len(w[0]) > 1]

    def test_SET3_a_self_titled_release_is_not_named_by_the_artists_part_of_the_folder(self):
        for names in (gs.VOLS, {2: "CD1 - Vol.1", 3: "CD2 - Vol.2"}):
            self.tearDown()
            self.setUp()
            self.assertEqual(self.run_case("Miles Davis - Great Sessions", "Miles Davis", names), [], names)

    def test_SET3_a_folder_naming_the_self_titled_release_beside_its_artist_still_names_it(self):
        self.assertEqual([w[2] for w in self.run_case("Miles Davis - Miles Davis", "Miles Davis", gs.VOLS)],
                         ["album_only"])

    def index_h(self, title):
        d = FakeDump(seed=23)
        for k in (2, 3):
            d.add_release(gs.DISCS[k][1], [{"lengths": gs.index_ms(k), "discid": gs.disc_id(k)}])
        gid = d.add_release(title, [{"lengths": gs.index_ms(k)} for k in (2, 3)])[1]
        engine._INDEX_CONN.__dict__.clear()
        r3.write_index(self.tmp, d)
        conn = engine._index_conn()
        h = {"gid": gid, "mapping": {0: 1, 1: 2}, "audio_positions": [1, 2], "title": title, "artist": gs.ARTIST}
        ids = [gs.disc_id(2), gs.disc_id(3)]
        return conn, h, engine._disc_id_media(conn, None, ids), ids

    def test_SET3_an_artists_folder_never_names_a_self_titled_release(self):
        conn, h, media, ids = self.index_h(gs.ARTIST)
        lib = Path("/lib")
        self.assertTrue(engine._disc_ids_against(conn, h, media, ids, lib / gs.ARTIST))
        self.assertTrue(engine._disc_ids_against(conn, h, media, ids, lib / gs.ARTIST / "Miles Davis - Great Sessions"))
        self.assertEqual(engine._disc_ids_against(conn, h, media, ids, lib / gs.ARTIST / "Miles Davis - Miles Davis"),
                         "")
        # (an artist's folder - "Miles Davis - Collection" - names no release "Collection" either: DSC-10)
        conn, h, media, ids = self.index_h("Collection")
        self.assertTrue(engine._disc_ids_against(conn, h, media, ids, lib / gs.ARTIST / "Miles Davis - Collection"))

    def test_SET3_a_folder_naming_the_release_names_it(self):
        conn, h, media, ids = self.index_h("Enigma")
        self.assertEqual(engine._disc_ids_against(conn, h, media, ids, Path("/lib/Miles Davis/Enigma")), "")
        self.assertTrue(engine._disc_ids_against(conn, h, media, ids, Path("/lib/Miles Davis/Great Sessions")))


class TAG3_FieldPolicyKeepsTheId(r3._Runs):
    """TAG-3 / PRF-1 (fourth review, teeth finding 1): your field policy preserving or locking the release ID
    keeps TagMender's guessed ID in your files - so the mark beside it stays "inferred", never "original": no
    later plan reads it as the release your files name, and plan after plan changes nothing."""

    POLICY = None

    def engine(self, http, **prof):
        if self.POLICY:
            prof = dict(prof, field_policy={"default": "replace", "fields": self.POLICY})
        return super().engine(http, **prof)

    def three_runs(self, http, files):
        for run in (1, 2, 3):
            p = self.props(http())
            self.assertEqual([w[2:] for w in self.written(p) if w[1] == "identified"], [("album_only", "", set())],
                             (run, [q.notes for q in p]))
            self.apply(http())
            ma._OWN_JOBS.clear()
            ma._OWN_INDEX[:] = [None, {}]
            for f in (files[0], files[-1]):
                self.assertEqual({k for k in self.own(f) if k != "musicbrainz_trackid"}, {"musicbrainz_albumid"},
                                 (run, self.own(f)))
                self.assertEqual(self.mark(f), "inferred", run)
            self.assertEqual(engine._files_named(files), set(), run)
        self.assertEqual(self.changes(http()), set())

    def test_SET1_TAG3_a_locked_release_id_keeps_tagmenders_guess_mark(self):
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False)

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        with r3.as_0940():
            self.apply(http())
        self.POLICY = {"musicbrainz_albumid": "lock"}
        self.three_runs(http, sorted(top.rglob("*.flac")))

    def test_IDX1_TAG3_a_preserved_release_id_keeps_tagmenders_guess_mark(self):
        d = r3.enigma_folder(self.lib)
        gids = gs.build(self.tmp, singles=False, twins=2)

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        with r3.as_0940():
            self.apply(http())
        self.POLICY = {"musicbrainz_albumid": "preserve"}
        self.three_runs(http, sorted(d.glob("*.flac")))


class TAG2_FilesNamedInferred(_Lone):
    """TAG-2 / PRF-1 / TIR-1 (fourth review, teeth finding 2): a release only your files' own release ID
    (another tagger's) names, found by the discs' lengths, is kept in full as your files name it - its pressing
    "inferred" (Partial "pressing guessed"), never "proven": nothing of your copy proved it (another tagger's ID
    is a lead, never proof - review 2026-12-09; 5ae110c's SET-1, merge review 2026-12-08). Plan after plan it
    stays so: TagMender's job wrote the mark beside the ID it never wrote."""

    def stays_inferred(self, http, files, gid, where):
        for run in (1, 2, 3):
            p = self.props(http())
            got = self.identified(p)
            self.assertEqual([(w[0], w[2], w[3]) for w in got], [(where, "exact", gid)], (run, self.notes(p)))
            self.assertEqual(pl.pressing_tier_of(p[0]), "inferred", run)
            self.assertTrue(any("kept as your files name it" in n and "TAG-2" in n for n in self.notes(p)), run)
            if run > 1:
                self.assertEqual(self.changes(http()), set(), run)
            self.apply(http())
            ma._OWN_JOBS.clear()
            ma._OWN_INDEX[:] = [None, {}]
            self.assertEqual(self.mark(files[0]), "inferred", run)
            self.assertEqual(engine._files_named(files), {gid}, run)

    def test_SET1_TAG2_the_one_release_your_files_name_is_inferred_not_proven(self):
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False)
        files = sorted(top.rglob("*.flac"))
        r3.tag(files, musicbrainz_albumid=gids["enigma"], album="Enigma")
        self.stays_inferred(lambda: gs.BusyMB(mb=self.releases(gids), discids={}), files, gids["enigma"],
                            (gs.VOLS[2], gs.VOLS[3]))

    def test_IDX1_TAG2_the_one_release_your_files_name_is_inferred_not_proven(self):
        d, (gid,), rels = self.lone(1)
        files = sorted(d.glob("*.flac"))
        r3.tag(files, musicbrainz_albumid=gid)
        self.stays_inferred(lambda: gs.BusyMB(mb=rels, discids={}), files, gid, ("Lone Album",))


class TAG2_YourIdOverTagMendersGuess(r3._Runs):
    """TAG-2 (fourth review, teeth finding 3): after TagMender's job wrote its guess (0.9.40: the closest of two
    pressings alike, marked inferred), you put the other pressing's release ID in its place and left the mark:
    the job history shows TagMender never wrote that ID - it is yours, the release your files name, never
    TagMender's guess taken back."""

    def test_IDX1_TAG2_a_release_id_you_put_in_place_of_tagmenders_guess_is_yours(self):
        d = r3.enigma_folder(self.lib)
        gids = gs.build(self.tmp, singles=False, twins=2)

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        with r3.as_0940():
            self.apply(http())
        files = sorted(d.glob("*.flac"))
        self.assertEqual(self.own(files[0])["musicbrainz_albumid"], [gids["enigma"]])
        r3.tag(files, musicbrainz_albumid=gids["enigma2"])
        self.assertEqual(self.mark(files[0]), "inferred")
        self.assertEqual(engine._files_named(files), {gids["enigma2"]})
        p = self.props(http())
        self.assertEqual([w[2:4] for w in self.written(p) if w[1] == "identified"], [("exact", gids["enigma2"])])
        notes = [n for q in p for n in q.notes or ()]
        self.assertFalse([n for n in notes if "TagMender's earlier job wrote as its" in n], notes)
        self.apply(http())
        self.assertEqual(self.own(files[0])["musicbrainz_albumid"], [gids["enigma2"]])
        self.assertTrue(all(x.startswith(gids["enigma2"]) for x in self.own(files[0])["musicbrainz_trackid"]),
                        self.own(files[0]))
        self.assertEqual(self.changes(http()), set())


class Gaps(_Lone):
    """Fourth review, teeth finding 4: lines of 74a83c4 no test held."""

    def test_SET1_TAG2_the_closest_your_files_name_is_a_guess_below_the_filing_score_no_discogs_pressing(self):
        # (M10, M12: SET-1's named guess - its confidence under organize_min_confidence, never filed unasked,
        # and _forced told it is a guess, DGL-1: no Discogs pressing beside it)
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False, twins=2)
        r3.tag(sorted(top.rglob("*.flac")), musicbrainz_albumid=gids["enigma"], album="Enigma")
        seen, forced = [], engine.Engine._forced

        def spy(eng, *a, **kw):
            seen.append(kw.get("guessed"))
            return forced(eng, *a, **kw)
        with mock.patch.object(engine.Engine, "_forced", spy):
            eng = self.engine(gs.BusyMB(mb=self.releases(gids), discids={}))
            p = [q for q in eng.proposals(self.lib) if q.files]
        self.assertEqual([w[2:4] for w in self.identified(p)], [("exact", gids["enigma"])])
        self.assertLess(float(p[0].confidence), float(pl._threshold(eng.profile, "organize_min_confidence")))
        self.assertIn(True, seen)

    def test_IDX1_TAG2_the_closest_your_files_name_is_a_guess_below_the_filing_score(self):
        # (M11)
        d = r3.enigma_folder(self.lib)
        gids = gs.build(self.tmp, singles=False, twins=2)
        r3.tag(sorted(d.glob("*.flac")), musicbrainz_albumid=gids["enigma"])
        eng = self.engine(gs.BusyMB(mb=self.releases(gids), discids={}))
        p = [q for q in eng.proposals(self.lib) if q.files]
        self.assertEqual([w[2:4] for w in self.identified(p)], [("exact", gids["enigma"])])
        self.assertLess(float(p[0].confidence), float(pl._threshold(eng.profile, "organize_min_confidence")))

    def test_SET1_SET3_a_parent_folder_naming_the_release_joins_its_discs_proven_single_cds(self):
        # (M17: SET-1's own WHERE - "Vol.1" and "Vol.2", each its own album, joined at SET-1 under a folder
        # named as the 2-CD release; without it each stays its single CD)
        top = self.great_sessions(names=gs.VOLS, only=(2, 3))
        top = top.rename(top.with_name("Enigma"))
        d = FakeDump(seed=24)
        out = {}
        for k, n in ((2, "vol1"), (3, "vol2")):
            out[n] = d.add_release(gs.DISCS[k][1], [{"lengths": gs.index_ms(k), "discid": gs.disc_id(k)}])[1]
        out["enigma"] = d.add_release("Enigma", [{"lengths": gs.index_ms(k)} for k in (2, 3)])[1]
        r3.write_index(self.tmp, d)
        rels = [gs.mb_rel(out["enigma"], "Enigma", (2, 3))] + [
            gs.mb_rel(out[n], gs.DISCS[k][1], (k,), barcode=f"72435{k}0117{k}7") for n, k in (("vol1", 2), ("vol2", 3))]
        ans = {gs.disc_id(k): [(out[n], 1, 1)] for k, n in ((2, "vol1"), (3, "vol2"))}
        eng = self.engine(gs.BusyMB(mb=rels, discids=ans))
        self.assertEqual(sorted(g.set_shape for g in eng.albums_in(self.lib)), ["index", "index"])   # (SET-1's)
        props = [p for p in eng.proposals(self.lib) if p.files]
        self.assertEqual(self.written(props), [((gs.VOLS[2], gs.VOLS[3]), "identified", "album_only", "", set())])

    def test_IDX1_PRF1_tagmenders_own_guess_without_history_keeps_its_mark_album_wide(self):
        # (M14: the album-wide path, _content_album_wide - a track missing - over files holding TagMender's own
        # guessed release ID, no job history: its mark stays "inferred")
        import test_v0960_idx1_content_blocked as idx
        import test_v0961_wa_review_engine as wa
        folder = self.lib / "Stuff" / "Miles Davis - Nine Pieces"
        dump = FakeDump(seed=9)
        gid = dump.add_release("Nine Pieces", [{"lengths": [s * 1000 for s in wa.NINE]}])[1]
        r3.write_index(self.tmp, dump)
        for i, s in enumerate(list(wa.NINE[:4] + wa.NINE[5:])):
            gs.flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        r3.tag(sorted(folder.glob("*.flac")), musicbrainz_albumid=gid, tagmender_pressing="inferred")
        eng = self.engine(wa.NoSearchHttp(mb=[idx.mb(gid, "Nine Pieces", [wa.NINE])]))
        p = [q for q in eng.proposals(self.lib) if q.files][0]
        self.assertEqual((p.status, p.tier, p.release_id), ("identified", "album_only", ""), (p.reason, p.notes))
        self.assertTrue(any("album-wide" in n for n in p.notes or ()), p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "inferred", p.notes)

    def test_TAG2_PRF1_a_guess_mark_tagmender_did_not_leave_as_it_is_decides(self):
        # (M6: TagMender's job put "pressing guessed" beside your files' own ID; the reason changed since - a
        # later job outside the history: the mark decides again, TagMender's guess)
        d, (gid,), rels = self.lone(1)
        files = sorted(d.glob("*.flac"))
        r3.tag(files, musicbrainz_albumid=gid)
        self.apply(gs.BusyMB(mb=rels, discids={}))
        ma._OWN_JOBS.clear()
        ma._OWN_INDEX[:] = [None, {}]
        self.assertEqual(engine._files_named(files), {gid})
        r3.tag(files, tagmender_reason="pressing guessed: another (later)")
        self.assertEqual(engine._files_named(files), set())


if __name__ == "__main__":
    unittest.main()
