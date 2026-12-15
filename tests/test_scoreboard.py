# tools/scoreboard.py: the fixed accuracy scoreboard - the extra expectations of a real case
# (pressing tier, key tags, destination), an unlabelled box counted as unproven, the comparison
# with the previous run (regressions first) and the totals against the owner's target.
# Synthetic data only: no library, no network, no planning.
import os as _os
import tempfile as _tempfile

_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
_os.environ["XDG_DATA_HOME"] = _tempfile.mkdtemp(prefix="tm-data-")
_os.environ["TAGMENDER_SCOREBOARD_HOME"] = _tempfile.mkdtemp(prefix="tm-scoreboard-")

import json  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import replay_lib as rl  # noqa: E402
import scoreboard as sb  # noqa: E402

root_of = rl._dst_root          # (what real_test._root uses for a planned file's folder: disc folders folded)


def fe(rel, dst, **sets):
    return {"rel": rel, "dst": dst, "set": {k: [v] for k, v in sets.items()}}


def result(right_as_is=True, right_no_ids=True, files=None, truth=None, status="ok"):
    files = files or []
    def var(right):
        return {"score": {"right": right, "groups": [{"verdict": "right_release" if right else "WRONG",
                                                      "detail": "" if right else "a different album"}]},
                "brief": {"albums": [{"files": files}]}}
    return {"status": status, "truth": truth if truth is not None else [{"named": True}],
            "variants": {"as_is": var(right_as_is), "no_ids": var(right_no_ids)}}


class CheckExpect(unittest.TestCase):
    files = [fe("CD1/01.flac", "DEST/Nektar/Remember The Future/CD1/01.flac", tagmender_pressing="proven",
                album="Remember the Future"),
             fe("CD2/01.flac", "DEST/Nektar/Remember The Future/CD2/01.flac", tagmender_pressing="proven",
                album="Remember the Future")]

    def test_all_hold(self):
        exp = {"pressing": "proven", "tags": {"album": "remember  the future"}, "path": "Nektar/Remember The Future"}
        self.assertEqual(sb.check_expect(exp, self.files, {}, "as_is", root_of), [])

    def test_pressing_differs(self):
        fails = sb.check_expect({"pressing": "original"}, self.files, {}, "as_is", root_of)
        self.assertEqual(fails, ["pressing proven, expected original"])

    def test_proven_is_resolved_on_an_exact_release(self):
        # (plan.py writes no TAGMENDER_PRESSING for "proven": TAGMENDER=Resolved on an exact release says it)
        files = [dict(fe("a.flac", "SRC/a.flac", tagmender="Resolved"), _tier="exact")]
        self.assertEqual(sb.check_expect({"pressing": "proven"}, files, {}, "as_is", root_of), [])
        files = [dict(fe("a.flac", "SRC/a.flac", tagmender="Partial"), _tier="album_only")]
        self.assertEqual(sb.check_expect({"pressing": "original"}, files, {}, "as_is", root_of), [])
        files = [dict(fe("a.flac", "SRC/a.flac", tagmender="Resolved"), _tier="recording")]
        self.assertEqual(sb.check_expect({"pressing": "proven"}, files, {}, "as_is", root_of),
                         ["pressing -, expected proven"])

    def test_tag_falls_back_to_the_files_own_value(self):
        files = [{"rel": "a.flac", "dst": "SRC/a.flac", "set": {}}]
        now = {"a.flac": {"album": ["Own Title"], "tagmender_pressing": ["catalogue"]}}
        self.assertEqual(sb.check_expect({"tags": {"album": "Own Title"}, "pressing": "catalogue"},
                                         files, now, "as_is", root_of), [])
        # no_ids: TagMender's marks were taken off before planning - the file's old mark is no answer
        self.assertEqual(sb.check_expect({"pressing": "catalogue"}, files, now, "no_ids", root_of),
                         ["pressing -, expected catalogue"])

    def test_wrong_folder(self):
        files = self.files[:1] + [fe("CD2/01.flac", "DEST/Nektar/Other/01.flac")]
        fails = sb.check_expect({"path": "Nektar/Remember The Future"}, files, {}, "as_is", root_of)
        self.assertEqual(len(fails), 1)
        self.assertIn("DEST/Nektar/Other", fails[0])

    def test_in_place(self):
        files = [fe("a.flac", "SRC/a.flac")]
        self.assertEqual(sb.check_expect({"path": "in_place"}, files, {}, "as_is", root_of), [])

    def test_nothing_planned_with_expectations_fails(self):
        self.assertEqual(sb.check_expect({"pressing": "proven"}, [], {}, "as_is", root_of),
                         ["no file of it planned"])


