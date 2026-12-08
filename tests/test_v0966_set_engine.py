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


class SET1PartialBoxStaysStrict(F1Base):
    def test_SET1_a_partial_box_with_a_track_drifting_is_not_confirmed(self):
        # (c0344: two albums of an artist's folder, by their lengths discs 1 and 2 of a five-disc
        # "Greatest Hits", three discs missing - a partial box, not a box with a disc missing: only
        # every length agreeing confirms it, never the index's looser tolerance - a false
        # identification otherwise)
        top = self.lib / ARTIST / "1999 - Gathered"
        for k in range(2):
            self.box_disc(top, f"0{k + 1} - {WORDS[k]} ({1970 + k})", k, DRIFT if k == 1 else 0.0)
        (gid,) = self.build([("Gathered", BOX)])
        props = self.engine(t10.DiscHttp(mb=[box_release(gid, "Gathered")])).proposals(self.lib)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid for p in props),
                         [(p.source_dir, p.status, p.release_id, len(p.files)) for p in props])


class IDX1PresentDiscsAgree(F1Base):
    # (wave D, R2: a box with a few discs missing is a fifth at most of five discs or more - decision
    # 23; one of three missing is a partial box, every length agreeing: tests/test_v0969_box_review_fixes)
    THREE = BOX

    def plan(self, shift, tracks=(2,)):
        """'Band J - Trio': discs 1 to 4 of a five-disc release (disc 5 missing), each in its disc folder,
        tagged with the album; disc 2's TRACKS SHIFT s off."""
        top = self.lib / "Stuff" / f"{ARTIST} - Trio"
        for k in range(4):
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
        self.assertEqual(len(p.files), 16)

    def test_IDX1_a_disc_beyond_the_index_tolerance_is_not_identified(self):
        _top, gid, props = self.plan(7.0, (1, 2))
        self.assertFalse(any(p.status == "identified" and p.release_id == gid for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])


class IDX1KnownFromOwnTags(F1Base):
    def plan(self, who):
        """Discs 1 and 2 of the index's 'Trio' (credited by FakeDump to Miles Davis), tagged 'Trio' by
        WHO; the search finds only another 'Trio' by WHO whose lengths do not compare."""
        top = self.lib / "Stuff" / f"{who} - Trio"
        for k in range(2):
            for i, s in enumerate(BOX[k]):
                flac(top, f"{k + 1}-{i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i, title=f"{WORDS[k]} {i}",
                     track=str(i + 1), discnumber=str(k + 1), album="Trio", albumartist=who, artist=who)
        (gid,) = self.build([("Trio", BOX[:3])])
        other = [(200, 210, 220, 230), (240, 250, 260, 270)]
        rel = t10.release("other-trio", "Trio", WORDS[:2], barcode="", artist=who,
                          lens={n: [s * 1000 for s in m] for n, m in enumerate(other)})
        eng = self.engine(t10.DiscHttp(mb=[rel, box_release(gid, "Trio", BOX[:3])]))
        return gid, eng.proposals(self.lib)

    def test_IDX1_an_album_known_from_its_own_tags_only_is_looked_up_by_content(self):
        # (c0658: the search finds another release of the title whose lengths do not compare - "album
        # known from your own tags", nothing written; its discs' lengths are the indexed release's,
        # whose album and artist the tags name)
        gid, (p,) = self.plan("Miles Davis")
        self.assertEqual((p.status, p.release_id), ("identified", gid), (p.reason, p.why))
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)

    def test_IDX1_an_album_known_from_its_own_tags_by_another_artist_writes_nothing_more(self):
        # (c0963: tagged "Various Artists", the index's release of its lengths credited to its DJ -
        # another entry of the album: a wrong album is worse than none, nothing of it written)
        gid, props = self.plan("Various Artists")
        self.assertFalse(any(p.release_id == gid or any("IDX-1" in n for n in p.notes or ()) for p in props),
                         [(p.status, p.release_id, p.notes) for p in props])


