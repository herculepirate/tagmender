#!/usr/bin/env python3
"""tools/run_gen_benchmark.py - run TagMender on generated benchmark cases, offline, and score it.

Generates the cases (tools/gen_benchmark.py; --perturb mix perturbs them as real collections
are) one at a time - generate, plan, score, delete: never all on disk - unless --cases names an
existing set (each case copied to a scratch folder first), and runs Engine.plan READ ONLY on
each (operation "move" into an empty temporary destination; nothing is executed) with
tools/index_http.IndexHttp as MusicBrainz (no network: Discogs, AcoustID and the web are off).
A case's hidden releases (not_in_db, pressing_missing, discogs_only) are hidden from the stub and
from the engine's release index alike (index_http.install_hiding; the index is never written).
A numeric_titles case's releases are served with track titles starting with a number, as its
files carry them (IndexHttp.numeric_gids). The NEG_KINDS frankenstein, same_title_other_artist and
other_performance are unknown units (below), and so is a soundboard (gen 7: a live show no
database lists).

Scores per unit (an album that must be one), against its case.json:

  joined         all its files are one plan album, nothing else in it
  album          the planned release group: exact (the unit's own), tie (another group of the
                 same discs - the files cannot tell them apart), wrong, none (no identification)
  pressing       the planned release: exact (the unit's release), tie (another release of the
                 same discs), album_level (no release ID, the right group: PRF-1), wrong, none
  unknown units  (the release is not in the index) right when no release or group is claimed;
                 a claim is a false identification - every piece of the unit judged (2026-12-08),
                 except a claim whose every disc is a disc of the hidden release: "contain", apart. So is a unit whose own release group has no
                 release left the engine sees while its accept list holds only lookalikes of
                 unrelated groups (lookalike_only - decision 20: the album is not there)
  unreachable    (gen 6) a unit whose every file's length is made up (the index and - with
                 --real - its recordings know none): reported apart ("unrch"), never in album%;
                 only a wrong album counts against its case
  discs_ok       every file's planned disc number is its disc's position on the release
  held           the album waits for a tick or a decision (entry "held")      - must be 0
  in_place       no file of it is moved (tagged in place, or left as it is)
  wrong_joins    plan albums holding files of two units                        - must be 0
  wrong_moves    files of a unit planned apart                                 - must be 0
  idempotent     the planned tags written onto the (scratch) files, planned again: the same
                 joins, release and group (--no-idem: not checked)
  seconds        Engine.plan's time for the case (the second plan not counted)

Results go to <work>/results-<run>.w<k>.jsonl as each case ends: a run stopped is resumed by
running it again (--fresh starts over); --workers K runs K processes, each with its own engine
and index connections (read-only). The summary is by perturbation, by kind and overall; a run of
--focus boxes (gen 7) by box shape too (large, partial, original_albums, discogs_only, disc_alone,
two_boxes).

    python3 tools/run_gen_benchmark.py --synthetic --n 10 --seed 1
    python3 tools/run_gen_benchmark.py --index ~/.local/share/tagmender/release_index.sqlite --n 1000 --seed 11 \
        --perturb mix --workers 6
    python3 tools/run_gen_benchmark.py --cases DIR            # cases generated before (copied, then scored)
    python3 tools/run_gen_benchmark.py --n 1000 --seed 11 --perturb mix --workers 12 --real
    python3 tools/run_gen_benchmark.py --focus boxes --n 500 --seed 11 --workers 12 --real
    python3 tools/run_gen_benchmark.py --perturb soundboard --n 100 --seed 11 --workers 12 --real

--real (generator version 6, decision 20): the same releases and layouts, with the real track
titles, track artists, dates and recording lengths of the local MusicBrainz data file
(--mb-data, default ~/.local/share/tagmender/mb_data.sqlite) in the files, and the stub answering
releases, groups and artists from it (index_http real mode). Its results are a run of their own
("-real").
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
import multiprocessing  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import sqlite3  # noqa: E402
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

AUDIO = (".flac", ".mp3", ".m4a")
HIDDEN_DB = None                     # (this process's hidden-release list: index_http.install_hiding)

# (the engine opens the release index as release_index.open_index() - no path: the default one,
# linked in the isolated data folder by use_index - and is given the hiding views; a path named
# (the generator, the scorer's look-ups) opens the whole index)
_open_index = ri.open_index


def _open_index_hiding(path=None):
    conn = _open_index(path)
    if conn is not None and path is None and HIDDEN_DB is not None:
        ih.install_hiding(conn, HIDDEN_DB)
    return conn


ri.open_index = _open_index_hiding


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
    """SRC's KEY tag (TagMender's own reading, any format: tagio.read), "" when none."""
    if not src:
        return ""
    try:
        import tagio
        v = tagio.read(src).get(key)
        return str(v[0]) if v else ""
    except Exception:                                   # noqa: BLE001
        return ""


def _planned_disc(fe, src):
    ch = fe.get("changes") or {}
    v = ch.get("discnumber")
    if v is None:
        v = _tag_of(src, "discnumber")
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    s = str(v or "").split("/")[0].strip()
    return int(s) if s.isdigit() else None


_DISC_DIR = re.compile(r"^(disc|cd|disk|side)\s*[-_.]?\s*\d+\b", re.I)


def _album_root(dst: str) -> str:
    """The album folder a planned destination is in (its "Disc 01" folder's parent)."""
    d = Path(dst).parent
    return str(d.parent if _DISC_DIR.match(d.name) else d)


def lookalike_only(u, case, group_visible=None) -> bool:
    """Decision 20: a unit whose own release group has no release left the engine can see (all
    hidden) while its accept list holds only lookalike releases of UNRELATED groups (same discs
    by their lengths) - the album is not there: it is scored as unknown (right when nothing is
    claimed), never as needing an unrelated group. Gen 6 records "own_group_visible"; an older
    case's is asked of GROUP_VISIBLE(group, hidden gids) when given."""
    if u.get("expect_unknown") or not u.get("pressing_unprovable") or not u.get("group"):
        return False
    n = u.get("own_group_visible")
    if n is None and group_visible is not None:
        n = group_visible(u["group"], set(case.get("hidden_gids") or ()))
    return n == 0


def score_case(case, case_dir: Path, plan: dict, rg_of=None, group_visible=None, contained=None) -> dict:
    """The case's scores from Engine.plan's result. RG_OF(release MBID): its release group (the
    whole index's - a release hidden from the engine is still known to the scorer).
    GROUP_VISIBLE(group, hidden gids): the group's releases the engine sees (lookalike_only).
    CONTAINED(release MBID or None, release group or None, unit): every disc of the claimed release
    (any release of the claimed group) is a disc of the unit's hidden release (contained_id)."""
    rg_of = rg_of or (lambda _g: None)
    where = {}                                           # abs src -> (album index, op, planned disc, root)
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
        # (decision 20: its own group all hidden, only unrelated lookalikes left - unknown)
        lookalike = lookalike_only(u, case, group_visible)
        acc_gids = [] if lookalike else (u.get("accept_gids") or [])
        acc_groups = [] if lookalike else (u.get("accept_groups") or [])
        # (an identified album whose pressing is unproven carries no release ID, only its release
        # group - PRF-1: right when that group is one of the unit's releases')
        album_level = bool(joined and not rid and a.get("status") == "identified" and a.get("release_group"))
        release_ok = bool(joined and ((rid and rid in acc_gids) or
                                      (album_level and a["release_group"] in acc_groups)))
        planned_rg = (rg_of(rid) if rid else None) or (a.get("release_group") if a.get("status") == "identified" else None) or None
        truth_rg = u.get("group") or (rg_of(u["gid"]) if u.get("gid") else None)
        unknown = bool(u.get("expect_unknown")) or lookalike
        # (gen 6: every length of its files made up - nothing in their content can name it;
        # reported apart, never in album%)
        unreachable = bool(u.get("unreachable")) and not unknown and u["role"] != "foreign"
        if not joined:
            album = "none" if not planned_rg else "split"
        elif not planned_rg:
            album = "none"
        elif planned_rg == truth_rg and not unknown:
            album = "exact"
        elif planned_rg in acc_groups:
            album = "tie"
        else:
            album = "wrong"
        if not joined or not (rid or album_level):
            pressing = "none"
        elif rid and rid == u.get("gid") and not unknown:
            pressing = "exact"
        elif rid and rid in acc_gids:
            pressing = "tie"
        elif not rid and album in ("exact", "tie"):
            pressing = "album_level"
        else:
            pressing = "wrong"
        # (every piece of an unknown unit is judged, not only the main one - 2026-12-08: a claim on a
        # release all of whose discs are the hidden release's own is CONTAINED, apart; any other claim,
        # a release with discs the copy lacks or an unrelated one, is a false identification)
        claims = []
        if unknown:
            for k in sorted(ks):
                b = info[k]
                if b.get("status") != "identified":
                    continue
                krid = b.get("release_id") or None
                krg = (rg_of(krid) if krid else None) or b.get("release_group") or None
                if krid or krg:
                    claims.append((krid, krg))
        hidden_unit = bool(u.get("expect_unknown")) and u["role"] == "release" and u.get("gid") and not lookalike
        inside = [bool(hidden_unit and contained and contained(c[0], c[1], u)) for c in claims]
        false_id = unknown and any(not x for x in inside)
        contained_id = unknown and bool(claims) and all(inside)
        discs_ok = None
        if u.get("check_discs") and joined and a.get("status") == "identified":
            discs_ok = all(p[2] == u["files"][rel] for rel, p in zip(u["files"], placed))
        in_place = not moved
        if u["role"] == "foreign":
            outcome = "joined_into_other" if u_i in {x for k in wrong_join_albums for x in album_units[k]} else "apart"
        elif unknown:
            outcome = "false_id" if false_id else "contained_id" if contained_id else "unknown_ok" if joined else \
                ("split_moved" if split else "split_kept")
        elif joined and release_ok:
            outcome = "ok"
        elif unreachable and not (joined and release_ok):
            outcome = "unreachable"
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
                          "planned_group": planned_rg, "album": album, "pressing": pressing,
                          "unknown": unknown, "false_id": false_id, "contained_id": contained_id, "lookalike_only": lookalike,
                          "unreachable": unreachable, "random_lengths": u.get("random_lengths"),
                          "pressing_unprovable": bool(u.get("pressing_unprovable")),
                          "discs_ok": discs_ok, "held": in_place, "in_place": in_place, "split": split,
                          "outcome": outcome,
                          "albums": sorted(ks), "unplanned": sum(1 for p in placed if not p),
                          "status": info[main]["status"] if main is not None else None,
                          "tier": info[main]["tier"] if main is not None else None,
                          "plan_held": info[main]["held"] if main is not None else None})
    must = [u for u in units_out if u["role"] != "foreign"]

    def unit_ok(u):
        if not u["joined"] or u["plan_held"]:
            return False
        if u["unknown"]:
            return not u["false_id"]                     # (a contained claim: not false, counted apart)
        if u.get("unreachable"):                         # (apart: only a wrong album counts against it)
            return u["album"] != "wrong"
        return u["album"] in ("exact", "tie")
    return {"wrong_joins": len(wrong_join_albums), "wrong_moves": wrong_moves,
            "units": units_out, "albums": info,
            "joined_ok": sum(1 for u in must if u["joined"]), "units_must_join": len(must),
            "release_ok": sum(1 for u in must if u["release_ok"]),
            "discs_ok": sum(1 for u in must if u["discs_ok"]),
            "discs_checked": sum(1 for u in must if u["discs_ok"] is not None),
            "held": sum(1 for u in must if u["in_place"]),
            # (ARCHITECTURE_V2 1b: every record is tagged without intervention - an album held for a
            # tick is a failure of coverage)
            "plan_held": sum(1 for u in must if u["plan_held"]),
            "case_ok": (not wrong_join_albums and not wrong_moves and all(unit_ok(u) for u in must))}


