# TRK-13 (docs/MATCHING_RULES.md), review of accuracy wave A (2026-12-07): a foobar/EAC box named
# "1-01 Title" .. "9-12 Title", "10-01 Title" .. (one-digit discs, then two-digit ones) fell back to
# the old reading, discs 10 and up read as tracks 10, 11 titled "01 Song"; a hidden "00. Hidden"
# file or a disc missing its first track also broke the two-digit reading. A title starting with a
# number ("02-2 Minutes To Midnight") and a lone "10-12 Evening" are still no disc. Synthetic, no network.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402


def read(names, nums=None):
    infos = [(f"/x/{n}.flac", {"num": (nums[k] if nums else 0), "disc": 0, "title": ""})
             for k, n in enumerate(names)]
    ma.names_from_files(infos)
    return [(i.get("disc") or 0, i.get("num"), i.get("title")) for _p, i in infos]


class TRK13_BoxDiscs(unittest.TestCase):
    def test_TRK13_one_and_two_digit_discs_in_one_box(self):
        names = [f"{d}-{t:02d} Song {d}.{t}" for d in range(1, 12) for t in (1, 2)]
        self.assertEqual(read(names), [(d, t, f"Song {d}.{t}") for d in range(1, 12) for t in (1, 2)])

    def test_TRK13_one_and_two_digit_discs_tagged_with_their_tracks(self):
        names = [f"{d}-{t:02d} Song {d}.{t}" for d in (9, 10) for t in (1, 2, 3)]
        got = read(names, nums=[1, 2, 3, 1, 2, 3])
        self.assertEqual([(d, n) for d, n, _t in got], [(d, t) for d in (9, 10) for t in (1, 2, 3)])

    def test_TRK13_hidden_track_zero_beside_the_discs(self):
        got = read(["00. Hidden", "01-01 Alpha", "01-02 Beta", "02-01 Gamma", "02-02 Delta"])
        self.assertEqual(got[1:], [(1, 1, "Alpha"), (1, 2, "Beta"), (2, 1, "Gamma"), (2, 2, "Delta")])
        self.assertEqual(got[0][:1], (0,))
        self.assertEqual(got[0][2], "Hidden")

    def test_TRK13_a_disc_missing_its_first_track(self):
        got = read(["01-01 Alpha", "01-02 Beta", "02-02 Delta", "02-03 Epsilon"])
        self.assertEqual(got, [(1, 1, "Alpha"), (1, 2, "Beta"), (2, 2, "Delta"), (2, 3, "Epsilon")])

    def test_TRK13_one_disc_from_track_2_is_no_disc(self):
        # (one disc only, from track 2: no second disc says the first number is a disc)
        self.assertEqual([d for d, _n, _t in read(["02-02 Minutes", "02-03 Tracks"])], [0, 0])

    def test_TRK13_still_no_disc(self):
        self.assertEqual(read(["10-12 Evening"]), [(0, 10, "12 Evening")])
        self.assertEqual(read(["02-2 Minutes To Midnight"]), [(0, 2, "2 Minutes To Midnight")])
        self.assertEqual(read(["01-Aces High", "02-2 Minutes To Midnight", "03-Losfer Words"]),
                         [(0, 1, "Aces High"), (0, 2, "2 Minutes To Midnight"), (0, 3, "Losfer Words")])
        # (one-digit discs as before: neither starting at track 1)
        self.assertEqual(read(["1-03 Title", "2.04 Other"]), [(1, 3, "Title"), (2, 4, "Other")])


if __name__ == "__main__":
    unittest.main()
