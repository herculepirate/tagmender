"""DGL-LOC before it is installed (ARCHITECTURE_V2 §6 decision 33): a master's versions are answered
locally only when Discogs is busy or down (its order among equals is its own popularity).

    ./run_tests.sh tests/test_v0975_dgloc_install.py
"""
import os
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import discogs_local as dl  # noqa: E402
from test_v0974_dgloc_data import API  # noqa: E402
from test_v0974_dgloc_hook import LIVE, DglocHookCase  # noqa: E402

VERSIONS = API + "masters/500/versions?per_page=100"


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
