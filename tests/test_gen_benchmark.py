# The generated offline benchmark (tools/gen_benchmark.py, tools/index_http.py,
# tools/run_gen_benchmark.py): the generator is reproducible, its FLAC files carry the index's
# lengths, the MusicBrainz stand-in answers from the index, and a small run on a synthetic
# FakeDump index completes, offline, with no wrong join and no wrong move. Perturbations (drift,
# vinyl rips, MP3/M4A, missing/extra tracks, lying tags, releases hidden from the index) do what
# they say and are recorded; hiding never writes the index; a perturbed run in two worker
# processes completes and resumes. Synthetic data only.
import hashlib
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

    # ---- lossy files, perturbations, hiding -----------------------------------
    def test_lossy_files_carry_the_encoder_delay_and_their_tags(self):
        import mutagen
        import tagio
        for ext, lo, hi in (("mp3", 20, 60), ("m4a", 40, 80)):
            p = gb.write_audio(self.tmp / f"lossy-{ext}", ext, 241_377, {"title": "Ünï", "album": "A", "artist": "B",
                                                                       "tracknumber": "3", "tracktotal": "9",
                                                                       "discnumber": "1", "totaldiscs": "2"}, "u")
            self.assertTrue(p.name.endswith("." + ext))
            got = mutagen.File(p).info.length * 1000 - 241_377
            self.assertTrue(lo <= got <= hi, (ext, got))
            t = tagio.read(p)
            self.assertEqual((t["title"], t["album"], t["tracknumber"], t["discnumber"]), (["Ünï"], ["A"], ["3"], ["1"]))
            if shutil.which("ffprobe"):
                r = subprocess.run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                                   capture_output=True, text=True)
                self.assertAlmostEqual(float(r.stdout.strip()), 241.377 + got / 1000, delta=0.01)

    def _gen(self, perturb, n=12, seed=7):
        out = self.tmp / f"p-{perturb.replace(',', '+')}-{seed}"
        gb.generate(self.index, out, n=n, seed=seed, work_dir=self.tmp / "cache", progress=None, perturb=perturb)
        cases = [json.loads((d / "case.json").read_text()) for d in sorted(out.iterdir()) if (d / "case.json").is_file()]
        return out, cases

    def _lengths(self, case_dir, case, u):
        import mutagen
        conn = ri.open_index(self.index)
        info = ri.release_info(conn, ri.release_id_for_gid(conn, u["gid"]))
        by_disc = {}
        for rel, pos in u["files"].items():
            by_disc.setdefault(pos, []).append(rel)
        for pos, rels in by_disc.items():
            got = [int(round(mutagen.File(case_dir / r).info.length * 1000)) for r in sorted(rels, key=lambda r: Path(r).name)]
            want = next(m["lengths_ms"] for m in info["media"] if m["position"] == pos)
            yield got, want

    def test_every_case_records_its_perturbations_and_drift_drifts(self):
        out, cases = self._gen("drift")
        n_sets = 0
        for case in cases:
            self.assertEqual(case["gen_version"], gb.GEN_VERSION)
            if case["kind"] != "set" or not case["layout"]["known_lengths"]:
                continue
            self.assertEqual(case["perturbations"], ["drift"])
            n_sets += 1
            u = case["units"][0]
            for got, want in self._lengths(out / case["id"], case, u):
                self.assertEqual(len(got), len(want))
                off = [abs(g - w) / w for g, w in zip(got, want) if w > 0]
                self.assertTrue(all(o <= 0.081 for o in off), off)
                self.assertGreater(sum(1 for o in off if o >= 0.0025), len(off) // 2, off)
        self.assertGreater(n_sets, 2)

    def test_missing_and_extra_tracks_and_lying_tags(self):
        import tagio
        for pert, delta in (("missing_track", -1), ("extra_track", 1)):
            out, cases = self._gen(pert, seed=8)
            seen = 0
            for case in cases:
                if case["kind"] != "set" or case["layout"].get("missing_disc"):
                    continue
                u = case["units"][0]
                if not case["perturb_log"]:
                    continue
                seen += 1
                conn = ri.open_index(self.index)
                info = ri.release_info(conn, ri.release_id_for_gid(conn, u["gid"]))
                n = sum(m["track_count"] for m in info["media"] if m["is_audio"])
                self.assertEqual(len(u["files"]), n + delta, (pert, case["id"]))
            self.assertGreater(seen, 2, pert)
        out, cases = self._gen("bad_tags", seed=9)
        for case in cases:
            for u, log in zip([u for u in case["units"] if u["role"] != "foreign"], case["perturb_log"]):
                t = tagio.read(out / case["id"] / next(iter(u["files"])))
                if log["bad_tags"] == "no_artist":
                    self.assertNotIn("artist", t)
                elif "album" in log and case["layout"].get("tags") != "own_album":
                    self.assertEqual(t["album"], [log["album"]])

    def test_lossy_and_vinyl_cases(self):
        out, cases = self._gen("mp3", n=6, seed=3)
        files = [f for c in cases for u in c["units"] for f in u["files"]]
        self.assertTrue(files and all(f.endswith(".mp3") for f in files))
        out, cases = self._gen("vinyl_rip", n=10, seed=3)
        sets = [c for c in cases if c["kind"] == "set"]
        self.assertTrue(sets)
        for case in sets:
            self.assertEqual(case["perturbations"], ["vinyl_rip"])
            if not case["layout"]["known_lengths"]:
                continue
            for got, want in self._lengths(out / case["id"], case, case["units"][0]):
                self.assertTrue(all(abs(g - w) <= 0.031 * w + 5100 for g, w in zip(got, want)))
                self.assertNotEqual(got, want)

    def test_hidden_releases_are_gone_for_the_engine_and_the_stub_and_the_index_is_untouched(self):
        import release_index
        before = hashlib.sha1(Path(self.index).read_bytes()).hexdigest()
        full = ri.open_index(self.index)
        rid, gid, lengths = next((r, g, i["media"][0]["lengths_ms"]) for r, g in full.execute(
            "SELECT id, gid FROM release WHERE audio_medium_count = 1 ORDER BY id")
            for i in [ri.release_info(full, r)] if all(x > 0 for x in i["media"][0]["lengths_ms"]))
        hid = ih.hidden_db_create(self.tmp / "hidden.sqlite")
        conn = ih.install_hiding(ri.open_index(self.index), hid)
        http = ih.IndexHttp(self.index, work_dir=self.tmp / "cache", hidden_db=hid)
        self.assertIsNotNone(http.release(gid))
        self.assertIn(rid, [m["release"] for m in release_index.media_for_disc(conn, lengths)])
        ih.set_hidden(hid, full, [gid])
        http.reset()
        self.assertIsNone(ri.release_id_for_gid(conn, gid))
        self.assertNotIn(rid, [m["release"] for m in release_index.media_for_disc(conn, lengths)])
        self.assertIsNone(http.release(gid))
        self.assertEqual(ri.release_id_for_gid(full, gid), rid)           # (the whole index: still there)
        ih.set_hidden(hid, full, [])
        self.assertEqual(ri.release_id_for_gid(conn, gid), rid)
        conn.close()
        full.close()
        self.assertEqual(hashlib.sha1(Path(self.index).read_bytes()).hexdigest(), before)

    def test_hiding_cases_hide_the_release_and_expect_nothing_found(self):
        out, cases = self._gen("not_in_db", n=10, seed=4)
        sets = [c for c in cases if c["kind"] == "set"]
        self.assertTrue(sets)
        for case in sets:
            u = case["units"][0]
            self.assertIn(u["gid"], case["hidden_gids"])
            self.assertTrue(u["expect_unknown"])
            self.assertEqual((u["accept_gids"], u["accept_groups"]), ([], []))

    def test_lying_identity_and_bonus_edition(self):
        # (2026-12-06 review: another album's tags over hidden lengths - nothing may name it; a bonus
        # track of an edition hidden - the album right, the pressing not provable)
        import tagio
        out, cases = self._gen("lying_identity", n=10, seed=5)
        sets = [c for c in cases if c["kind"] == "set"]
        self.assertTrue(sets)
        for case in sets:
            u = case["units"][0]
            self.assertTrue(u["expect_unknown"])
            self.assertIn(u["gid"], case["hidden_gids"])
            log = next(x for x in case["perturb_log"] if "lying_identity" in x)
            t = tagio.read(out / case["id"] / next(iter(u["files"])))
            self.assertEqual(t["album"], [log["lying_identity"]["album"]])
        out, cases = self._gen("bonus_edition", n=10, seed=5)
        for case in [c for c in cases if c["kind"] == "set"]:
            u = case["units"][0]
            self.assertIn(u["gid"], case["hidden_gids"])
            self.assertTrue(any("bonus_edition" in x for x in case["perturb_log"]))

    def test_mix_holds_the_review_kinds_beside_cases_as_they_were(self):
        g = gb.Gen(self.index, 400, seed=11, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        kinds = {k[0] for k in g.kinds} | {p for ps in g.extra.values() for p in ps}
        g.close()
        for k in ("inbox_unrelated", "loose_tracks_two_albums", "lying_identity", "bonus_edition"):
            self.assertIn(k, kinds)
        base = gb.plan_mix(400, __import__("random").Random(11))
        self.assertLess(sum(1 for a, b in zip(base, g.kinds) if a != b), 0.2 * 400)

    def test_inbox_and_loose_tracks_cases(self):
        g = gb.Gen(self.index, 400, seed=11, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        out = self.tmp / "review-kinds"
        done = set()
        for i, k in enumerate(g.kinds):
            if k[0] in ("inbox_unrelated", "loose_tracks_two_albums") and k[0] not in done:
                case = g.case(i, out)
                if case and case["kind"] == k[0]:
                    done.add(k[0])
                    self.assertEqual(case["expect"], "separate")
                    self.assertGreaterEqual(len([u for u in case["units"] if u["role"] == "album"]), 2)
        g.close()
        self.assertTrue(done)

    def test_a_case_is_the_same_generated_alone(self):
        a = self.tmp / "alone-a"
        b = self.tmp / "alone-b"
        gb.generate(self.index, a, n=6, seed=12, work_dir=self.tmp / "cache", progress=None, perturb="mix")
        g = gb.Gen(self.index, 6, seed=12, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        g.case(4, b)
        g.close()
        self.assertEqual(_tree(a / "c0005"), _tree(b / "c0005"))

    # ---- NEG_KINDS: albums in no database that look like one (2026-12-07, decision 14) ------
    def _len_ms(self, p):
        import mutagen
        return int(round(mutagen.File(p).info.length * 1000))

    def test_frankenstein_is_real_lengths_of_different_releases_and_unknown(self):
        import tagio
        out, cases = self._gen("frankenstein", n=5, seed=5)
        conn = ri.open_index(self.index)
        self.assertEqual({c["kind"] for c in cases}, {"frankenstein"})
        for case in cases:
            self.assertEqual((case["perturbations"], case["expect"]), (["frankenstein"], "unknown"))
            (u,) = case["units"]
            self.assertTrue(u["expect_unknown"])
            self.assertEqual((u["gid"], u["accept_gids"], u["accept_groups"]), (None, [], []))
            self.assertTrue(5 <= len(u["files"]) <= 12)
            src = case["release"]["sources"]
            self.assertEqual(len(src), len(u["files"]))
            groups = [gb.group_of(conn, g) for g in src]
            self.assertEqual(len(set(groups)), len(groups))           # (different releases, groups)
            got = []
            for rel, g in zip(sorted(u["files"], key=lambda r: Path(r).name), src):
                ln = self._len_ms(out / case["id"] / rel)
                got.append(ln)
                lens = ri.release_info(conn, ri.release_id_for_gid(conn, g))["media"][0]["lengths_ms"]
                self.assertTrue(any(abs(ln - x) <= 20 for x in lens), (case["id"], rel))
                t = tagio.read(out / case["id"] / rel)
                if case["layout"]["tags"] == "none":
                    self.assertNotIn("album", t)
                else:
                    self.assertEqual(t["album"], [case["release"]["title"]])
                    self.assertEqual(t["artist"], [case["release"]["artist"]])
            self.assertFalse([r for r in ri.releases_for_discs(conn, [got], partial_limit=0) if r["kind"] == "whole"])
            parent = Path(next(iter(u["files"]))).parent.name
            self.assertTrue(parent in gb._NEUTRAL or " - " in parent, parent)

    def test_same_title_other_artist_is_another_album_of_that_title_and_unknown(self):
        # (gen 5: the files hold OTHER releases' lengths - another artist's album of the same title,
        # the real release left in the index as the trap; gen 4 used its own lengths, which made the
        # files that very album)
        import tagio
        out, cases = self._gen("same_title_other_artist", n=5, seed=5)
        conn = ri.open_index(self.index)
        for case in cases:
            self.assertEqual(case["kind"], "same_title_other_artist")
            (u,) = case["units"]
            self.assertTrue(u["expect_unknown"])
            self.assertEqual((u["accept_gids"], u["accept_groups"]), ([], []))
            self.assertNotIn(u["gid"], case.get("hidden_gids") or [])          # (the trap stays visible)
            r = case["release"]
            self.assertNotEqual(r["tagged_artist"].casefold(), r["artist"].casefold())
            for got, want in self._lengths(out / case["id"], case, u):          # (not the release's lengths)
                self.assertEqual(len(got), len(want))
                self.assertFalse(all(abs(g - w) <= 3000 for g, w in zip(got, want) if w > 0), (got, want))
            t = tagio.read(out / case["id"] / next(iter(u["files"])))
            if case["layout"]["tags"] == "none":
                self.assertNotIn("artist", t)
                self.assertIn(r["tagged_artist"], next(iter(u["files"])))
            else:
                self.assertEqual((t["artist"], t["album"]), ([r["tagged_artist"]], [r["title"]]))
            self.assertNotIn(r["artist"], next(iter(u["files"])))
        self.assertTrue(cases)

    def test_numeric_titles_are_known_one_disc_and_the_stub_agrees(self):
        import re
        import tagio
        out, cases = self._gen("numeric_titles", n=4, seed=5)
        http = ih.IndexHttp(self.index, work_dir=self.tmp / "cache")
        for case in cases:
            self.assertEqual((case["kind"], case["expect"]), ("numeric_titles", "one_album"))
            (u,) = case["units"]
            self.assertFalse(u.get("expect_unknown"))
            self.assertIn(u["gid"], u["accept_gids"])
            self.assertTrue(u["check_discs"])
            self.assertEqual(set(u["files"].values()), {1})
            self.assertEqual(case["hidden_gids"], [])
            self.assertIn(u["gid"], case["numeric_title_gids"])
            http.numeric_gids = set(case["numeric_title_gids"])
            served = [t["title"] for t in http.release(u["gid"])["media"][0]["tracks"]]
            http.numeric_gids = set()
            self.assertFalse(any(t[0].isdigit() for t in (x["title"] for x in http.release(u["gid"])["media"][0]["tracks"])))
            for k, rel in enumerate(sorted(u["files"], key=lambda r: Path(r).name)):
                name = Path(rel).stem
                self.assertRegex(name, r"^\d\d-\d+ \S")
                t = tagio.read(out / case["id"] / rel)
                self.assertNotIn("discnumber", t)
                self.assertTrue(t["album"] and t["artist"] and t["tracknumber"])
                self.assertEqual(t["title"], [served[k]])
                self.assertEqual(name, f"{k + 1:02d}-{served[k]}")
                self.assertTrue(re.match(r"^\d+ ", served[k]))
            for got, want in self._lengths(out / case["id"], case, u):
                self.assertTrue(all(abs(g - w) <= 20 for g, w in zip(got, want) if w > 0))
        self.assertTrue(cases)

    def test_other_performance_is_shifted_has_no_artist_and_is_unknown(self):
        import tagio
        out, cases = self._gen("other_performance", n=4, seed=5)
        for case in cases:
            self.assertEqual(case["kind"], "other_performance")
            (u,) = case["units"]
            self.assertTrue(u["expect_unknown"])
            self.assertIn(u["gid"], case["hidden_gids"])
            self.assertIn(Path(next(iter(u["files"]))).parent.name, gb._NEUTRAL)
            for rel in u["files"]:
                t = tagio.read(out / case["id"] / rel)
                self.assertNotIn("artist", t)
                self.assertNotIn("albumartist", t)
                self.assertEqual(t["album"], [case["release"]["title"]])
            for got, want in self._lengths(out / case["id"], case, u):
                self.assertEqual(len(got), len(want))
                for g, w in zip(got, want):
                    if w > 0:
                        self.assertTrue(1500 - 20 <= abs(g - w) <= 3000 + 20, (g, w))
        self.assertTrue(cases)

    def test_mix_adds_the_neg_kinds_and_leaves_every_other_case_as_it_was(self):
        g = gb.Gen(self.index, 1000, seed=11, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        share = gb.NEG_SHARE
        try:
            gb.NEG_SHARE = 0.0
            g0 = gb.Gen(self.index, 1000, seed=11, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        finally:
            gb.NEG_SHARE = share
        neg = [i for i, k in enumerate(g.kinds) if k[0] in gb.NEG_KINDS]
        self.assertEqual({g.kinds[i][0] for i in neg}, set(gb.NEG_KINDS))
        self.assertTrue(20 <= len(neg) <= 100, len(neg))
        for i in range(1000):
            self.assertEqual(g.perturbations(i), [g.kinds[i][0]] if i in neg else g0.perturbations(i))
            if i not in neg:
                self.assertEqual(g.kinds[i], g0.kinds[i])
            else:                                         # (taken only from the plain mix, never the review kinds)
                self.assertNotIn(i, g0.extra)
        g.close()
        g0.close()

    def test_scoring_an_unknown_unit_with_no_release(self):
        import run_gen_benchmark as rgb
        d = self.tmp / "score-neg"
        case = {"units": [gb._unknown_unit("frankenstein", {"Music/a.flac": 1})]}

        def plan(rid, rg=None, status="identified"):
            ch = {"musicbrainz_releasegroupid": [rg]} if rg else {}
            return {"albums": [{"identification": {"status": status, "release_id": rid},
                                "files": [{"src": str(d / "Music/a.flac"), "op": "stay", "dst": str(d / "Music/a.flac"),
                                           "changes": ch}]}]}
        u = lambda p: rgb.score_case(case, d, p, {"G1": "RG1"}.get)["units"][0]    # noqa: E731
        self.assertEqual(u(plan("G1"))["outcome"], "false_id")
        self.assertEqual(u(plan(None, "RG1"))["outcome"], "false_id")
        self.assertEqual(u(plan(None, None, "unresolved"))["outcome"], "unknown_ok")

    def test_scoring_album_pressing_and_unknown(self):
        import run_gen_benchmark as rgb
        case = {"units": [{"name": "r", "role": "release", "gid": "G1", "group": "RG1", "accept_gids": ["G1", "G2"],
                           "accept_groups": ["RG1", "RG2"], "files": {"Music/a.flac": 1}, "keep_together": True}]}
        d = self.tmp / "score"

        def plan(rid, rg=None, status="identified"):
            ch = {"musicbrainz_releasegroupid": [rg]} if rg else {}
            return {"albums": [{"identification": {"status": status, "release_id": rid},
                                "files": [{"src": str(d / "Music/a.flac"), "op": "move", "dst": "/x/A/a.flac",
                                           "changes": ch}]}]}
        groups = {"G1": "RG1", "G2": "RG2", "G3": "RG3"}
        u = lambda p, c=case: rgb.score_case(c, d, p, groups.get)["units"][0]       # noqa: E731
        self.assertEqual((u(plan("G1"))["album"], u(plan("G1"))["pressing"]), ("exact", "exact"))
        self.assertEqual((u(plan("G2"))["album"], u(plan("G2"))["pressing"]), ("tie", "tie"))
        self.assertEqual((u(plan("G3"))["album"], u(plan("G3"))["pressing"]), ("wrong", "wrong"))
        self.assertEqual((u(plan(None, "RG1"))["album"], u(plan(None, "RG1"))["pressing"]), ("exact", "album_level"))
        self.assertEqual(u(plan(None, None, "unresolved"))["album"], "none")
        unk = json.loads(json.dumps(case))
        unk["units"][0].update({"expect_unknown": True, "accept_gids": [], "accept_groups": []})
        self.assertTrue(u(plan("G3"), unk)["false_id"])
        self.assertFalse(u(plan(None, None, "unresolved"), unk)["false_id"])
        self.assertEqual(u(plan(None, None, "unresolved"), unk)["outcome"], "unknown_ok")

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
        self.assertLess(took, 90)
        self.assertEqual(s["network_attempts"], 0)
        self.assertFalse((work / "cases-s4-n6").exists())         # (not kept without --keep)
        self.assertFalse((work / "live").exists())
        self.assertIn("idempotent_pct", s["overall"])

    def test_end_to_end_perturbed_parallel_and_resumed(self):
        if not (ROOT / "plugins_builtin" / "discogs" / "discogs_mapping.py").exists():
            self.skipTest("Discogs Enrichment not found")
        work = self.tmp / "e2e-mix"
        work.mkdir()
        idx = work / "index.sqlite"
        shutil.copy(self.index, idx)
        env = dict(os.environ)
        env.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        cmd = [sys.executable, str(ROOT / "tools" / "run_gen_benchmark.py"), "--index", str(idx), "--n", "8",
               "--seed", "6", "--perturb", "mix", "--workers", "2", "--work", str(work)]
        r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        rep = json.loads(sorted(work.glob("report-*.json"))[-1].read_text())
        s = rep["summary"]
        self.assertEqual((s["cases"], s["errors"], s["network_attempts"]), (8, 0, 0), r.stdout[-3000:])
        self.assertTrue(s["by_perturbation"])
        self.assertFalse([x["id"] for x in rep["results"] if x.get("hidden_leak")])
        self.assertEqual(len(list(work.glob("results-*.w*.jsonl"))), 2)
        # (run again: every case is done - none planned again)
        r2 = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
        self.assertNotRegex(r2.stdout, r"(?m)^(ok  |FAIL) c\d+")
        self.assertEqual(json.loads(sorted(work.glob("report-*.json"))[-1].read_text())["summary"]["cases"], 8)


# --------------------------------------------------------------------------
# Generator version 6 (--real, ARCHITECTURE_V2 decision 20): the files and the stub carry the
# local MusicBrainz data's real titles, artists, dates and recording lengths; units whose every
# length is made up are scored apart; a hidden pressing whose own group is all hidden is unknown
# --------------------------------------------------------------------------

def _gb(n: int) -> bytes:
    import uuid
    return uuid.UUID(int=(0x5EED << 96) | n).bytes


def real_title(rid, pos, i):
    return f"Real Song {rid}.{pos}.{i}"


def write_mb_data(index_path, out, rec_len=None, year=None, track_artist=None) -> Path:
    """A tiny mb_data.sqlite (mb_local.DDL) holding every release of the index at INDEX_PATH, as
    the real one does (built from the same dump): the same release ids and MBIDs, titles
    real_title(release, disc, track), each artist credit's artist under a name of its own
    ("Person N", the credit "Duo Name"), the index's track lengths (unknown ones unknown).
    REC_LEN(release, disc, track, index length): the recording's length (default: the track's);
    YEAR(release): its release event's year (default none); TRACK_ARTIST(release, disc, track):
    a track's own artist credit (default the release's)."""
    import mb_local
    rec_len = rec_len or (lambda _r, _p, _i, ln: ln or None)
    year = year or (lambda _r: None)
    track_artist = track_artist or (lambda _r, _p, _i: None)
    conn = ri.open_index(index_path)
    d = sqlite3.connect(out)
    d.executescript(mb_local.DDL)
    d.executemany("INSERT INTO meta VALUES (?, ?)", [("data_schema_version", "2"),
                                                     ("dump_timestamp", "2026-12-05 00:22:21.855108+00")])
    d.execute("INSERT INTO enum VALUES ('status', 1, 'Official', ?)", (_gb(1),))
    fmts, acs, rgs, n = {}, {}, {}, [1000]

    def nid():
        n[0] += 1
        return n[0]

    def fmt_id(name):
        if name not in fmts:
            fmts[name] = len(fmts) + 1
            d.execute("INSERT INTO enum VALUES ('format', ?, ?, ?)", (fmts[name], name, _gb(nid())))
        return fmts[name]

    def ac_for(credit):
        if credit not in acs:
            ac = acs[credit] = len(acs) + 1
            d.execute("INSERT INTO artist VALUES (?, ?, ?, ?, NULL, NULL, '')",
                      (ac, _gb(nid()), f"Person {ac}", f"Person {ac}"))
            d.execute("INSERT INTO acn VALUES (?, 0, ?, ?, '')", (ac, ac, credit))
        return acs[credit]
    for rid, gid, title, credit, rg, barcode in conn.execute(
            "SELECT id, gid, title, artist_credit_name, release_group_gid, barcode FROM release ORDER BY id").fetchall():
        info = ri.release_info(conn, rid)
        ac = ac_for(credit or "")
        if rg not in rgs:
            rgs[rg] = len(rgs) + 1
            d.execute("INSERT INTO release_group VALUES (?, ?, ?, ?, NULL, '')",
                      (rgs[rg], mb_local.gid_bytes(rg), title, ac))
        d.execute("INSERT INTO release VALUES (?, ?, ?, ?, ?, 1, NULL, NULL, NULL, ?, '', -1)",
                  (rid, mb_local.gid_bytes(gid), title, ac, rgs[rg], barcode))
        if year(rid):
            d.execute("INSERT INTO release_event VALUES (?, NULL, ?, NULL, NULL)", (rid, year(rid)))
        for m in info["media"]:
            mid = nid()
            d.execute("INSERT INTO medium VALUES (?, ?, ?, ?, ?, ?)",
                      (mid, _gb(mid), rid, m["position"], fmt_id(m["format"]), m["title"] or ""))
            for i, ln in enumerate(m["lengths_ms"] or [0] * m["track_count"], 1):
                tid, rec = nid(), nid()
                ta = track_artist(rid, m["position"], i)
                tac = ac_for(ta) if ta else ac
                name = real_title(rid, m["position"], i)
                d.execute("INSERT INTO track VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                          (tid, _gb(tid), rec, mid, i, str(i), name, tac, ln or None))
                d.execute("INSERT INTO recording VALUES (?, ?, ?, ?, ?, '', 0)",
                          (rec, _gb(rec), name, tac, rec_len(rid, m["position"], i, ln)))
    d.executescript(mb_local.INDEXES)
    d.executescript(mb_local.FINISH)
    d.commit()
    d.close()
    conn.close()
    return Path(out)


class GenBenchReal(unittest.TestCase):
    """Gen 6 on a tiny FakeDump index and its tiny data file: KNOWN (lengths known), LOST (no
    lengths in the index, its recordings' known), NONE (no lengths anywhere), VA (a compilation:
    each track its own artist)."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_release_index import FakeDump
        cls.tmp = Path(tempfile.mkdtemp(prefix="tm-genbench-real-"))
        d = FakeDump(seed=5)
        d.add("artist_credit", id=10, name="Duo Name")
        d.add("artist_credit", id=11, name="Various Artists")
        cls.known = d.add_release("Known Album", [{"lengths": [200_000, 210_000, 220_000, 230_000]}], ac=10)
        cls.lost = d.add_release("Lost Lengths", [{"lengths": [None] * 4}], ac=10)
        cls.none = d.add_release("No Lengths At All", [{"lengths": [None] * 4}], ac=10)
        cls.va = d.add_release("Various Hits", [{"lengths": [180_000, 190_000, 195_000]}], ac=11)
        dump = cls.tmp / "mbdump.tar.bz2"
        d.write(dump)
        cls.index = cls.tmp / "index.sqlite"
        ri.build_index(dump, cls.index, progress=lambda _m: None, decompressor="python", check_md5=False, force=True)
        lost, none, va = cls.lost[0], cls.none[0], cls.va[0]
        cls.rec_len = lambda r, _p, i, ln: ln or (None if r == none else 150_000 + 1000 * i)   # noqa: E731
        cls.mb = write_mb_data(cls.index, cls.tmp / "mb_data.sqlite", rec_len=cls.rec_len,
                               year=lambda r: 1987 if r != lost else None,
                               track_artist=lambda r, _p, i: f"Singer {i}" if r == va else None)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _info(self, rel):
        conn = ri.open_index(self.index)
        try:
            return ri.release_info(conn, rel[0])
        finally:
            conn.close()

    def _search(self, http, q):
        import urllib.parse as up
        return [r["id"] for r in http.get_json(
            f"https://musicbrainz.org/ws/2/release/?query={up.quote(q)}&fmt=json&limit=15", "mb")["releases"]]

    # ---- R1: the stub ------------------------------------------------------
    def test_real_stub_serves_the_data_files_titles_recordings_and_dates(self):
        rid, gid = self.known
        http = ih.IndexHttp(self.index, work_dir=self.tmp / "cache", mb_data=self.mb)
        plain = ih.IndexHttp(self.index, work_dir=self.tmp / "cache")
        rel = http.get_json(f"https://musicbrainz.org/ws/2/release/{gid}?inc=recordings+artist-credits&fmt=json", "mb")
        tracks = rel["media"][0]["tracks"]
        self.assertEqual([t["title"] for t in tracks], [real_title(rid, 1, i) for i in range(1, 5)])
        self.assertEqual([t["length"] for t in tracks], [200_000, 210_000, 220_000, 230_000])
        self.assertEqual(rel["date"], "1987")
        self.assertEqual(rel["artist-credit"][0]["name"], "Duo Name")
        self.assertEqual(rel["artist-credit"][0]["artist"]["name"], "Person 1")
        dconn = ih.open_real(self.mb)
        recs = [r[0] for r in dconn.execute(
            "SELECT r.gid FROM track t JOIN recording r ON r.id = t.recording JOIN medium m ON m.id = t.medium "
            "WHERE m.release = ? ORDER BY t.position", (rid,))]
        self.assertEqual([t["recording"]["id"] for t in tracks], [str(__import__("uuid").UUID(bytes=b)) for b in recs])
        made_up = plain.release(gid)["media"][0]["tracks"][0]["title"]
        self.assertNotEqual(made_up, real_title(rid, 1, 1))
        # (a track the index has no length for: no track length, the recording's known)
        lost = http.release(self.lost[1])["media"][0]["tracks"]
        self.assertEqual([t["length"] for t in lost], [None] * 4)
        self.assertEqual([t["recording"]["length"] for t in lost], [151_000, 152_000, 153_000, 154_000])
        # (numeric_titles: the real titles with a number first)
        http.numeric_gids = {gid}
        self.assertEqual(http.release(gid)["media"][0]["tracks"][0]["title"], ih.numeric_title(real_title(rid, 1, 1)))
        http.numeric_gids = set()
        # (the group, its releases with tracklists, the artist)
        rg = rel["release-group"]["id"]
        self.assertEqual(http.release_group(rg)["first-release-date"], "1987")
        page = http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rg}&inc=recordings&limit=100&fmt=json",
                             "mb")
        self.assertEqual(page["releases"][0]["media"][0]["tracks"][1]["title"], real_title(rid, 1, 2))
        aid = rel["artist-credit"][0]["artist"]["id"]
        self.assertEqual(http.get_json(f"https://musicbrainz.org/ws/2/artist/{aid}?inc=aliases&fmt=json", "mb")["name"],
                         "Person 1")
        # (the real search sidecar holds the credited artists' own names too)
        self.assertIn(gid, self._search(http, 'release:"Known Album" AND artist:"Person 1"'))
        self.assertNotIn(gid, self._search(plain, 'release:"Known Album" AND artist:"Person 1"'))
        self.assertIn(gid, self._search(plain, 'release:"Known Album" AND artist:"Duo Name"'))
        dconn.close()

    def test_a_hidden_release_is_absent_from_the_real_answers_too(self):
        rid, gid = self.known
        hid = ih.hidden_db_create(self.tmp / "hidden-real.sqlite")
        http = ih.IndexHttp(self.index, work_dir=self.tmp / "cache", hidden_db=hid, mb_data=self.mb)
        rg = http.release(gid)["release-group"]["id"]
        self.assertIsNotNone(http.release_group(rg))
        full = ri.open_index(self.index)
        ih.set_hidden(hid, full, [gid])
        http.reset()
        try:
            self.assertIsNone(http.release(gid))
            self.assertIsNone(http.get_json(f"https://musicbrainz.org/ws/2/release/{gid}?inc=recordings&fmt=json", "mb"))
            self.assertNotIn(gid, self._search(http, 'release:"Known Album" AND artist:"Duo Name"'))
            page = http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rg}&inc=recordings&fmt=json", "mb")
            self.assertEqual(page["releases"], [])
            self.assertIsNone(http.release_group(rg))
            self.assertIsNotNone(ih.real_release(ih.open_real(self.mb), gid))        # (the data file: untouched)
        finally:
            ih.set_hidden(hid, full, [])
            full.close()
        http.reset()
        self.assertIsNotNone(http.release(gid))

    # ---- R2: the files -----------------------------------------------------
    def _disc(self, rel, real=True, name="d"):
        import random
        info = self._info(rel)
        cw = gb.CaseWriter(self.tmp / f"{name}-{int(real)}", random.Random(3), [])
        cw.data = ih.open_real(self.mb) if real else None
        files = cw.disc_files(info, info["media"][0], cw.lib / "Album", "correct", info["title"], 1, cw.year(info),
                              "title", False)
        return cw, info, sorted(files, key=lambda r: Path(r).name)

    def _len(self, p):
        import mutagen
        return int(round(mutagen.File(p).info.length * 1000))

    def test_real_files_carry_the_real_titles_track_artists_and_dates(self):
        import tagio
        cw, info, files = self._disc(self.va, name="va")
        for i, rel in enumerate(files, 1):
            t = tagio.read(cw.dir / rel)
            self.assertEqual(t["title"], [real_title(info["id"], 1, i)])
            self.assertEqual(t["artist"], [f"Singer {i}"])
            self.assertEqual(t["albumartist"], ["Various Artists"])
            self.assertEqual(t["album"], ["Various Hits"])
            self.assertEqual(t["date"], ["1987"])
            self.assertIn(real_title(info["id"], 1, i), rel)
        # (no date in the data: none written; without --real the made-up ones, as gen 5 wrote them)
        cw, info, files = self._disc(self.lost, name="lost")
        self.assertNotIn("date", tagio.read(cw.dir / files[0]))
        cw, info, files = self._disc(self.va, real=False, name="va")
        t = tagio.read(cw.dir / files[0])
        self.assertEqual(t["title"], [ih.release_tracks(info)[(1, 1)][0]])
        self.assertEqual(t["artist"], ["Various Artists"])
        self.assertEqual(t["date"], [str(ih.group_year(info["release_group_gid"], info["gid"]))])

    def test_unknown_lengths_take_the_recording_length_and_random_ones_are_counted(self):
        cw, info, files = self._disc(self.lost, name="lost-len")
        self.assertEqual(info["media"][0]["lengths_ms"], [0] * 4)
        for i, rel in enumerate(files, 1):
            self.assertLessEqual(abs(self._len(cw.dir / rel) - (150_000 + 1000 * i)), 14)
        self.assertEqual(cw.random_files, set())
        cw, _info, files = self._disc(self.lost, real=False, name="lost-len")    # (no data file: random)
        self.assertEqual(cw.random_files, set(files))
        cw, _info, files = self._disc(self.none, name="none-len")                # (no length anywhere)
        self.assertEqual(cw.random_files, set(files))

    def test_a_unit_whose_lengths_are_all_random_is_unreachable(self):
        import random
        side = sqlite3.connect(f"file:{ih.build_sidecar(self.index, self.tmp / 'cache', progress=None)}?mode=ro",
                               uri=True)
        conn = ri.open_index(self.index)
        got = {}
        for name, rel, real in (("lost", self.lost, True), ("lost-plain", self.lost, False), ("none", self.none, True),
                                ("known", self.known, True)):
            cw = gb.CaseWriter(self.tmp / f"unit-{name}", random.Random(7), [])
            cw.data = ih.open_real(self.mb) if real else None
            gb.make_set_case(cw, conn, self._info(rel), random.Random(7), [], "1", side=side)
            gb.mark_random_lengths(cw)
            u = cw.units[0]
            got[name] = (u["random_lengths"], u["unreachable"])
        self.assertEqual(got, {"lost": (0, False), "lost-plain": (4, True), "none": (4, True), "known": (0, False)})
        conn.close()
        side.close()

    # ---- the scorer --------------------------------------------------------
    def _plan(self, d, rid=None, rg=None, status="identified"):
        ch = {"musicbrainz_releasegroupid": [rg]} if rg else {}
        return {"albums": [{"identification": {"status": status, "release_id": rid},
                            "files": [{"src": str(d / "Music/a.flac"), "op": "move", "dst": "/x/A/a.flac",
                                       "changes": ch}]}]}

    def test_an_unreachable_unit_is_reported_apart_never_in_album_pct(self):
        import run_gen_benchmark as rgb
        d = self.tmp / "score-unreachable"
        unit = {"name": "release", "role": "release", "gid": "G1", "group": "RG1", "accept_gids": ["G1"],
                "accept_groups": ["RG1"], "files": {"Music/a.flac": 1}, "keep_together": True,
                "random_lengths": 1, "unreachable": True}
        case = {"units": [unit]}
        r = rgb.score_case(case, d, self._plan(d, status="unresolved"), {"G1": "RG1"}.get)
        u = r["units"][0]
        self.assertEqual((u["outcome"], u["unreachable"], r["case_ok"]), ("unreachable", True, True))
        r.update({"id": "c1", "kind": "set", "seconds": 1.0, "perturbations": []})
        s = rgb.summarize([r])
        self.assertEqual((s["overall"]["known"], s["overall"]["unreachable"]), (0, 1))
        self.assertIsNone(s["overall"]["right_album_pct"])
        self.assertIn("unrch", rgb.table(s))
        # (named right after all: still apart; named WRONG: the case fails)
        r = rgb.score_case(case, d, self._plan(d, "G1"), {"G1": "RG1"}.get)
        self.assertEqual((r["units"][0]["outcome"], r["case_ok"]), ("ok", True))
        r.update({"id": "c1", "kind": "set", "seconds": 1.0, "perturbations": []})
        o = rgb.summarize([r])["overall"]
        self.assertEqual((o["known"], o["unreachable"], o["unreachable_ok"]), (0, 1, 1))
        r = rgb.score_case(case, d, self._plan(d, "G9"), {"G1": "RG1", "G9": "RG9"}.get)
        self.assertFalse(r["case_ok"])
        # (a gen 5 case: no such field - counted as before)
        del unit["unreachable"]
        self.assertFalse(rgb.score_case(case, d, self._plan(d, status="unresolved"), {}.get)["units"][0]["unreachable"])

    def test_a_hidden_pressing_with_only_unrelated_lookalikes_left_is_unknown(self):
        # (decision 20: c0034, c0388, c0998 at seed 11 - the unit's own group all hidden, its accept
        # list only lookalike releases of unrelated groups: nothing claimed is right)
        import run_gen_benchmark as rgb
        d = self.tmp / "score-lookalike"
        unit = {"name": "release", "role": "release", "gid": "G1", "group": "RG1", "accept_gids": [],
                "accept_groups": ["RG1", "RG9"], "pressing_unprovable": True, "own_group_visible": 0,
                "files": {"Music/a.flac": 1}, "keep_together": True}
        case = {"units": [unit], "hidden_gids": ["G1", "G2"]}
        groups = {"G1": "RG1", "G9": "RG9"}
        u = rgb.score_case(case, d, self._plan(d, status="unresolved"), groups.get)["units"][0]
        self.assertEqual((u["unknown"], u["lookalike_only"], u["outcome"]), (True, True, "unknown_ok"))
        u = rgb.score_case(case, d, self._plan(d, None, "RG9"), groups.get)["units"][0]    # (the unrelated group)
        self.assertEqual((u["false_id"], u["outcome"], u["album"]), (True, "false_id", "wrong"))
        # (its own group still there: the album must be found, as before)
        unit["own_group_visible"] = 3
        u = rgb.score_case(case, d, self._plan(d, None, "RG1"), groups.get)["units"][0]
        self.assertEqual((u["unknown"], u["album"], u["pressing"], u["outcome"]), (False, "exact", "album_level", "ok"))
        u = rgb.score_case(case, d, self._plan(d, status="unresolved"), groups.get)["units"][0]
        self.assertEqual(u["outcome"], "joined_unidentified")
        # (an older case without the count: asked of the index, with the case's hidden releases)
        del unit["own_group_visible"]
        asked = []

        def visible(rg, hidden):
            asked.append((rg, sorted(hidden)))
            return 0
        u = rgb.score_case(case, d, self._plan(d, status="unresolved"), groups.get, visible)["units"][0]
        self.assertEqual((u["outcome"], asked[0]), ("unknown_ok", ("RG1", ["G1", "G2"])))
        # (not a hidden pressing: never)
        unit.pop("pressing_unprovable")
        self.assertFalse(rgb.lookalike_only(unit, case, visible))

    # ---- whole runs --------------------------------------------------------
    def test_real_and_plain_runs_hold_the_same_releases_layouts_and_hiding(self):
        idx = gb.build_synthetic_index(self.tmp / "syn.sqlite", seed=3)
        mb = write_mb_data(idx, self.tmp / "syn-mb.sqlite", year=lambda r: 1990 + r % 20)
        a, b = self.tmp / "plain-run", self.tmp / "real-run"
        gb.generate(idx, a, n=14, seed=11, work_dir=self.tmp / "cache", progress=None, perturb="mix")
        gb.generate(idx, b, n=14, seed=11, work_dir=self.tmp / "cache", progress=None, perturb="mix", real=str(mb))
        n_real = 0
        for ca in sorted(x for x in a.iterdir() if x.is_dir()):
            pa = json.loads((ca / "case.json").read_text())
            pb = json.loads((b / ca.name / "case.json").read_text())
            self.assertEqual((pa["gen_version"], pa["real"], pb["real"]), (gb.GEN_VERSION, False, True))
            for k in ("kind", "expect", "layout", "perturbations", "hidden_gids", "audio", "n_files"):
                self.assertEqual(pa[k], pb[k], (ca.name, k))
            self.assertEqual([(u["gid"], u["accept_gids"], len(u["files"])) for u in pa["units"]],
                             [(u["gid"], u["accept_gids"], len(u["files"])) for u in pb["units"]])
            for u in pa["units"]:
                if u["role"] != "foreign":
                    self.assertIn("random_lengths", u)
                if u.get("pressing_unprovable"):
                    self.assertIsInstance(u["own_group_visible"], int)
            n_real += sum(1 for u in pb["units"] for f in u["files"] if "Real Song" in f)
        self.assertGreater(n_real, 10)
        self.assertEqual(json.loads((b / "cases.json").read_text())["real"], str(mb))

    def test_end_to_end_real_run_offline(self):
        if not (ROOT / "plugins_builtin" / "discogs" / "discogs_mapping.py").exists():
            self.skipTest("Discogs Enrichment not found")
        work = self.tmp / "e2e-real"
        work.mkdir()
        idx = gb.build_synthetic_index(work / "index.sqlite", seed=4)
        mb = write_mb_data(idx, work / "mb_data.sqlite", year=lambda r: 2000 + r % 10)
        env = dict(os.environ)
        env.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "run_gen_benchmark.py"), "--index", str(idx),
                            "--n", "5", "--seed", "4", "--real", "--mb-data", str(mb), "--work", str(work)],
                           capture_output=True, text=True, env=env, timeout=240)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        rep = json.loads(sorted(work.glob("report-*-real.json"))[-1].read_text())
        s = rep["summary"]
        self.assertEqual((s["cases"], s["errors"], s["network_attempts"]), (5, 0, 0), r.stdout[-3000:])
        self.assertEqual((s["real"], s["gen_version"], s["wrong_joins"]), (str(mb), gb.GEN_VERSION, 0))
        self.assertIn("unreachable", s["overall"])
        self.assertTrue(list((work / "cache").glob("search-real-*.sqlite")))

    # ---- gen 7: a soundboard of real titles --------------------------------
    def test_a_real_soundboard_carries_the_data_files_titles_and_lengths_none_of_them_has(self):
        import random
        import tagio
        side = sqlite3.connect(f"file:{ih.build_sidecar(self.index, self.tmp / 'cache', progress=None)}?mode=ro",
                               uri=True)
        conn = ri.open_index(self.index)
        seen = set()
        for seed in range(12):
            rng = random.Random(seed)
            cw = gb.CaseWriter(self.tmp / f"sbd-real-{seed}", rng, [gb.SOUNDBOARD])
            cw.data = ih.open_real(self.mb)
            meta = gb.make_soundboard_case(cw, conn, side, gb.Sampler(conn, random.Random(seed)), rng)
            if meta is None:
                continue
            seen.add(meta["layout"]["variant"])
            (u,) = cw.units
            self.assertTrue(u["expect_unknown"])
            # (every version of the titles: the index's lengths and the recordings')
            versions = {}
            for rel in (self.known, self.lost, self.none):
                info = self._info(rel)
                for i, ln in enumerate(info["media"][0]["lengths_ms"], 1):
                    t = real_title(rel[0], 1, i)
                    versions[t] = [x for x in (ln, GenBenchReal.rec_len(rel[0], 1, i, ln)) if x]
            n_songs = 0
            for f in u["files"]:
                t = tagio.read(cw.dir / f)
                self.assertEqual(t["artist"], ["Duo Name"])
                title = t["title"][0]
                if title in gb._BANTER:
                    continue
                n_songs += 1
                self.assertIn(title, versions)
                ln = self._len(cw.dir / f)
                for v in versions[title]:
                    self.assertGreater(abs(ln - v), max(5000, 0.04 * v) - 20, (title, ln, v))
            self.assertEqual(n_songs, meta["layout"]["songs"])
            self.assertTrue(8 <= len(u["files"]) <= 20)
        self.assertIn("plain", seen)
        conn.close()
        side.close()


# --------------------------------------------------------------------------
# Generator version 7 (2026-12-07): --focus boxes (BOX_SHAPES) and the soundboard NEG kind; no
# other case changes
# --------------------------------------------------------------------------

class GenBench7(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tm-genbench7-test-"))
        cls.index = gb.build_synthetic_index(cls.tmp / "index.sqlite", seed=3)
        cls.conn = ri.open_index(cls.index)
        cls.boxes = cls.tmp / "boxes"
        gb.generate(cls.index, cls.boxes, n=30, seed=11, work_dir=cls.tmp / "cache", progress=None, focus="boxes")
        cls.box_cases = [json.loads((d / "case.json").read_text()) for d in sorted(cls.boxes.iterdir())
                         if (d / "case.json").is_file()]

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _info(self, gid):
        return ri.release_info(self.conn, ri.release_id_for_gid(self.conn, gid))

    def _len(self, p):
        import mutagen
        return int(round(mutagen.File(p).info.length * 1000))

    def _shape(self, shape):
        got = [c for c in self.box_cases if c["layout"].get("box_shape") == shape]
        self.assertTrue(got, shape)
        return got

    # ---- B1: --focus boxes ---------------------------------------------------
    def test_focus_boxes_is_boxes_only_every_shape_and_seeded(self):
        self.assertEqual({c["kind"] for c in self.box_cases}, {"box"})
        self.assertEqual({c["layout"]["box_shape"] for c in self.box_cases}, set(gb.BOX_SHAPES))
        for c in self.box_cases:
            self.assertEqual((c["focus"], c["gen_version"]), ("boxes", gb.GEN_VERSION))
            for u in c["units"]:
                if u["role"] != "foreign":
                    self.assertGreaterEqual(len(gb._audio(self._info(u["gid"]))), 2, c["id"])
        again = self.tmp / "boxes-again"
        gb.generate(self.index, again, n=30, seed=11, work_dir=self.tmp / "cache", progress=None, focus="boxes")
        self.assertEqual(_tree(self.boxes), _tree(again))
        other = self.tmp / "boxes-other"
        gb.generate(self.index, other, n=30, seed=12, work_dir=self.tmp / "cache", progress=None, focus="boxes")
        self.assertNotEqual(_tree(self.boxes), _tree(other))
        self.assertEqual(json.loads((self.boxes / "cases.json").read_text())["focus"], "boxes")
        with self.assertRaises(SystemExit):
            gb.Gen(self.index, 3, seed=1, perturb="not_in_db", work_dir=self.tmp / "cache", progress=None, focus="boxes")
        with self.assertRaises(SystemExit):
            gb.Gen(self.index, 3, seed=1, work_dir=self.tmp / "cache", progress=None, focus="singles")

    def test_large_and_partial_boxes(self):
        for c in self._shape("large"):
            (u,) = [u for u in c["units"] if u["role"] != "foreign"]
            info = self._info(u["gid"])
            self.assertTrue(10 <= len(gb._audio(info)) <= 50)
            self.assertEqual(set(u["files"].values()), {m["position"] for m in gb._audio(info)})
            self.assertEqual(c["expect"], "one_album")
            self.assertIn(u["gid"], u["accept_gids"])
        for c in self._shape("partial"):
            (u,) = [u for u in c["units"] if u["role"] != "foreign"]
            info = self._info(u["gid"])
            pos = {m["position"] for m in gb._audio(info)}
            kept = set(c["layout"]["kept_discs"])
            self.assertTrue(len(pos) >= 4 and 2 <= len(kept) < len(pos))
            self.assertEqual(set(u["files"].values()), kept)
            self.assertEqual(set(c["layout"]["missing_discs"]), pos - kept)
            self.assertEqual(c["expect"], "one_album_partial")
            self.assertIn(u["gid"], u["accept_gids"])

    def test_original_albums_box_is_named_and_tagged_after_its_albums_and_expects_the_box(self):
        import tagio
        for c in self._shape("original_albums"):
            (u,) = c["units"]
            info = self._info(u["gid"])
            self.assertEqual(c["expect"], "one_album")
            self.assertIn(u["gid"], u["accept_gids"])
            self.assertTrue(u["check_discs"])
            folders = c["layout"]["disc_folders"]
            self.assertGreaterEqual(sum(1 for d in folders if d["original"]), max(2, (len(folders) + 1) // 2))
            # (each original album one disc's: one album's mixes on three discs is no box of albums)
            groups = [self._info(d["original"])["release_group_gid"] for d in folders if d["original"]]
            self.assertEqual(len(groups), len(set(groups)), c["id"])
            for d in folders:
                files = sorted((f for f, p in u["files"].items() if p == d["position"]), key=lambda f: Path(f).name)
                self.assertTrue(files)
                self.assertEqual({Path(f).parent.name for f in files}, {d["folder"]})
                self.assertEqual(Path(files[0]).parent.parent.name, c["layout"]["parent_name"])
                self.assertIn(info["title"], c["layout"]["parent_name"])
                if not d["original"]:
                    continue
                o = self._info(d["original"])
                self.assertEqual((o["artist"], len(gb._audio(o)), o["media"][0]["position"]), (info["artist"], 1, 1))
                self.assertNotEqual(o["release_group_gid"], info["release_group_gid"])
                year = ih.group_year(o["release_group_gid"], o["gid"])
                self.assertEqual(d["folder"], gb.safe(f"{year} - {o['title']}"))
                t = tagio.read(self.boxes / c["id"] / files[0])
                self.assertEqual((t["album"], t["date"], t["artist"]), ([o["title"]], [str(year)], [info["artist"]]))
                self.assertNotIn("discnumber", t)
                got = [self._len(self.boxes / c["id"] / f) for f in files]
                want = o["media"][0]["lengths_ms"]
                self.assertTrue(all(abs(g - w) <= 20 for g, w in zip(got, want)), (got, want))

    def test_discogs_only_box_is_hidden_and_unknown(self):
        for c in self._shape("discogs_only"):
            (u,) = [u for u in c["units"] if u["role"] != "foreign"]
            self.assertGreaterEqual(len(gb._audio(self._info(u["gid"]))), 3)
            self.assertIn(u["gid"], c["hidden_gids"])
            self.assertTrue(u["expect_unknown"])
            if "discogs_only" in c["perturbations"]:
                self.assertTrue(u["discogs_ids"])
            else:
                self.assertIn("not_in_db", c["perturbations"])

    def test_a_box_disc_alone_in_a_neutral_folder(self):
        for c in self._shape("disc_alone"):
            (u,) = c["units"]
            info = self._info(u["gid"])
            self.assertGreaterEqual(len(gb._audio(info)), 3)
            (pos,) = set(u["files"].values())
            self.assertEqual(pos, c["layout"]["disc"])
            m = next(m for m in info["media"] if m["position"] == pos)
            self.assertEqual(len(u["files"]), m["track_count"])
            self.assertEqual({Path(f).parent.name for f in u["files"]}, {c["layout"]["parent_name"]})
            self.assertIn(c["layout"]["parent_name"], gb._NEUTRAL)
            self.assertEqual((c["expect"], u["check_discs"], u["must_join"]), ("one_album_partial", False, True))
            self.assertIn(u["gid"], u["accept_gids"])
            self.assertIn(info["release_group_gid"], u["accept_groups"])

    def test_two_boxes_of_one_artist_side_by_side_must_not_join(self):
        import run_gen_benchmark as rgb
        for c in self._shape("two_boxes"):
            us = [u for u in c["units"] if u["role"] != "foreign"]
            self.assertEqual(len(us), 2)
            a, b = (self._info(u["gid"]) for u in us)
            self.assertEqual(a["artist"], b["artist"])
            self.assertNotEqual(a["release_group_gid"], b["release_group_gid"])
            self.assertEqual(c["expect"], "separate")
            tops = [{Path(f).parts[1 if c["layout"]["parent"] == "side" else 2] for f in u["files"]} for u in us]
            self.assertTrue(all(len(t) == 1 for t in tops) and tops[0] != tops[1], tops)
            # (one plan album of both: a wrong join)
            d = self.boxes / c["id"]
            plan = {"albums": [{"identification": {"status": "unresolved"},
                                "files": [{"src": str(d / f), "op": "stay", "dst": str(d / f), "changes": {}}
                                          for u in us for f in u["files"]]}]}
            self.assertEqual(rgb.score_case(c, d, plan)["wrong_joins"], 1)

    def test_scoring_reports_each_box_shape(self):
        import run_gen_benchmark as rgb
        rs = []
        for k, c in enumerate(self.box_cases[:8]):
            rs.append({"id": c["id"], "kind": c["kind"], "layout": c["layout"], "perturbations": c["perturbations"],
                       "case_ok": k % 2 == 0, "wrong_joins": 0, "wrong_moves": 0, "seconds": 1.0, "units": [],
                       "units_must_join": 0, "joined_ok": 0, "release_ok": 0, "discs_checked": 0, "discs_ok": 0,
                       "held": 0})
        s = rgb.summarize(rs)
        shapes = {c["layout"]["box_shape"] for c in self.box_cases[:8]}
        self.assertEqual(set(s["by_shape"]), shapes)
        self.assertEqual(sum(b["cases"] for b in s["by_shape"].values()), 8)
        self.assertTrue(all(k.startswith("box:") for k in s["by_kind"]))
        t = rgb.table(s)
        self.assertIn("box shape", t)
        for sh in shapes:
            self.assertIn(sh, t)
        plain = dict(s)
        plain.pop("by_shape")
        self.assertNotIn("box shape", rgb.table(plain))

    # ---- S1: soundboards -----------------------------------------------------
    def test_soundboard_is_a_live_show_of_a_real_artist_and_unknown(self):
        import re
        import tagio
        out = self.tmp / "sbd"
        gb.generate(self.index, out, n=12, seed=5, work_dir=self.tmp / "cache", progress=None, perturb="soundboard")
        cases = [json.loads((d / "case.json").read_text()) for d in sorted(out.iterdir()) if (d / "case.json").is_file()]
        self.assertEqual(len(cases), 12)
        variants = set()
        for c in cases:
            self.assertEqual((c["kind"], c["expect"], c["perturbations"], c["hidden_gids"]),
                             ("soundboard", "unknown", ["soundboard"], []))
            (u,) = c["units"]
            self.assertTrue(u["expect_unknown"])
            self.assertEqual((u["accept_gids"], u["accept_groups"]), ([], []))
            self.assertTrue(8 <= len(u["files"]) <= 20, c["id"])
            r, lay = c["release"], c["layout"]
            variants.add(lay["variant"])
            # (every version of the titles the sources hold - the stub's titles)
            versions, live_titles = {}, set()
            for g in r["sources"]:
                info = self._info(g)
                names = ih.release_tracks(info)
                for m in gb._audio(info):
                    for i, ln in enumerate(m["lengths_ms"], 1):
                        t = names[(m["position"], i)][0]
                        versions.setdefault(t, []).extend([ln] if ln else [])
                        if g == r["live_gid"]:
                            live_titles.add(t)
            songs, lens = [], []
            for f in sorted(u["files"], key=lambda f: Path(f).name):
                t = tagio.read(out / c["id"] / f)
                self.assertEqual((t["artist"], t["album"]), ([r["artist"]], [lay["album_tag"]]))
                self.assertRegex(lay["album_tag"], r"^(\d{4}-\d\d-\d\d .+, .+|Live at .+ \d{4})$")
                ln = self._len(out / c["id"] / f)
                lens.append(ln)
                title = t["title"][0]
                if title in gb._BANTER:
                    self.assertTrue(30_000 - 20 <= ln <= 180_000 + 20)
                    continue
                songs.append(title)
                self.assertIn(title, versions)
                for v in versions[title]:
                    self.assertGreater(abs(ln - v), max(5000, 0.04 * v) - 20, (c["id"], title, ln, v))
            self.assertEqual(sorted(songs), sorted(r["songs"]))
            self.assertEqual(len(set(songs)), len(songs))
            self.assertEqual(len(songs) + lay["banter"], len(u["files"]))
            if lay["variant"] == "official_live":
                self.assertEqual(u["gid"], r["live_gid"])
                self.assertTrue(set(songs) <= live_titles)
                self.assertIsNotNone(ri.release_id_for_gid(self.conn, r["live_gid"]))    # (the trap: in the index)
            else:
                self.assertIsNone(u["gid"])
            parent = Path(next(iter(u["files"])))
            name = parent.parent.name
            self.assertTrue(name.endswith(" (SBD)") or name.endswith(" [Soundboard]")
                            or re.match(r"^\d{4}-\d\d-\d\d ", name), name)
            self.assertFalse([x for x in ri.releases_for_discs(self.conn, [lens], partial_limit=0) if x["kind"] == "whole"])
        self.assertEqual(variants, {"plain", "official_live"})

    def test_scoring_a_soundboard(self):
        import run_gen_benchmark as rgb
        d = self.tmp / "score-sbd"
        case = {"units": [gb._unknown_unit("soundboard", {"Music/a.flac": 1}, "G1", "RG1")]}

        def plan(rid, rg=None, status="identified"):
            ch = {"musicbrainz_releasegroupid": [rg]} if rg else {}
            return {"albums": [{"identification": {"status": status, "release_id": rid},
                                "files": [{"src": str(d / "Music/a.flac"), "op": "stay", "dst": str(d / "Music/a.flac"),
                                           "changes": ch}]}]}
        u = lambda p: rgb.score_case(case, d, p, {"G1": "RG1"}.get)["units"][0]    # noqa: E731
        self.assertEqual(u(plan("G1"))["outcome"], "false_id")               # (the official live album: a claim)
        self.assertEqual(u(plan(None, "RG1"))["outcome"], "false_id")
        self.assertEqual(u(plan(None, None, "unresolved"))["outcome"], "unknown_ok")

    def test_mix_adds_a_few_soundboards_and_leaves_every_other_case_as_it_was(self):
        g = gb.Gen(self.index, 1000, seed=11, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        share = gb.SOUNDBOARD_SHARE
        try:
            gb.SOUNDBOARD_SHARE = 0.0
            g0 = gb.Gen(self.index, 1000, seed=11, perturb="mix", work_dir=self.tmp / "cache", progress=None)
        finally:
            gb.SOUNDBOARD_SHARE = share
        sbd = [i for i, k in enumerate(g.kinds) if k[0] == gb.SOUNDBOARD]
        self.assertTrue(5 <= len(sbd) <= 40, len(sbd))
        for i in range(1000):
            if i in sbd:                                  # (only a plain mix case: never a review or NEG kind)
                self.assertEqual(g.perturbations(i), [gb.SOUNDBOARD])
                self.assertNotIn(i, g0.extra)
                self.assertEqual(g0.kinds[i][0], gb.plan_mix(1000, __import__("random").Random(11))[i][0])
            else:
                self.assertEqual((g.kinds[i], g.perturbations(i)), (g0.kinds[i], g0.perturbations(i)))
        g.close()
        g0.close()
        # (no --focus and no mix: no box, no soundboard)
        g = gb.Gen(self.index, 200, seed=11, work_dir=self.tmp / "cache", progress=None)
        self.assertFalse({k[0] for k in g.kinds} & {"box", gb.SOUNDBOARD})
        g.close()

    def test_end_to_end_box_focus_run_offline(self):
        if not (ROOT / "plugins_builtin" / "discogs" / "discogs_mapping.py").exists():
            self.skipTest("Discogs Enrichment not found")
        work = self.tmp / "e2e-boxes"
        work.mkdir()
        idx = work / "index.sqlite"
        shutil.copy(self.index, idx)
        env = dict(os.environ)
        env.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "run_gen_benchmark.py"), "--index", str(idx),
                            "--n", "6", "--seed", "11", "--focus", "boxes", "--work", str(work)],
                           capture_output=True, text=True, env=env, timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        rep = json.loads(sorted(work.glob("report-*-boxes.json"))[-1].read_text())
        s = rep["summary"]
        self.assertEqual((s["cases"], s["errors"], s["network_attempts"], s["focus"]), (6, 0, 0, "boxes"),
                         r.stdout[-3000:])
        self.assertTrue(s["by_shape"])
        self.assertIn("box shape", r.stdout)


class ScoreEveryPieceAndTwins(unittest.TestCase):
    """2026-12-08 (ARCHITECTURE_V2 6 decision 40): an unknown unit is judged on every piece of it,
    not only the piece holding most of its files; a claim whose every disc is a disc of the hidden
    release is CONTAINED, counted apart; a not_in_db / discogs_only release hides its album's other
    database entries (same title, artist credit and disc layout) too."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="tm-score-pieces-"))

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def case(self):
        u = {"name": "release", "role": "release", "gid": "BOX", "group": "RGBOX", "accept_gids": [],
             "accept_groups": [], "containing_gids": [], "keep_together": True, "must_join": True,
             "check_discs": False, "expect_unknown": True,
             "files": {"Music/Box/CD1/a.flac": 1, "Music/Box/CD1/b.flac": 1, "Music/Box/CD2/c.flac": 2}}
        return {"units": [u]}

    def plan(self, small):
        d = self.d

        def fe(rel):
            return {"src": str(d / rel), "op": "stay", "dst": str(d / rel), "changes": {}}
        return {"albums": [
            {"identification": {"status": "unresolved"}, "files": [fe("Music/Box/CD1/a.flac"), fe("Music/Box/CD1/b.flac")]},
            {"identification": small, "files": [fe("Music/Box/CD2/c.flac")]}]}

    def test_every_piece_of_an_unknown_unit_is_judged(self):
        import run_gen_benchmark as rgb
        u = rgb.score_case(self.case(), self.d, self.plan({"status": "identified", "release_id": "G9"}),
                           {"G9": "RG9"}.get)["units"][0]
        self.assertTrue(u["false_id"])                   # (before: only the unresolved main piece was read)
        self.assertEqual(u["outcome"], "false_id")
        u = rgb.score_case(self.case(), self.d, self.plan({"status": "unresolved"}), {}.get)["units"][0]
        self.assertFalse(u["false_id"])

    def test_a_claim_inside_the_hidden_release_is_contained_apart(self):
        import run_gen_benchmark as rgb
        inside = lambda rid, rg, u: rid == "G2"          # noqa: E731
        p = self.plan({"status": "identified", "release_id": "G2"})
        u = rgb.score_case(self.case(), self.d, p, {"G2": "RG2"}.get, None, inside)["units"][0]
        self.assertEqual((u["false_id"], u["contained_id"], u["outcome"]), (False, True, "contained_id"))
        p = self.plan({"status": "identified", "release_id": "G3"})
        u = rgb.score_case(self.case(), self.d, p, {"G3": "RG3"}.get, None, inside)["units"][0]
        self.assertEqual((u["false_id"], u["contained_id"]), (True, False))
        b = rgb._bucket()
        rgb._add(b, {"case_ok": False, "wrong_joins": 0, "wrong_moves": 0, "seconds": 0,
                     "units": [dict(u, contained_id=True, false_id=False)]})
        self.assertEqual((b["contained_id"], b["false_id"], b["unknown_ok"]), (1, 0, 0))

    def test_discs_within(self):
        import run_gen_benchmark as rgb
        box = [[100000, 200000], [150000, 150000, 90000], [60000]]
        self.assertTrue(rgb.discs_within([[60500], [101000, 199000]], box))
        self.assertFalse(rgb.discs_within([[60000], [60000]], box))          # (one disc twice: no)
        self.assertFalse(rgb.discs_within([[100000, 210000]], box))          # (a length 10 s off)
        self.assertFalse(rgb.discs_within([[0, 200000]], box))               # (a length unknown: no proof)
        self.assertFalse(rgb.discs_within(box + [[1000]], box))              # (a superset)

    def test_twins_of_an_unknown_release_are_found(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript("""
            CREATE TABLE release (id INTEGER PRIMARY KEY, gid TEXT, title TEXT, artist_credit_name TEXT);
            CREATE TABLE medium (release INTEGER, position INTEGER, track_count INTEGER, is_audio INTEGER);""")
        side = sqlite3.connect(":memory:")
        side.execute("CREATE VIRTUAL TABLE fts USING fts5(title, artist, tokenize='unicode61 remove_diacritics 2')")
        rows = [(1, "BOX", "The CD Singles", "Band Q", (3, 4)), (2, "TWIN", "The CD Singles", "Band Q", (3, 4)),
                (3, "OTHER LAYOUT", "The CD Singles", "Band Q", (3, 5)),
                (4, "OTHER ARTIST", "The CD Singles", "Band R", (3, 4)),
                (5, "LONGER TITLE", "The CD Singles Vol. 2", "Band Q", (3, 4))]
        for i, gid, t, a, tcs in rows:
            conn.execute("INSERT INTO release VALUES (?, ?, ?, ?)", (i, gid, t, a))
            side.execute("INSERT INTO fts (rowid, title, artist) VALUES (?, ?, ?)", (i, t, a))
            for pos, tc in enumerate(tcs, 1):
                conn.execute("INSERT INTO medium VALUES (?, ?, ?, 1)", (i, pos, tc))
        info = {"gid": "BOX", "title": "The CD Singles", "artist": "Band Q",
                "media": [{"position": 1, "track_count": 3, "is_audio": True},
                          {"position": 2, "track_count": 4, "is_audio": True}]}
        self.assertEqual(gb.twins(conn, side, info), ["TWIN"])


if __name__ == "__main__":
    unittest.main()
