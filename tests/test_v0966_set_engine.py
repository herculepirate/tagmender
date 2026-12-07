"""Accuracy wave C, engine side (2026-12-07): multi-disc sets (ARCHITECTURE_V2 6 decisions 14-19: a
wrong album is worse than none; wrong joins stay 0).
SET-1 / IDX-1 (F1): a set found by its discs' lengths with whole discs missing is taken when every
disc there agrees with its medium within the release index's own tolerance - the one that matched
it - not only when every length is within the matcher's tighter few seconds (a real rip's drift, an
MP3's delay); a length the index does not list compares with nothing. IDX-1 also reads an album
known from your own tags only (no release fitted, nothing of a database written).
Synthetic albums, mocked providers, a FakeDump index."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402

ARTIST = t10.ARTIST
WORDS = ("Alpha", "Beta", "Gamma", "Delta", "Omega")
# (five discs of four tracks, s: each disc its own; under three minutes the index allows 5 s a track,
# the matcher 3 s)
BOX = [(61, 92, 123, 154), (66, 97, 128, 159), (71, 102, 133, 164), (76, 107, 138, 169), (81, 112, 143, 174)]
DRIFT = 4.2                                       # (one track's drift: within the index's, beyond the matcher's)


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def box_release(gid, title="Gathered", media=BOX):
    return t10.release(gid, title, WORDS[:len(media)], barcode="",
                       lens={n: [s * 1000 for s in m] for n, m in enumerate(media)})


class F1Base(IDXBase):
    def box_disc(self, parent, name, k, shift=0.0, tracks=(2,), **tags):
        """Disc K of BOX as folder NAME under PARENT, its TRACKS (0-based) SHIFT s longer, tagged as an
        album of its own (WORDS[k]) unless TAGS say otherwise."""
        lens = list(BOX[k])
        for t in tracks:
            lens[t] = round(lens[t] + shift, 3)
        meta = dict(album=WORDS[k], albumartist=ARTIST, artist=ARTIST)
        meta.update(tags)
        for i, s in enumerate(lens):
            flac(parent / name, f"{i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i, title=f"{WORDS[k]} {i}",
                 track=str(i + 1), **meta)
        return parent / name


class SET1PresentDiscsAgree(F1Base):
    def plan(self, shift, tracks=(2,), missing=4):
        top = self.lib / ARTIST / "1999 - Gathered"
        for k in range(5):
            if k != missing:
                self.box_disc(top, f"0{k + 1} - {WORDS[k]} ({1970 + k})", k, shift if k == 2 else 0.0, tracks)
        (gid,) = self.build([("Gathered", BOX)])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid)]))
        return top, gid, eng.proposals(self.lib)

    def test_SET1_a_box_with_a_disc_missing_and_one_track_drifting_is_joined(self):
        top, gid, props = self.plan(DRIFT)
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.source_dir), ("identified", gid, str(top)), p.why)
        self.assertTrue(any("SET-1" in n for n in p.notes), p.notes)
        self.assertEqual(len(p.files), 16)

    def test_SET1_a_disc_beyond_the_index_tolerance_is_not_joined(self):
        # (two tracks 7 s off: not this disc by the index's own tolerance either - the set is not taken)
        _top, gid, props = self.plan(7.0, (1, 2))
        self.assertFalse(any(p.release_id == gid and len(p.files) == 16 for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])


class IDX1PresentDiscsAgree(F1Base):
    THREE = BOX[:3]

    def plan(self, shift, tracks=(2,)):
        """'Band J - Trio': discs 1 and 2 of a three-disc release (disc 3 missing), each in its disc folder,
        tagged with the album; disc 2's TRACKS SHIFT s off."""
        top = self.lib / "Stuff" / f"{ARTIST} - Trio"
        for k in range(2):
            self.box_disc(top, f"Disc {k + 1}", k, shift if k == 1 else 0.0, tracks, album="Trio",
                          discnumber=str(k + 1))
        (gid,) = self.build([("Trio", self.THREE)])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid, "Trio", self.THREE)]))
        return top, gid, eng.proposals(self.lib)

    def test_IDX1_a_set_with_a_disc_missing_and_one_track_drifting_is_identified(self):
        top, gid, props = self.plan(DRIFT)
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id), ("identified", gid), (p.reason, p.why))
        self.assertEqual(len(p.files), 8)

    def test_IDX1_a_disc_beyond_the_index_tolerance_is_not_identified(self):
        _top, gid, props = self.plan(7.0, (1, 2))
        self.assertFalse(any(p.status == "identified" and p.release_id == gid for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])


class IDX1KnownFromOwnTags(F1Base):
    def test_IDX1_an_album_known_from_its_own_tags_only_is_looked_up_by_content(self):
        # (c0658: the search finds another release of the title whose lengths do not compare - "album
        # known from your own tags", nothing written; its discs' lengths are the indexed release's)
        top = self.lib / "Stuff" / f"{ARTIST} - Trio"
        for k in range(2):
            for i, s in enumerate(BOX[k]):
                flac(top, f"{k + 1}-{i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i, title=f"{WORDS[k]} {i}",
                     track=str(i + 1), discnumber=str(k + 1), album="Trio", albumartist=ARTIST, artist=ARTIST)
        (gid,) = self.build([("Trio", BOX[:3])])
        other = [(200, 210, 220, 230), (240, 250, 260, 270)]
        eng = self.engine(t10.DiscHttp(mb=[box_release("other-trio", "Trio", other), box_release(gid, "Trio", BOX[:3])]))
        (p,) = eng.proposals(self.lib)
        self.assertEqual((p.status, p.release_id), ("identified", gid), (p.reason, p.why))
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)


class F1Helper(F1Base):
    def test_SET1_IDX1_present_discs_agree_within_the_index_tolerance(self):
        (gid,) = self.build([("Gathered", BOX)])
        ms = [[s * 1000 for s in d] for d in BOX]
        drift = [list(ms[2]), ms[0]]
        drift[0][2] += 4200
        self.assertTrue(engine._present_discs_agree(gid, drift, {0: 3, 1: 1}))
        far = [list(ms[2])]
        far[0][1] += 7000
        far[0][2] += 7000
        self.assertFalse(engine._present_discs_agree(gid, far, {0: 3}))
        # (a disc not mapped, a disc aligned with a track missing: never)
        self.assertFalse(engine._present_discs_agree(gid, [ms[0], ms[1]], {0: 1}))
        self.assertFalse(engine._present_discs_agree(gid, [ms[0][:3]], {0: 1}, {0: {"missing": 4}}))
        # (a file too many first, aligned: compared without it)
        self.assertTrue(engine._present_discs_agree(gid, [[30000] + ms[0]], {0: 1}, {0: {"extra": 0}}))
        # (the wrong medium)
        self.assertFalse(engine._present_discs_agree(gid, [ms[0]], {0: 2}))


if __name__ == "__main__":
    unittest.main()
