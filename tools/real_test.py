#!/usr/bin/env python3
"""tools/real_test.py - the owner's real test: random box sets and soundboards, tagged (planned) now.

"Take random ten box sets, soundboards, and see if you can tag them" (owner, 2026-12-07).

For each folder of a pick file ({"boxes": [folder, ...], "soundboards": [folder, ...]}) this
reads the folder READ ONLY into a skeleton (tools/replay_lib.capture_skeleton: names, tags and
exact lengths; small text files copied), rebuilds it as tiny stand-in files in a scratch folder
(MP3 as tiny MP3s, every other format as FLAC) and plans it ONLINE with the current code -
Engine.plan, operation "move" into a scratch destination, NOTHING executed - twice: the tags as
they are (as_is) and without the release IDs and TagMender's marks (no_ids).

It plans as TagMender runs on this computer (as tools/replay_capture.py does, without its
isolation of the local data): the profile the replay config names for the folder's library
root, this computer's settings and credentials, the user's TagMender cache read (never written)
first, the network asked at TagMender's own pace, and the local MusicBrainz and Discogs data
answering as they do for TagMender (TAGMENDER_NO_MB_LOCAL / TAGMENDER_NO_DISCOGS_LOCAL unset).
Fingerprints and document readings come from the original files, read only. AI is off (as the
replay harness has it: TagMender tags without it). TagMender's own state (logs, journal, cache
writes) goes to a scratch folder.

The ground truth is what the ORIGINAL files name: their musicbrainz_albumid and/or
discogs_release_id (and whether every file carries TAGMENDER=Resolved: the owner-confirmed
ones), else "none named". Each album and variant is scored (score_group): right release, right
album (the same release group / Discogs master, another pressing), no release claimed, WRONG (a
different album), unresolved, held, split (one album planned as several), wrong move (one
album's files planned to two places). A soundboard whose files name no release is right when no
release is claimed (LIV-1: its own tags kept) and WRONG when any is.

  python3 tools/real_test.py PICK.json --out DIR [--only TEXT] [--redo] [--report-only]

Writes DIR/<case>/result.json per folder (resume-safe: a folder with a result is skipped unless
--redo) and DIR/REPORT.md. NEVER writes below a library folder.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _p in (_ROOT, _ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import replay_lib as rl  # noqa: E402

VARIANTS = ("as_is", "no_ids")
ID_KEYS = ("musicbrainz_albumid", "discogs_release_id")
GROUP_KEYS = ("musicbrainz_releasegroupid", "discogs_master_id")
# the verdicts, worst first: an album's verdict is the worst that applies
ORDER = ("error", "not_planned_wrong", "WRONG", "split", "wrong_move", "files_left_out", "held", "unresolved",
         "right_release", "right_album", "no_release", "not_planned", "claimed_unverified")
RIGHT_BOX = {"right_release"}
RIGHT_SOUNDBOARD = {"no_release", "not_planned"}


def say(*a):
    print(*a, flush=True)


def _first(v):
    return rl._first(v)


def _vals(v):
    if v is None:
        return []
    return [str(x) for x in (v if isinstance(v, (list, tuple)) else [v]) if str(x).strip()]


# --------------------------------------------------------------------------
# Ground truth: what the original files name
# --------------------------------------------------------------------------

def ground_truth(skel: dict) -> list[dict]:
    """The folder's albums as its ORIGINAL files name them: files grouped by release ID (MB,
    else Discogs), else by album artist and album. Per album: the MB and Discogs release IDs
    named, the release groups / masters named, and whether every file is TAGMENDER=Resolved.
    A release ID TagMender itself guessed (TAGMENDER_PRESSING=inferred) names none."""
    groups = {}
    for e in skel.get("files") or ():
        if e.get("kind") != "audio":
            continue
        t = e.get("tags") or {}
        mb, dg = _first(t.get("musicbrainz_albumid")).lower(), _first(t.get("discogs_release_id"))
        if _first(t.get("tagmender_pressing")).casefold() == "inferred":
            mb = dg = ""                          # (TagMender's own earlier guess: no truth to score it by, PRF-1)
        key = f"mb:{mb}" if mb else f"dg:{dg}" if dg else \
            f"tag:{_first(t.get('albumartist')) or _first(t.get('artist'))} - {_first(t.get('album'))}"
        g = groups.setdefault(key, {"key": key, "files": [], "mb": set(), "discogs": set(), "rg": set(),
                                    "master": set(), "marks": [], "album": _first(t.get("album")),
                                    "albumartist": _first(t.get("albumartist")) or _first(t.get("artist"))})
        g["files"].append(e["rel"])
        if mb:
            g["mb"].add(mb)
        if dg:
            g["discogs"].add(dg)
        g["rg"].update(x.lower() for x in _vals(t.get("musicbrainz_releasegroupid")))
        g["master"].update(_vals(t.get("discogs_master_id")) + _vals(t.get("discogs_master_release_id")))
        mark = next((_first(v) for k, v in t.items() if k.lower() == "tagmender"), "")
        g["marks"].append(mark)
    out = []
    for g in groups.values():
        named = bool(g["mb"] or g["discogs"])
        out.append({"key": g["key"], "files": sorted(g["files"]), "album": g["album"],
                    "albumartist": g["albumartist"], "named": named,
                    "mb": sorted(g["mb"]), "discogs": sorted(g["discogs"]),
                    "rg": sorted(g["rg"]), "master": sorted(g["master"]),
                    "resolved": named and all(m == "Resolved" for m in g["marks"])})
    return sorted(out, key=lambda g: g["files"][0])


def corrected_truth(truth: list[dict], fix: dict | None) -> list[dict]:
    """The owner's correction of a folder's ground truth (the pick's "truth" entry for that
    folder: {"mb": [...], "discogs": [...], "why": "..."}) - for files the owner says name the
    wrong release. Replaces the release IDs of every album the files name; the release groups /
    masters they name stay (the same album). No correction: TRUTH unchanged."""
    if not fix:
        return truth
    out = []
    why = fix.get("why") or "corrected by the owner"
    for g in truth:
        # ("researched": the right release looked up for files naming none, as the owner asked
        # 2026-12-09; "none": no database lists the copy's release, or nothing of it proves one,
        # so no release written is right and any release claimed is not)
        if g["named"] or fix.get("researched"):
            if fix.get("none"):
                g = dict(g, named=False, mb=[], discogs=[], resolved=False, expect_none=True, corrected=why)
            else:
                g = dict(g, named=True, mb=sorted(x.lower() for x in fix.get("mb") or ()),
                         discogs=sorted(str(x) for x in fix.get("discogs") or ()),
                         resolved=False, corrected=why)
        out.append(g)
    return out


def truth_text(g: dict) -> str:
    if g.get("expect_none"):
        return f"no release (researched: {g['corrected']})"
    if not g["named"]:
        return "none named"
    ids = [f"MB {x}" for x in g["mb"]] + [f"Discogs {x}" for x in g["discogs"]]
    return ", ".join(ids) + (" (TAGMENDER=Resolved)" if g["resolved"] else "") + \
        (f" (owner's correction: {g['corrected']})" if g.get("corrected") else "")


# --------------------------------------------------------------------------
# The plan in brief (what scoring needs, and the engine's own why)
# --------------------------------------------------------------------------

def brief_plan(plan: dict, album_dir: Path, dest: Path, audio_rels: set) -> dict:
    """PLAN's albums: status, tier, provider, release, held, the engine's why/notes, and per
    file (by its rel in the original folder) where it goes and the release IDs it is given."""
    def rel_of(s):
        r = os.path.relpath(str(s), album_dir)
        if r not in audio_rels and r.endswith(".flac") and r[:-5] in audio_rels:
            r = r[:-5]                                     # (a stand-in FLAC of another format)
        return r

    def where(s):
        s = str(s or "")
        if s.startswith(str(dest) + os.sep):
            return "DEST/" + os.path.relpath(s, dest)
        if s.startswith(str(album_dir) + os.sep):
            return "SRC/" + os.path.relpath(s, album_dir)
        return "OTHER/" + Path(s).name
    albums = []
    for a in plan.get("albums") or []:
        if not a.get("files"):
            continue
        ident = a.get("identification") or {}
        files = []
        for fe in a["files"]:
            ch = fe.get("changes") or {}
            files.append({"rel": rel_of(fe.get("src")), "dst": where(fe.get("dst") or fe.get("src")),
                          "ids": {k: _vals(ch.get(k)) for k in ID_KEYS + GROUP_KEYS + ("tagmender_pressing",)
                                  if k in ch}})
        albums.append({"status": a.get("status"), "tier": ident.get("tier"), "provider": ident.get("provider"),
                       "release_id": str(ident.get("release_id") or ""),
                       "confidence": ident.get("confidence"), "held": str(a.get("held") or ""),
                       "held_ok": bool(a.get("held_ok")),
                       "why": [str(x)[:300] for x in (ident.get("why") or [])[:6]],
                       "reason_codes": list(ident.get("reason_codes") or [])[:12],
                       "notes": [str(n)[:300] for n in (a.get("notes") or [])[:8]],
                       "files": files})
    skipped = []
    for s in (plan.get("skipped") or [])[:20]:
        skipped.append(str(s)[:300])
    return {"albums": albums, "skipped": skipped,
            "provider_notes": {k: str(v)[:300] for k, v in (plan.get("provider_notes") or {}).items()}}


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

def _claims(album: dict, fe: dict, now: dict, variant: str) -> set:
    """The releases (("mb"|"discogs", id)) a planned file ends up naming."""
    out = set()
    ids = fe.get("ids") or {}
    for k, prov in (("musicbrainz_albumid", "mb"), ("discogs_release_id", "discogs")):
        if k in ids:
            vals = ids[k]
        elif variant == "as_is":
            vals = _vals(now.get(k))                     # (kept as it was)
        else:
            vals = []
        out.update((prov, (v.lower() if prov == "mb" else v)) for v in vals[:1])
    # (an unresolved album's release_id is its closest candidate, shown for review - not written,
    # not claimed; what it writes is in its files' changes)
    if album.get("release_id") and album.get("tier") != "unresolved":
        prov = "discogs" if str(album.get("provider") or "").lower().startswith("discogs") else "mb"
        rid = album["release_id"]
        out.add((prov, rid.lower() if prov == "mb" else rid))
    return out


def _root(dst: str) -> str:
    return rl._dst_root(dst) if dst.startswith("DEST/") else "SRC"


def score_group(g: dict, kind: str, brief: dict, tags_now: dict, variant: str, album_keys=None) -> dict:
    """One ground-truth album G of a folder of KIND ("box" | "soundboard") in one variant's plan
    (brief_plan). ALBUM_KEYS(prov, id) -> set of album keys ("rg:..", "master:..", and the
    linked releases' "rel:prov:id") says which album a release is (None: no lookups - a claim
    other than the named release is "claimed_unverified"). Returns {"verdict", "flags",
    "claimed", "detail", "albums" (the plan albums of these files)}."""
    files = set(g["files"])
    covering, dsts, claims = [], {}, set()
    for i, a in enumerate(brief.get("albums") or ()):
        mine = [fe for fe in a["files"] if fe["rel"] in files]
        if not mine:
            continue
        covering.append(i)
        for fe in mine:
            dsts[fe["rel"]] = _root(fe["dst"])
            claims |= _claims(a, fe, tags_now.get(fe["rel"]) or {}, variant)
    flags, detail = [], []
    albums = [brief["albums"][i] for i in covering]
    if not covering:
        verdict = "not_planned_wrong" if kind == "box" and g["named"] else "not_planned"
        return {"verdict": verdict, "flags": ["not_planned"], "claimed": [], "detail": "no file of it planned",
                "albums": []}
    missing = files - set(dsts)
    if missing:
        flags.append("files_left_out")
        detail.append(f"{len(missing)} of {len(files)} files not in the plan")
    distinct = {(a.get("provider"), a.get("release_id")) for a in albums}
    if len(covering) > 1 and len(distinct) > 1:
        flags.append("split")
        detail.append(f"planned as {len(covering)} albums: " + ", ".join(
            f"{a.get('provider') or '-'} {a.get('release_id') or 'no release'} ({a.get('tier')})" for a in albums))
    if len(set(dsts.values())) > 1:
        flags.append("wrong_move")
        detail.append("planned to " + ", ".join(sorted(set(dsts.values()))))
    if any(a.get("held") and not a.get("held_ok") for a in albums):
        flags.append("held")
    if any(a.get("tier") in ("unresolved", None) and a.get("status") not in ("ignored", "skipped") for a in albums):
        flags.append("unresolved")
    want = {("mb", x) for x in g["mb"]} | {("discogs", x) for x in g["discogs"]}

    def desc(p, x):
        """'prov id' and, when looked up, the release's title and barcode."""
        got = album_keys(p, x) if album_keys else set()
        info = [k.split(":", 1)[1] for k in sorted(got) if k.startswith(("title:", "barcode:"))]
        return f"{p} {x}" + (f" ({', '.join(info)})" if info else "")
    claim_v = None
    if kind == "soundboard" and not g["named"]:
        claim_v = "WRONG" if claims else "no_release"
        if claims:
            detail.append("a soundboard given a release: " + "; ".join(desc(p, x) for p, x in sorted(claims)))
    elif not claims:
        claim_v = "no_release"
    elif not g["named"]:
        claim_v = "claimed_unverified"
        detail.append("the files name no release; claimed " + "; ".join(desc(p, x) for p, x in sorted(claims)))
    else:
        # each release claimed is judged on its own and the worst counts (a box half of which
        # names another album is WRONG even when its other half is right)
        named_keys = set()
        for p, x in want:
            named_keys |= {f"rel:{p}:{x}"} | (album_keys(p, x) if album_keys else set())
        twins = {k for k in named_keys if k.startswith("rel:")}
        named_albums = {k for k in named_keys if k.startswith(("rg:", "master:"))}
        named_albums |= {f"rg:{x}" for x in g["rg"]} | {f"master:{x}" for x in g["master"]}
        each = []
        for p, x in sorted(claims):
            if (p, x) in want or f"rel:{p}:{x}" in twins:
                each.append("right_release")           # (or its twin the named release links)
                continue
            if album_keys is None:
                each.append("claimed_unverified")
                continue
            got = album_keys(p, x)
            if {f"rel:{q}:{y}" for q, y in want} & got:
                each.append("right_release")           # (the claim's twin on the other database)
            elif {k for k in got if k.startswith(("rg:", "master:"))} & named_albums:
                each.append("right_album")
                detail.append(f"another pressing of the album: claimed {desc(p, x)}")
            elif any(k.startswith("error:") for k in got):
                each.append("claimed_unverified")
                detail.append(f"claimed {p} {x}: its album could not be looked up")
            else:
                each.append("WRONG")
                detail.append(f"a different album: claimed {desc(p, x)}")
        claim_v = min(each, key=ORDER.index)
        if claim_v != "right_release":
            detail.append("files name " + ", ".join(desc(p, x) for p, x in sorted(want)))
    cands = [claim_v] + [f for f in flags if f in ORDER]
    verdict = min(cands, key=ORDER.index)
    return {"verdict": verdict, "flags": flags, "claimed": sorted(f"{p}:{x}" for p, x in claims),
            "detail": "; ".join(detail), "albums": covering}


