#!/usr/bin/env python3
"""tools/align_run.py - does the Picard plugin choose the release TagMender chooses? (alignment)

ARCHITECTURE_V2 1d: the Picard Discogs Enrichment plugin vendors TagMender's readers and match
core but decides with its own discogs_decide.py. This measures where the two part, on the owner's
recorded intervention cases (tools/replay_capture.py), each given the SAME recorded evidence:

  TagMender  the case rebuilt and planned OFFLINE from its recording (tools/replay_lib, as
             tools/replay_run.py does; one variant, no re-plan): per album its tier, its
             MusicBrainz and Discogs release.
  plugin     for each of those albums, the plugin's own decision OUTSIDE Picard, on the same
             rebuilt files: its reader (discogs_evidence.album_location / FolderReading), the
             scans' readings recorded at capture as its OCR text (--no-scans: none), its
             requests answered from the same recording (a request not recorded: a miss,
             answered "nothing there"), discogs_decide.decide and the steps the plugin takes
             around it (the MusicBrainz release of the pick, proof of the matched release, the
             album's original); then its outcome as the plugin's defaults apply it (merge mode
             "combine": MusicBrainz first; never asking; a move to another MusicBrainz release
             decided again on that release, once). The MusicBrainz release Picard would have
             matched is the one the owner's files carry, else TagMender's.

Per album (decision 22 step 1, compare): TagMender's tier, pressing label and proof rank and its
releases, the plugin's verdict, outcome and releases, and whether they agree - the same MusicBrainz
AND Discogs release, the same tier, the same pressing label (proven | catalogue | original,
plan.pressing_tier_of; the plugin's "likely" is a catalogue pick) and, both proven, the same proof
rank (disc ID 3, barcode 2, catalogue number 1: match_core.copy_proves). An album either side
decided with a recording miss, or the plugin by a path not modelled here, is "inconclusive":
never agree, never disagree. Totals over every album, and over those both sides decided fully
offline (no miss). tests/test_alignment_gate.py holds the run to tests/known_alignment_differences.json.

The plugin is only read: its modules are imported as a package without its Picard __init__.py,
no bytecode is written. Writes $TAGMENDER_REPLAY_HOME/runs/<time>-align.json and ALIGN.md
(--out FILE: that file only).

  python3 tools/align_run.py [--plugin DIR] [--only TEXT | --case NAME] [--variant no_ids|as_is] [--no-scans]
                             [--isolated] [--jobs N] [--out FILE]
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True                         # (never a __pycache__ in the plugin's folder)

import os  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
# the replay's own offline process: its own XDG folders, every socket refused (tools/replay_run.py)
import replay_run as rr  # noqa: E402

import argparse  # noqa: E402
import collections  # noqa: E402
import importlib  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
import types  # noqa: E402

import replay_lib as rl  # noqa: E402

_HOME = rr._HOME
# (beside the repository; from a worktree below .claude/worktrees, beside the main checkout)
PLUGIN_DEFAULT = next((p / "picard-discogs-enrichment" for p in Path(__file__).resolve().parent.parent.parents
                       if (p / "picard-discogs-enrichment" / "discogs_decide.py").is_file()),
                      Path(__file__).resolve().parent.parent.parent / "picard-discogs-enrichment")
PKG = "_tm_align_plugin"

# the plugin's outcomes that apply a Discogs release as your pressing (proven by your copy)
PROVEN = ("auto", "proven_mb", "disc_id")
# each plugin outcome as TagMender's tier and pressing label (plan.pressing_tier_of): "likely" is
# a pick among pressings carrying your copy's code as strongly - REL-2's "catalogue"
OUTCOME_VIEW = {"auto": ("exact", "proven"), "proven_mb": ("exact", "proven"), "disc_id": ("exact", "proven"),
                "likely": ("exact", "catalogue"), "album_only": ("album_only", "original"),
                "nomatch": ("unresolved", "")}
# outcomes of a path this run does not model (the plugin's plain search, no folder) or an error
UNMODELLED = ("no_folder", "no_copy_evidence", "error")
# discogs_decide.musicbrainz_proven's answer -> proof rank (match_core.copy_proves)
MB_PROVEN_RANK = {"your disc ID is on it": 3, "your barcode is on it": 2, "your catalogue number is on it": 1}
# match_albums.CODE_WORDS reversed (a catalogue pick's code, REL-2)
CODE_RANK = {"catalogue number": 1, "barcode": 2, "disc ID": 3}
# what decision 22 step 1 compares, per album
FIELDS = ("musicbrainz", "discogs", "tier", "pressing", "proof")


def say(*a):
    print(*a, flush=True)


def load_plugin(folder: Path) -> types.SimpleNamespace:
    """The plugin's pure modules (no Qt, no Picard), imported from FOLDER as a package whose
    __init__.py (Picard's entry point) is never run."""
    folder = Path(folder).resolve()
    if not (folder / "discogs_decide.py").is_file():
        raise SystemExit(f"{folder}: not the Picard Discogs Enrichment plugin (no discogs_decide.py)")
    if PKG not in sys.modules:
        pkg = types.ModuleType(PKG)
        pkg.__path__ = [str(folder)]
        pkg.__package__ = PKG
        sys.modules[PKG] = pkg
    mods = {n: importlib.import_module(f"{PKG}.{n}") for n in (
        "discogs_decide", "discogs_evidence", "discogs_mapping", "discogs_kind", "discogs_ocr", "tm_readers")}
    return types.SimpleNamespace(dd=mods["discogs_decide"], de=mods["discogs_evidence"], dm=mods["discogs_mapping"],
                                 kind=mods["discogs_kind"], ocr=mods["discogs_ocr"], tr=mods["tm_readers"],
                                 folder=str(folder))


class RecordedHttp:
    """The plugin's http (get_json / get_text, as discogs_http_bridge.PicardHttp) answered from a
    case's recording alone. The plugin builds its URLs with TagMender's vendored code, so they
    are TagMender's cache keys; one not recorded is a miss ("nothing there")."""

    def __init__(self, rec: rl.Recording):
        self.rec = rec
        self.releases = {}
        self.asked = []
        self.misses = []
        self.unavailable = set()

    def _body(self, url, host):
        self.asked.append(url)
        hit = self.rec.http.get(url)
        if hit is None:
            self.misses.append(f"{host} {url}"[:300])
            return None
        if "error" in hit:
            self.unavailable.add(host)
            return None
        return None if hit.get("none") else hit.get("body")

    def get_json(self, url, host):
        body = self._body(url, host)
        if body is None:
            return None
        try:
            data = json.loads(body)
        except ValueError:
            return None
        if host == "discogs" and "/releases/" in url and isinstance(data, dict) and data.get("id"):
            self.releases[str(data["id"])] = data
        return data

    def get_text(self, url, host):
        return self._body(url, host) or ""


def mb_node(rec: rl.Recording, mbid: str) -> dict:
    """The MusicBrainz release MBID as recorded (the fullest answer: media and URL relations)."""
    best, score = {}, -1
    if not mbid:
        return best
    pre = f"https://musicbrainz.org/ws/2/release/{mbid}?"
    for k, v in rec.http.items():
        if not k.startswith(pre) or not v.get("body"):
            continue
        try:
            d = json.loads(v["body"])
        except ValueError:
            continue
        s = ("url-rels" in k) * 2 + bool(d.get("media")) + ("discids" in k) * 4
        if s > score:
            best, score = d, s
    return best


def _first(v):
    if isinstance(v, (list, tuple)):
        return str(v[0]) if v else ""
    return "" if v is None else str(v)


def mb_facts(node: dict) -> dict:
    """_mb_match_facts (the plugin's __init__.py) from the release as Picard's metadata has it."""
    li = [x for x in node.get("label-info") or () if x.get("catalog-number")]
    fmts = [m.get("format") or "" for m in node.get("media") or ()]
    media = ""
    if fmts:
        groups = []
        for f in fmts:
            if groups and groups[-1][0] == f:
                groups[-1][1] += 1
            else:
                groups.append([f, 1])
        media = " + ".join(f"{n}×{f}" if n > 1 else f for f, n in groups)
    return {"barcode": node.get("barcode") or "", "catalognumber": li[0]["catalog-number"] if li else "",
            "date": node.get("date") or "", "releasecountry": node.get("country") or "", "media": media}


def recorded_scans(rec: rl.Recording, docs_text: str) -> dict | None:
    """The scans' readings recorded at capture (TagMender's own OCR, which the plugin vendors) as
    the plugin's OCR helper's answer; None when the case has none."""
    pages, codes = [], set()
    for k, v in sorted(rec.ocr.items()):
        try:
            val = json.loads(v) if isinstance(v, str) else v
        except ValueError:
            val = v
        if k.startswith("text-") and isinstance(val, str) and val.strip():
            pages.append(val)
        elif k.startswith("barcodes") and isinstance(val, dict):
            codes |= {str(c) for c in val.get("codes") or ()}
    if not pages and not codes:
        return None
    return {"ok": True, "page_text": "\n".join(pages), "ocr_barcodes": sorted(codes), "docs_text": docs_text,
            "complete": True, "image_names": []}


def plugin_decide(P, album_dir: Path, paths: list, rec: rl.Recording, mbid: str, scans_on: bool,
                  _moved: bool = False) -> dict:
    """The plugin's decision for the album of PATHS (its files), Picard having matched MBID,
    and its outcome with the plugin's defaults."""
    http = RecordedHttp(rec)
    node = mb_node(rec, mbid)
    linked = P.tr.mb_linked_discogs_ids(node) if node else []
    facts = mb_facts(node)
    discids = P.de.mb_release_discids(node)
    loc = P.de.album_location(paths)
    out = {"mb_matched": mbid, "mb_node": bool(node), "linked": linked}
    if loc is None:
        return dict(out, outcome="no_folder", discogs="", mb=mbid, proven=False, misses=[])
    once = P.de.FolderReading(loc)
    kind = once.kind(paths, P.kind.copy_kind)
    album = once.read()
    artist = " ".join(f"{c.get('name', '')}{c.get('joinphrase', '')}" for c in node.get("artist-credit") or ()).strip()
    P.de.with_matched_names(album, artist, node.get("title") or "")
    scans = None
    if scans_on:
        try:
            docs = P.tr.documents_text(loc["album_dir"], ocr=False)
        except Exception:                                  # noqa: BLE001 - as the plugin: no documents
            docs = ""
        scans = recorded_scans(rec, docs)
    merged = P.ocr.merge_scans(album, loc["album_dir"], scans)
    ev = P.de.copy_evidence(album)
    out.update(kind=list(kind), scans=bool(scans), evidence=P.de.evidence_summary(ev)[:8])
    if not P.de.has_copy_evidence(ev):
        # (the plugin's 0.4.0 path - the plain search - is not modelled)
        return dict(out, outcome="no_copy_evidence", discogs="", mb=mbid, proven=False, misses=http.misses)
    dd = P.dd
    v = dd.decide(album, http, P.dm, mb_release_id=mbid, mb_discids=discids, linked=linked, mb_facts=facts,
                  ocr_text=merged.get("text") or "", scan_probe=merged.get("probe"), likely=True, first="mb",
                  kind=kind)
    v["mb_release"] = dd.musicbrainz_release_of(http, v, album, mbid, linked)
    v["mb_proven"] = dd.musicbrainz_proven(v, album, facts)
    if not v["mb_proven"]:
        v["mb_by_barcode"] = dd.musicbrainz_by_barcode(http, album, facts, mbid)
    if v.get("status") in ("review", "nomatch", "linked", "musicbrainz", "discogs") or (
            v.get("status") == "move" and not (v.get("best") and dd.proof_rank(v["best"]) == 3)):
        prefer = ""
        if not v.get("mb_proven"):
            v["mb_original"] = dd.musicbrainz_original(http, mbid, (kind or ("", ""))[0],
                                                       len(v.get("copy_titles") or ()))
            prefer = (v["mb_original"] or {}).get("discogs") or ""
        v["album_releases"] = dd.album_releases(v, http, P.dm, (kind or ("", ""))[0], prefer)
    best = v.get("best") or {}
    rid = str((best.get("cand") or {}).get("id") or "")
    status = v.get("status")
    out.update(status=status, best=rid, why=[str(w)[:200] for w in (v.get("why") or ())[:3]],
               mb_proven=v.get("mb_proven") or "", misses=http.misses)

    def moved(to, why):
        if _moved or not to or to == mbid:
            return None
        again = plugin_decide(P, album_dir, paths, rec, to, scans_on, _moved=True)
        again["moved_from"], again["moved_why"] = mbid, why
        again["misses"] = http.misses + again.get("misses", [])
        return dict(out, **{k: again[k] for k in again if k not in ("misses",)}, misses=again["misses"])

    if status == "auto" and v.get("mb_release"):
        return dict(out, outcome="auto", discogs=rid, mb=v["mb_release"], proven=True, proof=dd.proof_rank(best))
    if not v.get("mb_proven") and v.get("mb_by_barcode"):
        m = moved(v["mb_by_barcode"], "barcode")
        if m:
            return m
    if status == "auto":
        return dict(out, outcome="auto", discogs=rid, mb=mbid, proven=True, proof=dd.proof_rank(best))
    if status in ("linked", "musicbrainz", "discogs") and v.get("mb_proven") and (
            status != "discogs" or rid in {str(x) for x in linked}):
        return dict(out, outcome="proven_mb", discogs=rid, mb=mbid, proven=True,
                    proof=MB_PROVEN_RANK.get(str(v.get("mb_proven")), 0))
    if status == "likely":
        return dict(out, outcome="likely", discogs=rid, mb=mbid, proven=False, proof=dd.proof_rank(best))
    if status == "move":
        m = moved(v.get("move_to"), "disc ID")
        if m:
            return m
        if best and dd.proof_rank(best) == 3:
            return dict(out, outcome="disc_id", discogs=rid, mb=mbid, proven=True, proof=3)
    if status in ("linked", "musicbrainz", "discogs", "review", "move") or v.get("ruled_out"):
        # _album_only (ask_when_unsure off): the album's release, its pressing unproven; MusicBrainz
        # preferred - the release group's original in what your copy was made from
        mb = mbid
        mo = v.get("mb_original") or {}
        if not v.get("mb_proven") and mo.get("id"):
            mb = mo["id"]
        pick = dd.album_pick(v)
        dg = str(v.get("album_base") or ((pick or {}).get("cand") or {}).get("id") or "") if pick else ""
        return dict(out, outcome="album_only", discogs=dg, mb=mb, proven=False)
    return dict(out, outcome="nomatch", discogs="", mb=mbid, proven=False)


def _prop_of(files, props):
    """The proposal planned as the album of FILES (the most files in common)."""
    mine = {str(f) for f in files}
    best, n = None, 0
    for q in props or ():
        k = len(mine & {str(f) for f in getattr(q, "files", None) or ()})
        if k > n:
            best, n = q, k
    return best


def _proof_of(prop, outs):
    """The matcher's PRF-1 proof rank (match_albums' answer "proof"; a catalogue pick's code, REL-2)
    for the release PROP was identified as; None when no answer of the matcher names that release."""
    if prop is None or not getattr(prop, "release_id", None):
        return None
    src = {"musicbrainz": "mb"}.get(prop.provider or "", prop.provider or "")
    rid = str(prop.release_id)
    for o in outs or ():
        b = (o or {}).get("best") or {}
        if not ((str(b.get("source")) == src and str(b.get("id")) == rid)
                or (src == "mb" and str(b.get("mb_id") or "") == rid)
                or (src == "discogs" and str(b.get("discogs_id") or "") == rid)):
            continue
        if "proof" in o:
            return int(o["proof"] or 0)
        code = (b.get("pressing_catalogue") or {}).get("code")
        if code in CODE_RANK:
            return CODE_RANK[code]
    return None


def tagmender_albums(plan: dict, props=(), outs=()) -> list:
    """Per album of TagMender's plan: its files, tier, pressing label (plan.pressing_tier_of of the
    proposal of PROPS it was planned from), proof rank (from the matcher's answers OUTS), and
    MusicBrainz and Discogs releases."""
    import plan as planmod
    out = []
    for a in plan.get("albums") or ():
        files = [f for f in a.get("files") or () if f.get("src")]
        if not files or a.get("status") in ("ignored", "skipped"):
            continue
        ident = a.get("identification") or {}
        mb = dg = ""
        for f in files:
            ch = f.get("changes") or {}
            mb = mb or _first(ch.get("musicbrainz_albumid"))
            dg = dg or _first(ch.get("discogs_release_id"))
        prop = _prop_of([f["src"] for f in files], props)
        for t in (getattr(prop, "targets", None) or ()) if prop is not None else ():
            mb = mb or _first((t or {}).get("musicbrainz_albumid"))
            dg = dg or _first((t or {}).get("discogs_release_id"))
        prov, rid = ident.get("provider") or "", str(ident.get("release_id") or "")
        if rid and prov == "discogs":
            dg = dg or rid
        elif rid:
            mb = mb or rid
        out.append({"tier": ident.get("tier"), "provider": prov, "release_id": rid, "mb": mb, "discogs": dg,
                    "pressing": planmod.pressing_tier_of(prop) if prop is not None else "",
                    "proof": _proof_of(prop, outs),
                    "held": a.get("held") or "", "paths": [str(f["src"]) for f in files],
                    "discogs_master": next((_first((f.get("changes") or {}).get("discogs_master_id")) for f in files
                                            if (f.get("changes") or {}).get("discogs_master_id")), "")})
    return out


def _norm_id(field, v) -> str:
    v = str(v or "").strip().casefold()
    if field == "discogs":
        v = v.strip("[]")
        v = v[1:] if v[:1] == "r" and v[1:].isdigit() else v
    return v


def compare(tm: dict, pl: dict, tm_misses: int = 0) -> dict:
    """Decision 22 step 1: do TagMender (TM, a tagmender_albums row) and the plugin (PL, plugin_decide's
    answer) decide the album alike? Per field of FIELDS "agree", "disagree" or "n/a" - the
    MusicBrainz and the Discogs release (none on both sides agrees), the tier, the pressing label
    (proven | catalogue | original, plan.pressing_tier_of), and the proof rank (match_core.copy_proves:
    disc ID 3, barcode 2, catalogue number 1) when both sides prove the pressing ("unknown" when
    TagMender's rank was not found) - and a verdict: "agree" (no field disagrees), "disagree", or
    "inconclusive": a side asked what the recording does not hold (TM_MISSES, the plugin's own
    misses), or the plugin took a path this run does not model - never counted either way."""
    fields = {}
    for name, a, b in (("musicbrainz", tm.get("mb"), pl.get("mb")), ("discogs", tm.get("discogs"), pl.get("discogs"))):
        fields[name] = "agree" if _norm_id(name, a) == _norm_id(name, b) else "disagree"
    outcome = pl.get("outcome")
    p_tier, p_press = OUTCOME_VIEW.get(outcome, (None, None))
    fields["tier"] = "agree" if (tm.get("tier") or "") == p_tier else "disagree"
    fields["pressing"] = "agree" if (tm.get("pressing") or "") == p_press else "disagree"
    if tm.get("pressing") == "proven" and p_press == "proven":
        tp, pp = tm.get("proof"), pl.get("proof")
        fields["proof"] = "unknown" if tp is None else ("agree" if int(tp) == int(pp or 0) else "disagree")
    else:
        fields["proof"] = "n/a"
    differs = [f for f in FIELDS if fields[f] == "disagree"]
    p_misses = len(pl.get("misses") or ())
    if tm_misses or p_misses:
        verdict, why = "inconclusive", f"recording misses: TagMender {tm_misses}, plugin {p_misses}"
    elif outcome in UNMODELLED or p_tier is None:
        verdict, why = "inconclusive", f"the plugin's {outcome} is not modelled"
    else:
        verdict, why = ("disagree" if differs else "agree"), ""
    return {"verdict": verdict, "why": why, "fields": fields, "differs": differs}


def gate_problems(results, known) -> list:
    """Decision 22 step 1's gate (tests/test_alignment_gate.py): on every album both sides decided
    with a complete recording (no miss, a path modelled), each field that differs must be listed in
    KNOWN ({case, album, field, rule, reason}: tests/known_alignment_differences.json), and each
    entry listed must still differ - the list only shrinks. An entry of a case not run here (no
    such recording on this computer), or of an album now inconclusive, is not judged. Returns the
    problems as lines ("" none)."""
    listed = {(k["case"], k["album"], k["field"]) for k in known}
    seen, problems = {}, []
    for c in results:
        case = c.get("case") or c.get("id")
        for r in c.get("albums") or ():
            cmp_ = r.get("compare") or {}
            seen[(case, r.get("album"))] = cmp_
            if cmp_.get("verdict") != "disagree":
                continue
            for f in cmp_.get("differs") or ():
                if (case, r.get("album"), f) not in listed:
                    tm, pl = r.get("tagmender") or {}, r.get("plugin") or {}
                    problems.append(f"new disagreement: {case} / {r.get('album')} / {f}: TagMender "
                                    f"{tm.get('tier')}/{tm.get('pressing') or '-'}/{tm.get('proof')} mb {tm.get('mb')} "
                                    f"discogs {tm.get('discogs')}; plugin {pl.get('outcome')}/{pl.get('proof')} "
                                    f"mb {pl.get('mb')} discogs {pl.get('discogs')}")
    run = {c.get("case") or c.get("id") for c in results}
    for case, album, f in sorted(listed):
        if case not in run:
            continue
        cmp_ = seen.get((case, album))
        if cmp_ is None:
            problems.append(f"stale entry: {case} / {album} / {f}: no such album now")
        elif cmp_.get("verdict") == "inconclusive":
            continue
        elif f not in (cmp_.get("differs") or ()):
            problems.append(f"stale entry: {case} / {album} / {f}: the two now agree - remove it")
    return problems


def album_key(tm: dict) -> str:
    """An album of a case as the known-differences list names it: its first file, relative to the
    case (stable from run to run: no file is in two albums)."""
    rels = sorted(rl._REL.get(p, "") or os.path.basename(p) for p in tm.get("paths") or ())
    return rels[0] if rels else ""


def align_case(P, cdir: Path, work: Path, variant: str, scans_on: bool) -> dict:
    import logsetup
    import match_albums as ma
    import plan as planmod
    case = rl.read_json(cdir / "case.json")
    skel = rl.read_json(cdir / "skeleton.json")
    rec = rl.Recording.load(cdir / "record.json.gz")
    if rr.ISOLATED:
        rl.replay_credentials(case)
    tags_of = {e["rel"]: e.get("tags") or {} for e in skel.get("files") or () if e.get("kind") == "audio"}
    logsetup.reset()
    rows = []
    t = time.time()
    # (what the plan was built from, and the matcher's answers: the pressing label and proof rank)
    props, outs = [], []
    real_build, real_process = planmod.build, ma.process

    def build(proposals, *a, **kw):
        props[:] = list(proposals)
        return real_build(proposals, *a, **kw)

    def process(row, *a, **kw):
        o = real_process(row, *a, **kw)
        outs.append(o)
        return o

    def keep(_variant, album_dir, plan):
        tm_misses = rec.miss_count
        for tm in tagmender_albums(plan, props, outs):
            rels = [rl._REL.get(p, "") for p in tm["paths"]]
            owner = next((_first(tags_of.get(r, {}).get("musicbrainz_albumid")) for r in rels
                          if _first(tags_of.get(r, {}).get("musicbrainz_albumid"))), "")
            mbid = owner or tm["mb"]
            try:
                pl = plugin_decide(P, album_dir, tm["paths"], rec, mbid, scans_on)
            except Exception as exc:                       # noqa: BLE001 - one album's failure is reported
                pl = {"outcome": "error", "error": f"{type(exc).__name__}: {exc}"[:300],
                      "trace": traceback.format_exc()[-1500:], "discogs": "", "mb": "", "proven": False,
                      "misses": []}
            pl["mb_matched_from"] = "owner_tags" if owner else ("tagmender" if mbid else "none")
            row = {"album": album_key(tm), "tagmender": {k: v for k, v in tm.items() if k != "paths"}, "plugin": pl,
                   "files": len(tm["paths"]), "tm_misses": tm_misses, "plugin_misses": len(pl.get("misses") or ())}
            row["compare"] = compare(tm, pl, tm_misses)
            rows.append(row)

    planmod.build, ma.process = build, process
    try:
        with rl.CaseSession(case, rec, "replay", work / case["id"]) as s:
            res = rl.plan_variants(case, skel, cdir, work / case["id"] / "trees", s.make_engine, rec=rec,
                                   mode="replay", progress=lambda *a: None, variants=(variant,), replan=False,
                                   keep=keep)
    finally:
        planmod.build, ma.process = real_build, real_process
    shutil.rmtree(work / case["id"], ignore_errors=True)
    err = (res.get(variant, {}).get("plan") or {}).get("error")
    return {"id": case["id"], "name": case["name"], "case": cdir.name, "seconds": round(time.time() - t, 1),
            "variant": variant, "error": err.splitlines()[0] if err else None, "albums": rows}


def case_dirs(only: str = "", exact: str = "") -> list:
    """The recorded cases that can be run (captured whole), by folder name: containing ONLY, or
    named EXACT."""
    cases_dir = _HOME / "cases"
    out = []
    for cdir in sorted(p for p in cases_dir.iterdir() if p.is_dir()) if cases_dir.is_dir() else ():
        if not (cdir / "case.json").is_file() or not (cdir / "record.json.gz").is_file():
            continue
        cap = cdir / "capture.json"
        if cap.is_file() and rl.read_json(cap).get("status") != "ok":
            continue
        if only and only.lower() not in cdir.name.lower():
            continue
        if exact and cdir.name != exact:
            continue
        out.append(cdir)
    return out


def run_cases(cdirs, *, plugin: str, variant: str = "no_ids", scans_on: bool = True, isolated: bool = True,
              jobs: int = 1, progress=say) -> list:
    """Each case of CDIRS aligned in a process of its own (this script, --case NAME --out FILE: its
    own XDG folders and refused sockets), JOBS at a time. Returns the cases' results in CDIRS' order."""
    import subprocess
    import tempfile
    from concurrent.futures import ThreadPoolExecutor
    tmp = Path(tempfile.mkdtemp(prefix="tm-align-"))

    def one(i_cdir):
        i, cdir = i_cdir
        out = tmp / f"{i}.json"
        cmd = [sys.executable, str(Path(__file__).resolve()), "--case", cdir.name, "--out", str(out),
               "--plugin", str(plugin), "--variant", variant] + (["--no-scans"] if not scans_on else []) + \
            (["--isolated"] if isolated else [])
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
        try:
            got = json.loads(out.read_text(encoding="utf-8"))["results"]
        except (OSError, ValueError, KeyError):
            got = [{"id": cdir.name, "name": cdir.name, "case": cdir.name, "albums": [],
                    "error": f"align process ended {p.returncode}: "
                             f"{p.stdout.decode('utf-8', 'replace')[-300:]}"}]
        progress(f"  {cdir.name}: {sum(len(r.get('albums') or ()) for r in got)} albums")
        return got
    try:
        with ThreadPoolExecutor(max(1, jobs)) as pool:
            parts = list(pool.map(one, enumerate(cdirs)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return [r for part in parts for r in part]


def summarize(results) -> dict:
    rows = [r for c in results for r in c.get("albums") or ()]
    full = [r for r in rows if not r["tm_misses"] and not r["plugin_misses"]]

    def tally(rs):
        return {"albums": len(rs),
                "verdict": dict(collections.Counter(r["compare"].get("verdict", "error") for r in rs)),
                "differs": dict(collections.Counter(f for r in rs if r["compare"].get("verdict") == "disagree"
                                                    for f in r["compare"].get("differs") or ())),
                **{f: dict(collections.Counter((r["compare"].get("fields") or {}).get(f, "error") for r in rs))
                   for f in FIELDS},
                "tagmender_tiers": dict(collections.Counter(str(r["tagmender"]["tier"]) for r in rs)),
                "tagmender_pressing": dict(collections.Counter(str(r["tagmender"].get("pressing")) for r in rs)),
                "plugin_outcomes": dict(collections.Counter(r["plugin"].get("outcome") for r in rs))}
    return {"cases": len(results), "case_errors": sum(1 for c in results if c.get("error")),
            "cases_fully_offline": sum(1 for c in results if c.get("albums") and all(
                not r["tm_misses"] and not r["plugin_misses"] for r in c["albums"])),
            "all": tally(rows), "fully_offline": tally(full), "network_attempts": len(rr.NETWORK_ATTEMPTS)}


def report_md(summary, results, variant, plugin_dir) -> str:
    L = ["# Alignment: the Picard plugin's release choice against TagMender's", "",
         f"Run {time.strftime('%Y-%m-%d %H:%M')}; variant {variant}; plugin {plugin_dir}.", "",
         "Agree: the same MusicBrainz and Discogs release, tier, pressing label and (both proven) proof "
         "rank. Inconclusive: a side asked what the recording does not hold, or a path not modelled.", "",
         f"- cases: {summary['cases']} (errors {summary['case_errors']}; network attempts "
         f"{summary['network_attempts']}); fully offline (no miss on either side): {summary['cases_fully_offline']}"]
    for name in ("all", "fully_offline"):
        t = summary[name]
        L += [f"- {name.replace('_', ' ')}: {t['albums']} albums; {t['verdict']}; fields that differ "
              f"{t['differs']}",
              f"  - TagMender tiers {t['tagmender_tiers']}; pressing {t['tagmender_pressing']}; plugin outcomes "
              f"{t['plugin_outcomes']}"]
    L += ["", "| case | album | verdict | differs | TM tier / pressing / proof | TM MusicBrainz | TM Discogs "
              "| plugin outcome / proof | plugin MusicBrainz | plugin Discogs | misses TM/plugin |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for c in results:
        if c.get("error") and not c.get("albums"):
            L.append(f"| {c['name']} | ERROR {str(c['error'])[:80]} |||||||||")
        for r in c.get("albums") or ():
            tm, pl, cmp_ = r["tagmender"], r["plugin"], r["compare"]
            L.append(f"| {c['name'][:50]} | {r.get('album', '')[:40]} | {cmp_.get('verdict', '')} | "
                     f"{', '.join(cmp_.get('differs') or ())} | {tm['tier']} / {tm.get('pressing') or '-'} / "
                     f"{tm.get('proof')} | {tm['mb'][:8]} | {tm['discogs']} | {pl.get('outcome')} / "
                     f"{pl.get('proof', '')} | {str(pl.get('mb') or '')[:8]} | {pl.get('discogs', '')} | "
                     f"{r['tm_misses']}/{r['plugin_misses']} |")
    return "\n".join(L) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--plugin", default=os.environ.get("TAGMENDER_ALIGN_PLUGIN") or str(PLUGIN_DEFAULT),
                    help="the Picard Discogs Enrichment plugin's folder (read only)")
    ap.add_argument("--only", default="", help="only cases whose folder name contains TEXT")
    ap.add_argument("--case", default="", help="only the case of this folder name")
    ap.add_argument("--variant", default="no_ids", choices=rl.VARIANTS,
                    help="the tags as they are, or without release IDs and marks (default)")
    ap.add_argument("--no-scans", action="store_true", help="the plugin without the recorded scan readings")
    ap.add_argument("--isolated", action="store_true", help="none of this computer's settings (as replay_run)")
    ap.add_argument("--jobs", type=int, default=1, help="cases aligned side by side, each in a process of its own")
    ap.add_argument("--out", default="", help="write the results to this file only (no run file, no ALIGN.md)")
    a = ap.parse_args(argv)
    P = load_plugin(Path(a.plugin))
    work = rr._ISO / "align"
    cdirs = case_dirs(a.only, a.case)
    if a.jobs > 1:
        results = run_cases(cdirs, plugin=P.folder, variant=a.variant, scans_on=not a.no_scans,
                            isolated=a.isolated, jobs=a.jobs)
    else:
        results = []
        for cdir in cdirs:
            try:
                r = align_case(P, cdir, work, a.variant, not a.no_scans)
            except Exception as exc:                       # noqa: BLE001 - one case's failure is reported
                r = {"id": cdir.name, "name": cdir.name, "case": cdir.name,
                     "error": f"{type(exc).__name__}: {exc}"[:300], "trace": traceback.format_exc()[-2000:],
                     "albums": []}
            results.append(r)
    for r in results:
        for row in r.get("albums") or ():
            cmp_ = row["compare"]
            say(f"{cmp_.get('verdict', 'ERR'):>12} {r['name'][:50]:50} TM {row['tagmender']['tier']}/"
                f"{row['tagmender'].get('pressing') or '-'} {row['tagmender']['discogs'] or '-'} | plugin "
                f"{row['plugin'].get('outcome')} {row['plugin'].get('discogs') or '-'} | "
                f"{','.join(cmp_.get('differs') or ()) or '-'} | misses {row['tm_misses']}/{row['plugin_misses']}")
        if r.get("error") and not r.get("albums"):
            say(f"ERR {r.get('case') or r['id']}: {r['error']}")
    summary = summarize(results)
    if a.out:
        rl.write_json(Path(a.out), {"summary": summary, "variant": a.variant, "plugin": P.folder, "results": results})
    else:
        (_HOME / "runs").mkdir(parents=True, exist_ok=True)
        out = _HOME / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-align.json"
        rl.write_json(out, {"summary": summary, "variant": a.variant, "plugin": P.folder, "results": results})
        (_HOME / "ALIGN.md").write_text(report_md(summary, results, a.variant, P.folder), encoding="utf-8")
        say(f"written: {out} and {_HOME / 'ALIGN.md'}")
    say(json.dumps(summary))
    shutil.rmtree(rr._ISO, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
