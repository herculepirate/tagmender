"""decide.py - TagMender's final verdict on an album, pure (ARCHITECTURE_V2 decision 22, step 2).

match_albums._process_album searches (MusicBrainz, Discogs, the scans, the shops, gnudb, AcoustID,
the web), then decides. This is the deciding: given what the searches found (the two databases'
scored results, the combined pick) and what the caller established by I/O (facts below), it
settles R9, tells the copy's disagreements (R3/R11, BAR-4/BAR-6), holds a pick MusicBrainz could
not check (OUT-1), proves the pressing (PRF-1) or tags the album only (ORG-1, ALB-5, EDN-2), and
writes a catalogue number's pick as such (REL-2) - the same answer ("out") _process_album has always
returned. Nothing here reads a file, the network, a database or the clock: every such result is
passed in (tests/test_v0968_decide_pure.py holds it to that), so the Picard plugin can vendor it.

The helpers below moved here from match_albums unchanged (match_albums imports them back, so
every caller and ma.<name> still works).
"""
from __future__ import annotations

import re

import match_core as mc


def copy_source(album):
    """What the files were made from, as far as they tell: "vinyl", "cd" or "digital"
    (the folder name first, then a rip log / cue sheet / disc TOC or whole CD sectors for a
    CD, a shop's track ID or CD-quality tracks that are not CD sectors for a download);
    "" when they do not say (hi-res audio alone may be a vinyl rip or a download)."""
    hint = album.get("media_hint") or ""
    if hint:
        return hint
    audio = album.get("audio") or {}
    if album.get("tocs") or audio.get("cd_frames"):
        return "cd"
    if album.get("store_tracks") or audio.get("not_cd"):
        return "digital"
    if album.get("tags_media") == "cd" and not audio.get("hires"):
        return "cd"                                 # (MED-14: the album tags' "10CD", last)
    return ""


def _sure_if_no_album_only(final, album, cfg, tie=None):
    """FINAL, or the sure pick it set aside (match_core.combine, Discogs's pressings tied) when
    the album could not be tagged as "album known" after all: that would leave it unresolved. So
    too when the tied pressings are all of another media than your copy: a sure pick stands.
    TIE: tie_source(album, final), when the caller has it."""
    if final.get("sure_elsewhere"):
        ao = mc.album_only(final, cfg, tie_source(album, final) if tie is None else tie)
        if not ao or ao.get("other_kind"):
            return final["sure_elsewhere"]
    return final


def tie_source(album, final):
    """What the files were made from, for the tied pressings album_only keeps: copy_source,
    but not "cd" when nothing proves it, as file_clues has it: hi-res audio beside a rip
    log (an earlier CD rip), or whole CD sectors only when a download of the album is whole
    sectors too and no rip log or scans back the CD up (Voivod - Lost Machine - Live)."""
    source = copy_source(album)
    if source != "cd" or album.get("media_hint"):
        return source
    if (album.get("audio") or {}).get("hires"):
        return ""
    backed = album.get("rip_log_toc") or (album.get("scans") or {}).get("physical")
    if not backed and any(mc._sector_aligned_download(s) for s in (final or {}).get("scored") or ()):
        return ""
    return source


def hard_proof(best):
    """The pick rests on something only your copy's own pressing has: its exact disc ID
    attached in MusicBrainz, the shop page the files link to (MusicBrainz ties it to this
    release: never a MusicBrainz/Discogs release link in the tags, another tagger's word), or a barcode. (Not a barcode only typed
    in notes or written by another tagger: mc.WEAK_BARCODES. Not audio fingerprints: they find
    the recordings, which every pressing of the album shares.)"""
    if not best:
        return False
    clues = best.get("clues") or {}
    return mc._exact_toc(best) or "source link" in clues or mc.barcode_proves(best)


# the lookups whose failure counts as MusicBrainz's (a source note: the album is retried)
MB_CLUES = ("musicbrainz disc ID", "musicbrainz link lookup", "musicbrainz release group")


def gnudb_disc_tracks(entry, cand):
    """The candidate's tracks on the disc the entry is for (a gnudb entry holds one disc, a
    release every disc); a single-disc release numbered otherwise (one disc of a box) is
    taken whole. [] when the disc's track count is not the entry's: nothing to compare."""
    tracks = cand.get("tracks") or []
    disc = [t for t in tracks if (t.get("disc") or 1) == entry.get("disc", 1)]
    if len(disc) != len(entry["tracks"]) and len({t.get("disc") or 1 for t in tracks}) == 1:
        disc = tracks
    return disc if len(disc) == len(entry["tracks"]) else []


def gnudb_titles_agree(entry, cand):
    """(agreeing, compared): gnudb's track titles that match those of the candidate's disc
    in order."""
    pairs = [(a, b.get("title") or "") for a, b in zip(entry["tracks"], gnudb_disc_tracks(entry, cand)) if a]
    agree = sum(1 for a, b in pairs
                if mc._ratio(mc.fold(mc.strip_edition(a)), mc.fold(mc.strip_edition(b))) >= 0.9)
    return agree, len(pairs)


def gnudb_note(entry, cand=None):
    """The entry as a clue: "gnudb: Artist - Title (1998, Rock): 9/10 track titles agree
    with the pick"."""
    extra = ", ".join(str(x) for x in (entry.get("year"), entry.get("genre") or entry.get("category")) if x)
    note = f"gnudb: {entry['artist']} - {entry['title']}" + (f" ({extra})" if extra else "")
    if cand:
        agree, n = gnudb_titles_agree(entry, cand)
        if n:
            note += f": {agree}/{n} track titles agree with the pick"
    return note


def note_gnudb(out, album, final):
    """The gnudb entries as clues for whoever reviews the album, compared with the final
    pick's track titles; kept out of the match's own notes and `why` (never proof)."""
    entries = album.get("gnudb") or []
    if not entries:
        return
    out["gnudb"] = list(entries)                 # (GNU-1: the engine's web step may use them)
    cand = ((final or {}).get("best") or {}).get("cand")
    out["gnudb_notes"] = [gnudb_note(e, cand) for e in entries] + list(out.get("gnudb_notes") or [])


TWIN_LENGTHS_MIN_FRAC = 0.55     # (FIL-3: as auto_min_duration_frac_with_code)


