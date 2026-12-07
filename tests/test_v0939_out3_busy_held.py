"""OUT-3 (docs/MATCHING_RULES.md): an album OUT-2 held because MusicBrainz or Discogs was busy or
not answering is no verdict on it. In the app its row says so ("Unresolved · MusicBrainz busy"),
its bar says why and offers Look Up Again - never "Use … and File It…" -, its box starts unticked
(Apply leaves it as it is unless you tick it), and once the look-up ends it is looked up again
by itself, once (Cancel stops that too). Found live: Miles Davis - Sketches of Spain, matched at
100, MusicBrainz busy on its release - shown as "no release is proven", a Use button offered.
Synthetic files only."""
import time
import unittest
from unittest import mock

import test_v0877_file_on_request as t877  # noqa: E402  (its isolated config, its app fixture)
import plan as pl  # noqa: E402

QApplication = t877.QApplication


@unittest.skipIf(QApplication is None, "PySide6 not installed")
class OUT3_App(t877.Dirs, t877.t864.Base):
    # (MOV6_App's app fixture, not its tests)
    @classmethod
    def setUpClass(cls):
        import gui
        cls.gui = gui
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.win = self.gui.Main()
        self.win.resize(1180, 760)
        self.win.show()

    def tearDown(self):
        end = time.time() + 30
        while time.time() < end and any(self.gui._alive(th) for pg in self.win.pages.values()
                                        for th, _w in getattr(pg, "_threads", [])):
            self.app.processEvents()
            time.sleep(0.02)
        self.win.close()
        super().tearDown()

    show = t877.MOV6_App.show
    wait_idle = t877.MOV6_App.wait_idle
    unresolved = t877.MOV6_App.unresolved
    CANDIDATE = dict(t877.MOV6_App.CANDIDATE, score=100.0)

    def busy(self, codes=("rate_limited",), errors=None):
        return self.proposal(status="unresolved", tier="unresolved", targets=[], confidence=0,
                             reason="identified, but the album's release could not be fetched: busy",
                             reason_codes=list(codes),
                             provider_errors=dict(errors if errors is not None else {"musicbrainz": "rate_limited"}),
                             candidates=[dict(self.CANDIDATE)])

    def busy_row(self, action="move"):
        prof = self.profile(operation="move", destination=str(self.dest),
                            unresolved={"action": action, "move_to": str(self.unresolved_dir())})
        plan = pl.build([self.busy()], prof)
        self.assertEqual(plan["albums"][0]["status"], "unresolved")
        ov = self.show(plan)
        ov.BUSY_RETRY_MS = 0                                 # (the pause before asking again: none here)
        return prof, plan, ov

    def busy_look_up(self, prof, seen, found=None):
        """plan_each as the look-up's: the album held for a busy MusicBrainz again (or FOUND)."""
        def fake_plan_each(e, path, keys, emit, **kw):
            seen.append(list(keys))
            props = [found()] if found else [self.busy()]
            out = pl.build(props, prof)
            out["albums"][0]["key"] = keys[0]
            emit(keys[0], out)
            return len(keys)
        return fake_plan_each

    def patched_busy(self, ov, prof, seen, found=None):
        import contextlib
        import engine
        from gui import overview as govw
        st = contextlib.ExitStack()
        st.enter_context(mock.patch.object(engine, "engine_for_thread", lambda *a, **k: type("E", (), {})()))
        st.enter_context(mock.patch.object(govw, "plan_each", self.busy_look_up(prof, seen, found)))
        self.modes = []

        def planning_profile(mode="profile", *a, **k):
            self.modes.append(mode)
            return prof
        st.enter_context(mock.patch.object(ov, "planning_profile", planning_profile))
        st.enter_context(mock.patch.object(self.gui.sheets, "confirm", return_value=True))
        st.enter_context(mock.patch.object(self.gui.sheets, "question", return_value=True))
        st.enter_context(mock.patch.object(self.win, "show_run_report"))
        return st

    def settle(self, ov, seconds=1.0):
        """Idle, then a moment more: a retry the look-up's end starts is seen."""
        self.wait_idle(ov)
        end = time.time() + seconds
        while time.time() < end:
            self.app.processEvents()
            time.sleep(0.02)
        self.wait_idle(ov)

    # ---- what the row and its bar say -------------------------------------------------------
    def test_OUT3_the_row_says_which_database_was_busy_and_offers_no_release(self):
        from PySide6.QtCore import Qt
        from gui.common import label_for
        from gui.models import best_candidate, offer_of
        prof, plan, ov = self.busy_row()
        a = ov.model.albums[0]
        self.assertEqual(label_for(a)[1], "Unresolved · MusicBrainz busy")
        with mock.patch.object(ov, "planning_profile", lambda *a, **k: prof):
            tip = ov.model.data(ov.model.index(0, 0), Qt.ToolTipRole)
        self.assertIn("Not decided: MusicBrainz did not answer (busy)", tip)
        self.assertIn("Real Artist – Real Album (2001, CD, Germany, CAT-1) (score 100)", tip)
        self.assertNotIn("no release is proven", tip)
        self.assertNotIn("Use … and File It", tip)
        self.assertEqual(best_candidate(a), {})
        words, button, on, kind = offer_of(a, ov)
        self.assertEqual((button, kind), ("Look Up Again", "again"))
        self.assertTrue(on)
        self.win.update_album_actions()
        self.assertFalse(self.win.commands["use_candidate"].isEnabled())
        self.assertEqual(self.gui.actions.plain(ov.panes.offer_btn.text()), "Look Up Again")

    def test_OUT3_a_discogs_outage_is_named_too(self):
        from gui.common import busy_held
        a = pl.build([self.busy(codes=("discogs_unavailable",), errors={"discogs": "outage"})],
                     self.profile())["albums"][0]
        self.assertEqual(busy_held(a), ["Discogs"])

    def test_OUT3_the_web_or_a_clue_site_not_answering_is_no_hold(self):
        # (they only add evidence: MusicBrainz and Discogs answered - a verdict, as before)
        from gui.common import busy_held
        for codes, errors in ((("web_unavailable",), {"web": "outage"}),
                              (("rate_limited",), {"web": "rate_limited"}),
                              (("rate_limited",), {"acoustid": "rate_limited", "ctdb": "outage"})):
            a = pl.build([self.busy(codes=codes, errors=errors)], self.profile())["albums"][0]
            self.assertEqual(busy_held(a), [], (codes, errors))
        a = pl.build([self.busy(errors={"musicbrainz": "rate_limited", "acoustid": "outage"})],
                     self.profile())["albums"][0]
        self.assertEqual(busy_held(a), ["MusicBrainz"])

    def test_OUT3_an_unresolved_album_with_a_verdict_is_as_before(self):
        from gui.common import busy_held, label_for
        from gui.models import best_candidate
        a = pl.build([self.unresolved()], self.profile())["albums"][0]
        self.assertEqual(busy_held(a), [])
        self.assertEqual(label_for(a)[1], "Unresolved")
        self.assertEqual(best_candidate(a)["ref"], "discogs:777")
        # (a missing token is no busy database: not asked again by itself)
        a = pl.build([self.busy(codes=("missing_credentials",), errors={})], self.profile())["albums"][0]
        self.assertEqual(busy_held(a), [])

    # ---- its box ------------------------------------------------------------------------------
    def test_OUT3_it_starts_ticked_and_is_marked_in_place_never_moved(self):
        # (ARCHITECTURE_V2 1b, 2026-12-06: no tick waits for a busy database - the album is ticked,
        # what is known is written (the Unresolved mark, on files carrying none yet), it is never
        # moved aside, and it is looked up again by itself)
        from PySide6.QtCore import Qt
        prof, plan, ov = self.busy_row(action="move")
        a = ov.model.albums[0]
        box = ov.model.index(0, 1)
        self.assertEqual(ov.model.data(box, Qt.CheckStateRole), Qt.Checked)
        self.assertEqual(ov.to_apply(), [a])
        self.assertEqual({f["dst"] for f in a["files"]}, {f["src"] for f in a["files"]})
        self.assertEqual(a["files"][0]["changes"].get("tagmender"), ["Unresolved"])
        ov.model.setData(box, Qt.Unchecked, Qt.CheckStateRole)  # (your untick: left out, as any album)
        self.assertEqual(ov.to_apply(), [])

    def test_OUT3_an_earlier_mark_stays_while_a_database_is_busy(self):
        # (OUT-3 with 1b: nothing a busy database did not decide overwrites an earlier run's mark)
        import tagio
        prof = self.profile(unresolved={"action": "mark", "move_to": ""})
        p = self.busy()
        for f in p.files:
            tagio.write(f, {"tagmender": ["Resolved"]})
        a = pl.build([p], prof)["albums"][0]
        self.assertNotIn("tagmender", a["files"][0]["changes"])

    # ---- looked up again ---------------------------------------------------------------------
    def test_OUT3_looked_up_again_by_itself_once_when_the_look_up_ends(self):
        prof, plan, ov = self.busy_row()
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.look_up("profile", list(ov.model.albums), again=True)
            self.settle(ov)
        self.assertEqual(len(seen), 2)                       # (yours, then one retry: never a loop)
        self.assertEqual(ov.model.albums[0]["status"], "unresolved")

    def test_OUT3_the_retry_that_finds_it_shows_it_ready(self):
        prof, plan, ov = self.busy_row()
        seen, calls = [], []

        def found():
            calls.append(1)
            return self.busy() if len(calls) == 1 else self.proposal(conf=99)
        with self.patched_busy(ov, prof, seen, found=found):
            ov.look_up("profile", list(ov.model.albums), again=True)
            self.settle(ov)
        self.assertEqual(len(seen), 2)
        self.assertEqual(ov.model.albums[0]["status"], "ready")

    def test_OUT3_asked_again_with_the_sources_it_was_looked_up_with(self):
        prof, plan, ov = self.busy_row()
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.look_up("discogs_only", list(ov.model.albums), again=True)
            self.settle(ov)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.modes, ["discogs_only", "discogs_only"])   # (never the Sources box's now)

    def test_OUT3_after_a_pause_and_said_so(self):
        prof, plan, ov = self.busy_row()
        ov.BUSY_RETRY_MS = 60000
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.look_up("profile", list(ov.model.albums), again=True)
            self.settle(ov, 0.5)
        self.assertEqual(len(seen), 1)                       # (not yet: the database given a moment)
        self.assertIn("looked up again in 60 s", self.win.statusBar().currentMessage())

    def test_OUT3_cancel_of_an_apply_stops_the_retry_too(self):
        prof, plan, ov = self.busy_row()
        ov._busy_tried = set()
        ov.apply_worker = type("W", (), {"cancelled": False})()   # (an Apply running: Cancel is for it)
        try:
            ov.cancel()
        finally:
            ov.apply_worker = None
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.work_ended_busy()                             # (as its end does)
            self.settle(ov)
        self.assertEqual(seen, [])

    def test_OUT3_other_work_or_an_open_question_puts_it_off_never_drops_it(self):
        prof, plan, ov = self.busy_row()
        ov._busy_tried = set()
        seen = []
        with self.patched_busy(ov, prof, seen), \
                mock.patch.object(ov, "busy_retry_blocked", return_value=True), \
                mock.patch.object(self.gui.overview.QTimer, "singleShot") as later:
            self.assertFalse(ov.retry_busy())
        self.assertEqual(seen, [])
        self.assertEqual(ov._busy_tried, set())              # (not marked: still to be asked)
        self.assertTrue(later.called)                        # (asked again a little later)
        with self.patched_busy(ov, prof, seen):
            ov.retry_busy()
            self.settle(ov)
        self.assertEqual(len(seen), 1)

    def test_OUT3_your_tick_survives_the_retry(self):
        from PySide6.QtCore import Qt
        prof, plan, ov = self.busy_row()
        ov.model.setData(ov.model.index(0, 1), Qt.Checked, Qt.CheckStateRole)
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.look_up("profile", list(ov.model.albums), again=True)
            self.settle(ov)
        self.assertEqual(len(seen), 2)
        self.assertEqual(ov.to_apply(), [ov.model.albums[0]])

    def test_OUT3_cancel_stops_the_retry_too(self):
        prof, plan, ov = self.busy_row()
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.look_up("profile", list(ov.model.albums), again=True)
            ov.cancel()
            self.settle(ov)
        self.assertLessEqual(len(seen), 1)

    def test_OUT3_look_up_again_asks_now(self):
        prof, plan, ov = self.busy_row()
        seen = []
        with self.patched_busy(ov, prof, seen):
            ov.panes.offer_btn.click()
            self.settle(ov)
        self.assertGreaterEqual(len(seen), 1)

    # ---- cost ---------------------------------------------------------------------------------
    def test_OUT3_the_rows_are_not_slowed(self):
        from gui.models import PlanModel
        rows = pl.build([self.busy()], self.profile())["albums"] * 2000
        t = time.perf_counter()
        for _ in range(5):
            for a in rows:
                PlanModel.left_out(a)
        self.assertLess((time.perf_counter() - t) / 5, 0.05)     # (2000 rows: well under 50 ms)


if __name__ == "__main__":
    unittest.main()
