"""DGL-LOC review fixes (decision 33): a barcode's leading zeros (Discogs ignores them), the album's
notes when Discogs answered locally on the search worker's thread, fields only a live answer
carries never a reason to write, the release's page address only live, and a dump's build that
never skips a release silently and leaves a complete file or none.

    ./run_tests.sh tests/test_v0977_dgloc_review.py
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import discogs_local as dl  # noqa: E402
from test_v0974_dgloc_data import API, write_dump, _quiet  # noqa: E402

SEARCH = API + "database/search?type=release&per_page=%d&barcode=%s"

# One album pressed twice: its barcode typed as a 13-digit EAN on one, a 12-digit UPC on the
# other (Discogs lists both for either form), and a third release with other digits.
ZEROS_XML = """<releases>
<release id="1" status="Accepted"><title>A</title><identifiers><identifier type="Barcode" value="0 075678 15302 0"/></identifiers><tracklist/></release>
<release id="2" status="Accepted"><title>A</title><identifiers><identifier type="Barcode" value="075678153020"/></identifiers><tracklist/></release>
<release id="3" status="Accepted"><title>B</title><identifiers><identifier type="Barcode" value="756781530201"/></identifiers><tracklist/></release>
</releases>
"""


class _Data(unittest.TestCase):
    XML = ZEROS_XML

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="dgloc-review-"))
        cls.env = os.environ.pop("TAGMENDER_NO_DISCOGS_LOCAL", None)
        cls.data = cls.tmp / "discogs_data.sqlite"
        dl.build(write_dump(cls.tmp / "dump", cls.XML), cls.data, progress=_quiet, workers=1)
        dl.DATA_PATH = cls.data
        dl._TL.__dict__.pop("state", None)
        dl._SETTING.update(at=float("inf"), on=True)

    @classmethod
    def tearDownClass(cls):
        dl.DATA_PATH = None
        dl._TL.__dict__.pop("state", None)
        dl._SETTING.update(at=0.0, on=True)
        if cls.env is not None:
            os.environ["TAGMENDER_NO_DISCOGS_LOCAL"] = cls.env
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def ids(self, url):
        text = dl.answer(url)
        return None if text is None else [r["id"] for r in json.loads(text)["results"]]


class DglocLeadingZerosTest(_Data):
    def test_dgloc_barcode_leading_zeros_both_forms_list_both(self):
        # (L1: Discogs ignores leading zeros - the 12-digit UPC and the 13-digit EAN list the same
        # releases; the exact digits alone would answer a strict subset that looks complete)
        for q in ("0075678153020", "075678153020", "75678153020", "0%20075678%2015302%200"):
            with self.subTest(q=q):
                self.assertEqual(self.ids(SEARCH % (15, q)), [1, 2])
                got = json.loads(dl.answer(SEARCH % (15, q)))["pagination"]
                self.assertEqual(got["items"], 2)
        # (other digits stay another barcode)
        self.assertEqual(self.ids(SEARCH % (15, "756781530201")), [3])

    def test_dgloc_barcode_leading_zeros_completeness_on_the_union(self):
        # (one page of 1 cannot hold both: not answered, whichever form was typed)
        for q in ("0075678153020", "075678153020"):
            with self.subTest(q=q):
                self.assertIsNone(dl.answer(SEARCH % (1, q)))
        self.assertIsNone(dl.answer(SEARCH % (15, "0000")))            # (all zeros: no digits left)


from test_v0974_dgloc_hook import DglocHookCase, URL  # noqa: E402
import match_albums as ma  # noqa: E402


class DglocWorkerNoteTest(DglocHookCase):
    """L2: Discogs is searched on _DiscogsAhead's thread (CONCURRENT_SOURCES); the local answers
    given there are the album's too."""

    def album_from_worker(self, refuse, too_old):
        from unittest import mock
        import sqlite3
        clone = self.http(refuse=refuse)
        clone.db = sqlite3.connect(":memory:", check_same_thread=False)      # (its own, as thread_clone's)
        clone.db.execute("CREATE TABLE http_cache (url TEXT PRIMARY KEY, body TEXT, ts REAL)")
        if too_old:
            clone.max_age = self.dump_age() - 3600

        def search(http_, album, cfg, dm):
            return http_.get_json(URL, "discogs")

        def fake_process(row, http_, *a, **k):
            ahead = ma._DiscogsAhead(clone, {}, {}, None)
            try:
                self.assertEqual(ahead.result()["id"], 101)
            finally:
                ahead.close()
            return {"reading_notes": []}
        with mock.patch.object(ma, "discogs_search", search), \
                mock.patch.object(ma, "_process", fake_process), \
                mock.patch.object(ma, "_process_other_reading", lambda out, *a, **k: out):
            return ma.process({"FullPath": "/x", "AlbumFolder": "x"}, self.http(), {}, None, None)

    def test_dgloc_worker_fallback_note_on_the_album(self):
        out = self.album_from_worker("outage", too_old=True)
        self.assertEqual(out["reading_notes"], ["Discogs answered locally (dump 2026-12-01): Discogs did not "
                                                "answer and the dump is older than the refresh window"])

    def test_dgloc_worker_answer_note_on_the_album(self):
        out = self.album_from_worker(None, too_old=False)
        self.assertEqual(out["reading_notes"], ["Discogs answered locally (dump 2026-12-01)"])


