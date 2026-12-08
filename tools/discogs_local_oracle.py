#!/usr/bin/env python3
"""tools/discogs_local_oracle.py - DGL-LOC: the local Discogs answers (discogs_local.py) against real ones.

    python3 tools/discogs_local_oracle.py [--cases DIR] [--data PATH] [--paths 15] [--shape SUBSTRING]

For every recorded Discogs answer in the replay cases (``<DIR>/*/record.json.gz``, key "http":
{url: {"host", "body"}}; default ``~/.local/share/tagmender/benchmark/replay/cases``),
``discogs_local.answer(url)`` is compared with the recorded body field by field (:func:`compare`).
A search's or a master's versions are compared result by result (matched by release id): which
results the two have ("set") and their order are counted apart. Printed per URL shape: how many
agree, drift (some field differs) or are missing locally (None: the network would be asked), then
the fields that drift most often.

Nothing is written; the network is never asked. The data file is read-only (default: the one
TagMender uses, ``$XDG_DATA_HOME/tagmender/discogs_data.sqlite``).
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

import discogs_local  # noqa: E402

#: Keys the recorded answers have that the dump does not give: pictures, marketplace and
#: community figures, the dates a release was added or changed, its estimated weight, Discogs'
#: sale flags, videos (left out of the data), search facets and per-user data.
IGNORED = frozenset({"images", "thumb", "thumbnail_url", "cover_image", "community", "date_added", "date_changed",
                     "num_for_sale", "lowest_price", "estimated_weight", "blocked_from_sale", "is_offensive",
                     "videos", "user_data", "stats", "filters", "pagination"})


def shape(url: str) -> str | None:
    """The shape of URL (ids and codes left out), or None for one not of the slice."""
    s = url.split("api.discogs.com/", 1)[-1]
    if re.fullmatch(r"releases/\d+", s):
        return "releases/<id>"
    if re.fullmatch(r"masters/\d+/versions\?per_page=\d+", s):
        return "masters/<id>/versions"
    m = re.fullmatch(r"database/search\?type=release&per_page=\d+&(barcode|catno)=[^&]*", s)
    if m:
        return f"database/search {m.group(1)}="
    return None


def _norm(path: str) -> str:
    return re.sub(r"\[\d+\]", "[]", path)


def compare(local, recorded, path: str = "") -> list[tuple[str, str]]:
    """[(path, kind)] where LOCAL differs from RECORDED: kind "value", "missing" (recorded has
    the key, local not) or "extra". IGNORED keys are left out. [] when they agree."""
    out: list[tuple[str, str]] = []
    if isinstance(local, dict) and isinstance(recorded, dict):
        for k in recorded.keys() | local.keys():
            if k in IGNORED or (k == "uri" and not path):    # (a release's own page address is live-only: L4)
                continue
            p = f"{path}.{k}" if path else k
            if k not in local:
                out.append((p, "missing"))
            elif k not in recorded:
                out.append((p, "extra"))
            else:
                out += compare(local[k], recorded[k], p)
        return out
    if isinstance(local, list) and isinstance(recorded, list):
        if len(local) != len(recorded):
            return [(path, "value")]
        for i, (a, b) in enumerate(zip(local, recorded)):
            out += compare(a, b, f"{path}[{i}]")
        return out
    return [] if local == recorded else [(path, "value")]


def compare_list(local: list, recorded: list, path: str) -> list[tuple[str, str]]:
    """A search's results or a master's versions: the ids each has, their order, then each
    shared one's fields."""
    out = []
    a = {r.get("id"): r for r in local}
    b = {r.get("id"): r for r in recorded}
    if set(a) - set(b):
        out.append((f"{path} (set: local has more)", "value"))
    if set(b) - set(a):
        out.append((f"{path} (set: Discogs has more)", "value"))
    shared = [i for i in b if i in a]
    if [i for i in a if i in b] != shared:
        out.append((f"{path} (order)", "value"))
    for i in shared:
        out += compare(a[i], b[i], f"{path}[]")
    return out


def cases(root: Path):
    """(url, recorded body) of every recorded Discogs answer in the cases."""
    for f in sorted(root.glob("*/record.json.gz")):
        try:
            data = json.load(gzip.open(f))
        except (OSError, ValueError):
            continue
        for url, v in (data.get("http") or {}).items():
            if (v or {}).get("host") != "discogs" or "error" in v or not isinstance(v.get("body"), str):
                continue
            try:
                yield url, json.loads(v["body"])
            except ValueError:
                continue


def run(root: Path, out=print, top_paths: int = 15, only: str = "") -> dict:
    """Compare; print the table; return {shape: Counter(agree/drift/missing)}."""
    counts: dict = defaultdict(Counter)
    drift_paths: dict = defaultdict(Counter)
    seen = set()
    for url, body in cases(root):
        s = shape(url)
        if s is None or url in seen or (only and only not in s):
            continue
        seen.add(url)
        got = discogs_local.answer(url)
        if got is None:
            counts[s]["missing"] += 1
            continue
        got = json.loads(got)
        if s == "releases/<id>":
            diffs = compare(got, body)
        else:
            key = "results" if "results" in body else "versions"
            diffs = compare_list(got.get(key) or [], body.get(key) or [], key)
            if (got.get("pagination") or {}).get("items") != (body.get("pagination") or {}).get("items"):
                diffs.append(("pagination.items", "value"))
        if diffs:
            counts[s]["drift"] += 1
            for p, kind in {(_norm(p), kind) for p, kind in diffs}:
                drift_paths[s][f"{p} ({kind})"] += 1
        else:
            counts[s]["agree"] += 1
    for key in sorted(counts, key=lambda k: -sum(counts[k].values())):
        c = counts[key]
        out(f"{sum(c.values()):5d}  agree {c['agree']:5d}  drift {c['drift']:5d}  missing {c['missing']:5d}  {key}")
        for p, n in drift_paths[key].most_common(top_paths):
            out(f"           {n:5d}  {p}")
    return counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cases", default=str(Path("~/.local/share/tagmender/benchmark/replay/cases").expanduser()))
    ap.add_argument("--data", help="the data file (default: TagMender's own)")
    ap.add_argument("--paths", type=int, default=15, help="drifting fields shown per shape")
    ap.add_argument("--shape", default="", help="only the shapes holding this text")
    a = ap.parse_args(argv)
    if a.data:
        discogs_local.DATA_PATH = a.data
    info = discogs_local.dump_info()
    if info is None:
        print("no local Discogs data (build it: tools/build_discogs_data.py), "
              "or TAGMENDER_NO_DISCOGS_LOCAL is set", file=sys.stderr)
        return 1
    print(f"local data: dump {info[1]}; cases: {a.cases}")
    run(Path(a.cases).expanduser(), top_paths=a.paths, only=a.shape)
    return 0


if __name__ == "__main__":
    sys.exit(main())