def folder_right(kind: str, verdicts: list[str]) -> bool:
    ok = RIGHT_BOX if kind == "box" else RIGHT_SOUNDBOARD | RIGHT_BOX
    return bool(verdicts) and all(v in ok for v in verdicts)


def score_folder(kind: str, truth: list, brief: dict | None, tags_now: dict, variant: str, album_keys=None) -> dict:
    if not brief or "error" in brief:
        return {"right": False, "groups": [{"verdict": "error", "flags": [], "claimed": [],
                                            "detail": (brief or {}).get("error", "no plan")[:300], "albums": []}
                                           for _ in truth] or [{"verdict": "error"}]}
    gs, kinds = [], []
    for g in truth:
        ok_kind = kind if not (kind == "soundboard" and g["named"]) else "box"   # (an official live release)
        if g.get("expect_none"):
            ok_kind = "soundboard"                    # (researched: no release is the right answer)
        kinds.append(ok_kind)
        gs.append(score_group(g, ok_kind, brief, tags_now, variant, album_keys))
    # the folder as a whole: how many releases its plan names (a box planned as several: its
    # discs planned apart - right when its files were several albums to begin with)
    rels = {(a.get("provider"), a.get("release_id")) for a in brief.get("albums") or ()
            if a.get("release_id") and a.get("tier") != "unresolved"}
    # (each album judged as the kind it is: a soundboard pick's album whose files name a release is
    # an official live release - no release claimed is not right for it)
    right = bool(gs) and all(folder_right(k, [x["verdict"]]) for k, x in zip(kinds, gs))
    return {"right": right, "groups": gs,
            "plan_albums": len(brief.get("albums") or ()), "plan_releases": len(rels),
            "box_split": kind == "box" and len(rels) > max(1, len(truth))}


