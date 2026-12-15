#!/usr/bin/env python3
"""tools/scoreboard.py - TagMender's finish line: one FIXED set of albums, scored, compared with the last run.

Progress used to be judged album by album (a new random real test each time, generated-benchmark
figures quoted in prose). The scoreboard keeps the cases fixed so two runs can be compared, and
says what got worse.

Two parts, both READ ONLY toward the music library and nothing ever executed (plans only):

  gen    the generated benchmark (tools/run_gen_benchmark.py) at FIXED settings - synthetic
         albums laid out from the release index, ground truth known by construction, offline.
         Each component in cases.json names its arguments (seed, n, perturbation, focus).
  real   a fixed list of the owner's own folders with the expected result of each, planned
         online with the current code exactly as tools/real_test.py does (skeleton copy, tiny
         stand-in files in a scratch folder, Engine.plan, nothing executed). A case passes when
         real_test scores it right (right release; no split, wrong move, hold or unresolved) and
         every extra expectation it lists holds: the pressing tier written
         (TAGMENDER_PRESSING), key tag values, the destination folder.

The cases live outside the repository (they name your folders):
  ~/.local/share/tagmender/benchmark/scoreboard/cases.json
  {
   "target": {"real": 0.99, "gen": 0.99},              # what counts as done (fraction passing)
   "gen": [{"name": "mix", "args": ["--n", "300", "--seed", "11", "--perturb", "mix", "--real"]}],
   "real": [{"folder": "/abs/path", "kind": "box" | "soundboard",
             "truth": {"mb": [...], "discogs": [...], "researched": true, "none": false, "why": "..."},
             "expect": {"pressing": "proven|catalogue|original", "tags": {"album": "..."},
                        "path": "Artist/Album" | "in_place"},
             "variants": ["as_is", "no_ids"], "note": "..."}]
  }
"truth" is real_test's correction of what the files name (leave it out when the files' own
release IDs are right). A box whose files name no release and that has no researched truth is
UNLABELLED: counted as not passing (unproven), never as right.

Every run is saved as ~/.local/share/tagmender/benchmark/scoreboard/runs/<time>.json (commit,
per-case verdicts, totals) and compared with the run before it: a case that passed and now fails
is a REGRESSION, listed first; the exit status is 1 when there is one.

  python3 tools/scoreboard.py                         # everything
  python3 tools/scoreboard.py --part real --only Nektar
  python3 tools/scoreboard.py --part gen --workers 8
  python3 tools/scoreboard.py --report                 # the last run again, compared with the one before
  python3 tools/scoreboard.py --resume RUN_ID          # finish a run that was stopped
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT, _ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

HOME = Path(os.environ.get("TAGMENDER_SCOREBOARD_HOME",
                           "~/.local/share/tagmender/benchmark/scoreboard")).expanduser()
LIBRARY_PREFIXES = ("/media", "/mnt")              # (no output ever below these)
_ID_FIELD = re.compile(r"^(musicbrainz_|discogs_|tagmender|acoustid_)", re.I)   # (as replay_lib strips)
DEFAULT_VARIANTS = ("as_is", "no_ids")


def say(*a):
    print(*a, flush=True)


# --------------------------------------------------------------------------
# Cases and runs
# --------------------------------------------------------------------------

def case_key(c: dict) -> str:
    return c.get("id") or c["folder"]


def load_cases(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("target", {})
    data.setdefault("gen", [])
    data.setdefault("real", [])
    seen = set()
    for c in data["real"]:
        if c.get("kind", "box") not in ("box", "soundboard"):
            raise SystemExit(f"case {case_key(c)}: kind must be box or soundboard")
        if case_key(c) in seen:
            raise SystemExit(f"case {case_key(c)} listed twice")
        seen.add(case_key(c))
    return data


def git_state() -> dict:
    def run(*cmd):
        try:
            return subprocess.run(cmd, cwd=_ROOT, capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {"commit": run("git", "rev-parse", "--short", "HEAD"),
            "dirty": bool(run("git", "status", "--porcelain", "--untracked-files=no"))}


def run_files(runs_dir: Path) -> list[Path]:
    return sorted(p for p in runs_dir.glob("*.json") if not p.name.endswith(".part"))


def previous_run(runs_dir: Path, before: str | None = None) -> dict | None:
    files = [p for p in run_files(runs_dir) if before is None or p.stem < before]
    for p in reversed(files):
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if r.get("finished"):
            return r
    return None


def save_run(runs_dir: Path, run: dict) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    p = runs_dir / f"{run['id']}.json"
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(run, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return p


# --------------------------------------------------------------------------
# Real cases: the extra expectations (pure; tested in tests/test_scoreboard.py)
# --------------------------------------------------------------------------

def _vals(v) -> list[str]:
    if v is None:
        return []
    return [str(x) for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip()]


def final_value(key: str, fe: dict, tags_now: dict, variant: str) -> list[str]:
    """KEY's value on a file after its plan: what the plan sets, else what the file had (the no_ids
    variant had its ID fields taken off before planning)."""
    sets = fe.get("set") or {}
    for k, v in sets.items():
        if k.lower() == key.lower():
            return _vals(v)
    if variant != "as_is" and _ID_FIELD.match(key):
        return []
    for k, v in (tags_now or {}).items():
        if k.lower() == key.lower():
            return _vals(v)
    return []


def pressing_of(fe: dict, tags_now: dict, variant: str) -> str:
    """The pressing tier a file is left with (REL-2's proven / catalogue / inferred / original).
    plan.py writes TAGMENDER_PRESSING only for catalogue and inferred, or where the file held
    another tier; "proven" is told by TAGMENDER=Resolved on an exact release and "original" by
    Partial / album only (plan.pressing_tier_of). "-" when none applies."""
    explicit = final_value("tagmender_pressing", fe, tags_now, variant)
    if explicit:
        return explicit[0].casefold()
    mark = (final_value("tagmender", fe, tags_now, variant) or [""])[0].casefold()
    tier = str(fe.get("_tier") or "")
    if tier == "exact" and mark == "resolved":
        return "proven"
    if tier in ("album_only", "partial") or mark == "partial":
        return "original"
    return "-"


def _norm(s: str) -> str:
    return " ".join(str(s).split()).casefold()


def check_expect(expect: dict, files: list[dict], tags_now: dict, variant: str, root_of) -> list[str]:
    """What of EXPECT fails for a case's planned FILES (brief file entries: rel, dst, set);
    ROOT_OF(dst) -> its destination folder ("DEST/..." or "SRC"). [] when every check holds."""
    fails = []
    if not files:
        return ["no file of it planned"] if expect else []
    want = expect.get("pressing")
    if want:
        got = sorted({pressing_of(fe, tags_now.get(fe["rel"]) or {}, variant) for fe in files})
        if got != [want.casefold()]:
            fails.append(f"pressing {'/'.join(got)}, expected {want}")
    for key, value in (expect.get("tags") or {}).items():
        want_v = [_norm(x) for x in _vals(value)]
        bad = sorted({"|".join(final_value(key, fe, tags_now.get(fe["rel"]) or {}, variant)) or "-"
                      for fe in files
                      if [_norm(x) for x in final_value(key, fe, tags_now.get(fe["rel"]) or {}, variant)] != want_v})
        if bad:
            fails.append(f"{key} {', '.join(bad[:3])}, expected {'|'.join(_vals(value))}")
    want_path = expect.get("path")
    if want_path:
        want_root = "SRC" if want_path == "in_place" else "DEST/" + want_path.strip("/")
        roots = sorted({root_of(fe["dst"]) for fe in files})
        if roots != [want_root]:
            fails.append(f"filed to {', '.join(roots[:3])}, expected {want_root}")
    return fails


def case_files(case_result: dict, variant: str) -> list[dict]:
    """The brief's file entries of every plan album (one variant)."""
    brief = ((case_result.get("variants") or {}).get(variant) or {}).get("brief") or {}
    return [dict(fe, _tier=a.get("tier")) for a in brief.get("albums") or () for fe in a.get("files") or ()]


def judge_real(case: dict, result: dict, tags_now: dict, root_of) -> dict:
    """One real case's verdict from real_test's result (its own score per variant) and the case's
    extra expectations."""
    st = result.get("status")
    if st != "ok":
        return {"pass": False, "status": st or "error", "why": [str(result.get("error") or st)[:300]]}
    truth = result.get("truth") or []
    unlabelled = case.get("kind", "box") == "box" and truth and not any(
        g.get("named") or g.get("expect_none") for g in truth)
    why, ok = [], True
    for variant in case.get("variants") or DEFAULT_VARIANTS:
        v = (result.get("variants") or {}).get(variant)
        if not v:
            ok = False
            why.append(f"{variant}: not planned")
            continue
        sc = v.get("score") or {}
        if not sc.get("right"):
            ok = False
            verdicts = [g.get("verdict") for g in sc.get("groups") or ()]
            detail = "; ".join(g.get("detail") or "" for g in sc.get("groups") or () if g.get("detail"))
            why.append(f"{variant}: {', '.join(sorted(set(filter(None, verdicts))))}"
                       + (f" - {detail[:300]}" if detail else ""))
        fails = check_expect(case.get("expect") or {}, case_files(result, variant), tags_now, variant, root_of)
        if fails:
            ok = False
            why.append(f"{variant}: " + "; ".join(fails))
    if unlabelled:
        return {"pass": False, "status": "unlabelled",
                "why": ["no release named by the files and no researched truth: unproven"] + why}
    return {"pass": ok, "status": "ok", "why": why}


# --------------------------------------------------------------------------
# Comparison (pure; tested)
# --------------------------------------------------------------------------

def compare(prev: dict | None, cur: dict) -> dict:
    """Per part: cases that passed in PREV and fail now (regressions), and the reverse (fixed)."""
    out = {"against": (prev or {}).get("id"), "regressions": [], "fixed": [], "new": []}
    if not prev:
        return out
    for part in ("real", "gen"):
        for comp, cases in (cur.get(part) or {}).items():
            before = ((prev.get(part) or {}).get(comp) or {})
            for cid, now in (cases.get("cases") or {}).items():
                was = (before.get("cases") or {}).get(cid)
                if was is None:
                    out["new"].append(f"{part}/{comp}/{cid}")
                elif was["pass"] and not now["pass"]:
                    out["regressions"].append(f"{part}/{comp}/{cid}")
                elif now["pass"] and not was["pass"]:
                    out["fixed"].append(f"{part}/{comp}/{cid}")
    return out


def totals(run: dict, target: dict) -> dict:
    out = {}
    for part in ("real", "gen"):
        n = p = 0
        for comp in (run.get(part) or {}).values():
            for c in (comp.get("cases") or {}).values():
                n += 1
                p += int(bool(c["pass"]))
        if n:
            t = target.get(part)
            out[part] = {"passed": p, "cases": n, "pct": round(100.0 * p / n, 1),
                         "target_pct": round(100.0 * t, 1) if t is not None else None,
                         "done": (p / n >= t) if t is not None else None}
    return out


# --------------------------------------------------------------------------
# Running the parts
# --------------------------------------------------------------------------

def run_gen(components: list[dict], work: Path, workers: int, only: str) -> dict:
    out = {}
    for comp in components:
        name = comp["name"]
        if only and only.lower() not in name.lower():
            continue
        cwork = work / f"gen-{name}"
        cwork.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(_ROOT / "tools" / "run_gen_benchmark.py"), *comp["args"],
               "--work", str(cwork), "--workers", str(max(1, workers))]
        say(f"[gen {name}] {' '.join(comp['args'])}")
        t0 = time.time()
        proc = subprocess.run(cmd, cwd=_ROOT, capture_output=True, text=True)
        reports = sorted(glob.glob(str(cwork / "report-*.json")), key=os.path.getmtime)
        if proc.returncode != 0 or not reports:
            out[name] = {"error": (proc.stderr or proc.stdout)[-1500:], "cases": {}}
            say(f"    -> error (exit {proc.returncode})")
            continue
        rep = json.loads(Path(reports[-1]).read_text(encoding="utf-8"))
        cases = {}
        for r in rep.get("results") or ():
            ok = "error" not in r and bool(r.get("case_ok"))
            bad = [u.get("outcome") for u in r.get("units") or () if u.get("outcome") not in (None, "ok")]
            cases[r["id"]] = {"pass": ok, "why": [r["error"][:200]] if "error" in r else bad[:4]}
        s = rep.get("summary") or {}
        ov = s.get("overall") or {}
        out[name] = {"args": comp["args"], "seconds": round(time.time() - t0, 1),
                     "summary": {"right_album_pct": ov.get("right_album_pct"),
                                 "right_pressing_pct": ov.get("right_pressing_pct"),
                                 "case_ok_pct": ov.get("case_ok_pct"), "false_id": ov.get("false_id"),
                                 "wrong_joins": s.get("wrong_joins"), "wrong_moves": s.get("wrong_moves"),
                                 "held": ov.get("held"), "idempotent_pct": ov.get("idempotent_pct"),
                                 "gen_version": s.get("gen_version"), "index": s.get("index")},
                     "cases": cases}
        say(f"    -> {sum(c['pass'] for c in cases.values())}/{len(cases)} cases right; "
            f"right album {ov.get('right_album_pct')} %")
    return out


