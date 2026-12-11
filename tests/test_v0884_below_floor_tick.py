# 0.8.84 (MOV-6): an album kept where it is only for its score - below the profile's
# organize_min_confidence - is offered for filing (Saxon - Crusader 1984 LP, 92.9 < 95).
# Owner decision 2026-12-11 (superseding 0.8.84's "its tick is the ask"): a tick always means "apply
# this row as shown" - such an album is ticked as any ready row and Apply tags it where it is; filing
# it is File into Library (the row's menu, the Album menu, over its tags), never its box.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from PySide6.QtWidgets import QApplication
except ImportError:                          # pragma: no cover
    QApplication = None


def below_floor_album():
    return {"source_dir": "/x/Saxon", "status": "ready", "conflicts": [], "identification": {}, "notes": [],
            "files": [{"src": "/x/Saxon/1.flac", "dst": "/x/Saxon/1.flac", "op": "tag",
                       "changes": {"title": ["Crusader"]}, "diff": []}],
            "below_floor": {"confidence": 92.9, "floor": 95, "op": "move"}}


@unittest.skipIf(QApplication is None, "PySide6 not installed")
class MOV6BelowFloorTick(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_MOV6_below_floor_with_tags_is_ticked_and_its_tick_applies_it_as_shown(self):
        """Owner decision 2026-12-11: ticked at first, as any ready row; unticked and ticked again by
        you, it is applied as shown (tagged where it is) - no signal asks for it to be filed."""
        from gui.models import PlanModel
        m = PlanModel()
        a = below_floor_album()
        m.set_plan({"albums": [a]})
        self.assertFalse(PlanModel.left_out(a))
        self.assertFalse(hasattr(m, "file_asked"))
        m.set_left_out([a], True)
        self.assertTrue(PlanModel.left_out(a))
        m.set_left_out([a], False)
        self.assertFalse(PlanModel.left_out(a))

    def test_APL2_a_highlight_ticks_it_as_any_ready_row(self):
        """Owner decision 2026-12-11: the tick is no ask to file it, so a highlight applies it (as
        shown) as it does any ready row; a release you chose shown to be checked still waits."""
        from gui.overview import Overview
        from gui.models import PlanModel
        a = below_floor_album()
        self.assertTrue(Overview.highlight_applies(a))
        b = dict(below_floor_album(), below_floor=None)
        self.assertTrue(Overview.highlight_applies(b))
        b[PlanModel.AWAIT] = True                                  # (Use … and File It…: shown to be checked)
        self.assertFalse(Overview.highlight_applies(b))


if __name__ == "__main__":
    unittest.main()
