"""engine.py - one processing engine for the CLI, the watcher, the GUI and the API.

  eng = Engine(profile)
  eng.albums_in(path)        -> [Group]          what is in a path: albums, disc sets, mixed
                                                  folders split by album, single files
  eng.identify(group)        -> plan.Proposal    MusicBrainz and Discogs (the matcher's own
                                                  evidence and scoring), fingerprints for
                                                  single tracks, the web as a last resort
  eng.plan(path)             -> plan dict        all of the above, then plan.build()
  executor.Executor(plan).run()                  the same executor every interface uses

Identification never depends on Picard. Tags come from the release itself:
  - MusicBrainz: mb_tags (Picard's mapping);
  - Discogs: the Discogs Enrichment plugin's own extraction code (discogs_mapping), so a
    Discogs-only album is tagged exactly as the plugin would tag it, with no MusicBrainz
    ID required or invented;
  - both, when they hold the same pressing (linked, or the matcher's "twin"): the
    MusicBrainz tags are the base and the Discogs release is applied to them the way the
    plugin applies it inside Picard (enrich(): its merge mode, style mode, field filters,
    protected tags, original date, track tags and artist-credit settling), with your
    plugin settings read from Picard.ini (tagger_settings). A profile's field_sources, if
    set, have the last word on named fields. Releases that are not the same pressing are
    never mixed.

Missing credentials, an outage or throttling at one provider is recorded on the album
(provider_errors) and does not make it unresolved when the other provider identified it.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import datetime
import heapq
import logging
import os
import queue
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import companions
import album_artist
import classical
import classical as classical_mod          # (discogs_parts's own "classical" is its flag)
import compilations
import marks
import credentials
import requirements as rq
import exclusions as ex
import logsetup
import match_albums as ma
import match_core as mc
import mb_tags
import tagger_settings
import tagio
import plan as planmod
import reasons
import stagetimes

DISC_DIR = re.compile(r"^(?:cd|disc|disk|dvd|side)\s*[-_.]?\s*(?:\d+|one|two|three|four|five|six|seven|eight|"
                      r"nine|ten|[a-h])\b|^\d{1,2}$", re.I)
_NUMBER_ONLY = re.compile(r"^\d{1,2}$")


_DISC_WORD = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
# "(Disc 1)", "[CD 2 of 3]", "(Disc One)", "(Disc 2: Live)" anywhere in the title, and an
# unbracketed "- Disc 2" / "CD1" at its end
_DISC_SUFFIX = re.compile(r"\s*[\(\[\{]\s*(?:disc|disk|cd|dvd)\s*" + _DISC_WORD +
                          r"(?:\s*(?:of|/)\s*\d+)?(?:\s*[:\-\u2013]\s*[^\)\]\}]*)?\s*[\)\]\}]"
                          r"|\s*(?:[-:,\u2013]\s*)?\b(?:disc|disk|cd|dvd)\s*" + _DISC_WORD +
                          r"(?:\s*(?:of|/)\s*\d+)?\s*$", re.I)
# DSC-15b: an unbracketed marker followed by the disc's own subtitle ("The Minimalists CD1:
# Steve Reich, Kyle Gann, Louis Andriessen"), taken off only where a title of its own is left
# before it (not "Mix CD 1: Pete Tong" beside "Mix CD 1: Sasha", nor "The CD 2: x")
_DISC_SUBTITLE = re.compile(r"(?<=\S)\s+(?:[-,\u2013]\s*)?\b(?:disc|disk|cd|dvd)\s*" + _DISC_WORD +
                            r"(?:\s*(?:of|/)\s*\d+)?\s*(?::|\s[-\u2013])\s*\S.*$", re.I)


def _off_disc_subtitle(title: str) -> str:
    head = _DISC_SUBTITLE.sub("", title).strip()
    words = [w for w in re.findall(r"\w+", head) if w not in ("the", "a", "an")]
    return head if head != title.strip() and len("".join(words)) >= 4 else title


def _as_your_files_name_it(files) -> dict:
    """An Unresolved album as your files name it ({"album", "albumartist", "artist", "genre"} of
    its first readable file; {} when none names its album): never the release it was compared
    with and did not fit - the album is shown, searched for and ruled on as itself (moe.'s
    "2017-06-17 4 Peaks Music Festival" was listed as the rejected "Live At The 2019 Peach
    Music Festival")."""
    for f in files or []:
        try:
            t = tagio.read(f)
        except Exception:
            continue
        if _first(t, "album"):
            return {k: [_first(t, k)] for k in ("album", "albumartist", "artist", "genre") if _first(t, k)}
    return {}


def _first(meta, k):
    return ((meta.get(k) or [""])[0] or "").strip()


# DSC-15: a disc marker in brackets followed by that disc's own span of years ("My Lives (Disc 3)
# 1989-1999" beside "My Lives [Disc 1]"): the years are the disc's subtitle, not the album's
_DISC_YEARS = re.compile(r"\s*[\(\[\{]\s*(?:disc|disk|cd)\s*" + _DISC_WORD + r"\s*[\)\]\}]\s*[-:\u2013]?\s*"
                         r"(?:19|20)\d\d(?:\s*[-\u2013/]\s*(?:(?:19|20)\d\d|\d\d))?\s*$", re.I)


def _album_title(meta, years=True) -> str:
    """The album title a file is grouped by: without its disc marker (DSC-15: "(Disc 1)", "[Disk
    4]", "- CD2", and with years=True "(Disc 3) 1989-1999" with the disc's own years)."""
    album = _first(meta, "album").casefold()
    if years:
        album_y = _DISC_YEARS.sub("", album)
    else:
        album_y = album
    return re.sub(r"\s+", " ", _DISC_SUFFIX.sub("", _off_disc_subtitle(album_y))).strip() or album


_DISC_MARK_NUMBER = re.compile(r"\b(?:disc|disk|cd)\s*(\d+)", re.I)


def _years_apart(fs, metas) -> dict:
    """DSC-15: {file: its title with the disc's years kept} for files whose titles are one only
    without those years, when that would join two discs of one number ("Hits (CD 2) 1999" and
    "Hits (CD 2) 2001": two albums); {} when the disc numbers all differ (one album's discs)."""
    bases = {f: _album_title(metas[f], years=False) for f in fs}
    if len(set(bases.values())) < 2:
        return {}
    marks = {}
    for f, b in bases.items():
        m = _DISC_MARK_NUMBER.search(_first(metas[f], "album"))
        marks.setdefault(b, set()).add(m[1].lstrip("0") if m else "")
    seen = set()
    for nums in marks.values():
        if nums & seen or "" in nums:
            return bases
        seen |= nums
    return {}


def _one_compilation(files, metas, title, folder) -> bool:
    """Tracks sharing an album title, by several artists, with no album artist: one
    compilation (a freedb/EAC rip of a Various Artists CD) when they say so, when their
    folder is named after the album, or when their track numbers are a set of one album's."""
    if any(_first(metas[f], "compilation").lower() in ("1", "true", "yes") for f in files):
        return True
    fold = lambda s: re.sub(r"[\W_]+", " ", s.casefold()).strip()  # noqa: E731
    t = fold(title)
    named = re.compile(r"(?:^| )" + re.escape(t) + r"(?: |$)") if t else None
    if named and any(named.search(fold(d.name)) for d in {folder, *{f.parent for f in files}}):
        return True                            # "1999 - Hits 1999"; not "Demos" for "Demo"
    nums, totals = [], set()
    for f in files:
        n, _, tot = _first(metas[f], "tracknumber").partition("/")
        if not n.strip().isdigit():
            return False
        nums.append((_first(metas[f], "discnumber").partition("/")[0].strip(), int(n)))
        totals.add(tot.strip() or _first(metas[f], "totaltracks") or _first(metas[f], "tracktotal"))
    return len(set(nums)) == len(nums) and len(totals) == 1 and "" not in totals


def album_keys(files, folder, metas=None) -> dict:
    """{file: which album it belongs to} for the audio files of one folder (with its disc
    folders): exclusions.album_key, with the disc left out of the title ("Album (Disc 1)"
    and "Album (Disc Two)" are one album). Within one title, tracks without an album artist
    join the album artist the others have; with no album artist at all, tracks by different
    artists are one compilation only when they look like one (_one_compilation) - otherwise
    "Greatest Hits" by Queen and by ABBA stay two albums."""
    metas = {f: (metas or {}).get(f) or ex.read_meta(f) for f in files}
    out, by_title = {}, {}
    for f in files:
        k = ex.album_key(metas[f])
        if k[0] != "tags":
            out[f] = k
        else:
            by_title.setdefault(_album_title(metas[f]), []).append(f)
    for title0, fs0 in list(by_title.items()):
        apart = _years_apart(fs0, metas)                 # DSC-15
        if apart:
            del by_title[title0]
            for f in fs0:
                by_title.setdefault(apart[f], []).append(f)
    for title, fs in by_title.items():
        aa = {f: _first(metas[f], "albumartist").casefold() for f in fs}
        ar = {f: _first(metas[f], "artist").casefold() for f in fs}
        aas = {v for v in aa.values() if v}
        if aas:
            for f in fs:
                who = aa[f] or (next(iter(aas)) if len(aas) == 1 else ar[f])
                out[f] = ("tags", who, title)
            continue
        artists = set(ar.values())
        if len(artists) > 1 and not _one_compilation(fs, metas, title, Path(folder)):
            for f in fs:
                out[f] = ("tags", ar[f], title)
        else:
            who = next(iter(artists)) if len(artists) == 1 else ""
            for f in fs:
                out[f] = ("tags", who, title)
    return out


def is_disc_dir(d: Path) -> bool:
    """A disc folder ("CD1", "Disc 2", "Disc One", "Side A"). A folder named only by a
    number counts when its siblings are numbered 1, 2, ... too: "Adele/19" and "Adele/21"
    are albums, "Box/1" and "Box/2" are discs."""
    if not DISC_DIR.match(d.name) or mc.parse_version(d.name):
        return False                      # ("DVD 2.0", "DVD 5.1": a version's folder, not "DVD 2")
    if not _NUMBER_ONLY.match(d.name):
        return True
    try:
        nums = sorted(int(x.name) for x in d.parent.iterdir() if x.is_dir() and _NUMBER_ONLY.match(x.name))
    except OSError:
        return False
    return len(nums) >= 2 and nums[0] == 1 and nums == list(range(1, len(nums) + 1))


# DSC-1: a disc of a set in a folder of its own beside the others, named after the set:
# "Album CD1", "Album - Disc 2", "Album [CD 1]", "Album (Disc 2)"
_SIBLING_DISC = re.compile(r"^(?P<stem>.*?[^\s._\-\[\(])[\s._\-]*[\[\(]?\s*(?:cd|disc|disk)\s*[-_.]?\s*"
                           r"(?P<n>\d{1,2})\s*[\]\)]?$", re.I)


def sibling_disc(d: Path):
    """DSC-1: (the set's name, disc number) of a disc folder named after its set ("Album CD1"
    -> ("Album", 1)), else None. A folder named as a disc alone ("CD1", "Disc 2") is a disc
    folder of the album folder holding it (is_disc_dir), not this."""
    d = Path(d)
    if is_disc_dir(d):
        return None
    m = _SIBLING_DISC.match(d.name)
    if not m or int(m["n"]) < 1:
        return None
    return m["stem"].strip(), int(m["n"])


def _format_word(fmt) -> str:
    """MIX-1: a database medium's format as a disc subtitle names it: "SACD", "CD", "Blu-ray",
    "DVD-Audio", "DVD"; else the format as given ("Digital Media")."""
    f = str(fmt or "").strip()
    kind = mc.medium_type(f)
    if kind == "sacd":
        return "SACD"
    if kind == "cd":
        return "CD"
    low = f.casefold()
    if "blu" in low:
        return "Blu-ray"
    if "dvd-audio" in low or "dvd audio" in low:
        return "DVD-Audio"
    if "dvd" in low:
        return "DVD"
    return f


_CHANNEL_WORDS = {1: "Mono", 2: "Stereo", 3: "3.0", 4: "Quad", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}


def version_subtitles(targets, files) -> bool:
    """MIX-1: two versions of the album in one folder matched as one release whose media carry
    no title (an SACD's stereo and 5.1 areas as discs 1 and 2): each such disc's subtitle is
    inferred from its format and its audio's layout - "SACD Stereo", "SACD 5.1", "Blu-ray 5.1",
    "CD" (a CD names no layout). Only when the discs' layouts or formats differ (a plain 2CD set
    is no two versions); a disc subtitle the database gives is never replaced. True when one
    was written."""
    if not targets or len(targets) != len(files):
        return False
    discs = {}
    for t, f in zip(targets, files):
        d = str((t.get("discnumber") or [""])[0]).partition("/")[0].strip()
        if not d:
            return False
        discs.setdefault(d, []).append((t, f))
    if len(discs) < 2:
        return False
    # (versions: two discs of the release holding the same tracks - not a CD and its bonus disc)
    lists = [tuple(mc.fold(str((t.get("title") or [""])[0])) for t, _f in m) for m in discs.values()]
    if len(set(lists)) == len(lists):
        return False
    words = {}
    for d, members in discs.items():
        fmts = {_format_word((t.get("media") or [""])[0]) for t, _f in members}
        lays = set()
        for _t, f in members:
            try:
                info = ma.read_file(Path(f))
            except Exception:
                return False
            area = mc.layout_of_channels(0, info.get("sacd_area"))
            n = int(info.get("channels") or 0)
            lays.add("Stereo" if area == "stereo" else
                     _CHANNEL_WORDS.get(n) or ("Multichannel" if area == "multichannel" else ""))
        if len(fmts) != 1 or len(lays) != 1 or "" in fmts or "" in lays:
            return False
        words[d] = (fmts.pop(), lays.pop())
    if len(set(words.values())) < 2:
        return False                                       # (the same disc twice over: no versions)
    wrote = False
    for d, (fmt, lay) in words.items():
        if any(t.get("discsubtitle") for t, _f in discs[d]):
            continue                                       # (the database's own title stays)
        text = fmt if fmt == "CD" else f"{fmt} {lay}"
        for t, _f in discs[d]:
            t["discsubtitle"] = [text]
        wrote = True
    return wrote


def _disc_sets(groups, metas) -> list:
    """DSC-1: sibling folders of one release ("Album CD1", "Album CD2": one parent, one set
    name, different disc numbers) whose tags name the same album are one album: their files
    join the first disc's group (Group.discs lists the folders) and the others are no group of
    their own. A mixed folder, or two folders naming the same disc, is left as it is."""
    sets = {}
    for g in groups:
        sd = None if g.others else sibling_disc(g.folder)
        if sd is None:
            continue
        keys = set(album_keys(g.files, g.folder, metas).values())
        if len(keys) != 1 or next(iter(keys))[0] != "tags":
            continue
        sets.setdefault((g.folder.parent, mc.fold(sd[0]), next(iter(keys))), []).append((sd[1], g))
    joined = set()
    for members in sets.values():
        if len({n for n, _g in members}) != len(members):
            continue                                     # (two folders say the same disc)
        members.sort(key=lambda m: m[0])
        first = members[0][1]
        first.discs = [g.folder for _n, g in members]
        if len(members) > 1:
            first.files = [f for _n, g in members for f in g.files]
            first.single = False
            joined |= {id(g) for _n, g in members[1:]}
    return [g for g in groups if id(g) not in joined]


# DSC-3: a disc folder holding two discs of a set ("CD02-03 1973 Out-Takes") and its
# parts ("Part 1", "Part 2"): the range's discs in order
# (written tight, "CD02-03" / "CD2-3": never "CD1 - 12 Inch Mixes" - no spaces around its
# dash, no "12 inch", at most ten discs: box_part_disc)
_DISC_RANGE = re.compile(r"^(?:cd|disc|disk)\s*[-_.]?\s*(?P<a>\d{1,2})[-–](?P<b>\d{1,2})(?!\d)"
                         r"(?!\s*(?:inch|in\b|\"|''|'))", re.I)
_PART_DIR = re.compile(r"^(?:part|pt\.?)\s*[-_.]?\s*(?P<n>\d{1,2})$", re.I)


def box_part_disc(d: Path):
    """DSC-3: the set's disc number a part folder of a disc-range folder holds ("CD02-03 .../
    Part 2" -> 3), else None: the range counts up (b > a) and the part lies within it."""
    d = Path(d)
    m, r = _PART_DIR.match(d.name), _DISC_RANGE.match(d.parent.name)
    if not m or not r:
        return None
    a, b, n = int(r["a"]), int(r["b"]), int(m["n"])
    if not (1 <= a < b <= a + 9 and 1 <= n <= b - a + 1):
        return None
    return a + n - 1


def _box_disc_dir(d: Path, folder: Path) -> bool:
    """DSC-2 / DSC-3: d is one disc's folder of the set in folder - a disc folder of it
    ("CD1", "CD01 1974 First Album"), or a part of a disc-range folder of it ("CD02-03 .../Part 1")."""
    if d.parent == folder:
        return is_disc_dir(d)
    return d.parent.parent == folder and box_part_disc(d) is not None and is_disc_dir(d.parent)


def _one_box(folder, files, keys, metas) -> bool:
    """DSC-2: a set's disc folders ("CD1" ... "CD4" in "Holy Diver [2022 RM DLX 4CD]") whose
    discs each carry their own album title ("Holy Diver [2022 Barresi RMX]", "... Live In
    Fresno", "... Outtakes, Singles & B-Sides") are still one release: every file lies in a
    disc folder of FOLDER, each disc folder is tagged as one album, all by one same album
    artist, and no two disc folders' tags name the same disc number. A folder with tracks of
    its own beside them, an untagged disc, or two artists' albums are left as they are."""
    by_dir = {}
    for f in files:
        d = Path(f).parent
        if not _box_disc_dir(d, folder):
            return False
        by_dir.setdefault(d, []).append(f)
    if len(by_dir) < 2:
        return False
    artists, numbers = set(), []
    for d, fs in by_dir.items():
        ks = {keys[f] for f in fs}
        if len(ks) != 1:
            return False                                   # (a disc folder of two albums)
        k = next(iter(ks))
        if k[0] != "tags" or not k[1]:
            return False
        artists.add(k[1])
        nums = {_first(metas.get(f) or {}, "discnumber").partition("/")[0].strip().lstrip("0") for f in fs} - {""}
        if len(nums) != 1:
            return False                                   # (no disc number: nothing says it is a disc of one set)
        part = box_part_disc(d) if d.parent != folder else None
        if part is not None and nums != {str(part)}:
            return False                                   # (DSC-3: "CD02-03/Part 2" tagged as another disc than 3)
        numbers.extend(nums)
    return len(artists) == 1 and len(numbers) == len(set(numbers))


# DSC-5: the CD count a box set's folder names ("Complete Box 13CD+DVD", "(2011, 7CD+DVD, Sony,
# ...)", "[16 CD]", "4xSACD"): a number written right before "CD" - never a catalogue number's
# digits ("88697763332-4"), never the disc word of a disc folder ("CD4-5")
_BOX_CD_COUNT = re.compile(r"(?<![\w.\-])(\d{1,3})\s*[x×]?\s*(?:shm-?|blu-?spec\s*|hq|uhq|sa)?cds?(?![a-z0-9])",
                           re.I)


def box_cd_count(name) -> int:
    """DSC-5: the number of CDs a folder's name says it holds ("13CD+DVD" -> 13), when it names
    one count only and at least two CDs; else 0."""
    counts = {int(m[1]) for m in _BOX_CD_COUNT.finditer(str(name or ""))}
    return counts.pop() if len(counts) == 1 and min(counts) >= 2 else 0


def _disc_tag(meta) -> tuple:
    """(disc number, disc total) a file's tags give, as text without leading zeros ("" for none):
    "4/7" and "04" with a total tag of "7" are both ("4", "7")."""
    num, _s, total = _first(meta, "discnumber").partition("/")
    total = total.strip() or _first(meta, "totaldiscs") or _first(meta, "disctotal")
    return num.strip().lstrip("0"), total.strip().lstrip("0")


def numbered_box(box: Path, found: dict, metas: dict) -> bool:
    """DSC-5 (BOX-1): a box set's folder whose discs sit in folders of its own named as albums
    ("01. (1980) - Kenso (2012) - KIZC 168"; "CD3. 1992. Amused to Death (88697763332-3)"),
    some holding two discs in disc folders ("CD4-5. 2005. Ca Ira (2CD, ...)/CD1" and "/CD2"), is
    one album - the box - when every sign of it agrees: the folder's name gives its CD count N
    (box_cd_count) and it has no tracks of its own; each of its audio folders is a sub-folder
    of it, or a disc folder of one (a sub-folder holding disc folders has no tracks beside
    them); each such folder's files are tagged as one album with one disc number, by one album
    artist all through; the disc numbers are 1 .. N, each once, rising in the folders' order;
    and no file's disc total says fewer than N discs (a "1 of 1" standalone album). An artist's
    folder or a "Compilations" folder of albums each tagged disc 1, a box whose discs' tags
    leave a gap or count otherwise, two artists' albums - stay apart as before."""
    got = _box_discs(box, found, metas)
    return bool(got) and got[1] == list(range(1, got[0] + 1))


def cd_split_box(box: Path, found: dict) -> bool:
    """DSC-18: a folder whose name gives its CD count M ("Seven Classic Albums [4CD]") holding
    its albums in folders of its own (more than M, none deeper, no tracks of its own) and M rip
    logs whose tables of contents the files, in the folders' order, fit run by run
    (match_albums.cd_split): one album - the M-CD release - never each folder an album of its own
    matched to the original record it was."""
    n = box_cd_count(box.name)
    if n < 2 or box in found:
        return False
    dirs = [d for d in found if box in d.parents]
    if len(dirs) <= n or any(d.parent != box for d in dirs):
        return False
    try:
        tocs = {log["toc"] for log in ma.rip_logs(box) if log["toc"]}
        if len(tocs) != n:
            return False
        files = [f for d in dirs for f in found[d]]
        return bool(ma.cd_split(box, [(Path(f), ma.read_file(Path(f))) for f in files]))
    except Exception:                                  # (a file that cannot be read: no set)
        return False


# DSC-13: the words a box set's folder names itself by ("Box Set", "BoxSet", "Box", "The Complete
# Albums Collection", "Complete Studio Recordings"); a CD count (box_cd_count) says it too
_BOX_WORDS = re.compile(r"\bbox[\s_-]*set\b(?!s)|\bboxset\b(?!s)|\bbox\b(?=\s*(?:$|[-\u2013(\[{,]|\d))", re.I)
# ("Complete ... Collection" only as the folder's own title, never "My Complete X Collection")
_COMPLETE_TITLE = re.compile(r"^(?:the\s+)?complete\b(?:\s+\w+){0,3}?\s+collection\b|"
                             r"^(?:the\s+)?complete\s+(?:albums|studio\s+(?:albums|recordings))\b", re.I)


def says_box(name) -> bool:
    """DSC-13: a folder's name says it is a box: "Box Set", "BoxSet", "Box" ending a part of the
    name ("THRAK BOX - Live ...", "The Classical Chillout Box - 2003" - never "Out of the Box
    Sessions", "Box Sets"), or its own title is "The Complete ... Collection", "Complete Albums",
    "Complete Studio Recordings". DSC-23: a name written without spaces is read word by word
    ("TheCompleteColumbiaAlbumCollection", "The_Complete_Columbia_Album_Collection",
    "The.Complete.Album.Collection")."""
    name = str(name or "")
    if _BOX_WORDS.search(name):
        return True
    bare = re.sub(r"^\s*(?:19|20)\d\d\s*[-.\u2013]\s*", "", name)
    if any(_COMPLETE_TITLE.match(part.strip()) for part in bare.split(" - ")):
        return True
    spaced = words_of_name(name)
    return spaced != name and strong_box_name(spaced)


def strong_box_name(name) -> bool:
    """SET-0 / DSC-23: a name that says box beyond doubt - "Box Set" / "BoxSet", its own title "The
    Complete ... Collection" / "Complete Albums" / "Complete Studio Recordings", or a CD count
    ("19CD", "70 CD") - never a bare "Box" ("JukeBox", "MusicBox", "Out Of The Box", "Box")."""
    name = words_of_name(str(name or ""))
    if re.search(r"\bbox[\s_-]*set\b(?!s)|\bboxset\b(?!s)", name, re.I) or _BOX_CD_COUNT.search(name):
        return True
    bare = re.sub(r"^\s*(?:19|20)\d\d\s*[-.\u2013]\s*", "", name)
    return any(_COMPLETE_TITLE.match(part.strip()) for part in bare.split(" - "))


def words_of_name(name) -> str:
    """DSC-23: a folder name written without spaces, in words: CamelCase split
    ("TheCompleteColumbiaAlbumCollection" -> "The Complete Columbia Album Collection"), and "_" or
    "." between words read as spaces when the name has no space at all. A name with spaces is
    returned as it is (its dots and underscores mean something there: "Vol.2", "A_B")."""
    name = str(name or "")
    if " " in name.strip():
        return name
    out = re.sub(r"[_.]+", " ", name) if re.search(r"[A-Za-z][_.][A-Za-z]", name) else name
    out = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", out)
    return re.sub(r"\s+", " ", out).strip()
_COMPILATION_WORD = re.compile(r"\bcompilations?\b|^\s*(?:va|v\.a\.|various(?:\s+artists)?)\s*[-–]", re.I)
_VARIOUS = ("various artists", "various", "va", "")


# DSC-13: what a set's name says beside its title - box words, a CD count, years ("The Set Box Set
# 3CD 2011" -> "The Set")
_BOX_COUNT_YEARS = re.compile(r"\bbox[\s_-]*sets?\b|\bboxset\b|\bbox\b|" + _BOX_CD_COUNT.pattern +
                              r"|(?<!\d)(?:19|20)\d\d(?!\d)", re.I)


def said_set(box: Path, found: dict, metas: dict) -> bool:
    """DSC-13: said_set_dirs found the set's disc folders (all of FOLDER's, or all but a stray one)."""
    return bool(said_set_dirs(box, found, metas))


def said_set_dirs(box: Path, found: dict, metas: dict) -> list:
    """DSC-13: a folder whose name says it is a set - a CD count ("14 CD", even one fewer than its
    disc folders: the box's own bonus disc) or box words ("Box Set", "BoxSet", "Complete Albums
    Collection") - is one album, its discs, whatever album each disc is tagged as, when every sign
    agrees: it has no tracks of its own; each of its audio folders is a folder of it (none deeper)
    whose name begins with a disc word or a number ("CD01 Cold Spring Harbor", "01. Title", "Disc
    3 - Title"), numbered 1 to N, each once, N two or more (the CD count N or N - 1); each holds one
    album by its tags (or, folders side by side, one album of their own discs numbered 1 to k of k);
    all by one album artist, or each naming the artist the folder is named after
    ("John Mayer Trio" in "John Mayer - John Mayer (BoxSet, 5CD)") - Various Artists only where the
    name says box or compilation; no disc tag against its folder's number; and no disc is tagged
    "1 of 1" with a release ID or barcode (a standalone release's own). An artist's folder of
    numbered albums ("Billy Joel - Discography/01. Cold Spring Harbor") stays apart unless its disc
    folders carry a disc word or its name a CD count; a series' volumes in a folder that does not
    say it is a set stay as DSC-7 has them."""
    name = box.name
    count = box_cd_count(name)
    words = says_box(name)
    if not (count or words) or box in found:
        return []                                    # (the name first: most folders say no set)
    dirs = [d for d in found if box in d.parents]
    if len(dirs) < 2 or any(d.parent != box or mc.version_layout(d.name) for d in dirs):
        return []                                    # (audio deeper down: no one level of discs)
    numbers = {}
    for d in dirs:
        m = _LEAD_NUMBER.match(d.name)
        if not m:
            return []
        numbers[d] = int(m[1])
    n = len(dirs)
    disc_words = all(is_disc_dir(d) for d in dirs)
    if sorted(numbers.values()) != list(range(1, n + 1)) or (count and n not in (count, count + 1)):
        return []
    if count and n == count + 1 and not disc_words:
        # (a box and a stray album numbered on - "CD1" .. "CD3" and "04 - Single" in "(3CD)": the
        # disc-worded folders, as many as the count, numbered 1 to N, are the box; the stray one
        # stays the album it is)
        worded = [d for d in dirs if is_disc_dir(d)]
        if len(worded) == count and sorted(numbers[d] for d in worded) == list(range(1, count + 1)):
            return said_set_dirs(box, {d: fs for d, fs in found.items() if d not in dirs or d in worded}, metas)
        return []
    files = [f for d in dirs for f in found[d]]
    keys = album_keys(files, box, metas)
    if any(k[0] != "tags" for k in keys.values()):
        return []                                    # (an untagged disc)
    # (an album of two discs or more within the set, in folders side by side - "cd7 - Live (I)" and
    # "cd8 - Live (II)" both tagged as "CD 7&8 - Live (I & II)", discs 1/2 and 2/2: its own numbering)
    runs = {}
    for d in sorted(dirs, key=lambda x: numbers[x]):
        runs.setdefault(next(iter({keys[f] for f in found[d]})), []).append(d)
    inner = {}
    for run in runs.values():
        if len(run) > 1 and [numbers[d] for d in run] == list(range(numbers[run[0]], numbers[run[0]] + len(run))):
            for i, d in enumerate(run, 1):
                inner[d] = (str(i), str(len(run)))
    for d in dirs:
        if len({keys[f] for f in found[d]}) != 1:
            return []                                # (a folder of two albums)
        for f in found[d]:
            meta = metas.get(f) or {}
            num, total = _disc_tag(meta)
            if num not in ("", "1", str(numbers[d])) and (num, total) != inner.get(d):
                return []                            # (a disc tag against the folder's number)
            if num == "1" and total == "1" and (
                    _first(meta, "musicbrainz_albumid") or _first(meta, "barcode")):
                return []                            # (a standalone release's own disc 1 of 1)
    artists = {k[1] for k in keys.values()}
    if artists & set(_VARIOUS):
        if not (artists <= set(_VARIOUS) and (words or _COMPILATION_WORD.search(name))):
            return []
    elif len(artists) > 1:
        who = _title_fold(_folder_artist(name))
        if not who or not all(re.search(rf"(?<!\w){re.escape(who)}(?!\w)", _title_fold(a)) for a in artists):
            return []                                # (two artists' albums)
    if len(artists) == 1 and not artists & set(_VARIOUS) and _artist_folder(box, next(iter(artists))) \
            and not disc_words:
        return []                                    # (an artist's folder of numbered albums, a count or not)
    if not disc_words and not words:
        # (folders "01 - Alpha", "02 - Beta" each tagged as an album of its own, none naming the
        # set, in a folder that gives only a count: albums numbered in a folder, never one box's
        # discs - "Box Set" in the name says otherwise)
        titles = {k[2] for k in keys.values()}
        own = _bare_name(name.split(" - ", 1)[1] if " - " in name else name)
        own = _title_fold(_BOX_COUNT_YEARS.sub(" ", own))
        named = own and any(own in _title_fold(t) or own in _title_fold(d.name) for t in titles for d in dirs)
        if len(titles) == n and not named:
            return []
    return sorted(dirs)


def noted_set_dirs(box: Path, found: dict, metas: dict) -> list:
    """DSC-20: a folder whose name says it is a set (says_box's words or a CD count) and whose own
    notes list its parts is one album - the set - whatever each part is tagged as, when every sign
    agrees: it has no tracks of its own and is no artist's folder by DSC-10's words; a notes file
    at its root names every audio folder below it, each once (match_albums.noted_set_discs: the
    folders at its root, or one level deeper beneath a folder of no audio, "Bonus/"; none a version
    folder); and every file's artist or album artist names the artist the folder is named after
    ("Warsaw" credited with album artist "Joy Division"; "Various Artists" as album artist beside
    the artist "Joy Division") - or, for fewer than half the parts, a credit the part's own folder
    names ("01 - The Warsaw demo session", by "Warsaw" alone). The set's audio folders, sorted;
    [] otherwise."""
    if box in found or not (says_box(box.name) or box_cd_count(box.name)):
        return []                                    # (the name first: most folders say no set)
    who = _folder_artist(box.name)
    if not who or _artist_folder(box, who) or _title_fold(who) in _VARIOUS or _COMPILATION_WORD.search(box.name):
        return []                                    # (no artist named; an artist's folder; Various Artists)
    dirs = [d for d in found if box in d.parents]
    if not ma.noted_set_discs(box, dirs):
        return []                                    # (no notes naming every part; bare "CD1", "Disc 2")
    for d in dirs:
        for f in found[d]:
            meta = metas.get(f) or {}
            if _disc_tag(meta) == ("1", "1") and any(_first(meta, k) for k in ("musicbrainz_albumid", "barcode",
                                                                                  "discogs_release_id")):
                return []                            # (a standalone release's own disc 1 of 1, as DSC-13)
    def names(name, text):
        name = _title_fold(name)
        return bool(name) and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", _title_fold(text)) is not None
    credited = 0
    for d in dirs:
        metas_d = [metas.get(f) or {} for f in found[d]]
        if all(any(names(who, v) for k in ("artist", "albumartist") for v in m.get(k) or ()) for m in metas_d):
            continue
        # (a part credited to another name that its own folder - as the notes list it - names: Joy
        # Division's "01 - The Warsaw demo session (1977-07-18)", its files by "Warsaw", the band's
        # first name, no album artist. Fewer than half the parts; any other credit keeps it apart)
        own = {v for m in metas_d for k in ("artist", "albumartist") for v in m.get(k) or () if v.strip()}
        if not own or not all(any(names(v, d.name) for k in ("artist", "albumartist") for v in m.get(k) or ())
                              for m in metas_d) or not all(names(v, d.name) or names(who, v) for v in own):
            return []                                # (a part by another artist, or untagged)
        credited += 1
    if credited * 2 >= len(dirs):
        return []
    return sorted(dirs)


def noted_set(box: Path, found: dict, metas: dict) -> list:
    """DSC-20: the parts of a set its own notes list (noted_set_dirs) that no earlier rule takes as
    its shape - DSC-5's numbered box, DSC-13's said set, DSC-9's volumes, DSC-18's CD split, a
    titled box: those are what they were. The one test the grouping, the planning and
    match_albums.read_album share; [] otherwise."""
    got = noted_set_dirs(box, found, metas)
    if not got or titled_box(box, found, metas) or volume_set(box, found, metas) or \
            said_set_dirs(box, found, metas) or numbered_box(box, found, metas) or cd_split_box(box, found):
        return []
    return got


def noted_set_order(box, files) -> dict:
    """DSC-20: {part folder: disc number} when FILES (all the audio of BOX) are a set its own notes
    list (noted_set), in the notes' order; {} otherwise. The cheap tests first: the name, the notes."""
    box = Path(box)
    if not (says_box(box.name) or box_cd_count(box.name)):
        return {}
    found = {}
    for f in files:
        found.setdefault(Path(f).parent, []).append(Path(f))
    order = ma.noted_set_discs(box, list(found))
    if not order:
        return {}
    metas = ex.read_many(f for fs in found.values() for f in fs)
    return order if noted_set(box, found, metas) else {}


def _folder_artist(name) -> str:
    """DSC-13: the artist a box's folder is named after - the part before " - ", a year in front
    aside ("2013 - John Mayer - John Mayer (BoxSet, ...)" -> "John Mayer"); "" for none."""
    name = re.sub(r"^\s*(?:19|20)\d\d\s*[-.–]\s*", "", str(name or ""))
    head, sep, _rest = name.partition(" - ")
    return head.strip() if sep else ""


# DSC-6: the words a twofer's folder joins its albums' titles with ("The Stranger & An Innocent
# Man", "Album One / Album Two", "One + Two", "One and Two")
_TITLE_JOIN = re.compile(r"\s+(?:&|\+|/|and|und|et|y)\s+|\s*/\s*", re.I)
# a year or bracketed part around the title in a folder's name: "1992 - ", " (2CD)", " [Columbia]"
_NAME_EXTRAS = re.compile(r"^\s*(?:19|20)\d\d\s*[-.–]\s*|\s*[\(\[\{][^\)\]\}]*[\)\]\}]")


def _own_guess(meta):
    """TIE-1 / TIR-1: the match of "pressing guessed: <release> (<by>)" in a file's tags (META) that
    TagMender's own earlier job marked Partial as a guess - group 1 the release, group 2 the
    tie-break - else None. The release IDs, album title and codes that job wrote are its own guess,
    never evidence of the copy (_still_guessed, _disc_not_box)."""
    if str(((meta or {}).get("tagmender") or [""])[0]).casefold() != "partial":
        return None
    m = re.search(r"pressing guessed: (\S+)(?: \((.*?)\)?)?\s*$",
                  " ".join(map(str, (meta or {}).get("tagmender_reason") or ())))
    return m if m and m.group(1) != "?" else None


def _title_fold(text) -> str:
    return re.sub(r"[\W_]+", " ", str(text or "").casefold()).strip()


def numbered_disc_set(folder: Path, files, keys, metas=None) -> bool:
    """DSC-7: a folder whose tracks all lie in disc folders of its own numbered 1 to N ("Disc 1
    1974 - Streetlife Serenade", "Disc 02", "Disc 3 - 52nd Street (Original Album Classics #2)"),
    each number once, N two or more, by one artist, is one set - its discs - whatever album each
    disc is tagged as (an "Original Album Classics" box: each disc its own album's title). A
    folder with tracks of its own, a gap or a repeat in the numbers, two artists, or a folder
    not named as a disc stays as before."""
    dirs = {f.parent for f in files}
    if len(dirs) < 2 or any(d.parent != folder or not is_disc_dir(d) for d in dirs):
        return False
    numbers = []
    for d in dirs:
        m = _LEAD_NUMBER.match(d.name)
        if not m:
            return False
        numbers.append(int(m[1]))
    if sorted(numbers) != list(range(1, len(dirs) + 1)):
        return False
    artists = {k[1] for k in keys.values() if k[0] == "tags"}
    if not (all(k[0] == "tags" for k in keys.values()) and len(artists) == 1 and all(artists)):
        return False
    # (and its discs name the set: half of them at least carry the set folder's title in brackets
    # in their folder's name or album tag - "52nd Street (Original Album Classics #2)" - or as
    # their album tag itself; "Drops 1" and "Drops 2" in "Drops (2001-2004)/Disc 1", "/Disc 2"
    # are a series' volumes, each its own release, and "CD1", "CD2" of an artist's folder two albums)
    name = _title_fold(_bare_name(folder.name))
    if not name:
        return False
    metas = metas or {}

    def names_set(d):
        tags = {_first(metas.get(f) or ex.read_meta(f), "album") for f in files if f.parent == d}
        for text in [d.name, *tags]:
            if any(_title_fold(b) == name for b in re.findall(r"[\(\[\{]([^\)\]\}]*)[\)\]\}]", text)):
                return True
        return any(_title_fold(t) == name for t in tags)
    return 2 * sum(1 for d in dirs if names_set(d)) >= len(dirs)


def _ascii_fold(text) -> str:
    """A name compared without case, accents or punctuation ("Arvo Pärt" is "arvo part")."""
    return _title_fold(unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode())


def _credited_names(artist) -> set:
    """DSC-2b: the names an album artist credits, each without its role in brackets ("Wieland
    Kuijken (violoncello), Piet Kuijken (clavecin)" -> {"wieland kuijken", "piet kuijken"})."""
    bare = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", str(artist or ""))
    parts = re.split(r"\s*(?:,|;|/|&|\band\b|\bfeat\.?|\bwith\b)\s*", bare, flags=re.I)
    return {_ascii_fold(x) for x in parts if _ascii_fold(x)}


def _lead_name(artist) -> str:
    """DSC-2b: the first name an album artist credits, its role in brackets aside ("Wieland
    Kuijken (violoncello), Piet Kuijken" -> "wieland kuijken")."""
    bare = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", str(artist or ""))
    parts = re.split(r"\s*(?:,|;|/|&|\band\b|\bfeat\.?|\bwith\b)\s*", bare, flags=re.I)
    return next((_ascii_fold(x) for x in parts if _ascii_fold(x)), "")


def _folder_title(folder: Path) -> str:
    """DSC-2b: the album title a folder's name gives ("Arvo Part - The Collection - 2021" -> "the
    collection"): its year in front, brackets, years standing alone as a part and the artist
    part before " - " left out."""
    name = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", re.sub(r"^\s*(?:19|20)\d\d\s*[-.\u2013]\s*", "", folder.name))
    parts = [x.strip() for x in name.split(" - ") if x.strip() and not re.fullmatch(r"(?:19|20)\d\d", x.strip())]
    if len(parts) >= 2:
        parts = parts[1:]
    return _ascii_fold(" - ".join(parts))


def same_title_disc_set(folder: Path, files, keys, metas=None) -> bool:
    """DSC-2b: a folder whose tracks all lie in disc folders of its own named as discs and
    numbered 1 to N ("CD1" .. "CD9", "CD3 - Suite 5 & Gamba"), each number once, N two or more,
    each folder tagged as one album and all of them as the same album - its title compared
    without its disc marker and without a leading "Artist - " naming the folder's artist ("The
    Collection" and "Arvo Part - The Collection - CD2") - is one set, whatever album artist each
    disc credits (the performers of each disc: Bach - 6 Suites (Wieland Kuijken, Piet Kuijken),
    disc 3 crediting Piet Kuijken too), when no disc tag says otherwise (each folder's disc tag
    none or its own number, the disc totals none or N) and the album artists share a name or
    the folder's own name is that title. Two folders of one number, a gap, a folder not named
    as a disc, tracks of the folder's own, or discs tagged as different albums stay as before."""
    dirs = {Path(f).parent for f in files}
    if len(dirs) < 2 or any(d.parent != folder or not is_disc_dir(d) for d in dirs):
        return False
    if not all(k[0] == "tags" for k in keys.values()):
        return False
    metas = metas or {}
    numbers, by_dir = {}, {}
    for d in dirs:
        m = _LEAD_NUMBER.match(d.name)
        if not m:
            return False
        numbers[d] = int(m[1])
        by_dir[d] = [f for f in files if Path(f).parent == d]
    n = len(dirs)
    if sorted(numbers.values()) != list(range(1, n + 1)):
        return False
    who = _ascii_fold(_folder_artist(folder.name))
    titles, heads, artists, led = set(), {}, set(), False
    counted = True                      # (DSC-2d: every file's own disc tag gives its number and N)

    def bare(text, k):
        nonlocal led
        title = _ascii_fold(text)
        for lead in {who, *(_ascii_fold(x) for x in _credited_names(k[1]))} - {""}:
            if title.startswith(lead + " ") and len(title) > len(lead) + 1:
                title = title[len(lead) + 1:].strip()
                led = led or lead == who               # (the album tag names the folder's artist)
                break
        return title
    for d, fs in by_dir.items():
        ks = {keys[f] for f in fs}
        if len(ks) != 1:
            return False                                   # (a disc folder of two albums)
        k = next(iter(ks))
        title = bare(k[2], k)
        if not title:
            return False
        titles.add(title)
        # (DSC-2c: "Reculer pour mieux sauter: Le souffle du destin" - the set's title, this disc's
        # own subtitle after a colon)
        head, colon, _sub = str(k[2] or "").partition(":")
        if colon and _sub.strip():
            heads[title] = bare(head, k)
        if k[1]:
            artists.add(k[1])
        for f in fs:
            num, total = _disc_tag(metas.get(f) or ex.read_meta(f))
            if num not in ("", str(numbers[d])) or total not in ("", str(n)):
                return False                               # (a disc tag against the folder's number)
            counted = counted and num == str(numbers[d]) and total == str(n)
    if len(titles) != 1:
        # DSC-2c: discs tagged with the set's title, some with a disc subtitle of their own after a
        # colon ("Reculer pour mieux sauter" twice, "Reculer pour mieux sauter: Le souffle du
        # destin"): one title, when at least one disc carries it alone
        plain = {t for t in titles if t not in heads}
        if len(plain) != 1 or any(heads[t] not in plain for t in titles - plain):
            return False
        titles = plain
    if len(artists) <= 1:
        return True
    # (each disc's LEAD credited name the same - "Wieland Kuijken (...)" and "Wieland Kuijken (...),
    # Piet Kuijken (...)" - never a name only shared further on: Karajan's and Abbado's "Berliner
    # Philharmoniker"; or, the leads differing (each disc's performers), the folder named as the
    # album's title and the album tags themselves naming the folder's artist as the album's:
    # "Arvo Part - The Collection - 2021" with "Arvo Part - The Collection - CD2". Queen's and ABBA's
    # "Greatest Hits" in one folder stay apart)
    if len({_lead_name(a) for a in artists}) == 1:
        return True
    if not who or _folder_title(folder) != next(iter(titles)):
        return False
    if led:
        return True
    # DSC-2d (decided 2026-11-20): a classical rip's album artist written as each disc's composers
    # and then the performer ("Francesco Tristano, Frederic Chopin, ...; Alice Sara Ott" and "Johann
    # Sebastian Bach, John Field, ...; Alice Sara Ott" in "Alice Sara Ott - Echoes of Life - 2023"):
    # the leads differ, but every disc credits the folder's own artist, the folder is named as the
    # album's title, and every file's disc tag gives its own folder's number and the set's count N
    return counted and all(who in _credited_names(a) for a in artists)


# DSC-10: at most this many sibling folders are tried as one set, and at most this many whole-set
# or leading-run searches are made for one (each costs lookups)
SET_TRIAL_MAX_DISCS = 8
SET_TRIAL_MAX_SEARCHES = 3
# DSC-10: what an artist's folder may say besides the artist's name ("Band - Discography [FLAC]")
_ARTIST_FOLDER_WORDS = {"discography", "albums", "album", "collection", "studio", "complete", "works",
                        "the", "flac", "mp3", "lossless", "cd", "cds", "music", "and", "other", "others",
                        "live", "singles", "eps", "ep", "compilations", "box", "sets", "rips",
                        # (and in other languages, and a discography's other names)
                        "discografia", "discografie", "diskografie", "diskografia", "discographie",
                        "diskografi", "discographies", "remasters", "remastered", "anthology", "full",
                        "collections"}


def _artist_folder(folder: Path, artist: str) -> bool:
    """DSC-10: FOLDER is named as ARTIST's folder ("Billy Joel", "Billy Joel - Discography
    [FLAC]"): what it holds are the artist's albums, never one set's discs."""
    def fold(t):                                        # ("The Beatles" and "Beatles", "Motörhead" and "Motorhead")
        t = _title_fold(unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode())
        return t[4:] if t.startswith("the ") else t
    name = fold(re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", folder.name))
    who = fold(artist)
    if not who or not name.startswith(who):
        return False
    rest = [w for w in name[len(who):].split() if not re.fullmatch(r"(?:19|20)\d\d", w)]
    return all(w in _ARTIST_FOLDER_WORDS for w in rest)


def release_set_shape(folder: Path, dirs, files, keys, metas, found) -> str:
    """DSC-10: what FOLDER's sibling audio folders DIRS are to a set matched by its release:
    "discs" - the shape DSC-7 has without its "discs name the set" guard (disc folders "Disc 1
    - Title" ... numbered 1 to k, each once, no disc tag but each folder's own): a whole-set
    search may be tried; "numbered" - each folder's name begins with a number or a disc word
    ("01. Title", "CD3 Bonus"), each number once, in any order: only a release one of them is
    matched to may claim the others (its disc, not the folder's number, is each one's); "" -
    no set (an artist's folder, two artists, Various Artists, tracks in FOLDER itself, a folder
    of two albums or partly tagged, more than SET_TRIAL_MAX_DISCS folders); "titled" (DSC-22) -
    none of that by their names, but FOLDER is named as an album ("2013 - The Original Mono
    Recordings") holding 2 to SET_DISCID_MAX_DISCS album folders, whatever their names and album
    artists: only a release one of them is matched to for sure, whose title FOLDER's name names,
    may claim the others (_claim)."""
    if folder in found or not 2 <= len(dirs) <= SET_DISCID_MAX_DISCS:
        return ""
    if any(d.parent != folder or mc.version_layout(d.name) for d in dirs):
        return ""
    if len(dirs) > SET_TRIAL_MAX_DISCS:
        return _titled_set(folder, dirs, files, keys, found)
    if any(folder in d.parents and d not in dirs for d in found):
        return ""                                       # (audio deeper down: not one level of discs)
    if any(k[0] != "tags" or not k[1] for k in keys.values()):
        return ""
    artists = {k[1] for k in keys.values()}
    if len(artists) != 1 or next(iter(artists)) in ("various artists", "various", "va"):
        return _titled_set(folder, dirs, files, keys, found)
    artist = next(iter(artists))
    named_artist = _artist_folder(folder, artist)
    numbers = {}
    for d in dirs:
        fs = [f for f in files if Path(f).parent == d]
        if not fs or len({keys[f] for f in fs}) != 1:
            return ""                                   # (a folder of two albums)
        m = _LEAD_NUMBER.match(d.name)
        if not m:
            return _titled_set(folder, dirs, files, keys, found)
        numbers[d] = int(m[1])
    if len(set(numbers.values())) != len(dirs):
        return _titled_set(folder, dirs, files, keys, found)
    dated = bool(re.search(r"(?<!\d)(?:19|20)\d\d(?!\d)", folder.name))
    if named_artist and not (dated and sorted(numbers.values()) == list(range(1, len(dirs) + 1))
                             and all(log_toc_of(d) for d in dirs)):
        # (DSC-16: a folder named as its artist's with a year in its name - "Joy Division - 1977-1980 -
        # 1991 - FLAC" - whose folders are numbered 1 to k, each a ripped disc with its log, may still
        # be one set: only a release proven for one of them, whose title the folder's name names,
        # claims the others (Engine._claim, _disc_id_set); any other artist's folder: no set)
        return ""
    discs = all(is_disc_dir(d) for d in dirs) and sorted(numbers.values()) == list(range(1, len(dirs) + 1))
    if discs:
        for d in dirs:
            # (DSC-24, decision 62: not the numbers TagMender's own guess gave them - 0.9.40 numbered
            # "CD2 - Vol.1", "CD3 - Vol.2" as its inferred release's discs 1 and 2: no evidence, PRF-1)
            against = [f for f in files if Path(f).parent == d
                       and _disc_tag(metas.get(f) or {})[0] not in ("", str(numbers[d]))]
            if against and _files_own_ids(against):
                discs = False                           # (a disc tag against the folder's number)
    return "discs" if discs else "numbered"


# DSC-14: at most this many sibling folders are looked up as one set by their disc IDs (one
# disc-ID look-up each, the same each folder's own match makes)
SET_DISCID_MAX_DISCS = 40

_VARIOUS_NAMES = ("various artists", "various", "va", "")


def _titled_set(folder: Path, dirs, files, keys, found) -> str:
    """DSC-22: "titled" when FOLDER is named as an album ("2013 - The Original Mono Recordings": a
    year, " - ", a title - never an artist's folder by DSC-10's words) and holds no tracks of its
    own, its 2 to SET_DISCID_MAX_DISCS audio folders DIRS each one tagged album of its own folder
    at its root, by no Various Artists: a box of albums ripped each as its own album ("(1956) Miles
    Davis - 'Round About Midnight" ..), its folders' names numbering nothing. Nothing is joined
    here: only a release one of them is matched to for sure, whose title FOLDER's name names,
    claims the others, each fitting one of its discs (Engine._claim); "" otherwise."""
    if not _ALBUM_FOLDER_NAME.match(folder.name) or folder in found:
        return ""
    if not 2 <= len(dirs) <= SET_DISCID_MAX_DISCS or any(d.parent != folder or mc.version_layout(d.name)
                                                         for d in dirs):
        return ""
    if any(folder in d.parents and d not in dirs for d in found):
        return ""                                       # (audio deeper down: not one level of discs)
    if any(k[0] != "tags" or not k[1] for k in keys.values()):
        return ""
    artists = {k[1] for k in keys.values()}
    if artists & set(_VARIOUS_NAMES) or any(_artist_folder(folder, a) for a in artists):
        return ""
    for d in dirs:
        fs = [f for f in files if Path(f).parent == d]
        if not fs or len({keys[f] for f in fs}) != 1:
            return ""                                   # (a folder of two albums)
    return "titled"


def log_toc_of(d: Path) -> str:
    """DSC-14: the one table of contents the rip logs in folder d give (EAC, XLD), else "" (none,
    or two different discs' logs)."""
    tocs = list(ma.log_tocs(d).values())
    return tocs[0] if len(tocs) == 1 else ""


def _numbered_one_to_k(dirs) -> bool:
    """DSC-16: the folders' names begin with the numbers 1 to k, each once ("CD01", "1 - Title")."""
    nums = []
    for d in dirs:
        m = _LEAD_NUMBER.match(d.name)
        if not m:
            return False
        nums.append(int(m[1]))
    return sorted(nums) == list(range(1, len(nums) + 1))


def disc_id_set_shape(folder: Path, dirs, keys, found) -> str:
    """DSC-14: sibling folders DIRS of FOLDER that may be one set by their discs' IDs alone, past
    DSC-10's shape and its cap: "discids" when FOLDER has no tracks of its own, every audio folder
    below it is one of DIRS, a folder of it holding one album, 2 to SET_DISCID_MAX_DISCS of them,
    each with one rip log TOC, and FOLDER is not named as its one artist's folder; "" otherwise.
    Nothing is joined here: Engine._disc_id_set looks the disc IDs up and joins them only where
    one release (or several pressings of one set) holds every disc at its folder's place."""
    if folder in found or not 2 <= len(dirs) <= SET_DISCID_MAX_DISCS:
        return ""
    if any(d.parent != folder or mc.version_layout(d.name) for d in dirs):
        return ""
    if any(folder in d.parents and d not in dirs for d in found):
        return ""                                       # (audio deeper down: not one level of discs)
    if not all(log_toc_of(d) for d in dirs):
        return ""
    artists = {k[1] for k in keys.values()}
    if len(artists) == 1 and next(iter(artists)) and _artist_folder(folder, next(iter(artists))) and not (
            re.search(r"(?<!\d)(?:19|20)\d\d(?!\d)", folder.name) and _numbered_one_to_k(dirs)):
        # (an artist's folder of albums; DSC-16: one with a year in its name whose folders are
        # numbered 1 to k - "Joy Division - 2011 - Singles (1978-80)/CD01" .. "CD10" - may be a set)
        return ""
    return "discids"


def _own_title_is(name, title) -> bool:
    """DSC-14b: a folder's own title - its name after "Artist - ", brackets and standing years
    aside ("Madlib - Madlib Medicine Show-The Brick [2012] [FLAC]" -> "madlib medicine show the
    brick") - is the release's title (its years aside too); never a title merely inside it
    ("The Greatest Live Recordings" is no "Live Recordings")."""
    def bare(t):
        t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", str(t or "").replace("\u2013", "-"))
        return " ".join(w for w in _title_fold(t).split() if not re.fullmatch(r"(?:19|20)\d\d", w))
    want = bare(title)
    if not want:
        return False
    head, sep, rest = re.sub(r"^\s*(?:19|20)\d\d\s*[-.\u2013]\s*", "", str(name or "")).partition(" - ")
    return want in {bare(name), bare(rest) if sep else ""} - {""}


def _bare_title(title) -> str:
    """DSC-12a: a title without its edition or version words ("Alpha (Remastered)", "Alpha [2009
    Remaster]", "Alpha - Deluxe Edition" -> "alpha"), folded (match_core.strip_edition)."""
    t = mc.strip_edition(str(title or ""))
    t = re.sub(r"\s*[-\u2013:]\s*(?:deluxe|expanded|anniversary|remaster(?:ed)?|special|collector'?s)\b.*$", "", t,
               flags=re.I)
    return _title_fold(t) or _title_fold(title)


def _names_release(name, title, year="", label="", codes=(), discs=0) -> bool:
    """DSC-16: a folder's name names a release's title ("Joy Division - 1977-1980 - 1991 - FLAC"
    for "1977–1980"): the title's words, in order, within the name's. A title of years only
    ("1979–1981") names it only when the name also carries something of that release's own: its
    year of release ("1991" beside "1977-1980"), its label, or a catalogue number or barcode as
    whole tokens - never a CD count alone (discs is kept for the callers, unused): "Band -
    Discography 1979-1981 (3CD)" names no box called "1979–1981"."""
    t = _title_fold(str(title or "").replace("\u2013", "-"))
    folded = f" {_title_fold(name)} "
    if t and f" {t} " not in folded and words_of_name(name) != str(name or ""):
        folded = f" {_title_fold(words_of_name(name))} "          # (DSC-23: "TheCompleteColumbia...")
    if not t or f" {t} " not in folded:
        return False
    if not re.fullmatch(r"[\d\s]+", t):
        return True
    rest = folded.replace(f" {t} ", " ", 1)
    if year and re.search(rf"(?<!\d){re.escape(str(year)[:4])}(?!\d)", rest):
        return True
    if label and f" {_title_fold(label)} " in rest:
        return True
    # (a catalogue number or barcode only as whole tokens of the name, 4 letters or digits at least:
    # "CK 34987" in "... [CK 34987]", never "1991" inside a barcode; a CD count never confirms a
    # title of years by itself)
    tokens = re.findall(r"[a-z0-9]+", str(name or "").casefold())
    runs = {"".join(tokens[i:j]) for i in range(len(tokens)) for j in range(i + 1, min(len(tokens), i + 4) + 1)}
    for c in codes:
        code = re.sub(r"[^a-z0-9]", "", str(c or "").casefold())
        if len(code) >= 4 and code in runs:
            return True
    return False


def _left_out(profile, box: Path, dirs, path) -> bool:
    """Engine._box_part_left_out for a profile: a folder of the set your profile excludes, or
    one the rules' Ignore remembered."""
    parts = set(dirs) | {box / d.relative_to(box).parts[0] for d in dirs}
    if any(profile.excluded_path(d, named=[path] if path else ()) for d in parts):
        return True
    try:
        st = ex.State()
        try:
            return any(st.ignored_item(d) for d in parts)
        finally:
            st.db.close()
    except Exception:
        return True                                  # (the ignores cannot be read: no box)


# SET-1 (docs/PLAN_SETS_AND_SPEED.md): sets found by their content in the local release index
INDEX_SET_MAX_DISCS = 400          # (a folder of more discs than this is no one release's)
_INDEX_CONN = threading.local()


def _index_conn():
    """SET-1: this thread's connection to the local release index (release_index), or None when
    there is none (the index not built, another version, or switched off with
    TAGMENDER_NO_RELEASE_INDEX): then sets are found as before."""
    if os.environ.get("TAGMENDER_NO_RELEASE_INDEX"):
        return None
    if not hasattr(_INDEX_CONN, "conn") or (_INDEX_CONN.conn is None and time.time() - _INDEX_CONN.at > 60):
        _INDEX_CONN.at = time.time()                     # (none yet: looked for again after a minute)
        try:
            import release_index
            _INDEX_CONN.conn = release_index.open_index()
        except Exception:                                # noqa: BLE001 - no index: as before
            _INDEX_CONN.conn = None
    return _INDEX_CONN.conn


_LENGTHS: dict = {}


def _length_ms(f) -> int:
    """A file's length in ms from its header (0 when it cannot be read); remembered while the
    file is unchanged."""
    try:
        st = os.stat(f)
        key = (str(f), st.st_size, st.st_mtime_ns)
    except OSError:
        return 0
    if key in _LENGTHS:
        return _LENGTHS[key]
    if len(_LENGTHS) > 200_000:
        _LENGTHS.clear()
    _LENGTHS[key] = got = _read_length_ms(f)
    return got


def _read_length_ms(f) -> int:
    try:
        import mutagen
        m = mutagen.File(str(f))
        return int(round(float(m.info.length) * 1000)) if m is not None and m.info else 0
    except Exception:                                    # noqa: BLE001 - unreadable: unknown length
        return 0


def _track_order(f):
    meta = ex.read_meta(f)
    def num(k):
        v = str((meta.get(k) or [""])[0]).split("/")[0].strip()
        return int(v) if v.isdigit() else 0
    return (num("discnumber"), num("tracknumber"), ma._natural_key(Path(f).name))


_ORDERS: dict = {}
WARM_THREADS = 16                  # (SPD-18: a network share answers each file's read in a round trip)


def _order_of(f):
    """_track_order, remembered while the file is unchanged - its inode and change time too (a
    retag keeping the size and, with preserved timestamps, the modification time: review)."""
    try:
        st = os.stat(f)
        key = (str(f), st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)
    except OSError:
        return _track_order(f)
    if key in _ORDERS:
        return _ORDERS[key]
    if len(_ORDERS) > 200_000:
        _ORDERS.clear()
    _ORDERS[key] = got = _track_order(f)
    return got


def _warm(files, lengths=False) -> None:
    """SPD-18: the track order (and LENGTHS: the length) of FILES read WARM_THREADS at a time and
    remembered, so the set checks that follow (index_kid_sets, _whole_tree_exactly) read none of
    them one by one - an artist's folder of a hundred albums on a network share took minutes."""
    files = list(files)
    if len(files) < 8:
        return

    def one(f):
        try:
            _order_of(f)
            if lengths:
                _length_ms(f)
        except Exception:                                # noqa: BLE001 - read again, one by one, as before
            pass
    import contextvars
    from concurrent.futures import ThreadPoolExecutor
    here = contextvars.copy_context()                    # (the caller's: its remembered tags, as read_many)
    with ThreadPoolExecutor(WARM_THREADS, thread_name_prefix="tagmender-warm") as pool:
        list(pool.map(lambda f: here.copy().run(one, f), files))


def _discs_of(g):
    """SET-1: an album's discs in order, each (its folder, its files in track order): one per
    folder its files are in ("Big Fun/Disc 1", "Big Fun/Disc 2"), the folders in natural order."""
    by_dir = {}
    for f in g.files:
        by_dir.setdefault(Path(f).parent, []).append(f)
    return [(d, sorted(fs, key=_track_order)) for d, fs in sorted(by_dir.items(), key=lambda x: ma._natural_key(x[0].name))]


_DISC_NUMBER_DIR = re.compile(r"^\s*\d{1,3}\s*$")     # ("05": a box's disc folder by its number only)


def _disc_dirs_one_release(folder, files) -> list:
    """SET-1 (F2, 2026-12-07): FOLDER's disc sub-folders ("CD03", "Disc 2", "05") - each tagged as an
    album of its own, which the mixed-folder split would cut apart - that are by their lengths one
    release's discs in the local index, every one of them matched track for track (never aligned: a
    file too many or a track missing proves nothing here), every audio disc of that release there or a
    box with a few missing (SET-1's: N // 5, one at least, of N >= 3). Their folders (two at least),
    else []. Only the owner's own layout - a set folder holding its disc folders, by full content:
    never by titles alone (decision 16)."""
    conn = _index_conn()
    if conn is None:
        return []
    folder = Path(folder)
    by_dir = {}
    for f in files:
        by_dir.setdefault(Path(f).parent, []).append(f)
    dirs = sorted((d for d in by_dir if d.parent == folder and (is_disc_dir(d) or _DISC_NUMBER_DIR.match(d.name))),
                  key=lambda d: ma._natural_key(d.name))
    if not 2 <= len(dirs) <= INDEX_SET_MAX_DISCS:
        return []
    for d in dirs[:1] + dirs[-1:]:
        meta = ex.read_meta(sorted(by_dir[d], key=_track_order)[0])
        if any(a and _artist_folder(folder, a) for a in (_first(meta, "albumartist"), _first(meta, "artist"))):
            return []                                    # (an artist's folder: its albums, SET-1's own rules)
    lengths = [[_length_ms(f) for f in sorted(by_dir[d], key=_track_order)] for d in dirs]
    if any(not ls or any(x <= 0 for x in ls) for ls in lengths):
        return []
    import release_index
    try:
        hyps = release_index.releases_any_order(conn, lengths)
    except Exception:                                    # noqa: BLE001 - a broken index: as before
        return []
    for h in hyps[:1]:
        if len(dirs) >= 3 and h["matched"] == len(dirs) - 1:
            h = _placed_by_name(conn, h, dirs, lengths, [0] * len(dirs), least=2)     # (F4)
        n = len(h["audio_positions"])
        near = n >= 3 and len(h["missing"]) <= max(1, n // INDEX_SET_MISSING)
        if h["matched"] == len(dirs) and not h.get("aligned") and (h["covers"] or near):
            return dirs
    return []


_TIES: dict = {}
_KID_SETS: dict = {}
INDEX_PROBE_KIDS = 4               # (PRF-3: the sub-folders a folder's content is first probed by)


def _kid_discs(k: Path, strict=False, order=True):
    """SET-0 / SET-1: a sub-folder's discs - its own tracks, then its own sub-folders' (an album
    and its disc folders; music deeper is not looked at) - each (its folder, its audio files in
    track order). STRICT (PRF-3's probe, run on any folder a scan meets): None when music lies
    deeper or a sub-folder holding music is not named as a disc - a folder of albums (an
    artist's), not one album - so a library's root is never read by it. Only names are read."""
    def audio_of(d):
        try:
            with os.scandir(d) as it:
                ents = [e for e in it if not e.name.startswith(".")]
        except OSError:
            return [], []
        fs = [Path(e.path) for e in ents if e.is_file(follow_symlinks=False) and Path(e.name).suffix.lower() in ex.AUDIO_EXT]
        ds = [Path(e.path) for e in ents if e.is_dir(follow_symlinks=False)]
        return fs, ds
    key = _order_of if order else (lambda f: ma._natural_key(Path(f).name))   # (ORDER False: names only)
    own, subs = audio_of(k)
    out = [(k, sorted(own, key=key))] if own else []
    for d in sorted(subs, key=lambda x: ma._natural_key(x.name)):
        fs, deeper = audio_of(d)
        if strict and (any(audio_of(x)[0] for x in deeper) or (fs and not _disc_like(k, d.name))):
            return None                                  # (albums, not one album's discs)
        if fs:
            out.append((d, sorted(fs, key=key)))
    return out


def index_kid_sets(parent, kids=None) -> list:
    """SET-0 / SET-1 (content): the releases of the local index that hold the discs of two or more
    of PARENT's sub-folders (each an album, its own disc folders included), the discs matched in
    ANY order (release_index.releases_any_order: an assignment, not the folders' order) - every
    hypothesis "these folders are (part of) that release", best first: most discs matched first,
    so the explanation covering more of the tree comes before any of its sub-releases. Each
    {release, gid, title, artist, release_group_gid, audio (its audio positions), missing, covers,
    kids ({sub-folder: [positions]}), discs ({disc folder: position}), matched}. [] without an
    index, when music lies deeper than a sub-folder's own disc folders, or with more than
    INDEX_SET_MAX_DISCS discs. Remembered per folder while its listing is unchanged; only names
    and headers are read. KIDS: only those sub-folders (PRF-3's probe), never remembered."""
    conn = _index_conn()
    parent = Path(parent)
    if conn is None or not parent.is_dir():
        return []
    try:
        stamp = parent.stat().st_mtime_ns
        every = sorted((Path(e.path) for e in os.scandir(parent) if e.is_dir(follow_symlinks=False)
                        and not e.name.startswith(".")), key=lambda d: ma._natural_key(d.name))
    except OSError:
        return []
    key = (str(parent), stamp, len(every))
    if kids is None and key in _KID_SETS:
        return _KID_SETS[key]
    import release_index
    discs, owner, dirs = [], [], []
    looked = every if kids is None else [Path(x) for x in kids]
    # (SPD-18: every file's track order and length read at once first; past the disc cap, none)
    names = [_kid_discs(k, strict=kids is not None, order=False) for k in looked]
    if any(n is None for n in names):
        return []
    if sum(len(n) for n in names) > INDEX_SET_MAX_DISCS:
        looked = []                                      # (no one release's: nothing read, as before)
    else:
        _warm((f for n in names for _d, fs in n for f in fs), lengths=True)
    for k in looked:
        got = _kid_discs(k, strict=kids is not None)
        if got is None:
            return []
        for d, fs in got:
            dirs.append(d)
            owner.append(k)
            discs.append(fs)
        if len(discs) > INDEX_SET_MAX_DISCS:
            discs = []
            break
    out = []
    if len({o for o in owner}) >= 2 and len(discs) >= 2:
        try:
            lengths = [[_length_ms(f) for f in fs] for fs in discs]
            for h in release_index.releases_any_order(conn, lengths, loose=True):
                ks = {}
                for i, pos in h["mapping"].items():
                    ks.setdefault(owner[i], []).append(pos)
                if len(ks) < 2:
                    continue
                out.append(dict(h, audio=list(h["audio_positions"]), kids={k: sorted(v) for k, v in ks.items()},
                                discs={dirs[i]: pos for i, pos in h["mapping"].items()}))
        except Exception:                                # noqa: BLE001 - a broken index: no sets
            out = []
    if kids is None:
        if len(_KID_SETS) > 2000:
            _KID_SETS.clear()
        _KID_SETS[key] = out
    return out


def _tying(h, least=3) -> bool:
    """SET-0: a hypothesis ties its folders together - a release of three discs or more, every audio
    disc of it there, or most of them (more than half, two at least: a box with a disc missing,
    "1", "3" of three). A release of two discs ties nothing: a twofer holding two separate albums
    of an artist's folder is no set of theirs (two discs side by side are DSC-1's and DSC-12's).
    LEAST: the fewest discs of a release that ties (2: index_families' two-disc sets)."""
    n = len(h.get("audio") or ())
    return n >= least and (h["covers"] or 2 * len(set(h["discs"].values())) > n)


def _whole_tree_exactly(parent, h) -> bool:
    """SET-0 (index_families): hypothesis H is one release holding every disc of every music folder
    of PARENT, each disc track for track (nothing aligned), and every audio disc of that release is
    there - the whole tree is that release, exactly."""
    if not h.get("covers") or h.get("aligned"):
        return False
    every = []
    try:
        kids = [Path(e.path) for e in os.scandir(parent) if e.is_dir(follow_symlinks=False)
                and not e.name.startswith(".")]
    except OSError:
        return False
    for k in kids:
        every += [d for d, _fs in (_kid_discs(k) or ())]
    return bool(every) and set(h.get("discs") or ()) == set(every) and len(set(h["discs"].values())) == len(every)


def _plain_artist_folder(parent, h) -> bool:
    """SET-0 (wave D review W3): PARENT is plainly an artist's own folder - its whole name (words in
    brackets aside) is the artist, the release's (hypothesis H's) or its files' album artist, and the
    folder above it is not that artist's too ("Republika/Republika" is a box in its artist's folder).
    Its albums that a twofer or an "Original Album Collection" also holds are the albums they are:
    no whole-tree tie (_whole_tree_exactly) there."""
    def fold(t):
        t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", str(t or ""))
        t = _title_fold(unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode())
        return t[4:] if t.startswith("the ") else t
    name = fold(parent.name)
    if not name:
        return False
    who = {fold(h.get("artist"))}
    for k in list(h.get("kids") or ())[:2]:
        for _d, fs in (_kid_discs(Path(k)) or [])[:1]:
            for f in fs[:1]:
                try:
                    m = ex.read_meta(f)
                except Exception:                        # noqa: BLE001 - unreadable: no artist
                    continue
                who |= {fold(x) for x in (m.get("albumartist") or m.get("artist") or ())}
    who.discard("")
    if name not in who:
        return False
    up = parent.parent
    return up == parent or not any(_artist_folder(up, a) for a in [h.get("artist")] + sorted(who) if a)


def index_ties(parent, least=3, whole=False, loose=None) -> dict:
    """SET-0 (content): which music folders of PARENT one release of the local index holds together
    - {kid folder: {the other kid folders that release holds with it}} - from every disc's track
    lengths, in any order, whatever the folders' names (index_kid_sets; _tying: three discs or
    more, all or most of them there). {} without an index. WHOLE (the plan-wide check,
    index_families): a release that is the whole tree exactly (_whole_tree_exactly) ties its
    folders even when each is an album of its own in an artist's folder - an original-albums box
    is joined or kept in place whole, never moved apart."""
    parent = Path(parent)
    conn = _index_conn()
    try:                                                 # (remembered while PARENT's listing is unchanged)
        memo = (str(parent), parent.stat().st_mtime_ns, least, whole, id(conn))
    except OSError:
        memo = None
    if memo is not None and memo in _TIES:
        got, got_loose = _TIES[memo]
        if loose is not None:
            for k, v in got_loose.items():
                loose.setdefault(k, set()).update(v)
        return {k: set(v) for k, v in got.items()}
    mine_loose = {}
    ties = {}
    named_set = strong_box_name(parent.name) or bool(_ALBUM_FOLDER_NAME.match(parent.name))
    for h in index_kid_sets(parent):
        if not _tying(h, least):
            continue
        artist_folder = bool(h.get("artist")) and _artist_folder(parent, str(h["artist"]))
        if (artist_folder or not (named_set or _names_release(parent.name, str(h.get("title") or "")))) and \
                not (whole and _whole_tree_exactly(parent, h) and not _plain_artist_folder(parent, h)) and \
                _kids_standalone(conn, h):
            # (albums each a release of its own - an "Original Album Series" holds them too - in an
            # artist's folder or a folder not named as that set, an inbox: the albums they are. A
            # box's discs that are no release of their own stay tied wherever they are)
            for k in h["kids"]:                          # (LOOSE: such albums, for index_loose_ties)
                mine_loose.setdefault(k, set()).update(set(h["kids"]) - {k})
            continue
        held = set(h["kids"])
        for k in held:
            ties.setdefault(k, set()).update(held - {k})
    if memo is not None and conn is not None:
        if len(_TIES) > 2000:
            _TIES.clear()
        _TIES[memo] = ({k: set(v) for k, v in ties.items()}, {k: set(v) for k, v in mine_loose.items()})
    if loose is not None:
        for k, v in mine_loose.items():
            loose.setdefault(k, set()).update(v)
    return ties


_TIES: dict = {}


def index_families(parent) -> dict:
    """SET-0's plan-wide check (plan._sets_split): the music folders of PARENT one release of the
    local index holds together, as index_ties, a release of two discs included (both there, not
    two albums of their own side by side, unless that release is the whole tree exactly): never
    filed apart, whatever identified each."""
    return index_ties(parent, least=2, whole=True)


def index_loose_ties(parent) -> dict:
    """SET-0 (plan._sets_split): PARENT's music folders one release of the index holds together
    (most of its discs there, two at least) that index_families leaves free because each is an
    album of its own (an "Original Album Series" box's discs, or the originals themselves, in an
    inbox or an artist's folder): a partial box cannot be told from its originals - filed all
    together or each alone as the albums they are, never some filed and the rest left behind."""
    loose = {}
    index_ties(parent, least=2, whole=True, loose=loose)
    return loose


def index_named_sets(parent) -> list:
    """SET-0 (decision 39): the releases of the index that hold two or more of PARENT's folders (all or
    most of their discs there: _tying) when PARENT's name names the release's title - the folder is
    that release's, a box - each {"own": its folders, "fits": {another folder of PARENT: the missing
    audio disc positions it can be}}. A folder can be a missing disc when it is one disc whose track
    count is that disc's, one either way (a disc whose lengths drifted beyond the index's). A release
    with no disc missing fits nothing. No position is taken here: which folder holds which is
    named_ties' (a maximum matching, over the folders the caller allows). Never an artist's own folder
    ("Band J", "Band J - Live") by the release's credit or its folders' own album artists, unless its
    whole name is the release's title and not an artist's name ("Atheist – The Collection" holding
    three of that box's four discs). [] without an index."""
    parent = Path(parent)
    conn = _index_conn()
    out = []
    hyps = index_kid_sets(parent)
    if not hyps or conn is None:
        return out
    try:
        every = sorted((Path(e.path) for e in os.scandir(parent) if e.is_dir(follow_symlinks=False)
                        and not e.name.startswith(".")), key=lambda d: ma._natural_key(d.name))
    except OSError:
        return out
    import release_index
    for h in hyps:
        title = str(h.get("title") or "")
        if not _tying(h, 2) or not _names_release(parent.name, title):
            continue
        who = {str(h.get("artist") or "")}
        for k in list(h["kids"])[:3]:
            for _d, fs in (_kid_discs(Path(k)) or [])[:1]:
                for f in fs[:1]:
                    try:
                        m = ex.read_meta(f)
                    except Exception:                    # noqa: BLE001 - unreadable: no artist
                        continue
                    who |= {str(x) for x in (m.get("albumartist") or m.get("artist") or ()) if str(x).strip()}
        who.discard("")
        if any(_artist_folder(parent, a) for a in who) and \
                (_title_fold(parent.name) != _title_fold(title) or
                 any(_title_fold(title) == _title_fold(a) for a in who)):
            continue
        own = {Path(k) for k in h["kids"]}
        fits = {}
        missing = set(h.get("missing") or ())
        if missing:
            try:
                media = (release_index.release_info(conn, h["release"]) or {}).get("media") or ()
            except Exception:                            # noqa: BLE001 - a broken index: its folders only
                media = ()
            free = {m["position"]: int(m.get("track_count") or len(m.get("lengths_ms") or ()))
                    for m in media if m.get("is_audio") and m["position"] in missing}
            for k in every:
                if k in own:
                    continue
                discs = _kid_discs(k) or []
                if len(discs) != 1:
                    continue
                ps = {q for q, n in free.items() if abs(n - len(discs[0][1])) <= 1}
                if ps:
                    fits[k] = ps
        out.append({"own": own, "fits": fits})
    return out


def named_ties(sets, allowed=None) -> dict:
    """SET-0 (decision 39): {folder: (the folders it is held with, whether it is one of the release's
    own folders)} from index_named_sets' SETS: each release's own folders, and the folders that can be
    its missing discs ALLOWED(folder) admits (the plan: those no proof files), each on a different
    missing disc - a maximum matching (augmenting paths, folders in name order), never first come: a
    folder sorting earlier never takes the disc another one alone could be."""
    ties = {}
    for st in sets:
        cands = sorted((f for f in st["fits"] if allowed is None or allowed(f)), key=lambda d: ma._natural_key(d.name))
        owner = {}                                       # (position -> folder)

        def place(f, seen):
            for q in sorted(st["fits"][f]):
                if q in seen:
                    continue
                seen.add(q)
                if q not in owner or place(owner[q], seen):
                    owner[q] = f
                    return True
            return False
        for f in cands:
            place(f, set())
        held = set(st["own"]) | set(owner.values())
        for k in held:
            got = ties.setdefault(k, (set(), False))
            ties[k] = (got[0] | (held - {k}), got[1] or k in st["own"])
    return ties


def index_named_ties(parent, allowed=None) -> dict:
    """named_ties of PARENT's index_named_sets."""
    return named_ties(index_named_sets(parent), allowed)


def release_holds_folder(gid, folder) -> bool:
    """SET-0 (plan._sets_split): every disc of FOLDER (its own tracks, its disc folders) is a disc
    of release GID by its track lengths - track for track or aligned (a file too many, a track
    missing) - in the local index. False without an index or the release."""
    conn = _index_conn()
    if conn is None or not gid:
        return False
    try:
        key = (str(folder), Path(folder).stat().st_mtime_ns, str(gid))
    except OSError:
        return False
    if key not in _HOLDS:
        if len(_HOLDS) > 5000:
            _HOLDS.clear()
        _HOLDS[key] = _release_holds_folder(conn, gid, folder)
    return _HOLDS[key]


_HOLDS: dict = {}


def _release_holds_folder(conn, gid, folder) -> bool:
    import release_index
    try:
        rid = release_index.release_id_for_gid(conn, str(gid))
        info = release_index.release_info(conn, rid) if rid else None
    except Exception:                                    # noqa: BLE001 - a broken index: no tie
        return False
    media = [m["lengths_ms"] for m in (info or {}).get("media") or () if m.get("is_audio")]
    discs = _kid_discs(Path(folder)) or []
    if not media or not discs:
        return False
    for _d, fs in discs:
        lengths = [_length_ms(f) for f in fs]
        if not any(release_index._align_any(lengths, ref, release_index.DEFAULT_TOL_MS) for ref in media):
            return False
    return True


def _kids_standalone(conn, h) -> bool:
    """SET-0: every folder of hypothesis H is one disc whose lengths are by themselves a one-disc
    release of another release group (an album of its own that the set also holds)."""
    if conn is None:
        return False
    rg = h.get("release_group_gid")
    for k, positions in h["kids"].items():
        got = _kid_discs(Path(k), strict=False) or []
        if len(got) != 1 or len(positions) != 1:
            return False
        if not _disc_standalone(conn, [_length_ms(f) for f in got[0][1]], rg):
            return False
    return True


def kids_one_release(parent, kids) -> bool:
    """PRF-3 (content): PARENT's sub-folders KIDS may be one release's discs - a probe of a few of
    them (INDEX_PROBE_KIDS) finds two held together by one release (_tying's kind, or two of a
    release's discs at least), so PARENT is read as one piece and SET-1 sees every disc of it.
    Only with an index, and only for folders of albums and disc folders (no deeper music)."""
    if _index_conn() is None or not 2 <= len(kids) <= INDEX_SET_MAX_DISCS:
        return False
    parent = Path(parent)
    probe = sorted(kids, key=ma._natural_key)[:INDEX_PROBE_KIDS]
    return any(len(h["kids"]) >= 2 for h in index_kid_sets(parent, [parent / k for k in probe]))


def _disc_standalone(conn, lengths, rg=None) -> bool:
    """SET-1: a disc's track lengths are by themselves a one-disc release (an album of its own a
    twofer or a three-album set also holds - in the set's own release group or another: an album
    issued on one disc twice and on two). RG is not asked any more (2026-12-06)."""
    import release_index
    rels = {m["release"] for m in release_index.media_for_disc(conn, lengths, loose=True)}
    for k in range(0, len(rels), 900):
        chunk = sorted(rels)[k:k + 900]
        for (n,) in conn.execute("SELECT audio_medium_count FROM release WHERE id IN (%s)"
                                 % ",".join("?" * len(chunk)), chunk):
            if n == 1:
                return True
    return False


def _present_discs_agree(gid, discs, mapping, aligned=None, named=()) -> bool:
    """SET-1 / IDX-1 (F1, 2026-12-07): with whole discs of release GID missing, every disc there -
    DISCS, each its track lengths in ms; MAPPING {disc index: the release's position} - agrees with
    its medium within the release index's own tolerance, the one that matched it (release_index.
    _compare: a real rip's drift, an MP3's delay), not only within the matcher's few seconds; a length
    the index does not list compares with nothing. ALIGNED (releases_any_order's): a disc matched with
    a file too many is compared without that file; one matched with a track missing, a disc not
    mapped, or a medium not found, never agrees. NAMED (F4: discs placed by their folders' names,
    _placed_by_name, which compared their track count and running time) are not compared again.
    False without an index or the release."""
    conn = _index_conn()
    if conn is None or not gid or not discs or set(mapping) != set(range(len(discs))):
        return False
    import release_index
    try:
        rid = release_index.release_id_for_gid(conn, str(gid))
        info = release_index.release_info(conn, rid) if rid else None
    except Exception:                                    # noqa: BLE001 - a broken index: not proven
        return False
    media = {int(m["position"]): m["lengths_ms"] for m in (info or {}).get("media") or () if m.get("is_audio")}
    for i, lengths in enumerate(discs):
        ref, how = media.get(int(mapping[i])), (aligned or {}).get(i) or {}
        if not ref or "missing" in how:
            return False
        q = [int(x or 0) for x in lengths]
        if i in named:
            # (F4, R1: a disc placed by its folder's name compared again, track by track)
            if not _named_disc_agrees(q, ref):
                return False
            continue
        if "extra" in how and 0 <= int(how["extra"]) < len(q):
            del q[int(how["extra"])]
        ok, compared, _total, _worst = release_index._compare(q, ref, release_index.DEFAULT_TOL_MS)
        if not ok or not release_index._known_enough(compared, len(q)):
            return False
    return True


_NAME_DISC_NO = re.compile(r"^\s*(?:cd|disc|disk)\s*[-_.]?\s*(\d{1,3})\b", re.I)
NAMED_DISC_TOTAL = 0.05            # (F4: a disc placed by its folder's name - its running time within 5 %)


def _name_disc_no(d) -> int | None:
    """F4: the disc number a disc folder's own name gives ("Disc 7 - Title", "CD03", "Album (Disc 2)"),
    else None."""
    if d is None:
        return None
    d = Path(d)
    m = _NAME_DISC_NO.match(d.name)
    if m:
        return int(m.group(1))
    sib = sibling_disc(d)
    return int(sib[1]) if sib else None


def _named_disc_agrees(mine, ref) -> bool:
    """F4 (R1, wave C review): a disc placed by its folder's name agrees with the release's medium
    track by track - as many tracks, enough of them listed with a length (a medium listing none is
    never placed: its track count says nothing), every track within the index's own per-track
    tolerance but for a record's run-in and run-out - VINYL_EDGE_S longer - on the disc's first and
    last track and on one side's edge inside it (two tracks side by side: side A's last, side B's
    first), and, on a disc of four tracks or more, one track a tenth of itself off at most (a timing
    from another source, as release_index._compare allows); the sum of the tracks' differences within
_compare's own bound (a run-in forgiven on the edges); the running time within NAMED_DISC_TOTAL.
    Never the running time alone: another recording of as many tracks, its lengths permuted, has
    the same total."""
    import release_index
    if not ref or len(ref) != len(mine):
        return False
    known = [(k, q, r) for k, (q, r) in enumerate(zip(mine, ref)) if q > 0 and r > 0]
    if not release_index._known_enough(len(known), len(mine)):
        return False
    last, n = len(mine) - 1, len(mine)
    off = {}
    for k, q, r in known:
        # (each track within the index's tolerance for a disc of four tracks or more - 3 % of itself -
        # whatever the disc's count: a record's speed shortens or lengthens every track alike)
        tol = release_index._track_tol(release_index.DEFAULT_TOL_MS, r, max(n, 4))
        if abs(q - r) > tol:
            off[k] = (q, r, -tol <= q - r <= VINYL_EDGE_S * 1000 + tol)
    rest = {k: v for k, v in off.items() if not (k in (0, last) and v[2])}
    # (one side's edge inside the disc: two tracks side by side, each a run-in or run-out longer)
    pair = next(((k, k + 1) for k in sorted(rest) if k + 1 in rest and rest[k][2] and rest[k + 1][2]), None)
    for k in pair or ():
        rest.pop(k)
    if len(rest) > 1 or (rest and (n < 4 or any(abs(q - r) > r // 10 for q, r, _e in rest.values()))):
        return False
    # (wave D review W4: the whole disc within release_index._compare's own bound - the sum of every
    # track's difference, a record's run-in forgiven on its edges up to VINYL_EDGE_S: a disc a tenth
    # off on one track and a little off on the others is another recording, not this disc)
    forgiven = set(off) - set(rest)
    for k, q, r in known:
        tol = release_index._track_tol(release_index.DEFAULT_TOL_MS, r, max(n, 4))
        if k in (0, last) and -tol <= q - r <= VINYL_EDGE_S * 1000 + tol:
            forgiven.add(k)
    spent = sum((max(0, q - r - VINYL_EDGE_S * 1000) if q >= r else r - q) if k in forgiven else abs(q - r)
                for k, q, r in known)
    if spent > max(release_index.TOTAL_REL_TOL * sum(r for _k, _q, r in known),
                   release_index.DEFAULT_TOL_MS * len(known)):
        return False
    return abs(sum(q for _k, q, _r in known) - sum(r for _k, _q, r in known)) <= \
        NAMED_DISC_TOTAL * sum(r for _k, _q, r in known)


def _placed_by_name(conn, h, dirs, lengths, owner, least=1):
    """SET-1 / IDX-1 (F4, 2026-12-07): hit H (releases_any_order's) with a disc the index did not
    match only for its lengths' tolerance (a vinyl rip's run-in, drift) counted as present: a disc
    folder (DIRS[i]) of an album (OWNER[i]) whose other discs - LEAST at least - each matched the
    release's disc its folder's name numbers, its own name numbering a disc of the release no disc
    filled, agreeing with that disc track by track (_named_disc_agrees: the index's per-track
    tolerance, a record side's edges a run-in longer; a medium listing no lengths never). One
    such disc an album at most. A new hit ("named": those discs' indexes - never "aligned": the other
    discs, matched track for track, say which release), else H."""
    unmatched = [i for i in range(len(dirs)) if i not in h["mapping"]]
    if not unmatched or not h["missing"]:
        return h
    import release_index
    try:
        info = release_index.release_info(conn, h["release"])
    except Exception:                                    # noqa: BLE001 - a broken index: as found
        return h
    media = {int(m["position"]): m["lengths_ms"] for m in (info or {}).get("media") or () if m.get("is_audio")}
    free, placed = set(h["missing"]), {}
    for i in unmatched:
        n, gi = _name_disc_no(dirs[i]), owner[i]
        mates = [j for j in h["mapping"] if owner[j] == gi]
        if n is None or n not in free or len(mates) < least or any(o == gi for o in placed.values()) or \
                [j for j in unmatched if owner[j] == gi and j != i] or \
                any(_name_disc_no(dirs[j]) != int(h["mapping"][j]) for j in mates):
            continue
        ref, mine = media.get(n) or [], [int(x or 0) for x in lengths[i]]
        if not _named_disc_agrees(mine, ref):
            continue
        placed[i] = gi
        free.discard(n)
        h = dict(h, mapping=dict(sorted({**h["mapping"], i: n}.items())), matched=h["matched"] + 1)
    if not placed:
        return h
    missing = [p for p in h["audio_positions"] if p in free]
    return dict(h, missing=missing, covers=not missing, whole=not missing and h["matched"] == len(dirs),
                named=sorted(placed))


def _tags_say_other_product(parts, info, conn, gid, holders=()) -> bool:
    """SET-2 C (2026-12-08, decision 43; c0503: six discs whose disc IDs are on "DOUBLE HEADS" alone,
    every file tagged "1980–1981", 10 discs): a disc ID proves the CDs, not the product holding them -
    the members' own tags agreeing on more discs than the carrier GID has - every medium of it, a DVD
    or data disc too, as a tagger counts them -, or on one album title unlike its title (under 0.6, not
    within it) and unlike any Pseudo-Release among HOLDERS (the same discs under a translated title),
    make the carrier of your disc IDs no proof of the pressing. Without an index: INFO's title and
    audio disc count."""
    totals, albums = set(), set()
    for q in parts:
        for f in list(q.files)[:1]:
            try:
                m = ex.read_meta(f)
            except Exception:                            # noqa: BLE001 - unreadable: no evidence
                continue
            for k in ("totaldiscs", "disctotal"):
                v = str((m.get(k) or [""])[0]).strip()
                if v.isdigit():
                    totals.add(int(v))
            v = str((m.get("album") or [""])[0]).strip()
            if v:
                albums.add(v)
    n, titles = int(info.get("audio") or 0), [str(info.get("title") or "")]
    if conn is not None:
        try:
            row = conn.execute("SELECT title, medium_count FROM release WHERE gid = ?", (str(gid),)).fetchone()
            if row:
                titles, n = [str(row[0] or "")], max(int(row[1] or 0), n)
            for g in holders:
                r2 = conn.execute("SELECT title, status FROM release WHERE gid = ?", (str(g),)).fetchone()
                if r2 and str(r2[1] or "") == "Pseudo-Release":
                    titles.append(str(r2[0] or ""))
        except Exception:                                # noqa: BLE001 - a broken index: INFO's
            pass
    if len(totals) == 1 and n and next(iter(totals)) > n:
        return True
    titles = [t for t in titles if t]
    if len(albums) == 1 and titles:
        one = next(iter(albums))
        if not any(mc.title_sim(one, t) >= 0.6 or _title_fold(t) in _title_fold(one) or
                   _title_fold(one) in _title_fold(t) for t in titles):
            return True
    return False


def _part_tags_other_album(conn, h, discs, hyps=()) -> bool:
    """SET-2 (A1, 2026-12-08, c0639: five discs of AC/DC's "Bonfire", every file tagged so, taken as
    discs 8 and 21-24 of a 27-disc "The Complete Collection"): some discs of a box, by their lengths,
    whose files' own album tags - tags only, never a folder's name - give one title unlike the box's
    (title_sim under 0.6, not within it) are another album's: not taken, whatever the artist. Unless
    each disc's tag is its matched disc's own title (a box's discs tagged as their original albums), or
    a release holding the discs alike (HYPS: the same discs matched) is titled as the tags say - the
    album's entry in another language or wording (gate 2026-12-08: c0224, c0645)."""
    tags = []
    for _d, fs in discs:
        got = set()
        for f in fs[:3]:
            try:
                got |= {str(x).strip() for x in (ex.read_meta(f).get("album") or ()) if str(x).strip()}
            except Exception:                            # noqa: BLE001 - unreadable: no tag
                continue
        tags.append(got)
    if not all(tags) or any(len(t) != 1 for t in tags):
        return False
    album = {_title_fold(next(iter(t))) for t in tags}
    if len(album) != 1:
        return False
    one = next(iter(tags[0]))
    title = str(h.get("title") or "")
    if not title:
        return False
    for t in [title] + [str(x.get("title") or "") for x in hyps if x is not h and
                        set(x.get("mapping") or ()) == set(h.get("mapping") or ())]:
        if t and (mc.title_sim(one, t) >= 0.6 or _title_fold(t) in _title_fold(one) or _title_fold(one) in _title_fold(t)):
            return False
    import release_index
    try:
        media = {m["position"]: str(m.get("title") or "")
                 for m in (release_index.release_info(conn, h["release"]) or {}).get("media") or ()}
    except Exception:                                    # noqa: BLE001 - a broken index: no exception
        media = {}
    if media and all(_title_fold(media.get(h["mapping"].get(i), "")) == _title_fold(next(iter(t)))
                     for i, t in enumerate(tags)):
        return False                                     # (each disc tagged as its own disc's title)
    return True


def _box_part(conn, h, hyps, lengths) -> bool:
    """SET-2 (ARCHITECTURE_V2 3.6b): hit H (releases_any_order's, every disc given matched) is some
    discs of a release of more - one disc of a box alone, discs 2 and 4 of 5 - proven by content:
    every disc matched track for track (never aligned, never placed by its folder's name), no other
    release holding them but releases of H's own release group (HYPS: the closest written, a guess),
    and not every disc an album of its own (a one-disc release of its lengths, aligned too:
    _disc_standalone - one disc alone that is an album of its own is that album, more often than a
    box's disc; two albums of an artist side by side are no box's discs 1 and 2: c0344)."""
    if h.get("aligned") or h.get("named") or not h["missing"] or not h.get("release_group_gid"):
        return False
    if any(x is not h and x.get("release_group_gid") != h["release_group_gid"] for x in hyps):
        return False                                     # (a rival: another album holds these discs)
    return not all(_disc_standalone(conn, ls) for ls in lengths)


# TOC-4: the set shapes whose sibling folders are the parts of ONE copy (its discs): DSC-10 "discs" and
# "numbered", DSC-22 "titled", DSC-14 "discids", SET-1 "index". Never DSC-11's "albums": album folders
# whose names may be one release's ("Album [CD]" beside "Album [WEB]") are separate copies until a
# release proves them one.
ONE_COPY_SHAPES = ("discs", "numbered", "titled", "discids", "index")


def _copy_files(g) -> list:
    """TOC-4: every audio file of the copy G is a part of - its set's sibling disc folders'
    (Group.siblings, a shape of ONE_COPY_SHAPES), else its own."""
    if g.siblings and g.set_shape in ONE_COPY_SHAPES:
        return [f for s in g.siblings for f in s.files]
    return list(g.files)


def _disc_ids(discs, copy=()) -> list:
    """REL-2: the disc ID of each disc of DISCS [(folder, its files in order)] - its TOC rebuilt from a
    CD rip's exact lengths (match_albums.disc_tocs) - or None for a disc that is no CD rip, and
    for every disc of a copy that is none (TOC-4: match_albums.not_cd_rip, judged over DISCS and
    COPY - every file of the copy they are part of, _copy_files)."""
    out = []
    for _d, fs in discs:
        try:
            infos = [(Path(f), dict(ma.read_file(Path(f)), disc_eff=1)) for f in fs]
        except Exception:                                # noqa: BLE001 - unreadable: no TOC
            infos = None
        out.append(infos)
    if ma.copy_not_cd([x for infos in out if infos for x in infos], copy):
        return [None] * len(out)
    # (SET-3: a disc's own rip log first - the disc that was ripped, its gaps left out or not (TOC-6) -
    # then the TOC its files' lengths give)
    return [_log_disc_id(_log_folder(d, fs, len(discs) == 1), [i for _p, i in infos] if infos else None)
            or _toc_id(infos) for (d, fs), infos in zip(discs, out)]


def _log_folder(d, fs, alone) -> Path | None:
    """SET-3: the folder whose rip log is a disc's - its own disc folder D, else (ALONE: the album's one
    disc, its folder not told: IDX-1's _content_discs) the one folder its files FS are in."""
    if d is not None:
        return d
    dirs = {Path(f).parent for f in fs}
    return next(iter(dirs)) if alone and len(dirs) == 1 else None


def _fitting_log_toc(d, infos) -> str:
    """SET-3 / TOC-6: the TOC of the one rip log in disc folder D (its sub-folders too: "misc/") when it
    fits the disc's files (INFOS: match_albums.read_file's, in track order) - TOC-1's fit to the sector,
    TOC-6's gaps left out - else ""."""
    if d is None or not infos:
        return ""
    try:
        toc = log_toc_of(Path(d))
    except OSError:
        return ""
    return toc if toc and ma.toc_fits_disc(toc, [dict(i, disc_eff=1) for i in infos]) else ""


def _log_disc_id(d, infos):
    """SET-3: the disc ID of disc folder D's own rip log (_fitting_log_toc), or None."""
    toc = _fitting_log_toc(d, infos)
    return ma.mb_discid(toc) if toc else None


def _toc_id(infos):
    """The disc ID of one disc's rebuilt TOC (_disc_ids), or None."""
    try:
        toc = ma.disc_tocs(infos).get(1) if infos else None
    except Exception:                                    # noqa: BLE001 - unreadable: no TOC
        toc = None
    return ma.mb_discid(toc) if toc else None


def _disc_id_media(conn, discs, ids=None, more=None) -> list:
    """REL-2 (1b item 4a; review S3, c0370): for each disc of DISCS [(folder, its files in order)] the
    media {(release gid, position)} of the local release index carrying the disc ID of its TOC
    (IDS: _disc_ids's, read when not given); an empty set for a disc that is no CD rip (no TOC) or
    whose disc ID no medium carries. MORE (fourth review, 2026-12-11): for each disc, the media
    MusicBrainz itself puts its rip-log disc ID on that the index does not list yet (Engine.
    _log_disc_ids_online), weighed as the index's own."""
    out = [{(str(g), int(p)) for g, p in conn.execute(
        "SELECT r.gid, m.position FROM medium_discid d JOIN medium m ON m.id = d.medium "
        "JOIN release r ON r.id = m.release WHERE d.discid = ?", (did,))} if did else set()
        for did in (_disc_ids(discs) if ids is None else ids)]
    return [m | set((more or ())[i] if i < len(more or ()) else ()) for i, m in enumerate(out)]


def _mapped_pos(mapping, i) -> int:
    return int(mapping.get(i, mapping.get(str(i), -1))) if mapping else -1


def _lists_other_disc_ids(conn, gid, mapping, media, ids) -> bool:
    """TOC-3 / TIE-1 (review P4): release GID, holding the copy's discs as MAPPING {disc index:
    position}, lists disc IDs on a mapped medium, none the copy's (MEDIA: _disc_id_media's) - another
    disc, not an unknown one; only discs the copy has a disc ID of (IDS: _disc_ids's) count."""
    for i, did in enumerate(ids):
        p = _mapped_pos(mapping, i)
        if did and (str(gid), p) not in media[i] and conn.execute(
                "SELECT 1 FROM medium_discid d JOIN medium m ON m.id = d.medium JOIN release r "
                "ON r.id = m.release WHERE r.gid = ? AND m.position = ? LIMIT 1", (gid, p)).fetchone():
            return True
    return False


def _discs_log_ids(discs) -> list:
    """SET-3: the disc ID of each disc of DISCS [(folder, its files in order, ...)] its own rip log gives
    (_log_disc_id), else None - the files read only where the folder holds a log."""
    out = []
    for d, fs, *_rest in discs:
        try:
            has_log = bool(d is not None and log_toc_of(Path(d)))
            infos = [ma.read_file(Path(f)) for f in fs] if has_log else None
        except Exception:                                # noqa: BLE001 - unreadable: no disc ID
            infos = None
        out.append(_log_disc_id(d, infos) if infos else None)
    return out


# SET-3: a release of this many audio discs at most, holding your discs by their lengths, is refused
# when a disc's own disc ID is on a release of one disc (an album of its own) instead: two or three
# albums side by side are more often separate (as SET-1 judges them without a set's name)
SET_DISCID_OWN_MAX = 3


def _folder_names_set(where, title, artist="") -> bool:
    """SET-3 (third and fourth review, 2026-12-11): folder WHERE, holding discs, names release TITLE (by
    ARTIST) as theirs (_names_release) - never as its artist's folder (_artist_folder), and a self-titled
    release (its title its artist's name, or the artist part of "Artist - Album") only by the rest of the name:
    one "Miles Davis" in "Miles Davis - Great Sessions" is the artist, naming no 2-CD "Miles Davis";
    "Miles Davis - Miles Davis" names it."""
    if where is None or not title:
        return False
    where, title = Path(where), str(title)
    if artist and _artist_folder(where, str(artist)):
        return False
    t, name = _title_fold(title), where.name
    lead = re.match(r"^\s*(.+?)\s+-\s+.+$", name)
    if t and t in {_title_fold(artist), _title_fold(lead.group(1)) if lead else None}:
        name = f" {_title_fold(name)} ".replace(f" {t} ", " ", 1)
    return _names_release(name, title)


def _disc_ids_against(conn, h, media, ids, where=None) -> str:
    """SET-3 (owner, 2026-12-11): what your discs' own disc IDs (IDS: from their rip logs; MEDIA:
    _disc_id_media's) say against release H of the index holding them by their lengths (H "mapping"
    {disc index: position}). Only a disc whose ID the index finds on some medium - a disc proven a medium
    of other releases - speaks, when H's medium where it sits does not carry it: against H when that
    medium lists other disc IDs (TOC-3: another disc), or - H of SET_DISCID_OWN_MAX audio discs or fewer -
    when EVERY disc H holds is so proven a CD of a release of one audio disc (each album's own CD: Miles
    Davis - Great Sessions' "Vol. 1" and "Vol. 2" joined by their lengths as a 2-CD reissue of another
    label) and WHERE, the folder holding them, does not name H's title (third review, 2026-12-11: a
    deluxe whose CD 1 is the album's own CD - its CD 2 no single's - and the box of the single CDs named
    as its folder are those releases; nothing else of your copy speaks for H there, its lengths only).
    "" when nothing is against it (no disc ID, or one no medium carries: unknown, never against; a big
    box whose discs are its albums' CDs keeps them)."""
    gid, mapping = str(h["gid"]), h.get("mapping") or {}
    small = len(h.get("audio_positions") or ()) <= SET_DISCID_OWN_MAX
    own = {}
    for i, did in enumerate(ids):
        p = _mapped_pos(mapping, i)
        if not did or p < 0 or not media[i] or (gid, p) in media[i]:
            continue
        if conn.execute("SELECT 1 FROM medium_discid d JOIN medium m ON m.id = d.medium JOIN release r "
                        "ON r.id = m.release WHERE r.gid = ? AND m.position = ? LIMIT 1", (gid, p)).fetchone():
            return f"its disc {p} lists other disc IDs than your rip log's, which is on {sorted(media[i])[0][0]}"
        singles = sorted({g for g, _p in media[i] if g != gid and (conn.execute(
            "SELECT audio_medium_count FROM release WHERE gid = ?", (g,)).fetchone() or [0])[0] == 1}) if small else []
        if singles:
            own[i] = singles
    held = [i for i in range(len(ids)) if _mapped_pos(mapping, i) >= 0]
    if own and len(own) == len(held) and not _folder_names_set(where, h.get("title"), h.get("artist")):
        found = sorted({g for gs in own.values() for g in gs})
        return (f"every disc's rip log disc ID is on a release of one disc of its own ({', '.join(found[:3])}), "
                f"nothing of your folders naming it")
    return ""


def _holders_ranked(conn, discs, holders, ids=None, more=None) -> tuple:
    """REL-2 (1b item 4a; review S3, c0370): the pick among HOLDERS [(gid, {disc index: position})],
    the releases holding every disc of DISCS alike, the closest first: (gid, proven, carriers) - the one
    whose media carry the copy's disc ID of every disc there, when it is the only one (proven: the
    pressing, no guess); else among the carriers (several pressings of one TOC: c0463) or, none, all
    of them, the closest - but for a Pseudo-Release (a translation's entry of the same discs): the
    first Official release then, else the first that is no Pseudo-Release; proven False then.
    CARRIERS: the gids carrying the disc IDs. TOC-3 / TIE-1 (review P4, 2026-12-07): a holder (no
    Pseudo-Release) whose mapped media list no disc ID is unknown, not another disc - the only carrier
    is then no proof: the closest carrier, else the closest unknown, a guess; a holder listing other
    disc IDs there is excluded (_lists_other_disc_ids). IDS: _disc_ids(DISCS), read when not given. MORE:
    the media MusicBrainz puts the copy's rip-log disc IDs on (_disc_id_media; fourth review, 2026-12-11)."""
    if len(holders) < 2:
        return (holders[0][0] if holders else None), False, set()
    ids = _disc_ids(discs) if ids is None else ids
    media = _disc_id_media(conn, discs, ids, more)
    carriers = [(gid, mapping) for gid, mapping in holders
                if mapping and all((str(gid), _mapped_pos(mapping, i)) in media[i] for i in range(len(discs)))]
    status = {}
    for gid, _m in holders:
        row = conn.execute("SELECT status FROM release WHERE gid = ?", (gid,)).fetchone()
        status[gid] = str((row or [""])[0] or "")

    cgids = {g for g, _m in carriers}
    # (a non-carrier is excluded when one of its mapped media lists disc IDs, none the copy's; else unknown)
    unknown = [(gid, mapping) for gid, mapping in holders if gid not in cgids and
               not _lists_other_disc_ids(conn, gid, mapping, media, ids)]
    if len(carriers) == 1 and not [g for g, _m in unknown if status[g] != "Pseudo-Release"]:
        return carriers[0][0], True, cgids
    if carriers:
        # (the carriers first - your disc IDs are on them -, then those listing none, each by closeness)
        holders = carriers + [(g, m) for g, m in holders if g in {u for u, _m in unknown}]
    if status[holders[0][0]] == "Pseudo-Release":
        return next((g for g, _m in holders if status[g] == "Official"),
                    next((g for g, _m in holders if status[g] != "Pseudo-Release"), holders[0][0])), False, \
            {g for g, _m in carriers}
    return holders[0][0], False, {g for g, _m in carriers}


def _folder_code_pick(conn, album, holders, guess, carriers=(), against=()) -> dict | None:
    """IDX-1 / REL-2 (owner, 2026-12-08, decision 48): among HOLDERS (gids holding the discs alike, the
    closest first) the one your folder's own code points to - ALBUM read_album's "folder_barcodes"
    (BAR-14 / BAR-19) and "catnos_folder_own" (the folder's name, as before TagMender's job: REP-1).
    A barcode on one of them alone: {"gid", "rank": 2, "code", "pick"} (proven, as PRF-1's barcode);
    else a catalogue number on one alone: rank 1 (REL-2's catalogue tier); a code on several: the tie
    narrowed to those, {"gid": GUESS when among them else the closest, "rank": 0, "gids"}, no
    promotion; on none: None. Counted over every holder listing the code; never against stronger
    evidence (review 2026-12-09) - the one carrying it is then not picked and nothing changes: the
    folder's barcode is not read when it is not your copy's own barcode (decide.copy_barcode: your own
    tags' another; another tagger's barcode is never your copy's - TAG-2); a holder listing a barcode
    other than your copy's own (unknown is fine, different never), one your disc IDs are not on where
    they are on some of them (CARRIERS), or one listing other disc IDs than your copy's on its media
    (AGAINST: _lists_other_disc_ids) is never picked."""
    import decide
    mine = mc.barcode_key(decide.copy_barcode(album))
    own_bc = {mc.barcode_key(b) for b in album.get("folder_barcodes") or ()} - {""}
    own_tags = set() if mc.tag_values_by_tagger(album) else \
        {mc.barcode_key(b) for b in album.get("tag_barcodes") or ()} - {""}
    if not mine and (own_bc or own_tags):
        return None                                      # (your own barcodes disagree: your copy's unknown)
    if mine not in own_bc:
        own_bc = set()                                   # (your own tags' another barcode, or several)
    catnos = sorted(album.get("catnos_folder_own") or ())
    if not (own_bc or catnos):
        return None
    cands, facts, pseudo, ok = [], {}, set(), set()
    for gid in holders:
        row = conn.execute("SELECT id, barcode, status FROM release WHERE gid = ?", (str(gid),)).fetchone()
        if not row:
            continue
        bc = mc.barcode_key(row[1])
        listed = [str(r[0]) for r in conn.execute("SELECT DISTINCT catno FROM release_label WHERE release = ?",
                                                  (row[0],)) if r[0]]
        facts[gid] = {"source": "mb", "id": str(gid), "catnos": sorted(listed), "barcodes": [str(row[1])] if bc else []}
        if str(row[2] or "") == "Pseudo-Release":
            pseudo.add(gid)
        if not ((mine and bc and bc != mine) or (carriers and gid not in carriers) or gid in against):
            ok.add(gid)
        cands.append(gid)
    narrowed = None
    for rank, carries in ((2, lambda x: mc.barcode_key((facts[x]["barcodes"] or [""])[0]) in own_bc),
                          (1, lambda x: mc.catnos_agree(catnos, facts[x]["catnos"]))):
        if (rank == 2 and not own_bc) or (rank == 1 and not catnos):
            continue
        on = [x for x in cands if carries(x)]
        if len(on) == 1:
            return {"gid": on[0], "rank": rank, "code": "barcode" if rank == 2 else "catalogue number",
                    "pick": facts[on[0]]} if on[0] in ok else None
        if on:
            cands = narrowed = on
    fit = [x for x in narrowed or () if x in ok]
    if fit:
        # (the closest of those - an Official release over a Pseudo-Release, as _holders_ranked's)
        return {"gid": guess if guess in fit else next((x for x in fit if x not in pseudo), fit[0]),
                "rank": 0, "gids": fit}
    return None


def _proven_over_named(prop, files, named, gid, by="your copy's disc IDs prove") -> None:
    """TAG-3 (review P5, 2026-12-07): an index pick your copy's disc IDs prove (_holders_ranked) over the
    MusicBrainz release your FILES name (NAMED, their IDs): its release ID replaces theirs whatever
    the score (release_proven_over: the plan writes at the replace threshold) - never the old ID left
    beside the new release's tags; the files' Discogs release ID named with it when they carry one."""
    if not named or str(gid).lower() in named:
        return
    import tagio
    dg = set()
    for f in files:
        try:
            dg |= {str(x).strip() for x in tagio.read(str(f)).get("discogs_release_id") or () if str(x).strip()}
        except Exception:                                # noqa: BLE001 - unreadable: none
            continue
    clash = {"musicbrainz_albumid": sorted(named)}
    if dg:
        clash["discogs_release_id"] = sorted(dg)
    prop.release_proven_over = sorted(clash)
    names = " and ".join(planmod.RELEASE_ID_WORDS[f] for f in sorted(clash))
    ids = "; ".join(", ".join(clash[k]) for k in sorted(clash))
    prop.notes = list(prop.notes or []) + [
        f"your files' {names} names another pressing ({ids}); {by} MusicBrainz release "
        f"{gid}, so this release's tags replace that pressing's (TAG-3)"]


def _unproven_exact() -> bool:
    """The test hook TAGMENDER_TESTS_UNPROVEN_EXACT (decide.decide's unproven_exact): fixtures written
    before PRF-1, testing other rules on a pick, have an unproven pick written as exact."""
    return bool(os.environ.get("TAGMENDER_TESTS_UNPROVEN_EXACT"))


def _unproven_words(carriers) -> str:
    """Why a pick among pressings alike is a guess (_holders_ranked's CARRIERS)."""
    if len(carriers or ()) == 1:
        return (f"your copy's disc ID is on {next(iter(carriers))} only, but another lists no disc ID there "
                "(unknown, not another disc: TOC-3)")
    if carriers:
        return "your copy's disc ID is on several of them"
    return "nothing of your copy names one"


def _named_kept_words(gid, alts=(), carriers=()) -> str:
    """SET-1 / IDX-1 (TAG-2; third and fourth review, 2026-12-11): the note of a release your files' own release
    ID names, which the index found holding their discs by their lengths, kept (no disc ID proving it, and none
    against it) - CARRIERS: the pressings alike your copy's disc ID is on (_holders_ranked), GID listing none
    there (TOC-3: unknown, not another disc)."""
    others = [x for x in alts or () if x != gid]
    held = (f"{len(others) + 1} pressings hold these discs alike - the others: {', '.join(others[:5])}" if others
            else "the only release their lengths fit")
    on = sorted(x for x in carriers or () if x != gid)
    why = (f"your copy's disc ID is on {', '.join(on[:3])}, but {gid} lists no disc ID there (unknown, not another "
           f"disc: TOC-3), so it proves neither" if on else "no disc ID of your copy proving another")
    return (f"your files' release ID names MusicBrainz release {gid}, which holds these discs by their track "
            f"lengths ({held}): kept as your files name it, {why} - its pressing inferred (TAG-2)")


def _online_disc_id_words(gid) -> str:
    """REL-2 / IDX-1 / SET-1 (fourth review, 2026-12-11): the note of a pick whose media carry your rip log's
    disc ID by MusicBrainz's own answer, the local release index not listing it yet."""
    return (f"your rip log's disc ID, which the release index does not list yet, is on MusicBrainz release {gid} "
            f"(asked of MusicBrainz now: REL-2)")


def _named_guess_words(gid, others=()) -> str:
    """SET-1 / IDX-1 (TAG-2; third review, 2026-12-11): the note of the closest of several pressings alike that
    your files' own release ID names - kept, written as a guess (another tagger's ID is a lead, never proof)."""
    others = [x for x in others or () if x != gid]
    return (f"{len(others) + 1} pressings hold these discs alike and your files' release ID names MusicBrainz "
            f"release {gid}, the closest: kept as your files name it, a guess - another tagger's ID is no proof "
            f"of the pressing (TAG-2); the others: {', '.join(others[:5])}")


def _few_missing(n, missing) -> bool:
    """F1 (R2, wave C review; decision 23): a box with a few discs missing - up to a fifth of its N
    discs, N five at least (one of 3 or 4 missing is a third or a quarter: a partial box)."""
    return n >= INDEX_SET_MISSING and 0 < len(missing) <= n // INDEX_SET_MISSING


def _set_present_agree(info) -> bool:
    """SET-1 (F1): _present_discs_agree for a set's Group.index_set INFO (its "present" discs) - only
    for a box with a few discs missing (N // 5, one at least, of N >= 3): a partial box (discs 1 and 2
    of 5) is confirmed by every length agreeing only (gate review, c0344: two albums of an artist's
    folder taken for a "Greatest Hits" box's first two discs)."""
    present, n = info.get("present") or (), int(info.get("audio") or 0)
    if not _few_missing(n, info.get("missing") or ()):
        return False
    return bool(present) and _present_discs_agree(
        info.get("gid"), [ls for ls, _p, _a in present], {i: p for i, (_ls, p, _a) in enumerate(present)},
        {i: a for i, (_ls, _p, a) in enumerate(present) if a and not a.get("named")},
        {i for i, (_ls, _p, a) in enumerate(present) if a and a.get("named")})


def _set_said(members, h) -> bool:
    """SET-1: the folders of MEMBERS say they are one release's discs, whatever the index says of
    each: every one of them a disc folder by its name ("Disc 2 - Title", "CD3", "1" and "2"), or
    their files tagged with one album title, the release's (H's), each folder its own disc number.
    (Disc folders numbered otherwise than H places them never get here: _numbered_against.)"""
    folders = []
    for g in members:
        dirs = {Path(f).parent for f in g.files}
        folders.append(next(iter(dirs)) if len(dirs) == 1 else Path(g.folder))
    if len(folders) >= 2 and all(is_disc_dir(d) or _DISC_TITLED.match(d.name) for d in folders):
        return True
    titles, numbers = set(), []
    for g in members:
        mine = set()
        for f in list(g.files)[:3]:
            meta = ex.read_meta(f)
            titles.add(_title_fold(_first(meta, "album")))
            mine.add(str(_first(meta, "discnumber") or "").split("/")[0].strip())
        numbers.append(mine)
    titles.discard("")
    # (one album title, and each folder its own disc number of it: "1 of 6" ... "6 of 6" - never
    # albums of one title each disc 1, as a tagger tags the albums a set also holds. F3, 2026-12-07:
    # or no folder numbered at all, when the index found every disc of the release there track for
    # track - one title, the release's, over its whole content)
    whole = bool(h.get("covers")) and not h.get("aligned") and all(m == {""} for m in numbers)
    if len(titles) != 1 or (not whole and (
            any(len(m) != 1 or not next(iter(m)).isdigit() for m in numbers) or
            len({next(iter(m)) for m in numbers}) != len(numbers))):
        return False
    want = _title_fold(str(h.get("title") or ""))
    return bool(want) and mc.title_sim(next(iter(titles)), want) >= 0.85


_DISC_TITLED = re.compile(r"^\s*(?:cd|disc|disk)\s*[-_.]?\s*\d{1,3}\b", re.I)    # ("Disc 1 - Title", "CD 2 Live")


def _numbered_against(discs, h) -> str:
    """SET-0 / DSC-24 (second review, 2026-12-11): a disc folder of DISCS [(folder, files, ..)] that
    release H holds (H "mapping" {disc index: position}) numbered by its name as a later disc than H's
    place for it - counted among H's audio discs, so a DVD before them moves nothing ("CD2 - Vol.1"
    and "CD3 - Vol.2" taken as discs 1 and 2 of a 2-CD release, their "CD1" beside them: Miles Davis -
    Great Sessions). The folders' numbers are their set's, which has discs before them H does not hold
    there: H is not that set - why, else "". A later place is no contradiction: a box holding the set
    ("Middle/Disc 1", "/Disc 2" as a box's discs 2 and 3: an album inside it, SET-1, SET-2). Nor is the
    medium's own position (third review, 2026-12-11): TagMender writes DISCNUMBER = the position (MED-17)
    and names "Disc NN" from it - a 1 DVD + 2 CD release's CDs in "Disc 02", "Disc 03"."""
    audio = sorted(int(p) for p in h.get("audio_positions") or ())
    for i, pos in (h.get("mapping") or {}).items():
        d = discs[int(i)][0]
        if d is None or not (is_disc_dir(Path(d)) or _DISC_TITLED.match(Path(d).name)):
            continue
        m = _LEAD_NUMBER.match(Path(d).name)
        want = audio.index(int(pos)) + 1 if int(pos) in audio else int(pos)
        if m and int(m[1]) > want and int(m[1]) != int(pos):
            return f"its folder '{Path(d).name}' is numbered as disc {int(m[1])}, the release's disc {want} there"
    return ""


def _scans_name_set(folder, limit=400) -> bool:
    """DSC-24: a scan or document below FOLDER is named after it - "Great_Sessions_cd_01_cover.jpg" in
    "Great Sessions" - the set's own name a second time, beside its folder's (at most LIMIT files read)."""
    want = _title_fold(re.sub(r"^\s*(?:19|20)\d\d\s*[-.\u2013]\s*", "", Path(folder).name))
    if len(want) < 6:
        return False
    seen = 0
    for _root, _dirs, names in os.walk(folder):
        for n in names:
            seen += 1
            if seen > limit:
                return False
            if Path(n).suffix.lower() in ma.IMAGE_EXT | {".pdf"} and \
                    f" {want} " in f" {_title_fold(Path(n).stem.replace('_', ' '))} ":
                return True
    return False


def _disc_set_named(folder, parts) -> bool:
    """DSC-24 (owner, 2026-12-11): FOLDER is one set named by its own name ("Miles Davis/Great Sessions"):
    each of PARTS one disc folder of it, named as a disc ("CD1 - Birth Of The Cool", "Disc 2", "CD3 -
    Vol.2"), numbered 1 to k, each once, right below FOLDER; FOLDER's own name a title (words, not a
    disc's or a year's name). Its artist's folder is ruled out by the caller (Engine._named_artist)."""
    folder, dirs = Path(folder), []
    for q in parts:
        ds = {Path(f).parent for f in q.files}
        if len(ds) != 1:
            return False
        dirs.append(next(iter(ds)))
    if len(dirs) < 2 or len(set(dirs)) != len(dirs) or any(d.parent != folder for d in dirs):
        return False
    if not all(_DISC_TITLED.match(d.name) or is_disc_dir(d) for d in dirs):
        return False
    nums = sorted(int(m[1]) for m in (_LEAD_NUMBER.match(d.name) for d in dirs) if m)
    if nums != list(range(1, len(dirs) + 1)):
        return False
    name = _title_fold(re.sub(r"^\s*(?:19|20)\d\d\s*[-.–]\s*", "", folder.name))
    return bool(re.search(r"[^\W\d_]{3}", name)) and not DISC_DIR.match(folder.name)


# (SET-1: the sets by names - DSC-10's "discs", "numbered", DSC-22's "titled", DSC-14's "discids" -
# that the index's answer replaces when it finds one release in their folders: content over names)
INDEX_SET_OVER = ("discs", "numbered", "titled", "discids")
INDEX_SET_MISSING = 5              # (SET-1: a release of N discs is joined with N // 5 missing, one at least)


def _index_set_groups(eng, groups, found, path) -> list:
    """SET-1: albums in sibling folders of one parent - whatever the folders' names, each album
    one disc or several ("TheCompleteColumbiaAlbumCollection": 52 albums, 18 of them on two
    discs, 70 discs) - whose discs, by their track counts and lengths, in ANY order (an
    assignment: release_index.releases_any_order), are every audio disc of one release in the
    local release index, or all but a few (a box with a disc missing, INDEX_SET_MISSING): that
    release's set (Group.siblings, set_shape "index"), Engine._index_set joining them as one album
    of it. The explanation covering the most discs wins; a smaller release holding some of its
    folders only (one box disc's own original album, a two-disc work inside a 55-disc box) is
    never taken instead. Other albums of the parent no such release holds (a bonus folder) stay
    their own. Never in an artist's folder (by the files' tags or the release's own artist): the
    albums there are the artist's albums, which a set may also hold. A release of two or three
    discs each of which is an album of its own elsewhere is joined only in a folder named as a set
    (a box, "YYYY - Title", the release's title): two or three albums side by side are more often
    separate. A set DSC-10, DSC-14 or DSC-22 formed by the folders' names (INDEX_SET_OVER) is
    replaced when the index finds one: content over names. Only where all the music below the
    parent is theirs and an index is there. No request: the lengths are read from the files' headers."""
    conn = _index_conn()
    if conn is None:
        return groups
    import release_index
    by_parent = {}
    for g in groups:
        if g.box or (g.set_shape and g.set_shape not in INDEX_SET_OVER):
            continue
        top = Path(g.folder)
        dirs = {Path(f).parent for f in g.files}
        if len(dirs) == 1 and next(iter(dirs)).parent == top:
            top = next(iter(dirs))                       # (one disc folder's album, its folder the parent's)
        parent = top.parent
        if parent == top or not (parent == path or path in parent.parents):
            continue
        by_parent.setdefault(parent, []).append(g)
    for parent, members in by_parent.items():
        if len(members) < 2 or parent in found:
            continue                                     # (music in the parent itself: no set of folders)
        if any(g.siblings and g.set_folder not in (None, parent) for g in members):
            continue                                     # (a set another rule formed elsewhere)
        files = {f for g in members for f in g.files}
        below = {f for d, fs in found.items() if parent in d.parents for f in fs}
        tops = {frozenset(Path(f).parent for f in g.files) if Path(g.folder) == parent else frozenset([g.folder])
                for g in members}
        if files != below or len(tops) != len(members):
            continue
        members = sorted(members, key=lambda g: (_lead_key(Path(g.folder).name), ma._natural_key(Path(g.folder).name)))
        discs = [(d, fs, gi) for gi, g in enumerate(members) for d, fs in _discs_of(g)]
        if not 2 <= len(discs) <= INDEX_SET_MAX_DISCS:
            continue
        lengths = [[_length_ms(f) for f in fs] for _d, fs, _g in discs]
        try:
            hyps = release_index.releases_any_order(conn, lengths, loose=True)
        except Exception as exc:                         # noqa: BLE001 - a broken index: as before
            eng._logger().info("%s: the release index could not be read: %s", parent, exc)
            continue
        tag_artists = {_first(ex.read_meta(g.files[0]), "albumartist") or _first(ex.read_meta(g.files[0]), "artist")
                       for g in members if g.files}
        # (an artist's folder holds its albums: a release of them joined there only when the
        # folders are named as its discs, or the files are tagged as it, or none of its discs is
        # an album of its own - _set_said)
        artist_dir = any(a and _artist_folder(parent, a) for a in tag_artists)
        pick, bigger, ids, media = None, [], None, []
        for h in hyps:
            # (F4: a disc of an album whose other discs matched, unmatched only by its lengths'
            # tolerance, placed by its folder's name - "Disc 9" the release's disc 9)
            h = _placed_by_name(conn, h, [d for d, _fs, _g in discs], lengths, [gi for _d, _fs, gi in discs])
            mine = {discs[i][2] for i in h["mapping"]}
            if len(mine) < 2:
                continue
            if any(mine < b for b in bigger):
                continue                                 # (a release inside a bigger one's folders)
            if ids is None:
                ids = _discs_log_ids(discs)              # (SET-3: read once, only where a disc has its log)
                media = _disc_id_media(conn, None, ids) if any(ids) else []
            against = _disc_ids_against(conn, h, media, ids, parent) if any(ids) else ""
            off = _numbered_against(discs, h)
            if off:
                eng._logger().info("%s: %d of its folders' discs fit '%s' (%s) by their lengths, but %s: not joined "
                             "(SET-0)", parent, len(h["mapping"]), h.get("title"), h["gid"], off)
                continue
            if against:
                eng._logger().info("%s: %d of its folders' discs fit '%s' (%s) by their lengths, but %s: not joined "
                             "(SET-3)", parent, len(h["mapping"]), h.get("title"), h["gid"], against)
                continue
            bigger.append(mine)
            n = len(h["audio_positions"])
            whole_albums = all(i in h["mapping"] for i, (_d, _fs, gi) in enumerate(discs) if gi in mine)
            near = n >= 3 and len(h["missing"]) <= max(1, n // INDEX_SET_MISSING)
            partial = whole_albums and not (h["covers"] or near) and n >= 3
            if partial:
                # (a partial box - discs 2 and 4 of 5: the box's, however many are missing, when no
                # disc of them is an album of its own; the owner's requirement, 2026-12-06)
                near = not any(_disc_standalone(conn, lengths[i]) for i in h["mapping"])
            if not whole_albums or not (h["covers"] or near):
                continue
            if partial:
                # (A1 here too - second review, 2026-12-08: some discs of a box in folders of their own
                # whose files are tagged as another album are not that box's)
                idx = sorted(h["mapping"])
                sub = dict(h, mapping={j: h["mapping"][i] for j, i in enumerate(idx)})
                alike = [dict(x, mapping={j: x["mapping"][i] for j, i in enumerate(idx)}) for x in hyps
                         if x is not h and set(x["mapping"]) == set(idx)]
                if _part_tags_other_album(conn, sub, [(discs[i][0], discs[i][1]) for i in idx], [sub] + alike):
                    eng._logger().info("%s: %d of its folders' discs are discs of '%s' (%s) but their files are tagged "
                                 "as another album: not joined (SET-1, A1)", parent, len(idx), h.get("title"),
                                 h["gid"])
                    continue
            in_artist = artist_dir or bool(h.get("artist") and _artist_folder(parent, h["artist"]))
            # (a self-titled release names its artist's folder too: the artist's folder holds the albums)
            named = strong_box_name(parent.name) or bool(_ALBUM_FOLDER_NAME.match(parent.name)) or \
                (_names_release(parent.name, h.get("title") or "") and not in_artist)
            said = _set_said([members[gi] for gi in mine], h)
            if not (named or said):
                alone = [_disc_standalone(conn, lengths[i], h.get("release_group_gid")) for i in h["mapping"]]
                if in_artist and any(alone):
                    break                                # (the artist's folder: its albums, which a set also holds)
                if n <= 3 and all(alone):
                    break                                # (two or three albums of their own, side by side)
            pick = (h, sorted(mine))
            break
        if pick is None:
            best = hyps[0] if hyps else None
            if best and len({discs[i][2] for i in best["mapping"]}) >= 2:
                eng._logger().info("%s: %d of its %d discs are in '%s' (%s) in the release index, %d of its discs missing: "
                             "not joined", parent, best["matched"], len(discs), best.get("title"), best.get("gid"),
                             len(best["missing"]))
            continue
        h, mine = pick
        joined = [members[gi] for gi in mine]
        mapping = {discs[i][0]: int(pos) for i, pos in h["mapping"].items()}
        alike = [x for x in hyps if x is not h and x["matched"] == h["matched"] and x["covers"] == h["covers"]
                 and set(x["mapping"]) == set(h["mapping"]) and len(x["missing"]) == len(h["missing"])][:5]
        alts = [x["gid"] for x in alike]
        # (review S3: each holder's own disc places, for Engine._index_set's pick among them)
        holders = {x["gid"]: {discs[i][0]: int(pos) for i, pos in x["mapping"].items()} for x in [h] + alike}
        # (a disc matched aligned with a file too many - a hidden track after its last, the pregap
        # split off before its first: that file rides with the album, tagged from its disc)
        extras = [[str(discs[i][1][al["extra"]]), "first" if al["extra"] == 0 else "last"]
                  for i, al in (h.get("aligned") or {}).items() if "extra" in al and i in h["mapping"]]
        # (F1: each disc there, its lengths, position and alignment - _present_discs_agree's, where
        # discs of the release are missing)
        present = [(lengths[i], int(pos), {"named": True} if i in (h.get("named") or ()) else
                    (h.get("aligned") or {}).get(i) or {}) for i, pos in h["mapping"].items()]
        # (review S2, c0100: each file of a disc matched track for track numbered by the place the index
        # proved it holds - "Track 01.flac" gives none - never a disc aligned or placed by its name)
        lined = {int(i) for i in (h.get("aligned") or {})} | {int(i) for i in (h.get("named") or ())}
        numbered = {str(f): j + 1 for i in h["mapping"] if int(i) not in lined for j, f in enumerate(discs[int(i)][1])}
        info = {"gid": h["gid"], "title": h.get("title", ""), "mapping": mapping, "alts": alts,
                "discs": len(mapping), "missing": list(h["missing"]), "extras": extras, "present": present,
                "audio": len(h["audio_positions"]), "numbered": numbered, "holders": holders}
        for g in members:
            if g.siblings:                               # (a set by names only: content decides)
                g.siblings, g.set_folder, g.set_shape = [], None, ""
        for g in joined:
            g.siblings, g.set_folder, g.set_shape, g.index_set = joined, parent, "index", info
        eng._logger().info("%s: %d albums, %d discs, are '%s' (%s) by their discs' lengths (SET-1)%s%s", parent,
                     len(joined), len(mapping), h.get("title"), h["gid"],
                     f", discs {', '.join(map(str, h['missing']))} missing" if h["missing"] else "",
                     f"; also {len(alts)} other release(s) holding them all" if alts else "")
    return groups


def _release_set_groups(eng, groups, found, metas, path) -> list:
    """DSC-10: the albums of sibling folders of one parent that may be one set by its release
    (release_set_shape) stay the albums they are - listed, watched and remembered each as
    before - and each knows the others (Group.siblings): Engine.identify_all plans them each
    alone and then joins those one release proves one (Engine._release_set). Only below the
    folder planned (a plan of one disc's folder plans it alone); a folder you excluded or
    ignored keeps the set apart."""
    by_parent = {}
    for g in groups:
        dirs = {Path(f).parent for f in g.files}
        if len(dirs) != 1 or g.discs or g.box or g.set_shape == "albums":
            # (DSC-17: the copies of one album folder's discs and layers - "Disc 01" a hybrid
            # SACD's CD layer, "Disc 02" its stereo layer - are DSC-11's already: joined, and a
            # release you choose for the row planned for each copy, as album folders are)
            continue
        d = next(iter(dirs))
        if d.parent == d or not (d.parent == path or path in d.parent.parents):
            continue
        by_parent.setdefault(d.parent, []).append((d, g))
    for parent, members in by_parent.items():
        dirs = [d for d, _g in members]
        if len(set(dirs)) != len(dirs):
            continue                                 # (a folder of two albums)
        files = [f for _d, g in members for f in g.files]
        if set(files) != {f for d in found if d.parent == parent for f in found[d]}:
            continue                                 # (a file of the set no album of these holds)
        keys = album_keys(files, parent, metas)
        shape = release_set_shape(parent, dirs, files, keys, metas, found) or \
            disc_id_set_shape(parent, dirs, keys, found)                  # DSC-14
        if not shape or _left_out(eng.profile, parent, dirs, path):
            continue
        # (the parts in their folders' order: by the number each name begins with)
        parts = [g for _d, g in sorted(members, key=lambda m: _lead_key(m[0].name))]
        for g in parts:
            g.siblings, g.set_folder, g.set_shape = parts, parent, shape
    return groups


def one_release_names(a, b) -> bool:
    """DSC-11: two sibling folders' names may be one release's - their titles (without the year
    in front and the brackets: "1973 - Piano Man 50th Anniversary Deluxe Edition [2024 SACD]")
    the same, or the shorter the longer's first words, half of them at least ("Piano Man 50th
    Anniversary Deluxe [2024 CD]"). Only such folders are read and looked up together."""
    x, y = _title_fold(_bare_name(a)).split(), _title_fold(_bare_name(b)).split()
    if not x or not y:
        return False
    if len(x) > len(y):
        x, y = y, x
    return y[:len(x)] == x and 2 * len(x) >= len(y)


_ALBUM_FOLDER_NAME = re.compile(r"^\s*(?:19|20)\d\d\s+-\s+(?!(?:19|20)\d\d\s*$)\S")   # (never "1990 - 1999")


def titled_disc_set(parent_name, names, parent_audio=False) -> bool:
    """DSC-11: a folder named as an album ("2016 - The Fall Of A Rebel Angel (Deluxe Edition)
    (... 570 934-4)": a year, " - ", the title), with no music of its own, holding 2 to
    SET_TRIAL_MAX_DISCS album-like sub-folders named after their discs' own titles ("The Album",
    "The Story"): those may be one release's discs, whatever their names - read and looked up
    together, and joined only when each matches one release's different discs for sure (as any
    of DSC-11's)."""
    return (not parent_audio and bool(_ALBUM_FOLDER_NAME.match(str(parent_name or "")))
            and 2 <= len(names) <= SET_TRIAL_MAX_DISCS)


def one_release_pairs(names) -> list:
    """DSC-11: the pairs of NAMES (folder names, in one parent) one_release_names takes - found
    by each name's leading words, never by trying every pair (a library's root of thousands of
    artist folders is asked too)."""
    words = {n: tuple(_title_fold(_bare_name(n)).split()) for n in names}
    by = {}
    for n, w in words.items():
        if w:
            by.setdefault(w, []).append(n)
    out = []
    for n, w in words.items():
        for k in range((len(w) + 1) // 2, len(w) + 1):
            for m in by.get(w[:k], ()):
                if m != n and (k < len(w) or n < m):
                    out.append((m, n))
    return out


def _one_release_groups(eng, groups, path) -> list:
    """DSC-11: album folders side by side in one parent (any parent, an artist's folder too),
    whose names may be one release's (one_release_names), each an album of its own folder:
    they stay the albums they are - listed, watched and remembered each as before - and each
    knows the others (Group.siblings, set_shape "albums"): Engine.identify_all plans them
    each alone and then joins those each matched for sure to one release, its different discs
    or layers (Engine._release_folders). Never a folder of two albums, a set of disc folders
    (DSC-1), a folder joined with its deluxe sibling, DSC-10's sets, a folder excluded or
    ignored; only below the folder planned."""
    per_folder = {}
    for g in groups:
        per_folder[g.folder] = per_folder.get(g.folder, 0) + 1
    by_parent = {}
    for g in groups:
        d = g.folder
        if g.siblings or g.discs or g.box or per_folder[d] != 1 or d.parent == d:
            continue
        if not (d.parent == path or path in d.parent.parents):
            continue
        by_parent.setdefault(d.parent, []).append(g)
    for parent, members in by_parent.items():
        # (most folders' names pair with none: asked first, before each file of them is looked at)
        # (DSC-11: or the discs of an album folder named by their own titles, the folder holding
        # no music of its own and nothing but them - titled_disc_set)
        titled = not one_release_pairs([g.folder.name for g in members]) and titled_disc_set(
            parent.name, members, parent_audio=parent in per_folder) and not any(
            g.folder.parent == parent and g not in members for g in groups)
        if len(members) < 2 or not (titled or one_release_pairs([g.folder.name for g in members])):
            continue
        members = [g for g in members                # (a deluxe sibling's files joined in: never)
                   if all(Path(f).parent == g.folder or g.folder in Path(f).parents for f in g.files)]
        if len(members) < 2:
            continue
        up = list(range(len(members)))

        def top(i):
            while up[i] != i:
                up[i] = up[up[i]]
                i = up[i]
            return i
        at = {g.folder.name: i for i, g in enumerate(members)}
        for a, b in (one_release_pairs(list(at)) if not titled else
                     [(members[0].folder.name, g.folder.name) for g in members[1:]]):
            up[top(at[b])] = top(at[a])
        clusters = {}
        for i, g in enumerate(members):
            clusters.setdefault(top(i), []).append(g)
        for parts in clusters.values():
            if len(parts) > SET_TRIAL_MAX_DISCS:
                (eng._logger() if hasattr(eng, "_logger") else logging.getLogger(__name__)).info(
                    "%s: %d album folders whose names may be one release's: more than %d, each planned alone",
                    parent, len(parts), SET_TRIAL_MAX_DISCS)
            if not 2 <= len(parts) <= SET_TRIAL_MAX_DISCS:
                continue
            parts = sorted(parts, key=lambda g: str(g.folder))
            if _left_out(eng.profile, parent, [g.folder for g in parts], path):
                continue
            for g in parts:
                g.siblings, g.set_folder, g.set_shape = parts, parent, "albums"
    return groups


def _bare_name(name) -> str:
    """A folder name or title without its year in front and its brackets ("1992 - Title (2CD)
    [Label]" -> "Title")."""
    name = str(name or "")
    while True:
        cut = _NAME_EXTRAS.sub("", name, count=1)
        if cut == name:
            return name
        name = cut


def titled_box(box: Path, found: dict, metas: dict) -> bool:
    """DSC-6: a folder holding two or more albums' folders that it is named after, joined ("1992 -
    The Stranger & An Innocent Man" holding "1977 - The Stranger" and "1983 - An Innocent Man"),
    is one album - the set they were issued in (a twofer, a "2 albums on 2 CDs" box) - when every
    sign agrees: the folder has no tracks of its own; each of its audio folders is a sub-folder
    of it; each holds one album by its tags, all by one album artist, each a different title;
    and its name, its year and brackets aside, is exactly those titles joined by "&", "+", "/" or
    "and" (each once, in any order). Its discs are numbered as the release found lists them (the
    folders' order is no disc order: the discs of a twofer may be packed the other way round).
    An artist's folder ("Billy Joel") or a folder named otherwise stays apart, as before."""
    if box in found or not _TITLE_JOIN.search(_bare_name(box.name)):
        return False                                    # (the name first: no titles joined, no twofer)
    dirs = [d for d in found if box in d.parents]
    if len(dirs) < 2 or any(d.parent != box for d in dirs):
        return False
    files = [f for d in dirs for f in found[d]]
    keys = album_keys(files, box, metas)
    if any(k[0] != "tags" or not k[1] for k in keys.values()) or len({k[1] for k in keys.values()}) != 1:
        return False                                    # (untagged, or two artists' albums)
    titles = []
    for d in dirs:
        own = {keys[f] for f in found[d]}
        if len(own) != 1:
            return False                                # (a folder of two albums)
        # (an edition in brackets aside: "Streetlife Serenade [1986 Reissue]", as a tagger named it)
        titles.append(_title_fold(_bare_name(next(iter(own))[2])))
    if len(set(titles)) != len(titles) or not all(titles):
        return False
    parts = [_title_fold(p) for p in _TITLE_JOIN.split(_bare_name(box.name)) if _title_fold(p)]
    return sorted(parts) == sorted(titles)




volume_number = ma.volume_number          # DSC-9 (match_albums: read_album numbers the discs by it)
_names_volumes = ma.names_volumes


# DSC-9: a catalogue number that names none ("none", Discogs's for a release without one)
_NO_CODE = {"", "none", "n/a", "na", "nocat", "-", "0", "unknown"}


def volume_set(box: Path, found: dict, metas: dict) -> bool:
    """DSC-9: a folder holding a set's volumes in folders of their own ("Volume 1", "Volume 2"),
    each tagged as an album of its own ("Greatest Hits MFSL I", "... II"), is one album - the
    set - when every sign agrees: its name says it holds k volumes ("Volume I & II", "Vol. 1-2",
    "2 Hybrid SACD", "2CD": every count or range in it saying k); it has no tracks of its own;
    each of its audio folders is a sub-folder of it named as a volume, numbered 1 to k, each
    once; each holds one album by its tags with one disc tag, all by one album artist; the
    volumes are not shown to be separate releases (a series pack "Vol. 1-2" of two releases:
    their barcodes or catalogue numbers differ, or their years do, with no code shared); and
    their disc tags, where they are one numbering of a set (every volume tagged, one total),
    number them as the volumes (that total k or none) - or say disc 1 on every volume, each
    numbered from track 1. Disc tags that are no one numbering (half tagged, totals differing:
    "1/2" beside "3/4") say nothing; the volume number is the disc (match_albums.read_album).
    A series' volumes in a folder named otherwise stay apart."""
    if box in found or not ma.named_volume_count(box.name):
        return False                                    # (the name first: cheap, and most folders fail it)
    dirs = [d for d in found if box in d.parents]
    k = len(dirs)
    if k < 2 or any(d.parent != box for d in dirs):
        return False
    if sorted(volume_number(d) for d in dirs) != list(range(1, k + 1)) or not _names_volumes(box.name, k):
        return False
    files = [f for d in dirs for f in found[d]]
    keys = album_keys(files, box, metas)
    if any(k_[0] != "tags" or not k_[1] for k_ in keys.values()) or len({k_[1] for k_ in keys.values()}) != 1:
        return False                                    # (untagged, or two artists' albums)
    discs, totals, years, barcodes, catnos, restart, stale = {}, set(), [], [], [], {}, {}
    for d in dirs:
        if len({keys[f] for f in found[d]}) != 1:
            return False                                # (a folder of two albums)
        ms = [metas.get(f) or {} for f in found[d]]
        nums = {_disc_tag(m)[0] for m in ms}
        if len(nums) != 1:
            return False                                # (a folder of two discs, or partly tagged)
        discs[d] = next(iter(nums))
        totals |= {_disc_tag(m)[1] for m in ms}
        years.append({_first(m, "date")[:4] for m in ms} - {""})
        barcodes.append({mc.norm_code(_first(m, "barcode")) for m in ms} - {""})
        catnos.append({mc.norm_code(_first(m, "catalognumber")) for m in ms} - _NO_CODE)
        stale[d] = all(_first(m, "tagmender") for m in ms)     # (an earlier job's tags: its disc numbers too)
        restart[d] = "1" in {_first(m, "tracknumber").partition("/")[0].strip().lstrip("0") or "0" for m in ms}

    def apart(codes):                                   # (every volume carries one, and no two share)
        return all(codes) and not set.intersection(*codes)
    # (barcodes first, when every volume has one; else catalogue numbers - "none" is no number)
    codes = barcodes if all(barcodes) else catnos      # (a barcode on some volumes only tells nothing apart)
    if apart(codes):
        return False                                    # (each volume its own release)
    shared = all(codes) and set.intersection(*codes)
    if not shared and all(len(y) == 1 for y in years) and len({next(iter(y)) for y in years}) > 1:
        return False                                    # (released years apart: a series' volumes)
    # (a total counting other than the set - "1 of 3" on a volume of two - is another release's,
    # unless an earlier job of TagMender's wrote it: "3 of 4" from a release listing each disc twice)
    for d in dirs:
        ts = {_disc_tag(metas.get(f) or {})[1] for f in found[d]} - {"", "1", str(k)}
        if ts and not stale[d]:
            return False
    if all(discs.values()) and len(totals) == 1:        # (one numbering of a set: it must be this one)
        if len(set(discs.values())) == 1:
            return discs[dirs[0]] == "1" and all(restart.values())
        total = next(iter(totals))
        return total in ("", str(k)) and all(v == str(volume_number(d)) for d, v in discs.items())
    return True


# DSC-5: the number a box's folder begins with, the order its discs are in: "01. (1980) - ...",
# "CD3. 1992. ...", "CD02-03 1973 ..." (2), "CD-1 (KZ 2)", "Part 1"
_LEAD_NUMBER = re.compile(r"^(?:(?:cd|disc|disk|part|pt\.?)\s*[-_.]?\s*)?(\d{1,3})(?!\d)", re.I)


def _lead_key(name):
    """DSC-5: a folder's place among its siblings - by the number its name begins with (any word
    of a disc or part before it: "01. Alpha" and "CD02-03 Beta" are 1 and 2), else by its name."""
    m = _LEAD_NUMBER.match(name)
    return (0, int(m[1]), []) if m else (1, 0, ma._natural_key(name))


def _box_discs(box: Path, found: dict, metas: dict):
    """DSC-5: (N, the disc numbers of box's audio folders in their order, whether every file
    gives a disc total) for numbered_box and box_still_arriving, when every other sign of a box
    agrees; else None."""
    n = box_cd_count(box.name)
    if n < 2 or box in found:
        return None
    dirs = [d for d in found if box in d.parents]
    if not dirs:
        return None
    for d in dirs:
        depth = len(d.relative_to(box).parts)
        if depth > 2 or (depth == 2 and (not (is_disc_dir(d) or box_part_disc(d) is not None) or d.parent in found)):
            return None                                   # (DSC-3's "Part 1" of a range folder is a disc folder too)
    dirs.sort(key=lambda d: [_lead_key(x) for x in d.relative_to(box).parts])
    files = [f for d in dirs for f in found[d]]
    keys = album_keys(files, box, metas)
    if any(k[0] != "tags" or not k[1] for k in keys.values()) or len({k[1] for k in keys.values()}) != 1:
        return None                                       # (untagged, or two artists' albums)
    numbers = []
    for d in dirs:
        if len({keys[f] for f in found[d]}) != 1:
            return None                                   # (a folder of two albums)
        tags = {_disc_tag(metas.get(f) or {}) for f in found[d]}
        nums = {t[0] for t in tags}
        if len(nums) != 1 or not next(iter(nums)).isdigit():
            return None                                   # (no disc number, or two of them)
        if any(t[1].isdigit() and int(t[1]) < n for t in tags):
            return None                                   # (its own tags count fewer discs)
        numbers.append(int(next(iter(nums))))
    return n, numbers, all(t[1].isdigit() for f in files for t in [_disc_tag(metas.get(f) or {})])


def box_still_arriving(folder, skips=None, left_out=None) -> str:
    """DSC-5 / DSC-1: why one folder of a box set being copied in waits (the watcher): the
    folder above it (or the one above that) names its CD count N, its audio folders are its
    discs as numbered_box has them, numbered 1 .. k rising in the folders' order with k below N,
    and every file's disc total is N or more - "discs 3, 4 of 4 are not here yet". "" for any
    other folder (an artist's or a "Compilations" folder of albums: their totals count fewer
    discs, or none). left_out(box, folders): a folder of it you excluded or ignored
    (Engine._box_part_left_out) - such a box is never one album, so nothing of it waits."""
    folder = Path(folder)
    skips = skips or _skips_folder
    for box in (folder.parent, folder.parent.parent):
        if not box_cd_count(box.name):
            continue
        found = {}
        try:
            for dirpath, dirs, names in os.walk(box):
                dirs[:] = sorted(x for x in dirs if not skips(x))
                fs = sorted(Path(dirpath) / x for x in names
                            if Path(x).suffix.lower() in ex.AUDIO_EXT and not x.startswith("."))
                if fs:
                    found[Path(dirpath)] = fs
        except OSError:
            return ""
        got = _box_discs(box, found, {f: ex.read_meta(f) for fs in found.values() for f in fs})
        if not got:
            continue
        if left_out is not None and left_out(box, list(found)):
            return ""
        n, numbers, totals = got
        if totals and numbers and numbers == list(range(1, len(numbers) + 1)) and len(numbers) < n:
            gone = list(range(len(numbers) + 1, n + 1))
            words = ", ".join(map(str, gone))
            return f"disc{'s' if len(gone) > 1 else ''} {words} of {n} {'are' if len(gone) > 1 else 'is'} not here yet"
    return _named_set_arriving(folder, skips, left_out)                 # DSC-6, DSC-7


def _named_set_arriving(folder: Path, skips, left_out=None) -> str:
    """DSC-6 / DSC-7: why a folder of a set still being copied in waits. DSC-6: its folder is one
    of the albums its parent is named after ("1977 - The Stranger" in "1992 - The Stranger & An
    Innocent Man"), the parent has no tracks of its own and holds fewer albums' folders than its
    name joins - "An Innocent Man is not here yet". DSC-7: it is "Disc k" of a folder of disc
    folders numbered 1, 2 ... with no gap, and its files' disc totals count more discs than are
    here - "discs 4, 5 of 5 are not here yet". "" otherwise (nothing says how many are coming)."""
    # (the watcher asks about the set's folder, a DSC-7 group's: its highest-numbered disc folder)
    try:
        inner = [(int(m[1]), x) for x in folder.iterdir() if x.is_dir() and is_disc_dir(x)
                 for m in [_LEAD_NUMBER.match(x.name)] if m]
    except OSError:
        inner = []
    if inner:
        return _named_set_arriving(max(inner)[1], skips, left_out)
    box = folder.parent

    def has_audio(d):
        try:
            return any(f.suffix.lower() in ex.AUDIO_EXT for f in d.iterdir() if f.is_file())
        except OSError:
            return False
    try:
        # (folders holding audio only: "Scans/" or "Artwork/" beside the albums is none of them)
        subs = sorted(x for x in box.iterdir() if x.is_dir() and not skips(x.name) and has_audio(x))
        if any(x.is_file() and x.suffix.lower() in ex.AUDIO_EXT for x in box.iterdir()):
            return ""
    except OSError:
        return ""
    if left_out is not None and left_out(box, subs):
        return ""
    parts = [_title_fold(p) for p in _TITLE_JOIN.split(_bare_name(box.name)) if _title_fold(p)]
    mine = _title_fold(_bare_name(folder.name))
    if len(parts) > 1 and mine in parts:
        have = {_title_fold(_bare_name(x.name)) for x in subs}
        if have <= set(parts) and len(have) < len(parts):
            gone = [p for p in _TITLE_JOIN.split(_bare_name(box.name)) if _title_fold(p) and _title_fold(p) not in have]
            return f"{' and '.join(x.strip() for x in gone)} {'are' if len(gone) > 1 else 'is'} not here yet"
    # DSC-9: "Volume 1" of a folder naming k volumes, fewer of them here - "volume 2 of 2 is not here yet"
    k, n = ma.named_volume_count(box.name), ma.volume_number(folder)
    if k >= 2 and 1 <= n <= k:
        have = sorted(ma.volume_number(x) for x in subs)
        coded = False
        try:
            coded = any(_first(ex.read_meta(f), "barcode") for x in subs for f in x.iterdir()
                        if f.suffix.lower() in ex.AUDIO_EXT)
        except OSError:
            pass
        # (a volume carrying a barcode is a release of its own - a series pack's -: nothing to wait for)
        if not coded and 0 not in have and have == list(range(1, len(have) + 1)) and len(have) < k:
            gone = list(range(len(have) + 1, k + 1))
            return f"volume{'s' if len(gone) > 1 else ''} {', '.join(map(str, gone))} of {k} " \
                   f"{'are' if len(gone) > 1 else 'is'} not here yet"
    m = _LEAD_NUMBER.match(folder.name)
    if not (m and is_disc_dir(folder)):
        return ""
    numbers = sorted(int(x[1]) for x in (_LEAD_NUMBER.match(s.name) for s in subs if is_disc_dir(s)) if x)
    if numbers != list(range(1, len(numbers) + 1)):
        return ""
    # (its files tagged as its own disc k: a range folder's "CD1" holding disc 3 of 4 is no set)
    totals, own = set(), set()
    for f in folder.iterdir():
        if f.suffix.lower() in ex.AUDIO_EXT:
            num, t = _disc_tag(ex.read_meta(f))
            own.add(num)
            if t.isdigit():
                totals.add(int(t))
    if own != {str(int(m[1]))}:
        return ""
    if len(totals) == 1 and next(iter(totals)) > len(numbers):
        n = next(iter(totals))
        gone = list(range(len(numbers) + 1, n + 1))
        return f"disc{'s' if len(gone) > 1 else ''} {', '.join(map(str, gone))} of {n} " \
               f"{'are' if len(gone) > 1 else 'is'} not here yet"
    return ""


def version_dirs(parent: Path, metas=None, skips=None) -> list:
    """The folders of parent that hold versions of one disc of one album, each named after
    its channel layout ("2.0/" and "5.0/", "Stereo/" and "Multichannel/": an SACD's two areas,
    a DVD-Audio's mixes) - they belong to parent, as disc folders do, and parent's name names
    the release. [] unless two or more such folders, each a different layout, hold all the
    audio below parent (none in parent itself, none in another folder), and every file is
    tagged as one same album that is not its folder's name (an album called "Stereo").
    metas: {file: tags} already read (albums_in); skips: the folders never looked into (a
    profile's folder_skipper; hidden and TagMender's own ones without it)."""
    parent = Path(parent)
    skips = skips or _skips_folder
    try:                     # (two or more layout-named folders first: never a library walked for one)
        named = [x for x in parent.iterdir() if x.is_dir() and not skips(x.name) and mc.version_label(x.name)]
    except OSError:
        return []
    if len(named) < 2:
        return []
    audio = {}
    try:
        for dirpath, dirs, names in os.walk(parent):
            dirs[:] = [x for x in dirs if not skips(x)]
            fs = sorted(Path(dirpath) / n for n in names
                        if Path(n).suffix.lower() in ex.AUDIO_EXT and not n.startswith("."))
            if fs:
                audio[Path(dirpath)] = fs
    except OSError:
        return []
    lays = [mc.fold(mc.version_label(d.name)) if d.parent == parent else "" for d in audio]
    if len(audio) < 2 or "" in lays or len(set(lays)) != len(lays):
        return []
    metas = dict(metas or {})
    files = [f for fs in audio.values() for f in fs]
    for f in files:
        if f not in metas:
            metas[f] = ex.read_meta(f)
    keys = set(album_keys(files, parent, metas).values())
    if not _one_album_titled(keys):
        return []
    if any(mc.fold(_first(metas[f], "album")) == mc.fold(f.parent.name) for f in files):
        return []
    return sorted(audio)


def _one_album_titled(keys) -> bool:
    """album_keys' keys are one album tagged by one artist: one key, or (versions of one disc
    tagged apart) titles that differ only in a closing mark of their version or edition
    ("Child Is Father To The Man [SACD 2ch DSD64]" beside "Child Is Father to the Man [HD]")."""
    keys = set(keys)
    if not keys or any(k[0] != "tags" for k in keys):
        return False
    if len(keys) == 1:
        return True
    bare = {_without_version_marks(k[2]) for k in keys}
    return len({k[1] for k in keys}) == 1 and len(bare) == 1 and "" not in bare


# MIX-3: the words a closing mark of a version or edition is made of - format, layout, audio
# and edition year ("[SACD 2ch DSD64 24bit 352khz]", "[HD]", "[2015 Remaster]", "[1980 Vinyl Rip]" another
# run wrote); never a title's
# own words ("[Live]", "(Volume 1)") nor "Mono" / "Stereo" (an album may be named after its mix);
# a catalogue number may stand beside them
_MARK_WORD = re.compile(
    r"sacd|hybrid|dsd\d*|dst\d*|dxd|pcm|mch|iso|flac|hd|hi-?res|uhd|\d+ch|[2-9]\.[01]|multi-?channel|"
    r"surround|\d+-?bit|\d+(?:\.\d+)?-?k?hz|24-\d+|\d+-24|remaster(?:ed)?|rm|(?:19|20)\d\d|rip|disc|layer|vinyl|lp|cd|reissue")


# (the disc or format words beside which "Stereo" / "Mono" names a rip's layer: _without_version_marks)
_LAYER_WORD = re.compile(r"sacd|hybrid|dsd\d*|dst\d*|dxd|mch|iso|rip|\d+ch|[2-9]\.[01]|multi-?channel|surround|layer")


def _without_version_marks(title) -> str:
    """The album title without the closing brackets that only mark its version or edition."""
    t = str(title or "")
    while True:
        m = re.search(r"\s*[\(\[\{]([^\)\]\}]*)[\)\]\}]\s*$", t)
        words = re.findall(r"[a-z0-9.-]+", m.group(1).casefold()) if m else []
        marks = [w for w in words if _MARK_WORD.fullmatch(w.strip(".-"))]
        if any(_LAYER_WORD.fullmatch(w.strip(".-")) for w in marks):
            # (MED-22c: "Stereo" / "Mono" beside a disc or format word is the rip's layer, not the
            # album's name: "Kodo One Earth Tour Special [Stereo DSD Rip]" beside "... [Multichannel
            # 5.1]"; alone, "(Mono)", or beside a year or remaster only - "(Mono 2009 Remaster)"
            # and "(Stereo 2009 Remaster)" are two albums - it stays the title's)
            marks += [w for w in words if w in ("stereo", "mono")]
        # (beside those words, only a catalogue number's parts: "[SACD AFZ5 198 2ch DSD64]")
        if not marks or not all(w in marks or re.search(r"\d", w) for w in words):
            return mc.fold(t)
        t = t[:m.start()]


def is_version_dir(d: Path, metas=None, skips=None) -> bool:
    """A version folder of the folder above it (version_dirs; skips: the profile's folder_skipper)."""
    d = Path(d)
    return bool(mc.version_layout(d.name)) and d in version_dirs(d.parent, metas, skips)


def set_dir(d: Path, skips=None) -> bool:
    """A disc folder or a version folder (is_disc_dir, is_version_dir): one part of the album
    in the folder above it."""
    return is_disc_dir(d) or is_version_dir(d, skips=skips)


@dataclass
class Group:
    folder: Path
    files: list = field(default_factory=list)
    others: list = field(default_factory=list)     # files in the same folder that belong elsewhere
    single: bool = False
    # DSC-1: the disc folders of a set filed side by side ("Album CD1", "Album CD2"), in disc
    # order - folder is the first; one such folder alone names a set too. [] for any other album.
    discs: list = field(default_factory=list)
    # DSC-5: a box set's folder whose discs sit in folders of its own named as albums (numbered_box)
    box: bool = False
    # DSC-20: the box is a set its own notes list, formed by noted_set (Engine._noted_set)
    noted: bool = False
    # DSC-10: the albums of sibling folders that may be one set by its release, this one among
    # them (each planned alone first; Engine._release_set joins those a release proves one), the
    # folder holding them and their shape (release_set_shape). [] / None / "" otherwise.
    siblings: list = field(default_factory=list, compare=False, repr=False)
    set_folder: Path | None = field(default=None, compare=False)
    set_shape: str = ""
    # MED-22c: why a copy of a disc's layers, read apart from the CD layer's, is held ("" for none)
    layer_hold: str = field(default="", compare=False)
    # MED-22c: the SACD layer this copy's own files name ("SACD Stereo", "SACD Multichannel",
    # "SACD": their media or SACD_AREA tag, else their folder's label); "" for the CD layer's copy
    layer: str = field(default="", compare=False)
    # SET-1: what the local release index found for this album's set ({gid, title, mapping
    # {disc folder: release disc}, alts}); None when not looked at so
    index_set: dict | None = field(default=None, compare=False, repr=False)


def _slots_of(album, cand, sc):
    """For a release you chose with more tracks than the files: each file's own track of it
    (match_core.slot_view, as the matcher's missing-track match has them), so the files are
    tagged as those tracks and the rest noted as missing. {} when the files are not fewer or
    have no track numbers to place them by."""
    # (TRK-2: or the files are its tracks in another order - each file's own track, none missing)
    view = sc["cand"] if (sc["cand"].get("slots") is not None
                          and (sc.get("missing") or sc["cand"].get("reordered"))) else mc.slot_view(album, cand)
    if not view or not (view.get("missing") or view.get("reordered")):
        return {}
    return {"slots": list(view["slots"]), "missing": dict(view["missing"]),
            "release_tracks": view.get("full_tracks") or len(cand.get("tracks") or [])}


CONTENT_MIN_TRACKS = 6            # (IDX-1: the fewest tracks an album is identified by, by lengths alone -
                                  # random real lengths of five tracks find an aligned hit 40% of the time)
CONTENT_EXACT_MIN_TRACKS = 7      # (IDX-1: an exact hit taken by its lengths alone, no names agreeing: random
                                  # real lengths of six tracks find one ~1.3% of the time; review 2026-12-07)
CONTENT_WIDE_MIN_TRACKS = 8       # (IDX-1: discs told by their file names only taken album-wide by lengths alone,
                                  # no names agreeing: 6 tracks find one by chance 7.5-10%, 7 about 1%; an aligned
                                  # hit needs agreeing names or its release ID whatever its count: decision 17)
# (IDX-1: the refusals of the release's own read of the files an aligned or name-numbered hit is taken
# album-wide for - its track count, its numbering; any other doubt leaves the album as it was)
CONTENT_WIDE_REFUSALS = ("the release you chose does not fit the files: the matched release's tracks could not be read",
                         "its discs as the file names number them are not the release's numbering")

# (a track's own fields: never given to a file its release does not list - _ride_extras)
_TRACK_OWN = ("title", "tracknumber", "musicbrainz_recordingid", "musicbrainz_trackid", "musicbrainz_releasetrackid",
              "musicbrainz_workid", "isrc", "work", "length", "acoustid_id", "acoustid_fingerprint", "lyrics",
              "discogs_track_id")


def _ride_extras(prop, extras) -> None:
    """SET-1 / IDX-1: the files a disc holds beyond its medium's tracks (the index aligned the disc:
    a hidden track after its last, the pregap of its first track split off) ride with the album
    PROP was identified as without them - each tagged with what every track of its disc shares
    (the album's fields, never a track's own), its own title, numbered 0 (before the first) or
    after the last - and put in the files' order beside its disc. EXTRAS: {path: "first" | "last"}."""
    files, targets = [str(f) for f in prop.files], list(prop.targets or [])
    if len(targets) != len(files):
        return
    for path, where in sorted(extras.items()):
        if path in files:
            continue
        mine = [k for k, f in enumerate(files) if Path(f).parent == Path(path).parent]
        if not mine:
            continue
        disc = [targets[k] for k in mine]
        common = {k: v for k, v in disc[0].items() if not k.startswith("~") and k not in _TRACK_OWN
                  and k.split(":")[0] not in ("performer",) and all(t.get(k) == v for t in disc[1:])}
        meta = ex.read_meta(Path(path))
        title = _first(meta, "title") or re.sub(r"^\s*\d+\s*[-._ ]*\s*", "", Path(path).stem) or Path(path).stem
        common["title"] = [title]
        common["tracknumber"] = ["0" if where == "first" else str(len(mine) + 1)]
        if common.get("artist") is None and disc[0].get("albumartist"):
            common["artist"] = list(disc[0]["albumartist"])
        at = mine[0] if where == "first" else mine[-1] + 1
        files.insert(at, path)
        targets.insert(at, common)
    prop.files, prop.targets = files, targets
    prop.notes = list(prop.notes or []) + [
        f"{len(extras)} file(s) the release does not list (a hidden track, a pregap split off) kept with the "
        "album, tagged from their disc (IDX-1)"]


def _tagmender_guess(meta) -> bool:
    """PRF-1 (second and third review, 2026-12-11): a file's marks (META, tagio's) say the release IDs it
    holds are TagMender's own earlier guess - TAGMENDER_PRESSING=inferred (0.9.40's release found by lengths
    alone, a tie-break's pick; kept so by an album-only plan while that ID stays: Engine._own_guess_taken_back)
    or marked Partial "pressing guessed" (_own_guess): never evidence of the copy."""
    return str(((meta or {}).get("tagmender_pressing") or [""])[0]).strip().casefold() == "inferred" or \
        bool(_own_guess(meta))


def _your_id_under_own_guess(f, meta) -> bool:
    """TAG-2 / PRF-1 (third review, 2026-12-11): file F (its tags META) carries TagMender's guess mark only
    because TagMender's own job put it beside the release ID your files already held - the closest of
    pressings alike that another tagger's ID names, kept and marked Partial "pressing guessed" (TIR-1): its
    job history shows that job writing the mark ("pressing guessed" in TAGMENDER_REASON, not before it, still
    as it left it) and never writing the MusicBrainz release ID. That ID is still your files' own. False
    without such history (pruned, another computer, a job before it recorded): the mark decides."""
    w = (ma.tagmender_pressing_writes([str(f)], title=True) or {}).get(str(f)) or {}
    b, a = w.get("musicbrainz_albumid") or ((), ())
    if tuple(b) != tuple(a):
        return False                                     # (TagMender wrote that ID: its own guess)
    rb, ra = w.get("tagmender_reason") or ((), ())
    return "pressing guessed:" in " ".join(ra) and "pressing guessed:" not in " ".join(rb) and \
        ma._same_values((meta or {}).get("tagmender_reason") or [], ra)


def _decided_by_copy(reason) -> bool:
    """TAG-2 / PRF-1 (fourth review, 2026-12-11): REASON, what decided the pressing of TagMender's own job
    (match_albums.tagmender_decided: "pressing chosen by ..."), is you (CHG-1) or a code of your copy - a disc
    ID, barcode, catalogue number, matrix, SID or label code - never track lengths, a year, a country order or
    the original date; "" (none recorded) is none."""
    r = str(reason or "")
    if r == mc.CHOSEN_BY_YOU:
        return True
    if not r.startswith("pressing chosen by "):
        return False
    r = r[len("pressing chosen by "):]
    return any(w in r for w in ("disc ID", "disc TOC", "barcode", "catalogue number", "matrix", "SID code",
                                "label code"))


def _tagmenders_own_id(f, meta) -> bool:
    """TAG-2 / PRF-1 (second to fourth review, 2026-12-11): the MusicBrainz release ID file F holds (its tags
    META) is TagMender's own pick that nothing of your copy decided - never the release your files name:
    - TagMender's job history shows its job wrote that very ID - a guess it marked, or IDX-1's pick by the
      index's lengths (0.9.40's, written with no mark: "proven" by implication; ma.tagmender_via) - and what
      decided it was neither you nor a code of your copy (_decided_by_copy). A search's pick with no mark stays
      as before (its proof is not recorded). An ID other than the one it wrote is yours (you or another tagger
      put it in its place since);
    - else (no job of TagMender's wrote an ID there, or no job history: pruned, another computer) its guess
      mark says so (_tagmender_guess), unless TagMender's own job put that mark beside the ID your files
      already held (_your_id_under_own_guess)."""
    w = (ma.tagmender_pressing_writes([str(f)]) or {}).get(str(f)) or {}
    b, a = w.get("musicbrainz_albumid") or ((), ())
    if tuple(b) != tuple(a) and a:
        if not ma._same_values((meta or {}).get("musicbrainz_albumid") or [], a):
            return False                                 # (not the ID TagMender wrote: yours)
        return _tagmender_guess(meta) or (ma.tagmender_via([str(f)]) == "index" and
                                          not _decided_by_copy(ma.tagmender_decided([str(f)])))
    return _tagmender_guess(meta) and not _your_id_under_own_guess(f, meta)


def _files_own_ids(files) -> bool:
    """DSC-10 / DSC-24 (decision 62): whether any of FILES (any format: tagio, as _files_named) holds no pick of
    TagMender's own that nothing of your copy decided (_tagmenders_own_id) - its other tags then count as yours."""
    import tagio
    for f in files:
        try:
            if not _tagmenders_own_id(f, tagio.read(str(f))):
                return True
        except Exception:                                # noqa: BLE001 - unreadable: never called a guess
            return True
    return False


def _files_named(files) -> set:
    """The MusicBrainz release IDs FILES are tagged with (any format: tagio, as written), less TagMender's own
    pick that nothing of your copy decided (_tagmenders_own_id: the ID its job wrote by lengths, its guess -
    second to fourth review, 2026-12-11): never evidence of the copy (PRF-1)."""
    import tagio
    out = set()
    for f in files:
        try:
            t = tagio.read(str(f))
        except Exception:                                # noqa: BLE001 - unreadable: no IDs
            continue
        if _tagmenders_own_id(f, t):
            continue
        out |= {str(x).strip().lower() for x in t.get("musicbrainz_albumid") or () if str(x).strip()}
    return out


def _content_discs(g) -> list:
    """IDX-1: an album's discs for a look-up by content - [(its folder or None, its files in track
    order)]: one per folder its files are in, else (one folder) one per disc number its files are
    tagged with, else one."""
    by_dir = {}
    for f in g.files:
        by_dir.setdefault(Path(f).parent, []).append(f)
    if len(by_dir) > 1:
        return [(d, fs) for d, fs in _discs_of(g)]
    by_tag = {}
    for f in g.files:
        v = str(_first(ex.read_meta(f), "discnumber") or "").split("/")[0].strip()
        by_tag.setdefault(int(v) if v.isdigit() else 0, []).append(f)
    if len(by_tag) > 1 and 0 not in by_tag:
        return [(None, sorted(fs, key=_track_order)) for _k, fs in sorted(by_tag.items())]
    named = _name_discs(g.files) if set(by_tag) == {0} else {}
    if named:
        # (IDX-1: an untagged flat set whose file names carry the disc - "1-Track 01", "2-01 Song" -
        # one disc per prefix, never one disc of them all)
        by_name = {}
        for f in g.files:
            by_name.setdefault(named[str(f)], []).append(f)
        return [(None, sorted(fs, key=lambda f: ma._natural_key(Path(f).name))) for _k, fs in sorted(by_name.items())]
    return [(None, sorted(g.files, key=_track_order))]


VINYL_EDGE_S = 6.0      # (F5: a record side's run-in or run-out silence on its first or last track, s)


def _vinyl_edges(det) -> set:
    """F5: the tracks (0-based, in the release's order) that are a record side's first or last -
    sides told by the tracks' numbers' letters ("A1", "B3"), else each vinyl medium's first and
    last - of MusicBrainz release DET's vinyl media; empty when it has none. Numbered over the tracks
    the lengths compared are (ma.mb_candidate's, R4): a hybrid SACD's CD layer only (mb_tags.one_layer),
    no video medium, no video recording."""
    out, k = set(), 0
    rel = mb_tags.one_layer(det or {}, "cd") if det else {}
    for m in (rel or {}).get("media") or ():
        if str(m.get("format") or "").lower() in ma._MB_VIDEO_FORMATS:
            continue
        tracks = [t for t in m.get("tracks") or () if not (t.get("recording") or {}).get("video")]
        if mc.media_kind(m.get("format")) == "vinyl" and tracks:
            sides = [re.match(r"\s*([A-Za-z]+)", str(t.get("number") or "")) for t in tracks]
            keys = [s.group(1).upper() if s else "" for s in sides]
            for i in range(len(tracks)):
                if i in (0, len(tracks) - 1) or (keys[i] and (keys[i] != keys[i - 1] or keys[i] != keys[i + 1])):
                    out.add(k + i)
        k += len(tracks)
    return out


def _lengths_share(mine, releases, cfg, edges=None):
    """ORN-1: the best share of your files' lengths MINE (s, in order) that agree with a release's
    (RELEASES: each release's track lengths in order, 0 where unlisted), lined up in order with
    tracks missing or files too many (the most agreeing pairs in order) - None when your files or
    every release list too few lengths to compare (half its tracks at least). EDGES (F5), each
    release's tracks that are a record side's first or last (_vinyl_edges) - given only for lossless
    files that are no CD sectors, a record's rip: those tracks agree VINYL_EDGE_S longer too (the
    run-in and run-out silence), never another track."""
    if not mine or not all(x > 0 for x in mine):
        return None
    best = None
    for r, theirs in enumerate(releases):
        if not theirs or sum(1 for x in theirs if x > 0) * 2 < len(theirs):
            continue
        edge = (edges[r] if edges and r < len(edges) else None) or set()
        row = [0] * (len(theirs) + 1)
        for f in mine:
            prev = 0
            for j, c in enumerate(theirs, 1):
                cur = row[j]
                tol = max(cfg["duration_tol_s"], cfg["duration_tol_pct"] * c)
                ok = c > 0 and (mc.duration_ok(f, c, cfg) or (j - 1 in edge and -tol <= f - c <= VINYL_EDGE_S + tol))
                row[j] = prev + 1 if ok else max(row[j], row[j - 1])
                prev = cur
        share = row[-1] / len(mine)
        best = share if best is None else max(best, share)
    return best


def _numbered_as_discs(prop, discs, mapping) -> bool:
    """IDX-1: every file of PROP tagged with the disc the index mapped its disc of DISCS to (MAPPING
    {disc index: the release's disc}) and the place it holds on that disc (its order in DISCS)."""
    want = {}
    for i, (_d, fs) in enumerate(discs):
        for j, f in enumerate(fs):
            want[str(f)] = (str(mapping.get(i, mapping.get(str(i), i + 1))), str(j + 1))
    for f, t in zip(prop.files or (), prop.targets or ()):
        got = (str(_first_text(t.get("discnumber")) or "1").split("/")[0],
               str(_first_text(t.get("tracknumber"))).split("/")[0])
        if str(f) in want and got != want[str(f)]:
            return False
    return bool(prop.targets)


# IDX-1: a disc number in front of a file's track number ("1-Track 01", "2-01 Song", "11.03 X"); never
# "01 - Song" or "01-Song" (a track's own number before its title)
_NAME_DISC = re.compile(r"^(\d{1,2})\s*[-.]\s*(?=\d{1,3}\b|track\b)", re.I)


def _name_discs(files) -> dict:
    """IDX-1: {file: disc} read off FILES' names (_NAME_DISC) when every one carries a disc prefix and
    they name two discs or more; {} otherwise."""
    out = {}
    for f in files:
        m = _NAME_DISC.match(Path(str(f)).stem)
        if not m:
            return {}
        out[str(f)] = int(m.group(1))
    return out if len(set(out.values())) > 1 else {}


def _has_htoa(album):
    """A disc of the album has its hidden track before track 1 as a file numbered 0
    (match_albums.htoa_file)."""
    discs = {}
    for t in album.get("tracks") or ():
        discs.setdefault(t.get("disc") or 1, []).append(t)
    return any(ma.htoa_file(tracks) is not None for tracks in discs.values())


def _first_text(v):
    """A tag's first value as text ("" for none): ["Title"] or "Title"."""
    if isinstance(v, (list, tuple)):
        return str(v[0]) if v else ""
    return str(v or "")


def _missing_of(best):
    """The tracks of the release missing from the folder, as TAGMENDER_MISSING has them
    ("2, 4, 5, 7-10, 14"; "1:3, 2:5" on several discs), or "" when none are."""
    missing = {int(d): v for d, v in (best.get("missing") or {}).items() if v}
    return mc.missing_text(missing) if best.get("slots") and missing else ""


def evidence_of(out, best):
    """What agreed, then what the shops sell under the barcode, what gnudb holds for the disc
    and an AcoustID disagreement: clues for whoever reviews the album, kept out of the
    match's own notes so nothing reads them as proof."""
    out = out or {}
    # (FLD-2: the artist and album read from the folder name, when the lookup used that reading)
    return (list(best.get("notes") or []) + list(out.get("reading_notes") or [])
            + list(out.get("shop_notes") or []) + list(out.get("gnudb_notes") or [])
            + list(out.get("acoustid_notes") or []) + list(out.get("ai_notes") or []))


def scans_of(prop, out):
    """Reporting only: the matcher's account of the album's scans and of how its pick was
    found (match_albums.scans_report / found_via), on PROP when PROP is about that pick: an
    exact release it names, its album only or Partial tags from the matcher's candidates,
    or the pick an unresolved album was left with for review. The planner reads one thing of it:
    plan._files_on_evidence, whether the pick's own number is printed on your copy."""
    out = out or {}
    best = out.get("best") or {}
    if not best or ("scans" not in out and "via" not in out):
        return
    tier = planmod.tier_of(prop)
    if tier in ("ignored", "recording") or str(prop.provider or "").startswith(("web", "acoustid")):
        return
    if tier == "exact" and str(prop.release_id or "") not in {
            str(best.get(k) or "") for k in ("id", "mb_id", "discogs_id")} - {""}:
        return                     # another release than the matcher's pick (a version split ...)
    if out.get("scans"):
        prop.scans = dict(out["scans"])
    prop.via = str(out.get("via") or "")


def _with_deluxe(profile, groups, path, skip=()) -> list[Group]:
    """A "<title> (Deluxe Edition)" folder that completes an album (match_albums.deluxe_sibling,
    R11: Rotting Christ - The Heretics, tracks 11 and 12 saved apart) is one album with it, as
    the matcher reads it: its files join the album's group, and it is no group of its own.
    A sibling that is a mixed folder, or that the scan left out (skipped, or excluded by
    the profile), is left as it is; one outside the path scanned (only the main folder
    named) is read from its folder. skip: real paths, as albums_in has them."""
    folders = {g.folder for g in groups}
    whole = {g.folder: g for g in groups if not g.others}
    merged = set()
    for g in list(whole.values()):
        sib = ma.deluxe_sibling(g.folder)
        if sib is None or sib in merged or (sib in folders and sib not in whole):
            continue                                     # a mixed folder there: left as it is
        if sib not in folders and not _may_read(profile, sib, path, skip):
            continue                                     # left out of the scan: not ours to tag
        theirs = whole[sib].files if sib in whole else ma._audio_files(sib)
        g.files = g.files + [f for f in theirs if f not in g.files]
        g.single = False
        merged.add(sib)
    return [g for g in groups if g.folder not in merged]


def _may_read(profile, folder, path, skip) -> bool:
    """Whether a folder the scan did not group may join an album: only one outside the
    path scanned, neither skipped nor excluded by the profile."""
    folder = Path(folder)
    if folder == path or path in folder.parents:
        return False                                 # under the scan, yet no group: left out on purpose
    real = os.path.realpath(str(folder))
    if any(real == x or real.startswith(x.rstrip("/") + "/") for x in skip):
        return False
    return not profile.excluded_path(folder, named=[path])


class _Scan:
    """How albums_in reads one folder tree: the folders it never looks into (skip: real paths,
    the profile's skip_paths too; skips: the profile's Skip These Folders, hidden folders,
    TagMender's own) and each folder's real path, resolved once."""

    def __init__(self, eng, skip=()):
        prof = eng.profile
        self.skip = {os.path.realpath(str(x)) for x in skip}
        if hasattr(prof, "skip_paths"):              # (where unidentified albums are moved to)
            self.skip |= prof.skip_paths()
        self.skips = prof.folder_skipper() if hasattr(prof, "folder_skipper") else _skips_folder
        self.real_of = {}

    def skipped(self, dirpath, d) -> bool:
        if not self.skip:
            return False
        child = os.path.join(dirpath, d)
        if os.path.islink(child):
            real = os.path.realpath(child)
        else:                                        # (its folder's real path and its own name)
            top = self.real_of.get(dirpath)
            if top is None:
                top = self.real_of[dirpath] = os.path.realpath(dirpath)
            real = os.path.join(top, d)
        self.real_of[child] = real
        return real in self.skip

    def read(self, dirpath, dirs, names) -> list:
        """One folder of os.walk as albums_in reads it: DIRS narrowed (in place) to the folders it
        looks into, in order; the folder's audio files, in order."""
        dirs[:] = sorted(d for d in dirs if not self.skips(d) and not self.skipped(dirpath, d))
        d = Path(dirpath)
        return sorted(d / n for n in names if Path(n).suffix.lower() in ex.AUDIO_EXT and not n.startswith("."))

    def listed(self, folder: Path):
        """(its folders looked into, its audio files, every name in it) of one folder, as the
        walk reads it; None when it cannot be read."""
        for dirpath, dirs, names in os.walk(folder):
            every = list(dirs) + list(names)
            return dirs, self.read(dirpath, dirs, names), every
        return None


# ---- PRF-3: a scan read piece by piece ----------------------------------------------------------
# albums_in groups the audio folders below a path by what their names and tags say of each
# other (_group_unit). What can reach past one sub-folder of a folder P (with everything above P
# read the same way):
#   - P's name: a box naming its CD count (DSC-5), a volume set (DSC-9), a twofer (DSC-6), a disc
#     range (DSC-3) - P is then one piece with everything below it;
#   - P's own tracks, and its sub-folders that may be its discs or versions (disc, version, disc-
#     range, range-part names): they may be P's album - "P's core", read first; and any album
#     below P whose tags are P's one album is P's too (the folder above an album tagged alike) -
#     so when P's core is one tagged album (own_key), P is one piece;
#   - sub-folders named as discs of one set side by side (DSC-1, sibling_disc stems) and an
#     album beside its "(Deluxe Edition)" folder (match_albums.deluxe_named): read together;
#   - two or more sub-folders whose names begin with a number, with no tracks in P (DSC-10: a
#     set by its release needs every audio folder of P - not bounded: P is one piece).
#   - 2 to 40 sub-folders each holding a rip log, with no tracks in P (DSC-14: a set by its discs'
#     IDs, whatever the folders' names - "COCY 9329 unknown pleasures": P is one piece).
#   - neither when audio lies deeper than P's sub-folders (a folder of numbered categories,
#     "1.lossylosses/Artist/Album"): no set of P can hold it, and P's sub-folders are read in turn.
# Every other sub-folder is a piece of its own, read the same way in turn; its albums are the
# whole scan's, and come out as soon as no piece read later can hold an album before them.
_CORE = "\0core"


def _name_blocks(d: Path) -> bool:
    """P's name makes P one album of its sub-folders: a box, volumes, a twofer, a disc range."""
    return bool(box_cd_count(d.name) or ma.named_volume_count(d.name) or _DISC_RANGE.match(d.name)
                or _TITLE_JOIN.search(_bare_name(d.name)))


def _disc_like(d: Path, c: str) -> bool:
    """Sub-folder C of D may be one of D's discs or versions (its owner D)."""
    sub = d / c
    return bool(mc.version_layout(c) or _DISC_RANGE.match(c) or is_disc_dir(sub) or box_part_disc(sub) is not None)


def _walk_into(found: dict, top: Path, sc: _Scan) -> None:
    for dirpath, dirs, names in os.walk(top):
        audio = sc.read(dirpath, dirs, names)
        if audio:
            found[Path(dirpath)] = audio


def _unit_of(eng, path, sc, own, roots) -> list[Group]:
    """The albums of OWN's tracks (folder, its audio files) and every folder below ROOTS, together."""
    found = {}
    if own is not None and own[1]:
        found[own[0]] = own[1]
    for r in sorted(roots):
        _walk_into(found, r, sc)
    return _group_unit(eng, path, found, sc) if found else []


def _album_like(sc, folder: Path) -> bool:
    """DSC-11: FOLDER is shaped as an album's own folder, not an artist's: it holds music at its
    top or in disc folders ("Disc 02/", "CD1/") - never a folder of album folders ("Neil Young
    [FLAC]/1970 - Album/"), whatever its name says."""
    got = sc.listed(folder)
    if not got:
        return False
    dirs, audio, _names = got
    return bool(audio) or any(_disc_like(folder, x) for x in dirs)


def _own_roots(prof) -> set:
    """DSC-11: the profile's own folders themselves - its library (filing roots) and watched
    folders - real paths: never the parent of one release's album folders."""
    try:
        import profiles
        roots = {os.path.realpath(os.path.expanduser(str(r))) for r in
                 profiles.filing_roots(getattr(prof, "data", prof)) if r}
        roots |= {os.path.realpath(os.path.expanduser(str(x.get("path"))))
                  for x in (prof.get("sources") or []) if isinstance(x, dict) and x.get("path")}
    except Exception:
        roots = set()
    return roots


def set_sibling_roots(prof, by_root, tied=()) -> dict:
    """DSC-10/DSC-11: the albums of one look-up by the folder each is read from (BY_ROOT, {root:
    [album keys]}: the app reads a folder added to its list from that folder), with the albums
    whose album folders are siblings a release may join - their names one release's
    (one_release_pairs; an album-named parent's titled discs, titled_disc_set), or each beginning
    with its own number or disc word (DSC-10's numbered folders, release_set_shape) - read
    from their common parent when they were read from different folders: planned from their
    own folders, nothing is below them to join, while a plan of the parent joins them (each
    stays its own album unless the release proves them one: Engine.identify_all decides, as
    always). Only the names are asked here (no folder is read); never a parent that is the
    profile's library or a watched folder (_own_roots), as _one_release_units. Only albums read
    from their own album folder itself (added one by one) are moved: one read from a folder of
    more albums keeps it (its MOV-4 claims with them, MOV-3's folder you named). The caller
    asks siblings_kept before planning them so. TIED: pairs of folders a release holds together by
    content (the app's rows' SET-0 set_kept sibling, decision 52), joined as names join them.
    Returns {root: [keys]}."""
    move = {k: str(parent) for parent, keys in _sibling_clusters(prof, by_root, tied) for k in keys}
    if not move:
        return by_root
    out = {}
    for r, ks in by_root.items():
        for k in ks:
            out.setdefault(move.get(k, r), []).append(k)
    return out


def set_mates(prof, chosen_roots, listed_roots, tied=()) -> set:
    """DSC-11 / SET-0 (decision 52): the keys of LISTED_ROOTS ({root: [keys]}, the app's other rows,
    each read from the folder it was added from) that set_sibling_roots would read from one parent
    with a key of CHOSEN_ROOTS (the rows asked for) - one release may join them, by their names or
    by TIED: looked up apart, each is planned without the other (kept where it is, its other discs
    "missing"), so they are looked up together. A listed row read from a folder a chosen one is read
    from is none (that folder is read as it is). Only the names are asked (no folder is read)."""
    chosen = {k for ks in chosen_roots.values() for k in ks}
    by_root = {r: list(ks) for r, ks in chosen_roots.items()}
    for r, ks in listed_roots.items():
        if r not in chosen_roots:
            by_root.setdefault(r, []).extend(k for k in ks if k not in chosen)
    out = set()
    for _parent, keys in _sibling_clusters(prof, by_root, tied):
        if chosen & set(keys):
            out |= set(keys) - chosen
    return out


def _sibling_clusters(prof, by_root, tied=()) -> list:
    """set_sibling_roots' sets: [(parent, keys)], the albums of BY_ROOT one release may join read
    from their parent PARENT."""
    folder_of = {k: Path(str(k).split("|", 1)[0]) for ks in by_root.values() for k in ks if k}
    root_of = {k: r for r, ks in by_root.items() for k in ks}
    by_parent = {}
    for k, d in folder_of.items():
        if d.parent != d and os.path.realpath(str(root_of[k])) == str(d) and len(by_root[root_of[k]]) == 1:
            by_parent.setdefault(d.parent, {}).setdefault(d.name, []).append(k)
    own, out = None, []
    for parent, names in by_parent.items():
        if len(names) < 2:
            continue
        up = {n: n for n in names}

        def top(n):
            while up[n] != n:
                up[n] = up[up[n]]
                n = up[n]
            return n
        for x, y in one_release_pairs(list(names)):
            up[top(y)] = top(x)
        for x, y in tied:                                    # (SET-0: held together by content)
            x, y = Path(os.path.realpath(str(x))), Path(os.path.realpath(str(y)))
            if x.parent == parent == y.parent and x.name in names and y.name in names:
                up[top(y.name)] = top(x.name)
        if titled_disc_set(parent.name, names):              # (DSC-11: "2016 - Title/The Album", "/The Story")
            for n in names:
                up[top(n)] = top(min(names))
        lead = {n: _LEAD_NUMBER.match(n) for n in names}
        numbered = [n for n in names if lead[n]]
        if 2 <= len(numbered) <= SET_TRIAL_MAX_DISCS and \
                len({int(lead[n][1]) for n in numbered}) == len(numbered):     # (DSC-10: each number once)
            for n in numbered:
                up[top(n)] = top(numbered[0])
        clusters = {}
        for n in names:
            clusters.setdefault(top(n), []).append(n)
        for ms in clusters.values():
            keys = [k for n in ms for k in names[n]]
            if len(ms) < 2 or len(ms) > SET_TRIAL_MAX_DISCS or len({root_of[k] for k in keys}) < 2:
                continue
            if own is None:
                own = _own_roots(prof)
            if os.path.realpath(str(parent)) in own:
                continue
            out.append((parent, keys))
    return out


def siblings_kept(eng, parent, keys, meta=None) -> bool:
    """DSC-10/DSC-11 (set_sibling_roots): a scan of PARENT, within the folders of KEYS only,
    still finds each of KEYS as an album of its own - never when it makes them one album there
    ("Box/Disc 01" and "Box/Disc 02" one album's discs, DSC-1; versions "2.0/", "5.1/"; "CD1/",
    "CD2/"): then a look-up from PARENT would find none of the albums listed, and each is looked
    up from its own folder, as listed."""
    folders = sorted({str(k).split("|", 1)[0] for k in keys})
    try:
        with ex.meta_memo(meta, False) if meta is not None else contextlib.nullcontext():
            groups = list(_albums_iter(eng, parent, (), within=folders)) if eng._own_scan() else \
                list(eng.albums_in(Path(parent)))
    except Exception:
        return False
    return set(keys) <= {group_key(g.folder, g.files) for g in groups}


def _one_release_units(eng, sc, d: Path, names) -> list:
    """DSC-11: the sub-folders of D read together because a release may join them
    (one_release_pairs): album-like folders only (_album_like), never in a watched folder, a
    library or the profile's own folders themselves (their artist folders: "Neil Young" and
    "Neil Young & Crazy Horse" are two artists), clusters of SET_TRIAL_MAX_DISCS at most (a
    larger one is read as before, and logged)."""
    pairs = one_release_pairs(names)                 # (first: most folders' names pair with none)
    if not pairs and _ALBUM_FOLDER_NAME.match(d.name) and 2 <= len(names) <= SET_TRIAL_MAX_DISCS:
        # (DSC-11: the discs of an album folder named by their own titles - titled_disc_set; its
        # name and size asked first, so an artist's folder at a library root lists nothing more)
        got = sc.listed(d)
        if got and not got[1]:
            kids = sorted(n for n in names if _album_like(sc, d / n))
            if titled_disc_set(d.name, kids):
                pairs = [(kids[0], k) for k in kids[1:]]
    if not pairs:
        return []
    if os.path.realpath(str(d)) in _own_roots(eng.profile):
        return []
    like = {}

    def ok(c):
        if c not in like:
            like[c] = _album_like(sc, d / c)
        return like[c]
    up = {}

    def top(c):
        up.setdefault(c, c)
        while up[c] != c:
            up[c] = up[up[c]]
            c = up[c]
        return c
    for a, b in pairs:
        if ok(a) and ok(b):
            up[top(b)] = top(a)
    clusters = {}
    for c in up:
        clusters.setdefault(top(c), []).append(c)
    out = []
    for ms in clusters.values():
        if len(ms) > SET_TRIAL_MAX_DISCS:
            (eng._logger() if hasattr(eng, "_logger") else logging.getLogger(__name__)).info(
                "%s: %d folders whose names may be one release's (%s ...): more than %d, each read as before",
                d, len(ms), ", ".join(sorted(ms)[:3]), SET_TRIAL_MAX_DISCS)
            continue
        if len(ms) > 1:
            out.append(sorted(ms))
    return out


_CAT_SERIES = re.compile(r"([A-Za-z]{2,6})[ -]?\d{3,6}(?:\b|_)")


def _audio_below_kids(d: Path, kids, sc: _Scan) -> bool:
    """PRF-3: an audio file inside a sub-folder of one of D's sub-folders KIDS (two levels below D
    or deeper), as the scan reads them (sc.read: its skipped folders left out). The walk stops at
    the first one found - a folder of categories or artists is told at its first album."""
    for c in kids:
        top = os.path.join(d, c)
        for dirpath, dirs, names in os.walk(top):
            audio = sc.read(dirpath, dirs, names)
            if audio and dirpath != top:
                return True
    return False


def _no_set_of_kids(d: Path, kids, sc: _Scan) -> bool:
    """PRF-3: no set of D's sub-folders can be formed - D's name says no box (DSC-20's noted set
    may hold parts one level deeper) and audio lies deeper than its sub-folders (DSC-10, DSC-14)."""
    return not says_box(d.name) and not _ALBUM_FOLDER_NAME.match(d.name) and _audio_below_kids(d, kids, sc)


def _rip_logged_kids(d: Path, kids) -> bool:
    """PRF-3 / DSC-14: 2 to SET_DISCID_MAX_DISCS sub-folders of D, all named by one catalogue
    series first ("COCY 9329 unknown pleasures" .. "COCY 9332 substance"), each holding a rip log
    of its own - discs a disc-ID look-up may join - so D is read as one piece. Only the names are
    listed, no log read."""
    if not 2 <= len(kids) <= SET_DISCID_MAX_DISCS:
        return False
    # (only folders named by one catalogue series, "COCY 9329 ..", "COCY 9330 ..": the names first,
    # so an artist's folder of albums is never listed here)
    series = {m[1].upper() if m else None for m in (_CAT_SERIES.match(c) for c in kids)}
    if len(series) != 1 or None in series:
        return False
    for c in kids:
        try:
            names = os.listdir(os.path.join(d, c))
        except OSError:
            return False
        if not any(n.lower().endswith(".log") for n in names):
            return False
    return True


def _plan_folder(eng, path, sc, d: Path, got):
    """PRF-3: how folder D (its listing GOT) is read. None: as one piece with everything below
    it. Else (its core's albums, its core sub-folders, [(first sub-folder, [the sub-folders read
    together])] in order - one alone is planned in turn)."""
    dirs, audio, _names = got
    kids = [c for c in dirs if not os.path.islink(os.path.join(d, c))]   # (a linked folder: never walked)
    if not kids or _name_blocks(d):
        return None
    # (PRF-3: a set by its release or its disc IDs needs every audio folder below D to be one of
    # its sub-folders - release_set_shape, disc_id_set_shape - so audio deeper down, "1.lossy/
    # Artist/Album" beside "2.extreme/...", rules both out: D's sub-folders are read in turn. Not
    # when D's name says box: DSC-20's set its notes list may hold parts deeper, "Bonus/...")
    if not audio and sum(1 for c in kids if _LEAD_NUMBER.match(c)) >= 2 and not _no_set_of_kids(d, kids, sc):
        return None                                  # (DSC-10 may join them: not bounded)
    if not audio and _rip_logged_kids(d, kids) and not _no_set_of_kids(d, kids, sc):
        return None                                  # (DSC-14 may join them by their disc IDs)
    if not audio and _ALBUM_FOLDER_NAME.match(d.name) and \
            SET_TRIAL_MAX_DISCS < len(kids) <= SET_DISCID_MAX_DISCS and not _no_set_of_kids(d, kids, sc):
        return None                                  # (DSC-22 may join them: an album-named folder's
                                                     # albums - 8 or fewer are DSC-11's, read together)
    if not audio and kids_one_release(d, kids):
        return None                                  # (SET-1 may join them, whatever their names:
                                                     # a release of the index holds two of them)
    up = {c: c for c in kids}
    up[_CORE] = _CORE

    def top(c):
        while up[c] != c:
            up[c] = up[up[c]]
            c = up[c]
        return c

    def join(a, b):
        a, b = top(a), top(b)
        if a != b:
            if b == _CORE:
                a, b = b, a
            up[b] = a
    stems, discs = {}, set()
    for c in kids:
        if _disc_like(d, c):
            discs.add(c)
            join(_CORE, c)
            continue
        sd = sibling_disc(d / c)
        if sd is not None:
            s = mc.fold(sd[0])
            if s in stems:
                join(stems[s], c)                    # (DSC-1)
            else:
                stems[s] = c
    for n in kids:                                   # (deluxe_sibling's own match: re.I)
        if "deluxe" in n.casefold():
            for c in kids:
                if c != n and ma.deluxe_named(c, n):
                    join(c, n)
    # DSC-11: album folders whose names may be one release's are read together (a release may
    # join them: _one_release_groups)
    for ms in _one_release_units(eng, sc, d, [c for c in kids if c not in discs]):
        for c in ms[1:]:
            join(ms[0], c)
    members = {}
    for c in kids:
        members.setdefault(top(c), []).append(c)
    core = members.pop(_CORE, [])
    core_groups = []
    if audio or core:
        keys = {}
        found = {d: audio} if audio else {}
        for c in core:
            _walk_into(found, d / c, sc)
        core_groups = _group_unit(eng, path, found, sc, keys) if found else []
        mine = keys.get(d) or set()
        if len(mine) == 1 and next(iter(mine))[0] == "tags":
            return None                              # (an album below tagged as D's own is D's)
    parts = sorted((ms[0], ms) for ms in members.values())
    return core_groups, set(core), parts


def _scan_from(eng, path, sc, d: Path, got=None):
    """PRF-3: the albums below D (PATH, or a folder planned on its own), in albums_in's order,
    each as soon as nothing read later can come before it."""
    got = got if got is not None else sc.listed(d)
    if got is None:
        return
    with ex.meta_memo():                             # (D's core read once, also when D is one piece)
        plan = _plan_folder(eng, path, sc, d, got)
        whole = _unit_of(eng, path, sc, (d, got[1]), [d / c for c in got[0]
                                                      if not os.path.islink(os.path.join(d, c))]) \
            if plan is None else None
    if plan is None:
        yield from whole
        return
    core_groups, _core, parts = plan
    pending, n = [], 0
    for g in core_groups:
        heapq.heappush(pending, (g.folder, n, g))
        n += 1
    for first, ms in parts:
        here = d / first
        while pending and pending[0][0] < here:
            yield heapq.heappop(pending)[2]
        if len(ms) == 1:
            yield from _scan_from(eng, path, sc, here)
            continue
        with ex.meta_memo():
            gs = _unit_of(eng, path, sc, None, [d / c for c in ms])
        for g in gs:
            heapq.heappush(pending, (g.folder, n, g))
            n += 1
    while pending:
        yield heapq.heappop(pending)[2]


def _within_pieces(eng, path: Path, within, sc: _Scan):
    """PRF-3: what to read for the albums inside the folders WITHIN, as a scan of PATH has them:
    [(kind, folder, sub-folders)] - "all": everything below the folder (one planned on its own,
    or the piece holding the folder dropped), "core": a folder's core, "unit": sub-folders read
    together. Only the folders on the way down
    are listed, and the core of each (its own tracks, its disc folders) read. None: the whole
    scan (a folder holding PATH). A folder outside PATH or never looked into holds none."""
    rp = os.path.realpath(str(path)).rstrip(os.sep)
    plans, out = {}, []
    for w in within:
        rw = os.path.realpath(str(w))
        if rp == rw.rstrip(os.sep) or rp.startswith(rw.rstrip(os.sep) + os.sep):
            return None
        if not rw.startswith(rp + os.sep):
            continue
        d, piece = path, None
        for part in rw[len(rp) + 1:].split(os.sep):
            if d not in plans:
                got = sc.listed(d)
                with ex.meta_memo():
                    plans[d] = (got, _plan_folder(eng, path, sc, d, got) if got is not None else None)
            got, plan = plans[d]
            if got is None:
                break
            if plan is None:
                piece = ("all", d, ())                   # (the piece holding it: all below d)
                break
            core_groups, core, parts = plan
            if part not in got[0] or os.path.islink(d / part):
                break                                # (never looked into: no album of it)
            if part in core:
                piece = ("core", d, ())
                break
            ms = next(ms for _f, ms in parts if part in ms)
            if len(ms) > 1:
                piece = ("unit", d, tuple(ms))
                break
            d = d / part
        else:
            piece = ("all", d, ())
        if piece is not None and piece not in out:
            out.append(piece)
    whole = [p[1] for p in out if p[0] == "all"]
    keep = [p for p in out if not any(w == p[1] and p[0] != "all" or w in p[1].parents for w in whole)]
    return keep, plans


def _albums_iter(eng, path, skip=(), within=None, walked=None):
    """Engine.albums_iter. walked: a list given is told each folder read whole (the scan's own
    path, or the folders read for WITHIN)."""
    path = Path(os.path.abspath(Path(path).expanduser()))  # plans and journals hold absolute paths
    getattr(eng, "__dict__", {}).pop("_set_memo", None)   # (DSC-10: the sets as this scan finds them)
    if path.is_file():
        if walked is not None:
            walked.append(path)
        yield Group(path.parent, [path], [], single=True)
        return
    sc = _Scan(eng, skip)
    got = None if within is None else _within_pieces(eng, path, within, sc)
    if got is None:
        if walked is not None:
            walked.append(path)
        yield from _scan_from(eng, path, sc, path)
        return
    pieces, plans = got
    # (albums_in's order, by album folder: each piece's albums lie at or below its folder d, so
    # the pieces are read in d's order and an album comes out as soon as no piece left can hold
    # one before it - several folders dropped are listed as each is read, not all at the end)
    pending, n = [], 0
    for kind, d, ms in sorted(pieces, key=lambda p: p[1]):
        while pending and pending[0][0] < d:
            yield heapq.heappop(pending)[2]
        if kind == "all":
            if walked is not None:
                walked.append(d)
            gs = _scan_from(eng, path, sc, d, plans.get(d, (None,))[0])
        elif kind == "core":
            if walked is not None:
                walked.extend(d / c for c in plans[d][1][1])
            gs = plans[d][1][0]
        else:
            if walked is not None:
                walked.extend(d / c for c in ms)
            with ex.meta_memo():
                gs = _unit_of(eng, path, sc, None, [d / c for c in ms])
        for g in gs:
            heapq.heappush(pending, (g.folder, n, g))
            n += 1
    while pending:
        yield heapq.heappop(pending)[2]


def _albums_whole(eng, path, skip=()) -> list[Group]:
    """albums_in as one unit: every folder below PATH read first, then grouped at once (the
    scan before PRF-3; what its units must add up to)."""
    path = Path(os.path.abspath(Path(path).expanduser()))
    getattr(eng, "__dict__", {}).pop("_set_memo", None)
    if path.is_file():
        return [Group(path.parent, [path], [], single=True)]
    sc, found = _Scan(eng, skip), {}
    for dirpath, dirs, names in os.walk(path):
        audio = sc.read(dirpath, dirs, names)
        if audio:
            found[Path(dirpath)] = audio
    return _group_unit(eng, path, found, sc) if found else []


def _albums_of_keys(eng, path, keys, skip=()) -> list[Group]:
    """PRF-4: the albums of a scan of PATH that a look-up of KEYS (group_key()s, as List first
    listed them) needs: those of the folders holding them only (albums_iter within), each read
    again now - nothing is taken from the listing, so a folder changed since is read as it is.
    A key not among them: only the folder above a changed album's, never the whole scan (SPD-17)."""
    keys = {k for k in keys if k}
    folders = sorted({k.split("|", 1)[0] for k in keys})
    root = os.path.abspath(Path(path).expanduser())
    real_root = os.path.realpath(root)             # (keys hold real paths: group_key)
    if keys and not Path(root).is_file():
        groups = list(_albums_iter(eng, path, skip, within=folders))
        have = {group_key(g.folder, g.files) for g in groups}
        # SPD-17: a key not among them is an album changed since it was listed - its folder,
        # read above, holds what it is now (proposals) - or gone: applied beside the look-up
        # (APL-1), its files renamed and moved, its folder no more. Neither is found by reading
        # the whole of PATH (a key names its folder and files): that read the whole library
        # root, 2,834 artists over a network share, hours with every look-up worker waiting
        # behind it. Only the folder above a changed album's, still there, is read again (its
        # sibling folders joined or parted: DSC-10) - never PATH itself
        near = sorted({os.path.dirname(f) for k in keys - have for f in [k.split("|", 1)[0]]
                       if os.path.isdir(f)} - set(folders))
        near = [d for d in near if os.path.realpath(d).startswith(real_root + os.sep)]
        if near:
            for g in _albums_iter(eng, path, skip, within=near):
                if group_key(g.folder, g.files) not in have:
                    have.add(group_key(g.folder, g.files))
                    groups.append(g)
        return groups
    # (no keys: a look-up of all PATH holds - its whole scan)
    # (the engine's own whole scan, never eng.albums_in: in plan_each that is the look-up's
    # stand-in, which reads through this function - a key not found asked it again and again,
    # "maximum recursion depth exceeded" one album at a time, a deadlock with several at once)
    return list(_albums_iter(eng, path, skip))


def _group_unit(eng, path: Path, found: dict, sc: "_Scan", keys_out=None) -> list[Group]:
    """The albums of FOUND ({folder: its audio files}, in the order the scan read them): one
    piece of a scan of PATH (_scan_from), or all its folders at once (_albums_whole). keys_out:
    a dict given is told each album folder's album keys (own_key: _plan_folder)."""
    # each audio folder's album folder: a disc folder belongs to its parent; a folder
    # inside an album's folder belongs to that album (a bonus disc filed inside it, as
    # match_albums._owners has it) only when both are tagged as that same album -
    # otherwise it is an album of its own
    metas = ex.read_many(f for fs in found.values() for f in fs)           # (each file opened once)
    # (a version folder, "2.0/" beside "5.0/", too: the set's folder names the release)
    sets = {}

    def version_of(d):
        if not mc.version_layout(d.name):
            return False
        if d.parent not in sets:
            sets[d.parent] = version_dirs(d.parent, metas, sc.skips)
        return d in sets[d.parent]
    # (DSC-3: "CD02-03 .../Part 1" too - a part of a disc-range folder is one of its discs)
    disc = {d: d != path and (is_disc_dir(d) or version_of(d) or box_part_disc(d) is not None) for d in found}
    owner_of = {d: (d.parent if disc[d] else d) for d in found}
    for d in found:          # ("Album/Disc 02/5.1/": versions filed inside a disc folder)
        if disc[d] and version_of(d) and owner_of[d] != path and is_disc_dir(owner_of[d]):
            owner_of[d] = owner_of[d].parent
    # DSC-3: the box holding the disc-range folders ("Box (16CD)/CD02-03 .../Part 1"
    # beside "CD01 1974 First Album"): its parts are its discs when the whole set is one
    # box by DSC-2 (one album artist, each disc's own disc number, the parts' agreeing with
    # the range) - else each range folder stays an album of its own
    boxes = {owner_of[d].parent for d in found if box_part_disc(d) is not None and owner_of[d] == d.parent}
    for box in sorted(boxes):
        if box != path and path not in box.parents:
            continue                                 # (only the range folder was asked for)
        parts = [d for d in found if owner_of[d] == box or
                 (box_part_disc(d) is not None and owner_of[d] == d.parent and d.parent.parent == box)]
        fs = [f for d in parts for f in found[d]]
        if _one_box(box, fs, album_keys(fs, box, metas), metas):
            for d in parts:
                owner_of[d] = box
    # DSC-5 (BOX-1): a box set's folder naming its CD count, its discs in folders named as
    # albums ("01. (1980) - Kenso ...", "CD4-5. 2005. Ca Ira (2CD, ...)/CD1"), each tagged as
    # its disc of the box: the box is one album (numbered_box), never each folder an album of
    # its own matched to the standalone release of that disc - only when the box folder
    # itself is planned (or a folder above it)
    whole_boxes = set()
    near = {a for d in found for a in (d.parent, d.parent.parent)
            if (a == path or path in a.parents) and box_cd_count(a.name)}
    # DSC-6: a twofer's folder named after the albums it holds, joined ("The Stranger & An
    # Innocent Man"): the set they were issued in, numbered as the release found lists it
    # DSC-9: a folder of a set's volumes ("Volume 1", "Volume 2") that its name says it holds
    # (each parent once: a library's every album folder asks of its artist's folder)
    parents = {d.parent for d in found if (d.parent == path or path in d.parent.parents) and d.parent != d}
    # DSC-13: a folder whose name says it is a set ("14 CD Box Set"), its disc folders each tagged
    # as an album of its own, every other sign agreeing (said_set)
    said = {}
    named = set()
    noted = set()                                    # DSC-20: the sets its own notes list (noted_set)
    for b in parents:
        if titled_box(b, found, metas) or volume_set(b, found, metas):
            named.add(b)
        else:
            got = said_set_dirs(b, found, metas)                                         # DSC-13
            if not got:
                got = noted_set(b, found, metas)                                         # DSC-20
                if got:
                    noted.add(b)
            if got:
                named.add(b)
                said[b] = set(got)                   # (DSC-13: a stray album beside the box stays its own)
    # DSC-20: a set whose notes list its parts, some one level deeper ("Bonus/<date> - ..."): its
    # folder is the parent of a parent - asked of too when none of its parts sits at its root
    for b in {d.parent.parent for d in found if d.parent.parent != d.parent}:
        if b in parents or b in named or not (b == path or path in b.parents):
            continue
        got = noted_set(b, found, metas)
        if got:
            named.add(b)
            noted.add(b)
            said[b] = set(got)
    for box in sorted(near | named, key=lambda a: len(a.parts)):
        if any(b in box.parents for b in whole_boxes) or not (
                numbered_box(box, found, metas) or box in named or cd_split_box(box, found)):
            continue
        if eng._box_part_left_out(box, [d for d in found if box in d.parents], path):
            continue                                 # (a disc you excluded or ignored: no box)
        whole_boxes.add(box)
        for d in found:
            if box in d.parents and (box not in said or d in said[box]):
                owner_of[d] = box
    own_key = {}
    for d in found:
        own_key.setdefault(owner_of[d], []).extend(found[d])
    own_key = {o: set(album_keys(fs, o, metas).values()) for o, fs in own_key.items()}
    if keys_out is not None:
        keys_out.update(own_key)
    folders = {}
    for d in sorted(found):
        owner = owner_of[d]
        keys = own_key.get(owner, set())
        up = owner.parent
        while up == path or path in up.parents:      # (the named folder itself too: "run Album")
            if up in own_key and len(keys) == 1 and next(iter(keys))[0] == "tags" and own_key[up] == keys:
                owner = up
            up = up.parent
        folders.setdefault(owner, []).extend(found[d])
    groups = []
    for folder in sorted(folders):
        files = folders[folder]
        if eng.profile.excluded_path(folder, named=[path]):
            continue
        by_album = {}
        keys = album_keys(files, folder, metas)
        for f in files:
            by_album.setdefault(keys[f], []).append(f)
        tagged = [k for k in by_album if k[0] == "tags"]
        spans_discs = len({f.parent for f in files}) > 1
        if len(by_album) > 1 and spans_discs and len(tagged) <= 1:
            by_album = {(tagged or [("folder", str(folder))])[0]: files}   # one disc set, partly tagged
        elif len(by_album) > 1 and sets.get(folder) and _one_album_titled(by_album):
            by_album = {tagged[0]: files}            # versions of one disc tagged apart ("[HD]")
        elif len(by_album) > 1 and (folder in whole_boxes or _one_box(folder, files, keys, metas)):
            by_album = {tagged[0]: files}                                  # DSC-2, DSC-5
        elif len(by_album) > 1 and spans_discs and (numbered_disc_set(folder, files, keys, metas)
                                                    or same_title_disc_set(folder, files, keys, metas)) \
                and not eng._box_part_left_out(folder, sorted({f.parent for f in files}), path):
            by_album = {tagged[0]: files}                                  # DSC-7, DSC-2b
        elif len(by_album) > 1 and tagged and spans_discs and (one := _disc_dirs_one_release(folder, files)):
            # SET-1 (F2): its disc folders, each tagged as an album of its own, one release's discs
            # by their lengths - one album; anything else in the folder (a "Bonus") as it is tagged
            discs = set(one)
            rest = {}
            for f in files:
                if f.parent not in discs:
                    rest.setdefault(keys[f], []).append(f)
            by_album = {("index-set", str(folder)): [f for f in files if f.parent in discs], **rest}
        copies =_layer_copies(files, metas) if len(by_album) == 1 and folder not in whole_boxes else None
        if copies:
            # MED-22c: the CD layer's copy and SACD layers' copies of a disc filed side by side
            # ("Disc 01", "Disc 01 (SACD Stereo)"): each copy an album of its own, as filed
            mine = []
            for members, hold, label in copies:
                mine.append(Group(folder, members, [f for f in files if f not in members],
                                  single=len(members) == 1, layer_hold=hold, layer=label))
            groups += mine
            if 2 <= len(mine) <= SET_TRIAL_MAX_DISCS:
                # DSC-11: the copies of one release's discs and layers in one album folder (as a
                # move filed them) are one album again when each is matched for sure to it, no disc
                # or layer held twice (Engine._release_folders); else each stays its own album
                for g in mine:
                    g.siblings, g.set_folder, g.set_shape = mine, folder, "albums"
            continue
        if len(by_album) == 1:
            groups.append(Group(folder, files, [], single=len(files) == 1, box=folder in whole_boxes,
                                noted=folder in whole_boxes and folder in noted))
            continue
        for key, members in by_album.items():            # a mixed folder: one group per album
            others = [f for f in files if f not in members]
            if key[0] == "folder":                       # untagged leftovers: each on its own
                for m in members:
                    groups.append(Group(folder, [m], [f for f in files if f != m], single=True))
            else:
                groups.append(Group(folder, members, others, single=len(members) == 1))
    groups = _release_set_groups(eng, groups, found, metas, path)    # DSC-10
    groups = _index_set_groups(eng, groups, found, path)              # SET-1
    groups = _disc_sets(groups, metas)               # DSC-1
    if not (hasattr(eng.profile, "joins_deluxe") and not eng.profile.joins_deluxe()):
        groups = _with_deluxe(eng.profile, groups, path, sc.skip)
    return _one_release_groups(eng, groups, path)    # DSC-11


# notes told once for the run, never as each album's provider error (OCR, gnudb, fingerprints
# and the cover sources' keys are not providers an album needs)
RUN_NOTES = ("ocr", "gnudb", "acoustid", "fanart", "audiodb", "lastfm")


def ocr_note(mode, problems) -> str:
    """Why OCR is off for this run: the Setup notice of what is missing (Tesseract, pyzbar), else
    the problems found, as match_albums.ocr_problems says them."""
    told = [n for n in (rq.problem("tesseract"), rq.problem("pyzbar")) if n]
    return f"OCR is {mode}, but scans are not read. " + (" ".join(told) if told else "; ".join(problems))


def _skips_folder(name: str) -> bool:
    """A folder never looked into without a profile's own list: hidden ones and TagMender's own."""
    return name.startswith(".") or name == "_unresolved"


def web_genres(profile, cand) -> list:
    """A web album's genres as the profile's genres.web says: off - none; store - a shop's
    own genres (never Bandcamp's keywords, which name places and moods too); keywords - also
    Bandcamp's keywords."""
    import web_tag
    mode = ((profile.get("genres") if hasattr(profile, "get") else None) or {}).get("web", "store")
    if mode == "off" or (mode != "keywords" and cand.get("source") == "bandcamp"):
        return []
    return web_tag.genre_list(cand.get("genre"))


def gnudb_candidates(out, album) -> list:
    """GNU-1: [("gnudb", candidate)] - the gnudb entries the matcher found for a one-disc
    album, as web albums (engine._web): only an entry gnudb gives as an exact match for your
    disc's table of contents (not a fuzzy one), with your disc's track count, every track length agreeing with the rip's
    table of contents (match_albums.gnudb_fits), artist, title and a title for every track.
    Its track lengths are the entry's own; its page is gnudb.org's. Free text someone once
    typed in: never a release, so only Partial tags come of it (no release IDs, label,
    barcode, catalogue number or media)."""
    tocs = (album or {}).get("tocs") or {}
    tracks_in = (album or {}).get("tracks") or []
    # (one disc: one table of contents, and no file of another disc)
    if len(tocs) != 1 or len({t.get("disc") or 1 for t in tracks_in}) > 1:
        return []
    only = next(iter(tocs))
    import web_tag
    found = []
    for e in (out or {}).get("gnudb") or []:
        offsets = list(e.get("offsets") or [])
        if not (e.get("exact") and e.get("artist") and e.get("title") and offsets and e.get("seconds")
                and len(e.get("tracks") or []) == len(offsets) == len(tracks_in) and all(e["tracks"])
                and e.get("disc", only) == only):
            continue
        ends = offsets[1:] + [int(e["seconds"]) * 75]
        tracks = [{"title": t, "secs": (b - a) / 75, "num": k + 1, "disc": 1}
                  for k, (t, a, b) in enumerate(zip(e["tracks"], offsets, ends))]
        cat, discid = str(e.get("category") or ""), str(e.get("discid") or "")
        cand = web_tag._cand("gnudb", f"{cat}/{discid}",
                             f"https://gnudb.org/cd/{cat[:2]}{discid}" if cat and discid else "",
                             e["artist"], ma.gnudb_title(e), e.get("year") or "", genre=e.get("genre") or "",
                             tracks=tracks)
        cand["formats"] = {"cd"}             # (a CD's table of contents; never written as media)
        found.append(("gnudb", cand))
    return found


def _gnudb_titles_miss(album, cand, sc) -> str:
    """GNU-1: why a gnudb album's track titles do not confirm it ("" when they do): it must
    fit by the track lengths, and of your files that have a title, at least 80% must agree
    with its track's title, in order (a disc ID and lengths alone fit another album now and
    then; untitled files: the lengths decide)."""
    if sc.get("mode") != "lengths":
        return "gnudb's entry fits by its titles only, not its lengths"
    files, ct = album.get("tracks") or [], cand.get("tracks") or []
    titled = [(i, j) for i, j in sc.get("map") or [] if files[i].get("title")]
    agree = sum(1 for i, j in titled if mc.track_titles_agree(files[i]["title"], ct[j].get("title")))
    if titled and agree < 0.8 * len(titled):
        return f"only {agree} of gnudb's {len(titled)} track titles agree with your files'"
    return ""


def _refresh_days() -> int:
    """This computer's network.refresh_days (0: saved lookups are kept for ever)."""
    try:
        import app_settings
        v = app_settings.get("network.refresh_days", 0)
    except Exception:
        return 0
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def styles_into_genre(t: dict, most: int = 5) -> dict:
    """Discogs's styles as the Genre of a track nothing else gave one (genres.discogs_styles
    genre_if_none); DISCOGS_STYLE stays as it is."""
    if not [g for g in t.get("genre") or [] if g] and [s for s in t.get("discogs_style") or [] if s]:
        t["genre"] = [s for s in t["discogs_style"] if s][:max(1, int(most or 5))]
    return t


# Why a listing of the album could not be matched to your files (engine._known_from_own_tags)
_SHOW_DATE = re.compile(r"(?<!\d)(?:19|20)\d\d([-.])(?:0[1-9]|1[0-2])\1(?:0[1-9]|[12]\d|3[01])(?!\d)")
_NOT_COMPARABLE = re.compile(r"durations unavailable$|only \d+% of durations agree$|"
                             r"title similarity [\d.]+ < [\d.]+$|confidence [\d.]+ < [\d.]+$")

# LIV-2: a full date in a listing's title - year first (2017-12-31, a run of days 2009-12-30/31), or
# last (12/31/2017, 31.12.2017, a run of days 12/30-31/2009); a run's start written before the date
# itself (30-31.12.2009, 12/31-1/1/2010, 30.11.-1.12.2009) is read from the text just before it
_DATE_YEAR_FIRST = re.compile(r"(?<!\d)((?:19|20)\d\d)([-./])(\d{1,2})\2(\d{1,2})"
                              r"(?:\s*[-/&]\s*(\d{1,2})(?!\d))?(?!\d)")
_DATE_YEAR_LAST = re.compile(r"(?<!\d)(\d{1,2})[-./](\d{1,2})(?:-(\d{1,2}))?[-./]((?:19|20)\d\d)(?!\d)")
_RANGE_START = re.compile(r"(?<!\d)(\d{1,2})(?:[./](\d{1,2})\.?)?\s*[-–/&]\s*$")


def _date(y, m, d):
    """datetime.date(Y, M, D), None when there is no such day."""
    try:
        return datetime.date(y, m, d)
    except ValueError:
        return None


def _span(first, last) -> list:
    """[(FIRST, LAST)] when both are real days and FIRST is not after LAST, else []."""
    return [(first, last)] if first and last and first <= last else []


def _listed_dates(title) -> list:
    """LIV-2: each date or run of days TITLE names, as the (first day, last day) spans it can be
    (month or day first; a run's start later in the year than its end: the year before). A run
    read so replaces its last day's own readings; one naming no real day (13/13/2009) is left out."""
    title = str(title or "")
    out = []
    for m in _DATE_YEAR_FIRST.finditer(title):
        y, mo, d = int(m.group(1)), int(m.group(3)), int(m.group(4))
        day = _date(y, mo, d)
        run = _span(day, _date(y, mo, int(m.group(5)))) if m.group(5) else []
        out.append(run or _span(day, day))
    for m in _DATE_YEAR_LAST.finditer(title):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(4))
        run = []
        if m.group(3):                                   # (12/30-31/2009: month first, days 30 to 31)
            run += _span(_date(y, a, b), _date(y, a, int(m.group(3))))
        pre = _RANGE_START.search(title[:m.start()])
        if pre and not m.group(3):
            p, q = int(pre.group(1)), pre.group(2)
            for mo, d, month_first in ((a, b, True), (b, a, False)):    # (the end read both ways)
                end = _date(y, mo, d)
                if not end:
                    continue
                if q is None:                            # (30-31.12.2009: days of its month)
                    start = None if month_first else _date(y, mo, p)
                else:                                    # (12/31-1/1/2010, 30.11.-1.12.2009)
                    sm, sd = (p, int(q)) if month_first else (int(q), p)
                    start = _date(y, sm, sd)
                    start = _date(y - 1, sm, sd) if start and start > end else start
                run += _span(start, end)
        out.append(run or _span(_date(y, a, b), _date(y, a, b)) + _span(_date(y, b, a), _date(y, b, a)))
    return [g for g in out if g]


def _another_show(title, show_date: str) -> bool:
    """LIV-2: TITLE (a listing's) names at least one real date and none of its dates or runs of days
    can be SHOW_DATE (a _SHOW_DATE match, your show's): a show of the same name on another date. A
    title naming no real date, or one that can be your show's - a date or run holding it, or two
    dates or more with your show between the earliest and the latest - is not another show."""
    mine = _date(*(int(x) for x in re.split(r"[-.]", show_date)))
    dates = _listed_dates(title)
    if not dates or not mine:
        return False
    if any(a <= mine <= b for g in dates for a, b in g):
        return False
    if len(dates) > 1 and min(a for g in dates for a, _ in g) <= mine <= max(b for g in dates for _, b in g):
        return False                                     # (12/30/2009-1/1/2010: two dates around yours)
    return True


def own_tag_choices(t: dict, profile, path=None) -> dict:
    """One track's tags with the profile's own tag choices applied, whichever database gave
    them: Discogs styles into an empty Genre (genres.discogs_styles genre_if_none), Date
    holding the first release's date (dates.date_tag original; Original Date holds it too),
    the files' comments taken off (cleanup.comments remove), and the compilations group
    (compilations.apply: the various-artists name, the compilation flag and its extras; path
    is the file the tags are for)."""
    t = compilations.apply(dict(t), profile, path)
    if getattr(profile, "styles_fill_genre", None) and profile.styles_fill_genre():
        styles_into_genre(t, (profile.get("genres") or {}).get("max", 5))
    if getattr(profile, "date_holds_original", None) and profile.date_holds_original():
        first = [d for d in t.get("originaldate") or [] if d]
        if first:
            t["date"] = [first[0]]
    if ((profile.get("cleanup") if hasattr(profile, "get") else None) or {}).get("comments") == "remove" \
            and not t.get("comment"):
        # (cleanup.comments remove: a ripper's or a shop's comment is taken off)
        t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + ["comment"]))
    return t


class Engine:
    lookup_workers = 1      # albums plan_each looks up at once (Overview sets LOOKUP_WORKERS)

    def __init__(self, profile, *, http=None, dm=None, ocr=None, log=None, job=None, cache=None):
        self.profile = profile
        self._made_with = {"dm": dm, "ocr": ocr, "cache": cache}     # (a worker's Engine: _plan_each_at_once)
        # the profile's own Ignore/Skip rules, handed to the matcher with each album (never
        # through the process environment: the GUI and its watcher run several engines at once,
        # each for its own profile)
        self.rules = ex.load_rules(profile.name if profile.name != "default" else "")   # ("": never $TAGMENDER_PROFILE)
        self.job = job or logsetup.new_job_id()
        self.log = log or logsetup.setup("engine", job=self.job)
        # OCR of scans: True (--ocr, the GUI's "Read scans") forces it on; otherwise the
        # profile's "ocr": auto (folders with scans or a PDF), on or off
        self.ocr = "on" if ocr is True else ma.ocr_mode(profile.get("ocr", "auto") if ocr is None else ocr)
        self.notes = {}                           # provider -> why it is off for this run
        self.run_notes = {}                       # provider -> what happened during the run (said once)
        if self.ocr != "off":
            # OCR that cannot work is turned off: run anyway, each scan's empty reading would
            # be cached and the album never read again once tesseract is installed. The note
            # tells the user (the CLI prints it, the GUI shows it with the plan).
            problems = ma.ocr_problems()
            if problems:
                self.log.info("OCR is %s, but it is not ready, so scans are not read: %s",
                              self.ocr, "; ".join(problems))
                self.notes["ocr"] = ocr_note(self.ocr, problems)
                self.ocr = "off"
        self.ocr_images = 15
        # optional AI (AI-1): None unless this profile turns it on, a provider is set up with
        # your own key and its first-use sheet was accepted; it only adds clues to unsure albums
        try:
            import ai_assist
            self.ai = ai_assist.for_profile(profile)
        except Exception as exc:                          # (AI never stops a run)
            self.log.warning("AI assistance is off for this run: %s", exc)
            self.ai = None
        if self.ocr != "off":
            self._ocr_settings()
        cfg = profile.matcher_cfg(dict(mc.DEFAULT_CFG))
        # the tagger's preferred countries, release types and formats, read alike: the profile's
        # "tagger" entries and its own "matching" lists override them; follow_tagger_settings
        # off: no tagger file is read. The country order is the profile's (Profile.
        # preferred_countries): its own list, else the tagger's, else its automatic one - only
        # "none" leaves it empty, which turns the last tie-break between pressings off
        over, follow = profile.tagger_overrides(), profile.follows_tagger()
        countries = ma.picard_preferred_countries(overrides=over, follow_picard=follow)
        cfg["preferred_countries"] = profile.preferred_countries(countries) \
            if hasattr(profile, "preferred_countries") else countries or cfg["preferred_countries"]
        cfg.update(ma.picard_release_preferences(overrides=over, follow_picard=follow))
        try:
            import json
            cfg["artist_aliases"] = json.loads((ex.CONFIG_DIR / "rules.json").read_text()).get("artist_aliases") or {}
        except (OSError, ValueError):
            pass
        cfg["lengths_required"] = bool((self.profile.get("matching") or {}).get("extra_careful"))
        self.cfg = cfg
        gnudb_off = profile.provider_on("web", "gnudb") and ma.gnudb_problem()
        if gnudb_off:
            # not an error: the albums are identified without it, and the CLI/GUI tell it once
            self.notes["gnudb"] = gnudb_off
        self._note_fingerprints(ma.acoustid_mode(profile.get("acoustid")))
        # the Sources setting: a database it leaves out is not asked to identify at all
        self.source = profile.source()
        self.use_mb = profile.provider_on("musicbrainz") and profile.identifies_with("musicbrainz")
        # (the Discogs plugin switched off: as if the profile left Discogs out; not an album's error)
        self.use_discogs = (companions.discogs_on() and profile.provider_on("discogs")
                            and profile.identifies_with("discogs"))
        token = ""
        if self.use_discogs:
            try:
                token = credentials.get("discogs")
            except credentials.CredentialError:
                self.notes["discogs"] = "missing_credentials: " + rq.notice("discogs", state=rq.UNSAFE)
            if not token and "discogs" not in self.notes:
                self.notes["discogs"] = "missing_credentials: " + rq.notice("discogs", state=rq.NOT_SET)
            if not token:
                self.use_discogs = False
        self.token = token
        if dm is None and (self.use_discogs or token):
            try:
                dm = ma.load_plugin(str(companions.discogs_dir()))
            except SystemExit as exc:
                self.notes["discogs"] = f"Discogs plugin code not found: {exc}"
                self.use_discogs = False
        self.dm = dm
        if http is None:
            ex.STATE_DIR.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(cache or (ex.STATE_DIR / "cache.sqlite"), timeout=60)
            # (one pace per host for the whole process: the app's searches and versions sheet,
            # the watcher in the app, every Engine; match_albums.share_pace)
            http = ma.share_pace(ma.Http(db, cfg, token))
            days = _refresh_days()
            if days:
                # (a saved lookup older than this is asked again when its album is processed
                # again; never a background sweep)
                http.max_age = days * 86400
        self.http = http
        self._art = None

    def _note_mb_down(self, exc=None):
        """One note for the run when MusicBrainz is busy or not answering: what TagMender does
        meanwhile (carries on with Discogs when it can; else the albums are tried again later).
        Kept apart from self.notes, which become every later album's provider errors."""
        if "musicbrainz" in self.__dict__.setdefault("run_notes", {}):
            return
        kind = getattr(exc, "kind", "outage")
        busy = "busy" if kind == "rate_limited" else "not answering"
        if self.use_discogs and self._preferred() == "musicbrainz":     # HF-4
            self.run_notes["musicbrainz"] = (
                f"{kind}: MusicBrainz is {busy}. MusicBrainz is preferred in Sources: albums are tagged "
                "album-wide from Discogs meanwhile, never filed on it, and looked up again when MusicBrainz "
                "answers (HF-4).")
        elif self.use_discogs:
            self.run_notes["musicbrainz"] = (
                f"{kind}: MusicBrainz is {busy}. TagMender carries on with Discogs: albums Discogs proves are "
                "tagged from it; those only MusicBrainz can prove are left to try again later.")
        else:
            self.run_notes["musicbrainz"] = (
                f"{kind}: MusicBrainz is {busy}. Albums it would identify are left to try again later "
                "(with a Discogs token, TagMender carries on with Discogs meanwhile).")

    def _ocr_settings(self):
        """This computer's scan settings: which languages scans are read in (app_settings
        ocr.languages: automatic is English plus your language, of the packs installed) and
        how many scans an album has read (ocr.effort)."""
        import app_settings
        import subprocess
        try:
            have = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True,
                                  timeout=30).stdout.split()
        except Exception:
            have = []
        try:
            data = app_settings.load()
        except Exception:                             # (unreadable settings: the defaults)
            data = app_settings.DEFAULTS
        ma._LANGS = app_settings.ocr_languages(have, data)
        self.ocr_images = app_settings.ocr_images(data)

    def _note_fingerprints(self, mode):
        """One note for the run when fingerprints are wanted (always, or for unsure albums: the
        default) but fpcalc or the AcoustID application key is missing: which one, and where to set
        it. The albums carry on without fingerprints."""
        if mode == "off" or ma.fingerprint_ready():
            return
        lead = ("acoustid: always is set, but fingerprints are off (they need fpcalc and an AcoustID "
                "application key)." if mode == "always" else
                "Albums not identified for sure are not fingerprinted.")
        self.notes["acoustid"] = " ".join([lead] + [n for n in (rq.problem("fpcalc"), rq.problem("acoustid")) if n])

    def _note_art_keys(self):
        """One note for the run per cover source CoverUp would use that has no key (fanart.tv,
        TheAudioDB, Last.fm): said once, never as an album's error."""
        import artwork
        for cu in self._art or ():
            try:                          # a note: never a reason to lose the album's cover
                missing = cu.missing_keys() if isinstance(cu, artwork.CoverUp) else ()
            except Exception:
                missing = ()
            for name in missing:
                self.notes.setdefault(name, rq.problem(name) or rq.notice(name, state=rq.NOT_SET))

    # ---- what is in a path ------------------------------------------------
    def _web_sources(self):
        """The profile's web fallback sources (providers.web.sources), in its order."""
        web = ((self.profile.get("providers") or {}).get("web") or {}) if hasattr(self.profile, "get") else {}
        src = web.get("sources")
        return list(src) if isinstance(src, list) else None

    def albums_in(self, path, skip=()) -> list[Group]:
        """The albums below path; skip: folders not looked into at all (a library inside a
        watched folder: its tracks are never even opened). Every album of albums_iter."""
        return list(_albums_iter(self, path, skip))

    def albums_iter(self, path, skip=(), within=None):
        """albums_in's albums one at a time, in its order, each as soon as the folders it needs
        are read (PRF-3: _scan_from). within: only the folders these albums need are read -
        the albums inside these folders come out as albums_in(path) has them, beside the other
        albums of the folders read with them (a disc folder's album folder, a set's siblings)."""
        return _albums_iter(self, path, skip, within)

    def _logger(self):
        """The engine's log - or, for an engine made without one (a test's, by __new__), the
        module's logger: its look-ups still plan, their timing and failure lines logged."""
        return getattr(self, "log", None) or logging.getLogger("tagmender.engine")

    def _own_scan(self) -> bool:
        """albums_in is the engine's own (not a stand-in put in its place: plan_each's, a test's)."""
        return "albums_in" not in getattr(self, "__dict__", {}) and getattr(type(self), "albums_in", None) is _ALBUMS_IN

    def _box_part_left_out(self, box: Path, dirs, path) -> bool:
        """DSC-5: a folder of the box (one of its sub-folders, or a disc folder in one) that the
        profile's exclude_paths leave out, or that the rules' Ignore remembered (the watcher's
        ignored folders): the box is not one album - its other folders stay as they were, and
        what you left out is never tagged or filed with them."""
        return _left_out(self.profile, box, dirs, path)

    def _skipper(self):
        """The profile's Skip These Folders (its folder_skipper), as albums_in reads folders."""
        return self.profile.folder_skipper() if hasattr(self.profile, "folder_skipper") else _skips_folder

    def _accepts(self, tier: str) -> bool:
        """identification.accept lets an album of this tier be tagged (Profile.accepts)."""
        return self.profile.accepts(tier) if hasattr(self.profile, "accepts") else True

    def _outside(self, g: Group) -> list:
        """Audio files below the group's folder that are not the group's own: a loose track's
        neighbours in a library root, another album nested inside this one, folders the
        grouping skips - and, when deluxe folders are not joined (grouping.join_deluxe_folders
        off), the "(Deluxe Edition)" folder next to it, which the matcher would read with it.
        Identification and the plan never see them."""
        mine = {str(f) for f in g.files}
        tops = [g.folder]
        if hasattr(self.profile, "joins_deluxe") and not self.profile.joins_deluxe():
            sib = ma.deluxe_sibling(g.folder)
            if sib:
                tops.append(Path(sib))
        out = []
        for top in tops:
            for dirpath, _dirs, names in os.walk(top):
                for n in names:
                    p = os.path.join(dirpath, n)
                    if Path(n).suffix.lower() in ex.AUDIO_EXT and p not in mine:
                        out.append(Path(p))
        return out

    # ---- identification ------------------------------------------------------
    def forced_for(self, g: Group, alone: bool = True):
        """The release the user chose for this album: force maps an album folder to a link (for
        the folder's only album), or to {"ref": link, "files": [the album's files]} - or a list
        of those, one per album of a folder holding several. A choice is this album's when it
        names files of it (the album's files as the plan listed them: its second copies, or
        its copies of a copy profile, may be missing; the most files in common wins)."""
        c = self._choice_for(g, alone)
        return c.get("ref") if isinstance(c, dict) else c

    def _choice_for(self, g: Group, alone: bool = True):
        """forced_for's choice as it was given: a link, or the dict naming the album's files."""
        v = (getattr(self, "force", None) or {}).get(os.path.realpath(str(g.folder)))
        if isinstance(v, (dict, list)):
            mine = {os.path.realpath(str(f)) for f in g.files}
            best, most = None, 0
            for c in ([v] if isinstance(v, dict) else v):
                if not isinstance(c, dict) or not c.get("ref"):
                    continue
                n = len(mine & {os.path.realpath(str(f)) for f in c.get("files") or []})
                if n > most:
                    best, most = c, n
            return best
        return v if v and alone else None

    @staticmethod
    def _chosen_files(g: Group, choice) -> Group:
        """The album the choice is for: one version of a folder holding two ("only" set, the
        report's Apply This Release on a split's version) is its own files, the other version
        left out; any other choice is for the whole album (its second copies included)."""
        if not (isinstance(choice, dict) and choice.get("only")):
            return g
        named = {os.path.realpath(str(f)) for f in choice.get("files") or []}
        fs = [f for f in g.files if os.path.realpath(str(f)) in named]
        return Group(g.folder, fs) if fs else g

    def identify(self, g: Group) -> planmod.Proposal:
        disc = self._tagged_disc(g)
        # (a release chosen for one disc of it: its row is the disc folder's - IDM-1, _per_disc)
        own = Group(disc, list(g.files)) if disc is not None and self._choice_for(
            Group(disc, list(g.files)), getattr(self, "_alone", True)) else g
        choice = self._choice_for(own, getattr(self, "_alone", True))
        ref = choice.get("ref") if isinstance(choice, dict) else choice
        self._last_out = None
        self._best_of = {}               # (OUT-2: the answers of this album's look-ups only)
        if ref:
            prop = self._forced(self._chosen_files(own, choice), ref, chosen_by_you=True)
            if isinstance(choice, dict) and choice.get("only"):
                prop.chosen_only = True               # (DUP-1: the other version is no copy of it)
            if own is not g:
                prop.disc_folder = disc
        elif disc is not None:
            # IDM-1: one disc of a set TagMender tagged disc by disc (_per_disc), each its own
            # release: identified alone, from its own folder, as that job did - the set's other
            # discs' scans are not its proof
            was, self._disc_alone = getattr(self, "_disc_alone", False), True
            try:
                prop = self._identify(Group(disc, list(g.files)),
                                      names=(g.folder.parent.name, one_disc_name(g.folder.name)))
            finally:
                self._disc_alone = was
            prop.disc_folder = disc
        else:
            prop = self._identify(g)
            got = self._content_identify(g, prop)
            if got is not None:
                prop = got
        # the releases the matcher scored best, for the run report (one album as one folder only:
        # a set of discs or a split was matched disc by disc, version by version)
        whole = not ref and not getattr(prop, "parts", None) and not getattr(prop, "split", None) \
            and not str(prop.reason or "").startswith(MIXED_WORDS)
        if whole and not getattr(prop, "candidates", None):
            source = getattr(self, "source", "") or ""
            prop.candidates = candidates_of(self._last_out, prefer=("mb" if source == "musicbrainz_preferred" else
                                                                    "discogs" if source == "discogs_preferred" else ""))
        if whole:
            scans_of(prop, self._last_out)     # (reporting only)
            # VIN-10: the copy is a vinyl rip by its own evidence (the plan names it so, never "[HD]")
            prop.copy_media = str((self._last_out or {}).get("copy_media") or "")
            prop.own_barcodes = list((self._last_out or {}).get("own_barcodes") or ())   # (DSC-12a)
        else:
            # (VIN-10: a release you chose, a split's version, an album in parts - each read alone)
            for p in [prop] + list(getattr(prop, "parts", None) or []):
                if p.status == "identified" and p.files:
                    try:
                        p.copy_media = ma.copy_vinyl(p.source_dir, p.files)
                    except Exception:
                        p.copy_media = ""
        # (a set whose discs are different releases: each disc is its own album, _per_disc)
        for p in [prop] + list(getattr(prop, "parts", None) or []):
            self._finish(p, g)
        return prop

    # ---- IDX-1: an album identified by its content in the local release index -------------
    def _content_identify(self, g: Group, prop):
        """IDX-1 (ARCHITECTURE_V2 3.2): an album the search did not identify (unresolved, Partial,
        a recording only) or split into discs of different releases, identified by its content:
        its discs' track lengths looked up in the local release index (release_index.
        releases_any_order, aligned: a file too many or a track missing on a disc), whatever its
        tags and names say. The release holding every disc of it, and every disc of the release
        there (a box with N // 5 missing, of three discs or more), is read as the album (Engine.
        _forced, as SET-1's) and taken when it is identified for the files. Several pressings
        holding the discs alike: the closest by lengths, written without a tick and never filed
        unasked (as SET-1's). None: the album stays as identified."""
        conn = _index_conn()
        if conn is None or not self.use_mb or getattr(self, "_trialling", False):
            return None
        parts = [prop] + list(getattr(prop, "parts", None) or [])
        named = _files_named(g.files[:1])
        # (an album known from your own tags only - no release fitted, nothing of a database written:
        # not identified by any release, so its content is looked up as an unresolved album's; F1)
        own = bool(getattr(prop, "known_from_tags", False)) and not getattr(prop, "release_id", "")
        if prop.status == "identified" and len(parts) == 1 and (
                prop.tier in ("", "exact") or (prop.tier == "album_only" and not named and not own)):
            return None                                  # (identified already)
        if prop.status == "identified" and len(parts) == 1 and getattr(prop, "split", None):
            return None
        if str(prop.reason or "").startswith(MIXED_WORDS) or getattr(prop, "held", ""):
            return None
        discs = _content_discs(g)
        if not discs or len(discs) > INDEX_SET_MAX_DISCS:
            return None
        lengths = [[_length_ms(f) for f in fs] for _d, fs in discs]
        if any(not ls or any(x <= 0 for x in ls) for ls in lengths) or sum(map(len, lengths)) < CONTENT_MIN_TRACKS:
            return None                                  # (a few lengths prove no album: a bonus folder's)
        import release_index
        try:
            hyps = release_index.releases_any_order(conn, lengths, min_matched=1, loose="always")
        except Exception as exc:                         # noqa: BLE001 - a broken index: as identified
            self.log.info("%s: the release index could not be read: %s", g.folder, exc)
            return None
        if len(discs) >= 3:
            # (F4: N - 1 of N discs matched, the last placed by its folder's name - "Disc 4" the
            # release's disc 4 - its lengths outside the tolerance only: _placed_by_name)
            hyps = [_placed_by_name(conn, x, [d for d, _fs in discs], lengths, [0] * len(discs), least=2)
                    if x["matched"] == len(discs) - 1 else x for x in hyps]
        hyps = [h for h in hyps if h["matched"] == len(discs)]
        every = list(hyps)                               # (a release refused below is still a rival: SET-2)
        if hyps and any(d is not None for d, _fs in discs):
            # (SET-0 / DSC-24, as at SET-1's join: disc folders numbered as other discs than the release's
            # - "CD2", "CD3" as its discs 1 and 2 - are their set's, not this release's)
            off = [x for x in hyps if _numbered_against(discs, x)]
            if off:
                self.log.info("%s: its lengths are '%s' (%s), but %s: not taken (SET-0)", g.folder,
                              off[0].get("title"), off[0]["gid"], _numbered_against(discs, off[0]))
            hyps = [x for x in hyps if x not in off]
        if hyps:
            # (SET-3, second review 2026-12-11: as at SET-1's join - a disc folder's own rip-log disc ID
            # proving it a medium of other releases refuses a release holding it by its lengths)
            lids = _discs_log_ids(discs)
            if any(lids):
                lmedia = _disc_id_media(conn, None, lids)
                # (the folder holding the disc folders - "Great Sessions" holding "CD1".."CD3" - else the album's)
                tops = {Path(d).parent for d, _fs in discs if d is not None}
                where = next(iter(tops)) if len(tops) == 1 else Path(g.folder)
                kept = [x for x in hyps if not _disc_ids_against(conn, x, lmedia, lids, where)]
                if len(kept) < len(hyps):
                    self.log.info("%s: its lengths are '%s' (%s), but its rip log's disc ID says %s: not taken "
                                  "(SET-3)", g.folder, hyps[0].get("title"), hyps[0]["gid"],
                                  _disc_ids_against(conn, hyps[0], lmedia, lids, where) or "other releases")
                hyps = kept
        if not hyps:
            return None
        h = hyps[0]
        n = len(h["audio_positions"])
        # (SET-2, ARCHITECTURE_V2 3.6b: some discs of a box - one disc alone, discs 2 and 4 of 5 -
        # each that release's by content, no other release's, none an album of its own)
        part = False
        if not (h["covers"] or (n >= 3 and len(h["missing"]) <= max(1, n // INDEX_SET_MISSING))):
            part = _box_part(conn, h, every, lengths)
            if not part:
                return None
            if _part_tags_other_album(conn, h, discs, hyps):
                self.log.info("%s: its lengths are discs of '%s' (%s) but its files are tagged as another "
                              "album: not taken (SET-2, A1)", g.folder, h.get("title"), h["gid"])
                return None
        alike_h = [x for x in hyps[1:] if part or (x["covers"] == h["covers"] and len(x["missing"]) == len(h["missing"]))]
        alike = [x["gid"] for x in alike_h]
        alts = alike[:5]
        ids = _disc_ids(discs, _copy_files(g))
        holders = [(x["gid"], x["mapping"]) for x in [h] + alike_h]
        read = {}

        def pick(more=None):
            """(guess, proven, carriers, code, by_code, gid, sure) - MORE: the media MusicBrainz puts the copy's
            rip-log disc IDs on that the index does not list (fourth review, 2026-12-11: weighed as its own)."""
            # (REL-2 1b item 4a, review S3: among those alike, the one whose media carry the copy's disc
            # IDs is its pressing, proven; else an Official release over a Pseudo-Release; else the closest)
            guess, proven, carriers = _holders_ranked(conn, discs, holders, ids, more) if alike_h else \
                (h["gid"], False, set())
            if not alike_h and any(ids):
                # (one holder: its media carrying the copy's disc ID of every disc there - a rip log's or the
                # TOC its exact lengths give, as SET-1's one holder - is no pick by lengths: PRF-1's disc ID,
                # written as before; second review, 2026-12-11)
                media = _disc_id_media(conn, discs, ids, more)
                if all((str(h["gid"]), _mapped_pos(h["mapping"], i)) in media[i] for i in range(len(discs))):
                    carriers = {h["gid"]}
            # (decision 48, owner 2026-12-08: else your folder's own barcode or catalogue number on one of
            # them alone picks it - proven, or the catalogue tier; on several, the tie narrowed to those;
            # never an aligned hit's: the album only, no pressing)
            code = None
            if alike_h and not proven and not h.get("aligned"):
                try:
                    # (a holder listing other disc IDs than your copy's on its media: another disc - TOC-3)
                    media = _disc_id_media(conn, discs, ids, more)
                    against = {x["gid"] for x in [h] + alike_h
                               if _lists_other_disc_ids(conn, x["gid"], x["mapping"], media, ids)}
                    if "album" not in read:
                        read["album"] = ma.read_album(g.folder, g.folder.parent.name, g.folder.name)
                    code = _folder_code_pick(conn, read["album"], [h["gid"]] + alike, guess, carriers, against)
                except Exception as exc:                 # noqa: BLE001 - unreadable: no code of yours
                    self.log.info("%s: its folder's codes could not be read: %s", g.folder, exc)
                if code:
                    guess = code["gid"]
            by_code = int((code or {}).get("rank") or 0)
            # (else the pressing the files name, wherever it ranks among those alike - among those carrying
            # the copy's disc IDs, when several do)
            # (not proven: a holder your files name is never overridden by a guess - review P5 - nor by a
            # catalogue number: a barcode proves, as a disc ID)
            gid = guess if proven or by_code == 2 else next((x for x in [h["gid"]] + alike if x in named), guess)
            if by_code and gid != guess:
                by_code = 0
            return guess, proven, carriers, code, by_code, gid, proven or bool(by_code)

        guess, proven, carriers, code, by_code, gid, sure = pick()
        held, online = "", set()
        if not sure:
            # (SET-3 / OUT-4 / REL-2 - third and fourth review, 2026-12-11: a disc's rip-log disc ID the index does
            # not know is asked of MusicBrainz - the look-up each album's own match makes, cached - and the media it
            # names weighed as the index's; on other releases only, or no answer: HELD, below)
            held, more = self._log_disc_ids_online(conn, discs, holders)
            if not held and any(more):
                was = set(carriers)
                guess, proven, carriers, code, by_code, gid, sure = pick(more)
                online = set(carriers) - was             # (carrying them by MusicBrainz's answer only)
        # (TAG-2, third review 2026-12-11: the release your files name - another tagger's ID, never TagMender's
        # own guess, _files_named - kept as they name it; the closest of pressings alike stays a guess, as
        # before: another tagger's ID is a lead, never proof - review 2026-12-09)
        files_name = not sure and gid in named
        if prop.status == "identified" and prop.tier == "album_only" and gid not in named and not own and not proven:
            return None                                  # (album known; the files name no pressing of these)
        if own and gid not in named and not self._names_agree(g, h):
            # (an album your own tags name: the release its lengths find must be named by them too -
            # album and artist each - or it is another entry of the album, perhaps another album: c0963,
            # "Various Artists - House Classics", the index's release of its lengths credited to its DJ)
            self.log.info("%s: its lengths are '%s' (%s) but your tags name the album otherwise: not taken (IDX-1)",
                          g.folder, h.get("title"), h["gid"])
            return None
        if named and gid not in named and any(release_index.release_id_for_gid(conn, x) is None for x in named):
            return None                                  # (the files name a release the index lacks: theirs)
        if prop.status == "identified" and len(parts) > 1 and \
                all(_disc_standalone(conn, ls) for ls in lengths):
            return None                                  # (discs of their own releases, a twofer also holds)
        if self._names_disagree(g, h):
            self.log.info("%s: its lengths are '%s' (%s) but its tags and names say another album: not taken (IDX-1)",
                          g.folder, h.get("title"), h["gid"])
            return None
        aligned = bool(h.get("aligned"))
        if not aligned and sum(map(len, lengths)) < CONTENT_EXACT_MIN_TRACKS and gid not in named and \
                not self._names_agree(g, h):
            self.log.info("%s: its lengths are '%s' (%s), %d tracks only and nothing of its names agreeing: "
                          "not taken (IDX-1)", g.folder, h.get("title"), gid, sum(map(len, lengths)))
            return None
        # (F4, R1: a disc placed by its folder's name is no exact hit either - its lengths did not
        # match: decision 17's names check, as an aligned one)
        if (aligned or h.get("named")) and gid not in named and not self._names_agree(g, h) and \
                not (h.get("named") and not aligned and self._folder_names_agree(g, h)):
            # (IDX-1, decision 17: a track missing or a file too many - no length tolerance tells a
            # rip of the release from another performance of its tracklist: the files' or folder's
            # names agreeing, or the files carrying its release ID, on every path - _forced, album
            # only, album-wide)
            self.log.info("%s: its lengths are '%s' (%s) with a track missing or a file too many and nothing "
                          "of its names agreeing: not taken (IDX-1)", g.folder, h.get("title"), gid)
            return None
        if not sure:
            # (SET-3 / OUT-4 as at SET-1's join - third review, 2026-12-11: a disc's rip-log disc ID MusicBrainz
            # puts on other releases only, not on these: not taken; no answer: not taken by its lengths now - an
            # outage is no evidence of no match - the album as its own look-up left it, looked up again)
            if held:
                self.log.info("%s: its lengths are '%s' (%s), but %s: not taken (IDX-1)", g.folder, h.get("title"),
                              gid, held)
                if "(OUT-4)" in held:
                    note = (f"its discs' track lengths fit '{h.get('title')}' in the release index, but {held}: "
                            f"not taken by its lengths now; looked up again (IDX-1)")
                    prop.notes = list(prop.notes or []) + [note]
                    prop.why = list(prop.why or []) + [note]
                return None
        extras = {str(discs[i][1][al["extra"]]): ("first" if al["extra"] == 0 else "last")
                  for i, al in (h.get("aligned") or {}).items() if "extra" in al}
        hg = next((x for x in hyps if x["gid"] == gid), h)
        by_dir = len({d for d, _fs in discs if d is not None}) == len(discs) and len(discs) > 1
        mapping = {discs[i][0]: int(p) for i, p in hg["mapping"].items()} if by_dir else None
        parents = [{Path(f).parent for f in fs} for _d, fs in discs]
        if part and all(len(x) == 1 for x in parents) and len(set().union(*parents)) == len(discs):
            # (SET-2: each disc read as the disc of the box the index proved, from the folder its
            # files are in - "rip", "rip/CD 1" - never the disc its folder's name or tags say;
            # discs told apart in one folder by tags only: the check below, else nothing; review S1)
            mapping = {next(iter(parents[int(i)])): int(p) for i, p in hg["mapping"].items()}
        files = [f for f in g.files if str(f) not in extras]
        # (the album's discs side by side - "X (Disc 1)", "X (Disc 2)": read from the folder holding them)
        where = Path(os.path.commonpath([str(Path(f).parent) for f in files])) if mapping else Path(g.folder)
        was = (getattr(self, "_in_set", False), getattr(self, "_alone", True))
        self._in_set, self._alone = True, True
        try:
            from types import SimpleNamespace
            got = self._forced(Group(where, files, []), f"https://musicbrainz.org/release/{gid}", discs=mapping,
                               claimed=SimpleNamespace(margin=None), release=("mb", gid),
                               missing_discs=h["missing"] or (),
                               numbered={str(f): j + 1 for _d, fs in discs for j, f in enumerate(fs)} if part else None,
                               # (DGL-1: a guess - the closest of those alike, or below auto - writes
                               # no Discogs pressing beside it; as guessed_pick is set below)
                               guessed=bool(aligned or (not sure and alts and (gid == guess or gid not in named))),
                               guess_below=None if sure else
                               planmod._threshold(self.profile, "auto_min_confidence"))
        except Exception as exc:                         # noqa: BLE001 - as identified
            self.log.info("%s: the release the index found could not be read: %s", g.folder, exc)
            return None
        finally:
            self._in_set, self._alone = was
        # (IDX-1: discs told apart by their file names only - the release's read of the files numbers
        # them by its own reading of those names, which may put "10-01" on another disc: its track tags
        # only when every file lands on the disc and place its name and the index give it)
        by_names = len(discs) > 1 and mapping is None and bool(_name_discs(g.files))
        # (SET-2, review S1: some discs of a box - each file written on the disc and at the place the
        # index proved, its discs matched track for track - else the tags the files' own disc numbers
        # or folders gave, another disc's titles: nothing written. Not every hit: a hybrid SACD's two
        # layers are two media in the index, written as one disc - mb_tags.one_layer, c0864)
        lined = {int(i) for i in (hg.get("aligned") or {})}
        if (part or by_names) and got.status == "identified" and not _numbered_as_discs(
                got, [(d, [] if i in lined else fs) for i, (d, fs) in enumerate(discs)], hg.get("mapping") or {}):
            got = planmod.Proposal(source_dir=str(g.folder), files=list(got.files), status="unresolved",
                                   reason="its discs as the file names number them are not the release's numbering"
                                   if by_names else "its discs as read are not the discs its lengths are of the release")
        # (discs of the release missing: every disc there agrees with its medium within the index's own
        # tolerance - F1, 2026-12-07: _present_discs_agree, not the matcher's few seconds)
        # (R2: only a box with a few discs missing - a fifth at most, decision 23; a partial box needs
        # every length agreeing)
        if got.status != "identified" or (h["missing"] and not getattr(got, "all_lengths", False) and
                                          not ((_few_missing(n, h["missing"]) or part) and
                                               _present_discs_agree(gid, lengths, hg["mapping"], hg.get("aligned"),
                                                                    set(hg.get("named") or ())))) or \
                {str(f) for f in got.files} != {str(f) for f in files}:
            self.log.info("%s: '%s' (%s), found by its discs' lengths, not confirmed: %s", g.folder,
                          h.get("title"), gid, got.reason or "its track lengths do not all agree")
            if (aligned or by_names) and not h["missing"] and not alts and \
                    str(got.reason or "") in CONTENT_WIDE_REFUSALS and \
                    (gid in named or self._names_agree(g, h) or
                     (not aligned and sum(map(len, lengths)) >= CONTENT_WIDE_MIN_TRACKS)):
                # (IDX-1: a disc aligned with a track missing, or discs told apart by their file
                # names only, which the release's own read of the files turns away for its count or
                # numbering: the album at album level - its original release, never this pressing's -
                # when its own names agree with it or the files carry its release ID; discs told by
                # names only, when enough lengths do: review 2026-12-07, decision 17)
                return self._content_album_wide(g, files, extras, h, gid)
            return None
        if extras:
            _ride_extras(got, extras)
        floor = planmod._threshold(self.profile, "organize_min_confidence")
        others = [x for x in [h["gid"]] + alike if x != gid][:5]
        if proven:
            got.notes = list(got.notes or []) + [
                f"{len(alike) + 1} pressings hold these discs alike: your copy's disc IDs are on MusicBrainz release "
                f"{gid}'s discs - that pressing; the others: {', '.join(others)}"]
            _proven_over_named(got, g.files[:1], named, gid)
        elif by_code:
            # (decision 48: your folder's own code on this pressing alone - a barcode proves it, as
            # PRF-1's; a catalogue number gives REL-2's catalogue tier, marked so)
            got.notes = list(got.notes or []) + [
                f"{len(alike) + 1} pressings hold these discs alike: your folder's {code['code']} is on "
                f"MusicBrainz release {gid} alone - that pressing"
                f"{', by its catalogue number (REL-2)' if by_code == 1 else ''}; the others: {', '.join(others)}"]
            if by_code == 2:
                _proven_over_named(got, g.files[:1], named, gid, by="your folder's barcode proves")
            else:
                got.pressing_tier = "catalogue"
                got.pressing_notes = catalogue_note({"code": code["code"], "pick": code["pick"]})
        elif alts and gid == guess and files_name:
            got.notes = list(got.notes or []) + [_named_guess_words(gid, others)]
            got.guessed_pick = True
            got.confidence = min(float(got.confidence or 0), max(0.0, float(floor) - 0.1))
        elif files_name:
            got.notes = list(got.notes or []) + [_named_kept_words(gid, [h["gid"]] + alike, carriers)]
            if not aligned:
                # (TAG-2 / PRF-1, fourth review 2026-12-11: only another tagger's ID names it - its pressing
                # inferred, never "proven": Partial "pressing guessed", TIR-1; 5ae110c's SET-1 one release alone)
                got.pressing_tier = "inferred"
        elif alts:
            got.notes = list(got.notes or []) + [
                f"{len(alike) + 1} pressings hold these discs alike and {_unproven_words(carriers)}: written as "
                f"the closest{' official release' if gid != h['gid'] else ''}, MusicBrainz release {gid}; "
                f"the others: {', '.join(others)}"]
            got.guessed_pick = True
            got.confidence = min(float(got.confidence or 0), max(0.0, float(floor) - 0.1))
        if gid in online and not aligned:
            got.notes = list(got.notes or []) + [_online_disc_id_words(gid)]
        if not sure and float(got.confidence or 0) < float(planmod._threshold(self.profile, "auto_min_confidence")):
            got.guessed_pick = True                      # (below auto: the closest, never a proof - a disc ID is)
        if aligned:
            # (a file too many or a track missing: another edition's tracks, perhaps - the album is
            # known, its pressing is not: album level, no pressing's IDs, never filed on it)
            got.targets = [{k: v for k, v in t.items() if k not in mc.PRESSING_FIELDS} for t in got.targets or ()]
            got.tier, got.release_id, got.guessed_pick = "album_only", "", True
            got.confidence = min(float(got.confidence or 0), max(0.0, float(floor) - 0.1))
            got.notes = list(got.notes or []) + [
                "a disc matched with a file too many or a track missing: the album, not its pressing (IDX-1)"]
        if not sure and gid not in named and gid not in carriers and gid not in set((code or {}).get("gids") or ()):
            # (PRF-1 / ORG-1, owner 2026-12-11: found by its discs' lengths alone - one release or the
            # closest of several alike - the album, never its pressing; a release your files name kept, and
            # a code of your copy on several of them - your disc ID, your folder's number - still narrows
            # to one written as REL-2's code tie)
            got = self._lengths_album_only(got, [gid] + [x for x in alts if x != gid], conn,
                                           "SET-2" if part else "IDX-1")
        note = (f"identified by its content: every disc's track lengths are those of '{h.get('title')}' in the "
                f"release index, whatever its tags and names say (IDX-1)")
        got.notes = list(got.notes or []) + [note]
        got.why = [note] + list(got.why or [])
        got.via = "index"
        got.content_proven = True                        # (DSC-12a asks no more of it: _disc_not_box)
        self.log.info("%s: %s", g.folder, note)
        return got

    def _content_album_wide(self, g: Group, files, extras, h, gid):
        """IDX-1: the album the index found by its lengths (release GID, hit H) written album-wide from
        its release group's original (_group_original_wide: no release ID, no track's field), album
        only, Partial, TAGMENDER_PRESSING=original with the notes reason, never filed on it. None when
        the release or its group cannot be read."""
        ur = self.profile["unresolved"]
        if not (ur.get("allow_partial", True) and self._accepts("partial") and self._accepts("album")):
            return None                                  # (the profile takes no Partial: as identified)
        ws, errors = "https://musicbrainz.org/ws/2", {}
        try:
            group = str(h.get("release_group_gid") or "")
            if not group:
                rel = self.http.get_json(f"{ws}/release/{gid}?inc=release-groups&fmt=json", "mb") or {}
                group = str((rel.get("release-group") or {}).get("id") or "")
            doc = self.http.get_json(f"{ws}/release?release-group={group}&inc=media&limit=100&fmt=json",
                                     "mb") if group else None
        except ma.ProviderUnavailable:
            return None                                  # (a busy database: the album stays as identified)
        if not group or not doc:
            return None
        try:
            album = ma.read_album(g.folder, g.folder.parent.name, g.folder.name)
            self._note_dropped(album)
        except Exception:                                # noqa: BLE001 - what it was made from unknown
            album = {}
        got = self._group_original_wide(group, doc, album, len(files), errors, str(g.folder))
        if not got:
            return None
        wide, oid, when = got
        files = list(files) + [f for f in g.files if str(f) in extras]
        words = (f"identified by its content: its discs' track lengths are those of '{h.get('title')}' in the "
                 f"release index with a track missing or its discs told only by the file names - the album, not "
                 f"its pressing: written album-wide from its original release, {oid}"
                 + (f" ({when})" if when else "") + ", never filed on it (IDX-1)")
        note = (f"original release: your files' track lengths find this album, not its pressing - the album's "
                f"original release, {oid}, stands in, album-wide only (IDX-1)")
        thr = planmod._threshold(self.profile, "replace_min_confidence")
        p = planmod.Proposal(source_dir=str(g.folder), files=[str(f) for f in files], provider_errors={},
                             status="identified", tier="album_only",
                             targets=[dict((k, list(v)) for k, v in wide.items()) for _ in files],
                             provider="musicbrainz", release_id="", url=f"https://musicbrainz.org/release-group/{group}",
                             confidence=max(0.0, float(thr) - 0.1), reason=reasons.encode(words, ["low_confidence"]),
                             reason_codes=["low_confidence"], why=[words],
                             release={k: list(wide[k]) for k in ("album", "albumartist", "date") if wide.get(k)})
        p.provenance = dict.fromkeys(wide, "musicbrainz")
        p.kept_in_place = words
        p.notes = [words]
        p.pressing_tier, p.pressing_notes = "original", note
        p.guessed_pick = True
        p.via = "index"
        self._own_guess_taken_back(p)                    # (TAG-3: TagMender's own earlier guess, as album only)
        self.log.info("%s: %s", g.folder, words)
        return p

    @staticmethod
    def _names_said(g: Group):
        """IDX-1: the album and artist the files' tags - their folder's name when they have none,
        "Artist - Title (1999)" - say: (album, artist), "" each where nothing says it."""
        metas = [ex.read_meta(f) for f in list(g.files)[:3]]
        album = next((_first(m, "album") for m in metas if _first(m, "album")), "")
        artist = next((_first(m, "albumartist") or _first(m, "artist") for m in metas
                       if _first(m, "albumartist") or _first(m, "artist")), "")
        if not album:
            # (no tags: the folder's name only where it names an album - "Stuff", "unknown rip",
            # "CD1" say nothing)
            m = re.match(r"^\s*(?!(?:19|20)\d\d\s)(.+?)\s+-\s+(.+)$", Path(g.folder).name)
            if not m:
                return "", artist
            artist, album = artist or m.group(1), _bare_name(m.group(2))
        return album, artist

    @classmethod
    def _names_agree(cls, g: Group, h) -> bool:
        """IDX-1: the files' album and artist (_names_said) each name release H (ORN_MIN_SIM) - a
        positive agreement, not merely nothing against it."""
        album, artist = cls._names_said(g)
        title, who = str(h.get("title") or ""), str(h.get("artist") or "")
        return bool(album and artist and title and who) and mc.title_sim(album, title) >= ORN_MIN_SIM and \
            mc.artist_sim(artist, who) >= ORN_MIN_SIM

    @staticmethod
    def _folder_names_agree(g: Group, h) -> bool:
        """IDX-1 (decision 17: "the files' or folder's names agree"): the album's folder names release
        H's title (_names_release) and its artist - the folder's own name or its parent's, the artist's
        folder. Never Various Artists, never a title of one word under four letters."""
        folder = Path(g.folder)
        title, who = str(h.get("title") or ""), str(h.get("artist") or "")
        if not title or not who or ma._VARIOUS_HEAD.fullmatch(who.strip()) or len(_title_fold(title)) < 4:
            return False
        if not _names_release(folder.name, title):
            return False
        return _artist_folder(folder.parent, who) or f" {_title_fold(who)} " in f" {_title_fold(folder.name)} "

    @classmethod
    def _names_disagree(cls, g: Group, h) -> bool:
        """IDX-1: the files' album and artist tags - their folder's name when they have none - say
        another album than release H: the title unlike (< 0.6) and the artist other (a "Hidden
        Album" by "Other Artist" of the same lengths). Nothing said: no disagreement."""
        album, artist = cls._names_said(g)
        title, who = str(h.get("title") or ""), str(h.get("artist") or "")
        if not album or not title:
            return False
        if mc.title_sim(album, title) >= 0.6 or _title_fold(title) in _title_fold(album):
            return False
        return bool(artist and who) and mc.artist_sim(artist, who) < 0.6 and \
            _title_fold(who) not in _title_fold(artist) and not _artist_folder(Path(g.folder).parent, who)

    # ---- DSC-10: sibling folders of one set, joined by its release ----------------------
    def _set_member(self, g: Group) -> list:
        """DSC-10: what album g of sibling folders is planned as: the set's albums are worked
        out once per scan (_release_set, for whichever of them is asked first) - g's own plan as
        before, or the joined album of the release holding it (the same Proposal for each of
        its folders: its group_key is its first folder's, Proposal.set_key). A failure in
        identifying g alone is g's own, as before; its siblings are planned without it."""
        memo = self.__dict__.setdefault("_set_memo", {})
        sk = tuple(group_key(q.folder, q.files) for q in g.siblings)
        if sk not in memo:
            # (LKP-1: plan_each's workers work a set out once between them - SharedSets - as one
            # worker, or the command line's plan, does; never once per album of it at the same time)
            shared = self.__dict__.get("_shared_sets")
            memo[sk] = shared.work_out(sk, lambda: self._release_set(g), getattr(self, "_cancel", None)) \
                if shared is not None else self._release_set(g)
        got = memo[sk]
        i = sk.index(group_key(g.folder, g.files))
        if i in got["members"]:
            return list(got["joined"])
        own = got["own"].get(i)
        if isinstance(own, BaseException):
            raise own
        if own is None:                                  # (not reached: identified alone now)
            was, self._in_set = getattr(self, "_in_set", False), True
            try:
                return self.identify_all(g)
            finally:
                self._in_set = was
        return list(own)

    def _release_set(self, g: Group) -> dict:
        """DSC-10: the albums of g's sibling folders, each planned alone first, as before (a
        failure is that album's own); then (A) a release one of them is matched to for sure
        claims the siblings holding all its other discs (_claim), else (B) disc folders
        numbered 1 to k are searched for as a set and as its leading discs (_set_search). The
        folders proven one release are one album of it. {"own": {index: [Proposal] or the
        exception}, "members": indexes joined, "joined": [the joined album's Proposal]}."""
        parts, folder = list(g.siblings), g.set_folder
        if g.set_shape == "index":
            got = self._index_set(folder, parts)                   # SET-1
            if got is not None:
                return got
        was_alone = getattr(self, "_alone", True)
        count = {}
        for part in parts:
            k = os.path.realpath(str(part.folder))
            count[k] = count.get(k, 0) + 1

        def alone(part):
            return count[os.path.realpath(str(part.folder))] == 1
        out = {"own": {}, "members": set(), "joined": []}
        albums = g.set_shape == "albums"
        # (DSC-11: a release you chose for the joined row - kept under its first folder - is each
        # covered folder's own choice: each planned alone with it, then joined as usual)
        chosen = set() if albums else self._chosen_join(folder, parts)
        part_of = set()
        if not albums and not chosen:
            # DSC-14: the discs' own IDs first - one release (or several pressings of one set)
            # holding every folder's disc at its place joins them, before any is planned alone
            got = self._disc_id_set(folder, parts)
            if got is not None and "part_of" in got:
                part_of = got["part_of"]                 # DSC-14c: planned alone, then joined
            elif got is not None:
                return got
        was_force = getattr(self, "force", None)
        if albums:
            self.force = self._albums_chosen(parts)
        was_in, self._in_set = getattr(self, "_in_set", False), True
        try:
            for i, part in enumerate(parts):
                if i in chosen:
                    continue
                self._alone = alone(part)
                try:
                    out["own"][i] = self.identify_all(part)
                except Exception as exc:                 # (that album's own failure, as before)
                    out["own"][i] = exc
            if chosen:                                   # (you chose a release for some of them together)
                files = [f for i in sorted(chosen) for f in parts[i].files]
                joined = Group(folder, files, [f for q in parts for f in q.files if f not in files])
                self._alone = True
                try:
                    props = self.identify_all(joined)
                except Exception as exc:
                    for i in chosen:
                        out["own"][i] = exc
                    return out
                lead = parts[min(chosen)]
                for p in props:
                    p.set_key, p.set_members = group_key(lead.folder, lead.files), [parts[i] for i in sorted(chosen)]
                out["members"], out["joined"] = set(chosen), props
                return out
            per = [(i, parts[i], ps) for i, ps in sorted(out["own"].items()) if isinstance(ps, list)]
            if g.set_shape == "index":
                return self._alone_discs(parts, out)     # (SET-1 not confirmed: each as planned alone)
            if g.set_shape == "albums":                  # DSC-11: album folders of one release
                return self._release_folders(folder, parts, per, out)
            if any(self._choice_for(part, alone(part)) for _i, part, _ps in per):
                return out                               # (a release you chose for one of them)
            if g.set_shape == "discids":
                if part_of:
                    got = self._release_folders(folder, parts, per, out, only=part_of)   # DSC-14c
                    if got.get("joined"):
                        return got
                return self._alone_discs(parts, out)     # (DSC-14: by their disc IDs only - none joined them)
            if g.set_shape == "titled":
                # DSC-22: album folders of an album-named folder - DSC-11's way first (each matched
                # for sure to one release's different discs); every folder not joined so, a release
                # one of them is matched to for sure, the folder's name naming it, claims the others
                kept = self._release_folders(folder, parts, per, {"own": out["own"], "members": set(), "joined": []})
                if kept.get("joined") and len(kept["members"]) == len(parts):
                    return kept
                got = self._claim(folder, parts, per, named_only=True)
                if got is None and not kept.get("joined"):
                    got = self._claim_split(folder, parts, per)          # DSC-25: one CD in two folders
                if got is None:
                    return kept if kept.get("joined") else self._alone_discs(parts, out)
            else:
                got = self._claim(folder, parts, per)
            if got is None and g.set_shape == "discs" and len(per) == len(parts):
                got = self._set_search(folder, parts, per)
        finally:
            self._in_set, self._alone = was_in, was_alone
            if albums:
                self.force = was_force
        if got is None:
            return self._alone_discs(parts, out)
        prop, mapping, how = got
        names = ", ".join(f"'{d.name}' -> disc {n}" for d, n in sorted(mapping.items(), key=lambda x: x[1]))
        note = f"one release, {len(mapping)} discs: {names} ({_release_words(prop)}{how})"
        if len(mapping) > 1 and len(set(mapping.values())) == 1:
            note = f"one release, one CD in {len(mapping)} folders: {how}"          # (DSC-25)
        members = {i for i, part, _ps in per if {Path(f).parent for f in part.files} <= set(mapping)}
        left = []
        for i, part, ps in per:
            if i in members:
                continue
            words = f"'{Path(part.files[0]).parent.name}' fits no disc of it: planned alone"
            left.append(words)
            for p in ps:
                p.notes = list(p.notes or []) + [words]
        prop.notes = list(prop.notes or []) + [note] + left
        lead = parts[min(members)]
        prop.set_key, prop.set_members = group_key(lead.folder, lead.files), [parts[i] for i in sorted(members)]
        out["members"], out["joined"] = members, [prop]
        self.log.info("%s: %s", folder, "; ".join([note] + left))
        return out

    def _disc_id_releases(self, toc):
        """DSC-14: {MusicBrainz release: (the medium positions carrying this TOC's exact disc ID,
        its audio discs)} - the releases MusicBrainz attaches that disc ID to (the same look-up,
        cached, each album's own match makes: match_albums.toc_releases). None when the look-up
        fails; {} when the disc ID is attached to none."""
        did = ma.mb_discid(toc)
        try:
            data = self.http.get_json(ma._discid_url(did, toc), "mb")
        except Exception:                                # (an outage: nothing is joined by it)
            return None
        if not data or data.get("id") != did:
            return {}                                    # (only a fuzzy answer: no proof)
        out = {}
        for r in data.get("releases") or ():
            media = r.get("media") or ()
            pos = {int(m["position"]) for m in media if m.get("position")
                   and any(x.get("id") == did for x in m.get("discs") or ())}
            audio = sum(1 for m in media if str(m.get("format") or "").casefold() not in ma._MB_VIDEO_FORMATS)
            if r.get("id") and pos:
                out[str(r["id"])] = (pos, audio)
                self.__dict__.setdefault("_disc_id_titles", {})[str(r["id"])] = str(r.get("title") or "")
                self.__dict__.setdefault("_disc_id_info", {})[str(r["id"])] = (
                    str(r.get("date") or "")[:4],
                    "; ".join(str((i.get("label") or {}).get("name") or "") for i in r.get("label-info") or ()),
                    tuple(x for x in [r.get("barcode")] + [i.get("catalog-number") for i in r.get("label-info") or ()] if x))
        return out

    def _release_info(self, rid) -> tuple:
        """(year, labels, codes) of MusicBrainz release RID for _names_release: the disc ID look-up's,
        with the catalogue numbers of the release's own entry added (the disc ID answer carries no
        label info; the entry is the one the match itself reads, cached) - "1977-1980 (COCY 93
        29-32)" names the "1977–1980" box by its catalogue number COCY-9329->32."""
        year, labels, codes = getattr(self, "_disc_id_info", {}).get(rid, ("", "", ()))
        try:
            det = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                     f"?inc=recordings+artist-credits+labels+url-rels+release-groups&fmt=json", "mb")
        except Exception:
            det = None
        info = (det or {}).get("label-info") or ()
        labels = labels or "; ".join(str((i.get("label") or {}).get("name") or "") for i in info)
        codes = tuple(dict.fromkeys(list(codes) + [i.get("catalog-number") for i in info if i.get("catalog-number")]
                                    + ([det.get("barcode")] if det and det.get("barcode") else [])))
        return year or str((det or {}).get("date") or "")[:4], labels, codes

    def _named_box(self, folder: Path, order, per, parts=()) -> list:
        """DSC-14b: the box the folder's own name names, proven by the disc IDs it has: FOLDER's
        disc folders ("Disc 1" .. "Disc 13", named as discs, numbered 1 to N) whose own title (the
        name after its artist, brackets and years aside) is the title of a MusicBrainz release of
        exactly N audio discs (Madlib - Madlib Medicine Show-The Brick [2012]: "Madlib Medicine
        Show: The Brick", 13 CDs) that the exact disc ID of one of them at least is on, at that
        folder's own place, no folder's disc ID on it at another place. Every other disc whose ID
        MusicBrainz knows: on other releases only, it joins only when the box's medium at its
        place has no disc ID attached and its every track is that medium's to the second, in order
        (the box's disc is that volume: The Brick's discs 1-8, their IDs on the standalone
        volumes, some tracks named otherwise in the box); else no join (its own album). A disc whose ID is on no release rides
        along, never proven by its lengths (Engine._box_discs_said: the album held).
        The releases so named and proven, else []. A name that names no release (a bare CD count,
        box words alone, "Band - Original Albums") never joins this way."""
        n = len(order)
        if n < 2 or not all(is_disc_dir(d) for d in order) or not _numbered_one_to_k(order):
            return []
        titles = getattr(self, "_disc_id_titles", {})
        out = []
        for r in sorted({r for d in order for r in per[d]}):
            on = [(i, d) for i, d in enumerate(order, 1) if r in per[d]]
            if not on or any(per[d][r][1] != n or i not in per[d][r][0] for i, d in on):
                continue
            # (a title of one word - "Box" - names nothing for sure; the folder's own title must be
            # the release's: "The Greatest Live Recordings" is no "Live Recordings")
            t = _title_fold(titles.get(r, ""))
            if len(t.split()) < 2 or not _own_title_is(folder.name, titles.get(r, "")):
                continue
            others = [(i, d) for i, d in enumerate(order, 1) if per[d] and r not in per[d]]
            if others:
                media = self._medium_disc_ids(r)
                cand = self._release_cand("mb", r) if media is not None else None
                ok = cand is not None and all(
                    not media.get(i) and self._lengths_are(d, [f for q in parts for f in q.files
                                                               if Path(f).parent == d], cand, i)
                    for i, d in others)
                if not ok:
                    self.log.info("%s: a disc's ID is on other releases only and its disc of %s is not it: "
                                  "no join", folder, r)
                    continue
            out.append(r)
        return out

    def _lengths_are(self, folder: Path, files, cand, disc) -> bool:
        """DSC-14b: folder's tracks are disc DISC of cand to the second, every one in order (as one
        disc's table of contents measures them: TIGHT_S), three tracks or ten minutes at least -
        whatever their titles (a box listing a volume's tracks by other names: The Brick's "Rio de
        Janeiro" for "Flight To Brazil 1")."""
        mine = {str(f) for f in files}
        album = ma.read_album(folder, folder.parent.name, folder.name)
        tracks = [t for t in album.get("tracks") or [] if str(t.get("path")) in mine]
        ct = [t for t in cand.get("tracks") or [] if int(t.get("disc") or 1) == disc]
        if len(tracks) != len(mine) or len(ct) != len(tracks):
            return False
        if len(tracks) < self.FIT_MIN_TRACKS and sum(float(t.get("secs") or 0) for t in tracks) < self.FIT_MIN_SECONDS:
            return False
        return all(float(a.get("secs") or 0) > 0 and float(b.get("secs") or 0) > 0
                   and abs(float(a["secs"]) - float(b["secs"])) <= self.TIGHT_S for a, b in zip(tracks, ct))

    def _medium_disc_ids(self, rid):
        """DSC-14b: {medium position: [disc IDs]} of a MusicBrainz release's audio media (one look-up
        with its disc IDs, cached); None when it cannot be read."""
        try:
            det = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}?inc=discids&fmt=json", "mb")
        except Exception:
            return None
        if not det:
            return None
        return {int(m.get("position") or k): [x.get("id") for x in m.get("discs") or ()]
                for k, m in enumerate(det.get("media") or (), 1)
                if str(m.get("format") or "").lower() not in ma._MB_VIDEO_FORMATS}

    def _box_discs_said(self, rid, order, per, parts):
        """DSC-14b: where each folder's disc stands against the named box RID - (the note's words of
        where the disc IDs are, [(disc, folder, why it is not proven)]). Proven: its exact disc ID on
        the box at its place (on other releases too, said), or the box's barcode, catalogue number or
        release ID in its files. Not proven (each said): a disc whose ID is on other releases only,
        the box's medium there listing no disc ID; a disc whose ID is on no release - its lengths the
        box's disc's to the second, or not (how many tracks off, by up to how much), or the box's
        disc there carrying another disc ID (another pressing of it)."""
        titles = getattr(self, "_disc_id_titles", {})
        cand = self._release_cand("mb", rid)
        media = self._medium_disc_ids(rid) or {}
        codes = {mc.norm_code(x) for x in (cand or {}).get("barcodes") or ()} | \
            {mc.norm_code(x) for x in (cand or {}).get("catnos") or ()} | {mc.norm_code(rid)}
        on_box, also, only_other, none, loose = [], [], [], [], []

        def named(rs):
            return ", ".join(f"'{titles.get(r) or r}' ({r})" for r in sorted(rs)[:3])
        for i, d in enumerate(order, 1):
            files = [f for q in parts for f in q.files if Path(f).parent == d]
            if rid in per[d]:
                on_box.append(i)
                rest = set(per[d]) - {rid}
                if rest:
                    also.append(f"disc {i} also on {named(rest)}")
                continue
            mine = {mc.norm_code(x) for f in files[:1] for m in [ex.read_meta(f)]
                    for k in ("barcode", "catalognumber", "musicbrainz_albumid") for x in m.get(k) or ()}
            if mine & codes - {""}:
                continue                                 # (the box's own code in its files)
            off = self._lengths_off(d, files, cand, i) if cand else None
            if per[d]:
                only_other.append(i)
                loose.append((i, d, f"its disc ID is on {named(per[d])}; the box's disc {i} lists no disc ID, "
                                    "the same lengths"))
                continue
            none.append(i)
            if media.get(i):
                loose.append((i, d, f"its disc ID is on no release, and the box's disc {i} carries another disc ID - "
                                    f"another pressing of it" + (f"; {off[0]} of {off[1]} tracks off, by up to "
                                                                 f"{off[2]:.0f} s" if off and off[0] else "")))
            elif off and off[0]:
                loose.append((i, d, f"no disc ID of it on any release, and its track lengths are not the box's disc "
                                    f"{i}: {off[0]} of {off[1]} tracks off, by up to {off[2]:.0f} s"))
            else:
                loose.append((i, d, f"no disc ID of it on any release; only its lengths are the box's disc {i}"))

        def nums(xs):
            return ", ".join(str(x) for x in xs) or "none"
        said = (f"disc IDs on it at their own place: discs {nums(on_box)}"
                + (f" ({'; '.join(also)})" if also else "")
                + f"; on other releases only: discs {nums(only_other)}; on no release: discs {nums(none)}")
        return said, loose

    def _lengths_off(self, folder: Path, files, cand, disc):
        """DSC-14b: (tracks off, tracks, the largest difference in s) of folder's files against disc
        DISC of cand, beyond the matcher's tolerance; None when the counts differ."""
        mine = {str(f) for f in files}
        album = ma.read_album(folder, folder.parent.name, folder.name)
        tracks = [t for t in album.get("tracks") or [] if str(t.get("path")) in mine]
        ct = [t for t in cand.get("tracks") or [] if int(t.get("disc") or 1) == disc]
        if not tracks or len(ct) != len(tracks):
            return (len(tracks), len(tracks), 0.0) if tracks else None
        tol_s, tol_pct = float(self.cfg.get("duration_tol_s", 3.0)), float(self.cfg.get("duration_tol_pct", 0.015))
        diffs = [abs(float(a.get("secs") or 0) - float(b.get("secs") or 0)) for a, b in zip(tracks, ct)]
        off = [x for x, b in zip(diffs, ct) if x > max(tol_s, tol_pct * float(b.get("secs") or 0))]
        return (len(off), len(tracks), max(off) if off else 0.0)

    def _own_album_released(self, parts) -> bool:
        """DSC-14 / DSC-16: a folder of PARTS whose rip log's disc ID is on a one-disc release of its
        own album's title (a standalone album, its disc also boxed) - DSC-14's and the claim's one
        test."""
        for q in parts:
            dirs = {Path(f).parent for f in q.files}
            if len(dirs) != 1:
                continue
            toc = log_toc_of(next(iter(dirs)))
            rels = self._disc_id_releases(toc) if toc else None
            album = _title_fold(_first(ex.read_meta(q.files[0]), "album"))
            titles = getattr(self, "_disc_id_titles", {})
            for r, (_pos, audio) in (rels or {}).items():
                t = _title_fold(titles.get(r, ""))
                if audio == 1 and album and t and (album in t or t in album):
                    return True
        return False

    def _named_artist(self, folder: Path, parts) -> bool:
        """DSC-14 / DSC-16: FOLDER is named as the one album artist's folder of PARTS' files."""
        artists = {_first(ex.read_meta(q.files[0]), "albumartist") or _first(ex.read_meta(q.files[0]), "artist")
                   for q in parts if q.files}
        return len(artists) == 1 and _artist_folder(folder, next(iter(artists)))

    def _disc_id_on(self, d: Path, key) -> set:
        """DSC-16: the media of MusicBrainz release KEY that carry the exact disc ID of folder d's
        rip log TOC (the look-up is cached: the same one d's own match made); empty for a Discogs
        release, no log, or a disc ID not attached to it."""
        if not key or key[0] != "mb" or not self.use_mb:
            return set()
        toc = log_toc_of(d)
        rels = self._disc_id_releases(toc) if toc else None
        return set((rels or {}).get(str(key[1]), (set(), 0))[0])

    def _disc_id_set(self, folder: Path, parts):
        """DSC-14: sibling folders, each one disc with its rip log's TOC, whose exact MusicBrainz
        disc IDs are all attached to one same release - each folder's disc at the place the
        folders' order gives it (1, 2, ... N), the release holding N audio discs, no more - are one
        album: the folders joined and matched as one (the usual match, its tie rules choosing
        among several pressings that each hold them; never a guess). Accepted when that match is
        one of those releases or no release at all (held as one album); a match to another
        release keeps each folder planned alone, as before. Nothing is joined without a release
        holding them all: separate releases stay separate. At most SET_DISCID_MAX_DISCS
        look-ups, one per folder. The _release_set result, or None."""
        if not self.use_mb or not 2 <= len(parts) <= SET_DISCID_MAX_DISCS:
            return None
        dirs = []
        for q in parts:
            ds = {Path(f).parent for f in q.files}
            if len(ds) != 1:
                return None
            dirs.append(next(iter(ds)))
        if len(set(dirs)) != len(dirs):
            return None
        tocs = {d: log_toc_of(d) for d in dirs}
        if not all(tocs.values()):
            return None
        order = sorted(dirs, key=lambda d: ma._natural_key(d.name))
        common = None
        per = {}
        for d in order:
            rels = self._disc_id_releases(tocs[d])
            if not rels:
                if rels is None:
                    return None                          # (MusicBrainz not answering: nothing joined)
                common = set()                           # (no disc ID proof for this folder)
            per[d] = rels or {}
            common = set(per[d]) if common is None else common & set(per[d])
        n = len(order)
        at_place = [r for r in common or () if all(i in per[d][r][0] for i, d in enumerate(order, 1))]
        fits = sorted(r for r in at_place if per[order[0]][r][1] == n)
        named_box = part_of = False
        if not fits:
            fits = self._named_box(folder, order, per, parts)  # DSC-14b
            named_box = bool(fits)
        if not fits:
            # DSC-14c: the folders discs 1 to n of a release of more - its later discs not ripped,
            # as DSC-12 has one disc - only where the folder's name names that release or says a set
            # (as _alone_discs keeps a box), never standalone albums whose discs were also boxed
            titles_ = getattr(self, "_disc_id_titles", {})
            info_ = getattr(self, "_disc_id_info", {})
            fits = sorted(r for r in at_place if per[order[0]][r][1] > n and (
                says_box(folder.name) or _names_release(folder.name, titles_.get(r, ""), *self._release_info(r))))
            part_of = bool(fits)
        if not fits:
            return None                                  # (no release holds them all)
        titles = getattr(self, "_disc_id_titles", {})
        if not says_box(folder.name) and not named_box:
            # (DSC-14: standalone albums whose discs were also boxed - a folder's disc ID on a
            # one-disc release of its own album's title too, any one of them - in a folder whose
            # name has no box words (a bare CD count says nothing here): the albums they are, never
            # the box; when in doubt, apart)
            if self._own_album_released(parts):
                self.log.info("%s: a disc's ID is on its own album's release too: each folder planned alone",
                              folder)
                return None
        info = getattr(self, "_disc_id_info", {})
        if self._named_artist(folder, parts) and not any(
                _names_release(folder.name, titles.get(r, ""), *info.get(r, ("", "", ())), discs=n) for r in fits):
            return None                                  # (an artist's folder: only one named as the set)
        if part_of:
            # (DSC-14c: discs 1 to n of a release of more - the folders' own albums' titles name no
            # such set, so a search of them joined finds nothing: each folder is planned alone, as its
            # disc ID proves it, and those matched for sure to that release are joined (DSC-11's join)
            self.log.info("%s: discs 1 to %d of %s: each planned alone, then joined", folder, n, ", ".join(fits))
            return {"part_of": set(fits)}
        files = [f for d in order for q in parts for f in q.files if Path(f).parent == d]
        joined = Group(folder, files, [])
        was = (getattr(self, "_in_set", False), getattr(self, "_alone", True))
        self._in_set, self._alone = True, True
        try:
            props = self.identify_all(joined)
        except Exception as exc:                         # (the joined album's failure: each alone)
            self.log.info("%s: the set its disc IDs prove failed: %s", folder, exc)
            return None
        finally:
            self._in_set, self._alone = was
        prop = props[0]
        mbids = {str(x) for t in prop.targets or () for x in t.get("musicbrainz_albumid") or ()}
        # (TIE-1: pressings tied, one only suggested - album known with the suggestion, never a guess)
        mbids.add(str((getattr(prop, "suggested", None) or {}).get("id") or ""))
        if prop.status == "identified" and not (mbids & set(fits)) and str(prop.release_id) not in fits:
            self.log.info("%s: its disc IDs name %s, the match %s: each folder planned alone", folder,
                          ", ".join(fits), prop.release_id)
            return None
        names = ", ".join(f"'{d.name}' -> disc {i}" for i, d in enumerate(order, 1))
        if named_box:
            said, loose = self._box_discs_said(fits[0], order, per, parts)
            how = f"the folder's name names it; {said}"
            if prop.status == "identified" and (loose or not self._sure(prop)):
                # DSC-14b / DSC-16: proven only when every disc is proven by your copy - its disc ID on
                # the box at its place, or the box's own codes in its files; a rider (its disc ID on
                # other releases only) or a disc only lengths fit: the closest, each disc named -
                # tagged without a tick, marked Partial, never filed on it (ARCHITECTURE_V2 1b)
                box = getattr(self, "_disc_id_titles", {}).get(fits[0]) or fits[0]
                why = "; ".join(f"'{d.name}' (disc {i}): {text}" for i, d, text in loose) or \
                    f"the match is not sure ({float(prop.confidence or 0):.1f})"
                said = (f"One album of '{box}' ({n} discs), but not every disc is proven by your copy: {why}. "
                        f"Each folder is written as its disc of '{box}' ({names}), tagged where it is.")
                thr = planmod._threshold(self.profile, "auto_min_confidence")
                prop.confidence = min(float(prop.confidence or 0), max(0.0, float(thr) - 0.1))
                prop.guessed_pick = True
                prop.notes = list(prop.notes or []) + [said]
                prop.reason_codes = ["disc_not_proven"]
                prop.reason = reasons.encode(said, ["disc_not_proven"])
        else:
            how = (f"its {n} disc IDs all on MusicBrainz release {fits[0]}" if len(fits) == 1 else
                   f"its {n} disc IDs all on {len(fits)} pressings of one set")
        note = f"one release, {n} discs: {names} ({how})"
        prop.notes = list(prop.notes or []) + [note]
        self.log.info("%s: %s", folder, note)
        for p in props:
            p.set_key, p.set_members = group_key(parts[0].folder, parts[0].files), list(parts)
        return {"own": {}, "members": set(range(len(parts))), "joined": props}

    def _index_set(self, folder: Path, parts):
        """SET-1: the albums the release index found to be every disc of one release (Group.index_set),
        joined and read as that release - each disc folder its disc of it - and scored as one album,
        as any match (never a score given). Accepted when that release's track list fits the files
        with every length agreeing; else None, and each album is planned as before (SET-0 keeping a
        disc of it from being filed alone). The _release_set result."""
        info = getattr(parts[0], "index_set", None) or {}
        if not info.get("gid") or not self.use_mb:
            return None
        mapping = info["mapping"]
        gids = [info["gid"]] + list(info.get("alts") or [])
        named = _files_named([f for q in parts for f in q.files[:1]])
        # (REL-2 1b item 4a, review S3: the holder whose media carry the copy's disc IDs is its
        # pressing, proven; else an Official release over a Pseudo-Release; else the closest - as IDX-1)
        holders = info.get("holders") or {}
        guess, proven, carriers, online = info["gid"], False, set(), set()
        conn = _index_conn() if holders else None
        if conn is not None:
            order = sorted(mapping, key=lambda d: mapping[d])
            mine = {str(f): f for q in parts for f in q.files}
            discs = [(d, sorted((f for f in mine.values() if Path(f).parent == d), key=_track_order)) for d in order]
            ranked = [(x, {i: (holders.get(x) or {}).get(d, -1) for i, d in enumerate(order)}) for x in gids]
            ids = _disc_ids(discs)

            def rank(more=None):
                """(guess, proven, carriers) - MORE: the media MusicBrainz puts the copy's rip-log disc IDs on
                that the index does not list (fourth review, 2026-12-11: weighed as its own)."""
                if len(gids) > 1:
                    guess, proven, carriers = _holders_ranked(conn, discs, ranked, ids, more)
                else:
                    # (one holder: proven only when its media carry the copy's disc ID of every disc there -
                    # never by the lengths that found it, 1b 4a; second review, 2026-12-08)
                    media = _disc_id_media(conn, discs, ids, more)
                    proven = bool(discs) and all((str(gids[0]), int(ranked[0][1].get(i, -1))) in media[i]
                                                 for i in range(len(discs)))
                    guess, carriers = gids[0], ({gids[0]} if proven else set())
                if proven and _tags_say_other_product(parts, info, conn, guess, gids):
                    proven = False                       # (C: your disc IDs prove the CDs, not that product)
                    self.log.info("%s: your disc IDs are on MusicBrainz release %s, but your files' tags say a "
                                  "bigger set or another album: not proven (SET-2 C)", folder, guess)
                return guess, proven, carriers
            guess, proven, carriers = rank()
            if not proven:
                # (SET-3 / OUT-4: a disc's rip log disc ID the index does not know is asked of MusicBrainz
                # - on other releases, not on these: not joined; MusicBrainz not answering: not joined
                # now, each disc planned alone - its own look-up noting the outage - and looked up again;
                # what it answers weighed as the index's own disc IDs - REL-2, fourth review 2026-12-11)
                against, more = self._log_disc_ids_online(conn, discs, ranked)
                if against:
                    self.log.info("%s: '%s' (%s) holds its discs by their lengths, but %s: not joined", folder,
                                  info.get("title"), info["gid"], against)
                    return None
                if any(more):
                    was = set(carriers)
                    guess, proven, carriers = rank(more)
                    online = set(carriers) - was         # (carrying them by MusicBrainz's answer only)
        # (not proven: a holder your files name is never overridden by a guess - review P5)
        pick = guess if proven else next((x for x in gids if x in named), None)
        # (TAG-2, decision 56, third review 2026-12-11: the release another tagger's ID in your files names -
        # never TagMender's own guess, _files_named - is kept as they name it, as IDX-1 keeps it: not demoted
        # to album only, not marked TagMender's guess, which a second plan would no longer read as yours)
        files_name = not proven and pick is not None and pick in named
        # (the closest of several pressings alike that your files name: written in full as a guess, as IDX-1 and
        # 5ae110c write it - another tagger's ID is a lead, never proof; TAG-2, review 2026-12-09)
        named_guess = files_name and pick == guess and len(gids) > 1
        if pick is None and guess != info["gid"]:
            pick = guess
        if pick:
            info = dict(info, gid=pick, alts=[x for x in gids if x != pick])
            mapping = holders.get(pick) or mapping
        extras = {p: where for p, where in info.get("extras") or ()}
        files = sorted((f for q in parts for f in q.files if str(f) not in extras),
                       key=lambda f: (mapping.get(Path(f).parent, 0), _track_order(f)))
        joined = Group(folder, files, [])
        was = (getattr(self, "_in_set", False), getattr(self, "_alone", True))
        self._in_set, self._alone = True, True
        try:
            from types import SimpleNamespace
            prop = self._forced(joined, f"https://musicbrainz.org/release/{info['gid']}", discs=dict(mapping),
                                claimed=SimpleNamespace(margin=None), release=("mb", info["gid"]),
                                missing_discs=info.get("missing") or (), numbered=info.get("numbered") or None,
                                # (DGL-1: the closest of those alike is a guess - no Discogs pressing
                                # beside it; as guessed_pick is set below)
                                guessed=bool(not proven and (named_guess or not files_name)))
        except Exception as exc:                         # noqa: BLE001 - as before, each alone
            self.log.info("%s: the release the index found could not be read: %s", folder, exc)
            return None
        finally:
            self._in_set, self._alone = was
        # (the index already proved every disc by its lengths - drift of a real rip allowed: a strict
        # per-track check of the fetched release asks no more than that it is identified; where discs
        # are missing every disc there agrees with its medium within the index's own tolerance, the
        # one that matched it - F1, 2026-12-07: not the matcher's few seconds, which a real rip's
        # drift or an MP3's delay fails)
        if prop.status != "identified" or (info.get("missing") and not getattr(prop, "all_lengths", False)
                                           and not _set_present_agree(info)):
            self.log.info("%s: '%s' (%s), found by the discs' lengths, not confirmed: %s", folder,
                          info.get("title"), info["gid"], prop.reason or "its track lengths do not all agree")
            return None
        if proven:
            prop.notes = list(prop.notes or []) + [
                f"{len(info['alts']) + 1} pressings hold these discs alike: your copy's disc IDs are on MusicBrainz "
                f"release {info['gid']}'s discs - that pressing; the others: {', '.join(info['alts'])}"]
            _proven_over_named(prop, [f for q in parts for f in q.files[:1]], named, info["gid"])
        elif named_guess:
            prop.notes = list(prop.notes or []) + [_named_guess_words(info["gid"], info.get("alts"))]
            prop.guessed_pick = True
            floor = planmod._threshold(self.profile, "organize_min_confidence")
            prop.confidence = min(float(prop.confidence or 0), max(0.0, float(floor) - 0.1))
        elif files_name:
            prop.notes = list(prop.notes or []) + [_named_kept_words(info["gid"], info.get("alts"), carriers)]
            # (TAG-2 / PRF-1, fourth review 2026-12-11: only another tagger's ID names it - its pressing inferred,
            # never "proven": Partial "pressing guessed", TIR-1; as 5ae110c wrote one release alone, merge review
            # 2026-12-08)
            prop.pressing_tier = "inferred"
        elif pick is None or pick == guess or pick not in named:
            # (several pressings hold these discs alike and nothing of your copy names one: written as
            # the closest - the index's best by lengths - without a tick (ARCHITECTURE_V2 1b), the
            # others named in its notes; never filed on it unasked: a guess is no proven pressing. One
            # release alone holding them, nothing of your copy proving it: the same - lengths never
            # prove a pressing, 1b 4a)
            # (SET-1 / PRF-1, owner 2026-12-11, superseding decision 43's "inferred" pressing: the
            # release its discs' lengths found - one alone or several alike - is the album, never its
            # pressing: the album's tags only, ORG-1 - _lengths_album_only)
            prop.notes = list(prop.notes or []) + ([
                f"{len(info['alts']) + 1} pressings hold these discs alike and {_unproven_words(carriers)}: "
                f"the closest, MusicBrainz release {info['gid']}, found by its discs' lengths; the others: "
                f"{', '.join(info['alts'])}"]
                if info.get("alts") else [
                f"nothing of your copy proves the pressing (its disc ID, barcode or catalogue number): the only "
                f"release its discs' lengths fit, MusicBrainz release {info['gid']}, not proven"])
            if info.get("alts"):
                prop.guessed_pick = True
                floor = planmod._threshold(self.profile, "organize_min_confidence")
                prop.confidence = min(float(prop.confidence or 0), max(0.0, float(floor) - 0.1))
            elif _unproven_exact():
                # (the test hook: the pick written in full, its pressing inferred, as before 2026-12-11; one
                # release alone: the album is sure - filed as any tagged album is (3.6, 3.6b))
                prop.pressing_tier = "inferred"
            if info["gid"] not in carriers:
                # (your disc IDs on several of them: REL-2's code tie, the pick among the carriers written
                # as before - a guess, never filed unasked; lengths alone: the album only)
                prop = self._lengths_album_only(prop, [info["gid"]] + list(info.get("alts") or []), conn, "SET-1")
        if info["gid"] in online and prop.release_id:
            prop.notes = list(prop.notes or []) + [_online_disc_id_words(info["gid"])]
        if extras:
            _ride_extras(prop, extras)
        names = f"{len(mapping)} discs in {len(parts)} folders"
        note = (f"one release, {names}: '{info.get('title')}' - every disc's track lengths are that release's, "
                f"disc by disc, whatever the folders' order (SET-1)")
        if info.get("alts"):
            note += f"; {len(info['alts'])} other release(s) hold the same discs"
        prop.notes = list(prop.notes or []) + [note]
        self.log.info("%s: %s", folder, note)
        prop.set_key, prop.set_members = group_key(parts[0].folder, parts[0].files), list(parts)
        return {"own": {}, "members": set(range(len(parts))), "joined": [prop]}

    def _log_disc_ids_online(self, conn, discs, ranked) -> tuple:
        """SET-3 / OUT-4 (owner, 2026-12-11): what MusicBrainz says of the rip-log disc IDs of DISCS
        [(folder, its files in order)] the local index does not know (a newer submission), against the
        holders RANKED [(gid, {disc index: position})] that hold them by their lengths: (why not, MORE).
        Why not: "" when nothing is against them; why, when a disc ID is attached to other releases only,
        none of the holders at its place (SET-3), or MusicBrainz did not answer (OUT-4: an outage is no
        evidence of no match, and the disc ID could have proven other releases - not joined by lengths now,
        looked up again). MORE (fourth review, 2026-12-11): for each disc, the media {(gid, position)}
        MusicBrainz attaches its disc ID to (an empty set for a disc not asked) - weighed as the index's own
        disc IDs by the caller (_disc_id_media, _holders_ranked: REL-2), never thrown away. Only a rip log's
        TOC (the disc that was ripped) is asked; a TOC rebuilt from lengths is not. A disc whose folder is
        not told (IDX-1's one-folder album: _content_discs) has its album's folder's log when it is the
        album's one disc (_log_folder)."""
        more = [set() for _d in discs]
        for i, (d, fs) in enumerate(discs):
            d = _log_folder(d, fs, len(discs) == 1)
            if d is None:
                continue
            try:
                infos = [ma.read_file(Path(f)) for f in fs] if log_toc_of(Path(d)) else None
            except Exception:                            # noqa: BLE001 - unreadable: no log of it
                infos = None
            toc = _fitting_log_toc(d, infos)
            if not toc or _disc_id_media(conn, None, [ma.mb_discid(toc)])[0]:
                continue                                 # (none, or the index knows it: SET-3 at the scan)
            rels = self._disc_id_releases(toc)
            if rels is None:
                return (f"MusicBrainz did not answer for the disc ID of '{Path(d).name}' (its rip log), so it "
                        f"could not be checked - it may prove another release (OUT-4)"), more
            if rels and not any(int(m.get(i, -1)) in rels.get(str(gid), (set(), 0))[0] for gid, m in ranked):
                return (f"the disc ID of '{Path(d).name}' (its rip log) is on MusicBrainz release "
                        f"{', '.join(sorted(rels)[:3])}, not on it (SET-3)"), more
            more[i] = {(str(g), int(p)) for g, (pos, _n) in rels.items() for p in pos}
        return "", more

    def _lengths_album_only(self, prop, gids, conn=None, rule="SET-1"):
        """SET-1 / SET-2 / IDX-1 (PRF-1, ORG-1; owner, 2026-12-11, superseding decision 43's "inferred"
        pressing): a release found by its discs' lengths alone - nothing of your copy proving it, one
        release holding them or several alike (GIDS) - is the album, never its pressing: its tags kept
        to the album's (_album_only: no release IDs, label, catalogue number, barcode, country, ASIN,
        pressing date or media; disc and track numbers where every holder has one layout), album only,
        TAGMENDER_PRESSING=original, the notes saying why. PROP unchanged under the test hook
        TAGMENDER_TESTS_UNPROVEN_EXACT (fixtures written before PRF-1 testing other rules on a pick)."""
        if _unproven_exact() or prop.status != "identified":
            return prop
        import release_index
        conn = conn if conn is not None else _index_conn()
        tied = []
        for gid in dict.fromkeys(str(x) for x in gids if x):
            rel = None
            try:
                rid = release_index.release_id_for_gid(conn, gid) if conn is not None else None
                rel = release_index.release_info(conn, rid) if rid else None
            except Exception:                            # noqa: BLE001 - a broken index: no layout known
                rel = None
            audio = [m for m in (rel or {}).get("media") or () if m.get("is_audio")]
            tied.append({"source": "mb", "id": gid, "formats": [str(m.get("format") or "") for m in audio],
                         "layout": [int(m.get("track_count") or 0) for m in audio], "year": None,
                         "label": None, "country": None})
        prop = self._album_only(prop, {"tied": tied, "unproven": True})
        note = (f"found by its discs' lengths alone ({rule}): the album's tags, no pressing's - nothing of your "
                f"copy (a disc ID, barcode or catalogue number) proves which release it is (PRF-1, ORG-1)")
        prop.notes = list(prop.notes or []) + [note]
        prop.pressing_tier, prop.pressing_notes = "original", note
        self._own_guess_taken_back(prop)
        return prop

    def _own_guess_taken_back(self, p) -> None:
        """SET-1 / IDX-1 / TAG-3 (PRF-1; third and fourth review, 2026-12-11): album only P over files holding a
        release ID TagMender's own earlier job wrote that nothing of your copy decided (_tagmenders_own_id:
        0.9.40's release found by lengths alone - marked TAGMENDER_PRESSING=inferred, or unmarked, "proven" by
        implication) takes back what that job wrote of it - its release IDs, release track IDs, label,
        catalogue number, barcode, country, media, ASIN - as before the job, removed where the field was empty
        (_restore_own: TagMender's job history; only what its job wrote and nobody changed since; never a field
        your field policy preserves or locks, nor one the album only writes itself). Nothing is taken back
        while a database is out or the guessed release cannot be read (no evidence of what is its own). While
        such a release ID stays in a file - your field policy keeps it, no job history shows what it held
        before (pruned, another computer), or nothing could be taken back now - the mark stays
        TAGMENDER_PRESSING=inferred (P's pressing tier), never "original": a later plan never reads that ID as
        the release your files name (_files_named), and a run after this one changes nothing."""
        import tagio
        held, marked = {}, {}
        for f in p.files:
            try:
                t = tagio.read(str(f))
            except Exception:                            # noqa: BLE001 - unreadable: nothing of it known
                continue
            if not _tagmenders_own_id(f, t):
                continue                                 # (no pick of TagMender's: your files' own ID)
            for field in ma.RELEASE_ID_FIELDS:
                ids = {ma.norm_release_id(field, v) for v in t.get(field) or ()} - {""}
                if ids:
                    held.setdefault(field, set()).update(ids)
                    marked.setdefault(str(f), set()).add(field)
        if not held:
            return
        clash = {field: dict.fromkeys(sorted(ids), "TagMender's own guess") for field, ids in held.items()}
        back = {}
        # (only where TagMender's job history has every file - else nothing could be taken back: no look-up)
        facts = [self._release_facts(field, x) for field, ids in sorted(held.items()) for x in sorted(ids)] \
            if ma.tagmender_pressing_writes([str(f) for f in p.files]) else []
        if facts and all(facts) and not _provider_failed(p.provider_errors or {}):
            first = {str(v)[:4] for t in p.targets for k in ("originaldate", "originalyear") for v in t.get(k) or ()}
            back = self._restore_own(p.files, clash, facts, {}, {f: set() for f in ma.RELEASE_ID_FIELDS}, first)
            mine = {str(f): t for f, t in zip(p.files, p.targets or ())}
            # (fourth review: a field your policy preserves or locks stays - the plan keeps it, plan.Planner - so
            # it is never counted as taken back: a kept release ID keeps its mark below)
            back = {f: {k: v for k, v in b.items() if not (mine.get(f) or {}).get(k)
                        and self.profile.policy(k) not in ("preserve", "lock")} for f, b in back.items()}
            back = {f: b for f, b in back.items() if b}
        refs = ", ".join(f"{'MusicBrainz' if f == 'musicbrainz_albumid' else 'Discogs'} release {x}"
                         for f, ids in sorted(held.items()) for x in sorted(ids))
        if back:
            restore = {f: dict(v) for f, v in (getattr(p, "restore", None) or {}).items()}
            for f, b in back.items():
                restore.setdefault(f, {}).update(b)
            p.restore = restore
            p.notes = list(p.notes or []) + [
                f"what TagMender's earlier job wrote as its own pick, {refs}, which nothing of your copy proved, is "
                f"taken back - {', '.join(sorted({k for b in back.values() for k in b}))} as before that job (TAG-3)"]
        if any(field not in back.get(f, {}) for f, fields in marked.items() for field in fields):
            p.pressing_tier = "inferred"
            kept = sorted({fld for fields in marked.values() for fld in fields
                           if self.profile.policy(fld) in ("preserve", "lock")})
            why = (f"your field policy keeps {', '.join(kept)}" if kept else
                   "what they held before that job is not in TagMender's job history, or could not be read now")
            p.notes = list(p.notes or []) + [
                f"the release ID TagMender's earlier job wrote as its own pick, {refs}, stays in your files ({why}): "
                f"still marked inferred - never read as the release your files name (PRF-1)"]

    def _albums_chosen(self, parts):
        """DSC-11: the choices (force) with a release you chose for a joined row of album folders
        (kept under its first folder, naming every file of it) given to each folder it covers as
        that folder's own - each album then planned alone with it (exact: _sure) and joined as
        usual. A choice covering one folder only stays as it was. A new dict; force unchanged."""
        force = dict(getattr(self, "force", None) or {})
        mine = [{os.path.realpath(str(f)) for f in q.files} for q in parts]
        given = {}
        for v in list(force.values()):
            for c in ([v] if isinstance(v, dict) else v if isinstance(v, list) else []):
                if not isinstance(c, dict) or not c.get("ref") or c.get("only"):
                    continue
                named = {os.path.realpath(str(f)) for f in c.get("files") or []}
                covered = [i for i, m in enumerate(mine) if m and m <= named]
                if len(covered) < 2:
                    continue
                for i in covered:
                    k = os.path.realpath(str(parts[i].folder))
                    given.setdefault(k, []).append({"ref": c["ref"], "files": [str(f) for f in parts[i].files]})
        for k, cs in given.items():
            v = force.get(k)
            # (a folder's other albums keep their own choices; its covered albums take the joined one)
            covered = {os.path.realpath(f) for c in cs for f in c["files"]}
            rest = [c for c in ([v] if isinstance(v, dict) else v if isinstance(v, list) else [])
                    if isinstance(c, dict) and not {os.path.realpath(str(f)) for f in c.get("files") or []} <= covered]
            force[k] = cs + rest
        return force

    def _chosen_join(self, folder: Path, parts) -> set:
        """DSC-10: the parts a release you chose for several of them together names (the
        joined row's Change Release): their indexes, else none."""
        v = (getattr(self, "force", None) or {}).get(os.path.realpath(str(folder)))
        for c in ([v] if isinstance(v, dict) else v if isinstance(v, list) else []):
            if not isinstance(c, dict) or not c.get("ref"):
                continue
            named = {os.path.realpath(str(f)) for f in c.get("files") or []}
            covered = {i for i, q in enumerate(parts) if {os.path.realpath(str(f)) for f in q.files} <= named}
            if len(covered) >= 2:
                return covered
        return set()

    def _release_cand(self, kind, rid):
        """A MusicBrainz ("mb") or Discogs release as the matcher's candidate (its tracks, disc
        by disc), from the cache the match itself read it into; None when it cannot be had."""
        try:
            if kind == "mb":
                det = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                         f"?inc=recordings+artist-credits+labels+url-rels+release-groups&fmt=json", "mb")
                cand = ma.mb_candidate(det) if det else None
                if cand and not cand.get("layers"):
                    # (its tracks' and recordings' IDs, each on its disc: a file tagged with one
                    # is that track - an ID on two discs says nothing)
                    ids = {}
                    audio = [m for m in det.get("media") or []
                             if str(m.get("format") or "").lower() not in ma._MB_VIDEO_FORMATS]
                    for n, m in enumerate(audio, 1):
                        for t in m.get("tracks") or []:
                            for x in (t.get("id"), (t.get("recording") or {}).get("id")):
                                if x:
                                    ids.setdefault(str(x).lower(), set()).add(n)
                    cand["track_ids"] = {x: next(iter(v)) for x, v in ids.items() if len(v) == 1}
                return cand
            det = self.http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            if not det or self.dm is None:
                return None
            cand = ma.discogs_candidate(det, self.dm)
            # (its audio discs as its formats name them: a DVD-Video listed "2-1" ... is none, MED-11)
            cand["audio_shape"], cand["shape_unsure"] = _discogs_shape(det, cand)
            return cand
        except Exception as exc:                           # (no claim then: each folder as planned)
            self.log.warning("release %s %s for a set's claim: %s", kind, rid, exc)
            return None

    @staticmethod
    def _release_of(p):
        """("mb" | "discogs", release ID) a Proposal names, or None."""
        prov = str(getattr(p, "provider", "") or "")
        kind = "mb" if prov.startswith("musicbrainz") else "discogs" if prov.startswith("discogs") else None
        return (kind, str(p.release_id)) if kind and p.release_id else None

    def _sure(self, p) -> bool:
        """DSC-10: a release proven for an album at the profile's auto threshold at least."""
        return p.status == "identified" and planmod.tier_of(p) == "exact" and \
            float(p.confidence or 0) >= planmod._threshold(self.profile, "auto_min_confidence")

    def _suggested_set(self, p) -> bool:
        """DSC-10 / TIE-1: the album is album known only because its pressings tie and a tie-break
        suggested one (Proposal.suggested), at the profile's auto threshold at least: as sure of
        the album as _sure, the pressing proposed."""
        sg = getattr(p, "suggested", None) or {}
        return p.status == "identified" and planmod.tier_of(p) == "album_only" and bool(sg.get("id")) and \
            float(p.confidence or 0) >= planmod._threshold(self.profile, "auto_min_confidence")

    @staticmethod
    def _suggested_key(p):
        """("mb" | "discogs", ID) of the release suggested for p (TIE-1), or None."""
        sg = getattr(p, "suggested", None) or {}
        if not sg.get("id"):
            return None
        return ("mb" if sg.get("source") in ("mb", "musicbrainz") else "discogs", str(sg["id"]))

    def _same_release(self, key, q, cand) -> bool:
        """DSC-10: Proposal q's release is the release key (cand): _same_key."""
        other = self._release_of(q)
        return other is not None and self._same_key(key, other, cand)

    def _same_key(self, key, other, cand) -> bool:
        """DSC-10: release other ("mb" | "discogs", ID) is release key (cand): the same ID, or the
        same pressing on the other database - linked to it, with as many audio discs and tracks
        (a one-disc release that links the box it came in is no twin of the box)."""
        if other == key:
            return True
        if key[0] == "mb" and other[0] == "discogs":
            twin = self._release_cand(*other)
            linked = other[1] in {str(x) for x in cand.get("discogs_ids") or ()} | {str(cand.get("discogs_id") or "")}
        elif key[0] == "discogs" and other[0] == "mb":
            twin = self._release_cand(*other)
            linked = bool(twin) and key[1] in {str(x) for x in twin.get("discogs_ids") or ()} | \
                {str(twin.get("discogs_id") or "")}
        else:
            return False
        return linked and bool(twin) and _disc_shape(twin) == _disc_shape(cand)

    def _discogs_twin(self, best, rel, dgid, album=None, against=None) -> str:
        """TAG-4: of the Discogs releases a MusicBrainz release links (best's discogs_ids, dgid
        first), the first that is the same pressing by its discs: as many audio discs with as
        many tracks (in all within a tenth: Discogs lists headings and index tracks its own way)
        - or its CDs only, the MusicBrainz release's leading discs track for track, when every
        other disc of it is no CD (a DVD-Audio Discogs lists apart, IDM-1). "" when none is (a
        3-CD edition linking its 1-CD bonus EP). The MusicBrainz release's discs are rel's
        (fetched), else the match's own when it is the whole release (not one disc of it,
        BOX-2). Unknown shapes keep dgid. PRF-6: one whose format your copy (ALBUM) contradicts -
        an MP3-only download for lossless files, another medium than your copy's - is no twin
        either (a clue against the MusicBrainz release too counts for neither: DGL-1, as PRF-7): its
        reasons appended to AGAINST."""
        mine, fmts, c = [], [], None
        if rel:
            try:
                c = ma.mb_candidate(rel)
                mine, fmts = _disc_shape(c), list(c.get("media_formats") or [])
            except Exception:
                mine = []
        elif not best.get("box_disc") and not best.get("slots") and isinstance(best.get("tracks"), list):
            c = best
            mine, fmts = _disc_shape(best), list(best.get("media_formats") or [])
        if not mine:
            return dgid
        # (DGL-1 / PRF-7: a clue against the MusicBrainz pick too - "not ripped from this CD" on both
        # CDs your barcode names, Mr. Big - Bump Ahead - says nothing against its twin: only what is
        # against the Discogs entry alone counts, as match_core.discogs_beside counts it)
        pick_bad = set(mc.format_against_copy(album, c)) if album and c else set()
        ids = [str(dgid)] + [str(x) for x in best.get("discogs_ids") or () if str(x) != str(dgid)]
        for x in ids:
            try:
                det = self.http.get_json(f"https://api.discogs.com/releases/{x}", "discogs")
                theirs, _video = _discogs_shape(det, ma.discogs_candidate(det, self.dm)) if det else ([], False)
            except ma.AuthError:
                raise
            except Exception:
                return dgid                              # (cannot be read now: as before)
            if not theirs:
                return dgid
            # (disc for disc the same tracks - a tenth's leeway only where Discogs lists headings or
            # index tracks its own way: 9 tracks and the 10 of a bonus edition are two releases)
            loose = any(str(t.get("type_") or "track") in ("heading", "index") for t in det.get("tracklist") or [])
            same = theirs == mine or (loose and len(theirs) == len(mine)
                                      and abs(sum(theirs) - sum(mine)) <= max(1, sum(mine) // 10))
            cds = len(theirs) < len(mine) and theirs == mine[:len(theirs)] and len(fmts) == len(mine) and \
                all(mc.medium_type(f) != "cd" for f in fmts[len(theirs):])
            if same or cds:
                # PRF-6: the same discs, but a format your copy cannot be (Low Roar - ross.: MusicBrainz's
                # release proven by your barcode links Discogs 14378803, an MP3-only download, beside
                # your FLAC files) - no twin of your pressing: the album's tags only (_identified)
                bad = [b for b in (mc.format_against_copy(album, ma.discogs_candidate(det, self.dm)) if album else [])
                       if b not in pick_bad]
                if not bad:
                    return x
                self.log.info("Discogs %s linked by MusicBrainz %s is not your copy's pressing: %s", x,
                              best.get("mb_id") or best.get("id"), "; ".join(bad))
                if against is not None:
                    against.append((x, bad))
                continue
            self.log.info("Discogs %s linked by MusicBrainz %s is another release: %d disc(s) of %d track(s), "
                          "not %d of %d", x, best.get("mb_id") or best.get("id"), len(theirs), sum(theirs),
                          len(mine), sum(mine))
        return ""

    def _stale_other_ids(self, prop):
        """TAG-4: a release ID of the other database your files carry, where the release written
        has no twin there (none of that database's IDs is written): taken off when TagMender's own
        earlier job wrote it (REP-1: the value it left, still there), or when its release is shown
        to be another pressing - another number of audio discs than the release written, or
        TAG-3's evidence (_another_pressing). Another tagger's ID nothing shows to be another
        pressing stays. The plan says what is taken off and why."""
        import tagio
        if prop.status != "identified" or planmod.tier_of(prop) != "exact" or not prop.targets:
            return
        has = {k for t in prop.targets for k in ("musicbrainz_albumid", "discogs_release_id") if t.get(k)}
        if has == {"musicbrainz_albumid"}:
            field, kind, name = "discogs_release_id", "discogs", "Discogs"
        elif has == {"discogs_release_id"}:
            field, kind, name = "musicbrainz_albumid", "mb", "MusicBrainz"
        else:
            return
        if str(getattr(self, "source", "") or "").endswith("_only"):
            return                                       # (follow_source takes them all off)
        asks = bool(getattr(self, "use_discogs" if kind == "discogs" else "use_mb", False)) and \
            not (prop.provider_errors or {}).get("discogs" if kind == "discogs" else "musicbrainz")
        totals = {str((t.get("totaldiscs") or [""])[0]).strip() for t in prop.targets} - {""}
        mine = int(next(iter(totals))) if len(totals) == 1 and next(iter(totals)).isdigit() else 0
        try:
            owned = ma._own_index()
        except Exception:
            owned = {}
        why_of = {}

        def why(v, f):
            if v not in why_of:
                own = owned.get(str(f)) or owned.get(os.path.realpath(str(f))) or (frozenset(), frozenset())
                ours = {str(x).lower() for x in own[0 if kind == "mb" else 1]}
                if str(v).lower() in ours:
                    why_of[v] = "TagMender's earlier job wrote it"
                else:
                    shape, unsure = [], False
                    try:
                        c = self._release_cand(kind, v) if asks else None     # (never a database left out)
                        shape = _disc_shape(c) if c else []
                        unsure = bool(c and c.get("shape_unsure"))
                    except Exception:
                        shape = []
                    # (never by the count alone while it is unsure - a DVD or Blu-ray in its formats, or
                    # formats counting other discs than its tracklist: TAG-3's evidence then)
                    if shape and mine and len(shape) != mine and not unsure:
                        why_of[v] = f"another pressing: {len(shape)} disc(s), not {mine}"
                    else:
                        try:
                            ev = self._another_pressing(prop, getattr(prop, "release_view", None), field, v)[0] \
                                if asks else ""
                        except Exception:
                            ev = ""
                        why_of[v] = f"another pressing: {ev}" if ev else ""
            return why_of[v]
        told = {}
        for f, t in zip(prop.files, prop.targets):
            if t.get(field) or field in (t.get("~remove") or ()):
                continue                                 # (written, or taken off already: follow_source, TAG-3)
            try:
                had = [str(v) for v in tagio.read(f).get(field) or [] if str(v)]
            except Exception:
                continue
            if had and all(why(v, f) for v in had):
                t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + [field]))
                for v in had:
                    told.setdefault(v, why(v, f))
        for v, w in told.items():
            note = f"takes off your {name} release ID {v} ({w}): the release written has none there"
            prop.notes = list(prop.notes or []) + [note]

    @staticmethod
    def _foreign_ids(files) -> set:
        """DSC-10: the releases your files name by their own release IDs ("mb" | "discogs", ID)
        that another tagger wrote: a file TagMender tagged (its TAGMENDER mark) says only what an
        earlier job of TagMender's chose, which is no proof (REP-1)."""
        out = set()
        for f in files:
            m = ex.read_meta(f)
            if _first(m, "tagmender"):
                continue
            for kind, tags in (("mb", ("musicbrainz_albumid",)), ("discogs", ("discogs_release_id", "discogs_releaseid"))):
                for t in tags:
                    v = _first(m, t).strip()
                    if v:
                        out.add((kind, v.lower() if kind == "mb" else v))
        return out

    @staticmethod
    def _own_proof(p, against="mb") -> bool:
        """DSC-10: an album's match rests on its own copy: its barcode or catalogue number is on
        the release it was matched to - or its disc's table of contents is, when the release
        it is weighed against (against: "mb" | "discogs") is one that would list that disc ID
        too (MusicBrainz's; Discogs lists none, so a disc of a box pressed as the standalone CD
        is no proof against the box)."""
        return p.status == "identified" and bool(
            getattr(p, "own_number", False) or getattr(p, "number_proven", False)
            or (against == "mb" and getattr(p, "toc_proven", False)))

    def _fits_discs(self, folder: Path, files, cand, tight=False) -> list:
        """DSC-10: the discs of the release cand whose every track one file of folder is, in
        order: as many tracks as files, each title agreeing and each length within the
        matcher's tolerance (a track listing no length fits none). tight: each length within
        TIGHT_S - as a disc's table of contents measures it, the same master and pressing."""
        mine = {str(f) for f in files}
        ids = cand.get("track_ids") or {}
        if ids:
            # (a file's own track or recording ID on the release decides its disc outright)
            hit = []
            for f in files:
                m = ex.read_meta(f)
                own = {str(v).lower() for k in ("musicbrainz_trackid", "musicbrainz_releasetrackid",
                                                "musicbrainz_recordingid") for v in m.get(k) or []}
                hit.append({ids[x] for x in own if x in ids})
            if any(hit):
                ds = set().union(*hit)
                if len(ds) != 1 or not all(hit):
                    return []                            # (its files on two discs, or some on none)
                d = next(iter(ds))
                count = sum(1 for t in cand.get("tracks") or [] if int(t.get("disc") or 1) == d)
                return [d] if count == len(mine) else []
        album = ma.read_album(folder, folder.parent.name, folder.name)
        tracks = [t for t in album.get("tracks") or [] if str(t.get("path")) in mine]
        if len(tracks) != len(mine):
            return []
        if len(tracks) < self.FIT_MIN_TRACKS and sum(float(t.get("secs") or 0) for t in tracks) < self.FIT_MIN_SECONDS:
            return []                                    # (a short disc of a track or two: any interview fits)
        tol_s, tol_pct = float(self.cfg.get("duration_tol_s", 3.0)), float(self.cfg.get("duration_tol_pct", 0.015))
        if tight:
            tol_s, tol_pct = self.TIGHT_S, 0.0
        by_disc = {}
        for t in cand.get("tracks") or []:
            by_disc.setdefault(int(t.get("disc") or 1), []).append(t)
        out = []
        for d, ct in sorted(by_disc.items()):
            if len(ct) != len(tracks):
                continue
            if all(mc.track_titles_agree(a.get("title"), b.get("title")) and float(b.get("secs") or 0) > 0
                   and float(a.get("secs") or 0) > 0
                   and abs(float(a["secs"]) - float(b["secs"])) <= max(tol_s, tol_pct * float(b["secs"]))
                   for a, b in zip(tracks, ct)):
                out.append(d)
        return out

    TIGHT_S = 1.0          # (DSC-10: lengths as one disc's table of contents gives them, to the second)
    FIT_MIN_TRACKS = 3     # (DSC-10: a disc fits by its titles and lengths with this many tracks,
    FIT_MIN_SECONDS = 600  # or this long: never a one-track 11 s "Interview")

    @staticmethod
    def _complete(p) -> bool:
        """DSC-10: an album matched to a release it holds whole (no track of it missing)."""
        return p.status == "identified" and "incomplete_album" not in (p.reason_codes or [])

    def _fits_run(self, part, cand, positions) -> bool:
        """DSC-25: PART's files, in their track order, are the release cand's tracks at POSITIONS
        (1-based, one disc) - each title agreeing and each length within TIGHT_S of the listed one
        (a track listing no length fits none)."""
        d = next(iter({Path(f).parent for f in part.files}))
        mine = {str(f) for f in part.files}
        album = ma.read_album(d, d.parent.name, d.name)
        tracks = [t for t in album.get("tracks") or [] if str(t.get("path")) in mine]
        ct = [t for t in cand.get("tracks") or [] if int(t.get("disc") or 1) == 1]
        if len(tracks) != len(mine) or len(tracks) != len(positions) or max(positions, default=0) > len(ct):
            return False
        want = [ct[n - 1] for n in positions]
        return all(mc.track_titles_agree(a.get("title"), b.get("title")) and float(b.get("secs") or 0) > 0
                   and float(a.get("secs") or 0) > 0 and abs(float(a["secs"]) - float(b["secs"])) <= self.TIGHT_S
                   for a, b in zip(tracks, want))

    def _claim_split(self, folder: Path, parts, per):
        """DSC-25 (decision 65): one CD split into two folders of a folder named as that CD
        ("2009 - Legrand Jazz + Ascenseur Pour L'Echafaud": "Disc Legrand Jazz" its tracks 1-11,
        "Disc Ascenseur Pour L'Echafaud" its tracks 12-21). The folder matched for sure (_sure) to a
        release of one audio disc, resting on its own copy (_own_proof: its barcode, catalogue number
        or disc ID), whose tracks it holds only in part - one run of them, the others all before or
        all after it - claims the other folder when that folder's files are as many as the tracks
        it lacks, the parent's name names the release (_names_release), and the other folder names
        no other release: not by IDs another tagger wrote (_foreign_ids), not by its own match
        resting on its own copy, nor by its tags showing a release apart (_separate_releases: its
        own barcode, catalogue number or year). Unless its own copy proves the same release too
        (both halves' scans), its files are the lacking tracks to the second (TIGHT_S, as a disc's
        table of contents gives them) and by title, in order. The two are read as the one disc
        (Engine._forced, every file on disc 1, in the order the files' own track numbers give -
        a split numbered from 1 in each folder interleaves and fails the lengths: never joined)
        and kept only when the whole is that release, exact, every track there and every length
        agreeing - never a pressing the copy does not prove. Then (its Proposal, {folder: 1}, the
        words for the note) - or None."""
        if len(parts) != 2 or len(per) != 2 or any(len(ps) != 1 for _i, _part, ps in per):
            return None
        dirs = {i: {Path(f).parent for f in part.files} for i, part, _ps in per}
        if any(len(d) != 1 for d in dirs.values()) or len({next(iter(d)) for d in dirs.values()}) != 2:
            return None

        def first(t, k):
            return str((t.get(k) or [""])[0]).partition("/")[0].strip()
        claims = []
        for i, part, (p,) in per:
            key = self._release_of(p)
            if key is None or not self._sure(p) or self._complete(p) or not self._own_proof(p, key[0]):
                continue
            ts = p.targets or []
            nums = [first(t, "tracknumber") for t in ts]
            if len(ts) != len(p.files or []) or not all(n.isdigit() for n in nums) or \
                    {first(t, "discnumber") or "1" for t in ts} != {"1"} or \
                    {first(t, "totaldiscs") or "1" for t in ts} != {"1"}:
                continue                                 # (a release of one audio disc only)
            totals = {first(t, "totaltracks") for t in ts}
            if len(totals) != 1 or not next(iter(totals)).isdigit():
                continue
            total, own = int(next(iter(totals))), sorted(int(n) for n in nums)
            if own != list(range(own[0], own[-1] + 1)) or len(own) >= total or own[0] != 1 and own[-1] != total:
                continue                                 # (its tracks one run, the others before or after)
            claims.append((i, part, p, key, own, total))
        both = len(claims) == 2 and claims[0][3] == claims[1][3] and \
            not set(claims[0][4]) & set(claims[1][4]) and claims[0][5] == claims[1][5]
        if len(claims) != 1 and not both:
            return None                                  # (both halves proven: the same CD, its runs apart)
        i, part, p, key, own, total = claims[0]
        j, other, (q,) = next((j, o, ps) for j, o, ps in per if j != i)
        if len(other.files) != total - len(own):
            return None
        cand = self._release_cand(*key)
        if not cand:
            return None
        if any(not self._same_key(key, x, cand) for x in self._foreign_ids(other.files)):
            return None                                  # (another tagger's IDs name another release)
        if self._own_proof(q, key[0]) and not self._same_release(key, q, cand):
            return None                                  # (its own copy proves another release)
        if _separate_releases([part, other]):
            return None                                  # (their own codes or years: two releases)
        if not both and not self._fits_run(other, cand, [n for n in range(1, total + 1) if n not in own]):
            self.log.info("%s: '%s' is not the tracks %s lacks to the second: its two folders planned alone",
                          folder, Path(other.files[0]).parent.name, key[1])
            return None
        if not _names_release(folder.name, cand.get("title") or "", cand.get("year") or "", cand.get("label") or "",
                              tuple(cand.get("catnos") or ()) + tuple(cand.get("barcodes") or ())):
            self.log.info("%s: not named as %s: its two folders planned alone", folder, key[1])
            return None
        before = own[0] != 1                             # (the other folder's tracks come first)
        lead, tail = (other, part) if before else (part, other)
        files = list(lead.files) + list(tail.files)
        mapping = {next(iter(dirs[i])): 1, next(iter(dirs[j])): 1}
        ref = f"https://musicbrainz.org/release/{key[1]}" if key[0] == "mb" else \
            f"https://www.discogs.com/release/{key[1]}"
        prop = self._forced(Group(folder, files, []), ref, discs=mapping, claimed=p, release=key)
        if prop.status != "identified" or planmod.tier_of(prop) != "exact" or not self._complete(prop) or \
                not getattr(prop, "all_lengths", False) or len(prop.files or []) != total:
            self.log.info("%s: its two folders are not %s whole, every length agreeing: planned alone", folder, key[1])
            return None
        if not self._sure(prop):
            # (scored as one album its title is the CD's, which one half's tags do not carry: proven
            # by the claiming half's copy and every length of the whole)
            prop.confidence = max(float(prop.confidence or 0), float(p.confidence or 0))
        n_lead = len(lead.files)
        how = (f"'{Path(lead.files[0]).parent.name}' -> tracks 1-{n_lead}, "
               f"'{Path(tail.files[0]).parent.name}' -> tracks {n_lead + 1}-{total} "
               f"({_release_words(prop)}; proven by '{Path(part.files[0]).parent.name}', every length agreeing: DSC-25)")
        prop.evidence = list(prop.evidence or []) + [
            f"one CD in 2 folders: '{Path(part.files[0]).parent.name}' proves it by its own copy, "
            f"'{Path(other.files[0]).parent.name}' holds the {len(other.files)} tracks it lacks (DSC-25)"]
        return prop, mapping, how

    def _claim(self, folder: Path, parts, per, named_only=False):
        """DSC-10 (A): a folder matched for sure (_sure) to a release of more audio discs than it
        holds claims its sibling folders when they hold every other disc of it, each fitting
        one disc: its own match is that release (or its twin), or its files' track or recording
        IDs are that disc's, or else its every title and length in order (_fits_discs; three
        tracks or ten minutes at least). A sibling stays apart when its files name another
        release by IDs another tagger wrote (_foreign_ids), or its own match is another release
        resting on its own copy: its barcode or catalogue number - or its disc ID, unless its
        every length is this disc's to the second (TIGHT_S). A folder fitting two discs, two
        fitting one, a disc of the release no folder holds: no claim. The release claiming the
        most folders wins; two claiming as many, neither. The joined album must itself be proven
        at the auto threshold. Then (its Proposal, {folder: disc}, "") - or None. Folders that
        are all discs of one release with discs not here yet wait for them (_set_arriving)."""
        claims, seen = [], set()
        dir_of = {i: next(iter({Path(f).parent for f in part.files})) for i, part, _ps in per}
        for i, part, ps in per:
            if len(ps) != 1 or not self._sure(ps[0]):
                continue
            p = ps[0]
            key = self._release_of(p)
            own = {str((t.get("discnumber") or [""])[0]).partition("/")[0].strip() for t in p.targets or []}
            totals = {str((t.get("totaldiscs") or [""])[0]).strip() for t in p.targets or []}
            if key is None or key in seen or len(own) != 1 or not next(iter(own)).isdigit():
                continue
            total = int(next(iter(totals))) if len(totals) == 1 and next(iter(totals)).isdigit() else 0
            if not 2 <= total <= len(parts):
                continue                                 # (no release of more discs, or more than are here)
            seen.add(key)
            cand = self._release_cand(*key)
            discs = set(range(1, len(_disc_shape(cand)) + 1)) if cand else set()
            if len(discs) < 2:
                continue
            mapping, fits = {dir_of[i]: int(next(iter(own)))}, {}
            # (DSC-16: each folder's disc proven on its own - by its copy, never by lengths alone:
            # the claimer's match resting on its barcode, catalogue number or exact disc ID, or its
            # disc ID on the disc it is)
            proven = {dir_of[i]} if (self._own_proof(p, key[0]) or int(next(iter(own))) in
                                     self._disc_id_on(dir_of[i], key)) else set()
            unproven = {}                                # (folder: why its disc is not proven)
            by_id = set()                                # (proven by its disc ID only, its own match another's)
            for j, other, ops in per:
                if j == i:
                    continue
                d = dir_of[j]
                if any(not self._same_key(key, x, cand) for x in self._foreign_ids(other.files)):
                    continue                             # (another tagger's IDs name another release)
                proof = [q for q in ops if self._own_proof(q, key[0]) and not self._same_release(key, q, cand)]
                if any(q.own_number or q.number_proven for q in proof):
                    continue                             # (its own barcode or catalogue number: another release)
                # DSC-16: its rip log's exact disc ID on this release's medium is that disc, whatever
                # another release sharing the disc ID its own match found (a two-track single
                # pressed from the box's same disc: Joy Division - 1977-1980, disc 5 "Atmosphere")
                on = [n for n in sorted(self._disc_id_on(d, key)) if n not in mapping.values()]
                if on:
                    if len(on) == 1:
                        fits[d] = on[0]
                        proven.add(d)
                        if any(self._sure(q) and not self._same_release(key, q, cand) for q in ops):
                            by_id.add(d)
                    continue
                if proof and len(self._fits_discs(d, other.files, cand, tight=True)) != 1:
                    continue                             # (its disc ID proves another release, and its
                                                         # lengths are not this one's to the second)
                    # (its own match is this release - or its twin on the other database: its disc)
                same = [q for q in ops if self._sure(q) and self._same_release(key, q, cand)]
                theirs = {str((t.get("discnumber") or [""])[0]).partition("/")[0].strip()
                          for q in same for t in q.targets or []}
                if len(ops) == 1 and same and len(theirs) == 1 and next(iter(theirs)).isdigit():
                    found = [int(next(iter(theirs)))]
                    if self._own_proof(same[0], key[0]):
                        proven.add(d)                    # (its own match rests on its copy)
                    else:
                        unproven[d] = "its own match to it rests on its track lengths alone"
                else:
                    found = self._fits_discs(d, other.files, cand)
                    unproven[d] = ("its disc ID is on another release" if proof else
                                   "only its track lengths fit")
                found = [n for n in found if n not in mapping.values()]
                if len(found) == 1:
                    fits[d] = found[0]
            taken = list(fits.values())
            mapping.update({d: n for d, n in fits.items() if taken.count(n) == 1})
            if set(mapping.values()) == discs and len(mapping) == len(discs):
                if dir_of[i] not in proven:
                    unproven[dir_of[i]] = "its own match to it rests on its track lengths alone"
                claims.append((len(mapping), key, p, mapping, proven, by_id, cand, unproven))
        self._set_arriving(parts, per)
        if not claims:
            return None
        claims.sort(key=lambda c: -c[0])
        if len(claims) > 1 and claims[1][0] == claims[0][0]:
            self.log.info("%s: %s and %s each claim %d folders: each planned alone", folder,
                          claims[0][1], claims[1][1], claims[0][0])
            return None
        _n, (kind, rid), claimer, mapping, proven, by_id, cand, unproven = claims[0]
        c = cand or {}
        named = _names_release(folder.name, c.get("title") or "", c.get("year") or "", c.get("label") or "",
                               tuple(c.get("catnos") or ()) + tuple(c.get("barcodes") or ()),
                               discs=len(mapping))
        says = says_box(folder.name)                    # (box words: a bare CD count says no set here)
        if named_only and not named:
            # (DSC-22: folders their names number nothing are one set only when the folder's name
            # names the release: "2013 - The Original Mono Recordings")
            self.log.info("%s: not named as %s: each planned alone", folder, rid)
            return None
        if not (says or named) and self._own_album_released(parts):
            # (DSC-14's guard here too: a disc of its own album's release, the name saying no set)
            self.log.info("%s: a disc's ID is on its own album's release too: each planned alone", folder)
            return None
        if self._named_artist(folder, parts) and not named:
            # (DSC-16: an artist's folder is one set only when its name names that release:
            # "Joy Division - 1977-1980 - 1991 - FLAC" for "1977–1980")
            self.log.info("%s: an artist's folder not named as %s: each planned alone", folder, rid)
            return None
        every = [f for q in parts for f in q.files]
        files = [f for d, _n2 in sorted(mapping.items(), key=lambda x: x[1]) for f in every if Path(f).parent == d]
        joined = Group(folder, files, [f for f in every if f not in files])
        ref = f"https://musicbrainz.org/release/{rid}" if kind == "mb" else f"https://www.discogs.com/release/{rid}"
        prop = self._forced(joined, ref, discs=mapping, claimed=claimer, release=(kind, rid))
        # (proven as one album at the auto threshold, as any album: never on weaker evidence than
        # its folders' own plans had)
        # DSC-16: or every folder's disc proven on its own - its own sure match this release's disc,
        # or its exact disc ID on that disc - the joined album's lengths all agreeing: its score falls
        # only by the set's title, which no disc's tags carry ("Unknown Pleasures" for "1977–1980")
        if not self._sure(prop) and set(proven) == set(mapping) and (named or says) \
                and prop.status == "identified" \
                and planmod.tier_of(prop) == "exact" and _discs_as(prop, mapping) and self._complete(prop) \
                and self._sure(claimer):
            prop.confidence = max(float(prop.confidence or 0), float(claimer.confidence or 0))
            prop.evidence = list(prop.evidence or []) + [
                f"every disc proven on its own: {len(mapping)} folders, each its own match or its disc ID "
                f"on this release (DSC-16)"]
        if not self._sure(prop) and set(mapping) - set(proven) and (named or says) \
                and prop.status == "identified" and planmod.tier_of(prop) == "exact" \
                and _discs_as(prop, mapping) and self._complete(prop) and self._sure(claimer) \
                and set(proven):
            # DSC-16: the folder named as the release, every folder one of its discs, some discs
            # proven by their copy and the others fitted by lengths only (Joy Division - 1977-1980 -
            # 1991: "Unknown Pleasures" ripped from another pressing, its disc ID on POCD-1879;
            # "Still" its disc ID on none): one album of it, the closest - written without a tick and
            # never filed on it (ARCHITECTURE_V2 1b); never each folder planned alone as a box disc of its own
            def said(d):
                # (its rip log's exact disc ID on another release only: your disc is that pressing's,
                # against this release - said, with what ticking writes)
                toc = log_toc_of(d)
                rels = self._disc_id_releases(toc) if toc and key[0] == "mb" else None
                if rels and str(key[1]) not in rels:
                    names = getattr(self, "_disc_id_titles", {})
                    them = ", ".join(f"{names.get(r) or r} ({r})" if names.get(r) else r for r in sorted(rels)[:2])
                    return (f"its disc ID is on another pressing, {them}, not on this release - it is written "
                            f"as disc {mapping[d]} of this release although its disc ID is that pressing's")
                return unproven.get(d) or "not proven by its copy"
            why = "; ".join(f"'{d.name}' (disc {mapping[d]}): {said(d)}"
                            for d in sorted(set(mapping) - set(proven), key=lambda d: mapping[d]))
            if kind == "mb" and any(t.get("discogs_release_id") for t in prop.targets or ()):
                # (DGL-1: a guess writes no Discogs pressing beside it - read again without)
                again = self._forced(joined, ref, discs=mapping, claimed=claimer, release=(kind, rid), guessed=True)
                if again.status == "identified" and planmod.tier_of(again) == "exact":
                    prop = again
            # (ARCHITECTURE_V2 1b: the closest, tagged without a tick, marked Partial, never filed on it)
            note = (f"One album of '{c.get('title') or rid}' ({len(mapping)} discs), but not every disc is proven "
                    f"by your copy: {why}. The folder is tagged as this release where it is.")
            thr = planmod._threshold(self.profile, "auto_min_confidence")
            prop.confidence = min(max(float(prop.confidence or 0), float(claimer.confidence or 0)),
                                  max(0.0, float(thr) - 0.1))
            prop.guessed_pick = True
            prop.notes = list(prop.notes or []) + [note]
            prop.reason_codes = ["disc_not_proven"]
            prop.reason = reasons.encode(note, ["disc_not_proven"])
            self.log.info("%s: %s", folder, note)
            self._finish(prop, joined)
            return prop, mapping, ""
        if not self._sure(prop) or not _discs_as(prop, mapping) or not self._complete(prop):
            self.log.info("%s: the claim of %s is not proven as one album: %s %s", folder, ref,
                          prop.reason, f"{prop.confidence:.1f}")
            return None
        self._finish(prop, joined)
        return prop, mapping, ""

    def _set_arriving(self, parts, per):
        """DSC-10: every folder here matched for sure, each alone, to its own disc of one same
        release of more discs than are here ("Disc 2", "Disc 3" each found as theirs of a 3-CD
        set): a set still being copied in. Each album says which discs are not here yet
        (.awaits): the watcher waits for them; a plan plans each folder alone meanwhile. Nothing
        is fetched for it."""
        if len(per) != len(parts) or any(len(ps) != 1 or not self._sure(ps[0]) for _i, _p, ps in per):
            return
        keys = {self._release_of(ps[0]) for _i, _p, ps in per}
        discs, totals = [], set()
        for _i, _p, ps in per:
            t = ps[0].targets or [{}]
            discs.append(str((t[0].get("discnumber") or [""])[0]).partition("/")[0].strip())
            totals.add(str((t[0].get("totaldiscs") or [""])[0]).strip())
        if len(keys) != 1 or None in keys or len(totals) != 1 or not all(d.isdigit() for d in discs) or \
                len(set(discs)) != len(discs) or not next(iter(totals)).isdigit():
            return
        n = int(next(iter(totals)))
        gone = [d for d in range(1, n + 1) if str(d) not in discs]
        if not gone or len(gone) + len(discs) != n:
            return
        words = f"disc{'s' if len(gone) > 1 else ''} {', '.join(map(str, gone))} of {n} " \
                f"{'are' if len(gone) > 1 else 'is'} not here yet"
        for _i, _p, ps in per:
            ps[0].awaits = words

    def _set_search(self, folder: Path, parts, per):
        """DSC-10 (B): disc folders numbered 1 to k (release_set_shape "discs") searched for as
        one set, then as their leading discs 1 to j (j from k-1 down to 2), at most
        SET_TRIAL_MAX_SEARCHES searches: accepted only when a release is proven for them at the
        auto threshold, holding exactly those discs (its audio discs, MED-17), every file its
        own track of the disc its folder numbers, none missing - and no disc's own match
        resting on its own copy is another release. Never for folders each matched for sure to
        a release of its own held whole (a series' volumes), nor for folders their own codes or
        years show to be separate releases (as DSC-9). DSC-24: a set named by its folder - its
        discs "CDn - Title" - is searched for whole whatever its discs' own matches, and a release
        of that name holding every disc at its number is the album, album only too (_named_set_pick).
        Then (Proposal, {folder: disc}, how) - or None."""
        named_set = _disc_set_named(folder, parts)
        if all(len(ps) == 1 and self._sure(ps[0]) and self._complete(ps[0]) for _i, _p, ps in per) and \
                len({self._release_of(ps[0]) for _i, _p, ps in per}) == len(per) and \
                not (named_set and _scans_name_set(folder)):
            # (each a release of its own, held whole - DSC-24: unless the set's own scans are named after
            # it too, "Great_Sessions_cd_01_cover.jpg": then its name is searched for all the same)
            return None
        if _separate_releases(parts) or self._named_artist(folder, parts):
            return None                                  # (DSC-16: never searched for in an artist's folder)
        every = [f for q in parts for f in q.files]
        order = sorted({Path(f).parent for f in every}, key=lambda d: _lead_key(d.name))
        k = len(order)
        runs = ([k] + list(range(k - 1, 1, -1)))[:SET_TRIAL_MAX_SEARCHES]
        for j in runs:
            dirs = order[:j]
            files = [f for d in dirs for f in every if Path(f).parent == d]
            trial = Group(folder, files, [f for f in every if f not in files])
            was_ao, self._trial_album_only = getattr(self, "_trial_album_only", False), named_set and j == k
            try:
                prop = self._set_trial_identify(trial)
            finally:
                self._trial_album_only = was_ao
            mapping = {d: n for n, d in enumerate(dirs, 1)}
            named_pick = named_set and j == k and self._named_set_pick(folder, prop, mapping, per)
            # (TIE-1: a set whose pressings tie, one only suggested, is the set all the same - album
            # known with the set's suggestion; never left to its discs, each the same guess alone)
            if not (self._sure(prop) or self._suggested_set(prop) or named_pick) or getattr(prop, "parts", None) \
                    or not self._complete(prop):
                continue
            if len(prop.targets or []) != len(files) or not _discs_as(prop, mapping, total=j):
                continue
            if named_pick and not (self._sure(prop) or self._suggested_set(prop)):
                return prop, mapping, "; found searching for the set by its folder's name, its discs' own CDs held (DSC-24)"
            key = self._release_of(prop) or self._suggested_key(prop)
            foreign = {x for q in parts if {Path(f).parent for f in q.files} <= set(dirs)
                       for x in self._foreign_ids(q.files)}
            if foreign and any(not self._same_key(key, x, self._release_cand(*key) or {}) for x in foreign):
                continue                                 # (another tagger's IDs name another release)
            if not self._own_proof(prop, key[0]) and any(
                    self._own_proof(q, key[0]) and self._release_of(q) != key
                    for _i, part, ps in per if {Path(f).parent for f in part.files} <= set(dirs) for q in ps) \
                    and not named_pick:
                continue                                 # (a disc's own copy proves another release)
            return prop, mapping, ("; found searching for the set" if j == k else
                                   f"; found searching for discs 1-{j}")
        return None

    def _named_set_pick(self, folder: Path, prop, mapping, per) -> bool:
        """DSC-24 (owner, 2026-12-11): PROP, the whole-set search of a set named by its folder
        (_disc_set_named), is that set: identified at the auto threshold (exact, or album only - nothing
        of your copy proving the set's own pressing), titled as FOLDER is named (_own_title_is: "Great
        Sessions"), holding as many audio discs as the folders, each folder its disc at its number
        (MAPPING: _discs_as, checked by the caller); no file naming another release by IDs another
        tagger wrote; and each disc's own match (PER) that rests on its own copy - its disc ID - a
        release of that disc alone, as many tracks as its folder: the single CD the set holds (Miles
        Davis - Great Sessions: the 2001 RVG CDs in a 3-CD slipcase), never another set or album - and
        only by its disc ID: a disc ID proves the pressed disc, a barcode or catalogue number the product
        (decision 43 C), so a disc whose own number proves its single release stays that release."""
        if prop.status != "identified" or planmod.tier_of(prop) not in ("exact", "album_only") or \
                float(prop.confidence or 0) < planmod._threshold(self.profile, "auto_min_confidence"):
            return False
        title = next((str(v[0]) for t in (prop.targets or ())[:1] for v in [t.get("album")] if v), "")
        if not title or not _own_title_is(folder.name, title):
            return False
        if any(self._foreign_ids(part.files) for _i, part, _ps in per):
            return False                                 # (another tagger's IDs name a release: theirs)
        mine = {str(f): t for f, t in zip(prop.files or (), prop.targets or ())}
        for _i, part, ps in per:
            for q in ps:
                if q.status != "identified" or planmod.tier_of(q) != "exact" or not self._own_proof(q, "mb"):
                    continue                             # (no proof of its own: nothing against the set)
                if getattr(q, "own_number", False) or getattr(q, "number_proven", False):
                    return False                         # (its barcode or number proves that album's own product)
                discs = {str((t.get("totaldiscs") or ["1"])[0]).partition("/")[0].strip() or "1" for t in q.targets or ()}
                if discs != {"1"} or len(q.targets or ()) != len(part.files):
                    return False                         # (a disc proven of another set or album)
                for f, t in zip(q.files or (), q.targets or ()):
                    box = _first(mine.get(str(f)) or {}, "title")
                    if not box or mc.title_sim(_title_fold(box), _title_fold(_first(t, "title"))) < 0.85:
                        return False                     # (the set's disc there is not the CD the disc ID proves)
        return True

    def _set_trial_identify(self, g: Group):
        """DSC-10 (B): one search for a set's discs together (_set_search): the matcher's answer
        only - no album-only, Partial, web, fingerprint or disc-by-disc fallback (DSC-24: a set named
        by its folder, _trial_album_only set by _set_search, takes the matcher's album only too)."""
        was, self._trialling = getattr(self, "_trialling", False), True
        alone, self._alone = getattr(self, "_alone", True), True
        try:
            return self.identify(g)
        finally:
            self._trialling, self._alone = was, alone

    @staticmethod
    def _slots(p) -> set:
        """DSC-11: the discs and layers of its release album p's files take: {(disc number,
        layer)}, the layer "disc" for a plain disc or a hybrid SACD's CD layer (one copy of the
        disc's CD audio), "stereo" / "multichannel" / "sacd" for an SACD layer (MED-22)."""
        full = getattr(p, "full_targets", None)
        ts = full if full and len(full) == len(p.targets or []) else p.targets or []
        out = set()
        for t in ts:
            disc = str((t.get("discnumber") or ["1"])[0]).partition("/")[0].strip() or "1"
            kind = mb_tags._layer_kind(str((t.get("media") or [""])[0]))[1]
            lay = str((t.get("~layer") or [""])[0]).casefold()
            if not kind and lay:
                kind = "stereo" if "stereo" in lay else "multichannel" if "multi" in lay else "sacd"
            out.add((disc, kind if kind and kind != "cd" else "disc"))
        return out

    @staticmethod
    def _slots_overlap(a: set, b: set) -> bool:
        """DSC-11: two copies hold one disc or layer alike - the same disc's same layer, or an
        SACD layer naming no channels beside either of that disc's SACD layers."""
        for d, k in a:
            for d2, k2 in b:
                if d == d2 and (k == k2 or ("sacd" in (k, k2) and "disc" not in (k, k2))):
                    return True
        return False

    @staticmethod
    def _vinyl_rips(members) -> list:
        """VIN-1: [(resolution, ripper)] of each member folder holding vinyl (its files' media) -
        a CD beside them (a CD and LP box ripped side by side) is no rip and is not compared: the
        audio's own bits and rate (vinylrip.resolution_of) and the ripper its name, notes or
        comment clearly name, the notes of the folders' common parent read with each ("" where
        none is named: it matches any)."""
        import vinylrip
        out = []
        parent_notes = {}
        for _i, part, p in members:
            media = [m for t in p.targets or () for m in t.get("media") or ()]
            if not media or not any(mc.media_kind(m) == "vinyl" for m in media):
                continue
            up = Path(part.folder).parent
            if up not in parent_notes:
                parent_notes[up] = vinylrip.notes_here(up)
            d = vinylrip.describe(part.folder, p.files, notes=vinylrip.notes_of(part.folder),
                                  parent_notes=parent_notes[up])
            out.append((vinylrip.resolution_name(d["resolution"]), d["ripper"]))
        return out

    @staticmethod
    def _other_rips(rips) -> bool:
        """VIN-1: two of these rips are different ones: another resolution, or two rippers named
        and different (one named and one not: unknown, never a reason to keep them apart)."""
        res = {r for r, _w in rips if r}
        who = {w.casefold() for _r, w in rips if w}
        return len(res) > 1 or len(who) > 1

    def _release_folders(self, folder: Path, parts, per, out, only=None) -> dict:
        """DSC-11: album folders side by side (_one_release_groups), each planned alone first, as
        before. Those each matched for sure on their own evidence (_sure: exact at the auto
        threshold - never album known, a TIE-1 suggestion nor a pressing picked by country
        order) to one release - or its twin on the other database, the same pressing (_same_key)
        - whose files take different discs or layers of it (_slots: a hybrid SACD's CD layer
        and its stereo and multichannel layers are three; any disc or layer taken twice is two
        copies of it: they stay apart) are one album of it: one Proposal, its files and targets
        each folder's own as planned alone (their discs, layers and the release's audio disc
        total), its group_key the first folder's (set_key), its folders remembered
        (set_members, one_release_folders: plan.Planner files their own covers, scans and notes
        at the album's root). Else each folder keeps its own plan. {"own", "members", "joined"}
        as _release_set."""
        sure = []
        for i, part, ps in per:
            if len(ps) != 1:
                continue
            p = ps[0]
            if not self._sure(p) or getattr(p, "guessed_pick", False) or getattr(p, "suggested", None) \
                    or getattr(p, "disc_folder", None) is not None or getattr(p, "split", None) \
                    or getattr(p, "suspect_lossy", "") or getattr(p, "parts", None) \
                    or getattr(p, "awaits", "") or len(p.targets or []) != len(p.files or []) or not p.files:
                continue
            if self._release_of(p) is None:
                continue
            if only is not None and self._release_of(p)[1] not in only:
                continue                                 # (DSC-14c: only the release the disc IDs prove)
            sure.append((i, part, p))
        kinds = []                                       # [(release key, its candidate or None, [(i, part, p)])]
        for i, part, p in sure:
            key = self._release_of(p)
            for k in kinds:
                if key == k[0]:
                    k[2].append((i, part, p))
                    break
                if key[0] != k[0][0]:
                    if k[1] is None:
                        k[1] = self._release_cand(*k[0]) or {}
                    if self._same_key(k[0], key, k[1]):
                        k[2].append((i, part, p))
                        break
            else:
                kinds.append([key, None, [(i, part, p)]])
        kinds = sorted((k for k in kinds if len(k[2]) >= 2), key=lambda k: -len(k[2]))
        if not kinds:
            return out
        if len(kinds) > 1 and len(kinds[1][2]) == len(kinds[0][2]):
            self.log.info("%s: two releases each hold as many of its album folders: each planned alone", folder)
            return out
        key, _cand, members = kinds[0]
        # (no disc or layer taken twice: two copies of one disc stay apart, never joined)
        slots = [self._slots(p) for _i, _part, p in members]
        for a in range(len(slots)):
            for b in range(a + 1, len(slots)):
                if self._slots_overlap(slots[a], slots[b]):
                    self.log.info("%s: '%s' and '%s' both hold a disc of %s: two copies, each planned alone", folder,
                                  _copy_name(members[a][1]), _copy_name(members[b][1]), key[1])
                    return out
        # VIN-1: rips of a record are copies, never layers: vinyl rips at another resolution or by
        # another ripper stay apart even where they hold different discs (side 1-2 by one ripper,
        # 3-4 by another are two partial rips, not one copy)
        rips = self._vinyl_rips(members)
        if len(rips) > 1 and self._other_rips(rips):
            self.log.info("%s: its album folders are different rips of a record of %s (%s): each planned alone",
                          folder, key[1], " / ".join(sorted({" ".join(x for x in r if x) for r in rips})))
            return out
        totals = {str((t.get("totaldiscs") or [""])[0]).strip() for _i, _part, p in members for t in p.targets}
        if len(totals) != 1:
            self.log.info("%s: its album folders count %s discs of %s: each planned alone", folder,
                          " / ".join(sorted(totals)), key[1])
            return out
        members.sort(key=lambda m: m[0])
        lead_i, lead_part, lead = members[0]
        joined = copy.copy(lead)

        def every(attr):
            return [x for _i, _part, p in members for x in (getattr(p, attr, None) or [])]

        def once(attr):
            return list(dict.fromkeys(every(attr)))
        joined.files = every("files")
        joined.targets = every("targets")
        fulls = [getattr(p, "full_targets", None) for _i, _part, p in members]
        if all(f and len(f) == len(p.files) for f, (_i, _part, p) in zip(fulls, members)):
            joined.full_targets = [t for f in fulls for t in f]
        joined.group_files = list(dict.fromkeys(str(f) for _i, part, p in members
                                                for f in (getattr(p, "group_files", None) or part.files)))
        for attr in ("sidecars", "restore", "provider_errors"):
            merged = {}
            for _i, _part, p in members:
                merged.update(getattr(p, attr, None) or {})
            setattr(joined, attr, merged)
        for attr in ("evidence", "why", "reason_codes", "release_proven_over"):
            setattr(joined, attr, once(attr))
        cr = [getattr(p, "credits_read", None) or {} for _i, _part, p in members]
        if all(cr):
            # (REP-2: credits taken back only where every folder's database read them whole)
            joined.credits_read = {k: (all(c.get(k) for c in cr) if k != "protected" else
                                       sorted({x for c in cr for x in c.get(k) or ()})) for k in cr[0]}
        # (copies of one album folder - DSC-17's disc folders - named by their disc folders: never
        # the album folder twice)
        shared = len({os.path.realpath(str(part.folder)) for _i, part, _p in members}) < len(members)
        names = ", ".join(f"'{_copy_name(part) if shared else part.folder.name}' -> " + ", ".join(
            f"disc {d}" + ("" if k == "disc" else f" ({k} layer)")
            for d, k in sorted(self._slots(p), key=lambda s: (int(s[0]) if s[0].isdigit() else 0, s[1])))
            for _i, part, p in members)
        note = f"one release, {len(members)} {'disc folders' if shared else 'album folders'}: {names} ({_release_words(lead)})"
        joined.notes = [note] + once("notes")
        joined.set_key = group_key(lead_part.folder, lead_part.files)
        joined.set_members = [part for _i, part, _p in members]
        joined.one_release_folders = [str(part.folder) for _i, part, _p in members]
        # (each copy's own files: its own mark, apply_level - one folder may hold two copies, MED-22c)
        joined.one_release_files = [[str(f) for f in p.files] for _i, _part, p in members]
        out["members"], out["joined"] = {i for i, _part, _p in members}, [joined]
        self.log.info("%s: %s", folder, note)
        return out

    def _tagged_disc(self, g: Group):
        """IDM-1: the disc folder of a set (its folder's subfolder) holding all of this album's
        files, when every disc of the set was tagged by a job of TagMender's as a release of its
        own (_per_disc: each disc's files one release's IDs, the discs' different - REP-1's
        ownership index) and albums_in grouped the set by those tags: None for any other album
        (a box whose discs another tagger titled as albums of their own is split as before)."""
        if not g.others or g.discs:
            return None
        parents = {Path(f).parent for f in g.files}
        if len(parents) != 1:
            return None
        d = next(iter(parents))
        skips = self._skipper()
        if d.parent != g.folder or not set_dir(d, skips):
            return None
        if any(Path(f).parent == d or Path(f).parent.parent != g.folder or not set_dir(Path(f).parent, skips)
               for f in g.others):
            return None
        try:
            owned = ma._own_index()
        except Exception:
            return None
        ids = {}
        for f in list(g.files) + list(g.others):
            own = owned.get(str(f)) or owned.get(os.path.realpath(str(f)))
            key = frozenset(str(x).lower() for part in (own or ()) for x in part)
            if not key:
                return None                              # (not TagMender's own write)
            ids.setdefault(Path(f).parent, set()).add(key)
        if any(len(v) != 1 for v in ids.values()):
            return None                                  # (a disc of two releases)
        keys = [next(iter(v)) for v in ids.values()]
        return d if len(set(keys)) == len(keys) else None

    def identify_all(self, g: Group) -> list:
        """identify, as a list of albums: one, or each disc of a set whose discs are
        different releases (_per_disc), each its own album. DSC-10: an album of sibling
        folders (Group.siblings) is planned as _release_set has it - alone, as before, or as
        the one album of the release that holds it and its siblings."""
        if len(getattr(g, "siblings", None) or ()) > 1 and not getattr(self, "_in_set", False) and \
                not getattr(self, "_set_alone", False):           # (the watcher: watcher.siblings_settled)
            return self._set_member(g)
        prop = _own_layer(self.identify(g), g)
        if getattr(g, "layer_hold", "") and prop.status != "identified":
            prop.reason = g.layer_hold + (f" ({prop.reason})" if prop.reason else "")   # (MED-22c)
        if not getattr(self, "_in_set", False) and not getattr(g, "siblings", None) and \
                not getattr(prop, "content_proven", False):
            prop = self._disc_not_box(g, prop)           # DSC-12a (never an album IDX-1 proved by content)
        return [prop] + list(getattr(prop, "parts", None) or [])

    def _alone_discs(self, parts, out) -> dict:
        """DSC-12a: sibling folders not joined to one release - each planned alone - are each alone
        for DSC-12a too: a folder matched only as a disc of a box none of its siblings is matched to
        (they went to their own releases) is looked at as one folder (_disc_not_box). Folders whose
        siblings are matched to that same box stay as DSC-10, 14 and 16 left them. out, changed."""
        keys = {i: {self._release_of(p) for p in ps} for i, ps in out["own"].items() if isinstance(ps, list)}
        for i, ps in list(out["own"].items()):
            if not isinstance(ps, list) or len(ps) != 1:
                continue
            k = self._release_of(ps[0])
            if k is None:
                continue
            parent = Path(parts[i].folder).parent if Path(parts[i].folder) in {Path(f).parent for f in parts[i].files} \
                else Path(parts[i].folder)
            title = str(((ps[0].targets or [{}])[0].get("album") or [""])[0])
            if any(k in v for j, v in keys.items() if j != i) and (says_box(parent.name)
                                                                    or _names_release(parent.name, title)):
                continue                                 # (a set's discs, named so: DSC-10, 14, 16 decide)
            if getattr(ps[0], "content_proven", False):
                continue                                 # (IDX-1: the index proved it that release's disc)
            out["own"][i] = [self._disc_not_box(parts[i], ps[0])]
        return out

    def _disc_not_box(self, g: Group, prop):
        """DSC-12a: a disc ID proves the disc, not the box. One folder matched exactly to a release
        of more discs (DSC-12) only as one of its discs, when nothing else says it is the box - no
        barcode, catalogue number or release ID of it in the files, no other disc of it beside it
        (no sibling folder matched to it: _alone_discs), neither the folder's nor its parent's name
        having box words or naming the release (a bare CD count says nothing), its album tag
        neither the release's title nor its medium's: (1) a one-disc release
        by the same artist, of its own album's title, whose tracks it fits (exact), is its match -
        the box listed as "also issued as disc N of ..." (that release lacking the disc ID is no
        evidence against it); else (2) the box's disc is proposed, album known, below the auto
        threshold and held (unticked) - never the album a later disc joins (DSC-12 joins only an
        exact match); (3) otherwise the DSC-12 match stands. Returns the Proposal planned."""
        if not planmod._lone_discs(prop):
            return prop
        ts = prop.targets or [{}]
        first = lambda k: str((ts[0].get(k) or [""])[0])  # noqa: E731
        title, rid = first("album"), str(prop.release_id or "")
        metas = [ex.read_meta(f) for f in g.files]
        codes = {mc.norm_code(x) for m in metas for k in ("barcode", "catalognumber", "musicbrainz_albumid")
                 for x in (m.get(k) or ()) if x}
        # (BAR-14 / BAR-19: the barcodes your folder name and album title give, as the matcher read
        # them - the title before TagMender's job, the folder's first name (REP-1); never what that job
        # wrote, so a guess of it they name is no guess: TIR-1 below holds the tags' codes only)
        own = {mc.norm_code(x) for x in getattr(prop, "own_barcodes", None) or ()} - {""}
        mine ={mc.norm_code(x) for t in ts for k in ("barcode", "catalognumber", "musicbrainz_albumid")
                for x in (t.get(k) or ()) if x} | {mc.norm_code(rid)}
        # (TIR-1: the box's IDs, codes and title TagMender's own earlier job wrote as this guess are no
        # evidence on a later run - the disc stays the guess it was)
        guess = next((m for m in map(_own_guess, metas) if m), None)
        # (the release compared exactly: "discogs:908+<mbid>" names 908 and that MBID, never 90)
        own_guess = bool(guess and rid and rid in {x.split(":", 1)[-1] for x in guess.group(1).split("+")})
        if (codes & mine and not own_guess) or own & mine:
            return prop                                  # (the files say the box)
        # DSC-12a: a disc your copy does not prove - no rip log whose exact disc ID is on that disc of
        # the release, nor its barcode, catalogue number or release ID in the files - is matched to
        # the box's disc by its track lengths alone: never auto, whatever the names say (Joy Division
        # - Complete Studio Recordings/07 - Unknown Pleasures sessions: no log, a cue unreadable)
        key = self._release_of(prop)
        dirs = {Path(f).parent for f in g.files}
        lengths_only = not any(self._disc_id_on(d, key) for d in dirs)
        for name in (g.folder.name, g.folder.parent.name):
            if _names_release(name, title) or (says_box(name) and not lengths_only):
                return prop                              # (box words; a bare CD count says nothing)
        # (the album tag without its disc marker - "Heart (Disc 1)", "Heart, Disc One", "Heart
        # (Disc 1) 1979-1980" are the box's "Heart" - as DSC-15 groups it)
        album = _title_fold(next((_album_title(m) for m in metas if _first(m, "album")), ""))
        mediums = {_title_fold(str((t.get("discsubtitle") or [""])[0])) for t in ts} - {""}
        if not album or ((album == _title_fold(title) or album in mediums) and not own_guess):
            return prop
        disc = sorted(planmod._prop_discs(prop), key=planmod._disc_order)[0]
        disc = disc[0] if isinstance(disc, tuple) else disc
        total = planmod._set_total(prop)
        also = f"also issued as disc {disc} of '{title}' ({total} discs)"
        # (1) its own album's one-disc release, by the same artist, its tracks fitting
        artist = _title_fold(first("albumartist") or first("artist"))
        # (titles compared without edition or version words on either side: "Alpha (Remastered)",
        # "Alpha [2009 Remaster]", "Alpha - Deluxe Edition" are "Alpha")
        bare = _bare_title(next((_album_title(m) for m in metas if _first(m, "album")), ""))
        own = []
        for c in getattr(prop, "candidates", None) or ():
            kind = "mb" if c.get("source") == "musicbrainz" else "discogs" if c.get("source") == "discogs" else None
            cid = str(c.get("id") or "")
            if not kind or not cid or cid == rid:
                continue
            # (only a candidate named as its own album by its artist is looked at: "Band J - Alpha")
            c_artist, _sep, c_title = str(c.get("title") or "").partition(" - ")
            c_title = re.sub(r"\s*\((?:19|20)\d\d\)\s*$", "", c_title if _sep else c_artist)
            if _bare_title(c_title) != bare or (artist and _sep and _title_fold(c_artist) != artist):
                continue
            # (its tracks fitting: the matcher's own score of it at the auto threshold - never a
            # release of more tracks taken because its name is the folder's: Joy Division - Complete
            # Studio Recordings/07, a 19-track bootleg "Unknown Pleasures Sessions" scored 43)
            if float(c.get("score") or 0) < float(planmod._threshold(self.profile, "auto_min_confidence")):
                continue
            q = self._forced(g, str(c.get("url") or cid), release=(kind, cid))
            qt = q.targets or [{}]
            qtitle = _title_fold(str((qt[0].get("album") or [""])[0]))
            qartist = _title_fold(str((qt[0].get("albumartist") or qt[0].get("artist") or [""])[0]))
            if q.status == "identified" and planmod.tier_of(q) == "exact" and planmod._set_total(q) in (0, 1) \
                    and qtitle and _bare_title(qtitle) == bare \
                    and (not artist or qartist == artist):
                own.append(q)
        if own:
            best = max(own, key=lambda q: float(q.confidence or 0))
            best.notes = list(best.notes or []) + [f"{also}: its disc ID is on that box, but your copy is its own "
                                                   f"album's release (DSC-12a)"]
            self.log.info("%s: %s; matched as its own album's release (DSC-12a)", g.folder, also)
            return best
        # (2) the box's disc, proposed only: its row shows what ticking writes - the box disc's
        # own tags, whole - held (unticked), below auto; ticked, it is that disc (DSC-12)
        tag = next((_first(m, "album") for m in metas if _first(m, "album")), "")
        note = (f"Its disc ID is on '{title}' disc {disc} of {total} only; your tags call it '{tag}'. "
                f"Tick to tag it as disc {disc} of '{title}'.") if not lengths_only else (
                f"Its track lengths fit '{title}' disc {disc} of {total}, but nothing of your copy (a rip "
                f"log's disc ID, a barcode, a catalogue number) says it is that disc. "
                f"Tick to tag it as disc {disc} of '{title}'.")
        thr = planmod._threshold(self.profile, "auto_min_confidence")
        prop.confidence = min(float(prop.confidence or 0), max(0.0, float(thr) - 0.1))
        # (ARCHITECTURE_V2 1b, 2026-12-06: no hold for tags - tagged as that disc of the release, the
        # closest, without a tick, marked a guess; never filed on it unasked)
        prop.notes = list(prop.notes or []) + [note.replace("Tick to tag it", "Tagged")]
        prop.guessed_pick = True
        # (tagged as that disc whole: the box's title written over the disc's own, as ticking did)
        prop.names_proven = sorted(set(getattr(prop, "names_proven", None) or []) | {"album"})
        code = "lengths_box_disc" if lengths_only else "disc_id_box_disc"
        prop.reason_codes = [code]
        prop.reason = reasons.encode(note, [code])
        return prop

    def _note_dropped(self, album) -> None:
        """DUP-1: the files read_album dropped as copies of another track of the album (the same audio,
        or the same title and length) - the only files _finish lists as left alone."""
        got = (album or {}).get("dropped_paths") if isinstance(album, dict) else None
        if got:
            self.__dict__.setdefault("_read_dropped", set()).update(str(f) for f in got)

    def _finish(self, prop, g: Group):
        """What every identified album gets after identification."""
        # Picard's %_multiartist% (the tracks are by more than one artist): MusicBrainz's comes
        # with the release (mb_tags, before any plugin); else from the tracks' artists
        if prop.status == "identified" and prop.targets and not str(prop.provider or "").startswith("musicbrainz") \
                and len({"; ".join(map(str, t.get("artist") or [])) for t in prop.targets}) > 1:
            for t in prop.targets:
                t.setdefault("~multiartist", ["1"])
        if prop.status == "identified" and prop.targets:
            other = "musicbrainz" if self.source.startswith("discogs") else "discogs"
            follow_source(prop, self.source, asked=(self.use_mb if other == "musicbrainz" else self.use_discogs)
                          and not (prop.provider_errors or {}).get(other), sure=getattr(prop, "sure_picks", None),
                          differs=lambda f, v: bool(self._another_pressing(
                              prop, getattr(prop, "release_view", None), f, v)[0]))
            self._stale_other_ids(prop)                  # TAG-4
        # every audio file of the album as found (its second copies too: "01 a.flac" and
        # "01 - a.mp3"), for telling its covers from another album's (not saved in plans)
        disc = getattr(prop, "disc_folder", None)          # (one disc of a set, as its own album)
        prop.group_files = [str(f) for f in g.files if disc is None or Path(f).parent == disc]
        if (getattr(prop, "split", None) or getattr(prop, "chosen_only", False)) and disc is None:
            # (one version of a folder holding two - split, or chosen for that version alone)
            prop.group_files = [str(f) for f in prop.files]
        # (DUP-1: a music file of the album the reading dropped as a copy of another track - the same
        # audio, or the same title and length: match_albums.read_album's dropped_tracks/formats -
        # never vanishes from the plan: named in its notes, left where it is, untouched)
        planned = {str(f) for q in [prop] + list(getattr(prop, "parts", None) or []) for f in q.files or ()}
        # (only the files the reading dropped as copies - never any other file the plan left out: a
        # version not chosen, a disc folder of another album)
        dropped = self.__dict__.get("_read_dropped") or set()
        left = [f for f in prop.group_files if f not in planned and f in dropped]
        if left and planned and not getattr(prop, "left_copies", None):
            prop.left_copies = {f: "a copy of another track of this album: left as it is" for f in left}
            names = ", ".join(Path(f).name for f in left[:5]) + (f" and {len(left) - 5} more" if len(left) > 5 else "")
            prop.notes = list(prop.notes or []) + [
                f"{len(left)} file(s) a copy of another track of this album, left as it is, untouched: {names}"]

    def _identify(self, g: Group, names=None) -> planmod.Proposal:
        """names: (artist folder, album folder) the album is read with, when they are not
        its folder's own (one disc of a set, identified alone: _per_disc). Its files' tags
        and rule metadata are read once (ex.meta_memo, tagio.reading)."""
        with ex.meta_memo(), tagio.reading():
            if names is None and len(getattr(g, "discs", None) or ()) > 1:
                return _outage_noted(self._closest_while_busy(self._identify_set(g)))
            return _outage_noted(self._closest_while_busy(self._identify_album(g, names)))

    def _closest_kept(self, base, best, words, codes, version=""):
        """ARCHITECTURE_V2 1b: the matcher's best candidate as the closest - its album and album
        artist, album-wide only (album known: no release ID, no pressing field), at a confidence below
        replace_min_confidence (it fills what your tags lack; a later proven answer replaces it),
        marked Partial with WORDS, never filed on it (Proposal.kept_in_place). VERSION: the version
        your copy names, noted in the album title. None when the candidate names no album."""
        title, artist = str(best.get("title") or "").strip(), str(best.get("artist") or "").strip()
        if not (title and artist):
            return None
        if version:
            title = f"{title} ({version[:1].upper()}{version[1:]})"
        files = list(base.get("files") or [])
        thr = planmod._threshold(self.profile, "replace_min_confidence")
        p = planmod.Proposal(**base, status="identified", tier="album_only",
                             targets=[{"album": [title], "albumartist": [artist]} for _ in files],
                             provider=str(best.get("source") or ""), release_id="", url=str(best.get("url") or ""),
                             confidence=min(float(best.get("confidence") or 0), max(0.0, float(thr) - 0.1)),
                             reason=reasons.encode(words, list(codes) or None), reason_codes=list(codes),
                             why=[words], release={"album": [title], "albumartist": [artist]})
        p.kept_in_place = words
        p.notes = [words]
        return p

    def _closest_while_busy(self, p):
        """ARCHITECTURE_V2 1b item 6: a database busy or down is no verdict and no hold.
        OUT-2/OUT-3: an album left Unresolved only because MusicBrainz or Discogs did not answer is
        written from the matcher's best candidate so far (_closest_kept). HF-4 (amended): an album
        decided while the preferred database did not answer is written from the other database's
        answer, album-wide only (no pressing), never filed on it. Either way marked Partial with the
        reason, an earlier TagMender mark kept (plan), looked up again by itself (the watcher's
        provider_error schedule, the app's retry) - the later answer replaces it."""
        if not isinstance(p, planmod.Proposal):
            return p
        if getattr(p, "parts", None):
            # (a set planned disc by disc, a folder's versions: every part as its first - none keeps the
            # other database's pressing whole while the preferred one is down)
            p.parts = [self._closest_while_busy(q) for q in p.parts]
        if getattr(p, "busy_closest", ""):
            return p                                     # (decided so already: a disc read alone)
        errs = getattr(p, "provider_errors", None) or {}
        names = {"musicbrainz": "MusicBrainz", "mb": "MusicBrainz", "discogs": "Discogs"}
        down = sorted({names[k] for k, v in errs.items() if k in names and v in ("outage", "rate_limited",
                                                                              "invalid_response")})
        if not down:
            return p
        said = " and ".join(down)
        if p.status == "unresolved":
            if not set(p.reason_codes or ()) & planmod.BUSY_CODES or getattr(self, "_trialling", False):
                return p
            # (the album's own answer - never the last disc's of a set read disc by disc - and only a
            # candidate the matcher would show for review: below it, nothing is the closest)
            best = (getattr(self, "_best_of", None) or {}).get(str(p.source_dir)) or {}
            floor = float((self.cfg or {}).get("review_min_confidence") or mc.DEFAULT_CFG["review_min_confidence"])
            if not best or (p.release_id and str(best.get("id") or "") != str(p.release_id)) \
                    or float(best.get("confidence") or 0) < floor \
                    or (best.get("artist_sim") is not None and float(best["artist_sim"]) < ORG_MIN_ARTIST):
                return p
            words = (f"{said} did not answer: written from the closest found so far, {best.get('artist')} - "
                     f"{best.get('title')}, album-wide only; looked up again by itself (OUT-2)")
            q = self._closest_kept(dict(source_dir=p.source_dir, files=list(p.files), provider_errors=errs),
                                   best, words, [c for c in p.reason_codes if c in planmod.BUSY_CODES])
            if q is None:
                return p
            q.busy_closest = said
            q.restore = getattr(p, "restore", None)
            q.candidates = list(getattr(p, "candidates", None) or [])
            return q
        pref = self._preferred()
        kind = errs.get(pref) if pref else None
        if p.status != "identified" or kind not in ("outage", "rate_limited", "invalid_response"):
            return p
        name, other = (("MusicBrainz", "Discogs") if pref == "musicbrainz" else ("Discogs", "MusicBrainz"))
        code = "rate_limited" if kind == "rate_limited" else f"{pref}_unavailable"
        words = (f"{name} (preferred in Sources) did not answer ({kind.replace('_', ' ')}): decided from {other}, "
                 f"album-wide only, never filed on it; looked up again when {name} answers (HF-4)")
        if planmod.tier_of(p) == "exact":
            # (no pressing of the other database written: album-wide fields only, as apply_level does)
            p.tier = "album_only"
            import levels
            p.targets = [levels.restrict(t, self.profile, tier="album_only") for t in p.targets or []]
        # (as _closest_kept: below replace_min_confidence, it fills what your tags lack and replaces no
        # value of them - no spelling of the other database's taken for proven)
        thr = planmod._threshold(self.profile, "replace_min_confidence")
        p.confidence = min(float(p.confidence or 0), max(0.0, float(thr) - 0.1))
        p.names_proven, p.album_proven = [], False
        # (review 2026-12-07, REL-2: album-wide only, so no pressing claim either - no tier of the other
        # database's pick, no notes naming it, no guess described as the pressing)
        p.pressing_tier, p.pressing_notes = "original", ""
        p.guessed, p.guessed_pick = {}, False
        p.kept_in_place, p.busy_closest = words, name
        p.reason_codes = [code]
        p.reason = reasons.encode(words, [code])
        p.why = list(p.why or []) + [words]
        p.notes = list(getattr(p, "notes", None) or []) + [words]
        return p

    def _identify_set(self, g: Group) -> planmod.Proposal:
        """DSC-1: the discs of a set in folders side by side ("Album CD1", "Album CD2"),
        matched as one release: the matcher reads a temporary folder named after the set,
        holding each disc's folder as links to its files (its scans and logs too), so they
        are discs 1, 2 ... of one album; what it says of the files is said of the real ones."""
        import shutil
        import tempfile
        stem = (sibling_disc(g.discs[0]) or (g.folder.name, 1))[0]
        tmp = Path(tempfile.mkdtemp(prefix="tagmender-discs-"))
        top, real_of = tmp / stem, {}
        mine, skips = {str(f) for f in g.files}, self._skipper()
        try:
            for d in g.discs:
                for dirpath, dirs, names in os.walk(d):
                    dirs[:] = sorted(x for x in dirs if not skips(x))
                    for n in names:
                        src = Path(dirpath) / n
                        if src.suffix.lower() in ex.AUDIO_EXT and str(src) not in mine:
                            continue                     # (not this album's: never read with it)
                        dst = top / Path(d).name / src.relative_to(d)
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        os.symlink(src, dst)
                        real_of[str(dst)] = str(src)
            return self._identify_album(g, (g.folder.parent.name, stem), stage=(top, real_of))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _identify_album(self, g: Group, names=None, stage=None) -> planmod.Proposal:
        """stage: (folder, {link: real file}) the matcher reads instead of the album's folder
        (a set of discs side by side: _identify_set)."""
        if names is None and is_version_dir(g.folder, skips=self._skipper()):
            # a version folder named alone ("2.0/" of an SACD's set): the set's folder names
            # the release, as for one disc of a set (_per_disc)
            names = (g.folder.parent.parent.name, one_disc_name(g.folder.parent.name))
        artist_folder, album_folder = names or (g.folder.parent.name, g.folder.name)
        self._last_out = None
        # (OUT-2: this look-up's own answer only - one that raises never leaves an earlier answer behind)
        self.__dict__.setdefault("_best_of", {}).pop(str(g.folder), None)
        # OCR and gnudb are not providers an album needs: their notes are told once for the
        # run, not as each album's error
        errors = {k: v.split(":")[0] for k, v in self.notes.items() if k not in RUN_NOTES}
        # the rules first, on what the files themselves say: an excluded album gets no lookup,
        # fingerprint or web search at all (the planner labels it Ignored/Skipped)
        if ex.evaluate(g.files, self.rules, overrides=ex.State().overrides()).all_excluded:
            return planmod.Proposal(source_dir=str(g.folder), files=[str(f) for f in g.files],
                                    status="unresolved", reason="excluded by a rule", reason_codes=["other"],
                                    tier="ignored")
        # one disc folder holding two versions of the album ("101.T.flac" and "101.T (1).flac"):
        # never tagged as one release, nor as one album with half its files dropped as copies -
        # unless one release proven exactly holds every file (a 2CD edition ripped into one
        # folder, its second disc's other takes under the same titles): the matcher is asked first
        vinylish = _vinylish(g)
        # DSC-20: a set whose own notes list its parts - each part one disc, never two versions or
        # two rips of one album mixed (its sessions hold a song's takes: "Glass [pitch corrected]",
        # "Glass [Heart and Soul version]")
        noted = self._noted_set(g) if not names and not stage else {}
        mixed = [] if noted else mixed_versions(g.files, rips=vinylish)
        # VIN-7: two rips of one record in one folder, told apart by their own tags (not by names) -
        # a vinyl rip's folder only (a CD set's discs numbered 1..n each, untagged, are no rips)
        rips = rip_sets(g.files) if not mixed and not stage and vinylish and not noted else []
        where = stage[0] if stage else g.folder         # DSC-1 (a set side by side: its stage)
        # (FLD-2: the folder the album's name belongs to - a disc's or version's folder is read with
        # its set's name, a set side by side through a stage: the folders beside that one tell
        # whether the layout is flat)
        layout = next((p for p in (g.folder, *g.folder.parents) if p.parent != p and p.parent.name == artist_folder),
                      g.folder)
        row = {"FullPath": str(where), "AlbumArtistFolder": artist_folder, "AlbumFolder": album_folder,
               "Status": "untagged", "LayoutDir": str(layout)}
        outside = [] if stage else self._outside(g)
        args = argparse.Namespace(ocr=self.ocr, max_images=getattr(self, "ocr_images", 15), process_anyway=False,
                                  use_mb=self.use_mb, rules=self.rules,
                                  use_discogs=self.use_discogs, provider_errors=errors, exclude_files=outside,
                                  copy_files=_copy_files(g),
                                  use_shops=self.profile.provider_on("web", "shops"),
                                  use_gnudb=self.profile.provider_on("web", "gnudb"),
                                  ai=getattr(self, "ai", None),
                                  acoustid="off" if getattr(self, "_trialling", False) else
                                  ma.acoustid_mode(self.profile.get("acoustid", "unsure")))
        out = None
        if self.use_mb or self.use_discogs:
            try:
                try:
                    out = ma.process(row, self.http, self.cfg, self.dm, args)
                except ma.AuthError as exc:                  # token rejected: carry on without Discogs
                    errors["discogs"] = "missing_credentials"
                    self.notes["discogs"] = f"missing_credentials: Discogs rejected the token ({exc})"
                    self.log.error("Discogs rejected the token: %s", exc, extra={"provider": "discogs"})
                    self.use_discogs = args.use_discogs = False
                    self.token = ""                          # (not offered again this run)
                    out = ma.process(row, self.http, self.cfg, self.dm, args) if self.use_mb else None
            except ma.ProviderUnavailable as exc:
                errors[{"mb": "musicbrainz"}.get(exc.host, exc.host)] = exc.kind
                self.log.warning("%s", exc, extra={"provider": exc.host})
        if errors.get("musicbrainz") in ("outage", "rate_limited", "invalid_response"):
            self._note_mb_down(argparse.Namespace(kind=errors["musicbrainz"]))
        if out and out.get("ai"):                    # (AI-1: counted in the planner's log)
            self.log.info("AI for %s: %d requests, %d answers from the cache", g.folder,
                          out["ai"]["calls"], out["ai"]["cache_hits"], extra={"provider": "ai"})
        self._last_out = out                         # (the matcher's answer: _versions_split's candidates)
        # (OUT-2: this album's own best candidate - never a disc's read after it - for _closest_while_busy)
        best_now = (out or {}).get("best") or {}
        self.__dict__.setdefault("_best_of", {})[str(g.folder)] = {
            k: best_now.get(k) for k in ("source", "id", "title", "artist", "url", "confidence", "artist_sim")
            if k in best_now} or None
        # (HF-4 amended, ARCHITECTURE_V2 1b: the preferred database down holds nothing - the album is
        # decided from the other one and written album-wide, _closest_while_busy)
        trialling = getattr(self, "_trialling", False)      # DSC-10: a whole-set search, nothing more
        if mixed and not _holds_every_file(out, len(g.files)):
            if trialling:
                return planmod.Proposal(source_dir=str(g.folder), files=[str(f) for f in g.files],
                                        status="unresolved", tier="unresolved", reason_codes=["other"],
                                        reason="set search: no one release holds every file")
            return self._split_or_mixed(g, mixed, errors)
        if rips and not trialling and not getattr(self, "_disc_alone", False) and \
                not _holds_every_file(out, len(g.files)):
            return self._rips_or_held(g, rips, errors)
        album = ma.read_album(where, artist_folder, album_folder, exclude={str(x) for x in outside})
        self._note_dropped(album)
        # FLD-2: the reading of the folder name the matcher's answer rests on ("Artist - Album" of a
        # flat layout): the plan, tags and naming read the album as it did
        album = ma.with_reading(album, (out or {}).get("folder_reading"))
        if stage:                                        # (the real files, not the stage's links)
            for t in album["tracks"]:
                if t.get("path"):
                    t["path"] = stage[1].get(str(t["path"]), t["path"])
        mine = {str(f) for f in g.files}
        files = [t["path"] for t in album["tracks"] if t.get("path") in mine] or [str(f) for f in g.files]
        base = dict(source_dir=str(g.folder), files=files, provider_errors=errors)
        if out and out.get("status") in ("ignored", "skipped"):   # a rule matched the identified release
            return self._unresolved(out, files, base, errors)
        if out and out.get("status") == "auto" and out.get("best") and not (out.get("album_only") or {}).get("unproven"):
            prov = {"mb": "musicbrainz"}.get(out["best"]["source"], out["best"]["source"])
            try:
                p = self._identified(out, album, files, base)
                if (out["best"] or {}).get("tie_guess"):
                    # TIE-1 (decided 2026-11-20): a pressing only a tie-break chose is written in
                    # full, marked Partial "pressing guessed"
                    return self._tie_guessed(p, out, album)
                still = self._still_guessed(files, out)
                if still:
                    # (TIE-1: TagMender's own guess, kept now only because your files carry it - the
                    # IDs its job wrote are no evidence: still a guess, still marked so)
                    q = self._one_release(p, out, album)
                    if q.status == "identified" and planmod.tier_of(q) == "exact":
                        notes = still.pop("_notes", "")
                        ptier = still.pop("_tier", "")
                        q.guessed = still
                        if still.get("inferred"):
                            q.pressing_tier = ptier or "inferred"
                            q.pressing_notes = notes or getattr(q, "pressing_notes", "") or ""
                        words = (f"pressing guessed ({still['by']}): kept as TagMender's earlier guess; nothing "
                                 "of your copy proves it (TIE-1)")
                        q.why = list(q.why) + [words]
                        q.notes = list(getattr(q, "notes", None) or []) + [words]
                    return q
                withdrawn = self._own_guess_withdrawn(p, out, album)
                if withdrawn is not None:
                    return withdrawn
                q = self._one_release(p, out, album)
                if out.get("proof") == 1 and q.status == "identified" and planmod.tier_of(q) == "exact":
                    # REL-2 (owner, 2026-12-06): your copy's catalogue number alone points to this
                    # release - a good indicator, not the barcode's proof: marked "catalogue"
                    q.pressing_tier = "catalogue"
                    q.pressing_notes = catalogue_note({"code": "catalogue number", "pick": out.get("proof_facts")})
                return q
            except ma.ProviderUnavailable as exc:             # fetching the release failed: retry later
                self.log.warning("tags for %s: %s", g.folder, exc)
                errors[prov] = exc.kind
                code = exc.kind if exc.kind == "rate_limited" else f"{prov}_unavailable"
                return planmod.Proposal(**base, status="unresolved", reason_codes=[code],
                                        reason=f"identified, but the release could not be fetched: {exc}")
            except Exception as exc:                          # the release does not fit the files after all
                self.log.warning("tags for %s: %s", g.folder, exc)
                # FBK-3: what every pressing shares, when the album is established all the same -
                # never nothing for an album the databases know (unless Partial is off)
                ur = self.profile["unresolved"]
                if ur.get("allow_partial", True) \
                        and self._accepts("partial") and not getattr(self, "_disc_alone", False) and \
                        not getattr(self, "_trialling", False):
                    try:
                        p = self._partial(dict(out, status="review"), album, files, base)
                    except ma.ProviderUnavailable as exc2:        # (retried later, as the review path is)
                        self.log.warning("partial tags for %s: %s", g.folder, exc2)
                        host = {"mb": "musicbrainz"}.get(exc2.host, exc2.host)
                        errors[host] = exc2.kind
                        code = exc2.kind if exc2.kind == "rate_limited" else f"{host}_unavailable"
                        return planmod.Proposal(**base, status="unresolved", reason_codes=[code],
                                                reason=f"identified, but the release could not be fetched: {exc2}")
                    except Exception as exc2:
                        self.log.warning("partial tags for %s failed: %s", g.folder, exc2)
                        p = None
                    if p:
                        p.notes = list(p.notes or []) + [
                            f"the release's tracks did not line up with your files ({exc}); the album's "
                            "own facts are written, not the release's (FBK-3)"]
                        if (out or {}).get("own_disproved"):
                            p.restore = self._withdraw_own(p.files, out, title=True, errors=errors)
                        return p
                return planmod.Proposal(**base, status="unresolved", reason_codes=["incomplete_album"],
                                        reason=f"matched, but the release's tracks do not line up with the files: {exc}")
        # (DSC-24: a set named by its folder takes the matcher's album only - the set known, its own
        # pressing not proven - and nothing weaker)
        trial_album = trialling and getattr(self, "_trial_album_only", False) and bool(
            out and out.get("album_only") and out.get("best"))
        if trialling and not trial_album:
            # (DSC-10: the set is one release only when one is proven for it; no album-only,
            # Partial, web, fingerprint or disc-by-disc answer is looked for)
            return planmod.Proposal(**base, status="unresolved", tier="unresolved", reason_codes=["other"],
                                    reason="set search: no release proven for the whole set")
        cv = ((out or {}).get("best") or {}).get("copy_version") if out and out.get("status") != "auto" else ""
        if cv:
            # VER-1 (ARCHITECTURE_V2 1b): your copy names a version (an instrumental album) no release
            # found is: never tagged as the other version's release nor its album-only or Partial
            # tags - the closest written instead: the album with the version noted in its title,
            # filling what your tags lack, marked Partial, never filed on it; never Unresolved
            words = (f"your folder or album title names the {cv} version, and no release found is it (the best "
                     f"fit, {out['best'].get('id')}, is not): the album is written with the version noted (VER-1)")
            held = self._closest_kept(dict(base), out["best"], words, ["conflicting_sources"], version=cv) or \
                planmod.Proposal(**base, status="unresolved", reason_codes=["conflicting_sources"], reason=words)
            held.why = list(out.get("why") or []) + [words]
            # (TagMender's own earlier pick of that release is withdrawn: what its job wrote of the
            # pressing goes back to what the files held before it)
            held.restore = self._withdraw_own(held.files, out, pick=None, title=True, errors=errors)
            if held.restore:
                held.notes = list(held.notes or []) + [
                    "what TagMender's earlier job wrote of that release is taken back (TAG-1)"]
            return held
        if out and out.get("reading_capped"):
            # FLD-2: found only under the folder name's "Artist - Album" reading, and the folder
            # above is no flat layout (it may be the artist's own folder): the release is proposed
            # for you to confirm - no album-known, Partial or web tags are written on that reading
            return self._unresolved(out, files, base, errors)
        if out and out.get("album_only") and out.get("best") and self._accepts("album"):
            # the album is certain, only its pressing is not: tag what every pressing shares - also
            # while MusicBrainz or Discogs did not answer (OUT-1: written with a note, looked up again
            # soon, when the pressing may be proven)
            try:
                ao = self._album_only(self._identified(out, album, files, base, versions=False, album_wide=True),
                                      out["album_only"], pooled=True)
                if out.get("own_disproved"):
                    # (TagMender's own earlier pick lost its standing: its writes go, TAG-1)
                    ao.restore = self._withdraw_own(ao.files, out, errors=errors)
                if ao.status == "identified":
                    # REL-2 (owner, 2026-12-06, ARCHITECTURE_V2 1b item 4a): no barcode or catalogue
                    # number of your copy points to a pressing - the original release stands in
                    # (ORG-1: the album's tags from all its releases), the reason in the notes
                    ao.pressing_tier = "original"
                    ao.pressing_notes = ORIGINAL_NOTE
                    # (TAG-3, decision 62: over files holding TagMender's own earlier guess - a set DSC-24
                    # finds - that guess is taken back, or keeps its mark: never left as your files' own)
                    self._own_guess_taken_back(ao)
                guess = (out.get("best") or {}).get("tie_guess")
                if guess and ao.status == "identified":
                    # TIE-1 (amended by PRF-1, 2026-12-02): the pressing a tie-break chose is only
                    # suggested - Album > Use Suggested Pressing writes it - never its pressing's tags
                    sg = suggestion_of(guess, out.get("best") or {})
                    ao.suggested = sg
                    words = f"pressing suggested ({sg.get('by')}), not proven by your copy (TIE-1)"
                    ao.why = list(ao.why) + [words]
                    ao.notes = list(getattr(ao, "notes", None) or []) + [words]
                return ao
            except ma.ProviderUnavailable as exc:
                # OUT-2: a database busy or down while the album's tags are fetched holds the album,
                # looked up again later - never left to the weaker tiers below (Minco Eggersman -
                # Unifony: MusicBrainz busy on its release, written as "Recordings only")
                self.log.warning("album-only tags for %s: %s", g.folder, exc)
                host = {"mb": "musicbrainz"}.get(exc.host, exc.host)
                errors[host] = exc.kind
                code = exc.kind if exc.kind == "rate_limited" else f"{host}_unavailable"
                return planmod.Proposal(**base, status="unresolved", reason_codes=[code],
                                        reason=f"identified, but the album's release could not be fetched: {exc}")
            except Exception as exc:
                self.log.warning("album-only tags for %s: %s", g.folder, exc)
        if trialling:
            return planmod.Proposal(**base, status="unresolved", tier="unresolved", reason_codes=["other"],
                                    reason="set search: no release proven for the whole set")
        alone = getattr(self, "_disc_alone", False)       # (one disc of a set: _per_disc)
        if g.single and not alone and len(files) == 1 and self.use_mb and ma.fingerprint_ready() and \
                ma.acoustid_mode(self.profile.get("acoustid", "unsure")) != "off" and \
                (not hasattr(self.profile, "identifies_singles") or self.profile.identifies_singles()):
            p = self._single(Path(files[0]), base)
            if p:
                return p
        # (WEB-1 / LVE-1 retired, ARCHITECTURE_V2 1b: unresolved.action "leave" is read as "mark"
        # (profiles._from_dict) - what the databases or the web establish is written without a tick)
        ur = self.profile["unresolved"]
        partial_ok = ur.get("allow_partial", True) and \
            self._accepts("partial")                     # (OUT-1: also while a database did not answer)
        disc_partial = alone and partial_ok and getattr(self, "_disc_partial_ok", False)    # (FBK-9)
        if partial_ok and (not alone or disc_partial) and out and out.get("status") in PARTIAL_FROM \
                and out.get("best"):
            # the album is established though its release is not: what every pressing shares
            # (never while MusicBrainz or Discogs failed: the album is retried, it may be matched
            # exactly once both answer)
            try:
                p = self._partial(out, album, files, base)
            except ma.ProviderUnavailable as exc:         # retried later, as the auto path is
                self.log.warning("partial tags for %s: %s", g.folder, exc)
                errors[{"mb": "musicbrainz"}.get(exc.host, exc.host)] = exc.kind
                p = None
                if exc.host == "mb":
                    # BRK-3: MusicBrainz busy or down while the album's tags are gathered - the album
                    # Discogs establishes is tagged from Discogs alone (BRK-2, OUT-1: looked up again)
                    try:
                        p = self._partial_from_discogs(out, album, files, base)
                    except ma.ProviderUnavailable as exc2:
                        self.log.warning("partial tags from Discogs for %s: %s", g.folder, exc2)
                        p = None
                    except Exception as exc2:
                        self.log.warning("partial tags from Discogs for %s failed: %s", g.folder, exc2)
                        p = None
                    if p:
                        words = ("MusicBrainz did not answer: the album's tags are Discogs' alone, "
                                 "MusicBrainz's releases not compared (BRK-3)")
                        p.why = list(p.why or []) + [words]
            except Exception as exc:                      # never more than the fallback it is
                self.log.warning("partial tags for %s failed: %s", g.folder, exc)
                p = None
            if p:
                if (out or {}).get("own_disproved"):
                    # (Partial on files that name TagMender's withdrawn pick: its writes go, not kept)
                    p.restore = self._withdraw_own(p.files, out, title=True, errors=errors)
                return p
        # the album on the web only (MusicBrainz and Discogs established nothing): Partial. (A
        # web-only EP holding a track and its remix is matched here, before the folder is
        # called two versions mixed, below)
        if partial_ok and self.web_partial_on() and album["tracks"]:
            p = self._web(out, album, files, base, by_lengths=alone)
            if p:
                return p
        if noted:
            # DSC-20: nothing the databases or the web gave is usable for the set its own notes list
            # (no candidate, or none established - a Partial, a review's hold or a web album went
            # its own way above): it is proposed from your copy, never taken apart disc by disc
            p = self._noted_proposal(g, noted, files, base, out, errors)
            if p is not None:
                return p
        # titles twice, once with a version's mark ("Twilight" and "Twilight (Remix 2024)"),
        # in a folder no release and no web album fits: two versions of the album rather than
        # one EP's track and its remix (that EP was matched above)
        mixed = mixed_versions(g.files, versions=True)
        if mixed:
            return self._split_or_mixed(g, mixed, errors)
        # a set whose discs are different releases of the album (a remaster and its remix):
        # each disc identified as its own release - and, when they are versions of one album,
        # each planned into a folder of its own (split_versions)
        if not alone and not names:
            self._disc_outs = []
            self._set_note = ""
            p = self._per_disc(g, errors)
            if self.split_on() and not (p and p.tier in ("", "exact") and
                                        all(q.tier in ("", "exact") for q in p.parts or [])):
                # (no disc proven exactly alone: the album's release group's versions, by the lengths)
                was, self._splitting = getattr(self, "_splitting", False), True   # (as _split_or_mixed)
                try:
                    q = self._discs_by_group(g, [out] + list(self._disc_outs), errors)
                finally:
                    self._splitting = was
                if q:
                    return q
            if p:
                return self._discs_split(g, p)
            # (the discs, read alone, left the matcher's last answer theirs: the album's own
            # answer is what its proposal, candidates and scans report are of)
            self._last_out = out
        # ORN-1: the names agree and only a number keeps a release from fitting: the album's original
        # release, album-wide (before the album known from your tags alone writes nothing of a database)
        orig = self._names_original(out, album, files, base, errors) if partial_ok and not alone else None
        if orig:
            return orig
        known = self._known_from_own_tags(out, files, base) if partial_ok and not alone else None
        if known:
            return known
        live = self._live_show(out, files, base, errors) if partial_ok and not alone and not names else None
        if live:
            return live
        if partial_ok and not alone and not names and len(files) > 1:
            # FBK-4: no release and no album established: each file's recording, by its fingerprint
            rp = self._recordings(files, base, errors)
            if rp:
                return rp
        prop = self._unresolved(out, files, base, errors)
        if (out or {}).get("own_disproved"):
            # (TagMender's own earlier pick lost its standing and nothing decides now: its writes go)
            prop.restore = self._withdraw_own(prop.files, out, pick=None, title=True, errors=errors)
        note = getattr(self, "_set_note", "") if not alone and not names else ""
        if note:
            prop.why = list(prop.why or []) + [note]
            prop.notes = list(prop.notes or []) + [note]
            prop.reason = f"{prop.reason}; {note}" if prop.reason else note
        return prop

    def _preferred(self) -> str:
        """HF-4: the database the Sources setting prefers ("musicbrainz" / "discogs"), when the
        other one is asked too; "" when there is no preference (a *_only source, or a matcher
        order with no preferred database)."""
        if not str(getattr(self, "source", "") or "").endswith("_preferred"):
            return ""
        pref = (getattr(self, "cfg", None) or {}).get("prefer_source", "")
        return pref if pref in ("musicbrainz", "discogs") else ""

    def _per_disc(self, g: Group, errors):
        """The album's discs, each identified alone as a one-disc release, when the whole
        set fits no release: the first disc's Proposal, the others in its .parts (each disc
        folder is then planned as an album of its own, tagged from its own release: its
        title, its disc and track numbers). Only when every disc folder proves its own
        release, as strongly as a whole album must: a MusicBrainz or Discogs release
        matched for sure, or a web album whose track lengths agree (a Partial album by
        titles, or from MusicBrainz's or Discogs's album, names no version), and no two
        discs the same release. None otherwise (the set stays as it was found)."""
        discs = sorted({Path(f).parent for f in g.files}, key=lambda d: ma._natural_key(d.name))
        if len(discs) < 2 or any(d.parent != g.folder or not set_dir(d, self._skipper()) for d in discs):
            return None
        props = []
        self._disc_alone = True
        # FBK-9: a disc established only as its album (Partial, from MusicBrainz or Discogs) is its
        # own too, when every disc is so and no two are the same album
        self._disc_partial_ok = True
        try:
            for d in discs:
                sub = Group(d, [f for f in g.files if Path(f).parent == d])
                # (the set's folder names for the disc: "[2CD]" said of the set, not of one disc)
                p = self._identify(sub, names=(g.folder.parent.name, one_disc_name(g.folder.name)))
                self.__dict__.setdefault("_disc_outs", []).append(getattr(self, "_last_out", None))
                own = p.status == "identified" and p.tier in ("", "exact", "album_only", "partial") and \
                    not getattr(p, "held", "")
                if not own:
                    self.log.info("discs of %s not identified alone: %s %s", g.folder, d.name,
                                  p.reason or "; ".join(p.why or []))
                    return None
                p.disc_folder = d
                props.append(p)
        finally:
            self._disc_alone = False
            self._disc_partial_ok = False
        tiers = {p.tier in ("album_only", "partial") for p in props}
        if len(tiers) > 1:
            # (FBK-9: one disc matched for sure, another only as its album - probably one album:
            # every disc is its album's only when every one is so)
            self.log.info("discs of %s: some matched for sure, some only as their album", g.folder)
            return None

        def key(p):
            if p.release_id:
                return (p.provider, p.release_id)
            t = (p.targets or [{}])[0]
            # (FBK-9: an album, not a release - its release group or master, else its title folded;
            # never which databases answered)
            return ("album", (t.get("musicbrainz_releasegroupid") or t.get("discogs_master_id") or
                              [mc.fold((t.get("album") or [""])[0])])[0])
        keys = [key(p) for p in props]
        if len(set(keys)) < len(keys):
            if all(is_version_dir(d, skips=self._skipper()) for d in discs):
                # versions of one disc ("2.0/", "5.0/") that each fit the same release, whose
                # media do not say which is which (match_core.version_view): never tagged as
                # one disc twice, into one folder
                self._set_note = (f"the version folders {', '.join(d.name for d in discs)} each fit "
                                  f"{_release_words(props[0])}, whose media do not tell which version each is "
                                  "(no medium names its channel layout): left for you to choose a release for "
                                  "each folder, or to file them apart")
            return None
        names = "; ".join(f"{d.name}: {_release_words(p)}" for d, p in zip(discs, props))
        note = f"the discs of this set are different releases of the album, each tagged from its own ({names})"
        for p in props:
            p.why = [note] + list(p.why or [])
            p.notes = list(p.notes or []) + [note]
            p.provider_errors = dict(errors, **(p.provider_errors or {}))
        first = props[0]
        first.parts = props[1:]
        return first

    def _mixed(self, g, mixed, errors, why=""):
        """The unresolved album of a folder with two versions of the album mixed in it
        (mixed_versions), and - when the web knows both versions and the files' lengths tell
        them apart - which files are which version, as plan notes. Nothing is split or moved.
        why: why TagMender does not split it itself (_versions_split)."""
        n = sum(len(v) for v in mixed.values())
        words = (f"{MIXED_WORDS} in this folder ({n} titles twice): "
                 "split them into separate folders")
        if why:
            words += f" (not split for you: {why})"
        files = [str(f) for f in g.files]
        notes = []
        if self.profile.provider_on("web", "enabled"):
            try:
                import web_tag
                album = ma.read_album(g.folder, g.folder.parent.name, g.folder.name,
                                      exclude={str(x) for x in self._outside(g)})
                found = web_tag.album_candidates(self.http, album, self.log, self._web_sources()) \
                    if album["tracks"] else []
                notes = versions_apart(mixed, found, self.cfg)
            except Exception as exc:                  # (the notes only help; the album stays unresolved)
                self.log.warning("versions of %s: %s", g.folder, exc)
        return planmod.Proposal(source_dir=str(g.folder), files=files, status="unresolved", tier="unresolved",
                                reason=words, reason_codes=["other"], why=[words], notes=notes,
                                provider_errors=errors)

    # ---- two versions of an album in one folder: a split into a folder per version ------
    def split_on(self) -> bool:
        """split_versions (on by default): two versions of an album found in one folder are
        planned into a folder each."""
        return self.profile.get("split_versions", True) is not False

    def _split_or_mixed(self, g, mixed, errors):
        """The versions of a folder holding two (mixed_versions), each as its own album
        (_versions_split), else the folder unresolved (_mixed) with why it is not split."""
        why = ""
        if self.split_on():
            # (each version keeps its mark in its title even with keep_versions off: the two
            # folders and albums would not be told apart otherwise)
            was, self._splitting = getattr(self, "_splitting", False), True
            try:
                p, why = self._versions_split(g, mixed, errors)
            except ma.ProviderUnavailable as exc:      # (retried later, as any lookup)
                errors[{"mb": "musicbrainz"}.get(exc.host, exc.host)] = exc.kind
                p, why = None, f"a lookup failed ({exc})"
            finally:
                self._splitting = was
            if p:
                return p
        if mc.media_hint(g.folder.name) == "vinyl":
            # VIN-7: a vinyl rip's folder holding two copies of each track - two rips, not
            # versions: held and listed so (Needs Attention, "two rips in one folder")
            pairs = [pr for prs in mixed.values() for pr in prs]
            sides = [sorted({Path(a) for a, b in pairs if not _RIP_COPY_SUFFIX.search(Path(a).stem)} |
                            {Path(b) for a, b in pairs if not _RIP_COPY_SUFFIX.search(Path(b).stem)}),
                     sorted({Path(a) for a, b in pairs if _RIP_COPY_SUFFIX.search(Path(a).stem)} |
                            {Path(b) for a, b in pairs if _RIP_COPY_SUFFIX.search(Path(b).stem)})]
            if all(sides):
                return self._rips_held(g, sides, why, errors)
        return self._mixed(g, mixed, errors, why)

    def _version_alone(self, g, files):
        """files (one version of the album in g's folder) identified as an album of their own:
        the folder's other files left out, as one disc of a set is (_per_disc)."""
        sub = Group(g.folder, sorted(files, key=lambda f: ma._natural_key(str(f))))
        was = getattr(self, "_disc_alone", False)
        self._disc_alone = True
        try:
            return self._identify(sub, names=(g.folder.parent.name, one_disc_name(g.folder.name)))
        finally:
            self._disc_alone = was

    def _versions_split(self, g, mixed, errors):
        """(Proposal, "") of a folder holding two versions of the album (mixed_versions): the
        first version's album, the other in its .parts, each with .split (plan.Planner puts
        each into a folder of its own) - or (None, why not). The candidates are the releases
        each half of the folder is matched with (a copy's " (1)", the titles' version marks or
        the album tags make the halves) or, when the matcher proves no two releases that way,
        the releases of the album's MusicBrainz release group that name a version ("remaster
        2024", "remix 2024"). Every file must fit one candidate's track lengths (assign_versions),
        each version must then be proven as an album of its own, the two different releases
        with different titles."""
        pairs = [pr for prs in mixed.values() for pr in prs]
        paired = {f for pr in pairs for f in pr}
        loose = [Path(f) for f in g.files if Path(f) not in paired]
        info = {}
        for f in [Path(x) for x in g.files]:
            try:
                info[f] = ma.read_file(f)
            except Exception as exc:
                return None, f"{f.name} cannot be read ({exc})"
        vinylish = _vinylish(g)
        pairs, how = version_sides(pairs, info, _RIP_COPY_SUFFIX if vinylish else None)
        guided = bool(how)
        halves = [[a for a, _b in pairs], [b for _a, b in pairs]]
        props, outs = [], []
        for fs in halves:
            props.append(self._version_alone(g, fs))
            outs.append(getattr(self, "_last_out", None))
        why = _not_own(props)
        if why.startswith("both halves fit the same release") and not loose and vinylish and \
                (how == "copy names" or sorted(map(sorted, halves)) == sorted(map(sorted, rip_sets(g.files)))):
            if not one_rip_each(halves):
                # (the copy marks fall on files of both rips: never split on them)
                return None, ("the copy marks in the names do not divide the files into two rips (each set's "
                              "files would be of both)")
            # VIN-7: two rips of one record saved into one folder ("01.AFTK.flac", "01.AFTK (1).flac")
            got, why2 = self._rips_split(g, props, halves, errors)
            if got is not None:
                return got, ""
            why = why2 or why
        if not why:
            got, unsure, _cost = assign_versions(pairs, loose, info, [p.release_secs for p in props], self.cfg, guided)
            if unsure:
                why = (f"their lengths do not tell these apart: {_names(unsure)} "
                       f"({_release_words(props[0])} or {_release_words(props[1])})")
            else:
                if [sorted(x) for x in got] != [sorted(x) for x in halves]:
                    # (the lengths say otherwise: the files identified again, as they are)
                    keys = [_release_key(p) for p in props]
                    props = [self._version_alone(g, fs) for fs in got]
                    if _not_own(props) or [_release_key(p) for p in props] != keys:
                        return None, "the files' lengths and the releases they fit do not settle"
                return self._split_done(g, props, got, errors)
        # the album's release group: its releases that name a version, against the files' lengths
        found, why2 = self._group_split(g, pairs, loose, info, guided, outs)
        if found:
            return self._split_done(g, *found, errors)
        return None, why2 or why

    def _split_done(self, g, props, groups, errors):
        """(Proposal, "") of the split, or (None, why) when the versions' titles are the same."""
        titles = [mc.fold(((p.targets or [{}])[0].get("album") or [""])[0]) for p in props]
        if titles[0] == titles[1]:
            return None, (f"{_release_words(props[0])} and {_release_words(props[1])} have the same title: "
                          "their folders would not tell them apart")
        lines = "; ".join(f"{_release_words(p)}: {_names(sorted(fs, key=lambda f: ma._natural_key(str(f))))}"
                          for p, fs in zip(props, groups))
        note = (f"{len(props)} versions of this album were in one folder ({lines}): "
                "each goes to a folder of its own, tagged from its own release")
        return self._as_split(g, props, note, errors), ""

    def _group_split(self, g, pairs, loose, info, guided, outs):
        """((props, groups), "") from the releases of the MusicBrainz release group the matcher
        found the halves in that name a version, the two that the files' lengths fit (each
        version then tagged from its release, as one chosen for it) - or (None, why not). Two
        releases of one version fitting alike (a CD and its download) settle nothing."""
        mbids = [((o or {}).get("best") or {}).get("mb_id") for o in outs]
        mbid = next((m for m in mbids if m), "")
        if not (mbid and self.use_mb):
            return None, ""
        rel = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{mbid}?inc=release-groups&fmt=json", "mb")
        rg = ((rel or {}).get("release-group") or {}).get("id")
        if not rg:
            return None, ""
        data = self.http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rg}"
                                  "&inc=recordings+artist-credits+media&limit=100&fmt=json", "mb")
        cands = []
        for r in (data or {}).get("releases") or []:
            key = _mb_version(r)[0]
            secs = release_secs(r)
            if key and len(secs) >= len(pairs) and all(x for _t, x in secs):
                cands.append((key, r, secs))
        tries = []
        for i, (k1, r1, s1) in enumerate(cands):
            for k2, r2, s2 in cands[i + 1:]:
                if k1 == k2:
                    continue
                got, unsure, cost = assign_versions(pairs, loose, info, [s1, s2], self.cfg, guided)
                # (each version's files its release's every track: a release with more is
                # another edition - a deluxe set holding both - not this version)
                if not unsure and len(got[0]) == len(s1) and len(got[1]) == len(s2):
                    tries.append((cost, (r1, r2), got))
        if not tries:
            return None, (f"the files' lengths fit no two versions of the album's release group "
                          f"({len(cands)} releases name a version)") if cands else ""
        tries.sort(key=lambda x: x[0])
        if len(tries) > 1 and tries[1][0] - tries[0][0] <= 1.0:
            a, b = tries[0][1], tries[1][1]
            return None, (f"releases of the release group fit alike ({', '.join(r['id'] for r in a)} and "
                          f"{', '.join(r['id'] for r in b)})")
        _cost, (r1, r2), got = tries[0]
        props = [self._forced(Group(g.folder, sorted(fs, key=lambda f: ma._natural_key(str(f)))),
                              f"https://musicbrainz.org/release/{r['id']}") for r, fs in ((r1, got[0]), (r2, got[1]))]
        if any(p.status != "identified" for p in props):
            bad = next(p for p in props if p.status != "identified")
            return None, bad.reason or "a version's release does not fit its files"
        for p in props:
            p.why = [w for w in p.why if not str(w).startswith(("the release you chose", "release "))]
            p.why.insert(0, "the release of the album's release group whose track lengths these files fit")
        return (props, got), ""


    def _discs_split(self, g, first):
        """A set whose discs are different releases (_per_disc), when they are versions of one
        album (one MusicBrainz release group, one Discogs master or, from the web, one title
        without its version) and split_versions is on: each disc planned into a folder of its
        own, as _versions_split does; else the discs as _per_disc left them (tagged in place)."""
        props = [first] + list(first.parts or [])
        if not self.split_on() or len(props) < 2:
            return first

        def one(key):
            vals = [tuple((p.targets or [{}])[0].get(key) or []) for p in props]
            return all(vals) and len(set(vals)) == 1, all(vals)
        same, known = one("musicbrainz_releasegroupid")
        if not known:
            same, known = one("discogs_master_id")
        if not known:
            bases = {mc.fold(mc.drop_release_type(web_album_title(((p.targets or [{}])[0].get("album") or [""])[0])))
                     for p in props}
            same = len(bases) == 1
        titles = [mc.fold(((p.targets or [{}])[0].get("album") or [""])[0]) for p in props]
        if not same or len(set(titles)) < len(titles):
            return first
        for p in props:                             # (_per_disc's own note says what each disc is)
            p.why = [w for w in p.why if not str(w).startswith("the discs of this set are different releases")]
            p.notes = [w for w in p.notes if not str(w).startswith("the discs of this set are different releases")]
        lines = "; ".join(f"{p.disc_folder.name}: {_release_words(p)}" for p in props)
        note = (f"{len(props)} versions of this album were in one folder, a disc each ({lines}): "
                "each goes to a folder of its own, tagged from its own release")
        first.parts = []
        return self._as_split(g, props, note, {}, own_dirs=True)

    def _rips_split(self, g, props, groups, errors):
        """VIN-7: (Proposal, "") splitting one folder holding two rips of one record - each set
        of files identified alone (_version_alone) and proven on its own (exact at the auto
        threshold, every track of the release there and every length agreeing), each a record's (its media vinyl) - into a copy each,
        filed apart as any two copies (their folders named by their rips, VIN-3); or (None, why
        not): the folder is then held, named in Needs Attention ("two rips in one folder")."""
        if self.profile.get("vinyl_rip_folders", True) is False:
            return None, "the profile keeps vinyl rips as any album (vinyl_rip_folders off)"
        same = same_audio_lengths(groups)
        if same:
            # (a half whose every length is the other's to the sample is no other rip: a transcode
            # of the same rip, or the same rip twice - never split, never two copies)
            return None, same
        for p in props:
            if p.status != "identified" or (p.tier or "exact") != "exact" or not self._complete(p) \
                    or len(p.targets or []) != len(p.files or []) or not self._sure(p) \
                    or not getattr(p, "all_lengths", False):
                return None, (f"{len(p.files)} of its files ({_names(p.files[:3])}...) are not a whole copy of "
                              "the record proven on its own")
            media = [m for t in p.targets or () for m in t.get("media") or ()]
            if not media or not all(mc.media_kind(m) == "vinyl" for m in media):
                return None, "the files are no record's rips"
        # (the copy without a copy's mark in its names, "x.flac" beside "x (1).flac", is the first)
        order = sorted(range(len(props)), key=lambda k: sum(bool(_RIP_COPY_SUFFIX.search(Path(f).stem))
                                                          for f in groups[k]))
        props, groups = [props[k] for k in order], [groups[k] for k in order]
        lines = "; ".join(f"{_names(sorted(fs, key=lambda f: ma._natural_key(str(f))))}" for fs in groups)
        note = (f"two rips of this record were in one folder ({lines}): each goes to a folder of its own, "
                "a copy of its own (VIN-7)")
        first = self._as_split(g, props, note, errors)
        import tagio
        for p in props:
            p.split["rips"] = True
            # (what each rip says of itself - its comment: plan._rips_apart gives a scan folder
            # to the rip whose words are on its scans)
            try:
                p.split["words"] = "\n".join(str(x) for x in tagio.read(p.files[0]).get("comment") or ())
            except Exception:
                p.split["words"] = ""
        return first, ""

    def _rips_held(self, g, groups, why, errors):
        """VIN-7: the folder holding two rips that are not split for you, held (unresolved) with
        both sets of files named - Needs Attention lists it as "two rips in one folder"."""
        lines = " and ".join(f"[{_names(sorted(fs, key=lambda f: ma._natural_key(str(f))))}]" for fs in groups)
        words = f"{RIPS_WORDS}: {lines}; sort them into a folder each" + (f" (not split for you: {why})" if why else "")
        return planmod.Proposal(source_dir=str(g.folder), files=[str(f) for f in g.files], status="unresolved",
                                tier="unresolved", reason=words, reason_codes=["two_rips"], why=[words],
                                provider_errors=errors)

    def _rips_or_held(self, g, groups, errors):
        """VIN-7: a folder holding two rips told apart by their tags (rip_sets): each set
        identified alone, split as _rips_split does - else held and listed (_rips_held)."""
        was, self._splitting = getattr(self, "_splitting", False), True
        try:
            props = [self._version_alone(g, fs) for fs in groups]
        except ma.ProviderUnavailable as exc:
            errors[{"mb": "musicbrainz"}.get(exc.host, exc.host)] = exc.kind
            return self._rips_held(g, groups, f"a lookup failed ({exc})", errors)
        finally:
            self._splitting = was
        got, why = self._rips_split(g, props, groups, errors) if self.split_on() else (None, "split_versions is off")
        return got if got is not None else self._rips_held(g, groups, why, errors)

    def _discs_by_group(self, g, outs, errors):
        """A two-disc set whose discs are two versions of the album (a remaster on disc 1, its
        remix on disc 2), told apart by the releases of the album's MusicBrainz release group
        that name a version (_group_split, the discs' tracks paired by title): each disc
        split into a folder of its own, tagged from the release its lengths fit. None when the
        discs are not paired title by title, or their lengths do not tell the versions apart."""
        discs = sorted({Path(f).parent for f in g.files}, key=lambda d: ma._natural_key(d.name))
        if len(discs) != 2 or any(d.parent != g.folder or not set_dir(d, self._skipper()) for d in discs):
            return None
        by = [sorted((Path(f) for f in g.files if Path(f).parent == d), key=lambda f: ma._natural_key(f.name))
              for d in discs]
        if len(by[0]) != len(by[1]) or len(by[0]) < 2:
            return None
        info = {}
        try:
            for f in by[0] + by[1]:
                info[f] = ma.read_file(f)
        except Exception:
            return None
        if not all(mc.track_titles_agree(web_album_title(info[a]["title"]), web_album_title(info[b]["title"]))
                   for a, b in zip(*by)):
            return None
        try:
            found, why = self._group_split(g, list(zip(*by)), [], info, True, outs)
        except ma.ProviderUnavailable:
            return None
        if not found:
            if why:
                self.log.info("discs of %s not split by the release group: %s", g.folder, why)
            return None
        props, got = found
        if sorted(got[0]) == sorted(by[1]):            # (the release group lists disc 2's version first)
            props, got = props[::-1], got[::-1]
        if sorted(got[0]) != sorted(by[0]):           # (each disc one version, as the lengths say)
            return None
        for p, d in zip(props, discs):
            p.disc_folder = d
        lines = "; ".join(f"{d.name}: {_release_words(p)}" for d, p in zip(discs, props))
        titles = [mc.fold(((p.targets or [{}])[0].get("album") or [""])[0]) for p in props]
        if titles[0] == titles[1]:
            return None
        note = (f"{len(props)} versions of this album were in one folder, a disc each ({lines}): "
                "each goes to a folder of its own, tagged from its own release")
        return self._as_split(g, props, note, errors, own_dirs=True)

    def _as_split(self, g, props, note, errors, own_dirs=False):
        """The versions as albums of one split: the first, the others in its .parts. own_dirs:
        each version's own disc folder (its rip log, cue sheet and scans are that version's)."""
        everyone = [list(map(str, p.files)) for p in props]
        for k, p in enumerate(props):
            p.split = {"of": str(g.folder), "parent": str(g.folder.parent), "index": k, "count": len(props),
                       "others": [f for j, fs in enumerate(everyone) if j != k for f in fs],
                       "own_dirs": [str(p.disc_folder)] if own_dirs and getattr(p, "disc_folder", None) else [],
                       "why": note}
            p.why = [note] + list(p.why or [])
            p.notes = [note] + list(p.notes or [])
            p.provider_errors = dict(errors, **(p.provider_errors or {}))
        first = props[0]
        first.parts = props[1:]
        return first

    def web_partial_on(self) -> bool:
        """providers.web.partial (on by default with the web provider): an album only the
        web knows gets Partial tags from it."""
        return self.profile.provider_on("web", "partial")

    def _forced(self, g: Group, ref: str, discs=None, claimed=None, release=None,
                chosen_by_you=False, missing_discs=(), numbered=None, guessed=False,
                guess_below=None) -> planmod.Proposal:
        """The release the user chose for this album (Picard's "Other versions", or a pasted
        MusicBrainz or Discogs link): no search; the matcher's score of it is shown, and the
        tags are written as for any match - when its tracks line up with the files.
        DSC-10: discs ({folder: the release's disc}) and claimed (the Proposal of the disc whose
        own match found the release): sibling folders the release claimed by their fit, each
        read as its disc of the release, the whole scored as one album (its margin the claiming disc's). release: ("mb" |
        "discogs", ID) when known already (ref is then only shown). chosen_by_you: the release is
        yours (Change Release, Use … and File It, the command line's chosen release) - recorded so
        (CHG-1); never for TagMender's own picks made this way (a version split, a set's discs).
        missing_discs: SET-1's discs of the release the index found no folder for - those discs'
        tracks missing, and only those, still let every length agree. numbered ({path: track number},
        SET-2): the place on its disc the index proved each file holds, for a file whose tags and name
        give none ("Track 01.flac" of a box's disc alone). guessed, guess_below (TagMender's own pick
        that is a guess, known before or by its score below GUESS_BELOW): no Discogs pressing beside a
        MusicBrainz release (DGL-1: _forced_discogs otherwise)."""
        kind, rid = release or parse_release_ref(ref)
        outside = self._outside(g)
        album = ma.read_album(g.folder, g.folder.parent.name, g.folder.name, exclude={str(x) for x in outside},
                              **({"disc_dirs": dict(discs)} if discs else {}))
        self._note_dropped(album)
        if discs:
            album = _renumbered(album, discs)
            album["~set_discs"] = True                 # (_set_layer_tracks: each folder a medium)
        if numbered:
            album = dict(album, tracks=[dict(t, num=numbered[t["path"]]) if not t.get("num") and t.get("path") in numbered
                                        else t for t in album.get("tracks") or ()])
        mine = {str(f) for f in g.files}
        files = [t["path"] for t in album["tracks"] if t.get("path") in mine] or [str(f) for f in g.files]
        base = dict(source_dir=str(g.folder), files=files, provider_errors={})
        if kind is None:
            return planmod.Proposal(**base, status="unresolved", reason_codes=["other"],
                                    reason=f"not a MusicBrainz or Discogs release: {ref}")
        try:
            if kind == "mb":
                det = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                         f"?inc=recordings+artist-credits+labels+url-rels+release-groups&fmt=json", "mb")
                cand = ma.mb_candidate(det) if det else None
            else:
                det = self.http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
                cand = ma.discogs_candidate(det, self.dm) if det and self.dm is not None else None
        except ma.ProviderUnavailable as exc:
            return planmod.Proposal(**base, status="unresolved", reason_codes=[exc.kind if exc.kind == "rate_limited"
                                                                               else "other"],
                                    reason=f"the release you chose could not be fetched: {exc}")
        if not cand:
            return planmod.Proposal(**base, status="unresolved", reason_codes=["other"],
                                    reason=f"the release you chose was not found: {ref}")
        sc = mc.score_candidate(album, cand, self.cfg)
        if album.get("folder_reading"):
            # (FLD-2: the release you chose, scored under the folder name's "Artist - Album" reading
            # too - a flat layout's folder above is no artist: the reading that agrees better)
            alt = ma.with_reading(album, album["folder_reading"])
            s2 = mc.score_candidate(alt, cand, self.cfg)
            if float(s2.get("confidence") or 0) > float(sc.get("confidence") or 0):
                album, sc = alt, s2
        if claimed is not None:
            # (DSC-10: a set's title is its folder's, or the title one of its discs is tagged with -
            # "The Stranger" on the disc of the album in "The Stranger Legacy Edition (with BestBuy
            # Bonus Disc)": scored as the title that agrees best)
            for t in sorted({_first(ex.read_meta(f), "album") for f in g.files} - {"", album.get("title")}):
                alt = dict(album, title=t)
                s2 = mc.score_candidate(alt, cand, self.cfg)
                if float(s2.get("confidence") or 0) > float(sc.get("confidence") or 0):
                    album, sc = alt, s2
        if (sc.get("cand") or {}).get("version_media"):
            # (MED-22c: a copy of an SACD's layers, chosen by hand - scored, and tagged, as the
            # layers' own tracks of the release, as the matcher's own pick is: version_view)
            cand = sc["cand"]
        if kind != "mb":
            # BAR-13: a pressing your code names, chosen by hand, listing too few tracks to tag -
            # tagged from the full entry of its master, as when the matcher picks it
            view = self._code_twin_view(album, cand, sc)
            if view:
                sc, cand = view, view["cand"]
        # (DSC-10: a claimed set is scored as one album, as any match: never the claiming disc's score)
        best = dict(cand, confidence=float(sc.get("confidence") or 0) if claimed is not None else 100.0,
                    notes=list(sc.get("notes") or []))
        if (sc.get("cand") or {}).get("whole_works"):
            best["whole_works"] = True               # TRK-5: tagged one track per work, as scored
        else:                                        # (one per work: no file missing, no slots)
            best.update(_slots_of(album, cand, sc))
        if kind == "mb":
            best["mb_id"] = cand["id"]
            # DGL-1: the Discogs release beside a MusicBrainz release taken here (yours, or TagMender's
            # own index or version pick) - never the first of several it links by order alone
            guess = guessed or (guess_below is not None and float(best.get("confidence") or 0) < float(guess_below))
            dgid = "" if guess else self._forced_discogs(album, cand, sc)
            best["discogs_id"], best["discogs_ids"] = dgid, [dgid] if dgid else []
        else:
            best["discogs_id"] = cand["id"]
            twin = release_twin(ref)
            twin_note = ""
            if twin:
                # (TIE-1: the suggested Discogs pressing confirmed with MusicBrainz's entry of it -
                # tagged from both, as the matcher's own pick would have been - only when that
                # MusicBrainz release is this pressing: it links it, or barcode / catalogue number
                # and country agree; never two pressings paired)
                if self._is_twin(twin[1], cand):
                    best["mb_id"] = twin[1]
                else:
                    twin_note = (f"MusicBrainz release {twin[1]} is not this Discogs pressing (or could not be "
                                 "read): tagged from Discogs alone")
        # (only a release you chose is called so: one TagMender took itself - DSC-12a's own album, a
        # set's release - says which, never "you chose" it)
        why = ([f"the release you chose ({ref}); the matcher scores it {sc.get('confidence', 0):.0f}"]
               if chosen_by_you else [f"release {ref}; the matcher scores it {sc.get('confidence', 0):.0f}"]) \
            if claimed is None else []
        if kind != "mb" and twin_note:
            why.append(twin_note)
        fits = sc.get("tracks_ok") or (best.get("slots") and mc.score_candidate(
            album, mc.slot_view(album, cand) or cand, self.cfg).get("tracks_ok"))
        if best.get("slots") and best.get("missing"):
            why.append(f"tracks {mc.missing_text(best['missing'])} of {best['release_tracks']} are not in the folder")
        if not fits:
            why.append("its track list does not fit the files well: check the preview")
        if claimed is not None:
            best["all_lengths"] = bool(mc.lengths_all_agree(sc))
            if not best["all_lengths"] and missing_discs and best.get("slots") and best.get("missing") and \
                    {int(d) for d in best["missing"] if str(d).isdigit()} == {int(d) for d in best["missing"]} and \
                    {int(d) for d in best["missing"]} <= {int(d) for d in missing_discs}:
                # (SET-1: a set with whole discs missing - the index found which - is read as the
                # release's discs it holds: every length of those agreeing is all its lengths)
                view = mc.slot_view(album, cand)
                best["all_lengths"] = bool(view and mc.lengths_all_agree(mc.score_candidate(album, view, self.cfg)))
        out = {"status": "auto", "best": best, "why": why,
               "margin": getattr(claimed, "margin", None) if claimed is not None else None}
        try:
            prop = self._identified(out, album, files, base)
        except ma.ProviderUnavailable as exc:
            return planmod.Proposal(**base, status="unresolved", reason_codes=["other"],
                                    reason=f"the release you chose could not be fetched: {exc}")
        except Exception as exc:
            return planmod.Proposal(**base, status="unresolved", reason_codes=["incomplete_album"],
                                    reason=f"the release you chose does not fit the files: {exc}")
        prop.why = why + [w for w in prop.why if w not in why]
        if chosen_by_you:
            # CHG-1 / MOV-6: your choice, recorded as what decided the pressing (the job's
            # "pressing chosen by you": match_core._kept_choice keeps it standing whatever its
            # score), and said in the plan's notes
            prop.evidence = list(prop.evidence or []) + ["pressing chosen by you"]
            prop.notes = list(prop.notes or []) + [f"release chosen by you (score {float(sc.get('confidence') or 0):.0f})"]
        return prop

    def _is_twin(self, mbid, dg_cand) -> bool:
        """TIE-1 / M4: MusicBrainz release MBID is the Discogs candidate's own pressing
        (match_core.same_pressing: it links it, or its barcode or catalogue number and country
        agree). False when it cannot be read."""
        try:
            det = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{mbid}"
                                     f"?inc=recordings+artist-credits+labels+url-rels+release-groups&fmt=json", "mb")
        except ma.ProviderUnavailable:
            return False
        mb = ma.mb_candidate(det) if det else None
        return bool(mb) and bool(mc.same_pressing(mb, dg_cand))

    def _forced_discogs(self, album, cand, sc) -> str:
        """DGL-1 for a MusicBrainz release taken without decide (Engine._forced: a release you chose,
        TagMender's index or version pick): the Discogs release written beside it. The one it links,
        when it links exactly one (TAG-4's shape and PRF-6 still checked: _discogs_twin). Of several
        linked, none - not the first by order, nor the only one left by its shape - unless your copy's
        own code (barcode, disc ID, matrix, shop UPC: SC's rank, match_core.copy_proves) proves exactly
        one of them as strongly (match_core.discogs_beside, each linked release fetched and scored)."""
        links = list(dict.fromkeys(str(x) for x in [cand.get("discogs_id")] + list(cand.get("discogs_ids") or ())
                                   if x))
        if len(links) <= 1:
            return links[0] if links else ""
        rank = mc.copy_proves(sc)
        if rank < 2 or self.dm is None or not (self.use_discogs or self.token):
            return ""
        scored = []
        for x in links:
            try:
                det = self.http.get_json(f"https://api.discogs.com/releases/{x}", "discogs")
            except ma.AuthError:
                raise
            except Exception:                            # noqa: BLE001 - not known: none written
                return ""
            if det:
                scored.append(mc.score_candidate(album, ma.discogs_candidate(det, self.dm), self.cfg))
        got = mc.discogs_beside(dict(sc, cand=cand), scored, rank)
        self.log.info("MusicBrainz %s links %d Discogs releases (%s): %s (DGL-1)", cand.get("id"), len(links),
                      ", ".join(links), f"your copy's code proves {got}" if got else "none written")
        return got

    CODE_TWIN_VERSIONS = 20         # (BAR-13, a hand-chosen release: its master's versions read at most)

    def _code_twin_view(self, album, cand, sc):
        """BAR-13 for a release you chose (Engine._forced): the Discogs entry carrying your copy's
        own code whose track list is too sparse to tag, scored with the tracks of a full entry of
        its master as match_core.code_twins scores it when the matcher finds it; None otherwise
        (the chosen release then stands as it is)."""
        n = len(album.get("tracks") or ())
        tracks = cand.get("tracks") or ()
        if sc.get("code") not in mc.OWN_CODES or not cand.get("master_id") or self.dm is None or \
                not (len(tracks) < n or (len(tracks) == n and not sc.get("dur_cov"))):
            return None
        try:
            ids = _discogs_versions(self.http, cand["master_id"]) or set()
            others = []
            for vid in sorted(ids - {str(cand["id"])})[:self.CODE_TWIN_VERSIONS]:
                det = self.http.get_json(f"https://api.discogs.com/releases/{vid}", "discogs")
                if det:
                    others.append(mc.score_candidate(album, ma.discogs_candidate(det, self.dm), self.cfg))
        except ma.ProviderUnavailable:
            return None
        view = next((s for s in mc.code_twins(album, [sc] + others, self.cfg)
                     if str(s["cand"].get("id")) == str(cand["id"])), None)
        return view if view is not None and view["cand"].get("tracks_of") else None

    def _release(self, best):
        return ma.release_fields(best)

    @staticmethod
    def _twin_slots(album, rel, tags_mb, best, n, ps=None):
        """IDM-1: the MusicBrainz entry of a Discogs pick's pressing (its "mb_twin") listing
        more tracks than your files (King Crimson - Islands, 40th Anniversary: the CD and its
        DVD-Audio, 49 tracks, of which your 12 files are the CD): each file tagged as its own
        track of it, as when MusicBrainz's pick leads (match_core.slot_view). Otherwise TAGS_MB
        unchanged: the twin's tags were dropped and the album re-tagged from Discogs alone, so
        planning the same files again after their first job gave other tags."""
        if not tags_mb or len(tags_mb) == n or best.get("source") != "discogs" or best.get("slots") \
                or best.get("version_tracks") or best.get("box_disc"):
            return tags_mb
        cand = ma.mb_candidate(rel)
        if len(cand.get("tracks") or ()) != len(tags_mb):
            return tags_mb
        view = mc.slot_view(album, cand)
        if not view or not view.get("missing") or len(view.get("slots") or ()) != n:
            return tags_mb
        digital = _unheld_digital_media(rel, view["slots"])     # (MED-20, as when MusicBrainz leads)
        if digital:
            again = mb_tags.release_tags(rel, ps, uncounted=digital)
            tags_mb = again if len(again) == len(tags_mb) else tags_mb
        return [tags_mb[k] for k in view["slots"]]

    def _identified(self, out, album, files, base, versions=True, album_wide=False):
        """versions: the release's version kept visible (keep_version); never for an album
        whose pressings tie (album only: which version is not known). album_wide (ORG-1): the
        pressing is not proven - the album's Discogs tags come from all its releases, its
        original in what your copy was made from first (_album_wide_discogs), and MusicBrainz
        preferred, the release group's original is the album's (_album_original_mb)."""
        best = out["best"]
        rel = det = None
        mbid = best.get("mb_id") or ""
        dgid = best.get("discogs_id") or (best["id"] if best["source"] == "discogs" else "")
        tags_mb = tags_dg = None
        mb_down = None
        if album_wide and not mbid and dgid and self.use_mb:
            # MBW-1 (PRF-1 (C)'s mirror): an unproven album Discogs found, with no MusicBrainz release
            # of your pressing: the album's MusicBrainz release in what your copy was made from gives
            # what is the album's - release group, artist IDs, release type, the recordings when every
            # release of the group has the same ones - never its pressing's (_album_only drops them)
            try:
                mbid = self._album_mb_pick(out, album, len(files), dgid)
            except ma.ProviderUnavailable as exc:
                self._note_mb_down(exc)
                mbid = ""
            except Exception as exc:
                self.log.info("the album's MusicBrainz release of Discogs %s: %s", dgid, exc)
                mbid = ""
        if mbid and self.use_mb:
            ps = self.profile.picard_tags()
            try:
                rel = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{mbid}?inc={mb_tags.inc_for(ps)}"
                                         "&fmt=json", "mb")
            except ma.ProviderUnavailable as exc:
                # MusicBrainz busy or down: Discogs's own release, when the match names one and
                # Discogs can be read, tags the album; else it is tried again later
                # HF-4: never from Discogs alone while MusicBrainz is the preferred database
                if not (dgid and self.dm is not None and (self.use_discogs or self.token)) or \
                        self._preferred() == "musicbrainz":
                    raise
                mb_down, rel = exc, None
                self._note_mb_down(exc)
            full_rel = rel
            if rel and not best.get("version_tracks") and (vt := _set_layer_tracks(album, rel, len(files))):
                # MED-22c / DUP-1: a set joined by its folders (SET-1, DSC-10) holding both layers of a
                # hybrid SACD, each in a folder of its own: each folder its own medium, every file
                # kept - the layers numbered by the physical disc (_layer_copy), never one dropped
                best = dict(best, version_tracks=vt)
            if rel and not best.get("version_tracks"):
                # MED-22: a hybrid SACD's layers listed as media of their own are one disc: your
                # copy's layer of each, numbered as the discs are (2 hybrid SACDs listed as 4
                # media: discs 1 and 2 of 2). A version view keeps every medium (its folders are
                # the layers: match_core.version_view)
                rel = mb_tags.one_layer(rel, _layer_prefer(album, rel, best.get("box_disc")))
            if rel:
                tags_mb = mb_tags.release_tags(rel, ps)
                tags_mb = self._twin_slots(album, rel, tags_mb, best, len(files), ps)
        if not (mbid and self.use_mb):
            ps = self.profile.picard_tags()
        mb_original = dict(best.get("_org_original") or {})
        if album_wide and mbid and self.use_mb and self._preferred() == "musicbrainz" and not mb_original:
            # ORG-1: MusicBrainz preferred, the pressing unproven: the release group's original in
            # what your copy was made from is the album's release - tagged from it whole, as a
            # release you chose (its pressing's tags dropped, the album marked Partial: _album_only),
            # the Discogs release it links the Discogs base
            try:
                mb_original = mc.original_mb_release(self.http, mbid, _copy_made_from(album), len(files))
            except Exception as exc:
                self.log.info("the MusicBrainz original of %s not found: %s", mbid, exc)
            if mb_original.get("id") and mb_original["id"] != mbid:
                moved = self._from_mb_original(out, album, files, base, mb_original)
                if moved is not None:
                    return moved
                # (the original cannot be read or does not line up with your files: the pick stays,
                # and the original's ID is not written - one release's tags, never two)
                mb_original = dict(mb_original, id="")
        twin_against = []
        if dgid and best.get("source") == "mb" and self.dm is not None and (self.use_discogs or self.token):
            # (the Discogs release MusicBrainz links is the same pressing only with the same discs:
            # a 3-CD edition linking its 1-CD bonus EP is no twin - none of the EP's fields; PRF-6:
            # nor one of a format your copy cannot be - an MP3 download for your FLAC files)
            dgid = self._discogs_twin(best, rel, dgid, album, twin_against)
        elif dgid and mbid and rel and best.get("source") == "discogs" and not album_wide and album and \
                self.dm is not None and (self.use_discogs or self.token):
            # PRF-7: the matcher's combined pick - a Discogs release and its MusicBrainz twin - is
            # PRF-6's case too: the Discogs half of a format your copy contradicts (Low Roar - ross.:
            # Discogs 14378803, an MP3-only download, beside your FLAC files and MusicBrainz 7faa64b9
            # your barcode proves) is not your pressing - MusicBrainz's pressing tags, the album's
            # Discogs tags only (PRF-5). Never when your copy is against MusicBrainz's too
            try:
                d0 = self.http.get_json(f"https://api.discogs.com/releases/{dgid}", "discogs")
            except ma.AuthError:
                raise
            except Exception:
                d0 = None
            bad = mc.format_against_copy(album, ma.discogs_candidate(d0, self.dm)) if d0 else []
            if bad and not mc.format_against_copy(album, ma.mb_candidate(rel)):
                self.log.info("Discogs %s paired with MusicBrainz %s is not your copy's pressing: %s",
                              dgid, mbid, "; ".join(bad))
                twin_against.append((str(dgid), bad))
                dgid = ""
        wide_only = ""
        if album_wide and not dgid and self.dm is not None and (self.use_discogs or self.token):
            # PRF-1 (C): an unproven album MusicBrainz found with no Discogs release linked: the
            # Discogs release of the album the matcher scored best fills the album's tags (its
            # master's, pooled: _album_wide_discogs) - never its pressing's (_album_only)
            dgid = _album_discogs_pick(out)
        elif not dgid and mbid and (best.get("source") == "mb" or twin_against) and tags_mb is not None and \
                self.dm is not None and (self.use_discogs or self.token) and \
                self.profile.enrichment()["merge_mode"] != "mb_only":
            # PRF-5: MusicBrainz's release is proven (your disc ID, barcode, shop UPC) and Discogs has
            # no entry of that pressing (none linked, or PRF-6: one your copy's format rules out): the
            # album's Discogs tags - credits, styles, companies, master - pooled from its Discogs
            # releases (ORG-1/ORG-3), as the plugin writes them; never one Discogs pressing's IDs,
            # barcode, catalogue number, label, country, date or media - MusicBrainz's stay
            # (Daniel Rossen - Silent Hour Golden Mile, Low Roar - 0, Lord Huron - The Cosmic Selector)
            dgid = _album_discogs_pick(out, avoid={x for x, _bad in twin_against})
            if dgid:
                linked = "linked by" if best.get("source") == "mb" else "paired with"
                wide_only = ("; ".join(f"Discogs {x} {linked} MusicBrainz is not your copy's pressing "
                                       f"({'; '.join(bad)}) ({'PRF-6' if linked == 'linked by' else 'PRF-7'})"
                                       for x, bad in twin_against)
                             or f"MusicBrainz release {mbid} is proven by your copy and Discogs lists no entry of "
                                "that pressing")
        es = self.profile.enrichment()
        dparts = None
        wide_note = ""
        pool_dates = []                   # DAT-6: the pooled Discogs releases' own dates
        cls = None                        # CLS-2: (classical, reasons), once both releases are read
        if dgid and self.dm is not None and (self.use_discogs or self.token):
            try:
                det = self.http.get_json(f"https://api.discogs.com/releases/{dgid}", "discogs")
            except ma.AuthError:
                if mb_down is None:
                    raise
                raise mb_down from None         # (Discogs refused too: tried again later)
            cls = self._classical(album, files, rel, det)
            if det:
                dparts = discogs_parts(det, self.dm, self.http, es, whole_works=bool(best.get("whole_works")),
                                       classical=cls[0])
            if dparts and best.get("tracks_of") and best.get("source") == "discogs" and \
                    (dparts[1] is None or len(dparts[1]) != len(files)):
                # BAR-13: the pressing your code names lists too few of its tracks (Discogs 16262491,
                # 131 of a box's 139, no lengths): each file is tagged as its track of the full entry
                # of the same album the matcher compared (match_core.code_twins), the release's own
                # fields (IDs, label, number, barcode, date, country, notes, its discs' format)
                # staying its own
                full = self.http.get_json(f"https://api.discogs.com/releases/{best['tracks_of']}", "discogs")
                fparts = discogs_parts(det, self.dm, self.http, es, whole_works=bool(best.get("whole_works")),
                                       tracks_det=full, classical=cls[0]) if full else None
                if fparts and fparts[1] is not None and len(fparts[1]) == len(files) and fparts[2] == dparts[2]:
                    dparts = fparts
            if (album_wide or wide_only) and dparts and det and not best.get("tracks_of") and \
                    hasattr(self.dm, "pool_album_wide"):
                # ORG-1: the album's Discogs tags from all its releases, never one pressing's
                plain = not (best.get("slots") or best.get("version_tracks") or best.get("box_disc"))
                try:
                    dparts, wide_note = self._album_wide_discogs(
                        det, dparts, out, album, len(files), es, cls[0], (mb_original or {}).get("discogs") or "",
                        bool(best.get("whole_works")), plain, pool_dates)
                except Exception as exc:
                    self.log.warning("album-wide Discogs tags of %s: %s", dgid, exc)
            if wide_only and dparts:
                # PRF-5: only what is true of the album - no Discogs pressing's tags beside MusicBrainz's
                # proven ones (the plugin's album_wide_only)
                dparts = (self.dm.album_wide_only(dparts[0]),
                          [self.dm.album_wide_only(t) for t in dparts[1]] if dparts[1] is not None else None,
                          dparts[2])
                wide_note = (f"{wide_only}: the album's Discogs tags only"
                             + (f" ({wide_note.split(': ', 1)[-1]})" if wide_note else f" (Discogs {dgid})")
                             + ", never a Discogs pressing's (PRF-5)")
        if cls is None:
            cls = self._classical(album, files, rel, None)
        if not cls[0] and rel and tags_mb is not None and not ps.get("track_ars") and \
                classical.composer_first_form(rel):
            # CLS-2: MusicBrainz's "Composer; performers" credit, with nothing else to decide by:
            # the recordings' relationships say whether its first artist composed the works (the
            # lookup CLS-3 makes for a classical album: asked once, cached)
            cls = self._classical_probe(album, files, mbid, rel, det, ps)
        if cls[0] and rel and tags_mb is not None:
            # CLS-3: a classical album's MusicBrainz release with its recordings' and works'
            # relationships (whatever the profile's Credits setting) and its works' parents,
            # tagged again as CLS-4 writes it (an album that is not classical asks nothing more)
            full_rel, rel, ps = self._classical_release(mbid, full_rel, ps, album, best)
            # (the verdict on the release with its recordings' relationships: whether the album
            # is classical by its genres alone, for CLS-4's credited composer-performers)
            memo = self._classical_cache()
            key = (_files_key(files), "full:" + str(full_rel.get("id") or ""), str((det or {}).get("id") or ""))
            if key not in memo:
                memo[key] = classical.is_classical(self.profile, full_rel, det, album)
            if memo[key].genre_only:
                ps["classical_genre_only"] = True
            tags_mb = mb_tags.release_tags(rel, ps)
            tags_mb = self._twin_slots(album, rel, tags_mb, best, len(files), ps)
        # MED-19: which Discogs tracks are a vinyl record's in a CD box (never written: a marker)
        dg_vinyl = [bool(t.pop("~box_vinyl", None)) for t in dparts[1]] \
            if dparts and dparts[1] is not None else []
        # MED-22d: every Discogs track of the release, before your files' own are picked from them
        dg_all = list(dparts[1]) if dparts and dparts[1] is not None else None
        n = len(files)
        slots, missing = best.get("slots"), _missing_of(best)
        vtracks = best.get("version_tracks")
        box = best.get("box_disc")
        if box and not vtracks and not slots:
            # BOX-2: one disc of a set in a folder of its own (Allan Holdsworth - Against the
            # Clock, "Volume One Guitar" and "Volume Two Synthaxe" apart): that disc's tracks,
            # numbered as the set numbers them (disc 1 of 2), tag its files. The disc number is
            # the matched database's: the other database's tracks only where its discs are the
            # same in number (a DVD listed first on one of them numbers the CDs otherwise)
            box, src = int(box), best.get("source")
            mb_media = len([m for m in (rel or {}).get("media") or []])
            same = bool(rel and dparts and dparts[2] and mb_media == int(dparts[2]))
            if rel and (src == "mb" or same):
                whole = mb_tags.release_tags(rel, ps)
                keys = mb_tags.track_keys(rel)
                at = _box_medium(rel, box, src)
                tags_mb = [whole[i] for i, (p, _k) in enumerate(keys) if int(p) == at] \
                    if len(keys) == len(whole) else None
            elif rel:
                tags_mb = None
            if dparts and dparts[1] is not None:
                dparts = (dparts[0], [t for t in dparts[1] if str(t.get("discnumber")) == str(box)]
                          if (src == "discogs" or same) else None, dparts[2])
        if vtracks and rel:
            # versions of one disc in folders of their own: each file its own track of the
            # medium its version is (an SACD's layer, a DVD's or Blu-ray's mix: match_core.
            # version_view) - a DVD's or Blu-ray's tracks included, as audio files
            want = {int(p) for p, _k in vtracks}
            whole = mb_tags.release_tags(rel, ps, media=want)
            at = {(int(p), int(k)): i for i, (p, k) in enumerate(mb_tags.track_keys(rel, media=want))}
            try:
                tags_mb = [copy.deepcopy(whole[at[(int(p), int(k))]]) for p, k in vtracks]
            except (KeyError, IndexError):
                tags_mb = None
            # (Discogs lists a release's media apart from MusicBrainz: its tracks are not these)
            dparts = (dparts[0], None, dparts[2]) if dparts else None
            labels = album.get("version_labels") or {}
            if tags_mb and len(tags_mb) == n == len(album.get("tracks") or ()):
                for t, tr in zip(tags_mb, album["tracks"]):
                    if labels.get(tr.get("disc") or 1):
                        t["~version"] = [labels[tr.get("disc") or 1]]
        elif slots:
            # tracks missing from the folder: each file takes its own track of the release
            # (its number, the release's totals), the others are left out
            full = best.get("release_tracks") or 0
            if tags_mb and rel and len(tags_mb) == full:
                # MED-20: the release's download at its end, none of whose tracks are yours, is no
                # disc of your copy: not counted
                digital = _unheld_digital_media(rel, slots)
                if digital:
                    again = mb_tags.release_tags(rel, ps, uncounted=digital)
                    tags_mb = again if len(again) == full else tags_mb
            tags_mb = [tags_mb[k] for k in slots] if tags_mb and len(tags_mb) == full else None
            if dparts and dparts[1] is not None:
                # IDM-1: Discogs listing just your files' tracks where they are the release's first
                # ones (King Crimson - Islands: its 12 CD tracks, MusicBrainz's CD + DVD-Audio 49) -
                # its tracks are yours as they are, as when Discogs's pick leads (Engine._twin_slots):
                # never one merge after the first job and another after the next
                # (and every title agrees: Discogs leaving out one track of the middle is no fit)
                # (tags_mb: already your files' own tracks, in their order)
                lead = list(slots) == list(range(n)) and len(dparts[1]) == n and bool(tags_mb) and \
                    len(tags_mb) == n and all(mc.title_sim(_first_text(mt.get("title")), str(dt.get("title") or "")) >= 0.6
                                              for mt, dt in zip(tags_mb, dparts[1]))
                dparts = (dparts[0], [dparts[1][k] for k in slots] if len(dparts[1]) == full else
                          (dparts[1] if lead else None), dparts[2])
        cd_copy = ma.copy_source(album) in ("cd", "digital") or \
            (ma.copy_source(album) == "" and not (album.get("audio") or {}).get("hires"))
        # MED-21: the other way round, the record ripped and not the CD (M83 - Saturdays = Youth,
        # Discogs 1572883: 2 LPs and the CD of the album, your files a rip of the LPs)
        vinyl_copy = ma.copy_source(album) == "vinyl"
        if not slots and not vtracks and not box and (cd_copy or vinyl_copy):
            # MED-19: a CD box with a vinyl record of its own (Biffy Clyro - Only Revolutions, the
            # Limited Collectors Edition: CD, sampler CD, 12" LP, DVD; Kreator - Dying Alive: 3 CDs
            # and a 7"): your CDs were ripped, the record was not. The matcher compared the CDs
            # alone (match_core.score_candidate); the tags are theirs too. The record still counts
            # among the discs (an audio disc, MED-17)
            if tags_mb and rel and len(tags_mb) != n and cd_copy:
                cut = _without_box_vinyl(rel, ps)
                if cut is not None and len(cut) == n:
                    tags_mb = cut
            if tags_mb and rel and len(tags_mb) != n and cd_copy and not (album.get("audio") or {}).get("hires"):
                # MED-23: the box's DVD-Audio / Blu-ray Audio and its downloads after the last disc
                # are not in your CD rip (the matcher compared the CDs alone): each CD keeps its
                # medium position, the DVD-Audio still counted among the discs (an audio disc,
                # MED-17), the downloads not (MED-20)
                cut = _without_box_extra(rel, ps)
                if cut is not None and len(cut) == n:
                    tags_mb = cut
            if dparts and dparts[1] is not None and len(dparts[1]) != n and any(dg_vinyl) \
                    and len(dg_vinyl) == len(dparts[1]):
                kept = [t for t, v in zip(dparts[1], dg_vinyl) if v == vinyl_copy]
                if len(kept) == n:
                    # (each CD numbered on its own, the record's sides no longer before it; a
                    # record's tracks likewise, the CD no longer after them)
                    count = {}
                    for t in kept:
                        count[t.get("discnumber")] = count.get(t.get("discnumber"), 0) + 1
                    seen = {}
                    for t in kept:
                        d = t.get("discnumber")
                        seen[d] = seen.get(d, 0) + 1
                        t["tracknumber"], t["totaltracks"] = str(seen[d]), str(count[d])
                    dparts = (dparts[0], kept, dparts[2])
        if (tags_mb and not slots and len(tags_mb) != n and rel and _has_htoa(album)
                and any(m.get("pregap") for m in rel.get("media") or ())):
            # a rip with the hidden track before track 1 as a file numbered 0: the release's
            # pregap track is that file's (match_core.with_pregap matched it)
            with_gap = mb_tags.release_tags(rel, ps, pregap=True)
            tags_mb = with_gap if len(with_gap) == n else tags_mb
        tags_mb = tags_mb if tags_mb and len(tags_mb) == n else None
        if tags_mb and rel and mbid and self.use_mb:
            # MED-22c: a copy of a disc's SACD layers (beside its CD layer's copy) numbered by the
            # physical disc and filed in a folder of that layer's own
            tags_mb = _layer_copy(full_rel, tags_mb, vtracks)
            tags_mb = _area_copy(full_rel, tags_mb, vtracks, album)
            # MED-22d: the layers of one hybrid SACD are one physical disc: each layer's copy of a
            # track takes the CD layer's track's values (its Discogs track too), only its own
            # layer's fields (media, track ID, its own mix's recording and ISRC) kept
            tags_mb, dg_one = _one_disc_tracks(full_rel, tags_mb, ps, dg_all)
            if dg_one is not None and dparts:
                dparts = (dparts[0], dg_one, dparts[2])
        if dparts and (dparts[1] is None or len(dparts[1]) != n):
            dparts = None if not tags_mb else (dparts[0], None, dparts[2])
        if tags_mb and dparts and es["merge_mode"] == "mb_only":
            dparts = None
        layout_note = ""
        if tags_mb and dparts and dparts[1] is not None and not vtracks:
            # TRK-4: the two databases split the same tracks into discs otherwise
            tags_mb, dg_tracks, layout_note = settle_disc_layout(tags_mb, dparts[1], album.get("tracks") or [])
            dparts = (dparts[0], dg_tracks, dparts[2])
        if not tags_mb and dparts and dparts[1] is not None:
            tags_dg = discogs_only_tags(*dparts[:2])
        if not tags_mb and not tags_dg:
            if mb_down is not None:
                raise mb_down                     # (Discogs could not tag it either: tried again later)
            raise RuntimeError("the matched release's tracks could not be read")
        order = ["musicbrainz"] + (["discogs"] if dparts else []) if tags_mb else ["discogs"]
        targets, prov = [], {}
        for i in range(n):
            dg_i = None
            if tags_mb:
                merged = {k: v for k, v in tags_mb[i].items() if not k.startswith("~") and v}
                where = dict.fromkeys(merged, "musicbrainz")
                if dparts:
                    album_f, tracks_f, dcount = dparts
                    track_i = tracks_f[i] if tracks_f else None
                    album_i = with_track_credits(album_f, track_i)     # CRD-1: its own credits
                    dg_i = _as_tags({**album_i, **(track_i or {})})
                    merged = enrich(merged, album_f, track_i, es, dcount, self.dm)   # (it adds them)
                    if cls[0] and any(tags_mb[i].get(k) for k in classical.CE_FIELDS):
                        # CLS-4: Discogs's work (an index entry's title) only where MusicBrainz's
                        # works give none: MusicBrainz's work fields as a set, never mixed with
                        # Discogs's - unless your field sources name Discogs for the field
                        for k in classical.CE_FIELDS:
                            if "discogs" in (self.profile["field_sources"] or {}).get(k, ()):
                                continue
                            if tags_mb[i].get(k):
                                merged[k] = tags_mb[i][k]
                            else:
                                merged.pop(k, None)
                    where = {k: ("discogs" if dg_i.get(k) == v else "musicbrainz") for k, v in merged.items()}
            else:
                dg_i = tags_dg[i]
                merged = {k: v for k, v in dg_i.items() if not k.startswith("~") and v}
                where = dict.fromkeys(merged, "discogs")
            src = {"musicbrainz": tags_mb[i] if tags_mb else {}, "discogs": dg_i or {}}
            for fld, prefs in self.profile["field_sources"].items():   # a profile's explicit choice
                for name in prefs:
                    v = src.get(name, {}).get(fld)
                    if v:
                        merged[fld], where[fld] = v, name
                        break
            merged, where = sorts_follow_names(merged, where, src)
            if tags_mb and dg_i:
                _rip_dated(merged, where, dg_i, album.get("rip_log_year"), self.profile["field_sources"] or {},
                           mb=tags_mb[i])
            if pool_dates and "originaldate" not in (self.profile["field_sources"] or {}):
                # DAT-6: the album's original date as precisely as it is known - a year alone (the
                # Discogs master's) is the earliest full date of that year among the album's pooled
                # releases (Hollow Coves - Nothing To Lose: 2024-03-01, never "2024"); MusicBrainz's
                # full date stays as it is (DAT-5)
                full = _pool_full_date(merged.get("originaldate"), pool_dates)
                if full:
                    merged["originaldate"], where["originaldate"] = [full], "discogs"
            mb_media = (tags_mb[i].get("media") or [""])[0] if tags_mb else ""
            if tags_mb and tags_mb[i].get("~layer") and mb_tags._layer_kind(mb_media)[1] not in ("", "cd") \
                    and "media" not in (self.profile["field_sources"] or {}):
                # MED-22: an SACD layer's copy is written its own layer's media ("Hybrid SACD (SACD
                # layer, 2 channels)"), never the release's format the Discogs plugin writes for the
                # disc ("SACD, Hybrid, Multichannel, Album" on the stereo layer: Kodo - One Earth Tour
                # Special). MED-22d: the CD layer's copy keeps its media as before (the edition reads
                # SACD from the Discogs format: its folder stays "[2015 SACD]")
                merged["media"], where["media"] = tags_mb[i]["media"], "musicbrainz"
            merged = latin_titles(merged, self.profile.picard_tags())
            # HF-5: a partial album's missing tracks are no tag of their own (no TAGMENDER_MISSING):
            # "incomplete" is told in the proposal's notes (the plan's and the job report's) only
            if not self.profile["mark_resolved"]:
                merged.pop("tagmender", None)
            hidden = {k: v for k, v in (tags_mb[i] if tags_mb else {}).items() if k.startswith("~")}
            hidden.update(compilations.discogs_hints(det if dparts else None))   # (Various / Compilation on Discogs)
            if tags_mb and rel and rel.get("artist-credit"):
                # NAM-8: the credit as one text, its joins ("featuring", "&") kept for album_artist
                # when the plugin writes the credit one value per artist
                hidden["~albumartist_credit"] = [mb_tags.credit_info(rel["artist-credit"], ps)["name"]]
            if dparts and det:                     # (the credited Discogs artists: album_artist asks a
                dg_ids = [str(a["id"]) for a in det.get("artists") or []   # band's members by them)
                          if isinstance(a, dict) and a.get("id")]
                if dg_ids:
                    hidden["~discogs_albumartist_id"] = dg_ids
                hidden.update(self._discogs_joint_names(det))
            if cls[0]:
                hidden["~classical"] = ["1"]      # CLS-2: for album_artist, levels and the naming script
            remove = list(hidden.pop("~remove", []))
            if remove:
                merged["~remove"] = list(dict.fromkeys(remove))
            # Picard's hidden variables (%_multiartist%, %_releasecomment% ...): for the tagger
            # scripts and the file naming script only - never written (every "~" field is
            # skipped). The tagger scripts run in the plan, on each file's own tags with these
            # (as Picard's Track.update_file_metadata)
            for k, v in hidden.items():
                if k not in merged and v not in (None, "", []):
                    merged[k] = v
            targets.append({k: (v if isinstance(v, list) else [v]) for k, v in merged.items()})
            prov.update(where)
        if album_wide and mbid and tags_mb and not mb_original and self._preferred() == "discogs":
            # MBW-2: an unproven album, Discogs preferred, whose tags are from MusicBrainz release MBID
            # is written with MBID's release ID when MBID is its group's original in what your copy
            # was made from (ORG-1's choice, in the group's listing mb_search read: no request more)
            # - one release's tags and ID, never two; any other release, or the listing not read
            # (MusicBrainz busy), no release ID, as before. The album stays marked unproven
            # (Partial). With recording IDs and no release ID, Picard loads every file as a
            # standalone recording, and saving it there writes "[standalone recordings]" as its
            # album (user, 2026-12-05: moe. - This is Not, We Are)
            group = next((str(x) for t in targets for x in t.get("musicbrainz_releasegroupid") or () if x), "")
            original = ""
            if group:
                try:
                    listing = self.http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={group}"
                                                 "&inc=media+labels&limit=100&fmt=json", "mb") or {}
                    original = mc.original_in_listing(listing, _copy_made_from(album), len(files))
                except Exception as exc:
                    self.log.info("the MusicBrainz original of group %s: %s", group, exc)
            if original and original == mbid:
                for t in targets:
                    t["~mbw_original"] = [original]
        if mb_original and tags_mb:
            # ORG-1: the release group's original - this release, once moved to it - is written as
            # the album's release (_album_only), and the credits of the group's other releases join
            for k in self._album_original_mb(mb_original, mbid, ps, targets):
                prov.setdefault(k, "musicbrainz")
            medium = _MEDIA_OF_KIND.get(_copy_made_from(album))
            for t in targets:
                if t.get("~mb_original") and medium:
                    t["~copy_media"] = [medium]
            if mb_original.get("id") == mbid:
                wide_note = "; ".join(x for x in (wide_note, f"MusicBrainz: tagged from the album's original "
                                                  f"release in what your copy was made from, {mbid}") if x)

        shown = ""                 # (None: unsure, the release group could not be read)
        if versions and (self.profile.get("keep_versions", True) or getattr(self, "_splitting", False)):
            shown = keep_version(self.http, targets, album, files, rel if tags_mb else None,
                                 det if dparts else None, **version_choices(self.profile))
        if versions and shown == "":
            # (an earlier run's version, once this match keeps none: the title is plain again)
            for t in targets:
                t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + ["albumversion", "releasecomment"]))
        provider = "musicbrainz" if order[0] == "musicbrainz" else "discogs"
        # the missing tracks are information, not a block
        codes = ["incomplete_album"] if missing else []
        if version_subtitles(targets, files):           # MIX-1
            prov.setdefault("discsubtitle", "tagmender")
        prop = planmod.Proposal(
            **base, targets=targets, status="identified", reason_codes=codes, provider=provider + (
                "+discogs" if len(order) == 2 and order[1] == "discogs" else
                "+musicbrainz" if len(order) == 2 else ""),
            release_id=mbid if provider == "musicbrainz" else dgid,
            # (PRF-7: the Discogs half of the pick rejected - the release written is MusicBrainz's)
            url=f"https://musicbrainz.org/release/{mbid}" if wide_only and best.get("source") == "discogs"
            else best.get("url", ""),
            confidence=float(best.get("confidence") or 0), margin=out.get("margin"),
            why=list(out.get("why") or []), evidence=evidence_of(out, best),
            provenance=prov, release=self._release(best), tier="exact",
            all_lengths=bool(best.get("all_lengths")), lengths_missing=bool(best.get("lengths_missing")),
            twin_lengths=bool(best.get("twin_lengths")),
            most_lengths=bool(best.get("most_lengths")), toc_proven=bool(best.get("toc_proven")),
            own_number=bool(best.get("own_number")), guessed_pick=bool(best.get("guessed_pick")),
            number_proven=bool(best.get("number_proven")), names_proven=list(best.get("names_proven") or ()),
            album_proven=bool(best.get("album_proven")))
        if cls[0]:
            prop.why = list(prop.why or []) + [classical.why_line(cls[1])]
        if wide_note:
            prop.why = list(prop.why or []) + [wide_note if wide_only else f"{wide_note} (ORG-1)"]
        # REP-2: whose credits were read whole and placed track by track - MusicBrainz's with the
        # release's and the tracks' relationships both asked for (Credits "Both"), Discogs's with
        # its tracks lined up with yours (CRD-1) and the release listing its credits; what the
        # profile drops (Discogs performers off, protected tags) is named so a plan leaves it
        prop.credits_read = credits_read(tags_mb, ps, dparts, det if dparts else None, es)
        # DSC-12 / MED-17: the release's video discs (MusicBrainz's medium positions) - never a
        # disc "missing" from an audio rip (Gojira - The Flesh Alive: the Blu-ray before the CD)
        whole_rel = locals().get("full_rel") or rel if tags_mb else None
        prop.video_discs = sorted({int(m.get("position") or k) for k, m in enumerate((whole_rel or {}).get("media") or [], 1)
                                   if str(m.get("format") or "").casefold() in mb_tags.VIDEO_FORMATS})
        # what each database was sure of (follow_source: only a sure pick of another release
        # says your files' own ID of it is not this pressing's)
        prop.sure_picks = dict(out.get("sure_picks") or {})
        if layout_note:
            prop.notes = list(getattr(prop, "notes", None) or []) + [layout_note]
            if "one run" in layout_note:
                # TRK-4b: the disc numbers an earlier TagMender job added beside one run ("disc 2"
                # with "track 4 of 6") are taken back - at any score: TagMender corrects its own
                # write (REP-1's history: written by its job, unchanged since); never yours
                back = _own_disc_writes(prop.files)
                if back:
                    prop.restore = {**(getattr(prop, "restore", None) or {}), **back}
        if missing:
            # HF-5: the gaps go to the album's notes (plan, job report: report._gaps reads this
            # wording), never into the files
            prop.notes = list(getattr(prop, "notes", None) or []) + [
                f"tracks {missing} of the release are not in this folder: each file is tagged as its own "
                "track, with the release's totals"]
        if mb_down is not None:
            words = (f"MusicBrainz did not answer ({mb_down.kind.replace('_', ' ')}): tagged from Discogs alone; "
                     "its MusicBrainz IDs are added when the album is processed again")
            prop.why = list(prop.why or []) + [words]
            prop.notes = list(getattr(prop, "notes", None) or []) + [words]
            prop.provider_errors = dict(prop.provider_errors or {}, musicbrainz=mb_down.kind)
        # (the release's track lengths: which files of a folder holding two versions are its own)
        prop.release_secs = release_secs(rel if tags_mb else None, det if dparts else None)
        return prop

    def _classical(self, album, files, rel, det) -> tuple:
        """CLS-2: classical.is_classical of this album, asked once per album and release."""
        memo = self._classical_cache()
        key = (_files_key(files), (rel or {}).get("id") or "", str((det or {}).get("id") or ""))
        if key not in memo:
            memo[key] = classical.is_classical(self.profile, rel, det, album)
        return memo[key]

    def _classical_probe(self, album, files, mbid, rel, det, ps) -> tuple:
        """CLS-2: is_classical again with the release's recordings' and works' relationships."""
        memo = self._classical_cache()
        key = (_files_key(files), "probe:" + str(mbid), str((det or {}).get("id") or ""))
        if key not in memo:
            # (MusicBrainz unreachable: raised - the album is tried again later, never planned
            # as not classical for an answer not had; nothing remembered)
            got = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{mbid}"
                                     f"?inc={mb_tags.inc_for(dict(ps, track_ars=True))}&fmt=json", "mb")
            memo[key] = classical.is_classical(self.profile, got, det, album) \
                if isinstance(got, dict) and got.get("media") else self._classical(album, files, rel, det)
        return memo[key]

    CLASSICAL_MEMO_MAX = 512

    def _classical_cache(self) -> dict:
        """CLS-2's answers this planning run (Engine.plan clears it; bounded for a watcher)."""
        memo = self.__dict__.setdefault("_classical_memo", {})
        if len(memo) > self.CLASSICAL_MEMO_MAX:
            memo.clear()
        return memo

    def _classical_release(self, mbid, full_rel, ps, album, best):
        """CLS-3: (whole release, release as tagged, settings) of a classical album: the release
        looked up with the recordings' and works' relationships when the profile's Credits
        setting left them out (the lookup a profile with them on makes: one cache entry), and
        the parent works of its works (classical.work_lookups); the settings write CLS-4's
        fields (classical=True). MusicBrainz unreachable: raised, the album tried again later."""
        asked_before = bool(ps.get("track_ars"))
        ps = dict(ps, track_ars=True, classical=True)
        rel = full_rel
        if not asked_before:
            got = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{mbid}?inc={mb_tags.inc_for(ps)}"
                                     "&fmt=json", "mb")
            rel = got if isinstance(got, dict) and got.get("media") else full_rel
        works, asked, capped = classical.work_lookups(self.http, rel, self.log)
        self.log.info("classical: %s - %d parent work(s) read in %d lookup(s)", mbid, len(works), asked)
        ps["~works"] = works
        if capped:
            # (more parent works than one album may ask for: no album holds work fields some of
            # its tracks would have from a parent read and others from one not read)
            ps["~works_capped"] = True
        full = rel
        if not best.get("version_tracks"):
            rel = mb_tags.one_layer(rel, _layer_prefer(album, rel, best.get("box_disc")))
        return full, rel, ps

    def _discogs_album_pool(self, det, out, album, n, prefer="", dates=None):
        """ORG-1 / ORG-2, the one code path of every unproven album (album only, by whichever route,
        and Partial): (album-wide fields shaped, the base release, its master, the releases pooled).
        The base: PREFER (MusicBrainz preferred: the Discogs release MusicBrainz's original links)
        when of DET's master; else, when your copy narrows the pressing to several that all carry
        its code and DET is one of them (ORG-2), the earliest of those; else the album's original
        in what your copy was made from (match_core.original_discogs_release); else DET. The pool:
        the base, DET and every other release of the master the matcher scored whose tracks fit
        your files, its artist yours (out["discogs_scored"]) - each but the base without its
        edition credits; genres and styles the master's (discogs_mapping.pool_album_wide). None
        when DET has no master (FBK-7: its album's only release - nothing to pool). DATES (a list):
        the pooled releases' own release dates appended (DAT-6: _pool_full_date)."""
        dm, http, es = self.dm, self.http, self.profile.enrichment()
        mid = det.get("master_id")
        if not mid:
            return None

        def details(rid):
            if str(rid) == str(det.get("id")):
                return det
            try:
                return http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            except Exception:
                return None

        others_used = []                 # CRD-2: the pooled releases but the base, without edition credits
        base_titles = []

        def fields_of(release, other=False):
            release = discogs_without_repeats(release, dm)
            fields = dm.extract_discogs_fields(release)
            if other and hasattr(dm, "pooled_track_credits"):
                # CRD-2: a credit this release scopes to tracks none of which is the base's is
                # album-wide (the plugin's album_releases); the others go on their tracks
                # (_album_wide_discogs)
                dm.add_credit_names(fields, dm.pooled_track_credits(base_titles, [release])[1])
                others_used.append(release)
            return dm.album_wide_only(fields)
        master = http.get_json(f"https://api.discogs.com/masters/{mid}", "discogs") or {}
        scored = list((out or {}).get("discogs_scored") or ())
        base = details(prefer) if prefer else None
        tied = [str(x["id"]) for x in scored if x.get("carries") and x.get("tracks_ok")]
        if len(tied) >= 2 and str(det.get("id")) in tied:
            # ORG-2: your copy narrows it to the pressings carrying its code: the earliest of them
            base = mc.earliest_tied_release(tied, n, master.get("main_release"), details) or det
        if not base or base.get("master_id") != mid:
            base = mc.original_discogs_release(http, master, _copy_made_from(album), n, details) if master else None
        base = base if base and base.get("master_id") == mid else det
        if hasattr(dm, "audio_track_entries"):
            base_titles = [t.get("title") for t in dm.audio_track_entries(discogs_without_repeats(base, dm))]
        others = [x for x in scored if str(x.get("id")) != str(det.get("id"))
                  and x.get("tracks_ok") and (x.get("artist_sim") is None or x["artist_sim"] >= ORG_MIN_ARTIST)]
        others.sort(key=lambda x: -(x.get("confidence") or 0))
        seen, pooled = set(), []
        for d in [base, det] + [details(x.get("id")) for x in others]:
            if d and d.get("master_id") == mid and d.get("id") not in seen and len(pooled) < mc.POOL_LOOKUPS:
                seen.add(d.get("id"))
                # (edition credits - remastering, mastering, lacquer cut - of the base only)
                pooled.append(fields_of(d) if d is base else fields_of(dm.without_edition_credits(d), True))
                if dates is not None:
                    dates.append(str(d.get("released") or ""))
        if len(pooled) < mc.POOL_LOOKUPS and master:
            # ORG-3: the master's other versions too, not only those a search happened to score
            try:
                versions = (http.get_json(f"https://api.discogs.com/masters/{mid}/versions?per_page=100",
                                          "discogs") or {}).get("versions") or []
            except Exception:
                versions = []
            for rid in mc.pool_versions(versions, seen, master.get("main_release")):
                if len(pooled) >= mc.POOL_LOOKUPS:
                    break
                d = details(rid)
                seen.add(rid)
                # ORG-4: the same album - most tracks shared by title - not only as many tracks
                fits = dm.pool_fits(base_titles, d) if hasattr(dm, "pool_fits") and base_titles \
                    else (not n or mc.discogs_audio_tracks(d) == n)
                if d and d.get("master_id") == mid and fits:
                    pooled.append(fields_of(dm.without_edition_credits(d), True))
                    if dates is not None:
                        dates.append(str(d.get("released") or ""))
        wide = dm.album_wide_only(shape_fields(dm.pool_album_wide([fields_of(base)] + pooled, master), es, dm))
        return wide, base, master, len(pooled), others_used

    def _album_wide_discogs(self, det, dparts, out, album, n, es, classical_on, prefer="", whole_works=False,
                            plain=True, dates=None):
        """ORG-1 (decided 2026-12-02 by the user): an album whose pressing is not proven is tagged
        from its base release (_discogs_album_pool): its album-wide tags pooled from all the
        album's releases, its tracks' own fields - titles, track artists, the credits naming
        tracks - the base's, by position (the base has as many tracks as your files), the
        numbering and media your pick's (what the tied pressings agree on: _album_only).
        Returns (DPARTS so, a note)."""
        dm, http = self.dm, self.http
        got = self._discogs_album_pool(det, out, album, n, prefer, dates)
        if got is None:
            return dparts, ""
        wide, base, master, count, others_used = got
        if classical_on:
            wide = classical_mod.discogs_roles(wide)                 # CLS-4: as discogs_parts
        tracks = dparts[1]
        own_base = str(base.get("id")) == str(det.get("id"))    # (the tracks are the base's)
        if str(base.get("id")) != str(det.get("id")):
            own = None
            if plain and tracks is not None and len(tracks) == n:
                bparts = discogs_parts(base, dm, http, es, whole_works=whole_works, classical=classical_on)
                if bparts and bparts[1] is not None and len(bparts[1]) == n:
                    own = []
                    for b, t in zip(bparts[1], tracks):
                        b = dict(b)
                        for k in _PICK_TRACK_KEYS:
                            if k in t:
                                b[k] = t[k]
                            else:
                                b.pop(k, None)
                        own.append(b)
                    own_base = True
            if own is None:
                # (the base's tracks do not line up: the pick's, without its own edition credits)
                again = discogs_parts(dm.without_edition_credits(det), dm, http, es, whole_works=whole_works,
                                      classical=classical_on)
                if again and (again[1] is None) == (tracks is None) and \
                        (again[1] is None or len(again[1]) == len(tracks)):
                    own = again[1]
            tracks = own if own is not None else tracks
        album_f = {k: v for k, v in dparts[0].items() if not dm.is_album_wide(k) or k in ("originaldate", "originalyear")}
        for k, v in wide.items():
            if k in ("originaldate", "originalyear") and album_f.get(k) and \
                    str(album_f[k])[:4] <= str(v)[:4]:
                continue                             # (the master's original year, unless a release is earlier)
            album_f[k] = v
        if tracks is not None and hasattr(dm, "pooled_track_credits"):
            tracks = _with_pooled_credits(tracks, others_used, base, det, own_base, dm, es, classical_on, album_f)
        if album_f.get("barcode"):
            album_f["barcode"] = barcode_digits(album_f["barcode"])
        note = (f"pressing not proven: the album's tags from {count} Discogs release(s) of master {det.get('master_id')}, "
                f"its base Discogs {base.get('id')}")
        return (album_f, tracks, dparts[2]), note

    def _from_mb_original(self, out, album, files, base, mo):
        """ORG-1, MusicBrainz preferred: the album tagged from the release group's original MO
        (match_core.original_mb_release) as from a release you chose - its tags whole, its pressing's
        dropped by _album_only. None when it cannot be read or its tracks do not line up with your
        files (by position: each titled file's title, else its length, agreeing)."""
        best = dict(out["best"])
        for k in ("slots", "version_tracks", "box_disc", "release_tracks", "tracks_of", "whole_works", "missing"):
            best.pop(k, None)
        best["mb_id"] = mo["id"]
        if best.get("source") == "mb":
            best["id"] = mo["id"]
        if mo.get("discogs"):
            best["discogs_id"] = mo["discogs"]
        best["_org_original"] = mo
        try:
            p = self._identified(dict(out, best=best), album, files, base, versions=False, album_wide=True)
        except Exception as exc:
            self.log.info("the MusicBrainz original %s not used: %s", mo["id"], exc)
            return None
        secs = [x[1] for x in getattr(p, "release_secs", None) or []]
        for i, tr in enumerate(album.get("tracks") or ()):
            if i >= len(p.targets):
                return None
            mine, theirs = str(tr.get("title") or ""), _first_text(p.targets[i].get("title"))
            if mine and theirs and mc.title_sim(mine, theirs) >= 0.6:
                continue
            if i < len(secs) and secs[i] and tr.get("secs") and abs(float(secs[i]) - float(tr["secs"])) <= 5:
                continue
            if not mine and not (i < len(secs) and secs[i]):
                continue                             # (nothing to compare: as the matcher's own map)
            self.log.info("the MusicBrainz original %s does not line up with the files at track %d", mo["id"], i + 1)
            return None
        return p

    def _album_original_mb(self, mo, mbid, ps, targets) -> set:
        """ORG-1, MusicBrainz preferred: the release-level artist relationships of the release
        group's other releases (MO's pool; the original's own too when the tags are not its)
        added to each target, mapped as a release's own (mb_tags.relations); and, when the tags
        are the original's (MBID), each target marked ~mb_original (_album_only writes the release
        whole but its pressing's tags). Returns the fields added."""
        pool = list(mo.get("pool") or ())
        orig = mo.get("id") or ""
        if orig and orig != mbid:
            try:
                own = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{orig}?inc=artist-rels&fmt=json",
                                         "mb") or {}
                rels = [x for x in own.get("relations") or () if x.get("target-type") == "artist"]
                if rels:
                    pool.insert(0, rels)
            except Exception as exc:
                self.log.info("the MusicBrainz original %s's credits not read: %s", orig, exc)
        added = {}
        for rels in pool:
            one = {}
            try:
                mb_tags.relations(list(rels), one, ps, per_medium={}, entity="release")
            except Exception:
                continue
            for k, values in one.items():
                if k.startswith("~"):
                    continue
                for v in values:
                    if v not in added.setdefault(k, []):
                        added[k].append(v)
        for t in targets:
            if orig and orig == mbid:
                t["~mb_original"] = [orig]
            for k, values in added.items():
                have = list(t.get(k) or [])
                t[k] = have + [v for v in values if v not in have]
        return set(added)

    def _album_only(self, p, info, src=None, pooled=False):
        """An identified album whose pressing is unknown: no release IDs, catalogue number or
        barcode; label, country, media and date only when every tied pressing agrees. SRC (the
        matcher's result, the album): P was built as an exact pick - its tags are built again as
        an unproven album's (ORG-1: _identified's album_wide, the one path of every route); POOLED:
        they were built so already."""
        import levels
        if src and not pooled and src[0] and src[0].get("best") and src[1]:
            try:
                base = dict(source_dir=p.source_dir, files=p.files, provider_errors=p.provider_errors)
                q = self._identified(src[0], src[1], list(p.files), base, versions=False, album_wide=True)
                p.targets, p.provenance = q.targets, q.provenance
                p.credits_read = q.credits_read
                if getattr(q, "release_secs", None) is not None:
                    p.release_secs = q.release_secs
                p.why = list(p.why or []) + [w for w in q.why or () if w.endswith("(ORG-1)")]
            except Exception as exc:
                self.log.info("album-wide tags of %s: %s", p.source_dir, exc)
        tied = info.get("tied") or []
        years = {t.get("year") for t in tied}
        # PRF-1 (D): your copy's own barcode is written whatever pressing is proven (the plugin's
        # copy_barcode)
        barcode = info.get("copy_barcode") or ((src or (None,))[0] or {}).get("copy_barcode") or ""
        same_recordings = self._tied_recordings_agree(tied, p.targets)
        targets = []
        for t in p.targets:
            if t.get("~mb_original"):
                # ORG-1, MusicBrainz preferred: tagged from the release group's original in what your
                # copy was made from - that release whole (its IDs, titles, numbering), never its
                # pressing's tags; its media your copy's own; its date the album's first release
                t = {k: v for k, v in t.items() if k not in _ORIGINAL_PRESSING and
                     (k in ALBUM_ONLY_HIDDEN if k.startswith("~") else (levels.album_field(k) or k in levels.ORIGINAL_FIELDS))}
                t.pop("media", None)
                if t.get("~copy_media"):
                    t["media"] = list(t["~copy_media"])
                first = t.get("originaldate") or t.get("originalyear")
                if first:
                    t["date"] = list(first) if isinstance(first, list) else [first]
                else:
                    t.pop("date", None)
                t["musicbrainz_albumid"] = list(t["~mb_original"])
                targets.append(_with_copy_barcode(t, barcode))
                continue
            mbw = t.get("~mbw_original")
            t = mc.album_only_tags(t, tied, same_recordings, other_kind=bool(info.get("other_kind")),
                                   code_tie=bool(info.get("code_tie")),
                                   media_held=bool(info.get("media")))               # (MED-2)
            if mbw:
                t["musicbrainz_albumid"] = list(mbw)          # (MBW-2: the original's, Picard's album)
            # the year every tied pressing shares, else the album's first release: never the
            # day of one pressing
            # (and not the year of a pressing your scans contradict)
            if info.get("edition"):
                # EDN-2: your copy names another label's edition: neither the pick's label nor
                # its country is yours
                t.pop("label", None)
                t.pop("releasecountry", None)
            if info.get("edition") or info.get("doubt") or info.get("media"):
                # (an "original" date that is only the other pressing's own - a Discogs release
                # without a master - is no date of yours either; MED-2: nor the one pressing's
                # your audio is not)
                first = t.get("originaldate") or t.get("originalyear")
                first = (first[0] if isinstance(first, list) and first else first) or ""
                pick_year = info.get("pick_year") or (
                    next(iter(years)) if info.get("media") and len(years) == 1 else None)
                if pick_year and str(first)[:4] == str(pick_year):
                    for k in ("originaldate", "originalyear"):
                        t.pop(k, None)
            album_wide_shared = []
            if info.get("unproven") and not info.get("code_tie"):
                # PRF-1: nothing of your copy proves a pressing: none of theirs is yours - no
                # country, the album's first release for the date. (PRF-4: your copy's code on each
                # tied pressing - what they all share is kept.) MED-26: the media is your copy's own
                # (a rip log, disc TOC, whole CD sectors, a vinyl rip, a download's shop tags), as
                # the plugin writes it - never the pressings' own (an MP3 download's "Digital Media"
                # on your FLAC files); LBL-3: the label stays when every release of the album has it
                # (its Discogs master's versions)
                t.pop("releasecountry", None)
                own_medium = _MEDIA_OF_KIND.get(info.get("source") or "")
                if own_medium:
                    t["media"] = [own_medium]
                    album_wide_shared.append("media")
                else:
                    t.pop("media", None)
                label = self._album_label(t.get("discogs_master_id"))
                if label:
                    t["label"] = [label]
                    album_wide_shared.append("label")
                else:
                    t.pop("label", None)
            if len(years) == 1 and None not in years and "" not in years and not info.get("scans") \
                    and not info.get("edition") and not info.get("doubt") and not info.get("media") \
                    and (not info.get("unproven") or info.get("code_tie")):
                t["date"] = [str(next(iter(years)))]
            else:
                first = t.get("originaldate") or t.get("originalyear")
                if first:
                    t["date"] = list(first) if isinstance(first, list) else [first]
                else:
                    t.pop("date", None)
            # only fields of the album, as a Partial album's (levels.album_field): the Discogs
            # plugin writes an open-ended set of one pressing's fields (discogs_identifier_*,
            # discogs_status, discogs_date_added ...), and the release's status and script are
            # its own. (Picard's hidden variables of the one pressing - its comment, catalogue
            # number ... - are no album-only facts: only those of the album's tracks stay.)
            # (PRF-4: a tie on your copy's code keeps what its pressings all share; every unproven
            # album is marked DISCOGS_PRESSING=unproven beside TAGMENDER=Partial, as the plugin marks it)
            shared = [k for k in levels.SHARED_PRESSING_FIELDS if t.get(k)] if info.get("code_tie") else []
            shared += [k for k in album_wide_shared if k not in shared]
            if shared:
                t["~shared_pressing"] = shared
            if info.get("unproven"):
                t["discogs_pressing"] = ["unproven"]
            targets.append(_with_copy_barcode({k: v for k, v in t.items()
                                               if (k in ALBUM_ONLY_HIDDEN if k.startswith("~")
                                                   else levels.album_field(k) or k in shared
                                                   or (mbw and k == "musicbrainz_albumid"))},
                                              barcode))
        isrc_note = []
        p.targets = _drop_isrcs(targets, p.source_dir, isrc_note)
        p.release_id, p.url, p.tier = "", "", "album_only"
        p.no_lengths_tie = bool(info.get("no_lengths"))
        kept = {k for t in p.targets for k in t}
        p.provenance = {k: v for k, v in p.provenance.items() if k in kept}
        doubt = (info["doubt"] if info.get("doubt")
                 else "your scans name another pressing" if info.get("scans")
                 else info["edition"] if info.get("edition")
                 # (MED-2: your audio is none of the pressings listed - a hi-res download of an
                 # album listed only on CD and vinyl)
                 else f"{info['media']}, and no pressing listed is of your audio's kind" if info.get("media") and len(tied) == 1
                 else "nothing of your copy proves the pressing (PRF-1)" if info.get("unproven")
                 else f"{len(tied)} pressings fit equally")
        p.why = list(p.why) + [f"pressing unknown ({doubt}): album tags only; "
                               "release IDs, catalogue number, barcode and every field of one pressing left empty"] \
            + isrc_note
        if any(t.get("~mbw_original") for t in p.targets):
            p.why.append("MusicBrainz release ID: the album's original in your copy's format, not your pressing "
                         "(so Picard loads it as an album, not standalone recordings: MBW-2)")
        return p

    def _own_guess_withdrawn(self, p, out, album=None):
        """TAG-1: TagMender's own earlier pick lost its standing - the clue that decided it is no
        longer found on your copy (match_core._still_decides) - and what was chosen in its place is
        itself a guess (the country order, the original date): album only, as far as the
        evidence goes, with what TagMender's job wrote of that pressing taken back. None when
        that is not so (a fresh album keeps TIE-1; a pick your copy proves stays exact)."""
        why = str((out or {}).get("own_disproved") or "") or self._withdrawn_before(p.files)
        best = (out or {}).get("best") or {}
        # (a guess: the pressing chosen by the country order or the original date - within one
        # database, guessed_pick; between the two databases' sure picks, combine's TIE-1 notes)
        guess = best.get("guessed_pick") or any(re.search(r"by your (?:preferred )?country order|original pressing",
                                                          str(e)) for e in list(p.evidence or ()) + list(best.get("notes") or ()))
        if not why or p.status != "identified" or planmod.tier_of(p) != "exact" or not guess:
            return None
        view = (out or {}).get("release_ids") or {}
        clue = re.sub(r"\s*\(not on [^)]*\)\s*$", "", why[len("pressing chosen by "):]) \
            if why.startswith("pressing chosen by ") else why
        doubt = (f"TagMender chose this album's pressing earlier by {clue}, which your copy no longer shows, "
                 "and nothing of your copy decides between the pressings now (TAG-1)")
        pick = view.get("pick") or {}
        pick_info = {k: pick.get(k) for k in ("source", "id", "label", "country", "formats", "year", "layout")}
        own = [x for f, ids in (view.get("held") or {}).items() for x in
               ((view.get("cands") or {}).get(f) or {}).values() if ma.norm_release_id(f, x.get("id")) in ids]
        tied = [pick_info] + [{k: x.get(k) for k in pick_info} for x in own]
        p = self._album_only(p, {"tied": tied, "doubt": doubt, "pick_year": pick.get("year")}, (out, album))
        # (the pick is a guess: none of its values is proven, so none keeps a value TagMender wrote
        # of the pressing it withdraws - only the album's original date stays)
        first = {str(v)[:4] for t in p.targets for k in ("originaldate", "originalyear") for v in t.get(k) or ()}
        p.restore = self._withdraw_own(p.files, out, first=first, errors=p.provider_errors)
        p.notes = list(getattr(p, "notes", None) or []) + [
            doubt + ": only the album's own tags are written"
            + ("; what TagMender's earlier job wrote of that pressing is taken back" if p.restore else "")]
        return p

    _KEPT_WORDS = ("release your files are tagged with",)

    def _still_guessed(self, files, out) -> dict:
        """TIE-1: the matcher kept the release your files are tagged with (TAG-1, _choose_pressing's
        "tagged release", combine's _tagged_one) and that release is the one TagMender's own earlier
        job wrote as a guess - the files marked Partial, "pressing guessed (<tie-break>): <release>".
        Its IDs are TagMender's own, never evidence: {"by", "ref", "source", "id", "others": []} to
        keep it a guess; {} otherwise (a pick your copy proves, or one you chose)."""
        best = (out or {}).get("best") or {}
        notes = " ".join(str(n) for n in list(best.get("notes") or []) + list((out or {}).get("evidence") or []))
        if not any(w in notes for w in self._KEPT_WORDS) or not files:
            return {}
        import tagio
        try:
            t = tagio.read(files[0])
        except Exception:
            return {}
        m = _own_guess(t)
        if not m:
            return {}
        ref = m.group(1)
        ids = {str(best.get("id") or ""), str(best.get("mb_id") or ""), str(best.get("discogs_id") or "")} - {""}
        if not any(x and x in ref for x in ids):
            return {}                                     # (another release than the guess: as before)
        source = "discogs" if ref.startswith("discogs:") else "musicbrainz"
        rid = ref.split(":", 1)[1].split("+")[0] if source == "discogs" else ref
        out = {"by": m.group(2) or "a tie-break", "ref": ref, "source": source, "id": rid, "others": []}
        was = str((t.get("tagmender_pressing") or [""])[0]).casefold()
        if was in ("inferred", "catalogue") or str(m.group(2) or "").startswith(("inferred", "your copy's")):
            # (REL-2: an earlier pick by a code several pressings carry stays one - never proof on a
            # second run (MOV-5b, SET-0), its tier and notes kept: the run is idempotent. A pressing
            # PRS-1 inferred before 2026-12-06's withdrawal is read the same way: a guess, no proof)
            out["inferred"] = True
            out["_tier"] = "catalogue" if was == "catalogue" else "inferred"
            note = str((t.get("tagmender_notes") or [""])[0])
            out["_notes"] = note if note.startswith(("pressing ", "release by ")) else ""
        return out

    def _tie_guessed(self, p, out, album=None):
        """TIE-1 (decided 2026-11-20, replacing the 2026-11-17 proposal): the matcher's pick among
        pressings of the album was made by a tie-break alone (your country order, the original
        release date, your preferred release types or formats, the database's earliest entry:
        match_core.tie_guess), every clue of your copy having been tried. The pick is written in
        full as any release is (_one_release: both databases as your Sources setting merges them,
        its release IDs, barcode, catalogue number, label, country, date and media), and marked
        TAGMENDER=Partial with the reason "pressing guessed": never taken for proof, and a later
        look-up that finds your copy's evidence (a barcode, disc ID, scans or rip log naming
        another pressing) replaces it."""
        guess = ((out or {}).get("best") or {}).get("tie_guess")
        if guess and p.status == "identified" and planmod.tier_of(p) == "exact" and not self._accepts("album"):
            # (a profile that accepts exact releases only: a guess is no exact release - held with
            # the pick named, as before)
            held = self._tie_suggested(p, out, album)
            if held is not None:
                return held
        p = self._one_release(p, out, album)
        if not guess or p.status != "identified" or planmod.tier_of(p) != "exact":
            return p
        sg = suggestion_of(guess, (out or {}).get("best") or {})
        p.guessed = dict(sg)
        by_code = ((out or {}).get("best") or {}).get("pressing_catalogue")
        if by_code:
            # REL-2 (owner, 2026-12-06, ARCHITECTURE_V2 1b item 4a): your copy's code is on several
            # pressings; the pick among them is written in full at the tier "catalogue", the other
            # carriers in the notes; as TIE-1's guess, never taken for proof by a later run
            p.guessed["catalogue"] = True
            p.pressing_tier = "catalogue"
            p.pressing_notes = catalogue_note(by_code)
            words = (f"release by {by_code.get('code')}: on {1 + len(by_code.get('others') or ())} "
                     "pressings, this one written (REL-2)") if not by_code.get("kept") else \
                (f"release by {by_code.get('code')}: your files' own release kept, written in full and "
                 "marked catalogue (TAG-6)")
            p.why = list(p.why) + [words]
            p.notes = list(getattr(p, "notes", None) or []) + [words]
            return p
        n = 1 + len(sg.get("others") or [])
        # (VIN-9: a record pressing left alone by your folder name's country, or the only one listed)
        told = (f"nothing of your copy tells these {n} pressings apart" if n > 1
                else "nothing of your copy proves this pressing")
        words = (f"pressing guessed ({sg.get('by')}): {told}; "
                 "written in full, marked Partial until your copy proves a pressing (TIE-1)")
        p.why = list(p.why) + [words]
        p.notes = list(getattr(p, "notes", None) or []) + [words]
        return p

    def _tie_suggested(self, p, out, album=None):
        """TIE-1 (decided 2026-11-17): the matcher's pick among pressings of the album was made by
        a tie-break alone (your country order, the original release date, your preferred release
        types or formats: match_core.tie_guess), every clue of your copy having been tried. The
        album is tagged as album known - what every tied pressing shares, never a release ID,
        catalogue number or barcode - and the pick is proposed (Proposal.suggested): you confirm it
        by choosing that release (Album > Use Suggested Pressing, Change Release, or `tagmender
        plan PATH --release REF`), which tags it in full as your choice. A profile that accepts
        exact releases only leaves the album unresolved, the suggestion named. None when the pick
        rests on your copy's evidence.
        TAG-3 / REP-1 as on any album only (_one_release): what TagMender's own earlier job wrote of
        a pressing your files' release IDs name, other than the pick, is taken back, and a release
        ID your copy's printed number contradicts goes."""
        guess = ((out or {}).get("best") or {}).get("tie_guess")
        if not guess or p.status != "identified" or planmod.tier_of(p) != "exact":
            return None
        suggested = suggestion_of(guess, (out or {}).get("best") or {})
        words = suggested["why"]
        if not self._accepts("album"):
            # (the reason starts with the release, in the form Needs attention reads: never cut off)
            held = planmod.Proposal(source_dir=p.source_dir, files=p.files, provider_errors=p.provider_errors,
                                    status="unresolved", reason_codes=["ambiguous_release"],
                                    reason=f"pressing not established: {reasons.SUGGESTED_WORDS}{suggested['ref']}; "
                                           f"{words}", why=list(p.why) + [words],
                                    candidates=list(getattr(p, "candidates", None) or []))
            held.suggested = suggested
            return held
        # (TAG-3: your files' release IDs naming another pressing than the pick, as _one_release
        # finds them - worked out while the pick is still the exact release)
        view = (out or {}).get("release_ids") or {}
        clash, facts, pick, side = {}, [], {}, {}
        if view.get("pick") and p.targets:
            view = dict(view, copy_tocs={str(d): t for d, t in ((album or {}).get("tocs_read") or {}).items()})
            p.release_view = view
            clash, facts = self._clashing(p, view, (album or {}).get("file_release_ids") or {})
            pick = view["pick"]
            side = self._pick_side(p, view) if clash else {}
        keys = ("source", "id", "label", "country", "formats", "year", "layout")
        tied = [{k: x.get(k) for k in keys} for x in [guess["pick"]] + list(guess.get("others") or [])]
        p = self._album_only(p, {"tied": tied}, (out, album))
        p.suggested = suggested
        p.why = list(p.why) + [words]
        p.notes = list(getattr(p, "notes", None) or []) + [words]
        if clash:
            for x in facts:
                x["shares_number"] = bool(_catnos_agree(pick, x)
                                          or set(pick.get("barcodes") or ()) & set(x.get("barcodes") or ()))
            first = {str(v)[:4] for t in p.targets for k in ("originaldate", "originalyear") for v in t.get(k) or ()}
            back = {} if _provider_failed(p.provider_errors or {}) else \
                self._restore_own(p.files, clash, facts, pick, side, first)
            gone = self._copy_contradicts(p, out, clash, facts, pick, side)
            for f, fields in gone.items():
                back.setdefault(f, {}).update({k: [] for k in fields if k not in back.get(f, {})})
            if back:
                p.restore = back
                p.notes = list(p.notes) + ["what TagMender's earlier job wrote of another pressing your files' "
                                           "release IDs name is taken back (TAG-3)"]
        return p

    @staticmethod
    def _withdrawn_before(files) -> str:
        """REP-1 / TAG-1: the reason an earlier plan of TagMender's withdrew its own pick of this
        album - its TAGMENDER_REASON, written with the album only it made ("TagMender chose this
        album's pressing earlier by ..., which your copy no longer shows") - while the files are
        still marked Partial: a later guess stays album only, as the first plan made it, until
        your copy decides. "" otherwise."""
        import tagio
        for f in files[:1]:
            try:
                t = tagio.read(f)
            except Exception:
                return ""
            if str((t.get("tagmender") or [""])[0]).casefold() != "partial":
                return ""
            m = re.search(r"TagMender chose this album's pressing earlier by (.+?), which your copy no longer shows",
                          " ".join(map(str, t.get("tagmender_reason") or ())))
            return f"pressing chosen by {m.group(1)}" if m else ""
        return ""

    def _coded(self, facts) -> list:
        """facts with each release's country as the Discogs plugin codes it (country_code)."""
        conv = getattr(self.dm, "country_code", None) if self.dm is not None else None
        out = []
        for x in facts:
            x = dict(x)
            if conv and x.get("country") and not x.get("country_code"):
                try:
                    x["country_code"] = conv(x["country"]) or ""
                except Exception:
                    pass
            out.append(x)
        return out

    def _withdraw_own(self, files, out, pick=None, side=None, first=(), title=False, errors=None) -> dict:
        """TAG-1 / REP-1: {file: {field: value before}} taking back what TagMender's own earlier job
        wrote of the pressing your files' release IDs name, when that pick is withdrawn - as
        _restore_own takes it back (only what its job wrote and nobody changed since; your field
        policy's preserved and locked fields stay). pick / side: the release decided now, whose
        own values stay (none when the album is held)."""
        if _provider_failed(errors or {}):
            return {}                    # (a database out: nothing is taken back until both answer)
        view = (out or {}).get("release_ids") or {}
        side = side or {f: set() for f in ma.RELEASE_ID_FIELDS}
        clash, facts = {}, []
        for f, ids in (view.get("held") or {}).items():
            for x in ids:
                if x in side.get(f, ()):
                    continue
                clash.setdefault(f, {})[x] = "withdrawn"
                info = ((view.get("cands") or {}).get(f) or {}).get(x)
                if not info and ma.norm_release_id(f, (view.get("pick") or {}).get("id")) == x:
                    info = view["pick"]
                info = info or self._release_facts(f, x)
                if info:
                    facts.append(info)
        if not clash:
            return {}
        return self._restore_own(files, clash, facts, pick or {}, side, first, title)

    def _one_release(self, p, out, album):
        """TAG-3: one release per file. The files may already hold a release ID (either
        database's) of another pressing than the pick; below replace_min_confidence the plan
        keeps existing values and only fills empty fields, which would leave them naming two
        pressings (Robin Trower - Back It Up: MusicBrainz's 1983 release kept beside the 1991 US
        CD your scans' barcode proves). Which IDs clash: _clashing (positive differences only).
        - your copy proves the pick (_copy_proves): its tags replace the old pressing's from the
          start (release_proven_over: the plan writes it at the replace threshold), and what of
          the old pressing the pick has no value for is removed (_losing_fields);
        - nothing proves it and its score is below the replace threshold: album only (the
          album's own fields; the release tags your files hold stay - but what TagMender's own
          earlier job wrote of a pressing is taken back, REP-1: restore);
        - nothing proves it, its score at the threshold: replaced as ever, the old pressing's
          fields removed with it.
        No answer about a release (lookup failed, its database off, an old result without the
        matcher's view) is no clash: missing information never removes or demotes anything."""
        if p.status != "identified" or planmod.tier_of(p) != "exact" or not p.targets:
            return p
        view = (out or {}).get("release_ids") or {}
        if view:
            # (your copy's own table of contents, each disc's that fits its files to the sector:
            # a release whose disc IDs none of them fit is another pressing - _disc_ids_differ)
            # ({disc: TOC} read from a rip log or cue sheet only: match_albums.tocs_read)
            view = dict(view, copy_tocs={str(d): t for d, t in ((album or {}).get("tocs_read") or {}).items()})
        p.release_view = view                 # (follow_source asks the same: _another_pressing)
        if not view.get("pick"):
            return p
        clash, facts = self._clashing(p, view, (album or {}).get("file_release_ids") or {})
        if not clash:
            return p
        names = " and ".join(planmod.RELEASE_ID_WORDS[f] for f in clash)
        ids = "; ".join(f"{x}: {why}" for v in clash.values() for x, why in v.items())
        pick = view["pick"]
        for x in facts:
            x["shares_number"] = bool(_catnos_agree(pick, x)
                                      or set(pick["barcodes"]) & set(x.get("barcodes") or ()))
        proof = self._copy_proves(p, out, facts)
        if not proof and _own_ids_clash(p.files, clash) and not getattr(p, "guessed_pick", False):
            # (not when the pick is itself a guess - the country order, the original date - as
            # after TagMender's own pick lost its standing, its deciding clue no longer found: then
            # the pick is no more proven than the one before it)
            # TAG-3 + TAG-1: the IDs that clash are TagMender's own earlier pick, and the matcher
            # left that release only because your copy points elsewhere (TAG-1 keeps it on a
            # better score alone): correcting its own pick is no demotion - one run writes the
            # release, and a second finds nothing to do (BS&T 1968 [SACD]: the vinyl IDs a batch
            # wrote, the AP SACD your scans' catalogue number names)
            proof = "the release IDs your files hold are TagMender's own earlier pick, and your copy points to this release (TAG-1)"
        replace = planmod._threshold(self.profile, "replace_min_confidence")
        conf = float(p.confidence or 0)
        if not proof and conf < replace:
            doubt = (f"your files' {names} names another pressing ({ids}), and nothing on your copy proves "
                     f"this one over it (score {conf:.1f} below the replace threshold {replace:g}; TAG-3)")
            if not self._accepts("album"):
                return planmod.Proposal(source_dir=p.source_dir, files=p.files, provider_errors=p.provider_errors,
                                        status="unresolved", reason_codes=["ambiguous_release"],
                                        reason=f"pressing not established: {doubt}", why=list(p.why) + [doubt],
                                        candidates=list(getattr(p, "candidates", None) or []))
            pick_info = {k: pick.get(k) for k in ("source", "id", "label", "country", "formats", "year", "layout")}
            tied = [pick_info] + [{k: x.get(k) for k in pick_info} for x in facts]
            # (the pick's own date is not the album's: an "original" date that is only the pick's -
            # a Discogs release without a master - is left out with it, as EDN-2's)
            p = self._album_only(p, {"tied": tied, "doubt": doubt, "pick_year": pick.get("year")}, (out, album))
            first = {str(v)[:4] for t in p.targets for k in ("originaldate", "originalyear") for v in t.get(k) or ()}
            back = {} if _provider_failed(p.provider_errors or {}) else \
                self._restore_own(p.files, clash, facts, pick, self._pick_side(p, view), first)
            gone = self._copy_contradicts(p, out, clash, facts, pick, self._pick_side(p, view))
            for f, fields in gone.items():
                back.setdefault(f, {}).update({k: [] for k in fields if k not in back.get(f, {})})
            if back:
                p.restore = back
            p.notes = list(getattr(p, "notes", None) or []) + [
                doubt + ": only the album's own tags are written; the release tags your files hold stay"
                + (", but what TagMender's earlier job wrote of a pressing is taken back" if back else "")]
            return p
        gone, kept = self._losing_fields(p, clash, facts)
        if proof:
            p.release_proven_over = sorted(clash)
        words = f"your files' {names} names another pressing ({ids}); " + (f"{proof}, so " if proof else "") + \
            "this release's tags replace that pressing's"
        if gone:
            words += "; removed where this release has none: " + ", ".join(gone)
        if kept:
            words += "; kept by your field policy: " + ", ".join(kept)
        p.notes = list(getattr(p, "notes", None) or []) + [words + " (TAG-3)"]
        return p

    def _clashing(self, p, view, held):
        """TAG-3: ({field: {id: why}}, [facts of each]) - your files' release IDs that name
        another pressing than the pick. On the database whose ID the release writes (the pick's
        own, or its twin there): any other ID. On the other database: only when that release (as
        scored, else looked up by its ID) differs from the pick by evidence (_pressings_differ);
        a release nothing is known of (lookup failed, database off) is no clash."""
        clash, facts = {}, []
        for f in ma.RELEASE_ID_FIELDS:
            for x in sorted({ma.norm_release_id(f, v) for v in held.get(f) or ()} - {""}):
                why, info = self._another_pressing(p, view, f, x)
                if why:
                    clash.setdefault(f, {})[x] = why
                    facts.append(dict(info) if info else {"source": "mb" if f == "musicbrainz_albumid" else "discogs",
                                                          "id": x, "unknown": True})
        return clash, facts

    def _another_pressing(self, p, view, field, rid):
        """TAG-3 (and follow_source): (why, facts) when the release ID rid of field names another
        pressing than p's pick; ("", facts or None) when nothing shows it does. On the database
        whose ID p writes (the pick's own or its twin there): any other ID. On the other: the
        release as scored, else looked up, compared on positive differences (_pressings_differ);
        an ID nothing is known of is not another pressing."""
        if not (view or {}).get("pick"):
            return "", None
        pick = view["pick"]
        written = {f: {ma.norm_release_id(f, v) for t in p.targets for v in t.get(f) or ()} - {""}
                   for f in ma.RELEASE_ID_FIELDS}
        side = self._pick_side(p, view)
        x = ma.norm_release_id(field, rid)
        if not x or x in side[field]:
            return "", None
        info = ((view.get("cands") or {}).get(field) or {}).get(x) or self._release_facts(field, x)
        if info and ma.norm_release_id(field, info.get("id")) in side[field]:
            return "", info                  # (an old ID merged into the pick's, or its twin's)
        own = {"mb": "musicbrainz_albumid"}.get(pick["source"], "discogs_release_id")
        if written[field] and field == own:
            return "another release than the one written", info
        # (the other database: its ID written is one twin of the pick's among those that may list
        # the pressing twice - another of them is the same release; anything else only by evidence)
        discs = (lambda: self._disc_ids_differ(x, view.get("copy_tocs"))) if field == "musicbrainz_albumid" else None
        return ("; ".join(_pressings_differ(pick, info, side, view.get("mb_links") or {}, discs))
                if info else ""), info

    def _disc_ids_differ(self, rid, copy_tocs) -> str:
        """TAG-3: the MusicBrainz release rid lists disc IDs for a medium, and the table of
        contents of your copy's disc of that number - read from a rip log or a cue sheet
        (match_albums.tocs_read: never one rebuilt from the files' lengths, which always fits
        them and may lack the pregaps) - fits none of them, each track within a sector as
        toc_fits_audio compares: your disc is not that release's (Robin Trower - Back It Up:
        MusicBrainz's 1983 entry, its one disc ID 80 to 582 sectors off the copy's). Medium by
        medium: a medium that lists no disc ID, or a disc of yours with no TOC read, says
        nothing. "" too when MusicBrainz did not answer (no evidence)."""
        if not copy_tocs or not self.use_mb:
            return ""
        try:
            rel = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}?inc=discids+media&fmt=json", "mb")
        except Exception as exc:
            self.log.info("TAG-3: disc IDs of %s not read: %s", rid, exc)
            return ""

        def lengths(offsets, leadout):
            offsets = [int(x) for x in offsets]
            return [b - a for a, b in zip(offsets, offsets[1:] + [int(leadout)])]

        # MED-22: a hybrid SACD's CD layer is the disc of that number (its SACD layers, listed as
        # media of their own, number no disc: the CD layers at positions 1 and 3 are discs 1 and 2)
        rel = mb_tags.one_layer(rel, "cd") if rel else rel
        media = [(m, [lengths(d["offsets"], d["sectors"]) for d in m.get("discs") or ()
                      if d.get("offsets") and d.get("sectors")]) for m in (rel or {}).get("media") or ()]
        own = {str(k): lengths(t.split()[3:], t.split()[2]) for k, t in copy_tocs.items()}
        # any disc of yours fitting any of its disc IDs, on whichever medium: the same release
        # (a DVD listed first numbers its CDs 2 and 3; one disc of a set in a folder of its own)
        if any(len(o) == len(t) and all(abs(a - b) <= 1 for a, b in zip(o, t))
               for o in own.values() for _m, theirs in media for t in theirs):
            return ""

        def cd_family(fmt):
            # (CD, Hybrid SACD, Enhanced CD, CD-R; a medium of no format named that carries a disc
            # ID is a CD too - MusicBrainz attaches disc IDs to CD media only: Back It Up's 1983)
            f = str(fmt or "").casefold().strip()
            return not f or (mc.media_kind(fmt) == "cd" and ("sacd" not in f or "hybrid" in f))

        # compared only against the CD medium numbered as your disc, a disc ID of as many tracks
        # as your disc's TOC: anything else leaves the medium your disc is unknown (no evidence)
        # (and only where its CDs are numbered as yours: the n-th CD medium at position n - a DVD
        # listed first shifts them, and its CD 1 may then be your disc 2's number)
        cds = [m for m, _t in sorted(media, key=lambda x: int(x[0].get("position") or 0))
               if cd_family(m.get("format"))]
        nth = {str(m.get("position") or ""): k for k, m in enumerate(cds, 1)}
        compared = any(cd_family(m.get("format")) and str(m.get("position") or "") in own and
                       nth.get(str(m.get("position"))) == int(m.get("position") or 0) and
                       any(len(t) == len(own[str(m["position"])]) for t in theirs)
                       for m, theirs in media)
        return f"none of its disc IDs fits your disc's table of contents (from its rip log or cue sheet)" \
            if compared else ""

    @staticmethod
    def _pick_side(p, view) -> dict:
        """TAG-3: {field: the IDs that name the pick's own release}: the pick's, those written,
        its twins on the other database (mb_twin / dg_twin, and every scored entry of its pressing)."""
        pick = view["pick"]
        side = {f: {ma.norm_release_id(f, v) for t in p.targets for v in t.get(f) or ()}
                | set((view.get("twins") or {}).get(f) or ()) for f in ma.RELEASE_ID_FIELDS}
        side["musicbrainz_albumid"].add(view.get("mb_twin") or "")
        side["discogs_release_id"].add(view.get("dg_twin") or "")
        side[{"mb": "musicbrainz_albumid"}.get(pick["source"], "discogs_release_id")].add(pick["id"])
        return {f: v - {""} for f, v in side.items()}

    def _release_facts(self, field, rid):
        """TAG-3: ma.release_facts of a release your files' ID names that the matcher did not
        score, looked up through the providers' clients (their cache and throttling); None when
        its database is off or did not answer (no evidence)."""
        try:
            if field == "musicbrainz_albumid":
                if not self.use_mb:
                    return None
                det = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                         "?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb")
                return ma.release_facts(ma.mb_candidate(det)) if det else None
            if self.dm is None or not (self.use_discogs or self.token) or not str(rid).isdigit():
                return None
            det = self.http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            return ma.release_facts(ma.discogs_candidate(det, self.dm)) if det else None
        except Exception as exc:                    # (an outage, a rejected token: nothing known)
            self.log.info("TAG-3: release %s %s not read: %s", field, rid, exc)
            return None

    def _losing_fields(self, p, clash, facts):
        """TAG-3: the fields of the pressing that lost (removed, gone), and those your field
        policy keeps (kept): its database's fields of one release (release IDs, release track
        IDs, the Discogs plugin's fields of one release), and a barcode, catalogue number, label,
        country, media or date that is that pressing's own - only where the pick writes none
        (the pick's own values replace the rest)."""
        import tagio
        dbs = {"musicbrainz" if f == "musicbrainz_albumid" else "discogs" for f in clash}
        gone_all, kept_all = [], []
        for i, t in enumerate(p.targets):
            try:
                before = tagio.read(p.files[i]) if i < len(p.files) else {}
            except Exception:
                before = {}
            have = [k for k, v in before.items() if v and k not in t]
            out = []
            for db in dbs:      # (other_source_tags: the fields of the database the source setting does not name)
                out += other_source_tags("discogs_only" if db == "musicbrainz" else "musicbrainz_only", have, True)
            first = {str(v)[:4] for k in ("originaldate", "originalyear") for v in
                     list(t.get(k) or []) + list(before.get(k) or [])}
            for k in ("barcode", "catalognumber", "label", "releasecountry", "media", "date"):
                if k == "date" and {str(v)[:4] for v in before.get(k) or ()} & first:
                    continue                 # (the album's original date: no pressing's own)
                if k in have and any(_pressings_value(k, before[k], x) for x in self._coded(facts)
                                     if not x.get("unknown")):
                    out.append(k)
            out = list(dict.fromkeys(out))
            pol = getattr(self.profile, "policy", None)
            kept = [k for k in out if pol and pol(k) in ("preserve", "lock", "fill_missing")]
            gone = [k for k in out if k not in kept]
            if out:
                t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + out))
            gone_all += gone
            kept_all += kept
        return list(dict.fromkeys(gone_all)), list(dict.fromkeys(kept_all))

    def _copy_contradicts(self, p, out, clash, facts, pick, side) -> dict:
        """TAG-3: {file: [fields]} to remove on an album only: the release IDs your files hold
        whose release your copy's own printed evidence contradicts - the catalogue number or
        barcode read on your scans is the pick's (scans proven, nothing against) and that release
        lists another - with that pressing's fields (its database's fields of one release, a
        barcode, catalogue number, label, country, media, date that is its own and not the
        pick's). Never kept beside your copy's evidence, proven pick or not; never the pick's own
        (the Discogs fields a TagMender job wrote of the pick's twin stay)."""
        import tagio
        sc = (out or {}).get("scans") or {}
        found = set(sc.get("found") or ())
        # (the bar _copy_proves sets: printed on your copy, not only read somewhere - a fuzzy
        # read or a typed note deletes nothing)
        if sc.get("state") != "proven" or sc.get("against") or not sc.get("printed") or \
                not found & {"catalogue_number", "barcode"}:
            return {}
        printed = ((out or {}).get("release_ids") or {}).get("on_copy") or {}
        bad = {}
        for x in self._coded(facts):
            if x.get("unknown") or x.get("shares_number"):
                continue                     # (a twin sharing the barcode, the number written otherwise)
            if mc.catnos_agree(printed.get("catnos") or (), x.get("catnos") or ()) or \
                    set(printed.get("barcodes") or ()) & set(x.get("barcodes") or ()) or \
                    _printed_on_copy(x, ((out or {}).get("release_ids") or {}).get("printed")):
                continue                     # (your copy prints its number too: nothing contradicts it)
            num = "catalogue_number" in found and pick.get("catnos") and x.get("catnos") and \
                not _catnos_agree(pick, x)
            bar = "barcode" in found and pick.get("barcodes") and x.get("barcodes") and \
                not set(pick["barcodes"]) & set(x["barcodes"])
            if num or bar:
                f = "musicbrainz_albumid" if x.get("source") == "mb" else "discogs_release_id"
                if x.get("id") in (clash.get(f) or {}):
                    bad.setdefault(f, []).append(x)
        if not bad:
            return {}
        out_ = {}
        for f in p.files:
            try:
                before = tagio.read(f)
            except Exception:
                continue
            gone = []
            for field, xs in bad.items():
                if not before.get(field):
                    continue
                gone.append(field)
                if field == "musicbrainz_albumid":
                    gone += [k for k in ("musicbrainz_trackid",) if before.get(k)]
                else:
                    # (the Discogs fields of that release only: those of another one the file's
                    # discogs_uri names - the pick's twin's - stay)
                    uri = {m for v in before.get("discogs_uri") or () for m in re.findall(r"/release/(\d+)", str(v))}
                    if not uri or uri & {x["id"] for x in xs}:
                        gone += other_source_tags("musicbrainz_only", [k for k, v in before.items() if v], True)
                for k in ("barcode", "catalognumber", "label", "releasecountry", "media", "date"):
                    if before.get(k) and any(_pressings_value(k, before[k], x) for x in xs) and \
                            not _pressings_value(k, before[k], pick):
                        gone.append(k)
            pol = getattr(self.profile, "policy", None)
            gone = [k for k in dict.fromkeys(gone) if not (pol and pol(k) in ("preserve", "lock"))]
            if gone:
                out_[str(f)] = gone
        return out_

    def _restore_own(self, files, clash, facts, pick, side, first=(), title=False) -> dict:
        """TAG-3 / REP-1: {file: {field: value before TagMender}} for the pressing fields
        TagMender's own earlier job wrote of the pressing that clashes, still holding what it left
        - an album found album only takes them back ([] when the field was empty before: removed).
        Only that pressing's: a release ID in the clash (with its release track IDs or Discogs
        fields), or a barcode, catalogue number, label, country, media or ASIN that is its own and
        not the pick's. Never the pick's or a twin's: what TagMender wrote of the release it picks
        again stays (a second plan writes nothing to it)."""
        import tagio
        writes = ma.tagmender_pressing_writes(files, title=title) if title else ma.tagmender_pressing_writes(files)
        known = self._coded([x for x in facts if not x.get("unknown")])
        ids = {f: set(v) for f, v in clash.items()}

        def losing_id(field, vals):
            return any(ma.norm_release_id(field, v) in ids.get(field, ()) and
                       ma.norm_release_id(field, v) not in side.get(field, ()) for v in vals or ())
        out = {}
        for f in files:
            w = writes.get(str(f)) or {}
            if not w:
                continue
            try:
                now = tagio.read(f)
            except Exception:
                continue
            def wrote(field):
                b_, a_ = w.get(field) or ((), ())
                return a_ if tuple(b_) != tuple(a_) else ()     # (kept as it was: not this job's)
            mb_lost = losing_id("musicbrainz_albumid", wrote("musicbrainz_albumid"))
            # (the Discogs fields a job wrote are those of the release its discogs_uri names - the
            # pick's twin's, beside another tagger's Discogs ID it kept, are not the losing one's)
            uri = [m for v in wrote("discogs_uri") for m in re.findall(r"/release/(\d+)", str(v))]
            dg_lost = losing_id("discogs_release_id", wrote("discogs_release_id")) if not uri else \
                losing_id("discogs_release_id", uri)
            back = {}
            for k, (b, a) in w.items():
                if tuple(b) == tuple(a) or not ma._same_values(now.get(k) or [], a):
                    continue
                if k in ("musicbrainz_albumid", "musicbrainz_trackid", "asin"):
                    # (an ASIN is the MusicBrainz release's own - no other database's facts list one: it
                    # goes back with that release's ID; third review, 2026-12-11)
                    ok = mb_lost
                elif k.startswith("discogs_"):
                    ok = dg_lost
                elif k in ("tagmender", "tagmender_reason"):
                    # (title: an album held - the mark TagMender's job wrote for the pick it withdraws)
                    ok = bool(title) and (mb_lost or dg_lost)
                elif k == "album":
                    # (title: an album held, its pick withdrawn - the title TagMender's job wrote for
                    # it, "Rust in Peace [1990 Vinyl Rip]", goes back to the files' own)
                    ok = bool(title) and (mb_lost or dg_lost)
                elif k == "date":
                    # (the losing pressing's own date - its year, not the pick's nor the album's
                    # original year (first): taken back as before the job; one empty before is
                    # removed, and the album only's own date rule fills it - plan._album)
                    ok = (any(_pressings_value(k, a, x) for x in known) and not _pressings_value(k, a, pick)
                          and not {str(v)[:4] for v in a} & set(first or ()))
                else:
                    ok = any(_pressings_value(k, a, x) for x in known) and not _pressings_value(k, a, pick)
                if ok:
                    back[k] = list(b)
            if back:
                out[str(f)] = back
        return out

    def _copy_proves(self, p, out, clashing) -> str:
        """TAG-3: what of your copy proves the pick over the release your files' ID names, or
        "". Never with Extra-Careful Matching, never a pick a guess made (country order,
        original date: TIE-1). Your scans printing its barcode, proven with nothing against it,
        prove it whatever the lengths say (BAR-1, BAR-7); so does a matrix read off your copy that
        the pick or its twin lists (R9), and, for a vinyl rip (its lengths never compared), its
        catalogue number printed on your copy when no other scored pressing carries it. A
        catalogue number on the scans, your own number (own_number) or your disc ID (TOC-1, the
        disc ID choosing it) otherwise only as FIL-1 has them, every track length agreeing - and
        a number only when it is not on the other release too (one every pressing carries
        proves none of them)."""
        if (self.profile.get("matching") or {}).get("extra_careful") or getattr(p, "guessed_pick", False):
            return ""
        sc = (out or {}).get("scans") or {}
        clean = bool(sc.get("printed") and sc.get("state") == "proven" and not sc.get("against"))
        found = set(sc.get("found") or ())
        best = (out or {}).get("best") or {}
        view = (out or {}).get("release_ids") or {}
        if clean and "barcode" in found:
            return "your scans show its barcode"
        own_matrix = set(view.get("matrix") or ()) - {k for i in clashing for k in i.get("matrices") or ()}
        # (a release your files name that could not be looked up may list the same matrix: no proof)
        if own_matrix and not any(i.get("unknown") for i in clashing) and sc.get("state") != "differs" and not sc.get("against"):
            # (R9: a matrix of the pick or its twin read WHOLE on your copy's print - its label, its
            # runout; never notes typed by someone - that neither the release your files name nor
            # any other pressing scored lists, with nothing on your scans against the pick, names
            # the pressing itself; lengths say nothing more)
            return "your copy's matrix is this release's"
        if best.get("vinyl_rip") and sc.get("state") == "proven" and not sc.get("against") and \
                "catalogue_number" in found and (sc.get("printed") or best.get("catno_on_copy")) and \
                not view.get("number_rivals") and not any(i.get("unknown") or i.get("shares_number")
                                                          for i in clashing):
            # (a vinyl rip's lengths are never compared, so FIL-1's every length cannot be asked: its
            # catalogue number printed on your copy, on the pick and on no other pressing scored)
            return "your copy's catalogue number is printed on it and on no other pressing"
        if not getattr(p, "all_lengths", False):
            return ""
        # (a release the matcher did not score: whether it carries the number is not known)
        shared = any(i.get("unknown") or i.get("shares_number") for i in clashing)
        if clean and "catalogue_number" in found and not shared:
            return "your scans show its catalogue number and every track length agrees"
        if (getattr(p, "own_number", False) or getattr(p, "number_proven", False)) and not shared:
            return "your copy's own catalogue number or barcode is on it and every track length agrees"
        if getattr(p, "toc_proven", False) or \
                any("pressing chosen by disc ID" in str(e) for e in getattr(p, "evidence", None) or ()):
            return "your disc ID is this release's and every track length agrees"
        return ""

    def _tied_recordings_agree(self, tied, targets):
        """Every tied pressing is a release of the MusicBrainz release group the tags name,
        with the same recording on each track: only then are the pick's recording IDs, ISRCs
        and recording credits the album's (a Discogs pressing says nothing of recordings)."""
        # (ALB-5: Discogs's pressings tied beside MusicBrainz's say nothing of recordings - the
        # MusicBrainz ones decide, all of them sharing each track's recording)
        tied = [t for t in tied or () if t.get("source") == "mb"]
        # (and the release whose recordings would be written - the twin ALB-5 brings along, which
        # may be of another kind than your copy and so not among the tied)
        own = {str(v) for t in targets for v in ([t.get("musicbrainz_albumid")] if isinstance(
            t.get("musicbrainz_albumid"), str) else t.get("musicbrainz_albumid") or []) if v}
        if not tied and not own:
            return False
        groups = {g for t in targets for g in ([t.get("musicbrainz_releasegroupid")]
                                               if isinstance(t.get("musicbrainz_releasegroupid"), str)
                                               else t.get("musicbrainz_releasegroupid") or [])}
        if len(groups) != 1 or not self.use_mb:
            return False
        group = _mb_group(self.http, next(iter(groups)))
        if not group:
            return False
        by_id = {g["id"]: [x["recording"] for x in g["tracks"]] for g in group["pressings"]}
        if group.get("whole"):
            # (TIE-8: a MusicBrainz release of another release group - another artist's album of
            # the same title - is no pressing of this album: it says nothing of its recordings)
            tied = [t for t in tied if str(t.get("id")) in by_id]
        if not tied:
            # REC-9: only Discogs's pressings tie (they say nothing of recordings), or none of
            # MusicBrainz's is tied at all (MBW-1): the recordings are the album's when every
            # release of the group with as many tracks as the one tagged - the whole group read -
            # has the same recording on each track (Michael Angelo Batio - Tradition: one release)
            if not group.get("whole"):
                return False
            mine = [by_id.get(x) for x in sorted(own)]
            if not mine or not all(r and all(r) for r in mine):
                return False
            fit = [r for r in by_id.values() if len(r) == len(mine[0])]
            return all(all(r) for r in fit) and len({tuple(r) for r in fit + mine}) == 1
        tied = tied + [{"source": "mb", "id": x} for x in sorted(own - {str(t.get("id")) for t in tied})]
        recs = [by_id.get(t.get("id")) for t in tied]
        return all(r and all(r) for r in recs) and len({tuple(r) for r in recs}) == 1

    def _album_label(self, master) -> str:
        """LBL-3: the label every release of the album has - each version of its Discogs master
        (MASTER: the discogs_master_id tag) on one label, its Discogs disambiguation ("(2)")
        dropped - so the label is the album's, whatever pressing your copy is; "" when the
        versions name several labels, cannot all be read (one page of 100), or there is no master."""
        m = (master[0] if isinstance(master, list) and master else master) or ""
        if not str(m).strip().isdigit() or self.dm is None or not (self.use_discogs or self.token):
            return ""
        try:
            data = self.http.get_json(f"https://api.discogs.com/masters/{str(m).strip()}/versions?per_page=100",
                                      "discogs") or {}
        except ma.AuthError:
            raise
        except Exception:
            return ""
        return mc.one_album_label(data)

    def _album_mb_pick(self, out, album, n_files, dgid) -> str:
        """MBW-1: the MusicBrainz release an unproven album Discogs found takes the album's
        MusicBrainz tags from (never its pressing's): of the MusicBrainz releases the matcher scored,
        one of your artist and title whose tracks fit your files (as PRF-1 (C) picks the Discogs
        one), else - none scored - a release of the release group MusicBrainz links to the Discogs
        release's master with as many tracks as your files; then that group's original in what your
        copy was made from (ORG-1, original_mb_release). "" when none."""
        cands = [x for x in (out or {}).get("mb_scored") or () if x.get("tracks_ok")
                 and (x.get("confidence") or 0) >= ALBUM_MIN_CONFIDENCE
                 and (x.get("artist_sim") or 0) >= 0.85 and (x.get("title_sim") or 0) >= 0.85
                 and x.get("n_tracks") in (None, 0, n_files)]
        cands.sort(key=lambda x: -(x.get("confidence") or 0))
        pick = str(cands[0]["id"]) if cands else ""
        if not pick and self.dm is not None and (self.use_discogs or self.token):
            det = self.http.get_json(f"https://api.discogs.com/releases/{dgid}", "discogs") or {}
            master = det.get("master_id")
            if master:
                link = self.http.get_json("https://musicbrainz.org/ws/2/url?resource="
                                          + ma.q(f"https://www.discogs.com/master/{master}")
                                          + "&inc=release-group-rels&fmt=json", "mb") or {}
                rgs = [str(((r or {}).get("release_group") or {}).get("id") or "")
                       for r in link.get("relations") or () if (r or {}).get("target-type") == "release_group"]
                rgs = [g for g in dict.fromkeys(rgs) if g]
                if len(rgs) == 1:
                    group = _mb_group(self.http, rgs[0]) or {}
                    fit = [p for p in group.get("pressings") or () if len(p.get("tracks") or ()) == n_files]
                    pick = str(fit[0]["id"]) if fit else ""
        if not pick:
            return ""
        base = mc.original_mb_release(self.http, pick, _copy_made_from(album), n_files)
        return str(base.get("id") or pick)

    def _recording_of(self, path):
        """(tags, AcoustID result, recording) of the file's recording by its fingerprint (score 0.9
        or more, no rival recording within 0.05, REC-1's length and cue checks), or None."""
        fp = ma.fingerprint(str(path), self.http.db)
        if not fp:
            return None
        key = ma.acoustid_key()
        # (the matcher's own lookup of these files - acoustid_matches - is the same address: cached)
        data = self.http.get_json(f"https://api.acoustid.org/v2/lookup?client={ma.q(key)}&format=json"
                                  f"&meta=recordings+releaseids&duration={fp['duration']}"
                                  f"&fingerprint={ma.q(fp['fingerprint'])}", "acoustid")
        results = sorted((data or {}).get("results") or [], key=lambda r: -r.get("score", 0))
        if not results or results[0].get("score", 0) < 0.9 or not results[0].get("recordings"):
            return None
        top, rec = results[0], results[0]["recordings"][0]
        if len(results) > 1 and results[1].get("score", 0) > top["score"] - 0.05 and \
                (results[1].get("recordings") or [{}])[0].get("id") != rec.get("id"):
            return None
        secs = float(fp.get("duration") or 0)
        if rec.get("duration") and secs and abs(float(rec["duration"]) - secs) > max(10.0, 0.1 * secs):
            return None                                   # (REC-1: the recording is not as long as your file)
        if _cue_tracks_of(path) > 1 and not (rec.get("duration") and secs):
            return None                                   # (REC-1: a file its cue sheet splits)
        names = [a.get("name", "") for a in rec.get("artists") or []]
        phrase = "".join(a.get("name", "") + (a.get("joinphrase") or "") for a in rec.get("artists") or [])
        t = {"title": [rec.get("title", "")], "artist": [phrase] if phrase else [], "artists": names,
             "musicbrainz_recordingid": [rec["id"]], "acoustid_id": [top["id"]],
             "musicbrainz_artistid": [a["id"] for a in rec.get("artists") or [] if a.get("id")]}
        return {k: v for k, v in t.items() if v}, top, rec

    RECORDINGS_MAX = 60                                   # FBK-4: files fingerprinted for one album at most

    def _recordings(self, files, base, errors=None):
        """FBK-4: an album no release and no web album fits, whose files' recordings the
        fingerprints identify: each identified file is tagged as its recording (title, artist,
        recording and AcoustID IDs) - never an album, release, pressing or track-number field,
        which nothing here proves. Most of the files (two in three, two at least) must be
        identified, else None; the others are left as they are."""
        if not (self.use_mb and ma.fingerprint_ready() and
                ma.acoustid_mode(self.profile.get("acoustid", "unsure")) != "off"):
            return None
        if len(files) > self.RECORDINGS_MAX:
            return None                                   # (a folder of hundreds: not fingerprinted whole)
        targets, scores, found = [], [], 0
        for k, f in enumerate(files):
            if k == 3 and found < 2:
                return None                               # (the first three: fewer than two known - given up)
            try:
                got = self._recording_of(Path(f))
            except ma.ProviderUnavailable as exc:         # (AcoustID not answering: tried again later)
                self.log.warning("fingerprint lookups for %s: %s", base.get("source_dir"), exc)
                if errors is not None:
                    errors[exc.host] = exc.kind
                return None
            except Exception as exc:                      # (a file that cannot be read: left as it is)
                self.log.warning("fingerprint of %s: %s", f, exc)
                got = None
            if got:
                targets.append(got[0])
                scores.append(got[1]["score"])
                found += 1
            else:
                targets.append({})
        if found < 2 or 3 * found < 2 * len(files):
            return None
        why = [f"recordings only: {found} of {len(files)} files identified by their fingerprints; the album "
               "and its release are not established, so no album field is written (FBK-4)"]
        return planmod.Proposal(**base, targets=targets, status="identified", provider="acoustid",
                                release_id="", url="", confidence=round(100 * min(scores), 1),
                                evidence=["fingerprint"], why=why, tier="recording",
                                reason=f"recordings only: {found} of {len(files)} files identified by "
                                       "fingerprint; no album or release established (FBK-4)")

    def _single(self, path, base):
        """A standalone track: its recording, from the fingerprint. This proves the recording,
        not which album edition the file came from, so no album fields are written - but for
        the album of a recording on one release group only (_single_group), and Picard's
        standalone recordings name (nat_name) for a recording on no release at all, as Picard
        files such a recording - when the file has no album of its own (_own_album)."""
        fp = ma.fingerprint(str(path), self.http.db)
        if not fp:
            return None
        key = ma.acoustid_key()
        data = self.http.get_json(f"https://api.acoustid.org/v2/lookup?client={ma.q(key)}&format=json"
                                  f"&meta=recordings&duration={fp['duration']}"
                                  f"&fingerprint={ma.q(fp['fingerprint'])}", "acoustid")
        results = sorted((data or {}).get("results") or [], key=lambda r: -r.get("score", 0))
        if not results or results[0].get("score", 0) < 0.9 or not results[0].get("recordings"):
            return None
        top, rec = results[0], results[0]["recordings"][0]
        if len(results) > 1 and results[1].get("score", 0) > top["score"] - 0.05 and \
                (results[1].get("recordings") or [{}])[0].get("id") != rec.get("id"):
            return None
        secs = float(fp.get("duration") or 0)
        if rec.get("duration") and secs and abs(float(rec["duration"]) - secs) > max(10.0, 0.1 * secs):
            # REC-1: the recording is not as long as your file (a disc image, a medley, a file
            # holding more than it): the fingerprint matched its start only
            return None
        if _cue_tracks_of(path) > 1 and not (rec.get("duration") and secs):
            # REC-1: a file its cue sheet splits into tracks is one recording only where the
            # recording is as long as the whole file (Dr. Jeffrey Thompson - Delta Sync Sleep
            # System, Part 1: one 60-min track, 3642.9 s, the file 3640.3 s, a box disc's cue
            # indexing it at 30:20); with no length to compare it is held
            return None
        names = [a.get("name", "") for a in rec.get("artists") or []]
        phrase = "".join(a.get("name", "") + (a.get("joinphrase") or "") for a in rec.get("artists") or [])
        t = {"title": [rec.get("title", "")], "artist": [phrase] if phrase else [], "artists": names,
             "musicbrainz_recordingid": [rec["id"]], "acoustid_id": [top["id"]],
             "musicbrainz_artistid": [a["id"] for a in rec.get("artists") or [] if a.get("id")]}
        why = ["recording only: the album edition is not established"]
        try:
            group = self._single_group(rec["id"])
        except Exception as exc:                          # (the recording alone still stands)
            self.log.warning("release group of recording %s: %s", rec["id"], exc)
            group = None
        standalone = bool(group and group.pop("~standalone", None))
        if standalone and _own_album(path):
            # the file names an album of its own (a self-released EP MusicBrainz lacks ...):
            # kept, never replaced with the standalone recordings name
            why = ["recording only: a standalone recording on MusicBrainz; the file's own album is kept"]
        elif standalone:
            t.update(group)
            why = ["a standalone recording (on no MusicBrainz release): the album is the standalone "
                   f"recordings name of your tagger settings, \"{group['album'][0]}\""]
        elif group:
            t.update(group)
            why = ["the recording is on one release group only: its album, date and genre; "
                   "the edition is not established"]
        return planmod.Proposal(**base, targets=[{k: v for k, v in t.items() if v}], status="identified",
                                provider="acoustid", release_id=rec["id"],
                                url=f"https://musicbrainz.org/recording/{rec['id']}",
                                confidence=round(top["score"] * 100, 1), evidence=["fingerprint"],
                                why=why, tier="recording",
                                release={"title": [rec.get("title", "")], "artist": [phrase]})

    def _single_group(self, rec_id) -> dict:
        """Album, date, genre and release-group ID of a recording found on exactly one
        MusicBrainz release group ({} when it is on several: a compilation, a live album and
        the studio album are all "the album" of a single file otherwise). A recording on no
        release at all: {"album": [Picard's nat_name], "~standalone": ["1"]}."""
        if not self.use_mb:
            return {}
        # (a browse, not a lookup: a lookup lists 25 releases at most, and a hit single's first
        # 25 may all be its album's)
        data = self.http.get_json(f"https://musicbrainz.org/ws/2/release?recording={rec_id}"
                                  "&inc=release-groups&limit=100&fmt=json", "mb") or {}
        rels = data.get("releases")
        count = data.get("release-count")
        if not isinstance(rels, list) or not isinstance(count, int) or count > len(rels):
            return {}                                     # (not all of them read)
        if count == 0 and not rels:
            # a standalone recording (on no release): Picard's standalone recordings album
            import tagger_options
            return {"album": [tagger_options.settings(self.profile)["nat_name"]], "~standalone": ["1"]}
        groups = {(r.get("release-group") or {}).get("id") for r in rels}
        if len(groups) != 1 or None in groups or "" in groups:
            return {}
        rg_id = groups.pop()
        rg = self.http.get_json(f"https://musicbrainz.org/ws/2/release-group/{rg_id}?inc=genres+tags&fmt=json",
                                "mb") or {}
        if not rg.get("title"):
            return {}
        ps = mb_tags._settings(self.profile.picard_tags())
        first = str(rg.get("first-release-date") or "")
        got = {"album": [rg["title"]], "date": [first] if first else [],
               "genre": mb_tags.genres(None, {"release-group": rg}, ps), "musicbrainz_releasegroupid": [rg_id]}
        return {k: v for k, v in got.items() if v}

    # ---- Partial: the album, not its release -------------------------------
    def _partial(self, out, album, files, base):
        """The album is established (see _established) but no release is proven: the
        release-independent fields (PARTIAL_FIELDS in levels.py) from the MusicBrainz release
        group and its recordings and the Discogs master. A field the candidate pressings, or
        MusicBrainz and Discogs, disagree on is left out; nothing that names one pressing is
        written.

        The album's anchor is the first candidate of the matcher's pool (every candidate it
        scored, best score first) that is established against the files - not necessarily the
        matcher's pick, which is chosen for the release. Every other candidate within
        auto_min_margin of the anchor (above it too) must then be shown to be a pressing of the
        same album: in its release group or master, in the master MusicBrainz links that group
        to, or the same album entered twice (same title, credit and tracks). None otherwise.
        A result saved without a pool (an older matcher) is checked as before: the matcher's
        pick is the anchor, and a full list of three alternatives counts against it."""
        best = out["best"]
        n = len(files)
        margin = self.cfg["auto_min_margin"]
        notes = []
        es = self.profile.enrichment()
        recs = {}                                        # (source, id) -> its record, read once

        def no(why):
            self.log.info("no partial tags for %s: %s", base["source_dir"], why)
            return None
        best_key = (best.get("source"), str(best.get("id")))
        pool = _pool(out, best)
        if pool is None:
            hidden = _alternatives_hidden(out, best, margin)
            if hidden:
                # (the matcher listed 3 per provider: the 4th, not seen, may be another album as good)
                return no(f"more {' and '.join(hidden)} candidates fit about as well than are listed")
            tries = [(best_key[0], best_key[1], float(best.get("confidence") or 0))]
            others = [(s, i, float(c)) for s, i, c in _alternatives(out, best, margin, scores=True)]
        else:
            tries, others = pool, pool
        anchor, first_miss = None, {}
        for src, rid, score in tries[:_ANCHOR_TRIES]:
            if not self._can_read(src):
                continue
            got = self._anchor(src, rid, score, album, recs)
            if got.get("miss"):
                first_miss.setdefault((src, rid), got["miss"])
                continue
            anchor = dict(got, album=album)          # (the files' album: FBK-8 compares the others with it)
            break
        if anchor is None:
            why = first_miss.get(best_key) or next(iter(first_miss.values()), "") or "album not established"
            if pool is None:
                return no(why)
            return no(f"no candidate within the margin is established: {why}")
        mb = dg = None
        mbid = dgid = ""
        if anchor["src"] == "mb":
            mbid = anchor["id"]
            if anchor.get("same"):
                # (matched through another track layout of its group: its own Discogs twin is a
                # pressing of the layout that did not fit)
                dgid = ""
            elif best_key == ("mb", mbid) and best.get("discogs_id"):
                dgid = str(best["discogs_id"])
            else:
                dgid = ma.mb_linked_discogs_id(anchor["rec"])
        else:
            dgid = anchor["id"]
            if best_key == ("discogs", dgid) and best.get("mb_id"):
                mbid = str(best["mb_id"])
        # MusicBrainz first (its tags are the base), then the Discogs master
        if mbid and self.use_mb:
            if anchor["src"] == "mb":
                rel, sc = anchor["rec"], anchor["sc"]
            else:                                         # the Discogs anchor's twin
                rel = self._record("mb", mbid, recs)
                sc, miss = self._established(album, ma.mb_candidate(rel), "MusicBrainz") if rel else (None, "")
                if not rel:
                    notes.append("the MusicBrainz release could not be read")
                elif miss and not _twin_unchecked(album, ma.mb_candidate(rel), self.cfg):
                    return no("; ".join(notes + [miss]))          # (the same pressing: not this album on one side)
                elif miss:
                    # PAR-2: its tracks only (no lengths to compare, a count of its own): no
                    # word against the album the other database established - that side left out
                    notes.append(f"the linked MusicBrainz release is left out: {miss} (PAR-2)")
                    sc = None
            if rel and sc:
                mb = self._partial_mb(rel, sc, album, n, notes, anchor.get("same"))
        mb_only = es["merge_mode"] == "mb_only"
        if dgid and self.dm is not None and (self.use_discogs or self.token) and not (mb and mb_only):
            if anchor["src"] == "discogs":
                det, sc = anchor["rec"], anchor["sc"]
            else:                                         # the MusicBrainz anchor's twin
                det = self._record("discogs", dgid, recs)
                sc, miss = self._established(album, ma.discogs_candidate(det, self.dm), "Discogs") if det \
                    else (None, "")
                if not det:
                    notes.append("the Discogs release could not be read")
                elif miss and (not mb or not _twin_unchecked(album, ma.discogs_candidate(det, self.dm), self.cfg)):
                    return no("; ".join(notes + [miss]))
                elif miss:
                    # PAR-2: as above - Discogs Japan's 27929607 lists no lengths, and one track
                    # missing from the files refused the MusicBrainz release that fitted them
                    notes.append(f"the linked Discogs release is left out: {miss} (PAR-2)")
                    sc = None
            if det and sc:
                dg = self._partial_discogs(det, sc, album, n, notes, need_album=not mb, out=out)
        # the album's release group and master, and the master MusicBrainz links that group to
        rgs, masters, linked = set(), set(), ""
        rel_mb = (anchor["rec"] if anchor["src"] == "mb" else recs.get(("mb", mbid))) if mbid else None
        rg_id = ((rel_mb or {}).get("release-group") or {}).get("id") or ""
        if rg_id:
            rgs.add(rg_id)
            linked = self._rg_master(rg_id) if self.use_mb else ""
            if linked:
                masters.add(linked)
        det_dg = anchor["rec"] if anchor["src"] == "discogs" else recs.get(("discogs", dgid))
        if det_dg and det_dg.get("master_id"):
            own = str(det_dg["master_id"])
            if linked and linked != own:
                # (MusicBrainz links the group to another master than the twin's own: only the
                # twin's, which Discogs itself names, places the other candidates)
                notes.append(f"the release group links to Discogs master {linked}, the Discogs release is of {own}")
                masters.discard(linked)
                linked = ""
            masters.add(own)
        if linked and (not dg and not dgid or (dg or {}).get("standin")) and mb and self.dm is not None \
                and (self.use_discogs or self.token) and not mb_only:
            # (FBK-7: a Discogs twin with no master stands in only where MusicBrainz links no master)
            # (no Discogs twin: the master the release group links to gives its album facts)
            master = self.http.get_json(f"https://api.discogs.com/masters/{linked}", "discogs")
            if master:
                dg = {"album": self._master_album(linked, master), "targets": [], "score": mb["score"]}
        # every other candidate about as good: a pressing of this album, or the album is refused
        twins = {("mb", str(mbid)), ("discogs", str(dgid)), (anchor["src"], anchor["id"]),
                 (anchor["src"], str(anchor["rec"].get("id")))}
        rivals = [(s, i, c) for s, i, c in others if (s, i) not in twins and anchor["score"] - c < margin]
        group_ids = set((mb or {}).get("group_ids") or ())
        versions = set((dg or {}).get("versions") or ())
        drop, unseen = set(), []
        for src, rid, score in rivals:
            how = self._same_album(src, rid, anchor, rgs, masters, group_ids, versions, recs)
            if how == "unseen":
                unseen.append((src, rid))
            elif how.startswith("another"):
                # FBK-2: a rival scored below the album that fits your files counts only when it is
                # established against them itself: one whose tracks or artist and title do not fit
                # them is no other album they could be (one scored above it still counts)
                rec = self._record(src, rid, recs)
                try:
                    rc = (ma.mb_candidate(rec) if src == "mb" else ma.discogs_candidate(rec, self.dm)) if rec else None
                except Exception:
                    rc = None
                fits_not = rc is not None and bool(self._established(album, rc, "MusicBrainz" if src == "mb"
                                                                     else "Discogs")[1])
                whole = len((anchor["sc"].get("map") or ())) == n
                unlisted = not any(t.get("secs") for t in rc.get("tracks") or ()) if rc else False
                if fits_not and (float(score) <= float(anchor["score"]) or
                                 (whole and len(rc.get("tracks") or ()) < n) or
                                 (whole and anchor["sc"].get("mode") == "lengths" and unlisted)):
                    # (one scored above the album only when the album holds every file and the other
                    # holds fewer - a part of them, The Parallax II beside the Parallax I & II box - or
                    # lists no lengths while the album's all agree: an "(Instrumental)" edition)
                    notes.append(f"{rid} scored about as well but does not fit your files (FBK-2)")
                    continue
                return no("; ".join(notes + [f"{how} ({rid}, {score}) fits about as well"]))
            elif how == "twice":
                drop.add(src)
        if unseen:
            return no("; ".join(notes + [f"{len(unseen)} other candidate(s) fit about as well and are not "
                                         "shown to be this album's pressings"]))
        if not mb and not (dg and dg["targets"]):
            return no("; ".join(notes) or "album not established")
        targets = mb["targets"] if mb else dg["targets"]
        prov = dict.fromkeys({k for t in targets for k in t}, "musicbrainz" if mb else "discogs")
        if mb and dg:
            for t in targets:
                for k, v in dg["album"].items():
                    if k not in t:
                        t[k], prov[k] = v, "discogs"
            mb_year = {str((t.get("originalyear") or [""])[0]) for t in targets} - {""}
            dg_year = str((dg["album"].get("originalyear") or [""])[0])
            if dg_year and mb_year and mb_year != {dg_year}:
                notes.append(f"MusicBrainz and Discogs disagree on the original year ({', '.join(sorted(mb_year))} "
                             f"vs {dg_year}): left out")
                for t in targets:
                    for k in ("originaldate", "originalyear", "date"):
                        t.pop(k, None)
        if drop:
            # (the album is in MusicBrainz or Discogs twice: neither group's ID is its only one,
            # and the other group's recordings were not compared)
            gone = (["musicbrainz_releasegroupid", "~releasegroup", "musicbrainz_recordingid", "isrc"]
                    if "mb" in drop else []) + (["discogs_master_id"] if "discogs" in drop else [])
            notes.append("the album is listed twice (another release group or master with the same tracks): "
                         + ", ".join(g for g in gone if not g.startswith("~")) + " left out")
            for t in targets:
                for k in gone:
                    t.pop(k, None)
        self._settle_titles(targets, album.get("tracks") or [], mb, dg, others, recs, notes)
        for t in targets:                     # the album's first release, never a pressing's own date
            first = t.get("originaldate") or t.get("originalyear")
            if first:
                t["date"] = list(first)
        targets = [{k: v for k, v in t.items() if v and (_partial_kept(k))} for t in targets]
        if not any(t.get("album") for t in targets):
            return None
        targets = _drop_isrcs(targets, base["source_dir"], notes)
        targets = [_with_copy_barcode(t, (out or {}).get("copy_barcode") or "") for t in targets]   # PRF-1 (D)
        missing = "; ".join(w for w in out.get("why") or [] if w) or "no release proven"
        words = f"album established, release not proven: {missing}"
        codes = [c for c in reasons.classify(missing) if c != "other"] or ["other"]
        sc = (mb or dg)["score"]
        why = [words] + notes
        return planmod.Proposal(
            **base, targets=targets, status="identified", tier="partial",
            provider="+".join(x for x in ("musicbrainz" if mb else "", "discogs" if dg else "") if x),
            release_id="", url="", confidence=float(sc.get("confidence") or 0), margin=out.get("margin"),
            why=why, evidence=evidence_of(out, best), reason=words, reason_codes=codes,
            provenance={k: v for k, v in prov.items() if not k.startswith("~") and any(k in t for t in targets)},
            release=self._release(best))

    def _settle_titles(self, targets, files, mb, dg, pool, recs, notes):
        """files: the album's tracks as read (album["tracks"], in file order).

        A track title MusicBrainz and Discogs spell differently (BTBAM - Automata I & II:
        Discogs misspells "Condemned To The Gallows" "Condemed") is your file's own where yours
        is either one's title, folded (mc.fold: case, accents, punctuation aside), as your file
        spells it; else MusicBrainz's. With Discogs's titles only (no MusicBrainz release
        established), MusicBrainz's releases of the matcher's pool are asked, only where a
        file's title and Discogs's are one title spelt differently (mc.track_titles_agree): one
        that has your file's title (folded) shows Discogs's spelling wrong, and yours is kept.
        Such a release is only a candidate, so its own spelling is never written."""
        if mb:
            mbt = {i: t["title"][0] for i, t in enumerate(targets) if t.get("title")}
            dgt = (dg or {}).get("titles") or {}
        elif dg:
            dgt = {i: t["title"][0] for i, t in enumerate(targets) if t.get("title")}
            mbt = self._pool_mb_titles(files, dgt, pool, recs)
        else:
            return
        yours = theirs = 0
        for i, t in enumerate(targets):
            m, d = mbt.get(i), dgt.get(i)
            if not (m and d and t.get("title")) or mc.fold(m) == mc.fold(d):
                continue
            own = str(files[i].get("title") or "").strip() if i < len(files) else ""
            if own and mc.fold(own) in (mc.fold(m), mc.fold(d)):
                new = own                                # (one source's title, as your files spell it)
            elif mb:
                new = m
            else:
                continue
            if t["title"] != [new]:
                t["title"] = [new]
                yours, theirs = (yours + 1, theirs) if new == own else (yours, theirs + 1)
        if yours:
            notes.append(f"MusicBrainz and Discogs spell {yours} track title(s) differently: your files' own kept"
                         + ("" if mb else " (as a MusicBrainz release among the candidates has it)"))
        if theirs:
            notes.append(f"MusicBrainz and Discogs spell {theirs} track title(s) differently: MusicBrainz's used")

    def _pool_mb_titles(self, files, dgt, pool, recs) -> dict:
        """{file i: a title on one of the pool's MusicBrainz releases that is your file's own
        title (folded): only the proof that Discogs's spelling is wrong}, where your title and Discogs's are one title spelt differently. The
        releases are read as the matcher read them (its cached lookups), at most six (a
        two-part album's pool can list several releases of the other part first)."""
        odd = [i for i, d in dgt.items() if i < len(files) and files[i].get("title")
               and mc.fold(files[i]["title"]) != mc.fold(d) and mc.track_titles_agree(files[i]["title"], d)]
        if not odd or not self.use_mb:
            return {}
        names = set()
        for _src, rid, _score in [e for e in pool or () if e[0] == "mb"][:6]:
            if all(mc.fold(files[i]["title"]) in {mc.fold(x) for x in names} for i in odd):
                break                                    # (each one found)
            try:
                rel = recs.get(("mb", str(rid))) or self.http.get_json(
                    f"https://musicbrainz.org/ws/2/release/{rid}?inc=recordings+artist-credits+labels+url-rels"
                    "&fmt=json", "mb")
            except Exception:                            # (only a check: your title is then written over as before)
                continue
            names |= {str(tr.get("title") or "") for m in (rel or {}).get("media") or [] for tr in m.get("tracks") or []}
        folded = {mc.fold(x): x for x in names if x}
        return {i: folded[mc.fold(files[i]["title"])] for i in odd if mc.fold(files[i]["title"]) in folded}

    def _partial_from_discogs(self, out, album, files, base):
        """BRK-3: _partial with MusicBrainz left out - its candidates dropped from the matcher's
        pool, the best Discogs candidate the anchor, nothing asked of MusicBrainz - for an album
        whose MusicBrainz look-up failed while its tags were gathered. None when Discogs cannot
        be read, the result has no pool, or holds no Discogs candidate; otherwise as _partial."""
        if not self._can_read("discogs") or not isinstance(out.get("pool"), list):
            return None
        best = out.get("best") or {}
        pool = [e for e in out["pool"] if str(e).startswith("discogs:")]
        ranked = [x for x in (_pool({"pool": pool}, {}) or []) if x[0] == "discogs"]
        if not ranked:
            return None
        top_mb = max([c for s, _i, c in (_pool(out, best) or []) if s == "mb"], default=None)
        if top_mb is not None and top_mb - ranked[0][2] >= float(self.cfg["auto_min_margin"]):
            # (a MusicBrainz candidate clearly better than every Discogs one is the matcher's own
            # album: not decided without it - looked up again, review 2026-12-14)
            return None
        if best.get("source") != "discogs":
            _src, rid, score = ranked[0]
            best = {"source": "discogs", "id": rid, "confidence": score}
        view = copy.copy(self)                       # (this look-up only: other threads keep MusicBrainz)
        view.use_mb = False
        for memo in ("_members_memo", "_band_ids_memo"):
            if memo in view.__dict__:                # (never filled with answers given without MusicBrainz)
                setattr(view, memo, {})
        return view._partial(dict(out, best=best, pool=pool), album, files, base)

    def _can_read(self, src) -> bool:
        if src == "mb":
            return bool(self.use_mb)
        return src == "discogs" and self.dm is not None and bool(self.use_discogs or self.token)

    def _record(self, src, rid, recs):
        """A candidate's MusicBrainz release (with its release group) or Discogs release, read
        once per album (None when it cannot be read)."""
        key = (src, str(rid))
        if key not in recs:
            if src == "mb":
                ps = self.profile.picard_tags()
                recs[key] = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                               f"?inc={mb_tags.inc_for(ps)}&fmt=json", "mb")
            else:
                recs[key] = self.http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
        return recs[key]

    def _anchor(self, src, rid, score, album, recs) -> dict:
        """One pool candidate tried as the album's anchor: {"src", "id", "score", "rec", "sc"},
        or {"miss": why it is not the files' album}. A MusicBrainz release that fails on its
        tracks only (artist and title established) is tried through its release group's other
        track layouts, smallest first: the files may be the 10-track album plus 2 bonus tracks
        that one 12-track pressing orders otherwise."""
        kind = "MusicBrainz" if src == "mb" else "Discogs"
        rec = self._record(src, rid, recs)
        if not rec:
            return {"miss": f"the {kind} release could not be read"}
        cand = ma.mb_candidate(rec) if src == "mb" else ma.discogs_candidate(rec, self.dm)
        sc, miss = self._established(album, cand, kind)
        if not miss:
            return {"src": src, "id": str(rid), "score": score, "rec": rec, "sc": sc}
        if src != "mb" or sc.get("gate") == "album":
            return {"miss": miss}
        rg_id = (rec.get("release-group") or {}).get("id")
        group = _mb_group(self.http, rg_id) if rg_id else None
        if not group or not group["whole"]:
            return {"miss": miss}
        counts = sorted({len(p["tracks"]) for p in group["pressings"]} - {len(cand["tracks"])})
        for k in counts:
            same = [p for p in group["pressings"] if len(p["tracks"]) == k]
            maps = {tuple(mc.track_map(album, {"tracks": [{"title": t["name"], "secs": t["secs"]}
                                                          for t in p["tracks"]]}, self.cfg)) for p in same}
            if len(maps) != 1:
                continue                                 # (its pressings would map the files otherwise)
            ref = self._record("mb", same[0]["id"], recs)
            if not ref:
                continue
            sc2, miss2 = self._established(album, ma.mb_candidate(ref), kind)
            if not miss2:
                sc2["layout_of"] = len(cand["tracks"])
                return {"src": "mb", "id": str(rid), "score": score, "rec": ref, "sc": sc2,
                        "same": {p["id"] for p in same}}
        return {"miss": miss}

    def _rg_master(self, rg_id) -> str:
        """The one Discogs master MusicBrainz links this release group to ("" when none, or
        several)."""
        data = self.http.get_json(f"https://musicbrainz.org/ws/2/release-group/{rg_id}?inc=url-rels&fmt=json",
                                  "mb") or {}
        return ma.mb_group_master(data)               # (one reading of the link with mb_candidate's)

    def _same_album(self, src, rid, anchor, rgs, masters, group_ids, versions, recs) -> str:
        """What another candidate about as good is: "same" (a pressing of the album: its own
        release group or master is the album's, or the one MusicBrainz links it to), "twice"
        (another group or master, but the same album: title, credit and every track the
        anchor's), "unseen" (it could not be read), or "another ... album" (anything else)."""
        kind = "MusicBrainz" if src == "mb" else "Discogs"
        if (src == "mb" and rid in group_ids) or (src == "discogs" and rid in versions):
            return "same"
        if not self._can_read(src):
            return "unseen"
        rec = self._record(src, rid, recs)
        if not rec:
            return "unseen"
        if src == "mb":
            rg = (rec.get("release-group") or {}).get("id") or ""
            if rg and (rg in rgs or (masters and self._rg_master(rg) in masters)):
                return "same"
            cand = ma.mb_candidate(rec)
            title = (rec.get("release-group") or {}).get("title") or cand["title"]
        else:
            mid = str(rec.get("master_id") or "")
            if mid and mid in masters:
                return "same"
            cand = ma.discogs_candidate(rec, self.dm)
            title = cand["title"]
        mine = anchor["sc"]["cand"]
        album_title = (((anchor["rec"].get("release-group") or {}).get("title") if anchor["src"] == "mb" else "")
                       or mine["title"])
        if mc.fold(title) == mc.fold(album_title) and mc.fold(cand["artist"]) == mc.fold(mine["artist"]) \
                and _same_tracks(cand["tracks"], mine["tracks"], self.cfg):
            return "twice"
        def by_tracks():
            # (titles worded otherwise - five tracks or more: no edition word apart ("Live",
            # "Instrumental", "Remix" ...) and either both list most lengths, every one agreeing, or
            # the other entry does not fit your files at all)
            if len(mine["tracks"]) < 5:
                return False
            ew = {w for w in ma._edition_words({"title": title}) if not w.isdigit()}
            if ew != {w for w in ma._edition_words({"title": album_title}) if not w.isdigit()}:
                return False
            both = [(x, y) for x, y in zip(cand["tracks"], mine["tracks"]) if x.get("secs") and y.get("secs")]
            if len(both) >= 0.8 * len(mine["tracks"]):
                return True
            return bool(self._established(anchor["album"], cand, kind)[1]) if anchor.get("album") else False
        if src != anchor["src"] and mc.artist_sim(cand["artist"], mine["artist"]) >= 0.85 and \
                len(cand["tracks"]) == len(mine["tracks"]) and \
                all(mc.track_titles_agree(x.get("title"), y.get("title")) and
                    (not (x.get("secs") and y.get("secs")) or mc.duration_ok(x["secs"], y["secs"], self.cfg))
                    for x, y in zip(cand["tracks"], mine["tracks"])) and \
                _edition_of(title) == _edition_of(album_title) and \
                (mc.title_sim(title, album_title) >= 0.9 or by_tracks()):
            # FBK-8: the other database's entry of the album, written its own way ("Various" and
            # "Various Artists", "Pt. 1" and "Part 1"), with no master link between them: the same
            # album - every track's title agreeing, and its length where both list one - not another
            return "twice"
        return f"another {kind} album fits about as well: {cand['artist']} - {cand['title']}"

    def _established(self, album, cand, kind, content=True):
        """Why `cand` is not the files' album ("" when it is). Established means, rescored
        against the files: artist and title at least as similar as an automatic pick needs
        (auto_min_artist / auto_min_title), a credit that leaves out none of the artists your
        tags name, and the tracks: the same count, or at most 3 more or fewer with every track
        of the shorter list in the in-order map (mc.track_map: by titles where both have one,
        and only one way of lining them up), and at least auto_min_duration_frac of the
        (mapped) track lengths agreeing. With other counts, titled files need at least
        auto_min_duration_frac of the mapped titles agreeing, and files that lack more than
        one of the release's tracks need every mapped title agreeing (untitled: refused). Partial only, a
        "titles" match: every mapped title agrees in order, at least 5 tracks, half the
        lengths and the whole running time within 2% (restored or remastered audio; no
        recording IDs are then written). The pressing may still be unknown or contradicted
        (a barcode of another pressing does not matter here). sc["map"] is the
        [(file_i, track_j)] map, sc["mode"] "lengths" or "titles"."""
        sc = mc.score_candidate(album, cand, self.cfg)
        c = self.cfg
        # FBK-1: one of artist and title short of an automatic pick's, the other agreeing - an
        # album artist "Various" beside a composers' credit, performers credited instead of the
        # composer, a translated title: the album still, when its tracks say so (below: every file
        # in the map, every titled file's title agreeing, the lengths agreeing, 3 tracks or more).
        # Both short: another album.
        a_ok, t_ok = sc["artist_sim"] >= c["auto_min_artist"], sc["title_sim"] >= c["auto_min_title"]
        if not (a_ok or t_ok) or not (a_ok and t_ok or content):
            # (content=False: a web entry, which nobody reviews, needs both - FBK-1 is the databases')
            return dict(sc, gate="album"), f"the {kind} release's artist or title agree only partly"
        weak = "" if (a_ok and t_ok) else f"the {kind} release's artist or title agree only partly"
        if not a_ok and not (mc.artist_sim(album.get("artist") or "", "Various") >= 0.85 or sc["artist_sim"] >= 0.5):
            # (an artist naming nobody of the release's credit - a sound-alike's "Thriller" by The
            # Hit Crew - is another album, whatever its tracks: only "Various" or a credit sharing a
            # name - performers credited for the composer - is excused)
            return dict(sc, gate="album"), weak
        if sc.get("lacks"):               # (tagging from it would drop an artist your tags name)
            return dict(sc, gate="album"), f"the {kind} credit lacks {', '.join(sc['lacks'])}"
        files, ct = album.get("tracks") or [], (sc.get("cand") or cand)["tracks"]
        nf, nc = len(files), len(ct)
        if sc.get("tracks_ok"):
            pairs = [(i, i) for i in range(nf)]
            frac = sc.get("dur_frac")
        else:
            # PAR-1: a copy lacking more than 3 of the release's tracks is still the album when
            # every file is titled and is one of its tracks in order (below: every title agreeing),
            # 4 files at least and half the release (Mr. Big - Live From The Living Room: 6 of 10)
            lacking = nf < nc and nf >= max(4, (nc + 1) // 2) and all(f.get("title") for f in files)
            pairs = mc.track_map(album, sc.get("cand") or cand, c) if nf and nc and (abs(nf - nc) <= 3 or lacking) \
                else []
            if not pairs or len(pairs) < min(nf, nc):
                # (a track of the shorter list in no pair, or in more than one way of lining
                # the files up with the tracks)
                return dict(sc, gate="tracks"), f"the {kind} release's track count differs from the files"
            titled = [(i, j) for i, j in pairs if files[i].get("title")]
            agree = sum(1 for i, j in titled if mc.track_titles_agree(files[i]["title"], ct[j].get("title")))
            if abs(nf - nc) > 1 and agree < len(pairs):
                # (files that lack more than one of its tracks, or more than one file not on
                # it: the album only when every file's title says which track it is - lengths
                # alone fit too many albums)
                return dict(sc, gate="tracks"), (f"the {kind} release has {nc - nf} tracks your files lack"
                                                 if nf < nc else
                                                 f"{nf - nc} of your files are not on the {kind} release")
            if nf != nc and titled and agree < c["auto_min_duration_frac"] * len(titled):
                # (of the mapped files that have a title, most must agree with the track's)
                return dict(sc, gate="tracks"), f"too few of the {kind} release's track titles agree with the files'"
            known = [(i, j) for i, j in pairs if ct[j]["secs"] > 0]
            frac = (sum(1 for i, j in known if mc.duration_ok(files[i]["secs"], ct[j]["secs"], c)) / len(known)
                    if known and len(known) / len(pairs) >= c["min_duration_coverage"] else None)
        sc = dict(sc, map=pairs, mode="lengths", gate="")
        if frac is None or frac < c["auto_min_duration_frac"]:
            if not weak and _titles_match(files, ct, pairs, c):
                return dict(sc, mode="titles"), ""
            listed = [(i, j) for i, j in pairs if ct[j].get("secs")]
            agree = sum(1 for i, j in listed if mc.duration_ok(files[i]["secs"], ct[j]["secs"], c))
            if not weak and content and frac is None and nf == nc >= 3 and len(listed) - agree <= 1 and \
                    (len(listed) < 3 or agree >= 2) and 2 * agree >= len(listed) \
                    and all(files[i].get("title") and mc.track_titles_agree(files[i]["title"], ct[j].get("title"))
                            for i, j in pairs) \
                    and _numbers_of(album.get("title")) == _numbers_of(cand.get("title")) \
                    and _edition_of(album.get("title")) == _edition_of(cand.get("title")) \
                    and 2 * sum(1 for _i, j in pairs if not _generic_title(ct[j].get("title"))) > len(pairs):
                # FBK-6: a release listing no lengths, or too few to judge (Discogs 33596799, Jason
                # Bieler - The Escapologist: none; 4493110, BTBAM - The Parallax I & II box: 3 of 15),
                # half of those it lists agreeing: its artist and title yours, as many tracks, every
                # title yours in order
                return dict(sc, mode="titles", notes=list(sc.get("notes") or []) + [
                    "the release lists too few track lengths to compare; every track's title agrees (FBK-6)"]), ""
            if not weak and content and len(pairs) >= 3 and len(pairs) == nf <= nc and not self.cfg.get("lengths_required") \
                    and _numbers_of(album.get("title")) == _numbers_of(cand.get("title")) \
                    and _edition_of(album.get("title")) == _edition_of(cand.get("title")) \
                    and 2 * sum(1 for i, _j in pairs if not _generic_title(files[i].get("title"))) > len(pairs) \
                    and all(files[i].get("title") and mc.track_titles_agree(files[i]["title"], ct[j].get("title"))
                            for i, j in pairs) \
                    and not mc.lengths_wild((files[i]["secs"], ct[j].get("secs")) for i, j in pairs):
                # LEN-4: every track's title agreeing in order, no length outrageous: lengths hold nothing
                return dict(sc, mode="titles", notes=list(sc.get("notes") or []) + [
                    "track lengths differ, but every track title agrees in order and none is far off (LEN-4)"]), ""
            return dict(sc, gate="tracks"), weak or f"too few of the {kind} release's track lengths agree"
        if weak:
            # FBK-1: the tracks prove the album the artist or title alone does not
            titled = [(i, j) for i, j in pairs if files[i].get("title")]
            if not (len(pairs) >= 3 and len(pairs) == nf and len(titled) == len(pairs)
                    and all(mc.track_titles_agree(files[i]["title"], ct[j].get("title")) for i, j in titled)):
                return dict(sc, gate="album"), weak
            if not t_ok and not (len(pairs) >= 5 and frac >= 1.0):
                # (the title differing - another release group's single or EP of the same recordings,
                # a retitled edition: five tracks or more, every length agreeing)
                return dict(sc, gate="album"), weak
            sc = dict(sc, notes=list(sc.get("notes") or []) + [
                "artist or title differ, but every track's title and length agree (FBK-1)"])
        return sc, ""

    def _partial_mb(self, rel, sc, album, n, notes, same_ids=None):
        """The album's tags from an established MusicBrainz release `rel` (sc: its
        _established score, with the files' map): the release group's and the recordings'
        facts, never the release's own. {"targets" (one per file, in file order), "score",
        "group_ids"}, or None."""
        ps = self.profile.picard_tags()
        layer = "cd"
        if not sc["cand"].get("version_tracks"):
            prefer = _layer_prefer(album, rel, sc["cand"].get("box_disc"))
            rel, layer = mb_tags.one_layer(rel, prefer), _uniform_layer(prefer)       # (MED-22)
        rg_id = (rel.get("release-group") or {}).get("id")
        if not rg_id:
            notes.append("the MusicBrainz release has no release group")
            return None
        group = _mb_group(self.http, rg_id, layer)
        pairs = list(sc.get("map") or [(i, i) for i in range(n)])
        n_cand = len(sc["cand"]["tracks"])
        # the release without what is its own: relationships (its mastering, its studio), label,
        # barcode, country, dates, status, script, its own genres; the release group's and
        # recordings' stay
        bare = {k: v for k, v in rel.items() if k not in _MB_PRESSING_KEYS}
        rg = rel.get("release-group") or {}
        same = [p for p in (group or {}).get("pressings") or [] if len(p["tracks"]) == n_cand
                and (not same_ids or p["id"] in same_ids)]
        whole = bool(group and group["whole"] and same)
        # the album's title is the release group's ("X", never one pressing's "X (Deluxe Edition)")
        if rg.get("title"):
            bare["title"] = rg["title"]
        elif not (whole and len({p["title"] for p in same}) == 1):
            notes.append("the release group has no title and its pressings' titles differ: no album")
            return None
        rt = mb_tags.release_tags(bare, ps)
        tracks = _mb_audio_tracks(rel)
        if len(rt) != n_cand or len(tracks) != n_cand or any(j >= n_cand for _i, j in pairs):
            notes.append("the MusicBrainz release's tracks do not line up with the files")
            return None
        # the album artist: the release group's credit, or one every pressing shares
        credit = mc.fold(ma.mb_credit(rel))
        if not ((rg.get("artist-credit") and mc.fold(ma.mb_credit(rg)) == credit)
                or (whole and {p["credit"] for p in same} == {credit})):
            notes.append("the pressings' album artist credits are not shown to agree: album artist left out")
            for t in rt:
                for k in _ALBUM_ARTIST_KEYS:
                    t.pop(k, None)
        if not whole:
            notes.append("the release group's pressings could not all be read: no recording IDs")
        # track and disc numbers only when they are the album's, not one pressing's: how a
        # pressing splits its tracks into discs is its own (2 LPs, 1 CD), and so is a DVD beside
        # the CD (release_tags counts every medium in totaldiscs and numbers them all)
        files_discs = len({t.get("disc") or 1 for t in album.get("tracks") or []})
        audio = len(mb_tags.audio_media(rel))
        if len(rel.get("media") or []) != audio:
            drop = "the release has a video or other non-audio disc, which is its own"
        elif whole and len({p["layout"] for p in same}) > 1:
            drop = "the pressings number their discs differently"
        elif whole and files_discs > 1 and files_discs != audio:
            drop = f"your files are split into {files_discs} discs, the pressings into {audio}"
        elif not whole and (audio != 1 or files_discs > 1):
            drop = "the disc split of the other pressings is not known"
        elif n != n_cand and (audio != 1 or files_discs > 1):
            drop = "your files and the album's releases have other tracks, on more than one disc"
        else:
            drop = ""
        if drop:
            notes.append(f"{drop}: track and disc numbers left out")
            for t in rt:
                for k in ("tracknumber", "totaltracks", "discnumber", "totaldiscs"):
                    t.pop(k, None)
        titles = sc.get("mode") == "titles"
        for j, t in enumerate(rt):
            rec = tracks[j].get("recording") or {}
            agree = lambda key: whole and len({p["tracks"][j][key] for p in same}) == 1   # noqa: E731
            if not agree("recording"):
                # (another pressing has another recording here: its credits, works and ISRCs may not
                # be this one's)
                for k in mb_tags.recording_tags(rec, ps):
                    if k not in _TRACK_NAMES:
                        t.pop(k, None)
            if whole and not agree("title"):
                t.pop("title", None)
            if whole and not agree("artist"):
                for k in ("artist", "artists", "artistsort", "musicbrainz_artistid"):
                    t.pop(k, None)
            if titles:
                # (matched by titles, not lengths: the audio is not shown to be these recordings)
                for k in list(t):
                    if k in _RECORDING_CLAIMS or k.startswith("performer:"):
                        t.pop(k, None)
        if whole and any(len({p["tracks"][j]["title"] for p in same}) > 1 for j in range(n_cand)):
            notes.append("the pressings disagree on some track titles: those left out")
        if titles:
            notes.append("track lengths differ from every release (restored or remastered audio?): "
                         "matched by titles; no recording IDs")
        # each file its own track: the n-th file is the n-th track only where the map says so
        album_level = {k: v for k, v in rt[0].items() if k in _ALBUM_LEVEL and all(t.get(k) == v for t in rt)}
        to = dict(pairs)
        targets, alone = [], 0
        for i in range(n):
            j = to.get(i)
            if j is None:
                targets.append(dict(album_level))
                alone += 1
                continue
            t = dict(rt[j])
            if i != j:
                t.pop("tracknumber", None)
            if n != n_cand:
                for k in ("totaltracks", "~totalalbumtracks", "~absolutetracknumber"):
                    t.pop(k, None)
            targets.append(t)
        if alone:
            notes.append(f"{alone} of your files are not on the album's releases: album fields only")
        elif n != n_cand:
            notes.append(f"the album's releases have {n_cand - n} track(s) your files lack")
        if sc.get("layout_of"):
            notes.append(f"tracks matched to the release group's {n_cand}-track pressings")
        return {"targets": targets, "score": sc, "group_ids": (group or {}).get("ids") or set()}

    def _master_album(self, mid, master) -> dict:
        """A Discogs master's own album facts: its ID, artists, genres, styles, original year."""
        dm, es = self.dm, self.profile.enrichment()
        master = discogs_without_repeats(master, dm)
        ids = [str(a["id"]) for a in master.get("artists") or [] if isinstance(a, dict) and a.get("id")]
        alb = {"discogs_master_id": str(mid) if mid else "", "discogs_albumartist_id": ids}
        if master.get("genres"):
            alb["genre"] = dm.dedupe(master["genres"])
        if master.get("styles"):
            alb["discogs_style"] = dm.dedupe(master["styles"])
        alb = dm.apply_style_mode(alb, es["style_mode"] or "separate")
        alb.update(dm.extract_original_year(master))
        return _as_tags(alb)

    def _partial_wide(self, det, album, n, out=None) -> dict:
        """ORG-1: a Partial album's Discogs credits (producer, engineers, performers,
        discogs_credit_*) and the album's companies (copyright, publishing, studios), from the
        one code path of every unproven album (_discogs_album_pool: its base release, the release
        established and the others scored, edition credits the base's only). The master's own
        facts (genres, styles, titles) stay _master_album's."""
        got = self._discogs_album_pool(det, out, album, n)
        if got is None:
            return {}
        wide = got[0]
        return _as_tags({k: v for k, v in wide.items() if v and (k in _CREDIT_TAGS or k.startswith("performer:")
                                                                 or k.startswith("discogs_credit_")
                                                                 or mc.album_wide_company(k))})

    def _discogs_joint_names(self, entry) -> dict:
        """The names of a Discogs entry's joint credit, unwritten, for album_artist (Discogs gives
        the credit as one text): {} for a single artist."""
        names = [n for a in entry.get("artists") or [] if isinstance(a, dict)
                 for n in [self.dm.clean_artist_name(a.get("anv") or a.get("name"))] if n]
        return {"~discogs_albumartists": names} if len(names) >= 2 else {}

    def _partial_discogs(self, det, sc, album, n, notes, need_album, out=None):
        """The album's tags from an established Discogs release `det`: its master's facts and
        the master's titles where the release has the same one in that place. Nothing of the
        release itself (its ID, labels, catalogue numbers, barcode, identifiers ...)."""
        dm = self.dm
        mid = det.get("master_id")
        master = self.http.get_json(f"https://api.discogs.com/masters/{mid}", "discogs") if mid else None
        if mid and not master:
            notes.append("the Discogs release's master could not be read")
            return None
        if not mid:
            # FBK-7: a release with no master is its album's only version on Discogs: its album facts
            # (title, artists, genres, styles, year, track titles) stand for the master's - never its
            # ID, labels, catalogue numbers or barcode
            # (its year left out: a release with no master may be a reissue - its year is no album's)
            master = {k: det.get(k) for k in ("title", "artists", "genres", "styles", "tracklist")}
            notes.append("the Discogs release has no master: its album facts are taken as the album's (FBK-7)")
        versions = _discogs_versions(self.http, mid) if mid else {str(det.get("id"))}
        det, master = discogs_without_repeats(det, dm), discogs_without_repeats(master, dm)
        ids = [str(a["id"]) for a in master.get("artists") or [] if isinstance(a, dict) and a.get("id")]
        alb = self._master_album(mid, master)
        if mid and hasattr(dm, "pool_album_wide"):
            # ORG-1: the album's credits and companies from its original release in what your copy
            # was made from and the release established (its edition credits not), as album only
            try:
                for k, v in self._partial_wide(det, album, n, out).items():
                    alb.setdefault(k, v)
            except Exception as exc:
                self.log.info("album-wide Discogs credits of %s: %s", det.get("id"), exc)
        mine = ma.drop_video_tracks(_dg_tracks(det.get("tracklist")), det)
        pairs = list(sc.get("map") or [(i, i) for i in range(n)])
        # each file's title on the established release (to compare with MusicBrainz's: _settle_titles)
        titles = {i: mine[j]["title"] for i, j in pairs if j < len(mine) and mine[j].get("title")}
        if not need_album:
            return {"album": alb, "targets": [], "score": sc, "versions": versions or set(), "titles": titles,
                    "standin": not mid}
        credit = dm.format_artist_credit(master.get("artists"))
        # the master's tracklist is its main release's: a title is kept only where the release
        # established against the files has the same one in that place
        flat = ma.drop_video_tracks(_dg_tracks(master.get("tracklist")), master)
        if not credit or not master.get("title") or len(mine) != len(sc["cand"]["tracks"]) \
                or any(j >= len(mine) for _i, j in pairs):
            notes.append("the Discogs master's tracks do not line up with the files")
            return None
        own = any(tr["artists"] for tr in flat)          # (a split album's or a compilation's credits)
        # track and disc numbers: only when the master's one version is this one-disc release
        # (how another version splits its tracks into discs, 2 LPs or 1 CD, is not known)
        one_disc = (ma.discogs_discs(det, dm)[1] or 1) == 1 and versions == {str(det.get("id"))}
        to_mine = dict(pairs)
        to_flat = dict(_lcs(mine, flat, lambda a, b: mc.fold(a["title"]) == mc.fold(b["title"])))
        targets, differ, alone = [], 0, 0
        for i in range(n):
            t = dict(alb, albumartist=[credit], album=[master["title"]], **self._discogs_joint_names(master))
            j = to_mine.get(i)
            k = to_flat.get(j) if j is not None else None
            if k is None:
                if j is None:
                    alone += 1
                else:
                    differ += 1
                targets.append({key: v for key, v in t.items() if v})
                continue
            tr = flat[k]
            t.update(title=[tr["title"]], discogs_artist_id=ids)
            if tr["artists"]:
                t["artist"] = [dm.format_artist_credit(tr["artists"])]
                t["discogs_artist_id"] = [str(x["id"]) for x in tr["artists"] if isinstance(x, dict) and x.get("id")]
            elif not own:
                t["artist"] = [credit]
            if one_disc:
                t.update(discnumber=["1"], totaldiscs=["1"])
                if i == k:
                    t["tracknumber"] = [str(k + 1)]
                if n == len(flat):
                    t["totaltracks"] = [str(n)]
            targets.append({key: v for key, v in t.items() if v})
        # (the release's tracks the master lacks are its bonus tracks: album fields only)
        bonus = min(differ, max(0, len(mine) - len(flat)))
        differ, alone = differ - bonus, alone + bonus
        if differ:
            notes.append(f"the Discogs master and the release disagree on {differ} track title(s): those left out")
        if alone:
            notes.append(f"{alone} of your files are not on the Discogs master: album fields only")
        if not one_disc:
            notes.append("the Discogs master's other versions may split the discs otherwise: "
                         "track and disc numbers left out")
        if sc.get("mode") == "titles":
            notes.append("track lengths differ from every release (restored or remastered audio?): matched by titles")
        return {"album": alb, "targets": targets, "score": sc, "versions": versions or set(), "titles": titles}

    def _web(self, out, album, files, base, by_lengths=False):
        """Partial from the web: an album neither MusicBrainz nor Discogs proves, found on a
        web source (Deezer, iTunes, Bandcamp, Wikipedia: web_tag.album_candidates) and
        established against the files as a database's album would be (_established: artist
        and title, and the tracks by their lengths, or by their titles in order). Written as
        tier Partial with every tag that names no release (web_tag.album_tags_for), its
        source page in TAGMENDER_SOURCE; never a release ID, barcode, catalogue number,
        label, country, media or a pressing's date (a shop's album ID is no release's ID).
        None when no web album is established, or two different ones are."""
        import web_tag
        failed = []
        # GNU-1: a gnudb entry for your disc's exact disc ID, whose every track length agrees
        # with the rip's table of contents, is a web album like a shop's (established below
        # the same way: artist, title, lengths; its track titles must agree with the files')
        disc = gnudb_candidates(out, album)
        # WEB-2: Bandcamp album pages the web search of the album's name linked (match_albums.
        # title_web_step), read as the Bandcamp source reads one, established the same way
        if (out or {}).get("web_bandcamp") and any(n == "Bandcamp" for n, _f in
                                                    web_tag.chosen_sources(self._web_sources())):
            album = dict(album, tag_urls=list(album.get("tag_urls") or []) +
                         [u for u in out["web_bandcamp"] if u not in (album.get("tag_urls") or [])])
        try:
            found = disc + web_tag.album_candidates(self.http, album, self.log, self._web_sources(),
                                                    n_tracks=len(album.get("tracks") or ()), failed=failed)
        except Exception as exc:
            self.log.warning("web lookup failed: %s", exc, extra={"provider": "web"})
            base.setdefault("provider_errors", {})["web"] = "outage"   # (not "no match": nobody answered)
            return None
        if failed:
            # a source that did not answer might have held a rival that makes the others
            # refuse: no web tags from the rest this time. When none of them answered it is an
            # outage, not "no candidate" (the album is tried again later: watcher, Overview);
            # one source down for good must not make every album an outage (0.8.2)
            self.log.info("no web tags for %s: %s did not answer", base["source_dir"], ", ".join(failed))
            if len(set(failed)) >= len(web_tag.chosen_sources(self._web_sources())):
                # (not one web source answered: an outage, not "no match")
                base.setdefault("provider_errors", {})["web"] = "outage"
            return None
        pick, why = self._web_album(album, found)
        if pick and by_lengths and pick[2].get("mode") != "lengths":
            pick, why = None, f"{pick[0]} \"{pick[1].get('title')}\" fits by its titles only, not its lengths"
        if not pick:
            if why:
                self.log.info("no web tags for %s: %s", base["source_dir"], why)
            return None
        name, cand, sc = pick
        cand = dict(cand, genre=web_genres(self.profile, cand))
        pairs = list(sc.get("map") or [])
        # the source's track and disc numbers only when its order is the files' own
        numbers = len(pairs) == len(album["tracks"]) == len(cand["tracks"]) and all(i == j for i, j in pairs)
        tags = web_tag.album_tags_for(album, cand, pairs, self.http, {}, self.token, numbers)
        if sc.get("base_title"):          # (two versions fit: the album's own titles, no version's)
            for t in tags:
                t["album"] = sc["base_title"]
                if t.get("title"):
                    t["title"] = web_album_title(t["title"])
        # (two versions fit alike: no page or cover of one of them either; the notes name both)
        page = "" if sc.get("base_title") else cand.get("url", "")
        targets = []
        for t in tags:
            t = {k: (v if isinstance(v, list) else [v]) for k, v in t.items() if v not in ("", [], None)}
            if page:
                t["tagmender_source"] = [page]
            targets.append(t)
        how = ("track lengths" if sc.get("mode") == "lengths"
               else "track titles, in order (the lengths differ: another master?)")
        words = (f"not on MusicBrainz or Discogs: album tags from {name} (artist, title and {len(pairs)} "
                 f"{how} agree); no release IDs, label, barcode, catalogue number or media")
        notes = [words] + list(why or [])
        if not numbers:
            notes.append(f"{name}'s track order does not fit the files: track and disc numbers left out")
        if not any(t.get("date") for t in targets):
            notes.append(f"{name}'s date is of one version of the album, not its first release: left out")
        prop = planmod.Proposal(**base, targets=targets, status="identified", tier="partial",
                                provider=f"web:{name}", release_id="", url=page,
                                confidence=float(sc.get("confidence") or 0), why=notes,
                                # (FLD-2: the artist and album read from the folder name, when they were)
                                evidence=list(sc.get("notes") or []) + list((out or {}).get("reading_notes") or []),
                                reason=words, reason_codes=["web_fallback_only"],
                                provenance={k: "web" for t in targets for k in t if not k.startswith("~")},
                                release={"album": [targets[0].get("album", [""])[0]] if targets else [],
                                         "albumartist": [cand.get("artist", "")],
                                         "genre": web_tag.genre_list(cand.get("genre")) or [""]})
        prop.web_cover = (cand.get("cover") or "") if page else ""
        prop.release_secs = [(t.get("title") or "", float(t.get("secs") or 0)) for t in cand.get("tracks") or []]
        return prop

    def _web_album(self, album, found):
        """((source name, candidate, _established score), notes) of the web album the files
        are, or (None, why). The best established candidate wins: by lengths before by
        titles, then by score. Another established candidate about as good (within
        auto_min_margin) must be the same album: when only its version differs ("... (Remix
        2024)"), the album's title without the version is written (base_title); when it is
        another album, nothing is (a release type aside: "... - EP" is the album too)."""
        ok = []
        near = ""
        for name, c in found:
            if not c.get("tracks"):
                continue
            sc, miss = self._established(album, c, name, content=False)
            if not miss and c.get("source") == "gnudb":          # GNU-1
                miss = _gnudb_titles_miss(album, c, sc)
            if miss:
                near = near or f"{name} \"{c.get('title', '')}\": {miss}"
                continue
            ok.append((name, c, sc))
        if not ok:
            return None, near
        ok.sort(key=lambda x: (x[2].get("mode") != "lengths", -float(x[2].get("confidence") or 0)))
        name, top, sc = ok[0]
        margin = float(self.cfg["auto_min_margin"])
        rivals = [(n, c, s) for n, c, s in ok[1:] if s.get("mode") == sc.get("mode")
                  and float(sc.get("confidence") or 0) - float(s.get("confidence") or 0) < margin
                  and mc.fold(c.get("title")) != mc.fold(top.get("title"))]
        if not rivals:
            return ok[0], []
        base = web_album_title(top.get("title"))

        def same(title):           # (the same album: "Until Eternity Ends - EP" is "Until Eternity Ends")
            return mc.fold(mc.drop_release_type(web_album_title(title))) == mc.fold(mc.drop_release_type(base))
        if not all(same(c.get("title")) for _n, c, _s in rivals):
            other = rivals[0]
            return None, f"{other[0]} \"{other[1].get('title', '')}\" fits about as well as \"{top.get('title')}\""
        titles = ", ".join(f"\"{c.get('title')}\"" + (f" {c['url']}" if c.get("url") else "")
                           for c in [top] + [c for _n, c, _s in rivals])
        return (name, top, dict(sc, base_title=base)), [f"versions of the album fit about as well ({titles}): "
                                                         f"the album's own title \"{base}\" written"]

    def _noted_set(self, g: Group) -> dict:
        """DSC-20: {audio folder: disc number} when G is a set whose own notes list its parts - a
        group the grouping formed by noted_set, still one on its own files (noted_set_order) - else {}."""
        if not (getattr(g, "box", False) and getattr(g, "noted", False)) or len({Path(f).parent for f in g.files}) < 2:
            return {}                                     # (only a group noted_set formed)
        try:
            return noted_set_order(Path(g.folder), g.files)
        except Exception as exc:                          # (never a set on what could not be read)
            self.log.warning("set notes of %s: %s", g.folder, exc)
            return {}

    def _noted_proposal(self, g: Group, noted: dict, files, base, out, errors):
        """DSC-20: a set whose own notes list its parts, no release fitting it: proposed from your
        copy - album the set's name after "Artist - ", album artist the folder's artist, each part
        disc n of N in the notes' order, its disc subtitle the part folder's name without its
        leading number; titles, track artists and numbers as the files have them; no database
        ID, label, catalogue number or barcode. Partial (no release proven): tagged where it is,
        filed when you ask. None when Partial is not written (the album is left as before)."""
        ur = self.profile["unresolved"]
        if not (ur.get("allow_partial", True) and self._accepts("partial")):
            return None
        name = re.sub(r"^\s*(?:19|20)\d\d\s*[-.–]\s*", "", g.folder.name)
        artist = _folder_artist(g.folder.name)
        title = name.partition(" - ")[2].strip()
        if not (artist and title):
            return None
        total = str(len(noted))
        targets, years = [], set()
        for f in files:
            d = Path(f).parent
            if d not in noted:
                return None
            sub = re.sub(r"^\s*(?:(?:cd|disc|disk|part)\s*[-_.]?\s*)?\d{1,3}(?!\d)\s*(?:[-.–_)]\s*)*",
                         "", d.name, flags=re.I).strip() or d.name
            t = {"album": [title], "albumartist": [artist], "discnumber": [str(noted[d])],
                 "totaldiscs": [total], "discsubtitle": [sub]}
            # (one album artist, written here: a part's compilation flag - COMPILATION, TCMP, cpil, and
            # the ITUNESCOMPILATION / COMP a free-form tag may carry - goes, or a player splits the set
            # or calls it Various Artists)
            meta = ex.read_meta(f)                        # (each file's tags read once)
            years |= {m[0] for k in ("originaldate", "date")
                      for m in [re.match(r"\s*((?:19|20)\d\d)", _first(meta, k))] if m}
            flags = [k for k in ("compilation",) + compilations.EXTRA_FLAGS if _first(meta, k)]
            if flags:
                t["~remove"] = list(dict.fromkeys(["compilation"] + flags))
            targets.append(t)
        words = "a set its own notes list: no release fits, written from your copy (DSC-20)"
        why = [words, f"{len(noted)} parts, each one disc in the order the set's notes list them; titles, "
                      "track artists and track numbers kept as your files have them; no release IDs, label, "
                      "catalogue number or barcode"]
        why += [w for w in (out or {}).get("why") or [] if w]
        # (the set's own evidence names the album: what it writes replaces each part's own album
        # tags - at the replace threshold, never an auto-filed album: Partial is filed when you ask)
        conf = float(planmod._threshold(self.profile, "replace_min_confidence"))
        p = planmod.Proposal(**base, targets=targets, status="identified", tier="partial", provider="",
                             release_id="", url="", confidence=conf, why=why, reason=words,
                             reason_codes=["no_candidate"],
                             evidence=[f"the set's notes list its {len(noted)} folders"],
                             provenance={k: "your copy" for k in targets[0]} if targets else {},
                             release={"album": [title], "albumartist": [artist], "genre": [""]})
        p.noted_set = True
        years = sorted(years)
        if years:
            # (each part carries its own year: one names the set's folder, so its discs stay together)
            p.set_year = years[0]
            if len(years) > 1:
                p.notes = list(p.notes or []) + [
                    f"its parts carry the years {years[0]} to {years[-1]}: each keeps its own date tag; "
                    f"filed, the set's folder is named by {years[0]} (DSC-20)"]
        self.log.info("%s: %s", g.folder, words)
        return p

    def _live_show(self, out, files, base, errors):
        """LIV-1: a concert recording no database lists - its folder or album names the show's
        date (2017-08-27 LOCKN' Festival - Arrington, VA), nothing MusicBrainz or Discogs lists is
        that album, and every file already names its artist, album and title: your own tags are
        kept (album known from your tags, nothing of a database written), with a note, rather
        than Unresolved. Never while a database did not answer (it may list the show). None
        otherwise."""
        if _provider_failed(errors) or len(files) < 2 or not self._accepts("album"):
            return None
        folder = Path(base.get("source_dir") or "")
        best = (out or {}).get("best") or {}
        listed = bool(best) and best.get("title_sim", 0) >= 0.75
        # (LIV-2: the closest titled as your album - each listing so titled, of either database, must
        # name a real date for it to be another show; one naming none is a listing of this album)
        similar = [best] + [s for k in ("mb_scored", "discogs_scored") for s in (out or {}).get(k) or ()
                            if float(s.get("title_sim") or 0) >= 0.75] if listed else []
        if any(not _listed_dates(s.get("title")) for s in similar):
            return None                          # (a listing of this album: decided as before)
        album = ""
        for f in files:
            try:
                t = tagio.read(f)
            except Exception:
                return None
            if not (_first(t, "album") and (_first(t, "albumartist") or _first(t, "artist"))
                    and _first(t, "title")):
                return None
            album = album or _first(t, "album")
        date = _SHOW_DATE.search(album) or _SHOW_DATE.search(folder.name)
        if not date:
            return None
        if any(not _another_show(s.get("title"), date.group(0)) for s in similar):
            return None                          # (a title naming your show's date: decided as before)
        words = (f"a live show no database lists (its date, {date.group(0)}, in its name): your own tags "
                 "are kept, nothing of a database written (LIV-1)")
        why = [words]
        if listed:
            why.append(f"the closest listing, {best.get('title') or best.get('id')}, is a show of the same "
                       f"name on another date (title similarity {best.get('title_sim', 0):.2f}) (LIV-2)")
        elif best:
            why.append(f"the closest listing, {best.get('title') or best.get('id')}, is another album "
                       f"(title similarity {best.get('title_sim', 0):.2f})")
        return planmod.Proposal(**base, status="identified", tier="album_only", targets=[{} for _ in files],
                                known_from_tags=True, confidence=0.0, evidence=[f"show date {date.group(0)}"],
                                reason="album known from your tags", why=why, notes=[words],
                                release=_as_your_files_name_it(files))

    def _names_original(self, out, album, files, base, errors):
        """ORN-1 (ARCHITECTURE_V2 1b items 2 and 4a; REL-2's third tier): album title and album
        artist agree with MusicBrainz's candidates (ORN_MIN_SIM each) and only the matcher's numeric
        gates stand in the way (ORN_GATES: the track count, the lengths, the confidence, a tie of
        pressings, track numbers repeated) - the album's original release is written album-wide: the
        release group of those candidates - one group; several same-named ones: the one your folder or
        tag year names, else the one holding exactly your track count, else none - when some release of
        it holds your copy's discs within a track each, or half your lengths agree with the best
        candidate's (a same-named single or box of other track counts is no fit). Your lengths are
        compared here with each group's scored releases' own (_lengths_share: a track missing or one
        too many) - chosen among the groups first by them (the year's or the count's choice
        disagreeing with them: none), and more than half must agree; a group listing no lengths
        whose releases all hold another track count needs your year too. Its original
        (match_core.original_in_listing: the earliest in what your copy was made from) gives the
        album's fields only (ORN_FIELDS: no release ID, no track's), below replace_min_confidence (it
        fills what your tags lack), album only, marked Partial with the original tier and a notes
        reason, never filed on it (kept_in_place). None otherwise."""
        if not (self.use_mb and self._accepts("album") and out and out.get("status") in PARTIAL_FROM) \
                or _provider_failed(errors) or getattr(self, "_trialling", False) or not files:
            return None
        best = out.get("best") or {}
        why = [str(w) for w in out.get("why") or ()]
        if not why or not all(ORN_GATES.match(w) for w in why) or \
                float(best.get("artist_sim") or 0) < ORN_MIN_SIM or float(best.get("title_sim") or 0) < ORN_MIN_SIM:
            return None
        various = bool(ma._VARIOUS_HEAD.fullmatch(str(album.get("artist") or best.get("artist") or "").strip()))
        if various and len([t for t in album.get("tracks") or () if float(t.get("secs") or 0) > 0]) < \
                ORN_VARIOUS_MIN_TRACKS:
            return None              # (F6, R3: a few lengths of a "Various Artists" album prove no album)
        m = re.match(r"durations (\d+)/(\d+) agree", next((e for e in evidence_of(out, best)
                                                           if str(e).startswith("durations ")), ""))
        if m and int(m.group(2)) and int(m.group(1)) * 2 < int(m.group(2)):
            return None              # (the lengths compared, and most disagree: another album of the name)
        lengths_agree = bool(m and int(m.group(2)))
        named = [str(s.get("id")) for s in out.get("mb_scored") or ()
                 if float(s.get("artist_sim") or 0) >= ORN_MIN_SIM and float(s.get("title_sim") or 0) >= ORN_MIN_SIM]
        if not named:
            return None
        ws = "https://musicbrainz.org/ws/2"
        groups = {}                                   # release group -> its listing (release browse, media)
        heard = {}                                    # release group -> its scored releases' track lengths (s)
        rims = {}                                     # (F5: and each one's record sides' first and last tracks)
        audio = album.get("audio") or {}
        record_rip = bool(audio.get("lossless")) and not audio.get("cd_frames")    # (a record's rip, not a CD's)
        try:
            for rid in named[:ORN_LOOKUPS]:
                # (the candidate as the matcher read it - its saved answer - for its tracks' lengths;
                # its release group from it when it names one, else looked up)
                det = self.http.get_json(ma.mb_detail_url(rid), "mb") or {}
                gid = str((det.get("release-group") or {}).get("id") or "")
                if not gid:
                    rel = self.http.get_json(f"{ws}/release/{rid}?inc=release-groups&fmt=json", "mb") or {}
                    gid = str((rel.get("release-group") or {}).get("id") or "")
                if not gid:
                    continue
                try:
                    secs = [float(t.get("secs") or 0) for t in ma.mb_candidate(det)["tracks"]] if det.get("id") else []
                except Exception:                     # noqa: BLE001 - its lengths unknown
                    secs = []
                heard.setdefault(gid, []).append(secs)
                rims.setdefault(gid, []).append(_vinyl_edges(det) if record_rip else set())
                if gid not in groups:
                    groups[gid] = self.http.get_json(f"{ws}/release?release-group={gid}&inc=media&limit=100&fmt=json",
                                                     "mb") or {}
        except ma.ProviderUnavailable as exc:
            # (a busy database is no verdict: the album stays for the busy closest, looked up again)
            errors[{"mb": "musicbrainz"}.get(exc.host, exc.host)] = exc.kind
            return None
        mine = {}
        for t in album.get("tracks") or ():
            d = int(t.get("disc") or 1)
            mine[d] = mine.get(d, 0) + 1
        n = len(files)

        def layout(r):
            return [int(m.get("track-count") or 0) for m in
                    sorted(r.get("media") or (), key=lambda m: int(m.get("position") or 0))]

        def holds(r, slack):
            media = layout(r)
            if not media:
                return False
            if len(mine) > 1 or len(media) == 1:
                # (as many discs, each within SLACK tracks: a 2-disc copy is no 3-disc set's)
                return len(mine) == len(media) and \
                    all(d <= len(media) and abs(k - media[d - 1]) <= slack for d, k in mine.items())
            return abs(n - sum(media)) <= slack * len(media)      # (your discs not told apart: the whole)
        best_group = ""
        if str(best.get("source") or "") in ("mb", "musicbrainz"):
            best_group = next((g for g, doc in groups.items()
                               if any(str(r.get("id")) == str(best.get("id")) for r in doc.get("releases") or ())), "")
        fit = {g: doc for g, doc in groups.items()
               if any(holds(r, 1) for r in doc.get("releases") or ()) or (lengths_agree and g == best_group)}
        year = str(album.get("year") or "")[:4]

        def of_year(doc):
            return bool(year) and any(str(r.get("date") or "")[:4] == year for r in doc.get("releases") or ())
        # (the lengths compared here, the candidates' own tracklists against your files, a track
        # missing or one too many: the matcher compares none for another track count)
        mine_secs = [float(t.get("secs") or 0) for t in album.get("tracks") or ()]
        agree = {g: _lengths_share(mine_secs, heard.get(g) or (), self.cfg, rims.get(g)) for g in fit}
        known = {g: a for g, a in agree.items() if a is not None}
        top = max(known.values()) if known else None
        by_len = {g for g, a in known.items() if a == top}
        chosen = fit
        if len(fit) > 1:
            by_year = {g: doc for g, doc in fit.items() if of_year(doc)}
            chosen = by_year if len(by_year) == 1 else {
                g: doc for g, doc in (by_year or fit).items() if any(holds(r, 0) for r in doc.get("releases") or ())}
            if len(chosen) == 1 and by_len and next(iter(chosen)) not in by_len:
                return None          # (the year or the track count says one group, your lengths another)
            if len(chosen) != 1 and len(by_len) == 1:
                chosen = {g: fit[g] for g in by_len}       # (your lengths tell the groups apart)
        if len(chosen) != 1:
            return None
        gid, doc = next(iter(chosen.items()))
        if agree.get(gid) is not None and agree[gid] * 2 <= 1:
            # (your lengths and its releases' compared: half or more disagree - another album of the
            # name, perhaps; a wrong album written is worse than none, ARCHITECTURE_V2 1b, 3.8b)
            return None
        if agree.get(gid) is None and not any(holds(r, 0) for r in doc.get("releases") or ()) and not of_year(doc):
            return None              # (no lengths to compare, another track count: the year must name it too)
        if various and (len(groups) != 1 or (agree.get(gid) or 0) < ORN_VARIOUS_SHARE or
                        round((agree.get(gid) or 0) * len(mine_secs)) < ORN_VARIOUS_MIN_TRACKS):
            # (F6, R3: "Various Artists" names no album by itself - its title does only when the search
            # finds one Various Artists release group of it (a stock title has many: "Greatest Hits of
            # the 80s"), never by a list of words; and your lengths agree, nine in ten, six at least)
            return None
        got = self._group_original_wide(gid, doc, album, n, errors, base.get("source_dir"))
        if not got:
            return None
        wide, oid, when = got
        gates = "; ".join(why)
        words = (f"album title and album artist name {wide['albumartist'][0]} - {wide['album'][0]}, but no release "
                 f"fits your files ({gates}): written album-wide from its original release, {oid}"
                 + (f" ({when})" if when else "") + ", never filed on it (ORN-1)")
        note = (f"original release: your album title and album artist name this album, and no release of it fits "
                f"your files ({gates}) - the album's original release, {oid}, stands in, album-wide only (ORN-1)")
        thr = planmod._threshold(self.profile, "replace_min_confidence")
        codes = [c for c in reasons.classify(gates) if c != "other"] or ["low_confidence"]
        p = planmod.Proposal(**base, status="identified", tier="album_only",
                             targets=[dict((k, list(v)) for k, v in wide.items()) for _ in files],
                             provider="musicbrainz", release_id="", url=f"https://musicbrainz.org/release-group/{gid}",
                             confidence=min(float(best.get("confidence") or 0), max(0.0, float(thr) - 0.1)),
                             reason=reasons.encode(words, codes), reason_codes=codes,
                             why=list(why) + [words], evidence=evidence_of(out, best),
                             release={k: list(wide[k]) for k in ("album", "albumartist", "date") if wide.get(k)})
        p.provenance = dict.fromkeys(wide, "musicbrainz")
        p.kept_in_place = words
        p.notes = [words]
        p.pressing_tier, p.pressing_notes = "original", note
        return p

    def _group_original_wide(self, gid, doc, album, n, errors, where=""):
        """ORN-1 / IDX-1: the album-wide fields (ORN_FIELDS, never a release ID or a track's) of
        release group GID's original in what your copy was made from (match_core.original_in_listing
        of its listing DOC: your N files' count first, else any), its release group ID, and the
        original date as the date: (fields, the original's ID, its date) - None when it cannot be read
        or names no album and album artist (a busy MusicBrainz recorded in ERRORS)."""
        kind = _copy_made_from(album)
        oid = mc.original_in_listing(doc, kind, n) or mc.original_in_listing(doc, kind, 0)
        if not oid:
            return None
        ps = self.profile.picard_tags()
        try:
            rel = self.http.get_json(f"https://musicbrainz.org/ws/2/release/{oid}?inc={mb_tags.inc_for(ps)}&fmt=json",
                                     "mb")
            tags = mb_tags.release_tags(rel, ps) if rel else []
        except ma.ProviderUnavailable as exc:
            errors[{"mb": "musicbrainz"}.get(exc.host, exc.host)] = exc.kind
            return None
        except Exception as exc:                          # (never more than the fallback it is)
            self.log.info("the original %s of %s: %s", oid, where, exc)
            return None
        if not tags:
            return None
        wide = {k: list(v) for k, v in tags[0].items() if k in ORN_FIELDS and v
                and all(t.get(k) == v for t in tags[1:])}
        if not (wide.get("album") and wide.get("albumartist")):
            return None
        wide["musicbrainz_releasegroupid"] = [gid]
        first = wide.get("originaldate") or wide.get("originalyear")
        if first:
            wide["date"] = list(first)
        return wide, oid, (first or [""])[0]

    def _known_from_own_tags(self, out, files, base):
        """Album known from your own tags, with no database field written: a database lists
        this artist's album but not in a form that can be matched (a promo, a sampler, a
        pressing with other track lengths). Every file must already name its artist and album,
        and the best listing must be of that artist and album. None otherwise."""
        best = (out or {}).get("best") or {}
        why = (out or {}).get("why") or []
        # (only a listing that cannot be compared: anything else in the way stays as it was,
        # a look-up that failed, another tagger's release, versions in one folder)
        if not (self._accepts("album") and len(files) >= 2 and why and all(_NOT_COMPARABLE.match(w) for w in why)
                and best.get("artist_sim", 0) >= mc.DEFAULT_CFG["auto_min_artist"]
                and best.get("title_sim", 0) >= 0.75):
            return None
        # (REP-1: an album title TagMender's own job wrote where the file had none - the closest of a busy
        # database, OUT-2 / HF-4 - is its history read back, never your files naming the album)
        _folder, before, _foreign = ma.tagmender_originals([str(f) for f in files])
        for f in files:
            try:
                t = tagio.read(f)
            except Exception:
                return None
            if not (t.get("album") and (t.get("albumartist") or t.get("artist"))):
                return None
            was = ma._before_tagmender(before.get(str(f)), "album", t.get("album"))
            if was is not None and not any(str(v).strip() for v in was):
                return None
        return planmod.Proposal(**base, status="identified", tier="album_only", targets=[{} for _ in files],
                                known_from_tags=True, confidence=float(best.get("confidence") or 0), evidence=evidence_of(out, best),
                                reason="album known from your tags",
                                why=list((out or {}).get("why") or [])
                                + ["album known from your own tags: no release fits, and no database field is written"])

    def _unresolved(self, out, files, base, errors):
        status = (out or {}).get("status") or "nomatch"
        why = list((out or {}).get("why") or [])
        codes = []
        for prov, kind in errors.items():
            if prov in CLUE_HOSTS:
                continue              # a clue's lookup failing is a note, not why the album is unresolved
            if kind in ("rate_limited", "missing_credentials"):
                codes.append(kind)
            elif kind in ("outage", "invalid_response"):
                codes.append(f"{prov}_unavailable")
        if out is None:                                      # nobody was asked: not a "no match"
            words = "no provider could be asked (" + ", ".join(f"{k}: {v}" for k, v in errors.items()) + ")"
            codes = codes or ["other"]
        else:
            words = "; ".join(why) or ("no candidates found" if status == "nomatch" else status)
            if status == "review":
                words = "review: " + words
            # (an outage is no evidence that no source lists the album: never "no candidate" then)
            down = any(c == "rate_limited" or c.endswith("_unavailable") for c in codes)
            codes += [c for c in reasons.classify(words) if (c != "other" or not codes) and
                      not (c == "no_candidate" and down)]
        best = (out or {}).get("best") or {}
        if status in ("ignored", "skipped"):                   # the rules: the planner labels it
            codes = ["other"]
        return planmod.Proposal(**base, status="unresolved", reason=words, reason_codes=list(dict.fromkeys(codes)),
                                tier="ignored" if status in ("ignored", "skipped") else "unresolved",
                                provider=best.get("source", ""), release_id=best.get("id", ""),
                                url=best.get("url", ""), confidence=float(best.get("confidence") or 0),
                                why=why, evidence=evidence_of(out, best),
                                # (a rule left the release out: the rules check what it is; else the
                                # album is itself, never the release it did not fit)
                                release=self._release(best) if best and status in ("ignored", "skipped")
                                else _as_your_files_name_it(files))

    # ---- artwork -------------------------------------------------------------
    def add_artwork(self, prop: planmod.Proposal):
        """Fetch the front cover - and at Enthusiast and Audiophile the artist's photo - into
        staging (the executor writes them). Never raises."""
        self._add_front(prop)
        try:
            self._add_artist_photo(prop)
        except Exception as exc:                          # an artist photo never stops the album
            self.log.warning("artist photo for %s: %s", prop.source_dir, exc)

    def _add_artist_photo(self, prop: planmod.Proposal):
        import artwork
        from plan import EMBEDDABLE
        want = artwork.artist_settings(self.profile)
        if want is None or prop.status != "identified" or not prop.targets:
            return
        t = prop.targets[0]
        who = (t.get("albumartist") or t.get("artist") or [""])[0]
        mbids = "; ".join(t.get("musicbrainz_albumartistid") or [])
        if not who or who.casefold() in ("various artists", "various", "va") or \
                (t.get("compilation") or [""])[0] == "1" or artwork.is_collaboration(mbids, who):
            return                        # (a compilation, or "A & B": no one artist's photo stands for it)
        folder, files, _ours = self._art_view(prop)
        op = self.profile["operation"]
        # looked up only while something lacks it: a track (one TagMender can embed into) without
        # an artist picture, or - where the album stays - an artist folder that can take a photo
        # (a track that has a front cover or gets one now: an artist photo never goes into a track
        # without one - the plan's rule)
        gets_front = bool(getattr(prop, "artwork", None))
        lacking = want["embed"] and any(Path(f).suffix.lower() in EMBEDDABLE and
                                        Path(f).suffix.lower() not in (".m4a", ".mp4") and
                                        not artwork.has_artist_picture(f) and
                                        (gets_front or artwork.has_front(f)) for f in files)
        artist_dir = None
        dest = self.profile.destination_for(files) if hasattr(self.profile, "destination_for") \
            else self.profile["destination"]
        real_src = os.path.realpath(str(prop.source_dir))
        # the album stays where it is judged: in place, a copy profile's copies, or an album a
        # move profile already filed (a library organised into itself)
        stays = op == "in_place" or str(folder) != str(prop.source_dir) or \
            (op == "move" and bool(dest) and real_src.startswith(os.path.realpath(os.path.expanduser(dest)) + os.sep))
        roots = [s_["path"] for s_ in self.profile["sources"]] + ([dest] if dest else [])
        compat = self.profile["filenames"]["compat"]
        title = (t.get("album") or [""])[0]
        names = [who] + [x for x in t.get("albumartistsort") or [] if x and x != who]   # ("Bowie, David/")
        if stays:
            artist_dir = artwork.artist_dir_for(folder, names, roots, compat, title)
        # the artist folder the album is in now: where it stays (its copies' for a copy
        # profile), or where a move takes it from; with no artist.jpg there, the source's own
        src_dir = artwork.artist_dir_for(Path(prop.source_dir), names, roots, compat, title)
        home = artist_dir if artist_dir is not None else src_dir
        if home is not None and src_dir is not None and home != src_dir:
            here, there = artwork.artist_folder_photo(home), artwork.artist_folder_photo(src_dir)
            # (the copies' artist folder has none, or only TagMender's download: the user's own
            # photo in the source's artist folder is the one)
            if there is not None and (here is None or (artwork.written_by_us(here) and not artwork.written_by_us(there))):
                home = src_dir
        single = "single" in [x.lower() for x in t.get("releasetype") or []]
        mine = [Path(f) for f in prop.files] if single else ()
        photo = artwork.artist_folder_photo(home) if home is not None else None
        if photo is None and home is not None and artwork.artist_folder_has_photo(home, mine):
            return                        # (a folder.jpg of Jellyfin's or Kodi's: the artist has an image)
        mbid1 = mbids.split(";")[0].strip()
        if photo is not None and not artwork.written_by_us(photo):
            artwork.remember_own_photo(mbid1, photo)
        # artist.jpg asked for where the album now is, and none there: the copies' artist folder
        # (the source's own photo goes there), or a moved album's (the user's own photo, from
        # the folder it was moved away from - not a download)
        needs_file = bool(want["file"]) and artist_dir is not None and \
            artwork.artist_folder_photo(artist_dir) is None and not artwork.artist_folder_has_photo(artist_dir, mine)
        if photo is None and needs_file:
            photo = artwork.own_photo_for(mbid1)
        if photo is not None:
            # the artist folder's own photo (the user's, or one corrected by hand) is the artist's
            # photo: no download; the tracks' picture follows it (TagMender's own, from an older
            # photo, is replaced), and a moved album takes it along
            try:
                path, w, h = artwork._stage(photo.read_bytes(), ex.STATE_DIR / "staging" / self.job)
                ident = artwork.photo_identity(Path(path).read_bytes())
            except Exception:
                return
            stale = want["embed"] and any(m != ident for f in files for m in artwork.our_artist_marks(f))
            if lacking or stale or not stays or needs_file:
                prop.artist_photo = {"image": str(path), "width": w, "height": h, "artist": who,
                                     "artist_sort": names[1:], "own": not artwork.written_by_us(photo),
                                     "source": f"the artist folder's {photo.name}"}
            return
        if want["file"] and (artist_dir is not None or not stays):
            lacking = True                # (an artist folder that can take a photo; or moved or copied:
            #                               where it lands is the plan's, looked up and kept below)
        if not lacking:
            return
        artist_dir = home
        mbid = mbids.split(";")[0].strip()
        # kept across runs by MusicBrainz artist ID; without one, by the artist's folder (two
        # artists may share a name, never a folder) - or for this run only, by name
        key = mbid or (f"dir:{os.path.realpath(str(artist_dir))}" if artist_dir is not None else who.casefold())
        lasting = bool(mbid) or artist_dir is not None
        cache = self.__dict__.setdefault("_artists", {})
        by_dir = self.__dict__.setdefault("_artist_dirs", {})
        real_dir = os.path.realpath(str(artist_dir)) if artist_dir is not None else None
        if key not in cache and real_dir in by_dir:
            cache[key] = by_dir[real_dir]           # another album of this artist folder, this run
        if key not in cache:
            known, got = artwork.cached_artist_photo(key) if lasting else (False, None)
            if not known and companions.coverup_on():         # (CoverUp off: no photo looked for)
                cu = next((p for p in (self._art or []) if isinstance(p, artwork.CoverUp)), None)
                if cu is None:
                    cu = self.__dict__.get("_artist_cu")
                    if cu is None:
                        cu = artwork.CoverUp(ex.STATE_DIR / "staging" / self.job)
                        self._artist_cu = cu
                ids = {"release_mbid": (t.get("musicbrainz_albumid") or [""])[0], "artist_mbid": mbids,
                       "discogs_release_id": (t.get("discogs_release_id") or [""])[0],
               # (a Partial album: the Discogs master's cover, as the release group's at the CAA)
               "discogs_master_id": (t.get("discogs_master_id") or [""])[0]}
                got = cu.artist_photo(prop.source_dir, ids, who, files=prop.files)
                if got and got.get("note"):
                    prop.why = list(prop.why) + [f"no artist photo: {got['note']}"]
                # "none found" is kept (asked again after 30 days); a failed search is not
                if lasting and ((got and got.get("image")) or (got or {}).get("note") == "no artist photo found"):
                    got = artwork.remember_artist_photo(key, got if got and got.get("image") else None, who)
                if lasting and not (got and got.get("image")):
                    got = artwork.stale_artist_photo(key) or got     # (the search failed: the kept one serves)
            cache[key] = got if got and got.get("image") else None
            if real_dir is not None and cache[key]:
                by_dir.setdefault(real_dir, cache[key])
        if cache[key]:
            prop.artist_photo = dict(cache[key], artist=who, artist_sort=names[1:])

    def _add_front(self, prop: planmod.Proposal):
        if not self.profile["artwork"]["enabled"] or prop.status != "identified" or not prop.targets:
            return
        t = prop.targets[0]
        ids = {"release_mbid": (t.get("musicbrainz_albumid") or [""])[0],
               "rg_mbid": (t.get("musicbrainz_releasegroupid") or [""])[0],
               "artist_mbid": "; ".join(t.get("musicbrainz_albumartistid") or []),
               "discogs_release_id": (t.get("discogs_release_id") or [""])[0],
               # (a Partial album: the Discogs master's cover, as the release group's at the CAA)
               "discogs_master_id": (t.get("discogs_master_id") or [""])[0],
               # (a Partial album from the web: the cover its web album shows)
               "web_cover": getattr(prop, "web_cover", "") or ""}
        if not any(ids.values()):
            return
        try:
            import artwork
            folder, files, ours = self._art_view(prop)
            small = artwork.small_covers(folder, files, self.profile, ours=ours)
            # (the album stays where it is judged: tagged in place, or a copy profile's copies)
            stays = self.profile["operation"] == "in_place" or str(folder) != str(prop.source_dir)
            if not artwork.needs_art(folder, files, self.profile, small=small, stays=stays):
                return                        # every track and the folder have a cover: nothing to look for
            if self._art is None:
                self._art = artwork.chain(self.profile, ex.STATE_DIR / "staging" / self.job, self.http,
                                          self.token, self.log)
                self._note_art_keys()
            chain = self._art
            if ids["web_cover"]:
                chain = list(self._art) + [_web_cover_provider(self._art[-1] if self._art else None,
                                                               ex.STATE_DIR / "staging" / self.job)]
            # the album's own best cover: used as it is when large enough (no lookup), enlarged when
            # nothing larger is found; and never a generated cover over it
            own = artwork.own_cover(small, ex.STATE_DIR / "staging" / self.job) if small["owns"] else None
            got = artwork.find_front(chain, prop.source_dir, ids, (t.get("albumartist") or [""])[0],
                                     (t.get("album") or [""])[0], self.log,
                                     files=getattr(prop, "group_files", None) or prop.files, own=own,
                                     keep=bool(small["owns"]) or artwork.folder_cover(folder) is not None)
            if got and got.get("front") and artwork.has_small(small):
                # what the larger cover replaces (artwork.replace "larger_only"); backed up, undoable
                got["replace"] = {"file": str(small["file"][0]) if small.get("file") else None,
                                  "embedded": sorted(small.get("embedded") or {})}
        except Exception as exc:
            got = {"note": f"artwork: {exc}"}
        if got and got.get("front"):
            prop.artwork = got
        elif got and got.get("note"):
            prop.why = list(prop.why) + [f"no cover: {got['note']}"]

    def _art_view(self, prop):
        """Where the album's covers are judged: (folder, the tracks TagMender writes, every file
        of the album as found). For a copy profile whose copies exist already, the copies (what
        the library has; the source is never changed); else the album itself."""
        own = list(getattr(prop, "group_files", None) or prop.files)
        dest = self.profile.destination_for(prop.files) if hasattr(self.profile, "destination_for") \
            else self.profile["destination"]
        if self.profile["operation"] != "copy" or not dest:
            return prop.source_dir, list(prop.files), own
        copies = []
        for f in prop.files:                  # (files never copied - another format, skipped - do not count)
            c = [x for x in planmod.copies_of(f, under=dest) if Path(x).is_file()]
            if c:
                copies.append(Path(c[0]))
        if not copies:
            return prop.source_dir, list(prop.files), own
        folder = Path(os.path.commonpath([str(c.parent) for c in copies]))
        if is_disc_dir(folder):
            folder = folder.parent
        return folder, copies, copies

    # ---- everything ---------------------------------------------------------
    def apply_level(self, prop: planmod.Proposal):
        """Basic, Enthusiast or Audiophile (levels.py): the Audiophile measurements are added
        (to Partial albums too), then each file's tags are cut to what the profile's level
        writes (a Partial album's to the level's PARTIAL_FIELDS)."""
        import levels
        if levels.items(self.profile) and prop.status == "identified":
            if getattr(self, "_analysis", None) is None:
                self._analysis = levels.Cache(ex.STATE_DIR / "analysis.db")
            try:
                prop.why = list(prop.why or []) + levels.audiophile(prop, self.profile, self.http,
                                                                     self._analysis, self.log)
            except Exception as exc:                          # measurements never block tagging
                self.log.warning("audiophile measurements for %s failed: %s", prop.source_dir, exc)
                prop.why = list(prop.why or []) + [f"audiophile measurements failed: {exc}"]
        # (the release's every field, for the tagger scripts the plan runs: Picard's scripts see
        # them all, whatever the level then writes)
        if prop.status == "identified" and getattr(prop, "suspect_lossy", "") and \
                self.profile.get("quality_action") == "move" and self.profile.get("operation") != "copy":
            # (on a copy profile nothing is moved: "move" holds the album, as "hold" does - plan)
            # (a lossless album that looks converted from lossy: set aside, untagged)
            why = f"looks converted from lossy ({prop.suspect_lossy}); moved aside for you to check"
            prop.status, prop.tier, prop.reason, prop.reason_codes = "unresolved", "unresolved", why, ["other"]
            prop.targets = [{} for _ in prop.files]
            prop.quality_move = True
        if prop.status == "identified":
            files = list(prop.files or [])
            prop.targets = [own_tag_choices(t, self.profile, files[i] if len(files) == len(prop.targets or []) else None)
                            for i, t in enumerate(prop.targets or [])]
            if album_artist.enabled(self.profile):
                # NAM-1 (the lead artist alone as album artist: album_artist.py; a band's members
                # once each). A stand-in engine without the band look-ups (or without http) still
                # takes the lead artist from the credit, with no MusicBrainz band questions.
                prop.targets = album_artist.apply(prop.targets, self.profile,
                                                  getattr(self, "_band_members", None),
                                                  getattr(self, "_discogs_band_members", None),
                                                  getattr(self, "_band_ids", None))
        prop.full_targets = [dict(t) for t in prop.targets or []]
        prop.targets = [levels.restrict(t, self.profile, tier=prop.tier) for t in prop.targets or []]
        if getattr(prop, "noted_set", False):
            # DSC-20: a set its own notes list keeps each part's disc subtitle (its folder's own name,
            # from your copy) though it is Partial - where the level writes one
            for t, full in zip(prop.targets, prop.full_targets):
                if full.get("discsubtitle"):
                    t.update(levels.restrict({"discsubtitle": full["discsubtitle"]}, self.profile))
                # (and the compilation flags it removes, where the level writes the flag)
                gone = [x for x in full.get("~remove") or () if str(x).lower() in ("compilation",)
                        + compilations.EXTRA_FLAGS]
                if gone and levels.restrict({"compilation": ["1"]}, self.profile).get("compilation"):
                    t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + gone))
        if prop.status == "identified" and getattr(prop, "one_release_folders", None) and \
                len(prop.files or []) == len(prop.targets or []):
            # DSC-11: each album folder of the joined album takes the mark of its own copy (its
            # SACD layers' rip "HD Audio", the CD layer's rip none), as planned alone
            files, out = [str(f) for f in prop.files], list(prop.targets)
            for top, mine in zip(prop.one_release_folders, getattr(prop, "one_release_files", None) or ()):
                mine = set(map(str, mine))
                at = [i for i, f in enumerate(files) if f in mine]
                got = marks.apply([out[i] for i in at], [files[i] for i in at], top, self.profile,
                                  [prop.full_targets[i] for i in at], getattr(prop, "copy_media", "") == "vinyl")
                for i, t in zip(at, got):
                    out[i] = t
            prop.targets = out
        elif prop.status == "identified":
            prop.targets = marks.apply(prop.targets, prop.files, prop.source_dir, self.profile,
                                       prop.full_targets, getattr(prop, "copy_media", "") == "vinyl")

    def _band_members(self, mbid):
        """album_artist.band_members, asked once per artist in this run."""
        memo = self.__dict__.setdefault("_members_memo", {})
        if mbid not in memo:
            # (Sources without MusicBrainz: never asked - SRC-1)
            asks = self.http is not None and getattr(self, "use_mb", True)
            memo[mbid] = album_artist.band_members(self.http, mbid, self.log) if asks else None
        return memo[mbid]

    def _discogs_band_members(self, dgid):
        """album_artist.discogs_members, asked once per artist in this run (only when the
        profile asks Discogs)."""
        memo = self.__dict__.setdefault("_dg_members_memo", {})
        if dgid not in memo:
            asks = self.http is not None and companions.discogs_on() and \
                bool(((self.profile.get("providers") or {}).get("discogs") or {}).get("enabled", True))
            memo[dgid] = album_artist.discogs_members(self.http, dgid, self.log) if asks else album_artist.NOT_ASKED
        return memo[dgid]

    def _band_ids(self, name, mbid):
        """album_artist.choose's find_ids: (MusicBrainz ID, Discogs ID) of the band NAME - its
        MusicBrainz entry (MBID, or the one artist of that name) and the Discogs artist it links
        to - asked once per band in this run."""
        memo = self.__dict__.setdefault("_band_ids_memo", {})
        key = (album_artist.fold(name), mbid or "")
        if key not in memo:
            asks = self.http is not None and getattr(self, "use_mb", True)    # (SRC-1: as above)
            found = mbid or (album_artist.artist_named(self.http, name, self.log) if asks else "")
            memo[key] = (found, album_artist.linked_discogs(self.http, found, self.log) if found and asks else "")
        return memo[key]

    def proposals(self, path, progress=None, cancel=None, only=None):
        """The albums in PATH, each identified; only: the group_key()s of the albums to look up
        (List first's Look Up), the others left out."""
        start = time.monotonic()
        with stagetimes.album() as secs:
            # (PRF-4: a look-up of some albums reads only the folders holding them)
            groups = _albums_of_keys(self, path, only) if only is not None and self._own_scan() else self.albums_in(path)
        took = time.monotonic() - start
        log = self._logger()
        if took >= 0.1:                           # (PRF-1: a scan the look-up waited for; plan_each's later ones are remembered)
            log.info("timing scan %s: %d albums in %.1f s (tags %.1f s)", path, len(groups), took,
                          secs.get("tags", 0.0))
        per_folder = {}
        for g in groups:
            k = os.path.realpath(str(g.folder))
            per_folder[k] = per_folder.get(k, 0) + 1
        if only is not None:
            # (DSC-10: an album of sibling folders is looked up with its siblings, each planned
            # under its own key - a joined set's row looked up again when it no longer joins
            # gives every folder's row back)
            asked = {id(g) for g in groups if group_key(g.folder, g.files) in only}
            # (an album changed since it was listed - a track added, one renamed: its key is no
            # album's now. Its folder's album that no row of this look-up is listed as - when
            # exactly one is left - is looked up in its place, under the key its row was listed
            # with; an album another row is listed as is that row's, never taken. plan_each tells
            # the keys of all its rows: _listed_keys, and the app every row of its list's)
            have = {group_key(g.folder, g.files) for g in groups}
            claimed = set(only) | set(getattr(self, "_listed_keys", None) or ())
            self.kept_rows = {}
            changed = {}
            for k in only:
                if k and k not in have:
                    changed.setdefault(k.split("|", 1)[0], []).append(k)
            listed_as = {}
            for folder, stale in changed.items():
                free = [g for g in groups if os.path.realpath(str(g.folder)) == folder
                        and group_key(g.folder, g.files) not in claimed]
                if len(stale) == 1 and len(free) == 1:
                    asked.add(id(free[0]))
                    listed_as[id(free[0])] = stale[0]
                elif os.path.isdir(folder):
                    # (which album is its row's cannot be told: the row stays as listed, saying
                    # so - never left out of the plan, which takes it off the list)
                    self.kept_rows.update({k: CHANGED_SINCE_LISTED for k in stale})
            asked |= {id(m) for g in groups if id(g) in asked for m in getattr(g, "siblings", None) or ()}
            groups = [g for g in groups if id(g) in asked]
        out, told = [], set()
        self.reached = set()                      # the group_key()s looked up (a run cancelled: not all)
        self._cancel = cancel                     # (LKP-1: a worker waiting for a set another works out)
        for i, g in enumerate(groups):
            if cancel and cancel():
                break
            if progress:
                progress(i, len(groups), str(g.folder))
            # (the album as found and listed: every disc or version it is planned as keeps it,
            # so a later Look Up or Refresh of those rows asks for this album again)
            key = group_key(g.folder, g.files)
            if only is not None:
                key = listed_as.get(id(g), key)
            start = time.monotonic()
            try:
                # PRF-1: where the album's time went, one line in the log (stagetimes)
                # (SPD-2: the album's files and tags read once for its identification, artwork
                # and level, not once per step - a file changed meanwhile is read again)
                with stagetimes.album() as secs, ex.meta_memo(), tagio.reading():
                    try:
                        self._alone = per_folder[os.path.realpath(str(g.folder))] == 1   # (a folder's only album?)
                        for p in self.identify_all(g):           # (each disc of _per_disc as an album)
                            if id(p) in told:
                                continue                         # (DSC-10: a set's one album, found by each of its folders)
                            told.add(id(p))
                            self.add_artwork(p)
                            self.apply_level(p)
                            # (DSC-10: a set's album is its first folder's, whichever folder found it)
                            p.group_key = getattr(p, "set_key", None) or key
                            out.append(p)
                    finally:
                        log.info("%s", stagetimes.line(g.folder, time.monotonic() - start, secs))
            except LookupCancelled:                           # (cancelled while it waited: not reached)
                break
            except Exception as exc:                          # one bad album never stops the run
                log.exception("identifying %s failed", g.folder)
                # (nothing of it is written, moved or marked: an Unresolved row saying so)
                p = planmod.Proposal(source_dir=str(g.folder), files=[], status="unresolved",
                                     reason=f"could not be looked up: {_short(exc)} (see log)",
                                     reason_codes=["lookup_failed"])
                p.group_key = key
                p.group_files = [str(f) for f in g.files]
                p.failed_row = True
                out.append(p)
            self.reached.add(key)
        return out

    def listing(self, path, within=None, meta=None, on_album=None, cancel=None) -> dict:
        """The albums PATH holds, not looked up yet (List first): a plan whose albums are
        "listed" - nothing is asked of any database and nothing can be applied. within: only
        the albums inside these folders (several folders dropped at once, listed under the folder
        that holds them) - only the folders they need are read (PRF-3). meta: a dict kept by the
        caller, in which the files' metadata is remembered for the next listing or look up
        (ex.meta_memo; what this listing did not read again, of the folders it read whole, is
        dropped from it). on_album(entry): told each album as soon as its folders are read
        (PRF-3), the same dict, in the same order, as the plan's "albums" list holds."""
        roots = [os.path.realpath(str(w)) for w in within or ()]
        albums, walked = [], []
        if self._own_scan():
            scan = _albums_iter(self, path, (), within if roots else None, walked)
        else:                                            # (a stand-in scan: its albums, all at once)
            def stand_in():                              # (run inside the meta_memo block below)
                yield from self.albums_in(path)
            scan = stand_in()
            walked.append(Path(os.path.abspath(Path(path).expanduser())))
        stopped, read_whole = False, []                  # (stopped: what was not read is not forgotten)
        with ex.meta_memo(meta, read_whole) if meta is not None else contextlib.nullcontext():
            for g in scan:
                if cancel is not None and cancel():
                    stopped = True                       # (LST-1: Cancel while the albums are found)
                    break
                here = os.path.realpath(str(g.folder)) if roots else ""
                if roots and not any(here == r or here.startswith(r.rstrip(os.sep) + os.sep) for r in roots):
                    continue
                files = sorted(str(f) for f in g.files)
                entry = {"source_dir": str(g.folder), "status": "listed", "label": "", "rule": None,
                         "identification": {"status": "listed"}, "release": {}, "files": [],
                         "companions": [], "artwork": None, "conflicts": [], "skipped": [], "notes": [],
                         "album_files": files, "key": group_key(g.folder, g.files)}
                albums.append(entry)
                if on_album is not None:
                    on_album(entry)
            if not stopped:
                read_whole.extend(walked)
        out = {"job": self.job, "profile": getattr(self.profile, "name", ""),
               "operation": self.profile["operation"], "listed": True, "albums": albums, "provider_notes": {}}
        if stopped:
            out["cancelled"] = True
        return out

    def plan(self, path, progress=None, cancel=None, only=None, meta=None) -> dict:
        """meta: a dict kept by the caller (see listing): files whose metadata it remembers, unchanged,
        are not opened again to find the albums (a plan of every album drops what it did not read)."""
        whole = [Path(os.path.abspath(Path(path).expanduser()))] if only is None else False
        self.__dict__.pop("_classical_memo", None)          # (CLS-2: asked anew each planning run)
        with ex.meta_memo(meta, whole) if meta is not None else contextlib.nullcontext():
            props = self.proposals(path, progress, cancel, **({"only": only} if only is not None else {}))
        # (your edits from the app's inspector, kept as you typed them: plan.apply_edits)
        p = planmod.build(props, self.profile, self.job, extra_roots=[Path(os.path.abspath(Path(path).expanduser()))],
                          edits=getattr(self, "edits", None), file_anyway=getattr(self, "file_anyway", None),
                          seed_claims=getattr(self, "seed_claims", None),
                          offer_file_anyway=getattr(self, "offer_file_anyway", False))
        with_keys(p["albums"], props)
        # (not kept in self.notes: those become every later album's provider errors)
        p["provider_notes"] = {**outage_notes(getattr(self, "http", None)), **getattr(self, "run_notes", {}), **self.notes}
        return p

    def plan_each(self, path, keys, emit, progress=None, cancel=None, meta=None, feed=None) -> int:
        """plan(PATH, only=KEYS) made an album at a time, KEYS in order: emit(key, plan) as soon
        as one album is identified (a folder split per version, or a set planned per disc, comes
        as several rows of one plan), then - the albums known together - emit(key, plan) again
        for each from ONE plan of them all, which is what Apply uses: exactly Engine.plan's (an
        album already in its place keeps it; a newcomer planned first never takes it). The
        folder is scanned once. progress(i, folder): album i (0-based) is being looked up.
        Cancelled: the albums not reached are not emitted; those reached are planned together.
        Returns how many albums were looked up.
        lookup_workers > 1: several albums at once (_plan_each_at_once), the same results.
        feed: a LookupFeed holding KEYS (LKP-1): the albums that join it while this runs are
        looked up too, as if given after KEYS (their i: their place in feed.keys), each as soon
        as a worker is free - so lookup_workers work from the start, even for one album.
        LKP-2: an album a look-up of another reached (a set's albums are looked up with their
        siblings) is not looked up again: it is given that look-up's answer for it."""
        given = feed is not None
        feed = feed if given else LookupFeed(keys)
        try:
            clones = self._thread_clones(self.lookup_workers if given else min(self.lookup_workers, len(keys)))
            if clones:
                return self._plan_each_at_once(path, keys, emit, clones, progress, cancel, meta, feed)
            return self._plan_each_in_turn(path, keys, emit, progress, cancel, meta, feed)
        finally:
            feed.close()                                 # (one asked now: the caller's, after)

    def _plan_each_in_turn(self, path, keys, emit, progress, cancel, meta, feed) -> int:
        """plan_each an album at a time, on this thread."""
        root = Path(os.path.abspath(Path(path).expanduser()))
        prev = self.__dict__.get("albums_in")
        # (PRF-4: only the folders holding the albums are read, once for them all)
        self.albums_in = _scan_of_feed(self, feed, {}, threading.Lock())

        def notes():
            return {**outage_notes(getattr(self, "http", None)), **getattr(self, "run_notes", {}), **self.notes}

        def planner():
            return planmod.Planner(self.profile, self.job, extra_roots=[root], edits=getattr(self, "edits", None),
                                   file_anyway=getattr(self, "file_anyway", None),
                                   seed_claims=feed.seed(getattr(self, "seed_claims", None)),
                          offer_file_anyway=getattr(self, "offer_file_anyway", False))
        done, kept = [], {}                              # (key, its proposals); rows kept as listed
        covered = {}                                     # (LKP-2: key -> the plan of the album that reached it)
        # (proposals: a changed album never takes another row's - this look-up's or, from the
        # app, any row of its list: listed_keys)
        self._listed_keys = set(keys) | set(getattr(self, "listed_keys", None) or ())
        try:
            while True:
                got = feed.take(cancel)
                if got is None:
                    break
                i, k = got
                try:
                    if k in covered:                     # (LKP-2: looked up already, with its set)
                        done.append((k, []))
                        emit(k, covered.pop(k))
                        continue
                    self._listed_keys.add(k)             # (LKP-1: one that joined)
                    try:
                        with ex.meta_memo(meta, False) if meta is not None else contextlib.nullcontext():
                            props = self.proposals(path, (lambda _i, _n, what, i=i: progress(i, what)) if progress
                                                   else None, cancel, only={k})
                    except Exception as exc:             # (one album's internal error: its row says so)
                        self.reached = set() if cancel and cancel() else {k}
                        props = _failed_album(k, exc, self._logger())
                    if k not in getattr(self, "reached", ()) and cancel and cancel():
                        break                            # (cancelled before it: its rows stay)
                    for q in props:                      # (as plan.build: absolute paths)
                        q.source_dir = os.path.abspath(os.path.expanduser(str(q.source_dir)))
                        q.files = [os.path.abspath(os.path.expanduser(str(f))) for f in q.files]
                    out, (props,) = _build_despite_gone(planner, [props], getattr(self, "log", None))   # (shown at once; replaced below)
                    done.append((k, props))
                    with_keys(out["albums"], props)
                    _keep_row(self, k, props, out, kept)
                    out["provider_notes"] = notes()
                    for r in set(getattr(self, "reached", ())) - {k} - set(covered):
                        covered[r] = _covered_plan(out, r)     # (taken before the caller has OUT)
                    emit(k, out)
                finally:
                    feed.done()
        finally:
            self.__dict__.pop("_listed_keys", None)
            if prev is not None:
                self.albums_in = prev
            else:
                self.__dict__.pop("albums_in", None)     # (the class's own again)
        if len(done) > 1:
            whole, groups = _build_despite_gone(planner, _once_each([ps for _k, ps in done]), getattr(self, "log", None))
            allp = [q for g in groups for q in g]
            with_keys(whole["albums"], allp)
            whole["provider_notes"] = notes()
            for k, ps in done:
                emit(k, dict(whole, albums=[a for a in whole["albums"] if a.get("key") == k] + kept.get(k, [])))
        return len(done)


    def _thread_clones(self, n) -> list:
        """n connections for n workers, or [] to work an album at a time (one album, or a stand-in
        Http that cannot be cloned). Made here: the base connection belongs to this thread."""
        if n < 2:
            return []
        make = getattr(self.http, "thread_clone", None)
        out = []
        for _i in range(n):
            c = make() if make else None
            if c is None:
                for x in out:
                    x.close_clone()
                return []
            out.append(c)
        return out

    def _plan_each_at_once(self, path, keys, emit, clones, progress, cancel, meta, feed) -> int:
        """plan_each with len(clones) albums looked up at the same time. An album's work belongs
        to one worker with its own Engine (an Engine holds the album it is on) and connection;
        the providers' pace and back-off are shared by the clones, so the requests per second
        do not change. Only this thread reports, and the plan of them all is made once, in the
        FEED's order (KEYS, then those that joined), as plan_each's."""
        root = Path(os.path.abspath(Path(path).expanduser()))
        found, found_lock = {}, threading.Lock()
        results = queue.SimpleQueue()
        failed = threading.Event()
        kept = {}                                        # (rows kept as listed: _keep_row)
        shared = SharedSets()                            # (LKP-1: each set of sibling albums once)
        # (LKP-2: key -> the plan of the album that reached it; and the keys a worker has taken)
        covered, covered_lock, taken_keys = {}, threading.Lock(), set()

        def planner(e):
            return planmod.Planner(e.profile, e.job, extra_roots=[root], edits=getattr(e, "edits", None),
                                   file_anyway=getattr(e, "file_anyway", None),
                                   seed_claims=feed.seed(getattr(e, "seed_claims", None)),
                                   offer_file_anyway=getattr(e, "offer_file_anyway", False))

        def notes(e):
            return {**getattr(e, "run_notes", {}), **e.notes}     # (outages: the clones' shared state, below)

        def one(e, i, k) -> bool:
            """Album K (i) looked up by worker engine E; False: cancelled before it."""
            with covered_lock:
                taken_keys.add(k)
                mine = covered.pop(k, None)
            if mine is not None:                         # (LKP-2: looked up already, with its set)
                results.put(("done", i, k, [], mine))
                return True
            e._listed_keys.add(k)                        # (LKP-1: one that joined)
            try:
                with ex.meta_memo(meta, False) if meta is not None else contextlib.nullcontext():
                    props = e.proposals(path, lambda _i, _n, what, i=i: results.put(("progress", i, what)),
                                        cancel, only={k})
            except Exception as exc:                     # (one album's internal error: its row says so)
                e.reached = set() if cancel and cancel() else {k}
                props = _failed_album(k, exc, e._logger())
            if k not in e.reached and cancel and cancel():
                return False                             # (cancelled before it: its rows stay)
            for q in props:
                q.source_dir = os.path.abspath(os.path.expanduser(str(q.source_dir)))
                q.files = [os.path.abspath(os.path.expanduser(str(f))) for f in q.files]
            out, (props,) = _build_despite_gone(lambda: planner(e), [props], e.log)
            with_keys(out["albums"], props)
            _keep_row(e, k, props, out, kept)
            out["provider_notes"] = notes(e)
            with covered_lock:
                for r in set(e.reached) - {k} - set(covered) - taken_keys:
                    covered[r] = _covered_plan(out, r)   # (taken before the coordinator has OUT)
            results.put(("done", i, k, props, out))
            return True

        def worker(clone):
            try:
                e = engine_for_thread(self.profile, http=clone, log=self.log, job=self.job, **self._made_with)
                for name in ("edits", "force", "file_anyway", "seed_claims", "offer_file_anyway"):
                    if name in self.__dict__:
                        setattr(e, name, self.__dict__[name])
                e._listed_keys = set(keys) | set(getattr(self, "listed_keys", None) or ())    # (as plan_each)
                e._shared_sets = shared                  # (a set of sibling albums worked out once)
                # (PRF-4: only the folders holding the albums are read, once for them all)
                e.albums_in = _scan_of_feed(e, feed, found, found_lock)
                while True:
                    # (LKP-1: the next album given, or one that joined; waits while another
                    # worker is on an album, as one may join meanwhile)
                    got = feed.take(lambda: failed.is_set() or bool(cancel and cancel()))
                    if got is None:
                        break
                    try:
                        if not one(e, *got):
                            break
                    finally:
                        feed.done()
            except BaseException as exc:                 # (reported, and raised, by the coordinator)
                failed.set()
                results.put(("failed", exc))
            finally:
                clone.close_clone()
                results.put(("ended",))
        threads = [threading.Thread(target=worker, args=(c,), name=f"look-up-{n}", daemon=True)
                   for n, c in enumerate(clones)]
        for t in threads:
            t.start()
        done, told, error, live = {}, {}, None, len(threads)
        while live:
            msg = results.get()
            if msg[0] == "ended":
                live -= 1
            elif msg[0] == "failed":
                error = error or msg[1]
            elif msg[0] == "progress":
                if progress:
                    progress(msg[1], msg[2])
            else:
                _kind, i, k, props, out = msg
                done[i] = (k, props)
                told.update(out["provider_notes"])       # (a note one worker's album gave stays shown)
                out["provider_notes"] = {**outage_notes(getattr(self, "http", None)), **told}
                emit(k, out)
        for t in threads:
            t.join()
        if error is not None:
            raise error
        self.reached = {d[0] for d in done.values()}
        if len(done) > 1:
            # (LKP-2: an album taken while another worker looked up its set - each found the set -
            # is planned once: _once_each. Every look-up's albums are kept - a Cancel can stop the
            # first to reach a set before it reached all of it, the other having reached the rest)
            whole, groups = _build_despite_gone(lambda: planner(self), _once_each([done[i][1] for i in sorted(done)]),
                                                getattr(self, "log", None))
            allp = [q for g in groups for q in g]
            with_keys(whole["albums"], allp)
            whole["provider_notes"] = {**outage_notes(getattr(self, "http", None)), **notes(self), **told}
            for i in sorted(done):
                k = done[i][0]
                emit(k, dict(whole, albums=[a for a in whole["albums"] if a.get("key") == k] + kept.get(k, [])))
        return len(done)


# albums looked up at once: enough to use the waiting on scans, images and files, few enough
# for a home machine and a network share (the providers' pace is shared and does not change).
# LKP-3 (owner, 2026-12-14: "only three lookups at a time, can we increase it?"): 6, was 3
LOOKUP_WORKERS = 6


class LookupSlots:
    """LKP-1: the albums one look-up has in hand at once, in all its plan_each runs (one per
    folder its albums are read from, and one for each folder an album added meanwhile is read
    from): at most N. A worker waiting for a slot gets it in the order it asked (a folder that
    joined starts as soon as one album of the others is done, never behind all of them).
    Thread-safe."""

    def __init__(self, n=None):
        self._free = max(1, int(n if n is not None else LOOKUP_WORKERS))
        self._waiting = collections.deque()
        self._lock = threading.Lock()

    def try_take(self, token) -> bool:
        """A slot for TOKEN (one ask: kept in line until it is given one, or withdraw())."""
        with self._lock:
            if token not in self._waiting:
                self._waiting.append(token)
            if self._free > 0 and self._waiting[0] is token:
                self._waiting.popleft()
                self._free -= 1
                return True
            return False

    def withdraw(self, token):
        with self._lock:
            try:
                self._waiting.remove(token)
            except ValueError:
                pass

    def give_back(self):
        with self._lock:
            self._free += 1


class LookupCancelled(Exception):
    """The look-up was cancelled while this worker waited for a set another worker works out
    (SharedSets): the album is not reached - its row stays as it was."""


def _set_copy(got):
    """A copy of a set's answer (Engine._release_set) for one worker: its Proposals copied, the
    exceptions of albums that failed shared as they are (an exception is not copied: some take
    other arguments than their message - ProviderUnavailable)."""
    errors = {id(v): v for v in (got.get("own") or {}).values() if isinstance(v, BaseException)}
    return copy.deepcopy(got, dict(errors))


class SharedSets:
    """LKP-1 / DSC-10 / DSC-11: the sets of sibling albums one plan_each works out (Engine
    _release_set), shared by its workers: a set is worked out once, by the worker that asks
    first, as a look-up of one worker or the command line's plan works it out. A worker asking
    for a set another is working out waits for it, then takes a copy of it (each worker's own
    Proposals: it adds their artwork and levels on its own). One whose working out raised, or
    whose answer cannot be copied, is worked out by each worker that asks, as before. A worker
    cancelled while it waits stops (LookupCancelled). Thread-safe."""

    WAIT = 0.2                                   # seconds between looks at the cancel flag

    def __init__(self):
        self._done, self._busy, self._own = {}, {}, set()
        self._lock = threading.Lock()

    def work_out(self, key, make, cancel=None):
        """make(): the set KEY worked out - here, or a copy of what another worker made of it."""
        while True:
            with self._lock:
                if key in self._done:
                    return _set_copy(self._done[key])
                if key in self._own:             # (its answer could not be shared: each its own)
                    break
                ev = self._busy.get(key)
                if ev is None:
                    ev = self._busy[key] = threading.Event()
                    break
            while not ev.wait(self.WAIT):        # (another worker's: always ended, below)
                if cancel is not None and cancel():
                    raise LookupCancelled(key)
        if key in self._own:
            return make()
        try:
            got = make()
            try:
                snap = _set_copy(got)            # (taken before this worker changes its own)
            except Exception:
                snap = None
            with self._lock:
                if snap is None:
                    self._own.add(key)
                else:
                    self._done[key] = snap
            return got
        finally:
            with self._lock:
                self._busy.pop(key, None)
            ev.set()


class LookupFeed:
    """LKP-1: the albums (keys) of one plan_each, which more can join while it runs: an album
    asked for meanwhile, of the same profile, sources and folder, starts as soon as a worker is
    free rather than when the whole look-up ends. Thread-safe. Albums join it until it is closed:
    by plan_each when every album given is done and no worker is busy (one added then is the
    caller's to look up after), or by close(), or on Cancel. keys: every album given, in the
    order given (an album's index here is its i in progress(i, folder)). slots: a LookupSlots
    shared with the look-up's other feeds - an album is taken only with a slot, given back when
    it is done (None: as many at once as plan_each has workers)."""

    def __init__(self, keys=(), slots=None):
        self.keys = list(keys)
        self._next = 0                                   # (the first album not yet taken)
        self._busy = 0                                   # (albums taken, not yet done)
        self._closed = False
        self._dropped = set()                            # (ids of seed claims no longer the others')
        self._cond = threading.Condition()
        self._slots = slots

    def add(self, keys, drop_claims=()) -> bool:
        """KEYS join the look-up (in order), unless it is closed: False, and none joins.
        drop_claims: the MOV-4 seed claims of their rows as listed (Engine.seed_claims holds
        the rows not looked up: these now are)."""
        with self._cond:
            if self._closed:
                return False
            self.keys += [k for k in keys if k not in self.keys]
            self._dropped |= {id(c) for c in drop_claims}
            self._cond.notify_all()
            return True

    def take(self, stop=None):
        """(i, key) of the next album to look up, waiting while a worker is still on an album
        (more may join meanwhile); None: every album done, or STOP() (cancelled, a worker
        failed) - closed then. The album taken is the caller's until done()."""
        token = object()                                 # (this ask's place in the slots' line)
        with self._cond:
            try:
                while True:
                    if stop is not None and stop():
                        self._closed = True
                        self._cond.notify_all()
                        return None
                    if self._next < len(self.keys):
                        if self._slots is not None and not self._slots.try_take(token):
                            self._cond.wait(0.05)        # (another folder's album holds it: asked again)
                            continue
                        i = self._next
                        self._next += 1
                        self._busy += 1
                        token = None                     # (its slot is the album's now: done() gives it back)
                        return i, self.keys[i]
                    if self._closed or not self._busy:
                        self._closed = True              # (nothing more can come: no one adds now)
                        self._cond.notify_all()
                        return None
                    if self._slots is not None:
                        self._slots.withdraw(token)      # (no album to take: not in line meanwhile)
                    self._cond.wait(0.1)                 # (STOP is a question, not a signal: asked again)
            finally:
                if token is not None and self._slots is not None:
                    self._slots.withdraw(token)

    def known(self) -> list:
        """Every album given so far, in order."""
        with self._cond:
            return list(self.keys)

    def taken(self) -> list:
        """The albums a worker has started, in order."""
        with self._cond:
            return self.keys[:self._next]

    def done(self):
        """The album last taken is done (looked up, failed, or left at Cancel)."""
        with self._cond:
            self._busy -= 1
            self._cond.notify_all()
        if self._slots is not None:
            self._slots.give_back()

    def close(self) -> list:
        """No album joins any more; returns those added and never taken."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            return self.keys[self._next:]

    def seed(self, claims):
        """CLAIMS (Engine.seed_claims) without those of the albums that joined."""
        with self._cond:
            dropped = set(self._dropped)
        return [c for c in claims or () if id(c) not in dropped] if dropped else claims


def _scan_of_feed(e, feed, found, lock):
    """E.albums_in for plan_each: a folder scanned once for the albums of FEED (PRF-4: only the
    folders holding them; FOUND, under LOCK, shared by the workers), and again, for them all,
    only when albums have joined since (LKP-1) - the scan a look-up of them all would make."""
    own, base = e._own_scan(), e.albums_in

    def albums_in(p, skip=()):
        k = (str(p), tuple(sorted(str(x) for x in skip)))
        with lock:
            now = frozenset(feed.known()) if own else frozenset()
            if k not in found or not now <= found[k][0]:
                # (the engine's own scan: never base when it is its own - see _albums_of_keys)
                found[k] = (now, _albums_of_keys(e, p, now, skip) if own else base(p, skip))
            return list(found[k][1])
    return albums_in


_ALBUMS_IN = Engine.albums_in                  # (the engine's own scan: Engine._own_scan)
_MAKING = threading.Lock()


def engine_for_thread(*args, **kw) -> "Engine":
    """An Engine made while other threads make theirs (loading its plugin is not thread-safe)."""
    with _MAKING:
        return Engine(*args, **kw)


def _once_each(groups) -> list:
    """Each album's proposals once (DSC-10: a set's one album is what each of its folders'
    look-ups found - in a plan of them all, it is planned once). LKP-2: a row planned with no
    files (an album whose look-up failed) that another album's look-up gave already - two
    workers each found its set - once too; one look-up's own rows are all kept."""
    seen, rows, out = set(), set(), []
    for ps in groups:
        mine, theirs = [], set()
        for q in ps:
            if not q.files:
                r = (os.path.realpath(str(q.source_dir)), getattr(q, "group_key", None),
                     tuple(sorted(map(str, getattr(q, "group_files", None) or ()))))
                if r in rows:
                    continue
                theirs.add(r)
                mine.append(q)
                continue
            k = (os.path.realpath(str(q.source_dir)), tuple(sorted(os.path.realpath(str(f)) for f in q.files)))
            if k in seen:
                continue
            seen.add(k)
            mine.append(q)
        rows |= theirs
        out.append(mine)
    return out


def _twin_unchecked(album, cand, cfg) -> bool:
    """PAR-2: the release the other database links to the one established cannot speak against
    the files: it lists no track lengths, and every file is titled and is one of its tracks in
    order, by title (its artist and title the album's). One listing lengths that disagree, or
    other tracks, still refuses the album (BTBAM - The Silent Circus)."""
    files, ct = album.get("tracks") or [], cand.get("tracks") or []
    if not files or not ct or any((t.get("secs") or 0) > 0 for t in ct) or not all(f.get("title") for f in files):
        return False
    if mc.artist_sim(album.get("artist") or "", cand.get("artist") or "") < cfg["auto_min_artist"] or \
            mc.title_sim(album.get("title") or "", cand.get("title") or "") < cfg["auto_min_title"]:
        return False
    pairs = mc.track_map(album, cand, cfg)
    return len(pairs) == len(files) and all(mc.track_titles_agree(files[i]["title"], ct[j].get("title"))
                                            for i, j in pairs)


def group_key(folder, files) -> str:
    """One album of a folder, as List first names it: its folder and its files. Each folder's
    real path is found once, a file's own only when it is a link (SPD-6: realpath of every file
    asked each part of its path again - 7 round trips a file over a network share)."""
    parents = {}

    def real(f):
        f = str(f)
        if os.path.islink(f):
            return os.path.realpath(f)
        head, tail = os.path.split(f)
        if head not in parents:
            parents[head] = os.path.realpath(head)
        return os.path.join(parents[head], tail)
    return "|".join([os.path.realpath(str(folder))] + sorted(real(f) for f in files))


LOOKUP_FAILED = "could not be looked up: internal error (see log)"
FOLDER_UNREAD = "could not be looked up: folder could not be read (see log)"
CHANGED_SINCE_LISTED = "changed since it was listed: add its folder again"


def _short(exc, most=120) -> str:
    """An error in a few words for a row's reason (the log has it whole)."""
    words = (str(exc).strip().splitlines() or [""])[0].strip() or type(exc).__name__
    return words if len(words) <= most else words[:most - 1].rstrip() + "…"


def _covered_plan(out, key) -> dict:
    """LKP-2: the plan plan_each gives album KEY when a look-up of another album of it reached it
    (OUT: that look-up's plan) - a set's album is looked up with its sibling albums
    (Engine.proposals), so each of them was looked up then: its own entries of OUT (none, when it
    is in the joined album), never the set worked out again for each of its albums (52 album
    folders of one box: the box's 418 files planned 52 times, half an hour)."""
    return dict(out, albums=[copy.deepcopy(a) for a in out.get("albums") or () if a.get("key") == key])


def _keep_row(e, key, props, out, kept):
    """A row whose album changed since it was listed, when which of its folder's albums is its
    own cannot be told (Engine.proposals' kept_rows): it stays in OUT as listed, saying so -
    nothing of it can be applied, and it is not taken off the list."""
    note = (getattr(e, "kept_rows", None) or {}).get(key)
    if not note or props:
        return
    parts = key.split("|")
    row = {"source_dir": parts[0], "status": "listed", "label": "", "rule": None,
           "identification": {"status": "listed", "reason": note}, "release": {}, "files": [],
           "companions": [], "artwork": None, "conflicts": [], "skipped": [], "notes": [note],
           "album_files": parts[1:], "key": key, "changed_since_listed": True}
    out["albums"] = list(out.get("albums") or []) + [row]
    kept[key] = [row]


def _failed_album(key, exc, log=None, props=None) -> list:
    """The album of KEY (or the proposals PROPS of one album), after an error while it was
    looked up or planned: a row saying so, Unresolved - "could not be looked up: internal error
    (see log)", or "... folder could not be read" when its folder could not be read - the error
    logged with its traceback. Planned with no files: nothing of it is written, moved or marked,
    and Apply has nothing to do for it; its row's key and files are kept (with_keys)."""
    why = FOLDER_UNREAD if isinstance(exc, OSError) else LOOKUP_FAILED
    if log is not None:
        log.error("looking up %s failed (%s): %s: %s", (key or "").split("|", 1)[0] or
                  (str(props[0].source_dir) if props else "?"), why, type(exc).__name__, exc, exc_info=exc)
    if not props:
        parts = (key or "").split("|")
        props = [planmod.Proposal(source_dir=parts[0], files=parts[1:], status="unresolved", reason="")]
    out = []
    for q in props:
        p = planmod.Proposal(source_dir=str(q.source_dir), files=[], status="unresolved", reason=why,
                             reason_codes=["lookup_failed"])
        p.group_key = getattr(q, "group_key", None) or key
        p.group_files = [str(f) for f in getattr(q, "group_files", None) or q.files]
        p.failed_row = True
        out.append(p)
    return out


def _culprit(planner, groups):
    """The album (its index in GROUPS) whose planning raised: one that fails planned alone, else
    the last of the shortest run of them, from the first, that fails planned together (found
    by halving: a few plans, not one per album). None when none is found."""
    if len(groups) == 1:
        return 0
    for i, g in enumerate(groups):
        try:
            planner().build(list(g))
        except Exception:
            return i

    def fails(n):
        try:
            planner().build([q for g in groups[:n] for q in g])
            return False
        except Exception:
            return True
    lo, hi = 2, len(groups)
    if not fails(hi):
        return None
    while lo < hi:
        mid = (lo + hi) // 2
        if fails(mid):
            hi = mid
        else:
            lo = mid + 1
    return hi - 1


def _build_despite_gone(planner, groups, log=None) -> tuple:
    """(the plan of these albums, the albums as planned). groups: each album's proposals. An album
    a file of which cannot be read while it is planned (a network share that lost it for a moment, a
    folder moved away) becomes a row saying so, as one that failed being identified does
    (Engine.proposals: one bad album never stops the run); the others are planned."""
    groups = [list(g) for g in groups]
    for _try in range(sum(len(q.files) + 1 for g in groups for q in g)):
        try:
            return _unresolved_rows(planner().build([q for g in groups for q in g]), groups), groups
        except OSError as exc:
            where = str(exc.filename or "")
            spots = [(g, i) for g in groups for i in range(len(g)) if g[i].files]
            inside = [(g, i) for g, i in spots if where and (where == str(g[i].source_dir)
                      or where.startswith(str(g[i].source_dir) + os.sep))]
            hit = next(((g, i) for g, i in spots if where in map(str, g[i].files)), None) or \
                max(inside, key=lambda x: len(str(x[0][x[1]].source_dir)), default=None)
            if hit is None:
                raise
            g, i = hit
            q = g[i]
            if log:
                log.warning("planning %s failed: %s", q.source_dir, exc)
            # (no files: nothing of it is tagged, moved or marked on what was seen of it for a moment)
            p = planmod.Proposal(source_dir=str(q.source_dir), files=[], status="unresolved",
                                 reason=f"error: {exc}", reason_codes=["other"])
            p.group_key = getattr(q, "group_key", None)
            p.group_files = [str(f) for f in getattr(q, "group_files", None) or q.files]      # (its row's key: with_keys)
            g[i] = p
        except Exception as exc:
            # (an internal error planning one album: that album's rows say so, the others are
            # planned. Out of memory: never planned again to find which - only one album's is)
            if isinstance(exc, MemoryError) and len(groups) > 1:
                raise
            bad = _culprit(planner, groups)
            if bad is None or all(getattr(q, "failed_row", False) for q in groups[bad]):
                raise
            groups[bad] = _failed_album(None, exc, log, props=groups[bad])
    return _unresolved_rows(planner().build([q for g in groups for q in g]), groups), groups


def _unresolved_rows(plan, groups=()) -> dict:
    """An album that could not be looked up (reason code lookup_failed: _failed_album, Engine.
    proposals' error), planned with no files, is Unresolved saying why - not Skipped, as an
    album with nothing to do is. Told by its code, whatever the length of its words."""
    import reasons
    for a in plan.get("albums") or []:
        ident = a.get("identification") or {}
        codes = set(ident.get("reason_codes") or ()) | set(reasons.parse(ident.get("reason") or "")[0])
        if a.get("status") == "skipped" and not a.get("files") and "lookup_failed" in codes:
            a["status"], a["label"] = "unresolved", "Unresolved"
    return plan


def with_keys(entries, props):
    """Each plan entry's "key": the group_key() of the album it was found as (Engine.proposals'
    group_key), also for a set planned as a row per disc or a folder split per version - whose
    own folder and files are not the album's. Overview's Look Up and Refresh send these keys."""
    of = {}
    for q in props:
        k = getattr(q, "group_key", None)
        if k:
            for f in list(q.files or []) + list(getattr(q, "group_files", None) or []):
                of.setdefault(str(f), k)
            if not q.files:                              # (planned with none: _build_despite_gone)
                of.setdefault(str(q.source_dir), k)
    for a in entries:
        if a.get("key"):
            continue
        k = next((of[str(f)] for f in list(a.get("album_files") or []) +
                  [fe.get("src") for fe in a.get("files") or [] if isinstance(fe, dict)] + [a.get("source_dir")]
                  if str(f) in of), None)
        if k:
            a["key"] = k


# A review or a "no match" may still have an established album (an error is retried instead)
PARTIAL_FROM = ("review", "nomatch")
# a MusicBrainz release's own data, left out before its tags are made for a Partial album
_MB_PRESSING_KEYS = ("relations", "barcode", "asin", "label-info", "country", "release-events", "status",
                     "text-representation", "date", "disambiguation", "annotation", "packaging",
                     "genres", "tags", "user-genres", "user-tags")
# a release's album artist fields (left out when the pressings' credits are not shown to agree)
_ALBUM_ARTIST_KEYS = ("musicbrainz_albumartistid", "albumartist", "albumartists", "albumartistsort",
                      "~albumartists", "~albumartistcomment", "~albumartists_sort", "~albumartists_countries",
                      "~albumartists_comments")
# a track's names (kept when its recording is not the same on every pressing; compared themselves)
_TRACK_NAMES = {"title", "artist", "artists", "artistsort", "musicbrainz_artistid", "~recordingtitle",
                "~artists_sort", "~artists_countries", "~artists_comments", "~artistcomment"}
_ALT = re.compile(r"^(mb|discogs):(\S+) ([\d.]+)(?:\s|$)")
# pool candidates tried, best score first, as the album's anchor (each one is a lookup)
_ANCHOR_TRIES = 20
# a file the album's releases do not have (a bonus track): only what every track of it shares
_ALBUM_LEVEL = {"album", "albumartist", "albumartists", "albumartistsort", "musicbrainz_albumartistid",
                "musicbrainz_releasegroupid", "originaldate", "originalyear", "date", "genre", "releasetype",
                "compilation", "~releasegroup", "~primaryreleasetype", "~secondaryreleasetype",
                "~releasegroup_firstreleasedate", "~albumartists", "~albumartistcomment"}
# what claims one recording (left out of a match by titles: the audio is not shown to be it)
_RECORDING_CLAIMS = {"musicbrainz_recordingid", "isrc", "engineer", "mixer", "producer", "remixer",
                     "~recordingcomment", "~recording_firstreleasedate"}


# a folder of restored or remastered audio ("[Restored]", "[RM]", "Remastered", "RMX"): another
# master than the release's, so its ISRCs (which name one master's recording) are not the files'
_RESTORED = re.compile(r"[\[(](?:restored|rm)[\])]|remaster|\brmx\b", re.I)


# The Sources setting and the IDs already in the files (engine.Engine.identify).
# What names one MusicBrainz release (its tracks and recordings as listed on it); the artist
# IDs name artists, whatever the release.
# (musicbrainz_trackid is the release track's ID, as tagio and Picard name it)
# (a preferred mode removes only these; the release group and recordings hold for every
# pressing of the album, and the disc ID is your copy's own, measured from it)
MB_RELEASE_TAGS = ("musicbrainz_albumid", "musicbrainz_trackid")
# never removed: what your CD itself measures, whichever database the tags come from
OWN_COPY_TAGS = ("musicbrainz_discid",)
# Discogs fields that are not one pressing's: its master, artists and styles
DG_ALBUM_TAGS = ("discogs_master_id", "discogs_artist_id", "discogs_albumartist_id", "discogs_style")


def _pressings_differ(pick, other, side, mb_links, discs=None) -> list:
    """TAG-3: what shows two releases of two databases are two pressings ([] when nothing
    does). A link between them (MusicBrainz's release linking the Discogs one, or the pick
    linking it) makes them one. Else: both list barcodes and share none; both list catalogue
    numbers and none agrees; both name their format and the families differ (CD, vinyl,
    digital, cassette); a MusicBrainz release linking only other Discogs releases than this
    one's; a Discogs release another MusicBrainz release than this one links; a MusicBrainz
    release whose disc IDs none fits your copy's own TOC (discs: Engine._disc_ids_differ). What either
    lacks is no evidence; a country alone is none (a CD made in the EU sold in the UK)."""
    if other.get("source") == "mb" and set(other.get("links") or ()) & side["discogs_release_id"]:
        return []
    if other.get("source") == "discogs" and (other.get("id") in (pick.get("links") or ()) or
                                             set(mb_links.get(other.get("id")) or ()) & side["musicbrainz_albumid"]):
        return []
    why = []
    a, b = set(pick.get("barcodes") or ()), set(other.get("barcodes") or ())
    if a and b and not a & b:
        why.append(f"barcode {', '.join(sorted(b))}, not {', '.join(sorted(a))}")
    if pick.get("catnos") and other.get("catnos") and not _catnos_agree(pick, other):
        why.append(f"catalogue number {', '.join(other['catnos']).upper()}, not {', '.join(pick['catnos']).upper()}")
    a, b = set(pick.get("formats") or ()), set(other.get("formats") or ())
    if a and b and not a & b:
        why.append(f"{'/'.join(sorted(b))}, not {'/'.join(sorted(a))}")
    if other.get("source") == "mb" and other.get("links"):
        why.append(f"MusicBrainz links it to Discogs {', '.join(other['links'])}")
    if other.get("source") == "discogs":
        by = [m for m in mb_links.get(other.get("id")) or () if m not in side["musicbrainz_albumid"]]
        if by:
            why.append(f"MusicBrainz's {', '.join(by)} links it")
    if not why and discs is not None and other.get("source") == "mb":
        # (asked last, and only then: it may cost a lookup - its disc IDs against your copy's TOC)
        w = discs()
        if w:
            why.append(w)
    return why


def _printed_on_copy(facts, text) -> bool:
    """TAG-3: one of this release's own numbers stands in your copy's print - a distinctive
    catalogue number by containment in the folded text, however spaced ("20 21276-9"), as the
    pick's are matched (pressing_clues); a barcode printed as one number (barcode_printed)."""
    if not text:
        return False
    hay = mc.norm_code(text)
    for c in facts.get("catnos") or ():
        digits = re.sub(r"\D", "", c)
        if ((len(c) >= 4 and re.search(r"[a-z]", c) and digits) or len(digits) >= 6) and c in hay:
            return True
    return any(mc.barcode_printed(text, b) for b in facts.get("barcodes") or ())


def _catnos_agree(a, b) -> bool:
    """TAG-3: two releases' catalogue numbers agree - as written (a range "SICP 10151~4" is
    "SICP 10151-4", catnos_agree) or normalised."""
    return bool(mc.catnos_agree(a.get("catnos_raw") or (), b.get("catnos_raw") or ())
                or mc.catnos_agree(a.get("catnos") or (), b.get("catnos") or ()))


def _pressings_value(field, values, facts) -> bool:
    """TAG-3: the file's value of a generic field is the losing pressing's own (its barcode,
    catalogue number, label, country, media family or year)."""
    vals = [str(v) for v in values or () if str(v).strip()]
    if not vals:
        return False
    if field == "barcode":
        return any(mc.barcode_key(v) in set(facts.get("barcodes") or ()) for v in vals)
    if field == "catalognumber":
        return bool(mc.catnos_agree(vals, facts.get("catnos_raw") or ())
                    or mc.catnos_agree([mc.norm_code(v) for v in vals], facts.get("catnos") or ()))
    if field == "label":
        # (a database's labels joined as one: "Mirage Records; Universal")
        theirs = {mc.fold(x) for x in re.split(r"\s*;\s*", str(facts.get("label") or "")) if x.strip()}
        return bool(theirs) and (all(mc.fold(v) in theirs for v in vals)
                                 or any(mc.fold(v) == mc.fold(facts["label"]) for v in vals))
    if field == "releasecountry":
        # (the code the Discogs plugin gives the country - "Egypt" is EG - where it gave one)
        code = facts.get("country_code") or mc.country_code(facts.get("country"))
        return bool(code) and any(mc.country_code(v) == code for v in vals)
    if field == "media":
        return bool(facts.get("formats")) and all(mc.media_kind(v) in facts["formats"] for v in vals)
    if field == "date":
        return bool(facts.get("year")) and any(str(v)[:4] == str(facts["year"]) for v in vals)
    return False


def other_source_tags(source: str, keys, release_only: bool) -> list:
    """The fields among keys that belong to the database the Sources setting does not prefer
    (MusicBrainz's under discogs_*, Discogs's under musicbrainz_*): every one of them, or, with
    release_only, only those that describe one release of it."""
    if source.startswith("discogs"):
        return [k for k in keys if k.startswith("musicbrainz_") and k not in OWN_COPY_TAGS
                and (not release_only or k in MB_RELEASE_TAGS)]
    return [k for k in keys if k.startswith("discogs_") and (not release_only or k not in DG_ALBUM_TAGS)]


def follow_source(prop, source: str, asked: bool = True, sure=None, differs=None):
    """The identified album's tags as the Sources setting has them, against the IDs already in
    its files. Those IDs helped find the release (the matcher scores the releases they name),
    but what the other database's IDs say is never a conflict:
    - *_only: none of the other database's tags is written; the files' own are removed;
    - *_preferred: a file whose other-database release ID differs from the one written (or
      none is written: that database has no entry of the chosen pressing) loses that release's
      fields; one written in its place replaces it (only for an exact release: an album-only
      or Partial album proves no release to replace it with).
    A preferred mode removes nothing when the other database was not asked or failed (asked
    False), or was not sure of a release other than the one written (sure: {"mb" |
    "discogs": the release ID each database was sure of}, as the matcher found them): its
    silence or doubt then says nothing against the release ID your files already carry.
    The disc ID (OWN_COPY_TAGS) is never removed: it is your CD's own.
    A preferred mode removes the other database's release only when it is another pressing by
    evidence (differs(field, value): Engine._another_pressing, TAG-3's positive differences): a
    release ID of the same pressing, or one nothing is known of (no differs given, data missing,
    an outage), stays - the Sources setting chooses whose release is written; it deletes no ID
    of your pressing.
    Removals are planned like any other change (shown in the preview, undoable)."""
    import tagio
    only = source.endswith("_only")
    id_key = "musicbrainz_albumid" if source.startswith("discogs") else "discogs_release_id"
    sure_other = str((sure or {}).get("mb" if source.startswith("discogs") else "discogs") or "")
    for i, t in enumerate(prop.targets):
        for k in other_source_tags(source, list(t), release_only=False) if only else ():
            t.pop(k, None)
        try:
            before = tagio.read(prop.files[i]) if i < len(prop.files) else {}
        except Exception:
            before = {}
        had = [str(v) for v in before.get(id_key) or [] if str(v)]
        written = [str(v) for v in t.get(id_key) or []]
        if not only and (not asked or not had or had == written
                         or (getattr(prop, "tier", "") or "exact") != "exact"
                         or not sure_other or sure_other in written):
            continue
        if not only and not (differs and any(differs(id_key, v) for v in had)):
            continue                         # (no evidence of two pressings: kept)
        gone = [k for k in other_source_tags(source, [k for k, v in before.items() if v], release_only=not only)
                if k not in t]
        if gone:
            t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + gone))
    return prop


def _holds_every_file(out, n) -> bool:
    """The matcher proved one release exactly whose tracks are as many as the folder's files
    (none missing): a folder whose titles come twice is that release, not two versions mixed."""
    best = (out or {}).get("best") or {}
    return bool((out or {}).get("status") == "auto" and best and not best.get("missing")
                and best.get("tracks") == n)


def _vinylish(g) -> bool:
    """VIN-7: G's folder is a vinyl rip's - its name says so, or its first file's media tag is vinyl."""
    if mc.media_hint(Path(str(g.folder)).name) == "vinyl":
        return True
    try:
        import tagio
        return any(mc.media_kind(m) == "vinyl" for m in tagio.read(g.files[0]).get("media") or ())
    except Exception:
        return False


def rip_signature(f) -> tuple:
    """VIN-7: what one rip wrote on its files: (comment, date, encoder, bits, rate)."""
    import mutagen
    import tagio
    t = tagio.read(f)
    try:
        info = mutagen.File(str(f)).info
        res = (getattr(info, "bits_per_sample", 0), getattr(info, "sample_rate", 0))
    except Exception:
        res = (0, 0)
    return (str((t.get("comment") or [""])[0]).strip(), str((t.get("date") or [""])[0]).strip(),
            str((t.get("encoder") or [""])[0]).strip(), *res)


def one_rip_each(halves) -> bool:
    """VIN-7: each half of a folder's files is one rip throughout (one signature, rip_signature)
    and the two are not the same: the copy marks fell on one rip's files only."""
    try:
        sigs = [{rip_signature(f) for f in h} for h in halves]
    except Exception:
        return False
    return all(len(s) == 1 for s in sigs) and sigs[0] != sigs[1]


def same_audio_lengths(groups) -> str:
    """VIN-7: why two sets are no two rips - every track's length the other's to the sample (a
    transcode of one rip: "a lower-resolution copy of the same rip"; or the same rip twice) - or ""."""
    import mutagen
    def by_num(fs):
        out = {}
        for f in fs:
            try:
                out[int(str(ma.read_file(Path(f)).get("num") or 0))] = Path(f)
            except Exception:
                continue
        return out
    a, b = by_num(groups[0]), by_num(groups[1])
    common = sorted(set(a) & set(b))
    if not common or len(common) < max(len(a), len(b)):
        return ""
    lower = False
    for n in common:
        try:
            ia, ib = mutagen.File(str(a[n])).info, mutagen.File(str(b[n])).info
        except Exception:
            return ""
        if abs(float(ia.length) - float(ib.length)) > 0.0005:
            return ""
        if (getattr(ia, "sample_rate", 0), getattr(ia, "bits_per_sample", 0)) != \
                (getattr(ib, "sample_rate", 0), getattr(ib, "bits_per_sample", 0)):
            lower = True
    return ("a lower-resolution copy of the same rip (every length the other's to the sample)" if lower else
            "the same rip twice (every length the other's to the sample)")


RIPS_WORDS = "two rips of one record are mixed in this folder"      # VIN-7 (Needs Attention: "two rips in one folder")


def rip_sets(files) -> list:
    """VIN-7: [set, set] when one folder's files are two rips of one record mixed together, told
    apart by their own tags rather than their names (a 4-track rip beside an 8-track one: the
    suite as one track): one format, one folder, track numbers taken twice on one disc, and the
    files falling into exactly two sets by what each rip wrote (comment, date, encoder, the
    audio's bits and rate) - each set numbered 1..n once, three files or more. [] otherwise:
    never on weaker evidence. (Track numbers first, from the file names when the tags are not
    read yet: a folder whose numbers are each taken once costs nothing more.)"""
    fs = [Path(f) for f in files]
    if len(fs) < 6 or len({f.parent for f in fs}) != 1 or len({f.suffix.lower() for f in fs}) != 1:
        return []
    lead = [re.match(r"^\s*(\d{1,3})\b", f.stem) for f in fs]
    if all(lead) and len({int(m.group(1)) for m in lead}) == len(fs):
        return []                                    # (no number taken twice by the names)
    import mutagen
    import tagio
    sig, nums = {}, {}
    for f in fs:
        try:
            i = ma.read_file(f)
            n = int(str(i.get("num") or "0"))
        except Exception:
            return []
        if not n:
            return []
        nums[f] = n
    if len(set(nums.values())) == len(fs):
        return []                                    # (no track number taken twice: one rip)
    for f in fs:
        try:
            t = tagio.read(f)
            info = mutagen.File(str(f)).info
            res = (getattr(info, "bits_per_sample", 0), getattr(info, "sample_rate", 0))
        except Exception:
            return []
        key = (str((t.get("comment") or [""])[0]).strip(), str((t.get("date") or [""])[0]).strip(),
               str((t.get("encoder") or [""])[0]).strip(), res, str((t.get("discnumber") or [""])[0]))
        sig.setdefault(key, []).append(f)
    if len(sig) != 2 or len({k[4] for k in sig}) != 1:
        return []                                    # (not two sets; two discs of one set)
    groups = sorted(sig.values(), key=lambda g: (-len(g), str(min(g))))
    for g in groups:
        if len(g) < 3 or sorted(nums[f] for f in g) != list(range(1, len(g) + 1)):
            return []
    return [sorted(g, key=lambda f: ma._natural_key(str(f))) for g in groups]


def mixed_versions(files, versions=False, rips=False) -> dict:
    """{disc folder: [[file, file], ...]} when one folder holds two versions of the album:
    at least two titles twice in one format and on one disc as the tags number them (the
    same title, or the same file name apart from its number and a copy's " (1)"), those
    pairs at least 80% of its files, and most pairs not the same audio (lengths more than
    match_albums._SAME_AUDIO_S apart, checksums different) - a track saved twice is one copy
    (match_albums drops it). {} otherwise.
    versions: a version's mark in a track title aside ("Twilight" and "Twilight (Remix
    2024)" are one title). An EP or single often holds a track and its remix, or a mono
    and stereo mix, so that reading is only asked once the folder fits no release.
    rips: a vinyl rip's folder (VIN-7) - a copy's "x_2" pairs too, not only its "x (1)"."""
    by_folder = {}
    for f in files:
        by_folder.setdefault((Path(f).parent, Path(f).suffix.lower()), []).append(Path(f))
    out = {}
    for (folder, _ext), fs in by_folder.items():
        if len(fs) < 4:
            continue
        info = {}
        for f in fs:
            try:
                info[f] = ma.read_file(f)
            except Exception:
                info[f] = None
        if any(i is None for i in info.values()):
            continue
        keys = {}
        for f in fs:
            # (a version's own title, "Twilight (Remix 2024)", is the title of the album's track)
            title = info[f]["title"] or ""
            k = ma._track_key(Path(re.sub(r"\s*\(\d+\)$|_[2-9]$" if rips else r"\s*\(\d+\)$", "", f.stem) + f.suffix),
                              dict(info[f], title=web_album_title(title) if versions and title else title))
            if k:
                keys.setdefault(k, []).append(f)
        # (the same title on disc 1 and disc 2, as the tags number them - or, untagged, as the file
        # names do: "1-Track 01", "2-Track 01" (IDX-1) - is a two-disc set's)
        named = _name_discs(fs)
        pairs = [sorted(v) for v in keys.values() if len(v) == 2 and info[v[0]]["disc"] == info[v[1]]["disc"]
                 and named.get(str(v[0])) == named.get(str(v[1]))]
        if len(pairs) < 2 or 2 * len(pairs) < 0.8 * len(fs):
            continue

        def apart(a, b):
            ia, ib = info[a], info[b]
            if ia.get("audio_md5") and ia.get("audio_md5") == ib.get("audio_md5"):
                return False
            return abs(ia["secs"] - ib["secs"]) > ma._SAME_AUDIO_S
        if 2 * sum(1 for a, b in pairs if apart(a, b)) >= len(pairs):
            out[folder] = sorted(pairs, key=lambda pr: (info[pr[0]]["num"] or 9999, str(pr[0])))
    return out


def _names(fs) -> str:
    return ", ".join(Path(f).name for f in fs)


_COPY_SUFFIX = re.compile(r"\s\(\d+\)$")
_RIP_COPY_SUFFIX = re.compile(r"(?:\s\(\d+\)|_[2-9])$")      # VIN-7 only: a copy's "x (1)" or "x_2"


def version_sides(pairs, info, suffix=None) -> tuple:
    """([(file, file)], how): each pair of a folder holding two versions (mixed_versions)
    in the same order - the first of every pair one version, the second the other - as the
    files themselves suggest: a copy's " (1)" on one of each pair, the version marks in
    their titles ("Twilight (Remix 2024)"), their album tags, or the releases they are
    tagged with. Only a first guess: assign_versions decides by the lengths. how: what the
    order was read from ("" when nothing told: the pairs as sorted)."""
    def by(key):
        keys = [(key(a), key(b)) for a, b in pairs]
        if any(x == y for x, y in keys):
            return None
        first = keys[0][0]
        out = []
        for (a, b), (x, y) in zip(pairs, keys):
            if x == first:
                out.append((a, b))
            elif y == first:
                out.append((b, a))
            else:
                return None
        return out
    suffix = suffix or _COPY_SUFFIX
    tests = (("copy names", lambda f: bool(suffix.search(Path(f).stem))),
             ("title marks", lambda f: _title_marks(info[f].get("title"))),
             ("album tags", lambda f: mc.fold(info[f].get("album"))),
             ("release IDs", lambda f: (info[f].get("mb_albumid") or "", info[f].get("discogs_releaseid") or "")))
    for how, key in tests:
        got = by(key)
        if got:
            return got, how
    return [tuple(pr) for pr in pairs], ""


def _track_secs(tracks, title) -> list:
    """The lengths of a release's tracks (tracks: [(title, seconds)]) titled as title, a
    version's mark aside."""
    want = web_album_title(title)
    return [secs for t, secs in tracks if secs and mc.track_titles_agree(want, web_album_title(t))]


def _release_key(p):
    return (p.provider, p.release_id or p.url or _release_words(p))


def _not_own(props) -> str:
    """Why these versions' albums (_version_alone) are no split's: one proves no release of its
    own (a release matched for sure, or a web album by its lengths), lists no track lengths, or
    both are the same release; "" when they are."""
    for p in props:
        own = p.status == "identified" and (p.tier in ("", "exact") or
                                            (p.tier == "partial" and str(p.provider).startswith("web:")))
        if not own:
            return (f"{len(p.files)} of its files ({_names(p.files[:3])}...) prove no release of their own: "
                    + (p.reason or "; ".join(p.why or []) or "no match"))
        if not getattr(p, "release_secs", None):
            return f"{_release_words(p)} lists no track lengths"
    if _release_key(props[0]) == _release_key(props[1]):
        return f"both halves fit the same release ({_release_words(props[0])})"
    return ""


def assign_versions(pairs, loose, info, versions, cfg, guided=False) -> tuple:
    """([files of version 1, files of version 2], unsure, cost): which version each file of a
    folder holding two is, by its length against each version's tracks of its title
    (versions: two releases' [(title, seconds)]). A pair goes one way round when that fits
    clearly better (by more than 1 s in all) and each file then fits its own version's
    length. guided (the pairs are in the order the files suggest, version_sides): a pair whose
    lengths are too close to tell goes the way every pair told apart went - when at least two
    (and a quarter of them) were, all the same way round - and each file still fits its own
    version's length. A file with no twin goes to the one version it fits (or fits clearly
    better). unsure: the files that are not told apart; cost: how far, in seconds, the files'
    lengths are from their versions' in all."""
    got, unsure, cost = [[], []], [], 0.0

    def title(f):
        return info[f].get("title") or re.sub(r"^[\d\s._\-]+", "", _COPY_SUFFIX.sub("", Path(f).stem))

    def near(f, k):
        cands = _track_secs(versions[k], title(f))
        num = int(info[f].get("num") or 0)
        if not cands and 0 < num <= len(versions[k]) and versions[k][num - 1][1]:
            cands = [versions[k][num - 1][1]]    # (its title spelled otherwise there: its track number's)
        return min(cands, key=lambda x: abs(x - info[f]["secs"])) if cands else None

    def ok(f, x):
        return mc.duration_ok(info[f]["secs"], x, cfg)
    told, close = [], []
    for a, b in pairs:
        xa, xb, ya, yb = near(a, 0), near(b, 1), near(a, 1), near(b, 0)
        if None in (xa, xb, ya, yb):
            unsure += [a, b]
            continue
        ab = abs(info[a]["secs"] - xa) + abs(info[b]["secs"] - xb)
        ba = abs(info[a]["secs"] - ya) + abs(info[b]["secs"] - yb)
        straight = ab < ba
        one, two, x1, x2 = (a, b, xa, xb) if straight else (b, a, yb, ya)
        if abs(ab - ba) > 1.0 and ok(one, x1) and ok(two, x2):
            got[0].append(one)
            got[1].append(two)
            told.append(straight)
            cost += min(ab, ba)
        else:
            close.append((a, b, xa, xb, ya, yb, ab, ba))
    way = set(told)
    if close and guided and len(way) == 1 and len(told) >= max(2, len(pairs) / 4):
        straight = way.pop()
        for a, b, xa, xb, ya, yb, ab, ba in close:
            one, two, x1, x2 = (a, b, xa, xb) if straight else (b, a, yb, ya)
            if ok(one, x1) and ok(two, x2):
                got[0].append(one)
                got[1].append(two)
                cost += ab if straight else ba
            else:
                unsure += [a, b]
    else:
        for a, b, *_rest in close:
            unsure += [a, b]
    for f in loose:
        x = [near(f, 0), near(f, 1)]
        fits = [k for k in (0, 1) if x[k] is not None and ok(f, x[k])]
        if len(fits) == 2 and abs(abs(info[f]["secs"] - x[0]) - abs(info[f]["secs"] - x[1])) > 1.0:
            fits = [min(fits, key=lambda k: abs(info[f]["secs"] - x[k]))]
        if len(fits) == 1:
            got[fits[0]].append(f)
            cost += abs(info[f]["secs"] - x[fits[0]])
        else:
            unsure.append(f)
    return got, unsure, cost


def versions_apart(mixed, found, cfg) -> list:
    """Plan notes: which files of a mixed folder (mixed_versions) are which of two web
    versions of the album (found: [(source name, candidate)]), where their lengths tell them
    apart. The two versions are the pair of candidates the files' lengths fit best; a pair of
    files is told apart only when one way round fits clearly better (by more than 1 s in all)
    and each file then fits its own version's track. [] when no two versions fit."""
    import match_core as _mc
    pairs = [pr for prs in mixed.values() for pr in prs]
    secs = {f: ma.read_file(f)["secs"] for pr in pairs for f in pr}
    titles = {pr[0]: (ma.read_file(pr[0])["title"] or re.sub(r"^[\d\s._\-]+", "", pr[0].stem)) for pr in pairs}

    def lengths(c):
        """Each pair's track length on candidate c (None where c lacks its title)."""
        out = []
        for a, _b in pairs:
            t = next((t for t in c["tracks"] if t.get("secs") and _mc.track_titles_agree(
                web_album_title(titles[a]), web_album_title(t.get("title")))), None)
            out.append(t["secs"] if t else None)
        return out
    cands = [(n, c, lengths(c)) for n, c in found if c.get("tracks")]
    cands = [x for x in cands if sum(1 for v in x[2] if v) >= 0.8 * len(pairs)]
    best = None
    for i, (n1, c1, l1) in enumerate(cands):
        for n2, c2, l2 in cands[i + 1:]:
            if _mc.fold(c1.get("title")) == _mc.fold(c2.get("title")):
                continue
            cost = 0.0
            for (a, b), x, y in zip(pairs, l1, l2):
                if x and y:
                    cost += min(abs(secs[a] - x) + abs(secs[b] - y), abs(secs[a] - y) + abs(secs[b] - x))
            if best is None or cost < best[0]:
                best = (cost, (n1, c1, l1), (n2, c2, l2))
    if best is None:
        return []
    (n1, c1, l1), (n2, c2, l2) = best[1], best[2]
    first, second, unsure = [], [], []
    for (a, b), x, y in zip(pairs, l1, l2):
        if not (x and y):
            unsure += [a, b]
            continue
        ab, ba = abs(secs[a] - x) + abs(secs[b] - y), abs(secs[a] - y) + abs(secs[b] - x)
        one, two = (a, b) if ab < ba else (b, a)
        if abs(ab - ba) > 1.0 and _mc.duration_ok(secs[one], x, cfg) and _mc.duration_ok(secs[two], y, cfg):
            first.append(one)
            second.append(two)
        else:
            unsure += [a, b]
    if not first:
        return []

    def names(fs):
        return ", ".join(f.name for f in fs)
    notes = [f"the files' lengths fit {n1} \"{c1.get('title')}\" ({c1.get('url')}): {names(first)}",
             f"the files' lengths fit {n2} \"{c2.get('title')}\" ({c2.get('url')}): {names(second)}"]
    if unsure:
        notes.append(f"their lengths do not tell these apart: {names(unsure)}")
    return notes


def one_disc_name(folder_name: str) -> str:
    """A set's folder name as one disc of it reads it: "[2024 RM + RMX 2CD]" -> "[2024 RM +
    RMX CD]" (how many discs is the set's, not the disc's)."""
    return re.sub(r"\b\d+\s*[x×]?\s*(CD|LP|SACD|DVD)s?\b", r"\1", folder_name, flags=re.I)


def _renumbered(album: dict, discs: dict) -> dict:
    """DSC-10: the album read_album gave, each track on the disc its folder is of the release
    ({folder: disc}), not the folders' order; its tables of contents follow their discs."""
    moved = {}
    for t in album.get("tracks") or []:
        d = discs.get(Path(str(t.get("path") or "")).parent)
        if d is None:
            continue
        if moved.setdefault(t.get("disc"), d) != d:
            return album                                 # (one disc read from two folders: as it was)
    out = dict(album)
    out["tracks"] = sorted((dict(t, disc=moved.get(t.get("disc"), t.get("disc"))) for t in album.get("tracks") or []),
                           key=lambda t: (t["disc"] or 0, t.get("num") or 0))
    if isinstance(album.get("tocs"), dict):
        out["tocs"] = {moved.get(d, d): v for d, v in album["tocs"].items()}
    out["discs"] = len({t["disc"] for t in out["tracks"]}) or 1
    return out


def _separate_releases(parts) -> bool:
    """DSC-10 (as DSC-9): sibling folders shown to be separate releases by their own tags (an
    earlier job of TagMender's aside): each carries a barcode (or, none carrying one, a
    catalogue number) and no two share one - or, sharing no code, their years differ."""
    barcodes, catnos, years = [], [], []
    for q in parts:
        ms = [m for m in (ex.read_meta(f) for f in q.files) if not _first(m, "tagmender")]
        barcodes.append({mc.norm_code(_first(m, "barcode")) for m in ms} - {""})
        catnos.append({mc.norm_code(_first(m, "catalognumber")) for m in ms} - _NO_CODE)
        years.append({_first(m, "date")[:4] for m in ms} - {""})
    codes = barcodes if any(barcodes) else catnos
    if all(codes) and not any(a & b for x, a in enumerate(codes) for b in codes[x + 1:]):
        return True
    shared = any(a & b for x, a in enumerate(codes) for b in codes[x + 1:])
    return not shared and all(len(y) == 1 for y in years) and len({next(iter(y)) for y in years}) > 1


_VIDEO_MEDIUM = re.compile(r"\b(?:dvd|blu-?ray|hd-?dvd|vhs|laserdisc|umd)\b", re.I)


def _discogs_media(det) -> list:
    """TAG-4 (as MED-11): each disc of a Discogs release in order, as its format names it -
    "video" for a DVD-Video, Blu-ray or VHS (a DVD-Audio, an audio Blu-ray are audio), else
    "audio" - from its formats list and their quantities; [] when it gives none."""
    out = []
    for f in (det or {}).get("formats") or []:
        if str(f.get("name") or "").strip().casefold() in ("box set", "all media"):
            continue                                     # (a container, no disc of its own)
        try:
            qty = max(1, int(str(f.get("qty") or "1").strip() or 1))
        except ValueError:
            qty = 1
        words = " ".join([str(f.get("name") or "")] + [str(x) for x in f.get("descriptions") or []])
        video = bool(_VIDEO_MEDIUM.search(words)) and not re.search(r"dvd-?audio|blu-?ray audio|pure audio", words, re.I)
        out += ["video" if video else "audio"] * qty
    return out


def _discogs_shape(det, cand) -> tuple:
    """TAG-4: (a Discogs release's audio discs as their track counts in order, whether that
    count is unsure). A disc its formats name as video ("2-1" ... on the DVD of a CD and
    DVD-Video) is no audio disc - counted by the formats only when they list as many discs as
    the tracklist has. Unsure: the formats name a DVD, Blu-ray, VHS or the like (video or audio:
    MusicBrainz may count it otherwise - its "Blu-ray" is video to it), or list another number
    of discs than the tracklist; its disc count alone then shows no other pressing."""
    shape, media = _disc_shape(cand), _discogs_media(det)
    unsure = len(media) != len(shape) or any(
        _VIDEO_MEDIUM.search(" ".join([str(f.get("name") or "")] + [str(x) for x in f.get("descriptions") or []]))
        for f in (det or {}).get("formats") or [])
    if len(media) == len(shape):
        shape = [n for n, m in zip(shape, media) if m == "audio"]
    return shape, unsure


def _disc_shape(cand) -> list:
    """DSC-10: a release candidate's audio discs, as their track counts in order (a track
    marked video, on a DVD of the set, counts on none; a Discogs release's as its formats name
    them, _discogs_shape, when _release_cand read it)."""
    if cand.get("audio_shape") is not None:
        return list(cand["audio_shape"])
    count = {}
    for t in cand.get("tracks") or []:
        if t.get("video"):
            continue
        d = int(t.get("disc") or 1)
        count[d] = count.get(d, 0) + 1
    return [count[d] for d in sorted(count)]


def _discs_as(prop, discs: dict, total=None) -> bool:
    """DSC-10: every file of prop is tagged as the disc its folder is ({folder: disc}), each
    file its own track (and, total given, the release's audio discs are that many)."""
    seen = set()
    for f, t in zip(prop.files or [], prop.targets or []):
        num = str((t.get("discnumber") or [""])[0]).partition("/")[0].strip().lstrip("0")
        if num != str(discs.get(Path(f).parent, "")):
            return False
        if total is not None and str((t.get("totaldiscs") or [""])[0]).strip().lstrip("0") != str(total):
            return False
        track = (num, str((t.get("tracknumber") or [""])[0]).partition("/")[0].strip().lstrip("0"))
        if track in seen:
            return False
        seen.add(track)
    return len(prop.files or []) == len(prop.targets or []) and bool(seen)


def _release_words(p) -> str:
    """One disc's release, in words: "MusicBrainz release <id>", "Deezer \"<title>\"" ..."""
    album = ((p.targets or [{}])[0].get("album") or [""])[0]
    if str(p.provider).startswith("web:"):
        return f"{p.provider[4:]} \"{album}\""
    name = {"musicbrainz": "MusicBrainz", "discogs": "Discogs"}.get(str(p.provider).split("+")[0], p.provider)
    sg = getattr(p, "suggested", None) or {}
    if not p.release_id and sg.get("id"):                 # (TIE-1: album known, a pressing suggested)
        return f"album known \"{album}\", {name} release {sg['id']} suggested"
    if not p.release_id:                                  # (DSC-24: album only - no release written)
        return f"album known \"{album}\" ({name}), its pressing not proven"
    return f"{name} release {p.release_id} \"{album}\""


def _web_cover_provider(like, staging):
    """artwork.WebCover with the limits of the profile's other cover sources (like)."""
    import artwork
    p = artwork.WebCover(staging)
    for k in ("limit", "min_px", "enlarge", "generate_mode"):
        if hasattr(like, k):
            setattr(p, k, getattr(like, k))
    return p


def web_album_title(title) -> str:
    """A web album's title without what names one version of it: "Purgatory Afterglow
    (Remaster 2024)" and "... (Remix 2024)" -> "Purgatory Afterglow"; "Until Eternity Ends -
    EP (Remix 2024)" -> "Until Eternity Ends - EP"."""
    import web_tag
    t = str(title or "")
    out = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", lambda m: "" if web_tag.version_title(m.group(0)) else m.group(0), t)
    out = re.sub(r"\s+-\s+[^-]*$", lambda m: "" if web_tag.version_title(m.group(0)) else m.group(0), out)
    return out.strip() or t.strip()


# Discogs format descriptions that name a version of the album (its sound, its track list)
DISCOGS_VERSIONS = {"remastered": "Remastered", "deluxe edition": "Deluxe Edition", "mono": "Mono",
                    "remixed": "Remixed", "special edition": "Special Edition"}


# what names a version of an album's sound or track list in a disambiguation, a title's
# brackets or a format's text ("remaster 2024", "Remix 2024", "deluxe edition", "mono"); a
# pressing's words ("Japanese edition", "bonus tracks", "limited edition of 500") do not
_VERSION_NAME = re.compile(r"\b(re-?master(ed)?|re-?mix(ed)?|rmx|mono|deluxe|expanded|anniversary|redux|"
                           r"re-?recorded|instrumentals?|acoustic|unplugged|demos?)\b", re.I)


def _version_parts(text) -> list:
    """The parts of a disambiguation or format text (split at commas and semicolons) that
    name a version: "Japanese edition, 2009 remaster, SHM-CD" -> ["2009 remaster"]."""
    return [p.strip() for p in re.split(r"[,;]", str(text or "")) if p.strip() and _VERSION_NAME.search(p)]


def _version_key(text) -> str:
    """The version a release's disambiguation, title mark or format text names, folded
    ("remaster 2024"; its pressing's words left out), or "" when it names none."""
    return mc.fold(" ".join(_version_parts(text)))


def _title_marks(title) -> str:
    """The version marks in a release title's brackets, folded ("Album (Remix 2024)": "remix 2024")."""
    return " ".join(k for k in (_version_key(m) for m in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", str(title or ""))) if k)


def _mb_version(rel) -> tuple:
    """(key, text) of a MusicBrainz release's version: its disambiguation when it names one
    ("remaster 2024"), else the version marks in its title; ("", "") for none."""
    parts = _version_parts(rel.get("disambiguation"))
    if parts:
        return mc.fold(" ".join(parts)), ", ".join(parts)
    return _title_marks(rel.get("title")), ""


# (ED-9: a release whose formats also say Stereo or a multichannel layout is no mono version:
# "Mono" there describes some of its tracks or one disc of the box - a bonus CD of mono demos
# and stereo live takes, "CD, Compilation, Stereo, Mono" - not the album's sound)
_NOT_MONO = {"stereo", "quadraphonic", "multichannel", "surround"}


def _mixed_mono(words) -> bool:
    """WORDS (a release's format descriptions, folded) say Mono beside Stereo or multichannel."""
    w = set(words)
    return "mono" in w and bool(w & _NOT_MONO)


def _dg_format_key(fmt_text, title="") -> str:
    """A Discogs version's key from its format text ("CD, Album, Remastered" in a master's
    version list; the release's descriptions and free text) and its title."""
    parts = [x.strip() for x in re.split(r"[,;]", str(fmt_text or ""))]
    mixed = _mixed_mono(mc.fold(x) for x in parts)
    words = sorted({mc.fold(x) for x in parts if (mc.fold(x) in DISCOGS_VERSIONS or _version_key(x))
                    and not (mixed and mc.fold(x) == "mono")})
    return " ".join(words + ([_title_marks(title)] if _title_marks(title) else []))


def _named_version(part) -> bool:
    """A format text's part that is a version's own name ("Remix 2024", "2009 Remaster"),
    not a description as common as "Remastered" alone."""
    return mc.fold(part) not in DISCOGS_VERSIONS and bool(re.search(r"\d|re-?mix|rmx", part, re.I))


def _dg_version(det, text_only=False) -> tuple:
    """(key, text) of a Discogs release's version: the part of its format's free text naming
    a version ("Remix 2024"; "Digipak, 2009 Remaster" shows "2009 Remaster"), else (not
    text_only) the descriptions that do ("Remastered", "Mono", "Deluxe Edition"). text_only
    (a MusicBrainz release is tagged): only a version's own name counts, not "Remastered"."""
    fmts = det.get("formats") or []
    texts = [str(f.get("text") or "").strip() for f in fmts]
    descs = [str(d) for f in fmts for d in f.get("descriptions") or []]
    key = _dg_format_key(", ".join(descs + texts), det.get("title"))
    mixed = _mixed_mono(mc.fold(d) for d in descs)
    parts = [p for t in texts for p in _version_parts(t) if (not text_only or _named_version(p))
             and not (mixed and mc.fold(p) == "mono")]
    shown = ", ".join(dict.fromkeys(parts))
    if not shown and not text_only:
        shown = ", ".join(dict.fromkeys(DISCOGS_VERSIONS[mc.fold(d)] for d in descs if mc.fold(d) in DISCOGS_VERSIONS
                                        and not (mixed and mc.fold(d) == "mono")))
    return (key, shown) if shown else ("", "")


def _mb_other_versions(http, rel, key) -> bool:
    """Another release of the MusicBrainz release group names another version (Edge Of
    Sanity's Remix 2024 beside its Remaster 2024). A plain release beside a remaster does
    not count: nearly every remastered album has one, and its title needs no mark."""
    rg = (rel.get("release-group") or {}).get("id")
    if not rg:
        return False
    # (the URL the matcher reads the group with: cached)
    data = http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rg}"
                         "&inc=media+labels&limit=100&fmt=json", "mb")
    if data is None:
        raise ma.ProviderUnavailable("musicbrainz", "invalid_response", "the release group could not be read")
    return any(_mb_version(r)[0] not in ("", key) for r in (data or {}).get("releases") or []
               if r.get("id") != rel.get("id"))


def _dg_other_versions(http, det, key) -> bool:
    """Another version of the Discogs master names another version (a plain one does not
    count, as for _mb_other_versions)."""
    mid = det.get("master_id")
    if not mid:
        return False
    data = http.get_json(f"https://api.discogs.com/masters/{mid}/versions?per_page=100", "discogs")
    if data is None:
        raise ma.ProviderUnavailable("discogs", "invalid_response", "the master's versions could not be read")
    return any(_dg_format_key(v.get("format"), v.get("title")) not in ("", key)
               for v in (data or {}).get("versions") or [] if str(v.get("id")) != str(det.get("id")))


def _shown_version(text, own_titles) -> str:
    """The version as your files spell it where they carry it ("Remaster 2024" from
    "Nothing But Death Remains (Remaster 2024)"), else the database's text, its words
    capitalised ("remaster 2024": "Remaster 2024")."""
    key = mc.fold(text)
    for t in own_titles:
        for m in re.findall(r"[\(\[]([^\)\]]*)[\)\]]", str(t or "")):
            if mc.fold(m) == key:
                return m.strip()
    return " ".join(w[:1].upper() + w[1:] for w in str(text).split())


def version_choices(profile) -> dict:
    """keep_version's style and tags as the profile's versions settings say."""
    if not hasattr(profile, "version_style"):
        return {}
    return {"style": profile.version_style(), "tags": profile.version_tags()}


def keep_version(http, targets, album, files, rel=None, det=None, style="paren", tags=True):
    """A release that is one version of its album (MusicBrainz's disambiguation "remaster
    2024", a title marked so, Discogs's format text "Remix 2024" or descriptions Remastered,
    Mono, Deluxe Edition; only the words naming the version, not the pressing's) keeps it
    visible when its release group (master) holds a release naming another version (a plain
    one does not count): the album is "Title (Version)" unless its title names a version
    already, ALBUMVERSION holds the version and
    RELEASECOMMENT MusicBrainz's disambiguation, so a media server shows two albums
    (Edge Of Sanity - Nothing But Death Remains, its Remaster 2024 and its Remix 2024, both
    titled plainly). A track title the files mark with that version keeps the mark where the
    release's title lacks it. Changes targets in place; returns the version shown, "" when the
    release keeps none, or None when the group (master) could not be read: unsure, the files
    keep the version marks they have (_kept_own_version). style: the version in the album
    title "(Version)" (paren), "[Version]" (bracket), or not in it (tags_only); tags: ALBUMVERSION
    and RELEASECOMMENT written (the version is always kept for naming, ~albumversion)."""
    key = text = comment = ""
    try:
        if rel:
            key, text = _mb_version(rel)
            if key and not _mb_other_versions(http, rel, key):
                key = ""
            comment = str(rel.get("disambiguation") or "").strip() if key else ""
        if not key and det:
            # (a MusicBrainz release its editors gave no version: only Discogs's own words for
            # one, "Remix 2024", not a description as common as Remastered)
            key, text = _dg_version(det, text_only=bool(rel))
            if key and not _dg_other_versions(http, det, key):
                key = ""
    except ma.ProviderUnavailable:
        _kept_own_version(targets, album, files)    # (the group could not be read: as the files have it)
        return None
    if not key or not text:
        return ""
    by_path = {t.get("path"): t for t in album.get("tracks") or []}
    own = [by_path.get(f) or {} for f in files]
    shown = _shown_version(text, [t.get("album") for t in own] + [album.get("folder") or ""])
    mark = mc.fold(shown)
    for i, t in enumerate(targets):
        name = (t.get("album") or [""])[0]
        # (a title that names its version already, "Master Of Puppets (Remastered)", gets no second)
        if name and mark not in mc.fold(name) and not _title_marks(name) and style != "tags_only":
            t["album"] = [f"{name} [{shown}]" if style == "bracket" else f"{name} ({shown})"] + list(t["album"][1:])
        if tags:
            t["albumversion"] = [shown]
        t["~albumversion"] = [shown]        # (for naming at every level: Basic writes no ALBUMVERSION)
        if comment and tags:
            t["releasecomment"] = [comment]
        mine = own[i].get("title") if i < len(own) else ""
        title = (t.get("title") or [""])[0]
        if title and mine and mark in mc.fold(mine) and mark not in mc.fold(title):
            spelled = _shown_version(shown, [mine])
            t["title"] = [f"{title} ({spelled})"] + list(t["title"][1:])
    return shown


def _marked_as(own, plain):
    """own ("Album (Remaster 2024)") when it is plain with a version mark added, else None."""
    m = re.match(r"^(.*?)\s*[\(\[]([^\)\]]*)[\)\]]\s*$", str(own or ""))
    if m and plain and mc.fold(m.group(1)) == mc.fold(plain) and _version_key(m.group(2)):
        return str(own)
    return None


def _kept_own_version(targets, album, files):
    """Whether the release is one version of several is not known (its group could not be
    read): an album or track title the files mark with a version ("Album (Remaster 2024)")
    keeps that mark, so a lookup failing never merges two versions an earlier run kept
    apart (ALBUMVERSION and RELEASECOMMENT stay as the files have them)."""
    by_path = {t.get("path"): t for t in album.get("tracks") or []}
    for i, t in enumerate(targets):
        own = (by_path.get(files[i]) or {}) if i < len(files) else {}
        # (REP-1: the album title as the files hold it, not as read before TagMender tagged them)
        mine_album = own.get("album") or album.get("title_written") or album.get("title")
        for field, mine in (("album", mine_album), ("title", own.get("title"))):
            plain = (t.get(field) or [""])[0]
            kept = _marked_as(mine, plain)
            if kept:
                t[field] = [kept] + list(t[field][1:])


def restored_folder(folder) -> bool:
    """The album folder (or, for one disc of a set, the folder above it) says its audio was
    restored or remastered."""
    d = Path(str(folder))
    names = [d.name] + ([d.parent.name] if set_dir(d) else [])
    return any(_RESTORED.search(n) for n in names)


def _own_album(path) -> bool:
    """The file has an album tag of its own (a standalone recording's album is then left as
    the file has it)."""
    import tagio
    try:
        return any(str(v).strip() for v in tagio.read(path).get("album") or [])
    except Exception:
        return True                     # (unread: never risk replacing an album it may have)


def _drop_isrcs(targets, folder, why) -> list:
    """targets without ISRCs when the folder is restored or remastered audio (recording IDs
    stay: the recording is the same performance); says so in why."""
    if not restored_folder(folder) or not any(t.get("isrc") for t in targets):
        return targets
    why.append("restored or remastered audio (folder name): ISRCs left out, they name another master")
    return [{k: v for k, v in t.items() if k != "isrc"} for t in targets]


def _partial_kept(k: str) -> bool:
    """A field a Partial album may carry: levels.PARTIAL_FIELDS (the widest level), or one of
    Picard's hidden variables that names no pressing."""
    import levels
    if k.startswith("~"):
        return k in ALBUM_ONLY_HIDDEN and k != "~remove"       # (a Partial album deletes nothing)
    return levels.album_field(k) and k not in levels.ALWAYS


def _alternatives(out, best, margin, scores=False) -> list:
    """(source, id) - with scores, (source, id, score) - of the other candidates the matcher
    scored within `margin` points of the best (from its "alts" list)."""
    found = []
    top = float(best.get("confidence") or 0)
    for a in out.get("alts") or []:
        m = _ALT.match(str(a))
        if m and top - float(m.group(3)) < margin and m.group(2) != str(best.get("id")):
            found.append((m.group(1), m.group(2), float(m.group(3))) if scores else (m.group(1), m.group(2)))
    return found


MIXED_WORDS = "two versions of the album are mixed"     # (the reason of a folder holding two: _mixed)
_ALT_WORDS = re.compile(r"^(mb|discogs):(\S+) ([\d.]+)\s*(.*)$")


def release_url(source, rid) -> str:
    """The page of a MusicBrainz or Discogs release."""
    return (f"https://musicbrainz.org/release/{rid}" if source in ("mb", "musicbrainz")
            else f"https://www.discogs.com/release/{rid}")


def _pressing_words(f) -> str:
    """One pressing's facts in a few words: "musicbrainz <id> (CD, GB, 1999, ABC 123)"."""
    if not f:
        return ""
    src = "musicbrainz" if f.get("source") == "mb" else f.get("source") or ""
    bits = [", ".join(f.get("formats") or ()), f.get("country") or "", str(f.get("year") or ""),
            ", ".join(f.get("catnos") or ())]
    bits = [b for b in bits if b]
    return f"{src} {f.get('id')}" + (f" ({'; '.join(bits)})" if bits else "")


ORIGINAL_NOTE = ("original release: not enough evidence to point to a pressing or a catalogue number "
                 "(no barcode, disc ID or catalogue number of your copy names one) - the album's original "
                 "release, with the tags gathered from all its releases, is the best that could be found (REL-2)")


def catalogue_note(account) -> str:
    """REL-2: the album's notes tag (TAGMENDER_NOTES) of a release chosen by a code your copy shows
    that several pressings carry: the code, the pick, the other carriers - so a later run, or you,
    can revisit it."""
    a = account or {}
    if not a.get("pick"):
        return ""
    out = f"release by {a.get('code') or 'code'}: {_pressing_words(a['pick'])}"
    others = a.get("others") or ()
    if others:
        out += "; also on " + ", ".join(_pressing_words(x) for x in others[:5])
        if len(others) > 5:
            out += f" and {len(others) - 5} more"
    return out[:1000]


def suggestion_of(guess, best) -> dict:
    """TIE-1: the plan's account of a pressing a tie-break proposed (match_core.tie_guess):
    {"source", "id", "url", "ref", "label", "country", "formats", "year", "catnos", "barcodes",
    "by" (the tie-break, in words), "why" (the sentence the plan and the GUI show), "others"
    (the tied pressings it was chosen over, each with the same facts)}. "ref" is what forcing the
    release takes (Change Release, `tagmender plan PATH --release REF`): the pick's own release;
    a Discogs pick that MusicBrainz lists as the same pressing (its twin) is the pair
    "discogs:<ID>+<MBID>" (release_twin), so its tags come from both databases, as the matcher's
    pick would."""
    pick = dict(guess.get("pick") or {})
    others = [dict(x) for x in guess.get("others") or ()]
    for x in [pick] + others:
        x["source"] = "musicbrainz" if x.get("source") == "mb" else x.get("source") or ""
        x["url"] = x.get("url") or release_url(x["source"], x.get("id"))
    if pick.get("source") == "discogs" and (best or {}).get("mb_id"):
        pick["ref"] = f"discogs:{pick.get('id')}+{best['mb_id']}"
    by = re.sub(r";\s*nothing about your copy tells the pressings apart\s*$", "", str(guess.get("by") or ""))
    n = 1 + len(others)
    pick["by"] = by
    told = f"nothing of your copy tells these {n} pressings apart" if n > 1 else "nothing of your copy proves it"
    pick["why"] = (f"pressing suggested ({by}), not proven: {told}; confirm "
                   "it to write its barcode, catalogue number and label (Album > Use Suggested Pressing, or "
                   f"tagmender plan PATH --release {pick.get('ref')}) (TIE-1)")
    pick["others"] = others
    return pick


def candidates_of(out, limit=5, prefer="") -> list:
    """The releases the matcher scored best for an album, best first (its pick, then its
    "alts"), as the run report suggests them: [{"source": "musicbrainz" | "discogs", "id",
    "url", "ref" (what plan --release takes), "score", "title", "lengths"}]. "lengths" is
    False when the pick's release lists no track lengths, None when not known; "details" its
    format, country and catalogue number. A release the folder name rules out is not offered,
    unless none fits. prefer ("mb" or "discogs"): that database's releases first, after the pick."""
    if not isinstance(out, dict):
        return []
    found, seen = [], set()

    choices = [c for c in out.get("choices") or () if isinstance(c, dict)]
    details = {(c["source"], c["id"]): c.get("details") or "" for c in choices}

    def add(src, rid, score, title, lengths=None):
        key = (src, str(rid))
        if not rid or key in seen or src not in ("mb", "discogs"):
            return
        seen.add(key)
        found.append({"source": "musicbrainz" if src == "mb" else "discogs", "id": str(rid),
                      "url": release_url(src, rid), "ref": str(rid) if src == "mb" else f"discogs:{rid}",
                      "score": round(float(score or 0), 1), "title": title, "lengths": lengths,
                      "details": details.get(key, "")})
    best = out.get("best") or {}
    if best.get("id"):
        title = " - ".join(x for x in (best.get("artist"), best.get("title")) if x) + \
            (f" ({best['year']})" if best.get("year") else "")
        notes = " ".join(map(str, best.get("notes") or []))
        add(best.get("source"), best.get("id"), best.get("confidence"), title,
            False if "durations unavailable" in notes else None)
    alts = []
    if choices:                                      # (a result saved by an older matcher has none)
        offered = [c for c in choices if not c.get("against_folder")] or choices
        alts = [(float(c.get("score") or 0), c["source"], c["id"], c.get("title") or "") for c in offered]
    for a in (out.get("alts") or []) if not choices else ():
        m = _ALT_WORDS.match(str(a))
        if m:
            alts.append((float(m.group(3)), m.group(1), m.group(2), m.group(4).strip()))
    for score, src, rid, title in sorted(alts, key=lambda x: (x[1] != prefer if prefer else False, -x[0])):
        add(src, rid, score, title)
    return found[:limit]


def _pool(out, best):
    """[(source, id, score)] of every candidate the matcher scored (its "pool"), best score
    first, the pick among them; None for a result saved without one (an older matcher)."""
    if not isinstance(out.get("pool"), list):
        return None
    got = {}
    for e in out["pool"]:
        m = _ALT.match(str(e))
        if m:
            key = (m.group(1), m.group(2))
            got[key] = max(got.get(key, 0.0), float(m.group(3)))
    key = (best.get("source"), str(best.get("id")))
    if key[0] in ("mb", "discogs") and key not in got:
        got[key] = float(best.get("confidence") or 0)
    return sorted(((s, i, c) for (s, i), c in got.items()), key=lambda x: -x[2])


def _lcs(a, b, eq) -> list:
    """The longest in-order run of (i, j) with eq(a[i], b[j])."""
    n, m = len(a), len(b)
    t = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            t[i][j] = t[i + 1][j + 1] + 1 if eq(a[i], b[j]) else max(t[i + 1][j], t[i][j + 1])
    out, i, j = [], 0, 0
    while i < n and j < m:
        if eq(a[i], b[j]) and t[i][j] == t[i + 1][j + 1] + 1:
            out.append((i, j))
            i, j = i + 1, j + 1
        elif t[i + 1][j] >= t[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


_GENERIC_TITLE = mc.GENERIC_TITLE


def _generic_title(title) -> bool:
    """FBK-6: a track title that names nothing ("Track 01", "Untitled 2", "Intro", "II.", "")."""
    return bool(_GENERIC_TITLE.match(str(title or "")))


def _edition_of(title) -> set:
    """FBK-6: the edition words a title names ("Album P (Instrumental)" -> {"instrumental"}), years aside."""
    return {w for w in ma._edition_words({"title": title}) if not w.isdigit()}


def _numbers_of(title) -> tuple:
    """FBK-6: the numbers an album title names (TTL-1's parts and volumes, and plain numbers)."""
    return tuple(sorted(set(mc.part_numbers(title)) | {("n", int(x)) for x in re.findall(r"\d+", str(title or ""))}))


def _titles_match(files, ct, pairs, cfg) -> bool:
    """A Partial match by titles (restored or remastered audio whose lengths moved): the map
    covers the shorter list, every mapped title agrees, at least 5 tracks, at least half the
    mapped lengths agree and the whole mapped running time is within 2%."""
    if len(pairs) < 5 or len(pairs) < min(len(files), len(ct)) or not all(files[i].get("title") for i, _j in pairs):
        return False
    if not all(mc.track_titles_agree(files[i]["title"], ct[j].get("title")) for i, j in pairs):
        return False
    if not all((ct[j].get("secs") or 0) > 0 for _i, j in pairs):
        return False
    ok = sum(1 for i, j in pairs if mc.duration_ok(files[i]["secs"], ct[j]["secs"], cfg))
    mine, theirs = sum(files[i]["secs"] for i, _j in pairs), sum(ct[j]["secs"] for _i, j in pairs)
    return ok / len(pairs) >= 0.5 and theirs > 0 and abs(mine - theirs) <= 0.02 * theirs


def _same_tracks(a, b, cfg) -> bool:
    """Two releases' track lists are the same album's: the same count, every title the same
    (folded) and every length within the matcher's tolerance."""
    return len(a) == len(b) and bool(a) and all(
        mc.fold(x.get("title")) == mc.fold(y.get("title")) and (x.get("secs") or 0) > 0 and (y.get("secs") or 0) > 0
        and mc.duration_ok(x["secs"], y["secs"], cfg) for x, y in zip(a, b))


def _alternatives_hidden(out, best, margin) -> list:
    """The providers whose list in the matcher's "alts" is full (it keeps 3 each) with its last
    one still within `margin` points of the best: a candidate after it is not seen."""
    top = float(best.get("confidence") or 0)
    by = {}
    for a in out.get("alts") or []:
        m = _ALT.match(str(a))
        if m:
            by.setdefault(m.group(1), []).append(float(m.group(3)))
    names = {"mb": "MusicBrainz", "discogs": "Discogs"}
    return [names.get(src, src) for src, scores in by.items() if len(scores) >= 3 and top - min(scores) < margin]


def _outage_noted(p):
    """OUT-1 (decided 2026-12-04 by the user: "you found a release that fits it 100% and yet you
    held back. You should have tagged it without the release info and with a note"): an album
    established while MusicBrainz or Discogs did not answer is written all the same - its album-only
    or Partial tags, never a pressing's - and says which database did not answer; the watcher looks
    it up again soon (watcher._status_of), when the pressing may be proven. An exact match from the
    other database carries its own note already; an Unresolved album is held as before."""
    if not isinstance(p, planmod.Proposal):
        return p
    errs = getattr(p, "provider_errors", None) or {}
    if p.status == "unresolved" or not _provider_failed(errs) or planmod.tier_of(p) == "exact":
        return p
    down = sorted({"MusicBrainz" if k in ("musicbrainz", "mb") else "Discogs" if k == "discogs" else k
                   for k, v in errs.items() if k not in CLUE_HOSTS and v in ("outage", "rate_limited", "invalid_response")})
    kinds = sorted({str(v).replace("_", " ") for k, v in errs.items()
                    if k not in CLUE_HOSTS and v in ("outage", "rate_limited", "invalid_response")})
    words = (f"{' and '.join(down)} did not answer ({', '.join(kinds)}): the album's tags are written, no "
             "pressing's; it is looked up again soon, when its pressing may be proven (OUT-1)")
    if not any("(OUT-1)" in str(w) for w in p.why or []):
        p.why = list(p.why or []) + [words]
        p.notes = list(getattr(p, "notes", None) or []) + [words]
    return p


def _provider_failed(errors) -> bool:
    """MusicBrainz or Discogs could not answer for this album (not a clue's lookup): it is
    retried (watcher.py's provider_error), not given Partial tags. A missing Discogs token is
    not this: retrying changes nothing until you add one, and Discogs then counts as off."""
    return any(k not in CLUE_HOSTS and v in ("outage", "rate_limited", "invalid_response")
               for k, v in (errors or {}).items())


def _dg_tracks(tracklist, parent_position=None) -> list:
    """A Discogs tracklist's audio entries in ma.flatten_tracklist's order, with each one's own
    artists (a split album's or a compilation's)."""
    out = []
    if parent_position is None:
        tracklist = ma.one_track_movements(tracklist)        # TRK-1
    for e in tracklist or []:
        if not isinstance(e, dict):
            continue
        kind = str(e.get("type_") or e.get("type") or "track").strip().casefold()
        if kind == "heading":
            continue
        if kind == "index":
            subs = _dg_tracks(e.get("sub_tracks"), parent_position=e.get("position") or "")
            if subs:
                out.extend(subs)
                continue
        pos = parent_position if parent_position is not None else (e.get("position") or "")
        if parent_position == "" and ma._HYPHEN_DISC.match(str(e.get("position") or "")):
            pos = str(e.get("position"))                   # (TRK-3: "2-3" of a work with no position)
        out.append({"position": pos, "title": e.get("title", ""), "artists": e.get("artists") or [],
                    "duration": e.get("duration") or ""})
    return out


def _duration_secs(text) -> float:
    """A Discogs duration ("2:33", "1:02:10") in seconds; 0 when it is none."""
    try:
        parts = [int(x) for x in str(text or "").strip().split(":")]
    except ValueError:
        return 0.0
    secs = 0
    for x in parts:
        secs = secs * 60 + x
    return float(secs) if len(parts) >= 2 else 0.0


def release_secs(rel=None, det=None) -> list:
    """[(title, seconds)] of a release's audio tracks, MusicBrainz's (rel) or else Discogs's
    (det); a length not listed is 0."""
    if rel:
        return [(t.get("title") or (t.get("recording") or {}).get("title") or "",
                 float(t.get("length") or (t.get("recording") or {}).get("length") or 0) / 1000.0)
                for t in _mb_audio_tracks(rel)]
    if det:
        return [(t["title"], _duration_secs(t.get("duration"))) for t in _dg_tracks(det.get("tracklist"))]
    return []


def _mb_audio_tracks(rel) -> list:
    """A release's audio tracks in the order mb_tags.release_tags writes them."""
    return [t for m in mb_tags.audio_media(rel) for t in m.get("tracks") or []
            if not (t.get("recording") or {}).get("video")]


def _mb_group(http, rg_id, layer="cd"):
    """Every release of a MusicBrainz release group, with each one's tracks (recording, title,
    artist folded; name and length in seconds), disc layout, title and credit (folded): {"ids", "pressings", "whole"} - whole when the one page (100) read
    holds them all; None when it could not be read. layer: which layer of a hybrid SACD listed
    as media of their own each pressing's disc is (MED-22, mb_tags.one_layer)."""
    data = http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rg_id}"
                         "&inc=recordings+artist-credits+media&limit=100&fmt=json", "mb")
    if not data or not isinstance(data.get("releases"), list):
        return None
    pressings = []
    for r in data["releases"]:
        r = mb_tags.one_layer(r, layer)  # (MED-22: a hybrid SACD's layers one disc, the pick's layer)
        tracks = [{"recording": (t.get("recording") or {}).get("id") or "",
                   "title": mc.fold(t.get("title") or ""), "artist": mc.fold(ma.mb_credit(t) or ma.mb_credit(r)),
                   "name": t.get("title") or "", "secs": (t.get("length") or 0) / 1000.0}
                  for t in _mb_audio_tracks(r)]
        # (the tracks of each audio disc, and every medium: a DVD beside the CD changes the numbers)
        layout = (tuple(len([t for t in m.get("tracks") or [] if not (t.get("recording") or {}).get("video")])
                        for m in mb_tags.audio_media(r)), len(r.get("media") or []))
        pressings.append({"id": r.get("id"), "tracks": tracks, "layout": layout,
                          "title": mc.fold(r.get("title") or ""), "credit": mc.fold(ma.mb_credit(r))})
    count = data.get("release-count")
    whole = isinstance(count, int) and count <= len(data["releases"])
    return {"ids": {p["id"] for p in pressings}, "pressings": pressings, "whole": whole}


def _discogs_versions(http, master_id):
    """The release IDs of a Discogs master's versions (None when not all were read: one page of 100)."""
    data = http.get_json(f"https://api.discogs.com/masters/{master_id}/versions?per_page=100", "discogs")
    if not data or not isinstance(data.get("versions"), list):
        return None
    if int((data.get("pagination") or {}).get("pages") or 1) > 1:
        return None
    return {str(v.get("id")) for v in data["versions"]}


# Hosts that only add clues: their failures are told once for the run, never an album's
# reason code ("ctdb_unavailable" would send an album to retry for a missing clue)
CLUE_HOSTS = ("ocr", "gnudb", "acoustid", "ctdb")


outage_notes = ma.outage_notes      # {host: note} for hosts whose every call failed this run


# ORG-1: a MusicBrainz original's tags that are its pressing's: never written for an unproven album
_ORIGINAL_PRESSING = {"barcode", "catalognumber", "label", "releasecountry", "asin", "date", "media",
                      "script", "releasestatus", "musicbrainz_discid", "discogs_release_id", "discogs_uri",
                      "discogs_released", "discogs_year", "discogs_notes", "discogs_catalognumber"}
ALBUM_ONLY_HIDDEN = {"~remove", "~mb_original", "~mbw_original", "~copy_media", "~copy_barcode", "~shared_pressing", "~multiartist", "~absolutetracknumber", "~totalalbumtracks", "~albumartists",
                     "~albumartist_credit",
                     "~albumartistcomment", "~artists", "~artistcomment", "~artists_sort", "~artists_comments",
                     "~artists_countries", "~recordingtitle", "~recordingcomment", "~length", "~video", "~datatrack",
                     "~discpregap", "~silence", "~releasegroup", "~releasegroupcomment",
                     "~releasegroup_firstreleasedate", "~primaryreleasetype", "~secondaryreleasetype",
                     "~recording_firstreleasedate", "~iswc", "~workcomment", "~lyricistsort", "~writersort",
                     "~performance_attributes", "~discogs_albumartist_id", "~discogs_albumartists"}


class TaggerScriptError(Exception):
    """A tagger script that fails on a file (a function given the wrong arguments ...)."""


def run_tagger_scripts(scripts, tags: dict, hidden: dict, log=None, strip=True):
    """(tags, removed): the tags after Picard's tagger scripts, each in turn, with Picard's
    hidden variables (%_releasecomment%, %_totalalbumtracks% ...) to read. strip: whitespace
    stripped after each script, as Picard does on a track (picard/album.py) - not on a file
    (Track.update_file_metadata). hidden is updated with the hidden variables as the scripts
    leave them ($set(_shelf,...)), which the file naming script reads in Picard. A script
    that does not parse is skipped, as Picard skips it; one that fails while it runs raises
    TaggerScriptError."""
    import tagscript as ps
    m = ps.Metadata()
    for k, v in list(hidden.items()) + list(tags.items()):
        m[k] = v if isinstance(v, list) else [v]
    for text in scripts:
        try:
            ps.ScriptParser().eval(text, m)
        except ps.ScriptError as exc:
            if log is not None:
                log.warning("tagger script failed: %s", exc)
        except (TypeError, ValueError, OverflowError, MemoryError, RecursionError, IndexError, KeyError,
                ZeroDivisionError, AttributeError) as exc:
            raise TaggerScriptError(f"{type(exc).__name__}: {exc}") from None
        if strip:
            for k, vals in list(m.rawitems()):
                m[k] = [str(x).strip() for x in vals]
    out = {k: list(v) for k, v in m.rawitems() if not k.startswith("~")}
    gone = sorted(k for k in m.deleted_tags if not k.startswith("~") and k not in out)
    hidden.clear()
    hidden.update({k: list(v) for k, v in m.rawitems() if k.startswith("~") and k != "~remove"})
    return out, gone


_MBID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.IGNORECASE)


def plan_entry_files(a: dict) -> list:
    """The album's own files, from its plan entry (for a release the user chooses for it): a
    copy profile's earlier copy names the file it was copied from."""
    return sorted({fe.get("copy_of") or fe["src"] for fe in a.get("files") or [] if not fe.get("joined")} |
                  {x.get("file") for x in a.get("skipped") or [] if x.get("file")} |
                  set(a.get("album_files") or []) | set(a.get("excluded_files") or []))


def release_twin(ref: str):
    """TIE-1: ("mb", MBID) of MusicBrainz's entry of the same pressing a Discogs ref pairs with it
    ("discogs:123+<mbid>": the matcher's pick with its twin, as Use Suggested Pressing confirms it),
    else None."""
    ref = str(ref or "")
    if "+" not in ref:
        return None
    first, second = (x.strip() for x in ref.split("+", 1))
    one, two = parse_release_ref(first), parse_release_ref(second)
    return two if one[0] == "discogs" and two[0] == "mb" else None


def parse_release_ref(ref: str):
    """("mb", MBID) or ("discogs", "123") for a MusicBrainz or Discogs release link or ID
    ("https://musicbrainz.org/release/<mbid>", a bare MBID, "https://www.discogs.com/release/123-...",
    "discogs:123", "[r123]"); (None, "") otherwise. A pair "discogs:123+<mbid>" (TIE-1's suggestion of
    a Discogs pressing and MusicBrainz's entry of it: release_twin) is its first release."""
    ref = str(ref or "").strip()
    if "+" in ref:
        ref = ref.split("+", 1)[0].strip()
    m = re.search(r"musicbrainz\.org/release/" + _MBID.pattern, ref, re.IGNORECASE) or \
        (re.fullmatch(_MBID.pattern, ref, re.IGNORECASE) and re.match(_MBID.pattern, ref, re.IGNORECASE))
    if m:
        return "mb", m.group(1).lower()
    m = re.search(r"discogs\.com/(?:[^/?#]+/)?release/(\d+)", ref, re.IGNORECASE) or \
        re.fullmatch(r"(?:discogs:|\[?r)(\d+)\]?", ref, re.IGNORECASE)
    if m:
        return "discogs", m.group(1)
    return None, ""


# --------------------------------------------------------------------------
# Discogs release -> tags, with the Discogs Enrichment plugin's own code
# --------------------------------------------------------------------------
def _flatten_raw(tracklist, parent_position=None):
    """match_albums.flatten_tracklist, keeping each entry's own fields (artists...)."""
    out = []
    if parent_position is None:
        tracklist = ma.one_track_movements(tracklist)        # TRK-1
    for e in tracklist or []:
        if not isinstance(e, dict):
            continue
        kind = str(e.get("type_") or e.get("type") or "track").strip().casefold()
        if kind == "heading":
            continue
        if kind == "index":
            subs = _flatten_raw(e.get("sub_tracks"), parent_position=e.get("position") or "")
            if subs:
                for k, sub in enumerate(subs, 1):     # (CLS-4: the work its movements are of)
                    sub.setdefault("~index_work", (str(e.get("title") or "").strip(), k, len(subs)))
                out.extend(subs)
                continue
        d = dict(e)
        if parent_position is not None:
            d["~own_position"] = e.get("position") or ""   # (a movement's own: CRD-1 credits can name it)
        d["position"] = parent_position if parent_position is not None else (e.get("position") or "")
        if parent_position == "" and ma._HYPHEN_DISC.match(str(e.get("position") or "")):
            d["position"] = str(e.get("position"))         # (TRK-3)
        out.append(d)
    return out


class Meta:
    """The little of Picard's Metadata the plugin's merge code uses, over a tag dict."""

    def __init__(self, tags: dict):
        self.d = {k: [str(x) for x in (v if isinstance(v, list) else [v])] for k, v in tags.items()}

    def getall(self, k):
        return list(self.d.get(k, []))

    def get(self, k, default=""):
        v = self.d.get(k)
        return v[0] if v else default

    def __setitem__(self, k, v):
        self.d[k] = [str(x) for x in v] if isinstance(v, (list, tuple)) else [str(v)]

    def __contains__(self, k):
        return k in self.d

    def delete(self, k):
        self.d.pop(k, None)

    def keys(self):
        return list(self.d)


def shape_fields(fields: dict, s: dict, dm) -> dict:
    """The plugin's _shape_fields: style routing, then the field groups switched off and the
    protected tags dropped; notes only when imported."""
    fields = dm.apply_style_mode(dict(fields), s["style_mode"] or "separate")
    fields = dm.filter_fields(fields, marketplace=bool(s["marketplace"]), performers=bool(s["performers"]),
                              companies=bool(s["companies"]), identifiers=bool(s["identifiers"]),
                              protected=dm.parse_protected_tags(s["protected_tags"]))
    if not s["import_notes"]:
        fields.pop("discogs_notes", None)
    return fields


def _dg_artist_key(entry, dm) -> str:
    """A Discogs artist's name compared without case or spacing (and without Discogs'
    "(2)" suffix)."""
    name = dm.clean_artist_name(entry.get("name")) if dm is not None else entry.get("name")
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).casefold().split())


def _discogs_repeat(kept, entry, dm) -> bool:
    """Whether a Discogs artist entry names an artist already in `kept`: the same artist ID,
    or (where either has no ID) the same name. Same-named artists with their own IDs stay."""
    for k in kept:
        if entry.get("id") and k.get("id"):
            if str(entry["id"]) == str(k["id"]):
                return True
        elif _dg_artist_key(entry, dm) and _dg_artist_key(entry, dm) == _dg_artist_key(k, dm):
            return True
    return False


def dedupe_discogs_artists(artists, dm=None) -> list:
    """A Discogs credit with each artist once. Discogs credits one artist twice for a name in
    two scripts ("Mekong Delta = メコン・デルタ", both entries the same artist): the first
    credit is kept, with the join that followed the repeat."""
    kept = []
    for entry in artists or []:
        if not isinstance(entry, dict):
            continue
        if _discogs_repeat(kept, entry, dm):
            if kept:
                kept[-1] = dict(kept[-1], join=entry.get("join") or "")
            continue
        kept.append(entry)
    return kept


def _dedupe_tracklist(tracklist, dm):
    out = []
    for e in tracklist or []:
        if isinstance(e, dict) and (e.get("artists") or e.get("sub_tracks")):
            e = dict(e)
            if e.get("artists"):
                e["artists"] = dedupe_discogs_artists(e["artists"], dm)
            if e.get("sub_tracks"):
                e["sub_tracks"] = _dedupe_tracklist(e["sub_tracks"], dm)
        out.append(e)
    return out


def discogs_without_repeats(doc, dm=None):
    """A Discogs release or master (a copy) whose release and track credits name each artist
    once (dedupe_discogs_artists), its title without spaces around it (DGT-1)."""
    if not isinstance(doc, dict):
        return doc
    out = dict(doc)
    if isinstance(doc.get("title"), str) and doc["title"] != doc["title"].strip():
        out["title"] = doc["title"].strip()             # DGT-1: " Legrand Jazz + ..." (Discogs 6390588)
    if doc.get("artists"):
        out["artists"] = dedupe_discogs_artists(doc["artists"], dm)
        if len(out["artists"]) < len(doc["artists"]) and doc.get("artists_sort") and dm is not None:
            # Discogs' sort credit repeats the artist too ("Mekong Delta = Mekong Delta")
            out["artists_sort"] = dm.format_artist_credit([dict(a, anv="") for a in out["artists"]])
    if doc.get("tracklist"):
        out["tracklist"] = _dedupe_tracklist(doc["tracklist"], dm)
    return out


_BARCODE_TEXT = re.compile(r"[0-9][0-9 .\-]*[0-9]")


def barcode_digits(values):
    """BAR-10: a barcode is written as its digits ("72435-20811-27", "7 24352 08112 7" ->
    "724352081127"), the form a scanner reads and Discogs's and MusicBrainz's barcode searches
    find exactly (the spaced form matches loosely). Only a value of digits, spaces, dashes and
    dots whose digits make an EAN-8, UPC-A, EAN-13 or GTIN-14 length is rewritten; anything else
    ("none", a note) stays as it is. Repeats are written once."""
    one = isinstance(values, str)
    out = []
    for v in ([values] if one else list(values or [])):
        v = str(v).strip()
        digits = re.sub(r"\D", "", v)
        if _BARCODE_TEXT.fullmatch(v) and len(digits) in (8, 12, 13, 14):
            v = digits
        if v and v not in out:
            out.append(v)
    return (out[0] if out else "") if one and len(out) <= 1 else out


def _credit_scope(det, dm):
    """CRD-1: (the release's album-wide credits, [(credit, the normalized positions it names)]
    for its credits that name their tracks). A credit whose track list cannot be matched to the
    release's positions is left out - never spread to every track. None where the plugin cannot
    read track lists (it then writes its credits as it always has)."""
    if not hasattr(dm, "split_scoped_credits") or not isinstance(det, dict):
        return None
    wide, scoped = dm.split_scoped_credits(det.get("extraartists") or [])
    positions = dm.release_positions(det.get("tracklist"))
    named, video = [], []
    for credit in scoped:
        if not str(credit.get("tracks") or "").strip():
            # CRD-1b: a role naming a video disc, no tracks listed: that disc's tracks only
            kind = dm.video_disc_of_role(credit.get("role")) if hasattr(dm, "video_disc_of_role") else ""
            if kind:
                video.append((credit, kind))
            continue
        names = dm.credit_track_positions(credit.get("tracks"), positions)
        if names:
            named.append((credit, set(names)))
    if hasattr(dm, "track_own_credits"):
        named += dm.track_own_credits(det.get("tracklist"))      # CRD-3: the tracks' own credits
    return wide, named, video


# CRD-1b: the Discogs format names of each kind of video disc a role can name
_VIDEO_DISCS = {"blu-ray": ("blu-ray", "blu-ray-r", "bd"),
                "dvd": ("dvd", "dvdr", "dvd-r", "hd dvd", "hd dvd-r")}


_VIDEO_POS_KIND = re.compile(r"^\s*(?:(bd|blu-?ray|br)|((?:hd-?)?dvd))", re.I)


def _video_kind_of(medium, position="", det=None) -> set:
    """CRD-1b: the kinds of video disc a track is on: {"blu-ray", "video"}, {"dvd", "video"},
    {"video"} or none - from its position where that names a video disc of the release
    ("BD1-3", "DVD2-1", "BR-4": MED-16), else from its medium ("Blu-ray, Album, Stereo")."""
    if position and isinstance(det, dict) and ma._video_medium(position, det):
        m = _VIDEO_POS_KIND.match(str(position))
        return {"blu-ray" if m and m.group(1) else "dvd" if m and m.group(2) else "video", "video"}
    name = mc.fold(str(medium or "").split(",")[0])
    for kind, names in _VIDEO_DISCS.items():
        if name in {mc.fold(n) for n in names}:
            return {kind, "video"}
    return {"video"} if name in ("vhs", "laserdisc", "umd", "betamax", "video", "cdv", "vcd", "svcd") else set()


def _track_credits(entry, scope, s, dm, medium="", det=None) -> dict:
    """CRD-1: the credits naming this Discogs track (its position, its position within its
    work, or one of its movements': "CD6-3a" names the work "CD6-3"), and CRD-1b the video
    roles of its own disc's kind (_video_kind_of: its position on DET, or MEDIUM, the track's
    format "Blu-ray, ..."), each tag with the album-wide credits of that tag beside them, shaped
    as the album's fields are. {} when none names it."""
    if not scope or not (scope[1] or (len(scope) > 2 and scope[2])):
        return {}
    keys = {dm.normalize_position(entry.get(k)) for k in ("position", "~own_position")} - {""}
    mine = [c for c, names in scope[1]
            if keys & names or any(ma._movement_of(n, k) for n in names for k in keys)] if keys else []
    kinds = _video_kind_of(medium, entry.get("position"), det)
    mine += [c for c, kind in (scope[2] if len(scope) > 2 else ()) if kind in kinds]
    if not mine:
        return {}
    combined = dm.extract_credits(list(scope[0]) + mine)
    own = {k: combined[k] for k in dm.extract_credits(mine) if k in combined}
    return shape_fields(own, s, dm)


def credits_read(tags_mb, ps, dparts, det, es) -> dict:
    """REP-2: {"musicbrainz": bool, "discogs": bool, "discogs_performers": bool, "protected": [..]}:
    whether each database's credits were read whole and placed per track for these targets
    (a plan takes back only credits a database read so no longer gives a file)."""
    ps, es = ps or {}, es or {}
    mb = bool(tags_mb) and bool(ps.get("release_ars")) and bool(ps.get("track_ars"))
    dg = bool(dparts) and dparts[1] is not None and isinstance(det, dict) and bool(det.get("extraartists"))
    protected = sorted(p.lower() for p in re.split(r"[,\s]+", str(es.get("protected_tags") or "")) if p)
    return {"musicbrainz": mb, "discogs": dg, "discogs_performers": bool(es.get("performers", True)),
            "protected": protected}


def _with_pooled_credits(tracks, others, base, det, own_base, dm, es, classical_on, album_f):
    """CRD-2: TRACKS (a Discogs release's, each file's) with the credits the album's other pooled
    releases (OTHERS, without their edition credits) scope to their tracks - on the track of the
    same title (discogs_mapping.pooled_track_credits), each such tag with the album's names of it
    (ALBUM_F) beside (merge_track_credits: the track's tag replaces the album's). The base's own
    are placed so too when TRACKS are not the base's (OWN_BASE false: its tracks did not line up
    with your files, the pick's are used), never the pick's own twice."""
    releases = list(others)
    if not own_base:
        releases = [discogs_without_repeats(base, dm)] + [r for r in releases if str(r.get("id")) != str(det.get("id"))]
    if not releases:
        return tracks
    per, _wide = dm.pooled_track_credits([t.get("title") for t in tracks], releases)
    out = []
    for t, more in zip(tracks, per):
        if more:
            more = shape_fields(more, es, dm)
            more = classical_mod.discogs_roles(more) if classical_on else more
        if more:
            t = dict(t)
            t["~credits"] = dm.merge_track_credits(t.get("~credits"), more, album_f)
        out.append(t)
    return out


def with_track_credits(album: dict, track) -> dict:
    """CRD-1: a Discogs release's album fields with one track's own scoped credits (from
    discogs_parts) in them - the fields that track is tagged with."""
    extra = (track or {}).get("~credits") if isinstance(track, dict) else None
    return {**album, **extra} if extra else album


def _unheld_digital_media(rel, slots):
    """MED-20: positions of a MusicBrainz release's download media ("Digital Media") that come
    after its last physical medium, when the release has physical media and none of the
    tracks in SLOTS (the release's entries your files are) is on them; else an empty set."""
    media = rel.get("media") or []
    kinds = {int(m.get("position") or d): mc.media_kind(m.get("format")) for d, m in enumerate(media, 1)}
    video = {int(m.get("position") or d) for d, m in enumerate(media, 1)
             if str(m.get("format") or "").casefold() in mb_tags.VIDEO_FORMATS}
    # (the physical audio discs: a video disc after them is MED-17's, left out of the count too)
    physical = [p for p, k in kinds.items() if k != "digital" and p not in video]
    digital = {p for p, k in kinds.items() if k == "digital"}
    if not physical or not digital or any(p < max(physical) for p in digital):
        return set()
    keys = mb_tags.track_keys(rel)
    held = {keys[k][0] for k in slots if k < len(keys)}
    return set() if held & digital else digital


def _disc_layer(album, tracks) -> str:
    """MED-22: which layer of a hybrid SACD one disc of your copy is: "cd" for CD-quality audio
    (16-bit/44.1 kHz: only the CD layer holds that), and for a disc whose files mix the two;
    else the SACD layer of its files' channel layout ("multichannel" when a file has more than
    two channels or names its multichannel area, else "stereo"). Files that carry no audio
    facts: the copy's (album "audio")."""
    facts = [t.get("audio") for t in tracks if t.get("audio")]
    if facts and len(facts) == len(tracks):
        hi = [(a.get("bits") or 0) > 16 or (a.get("rate") or 0) > 48000 or bool(a.get("sacd_area")) for a in facts]
        if not all(hi):
            return "cd"
    else:
        audio = album.get("audio") or {}
        if not (audio.get("hires") or audio.get("sacd")):
            return "cd"
        facts = tracks
    lays = {mc.layout_of_channels(a.get("channels"), a.get("sacd_area")) for a in facts}
    return "multichannel" if "multichannel" in lays else "stereo"


def _layer_prefer(album, rel, box=None) -> dict:
    """MED-22: {disc of the release, as mb_tags.one_layer numbers them: the layer your copy's
    disc is (_disc_layer)}. Disc by disc where your files' discs are the release's audio discs
    (your disc n its n-th): a rip of disc 1's CD layer and disc 2's SACD layer takes each from
    its own. Otherwise (one folder of every disc, no disc tags) every disc takes your copy's
    layer as a whole; one disc of the set in a folder of its own (box: its number among the
    audio discs) likewise."""
    groups = mb_tags.layer_groups(rel)
    audio = [k for k, g in enumerate(groups, 1)
             if str(g[0].get("format") or "").casefold() not in mb_tags.VIDEO_FORMATS]
    tracks = album.get("tracks") or []
    discs = sorted({int(t.get("disc") or 1) for t in tracks})
    whole = _disc_layer(album, tracks)
    out = {k: whole for k in audio}
    if not box and discs == list(range(1, len(audio) + 1)):
        for d in discs:
            out[audio[d - 1]] = _disc_layer(album, [t for t in tracks if int(t.get("disc") or 1) == d])
    return out


_LAYER_FOLDER = re.compile(r"\((SACD(?: Stereo| Multichannel)?)\)\s*$", re.I)


def _layer_copies(files, metas):
    """MED-22c: an album folder holding a disc's CD-layer copy beside copies of its SACD layers
    ("Disc 01", "Disc 01 (SACD Stereo)", "Disc 01 (SACD Multichannel)", "Disc 02"; or, as an
    earlier job filed them, "Disc 01", "Disc 02" and "Disc 03" the SACD layers, "Disc 04"): [the
    files of each copy] - the CD layer's with the discs of no layer (the bonus CD) - when a
    disc is there twice: an SACD layer's files numbered as a disc the others hold, or with that
    disc's titles. Each file's layer from its media tag (as TagMender wrote it), its SACD_AREA
    tag, else its folder's "(SACD Stereo)". None for any other album (version folders "2.0/"
    and "5.1/", a copy of disc 1's CD layer and disc 2's SACD layer)."""
    bucket = {}
    for f in files:
        m = metas.get(f) or {}
        label = mb_tags.layer_label((m.get("media") or [""])[0])
        if not label:
            lay = mc.layout_of_channels(0, (m.get("sacd_area") or [""])[0])
            label = {"stereo": "SACD Stereo", "multichannel": "SACD Multichannel"}.get(lay, "")
        if not label:
            got = _LAYER_FOLDER.search(Path(f).parent.name)
            label = got.group(1) if got else ""
        bucket.setdefault(label.casefold(), []).append(f)
    if len(bucket) < 2 or "" not in bucket:
        return None
    # (MED-22, wave D review W5: every file carrying one MusicBrainz release ID and no folder named
    # as a layer - one release's layers as TagMender tagged them, its media tags written: one album
    # again, never split by the media tags its own job wrote - c0864)
    ids = {tuple((metas.get(f) or {}).get("musicbrainz_albumid") or (metas.get(f) or {}).get("musicbrainz album id")
                 or ()) for f in files}
    if len(ids) == 1 and next(iter(ids)) and not any(_LAYER_FOLDER.search(Path(f).parent.name) for f in files):
        return None
    where = {}
    for k, fs in bucket.items():
        for f in fs:
            where.setdefault(Path(f).parent, set()).add(k)
    if any(len(v) > 1 for v in where.values()) or any(mc.parse_version(d.name) for d in where):
        return None                              # (a folder of two layers; version folders: one album)

    def discs(fs):
        """{disc number: (its titles, whether a media tag names a hybrid SACD's layer)}"""
        out = {}
        for f in fs:
            m = metas.get(f) or {}
            try:
                n = int(str((m.get("discnumber") or ["1"])[0]).partition("/")[0] or 1)
            except ValueError:
                n = 1
            fam, kind = mb_tags._layer_kind((m.get("media") or [""])[0])
            got = out.setdefault(n, (set(), [False]))
            got[0].add(mc.fold((m.get("title") or [Path(f).stem])[0]))
            got[1][0] = got[1][0] or (bool(kind) and "hybrid" in fam) or Path(f).parent in unsure
        return out
    # MED-22c: a folder of no layer whose audio is no CD's (hi-res, SACD_AREA naming none) is a
    # layer nothing tells: held on its own, said why - never taken for the CD layer's copy
    unsure = {d for d in where if "" in where[d] and _hires_folder([f for f in bucket[""] if Path(f).parent == d])}
    cd = discs(bucket[""])
    # (the same titles only where a media tag names a hybrid SACD's layer, or the folder of no
    # layer is hi-res: a CD and an SACD of one album, two discs of their own, are never one disc
    # twice)
    twice = any(n in cd or (len(t) > 1 and any(t == c[0] and (hy[0] or c[1][0]) for c in cd.values()))
                for k, fs in bucket.items() if k for n, (t, hy) in discs(fs).items())
    if not twice:
        return None
    out = [(bucket[k], "", _LAYER_LABELS.get(k, "")) for k in sorted(bucket) if k]
    plain = [f for f in bucket[""] if Path(f).parent not in unsure]
    lost = "which SACD layer this disc is cannot be told (no SACD area or media tag names it)"
    out += [([f for f in bucket[""] if Path(f).parent == d], lost, "") for d in sorted(unsure)]
    if plain:
        out.insert(0, (plain, "", ""))
    return out


def _copy_name(part) -> str:
    """A copy of one release's discs or layers as a log names it: its album folder, with the
    folders inside it that hold its files (MED-22c: three copies of one album folder are
    "Album/Disc 01+Disc 02", "Album/Disc 01 (SACD Stereo)", never the album folder three times)."""
    dirs = sorted({Path(f).parent for f in part.files})
    if dirs and all(d != Path(part.folder) for d in dirs):
        return f"{Path(part.folder).name}/" + "+".join(d.name for d in dirs)
    return Path(part.folder).name


# MED-22c: a layer copy's label (as _layer_copies buckets them) and the media its files are of
_LAYER_LABELS = {"sacd stereo": "SACD Stereo", "sacd multichannel": "SACD Multichannel", "sacd": "SACD"}
_LAYER_MEDIA = {"SACD Stereo": "Hybrid SACD (SACD layer, 2 channels)",
                "SACD Multichannel": "Hybrid SACD (SACD layer, multichannel)", "SACD": "Hybrid SACD (SACD layer)"}


def _own_layer(prop, g):
    """MED-22c (decided 2026-11-21): a copy of an SACD layer beside its disc's CD-layer copy
    (Group.layer) keeps the layer its own files name when the release names none for it - Discogs
    lists the disc once, so a copy tagged from Discogs alone (MusicBrainz busy, or no MusicBrainz
    entry) has none - or names the CD layer for it (a copy MusicBrainz's match aimed at the CD
    layer's medium): "~layer" (its own folder, "Disc 01 (SACD Stereo)", never the CD layer's
    "Disc 01") and its layer's media (its files' own media tag where that names the layer), never
    the Discogs format of the disc. Its files' tags are its proof: their media or SACD_AREA tag
    naming the layer; a folder's "(SACD Stereo)" alone counts only for DSD-derived audio (88.2 or
    176.4 kHz, DSD) - a hi-res download in a folder you named so is left as it was. A target
    naming an SACD layer of the release is left as it is. PROP (and its parts), changed."""
    label = getattr(g, "layer", "")
    if not label:
        return prop
    own, told = {}, False
    for f in g.files:
        m = ex.read_meta(f) or {}
        media = str((m.get("media") or [""])[0])
        area = mc.layout_of_channels(0, (m.get("sacd_area") or [""])[0])
        if mb_tags.layer_label(media) == label:
            own[os.path.realpath(str(f))] = media
            told = True
        elif area and _LAYER_LABELS.get(f"sacd {area}") == label:
            told = True
    if not told and not _dsd_derived(g.files):
        return prop
    fallback = _LAYER_MEDIA.get(label, "")
    for q in [prop] + list(getattr(prop, "parts", None) or []):
        for f, t in zip(q.files or [], q.targets or []):
            kind = mb_tags._layer_kind(str((t.get("media") or [""])[0]))[1]
            if (t.get("~layer") and kind != "cd") or kind not in ("", "cd"):
                continue
            t["~layer"] = [label]
            media = own.get(os.path.realpath(str(f))) or fallback
            if media:
                t["media"] = [media]
                if isinstance(getattr(q, "provenance", None), dict):
                    q.provenance["media"] = "tagmender"
    return prop


def _dsd_derived(files) -> bool:
    """MED-3: every one of these files is DSD, or DSD64 converted (88.2 or 176.4 kHz)."""
    import mutagen
    if not files:
        return False
    for f in files:
        try:
            rate = int(getattr(mutagen.File(f).info, "sample_rate", 0) or 0)
        except Exception:
            return False
        if rate not in (88200, 176400) and rate < 2822400:
            return False
    return True


def _hires_folder(files) -> bool:
    """Every one of these files holds audio no CD holds (past 16-bit or 48 kHz)."""
    import mutagen
    if not files:
        return False
    for f in files:
        try:
            info = mutagen.File(f).info
        except Exception:
            return False
        if not ((getattr(info, "bits_per_sample", 0) or 0) > 16 or (getattr(info, "sample_rate", 0) or 0) > 48000):
            return False
    return True


def _set_layer_tracks(album, rel, n):
    """MED-22c / DUP-1: the [[medium position, track index]] of each track of a set joined by its
    folders (album "~set_discs": _forced's DSC-10 / SET-1 discs, each folder read as the medium the
    release index placed it on) when the release lists a hybrid SACD's layers as media of their own
    and the folders hold every audio medium, layers included, track for track - else None (one
    layer per disc, as mb_tags.one_layer numbers them)."""
    if not album.get("~set_discs") or not any(len(g) > 1 for g in mb_tags.layer_groups(rel or {})):
        return None
    keys = mb_tags.track_keys(rel)
    trs = album.get("tracks") or []
    if len(keys) != n or len(trs) != n:
        return None
    try:
        want = [(int(t.get("disc") or 0), int(t.get("num") or 0) - 1) for t in trs]
    except (TypeError, ValueError):
        return None
    if len(set(want)) != n or set(want) != {(int(p), int(k)) for p, k in keys}:
        return None
    return [list(w) for w in want]


def _layer_copy(rel, tags, vtracks=None) -> list:
    """MED-22c (decided 2026-11-16): a copy of a hybrid SACD's SACD layers - one disc's stereo or
    multichannel layer, or both of them in one copy - is numbered by the physical disc as MED-22
    counts them (Billy Joel - Piano Man 50th, CD layer, stereo and multichannel SACD layers of
    disc 1 and a bonus CD: its layers' copy is disc 1 of 2, never discs 2 and 3 of 4), its media
    and tracks its own layer's, and each of its files carries "~layer" ("SACD Stereo", "SACD
    Multichannel", "SACD": mb_tags.layer_label) - the planner files it in "Disc 01 (SACD
    Stereo)" beside the CD layer's "Disc 01". Version folders (VTRACKS: [[medium position, track
    index]], match_core.version_view) are numbered here; other copies were numbered by
    mb_tags.one_layer already. Only an SACD layer of a disc listed as two layers or more; the
    label follows the layer, whatever else the copy holds (a copy of every disc in one SACD
    layer too: a CD layer's copy arriving later is filed beside it, in the plain "Disc 01").
    TAGS unchanged otherwise."""
    groups = mb_tags.layer_groups(rel or {})
    if not tags or not any(len(g) > 1 for g in groups):
        return tags
    media = rel.get("media") or []
    at = {int(m.get("position") or k): m for k, m in enumerate(media, 1)}
    disc_of = {id(m): k for k, g in enumerate(groups, 1) for m in g}
    joined = {id(m) for g in groups if len(g) > 1 for m in g}
    one = mb_tags.one_layer(rel)
    out = [dict(t) for t in tags]
    if vtracks:
        if len(vtracks) != len(out) or any(int(p) not in at for p, _k in vtracks):
            return tags
        mine = [at[int(p)] for p, _k in vtracks]
        total = str(mb_tags.disc_total(one, media={disc_of[id(m)] for m in mine}))
        for t, m in zip(out, mine):
            t["discnumber"], t["totaldiscs"] = [str(disc_of[id(m)])], [total]
    else:
        mine = []
        for t in out:
            try:
                disc = int(str((t.get("discnumber") or ["1"])[0]).partition("/")[0])
            except ValueError:
                return tags
            fmt = str((t.get("media") or [""])[0])
            g = groups[disc - 1] if 0 < disc <= len(groups) else []
            m = next((x for x in g if x.get("format") == fmt), None)
            if m is None:
                return tags
            mine.append(m)
    for t, m in zip(out, mine):
        label = mb_tags.layer_label(m.get("format")) if id(m) in joined else ""
        if label:
            t["~layer"] = [label]
    return out


# MED-22d: the fields a layer's copy of a track keeps as its own layer's (the rest are its
# physical disc's: the CD layer's track's)
_LAYER_OWN = {"musicbrainz_trackid", "musicbrainz_recordingid", "isrc", "media", "discnumber", "totaldiscs",
              "tracknumber", "totaltracks", "~layer", "~version", "~absolutetracknumber", "~totalalbumtracks",
              "~discpregap", "~length", "~video", "~recordingcomment", "~recording_firstreleasedate",
              "~recordingtitle", "~musicbrainz_tracknumber"}


def _one_disc_tracks(rel, tags, ps, dg_tracks):
    """MED-22d (decided 2026-11-20): the layers of one hybrid SACD are one physical disc, so each
    copy of a track - the CD layer's, the stereo or multichannel SACD layer's - carries the same
    track-level values: its title, credits, work, composers, language and disc subtitle are the
    CD layer's track's (an SACD's areas listed apart with no CD layer: its first area's, their
    disc subtitle only where they share it), and its Discogs track the one the CD layer's copy
    takes (Discogs lists the disc once: _one_disc_discogs). Only the layer's own fields stay (_LAYER_OWN: its media name, release track ID, numbering, and the
    recording ID and ISRC of a mix the release lists as another recording - a quadraphonic mix
    with no work links). TAGS are matched to the release by their release track IDs.
    The CD layer's copy keeps its own media as before (a Discogs-preferred profile's "SACD,
    Hybrid, ...": the edition reads SACD from it, so its folder stays "[2015 SACD]").
    (tags, [the Discogs track of each file] or None to keep the matched ones)."""
    groups = mb_tags.layer_groups(rel or {})
    if not tags or not any(len(g) > 1 for g in groups):
        return tags, None
    where, ref_of = {}, {}
    for d, g in enumerate(groups, 1):
        for m in g:
            for k, t in enumerate(m.get("tracks") or ()):
                if t.get("id"):
                    where[t["id"]] = (d, m, k)
        if len(g) > 1:
            kinds = [mb_tags._layer_kind(m.get("format"))[1] for m in g]
            ref_of[d] = g[kinds.index("cd")] if "cd" in kinds else g[0]
    locs = [where.get(str((t.get("musicbrainz_trackid") or [""])[0])) for t in tags]
    layered = {i for i, loc in enumerate(locs) if loc and loc[0] in ref_of}
    if not any(locs[i][1] is not ref_of[locs[i][0]] for i in layered):
        return tags, None                          # (the CD layer's copy: its own values already)
    whole = mb_tags.release_tags(rel, ps)
    keys = mb_tags.track_keys(rel)
    if len(keys) != len(whole):
        return tags, None
    at = {(int(p), int(k)): j for j, (p, k) in enumerate(keys)}
    # (an SACD's areas listed apart with no CD layer: their disc subtitle is shared only where
    # every area has the same - else each keeps its own medium's title, as before)
    own_title = {d for d, g in enumerate(groups, 1) if d in ref_of and ref_of[d] is g[0]
                 and "cd" not in [mb_tags._layer_kind(m.get("format"))[1] for m in g]
                 and len({str(m.get("title") or "") for m in g}) > 1}
    out = []
    for i, t in enumerate(tags):
        loc = locs[i]
        ref = ref_of.get(loc[0]) if loc else None
        j = at.get((int(ref.get("position") or 0), loc[2])) if ref is not None and ref is not loc[1] else None
        if j is None:
            out.append(t)
            continue
        keep = _LAYER_OWN | ({"discsubtitle"} if loc[0] in own_title else set())
        same = {k: v for k, v in whole[j].items() if k not in keep}
        same.update({k: v for k, v in t.items() if k in keep})
        out.append(same)
    return out, _one_disc_discogs(groups, ref_of, locs, out, dg_tracks)


def _one_disc_discogs(groups, ref_of, locs, tags, dg_tracks):
    """MED-22d: each file's Discogs track - the one the CD-layer copy of its disc takes, numbered
    as the file's own layer is (a CD layer's bonus tracks are no SACD layer's: "3 of 3", never
    "3 of 5") - or None to keep the matched ones. Discogs lists the disc once: its audio discs,
    in order, are the release's physical ones, each only where it lists as many tracks as the
    disc's CD layer and most of their titles are that layer's (a bonus CD listed first is not
    disc 1)."""
    audio = [d for d, g in enumerate(groups, 1)
             if str(g[0].get("format") or "").casefold() not in mb_tags.VIDEO_FORMATS]
    discs = list(dict.fromkeys(str(t.get("discnumber")) for t in dg_tracks or ()))
    if not dg_tracks or len(discs) != len(audio) or not all(locs):
        return None
    by = {d: [t for t in dg_tracks if str(t.get("discnumber")) == x] for d, x in zip(audio, discs)}
    fits = {}
    out = []
    for (d, m, k), t in zip(locs, tags):
        own, lead = by.get(d), ref_of.get(d, m)
        mine = lead.get("tracks") or ()
        if own is None or len(own) != len(mine) or k >= len(own):
            return None
        if d not in fits:
            same = sum(1 for a, b in zip(mine, own) if mc.title_sim(str(a.get("title") or ""),
                                                                    str(b.get("title") or "")) >= 0.6)
            fits[d] = 2 * same > len(mine)
        if not fits[d]:
            return None
        x = copy.deepcopy(own[k])
        for f in ("tracknumber", "totaltracks", "discnumber", "totaldiscs"):
            if t.get(f):
                x[f] = str(t[f][0])
        out.append(x)
    return out


def _area_copy(rel, tags, vtracks, album) -> list:
    """MED-22c: version folders of an SACD the release lists as one disc naming no layer
    ("Hybrid SACD": Kodo - One Earth Tour Special, SICL-10001, ripped from its ISO to "Stereo/"
    and "Multichannel/") are that disc's stereo and multichannel areas: each file carries
    "~layer" ("SACD Stereo", "SACD Multichannel") from its folder's layout, so they are filed as
    "Disc 01 (SACD Stereo)" and "Disc 01 (SACD Multichannel)" in the one album folder. TAGS
    unchanged otherwise (a layer _layer_copy labelled, a DVD's mixes, no version folders)."""
    if not tags or not vtracks or len(vtracks) != len(tags) or any(t.get("~layer") for t in tags):
        return tags
    at = {int(m.get("position") or k): m for k, m in enumerate((rel or {}).get("media") or [], 1)}
    lays = album.get("version_discs") or {}
    files = album.get("tracks") or []
    if len(files) != len(tags):
        return tags
    out = []
    for t, (p, _k), f in zip(tags, vtracks, files):
        fmt = (at.get(int(p)) or {}).get("format")
        lay = lays.get(f.get("disc") or 1)
        if mc.medium_type(fmt) != "sacd" or mc.medium_layout(fmt) or lay not in ("stereo", "multichannel"):
            return tags
        # (its layer's own media name, as MusicBrainz names a layer listed apart: "Hybrid SACD
        # (SACD layer, 2 channels)", "SACD (multichannel)")
        area = "2 channels" if lay == "stereo" else "multichannel"
        media = f"{fmt} (SACD layer, {area})" if "hybrid" in str(fmt).casefold() else f"{fmt} ({area})"
        out.append(dict(t, media=[media], **{"~layer": ["SACD Stereo" if lay == "stereo" else "SACD Multichannel"]}))
    return out


def _uniform_layer(prefer) -> str:
    """MED-22: the one layer a {disc: layer} map names for every disc ("cd" when they differ)."""
    kinds = set((prefer or {}).values())
    return kinds.pop() if len(kinds) == 1 else "cd"


def _box_medium(rel, box, src) -> int:
    """BOX-2: the MusicBrainz medium position of a lone disc: a MusicBrainz pick numbers its discs
    as audio discs only (_audio_position); a Discogs pick as its track positions do, a video disc
    listed first counted - the same as the medium position (the media counts agree: "same")."""
    return _audio_position(rel, box) if src == "mb" else box


def _audio_position(rel, n) -> int:
    """BOX-2: the medium position of the release's n-th audio disc (the candidate's disc n): a
    video disc listed first is no disc of the candidate's (DVD-Video, CD, CD: disc 2 is medium
    3). n itself when the release has no such disc."""
    audio = [m.get("position") or k for k, m in enumerate(rel.get("media") or [], 1)
             if str(m.get("format") or "").casefold() not in mb_tags.VIDEO_FORMATS]
    return int(audio[n - 1]) if 0 < n <= len(audio) else n


def _without_box_vinyl(rel, ps):
    """MED-19: release_tags of a MusicBrainz release mixing CDs (or a download) with vinyl or
    tape, without the vinyl's and tape's media; None when it mixes none."""
    kinds = {m.get("position"): mc.media_kind(m.get("format")) for m in rel.get("media") or ()}
    if not (set(kinds.values()) & {"vinyl", "cassette"} and set(kinds.values()) & {"cd", "digital"}):
        return None
    drop = {int(p) for p, k in kinds.items() if p and k in ("vinyl", "cassette")}
    return mb_tags.release_tags(rel, ps, without=drop)


def _cue_counts(text) -> dict:
    """{file name named by a FILE line (case-folded): its TRACK ... AUDIO count} of a cue sheet."""
    counts, current = {}, None
    for line in str(text or "").splitlines():
        m = re.match(r'\s*FILE\s+"?(.+?)"?(?:\s+(?:WAVE|FLAC|MP3|AIFF|BINARY|MOTOROLA))?\s*$', line, re.I)
        if m:
            current = Path(m.group(1).strip().replace("\\", "/")).name.casefold()
            counts.setdefault(current, 0)
            continue
        if current is not None and re.match(r"\s*TRACK\s+\d+\s+AUDIO", line, re.I):
            counts[current] += 1
    return counts


def _cue_tracks_of(path) -> int:
    """REC-1: how many tracks a cue sheet gives this one file: a cue in its folder whose FILE line
    names it, or one named as the file ("x.cue", "x.flac.cue") naming one file only (the WAV it
    was ripped to, converted since); or the cue sheet the file carries itself (a FLAC's CUESHEET
    block or CUESHEET tag). 0 when no cue sheet speaks of it."""
    path = Path(path)
    most = 0
    try:
        cues = [c for c in path.parent.iterdir() if c.suffix.casefold() == ".cue" and c.is_file()]
    except OSError:
        cues = []
    for cue in cues:
        try:
            counts = _cue_counts(ma._read_log(cue))
        except OSError:
            continue
        mine = counts.get(path.name.casefold())
        stem = cue.stem
        if Path(stem).suffix.casefold() in ex.AUDIO_EXT:
            stem = Path(stem).stem                        # ("CDImage.flac.cue": the image's own)
        if mine is None and stem.casefold() == path.stem.casefold() and len(counts) == 1:
            # (the image converted since - "x.wav" named, "x.flac" here - the cue named as it is)
            mine = next(iter(counts.values()))
        most = max(most, mine or 0)
    if path.suffix.casefold() == ".flac":
        try:
            from mutagen.flac import FLAC
            f = FLAC(str(path))
            sheet = getattr(f, "cuesheet", None)
            if sheet is not None:
                # (the lead-out is a track of its own there, numbered 170 on a CD)
                most = max(most, len([t for t in sheet.tracks if 0 < int(t.track_number) < 100
                                      and getattr(t, "type", 0) == 0]))
            for text in (f.tags or {}).get("cuesheet", []) if f.tags else []:
                counts = _cue_counts(text)
                most = max(most, max(counts.values()) if counts else 0)
        except Exception:
            pass
    return most


def _without_box_extra(rel, ps):
    """MED-23: release_tags of a MusicBrainz CD box without its DVD-Audio / Blu-ray Audio media
    and its downloads after the last physical disc (those not counted in the total, MED-20);
    None when it has neither (match_albums.mb_candidate marks the same media)."""
    audio = mb_tags.audio_media(rel)
    pos = [int(m.get("position") or d) for d, m in enumerate(audio, 1)]
    kinds = [mc.media_kind(m.get("format")) for m in audio]
    if not any(k == "cd" and not mc.hires_media([m.get("format")]) for k, m in zip(kinds, audio)):
        return None
    physical = [p for p, k in zip(pos, kinds) if k != "digital"]
    download = {p for p, k in zip(pos, kinds) if k == "digital" and physical and p > max(physical)}
    hires = {p for p, k, m in zip(pos, kinds, audio)
             if k != "cd" and ma._DVD_AUDIO.search(str(m.get("format") or ""))}
    if not download and not hires:
        return None
    return mb_tags.release_tags(rel, ps, without=download | hires, uncounted=download or None)


# ORG-1: the Picard credit tags Discogs' roles go to (discogs_mapping.CREDIT_ROLE_TO_TAG's)
_CREDIT_TAGS = {"producer", "engineer", "mixer", "remixer", "arranger", "conductor", "lyricist", "composer",
                "writer", "director", "djmixer"}
# ORG-1: a Discogs track's fields that are its pressing's (numbering, media): your pick's, never the base's
_PICK_TRACK_KEYS = ("tracknumber", "totaltracks", "discnumber", "totaldiscs", "media", "discsubtitle",
                    "~box_vinyl")
# ORG-1: what your copy was made from as MusicBrainz names the medium (the plugin's MEDIA_OF_KIND)
_MEDIA_OF_KIND = {"digital": "Digital Media", "vinyl": "Vinyl", "cassette": "Cassette", "cd": "CD"}
ORG_MIN_ARTIST = 0.4          # ORG-1: an artist this unlike yours is another's album (the plugin's ALBUM_MIN_ARTIST)
# ORN-1: the album's original release by its names, when only the matcher's numbers say no
ORN_MIN_SIM = 0.85            # (album artist and album title, each, at least this alike)
ORN_LOOKUPS = 10              # (the named candidates whose release groups are read, at most)
ORN_VARIOUS_SHARE = 0.9       # (F6: a "Various Artists" album's lengths agreeing, at least this share)
ORN_VARIOUS_MIN_TRACKS = 6    # (F6, R3: a "Various Artists" album's agreeing lengths, at least this many)
ORN_GATES = re.compile(r"track count differs$|only \d+% of durations agree$|confidence [\d.]+ < [\d.]+$|"
                       r"\d+ files share their track numbers on one disc\b|"
                       r"runner-up \S+ within [\d.]+ points \(likely another pressing\)$|"
                       r"pressing chosen by track lengths alone; ")
ORN_FIELDS = ("album", "albumartist", "albumartists", "albumartistsort", "musicbrainz_albumartistid",
              "originaldate", "originalyear", "releasetype", "compilation")


ALBUM_MIN_CONFIDENCE = 50.0      # PRF-1 (C): below, a Discogs candidate is not the album (the plugin's)


def _album_discogs_pick(out, avoid=()) -> str:
    """PRF-1 (C): the Discogs release of the album an unproven album's Discogs tags come from when
    MusicBrainz links none (the plugin's album_pick): one the matcher scored whose tracks fit your
    files, at least ALBUM_MIN_CONFIDENCE, its artist yours - one your copy proves with nothing
    against it first, then the same artist and title, then nothing of your copy against it (PRF-6:
    never an MP3 download ahead of your FLACs' release; PRF-7: nor one in AVOID, a release your copy's
    format rules out), then the most confident. "" when none."""
    cands = [x for x in (out or {}).get("discogs_scored") or () if x.get("tracks_ok")
             and (x.get("confidence") or 0) >= ALBUM_MIN_CONFIDENCE
             and (x.get("artist_sim") is None or x["artist_sim"] >= ORG_MIN_ARTIST)]
    def off(x):
        return bool(x.get("against")) or str(x.get("id")) in avoid
    cands.sort(key=lambda x: (not (x.get("proven") and not off(x)),
                              not ((x.get("artist_sim") or 0) >= 0.85 and (x.get("title_sim") or 0) >= 0.85),
                              off(x), -(x.get("confidence") or 0)))
    return str(cands[0]["id"]) if cands else ""


def _pool_full_date(original, dates) -> str:
    """DAT-6: ORIGINAL (a tag value) when it is a year alone, as the earliest full date
    (YYYY-MM-DD) of that year among DATES (Discogs releases' "released"); "" otherwise."""
    od = str((original[0] if original else "") if isinstance(original, list) else original or "").strip()
    if not re.fullmatch(r"\d{4}", od):
        return ""
    full = sorted(d for d in (str(x or "").strip() for x in dates or ())
                  if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) and d.startswith(od + "-") and "-00" not in d)
    return full[0] if full else ""


def _with_copy_barcode(t: dict, barcode: str) -> dict:
    """PRF-1 (D): an unproven album's target with your copy's own barcode (marked ~copy_barcode, so
    levels.restrict writes it on an album-only or Partial album)."""
    if barcode:
        t["barcode"] = [barcode]
        t["~copy_barcode"] = [barcode]
    return t


def _copy_made_from(album) -> str:
    """ORG-1: what your copy was made from - "vinyl", "cassette" (a record copy, VIN-9), "cd",
    "digital", or "" when the files do not say (match_albums.copy_source)."""
    return mc.record_copy(album or {}) or ma.copy_source(album or {})


def discogs_parts(det, dm, http=None, s=None, whole_works=False, tracks_det=None, classical=False):
    """(album fields, [per-track fields], disc count) of a Discogs release, as the plugin
    builds them: extract_discogs_fields shaped by the settings, then the master's original
    year (and date = original date when prefer_original_date is on). Per-track fields are in
    the matcher's track order, each with its disc fields; None when the tracklist does not
    line up with the matcher's. WHOLE_WORKS: the matcher read each work listed without lengths
    as one track (TRK-5: your files are one per work), so it is tagged so. TRACKS_DET (BAR-13):
    the tracks are that entry's - the full entry of the same album, DET listing too few of its
    own -, the album's fields and each disc's format DET's."""
    import tagger_settings
    s = s or tagger_settings.enrichment()
    det = discogs_without_repeats(det, dm)
    own = det
    if tracks_det is not None:
        det = discogs_without_repeats(tracks_det, dm)
    scope = _credit_scope(det, dm)              # (CRD-1: from the tracklist as listed, movements too)
    det = ma.discogs_one_track_movements(det, True) if whole_works else \
        ma.discogs_one_track_movements(det)                  # TRK-1: the plugin writes one track too
    album = shape_fields(dm.extract_discogs_fields(own if tracks_det is not None else det), s, dm)
    if classical:
        album = classical_mod.discogs_roles(album)            # CLS-4: librettists are lyricists
    if album.get("barcode"):
        album["barcode"] = barcode_digits(album["barcode"])
    if det.get("master_id") and http is not None:
        try:
            master = http.get_json(f"https://api.discogs.com/masters/{det['master_id']}", "discogs")
            if master:
                album.update(dm.extract_original_year(master))
        except Exception:
            pass
    if s["prefer_original_date"]:
        original = album.get("originaldate") or album.get("originalyear")
        if original:
            album["date"] = original
    raw = ma.drop_video_tracks(_flatten_raw(det.get("tracklist")), det)
    cand = ma.discogs_candidate(det, dm)
    discs = [t["disc"] for t in cand["tracks"]]
    total_discs = cand["disc_count"] or max(discs or [1])
    if len(discs) != len(raw):
        return album, None, total_discs
    per_disc = {}
    for d in discs:
        per_disc[d] = per_disc.get(d, 0) + 1
    vinyl = [bool(c.get("box_vinyl")) for c in cand["tracks"]] if len(cand["tracks"]) == len(discs) \
        else [False] * len(discs)
    # MED-15: each track's media is its own disc's format, never every format of the release
    # joined ("CD, ...; Blu-ray, ...; Box Set": a box's Blu-ray named every CD of it Blu-ray)
    media = discogs_track_media(own, raw, discs)
    # (CRD-1b: a release of one format: every track is on it)
    carriers = [str(f.get("name") or "") for f in own.get("formats") or []
                if isinstance(f, dict) and str(f.get("name") or "").strip().casefold() not in _NO_CARRIER]
    seen, tracks = {}, []
    for i, (entry, disc) in enumerate(zip(raw, discs)):
        seen[disc] = seen.get(disc, 0) + 1
        t = dict(dm.extract_disc_fields({"number": disc}, total_discs))
        # numbered within each disc: the plugin's automatic path numbers through the whole
        # release, which would give disc 2's first track number 11
        featured = dm.featured_artist(entry, det, scope) if hasattr(dm, "featured_artist") else ""
        if featured:                                   # CRD-3: "Low Roar feat. Emma Lindström"
            entry = dict(entry, **{"~discogs_featured_artist": featured})
        t.update(dm.extract_track_fields(entry, seen[disc], per_disc[disc]))
        t["discnumber"], t["totaldiscs"] = str(disc), str(total_discs)
        medium = media[i] if media is not None else (carriers[0] if len(set(carriers)) == 1 else "")
        if vinyl[i]:
            t["~box_vinyl"] = True          # MED-19: an LP or 7" of a CD box (engine._identified)
        credits = _track_credits(entry, scope, s, dm, medium, det)
        if credits:
            t["~credits"] = classical_mod.discogs_roles(credits) if classical else credits
        if classical and entry.get("~index_work"):
            _index_work(t, *entry["~index_work"])
        tracks.append(t)
    if media is not None:
        album.pop("media", None)
        for t, m in zip(tracks, media):
            if m:
                t["media"] = m
    return album, tracks, total_discs


def _files_key(files) -> tuple:
    """The files as CLS-2's memo knows them: path, size and change time (a file retagged since is
    read anew)."""
    out = []
    for f in files or ():
        try:
            st = os.stat(f)
            out.append((str(f), st.st_size, st.st_mtime_ns))
        except OSError:
            out.append((str(f), -1, -1))
    return tuple(out)


def _index_work(t, work, at, count):
    """CLS-4: a classical Discogs movement listed under its work (an "index" entry whose
    sub-tracks are the movements): Work the index's title, Movement Name the movement's title
    as listed, Movement its place under the work, Movement Total the work's movements, Show
    Movement 1 - and the title "Work: Movement" (MusicBrainz's classical style), since
    Discogs's title names the movement alone ("I. Prelude")."""
    title = str(t.get("title") or "").strip()
    if not work:
        return
    t["work"] = work
    if title:
        t["movement"] = title
        t["showmovement"] = "1"
        if not title.casefold().startswith(work.casefold()):
            t["title"] = f"{work}: {title}"
    t["movementnumber"], t["movementtotal"] = str(at), str(count)


# Discogs formats that are no medium of their own (the box, "All Media")
_NO_CARRIER = {"box set", "all media"}
_POSITION_KIND = re.compile(r"^\s*([A-Za-z][A-Za-z\- ]*?)\s*(\d+)\s*[-.:]", re.I)
# (MED-15: "CD-1", "BD-12": a carrier of the release named with the track's number alone)
_POSITION_CARRIER = re.compile(r"^\s*([A-Za-z][A-Za-z ]*?)\s*-\s*\d+[a-z]?\s*$", re.I)


def discogs_track_media(det, raw, discs):
    """MED-15: the media of each track's disc, as the Discogs plugin writes a format ("CD,
    Album, Remastered"), or None when the release has one format only (the plugin's own value
    stands). A track whose position names its carrier ("CD3-1", "Blu-ray2-4") is that
    carrier's disc of that number; otherwise discs are the release's media in order, each
    format counted by its quantity. A track no medium can be found for gets none ("")."""
    entries = []
    for f in det.get("formats") or []:
        name = str(f.get("name") or "").strip()
        if not name or name.casefold() in _NO_CARRIER:
            continue
        q = str(f.get("qty") or "1").strip()
        q = int(q) if q.isdigit() and int(q) > 0 and name != "File" else 1   # (a download's qty counts files)
        text = ", ".join(x for x in [name, *(str(d) for d in f.get("descriptions") or [])] if x)
        entries += [(name, text)] * q
    if len({t for _n, t in entries}) <= 1:
        return None
    by_kind = {}
    for name, text in entries:
        by_kind.setdefault(mc.fold(name), []).append(text)
    out = []
    for entry, disc in zip(raw, discs):
        m = _POSITION_KIND.match(str((entry or {}).get("position") or ""))
        kind = [v for k, v in by_kind.items() if m and (k == mc.fold(m.group(1)) or k.startswith(mc.fold(m.group(1))))]
        bare = None if m else _POSITION_CARRIER.match(str((entry or {}).get("position") or ""))
        alone = [v for k, v in by_kind.items() if bare and k == mc.fold(bare.group(1))]
        if m and kind:
            n = int(m.group(2))
            out.append(kind[0][n - 1] if 1 <= n <= len(kind[0]) else "")
        elif alone and len(alone[0]) == 1:
            # (a carrier named with its track alone, "CD-1" beside "BD-1": the release's one CD -
            # Gojira - The Flesh Alive, Discogs 3663285, never the Blu-ray listed first)
            out.append(alone[0][0])
        else:
            out.append(entries[disc - 1][1] if disc and 1 <= disc <= len(entries) else "")
    return out


_POSITION = ("discnumber", "totaldiscs", "tracknumber", "totaltracks")
_MEDIUM_KEYS = ("discsubtitle", "media", "musicbrainz_discid")


def _num(v) -> int:
    s = str((v if not isinstance(v, list) else (v or [""])[0]) or "").partition("/")[0].strip()
    return int(s) if s.isdigit() else 0


def _own_disc_writes(files) -> dict:
    """{path: {"discnumber": before, "totaldiscs": before}} for the files whose disc number or
    total a TagMender job CHANGED (from empty, or from "1" to "2" - Palms) and nobody changed
    since (REP-1's history, match_albums.tagmender_originals): back to the value before that
    job. Files whose disc fields the job left as they were are not touched; any of the album's
    disc fields changed since the job -> {} (yours)."""
    try:
        _folder, orig, _foreign = ma.tagmender_originals([str(f) for f in files])
    except Exception:
        return {}
    out = {}
    for f in files:
        fields = (orig or {}).get(str(f)) or {}
        try:
            now = tagio.read(str(f))
        except Exception:
            return {}
        back = {}
        for k in ("discnumber", "totaldiscs"):
            if k in fields:
                before, left = fields[k]
                b = [str(x) for x in (before or []) if str(x).strip()]
                l_ = [str(x) for x in (left or []) if str(x).strip()]
                if [str(x) for x in (now.get(k) or []) if str(x).strip()] != l_:
                    return {}                  # (you changed the album's disc numbers since: yours)
                if b != l_:
                    back[k] = b                # (the value before TagMender's job: "1", or none)
        if back:
            out[str(f)] = back
    return out


def _one_run_vs_discs(mb: list, dg: list) -> str:
    """TRK-4b: the same tracks in the same order, one database numbering them as one run on one
    disc (1..n: Discogs's A1..D2 of a 2LP, as the plugin numbers them) and the other split into
    discs each numbered from 1 (MusicBrainz's 6 + 5). "dg" when Discogs is the one run, "mb"
    when MusicBrainz is; "" otherwise."""
    if len(mb) != len(dg) or len(mb) < 2:
        return ""

    def run(lay):
        return len({d for d, _k in lay}) == 1 and [k for _d, k in lay] == list(range(1, len(lay) + 1))

    def split(lay):
        discs = sorted({d for d, _k in lay})
        return len(discs) >= 2 and all([k for x, k in lay if x == d] == list(range(1, sum(1 for x, _k in lay if x == d) + 1))
                                        for d in discs)
    if run(dg) and split(mb):
        return "dg"
    if run(mb) and split(dg):
        return "mb"
    return ""


def _settle_one_run(tags_mb: list, tracks_dg: list, files: list, which: str):
    """TRK-4b: number every file of one layout, never disc from one database and track from the
    other (Deftones - Palms 2LP: disc 2 with tracks 4-6 of 6; Tame Impala - Innerspeaker 2LP:
    disc 2 track 7 of 11). The files' own numbers decide: numbered as one run (1..n, no disc
    or all disc 1) -> one run, and no disc number or disc total the files do not have; numbered
    disc by disc -> the split layout; else the split layout (MusicBrainz's discs, as before).
    Existing numbers are never turned into a layout neither database nor the files have."""
    n = len(tags_mb)
    own = [((f.get("disc") or 1), f.get("num") or 0) for f in files] if len(files) == n else []
    numbered = [x for x in own if x[1]]
    as_run = bool(own) and len(numbered) == n and len({d for d, _k in own}) == 1 and \
        [k for _d, k in own] == list(range(1, n + 1))
    split_tags = tags_mb if which == "dg" else tracks_dg
    if as_run:
        # (disc numbers the files - as they were before TagMender, REP-1 - never had go: an
        # earlier run's "disc 2 of 2" beside "track 4 of 6"; your own disc numbers stay)
        no_discs = all(not f.get("disc_tag", f.get("disc")) for f in files)
        out_mb, out_dg = [], []
        for i, (t, d) in enumerate(zip(tags_mb, tracks_dg)):
            t, d = dict(t), dict(d)
            for x in (t, d):
                x.pop("discnumber", None)
                x.pop("totaldiscs", None)
                x["tracknumber"] = [str(i + 1)] if x is t else str(i + 1)
                x["totaltracks"] = [str(n)] if x is t else str(n)
            if no_discs:
                t["~remove"] = list(dict.fromkeys(list(t.get("~remove") or []) + ["discnumber", "totaldiscs"]))
            out_mb.append(t)
            out_dg.append(d)
        return out_mb, out_dg, ("MusicBrainz and Discogs number the discs otherwise: numbered as one run, as your "
                                "files are (TRK-4b)")
    # the split layout in both (the merge then writes one layout)
    src = split_tags
    out_mb, out_dg = [], []
    for t, d, s in zip(tags_mb, tracks_dg, src):
        t, d = dict(t), dict(d)
        for k in _POSITION:
            v = s.get(k)
            if v:
                t[k] = v if isinstance(v, list) else [str(v)]
                d[k] = (v[0] if isinstance(v, list) else str(v))
        out_mb.append(t)
        out_dg.append(d)
    return out_mb, out_dg, ("MusicBrainz and Discogs number the discs otherwise: numbered disc by disc"
                            + (", as your files are" if numbered else "") + " (TRK-4b)")


def settle_disc_layout(tags_mb: list, tracks_dg: list, files: list):
    """TRK-4: MusicBrainz's and Discogs's tracks of one release, the same in number and
    order, split into discs otherwise (Robin Trower - The Studio Albums 1973-1983:
    MusicBrainz 8 + 10 on discs 4 and 5, Discogs 9 + 9). The plugin's merge takes the disc
    number from MusicBrainz and the track number from Discogs - a file of neither's layout
    (disc 5, track 9). The layout the files' own disc and track numbers agree with numbers
    every file, in both (most of the files' numbers, and more of them than the other's);
    else MusicBrainz's. A file moved to
    another disc takes that disc's own fields (its title, media) from MusicBrainz.
    (tags_mb, tracks_dg, note); note "" when the layouts are the same."""
    pos = lambda t: (_num(t.get("discnumber")) or 1, _num(t.get("tracknumber")))   # noqa: E731
    mb, dg = [pos(t) for t in tags_mb], [pos(t) for t in tracks_dg]
    if mb == dg:
        return tags_mb, tracks_dg, ""
    count = lambda lay: {d: sum(1 for x, _k in lay if x == d) for d, _k in lay}   # noqa: E731
    cm, cd = count(mb), count(dg)
    one = _one_run_vs_discs(mb, dg)
    if one:
        return _settle_one_run(tags_mb, tracks_dg, files, one)
    if set(cm) != set(cd) or len(cm) < 2 or any(min(k for x, k in lay if x == d) != 1
                                                for lay, c in ((mb, cm), (dg, cd)) for d in c):
        # (not the same discs split otherwise: a DVD numbered first on one of them, a set listed
        # as one disc, a hidden track 0 - the plugin's merge as before)
        return tags_mb, tracks_dg, ""
    own = [((f.get("disc") or 1), f.get("num") or 0) for f in files] if len(files) == len(mb) else []
    numbered = [i for i, (_d, k) in enumerate(own) if k]
    agree = lambda lay: sum(1 for i in numbered if own[i] == lay[i])   # noqa: E731
    # (most of the files: one file already numbered otherwise - an earlier run's - does not
    # outvote the rest)
    fits = lambda lay, other: 2 * agree(lay) > len(numbered) and agree(lay) > agree(other)   # noqa: E731
    follow = "discogs" if fits(dg, mb) else "musicbrainz"
    if follow == "discogs":
        medium = {}
        for t in tags_mb:
            medium.setdefault(_num(t.get("discnumber")) or 1, {k: t[k] for k in _MEDIUM_KEYS if k in t})
        out = []
        for t, d in zip(tags_mb, tracks_dg):
            t = dict(t)
            moved = pos(t)[0] != pos(d)[0]
            for k in _POSITION:
                if d.get(k):
                    t[k] = d[k] if isinstance(d[k], list) else [str(d[k])]
            if moved and pos(d)[0] in medium:
                for k in _MEDIUM_KEYS:
                    t.pop(k, None)
                t.update(medium[pos(d)[0]])
            out.append(t)
        return out, tracks_dg, ("MusicBrainz and Discogs split the discs differently: numbered as Discogs "
                                "and your files number them (TRK-4)")
    out = []
    for t, d in zip(tags_mb, tracks_dg):
        d = dict(d)
        for k in _POSITION:
            if t.get(k):
                d[k] = (t[k] or [""])[0] if isinstance(t[k], list) else str(t[k])
        out.append(d)
    return tags_mb, out, ("MusicBrainz and Discogs split the discs differently: numbered as MusicBrainz"
                          + (" and your files number them" if fits(mb, dg) else "") + " (TRK-4)")


def _own_ids_clash(files, clash) -> bool:
    """Every clashing release ID on every file is one a job of TagMender's wrote (REP-1's
    ownership index: written, or kept by a later job, never undone)."""
    if not files or not clash:
        return False
    try:
        owned = ma._own_index()
    except Exception:
        return False
    if not owned:
        return False
    for path in files:
        own = owned.get(str(path)) or owned.get(os.path.realpath(str(path)))
        if not own:
            return False
        for field, ids in clash.items():
            have = own[0] if field == "musicbrainz_albumid" else own[1]
            if any(str(x).lower() not in {str(h).lower() for h in have} for x in ids):
                return False
    return True


_NAME_SORTS = (("albumartist", "albumartistsort"), ("artist", "artistsort"))


def sorts_follow_names(merged: dict, where: dict, src: dict):
    """NAM-10: a sort name sorts the name beside it. When the two databases name the artist
    differently and the name written is one database's, its sort name is that database's too
    (or none): Tara Hugo Sings Philip Glass - MusicBrainz's "Philip Glass" beside Discogs's sort
    "Tara Hugo Sings Philip Glass" was a sort name of another credit. Where both name the artist
    alike nothing changes."""
    for name, sort in _NAME_SORTS:
        if name not in merged or sort not in merged:
            continue
        a, b = (src.get("musicbrainz") or {}).get(name), (src.get("discogs") or {}).get(name)
        if not a or not b or _vals_eq(a, b):
            continue
        own = where.get(name)
        if own not in src or where.get(sort) == own:
            continue
        theirs = (src.get(own) or {}).get(sort)
        if theirs:
            merged[sort], where[sort] = theirs, own
        else:
            merged.pop(sort, None)
            where.pop(sort, None)
    return merged, where


def _latin_share(text) -> float:
    letters = [c for c in str(text) if c.isalpha()]
    return (sum(1 for c in letters if ord(c) < 0x250) / len(letters)) if letters else 0.0


def latin_side(value):
    """NAM-11: "「森の組曲」 = "Forest" Suite" -> '"Forest" Suite': of a title the database gives in
    two languages joined by " = " (Discogs's way), the side in Latin script; a title wholly in
    Latin script, or one without a Latin side, stays as it is."""
    one = isinstance(value, str)
    out = []
    for v in ([value] if one else list(value or [])):
        v = str(v)
        if _latin_share(v) < 1.0 and " = " in v:          # (any letter not Latin: "森の組曲")
            sides = [x.strip() for x in v.split(" = ")]
            latin = next((x for x in sides if x and _latin_share(x) >= 0.5), None)
            v = latin or v
        out.append(v)
    return out[0] if one else out


def latin_titles(merged: dict, s: dict) -> dict:
    """NAM-11: with album / track title translation asked for (the profile's tagger settings: an
    English alias where MusicBrainz has one), a two-language title from either database is
    written by its Latin side too."""
    for key, flag in (("album", "translate_album_titles"), ("title", "translate_track_titles")):
        if (s or {}).get(flag) and merged.get(key):
            merged[key] = latin_side(merged[key])
    return merged


def _vals_eq(a, b) -> bool:
    as_list = lambda v: [str(x) for x in (v if isinstance(v, list) else [v])]   # noqa: E731
    return as_list(a) == as_list(b)


def _as_tags(d: dict) -> dict:
    return {k: (v if isinstance(v, list) else [str(v)]) for k, v in d.items()
            if not str(k).startswith("~") and v not in ("", None, [])}


def discogs_tags(det, dm, http=None, s=None) -> list[dict]:
    """A release tagged from Discogs alone (no MusicBrainz release): every field from Discogs,
    shaped by the plugin's settings."""
    album, tracks, _ = discogs_parts(det, dm, http, s)
    return discogs_only_tags(album, tracks)


def discogs_only_tags(album: dict, tracks) -> list[dict]:
    if tracks is None:
        return []
    out = []
    for t in tracks:
        merged = dict(with_track_credits(album, t))          # CRD-1: the track's own credits
        merged.update(t)
        merged.setdefault("artist", album.get("albumartist", ""))
        out.append(_as_tags(merged))
    return out


TRACK_ONLY = ("discnumber", "totaldiscs", "disctotal", "discsubtitle")
# CRD-1c: the credits MusicBrainz gives of a track's work
_WORK_CREDITS = ("composer", "lyricist", "writer")


def _year_of(v) -> int:
    m = re.match(r"\s*(\d{4})", str((v or [""])[0] if isinstance(v, list) else v or ""))
    return int(m.group(1)) if m else 0


def _one_pressing_tags(mb, dg) -> bool:
    """DAT-4: MusicBrainz's and Discogs's tags name one pressing by themselves: a barcode on both,
    the same; or none on one, and their catalogue numbers agree (CAT-9 ranges too) with no
    country that differs."""
    def first(t, k):
        return str((t.get(k) or [""])[0] if isinstance(t.get(k), list) else t.get(k) or "")
    ba, bb = mc.barcode_key(first(mb, "barcode")), mc.barcode_key(first(dg, "barcode"))
    if ba and bb:
        return ba == bb
    ca, cb = first(mb, "catalognumber"), first(dg, "catalognumber")
    if not (ca and cb and mc.catnos_agree(mc.split_codes(ca), mc.split_codes(cb))):
        return False
    xa, xb = mc.country_code(first(mb, "releasecountry")), mc.country_code(first(dg, "releasecountry"))
    return not (xa and xb and xa != xb)


def _rip_dated(merged, where, dg, log_year, field_sources, mb=None):
    """DAT-4: MusicBrainz dates the release after your rip log was made, and Discogs's entry of
    the same pressing (its tags and MusicBrainz's agree on barcode, or catalogue number and
    country) no later - its own release date, never its master's first one: the release's date
    is Discogs's, and its Original Date no later than it (The Minimalists, Mode 214/215:
    MusicBrainz 2016-04-01, Discogs 2009, the EAC log 2009). A field your profile's field
    sources choose a database for keeps that choice."""
    try:
        log = int(log_year or 0)
    except (TypeError, ValueError):
        return
    if not log or "date" in field_sources or not _one_pressing_tags(mb or merged, dg):
        return
    theirs = dg.get("discogs_released")
    mine = _year_of(merged.get("date"))
    if not theirs or not mine or mine <= log or not 0 < _year_of(theirs) <= log:
        return
    merged["date"], where["date"] = list(theirs) if isinstance(theirs, list) else [theirs], "discogs"
    for k in ("originaldate", "originalyear"):
        if k in merged and k not in field_sources and _year_of(merged[k]) > _year_of(theirs):
            v = merged["date"][0]
            merged[k], where[k] = [v if k == "originaldate" else v[:4]], "discogs"


def enrich(mb: dict, album: dict, track: dict | None, s: dict, disc_count: int, dm) -> dict:
    """One file's MusicBrainz tags with the Discogs release applied, as the plugin applies
    it in Picard (_apply_discogs_fields, then the per-track fields through the merge mode,
    "Discogs only" clearing, then artist credits settled)."""
    meta = Meta(mb)
    mode = s["merge_mode"] or "combine"
    # CRD-1c: the track's own scoped credits (discogs_parts) go in with the album's fields; a
    # work credit (composer, lyricist, writer) Discogs gives for some tracks only (none
    # album-wide) is no Discogs value of the album's field, so it never replaces MusicBrainz's
    # value of that track (MusicBrainz's are its work's): Override fills only where MusicBrainz
    # gives none, as on the album's other tracks (Pink Floyd - The Dark Side Of The Moon
    # Immersion: Clare Torry, "Composed By [Vocals]" of "The Great Gig In The Sky", had taken
    # MusicBrainz's Richard Wright and Clare Torry off those three tracks)
    own = (track or {}).get("~credits") if isinstance(track, dict) else None
    scoped_only = {k for k in (own or {}) if k not in album and k in _WORK_CREDITS}
    album = with_track_credits(album, track)
    if s["split_collaborations"]:                      # done by the plugin on MusicBrainz's data
        try:
            dm.settle_artist_credits(meta, dm.snapshot_artist_credits(meta), (), True, None)
        except Exception:
            pass
    if mode == "mb_only":
        return meta.d
    names_before = dm.snapshot_artist_credits(meta)
    boxset = dm.is_probable_boxset(meta.getall("album"), album.get("album"), disc_count)
    for f, v in album.items():
        if dm.is_supplementary_field(f):
            meta[f] = v
            continue
        if f == "album":
            for tf, tv in dm.resolve_album_and_subtitle(meta.getall("album"), v,
                                                        meta.getall("discsubtitle"), mode).items():
                meta[tf] = tv
            continue
        eff = "fill_gaps" if (boxset and f in dm.PROTECTED_IN_BOXSET) else mode
        if eff == "override" and f in scoped_only:
            eff = "fill_gaps"
        r = dm.resolve_field_value(meta.getall(f), v, eff, field=f)
        if r is not None:
            meta[f] = r
    per = {}
    if s["track_tags"] and track:
        # the automatic path writes track identity only; disc numbers come from MusicBrainz
        per = {k: v for k, v in track.items() if k not in TRACK_ONLY}
        for f, v in per.items():
            if f.startswith("~"):
                continue
            r = dm.resolve_field_value(meta.getall(f), v, mode, field=f)
            if r is not None:
                meta[f] = r
    supplied = set(album) | set(per)
    if mode == "discogs_only":
        for name in dm.tags_to_clear(meta.keys(), supplied, dm.parse_protected_tags(s["protected_tags"])):
            meta.delete(name)
    try:
        dm.settle_artist_credits(meta, names_before, supplied, mode != "discogs_only", None)
    except Exception:
        pass
    return meta.d