def summarize(res):
    b = res["best"]
    if not b:
        return None
    c = b["cand"]
    return {"source": c["source"], "id": c["id"], "url": c["url"],
            "artist": c["artist"], "title": c["title"], "year": c["year"],
            "country": c["country"], "label": c["label"],
            "tracks": len(c["tracks"]), "confidence": b["confidence"],
            "artist_sim": b.get("artist_sim", 0), "title_sim": b.get("title_sim", 0),
            # (what lets a sure album be filed below the organize threshold: plan._files_on_evidence)
            # (BOX-2: one disc of a set, its folder alone: that disc's tracks tag it)
            **({"box_disc": int(c["box_disc"])} if c.get("box_disc") else {}),
            # (TRK-5: the release read one track per work, as your files are: tagged so)
            **({"whole_works": True} if c.get("whole_works") else {}),
            # (BAR-13: the pressing your code names lists too few tracks to tag: those of its full
            # entry of the same album, engine._identified)
            **({"tracks_of": str(c["tracks_of"])} if c.get("tracks_of") else {}),
            "all_lengths": mc.lengths_all_agree(b),
            # (FIL-3: the pick is Discogs's, its lengths typed off the sleeve - most of them agreeing
            # still -, and MusicBrainz's entry of the same pressing written beside it agrees on every
            # track: Soft Machine - Fifth, Sony BMG 82876872902, 5 of 8 on Discogs, 8 of 8 on
            # MusicBrainz. Read only beside your copy's own number, plan._files_on_evidence)
            "twin_lengths": bool(
                c["source"] == "discogs" and res.get("mb_twin") and res.get("mb_twin_lengths")
                and b.get("tracks_ok") and (b.get("dur_frac") or 0) >= TWIN_LENGTHS_MIN_FRAC
                and not b.get("conflict") and not b.get("missing") and not b.get("lacks")),
            "lengths_missing": bool(b.get("lengths_free") and not b.get("conflict") and not b.get("missing")),
            # (BAR-1b: the release's tracks are the files', and at least half the lengths agree)
            # (TOC-1: your disc's TOC is this release's, its title agreeing: proof of the album)
            "toc_proven": bool(b.get("toc_proven")),
            # (ALB-6: the names - "album", "artist" - your copy's proof says are the database's)
            **({"names_proven": list(b["names_proven"])} if b.get("names_proven") else {}),
            # (ALB-7: the album proven so - its album-wide fields replace yours whatever the threshold)
            **({"album_proven": True} if b.get("album_proven") else {}),
            # (FIL-1: your copy's own barcode or catalogue number proves it; the pressing a guess)
            "own_number": bool(b.get("own_number")), "guessed_pick": bool(b.get("guessed_pick")),
            # (TIE-1: chosen by a tie-break alone - the pressing proposed, the album known: engine)
            **({"tie_guess": b["tie_guess"]} if b.get("tie_guess") else {}),
            # (FIL-2: your copy's own barcode or catalogue number on it, every track there, and the
            # release lists no lengths at all to compare)
            "number_proven": bool((mc.barcode_proves(b) or b.get("code") in ("catalogue number",
                                                                              "catalogue number (folder name)"))
                                  and b.get("tracks_ok") and not b.get("conflict") and not b.get("missing")
                                  and not b.get("lacks")                 # (a collaborator dropped: never)
                                  and b.get("dur_frac") is None and not b.get("dur_cov")),
            "most_lengths": bool(b.get("tracks_ok") and (b.get("dur_frac") or 0) >= 0.5 and not b.get("conflict")
                                 and not b.get("missing")),
            # (TAG-3, engine._copy_proves: its catalogue number printed on your copy, a vinyl rip
            # of a vinyl release - lengths never compared)
            "catno_on_copy": bool(b.get("catno_on_copy")),
            # (your copy another version than the release: an instrumental album - engine holds it)
            "copy_version": str(b.get("copy_version") or ""),
            "vinyl_rip": str((b.get("clues") or {}).get("format", "")).startswith("vinyl"),
            "notes": b["notes"], "discogs_id": c.get("discogs_id", ""),
            "discogs_ids": list(c.get("discogs_ids") or ()), "genre": list(c.get("genre") or []),   # (every Discogs release it links: engine._discogs_twin)
            # tracks missing from the folder: each file's track of the release (0-based, in
            # the release's order), the missing ones {disc: [numbers]}, the release's count
            # (TRK-2: or your files are its tracks in another order: each file's track, none missing)
            **({"slots": list(c["slots"]), "missing": {str(d): v for d, v in (b.get("missing") or {}).items()},
                "release_tracks": c.get("full_tracks")} if b.get("missing") or c.get("reordered") else {}),
            # versions of one disc in folders of their own: each its own medium of the release
            # (match_core.version_view), tagged as that medium's tracks - nothing missing
            **({"version_tracks": [list(x) for x in c["version_tracks"]],
                "version_media": {str(d): m for d, m in c["version_media"].items()}}
               if c.get("version_media") and not b.get("missing") else {}),
            "mb_id": res.get("mb_twin") or (c["id"] if c["source"] == "mb" else ""),
            # (Sources "MusicBrainz preferred": Discogs's sure pick of the same pressing)
            **({"discogs_id": res["dg_twin"]} if res.get("dg_twin") and not c.get("discogs_id") else {})}


RELEASE_ID_FIELDS = ("musicbrainz_albumid", "discogs_release_id")


def norm_release_id(field, value) -> str:
    """TAG-3: a release ID as compared: trimmed, case-folded; a Discogs one without its "r" or
    brackets ("[r123]", "r123" -> "123")."""
    v = str(value or "").strip().casefold()
    if field == "discogs_release_id":
        v = v.strip("[]").strip()
        v = v[1:] if v[:1] == "r" and v[1:].isdigit() else v
    return v


def release_facts(cand) -> dict:
    """TAG-3: what tells one release from another (engine._one_release): its barcodes,
    catalogue numbers, format families (cd / vinyl / digital / cassette), and for a MusicBrainz
    release the Discogs releases it links to; with its label, country, year and layout (album
    only's tied pressings). A field the database lacks is empty: no evidence either way."""
    c = cand or {}
    mb = c.get("source") == "mb"
    return {"source": c.get("source") or "", "id": str(c.get("id") or ""),
            "barcodes": sorted({mc.barcode_key(b) for b in c.get("barcodes") or ()} - {""}),
            # (MusicBrainz's "[none]", Discogs's "none": no number at all - no evidence)
            "catnos": sorted({mc.norm_code(x) for x in mc._catnos(c)} - {""}),
            # (as the database writes them: a range "SICP 10151~4" is compared as one, catnos_agree)
            "catnos_raw": [x.strip() for x in str(c.get("catno_shown") or "").split(",")
                           if x.strip() and mc.norm_code(x) not in mc._NO_CATNO],
            "formats": sorted(set(c.get("formats") or ()) - {""}),
            "links": sorted({norm_release_id("discogs_release_id", x) for x in mc.linked_discogs(c)} - {""})
            if mb else [],
            "label": c.get("label") or "", "country": c.get("country") or "", "year": c.get("year"),
            "layout": mc.disc_layout(c),
            # (its matrix / runout codes, whole - their notes in brackets aside: whole_matrices)
            "matrices": whole_matrices(c)}


def whole_matrices(cand) -> list:
    """TAG-3: a release's matrix / runout values as whole keys (folded as matrix_tokens, the
    notes Discogs writes in brackets - "(Side B label)" - left out), the distinctive ones only."""
    out = []
    for kind, value in mc.cand_matrices(cand or {}):
        if kind != "matrix":
            continue
        key = "".join(mc.matrix_tokens(re.sub(r"\([^)]*\)", " ", str(value))))
        if mc._matrix_distinctive(key) and key not in out:
            out.append(key)
    return out


