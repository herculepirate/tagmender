"""Wave D review's findings (2026-12-07), fixed: a wrong album is worse than none, and a box is never
filed apart (ARCHITECTURE_V2 3.5, 3.6; §6 decisions 14-26).
W1 (SET-0, WAT-2): the plan-wide ties of wave D (engine.index_families, engine.index_loose_ties) were
_sets_split's only - across one plan's albums. The watcher plans album by album, so an
original-albums box (c0469) or a partial set of originals (c0386) dropped in a watched folder was
filed apart. Now the watcher plans a tied tree's due albums in one plan (Watcher._tied_groups), and
an album tied to a folder outside its plan is kept where it is (plan.set_ties, _kept_in_set).
W2 (DUP-1): two disc-looking folders side by side were never copies - "CD1 (copy)" counted, and a real
duplicate rip (the same disc twice, both tagged disc 1) became two discs, matched as exact to a
lookalike two-disc edition. Now only two whole disc names giving different discs, and not when every
file of both carries one disc tag (match_albums._two_disc_dirs).
W3 (SET-0): the whole-tree tie held an artist's own folder of originals that a twofer or an "Original
Album Collection" also holds - never filed. No whole-tree tie in a folder plainly the artist's own
(engine._plain_artist_folder); "Republika/Republika" and "<Artist> – The Collection" stay tied.
W4 (SET-1, F4): a disc placed by its folder's name let one track a tenth off and every other near its
per-track limit through on a signed 5 % total - joined at tier exact. Now the whole disc within
release_index._compare's own bound too (sum of differences, a run-in forgiven on the edges).
W5 (MED-22, c0864): a hybrid SACD's layers in "CD01" and "CD02", tagged as one release by a TagMender
job, were split on the next run by the layer media tags that job wrote (engine._layer_copies). Every
file carrying one MusicBrainz release ID, no folder named as a layer: one album again.
Synthetic albums, mocked providers, a FakeDump index."""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
import test_v0966_set_engine as s  # noqa: E402
import test_watch_folders as twf  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import test_v0969_box_safety as bs  # noqa: E402
import engine  # noqa: E402
import match_albums as ma  # noqa: E402
import watcher  # noqa: E402

INDEX_ARTIST = "Miles Davis"          # (FakeDump's releases' artist)


def setUpModule():
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def album_release(gid, k):
    return t10.release(gid, s.WORDS[k], (s.WORDS[k],), barcode="", lens={0: [x * 1000 for x in s.BOX[k]]})


def flacs(root):
    return sorted(Path(root).rglob("*.flac"))


class W1WatchedBoxes(s.F1Base, twf.DropBase):
    """W1: a tied tree dropped in a watched folder (WAT-2's move profile, unattended)."""

    def setUp(self):
        super().setUp()
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)

    def tearDown(self):
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        super().tearDown()

    def tick(self, http, passes=1):
        prof = self.profile(providers={"web": {"enabled": False}, "discogs": {"enabled": False}})
        twf.settle(self.inbox)

        class E(engine.Engine):
            def __init__(s_, p, **kw):
                kw.pop("http", None)
                super().__init__(p, http=http, **kw)
        with mock.patch.object(watcher.eng_mod, "Engine", E):
            for _ in range(passes):
                watcher.Watcher([prof], once=True).tick()
        return flacs(self.dest), flacs(self.inbox)

    def assertNotApart(self, filed, left):
        self.assertFalse(filed and left, ("filed apart", [str(f) for f in filed], [str(f) for f in left]))

    def test_SET0_W1_original_albums_box_dropped_is_never_filed_apart(self):
        # (c0469: "<Artist> – The Collection" holding three folders named and tagged after their
        # original albums; the index holds the box and each original)
        top = self.inbox / f"{INDEX_ARTIST} – The Collection"
        for k, year in enumerate((1990, 1991, 1993)):
            self.box_disc(top, f"{year} - {s.WORDS[k]}", k)
        box, *alone = self.build([("The Collection", s.BOX[:3])] + [(s.WORDS[k], [s.BOX[k]]) for k in range(3)])
        http = t10.DiscHttp(mb=[album_release(g, k) for k, g in enumerate(alone)]
                            + [s.box_release(box, "The Collection", s.BOX[:3])])
        filed, left = self.tick(http)
        self.assertNotApart(filed, left)
        self.assertLessEqual(len({f.parent for f in filed}), 1, filed)

    def c0386(self, identified):
        # (c0386: three albums of a five-album set in an inbox's "New folder"; IDENTIFIED of them a
        # database answers for, the others left unresolved)
        top = self.inbox / "New folder"
        for k in range(3):
            self.box_disc(top, s.WORDS[k], k)
        _box, *alone = self.build([("5 Album Set", s.BOX)] + [(s.WORDS[k], [s.BOX[k]]) for k in range(5)])
        return t10.DiscHttp(mb=[album_release(g, k) for k, g in enumerate(alone[:identified])])

    def test_SET0_W1_partial_set_of_originals_one_unresolved_is_kept_together(self):
        filed, left = self.tick(self.c0386(2), passes=2)
        self.assertNotApart(filed, left)
        self.assertEqual(len(left), 12, left)

    def test_SET0_W1_partial_set_of_originals_all_identified_are_each_filed(self):
        # (the albums they are: each filed as its own album, all of them - planned in one plan)
        filed, left = self.tick(self.c0386(3))
        self.assertEqual((len(filed), len(left)), (12, 0), (filed, left))
        self.assertEqual(len({f.parent for f in filed}), 3, filed)

    def test_SET0_W1_an_album_tied_outside_its_plan_is_kept_in_place(self):
        # (one album of the tree planned alone - its siblings are no album of this plan: never
        # taken out of them alone)
        http = self.c0386(3)
        eng = self.engine(http, operation="move", destination=str(self.dest))
        plan = eng.plan(self.inbox / "New folder" / "Alpha")
        ops = {fe.get("op") for a in plan["albums"] for fe in a.get("files") or () if fe["src"].endswith(".flac")}
        self.assertNotIn("move", ops, plan["albums"][0].get("notes"))
        self.assertTrue(any("SET-0" in n for a in plan["albums"] for n in a.get("notes") or ()),
                        plan["albums"][0].get("notes"))


