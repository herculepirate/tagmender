"""pressing_infer.py - PRS-1: the pressing of an album inferred from every clue of the copy.

ARCHITECTURE_V2 1b item 4 (decided 2026-12-06, superseding "a pressing's tags only when proven"):
the album is known; which of its releases (pressings) the copy is, is scored across all of them,
each clue a weighted log-likelihood, never by album-specific code:

  - the copy's codes (barcode, catalogue number, disc ID, matrix - scanned or tagged): the
    matcher's own clues (match_core.file_clues / pressing_clues), weighed as EVI-1 weighs them;
  - what the copy is made from, by its audio (a CD rip: 44.1 kHz/16 bit whole CD sectors, a rip
    log or cue; a download: CD quality that is not whole sectors, a shop's tags; hi-res; SACD/DSD;
    a record or tape by its names) against each pressing's media;
  - each pressing's own track lengths (masterings differ by seconds), track and disc count: the
    files lined up with its tracks in order, every length compared with a noise the copy itself
    shows (a CD rip fits its pressing to the millisecond, a vinyl rip drifts by a per cent);
  - names, tags and companions, through the matcher's clues (label, country, year, edition,
    scans, rip log date) and its clues against;
  - the profile's preferred countries and formats, as a weak prior only.

Pressings are compared two by two: their lengths only on the files both list a length for, at
the coarser precision of the two (a pressing listed in whole seconds against one listed to the
millisecond: a second either way is no difference), so a margin never comes from how precisely a
pressing lists its lengths, nor from its listing none - only from lengths that differ beyond
rounding and noise, a code, the media, the track and disc count, or names.
The best pressing is "inferred" when it beats every other by INFER_MARGIN (a likelihood ratio of
about 20 to 1) without the prior, fits the copy positively (its lengths agree - a pressing alone: and its
media is not against -, or a code of the copy is on it), and every pressing the databases list of the album was
compared (none failing or cut short); otherwise the original release in the copy's format stands
in (ORG-1). Pure: no files, no network; match_albums gathers the evidence.
"""
from __future__ import annotations

import math

# (a likelihood ratio of e^3, about 20 to 1, between the pick and its runner-up)
INFER_MARGIN = 3.0
# (lengths: a pressing whose lengths are listed to the millisecond (a disc's TOC, a download's
# files) is compared to a tenth of a second; one listed in whole seconds (typed off a sleeve,
# rounded or cut off) to half a second beyond a second - its rounding is no other mastering. Two
# pressings are compared at the coarser precision of the two: PRECISION_S, a second either way)
SIGMA_FLOOR_S = 0.1
SIGMA_FLOOR_ROUNDED_S = 0.5
PRECISION_MS = 0.001
PRECISION_S = 1.0
# (the noise of the copy: k times the median relative difference of the best-fitting pressing)
SIGMA_REL_K = 1.5
SIGMA_REL_MIN = 0.0005
SIGMA_REL_MAX = 0.04
TRACK_COST_CAP = 6.0
# (a length one side does not know: as if two noises off)
UNKNOWN_COST = math.log1p(4.0) * 0.75
# (a track of the pressing the files lack, a file the pressing lacks)
MISSING_COST = 2.5
EXTRA_COST = 3.0
OTHER_DISCS_CAP = 20
# (the in-order alignment is skipped for very large releases, or counts far apart: lined up by
# position, the difference counted as tracks missing or extra)
DP_MAX_CELLS = 40_000
ALIGN_MAX_GAP = 6
# (a pressing of another media than the copy's by its own evidence: when every one is, the copy's
# pressing is not listed and none is inferred)
OTHER_MEDIA_COST = 1.5
# (EVI-1's weights, the matcher's clue names; lengths, formats and fuzzy matches are weighed here)
CLUE_WEIGHTS = {"disc TOC": 6.0, "barcode": 6.0, "catalogue number": 4.0, "source link": 4.0, "matrix": 4.0,
                "isrc": 2.0, "fingerprint": 1.0, "date": 1.5, "sid code": 0.5, "label code": 0.5,
                "label": 1.5, "packaging": 1.0, "country": 2.0, "script": 0.5, "code": 4.0,
                "folder catalogue number": 4.0}
