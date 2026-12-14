# DGT-1 (2026-12-13): a Discogs release title with spaces around it (Discogs 6390588: " Legrand Jazz
# + Ascenseur Pour L'Echafaud") is written without them - the album tag, and the folder the naming
# builds from it ("2009 -  Legrand Jazz ...", two spaces, before). Synthetic data, mocked Discogs.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import engine  # noqa: E402


class DGT1_TitleSpaces(te.Base):
    def test_DGT1_the_album_tag_has_no_spaces_around_it(self):
        d = self.album("Band B", "Album B")
        rel = te.dg_release(901, "Band B", " Album B")         # (as Discogs 6390588 has it)
        eng = self.engine(te.FakeHttp(dg=[rel]))
        p = eng.identify(eng.albums_in(d)[0])
        self.assertEqual(p.status, "identified", p.why)
        self.assertEqual({t["album"][0] for t in p.targets}, {"Album B"})

    def test_DGT1_the_copy_is_trimmed_and_the_release_unchanged(self):
        rel = {"title": " A + B ", "tracklist": [{"title": " T1", "position": "1"}]}
        out = engine.discogs_without_repeats(rel)
        self.assertEqual(out["title"], "A + B")
        self.assertEqual(rel["title"], " A + B ")


if __name__ == "__main__":
    unittest.main()
