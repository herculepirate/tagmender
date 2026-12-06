#!/usr/bin/env python3
"""tools/benchmark.py - the library benchmark (docs/PLAN_SETS_AND_SPEED.md, phase 1).

Each case is a folder of your library and what it is: one album of a release (a box, a
multi-disc set) or several albums (an artist's live recordings, a compilations folder) that
must never be joined. The benchmark looks at each case READ ONLY and scores what TagMender would
do; nothing is ever applied.

  shape   (default; no network, seconds): Engine.albums_in - how the folders are grouped, and
          which set shape the scan gives them
  plan    (asks MusicBrainz/Discogs as a look-up does; minutes): Engine.plan - albums, releases,
          held rows, and every file a plan would take out of the case's folder

The cases live outside the repository (they name your folders):
~/.local/share/tagmender/benchmark/cases.json, a list of
  {"folder": "/abs/path", "expect": "one_album" | "albums",
   "release": "<MusicBrainz release id or barcode, optional>", "discs": <int, optional>,
   "confirmed": true|false, "note": "..."}
Runs are written to ~/.local/share/tagmender/benchmark/runs/<time>-<mode>.json.

  python3 tools/benchmark.py [--mode shape|plan] [--profile NAME] [--only TEXT] [--confirmed]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
HOME = Path(os.path.expanduser("~/.local/share/tagmender/benchmark"))


def load_cases(only="", confirmed=False):
    cases = json.loads((HOME / "cases.json").read_text(encoding="utf-8"))
    return [c for c in cases if (not only or only.lower() in c["folder"].lower())
            and (c.get("confirmed") or not confirmed)]


def shape_case(eng, case):
    folder = Path(case["folder"])
    t = time.perf_counter()
    groups = eng.albums_in(folder)
    took = time.perf_counter() - t
    sets = {str(g.set_folder) for g in groups if getattr(g, "set_folder", None)}
    joined = len(groups) == 1 or (len(sets) == 1 and all(getattr(g, "set_folder", None) for g in groups))
    got = "one_album" if joined else "albums"
    return {"groups": len(groups), "shapes": sorted({str(getattr(g, "set_shape", "") or "-") for g in groups}),
            "got": got, "ok": got == case["expect"], "seconds": round(took, 2)}


def plan_case(eng, case):
    folder = Path(case["folder"])
    t = time.perf_counter()
    plan = eng.plan(folder)
    took = time.perf_counter() - t
    albums = [a for a in plan.get("albums") or [] if a.get("files")]
    releases = sorted({str((a.get("identification") or {}).get("release_id") or "") for a in albums} - {""})
    held = sum(1 for a in albums if a.get("held"))
    out_of_folder = sum(1 for a in albums for fe in a["files"]
                        if fe.get("dst") and fe.get("op") in ("move", "copy")
                        and folder not in Path(fe["dst"]).parents)
    movers = [{"album": Path(a["source_dir"]).name, "status": a.get("status"), "held": bool(a.get("held")),
               "tier": (a.get("identification") or {}).get("tier"), "notes": (a.get("notes") or [])[:2],
               "to": sorted({str(Path(fe["dst"]).parent) for fe in a["files"] if fe.get("op") in ("move", "copy")})[:2]}
              for a in albums if any(fe.get("op") in ("move", "copy") and folder not in Path(fe["dst"]).parents
                                     for fe in a["files"])]
    got = "one_album" if len(albums) == 1 else "albums"
    ok = got == case["expect"]
    if ok and case.get("release") and case["expect"] == "one_album":
        ident = albums[0].get("identification") or {}
        barcodes = {str(v) for fe in albums[0]["files"] for v in (fe.get("changes") or {}).get("barcode") or ()}
        ok = case["release"] in {str(ident.get("release_id")), *barcodes}
    # (a wrong move: files taken out of a folder that is one album, while it is not planned as one)
    wrong_moves = out_of_folder if case["expect"] == "one_album" and got != "one_album" else 0
    return {"albums": len(albums), "releases": releases, "held": held, "out_of_folder": out_of_folder,
            "wrong_moves": wrong_moves, "got": got, "ok": ok, "seconds": round(took, 1), "movers": movers}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("shape", "plan"), default="shape")
    ap.add_argument("--profile", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--confirmed", action="store_true", help="only the cases you confirmed")
    a = ap.parse_args()
    import engine
    import profiles as pf
    prof = pf.load(a.profile) if a.profile else pf.load(pf.default_name()) if hasattr(pf, "default_name") \
        else pf.load("LossyLess Unraid")
    eng = engine.Engine(prof)
    results = []
    for case in load_cases(a.only, a.confirmed):
        if not Path(case["folder"]).is_dir():
            results.append({**case, "error": "folder not found"})
            continue
        try:
            r = (shape_case if a.mode == "shape" else plan_case)(eng, case)
        except Exception as exc:                          # noqa: BLE001 - one case's failure is reported
            r = {"error": f"{type(exc).__name__}: {exc}", "ok": False}
        results.append({**case, **r})
        mark = "ok  " if r.get("ok") else "FAIL"
        print(f"{mark} {case['expect']:9} got {r.get('got', '?'):9} {r.get('seconds', '?'):>6}s  "
              f"{Path(case['folder']).name}" + (f"  [{r['error']}]" if r.get("error") else ""), flush=True)
    scored = [r for r in results if "ok" in r]
    passed = sum(1 for r in scored if r["ok"])
    summary = {"mode": a.mode, "cases": len(scored), "passed": passed,
               "score": round(100.0 * passed / len(scored), 1) if scored else 0.0,
               "wrong_moves": sum(r.get("wrong_moves", 0) for r in scored),
               "seconds": round(sum(float(r.get("seconds") or 0) for r in scored), 1)}
    (HOME / "runs").mkdir(parents=True, exist_ok=True)
    out = HOME / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{a.mode}.json"
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=1), encoding="utf-8")
    print(json.dumps(summary))
    print(f"written: {out}")


if __name__ == "__main__":
    main()
