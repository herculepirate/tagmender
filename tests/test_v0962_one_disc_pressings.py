# Wave B, numeric titles' discs (benchmark seed 11, c0206 "JAPAN"): an album known, its pressing not
# (a CD and a Digital Media release of one disc, 11 tracks each, tied) was planned with no disc number
# - album_only_tags kept the disc numbers only when the tied pressings were of one format. Every
# one-disc pressing is disc 1 of 1, whatever its format: DSC-14's disc n of N. Synthetic, no network.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import match_core as mc  # noqa: E402

TAGS = {"album": ["JAPAN"], "discnumber": ["1"], "totaldiscs": ["1"], "tracknumber": ["3"],
        "totaltracks": ["11"], "musicbrainz_albumid": ["cd"]}


class DSC14_OneDiscPressingsOfTwoFormats(unittest.TestCase):
    def test_DSC14_cd_and_digital_one_disc_keep_disc_1_of_1(self):
        tied = [{"formats": ["CD"], "layout": [11], "year": 2007},
                {"formats": ["Digital Media"], "layout": [11], "year": 2007}]
        out = mc.album_only_tags(dict(TAGS), tied)
        self.assertEqual((out.get("discnumber"), out.get("totaldiscs")), (["1"], ["1"]))
        self.assertNotIn("musicbrainz_albumid", out)

    def test_DSC14_still_dropped_when_a_pressing_has_more_discs_or_your_copy_is_none(self):
        tied = [{"formats": ["CD"], "layout": [11], "year": 2007},
                {"formats": ["Vinyl"], "layout": [6, 5], "year": 2007}]
        self.assertNotIn("discnumber", mc.album_only_tags(dict(TAGS), tied))
        one = [{"formats": ["CD"], "layout": [11]}, {"formats": ["Digital Media"], "layout": [11]}]
        self.assertNotIn("discnumber", mc.album_only_tags(dict(TAGS), one, other_kind=True))
        # (a pressing whose layout is not known: no disc number)
        self.assertNotIn("discnumber", mc.album_only_tags(dict(TAGS), [one[0], {"formats": ["Digital Media"]}]))


if __name__ == "__main__":
    unittest.main()
