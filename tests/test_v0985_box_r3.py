# 0.9.85 (2026-12-11), third review of the box-set engine change (decisions 55-60). Synthetic: the Great
# Sessions fixtures of tests/test_v0985_great_sessions.py (four tracks a disc, their EAC logs, a tiny
# release index, MusicBrainz searches and disc ID look-ups busy or answered, Discogs mocked); a second and third
# plan run over what the first wrote, through the real executor (TagMender's own job history).
#   SET-1/IDX-1/TAG-3  a lengths-only pick TagMender wrote is taken back by the album-only plan; its mark stays
#                      while its release ID stays; never read as "the release your files name" (finding 1)
#   OUT-4              MusicBrainz busy for a rip-log disc ID holds IDX-1's pick by lengths too (finding 2)
#   SET-1/TAG-2        a release your files name (another tagger's ID) is kept, not demoted (finding 3)
#   SET-0/MED-17       a folder numbered as the release's medium position is that disc (finding 4)
#   SET-3              the single-CD refusal needs every disc proven its own CD and nothing for the set (finding 5)
#   (G)                no "nothing of your copy proves" where the files name it or disc IDs went unchecked
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v0985_great_sessions as gs  # noqa: E402  (isolates XDG dirs first, through test_engine)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402
import engine  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import release_index as ri  # noqa: E402
import tagio  # noqa: E402

PRESSING = gs.PRESSING
# (what a pick writes of its pressing, as the plan's TAG-3 takes it back)
OWN = ("musicbrainz_albumid", "musicbrainz_trackid", "label", "catalognumber", "barcode", "releasecountry", "asin")
NOTHING_PROVES = "nothing of your copy"


@contextmanager
def as_0940():
    """0.9.40's write: a release found by lengths alone written in full, its pressing inferred (the test hook
    TAGMENDER_TESTS_UNPROVEN_EXACT keeps that behaviour for fixtures)."""
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"
    try:
        yield
    finally:
        os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def write_index(tmp, d):
    dump = Path(tmp) / "dump.tar.bz2"
    d.write(dump)
    ri.default_index_path().unlink(missing_ok=True)
    ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")


def enigma_folder(lib):
    """One folder "Enigma" holding discs 2 and 3 of the case, told apart by their disc numbers (IDX-1)."""
    d = lib / gs.ARTIST / "Enigma"
    for k in (2, 3):
        for i, sec in enumerate(gs.secs(k)):
            gs.flac(d, f"{k - 1}-{i + 1:02d}.flac", sec, freq=300 + 90 * k + 10 * i, title=f"T{k}{i}",
                    album="Enigma", albumartist=gs.ARTIST, artist=gs.ARTIST, track=str(i + 1), disc=str(k - 1))
    return d


def tag(files, **fields):
    from mutagen.flac import FLAC
    for f in files:
        a = FLAC(f)
        for k, v in fields.items():
            a[k] = v
        a.save()


class _Runs(gs.GreatSessionsBase):
    def setUp(self):
        super().setUp()
        ma._OWN_JOBS.clear()
        ma._OWN_INDEX[:] = [None, {}]

    def tearDown(self):
        ma._OWN_JOBS.clear()
        ma._OWN_INDEX[:] = [None, {}]
        super().tearDown()

    def props(self, http):
        return [p for p in self.engine(http).proposals(self.lib) if p.files]

    def apply(self, http):
        """One plan of the library, applied by the executor (a job of TagMender's, in its history)."""
        import executor
        plan = self.engine(http).plan(self.lib)
        res = executor.Executor(plan).run()
        self.assertTrue(all(r["status"] in ("done", "unchanged") for r in res["albums"]), res["albums"])
        return plan

    def changes(self, http):
        plan = self.engine(http).plan(self.lib)
        return {k for a in plan["albums"] for fe in a["files"] for k in fe.get("changes") or {}}

    def own(self, f):
        t = tagio.read(str(f))
        return {k: t.get(k) for k in OWN if t.get(k)}

    def mark(self, f):
        return (tagio.read(str(f)).get("tagmender_pressing") or [""])[0]


