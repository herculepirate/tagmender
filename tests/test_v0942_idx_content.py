# IDX-1 / SET-1 (docs/MATCHING_RULES.md), 2026-12-06: an album identified by its CONTENT - its
# discs' track lengths looked up in the local release index, aligned (a file too many or a track
# missing) - whatever its tags and folder names say, when the search did not identify it; a file the
# release does not list (a hidden track) rides with the album, tagged from its disc; SET-1 in an
# artist's folder joins a release's discs when their folders are named as its discs, never a
# self-titled twofer of two albums of their own. Found by tools/run_gen_benchmark.py (no album
# named): untagged albums, discs with a hidden track, "Disc 1 - Title" folders in the artist's own
# folder, a self-titled twofer's artist folder holding its two albums. Synthetic.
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
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST = t10.ARTIST
SIX = (61, 74, 87, 99, 112, 125)                 # (an album's six track lengths, s)
TWO = [(31, 43, 57), (36, 48, 63)]               # (a twofer's discs)


class IDXBase(t10.DSC10Base):
    def setUp(self):
        super().setUp()
        engine._INDEX_CONN.__dict__.clear()
        ri.default_index_path().unlink(missing_ok=True)

    def tearDown(self):
        engine._INDEX_CONN.__dict__.clear()
        super().tearDown()

    def build(self, releases):
        """The release index of RELEASES [(title, [disc lengths, s])]; their gids."""
        d = FakeDump(seed=11)
        gids = [d.add_release(t, [{"lengths": [s * 1000 for s in m]} for m in media])[1] for t, media in releases]
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        return gids

    def untagged(self, folder, lens, extra=None):
        for i, s in enumerate(lens):
            flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        if extra:
            flac(folder, f"Track {len(lens) + 1:02d}.flac", extra, freq=900)
        return folder


