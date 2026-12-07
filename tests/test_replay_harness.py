# The intervention replay harness (tools/replay_lib.py, tools/replay_capture.py,
# tools/replay_run.py): a folder is captured into a skeleton (names, tags, headers, text files,
# image digests), rebuilt as tiny files, planned once with its answers recorded, then planned
# again from the recording alone - the network refused - with the same outcome, and scored.
# Synthetic data only: no library, no credentials, no network.
import os as _os
import tempfile as _tempfile

_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
_os.environ["XDG_CACHE_HOME"] = _tempfile.mkdtemp(prefix="tm-cache-")
_os.environ["XDG_DATA_HOME"] = _tempfile.mkdtemp(prefix="tm-data-")
_os.environ["TAGMENDER_PACE_ALONE"] = "1"
_os.environ["TAGMENDER_NO_PLUGINS"] = "1"
_os.environ["TAGMENDER_REPLAY_HOME"] = _tempfile.mkdtemp(prefix="tm-replay-home-")

import json  # noqa: E402
import shutil  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
import urllib.parse as up  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
_os.environ.setdefault("TAGMENDER_DISCOGS_PLUGIN", str(ROOT / "plugins_builtin" / "discogs"))
_os.environ["TAGMENDER_TAGGER_INI"] = str(Path(_tempfile.mkdtemp()) / "no-Picard.ini")

import logsetup  # noqa: E402
import match_albums as ma  # noqa: E402
import replay_lib as rl  # noqa: E402
import tagio  # noqa: E402

RID = "11111111-2222-3333-4444-555555555555"
LENS = [181000, 242000, 305000]


def mb_release():
    return {"id": RID, "title": "Glass Harbour", "date": "2001-05-01", "country": "GB", "status": "Official",
            "barcode": "5012345678900",
            "release-group": {"id": "rg-glass", "primary-type": "Album", "secondary-types": [],
                              "first-release-date": "2001-05-01"},
            "text-representation": {"script": "Latn", "language": "eng"},
            "artist-credit": [{"name": "The Quiet Pilots", "joinphrase": "",
                               "artist": {"id": "a-qp", "name": "The Quiet Pilots", "sort-name": "Quiet Pilots, The"}}],
            "label-info": [{"label": {"name": "Harbour Records"}, "catalog-number": "HR 001"}],
            "relations": [],
            "media": [{"format": "CD", "position": 1, "tracks": [
                {"id": f"t{i}", "position": i + 1, "title": f"Song {i + 1}", "length": ms,
                 "recording": {"id": f"r{i}", "title": f"Song {i + 1}"}} for i, ms in enumerate(LENS)]}]}


def fake_fetch(calls):
    """Http._fetch's stand-in at capture: MusicBrainz answering from one release."""
    def fetch(self, url, host, key, extra, at_most, trial):
        calls.append((host, url))
        if host != "mb":
            return None
        if "/ws/2/release/?" in url or "/ws/2/release?" in url:
            q = up.unquote_plus(url.split("query=")[1].split("&")[0]) if "query=" in url else ""
            hits = [{"id": RID, "score": 100, "title": "Glass Harbour", "track-count": 3,
                     "artist-credit": mb_release()["artist-credit"]}] if "glass harbour" in q.lower() else []
            return json.dumps({"releases": hits, "count": len(hits)})
        if f"/ws/2/release/{RID}" in url:
            return json.dumps(mb_release())
        return json.dumps({"releases": [], "recordings": [], "artists": [], "release-groups": []})
    return fetch


def no_fetch(self, url, host, *a, **kw):
    raise AssertionError(f"replay asked the network: {host} {url}")


PROFILE = {"name": "default", "operation": "move", "destination": "/nonexistent",
           "source": "musicbrainz_only",
           "providers": {"musicbrainz": {"enabled": True, "identify": True},
                         "discogs": {"enabled": False, "identify": False}, "acoustid": {"enabled": False},
                         "web": {"enabled": False, "shops": False, "gnudb": False}},
           "acoustid": "off", "ocr": "off", "artwork": {"enabled": False}}