def _wrap_brief(rt, extra_keys: set):
    """real_test.brief_plan, its file entries also carrying the values the plan SETS for the keys
    the cases check (real_test keeps only the release IDs). Same albums, same order."""
    original = rt.brief_plan

    def brief_plan(plan, album_dir, dest, audio_rels):
        b = original(plan, album_dir, dest, audio_rels)
        albums = [a for a in plan.get("albums") or () if a.get("files")]
        for ba, pa in zip(b.get("albums") or (), albums):
            for bf, pf in zip(ba["files"], pa["files"]):
                ch = pf.get("changes") or {}
                bf["set"] = {k: _vals(v) for k, v in ch.items() if k.lower() in extra_keys}
        return b
    rt.brief_plan = brief_plan
    return lambda: setattr(rt, "brief_plan", original)


def run_real(cases: list[dict], work: Path, only: str, prior: dict, on_case=None) -> dict:
    """Each case planned as tools/real_test.py plans it (its setup: TagMender's state in a scratch
    folder, the user's cache read only, plugins off, nothing executed); results kept in WORK so a
    stopped run resumes."""
    import real_test as rt
    import replay_lib as rl
    user_cache = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "tagmender" / "cache.sqlite"
    os.environ["XDG_STATE_HOME"] = str(work / "_state")
    os.environ["TAGMENDER_NO_PLUGINS"] = "1"
    os.environ.setdefault("TAGMENDER_DISCOGS_PLUGIN", str(_ROOT / "plugins_builtin" / "discogs"))
    os.environ.pop("TAGMENDER_PACE_ALONE", None)
    cfg_p = rl.HOME / "config.json"
    roots = json.loads(cfg_p.read_text(encoding="utf-8"))["roots"] if cfg_p.is_file() else []
    keys = {"tagmender_pressing", "tagmender"} | {k.lower() for c in cases for k in ((c.get("expect") or {}).get("tags") or {})}
    unwrap = _wrap_brief(rt, keys)
    fps = rt.seed_fp(user_cache)
    counter = rt.Counter()
    undo = counter.install()
    out = dict(prior)
    try:
        for c in cases:
            cid = case_key(c)
            if only and only.lower() not in c["folder"].lower():
                continue
            if cid in out:
                continue                                   # (resumed: already scored in this run)
            cdir = work / "real" / rl.case_id(c["folder"])
            say(f"[{c.get('kind', 'box')}] {c['folder']}")
            counter.n.clear()
            fix = c.get("truth")
            try:
                r = rt.run_folder(Path(c["folder"]), c.get("kind", "box"), cdir, roots, user_cache, fps, counter, fix)
            except Exception as exc:                       # noqa: BLE001 - one case's failure is its result
                r = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:400],
                     "trace": traceback.format_exc()[-3000:]}
            rl.write_json(cdir / "result.json", r)
            skel_p = cdir / "skeleton.json"
            tags_now = {}
            if skel_p.is_file():
                skel = rl.read_json(skel_p)
                tags_now = {e["rel"]: e.get("tags") or {} for e in skel.get("files") or () if e.get("kind") == "audio"}
            v = judge_real(c, r, tags_now, rt._root)
            v["seconds"] = r.get("seconds")
            out[cid] = v
            say(f"    -> {'PASS' if v['pass'] else 'FAIL'} ({v['status']}) {r.get('seconds', '')}s")
            if on_case:
                on_case(out)                               # (saved as it goes: a stop loses one case)
    finally:
        undo()
        unwrap()
    return out


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def render(run: dict, cmp: dict, tot: dict) -> str:
    lines = [f"TagMender scoreboard - run {run['id']} at {run['git'].get('commit')}"
             + (" (uncommitted changes)" if run["git"].get("dirty") else "")]
    if cmp.get("regressions"):
        lines += ["", f"REGRESSIONS against {cmp['against']} ({len(cmp['regressions'])}):"]
        lines += [f"  - {x}" for x in cmp["regressions"]]
    real = (run.get("real") or {}).get("library", {}).get("cases") or {}
    if real:
        lines += ["", "Real albums:"]
        for cid, v in real.items():
            name = Path(cid).name if "/" in cid else cid
            mark = "PASS" if v["pass"] else ("UNLABELLED" if v.get("status") == "unlabelled" else "FAIL")
            lines.append(f"  {mark:10} {name}")
            if not v["pass"]:
                lines += [f"             {w[:220]}" for w in v.get("why", [])[:3]]
    for name, comp in (run.get("gen") or {}).items():
        s = comp.get("summary") or {}
        if comp.get("error"):
            lines += ["", f"Generated {name}: ERROR {comp['error'][-300:]}"]
            continue
        n = len(comp.get("cases") or {})
        p = sum(1 for c in (comp.get("cases") or {}).values() if c["pass"])
        lines += ["", f"Generated {name} ({' '.join(comp.get('args') or [])}): {p}/{n} cases right; "
                      f"right album {s.get('right_album_pct')} %, right pressing {s.get('right_pressing_pct')} %, "
                      f"false ids {s.get('false_id')}, wrong joins {s.get('wrong_joins')}, "
                      f"wrong moves {s.get('wrong_moves')}, held {s.get('held')}, "
                      f"idempotent {s.get('idempotent_pct')} %"]
    lines += ["", "Totals:"]
    for part, t in tot.items():
        tgt = f" - target {t['target_pct']} %: {'DONE' if t['done'] else 'not yet'}" if t["target_pct"] is not None else ""
        lines.append(f"  {part:5} {t['passed']}/{t['cases']} = {t['pct']} %{tgt}")
    if cmp.get("against"):
        lines.append(f"  against {cmp['against']}: {len(cmp['regressions'])} regressions, {len(cmp['fixed'])} fixed, "
                     f"{len(cmp['new'])} new cases")
        lines += [f"  fixed: {x}" for x in cmp["fixed"][:20]]
    else:
        lines.append("  (no earlier run to compare with: this run is the baseline)")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", default=str(HOME / "cases.json"))
    ap.add_argument("--part", choices=("all", "real", "gen"), default="all")
    ap.add_argument("--only", default="", help="only real folders / gen components containing TEXT")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2), help="gen worker processes")
    ap.add_argument("--report", action="store_true", help="print the last finished run, compared with the one before")
    ap.add_argument("--resume", metavar="RUN_ID", help="finish a stopped run (its real cases kept)")
    a = ap.parse_args(argv)
    runs_dir = HOME / "runs"
    if a.report:
        last = previous_run(runs_dir)
        if not last:
            say("no finished run yet")
            return 0
        prev = previous_run(runs_dir, before=last["id"])
        cmp = compare(prev, last)
        say(render(last, cmp, totals(last, last.get("target") or {})))
        return 1 if cmp["regressions"] else 0
    cases = load_cases(Path(a.cases).expanduser())
    if a.resume:
        run = json.loads((runs_dir / f"{a.resume}.json").read_text(encoding="utf-8"))
    else:
        run = {"id": time.strftime("%Y%m%d-%H%M%S"), "git": git_state(), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
               "part": a.part, "only": a.only, "target": cases["target"], "real": {}, "gen": {}}
    work = HOME / "work" / run["id"]
    for lib in LIBRARY_PREFIXES:
        if str(work.resolve()).startswith(lib + os.sep):
            raise SystemExit("the scoreboard's folder must not be in a library folder")
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if a.part in ("all", "real") and cases["real"]:
        prior = ((run.get("real") or {}).get("library") or {}).get("cases") or {}

        def keep(partial):
            run.setdefault("real", {})["library"] = {"cases": partial}
            save_run(runs_dir, run)
        got = run_real(cases["real"], work, a.only, prior, on_case=keep)
        run.setdefault("real", {})["library"] = {"cases": got}
    if a.part in ("all", "gen") and cases["gen"]:
        run["gen"] = run_gen(cases["gen"], work, a.workers, a.only)
    run["seconds"] = round(time.time() - t0, 1)
    run["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    prev = previous_run(runs_dir, before=run["id"])
    cmp = compare(prev, run)
    tot = totals(run, cases["target"])
    run["compare"], run["totals"] = cmp, tot
    p = save_run(runs_dir, run)
    say("")
    say(render(run, cmp, tot))
    say(f"\nrun saved: {p}")
    return 1 if cmp["regressions"] else 0


if __name__ == "__main__":
    sys.exit(main())