class SET1DiscFoldersTaggedApart(F1Base):
    """F2: a set folder whose disc folders are each tagged as an album of their own (c0517, c0813,
    c0932): one release's discs by their full content are one album, not cut apart by the split -
    discs 02 and 03 one two-disc album of the box (its two folders one album of the split's, which
    SET-1 could not tell from the others sharing the set folder)."""

    WHO = "Miles Davis"                          # (the album artist FakeDump credits every release to)

    def plan(self, far=False, bonus=False, who=WHO):
        top = self.lib / "Stuff" / "Gathered" if who == self.WHO else self.lib / who / f"{who} - Gathered"
        for k in range(3):
            self.box_disc(top, f"{k + 1:02d}", k, 7.0 if far and k == 1 else 0.0, (1, 2), date="2020",
                          album=WORDS[min(k, 1)] if who == self.WHO else f"Gathered (Disc {k + 1})",
                          artist=who, albumartist=who)
        if bonus:
            flac(top / "Bonus", "01.flac", 47, freq=950, album="Extras", albumartist=who, artist=who,
                 title="Extra", track="1")
        (gid,) = self.build([("Gathered", BOX[:3])])
        rel = t10.release(gid, "Gathered", WORDS[:3], barcode="", artist=self.WHO,
                          lens={n: [s * 1000 for s in m] for n, m in enumerate(BOX[:3])})
        eng = self.engine(t10.DiscHttp(mb=[rel]))
        return top, gid, eng.proposals(self.lib)

    def test_SET1_disc_folders_tagged_as_albums_of_their_own_are_one_release(self):
        top, gid, props = self.plan()
        mine = [p for p in props if p.release_id == gid]
        self.assertEqual(len(mine), 1, [(p.source_dir, p.status, p.release_id, len(p.files)) for p in props])
        self.assertEqual((mine[0].status, len(mine[0].files)), ("identified", 12), (mine[0].reason, mine[0].why))

    def test_SET1_a_bonus_folder_beside_them_stays_its_own(self):
        _top, gid, props = self.plan(bonus=True)
        mine = [p for p in props if p.release_id == gid]
        self.assertEqual([len(p.files) for p in mine], [12], [(p.source_dir, p.release_id, len(p.files)) for p in props])
        self.assertFalse(any(f.endswith("Bonus/01.flac") for f in mine[0].files))

    def test_SET1_disc_folders_one_of_them_not_its_disc_by_lengths_stay_apart(self):
        # (a disc two tracks 7 s off: not one release's discs exactly - the folders stay as tagged)
        _top, gid, props = self.plan(far=True)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 12 for p in props),
                         [(p.source_dir, p.status, p.release_id, len(p.files)) for p in props])


class SET1OneAlbumTagNoDiscNumbers(F1Base):
    """F3 (c0824): an artist's folder of disc folders each tagged with one album title - the release's -
    and no disc number, every disc of the release there by its lengths: its discs (_set_said), though
    each disc is an album of its own elsewhere too."""

    def plan(self, album="Gathered", k=3):
        top = self.lib / ARTIST
        for i in range(k):
            self.box_disc(top, f"Band_J_-_{WORDS[i]}", i, album=album)
        return top, self.build([("Gathered", BOX[:3])] + [(WORDS[i], [BOX[i]]) for i in range(3)])[0]

    def test_SET1_one_album_title_the_releases_and_every_disc_there_is_its_set(self):
        self.plan()
        eng = self.engine(t10.DiscHttp(mb=[]))
        gs = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"}, [(g.folder, g.set_shape) for g in gs])

    def test_SET1_another_album_title_is_not_its_set(self):
        self.plan(album="Something Else")
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))

    def test_SET1_one_album_title_a_disc_of_the_release_not_there_is_not_its_set(self):
        # (two of three discs: the hit does not cover the release - an artist's albums, as before)
        self.plan(k=2)
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))


