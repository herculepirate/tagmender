"""Wave B review, engine side (2026-12-07; ARCHITECTURE_V2 6 decision 17): lengths with a track
missing or a file too many prove nothing alone. No length tolerance tells a rip of the release from
another performance of its tracklist (a 1.5 %+0.3 s bound refused another performance only for short
tracks, and refused the benchmark's own drift and vinyl rips about half the time), so an IDX-1 content
hit that is ALIGNED is written only when the files' or folder's names agree with it (Engine.
_names_agree) or the files carry its release ID - on every path: the release's read (_forced, album
only) and the album-wide fallback (_content_album_wide). An exact hit needs seven tracks or agreeing
names (decision 16).
Synthetic albums, mocked providers."""
import sys
import unittest
from pathlib import Path

from mutagen.flac import FLAC

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0960_idx1_content_blocked as idx  # noqa: E402
import test_v0961_wa_review_engine as wa  # noqa: E402
import test_v0963_idx1_content_proof as pr  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import plan as pl  # noqa: E402

setUpModule, tearDownModule = pr.setUpModule, pr.tearDownModule

TEN = pr.TEN                                              # (about a minute and a half each, s)
TEN4 = (232, 251, 244, 229, 262, 238, 247, 255, 241, 236)  # (about four minutes each, s)
SIX4 = TEN4[:6]
NINE = wa.NINE


def vinyl(i, s):
    """A vinyl rip at one speed (+0.5 %), the run-out of each side's last track (5 and 10) 4 s long."""
    return 0.005 * s + (4.0 if i in (3, 8) else 0) + (1.0 if i in (0, 4) else 0)


class IDX1AlignedNoNames(pr.IDXProof):
    folder = property(lambda self: self.lib / "Stuff" / "unknown rip")

    def test_IDX1_aligned_short_tracks_another_performance_no_names_write_nothing(self):
        _gid, p, a = self.run_case(self.folder, pr.nine_of(TEN, lambda i, s: 1.9 if i % 2 else -1.9), TEN)
        self.assertNothingWritten(p, a)

    def test_IDX1_aligned_four_minute_tracks_another_performance_no_names_write_nothing(self):
        # (each track 1.9 s off either way: within 1.5 % of a four-minute track - the old rip-noise
        # rule took it)
        _gid, p, a = self.run_case(self.folder, pr.nine_of(TEN4, lambda i, s: 1.9 if i % 2 else -1.9), TEN4)
        self.assertNothingWritten(p, a)

    def test_IDX1_aligned_four_minute_tracks_three_seconds_off_no_names_write_nothing(self):
        _gid, p, a = self.run_case(self.folder, pr.nine_of(TEN4, lambda i, s: 2.9 if i % 2 else -2.9), TEN4)
        self.assertNothingWritten(p, a)

    def test_IDX1_aligned_tracks_at_another_speed_no_names_write_nothing(self):
        # (decision 16 took this - "vinyl speed passes": withdrawn by decision 17)
        _gid, p, a = self.run_case(self.folder, pr.nine_of(TEN, lambda i, s: 0.012 * s), TEN)
        self.assertNothingWritten(p, a)

    def test_IDX1_aligned_tracks_drifting_no_names_write_nothing(self):
        # (decision 16 took this - "proportional drift passes": withdrawn by decision 17)
        _gid, p, a = self.run_case(self.folder, pr.nine_of(TEN, lambda i, s: (0.008 if i % 2 else -0.008) * s), TEN)
        self.assertNothingWritten(p, a)

    def test_IDX1_aligned_vinyl_rip_with_run_out_no_names_write_nothing(self):
        _gid, p, a = self.run_case(self.folder, pr.nine_of(TEN, vinyl), TEN)
        self.assertNothingWritten(p, a)

    def test_IDX1_six_exact_tracks_and_a_file_too_many_no_names_write_nothing(self):
        # (CONTENT_EXACT_MIN_TRACKS: six compared tracks; aligned besides - names needed either way)
        _gid, p, a = self.run_case(self.folder, list(SIX4) + [41], SIX4)
        self.assertNothingWritten(p, a)

    def test_IDX1_eight_aligned_tracks_album_wide_no_names_write_nothing(self):
        # (the album-wide fallback, _content_album_wide: eight compared tracks no longer enough)
        _gid, p, a = self.run_case(self.folder, list(NINE[:4] + NINE[5:]), NINE)
        self.assertNothingWritten(p, a)


