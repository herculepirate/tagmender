# Wave C, names side (docs/MATCHING_RULES.md): how folder names are read for the search.
# FLD-3: a folder name written with underscores for spaces ("Band_Q_-_Red_Shoes_(Disc_1)") is read
# as if spaced - its artist, title and disc marker as any other folder name's; titles in the tags
# stay as they are.
# TRK-10b: two files of one folder whose track numbers differ are never one track saved twice by
# their title and length alone ("4-Track 01" and "10-Track 01", 0.03 s apart: two discs' first
# tracks named by number) - only the same audio (its checksum) makes them one; every file of the
# folder is in the album or listed as a copy left out.
# FLD-4: a folder name of several " - " parts ("A - B - C - Album") is split where its parts best
# agree with the files' own artist and album tags, not always at its first " - ".
# Synthetic silent files in temporary folders, made-up names; no network, no library.
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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


class FLD4_BestSplit(unittest.TestCase):
    NAME = "(2011) Singer A - Singer B - Singer C - Great Voices Of All Tim"

    def test_FLD4_folder_title_split_where_the_tags_agree(self):
        ft = ma._folder_title_of(self.NAME, "Great Voicess Of All Time", "Singer A / Singer B / Singer C")
        self.assertEqual(ft, "Great Voices Of All Tim")

    def test_FLD4_one_artist_tag_still_split_by_the_title(self):
        self.assertEqual(ma._folder_title_of(self.NAME, "Great Voicess Of All Time", "Singer A"),
                         "Great Voices Of All Tim")

    def test_FLD4_folder_artist_split_where_the_title_agrees(self):
        self.assertEqual(ma.folder_artist_of(self.NAME, "Great Voices Of All Time"),
                         "Singer A - Singer B - Singer C")

    def test_FLD4_first_split_when_nothing_tells(self):
        # (no tag to compare: the first " - " as before; a title with " - " of its own stays whole)
        self.assertEqual(ma.folder_artist_of("Band Q - Red Shoes - Live", ""), "Band Q")
        self.assertEqual(ma._folder_title_of("Band Q - Red Shoes - Live", "Red Shoes - Live", "Band Q"), "")
        self.assertEqual(ma._folder_title_of("Band Q - Part One - Part Two", "", "Band Q"), "Part One - Part Two")


class QRY5_EditionSuffix(unittest.TestCase):
    # (pinned, no change: a box's format suffix is already off the folder's title and off both
    # sides of title_sim; a title that is only "Box Set" stays)
    def test_QRY5_box_set_suffix_off_the_folder_title(self):
        self.assertEqual(ma._folder_title_of("Red Shoes Collection (10CD Box Set)", "Other", "Band Q"),
                         "Red Shoes Collection")
        self.assertEqual(mc.title_sim("Red Shoes Collection (10CD Box Set)", "Red Shoes Collection"), 1.0)
        self.assertEqual(mc.search_title("Box Set"), "Box Set")


_READ_FILE = ma.read_file


def read_without_md5(path, before=None):
    """read_file as for a FLAC whose encoder left the audio checksum empty (the benchmark's)."""
    i = _READ_FILE(path, before)
    i["audio_md5"] = 0
    return i


class TRK10b_NumberedApart(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tm-trk10b-"))
        p = mock.patch.object(ma, "read_file", read_without_md5)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_TRK10b_same_title_and_length_other_numbers_are_both_kept(self):
        d = self.tmp / "Band Q - Box"
        for name, secs in (("4-Track 01", 20.0), ("10-Track 01", 20.03), ("4-Track 02", 31), ("10-Track 02", 44)):
            flac(d / f"{name}.flac", secs)
        a = ma.read_album(d, d.parent.name, d.name)
        names = sorted(Path(t["path"]).name for t in a["tracks"])
        self.assertEqual(names, sorted(p.name for p in d.iterdir()), a["dropped_tracks"])
        self.assertEqual(a["dropped_tracks"], [])

    def test_TRK10b_every_file_is_in_the_album_or_listed_dropped(self):
        d = self.tmp / "Band Q - Red Shoes"
        flac(d / "01 - Song.flac", 20.0, title="Song", track="1")
        shutil.copy2(d / "01 - Song.flac", d / "01 - Song (1).flac")       # (a copy: one of them listed)
        flac(d / "05 - Song.flac", 20.02, title="Song", track="5")          # (another number: kept)
        a = ma.read_album(d, d.parent.name, d.name)
        seen = sorted([Path(t["path"]).name for t in a["tracks"]] + list(a["dropped_tracks"]))
        self.assertEqual(seen, sorted(p.name for p in d.iterdir()))
        self.assertEqual(len(a["dropped_tracks"]), 1)
        self.assertIn("05 - Song.flac", [Path(t["path"]).name for t in a["tracks"]])


if __name__ == "__main__":
    unittest.main()