# --------------------------------------------------------------------------
# Which album a release is (for "right album"): looked up through TagMender's Http
# --------------------------------------------------------------------------

class AlbumKeys:
    def __init__(self, http):
        self.http, self.memo, self.lock = http, {}, threading.Lock()

    def __call__(self, prov: str, rid: str) -> set:
        k = (prov, rid)
        if k in self.memo:
            return self.memo[k]
        out = set()
        try:
            if prov == "mb":
                import match_albums as ma
                rel = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                         f"?inc=release-groups+url-rels&fmt=json", "mb") or {}
                if rel.get("title"):
                    out.add(f"title:{rel['title']}")
                if rel.get("barcode"):
                    out.add(f"barcode:{rel['barcode']}")
                rg = (rel.get("release-group") or {}).get("id")
                if rg:
                    out.add(f"rg:{rg.lower()}")
                    grp = self.http.get_json(f"https://musicbrainz.org/ws/2/release-group/{rg}"
                                             f"?inc=url-rels&fmt=json", "mb") or {}
                    m = ma.mb_group_master(grp)
                    if m:
                        out.add(f"master:{m}")
                for d in ma.mb_linked_discogs_ids(rel)[:2]:
                    out.add(f"rel:discogs:{d}")
                    det = self.http.get_json(f"https://api.discogs.com/releases/{d}", "discogs") or {}
                    if det.get("master_id"):
                        out.add(f"master:{det['master_id']}")
            else:
                det = self.http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs") or {}
                if det.get("master_id"):
                    out.add(f"master:{det['master_id']}")
                if det.get("title"):
                    out.add(f"title:{det['title']}")
                for i in det.get("identifiers") or ():
                    if str(i.get("type") or "").lower() == "barcode" and i.get("value"):
                        out.add(f"barcode:{i['value']}")
                        break
        except Exception as exc:                           # noqa: BLE001 - an unknown album, said
            out.add(f"error:{type(exc).__name__}")
        self.memo[k] = out
        return out


