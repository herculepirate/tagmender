# TRK-13 (docs/MATCHING_RULES.md): a file name numbered by a two-digit disc and its track
# ("11-01 - Title", "10-12 Title"), the files untagged, is disc 11's track 1 - it was read as track
# 11 of no disc (benchmark C7, c0321: a box's eleventh disc). "NN - Title" (a track number and its
# title), "1-03 Title" and a title that starts with a number keep their reading. Synthetic, no network.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402


def read(*names):
    infos = [(f"/x/{n}.flac", {"num": 0, "disc": 0, "title": ""}) for n in names]
    ma.names_from_files(infos)
    return [(i.get("disc") or 0, i.get("num"), i.get("title")) for _p, i in infos]


class TRK13_TwoDigitDisc(unittest.TestCase):
    def test_TRK13_two_digit_disc_and_track(self):
        self.assertEqual(read("11-01 - Morning", "11-02 - Noon"), [(11, 1, "Morning"), (11, 2, "Noon")])
        self.assertEqual(read("10-01 Dawn", "10-02 Evening"), [(10, 1, "Dawn"), (10, 2, "Evening")])
        # (2026-12-07 review: one file "10-12 Evening" starts at no track 1 - a track and a title
        # starting with a number, "12 Bar Blues", reads so as well: no disc unless the folder agrees)
        self.assertEqual(read("10-12 Evening"), [(0, 10, "12 Evening")])

    def test_TRK13_one_digit_disc_as_before(self):
        self.assertEqual(read("1-03 Title", "2.04 Other"), [(1, 3, "Title"), (2, 4, "Other")])

    def test_TRK13_track_number_and_title_as_before(self):
        # (a track number and its title: no disc, whatever the number)
        self.assertEqual(read("11 - Morning", "12 - Noon"), [(0, 11, "Morning"), (0, 12, "Noon")])
        self.assertEqual(read("10-Intro"), [(0, 10, "Intro")])
        self.assertEqual(read("07 - 1979"), [(0, 7, "1979")])

    def test_TRK13_a_title_starting_with_a_number_after_spaces_is_no_disc(self):
        # ("12 - 99 Problems": track 12 titled "99 Problems", never disc 12's track 99)
        self.assertEqual(read("12 - 99 Problems"), [(0, 12, "99 Problems")])

    def test_TRK13_same_reading_twice(self):
        self.assertEqual(read("11-01 - Morning"), read("11-01 - Morning"))


if __name__ == "__main__":
    unittest.main()
