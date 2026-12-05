"""MusicBrainz at its rate (user, 2026-12-04: "why is it we wait for musicbrainz ... moving on to
the next item as we wait"; the log: 0.18 requests a second where 1 is allowed):

- SPD-9: a host's requests start DELAY apart but overlap - the lock is held only to take a start,
  never through the request (a slow answer no longer holds the other albums' requests back);
- SPD-10: MusicBrainz's "not found" is remembered for a day, not asked again each look-up;
- SPD-11: the start is taken with the other TagMender processes (the watcher and the app)."""
import io
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

os.environ["XDG_CACHE_HOME"] = tempfile.mkdtemp(prefix="tm-cache-")
os.environ.pop("TAGMENDER_PACE_ALONE", None)       # (SPD-11 is what this file tests)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402


class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http(delay):
    db = sqlite3.connect(os.path.join(tempfile.mkdtemp(), "c.sqlite"), check_same_thread=False)
    h = ma.Http(db, dict(mc.DEFAULT_CFG, mb_delay=delay), "t")
    h.last, h._host_locks = {}, {}
    return h


class Overlap(unittest.TestCase):
    def test_slow_answers_overlap_and_starts_stay_apart(self):
        h = http(0.1)
        starts, lock = [], threading.Lock()

        def slow(req, timeout):
            with lock:
                starts.append(time.time())
            time.sleep(0.6)
            return Answer(b"{}")
        clones = [h.thread_clone() for _ in range(3)]
        with mock.patch.object(ma, "open_kept", slow):
            t0 = time.time()
            ts = [threading.Thread(target=c.get_text, args=(f"https://musicbrainz.org/ws/2/x{i}", "mb"))
                  for i, c in enumerate(clones)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            took = time.time() - t0
        starts.sort()
        self.assertTrue(all(b - a >= 0.09 for a, b in zip(starts, starts[1:])), starts)
        self.assertLess(took, 1.4)                         # (one at a time: 3 x 0.6 s at least)


class NotFoundRemembered(unittest.TestCase):
    def test_asked_once_a_day(self):
        h = http(0.0)
        calls = []

        def missing(req, timeout):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        url = "https://musicbrainz.org/ws/2/discid/abc?fmt=json"
        with mock.patch.object(ma, "open_kept", missing):
            self.assertIsNone(h.get_text(url, "mb"))
            self.assertIsNone(h.get_text(url, "mb"))
            self.assertEqual(len(calls), 1)
            h.db.execute("UPDATE http_missing SET ts = ts - ?", (h.MISSING_AGE + 1,))
            self.assertIsNone(h.get_text(url, "mb"))
            self.assertEqual(len(calls), 2)


class SharedWithOtherProcesses(unittest.TestCase):
    def test_a_start_another_process_took_is_waited_for(self):
        ma._pace_file("mb").parent.mkdir(parents=True, exist_ok=True)
        later = time.time() + 5
        ma._pace_file("mb").write_text(repr(later))
        h = http(1.0)
        self.assertGreater(h._reserve("mb", 1.0), 5.5)
        self.assertAlmostEqual(float(ma._pace_file("mb").read_text()), later + 1.0, places=3)

    def test_unreadable_is_no_wait(self):
        ma._pace_file("discogs").parent.mkdir(parents=True, exist_ok=True)
        ma._pace_file("discogs").write_text("junk")
        self.assertLess(http(1.0)._reserve("discogs", 1.0), 0.1)


class PaceLogged(unittest.TestCase):
    """SPD-12: what MusicBrainz's requests did, in the log once a minute."""
    def test_a_minute_summed_up(self):
        p = ma._PaceLog()
        with self.assertLogs("tagmender.http", "INFO") as got:
            p.note("mb", "started", gap=1.2)
            p.note("mb", "busy")
            p.note("mb", "ok", 0.7)
            p.by["mb"]["since"] -= 61
            p.note("mb", "not found", 0.3)
        line = got.output[-1]
        for words in ("pace mb:", "1 started", "1 ok", "1 not found", "1 busy (503/429)",
                      "gap between starts 1.20 s", "slowest answer 0.7 s"):
            self.assertIn(words, line)
        self.assertNotIn("http", line.split("pace", 1)[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