def _import_replay_run():
    """tools/replay_run.py, imported without keeping what its import does to the process (its
    own XDG folders; every socket refused - kept while the test runs, which is offline anyway)."""
    env = dict(_os.environ)
    argv = sys.argv[:]
    sys.argv = [sys.argv[0]]
    try:
        import replay_run as rr
    finally:
        sys.argv = argv
        _os.environ.clear()
        _os.environ.update(env)
    return rr


def _import_replay_capture():
    """tools/replay_capture.py (its import sets XDG_STATE_HOME below the replay home and turns
    the shared pace on: put back)."""
    env = dict(_os.environ)
    try:
        import replay_capture as rc
    finally:
        _os.environ.clear()
        _os.environ.update(env)
    return rc


class ReplayHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(_tempfile.mkdtemp(prefix="tm-replay-test-"))
        logsetup.reset()
        lib = self.tmp / "lib" / "The Quiet Pilots"
        self.folder = lib / "2001 - Glass Harbour"
        for i, ms in enumerate(LENS):
            p = self.folder / f"{i + 1:02d} - Song {i + 1}.flac"
            rl.write_tiny_flac(p, samples=round(ms * 44.1), rate=44100, bits=16, channels=2, uniq=f"orig{i}")
            tagio.write(str(p), {"artist": ["The Quiet Pilots"], "albumartist": ["The Quiet Pilots"],
                                 "album": ["Glass Harbour"], "title": [f"Song {i + 1}"],
                                 "tracknumber": [str(i + 1)], "date": ["2001"],
                                 "musicbrainz_albumid": [RID], "tagmender": ["Resolved"]})
        (self.folder / "Glass Harbour.log").write_text("Exact Audio Copy V1.0\nTrack  1\n", encoding="utf-8")
        from PIL import Image
        Image.new("RGB", (40, 30), (200, 10, 10)).save(str(self.folder / "back.jpg"), "JPEG")

    def tearDown(self):
        logsetup.reset()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _case(self, skel, case_dir):
        return {"id": "synthetic", "folder": str(self.folder), "name": self.folder.name, "profile": PROFILE,
                "parents": ["The Quiet Pilots"], "expected": rl.expected_of(skel), "had_index": False,
                "interventions": [{"n": 1, "class_name": "Synthetic"}]}

    def test_capture_rebuild_replay_and_score(self):
        case_dir = self.tmp / "case"
        before = {p.name: p.stat().st_mtime_ns for p in self.folder.iterdir()}
        skel = rl.capture_skeleton(self.folder, case_dir)
        self.assertEqual(before, {p.name: p.stat().st_mtime_ns for p in self.folder.iterdir()})   # (read only)
        kinds = {e["rel"]: e["kind"] for e in skel["files"]}
        self.assertEqual(sorted(kinds.values()), ["audio", "audio", "audio", "image", "text"])
        self.assertTrue((case_dir / "text" / "Glass Harbour.log").is_file())
        audio = [e for e in skel["files"] if e["kind"] == "audio"]
        self.assertEqual(audio[0]["tags"]["album"], ["Glass Harbour"])
        self.assertAlmostEqual(audio[1]["length"], 242.0, places=1)
        img = [e for e in skel["files"] if e["kind"] == "image"][0]
        self.assertEqual((img["w"], img["h"]), (40, 30))
        self.assertEqual(img["digest"], rl.md5_file(self.folder / "back.jpg"))
        case = self._case(skel, case_dir)
        self.assertEqual(case["expected"]["resolved_groups"], 1)

        # rebuilt: same names, tags and header lengths; no_ids without the release ID
        built = rl.rebuild(skel, case_dir, self.tmp / "rb" / "a", variant="no_ids")
        self.assertEqual(len(built["paths"]), 5)
        f = self.tmp / "rb" / "a" / "02 - Song 2.flac"
        import mutagen
        self.assertAlmostEqual(mutagen.File(str(f)).info.length, 242.0, places=1)
        t = tagio.read(str(f))
        self.assertEqual(t.get("album"), ["Glass Harbour"])
        self.assertNotIn("musicbrainz_albumid", t)
        self.assertNotIn("tagmender", t)
        mp3 = self.tmp / "rb" / "x.mp3"
        rl.write_tiny_mp3(mp3, length=241.4, rate=48000, channels=2, bitrate=256000)
        self.assertAlmostEqual(mutagen.File(str(mp3)).info.length, 241.4, delta=0.05)

        # capture: planned with every answer recorded
        rec, calls = rl.Recording(), []
        with mock.patch.object(ma.Http, "_fetch", fake_fetch(calls)):
            with rl.CaseSession(case, rec, "record", self.tmp / "work1") as s:
                got1 = rl.plan_variants(case, skel, case_dir, self.tmp / "work1" / "trees", s.make_engine,
                                        originals=self.folder, rec=rec, mode="record", progress=lambda *a: None)
                case["settings"] = s.snap
        self.assertTrue(calls, "the capture asked MusicBrainz")
        self.assertTrue(rec.http)
        rl.write_json(case_dir / "record.json.gz", rec.as_dict())
        score1 = {v: rl.score_variant(skel, case["expected"], got1[v], v) for v in got1}
        self.assertTrue(score1["as_is"]["ok"], score1["as_is"])
        # (no evidence proves the pressing: album_only, the files keep the release ID they had)
        self.assertEqual(score1["as_is"]["release_checked"], 1)
        self.assertEqual(score1["as_is"]["release_bad"], 0)
        self.assertEqual(got1["as_is"]["plan"]["albums"][0]["files"][0]["dst"],
                         "DEST/The Quiet Pilots/2001 - Glass Harbour/01 - Song 1.flac")

        # replay: the recording only, every socket refused
        rec2 = rl.Recording.load(case_dir / "record.json.gz")
        refused = []

        def no_connect(sock, address):
            refused.append(address)
            raise OSError("replay test: network off")
        with mock.patch.object(ma.Http, "_fetch", no_fetch), \
                mock.patch.object(socket.socket, "connect", no_connect):
            with rl.CaseSession(case, rec2, "replay", self.tmp / "work2") as s:
                got2 = rl.plan_variants(case, skel, case_dir, self.tmp / "work2" / "trees", s.make_engine,
                                        rec=rec2, mode="replay", progress=lambda *a: None)
        self.assertEqual(refused, [])
        self.assertEqual(rec2.misses, [])
        score2 = {v: rl.score_variant(skel, case["expected"], got2[v], v) for v in got2}
        for v in rl.VARIANTS:
            self.assertEqual(score2[v]["ok"], score1[v]["ok"], (v, score1[v], score2[v]))
            self.assertEqual(score2[v]["releases"], score1[v]["releases"], v)
            self.assertEqual([a["release_id"] for a in got2[v]["plan"]["albums"]],
                             [a["release_id"] for a in got1[v]["plan"]["albums"]])
        self.assertTrue(score2["as_is"]["ok"])
        self.assertTrue(score2["as_is"]["idempotent"])
        # (no IDs: found again by its names and lengths; its pressing not proven, no other named)
        self.assertEqual(score2["no_ids"]["release_bad"], 0, score2["no_ids"])
        self.assertEqual(score2["no_ids"]["fails"], [], score2["no_ids"])

    def test_scoring_catches_a_split_a_hold_and_a_wrong_release(self):
        skel = {"files": [{"rel": f"{i}.flac", "kind": "audio",
                           "tags": {"album": ["A"], "musicbrainz_albumid": [RID], "tagmender": ["Resolved"]}}
                          for i in range(2)]}
        exp = rl.expected_of(skel)
        res = {"plan": {"albums": [
            {"tier": "exact", "release_id": "other", "held": "", "files": [
                {"src": "0.flac", "dst": "DEST/X/A/0.flac", "ids": {"musicbrainz_albumid": ["other"]}}]},
            {"tier": "exact", "release_id": RID, "held": "waits for a tick", "files": [
                {"src": "1.flac", "dst": "DEST/X/B/1.flac", "ids": {}}]}]}}
        s = rl.score_variant(skel, exp, res, "no_ids")
        self.assertFalse(s["ok"])
        self.assertIn("wrong_move", s["fails"])
        self.assertIn("held", s["fails"])
        res["plan"]["albums"][1]["held"] = ""
        res["plan"]["albums"][1]["files"][0]["dst"] = "DEST/X/A/1.flac"
        s = rl.score_variant(skel, exp, res, "no_ids")
        self.assertNotIn("wrong_move", s["fails"])
        # (one file of the album carries the expected release: the album's release is right)
        self.assertNotIn("wrong_release", s["fails"])
        res["plan"]["albums"][1]["release_id"] = "other"
        self.assertIn("wrong_release", rl.score_variant(skel, exp, res, "no_ids")["fails"])

    def test_recapture_missing_fetches_only_what_the_replay_missed(self):
        # RPL-1: a case whose replay asked what was never recorded is completed by asking only
        # that (through TagMender's Http), and its replay is then answered in full
        rc, rr = _import_replay_capture(), _import_replay_run()
        cid = "synthetic-fill"
        cdir = rc._HOME / "cases" / cid
        skel = rl.capture_skeleton(self.folder, cdir)
        rl.write_json(cdir / "skeleton.json", skel)
        case = dict(self._case(skel, cdir), id=cid)
        rec, calls = rl.Recording(), []
        with mock.patch.object(ma.Http, "_fetch", fake_fetch(calls)):
            with rl.CaseSession(case, rec, "record", self.tmp / "w1") as s:
                got = rl.plan_variants(case, skel, cdir, self.tmp / "w1" / "trees", s.make_engine,
                                       originals=self.folder, rec=rec, mode="record", progress=lambda *a: None)
                case["settings"] = s.snap
        self.assertTrue(rec.http)
        # (as a capture made before TagMender asked these: the release's own look-ups unrecorded)
        removed = {k for k in rec.http if f"/ws/2/release/{RID}" in k}
        self.assertTrue(removed)
        kept = {k: v for k, v in rec.http.items() if k not in removed}
        rec.http = kept
        rl.write_json(cdir / "case.json", case)
        rl.write_json(cdir / "record.json.gz", rec.as_dict())
        scores = {v: rl.score_variant(skel, case["expected"], got[v], v) for v in got}
        rl.write_json(cdir / "capture.json", {"status": "ok", "results": got, "scores": scores})
        no_net = mock.patch.object(ma.Http, "_fetch", no_fetch)

        with no_net:
            r1 = rr.run_case(cdir, self.tmp / "r1")
        self.assertGreater(r1["misses"], 0)
        # (the release's look-ups, and what TagMender asks when they say nothing: a web search)
        self.assertTrue(any(any(k in m for k in removed) for m in r1["missed"]), r1["missed"])
        self.assertEqual(len(r1["missed"]), r1["misses"])
        rl.write_json(rc._HOME / "runs" / "20990101-000000-replay.json",
                      {"summary": {}, "results": [r1, {"id": "other-case", "misses": 0}]})

        calls.clear()
        with mock.patch.object(ma.Http, "_fetch", fake_fetch(calls)):
            self.assertEqual(rc.main(["--recapture-missing"]), 0)
        asked = [u for _h, u in calls]
        self.assertEqual(sorted(set(asked)), sorted(removed))       # (only what was missing)
        self.assertEqual(len(asked), len(set(asked)))                # (each once)
        rec2 = rl.Recording.load(cdir / "record.json.gz")
        self.assertTrue(removed <= set(rec2.http))
        self.assertEqual({k: rec2.http[k] for k in kept}, kept)     # (what was recorded is kept as it was)
        cap = rl.read_json(cdir / "capture.json")
        self.assertEqual(cap["status"], "ok")
        self.assertEqual(cap["recaptured"]["http"], len(removed))
        self.assertEqual(cap["recaptured"]["from_run"], "20990101-000000-replay.json")
        self.assertFalse((rc._HOME / "cases" / "other-case").exists())

        with no_net:
            r2 = rr.run_case(cdir, self.tmp / "r2")
        self.assertEqual((r2["misses"], r2["missed"]), (0, []))
        for v in rl.VARIANTS:
            self.assertEqual(r2["scores"][v]["status"], "pass", (v, r2["scores"][v]))
            self.assertTrue(r2["scores"][v]["idempotent"], v)

        # nothing missed in the latest run: nothing asked
        rl.write_json(rc._HOME / "runs" / "20990101-000001-replay.json", {"summary": {}, "results": [r2]})
        calls.clear()
        with mock.patch.object(ma.Http, "_fetch", fake_fetch(calls)):
            self.assertEqual(rc.main(["--recapture-missing"]), 0)
        self.assertEqual(calls, [])

    def test_RPL1_a_busy_answer_during_a_recapture_is_never_recorded(self):
        # (2026-12-07: MusicBrainz answered 503 on the first live recapture - a recorded busy answer
        # would be served by every later replay; the case keeps its gap and is retried later)
        rc, rr = _import_replay_capture(), _import_replay_run()
        cid = "synthetic-busy"
        cdir = rc._HOME / "cases" / cid
        skel = rl.capture_skeleton(self.folder, cdir)
        rl.write_json(cdir / "skeleton.json", skel)
        case = dict(self._case(skel, cdir), id=cid)
        rec, calls = rl.Recording(), []
        with mock.patch.object(ma.Http, "_fetch", fake_fetch(calls)):
            with rl.CaseSession(case, rec, "record", self.tmp / "w1") as s:
                got = rl.plan_variants(case, skel, cdir, self.tmp / "w1" / "trees", s.make_engine,
                                       originals=self.folder, rec=rec, mode="record", progress=lambda *a: None)
                case["settings"] = s.snap
        removed = {k for k in rec.http if f"/ws/2/release/{RID}" in k}
        rec.http = {k: v for k, v in rec.http.items() if k not in removed}
        rl.write_json(cdir / "case.json", case)
        rl.write_json(cdir / "record.json.gz", rec.as_dict())
        rl.write_json(cdir / "capture.json", {"status": "ok", "results": got})
        with mock.patch.object(ma.Http, "_fetch", no_fetch):
            r1 = rr.run_case(cdir, self.tmp / "r1")
        rl.write_json(rc._HOME / "runs" / "20000101-000000-replay.json", {"summary": {}, "results": [r1]})
        before = (cdir / "record.json.gz").read_bytes(), (cdir / "case.json").read_bytes()

        def busy(*a, **k):
            raise ma.ProviderUnavailable("mb", "outage", "503")
        with mock.patch.object(ma.Http, "_fetch", busy):
            self.assertEqual(rc.recapture_missing(rc._HOME / "runs" / "20000101-000000-replay.json"), 0)
        self.assertEqual(((cdir / "record.json.gz").read_bytes(), (cdir / "case.json").read_bytes()), before)
        self.assertNotIn("recaptured", rl.read_json(cdir / "capture.json"))

    def test_capture_never_records_local_musicbrainz_answers(self):
        # LOC-1: a capture (and --recapture-missing, the same process) records MusicBrainz's own
        # answers - the local dump switched off before any TagMender module is imported
        import subprocess
        env = {k: v for k, v in _os.environ.items() if k != "TAGMENDER_NO_MB_LOCAL"}
        env["TAGMENDER_REPLAY_HOME"] = str(self.tmp / "home")
        code = ("import sys; sys.path[:0] = [{r!r}, {t!r}]; import replay_capture, os; "
                "print(os.environ.get('TAGMENDER_NO_MB_LOCAL'))").format(r=str(ROOT), t=str(ROOT / "tools"))
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(out.stdout.strip(), "1", out.stderr[-2000:])
        src = (ROOT / "tools" / "replay_capture.py").read_text(encoding="utf-8")
        self.assertLess(src.index('os.environ["TAGMENDER_NO_MB_LOCAL"] = "1"'), src.index("import replay_lib"))

    def test_capture_gives_a_recorded_url_answer_without_asking_again(self):
        import base64
        import urllib.request
        rec = rl.Recording({"raw": {"GET https://example.invalid/a": {
            "status": 200, "ctype": "application/json", "body": base64.b64encode(b'{"x": 1}').decode()}}})
        live = []

        def real(req, *a, **kw):
            live.append(req)
            raise OSError("network off")
        with mock.patch.object(urllib.request, "urlopen", real):
            orig = rl.patch_urlopen(rec, "record")
            try:
                with urllib.request.urlopen("https://example.invalid/a") as r:
                    self.assertEqual(r.read(), b'{"x": 1}')
                with self.assertRaises(OSError):
                    urllib.request.urlopen("https://example.invalid/b")
            finally:
                urllib.request.urlopen = orig
        self.assertEqual(live, ["https://example.invalid/b"])
        self.assertEqual(rec.raw["GET https://example.invalid/b"], {"error": "OSError"})

    def test_not_idempotent_with_misses_is_inconclusive(self):
        # RPL-1: a re-plan that asked what the recording does not hold proves nothing either way
        skel = {"files": [{"rel": "0.flac", "kind": "audio", "tags": {"album": ["A"]}}]}
        exp = rl.expected_of(skel)

        def res(replan_release, plan_misses=0, replan_misses=0, held=""):
            return {"plan": {"albums": [{"tier": "exact", "release_id": RID, "held": held, "files": [
                        {"src": "0.flac", "dst": "DEST/X/A/0.flac", "ids": {}}]}]},
                    "replan": {"albums": [{"tier": "exact", "release_id": replan_release, "held": "", "files": [
                        {"src": "0.flac", "dst": "DEST/X/A/0.flac", "ids": {}}]}]},
                    "plan_misses": plan_misses, "replan_misses": replan_misses}
        s = rl.score_variant(skel, exp, res("other", replan_misses=4), "no_ids")
        self.assertEqual((s["status"], s["ok"], s["fails"], s["inconclusive"]),
                         ("inconclusive", False, [], ["not_idempotent"]))
        s = rl.score_variant(skel, exp, res("other", plan_misses=2), "no_ids")
        self.assertEqual((s["status"], s["fails"], s["inconclusive"]), ("inconclusive", [], ["not_idempotent"]))
        s = rl.score_variant(skel, exp, res("other"), "no_ids")             # (nothing missed: a failure)
        self.assertEqual((s["status"], s["ok"], s["fails"], s["inconclusive"]),
                         ("fail", False, ["not_idempotent"], []))
        s = rl.score_variant(skel, exp, res(RID, replan_misses=3), "no_ids")   # (the same release: passes)
        self.assertEqual((s["status"], s["ok"], s["fails"], s["inconclusive"]), ("pass", True, [], []))
        s = rl.score_variant(skel, exp, res("other", replan_misses=3, held="waits"), "no_ids")
        self.assertEqual((s["status"], s["fails"], s["inconclusive"]), ("fail", ["held"], ["not_idempotent"]))

    def test_run_report_counts_inconclusive_apart(self):
        rr = _import_replay_run()

        def result(name, statuses):
            return {"id": name, "name": name, "interventions": [{"n": 1, "class": "C"}], "expected_release": 0,
                    "misses": 3, "drift_from_capture": {}, "brief": {},
                    "scores": {v: {"ok": st == "pass", "status": st,
                                   "fails": ["held"] if st == "fail" else [],
                                   "inconclusive": ["not_idempotent"] if st == "inconclusive" else []}
                               for v, st in statuses.items()}}
        results = [result("p", {"as_is": "pass", "no_ids": "pass"}),
                   result("i", {"as_is": "pass", "no_ids": "inconclusive"}),
                   result("f", {"as_is": "fail", "no_ids": "inconclusive"})]
        s = rr.summarize(results, {"p": {"status": "ok"}, "i": {"status": "ok"}, "f": {"status": "ok"}})
        self.assertEqual((s["passing"], s["failing"], s["inconclusive"]), (1, 1, 1))
        self.assertEqual(s["inconclusive_by_variant"], {"as_is": 0, "no_ids": 2})
        self.assertEqual(s["by_class"]["C"]["inconclusive"], 1)
        self.assertEqual(rr.case_status(results[1]), "inconclusive")
        md = rr.report_md(s, results)
        self.assertIn("- inconclusive (idempotence not measured: a plan or its re-plan asked what was not recorded): 1", md)
        self.assertIn("## Inconclusive cases", md)
        failing = md.split("## Failing cases")[1].split("## Inconclusive cases")[0]
        self.assertIn("- f ", failing)
        self.assertNotIn("- i ", failing)
        self.assertIn("- i ", md.split("## Inconclusive cases")[1])

    def test_urls_never_keep_a_credential(self):
        self.assertEqual(rl.redact_url("https://api.acoustid.org/v2/lookup?client=SECRET&duration=3"),
                         "https://api.acoustid.org/v2/lookup?duration=3")
        self.assertNotIn("me%40example", rl.redact_url("http://gnudb.gnudb.org/~cddb/cddb.cgi?cmd=x&hello=me%40example+h+a+1"))


if __name__ == "__main__":
    unittest.main()