class SET1_IDX1_TAG3_OwnLengthsPick(_Runs):
    """SET-1 / IDX-1 / TAG-3 (PRF-1; third review, finding 1): the release TagMender's own earlier job wrote
    from lengths alone (0.9.40: TAGMENDER_PRESSING=inferred) is taken back by the album-only plan - its release
    ID, label, catalogue number, country, barcode, ASIN as before that job (removed when empty), never a value
    you wrote since - and is never read as "the release your files name": a second and third plan change nothing."""

    def three_runs(self, http, files, edited=()):
        # (run 1: album only, TagMender's own guess taken back - your own edit kept)
        p = self.props(http)
        got = [w for w in self.written(p) if w[1] == "identified"]
        self.assertEqual([w[2:] for w in got], [("album_only", "", set())], self.written(p))
        self.assertTrue(any("TAG-3" in n and "taken back" in n for q in p for n in q.notes or ()),
                        [q.notes for q in p])
        self.apply(http)
        for f in files:
            want = {"label": ["Blue Note"]} if f in edited else {}
            self.assertEqual(self.own(f), want, f)
            self.assertEqual(self.mark(f), "original", f)
        self.assertEqual(engine._files_named(files), set())
        # (runs 2 and 3: nothing to do)
        for run in (2, 3):
            p = self.props(http)
            self.assertEqual([w[2:] for w in self.written(p) if w[1] == "identified"], [("album_only", "", set())],
                             (run, self.written(p)))
            self.assertEqual(self.changes(http), set(), run)

    def test_SET1_TAG3_tagmenders_own_lengths_pick_is_taken_back_and_never_named_again(self):
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False)

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        with as_0940():
            self.apply(http())
        files = sorted(top.rglob("*.flac"))
        self.assertEqual({k: v for k, v in self.own(files[0]).items() if k != "musicbrainz_trackid"},
                         {"musicbrainz_albumid": [gids["enigma"]], "label": ["Birdland"], "catalognumber": ["BLJ 205"],
                          "barcode": ["8012345678901"], "releasecountry": ["IT"], "asin": ["B0000ENIGMA"]})
        self.assertEqual(self.mark(files[0]), "inferred")
        # (your own label on Vol.2's files, after that job: yours, never taken back)
        vol2 = sorted((top / gs.VOLS[3]).glob("*.flac"))
        tag(vol2, label="Blue Note")
        self.three_runs(http(), files, edited=vol2)

    def test_IDX1_TAG3_tagmenders_own_closest_pick_is_taken_back_and_never_named_again(self):
        # (one folder, its discs by their disc numbers: IDX-1; two pressings alike - 0.9.40 wrote the closest,
        # marked Partial "pressing guessed" and inferred)
        d = enigma_folder(self.lib)
        gids = gs.build(self.tmp, singles=False, twins=2)

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        with as_0940():
            self.apply(http())
        files = sorted(d.glob("*.flac"))
        self.assertEqual(self.own(files[0]).get("musicbrainz_albumid"), [gids["enigma"]])
        self.assertEqual(self.mark(files[0]), "inferred")
        self.three_runs(http(), files)

    def test_IDX1_PRF1_an_own_guess_no_job_history_shows_keeps_its_mark(self):
        # (0.9.40's write not in TagMender's job history - pruned, another computer: nothing is taken back, and
        # the mark stays "inferred" while its release ID stays, so no later plan reads it as yours)
        d = enigma_folder(self.lib)
        gids = gs.build(self.tmp, singles=False)
        files = sorted(d.glob("*.flac"))
        tag(files, musicbrainz_albumid=gids["enigma"], tagmender_pressing="inferred", label="Birdland")

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        for run in (1, 2, 3):
            p = self.props(http())
            self.assertEqual([w[2:] for w in self.written(p) if w[1] == "identified"], [("album_only", "", set())],
                             (run, self.written(p)))
            self.apply(http())
            self.assertEqual(self.mark(files[0]), "inferred", run)
            self.assertEqual(self.own(files[0]), {"musicbrainz_albumid": [gids["enigma"]], "label": ["Birdland"]})
            self.assertEqual(engine._files_named(files), set(), run)
        self.assertEqual(self.changes(http()), set())

    def test_SET1_PRF1_an_own_guess_no_job_history_shows_keeps_its_mark(self):
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False)
        files = sorted(top.rglob("*.flac"))
        gs.SET1_TagMendersOwnInferredPick.tag_as_0940(self, top, gids["enigma"], gs.VOLS)

        def http():
            return gs.BusyMB(mb=self.releases(gids), discids={})
        for run in (1, 2, 3):
            self.apply(http())
            self.assertEqual(self.mark(files[0]), "inferred", run)
            self.assertEqual(engine._files_named(files), set(), run)
        p = self.props(http())
        self.assertEqual([w[2:] for w in self.written(p) if w[1] == "identified"], [("album_only", "", set())])
        self.assertEqual(self.changes(http()), set())


