# WAT-1 (2026-12-06), amended the same day by WAT-2 (owner decision, docs/ARCHITECTURE_V2.md 3.6 /
# 6.5): the one-unit restriction is gone - any plan the move profile makes is applied (a drop's
# albums each into its own library folder; SET-0's plan-wide check still never splits a set). What
# stays is the whole-drop settle protection: a dropped top-level folder is not looked at until every
# file under it has settled (a disc settled beside another still being copied would be filed alone,
# splitting a box) - it is left for the next pass, unrecorded - and the drop is judged again right
# before the move. Synthetic audio (ffmpeg), mocked databases; no real album or artist.
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_watch_folders as twf  # noqa: E402
from test_version_folders import SetHttp  # noqa: E402
import engine  # noqa: E402
import tagio  # noqa: E402
import watcher  # noqa: E402

RID = "cccc0000-1111-4222-8333-944445555999"
TITLES = {1: ["Amber", "Basalt", "Cobalt"], 2: ["Dune", "Ember", "Flint"]}
LENS = {1: [10000, 20000, 30000], 2: [15000, 25000, 35000]}
BARCODE = "4011111000005"


def isrc(disc, i):
    return f"DEZZZ170{disc}{i:02d}"


def two_cd_release():
    media = [{"format": "CD", "position": n, "track-count": 3, "tracks": [
        {"id": f"t-{n}-{i}", "position": i + 1, "number": str(i + 1), "title": t, "length": ms,
         "recording": {"id": f"r-{t}", "title": t, "isrcs": [isrc(n, i)]}}
        for i, (t, ms) in enumerate(zip(TITLES[n], LENS[n]))]} for n in (1, 2)]
    return {"id": RID, "title": "Twin Set", "date": "2010-05-01", "country": "DE", "status": "Official",
            "barcode": BARCODE, "packaging": "",
            "release-group": {"id": "rg-twin", "primary-type": "Album", "secondary-types": [],
                              "first-release-date": "2010-05-01"},
            "text-representation": {"script": "Latn", "language": "eng"},
            "artist-credit": [{"name": "Band T", "joinphrase": "",
                               "artist": {"id": "bt", "name": "Band T", "sort-name": "Band T"}}],
            "label-info": [{"label": {"name": "Label T"}, "catalog-number": "LT 1"}],
            "relations": [], "media": media}


class Base(twf.DropBase):
    def setUp(self):
        super().setUp()
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)
        os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"      # (PRF-1: the fixtures' picks as exact)

    def tearDown(self):
        os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        super().tearDown()

    def tick(self, prof):
        return watcher.Watcher([prof], once=True).tick()