# --------------------------------------------------------------------------
# Running one folder
# --------------------------------------------------------------------------

class Counter:
    """Live requests: Http._fetch (each GET asked of the network, retries counted once),
    Http.post_json reaching the network, and urlopen outside Http (the recording's new raw)."""

    def __init__(self):
        self.n = {}
        self.lock = threading.Lock()

    def add(self, host):
        with self.lock:
            self.n[host] = self.n.get(host, 0) + 1

    def total(self):
        return sum(self.n.values())

    def install(self):
        import match_albums as ma
        real_fetch, real_post = ma.Http._fetch, ma.Http.post_json
        me = self

        def _fetch(self, url, host, *a, **kw):
            me.add(host)
            return real_fetch(self, url, host, *a, **kw)

        def post_json(self, url, payload, host, headers=None):
            key = ma.post_cache_key(url, payload)
            if not self.db.execute("SELECT 1 FROM http_cache WHERE url=?", (key,)).fetchone():
                me.add(host + " (post)")
            return real_post(self, url, payload, host, headers=headers)
        ma.Http._fetch, ma.Http.post_json = _fetch, post_json
        return lambda: (setattr(ma.Http, "_fetch", real_fetch), setattr(ma.Http, "post_json", real_post))


def locate(roots, folder: str):
    """(profile name, folders between its root and FOLDER) - the replay config's roots."""
    best = None
    for root, prof in roots:
        r = os.path.abspath(root)
        if folder == r or folder.startswith(r + os.sep):
            if best is None or len(r) > len(best[0]):
                best = (r, prof)
    if best is None:
        return None, []
    rel = os.path.relpath(os.path.dirname(folder), best[0])
    return best[1], ([] if rel in (".", "") else rel.split(os.sep))