def matrix_on_copy(text, keys) -> list:
    """TAG-3: the whole matrix keys read in your copy's printed text (scans, disc rings,
    booklets - never notes typed by someone): a key from the start of a word to the end of one."""
    if not text or not keys:
        return []
    hay = mc._matrix_hay(str(text))
    return [k for k in keys if mc._matrix_in(hay, k)]


def release_ids_view(final, results, album):
    """TAG-3 (engine._one_release): the pick's facts and its twins (mb_twin / dg_twin), the
    facts of each scored candidate your files' release ID names ("cands": {field: {id: facts}}),
    and which MusicBrainz releases link each Discogs release ("mb_links": {Discogs id: [MB ids]})
    among those scored. Whether two releases are two pressings is decided from these, on
    positive differences only (engine._pressings_differ)."""
    best = (final or {}).get("best")
    if not best:
        return {}
    field_of = {"mb": "musicbrainz_albumid", "discogs": "discogs_release_id"}
    have = {f: {norm_release_id(f, v) for v in ((album or {}).get("file_release_ids") or {}).get(f) or ()}
            for f in RELEASE_ID_FIELDS}
    cands, links = {f: {} for f in RELEASE_ID_FIELDS}, {}
    for res in results:
        for s in (res or {}).get("scored") or ():
            c = s["cand"]
            f = field_of.get(c.get("source"))
            if not f:
                continue
            facts = release_facts(c)
            if norm_release_id(f, c.get("id")) in have[f]:
                cands[f][norm_release_id(f, c.get("id"))] = facts
            for d in facts["links"]:
                links.setdefault(d, set()).add(norm_release_id(f, c.get("id")))
    # every scored release of the other database that is the pick's pressing (match_core.
    # same_pressing): MusicBrainz may list one pressing twice, and the twin written is one of them
    pick = best["cand"]
    twins = {f: set() for f in RELEASE_ID_FIELDS}
    for res in results:
        for s in (res or {}).get("scored") or ():
            c = s["cand"]
            if c.get("source") == "mb" and pick.get("source") == "discogs" and mc.same_pressing(c, pick):
                twins["musicbrainz_albumid"].add(norm_release_id("musicbrainz_albumid", c.get("id")))
            elif c.get("source") == "discogs" and pick.get("source") == "mb" and mc.same_pressing(pick, c):
                twins["discogs_release_id"].add(norm_release_id("discogs_release_id", c.get("id")))
    # the pick's own entries (itself, its twins, the Discogs releases a MusicBrainz pick links):
    # whether one of them carries a matrix read off your copy, and which other scored releases
    # carry the pick's catalogue number too (a number they share proves none of them alone)
    mine = {f: set(v) for f, v in twins.items()}
    mine[field_of.get(pick.get("source"), "discogs_release_id")].add(norm_release_id(
        field_of.get(pick.get("source"), ""), pick.get("id")))
    mine["musicbrainz_albumid"].add(norm_release_id("musicbrainz_albumid", final.get("mb_twin") or ""))
    mine["discogs_release_id"].add(norm_release_id("discogs_release_id", final.get("dg_twin") or ""))
    mine["discogs_release_id"] |= set(release_facts(pick)["links"])
    pf = release_facts(pick)
    printed = str((album or {}).get("printed_text") or "")
    read, others_keys, rivals = [], set(), []
    for res in results:
        for s in (res or {}).get("scored") or ():
            c = s["cand"]
            f = field_of.get(c.get("source"))
            cid = norm_release_id(f or "", c.get("id"))
            if f and cid in mine[f]:
                read += matrix_on_copy(printed, whole_matrices(c))
            elif f:
                cf = release_facts(c)
                others_keys |= set(cf["matrices"])
                if pf["catnos"] and (mc.catnos_agree(pf["catnos_raw"], cf["catnos_raw"])
                                     or mc.catnos_agree(pf["catnos"], cf["catnos"])):
                    rivals.append(f"{c.get('source')}:{c.get('id')}")
    # (a matrix of the pick's, read whole on your copy's print and listed by no other pressing
    # scored - represses sharing stampers list it too)
    matrix = sorted(set(read) - others_keys)
    # what your copy prints (scans, booklets, disc rings, a cue's CATALOG; never typed notes):
    # its catalogue numbers and barcodes, folded (engine._copy_contradicts)
    codes = mc.codes_from_ocr_text(printed, limit=50) if printed.strip() else {"catnos": [], "barcodes": []}
    on_copy = {"catnos": sorted({mc.norm_code(x) for x in codes.get("catnos") or ()} - {""}),
               "barcodes": sorted({mc.barcode_key(x) for x in codes.get("barcodes") or ()} - {""})}
    return {"pick": pf, "twins": {f: sorted(v) for f, v in twins.items() if v},
            "mb_twin": norm_release_id("musicbrainz_albumid", final.get("mb_twin") or ""),
            "dg_twin": norm_release_id("discogs_release_id", final.get("dg_twin") or ""),
            "cands": {f: v for f, v in cands.items() if v},
            "mb_links": {d: sorted(v) for d, v in links.items()},
            "matrix": matrix, "number_rivals": sorted(set(rivals)), "on_copy": on_copy,
            # (the release IDs your files hold, as compared: engine._withdraw_own)
            "held": {f: sorted(v - {""}) for f, v in have.items() if v - {""}},
            # (your copy's print itself, for a number written in a form the code reader misses -
            # "20 21276-9": engine._printed_on_copy; a long OCR is cut, never a short one)
            "printed": printed[:60000]}


def scans_barcode_why(final, album, ocr_txt, results):
    """A barcode your scans show (decoded, or printed and read whole) that no candidate
    carries, while the pick carries none: the scans are of another pressing, perhaps one
    the databases do not list, so a person decides (R3). "" when there is none."""
    cand = ((final or {}).get("best") or {}).get("cand") or {}
    if cand.get("barcodes"):
        return ""                                  # its own barcode differs: score_candidate's conflict
    printed = mc.codes_from_ocr_text(ocr_txt or "", limit=10)["barcodes"]
    # the ripper's notes ("Barcode: X") are no scan: their number is not called one
    typed = {mc.barcode_key(b) for b in album.get("note_barcodes") or ()}
    printed = [b for b in printed if mc.barcode_key(b) not in typed]
    seen = sorted(album.get("ocr_barcodes") or ()) + mc.barcodes_read_whole(ocr_txt or "", printed)
    listed = {mc.barcode_key(b) for res in results for s in (res or {}).get("scored") or ()
              for b in list(s["cand"].get("barcodes") or ()) + list(s["cand"].get("disc_codes") or ())}
    unlisted = {mc.barcode_key(x) for x in album.get("unlisted_barcodes") or ()}
    ignored = ""
    for b in seen:
        if mc.valid_barcode(re.sub(r"\D", "", str(b))) and mc.barcode_key(b) not in listed:
            # BAR-4: one searched and found on no release anywhere is ignored (a sticker); any
            # other barcode of the scans still says another pressing
            if mc.barcode_key(b) in unlisted:
                ignored = ignored or f"scans show barcode {b}, on no release: ignored (BAR-4)"
                continue
            return f"scans show barcode {b}, not on this release"
    return ignored