class JudgeReal(unittest.TestCase):
    def test_right_in_both_variants_passes(self):
        v = sb.judge_real({"folder": "/x", "kind": "box"}, result(), {}, root_of)
        self.assertTrue(v["pass"])

    def test_no_ids_wrong_fails(self):
        v = sb.judge_real({"folder": "/x", "kind": "box"}, result(right_no_ids=False), {}, root_of)
        self.assertFalse(v["pass"])
        self.assertTrue(v["why"][0].startswith("no_ids: WRONG"))

    def test_only_the_listed_variants_count(self):
        v = sb.judge_real({"folder": "/x", "kind": "box", "variants": ["as_is"]},
                          result(right_no_ids=False), {}, root_of)
        self.assertTrue(v["pass"])

    def test_unlabelled_box_is_unproven_even_when_scored(self):
        v = sb.judge_real({"folder": "/x", "kind": "box"}, result(truth=[{"named": False}]), {}, root_of)
        self.assertFalse(v["pass"])
        self.assertEqual(v["status"], "unlabelled")

    def test_researched_none_is_labelled(self):
        v = sb.judge_real({"folder": "/x", "kind": "box"},
                          result(truth=[{"named": False, "expect_none": True}]), {}, root_of)
        self.assertTrue(v["pass"])

    def test_error_fails(self):
        v = sb.judge_real({"folder": "/x"}, {"status": "error", "error": "boom"}, {}, root_of)
        self.assertEqual((v["pass"], v["status"]), (False, "error"))

    def test_expectation_failure_fails_a_right_release(self):
        files = [fe("a.flac", "DEST/A/B/a.flac", tagmender_pressing="original")]
        v = sb.judge_real({"folder": "/x", "expect": {"pressing": "proven"}}, result(files=files), {}, root_of)
        self.assertFalse(v["pass"])
        self.assertIn("pressing original, expected proven", v["why"][0])


class CompareAndTotals(unittest.TestCase):
    def run_of(self, rid, real, gen):
        return {"id": rid, "finished": "x",
                "real": {"library": {"cases": {k: {"pass": p} for k, p in real.items()}}},
                "gen": {"mix": {"cases": {k: {"pass": p} for k, p in gen.items()}}}}

    def test_regressions_fixed_new(self):
        prev = self.run_of("1", {"a": True, "b": False}, {"c1": True})
        cur = self.run_of("2", {"a": False, "b": True, "n": True}, {"c1": True})
        c = sb.compare(prev, cur)
        self.assertEqual(c["regressions"], ["real/library/a"])
        self.assertEqual(c["fixed"], ["real/library/b"])
        self.assertEqual(c["new"], ["real/library/n"])

    def test_first_run_is_the_baseline(self):
        c = sb.compare(None, self.run_of("1", {"a": True}, {}))
        self.assertEqual((c["against"], c["regressions"]), (None, []))

    def test_totals_against_target(self):
        t = sb.totals(self.run_of("1", {"a": True, "b": False}, {"c1": True}), {"real": 0.99})
        self.assertEqual(t["real"], {"passed": 1, "cases": 2, "pct": 50.0, "target_pct": 99.0, "done": False})
        self.assertIsNone(t["gen"]["done"])

    def test_previous_run_skips_unfinished(self):
        d = Path(_tempfile.mkdtemp(prefix="tm-runs-"))
        (d / "20260101-000000.json").write_text(json.dumps({"id": "20260101-000000", "finished": "x"}))
        (d / "20260102-000000.json").write_text(json.dumps({"id": "20260102-000000"}))
        self.assertEqual(sb.previous_run(d)["id"], "20260101-000000")
        self.assertIsNone(sb.previous_run(d, before="20260101-000000"))


class LoadCases(unittest.TestCase):
    def test_duplicate_and_kind_refused(self):
        p = Path(_tempfile.mkdtemp(prefix="tm-cases-")) / "cases.json"
        p.write_text(json.dumps({"real": [{"folder": "/a"}, {"folder": "/a"}]}))
        with self.assertRaises(SystemExit):
            sb.load_cases(p)
        p.write_text(json.dumps({"real": [{"folder": "/a", "kind": "album"}]}))
        with self.assertRaises(SystemExit):
            sb.load_cases(p)


if __name__ == "__main__":
    unittest.main()