def seed_fp(user_cache: Path) -> dict:
    out = {}
    if user_cache.is_file():
        try:
            c = sqlite3.connect(f"file:{user_cache}?mode=ro", uri=True, timeout=30)
            for k, v in c.execute("SELECT key, value FROM ocr_cache WHERE key LIKE 'fp:%'"):
                try:
                    out[k] = json.loads(v)
                except ValueError:
                    pass
            c.close()
        except sqlite3.Error:
            pass
    return out


def run_folder(folder: Path, kind: str, cdir: Path, roots, user_cache: Path, fps: dict, counter: Counter,
               fix: dict | None = None) -> dict:
    import engine
    import profiles as pf
    t0 = time.time()
    cdir.mkdir(parents=True, exist_ok=True)
    if not folder.is_dir():
        return {"status": "missing"}
    skel = rl.capture_skeleton(folder, cdir)             # (READ ONLY; text files copied into CDIR)
    rl.write_json(cdir / "skeleton.json", skel)
    audio = [e for e in skel["files"] if e.get("kind") == "audio"]
    if not audio:
        return {"status": "no_audio"}
    prof_name, parents = locate(roots, str(folder))
    if not prof_name:
        return {"status": "no_root"}
    # a folder the owner's exclusion rules keep TagMender away from ("[no vox]") is not tested:
    # nothing is planned for it by design (the rules read the original files, read only)
    import exclusions
    dec = exclusions.check_folder(folder)
    if dec.excluded and not dec.kept:
        ex = next(iter(dec.excluded.values()))
        return {"status": "excluded", "kind": kind, "folder": str(folder),
                "error": f"excluded by your rule '{ex.rule.name}' ({ex.action}): not tested"}
    truth = corrected_truth(ground_truth(skel), fix)
    case = {"id": cdir.name, "folder": str(folder), "name": folder.name, "profile_name": prof_name,
            "profile": dict(pf.load(prof_name).data), "parents": parents, "had_index": engine._index_conn() is not None}
    work = cdir / "work"
    if work.exists():
        shutil.rmtree(work)
    rec = rl.Recording()
    digests = [e["digest"] for e in skel["files"] if e.get("kind") == "image" and e.get("digest")]
    originals = {e["rel"]: str(folder / e["rel"]) for e in audio}
    days = engine._refresh_days()
    audio_rels = {e["rel"] for e in audio}
    tags_now = {e["rel"]: e.get("tags") or {} for e in audio}
    out = {"status": "ok", "kind": kind, "folder": str(folder), "profile": prof_name, "audio_files": len(audio),
           "truth": truth, "variants": {}}
    with rl.CaseSession(case, rec, "record", work, seed=user_cache if user_cache.is_file() else None,
                        max_age=days * 86400 if days else None, originals=originals, seed_fp=fps,
                        seed_ocr=rl.ocr_rows_for(user_cache, digests)) as s:
        for variant in VARIANTS:
            kept = {}

            def keep(v, album_dir, plan, _kept=kept, _variant=variant):
                _kept["brief"] = brief_plan(plan, album_dir, work / "trees" / _variant / "Dest-plan", audio_rels)
            n0, raw0 = counter.total(), len(rec.raw)
            hits0 = getattr(s.http, "seed_hits", 0) if s.http else 0
            loc0 = _local_answers(s.http)
            res = rl.plan_variants(case, skel, cdir, work / "trees", s.make_engine, originals=folder, rec=rec,
                                   mode="record", progress=say, variants=(variant,), replan=False, keep=keep)[variant]
            v = {"seconds": res.get("plan_seconds"),
                 "requests": counter.total() - n0 + (len(rec.raw) - raw0),
                 "from_user_cache": getattr(s.http, "seed_hits", 0) - hits0,
                 "local_answers": {k: n - loc0.get(k, 0) for k, n in _local_answers(s.http).items()},
                 "substituted": len(res.get("substituted") or ())}
            if "error" in (res.get("plan") or {}):
                v["brief"] = {"error": res["plan"]["error"]}
            else:
                v["brief"] = kept.get("brief") or {"error": "no plan kept"}
            out["variants"][variant] = v
        n0 = counter.total()
        keys = AlbumKeys(s.http)
        for variant, v in out["variants"].items():
            v["score"] = score_folder(kind, truth, v["brief"], tags_now, variant, keys)
        out["scoring_requests"] = counter.total() - n0
        out["album_keys"] = {f"{p}:{x}": sorted(k) for (p, x), k in keys.memo.items()}
    out["requests_by_host"] = dict(counter.n)
    shutil.rmtree(work, ignore_errors=True)
    out["seconds"] = round(time.time() - t0, 1)
    return out


