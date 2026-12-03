# -*- coding: utf-8 -*-
"""0.9.11, ORG-4: an unproven album's tags are pooled from every version of its master that is
the same album - most of its tracks shared with yours by title - not only those with as many
tracks as your files (Lord Huron - Long Lost: the five LPs, 13 tracks of the download's 16, hold
its credits; the plugin and TagMender pooled none of them)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugins_builtin" / "discogs"))

import discogs_mapping as dm  # noqa: E402


def release(titles):
    return {"tracklist": [{"type_": "track", "position": str(i + 1), "title": t} for i, t in enumerate(titles)]}


YOURS = [f"Song {i}" for i in range(16)]


class ORG4_PoolFits(unittest.TestCase):
    def test_as_many_tracks_fits(self):
        self.assertTrue(dm.pool_fits(YOURS, release([f"x{i}" for i in range(16)])))   # (as before)

    def test_a_vinyl_without_the_bonus_tracks_fits(self):
        self.assertTrue(dm.pool_fits(YOURS, release(YOURS[:13])))

    def test_a_deluxe_with_more_tracks_fits(self):
        self.assertTrue(dm.pool_fits(YOURS[:13], release(YOURS + ["Demo"])))

    def test_titles_match_without_bracketed_remarks_and_case(self):
        self.assertTrue(dm.pool_fits(["Breathe In", "Easy Way Out", "Phantoms"],
                                     release(["breathe in (LP Version)", "Easy Way Out", "Phantoms", "Dreamer"])))

    def test_a_single_or_one_track_promo_does_not(self):
        self.assertFalse(dm.pool_fits(YOURS, release(YOURS[:2])))
        self.assertFalse(dm.pool_fits(YOURS, release(YOURS[:1])))

    def test_another_album_under_the_master_does_not(self):
        self.assertFalse(dm.pool_fits(YOURS[:12], release([f"Live {i}" for i in range(13)])))
        # (yours inside a much longer release - a box, a compilation - is not the album either)
        self.assertFalse(dm.pool_fits(YOURS[:4], release(YOURS[:4] + [f"Other {i}" for i in range(20)])))

    def test_no_titles_keeps_any_version(self):
        self.assertTrue(dm.pool_fits([], release(["a"])))


class ORG4_PluginShares(unittest.TestCase):
    def test_the_plugin_uses_the_same_rule(self):
        plugin = Path(__file__).resolve().parents[2] / "picard-discogs-enrichment" / "discogs_decide.py"
        if not plugin.exists():
            self.skipTest("the plugin's checkout is not beside TagMender")
        self.assertIn("dm.pool_fits(titles, det)", plugin.read_text())


if __name__ == "__main__":
    unittest.main()