def _unit_sig(u) -> tuple:
    return (u["joined"], u["release_id"], u["planned_group"], u["status"])


def write_planned_tags(plan: dict) -> dict:
    """Write each planned file's tag changes onto the file itself (a scratch copy: the case
    folder), as the executor writes them; {written, failed}."""
    import executor
    import tagio
    n_ok, n_bad, errs = 0, 0, {}
    for a in plan.get("albums") or []:
        for fe in a.get("files") or []:
            src, ch = fe.get("src"), fe.get("changes")
            if not src or not ch or not src.lower().endswith(AUDIO) or not Path(src).is_file():
                continue
            try:
                tagio.write(src, ch, **executor._write_extras(fe))
                n_ok += 1
            except Exception as exc:                      # noqa: BLE001 - counted
                n_bad += 1
                errs[type(exc).__name__] = errs.get(type(exc).__name__, 0) + 1
    return {"written": n_ok, "failed": n_bad, "errors": errs}


def _plan(case_dir: Path, case, http, work: Path):
    import engine
    import logsetup
    dest = work / "dest" / case["id"]
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    logsetup.reset()
    eng = engine.Engine(profile_for(dest), http=http)
    t = time.perf_counter()
    plan = eng.plan(case_dir / case.get("plan_path", "Music"))
    took = time.perf_counter() - t
    shutil.rmtree(dest, ignore_errors=True)
    return plan, took