class IDX1AlignedWithNames(pr.IDXProof):
    def test_IDX1_aligned_tracks_whose_folder_names_the_album_are_written(self):
        files = pr.nine_of(TEN4, lambda i, s: 1.9 if i % 2 else -1.9)
        gid, p, _a = self.run_case(self.lib / "Stuff" / "Miles Davis - Ten Pieces", files, TEN4, title="Ten Pieces")
        self.assertTaken(gid, p)

    def test_IDX1_aligned_vinyl_rip_with_run_out_whose_folder_names_the_album_is_written(self):
        gid, p, _a = self.run_case(self.lib / "Stuff" / "Miles Davis - Ten Pieces", pr.nine_of(TEN, vinyl), TEN,
                                   title="Ten Pieces")
        self.assertTaken(gid, p)

    def test_IDX1_eight_aligned_tracks_whose_folder_names_the_album_are_written_album_wide(self):
        folder = self.lib / "Stuff" / "Miles Davis - Nine Pieces"
        gid, p, a = self.run_case(folder, list(NINE[:4] + NINE[5:]), NINE, title="Nine Pieces")
        self.assertEqual((p.status, p.tier, p.release_id), ("identified", "album_only", ""), (p.reason, p.why))
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), [idx.index_group(gid)])

    def with_release_id(self, folder, mine, lens):
        """MINE (s) untagged in FOLDER, each file carrying the release ID of the one release of LENS."""
        for i, s in enumerate(mine):
            flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        (gid,) = self.build([("Pieces", [lens])])
        for f in sorted(folder.glob("*.flac")):
            t = FLAC(f)
            t["musicbrainz_albumid"] = gid
            t.save()
        eng = self.engine(wa.NoSearchHttp(mb=[idx.mb(gid, "Pieces", [lens])]))
        p = eng.proposals(self.lib)[0]
        a = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        return gid, p, a

    def test_IDX1_aligned_untagged_names_but_the_files_carry_its_release_id_are_written(self):
        gid, p, a = self.with_release_id(self.lib / "Stuff" / "unknown rip",
                                         pr.nine_of(TEN, lambda i, s: 1.9 if i % 2 else -1.9), TEN)
        self.assertTaken(gid, p)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), [idx.index_group(gid)])

    def test_IDX1_seven_aligned_tracks_carrying_its_release_id_are_written_album_wide(self):
        # (under CONTENT_WIDE_MIN_TRACKS: the release ID stands in for names on the album-wide path too)
        gid, p, a = self.with_release_id(self.lib / "Stuff" / "unknown rip", list(wa.EIGHT[:4] + wa.EIGHT[5:]),
                                         wa.EIGHT)
        self.assertTaken(gid, p)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), [idx.index_group(gid)])

    def test_IDX1_the_rip_noise_rule_is_gone(self):
        # (decision 17 replaced it; nothing reads a length tolerance for aligned hits any more)
        for name in ("CONTENT_RIP_REL", "CONTENT_RIP_SLACK_MS", "_off_rip_noise"):
            self.assertFalse(hasattr(engine, name), name)


class IDX1ExactSeven(pr.IDXProof):
    folder = property(lambda self: self.lib / "Stuff" / "unknown rip")

    def test_IDX1_seven_exact_tracks_no_names_still_written(self):
        gid, p, _a = self.run_case(self.folder, pr.SEVEN, pr.SEVEN)
        self.assertTaken(gid, p)
        self.assertEqual(p.release_id, gid)

    def test_IDX1_six_exact_tracks_no_names_write_nothing(self):
        _gid, p, a = self.run_case(self.folder, pr.SIX, pr.SIX)
        self.assertNothingWritten(p, a)


if __name__ == "__main__":
    unittest.main()