def _local_answers(http) -> dict:
    out = {}
    for k in ("mb_local_stats", "discogs_local_stats"):
        st = getattr(http, k, None) if http is not None else None
        out[k.split("_local")[0]] = int((st or {}).get("answers") or 0)
    return out


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------

def _cell(s: str) -> str:
    return str(s).replace("|", "/").replace("\n", " ")


def report(results: list[dict], started: str, wall: float | None) -> str:
    L = ["# TagMender real test: random box sets and soundboards", "",
         f"Run {started}; current code, planned ONLINE (nothing executed, library read only). "
         "Variants: as_is (tags as they are), no_ids (release IDs and TagMender marks taken off).", ""]
    L += ["| # | album | kind | ground truth | as_is | no_ids | verdicts (as_is / no_ids) | seconds (as_is / no_ids) "
          "| requests (as_is / no_ids) |", "|---|---|---|---|---|---|---|---|---|"]
    tot = {"box": {v: 0 for v in VARIANTS}, "soundboard": {v: 0 for v in VARIANTS}}
    cnt = {"box": 0, "soundboard": 0}
    wrong = {v: 0 for v in VARIANTS}
    splits = {v: 0 for v in VARIANTS}
    moves = {v: 0 for v in VARIANTS}
    right_album = {v: 0 for v in VARIANTS}
    fails = []
    for n, r in enumerate(results, 1):
        kind = r.get("kind", "?")
        name = Path(r.get("folder", "?")).name
        if r.get("status") == "excluded":         # (by the owner's rule: not counted either way)
            L.append(f"| {n} | {_cell(name)} | {kind} | - | excluded | excluded | {_cell(r.get('error', ''))} | | |")
            continue
        if r.get("status") != "ok":
            L.append(f"| {n} | {_cell(name)} | {kind} | - | {r.get('status')} | | {_cell(r.get('error', ''))[:200]} | | |")
            cnt[kind] = cnt.get(kind, 0) + 1
            fails.append((n, name, kind, "-", "run", {"verdict": r.get("status"), "detail": r.get("error", "")}, None))
            continue
        cnt[kind] += 1
        truth = "<br>".join(f"{_cell(g['albumartist'])} - {_cell(g['album'])} ({len(g['files'])}): {truth_text(g)}"
                            for g in r["truth"])
        cells, verd, secs, reqs = {}, [], [], []
        for v in VARIANTS:
            vv = r["variants"].get(v) or {}
            sc = vv.get("score") or {}
            if sc.get("right"):
                tot[kind][v] += 1
            splits[v] += bool(sc.get("box_split"))
            res = [f"{sc.get('plan_releases', '?')} release(s) in {sc.get('plan_albums', '?')} plan album(s):"]
            for gi, gs in enumerate(sc.get("groups") or ()):
                vd = gs.get("verdict")
                wrong[v] += vd == "WRONG"
                splits[v] += "split" in (gs.get("flags") or ())
                moves[v] += "wrong_move" in (gs.get("flags") or ())
                right_album[v] += vd == "right_album"
                res.append(f"{vd}" + (f" [{','.join(gs['claimed'])}]" if gs.get("claimed") else ""))
                tg = r["truth"][gi] if gi < len(r["truth"]) else {}
                ok = (RIGHT_SOUNDBOARD if tg.get("expect_none")
                      else RIGHT_BOX if kind == "box" or tg.get("named") else RIGHT_SOUNDBOARD | RIGHT_BOX)
                if vd not in ok:
                    fails.append((n, name, kind, truth_text(r["truth"][gi]) if gi < len(r["truth"]) else "-", v, gs,
                                  vv.get("brief")))
            cells[v] = ("RIGHT" if sc.get("right") else "not right")
            verd.append(res[0] + " " + "; ".join(res[1:]))
            secs.append(str(vv.get("seconds")))
            reqs.append(str(vv.get("requests")))
        L.append(f"| {n} | {_cell(name)} | {kind} | {truth} | {cells['as_is']} | {cells['no_ids']} | "
                 f"{_cell(' / '.join(verd))} | {' / '.join(secs)} | {' / '.join(reqs)} |")
    L += ["", "## Totals", "", "| | as_is | no_ids |", "|---|---|---|"]
    L.append(f"| boxes right (right release) | {tot['box']['as_is']}/{cnt['box']} | {tot['box']['no_ids']}/{cnt['box']} |")
    unnamed = sum(1 for r in results if r.get("kind") == "box" and r.get("status") == "ok"
                  and not any(g["named"] or g.get("expect_none") for g in r.get("truth") or ()))
    if unnamed:
        L.append(f"| (of the boxes: files naming no release, not judgeable) | {unnamed} | {unnamed} |")
    L.append(f"| soundboards right | {tot['soundboard']['as_is']}/{cnt['soundboard']} | "
             f"{tot['soundboard']['no_ids']}/{cnt['soundboard']} |")
    L.append(f"| right album (another pressing) | {right_album['as_is']} | {right_album['no_ids']} |")
    L.append(f"| wrong albums | {wrong['as_is']} | {wrong['no_ids']} |")
    L.append(f"| splits (an album planned as several; a box as more releases than it has albums) | "
             f"{splits['as_is']} | {splits['no_ids']} |")
    L.append(f"| wrong moves | {moves['as_is']} | {moves['no_ids']} |")
    secs = [float((r.get("variants") or {}).get(v, {}).get("seconds") or 0) for r in results for v in VARIANTS]
    reqs = [int((r.get("variants") or {}).get(v, {}).get("requests") or 0) for r in results for v in VARIANTS]
    L += ["", f"Planning time: {sum(secs):.0f} s over {len(secs)} plans (longest {max(secs or [0]):.0f} s); "
          f"network requests while planning: {sum(reqs)}; scoring lookups: "
          f"{sum(int(r.get('scoring_requests') or 0) for r in results)}"
          + (f"; whole run {wall:.0f} s" if wall else "") + ".", ""]
    L += ["## Every result that is not right, with the engine's own why", ""]
    for n, name, kind, truth, v, gs, brief in fails:
        L.append(f"### {n}. {name} ({kind}, {v}): {gs.get('verdict')}")
        L.append(f"- ground truth: {truth}")
        if gs.get("claimed"):
            L.append(f"- claimed: {', '.join(gs['claimed'])}")
        if gs.get("flags"):
            L.append(f"- flags: {', '.join(gs['flags'])}")
        if gs.get("detail"):
            L.append(f"- {gs['detail']}")
        for i in gs.get("albums") or ():
            a = ((brief or {}).get("albums") or [])[i]
            L.append(f"- plan album {i}: status {a.get('status')}, tier {a.get('tier')}, "
                     f"{a.get('provider') or '-'} {a.get('release_id') or 'no release'}, confidence {a.get('confidence')}"
                     + (f", held: {a['held']}" if a.get("held") else "") + f", {len(a.get('files') or ())} files")
            for w in a.get("why") or ():
                L.append(f"  - why: {_cell(w)}")
            if a.get("reason_codes"):
                L.append(f"  - reason codes: {', '.join(map(str, a['reason_codes']))}")
            for x in a.get("notes") or ():
                L.append(f"  - note: {_cell(x)}")
        if brief and brief.get("provider_notes"):
            L.append("- provider notes: " + "; ".join(f"{k}: {_cell(x)}" for k, x in brief["provider_notes"].items()))
        if brief and "error" in brief:
            L.append(f"- error: {_cell(brief['error'])[:600]}")
        L.append("")
    return "\n".join(L) + "\n"


