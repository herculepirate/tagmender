# ARU-1 (docs/MATCHING_RULES.md): files that carry no artist, in a folder of a generic container's
# name ("Downloads/New folder", "Music/Stuff"): the folder's name was taken as the album artist and
# its similarity to every release's credit was low (0.11-0.38), holding albums whose title, track
# count and lengths all agree (benchmark C4). Now the artist is unknown, not different: it is left
# out of the confidence, and the album is decided on its title and its lengths (your track count,
# 3 tracks at least, the lengths agreeing). A folder named as an artist still holds another artist's
# release. Synthetic fixtures, no network.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import executor  # noqa: E402
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402
import plan as planmod  # noqa: E402

CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])


class ARU1_GenericFolder(unittest.TestCase):
    def test_ARU1_generic_container_names(self):
        for name in ("Downloads", "New folder", "New folder (2)", "Stuff", "Music", "untitled folder", "Incoming"):
            self.assertTrue(ma.generic_container(name), name)

    def test_ARU1_artist_names_are_not(self):
        for name in ("Pendragon", "Big Brave", "Klaus Schulze", "Musica Antiqua Köln", "The Downloads Band", ""):
            self.assertFalse(ma.generic_container(name), name)


def album(**kw):
    a = {"artist": "Downloads", "title": "Red Shoes", "year": 2007, "discs": 1,
         "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": 100.0 * (i + 1)} for i in range(4)],
         "barcodes": set(), "catnos": set()}
    a.update(kw)
    return a


def cand(secs, artist="Band P", title="Red Shoes"):
    return {"id": "r1", "title": title, "artist": artist, "year": 2007, "country": "DE", "barcodes": set(),
            "catnos": set(), "labels": [], "formats": ["CD"], "disc_count": 1,
            "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": s} for i, s in enumerate(secs)]}


class ARU1_Score(unittest.TestCase):
    def test_ARU1_an_unknown_artist_is_left_out_of_the_confidence(self):
        known = mc.score_candidate(album(), cand([100.0, 200.0, 300.0, 400.0]), CFG)
        unknown = mc.score_candidate(album(artist_unknown=True), cand([100.0, 200.0, 300.0, 400.0]), CFG)
        self.assertGreater(unknown["confidence"], known["confidence"])
        self.assertTrue(unknown.get("artist_unknown"))
        self.assertFalse(known.get("artist_unknown"))


class ARU1_Engine(te.Base):
    def run_it(self, d, rels):
        eng = self.engine(te.FakeHttp(mb=rels))
        return eng, eng.identify(eng.albums_in(d)[0])

    def no_artist_album(self, parent, folder, n=4):
        return self.album(parent, "Red Shoes", n=n, folder=folder, albumartist="")

    def test_ARU1_title_and_lengths_decide_in_a_generic_folder(self):
        d = self.no_artist_album("Downloads", "New folder")                 # (files of 10 ... 40 s)
        mine = te.mb_release("mb-p", "Band P", "Red Shoes", lens=[10000, 20000, 30000, 40000])
        eng, p = self.run_it(d, [mine])
        self.assertEqual(p.status, "identified", p.why)
        self.assertEqual({t.get("albumartist", [""])[0] for t in p.targets}, {"Band P"})
        # (idempotent: planned again on its own written files - an artist tag now - nothing to change)
        executor.Executor(planmod.build([p], eng.profile, "job1")).run()
        eng2, p2 = self.run_it(d, [mine])
        self.assertEqual((p2.status, p2.release_id), (p.status, p.release_id), p2.why)
        b = planmod.build([p2], eng2.profile, "job2")["albums"][0]
        self.assertFalse(planmod.has_work(b), [fe.get("changes") for fe in b["files"]])

    def test_ARU1_not_when_the_lengths_disagree(self):
        d = self.no_artist_album("Downloads", "New folder")
        other = te.mb_release("mb-q", "Elena Costa", "Red Shoes", lens=[45000, 61000, 77000, 93000])
        _, p = self.run_it(d, [other])
        self.assertNotEqual(p.status, "identified", p.why)

    def test_ARU1_a_folder_named_as_an_artist_still_holds_anothers_release(self):
        # (the folder names an artist: the artist is known, and it differs)
        d = self.no_artist_album("Band Q", "Red Shoes")
        mine = te.mb_release("mb-p", "Band P", "Red Shoes", lens=[10000, 20000, 30000, 40000])
        _, p = self.run_it(d, [mine])
        self.assertNotEqual(p.status, "identified", p.why)

    def test_ARU1_not_for_two_tracks(self):
        # (two tracks' lengths are no album's proof without its artist)
        d = self.no_artist_album("Downloads", "New folder", n=2)
        mine = te.mb_release("mb-p", "Band P", "Red Shoes", lens=[10000, 20000])
        _, p = self.run_it(d, [mine])
        self.assertNotEqual(p.status, "identified", p.why)


if __name__ == "__main__":
    unittest.main()