class W2DuplicateDiscFolders(bs.Base):
    def test_DUP1_W2_disc_names_unit(self):
        top = self.tmp / "Album"
        for n in ("CD1", "CD2", "CD1 (copy)", "Disc 1 - Copy", "Disc Two", "Side A", "Side B"):
            (top / n).mkdir(parents=True)
        self.assertTrue(ma._two_disc_dirs(top / "CD1", top / "CD2"))
        self.assertTrue(ma._two_disc_dirs(top / "CD1", top / "Disc Two"))
        self.assertTrue(ma._two_disc_dirs(top / "Side A", top / "Side B"))
        self.assertFalse(ma._two_disc_dirs(top / "CD1", top / "CD1 (copy)"))
        self.assertFalse(ma._two_disc_dirs(top / "CD1", top / "Disc 1 - Copy"))
        info = {Path("a"): {"disc": 1}, Path("b"): {"disc": 1}, Path("c"): {"disc": 2}, Path("d"): {"disc": 0}}
        self.assertFalse(ma._two_disc_dirs(top / "CD1", top / "CD2", [Path("a")], [Path("b")], info))
        self.assertTrue(ma._two_disc_dirs(top / "CD1", top / "CD2", [Path("a")], [Path("c")], info))
        self.assertTrue(ma._two_disc_dirs(top / "CD1", top / "CD2", [Path("a")], [Path("d")], info))

    def props(self, second):
        """A one-disc album ripped twice, 'CD1' and SECOND, both tagged disc 1; the index holds it and a
        two-disc edition of the same lengths twice (stereo and mono)."""
        top = self.lib / s.ARTIST / f"{s.ARTIST} - Alpha"
        self.box_disc(top, "CD1", 0, album="Alpha", discnumber="1")
        self.box_disc(top, second, 0, album="Alpha", discnumber="1")
        g1, g2 = self.build([("Alpha", [s.BOX[0]]), ("Alpha", [s.BOX[0], s.BOX[0]])])
        one = album_release(g1, 0)
        two = t10.release(g2, "Alpha", ("Alpha", "Alpha"), barcode="",
                          lens={0: [x * 1000 for x in s.BOX[0]], 1: [x * 1000 for x in s.BOX[0]]},
                          disc_titles=["Stereo", "Mono"])
        return g1, g2, self.engine(t10.DiscHttp(mb=[one, two])).proposals(self.lib)

    def check(self, second):
        g1, g2, props = self.props(second)
        self.assertFalse(any(p.release_id == g2 for p in props),
                         [(p.status, p.tier, p.release_id, len(p.files)) for p in props])
        got = [p for p in props if p.release_id == g1]
        self.assertEqual(len(got), 1, [(p.status, p.release_id, len(p.files)) for p in props])
        self.assertEqual(len(got[0].files), 4)

    def test_DUP1_W2_a_copy_folder_is_no_second_disc(self):
        self.check("CD1 (copy)")

    def test_DUP1_W2_the_same_disc_twice_by_its_tags_is_no_second_disc(self):
        self.check("CD2")


