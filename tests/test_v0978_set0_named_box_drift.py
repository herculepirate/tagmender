"""SET-0 (2026-12-08, docs/ARCHITECTURE_V2.md 6 decision 39): a folder named as a release of the index
that holds two or more of its music folders by their discs' lengths is that release's folder - a box -
and an album of it no proof files is never filed out of it alone, even when its own lengths no longer
match the box (a rip's drift beyond the index's tolerance).
Found by tools/run_gen_benchmark.py --focus boxes --real (seed 11, n=1000): 107 wrong moves - c0707
("Jeff Buckley/Original Album Classics", 3 of 5 EPs matched to the box, the other two filed each as
its own album), c0636 ("Hekate/1992 – 2011- Gesammelte Werke", 7 of 8 discs joined as the box, the
eighth filed out of its folder), c0469 ("Atheist – The Collection", 3 of 4 originals tied, the fourth
unresolved and kept: the three filed).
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
import engine  # noqa: E402
import plan as pl  # noqa: E402

INDEX_ARTIST = bs.INDEX_ARTIST
BOX4 = s.BOX[:4]
FAR = 40.0                                        # (a disc's drift beyond the index's tolerance: no match)


def setUpModule():
    bs.setUpModule()


def tearDownModule():
    bs.tearDownModule()


class SET0NamedBoxWithADriftedDisc(bs.Base):
    def tree(self, parent_name, far=3):
        top = self.lib / INDEX_ARTIST / parent_name
        for k, year in enumerate((1990, 1991, 1993, 1995)):
            self.box_disc(top, f"{year} - {s.WORDS[k]}", k, shift=FAR if k == far else 0.0,
                          tracks=(0, 1, 2, 3) if k == far else (2,))
        return top

    def index(self, title):
        box, *alone = self.build([(title, BOX4)] + [(s.WORDS[k], [s.BOX[k]]) for k in range(4)])
        return box, alone

    def test_SET0_named_box_the_index_holds_its_folders_by_lengths(self):
        top = self.tree("The Collection")
        self.index("The Collection")
        self.assertEqual({k.name for k in engine.index_named_set(top)},
                         {"1990 - Alpha", "1991 - Beta", "1993 - Gamma"})

    def test_SET0_named_box_a_folder_not_named_as_the_release_is_no_named_set(self):
        top = self.tree("New folder")
        self.index("The Collection")
        self.assertEqual(engine.index_named_set(top), set())

    def test_SET0_named_box_a_folder_named_as_the_release_whatever_its_artist_words(self):
        # (c0469: "Atheist – The Collection" reads as an artist's folder; the release is titled so)
        top = self.tree(f"{INDEX_ARTIST} – The Collection")
        self.index(f"{INDEX_ARTIST} – The Collection")
        self.assertEqual(len(engine.index_named_set(top)), 3)

    def test_SET0_named_box_an_artists_own_folder_is_no_named_set(self):
        # (a self-titled box in the artist's own folder: the folder holds the artist's albums)
        top = self.tree(INDEX_ARTIST)
        self.index(INDEX_ARTIST)
        self.assertEqual(engine.index_named_set(top), set())

    def test_SET0_named_box_a_drifted_disc_is_never_filed_out_alone(self):
        # (c0707: the box's other discs matched, kept where they are; the drifted one filed alone)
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
    """_sets_split with the index's answer mocked: an album of a named box's folder no proof files."""

    def setUp(self):
        self.t = pw.PlanWide("test_SET0_nothing_filed_nothing_split")
        self.t.setUp()

    def tearDown(self):
        self.t.tearDown()

    def case(self, drifted_proven=False):
        box = "Band J - The Collection"
        dirs, files = zip(*(self.t.folder("Band J", box, n) for n in ("Alpha", "Beta", "Gamma", "Delta")))
        top = dirs[0].parent
        props = [pw.prop(d, f, tier="album_only", album=d.name) for d, f in zip(dirs[:3], files[:3])]
        props.append(pw.prop(dirs[3], files[3], album="Delta", rid="mb-delta" if drifted_proven else "",
                             tier="exact" if drifted_proven else "album_only"))
        entries = [pw.entry(f) for f in files[:3]] + [pw.entry(files[3], "Band J/Delta")]
        named = set(dirs[:3])
        return top, props, entries, named

    def test_SET0_named_box_an_unproven_album_beside_its_discs_stays(self):
        top, props, entries, named = self.case()
        with mock.patch.object(engine, "index_named_set", lambda parent: named if Path(parent) == top else set()):
            got = pl._sets_split(entries, props)
        self.assertIn(3, got)

    def test_SET0_named_box_a_proven_album_beside_it_is_what_it_is(self):
        top, props, entries, named = self.case(drifted_proven=True)
        with mock.patch.object(pl, "_proven", lambda p: bool(p.release_id)), \
                mock.patch.object(engine, "index_named_set", lambda parent: named if Path(parent) == top else set()):
            got = pl._sets_split(entries, props)
        self.assertNotIn(3, got)

    def test_SET0_named_box_without_the_indexs_answer_nothing_changes(self):
        _top, props, entries, _named = self.case()
        with mock.patch.object(engine, "index_named_set", lambda parent: set()):
            got = pl._sets_split(entries, props)
        self.assertNotIn(3, got)


if __name__ == "__main__":
    unittest.main()
