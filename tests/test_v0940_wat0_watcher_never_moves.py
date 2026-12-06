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


if __name__ == "__main__":
    unittest.main()
