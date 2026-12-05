"""SPD-17: an album applied beside a look-up (its files renamed and moved, its folder gone) never
sends the look-up's scan over the whole library root: in the app it read 2,834 artists' folders
over a network share - hours, every look-up worker waiting behind the scan's lock, the Apply
queued behind it. Only the folders holding the albums asked for are read. Generated audio."""
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gui as tg  # noqa: E402,F401  (sets the isolated config)
import test_engine as te  # noqa: E402
import engine  # noqa: E402


class AppliedAlbumGone(te.Base):
    def setUp(self):
        super().setUp()
        self.g = self.album("Band G", "Album G")
        self.h = self.album("Band H", "Album H")
        self.k = self.album("Band K", "Album K")

    def test_a_gone_album_reads_nothing_but_the_others_folders(self):
        e = self.engine(te.FakeHttp())
        keys = {a["key"] for a in e.listing(str(self.lib))["albums"]}
        g_key = next(k for k in keys if "Album G" in k)
        shutil.rmtree(self.g)                                  # (applied: moved into the library)
        whole = []
        real = engine._albums_iter

        def spy(eng, path, skip=(), within=None, walked=None):
            if within is None:
                whole.append(path)
            return real(eng, path, skip, within, walked)
        with mock.patch.object(engine, "_albums_iter", spy):
            got = engine._albums_of_keys(e, str(self.lib), {k for k in keys if "Album K" not in k})
        self.assertEqual(whole, [], "the whole library was read")
        self.assertEqual(sorted(str(g.folder) for g in got), sorted([str(self.h)]))
        self.assertNotIn(g_key, {engine.group_key(g.folder, g.files) for g in got})


if __name__ == "__main__":
    unittest.main()