class IDX1(IDXBase):
    def mb(self, gid, title="Six Pieces"):
        return t10.release(gid, title, ("Piece",), lens={0: [s * 1000 for s in SIX]}, barcode="")

    def test_IDX1_an_untagged_album_is_identified_by_its_lengths(self):
        # (IDX-1 (d), 2026-12-07: an exact content hit under 7 tracks needs names that agree - the
        # folder names the album here; six untagged tracks in "Stuff/unknown rip" write nothing now,
        # tests/test_v0963_idx1_content_proof.py; seven are identified by their lengths alone there)
        top = self.untagged(self.lib / "Miles Davis" / "Miles Davis - Six Pieces", SIX)
        (gid,) = self.build([("Six Pieces", [SIX])])
        eng = self.engine(t10.DiscHttp(mb=[self.mb(gid)]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 1)
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.source_dir), ("identified", gid, str(top)))
        self.assertTrue(any("IDX-1" in n for n in p.notes), p.notes)

    def test_IDX1_a_hidden_track_rides_with_the_album(self):
        # (decision 17: an aligned content hit needs names that agree - the folder names the album)
        self.untagged(self.lib / "Stuff" / "Miles Davis - Six Pieces", SIX, extra=40)
        (gid,) = self.build([("Six Pieces", [SIX])])
        eng = self.engine(t10.DiscHttp(mb=[self.mb(gid)]))
        p = eng.proposals(self.lib)[0]
        # (a file too many: another edition's, perhaps - the album, not its pressing: album level)
        self.assertEqual((p.status, p.tier, p.release_id), ("identified", "album_only", ""))
        self.assertTrue(p.guessed_pick)
        self.assertFalse(any(t.get("musicbrainz_albumid") for t in p.targets))
        self.assertEqual(len(p.files), 7)
        last = dict(zip(p.files, p.targets))[next(f for f in p.files if f.endswith("Track 07.flac"))]
        self.assertEqual(last["tracknumber"], ["7"])
        self.assertEqual(last["album"], ["Six Pieces"])
        self.assertNotIn("musicbrainz_recordingid", last)

    def tagged(self, folder, lens, album, artist, **extra):
        for i, s in enumerate(lens):
            flac(folder, f"{i + 1:02d}.flac", s, freq=300 + 20 * i, album=album, artist=artist, albumartist=artist,
                 title=f"T{i}", track=str(i + 1), **extra)
        return folder

    def test_IDX1_never_takes_lengths_against_the_files_names(self):
        # (another album's tags, the same six lengths: never identified as the indexed release)
        self.tagged(self.lib / "Other Artist" / "Hidden Album", SIX, "Hidden Album", "Other Artist")
        (gid,) = self.build([("Six Pieces", [SIX])])
        p = self.engine(t10.DiscHttp(mb=[self.mb(gid)])).proposals(self.lib)[0]
        self.assertNotEqual(p.release_id, gid)
        self.assertFalse(any("IDX-1" in n for n in p.notes or ()))

    def test_IDX1_never_over_a_release_the_files_name_the_index_lacks(self):
        self.tagged(self.lib / "Stuff" / "rip", SIX, "", "", musicbrainz_albumid="ffffffff-0000-4000-8000-00000000abcd")
        (gid,) = self.build([("Six Pieces", [SIX])])
        p = self.engine(t10.DiscHttp(mb=[self.mb(gid)])).proposals(self.lib)[0]
        self.assertNotEqual(p.release_id, gid)

    def test_IDX1_a_pick_below_auto_is_never_proven(self):
        import plan as pl
        # (IDX-1 (d): names that agree, as above - the content hit is taken, then checked here)
        self.untagged(self.lib / "Miles Davis" / "Miles Davis - Six Pieces", SIX)
        (gid,) = self.build([("Six Pieces", [SIX])])
        p = self.engine(t10.DiscHttp(mb=[self.mb(gid)])).proposals(self.lib)[0]
        self.assertEqual((p.status, p.release_id), ("identified", gid), p.why)
        if float(p.confidence or 0) < 90:
            self.assertTrue(p.guessed_pick)
            self.assertFalse(pl._proven(p))

    def test_IDX1_a_few_lengths_prove_nothing(self):
        # (three tracks: a bonus folder's - never identified by lengths alone)
        self.untagged(self.lib / "Stuff" / "Bonus", SIX[:3])
        (gid,) = self.build([("Three", [SIX[:3]])])
        eng = self.engine(t10.DiscHttp(mb=[self.mb(gid)]))
        self.assertNotEqual(eng.proposals(self.lib)[0].status, "identified")


class SET1ArtistFolder(IDXBase):
    def test_SET1_disc_folders_in_an_artists_folder_are_its_discs(self):
        t10.disc(self.lib / ARTIST, "Disc 1 - Alpha", "Alpha", "Alpha 0", lens=TWO[0], freq=300)
        t10.disc(self.lib / ARTIST, "Disc 2 - Beta", "Beta", "Beta 0", lens=TWO[1], freq=500)
        self.build([("The Pair", TWO), ("Alpha", TWO[:1])])
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertEqual({g.set_shape for g in eng.albums_in(self.lib)}, {"index"})

    def test_SET1_a_self_titled_twofer_of_albums_of_their_own_is_not_joined(self):
        t10.disc(self.lib / ARTIST, f"2001 - {ARTIST}", ARTIST, "Alpha 0", lens=TWO[0], freq=300)
        t10.disc(self.lib / ARTIST, "2002 - Live", "Live", "Beta 0", lens=TWO[1], freq=500)
        self.build([(ARTIST, TWO), (ARTIST, TWO[:1]), ("Live", TWO[1:])])
        eng = self.engine(t10.DiscHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(self.lib)))

    def test_SET1_two_albums_of_their_own_never_by_their_group(self):
        # (each disc a one-disc release of the twofer's own release group too: still its own album)
        self.build([("Pals", TWO), ("Pals", TWO[:1]), ("Pals", TWO[1:])])
        conn = engine._index_conn()
        self.assertTrue(engine._disc_standalone(conn, [s * 1000 for s in TWO[0]]))


if __name__ == "__main__":
    unittest.main()
