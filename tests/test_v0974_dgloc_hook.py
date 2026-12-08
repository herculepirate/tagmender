"""DGL-LOC through TagMender's Http (match_albums.Http.get_text, host "discogs"), as LOC-1's: the
local Discogs data answers before the network, is never cached as a live answer, a saved answer
newer than the dump wins, a dump older than the refresh window is asked of the network first and
used only when Discogs is busy or down, and a replay capture records Discogs' own answers.

    ./run_tests.sh tests/test_v0974_dgloc_hook.py
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import discogs_local as dl  # noqa: E402
import match_albums as ma  # noqa: E402
from test_v0974_dgloc_data import API, SEARCH, write_dump, _quiet  # noqa: E402

URL = API + "releases/101"
LIVE = {"id": 101, "mark": "live answer"}


class DglocHookCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="dgloc-hook-"))
        cls.env = {k: os.environ.get(k) for k in ("XDG_DATA_HOME", "TAGMENDER_NO_DISCOGS_LOCAL")}
        os.environ["XDG_DATA_HOME"] = str(cls.tmp / "data")
        os.environ.pop("TAGMENDER_NO_DISCOGS_LOCAL", None)
        dl.build(write_dump(cls.tmp / "dump"), dl.default_data_path(), progress=_quiet, workers=1)
        dl.DATA_PATH = None
        dl._TL.__dict__.pop("state", None)
        dl._SETTING.update(at=float("inf"), on=True)
        cls.dump_ts = dl.dump_info()[0]

    @classmethod
    def tearDownClass(cls):
        dl._TL.__dict__.pop("state", None)
        dl._SETTING.update(at=0.0, on=True)
        for k, v in cls.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def http(self, refuse=None):
        """TagMender's Http (its cache in memory); its network answers every request with a live
        mark (REFUSE: fails each with that ProviderUnavailable kind, or raises that exception)."""
        http = ma.Http(sqlite3.connect(":memory:"), {"mb_delay": 0.0}, "")
        http.asked = []

        def fetch(url, host, key, extra, at_most, trial):
            http.asked.append(url)
            if isinstance(refuse, Exception):
                raise refuse
            if refuse:
                raise ma.ProviderUnavailable(host, refuse, "refused: the network is off in this test")
            text = json.dumps(LIVE)
            http.db.execute("INSERT OR REPLACE INTO http_cache (url, body, ts) VALUES (?,?,?)", (key, text, time.time()))
            return text
        http._fetch = fetch
        return http

    def rows(self, http):
        return http.db.execute("SELECT count(*) FROM http_cache").fetchone()[0]

    def dump_age(self):
        return time.time() - self.dump_ts


class DglocHookTest(DglocHookCase):
    def test_dgloc_local_first_never_cached(self):
        http = self.http(refuse="outage")
        before = dl.thread_answers()
        for url, want in ((URL, 101), (SEARCH + "barcode=012345678905", [101]),
                          (API + "masters/500/versions?per_page=100", [102, 101, 103])):
            with self.subTest(url=url):
                got = http.get_json(url, "discogs")
                ids = got.get("id") or [r["id"] for r in got.get("results") or got.get("versions")]
                self.assertEqual(ids, want)
        # (a master's versions: Discogs asked first, local only because it is busy - decision 33)
        self.assertEqual(http.asked, [API + "masters/500/versions?per_page=100"])
        self.assertEqual(self.rows(http), 0)
        self.assertEqual(dl.thread_answers() - before, 3)
        self.assertEqual((http.discogs_local_stats["answers"], http.discogs_local_stats["dump"]), (3, "2026-12-01"))
        # (never the host's health or busy state)
        self.assertEqual(http.db.execute("SELECT count(*) FROM provider_health").fetchone()[0], 0)
        self.assertIn("discogs (local)", ma.outage_notes(http))
        self.assertEqual(ma.outage_notes(http)["discogs (local)"],
                         "3 answers from the local Discogs data (dump 2026-12-01)")

    def test_dgloc_miss_or_unsupported_asks_the_network(self):
        for url in (API + "releases/999", API + "masters/500", SEARCH + "artist=Ann&release_title=Songs",
                    SEARCH + "catno=NOPE"):
            with self.subTest(url=url):
                http = self.http()
                self.assertEqual(http.get_json(url, "discogs"), LIVE)
                self.assertEqual(http.asked, [url])

    def test_dgloc_saved_answer_newer_than_the_dump_wins(self):
        for ts, want in ((self.dump_ts + 60, LIVE), (self.dump_ts - 60, 101)):
            with self.subTest(ts=ts):
                http = self.http(refuse="outage")
                http.db.execute("INSERT INTO http_cache (url, body, ts) VALUES (?,?,?)", (URL, json.dumps(LIVE), ts))
                got = http.get_json(URL, "discogs")
                self.assertEqual(got if want is LIVE else got["id"], want)
                self.assertEqual(http.asked, [])

    def test_dgloc_dump_older_than_the_window_network_first(self):
        http = self.http()
        http.max_age = self.dump_age() - 3600
        self.assertEqual(http.get_json(URL, "discogs"), LIVE)
        self.assertEqual(http.asked, [URL])

    def test_dgloc_dump_older_than_the_window_discogs_busy_uses_local(self):
        for kind in ("outage", "rate_limited", "invalid_response"):
            with self.subTest(kind=kind):
                http = self.http(refuse=kind)
                http.max_age = self.dump_age() - 3600
                before, fell = dl.thread_answers(), dl.thread_fallbacks()
                self.assertEqual(http.get_json(URL, "discogs")["id"], 101)
                self.assertEqual(http.asked, [URL])
                self.assertEqual(self.rows(http), 0)
                self.assertEqual((dl.thread_answers() - before, dl.thread_fallbacks() - fell), (1, 1))
                self.assertEqual(http.discogs_local_stats["fallbacks"], 1)
        self.assertEqual(dl.note(fallback=True), "Discogs answered locally (dump 2026-12-01): Discogs did not "
                                                 "answer and the dump is older than the refresh window")

    def test_dgloc_dump_too_old_other_failure_raised(self):
        http = self.http(refuse=ValueError("a bug"))
        http.max_age = self.dump_age() - 3600
        with self.assertRaises(ValueError):
            http.get_text(URL, "discogs")
        # (a busy Discogs and nothing local: still Discogs' outage, never "none")
        http = self.http(refuse="outage")
        with self.assertRaises(ma.ProviderUnavailable):
            http.get_text(API + "releases/999", "discogs")

    def test_dgloc_switched_off_or_stand_in_http_asks_the_network(self):
        os.environ["TAGMENDER_NO_DISCOGS_LOCAL"] = "1"
        try:
            http = self.http()
            self.assertEqual(http.get_json(URL, "discogs"), LIVE)
            self.assertEqual(http.asked, [URL])
        finally:
            os.environ.pop("TAGMENDER_NO_DISCOGS_LOCAL")

        class StandIn(ma.Http):                         # (a replay answers by itself)
            def get_text(self, url, host, key=None, headers=None, attempts=None):
                return super().get_text(url, host, key, headers, attempts)
        http = StandIn(sqlite3.connect(":memory:"), {"mb_delay": 0.0}, "")
        http._fetch = lambda url, host, key, *a: json.dumps(LIVE)
        self.assertEqual(http.get_json(URL, "discogs"), LIVE)

    def test_dgloc_other_hosts_untouched(self):
        # (MusicBrainz's own local data is LOC-1's; a Discogs-shaped URL under another host is not ours)
        http = self.http()
        self.assertEqual(http.get_json(URL, "coverup"), LIVE)
        self.assertEqual(http.asked, [URL])


class DglocAlbumNoteTest(DglocHookCase):
    def test_dgloc_album_note_once(self):
        from unittest import mock
        http = self.http(refuse="outage")

        def fake_process(row, http_, *a, **k):
            http_.get_json(URL, "discogs")
            http_.get_json(URL, "discogs")
            return {"reading_notes": []}
        with mock.patch.object(ma, "_process", fake_process), \
                mock.patch.object(ma, "_process_other_reading", lambda out, *a, **k: out):
            out = ma.process({"FullPath": "/x", "AlbumFolder": "x"}, http, {}, None, None)
        self.assertEqual(out["reading_notes"], ["Discogs answered locally (dump 2026-12-01)"])


class DglocReplayCaptureTest(unittest.TestCase):
    def test_dgloc_capture_never_records_local_discogs_answers(self):
        env = {k: v for k, v in os.environ.items() if k != "TAGMENDER_NO_DISCOGS_LOCAL"}
        tmp = Path(tempfile.mkdtemp(prefix="dgloc-cap-"))
        try:
            env["TAGMENDER_REPLAY_HOME"] = str(tmp / "home")
            code = ("import sys; sys.path[:0] = [{r!r}, {t!r}]; import replay_capture, os; "
                    "print(os.environ.get('TAGMENDER_NO_DISCOGS_LOCAL'))").format(r=str(ROOT), t=str(ROOT / "tools"))
            out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(out.stdout.strip(), "1", out.stderr[-2000:])
        src = (ROOT / "tools" / "replay_capture.py").read_text(encoding="utf-8")
        self.assertLess(src.index('os.environ["TAGMENDER_NO_DISCOGS_LOCAL"] = "1"'), src.index("import replay_lib"))


if __name__ == "__main__":
    unittest.main()