class DglocUriLiveOnlyTest(DglocHookCase):
    """L4: a release's page address is Discogs' own (its slug of the names at the time): a local
    answer has none, and what reads it falls back to https://www.discogs.com/release/<id>."""

    def test_dgloc_local_release_has_no_uri(self):
        self.assertIn("uri", dl.LIVE_ONLY)
        got = json.loads(dl.answer(API + "releases/101"))
        self.assertNotIn("uri", got)
        self.assertFalse(set(dl.LIVE_ONLY) & set(got))
        # (a search result's own relative address stays: Discogs' search lists it so)
        self.assertEqual(json.loads(dl.answer(API + "database/search?type=release&per_page=5&barcode=012345678905"))
                         ["results"][0]["uri"], "/release/101-Ann-Bo-Ce-Songs-One")

    def test_dgloc_local_release_url_falls_back_to_the_id(self):
        sys.path.insert(0, str(HERE.parent / "plugins_builtin" / "discogs"))
        import discogs_mapping as dm
        det = json.loads(dl.answer(API + "releases/101"))
        self.assertEqual(ma.discogs_candidate(det, dm)["url"], "https://www.discogs.com/release/101")
        self.assertNotIn("discogs_uri", dm.extract_remaining_release_fields(det))
        self.assertIn("discogs_uri", dm.extract_remaining_release_fields(dict(det, uri="https://x.invalid/r")))


import test_v0975_dgloc_install as inst  # noqa: E402
from test_engine import Base, FakeHttp, executor, tagio  # noqa: E402