def notes_barcode_why(final, album):
    """An unofficial pick (R9) whose only barcode agreeing is the one the ripper's notes typed
    ("Barcode: X", perhaps off that bootleg's own page): the notes weigh as the folder name,
    so nothing of your copy says it is yours. "" otherwise."""
    best = (final or {}).get("best") or {}
    cand = best.get("cand") or {}
    if not cand.get("unofficial") or not str(best.get("code") or "").startswith("barcode"):
        return ""
    keys = lambda bs: {mc.barcode_key(b) for b in bs or ()}  # noqa: E731
    mine = keys(album.get("barcodes")) | keys(album.get("ocr_barcodes"))
    typed = keys(album.get("note_barcodes")) - mine
    if keys(cand.get("barcodes")) & mine or not keys(cand.get("barcodes")) & typed:
        return ""
    return ("the release is an unofficial one (a bootleg); only the barcode the ripper's notes "
            "typed says it is yours")


def _total_miscounted(final, album, here, total=0, results=()):
    """The pick lists exactly the tracks here, every length agreeing, and the tags' track
    total is that of the pick's own pressing as written: the writer counted a box's DVD
    chapters or an index track's sub-tracks (Dark Tranquillity 71 for 2 CDs of 21; Intronaut
    12 for 8; Tourniquet 12 for 10), no file is missing. "Its own pressing" is either
    - the release the files' tags name (their IDs, "total_releases", never read in a blind
      run: they are the validation's truth there, and never decide the pick, only whether
      their own total counts), or
    - the other database's entry of the pick's pressing (MusicBrainz's link, the barcode, or
      the catalogue number and country agree) listing exactly that many rows, of which the
      audio tracks are the ones here (_audio_rows): Discogs counts 1998130's DVD chapters
      (71), 1467713's and 15953028's index sub-tracks (12). Rows with lengths beyond the
      pick's are songs the pick's entry may lack: the warning stands."""
    final = final or {}
    best = final.get("best") or {}
    cand = best.get("cand") or {}
    if len(cand.get("tracks") or ()) != here or (best.get("dur_frac") or 0) < 1.0:
        return False
    mb_ids, dg_ids = album.get("total_releases") or (album.get("tag_release_mb"), album.get("tag_release_discogs"))
    mb_ids, dg_ids = set(mb_ids or ()), set(dg_ids or ())
    mine = mb_ids if cand.get("source") == "mb" else dg_ids
    if (len(mine) == 1 and str(cand.get("id")) in mine) or (final.get("mb_twin") and mb_ids == {final["mb_twin"]}):
        return True
    return bool(total) and any(
        c.get("source") != cand.get("source") and (c.get("rows") or len(c.get("tracks") or ())) == total
        and _audio_rows(c) == here and not mc._stated_apart(c, cand)
        and (mc.same_pressing(c, cand) or mc.same_pressing(cand, c))
        for res in results or () for c in (s["cand"] for s in (res or {}).get("scored") or ()))


def _audio_rows(cand):
    """The audio tracks an entry's rows stand for: a video disc's chapters count none, an
    index track's sub-tracks without lengths count as the one track they are on the disc
    (Intronaut - Prehistoricisms: "The Reptilian Brain", 8-I to 8-V). Rows with lengths
    beyond a pick's tracks are songs the folder may lack, so they count each."""
    rows = [t for t in cand.get("tracks") or () if not t.get("video")]
    works = {t["index"] for t in rows if t.get("index") is not None and not t.get("secs")}
    return sum(1 for t in rows if t.get("index") is None or t.get("secs")) + len(works)


def _copy_disagrees(final, album, ocr_txt, results):
    """Reasons an auto pick does not fit your copy, found after scoring: a barcode on your
    scans that no candidate carries (R3), an unofficial pick resting on the notes' barcode
    alone (R3/R9), or fewer tracks here than the tags' own track total (the rest of the
    album is elsewhere, R11)."""
    why = []
    sticker = scans_barcode_why(final, album, ocr_txt, results)
    if sticker.endswith("(BAR-4)") and (final or {}).get("best"):
        # BAR-4: a barcode on your scans that no release anywhere carries (searched on both
        # databases and in the shops) is ignored: told, never a reason to wait
        final["best"]["notes"] = list(final["best"].get("notes") or []) + [sticker]
    elif sticker:
        why.append(sticker)              # (not searched, or a search failed: another pressing, perhaps)
    note = notes_barcode_why(final, album)
    if note:
        why.append(note)
    total, here = album.get("tracktotal") or 0, len(album.get("tracks") or ())
    best = (final or {}).get("best") or {}
    if best.get("missing") and total == len(best["cand"].get("slots") or ()) + sum(
            len(v) for v in best["missing"].values()):
        return why                                     # the missing tracks are known and told
    if total > here and not _total_miscounted(final, album, here, total, results):
        if best and (mc.barcode_proves(best) or best.get("own_number")) and not best.get("missing") \
                and _audio_rows(best["cand"]) == here:
            # BAR-6: your own barcode (or catalogue number) proves the release, and the release
            # holds just your files' audio tracks: the tags' total counted something else (a DVD
            # in the set, another edition) - told, never a reason to wait
            what = "barcode" if mc.barcode_proves(best) else str(best.get("code") or "catalogue number")
            best["notes"] = list(best.get("notes") or []) + [
                f"the files' tags say {total} tracks; the release your {what} names has {here}, as this folder"]
            return why
        why.append(f"the files' tags say the album has {total} tracks; this folder holds {here}")
    return why


CODE_WORDS = {1: "catalogue number", 2: "barcode", 3: "disc ID"}


