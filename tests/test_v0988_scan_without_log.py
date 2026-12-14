# LOG-1 (2026-12-13): the scan that groups folders into albums runs without a look-up too - on an
# engine made without its log (engine.Engine.__new__: `tagmender scan`, check.folder_albums, the
# app's Needs Attention list through tagmender._unresolved_albums). SET-1's lines about a set found
# by its discs' lengths went to eng.log, which such an engine lacks: "background work failed:
# 'Engine' object has no attribute 'log'" in the owner's log, the Needs Attention list not shown.
# They go to Engine._logger(). Synthetic albums, a FakeDump index.
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0966_set_engine as t66  # noqa: E402
import engine  # noqa: E402
import profiles as pf  # noqa: E402
import tagmender  # noqa: E402


def setUpModule():
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


class LOG1_ScanWithoutLog(t66.F1Base):
    def box(self):
        top = self.lib / t66.ARTIST / "1999 - Gathered"
        for k in range(5):
            self.box_disc(top, f"0{k + 1} - {t66.WORDS[k]} ({1970 + k})", k)
        self.build([("Gathered", t66.BOX)])
        return top

    def test_LOG1_a_set_found_by_its_lengths_is_grouped_by_an_engine_without_a_log(self):
        top = self.box()
        e = engine.Engine.__new__(engine.Engine)
        e.profile = pf.default()
        gs = e.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"})
        self.assertEqual({g.set_folder for g in gs}, {top})

    def test_LOG1_the_needs_attention_list_reads_such_a_folder(self):
        self.box()
        self.assertEqual(tagmender._unresolved_albums(str(self.lib)), [])


if __name__ == "__main__":
    unittest.main()
