# WAT-1 (docs/ARCHITECTURE_V2.md 1d item 6, docs/MATCHING_RULES.md): the watcher files a dropped
# top-level folder into the library as ONE unit when its plan files every music file of the drop
# into one album folder (one album, or one joined set) - it cannot split a set; any other plan (two
# album folders, files left behind) is tagged in place, as WAT-0 did for every drop. The library
# inside the watched folder is still left alone; copy profiles and TAGMENDER_WATCH_MAY_MOVE=1 are
# unchanged. Synthetic audio (ffmpeg), mocked databases; no real album or artist.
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

    def test_WAT1_a_drop_whose_plan_would_split_it_is_tagged_in_place(self):
        # (one dropped folder holding two albums: two album folders - never filed part by part)
        prof = self.profile()
        batch = self.inbox / "Batch"
        batch.mkdir()
        a = self.drop("Band X", "Album X", where=batch)
        b = self.drop("Band Y", "Album Y", where=batch)
        self.tick(prof)
        self.assertEqual(self.audio_in(self.dest), [])
        self.assertTrue(a.exists() and b.exists())
        self.assertTrue(tagio.read(self.audio_in(a)[0]).get("tagmender"))      # (tagged where it is)
        self.assertTrue(tagio.read(self.audio_in(b)[0]).get("tagmender"))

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
        prof = self.profile(operation="copy")
        self.assertIsNone(watcher.filing_profile(prof, watcher.watch_profile(prof)))

    def test_WAT1_the_full_override_runs_the_profile_as_it_is(self):
        prof = self.profile()
        os.environ["TAGMENDER_WATCH_MAY_MOVE"] = "1"
        w = watcher.watch_profile(prof)
        self.assertIs(w, prof)
        self.assertIsNone(watcher.filing_profile(prof, w))

    def test_WAT1_an_unresolved_album_is_never_moved_aside(self):
        prof = self.profile(unresolved={"action": "move", "move_to": str(self.tmp / "aside")})
        f = watcher.filing_profile(prof, watcher.watch_profile(prof))
        self.assertEqual((f["operation"], f["unresolved"]["action"]), ("move", "mark"))


class WAT1_OneUnitRules(unittest.TestCase):
    """one_unit on plans written by hand: one album folder, every file of the drop, nothing else."""

    def entry(self, pairs, status="ready", **kw):
        return dict({"status": status, "files": [{"src": s, "dst": d, "op": "move"} for s, d in pairs]}, **kw)

    def test_one_album_folder_disc_folders_included(self):
        plan = {"albums": [self.entry([("/in/Box/CD1/1.flac", "/lib/A/Disc 01/1.flac"),
                                       ("/in/Box/CD2/1.flac", "/lib/A/Disc 02/1.flac")])]}
        self.assertEqual(watcher.one_unit(plan, ["/in/Box/CD1/1.flac", "/in/Box/CD2/1.flac"]), "/lib/A")

    def test_two_album_folders_split_it(self):
        plan = {"albums": [self.entry([("/in/Box/CD1/1.flac", "/lib/A/1.flac")]),
                           self.entry([("/in/Box/CD2/1.flac", "/lib/B/1.flac")])]}
        self.assertEqual(watcher.one_unit(plan, ["/in/Box/CD1/1.flac", "/in/Box/CD2/1.flac"]), "")

    def test_a_file_left_behind(self):
        plan = {"albums": [self.entry([("/in/Box/CD1/1.flac", "/lib/A/1.flac")])]}
        self.assertEqual(watcher.one_unit(plan, ["/in/Box/CD1/1.flac", "/in/Box/CD2/1.flac"]), "")

    def test_tagged_in_place_or_kept_with_its_set(self):
        plan = {"albums": [self.entry([("/in/Box/1.flac", "/in/Box/1.flac")])]}
        self.assertEqual(watcher.one_unit(plan, ["/in/Box/1.flac"]), "")
        plan = {"albums": [self.entry([("/in/Box/1.flac", "/lib/A/1.flac")], set_kept={"sibling": "x"})]}
        self.assertEqual(watcher.one_unit(plan, ["/in/Box/1.flac"]), "")
        plan = {"albums": [self.entry([("/in/Box/1.flac", "/lib/A/1.flac")], status="unresolved")]}
        self.assertEqual(watcher.one_unit(plan, ["/in/Box/1.flac"]), "")


class WAT1_WholeDropSettled(unittest.TestCase):
    """Review 2026-12-06: the whole drop settled before one-unit filing (a disc settled beside one still
    being copied is not filed alone); the trial plan built only when the album holds every file of the
    drop; each drop walked once a pass."""

    def setUp(self):
        import tempfile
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
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def age(top, secs):
        old = time.time() - secs
        for p in sorted([top, *top.rglob("*")], key=lambda x: -len(x.parts)):
            os.utime(p, (old, old))

    def audio(self):
        return [Path(os.path.realpath(str(f))) for f in self.files]

    def test_WAT1_a_disc_still_being_copied_keeps_the_drop_from_one_unit_filing(self):
        self.assertTrue(watcher.unit_settled(self.unit, self.audio(), self.prof))
        os.utime(self.unit / "CD2" / "02.flac", None)                 # (CD2 still arriving)
        self.assertFalse(watcher.unit_settled(self.unit, self.audio(), self.prof))
        self.age(self.unit, 3600)
        (self.unit / "CD2" / "03.flac.part").write_bytes(b"")           # (a download in progress)
        self.age(self.unit, 3600)
        self.assertFalse(watcher.unit_settled(self.unit, self.audio(), self.prof))

    def watcher_and_props(self, files):
        w = watcher.Watcher.__new__(watcher.Watcher)
        w.log = mock.Mock()
        w._drop_walks = {}
        p = mock.Mock(files=[str(f) for f in files], parts=[])
        g = mock.Mock(folder=self.unit / "CD1", files=[str(f) for f in files])
        return w, [p], g

    def test_WAT1_no_trial_plan_unless_the_album_holds_the_whole_drop(self):
        w, props, g = self.watcher_and_props(self.files[:2])                # (CD1 only)
        with mock.patch.object(watcher.planmod, "build") as build:
            self.assertIsNone(w._filed_whole(props, self.prof, self.root, g, (), "job"))
            build.assert_not_called()
        w, props, g = self.watcher_and_props(self.files)
        os.utime(self.unit / "CD2" / "02.flac", None)
        with mock.patch.object(watcher.planmod, "build") as build:
            self.assertIsNone(w._filed_whole(props, self.prof, self.root, g, (), "job"))
            build.assert_not_called()                                       # (not settled: no trial either)

    def test_WAT1_a_drop_changed_during_the_pass_is_judged_again_before_the_move(self):
        w, props, g = self.watcher_and_props(self.files)
        home = str(self.root / "lib" / "A")
        with mock.patch.object(watcher.planmod, "build", return_value={"albums": []}), \
                mock.patch.object(watcher, "one_unit", return_value=home):
            self.assertIsNotNone(w._filed_whole(props, self.prof, self.root, g, (), "job"))   # (cached: settled)
            new = self.unit / "CD2" / "03.flac"
            new.write_bytes(b"x")                                            # (a file arrives in the pass)
            self.assertIsNone(w._filed_whole(props, self.prof, self.root, g, (), "job"))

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


if __name__ == "__main__":
    unittest.main()
