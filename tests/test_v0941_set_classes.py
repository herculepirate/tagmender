# SET-0 / SET-1 (docs/MATCHING_RULES.md), the classes the generated benchmark found 2026-12-06
# (tools/run_gen_benchmark.py), each synthetic: the release index decides by content, in any
# folder order, whatever the folders are called.
#   1. a smaller release inside a bigger box's folders is never filed out of it (the explanation
#      covering more of the tree wins; SET-0 looks at a joined album folder by folder);
#   2. a box with a disc missing is one album of the discs there (or held), never broken up;
#   3. two disc folders of one release under a neutral parent are one album;
#   5. a box-named folder of numbered albums (some with Disc 1 / Disc 2 inside) DSC-10 formed a
#      set of by its names is SET-1's release when the index holds every disc of it.
import os as _prf_os  # noqa: E402


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
import test_v0940_set1_index_sets as s1  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402
import engine  # noqa: E402
import plan as planmod  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST = t10.ARTIST
LENS = s1.LENS
WORDS = s1.WORDS


class SetClasses(s1.SET1):
    def build(self, releases):
        """The index holding RELEASES [(title, [disc lengths, s])]; their gids."""
        d = FakeDump(seed=7)
        gids = []
        for title, media in releases:
            _rid, gid = d.add_release(title, [{"lengths": [s * 1000 for s in m]} for m in media])
            gids.append(gid)
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        return gids

    def folders(self, top, which, names=None):
        """One folder per disc WHICH (indexes into LENS), named NAMES (default: its word)."""
        for k, i in enumerate(which):
            name = (names or [WORDS[j] for j in which])[k]
            t10.disc(top, name, name, f"{WORDS[i]} 0", lens=LENS[i], freq=300 + 200 * i)
        return top

    # 1
    def test_SET1_the_bigger_release_wins_over_one_inside_it(self):
        # (discs 2 and 3 of the box are also a two-disc release of their own: the box is taken,
        # every folder its disc, whatever order the names sort in)
        top = self.folders(self.lib / ARTIST / "Stuff", [3, 1, 2, 0], ["A", "B", "C", "D"])
        box, _inner = self.build([("The Collection", LENS), ("Middle Work", LENS[1:3])])
        eng = self.engine(t10.DiscHttp(mb=[]))
        gs = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"}, [(g.folder, g.set_shape) for g in gs])
        self.assertEqual(gs[0].index_set["gid"], box)
        self.assertEqual({Path(k).name: v for k, v in gs[0].index_set["mapping"].items()},
                         {"A": 4, "B": 2, "C": 3, "D": 1})

    def test_SET0_a_joined_album_tied_to_folders_outside_it_is_kept(self):
        # (an album joined of B and C - a smaller release - beside A and D of the box holding all
        # four: SET-0 keeps it where it is, as it would each of its folders alone)
        top = self.folders(self.lib / ARTIST / "Stuff", [0, 1, 2, 3], ["A", "B", "C", "D"])
        self.build([("The Collection", LENS)])
        members = [engine.Group(top / "B", sorted((top / "B").glob("*.flac")), []),
                   engine.Group(top / "C", sorted((top / "C").glob("*.flac")), [])]
        prop = planmod.Proposal(source_dir=str(top), files=[str(f) for m in members for f in m.files],
                                status="identified")
        prop.set_members = members
        self.assertIn(planmod._kept_in_set(prop).lstrip("\x00"), ("A", "D"))
        whole = planmod.Proposal(source_dir=str(top), files=[str(f) for f in top.rglob("*.flac")],
                                 status="identified")
        self.assertEqual(planmod._kept_in_set(whole), "")

    # 2
    def test_SET1_a_box_with_a_disc_missing_is_one_album_of_the_discs_there(self):
        top = self.folders(self.lib / ARTIST / "Stuff", [0, 1, 3], ["One", "Two", "Four"])
        gid, = self.build([("The Collection", LENS)])
        eng = self.engine(t10.DiscHttp(mb=[]))
        gs = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"}, [(g.folder, g.set_shape) for g in gs])
        self.assertEqual(gs[0].index_set["missing"], [3])
        self.assertEqual(gs[0].index_set["gid"], gid)

    def test_SET0_most_discs_of_a_box_are_tied(self):
        top = self.folders(self.lib / ARTIST / "Stuff", [0, 1, 3], ["One", "Two", "Four"])
        self.build([("The Collection", LENS)])
        ties = engine.index_ties(top)
        self.assertEqual(ties.get(top / "One"), {top / "Two", top / "Four"})

    def test_SET0_one_disc_of_a_four_disc_release_beside_another_is_not_tied(self):
        # (two of four: no more than half, two albums an artist's folder may hold apart)
        top = self.folders(self.lib / ARTIST / "Stuff", [0, 3], ["One", "Four"])
        self.build([("The Collection", LENS)])
        self.assertEqual(engine.index_ties(top), {})

    # 3
    def test_SET1_two_disc_folders_under_a_neutral_parent_are_one_album(self):
        top = self.folders(self.lib / "New folder", [0, 1], ["Thing (Disc 1)", "Thing (Disc 2)"])
        gid, = self.build([("Thing", LENS[:2])])
        eng = self.engine(t10.DiscHttp(mb=[]))
        gs = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"}, [(g.folder, g.set_shape) for g in gs])
        self.assertEqual(gs[0].index_set["gid"], gid)

    def test_SET1_two_albums_of_their_own_under_a_neutral_parent_stay_apart(self):
        # (each disc also an album of its own: a twofer's two albums, side by side)
        self.folders(self.lib / "New folder", [0, 1], ["Alpha", "Beta"])
        self.build([("Two Albums", LENS[:2]), ("Alpha", LENS[:1]), ("Beta", LENS[1:2])])
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))

    # 5
    def test_SET1_a_box_named_folder_of_numbered_albums_is_the_release(self):
        # ("TheCompleteBandJAlbumCollection/01 - Delta (1970)", "02 - Middle (1971)/Disc 1, Disc 2",
        # "03 - Alpha (1972)": a box by its name, its albums numbered - DSC-10's set by names - and
        # every disc of one release in the index, in no order of the release's)
        top = self.lib / ARTIST / "TheCompleteBandJAlbumCollection"
        t10.disc(top, "01 - Delta (1970)", "Delta", "Delta 0", lens=LENS[3], freq=900)
        t10.disc(top / "02 - Middle (1971)", "Disc 1", "Middle", "Beta 0", lens=LENS[1], freq=500)
        t10.disc(top / "02 - Middle (1971)", "Disc 2", "Middle", "Gamma 0", lens=LENS[2], freq=700)
        t10.disc(top, "03 - Alpha (1972)", "Alpha", "Alpha 0", lens=LENS[0], freq=300)
        gid, = self.build([("The Complete Album Collection", LENS)])
        eng = self.engine(t10.DiscHttp(mb=[]))
        gs = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"}, [(g.folder, g.set_shape) for g in gs])
        self.assertEqual({g.set_folder for g in gs}, {top})
        self.assertEqual(gs[0].index_set["gid"], gid)
        self.assertEqual({str(Path(k).relative_to(top)): v for k, v in gs[0].index_set["mapping"].items()},
                         {"01 - Delta (1970)": 4, "02 - Middle (1971)/Disc 1": 2,
                          "02 - Middle (1971)/Disc 2": 3, "03 - Alpha (1972)": 1})


class AnyOrder(unittest.TestCase):
    def test_assignment_keeps_folder_order_for_alike_discs(self):
        self.assertEqual(ri._assign({0: [1, 2], 1: [1, 2]}), {0: 1, 1: 2})
        self.assertEqual(ri._assign({0: [1], 1: [1, 2], 2: [2, 3]}), {0: 1, 1: 2, 2: 3})


class FileBelowScore(unittest.TestCase):
    def test_MOV5b_file_below_score_files_only_a_proven_album(self):
        import profiles as pf
        pl = planmod.Planner(pf.from_dict({"name": "t", "file_below_score": True}), rules=[], overrides={})
        p = planmod.Proposal(source_dir="/x", files=["/x/1.flac"], status="identified")
        p.tier = "album_only"                  # (the album known, its pressing not proven)
        self.assertFalse(pl.asked_to_file(p))
        p.tier = "exact"
        self.assertTrue(pl.asked_to_file(p))


if __name__ == "__main__":
    unittest.main()
