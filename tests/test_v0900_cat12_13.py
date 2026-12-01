"""Enya - Watermark (WEA 25P2-2465, Japan 1989): the folder's Japanese catalogue number was not
read (CAT-12), and the rip log's path "F:\\FLAC (bruk67)\\Enya (FLAC)\\1988 - Watermark (...)\\"
gave "bruk67", the ripper's library folder, as the copy's catalogue number (CAT-13)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402


class CAT12_JapaneseNumbers(unittest.TestCase):
    def test_read_from_the_folder_name(self):
        self.assertEqual(mc.catno_hints("1988 - Watermark (WEA 25P2-2465, Japan 1989)"), ["25P2-2465"])
        self.assertEqual(mc.catno_hints("Aja [CP32-5013]"), ["CP32-5013"])
        self.assertEqual(mc.catno_hints("Thriller (Epic 25·3P-399)"), ["25·3P-399"])

    def test_no_resolution_or_count(self):
        for name in ("Album (24-96)", "Album [2014 RM]", "Album [2CD]", "Album (FLAC 1-2)"):
            self.assertEqual(mc.catno_hints(name), [], name)


class CAT13_OnlyTheAlbumsFolder(unittest.TestCase):
    def test_the_rippers_library_folder_is_no_number(self):
        log = ("Used output format : User Defined Encoder\n"
               "     Filename F:\\FLAC (bruk67)\\Enya (FLAC)\\1988 - Watermark (WEA 25P2-2465, Japan 1989)"
               "\\Enya - Watermark.wav\n")
        self.assertEqual(ma._path_codes(log, "Enya - Watermark"), ["25P2-2465"])

    def test_above_a_disc_folder(self):
        log = "     Filename D:\\Rips (abc12)\\Metal Mind [Poland, MASS CD 1491 DG]\\CD1\\01 Track.wav\n"
        self.assertEqual(ma._path_codes(log, "x"), ["MASS 1491"])


if __name__ == "__main__":
    unittest.main()