class WAT1_OneUnit(Base):
    def test_WAT1_a_dropped_single_album_is_filed(self):
        prof = self.profile()
        d = self.drop("Band X", "Album X")
        res = self.tick(prof)
        self.assertEqual(list(res.values()), ["done"], res)
        self.assertFalse(d.exists())                       # (moved whole)
        moved = self.audio_in(self.dest)
        self.assertEqual(len(moved), 3, moved)
        self.assertEqual(len({p.parent for p in moved}), 1)
        self.assertEqual(tagio.read(moved[0])["discogs_release_id"], ["908"])
        self.assertEqual(self.audio_in(self.inbox), [])

    def test_WAT1_loose_tracks_of_one_album_are_filed(self):
        prof = self.profile()
        d = self.drop("Band X", "Album X")
        for f in list(d.iterdir()):
            f.rename(self.inbox / f.name)
        d.rmdir()
        twf.settle(self.inbox)
        self.tick(prof)
        self.assertEqual(len(self.audio_in(self.dest)), 3)
        self.assertEqual(self.audio_in(self.inbox), [])

    def test_WAT2_a_drop_of_two_albums_is_filed_whole_once_settled(self):
        # (was: WAT1 "a drop whose plan would split it is tagged in place" - each album goes to its own folder)
        prof = self.profile()
        batch = self.inbox / "Batch"
        batch.mkdir()
        a = self.drop("Band X", "Album X", where=batch)
        b = self.drop("Band Y", "Album Y", where=batch)
        self.tick(prof)
        self.assertEqual(len(self.audio_in(self.dest)), 6)
        self.assertFalse(a.exists() or b.exists())

    def test_WAT2_a_disc_settled_beside_one_still_being_copied_waits_and_is_filed_whole_later(self):
        prof = self.profile()
        batch = self.inbox / "Batch"
        batch.mkdir()
        a = self.drop("Band X", "Album X", where=batch)
        b = self.drop("Band Y", "Album Y", where=batch)
        os.utime(b / "02.flac", None)                          # (the second still arriving)
        os.utime(batch, None)
        res = self.tick(prof)
        self.assertEqual(res, {}, res)                          # (not looked at: no record, no attempt)
        self.assertEqual(self.audio_in(self.dest), [])
        self.assertTrue(a.exists() and b.exists())
        self.assertFalse(tagio.read(self.audio_in(a)[0]).get("tagmender"))     # (nothing written)
        db = watcher._db()
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM processed").fetchone()[0], 0)
        finally:
            db.close()
        twf.settle(self.inbox)                                  # (the copy finished and settled)
        res = self.tick(prof)
        self.assertEqual(len(self.audio_in(self.dest)), 6, res)
        self.assertEqual(self.audio_in(self.inbox), [])

    def test_WAT2_a_drop_changed_during_the_pass_is_not_filed(self):
        prof = self.profile()
        d = self.drop("Band X", "Album X")
        real = watcher.planmod.build

        def build(*a, **kw):
            plan = real(*a, **kw)
            (d / "04.flac.part").write_bytes(b"")               # (a download starts while the pass runs)
            return plan
        with mock.patch.object(watcher.planmod, "build", build):
            res = self.tick(prof)
        self.assertEqual(res, {}, res)
        self.assertEqual(self.audio_in(self.dest), [])
        self.assertTrue(d.exists())
        self.assertEqual(len(self.audio_in(d)), 3)

    def test_WAT1_the_library_inside_the_watched_folder_is_still_left_alone(self):
        self.dest = self.inbox / "Library"
        self.dest.mkdir()
        prof = self.profile()
        lib_album = self.drop("Band Y", "Album Y", where=self.dest)
        before = {f: f.stat().st_mtime_ns for f in self.audio_in(lib_album)}
        self.tick(prof)
        self.assertEqual({f: f.stat().st_mtime_ns for f in self.audio_in(lib_album)}, before)
        self.assertTrue(lib_album.exists())

    def test_WAT1_a_copy_profile_is_unchanged(self):
        # (a copy profile never holds a drop: it never splits one - its originals stay)
        prof = self.profile(operation="copy")
        self.assertFalse(watcher.drop_guard(prof))
        self.assertIs(watcher.watch_profile(prof), prof)

    def test_WAT1_the_full_override_runs_the_profile_as_it_is(self):
        prof = self.profile()
        os.environ["TAGMENDER_WATCH_MAY_MOVE"] = "1"
        self.assertIs(watcher.watch_profile(prof), prof)
        self.assertFalse(watcher.drop_guard(prof))

    def test_WAT1_an_unresolved_album_is_never_moved_aside(self):
        prof = self.profile(unresolved={"action": "move", "move_to": str(self.tmp / "aside")})
        w = watcher.watch_profile(prof)
        self.assertEqual((w["operation"], w["unresolved"]["action"]), ("move", "mark"))