def run_case(case_dir: Path, http, work: Path, rg_of=None, idem=True, group_visible=None, contained=None) -> dict:
    """Plan CASE_DIR (its hidden releases already hidden), score it; with IDEM, write the planned
    tags onto its files and plan it again (CASE_DIR must be a scratch copy then)."""
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    n_calls = len(http.calls)
    http.reset()
    plan, took = _plan(case_dir, case, http, work)
    r = score_case(case, case_dir, plan, rg_of, group_visible, contained)
    r.update({"id": case["id"], "kind": case["kind"], "expect": case["expect"], "layout": case.get("layout"),
              "perturbations": case.get("perturbations") or [], "audio": case.get("audio", "flac"),
              "hidden": len(case.get("hidden_gids") or []),
              "release": case.get("release"), "seconds": round(took, 2), "requests": len(http.calls) - n_calls,
              "files": case.get("n_files")})
    hidden = set(case.get("hidden_gids") or ())
    # (a hidden release planned: the hiding leaked - the case measures nothing then)
    r["hidden_leak"] = sorted({a["release_id"] for a in r["albums"] if a.get("release_id") in hidden})
    if idem:
        t = time.perf_counter()
        r["idem_write"] = write_planned_tags(plan)
        http.reset()
        plan2, _took2 = _plan(case_dir, case, http, work)
        r2 = score_case(case, case_dir, plan2, rg_of, group_visible, contained)
        for u, u2 in zip(r["units"], r2["units"]):
            u["idempotent"] = _unit_sig(u) == _unit_sig(u2)
            if not u["idempotent"]:
                u["second"] = {"joined": u2["joined"], "release_id": u2["release_id"], "group": u2["planned_group"],
                               "status": u2["status"], "outcome": u2["outcome"]}
        r["idem_wrong_joins"], r["idem_wrong_moves"] = r2["wrong_joins"], r2["wrong_moves"]
        r["idem_seconds"] = round(time.perf_counter() - t, 2)
    return r