class SET1_IDX1_TAG2_FilesNameTheRelease(_Runs):
    """SET-1 / IDX-1 (TAG-2, decision 56's "the pick your files' own release ID names"; third review, finding 3):
    a release another tagger's ID in your files names, found by the discs' lengths, is kept as your files name
    it - not demoted to album only; the one release their lengths fit written in full, the closest of several
    pressings alike written in full as a guess (another tagger's ID is a lead, never proof: review 2026-12-09) -
    and a second plan reads it as yours again (TagMender's guess mark on your own ID: its job history), the
    notes saying so, never "nothing of your copy proves"."""

    def picard(self, files, gid):
        tag(files, musicbrainz_albumid=gid, album="Enigma", label="Birdland", catalognumber="BLJ 205",
            releasecountry="IT", barcode="8012345678901")

    def kept(self, http, gid, where, guessed):
        for run in (1, 2):
            p = self.props(http)
            got = [w for w in self.written(p) if w[1] == "identified"]
            self.assertEqual(len(got), 1, self.written(p))
            self.assertEqual((got[0][0], got[0][2], got[0][3]), (where, "exact", gid), (run, [q.notes for q in p]))
            self.assertIn("musicbrainz_albumid", got[0][4])
            notes = [n for q in p for n in q.notes or ()]
            self.assertFalse([n for n in notes if NOTHING_PROVES in n], notes)
            self.assertTrue(any("your files" in n and "TAG-2" in n for n in notes), notes)
            self.assertEqual([q.guessed_pick for q in p if q.status == "identified"], [guessed], notes)
            if run == 1:
                self.apply(http)
        self.assertEqual(self.changes(http), set())

    def test_SET1_TAG2_the_one_release_your_files_name_is_kept(self):
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False)
        self.picard(sorted(top.rglob("*.flac")), gids["enigma"])
        self.kept(gs.BusyMB(mb=self.releases(gids), discids={}), gids["enigma"], (gs.VOLS[2], gs.VOLS[3]), False)

    def test_SET1_TAG2_the_closest_of_pressings_alike_your_files_name_is_kept_a_guess(self):
        top = self.great_sessions(logs=(), names=gs.VOLS, only=(2, 3))
        gids = gs.build(self.tmp, singles=False, twins=2)
        self.picard(sorted(top.rglob("*.flac")), gids["enigma"])
        self.kept(gs.BusyMB(mb=self.releases(gids), discids={}), gids["enigma"], (gs.VOLS[2], gs.VOLS[3]), True)

    def test_IDX1_TAG2_the_closest_of_pressings_alike_your_files_name_stays_plan_after_plan(self):
        # (before: the first plan wrote it a guess, marked Partial "pressing guessed"; the second read that mark
        # as TagMender's own guess and demoted it to album only; the third wrote it again ...)
        d = enigma_folder(self.lib)
        gids = gs.build(self.tmp, singles=False, twins=2)
        self.picard(sorted(d.glob("*.flac")), gids["enigma"])
        self.kept(gs.BusyMB(mb=self.releases(gids), discids={}), gids["enigma"], ("Enigma",), True)


class OUT4_IDX1_DiscIdsUnchecked(gs.GreatSessionsBase):
    """OUT-4 at IDX-1 (third review, finding 2): disc folders named as the release's discs ("CD1 - Vol.1",
    "CD2 - Vol.2": one album, IDX-1 decides) whose rip-log disc IDs the local index does not know, MusicBrainz
    busy for them: no pick by lengths - the album stays as its own look-up left it, its notes saying the disc
    IDs could not be checked, never "nothing of your copy proves"."""

    NAMES = {2: "CD1 - Vol.1", 3: "CD2 - Vol.2"}

    def run_case(self, discids):
        self.great_sessions(names=self.NAMES, only=(2, 3))
        gids = gs.build(self.tmp, singles=False)
        http = gs.BusyMB(mb=self.releases(gids), discids=discids)
        eng = self.engine(http)
        self.assertEqual([g.set_shape for g in eng.albums_in(self.lib)], [""])     # (one album: IDX-1's)
        return gids, http, [p for p in eng.proposals(self.lib) if p.files]

    def test_OUT4_IDX1_musicbrainz_busy_for_a_rip_log_disc_id_holds_the_pick_by_lengths(self):
        gids, http, props = self.run_case(None)
        self.assertFalse([w for w in self.written(props) if w[1] == "identified"], self.written(props))
        notes = [n for p in props for n in p.notes or ()]
        self.assertTrue(any("(OUT-4)" in n and "disc ID" in n and "could not be checked" in n for n in notes), notes)
        self.assertFalse([n for n in notes if NOTHING_PROVES in n], notes)
        self.assertTrue(any("/ws/2/discid/" + gs.disc_id(2) in u for _h, u in http.calls))

    def test_OUT4_IDX1_musicbrainz_knowing_none_of_them_keeps_the_pick_album_only(self):
        _gids, _http, props = self.run_case({})
        self.assertEqual(self.written(props), [((self.NAMES[2], self.NAMES[3]), "identified", "album_only", "", set())])

    def test_SET3_IDX1_musicbrainz_puts_a_rip_log_disc_id_on_other_releases(self):
        on = {gs.disc_id(k): [(f"mb-single-{k}", 1, 1)] for k in (2, 3)}
        gids, _http, props = self.run_case(on)
        self.assertFalse([w for w in self.written(props) if w[3] == gids["enigma"] or
                          (w[1] == "identified" and len(w[0]) == 2)], self.written(props))


