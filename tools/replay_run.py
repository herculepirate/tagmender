#!/usr/bin/env python3
"""tools/replay_run.py - replay the owner's past interventions OFFLINE and score them.

Each case captured by tools/replay_capture.py is rebuilt as tiny files (same names, tags and
header lengths; MP3 as tiny MP3, other formats as FLAC - the substitution is recorded), planned
with Engine.plan (operation "move" into a temporary destination, nothing executed) answered
from its recording alone - every socket refused, this computer's settings, credentials, caches
and tagger settings never read - and scored, for each variant (the tags as they are; the tags
without release IDs and TagMender's marks):

  held            an album waits for a tick (a hold for tagging)                       - fail
  unresolved      an album not identified                                              - fail
  wrong_move      the files of one album (as the folder is now) planned to two places   - fail
  wrong_join      two albums (each with its own release ID now) planned into one        - fail
  wrong_release   the album names another release than the one TagMender marked
                  Resolved after the owner's fix (ground truth)                        - fail
  not_idempotent  planned again on its own output tags: another release, or held      - fail
                  (the plan or the re-plan asked what the recording does not hold: inconclusive,
                  neither pass nor fail - tools/replay_capture.py --recapture-missing fills it)
  pressing_unproven  no release named (album known, pressing not proven: ORG-1)       - noted
  misses          what the plan asked that the recording does not hold (TagMender now
                  asks something new: capture the case again)                          - noted

Writes $TAGMENDER_REPLAY_HOME/runs/<time>-replay.json and REPORT.md (cases captured /
runnable / passing, failures by class, an example of each).

  python3 tools/replay_run.py [--only TEXT] [--isolated]
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_HOME = Path(os.environ.get("TAGMENDER_REPLAY_HOME") or "~/.local/share/tagmender/benchmark/replay").expanduser()
# Never this computer's TagMender state, caches or release index (every answer comes from the
# recording) - set before any TagMender module is imported. Its settings (profiles, app settings,
# the tagger's settings, which TagMender reads itself) are kept unless --isolated: the capture
# was planned with them, and they decide what is asked (a tagger option changes a request).
# --isolated: none of this computer's settings either - the profile and matcher settings saved
# with each case, stand-in credentials, no tagger settings (portable, but a case planned with
# tagger settings asks some things the recording does not hold).
ISOLATED = "--isolated" in sys.argv[1:]
_ISO = Path(tempfile.mkdtemp(prefix="tm-replay-env-"))
for _k in (("XDG_CONFIG_HOME",) if ISOLATED else ()) + ("XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
    os.environ[_k] = str(_ISO / _k.lower())
    (_ISO / _k.lower()).mkdir()
if ISOLATED:
    os.environ["TAGMENDER_TAGGER_INI"] = str(_ISO / "no-Picard.ini")
os.environ["TAGMENDER_PACE_ALONE"] = "1"
os.environ["TAGMENDER_NO_PLUGINS"] = "1"
_ROOT = Path(__file__).resolve().parent.parent
os.environ["TAGMENDER_DISCOGS_PLUGIN"] = str(_ROOT / "plugins_builtin" / "discogs")
for _k in ("TAGMENDER_PROFILE", "TAGMENDER_TESTS_UNPROVEN_EXACT", "TAGMENDER_NO_RELEASE_INDEX", "TAGMENDER_PICARD_INI"):
    os.environ.pop(_k, None)

import socket  # noqa: E402

NETWORK_ATTEMPTS = []
_connect = socket.socket.connect


def _no_network(self, address):
    if self.family == getattr(socket, "AF_UNIX", None):
        return _connect(self, address)
    NETWORK_ATTEMPTS.append(str(address)[:80])
    raise OSError("tools/replay_run.py: network access is off")


socket.socket.connect = _no_network
socket.socket.connect_ex = lambda self, address: _no_network(self, address)

import argparse  # noqa: E402
import collections  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402

for _p in (_ROOT, _ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import replay_lib as rl  # noqa: E402

FAIL_CODES = ("error", "held", "unresolved", "wrong_move", "wrong_join", "wrong_release", "not_idempotent",
              "replan_error")


def say(*a):
    print(*a, flush=True)


def run_case(cdir: Path, work: Path) -> dict:
    import logsetup
    case = rl.read_json(cdir / "case.json")
    skel = rl.read_json(cdir / "skeleton.json")
    rec = rl.Recording.load(cdir / "record.json.gz")
    if ISOLATED:
        rl.replay_credentials(case)
    logsetup.reset()
    t = time.time()
    with rl.CaseSession(case, rec, "replay", work / case["id"]) as s:
        res = rl.plan_variants(case, skel, cdir, work / case["id"] / "trees", s.make_engine, rec=rec,
                               mode="replay", progress=lambda *a: None)
    shutil.rmtree(work / case["id"], ignore_errors=True)
    scores = {v: rl.score_variant(skel, case["expected"], res[v], v) for v in res}
    cap = rl.read_json(cdir / "capture.json")
    drift = {v: (scores[v].get("releases") != (cap.get("scores") or {}).get(v, {}).get("releases")
                 or scores[v].get("ok") != (cap.get("scores") or {}).get(v, {}).get("ok")) for v in scores}
    return {"id": case["id"], "name": case["name"], "seconds": round(time.time() - t, 1),
            "interventions": [{"n": i["n"], "class": i.get("class_name"), "root": i.get("root_class"),
                               "type": i.get("problem_type"), "album": i.get("album"),
                               "words": i.get("user_words")} for i in case.get("interventions") or ()],
            "expected_release": case["expected"].get("resolved_groups", 0),
            "scores": scores, "misses": rec.miss_count, "miss_examples": rec.misses[:5],
            "missed": rec.misses[:500],
            "drift_from_capture": drift,
            "substituted": sum(len(res[v].get("substituted") or ()) for v in res) // max(1, len(res)),
            "brief": {v: [{"tier": a.get("tier"), "release": a.get("release_id"), "held": a.get("held"),
                           "to": sorted({f["dst"].rsplit("/", 1)[0] for f in a.get("files") or ()})[:2],
                           "notes": (a.get("notes") or [])[:2]}
                          for a in ((res[v].get("plan") or {}).get("albums") or ())][:6] for v in res}}


def _variant_status(sc: dict) -> str:
    return sc.get("status") or ("pass" if sc.get("ok") else "fail")


def case_status(r: dict) -> str:
    """A case's outcome: "fail" when any variant fails, else "inconclusive" when any is (RPL-1:
    its idempotence not measured - a plan asked what the recording does not hold), else "pass"."""
    if "error" in r:
        return "fail"
    st = {_variant_status(sc) for sc in r["scores"].values()}
    return "fail" if "fail" in st else "inconclusive" if "inconclusive" in st else "pass"


def summarize(results, captures) -> dict:
    status = collections.Counter(c.get("status") for c in captures.values())
    ok_runs = [r for r in results if "error" not in r]
    outcome = collections.Counter(case_status(r) for r in ok_runs)
    s = {"folders_named": len(captures), "captured": status.get("ok", 0),
         "not_captured": {k: v for k, v in status.items() if k != "ok"},
         "runnable": len(ok_runs), "run_errors": len(results) - len(ok_runs),
         "passing": outcome.get("pass", 0), "failing": outcome.get("fail", 0),
         "inconclusive": outcome.get("inconclusive", 0),
         "passing_by_variant": {v: sum(1 for r in ok_runs if _variant_status(r["scores"].get(v, {})) == "pass")
                                for v in rl.VARIANTS},
         "inconclusive_by_variant": {v: sum(1 for r in ok_runs
                                            if _variant_status(r["scores"].get(v, {})) == "inconclusive")
                                     for v in rl.VARIANTS},
         "with_ground_truth": sum(1 for r in ok_runs if r["expected_release"]),
         "stale_recordings": sum(1 for r in ok_runs if r["misses"]),
         "drift_from_capture": sum(1 for r in ok_runs if any(r["drift_from_capture"].values())),
         "network_attempts": len(NETWORK_ATTEMPTS)}
    by_class = {}
    for r in ok_runs:
        classes = {i["class"] or "?" for i in r["interventions"]}
        for c in classes:
            b = by_class.setdefault(c, {"cases": 0, "passing": 0, "inconclusive": 0,
                                        "fails": collections.Counter(), "examples": []})
            b["cases"] += 1
            st = case_status(r)
            b["passing"] += st == "pass"
            b["inconclusive"] += st == "inconclusive"
            for v, sc in r["scores"].items():
                for f in sc.get("fails") or ():
                    b["fails"][f"{v}:{f}"] += 1
            if st == "fail" and len(b["examples"]) < 3:
                bad = {v: sc.get("fails") for v, sc in r["scores"].items() if sc.get("fails")}
                b["examples"].append({"case": r["name"], "fails": bad,
                                      "intervention": [i["n"] for i in r["interventions"]]})
    for b in by_class.values():
        b["fails"] = dict(b["fails"].most_common())
    s["by_class"] = dict(sorted(by_class.items(),
                                key=lambda kv: -(kv[1]["cases"] - kv[1]["passing"] - kv[1]["inconclusive"])))
    return s


def report_md(summary, results) -> str:
    L = ["# Intervention replay", "", f"Run {time.strftime('%Y-%m-%d %H:%M')}.", "",
         f"- folders named by the inventory: {summary['folders_named']}",
         f"- captured: {summary['captured']} (not: {summary['not_captured']})",
         f"- runnable offline: {summary['runnable']} (errors {summary['run_errors']}, network attempts "
         f"{summary['network_attempts']})",
         f"- passing (every variant): {summary['passing']}; by variant {summary['passing_by_variant']}",
         f"- failing: {summary['failing']}",
         f"- inconclusive (idempotence not measured: a plan or its re-plan asked what was not recorded): "
         f"{summary['inconclusive']}; by variant {summary['inconclusive_by_variant']}",
         f"- with a Resolved release as ground truth: {summary['with_ground_truth']}",
         f"- stale recordings (TagMender asked something not recorded): {summary['stale_recordings']}; "
         f"outcome differs from the capture: {summary['drift_from_capture']}", "",
         "| class | cases | passing | inconclusive | failures | example |", "|---|---|---|---|---|---|"]
    for c, b in summary["by_class"].items():
        ex = b["examples"][0] if b["examples"] else None
        exs = f"{ex['case']} {ex['fails']}" if ex else ""
        L.append(f"| {c} | {b['cases']} | {b['passing']} | {b.get('inconclusive', 0)} | "
                 f"{', '.join(f'{k} {v}' for k, v in b['fails'].items())} | {exs} |")
    L += ["", "## Failing cases", ""]
    for r in results:
        if "error" in r:
            L.append(f"- {r.get('id')}: ERROR {r['error']}")
            continue
        if case_status(r) != "fail":
            continue
        bad = {v: sc.get("fails") for v, sc in r["scores"].items() if sc.get("fails")}
        L.append(f"- {r['name']} (#{', #'.join(str(i['n']) for i in r['interventions'])}): {bad}; "
                 f"plan {json.dumps(r['brief'], ensure_ascii=False)[:400]}")
    L += ["", "## Inconclusive cases", "",
          "Planned again on its own output tags: another release or a hold - but a plan asked what the "
          "recording does not hold (misses, answered \"nothing there\"), so this proves nothing. "
          "`python3 tools/replay_capture.py --recapture-missing` asks only those.", ""]
    for r in results:
        if "error" not in r and case_status(r) == "inconclusive":
            inc = {v: sc.get("inconclusive") for v, sc in r["scores"].items() if sc.get("inconclusive")}
            L.append(f"- {r['name']} (#{', #'.join(str(i['n']) for i in r['interventions'])}): {inc}; "
                     f"misses {r.get('misses', 0)}")
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--only", default="", help="only cases whose folder name contains TEXT")
    ap.add_argument("--isolated", action="store_true", help="none of this computer's settings (see above)")
    a = ap.parse_args(argv)
    cases_dir = _HOME / "cases"
    work = _ISO / "work"
    captures, results = {}, []
    for cdir in sorted(p for p in cases_dir.iterdir() if p.is_dir()) if cases_dir.is_dir() else ():
        cap = cdir / "capture.json"
        if not cap.is_file():
            continue
        c = rl.read_json(cap)
        captures[cdir.name] = c
        if c.get("status") != "ok" or not (cdir / "case.json").is_file():
            continue
        if a.only and a.only.lower() not in cdir.name.lower():
            continue
        try:
            r = run_case(cdir, work)
        except Exception as exc:                          # noqa: BLE001 - one case's failure is reported
            r = {"id": cdir.name, "error": f"{type(exc).__name__}: {exc}"[:300],
                 "trace": traceback.format_exc()[-2000:]}
        results.append(r)
        if "error" in r:
            say(f"ERR  {cdir.name}: {r['error']}")
        else:
            mark = {"pass": "ok  ", "inconclusive": "INC "}.get(case_status(r), "FAIL")
            say(f"{mark} {r['seconds']:>6}s {r['name'][:60]:60} "
                + " ".join(f"{v}={','.join((sc.get('fails') or []) + [f + '?' for f in sc.get('inconclusive') or []] or ['ok'])}"
                           for v, sc in r["scores"].items())
                + (f" misses={r['misses']}" if r["misses"] else ""))
    summary = summarize(results, captures)
    (_HOME / "runs").mkdir(parents=True, exist_ok=True)
    out = _HOME / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-replay.json"
    rl.write_json(out, {"summary": summary, "results": results})
    (_HOME / "REPORT.md").write_text(report_md(summary, results), encoding="utf-8")
    say(json.dumps({k: v for k, v in summary.items() if k != "by_class"}))
    say(f"written: {out} and {_HOME / 'REPORT.md'}")
    shutil.rmtree(_ISO, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