# --------------------------------------------------------------------------
# Summaries
# --------------------------------------------------------------------------

def _pct(a, b):
    return round(100.0 * a / b, 1) if b else None


def _bucket():
    return {"cases": 0, "case_ok": 0, "units": 0, "known": 0, "album_exact": 0, "album_tie": 0, "album_wrong": 0,
            "album_none": 0, "pressing_provable": 0, "pressing_exact": 0, "pressing_tie": 0, "album_level": 0,
            "pressing_wrong": 0, "unknown": 0, "unknown_ok": 0, "false_id": 0, "contained_id": 0, "unprovable": 0,
            "unprovable_honest": 0, "joined": 0, "held": 0, "in_place": 0, "wrong_joins": 0, "wrong_moves": 0,
            "discs_checked": 0, "discs_ok": 0, "idem_checked": 0, "idem_ok": 0, "seconds": 0.0,
            "unreachable": 0, "unreachable_ok": 0, "unreachable_wrong": 0, "lookalike_only": 0}


def _add(b, r):
    b["cases"] += 1
    b["case_ok"] += int(bool(r["case_ok"]))
    b["wrong_joins"] += r["wrong_joins"]
    b["wrong_moves"] += r["wrong_moves"]
    b["seconds"] = round(b["seconds"] + r["seconds"], 2)
    for u in r["units"]:
        if u["role"] == "foreign":
            continue
        b["units"] += 1
        b["joined"] += int(u["joined"])
        b["held"] += int(bool(u["plan_held"]))
        b["in_place"] += int(u["in_place"])
        if u["discs_ok"] is not None:
            b["discs_checked"] += 1
            b["discs_ok"] += int(u["discs_ok"])
        if "idempotent" in u:
            b["idem_checked"] += 1
            b["idem_ok"] += int(u["idempotent"])
        b["lookalike_only"] += int(bool(u.get("lookalike_only")))
        if u.get("unreachable"):                         # (decision 20: apart, never in album%)
            b["unreachable"] += 1
            b["unreachable_ok"] += int(u.get("album") in ("exact", "tie"))
            b["unreachable_wrong"] += int(u.get("album") == "wrong")
            continue
        if u.get("unknown"):
            b["unknown"] += 1
            b["unknown_ok"] += int(u["joined"] and not u["false_id"] and not u.get("contained_id"))
            b["false_id"] += int(u["false_id"])
            b["contained_id"] += int(bool(u.get("contained_id")))
            continue
        b["known"] += 1
        a = u.get("album", "none")
        b[f"album_{a if a in ('exact', 'tie', 'wrong') else 'none'}"] += 1
        if u.get("pressing_unprovable"):
            b["unprovable"] += 1
            b["unprovable_honest"] += int(u["pressing"] == "album_level")
            continue
        b["pressing_provable"] += 1
        p = u.get("pressing", "none")
        if p in ("exact", "tie", "album_level", "wrong"):
            b[{"exact": "pressing_exact", "tie": "pressing_tie", "album_level": "album_level",
               "wrong": "pressing_wrong"}[p]] += 1


