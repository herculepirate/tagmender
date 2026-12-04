"""Long lists (user, 2026-12-04: the whole library added, 1112 folders over a network share,
read at 45 MB/s for many minutes; "Tagmender needs to be optimized for long lists"):

- SPD-4: a FLAC's tags are read from its comment block alone, its pictures skipped - the same
  tags mutagen reads, a broken or unusual file read by mutagen;
- SPD-5: a folder's deluxe names are listed once while it is unchanged, not once per album;
- SPD-6: an album's key resolves each folder once, a file only when it is a link;
- SPD-7: the remembered tags are kept between runs (a missing or broken file: none);
- SPD-8: the files' tags are read several at once, remembered as one at a time are."""
import base64
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0869_perf_listing as pl  # noqa: E402
import engine  # noqa: E402
import exclusions as ex  # noqa: E402
import match_albums as ma  # noqa: E402

from mutagen.flac import FLAC, Picture  # noqa: E402


def mutagen_meta(p):
    with mock.patch.object(ex, "_flac_comments", lambda _p: None):
        return ex._read_file_meta(p)


class FlacComments(te.Base):
    def flac(self, name="01.flac", **tags):
        p = pl.track(self.tmp / name, **tags)
        return p

    def test_the_same_tags_as_mutagen(self):
        p = self.flac(album="Ä Album", artist=["A", "B"], title="x=y", tracknumber=1)
        f = FLAC(p)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", os.urandom(300_000)
        f.add_picture(pic)
        f["metadata_block_picture"] = base64.b64encode(pic.write()).decode()
        f["artist"] = ["A", "B"]
        f.save()
        self.assertIsNotNone(ex._flac_comments(p))
        self.assertEqual(ex._read_file_meta(p), mutagen_meta(p))

    def test_pictures_are_not_read(self):
        p = self.flac(album="A")
        f = FLAC(p)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", os.urandom(2_000_000)
        f.add_picture(pic)
        f.save()
        real, got = open, []

        class Counting:
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.fh.close()

            def read(self, n=-1):
                b = self.fh.read(n)
                got.append(len(b))
                return b

            def seek(self, *a):
                return self.fh.seek(*a)
        with mock.patch("builtins.open", lambda *a, **k: Counting(real(*a, **k))):
            ex._flac_comments(p)
        self.assertLess(sum(got), 64_000)

    def test_not_a_plain_flac_is_mutagens(self):
        p = self.tmp / "x.flac"
        p.write_bytes(b"RIFF....not flac")
        self.assertIsNone(ex._flac_comments(p))
        self.assertEqual(ex._read_file_meta(p)["format"], ["flac"])


class DeluxeNames(unittest.TestCase):
    def test_listed_once_while_unchanged(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        for n in ("A", "A (Deluxe Edition)", "B"):
            (d / n).mkdir()
        calls = []
        real = os.listdir
        with mock.patch.object(ma.os, "listdir", lambda p: calls.append(p) or real(p)):
            self.assertEqual(ma._deluxe_names(d), ["A (Deluxe Edition)"])
            ma._deluxe_names(d)
            self.assertEqual(len(calls), 1)
            st = os.stat(d)
            (d / "C [Deluxe]").mkdir()
            os.utime(d, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
            self.assertEqual(ma._deluxe_names(d), ["A (Deluxe Edition)", "C [Deluxe]"])


class GroupKey(te.Base):
    def test_a_link_is_resolved(self):
        a = pl.track(self.tmp / "real" / "01.flac", album="A")
        (self.tmp / "links").mkdir()
        os.symlink(a, self.tmp / "links" / "01.flac")
        key = engine.group_key(self.tmp / "links", [self.tmp / "links" / "01.flac"])
        self.assertIn(os.path.realpath(a), key.split("|"))

    def test_the_folder_resolved_once(self):
        fs = [pl.track(self.tmp / "d" / f"{i:02d}.flac", album="A") for i in range(1, 6)]
        with mock.patch.object(engine.os.path, "realpath", wraps=os.path.realpath) as rp:
            engine.group_key(self.tmp / "d", fs)
        self.assertEqual(rp.call_count, 2)


class KeptBetweenRuns(te.Base):
    def test_saved_and_loaded(self):
        p = pl.track(self.tmp / "d" / "01.flac", album="A")
        store = {}
        with ex.meta_memo(store):
            ex.read_meta(p)
        f = self.tmp / "store.bin"
        self.assertTrue(ex.save_store(store, f))
        again = {}
        self.assertEqual(ex.load_store(again, f), 1)
        self.assertEqual(again, store)

    def test_old_or_broken_is_nothing(self):
        f = self.tmp / "store.bin"
        self.assertEqual(ex.load_store({}, f), 0)
        f.write_bytes(b"junk")
        self.assertEqual(ex.load_store({}, f), 0)
        ex.save_store({("p", 1, 2, 3, 4): (0.0, b"x")}, f)               # (stored in 1970: too old)
        self.assertEqual(ex.load_store({}, f), 0)


class ReadSeveralAtOnce(te.Base):
    def test_remembered_as_one_at_a_time(self):
        fs = [pl.track(self.tmp / "d" / f"{i:02d}.flac", album="A", title=f"T{i}") for i in range(1, 9)]
        store = {}
        with ex.meta_memo(store):
            got = ex.read_many(fs)
        self.assertEqual(list(got), fs)
        self.assertEqual([m["title"] for m in got.values()], [[f"T{i}"] for i in range(1, 9)])
        self.assertEqual(len(store), 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
