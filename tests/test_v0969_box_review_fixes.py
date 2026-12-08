"""Wave C review's findings (2026-12-07), fixed in wave D: a wrong album is worse than none.
F4 (R1): a "Disc N" folder placed on its name as the release's disc N compared its track count and
running time only - another recording of as many tracks, its lengths permuted, became disc 4 at tier
exact. Now track by track (_named_disc_agrees: the index's per-track tolerance, a record side's first
and last track a run-in longer), never on a medium listing no lengths; a placed disc needs names
that agree on IDX-1 (decision 17) and is compared again by _present_discs_agree.
F1 (R2): "a few discs missing" is a fifth at most of five discs or more (decision 23) - one of three
or four missing is a partial box, confirmed by every length only (_few_missing), on SET-1 and IDX-1.
Synthetic albums, mocked providers, a FakeDump index."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0966_set_engine as s  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402

BOX4 = s.BOX[:4]
OTHER = tuple(reversed(s.BOX[3]))          # (169, 138, 107, 76): every track 31-93 s off, the same total


def setUpModule():
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def dump(props):
    return [(Path(p.source_dir).name, p.status, p.tier, p.release_id, len(p.files)) for p in props]


class F4NamedDiscUnit(unittest.TestCase):
    def test_F4_track_by_track_never_the_total_alone(self):
        ref = [76_000, 107_000, 138_000, 169_000]
        self.assertTrue(engine._named_disc_agrees([76_500, 107_400, 138_000, 168_700], ref))
        self.assertFalse(engine._named_disc_agrees(list(reversed(ref)), ref))      # (same total)
        # (a record side's run-in and run-out on its first and last track only)
        self.assertTrue(engine._named_disc_agrees([81_000, 107_000, 138_000, 174_000], ref))
        # (a record's two sides: side A's run-out and side B's run-in, side by side inside the disc)
        self.assertTrue(engine._named_disc_agrees([76_000, 113_500, 144_000, 169_000], ref))
        # (one timing from elsewhere, a tenth of itself at most - as the index's own comparison)
        self.assertTrue(engine._named_disc_agrees([76_000, 99_000, 138_000, 169_000], ref))
        # (two inner tracks short: another recording)
        self.assertFalse(engine._named_disc_agrees([76_000, 99_000, 130_000, 169_000], ref))
        # (a medium listing no lengths: never placed on its track count)
        self.assertFalse(engine._named_disc_agrees([76_000, 107_000, 138_000, 169_000], [0, 0, 0, 0]))
        self.assertFalse(engine._named_disc_agrees([76_000, 107_000, 138_000], ref))

    def test_F1_a_few_missing_is_a_fifth_of_five_discs_or_more(self):
        self.assertFalse(engine._few_missing(3, [3]))
        self.assertFalse(engine._few_missing(4, [4]))
        self.assertTrue(engine._few_missing(5, [5]))
        self.assertFalse(engine._few_missing(5, [4, 5]))
        self.assertTrue(engine._few_missing(10, [3, 9]))
        self.assertFalse(engine._few_missing(10, []))


class F5VinylEdgesNumbering(unittest.TestCase):
    """R4: _vinyl_edges numbered tracks over every medium - a DVD-Video's, a hybrid SACD's SACD layer -
    while the lengths compared (ma.mb_candidate) leave those out: the edges shifted."""

    def test_F5_edges_count_only_the_compared_tracks(self):
        import match_albums as ma
        vinyl = {"format": '12" Vinyl', "tracks": [{"number": n, "length": 200000, "title": n}
                                                   for n in ("A1", "A2", "B1", "B2")]}
        dvd = {"format": "DVD-Video", "tracks": [{"number": str(i), "length": 300000, "title": f"v{i}"}
                                                 for i in range(1, 4)]}
        det = {"media": [dict(dvd, position=1), dict(vinyl, position=2)]}
        self.assertEqual(engine._vinyl_edges(det), {0, 1, 2, 3})
        self.assertEqual(len(ma.mb_candidate(dict(det, id="x", title="t", **{"artist-credit": []}))["tracks"]), 4)
        cd = {"format": "Hybrid SACD (CD layer)", "tracks": [{"number": str(i), "title": f"s{i}", "length": 100000}
                                                             for i in range(1, 3)]}
        sacd = dict(cd, format="Hybrid SACD (SACD layer, 2 channels)")
        det = {"media": [dict(cd, position=1), dict(sacd, position=2), dict(vinyl, position=3)]}
        self.assertEqual(engine._vinyl_edges(det), {2, 3, 4, 5})


class F4WrongDisc(s.F1Base):
    def other_disc(self, folder, **tags):
        meta = dict(album="Live Somewhere", albumartist="Somebody", artist="Somebody")
        meta.update(tags)
        for i, sec in enumerate(OTHER):
            flac(folder, f"{i + 1:02d}.flac", sec, freq=1200 + 37 * i, title=f"Other {i}", track=str(i + 1), **meta)

    def test_F4_IDX1_a_record_rip_placed_by_name_its_folder_naming_the_release(self):
        # (c0610: a box's record rip, disc 4 off by its run-in and run-out; the files' tags name
        # another album, the folders name the release and its artist: decision 17's folder's names)
        top = self.lib / "Miles Davis" / "1988 - Gathered"
        for k in range(4):
            self.box_disc(top, f"Disc {k + 1}", k, 7.0 if k == 3 else 0.0, (0, 3),
                          album="The Best Of", artist="Miles Davis", albumartist="Miles Davis")
        (gid,) = self.build([("Gathered", BOX4)])
        props = self.engine(s.t10.DiscHttp(mb=[s.box_release(gid, "Gathered", BOX4)])).proposals(self.lib)
        self.assertEqual([(p.status, p.release_id, len(p.files)) for p in props], [("identified", gid, 16)],
                         [(p.reason, p.why) for p in props])

    def test_F4_three_track_record_side_speed_agrees(self):
        # (c0541: a record's three long tracks, its speed 0.8 % slow and a run-out: the index's 3 %)
        self.assertTrue(engine._named_disc_agrees([631_394, 815_503, 1_541_815], [632_000, 809_000, 1_554_000]))
        self.assertFalse(engine._named_disc_agrees([815_503, 631_394, 1_541_815], [632_000, 809_000, 1_554_000]))

    def test_F4_IDX1_a_disc_4_of_another_recording_is_never_placed(self):
        top = self.lib / "Stuff" / "1988 - Gathered"
        for k in range(3):
            self.box_disc(top, f"Disc {k + 1}", k, album="Gathered", artist="Somebody", albumartist="Somebody")
        self.other_disc(top / "Disc 4", album="Gathered")
        (gid,) = self.build([("Gathered", BOX4)])
        props = self.engine(s.t10.DiscHttp(mb=[s.box_release(gid, "Gathered", BOX4)])).proposals(self.lib)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 16 for p in props),
                         dump(props))

    def test_F4_F2_a_disc_4_of_another_recording_is_never_placed(self):
        top = self.lib / "Stuff" / "Gathered"
        for k in range(3):
            self.box_disc(top, f"CD{k + 1}", k, artist="Somebody", albumartist="Somebody")
        self.other_disc(top / "CD4")
        gid, _o = self.build([("Gathered", BOX4), ("Live Somewhere", [OTHER])])
        props = self.engine(s.t10.DiscHttp(mb=[s.box_release(gid, "Gathered", BOX4)])).proposals(self.lib)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 16 for p in props),
                         dump(props))

    def test_F4_untagged_discs_nothing_of_the_names_agreeing_are_never_the_release(self):
        top = self.lib / "Stuff" / "rip"
        for k in range(3):
            for i, sec in enumerate(s.BOX[k]):
                flac(top / f"Disc {k + 1}", f"Track {i + 1:02d}.flac", sec, freq=300 + 40 * k + 9 * i)
        for i, sec in enumerate(OTHER):
            flac(top / "Disc 4", f"Track {i + 1:02d}.flac", sec, freq=1200 + 37 * i)
        (gid,) = self.build([("Gathered", BOX4)])
        props = self.engine(s.t10.DiscHttp(mb=[s.box_release(gid, "Gathered", BOX4)])).proposals(self.lib)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid for p in props), dump(props))

    def test_F4_SET1_a_disc_of_another_recording_is_never_joined(self):
        top = self.lib / "Stuff" / "1999 - Gathered"
        self.box_disc(top, "Alpha", 0)
        for k, (part, name) in enumerate([("Beta", "Disc 2"), ("Beta", "Disc 3"), ("Gamma", "Disc 4"),
                                          ("Gamma", "Disc 5")], 1):
            if k == 3:
                for i, sec in enumerate(tuple(reversed(s.BOX[3]))):
                    flac(top / part / name, f"{i + 1:02d}.flac", sec, freq=1200 + 37 * i, title=f"Other {i}",
                         track=str(i + 1), album=part, albumartist=s.ARTIST, artist=s.ARTIST)
            else:
                self.box_disc(top / part, name, k, album=part)
        (gid,) = self.build([("Gathered", s.BOX)])
        props = self.engine(s.t10.DiscHttp(mb=[s.box_release(gid, "Gathered")])).proposals(self.lib)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 20 for p in props),
                         dump(props))


class F1ThreeDiscs(s.F1Base):
    """Two albums, discs 1 and 2 of a THREE-disc release, one track drifting within the index's
    tolerance: one of three missing is a partial box - every length must agree."""

    def plan(self, layout):
        if layout == "artist":
            top, names = self.lib / s.ARTIST, ["1970 - Alpha", "1971 - Beta"]
        else:
            top, names = self.lib / s.ARTIST / "1999 - Gathered", ["01 - Alpha (1970)", "02 - Beta (1971)"]
        for k in range(2):
            self.box_disc(top, names[k], k, s.DRIFT if k == 1 else 0.0)
        (gid,) = self.build([("Gathered", s.BOX[:3])])
        return gid, self.engine(s.t10.DiscHttp(mb=[s.box_release(gid, "Gathered", s.BOX[:3])])).proposals(self.lib)

    def test_F1_one_of_three_missing_a_track_drifting_is_never_the_release_named_folder(self):
        gid, props = self.plan("named")
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 8 for p in props),
                         dump(props))

    def test_F1_one_of_three_missing_a_track_drifting_is_never_the_release_artist_folder(self):
        gid, props = self.plan("artist")
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 8 for p in props),
                         dump(props))


if __name__ == "__main__":
    unittest.main(verbosity=2)