def _rates(b):
    out = dict(b)
    out.update({"right_album_pct": _pct(b["album_exact"], b["known"]),
                "album_or_tie_pct": _pct(b["album_exact"] + b["album_tie"], b["known"]),
                "right_pressing_pct": _pct(b["pressing_exact"], b["pressing_provable"]),
                "pressing_tie_pct": _pct(b["pressing_tie"], b["pressing_provable"]),
                "album_level_pct": _pct(b["album_level"], b["pressing_provable"]),
                "unknown_ok_pct": _pct(b["unknown_ok"], b["unknown"] - b["contained_id"]),
                "idempotent_pct": _pct(b["idem_ok"], b["idem_checked"]),
                "discs_ok_pct": _pct(b["discs_ok"], b["discs_checked"]),
                "case_ok_pct": _pct(b["case_ok"], b["cases"]),
                "sec_per_case": round(b["seconds"] / b["cases"], 2) if b["cases"] else None})
    return out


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
    overall = _bucket()
    by_p, by_kind, by_shape = {}, {}, {}
    for r in ok:
        _add(overall, r)
        for p in (r.get("perturbations") or ["none"]):
            _add(by_p.setdefault(p, _bucket()), r)
        lay = r.get("layout") or {}
        key = r["kind"] if r["kind"] not in ("set", "box") else f"{r['kind']}:{lay.get('stratum')}"
        _add(by_kind.setdefault(key, _bucket()), r)
        if lay.get("box_shape"):                          # (gen 7, --focus boxes)
            _add(by_shape.setdefault(lay["box_shape"], _bucket()), r)
    s["overall"] = _rates(overall)
    s["by_perturbation"] = {k: _rates(v) for k, v in sorted(by_p.items())}
    s["by_kind"] = {k: _rates(v) for k, v in sorted(by_kind.items())}
    if by_shape:
        s["by_shape"] = {k: _rates(v) for k, v in sorted(by_shape.items())}
    outcomes = {}
    for r in ok:
        for u in r["units"]:
            outcomes[f"{u['role']}:{u['outcome']}"] = outcomes.get(f"{u['role']}:{u['outcome']}", 0) + 1
    s["unit_outcomes"] = dict(sorted(outcomes.items()))
    return s


def table(s) -> str:
    """The summary as a text table: by perturbation, then overall (a --focus boxes run: then by
    box shape, and overall again)."""
    out = _table(s, "perturbation", s["by_perturbation"])
    if s.get("by_shape"):
        out += "\n\n" + _table(s, "box shape", s["by_shape"])
    return out


def _table(s, title, rows_of) -> str:
    cols = [("cases", "cases"), ("units", "units"), ("right_album_pct", "album%"), ("album_or_tie_pct", "+tie%"),
            ("right_pressing_pct", "press%"), ("pressing_tie_pct", "ptie%"), ("album_level_pct", "alvl%"),
            ("unknown_ok_pct", "unk_ok%"), ("false_id", "falseid"), ("contained_id", "contain"), ("held", "held"), ("in_place", "inplace"),
            ("wrong_joins", "wjoin"), ("wrong_moves", "wmove"), ("idempotent_pct", "idem%"),
            ("discs_ok_pct", "disc%"), ("unreachable", "unrch"), ("sec_per_case", "s/case")]
    rows = [(title,) + tuple(h for _k, h in cols)]
    for name, b in list(rows_of.items()) + [("OVERALL", s["overall"])]:
        rows.append((name,) + tuple("-" if b.get(k) is None else str(b.get(k)) for k, _h in cols))
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.rjust(w[i]) if i else c.ljust(w[i]) for i, c in enumerate(r)) for r in rows)


