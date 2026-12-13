# BRK-2 (owner, 2026-12-13: "I am open to switching to Discogs only if MB is busy... as a fall back since it's
# taking so long to tag"): MusicBrainz answering "busy" (503/429) to most of its recent requests opens the
# breaker as an outage does - its uncached requests skipped at once, kind "rate_limited", for BREAKER_S, then one
# trial - so an album is decided from Discogs and the local data (OUT-1, HF-4: album-wide, looked up again later)
# instead of each request sitting through its own ladder of waits. Its usual shedding (a fifth) never opens it.
# The other way around too (owner, the same day): Discogs refusing (429), MusicBrainz's answer goes on alone.
import collections
import os
import sqlite3
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import test_engine as te  # noqa: E402,F401  (its settings and state dirs are temporary)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402
import plan as planmod  # noqa: E402
from test_v080_lookups import Clock, R  # noqa: E402


class BRK2_MusicBrainzBusy(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.http = ma.Http(sqlite3.connect(":memory:"), dict(mc.DEFAULT_CFG), "t")
        self.live = collections.Counter()
        self.mode = {"mb": "ok", "discogs": "ok"}
        self.script = []                                  # (mb answers in turn, then self.mode["mb"])
        for p in (mock.patch.object(ma.urllib.request, "urlopen", self.open),
                  mock.patch.object(ma.time, "sleep", self.clock.sleep),
                  mock.patch.object(ma.time, "time", self.clock.time),
                  mock.patch("sys.stderr")):
            p.start()
            self.addCleanup(p.stop)

    def open(self, req, timeout=None):
        url = req.full_url
        host = "mb" if "musicbrainz" in url else "discogs"
        self.live[host] += 1
        mode = self.script.pop(0) if host == "mb" and self.script else self.mode[host]
        if mode in (429, 503):
            raise urllib.error.HTTPError(url, mode, "slow down", {"Retry-After": "1"}, None)
        self.clock.t += 0.3
        return R({"ok": url})

    def get(self, n, host="mb"):
        base = "https://musicbrainz.org/ws/2/x" if host == "mb" else "https://api.discogs.com/x"
        return self.http.get_text(f"{base}/{n}", host)

    def storm(self):
        """MusicBrainz busy to every request until it opens: the requests made, each given up busy."""
        self.mode["mb"] = 503
        for n in range(2):
            with self.assertRaises(ma.ProviderUnavailable) as e:
                self.get(f"storm{n}")
            self.assertEqual(e.exception.kind, "rate_limited")

    def test_BRK2_most_answers_busy_opens_it_requests_skipped_at_once(self):
        self.get("cached")
        self.storm()
        self.assertEqual(self.live["mb"], 1 + ma.Http.BUSY_OF)            # opened at the 8th busy answer of 10
        live, t = self.live["mb"], self.clock.t
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get(1)
        self.assertEqual((e.exception.kind, e.exception.host), ("rate_limited", "mb"))   # busy, never "outage"
        self.assertEqual((self.live["mb"], self.clock.t), (live, t))      # no request, no wait
        self.assertIn("ok", self.get("cached"))                          # the cache still answers
        self.assertIn("ok", self.get(2, "discogs"))                      # Discogs is asked as before

    def test_BRK2_a_request_waiting_out_its_retries_stops_when_it_opens(self):
        self.mode["mb"] = 503
        with self.assertRaises(ma.ProviderUnavailable):
            self.get(1)                                                  # its own ladder: 6 busy answers
        self.assertEqual(self.live["mb"], 6)
        t = self.clock.t
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get(2)                                                  # the 7th and 8th: opened, given up
        self.assertEqual(e.exception.kind, "rate_limited")
        self.assertEqual(self.live["mb"], ma.Http.BUSY_OF)
        self.assertLess(self.clock.t - t, 10)                            # (its ladder's waits: 3+6+9+12+15 s)

    def test_BRK2_its_usual_shedding_never_opens_it(self):
        # (SPD-13: MusicBrainz sheds about a fifth of requests whatever the pace)
        for n in range(40):
            self.script = [503] * (1 if n % 5 == 0 else 0) + ["ok"]
            self.assertIn("ok", self.get(n))
        self.assertEqual(self.live["mb"], 40 + 8)

    def test_BRK2_one_trial_after_the_window_busy_opens_it_again_answered_closes_it(self):
        self.storm()
        self.clock.t += ma.Http.BREAKER_S + 1
        before = self.live["mb"]
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get("trial1")                                           # the trial: one try, still busy
        self.assertEqual(e.exception.kind, "rate_limited")
        self.assertEqual(self.live["mb"] - before, 1)
        with self.assertRaises(ma.ProviderUnavailable):
            self.get("skipped")                                          # open again
        self.assertEqual(self.live["mb"] - before, 1)
        self.clock.t += ma.Http.BREAKER_S + 1
        self.mode["mb"] = "ok"
        self.assertIn("ok", self.get("trial2"))                          # answered: closed
        # closed with its count started afresh: two busy answers then an answer is no reason to open it
        self.script = [503, 503, "ok"]
        self.assertIn("ok", self.get("after"))
        self.assertIn("ok", self.get("after2"))

    def test_BRK2_late_busy_answers_never_hold_it_open_longer(self):
        self.storm()
        opened_until = self.http._breaker()[0]["mb"][0]
        for _ in range(ma.Http.BUSY_OF + 2):                             # (requests in flight, answered busy late)
            self.assertTrue(self.http._busy_note("mb", True))            # each stops
        self.assertEqual(self.http._breaker()[0]["mb"][0], opened_until)  # not pushed out
        self.http._breaker_trip("discogs")                               # (an outage-kind one keeps its kind)
        self.assertFalse(self.http._busy_note("discogs", True))
        self.assertEqual(self.http._breaker()[0]["discogs"][2], "outage")

    def test_BRK2_each_look_up_starts_with_it_closed(self):
        # (the app and the watcher make an Engine, so an Http, for each look-up: OUT-3's retry 30 s after a
        # look-up asks the database for real, never skipped by the last look-up's breaker)
        self.storm()
        self.http = ma.Http(sqlite3.connect(":memory:"), dict(mc.DEFAULT_CFG), "t")
        self.mode["mb"] = "ok"
        before = self.live["mb"]
        self.assertIn("ok", self.get("next-look-up"))
        self.assertEqual(self.live["mb"] - before, 1)

    def test_BRK2_while_open_the_local_data_answers(self):
        self.storm()
        calls = []

        def local(url, ts, fallback=False):
            calls.append(fallback)
            return '{"local": 1}' if fallback else None
        with mock.patch.object(self.http, "_mb_local", local):
            self.assertEqual(self.get(9), '{"local": 1}')
        self.assertEqual(calls, [False, True])                           # (LOC-1's fallback, busy: no verdict)

    def test_BRK2_discogs_busy_opens_it_too_musicbrainz_still_asked(self):
        self.mode["discogs"] = 429
        with self.assertRaises(ma.ProviderUnavailable):
            self.get(1, "discogs")                                       # its own ladder: 6 busy answers
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get(2, "discogs")                                       # the 7th and 8th: opened
        self.assertEqual(e.exception.kind, "rate_limited")
        self.assertEqual(self.live["discogs"], ma.Http.BUSY_OF)
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get(3, "discogs")
        self.assertEqual((e.exception.kind, self.live["discogs"]), ("rate_limited", ma.Http.BUSY_OF))
        self.assertIn("ok", self.get(4))                                 # MusicBrainz is asked as before

    def test_BRK2_discogs_5xx_is_an_outage_not_busy(self):
        # (Discogs' 503 is no request to slow down: one full ladder trips the outage breaker, as before)
        self.mode["discogs"] = 503
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get(1, "discogs")
        self.assertEqual(e.exception.kind, "outage")
        with self.assertRaises(ma.ProviderUnavailable) as e:
            self.get(2, "discogs")
        self.assertEqual((e.exception.kind, self.live["discogs"]), ("outage", 6))

    def test_BRK2_a_request_retrying_stops_when_another_opens_it(self):
        self.mode["mb"] = 503
        n = {"k": 0}
        real = self.open

        def open_(req, timeout=None):
            n["k"] += 1
            if n["k"] == 2:                                              # (another thread opened it meanwhile)
                self.http._breaker_trip("mb", "rate_limited")
            return real(req, timeout)
        with mock.patch.object(ma.urllib.request, "urlopen", open_):
            with self.assertRaises(ma.ProviderUnavailable) as e:
                self.get(1)
        self.assertEqual((e.exception.kind, self.live["mb"]), ("rate_limited", 2))   # not its whole ladder

class BRK2_AlbumsWhileBusy(te.Base):
    """Three albums in a run while one database answers busy to everything: the third asks it nothing (the
    first sits through one ladder, 6 busy answers; the second's 8th busy answer opens it),
    and both are decided from the other database as OUT-1 / HF-4 have it - never a no match."""

    def run_three(self, busy, **prof):
        fake = te.FakeHttp(mb=[te.mb_release("mb-x", "Band X", "Album X")],
                           dg=[te.dg_release(900, "Band X", "Album X")])
        clock, live = Clock(), collections.Counter()

        def fake_open(req, timeout=None):
            url = req.full_url
            host = "mb" if "musicbrainz" in url else "discogs" if "discogs" in url else "other"
            live[host] += 1
            if host == busy:
                raise urllib.error.HTTPError(url, 503 if busy == "mb" else 429, "slow down", {}, None)
            clock.t += 0.3
            ans = fake.get_json(url, host) if host != "other" else None
            if ans is None:
                raise urllib.error.HTTPError(url, 404, "not found", {}, None)
            return R(ans)
        http = ma.Http(sqlite3.connect(":memory:"), dict(mc.DEFAULT_CFG), "t")
        props, asked = [], []
        with mock.patch.object(ma.urllib.request, "urlopen", fake_open), \
                mock.patch.object(ma.time, "sleep", clock.sleep), mock.patch.object(ma.time, "time", clock.time), \
                mock.patch.dict(os.environ, {"TAGMENDER_NO_MB_LOCAL": "1", "TAGMENDER_NO_DISCOGS_LOCAL": "1"}), \
                mock.patch("sys.stderr"):
            for k in range(3):
                d = self.album("Band X", "Album X", folder=f"200{k} - Album X")
                eng = self.engine(http, **prof)
                http.cfg = eng.cfg
                before = live[busy]
                props.append(eng.identify(eng.albums_in(d)[0]))
                asked.append(live[busy] - before)
        return props, asked

    def test_BRK2_musicbrainz_busy_decided_from_discogs(self):
        props, asked = self.run_three("mb")
        self.assertEqual(asked, [6, ma.Http.BUSY_OF - 6, 0])             # (before BRK-2: 6 each, and more)
        for p in props:
            self.assertEqual(p.provider_errors.get("musicbrainz"), "rate_limited")   # busy, not an outage
            self.assertEqual(p.status, "identified", p.why)
            self.assertNotEqual(planmod.tier_of(p), "exact", p.why)      # (OUT-1: no pressing from it)
            self.assertEqual(p.targets[0].get("album"), ["Album X"])     # the album's tags, from Discogs
            self.assertFalse(p.targets[0].get("discogs_release_id"))     # no pressing's
            self.assertTrue(any("Discogs-only" in w for w in p.why), p.why)
            self.assertTrue(any("(OUT-1)" in n and "looked up again" in n for n in p.notes), p.notes)

    def test_BRK2_discogs_busy_musicbrainz_goes_on_alone(self):
        props, asked = self.run_three("discogs", source="musicbrainz_preferred")
        self.assertEqual(asked[-1], 0)
        for p in props:
            self.assertEqual(p.provider_errors.get("discogs"), "rate_limited")
            self.assertEqual(p.status, "identified", p.why)
            self.assertEqual(p.provider, "musicbrainz")
            self.assertNotIn("discogs_release_id", p.targets[0])         # nothing of Discogs' claimed


if __name__ == "__main__":
    unittest.main()
