"""NAM-7 with Windows-compatible names (user, 2026-12-04: "what about moe. vs Moe. vs moe"): the
folder "moe." is named "moe_" (a folder cannot end with a full stop), and that is the library's
"moe" (or "moe.") folder - not a second one beside it."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import plan as pl  # noqa: E402


class TrailingStop(unittest.TestCase):
    def test_the_windows_safe_name_is_the_librarys_folder(self):
        for a, b in (("moe_", "moe"), ("moe_", "moe."), ("Discipline_", "Discipline"), ("R.E.M_", "R.E.M.")):
            self.assertEqual(pl._loose_key(a, True), pl._loose_key(b, True), (a, b))

    def test_initials_stay_initials_and_an_underscore_inside_stays(self):
        self.assertNotEqual(pl._loose_key("R.E.M_", True), pl._loose_key("REM", True))
        self.assertNotEqual(pl._loose_key("a_b", True), pl._loose_key("a b", True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