# --------------------------------------------------------------------------
# Running: one process or several, case by case, resumable
# --------------------------------------------------------------------------

def _setup(cfg, wk):
    """This process's engine environment: the index linked, the hidden list, the stub."""
    global HIDDEN_DB
    work = Path(cfg["work"])
    HIDDEN_DB = ih.hidden_db_create(work / f"hidden-{cfg['run']}-w{wk}.sqlite")
    use_index(cfg["index"])
    http = ih.IndexHttp(cfg["index"], sidecar=cfg["sidecar"], hidden_db=HIDDEN_DB, mb_data=cfg.get("mb_data"))
    full = ri.open_index(cfg["index"])                    # (whole: truth look-ups, set_hidden)
    side = sqlite3.connect(f"file:{cfg.get('sidecar_plain') or cfg['sidecar']}?mode=ro", uri=True)
    rgs = {}

    def rg_of(gid):
        if gid not in rgs:
            row = full.execute("SELECT release_group_gid FROM main.release WHERE gid = ?", (gid,)).fetchone()
            rgs[gid] = row[0] if row else None
        return rgs[gid]

    def group_visible(rg, hidden):
        """RG's releases not HIDDEN (an older case's lookalike_only)."""
        return sum(1 for g in gb.group_gids(full, side, rg) if g not in hidden)

    media_of = {}

    def audio_media(gid):
        if gid not in media_of:
            rid = ri.release_id_for_gid(full, gid)
            info = ri.release_info(full, rid) if rid else None
            media_of[gid] = [m["lengths_ms"] for m in (info or {}).get("media") or () if m.get("is_audio")]
        return media_of[gid]

    def contained(rid, rg, u):
        """CONTAINED (score_case): every audio disc of release RID (of some release of group RG when
        no RID) is a different disc of the unit's hidden release, track for track by its lengths."""
        return any(discs_within(audio_media(g), audio_media(u["gid"]))
                   for g in ([rid] if rid else gb.group_gids(full, side, rg)[:200]))
    return http, full, rg_of, group_visible, contained


def discs_within(claim, box, tol=3000) -> bool:
    """Every disc of CLAIM (lists of track lengths, ms) is a different disc of BOX: as many tracks, each
    within TOL (a length not known compares with nothing: no proof)."""
    if not claim or len(claim) > len(box):
        return False
    used = set()
    for disc in claim:
        hit = next((j for j, ref in enumerate(box) if j not in used and len(ref) == len(disc) and
                    all(a > 0 and b > 0 and abs(a - b) <= tol for a, b in zip(disc, ref))), None)
        if hit is None:
            return False
        used.add(hit)
    return True


