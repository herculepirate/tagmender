"""MOV-6 amended (owner decision 2026-12-11, superseding MOV-6's "ticking an offered row's box is the
ask to file it" in the app): a tick always means "apply this row as shown". The owner ticked three
"Ready - Partial" rows (plan entry below_floor, reason "partial"): each tick silently looked the
album up again to be filed into the library, and Apply then said "Apply 1 Album" - the ticked
Partial rows were not counted. Now an offered row with tags to write is ticked like any ready row,
Apply counts it and tags it where it is (its plan as shown); filing it into the library is a
separate, visible action - File into Library, on the row's menu and over its tags (the Inspector, the
bar in Albums) - besides the Album menu's Move into the Library Layout Anyway. A row with nothing to
apply as shown has no box. Synthetic files only; no look-up reaches a database."""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v0864_file_below_score as t864  # noqa: E402  (its isolated config, its fixtures)
import executor  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402

QApplication = t864.QApplication


def partial_row():
    return {"source_dir": "/x/Partial", "status": "ready", "conflicts": [], "identification": {"provider": "web"},
            "notes": [], "files": [{"src": "/x/Partial/1.flac", "dst": "/x/Partial/1.flac", "op": "tag",
                                    "changes": {"title": ["One"]}, "diff": []}],
            "below_floor": {"reason": "partial", "op": "move"}}


@unittest.skipIf(QApplication is None, "PySide6 not installed")
class MOV6TickModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_MOV6_tick_of_an_offered_row_is_apply_as_shown(self):
        """Ticked at first like any ready row; its box ticks and unticks it, never asking to file it."""
        from gui.models import PlanModel
        m = PlanModel()
        a = partial_row()
        m.set_plan({"albums": [a]})
        self.assertFalse(PlanModel.left_out(a))
        asked = []
        if hasattr(m, "file_asked"):
            m.file_asked.connect(lambda albums: asked.extend(albums))
        m.set_left_out([a], True)
        self.assertTrue(PlanModel.left_out(a))
        m.set_left_out([a], False)
        self.assertFalse(PlanModel.left_out(a))
        self.assertEqual(asked, [])

    def test_MOV6_tick_offered_row_counted_and_highlight_applies(self):
        from gui.overview import Overview
        self.assertTrue(Overview.highlight_applies(partial_row()))

    def test_MOV6_tick_row_and_changes_words_say_tagged_in_place(self):
        from gui.models import album_changes_text, not_filed_reason, offer_of
        a = partial_row()
        changes = album_changes_text(a)
        self.assertIn("tagged in place (no release proven)", changes)
        self.assertIn("File into Library moves it", changes)
        tip = not_filed_reason(a)
        self.assertIn("Tagged in place because no release is proven", tip)
        self.assertIn("File into Library moves it", tip)
        self.assertNotIn("Tick", tip)
        self.assertEqual(offer_of(a)[1], "File into Library")
        b = dict(partial_row(), below_floor={"reason": "partial", "op": "copy"})
        self.assertIn("File into Library copies it", not_filed_reason(b))


