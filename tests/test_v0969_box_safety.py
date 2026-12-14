"""Box safety, wave D part 1 (2026-12-07, docs/ARCHITECTURE_V2.md 3.5: a set is never split; a music
file never vanishes from a plan). Found by tools/run_gen_benchmark.py --focus boxes (seed 11, --real):
189 wrong moves in four boxes.
SET-0 (c0469, c0471): a box whose disc folders are named and tagged after their original albums
("Atheist – The Collection/1990 - Piece of Time" ...), in a folder whose name reads as its artist's -
each disc identified as its own original and filed apart. The release index finds ONE release that
is the whole tree exactly (every disc of every folder, every disc of the release): the folders are
joined or all kept in place, never moved apart (engine.index_families, whole=True) - even though each
disc is also an album of its own.
DUP-1 (c0368): a box holding one album twice (a hybrid SACD's CD and SACD layers, each in a folder of
its own, alike in titles and lengths): the second folder was read as a copy of the first and left
out of the plan - the box moved, the folder left behind. Folders the index placed on different discs
of the release are never copies (match_albums._drop_duplicate_copies, read_album's set_disc), and a
hybrid SACD's two layers each keep their own medium (engine._set_layer_tracks).
Synthetic albums, mocked providers, a FakeDump index."""
import os
from unittest import mock
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
import test_v0966_set_engine as s  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import match_albums as ma  # noqa: E402

ARTIST = s.ARTIST
INDEX_ARTIST = "Miles Davis"                       # (FakeDump's artist credit of every release)
BOX3 = s.BOX[:3]
AUDIO = (".flac", ".mp3", ".m4a")


def setUpModule():
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def album_release(gid, k):
    """Disc K of BOX alone: the original album s.WORDS[k]."""
    return t10.release(gid, s.WORDS[k], (s.WORDS[k],), barcode="", lens={0: [x * 1000 for x in s.BOX[k]]})


class Base(s.F1Base):
    def moved_apart(self, plan, top):
        """The album folders the files of TOP's tree are filed into, and whether some stay in TOP."""
        roots, stays, planned = set(), False, set()
        for a in plan["albums"]:
            for fe in a.get("files") or ():
                src = str(fe.get("src") or "")
                if Path(src).suffix.lower() not in AUDIO or Path(top) not in Path(src).parents:
                    continue
                planned.add(src)
                dst = fe.get("dst")
                if fe.get("op") in ("move", "copy") and dst and str(dst) != src:
                    d = Path(str(dst)).parent
                    while engine.is_disc_dir(d) and d.parent != d:
                        d = d.parent
                    roots.add(str(d))
                else:
                    stays = True
        return roots, stays, planned


class SET0OriginalAlbumsBox(Base):
    def tree(self, parent_name):
        top = self.lib / INDEX_ARTIST / parent_name
        for k, year in enumerate((1990, 1991, 1993)):
            self.box_disc(top, f"{year} - {s.WORDS[k]}", k)
        return top

    def index(self):
        box, *alone = self.build([("The Collection", BOX3)] + [(s.WORDS[k], [s.BOX[k]]) for k in range(3)])
        return box, alone

    def test_SET0_an_original_albums_box_in_an_artist_named_folder_is_never_moved_apart(self):
        # (c0469: "Atheist – The Collection" - an en dash, a name that reads as the artist's folder)
        top = self.tree(f"{ARTIST} – The Collection")
        box, alone = self.index()
        self.assertEqual({k.name: len(v) for k, v in engine.index_families(top).items()},
                         {f"{y} - {s.WORDS[k]}": 2 for k, y in enumerate((1990, 1991, 1993))})
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[album_release(g, k) for k, g in enumerate(alone)]
                                       + [s.box_release(box, "The Collection", BOX3)]),
                          operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        roots, stays, planned = self.moved_apart(plan, top)
        self.assertEqual(len(planned), 12)
        # (joined - one album folder - or every file where it is: never two album folders, never some left)
        self.assertTrue((len(roots) <= 1 and not (roots and stays)), (roots, stays))

    def test_SET0_the_artist_folder_itself_holding_exactly_a_twofer_stays_together(self):
        # (c0471: "Republika/Republika/2002 - A", "2002 - B": a self-titled box of two originals)
        top = self.lib / INDEX_ARTIST / INDEX_ARTIST
        for k in range(2):
            self.box_disc(top, f"2002 - {s.WORDS[k]}", k)
        box, *_ = self.build([(INDEX_ARTIST, s.BOX[:2])] + [(s.WORDS[k], [s.BOX[k]]) for k in range(2)])
        self.assertEqual(len(engine.index_families(top)), 2)

    def test_SET0_albums_of_an_artist_folder_a_release_does_not_cover_whole_stay_free(self):
        # (an "Original Album Collection" holding two of the three albums there: no tie - the albums
        # they are, filed as before)
        top = self.lib / INDEX_ARTIST
        for k, year in enumerate((1990, 1991, 1993)):
            self.box_disc(top, f"{year} - {s.WORDS[k]}", k)
        self.build([("Original Album Collection", s.BOX[:2])] + [(s.WORDS[k], [s.BOX[k]]) for k in range(3)])
        self.assertEqual(engine.index_families(top), {})