class DglocLiveOnlyNoWriteTest(Base):
    """L3: tagged from a local answer, then planned from a live one (the cover fetch cached it):
    the fields only a live answer carries are no reason to write an album whose files already
    carry that Discogs release; with another change they ride along."""

    def setUp(self):
        super().setUp()
        os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"     # (no copy evidence in these files)
        self.picard_ini(merge_mode="override", marketplace=True)

    def tearDown(self):
        os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        super().tearDown()

    def plan(self, d, release):
        p = self.engine(FakeHttp(dg=[release])).plan(d)
        self.assertEqual(p["albums"][0]["identification"]["tier"], "exact")
        return p

    def changes(self, p):
        return {k for f in p["albums"][0]["files"] for k in f["changes"]}

    def tagged_locally(self):
        d = self.album("Band E", "Album E")
        p = self.plan(d, inst.local_release(950, "Band E", "Album E"))
        self.assertEqual(executor.Executor(p).run()["counts"], {"done": 1})
        return d

    def test_dgloc_live_only_fields_alone_no_write(self):
        d = self.tagged_locally()
        p = self.plan(d, inst.live_release(950, "Band E", "Album E"))
        self.assertEqual(self.changes(p), set())
        self.assertEqual(p["albums"][0]["status"], "unchanged")
        self.assertFalse([r for f in p["albums"][0]["files"] for r in f["diff"]
                          if r.get("field") in inst.LIVE_TAGS])
        self.assertFalse(inst.LIVE_TAGS & set(tagio.read(d / "01.flac")))

    def test_dgloc_live_only_fields_ride_along_with_a_real_change(self):
        d = self.tagged_locally()
        live = inst.live_release(950, "Band E", "Album E")
        live["styles"] = ["Dark Ambient"]                          # (edited on Discogs since)
        p = self.plan(d, live)
        ch = self.changes(p)
        self.assertLess(inst.LIVE_TAGS, ch)
        self.assertEqual(executor.Executor(p).run()["counts"], {"done": 1})
        self.assertLessEqual(inst.LIVE_TAGS, set(tagio.read(d / "01.flac")))

    def test_dgloc_live_only_fields_of_a_release_the_files_do_not_carry_are_written(self):
        # (first tagged: no Discogs release in the files - everything is new, the live fields too)
        d = self.album("Band E", "Album E")
        p = self.plan(d, inst.live_release(950, "Band E", "Album E"))
        self.assertLessEqual(inst.LIVE_TAGS | {"discogs_release_id"}, self.changes(p))

    def test_dgloc_live_only_tags_list_matches_live_only(self):
        self.assertEqual(set(dl.LIVE_ONLY_TAGS), inst.LIVE_TAGS)


FUZZY_XML = """<releases>
<release id="1" status="Accepted"><title>A</title><identifiers><identifier type="Barcode" value="888072088214"/><identifier type="Matrix / Runout" value="FAN00406 888072081277 3327658 01"/></identifiers><tracklist/></release>
<release id="2" status="Accepted"><title>A</title><identifiers><identifier type="Barcode" value="0888072081277"/></identifiers><tracklist/></release>
<release id="3" status="Accepted"><title>C</title><identifiers><identifier type="Other" value="UPC 088807208127"/><identifier type="Matrix / Runout" value="12345678901 x 12345678901234"/><identifier type="Label Code" value="LC 888072081277"/></identifiers><tracklist/></release>
</releases>
"""


class DglocFuzzyBarcodeTest(_Data):
    """L6: Discogs' barcode search also finds the digits in a release's matrix or "Other"
    identifiers: a run of 12 or 13 digits there is indexed (kind K_FUZZY), so the local answer is
    a superset (each result is fetched and compared on its own Barcode identifiers)."""
    XML = FUZZY_XML

    def test_dgloc_barcode_search_finds_a_matrix_run(self):
        for q in ("888072081277", "0888072081277"):
            with self.subTest(q=q):
                self.assertEqual(self.ids(SEARCH % (15, q)), [1, 2])
        self.assertEqual(self.ids(SEARCH % (15, "88807208127")), [3])     # (an "Other" run, zeros aside)

    def test_dgloc_fuzzy_runs_only_12_or_13_digits_of_matrix_or_other(self):
        import sqlite3
        conn = sqlite3.connect(self.data)
        got = sorted(conn.execute("SELECT key, release FROM code WHERE kind=?", (dl.K_FUZZY,)))
        conn.close()
        self.assertEqual(got, [("088807208127", 3), ("888072081277", 1)])
        self.assertIsNone(dl.answer(SEARCH % (15, "12345678901")))
        self.assertIsNone(dl.answer(SEARCH % (15, "12345678901234")))