class SET0_MED17_MediumPositions(gs.GreatSessionsBase):
    """SET-0 (third review, finding 4): TagMender writes DISCNUMBER = the medium's position (MED-17) and names
    "Disc NN" from it, so a folder numbered as its release's medium position is that disc - a 1 DVD + 2 CD
    release's CDs in "Disc 02", "Disc 03" - as one numbered among the audio discs is; a folder numbered as a
    later disc than either ("CD2 - Vol.1" as a release's disc 1) is still another set's."""

    @staticmethod
    def dvd_first():
        return {"mapping": {0: 2, 1: 3}, "audio_positions": [2, 3]}

    def test_SET0_MED17_a_folder_numbered_as_its_medium_position_is_that_disc(self):
        h = self.dvd_first()
        for names in (("Disc 02", "Disc 03"), ("Disc 01", "Disc 02"), ("CD1", "CD2")):
            self.assertEqual(engine._numbered_against([(Path("/x/A") / n, []) for n in names], h), "", names)
        enigma = {"mapping": {0: 1, 1: 2}, "audio_positions": [1, 2]}
        self.assertTrue(engine._numbered_against([(Path("/x/A/CD2 - Vol.1"), []), (Path("/x/A/CD3 - Vol.2"), [])],
                                                 enigma))
        self.assertTrue(engine._numbered_against([(Path("/x/A/Disc 04"), []), (Path("/x/A/Disc 05"), [])], h))

    def deluxe(self, names):
        self.great_sessions(logs=(), names=names, only=(2, 3))
        d = FakeDump(seed=11)
        gid = d.add_release("Enigma", [{"lengths": [100_000, 200_000, 300_000], "fmt": 3}] +
                            [{"lengths": gs.index_ms(k)} for k in (2, 3)])[1]
        write_index(self.tmp, d)
        rel = t10.release(gid, "Enigma", ["Video", gs.DISCS[2][2], gs.DISCS[3][2]], artist=gs.ARTIST,
                          lens={0: [100_000, 200_000, 300_000], 1: gs.index_ms(2), 2: gs.index_ms(3)})
        rel["media"][0]["format"] = "DVD-Video"
        return rel

    def test_SET0_MED17_a_dvd_first_set_in_disc_02_and_disc_03_is_joined_album_only(self):
        rel = self.deluxe({2: "Disc 02", 3: "Disc 03"})
        props = [p for p in self.engine(gs.BusyMB(mb=[rel], discids={})).proposals(self.lib) if p.files]
        self.assertEqual(self.written(props), [(("Disc 02", "Disc 03"), "identified", "album_only", "", set())])
        self.assertEqual(gs.discs_of(props[0]), {"Disc 02": {"2"}, "Disc 03": {"3"}})

    def test_SET0_MED17_folders_renamed_by_their_written_disc_numbers_plan_alike(self):
        import executor
        rel = self.deluxe({2: "Disc 01", 3: "Disc 02"})

        def plan():
            return self.engine(gs.BusyMB(mb=[rel], discids={})).plan(self.lib)
        executor.Executor(plan()).run()
        top = self.lib / gs.ARTIST / gs.SET
        (top / "Disc 02").rename(top / "Disc 03")         # (as TagMender's naming files them: "Disc NN" = MED-17's)
        (top / "Disc 01").rename(top / "Disc 02")
        props = [p for p in self.engine(gs.BusyMB(mb=[rel], discids={})).proposals(self.lib) if p.files]
        self.assertEqual(self.written(props), [(("Disc 02", "Disc 03"), "identified", "album_only", "", set())])
        self.assertEqual({k for a in plan()["albums"] for fe in a["files"] for k in fe.get("changes") or {}}, set())