class SPD18_SetCheckReadsEachFileOnce(Base):
    """SPD-18: the set checks read each file's tags once, several at a time - an artist's folder of a
    hundred albums on a network share took six minutes, one file after another, three times over."""
    tree = SET0OriginalAlbumsBox.tree
    index = SET0OriginalAlbumsBox.index

    def test_SPD18_same_ties_each_file_read_once_on_worker_threads(self):
        import threading
        top = self.tree(f"{ARTIST} – The Collection")
        self.index()
        for memo in (engine._ORDERS, engine._LENGTHS, engine._KID_SETS, engine._TIES):
            memo.clear()
        reads, threads = {}, set()
        real = engine.ex.read_meta

        def counted(f, *a, **k):
            reads[str(f)] = reads.get(str(f), 0) + 1
            threads.add(threading.current_thread().name)
            return real(f, *a, **k)
        with mock.patch.object(engine, "WARM_THREADS", 4), mock.patch.object(engine.ex, "read_meta", counted):
            got = engine.index_families(top)
        self.assertEqual({k.name: len(v) for k, v in got.items()},
                         {f"{y} - {s.WORDS[k]}": 2 for k, y in enumerate((1990, 1991, 1993))})
        self.assertEqual(len(reads), 12)
        self.assertEqual(set(reads.values()), {1})
        self.assertTrue(any(t.startswith("tagmender-warm") for t in threads), threads)

    def test_SPD18_a_retag_keeping_size_and_time_is_read_again(self):
        # (review: a job keeping file times rewrites the tags in place - the remembered order is not reused)
        f = next(iter(sorted(self.tree(f"{ARTIST} – The Collection").rglob("*.flac"))))
        engine._ORDERS.clear()
        st = os.stat(f)
        with mock.patch.object(engine, "_track_order", return_value=(1, 1, ())) as first:
            engine._order_of(f)
            engine._order_of(f)
        self.assertEqual(first.call_count, 1)
        os.replace(str(f), str(f) + ".x")
        os.replace(str(f) + ".x", str(f))
        import shutil as _sh
        _sh.copy2(str(f), str(f) + ".y")
        os.replace(str(f) + ".y", str(f))                 # (a new inode, the same size and times)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        with mock.patch.object(engine, "_track_order", return_value=(2, 1, ())) as again:
            self.assertEqual(engine._order_of(f), (2, 1, ()))
        self.assertEqual(again.call_count, 1)


