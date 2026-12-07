"""Decision 22 step 1: the alignment gate - does the Picard plugin choose what TagMender chooses?

tools/align_run.py's compare() on synthetic rows: "agree" is the same MusicBrainz AND Discogs
release, the same tier, the same pressing label (proven | catalogue | original) and, both proven,
the same proof rank (disc ID 3, barcode 2, catalogue number 1); an album with a recording miss on
either side, or a plugin path the run does not model, is inconclusive - never agree or disagree.

The gate: every replay case recorded on this computer (~/.local/share/tagmender/benchmark/replay/
cases; none in CI - skipped, said so) is planned by TagMender and decided by the plugin, offline,
from its recording (align_run.run_cases, --isolated: the case's own saved settings, never this
computer's); on every album whose recording is complete, each field that differs must be listed in
tests/known_alignment_differences.json, and each entry listed must still differ (the list only
shrinks). Needs the plugin's folder beside the repository (or TAGMENDER_ALIGN_PLUGIN). It takes
many minutes (a case's plan alone can take longer than the runner's 300 s per file), so it runs
only when asked: TAGMENDER_ALIGN_GATE=1 ./run_tests.sh --timeout 3600 tests/test_alignment_gate.py
(TAGMENDER_ALIGN_JOBS: cases side by side, default half the processors).
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))

import align_run as ar  # noqa: E402  (tools/replay_run: its own XDG folders, sockets refused)

KNOWN = ROOT / "tests" / "known_alignment_differences.json"
CASES = ar._HOME / "cases"


def tm_row(**kw):
    row = {"tier": "exact", "pressing": "proven", "proof": 2, "mb": "mb-1", "discogs": "123", "paths": []}
    row.update(kw)
    return row


def pl_row(**kw):
    row = {"outcome": "auto", "proof": 2, "mb": "mb-1", "discogs": "123", "misses": []}
    row.update(kw)
    return row


class Compare(unittest.TestCase):
    def test_the_same_releases_tier_pressing_and_proof_agree(self):
        got = ar.compare(tm_row(), pl_row())
        self.assertEqual(got["verdict"], "agree", got)
        self.assertEqual(got["differs"], [])
        self.assertEqual(got["fields"]["proof"], "agree")

    def test_a_discogs_id_written_r123_is_the_same_release(self):
        self.assertEqual(ar.compare(tm_row(discogs="r123"), pl_row(discogs="[r123]"))["verdict"], "agree")

    def test_no_release_on_either_side_agrees(self):
        got = ar.compare(tm_row(tier="unresolved", pressing="", proof=None, mb="", discogs=""),
                         pl_row(outcome="nomatch", mb="", discogs="", proof=0))
        self.assertEqual(got["verdict"], "agree", got)
        self.assertEqual(got["fields"]["proof"], "n/a")

    def test_another_musicbrainz_release_disagrees(self):
        got = ar.compare(tm_row(), pl_row(mb="mb-2"))
        self.assertEqual((got["verdict"], got["differs"]), ("disagree", ["musicbrainz"]))

    def test_another_discogs_release_disagrees_though_musicbrainz_agrees(self):
        got = ar.compare(tm_row(), pl_row(discogs="456"))
        self.assertEqual((got["verdict"], got["differs"]), ("disagree", ["discogs"]))

    def test_a_discogs_release_on_one_side_only_disagrees(self):
        got = ar.compare(tm_row(discogs=""), pl_row())
        self.assertEqual(got["differs"], ["discogs"])

    def test_the_plugins_likely_pick_is_a_catalogue_pressing(self):
        got = ar.compare(tm_row(pressing="catalogue", proof=1), pl_row(outcome="likely", proof=1))
        self.assertEqual(got["verdict"], "agree", got)
        got = ar.compare(tm_row(pressing="proven", proof=1), pl_row(outcome="likely", proof=1))
        self.assertEqual(got["differs"], ["pressing"])

    def test_a_tier_or_pressing_label_apart_disagrees(self):
        got = ar.compare(tm_row(tier="album_only", pressing="original", proof=None),
                         pl_row(outcome="auto"))
        self.assertEqual(got["differs"], ["tier", "pressing"])
        got = ar.compare(tm_row(tier="partial", pressing="original", proof=None, discogs=""),
                         pl_row(outcome="album_only", discogs=""))
        self.assertEqual(got["differs"], ["tier"])

    def test_both_proven_by_another_rank_disagree_on_the_proof(self):
        got = ar.compare(tm_row(proof=3), pl_row(outcome="disc_id", proof=2))
        self.assertEqual((got["verdict"], got["differs"]), ("disagree", ["proof"]))

    def test_the_proof_is_compared_only_when_both_prove_the_pressing(self):
        got = ar.compare(tm_row(pressing="catalogue", proof=1), pl_row(outcome="likely", proof=2))
        self.assertEqual(got["fields"]["proof"], "n/a")
        self.assertEqual(got["verdict"], "agree")

    def test_tagmenders_rank_not_found_is_unknown_not_a_disagreement(self):
        got = ar.compare(tm_row(proof=None), pl_row())
        self.assertEqual((got["fields"]["proof"], got["verdict"]), ("unknown", "agree"))

    def test_a_recording_miss_on_either_side_is_inconclusive_whatever_differs(self):
        got = ar.compare(tm_row(), pl_row(mb="other"), tm_misses=1)
        self.assertEqual(got["verdict"], "inconclusive")
        self.assertIn("TagMender 1", got["why"])
        got = ar.compare(tm_row(), pl_row(misses=["discogs https://..."]))
        self.assertEqual(got["verdict"], "inconclusive")
        got = ar.compare(tm_row(), pl_row(), tm_misses=2)
        self.assertEqual(got["verdict"], "inconclusive")       # (never "agree" either)

    def test_a_plugin_path_not_modelled_is_inconclusive(self):
        for outcome in ("no_copy_evidence", "no_folder", "error", "something new"):
            with self.subTest(outcome=outcome):
                self.assertEqual(ar.compare(tm_row(), pl_row(outcome=outcome))["verdict"], "inconclusive")


def case(name, *albums):
    return {"case": name, "id": name, "albums": [
        {"album": a, "tagmender": {}, "plugin": {}, "compare": cmp_} for a, cmp_ in albums]}


DIS = {"verdict": "disagree", "differs": ["discogs"]}
AGREE = {"verdict": "agree", "differs": []}
INC = {"verdict": "inconclusive", "differs": ["discogs"]}


class Gate(unittest.TestCase):
    def known(self, *keys):
        return [{"case": c, "album": a, "field": f, "rule": "DGL-1", "reason": "test"} for c, a, f in keys]

    def test_a_listed_disagreement_passes_an_unlisted_one_fails(self):
        res = [case("c1", ("a/1.flac", DIS)), case("c2", ("b/1.flac", DIS))]
        got = ar.gate_problems(res, self.known(("c1", "a/1.flac", "discogs")))
        self.assertEqual(len(got), 1, got)
        self.assertTrue(got[0].startswith("new disagreement: c2 / b/1.flac / discogs"), got)

    def test_a_stale_entry_fails_the_list_only_shrinks(self):
        res = [case("c1", ("a/1.flac", AGREE))]
        got = ar.gate_problems(res, self.known(("c1", "a/1.flac", "discogs")))
        self.assertEqual(len(got), 1, got)
        self.assertIn("now agree", got[0])
        got = ar.gate_problems(res, self.known(("c1", "gone/1.flac", "tier")))
        self.assertIn("no such album now", got[0])

    def test_inconclusive_albums_and_cases_not_run_are_not_judged(self):
        res = [case("c1", ("a/1.flac", INC))]
        self.assertEqual(ar.gate_problems(res, self.known(("c1", "a/1.flac", "discogs"),
                                                         ("elsewhere", "x/1.flac", "tier"))), [])

    def test_the_known_list_is_well_formed(self):
        known = json.loads(KNOWN.read_text(encoding="utf-8"))
        self.assertIsInstance(known, list)
        keys = set()
        for k in known:
            self.assertEqual(set(k), {"case", "album", "field", "rule", "reason"}, k)
            self.assertIn(k["field"], ar.FIELDS, k)
            self.assertTrue(k["reason"].strip(), k)
            key = (k["case"], k["album"], k["field"])
            self.assertNotIn(key, keys, f"listed twice: {key}")
            keys.add(key)


class AlignmentGate(unittest.TestCase):
    """The replay cases, both sides, against the known-differences list (decision 4: a new
    disagreement blocks a release)."""

    def test_no_new_disagreement_and_no_stale_entry(self):
        cdirs = ar.case_dirs()
        if not cdirs:
            self.skipTest(f"no replay cases recorded at {CASES} (CI has none): the alignment gate is not run")
        if os.environ.get("TAGMENDER_ALIGN_GATE") != "1":
            # (the slowest recorded case alone plans for far longer than the runner's 300 s per file)
            self.skipTest("the alignment gate takes many minutes: run it with TAGMENDER_ALIGN_GATE=1 "
                          "./run_tests.sh --timeout 3600 tests/test_alignment_gate.py")
        plugin = Path(os.environ.get("TAGMENDER_ALIGN_PLUGIN") or ar.PLUGIN_DEFAULT)
        if not (plugin / "discogs_decide.py").is_file():
            self.skipTest(f"the Picard Discogs Enrichment plugin is not at {plugin}: the alignment gate is not run")
        jobs = int(os.environ.get("TAGMENDER_ALIGN_JOBS") or max(1, min(len(cdirs), (os.cpu_count() or 2) // 2)))
        results = ar.run_cases(cdirs, plugin=str(plugin), isolated=True, jobs=jobs, progress=lambda *a: None)
        errors = [f"{c.get('case')}: {c.get('error')}" for c in results if c.get("error") and not c.get("albums")]
        self.assertEqual(errors, [], "cases that could not be aligned")
        problems = ar.gate_problems(results, json.loads(KNOWN.read_text(encoding="utf-8")))
        self.assertEqual(problems, [], "\n".join(problems))


if __name__ == "__main__":
    unittest.main()
