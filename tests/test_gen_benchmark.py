# The generated offline benchmark (tools/gen_benchmark.py, tools/index_http.py,
# tools/run_gen_benchmark.py): the generator is reproducible, its FLAC files carry the index's
# lengths, the MusicBrainz stand-in answers from the index, and a small run on a synthetic
# FakeDump index completes, offline, with no wrong join and no wrong move. Synthetic data only.
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import gen_benchmark as gb  # noqa: E402
import index_http as ih  # noqa: E402
import release_index as ri  # noqa: E402


def _tree(d: Path) -> dict:
    """Every file below D: its bytes' hash (case.json as parsed)."""
    out = {}
    for p in sorted(d.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(d))
            out[rel] = json.loads(p.read_text()) if p.name.endswith(".json") else hashlib.sha1(p.read_bytes()).hexdigest()
    return out


class GenBench(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tm-genbench-test-"))
        cls.index = gb.build_synthetic_index(cls.tmp / "index.sqlite", seed=3)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---- generator ---------------------------------------------------------
    def test_generator_is_reproducible_and_seeded(self):
        a, b, c = (self.tmp / x for x in ("a", "b", "c"))
        gb.generate(self.index, a, n=8, seed=5, work_dir=self.tmp / "cache", progress=None)
        gb.generate(self.index, b, n=8, seed=5, work_dir=self.tmp / "cache", progress=None)
        gb.generate(self.index, c, n=8, seed=6, work_dir=self.tmp / "cache", progress=None)
        ta, tb = _tree(a), _tree(b)
        self.assertEqual(ta, tb)
        self.assertNotEqual(ta, _tree(c))
        self.assertGreater(sum(1 for k in ta if k.endswith(".flac")), 20)

    def test_files_carry_the_index_lengths_and_the_truth_names_them(self):
        out = self.tmp / "truth"
        gb.generate(self.index, out, n=10, seed=2, work_dir=self.tmp / "cache", progress=None)
        import mutagen
        conn = ri.open_index(self.index)
        kinds = set()
        for case_dir in sorted(d for d in out.iterdir() if d.is_dir()):
            case = json.loads((case_dir / "case.json").read_text())
            kinds.add(case["kind"])
            for u in case["units"]:
                for rel in u["files"]:
                    self.assertTrue((case_dir / rel).is_file(), rel)
                    self.assertTrue(rel.startswith(gb.LIB_NAME + "/"))
                if u["role"] == "foreign" or not u["gid"]:
                    continue
                info = ri.release_info(conn, ri.release_id_for_gid(conn, u["gid"]))
                lens = {m["position"]: m["lengths_ms"] for m in info["media"]}
                by_disc = {}
                for rel, pos in u["files"].items():
                    by_disc.setdefault(pos, []).append(rel)
                for pos, rels in by_disc.items():
                    # (each disc's files are named by their track number first)
                    got = [int(round(mutagen.File(case_dir / r).info.length * 1000))
                           for r in sorted(rels, key=lambda r: Path(r).name)]
                    want = lens[pos]
                    self.assertEqual(len(got), len(want))
                    for g, w in zip(got, want):
                        if w > 0:
                            self.assertLessEqual(abs(g - w), 20, (case_dir.name, pos))
        self.assertIn("set", kinds)

    def test_flac_is_valid_and_cd_lengths_are_whole_sectors(self):
        p = self.tmp / "one.flac"
        gb.write_flac(p, 241_377, {"title": "Ünïcode", "album": "A"}, "x", cd=True)
        import mutagen.flac
        f = mutagen.flac.FLAC(p)
        self.assertEqual(f.info.total_samples % 588, 0)
        self.assertAlmostEqual(f.info.length, 241.377, delta=0.014)
        self.assertEqual(f.tags["title"], ["Ünïcode"])
        q = self.tmp / "two.flac"
        gb.write_flac(q, 241_377, None, "y", cd=False)
        self.assertNotEqual(p.read_bytes()[-120:], q.read_bytes()[-120:])     # (unique audio)
        if shutil.which("ffmpeg"):
            r = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(p), "-f", "null", "-"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    # ---- the MusicBrainz stand-in ------------------------------------------
    def test_stub_answers_from_the_index(self):
        http = ih.IndexHttp(self.index, work_dir=self.tmp / "cache")
        conn = ri.open_index(self.index)
        rid, gid, title, artist = conn.execute(
            "SELECT id, gid, title, artist_credit_name FROM release WHERE audio_medium_count = 2 LIMIT 1").fetchone()
        info = ri.release_info(conn, rid)
        rel = http.get_json(f"https://musicbrainz.org/ws/2/release/{gid}?inc=recordings+artist-credits&fmt=json", "mb")
        self.assertEqual((rel["id"], rel["title"]), (gid, title))
        self.assertEqual([[t["length"] or 0 for t in m["tracks"]] for m in rel["media"]],
                         [m["lengths_ms"] for m in info["media"]])
        t0 = rel["media"][0]["tracks"][0]
        self.assertEqual(t0["title"], ih.release_tracks(info)[(1, 1)][0])
        # (search: the title with the artist, the words, a track count that is not its own)
        import urllib.parse as up
        def search(q):
            return [r["id"] for r in http.get_json(
                f"https://musicbrainz.org/ws/2/release/?query={up.quote(q)}&fmt=json&limit=15", "mb")["releases"]]
        self.assertIn(gid, search(f'release:"{title}" AND artist:"{artist}"'))
        words = " AND ".join(title.lower().split())
        n = sum(m["track_count"] for m in info["media"])
        self.assertIn(gid, search(f'release:({words}) AND tracks:{n}'))
        self.assertNotIn(gid, search(f'release:({words}) AND tracks:{n + 1}'))
        self.assertEqual(search('release:"no such title anywhere" AND artist:"nobody"'), [])
        grp = http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rel['release-group']['id']}"
                            "&inc=media+labels&limit=100&fmt=json", "mb")
        self.assertIn(gid, [r["id"] for r in grp["releases"]])
        self.assertIsNone(http.get_json("https://musicbrainz.org/ws/2/discid/abc?toc=1+2&fmt=json", "mb"))
        self.assertIsNone(http.get_json("https://api.discogs.com/releases/1", "discogs"))
        self.assertIsNone(http.get_json(f"https://musicbrainz.org/ws/2/release/{'0' * 36}?fmt=json", "mb"))

    def test_query_parser(self):
        self.assertEqual(ih.parse_query('release:(a AND b) AND artist:"X Y" AND tracks:12'),
                         [("release", "words", "a b"), ("artist", "phrase", "X Y"), ("tracks", "term", "12")])
        self.assertEqual(ih.parse_query('"T" AND "A"'), [("", "phrase", "T"), ("", "phrase", "A")])

    def test_one_recording_one_title_across_releases_never_twice_in_one(self):
        self.assertEqual(ih.track_title("g1", "Band", 1, 3, 200_400), ih.track_title("g2", "band", 2, 7, 200_100))
        self.assertNotEqual(ih.track_title("g1", "Band", 1, 3, 0), ih.track_title("g2", "Band", 1, 3, 0))
        info = {"gid": "g1", "artist": "Band", "media": [
            {"position": 1, "track_count": 2, "lengths_ms": [200_400, 200_100]},
            {"position": 2, "track_count": 1, "lengths_ms": [200_000]}]}
        t = ih.release_tracks(info)
        self.assertEqual(len({v[1] for v in t.values()}), 3)
        self.assertEqual(t[(1, 1)][0], ih.track_title("g9", "Band", 4, 4, 200_000))

    # ---- end to end --------------------------------------------------------
    def test_end_to_end_small_run_offline(self):
        if not (ROOT / "plugins_builtin" / "discogs" / "discogs_mapping.py").exists():
            self.skipTest("Discogs Enrichment not found")
        work = self.tmp / "e2e"
        t = time.time()
        env = dict(os.environ)
        env.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "run_gen_benchmark.py"), "--synthetic", "--n", "6",
                            "--seed", "4", "--work", str(work)], capture_output=True, text=True, env=env, timeout=120)
        took = time.time() - t
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        reports = sorted(work.glob("report-*.json"))
        self.assertTrue(reports, r.stdout[-2000:])
        rep = json.loads(reports[-1].read_text())
        s = rep["summary"]
        self.assertEqual((s["cases"], s["errors"]), (6, 0), r.stdout[-3000:])
        self.assertEqual(s["wrong_joins"], 0, r.stdout[-3000:])
        self.assertEqual(s["wrong_moves"], 0, r.stdout[-3000:])
        self.assertGreater(s["joined_ok"], 0)
        self.assertLess(took, 60)
        self.assertEqual(s["network_attempts"], 0)
        self.assertFalse((work / "cases-s4-n6").exists())         # (not kept without --keep)


if __name__ == "__main__":
    unittest.main()
