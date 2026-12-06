# SET-1 (docs/MATCHING_RULES.md): albums in sibling folders of one parent - whatever the folders'
# names, an album on one disc or several - whose discs, by their track counts and lengths, are
# together every audio disc of one release in the local release index (release_index), in the
# folders' order, are one album of that release. Found live 2026-12-06: Miles Davis -
# TheCompleteColumbiaAlbumCollection, 52 album folders, 18 of them with Disc 1/Disc 2 inside (70
# discs): each album matched alone, to its original album, a 5-CD box, or the 70-CD box. Synthetic.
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
from test_release_index import FakeDump, _quiet  # noqa: E402
import engine  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST = t10.ARTIST
# (each disc's three track lengths, s: every disc its own)
LENS = [(61, 122, 183), (74, 135, 196), (87, 148, 209), (99, 161, 222)]
WORDS = ("Alpha", "Beta", "Gamma", "Delta")


class SET1(t10.DSC10Base):
    def setUp(self):
        super().setUp()
        engine._INDEX_CONN.__dict__.clear()
        ri.default_index_path().unlink(missing_ok=True)          # (each test its own index, or none)

    def tearDown(self):
        engine._INDEX_CONN.__dict__.clear()
        super().tearDown()

    def index(self, media=LENS):
        """The release index holding one release of MEDIA (its discs' lengths, s); its gid."""
        d = FakeDump(seed=7)
        _rid, gid = d.add_release("The Collection", [{"lengths": [s * 1000 for s in m]} for m in media])
        d.add_release("Alpha", [{"lengths": [s * 1000 for s in media[0]]}])      # (disc 1 issued alone too)
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        return gid

    def mb(self, gid, media=LENS):
        return t10.release(gid, "The Collection", WORDS[:len(media)], disc_titles=WORDS[:len(media)],
                           lens={n: [s * 1000 for s in m] for n, m in enumerate(media)})

    def library(self):
        """BoxCollection/ (no box words): 'A' one disc, 'B' with Disc 1 / Disc 2 inside, 'C' one disc."""
        top = self.lib / ARTIST / "1999 - The Collection"
        t10.disc(top, "01 - Alpha (1970)", "Alpha", "Alpha 0", lens=LENS[0], freq=300)
        t10.disc(top / "02 - Middle (1971)", "Disc 1", "Middle", "Beta 0", lens=LENS[1], freq=500)
        t10.disc(top / "02 - Middle (1971)", "Disc 2", "Middle", "Gamma 0", lens=LENS[2], freq=700)
        t10.disc(top, "03 - Delta (1972)", "Delta", "Delta 0", lens=LENS[3], freq=900)
        return top

    def test_SET1_albums_whose_discs_are_one_release_are_one_set(self):
        top = self.library()
        gid = self.index()
        eng = self.engine(t10.DiscHttp(mb=[self.mb(gid)]))
        gs = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in gs}, {"index"}, [(g.folder, g.set_shape) for g in gs])
        self.assertEqual({g.set_folder for g in gs}, {top})
        self.assertEqual(gs[0].index_set["gid"], gid)

    def test_SET1_one_album_disc_numbers_from_the_release(self):
        top = self.library()
        gid = self.index()
        eng = self.engine(t10.DiscHttp(mb=[self.mb(gid)]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 1, [(p.status, p.release_id, p.source_dir) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.source_dir), ("identified", gid, str(top)))
        by_dir = {}
        for f, t in zip(p.files, p.targets):
            by_dir.setdefault(Path(f).parent.name, set()).add(t["discnumber"][0])
        self.assertEqual(by_dir, {"01 - Alpha (1970)": {"1"}, "Disc 1": {"2"}, "Disc 2": {"3"},
                                  "03 - Delta (1972)": {"4"}})
        self.assertTrue(any("SET-1" in n for n in p.notes), p.notes)

    def test_SET1_no_index_no_change(self):
        self.library()
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))

    def test_SET1_separate_albums_are_never_joined(self):
        # (the index's release has a fifth and sixth disc none of the folders is: more missing than
        # a box with a disc missing - INDEX_SET_MISSING - so no release holds them)
        self.library()
        self.index(media=LENS + [(50, 60, 70), (55, 66, 77)])
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))

    def test_SET1_an_artists_folder_is_never_joined_into_a_twofer(self):
        # (Band J/01 - Alpha, Band J/02 - Middle .. whose discs a release of them all also holds -
        # a twofer, an "Original Album Classics": the albums they are, never that release)
        t10.disc(self.lib / ARTIST, "01 - Alpha (1970)", "Alpha", "Alpha 0", lens=LENS[0], freq=300)
        t10.disc(self.lib / ARTIST, "02 - Beta (1971)", "Beta", "Beta 0", lens=LENS[1], freq=500)
        self.index(media=LENS[:2])
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))

    def test_SET1_the_pressing_your_files_name_is_taken(self):
        # (two pressings hold the discs alike: the one the files' release ID names)
        top = self.library()
        d = FakeDump(seed=7)
        _r1, gid1 = d.add_release("The Collection", [{"lengths": [s * 1000 for s in m]} for m in LENS])
        _r2, gid2 = d.add_release("The Collection", [{"lengths": [s * 1000 for s in m]} for m in LENS])
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        import tagio
        for f in top.rglob("*.flac"):
            t = tagio.read(f)
            t["musicbrainz_albumid"] = [gid2]
            tagio.write(f, t)
        eng = self.engine(t10.DiscHttp(mb=[self.mb(gid1), self.mb(gid2)]))
        props = eng.proposals(self.lib)
        self.assertEqual([p.release_id for p in props], [gid2])

    def test_SET0_content_keeps_a_box_together_whatever_its_folder_is_called(self):
        # (a folder named nothing like a set - "Stuff" - whose albums the index finds to be every
        # disc of one 4-disc release: none is filed out of it alone, each matched to its own album)
        top = self.lib / ARTIST / "Stuff"
        t10.disc(top, "Alpha", "Alpha", "Alpha 0", lens=LENS[0], freq=300)
        t10.disc(top / "Middle", "Disc 1", "Middle", "Beta 0", lens=LENS[1], freq=500)
        t10.disc(top / "Middle", "Disc 2", "Middle", "Gamma 0", lens=LENS[2], freq=700)
        t10.disc(top, "Delta", "Delta", "Delta 0", lens=LENS[3], freq=900)
        self.index()
        alpha = t10.release("mb-alpha", "Alpha", ("Alpha 0",), barcode="", disc_titles=("Alpha",),
                            lens={0: [s * 1000 for s in LENS[0]]})
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[alpha]), operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        out = [fe["dst"] for a in plan["albums"] for fe in a.get("files") or []
               if fe.get("op") in ("move", "copy") and top not in Path(fe["dst"]).parents]
        self.assertEqual(out, [])
        self.assertTrue(engine.index_ties(top))

    def _series(self):
        """The index: three standalone albums, and a 3-disc 'Original Album Series' of them."""
        d = FakeDump(seed=9)
        for m in LENS[:3]:
            d.add_release("Own", [{"lengths": [s * 1000 for s in m]}])
        d.add_release("Original Album Series", [{"lengths": [s * 1000 for s in m]} for m in LENS[:3]])
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")

    def test_SET0_albums_of_their_own_in_an_inbox_are_not_tied(self):
        # (three albums dropped into "Downloads" that a 3-CD "Original Album Series" also holds:
        # each a release of its own - never kept together as that set)
        top = self.lib / "Downloads"
        for k, w in enumerate(("Alpha", "Beta", "Gamma")):
            t10.disc(top, w, w, f"{w} 0", lens=LENS[k], freq=300 + 200 * k)
        self._series()
        self.assertEqual(engine.index_ties(top), {})

    def test_SET0_the_same_albums_under_a_set_named_folder_are_tied(self):
        top = self.lib / ARTIST / "2010 - Original Album Series"
        for k, w in enumerate(("Alpha", "Beta", "Gamma")):
            t10.disc(top, w, w, f"{w} 0", lens=LENS[k], freq=300 + 200 * k)
        self._series()
        self.assertTrue(engine.index_ties(top))


if __name__ == "__main__":
    unittest.main()
