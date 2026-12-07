"""LOC-1, after its review (2026-12-07): local answers are never written to the cache as live ones
(SPD-14's browse), a dump older than the refresh window is asked of the network first and used
only when MusicBrainz does not answer, a release group's links answered locally reach the albums
that only read what costs no request, and a broken data file only means the network.

    ./run_tests.sh tests/test_v0958_loc1_review.py
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import match_albums as ma  # noqa: E402
import mb_local  # noqa: E402
import release_index as ri  # noqa: E402
import test_v0956_loc1_engine as t56  # noqa: E402
from test_release_index import _g, _quiet  # noqa: E402

RID, RG = t56.RID, t56.RG
RID2 = _g("c", 2)                                         # (a second pressing of the group)
MASTER = "https://www.discogs.com/master/4242"
WS = "https://musicbrainz.org/ws/2/"
LIVE_MARK = "live answer"


def group_dump():
    """t56's album, a second pressing of its group (three tracks) and the group's Discogs master link."""
    d = t56.album_dump()
    d.put("release", {0: 1001, 1: RID2, 2: "Album L", 3: 50, 4: 200, 5: 1, 9: "", 10: "", 12: -1})
    d.put("medium", {0: 2001, 1: 1001, 2: 1, 3: 1, 4: "", 7: 3, 8: _g("9", 2001)})
    for i, ln in enumerate(t56.LENS):
        d.put("track", {0: 3100 + i, 1: _g("f", 3100 + i), 2: 5000 + i, 3: 2001, 4: i + 1, 5: str(i + 1),
                        6: f"T{i}", 7: 50, 8: ln, 9: 0, 11: "f"})
    d.put("link_type", {0: 1, 3: _g("2", 901), 6: "discogs"})
    d.put("link", {0: 10, 1: 1, 10: "f"})
    d.put("url", {0: 800, 1: _g("7", 800), 2: MASTER})
    d.put("l_release_group_url", {0: 1, 1: 10, 2: 200, 3: 800, 6: 0, 7: "", 8: ""})
    return d


class Loc1ReviewCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="loc1-review-"))
        cls.env = {k: os.environ.get(k) for k in ("XDG_DATA_HOME", "TAGMENDER_NO_MB_LOCAL")}
        os.environ["XDG_DATA_HOME"] = str(cls.tmp / "data")
        os.environ.pop("TAGMENDER_NO_MB_LOCAL", None)
        dump = cls.tmp / "mbdump.tar.bz2"
        group_dump().write(dump)
        ri.build_index(dump, cls.tmp / "idx" / "release_index.sqlite", progress=_quiet, decompressor="python",
                       with_data=True, data_out=mb_local.default_data_path())
        cls.dump_ts = mb_local.dump_info()[0]

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def http(self, refuse=False):
        """TagMender's Http (its cache in memory); its network answers every request with a live
        mark (REFUSE: fails each as an outage)."""
        http = ma.Http(sqlite3.connect(":memory:"), {"mb_delay": 0.0}, "")
        http.asked = []

        def fetch(url, host, key, extra, at_most, trial):
            http.asked.append(url)
            if refuse:
                raise ma.ProviderUnavailable(host, "outage", "refused: the network is off in this test")
            if "release?release-group=" in url:
                page = {"release-count": 2, "release-offset": 0, "releases": [
                    {"id": r, "mark": LIVE_MARK, "media": [{"track-count": 3, "tracks": []}]} for r in (RID2, RID)]}
                text = json.dumps(page)
            else:
                text = json.dumps({"mark": LIVE_MARK})
            http.db.execute("INSERT OR REPLACE INTO http_cache (url, body, ts) VALUES (?,?,?)", (key, text, time.time()))
            return text
        http._fetch = fetch
        return http

    def dump_age(self):
        return time.time() - self.dump_ts


LISTING = {"release-count": 2, "releases": [{"id": RID2, "media": [{"track-count": 3}]},
                                            {"id": RID, "media": [{"track-count": 3}]}]}
DETAIL_URL = ma.mb_detail_url(RID)


class Loc1BrowseTest(Loc1ReviewCase):
    """Finding 1: SPD-14's browse never saves a local page's releases as live answers."""

    def stale_rows(self, http, ts):
        for r in (RID, RID2):
            http.db.execute("INSERT INTO http_cache (url, body, ts) VALUES (?,?,?)",
                            (ma.mb_detail_url(r), json.dumps({"stale": r}), ts))

    def rows(self, http):
        return {u: (json.loads(b), ts) for u, b, ts in http.db.execute("SELECT url, body, ts FROM http_cache")}

    def test_loc1_browse_stale_rows_dump_fresh_asks_the_network(self):
        http = self.http()
        http.max_age = self.dump_age() + 86400                        # (the dump within the window)
        old = self.dump_ts - 2 * 86400                                # (the saved lookups not)
        self.stale_rows(http, old)
        before = mb_local.thread_answers()
        self.assertEqual(ma.browse_group_details(http, RG, LISTING, [RID, RID2]), 0)
        self.assertEqual(self.rows(http), {ma.mb_detail_url(r): ({"stale": r}, old) for r in (RID, RID2)})
        self.assertEqual(mb_local.thread_answers(), before)            # (the local page not even built)
        # each stale lookup is then asked of the network, and the live answer kept
        for r in (RID, RID2):
            self.assertEqual(http.get_json(ma.mb_detail_url(r), "mb"), {"mark": LIVE_MARK})
        self.assertEqual(http.asked, [ma.mb_detail_url(RID), ma.mb_detail_url(RID2)])

    def test_loc1_browse_local_fallback_page_never_written(self):
        # (the dump older than the window and MusicBrainz down: the page is the dump's - not kept)
        http = self.http(refuse=True)
        http.max_age = self.dump_age() - 3600
        old = self.dump_ts - 2 * 86400
        self.stale_rows(http, old)
        self.assertEqual(ma.browse_group_details(http, RG, LISTING, [RID, RID2]), 0)
        self.assertEqual(self.rows(http), {ma.mb_detail_url(r): ({"stale": r}, old) for r in (RID, RID2)})

    def test_loc1_browse_page_boundary_at_500_tracks(self):
        # (MusicBrainz's page holds the release that reaches 500 tracks, not the one that passes it)
        group, ids = _g("0", 77), [_g("0", 78), _g("0", 79)]          # (not in the data: the network)
        for counts, pages_asked in (((250, 250), 1), ((250, 251), 0)):
            with self.subTest(counts=counts):
                http = self.http()
                listing = {"release-count": 2, "releases": [{"id": r, "media": [{"track-count": n}]}
                                                            for r, n in zip(ids, counts)]}
                ma.browse_group_details(http, group, listing, ids)
                self.assertEqual(len([u for u in http.asked if "release?release-group=" in u]), pages_asked)
        self.assertEqual(ma.MB_BROWSE_TRACKS, mb_local.BROWSE_TRACKS)


class Loc1DumpAgeTest(Loc1ReviewCase):
    """Finding 2: a dump older than the refresh window is a stale answer: the network first."""

    def test_loc1_dump_too_old_no_row_asks_the_network(self):
        http = self.http()
        http.max_age = self.dump_age() - 3600
        self.assertEqual(json.loads(http.get_text(DETAIL_URL, "mb")), {"mark": LIVE_MARK})
        self.assertEqual(http.asked, [DETAIL_URL])
        self.assertFalse(http.mb_local_has(DETAIL_URL))
        fresh = self.http()
        fresh.max_age = self.dump_age() - 3600
        self.assertFalse(ma._fresh_in_cache(fresh, DETAIL_URL))

    def test_loc1_dump_too_old_network_down_uses_local_and_says_so(self):
        http = self.http(refuse=True)
        http.max_age = self.dump_age() - 3600
        before, fell = mb_local.thread_answers(), mb_local.thread_fallbacks()
        got = json.loads(http.get_text(DETAIL_URL, "mb"))
        self.assertEqual((got["id"], [t["title"] for t in got["media"][0]["tracks"]]), (RID, ["T0", "T1", "T2"]))
        self.assertEqual(http.asked, [DETAIL_URL])
        self.assertEqual(http.db.execute("SELECT count(*) FROM http_cache").fetchone()[0], 0)
        self.assertEqual((mb_local.thread_answers() - before, mb_local.thread_fallbacks() - fell), (1, 1))
        self.assertEqual(http.mb_local_stats["fallbacks"], 1)
        self.assertEqual(mb_local.note(fallback=True),
                         "MusicBrainz answered locally (dump 2026-12-05): MusicBrainz did not answer "
                         "and the dump is older than the refresh window")

    def test_loc1_dump_too_old_other_failure_raised(self):
        # (only busy/down is no verdict: another error is not covered by the dump)
        http = self.http()

        def fetch(url, host, key, extra, at_most, trial):
            raise ValueError("a bug")
        http._fetch = fetch
        http.max_age = self.dump_age() - 3600
        with self.assertRaises(ValueError):
            http.get_text(DETAIL_URL, "mb")

    def test_loc1_dump_within_window_no_network(self):
        for max_age in (None, self.dump_age() + 3600):
            with self.subTest(max_age=max_age):
                http = self.http(refuse=True)
                http.max_age = max_age
                self.assertEqual(json.loads(http.get_text(DETAIL_URL, "mb"))["id"], RID)
                self.assertEqual(http.asked, [])
                self.assertTrue(http.mb_local_has(DETAIL_URL))
                self.assertTrue(ma._fresh_in_cache(http, DETAIL_URL))


class Loc1GroupRelationsTest(Loc1ReviewCase):
    """Finding 3: the group's Discogs master link answered locally reaches the cache-only branch."""

    URL = WS + f"release-group/{RG}?inc=url-rels&fmt=json"

    def test_loc1_master_link_on_the_second_album_from_local_data(self):
        http = self.http(refuse=True)
        # the first album (YR-1 wants the group's date): answered locally, nothing cached
        rels, first = ma._group_relations(http, RG, {}, need_date=True)
        self.assertEqual((ma.mb_group_master({"relations": rels}), first), ("4242", "2005-03-01"))
        # the second album of the group asks nothing that costs a request: the link is still there
        rels, first = ma._group_relations(http, RG, {}, need_date=False)
        self.assertEqual((ma.mb_group_master({"relations": rels}), first), ("4242", "2005-03-01"))
        self.assertEqual(http.asked, [])
        self.assertEqual(http.db.execute("SELECT count(*) FROM http_cache").fetchone()[0], 0)

    def test_loc1_group_relations_saved_row_by_age(self):
        saved = json.dumps({"relations": [], "first-release-date": "1990"})
        for ts, max_age, want in ((self.dump_ts + 60, None, ("", "1990")),       # (newer: the row)
                                  (self.dump_ts - 60, None, ("4242", "2005-03-01")),   # (older: the dump)
                                  (self.dump_ts - 60, 1, ("", "1990"))):         # (stale: no request; the row)
            with self.subTest(ts=ts, max_age=max_age):
                http = self.http(refuse=True)
                http.max_age = max_age
                http.db.execute("INSERT INTO http_cache (url, body, ts) VALUES (?,?,?)", (self.URL, saved, ts))
                rels, first = ma._group_relations(http, RG, {}, need_date=False)
                self.assertEqual((ma.mb_group_master({"relations": rels}), first), want)
                self.assertEqual(http.asked, [])


