"""IDX-1 / SET-0 / SET-1 (docs/MATCHING_RULES.md), 2026-12-06: a disc's files and a medium's tracks
ALIGNED, not counted - a file the release does not list (a hidden track after the last, the pregap
split off before the first) or a track the files lack (a bonus track left out, one in the middle) -
so a set whose disc has one file too many or too few is still seen whole (release_index.
media_for_disc(loose=True), releases_any_order(loose=True), in the release's own context for the
discs too small to prove themselves). Found by tools/run_gen_benchmark.py (no album named): a
15-disc box filed without its disc 15 (two tracks and a hidden one), the disc left behind.

    python3 -m unittest tests.test_v0942_idx_aligned
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import release_index as ri  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402

# (track lengths, ms: each disc its own)
ALBUM = [201_000, 187_500, 244_000, 305_200, 176_300, 222_800, 263_400, 199_900, 310_000]
BOX = [[240_100, 198_200, 305_600, 177_700, 260_900, 212_300],
       [287_400, 233_100, 196_800, 264_200, 221_500],
       [354_000, 201_700],                     # (a single's two tracks)
       [190_200, 276_600, 243_300, 208_800, 331_100, 187_700, 222_200]]


class AlignedCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="idx-aligned-"))
        d = FakeDump(seed=5)
        cls.album_rid, cls.album_gid = d.add_release("The Album", [{"lengths": ALBUM}])
        cls.box_rid, cls.box_gid = d.add_release("The Box", [{"lengths": m} for m in BOX])
        for k in range(30):                               # (other media of every size around)
            d.add_release(f"Other {k}", [{"lengths": d.disc(4 + k % 8)}])
        dump = cls.tmp / "mbdump.tar.bz2"
        d.write(dump)
        cls.out = cls.tmp / "release_index.sqlite"
        ri.build_index(dump, cls.out, progress=_quiet, decompressor="python")
        cls.conn = ri.open_index(cls.out)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def hits(self, lengths, loose=True):
        return {h["release"]: h for h in ri.media_for_disc(self.conn, lengths, loose=loose)}

    def test_IDX1_track_for_track_unchanged(self):
        got = self.hits(ALBUM)
        self.assertIn(self.album_rid, got)
        self.assertFalse(got[self.album_rid].get("aligned"))

    def test_IDX1_a_hidden_track_after_the_last(self):
        q = ALBUM + [95_000]
        self.assertNotIn(self.album_rid, self.hits(q, loose=False))
        got = self.hits(q)
        self.assertEqual(got[self.album_rid]["aligned"], {"extra": len(ALBUM)})

    def test_IDX1_the_pregap_split_off(self):
        got = self.hits([12_000] + ALBUM)
        self.assertEqual(got[self.album_rid]["aligned"], {"extra": 0})

    def test_IDX1_a_track_missing_anywhere(self):
        for k in (0, 4, len(ALBUM) - 1):
            q = ALBUM[:k] + ALBUM[k + 1:]
            got = self.hits(q)
            self.assertIn(self.album_rid, got, k)
            self.assertEqual(got[self.album_rid]["aligned"], {"missing": k + 1})

    def test_IDX1_two_tracks_missing_is_no_match(self):
        self.assertNotIn(self.album_rid, self.hits(ALBUM[:3] + ALBUM[5:]))

    def test_IDX1_drift_and_a_missing_track(self):
        q = [x + x * 8 // 1000 for x in ALBUM[:-1]]        # (0.8 % long, the last track left out)
        self.assertIn(self.album_rid, self.hits(q))

    def test_IDX1_aligned_only_when_nothing_matches_track_for_track(self):
        got = ri.media_for_disc(self.conn, ALBUM, loose=True)
        self.assertTrue(all(not h.get("aligned") for h in got))

    def test_SET1_a_box_disc_with_a_file_too_many_in_any_order(self):
        discs = [BOX[3], BOX[0] + [61_000], BOX[1], BOX[2]]
        res = ri.releases_any_order(self.conn, discs, loose=True)
        self.assertEqual(res[0]["release"], self.box_rid)
        self.assertTrue(res[0]["whole"])
        self.assertEqual(res[0]["mapping"], {0: 4, 1: 1, 2: 2, 3: 3})
        self.assertEqual(res[0]["aligned"], {1: {"extra": 6}})
        strict = ri.releases_any_order(self.conn, discs)
        self.assertFalse(strict[0]["whole"])

    def test_SET1_a_single_with_a_hidden_track_in_its_box_context(self):
        # (two tracks and a hidden one prove nothing alone; the box's other discs prove the box)
        discs = [BOX[0], BOX[1], BOX[2] + [88_000], BOX[3]]
        self.assertNotIn(self.box_rid, self.hits(BOX[2] + [88_000]))
        res = ri.releases_any_order(self.conn, discs, loose=True)
        self.assertEqual(res[0]["release"], self.box_rid)
        self.assertTrue(res[0]["whole"])
        self.assertEqual(res[0]["aligned"], {2: {"extra": 2}})

    def test_SET1_a_box_disc_missing_a_track(self):
        discs = [BOX[0], BOX[1][:2] + BOX[1][3:], BOX[2], BOX[3]]
        res = ri.releases_any_order(self.conn, discs, loose=True)
        self.assertTrue(res[0]["whole"])
        self.assertEqual(res[0]["aligned"], {1: {"missing": 3}})

    def test_IDX1_one_disc_any_order_finds_its_release(self):
        res = ri.releases_any_order(self.conn, [ALBUM[:-1]], min_matched=1, loose="always")
        self.assertEqual(ri.releases_any_order(self.conn, [ALBUM[:-1]], min_matched=1, loose=True), [])
        self.assertEqual(res[0]["release"], self.album_rid)
        self.assertTrue(res[0]["covers"])


if __name__ == "__main__":
    unittest.main()
