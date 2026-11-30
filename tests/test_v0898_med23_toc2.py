# MED-23, TOC-2 (docs/MATCHING_RULES.md): a vinyl rip told by a vinyl-only ripper in its folder name
# ("(PBTHAL)", whose 16/44.1 versions are cut to whole CD sectors) or by the folder it is in
# ("Rush[LP]/Rush - Permanent Waves (1980)"); no CD table of contents fits hi-res audio (fre:ac
# writes a CDTOC from the cue sheet of a 24/192 vinyl image: a disc ID of no disc).
# Synthetic files only: no network.
import os as _os, tempfile as _tempfile  # noqa: E401
_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
_os.environ.setdefault("TAGMENDER_TAGGER_INI", "/nonexistent")

import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_engine import Base  # noqa: E402
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

# six tracks, as a CD's TOC: "1 N leadout offset1 .. offsetN" (sectors)
TOC = "1 2 30150 150 15150"


def tracks(bits, rate, secs=(200.0, 200.0)):
    return [{"lossless": True, "bits": bits, "rate": rate, "samples": int(s * rate), "secs": s} for s in secs]


class MED23VinylRipper(unittest.TestCase):
    def test_MED23_a_vinyl_only_ripper_in_the_folder_name(self):
        for name in ("Rush - Grace Under Pressure (PBTHAL)", "Rush - Moving Pictures [pbthal 24-96]"):
            self.assertEqual(mc.media_hint(name), "vinyl", name)
            self.assertTrue(mc.folder_says_vinyl(name), name)

    def test_MED23_not_a_word_inside_another(self):
        self.assertEqual(mc.media_hint("Rush - Grace Under Pressure (PBTHALS2)"), "")


class MED23ParentFolder(Base):
    def read(self, d):
        return ma.read_album(d, d.parent.name, d.name)

    def test_MED23_the_folder_it_is_in_says_vinyl(self):
        d = self.album("Rush[LP]", "Permanent Waves", folder="Rush - Permanent Waves (1980)")
        a = self.read(d)
        self.assertEqual(a["media_hint"], "vinyl")
        self.assertEqual(a["media_hint_from"], "the folder it is in (Rush[LP])")

    def test_MED23_a_parent_naming_nothing_or_a_cd_too_says_nothing(self):
        for parent in ("Rush", "Rush [CD+LP]"):
            with self.subTest(parent=parent):
                d = self.album(parent, "Signals", folder="Rush - Signals")
                self.assertEqual(self.read(d)["media_hint"], "", parent)

    def test_MED23_the_album_folder_name_comes_first(self):
        d = self.album("Rush[LP]", "Hold Your Fire", folder="Rush - Hold Your Fire [CD]")
        self.assertEqual(self.read(d)["media_hint"], "cd")


class TOC2HiResAudio(unittest.TestCase):
    def test_TOC2_no_cd_toc_fits_hi_res_audio(self):
        self.assertFalse(ma.toc_fits_audio(TOC, tracks(24, 192000)))
        self.assertFalse(ma.toc_fits_audio(TOC, tracks(16, 96000)))
        self.assertFalse(ma.toc_fits_slots("1 3 45150 150 15150 30150", [dict(t, num=n) for n, t in
                                                                          enumerate(tracks(24, 96000), 1)]))

    def test_TOC2_cd_audio_still_fits(self):
        self.assertTrue(ma.toc_fits_audio(TOC, tracks(16, 44100)))


if __name__ == "__main__":
    unittest.main()