class W3ArtistFolderOfOriginals(bs.Base):
    def moved(self, n, box_n, top):
        for k in range(n):
            self.box_disc(top, f"{1990 + k} - {s.WORDS[k]}", k)
        box, *alone = self.build([("Original Album Collection", s.BOX[:box_n])] +
                                 [(s.WORDS[k], [s.BOX[k]]) for k in range(n)])
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[album_release(g, k) for k, g in enumerate(alone)]
                                       + [s.box_release(box, "Original Album Collection", s.BOX[:box_n])]),
                          operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        return sum(1 for a in plan["albums"] for fe in a.get("files") or ()
                   if fe.get("op") == "move" and fe["src"].endswith(".flac"))

    def test_SET0_W3_an_artist_folder_exactly_a_twofer_is_filed(self):
        self.assertEqual(self.moved(2, 2, self.lib / INDEX_ARTIST), 8)

    def test_SET0_W3_an_artist_folder_exactly_a_three_album_collection_is_filed(self):
        self.assertEqual(self.moved(3, 3, self.lib / INDEX_ARTIST), 12)

    def test_SET0_W3_a_self_titled_box_in_its_artist_folder_stays_tied(self):
        # (c0471: the folder above is the artist's too - a box, not the artist's folder)
        top = self.lib / INDEX_ARTIST / INDEX_ARTIST
        for k in range(2):
            self.box_disc(top, f"2002 - {s.WORDS[k]}", k)
        self.build([(INDEX_ARTIST, s.BOX[:2])] + [(s.WORDS[k], [s.BOX[k]]) for k in range(2)])
        self.assertEqual(len(engine.index_families(top)), 2)


# (disc 4 of BOX, 76 / 107 / 138 / 169 s: its second track a tenth short, every other track just inside
# its own 5 s - the signed total within 5 %, the differences' sum three times the index's bound)
NEAR = (80.9, 96.5, 142.9, 173.9)


class W4NamedDiscWholeBound(s.F1Base):
    def test_SET1_W4_unit_whole_disc_bound(self):
        ref = [76_000, 107_000, 138_000, 169_000]
        self.assertFalse(engine._named_disc_agrees([int(x * 1000) for x in NEAR], ref))
        # (kept: one track a tenth off alone; a record side's run-in and run-out; a slow record)
        self.assertTrue(engine._named_disc_agrees([76_000, 99_000, 138_000, 169_000], ref))
        self.assertTrue(engine._named_disc_agrees([81_000, 107_000, 138_000, 174_000], ref))
        self.assertTrue(engine._named_disc_agrees([631_394, 815_503, 1_541_815], [632_000, 809_000, 1_554_000]))

    def test_SET1_W4_a_disc_off_on_every_track_is_never_joined(self):
        top = self.lib / "Stuff" / "1999 - Gathered"
        self.box_disc(top, "Alpha", 0)
        for k, (part, name) in enumerate([("Beta", "Disc 2"), ("Beta", "Disc 3"), ("Gamma", "Disc 4"),
                                          ("Gamma", "Disc 5")], 1):
            if k == 3:
                for i, sec in enumerate(NEAR):
                    flac(top / part / name, f"{i + 1:02d}.flac", sec, freq=1200 + 37 * i, title=f"Other {i}",
                         track=str(i + 1), album=part, albumartist=s.ARTIST, artist=s.ARTIST)
            else:
                self.box_disc(top / part, name, k, album=part)
        (gid,) = self.build([("Gathered", s.BOX)])
        props = self.engine(t10.DiscHttp(mb=[s.box_release(gid, "Gathered")])).proposals(self.lib)
        self.assertFalse(any(p.status == "identified" and p.release_id == gid and len(p.files) == 20 for p in props),
                         [(Path(p.source_dir).name, p.status, p.tier, p.release_id, len(p.files)) for p in props])


class W5LayersReadAgain(te.Base):
    """c0864 as the first run left it: a hybrid SACD's SACD layer (disc 1) and CD layer (disc 2) in
    "CD01" and "CD02", identified by the index as one release and tagged so - its media tags written."""

    def tagged(self, rid=True):
        import test_v0868_med22c_layer_copies as lc
        top = self.lib / "Billy Joel" / "Billy Joel - Piano Man"
        base = lc.Base()
        for n, media in ((1, "Hybrid SACD (SACD layer)"), (2, "Hybrid SACD (CD layer)")):
            for i in range(3):
                base.track(top / f"CD0{n}" / f"{i + 1:02d} - Track {i + 1}.flac", i, 2, lc.LENS[i] / 1000,
                           hires=False, shift=3 * n, DISCNUMBER=str(n), MEDIA=media,
                           **({"MUSICBRAINZ_ALBUMID": lc.RID} if rid else {}))
        return top

    def groups(self):
        from test_version_folders import SetHttp
        return self.engine(SetHttp(mb=[])).albums_in(self.lib)

    def test_MED22_W5_its_own_layer_tags_read_again_are_one_album(self):
        self.tagged()
        self.assertEqual([(len(g.files), g.layer, g.layer_hold) for g in self.groups()], [(6, "", "")])

    def test_MED22_W5_layers_without_one_release_id_are_still_copies(self):
        # (no release ID: the layer copies MED-22c reads apart, as before)
        self.tagged(rid=False)
        self.assertEqual(len(self.groups()), 2)


if __name__ == "__main__":
    unittest.main()