AGAINST_COST = 2.5
# (a code of the copy on the pressing: it fits whatever its lengths)
POSITIVE_CODES = ("disc TOC", "barcode", "catalogue number", "source link", "matrix", "code", "folder catalogue number")
# (what each clue is called in the notes)
_WORDS = {"lengths": "track lengths", "structure": "track and disc count", "format": "media",
          "prior": "your preferred countries and formats"}


def copy_kind(album: dict) -> dict:
    """What the copy is made from, by its own evidence: {"kind": "cd" | "digital" | "vinyl" |
    "cassette" | "" , "not_cd": bool, "hires": bool, "sacd": bool, "why": str}. The folder name's
    media word first (a record, a tape, a download named so), then the audio: whole CD sectors or
    a rip log/cue is a CD rip; CD quality that is not whole sectors is not a CD (a download, or a
    record ripped at 16/44.1); hi-res audio is no CD; DSD or 88.2/176.4 kHz is an SACD."""
    audio = album.get("audio") or {}
    hint = str(album.get("media_hint") or "")
    out = {"kind": "", "not_cd": False, "hires": bool(audio.get("hires")), "sacd": bool(audio.get("sacd")), "why": ""}
    if hint in ("cd", "vinyl", "cassette", "digital"):
        out.update(kind=hint, why=f"the folder name says {hint}")
    elif audio.get("cd_frames") or album.get("rip_log_toc") or album.get("tocs_read"):
        out.update(kind="cd", why="a CD rip (whole CD sectors or a rip log)")
    elif album.get("store_tracks"):
        out.update(kind="digital", why="a download (a shop's track IDs in the tags)")
    if audio.get("not_cd") and out["kind"] != "cd":
        out.update(not_cd=True, why=out["why"] or "CD-quality audio that is not whole CD sectors (no CD rip)")
    if out["hires"] and out["kind"] == "cd" and not hint:
        out["kind"] = ""                  # (hi-res audio beside a rip log: an earlier CD rip, not this audio)
    if out["hires"] and not out["why"]:
        out["why"] = "hi-res audio (no CD)"
    if out["sacd"] and not out["why"]:
        out["why"] = "SACD audio (DSD)"
    return out


def _kind_known(kind: dict) -> bool:
    return bool(kind.get("kind") or kind.get("not_cd") or kind.get("hires") or kind.get("sacd"))


def format_cost(kind: dict, cand: dict) -> float:
    """MED-*: the cost of a pressing's media given what the copy is made from (0: fits)."""
    kinds = set(cand.get("formats") or ())
    if not kinds:
        return 0.0
    if kind.get("sacd"):
        return 0.0 if cand.get("sacd_media") else 1.0 if "cd" in kinds else 1.5
    if kind.get("hires"):
        if cand.get("hires_media") or kinds & {"digital", "vinyl"}:
            return 0.0
        return 3.0                                 # (hi-res audio never came off a CD)
    k = kind.get("kind") or ""
    if k == "cd":
        return 0.0 if "cd" in kinds else 1.5 if "digital" in kinds else 3.0
    if k == "digital":
        return 0.0 if "digital" in kinds else 1.5 if "cd" in kinds else 2.0
    if k in ("vinyl", "cassette"):
        return 0.0 if k in kinds else 2.5
    if kind.get("not_cd"):
        return 2.0 if kinds <= {"cd"} else 0.0
    return 0.0


def _track_cost(q: float, c: float, sigma_rel: float, floor: float = SIGMA_FLOOR_ROUNDED_S) -> float:
    if q <= 0 or c <= 0:
        return UNKNOWN_COST
    sigma = max(floor, sigma_rel * c)
    z = (q - c) / sigma
    return min(TRACK_COST_CAP, math.log1p(z * z))