def catalogue_pick(out, final, ao, scored_all=()) -> bool:
    """REL-2 (owner, 2026-12-06, ARCHITECTURE_V2 1b item 4a): the release is chosen by barcode,
    else by catalogue number, else the original release stands in. Your copy's code (a catalogue
    number, or a barcode or disc ID) is on several pressings of the album and the pick is one of
    them (PRF-4's code tie, AO): the code points to those pressings, so the pick among them is
    written in full - marked "catalogue" (TAGMENDER_PRESSING), Partial "pressing guessed", never
    taken for proof by a later run (TIE-1's guessed path) - with the other carriers in the notes.
    One disc of a box is left to the set rules (SET-0 / DSC-12). True when OUT now writes the
    pick (status "auto", album only dropped)."""
    best = final.get("best")
    summary = out.get("best")
    over = (best or {}).get("over_code")
    if not best or not summary or not (ao or {}).get("code_tie") or (best["cand"].get("box_disc") and not over):
        return False
    rank = mc.copy_proves(best) or (over or {}).get("rank") or 0
    code = CODE_WORDS.get(rank)
    if not code:
        return False
    # (barcode before catalogue number: a candidate your copy backs by a stronger code than the
    # pick's is no tie of the pick's code - the pick is not written; the carriers are those its own
    # code's rank backs, review 2026-12-06)
    ranks = {(str(s["cand"].get("source")), str(s["cand"].get("id"))): mc.copy_proves(s)
             for s in scored_all or () if s.get("tracks_ok")}
    if any(r > rank for r in ranks.values()):
        return False
    pick = mc.pressing_facts(best)
    others = [dict(t, ref=t["id"] if t.get("source") == "mb" else f"discogs:{t['id']}")
              for t in ao.get("tied") or ()
              if (t.get("source"), str(t.get("id"))) != (pick["source"], pick["id"])
              and ranks.get((str(t.get("source")), str(t.get("id"))), rank) == rank]
    n = 1 + len(others)
    by = f"your copy's {code}, on {n} pressings"
    if over:
        # TAG-6: your files' own release, the code on the others
        code = "your files' release ID"
        by = f"your files' own release, your copy's {CODE_WORDS.get(rank)} on {len(others)} other pressings"
    summary["tie_guess"] = {"by": by, "pick": pick, "others": others}
    summary["pressing_catalogue"] = {"code": code, "pick": pick, "others": others, **({"kept": True} if over else {})}
    out["status"] = "auto"
    out.pop("album_only", None)
    out["why"] = [f"release by {code} ({pick['ref']}): {by}; written in full, marked catalogue (REL-2)"] + \
        [w for w in out.get("why") or [] if "the album's tags only (PRF-1)" not in str(w)]
    return True


def discogs_beside(out, final, dg_res, rank, catalogue=False) -> None:
    """DGL-1: a MusicBrainz pick written at REL-2's proven or catalogue tier (RANK, CATALOGUE: a
    pick among a code's carriers) takes only the Discogs release mc.discogs_beside allows - its one
    link scored clean, or one your copy's code proves as strongly - as "discogs_id" (and the only
    one engine._discogs_twin may try, "discogs_ids"); none otherwise, whatever combine paired it
    with (dg_twin) or MusicBrainz links. A Discogs pick is left as it is."""
    best, summary = final.get("best"), out.get("best")
    if not best or not summary or best["cand"].get("source") != "mb":
        return
    dgid = mc.discogs_beside(best, (dg_res or {}).get("scored") or (), rank, catalogue=catalogue)
    summary["discogs_id"], summary["discogs_ids"] = dgid, [dgid] if dgid else []


def pressing_proof(final, mb_res, dg_res) -> tuple:
    """PRF-1: (mc.pressing_proven's rank for FINAL's pick - its twin on the other database
    counting -, every candidate of both databases)."""
    best = final["best"]
    res_of = {"mb": mb_res, "discogs": dg_res}
    src = best["cand"]["source"]
    own = list((res_of.get(src) or {}).get("scored") or ())
    other = list((res_of.get("discogs" if src == "mb" else "mb") or {}).get("scored") or ())
    twin_id = (final.get("dg_twin") or best["cand"].get("discogs_id")) if src == "mb" else final.get("mb_twin")
    twin = next((s for s in other if twin_id and str(s["cand"]["id"]) == str(twin_id)), None)
    return mc.pressing_proven(best, own, (twin, other)), own + other


def own_barcodes_of(album, final) -> set:
    """DSC-12a's "the files say the box": the barcodes your folder name and album title give
    (BAR-14 / BAR-19), and - BAR-20 - the barcodes of the pick your copy's own barcode proves
    (its tags as ripped, or its scans: a box's art printing each disc's code), so a disc of a box
    your copy proves is never swapped for a one-disc release of its album by lengths alone
    (Miles Davis - Collectors' Items [Remastered Prestige]: the All Miles box's disc codes on the
    scans, a 1973 Japanese LP taken instead)."""
    out = set(album.get("folder_barcodes") or ())
    best = (final or {}).get("best") or {}
    if best and mc.barcode_proves(best) and not best.get("conflict"):
        out |= set(best["cand"].get("barcodes") or ())
    return out


def copy_barcode(album) -> str:
    """PRF-1 (D): your copy's own barcode, written whether its pressing is proven or not: decoded
    off your scans, named by your folder (BAR-14), or in your files' tags as ripped or bought (a
    shop's UPC) - never one another tagger wrote, typed in notes, or read on no release (a
    sticker). "" when there is none, or several."""
    tagger = bool(album.get("tags_by_tagger") or album.get("tag_values_by_tagger"))
    sticker = {mc.barcode_key(b) for b in album.get("unlisted_barcodes") or ()}
    codes = [b for b in list(album.get("ocr_barcodes") or ()) + list(album.get("folder_barcodes") or ())
             + ([] if tagger else sorted(album.get("tag_barcodes") or ()))
             if mc.barcode_key(b) and mc.barcode_key(b) not in sticker]
    keys = {mc.barcode_key(b) for b in codes}
    return codes[0] if len(keys) == 1 else ""


def album_only_twin(final, mb_res, ao, album, cfg, tie=None):
    """ALB-5 (decided 2026-11-20): FINAL is Discogs's pick of an album whose pressings tie (AO, its
    album-only answer) and MusicBrainz's own answer is album-only too - its pick as sure as an
    automatic one, its only doubt pressings of the same album - for the same album: the same title,
    the same number of tracks, the artist agreeing (and, where the databases link them, one
    release group and master). Then {"mb_id": MusicBrainz's pick, "tied": its tied pressings}: the
    album's own fields are MusicBrainz's as well as Discogs's (Agalloch - Ashes Against the Grain,
    a declipped mix: six Discogs pressings and six MusicBrainz ones tie, and none of MusicBrainz's
    album, artist or recording IDs was written). None otherwise. TIE: tie_source(album, mb_res),
    when the caller has it."""
    best = (final or {}).get("best") or {}
    mb_best = (mb_res or {}).get("best") or {}
    if (best.get("cand") or {}).get("source") != "discogs" or not mb_best or \
            (mb_best.get("cand") or {}).get("source") != "mb" or (mb_res or {}).get("status") == "auto":
        return None
    mine = mc.album_only(mb_res, cfg, tie_source(album, mb_res) if tie is None else tie)
    if not mine or mine.get("media") or mine.get("no_lengths"):
        return None
    c, d = mb_best["cand"], best["cand"]
    if len(c.get("tracks") or ()) != len(d.get("tracks") or ()) or \
            mc.title_sim(c.get("title") or "", d.get("title") or "") < 0.85 or \
            mb_best.get("artist_sim", 0) < cfg["auto_min_artist"]:
        return None
    master, linked = str(d.get("master_id") or ""), str(c.get("discogs_master") or "")
    if master and linked and master != linked:
        return None                                      # (the databases link another album)
    return {"mb_id": str(c["id"]), "tied": [t for t in mine["tied"] if t.get("source") == "mb"]}


