"""Clear Done takes Up to date albums out too (user, 2026-12-04: "can we include Applied and up to
date albums in the clear done button"):

- CLR-2: Clear Done (the button, Edit > Clear Done Albums) takes out every album Applied or Up to
  date (nothing to write); a Ready album stays; the button is on while there is one."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gui as tg  # noqa: E402  (sets the isolated config, offscreen Qt)
import test_engine as te  # noqa: E402
from test_gui import wait  # noqa: E402


@unittest.skipIf(tg.QApplication is None, "PySide6 not installed")
class ClearUpToDate(tg.Gui):
    def setUp(self):
        super().setUp()
        import app_settings
        app_settings.set_value("add_folder", "list")
        self.album("Band H", "Album H")
        self.http.dg[922] = te.dg_release(922, "Band H", "Album H")
        self.ov = self.win.pages["Overview"]

    def test_up_to_date_and_applied_go_ready_stays(self):
        from gui import overview
        self.assertEqual(overview.CLEARED_AS_DONE, {"done", "unchanged"})
        ov = self.ov
        ov.set_path(str(self.lib))
        self.assertTrue(wait(lambda: ov.plan is not None and not ov.running, self.app), ov.summary.text())
        albums = list(ov.model.albums)
        self.assertGreaterEqual(len(albums), 2)
        self.assertFalse(ov.clear_done_btn.isEnabled())
        up, kept = albums[0], albums[1]
        up["status"] = "unchanged"
        ov.model.refresh_rows()
        self.assertTrue(wait(lambda: ov.clear_done_btn.isEnabled(), self.app))
        ov.clear_done()
        self.assertTrue(wait(lambda: all(x is not up for x in ov.model.albums), self.app))
        self.assertTrue(any(x is kept for x in ov.model.albums))


def load_tests(loader, standard, pattern):
    """This file's own test only, not the ones tg.Gui carries."""
    return unittest.TestSuite([ClearUpToDate("test_up_to_date_and_applied_go_ready_stays")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