GOOD = ('<release id="%d" status="Accepted"><title>T%d</title><identifiers><identifier type="Barcode" '
        'value="5000000000%03d"/></identifiers><tracklist><track><position>1</position><title>x</title>'
        '</track></tracklist></release>\n')


class DglocBuildRobustTest(unittest.TestCase):
    """L5: a control character XML 1.0 forbids (the dump has some) is dropped, never the release;
    a release still unreadable stops the build naming it; the file is complete or absent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dgloc-build-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def dump(self, bad):
        body = "<releases>\n" + "".join(GOOD % (i, i, i) for i in range(1, 60)) + bad + \
            "".join(GOOD % (i, i, i) for i in range(61, 120)) + "</releases>\n"
        return write_dump(self.tmp / "dump", body)

    def test_dgloc_build_control_character_dropped_release_kept(self):
        dump = self.dump('<release id="60" status="Accepted"><title>Bad \x01 \x1f char\x0b</title>'
                         '<notes>tab\tand\nline</notes><tracklist/></release>\n')
        for workers, size in ((1, 1 << 20), (2, 512)):
            with self.subTest(workers=workers, size=size):
                out = self.tmp / f"out{workers}.sqlite"
                got = dl.build(dump, out, progress=_quiet, workers=workers, chunk_size=size)
                self.assertEqual(got["releases"], 119)
                conn = dl.open_data(out)
                rec = dl._record(conn, 60)
                self.assertEqual((rec["title"], rec["notes"]), ("Bad   char", "tab\tand\nline"))
                self.assertEqual(conn.execute("SELECT count(*) FROM release").fetchone()[0], 119)
                conn.close()

    def test_dgloc_build_unreadable_release_stops_naming_it(self):
        dump = self.dump('<release id="60" status="Accepted"><title>Broken</titel><tracklist/></release>\n')
        out = self.tmp / "out.sqlite"
        for workers, size in ((1, 1 << 20), (2, 512)):
            with self.subTest(workers=workers, size=size):
                with self.assertRaises(ValueError) as cm:
                    dl.build(dump, out, progress=_quiet, workers=workers, chunk_size=size)
                self.assertIn("release 60", str(cm.exception))
                self.assertFalse(out.exists())
                self.assertEqual([p.name for p in self.tmp.iterdir() if p.name.startswith("out")], [])

    def test_dgloc_data_without_its_complete_mark_is_not_read(self):
        out = self.tmp / "out.sqlite"
        dl.build(self.dump(GOOD % (60, 60, 60)), out, progress=_quiet, workers=1)
        import sqlite3
        conn = sqlite3.connect(out)
        self.assertEqual(dict(conn.execute("SELECT key, value FROM meta"))["complete"], "1")
        conn.execute("DELETE FROM meta WHERE key='complete'")
        conn.commit()
        conn.close()
        self.assertIsNone(dl.open_data(out))

    def test_dgloc_build_tool_rebuilds_an_older_layout_of_the_same_dump(self):
        import contextlib
        import io
        import sqlite3
        sys.path.insert(0, str(HERE.parent / "tools"))
        import build_discogs_data as tool
        dump = self.dump(GOOD % (60, 60, 60))
        out = self.tmp / "tool.sqlite"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.main(["--dump", str(dump), "--out", str(out), "--workers", "1"]), 0)
        conn = sqlite3.connect(out)
        conn.execute("UPDATE meta SET value='1' WHERE key='data_schema_version'")
        conn.execute("DELETE FROM meta WHERE key='complete'")
        conn.commit()
        conn.close()
        self.assertIsNotNone(dl.open_data(out))                       # (layout 1: still read)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.main(["--dump", str(dump), "--out", str(out), "--workers", "1"]), 0)
        conn = sqlite3.connect(out)
        self.assertEqual(dict(conn.execute("SELECT key, value FROM meta"))["data_schema_version"],
                         str(dl.DATA_SCHEMA_VERSION))
        conn.close()


if __name__ == "__main__":
    unittest.main()