class SET0PartialBoxOfOriginals(Base):
    """c0386: discs 1-4 of a five-album set in an inbox ("New folder"), each disc also its own album:
    one filed, the others kept for their scores - the partial box split."""

    def test_SET0_a_partial_box_of_originals_is_tied_loosely(self):
        top = self.lib / "New folder"
        for k in range(3):
            self.box_disc(top, s.WORDS[k], k)
        self.build([("5 Album Set", s.BOX)] + [(s.WORDS[k], [s.BOX[k]]) for k in range(5)])
        self.assertEqual(engine.index_families(top), {})          # (the albums they may be: not bound)
        self.assertEqual({k.name: len(v) for k, v in engine.index_loose_ties(top).items()},
                         {s.WORDS[k]: 2 for k in range(3)})

    def test_SET0_a_partial_box_is_never_a_disc_moved_alone(self):
        import test_v0942_set0_plan_wide as pw
        import plan as pl
        top = self.lib / "New folder"
        dirs = [self.box_disc(top, s.WORDS[k], k) for k in range(3)]
        files = [sorted(d.glob("*.flac")) for d in dirs]
        props = [pw.prop(d, f, album=s.WORDS[k]) for k, (d, f) in enumerate(zip(dirs, files))]
        tie = {d: set(dirs) - {d} for d in dirs}
        with mock.patch.object(engine, "index_loose_ties", lambda parent: tie if Path(parent) == top else {}):
            # (one filed, two kept: all kept)
            got = pl._sets_split([pw.entry(files[0], "Band J/1970 - Alpha"), pw.entry(files[1]), pw.entry(files[2])],
                                 props)
            self.assertEqual(set(got), {0, 1, 2})
            # (each filed as the album it is: as before)
            got = pl._sets_split([pw.entry(f, f"Band J/{s.WORDS[k]}") for k, f in enumerate(files)], props)
            self.assertEqual(got, {})


class DUP1BoxHoldingOneAlbumTwice(Base):
    """c0368: discs 2 and 3 of a box alike, track for track (titles and lengths), each in its folder."""

    def tree(self):
        top = self.lib / ARTIST / f"{ARTIST} - The Collection"
        self.box_disc(top, "1990 - Alpha", 0)
        self.box_disc(top, "1991 - Beta", 1)
        self.box_disc(top, "2019 - Beta", 1)
        return top

    def media(self):
        return [s.BOX[0], s.BOX[1], s.BOX[1]]

    def test_DUP1_two_discs_alike_in_titles_and_lengths_are_never_copies(self):
        top = self.tree()
        (gid,) = self.build([("The Collection", self.media())])
        rel = s.box_release(gid, "The Collection", self.media())
        for t in rel["media"][2]["tracks"]:              # (one album twice: the same titles on discs 2 and 3)
            t["title"] = t["recording"]["title"] = t["title"].replace("Gamma", "Beta")
        dest = self.tmp / "filed"
        dest.mkdir()
        eng = self.engine(t10.DiscHttp(mb=[rel]), operation="move", destination=str(dest))
        plan = eng.plan(self.lib)
        roots, stays, planned = self.moved_apart(plan, top)
        self.assertEqual(len(planned), 12, sorted(Path(f).parent.name + "/" + Path(f).name for f in planned))
        self.assertTrue((len(roots) <= 1 and not (roots and stays)), (roots, stays))
        a = next(a for a in plan["albums"] if len(a.get("files") or ()) == 12)
        self.assertEqual(a.get("release_id") or (a.get("identification") or {}).get("release_id") or gid, gid)

    def test_DUP1_read_album_keeps_two_folders_the_index_placed_on_two_discs(self):
        top = self.tree()
        dirs = {top / "1990 - Alpha": 1, top / "1991 - Beta": 2, top / "2019 - Beta": 3}
        album = ma.read_album(top, top.parent.name, top.name, disc_dirs=dirs)
        self.assertEqual(len(album["tracks"]), 12)
        self.assertFalse(album.get("dropped_formats"))
        self.assertEqual(sorted({t["disc"] for t in album["tracks"]}), [1, 2, 3])
        # (without the index's placing, the second folder is a copy of the first: as before)
        self.assertEqual(len(ma.read_album(top, top.parent.name, top.name)["tracks"]), 8)