def scan_coverage(album, out):
    """SCN-1, for the plan: what was read of the folder's images - found, copies, unique, read,
    left out by the cap, unreadable, the cap - whether that is all of them, and what an
    investigation read again. None when no inventory was taken."""
    inv = album.get("scan_inventory")
    if not inv:
        return None
    cov = {k: inv.get(k, 0) for k in ("found", "duplicates", "unique", "read", "left_out", "unreadable", "cap")}
    cov["complete"] = bool(album.get("scans_complete"))
    if ((out or {}).get("investigated") or {}).get("scans"):
        cov["investigation"] = dict(out["investigated"]["scans"])
    return cov


def found_via(best, album):
    """How BEST was found, when not by the plain search: "disc_id" (the disc ID / TOC),
    "link" (the files' shop or source link), "scan_search" (numbers read on the scans,
    searched), "barcode_lookup" (a shop's barcode lookup), "fingerprint" (AcoustID), "mb_link"
    (a Discogs release a MusicBrainz candidate links); ""
    otherwise. Reporting only."""
    if not best:
        return ""
    clues = best.get("clues") or {}
    if "disc TOC" in clues:
        return "disc_id"
    if "source link" in clues:
        return "link"
    cand = best.get("cand") or {}
    return (album.get("found_via") or {}).get(f"{cand.get('source')}:{cand.get('id')}", "")


def barcode_source_note(album):
    """Words saying the barcode came from a UPC / EAN / ASIN tag, not BARCODE ("" when not)."""
    if not album.get("barcode_sources"):
        return ""
    return f"barcode read from the {' / '.join(album['barcode_sources'])} tag, not BARCODE"


def release_choices(results):
    """Every release scored, as a person would be offered it (engine.candidates_of): "against_folder"
    when the folder name rules it out, by the test that keeps it from being picked (match_core.classify).
    Beside "alts", which says what came close whatever it is: rivals are weighed on that."""
    out = []
    for res in results:
        for s in (res or {}).get("scored") or ():
            c = s["cand"]
            year = f" ({c['year']})" if c.get("year") else ""
            out.append({"source": c["source"], "id": str(c["id"]), "score": s["confidence"],
                        "title": f"{c['artist']} - {c['title']}{year}", "details": mc.release_details(c),
                        "against_folder": any(str(x).startswith(mc.COPY_SAYS)
                                              for x in s.get("clues_against") or ())})
    return out


def note_barcode_sources(out, album):
    """Say where the barcode came from without making it a doubt: a shop's UPC is weighed like
    Picard's BARCODE but is often the download's code. The words go with the evidence and the
    notes, never into `why`, which is read as the reason an album is not identified."""
    words = barcode_source_note(album)
    if not words:
        return
    out["barcode_sources"] = list(album["barcode_sources"])
    if out.get("best"):
        out["best"] = dict(out["best"], notes=list(out["best"].get("notes") or []) + [words])


# --- The verdict -------------------------------------------------------------------------

def settle(final, album, cfg, results, ocr_txt="", tie=None):
    """FINAL as the verdict starts from: the sure pick combine set aside when album known is not
    possible after all (_sure_if_no_album_only), then R9 - an unofficial pick your copy proves (its
    own number printed, the disc ID, a link) is yours, decided against both databases' candidates,
    an official one keeps winning. RESULTS: (mb_res, dg_res). TIE: tie_source(album, FINAL).
    (match_albums settles before the optional AI step, which may only add clues to an unsure album.)"""
    final = _sure_if_no_album_only(final, album, cfg, tie)
    final = mc.unofficial_settled(final, results, album, cfg, ocr_txt)
    return files_release_over_shared_code(final, results, cfg)


def files_release_over_shared_code(final, results, cfg):
    """TAG-6 (2026-12-08, open to the owner; ARCHITECTURE_V2 1b item 4a): the sure pick rests on a
    code of your copy (its disc ID, barcode or catalogue number) that several pressings carry - so
    it proves none of them, and the pick among them is only REL-2's catalogue tier - while your
    files' own release ID (any tagger's) names another release of the album whose disc is your
    files: every track there, title for title, any length it lists agreeing, the artist and title
    yours, nothing of your copy against it (Radiohead - I Might Be Wrong, disc 6 of the 2007 box
    Discogs 2412294, its disc ID on five standalone pressings). Your files' release is kept,
    written at the same catalogue tier with the code's carriers in the notes, rather than replaced
    by one carrier the shared code does not single out. A code on one pressing alone (proof) is
    never overridden; nor is an unofficial release kept so (R9). Review 2026-12-08: the code must be
    unknown on the files' release, never different - a disc ID: a Discogs entry (Discogs lists none),
    or a MusicBrainz release known to list no disc ID for that medium ("discid_less", looked up by
    match_albums.tagged_discid_less; a failed look-up keeps nothing); a catalogue number: none of its
    own numbers is another than your copy's (own_catno_absent, folder_catno_absent); a barcode: one it
    lists that differs is a conflict already. Nor is the pick's own twin on the other database kept
    in its place (the same pressing, its MusicBrainz IDs lost). A box's disc with no title of its own
    stands by every track title in order (BOX-5), never by the album's title. FINAL otherwise."""
    best = (final or {}).get("best")
    if not best or final.get("status") != "auto" or best.get("over_code"):
        return final
    rank = mc.copy_proves(best)
    if not rank:
        return final
    mb_res, dg_res = (tuple(results or ()) + (None, None))[:2]
    proven, scored_all = pressing_proof(final, mb_res, dg_res)
    if proven:
        return final
    n = len(best["cand"].get("tracks") or ())
    twins = {str(x) for x in (final.get("mb_twin"), final.get("dg_twin"), best["cand"].get("discogs_id"))
             if x} | {str(x) for x in best["cand"].get("discogs_ids") or ()}

    def unknown_here(s):
        """The code is unknown on S, not another (review 2026-12-08)."""
        if rank >= 3:
            if s["cand"].get("source") != "discogs":
                return bool(s.get("discid_less"))
            # (a Discogs entry: as its MusicBrainz release has it - every one scored linking it known
            # to list no disc ID there, looked up by match_albums.tagged_discid_less; review of 24d7226)
            return all(t.get("discid_less") for t in scored_all if t["cand"].get("source") == "mb"
                       and str(s["cand"].get("id")) in mc.linked_discogs(t["cand"]))
        if rank == 1:
            return not (s.get("own_catno_absent") or s.get("folder_catno_absent"))
        return True                                   # (a barcode that differs: a conflict already)

    def titled(s):
        if (s.get("title_sim") or 0) >= cfg["auto_min_title"] and not s["cand"].get("box_untitled"):
            return True
        return bool(s["cand"].get("box_untitled") and n >= 3)      # (BOX-5: every track title, below)
    mine = [s for s in scored_all if s.get("tagged") and s is not best
            and str(s["cand"].get("id")) != str(best["cand"].get("id")) and str(s["cand"].get("id")) not in twins
            and s.get("tracks_ok") and len(s["cand"].get("tracks") or ()) == n
            and s.get("titles_agree") == n and not s["cand"].get("unofficial")
            and not (s.get("conflict") or s.get("clues_against") or s.get("code_against") or s.get("copy_version"))
            and (s.get("dur_frac") is None or s["dur_frac"] >= cfg["auto_min_duration_frac"])
            and (s.get("artist_sim") or 0) >= cfg["auto_min_artist"] and titled(s) and unknown_here(s)]
    if len({(s["cand"]["source"], str(s["cand"]["id"])) for s in mine}) != 1:
        return final
    kept = dict(mine[0], over_code={"rank": rank}, notes=list(mine[0].get("notes") or []) + [
        f"your files' own release, kept: your copy's {CODE_WORDS.get(rank, 'code')} is on several "
        "pressings and proves none of them (TAG-6)"]
        + (["its disc has no title of its own: matched by every track title in order (BOX-5)"]
           if mine[0]["cand"].get("box_untitled") else []))
    out = dict(final, best=kept)
    for k in ("mb_twin", "mb_twin_lengths", "dg_twin"):
        out.pop(k, None)                 # (the carrier's twin is no twin of your files' release)
    return out