class SET1DiscPlacedByName(F1Base):
    """F4 (c0541, c0950): albums of a box each on two discs ("Part 2/Disc 3", "/Disc 4"), one disc
    unmatched only by its lengths' tolerance (two tracks 7 s off: a vinyl rip's run-in) - placed by its
    folder's name, the release's disc of that number, when its album's other discs matched theirs."""

    def plan(self, name4="Disc 4"):
        top = self.lib / "Stuff" / "1999 - Gathered"
        self.box_disc(top, "Alpha", 0)
        for k, (part, name) in enumerate([("Beta", "Disc 2"), ("Beta", "Disc 3"), ("Gamma", name4),
                                          ("Gamma", "Disc 5")], 1):
            # (wave D, R1: a record's run-in and run-out are on the disc's edge tracks - an inner track
            # off is another recording: tests/test_v0969_box_review_fixes)
            self.box_disc(top / part, name, k, 7.0 if k == 3 else 0.0, (0, 3), album=part)
        (gid,) = self.build([("Gathered", BOX)])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid, "Gathered")]))
        return gid, eng.proposals(self.lib)

    def test_SET1_a_disc_off_by_its_lengths_named_as_its_position_is_present(self):
        gid, props = self.plan()
        mine = [p for p in props if p.release_id == gid]
        self.assertEqual([(p.status, len(p.files)) for p in mine], [("identified", 20)],
                         [(p.source_dir, p.status, p.release_id, len(p.files)) for p in props])

    def test_SET1_a_disc_off_by_its_lengths_named_as_another_position_is_not(self):
        gid, props = self.plan(name4="Disc 7")
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 20 for p in props),
                         [(p.source_dir, p.status, p.release_id, len(p.files)) for p in props])


class IDX1DiscPlacedByName(F1Base):
    """F4 (c0610, c0294): one album's disc folders "Disc 1" .. "Disc 4", disc 4 unmatched only by its
    lengths' tolerance: three of four matched, the fourth placed by its name."""

    def plan(self, name4="Disc 4"):
        top = self.lib / "Stuff" / "1988 - Gathered"
        for k in range(4):
            # (wave D, R1: a disc placed by its name is no exact hit - decision 17's names must agree,
            # the album and the release's artist, FakeDump's Miles Davis)
            self.box_disc(top, name4 if k == 3 else f"Disc {k + 1}", k, 7.0 if k == 3 else 0.0, (0, 3),
                          album="Gathered", artist="Miles Davis", albumartist="Miles Davis")
        (gid,) = self.build([("Gathered", BOX[:4])])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid, "Gathered", BOX[:4])]))
        return gid, eng.proposals(self.lib)

    def test_IDX1_three_of_four_discs_and_the_fourth_named_as_its_position(self):
        gid, props = self.plan()
        self.assertEqual([(p.status, p.release_id, len(p.files)) for p in props], [("identified", gid, 16)],
                         [(p.reason, p.why) for p in props])

    def test_IDX1_three_of_four_discs_and_the_fourth_named_otherwise(self):
        gid, props = self.plan(name4="Bonus")
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 16 for p in props),
                         [(p.source_dir, p.status, p.release_id, len(p.files)) for p in props])


class ORN1VinylRunInOut(unittest.TestCase):
    """F5: a record ripped to lossless files that are no CD sectors carries the run-in and run-out
    silence on each side's first and last track; ORN-1's lengths share (names agreeing already)
    allows each side's first and last track VINYL_EDGE_S more - never any other track."""

    def setUp(self):
        import match_core as mc
        self.cfg = mc.DEFAULT_CFG

    def det(self, fmt='12" Vinyl'):
        return {"media": [{"format": fmt, "tracks": [{"number": n, "length": 200000} for n in ("A1", "A2", "A3", "B1", "B2", "B3")]}]}

    def test_ORN1_vinyl_edges_are_each_sides_first_and_last(self):
        self.assertEqual(engine._vinyl_edges(self.det()), {0, 2, 3, 5})
        self.assertEqual(engine._vinyl_edges(self.det("CD")), set())

    def test_ORN1_run_in_and_run_out_on_a_sides_edges_agree(self):
        theirs = [200.0] * 6
        mine = [204.5, 200.0, 205.0, 203.5, 200.0, 204.8]
        self.assertEqual(engine._lengths_share(mine, [theirs], self.cfg), 2 / 6)
        self.assertEqual(engine._lengths_share(mine, [theirs], self.cfg, [{0, 2, 3, 5}]), 1.0)

    def test_ORN1_the_allowance_is_never_for_a_middle_track(self):
        theirs = [200.0, 180.0, 220.0, 240.0, 160.0, 210.0]
        mine = [200.0, 185.0, 220.0, 240.0, 165.0, 210.0]
        self.assertEqual(engine._lengths_share(mine, [theirs], self.cfg, [{0, 2, 3, 5}]), 4 / 6)