def align(q: list, c: list) -> list:
    """The files' lengths Q lined up in order with a pressing's track lengths C (seconds): pairs
    (i, j); unpaired files are extra, unpaired tracks missing. Equal counts pair by position; else
    the in-order alignment with the least cost (a length within a few per cent pairs)."""
    n, m = len(q), len(c)
    if n == m or abs(n - m) > ALIGN_MAX_GAP or n * m > DP_MAX_CELLS:
        return [(i, i) for i in range(min(n, m))]
    band = abs(n - m) + 2               # (a few tracks more or fewer: the alignment stays near the diagonal)
    rel = 0.02

    def cost(i, j):
        return _track_cost(q[i], c[j], rel)
    inf = float("inf")
    d = [[inf] * (m + 1) for _ in range(n + 1)]
    d[0][0] = 0.0
    for i in range(n + 1):
        for j in range(max(0, i - band), min(m, i + band) + 1):
            v = d[i][j]
            if v == inf:
                continue
            if i < n and v + EXTRA_COST < d[i + 1][j]:
                d[i + 1][j] = v + EXTRA_COST
            if j < m and v + MISSING_COST < d[i][j + 1]:
                d[i][j + 1] = v + MISSING_COST
            if i < n and j < m:
                w = v + cost(i, j)
                if w < d[i + 1][j + 1]:
                    d[i + 1][j + 1] = w
    pairs, i, j = [], n, m
    while i > 0 or j > 0:
        v = d[i][j]
        if i > 0 and j > 0 and abs(d[i - 1][j - 1] + cost(i - 1, j - 1) - v) < 1e-9:
            pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif i > 0 and abs(d[i - 1][j] + EXTRA_COST - v) < 1e-9:
            i -= 1
        else:
            j -= 1
    return pairs[::-1]


