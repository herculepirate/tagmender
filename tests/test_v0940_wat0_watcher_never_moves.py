# WAT-0 (2026-12-06, amended the same day by WAT-2: owner decision, docs/ARCHITECTURE_V2.md 3.6 / 6.5):
# the watcher runs a "move" profile as a move profile - what the engine gave tags is moved into the
# library, a drop's albums each into its own folder (SET-0's plan-wide check still never splits a
# set) - and an Unresolved album is marked where it is, never moved aside; a "copy" profile stays a
# copy (its originals are never touched); a library inside the watched folder is left alone;
# TAGMENDER_WATCH_MAY_MOVE=1 runs the profile exactly as written. Found 2026-12-06: a watcher job
# split two box sets in the library, unattended. Synthetic data only.
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import profiles as pf  # noqa: E402
import tagio  # noqa: E402
import watcher  # noqa: E402


def prof(**kw):
    d = {"name": "p", "operation": "move", "unresolved": {"action": "move", "move_to": "/x"}}
    d.update(kw)
    return pf.Profile(d)


class WAT0(unittest.TestCase):
    def setUp(self):
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)

    def tearDown(self):
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        else:
            os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)

    def test_WAT2_a_move_profile_stays_a_move_profile_its_unresolved_albums_are_marked(self):
        p = prof()
        w = watcher.watch_profile(p)
        self.assertEqual((w["operation"], w["unresolved"]["action"]), ("move", "mark"))
        self.assertEqual((p["operation"], p["unresolved"]["action"]), ("move", "move"))   # (yours unchanged)
        self.assertEqual(w.name, "p")

    def test_WAT2_a_move_profile_that_does_not_move_unresolved_albums_is_as_written(self):
        p = prof(unresolved={"action": "mark"})
        self.assertIs(watcher.watch_profile(p), p)

    def test_WAT0_a_copy_profile_stays_a_copy(self):
        p = prof(operation="copy", unresolved={"action": "leave"})
        w = watcher.watch_profile(p)
        self.assertEqual(w["operation"], "copy")
        self.assertIs(w, p)

    def test_WAT0_lifted_only_on_purpose(self):
        # (the override: the profile exactly as written - its unresolved albums too)
        os.environ["TAGMENDER_WATCH_MAY_MOVE"] = "1"
        p = prof()
        w = watcher.watch_profile(p)
        self.assertIs(w, p)
        self.assertEqual(w["unresolved"]["action"], "move")

    def test_WAT2_only_a_move_profile_holds_a_drop_until_it_has_settled(self):
        self.assertTrue(watcher.drop_guard(prof()))
        self.assertFalse(watcher.drop_guard(prof(operation="copy")))
        self.assertFalse(watcher.drop_guard(prof(operation="in_place")))
        os.environ["TAGMENDER_WATCH_MAY_MOVE"] = "1"
        self.assertFalse(watcher.drop_guard(prof()))


import test_watch_folders as twf  # noqa: E402