class Loc1BrokenDataTest(Loc1ReviewCase):
    """Finding 4: a corrupt or old-layout data file means the network, never a crash."""

    def tearDown(self):
        mb_local.DATA_PATH = None
        mb_local._TL.__dict__.pop("state", None)

    def test_loc1_corrupt_or_old_schema_data_file_goes_to_the_network(self):
        old = self.tmp / "old.sqlite"
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('data_schema_version', '0'), "
                     "('dump_timestamp', '2026-12-05 00:22:21+00')")
        conn.commit()
        conn.close()
        corrupt = self.tmp / "corrupt.sqlite"
        corrupt.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
        for path in (old, corrupt):
            with self.subTest(path=path.name):
                mb_local.DATA_PATH = path
                mb_local._TL.__dict__.pop("state", None)
                http = self.http()
                self.assertEqual(json.loads(http.get_text(DETAIL_URL, "mb")), {"mark": LIVE_MARK})
                self.assertEqual(http.asked, [DETAIL_URL])
                self.assertFalse(http.mb_local_has(DETAIL_URL))
                self.assertIsNone(mb_local.dump_info())


class Loc1FallbackEngineTest(unittest.TestCase):
    """Finding 2 through the engine: a dump older than the refresh window, MusicBrainz refusing
    the release lookups - the album is identified from the dump, asked of the network first, and
    its evidence says why."""

    setUpClass = classmethod(t56.Loc1EngineTest.setUpClass.__func__)
    tearDownClass = classmethod(t56.Loc1EngineTest.tearDownClass.__func__)
    setUp, tearDown = t56.Loc1EngineTest.setUp, t56.Loc1EngineTest.tearDown
    album, http, identify = t56.Loc1EngineTest.album, t56.Loc1EngineTest.http, t56.Loc1EngineTest.identify

    def test_loc1_too_old_dump_answers_when_musicbrainz_refuses(self):
        http = self.http()
        http.max_age = time.time() - mb_local.dump_info()[0] - 3600
        _eng, p = self.identify(http)
        self.assertEqual(p.status, "identified", (p.why, http.asked))
        self.assertIn(f"tagged from the album's original release in what your copy was made from, {RID} (ORG-1)",
                      " ".join(p.why))
        # (the network asked first for the release, then the dump's answer used)
        self.assertTrue([u for u in http.asked if f"/release/{RID}?inc=recordings" in u], http.asked)
        self.assertEqual(http.db.execute("SELECT count(*) FROM http_cache WHERE body LIKE ?",
                                         (f'%"id": "{RID}"%',)).fetchone()[0], 0)
        said = ("MusicBrainz answered locally (dump 2026-12-05): MusicBrainz did not answer and the dump "
                "is older than the refresh window")
        self.assertEqual(p.evidence.count(said), 1, p.evidence)
        self.assertNotIn(said, p.why)
        self.assertGreaterEqual(http.mb_local_stats["fallbacks"], 1)


if __name__ == "__main__":
    unittest.main()