class SET3_OneDiscReleases(gs.GreatSessionsBase):
    """SET-3 (third review, finding 5): the refusal of a release of SET_DISCID_OWN_MAX audio discs or fewer for
    a disc whose rip-log disc ID is on a one-disc release holds only when EVERY disc it holds is so proven its
    own CD and the folder holding them does not name the release: a deluxe whose CD 1 is the album's CD (its
    CD 2 no single's) and the box of the single CDs named as its folder are joined (album only); two albums
    each proven its own CD are not joined as another release's discs by their lengths (test_v0985_great_sessions'
    test_SET3_disc_ids_of_single_cds_refuse_a_join_by_lengths, its second layout)."""

    def test_SET3_a_deluxe_whose_first_cd_is_the_albums_own_is_joined_album_only(self):
        self.great_sessions(names={2: "CD1", 3: "CD2"}, only=(2, 3))
        d = FakeDump(seed=12)
        single = d.add_release(gs.DISCS[2][1], [{"lengths": gs.index_ms(2), "discid": gs.disc_id(2)}])[1]
        deluxe = d.add_release("Enigma", [{"lengths": gs.index_ms(k)} for k in (2, 3)])[1]
        write_index(self.tmp, d)
        rels = [gs.mb_rel(deluxe, "Enigma", (2, 3)), gs.mb_rel(single, gs.DISCS[2][1], (2,), barcode="724352011727")]
        props = [p for p in self.engine(gs.BusyMB(mb=rels, discids={gs.disc_id(2): [(single, 1, 1)]})).proposals(
            self.lib) if p.files]
        self.assertEqual(self.written(props), [(("CD1", "CD2"), "identified", "album_only", "", set())])
        self.assertEqual({t["album"][0] for t in props[0].targets}, {"Enigma"})

    def box(self, parent=None):
        top = self.great_sessions()
        if parent:
            top = top.rename(top.with_name(parent))
        d = FakeDump(seed=13)
        out = {}
        for k, name in ((1, "birth"), (2, "vol1"), (3, "vol2")):
            out[name] = d.add_release(gs.DISCS[k][1], [{"lengths": gs.index_ms(k), "discid": gs.disc_id(k)}])[1]
        out["box"] = d.add_release(gs.SET, [{"lengths": gs.index_ms(k)} for k in (1, 2, 3)])[1]
        write_index(self.tmp, d)
        rels = [gs.mb_rel(out[n], gs.DISCS[k][1], (k,), barcode=f"72435{k}0117{k}7")
                for n, k in (("birth", 1), ("vol1", 2), ("vol2", 3))] + [gs.mb_rel(out["box"], gs.SET, (1, 2, 3))]
        ans = {gs.disc_id(k): [(out[n], 1, 1)] for k, n in ((1, "birth"), (2, "vol1"), (3, "vol2"))}
        return out, [p for p in self.engine(gs.BusyMB(mb=rels, discids=ans)).proposals(self.lib) if p.files]

    def test_SET3_the_box_of_the_single_cds_named_as_its_folder_is_joined_album_only(self):
        _out, props = self.box()
        self.assertEqual(self.written(props), [(tuple(gs.DISCS[k][0] for k in (1, 2, 3)), "identified", "album_only",
                                                "", set())])
        self.assertEqual({t["album"][0] for t in props[0].targets}, {gs.SET})
        self.assertEqual(gs.discs_of(props[0]), {gs.DISCS[k][0]: {str(k)} for k in (1, 2, 3)})

    def test_SET3_the_same_box_under_a_folder_not_naming_it_stays_the_single_cds(self):
        # (every disc proven its own CD, nothing of the folders naming the box: each disc its single CD)
        out, props = self.box(parent="Miles Davis Collection")
        self.assertFalse([w for w in self.written(props) if w[3] == out["box"] or len(w[0]) > 1], self.written(props))
        self.assertFalse([p for p in props if gs.SET in {(t.get("album") or [""])[0] for t in p.targets or ()}])


if __name__ == "__main__":
    unittest.main()
