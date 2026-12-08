"""SET-0 (2026-12-08, docs/ARCHITECTURE_V2.md 6 decision 39): a folder named as a release of the index
that holds two or more of its music folders by their discs' lengths is that release's folder - a box -
and an album of it no proof files, or one that can be a missing disc of it, is never filed out of it
alone, even when its own lengths no longer match the box (a rip's drift beyond the index's tolerance).
Found by tools/run_gen_benchmark.py --focus boxes --real (seed 11, n=1000): 107 wrong moves - c0707
("Jeff Buckley/Original Album Classics", 3 of 5 EPs matched to the box, the other two filed each as
its own album), c0636 ("Hekate/1992 – 2011- Gesammelte Werke", 7 of 8 discs joined as the box, the
eighth filed out of its folder), c0469 ("Atheist – The Collection", 3 of 4 originals tied, the fourth
unresolved and kept: the three filed).
Narrowed after review (2026-12-08): only a folder that can be a missing disc of the release (its track
count, one either way) is held beside its folders - a complete release holds nothing more ("Greatest
Hits" holding a whole two-disc "Greatest Hits" and other artists' albums); an artist's folder by its
files' own album artist is no named box; the watcher's one-album plan holds the drifted disc too.
Synthetic albums, mocked providers, a FakeDump index.

    ./run_tests.sh tests/test_v0978_set0_named_box_drift.py
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
import test_v0966_set_engine as s  # noqa: E402
import test_v0969_box_safety as bs  # noqa: E402
import test_v0942_set0_plan_wide as pw  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import release_index as ri  # noqa: E402
import plan as pl  # noqa: E402

INDEX_ARTIST = bs.INDEX_ARTIST
BOX4 = s.BOX[:4]
FAR = 40.0                                        # (a disc's drift beyond the index's tolerance: no match)
ALL4 = (0, 1, 2, 3)


def setUpModule():
    bs.setUpModule()


def tearDownModule():
    bs.tearDownModule()


class SET0NamedBoxWithADriftedDisc(bs.Base):
    def tree(self, parent_name, far=3):
        top = self.lib / INDEX_ARTIST / parent_name
        for k, year in enumerate((1990, 1991, 1993, 1995)):
            self.box_disc(top, f"{year} - {s.WORDS[k]}", k, shift=FAR if k == far else 0.0,
                          tracks=ALL4 if k == far else (2,))
        return top

    def index(self, title):
        box, *alone = self.build([(title, BOX4)] + [(s.WORDS[k], [s.BOX[k]]) for k in range(4)])
        return box, alone

    def held(self, top):
        """{folder name: the names it is held with} of engine.index_named_ties."""
        return {k.name: sorted(x.name for x in v[0]) for k, v in engine.index_named_ties(top).items()}

    def test_SET0_named_box_the_index_holds_its_folders_and_the_drifted_disc(self):
        top = self.tree("The Collection")
        self.index("The Collection")
        got = self.held(top)
        self.assertEqual(set(got), {"1990 - Alpha", "1991 - Beta", "1993 - Gamma", "1995 - Delta"})
        self.assertEqual(got["1995 - Delta"], ["1990 - Alpha", "1991 - Beta", "1993 - Gamma"])

    def test_SET0_named_box_a_folder_not_named_as_the_release_is_no_named_set(self):
        top = self.tree("New folder")
        self.index("The Collection")
        self.assertEqual(engine.index_named_ties(top), {})

    def test_SET0_named_box_a_folder_named_as_the_release_whatever_its_artist_words(self):
        # (c0469: "Atheist – The Collection" reads as an artist's folder; the release is titled so)
        top = self.tree(f"{INDEX_ARTIST} – The Collection")
        self.index(f"{INDEX_ARTIST} – The Collection")
        self.assertEqual(len(engine.index_named_ties(top)), 4)

    def test_SET0_named_box_an_artists_own_folder_is_no_named_set(self):
        # (a self-titled box in the artist's own folder: the folder holds the artist's albums)
        top = self.tree(INDEX_ARTIST)
        self.index(INDEX_ARTIST)
        self.assertEqual(engine.index_named_ties(top), {})

    def test_SET0_named_box_an_artist_folder_by_its_files_own_artist_is_no_named_set(self):
        # (review 2026-12-08: "Bob Marley - Live" holding a "Live!" credited "Bob Marley & The Wailers" -
        # the index's credit is not the folder's artist; the files' album artist is)
        top = self.tree(f"{s.ARTIST} - Live")
        self.index("Live")
        self.assertEqual(engine.index_named_ties(top), {})

    def test_SET0_named_box_a_complete_release_holds_nothing_beside_it(self):
        # (review (a), (b), 4: "Greatest Hits" or "Live Bootlegs" holding a whole two-disc "Greatest
        # Hits" / "Live" and other albums; a whole box and an album beside it - nothing is missing)
        for parent, title, media in (("Greatest Hits", "Greatest Hits", s.BOX[:2]),
                                     ("Live Bootlegs", "Live", s.BOX[:2]),
                                     ("The Collection", "The Collection", BOX4)):
            with self.subTest(parent=parent):
                top = self.lib / "x" / parent
                for k in range(len(media)):
                    self.box_disc(top, f"CD{k + 1}", k)
                self.box_disc(top, "Other Album", 4)
                self.box_disc(top, "Another Album", 3, shift=FAR, tracks=ALL4)
                engine._INDEX_CONN.__dict__.clear()
                ri.default_index_path().unlink(missing_ok=True)
                self.build([(title, media)])
                self.assertEqual(set(self.held(top)), {f"CD{k + 1}" for k in range(len(media))})

    def test_SET0_named_box_holds_at_most_what_fits_its_missing_discs(self):
        # (review (d): one disc missing, two unproven albums beside it that each could be it - one at
        # most; a folder of another track count never)
        top = self.tree("The Collection")
        self.box_disc(top, "2001 - Extra", 4, shift=FAR, tracks=ALL4)
        for i in range(9):
            flac(top / "2003 - Long", f"{i + 1:02d}.flac", 200 + 7 * i, freq=700 + 9 * i, title=f"Long {i}",
                 track=str(i + 1), album="Long", albumartist=s.ARTIST, artist=s.ARTIST)
        self.index("The Collection")
        got = self.held(top)
        self.assertNotIn("2003 - Long", got)
        self.assertEqual(len({"1995 - Delta", "2001 - Extra"} & set(got)), 1)

    def test_SET0_named_box_the_watchers_one_album_plan_ties_the_drifted_disc(self):
        # (review 3: the watcher plans album by album - set_ties / _kept_in_set hold it too)
        top = self.tree("The Collection")
        self.index("The Collection")
        d = top / "1995 - Delta"
        prop = pw.prop(d, sorted(d.glob("*.flac")), tier="album_only", album="Delta")
        self.assertEqual({x.name for x in pl.set_ties(prop)}, {"1990 - Alpha", "1991 - Beta", "1993 - Gamma"})
        self.assertTrue(pl._kept_in_set(prop))
        with mock.patch.object(pl, "_proven", lambda p: True):    # (a proven album is what it is)
            self.assertEqual(pl.set_ties(prop), set())

    def test_SET0_named_box_a_proven_album_sorting_first_never_takes_the_drifted_discs_place(self):
        # (review 2, 2026-12-08: first come - "1989 - Live", proven, took the missing disc from Delta)
        top = self.tree("The Collection")
        self.box_disc(top, "1989 - Live", 4, shift=FAR, tracks=ALL4)
        self.index("The Collection")
        got = {k.name for k in engine.index_named_ties(top, lambda f: f.name != "1989 - Live")}
        self.assertIn("1995 - Delta", got)
        self.assertNotIn("1989 - Live", got)
        # (an unrelated album no proof files sorting first: one of the two at most, as before)
        self.assertEqual(len({"1989 - Live", "1995 - Delta"} & set(self.held(top))), 1)

    def test_SET0_named_box_two_drifted_discs_out_of_name_order_are_both_held(self):
        # (missing discs of 10 and 12 tracks; "Alpha X" of 11 could be either, "Beta X" of 10 only the
        # first: a matching holds both, first come one)
        top = self.lib / "x" / "The Collection"
        for k in range(3):
            self.box_disc(top, f"CD{k + 1}", k)
        for name, n in (("Alpha X", 11), ("Beta X", 10)):
            for i in range(n):
                flac(top / name, f"{i + 1:02d}.flac", 300 + 11 * i, freq=500 + 9 * i, title=f"{name} {i}",
                     track=str(i + 1), album=name, albumartist=s.ARTIST, artist=s.ARTIST)
        ten, twelve = tuple(200 + 5 * i for i in range(10)), tuple(260 + 5 * i for i in range(12))
        self.build([("The Collection", [s.BOX[0], s.BOX[1], s.BOX[2], ten, twelve])])
        got = self.held(top)
        self.assertTrue({"Alpha X", "Beta X"} <= set(got), got)

    def test_SET0_named_box_the_watcher_planning_a_proven_box_folder_brings_the_drifted_disc(self):
        # (review 2: set_ties of a proven own folder must plan the drifted disc with it, as the
        # plan-wide check holds it - watcher and GUI agree)
        top = self.tree("The Collection")
        self.index("The Collection")
        d = top / "1990 - Alpha"
        prop = pw.prop(d, sorted(d.glob("*.flac")), rid="mb-box", album="The Collection")
        with mock.patch.object(pl, "_proven", lambda p: True):
            self.assertIn("1995 - Delta", {x.name for x in pl.set_ties(prop)})

    def test_SET0_named_box_a_drifted_disc_is_never_filed_out_alone(self):
        # (review (c); c0707: the box's other discs matched, kept where they are; the drifted one filed alone)
        top = self.tree("The Collection")
        box, alone = self.index("The Collection")
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[bs.album_release(g, k) for k, g in enumerate(alone)]
                                       + [s.box_release(box, "The Collection", BOX4)]),
                          operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        roots, stays, planned = self.moved_apart(plan, top)
        self.assertEqual(len(planned), 16)
        self.assertTrue((len(roots) <= 1 and not (roots and stays)), (roots, stays))


class SET0NamedBoxPlanWide(unittest.TestCase):
    """_sets_split with the index's answer mocked."""

    def setUp(self):
        self.t = pw.PlanWide("test_SET0_nothing_filed_nothing_split")
        self.t.setUp()

    def tearDown(self):
        self.t.tearDown()

    def case(self, drifted_proven=False, extra=False):
        box = "Band J - The Collection"
        names = ("Alpha", "Beta", "Gamma", "Delta") + (("Other",) if extra else ())
        dirs, files = zip(*(self.t.folder("Band J", box, n) for n in names))
        top = dirs[0].parent
        props = [pw.prop(d, f, tier="album_only", album=d.name) for d, f in zip(dirs[:3], files[:3])]
        props.append(pw.prop(dirs[3], files[3], album="Delta", rid="mb-delta" if drifted_proven else "",
                             tier="exact" if drifted_proven else "album_only"))
        entries = [pw.entry(f) for f in files[:3]] + [pw.entry(files[3], "Band J/Delta")]
        if extra:
            props.append(pw.prop(dirs[4], files[4], tier="album_only", album="Other"))
            entries.append(pw.entry(files[4], "Band K/Other"))
        held = set(dirs[:4])                             # (Delta fits the box's missing disc; Other not)
        named = {d: (held - {d}, d != dirs[3]) for d in held}
        return top, props, entries, named

    def split(self, top, props, entries, named):
        with mock.patch.object(engine, "index_named_ties", lambda parent, allowed=None: named if Path(parent) == top else {}):
            return pl._sets_split(entries, props)

    def test_SET0_named_box_an_unproven_album_that_fits_stays(self):
        self.assertIn(3, self.split(*self.case()))

    def test_SET0_named_box_a_proven_album_beside_it_is_what_it_is(self):
        # (review (e))
        with mock.patch.object(pl, "_proven", lambda p: bool(p.release_id)):
            self.assertNotIn(3, self.split(*self.case(drifted_proven=True)))

    def test_SET0_named_box_an_album_the_index_does_not_hold_beside_it_is_free(self):
        self.assertNotIn(4, self.split(*self.case(extra=True)))

    def test_SET0_named_box_without_the_indexs_answer_nothing_changes(self):
        top, props, entries, _named = self.case()
        self.assertNotIn(3, self.split(top, props, entries, {}))


if __name__ == "__main__":
    unittest.main()