class DUP1CopiesNeverVanish(F1Base):
    """A music file read_album drops as a copy of another (the same track twice: the same audio, the
    same title and length) never vanishes from the plan: the album names it as left where it is."""

    def test_DUP1_a_copy_of_a_track_is_named_in_the_plan_and_left_as_it_is(self):
        import shutil
        import plan as pl
        top = self.lib / ARTIST / f"{ARTIST} - Trio"
        self.box_disc(top, "", 0, album="Trio")
        copy = top / "01 (copy).flac"
        shutil.copyfile(top / "01.flac", copy)
        (gid,) = self.build([("Trio", [BOX[0]])])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid, "Trio", [BOX[0]])]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 1, [(p.source_dir, p.files) for p in props])
        p = props[0]
        pair = {str(copy), str(top / "01.flac")}
        (gone,) = pair - set(p.files)                    # (one of the two kept, the other a copy)
        self.assertEqual(set(getattr(p, "left_copies", {})), {gone})
        entry = pl.build(props, eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        self.assertTrue(any(Path(gone).name in n and "left as it is" in n for n in entry.get("notes") or ()),
                        entry.get("notes"))
        self.assertFalse(any(fe.get("src") == gone for fe in entry.get("files") or ()))
        # (and listed among the album's skipped files, as every file the plan leaves alone is)
        self.assertIn({"file": gone, "label": "Skipped", "rule": "duplicate_copy",
                       "matched": "a copy of another track of this album: left as it is"},
                      entry.get("skipped") or [])


class ORN1VariousArtistsDistinctive(te.Base):
    """F6 (c0109): "Various Artists" names no album by itself - with a distinctive title ("Trade: Past,
    Present, Future") and nine in ten of your lengths agreeing, ORN-1 writes the album's original."""

    def plan_of(self, title, n_files, n_release, groups=1):
        import test_v0960_orn1_names_original as orn
        import plan as pl
        d = self.album("Various Artists", title, n=n_files)
        rels = [orn.release("mb-va" + ("" if k == 0 else str(k)), "Various Artists", title,
                            "rg-va" + ("" if k == 0 else str(k)), n=n_release) for k in range(groups)]
        eng = self.engine(orn.GroupHttp(mb=rels))
        p = eng.identify(eng.albums_in(d)[0])
        return p, pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]

    def test_ORN1_various_artists_a_distinctive_title_and_its_lengths_write_the_original(self):
        p, a = self.plan_of("Trade: Past, Present, Future", 10, 11)
        self.assertEqual((p.status, p.tier), ("identified", "album_only"), p.why)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), ["rg-va"])

    def test_ORN1_various_artists_a_title_of_two_release_groups_writes_nothing(self):
        # (wave D, R3: a stock title is told by the evidence - the search finds two Various Artists
        # release groups of it - never by a list of words, 3.8b)
        p, a = self.plan_of("Greatest Hits of the 80s", 10, 11, groups=2)
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)
        p, a = self.plan_of("Trade: Past, Present, Future", 10, 11, groups=2)
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)

    def test_ORN1_various_artists_one_release_group_of_the_title_writes_its_original(self):
        p, a = self.plan_of("Greatest Hits of the 80s", 10, 11)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), ["rg-va"], p.why)

    def test_ORN1_various_artists_a_distinctive_title_and_too_few_lengths_writes_nothing(self):
        p, a = self.plan_of("Trade: Past, Present, Future", 4, 3)      # (three of four lengths: 0.75)
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)

    def test_ORN1_various_artists_five_lengths_write_nothing(self):
        # (R3: six agreeing lengths at least, however alike five are)
        p, a = self.plan_of("Trade: Past, Present, Future", 5, 6)
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)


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