def verdict(final, album, ocr_txt, results, *, source_notes=(), clue_notes=(), row_status=None) -> dict:
    """The status FINAL's pick leaves the album in, before album-only answers: {"status", "why",
    "lost_hold"}. An automatic pick your copy disagrees with goes to review (_copy_disagrees: R3,
    R9, R11); no match while a database failed is an error (retried, never filed); a pick whose
    disc ID or link lookups MusicBrainz could not answer, nothing else proving it, is held (OUT-1:
    "lost_hold" says why); an album partly tagged already is reviewed (ROW_STATUS "partial").
    Mutates FINAL's pick's notes as _copy_disagrees always has (BAR-4, BAR-6). The caller that acts
    on the status by I/O (learning the scan order, the AcoustID check) computes it here once and
    passes it to decide as facts["verdict"]."""
    status = final["status"]
    why = list(final["why"]) + list(source_notes) + list(clue_notes)
    disagrees = _copy_disagrees(final, album, ocr_txt, results) if status == "auto" else []
    if disagrees:
        status = "review"
        why += disagrees
    if source_notes and status == "nomatch":
        status = "error"      # not a real "no match": must be retried, not filed
    # (a disc lookup that failed as a whole, "disc lookup", lost the MusicBrainz disc ID too)
    lost = [what for what in MB_CLUES + ("disc lookup",) if what in (album.get("clue_failures") or {})
            and (what != "musicbrainz disc ID" or album.get("tocs"))]
    lost_hold = ""
    if status == "auto" and lost and not hard_proof(final.get("best")):
        # MusicBrainz could not be asked for your copy's disc ID (or its links/ISRCs), which
        # may have pointed at another pressing, and nothing else proves this one: never filed
        # on the weaker clues - the album's tags only (OUT-1, below), else retried once
        # MusicBrainz answers
        lost_hold = (f"{' and '.join(lost).replace('musicbrainz', 'MusicBrainz')} failed and nothing "
                     "else proves this pressing (exact disc ID, the files' shop link, barcode)")
    if row_status == "partial" and status == "auto":
        status = "review"
        why.append("album is partially tagged already")
    return {"status": status, "why": why, "lost_hold": lost_hold}


