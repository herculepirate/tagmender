#!/usr/bin/env python3
"""tools/replay_capture.py - turn the owner's past interventions into replayable cases (capture).

For each intervention of the inventory (interventions.json) that names an album folder still in
the library, this reads the folder READ ONLY into a skeleton (tools/replay_lib.capture_skeleton:
names, tags, audio headers, small text files copied, images by name, size and digest), rebuilds
it as tiny files in a temporary folder, and plans that ONCE ONLINE - Engine.plan, operation
"move" into a temporary destination, nothing executed - with every answer recorded: HTTP
(MusicBrainz, Discogs, CTDB, gnudb, shops ...: by TagMender's own cache key, never a credential),
the local release index's rows, the original files' fingerprints and the scans' readings. Each
variant (the tags as they are; the tags without release IDs or TagMender's marks) is planned,
then planned again on its own output tags (idempotence).

Answers the user's TagMender cache already holds are taken from it (opened read only), as
TagMender would; the rest is asked at TagMender's own pace, shared with a running TagMender.
Nothing is ever written below a library folder: images and PDFs are copied OUT of it into the
temporary tree, and TagMender's own state stays apart (XDG_STATE_HOME is a scratch folder).

Everything it writes is under $TAGMENDER_REPLAY_HOME (default
~/.local/share/tagmender/benchmark/replay), never in the repository:
  config.json        {"roots": [[library folder, profile name], ...]} - where to look for the
                     folders and which profile plans each (the first root containing a folder)
  dirindex.json      the folders below the roots (made by --index-dirs; names only)
  folders.json       intervention -> the folders it names (found by name; --map)
  folders_override.json  {"<n>": ["/abs/folder", ...] | []} your corrections, win over folders.json
  cases/<id>/        one case (see tools/replay_lib.py)

  python3 tools/replay_capture.py --index-dirs          # walk the roots (names only, slow on NFS)
  python3 tools/replay_capture.py --map                 # match the inventory to folders
  python3 tools/replay_capture.py [--limit N] [--max-files 600] [--only TEXT] [--redo]
  python3 tools/replay_capture.py --recapture-missing [RUN]   # RPL-1, see below

Resume-safe: a case with a capture.json is skipped (unless --redo or its capture failed and
--retry-failed).

--recapture-missing: the cases the latest replay (runs/*-replay.json, or RUN) reported misses
for - TagMender now asks something the recording does not hold - are planned online again from
their recording, each recorded answer given from it, so only what is missing is asked (TagMender's
own Http: its pace, User-Agent and the user's cache; one request at a time). Their skeletons stay
as captured; their recordings and baselines (capture.json "recaptured") are completed.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_HOME = Path(os.environ.get("TAGMENDER_REPLAY_HOME") or "~/.local/share/tagmender/benchmark/replay").expanduser()
# TagMender's state (logs, its cache, locks) apart from the running app's: a scratch folder.
# Config (profiles; credentials, which TagMender reads itself), data (the release index, read
# only) and the shared pace file (XDG_CACHE_HOME) stay the user's.
_USER_STATE = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "tagmender"
os.environ["XDG_STATE_HOME"] = str(_HOME / "_scratch" / "state")
os.environ["TAGMENDER_NO_PLUGINS"] = "1"
# MusicBrainz's own answers only (LOC-1): a local MusicBrainz dump (mb_data.sqlite) would answer
# inside Http.get_text, and the recording would keep those local answers as MusicBrainz's
os.environ["TAGMENDER_NO_MB_LOCAL"] = "1"
# (DGL-LOC: likewise Discogs' own answers, never its local dump's)
os.environ["TAGMENDER_NO_DISCOGS_LOCAL"] = "1"
_ROOT = Path(__file__).resolve().parent.parent
os.environ["TAGMENDER_DISCOGS_PLUGIN"] = str(_ROOT / "plugins_builtin" / "discogs")
os.environ.pop("TAGMENDER_PACE_ALONE", None)

import argparse  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
import unicodedata  # noqa: E402

for _p in (_ROOT, _ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import replay_lib as rl  # noqa: E402

INVENTORY = _HOME.parent / "interventions.json"
USER_CACHE = _USER_STATE / "cache.sqlite"


def say(*a):
    print(*a, flush=True)


def load_config() -> dict:
    p = _HOME / "config.json"
    if not p.is_file():
        sys.exit(f"{p} is missing: write {{\"roots\": [[\"/library/folder\", \"Profile name\"], ...]}}")
    return json.loads(p.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Folders: the dirs below the roots, and the inventory's albums matched to them by name
# --------------------------------------------------------------------------

def index_dirs(cfg) -> None:
    out = []
    t = time.time()
    for root, _prof in cfg["roots"]:
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if not d.startswith(".")]
            na = sum(1 for f in fns if os.path.splitext(f)[1].lower() in rl.AUDIO_EXT)
            out.append([dp, na, len(dns)])
    rl.write_json(_HOME / "dirindex.json", out)
    say(f"{len(out)} folders in {time.time() - t:.0f}s")


def norm_tokens(s: str) -> list[str]:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    return [w for w in re.split(r"[^a-z0-9]+", s) if w]


_META = re.compile(r"\((?:again|watch|watched|batch|extreme watch|reload|download|box|row|apply|"
                   r"\+\s*\d+[^)]*|\d+ albums[^)]*|disc \d+|\d+ files|screenshot|partial set|"
                   r"[^)]*\.jpg|[^)]*watch[^)]*)\)", re.I)
_SKIP_ALBUM = re.compile(r"^\(|^watched|^\s*$|general|overview", re.I)


def album_parts(album: str) -> list[tuple[str, str]]:
    """(artist, title) pairs an inventory "album" names ("" artist: a title alone)."""
    if _SKIP_ALBUM.search(album):
        return []
    a = _META.sub(" ", album)
    parts = []
    for piece in re.split(r"\s*[/;]\s*|,\s+(?=[A-Z0-9])", a):
        piece = piece.strip(" -")
        if not piece or len(piece) < 4:
            continue
        if " - " in piece:
            artist, title = piece.split(" - ", 1)
            parts.append((artist.strip(), title.strip()))
        else:
            parts.append(("", piece))
    # a leading "Artist - A / B": B is the artist's too
    if parts and parts[0][0]:
        parts = [(p[0] or parts[0][0], p[1]) if i else p for i, p in enumerate(parts)]
    return parts


def _subtree_counts(entries):
    total = {}
    for path, na, _nd in entries:
        total[path] = total.get(path, 0) + na
        p = os.path.dirname(path)
        while p and p != "/" and len(p) > 1:
            total[p] = total.get(p, 0) + na
            p = os.path.dirname(p)
    return total


def _artist_of(path, roots):
    """The first folder below the root PATH is in (the artist folder, mostly)."""
    for r in roots:
        if path.startswith(r.rstrip("/") + "/"):
            return path[len(r.rstrip("/")) + 1:].split("/")[0]
    return path


def map_folders(cfg, max_audio=800) -> dict:
    entries = rl.read_json(_HOME / "dirindex.json")
    roots = [r for r, _ in cfg["roots"]]
    total = _subtree_counts(entries)
    names = []
    for path, _na, _nd in entries:
        if path in roots or not total.get(path):
            continue
        base = norm_tokens(os.path.basename(path))
        ctx = set(norm_tokens(" ".join(Path(path).parts[-4:])))
        names.append((path, base, ctx))
    inv = json.loads(INVENTORY.read_text(encoding="utf-8"))
    out = {}
    for n, item in enumerate(inv, 1):
        found = []
        for artist, title in album_parts(item.get("album") or ""):
            tt, at = norm_tokens(title), norm_tokens(artist)
            if not tt or sum(len(w) for w in tt) < 4:
                continue
            scored = []
            for path, base, ctx in names:
                bs = set(base)
                if not set(tt) <= bs or not set(at) <= ctx:
                    continue
                words = {w for w in bs if not w.isdigit()}
                if not at and len(tt) == 1 and words != set(tt):
                    continue                                  # (one word alone: only that name)
                if total.get(path, 0) > max_audio:
                    continue
                score = len(set(tt)) / max(1, len(words or bs))
                if not at and score < 0.5:
                    continue                                  # (a title alone: most of the name)
                scored.append((score, -len(path), path))
            scored.sort(reverse=True)
            if scored:
                best = scored[0][0]
                picked = [p for s, _l, p in scored[:3] if s >= best - 0.15]
                # a title alone found under several artists: ambiguous, left to folders_override.json
                tops = {_artist_of(p, roots) for p in picked}
                if at or len(tops) == 1:
                    found += picked
        out[str(n)] = list(dict.fromkeys(found))
    rl.write_json(_HOME / "folders.json", out)
    mapped = sum(1 for v in out.values() if v)
    say(f"{mapped} of {len(inv)} interventions name a folder found; "
        f"{len({f for v in out.values() for f in v})} folders")
    return out


def cases_from_mapping(inv) -> dict:
    mapping = rl.read_json(_HOME / "folders.json") if (_HOME / "folders.json").is_file() else {}
    over_p = _HOME / "folders_override.json"
    if over_p.is_file():
        mapping.update(json.loads(over_p.read_text(encoding="utf-8")))
    cases = {}
    for n, item in enumerate(inv, 1):
        for folder in mapping.get(str(n)) or ():
            c = cases.setdefault(folder, {"folder": folder, "interventions": []})
            c["interventions"].append({"n": n, **{k: item.get(k) for k in (
                "date", "app", "album", "user_words", "cause", "fix_or_rule", "root_class", "problem_type",
                "class_name", "source")}})
    return cases


# --------------------------------------------------------------------------
# One case
# --------------------------------------------------------------------------

def locate(cfg, folder: str):
    """(profile name, the folders between its root and FOLDER) for FOLDER."""
    best = None
    for root, prof in cfg["roots"]:
        r = os.path.abspath(root)
        if folder == r or folder.startswith(r + os.sep):
            if best is None or len(r) > len(best[0]):
                best = (r, prof)
    if best is None:
        return None, []
    rel = os.path.relpath(os.path.dirname(folder), best[0])
    parents = [] if rel in (".", "") else rel.split(os.sep)
    return best[1], parents


_SEED_FP = None


def seed_fp() -> dict:
    global _SEED_FP
    if _SEED_FP is None:
        _SEED_FP = {}
        if USER_CACHE.is_file():
            try:
                c = sqlite3.connect(f"file:{USER_CACHE}?mode=ro", uri=True, timeout=30)
                for k, v in c.execute("SELECT key, value FROM ocr_cache WHERE key LIKE 'fp:%'"):
                    try:
                        _SEED_FP[k] = json.loads(v)
                    except ValueError:
                        pass
                c.close()
            except sqlite3.Error:
                pass
    return _SEED_FP


def capture_case(cfg, c: dict, max_files: int) -> dict:
    import engine
    import match_albums as ma
    import profiles as pf
    import version
    folder = Path(c["folder"])
    cid = rl.case_id(folder)
    cdir = _HOME / "cases" / cid
    cdir.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if not folder.is_dir():
        return {"status": "missing", "folder": str(folder)}
    skel = rl.capture_skeleton(folder, cdir)
    rl.write_json(cdir / "skeleton.json", skel)
    n_audio = sum(1 for e in skel["files"] if e.get("kind") == "audio")
    if not n_audio:
        return {"status": "no_audio"}
    if n_audio > max_files:
        return {"status": "too_big", "audio": n_audio}
    prof_name, parents = locate(cfg, str(folder))
    if not prof_name:
        return {"status": "no_root"}
    prof = pf.load(prof_name)
    had_index = engine._index_conn() is not None
    case = {"id": cid, "folder": str(folder), "name": folder.name, "interventions": c["interventions"],
            "profile_name": prof_name, "profile": dict(prof.data), "parents": parents,
            "expected": rl.expected_of(skel), "had_index": had_index,
            "captured_with": {"version": getattr(version, "VERSION", "?"), "ocr_version": ma.OCR_VERSION},
            "audio_files": n_audio}
    rec = rl.Recording()
    results, scores, seed_hits = plan_recorded(case, skel, cdir, folder, rec)
    rl.write_json(cdir / "case.json", case)
    rl.write_json(cdir / "record.json.gz", rec.as_dict())
    return {"status": "ok", "seconds": round(time.time() - t0, 1), "results": results, "scores": scores,
            "requests": {"http": len(rec.http), "raw": len(rec.raw), "index": len(rec.index), "fp": len(rec.fp),
                         "ocr": len(rec.ocr), "from_user_cache": seed_hits}}


def plan_recorded(case: dict, skel: dict, cdir: Path, folder: Path, rec) -> tuple[dict, dict, int]:
    """CASE planned ONLINE (each variant, then again on its own output tags: rl.plan_variants,
    the replay's own steps) with every answer recorded in REC. An answer REC already holds is
    given from it, never asked again (a re-capture asks only what is missing). Sets
    case["settings"]. Returns (results, scores, answers taken from the user's cache)."""
    import engine
    work = _HOME / "_scratch" / case["id"]
    if work.exists():
        shutil.rmtree(work)
    digests = [e["digest"] for e in skel["files"] if e.get("kind") == "image" and e.get("digest")]
    seed_ocr = rl.ocr_rows_for(USER_CACHE, digests)
    originals = {e["rel"]: str(folder / e["rel"]) for e in skel["files"] if e.get("kind") == "audio"}
    days = engine._refresh_days()
    with rl.CaseSession(case, rec, "record", work, seed=USER_CACHE if USER_CACHE.is_file() else None,
                        max_age=days * 86400 if days else None, originals=originals, seed_fp=seed_fp(),
                        seed_ocr=seed_ocr) as s:
        results = rl.plan_variants(case, skel, cdir, work / "trees", s.make_engine, originals=folder,
                                   rec=rec, mode="record", progress=say)
        case["settings"] = s.snap
        seed_hits = getattr(s.http, "seed_hits", 0)
    # the scan readings this case made or took from the user's cache (content keyed; the
    # path-keyed ones - fingerprints, documents - are recorded by the stand-ins)
    try:
        db = sqlite3.connect(str(work / "cache.sqlite"))
        for k, v in db.execute("SELECT key, value FROM ocr_cache"):
            if not k.startswith(("fp:", "docs:", "pdf-deep:")):
                rec.ocr[k] = v
        db.close()
    except sqlite3.Error:
        pass
    scores = {v: rl.score_variant(skel, case["expected"], results[v], v) for v in results}
    shutil.rmtree(work, ignore_errors=True)
    return results, scores, seed_hits


def latest_run() -> Path | None:
    runs = sorted((_HOME / "runs").glob("*-replay.json")) if (_HOME / "runs").is_dir() else []
    return runs[-1] if runs else None


def recapture_case(cdir: Path, run_name: str) -> dict:
    """RPL-1: an existing case completed with what its replay asked and the recording did not hold.
    Its skeleton and what was recorded stay as they are; it is planned online again from them,
    every recorded answer given from the recording, so only what is missing is asked - through
    TagMender's own Http (its pace, shared with a running TagMender; its User-Agent; the user's
    cache first), one request at a time as TagMender asks it. The recording, the case's settings
    and its baseline (capture.json) are updated."""
    import version
    case = rl.read_json(cdir / "case.json")
    skel = rl.read_json(cdir / "skeleton.json")
    folder = Path(case["folder"])
    if not folder.is_dir():
        return {"status": "missing"}                      # (its fingerprints and scans come from there)
    rec = rl.Recording.load(cdir / "record.json.gz")
    rec.no_busy = True
    before = {k: len(getattr(rec, k)) for k in ("http", "raw", "index", "fp", "ocr")}
    t0 = time.time()
    results, scores, seed_hits = plan_recorded(case, skel, cdir, folder, rec)
    if rec.busy:
        # (a database was busy or down: nothing of this pass is kept - its plan saw the failure)
        return {"status": f"busy ({rec.busy} answers): left as it was, asked again later"}
    added = {k: len(getattr(rec, k)) - n for k, n in before.items()}
    case["recaptured_with"] = {"version": getattr(version, "VERSION", "?")}
    rl.write_json(cdir / "case.json", case)
    rl.write_json(cdir / "record.json.gz", rec.as_dict())
    return {"status": "ok", "seconds": round(time.time() - t0, 1), "results": results, "scores": scores,
            "added": added, "from_user_cache": seed_hits, "from_run": run_name}


def recapture_missing(run: Path | None = None) -> int:
    """Every case the latest replay (RUN: runs/<time>-replay.json) reported misses for, completed
    (recapture_case). Returns how many were."""
    run = run or latest_run()
    if run is None:
        say("no replay run yet (tools/replay_run.py)")
        return 0
    data = rl.read_json(run)
    todo = [r for r in data.get("results") or () if r.get("misses") and r.get("id")]
    say(f"{len(todo)} cases of {run.name} asked what was not recorded")
    done = 0
    for n, r in enumerate(todo, 1):
        cdir = _HOME / "cases" / r["id"]
        cap_p = cdir / "capture.json"
        if not (cdir / "case.json").is_file() or not cap_p.is_file():
            say(f"[{n}] {r['id']}: no such case")
            continue
        say(f"[{n}] {r['id']} ({r['misses']} missed)")
        try:
            got = recapture_case(cdir, run.name)
        except Exception as exc:                          # noqa: BLE001 - one case's failure is reported
            say(f"    -> error {type(exc).__name__}: {exc}"[:400])
            continue
        if got["status"] != "ok":
            say(f"    -> {got['status']}: not completed")
            continue
        cap = rl.read_json(cap_p)
        cap.update(results=got["results"], scores=got["scores"])
        cap["recaptured"] = {**got["added"], "from_user_cache": got["from_user_cache"], "from_run": got["from_run"],
                             "seconds": got["seconds"], "when": time.strftime("%Y-%m-%d %H:%M:%S")}
        rl.write_json(cap_p, cap)
        say(f"    -> added {got['added']} {got['seconds']}s")
        done += 1
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--index-dirs", action="store_true", help="walk the roots (names only) into dirindex.json")
    ap.add_argument("--map", action="store_true", help="match the inventory's albums to folders (folders.json)")
    ap.add_argument("--limit", type=int, default=0, help="capture at most N cases this run")
    ap.add_argument("--max-files", type=int, default=600, help="skip a folder of more audio files than this")
    ap.add_argument("--only", default="", help="only folders whose path contains TEXT")
    ap.add_argument("--redo", action="store_true", help="capture again cases captured before")
    ap.add_argument("--retry-failed", action="store_true", help="capture again cases whose capture failed")
    ap.add_argument("--recapture-missing", nargs="?", const="", default=None, metavar="RUN",
                    help="complete the cases the latest replay (or runs/RUN) reported misses for: only "
                         "what was not recorded is asked")
    a = ap.parse_args(argv)
    if a.recapture_missing is not None:
        run = None
        if a.recapture_missing:
            run = Path(a.recapture_missing)
            run = run if run.is_file() else _HOME / "runs" / a.recapture_missing
        recapture_missing(run)
        return 0
    cfg = load_config()
    if a.index_dirs:
        index_dirs(cfg)
        return 0
    if a.map:
        map_folders(cfg)
        return 0
    inv = json.loads(INVENTORY.read_text(encoding="utf-8"))
    cases = cases_from_mapping(inv)
    if a.only:
        cases = {k: v for k, v in cases.items() if a.only.lower() in k.lower()}
    entries = {p: na for p, na, _nd in rl.read_json(_HOME / "dirindex.json")} if (_HOME / "dirindex.json").is_file() else {}
    tot = _subtree_counts([[p, na, 0] for p, na in entries.items()]) if entries else {}
    order = sorted(cases.values(), key=lambda c: (tot.get(c["folder"], 0), c["folder"]))
    done = 0
    say(f"{len(order)} folders named by the inventory")
    for c in order:
        cdir = _HOME / "cases" / rl.case_id(c["folder"])
        cap = cdir / "capture.json"
        if cap.is_file() and not a.redo:
            st = rl.read_json(cap).get("status")
            if not (a.retry_failed and st == "error"):
                continue
        if a.limit and done >= a.limit:
            break
        say(f"[{done + 1}] {c['folder']}")
        try:
            r = capture_case(cfg, c, a.max_files)
        except Exception as exc:                          # noqa: BLE001 - one case's failure is recorded
            r = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:400],
                 "trace": traceback.format_exc()[-3000:]}
        r["folder"], r["interventions"] = c["folder"], [i["n"] for i in c["interventions"]]
        r["when"] = time.strftime("%Y-%m-%d %H:%M:%S")
        cdir.mkdir(parents=True, exist_ok=True)
        rl.write_json(cap, r)
        ok = {v: s.get("ok") for v, s in (r.get("scores") or {}).items()}
        say(f"    -> {r['status']} {r.get('seconds', '')}s {ok} {r.get('error', '')}")
        done += 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
