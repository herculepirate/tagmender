"""A concert recording no database lists (user, 2026-12-04: moe. - "2017-08-27 LOCKN' Festival -
Arrington, VA", "2017-03-31 New Haven, CT [3CD]" ... left Unresolved, two of them shown under a
rejected Discogs release's name, "Moe. - Live At The 2019 Peach Music Festival"):

- LIV-1: an album whose folder or album names a show's date, that no MusicBrainz or Discogs
  listing is, every file naming its artist, album and title, keeps its own tags (album known from
  your tags, nothing of a database written) with a note - never while a database did not answer;
- an Unresolved album is named as your files name it, never as the release it did not fit."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import engine  # noqa: E402
import plan as pl  # noqa: E402

SHOW = "2017-08-27 LOCKN' Festival - Arrington, VA"


class ShowDate(unittest.TestCase):
    def test_a_date_in_the_name(self):
        for s in (SHOW, "moe. 2017.03.31 New Haven", "1977-05-08 Barton Hall"):
            self.assertTrue(engine._SHOW_DATE.search(s), s)
        for s in ("2017 - Not Normal", "Live 2017-13-01", "20170827", "2017-08 Tour", "12017-08-27"):
            self.assertFalse(engine._SHOW_DATE.search(s), s)


class LiveShow(te.Base):
    def test_a_show_no_database_lists_keeps_its_own_tags(self):
        d = self.album("moe.", SHOW, n=3, folder="2017 - " + SHOW)
        a = self.engine(te.FakeHttp()).plan(d)["albums"][0]
        self.assertEqual(a["identification"]["tier"], "album_only", a["identification"])
        self.assertTrue(any("(LIV-1)" in w for w in a["identification"]["why"]), a["identification"])
        self.assertEqual(a["release"]["album"], [SHOW])
        reason = a["files"][0]["changes"]["tagmender_reason"][0]
        self.assertIn("a live show no database lists", reason)
        for fe in a["files"]:                            # (nothing of a database written)
            self.assertFalse(set(fe["changes"]) - {"tagmender", "tagmender_reason", "discogs_pressing",
                                                   "totaltracks", "totaldiscs"}, fe["changes"])

    def test_no_date_stays_unresolved_and_is_named_as_your_files_name_it(self):
        d = self.album("moe.", "Some Show", n=3)
        a = self.engine(te.FakeHttp()).plan(d)["albums"][0]
        self.assertEqual(a["identification"]["status"], "unresolved")
        self.assertEqual(a["release"].get("album"), ["Some Show"])

    def test_not_while_a_database_did_not_answer(self):
        d = self.album("moe.", SHOW, n=3, folder="2017 - " + SHOW)
        a = self.engine(te.FakeHttp(mb_down=True)).plan(d)["albums"][0]
        self.assertFalse(any("(LIV-1)" in w for w in a["identification"].get("why") or []), a["identification"])

    def test_a_file_without_its_title_is_not_kept(self):
        d = self.album("moe.", SHOW, n=3, folder="2017 - " + SHOW)
        from mutagen.flac import FLAC
        t = FLAC(sorted(d.glob("*.flac"))[0])
        del t["title"]
        t.save()
        a = self.engine(te.FakeHttp()).plan(d)["albums"][0]
        self.assertFalse(any("(LIV-1)" in w for w in a["identification"].get("why") or []), a["identification"])


class UnresolvedNamedAsYourFiles(unittest.TestCase):
    def test_the_rejected_release_is_not_the_albums_name(self):
        self.assertEqual(engine._as_your_files_name_it([]), {})
        self.assertEqual(pl.Proposal(source_dir="/x", files=[]).release, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
