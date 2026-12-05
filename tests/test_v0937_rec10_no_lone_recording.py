"""REC-10: no file is left with a MusicBrainz recording ID and no release ID - Picard moves such a
file out of its album into its "[standalone recordings]", and saving it there writes that as its
album (user, 2026-12-05). Real FLAC files (MUSICBRAINZ_TRACKID is the recording ID), planned by
plan.build: the recording ID planned without a release ID is not written; one TagMender's own job
left is taken off, also below the replace threshold; one you or another tagger wrote stays."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolated settings and state)
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402

REC, ALB = "musicbrainz_recordingid", "musicbrainz_albumid"
R1 = "8bd9f407-9b3f-4cb7-b9f4-03ca8bedfd71"
A1 = "85f62c3f-846c-4dea-bc3c-7bc3d626df15"


class Rec10(te.Base):
    def plan(self, target, conf=60.0, own=None, **file_tags):
        d = self.album("Band R", "Album R", n=2, **file_tags)
        files = sorted(str(f) for f in d.glob("*.flac"))
        prop = pl.Proposal(source_dir=str(d), files=files, targets=[dict(target) for _ in files],
                           status="identified", tier="album_only", provider="discogs", confidence=conf,
                           margin=50.0, evidence=["x"], release={"album": ["Album R"], "albumartist": ["Band R"]})
        eng = self.engine(te.FakeHttp())
        with mock.patch.object(ma, "tagmender_left", return_value=own):
            a = pl.build([prop], eng.profile)["albums"][0]
        return [fe.get("changes") or {} for fe in a["files"]], files

    def test_the_files_tag_is_read_as_the_recording_id(self):
        d = self.album("Band R", "Album X", n=1, MUSICBRAINZ_TRACKID=R1)
        self.assertEqual(tagio.read(next(d.glob("*.flac"))).get(REC), [R1])

    def test_a_recording_id_planned_without_a_release_id_is_not_written(self):
        changes, _f = self.plan({"album": ["Album R"], REC: [R1], "acoustid_id": ["ac-1"]})
        for ch in changes:
            self.assertNotIn(REC, ch)
            self.assertEqual(ch.get("acoustid_id"), ["ac-1"])      # (its AcoustID ID is written)

    def test_with_its_release_id_it_is_written(self):
        changes, _f = self.plan({"album": ["Album R"], REC: [R1], ALB: [A1]}, conf=100.0)
        for ch in changes:
            self.assertEqual((ch.get(REC), ch.get(ALB)), ([R1], [A1]))

    def test_tagmenders_own_lone_recording_id_is_taken_off_below_the_threshold_too(self):
        changes, _f = self.plan({"album": ["Album R"]}, conf=60.0, own=(R1,), MUSICBRAINZ_TRACKID=R1)
        for ch in changes:
            self.assertIn(REC, ch)
            self.assertIsNone(ch[REC])

    def test_one_you_or_another_tagger_wrote_stays(self):
        changes, _f = self.plan({"album": ["Album R"]}, own=None, MUSICBRAINZ_TRACKID=R1)
        for ch in changes:
            self.assertNotIn(REC, ch)
        # (TagMender left another value, changed since: yours now)
        changes, _f = self.plan({"album": ["Album R"]}, own=("other",), MUSICBRAINZ_TRACKID=R1)
        for ch in changes:
            self.assertNotIn(REC, ch)

    def test_a_file_keeping_its_release_id_keeps_its_recording_id(self):
        changes, _f = self.plan({"album": ["Album R"]}, own=(R1,), MUSICBRAINZ_TRACKID=R1, MUSICBRAINZ_ALBUMID=A1)
        for ch in changes:
            self.assertNotIn(REC, ch)


if __name__ == "__main__":
    unittest.main()


class TagmenderLeft(unittest.TestCase):
    """REC-10: which recording ID TagMender's own job left - never one a job only kept."""

    def left(self, before, after):
        with mock.patch.object(ma, "_own_index", return_value={}), \
                mock.patch.object(ma, "_OWN_INDEX", [None, {}, {str(F): ("f", "d", {REC: (before, after)}, False)}]):
            return ma.tagmender_left(F, REC)

    def test_a_value_it_wrote(self):
        self.assertEqual(self.left((), (R1,)), (R1,))
        self.assertEqual(self.left(("old",), (R1,)), (R1,))

    def test_a_value_it_kept_is_yours(self):
        self.assertIsNone(self.left((R1,), (R1,)))

    def test_no_history(self):
        with mock.patch.object(ma, "_own_index", return_value={}), \
                mock.patch.object(ma, "_OWN_INDEX", [None, {}, {}]):
            self.assertIsNone(ma.tagmender_left(F, REC))


F = Path("/music/Band/2020 - Album/01.flac")
