#!/usr/bin/env python3
"""tools/mb_local_oracle.py - LOC-1: the local MusicBrainz answers (mb_local.py) against real ones.

    python3 tools/mb_local_oracle.py [--cases DIR] [--data PATH] [--paths 15] [--shape SUBSTRING]

For every recorded MusicBrainz answer of a slice-1 shape in the replay cases (``<DIR>/*/record.
json.gz``, key "http": {url: {"host", "body"}}; default ``~/.local/share/tagmender/benchmark/
replay/cases``), ``mb_local.answer(url)`` is compared with the recorded body field by field
(:func:`compare`). Printed per URL shape: how many agree, drift (some field differs) or are
missing locally (None: the network would be asked), then the fields that drift most often.

Nothing is written; the network is never asked. The data file is read-only (default: the one
TagMender uses, ``$XDG_DATA_HOME/tagmender/mb_data.sqlite``).
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mb_local  # noqa: E402

#: Keys the recorded answers have that the local data does not reproduce and the engine does not
#: read: the Cover Art Archive's own counts (another database).
IGNORED = frozenset({"cover-art-archive"})
#: Keys the local data does not reproduce that the engine (match_albums, engine, mb_tags,
#: match_core) does not read either: left out too with --engine.
NOT_READ = frozenset({"iso-3166-2-codes", "iso-3166-3-codes"})
#: Lists whose order MusicBrainz does not define for the engine (compared sorted).
UNORDERED = {"relations": lambda r: (str(r.get("type")), str((r.get("url") or {}).get("resource")))}

_MBID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def shape(url: str) -> str | None:
    """The slice-1 shape of URL (its MBIDs, codes and offsets left out), or None for another."""
    s = re.sub(_MBID, "<mbid>", url.split("/ws/2/", 1)[-1])
    s = re.sub(r"^discid/[^?]+\?toc=[^&]+", "discid/<id>?toc=<toc>", s)
    s = re.sub(r"^isrc/[^?]+", "isrc/<isrc>", s)
    s = re.sub(r"&offset=\d+", "&offset=<n>", s)
    if "query=" in s:
        return None
    ok = re.fullmatch(r"release/<mbid>\?inc=[a-z+-]+&fmt=json", s) or \
        re.fullmatch(r"release\?release-group=<mbid>&inc=[a-z+-]+&limit=\d+&fmt=json(&offset=<n>)?", s) or \
        s.startswith("discid/<id>?") or s.startswith("isrc/<isrc>?") or \
        re.fullmatch(r"release-group/<mbid>\?inc=url-rels&fmt=json", s)
    if not ok:
        return None
    if s.startswith("release/<mbid>?inc="):
        incs = set(s.split("inc=")[1].split("&")[0].split("+"))
        if not incs <= mb_local.RELEASE_INCS:
            return None                                  # (mb_tags' long inc: slice 2)
    return s


def _norm(path: str) -> str:
    return re.sub(r"\[\d+\]", "[]", path)


def compare(local, recorded, path: str = "", ignored=IGNORED) -> list[tuple[str, str]]:
    """[(path, kind)] where LOCAL differs from RECORDED: kind "value" (another value or list
    length), "missing" (recorded has the key, local not) or "extra" (local has it, recorded
    not). IGNORED keys are left out; UNORDERED lists compared sorted. [] when they agree."""
    out: list[tuple[str, str]] = []
    if isinstance(local, dict) and isinstance(recorded, dict):
        for k in recorded.keys() | local.keys():
            if k in ignored:
                continue
            p = f"{path}.{k}" if path else k
            if k not in local:
                out.append((p, "missing"))
            elif k not in recorded:
                out.append((p, "extra"))
            else:
                a, b = local[k], recorded[k]
                if k in UNORDERED and isinstance(a, list) and isinstance(b, list):
                    a, b = sorted(a, key=UNORDERED[k]), sorted(b, key=UNORDERED[k])
                out += compare(a, b, p, ignored)
        return out
    if isinstance(local, list) and isinstance(recorded, list):
        if len(local) != len(recorded):
            return [(path, "value")]
        for i, (a, b) in enumerate(zip(local, recorded)):
            out += compare(a, b, f"{path}[{i}]", ignored)
        return out
    return [] if local == recorded else [(path, "value")]


def cases(root: Path):
    """(url, recorded body or None) of every recorded MusicBrainz GET in the cases."""
    for f in sorted(root.glob("*/record.json.gz")):
        try:
            data = json.load(gzip.open(f))
        except (OSError, ValueError):
            continue
        for url, v in (data.get("http") or {}).items():
            if (v or {}).get("host") != "mb" or "error" in v:
                continue
            body = v.get("body")
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except ValueError:
                    continue
            yield url, body


def run(root: Path, out=print, top_paths: int = 15, only: str = "", engine: bool = False) -> dict:
    """Compare; print the table; return {shape: Counter(agree/drift/missing/...)}."""
    counts: dict = defaultdict(Counter)
    drift_paths: dict = defaultdict(Counter)
    seen = set()
    for url, body in cases(root):
        s = shape(url)
        if s is None or url in seen or (only and only not in s):
            continue
        seen.add(url)
        key = re.sub(r"&offset=<n>$", "", s)
        got = mb_local.answer(url)
        if got is None:
            counts[key]["missing"] += 1
            continue
        if body is None:
            counts[key]["drift (MusicBrainz had none)"] += 1
            continue
        diffs = compare(json.loads(got), body, ignored=IGNORED | NOT_READ if engine else IGNORED)
        if diffs:
            counts[key]["drift"] += 1
            for p, kind in {(_norm(p), kind) for p, kind in diffs}:
                drift_paths[key][f"{p} ({kind})"] += 1
        else:
            counts[key]["agree"] += 1
    for key in sorted(counts, key=lambda k: -sum(counts[k].values())):
        c = counts[key]
        out(f"{sum(c.values()):5d}  agree {c['agree']:5d}  drift {c['drift']:5d}  missing {c['missing']:5d}"
            + (f"  (MusicBrainz had none: {c['drift (MusicBrainz had none)']})"
               if c["drift (MusicBrainz had none)"] else "") + f"  {key}")
        for p, n in drift_paths[key].most_common(top_paths):
            out(f"           {n:5d}  {p}")
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", default=str(Path("~/.local/share/tagmender/benchmark/replay/cases").expanduser()))
    ap.add_argument("--data", help="the data file (default: TagMender's own)")
    ap.add_argument("--paths", type=int, default=15, help="drifting fields shown per shape")
    ap.add_argument("--shape", default="", help="only the shapes holding this text")
    ap.add_argument("--engine", action="store_true",
                    help="leave out the fields the engine does not read (NOT_READ) as well")
    a = ap.parse_args(argv)
    if a.data:
        mb_local.DATA_PATH = a.data
    info = mb_local.dump_info()
    if info is None:
        print("no local MusicBrainz data (build it: tools/build_release_index.py --with-data), "
              "or TAGMENDER_NO_MB_LOCAL is set", file=sys.stderr)
        return 1
    print(f"local data: dump {info[1]}; cases: {a.cases}")
    run(Path(a.cases).expanduser(), top_paths=a.paths, only=a.shape, engine=a.engine)
    return 0


if __name__ == "__main__":
    sys.exit(main())
