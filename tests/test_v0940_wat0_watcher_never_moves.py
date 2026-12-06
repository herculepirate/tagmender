# WAT-0 (docs/ARCHITECTURE_V2.md 3.6): the watcher never moves files by itself - a "move" profile
# is run as "in_place", its unresolved albums marked, not moved; a "copy" profile stays a copy
# (its originals are never touched). Found 2026-12-06: a watcher job split two box sets in the
# library, unattended. Synthetic data only.
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import profiles as pf  # noqa: E402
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

    def test_WAT0_a_move_profile_is_run_in_place(self):
        p = prof()
        w = watcher.watch_profile(p)
        self.assertEqual((w["operation"], w["unresolved"]["action"]), ("in_place", "mark"))
        self.assertEqual((p["operation"], p["unresolved"]["action"]), ("move", "move"))   # (yours unchanged)
        self.assertEqual(w.name, "p")

    def test_WAT0_a_copy_profile_stays_a_copy(self):
        w = watcher.watch_profile(prof(operation="copy", unresolved={"action": "leave"}))
        self.assertEqual(w["operation"], "copy")

    def test_WAT0_lifted_only_on_purpose(self):
        os.environ["TAGMENDER_WATCH_MAY_MOVE"] = "1"
        self.assertEqual(watcher.watch_profile(prof())["operation"], "move")


import test_watch_folders as twf  # noqa: E402


class WAT0Watcher(twf.DropBase):
    """WAT-0 end to end: a move profile's watcher pass tags a dropped album where it is, and the
    library inside the watched folder is still left alone (its guards use your own profile)."""

    def setUp(self):
        super().setUp()
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)

    def tearDown(self):
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        super().tearDown()

    def test_WAT0_a_dropped_album_is_tagged_where_it_is(self):
        prof = self.profile()
        d = self.drop("Band X", "Album X")
        watcher.Watcher([prof], once=True).tick()
        self.assertTrue(d.exists())                        # (never moved)
        self.assertEqual(self.audio_in(self.dest), [])
        import tagio
        self.assertTrue(tagio.read(self.audio_in(d)[0]).get("tagmender"))       # (tagged where it is)

    def test_WAT0_the_library_inside_the_watched_folder_is_still_left_alone(self):
        self.dest = self.inbox / "Library"
        self.dest.mkdir()
        prof = self.profile()
        lib_album = self.drop("Band Y", "Album Y", where=self.dest)
        before = {f: f.stat().st_mtime_ns for f in self.audio_in(lib_album)}
        watcher.Watcher([prof], once=True).tick()
        self.assertEqual({f: f.stat().st_mtime_ns for f in self.audio_in(lib_album)}, before)


if __name__ == "__main__":
    unittest.main()
