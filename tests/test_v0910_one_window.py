# -*- coding: utf-8 -*-
"""0.9.10: TagMender starts as one window.

A widget made without a parent and then shown (setVisible(True)) is a window of its own until a
layout takes it. The Overview's status-bar lines were shown that way while the window was being
built: the dock showed two TagMender windows for seconds before the real one. Nothing but the
main window (and the dialogs it opens on purpose, which have titles) may be shown parentless."""

import os as _os, tempfile as _tempfile  # noqa: E402
_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
_os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_os.environ.setdefault("TAGMENDER_TAGGER_INI", "/nonexistent")

import sys
import traceback
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "tests"))
try:
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtWidgets import QApplication, QLineEdit, QWidget
except ImportError:                                           # GUI is optional
    QApplication = None


if QApplication is not None:
    class StrayWindows(QObject):
        """Where each untitled, parentless widget was shown (a window nobody meant)."""

        def __init__(self):
            super().__init__()
            self.where = []

        def eventFilter(self, obj, event):
            if event.type() == QEvent.Show and isinstance(obj, QWidget) and obj.isWindow() \
                    and obj.parent() is None and not obj.windowTitle() and type(obj).__name__ != "Main":
                frames = [f for f in traceback.extract_stack()[:-1] if str(HERE) in f.filename]
                self.where.append(f"{type(obj).__name__} at {frames[-1].filename}:{frames[-1].lineno}"
                                  if frames else type(obj).__name__)
            return False


@unittest.skipIf(QApplication is None, "PySide6 not installed")
class OneWindow(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.stray = StrayWindows()
        self.app.installEventFilter(self.stray)

    def tearDown(self):
        self.app.removeEventFilter(self.stray)

    def test_the_main_window_is_built_without_another(self):
        import gui
        from test_gui_shell import Shell, settle
        win = gui.Main()
        try:
            win.show()
            settle(self.app)
            win.update_album_actions()                       # (what showed the status-bar lines early)
            settle(self.app)
            self.assertEqual(self.stray.where, [])
        finally:
            Shell.dispose(self, win)

    def test_rows_and_groups_hide_without_being_windows(self):
        from gui import rows
        rows.Row("Label", QLineEdit(), "")
        rows.Row("Label", QLineEdit(), "A footnote")
        rows.Group("", "")
        rows.Group("Title", "A footnote")
        rows.SectionFold("Section", QWidget())
        self.assertEqual(self.stray.where, [])

    def test_a_folded_section_still_opens_and_closes(self):
        from gui import rows
        parent = QWidget()
        holder = QWidget(parent)
        fold = rows.SectionFold("Section", holder)
        parent.show()
        self.assertTrue(holder.isVisible())
        fold.setChecked(False)
        self.assertFalse(holder.isVisible())
        fold.setChecked(True)
        self.assertTrue(holder.isVisible())
        parent.close()


if __name__ == "__main__":
    unittest.main()
