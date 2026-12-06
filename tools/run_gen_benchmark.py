#!/usr/bin/env python3
"""tools/run_gen_benchmark.py - run TagMender on generated benchmark cases, offline, and score it.

Generates the cases (tools/gen_benchmark.py) unless --cases names an existing set, then runs
Engine.plan READ ONLY on each (operation "move" into an empty temporary destination; nothing
is executed) with tools/index_http.IndexHttp as MusicBrainz (no network: Discogs, AcoustID and
the web are off), and scores each case against its case.json:

  joined_ok      a unit that must be one album is one plan album (all its files, nothing else)
  wrong_joins    plan albums holding files of two units (separate albums merged)   - must be 0
  wrong_moves    files of a unit planned apart: moved to two albums, or some moved while
                 the others stay                                                   - must be 0
  release_ok     that album's release is the unit's (or one the index cannot tell from it)
  discs_ok       every file's planned disc number is its disc's position on the release
  held           a unit none of whose files is moved: held, unresolved or left as it is
  plan_held      a unit whose album waits for a tick (entry "held"): a failure of coverage
                 (ARCHITECTURE_V2 1b) - the case is not right
  seconds        Engine.plan's time for the case

    python3 tools/run_gen_benchmark.py --synthetic --n 10 --seed 1
    python3 tools/run_gen_benchmark.py --index ~/.local/share/tagmender/release_index.sqlite --n 100 --seed 1
    python3 tools/run_gen_benchmark.py --cases DIR            # cases generated before
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# (isolated from this computer's settings, credentials, history, cache and Picard.ini - before
# any TagMender module is imported; the release index is pointed at through XDG_DATA_HOME)
_ISO = Path(tempfile.mkdtemp(prefix="tm-genbench-env-"))
for _k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
    os.environ[_k] = str(_ISO / _k.lower())
    (_ISO / _k.lower()).mkdir()
os.environ["TAGMENDER_TAGGER_INI"] = str(_ISO / "no-Picard.ini")
os.environ["TAGMENDER_PACE_ALONE"] = "1"
os.environ["TAGMENDER_NO_PLUGINS"] = "1"
for _k in ("DISCOGS_TOKEN", "TAGMENDER_PROFILE", "TAGMENDER_TESTS_UNPROVEN_EXACT", "TAGMENDER_NO_RELEASE_INDEX"):
    os.environ.pop(_k, None)

import socket  # noqa: E402

# (no network at all: every connection outside this computer is refused and counted)
NETWORK_ATTEMPTS = []
_connect = socket.socket.connect


def _no_network(self, address):
    if self.family == getattr(socket, "AF_UNIX", None):
        return _connect(self, address)
    NETWORK_ATTEMPTS.append(str(address)[:80])
    raise OSError("tools/run_gen_benchmark.py: network access is off")


socket.socket.connect = _no_network
socket.socket.connect_ex = lambda self, address: _no_network(self, address)

import argparse  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
os.environ.setdefault("TAGMENDER_DISCOGS_PLUGIN", str(ROOT / "plugins_builtin" / "discogs"))

import gen_benchmark as gb  # noqa: E402
import index_http as ih  # noqa: E402
import release_index as ri  # noqa: E402

AUDIO = (".flac",)


def use_index(index_path):
    """The engine's release index (engine._index_conn opens release_index.default_index_path(),
    under XDG_DATA_HOME): a link to INDEX_PATH in the isolated data folder."""
    dst = ri.default_index_path()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    dst.symlink_to(Path(index_path).expanduser().resolve())
    import engine
    engine._INDEX_CONN.__dict__.clear()


def profile_for(dest):
    import profiles as pf
    return pf.from_dict({
        "name": "genbench", "operation": "move", "destination": str(dest), "source": "musicbrainz_only",
        "providers": {"musicbrainz": {"enabled": True, "identify": True},
                      "discogs": {"enabled": False, "identify": False},
                      "acoustid": {"enabled": False},
                      "web": {"enabled": False, "shops": False, "gnudb": False}},
        "acoustid": "off", "ocr": "off", "artwork": {"enabled": False}})


def _tag_of(src, key):
    if not src:
        return ""
    try:
        import mutagen
        m = mutagen.File(src)
        v = (m.tags or {}).get(key) if m is not None else None
        return str(v[0]) if v else ""
    except Exception:                                   # noqa: BLE001
        return ""


def _planned_disc(fe, src):
    ch = fe.get("changes") or {}
    v = ch.get("discnumber")
    if v is None:
        try:
            import mutagen
            m = mutagen.File(src)
            v = (m.tags or {}).get("discnumber") if m is not None else None
        except Exception:                               # noqa: BLE001
            v = None
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    s = str(v or "").split("/")[0].strip()
    return int(s) if s.isdigit() else None


_DISC_DIR = re.compile(r"^(disc|cd|disk|side)\s*[-_.]?\s*\d+\b", re.I)


def _album_root(dst: str) -> str:
    """The album folder a planned destination is in (its "Disc 01" folder's parent)."""
    d = Path(dst).parent
    return str(d.parent if _DISC_DIR.match(d.name) else d)


def score_case(case, case_dir: Path, plan: dict) -> dict:
    """The case's scores from Engine.plan's result."""
    where = {}                                           # abs src -> (album index, op, planned disc)
    albums = [a for a in plan.get("albums") or [] if a.get("files")]
    info = []
    for k, a in enumerate(albums):
        ident = a.get("identification") or {}
        rg = next((str((fe.get("changes") or {}).get("musicbrainz_releasegroupid", [""])[0] or "")
                   for fe in a["files"] if (fe.get("changes") or {}).get("musicbrainz_releasegroupid")), "")
        if not rg:
            rg = _tag_of(next((fe["src"] for fe in a["files"] if fe.get("src", "").lower().endswith(AUDIO)), None),
                         "musicbrainz_releasegroupid")
        cands = [c.get("id") for c in ident.get("candidates") or [] if isinstance(c, dict)]
        info.append({"release_id": ident.get("release_id"), "release_group": rg, "top_candidate": cands[0] if cands else None,
                     "status": ident.get("status"),
                     "tier": ident.get("tier"), "held": bool(a.get("held")), "source_dir": a.get("source_dir"),
                     "notes": [n for n in (a.get("notes") or [])][:3]})
        for fe in a["files"]:
            src = fe.get("src")
            if not src or not src.lower().endswith(AUDIO):
                continue
            moved = fe.get("op") in ("move", "copy") and fe.get("dst") and fe["dst"] != src
            where[src] = (k, "move" if moved else "stay", _planned_disc(fe, src), _album_root(fe["dst"]) if moved else None)
    unit_of = {}
    for u_i, u in enumerate(case["units"]):
        for rel in u["files"]:
            unit_of[str(case_dir / rel)] = u_i
    # (wrong joins: a plan album with files of two units)
    album_units = {}
    for src, (k, _op, _d, _r) in where.items():
        if src in unit_of:
            album_units.setdefault(k, set()).add(unit_of[src])
    wrong_join_albums = [k for k, us in album_units.items() if len(us) > 1]
    units_out = []
    wrong_moves = 0
    for u_i, u in enumerate(case["units"]):
        srcs = [str(case_dir / rel) for rel in u["files"]]
        placed = [where.get(s) for s in srcs]
        moved = [p for p in placed if p and p[1] == "move"]
        # (split: some files moved and others not, or moved into two album folders - whether
        # one plan album or several took them)
        roots = {p[3] for p in moved}
        split = bool(moved) and (len(roots) > 1 or len(moved) < len(srcs))
        if u.get("keep_together") and split:
            wrong_moves += len(moved)
        ks = {p[0] for p in placed if p}
        joined = len(ks) == 1 and all(placed) and next(iter(ks)) not in wrong_join_albums
        main = max(ks, key=lambda k: sum(1 for p in placed if p and p[0] == k)) if ks else None
        a = info[main] if main is not None else {}
        # (an unresolved album's release_id is the candidate it did NOT accept: no release)
        rid = (a.get("release_id") or None) if a.get("status") == "identified" else None
        # (an identified album whose pressing is unproven carries no release ID, only its release
        # group - PRF-1: right when that group is one of the unit's releases')
        album_level = bool(joined and not rid and a.get("status") == "identified" and a.get("release_group"))
        release_ok = bool(joined and ((rid and rid in (u.get("accept_gids") or [])) or
                                      (album_level and a["release_group"] in (u.get("accept_groups") or []))))
        discs_ok = None
        if u.get("check_discs") and joined and a.get("status") == "identified":
            discs_ok = all(p[2] == u["files"][rel] for rel, p in zip(u["files"], placed))
        held = not moved
        if u["role"] == "foreign":
            outcome = "joined_into_other" if u_i in {x for k in wrong_join_albums for x in album_units[k]} else "apart"
        elif joined and release_ok:
            outcome = "ok"
        elif joined and rid and rid in (u.get("containing_gids") or []):
            outcome = "joined_containing_release"        # (a release holding these discs among others)
        elif joined:
            outcome = "joined_other_release" if (rid or album_level) else "joined_unidentified"
        elif split:
            outcome = "split_moved"
        else:
            outcome = "split_kept"
        units_out.append({"name": u["name"], "role": u["role"], "files": len(srcs), "joined": joined,
                          "release_ok": release_ok, "release_id": rid, "exact_gid": rid == u.get("gid"),
                          "album_level": album_level, "release_group": a.get("release_group"),
                          "discs_ok": discs_ok, "held": held, "split": split, "outcome": outcome,
                          "albums": sorted(ks), "unplanned": sum(1 for p in placed if not p),
                          "status": info[main]["status"] if main is not None else None,
                          "tier": info[main]["tier"] if main is not None else None,
                          "plan_held": info[main]["held"] if main is not None else None})
    must = [u for u in units_out if u["role"] != "foreign"]
    return {"wrong_joins": len(wrong_join_albums), "wrong_moves": wrong_moves,
            "units": units_out, "albums": info,
            "joined_ok": sum(1 for u in must if u["joined"]), "units_must_join": len(must),
            "release_ok": sum(1 for u in must if u["release_ok"]),
            "discs_ok": sum(1 for u in must if u["discs_ok"]),
            "discs_checked": sum(1 for u in must if u["discs_ok"] is not None),
            "held": sum(1 for u in must if u["held"]),
            # (ARCHITECTURE_V2 1b: every record is tagged without intervention - an album held for a
            # tick is a failure of coverage)
            "plan_held": sum(1 for u in must if u["plan_held"]),
            "case_ok": (not wrong_join_albums and not wrong_moves
                        and all(u["joined"] and u["release_ok"] and not u["plan_held"] for u in must))}


def run_case(case_dir: Path, http, work: Path) -> dict:
    import engine
    import logsetup
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    dest = work / "dest" / case["id"]
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    logsetup.reset()
    eng = engine.Engine(profile_for(dest), http=http)
    n_calls = len(http.calls)
    t = time.perf_counter()
    plan = eng.plan(case_dir / case.get("plan_path", "Music"))
    took = time.perf_counter() - t
    r = score_case(case, case_dir, plan)
    r.update({"id": case["id"], "kind": case["kind"], "expect": case["expect"], "layout": case.get("layout"),
              "release": case.get("release"), "seconds": round(took, 2), "requests": len(http.calls) - n_calls,
              "files": case.get("n_files")})
    shutil.rmtree(dest, ignore_errors=True)
    return r


def summarize(results) -> dict:
    ok = [r for r in results if "error" not in r]
    s = {"cases": len(results), "errors": len(results) - len(ok),
         "case_ok": sum(1 for r in ok if r["case_ok"]),
         "wrong_joins": sum(r["wrong_joins"] for r in ok),
         "wrong_moves": sum(r["wrong_moves"] for r in ok),
         "units_must_join": sum(r["units_must_join"] for r in ok),
         "joined_ok": sum(r["joined_ok"] for r in ok),
         "release_ok": sum(r["release_ok"] for r in ok),
         "discs_checked": sum(r["discs_checked"] for r in ok),
         "discs_ok": sum(r["discs_ok"] for r in ok),
         "held_units": sum(r["held"] for r in ok),
         "plan_held_units": sum(r.get("plan_held", 0) for r in ok),
         "seconds_total": round(sum(r["seconds"] for r in ok), 1),
         "seconds_max": max((r["seconds"] for r in ok), default=0)}
    by = {}
    for r in ok:
        key = r["kind"] if r["kind"] != "set" else f"set:{(r.get('layout') or {}).get('stratum')}"
        b = by.setdefault(key, {"cases": 0, "case_ok": 0, "joined_ok": 0, "units": 0, "release_ok": 0,
                                "wrong_joins": 0, "wrong_moves": 0, "seconds": 0.0})
        b["cases"] += 1
        b["case_ok"] += int(r["case_ok"])
        b["joined_ok"] += r["joined_ok"]
        b["units"] += r["units_must_join"]
        b["release_ok"] += r["release_ok"]
        b["wrong_joins"] += r["wrong_joins"]
        b["wrong_moves"] += r["wrong_moves"]
        b["seconds"] = round(b["seconds"] + r["seconds"], 1)
    s["by_kind"] = by
    outcomes = {}
    for r in ok:
        for u in r["units"]:
            outcomes[f"{u['role']}:{u['outcome']}"] = outcomes.get(f"{u['role']}:{u['outcome']}", 0) + 1
    s["unit_outcomes"] = dict(sorted(outcomes.items()))
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--index", help="release index (default: TagMender's own)")
    ap.add_argument("--synthetic", action="store_true", help="build and use a small FakeDump index")
    ap.add_argument("--cases", help="score these generated cases instead of generating new ones")
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--work", default=str(Path(tempfile.gettempdir()) / "tm-genbench"),
                    help="work folder: cases, search sidecar, reports (default: %(default)s)")
    ap.add_argument("--keep", action="store_true", help="keep the generated cases after the run")
    ap.add_argument("--only", default="", help="only cases whose id contains this")
    a = ap.parse_args(argv)
    work = Path(a.work).expanduser().resolve()
    for bad in ("/media/", "/mnt/"):
        if str(work).startswith(bad):
            raise SystemExit(f"refused: {work}")
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if a.cases:
        cases_dir = Path(a.cases).expanduser().resolve()
        index = json.loads((cases_dir / "cases.json").read_text())["index"]
    else:
        if a.synthetic:
            index = str(work / "synthetic_index.sqlite")
            gb.build_synthetic_index(index, seed=a.seed)
        else:
            index = str(Path(a.index).expanduser() if a.index else Path("~/.local/share/tagmender/release_index.sqlite").expanduser())
        cases_dir = work / f"cases-s{a.seed}-n{a.n}"
        gb.generate(index, cases_dir, n=a.n, seed=a.seed, work_dir=work / "cache")
    gen_s = time.time() - t0
    if ri.open_index(index) is None:
        raise SystemExit(f"no usable release index at {index}")
    use_index(index)
    http = ih.IndexHttp(index, sidecar=ih.build_sidecar(index, work / "cache", progress=print))
    results = []
    dirs = sorted(d for d in cases_dir.iterdir() if (d / "case.json").is_file() and a.only in d.name)
    for d in dirs:
        try:
            r = run_case(d, http, work)
        except Exception as exc:                          # noqa: BLE001 - one case's failure is reported
            r = {"id": d.name, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2000:],
                 "case_ok": False}
        results.append(r)
        if "error" in r:
            print(f"ERR  {d.name}  {r['error']}", flush=True)
            continue
        outs = ",".join(u["outcome"] for u in r["units"])
        print(f"{'ok  ' if r['case_ok'] else 'FAIL'} {r['id']} {r['kind']:17} {r['expect']:17} "
              f"wj={r['wrong_joins']} wm={r['wrong_moves']} {r['seconds']:6.1f}s  [{outs}]", flush=True)
    summary = summarize(results)
    summary.update({"index": index, "seed": a.seed, "n": len(dirs), "generate_seconds": round(gen_s, 1),
                    "network_attempts": len(NETWORK_ATTEMPTS),
                    "unknown_requests": dict(sorted(http.unknown.items(), key=lambda x: -x[1])[:20])})
    out = work / f"report-{time.strftime('%Y%m%d-%H%M%S')}-s{a.seed}.json"
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "by_kind"}, indent=1))
    print(json.dumps(summary["by_kind"]))
    print(f"report: {out}")
    if not a.keep and not a.cases:
        shutil.rmtree(cases_dir, ignore_errors=True)
    shutil.rmtree(_ISO, ignore_errors=True)
    return summary


if __name__ == "__main__":
    main()