class DUP1OnlyWhatTheReadingDropped(Base):
    """R5 (wave C review): DUP-1 listed any file of the album not in the plan as "a copy of another track
    of this album" - a version you did not choose, a bonus track. Only the files read_album dropped."""

    def trio(self):
        top = self.lib / ARTIST / f"{ARTIST} - Trio"
        self.box_disc(top, "", 0, album="Trio")                        # (01..04.flac)
        return top

    def test_DUP1_the_version_not_chosen_is_no_copy(self):
        import plan as pl
        top = self.trio()
        for i, sec in enumerate((201, 233, 187, 254)):                 # (another version: other audio, lengths)
            flac(top, f"{i + 1:02d} (2024 Remix).flac", sec, freq=1500 + 31 * i, title=f"Remix {i}",
                 track=str(i + 1), album="Trio", albumartist=ARTIST, artist=ARTIST)
        (gid,) = self.build([("Trio", [s.BOX[0]])])
        eng = self.engine(t10.DiscHttp(mb=[s.box_release(gid, "Trio", [s.BOX[0]])]))
        mine = [str(top / f"{i + 1:02d}.flac") for i in range(4)]
        eng.force = {os.path.realpath(top): [{"ref": f"https://musicbrainz.org/release/{gid}", "files": mine,
                                              "only": True}]}
        props = eng.proposals(self.lib)
        p = next(p for p in props if p.release_id == gid)
        self.assertFalse(getattr(p, "left_copies", None))
        self.assertEqual(sorted(p.group_files), sorted(mine))
        entry = pl.build(props, eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        self.assertFalse([x for x in entry.get("skipped") or () if x["rule"] == "duplicate_copy"])

    def test_DUP1_a_file_the_reading_kept_is_never_listed_as_a_copy(self):
        top = self.trio()
        eng = self.engine(t10.DiscHttp(mb=[]))
        g = eng.albums_in(self.lib)[0]
        prop = engine.planmod.Proposal(source_dir=str(top), files=[str(f) for f in g.files[:3]],
                                       status="unresolved")
        eng._finish(prop, g)                              # (a file left out, but no copy the reading dropped)
        self.assertFalse(getattr(prop, "left_copies", None))
        eng._note_dropped({"dropped_paths": [str(g.files[3])]})
        prop = engine.planmod.Proposal(source_dir=str(top), files=[str(f) for f in g.files[:3]],
                                       status="unresolved")
        eng._finish(prop, g)
        self.assertEqual(set(prop.left_copies), {str(g.files[3])})


class DUP1SameAudioOnTwoDiscFolders(Base):
    def test_DUP1_the_same_audio_in_two_disc_folders_is_each_discs_own(self):
        # (c0069: a 16-disc set's "[untitled]" tracks, alike on every disc, read as copies of each
        # other - 30 of its 36 files left out of the album)
        top = self.lib / "Stuff" / "Set"
        for d in ("CD1", "CD2"):
            for i, sec in enumerate((61, 92)):
                flac(top / d, f"{i + 1:02d} - [untitled].flac", sec, freq=400 + 9 * i, title="[untitled]",
                     track=str(i + 1))
        album = ma.read_album(top, top.parent.name, top.name)
        self.assertEqual(len(album["tracks"]), 4)
        self.assertFalse(album.get("dropped_tracks"))
        # (one folder holding the same audio twice, in two formats or names: a copy, as before)
        flac(top / "CD1", "01 - [untitled] (copy).flac", 61, freq=400, title="[untitled]", track="1")
        self.assertEqual(len(ma.read_album(top, top.parent.name, top.name)["tracks"]), 4)


class DUP1HybridSACDLayers(Base):
    def test_DUP1_a_hybrid_sacds_two_layers_each_in_its_folder_keep_their_media(self):
        # (c0368 itself: '走過1999' as "Hybrid SACD (CD layer)" and "(SACD layer, 2 channels)")
        rel = s.box_release("mb-box", "The Collection", [s.BOX[0], s.BOX[1], s.BOX[1]])
        rel["media"][1]["format"] = "Hybrid SACD (CD layer)"
        rel["media"][2]["format"] = "Hybrid SACD (SACD layer, 2 channels)"
        for t in rel["media"][2]["tracks"]:
            t["title"] = t["recording"]["title"] = t["title"].replace("Gamma", "Beta")
        tracks = [{"disc": d, "num": n} for d in (1, 2, 3) for n in range(1, 5)]
        album = {"~set_discs": True, "tracks": tracks}
        got = engine._set_layer_tracks(album, rel, 12)
        self.assertEqual(got, [[d, n - 1] for d in (1, 2, 3) for n in range(1, 5)])
        # (one layer's folder only, or no set placing: one layer per disc, as before)
        self.assertIsNone(engine._set_layer_tracks({"tracks": tracks}, rel, 12))
        self.assertIsNone(engine._set_layer_tracks(dict(album, tracks=tracks[:8]), rel, 8))


if __name__ == "__main__":
    unittest.main(verbosity=2)
