# Wave C, names side (docs/MATCHING_RULES.md): how folder names are read for the search.
# FLD-3: a folder name written with underscores for spaces ("Band_Q_-_Red_Shoes_(Disc_1)") is read
# as if spaced - its artist, title and disc marker as any other folder name's; titles in the tags
# stay as they are.
# Synthetic silent files in temporary folders, made-up names; no network, no library.
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402


def flac(path, secs, **meta):
    path.parent.mkdir(parents=True, exist_ok=True)
    tags = sum((["-metadata", f"{k}={v}"] for k, v in meta.items()), [])
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                    "-t", str(secs), "-sample_fmt", "s16", *tags, str(path), "-y"], check=True)


class FLD3_UnderscoreNames(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tm-fld3-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_FLD3_spaced_name(self):
        self.assertEqual(ma.spaced_name("Band_Q_-_Red_Shoes_(Disc_1)"), "Band Q - Red Shoes (Disc 1)")
        self.assertEqual(ma.spaced_name("Red_Shoes"), "Red Shoes")
        # (a name with spaces keeps its underscores, but "_-_" is its separator still)
        self.assertEqual(ma.spaced_name("my_song mix"), "my_song mix")
        self.assertEqual(ma.spaced_name("Band Q_-_Red Shoes"), "Band Q - Red Shoes")
        self.assertEqual(ma.spaced_name("Red Shoes"), "Red Shoes")
        self.assertEqual(ma.spaced_name("CD_1"), "CD 1")
        self.assertEqual(ma.spaced_name("2007"), "2007")

    def test_FLD3_folder_reading_of_an_underscore_name(self):
        self.assertEqual(ma.folder_reading("Band_Q_-_Red_Shoes"), ("Band Q", "Red Shoes", 0))
        self.assertEqual(ma.folder_artist_of("Band_Q_-_Red_Shoes", "Red Shoes"), "Band Q")
        self.assertEqual(ma._folder_title_of("Band_Q_-_Red_Shoes_CD1", "", "Band Q"), "Red Shoes")

    def test_FLD3_untagged_disc_folder_read_as_artist_and_title(self):
        d = self.tmp / "Red Shoes (2LP Box Set)" / "Band_Q_-_Red_Shoes_(Disc_1)"
        for k, s in enumerate((21, 34, 27)):
            flac(d / f"Track {k + 1:02d}.flac", s)
        a = ma.read_album(d, d.parent.name, d.name)
        self.assertNotIn("_", a["title"])
        reading = a.get("folder_reading") or {}
        self.assertEqual(reading.get("artist"), "Band Q", a.get("folder_reading"))
        self.assertTrue(mc.fold(reading.get("title") or "").startswith("red shoes"), reading)
        self.assertEqual(a["folder"], "Band_Q_-_Red_Shoes_(Disc_1)")      # (the name itself kept)

    def test_FLD3_tag_titles_with_underscores_stay(self):
        d = self.tmp / "Band Q" / "Red_Shoes"
        for k, s in enumerate((21, 34, 27)):
            flac(d / f"{k + 1:02d}.flac", s, album="snake_case_title", artist="Band Q", track=str(k + 1))
        a = ma.read_album(d, d.parent.name, d.name)
        self.assertEqual(a["title"], "snake_case_title")
        self.assertEqual(a["folder_title"], "Red Shoes")


if __name__ == "__main__":
    unittest.main()