def _done_ids(work: Path, run: str) -> set:
    done = set()
    for f in work.glob(f"results-{run}.w*.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "error" not in r:
                done.add(r["id"])
    return done


def worker(cfg, wk):
    """Run this worker's share of the cases (case i where i % workers == wk), appending each
    result to its own results file."""
    work = Path(cfg["work"])
    http, full, rg_of, group_visible, contained = _setup(cfg, wk)
    done = _done_ids(work, cfg["run"])
    out = open(work / f"results-{cfg['run']}.w{wk}.jsonl", "a", encoding="utf-8")
    live = work / "live" / f"w{wk}"
    gen = None
    if cfg.get("cases"):
        src_root = Path(cfg["cases"])
        todo = sorted(d.name for d in src_root.iterdir() if (d / "case.json").is_file() and cfg["only"] in d.name)
        todo = [c for k, c in enumerate(todo) if k % cfg["workers"] == wk]
    else:
        gen = gb.Gen(cfg["index"], cfg["n"], seed=cfg["seed"], perturb=cfg["perturb"], work_dir=work / "cache",
                     progress=(print if wk == 0 else None), real=cfg.get("mb_data"), focus=cfg.get("focus"))
        todo = [i for i in range(cfg["n"]) if i % cfg["workers"] == wk]
    t0, n_run = time.time(), 0
    for item in todo:
        cid = item if isinstance(item, str) else (f"c{item + 1:05d}" if cfg["n"] > 9999 else f"c{item + 1:04d}")
        if cid in done or (cfg["only"] and cfg["only"] not in cid):
            continue
        case_dir = live / cid
        tg = time.perf_counter()
        try:
            if case_dir.exists():
                shutil.rmtree(case_dir)
            if gen is not None:
                case = gen.case(item, live)
                if case is None:
                    continue
            else:
                shutil.copytree(src_root / cid, case_dir)
                case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
            gen_s = time.perf_counter() - tg
            ih.set_hidden(HIDDEN_DB, full, case.get("hidden_gids") or ())
            http.numeric_gids = set(case.get("numeric_title_gids") or ())   # (numeric_titles: the stub agrees)
            r = run_case(case_dir, http, work, rg_of=rg_of, idem=cfg["idem"],
                         group_visible=group_visible, contained=contained)
            r["gen_seconds"] = round(gen_s, 2)
        except Exception as exc:                          # noqa: BLE001 - one case's failure is reported
            r = {"id": cid, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2000:],
                 "case_ok": False}
        finally:
            ih.set_hidden(HIDDEN_DB, full, ())
            http.numeric_gids = set()
            if not cfg["keep"]:
                shutil.rmtree(case_dir, ignore_errors=True)
        r["network_attempts"] = len(NETWORK_ATTEMPTS)
        out.write(json.dumps(r, ensure_ascii=False) + "\n")
        out.flush()
        n_run += 1
        if "error" in r:
            print(f"ERR  {cid}  {r['error']}", flush=True)
            continue
        outs = ",".join(u["outcome"] for u in r["units"])
        idem = "" if not cfg["idem"] else (" idem" if all(u.get("idempotent", True) for u in r["units"]) else " NOT-IDEM")
        print(f"{'ok  ' if r['case_ok'] else 'FAIL'} {r['id']} {r['kind']:17} {','.join(r['perturbations']) or '-':22} "
              f"wj={r['wrong_joins']} wm={r['wrong_moves']} {r['seconds']:6.1f}s{idem}  [{outs}]", flush=True)
        if wk == 0 and n_run % 50 == 0:
            el = time.time() - t0
            left = (len(todo) - n_run) * el / n_run
            print(f"  [w0: {n_run} cases in {el:.0f}s, {1000 * el / n_run:.0f}s per 1000 per worker; ~{left / 60:.0f} min left]",
                  flush=True)
    out.close()
    (work / f"worker-{cfg['run']}-w{wk}.json").write_text(json.dumps({
        "network_attempts": len(NETWORK_ATTEMPTS), "cases": n_run, "seconds": round(time.time() - t0, 1),
        "unknown_requests": dict(sorted(http.unknown.items(), key=lambda x: -x[1])[:20])}))
    if gen is not None:
        gen.close()
    full.close()
    shutil.rmtree(_ISO, ignore_errors=True)


