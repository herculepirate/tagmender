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


if __name__ == "__main__":
    unittest.main()
