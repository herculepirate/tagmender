# DSC-22 (docs/MATCHING_RULES.md): a folder named as an album ("2013 - The Original Mono
# Recordings": a year, " - ", a title) holding album folders whatever their names ("(1956) Miles
# Davis - 'Round About Midnight" .. nine of them) and album artists is one album - the release a
# folder of it is matched to for sure - when the folder's name names that release and every
# other folder fits one of its discs. Found live: Miles Davis - The Original Mono Recordings
# (Columbia/Legacy 88883 75664 2): three discs matched to the box by their disc IDs, the other
# six each tagged as the original album; nine albums, never one. TRK-12: a title naming its other
# title in brackets ("I Wants To Stay Here (aka I Loves You Porgy)") agrees with either.
# Synthetic data only.
import os as _prf_os  # noqa: E402


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import sys  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
import engine  # noqa: E402
import match_core as mc  # noqa: E402

ARTIST = t10.ARTIST
WORDS = ("Dreams", "Live", "Questions", "Answers", "Sketches", "Blue", "Porgy", "Prince", "Newport")
BOX = "Mono Recordings"


def box_release(n=9):
    return t10.release("mb-box", BOX, WORDS[:n], disc_titles=WORDS[:n])


class DSC22(t10.DSC10Base):
    def box(self, name=f"2013 - The {BOX}", n=9, guest=True):
        """N album folders in an album-named folder, each named by its year and title, each tagged
        as its own album (no disc tag); the last one by the artist with a guest."""
        top = self.lib / ARTIST / name
        for k in range(n):
            who = f"{ARTIST} & Guest" if guest and k == n - 1 else ARTIST
            t10.disc(top, f"({1956 + k}) {who} - {WORDS[k]}", WORDS[k], WORDS[k], artist=who, freq=300 + 100 * k)
        return top

    def test_DSC22_the_folders_are_one_set_whatever_their_names(self):
        top = self.box()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]))
        gs = eng.albums_in(self.lib)
        self.assertEqual(len(gs), 9)
        self.assertEqual({g.set_shape for g in gs}, {"titled"})
        self.assertEqual({len(g.siblings) for g in gs}, {9})
        self.assertEqual({g.set_folder for g in gs}, {top})

    def test_DSC22_one_album_of_nine_discs(self):
        top = self.box()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 1, [(p.release_id, p.source_dir) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.source_dir), ("identified", "mb-box", str(top)))
        self.assertEqual([t["discnumber"][0] for t in p.targets], [str(d) for d in range(1, 10) for _ in range(3)])
        self.assertEqual({t["totaldiscs"][0] for t in p.targets}, {"9"})

    def test_DSC22_discs_matched_to_their_own_albums_are_claimed_by_the_box(self):
        # (six folders matched alone to standalone releases of their albums - the original LPs -,
        # three to the box: the box, which the folder's name names, claims them all)
        top = self.box()
        alone = [t10.release(f"mb-alone-{k}", WORDS[k], (WORDS[k],), barcode="") for k in range(3, 9)]
        eng = self.engine(t10.DiscHttp(mb=[box_release()] + alone))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 1, sorted((p.release_id, Path(p.source_dir).name) for p in props))
        self.assertEqual((props[0].release_id, props[0].source_dir), ("mb-box", str(top)))
        self.assertEqual(len(props[0].files), 27)

    def test_DSC22_a_folder_not_named_as_the_release_keeps_them_apart(self):
        self.box(name="2013 - Something Else Entirely")
        alone = [t10.release(f"mb-alone-{k}", WORDS[k], (WORDS[k],), barcode="") for k in range(3, 9)]
        eng = self.engine(t10.DiscHttp(mb=[box_release()] + alone))
        props = eng.proposals(self.lib)
        self.assertGreater(len(props), 1)                    # (never one album of the box by a guess)
        self.assertFalse(any(len(p.files) == 27 for p in props))

    def test_DSC22_never_an_artists_folder_nor_various_artists(self):
        # (an artist's folder is never named with a year first - "Band J - Discography" - and is
        # not named as an album: it is no set; "2013 - Band J" is a self-titled album's folder: the
        # claim still asks that its name name the release)
        dirs = [Path(f"({1956 + k}) {WORDS[k]}") for k in range(9)]
        self.assertEqual(engine._titled_set(self.lib / f"{ARTIST} - Discography", [], [], {}, {}), "")
        other = self.lib / "x" / f"2013 - The {BOX}"
        dirs2 = [other / d.name for d in dirs]
        files2 = [d / "01.flac" for d in dirs2]
        found2 = {d: [f] for d, f in zip(dirs2, files2)}
        self.assertEqual(engine._titled_set(other, dirs2, files2, {f: ("tags", "various artists", "a") for f in files2},
                                            found2), "")
        self.assertEqual(engine._titled_set(other, dirs2, files2, {f: ("tags", "band j", "a") for f in files2},
                                            found2), "titled")
        self.assertEqual(engine._titled_set(self.lib / "x" / BOX, [self.lib / "x" / BOX / d.name for d in dirs2],
                                            files2, {}, {}), "")   # (no year first: not named as an album)

    def test_DSC22_the_look_up_is_not_slowed(self):
        # (the shape is worked out from names and tags already read: no request, no file read)
        self.box()
        eng = self.engine(t10.DiscHttp(mb=[box_release()]))
        t = time.perf_counter()
        eng.albums_in(self.lib)
        self.assertLess(time.perf_counter() - t, 5.0)


class TRK12(unittest.TestCase):
    def test_TRK12_a_title_and_its_other_name(self):
        agree = mc.track_titles_agree
        self.assertTrue(agree("I Wants To Stay Here (aka I Loves You Porgy)", "I Loves You, Porgy"))
        self.assertTrue(agree("I Wants To Stay Here (aka I Loves You Porgy)", "I Wants to Stay Here"))
        self.assertTrue(agree("I Loves You, Porgy", "I Wants To Stay Here [a.k.a. I Loves You Porgy]"))
        self.assertTrue(agree("Song A (aka Song B)", "Song B (also known as Song A)"))
        self.assertFalse(agree("Song A (aka Song B)", "Song C"))
        self.assertFalse(agree("Song A (aka Song B)", "Song C (aka Song D)"))
        self.assertFalse(agree("Gone", "Gone, Gone, Gone"))


if __name__ == "__main__":
    unittest.main()