def _worker_entry(cfg, wk):
    try:
        worker(cfg, wk)
    except BaseException:
        traceback.print_exc()
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--index", help="release index (default: TagMender's own)")
    ap.add_argument("--synthetic", action="store_true", help="build and use a small FakeDump index")
    ap.add_argument("--cases", help="score these generated cases instead of generating new ones")
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--perturb", default="none",
                    help=f"none, mix, or perturbations joined by ',' "
                         f"({', '.join(gb.PERTURBATIONS + gb.NEW_PERTURBATIONS + gb.NEG_KINDS + (gb.SOUNDBOARD,))})")
    ap.add_argument("--focus", choices=gb.FOCI,
                    help="boxes: every case a box of one of the generator's BOX_SHAPES, scored per shape (gen 7)")
    ap.add_argument("--workers", type=int, default=1, help="worker processes (each its own engine)")
    ap.add_argument("--no-idem", action="store_true", help="do not write the tags and plan again")
    ap.add_argument("--fresh", action="store_true", help="start over: forget this run's earlier results")
    ap.add_argument("--work", default=str(Path(tempfile.gettempdir()) / "tm-genbench"),
                    help="work folder: cases, search sidecar, results, reports (default: %(default)s)")
    ap.add_argument("--keep", action="store_true", help="keep the generated cases after the run")
    ap.add_argument("--only", default="", help="only cases whose id contains this")
    ap.add_argument("--real", action="store_true",
                    help="generator version 6 with real titles, artists, dates and recording lengths, and the stub "
                         "answering from the MusicBrainz data file (decision 20)")
    ap.add_argument("--mb-data", default=str(gb.DEFAULT_MB_DATA),
                    help="the MusicBrainz data file of --real (default: %(default)s)")
    a = ap.parse_args(argv)
    work = Path(a.work).expanduser().resolve()
    for bad in ("/media/", "/mnt/"):
        if str(work).startswith(bad):
            raise SystemExit(f"refused: {work}")
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if a.cases:
        cases_dir = Path(a.cases).expanduser().resolve()
        meta = json.loads((cases_dir / "cases.json").read_text())
        index = meta["index"]
        run = f"cases-{cases_dir.name}"
        if meta.get("real"):                              # (cases generated with --real: the stub agrees)
            a.real, a.mb_data = True, meta["real"]
    else:
        if a.synthetic:
            index = str(work / "synthetic_index.sqlite")
            gb.build_synthetic_index(index, seed=a.seed)
        else:
            index = str(Path(a.index).expanduser() if a.index else Path("~/.local/share/tagmender/release_index.sqlite").expanduser())
        cases_dir = None
        run = f"s{a.seed}-n{a.n}-{re.sub(r'[^a-z0-9_]+', '+', a.perturb)}"
        if a.focus:
            run += f"-{a.focus}"
        if a.real:
            run += "-real"
    if ri.open_index(index) is None:
        raise SystemExit(f"no usable release index at {index}")
    if a.fresh or a.synthetic:
        for f in list(work.glob(f"results-{run}.w*.jsonl")) + list(work.glob(f"worker-{run}-w*.json")):
            f.unlink()
    mb_data = None
    if a.real:
        mb_data = str(Path(a.mb_data).expanduser())
        if ih.open_real(mb_data) is None:
            raise SystemExit(f"--real: no usable MusicBrainz data file at {mb_data}")
    # (the generator samples with the index's own sidecar in both modes - the same releases; the
    # stub searches the real one with --real. Both built here, once, before the workers start)
    plain = ih.build_sidecar(index, work / "cache", progress=print)
    sidecar = ih.build_sidecar(index, work / "cache", progress=print, mb_data=mb_data) if mb_data else plain
    cfg = {"work": str(work), "index": index, "sidecar": str(sidecar), "sidecar_plain": str(plain), "run": run,
           "n": a.n, "seed": a.seed, "mb_data": mb_data, "focus": a.focus,
           "perturb": a.perturb, "workers": max(1, a.workers), "idem": not a.no_idem, "keep": a.keep,
           "only": a.only, "cases": str(cases_dir) if cases_dir else None}
    if cfg["workers"] == 1:
        worker(cfg, 0)
    else:
        ctx = multiprocessing.get_context("spawn")
        procs = [ctx.Process(target=_worker_entry, args=(cfg, k), name=f"genbench-w{k}") for k in range(cfg["workers"])]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
    wall = time.time() - t0
    by_id = {}
    for f in sorted(work.glob(f"results-{run}.w*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:                            # (a line cut short by a stop)
                continue
            if "error" not in r or "error" in by_id.get(r["id"], {"error": 1}):
                by_id[r["id"]] = r                        # (a retry after an error: the later one)
    results = [by_id[k] for k in sorted(by_id)]
    workers_info = [json.loads(f.read_text()) for f in sorted(work.glob(f"worker-{run}-w*.json"))]
    summary = summarize(results)
    unknown = {}
    for w in workers_info:
        for k, v in w.get("unknown_requests", {}).items():
            unknown[k] = unknown.get(k, 0) + v
    summary.update({"index": index, "seed": a.seed, "n": len(results), "perturb": a.perturb, "run": run,
                    "focus": a.focus,
                    "real": mb_data, "gen_version": gb.GEN_VERSION,
                    "workers": cfg["workers"], "wall_seconds": round(wall, 1),
                    "wall_per_1000": round(1000 * wall / max(1, len(results)), 1),
                    "network_attempts": sum(w.get("network_attempts", 0) for w in workers_info),
                    "generate_seconds": round(sum(r.get("gen_seconds", 0) for r in results if "error" not in r), 1),
                    "idem_seconds": round(sum(r.get("idem_seconds", 0) for r in results if "error" not in r), 1),
                    "unknown_requests": dict(sorted(unknown.items(), key=lambda x: -x[1])[:20])})
    out = work / f"report-{time.strftime('%Y%m%d-%H%M%S')}-{run}.json"
    out.write_text(json.dumps({"summary": summary, "results": results}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k not in ("by_kind", "by_perturbation", "by_shape", "overall")},
                     indent=1))
    print(table(summary))
    print(f"report: {out}")
    if not a.keep:
        shutil.rmtree(work / "live", ignore_errors=True)
    else:
        print(f"cases kept in {work / 'live'}")
    shutil.rmtree(_ISO, ignore_errors=True)
    return summary


if __name__ == "__main__":
    main()
