"""OUT-2 / HF-4 (docs/MATCHING_RULES.md) in the app: an album written from a busy database's
closest (identified, album only, its reason rate_limited or <site>_unavailable) promises in its
TAGMENDER_REASON to be "looked up again by itself (OUT-2)" - in the app it is, after the busy
retry interval, once, as an Unresolved album a busy database held is (OUT-3). It is ticked like any
written album, never offered "Use … and File It…". Synthetic files only."""
import time
import unittest

import test_v0939_out3_busy_held as t939  # noqa: E402  (its isolated config, its app fixture)
import plan as pl  # noqa: E402

QApplication = t939.QApplication

WORDS = ("MusicBrainz did not answer: written from the closest found so far, Real Artist - Real Album, "
         "album-wide only; looked up again by itself (OUT-2)")


@unittest.skipIf(QApplication is None, "PySide6 not installed")
class OUT2_ClosestRetried(t939.t877.Dirs, t939.t877.t864.Base):
    # (OUT3_App's app fixture and look-up stand-in, not its tests)
    setUpClass = classmethod(t939.OUT3_App.setUpClass.__func__)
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

    show = t939.OUT3_App.show
    wait_idle = t939.OUT3_App.wait_idle
    unresolved = t939.OUT3_App.unresolved
    busy_look_up = t939.OUT3_App.busy_look_up
    patched_busy = t939.OUT3_App.patched_busy
    settle = t939.OUT3_App.settle

    def closest(self, busy_closest="MusicBrainz"):
        return self.proposal(conf=80.0, tier="album_only", reason=WORDS, reason_codes=["rate_limited"],
                             provider_errors={"musicbrainz": "rate_limited"}, kept_in_place=WORDS,
                             busy_closest=busy_closest, notes=[WORDS])

    def closest_row(self):
        prof = self.profile(operation="move", destination=str(self.dest),
                            unresolved={"action": "move", "move_to": str(self.unresolved_dir())})
        plan = pl.build([self.closest()], prof)
        a = plan["albums"][0]
        self.assertEqual((a["status"], a["identification"]["tier"]), ("ready", "album_only"))
        self.assertEqual(a["identification"]["busy_closest"], "MusicBrainz")
        ov = self.show(plan)
        ov.BUSY_RETRY_MS = 0
        return prof, plan, ov

    def test_OUT2_the_closest_is_among_the_rows_looked_up_again(self):
        from gui.common import busy_held, busy_retried
        prof, plan, ov = self.closest_row()
        a = ov.model.albums[0]
        self.assertEqual(busy_retried(a), ["MusicBrainz"])
        self.assertEqual(busy_held(a), [])                   # (written: not held, not Unresolved)
        self.assertEqual(ov.busy_rows(), [a])
        self.assertTrue(ov.may_look_up_busy(a))

    def test_OUT2_looked_up_again_by_itself_once_after_the_interval(self):
        prof, plan, ov = self.closest_row()
        seen = []
        with self.patched_busy(ov, prof, seen, found=self.closest):
            ov.look_up("profile", list(ov.model.albums), again=True)
            self.settle(ov)
        self.assertEqual(len(seen), 2)                       # (yours, then one retry: never a loop)
        self.assertEqual(ov.model.albums[0]["status"], "ready")

    def test_OUT2_the_retry_that_finds_it_replaces_the_closest(self):
        prof, plan, ov = self.closest_row()
        seen, calls = [], []

        def found():
            calls.append(1)
            return self.closest() if len(calls) == 1 else self.proposal(conf=99)
        with self.patched_busy(ov, prof, seen, found=found):
            ov.look_up("profile", list(ov.model.albums), again=True)
            self.settle(ov)
        self.assertEqual(len(seen), 2)
        a = ov.model.albums[0]
        self.assertEqual(a["identification"]["tier"], "exact")
        self.assertNotIn("busy_closest", a["identification"])

    def test_OUT2_it_stays_ticked_and_is_never_offered_use_and_file_it(self):
        from PySide6.QtCore import Qt
        from gui.models import best_candidate, release_offered
        prof, plan, ov = self.closest_row()
        a = ov.model.albums[0]
        self.assertEqual(ov.model.data(ov.model.index(0, 1), Qt.CheckStateRole), Qt.Checked)
        self.assertEqual(ov.to_apply(), [a])
        self.assertEqual(best_candidate(a), {})
        self.assertFalse(release_offered(a))
        ov.table.selectRow(0)
        self.win.update_album_actions()
        self.assertFalse(self.win.commands["use_candidate"].isEnabled())

    def test_OUT2_an_album_with_no_busy_database_is_not_looked_up_again(self):
        from gui.common import busy_retried
        prof = self.profile()
        a = pl.build([self.proposal(conf=99)], prof)["albums"][0]
        self.assertEqual(busy_retried(a), [])
        a = pl.build([self.closest(busy_closest="")], prof)["albums"][0]   # (no closest of a busy database)
        self.assertNotIn("busy_closest", a["identification"])
        self.assertEqual(busy_retried(a), [])


if __name__ == "__main__":
    unittest.main()