def decide(album, mb_res, dg_res, cfg, ocr_txt="", *, facts) -> dict:
    """The album's answer (match_albums' "out"): ALBUM as read (and searched), MB_RES and DG_RES the
    two databases' scored results, CFG the matcher's settings, OCR_TXT the text read off the copy.
    FACTS, what the caller established (by I/O, or before the AI step):
      final         the combined pick (match_albums._combine of MB_RES and DG_RES) - required
      settled       True: FINAL is settled already (settle; match_albums does, before AI)
      out           the answer so far (path, folder, tags read, notes of the searches): continued
      source_notes, clue_notes   a database's or a clue host's failures (notes; an error, not a no match)
      row_status    the audit row's "Status" ("partial": partly tagged already)
      verdict       verdict()'s answer, when the caller computed it (it acted on the status)
      tie, tie_mb   tie_source(album, final) and tie_source(album, mb_res) (computed here when absent)
      scans_report  match_albums.scans_report of the pick (None: no scans, or OCR off)
      use_ocr       OCR ran (the scans' coverage is told)
      acoustid      the AcoustID check of a sure pick: {"acoustid_notes"?, "acoustid_checked"}, or None
      version, checked   the result's version stamp and time
      unproven_exact     the test hook TAGMENDER_TESTS_UNPROVEN_EXACT (no PRF-1 on a pick)
      summarize     the summary function (match_albums passes its own name: a test's patch holds)
    Returns OUT continued (a new dict); FINAL's pick's notes are amended as always (verdict)."""
    final = facts["final"]
    results = (mb_res, dg_res)
    if not facts.get("settled"):
        final = settle(final, album, cfg, results, ocr_txt, facts.get("tie_settle"))
    out = dict(facts.get("out") or {})
    v = facts.get("verdict") or verdict(final, album, ocr_txt, results, source_notes=facts.get("source_notes") or (),
                                        clue_notes=facts.get("clue_notes") or (), row_status=facts.get("row_status"))
    status, why, lost_hold = v["status"], v["why"], v["lost_hold"]
    summ = facts.get("summarize") or summarize
    tie = facts["tie"] if "tie" in facts else tie_source(album, final)
    tie_mb = facts["tie_mb"] if "tie_mb" in facts else tie_source(album, mb_res)
    if album.get("foreign_logs"):
        out["foreign_logs"] = album["foreign_logs"]
    if album.get("media_hint_from") not in (None, "", "folder name"):
        out["media_hint"] = f"{album['media_hint']} ({album['media_hint_from']})"
    alts = []
    for res in (mb_res, dg_res):
        if res and res.get("scored"):
            for s in sorted(res["scored"], key=lambda s: -s["confidence"])[:3]:
                c = s["cand"]
                alts.append(f"{c['source']}:{c['id']} {s['confidence']} {c['artist']} - {c['title']} ({c['year']})")
    # every candidate scored, not only the three each "alts" shows: a Partial album
    # (engine._partial) must see each one that fits about as well, not guess at a fourth
    pool = []
    for res in (mb_res, dg_res):
        for s in sorted((res or {}).get("scored") or [], key=lambda s: -s["confidence"]):
            e = f"{s['cand']['source']}:{s['cand']['id']} {s['confidence']}"
            if e not in pool:
                pool.append(e)
    # each database's own sure pick (engine.follow_source: whether the other database's
    # release ID in your files is contradicted, or only not confirmed)
    sure_picks = {name: str(res["best"]["cand"]["id"]) for name, res in (("mb", mb_res), ("discogs", dg_res))
                  if res and res.get("status") == "auto" and res.get("best")}
    # ORG-1: the Discogs releases scored, with whether their tracks fit your files and their artist
    # is yours (engine._album_wide_discogs pools an unproven album's tags from those of its master)
    out["discogs_scored"] = [{"id": str(s["cand"]["id"]), "confidence": s.get("confidence"),
                              "tracks_ok": bool(s.get("tracks_ok")), "artist_sim": s.get("artist_sim"),
                              "title_sim": s.get("title_sim"), "title": s["cand"].get("title"),
                              # ORG-2: it carries your copy's code (catalogue number, barcode), nothing against it
                              "carries": mc.carries_copy_code(s) and not (s.get("clues_against") or s.get("conflict")),
                              # PRF-5 (the plugin's album_pick): your copy proves it / something of it is against it
                              "proven": bool(mc.copy_proves(s)),
                              "against": bool(s.get("clues_against") or s.get("conflict"))}
                             for s in sorted((dg_res or {}).get("scored") or [], key=lambda s: -s["confidence"])]
    # MBW-1: the MusicBrainz releases scored, the same way (and each one's title: LIV-2, engine._live_show) (engine._album_mb_pick: an unproven album
    # Discogs found takes the album's MusicBrainz tags - release group, artists, recordings - from them)
    out["mb_scored"] = [{"id": str(s["cand"]["id"]), "confidence": s.get("confidence"),
                         "tracks_ok": bool(s.get("tracks_ok")), "artist_sim": s.get("artist_sim"),
                         "title_sim": s.get("title_sim"), "title": s["cand"].get("title"),
                         "n_tracks": len(s["cand"].get("tracks") or ())}
                        for s in sorted((mb_res or {}).get("scored") or [], key=lambda s: -s["confidence"])]
    out.update(status=status, why=why, best=summ(final), alts=alts, pool=pool, choices=release_choices((mb_res, dg_res)),
               sure_picks=sure_picks, release_ids=release_ids_view(final, (mb_res, dg_res), album),
               # TAG-1: TagMender's own earlier pick whose deciding clue your copy no longer shows
               own_disproved=next((str(s["own_disproved"]) for res in (mb_res, dg_res)
                                   for s in (res or {}).get("scored") or () if s.get("own_disproved")), ""),
               margin=final.get("margin"), version=facts.get("version"), checked=facts.get("checked"))
    # VIN-10 / ED-5: what the copy itself is made from, by its own evidence (a vinyl rip: named so
    # and never "[HD]", its pressing proven or not)
    out["copy_media"] = "vinyl" if mc.record_copy(album) == "vinyl" else ""      # (never a CD rip of a "CD + LP" set)
    out["own_barcodes"] = sorted(own_barcodes_of(album, final))                  # (BAR-14 / BAR-19: DSC-12a's)
    note_barcode_sources(out, album)
    note_gnudb(out, album, final)
    # (reporting only: what the scans showed about the pick, and how it was found)
    if final.get("best"):
        report = facts.get("scans_report")
        if report:
            out["scans"] = report
            cov = scan_coverage(album, out) if facts.get("use_ocr") else None
            if cov:
                report["coverage"] = cov
        out["via"] = found_via(final["best"], album)
    if facts.get("acoustid") is not None:
        out.update(facts["acoustid"])
    if status != "auto":
        ao = mc.album_only(final, cfg, tie)
        if ao:
            named = mc.edition_named_another(final, album, cfg)       # EDN-2
            if named:
                ao["edition"], ao["pick_year"] = named["edition"], named["pick_year"]
        else:
            # EDN-2: one pressing, another label's
            ao = mc.edition_named_another(final, album, cfg, tie)
        if not ao:
            # R9: an unofficial release nothing of your copy proves: the album, not the pressing
            ao = mc.unofficial_album_only(final, cfg, tie, (mb_res, dg_res))
        if ao:
            out["album_only"] = ao              # the album is certain, its pressing is not
            twin = album_only_twin(final, mb_res, ao, album, cfg, tie_mb)
            if twin and out.get("best") and not out["best"].get("mb_id"):
                # ALB-5: MusicBrainz knows the album too, its own pressings tied: its release
                # comes along for the album's own fields (release group, artist, work and
                # recording IDs), every tied pressing of both databases deciding the rest
                out["best"]["mb_id"] = twin["mb_id"]
                ao["tied"] = list(ao.get("tied") or []) + twin["tied"]
    else:
        # (sure of a pressing your scans contradict; EDN-2: or of one on another label and year
        # than the edition your folder name or SACD rip log names)
        ao = mc.scans_name_another(final, out.get("scans")) or \
            mc.edition_named_another(final, album, cfg, tie)
        if not ao and final.get("best") and lost_hold:
            # OUT-1 (decided 2026-12-04 by the user): the album is as sure as an automatic pick;
            # only the pressing MusicBrainz's disc ID might have named is unchecked - the album's
            # tags, no pressing's, with a note; looked up again soon (watcher: an outage's album)
            ao = mc.unproven_album_only(final, list(final.get("scored") or [final["best"]]), cfg, tie)
            if ao:
                out["why"] = [lost_hold + ": the album's tags only, looked up again later (OUT-1)"] + \
                    list(out.get("why") or [])
                twin = album_only_twin(final, mb_res, ao, album, cfg, tie_mb)
                if twin and out.get("best") and not out["best"].get("mb_id"):
                    out["best"]["mb_id"] = twin["mb_id"]
            else:
                out["status"] = "error"
                out["why"] = list(out.get("why") or []) + [lost_hold + ": tried again later"]
        elif not ao and final.get("best") and not facts.get("unproven_exact"):
            # (TAGMENDER_TESTS_UNPROVEN_EXACT: a test hook only - the test files written before PRF-1
            # whose fixtures carry no evidence of a copy, testing other rules on a pick, set it)
            # PRF-1: a pressing's tags only when your copy proves it (its disc ID, its barcode or
            # catalogue number, its shop's tags); the matcher's confidence alone, a tie-break, a
            # database's link or the format are no proof - the album is tagged as unproven (ORG-1)
            rank, scored_all = pressing_proof(final, mb_res, dg_res)
            out["proof"] = rank
            if rank:
                out["proof_facts"] = mc.pressing_facts(final["best"])     # (REL-2: the notes of a catalogue pick)
                discogs_beside(out, final, dg_res, rank)
            if not rank:
                ao = mc.unproven_album_only(final, scored_all, cfg, tie)
                if ao:
                    out["why"] = ["nothing of your copy proves the pressing (its disc ID, barcode, catalogue "
                                  "number or shop tags): the album's tags only (PRF-1)"] + list(out.get("why") or [])
                    twin = album_only_twin(final, mb_res, ao, album, cfg, tie_mb)
                    if twin and out.get("best") and not out["best"].get("mb_id"):
                        out["best"]["mb_id"] = twin["mb_id"]
                    if catalogue_pick(out, final, ao, scored_all):
                        discogs_beside(out, final, dg_res, 1, catalogue=True)
                        ao = None
        if ao and ao.get("unproven"):
            # (PRF-1: the album is as sure as before - "auto" for the matcher's lists -, only its
            # pressing is not proven: the engine tags it as album only)
            out["album_only"] = ao
        elif ao:
            out["album_only"], out["status"] = ao, "review"
    out["copy_barcode"] = copy_barcode(album)                           # PRF-1 (D)
    if out.get("album_only") is not None:
        out["album_only"]["copy_barcode"] = out["copy_barcode"]
    return out
