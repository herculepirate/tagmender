"""Accuracy wave B, engine side (2026-12-07): a wrong album written is worse than an unresolved one
(ARCHITECTURE_V2 6 decision 14).
IDX-1: an index hit by lengths alone, no names agreeing with it, is taken only when chance cannot
explain it - an exact hit of fewer than seven tracks (random real lengths of six tracks find an exact
hit ~1.3% of the time on the real index) or an aligned hit of fewer than eight needs the files' or
folder's album and artist to agree (Engine._names_agree); and every compared track within a rip's
noise of the release's (a speed off - a vinyl rip, proportional drift - allowed), never each track
seconds off either way as another performance of the same tracklist is.
Synthetic albums, mocked providers."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0960_idx1_content_blocked as idx  # noqa: E402
import test_v0961_wa_review_engine as wa  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import plan as pl  # noqa: E402

SIX, SEVEN, EIGHT, NINE = wa.SIX, wa.SEVEN, wa.EIGHT, wa.NINE


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


class IDXProof(IDXBase):
    def run_case(self, folder, files_s, lens, title="Pieces", **tags):
        """FILES_S (seconds, float) in FOLDER, the index holding one release of LENS: the plan."""
        for i, s in enumerate(files_s):
            flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i, **tags)
        (gid,) = self.build([(title, [lens])])
        h = wa.NoSearchHttp(mb=[idx.mb(gid, title, [lens])])
        eng = self.engine(h)
        props = eng.proposals(self.lib)
        a = pl.build(props, eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        return gid, props[0], a

    def assertNothingWritten(self, p, a):
        self.assertFalse(any("IDX-1" in n for n in p.notes or ()), (p.status, p.notes, p.why))
        for fe in a["files"]:
            ch = fe.get("changes") or {}
            for k in ("musicbrainz_releasegroupid", "musicbrainz_albumid", "album"):
                self.assertNotIn(k, ch, ch)

    def assertTaken(self, gid, p):
        self.assertEqual(p.status, "identified", (p.reason, p.notes))
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)


class IDX1ExactFewTracks(IDXProof):
    def test_IDX1_six_untagged_tracks_exact_hit_no_names_write_nothing(self):
        _gid, p, a = self.run_case(self.lib / "Stuff" / "unknown rip", SIX, SIX)
        self.assertNothingWritten(p, a)

    def test_IDX1_six_tracks_exact_hit_whose_folder_names_the_album_are_identified(self):
        gid, p, _a = self.run_case(self.lib / "Stuff" / "Miles Davis - Six Pieces", SIX, SIX, title="Six Pieces")
        self.assertTaken(gid, p)
        self.assertEqual(p.release_id, gid)

    def test_IDX1_seven_untagged_tracks_exact_hit_are_identified(self):
        gid, p, _a = self.run_case(self.lib / "Stuff" / "unknown rip", SEVEN, SEVEN)
        self.assertTaken(gid, p)
        self.assertEqual(p.release_id, gid)

    def test_IDX1_six_untagged_tracks_the_last_of_seven_missing_write_nothing(self):
        # (an aligned hit, the release's own read taking the track missing: chance, six tracks)
        _gid, p, a = self.run_case(self.lib / "Stuff" / "unknown rip", SIX, SEVEN)
        self.assertNothingWritten(p, a)


# (ten tracks of about a minute and a half, s: the files hold nine of them, the fifth missing)
TEN = (82, 95, 88, 99, 91, 84, 97, 86, 93, 90)


def nine_of(lens, shift):
    """TEN less its fifth track, each length moved by SHIFT(i, length) seconds."""
    mine = list(lens[:4]) + list(lens[5:])
    return [round(s + shift(i, s), 3) for i, s in enumerate(mine)]


class IDX1RipNoise(IDXProof):
    folder = property(lambda self: self.lib / "Stuff" / "unknown rip")

    def test_IDX1_aligned_tracks_each_seconds_off_either_way_write_nothing(self):
        # (another performance of the tracklist: each track 1.9 s off, either way, no names agreeing)
        files = nine_of(TEN, lambda i, s: 1.9 if i % 2 else -1.9)
        _gid, p, a = self.run_case(self.folder, files, TEN)
        self.assertNothingWritten(p, a)

    def test_IDX1_aligned_tracks_at_another_speed_are_still_taken(self):
        # (a vinyl rip: every track 1.2% long - proportional, a turntable's speed)
        gid, p, _a = self.run_case(self.folder, nine_of(TEN, lambda i, s: 0.012 * s), TEN)
        self.assertTaken(gid, p)

    def test_IDX1_aligned_tracks_drifting_within_a_rips_noise_are_still_taken(self):
        # (a rip's drift: each track 0.8% off, either way)
        gid, p, _a = self.run_case(self.folder, nine_of(TEN, lambda i, s: (0.008 if i % 2 else -0.008) * s), TEN)
        self.assertTaken(gid, p)

    def test_IDX1_aligned_tracks_seconds_off_whose_folder_names_the_album_are_taken(self):
        files = nine_of(TEN, lambda i, s: 1.9 if i % 2 else -1.9)
        gid, p, _a = self.run_case(self.lib / "Stuff" / "Miles Davis - Ten Pieces", files, TEN, title="Ten Pieces")
        self.assertTaken(gid, p)


if __name__ == "__main__":
    unittest.main()
