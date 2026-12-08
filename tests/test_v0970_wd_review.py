"""Wave D review's findings (2026-12-07), fixed: a wrong album is worse than none, and a box is never
filed apart (ARCHITECTURE_V2 3.5, 3.6; §6 decisions 14-26).
W1 (SET-0, WAT-2): the plan-wide ties of wave D (engine.index_families, engine.index_loose_ties) were
_sets_split's only - across one plan's albums. The watcher plans album by album, so an
original-albums box (c0469) or a partial set of originals (c0386) dropped in a watched folder was
filed apart. Now the watcher plans a tied tree's due albums in one plan (Watcher._tied_groups), and
an album tied to a folder outside its plan is kept where it is (plan.set_ties, _kept_in_set).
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
import engine  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
