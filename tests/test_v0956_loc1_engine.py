"""LOC-1 through the engine: an album whose MusicBrainz release lookups are refused by the network
is identified from the local data (mb_data.sqlite, built from a synthetic dump), and says so.

    ./run_tests.sh tests/test_v0956_loc1_engine.py
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import engine  # noqa: E402
import exclusions as ex  # noqa: E402
import match_albums as ma  # noqa: E402
import mb_local  # noqa: E402
import profiles as pf  # noqa: E402
import release_index as ri  # noqa: E402
from test_release_index import DataDump, _g, _quiet  # noqa: E402

RID, RG = _g("b", 1), _g("d", 2)
LENS = [10000, 20000, 30000]
WS = "https://musicbrainz.org/ws/2/"


def album_dump():
    """One release of three tracks ("Band L" - "Album L"), its group and a label."""
    d = DataDump()
    d.put("area", {0: 10, 1: _g("1", 10), 2: "Freedonia", 3: 1, 12: "f", 13: ""})
    d.put("iso_3166_1", {0: 10, 1: "FD"})
    d.put("artist", {0: 100, 1: _g("3", 100), 2: "Band L", 3: "Band L", 13: "", 16: "f"})
    d.put("artist_credit", {0: 50, 1: "Band L"})
    d.put("artist_credit_name", {0: 50, 1: 0, 2: 100, 3: "Band L", 4: ""})
    d.put("release_status", {0: 1, 1: "Official", 5: _g("4", 1)})
    d.put("medium_format", {0: 1, 1: "CD", 7: _g("5", 1)})
    d.put("release_group_primary_type", {0: 1, 1: "Album", 5: _g("7", 1)})
    d.put("label", {0: 300, 1: _g("8", 300), 2: "Label L", 12: "", 15: "f"})
    d.put("release_group", {0: 200, 1: RG, 2: "Album L", 3: 50, 4: 1, 5: ""})
    d.put("release", {0: 1000, 1: RID, 2: "Album L", 3: 50, 4: 200, 5: 1, 9: "0123456789012", 10: "", 12: -1})
    d.put("release_country", {0: 1000, 1: 10, 2: 2005, 3: 3, 4: 1})
    d.put("release_label", {0: 1, 1: 1000, 2: 300, 3: "CAT-L"})
    d.put("medium", {0: 2000, 1: 1000, 2: 1, 3: 1, 4: "", 7: 3, 8: _g("9", 2000)})
    for i, ln in enumerate(LENS):
        d.put("track", {0: 3000 + i, 1: _g("f", 3000 + i), 2: 5000 + i, 3: 2000, 4: i + 1, 5: str(i + 1),
                        6: f"T{i}", 7: 50, 8: ln, 9: 0, 11: "f"})
        d.put("recording", {0: 5000 + i, 1: _g("6", 5000 + i), 2: f"T{i}", 3: 50, 4: ln, 5: "", 8: "f"})
    return d


SEARCH = {"releases": [{"id": RID, "score": 100, "title": "Album L", "track-count": 3, "country": "FD",
                        "date": "2005-03-01", "media": [{"format": "CD", "track-count": 3}],
                        "artist-credit": [{"name": "Band L", "joinphrase": "",
                                           "artist": {"id": _g("3", 100), "name": "Band L"}}],
                        "release-group": {"id": RG, "primary-type": "Album"}}]}


class Loc1EngineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="loc1-engine-"))
        cls.env = {k: os.environ.get(k) for k in ("XDG_DATA_HOME", "TAGMENDER_NO_MB_LOCAL", "DISCOGS_TOKEN",
                                                  "TAGMENDER_PROFILE")}
        os.environ["XDG_DATA_HOME"] = str(cls.tmp / "data")
        for k in ("TAGMENDER_NO_MB_LOCAL", "DISCOGS_TOKEN", "TAGMENDER_PROFILE"):
            os.environ.pop(k, None)
        dump = cls.tmp / "mbdump.tar.bz2"
        album_dump().write(dump)
        # (the data only: the release index itself stays out of this album's way)
        ri.build_index(dump, cls.tmp / "idx" / "release_index.sqlite", progress=_quiet, decompressor="python",
                       with_data=True, data_out=mb_local.default_data_path())

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.saved = (ex.CONFIG_DIR, ex.STATE_DIR)
        self.work = Path(tempfile.mkdtemp(prefix="loc1-album-", dir=self.tmp))
        ex.CONFIG_DIR, ex.STATE_DIR = self.work / "config", self.work / "state"
        ex._write(ex.rules_file(), {"rules": []})

    def tearDown(self):
        ex.CONFIG_DIR, ex.STATE_DIR = self.saved

    def album(self):
        d = self.work / "lib" / "Band L" / "2005 - Album L"
        d.mkdir(parents=True)
        for i in range(3):
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={300 + 50 * i}:duration={10 * (i + 1)}", "-ar", "8000", "-ac", "1",
                            "-metadata", f"title=T{i}", "-metadata", "album=Album L", "-metadata",
                            "albumartist=Band L", "-metadata", f"track={i + 1}", str(d / f"{i + 1:02d}.flac"), "-y"],
                           check=True)
        return d

    def http(self):
        """TagMender's own Http (its cache in memory) whose network answers only what slice 1
        does not answer locally - MusicBrainz's search, and mb_tags' lookup with every inc (slice
        2; answered here with the release as its plain lookup has it) - and refuses the rest."""
        http = ma.Http(sqlite3.connect(":memory:"), {"mb_delay": 0.0}, "")
        http.asked = []

        def fetch(url, host, key, extra, at_most, trial):
            http.asked.append(url)
            if host == "mb" and "/ws/2/release/?query=" in url:
                return json.dumps(SEARCH)
            if host == "mb" and f"/release/{RID}?inc=aliases+" in url:
                saved = mb_local.thread_answers()
                body = mb_local.answer(WS + f"release/{RID}?inc=recordings+artist-credits+labels+url-rels+"
                                       "release-groups&fmt=json")
                mb_local._TL.answers = saved                    # (not one of the engine's own)
                return body
            raise ma.ProviderUnavailable(host, "outage", "refused: the network is off in this test")
        http._fetch = fetch
        return http

    def identify(self, http):
        d = self.album()
        prof = pf.from_dict({"name": "default", "providers": {"web": {"enabled": False},
                                                               "discogs": {"enabled": False}},
                             "artwork": {"enabled": False}})
        eng = engine.Engine(prof, http=http)
        return eng, eng.identify(eng.albums_in(d)[0])

    def test_loc1_release_answered_locally_through_the_engine(self):
        http = self.http()
        eng, p = self.identify(http)
        # (nothing of the files proves a pressing: the album's original release, ORG-1, PRF-1)
        self.assertEqual(p.status, "identified", (p.why, http.asked))
        self.assertIn(f"tagged from the album's original release in what your copy was made from, {RID} (ORG-1)",
                      " ".join(p.why))
        # (the release itself never asked of the network; nothing of it kept in the cache)
        self.assertFalse([u for u in http.asked if f"/release/{RID}?inc=recordings" in u or "release-group=" in u],
                         http.asked)
        self.assertEqual(http.db.execute("SELECT count(*) FROM http_cache").fetchone()[0], 0)
        self.assertIn("MusicBrainz answered locally (dump 2026-12-05)", p.evidence)
        self.assertEqual(p.evidence.count("MusicBrainz answered locally (dump 2026-12-05)"), 1)
        self.assertNotIn("MusicBrainz answered locally (dump 2026-12-05)", p.why)
        notes = ma.outage_notes(http)
        self.assertRegex(notes["musicbrainz (local)"],
                         r"^\d+ answers from the local MusicBrainz data \(dump 2026-12-05\)$")
        self.assertGreaterEqual(http.mb_local_stats["answers"], 1)
        # (no provider failure recorded for MusicBrainz's local answers)
        self.assertNotIn("mb", http.run_ok)

    def test_loc1_switched_off_asks_the_network(self):
        os.environ["TAGMENDER_NO_MB_LOCAL"] = "1"
        try:
            http = self.http()
            _eng, p = self.identify(http)
        finally:
            os.environ.pop("TAGMENDER_NO_MB_LOCAL", None)
        self.assertNotEqual(p.release_id, RID)
        self.assertTrue([u for u in http.asked if f"/release/{RID}" in u], http.asked)
        self.assertNotIn("musicbrainz (local)", ma.outage_notes(http))


class Loc1HttpTest(unittest.TestCase):
    """The hook in Http.get_text: a saved answer newer than the dump wins, an older one gives way,
    one older than --recheck-days is asked live; nothing local is kept."""

    @classmethod
    def setUpClass(cls):
        Loc1EngineTest.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        Loc1EngineTest.tearDownClass.__func__(cls)

    def http(self):
        http = ma.Http(sqlite3.connect(":memory:"), {"mb_delay": 0.0}, "")
        http.asked = []

        def fetch(url, host, key, extra, at_most, trial):
            http.asked.append(url)
            return json.dumps({"live": True})
        http._fetch = fetch
        return http

    URL = WS + f"release/{RID}?inc=recordings+artist-credits+labels+url-rels&fmt=json"

    def test_loc1_no_saved_answer_local(self):
        http = self.http()
        got = json.loads(http.get_text(self.URL, "mb"))
        self.assertEqual((got["id"], [t["title"] for t in got["media"][0]["tracks"]]), (RID, ["T0", "T1", "T2"]))
        self.assertEqual(http.asked, [])
        self.assertEqual(http.db.execute("SELECT count(*) FROM http_cache").fetchone()[0], 0)
        self.assertTrue(ma._fresh_in_cache(http, self.URL))
        self.assertFalse(ma._fresh_in_cache(http, WS + f"release/{_g('0', 9)}?inc=recordings&fmt=json"))

    def test_loc1_saved_answers_by_age(self):
        dump_ts = mb_local.dump_info()[0]
        for ts, max_age, want_local in ((dump_ts + 60, None, False),          # (newer than the dump)
                                        (dump_ts - 60, None, True),           # (older: the dump's)
                                        (dump_ts - 60, 30, None)):            # (a live refresh)
            with self.subTest(ts=ts, max_age=max_age):
                http = self.http()
                http.max_age = max_age
                http.db.execute("INSERT INTO http_cache (url, body, ts) VALUES (?,?,?)",
                                (self.URL, json.dumps({"saved": True}), ts))
                got = json.loads(http.get_text(self.URL, "mb"))
                if want_local is None:
                    self.assertEqual((got, len(http.asked)), ({"live": True}, 1))
                elif want_local:
                    self.assertEqual(got["id"], RID)
                else:
                    self.assertEqual(got, {"saved": True})

    def test_loc1_not_answered_locally_goes_to_the_network(self):
        http = self.http()
        url = WS + f"release/{RID}?inc=aliases&fmt=json"
        self.assertEqual(json.loads(http.get_text(url, "mb")), {"live": True})
        self.assertEqual(http.asked, [url])


if __name__ == "__main__":
    unittest.main()
