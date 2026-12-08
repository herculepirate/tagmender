"""DGL-LOC before it is installed (ARCHITECTURE_V2 §6 decision 33): a release answered locally has no
pictures (the dump has none), so its cover is asked of Discogs - once, through the same Http (cache,
pacing, busy rules); a master's versions are answered locally only when Discogs is busy or down (its
order among equals is its own popularity).

    ./run_tests.sh tests/test_v0975_dgloc_install.py
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import artwork  # noqa: E402
import discogs_local as dl  # noqa: E402
import match_albums as ma  # noqa: E402
import web_tag  # noqa: E402
from test_v0974_dgloc_data import API  # noqa: E402
from test_v0974_dgloc_hook import LIVE, DglocHookCase  # noqa: E402

VERSIONS = API + "masters/500/versions?per_page=100"
URL = API + "releases/101"
COVER = "https://i.discogs.com/cover-101.jpg"


class DglocCoverTest(DglocHookCase):
    def http_images(self, refuse=None):
        """The test Http, its network answering a release with its pictures (REFUSE: busy)."""
        http = self.http(refuse)
        if refuse:
            return http

        def fetch(url, host, key, *a):
            http.asked.append(url)
            text = json.dumps({"id": int(url.rsplit("/", 1)[1]), "images": [
                {"type": "primary", "uri": COVER}, {"type": "secondary", "uri": "https://i.discogs.com/back.jpg"}]})
            http.db.execute("INSERT OR REPLACE INTO http_cache (url, body, ts) VALUES (?,?,?)", (key, text, time.time()))
            return text
        http._fetch = fetch
        return http

    def front(self, http, rid="101"):
        staging = Path(tempfile.mkdtemp(prefix="dgloc-art-"))
        img = artwork.DiscogsImage(staging, http, "test-token")
        with mock.patch.object(artwork, "_get", return_value=b"jpeg") as get, \
                mock.patch.object(artwork, "_stage", return_value=(staging / "c.jpg", 600, 600)):
            got = img.front(staging, {"discogs_release_id": rid})
        return got, [c.args[0] for c in get.call_args_list]

    def test_dgloc_local_answer_is_marked_and_has_no_pictures(self):
        got = self.http().get_json(URL, "discogs")
        self.assertEqual(got[dl.LOCAL_KEY], {"dump": "2026-12-01"})
        self.assertNotIn("images", got)
        # (the answer as Discogs gives it - what the oracle compares - carries no mark)
        self.assertNotIn(dl.LOCAL_KEY, json.loads(dl.answer(URL)))

    def test_dgloc_local_answer_cover_asked_of_discogs_once(self):
        http = self.http_images()
        got, fetched = self.front(http)
        self.assertEqual(http.asked, [URL])                     # (one request: the pictures)
        self.assertEqual(fetched, [COVER])
        self.assertEqual(got["source"], "Discogs release 101")
        # (that answer is now cached as Discogs': asked again, nothing goes to the network)
        self.front(http)
        self.assertEqual(http.asked, [URL])

    def test_dgloc_live_answer_with_pictures_no_extra_request(self):
        http = self.http_images()
        got, fetched = self.front(http, "999")                  # (not in the dump: Discogs answers)
        self.assertEqual(http.asked, [API + "releases/999"])
        self.assertEqual(fetched, [COVER])

    def test_dgloc_local_answer_discogs_busy_no_cover_never_an_error(self):
        http = self.http_images(refuse="outage")
        staging = Path(tempfile.mkdtemp(prefix="dgloc-art-"))
        img = artwork.DiscogsImage(staging, http, "test-token")
        with mock.patch.object(artwork, "_get") as get:
            got = artwork.find_front([img], staging, {"discogs_release_id": "101"})
        self.assertNotIn("front", got or {})                    # (no cover, said in a note, as today)
        self.assertIn("discogs outage", (got or {}).get("note", ""))
        get.assert_not_called()
        self.assertEqual(http.asked, [URL])
        self.assertEqual(self.rows(http), 0)

    def test_dgloc_web_tag_cover_of_a_local_answer(self):
        if web_tag._plugin() is None:
            self.skipTest("Discogs Enrichment plugin not found")
        http = self.http_images()
        c = web_tag.discogs_matched(http, 101)[0]
        self.assertEqual((c["cover"], http.asked), (COVER, [URL]))
        # (Discogs busy: the release still a source, without its cover)
        http = self.http_images(refuse="outage")
        c = web_tag.discogs_matched(http, 101)[0]
        self.assertEqual((c["cover"], c["discogs_release"], http.asked), ("", "101", [URL]))


class DglocVersionsOnlyWhenBusyTest(DglocHookCase):
    def test_dgloc_versions_asked_of_discogs_when_it_answers(self):
        http = self.http()
        before = dl.thread_answers()
        self.assertEqual(http.get_json(VERSIONS, "discogs"), LIVE)
        self.assertEqual(http.asked, [VERSIONS])
        self.assertEqual(dl.thread_answers(), before)

    def test_dgloc_versions_local_when_discogs_is_busy(self):
        for kind in ("outage", "rate_limited", "invalid_response"):
            with self.subTest(kind=kind):
                http = self.http(refuse=kind)
                before, fell = dl.thread_answers(), dl.thread_fallbacks()
                got = http.get_json(VERSIONS, "discogs")
                self.assertEqual([v["id"] for v in got["versions"]], [102, 101, 103])
                self.assertEqual(http.asked, [VERSIONS])            # (Discogs asked first)
                self.assertEqual(self.rows(http), 0)                # (never cached as Discogs' answer)
                # (a dump inside the refresh window: no "older than the refresh window" fallback)
                self.assertEqual((dl.thread_answers() - before, dl.thread_fallbacks() - fell), (1, 0))

    def test_dgloc_versions_from_a_too_old_dump_when_busy_is_a_fallback(self):
        http = self.http(refuse="outage")
        http.max_age = self.dump_age() - 3600
        fell = dl.thread_fallbacks()
        self.assertEqual(len(http.get_json(VERSIONS, "discogs")["versions"]), 3)
        self.assertEqual(dl.thread_fallbacks() - fell, 1)

    def test_dgloc_release_still_local_first(self):
        http = self.http()
        self.assertEqual(http.get_json(API + "releases/101", "discogs")["id"], 101)
        self.assertEqual(http.asked, [])


if __name__ == "__main__":
    unittest.main()
