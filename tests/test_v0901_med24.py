"""MED-24: a CD rip with one track trimmed after ripping is still told by its whole CD sectors."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from match_albums import CD_FRAME, audio_evidence  # noqa: E402


def info(samples, rate=44100, bits=16):
    return {"lossless": True, "rate": rate, "bits": bits, "samples": samples, "codec": "flac"}


class Med24(unittest.TestCase):
    def test_all_but_one_of_thirteen_whole(self):
        # XTC - Go 2: the first track 268 samples off, the other twelve whole sectors
        infos = [info(6826948)] + [info(CD_FRAME * (10000 + n)) for n in range(12)]
        self.assertTrue(audio_evidence(infos)["cd_frames"])

    def test_every_track_whole(self):
        self.assertTrue(audio_evidence([info(CD_FRAME * 9000), info(CD_FRAME * 7000)])["cd_frames"])

    def test_one_off_of_three_is_not_enough(self):
        infos = [info(CD_FRAME * 9000 + 5), info(CD_FRAME * 7000), info(CD_FRAME * 8000)]
        self.assertFalse(audio_evidence(infos)["cd_frames"])

    def test_two_off_is_not_a_cd_rip(self):
        infos = [info(CD_FRAME * 9000 + 5), info(CD_FRAME * 7000 + 9)] + [info(CD_FRAME * 8000)] * 4
        self.assertFalse(audio_evidence(infos)["cd_frames"])

    def test_hires_never(self):
        infos = [info(CD_FRAME * 9000, rate=96000, bits=24)] * 5
        self.assertFalse(audio_evidence(infos)["cd_frames"])


if __name__ == "__main__":
    unittest.main()