class WAT1_WholeDropSettled(unittest.TestCase):
    """Review 2026-12-06 (kept by WAT-2): the whole drop settled before filing (a disc settled beside
    one still being copied is not filed alone); each drop walked once a pass."""

    def setUp(self):
        import tempfile
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)
        self.root = Path(tempfile.mkdtemp(prefix="tm-wat1-"))
        self.unit = self.root / "Band T - Twin Set"
        self.files = []
        for d in ("CD1", "CD2"):
            (self.unit / d).mkdir(parents=True)
            for i in (1, 2):
                f = self.unit / d / f"0{i}.flac"
                f.write_bytes(b"x")
                self.files.append(f)
        self.age(self.unit, 3600)
        self.prof = {"watch": {"settle_minutes": 5}}

    def tearDown(self):
        import shutil
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def age(top, secs):
        old = time.time() - secs
        for p in sorted([top, *top.rglob("*")], key=lambda x: -len(x.parts)):
            os.utime(p, (old, old))

    def audio(self):
        return [Path(os.path.realpath(str(f))) for f in self.files]

    def test_WAT1_a_disc_still_being_copied_keeps_the_drop_unsettled(self):
        self.assertTrue(watcher.unit_settled(self.unit, self.audio(), self.prof))
        os.utime(self.unit / "CD2" / "02.flac", None)                 # (CD2 still arriving)
        self.assertFalse(watcher.unit_settled(self.unit, self.audio(), self.prof))
        self.age(self.unit, 3600)
        (self.unit / "CD2" / "03.flac.part").write_bytes(b"")           # (a download in progress)
        self.age(self.unit, 3600)
        self.assertFalse(watcher.unit_settled(self.unit, self.audio(), self.prof))

    def watcher_and_group(self, folder):
        w = watcher.Watcher.__new__(watcher.Watcher)
        w.log = mock.Mock()
        w._drop_walks = {}
        return w, mock.Mock(folder=folder, files=[])

    def mover(self, kind="move"):
        return watcher.pf.from_dict({"name": "p", "operation": kind, "destination": "/lib" if kind != "in_place" else "", "watch": {"settle_minutes": 5}})

    def test_WAT2_an_unsettled_drop_holds_the_album_of_a_settled_disc(self):
        w, g = self.watcher_and_group(self.unit / "CD1")
        self.assertFalse(w.drop_unsettled(self.root, self.mover(), g))
        os.utime(self.unit / "CD2" / "02.flac", None)                 # (CD2 still arriving)
        w._drop_walks = {}
        self.assertTrue(w.drop_unsettled(self.root, self.mover(), g))
        w.log.warning.assert_called()                                 # (the first hold is told, visibly)
        w._drop_walks = {}
        self.assertTrue(w.drop_unsettled(self.root, self.mover(), g))
        w.log.info.assert_called()                                    # (later passes: quietly)
        for kind in ("copy", "in_place"):                             # (never held: they never split a drop)
            self.assertFalse(w.drop_unsettled(self.root, self.mover(kind), g))

    def test_WAT2_a_drop_that_never_settles_is_held_one_day_at_most(self):
        # (review 2026-12-06: a stale partial download never holds a drop for ever)
        w, g = self.watcher_and_group(self.unit / "CD1")
        (self.unit / "CD2" / "04.flac.part").write_bytes(b"x")
        self.assertTrue(w.drop_unsettled(self.root, self.mover(), g))
        key = next(iter(w._held_since))
        w._held_since[key] -= watcher.DISC_WAIT_FOR
        w._drop_walks = {}
        self.assertFalse(w.drop_unsettled(self.root, self.mover(), g))
        self.assertTrue(any("not settled for" in str(c) for c in w.log.warning.call_args_list))

    def test_WAT2_the_drop_is_walked_again_right_before_the_move(self):
        w, g = self.watcher_and_group(self.unit / "CD1")
        self.assertFalse(w.drop_unsettled(self.root, self.mover(), g))        # (cached: settled)
        (self.unit / "CD2" / "03.flac").write_bytes(b"x")                     # (a file arrives in the pass)
        self.assertFalse(w.drop_unsettled(self.root, self.mover(), g))        # (the pass's answer, cached)
        self.assertTrue(w.drop_unsettled(self.root, self.mover(), g, fresh=True))

    def test_WAT2_loose_tracks_of_the_watched_folder_are_not_a_drop_to_hold(self):
        w, g = self.watcher_and_group(self.root)
        self.assertFalse(w.drop_unsettled(self.root, self.mover(), g))

    def test_WAT1_each_drop_is_walked_once_a_pass(self):
        walks = {}
        g = mock.Mock(folder=self.unit / "CD1", files=[])
        first = watcher.drop_unit(self.root, g, (), walks)
        with mock.patch.object(watcher.os, "walk") as walk:
            again = watcher.drop_unit(self.root, mock.Mock(folder=self.unit / "CD2", files=[]), (), walks)
            walk.assert_not_called()
        self.assertEqual(first, again)
        self.assertEqual(len(first[1]), 4)


