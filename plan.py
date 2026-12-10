"""plan.py - what TagMender is about to do, decided before anything is touched.

build(proposals, profile) turns identified (or unresolved) albums into a Plan: for every
file the tags before and after (added / changed / kept / removed / locked), the source
and destination path, the companion files that go along, artwork, the evidence and
confidence behind it, conflicts, and the albums the rules exclude (labelled Ignored or
Skipped, never Unresolved). The same Plan is shown by `tagmender plan`, the GUI, and
written as JSON with --output; `tagmender apply PLAN` executes exactly that plan.

Planning reads files and providers but never changes the music.

What decides what:
  - the profile's rules (exclusions) first, and again with the identified release;
  - field policy per field: preserve | fill_missing | replace | remove | lock;
    an existing value is only replaced at >= thresholds.replace_min_confidence;
  - files are renamed, copied or moved only at >= thresholds.organize_min_confidence;
    below it a move/copy profile tags in place (move) or does nothing (copy), and says so;
  - unresolved albums: unresolved.action = leave | mark (TAGMENDER=Unresolved and the
    reason codes) | move (to unresolved.move_to);
  - Partial albums (identification tier "partial": the album established, no release proven)
    are tagged in place with release-independent fields and TAGMENDER=Partial + the reason;
    never renamed, moved or copied;
  - album-only albums (tier "album_only": the album known, its pressing tied) get the album's
    fields and TAGMENDER=Partial too, with "ambiguous_release: album known, pressing not
    established ..." (never Resolved: no release is proven); organised as an exact album is;
  - a value equal to what the file has is not written again (repeat runs rewrite nothing).
"""
from __future__ import annotations

import copy
import glob
import hashlib
import json
import os
import re
import shlex
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

import classical
import exclusions as ex
import filenames as fnm
import naming
import payload
import reasons
import tagio
import tidy

PLAN_VERSION = 1
AUDIO_EXT = ex.AUDIO_EXT
# an album folder holding any of these has its cover already (as CoverUp's writer sees it)
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff", ".bmp", ".jfif")
CUE_LIKE = {".cue", ".m3u", ".m3u8"}
EMBEDDABLE = {".flac", ".mp3", ".m4a", ".mp4", ".aiff", ".aif", ".wav", ".ogg", ".oga", ".opus"}



# ED-6: the version marks that only say "remastered" or "reissued" (a year-named "2009 Remaster"
# or "Remix 2024" says more and stays)
_GENERIC_VERSION_MARK = re.compile(r"\s*[\(\[](?:digitally\s+)?(?:remastered|remaster|reissue|reissued)"
                                   r"(?:\s+edition|\s+version)?[\)\]]\s*$", re.I)

def _shop_page(values):
    """A TAGMENDER_SOURCE that is a web shop's or encyclopedia's page (Deezer, iTunes,
    Bandcamp, Wikipedia...), not a database's (Discogs, MusicBrainz) release page."""
    url = str((values or [""])[0] or "").casefold()
    if not url.startswith(("http://", "https://")):
        return False
    host = url.split("/")[2] if url.count("/") >= 2 else ""
    return not any(host == d or host.endswith("." + d) for d in ("discogs.com", "musicbrainz.org"))


def _junk_country(before) -> bool:
    """CTY-1: the files' release country is no country - neither a code nor a country's name -
    but a word they also carry as their label, comment or encoder: a rip group's mark copied into
    every field it fitted ("PMEDIA" as country, label and comment)."""
    import match_core
    vals = [str(v).strip() for v in before.get("releasecountry") or [] if str(v).strip()]
    if not vals or any(match_core.country_code(v) or re.fullmatch(r"[A-Za-z]{2}", v) for v in vals):
        return False
    # (a mark is one word in capitals, as rip groups write theirs: a country's name a short table
    # does not know - "Bulgaria", "Yugoslavia" - is never one, whatever else the files say)
    if not all(re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{2,}", v) for v in vals):
        return False
    marks = {str(v).strip().casefold() for k in ("label", "comment", "encodedby", "encoder", "organization")
             for v in before.get(k) or [] if str(v).strip()}
    return all(v.casefold() in marks for v in vals)


@dataclass
class Proposal:
    """One album (or single file) as identification left it."""
    source_dir: str
    files: list                         # paths, in track order
    targets: list = field(default_factory=list)   # per file: {field: [values]} (empty when unresolved)
    status: str = "identified"          # identified | unresolved
    # how far identification got: exact (the release is proven) | album_only (the album, its
    # pressing tied) | recording (a single file's recording) | partial (the album established,
    # no release proven: release-independent fields only, TAGMENDER=Partial) | unresolved
    tier: str = ""
    provider: str = ""                  # musicbrainz | discogs | web | ...
    release_id: str = ""
    url: str = ""
    confidence: float = 0.0             # the matcher's score (0-100); a heuristic, not a probability
    margin: float | None = None
    why: list = field(default_factory=list)          # reasons it is not more certain
    evidence: list = field(default_factory=list)     # what agreed
    reason: str = ""                    # unresolved: in words
    reason_codes: list = field(default_factory=list)
    provenance: dict = field(default_factory=dict)   # field -> provider
    provider_errors: dict = field(default_factory=dict)   # provider -> error (recorded, not fatal)
    release: dict = field(default_factory=dict)      # identified album/albumartist/genre, for rules
    artwork: dict | None = None         # {"front": staged file, "source": ..., "width": .., "height": ..}
    sidecars: dict = field(default_factory=dict)     # audio file -> text of a new .lrc next to it
    notes: list = field(default_factory=list)        # for the album's plan notes (e.g. which files are which)
    artist_photo: dict | None = None    # {"image": staged file, "source", "artist"} (Enthusiast and up)
    # the releases the matcher scored best, for the run report's suggestions (engine.candidates_of):
    # [{"source", "id", "url", "ref", "score", "title", "lengths"}]
    candidates: list = field(default_factory=list)
    # (engine.scans_of; only "printed" is acted on: _files_on_evidence): what the album's scans showed about the chosen
    # release, {"state": proven|agrees|differs|unread, "found": [kinds], "against": [kinds]}
    # (None: no scans, or OCR did not run), and how the release was found: "" (plain search),
    # disc_id, link, scan_search, barcode_lookup or fingerprint (None: not known)
    scans: dict | None = None
    via: str | None = None
    # what lets an album be filed below organize_min_confidence (_files_on_evidence):
    # all_lengths: the release holds the files' tracks and every length agrees (exact tier);
    # no_lengths_tie: artist, title and tracks match, only entries of this album tie, and they
    # list no lengths to score (album_only tier)
    all_lengths: bool = False
    twin_lengths: bool = False          # FIL-3: a Discogs pick's MusicBrainz twin agrees on every length
    lengths_missing: bool = False       # exact tier, and the release lists no track lengths to compare
    most_lengths: bool = False          # BAR-1b: the files are the release's tracks, half their lengths agree at least
    toc_proven: bool = False            # TOC-1: your disc's TOC is this release's (exact disc ID), its title agreeing
    # ALB-6: the names ("album", "artist") the proof of the album says are the database's
    # (match_core.classify): written whatever the replace threshold (diff_tags)
    names_proven: list = field(default_factory=list)
    # ALB-7: the album proven as ALB-6 proves its names: the album-wide fields TagMender writes
    # (genre, dates, credits and performers) replace yours whatever the replace threshold
    album_proven: bool = False
    own_number: bool = False            # FIL-1: your copy's own barcode or catalogue number proves the release
    number_proven: bool = False         # FIL-2: ... on it, every track there, and it lists no lengths
    guessed_pick: bool = False          # FIL-1: the pressing was picked by country order / original date (a guess)
    # TIE-1: the pressing a tie-break proposed (engine.suggestion_of), the album tagged as album
    # known: {"source", "id", "url", "ref", "label", "country", "formats", "year", "by", "why",
    # "others": [...]}; {} when none
    suggested: dict = field(default_factory=dict)
    # TIE-1 (2026-11-20): the pressing a tie-break picked and the plan writes in full, marked
    # Partial "pressing guessed" (same keys as suggested); {} when the pressing is proven
    guessed: dict = field(default_factory=dict)
    # REL-2 (owner, 2026-12-06, ARCHITECTURE_V2 1b item 4a): how the release written was chosen -
    # "proven" (your copy's barcode, disc ID, matrix or shop tags), "catalogue" (your copy's
    # catalogue number, or a code several pressings carry: one of them written), "original" (no
    # code points to a pressing: the original release stands in) - and the notes of that decision;
    # "inferred" only read back from files PRS-1 wrote before its withdrawal; "" when not decided
    # here (pressing_tier_of)
    pressing_tier: str = ""
    pressing_notes: str = ""
    # VIN-10: "vinyl" when the copy's own evidence says it is a vinyl rip (match_albums
    # _media_hint: its folder name, rip notes, source tag, sides), whatever release is written
    copy_media: str = ""
    # BAR-14 / BAR-19: the barcodes your folder name and album title give, as the matcher read them
    # (the title before TagMender's job, the folder's first name: REP-1) - for DSC-12a
    own_barcodes: list = field(default_factory=list)
    # TAG-3: the release ID fields your files hold for another release, which your copy proves
    # this one over (engine._one_release): the plan writes the release at the replace threshold
    release_proven_over: list = field(default_factory=list)
    # TAG-3 / REP-1: {file: {field: value before TagMender's job}} an album found album only
    # takes back (engine._restore_own): the pressing fields TagMender's earlier job wrote
    restore: dict = field(default_factory=dict)
    # REP-2 (engine.credits_read): whose credits were read whole and placed per track; empty -
    # an older proposal, another path - takes back none
    credits_read: dict = field(default_factory=dict)
    no_lengths_tie: bool = False
    # known_from_tags: no release fits; the files' own tags name the album (engine._known_from_own_tags)
    known_from_tags: bool = False
    # DSC-20: the one year a set its own notes list is filed under (its parts' earliest), for the
    # folder name only - each part's own date tag is kept; "" for any other album
    set_year: str = ""
    # DSC-20: a set its own notes list, proposed from your copy: its disc subtitles (each part
    # folder's own name) are written though the album is Partial
    noted_set: bool = False
    # ARCHITECTURE_V2 1b: the closest, written without a tick but never filed on it - why ("" for
    # any other album): a busy database's best candidate so far, the other database while the
    # preferred one is down (HF-4), a version your copy names that no release is (VER-1)
    kept_in_place: str = ""
    # (with kept_in_place: the database(s) that did not answer - an earlier TagMender mark stays)
    busy_closest: str = ""
    # WEB-1 (retired, ARCHITECTURE_V2 1b, 2026-12-06: no hold for tags): why the album was planned
    # but held for your tick. Nothing sets it now; a saved plan or proposal may still carry it
    held: str = ""


SET_HOLD_CODES = ("disc_not_proven", "disc_id_box_disc", "lengths_box_disc")
# (what a ticked set hold wrote as its reason before ARCHITECTURE_V2 1b: your choice, CHG-1 -
# match_albums reads it back from older jobs)
HELD_FILED = "filed because you asked"


def _set_hold(prop) -> bool:
    """DSC-14b / DSC-16: a box whose discs are not all proven by your copy (reason
    disc_not_proven) - written as the release, the closest, without a tick (ARCHITECTURE_V2 1b:
    no hold for tags), its disc n of N from the set's folders included, marked Partial, and never
    filed on it. Before 1b such a proposal was held for your tick (Proposal.held)."""
    return getattr(prop, "status", "") == "identified" and \
        "disc_not_proven" in (getattr(prop, "reason_codes", None) or ())


# OUT-2 / OUT-3: the reason codes of an album left Unresolved only because MusicBrainz or Discogs
# was busy or did not answer (no verdict on it)
BUSY_CODES = frozenset({"musicbrainz_unavailable", "discogs_unavailable", "rate_limited"})


def _busy(prop) -> bool:
    """OUT-3: PROP is Unresolved only because a database was busy - looked up again by itself
    (the watcher's provider_error schedule, the app's own retry); ARCHITECTURE_V2 1b: no tick waits
    for it - what is known is written (the Unresolved mark on files that carry no TagMender mark
    yet), a mark an earlier run left stays as it is, and it is never moved aside."""
    return getattr(prop, "status", "") == "unresolved" and \
        bool(set(getattr(prop, "reason_codes", None) or ()) & BUSY_CODES)


def held(entry: dict) -> bool:
    """WEB-1: the album is held - planned, but applied only once you ticked it (held_ok)."""
    return bool(entry.get("held")) and not entry.get("held_ok")


def _fp(path):
    st = os.stat(path)
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "ino": st.st_ino, "ctime_ns": st.st_ctime_ns}


def has_work(entry: dict) -> bool:
    """The album has something to do: a file to write, move or copy, a companion, a new
    cover file or cover to embed, or a lyrics file."""
    art = entry.get("artwork") or {}
    return any(fe["op"] != "none" for fe in entry.get("files") or []) or bool(entry.get("companions")) \
        or bool(entry.get("sidecars")) or bool(art.get("file")) or bool(art.get("embed_into")) \
        or bool((entry.get("artist_photo") or {}).get("embed_into"))


def _live_only_quiet(entry: dict, carried) -> bool:
    """DGL-LOC L3 (decision 33): changes made only of the tags a live Discogs answer alone gives
    (discogs_local.LIVE_ONLY_TAGS: date added or changed, estimated weight, sale flags, marketplace
    and community figures, the page address), on an album whose changed files already carry that
    discogs_release_id (CARRIED), are no reason to write: dropped, unless the album has another
    change - a tag, a move or copy, a companion, a cover or photo, a lyrics file - and then they
    ride along. A run then writes the same whether Discogs or its dump answered. True when dropped."""
    import discogs_local
    files = entry.get("files") or []
    touched = [fe for fe in files if fe.get("changes")]
    if not touched:
        return False
    art = entry.get("artwork") or {}
    if any(fe["op"] not in ("none", "tag") or fe["dst"] != fe["src"] or fe.get("copy_of") or
           fe.get("fix_pictures") for fe in files) or entry.get("companions") or entry.get("sidecars") or \
            art.get("file") or art.get("embed_into") or (entry.get("artist_photo") or {}).get("embed_into"):
        return False
    if any(fe["src"] not in carried or not set(map(str.lower, fe["changes"])) <= discogs_local.LIVE_ONLY_TAGS
           for fe in touched):
        return False
    for fe in touched:
        fe["changes"], fe["op"] = {}, "none"
        fe["diff"] = [r for r in fe.get("diff") or () if str(r.get("field", "")).lower()
                      not in discogs_local.LIVE_ONLY_TAGS]
        for k in ("format", "names", "first", "riff"):
            fe.pop(k, None)
    return True


def _vals(v):
    if v is None:
        return []
    return [str(x) for x in (v if isinstance(v, list) else [v]) if str(x) != ""]


def _riff_fields(vals: dict, unset=()) -> dict:
    """A WAV's RIFF INFO as Picard's WAVFile._save writes it from the file's fields: every
    comment field - a described or other-language one too - goes to ICMT, the last one
    written winning (the file's own first, then the script's)."""
    out = {k: list(vals[k]) for k in tagio.RIFF_INFO if vals.get(k) and k not in unset}
    comments = [k for k in vals if (k == "comment" or k.startswith("comment:")) and _vals(vals.get(k))
                and k not in unset]
    if comments:
        out["comment"] = _vals(vals[comments[-1]])
    return out


def _plain_number(v) -> str:
    """A track or disc count without its leading zeros ("03" -> "3"); anything else as it is."""
    t = str(v).strip()
    return str(int(t)) if t.isdigit() and t.isascii() else str(v)


def _threshold(profile, key) -> float:
    """A profile's threshold, raised by Extra-Careful Matching (profiles.threshold)."""
    import profiles
    return profiles.threshold(profile, key)


def _organize_floor_words(profile) -> str:
    """The organize_min_confidence the plan used, for a note (raised by Extra-Careful Matching)."""
    used = _threshold(profile, "organize_min_confidence")
    raised = used > float(profile["thresholds"]["organize_min_confidence"])
    return f"{used:g}" + (" (Extra-careful matching)" if raised else "")


def _files_on_evidence(prop, profile, conf) -> str:
    """Why an album below organize_min_confidence is filed all the same, or "": the score is a
    heuristic, and what is known about the copy can outweigh it. Never with Extra-Careful
    Matching (it asks for more proof, not less)."""
    if (profile.get("matching") or {}).get("extra_careful"):
        return ""
    tier = tier_of(prop)
    if tier == "album_only" and getattr(prop, "no_lengths_tie", False):
        return "artist, title and tracks match, and only entries of this album tie (they list no track lengths)"
    if tier == "album_only" and getattr(prop, "known_from_tags", False):
        return "your files name the album, and the databases list this artist's album"
    lengths = getattr(prop, "all_lengths", False)
    if tier == "exact" and lengths and conf >= 80.0 and (getattr(prop, "scans", None) or {}).get("printed"):
        # (a low score here is a folder name that does not say the artist, not doubt about the release)
        return "your scans show its barcode or catalogue number and every track length agrees"
    guessed = bool(getattr(prop, "guessed_pick", False))
    if tier == "exact" and getattr(prop, "toc_proven", False) and not guessed:
        # TOC-1: the disc ID is a hash of your disc's whole TOC, and it fits your files to the
        # sector: the score is low only for an artist credited otherwise and lengths the
        # database lists wrong (Food - Food, filed as Iain Bellamy). Not when pressings sharing
        # the disc ID tied and the country order chose (no margin)
        return "your disc's table of contents is this release's (exact disc ID) and its title agrees"
    if tier == "exact" and getattr(prop, "own_number", False) and not guessed and \
            (lengths or getattr(prop, "twin_lengths", False)):
        # FIL-1: your copy's own catalogue number or barcode (its tags, the folder name) is on
        # the release and every track length agrees: the score is low only for a folder title
        # that says more than the database's (ABBA - GOLD. 40th Anniversary Edition (2014,
        # Remastered, Deluxe Edition, 3CD, Polar, 060253740130): 87.4)
        return ("your copy's own catalogue number or barcode is on it and every track length agrees"
                + ("" if lengths else " (on MusicBrainz's entry of this pressing; Discogs lists some otherwise)"))
    if tier == "exact" and getattr(prop, "number_proven", False) and not guessed:
        # FIL-2: your copy's own number proves it and the release lists no track lengths: nothing
        # disagrees, and the score is low only for the lengths it cannot compare (Mark Nauseef -
        # Sura, JICK-89728: 76.9)
        return "your copy's own catalogue number or barcode is on it, and the release lists no track lengths"
    if tier == "exact" and lengths and not guessed and \
            any("pressing chosen by disc ID" in str(e) for e in getattr(prop, "evidence", None) or ()):
        # FIL-1: the disc ID chose this pressing over the others and every length agrees (a
        # negative margin is the higher-scoring other pressings it ruled out: Allan Holdsworth -
        # All Night Wrong, 94.7)
        return "your disc ID chose this pressing and every track length agrees"
    sc = getattr(prop, "scans", None) or {}
    if tier == "exact" and conf >= max(90.0, _threshold(profile, "replace_min_confidence")) and \
            sc.get("printed") and sc.get("state") == "proven" and not sc.get("against") and \
            (lengths or getattr(prop, "most_lengths", False)):
        # BAR-1: your scans print its barcode or catalogue number and show nothing against it:
        # the release is proven though some lengths differ (a vinyl rip's run-in and gaps:
        # Pallas - The Sentinel [VinylRip], 4 of 6 lengths, 93.6) - at a score its tags are
        # replaced at (replace_min_confidence, 90 at least): a weaker one is not filed on them
        return "your scans show its barcode or catalogue number and nothing against it"
    if tier == "exact" and (lengths or getattr(prop, "lengths_missing", False)) and \
            conf >= max(90.0, _threshold(profile, "auto_min_confidence")) and prop.margin is not None and \
            prop.margin >= _threshold(profile, "auto_min_margin"):
        return ("every track length agrees" if lengths else "the release does not list track lengths to compare") + \
            " and no other release is close"
    return ""


# TAG-5: the fields that place a file on its release - written with the release's track ID
_POSITION_FIELDS = ("tracknumber", "totaltracks", "discnumber", "totaldiscs")
_TRACK_IDS = ("musicbrainz_trackid", "musicbrainz_releasetrackid", "musicbrainz_albumid", "discogs_release_id")


def _numbered_with_ids(before: dict, target: dict, profile, changes: dict, rows: list) -> None:
    """TAG-5 (decided 2026-11-17): a file that gets a release's IDs (added below the replace
    threshold, where its old values are otherwise kept) gets that release's own numbering too -
    its track and disc numbers and their totals: never the track ID of the release's track 1 on
    a file left numbered 2 of 17 (Stevie Wonder - My Cherie Amour, UICY-20348: 12 tracks and 5
    second copies). A field your policy keeps (preserve, lock, fill_missing: your tagger's
    "Preserve these tags") stays as it is, as ever. CHANGES and ROWS are diff_tags' own."""
    if not any(k in changes and changes[k] for k in _TRACK_IDS):
        return
    if any(_vals(before.get(k)) and _vals(target.get(k)) and _vals(before.get(k)) != _vals(target.get(k))
           and k not in changes for k in _TRACK_IDS):
        # (another release's ID the file keeps below the threshold: never its album ID beside this
        # release's numbering - the numbering stays with the IDs it has)
        return
    for f in _POSITION_FIELDS:
        a, b = _vals(target.get(f)), _vals(before.get(f))
        if f in changes or not a or not b or a == b or profile.policy(f) != "replace":
            continue
        changes[f] = a
        for r in rows:
            if r.get("field") == f:
                r.update(after=a, action="changed (the release's own numbering, written with its IDs)")
                break
        else:
            rows.append({"field": f, "before": b, "after": a,
                         "action": "changed (the release's own numbering, written with its IDs)"})


def _total_with_number(before: dict, target: dict, profile, changes: dict, rows: list) -> None:
    """TAG-5 (the user's decision, 2026-11-17): where TagMender writes a file's track or disc
    number, it writes the release's matching total with it - also when the total is kept by your
    policy as preserve or fill_missing (your tagger's "Preserve these tags" holding totaltracks):
    never "1 of 46" on a disc of 13 (Gojira - The Flesh Alive) nor "1 of 17" on a release of 12
    (Stevie Wonder - My Cherie Amour). A file whose numbers are not written keeps its total as
    your policy says; a locked total stays locked."""
    for num, tot in (("tracknumber", "totaltracks"), ("discnumber", "totaldiscs")):
        a, b = _vals(target.get(tot)), _vals(before.get(tot))
        if not changes.get(num) or tot in changes or not a or a == b or \
                profile.policy(tot) not in ("preserve", "fill_missing", "replace"):
            continue
        changes[tot] = a
        action = "changed (the release's total, written with the number TagMender writes)"
        for r in rows:
            if r.get("field") == tot:
                r.update(after=a, action=action)
                break
        else:
            rows.append({"field": tot, "before": b, "after": a, "action": action})


# ALB-6: the fields each name the proof of the album says is the database's (Proposal.names_proven)
PROVEN_NAME_FIELDS = {"album": ("album",),
                      "artist": ("albumartist", "albumartists", "albumartistsort", "artist", "artists", "artistsort")}


# ALB-7: the album-wide fields a proven album writes whatever the replace threshold - its genre,
# its dates, its credits and performers (match_albums.credit_field's roles)
PROVEN_ALBUM_FIELDS = ("genre", "date", "originaldate", "originalyear")
PROVEN_CREDIT_FIELDS = ("composer", "lyricist", "writer", "arranger", "conductor", "producer", "engineer", "mixer",
                        "remixer", "djmixer", "orchestra", "chorusmaster")


class ProvenFields(frozenset):
    """ALB-6 / ALB-7: the named fields, and with WIDE every album-wide field (album_wide_field)."""
    wide = False

    def __contains__(self, f):
        return frozenset.__contains__(self, f) or (self.wide and album_wide_field(f))


def album_wide_field(f) -> bool:
    """ALB-7: a field true of the album, not of one pressing: genre, dates, credits, performers."""
    f = str(f or "").lower()
    return f in PROVEN_ALBUM_FIELDS or f in PROVEN_CREDIT_FIELDS or f.startswith(("performer:", "discogs_credit_"))


def proven_fields(prop) -> frozenset:
    """ALB-6: the fields the proof of the album writes whatever the replace threshold; ALB-7: with
    every album-wide field when the album itself is proven (Proposal.album_proven)."""
    out = ProvenFields(f for n in getattr(prop, "names_proven", None) or () for f in PROVEN_NAME_FIELDS.get(n, ()))
    out.wide = bool(getattr(prop, "album_proven", False))
    return out


def _both_marks(before, after, profile) -> bool:
    """MED-8a: the compilation's and the copy's marks replacing a Grouping of TagMender's marks only,
    Grouping fill-only for the compilations option alone (marks.both_marks)."""
    import marks
    ok = getattr(profile, "grouping_fill_only_for_compilations", None)
    return bool(ok and ok()) and marks.both_marks(before, after)


# DSC-14b / DSC-16 / DSC-12a (review 2026-12-06): the pressing fields a closest box - not every disc of it
# proven, written without a tick - writes only where a file has none: a disc's own barcode, catalogue
# number or label is never replaced by the box's
CLOSEST_FILL_ONLY = frozenset({"barcode", "catalognumber", "label", "releasecountry", "asin", "media"})


def diff_tags(before: dict, target: dict, profile, confidence: float, extra_removals=(), proven=frozenset(),
              fill_only=frozenset()):
    """(changes {field: [..] | None}, rows [{field, before, after, action}]). PROVEN: fields the
    proof of the album replaces whatever the confidence (ALB-6: proven_fields). FILL_ONLY: fields
    written only where the file has none, whatever the confidence (CLOSEST_FILL_ONLY)."""
    changes, rows = {}, []
    replace_ok = confidence >= _threshold(profile, "replace_min_confidence")
    if "albumartist" in target and "albumartists" not in target:
        # NAM-13: the album artists' names an earlier credit left in the file (MusicBrainz's three,
        # then Discogs's "Yelena Eckemoff") follow the album artist written now - never left to
        # name the album's folder after another credit
        old, now = _vals(before.get("albumartists")), _vals(target.get("albumartist"))
        if old and now and not naming.names_agree(now, old):
            target = dict(target, albumartists=now)
    fields = list(dict.fromkeys(list(target) + list(extra_removals)))
    # CLS-5: the work and movement fields Classical Extras curated in a file carrying its stamp
    # are kept - written only where the file has none
    curated = any(f in classical.CE_FIELDS for f in fields) and classical.classical_extras_file(before)
    # (a file holding any of them keeps them as a set: none of the others added beside them)
    curated_set = curated and any(_vals(before.get(x)) for x in classical.CE_FIELDS)
    for f in fields:
        if f.startswith("~"):
            continue
        b, a = _vals(before.get(f)), _vals(target.get(f))
        pol = profile.policy(f)
        if curated and f in classical.CE_FIELDS and pol == "replace":
            if b and a != b:
                rows.append({"field": f, "before": b, "after": b, "action": "preserved (Classical Extras)"})
            elif a and not b and not curated_set:
                changes[f] = a
                rows.append({"field": f, "before": b, "after": a, "action": "added"})
            elif a and not b:
                rows.append({"field": f, "before": b, "after": b, "action": "preserved (Classical Extras)"})
            continue
        if f in extra_removals and f not in target:
            if not (replace_ok or f.startswith("tagmender") or pol == "remove"):
                if b:                             # (a match too uncertain to replace a tag deletes none either)
                    rows.append({"field": f, "before": b, "after": b,
                                 "action": "kept (confidence below replace threshold)"})
                continue
            pol = "remove"
        if pol == "lock":
            if a != b:
                rows.append({"field": f, "before": b, "after": b, "action": "locked"})
            continue
        if pol == "remove":
            if b:
                changes[f] = None
                rows.append({"field": f, "before": b, "after": [], "action": "removed"})
            continue
        if pol == "preserve":
            if a != b and b:
                rows.append({"field": f, "before": b, "after": b, "action": "preserved"})
            continue
        if not a or a == b:
            continue
        if f in ("date", "originaldate") and len(a) == 1 and len(b) == 1 and \
                len(str(b[0])) > len(str(a[0])) and str(b[0]).startswith(str(a[0])):
            # DAT-5 / DAT-6: a date that says less of the same day ("2024" for your "2024-03-01")
            # never replaces the full one your file holds
            rows.append({"field": f, "before": b, "after": b, "action": "kept (the same date, more precise)"})
            continue
        if not b:
            changes[f] = a
            rows.append({"field": f, "before": b, "after": a, "action": "added"})
        elif f in fill_only:
            rows.append({"field": f, "before": b, "after": b, "action": "kept (the closest: your value stays)"})
        elif pol == "fill_missing" and not (f == "grouping" and _both_marks(b, a, profile)):
            rows.append({"field": f, "before": b, "after": b, "action": "preserved"})
        elif f == "grouping" and pol == "fill_missing":
            # MED-8a: "Compilation" and the copy's mark over a Grouping of TagMender's marks only
            changes[f] = a
            rows.append({"field": f, "before": b, "after": a, "action": "changed"})
        elif replace_ok or f.startswith("tagmender") or f in proven:
            changes[f] = a
            rows.append({"field": f, "before": b, "after": a, "action": "changed"})
        else:
            rows.append({"field": f, "before": b, "after": b, "action": "kept (confidence below replace threshold)"})
    # policy "remove" for fields the target does not mention
    for f, pol in (profile["field_policy"].get("fields") or {}).items():
        if pol == "remove" and f not in fields and _vals(before.get(f)):
            changes[f] = None
            rows.append({"field": f, "before": _vals(before.get(f)), "after": [], "action": "removed"})
    return changes, rows


# the release IDs a file may already carry, and the database each names
RELEASE_ID_WORDS = {"musicbrainz_albumid": "MusicBrainz release ID", "discogs_release_id": "Discogs release ID"}
RELEASE_ID_DB = {"musicbrainz_albumid": "MusicBrainz", "discogs_release_id": "Discogs"}


def _release_id_notes(rows) -> list:
    """The release IDs already in a file that this plan replaces or removes, in words, set on
    their rows ("note") and returned for the album's notes: what the files said is never
    changed out of sight (the Sources setting may replace or remove the other database's ID)."""
    notes = []
    for r in rows:
        words = RELEASE_ID_WORDS.get(r.get("field"))
        if not words or not r.get("before") or r.get("action") not in ("changed", "removed"):
            continue
        old = "; ".join(r["before"])
        # (the same, for the app to put in your language: note_kind, note_db, note_id)
        r.update(note_kind="replaced" if r["action"] == "changed" else "removed",
                 note_db=RELEASE_ID_DB[r["field"]], note_id=old)
        if r["action"] == "changed":
            r["note"] = f"replaces your {words} {old}"
            notes.append(f"{r['note']} with {'; '.join(r['after'])}")
        else:
            r["note"] = f"removes your {words} {old}"
            notes.append(r["note"])
    return notes


def _release_ids(prop) -> frozenset:
    """The release IDs this album will carry (MusicBrainz and/or Discogs), else its title."""
    ids = set()
    for t in prop.targets or []:
        ids |= _ids_of(t)
    if not ids and prop.release_id:
        ids.add(f"id:{prop.release_id}")
    if not ids:
        ids.add("title:" + str(((prop.release or {}).get("album") or [""])[0]).casefold())
    return frozenset(ids)


def _ids_of(tags: dict) -> set:
    out = set()
    for k, pfx in (("musicbrainz_albumid", "musicbrainz"), ("discogs_release_id", "discogs")):
        for v in tags.get(k) or []:
            out.add(f"{pfx}:{v}")
    return out


def _other_release_there(album_dir: Path, me: frozenset, ignore: set, digests=None) -> bool:
    """album_dir already holds music explicitly tagged as a different release: files that
    carry release IDs and share none with this album. Files of this plan (moving away or
    this album's own, under any name) and untagged files never count. digests: optional
    callable giving the audio digests of this album's own files, called only once a file
    tagged as another release is found."""
    if not album_dir.is_dir():
        return False
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if _DISC_NAME.match(d)]
        for n in names:
            p = os.path.join(dirpath, n)
            if Path(n).suffix.lower() not in AUDIO_EXT or n.startswith("."):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            if p in ignore or (st.st_dev, st.st_ino) in ignore:
                continue
            try:
                ids = _ids_of(tagio.read(p))
            except Exception:
                continue
            if ids and not (ids & me):
                try:
                    if digests is not None:
                        ignore = ignore | digests()
                        digests = None
                    if ("digest", payload.digest(p)) in ignore:
                        continue                         # an earlier copy of this album's own audio
                except Exception:
                    pass
                return True
    return False


def db_text(s) -> str:
    """s as the state database can store it (see executor.db_text)."""
    s = str(s)
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return "bytes:" + os.fsencode(s).hex()


def db_path(s: str) -> str:
    if s.startswith("bytes:"):
        try:
            return os.fsdecode(bytes.fromhex(s[6:]))
        except ValueError:
            pass
    return s


def copies_of(src, under=None) -> list:
    """Where earlier jobs copied this file (newest first), from the state database; with
    `under`, only the copies inside that folder (this profile's destination: another copy
    profile's library, or the one this profile copied to before its destination changed,
    is not this one's)."""
    import sqlite3
    try:
        db = sqlite3.connect(ex.STATE_DIR / "state.db", timeout=30)
        try:
            rows = db.execute("SELECT dst FROM copies WHERE src=? ORDER BY ts DESC",
                              (db_text(src),)).fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []
    out = [db_path(r[0]) for r in rows]
    if under is not None:
        root = os.path.realpath(os.path.expanduser(str(under)))
        out = [d for d in out if os.path.realpath(d).startswith(root.rstrip(os.sep) + os.sep)]
    return out


def _legacy_names(tags: dict) -> dict | None:
    """The tags as TagMender before 72671d5 named folders with them: an album artist with
    no ALBUMARTISTS tag split at ",", "&" and " and " (so "Simon & Garfunkel" was filed
    under "Garfunkel & Simon"). None when that gives the same name."""
    if tags.get("albumartists"):
        return None
    aa = ((tags.get("albumartist") or tags.get("artist") or [""])[0]) or ""
    parts = [a.strip() for a in re.split(r"\s*(?:,|&| and )\s*", aa) if a.strip()]
    if len(parts) < 2 or sorted(dict.fromkeys(parts), key=str.casefold) == [aa]:
        return None
    return dict(tags, albumartists=parts)


def _same_bytes(there: Path, c: Path, pairs: dict, profile) -> bool:
    """there already holds what c would become at that place (itself, or its rewrite)."""
    try:
        have = there.read_bytes()
    except OSError:
        return False
    if c.suffix.lower() in CUE_LIKE:
        rel = {os.path.relpath(s_, c.parent): os.path.relpath(d_, there.parent) for s_, d_ in pairs.items()}
        rel.update({str(s_): str(d_) for s_, d_ in pairs.items()})
        rw = _cue_rewrites(c, rel)
        if rw and rw[0] is not None:
            return have == rw[0].encode(rw[1])
    try:
        return have == c.read_bytes()
    except OSError:
        return False


def _fit_name(name: str, limits: dict) -> str:
    """A companion's own name, made safe for the destination (Windows-forbidden characters)
    and short enough to take a collision suffix."""
    compat = limits.get("compat", "windows")
    stem, ext = os.path.splitext(name)
    stem = fnm.safe_component(stem, compat, file_stem=True) if stem else stem
    limit = int(limits.get("max_name_bytes", 255)) - fnm.SUFFIX_LEN - len(ext.encode("utf-8", "surrogateescape"))
    if len(stem.encode("utf-8", "surrogateescape")) > limit:
        stem = fnm.truncate_words(stem, limit, compat)
    return stem + ext


def same_entry(a, b) -> bool:
    """a and b are one name of one file - one directory entry - however the paths spell it
    (through a relative or symlinked folder, or in another letter case or Unicode form on a
    filesystem that treats them alike); False for two hard links of one file, and for two
    different files."""
    a, b = Path(a), Path(b)
    try:
        if not os.path.samefile(a, b) or not os.path.samefile(a.parent, b.parent):
            return False                                     # two files, or two folders: two names
    except OSError:
        return False
    if a.name == b.name:
        return True
    if fnm.fold(a.name) != fnm.fold(b.name):
        return False                                         # two names in one folder: hard links
    try:                       # both spellings listed: two hard links on a case-sensitive disk
        names = os.listdir(a.parent)
    except OSError:
        return True
    return not (a.name in names and b.name in names)


_one_name = same_entry


MOUNT_PARENTS = ("/media", "/mnt", "/run/media", "/srv", "/net")
FSTAB = "/etc/fstab"
# fstab entries that are never a share a library lives on
_NOT_SHARES = {"swap", "proc", "sysfs", "devpts", "tmpfs", "devtmpfs", "none"}


def mount_point(folder) -> str:
    """The mount point folder lies on ("/" when on the system disk)."""
    p = Path(os.path.realpath(os.path.expanduser(str(folder))))
    while p != p.parent and not os.path.ismount(p):
        p = p.parent
    return str(p)


def fstab_mounts(path=None) -> list[str]:
    """The mount points /etc/fstab names for disks and shares (not / itself, swap or memory
    filesystems), longest first."""
    try:
        lines = Path(path or FSTAB).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        parts = ln.split("#", 1)[0].split()
        if len(parts) >= 3 and parts[1].startswith("/") and parts[1] != "/" and parts[2] not in _NOT_SHARES:
            out.append(os.path.normpath(parts[1].replace("\\040", " ")))
    return sorted(set(out), key=len, reverse=True)


def mounted(folder, guard="auto") -> bool:
    """False when the share a folder belongs to is not mounted, so anything written there
    would land on the system disk: a folder below a mount point /etc/fstab names that is not
    mounted now; a folder under /media, /mnt, /run/media, /srv or /net with nothing mounted between it
    and that parent; with guard "always" (destinations.mounted_only), any folder that is on
    the system disk's own filesystem."""
    real = os.path.realpath(os.path.expanduser(str(folder)))
    for m in fstab_mounts():
        if real == m or real.startswith(m.rstrip(os.sep) + os.sep):
            if not os.path.ismount(m):
                return False
            break
    if guard == "always" and mount_point(real) == os.sep:
        return False
    parent = next((m for m in MOUNT_PARENTS if real.startswith(m + os.sep)), None)
    if parent is None:
        return True
    p = Path(real)
    while str(p) != parent and p != p.parent:
        if os.path.ismount(p):
            return True
        p = p.parent
    return False


_DISC_NAME = re.compile(r"^(?:cd|disc|disk|dvd|side)\s*[-_.]?\s*(?:\d+|[a-h])\b", re.I)
MAX_TREE = 5000                           # entries looked at below one album folder


SECOND_NAMES = 20                         # " (2)" ... " (21)": a second file of one name

SHARED_FOLDER_NOTE = "folder holds other music too; only each track's own files (lyrics ...) go with it"


def _audio_facts(f):
    """(length in seconds, FLAC audio MD5 or "", title tag) of an audio file; None unreadable."""
    try:
        import mutagen
        m = mutagen.File(str(f))
        if m is None or not m.info:
            return None
        md5 = getattr(m.info, "md5_signature", 0) or 0
        title = ""
        try:
            t = (m.tags or {}).get("title") or (m.tags or {}).get("TIT2") or (m.tags or {}).get("\xa9nam")
            title = str(t[0] if isinstance(t, list) else (t.text[0] if hasattr(t, "text") else t or "")).strip()
        except Exception:
            title = ""
        return float(m.info.length), (f"{md5:032x}" if md5 else ""), title.casefold()
    except Exception:            # (an unreadable file: no copy of anything)
        return None


def _same_audio(a, b) -> bool:
    """Two files of one recording: lengths within 0.05 s AND - FLAC's audio MD5 on both - the
    same MD5; else the same title tag, or file names one of which begins the other's
    ("005.TU" and "005.TUILMOMF"). Lengths alone are not enough (match_albums._same_copy)."""
    (fa, (la, ma, ta)), (fb, (lb, mb, tb)) = a, b
    if abs(la - lb) > 0.05:
        return False
    if ma and mb:
        return ma == mb
    sa, sb = fa.stem.casefold(), fb.stem.casefold()
    return bool(ta and ta == tb) or sa.startswith(sb) or sb.startswith(sa)


def second_copies(group, moved, folder) -> list:
    """MOV-2: the album's files as found in folder that are not planned and are a second copy
    of a track that is (_same_audio: "005.TUILMOMF.flac" beside "005.TU.flac", Allan Holdsworth
    - Metal Fatigue). They are no other album's music: the folder's scans, log and cover
    still go with the album; the copy itself, and its own files, are left where they are."""
    planned = {str(s_) for s_ in moved}
    rest = [Path(g) for g in group or () if str(g) not in planned and Path(g).parent == Path(folder)
            and Path(g).is_file()]
    if not rest:
        return []
    known = [(Path(s_), x) for s_ in moved if Path(s_).parent == Path(folder) for x in [_audio_facts(s_)] if x]
    out = []
    for g in rest:
        x = _audio_facts(g)
        if x and any(_same_audio((g, x), k) for k in known):
            out.append(g)
    return out


def _other_copy_in(album: Path, src_dir: Path, moved) -> bool:
    """MED-22c: ALBUM, another folder than SRC_DIR, already holds music not moving with this album
    (another copy of the release: the CD layer's)."""
    if os.path.realpath(str(album)) == os.path.realpath(str(src_dir)) or not album.is_dir():
        return False
    mine = {os.path.realpath(str(x)) for x in moved}
    for dirpath, dirs, names in os.walk(album):
        if Path(dirpath) != album:
            dirs[:] = []
        for n in names:
            if Path(n).suffix.lower() in AUDIO_EXT and os.path.realpath(os.path.join(dirpath, n)) not in mine:
                return True
    return False


def _companions(src_dir: Path, moved: dict, profile, shallow=False, tracks_only=False, artist="",
                single=False, extra=(), everything=False, copies=(), beside=False, root_to=None):
    """([(companion, destination)], why not): the non-audio files that go with an album
    that moves or is copied, as Picard's "move additional files" and foobar2000's "move
    entire source folder content" do:
      - in each folder holding this album's music (the album folder, its disc folders):
        the files whose extension is in the profile's "companions";
      - in folders with no music anywhere inside (Scans, covers, artwork ...): everything;
      - nothing from a folder holding music that is not moving with this album (a mixed
        folder, a bonus album in a subfolder), nor from below it.
    Each goes to the same place relative to where the music lands. Hidden files and
    symbolic links stay. moved: {source file: destination file}. extra: more extensions that
    go from the music's folders (the covers and misc folders' pictures and papers).
    everything: MOV-1 - an identified album whose folder is no watched or library root takes
    every file of its own folders, whatever its extension (else only the companion types: a
    downloads folder of loose tracks keeps its other files). root_to: DSC-11 - the folder's own
    files (its cover, scans, notes, not a disc folder's) go to this folder, the album's root -
    one of the album folders a release joins, never into one layer's disc folder."""
    exts = {e.lower() for e in profile["companions"]} | set(extra)
    moved = {Path(k): Path(v) for k, v in moved.items()}
    dmap = {}
    for s_, d_ in moved.items():
        dmap.setdefault(s_.parent, set()).add(d_.parent)
    for k, v in list(dmap.items()):
        if len(v) > 1:                     # a flat disc set going into "Disc 01", "Disc 02": its album folder
            parents = {x.parent for x in v}
            if len(parents) == 1 and all(_DISC_NAME.match(x.name) for x in v):
                dmap[k] = parents
            else:
                return [], "files of one folder go to different folders; companion files stay where they are"
    dmap = {k: next(iter(v)) for k, v in dmap.items()}
    if src_dir in dmap and _DISC_NAME.match(dmap[src_dir].name) and \
            any(v != dmap[src_dir] and v.parent == dmap[src_dir].parent for v in dmap.values()):
        dmap[src_dir] = dmap[src_dir].parent        # disc 1 in the album folder, disc 2 inside it
    layers = sorted((d for d in dmap if _LAYER_DIR.search(dmap[d].name)),
                    key=lambda d: (len(d.parts), str(d).casefold()))
    if layers:
        # MED-22c: an SACD layer's copy, filed beside the CD layer's copy (now or later, in any
        # order): its own cover, logs and scans go into its (first) layer folder - never beside
        # the CD layer's copy's, renamed. An album re-filed in its own folder keeps its cover where
        # it is; a copy that also brings a plain disc (the bonus CD) takes the album folder unless
        # another copy is filed or planned there (beside)
        album = dmap[layers[0]].parent
        if os.path.realpath(str(album)) == os.path.realpath(str(src_dir)):
            dmap[src_dir] = src_dir
        elif all(d in layers for d in dmap) or beside:
            dmap[src_dir] = dmap[layers[0]]
        elif dmap.get(src_dir) is not None and dmap[src_dir].parent == album:
            dmap[src_dir] = album
    flat_home = None
    if root_to is not None:
        # DSC-11: the joined album's root. A folder whose music is at its top is that copy's disc
        # folder too: its own rip log, cue sheet and other papers there stay with its music;
        # only its pictures and its folders (scans, covers, notes) go to the root
        flat_home = dmap.get(src_dir) if src_dir in {s_.parent for s_ in moved} else None
        dmap[src_dir] = Path(root_to)
    if src_dir not in dmap:
        top = Path(os.path.commonpath([str(d) for d in dmap.values()]))
        if any(d != top and d.parent != top for d in dmap.values()):
            return [], "the album's folders go to different places; companion files stay where they are"
        dmap[src_dir] = top

    def audio_in(d):
        try:
            return [p for p in d.iterdir() if p.suffix.lower() in AUDIO_EXT and p.is_file()
                    and not p.name.startswith(".")]
        except OSError:
            return []
    copies = {Path(c) for c in copies}
    copy_stems = {c.stem for c in copies}
    if any(p not in moved and p not in copies for p in audio_in(src_dir)):
        # a shared folder (singles, a folder split into two albums): its own files stay, but each
        # moving track still takes its own "01 a.lrc" - else its lyrics are left behind, orphaned
        own = []
        for s_, d_ in sorted(moved.items()):
            for p in sorted(s_.parent.glob(glob.escape(s_.stem) + ".*")):
                if p != s_ and p.stem == s_.stem and not p.name.startswith(".") and not p.is_symlink() \
                        and p.is_file() and p.suffix.lower() not in AUDIO_EXT and p.suffix.lower() in exts:
                    own.append((p, d_.with_name(d_.stem + p.suffix)))
        return own, SHARED_FOLDER_NOTE
    tree, seen, foreign = [], 0, []
    # (an album tidied where it is - into its covers and misc folders - moves into no folder)
    # IDM-1: nor is a folder the album's music is already in ("Disc 01" of an album tagged where
    # it is, one file renamed) one it moves into: its logs and scans are the album's, planned now -
    # else the next plan, with nothing renamed, tidies them (another plan for the same files)
    targets = set() if all(s_ == d_ for s_, d_ in moved.items()) else \
        {os.path.realpath(str(x)) for x in dmap.values()} - {os.path.realpath(str(s_.parent)) for s_ in moved}

    def overlaps(d):                       # a folder the album is moving into, or one holding it
        r = os.path.realpath(str(d))
        return any(t == r or t.startswith(r + os.sep) for t in targets)
    for dirpath, dirs, names in os.walk(src_dir):
        d = Path(dirpath)
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and not (d / x).is_symlink()
                         and not overlaps(d / x))
        if shallow:
            dirs[:] = []
        here = [d / n for n in names if not n.startswith(".")]
        if d != src_dir and any(p.suffix.lower() in AUDIO_EXT and p not in moved for p in here):
            dirs[:] = []                                   # another album's folder: left alone
            foreign.append(d)
            continue
        seen += len(here) + len(dirs)
        if seen > MAX_TREE:
            return _companions(src_dir, moved, profile, shallow=True, tracks_only=tracks_only, artist=artist,
                               single=single, extra=extra, everything=everything, copies=copies,
                               beside=beside, root_to=root_to)[0], \
                "album folder holds too many files to look through; only its own companion files go"
        tree.append((d, here))
    music_below = set()
    for d, here in [(f_, [f_ / "x.flac"]) for f_ in foreign] + tree:
        if any(p.suffix.lower() in AUDIO_EXT for p in here):
            q = d
            while True:
                music_below.add(q)
                if q == src_dir or q == q.parent:
                    break
                q = q.parent
    by_stem = {(s_.parent, s_.stem): d_ for s_, d_ in moved.items()}
    ours = {s_.parent for s_ in moved}
    # an artist folder (one holding the artist's other albums below it, or named after the album
    # artist - not a self-titled album's own folder, "Band/Band/") with this album's tracks in it:
    #  - its own art (artist.jpg, fanart, logo, backdrops, extrafanart/ ...) and the artist's
    #    photo never go with an album;
    #  - a loose single (one track) beside the artist's albums takes nothing of the folder's
    #    own (only its own .lrc and the like): one album folder beside it is not enough to
    #    tell an artist folder from a release with, say, its remixes in a folder below.
    import artwork as _artwork
    compat_ = (profile.get("filenames") or {}).get("compat", "windows")
    discs_here = any(q.parent == src_dir and _DISC_NAME.match(q.name) for q in ours)
    loose = [s_ for s_ in moved if s_.parent == src_dir]
    others = {f_.relative_to(src_dir).parts[0] for f_ in foreign if src_dir in f_.parents}
    others = {x for x in others if not _DISC_NAME.match(x) and not _artwork._BONUS.match(x)}
    named = _artwork.named_after(src_dir, artist, compat_) and not _artwork.named_after(src_dir.parent, artist, compat_)
    # the artist's own art (artist.jpg, fanart, logo ...: never an album's) stays wherever other
    # music is below, or in a folder named after the artist; a folder.jpg stays only in what is
    # surely an artist folder - holding two or more other albums, or named after the artist and
    # holding another - else it is this album's cover (an album folder with a bonus or live
    # album inside it, an artist's only album ripped flat)
    sure = len(others) >= 2 or (named and bool(others))
    src_shared = len(loose) == 1 and not discs_here and sure
    keep = set()
    if sure:
        keep = _artwork.artist_folder_keeps(src_dir, single=loose if single else ())
    elif others or named:
        keep = {x for x in _artwork.artist_folder_keeps(src_dir) if x.stem.lower() not in _artwork.SHARED_STEMS}
    artist_folder = sure or bool(others) or named              # (its extrafanart/ ... stay too)

    def shared_ok(d):
        """With another album's music in the tree (disc 2 tagged as another title, a bonus
        album), only the folders holding this album's own music, and what is inside them,
        are this album's; the shared folder's own files (cover, Scans) stay."""
        q = d
        while True:
            if q in ours and q != src_dir:
                return True
            if q == src_dir:              # (the album's own folder: its music in it, or in its disc folders)
                return (src_dir in ours or discs_here) and not src_shared
            q = q.parent
    def whole(d):
        """MOV-1: a folder of this album alone (its music in it or below, no other album's,
        not an artist folder): EVERY file in it goes with the album - not only the profile's
        companion extensions - so the folder it leaves is empty (Popol Vuh - Sing, for Song
        Drives Away the Wolves: its .auCDtect report was left behind)."""
        return everything and not tracks_only and not foreign and not (artist_folder and d == src_dir) and \
            shared_ok(d) and (d in ours or d != src_dir)
    # DSC-5 / DSC-3: a folder holding discs of the album in disc folders and no music of its own
    # ("Box/02. (1986) - Beta 2CD/" with "CD-1/", "CD-2/"; "Box/CD02-03 .../" with "Part 1/", ...)
    # whose discs land in folders of their own ("Disc 02/", "Disc 03/"): its own files (its cover,
    # its log, its Scans/) go with its first disc, never into a folder of its name with no music
    lands = {Path(v).parent for v in moved.values()}

    def _nat(x):
        return [int(t) if t.isdigit() else t.casefold() for t in re.split(r"(\d+)", str(x))]

    def disc_holder(d):
        """(the disc-holding folder d lies in, its first disc's destination), or None."""
        h = d
        while h != src_dir and src_dir in h.parents:
            if h in dmap:
                return None                                 # (inside a disc's own folder: with it)
            if h in music_below:
                below = sorted((q for q in dmap if h in q.parents), key=lambda q: _nat(q.relative_to(h).as_posix()))
                if not below or any(f_ == h or h in f_.parents for f_ in foreign):
                    return None
                anchor_ = h
                while anchor_ not in dmap:
                    anchor_ = anchor_.parent
                plain = dmap[anchor_].joinpath(*[fnm.safe_component(x, compat_) for x in h.relative_to(anchor_).parts])
                if any(q == plain or plain in q.parents for q in lands):
                    return None                             # (its discs land inside it: as it is)
                return h, dmap[below[0]]
            h = h.parent
        return None
    out, moved_up = [], {}
    for d, here in tree:
        if artist_folder and d != src_dir and d.relative_to(src_dir).parts[0].lower() in _artwork.ARTIST_ART_DIRS:
            continue                                        # the artist's extrafanart/ ...
        anchor = d
        while anchor not in dmap:
            anchor = anchor.parent
        compat = (profile.get("filenames") or {}).get("compat", "windows")
        dest_dir = dmap[anchor].joinpath(*[fnm.safe_component(x, compat) for x in d.relative_to(anchor).parts])
        holder = disc_holder(d) if d not in dmap else None
        own_dir = flat_home if d == src_dir and flat_home is not None else None
        if holder:
            dest_dir = holder[1].joinpath(*[fnm.safe_component(x, compat) for x in d.relative_to(holder[0]).parts])
        for p in sorted(here):
            if p.is_symlink() or not p.is_file() or p.suffix.lower() in AUDIO_EXT:
                continue
            if copy_stems and d == src_dir and p.stem in copy_stems:
                continue                              # MOV-2: a second copy's own .cue, .lrc ... stay with it
            if d in music_below and p.suffix.lower() not in exts and not whole(d):
                continue
            track = by_stem.get((d, p.stem))                # "01 a.lrc" goes with "01 a.flac"
            if tracks_only and not track:
                continue                                    # a library root's own files stay
            if foreign and not track and not shared_ok(d):
                continue                                    # the album folder is shared with another album
            if d == src_dir and p in keep:
                continue                                    # the artist folder's own photo and art
            here_dir = own_dir if own_dir is not None and p.suffix.lower() not in IMAGE_EXT else dest_dir
            out.append((p, track.with_name(track.stem + p.suffix) if track else here_dir / p.name))
            if holder and not track:
                moved_up[len(out) - 1] = holder
    if moved_up:
        # (a disc's own file of the same name - its folder.jpg, its rip.log - keeps its place: the
        # holder's goes into a folder of the holder's name inside that disc's folder)
        taken = {dst for i, (_p, dst) in enumerate(out) if i not in moved_up}
        for i, (h, first) in sorted(moved_up.items()):
            p_, dst = out[i]
            if dst in taken:
                out[i] = (p_, first.joinpath(*[fnm.safe_component(x, compat_)
                                               for x in p_.parent.relative_to(h.parent).parts]) / p_.name)
            taken.add(out[i][1])
    return out, ""


class _DuplicateCopy(Exception):
    """MOV-4: the album is a second copy of a release already filed in its destination folder.
    attention: DSC-12 - what it is listed for (a set of which some discs are filed already)."""

    def __init__(self, text, attention=""):
        super().__init__(text)
        self.attention = attention


def _disc_words(discs) -> str:
    """MOV-4 / DSC-12: disc keys in words - "disc 1", "discs 1, 2", "disc 1 (SACD Stereo)"."""
    ds = sorted(discs, key=_disc_order)
    one = [f"{d[0]} ({d[1]})" if isinstance(d, tuple) else str(d) for d in ds]
    return f"disc{'s' if len(one) > 1 else ''} {', '.join(one)}"


def _second_copy(album_dir: Path, dup_discs, mine, planned=False) -> "_DuplicateCopy":
    """MOV-4: the exception for an album some or all of whose discs are already filed (or planned
    to be) in album_dir: tagged where it is - never a second copy of a disc beside the first; a set
    bringing other discs too is listed for your decision (DSC-12)."""
    where = "planned to be filed" if planned else "filed"
    if mine <= dup_discs:
        return _DuplicateCopy(f"another copy of this release is {where} in {album_dir.name}: this one is tagged "
                              "where it is, not put beside it (MOV-4)")
    have = mine & dup_discs
    return _DuplicateCopy(f"another copy of an album you have: {_disc_words(have)} of this release "
                          f"{'is' if len(have) == 1 else 'are'} {where} in {album_dir.name}; this one is tagged where "
                          "it is, not filed beside it - its other discs neither (MOV-4, DSC-12)",
                          attention=f"another copy of an album you have ({_disc_words(have)} already {where} in "
                                    f"'{album_dir.name}')")


def _disc_no(value):
    """MOV-4: a disc number as an integer ("01" and "1/2" are 1); None when not a number."""
    v = str(value if value is not None else "").partition("/")[0].strip()
    return int(v) if v.isdigit() else None


def _disc_nos(values) -> set:
    """The integer disc numbers among VALUES (non-numeric ones ignored)."""
    return {n for n in map(_disc_no, values or ()) if n is not None}


def _moves_a_file(entry) -> bool:
    """MOV-5: the album's plan moves or copies a file to another place."""
    return any(fe.get("op") in ("copy", "move") and os.path.realpath(fe.get("src") or "") !=
               os.path.realpath(fe.get("dst") or "") for fe in entry.get("files") or [])


def _prop_discs(prop) -> set:
    """MOV-4: the disc numbers an album brings, as integers (its targets' disc numbers; 1 when
    none is a number). MED-22c: an SACD layer's copy of a disc filed beside its CD layer's
    brings (disc, layer label) - "Disc 01 (SACD Stereo)" is no copy of "Disc 01"."""
    out = set()
    for t in prop.targets or [{}]:
        n = _disc_no(str((t.get("discnumber") or ["1"])[0]))
        lay = str((_vals(t.get("~layer")) or [""])[0])
        if n is not None:
            out.add((n, lay) if lay else n)
    return out or {1}


def _disc_order(d):
    """A sort key for MOV-4's disc keys: 1, (1, "SACD Stereo"), 2 (MED-22c)."""
    return (d[0], d[1]) if isinstance(d, tuple) else (d, "")


def _disc_keys(values) -> set:
    """MOV-4: _disc_nos, an SACD layer's (disc, layer label) kept as it is (MED-22c)."""
    return {v for v in values or () if isinstance(v, tuple)} | _disc_nos(v for v in values or ()
                                                                         if not isinstance(v, tuple))


def _same_release_there(album_dir: Path, me: frozenset, ignore: set, discs: set) -> bool:
    """MOV-4: album_dir already holds, on disk and outside this plan, music tagged as this very
    release (a release ID shared) on every one of these discs: another copy of the album (a new
    rip arriving in a watched folder while the library has it). A copy bringing a disc the
    folder lacks is not a duplicate (it joins its set: BOX-2)."""
    want = _disc_keys(discs) or {1}
    if not album_dir.is_dir():
        return False
    found = set()
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if _DISC_NAME.match(d)]
        for n in names:
            pth = os.path.join(dirpath, n)
            if Path(n).suffix.lower() not in AUDIO_EXT or n.startswith("."):
                continue
            try:
                st = os.stat(pth)
                if pth in ignore or (st.st_dev, st.st_ino) in ignore:
                    continue
                t = tagio.read(pth)
            except Exception:
                continue
            if _ids_of(t) & me:
                ns = _disc_nos([(t.get("discnumber") or ["1"])[0]])
                lay = _layer_label(str((t.get("media") or [""])[0]))
                # (MED-22c: an SACD layer's copy of a disc is that layer's, never the CD layer's disc)
                found |= {(n, lay) for n in ns} if lay else ns
                if want <= found:
                    return True
    return False


def _discs_there(album_dir: Path, me: frozenset, ignore: set, strict=True) -> tuple:
    """DSC-12: (the disc keys - MOV-4's: 1, 2, (1, "SACD Stereo") - album_dir holds on disk of this
    very release (a release ID shared), outside this plan; [(path, tags)] of those files). Its
    files and its disc and layer folders are looked at, nothing else."""
    found, files = set(), []
    if not album_dir.is_dir():
        return found, files
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if _DISC_NAME.match(d)]
        for n in sorted(names):
            pth = os.path.join(dirpath, n)
            if Path(n).suffix.lower() not in AUDIO_EXT or n.startswith("."):
                continue
            try:
                st = os.stat(pth)
                if pth in ignore or (st.st_dev, st.st_ino) in ignore:
                    continue
                t = tagio.read(pth)
            except Exception:
                continue
            if (_same_pressing(me, _ids_of(t)) if strict else _ids_of(t) & me):
                ns = _disc_nos([(t.get("discnumber") or ["1"])[0]]) or {1}
                lay = _layer_label(str((t.get("media") or [""])[0]))
                found |= {(x, lay) for x in ns} if lay else ns
                files.append((Path(pth), t))
    return found, files


def _same_pressing(me, ids) -> bool:
    """DSC-12: release IDs IDS (a file's) name the release ME (an album's) - one shared, and none
    of either database another release's (a MusicBrainz release of another pressing beside a
    Discogs entry both were linked to is another pressing)."""
    ids, me = {_norm_id(x) for x in ids}, {_norm_id(x) for x in me}
    if not ids & me:
        return False
    for db_ in ("musicbrainz:", "discogs:"):
        a, b = {x for x in ids if x.startswith(db_)}, {x for x in me if x.startswith(db_)}
        if a and b and not a & b:
            return False
    return True


def _norm_id(x) -> str:
    x = str(x)
    return x.lower() if x.startswith("musicbrainz:") else x


def _home_conflict(album_dir: Path, me: frozenset, ignore: set, mine: set, slot) -> tuple:
    """DSC-12: (whether album_dir holds music tagged as another release or pressing - release IDs
    not this album's, _same_pressing -, whether the slot of the discs MINE is taken by audio not of
    this release: a file of one of those disc numbers (and layer) naming no release, or any audio
    in SLOT, the disc folder they would go into). Its files and disc folders only; this plan's
    own files never count."""
    other = taken = False
    nums = {d for d in mine if not isinstance(d, tuple)}
    lays = {d for d in mine if isinstance(d, tuple)}
    if slot is not None and slot.is_dir() and fnm.fold(slot) != fnm.fold(album_dir):
        try:
            for n in os.listdir(slot):
                pth = os.path.join(slot, n)
                if Path(n).suffix.lower() in AUDIO_EXT and not n.startswith(".") and pth not in ignore:
                    st = os.stat(pth)
                    if (st.st_dev, st.st_ino) not in ignore:
                        taken = True
                        break
        except OSError:
            pass
    if not album_dir.is_dir():
        return other, taken
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if _DISC_NAME.match(d)]
        for n in sorted(names):
            pth = os.path.join(dirpath, n)
            if Path(n).suffix.lower() not in AUDIO_EXT or n.startswith("."):
                continue
            try:
                st = os.stat(pth)
                if pth in ignore or (st.st_dev, st.st_ino) in ignore:
                    continue
                t = tagio.read(pth)
            except Exception:
                continue
            ids = _ids_of(t)
            if ids and not _same_pressing(me, ids):
                other = True
            elif not ids:
                ns = _disc_nos([(t.get("discnumber") or ["1"])[0]]) or {1}
                lay = _layer_label(str((t.get("media") or [""])[0]))
                if (not lay and ns & nums) or (lay and {(x, lay) for x in ns} & lays):
                    taken = True
            if other:
                return other, taken
    return other, taken


def _audio_besides(folder: Path, ignore: set, me=None, slots=()) -> bool:
    """DSC-12: FOLDER holds audio (hidden files aside) of no file of this plan (IGNORE: its paths and
    inodes), whatever its release - but for a file tagged as this very release (ME) that is another
    layer of a disc this album brings to the folder (SLOTS: (disc, layer)): its disc number one of
    theirs, its layer none of that disc's - MED-22c's to judge. A file with no disc number, or of
    another disc, always counts."""
    try:
        names = os.listdir(folder)
    except OSError:
        return False
    for n in names:
        pth = os.path.join(folder, n)
        if Path(n).suffix.lower() not in AUDIO_EXT or n.startswith(".") or pth in ignore:
            continue
        try:
            st = os.stat(pth)
        except OSError:
            continue
        if (st.st_dev, st.st_ino) in ignore:
            continue
        if me is not None:
            try:
                t = tagio.read(pth)
                n_ = _disc_no(str((t.get("discnumber") or [""])[0]))
                lay_ = _layer_label(str((t.get("media") or [""])[0]))
                mine_ = {l_ for d_, l_ in slots if d_ == n_}
                if n_ is not None and mine_ and lay_ not in mine_ and _same_pressing(me, _ids_of(t)):
                    continue
            except Exception:
                pass
        return True
    return False


def _set_total(prop) -> int:
    """DSC-12: the release's disc count as this album is tagged with it (MED-17: its audio discs;
    MED-22: its physical discs), 0 when not told."""
    n = 0
    for t in prop.targets or ():
        for k in ("totaldiscs", "disctotal"):
            v = str((_vals(t.get(k)) or [""])[0]).strip()
            if v.isdigit():
                n = max(n, int(v))
    return n


def _proven(prop) -> bool:
    """DSC-12: an album proven exactly - its pressing of the tier "proven" (pressing_tier_of): never a pick only
    the closest of pressings alike (guessed_pick), a tie-break's guess or suggestion, a pressing PRS-1 inferred
    from the copy's clues (review 2026-12-06: an inference is no proof anywhere - SET-0, MOV-5b, WAT-2,
    DSC-12 -, also when a later run keeps it from the files' own IDs), album known."""
    return prop.status == "identified" and tier_of(prop) == "exact" and _code_proven(prop) \
        and not getattr(prop, "held", "")   # (DSC-12a: a held box disc)


def _code_proven(prop) -> bool:
    """PRF-1 / REL-2: the pressing written is your copy's by its own code - "proven", or "catalogue"
    when your catalogue number names this release alone (not a pick among several carriers of a
    code: a guess, TIE-1)."""
    t = pressing_tier_of(prop)
    return t == "proven" or (t == "catalogue" and not getattr(prop, "guessed", None))


def _beside_siblings(prop) -> str:
    """SET-0: the name of a music folder beside this album's folder - in the same parent, not this
    album's own and not holding it - or "": the album's folder is one of a set of folders (a box's
    albums or discs), and a disc of it alone is never taken out of them. Only names are listed;
    each sibling is looked into two levels deep at most, for music."""
    src = Path(prop.source_dir)
    mine = {Path(f).parent for f in prop.files or ()} | {src}
    parent = src.parent
    if parent == src:
        return ""
    import engine as _engine
    artist = next((str(v) for t in prop.targets or () for k in ("albumartist", "artist")
                   for v in _vals(t.get(k)) if str(v).strip()), "")
    if artist and _engine._artist_folder(parent, artist):
        return ""                         # (an artist's folder holds its albums, not one set's discs)

    def has_music(d: Path, depth=2) -> bool:
        subs = []
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    if e.is_file(follow_symlinks=False) and Path(e.name).suffix.lower() in AUDIO_EXT:
                        return True
                    if depth > 1 and e.is_dir(follow_symlinks=False):
                        subs.append(Path(e.path))
        except OSError:
            return False
        return any(has_music(s, depth - 1) for s in subs)
    try:
        with os.scandir(parent) as it:
            kids = sorted(Path(e.path) for e in it if e.is_dir(follow_symlinks=False) and not e.name.startswith("."))
    except OSError:
        return ""
    for k in kids:
        if k in mine or k in src.parents or any(k in m.parents for m in mine):
            continue
        if has_music(k):
            return k.name
    return ""


def _in_box_folder(prop) -> bool:
    """SET-0: the album's folder is in a folder whose name says box beyond doubt
    (engine.strong_box_name: "TheCompleteColumbiaAlbumCollection", "... Box Set", "19CD"; never a
    bare "Box" or "JukeBox"): one of a box's albums."""
    src = Path(prop.source_dir)
    if src.parent == src:
        return False
    import engine as _engine
    return _engine.strong_box_name(src.parent.name)


def _unproven_set_part(prop) -> bool:
    """WAT-2 (review 2026-12-06): an album not proven exactly (_proven) that may be part of a set -
    tagged with fewer discs than its release has, or a folder beside other music folders in a
    parent named as a set or a box: the watcher's file_tagged never files it unasked (the SET-0
    holds before it judge exact albums; this one could be a box's disc filed apart)."""
    if _proven(prop):
        return False
    total = _set_total(prop)
    mine = {d[0] if isinstance(d, tuple) else d for d in _prop_discs(prop)}
    if total >= 2 and len(mine) < total:
        return True
    return bool((_set_like_parent(prop) or _in_box_folder(prop)) and _beside_siblings(prop))


def _set_like_parent(prop) -> bool:
    """SET-0: the album's parent folder is named as a set - a box beyond doubt, an album ("2013 -
    The Original Mono Recordings"), or the release's own title - never a downloads, genre,
    label or "Compilations" folder: only there are the folders beside it the set's other discs."""
    src = Path(prop.source_dir)
    parent = src.parent
    if parent == src:
        return False
    import engine as _engine
    if _engine.strong_box_name(parent.name) or _engine._ALBUM_FOLDER_NAME.match(parent.name):
        return True
    title = next((str(v) for t in prop.targets or () for v in _vals(t.get("album")) if str(v).strip()), "")
    return bool(title) and _engine._names_release(parent.name, title)


def _album_tops(prop) -> set:
    """SET-0: the folders an album is made of - its own folder, the album folders a set joined
    into it (SET-1, DSC-10, DSC-11: its source folder is then their parent) and the folders
    right below its own that its files are in - each looked at against its siblings."""
    src = Path(prop.source_dir)
    tops = {src}
    for m in getattr(prop, "set_members", None) or ():
        if getattr(m, "folder", None) is not None:
            tops.add(Path(m.folder))
    tops |= {Path(x) for x in getattr(prop, "one_release_folders", None) or ()}
    for f in prop.files or ():
        d = Path(f).parent
        if d != src and src in d.parents:
            tops.add(src / d.relative_to(src).parts[0])
    return tops


def _held_by_ties(prop) -> list:
    """DSC-12 / SET-0 (decision 52): the disc positions of this album's release that the folders
    beside its own hold, by the local index's best hypothesis holding this album's folder with them
    (engine.index_kid_sets: every disc's track lengths) - only when that hypothesis's release is
    this album's own (its MusicBrainz ID): those discs are not missing, only beside it. [] without an
    index, or when the index's release is another."""
    import engine as _engine
    ids = _release_ids(prop)
    tops = _album_tops(prop)
    held = set()
    for t in sorted(tops):
        if t.parent == t:
            continue
        try:
            hyps = _engine.index_kid_sets(t.parent)
        except Exception:                                # noqa: BLE001 - no index: nothing held
            hyps = []
        for h in hyps:
            kids = {Path(k): v for k, v in (h.get("kids") or {}).items()}
            if t in kids and f"musicbrainz:{h.get('gid')}" in ids:
                held |= {p for k, ps in kids.items() if k not in tops and _tagged_as(k, ps) for p in ps}
                break
    return sorted(held)


def _tagged_as(folder, positions) -> bool:
    """(_held_by_ties) FOLDER's audio files' own disc numbers, where they have one, are among
    POSITIONS: the index placed it by track lengths alone, which two discs of one release can share
    (a second copy of disc 1 beside it is no disc 2). Unreadable: not counted."""
    try:
        files = [f for f in Path(folder).rglob("*") if f.suffix.lower() in AUDIO_EXT and f.is_file()]
        nos = set()
        for f in files:
            nos |= _disc_nos(_vals((ex.read_meta(f) or {}).get("discnumber")))
    except Exception:                                    # noqa: BLE001 - not read: not held
        return False
    return bool(files) and nos <= set(positions)


def set_ties(prop, planned=None) -> set:
    """SET-0 (ARCHITECTURE_V2 3.5, 3.6): the folders beside this album's that the plan-wide check
    (_sets_split) would tie it to by content - one release of the index holding them together
    (engine.index_families), or holding them and this album each an album of its own
    (engine.index_loose_ties) - and that are no album of this plan (PLANNED: the folders of the
    plan's albums, _album_tops; this album's own when None). The watcher plans them with it. An album
    no proof files that may be a missing disc of a named box is tied to its folders, and the box's own
    folders to every such folder (engine.index_named_sets: decision 39)."""
    import engine as _engine
    tops = _album_tops(prop)
    proven = _proven(prop)
    out = set()
    for t in sorted(tops):
        if t.parent == t:
            continue
        try:
            got = (_engine.index_families(t.parent).get(t) or set()) | \
                (_engine.index_loose_ties(t.parent).get(t) or set())
            # (decision 39: a named box's - its own folder plans every folder that may be a missing disc
            # with it, whatever proved them, _sets_split's matching deciding; such a folder no proof
            # files plans the box's own folders with it)
            for st in _engine.index_named_sets(t.parent):
                if t in st["own"]:
                    got |= set(st["own"]) | set(st["fits"])
                elif t in st["fits"] and not proven:
                    got |= set(st["own"])
        except Exception:                                # noqa: BLE001 - no index: no tie
            got = set()
        out |= got
    return out - tops - set(planned or ())


def _kept_in_set(prop, whole_here=False, unresolved=False, planned=None) -> str:
    """SET-0, the one check: the name of a folder beside this album's that it belongs with - so it
    is never taken out alone - or "". First by content: the local release index finds one release
    (three discs or more) that holds this album's folder together with that one (engine.index_ties;
    names play no part; the name comes back prefixed with NUL) - or, for a folder that is no album
    of this plan (PLANNED: the plan's album folders), any tie the plan-wide check makes (set_ties:
    a two-disc set, an original-albums box, a partial box of albums of their own): planned one
    album at a time (the watcher), no album of a tied tree is filed alone. Without such an answer,
    by names: some discs only of a bigger release, or any album of a box beyond doubt, in a folder
    named as a set (_set_like_parent). An album joined of several folders (SET-1's two-disc release
    found inside a 55-disc box) is looked at folder by folder (_album_tops): one tied to a folder
    outside it keeps the whole album where it is."""
    src = Path(prop.source_dir)
    if src.parent == src:
        return ""
    import engine as _engine
    tops = _album_tops(prop)
    for t in sorted(tops):
        if t.parent == t:
            continue
        tied = (_engine.index_ties(t.parent).get(t) or set()) - tops
        if tied:
            return "\x00" + sorted(x.name for x in tied)[0]
    outside = set_ties(prop, planned)
    if outside:
        return "\x00" + sorted(x.name for x in outside)[0]
    if unresolved:
        return ""
    if ((_lone_discs(prop, True) and not whole_here) or _in_box_folder(prop)) and _set_like_parent(prop) and \
            not _files_name_release(prop):
        return _beside_siblings(prop)
    return ""


def _code_fold(s) -> str:
    """(a code compared without spaces, dashes, dots or case)"""
    return re.sub(r"[\s\-_./]", "", str(s or "")).lower()


def _files_name_release(prop) -> bool:
    """SET-0: the files' own tags already carry this release's ID, barcode or catalogue number (a
    set filed before, looked at again): no new decision takes a disc out of its set. Never for a pressing only
    inferred or guessed: the IDs a TagMender job wrote of it are its own guess read back, no proof (REP-1)."""
    if not _code_proven(prop):
        return False
    mine = {_code_fold(getattr(prop, "release_id", ""))} - {""}
    for t in prop.targets or ():
        for k in ("barcode", "catalognumber", "musicbrainz_albumid"):
            mine |= {_code_fold(x) for x in _vals(t.get(k)) if str(x).strip()}
    for f in list(prop.files or ())[:3]:
        try:
            m = ex.read_meta(f)
        except Exception:                                # noqa: BLE001 - unreadable: no evidence
            continue
        for k in ("musicbrainz_albumid", "discogs_release_id", "barcode", "catalognumber"):
            if {_code_fold(x) for x in (m.get(k) or ())} & mine:
                return True
    return False


_DISC_FOLDER_NUMBER = re.compile(r"^(?:cd|disc|disk)\s*[-_.]?\s*0*(\d{1,3})\s*$", re.I)    # (a bare disc folder)


def _disc_folder_moves(entry, targets=None, proven=True) -> None:
    """DSC-19: an album tagged where it is whose files sit in disc folders ("Disc 1", "Disc 2",
    "Disc 3"), matched exactly (proven: plan._proven), the release putting a file on another disc
    than its folder names (Umphrey's McGee - Red Rocks 2016: folders of 8, 5 and 4 tracks from an
    earlier split, the release's discs 8, 7 and 2 - "August" and "Hurt Bird Bath" disc 2 tracks 6
    and 7, in "Disc 3"). A folder keeping other tracks: each such file moves into the album's
    folder of its disc beside it (its rip log and cue stay with the tracks that stay). A folder
    whose every track goes to one other disc: a swap - only when that disc's folder's every track
    comes the other way, and then each folder's every file (its rip log, cue sheet and scans
    too: the TOC evidence goes with its audio) moves into the other, no name in both; otherwise
    nothing moves and the notes say so. No folder of that disc, or its name taken there: the file
    stays, said in the notes. Only where the folders are the discs - bare disc folders numbered 1
    to N, N the release's disc total: albums filed by the records they were (DSC-18, "Disc 1" ..
    "Disc 7" of a 4-CD set) stay in their folders."""
    if not proven:
        return
    stay = []
    nums, totals = set(), set()
    for fe in entry.get("files") or ():
        m = _DISC_FOLDER_NUMBER.match(Path(fe["src"]).parent.name)
        if not m:
            return
        nums.add(int(m[1]))
        t = (targets or {}).get(Path(fe["src"])) or (targets or {}).get(str(fe["src"])) or {}
        total = str((_vals(t.get("totaldiscs")) or _vals((fe.get("changes") or {}).get("totaldiscs")) or [""])[0])
        if total.strip().isdigit():
            totals.add(int(total))
    if len(totals) != 1 or nums != set(range(1, next(iter(totals)) + 1)):
        return
    notes = entry.setdefault("notes", [])
    folder_of = {}                                    # disc number -> its folder
    for fe in entry.get("files") or ():
        src = Path(fe["src"])
        folder_of.setdefault(int(_DISC_FOLDER_NUMBER.match(src.parent.name)[1]), src.parent)

    def new_disc(fe):
        t = (targets or {}).get(Path(fe["src"])) or (targets or {}).get(str(fe["src"])) or {}
        v = str((_vals((fe.get("changes") or {}).get("discnumber")) or _vals(t.get("discnumber")) or [""])[0])
        v = v.partition("/")[0].strip().lstrip("0")
        return int(v) if v.isdigit() else None

    by_folder = {}
    for fe in entry.get("files") or ():
        if fe.get("op") not in ("tag", "none") or fe.get("dst") != fe.get("src"):
            continue
        by_folder.setdefault(Path(fe["src"]).parent, []).append(fe)
    number = {d: int(_DISC_FOLDER_NUMBER.match(d.name)[1]) for d in by_folder}
    goes = {d: {new_disc(fe) for fe in fes} for d, fes in by_folder.items()}
    whole = {d: next(iter(g)) for d, g in goes.items()
             if len(g) == 1 and None not in g and next(iter(g)) != number[d]}
    swapped = set()
    for d, m in whole.items():
        if d in swapped:
            continue
        e = folder_of.get(m)
        if e is None or whole.get(e) != number[d]:
            notes.append(f"the release puts every track of {d.name} on disc {m}, but {e.name if e else 'no folder'} "
                         "does not come the other way: left as it is (DSC-19)")
            swapped.add(d)
            continue
        try:
            here, there = sorted(d.iterdir()), sorted(e.iterdir())
        except OSError:
            continue
        if {q.name for q in here} & {q.name for q in there} or any(q.is_dir() for q in here + there):
            notes.append(f"the release swaps discs {number[d]} and {m} ({d.name}, {e.name}), but files of one "
                         "name are in both: rename the two folders (DSC-19)")
            swapped |= {d, e}
            continue
        audio = {str(fe["src"]): fe for fe in by_folder[d] + by_folder[e]}
        for src_dir, dst_dir, items in ((d, e, here), (e, d, there)):
            for q in items:
                fe = audio.get(str(q))
                if fe is not None:
                    fe["dst"], fe["op"] = str(dst_dir / q.name), "move"
                else:
                    entry.setdefault("companions", []).append(
                        {"src": str(q), "dst": str(dst_dir / q.name), "op": "move", "fingerprint": _fp(q)})
        notes.append(f"{d.name} and {e.name} hold each other's disc of the release: their files swapped, "
                     "rip logs and cue sheets with them (DSC-19)")
        swapped |= {d, e}
    for d, fes in by_folder.items():
        if d in whole:
            continue                                   # (a whole folder: swapped or left above)
        for fe in fes:
            new = new_disc(fe)
            if new is None or new == number[d]:
                continue
            src = Path(fe["src"])
            home = folder_of.get(new)
            dst = home / src.name if home else None
            if not dst or dst.exists() or any(str(dst) == str(x.get("dst")) for x in entry.get("files") or ()):
                stay.append(f"{src.parent.name}/{src.name} (disc {new})")
                continue
            fe["dst"], fe["op"] = str(dst), "move"
            notes.append(f"{src.parent.name}/{src.name} is disc {new} of the release: moved into {home.name} (DSC-19)")
    if stay:
        notes.append("the release puts these files on another disc than their folder "
                     "names, and no folder of that disc is beside it: " + ", ".join(stay))


def _lone_discs(prop, any_pressing=False) -> bool:
    """DSC-12: an album proven exactly (_proven) that brings some discs only of a release of two or more.
    ANY_PRESSING (SET-0): an album identified exactly whatever its pressing's tier - a disc whose pressing is
    inferred or guessed is kept in its set as one proven is."""
    if not (_proven(prop) if not any_pressing else
            (prop.status == "identified" and tier_of(prop) == "exact" and not getattr(prop, "held", ""))):
        return False
    total = _set_total(prop)
    mine = {d for d in _prop_discs(prop) if not isinstance(d, tuple)} | \
        {d[0] for d in _prop_discs(prop) if isinstance(d, tuple)}
    return total >= 2 and len(mine) < total


def _sets_missing(albums):
    """DSC-12: an album of some discs of a release (disc 1 of 2 alone) is filed as the whole
    release and listed for your attention ("attention"), never held: the discs of the release not
    there yet - neither in its album folder nor brought by another album of this plan joining
    it, nor in a folder beside it that SET-0 keeps it with (set_kept "held", decision 52) - and an
    album of the same title of another pressing filed beside it."""
    for a in albums:
        ds = a.get("disc_set")
        if a.get("status") not in ("ready", "unchanged") or (not ds and not a.get("other_pressing")):
            continue
        words = []
        if ds:
            # (decision 52: and the discs the folders SET-0 holds it with hold - _held_by_ties)
            have = set(ds.get("have") or ()) | set((a.get("set_kept") or {}).get("held") or ())
            for b in albums:
                db_ = b.get("disc_set")
                if b is not a and db_ and b.get("status") in ("ready", "unchanged") and \
                        fnm.fold(db_["folder"]) == fnm.fold(ds["folder"]) and set(db_["ids"]) & set(ds["ids"]):
                    have |= set(db_.get("have") or ())
            gone = [n for n in range(1, int(ds["total"]) + 1) if n not in have and n not in set(ds.get("video") or ())]
            if gone:
                import match_core as _mc
                words.append(f"disc{'s' if len(gone) > 1 else ''} {_mc.compact_numbers(gone)} missing")
        if a.get("other_pressing"):
            mine = sorted(set((a.get("disc_set") or {}).get("have") or ()))
            nums = ", ".join(map(str, mine)) or "1"
            words.append(f"disc{'s' if len(mine) > 1 else ''} {nums} of another pressing of an album you have "
                         f"('{Path(a['other_pressing']).name}'): kept apart")
        if words:
            a["attention"] = list(dict.fromkeys(list(a.get("attention") or []) + words))
            for w in words:
                note = f"{w} (DSC-12)"
                if note not in a["notes"]:
                    a["notes"].append(note)


def _layer_label(media) -> str:
    import mb_tags
    return mb_tags.layer_label(media)


def _is_layer(media) -> bool:
    """MED-22c: the medium is one layer of a hybrid SACD or one area of an SACD listed apart."""
    import mb_tags
    return bool(mb_tags._layer_kind(media)[1])


_LAYER_DIR = re.compile(r"\(SACD(?: Stereo| Multichannel)?\)\s*$", re.I)


def _layer_dir(dst: Path, label: str, disc, compat, disc_level=None) -> Path:
    """MED-22c: the folder of an SACD layer's copy of a disc, beside the CD layer's: the disc
    folder the naming made with the layer named after it ("Disc 01" -> "Disc 01 (SACD Stereo)",
    "Piano Man - Disc 1" -> "Piano Man - Disc 1 (SACD Stereo)"), or - the naming making none (one
    disc, a flat script) - such a folder inside the one it made. disc_level: whether the folder
    holding dst is the naming's disc folder (another disc number names it otherwise); None: by
    its name alone ("Disc 01")."""
    n = _disc_no((_vals(disc) or ["1"])[0]) or 1
    own = dst.parent.name
    is_disc = bool(_DISC_NAME.match(own)) if disc_level is None else bool(disc_level)
    name = fnm.safe_component(f"{own} ({label})" if is_disc else f"Disc {n:02d} ({label})", compat)
    return (dst.parent.with_name(name) if is_disc else dst.parent / name) / dst.name


def _version_folder(d: Path) -> bool:
    """A folder named after a channel layout ("2.0", "5.1", "Stereo") or an SACD layer's
    (MED-22c: "Disc 01 (SACD Stereo)")."""
    import match_core as mc
    return bool(mc.parse_version(d.name)) or bool(_LAYER_DIR.search(d.name))


def _layer_of(t) -> tuple:
    """MED-22c: (disc number, medium) of a target: what one folder may hold of one disc."""
    t = t or {}
    return (_disc_no((_vals(t.get("discnumber")) or ["1"])[0]),
            str((_vals(t.get("media")) or [""])[0]), str((_vals(t.get("~layer")) or [""])[0]))


def _mixed_layers(files, targets) -> list:
    """MED-22c: the folders this plan would fill with two layers (or other media) of one disc -
    a hybrid SACD's CD layer and its SACD layer, its stereo and its multichannel layer: never
    one folder (each layer's copy has its own, "Disc 01 (SACD Stereo)"). files: the plan's
    entries (src, dst); targets: {source path: its tags}."""
    seen = {}
    for fe in files:
        if not fe.get("dst"):
            continue
        disc, media, layer = _layer_of(targets.get(fe.get("copy_of") or fe["src"]))
        seen.setdefault((os.path.dirname(fe["dst"]), disc), set()).add((media, layer))
    return sorted({d for (d, _n), kinds in seen.items() if len(kinds) > 1})


def _copy_layer(src, t) -> str:
    """MED-22c: which layer of its disc a file is a copy of - "" for a CD layer's or any plain
    disc's copy, else "stereo", "multichannel" or "sacd": as its target names it ("~layer", a
    layer's media), else as its own files do (their media or SACD_AREA tag, else their folder's
    "(SACD Stereo)"), whatever the release says (a release listing the disc once names none). The
    folder's label is asked before the tags are read; Planner._layers_apart asks only for folders
    two albums of the plan fill."""
    import match_core as mc
    import mb_tags
    t = t or {}
    lay = str((_vals(t.get("~layer")) or [""])[0]).casefold()
    kind = mb_tags._layer_kind(str((_vals(t.get("media")) or [""])[0]))[1]
    if not lay and kind in ("", "cd"):
        got = _LAYER_DIR.search(Path(str(src)).parent.name)
        lay = got.group(0).casefold() if got else ""
    if not lay and kind in ("", "cd"):
        try:
            m = ex.read_meta(src) or {}
        except Exception:
            m = {}
        kind = mb_tags._layer_kind(str((m.get("media") or [""])[0]))[1]
        if kind in ("", "cd"):
            kind = mc.layout_of_channels(0, (m.get("sacd_area") or [""])[0]) or ""
    if lay:
        kind = "stereo" if "stereo" in lay else "multichannel" if "multi" in lay else "sacd"
    return "" if kind in ("", "cd") else kind


def _layer_there(folder: str, me: frozenset, disc, media: str, ignore: set) -> bool:
    """MED-22c: FOLDER already holds, on disk and outside this plan, music tagged as this release
    (a release ID shared) on disc DISC from another medium than MEDIA - another layer of the disc
    (a CD layer's "Disc 01" for an SACD layer's files): never filed into it."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return False
    for n in names:
        pth = os.path.join(folder, n)
        if Path(n).suffix.lower() not in AUDIO_EXT or n.startswith("."):
            continue
        try:
            st = os.stat(pth)
            if pth in ignore or (st.st_dev, st.st_ino) in ignore:
                continue
            t = tagio.read(pth)
        except Exception:
            continue
        if _ids_of(t) & me and _disc_no((t.get("discnumber") or ["1"])[0]) == disc and \
                str((t.get("media") or [""])[0]) != media:
            return True
    return False


def _named_after_album(folder, prop) -> bool:
    """MOV-3: the folder's name holds the album's title as a whole word or words (without the
    script's edition marks: "3 [HD]" is "3"), and - for a title of one word ("3", "Music", "Live") -
    a year right beside it ("2016 - 3 [SACD DSD64 24bit 352khz]", "Music (2000)") or the album's
    artist ("Popol Vuh - Sing"); never "Downloads", "Music 2020" nor "Rips 2019 Vol 3"."""
    t = (prop.targets or [{}])[0]
    name = Path(folder).name

    def words(x):
        return " ".join(re.findall(r"\w+", fnm.fold(str(x or ""))))
    have = words(name)

    def has(x):
        w = words(x)
        return bool(w) and re.search(rf"(?<!\w){re.escape(w)}(?!\w)", have) is not None
    full = str((t.get("album") or [""])[0]).strip()
    title = full
    while re.search(r"\s*[\[(][^\])]*[\])]\s*$", title):        # ("3 [HD]": the script's edition marks)
        title = re.sub(r"\s*[\[(][^\])]*[\])]\s*$", "", title)
    title = title.strip() or full
    if not has(title):
        return False
    if len(words(title).split()) >= 2:
        return True
    w = re.escape(words(title))
    beside = rf"^(?:19|20)\d\d\s+{w}(?!\w)|(?<!\w){w}\s+(?:19|20)\d\d$"   # (on the folded words)
    if re.search(beside, have) and (re.match(r"^\s*(?:19|20)\d\d\s*[-\u2013.]", name)
                                   or re.search(r"[\[(]\s*(?:19|20)\d\d\s*[\])]\s*$", name)):
        return True
    mine = _loose_key(name, True)
    return any(_loose_key(a, True) and _loose_key(a, True) in mine
               for k in ("albumartist", "artist") for a in t.get(k) or ())


def _from_album_folder(comps, names, compat) -> list:
    """The naming's path components from the album's own folder down: ["Artist", "1994 - Album
    (Remaster 2024)", "01 Title"] -> the last two (a version split beside the folder it was
    in). The album's folder is the last one named after the album (a disc folder below it
    aside); else the file's own folder."""
    album = str((names.get("album") or [""])[0])
    want = fnm.fold(fnm.safe_component(album, compat))[:12] if album else ""
    last = len(comps) - 2
    if last >= 1 and _DISC_NAME.match(comps[last]):
        last -= 1
    for i in range(last, -1, -1):
        if want and want in fnm.fold(comps[i]):
            return list(comps[i:])
    return list(comps[max(last, 0):])


def _names_in(path: Path, files) -> bool:
    """Whether a text file (a cue sheet, a playlist, a rip log) names any of these files."""
    try:
        data = path.read_bytes()[:2_000_000]
    except OSError:
        return False
    text = data.decode("utf-8", "replace")
    alt = data.decode("latin-1")
    return any(Path(f).name in text or Path(f).name in alt for f in files)


TEXT_SIDES = CUE_LIKE | {".log", ".txt", ".accurip", ".md5", ".ffp", ".sfv"}


def _split_companions(vsplit, pairs: dict, profile, op, extra=()):
    """([(companion, destination)], note, {companion: operation}) of one version of a split
    (engine._versions_split): the non-audio files of the folder it was found in, as
    _companions finds them, sorted out between the versions -
      - in a folder holding only this version's music (its disc folder), or named after
        one of its tracks ("01 a.lrc"): this version's, moved with it;
      - in a folder holding only the other version's music: left for that one;
      - in a folder holding both, a cue sheet, playlist or rip log naming only this
        version's files is this version's; one naming both stays where it is;
      - the rest (the set's cover, Scans/, a log naming no file) is shared: copied to each
        version, moved with the last (so the folder empties).
    Each goes to the same place relative to where this version's music lands."""
    exts = {e.lower() for e in profile["companions"]} | set(extra)
    top = Path(vsplit["of"])
    mine = {Path(k) for k in pairs}
    others = {Path(f) for f in vsplit.get("others") or []}
    last = int(vsplit.get("index", 0)) == int(vsplit.get("count", 1)) - 1
    shared_op = op if (last and op == "move") else "copy"
    dsts = [Path(v) for v in pairs.values()]
    album_dir = Path(os.path.commonpath([str(d.parent) for d in dsts]))
    if _DISC_NAME.match(album_dir.name):
        album_dir = album_dir.parent
    mine_dirs = {f.parent for f in mine} | {Path(d) for d in vsplit.get("own_dirs") or []}
    their_dirs = {f.parent for f in others}
    by_stem = {(Path(k).parent, Path(k).stem): Path(v) for k, v in pairs.items()}
    their_stems = {(f.parent, f.stem) for f in others}
    compat = (profile.get("filenames") or {}).get("compat", "windows")
    # (a version from several disc folders: each disc's own log, cue and cover go to the disc
    # folder its tracks go to, not all to the album's)
    dmap = {}
    for k, v in pairs.items():
        dmap.setdefault(Path(k).parent, set()).add(Path(v).parent)
    dmap = {d: next(iter(ds)) for d, ds in dmap.items() if len(ds) == 1} if len(dmap) > 1 else {}

    def owner(d):
        """mine | theirs | both | shared: whose music the folder (or the nearest above it) holds."""
        q = d
        while True:
            m, t = q in mine_dirs, q in their_dirs and q not in {Path(x) for x in vsplit.get("own_dirs") or []}
            if m or t:
                return "both" if (m and t) else "mine" if m else "theirs"
            if q == top or q == q.parent:
                return "shared"
            q = q.parent

    def anchor(d):
        q = d
        while q not in mine_dirs and q != top and q != q.parent:
            q = q.parent
        return q
    out, how, notes, own_dst = [], {}, [], set()
    for dirpath, dirs, names in os.walk(top):
        d = Path(dirpath)
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and not (d / x).is_symlink())
        here = [d / n for n in names if not n.startswith(".")]
        music = [x for x in here if x.suffix.lower() in AUDIO_EXT]
        if any(x not in mine and x not in others for x in music):
            if d != top:
                dirs[:] = []                              # another album's folder: left alone
            continue
        kind = owner(d)
        if kind == "theirs":
            dirs[:] = []
            continue
        for c in sorted(here):
            if c.is_symlink() or not c.is_file() or c.suffix.lower() in AUDIO_EXT:
                continue
            if music and c.suffix.lower() not in exts:
                continue
            track = by_stem.get((d, c.stem))
            if track is not None:                          # "01 a.lrc" goes with "01 a.flac"
                out.append((c, track.with_name(track.stem + c.suffix)))
                own_dst.add(out[-1][1])
                continue
            if (d, c.stem) in their_stems:
                continue
            ours = kind == "mine"
            if kind == "both" and c.suffix.lower() in TEXT_SIDES:
                a, b = _names_in(c, mine), _names_in(c, others)
                if a and b:
                    notes.append(f"{c.name} names files of both versions: it stays where it is")
                    continue
                if b:
                    continue
                ours = a
            base = anchor(d)
            home = dmap.get(base, album_dir)
            want = home.joinpath(*[fnm.safe_component(x, compat) for x in d.relative_to(base).parts]) / c.name \
                if base != d else home / c.name
            if not ours and want in own_dst:
                continue                                   # (this version's own file of that name goes there)
            out.append((c, want))
            if ours:
                own_dst.add(want)
            else:
                how[c] = shared_op
    out = [(c, w) for c, w in out if c not in how or w not in own_dst]
    return out, "; ".join(notes), how


_TAKEN = re.compile(r" ~[0-9a-f]{4}(?=\.[^.]+$)")


def _rips_apart(of, group):
    """VIN-7: the copies of a folder that held two rips of one record. The notes, pictures and
    other files both rips share go with the first copy only - never copied (one file, one
    place); the others get a note saying where they went. A copy whose folder name is another
    copy's (no ripper or year ripped tells them apart) is tagged where it is (MOV-4): it stays in
    the folder it was found in, its files named there as the naming names them."""
    group.sort(key=lambda a: int(a["split"].get("index") or 0))
    first = group[0]
    owners = _rip_owners(of, group)
    for k, a in enumerate(group):
        mine = [c for c in a.get("companions") or () if owners.get(c["src"], 0) == k]
        theirs = [c for c in a.get("companions") or () if owners.get(c["src"], 0) != k]
        if owners and theirs:
            a["companions"] = mine
            a["notes"].append("the scans of the other rip (" + ", ".join(sorted({str(Path(c["src"]).parent.relative_to(of))
                                                                                  for c in theirs})) + ") go with it")
        for c in mine:
            if c.get("shared") and c["op"] == "copy":
                c["op"] = "move"
    took = {c["src"] for c in first.get("companions") or ()}
    seen = {fnm.fold(first["split"].get("folder") or "")}
    for a in group[1:]:
        gone = [c for c in a.get("companions") or () if c["src"] in took or (c.get("shared") and c["src"] not in owners)]
        if gone:
            a["companions"] = [c for c in a["companions"] if c not in gone]
            a["notes"].append("the files both rips shared (" + ", ".join(sorted(Path(c["src"]).name for c in gone))
                              + ") go with the first copy, " + Path(first["split"].get("folder") or of).name)
        folder = fnm.fold(a["split"].get("folder") or "")
        if folder in seen and a["status"] in ("ready", "unchanged"):
            for fe in a["files"]:
                fe["dst"] = str(Path(of) / _TAKEN.sub("", Path(fe["dst"]).name))
            for c in a.get("companions") or ():
                if c["op"] in ("move", "copy"):
                    c["op"], c["dst"] = "none", c["src"]
            a["split"]["folder"] = str(of)
            a["notes"] = [n for n in a["notes"] if " is taken; using " not in n]
            a["notes"].append("another copy of this release takes the folder this one would be named into: "
                              "this one is tagged where it is, in the folder it was found in (MOV-4)")
        seen.add(fnm.fold(a["split"].get("folder") or ""))


_SCAN_IMAGE = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".gif")
_COMMON_RIP_WORDS = {"original", "pressing", "vinyl", "rip", "ripped", "first", "press", "edition", "records",
                     "record", "notes", "posted", "master", "final", "transfer"}


def _scan_sets(of, srcs) -> dict:
    """VIN-7: the scan folders of a folder that held two rips: {set folder: [its files]} - a folder
    of pictures below OF, and a folder of pictures nested in it ("covers/" and "covers/covers/",
    its own sub-folders with it: "covers/covers/spectr/") is a set of its own. Files at OF's top
    belong to no set."""
    of = Path(of)
    pics = {Path(x).parent for x in srcs if Path(x).suffix.lower() in _SCAN_IMAGE and Path(x).parent != of}
    sets = {}
    for x in srcs:
        d = Path(x).parent
        if d == of:
            continue
        chain = [p for p in reversed(d.parents) if of in p.parents] + [d]
        roots = [p for p in chain if p in pics]
        if not roots:
            continue
        root = roots[0]
        nested = [p for p in roots[1:] if p.parent == root]
        sets.setdefault(nested[0] if nested else root, []).append(x)
    return sets


def _rip_owners(of, group) -> dict:
    """VIN-7: {companion file: the rip it goes with} - each of exactly two scan sets (_scan_sets)
    given to a rip by evidence: a set whose names, notes or scans (OCR: a ripper's watermark,
    "SOLO Ediciones") carry words only one rip's own comment says ("Fran Solo, Ediciones") is
    that rip's; the only other set is the other rip's. {} when that is not clear: everything
    shared stays with the first copy."""
    if len(group) != 2:
        return {}
    srcs = sorted({c["src"] for a in group for c in a.get("companions") or ()})
    sets = _scan_sets(of, srcs)
    if len(sets) != 2:
        return {}
    words = []
    for a in group:
        ws = {w.casefold() for w in re.findall(r"\b(?:[A-Z][a-z]{3,}|[A-Z]{4,})\b", a["split"].get("words") or "")}
        words.append(ws - _COMMON_RIP_WORDS)
    only = [words[0] - words[1], words[1] - words[0]]
    if not any(only):
        return {}
    import vinylrip
    hit = {}
    for root, files in sets.items():
        text = " ".join(Path(f).stem for f in files)
        for f in files:
            if Path(f).suffix.lower() in (".txt", ".nfo") and os.path.getsize(f) < 20000:
                try:
                    text += " " + Path(f).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        low = text.casefold()
        found = {k for k in (0, 1) if any(re.search(rf"\b{re.escape(w)}\b", low) for w in only[k])}
        if not found:
            seen = vinylrip.scan_text([f for f in files if Path(f).suffix.lower() in _SCAN_IMAGE][:3]).casefold()
            found = {k for k in (0, 1) if any(re.search(rf"\b{re.escape(w)}\b", seen) for w in only[k])}
        hit[root] = found
    roots = list(sets)
    told = [r for r in roots if len(hit[r]) == 1]
    if not told or (len(told) == 2 and hit[told[0]] == hit[told[1]]):
        return {}
    k = next(iter(hit[told[0]]))
    other = next(r for r in roots if r != told[0])
    if hit[other] and hit[other] != {1 - k}:
        return {}
    return {**{f: k for f in sets[told[0]]}, **{f: 1 - k for f in sets[other]}}


def _split_together(albums):
    """The versions of one split go together or not at all: when one cannot be planned (a
    conflict, skipped), or two would go to the same folder, none is split."""
    by = {}
    for a in albums:
        if a.get("split"):
            by.setdefault(a["split"]["of"], []).append(a)
    for of, group in by.items():
        if all(a["split"].get("rips") for a in group):
            _rips_apart(of, group)
        folders = [fnm.fold(a["split"].get("folder") or "") for a in group]
        why = ""
        if len(group) < max(int(a["split"].get("count") or 1) for a in group):
            why = "a version of this album is not in this plan"
        elif any(a["status"] not in ("ready", "unchanged") for a in group):
            bad = next(a for a in group if a["status"] not in ("ready", "unchanged"))
            why = (f"version {bad['split']['index'] + 1} cannot be split: "
                   + ("; ".join(bad.get("conflicts") or []) or bad.get("label") or bad["status"]))
        elif len(set(folders)) < len(folders):
            why = "two versions would go to the same folder"
        if not why:
            # (the files each version's run puts in the folder are planned too: the version
            # that stays is renamed onto names the other one held, and that one, run after,
            # must not take them for tracks added since the plan was made)
            for a in group:
                a["split_with"] = list(dict.fromkeys(list(a.get("split_with") or []) + [
                    fe["dst"] for b in group if b is not a for fe in b["files"] if fe.get("dst")]))
            stays = any(os.path.realpath(a["split"].get("folder") or "") == os.path.realpath(of) for a in group)
            if stays and not all(a["split"].get("rips") for a in group):
                # (one version stays in the folder, named as it already is: what the versions
                # share stays there too, copied to the others - never moved away from it)
                for a in group:
                    for c in a["companions"]:
                        if c["op"] == "move" and c.get("shared"):
                            c["op"] = "copy"
            continue
        for a in group:
            if a["status"] in ("ready", "unchanged"):
                a["status"] = "blocked"
                a["conflicts"].append(f"the versions in {of} are split together or not at all: {why}")


# HLD-1 (ARCHITECTURE_V2 1b: holds exist only for filing): the conflicts that are about filing only -
# two layers or versions of a disc into one folder (MED-22c), one release's folders filed apart (DSC-11),
# versions split together or not at all, a Windows path too long. Tagging in place resolves each; a
# destination missing, a tagger script or plugin failing, a link written through or a lossy suspect held
# by quality_action are no filing conflicts and still block.
_FILING_CONFLICT = re.compile(r"\((?:MED-22c|DSC-11)\)|are split together or not at all|"
                              r"too long for Windows' path length|the versions are not split into it")


def _filing_only(conflicts) -> bool:
    """HLD-1: CONFLICTS are there and each is a filing conflict only (_FILING_CONFLICT)."""
    return bool(conflicts) and all(_FILING_CONFLICT.search(str(c)) for c in conflicts)


def _filing_why(conflicts) -> str:
    """HLD-1: the note's words for an album kept where it is for CONFLICTS (no "held for review")."""
    return "; ".join(dict.fromkeys(re.sub(r";? held for review", "", str(c)).strip() for c in conflicts))


def _left_in_place(entry, why) -> None:
    """SET-0: an album the plan would still split, left where it is: its files tagged in place,
    nothing moved or copied (its companions stay too)."""
    for fe in list(entry.get("files") or ()) + list(entry.get("companions") or ()):
        if fe.get("op") in ("copy", "move"):
            fe["dst"] = fe["src"]
            fe["op"] = "tag" if fe.get("changes") else "none"
    entry["notes"] = list(entry.get("notes") or []) + [why + ": tagged in place, not moved (SET-0)"]
    entry["set_kept"] = {"sibling": "", "total": 0}


def _where_filed(entry) -> tuple[set, bool]:
    """(the album folders an album's audio files are filed into, whether some stay where they are)."""
    roots, stays = set(), False
    for fe in entry.get("files") or ():
        src, dst = str(fe.get("src") or ""), fe.get("dst")
        if Path(src).suffix.lower() not in AUDIO_EXT:
            continue
        if fe.get("op") in ("copy", "move") and dst and str(dst) != src:
            d = Path(str(dst)).parent
            while d.parent != d and (_DISC_NAME.match(d.name) or _is_version_name(d.name)):
                d = d.parent                             # (its disc and version folders are the album's)
            roots.add(fnm.fold(str(d)))
        else:
            stays = True
    return roots, stays


def _disc_folders_of_one(roots, prop) -> bool:
    """(_sets_split) ROOTS are folders of one album folder - the naming's own disc folders ("I/CD 1",
    "I/DVD-Video 2"): one folder holds them all, named after the album."""
    album = fnm.fold(next((str(v) for t in prop.targets or () for v in _vals(t.get("album")) if str(v).strip()), ""))
    if not album:
        return False
    tops = {str(Path(r)) if album in fnm.fold(Path(r).name) and Path(r).parent.name and
            album not in fnm.fold(Path(r).parent.name) else str(Path(r).parent) for r in roots}
    return len(tops) == 1 and album in fnm.fold(Path(next(iter(tops))).name)


def _naming_disc_folders(roots, entry) -> bool:
    """(_sets_split) ROOTS are the naming's own disc folders of one album beside each other ("Hits
    CD1", "Hits [Disc 2]"): one name but for the disc, and every file tagged with one album title
    (never discs keeping album titles of their own, "Hits (Disc 1)" and "Live 1985")."""
    stems = {fnm.fold(str(Path(r).parent / (_sibling_stem(Path(r).name) or Path(r).name))) for r in roots}
    titles = set()
    for fe in entry.get("files") or ():
        if Path(str(fe.get("src") or "")).suffix.lower() not in AUDIO_EXT:
            continue
        v = (fe.get("changes") or {}).get("album")
        if v is None:
            try:
                v = ex.read_meta(Path(fe["src"])).get("album")
            except Exception:                            # noqa: BLE001
                v = None
        titles.add(fnm.fold(str((v or [""])[0] if isinstance(v, list) else v or "")))
    return len(stems) == 1 and all(_sibling_stem(Path(r).name) for r in roots) and len(titles) == 1


def _sibling_stem(name) -> str:
    """The album's name of a disc folder the naming made beside it ("Hits CD1", "Hits [Disc 2]"), "" else."""
    try:
        import engine as _engine
        got = _engine.sibling_disc(Path(name))
        return got[0] if got else ""
    except Exception:                                    # noqa: BLE001
        return ""


def _is_version_name(name) -> bool:
    try:
        import match_core as _mc
        return bool(_mc.version_layout(name) or _mc.parse_version(name))
    except Exception:                                    # noqa: BLE001
        return False


def _first_album_tag(prop) -> str:
    """The album tag the album's own files carry (folded; "" when none)."""
    for f in list(prop.files or ())[:2]:
        if Path(str(f)).suffix.lower() not in AUDIO_EXT:
            continue
        try:
            v = str((ex.read_meta(Path(f)).get("album") or [""])[0]).strip()
        except Exception:                                # noqa: BLE001 - unreadable: no evidence
            v = ""
        if v:
            return fnm.fold(v)
    return ""


def _artist_of(prop) -> str:
    """(_sets_split) the album's artist, "" when it cannot be read."""
    try:
        return _album_artist(prop)[0]
    except Exception:                                    # noqa: BLE001 - unreadable: none
        return ""


def _own_artist_tag(prop) -> str:
    """The album artist (else artist) the album's own files carry ("" when none)."""
    for f in list(prop.files or ())[:1]:
        try:
            m = ex.read_meta(Path(f))
            return str((m.get("albumartist") or m.get("artist") or [""])[0])
        except Exception:                                # noqa: BLE001
            return ""
    return ""


def _set_named(folder: Path) -> bool:
    """SET-0: FOLDER is named as one album or box - a box beyond doubt, "2007 - Title", or "X -
    Title" inside a folder named X (its artist's)."""
    import engine as _engine
    name = folder.name
    if _engine.strong_box_name(name) or _engine._ALBUM_FOLDER_NAME.match(name):
        return True
    head, sep, _rest = name.partition(" - ")
    return bool(sep) and fnm.fold(head) == fnm.fold(folder.parent.name)


def _first_disc_tag(prop) -> str:
    """The disc number the album's own files carry ("" when none)."""
    for f in list(prop.files or ())[:1]:
        try:
            return str((ex.read_meta(Path(f)).get("discnumber") or [""])[0]).split("/")[0].strip()
        except Exception:                                # noqa: BLE001
            return ""
    return ""


def _brings_fewer(prop) -> bool:
    """SET-0: an album identified as a release of two discs or more that brings some of them only."""
    if prop.status != "identified":
        return False
    total = _set_total(prop)
    mine = {d[0] if isinstance(d, tuple) else d for d in _prop_discs(prop)}
    return total >= 2 and len(mine) < total


def _sets_split(albums, proposals) -> dict:
    """SET-0, the plan-wide check (ARCHITECTURE_V2 3.5), whatever identified each album: {index of
    an album: why} for the albums the plan would split from those they belong with. Albums belong
    together when they come from one folder (a set planned disc by disc), when the local release
    index holds their folders' discs in one release (engine.index_families: by the discs' track
    lengths, aligned), when their folders are one parent's disc folders ("Disc 1", "CD2", "1" and
    "2"), or when their files carry one album title in sibling folders: such albums are filed into
    one album folder, or all stay where they are. And an album that brings some discs only of a
    release of more is never filed out of a folder whose music it leaves behind.
    The versions of one folder split apart (_split_together's) are no set."""
    import engine as _engine
    n = len(albums)
    up = list(range(n))

    def find(i):
        while up[i] != i:
            up[i] = up[up[i]]
            i = up[i]
        return i

    def join(i, j):
        a, b = find(i), find(j)
        if a != b:
            up[a] = b
    proven = {i for i in range(n) if _proven(proposals[i])}
    # (proven a disc of a release of more: placed by that release - MED-22c's layer, DSC-12's disc -
    # whatever a disc folder beside it the plan could not identify is)
    placed = {i for i in proven if _brings_fewer(proposals[i])}

    def by_names(i, j, named=False):
        # (one folder, names and tags are a prior: two albums each proven are what they are - a
        # set's bonus disc of another release, "The Stranger" tagged on both; two rips of one record)
        # (TAGGED: their files are tagged as one album's different discs - binding even two proven
        # albums: a box's discs each proven its own album; NAMED: the folders name the set)
        if i in placed or j in placed:
            return                                       # (a proven disc of its release: placed by it)
        if named == "tagged" or (not (i in proven and j in proven)):
            join(i, j)
    def tie(ids, named=False):
        # (through one not proven, if any: two proven apart stay apart, each tied to the rest)
        if len(ids) < 2:
            return
        anchor = next((i for i in ids if i not in proven), ids[0])
        for k in ids:
            if k != anchor:
                by_names(anchor, k, named)
    def title_artist_known(ids):
        return all(_own_artist_tag(proposals[i]).strip() for i in ids)
    live = [i for i in range(n) if not albums[i].get("split") and proposals[i].files]
    where = {i: _where_filed(albums[i]) for i in live}
    if not any(w[0] for w in where.values()):
        return {}                                        # (nothing filed: nothing to split)
    by_src, by_top = {}, {}
    loose_pairs = []
    for i in live:
        by_src.setdefault(fnm.fold(str(proposals[i].source_dir)), []).append(i)
        for t in _album_tops(proposals[i]):
            if t.parent != t:
                by_top.setdefault(t.parent, {}).setdefault(t, []).append(i)
    for parent, kids in by_top.items():
        if len(kids) < 2:
            continue
        tie([kids[k][0] for k in kids if _engine.is_disc_dir(k)])     # (a parent's disc folders: one set's)
        numbered = [k for k in kids if re.fullmatch(r"\d{1,3}", k.name)]
        if len(numbered) >= 2 and len(numbered) == len(kids):
            tie([kids[k][0] for k in numbered], named=True)          # ("01" .. "35", one missing: discs)
        titles = {}
        for k, ids in kids.items():
            t = _first_album_tag(proposals[ids[0]])
            if t:
                titles.setdefault((t, fnm.fold(_own_artist_tag(proposals[ids[0]]))), []).append(ids[0])
        for ids in titles.values():                     # (sibling folders tagged as one album's discs)
            nums = [_first_disc_tag(proposals[i]) for i in ids]
            if len(ids) >= 2 and title_artist_known(ids):
                # (one album title and one album artist: one album's - two copies proven each stay
                # apart; each folder its own disc number: one set's discs, whatever proved each)
                tie(ids, named="tagged" if all(nums) and len(set(nums)) == len(nums) else False)
        try:
            fam = _engine.index_families(parent)
        except Exception:                                # noqa: BLE001 - no index: names only
            fam = {}
        for k, others in fam.items():                   # (one release's discs, by their lengths)
            for o in others:
                if k in kids and o in kids:
                    join(kids[k][0], kids[o][0])
        try:
            loose = _engine.index_loose_ties(parent)
        except Exception:                                # noqa: BLE001 - no index: names only
            loose = {}
        for k, others in loose.items():                 # (albums of their own a release holds too)
            for o in others:
                if k in kids and o in kids:
                    loose_pairs.append((kids[k][0], kids[o][0]))
        # (decision 39: a folder named as a release of the index that holds some of its folders is that
        # release's - a box: an album of it no proof files, or one that can be a missing disc of it - a
        # disc whose lengths drifted beyond the index's - is held with them - c0707, c0636, c0469)
        try:
            # (the folders that may be a missing disc: of this plan, no proof filing them - matched to
            # the missing discs after the proven are left out, never first come)
            named = _engine.index_named_ties(
                parent, lambda f, kids=kids: f in kids and not _proven(proposals[kids[f][0]]))
        except Exception:                                # noqa: BLE001 - no index: names only
            named = {}
        for k, (others, own) in named.items():
            for o in others:
                # (an album no proof files is held with them; a proven one only as one of the release's
                # own folders - the box itself - never as a folder that may be a missing disc)
                if k in kids and o in kids and not _proven(proposals[kids[o][0]]) and \
                        (own or not _proven(proposals[kids[k][0]])):
                    join(kids[k][0], kids[o][0])
        stems = {}
        for k, ids in kids.items():                     # ("Album (Disc 1)", "Album (Disc 2)": one set's)
            got = _engine.sibling_disc(k)
            if got:
                stems.setdefault(fnm.fold(got[0]), []).append(ids[0])
        for ids in stems.values():
            tie(ids, named=True)
        # (an album identified as a release of more discs than it brings, whose other discs are a
        # folder beside it by their lengths - the release's, in the index: one set)
        for k, ids in kids.items():
            i = ids[0]
            if not where[i][0] or not _brings_fewer(proposals[i]):
                continue
            gids = [x.split(":", 1)[1] for x in _release_ids(proposals[i]) if x.startswith("musicbrainz:")]
            gids += [str((getattr(proposals[i], "suggested", None) or {}).get("id") or "")]
            gids += [str(c.get("id") or "") for c in (getattr(proposals[i], "candidates", None) or ())[:3]
                     if isinstance(c, dict) and c.get("source") in (None, "mb", "musicbrainz")]
            for kk, jj in kids.items():
                if kk != k and any(g and _engine.release_holds_folder(g, kk) for g in gids):
                    join(i, jj[0])
        # (a folder named as one album or box - "Artist - Title", "2007 - Title", "(5CD Box Set)" -
        # holding album folders, some not identified: none of them is filed on less than proof -
        # it may be one of that set's. Never an inbox, "New folder", "Downloads": no set said)
        mine = [i for ids in kids.values() for i in ids]
        artists = {a for i in mine for a in (_artist_of(proposals[i]),) if a}
        if _set_named(parent) and not any(_engine._artist_folder(parent, a) for a in artists):
            lost = [i for i in mine if proposals[i].status != "identified" or tier_of(proposals[i]) == "partial"]
            unproven = [i for i in mine if where[i][0] and not _proven(proposals[i])]
            for i in lost[:1]:
                for j in unproven:
                    join(i, j)
    out = {}
    groups = {}
    for i in live:
        groups.setdefault(find(i), []).append(i)
    for g in groups.values():
        roots = set().union(*(where[i][0] for i in g))
        if len(g) < 2:
            if len(roots) > 1 and proposals[g[0]].status == "identified" and \
                    not getattr(proposals[g[0]], "one_release_folders", None) and \
                    not _disc_folders_of_one(roots, proposals[g[0]]) and \
                    not _naming_disc_folders(roots, albums[g[0]]):
                # (one album filed into two album folders; DSC-11's albums are its own check's)
                out[g[0]] = (f"one album, which the naming would file into {len(roots)} album folders: "
                             "never split")
            continue
        if roots and (any(where[i][1] for i in g) or len(roots) > 1):
            for i in g:
                out[i] = (f"one set with {len(g) - 1} other album(s) of this plan beside it (by its folders' "
                          "discs, names or tags): filed together or not at all")
    # (albums each a release of their own that one release of the index holds too, most of its
    # discs there - a partial box or its originals, which nothing tells apart: each filed as the
    # album it is, or all where they are - never some filed and the others left behind)
    lup = {i: i for i in live}

    def lfind(i):
        while lup[i] != i:
            lup[i] = lup[lup[i]]
            i = lup[i]
        return i
    for a, b in loose_pairs:
        if a in lup and b in lup:
            lup[lfind(a)] = lfind(b)
    lgroups = {}
    for i in live:
        lgroups.setdefault(lfind(i), []).append(i)
    for g in lgroups.values():
        if len(g) >= 2 and any(where[i][0] for i in g) and any(where[i][1] for i in g):
            for i in g:
                out.setdefault(i, f"one release holds it with {len(g) - 1} other album(s) of this plan beside it "
                                  "(by their discs' track lengths): each filed as its own album or all where "
                                  "they are, never some left behind")
    # (some discs only of a release of more, filed out while music inside its own folder stays)
    # (an album joined of sibling folders - SET-1, DSC-10 - leaving a sibling the plan could not
    # identify: one of the set's, perhaps; the set is not proven whole)
    for i in live:
        fewer = _brings_fewer(proposals[i])
        joined = len(getattr(proposals[i], "set_members", None) or ()) >= 2
        if i in out or not where[i][0] or not (fewer or joined):
            continue
        src = Path(proposals[i].source_dir)
        for j in live:
            if j == i or where[j][0] or not where[j][1]:
                continue
            if not fewer and proposals[j].status == "identified" and tier_of(proposals[j]) != "partial":
                continue
            sj = Path(proposals[j].source_dir)
            if src in sj.parents:                       # (a folder of its own tree left behind)
                out[i] = (f"one release's discs, its folder holding music that stays ('{sj.name}'): the set is "
                          "not proven whole")
                break
    return out


def _album_artist(prop) -> tuple[str, bool]:
    """(the album artist, whether the release is a single): from the release matched, else
    (an unresolved album) from the tracks' own tags."""
    t = prop.targets[0] if prop.targets else {}
    who = (t.get("albumartist") or t.get("artist") or [""])[0] if t else ""
    if not who:
        from engine import _first
        for f in prop.files[:3]:
            m = ex.read_meta(Path(f))
            who = (_first(m, "albumartist") or _first(m, "artist") or "").strip()
            if who:
                break
    single = "single" in [str(x).lower() for x in (t.get("releasetype") or [])]
    return who or "", single


def _holds_other_music(folder: Path, entry, group=None) -> bool:
    """folder - or any folder below it - holds, or will hold, music that is not this album's
    (an artist folder with a loose single and the artist's albums: its folder.jpg is no one
    album's). The same rule the artwork step used to choose the album's covers
    (artwork._other_music). group: every file of the album as found (its second copies too)."""
    import artwork as _artwork
    ours = {fe["src"] for fe in entry["files"]} | {fe["dst"] for fe in entry["files"]} \
        | {s_.get("file") for s_ in entry.get("skipped") or [] if s_.get("file")} | {str(g) for g in group or []}
    return _artwork._other_music(Path(folder), sorted(ours))


def _pulled_small_front(entry, art, looks, p):
    """The front cover the covers folder rule brings beside the music from a folder of scans
    ("covers/Artwork/front.jpg" -> "front.jpg") when it is smaller than artwork.min_px and the
    cover found is larger: its path, for the larger cover to replace it as it moves (as a small
    cover.jpg already beside the music is), else None. Without this, the small one would be
    replaced only by the next plan, so planning again would not be a no-op."""
    a = p["artwork"]
    low = int(a.get("min_px") or 0)
    if a.get("replace", "larger_only") != "larger_only" or low <= 0 or not a.get("files", True):
        return None
    import artwork as _artwork
    homes = {Path(d) for d in looks if d is not None}
    for c in entry["companions"]:
        src, dst = Path(c["src"]), Path(c["dst"])
        if c["op"] not in ("move", "copy") or c.get("tidy") or c.get("rewrite") or \
                dst.parent not in homes or src.parent in homes or dst.suffix.lower() not in IMAGE_EXT:
            continue
        try:
            old, new = _artwork._size_of(src.read_bytes()), _artwork._size_of(Path(art["front"]).read_bytes())
        except OSError:
            return None
        if old and new and min(old) < low and min(new) > min(old):
            return str(src)
        return None
    return None


# NAM-6: typographic quotes a database writes ("King’s X" on MusicBrainz) and the plain ones
# another writes ("King's X" on Discogs) name one folder
_QUOTES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "′": "'", "´": "'", "`": "'",
                         "“": '"', "”": '"', "″": '"'})


def _folder_key(name: str, windows: bool) -> str:
    """How _spelled compares a folder's name with those on disk: one Unicode form, one kind of
    quote mark (NAM-6), and, with Windows-compatible names, one letter case."""
    key = unicodedata.normalize("NFC", name).translate(_QUOTES)
    return key.casefold() if windows else key


def _latin_marks_off(name: str) -> str:
    """NAM-7: the name with the combining marks on Latin letters left out ("Kodō" -> "Kodo",
    "Ñu" -> "Nu"); a mark on a letter of any other script stays - it is part of the letter there
    (kana's dakuten: "バンド" is not "ハント"; Cyrillic "й", "ё"; Indic vowel signs; Thai tones)."""
    out, base = [], ""
    for c in unicodedata.normalize("NFD", name):
        if unicodedata.category(c) == "Mn":
            if unicodedata.name(base, "").startswith("LATIN"):
                continue
        else:
            base = c
        out.append(c)
    return "".join(out)


def _loose_key(name: str, windows: bool = False) -> str:
    """NAM-7: an artist folder's name as its spellings across databases and sleeves share it:
    one Unicode form, accents and other diacritics left out ("Kodō", "Kodo"), one kind of
    quote, "and", "&" and "+" alike (in any letter case), commas
    left out ("Blood, Sweat And Tears", "Blood Sweat & Tears"), and a full stop closing a word of
    two or more letters (one before a space or at the end: "Mr. Beast" and "Mr Beast") left out;
    every other full stop separates, as a space would - initials stay initials ("M.I.A." and
    "M I A" share, "MIA" and "MIA." are another name; "t.A.T.u." is not "Tatu"); letter case
    only with Windows-compatible names ("Air" and "AIR" are two acts)."""
    # (a Latin letter's diacritics left out, nothing else: "Kodō" and "Kodo", "Motörhead" and
    # "Motorhead" share; "ø", "ß", "æ" - letters of their own - and any other script's marks stay)
    k = unicodedata.normalize("NFC", _latin_marks_off(name)).translate(_QUOTES)
    # (a closing "_" is the full stop Windows-compatible names cannot end a folder with: "moe."
    # is filed as "moe_", the library's "moe" or "moe." is that folder; "R.E.M_" is "R.E.M.")
    k = re.sub(r"(?<=\S)_$", ".", k)
    k = re.sub(r"\s*(?:&|\+|\b[Aa][Nn][Dd]\b)\s*", " & ", k)
    k = re.sub(r"(?<![^\W\d_])([^\W\d_]{2,})\.(?=\s|$)", r"\1", k)   # ("Mr." -> "Mr"; "A." stays)
    k = " ".join(re.sub(r"[,.]", " ", k).split())
    return k.casefold() if windows else k


# NAM-7: each folder's subfolders by _loose_key, kept while the folder is unchanged (its
# modification time): one library root read once, not once per album planned
_LOOSE_CACHE: dict = {}


def _spelled_names(raw: dict, changes: dict) -> dict:
    """{field: its spelling} of the fields written whose name is not in lower case (a custom
    tag a tagger script made, "MyTag"): Picard writes such a tag as it is spelled."""
    return {tagio.field_name(k): k for k in raw if tagio.field_name(k) != k and tagio.field_name(k) in changes}


def _linked_tracks(entry, roots=None) -> list:
    """Conflicts for the album's tracks that are symbolic links (a library of links into a
    download folder) and would be moved or written: moving one leaves a copy where the link
    was, and TagMender never writes through a link. roots: the plan's folders - a track in a
    folder that is a link to a place outside them would be written or removed there, which
    the executor refuses (as for a destination): said here, before Apply."""
    out = []
    for fe in entry["files"]:
        s_ = Path(fe.get("copy_of") or fe["src"])
        writes = fe["op"] == "move" or (fe["op"] == "tag" and fe["src"] == str(s_))
        if s_.is_symlink() and writes:
            out.append(f"{s_.name} is a symbolic link (to {os.readlink(s_)}): TagMender does not move or "
                       "write through links - replace it with the file, or use a copy profile")
        elif writes and roots:
            real = os.path.realpath(str(s_.parent))
            if not any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
                out.append(f"{s_.name} is in {s_.parent}, which leads to {real}, outside the folders this "
                           "profile may change: TagMender does not move or write files there - add that "
                           "folder, or use a copy profile")
    return out


def _first_values(raw: dict, changes: dict) -> dict:
    """{field: [its first value]} of the ID3v1 fields written with several values (an
    ID3v2.3 tag joins them; its ID3v1 tag takes the first, as Picard's)."""
    return {k: [str(raw[k][0])] for k in ("title", "artist", "album", "genre")
            if changes.get(k) and len(raw.get(k) or []) > 1}


def _sheet_key(name: str) -> str:
    """A file name as a cue sheet or playlist entry is matched: letter case and Unicode form
    aside (a sheet written on a Mac names "Café" composed, the files copied from it spell it
    decomposed - or the other way)."""
    return unicodedata.normalize("NFC", name).casefold()


def _cue_rewrites(path: Path, renames: dict):
    """New text of a cue sheet or playlist whose entries name files being renamed or moved,
    or None. renames: {old path relative to the sheet's folder: new path relative to where
    the sheet goes}. Every entry is replaced in one pass (so 01->02 and 02->03 never chain),
    as a quoted FILE name or as a whole playlist line; "\\" separators count as "/"."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    encs = ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8", "cp1252", "latin-1")
    text = None
    for enc in encs:
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None
    def as_sheet(name):
        """The ways the sheet may spell a file name: as text, and - for a name that is not
        valid UTF-8 on disk (an old Latin-1 rip: "H\\udce9lls") - its bytes read the way the
        sheet is read ("Hélls"), which is how a playlist made beside such files names them."""
        out = [] if any("\udc80" <= ch <= "\udcff" for ch in name) else [name]
        try:
            b = os.fsencode(name).decode(enc)
        except (UnicodeDecodeError, UnicodeEncodeError):
            b = None
        if b and b not in out:
            out.append(b)
        return out

    table, stems, by_bytes = {}, {}, set()
    for old, new in renames.items():
        old_n, new_n = old.replace("\\", "/"), new.replace("\\", "/")
        if old_n != new_n:
            new_s = (as_sheet(new_n) or [new_n])[0]
            for o_s in as_sheet(old_n):
                table[_sheet_key(o_s)] = new_s
                if o_s != old_n:
                    by_bytes.add(_sheet_key(o_s))      # (named by the bytes on disk)
                o, n = os.path.splitext(o_s), os.path.splitext(new_s)
                if o[1].lower() in AUDIO_EXT:
                    stems.setdefault(_sheet_key(o[0]), set()).add(n[0])
    if not table:
        return None

    def swap(name):
        key = name.replace("\\", "/")
        while key.startswith("./"):
            key = key[2:]
        hit = table.get(_sheet_key(key))
        if hit is not None:
            swapped.append((_sheet_key(key) in by_bytes, hit))
        if hit is None:          # EAC's cue names the rip's WAV files: "01 a.wav" for "01 a.flac"
            stem, ext = os.path.splitext(key)
            got = stems.get(_sheet_key(stem)) if ext.lower() in AUDIO_EXT else None
            if got and len(got) == 1:
                hit = next(iter(got)) + ext              # the cue's own extension, as it had it
        return hit

    swapped = []
    bom = text.startswith("\ufeff")
    if bom:
        text = text[1:]

    def line(ln):
        m = re.match(r'^(\s*FILE\s+")([^"]+)(".*)$', ln, re.I)
        if m and swap(m.group(2)):
            return m.group(1) + swap(m.group(2)) + m.group(3)
        # (a name without spaces may stand unquoted - FILE 01.flac WAVE -, as the matcher reads
        # it too; a new name with spaces gets its quotes)
        m = re.match(r'^(\s*FILE\s+)([^"\s]+)(\s+\S+\s*)$', ln, re.I)
        if m and swap(m.group(2)):
            new_name = swap(m.group(2))
            return m.group(1) + (f'"{new_name}"' if re.search(r"\s", new_name) else new_name) + m.group(3)
        body = ln.rstrip("\r")
        if body.strip() and not body.lstrip().startswith("#") and swap(body.strip()):
            return ln[:len(ln) - len(ln.lstrip())] + swap(body.strip()) + ln[len(body):]
        return ln
    new = "\n".join(line(ln) for ln in text.split("\n"))
    if new == text:
        return None
    if bom:
        new = "\ufeff" + new
    if enc not in ("utf-8", "utf-16") and any(b for b, _h in swapped) and \
            any(not h.isascii() for _b, h in swapped):
        # (a sheet that named its files by their Latin-1 bytes on disk: the new names are
        # UTF-8 on disk, so the sheet is written in UTF-8 - its entries name them byte for byte)
        enc = "utf-8"
    try:
        new.encode(enc)
    except UnicodeEncodeError:
        return None, enc                                # the new names cannot be written in its encoding
    return new, enc


class Planner:
    def __init__(self, profile, job_id=None, rules=None, overrides=None, extra_roots=(), edits=None,
                 file_anyway=None, seed_claims=None, offer_file_anyway=False, file_tagged=False):
        # (SET-0's plan-wide check plans again from the same start: build)
        self._init_args = dict(profile=profile, job_id=job_id, rules=rules, overrides=overrides,
                               extra_roots=extra_roots, edits=edits, file_anyway=file_anyway,
                               seed_claims=seed_claims, offer_file_anyway=offer_file_anyway,
                               file_tagged=file_tagged)
        # WAT-2 (owner, 2026-12-06, ARCHITECTURE_V2 3.6 / §6 item 5): the watcher files every album
        # the engine gave tags - a Partial one (the original release standing in: REL-2) and one
        # below the organize score too; only an album no tags were acquired for stays. The set and
        # safety holds (SET-0, DSC-14b/16, a busy database's closest, a recording-only album, one
        # disc of a set of releases) are not lifted by it.
        self.file_tagged = bool(file_tagged)
        self.profile = profile
        self.edits = edits or {}   # your edits from the app: {album folder: [edit]} (apply_edits)
        # MOV-5: the albums you asked to have filed though their score is below
        # organize_min_confidence, by their audio files (realpaths: two albums of loose tracks in
        # one folder are two asks); True: every album of this run - the CLI's --file-below-score.
        # The watcher and unattended runs set it only through the profile (file_below_score, below).
        self.file_anyway = file_anyway if file_anyway is True else {
            os.path.realpath(os.path.expanduser(str(f))) for f in file_anyway or ()}
        # MOV-5b (decided 2026-11-20): the profile's file_below_score files every
        # identified album whatever its score - in the app, the command line and the watcher alike
        # (never with Extra-careful matching: that profile asked to be asked)
        # (the score gate only: a Partial album - no release proven - is still filed only when
        # you ask; asked_to_file, partial=True)
        self.file_below_score = bool(hasattr(profile, "get") and profile.get("file_below_score") is True and
                                     not (profile.get("matching") or {}).get("extra_careful"))
        # MOV-4: the album folders the other rows of the list being looked up again already claim
        # (their plan entries' "claims"): an album planned alone sees them as one planned with them
        self._seed_claims = list(seed_claims or ())
        # MOV-5: the app's preview and look-up, where you can ask: an album kept in place for its
        # score is marked "below_floor" (offered) when filing it would move a file. Elsewhere (the
        # watcher, unattended and command-line runs) nobody can ask there, so no trial is made.
        self.offer_file_anyway = bool(offer_file_anyway)
        self.extra_roots = [os.path.realpath(os.path.expanduser(str(r))) for r in extra_roots]
        self.extra_roots = [os.path.dirname(r) if os.path.isfile(r) else r for r in self.extra_roots]
        self.job = job_id or time.strftime("%Y%m%d-%H%M%S-") + os.urandom(2).hex()
        self.rules = ex.load_rules(profile.name if profile.name != "default" else "") if rules is None else rules
        self.overrides = ex.State().overrides() if overrides is None else overrides
        self.claimed = {}          # folded destination path -> source (collisions inside the plan)
        # companion files an earlier album of this plan moves (DSC-10: a parent folder's own
        # "folder.jpg" or "Scans/" beside two albums of its sub-folders goes with the first only)
        self._comp_moved = {}
        self.created_dirs = set()
        self._dirs = {}
        self._inodes = {}
        self._album_dirs = {}
        self._planned = set()
        self._layer_use = {}              # MED-22c: id(prop) -> (its album, {(folder, disc): [(src, its tags)]})
        self._album_claims = {}           # MOV-4: album folder -> [(release IDs, source folder, discs)]
        for c in self._seed_claims:
            try:
                self._album_claims.setdefault(c["dir"], []).append(
                    (frozenset(c["ids"]), str(c["src"]), {(int(d[0]), str(d[1])) if isinstance(d, (list, tuple)) else int(d)
                                                       for d in c["discs"]}))
            except (KeyError, TypeError, ValueError):
                continue
        self._resident = []
        self._split_roots = set()  # folders a split's versions are made in, beside their folder

    def _picard(self) -> dict:
        """Picard's settings this profile follows (tagger_settings.tag_settings), once per plan."""
        if not hasattr(self, "_picard_set"):
            get = getattr(self.profile, "picard_tags", None)
            self._picard_set = get() if get else {}
        return self._picard_set

    def _log(self):
        import logging
        return logging.getLogger("tagmender")

    def _scripts(self) -> list:
        import tagger_settings
        return tagger_settings.tagger_scripts(self._picard())

    def _scripted(self, f: Path, before: dict, target: dict) -> dict:
        """The file's target after Picard's tagger scripts, run as Picard runs them on a file
        (Track.update_file_metadata, "clear existing tags" off): on the file's own tags
        overlaid with the release's, with Picard's hidden variables and the file's (%_extension%,
        %_format% ...). What a script $delete-s goes to "~remove"; the variables it $set-s
        stay for the naming script. Fields the profile's level leaves alone stay as they are."""
        import engine as _engine
        import levels as _levels
        hidden = {k: list(v) for k, v in target.items() if k.startswith("~") and k != "~remove"}
        hidden = {**tagio.file_vars(f), **hidden}
        gone_ = set(target.get("~remove") or [])        # (what the release deletes: no script sees it)
        # (a file's own ID3 user tag as it is spelled - "CUSTOM": Picard's names are case-sensitive)
        spell = {k: v for k, v in tagio.spellings(f).items() if k not in target}
        # (and its user tags spelled like a field it keeps elsewhere - TXXX:TOTALTRACKS beside TRCK,
        # read as "~custom:TOTALTRACKS" - by their own names: %TOTALTRACKS%, $delete(TOTALTRACKS))
        cust = {k[8:]: list(v) for k, v in before.items()
                if k.startswith("~custom:") and k[8:] != k[8:].lower() and k not in gone_}
        tags = {**{spell.get(k, k): list(v) for k, v in before.items() if not k.startswith("~") and k not in gone_},
                **cust,
                **{k: list(v) if isinstance(v, list) else [v] for k, v in target.items() if not k.startswith("~")}}
        # (what the scripts were given: the script editor's preview runs them on this, not again
        # on what they made)
        self.__dict__.setdefault("_unscripted", {})[str(f)] = {k: [str(x) for x in v] for k, v in tags.items()}
        out, gone = _engine.run_tagger_scripts(self._scripts(), tags, hidden, self._log(), strip=False)
        import plugins
        if plugins.has_tag_processors():          # (then the plugins' tag changes: shown in the plan as any)
            was = set(out)
            out = plugins.process_tags(out, {"file": str(f),   # (the album's folder: CD1/ CD2/ in it too)
                                             "album_folder": str(getattr(self, "_album_dir", None) or Path(f).parent),
                                             "profile": getattr(self.profile, "name", "")})
            gone = list(gone) + [k for k in was if k not in out and k not in gone]
        back = {v: k for k, v in spell.items()}
        out = {back.get(k, k): v for k, v in out.items()}
        # ($set(Title,X), $set(GENRE,Jazz) - a field TagMender writes, spelled otherwise: that
        # field, the script's value winning; Picard, case-sensitive, would add a TXXX:Title -
        # docs/FEATURES.md)
        known = {k for k in target if k == k.lower()}     # (the release's fields - not a custom tag of the file's)
        for k in [k for k in out if k != k.lower() and k.lower() in known and k not in tags]:
            v_ = out.pop(k)
            if out.get(k.lower()) == tags.get(k.lower()):      # (the script set "title" itself too: that)
                out[k.lower()] = v_
        tags = {back.get(k, k): v for k, v in tags.items()}
        # ($delete(custom) is not the file's "CUSTOM": left as it is, as Picard leaves it)
        gone = [back.get(g, g) for g in gone if not (g.lower() in spell and g != spell[g.lower()])]
        cmap = {n: "~custom:" + n for n in cust}
        out = {cmap.get(k, k): v for k, v in out.items()}
        tags = {cmap.get(k, k): v for k, v in tags.items()}
        gone = [cmap.get(g, g) for g in gone]
        # (what a script $unset: not deleted from the file, but gone from what Picard writes into a
        # WAV's RIFF INFO, which it makes from the track's fields)
        self.__dict__.setdefault("_unset", {})[str(f)] = {k for k in tags if k not in out and k not in gone}
        # (the release's fields, and what a script changed: never the file's other fields as
        # they are - a copy's own edits stay the copy's)
        new = {k: v for k, v in out.items() if v and (k in target or tags.get(k) != v)}
        new.update({k: v for k, v in hidden.items() if v})
        remove = list(target.get("~remove") or []) + [g for g in gone if g not in new]
        if remove:
            new["~remove"] = list(dict.fromkeys(remove))
        # (a field the level does not write: never written, whatever a script made of it)
        kept = _levels.restrict(new, self.profile, tier=getattr(self, "_album_tier", ""))
        if getattr(self, "_noted_set", False) and new.get("discsubtitle") and \
                _levels.restrict({"discsubtitle": new["discsubtitle"]}, self.profile).get("discsubtitle"):
            kept["discsubtitle"] = new["discsubtitle"]   # (DSC-20: each part's own name, from your copy)
        if getattr(self, "_noted_set", False) and new.get("~remove"):
            # (DSC-20: and the compilation flags it removes - the set has one album artist)
            flags = ("compilation", "itunescompilation", "comp")
            gone = [x for x in new["~remove"] if str(x).lower() in flags]
            if gone and _levels.restrict({"compilation": ["1"]}, self.profile).get("compilation"):
                kept["~remove"] = list(dict.fromkeys(list(kept.get("~remove") or []) + gone))
        for k in list(new):
            if k not in kept and not k.startswith("~"):
                del new[k]
        if new.get("~remove"):
            new["~remove"] = list(kept.get("~remove") or [])
        return new

    def _name_limits(self, dest_root) -> dict:
        """The profile's file name limits, with Picard's Windows path shortening when Windows
        compatibility is on and Picard's "Windows long path support" off (its default off
        Windows): the room the destination takes below its mount point reserved, as Picard
        reserves it (a drive "X:\\" and the separator)."""
        lim = dict(self.profile["filenames"])
        if lim.get("compat", "windows") == "windows" and not self._picard().get("windows_long_paths"):
            base = os.path.abspath(str(dest_root))
            mount = base                                  # (as Picard finds it: on the path as given)
            while mount and not os.path.ismount(mount) and os.path.dirname(mount) != mount:
                mount = os.path.dirname(mount)
            mount = mount or os.sep
            rel_to = os.path.dirname(base) if mount == os.sep else mount
            lim["win_reserved"] = len(base) - len(rel_to) + 3 + 1
            forced = (self.__dict__.get("_win_dirs") or {}).get(self.__dict__.get("_win_album", ""))
            if forced:
                lim["win_dirs"] = forced
        if lim.get("fat"):
            # (a USB stick or car player: at most 255 characters below the stick's own folder)
            mount = mount_point(dest_root)
            lim["max_path_chars"] = min(int(lim.get("max_path_chars", 4096)), len(mount.rstrip(os.sep)) + 255)
        return lim

    def _file_settings(self) -> dict:
        """Picard's settings for what saving a file does beside its fields (ID3v2 version,
        ID3v1, the ID3 text encoding ...; see tagio.file_options)."""
        if not hasattr(self, "_file_set"):
            import tagger_options
            self._file_set = {k: self._picard().get(k) for k in tagio.FILE_SETTINGS}
            if self._file_set.get("id3v2_encoding") is None:     # (not one of tagger_settings's)
                self._file_set["id3v2_encoding"] = tagger_options.settings(self.profile)["id3v2_encoding"]
        return self._file_set

    # ---- the plan for one album -------------------------------------------
    def album(self, prop: Proposal) -> dict:
        """The plan for one album. Its files are opened once for all the reads below (tagio.reading)."""
        with tagio.reading(), ex.meta_memo():
            entry = self._album_placed(prop)
            # MOV-5: offered only when filing it would put a file somewhere else; asked, it says
            # so only when it does
            if entry.get("below_floor") and not (self.offer_file_anyway and self._would_file(prop)):
                entry.pop("below_floor")
            if entry.get("filed_on_request") and not _moves_a_file(entry):
                entry.pop("filed_on_request")
                entry["notes"] = [n for n in entry["notes"] if "because you asked" not in n]
            # MOV-4: an album folder is claimed for this album's discs only once its placement
            # is decided - an album blocked, skipped or not moved claims none
            if not (entry.get("status") in ("ready", "unchanged") and
                    any(fe.get("op") in ("copy", "move") for fe in entry.get("files") or [])):
                self._unclaim_album_dirs(prop)
            else:
                src, me = str(prop.source_dir), _release_ids(prop)
                mine = [{"dir": k, "ids": sorted(c[0]), "src": c[1], "discs": [list(d) if isinstance(d, tuple) else d
                                                                          for d in sorted(c[2], key=_disc_order)]}
                        for k, cs in (self.__dict__.get("_album_claims") or {}).items()
                        for c in cs if c[1] == src and c[0] == me]
                if mine:
                    entry["claims"] = mine                 # (MOV-4: for a row planned again alone)
            return entry

    def _set_whole_here(self, prop) -> bool:
        """SET-0: the albums of this plan from PROP's parent folder bring every disc of its release."""
        total = _set_total(prop)
        cover, parent = self.__dict__.get("_set_cover") or {}, fnm.fold(str(Path(prop.source_dir).parent))
        got = set().union(*[cover.get((parent, rid), set()) for rid in _release_ids(prop)] or [set()])
        have = {int(d) for d in got if str(d).isdigit()}
        return total >= 2 and set(range(1, total + 1)) <= have

    def _album_placed(self, prop) -> dict:
        try:
            return self._album(prop)
        except _DuplicateCopy as dup:
            # MOV-4: another copy of this release is already filed there: tagged where it is
            self._in_place_note = str(dup)
            try:
                entry = self._album(prop)
            finally:
                self._in_place_note = None
            if dup.attention:                    # (DSC-12: listed afterwards for your decision)
                entry["attention"] = list(entry.get("attention") or []) + [dup.attention]
                entry["attention_decide"] = True
                # (ARCHITECTURE_V2 1b, 2026-12-06: tagged where it is without a tick - only the move
                # waits; the report lists the second copy afterwards, never a stop)
            return entry

    # (the placement state a trial planner starts from, copied: _would_file)
    _TRIAL_STATE = ("claimed", "_comp_moved", "created_dirs", "_dirs", "_inodes", "_album_dirs", "_planned", "_album_claims",
                    "_resident", "_split_roots", "_res_discs", "_win_dirs", "_win_tries", "_loose")
    # (read-only caches it may share)
    _TRIAL_SHARED = ("_picard_set", "_file_set", "_digest_cache")

    def _would_file(self, prop) -> bool:
        """MOV-5: planned as you asked, this album would move or copy a file (not every album kept
        in place for its score would: one already where the naming puts it). A trial on a planner
        of its own, made from copies of this one's placement state: nothing of this plan - its
        entries, their artist photos and sidecars (artist_dirs), its claims - is touched."""
        trial = Planner(self.profile, self.job, rules=self.rules, overrides=self.overrides, edits=self.edits,
                        file_anyway=True)
        trial.extra_roots = list(self.extra_roots)
        for k in self._TRIAL_STATE:
            if k in self.__dict__:
                trial.__dict__[k] = copy.deepcopy(self.__dict__[k])
        for k in self._TRIAL_SHARED:
            if k in self.__dict__:
                trial.__dict__[k] = self.__dict__[k]
        try:
            return _moves_a_file(trial._album_placed(prop))
        except Exception:
            return True                                    # (cannot tell: offered, as before)

    def asked_to_file(self, prop, partial=False) -> bool:
        """MOV-5: you asked for this album to be filed whatever its score: every one of its audio
        files is one you asked for (never another album of the same folder, nor an album the
        files you asked for were grouped with since). MOV-5b: the profile's file_below_score
        files every album whatever its score - but never a Partial one (PARTIAL: no release proven)
        nobody asked for, and (2026-12-06) only an album proven exactly (_proven: never an album
        whose pressing is only the closest of several alike or a tie-break's suggestion, or "album
        only"; nor, below the organize score, a pressing PRS-1 inferred - filed over that score as
        any identified album, ARCHITECTURE_V2 1b, but a move below it needs a proven match: a disc
        of a set, its pressing inferred alone, was otherwise filed apart from its set)."""
        if self.file_anyway is True:
            return True
        if not partial and getattr(self, "file_below_score", False) and _proven(prop) and \
                not (getattr(prop, "guessed", None) or {}).get("inferred"):
            return True                    # (SET-0 / MOV-5b: unasked, only a release proven exactly)
        return bool(self.file_anyway and prop.files) and all(
            os.path.realpath(str(f)) in self.file_anyway for f in prop.files)

    def _unclaim_album_dirs(self, prop):
        """MOV-4: this album's claims on album folders, given up (it is not filed there)."""
        src, me = str(prop.source_dir), _release_ids(prop)
        claims = self.__dict__.get("_album_claims") or {}
        for k in list(claims):
            claims[k] = [c for c in claims[k] if not (c[1] == src and c[0] == me)]
            if not claims[k]:
                del claims[k]

    def _own_credits(self, prop, files, conf) -> dict:
        """REP-2: {file: {field: (value before TagMender, value it left)}} of the credit fields
        TagMender's own earlier jobs wrote in these files, when this album may take back the ones
        its identification no longer gives: proven exactly, at the replace threshold (below it a
        file's values stay), and every database answering (a database out gives no credits, which
        says nothing about them). {} otherwise."""
        if tier_of(prop) != "exact" or getattr(prop, "held", "") or \
                float(conf or 0) < _threshold(self.profile, "replace_min_confidence"):
            return {}
        if any(k in ("musicbrainz", "discogs") for k in (getattr(prop, "provider_errors", None) or {})):
            return {}
        try:
            import match_albums
            return match_albums.tagmender_credit_writes([str(f) for f in files])
        except Exception:
            return {}

    def _album(self, prop: Proposal) -> dict:
        self._win_album = f"{prop.source_dir}#{sorted(map(str, prop.files))}"   # (one of several albums of a folder)
        self.__dict__.setdefault("_joins", {}).pop(id(prop), None)     # (DSC-12: found again as it is planned)
        p = self.profile
        files = [Path(f) for f in prop.files]
        entry = {"source_dir": str(prop.source_dir), "status": "ready", "label": "", "rule": None,
                 "identification": dict({k: getattr(prop, k) for k in
                                         ("status", "provider", "release_id", "url", "confidence", "margin", "why",
                                          "evidence", "reason_codes", "provenance", "provider_errors")},
                                        tier=tier_of(prop), candidates=list(getattr(prop, "candidates", None) or [])),
                 "release": prop.release, "files": [], "companions": [], "artwork": None,
                 "conflicts": [], "skipped": [], "notes": [],
                 # (every file of the album as found: for a release the user chooses for it)
                 "album_files": sorted({str(x) for x in (getattr(prop, "group_files", None) or prop.files or [])})}
        entry["notes"].extend(getattr(prop, "notes", None) or [])
        if getattr(prop, "busy_closest", ""):          # (OUT-2/HF-4: the app looks it up again by itself)
            entry["identification"]["busy_closest"] = prop.busy_closest
        if getattr(prop, "one_release_folders", None):
            # DSC-11: the album folders one release joins (each remembered by the watcher and undo)
            entry["one_release"] = list(dict.fromkeys(str(x) for x in prop.one_release_folders))
            # (each copy's folder and own files: the watcher knows each copy as an album of its own)
            entry["one_release_files"] = [[str(folder), [str(f) for f in fs]] for folder, fs in
                                          zip(prop.one_release_folders, getattr(prop, "one_release_files", None) or ())]
        if getattr(prop, "held", "") and prop.status == "identified":     # WEB-1
            entry["held"] = prop.held
            entry["notes"].insert(0, prop.held)
        if getattr(prop, "scans", None):
            entry["identification"]["scans"] = dict(prop.scans)
        if getattr(prop, "via", None) is not None:
            entry["identification"]["via"] = prop.via
        if getattr(prop, "suggested", None):
            # TIE-1: the pressing a tie-break proposed, for you to confirm (Use Suggested Pressing,
            # Change Release, `tagmender plan PATH --release REF`)
            entry["identification"]["suggested"] = dict(prop.suggested)
        # (TIR-1: also a pick only the closest of pressings alike - its pressing tier "inferred" - with no
        # tie-break's account: Partial "pressing guessed", never Resolved)
        guess = dict(getattr(prop, "guessed", None) or _inferred_guess(prop))
        guessed = prop.status == "identified" and tier_of(prop) == "exact" and bool(guess)
        if guessed:
            # TIE-1 (2026-11-20): the pressing a tie-break picked, written in full and marked Partial
            entry["identification"]["guessed"] = guess
        partial = prop.status == "identified" and tier_of(prop) == "partial"
        # Album only (the album known, its pressing tied) is, like Partial, a release not proven
        # (levels.ALBUM_TIERS): marked TAGMENDER=Partial too, its reason "ambiguous_release:
        # album known, pressing not established ..." - never Resolved, so a later run, the
        # watcher and `tagmender unresolved` try it again. It is organised as before.
        album_only = prop.status == "identified" and tier_of(prop) == "album_only"
        self._album_tier = tier_of(prop)
        self._noted_set = bool(getattr(prop, "noted_set", False))      # DSC-20
        import levels as _levels
        # (Partial or album only: the pressing is not proven, so neither is the files' own media
        # tag - no edition is read from it)
        unproven = prop.status == "identified" and self._album_tier in _levels.ALBUM_TIERS
        if prop.status == "unresolved" or partial:
            entry["identification"]["reason"] = reasons.encode(prop.reason, prop.reason_codes or None)
        elif album_only:
            entry["identification"]["reason"] = _album_only_reason(prop)
        elif guessed:
            entry["identification"]["reason"] = _guessed_reason(prop)
        # 1. rules, with what the files say and what identification found
        dec = ex.evaluate(files, self.rules, release=prop.release or None, overrides=self.overrides)
        if dec.excluded:
            whole = dec.summary()
            if whole is not None:
                # (labelled as what it is: a rule left it out, not an album nobody found)
                entry["identification"]["tier"] = "ignored"
                entry.update(status="excluded", label=whole.label,
                             rule={"id": whole.rule.id, "name": whole.rule.name, "action": whole.action,
                                   "matched": whole.where},
                             excluded_files=[str(f) for f in files])     # (for "process anyway")
                return entry
            for f, e in dec.excluded.items():
                entry["skipped"].append({"file": str(f), "label": e.label, "rule": e.rule.id, "matched": e.where})
        if entry["identification"]["tier"] == "ignored":
            # (identification said a rule leaves it out, but these rules, on what the plan knows of
            # the release, do not: it is planned as the unresolved album it is, and labelled so)
            entry["identification"]["tier"] = "unresolved"
        kept = [f for f in files if f not in dec.excluded]
        # DUP-1: a file read as a copy of another track of this album (match_albums.read_album) is
        # listed as left alone, never dropped from the plan unseen
        for f, why in (getattr(prop, "left_copies", None) or {}).items():
            entry["skipped"].append({"file": str(f), "label": "Skipped", "rule": "duplicate_copy",
                                     "matched": str(why)})
        # 2. profile filters
        for f in list(kept):
            if not p.wants_format(f):
                entry["skipped"].append({"file": str(f), "label": "Skipped", "rule": "profile formats",
                                         "matched": f.suffix.lower()})
                kept.remove(f)
            elif p.excluded_path(f, named=self.extra_roots):
                entry["skipped"].append({"file": str(f), "label": "Skipped", "rule": "profile exclude_paths",
                                         "matched": str(f)})
                kept.remove(f)
        if not kept:
            entry["status"] = "skipped"
            entry["label"] = "Skipped"
            return entry
        targets = {Path(f): t for f, t in zip(files, prop.targets or [{}] * len(files))}
        identified = prop.status == "identified"
        conf = float(prop.confidence or 0)
        if identified and tier_of(prop) == "exact" and getattr(prop, "release_proven_over", None):
            # TAG-3: your copy proves this release over the one your files' IDs name: its tags
            # replace that release's (edition, folder name and all, from here on)
            conf = max(conf, _threshold(p, "replace_min_confidence"))
        set_hold = ""
        if identified and _set_hold(prop):
            set_hold = reasons.encode(str(prop.reason or ""), ["disc_not_proven"])
            # (DSC-14b / DSC-16, ARCHITECTURE_V2 1b: the box is written as the release without a tick,
            # its disc n of N from the set's folders included, never the old "1 of 1" kept for a
            # confidence below the threshold; marked Partial, tagged where it is, never filed on it)
            conf = max(conf, _threshold(p, "replace_min_confidence"))
        tag_conf = conf                    # (the custom tags' gate: the score, or TAG-3's raise)
        organize_ok = identified and not partial and conf >= _threshold(p, "organize_min_confidence")
        op = p["operation"]
        evidence = _files_on_evidence(prop, p, conf) if identified and not partial and not organize_ok else ""
        if evidence:
            organize_ok = True
            if op in ("copy", "move"):
                entry["notes"].append(f"confidence {conf:.1f} is below organize_min_confidence "
                                      f"{_organize_floor_words(p)}; filed because {evidence}")
            # (its album tags are written, not only added: an exact release proven by your copy -
            # its scans' barcode or catalogue number, every track length - is THE release, BAR-1/
            # EVI-1, so its title replaces an old one such as "Album [ECM 2269]", and the folder
            # is named from it; an album-only one only when its entries tie for want of lengths)
            if getattr(prop, "no_lengths_tie", False) or tier_of(prop) == "exact":
                conf = max(conf, _threshold(p, "replace_min_confidence"))
        # one version of an album found in one folder with another (engine._versions_split,
        # _discs_split): into a folder of its own
        vsplit = getattr(prop, "split", None) if identified else None
        # HLD-1: why filing this album would conflict, when it is planned again tagged where it is
        kept_here = str((self.__dict__.get("_filing_kept") or {}).get(id(prop)) or "") \
            if identified and op in ("move", "in_place") else ""
        flat = False
        if vsplit:
            entry["split"] = {k: vsplit[k] for k in ("of", "index", "count")}
            if vsplit.get("rips"):
                entry["split"]["rips"] = True              # VIN-7: two rips of one record
                entry["split"]["words"] = str(vsplit.get("words") or "")[:2000]
            entry["split_with"] = list(vsplit.get("others") or [])
        if not identified:
            ua = "move" if getattr(prop, "quality_move", False) else p["unresolved"]["action"]
            if ua == "leave":
                ua = "mark"                 # (ARCHITECTURE_V2 1b: no album is left unwritten for a tick)
            if ua == "move" and _busy(prop):
                ua = "mark"                 # (OUT-3: a busy database is no verdict: never moved aside)
                entry["notes"].append("a database did not answer: marked where it is, looked up again later")
            entry["status"] = "unresolved"
            entry["label"] = "Unresolved"
            if ua == "move" and self.file_anyway is not True and self.asked_to_file(prop, partial=True):
                # MOV-6: you asked for it to be filed (its closest release taken), yet no release
                # could be had for it: it is not sent to the unresolved folder against your ask
                entry["notes"].append("you asked for it to be filed, but no release could be had for it: "
                                      "marked where it is, not moved to the unresolved folder")
                ua = "mark"
            if op == "copy" and not (getattr(prop, "restore", None) and op != "copy"):
                for f in kept:
                    entry["files"].append({"src": str(f), "dst": str(f), "op": "none", "changes": {}, "diff": [],
                                           "fingerprint": _fp(f)})
                return entry
            if ua == "move" and op == "move" and (self.__dict__.get("_set_kept") or {}).get(id(prop)):
                entry["notes"].append(self._set_kept[id(prop)] + ": marked where it is, not moved to the "
                                      "unresolved folder (SET-0)")
                ua = "mark"
            if ua == "move" and op == "move" and not getattr(prop, "quality_move", False) and \
                    (sib := _kept_in_set(prop, False, unresolved=True,
                                         planned=self.__dict__.get("_plan_tops"))):
                entry["notes"].append(f"beside '{sib.lstrip(chr(0))}' of the same set: marked where it is, "
                                      f"not moved to the unresolved folder (SET-0)")
                ua = "mark"
            op = "move" if ua == "move" else "in_place"
        elif kept_here:
            # HLD-1 (ARCHITECTURE_V2 1b, §6 decision 9(d)): filing it would conflict (MED-22c, DSC-11,
            # versions split together or not at all, a Windows path too long) - a hold for filing only:
            # planned again tagged where it is, never blocked for it
            entry["notes"].append(kept_here + ": tagged in place, not "
                                  + ("moved" if op == "move" or vsplit else "renamed") + " (HLD-1)")
            entry.pop("split", None)
            entry.pop("split_with", None)
            op, vsplit = "in_place", None
        elif vsplit and not (op in ("copy", "move") and identified and getattr(prop, "kept_in_place", "")
                             and not self.asked_to_file(prop, partial=True)):
            # (review 2026-12-07: a closest split into versions is never filed on it, beside neither -
            # the kept_in_place branch below keeps it where it is)
            op, flat = self._split_op(entry, op, partial, organize_ok, conf)
            if op is None:
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
        elif op in ("copy", "move") and identified and getattr(prop, "kept_in_place", "") and \
                not self.asked_to_file(prop, partial=True):
            # (ARCHITECTURE_V2 1b: the closest is written without a tick; filing waits for proof)
            entry["notes"].append(prop.kept_in_place + ": " + ("not copied" if op == "copy"
                                                               else "tagged in place, not moved"))
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and set_hold and not self.asked_to_file(prop, partial=True):
            # DSC-14b / DSC-16 (ARCHITECTURE_V2 1b): a box not every disc of which your copy proves is
            # tagged as the release where it is - filing waits for proof (or for your ask)
            entry["notes"].append("not every disc of the set is proven by your copy: "
                                  + ("not copied" if op == "copy" else "tagged in place, not moved"))
            entry["set_kept"] = {"sibling": "", "total": _set_total(prop)}
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and not self.asked_to_file(prop, partial=True) and \
                (self.__dict__.get("_set_kept") or {}).get(id(prop)):
            # SET-0, the plan-wide check (_sets_split): filed, this album would be split from the
            # albums it belongs with - tagged where it is with them, without a tick (1b)
            entry["notes"].append(self._set_kept[id(prop)] + ": " + (
                "not copied" if op == "copy" else "tagged in place, not moved") + " (SET-0)")
            entry["set_kept"] = {"sibling": "", "total": _set_total(prop) if identified else 0}
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and identified and not self.asked_to_file(prop, partial=True) and \
                (sib := _kept_in_set(prop, self._set_whole_here(prop),
                                     planned=self.__dict__.get("_plan_tops"))):
            # SET-0: some discs only of a release of more, in a folder that sits beside other music
            # folders ("TheCompleteColumbiaAlbumCollection/17 - Quiet Nights" beside 51 others):
            # never taken out of them alone - the set is not proven whole. Tagged where it is,
            # applied without a tick (ARCHITECTURE_V2 1b: holds are for filing only)
            total = _set_total(prop)
            have = sorted({d[0] if isinstance(d, tuple) else d for d in _prop_discs(prop)},
                          key=lambda d: (str(d).isdigit() and int(d)) or 0)
            held = []
            if sib.startswith("\x00"):
                sib = sib[1:]
                held = _held_by_ties(prop)
                words = (f"one release holds it together with the folder '{sib}' beside it (by every disc's "
                         f"track lengths): it is not taken out of that set alone (SET-0)")
            elif _lone_discs(prop, True) and not _in_box_folder(prop):
                words = (f"disc {', '.join(map(str, have))} of a {total}-disc release, beside other music "
                         f"folders ('{sib}'): the set is not proven whole, so this disc is not taken out of it (SET-0)")
            else:
                words = (f"one album of the box '{Path(prop.source_dir).parent.name}', beside its other albums "
                         f"('{sib}'): the box is not proven one release, so this album is not taken out of it (SET-0)")
            # (1b: tagged where it is without a tick - only filing waits; the note says why)
            entry["notes"].append(words + ": " + ("not copied" if op == "copy" else "tagged in place, not moved"))
            entry["set_kept"] = {"sibling": sib, "total": total}
            if held:                                     # (DSC-12: the discs beside it are not missing)
                entry["set_kept"]["held"] = held
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and self._album_tier == "recording" and len(files) > 1:
            # FBK-4: an album's files tagged as their recordings - no album is proven to file them
            # under, and filed by each file's own artist they would be scattered (a compilation)
            entry["notes"].append("tagged as its recordings only (no album proven): "
                                  + ("not copied" if op == "copy" else "tagged in place, not moved"))
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and partial and (self.asked_to_file(prop, partial=True) or (
                self.file_tagged and not _unproven_set_part(prop))) and \
                not getattr(prop, "disc_folder", None):
            # MOV-6: you asked for this Partial album to be filed: it is, from the tags it has
            # (its mark stays Partial) - what you ask for is done. WAT-2: the watcher files it unasked
            entry["notes"].append(("copied" if op == "copy" else "moved") + (
                " because you asked" if self.asked_to_file(prop, partial=True) else
                " as the watcher files every album it tagged (WAT-2)") + " (no release proven)")
            entry["filed_on_request"] = {"confidence": round(conf, 1), "reason": "partial",
                                         "floor": _threshold(p, "organize_min_confidence"), "op": op}
        elif op in ("copy", "move") and partial and not getattr(prop, "disc_folder", None):
            # (a Partial album is not proven enough to file unasked: its name and folder could be
            # another pressing's)
            entry["notes"].append("Partial identification (no release proven): "
                                  + ("not copied" if op == "copy" else "tagged in place, not moved"))
            # MOV-6: kept where it is for want of a proven release - you may ask for it to be filed
            entry["below_floor"] = {"confidence": round(conf, 1), "reason": "partial",
                                    "floor": _threshold(p, "organize_min_confidence"), "op": op}
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and getattr(prop, "disc_folder", None):
            # one disc of a set whose discs are different releases (engine._per_disc): the set's
            # cover, rip log, cue sheet and scans sit beside the disc folders, and belong to the
            # whole set. Filing one disc would leave them behind, the cue pointing at nothing
            entry["notes"].append("one disc of a set whose discs are different releases: "
                                  + ("not copied" if op == "copy" else "tagged in place, not moved")
                                  + "; split the set into a folder per release first (its cover, log, "
                                    "cue sheet and scans are the whole set's)")
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and getattr(self, "_in_place_note", None):
            entry["notes"].append(self._in_place_note)                          # (MOV-4)
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        elif op in ("copy", "move") and not organize_ok and (self.asked_to_file(prop) or (
                self.file_tagged and identified and not _unproven_set_part(prop))):
            # MOV-5: you asked for this album to be filed (the app's "… anyway", the CLI's
            # --file-below-score): the score gates what is done unasked, never what you ask for.
            # WAT-2: the watcher files every album it tagged
            asked = self.asked_to_file(prop, partial=True)        # (you, not only the profile)
            entry["notes"].append(f"confidence {conf:.1f} is below organize_min_confidence "
                                  f"{_organize_floor_words(p)}; "
                                  + ("copied" if op == "copy" else "moved")
                                  + (" because you asked" if asked else
                                     " as the watcher files every album it tagged (WAT-2)" if self.file_tagged
                                     and not self.asked_to_file(prop) else
                                     " as the profile files every identified album (file_below_score)"))
            entry["filed_on_request"] = {"confidence": round(conf, 1),
                                         "floor": _threshold(p, "organize_min_confidence"), "op": op}
        elif op in ("copy", "move") and not organize_ok:
            entry["notes"].append(f"confidence {conf:.1f} is below organize_min_confidence "
                                  f"{_organize_floor_words(p)}: "
                                  + ("not copied" if op == "copy" else "tagged in place, not moved"))
            # MOV-5: kept where it is for the score alone - you may ask for it to be filed
            entry["below_floor"] = {"confidence": round(conf, 1),
                                    "floor": _threshold(p, "organize_min_confidence"), "op": op}
            if op == "copy":
                entry["status"] = "skipped"
                entry["label"] = "Skipped"
                return entry
            op = "in_place"
        import plugins
        if identified and (self._scripts() or plugins.has_tag_processors()):
            # Picard's tagger scripts (and the plugins' tag changes), on each file (its own tags overlaid with the release's
            # every field, whatever the level then writes); before anything is planned from them
            full = getattr(prop, "full_targets", None)
            full = {Path(f): t for f, t in zip(files, full)} if full and len(full) == len(files) else targets
            import engine as _engine
            # (what each file is given, copied first: full may be targets itself, which this fills)
            given = {f: dict(full.get(f) or targets.get(f) or {}) for f in kept}
            self._album_dir = getattr(prop, "source_dir", None)
            was_working = plugins.working()
            try:
                for _round in (1, 2):
                    for f in kept:
                        try:
                            before_s = tagio.read(f)
                        except tagio.Unsupported:
                            continue
                        targets[f] = self._scripted(f, before_s, dict(given.get(f) or {}))
                    failed = plugins.broken_since(was_working)
                    if _round == 2:
                        late = [pid for pid, _w in failed if pid not in noted]
                        if late:                  # (another plugin failed in the second pass too)
                            entry["conflicts"].append("the plugin " + ", ".join(late) + " failed while this "
                                                      "album was planned and is switched off; preview it again")
                            entry["status"] = "blocked"
                            return entry
                        break
                    if not failed:
                        break
                    noted = {pid for pid, _w in failed}
                    # (a plugin failed part-way: it is off now, so every file again without it -
                    # never an album with its changes on some tracks only - and the plan says so)
                    entry["notes"].append("the plugin " + ", ".join(dict.fromkeys(pid for pid, _w in failed)) +
                                          " failed and is switched off: its tag changes are left out ("
                                          + failed[0][1] + ")")
            except _engine.TaggerScriptError as exc:
                entry["conflicts"].append(f"a tagger script failed on {f.name}: {exc}")
                entry["status"] = "blocked"
                return entry
            finally:
                self._album_dir = None                       # (this album's only)
        # 3. destination root (never created: an unmounted share must not fill the local disk)
        dest_root = None
        if flat:
            # (beside the folder it was found in: no destination, nothing filed elsewhere)
            dest_root = Path(vsplit["parent"])
            self._split_roots.add(os.path.realpath(str(dest_root)))
        elif op in ("copy", "move"):
            # (the lossy library for an album of lossy files only, else its source folder's own library)
            dest = p.destination_for(kept, prop.source_dir) if identified and hasattr(p, "destination_for") \
                else p["destination"]
            dest_root = Path(p["unresolved"]["move_to"] if not identified else dest).expanduser()
            if not dest_root.is_dir():
                entry["status"] = "blocked"
                entry["conflicts"].append(f"destination {dest_root} is not available (unmounted?); "
                                          "TagMender never creates it")
                return entry
            guard = p.mount_guard() if hasattr(p, "mount_guard") else "auto"
            if not mounted(dest_root, guard):
                entry["status"] = "blocked"
                entry["conflicts"].append(f"destination {dest_root} is on the system disk, not on the share "
                                          "mounted there (unmounted?)")
                return entry
            entry["dest_root"] = {"path": str(dest_root), "dev": os.stat(dest_root).st_dev,
                                  "mount": mount_point(dest_root), "guard": guard}
        template = naming.effective_template(p["naming"], p["filenames"])
        # rename_in_place: an album tagged where it is gets its files' names from the naming
        # script too (only the file names: its folders stay as they are), at the rename level
        renaming = op == "in_place" and identified and organize_ok and bool(p.get("rename_in_place")) and \
            not vsplit and not flat and not kept_here
        # your edits of fields the naming script reads (a disc number, the album's title): the
        # files are named with your values (apply_edits writes them after); recorded, so an edit
        # made later on the preview shown is known to need a new preview (edit_renames)
        naming_edit = {}
        if (op in ("copy", "move") or renaming) and identified:
            entry["naming_fields"] = sorted(template_fields(template))
            naming_edit = _naming_edit(edit_for(self.edits, prop.source_dir, [str(f) for f in files]),
                                       entry["naming_fields"])
            if naming_edit:
                entry["naming_edit"] = naming_edit
        album_dirs = {}
        if op == "copy" and identified:
            album_dirs["prior"] = self._prior_album_dir(kept, dest_root)
        nm = p["naming"] or {}
        # the release's first disc says which edition it is, for every file of it (its media and
        # its date as they will be written): a CD with a 7" bonus disc, or a disc from a later
        # repress, stays in one folder
        folder_mode, album_mode = nm.get("editions", "off"), nm.get("album_editions", "off")
        rel = {}
        if identified and not unproven and (folder_mode != "off" or album_mode != "off") and kept:
            def _order(f):
                t = targets.get(f) or {}
                d = str((t.get("discnumber") or ["1"])[0]).split("/")[0]
                n = str((t.get("tracknumber") or ["1"])[0]).split("/")[0]
                return (int(d) if d.isdigit() else 1, int(n) if n.isdigit() else 1, str(f))
            has_media = [f for f in kept if ((targets.get(f) or {}).get("media") or [""])[0]]
            f0 = min(has_media or kept, key=_order)       # (the first disc that says what it is)
            try:
                b0 = tagio.read(f0)
                t0 = dict(targets.get(f0) or {})
                gone0 = [x for x in (t0.get("~remove") or [])
                         if x not in t0 and p.policy(x) not in ("preserve", "lock", "fill_missing")]
                ch0, _r0 = diff_tags(b0, t0, p, conf, gone0, proven_fields(prop))
                m0 = {**b0, **{k: v for k, v in ch0.items() if v is not None}}
                for k, v in ch0.items():
                    if v is None:
                        m0.pop(k, None)
                rel = {k: list(m0[k]) for k in ("media", "date", "originaldate", "originalyear", "label",
                                                 "catalognumber", "discogs_series") if m0.get(k)}
            except Exception:
                rel = {}
        rel_tags = {f"~edition_{k}": v for k, v in rel.items()}
        if nm.get("audiophile", True) is False:
            rel_tags["~audiophile_off"] = ["1"]            # (ED-10: the profile's naming.audiophile off)
        # ED-5: hi-res audio adds HD to a CD-type or download edition, and is the only edition
        # an album known (its pressing unproven) shows
        if identified and (folder_mode != "off" or album_mode != "off") and kept:
            import marks
            # (DSC-11: an album joined from album folders - the first tracks of each copy, so which
            # folder comes first never decides it)
            firsts = [f for fs in getattr(prop, "one_release_files", None) or () for f in list(fs)[:3]] or kept[:3]
            if any(marks.is_hd(f) for f in firsts):
                rel_tags["~edition_hd"] = ["1"]
            if unproven:
                rel_tags["~edition_unproven"] = ["1"]
        # VIN-3 / VIN-4: a vinyl rip's own details - its ripper and the pressing's catalogue number
        # for the folder name, the comment line (resolution, ripper, year ripped, equipment)
        rip_line = ""
        if identified and kept:
            rip = self._vinyl_rip(prop, kept, targets, rel, unproven)
            if rip:
                import vinylrip
                # (the profile's vinyl_rip_comment / vinyl_rip_folders, both on by default)
                rip_line = vinylrip.comment_line(rip) if p.get("vinyl_rip_comment", True) is not False else ""
                if p.get("vinyl_rip_folders", True) is False:
                    rel_tags["~rip_plain"] = ["1"]         # (the fields stay for a script: no folder edition)
                for k_, v_ in (("~ripper", rip.get("ripper")), ("~rip_version", rip.get("version")),
                               ("~rip_catalog", rip.get("catno")),
                               ("~rip_resolution", vinylrip.resolution_name(rip.get("resolution"))),
                               ("~rip_year", rip.get("year"))):
                    if v_:
                        # (the year ripped whenever it is known: two rips of one pressing are named
                        # apart by it whichever is planned first, and a folder TagMender named so
                        # plans the same again)
                        rel_tags[k_] = [v_]
                rel_tags["~rip_vinyl"] = ["1"]
        # a Partial album whose files already name a release (Picard's or TagMender's tags):
        # only what they lack is filled; their date, album, titles and mark stay as they are
        held = partial and _names_release(kept)
        # (HF-5: tracks missing are noted by the engine, in the report only; no tag)
        if held:
            entry["notes"].append("Partial identification on files that already name a release: only empty "
                                  "fields filled, their release tags and TagMender mark left as they are")
        win_split, split = {}, False
        apart = self._versions_apart(kept, targets, template, rel_tags) \
            if identified and op in ("copy", "move") and not flat and not vsplit else False
        if apart:
            entry["notes"].append("versions of one disc (" + ", ".join(apart) + ") would be named alike: each "
                                  "goes into a folder of its own, named after it, inside the album's (or its disc's) folder")
        naming_with = plugins.working()                   # (a $function of a plugin failing while naming)
        # REP-2: the credits TagMender's own earlier jobs wrote that this identification gives the
        # file no more (CRD-1 scoped a Discogs credit to its tracks): taken back - only on an
        # album proven again (exact, at the replace threshold, not held, every database answering)
        # (DSC-14b / DSC-16 / DSC-12a: a closest box, not every disc proven - its pressing fields fill
        # only, no credit taken back, its unproven mark kept)
        closest_box = identified and bool(set_hold or set(getattr(prop, "reason_codes", None) or ()) & set(SET_HOLD_CODES))
        # (any other pick only the closest of pressings alike - a tie-break, the country order: one pressing
        # in each file, the pick's - its pressing fields written whatever the score, an earlier TagMender
        # job's values of another pressing taken back (REP-1); your own values stay only where the pick
        # gives none)
        one_pick = identified and not closest_box and tier_of(prop) == "exact" and \
            bool(getattr(prop, "guessed_pick", False))
        pick_hist = {}
        if one_pick:
            import match_albums as _ma
            pick_hist = _ma.tagmender_originals([str(x) for x in kept])[1]
        own_credits = self._own_credits(prop, kept, tag_conf) \
            if identified and not (partial or album_only or unproven or held or closest_box
                                   or getattr(prop, "guessed_pick", False)) else {}
        stale_credits = {}
        carried_dg = set()            # (DGL-LOC L3: the files already carrying the Discogs release written)
        for f in kept:
            try:
                before = tagio.read(f)
            except tagio.Unsupported as exc:
                entry["skipped"].append({"file": str(f), "label": "Skipped", "rule": "unsupported_format",
                                         "matched": str(exc)})
                continue
            try:
                ino = (os.stat(f).st_dev, os.stat(f).st_ino)
            except OSError:
                ino = None
            if ino and self._inodes.get(ino, str(f)) != str(f):
                entry["skipped"].append({"file": str(f), "label": "Skipped", "rule": "same_file",
                                         "matched": f"the same file as {self._inodes[ino]} (a hard link); "
                                                    "left where it is"})
                continue
            if ino:
                self._inodes[ino] = str(f)
            target = dict(targets.get(f) or {})
            # (what a script did to a user tag spelled like a field kept elsewhere: by itself)
            cust_set = {k: target.pop(k) for k in [k for k in target if k.startswith("~custom:")]}
            cust_rm = [x for x in (target.get("~remove") or []) if x.startswith("~custom:")]
            if cust_rm:
                target["~remove"] = [x for x in target["~remove"] if not x.startswith("~custom:")]
            # (the file as it will be: without what the release or a script deletes)
            gone_ed = {x for x in (target.get("~remove") or [])
                       if x not in target and p.policy(x) not in ("preserve", "lock", "fill_missing")}
            as_tagged = {**{k: v for k, v in before.items() if k not in gone_ed}, **target, **rel_tags}
            tag_ed = naming.edition(as_tagged, album_mode) if album_mode != "off" else ""
            rip_ed = naming.album_rip_edition(as_tagged, album_mode)
            if rip_ed:
                # VIN-12 / VIN-13 (decided 2026-11-21, 2026-11-29, 2026-12-02): a vinyl rip's Album tag
                # names the rip as its folder does - "Lateralus [2005 Vinyl Rip 61422-3116-1]" -, so
                # two rips of one pressing are two albums in a player too; always, whatever the album
                # edition option, and its pressing unproven too ("[Vinyl Rip PBTHAL ripped 2012]",
                # never another pressing's year or number) - as the Discogs Enrichment plugin does
                tag_ed = rip_ed
                if getattr(self, "_in_place_note", None) and not as_tagged.get("~rip_plain"):
                    # VIN-12: another copy of this release is filed (or planned) where this rip would
                    # be named - the same title and bracket, so a player (LMS: title, release ID,
                    # discs, artist) would make the two one album: this copy, tagged where it is,
                    # adds its own resolution ("32-192"), "copy 2" when it has none known
                    import vinylrip
                    res = vinylrip.resolution_name(vinylrip.resolution_of([str(f) for f in prop.files]))
                    tag_ed = f"{tag_ed} {res or 'copy 2'}"
            # (never on a Partial or album-only album: its edition would be read from an unproven
            # media tag)
            if identified and (not unproven or tag_ed == "HD" or rip_ed) and tag_ed and (target.get("album") or [""])[0]:
                album = str(target["album"][0])
                if re.search(r"(?:Remaster|Reissue)(?: HD)?$", tag_ed):
                    # ED-6: a version mark as general as "Remastered" says no more than the edition
                    # ("Bridge Of Sighs [Remastered]" + "1999 Remaster"): the edition takes its place
                    album = _GENERIC_VERSION_MARK.sub("", album) or album
                named = naming.edition_name({"media": [tag_ed]})
                if named:
                    # ED-3b: the edition named with its year ("[2023 Deluxe Edition]") takes the place of
                    # the same name in the title's brackets - never "(Deluxe Edition) [2023 Deluxe Edition]"
                    album = re.sub(r"\s*[\(\[]" + re.escape(named) + r"[\)\]]", "", album, flags=re.I).strip() or album
                if not album.endswith(f" [{tag_ed}]"):      # "I" -> "I [2019 Vinyl]", once
                    target["album"] = [f"{album} [{tag_ed}]"] + list(target["album"][1:])
            if held:
                target = {k: v for k, v in target.items()
                          if (k.startswith("~") and k != "~remove") or not before.get(k)}
                target.pop("tagmender", None)
                target.pop("tagmender_reason", None)
            elif partial:
                # the date is the album's first release, filled only where the file has none: a
                # date the file already carries may be its own pressing's (a 2009 reissue)
                if before.get("date"):
                    target.pop("date", None)
                # (always: what tells you, Picard and a later run that no release was proven)
                target["tagmender"] = ["Partial"]
                target["tagmender_reason"] = [entry["identification"]["reason"]]
                target["discogs_pressing"] = ["unproven"]      # (PRF-1: the plugin's mark too)
            elif self._album_tier == "recording" and len(prop.files) > 1 and not target.get("musicbrainz_recordingid"):
                pass                                       # (FBK-4: a file not identified: left as it is)
            elif album_only or (self._album_tier == "recording" and len(prop.files) > 1):
                # (FBK-4: an album's files tagged as their recordings - no release, no album proven)
                target["tagmender"] = ["Partial"]          # (its release not proven: see above)
                target["tagmender_reason"] = [entry["identification"].get("reason") or prop.reason or ""]
                if album_only:
                    target["discogs_pressing"] = ["unproven"]  # (PRF-1: the plugin's mark too)
            elif guessed:
                # TIE-1 (2026-11-20): the guessed pressing written in full is no proof: Partial, so a
                # later run, the watcher and `tagmender unresolved` try it again
                target["tagmender"] = ["Partial"]
                target["tagmender_reason"] = [_guessed_reason(prop)]
            elif identified and p["mark_resolved"]:
                target.setdefault("tagmender", ["Resolved"])
                if not before.get("tagmender_reason"):
                    target.setdefault("tagmender_reason", [])
            if identified and set_hold and target.get("tagmender"):
                # (ARCHITECTURE_V2 1b: a box not every disc of which is proven, written without a tick -
                # Partial with its reason, so a later run, the watcher and `tagmender unresolved` try it
                # again; never proof of the copy)
                target["tagmender"] = ["Partial"]
                target["tagmender_reason"] = [set_hold]
            if identified and getattr(prop, "kept_in_place", "") and target.get("tagmender"):
                # (1b: the closest - Partial with why, so a later look-up replaces it)
                target["tagmender"] = ["Partial"]
                target["tagmender_reason"] = [reasons.encode(str(prop.reason or prop.kept_in_place),
                                                             prop.reason_codes or None)]
                if getattr(prop, "busy_closest", "") and before.get("tagmender"):
                    # (a database did not answer: the mark an earlier run left stays, said in the notes)
                    was = f"{(before.get('tagmender') or [''])[0]}" + (
                        f" ({(before.get('tagmender_reason') or [''])[0]})" if before.get("tagmender_reason") else "")
                    line = f"the earlier TagMender mark is kept while {prop.busy_closest} does not answer: {was}"
                    if line not in entry["notes"]:
                        entry["notes"].append(line)
                    target.pop("tagmender", None)
                    target.pop("tagmender_reason", None)
            if identified and not held and (target.get("tagmender") or (
                    not p["mark_resolved"] and not getattr(prop, "busy_closest", "")
                    and (before.get("tagmender_pressing") or before.get("tagmender_notes")))):
                # (REL-2 review, 2026-12-07: without the Resolved mark, a tier or notes an earlier run
                # left are still reconciled - never while a busy database keeps the earlier mark)
                # PRS-1 (ARCHITECTURE_V2 1b item 4): the pressing's tier - proven, inferred, or the
                # original standing in - and what decided it (the runner-up, the clues)
                # (written whenever the pressing is inferred; "proven" and "original" - already told by
                # TAGMENDER=Resolved and TAGMENDER=Partial with DISCOGS_PRESSING=unproven - only where
                # the file holds another tier, so no file is rewritten for the mark alone)
                ptier = pressing_tier_of(prop)
                had = str((before.get("tagmender_pressing") or [""])[0])
                if ptier and (ptier in ("catalogue", "inferred") or (had and had != ptier)):
                    target["tagmender_pressing"] = [ptier]
                if getattr(prop, "pressing_notes", ""):
                    target["tagmender_notes"] = [prop.pressing_notes]
                elif before.get("tagmender_notes") and str((before.get("tagmender_notes") or [""])[0]).startswith(("pressing ", "release by ", "original release: ")):
                    target["~remove"] = list(target.get("~remove") or []) + ["tagmender_notes"]
            if not identified and p["unresolved"]["action"] in ("leave", "mark", "move"):
                target = {"tagmender": ["Unresolved"], "tagmender_reason": [entry["identification"]["reason"]]}
                if _busy(prop) and before.get("tagmender"):
                    target = {}             # (OUT-3: an earlier run's mark stays while a database is busy)
            removals = ["tagmender_reason"] if identified and not (partial or album_only or guessed or set_hold
                                                                   or getattr(prop, "kept_in_place", "")) and \
                before.get("tagmender_reason") and \
                str((before.get("tagmender") or [""])[0]).lower() in ("unresolved", "partial") else []
            if identified and not (partial or album_only or guessed or unproven or set_hold
                                   or getattr(prop, "guessed_pick", False)) and before.get("discogs_pressing"):
                removals.append("discogs_pressing")      # (PRF-1: proven now - the plugin's mark goes too)
            # an earlier run's gap list and web page, once the album as identified now carries
            # neither (the folder is complete again, or a release was proven since)
            # (the page only when it is a shop's or encyclopedia's and a release is proven now:
            # a Discogs or MusicBrainz page the files name stays, as does any on a Partial album)
            if identified and not held:
                exact = not (partial or album_only or unproven)
                removals += [k for k in ("tagmender_missing", "tagmender_source")
                             if before.get(k) and not target.get(k) and p.policy(k) not in ("preserve", "lock")
                             and (k != "tagmender_source" or (exact and _shop_page(before[k])))]
                # CTY-1: a "release country" that is no country - a rip group's name the files also
                # carry as their label, comment or encoder ("PMEDIA") - goes, when the release named
                # none to replace it (a country name or code of any kind stays)
                # (only where this level writes a release country: never at Basic, never a field
                # level_fields drops, never on an album only or Partial - and never one a preserve,
                # lock or fill_missing policy, Picard's "Preserve these tags" too, keeps)
                import levels as _lvc
                tier_ = "album_only" if album_only else "partial" if partial else ""
                if _junk_country(before) and not target.get("releasecountry") and \
                        p.policy("releasecountry") not in ("preserve", "lock", "fill_missing") and \
                        _lvc.restrict({"releasecountry": ["XW"]}, p, tier=tier_).get("releasecountry"):
                    removals.append("releasecountry")
            # what Picard would delete (compilation on a release not by Various Artists, what a
            # tagger script $delete-s) - never a field the profile preserves or locks
            removals += [tagio.canonical(f, x) for x in (target.pop("~remove", None) or [])
                         if x not in target and p.policy(x) not in ("preserve", "lock", "fill_missing")
                         and x != "itunes_cddb_1"]      # (Picard's $delete leaves iTunes' own COMM there)
            # Picard's hidden variables (%_multiartist%, what a tagger script $set): for the file
            # naming script only, never written
            hidden = {"_" + k[1:]: v for k, v in {**tagio.file_vars(f), **target}.items()
                      if k.startswith("~") and len(k) > 1 and k != "~remove"}
            mb_length = target.get("~length")   # (the release's track length: Submit AcoustIDs checks by it)
            target = {k: v for k, v in target.items() if not k.startswith("~")}
            # what the format has a place for, as it will hold it (an ID3v2.3 tag joins values ...)
            whole = target                # (the file's fields as Picard has them for naming, held or not)
            raw = {k: v for k, v in target.items() if tagio.holds(f, k)}
            # (a total kept in its number's field - "5/9", trkn (5, 9) - which Picard makes from
            # the track's fields: a number removed or unset takes no total; a total unset leaves
            # the number alone in it. What is written only: the file is named from its fields
            # as Picard names it, below)
            removals_named = list(removals)
            unset_ = self.__dict__.get("_unset", {}).get(str(f), set())
            # (Vorbis and APEv2 keep a described comment in COMMENT as "text (desc)", which Picard
            # writes whole from the track's comments: a plain comment a script unset goes)
            if "comment" in unset_ and "comment" not in raw and before.get("comment") and \
                    (any(k_.startswith("comment:") and raw[k_] for k_ in raw) or
                     any(k_.startswith("comment:") and v_ for k_, v_ in before.items())) and \
                    tagio.family_of(f) in ("vorbis", "apev2") and \
                    p.policy("comment") not in ("preserve", "lock", "fill_missing") and "comment" not in removals:
                removals.append("comment")
            for num_, tot_ in tagio.combined_pairs(f):
                if (num_ in removals or num_ in unset_) and num_ not in raw:
                    raw.pop(tot_, None)
                elif p.policy(num_) in ("preserve", "lock") and not before.get(num_) and \
                        p.policy(tot_) not in ("preserve", "lock") and not before.get(tot_):
                    raw.pop(tot_, None)          # (no number of its own, kept so: no place for a total)
                elif tot_ in unset_ and tot_ not in raw and tot_ not in removals and before.get(tot_) and \
                        p.policy(tot_) not in ("preserve", "lock", "fill_missing"):
                    removals.append(tot_)                    # (a total Picard preserves stays)
            fmt = tagio.file_options(f, self._file_settings())       # (Picard: ID3v2 version, ID3v1, ...)
            target = tagio.stored(f, raw, fmt)
            for k_, v_ in list(target.items()):   # (a value the format holds as none - an M4A total 0: the
                if v_ is None and raw.get(k_) and before.get(k_) and k_ not in removals and \
                        p.policy(k_) not in ("preserve", "lock", "fill_missing"):              # file's goes)
                    removals.append(k_)
                    target.pop(k_)
            if raw.get("comment") and not target.get("comment") and before.get("comment") and \
                    p.policy("comment") not in ("preserve", "lock", "fill_missing"):
                # (a Vorbis/APEv2 comment "text (desc)" is the described comment: the file's
                # plain comment it replaces goes, as Picard replaces it)
                removals.append("comment")
            # (a Vorbis total only inside "5/9" is none, as Picard reads it; one under one of its two
            # names is written under both when the file is written, as Picard saves it)
            v_inside, v_one = tagio.vorbis_totals(f)
            before_d = {k_: v_ for k_, v_ in before.items() if k_ not in v_inside}
            for num_, tot_ in tagio.NUMBER_PAIRS:      # (and the number is "5/9" as it stands: rewritten)
                if tot_ in v_inside and before.get(num_) and before.get(tot_):
                    before_d[num_] = [f"{before[num_][0]}/{before[tot_][0]}"]
            proven_here = proven_fields(prop) if identified else frozenset()
            if one_pick:
                wide = getattr(proven_here, "wide", False)
                proven_here = ProvenFields(set(proven_here) | {k for k in target if _vals(target.get(k)) and (
                    k in CLOSEST_FILL_ONLY or _ma.pressing_field(k) or k == "musicbrainz_releasegroupid")})
                proven_here.wide = wide
            changes, rows = diff_tags(before_d, target, p, conf if identified else 100.0, removals,
                                      proven_here, fill_only=CLOSEST_FILL_ONLY if closest_box else frozenset())
            if one_pick:
                for k in sorted(CLOSEST_FILL_ONLY):
                    hit = (pick_hist.get(str(f)) or {}).get(k)
                    have = _vals(before_d.get(k))
                    if _vals(target.get(k)) or not have or hit is None or list(have) != list(_vals(hit[1])):
                        continue
                    # (another pressing's value TagMender wrote, the pick giving none: back to the file's own)
                    was = [v for v in hit[0] if str(v).strip()]
                    changes[k] = was or None
                    rows.append({"field": k, "before": have, "after": was,
                                 "action": "restored (as before TagMender's job)" if was else "removed"})
            if identified:
                _numbered_with_ids(before_d, target, p, changes, rows)
                _total_with_number(before_d, target, p, changes, rows)
            if rip_line and not held and self._vinyl_file(targets.get(f) or {}, unproven):
                self._rip_comment(f, before, changes, rows, p, rip_line,
                                  "album_only" if album_only or unproven else "partial" if partial else "")
            # (filled by the engine only for: an album only (TAG-3's pressing fields), an album held
            # whose pick TagMender withdrew (TAG-1), TRK-4b's disc numbers TagMender's own job wrote)
            back = (getattr(prop, "restore", None) or {}).get(str(f))
            took_back = []
            for k_, v_ in (back or {}).items():
                # TAG-3 / REP-1: what TagMender's earlier job wrote of a pressing, taken back on an
                # album only (as it was before that job; removed when it was empty)
                if p.policy(k_) in ("preserve", "lock"):
                    rows.append({"field": k_, "before": _vals(before.get(k_)), "after": _vals(before.get(k_)),
                                 "action": "kept (your field policy)"})
                    continue
                v_ = _vals(v_)
                if not v_ and k_ == "date":
                    # (a date empty before TagMender's job: the album only's own date - the album's
                    # original date - where it has one, as on a file with no date)
                    v_ = _vals(target.get("date"))
                changes[k_] = v_ or None
                if v_ != _vals(before.get(k_)):          # (what the report says was taken back)
                    took_back.append(k_)
                rows = [r for r in rows if r.get("field") != k_]
                rows.append({"field": k_, "before": _vals(before.get(k_)), "after": v_,
                             "action": "restored (as before TagMender's job)" if v_ else "removed"})
            import levels as _lv
            for k_, v_ in _stale_credits(f, before, whole, (own_credits or {}).get(str(f)), p,
                                         changes, removals, getattr(prop, "credits_read", None)).items():
                changes[k_] = v_ or None
                rows = [r for r in rows if r.get("field") != k_]
                rows.append({"field": k_, "before": _vals(before.get(k_)), "after": v_,
                             "action": "restored (as before TagMender's job)" if v_ else "removed",
                             "note": "written by TagMender's earlier job; this release no longer credits it "
                                     "on this track"})
                stale_credits[k_] = stale_credits.get(k_, 0) + 1
            if identified and tag_conf >= _threshold(p, "replace_min_confidence") \
                    and _lv.level(p) != "basic":
                join_ = tagio.v23_join(f, fmt) if cust_set else None
                for k_, v_ in cust_set.items():
                    if join_ and len(_vals(v_)) > 1:         # (an ID3v2.3 TXXX: its values joined, as written)
                        v_ = [join_.join(_vals(v_))]
                    if _vals(v_) and _vals(v_) != _vals(before.get(k_)):
                        changes[k_] = _vals(v_)
                        rows.append({"field": k_[8:], "before": _vals(before.get(k_)), "after": _vals(v_),
                                     "action": "changed by a tagger script (a user tag)"})
                for k_ in cust_rm:
                    if _vals(before.get(k_)) and k_ not in cust_set:
                        changes[k_] = None
                        rows.append({"field": k_[8:], "before": _vals(before.get(k_)), "after": [],
                                     "action": "removed by a tagger script (a user tag)"})
            riff_copied = []
            if changes:                   # (a WAV's fields kept only in its RIFF INFO: into ID3, as Picard)
                for k_ in sorted(tagio.riff_only(f)):
                    if k_ not in changes and k_ not in removals and before.get(k_) and p.policy(k_) != "lock" and \
                            _lv.restrict({k_: before[k_]}, p).get(k_) and tagio.holds(f, k_):
                        # (as the frame holds it - a date that is no date, a genre "(17)", may read
                        # back otherwise: copied as it comes, never failing the album)
                        changes[k_] = _vals(tagio.stored(f, {k_: before[k_]}, fmt).get(k_)) or list(before[k_])
                        riff_copied.append(k_)
                        rows.append({"field": k_, "before": list(before[k_]), "after": list(before[k_]),
                                     "action": "written into the ID3 tag (the file had it in its RIFF INFO only), "
                                               "as the MusicBrainz tag mapping writes it"})
            if changes and "lyrics" not in changes and before.get("lyrics") and p.policy("lyrics") != "lock" and \
                    "lyrics" not in removals and tagio.unsynced_lyrics_only(f):
                changes["lyrics"] = list(before["lyrics"])     # (Picard writes them as LYRICS on saving)
                rows.append({"field": "lyrics", "before": list(before["lyrics"]), "after": list(before["lyrics"]),
                             "action": "written as LYRICS (the file had them as UNSYNCEDLYRICS), "
                                       "as the MusicBrainz tag mapping writes them"})
            if changes:                   # (only when the file is written anyway)
                for tot_ in ("totaltracks", "totaldiscs"):
                    # (a total the file has under both names, or not Vorbis - ID3 "1/03" -: on a
                    # Partial or album-only album its "03" is written plain too, as below)
                    if tot_ in v_one or tot_ in changes or tot_ in removals or tot_ in unset_ or \
                            not before.get(tot_) or not unproven or not tagio.holds(f, tot_) or \
                            p.policy(tot_) in ("preserve", "fill_missing", "lock"):
                        continue
                    after_ = [_plain_number(v_) for v_ in before[tot_]]
                    if after_ != list(before[tot_]):
                        changes[tot_] = after_
                        rows.append({"field": tot_, "before": list(before[tot_]), "after": after_,
                                     "action": "leading zero dropped, as an exact match writes it"})
                for tot_ in v_one:
                    # (not one a script unset - Picard then has no total to write - unless preserved)
                    if tot_ not in changes and before.get(tot_) and tot_ not in removals and \
                            p.policy(tot_) != "lock" and \
                            (tot_ not in unset_ or p.policy(tot_) in ("preserve", "fill_missing")):
                        # (its value as it is; on a Partial or album-only album, which writes no
                        # total of its own, the file's "03" is written plain, "3", as an exact match
                        # writes the release's - TagMender has no option to pad numbers - unless
                        # the profile, or Picard's preserved tags, keep the field as it is)
                        plain = unproven and p.policy(tot_) not in ("preserve", "fill_missing")
                        after_ = [_plain_number(v_) for v_ in before[tot_]] if plain else list(before[tot_])
                        changes[tot_] = after_
                        names_ = "TOTALDISCS and DISCTOTAL" if tot_ == "totaldiscs" else "TOTALTRACKS and TRACKTOTAL"
                        rows.append({"field": tot_, "before": list(before[tot_]), "after": after_,
                                     "action": f"written under both names ({names_}), as the MusicBrainz "
                                               "tag mapping writes it"
                                               + (", leading zero dropped" if after_ != list(before[tot_]) else "")})
            # REC-10: no file left with a MusicBrainz recording ID and no release ID - checked on
            # what the file holds once written (after every step above: a release ID taken back
            # too) - Picard moves such a file out of its album into its "[standalone recordings]",
            # and saving it there writes that as its album (user, 2026-12-05). The recording ID
            # this plan would write is not written; one TagMender's own job left there earlier is
            # taken off (not under your field policy's preserve or lock); one you or another
            # tagger wrote stays. The AcoustID ID stays.
            import match_albums as _ma
            rec_, alb_ = "musicbrainz_recordingid", "musicbrainz_albumid"

            def _will(k_):
                return _vals(changes[k_]) if k_ in changes else _vals(before.get(k_))
            if _will(rec_) and not _will(alb_):
                if rec_ in changes:
                    del changes[rec_]
                    rows = [r for r in rows if r.get("field") != rec_]
                had_ = _vals(before.get(rec_))
                left_ = None
                if had_ and p.policy(rec_) not in ("preserve", "lock"):
                    try:
                        left_ = _ma.tagmender_left(f, rec_)
                    except Exception:
                        left_ = None
                if left_ and _ma._same_values(had_, left_):
                    changes[rec_] = None
                    rows = [r for r in rows if r.get("field") != rec_]
                    rows.append({"field": rec_, "before": had_, "after": [],
                                 "action": "removed (TagMender's own recording ID without a release ID: "
                                           "Picard would file it as a standalone recording, REC-10)"})
            as_is = tagio.fragmented(f)
            named = changes               # (named as its album's other files are, whatever it holds)
            if as_is:                     # (moved or copied with its album as it is, never written to)
                changes, rows = {}, []
                entry["notes"].append(f"{f.name}: a fragmented MP4 - never written to (its audio would no longer "
                                      "play); it goes with its album as it is")
            for note in _release_id_notes(rows):
                # (TAG-4 says it already, with its reason: "takes off your Discogs release ID ... (why)")
                said = note.startswith("removes your ") and any(
                    n.startswith("takes off your " + note[len("removes your "):] + " (") for n in entry["notes"])
                if note not in entry["notes"] and not said:
                    entry["notes"].append(note)
            fe = {"src": str(f), "dst": str(f), "op": "tag" if changes else "none", "changes": changes,
                  "diff": rows, "fingerprint": _fp(f)}
            if "discogs_release_id" not in changes and _vals(before.get("discogs_release_id")) and \
                    _vals(before.get("discogs_release_id")) == _vals(raw.get("discogs_release_id")):
                carried_dg.add(str(f))
            if mb_length:
                fe["length"] = mb_length
            if back:                      # (recorded, even empty: the report tells new plans from old)
                fe["taken_back"] = sorted(k_ for k_ in took_back if k_ in changes)
            if str(f) in self.__dict__.get("_unscripted", {}):
                fe["unscripted"] = self._unscripted[str(f)]
            if riff_copied:
                fe["lenient"] = riff_copied
            if as_is:
                fe["as_is"] = True
            elif tagio.opus_pictures_need_fix(f):
                # (a picture an earlier TagMender wrote with a size and no depth: libopusfile
                # players show no cover - its size cleared, as Picard writes Opus pictures)
                fe["fix_pictures"] = True
                fe["op"] = "tag"
                fe["diff"] = list(fe["diff"]) + [{"field": "picture", "before": ["size without depth"],
                                                  "after": ["no size (Opus players show it)"], "action": "repaired"}]
            if changes and fmt:
                fe["format"] = fmt
            spell = _spelled_names(raw, changes)
            if spell:
                fe["names"] = spell
            if _first_values(raw, changes):
                fe["first"] = _first_values(raw, changes)
            if changes.get("license") and raw.get("license"):
                fe["license_count"] = len(raw["license"])      # (one URL: WCOP; several: TXXX:LICENSE)
            kept_ = sorted(t_ for _n, t_ in tagio.NUMBER_PAIRS if t_ in unset_ and t_ not in changes
                           and p.policy(t_) not in ("preserve", "lock", "fill_missing"))
            if changes and kept_ and not tagio.combined_pairs(f):
                fe["keep"] = kept_                   # (a total a script unset: as the file has it)
            # the file's tags after the write, as values (not as an ID3v2.3 tag joins them: a
            # field the file already holds as the target says is named "A & B", not "A_B")
            merged = {k: (raw[k] if k in raw and _vals(target.get(k)) == _vals(v) else v) for k, v in before.items()}
            merged.update({k: (raw.get(k) or v) for k, v in named.items() if v is not None})
            for k, v in named.items():
                if v is None:
                    merged.pop(k, None)
            if changes and f.suffix.lower() == ".wav":
                # RIFF INFO: every field the file holds, the values as they are (Picard's
                # WAVFile._save writes it from all of the file's metadata)
                unset = self.__dict__.get("_unset", {}).get(str(f), set())
                fe["riff"] = _riff_fields(merged, unset)
            if op in ("copy", "move") or renaming:
                if not identified:      # as it is, with its folders below the profile's source
                    src_root = Path(prop.source_dir)
                    try:
                        rel = f.relative_to(src_root)
                    except ValueError:
                        rel = Path(f.name)
                    real_hold = os.path.realpath(dest_root)
                    if os.path.realpath(str(src_root)).startswith(real_hold.rstrip(os.sep) + os.sep):
                        dst = f                         # already in the holding folder: stays
                    else:
                        compat = p["filenames"].get("compat", "windows")
                        below = Path(*[fnm.safe_component(x, compat) for x in self._below_source(src_root).parts]) \
                            if self._below_source(src_root).parts else Path()
                        dst = dest_root / below / Path(*[fnm.safe_component(x, compat) for x in rel.parts[:-1]]) \
                            / _fit_name(rel.name, p["filenames"])
                    notes = []
                else:
                    # (Picard names a file from all of its fields - those its format has no place
                    # for, or keeps otherwise (a WMA's total tracks, an M4A's "A1"), too)
                    unheld = {k: v for k, v in whole.items() if v and (not tagio.holds(f, k) or
                                                                        (k in raw and k not in target))}
                    names = {**hidden, **merged, **unheld, **rel_tags}
                    set_year = str(getattr(prop, "set_year", "") or "")
                    if set_year:
                        # DSC-20: a set whose parts carry their own years (1977 .. 1980) is named by
                        # one, so its discs share one album folder - for the name only, never written
                        for k_ in ("date", "originaldate", "originalyear"):
                            if names.get(k_) or k_ == "date":
                                names[k_] = [set_year]
                    # (numbers and totals as Picard names a file: the file's own fields with
                    # the track's over them, less what a script deleted - not as written)
                    inside_ = tagio.vorbis_totals(f)[0]     # (a Vorbis "5/9": no total, as Picard reads it)
                    for num_, tot_ in tagio.ID3_PAIRS:
                        for k_ in (num_, tot_):
                            pol_ = p.policy(k_)
                            v_ = whole.get(k_) if whole.get(k_) else (None if k_ in inside_ else before.get(k_))
                            if pol_ in ("preserve", "lock") or (pol_ == "fill_missing" and before.get(k_)):
                                v_ = before.get(k_)          # (kept as the file has it)
                            elif k_ in removals_named and not whole.get(k_):
                                v_ = None
                            if v_:
                                names[k_] = v_
                            else:
                                names.pop(k_, None)
                    for k_, sp_ in tagio.spellings(f).items():     # (the file's own TXXX:EDITION as %EDITION%)
                        if k_ in names and k_ not in whole:
                            names[sp_] = names.pop(k_)
                    for k_, v_ in before.items():                    # (its TXXX:TOTALTRACKS as %TOTALTRACKS%)
                        if k_.startswith("~custom:") and k_[8:] != k_[8:].lower() and k_ not in cust_rm:
                            names[k_[8:]] = _vals(cust_set.get(k_, v_))
                    for rk_ in raw:                     # (a script's $set(MyTag,...) as %MyTag%, not %mytag%,
                        lk_ = tagio.field_name(rk_)     # as Picard's case-sensitive names have it)
                        if rk_ != lk_ and lk_ in names and lk_ not in before and lk_ not in whole:
                            names[rk_] = names.pop(lk_)
                    if folder_mode != "off":
                        # (for the name only: a Picard script working the edition out itself
                        # from %media% and %date% gets the release's first-disc values for every
                        # file; and the album goes in without the edition the Album tag carries -
                        # the folder adds its own)
                        if "$set(_edkind," in template:
                            names.update(rel)
                        if unproven:                      # (the files' own media tag is not proven)
                            names.pop("media", None)
                        al = str((names.get("album") or [""])[0])
                        if tag_ed and al.endswith(f" [{tag_ed}]"):
                            names["album"] = [al[:-len(f" [{tag_ed}]")]]
                    for k_, v_ in _edited_names(naming_edit, f).items():
                        if v_ is None:
                            names.pop(k_, None)
                        elif v_ != KEEP:
                            names[k_] = _vals(v_)
                        elif before.get(k_):
                            names[k_] = before[k_]
                    try:
                        comps = naming.render(template, names, self._picard(), p["filenames"].get("compat", "windows"),
                                              own=f.stem)
                    except naming.TemplateError as exc:          # (a custom script that fails here)
                        comps, notes = None, [f"the naming script failed: {exc}"]
                    dst = None
                    if comps is not None and flat:            # (beside the folder: from the album's own folder down)
                        comps = _from_album_folder(comps, names, p["filenames"].get("compat", "windows"))
                    if comps is not None and renaming:      # (the file's own name only, in its folder)
                        dst, notes = fnm.make_path(f.parent, comps[-1:], f.suffix.lower(), self._name_limits(f.parent))
                        comps = None
                    elif comps is not None:
                        dst, notes = fnm.make_path(dest_root, comps, f.suffix.lower(), self._name_limits(dest_root))
                        if getattr(prop, "one_release_folders", None) and id(entry) not in self.__dict__.setdefault(
                                "_album_last", {}):
                            self._album_last[id(entry)] = self._album_is_last_folder(template, names, comps, f)
                    made = dst
                    if dst is not None and not renaming:
                        # (NAM-7: only an artist's own folder, as the script's first level names it)
                        who = [fnm.safe_component(str(v[0]), p["filenames"].get("compat", "windows"))
                               for k_ in ("albumartist", "artist") for v in [names.get(k_)] if v]
                        top = made.relative_to(dest_root).parts[0] if not flat else ""
                        artist_level = bool(top) and len(made.relative_to(dest_root).parts) > 2 and any(
                            _loose_key(top) == _loose_key(w) for w in who)
                        dst = self._spelled(dst, dest_root, artist_level)
                        if not vsplit:                   # (a split's folder already there is a conflict)
                            dst = self._own_album_dir(dst, prop, kept, album_dirs)
                        # (Windows path shortening cuts each track's folders by its own path's
                        # length: one folder of the album must never become two)
                        try:
                            got = made.parent.relative_to(dest_root).parts
                        except ValueError:
                            got = None
                        if got is not None and len(got) == len(comps) - 1 and \
                                "win_reserved" in self._name_limits(dest_root):
                            compat_ = p["filenames"].get("compat", "windows")
                            keys = [fnm.safe_component(c, compat_) for c in comps[:-1]]
                            for i in range(len(got)):
                                k = tuple(keys[:i + 1])
                                was = win_split.setdefault(k, got[:i + 1])
                                if was != got[:i + 1]:
                                    split = True        # (the most shortened wins, for every track)
                                    if sum(map(len, got[:i + 1])) < sum(map(len, was)):
                                        win_split[k] = got[:i + 1]
                    ver_ = _vals((targets.get(f) or {}).get("~version")) if apart else []
                    if dst is not None and not renaming and ver_:
                        # (a version of a disc another version of the album shares: in a folder of
                        # its own inside the one the naming made - "Disc 02/5.1/201.T.flac")
                        dst = dst.parent / fnm.safe_component(str(ver_[0]), p["filenames"].get("compat", "windows")) \
                            / dst.name
                    lay_ = _vals((targets.get(f) or {}).get("~layer"))
                    if dst is not None and not renaming and lay_:
                        # MED-22c: an SACD layer's copy of a disc, beside its CD layer's copy: in a
                        # folder of that layer's own - "Disc 01 (SACD Stereo)/101.T.flac"
                        dst = _layer_dir(dst, str(lay_[0]), (targets.get(f) or {}).get("discnumber"),
                                         p["filenames"].get("compat", "windows"),
                                         disc_level=self._disc_level(template, names, comps, f))
                        dst = self._spelled(dst, dest_root, artist_level)   # ("disc 01 (sacd stereo)" there)
                entry["notes"] += notes
                if dst is None:
                    entry["conflicts"].append(f"{f.name}: " + (notes[-1] if notes else "no destination path"))
                    continue
                earlier = None
                if op == "copy":
                    legacy = None
                    old_tags = _legacy_names(merged) if identified else None
                    if old_tags is not None:
                        try:
                            legacy, _n = fnm.make_path(
                                dest_root, naming.render(template, {**hidden, **old_tags, **rel_tags}, self._picard(),
                                                         p["filenames"].get("compat", "windows"), own=f.stem),
                                f.suffix.lower(), self._name_limits(dest_root))
                        except naming.TemplateError:
                            legacy = None                 # (the old name cannot be made: no earlier copy by it)
                    # (and the name a version before Picard's Windows path shortening gave it)
                    plain = fnm.make_path(dest_root, comps, f.suffix.lower(), p["filenames"])[0] \
                        if comps is not None and "win_reserved" in self._name_limits(dest_root) else None
                    earlier = self._earlier_copy(dst, f, dest_root, [legacy, plain])
                if earlier is not None:
                    # copied by an earlier run: bring the copy's tags up to date, nothing else
                    dst = earlier
                    self.claimed[fnm.fold(dst)] = str(f)
                    have = tagio.read(dst)
                    fmt2 = tagio.file_options(dst, self._file_settings())    # (as the copy holds them)
                    changes2, rows2 = diff_tags(have, tagio.stored(dst, raw, fmt2), p,
                                                conf if identified else 100.0, removals)
                    fe.pop("as_is", None)
                    if tagio.fragmented(dst):            # (the copy as it is: never written to)
                        changes2, rows2 = {}, []
                        fe["as_is"] = True
                    fe.pop("format", None)
                    if changes2 and fmt2:
                        fe["format"] = fmt2
                    fe.pop("names", None)
                    if _spelled_names(raw, changes2):
                        fe["names"] = _spelled_names(raw, changes2)
                    fe.pop("first", None)
                    if _first_values(raw, changes2):
                        fe["first"] = _first_values(raw, changes2)
                    fe.pop("riff", None)
                    if changes2 and dst.suffix.lower() == ".wav":       # (the copy's own INFO, as for any file)
                        now2 = {k: v for k, v in have.items() if not k.startswith("~")}
                        now2.update({k: (raw.get(k) or v) for k, v in changes2.items() if v is not None})
                        fe["riff"] = _riff_fields(now2, {k for k, v in changes2.items() if v is None})
                    fe.pop("fix_pictures", None)
                    if not fe.get("as_is") and tagio.opus_pictures_need_fix(dst):     # (the copy's own cover)
                        fe["fix_pictures"] = True
                        rows2 = list(rows2) + [{"field": "picture", "before": ["size without depth"],
                                                "after": ["no size (Opus players show it)"], "action": "repaired"}]
                    fe.update(src=str(dst), dst=str(dst), op="tag" if (changes2 or fe.get("fix_pictures")) else "none",
                              changes=changes2, diff=rows2, fingerprint=_fp(dst), copy_of=str(f))
                    entry["files"].append(fe)
                    continue
                twin_ = self.claimed.get(fnm.fold(dst))
                if twin_ and twin_ != str(f) and Path(twin_).parent != f.parent and \
                        twin_ in {fe_.get("copy_of") or fe_["src"] for fe_ in entry["files"]} and \
                        _version_folder(f.parent) and _version_folder(Path(twin_).parent):
                    # MED-22c: two version folders' files ("2.0/" and "5.1/") named alike: never filed
                    # into one folder side by side ("01.B ~814b.flac")
                    entry["conflicts"].append(f"{f.parent.name}/{f.name} and {Path(twin_).parent.name}/"
                                              f"{Path(twin_).name} would be filed as one {dst.name}: versions of a "
                                              "disc are never put in one folder; held for review (MED-22c)")
                    continue
                dst = self._unique(dst, f, entry)
                if dst is None:
                    continue
                fe["dst"] = str(dst)
                if Path(dst) == f or (Path(dst).name == f.name and same_entry(dst, f)):
                    fe["dst"] = str(f)                   # already where the template puts it
                    fe["op"] = "tag" if (changes or fe.get("fix_pictures")) else "none"
                else:
                    fe["op"] = "move" if renaming else op
                    if Path(dst).exists() and os.path.samefile(dst, f) and not _one_name(dst, f):
                        fe["linked"] = True              # the destination is a hard link to this file
                        if op == "copy" and not changes and not fe.get("fix_pictures"):
                            fe["op"] = "none"            # already there
            entry["files"].append(fe)
        if identified and op in ("copy", "move") and not getattr(self, "_in_place_note", None):
            self._one_home(entry, prop)                  # SET-0: one album, one folder
        if identified:
            self._join_files(entry, prop)
        if identified and op == "in_place" and not renaming and not kept_here:
            _disc_folder_moves(entry, targets, _proven(prop))   # DSC-19
        if identified and not kept_here:                 # (HLD-1: tagged where it is, nothing filed)
            # MED-22c: never two layers of one disc in one folder - in this plan, or beside a copy of
            # another layer already there (a CD layer's "Disc 01" for an SACD layer's files)
            by_src = {str(k): v for k, v in targets.items()}
            for d in _mixed_layers(entry["files"], by_src):
                entry["conflicts"].append(f"{Path(d).name}: two layers (media) of one disc would share this "
                                          "folder; held for review (MED-22c)")
            # MED-22c: nor by two albums of this plan (one copy of the disc's CD layer, another of an
            # SACD layer the release names no layer for): which folders each fills, for _layers_apart
            use_ = {}
            for fe in entry["files"]:
                if fe.get("dst"):
                    src_ = fe.get("copy_of") or fe["src"]
                    disc_, _m, _l = _layer_of(by_src.get(src_))
                    use_.setdefault((os.path.dirname(fe["dst"]), disc_), []).append((src_, by_src.get(src_)))
            self._layer_use[id(prop)] = (entry, use_)
            me_, checked = _release_ids(prop), set()
            for fe in entry["files"]:
                disc_, media_, _l = _layer_of(by_src.get(fe.get("copy_of") or fe["src"]))
                key_ = (os.path.dirname(fe.get("dst") or ""), disc_, media_)
                if not fe.get("dst") or key_ in checked or not _is_layer(media_):
                    continue
                checked.add(key_)
                if _layer_there(key_[0], me_, disc_, media_, self._planned):
                    entry["conflicts"].append(f"{Path(key_[0]).name}: another layer of disc {disc_} of this release "
                                              "is filed in this folder; held for review (MED-22c)")
        if getattr(prop, "one_release_folders", None) and entry["files"] and not kept_here and \
                self._one_release_home(entry, prop) is None:
            # DSC-11: album folders one release joins are filed into one album folder - never
            # spread over several (their tags naming it otherwise): held for review
            entry["conflicts"].append("the album folders of this release would be filed into different "
                                      "album folders; held for review (DSC-11)")
        if stale_credits:
            # REP-2: in words, once for the album
            entry["notes"].append(
                "credits TagMender's earlier job wrote that this release no longer gives these tracks "
                "(its credits name the tracks they apply to) are taken back, restored where the file had "
                "a value before: " + ", ".join(f"{k} ({n} file{'s' if n != 1 else ''})"
                                                for k, n in sorted(stale_credits.items())))
        entry["conflicts"] += _linked_tracks(entry, self.roots() + sorted(self._split_roots))
        if identified and getattr(prop, "suspect_lossy", "") and (p.get("quality_action") == "hold" or
                                                                  p.get("quality_action") == "move" and op == "copy"):
            entry["conflicts"].append(f"held for review: the lossless files look converted from lossy "
                                      f"({prop.suspect_lossy})")
        if self._unwritable(entry) and not entry["files"] and not entry["conflicts"]:
            entry["status"] = "skipped"
            entry["label"] = "Skipped"
            return entry
        if vsplit:
            self._split_folder(entry, vsplit)
        entry["conflicts"] = list(dict.fromkeys(entry["conflicts"]))
        if split:
            # Windows path shortening cut the album's folders differently for its tracks (each
            # by its own path's length: discs with names of different lengths): planned again
            # with the most shortened folders for all of them - one album, one folder
            forced = self.__dict__.setdefault("_win_dirs", {})
            key = self._win_album
            norm = {}                       # (each folder's shortened parent: the one chosen for it)
            for k_ in sorted(win_split, key=len):
                v_ = tuple(win_split[k_])
                norm[k_] = (norm[k_[:-1]] + v_[-1:]) if k_[:-1] in norm else v_
            tries = self.__dict__.setdefault("_win_tries", {})
            if tries.get(key, 0) < 2 and forced.get(key) != norm:
                tries[key] = tries.get(key, 0) + 1
                forced[key] = norm
                mine = {str(x) for x in files}
                for k_ in [k_ for k_, v_ in self.claimed.items() if v_ in mine]:
                    del self.claimed[k_]
                return self.album(prop)
            entry["conflicts"].append("the album's folders are too long for Windows' path length and could not be "
                                      "shortened alike for all its tracks; shorten the names (profile "
                                      "abbreviations) or set tagger.windows_long_paths")
        late = plugins.broken_since(naming_with)
        if late:                                  # (some tracks named with its function, the rest without)
            entry["conflicts"].append("the plugin " + ", ".join(dict.fromkeys(pid for pid, _w in late)) +
                                      " failed while this album's files were named and is switched off; "
                                      "preview it again for names made without it (" + late[0][1] + ")")
        if entry["conflicts"]:
            # (HLD-1: one blocked for filing only is planned again tagged where it is - build)
            entry["status"] = "blocked"
            return entry
        # 4. companion files go with an album that moves or is copied
        # (and, with the profile's covers and misc folders, the album's pictures and papers go
        # into them - also for an album tagged where it is: its own folder is tidied)
        moved = [fe for fe in entry["files"] if fe["op"] in ("copy", "move")]
        # (only a proven album's folder is tidied: one nothing identified may not be an album at
        # all - a downloads folder of loose tracks beside your own photos and notes)
        sub = tidy.settings(p) if identified else None
        tidy_here = bool(sub) and not moved and self._tidies_here(entry)
        if moved or tidy_here:
            # every file of the album, those already in place too: their folder is the album's
            # (DSC-12: the files of the album it joins are no part of its companions' places)
            pairs = {fe.get("copy_of", fe["src"]): fe["dst"] for fe in entry["files"] if not fe.get("joined")}
            src_root = Path(prop.source_dir)
            real_src = os.path.realpath(src_root)
            at_root = real_src in self.library_roots() or (real_src in self.roots() and len(pairs) == 1)
            who, single = _album_artist(prop)
            sort = [x for x in ((prop.targets[0] if prop.targets else {}).get("albumartistsort") or []) if x != who]
            how, tidy_of = {}, {}
            joined = getattr(prop, "one_release_folders", None)
            if vsplit:              # (each version takes its own; what both share is copied to each)
                comps, why_not, how = _split_companions(vsplit, pairs, p, moved[0]["op"],
                                                        extra=tidy.extensions(sub))
                own_from = {c for c, _w in comps} if why_not == SHARED_FOLDER_NOTE else set()
            elif joined:
                # DSC-11: album folders one release joins - each folder's own files go with the
                # album: its discs' into their disc folders, its own (cover, scans, notes) to the
                # album's root (filed) or stay in its own folder (tagged where it is)
                comps, why_not, own_from, tidy_of = self._one_release_companions(
                    entry, prop, pairs, artist=[who] + sort, single=single, extra=tidy.extensions(sub))
            else:
                # MOV-3: the folder you named (planned on its own, a watched album re-checked) is the
                # album's own folder when its name is the album's ("2016 - 3 [SACD DSD64]" for "3"):
                # every file goes. A named folder of another name ("Downloads") keeps its files, as a
                # watched or library folder always does
                whole = bool(identified) and real_src not in self.fixed_roots() and \
                    real_src not in self.library_roots() and \
                    (real_src not in self.extra_roots or _named_after_album(src_root, prop))
                copies = [] if at_root else second_copies(getattr(prop, "group_files", None), pairs, src_root)
                # DSC-12: some discs of a release, filed as the whole release into one disc folder of
                # its album ("Double/Disc 02", joining the album you have, or "Disc 01" alone): the
                # folder's own pictures and folders (cover, scans) are the album's - at its root,
                # beside what is there under another name, never over it; its rip log and cue sheet
                # stay with its disc
                lands = {Path(d_).parent for d_ in pairs.values()}
                root_to = None
                if _lone_discs(prop) and len(lands) == 1 and not vsplit:
                    land = next(iter(lands))
                    if _DISC_NAME.match(land.name) and not _LAYER_DIR.search(land.name) and \
                            Path(prop.source_dir) in {Path(s_).parent for s_ in pairs} and \
                            os.path.realpath(land) != os.path.realpath(prop.source_dir):
                        root_to = land.parent
                comps, why_not = _companions(src_root, pairs, p, shallow=at_root, tracks_only=at_root,
                                             artist=[who] + sort,
                                             single=single, extra=tidy.extensions(sub), everything=whole,
                                             copies=copies, beside=self._beside_copy(pairs, prop),
                                             root_to=root_to)
                if root_to is not None:
                    # (the album's own front cover at its root - folder.jpg, cover.jpg, front.png ...:
                    # the disc's own goes into its disc folder, so players keep the album's art)
                    def front(n_):
                        return bool(tidy.FRONT.match(Path(n_).stem)) and Path(n_).suffix.lower() in tidy.COVER_EXT
                    try:
                        has_front = any(front(n_) for n_ in os.listdir(root_to))
                    except OSError:
                        has_front = False
                    if has_front:
                        comps = [(c_, land / w_.name if w_.parent == root_to and front(w_.name) else w_)
                                 for c_, w_ in comps]
                for c in copies:
                    entry["notes"].append(f"{c.name} is a second copy of one of the album's tracks: left where it is")
                own_from = {c for c, _w in comps} if why_not == SHARED_FOLDER_NOTE else set()
                # DSC-1: a set joined from disc folders side by side ("Album CD1", "Album CD2"):
                # each other disc folder's scans, logs and cue sheets go with its music
                others = sorted({Path(f).parent for f in pairs if Path(f).parent != src_root
                                 and src_root not in Path(f).parents})
                for od in others:
                    if os.path.realpath(od) in self.roots():
                        continue                     # (never a watched or library folder itself)
                    mine = {f: d for f, d in pairs.items() if Path(f).parent == od}
                    more, why2 = _companions(od, mine, p, artist=[who] + sort, single=single,
                                             extra=tidy.extensions(sub), everything=bool(identified))
                    comps += [c for c in more if c not in comps]
                    if why2 == SHARED_FOLDER_NOTE:       # (that folder's own: told, and marked one by one)
                        own_from |= {c for c, _w in more}
                    elif why2:
                        why_not = why_not or why2
            if why_not and not tidy_here:
                entry["notes"].append(why_not)
            base_op = moved[0]["op"] if moved else "move"
            album_dir, homes, fronts = self._tidy_homes(entry, prop) if sub else (None, (), ())
            keep = tidy.likely_fronts([w for _c, w in comps], album_dir, homes, fronts) if sub else set()
            fronted = tidy.fronts_at([w for _c, w in comps], album_dir, homes, fronts, keep) if sub else None
            tidy_at = {}
            if sub and tidy_of:
                # (DSC-11, tagged where it is: each album folder tidied as its own)
                for at in {v for v in tidy_of.values()}:
                    mine_ = [w for c_, w in comps if tidy_of.get(c_) == at]
                    k_ = tidy.likely_fronts(mine_, at[0], set(at[1]), fronts)
                    tidy_at[at] = (at[0], set(at[1]), k_, tidy.fronts_at(mine_, at[0], set(at[1]), fronts, k_))
            for c, want in comps:
                kind = ""
                if sub:
                    album_dir_, homes_, keep_, fronted_ = tidy_at.get(tidy_of.get(c), (album_dir, homes, keep, fronted))
                    tidied, kind = tidy.target(want, album_dir_, homes_, sub, fronts, fronted_, src=c, keep=keep_)
                    bad = tidy.blocked(tidied, album_dir_) if kind else None
                    if bad is not None:
                        # (a file or link already holds the folder's name: the file stays put
                        # rather than fail the album at apply)
                        entry["notes"].append(f"{c.name} is not moved into the {kind} folder: {bad.name} "
                                              f"there is a file or link, not a folder")
                        kind = ""
                    else:
                        want = tidied
                if tidy_here and want == c:
                    continue                                  # (already in its place)
                if want != c and want.exists() and os.path.samefile(want, c) and not _one_name(want, c):
                    entry["notes"].append(f"{c.name} is already at {want} (a hard link); left as it is")
                    continue
                if want != c:
                    want = want.with_name(_fit_name(want.name, p["filenames"]))
                if want != c and want.exists() and not same_entry(want, c) and _same_bytes(want, c, pairs, p):
                    continue                                  # copied there by an earlier run
                op_c = how.get(c, base_op) if want != c else "rewrite"
                first = self._comp_moved.get(str(c))
                if op_c in ("move", "copy") and first is not None and first[0] != id(entry) and not how.get(c):
                    # (a file of a folder two albums of this plan come from: the first one planned
                    # - a set's joined album before a disc planned alone - takes it)
                    entry["notes"].append(f"{c.name} goes with the album planned first ({first[1]})")
                    continue
                dst = c if want == c else self._unique(want, c, entry)
                if dst is None:
                    continue
                if op_c in ("move", "copy") and not how.get(c):
                    self._comp_moved.setdefault(str(c), (id(entry), Path(str(dst)).parent.name))
                ce = {"src": str(c), "dst": str(dst), "op": how.get(c, base_op) if dst != c else "rewrite",
                      "fingerprint": _fp(c)}
                if kind:
                    ce["tidy"] = kind         # (into the album's covers or misc folder)
                if c in own_from:              # (a track's own file, from a folder shared with other music)
                    ce["own"] = True
                if c in how:
                    ce["shared"] = True       # (a split's file both versions share: copied to each)
                if c.suffix.lower() in CUE_LIKE and p.get("companions_rewrite_cues", True) is False:
                    entry["notes"].append(f"{c.name}: kept as it is (cue sheets and playlists are not rewritten); "
                                          "it may name the old file names")
                elif c.suffix.lower() in CUE_LIKE:
                    rel = {os.path.relpath(s_, c.parent): os.path.relpath(d_, dst.parent)
                           for s_, d_ in pairs.items()}
                    rel.update({str(s_): str(d_) for s_, d_ in pairs.items()})       # absolute entries
                    rw = _cue_rewrites(c, rel)
                    if rw and rw[0] is None:
                        entry["notes"].append(f"{c.name}: the new file names cannot be written in its "
                                              f"{rw[1]} encoding; it keeps the old names")
                    elif rw:
                        ce["rewrite"] = {"text": rw[0], "encoding": rw[1]}
                if ce["op"] == "rewrite" and not ce.get("rewrite"):
                    continue                                  # stays where it is, unchanged
                entry["companions"].append(ce)
        # 5. artwork (staged by the artwork provider; never replaces a picture already embedded)
        art = prop.artwork if p["artwork"]["enabled"] else None
        if art and art.get("front") and Path(art["front"]).exists():
            rep = art.get("replace") or {}
            smaller = set(rep.get("embedded") or [])      # tracks whose own cover is too small
            import artwork as _artwork
            embed = [fe["dst"] for fe in entry["files"]
                     if p["artwork"]["embed_front"] and Path(fe["src"]).suffix.lower() in EMBEDDABLE
                     and not fe.get("as_is") and (fe["src"] in smaller or not _artwork.has_front(fe["src"]))]
            embed_replace = [fe["dst"] for fe in entry["files"] if fe["dst"] in embed and fe["src"] in smaller]
            # the album's own folder: for a disc set in "Disc 01", "Disc 02" ... that is the folder
            # holding the disc folders, not the first disc's
            folder = (Path(os.path.commonpath([str(Path(fe["dst"]).parent) for fe in entry["files"]]))
                      if entry["files"] else (None if op == "copy" else Path(prop.source_dir)))
            folder = self._one_release_home(entry, prop) or folder      # (DSC-11: never the folders' parent)
            looks = [folder]
            if folder is not None and entry["files"]:
                from engine import is_disc_dir
                if is_disc_dir(folder):           # one disc of a set ("Album/Disc 01"): the album's folder,
                    looks = [folder, folder.parent]   # where the set's cover is looked for too
                    folder = folder.parent
            # (a picture moving into the covers folder is no longer the album folder's)
            away = {c["src"] for c in entry["companions"] if c["op"] == "move" and c.get("tidy")}
            has_image = folder is None or any(d.exists() and any(x.suffix.lower() in IMAGE_EXT and str(x) not in away
                                                                 for x in d.iterdir())
                                              for d in looks)
            has_image = has_image or any(Path(c["dst"]).parent in looks and Path(c["dst"]).suffix.lower() in
                                         IMAGE_EXT for c in entry["companions"])
            for fe in entry["files"]:
                if fe["dst"] in embed and fe["op"] == "none":   # only the cover is new
                    fe["op"] = "tag" if fe["dst"] == fe["src"] else op
            # (named by Picard's cover_image_filename: cover.jpg unless your Picard says otherwise)
            cover = None if (has_image or not p["artwork"]["files"]) else \
                folder / _artwork.cover_file_name(p, (prop.targets or [{}])[0])
            group = getattr(prop, "group_files", None)
            if cover is not None and _holds_other_music(folder, entry, group):
                cover = None                  # a folder shared with other music: its cover is no one album's
            if cover is not None:
                key = fnm.fold(cover)
                me = f"artwork:{prop.source_dir}:{sorted(_release_ids(prop))}:{sorted(map(str, prop.files))}"
                if self.claimed.get(key) not in (None, me):
                    cover = None                              # another album's file goes there
                else:
                    self.claimed[key] = me
            replaced = None                   # the album's small cover file, now the larger one
            rf = rep.get("file") or _pulled_small_front(entry, art, looks, p)
            if rf and Path(rf).exists() and not _holds_other_music(Path(rf).parent, entry, group):
                try:
                    import artwork as _artwork
                    new = _artwork.as_format(Path(art["front"]), Path(rf).suffix,
                                             ex.STATE_DIR / "staging" / self.job)
                    rw = {"from": str(new), "sha256": hashlib.sha256(new.read_bytes()).hexdigest(),
                          "cover": True}
                    ce = next((c for c in entry["companions"] if c["src"] == rf), None)
                    stays = bool(entry["files"]) and all(fe["dst"] == fe["src"] for fe in entry["files"])
                    if ce is None and stays:              # tagged where it is: the cover beside it
                        ce = {"src": rf, "dst": rf, "op": "rewrite", "fingerprint": _fp(Path(rf))}
                        entry["companions"].append(ce)
                    if ce is None:                        # (copied or moved without it: the source's is not touched)
                        entry["notes"].append(f"{Path(rf).name} stays as it is: it does not go with the album")
                    elif not ce.get("rewrite"):
                        ce["rewrite"] = rw
                        replaced = ce["dst"]
                except Exception as exc:
                    entry["notes"].append(f"{Path(rf).name}: not replaced ({exc})")
            emb = art.get("embed")
            if not emb and embed:                  # (a provider result without its embedding copy)
                try:
                    import artwork as _artwork
                    emb = str(_artwork.embed_copy(Path(art["front"]), ex.STATE_DIR / "staging" / self.job,
                                                  _artwork.profile_embed_side(p["artwork"])))
                except Exception:
                    emb = None
            entry["artwork"] = {"front": art["front"], "embed": emb or art["front"],
                                "source": art.get("source", ""), "why": art.get("why", ""),
                                "embed_into": embed, "file": str(cover) if cover else None,
                                "embed_replace": embed_replace, "replaced_file": replaced,
                                "width": art.get("width"), "height": art.get("height")}
        # 6. lyrics files (.lrc) next to the tracks; never over a file that is already there
        entry["sidecars"] = []
        if identified:
            for fe in entry["files"]:
                text = (prop.sidecars or {}).get(fe["src"])
                dst = Path(fe["dst"]).with_suffix(".lrc")
                if not text or dst.exists() or any(c["dst"] == str(dst) for c in entry["companions"]):
                    continue
                entry["sidecars"].append({"src": fe["src"], "dst": str(dst), "text": text})
        # 7. the artist's photo (Enthusiast and up): into the tracks, as a picture of its own type
        # ("Artist/performer", never in place of another), and as artist.jpg in the artist folder
        # - the album folder's parent, when that folder is named after the album artist and lies
        # inside one of the profile's folders (never a library root, never over a file there)
        entry["artist_photo"] = self._artist_photo(prop, entry, op) if identified else None
        linked = _linked_tracks(entry, self.roots() + sorted(self._split_roots))   # (a linked track that gets only a cover or photo)
        if linked:
            entry["conflicts"] += linked
            entry["status"] = "blocked"
            self._release(entry, prop)                 # (its cover and artist.jpg: another album's to take)
            return entry
        if identified:
            _live_only_quiet(entry, carried_dg)
        if all(fe["op"] == "none" for fe in entry["files"]) and not entry["companions"] and \
                not entry["sidecars"] and \
                not (entry["artwork"] and (entry["artwork"]["embed_into"] or entry["artwork"]["file"])):
            entry["status"] = "unchanged" if entry["status"] == "ready" else entry["status"]
        return entry

    def _tidies_here(self, entry) -> bool:
        """An album that stays where it is gets its covers and misc folders there: tagged in
        place (an in-place profile), or already filed in a move profile's destination - never
        a copy profile's source, nor an album a move profile leaves in its inbox."""
        files = entry["files"]
        if not files or any(fe["dst"] != fe["src"] or fe.get("copy_of") for fe in files):
            return False
        p = self.profile
        if p["operation"] == "in_place":
            return True
        if p["operation"] != "move":
            return False
        # (any library the profile files into: the main one, a source folder's own, the lossy one)
        import profiles
        roots = profiles.filing_roots(getattr(p, "data", p))
        dests = [os.path.realpath(os.path.expanduser(str(r))).rstrip(os.sep) + os.sep for r in roots]
        return any(all(os.path.realpath(fe["src"]).startswith(d) for fe in files) for d in dests)

    def _one_release_home(self, entry, prop, filed=False):
        """DSC-11: the folder of an album a release joins from album folders side by side
        (Proposal.one_release_folders) - filed, the one album folder its files land in (None when
        they land in several: held, _album); its files staying in their folders (tagged, renamed
        where they are), its first folder (its cover, its artist's photo are looked for and put
        there; each folder keeps its own files) - None then when filed. None for any other album."""
        if not getattr(prop, "one_release_folders", None) or not entry["files"]:
            return None
        if all(Path(fe["dst"]).parent == Path(fe["src"]).parent and not fe.get("copy_of") for fe in entry["files"]):
            return None if filed else Path(prop.source_dir)
        # (one album folder: the folder all its music lands in or in a disc folder of - one the
        # naming names after its disc ("Disc 01", "CD1", "Piano Man - Disc 1") or a layer's
        # folder ("Disc 01 (SACD Stereo)"); two album folders side by side are none)
        discs, by = {}, {str(f): t for f, t in zip(prop.files or [], prop.targets or [])}
        for fe in entry["files"]:
            t = by.get(str(fe.get("copy_of") or fe["src"])) or {}
            n = _disc_no((_vals(t.get("discnumber")) or [""])[0])
            discs.setdefault(Path(fe["dst"]).parent, set()).add(n)
        home = Path(os.path.commonpath([str(d) for d in discs]))
        last = self.__dict__.get("_album_last", {}).get(id(entry))
        for d, ns in discs.items():
            if d == home:
                continue
            if last and not re.match(r"Disc \d+ \(SACD", d.name, re.I):
                # (the naming's disc folders are the album's own folders, side by side: no album
                # folder holds them - its scans would land in the artist's folder: held)
                return None
            if d.parent != home:
                return None
            named = bool(_DISC_NAME.match(d.name) or _LAYER_DIR.search(d.name)) or any(
                n is not None and re.search(rf"(?:disc|disk|cd)\s*[-_.]?\s*0*{n}(?!\d)", d.name, re.I) for n in ns)
            if not named:
                return None
        return home

    def _one_release_companions(self, entry, prop, pairs, artist, single, extra):
        """DSC-11: (companions, why not, own, {companion: (album folder, its music's folders)}) of
        an album a release joins from album folders side by side: each folder's own files as
        _companions finds them for that folder alone - its discs' logs, cue sheets and covers with
        their discs, its own (front and scans, notes, not inside a disc folder) at the album's root
        when filed (never into one layer's disc folder; a name another folder's file takes too is
        kept with a suffix: _unique), in its own folder when tagged where it is."""
        home = self._one_release_home(entry, prop, filed=True)
        comps, why_not, own_from, tidy_of = [], "", set(), {}
        for folder in dict.fromkeys(getattr(prop, "one_release_folders", None) or ()):
            src = Path(folder)
            if os.path.realpath(src) in self.roots():
                continue                             # (never a watched or library folder itself)
            mine = {f: d for f, d in pairs.items() if src in Path(f).parents}
            if not mine:
                continue
            real = os.path.realpath(src)
            whole = real not in self.fixed_roots() and real not in self.library_roots()
            copies = second_copies(getattr(prop, "group_files", None), mine, src)
            more, why2 = _companions(src, mine, self.profile, artist=artist, single=single, extra=extra,
                                     everything=whole, copies=copies, root_to=home)
            for c in copies:
                entry["notes"].append(f"{c.name} is a second copy of one of the album's tracks: left where it is")
            comps += [c for c in more if c not in comps]
            if why2 == SHARED_FOLDER_NOTE:
                own_from |= {c for c, _w in more}
            elif why2:
                why_not = why_not or why2
            at = (home or src, frozenset(Path(d).parent for d in mine.values()))
            for c, _w in more:
                tidy_of[c] = at
        return comps, why_not, own_from, tidy_of

    def _tidy_homes(self, entry, prop):
        """(the album's folder, the folders its music lands in, the cover file's name) where its
        covers and misc folders go (tidy.target)."""
        from engine import is_disc_dir
        homes = {Path(fe["dst"]).parent for fe in entry["files"]}
        album = Path(os.path.commonpath([str(h) for h in homes]))
        if is_disc_dir(album):                # (one disc of a set, or "Album/CD1" alone: the album's folder)
            album = album.parent
        album = self._one_release_home(entry, prop) or album     # (DSC-11)
        fronts = ()
        try:
            import artwork as _artwork
            fronts = (Path(_artwork.cover_file_name(self.profile, (prop.targets or [{}])[0])).stem,)
        except Exception:
            pass
        return album, homes, fronts

    def _split_op(self, entry, op, partial, organize_ok, conf):
        """(operation, beside) of one version of a split (engine._versions_split): a move or copy
        profile files it by the naming, as any album; in place - or when it is not proven
        enough to file - it moves into a folder of its own beside the folder it was found in,
        named as the naming names the album's folder (beside). (None, False): not copied."""
        p = self.profile
        why = ("Partial identification (no release proven)" if partial else
               f"confidence {conf:.1f} is below organize_min_confidence {_organize_floor_words(p)}"
               if not organize_ok else "")
        if op == "copy":
            if why:
                entry["notes"].append(f"{why}: not copied")
                return None, False
            return "copy", False
        if op == "move" and not why:
            return "move", False
        if op == "move":
            entry["notes"].append(f"{why}: not filed into the destination; split into a folder beside the "
                                  "one it was in")
        return "move", True

    def _split_folder(self, entry, vsplit):
        """The folder one version of a split goes to (entry["split"]["folder"]); a conflict when
        that folder is there already (another album's, or one made by hand) - never merged into."""
        dsts = [Path(fe["dst"]) for fe in entry["files"]]
        if not dsts:
            return
        folder = Path(os.path.commonpath([str(d.parent) for d in dsts]))
        if _DISC_NAME.match(folder.name) and folder != Path(vsplit["of"]):
            folder = folder.parent
        entry["split"]["folder"] = str(folder)
        real = os.path.realpath(str(folder))
        if real == os.path.realpath(vsplit["of"]):
            return                                        # (named as this version already: it stays)
        if os.path.lexists(folder) and not any(fe.get("copy_of") for fe in entry["files"]):
            entry["conflicts"].append(f"{folder} is there already: the versions are not split into it "
                                      "(rename or move that folder first)")

    def _release(self, entry, prop):
        """A blocked album gives up what it claimed in this plan: its files' names, its cover
        file, the artist folder's artist.jpg (another album of the artist writes it then)."""
        me = f"artwork:{prop.source_dir}:{sorted(_release_ids(prop))}:{sorted(map(str, prop.files))}"
        mine = {str(x) for x in prop.files} | {fe["src"] for fe in entry["files"]} | {me}
        photos = {fnm.fold(sc["dst"]) for sc in entry.get("sidecars") or [] if sc.get("kind") == "artist"} | \
            {fnm.fold(c["src"]) for c in entry.get("companions") or [] if (c.get("rewrite") or {}).get("artist")}
        for k in [k for k, v in self.claimed.items() if v in mine or (k in photos and v == "artist-photo")]:
            del self.claimed[k]
        claims = self.__dict__.get("artist_dirs") or {}
        for dk in list(claims):
            c = claims[dk]
            c["entries"] = [e for e in c["entries"] if e is not entry]
            if not c["entries"]:
                del claims[dk]
            elif c["sidecar"] is not None and c["sidecar"] in (entry.get("sidecars") or []):
                c["sidecar"] = None

    def _artist_photo(self, prop, entry, op):
        import artwork as _artwork
        ap = getattr(prop, "artist_photo", None)
        want = _artwork.artist_settings(self.profile) if ap else None
        if not ap or not want or not entry["files"] or not Path(ap.get("image") or "").exists():
            return None
        album = Path(os.path.commonpath([str(Path(fe["dst"]).parent) for fe in entry["files"]]))
        album = self._one_release_home(entry, prop) or album        # (DSC-11: never the folders' parent)
        title = ((prop.targets[0].get("album") or [""])[0]) if prop.targets else ""
        artist_dir = _artwork.artist_dir_for(album, [ap.get("artist", "")] + list(ap.get("artist_sort") or []),
                                             self.roots(),
                                             self.profile["filenames"]["compat"], title)
        staging = ex.STATE_DIR / "staging" / self.job
        image, source = ap["image"], ap.get("source", "")
        _who, single = _album_artist(prop)
        mine = [Path(fe["src"]) for fe in entry["files"]] if single else ()
        there = _artwork.artist_folder_photo(artist_dir) if artist_dir is not None else None
        download = None                   # (TagMender's download there, which the user's own photo replaces)
        if there is not None and _artwork.written_by_us(there) and ap.get("own"):
            download, there = there, None # (a download TagMender wrote: the user's own photo wins)
        has_image = artist_dir is not None and (there is not None or download is not None or
                                                _artwork.artist_folder_has_photo(artist_dir, mine))
        if there is None and has_image and not ap.get("own"):
            return None                   # (the artist folder has its image - a folder.jpg - and this is a download)
        claims = self.__dict__.setdefault("artist_dirs", {})
        dkey = fnm.fold(artist_dir) if artist_dir is not None else None
        if there is not None:
            # the artist folder (where the album is, or goes) has its photo - the user's own, or
            # one corrected by hand: that one goes into the tracks, never a second one
            try:
                image = str(_artwork._stage(there.read_bytes(), staging)[0])
                data = Path(image).read_bytes()          # (as staged: a PNG made JPEG, the same every run)
                source = f"the artist folder's {there.name}"
            except Exception:
                return None
        elif dkey is not None and dkey in claims and (claims[dkey]["own"] or not ap.get("own")):
            # another album of this folder, this run: its photo
            c = claims[dkey]
            image, source, data = c["image"], c["source"], c["data"]
        else:
            try:                          # (a copy of its own: the photo planned is the photo written)
                image = str(_artwork._stage(Path(image).read_bytes(), staging)[0])
                data = Path(image).read_bytes()
            except Exception:
                return None
        theirs = there is not None and not _artwork.written_by_us(there)
        own_here = theirs or (there is None and (claims[dkey]["own"] if dkey in claims and
                                                 (claims[dkey]["own"] or not ap.get("own")) else bool(ap.get("own"))))
        if dkey is not None:
            c = claims.get(dkey)
            if c is not None and not c["own"] and own_here:
                # the user's own photo came with a later album: it takes over from the download an
                # earlier album of this folder claimed (that album's tracks and the artist.jpg)
                try:
                    emb_own = str(_artwork.embed_copy(Path(image), staging, _artwork.ARTIST_EMBED_MAX_SIDE))
                except Exception:
                    emb_own = None
                for e in c["entries"]:
                    if e.get("artist_photo") and emb_own:
                        e["artist_photo"].update(image=image, embed=emb_own, source=source,
                                                 mark=_artwork.artist_mark(_artwork.photo_identity(data)))
                if c["sidecar"] is not None:
                    c["sidecar"].update({"from": image, "sha256": hashlib.sha256(data).hexdigest()})
                    c["sidecar"].pop("download", None)
                c.update(image=image, source=source, data=data, own=True)
            elif c is None:
                c = claims[dkey] = {"image": image, "source": source, "data": data, "own": own_here,
                                    "entries": [], "sidecar": None}
            c["entries"].append(entry)
        authoritative = own_here
        # the photo's identity - of the artist folder's file, as it is or will be - goes into the
        # description of the picture embedded: a corrected artist.jpg replaces it on a later run
        ident = _artwork.photo_identity(data)
        into, replace = [], []
        if want["embed"]:
            fronts = set((entry.get("artwork") or {}).get("embed_into") or [])
            for fe in entry["files"]:
                ext_ = Path(fe["src"]).suffix.lower()
                if ext_ not in EMBEDDABLE or ext_ in (".m4a", ".mp4") or fe.get("as_is"):
                    continue
                # beside a front cover only (one the track has, or gets now): an artist photo is
                # never a track's only picture - players would show it as the cover
                if not (fe["dst"] in fronts or _artwork.has_front(fe["src"])):
                    continue
                marks = _artwork.our_artist_marks(fe["src"])
                types8 = [t for t, _d in _artwork._pictures(fe["src"])].count(8)
                # replaced only from the artist folder's own photo (the user's word: never by a
                # download), and only where every artist picture in the track is TagMender's
                if authoritative and marks and len(marks) == types8 and any(m != ident for m in marks):
                    into.append(fe["dst"])                 # TagMender's own, from another photo
                    replace.append(fe["dst"])
                elif not _artwork.has_artist_picture(fe["src"]):
                    into.append(fe["dst"])
            for fe in entry["files"]:
                if fe["dst"] in into and fe["op"] == "none":       # only the artist photo is new
                    fe["op"] = "tag" if fe["dst"] == fe["src"] else op
        try:
            emb = str(_artwork.embed_copy(Path(image), staging, _artwork.ARTIST_EMBED_MAX_SIDE))
        except Exception:
            emb, into = None, []
        if want["file"] and artist_dir is not None and not has_image and \
                not os.path.lexists(artist_dir / want["file"]):
            target = artist_dir / want["file"]
            key = fnm.fold(target)
            if self.claimed.get(key) is None and not any(sc["dst"] == str(target) for sc in entry["sidecars"]):
                self.claimed[key] = "artist-photo"
                data = Path(image).read_bytes()
                sc_ = {"src": entry["files"][0]["src"], "dst": str(target), "from": image,
                       "sha256": hashlib.sha256(data).hexdigest(), "kind": "artist",
                       **({} if own_here else {"download": True})}
                entry["sidecars"].append(sc_)
                if dkey is not None and claims.get(dkey) is not None and claims[dkey]["sidecar"] is None:
                    claims[dkey]["sidecar"] = sc_
        if download is not None and own_here and want["file"]:
            # the artist folder's artist.jpg is TagMender's download: the user's own photo, which
            # this album brings, takes its place (the download is kept for undo)
            key = fnm.fold(download)
            if self.claimed.get(key) is None and not any(c["src"] == str(download) for c in entry["companions"]):
                self.claimed[key] = "artist-photo"
                try:
                    new = Path(image) if download.suffix.lower() in (".jpg", ".jpeg") else \
                        _artwork.as_format(Path(image), download.suffix, staging)
                    entry["companions"].append(
                        {"src": str(download), "dst": str(download), "op": "rewrite", "fingerprint": _fp(download),
                         "rewrite": {"from": str(new), "sha256": hashlib.sha256(new.read_bytes()).hexdigest(),
                                     "artist": True}})
                except Exception as exc:
                    entry["notes"].append(f"{download.name}: not replaced by your artist photo ({exc})")
        if not into and not any(sc.get("kind") == "artist" for sc in entry["sidecars"]) and \
                not any((c.get("rewrite") or {}).get("artist") for c in entry["companions"]):
            return None
        return {"image": image, "embed": emb, "embed_into": into, "source": source,
                "artist": ap.get("artist", ""), "mark": _artwork.artist_mark(ident),
                "replace": [x for x in replace if x in into]}

    def _earlier_copy(self, dst: Path, src: Path, dest_root=None, legacy=None):
        """The copy an earlier run made of src into this destination: where TagMender
        recorded it, or at the template's name, or at the suffixed name it was given when the
        plain one was taken, or at the name an older TagMender gave it (legacy). None when
        there is none."""
        want = payload.digest(src)
        if want is None:
            return None
        cands = [Path(p) for p in copies_of(src, dest_root)]
        for d in [dst] + (list(legacy) if isinstance(legacy, (list, tuple)) else [legacy]):
            if d is not None:
                cands += [d, d.with_name(d.stem + fnm.collision_suffix(str(src)) + d.suffix)] + \
                    [d.with_name(f"{d.stem} ({n}){d.suffix}") for n in range(2, 2 + SECOND_NAMES)]
        for cand in cands:
            try:
                if not cand.exists() or os.path.samefile(cand, src) or fnm.fold(cand) in self.claimed:
                    continue
            except OSError:
                continue
            if payload.digest(cand) == want:
                return cand
        return None

    def _prior_album_dir(self, files, dest_root=None) -> Path | None:
        """The album folder an earlier run of a copy profile put this album's copies in (as
        recorded), when they are still there: the album stays there - no second copy when a
        folder clash went away or the template now gives another path."""
        found = {}
        for f in files:
            want = None
            for p in copies_of(f, dest_root):
                p = Path(p)
                if not p.exists():
                    continue
                want = want or payload.digest(f)
                if want is not None and payload.digest(p) == want:
                    d = p.parent.parent if _DISC_NAME.match(p.parent.name) else p.parent
                    found[d] = found.get(d, 0) + 1
                    break
        return max(found, key=found.get) if found else None

    def _versions_apart(self, kept, targets, template, rel_tags) -> list:
        """The versions (%_version%: "Stereo", "5.1" ...) of an album that share a disc (a DVD's or
        Blu-ray's mixes) or whose files the naming script names alike - each is then put in a
        folder of its own, named after it (so a later run knows each version by its folder).
        [] when they are discs of their own (an SACD's layers) and named apart."""
        compat = self.profile["filenames"].get("compat", "windows")
        by_name, seen, by_disc = {}, [], {}
        for f in kept:
            t = targets.get(f) or {}
            ver = _vals(t.get("~version"))
            if not ver or t.get("~layer"):       # (MED-22c: an SACD layer's copy has its own folder)
                continue
            seen.append(str(ver[0]))
            # (two versions on one disc - a DVD's or Blu-ray's mixes: apart too, whatever their
            # names, so a later run knows each version again by its folder)
            by_disc.setdefault(str((_vals(t.get("discnumber")) or ["1"])[0]), set()).add(fnm.fold(str(ver[0])))
            names = {**{"_" + k[1:]: v for k, v in t.items() if k.startswith("~") and k != "~remove"},
                     **{k: v for k, v in t.items() if not k.startswith("~")}, **rel_tags}
            try:
                comps = naming.render(template, names, self._picard(), compat, own=Path(f).stem)
            except Exception:
                continue
            by_name.setdefault(tuple(fnm.fold(c) for c in comps), set()).add(fnm.fold(str(ver[0])))
        if not any(len(v) > 1 for v in list(by_name.values()) + list(by_disc.values())):
            return []
        return list(dict.fromkeys(seen))

    def _beside_copy(self, pairs, prop) -> bool:
        """MED-22c: this album's music goes into a layer folder ("Disc 01 (SACD Stereo)") of an album
        folder that already holds, or that this plan files, another copy's music."""
        dirs = {Path(v).parent for v in pairs.values() if _LAYER_DIR.search(Path(v).parent.name)}
        if not dirs:
            return False
        album = next(iter(dirs)).parent
        src = str(prop.source_dir)
        planned = any(c[1] != src for c in (self.__dict__.get("_album_claims") or {}).get(fnm.fold(album), ()))
        return planned or _other_copy_in(album, Path(src), pairs)

    def _album_is_last_folder(self, template, names, comps, f) -> bool:
        """DSC-11: the naming makes no album folder above its disc folders - the first folder that
        another album title changes is the file's own ("Billy Joel/Piano Man CD 1/"): the discs'
        folders lie side by side in the artist's folder, with no album folder for the album's own
        files. True too when no folder names the album."""
        # The title changed at its end and at its start: one added at the end is cut off by a
        # naming keeping the title's first words only ($words(%album%,5) - Enigma - The Fall Of A
        # Rebel Angel [Deluxe Edition]), one at the start changes a folder of the title's first
        # letter too ($left(%album%,1)/): the album's folder is the first one both change - or, where
        # one changes none, the first the other changes
        title = str((_vals(names.get("album")) or [""])[0])
        folders = list(comps[:-1])

        def changed(album):
            try:
                other = naming.render(template, {**names, "album": [album]}, self._picard(),
                                      self.profile["filenames"].get("compat", "windows"), own=f.stem)
            except Exception:
                return None
            return {i for i, c in enumerate(folders)
                    if i >= len(other) - 1 or fnm.fold(str(other[i])) != fnm.fold(str(c))}
        tail, head = changed(title + " \u2060other"), changed("Zqx" + title)
        if tail is None or head is None:
            return True
        both = tail & head
        first = min(both) if both else min(tail or head) if (tail or head) else None
        return True if first is None else first >= len(folders) - 1

    def _disc_level(self, template, names, comps, f):
        """MED-22c: the naming's last folder is its disc folder - the file named as another disc
        of the set gets another folder there, the folders above it the same ("Piano Man - Disc 1"
        and "... - Disc 2"; never an album folder titled "CD 1" of a script making no disc
        folder). None when it cannot be told (no rendering at hand)."""
        if not comps or len(comps) < 2:
            return None
        n = _disc_no((_vals(names.get("discnumber")) or ["1"])[0]) or 1
        try:
            other = naming.render(template, {**names, "discnumber": [str(n + 1)]}, self._picard(),
                                  self.profile["filenames"].get("compat", "windows"), own=f.stem)
        except Exception:
            return None
        if len(other) != len(comps):
            return None                 # (another shape: a script making a disc folder from disc 2 on)
        return fnm.fold(str(other[-2])) != fnm.fold(str(comps[-2]))

    @staticmethod
    def _vinyl_file(target, unproven) -> bool:
        """VIN-4: this file is of a record (its own medium, not the release's first: a CD and LP
        set's CD files get no rip line); a file of an unproven pressing with no medium: yes."""
        import match_core as mc
        media = [str(m) for m in target.get("media") or ()]
        return any(mc.media_kind(m) == "vinyl" for m in media) if media else bool(unproven)

    @staticmethod
    def _rip_comment(f, before, changes, rows, p, line, tier=""):
        """VIN-4: TagMender's own line about a vinyl rip ("Vinyl rip: PBTHAL · 24-bit/96 kHz ...")
        in the comment: added below the text already there, or put in place of its own earlier
        line (vinylrip.merged_values: only a line wholly in its form is its own); every other line
        and value kept exactly. A comment kept by a preserve or fill_missing policy (yours, the
        profile's default, or Picard's "Preserve these tags") gets the line below its text too
        (decided 2026-11-17: "add it below your text" - its text is never changed). Never where
        the comment's policy is lock (no write at all) or remove, nor with cleanup.comments
        "remove", nor where the level writes no comment (Basic, a dropped field). Nothing when the
        comment already says it (idempotent). Your edit wins (apply_edits)."""
        import levels
        import vinylrip
        pol = p.policy("comment")
        if pol in ("lock", "remove") or not tagio.holds(f, "comment"):
            return
        if ((p.get("cleanup") or {}).get("comments")) == "remove":
            return
        if not levels.restrict({"comment": [line]}, p, tier=tier).get("comment"):
            return
        had = _vals(before.get("comment"))
        # (a kept comment is the file's own text, whatever a script or the release would have put)
        base = had if pol in ("preserve", "fill_missing") or "comment" not in changes else _vals(changes["comment"])
        # VIN-4: a Vorbis/APEv2 comment ending in brackets - "Mercury - 00602547118295, Re2015, EU
        # (omp30)" - reads as the described comment comment:omp30, and the file has no plain one:
        # the line goes below the one value it is added to, that value kept byte for byte as the
        # file stores it (tagio.comment_items); every other value stays exactly as it is (before,
        # the line was written as a value of its own and the preview showed the comment empty)
        folded = None
        if not (base or had):
            fam, items = tagio.comment_items(f)
            if fam in ("vorbis", "apev2"):
                usable = [it for it in items if it[1] != "comment" and it[1] not in changes
                          and p.policy(it[1]) != "lock"]
                folded = next((it for it in usable if any(vinylrip.own_line(ln) for ln in it[0].splitlines())),
                              usable[0] if usable else None)
            if folded:
                had = base = [folded[0]]
        after = vinylrip.merged_values(base, line)
        if folded and after != had:
            key, rest = folded[1], _vals(before.get(folded[1]))
            if folded[2] in rest:
                rest.remove(folded[2])
            changes[key] = rest or None              # (its text is in the plain comment now, whole)
            rows[:] = [r for r in rows if r.get("field") != key]
        if after == had:
            if "comment" in changes:                   # (the plan would write only what is there)
                changes.pop("comment")
                rows[:] = [r for r in rows if r.get("field") != "comment"]
            return
        changes["comment"] = after
        rows[:] = [r for r in rows if r.get("field") != "comment"]
        rows.append({"field": "comment", "before": had, "after": after, "action": "changed" if had else "added",
                     "note": "the vinyl rip's own line (ripper, resolution, year ripped, equipment), "
                             "beside what the comment already says"})

    @staticmethod
    def _vinyl_rip(prop, kept, targets, rel, unproven) -> dict:
        """VIN-3: this album's vinyl rip details (vinylrip.describe), or {} when it is no vinyl
        rip: its release's media is vinyl (the first disc's, as the edition reads it) - or, its
        pressing unproven, the tags all name vinyl or its folder's name says vinyl rip. The
        catalogue number only of a proven release (the one written), the year ripped from the
        folder name (not the pressing's own year) or the rip notes."""
        import match_core as mc
        import vinylrip
        media = [m for f in kept for m in ((targets.get(f) or {}).get("media") or ())]
        if rel.get("media"):
            vinyl = naming.edition_parts({"media": rel["media"]})[0] == "Vinyl"
        elif unproven:
            vinyl = (bool(media) and all(mc.media_kind(m) == "vinyl" for m in media)) or \
                mc.folder_says_vinyl(Path(str(prop.source_dir)).name) or \
                getattr(prop, "copy_media", "") == "vinyl"       # (VIN-10: the copy's own evidence)
        else:
            vinyl = bool(media) and mc.media_kind(media[0]) == "vinyl"
        if not vinyl:
            return {}
        first = targets.get(kept[0]) or {}
        # (VIN-11: the pressing's catalogue number, never a 12-13 digit barcode an entry lists as one
        # - Discogs 10315855's "0614223116013": none then)
        catno = "" if unproven else next(
            (str(c).strip() for c in first.get("catalognumber") or () if str(c).strip()
             and not re.fullmatch(r"\d{12,13}", re.sub(r"[\s-]", "", str(c)))), "")
        # (an album known writes the date its tied pressings share: a year in your folder name that is
        # theirs - "[2025 Vinyl Rip ...]" of 2025 reissues - is the pressing's, never the year ripped)
        pressing = str((rel.get("date") or first.get("date") or [""])[0])[:4]
        original = str((first.get("originalyear") or first.get("originaldate") or [""])[0])[:4]
        artist = str((first.get("albumartist") or [""])[0])
        comments = []
        for f in kept[:3]:
            try:                                 # (VIN-8: "..., EU (omp30)" whole, its signature kept)
                comments += [it[0] for it in tagio.comment_items(f)[1]]
            except Exception:
                pass
        try:
            return vinylrip.describe(prop.source_dir, kept, catno, comments=comments, pressing_year=pressing,
                                     original_year=original, artist=artist)
        except Exception:
            return {}

    def _filing_root(self, folder: Path) -> str | None:
        """The profile's library (a filing root) FOLDER lies in, or None."""
        import profiles
        real = os.path.realpath(str(folder))
        for r in profiles.filing_roots(getattr(self.profile, "data", self.profile)):
            r = os.path.realpath(os.path.expanduser(r))
            if real == r or real.startswith(r.rstrip(os.sep) + os.sep):
                return r
        return None

    def _filed_homes(self, me: frozenset, root: str) -> tuple:
        """DSC-12: ([album folders], how, [folders gone]) of the album TagMender filed of this very release in the
        library ROOT, found by the release IDs its jobs wrote and left in the files (the job
        history's own index: match_albums._own_index) - never by a folder's name. A folder renamed
        or moved within its artist's folder since is found by the files' own names there, their
        tags naming the release still. Each folder returned holds music tagged as this release."""
        import match_albums as _ma
        owned = _ma._own_index()
        if not owned:
            return [], "", []
        rev = self.__dict__.get("_own_rev")
        if rev is None or rev[0] is not owned:
            idx = {}
            for path, (mb, dg) in owned.items():
                for v in mb:
                    idx.setdefault(f"musicbrainz:{str(v).lower()}", []).append(path)
                for v in dg:
                    idx.setdefault(f"discogs:{v}", []).append(path)
            rev = (owned, idx)
            self._own_rev = rev
        paths = set()
        for k in me:
            db_, _s, v = str(k).partition(":")
            paths.update(rev[1].get(f"{db_}:{v.lower()}" if db_ == "musicbrainz" else str(k), ()))
        by_album = {}
        for pth in sorted(paths):
            real = os.path.realpath(pth) if os.path.exists(pth) else os.path.normpath(pth)
            if not (real == root or real.startswith(root.rstrip(os.sep) + os.sep)):
                continue
            par = Path(real).parent
            album = par.parent if _DISC_NAME.match(par.name) else par
            by_album.setdefault(album, []).append(Path(real))
        homes, how, gone = [], "ids", []
        self._was_at = self.__dict__.get("_was_at", {})
        for album, fs in by_album.items():
            if any(f.exists() for f in fs):
                cands = [album]
            else:
                # (renamed or moved by you since, within its artist's folder: found by the files'
                # own names, their tags naming this release still - every such folder: a backup
                # copy beside the renamed one makes two, and neither is joined)
                cands = []
                try:
                    subs = sorted(d for d in album.parent.iterdir() if d.is_dir() and d != album)
                except OSError:
                    subs = []
                for d in subs[:500]:
                    hit = next((d / f.relative_to(album) for f in fs if (d / f.relative_to(album)).is_file()), None)
                    if hit is None:
                        continue
                    try:
                        if _ids_of(tagio.read(str(hit))) & me:
                            cands.append(d)
                            how = "renamed"
                            self._was_at[fnm.fold(d)] = album      # (where TagMender's job left it)
                    except Exception:
                        continue
            if not cands:
                gone.append(album)
            for cand in cands:
                if cand not in homes:
                    homes.append(cand)
        return homes, how, gone

    def _other_pressing_filed(self, prop, album_dir: Path, me: frozenset) -> Path | None:
        """DSC-12: an album folder of the profile's library, in the artist's folder this album is
        filed in, holding the same album (its MusicBrainz release group or Discogs master, as the
        files are tagged) of another pressing: release IDs, none of them this album's."""
        t0 = (prop.targets or [{}])[0]
        groups = {("musicbrainz_releasegroupid", str(v).lower()) for v in _vals(t0.get("musicbrainz_releasegroupid"))} | \
            {("discogs_master_id", str(v)) for v in _vals(t0.get("discogs_master_id"))}
        groups = {g for g in groups if g[1]}
        artist = album_dir.parent
        if not groups or not artist.is_dir():
            return None
        try:
            subs = sorted(d for d in artist.iterdir() if d.is_dir() and not d.name.startswith("."))
        except OSError:
            return None
        for d in subs[:500]:
            if os.path.realpath(d) == os.path.realpath(prop.source_dir):
                continue
            first = None
            for dirpath, dirs, names in os.walk(d):
                dirs[:] = sorted(x for x in dirs if _DISC_NAME.match(x))
                first = next((os.path.join(dirpath, n) for n in sorted(names)
                              if Path(n).suffix.lower() in AUDIO_EXT and not n.startswith(".")
                              and os.path.join(dirpath, n) not in self._planned), None)
                if first:
                    break
            if not first:
                continue
            try:
                t = tagio.read(first)
            except Exception:
                continue
            ids = _ids_of(t)
            mine = {("musicbrainz_releasegroupid", str(v).lower()) for v in _vals(t.get("musicbrainz_releasegroupid"))} | \
                {("discogs_master_id", str(v)) for v in _vals(t.get("discogs_master_id"))}
            if ids and not (ids & me) and mine & groups:
                return d
        return None

    def _join_home(self, prop, album_dir: Path, me: frozenset, lone=True):
        """DSC-12: the album of this very release already filed in the profile's library that this
        album - some discs of the release, proven exactly - joins (its discs' slots there empty),
        as {"home", "held", "files", "how"}; None when there is none (recorded with a note why)."""
        info = {"home": None, "held": set(), "files": [], "how": ""}
        self.__dict__.setdefault("_joins", {})[id(prop)] = info
        root = self._filing_root(album_dir)
        if root is None:
            return None
        held, files = _discs_there(album_dir, me, self._planned)
        if held:
            info.update(home=album_dir, held=held, files=files, how="naming")
            return info
        homes, how, gone = self._filed_homes(me, root)
        found = []
        for h in homes:
            if fnm.fold(h) == fnm.fold(album_dir):
                continue
            hd, fs = _discs_there(h, me, self._planned)
            if hd:
                found.append((h, hd, fs))
        if len(found) == 1:
            h, hd, fs = found[0]
            info.update(home=h, held=hd, files=fs, how=how)
            return info
        if len(found) > 1:
            info["note"] = ("this release's other discs are filed in " + " and ".join(f"'{h.name}'" for h, _x, _y in found)
                            + ": not joined to either (DSC-12)")
            return None
        if gone and not homes:
            info["note"] = (f"the album of this release filed in '{gone[0].name}' is not there any more (moved or "
                            "renamed elsewhere): this one is filed as its own album (DSC-12)")
        if homes or not lone:
            return None
        other = self._other_pressing_filed(prop, album_dir, me)
        if other is not None:
            info["other"] = other
        return None

    def _one_home(self, entry, prop):
        """SET-0: one album a set joined of sibling folders (SET-1, DSC-10) is filed into one album
        folder (its disc folders inside it) - never into two (discs tagged with album titles of their own, kept below the replace threshold:
        "Hell Awaits (Disc 1)" and "Live From Bochum 1985"). Else it is tagged where it is, the
        whole of it, without a tick (_DuplicateCopy's way: nothing of it claimed; ARCHITECTURE_V2 1b)."""
        if len(getattr(prop, "set_members", None) or ()) < 2 or getattr(prop, "one_release_folders", None):
            return                       # (an album of sibling folders a set joined only; DSC-11's own check)
        roots = set()
        for fe in entry["files"]:
            if fe.get("op") in ("copy", "move") and fe.get("dst") and \
                    Path(str(fe["dst"])).suffix.lower() in AUDIO_EXT:
                d = Path(fe["dst"]).parent
                roots.add(d.parent if _DISC_NAME.match(d.name) else d)
        if len(roots) < 2:
            return
        mine_src = {str(f) for f in prop.files}
        for k_ in [k_ for k_, v_ in self.claimed.items() if v_ in mine_src]:
            del self.claimed[k_]
        (self.__dict__.get("_joins") or {}).pop(id(prop), None)
        where = " and ".join(sorted(f"'{r.name}'" for r in roots)[:3])
        raise _DuplicateCopy(            # (1b: tagged where it is, without a tick)
            f"one album, which the naming would file into {len(roots)} folders ({where}): tagged where it is, "
            f"not split (SET-0)")

    def _join_files(self, entry, prop):
        """DSC-12: an album joining the album of its release you have (_join_home) says so, and the
        album's files already there that TagMender's jobs tagged are made consistent with it in the
        same job: the release's disc count where theirs differs (an older job's "1 of 1"); files
        another tagger tagged are left as they are, with a note; nothing of the album is moved. Also
        the note why an album of some discs of a release joined none ("" when there is nothing to
        say), and the album's set (entry "disc_set") for the discs still missing (build) - not for a
        copy kept apart (MOV-4)."""
        join = (self.__dict__.get("_joins") or {}).get(id(prop))
        mine = _prop_discs(prop)
        apart = bool(getattr(self, "_in_place_note", None))
        total = _set_total(prop) if _lone_discs(prop) and not apart else 0
        if join is not None and join.get("note"):
            entry["notes"].append(join["note"])
        if join is not None and join.get("other") is not None and not apart:
            entry["other_pressing"] = str(join["other"])
        home = join.get("home") if join else None
        files = [fe for fe in entry["files"] if fe.get("dst") and not fe.get("joined")]
        if home is not None and (apart or mine & join["held"] or not files or not any(
                fe.get("op") in ("copy", "move") for fe in files) or not all(
                home in Path(fe["dst"]).parents for fe in files)):
            home = None                 # (not joined: a copy of a disc there, or not filed into it)
        moving = [fe for fe in files if fe.get("op") in ("copy", "move")]
        if _lone_discs(prop) and not apart and moving:
            # every folder its files land in below the album's (each disc's, each layer's - not only
            # the first file's): audio already there, of no file of this plan, is yours - the disc
            # is never put beside it (two copies of disc 3), but kept where it is for your decision
            root = home
            if root is None:
                root = Path(os.path.commonpath([str(Path(fe["dst"]).parent) for fe in moving]))
                if _DISC_NAME.match(root.name):
                    root = root.parent
            by_src = {str(f): t for f, t in zip(prop.files or [], prop.targets or [])}
            slots = {}
            for fe in moving:
                t = by_src.get(str(fe.get("copy_of") or fe["src"])) or {}
                slots.setdefault(Path(fe["dst"]).parent, set()).add(
                    (_disc_no(str((_vals(t.get("discnumber")) or ["1"])[0])) or 1,
                     _layer_label(str((_vals(t.get("media")) or [""])[0]))))
            busy = sorted(d for d in slots if d != root and root in d.parents
                          and _audio_besides(d, self._planned, _release_ids(prop), slots[d]))
            if busy:
                mine_src = {str(f) for f in prop.files}
                for k_ in [k_ for k_, v_ in self.claimed.items() if v_ in mine_src]:
                    del self.claimed[k_]
                self._joins.pop(id(prop), None)
                where = ", ".join(f"'{d.name}'" for d in busy)
                raise _DuplicateCopy(
                    f"the album of this release in {root.name} holds other audio in {where}, where "
                    f"{_disc_words(mine)} would go: this one is tagged where it is, not put beside it (DSC-12)",
                    attention=f"{_disc_words(mine)} of an album you have, not joined: '{root.name}' holds other "
                              f"audio in {where}")
        if total:
            have = {d if not isinstance(d, tuple) else d[0] for d in mine | (join["held"] if home is not None else set())}
            if home is not None:
                where = home
            elif files:
                where = Path(os.path.commonpath([str(Path(fe["dst"]).parent) for fe in files]))
                if _DISC_NAME.match(where.name):
                    where = where.parent
            else:
                where = Path(prop.source_dir)
            entry["disc_set"] = {"folder": str(where), "ids": sorted(_release_ids(prop)), "total": total,
                                 "have": sorted(have),
                                 # (MED-17: a video disc is never missing from an audio rip)
                                 "video": sorted(set(getattr(prop, "video_discs", None) or ()) - have)}
        if home is None:
            return
        entry["joins"] = str(home)
        entry["notes"].append(f"joins the album you have in '{home.name}': {_disc_words(mine)} into "
                              f"{'its empty slots' if len(mine) > 1 else 'its empty slot'} (DSC-12)")
        import match_albums as _ma
        fixed = others = 0
        for path, t in join["files"]:
            changes, rows = diff_tags(t, {"totaldiscs": [str(total)]} if total else {}, self.profile, 100.0)
            if not changes:
                continue
            mb = str((_vals(t.get("musicbrainz_albumid")) or [""])[0]).strip().lower()
            dg = str((_vals(t.get("discogs_release_id")) or [""])[0]).strip()
            was = (self.__dict__.get("_was_at") or {}).get(fnm.fold(home))
            at = str(was / path.relative_to(home)) if was is not None else str(path)
            if not _ma.tagmender_wrote([(at, mb, dg)]):
                others += 1                    # (another tagger's tags: yours to change)
                continue
            fe = {"src": str(path), "dst": str(path), "op": "tag", "changes": changes,
                  "diff": rows, "fingerprint": _fp(path), "joined": True}
            fmt = tagio.file_options(path, self._file_settings())
            if fmt:
                fe["format"] = fmt
            entry["files"].append(fe)
            fixed += 1
        if fixed:
            entry["notes"].append(f"the album's {fixed} file{'s' if fixed != 1 else ''} already in '{home.name}' "
                                  f"{'are' if fixed != 1 else 'is'} made consistent with it (the release's "
                                  f"{total} discs) in the same job (DSC-12)")
        if others:
            entry["notes"].append(f"{others} file{'s' if others != 1 else ''} of the album in '{home.name}' "
                                  f"{'say' if others != 1 else 'says'} another disc count than the release's {total}; "
                                  "not tagged by TagMender, left as "
                                  f"{'they are' if others != 1 else 'it is'} (DSC-12)")

    def _own_album_dir(self, dst: Path, prop, own_files, cache: dict) -> Path:
        """dst, moved into an album folder of its own when the template gives this release
        the same folder as a different release (in this plan, or already on disk): "Now
        That's What I Call Music! 47" and "... 48" shortened to five words would share one."""
        album_dir = dst.parent.parent if _DISC_NAME.match(dst.parent.name) else dst.parent
        if "map" not in cache and cache.get("prior") is not None:
            cache["map"] = (album_dir, cache["prior"])
        if "map" not in cache and _lone_discs(prop) and fnm.fold(album_dir) != fnm.fold(Path(prop.source_dir)):
            # DSC-12: some discs of a release whose album is filed already (disc 1 alone, now disc 2):
            # into that album's folder - found by the release IDs TagMender wrote, wherever you
            # renamed it - when every disc they bring has its slot there empty and the folder holds
            # no other music; some discs bringing one it holds too are another copy, kept apart whole
            me = _release_ids(prop)
            mine = _prop_discs(prop)
            join = self._join_home(prop, album_dir, me)
            if join:
                home = join["home"]
                claims = self.__dict__.setdefault("_album_claims", {})
                claimed = set().union(*[discs for ids, src, discs in claims.get(fnm.fold(home), ())
                                        if ids & me and src != str(prop.source_dir)])
                if mine & (join["held"] | claimed):
                    # (a disc of it there already: another copy - tagged where it is, the whole of it)
                    self._joins.pop(id(prop), None)
                    raise _second_copy(home, join["held"] | claimed, mine, planned=not (mine & join["held"]))
                # (every folder its files land in is looked at once they are placed: _join_files)
                other, taken = _home_conflict(home, me, self._planned, mine, None)
                if other or taken:
                    # (the album folder holds music of another release or pressing, or audio no
                    # release names in this disc's slot - yours: never joined, kept apart for you)
                    self._joins.pop(id(prop), None)
                    what = "music of another release or pressing" if other else \
                        f"other audio where {_disc_words(mine)} would go"
                    raise _DuplicateCopy(
                        f"the album of this release you have in {home.name} holds {what}: this one is tagged where "
                        "it is, not filed into it (DSC-12)",
                        attention=f"{_disc_words(mine)} of an album you have, not joined: '{home.name}' holds {what}")
                if fnm.fold(home) != fnm.fold(album_dir):
                    claims.setdefault(fnm.fold(home), []).append((me, str(prop.source_dir), mine))
                    self._album_dirs[fnm.fold(home)] = me
                    cache["map"] = (album_dir, home)
            elif album_dir.is_dir():
                other, taken = _home_conflict(album_dir, me, self._planned, mine, None)
                if other:
                    # (M2: where the naming files it, another pressing of the album - a release ID
                    # shared, another conflicting: an album folder of its own, flagged)
                    info = self.__dict__.setdefault("_joins", {}).setdefault(
                        id(prop), {"home": None, "held": set(), "files": [], "how": ""})
                    info["other"] = album_dir
                    self._force_clash = album_dir
                elif taken:
                    raise _DuplicateCopy(
                        f"{album_dir.name} holds other audio where {_disc_words(mine)} would go: this one is tagged "
                        "where it is, not filed beside it (DSC-12)",
                        attention=f"{_disc_words(mine)} of an album you have, not filed: '{album_dir.name}' holds "
                                  f"other audio where it would go")
        if "map" not in cache:
            me = _release_ids(prop)
            key = fnm.fold(album_dir)
            owner = self._album_dirs.get(key)
            if owner is None:                          # an album already sitting there, in this plan
                owner = next((ids for d, ids, src in self._resident if d == key and src != prop.source_dir), None)
            # a single's folder (Artist/, Artist/Singles) is shared by design; a folder named
            # after the release is an album folder, also for a one-track release
            title = str(((prop.targets or [{}])[0].get("album") or [""])[0])
            as_named = fnm.safe_component(title, self.profile["filenames"].get("compat", "windows")) if title else ""
            shared = len(prop.files) == 1 and not (as_named and fnm.fold(as_named.translate(_QUOTES))[:12] in
                                                   fnm.fold(album_dir.name.translate(_QUOTES)))   # (NAM-6)
            ignore = self._planned
            clash = not shared and ((owner is not None and not (owner & me)) or
                                    (owner is None and _other_release_there(album_dir, me, ignore,
                                                              lambda: self._digests_of(own_files))))
            if getattr(self, "_force_clash", None) is not None and fnm.fold(self._force_clash) == key:
                clash = True                           # (DSC-12: another pressing of it there)
            self._force_clash = None
            new = album_dir
            # MOV-4: another copy of this release, from another folder, already files these discs
            # there (Robin Trower - Compendium 1987-2013, two rips): this one is tagged where it is,
            # never merged into that folder beside it ("101.IO ~c916.flac"). One disc of a set
            # joining its set's folder brings other discs: it shares the folder (BOX-2)
            mine = _prop_discs(prop)
            claims = self.__dict__.setdefault("_album_claims", {})
            dup = None
            here = fnm.fold(album_dir) == fnm.fold(Path(prop.source_dir))
            # (a copy of a disc the folder holds is a duplicate: one disc of a set joining its
            # set's folder brings only discs it lacks, BOX-2 / DSC-12; a set bringing a disc the
            # folder has beside others it lacks is another copy too, kept apart whole - never a
            # second copy of that disc beside the first, decided 2026-11-17; disc numbers compared
            # as integers)
            planned, dup_discs = False, set()
            if not clash and not shared and not here:
                claimed = set().union(*[discs for ids, src, discs in claims.get(key, ())
                                        if ids & me and src != str(prop.source_dir)])
                resident = set().union(*[_disc_keys(self.__dict__.get("_res_discs", {}).get(d, ()))
                                         for d, ids, _src in self._resident if d == key and ids & me])
                if claimed and mine & claimed:
                    # (another copy claimed it in this plan: it is filed there only when that
                    # album's plan is carried out)
                    dup, planned, dup_discs = album_dir, True, claimed
                elif owner is not None and owner & me and resident and mine & resident:
                    dup, dup_discs = album_dir, resident     # (another copy of this plan sits there)
                elif owner is None:
                    there = _discs_there(album_dir, me, ignore, strict=False)[0]
                    if mine & there:
                        dup, dup_discs = album_dir, there    # (a copy already filed there, on disk)
            if dup is not None:
                raise _second_copy(dup, dup_discs, mine, planned=planned)
            if not shared:
                claims.setdefault(fnm.fold(album_dir), []).append((me, str(prop.source_dir), mine))
            if clash:
                tag = fnm.collision_suffix(" ".join(sorted(me)))
                limits = self.profile["filenames"]
                room = int(limits.get("max_dir_bytes", 255)) - len(tag.encode("utf-8", "surrogateescape"))
                base = album_dir.name
                if len(base.encode("utf-8", "surrogateescape")) > room:
                    base = fnm.truncate_words(base, room, limits.get("compat", "windows"))
                new = album_dir.with_name(base + tag)
            if not shared:
                self._album_dirs[fnm.fold(new)] = me
            cache["map"] = (album_dir, new)
        old, new = cache["map"]
        try:
            return new / dst.relative_to(old)
        except ValueError:
            return dst

    def _digests_of(self, files) -> set:
        """Audio digests of these files: an earlier copy of them is not another release."""
        out = set()
        for f in files:
            d = self._digest_cache.get(str(f)) if hasattr(self, "_digest_cache") else None
            if d is None:
                try:
                    d = payload.digest(f)
                except Exception:
                    d = None
                self._digest_cache = getattr(self, "_digest_cache", {})
                self._digest_cache[str(f)] = d
            if d:
                out.add(("digest", d))
        return out

    def _below_source(self, folder: Path) -> Path:
        """The album folder's path below the deepest profile source holding it
        ("Artist/Album"; nothing for loose tracks at the top of a source), else its last two
        folders."""
        real = os.path.realpath(str(folder))
        best = None
        for s_ in self.profile["sources"]:
            r = os.path.realpath(os.path.expanduser(s_["path"]))
            if (real == r or real.startswith(r.rstrip(os.sep) + os.sep)) and (best is None or len(r) > len(best)):
                best = r
        if best:
            return Path(os.path.relpath(real, best))
        return Path(folder.parent.name) / folder.name

    def _spelled(self, path: Path, root: Path, artist_level: bool = False) -> Path:
        """path, with each folder below root spelled as it already is on disk when the only
        difference is the Unicode form or the kind of quote mark (NAM-6: "King’s X" finds
        "King's X") - and, with Windows-compatible names, letter case: never a second,
        look-alike "Beyoncé" folder."""
        windows = self.profile["filenames"].get("compat") == "windows"
        cur = Path(root)
        rel = Path(path).relative_to(root)
        parts = list(rel.parts)
        for k, comp in enumerate(parts[:-1]):
            if k == 0 and artist_level:
                comp = self._usual_folder(cur, comp)     # NAM-7
            if (cur / comp).is_dir():
                # NAM-5: a share that sees one name in two letter cases (SMB) finds "Best of"
                # when "Best Of" is on disk - and moving the files there would move each onto
                # itself: the folder is used as it is spelled on disk
                names = self._listing(cur).values()
                if comp not in names:
                    fold = unicodedata.normalize("NFC", comp).casefold()
                    comp = next((n for n in names if unicodedata.normalize("NFC", n).casefold() == fold), comp)
                cur = cur / comp
                continue
            listing = self._listing(cur)
            key = _folder_key(comp, windows)
            if key not in listing:
                listing[key] = comp                      # later albums of this plan use this spelling
                cur = cur / comp
                continue
            cur = cur / listing[key]
        return cur / parts[-1]

    def _usual_folder(self, d: Path, name: str) -> str:
        """NAM-7: the top folder (the artist's, as the naming script files albums) the library
        already keeps under another spelling of NAME - "Blood, Sweat & Tears" for MusicBrainz's
        name, "Blood, Sweat And Tears" for Discogs', "Blood Sweat & Tears" as a sleeve credits it
        (_loose_key): the one of them holding the most entries, so the albums gather in one
        folder. NAME itself when no such folder is there; within one plan, the first spelling."""
        windows = self.profile["filenames"].get("compat") == "windows"
        loose = self.__dict__.setdefault("_loose", {})
        if d not in loose:
            try:
                stamp = os.stat(d).st_mtime_ns
            except OSError:
                stamp = None
            hit = _LOOSE_CACHE.get((str(d), windows))
            if stamp is not None and hit and hit[0] == stamp:
                groups = {k: list(v) for k, v in hit[1].items()}
            else:
                groups = {}
                try:
                    with os.scandir(d) as it:
                        entries = sorted(it, key=lambda e: e.name)
                except OSError:
                    entries = []
                for e in entries:
                    try:
                        if not e.name.startswith(".") and e.is_dir():
                            groups.setdefault(_loose_key(e.name, windows), []).append(e.name)
                    except OSError:
                        continue                         # (one entry unreadable: the others still count)
                if stamp is not None:
                    _LOOSE_CACHE[(str(d), windows)] = (stamp, {k: list(v) for k, v in groups.items()})
            loose[d] = groups
        names = loose[d].setdefault(_loose_key(name, windows), [])
        if not names:
            names.append(name)                           # (later albums of this plan: this spelling)
            return name
        if len(names) == 1:
            return names[0]
        sizes = self.__dict__.setdefault("_sizes", {})

        def size(n):
            if (d, n) not in sizes:
                try:
                    sizes[(d, n)] = len(os.listdir(d / n))
                except OSError:
                    sizes[(d, n)] = 0
            return sizes[(d, n)]
        return max(names, key=lambda n: (size(n), n == name))

    def _listing(self, d: Path) -> dict:
        if d not in self._dirs:
            windows = self.profile["filenames"].get("compat") == "windows"
            out = {}
            try:
                for name in sorted(os.listdir(d)):        # (two look-alikes on disk: always the same one)
                    out.setdefault(_folder_key(name, windows), name)
            except OSError:
                pass
            self._dirs[d] = out
        return self._dirs[d]

    def _taken_alike(self, cand: Path, src: Path) -> bool:
        """With Windows-compatible names, a file whose name differs only in case or Unicode
        form is taken too (Windows and SMB see one name)."""
        if self.profile["filenames"].get("compat") != "windows" or not cand.parent.is_dir():
            return False
        k = unicodedata.normalize("NFC", cand.name).casefold()
        for name in os.listdir(cand.parent):
            if unicodedata.normalize("NFC", name).casefold() == k:
                other = cand.parent / name
                return not (src.exists() and os.path.samefile(other, src) and fnm.fold(other) == fnm.fold(src))
        return False

    def _unwritable(self, entry):
        """Files whose folder cannot be written (a read-only share, no permission): the album
        is left for later with a conflict (on_unwritable skip_album), or only those files are
        left out (skip_file). A copy only reads its source. True when there were any."""
        bad = [fe for fe in entry["files"] if fe["op"] in ("tag", "move") and
               not os.access(Path(fe["src"]).parent, os.W_OK | os.X_OK)]
        if not bad:
            return False
        if self.profile.get("on_unwritable", "skip_album") == "skip_file":
            for fe in bad:
                entry["files"].remove(fe)
                entry["skipped"].append({"file": fe["src"], "label": "Skipped", "rule": "cannot be written",
                                         "matched": str(Path(fe["src"]).parent)})
            entry["notes"].append(f"{len(bad)} file(s) left out: their folder cannot be written (read-only?)")
        else:
            entry["conflicts"].append(f"{Path(bad[0]['src']).parent} cannot be written (read-only, or no "
                                      "permission): the album is left as it is")
        return True

    def _second_names(self, dst: Path, src: Path) -> list:
        """The names a second file of dst's name may take, in order (naming.duplicate_suffix):
        number - " (2)", " (3)" ... (the first free one each time the plan is made: the same
        while the folder stays as it is); code - " ~1a2b", the same for this file always."""
        if ((self.profile.get("naming") or {}).get("duplicate_suffix") or "number") == "code":
            return [dst.with_name(dst.stem + fnm.collision_suffix(str(src)) + dst.suffix)]
        return [dst.with_name(f"{dst.stem} ({n}){dst.suffix}") for n in range(2, 2 + SECOND_NAMES)]

    def _unique(self, dst: Path, src: Path, entry):
        """dst, or dst with a suffix when another file has (or will have) that name; None
        when it is not planned: a conflict noted when even the suffixed names are taken, or
        when on_existing is "ask" (an unattended profile keeps both instead); the file left
        out, noted, when on_existing is "skip" and a different file is already there."""
        # (the suffixed name an earlier run gave this very file, when it was moved: kept - its
        # suffix came from where it was then, and another would rename it on every run)
        own = src if src.parent == dst.parent and src.suffix == dst.suffix and \
            re.fullmatch(re.escape(dst.stem) + r"( ~[0-9a-f]{4}| \([0-9]{1,3}\))", src.stem) else None
        on_existing = self.profile.get("on_existing", "keep_both")
        if on_existing == "ask" and self.profile.get("unattended"):
            on_existing = "keep_both"                # (nobody is there to ask)
        for attempt, cand in enumerate([dst] + ([own] if own else self._second_names(dst, src))):
            key = fnm.fold(cand)
            other = self.claimed.get(key)
            same_file = src.exists() and cand.exists() and os.path.samefile(cand, src)
            # this file, spelled differently, or a hard link to it already there (an *arr import)
            taken_on_disk = (cand.exists() and not same_file) or \
                (not cand.exists() and self._taken_alike(cand, src))
            if other in (None, str(src)) and not taken_on_disk:
                self.claimed[key] = str(src)
                if attempt:
                    entry["notes"].append(f"{dst.name} is taken; using {cand.name}")
                return cand
            if attempt == 0 and taken_on_disk and other in (None, str(src)) and on_existing != "keep_both":
                if on_existing == "skip":
                    entry["notes"].append(f"{dst} is already there (a different file); {src.name} is left out")
                    entry["skipped"].append({"file": str(src), "label": "Skipped", "rule": "already there",
                                             "matched": str(dst)})
                else:
                    entry["conflicts"].append(f"{dst} is already there (a different file): choose which to keep")
                return None
        entry["conflicts"].append(f"{dst} already exists (a different file) and so does the suffixed name")
        return None

    def build(self, proposals) -> dict:
        # every file this plan starts from (and its inode): never "another release" in a folder
        for pr in proposals:
            for f in pr.files:
                self._planned.add(str(f))
                try:
                    st = os.stat(f)
                    self._planned.add((st.st_dev, st.st_ino))
                except OSError:
                    pass
        res_discs = self.__dict__.setdefault("_res_discs", {})
        for pr in proposals:
            if pr.status == "identified" and len(pr.files) > 1:
                self._resident.append((fnm.fold(pr.source_dir), _release_ids(pr), pr.source_dir))
                res_discs.setdefault(fnm.fold(pr.source_dir), set()).update(_prop_discs(pr))   # (MOV-4)
        # SET-0: each release's discs that this plan's albums bring from one parent folder - a set
        # whose sibling folders bring all its discs is whole, and filed whole (never held)
        cover = self.__dict__.setdefault("_set_cover", {})
        for pr in proposals:
            if pr.status == "identified":
                for rid in _release_ids(pr):
                    key = (fnm.fold(str(Path(pr.source_dir).parent)), rid)
                    cover.setdefault(key, set()).update(d[0] if isinstance(d, tuple) else d for d in _prop_discs(pr))
        # (SET-0: every folder of this plan's albums - a tie to one of them is _sets_split's; a tie
        # to a folder outside the plan keeps the album where it is, _kept_in_set)
        self._plan_tops = {t for pr in proposals for t in _album_tops(pr)}
        albums = [self.album(pr) for pr in proposals]
        # SET-0, the one check over the whole plan (ARCHITECTURE_V2 3.5): albums that belong
        # together - one set by their discs' content, their names or their tags - are filed into
        # one album folder or not at all; an album some discs only of a release of more is never
        # filed out while music beside it stays. Those that would be split are planned again,
        # tagged where they are (never held)
        split = _sets_split(albums, proposals)
        kept = {id(proposals[i]): why for i, why in split.items()}
        before = self.__dict__.get("_set_kept") or {}
        if kept and not set(kept) <= set(before) and self.__dict__.get("_set_passes", 0) >= 2:
            # (planned again twice and still a split: never filed so - each album of it left where
            # it is, its tags written)
            for i, why in split.items():
                _left_in_place(albums[i], why)
        elif kept and not set(kept) <= set(before):
            keep = {k: self.__dict__[k] for k in self._TRIAL_SHARED if k in self.__dict__}
            # (HLD-1's albums kept where they are stay so)
            keep.update({k: self.__dict__[k] for k in ("_filing_kept", "_filing_passes") if k in self.__dict__})
            job, passes, args = self.job, self.__dict__.get("_set_passes", 0) + 1, self._init_args
            self.__dict__.clear()
            self.__init__(**args)
            self.__dict__.update(keep)
            self.job, self._set_kept, self._set_passes = job, {**before, **kept}, passes
            return self.build(proposals)
        self._layers_apart(albums)
        _split_together(albums)
        # HLD-1: an album blocked across the plan for filing only (MED-22c's layers, versions split
        # together or not at all) is planned again tagged where it is, as SET-0's are above (twice at most)
        filing = {id(pr): _filing_why(a["conflicts"]) for pr, a in zip(proposals, albums)
                  if pr.status == "identified" and a.get("status") == "blocked" and _filing_only(a.get("conflicts"))
                  and self.profile["operation"] in ("move", "in_place")}
        held_before = self.__dict__.get("_filing_kept") or {}
        if filing and not set(filing) <= set(held_before) and self.__dict__.get("_filing_passes", 0) < 2:
            keep = {k: self.__dict__[k] for k in self._TRIAL_SHARED if k in self.__dict__}
            carried = {k: self.__dict__[k] for k in ("_set_kept", "_set_passes") if k in self.__dict__}
            job, passes, args = self.job, self.__dict__.get("_filing_passes", 0) + 1, self._init_args
            self.__dict__.clear()
            self.__init__(**args)
            self.__dict__.update(keep)
            self.__dict__.update(carried)
            self.job, self._filing_kept, self._filing_passes = job, {**held_before, **filing}, passes
            return self.build(proposals)
        _sets_missing(albums)
        for a in albums:                                  # (your edits: kept by a new preview)
            e = edit_for(self.edits, a["source_dir"], [fe["src"] for fe in a["files"]] or a.get("album_files"))
            if e:
                apply_edits(a, e, self.profile, self._file_settings())
        counts = {}
        for a in albums:
            counts[a["status"]] = counts.get(a["status"], 0) + 1
        return {"version": PLAN_VERSION, "job": self.job, "created": time.time(), "profile": self.profile.name,
                "profile_data": self.profile.to_dict(), "operation": self.profile["operation"],
                "roots": list(dict.fromkeys(self.roots() + sorted(self._split_roots))),
                "library_roots": self.library_roots(), "albums": albums, "summary": counts,
                "discogs_settings": _enrichment_summary(self.profile),
                "preserve_timestamps": self.profile.preserve_timestamps()}

    def _layers_apart(self, albums):
        """MED-22c (decided 2026-11-21): two albums of this plan filling one folder with copies of
        one disc: where their copies are of different layers (_copy_layer), the folder is the
        layer its name says - a plain disc folder ("Disc 01", the album's own) the CD layer's or a
        plain disc's copy, "Disc 01 (SACD Stereo)" the stereo layer's - and each album filing
        another layer there (or layers it cannot tell apart: more than one) is held for review,
        whatever their order in the plan. Albums held already are left as they are."""
        listed = {id(a) for a in albums}
        by = {}
        for entry, use in self._layer_use.values():
            if id(entry) not in listed:
                continue                                 # (an entry planned again: its last is the album)
            for key, files in use.items():
                by.setdefault(key, []).append((entry, files))
        for (folder, disc), users in sorted(by.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            if len(users) < 2:
                continue
            kinds = [(entry, {_copy_layer(src, t) for src, t in files}) for entry, files in users]
            if len({frozenset(k) for _e, k in kinds}) < 2:
                continue                                 # (the same layer: MOV-4's copies, as before)
            got = _LAYER_DIR.search(Path(folder).name)
            lay = got.group(0).casefold() if got else ""
            want = ("stereo" if "stereo" in lay else "multichannel" if "multi" in lay else "sacd") if lay else ""
            for entry, mine in kinds:
                if mine == {want} or entry.get("status") not in ("ready", "unchanged"):
                    continue
                entry["status"] = "blocked"
                entry["conflicts"].append(f"{Path(folder).name}: another album of this plan files another layer of "
                                          f"disc {disc} in this folder; held for review (MED-22c)")

    def library_roots(self):
        """The profile's own folders (not a folder named on the command line)."""
        import profiles
        p = self.profile
        r = [os.path.realpath(os.path.expanduser(s["path"])) for s in p["sources"]]
        for d in profiles.filing_roots(getattr(p, "data", p)) + [p["unresolved"].get("move_to")]:
            if d:
                r.append(os.path.realpath(os.path.expanduser(d)))
        return r

    def fixed_roots(self):
        """The profile's own roots: its sources (watched folders), filing roots and the folder
        unresolved albums go to - never the folder a plan was asked for (roots() adds those)."""
        import profiles
        p = self.profile
        r = [os.path.realpath(os.path.expanduser(s["path"])) for s in p["sources"]]
        for d in profiles.filing_roots(getattr(p, "data", p)) + [p["unresolved"].get("move_to")]:
            if d:
                r.append(os.path.realpath(os.path.expanduser(d)))
        return list(dict.fromkeys(r))

    def roots(self):
        return list(dict.fromkeys(self.fixed_roots() + self.extra_roots))


# what says a file was tagged from one release already
RELEASE_IDENTITY = ("musicbrainz_albumid", "discogs_release_id")


def _names_release(files) -> bool:
    """Some of the files carry a release ID or TagMender's Resolved mark."""
    for f in files:
        try:
            t = tagio.read(f)
        except Exception:
            continue
        if any((t.get(k) or [""])[0] for k in RELEASE_IDENTITY) or \
                str((t.get("tagmender") or [""])[0]).lower() == "resolved":
            return True
    return False


TIERS = ("exact", "album_only", "recording", "partial", "unresolved", "ignored")
TIER_WORDS = {"exact": "exact release", "album_only": "album only (pressing unknown)",
              "recording": "recording only", "partial": "Partial (album, no release)", "unresolved": "Unresolved",
              # (one tier for both actions: the rule's own label, Ignored or Skipped, says which)
              "ignored": "excluded by a rule"}


def _guessed_reason(prop) -> str:
    """TAGMENDER_REASON of an album whose pressing a tie-break picked and the plan writes in full
    (TIE-1, 2026-11-20): "ambiguous_release: pressing guessed: <the release> (<the tie-break>)" - the
    release first, so a reason cut at its length limit still names it (engine._still_guessed)."""
    g = getattr(prop, "guessed", None) or _inferred_guess(prop)
    by = str(g.get("by") or "a tie-break").strip()
    return reasons.encode(f"pressing guessed: {g.get('ref') or g.get('id') or '?'} ({by})", ["ambiguous_release"])


# TIR-1: the tie-break words of a pick that is only the closest of pressings alike with no tie-break's
# account (the box's disc DSC-12a proposes, the country order's fallback, an index's closest)
CLOSEST_BY = "the closest: nothing of your copy proves this pressing"


def _inferred_guess(prop) -> dict:
    """TIR-1 (ARCHITECTURE_V2 §6 decision 9(d), 1d item 1): an exact pick whose pressing tier is
    "inferred" (pressing_tier_of: the closest of pressings alike, guessed_pick) with no tie-break's
    account (Proposal.guessed) is a guess all the same - TIE-1's {"source", "id", "url", "ref", "by",
    "others"} of its own release, so it is marked Partial "pressing guessed: <release> (...)" and read
    back by engine._still_guessed as a guess, never Resolved. {} for any other album, and for a box's
    disc not proven (DSC-14b/16) or the closest kept in place, which carry reasons of their own."""
    if getattr(prop, "guessed", None) or getattr(prop, "status", "") != "identified" or tier_of(prop) != "exact" \
            or _set_hold(prop) or getattr(prop, "kept_in_place", "") or pressing_tier_of(prop) != "inferred":
        return {}
    rid = str(getattr(prop, "release_id", "") or "")
    if not rid:
        return {}
    source = "discogs" if str(getattr(prop, "provider", "") or "").startswith("discogs") else "musicbrainz"
    ref = rid
    if source == "discogs":
        # (as engine.suggestion_of: a Discogs pick MusicBrainz lists as the same pressing is the pair)
        twin = next((str(v[0]) for t in (getattr(prop, "targets", None) or ())
                     for v in [t.get("musicbrainz_albumid")] if v), "")
        ref = f"discogs:{rid}+{twin}" if twin else f"discogs:{rid}"
    return {"source": source, "id": rid, "ref": ref,
            "url": str(getattr(prop, "url", "") or ""), "by": CLOSEST_BY, "others": []}


def _album_only_reason(prop) -> str:
    """TAGMENDER_REASON of an album-only album: the album is known, its pressing is not."""
    tied = next((w for w in prop.why or [] if str(w).startswith("pressing unknown")), "")
    ref = str((getattr(prop, "suggested", None) or {}).get("ref") or "")
    # (TAG-1's withdrawal of TagMender's own pick keeps its reason: a later plan reads it to stay
    # album only as this one is - engine._withdrawn_before; the suggestion is in the plan then)
    if ref and "TagMender chose this album's pressing earlier" not in tied:
        # TIE-1: a tie-break suggested the pressing - which one, so you can confirm it later
        # (Needs attention, `tagmender plan PATH --release REF`)
        return reasons.encode(f"album known, pressing not established: {reasons.SUGGESTED_WORDS}{ref}",
                              ["ambiguous_release"])
    if any("(LIV-1)" in str(w) for w in prop.why or []):
        tied = "a live show no database lists: your own tags kept (LIV-1)"
    words = "album known, pressing not established" + (f": {tied.split(':', 1)[0]}" if tied else "")
    return reasons.encode(words, ["ambiguous_release"])


def _stale_credits(f, before, target, own, profile, changes, removals, read=None) -> dict:
    """REP-2: {field: value to write back ([] removes it)} for the credit fields TagMender's own
    earlier job wrote in this file (`own`: {field: (before, after)}) that the identification now
    gives it no value for: back to what the file held before that job, removed where it held
    nothing. Only where the file still holds exactly what TagMender wrote (a value you or another
    tagger changed since stays), the field policy lets the plan change it (never preserve, lock,
    fill_missing), the level writes it, the target is the same release TagMender wrote (its
    release IDs, written by TagMender's job, as the file holds them), and each database whose ID
    the file holds read its credits whole (`read`, engine.credits_read: Credits "Both" for
    MusicBrainz; Discogs's tracks lined up and its credits listed, its performers and the field
    not switched off)."""
    read = read or {}
    if not own or not target or not any(_vals(target.get(k)) for k in ("title", "tracknumber")):
        return {}
    import levels as _lv
    import match_albums as _ma
    mb = (_vals(before.get("musicbrainz_albumid")) or [""])[0].strip().lower()
    dg = (_vals(before.get("discogs_release_id")) or [""])[0].strip()
    if not (mb or dg):
        return {}
    if mb and ((_vals(target.get("musicbrainz_albumid")) or [""])[0].strip().lower() != mb
               or not read.get("musicbrainz")):
        return {}
    if dg and ((_vals(target.get("discogs_release_id")) or [""])[0].strip() != dg or not read.get("discogs")):
        return {}
    if not _ma.tagmender_wrote([(str(f), mb, dg)]):
        return {}                       # (the release IDs are not TagMender's own write)
    protected = set(read.get("protected") or ())
    out = {}
    for k, (was, left) in sorted(own.items()):
        was, left = list(was or ()), list(left or ())
        if not _vals(left) or _vals(target.get(k)) or k in changes or k in removals:
            continue
        if k.lower() in protected or (dg and k.startswith("performer:") and not read.get("discogs_performers")):
            continue                    # (a field the profile keeps Discogs from writing)
        if not _vals(before.get(k)) or not _ma._same_values(before.get(k), left) or _ma._same_values(was, left):
            continue
        if profile.policy(k) in ("preserve", "lock", "fill_missing"):
            continue
        if not _lv.restrict({k: left}, profile).get(k) or not tagio.holds(f, k):
            continue
        out[k] = _vals(was)
    return out


def completes_filed_set(props, profile) -> bool:
    """DSC-12: every album of PROPS is some discs of a release proven exactly whose album TagMender
    filed in the profile's library (found by its release IDs, _filed_homes), and those discs fill
    that album's empty slots - the watcher then waits for no other disc (DSC-1): the album you have
    holds them."""
    ok = False
    for prop in props or ():
        if prop.status != "identified":
            continue
        if not _lone_discs(prop):
            return False
        planner = Planner(profile, rules=[], overrides={})
        me, mine, total = _release_ids(prop), _prop_discs(prop), _set_total(prop)
        planner._planned |= {str(f) for f in prop.files}
        # (as a join is planned, _join_home / _own_album_dir: one album folder holding the release,
        # none of these discs there, no other release's or pressing's music, no audio in their slots)
        found = []
        for r in profile.filing_roots() if hasattr(profile, "filing_roots") else ():
            homes, _how, _gone = planner._filed_homes(me, os.path.realpath(os.path.expanduser(r)))
            for h in homes:
                held, _f = _discs_there(h, me, planner._planned)
                if held:
                    found.append((h, held))
        if len(found) != 1:
            return False
        h, held = found[0]
        ints = {d if not isinstance(d, tuple) else d[0] for d in held | mine}
        if held & mine or not all(n in ints for n in range(1, total + 1)) or \
                any(_home_conflict(h, me, planner._planned, mine, None)):
            return False
        try:                                # (a disc folder holding audio none of it this release's: yours)
            subs = [d for d in h.iterdir() if d.is_dir() and _DISC_NAME.match(d.name)]
        except OSError:
            subs = []
        if any(_audio_besides(d, planner._planned) and not _discs_there(d, me, planner._planned)[0] for d in subs):
            return False
        ok = True
    return ok


def tier_of(prop) -> str:
    """How far identification got (Proposal.tier; an older proposal without one: from its status)."""
    t = getattr(prop, "tier", "") or ""
    if t in TIERS:
        return t
    return "unresolved" if prop.status == "unresolved" else "exact"


PRESSING_TIERS = ("proven", "catalogue", "inferred", "original")


def pressing_tier_of(prop) -> str:
    """REL-2 (owner, 2026-12-06, ARCHITECTURE_V2 1b item 4a): TAGMENDER_PRESSING of an identified
    album - "proven" when its exact release is your copy's by a barcode, disc ID, matrix or shop
    tags (the matcher's PRF-1 proof, a release you chose), "catalogue" when your copy's catalogue
    number chose it (or a code several pressings carry: one of them written), "inferred" for a
    tie-break's pick written in full or one PRS-1 wrote before its withdrawal, "original" when no
    code pointed to a pressing (album only, Partial: ORG-1's original release); "" for an album
    not identified as one (a recording only)."""
    if prop.status != "identified":
        return ""
    t = getattr(prop, "pressing_tier", "") or ""
    if t in PRESSING_TIERS:
        return t
    tier = tier_of(prop)
    if tier in ("album_only", "partial"):
        return "original"
    if tier != "exact":
        return ""
    if getattr(prop, "guessed", None) or getattr(prop, "guessed_pick", False) or getattr(prop, "suggested", None):
        return "inferred"
    return "proven"


def build(proposals, profile, job_id=None, **kw) -> dict:
    for prop in proposals:          # absolute paths: undo and recover may run from another folder
        prop.source_dir = os.path.abspath(os.path.expanduser(str(prop.source_dir)))
        prop.files = [os.path.abspath(os.path.expanduser(str(f))) for f in prop.files]
    return Planner(profile, job_id, **kw).build(proposals)


def save(plan: dict, path) -> Path:
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    # ASCII: a file name that is not valid UTF-8 (surrogate escapes) comes back exactly
    tmp.write_text(json.dumps(plan, indent=1, ensure_ascii=True, default=str), encoding="ascii")
    os.replace(tmp, path)
    return path


def load(path) -> dict:
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(plan, dict):
        raise ValueError(f"{Path(path).name} is not a plan")
    if plan.get("version") != PLAN_VERSION:
        raise ValueError(f"plan version {plan.get('version')} is not {PLAN_VERSION}")
    return plan


def _enrichment_summary(profile) -> str:
    """One line saying how Discogs data is applied, and where that came from."""
    try:
        import tagger_settings
        s = profile.enrichment()
        src = (tagger_settings.source_label() if profile.follows_tagger()
               else "the plugin's defaults (follow_tagger_settings is off)")
        import profiles as _pf
        merge_from = ("from Sources" if s["merge_mode"] == _pf.SOURCE_MERGE.get(profile.source())
                      else "this profile's discogs_enrichment")
        return (f"Sources: {_pf.SOURCE_WORDS.get(profile.source(), profile.source())}; "
                f"Discogs Enrichment: merge {s['merge_mode']} ({merge_from}), styles {s['style_mode']}, "
                f"marketplace {'on' if s['marketplace'] else 'off'}, "
                f"original date in Date {'on' if s['prefer_original_date'] else 'off'}  (from {src})")
    except Exception:
        return ""


# --------------------------------------------------------------------------
# preview text (the CLI and GUI show the same thing)
# --------------------------------------------------------------------------
def format_note(fmt: dict) -> str:
    """What saving a file does beside its fields (tagio.file_options), in words."""
    out = []
    if fmt.get("v2"):
        out.append(f"as ID3v2.{fmt['v2']}")
    if fmt.get("join"):
        out.append(f"several values joined with \"{fmt['join']}\"")
    if fmt.get("v1") == 2:
        out.append("an ID3v1 tag added")
    elif fmt.get("v1") == 0:
        out.append("its ID3v1 tag removed")
    if fmt.get("enc") in (0, 1) and fmt.get("enc_change"):    # (only when a frame changes encoding)
        out.append("text in " + ("UTF-16" if fmt["enc"] == 1 else "Latin-1 (ISO-8859-1)"))
    if fmt.get("strip_ape"):
        out.append("its APEv2 tag removed")
    if fmt.get("strip_id3"):
        out.append("its ID3 tags removed")
    if fmt.get("fix_seektable"):
        out.append("its empty seek table removed")
    return ", ".join(out)


def preview(plan: dict, verbose=False) -> str:
    out = [f"Plan {plan['job']}  profile {plan['profile']}  ({plan['operation']})"]
    if plan.get("discogs_settings"):
        out.append(plan["discogs_settings"])
    for a in plan["albums"]:
        ident = a["identification"]
        shown = "HELD" if a["status"] == "ready" and held(a) else a["status"].upper()   # WEB-1
        head = f"\n[{shown}] {a['source_dir']}"
        if a["status"] == "excluded":
            head += f"\n    {a['label']} by rule '{a['rule']['name']}' (matched {a['rule']['matched']})"
        elif ident.get("status") == "identified":
            tier = ident.get("tier") or "exact"
            head += (f"\n    {ident['provider']} {ident['release_id'] or '(no release)'}  score {ident['confidence']:.1f}"
                     + (f"  margin {ident['margin']:.1f}" if ident.get("margin") is not None else "")
                     + f"  [{TIER_WORDS.get(tier, tier)}]")
            if tier in ("partial", "album_only"):
                codes, words = reasons.parse(ident.get("reason", ""))
                head += (f"\n    {'Partial' if tier == 'partial' else 'Album only (marked Partial)'}: "
                         f"{', '.join(codes)} — {words}")
            gs = ident.get("guessed") or {}
            if gs.get("id"):
                # TIE-1 (2026-11-20): the pressing a tie-break picked, written in full, marked Partial
                facts = ", ".join(str(x) for x in (gs.get("label"), gs.get("country"), gs.get("year")) if x)
                head += (f"\n    pressing guessed: {gs.get('source')} {gs['id']}" + (f" ({facts})" if facts else "")
                         + f" — {gs.get('by')}; {len(gs.get('others') or [])} other pressing(s) tie; "
                           "written in full, marked Partial")
            sg = ident.get("suggested") or {}
            if sg.get("id"):
                # TIE-1: the pressing a tie-break proposed, and how to confirm it
                facts = ", ".join(str(x) for x in (sg.get("label"), sg.get("country"), sg.get("year")) if x)
                head += (f"\n    suggested pressing: {sg.get('source')} {sg['id']}" + (f" ({facts})" if facts else "")
                         + f" — {sg.get('by')}; {len(sg.get('others') or [])} other pressing(s) tie"
                         + f"\n    to tag it in full: tagmender plan {shlex.quote(a['source_dir'])} "
                           f"--release {sg.get('ref')}"
                         + (" (the Discogs release with MusicBrainz's entry of the same pressing)"
                            if "+" in str(sg.get("ref") or "") else ""))
            if ident.get("evidence"):
                head += "\n    agreed: " + "; ".join(ident["evidence"][:6])
            if ident.get("why"):
                head += "\n    doubts: " + "; ".join(ident["why"][:4])
            if a.get("copies"):
                import dynamics
                head += "\n    copies: " + dynamics.words(a["copies"])     # VIN-6
        else:
            codes, words = reasons.parse(ident.get("reason", ""))
            head += f"\n    Unresolved: {', '.join(codes)} — {words}"
        if a.get("split"):
            sp = a["split"]
            head += (f"\n    split: version {sp['index'] + 1} of {sp['count']} found in {sp['of']}"
                     + (f", into {sp['folder']}" if sp.get("folder") else ""))
        if ident.get("provider_errors"):
            head += "\n    provider problems (recorded): " + "; ".join(f"{k}: {v}" for k, v in
                                                                      ident["provider_errors"].items())
        out.append(head)
        for c in a.get("conflicts") or []:
            out.append(f"    CONFLICT: {c}")
        for n in a.get("notes") or []:
            out.append(f"    note: {n}")
        for s in a.get("skipped") or []:
            out.append(f"    {s['label']}: {Path(s['file']).name} ({s['rule']}: {s['matched']})")
        for fe in a["files"]:
            if fe["op"] == "none" and not verbose:
                continue
            move = f"  ->  {fe['dst']}" if fe["dst"] != fe["src"] else ""
            out.append(f"    {fe['op']:<5} {Path(fe['src']).name}{move}")
            if fe.get("format"):
                out.append(f"           saved    {format_note(fe['format'])} (your tagger settings' tag options)")
            for r in fe["diff"]:
                if r["action"] in ("added", "changed", "removed") or verbose:
                    b = "; ".join(r["before"]) or "—"
                    af = "; ".join(r["after"]) or "—"
                    out.append(f"           {r['action']:<9} {r['field']}: {b[:50]} => {af[:50]}"
                               + (f"  ({r['note']})" if r.get("note") else ""))
        for c in a.get("companions") or []:
            note = "" if not c.get("rewrite") else \
                "  (replaced by the larger cover; the old one is kept for undo)" if c["rewrite"].get("cover") \
                else "  (TagMender's downloaded artist photo replaced by yours; kept for undo)" \
                if c["rewrite"].get("artist") else "  (file references updated)"
            if c.get("tidy") and not note:
                note = "  (into the covers folder)" if c["tidy"] == "covers" else "  (into the misc folder)"
            out.append(f"    {c['op']:<5} {Path(c['src']).name}  ->  {c['dst']}{note}")
        if a.get("artwork"):
            art = a["artwork"]
            if art["embed_into"]:
                rep = len(art.get("embed_replace") or [])
                out.append(f"    art   front cover embedded into {len(art['embed_into'])} file(s) from {art['source']}"
                           + (f" ({art.get('width')}x{art.get('height')}; replaces a smaller cover in {rep})"
                              if rep else ""))
            if art["file"]:
                out.append(f"    art   {art['file']}")
        if a.get("artist_photo") and a["artist_photo"]["embed_into"]:
            ap = a["artist_photo"]
            out.append(f"    art   artist photo of {ap['artist']} embedded into {len(ap['embed_into'])} file(s) "
                       f"from {ap['source']}"
                       + (f" (in place of the one TagMender embedded before in {len(ap['replace'])})"
                          if ap.get("replace") else ""))
        for sc in a.get("sidecars") or []:
            if sc.get("kind") == "artist":
                out.append(f"    art   {sc['dst']}  (artist photo, new file)")
            else:
                out.append(f"    lyric {Path(sc['dst']).name}  (time-synced lyrics, new file)")
    s = plan["summary"]
    out.append("\n" + ", ".join(f"{v} {k}" for k, v in sorted(s.items())))
    return "\n".join(out)


# ---- your own edits (the inspector's Tags and Artwork tabs) ----------------------------------
# An edit of one album, as the app keeps it (JSON): {"files": [the album's files], "tags": {field:
# value}, "file_tags": {file: {field: value}}, "cover": {"image": a staged image, "source": where
# it came from, "width", "height"} | None}. A value is a list (the values, in order), None (the
# tag removed) or KEEP (the file's own value kept: "Revert to Original"). A file's own edit wins
# over the album's. The planner applies the edits after it planned the album (Planner(edits=...),
# engine.Engine.edits), so a new preview keeps them; the app applies them to the plan it shows
# (apply_edits), and Apply writes them as any planned change - staged, verified, journaled and
# undoable. What you typed wins over the profile's field policy and the match's confidence.
KEEP = {"keep": True}
EDITABLE = ("ready", "unchanged", "unresolved")      # (an album blocked or excluded is never written)
LISTED = "listed"                                    # an album not looked up (List first: engine.listing)
BY_YOU = "you"                                       # a row's "by": the value is your edit


def editable(entry) -> bool:
    """Your edits can be made to this album: one of a preview (EDITABLE), or (EDT-2) one not
    looked up whose files are known - a plain edit, written by Save Tags (plain_plan)."""
    st = (entry or {}).get("status")
    return st in EDITABLE or (st == LISTED and bool((entry or {}).get("files")))


def plain_files(entry) -> list:
    """EDT-2: an album not looked up (engine.listing: "files" empty, "album_files" its files) as
    file entries a plain edit is made on: each file stays where it is, nothing is to be written
    (op "none") until you edit it. The entry is given them (once; never for another status)."""
    if entry.get("status") != LISTED or entry.get("files"):
        return entry.get("files") or []
    entry["files"] = [{"src": str(f), "dst": str(f), "op": "none", "changes": {}, "diff": []}
                      for f in entry.get("album_files") or []]
    return entry["files"]


def plain_pending(entry) -> bool:
    """EDT-2: an album not looked up with a plain edit not saved yet (Save Tags writes it)."""
    return (entry or {}).get("status") == LISTED and not edit_empty((entry or {}).get("edited")) and \
        has_work(entry)


def plain_plan(albums, job, profile="default") -> dict:
    """EDT-2: the plan Save Tags gives the executor for your plain edits of ALBUMS (not looked up,
    plain_pending): only the files your edits write, each where it is, with only your values
    (and your cover, embedded as any new cover is) - no look-up, no rename or move, no
    companion, no TagMender mark beyond the job's own journal. The files' fingerprints are those
    taken when the edit read them (apply_edits): one changed since is left alone (Changed). No
    Picard file settings (fmt): each file keeps its own ID3 version, ID3v1 and other tags."""
    import copy
    out = []
    for a in albums:
        if not plain_pending(a):
            continue
        e = copy.deepcopy({k: v for k, v in a.items() if not k.startswith("_") and k != "auto_artwork"})
        art = e.get("artwork") or {}
        embeds = set(art.get("embed_into") or [])
        e["files"] = [fe for fe in e.get("files") or [] if fe.get("op") != "none" or fe.get("dst") in embeds]
        for fe in e["files"]:
            fe.pop("auto", None)
            fe["op"] = "tag"
            fe["dst"] = fe["src"]
            fe["plain"] = True                        # (tagio.write: no frame moved or renamed)
        if art:                                       # (no cover file: a plain edit embeds only)
            art["file"] = None
        e.update(status="ready", companions=[], sidecars=[], skipped=[], conflicts=[], notes=[], plain=True)
        e.pop("held", None)
        e.pop("artist_photo", None)
        out.append(e)
    roots = sorted({os.path.realpath(d) for a in out for d in [a["source_dir"]] +
                    [str(Path(fe["src"]).parent) for fe in a["files"]]})
    return {"version": PLAN_VERSION, "job": job, "created": time.time(), "profile": profile or "default",
            "operation": "in_place", "plain": True, "roots": roots, "library_roots": [], "albums": out,
            "summary": {"ready": len(out)}}
_AUTO = ("changes", "diff", "op", "format", "names", "first", "lenient")


def edit_for(edits, source_dir, files):
    """The edit of this album from edits {realpath(album folder): [edit, ...]}: the one naming
    the most of its files (a folder may hold several albums), else None."""
    got = (edits or {}).get(os.path.realpath(str(source_dir)))
    if isinstance(got, dict):
        got = [got]
    mine = {os.path.realpath(str(f)) for f in files or []}
    best, most = None, 0
    for e in got or []:
        if not isinstance(e, dict):
            continue
        n = len(mine & {os.path.realpath(str(f)) for f in e.get("files") or []})
        if n > most or (not mine and best is None):
            best, most = e, n
    return best


def template_fields(template) -> set:
    """The tags a naming script reads (%discnumber%, %album% ...), lower case; never its own
    variables (%_edition%) or Picard's hidden ones."""
    return {m.lower() for m in re.findall(r"%([A-Za-z0-9][A-Za-z0-9_:]*)%", str(template or ""))}


def _naming_edit(edit, fields) -> dict:
    """The part of an edit the naming reads: {"tags": {field: value}, "file_tags": {realpath:
    {field: value}}} for the fields in fields; {} when it touches none."""
    if edit_empty(edit):
        return {}
    want = {str(f).lower() for f in fields or ()}

    def mine(d):
        return {k: v for k, v in (d or {}).items() if str(k).lower() in want}
    tags = mine(edit.get("tags"))
    per = {os.path.realpath(str(f)): mine(v) for f, v in (edit.get("file_tags") or {}).items()}
    per = {f: v for f, v in per.items() if v}
    return {"tags": tags, "file_tags": per} if tags or per else {}


def _edited_names(naming_edit, f) -> dict:
    """{field: value} of naming_edit for file f (its own edit over the album's)."""
    if not naming_edit:
        return {}
    return {str(k).lower(): v for k, v in dict(naming_edit.get("tags") or {}, **(
        (naming_edit.get("file_tags") or {}).get(os.path.realpath(str(f))) or {})).items()}


def edit_renames(entry, edit) -> bool:
    """Whether an edit of this album changes what its files are named after (a field its
    naming script reads, where the files are moved, copied or renamed) from what the plan
    named them with: apply_edits cannot name them again on the preview shown - a new preview
    (Planner(edits=...), engine.Engine.edits) does."""
    fields = entry.get("naming_fields")
    if not fields:
        return False
    return _naming_edit(edit, fields) != (entry.get("naming_edit") or {})


def _note_renames(entry, edit):
    """entry["renames"]: why this preview's names are no longer what your edits make them (a
    disc number, title ... the naming reads, edited or reverted since the album was planned):
    apply_edits cannot name files again - preview again, with the edits, to rename them."""
    entry.pop("renames", None)
    if not edit_renames(entry, edit):
        return
    now, was = _naming_edit(edit, entry["naming_fields"]), entry.get("naming_edit") or {}
    fields = set()
    for d in (now, was):
        fields |= {str(k).lower() for k in d.get("tags") or {}}
        fields |= {str(k).lower() for v in (d.get("file_tags") or {}).values() for k in v}
    entry["renames"] = (f"your edit of {', '.join(sorted(fields))} changes where the files go: "
                        "preview again to name them with it")


def edit_empty(edit) -> bool:
    return not edit or not (edit.get("tags") or any((edit.get("file_tags") or {}).values()) or edit.get("cover"))


def file_settings(profile) -> dict:
    """Picard's settings for saving a file (the ID3v2 version, ID3v1 ...), as the planner reads them."""
    return Planner(profile, rules=[], overrides=set())._file_settings()


def _restore(entry):
    """The album as the planner planned it, before any edit (the edits are applied to that)."""
    for fe in entry.get("files") or []:
        auto = fe.pop("auto", None)
        if auto is None:
            continue
        for k in _AUTO:
            if auto.get(k) is None:
                fe.pop(k, None)
            else:
                fe[k] = auto[k]
    for fe in entry.get("files") or []:
        if "auto_dst" in fe:                          # (a match moved it: where the planner put it)
            fe["dst"] = fe.pop("auto_dst")
    if "auto_artwork" in entry:
        entry["artwork"] = entry.pop("auto_artwork")
    for k in ("artist_photo", "sidecars"):
        if f"auto_{k}" in entry:
            entry[k] = entry.pop(f"auto_{k}")
    for ce in entry.get("companions") or []:
        if "auto_rewrite" in ce:
            ce["rewrite"] = ce.pop("auto_rewrite")
    if "auto_status" in entry:
        entry["status"] = entry.pop("auto_status")
    entry.pop("edited", None)


def _snapshot(entry):
    import copy
    for fe in entry.get("files") or []:
        fe["auto"] = copy.deepcopy({k: fe.get(k) for k in _AUTO})
    entry["auto_artwork"] = copy.deepcopy(entry.get("artwork"))
    entry["auto_status"] = entry.get("status")


def _names_follow(fe, wanted: dict):
    """NAM-13: your edit of the album artist (ALBUMARTISTS not edited) sets the album artists'
    names to it when the names planned or in the file are another credit's ("Bill Bruford" over
    "Bill Bruford's Earthworks; Django Bates; ..."): the folder and the tags say one artist."""
    val = wanted.get("albumartist")
    if "albumartists" in wanted or val is None or val == KEEP or not _vals(val):
        return
    changes = fe.get("changes") or {}
    if "albumartists" in changes:
        names = _vals(changes.get("albumartists"))
    else:
        try:
            names = _vals(tagio.read(fe["src"]).get("albumartists"))
        except Exception:
            names = []
    if names and not naming.names_agree(_vals(val), names):
        wanted["albumartists"] = _vals(val)


def _edit_file(fe, wanted: dict, fmt: dict | None):
    """fe's changes and rows with your values for the fields in wanted."""
    src = fe["src"]
    try:
        before = tagio.read(src)
    except Exception:
        before = {}
    changes, rows = dict(fe.get("changes") or {}), list(fe.get("diff") or [])
    for field_, val in wanted.items():
        if not field_ or field_.startswith("~"):
            continue
        key = tagio.canonical(src, tagio.field_name(field_))
        if val is not None and val != KEEP and not tagio.holds(src, key):
            continue                                  # (no place for it in this kind of file)
        had = _vals(before.get(key))
        if key in ("title", "artist", "album", "genre") and fe.get("first"):
            fe["first"].pop(key, None)                    # (the planner's ID3v1 value: yours replaces it)
            if not fe["first"]:
                fe.pop("first")
        names = {key, field_, tagio.field_name(field_)}
        rows = [r for r in rows if r["field"] not in names]
        for k in names:
            changes.pop(k, None)
        if val == KEEP:
            if had:
                rows.append({"field": key, "before": had, "after": had, "action": "kept (your edit)", "by": BY_YOU})
            continue
        if val is None:
            if had:
                changes[key] = None
                rows.append({"field": key, "before": had, "after": [], "action": "removed", "by": BY_YOU})
            continue
        held = tagio.stored(src, {field_: _vals(val)}, fmt)
        new = _vals(held.get(key, next(iter(held.values()), None)) if held else _vals(val))
        if new == had:
            rows.append({"field": key, "before": had, "after": had, "action": "kept (your edit)", "by": BY_YOU})
            continue
        for k, v in (held or {key: new}).items():
            changes[k] = _vals(v) or None
        rows.append({"field": key, "before": had, "after": new, "action": "changed" if had else "added",
                     "by": BY_YOU})
        if field_ != tagio.field_name(field_):          # (a custom tag spelled "MyTag": written so)
            fe["names"] = dict(fe.get("names") or {}, **{tagio.field_name(field_): field_})
        if key in ("title", "artist", "album", "genre") and len(_vals(val)) > 1:
            fe["first"] = dict(fe.get("first") or {}, **{key: [str(_vals(val)[0])]})
    fe["changes"], fe["diff"] = changes, rows
    if changes and fmt and not fe.get("format"):
        fe["format"] = fmt


MATCH = "match"                                      # an edit's pairs (gui.manual_match.MATCH_KEY)


def _number(v) -> int:
    """A tag's track or disc number ("3", ["3/12"]) as a number; 0 when it has none."""
    m = re.match(r"\s*(\d+)", (_vals(v) or [""])[0])
    return int(m.group(1)) if m else 0


def _position(changes: dict, before: dict) -> tuple:
    """(disc, track number) a file will have: the changes' value, else the file's own."""
    def pick(key):
        return _number(changes[key]) if key in (changes or {}) else _number(before.get(key))
    return (pick("discnumber") or 1, pick("tracknumber"))


def _place_by_match(entry, match: dict):
    """Files named and placed after the tracks your match gave them (Album > Match Files
    Manually): a file matched to another track than the plan gave it takes the new name the plan
    gave the file that had that track (with its own extension); a file left unmatched stays where
    it is (written in place, or left alone when the album is copied). Only where the plan renames
    or moves files; the covers and photos to embed, and the lyrics files, follow the files (a
    lyrics file of a track the file is no longer is not written)."""
    unmatched = {os.path.realpath(str(p)) for p in match.get("unmatched") or []}
    files = [fe for fe in entry.get("files") or [] if not fe.get("as_is")]
    pos, planned_at = {}, {}
    for fe in files:
        auto = fe.get("auto") or {}
        try:
            before = tagio.read(fe["src"])
        except Exception:
            before = {}
        was = _position(auto.get("changes") or {}, before)
        pos[fe["src"]] = (was, _position(fe.get("changes") or {}, before))
        planned_at.setdefault(was, fe["dst"])
    moved, taken = {}, set()
    later = []
    for fe in files:
        src, old = fe["src"], fe["dst"]
        if os.path.realpath(src) in unmatched:
            new = src
            if fe["op"] == "copy":                    # (a copy is never written over the original)
                fe["op"], fe["changes"], fe["diff"] = "none", {}, []
            else:
                fe["op"] = "tag" if fe.get("changes") else "none"
        elif old == src or pos[src][0] == pos[src][1]:
            new = old                                 # (named as planned: in place, or its own track)
        else:
            new = planned_at.get(pos[src][1])
            if new is None:                           # (a track no file of the plan had: after the others)
                later.append(fe)
                continue
            new = str(Path(new).with_suffix(Path(src).suffix))
        if new != old:
            fe["auto_dst"] = old
            fe["dst"] = new
            moved[old] = new
        taken.add(new)
    for fe in later:                                  # (its own planned name, unless another file has it now)
        old = fe["dst"]
        if old in taken:
            fe["auto_dst"] = old
            fe["dst"] = str(Path(old).parent / Path(fe["src"]).name)
            moved[old] = fe["dst"]
        taken.add(fe["dst"])
    if not moved:
        return
    import copy
    for k in ("artist_photo", "sidecars"):           # (as planned, for _restore: the match moved the files)
        if k in entry and f"auto_{k}" not in entry:
            entry[f"auto_{k}"] = copy.deepcopy(entry[k])
    for key in ("artwork", "artist_photo"):
        art = entry.get(key) or {}
        for lst in ("embed_into", "embed_replace"):
            if art.get(lst):
                art[lst] = [moved.get(d, d) for d in art[lst]]
    if entry.get("sidecars"):
        changed = {fe["src"] for fe in files if fe.get("auto_dst") is not None and
                   (os.path.realpath(fe["src"]) in unmatched or pos[fe["src"]][0] != pos[fe["src"]][1])}
        entry["sidecars"] = [sc for sc in entry["sidecars"] if sc.get("src") not in changed]


def _embed_front(profile) -> bool:
    try:
        return bool(profile["artwork"]["embed_front"])
    except Exception:
        return True


def _edit_cover(entry, cover: dict, profile):
    """Your cover in place of the new one: embedded into every track (in place of the cover
    each has), and in the cover file the plan writes or rewrites."""
    import artwork as _artwork
    image = Path(cover["image"])
    stage = ex.STATE_DIR / "staging" / "your-covers"
    emb = str(_artwork.embed_copy(image, stage))
    files = [fe for fe in entry.get("files") or [] if not fe.get("as_is")]
    into = [fe["dst"] for fe in files if _embed_front(profile) and Path(fe["src"]).suffix.lower() in EMBEDDABLE
            and (fe["op"] != "none" or fe["dst"] == fe["src"])]
    old = entry.get("artwork") or {}
    replace = [fe["dst"] for fe in files if fe["dst"] in into and _artwork.has_front(fe["src"])]
    for fe in files:
        if fe["dst"] in into and fe["op"] == "none":
            fe["op"] = "tag"
    replaced = old.get("replaced_file")
    for ce in entry.get("companions") or []:
        if replaced and ce.get("dst") == replaced and (ce.get("rewrite") or {}).get("cover"):
            new = _artwork.as_format(image, Path(ce["src"]).suffix, stage)
            ce["auto_rewrite"] = ce["rewrite"]
            ce["rewrite"] = dict(ce["rewrite"], **{"from": str(new),
                                                   "sha256": hashlib.sha256(new.read_bytes()).hexdigest()})
    entry["artwork"] = {"front": str(image), "embed": emb, "source": cover.get("source") or "Your image",
                        "why": "your choice", "embed_into": into, "file": old.get("file"),
                        "embed_replace": replace, "replaced_file": replaced,
                        "width": cover.get("width"), "height": cover.get("height"), "by": BY_YOU}


def apply_edits(entry: dict, edit: dict | None, profile=None, settings=None) -> dict:
    """entry (an album of a plan) with your edits applied, in place, from what the planner
    planned (applied again, an edit replaces the last one; none: the album as planned).
    Reads the files' tags (never writes them). An album that is not to be written (blocked,
    excluded, done) is left as it is."""
    _restore(entry)
    _note_renames(entry, edit)
    if edit_empty(edit) or not editable(entry):
        return entry
    plain = entry.get("status") == LISTED
    if plain:                                         # EDT-2: a plain edit keeps each file's own format:
        profile = settings = None                     # no profile's ID3 version, ID3v1 or tags removed
    _snapshot(entry)
    if plain:
        # (each file as your edit first read it: Save Tags writes none changed since - the
        # executor's "Changed". Kept until that file's own values change - never for an edit of the
        # whole album or its cover, so a change another program made after your first edit is
        # never taken for the file your edit was made on)
        for fe in entry.get("files") or []:
            mine = (edit.get("file_tags") or {}).get(fe["src"]) or \
                (edit.get("file_tags") or {}).get(os.path.realpath(fe["src"])) or {}
            stamp = json.dumps(mine, sort_keys=True, default=str)
            if fe.get("fingerprint") and fe.get("edit_stamp") == stamp:
                continue
            fe["edit_stamp"] = stamp
            try:
                fe["fingerprint"] = _fp(fe["src"])
            except OSError:
                fe["fingerprint"] = {"size": -1, "mtime_ns": -1}
    album_tags = dict(edit.get("tags") or {})
    per_file = {os.path.realpath(k): v for k, v in (edit.get("file_tags") or {}).items()}
    for fe in entry.get("files") or []:
        if fe.get("joined"):                   # (DSC-12: the album it joins, already filed - never edited here)
            continue
        wanted = dict(album_tags, **(per_file.get(os.path.realpath(fe["src"])) or {}))
        if not wanted or fe.get("as_is"):
            continue
        _names_follow(fe, wanted)
        fmt = fe.get("format")
        if fmt is None and settings is not None:
            try:
                fmt = tagio.file_options(fe["src"], settings)
            except Exception:
                fmt = None
        _edit_file(fe, wanted, fmt)
        if "~rating" in wanted and getattr(tagio, "WRITES_RATING", False):
            import mb_account                          # (your stars: tagio.write saves and reads them back)
            mb_account.plan_rating(fe, wanted["~rating"])
            if "~rating" in fe["changes"]:            # (tagio.read has no "~rating": checked in tagio.write)
                fe["lenient"] = list(dict.fromkeys(list(fe.get("lenient") or []) + ["~rating"]))
        if fe["changes"] and fe["op"] == "none" and fe["dst"] == fe["src"]:
            fe["op"] = "tag"
        auto = fe["auto"]
        if not fe["changes"] and fe["op"] == "tag" and auto.get("changes") and not fe.get("fix_pictures"):
            fe["op"] = "none"                          # (only your edit was to be written, and is undone)
    if isinstance(edit.get(MATCH), dict) and edit[MATCH].get("pairs") is not None:
        _place_by_match(entry, edit[MATCH])
    if edit.get("cover") and edit["cover"].get("image") and Path(edit["cover"]["image"]).exists():
        _edit_cover(entry, edit["cover"], profile)
    embeds = set((entry.get("artwork") or {}).get("embed_into") or []) | \
        set((entry.get("artist_photo") or {}).get("embed_into") or [])
    for fe in entry.get("files") or []:              # (a cover or photo still to embed keeps its track's write)
        if fe["op"] == "none" and fe["dst"] in embeds:
            fe["op"] = "tag"
    entry["edited"] = {"tags": album_tags, "file_tags": edit.get("file_tags") or {},
                       "cover": edit.get("cover")}
    if entry["status"] == "unchanged" and has_work(entry):
        entry["status"] = "ready"
    elif entry["status"] == "ready" and not has_work(entry):
        entry["status"] = "unchanged"
    return entry


def recount(plan: dict) -> dict:
    """plan's summary counted again (after an edit made an album ready or unchanged)."""
    counts = {}
    for a in plan.get("albums") or []:
        counts[a["status"]] = counts.get(a["status"], 0) + 1
    plan["summary"] = counts
    return plan


def as_dict(p: Proposal) -> dict:
    return asdict(p)
