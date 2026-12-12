# TagMender 0.9.41, decision 62 (its review, 2026-12-12): a set found by its folder's name (DSC-24) over files
# an earlier job of TagMender's tagged with its own guess. The album-only write of a search (Engine.identify)
# takes that guess back as SET-1's and IDX-1's album-only writes do (TAG-3), or keeps its mark - never the
# guessed release ID, label and catalogue number left with the mark gone, read next time as "the release your
# files name". Synthetic fixtures only (tests/test_v0985_great_sessions.py's case).
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_v0985_great_sessions as gs  # noqa: E402  (isolates XDG dirs first)
import test_v0985_box_r3 as r3  # noqa: E402
import engine  # noqa: E402
import exclusions  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402


class DSC24_TAG3_OwnGuessInASet(r3._Runs):
    def http(self, gids):
        return gs.BusyMB(mb=self.releases(gids), discids=gs.DSC24_SetNamedByItsFolder.singles_answered(self, gids), dg=[gs.dg_box()],
                         search=True)

    def one_set(self, gids):
        props = self.props(self.http(gids))
        self.assertEqual([(len(p.files), pl.tier_of(p), p.release_id) for p in props], [(12, "album_only", "")],
                         self.written(props))
        self.assertEqual({t["album"][0] for t in props[0].targets}, {gs.SET})
        return props[0]

    def test_DSC24_PRF1_a_guess_no_job_history_shows_keeps_its_mark(self):
        top = self.great_sessions()
        gids = gs.build(self.tmp)
        gs.DSC24_SetNamedByItsFolder.tag_as_the_case(self, top, gids["enigma"])
        files = sorted((top / gs.DISCS[2][0]).glob("*.flac")) + sorted((top / gs.DISCS[3][0]).glob("*.flac"))
        for run in (1, 2, 3):
            self.one_set(gids)
            self.apply(self.http(gids))
            for f in files:
                self.assertEqual((self.own(f)["musicbrainz_albumid"], self.mark(f)), ([gids["enigma"]], "inferred"),
                                 (run, f))
                self.assertEqual(tagio.read(str(f))["album"], [gs.SET], run)
            self.assertEqual(engine._files_named(files), set(), run)
        self.assertEqual(self.changes(self.http(gids)), set())

    def test_DSC24_TAG3_a_guess_in_the_job_history_is_taken_back(self):
        # (0.9.40's own job: "Enigma" by lengths over CD2 and CD3, before SET-0's numbering and SET-3 refused it)
        top = self.great_sessions()
        gids = gs.build(self.tmp)
        files = sorted((top / gs.DISCS[2][0]).glob("*.flac")) + sorted((top / gs.DISCS[3][0]).glob("*.flac"))
        with r3.as_0940(), mock.patch.object(engine, "_numbered_against", return_value=""), \
                mock.patch.object(engine, "_disc_ids_against", return_value=""), \
                mock.patch.object(engine, "_discs_log_ids", side_effect=lambda discs: [None] * len(discs)):
            self.apply(gs.BusyMB(mb=self.releases(gids), discids={}))
        self.assertEqual({(self.own(f).get("musicbrainz_albumid") or [""])[0] for f in files}, {gids["enigma"]})
        self.assertEqual({self.mark(f) for f in files}, {"inferred"})
        p = self.one_set(gids)
        self.assertTrue(any("TAG-3" in n and "taken back" in n for n in p.notes), p.notes)
        self.apply(self.http(gids))
        for f in files:
            self.assertEqual(self.own(f), {}, f)
            self.assertEqual(self.mark(f), "original", f)
        for run in (2, 3):
            self.one_set(gids)
            self.assertEqual(self.changes(self.http(gids)), set(), run)

    def test_DSC24_the_numbers_are_judged_by_the_files_tags_in_any_format(self):
        # (MP3 and M4A: the scan's metas name the field otherwise ("musicbrainz album id"), so the job history's
        # check is made on the tags as tagio reads them, as _files_named does)
        top = self.great_sessions()
        gid = "ef107a09-9d28-4193-b08b-fa57d03d9765"
        gs.DSC24_SetNamedByItsFolder.tag_as_the_case(self, top, gid)
        dirs = sorted(d for d in top.iterdir() if d.is_dir())
        found = {d: sorted(d.glob("*.flac")) for d in dirs}
        files = [f for d in dirs for f in found[d]]
        metas = {f: {("musicbrainz album id" if k == "musicbrainz_albumid" else k): v
                     for k, v in exclusions.read_meta(f).items()} for f in files}
        wrote = {"musicbrainz_albumid": ((), (gid,))}
        with mock.patch.object(ma, "tagmender_pressing_writes", side_effect=lambda fs, **k: {str(f): wrote for f in fs}):
            self.assertEqual(engine.release_set_shape(top, dirs, files, engine.album_keys(files, top, metas), metas,
                                                      found), "discs")


if __name__ == "__main__":
    unittest.main()