def rescore(todo, out: Path, roots, fixes: dict | None = None) -> None:
    """Each saved result scored again from its saved plans and skeleton (no planning)."""
    import engine
    import profiles as pf
    keys = None
    for folder, kind in todo:
        cdir = out / rl.case_id(folder)
        rp, sp = cdir / "result.json", cdir / "skeleton.json"
        if not rp.is_file() or not sp.is_file():
            continue
        r = rl.read_json(rp)
        if r.get("status") != "ok":
            continue
        if keys is None:
            keys = AlbumKeys(engine.Engine(pf.load(r["profile"])).http)
        skel = rl.read_json(sp)
        tags_now = {e["rel"]: e.get("tags") or {} for e in skel["files"] if e.get("kind") == "audio"}
        r["truth"] = corrected_truth(ground_truth(skel), (fixes or {}).get(folder))
        for variant, v in r["variants"].items():
            v["score"] = score_folder(kind, r["truth"], v["brief"], tags_now, variant, keys)
        r["album_keys"] = {f"{p}:{x}": sorted(k) for (p, x), k in keys.memo.items()}
        r["rescored"] = time.strftime("%Y-%m-%d %H:%M:%S")
        rl.write_json(rp, r)
        say(f"rescored {cdir.name}: " + " ".join(f"{v}:{r['variants'][v]['score']['right']}" for v in r["variants"]))


# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("pick", help='JSON {"boxes": [folder, ...], "soundboards": [folder, ...]} and optionally '
                    '"truth": {folder: {"mb": [...], "discogs": [...], "why": "..."}}, the owner\'s correction of '
                    'what the files name')
    ap.add_argument("--out", required=True, help="scratch folder for the cases and REPORT.md")
    ap.add_argument("--only", default="", help="only folders whose path contains TEXT")
    ap.add_argument("--redo", action="store_true", help="plan again folders with a result")
    ap.add_argument("--report-only", action="store_true", help="write REPORT.md from the results there")
    ap.add_argument("--rescore", action="store_true",
                    help="score the saved plans again (no planning; the release lookups through TagMender's Http)")
    a = ap.parse_args(argv)
    out = Path(a.out).resolve()
    for lib in ("/media", "/mnt"):
        if str(out).startswith(lib + os.sep):
            sys.exit("--out must not be in a library folder")
    out.mkdir(parents=True, exist_ok=True)
    pick = json.loads(Path(a.pick).read_text(encoding="utf-8"))
    todo = [(f, "box") for f in pick.get("boxes") or ()] + [(f, "soundboard") for f in pick.get("soundboards") or ()]
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    t0 = time.time()
    # TagMender's state apart (its cache is read from the user's, never written); the rest is
    # this computer's: settings, credentials, profiles, the local MusicBrainz/Discogs data
    user_cache = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "tagmender" / "cache.sqlite"
    os.environ["XDG_STATE_HOME"] = str(out / "_state")
    os.environ["TAGMENDER_NO_PLUGINS"] = "1"
    os.environ.setdefault("TAGMENDER_DISCOGS_PLUGIN", str(_ROOT / "plugins_builtin" / "discogs"))
    os.environ.pop("TAGMENDER_PACE_ALONE", None)
    cfg_p = rl.HOME / "config.json"
    roots = json.loads(cfg_p.read_text(encoding="utf-8"))["roots"] if cfg_p.is_file() else []
    meta_p = out / "run.json"
    meta = rl.read_json(meta_p) if meta_p.is_file() else {}
    if a.rescore:
        rescore(todo, out, roots, pick.get("truth"))
    elif not a.report_only:
        fps = seed_fp(user_cache)
        counter = Counter()
        undo = counter.install()
        try:
            for folder, kind in todo:
                if a.only and a.only.lower() not in folder.lower():
                    continue
                cdir = out / rl.case_id(folder)
                rp = cdir / "result.json"
                if rp.is_file() and not a.redo:
                    continue
                say(f"[{kind}] {folder}")
                counter.n.clear()
                try:
                    r = run_folder(Path(folder), kind, cdir, roots, user_cache, fps, counter,
                                   (pick.get("truth") or {}).get(folder))
                except Exception as exc:                  # noqa: BLE001 - one folder's failure is its result
                    r = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:400],
                         "trace": traceback.format_exc()[-3000:]}
                r.setdefault("kind", kind)
                r.setdefault("folder", folder)
                r["when"] = time.strftime("%Y-%m-%d %H:%M:%S")
                rl.write_json(rp, r)
                say(f"    -> {r['status']} {r.get('seconds', '')}s "
                    + " ".join(f"{v}:{(r.get('variants') or {}).get(v, {}).get('score', {}).get('right')}"
                               for v in VARIANTS))
        finally:
            undo()
        meta = {"started": started, "wall": round(time.time() - t0, 1)}
        rl.write_json(meta_p, meta)
    results = []
    for folder, kind in todo:
        rp = out / rl.case_id(folder) / "result.json"
        if rp.is_file():
            results.append(rl.read_json(rp))
        else:
            results.append({"status": "not run", "kind": kind, "folder": folder})
    (out / "REPORT.md").write_text(report(results, meta.get("started", started), meta.get("wall")),
                                   encoding="utf-8")
    say(f"report: {out / 'REPORT.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