class WAT0Watcher(twf.DropBase):
    """WAT-2 end to end: a move profile's watcher pass files what it identified, marks what it did
    not identify where it is, and leaves the library inside the watched folder alone."""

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

    def test_WAT2_a_ready_album_is_moved_into_the_library(self):
        # (was: WAT0 "a drop that is not one unit is tagged where it is" - a ready album is filed now)
        prof = self.profile()
        d = self.drop("Band X", "Album X")
        res = self.tick(prof)
        self.assertEqual(list(res.values()), ["done"], res)
        self.assertFalse(d.exists())
        self.assertEqual(len(self.audio_in(self.dest)), 3)
        self.assertEqual(self.audio_in(self.inbox), [])

    def test_WAT2_a_drop_of_two_albums_files_each_into_its_own_folder(self):
        prof = self.profile()
        batch = self.inbox / "Batch"
        batch.mkdir()
        self.drop("Band X", "Album X", where=batch)
        self.drop("Band Y", "Album Y", where=batch)
        self.tick(prof)
        moved = self.audio_in(self.dest)
        self.assertEqual(len(moved), 6, (moved, self.audio_in(self.inbox)))
        self.assertEqual(len({p.parent for p in moved}), 2)
        self.assertEqual(self.audio_in(self.inbox), [])

    def test_WAT2_an_unresolved_album_stays_where_it_is_marked(self):
        odd = self.tmp / "odd"
        odd.mkdir()
        prof = self.profile(unresolved={"action": "move", "move_to": str(odd)})
        d = self.drop("Nobody", "Nothing Known")
        res = self.tick(prof)
        self.assertEqual(list(res.values()), ["unresolved"], res)
        self.assertTrue(d.exists())                         # (never moved aside)
        self.assertEqual(list(odd.iterdir()), [])
        self.assertEqual(self.audio_in(self.dest), [])
        self.assertEqual(tagio.read(self.audio_in(d)[0]).get("tagmender"), ["Unresolved"])   # (marked)

    def test_WAT2_a_ready_album_beside_an_unresolved_one_is_moved_alone(self):
        prof = self.profile()
        ok = self.drop("Band X", "Album X")
        no = self.drop("Nobody", "Nothing Known")
        self.tick(prof)
        self.assertFalse(ok.exists())
        self.assertEqual(len(self.audio_in(self.dest)), 3)
        self.assertTrue(no.exists())

    def test_WAT2_a_partial_album_is_moved_when_its_plan_files_it(self):
        # (the watcher no longer holds a Partial album back: the plan decides - MOV-5b files an
        # album unasked only when proven, so the plan is asked to file this one-track drop)
        prof = self.profile()
        d = self.drop("Band X", "Album X")
        one = sorted(d.iterdir())[0]
        import shutil
        shutil.move(str(one), str(self.inbox / one.name))
        shutil.rmtree(d)
        twf.settle(self.inbox)
        with mock.patch.object(watcher.planmod.Planner, "asked_to_file", return_value=True):
            res = self.tick(prof)
        self.assertEqual(list(res.values()), ["partial"], res)
        self.assertEqual(len(self.audio_in(self.dest)), 1)
        self.assertEqual(self.audio_in(self.inbox), [])

    def test_WAT2_a_copy_profile_leaves_the_originals(self):
        prof = self.profile(operation="copy")
        d = self.drop("Band X", "Album X")
        before = {f: f.stat().st_mtime_ns for f in self.audio_in(d)}
        self.tick(prof)
        self.assertEqual({f: f.stat().st_mtime_ns for f in self.audio_in(d)}, before)   # (untouched)
        self.assertEqual(len(self.audio_in(self.dest)), 3)                                # (copied)

    def test_WAT2_the_override_runs_the_profile_as_written(self):
        os.environ["TAGMENDER_WATCH_MAY_MOVE"] = "1"
        odd = self.tmp / "odd"
        odd.mkdir()
        prof = self.profile(unresolved={"action": "move", "move_to": str(odd)})
        d = self.drop("Nobody", "Nothing Known")
        self.tick(prof)
        # (as written: the Unresolved album is moved aside - or, being unattended-unsure, planned;
        # the watcher itself no longer marks it)
        self.assertEqual(watcher.watch_profile(prof)["unresolved"]["action"], "move")
        self.assertEqual(self.audio_in(self.dest), [])

    def test_WAT0_the_library_inside_the_watched_folder_is_still_left_alone(self):
        self.dest = self.inbox / "Library"
        self.dest.mkdir()
        prof = self.profile()
        lib_album = self.drop("Band Y", "Album Y", where=self.dest)
        before = {f: f.stat().st_mtime_ns for f in self.audio_in(lib_album)}
        self.tick(prof)
        self.assertEqual({f: f.stat().st_mtime_ns for f in self.audio_in(lib_album)}, before)
        self.assertTrue(lib_album.exists())


if __name__ == "__main__":
    unittest.main()