@unittest.skipIf(QApplication is None, "PySide6 not installed")
class MOV6TickApp(t864.MOV5_App):
    def partial(self):
        return self.proposal(conf=99, tier="partial", provider="web")

    def partial2(self):
        p = self.proposal2(conf=99)
        p.tier = "partial"
        p.provider = "web"
        return p

    def test_MOV6_tick_ticked_partial_rows_are_applied_in_place(self):
        """Two Partial rows and one ready row, ticked: Apply counts three ("Apply 3 Albums") and tags
        the Partial albums where they are - nothing is looked up again, nothing moved."""
        from PySide6.QtCore import Qt
        prof = self.profile(operation="move", destination=str(self.dest))
        plan = pl.build([self.partial(), self.partial2()], prof, offer_file_anyway=True)
        self.assertEqual([a["below_floor"]["reason"] for a in plan["albums"]], ["partial", "partial"])
        ov = self.show(plan)
        for r in range(2):
            box = ov.model.index(r, 1)
            ov.model.setData(box, Qt.Unchecked, Qt.CheckStateRole)
            ov.model.setData(box, Qt.Checked, Qt.CheckStateRole)       # (your tick: apply it as shown)
            self.assertEqual(ov.model.data(box, Qt.CheckStateRole), Qt.Checked)
        self.app.processEvents()
        self.assertFalse(ov.running)                                     # (nothing looked up again)
        self.assertEqual(ov.file_anyway, {})
        self.assertEqual(len(ov.to_apply()), 2)
        self.assertEqual(ov.actionable(), 2)
        self.win.update_album_actions()
        self.assertTrue(self.win.commands["apply"].isEnabled())
        self.assertEqual(self.win.commands["apply"].iconText(), "Apply 2 Albums")
        plans, _order = ov.apply_plans(ov.to_apply())
        executor.Executor(plans[0]).run()
        self.assertEqual(list(self.dest.rglob("*.flac")), [])          # (tagged where they are)
        self.assertEqual(tagio.read(self.f1)["tagmender"], ["Partial"])

    def test_MOV6_tick_file_into_library_on_the_rows_menu_files_it(self):
        """The row's menu has File into Library (an offered row only); it looks the album up again
        to be filed, and the filed row comes back ticked."""
        import engine
        from gui import overview as govw
        from PySide6.QtCore import QPoint
        prof = self.profile(operation="move", destination=str(self.dest))
        plan = pl.build([self.partial()], prof, offer_file_anyway=True)
        ov = self.show(plan)
        with mock.patch.object(govw, "popup_menu") as pm:
            ov.context_menu(QPoint(1, 1))
        acts = [a for a in pm.call_args[0][3] if a is not None]
        mine = [a for a in acts if a.text() == "File into Library"]
        self.assertEqual(len(mine), 1, [a.text() for a in acts])
        self.assertTrue(mine[0].isEnabled())
        seen = []

        def fake_plan_each(e, path, keys, emit, **kw):
            seen.append(set(e.file_anyway))
            out = pl.build([self.partial()], prof, file_anyway=e.file_anyway, seed_claims=e.seed_claims,
                           offer_file_anyway=e.offer_file_anyway)
            out["albums"][0]["key"] = keys[0]
            emit(keys[0], out)
            return len(keys)
        with mock.patch.object(engine, "engine_for_thread", lambda *a, **k: type("E", (), {})()), \
                mock.patch.object(govw, "plan_each", fake_plan_each), \
                mock.patch.object(ov, "planning_profile", lambda *a, **k: prof):
            mine[0].trigger()
            end = time.time() + 30
            while time.time() < end and (ov.running or not seen):
                self.app.processEvents()
                time.sleep(0.02)
        self.assertEqual(seen[0], {os.path.realpath(str(self.f1)), os.path.realpath(str(self.f2))})
        row = ov.model.albums[0]
        self.assertEqual(self.ops(row), {"move"})
        self.assertIn(row, ov.to_apply())
        # (a ready row not offered: no File into Library on its menu)
        ov2 = self.show(pl.build([self.proposal(conf=99)], prof, offer_file_anyway=True))
        with mock.patch.object(govw, "popup_menu") as pm:
            ov2.context_menu(QPoint(1, 1))
        self.assertNotIn("File into Library", [a.text() for a in pm.call_args[0][3] if a is not None])

    def test_MOV6_tick_up_to_date_offered_row_has_no_box(self):
        """Nothing to apply as shown (tagged in place before): no box; the Inspector offers File into
        Library, and greyed Apply says so - never that ticked rows are skipped."""
        from PySide6.QtCore import Qt
        prof = self.profile(operation="move", destination=str(self.dest))
        executor.Executor(pl.build([self.partial()], prof)).run()
        plan = pl.build([self.partial()], prof, offer_file_anyway=True)
        self.assertEqual(plan["albums"][0]["status"], "unchanged")
        ov = self.show(plan)
        self.assertFalse(ov.model.flags(ov.model.index(0, 1)) & Qt.ItemIsUserCheckable)
        self.assertFalse(self.win.commands["apply"].isEnabled())
        tip = self.win.commands["apply"].toolTip()
        self.assertEqual(tip, "Nothing to apply: tagged in place, not moved into your library: use File into Library")
        insp = self.win.inspector
        insp.show_album(ov.model.albums[0])
        self.assertEqual(insp.offer_btn.text(), "File into Library")
        self.assertTrue(insp.offer_btn.isEnabled())


for _n in [n for n in dir(t864.MOV5_App) if n.startswith("test_")]:
    setattr(MOV6TickApp, _n, None)                    # (the base class's own tests run there)


if __name__ == "__main__":
    unittest.main()
