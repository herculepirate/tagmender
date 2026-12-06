# SET-0 (docs/MATCHING_RULES.md): some discs only of a release of more, in a folder beside other
# music folders, are never taken out of them alone: held (applied only when ticked, never by the
# watcher) and, ticked, tagged where they are. Found live 2026-12-06: the watcher filed three discs
# of "2013 - The Original Mono Recordings" and 24 albums of "TheCompleteColumbiaAlbumCollection"
# out of their boxes, each alone. DSC-23: a folder name without spaces is read word by word
# ("TheCompleteColumbiaAlbumCollection"). Synthetic data only.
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
import engine  # noqa: E402

ARTIST = t10.ARTIST
OTHER = (40, 50, 70)          # (track lengths no disc of the box has)


def box_release():
    return t10.release("mb-voyage", "Voyage", ("Dreams", "Live", "Questions"),
                       disc_titles=("Dreams", "Live", "Questions"))


class SET0(t10.DSC10Base):
    def folders(self, parent_name="Voyage", siblings=True):
        top = self.lib / ARTIST / parent_name
        if siblings:
            t10.disc(top, "(1990) Band J - Alpha", "Alpha", "Alpha", freq=300, lens=OTHER)
        t10.disc(top, "(1991) Band J - Live", "Live", "Live", freq=600)      # (box disc 2's tracks)
        if siblings:
            t10.disc(top, "(1992) Band J - Omega", "Omega", "Omega", freq=900, lens=OTHER)
        return top

    def planned(self, eng):
        plan = eng.plan(self.lib)
        return {Path(a["source_dir"]).name: a for a in plan["albums"] if a.get("files")}

    def test_SET0_a_box_disc_beside_its_siblings_is_tagged_in_place_and_never_moved(self):
        # (ARCHITECTURE_V2 1b: tagged where it is without a tick - no hold - the note says why)
        top = self.folders()
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]), operation="move", destination=str(dest))
        a = self.planned(eng)["(1991) Band J - Live"]
        self.assertFalse(a.get("held"), a.get("held"))
        self.assertEqual(a.get("status"), "ready")
        self.assertTrue(any("SET-0" in n for n in a.get("notes") or ()), a.get("notes"))
        self.assertTrue(all(fe["dst"] == fe["src"] for fe in a["files"]), [fe["dst"] for fe in a["files"]])
        self.assertTrue(all(Path(fe["src"]).parent.parent == top for fe in a["files"]))

    def test_SET0_a_box_disc_alone_in_its_folder_is_filed_as_before(self):
        self.folders(siblings=False)
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]), operation="move", destination=str(dest))
        a = self.planned(eng)["(1991) Band J - Live"]
        self.assertFalse(a.get("set_kept"))
        self.assertTrue(any(fe["dst"] != fe["src"] for fe in a["files"]))

    def test_SET0_never_holds_a_whole_set(self):
        # (the three folders fit the release's three discs: one album, filed whole - no hold)
        top = self.lib / ARTIST / "Voyage"
        for k, (n, w) in enumerate((("(1990) Band J - Dreams", "Dreams"), ("(1991) Band J - Live", "Live"),
                                    ("(1992) Band J - Questions", "Questions"))):
            t10.disc(top, n, w, w, freq=300 + 300 * k)
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]), operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        kept = [a for a in plan["albums"] if a.get("set_kept") or a.get("held")]
        self.assertEqual(kept, [])


class SET0Box(SET0):
    def test_SET0_an_album_of_a_box_folder_matched_alone_is_never_filed_out(self):
        # (the box's albums each matched to their own one-disc releases - the box not proven
        # one release: each stays in the box, tagged where it is)
        top = self.lib / ARTIST / "TheCompleteBandJCollection"
        t10.disc(top, "01 - Alpha (1990)", "Alpha", "Alpha", freq=300)
        t10.disc(top, "02 - Omega (1991)", "Omega", "Omega", freq=600, lens=OTHER)
        dest = self.tmp / "filed"
        dest.mkdir()
        alpha = t10.release("mb-alpha", "Alpha", ("Alpha",), barcode="", disc_titles=("Alpha",))
        eng = self.engine(t10.DiscHttp(mb=[alpha]), operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        out = [fe["dst"] for a in plan["albums"] for fe in a.get("files") or []
               if fe.get("op") in ("move", "copy") and top not in Path(fe["dst"]).parents]
        self.assertEqual(out, [])                         # (nothing of the box filed out of it)
        self.assertTrue(engine.says_box(top.name))


class SET0NotASet(SET0):
    def test_SET0_a_lone_disc_among_downloads_is_filed_as_before(self):
        # (a downloads folder is no set: the disc goes where its release's other disc is filed)
        self.folders(parent_name="Downloads")
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]), operation="move", destination=str(dest))
        a = self.planned(eng)["(1991) Band J - Live"]
        self.assertFalse(a.get("set_kept"))

    def test_SET0_a_bare_box_word_is_no_box(self):
        for n in ("JukeBox", "MusicBox", "OutOfTheBox", "Box", "Drop Box"):
            self.assertFalse(engine.strong_box_name(n), n)
        for n in ("TheCompleteColumbiaAlbumCollection", "The Singles Box Set", "2013 - X (19CD Boxset)"):
            self.assertTrue(engine.strong_box_name(n), n)


class DSC23(unittest.TestCase):
    def test_DSC23_names_without_spaces_read_word_by_word(self):
        w = engine.words_of_name
        self.assertEqual(w("TheCompleteColumbiaAlbumCollection"), "The Complete Columbia Album Collection")
        self.assertEqual(w("The_Complete_Columbia_Album_Collection"), "The Complete Columbia Album Collection")
        self.assertEqual(w("Vol.2"), "Vol.2")
        self.assertEqual(w("ABBA"), "ABBA")
        self.assertEqual(w("2013 - The Original Mono Recordings"), "2013 - The Original Mono Recordings")
        self.assertTrue(engine.says_box("TheCompleteColumbiaAlbumCollection"))
        self.assertTrue(engine.says_box("TheBoxSet"))
        self.assertFalse(engine.says_box("MyCompleteCollection"))
        self.assertFalse(engine.says_box("BoxOfficeHits"))
        self.assertTrue(engine._names_release("TheCompleteColumbiaAlbumCollection",
                                              "The Complete Columbia Album Collection"))


if __name__ == "__main__":
    unittest.main()
