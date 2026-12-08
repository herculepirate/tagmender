"""DGL-LOC before it is installed (ARCHITECTURE_V2 §6 decision 33): a release answered locally has no
pictures (the dump has none), so its cover is asked of Discogs - once, through the same Http (cache,
pacing, busy rules); a field only a live answer carries (date added or changed, estimated weight, sale
flags, marketplace and community figures) is never removed or changed by a local answer, and simply not
written by one; a master's versions are answered locally only when Discogs is busy or down (its order
among equals is its own popularity).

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
from test_engine import Base, FakeHttp, dg_release, executor, tagio  # noqa: E402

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


# What a live answer adds to a release (discogs_local.LIVE_ONLY, the pictures aside) and the tags
# the Discogs plugin writes from it
LIVE_FIELDS = {"date_added": "2010-01-02T03:04:05-08:00", "date_changed": "2020-01-02T03:04:05-08:00",
               "estimated_weight": 85, "blocked_from_sale": False, "is_offensive": False,
               "num_for_sale": 11, "lowest_price": 51.75, "thumb": "https://i.discogs.com/t.jpg",
               "images": [{"type": "primary", "uri": COVER}], "videos": [{"uri": "https://youtu.be/x"}],
               "community": {"have": 297, "want": 189, "rating": {"average": 4.52, "count": 27}},
               "uri": "https://www.discogs.com/release/<id>-Band-Album"}     # (its page address: L4)
LIVE_TAGS = {"discogs_date_added", "discogs_date_changed", "discogs_estimated_weight", "discogs_blocked_from_sale",
             "discogs_is_offensive", "discogs_num_for_sale", "discogs_lowest_price", "discogs_community_have",
             "discogs_community_want", "discogs_community_rating", "discogs_community_rating_count", "discogs_uri"}


def live_release(rid, artist, title):
    return dict(dg_release(rid, artist, title), **dict(LIVE_FIELDS, uri=f"https://www.discogs.com/release/{rid}-Band-Album"))


def local_release(rid, artist, title):
    """The same release as the local data answers it: none of LIVE_ONLY, marked as local."""
    return dl.marked({k: v for k, v in live_release(rid, artist, title).items() if k not in dl.LIVE_ONLY},
                     "2026-12-01")


class DglocLiveOnlyFieldsTest(Base):
    """A proven Discogs pressing tagged from a live answer, then planned from a local one: the
    fields only a live answer carries are never removed or changed; tagged first from a local
    answer, they are absent and nothing else differs (marketplace numbers on: every one of them)."""

    def setUp(self):
        super().setUp()
        os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"     # (no copy evidence in these files)
        self.picard_ini(merge_mode="override", marketplace=True)

    def tearDown(self):
        os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        super().tearDown()

    def plan(self, d, release):
        eng = self.engine(FakeHttp(dg=[release]))
        p = eng.plan(d)
        self.assertEqual(p["albums"][0]["identification"]["tier"], "exact")
        return p

    def test_dgloc_local_answer_after_a_live_one_changes_nothing(self):
        self.assertEqual(set(dl.LIVE_ONLY), set(LIVE_FIELDS))
        d = self.album("Band E", "Album E")
        p = self.plan(d, live_release(950, "Band E", "Album E"))
        self.assertLessEqual(LIVE_TAGS, set(p["albums"][0]["files"][0]["changes"]))
        self.assertEqual(executor.Executor(p).run()["counts"], {"done": 1})
        written = tagio.read(d / "01.flac")
        self.assertLessEqual(LIVE_TAGS, set(written))
        p = self.plan(d, local_release(950, "Band E", "Album E"))
        for f in p["albums"][0]["files"]:
            self.assertEqual(f["changes"], {}, f["src"])
        again = tagio.read(d / "01.flac")
        self.assertEqual({k: again[k] for k in LIVE_TAGS}, {k: written[k] for k in LIVE_TAGS})

    def test_dgloc_first_tagged_from_a_local_answer_only_the_live_fields_absent(self):
        live_dir = self.album("Band E", "Album E", folder="live")
        local_dir = self.album("Band E", "Album E", folder="local")
        live = self.plan(live_dir, live_release(950, "Band E", "Album E"))["albums"][0]["files"]
        local = self.plan(local_dir, local_release(950, "Band E", "Album E"))["albums"][0]["files"]
        self.assertEqual(len(live), len(local))
        for a, b in zip(live, local):
            self.assertFalse(LIVE_TAGS & set(b["changes"]))
            self.assertFalse([k for k in b["changes"] if "tagmender_local" in k])
            self.assertEqual({k: v for k, v in a["changes"].items() if k not in LIVE_TAGS}, b["changes"])


if __name__ == "__main__":
    unittest.main()