class WAT1_Box(Base):
    """A dropped box folder whose plan is one album (its two disc folders one release): filed whole."""

    def setUp(self):
        super().setUp()
        self.http = SetHttp(mb=[two_cd_release()])

    def disc(self, top, n):
        top.mkdir(parents=True, exist_ok=True)
        for i, (t, ms) in enumerate(zip(TITLES[n], LENS[n])):
            meta = {"title": t, "album": "Twin Set", "albumartist": "Band T", "artist": "Band T",
                    "track": str(i + 1), "date": "2010-05-01", "BARCODE": BARCODE, "ISRC": isrc(n, i),
                    "DISCNUMBER": str(n)}
            args = sum((["-metadata", f"{k}={v}"] for k, v in meta.items()), [])
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={300 + 50 * i + 100 * n}:duration={ms / 1000}", "-ar", "44100",
                            *args, str(top / f"{i + 1:02d} {t}.flac"), "-y"], check=True)

    def test_WAT1_a_dropped_box_whose_plan_is_one_album_is_filed_whole(self):
        prof = self.profile(sources=[{"path": str(self.inbox), "watch": True, "recursive": True}],
                            providers={"web": {"enabled": False}, "discogs": {"enabled": False}},
                            naming={"preset": "tagmender", "template": ""})
        box = self.inbox / "Band T - Twin Set"
        self.disc(box / "CD1", 1)
        self.disc(box / "CD2", 2)
        old = time.time() - 3600
        for p in sorted(self.inbox.rglob("*"), key=lambda x: -len(x.parts)):
            os.utime(p, (old, old))
        http = self.http

        class E(engine.Engine):
            def __init__(s, p, **kw):
                kw.pop("http", None)
                super().__init__(p, http=http, **kw)
        with mock.patch.object(watcher.eng_mod, "Engine", E):
            self.tick(prof)
        moved = self.audio_in(self.dest)
        self.assertEqual(len(moved), 6, (moved, self.audio_in(self.inbox)))
        homes = {p.parent.parent if engine.is_disc_dir(p.parent) else p.parent for p in moved}
        self.assertEqual(len(homes), 1, moved)                       # (one album folder: the set whole)
        self.assertFalse(box.exists())
        self.assertEqual({(tagio.read(p).get("discnumber") or [""])[0] for p in moved}, {"1", "2"})


class WAT2_UnprovenSetPart(unittest.TestCase):
    """plan._unproven_set_part (review 2026-12-06): the watcher's file_tagged never files unasked an
    album not proven exactly that may be one disc of a set."""
    def setUp(self):
        import test_v0942_set0_plan_wide as w
        self.w = w
        self.case = w.PlanWide("test_SET0_disc_numbered_siblings_by_their_stem")
        self.case.setUp()

    def tearDown(self):
        self.case.tearDown()

    def test_WAT2_a_partial_disc_beside_its_siblings_in_a_set_folder_is_not_filed_unasked(self):
        import plan as pl
        d1, f1 = self.case.folder("Inbox", "2013 - The Box", "CD One")
        self.case.folder("Inbox", "2013 - The Box", "CD Two")
        p = self.w.prop(d1, f1, tier="album_only", album="The Box")
        self.assertTrue(pl._unproven_set_part(p))
        # (fewer discs than its release, wherever it is)
        d3, f3 = self.case.folder("Inbox", "Lone Disc")
        self.assertTrue(pl._unproven_set_part(self.w.prop(d3, f3, tier="album_only", total=3)))
        # (one album of an artist's folder beside the artist's other albums: filed)
        d4, f4 = self.case.folder("Inbox", "Band J", "2001 - First")
        self.case.folder("Inbox", "Band J", "2003 - Second")
        self.assertFalse(pl._unproven_set_part(self.w.prop(d4, f4, tier="album_only", album="First")))
        # (an album proven exactly: the SET-0 holds judge it)
        self.assertFalse(pl._unproven_set_part(self.w.prop(d1, f1, album="The Box")))


if __name__ == "__main__":
    unittest.main()