def _rel_noise(q, c, pairs, deadband: float = 0.0) -> float | None:
    """The median relative difference of the paired lengths both sides know, beyond DEADBAND (a
    rounding to the second) (None: too few)."""
    rel = sorted(max(0.0, abs(q[i] - c[j]) - deadband) / c[j] for i, j in pairs if q[i] > 0 and c[j] > 0)
    if len(rel) < max(2, len(q) // 2):
        return None
    return rel[len(rel) // 2]


def _cand_lengths(cand: dict) -> list:
    return [float(t.get("secs") or 0) for t in cand.get("tracks") or ()]


def _other_discs(cand: dict, c: list) -> int:
    """The tracks of a box's other discs when the matcher read the copy as one disc of it
    (match_core._box_disc: the candidate's tracks are that disc's): the box is not the album,
    as a set holding it is not (at most OTHER_DISCS_CAP counted)."""
    if not cand.get("box_disc"):
        return 0
    media = cand.get("media_info") or ()
    total = sum(len(m.get("tracks") or ()) for m in media)
    return min(OTHER_DISCS_CAP, max(0, total - len(c)) if media else OTHER_DISCS_CAP)


def _precision(c: list) -> float:
    """The precision a list of lengths is given with: PRECISION_S (whole seconds, typed off a
    sleeve - rounded or cut off), PRECISION_MS (to the millisecond: a disc's TOC, a download's
    files), or 0.0 (no length listed)."""
    known = [x for x in c if x > 0]
    if not known:
        return 0.0
    if all(abs(x - round(x)) < 0.0005 for x in known):
        return PRECISION_S
    return PRECISION_MS


def _costs(q, c, pairs, sigma_rel, precision) -> dict:
    """{file index: the cost of its length against the pressing's track it is lined up with}, only
    where both lengths are known. Compared at PRECISION: a difference within it (a rounding, a
    length cut off to the second) is none; only what lies beyond it counts against the noise."""
    floor = SIGMA_FLOOR_ROUNDED_S if precision >= PRECISION_S else SIGMA_FLOOR_S
    out = {}
    for i, j in pairs:
        a, b = q[i], c[j]
        if a <= 0 or b <= 0:
            continue
        d = max(0.0, abs(a - b) - (precision if precision >= PRECISION_S else 0.0))
        z = d / max(floor, sigma_rel * b)
        out[i] = min(TRACK_COST_CAP, math.log1p(z * z))
    return out


def _lengths_between(a: dict, b: dict) -> float:
    """What lengths say for pressing A over pressing B (their per-file costs at both precisions):
    compared only on the files both list a length for, at the coarser of their two precisions. A
    pressing listing no lengths neither gains nor loses on them; precision alone separates none."""
    p = max(a["precision"], b["precision"])
    if not a["precision"] or not b["precision"]:
        return 0.0
    ca, cb = a["costs"][p], b["costs"][p]
    both = ca.keys() & cb.keys()
    return sum(cb[i] - ca[i] for i in both)


def _fits(q, c, pairs, sigma_rel) -> bool:
    """The pressing's lengths agree with the files' positively: most of them known and within
    two noises (or two seconds)."""
    known = [(q[i], c[j]) for i, j in pairs if q[i] > 0 and c[j] > 0]
    if not q or len(known) < max(2, (2 * len(q)) // 3):
        return False
    ok = sum(1 for a, b in known if abs(a - b) <= max(2.0, 3 * sigma_rel * b))
    return ok >= len(known) - max(0, len(known) // 10) and len(pairs) == len(q)


def infer(files_secs: list, cands: list, kind: dict, prefs: dict | None = None, complete: bool = True) -> dict:
    """Score each candidate pressing (CANDS: [{"key", "cand" (the matcher's candidate: tracks
    with "secs", formats, country, ...), "clues", "clues_against"}]) against the copy (FILES_SECS:
    its tracks' lengths in order; KIND: copy_kind). PREFS: {"countries": [...], "formats": [...]}.
    COMPLETE: the matcher scored every pressing it knows of the album (no database failing or cut
    short, no listing capped): otherwise nothing is inferred - the pressing of the copy may be one
    never scored. Pressings are compared two by two: the pick is the one that beats every other by
    the most, its margin what it beats the closest by - the lengths of two pressings counted only
    where both list them, at the coarser precision of the two (never a margin from how precisely
    a pressing lists its lengths, nor from its listing none).
    Returns {"pick", "runner_up" (keys or None), "tier": "inferred" | "original", "margin",
    "scores": {key: total}, "clues": {key: [(what, value)]}, "why": str}."""
    prefs = prefs or {}
    q = [float(x or 0) for x in files_secs]
    q_prec = _precision(q)
    rows = []
    for e in cands:
        c = _cand_lengths(e["cand"])
        pairs = align(q, c)
        rows.append((e, c, pairs))

    def deadband(c):
        p = max(_precision(c), q_prec)
        return p if p >= PRECISION_S else 0.0
    # (the copy's noise: what the best-fitting pressing leaves beyond its rounding; a CD rip fits
    # to the floor)
    noises = [r for r in (_rel_noise(q, c, pairs, deadband(c)) for _e, c, pairs in rows) if r is not None]
    sigma_rel = min(SIGMA_REL_MAX, max(SIGMA_REL_MIN, SIGMA_REL_K * min(noises))) if noises else 0.02
    base, info, clues, fits, prior_of = {}, {}, {}, {}, {}
    countries = [str(x).upper() for x in prefs.get("countries") or ()]
    pref_formats = [str(x).casefold() for x in prefs.get("formats") or ()]
    for e, c, pairs in rows:
        key = e["key"]
        paired_q = {i for i, _ in pairs}
        paired_c = {j for _, j in pairs}
        prec = max(_precision(c), q_prec) if _precision(c) else 0.0
        costs = {p: _costs(q, c, pairs, sigma_rel, p) for p in (PRECISION_MS, PRECISION_S)}
        info[key] = {"precision": prec, "costs": costs}
        own = -sum((costs[prec] if prec else {}).values())
        structure = -(MISSING_COST * (len(c) - len(paired_c) + _other_discs(e["cand"], c))
                      + EXTRA_COST * (len(q) - len(paired_q)))
        fmt = -format_cost(kind, e["cand"])
        named = 0.0
        told = []
        for k in (e.get("clues") or {}):
            w = CLUE_WEIGHTS.get(k)
            if w:
                named += w
                told.append(k)
        against = list(e.get("clues_against") or ())
        named -= AGAINST_COST * len(against)
        prior = 0.0
        cc = str(e["cand"].get("country") or "").upper()
        if cc and cc in countries:
            prior += 0.6 / (1 + countries.index(cc))
        if pref_formats and pref_formats[0] in {str(f).casefold() for f in e["cand"].get("formats") or ()}:
            prior += 0.3
        base[key] = structure + fmt + named
        prior_of[key] = prior
        code = any(k in told for k in POSITIVE_CODES)
        lengths_fit = _fits(q, c, pairs, sigma_rel)
        # (lengths that fit; a pressing alone also its media not against the copy's - one alone has no
        # other to be told from, so it must fit positively on every clue there is)
        fits[key] = code or (lengths_fit and (fmt == 0.0 or len(rows) > 1)) or (
            # (the only pressing listed, listing no lengths: its media your copy's, nothing against it)
            len(rows) == 1 and not any(x > 0 for x in c) and len(c) == len(q) and not against
            and fmt == 0.0 and bool(e["cand"].get("formats")) and _kind_known(kind))
        clues[key] = [("lengths", round(own, 1)), ("structure", round(structure, 1)), ("format", round(fmt, 1)),
                      ("names", round(named, 1)), ("prior", round(prior, 1))] + \
            [("clue", k) for k in told] + [("against", a) for a in against]
    keys = sorted(base, key=str)
    if not keys:
        return {"pick": None, "runner_up": None, "tier": "original", "margin": 0.0, "scores": {}, "clues": {},
                "why": "no pressing to score"}

    def between(a, b):                  # (the evidence for A over B, the prior left out)
        return base[a] - base[b] + _lengths_between(info[a], info[b])
    worst = {}
    for a in keys:
        others = [(between(a, b), str(b), b) for b in keys if b != a]
        worst[a] = min(others) if others else (float("inf"), "", None)
    # (the pick beats every other by the most; the prior only orders pressings the evidence ties)
    order = sorted(keys, key=lambda k: (-worst[k][0], -prior_of[k], str(k)))
    pick = order[0]
    margin, _n, runner = worst[pick]
    tier = "inferred" if complete and fits[pick] and margin >= INFER_MARGIN else "original"
    scores = {k: (worst[k][0] if worst[k][2] is not None else 0.0) + prior_of[k] for k in keys}
    pair_clues = None
    if runner is not None:
        lead = _lengths_between(info[pick], info[runner])
        pair_clues = (dict(clues[pick], lengths=round(lead, 1)), dict(clues[runner], lengths=0.0))
    why = _why(pick, runner, margin, pair_clues, tier, kind, sigma_rel)
    if not complete:
        why += "; not every pressing of the album could be compared (a database failed or a listing was cut short)"
    return {"pick": pick, "runner_up": runner, "tier": tier,
            "margin": round(margin, 1) if margin != float("inf") else None,
            "scores": {k: round(v, 1) for k, v in scores.items()}, "clues": clues, "why": why,
            "noise": round(sigma_rel, 4)}


def _why(pick, runner, margin, pair_clues, tier, kind, sigma_rel) -> str:
    """The deciding clues, in words: what tells the pick from its runner-up most (PAIR_CLUES:
    their clues, the lengths as they count between the two)."""
    if runner is None:
        return "the only pressing listed that fits" if tier == "inferred" else "no pressing fits positively"
    a = {k: v for k, v in pair_clues[0].items() if k in _WORDS or k == "names"}
    b = {k: v for k, v in pair_clues[1].items() if k in _WORDS or k == "names"}
    diffs = sorted(((a[k] - b.get(k, 0.0), k) for k in a), reverse=True)
    parts = [f"{_WORDS.get(k, 'names, tags and scans')} +{d:.1f}" for d, k in diffs if d >= 0.5]
    base = ", ".join(parts) or "nothing"
    if kind.get("why") and any(k == "format" for d, k in diffs if d >= 0.5):
        base += f" ({kind['why']})"
    return (f"{'inferred' if tier == 'inferred' else 'not separated'} by {base}; margin {margin:.1f} "
            f"over the runner-up (noise {100 * sigma_rel:.2f} %)")
