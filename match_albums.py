#!/usr/bin/env python3
"""match_albums.py - phase 2: find the MusicBrainz / Discogs release for albums
that have no IDs yet. READ-ONLY with respect to your music library.

Input : the CSV from audit_untagged.py (Status = untagged by default).
Output: three CSVs in --out-dir
          matches_auto.csv     confident matches (safe to apply in phase 3)
          matches_review.csv   plausible but not certain; files left untouched
          matches_nomatch.csv  nothing plausible found
        plus match_state.db (resumable progress + HTTP cache).

Order of lookup: MusicBrainz first; Discogs only when MusicBrainz is not
already an auto match. Scoring lives in match_core.py.

Setup:
  export DISCOGS_TOKEN=...        # discogs.com/settings/developers
  python3 match_albums.py ~/Downloads/audit.csv --sample 100

Optional OCR (barcodes + printed text on back/disc scans):
  sudo apt install tesseract-ocr libzbar0 python3-pil python3-pyzbar
  ... --ocr
"""
import argparse
import copy
import csv
import http.client
import io
import json
import os
import random
import functools
import re
import socket
import unicodedata
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from http.client import HTTPException as _HTTPException
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import match_core as mc  # noqa: E402
import exclusions  # noqa: E402
import tagio  # noqa: E402
import ocr_order  # noqa: E402
import requirements  # noqa: E402
import companions  # noqa: E402
import stagetimes  # noqa: E402

try:
    import mutagen
    from mutagen.id3 import ID3
    from mutagen.mp4 import MP4
except ImportError:
    sys.exit("mutagen is required: pip install mutagen")

def _script_version(plugin_files=()):
    """Changes whenever the matching code changes, including the Discogs Enrichment
    plugin code it uses. Results made by an older version are re-evaluated, so a fix
    reaches albums already marked auto."""
    import hashlib
    h = hashlib.md5()
    for path in [HERE / "match_core.py", HERE / "match_albums.py", *plugin_files]:
        try:
            h.update(Path(path).read_bytes())
        except OSError:
            pass
    return h.hexdigest()[:12]


def plugin_files(dm):
    """The plugin modules the matcher's results depend on."""
    d = Path(dm.__file__).resolve().parent
    return [d / "discogs_mapping.py", d / "discogs_countries.py"]


SCRIPT_VERSION = _script_version()
_PLUGIN_STAMP = ""          # set in main() from the Discogs Enrichment code in use


def result_version():
    """Stored with every result: the matcher's version plus the plugin code's, so an
    update to either re-evaluates every album."""
    return f"{SCRIPT_VERSION}-{_PLUGIN_STAMP}" if _PLUGIN_STAMP else SCRIPT_VERSION

AUDIO_EXT = {".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".oga", ".wv",
             ".ape", ".wav", ".aif", ".aiff", ".dsf", ".dff", ".wma", ".mpc"}
from version import VERSION as _VERSION  # noqa: E402
# SPD-13: MusicBrainz's 503 slows the pace by a fifth each time, to MB_SLOWEST seconds a request at
# most (its 503s came as often at 3 s as at 2: load shed on its side, not a pace too fast), and each
# answer brings it back by MB_EASE toward mb_delay: settling where about one answer in seven is a 503
MB_SLOWEST = 2.0
MB_EASE = 0.97
USER_AGENT = f"TagMender/{_VERSION} ( https://github.com/herculepirate/tagmender )"   # MusicBrainz asks for app/version ( contact )
DEFAULT_PLUGIN_DIR = str(companions.discogs_dir())   # the built-in Discogs plugin (or $TAGMENDER_DISCOGS_PLUGIN)


# --------------------------------------------------------------------------
# Reading what the files say
# --------------------------------------------------------------------------
def _txt(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    if isinstance(v, bytes):
        v = v.decode("utf-8", "ignore")
    return str(v).strip()


def _tell(text):
    """A progress line on stderr. Nobody may be reading it (a window started from a terminal or
    another program that has since gone): a look-up never fails for that."""
    try:
        print(text, file=sys.stderr)
    except (OSError, ValueError):
        pass


def _names(v):
    """All values of a multi-valued artist tag, joined. The Discogs Enrichment
    plugin writes a collaboration as ONE NAME PER ARTIST (albumartist =
    ["Max Corbacho", "Bruno Sanfilippo"]); reading only the first value would
    see half the credit."""
    vals = v if isinstance(v, (list, tuple)) else [v]
    out = []
    for x in vals:
        if isinstance(x, bytes):
            x = x.decode("utf-8", "ignore")
        x = str(x).strip()
        if x and x not in out:
            out.append(x)
    return "; ".join(out)


def _int(v):
    m = re.match(r"\s*(\d+)", str(v or ""))
    return int(m.group(1)) if m else 0


_ID_KEYS = ("musicbrainzalbumid", "discogsreleaseid")
_ID_FIELDS = {"musicbrainzalbumid": "musicbrainz_albumid", "discogsreleaseid": "discogs_release_id"}
_LOSSLESS_EXT = {".flac", ".wav", ".aiff", ".aif", ".wv", ".ape", ".alac"}
# a lossless file's codec as Discogs names a download's ("FLAC", "ALAC": match_core.LOSSLESS_CODECS)
_CODEC_OF_EXT = {".flac": "flac", ".wav": "wav", ".aiff": "aiff", ".aif": "aiff", ".wv": "wavpack",
                 ".ape": "ape", ".alac": "alac"}
CD_FRAME = 588          # a CD sector holds 588 stereo samples at 44.1 kHz
# catalogue number tag names used by Picard, JRiver (LABELNO), foobar2000, Mp3tag and others
_CATNO_KEYS = ("catalognumber", "labelno", "catalogno", "catalog", "catno", "catalog#",
               "cataloguenumber", "catalogue", "catalogueno",
               # CAT-10: other taggers' and rippers' names for it ("SERIAL_NO", "CAT#", "CATNR")
               "cat#", "catnr", "catnum", "catalognr", "catalognum", "cataloguenr", "catalogue#",
               "serialno", "serialnumber", "serial#")
# CAT-10: a whole format word after the number in such a tag, searched without it ("61422-3116-1
# LP", "TOOL 8391 (2LP)", "XYZ 123 CD"): LP, 2LP / 2xLP, CD, MC, EP, Vinyl - never a digit of the
# number ("ABC 1 CD" is ABC 1) nor a glued "3CD" (4AD's "CAD 3CD" is the number)
_CATNO_FORMAT_TAIL = re.compile(r"\s+[(\[]?(?:(?:[2-9]\s*x\s*|[2-9])?LP|CD|MC|EP|vinyl)[)\]]?\s*$", re.I)
# VIN-10: tag names that say what the copy was ripped from ("SOURCE", "SCOURCE", "RIP SOURCE");
# a name one letter off "source" counts too ("scource", "sorce"), never "course"
_SOURCE_KEYS = ("source", "sourcemedia", "sourcemedium", "ripsource", "mediasource", "sourceformat",
                "sourcetype", "ripfrom", "rippedfrom", "lineage")
# ... and tag names that may name a release's media too (another tagger copies them from the
# release it chose): a weak sign only
_MEDIA_KEYS = ("media", "medium", "mediatype", "format", "releaseformat")
# barcode tag names: Picard's BARCODE, and the UPC / EAN / "EAN/UPN" other taggers and shops
# write (compared without spaces, dashes, underscores or slashes)
_BARCODE_KEYS = ("barcode", "upc", "ean", "eanupn", "eanupc", "upcean", "ean13", "upca", "upccode",
                 "eancode", "barcodenumber")
_ASIN_KEYS = ("asin", "amazonid", "amazonasin")
# An Amazon product ID: "B0..." or, for older CDs and books, an ISBN-10-like number
_ASIN = re.compile(r"(?:B0[0-9A-Z]{8}|\d{9}[\dX])")


def _tag_catno_forms(infos) -> tuple:
    """CAT-10: the catalogue numbers the files' tags hold - (each as written, as searched): a
    number is compared as written; a whole format word after it ("61422-3116-1 LP") is left out
    of the search only, never of the number compared."""
    whole, searched = [], []
    for _p, i in infos:
        for c in mc.split_codes(i["catno"]):
            bare = _CATNO_FORMAT_TAIL.sub("", c).strip() or c
            if c not in whole:
                whole.append(c)
            if bare not in searched:
                searched.append(bare)
    return whole, searched


def _one_off(a, b):
    """A and B differ by one letter added, dropped or changed."""
    if a == b or abs(len(a) - len(b)) > 1:
        return a == b
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i + (len(a) == len(b)):] == b[i + 1:]


def _source_key(key):
    """VIN-10: a tag name that says what the copy was ripped from (misspelt too)."""
    k = _plain_key(key)
    return k in _SOURCE_KEYS or (k not in ("course", "sources", "sourced", "resource") and _one_off(k, "source"))


# VIN-10: a value naming a record as what was ripped: "VINYL", "Vinyl LP", "2LP", "12\" Vinyl", "7\"",
# "Vinyl > 24/96" - the record first, never "WEB (vinyl master)", "CD", "Vinyl remaster" (a
# master's word), "Record Store Day 2019 WEB" (a shop's or a download's word anywhere)
_VINYL_VALUE = re.compile(r"^\W*(?:\d\s*x\s*|\d\s*)?(?:vinyl|LPs?|12\"|10\"|7\"|record|schallplatte)(?![\w\"])", re.I)
_NOT_VINYL_VALUE = re.compile(r"\b(?:re-?master\w*|master(?:ed)?|web|cd|digital|download\w*|stream\w*|store|shop|"
                              r"qobuz|tidal|bandcamp|hdtracks|itunes|cassette|tape|reel)\b", re.I)
# a disc number that is a record's side ("A", "B2", "Side C")
_SIDE_DISC = re.compile(r"^\s*(?:side\s*)?([A-H])\s*\d{0,2}\s*$", re.I)


def _source_tags(t, items):
    """VIN-10: what the file's tags say it was ripped from - t["source_vinyl"] (a source tag naming
    the record: strong), t["media_vinyl"] (a media/format tag naming it: weak)."""
    for k, v in items:
        val = _txt(v if isinstance(v, (list, tuple)) else [v])
        if val and (_source_key(k) or _plain_key(k) in _MEDIA_KEYS):
            t["source_any"] = f"{t.get('source_any', '')} {val}".strip()      # (a tape's word vetoes)
        if not val or not _VINYL_VALUE.search(val) or _NOT_VINYL_VALUE.search(val):
            continue
        if _source_key(k):
            t["source_vinyl"] = val
        elif _plain_key(k) in _MEDIA_KEYS:
            t["media_vinyl"] = val


def _plain_key(key):
    """A tag name to compare: lower case, letters and digits only ("EAN/UPN" is "eanupn")."""
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _code_tag(t, key, value):
    """A barcode or ASIN tag under any of its names. BARCODE is kept as Picard wrote it;
    UPC/EAN spellings only when their check digit is right; an ASIN that is a whole
    barcode counts as the barcode, one shaped like an Amazon ID is kept as the ASIN only.
    An empty tag never erases a code read before. t["barcode_from"] names the tag a
    barcode came from when it is not BARCODE (a shop's UPC is often the download's code).
    True when the key is one of these names."""
    name = str(key).upper()
    key = _plain_key(key)
    value = str(value or "").strip()
    digits = re.sub(r"[\s\-]", "", value)
    if key == "barcode":
        if value:
            t["barcode"], t["barcode_from"] = value, ""
    elif key in _BARCODE_KEYS:
        if not t["barcode"] and mc.valid_barcode(digits):
            t["barcode"], t["barcode_from"] = digits, name
    elif key in _ASIN_KEYS:
        if mc.valid_barcode(digits):
            if not t["barcode"]:
                t["barcode"], t["barcode_from"] = digits, name
        elif _ASIN.fullmatch(digits.upper()) and not t.get("asin"):
            t["asin"] = digits.upper()
    else:
        return False
    return True


def labels_from_text(text, limit=3):
    """Label names a ripper's or shop's notes write out ("Label: Dobles Music / Tidal",
    "Record label = X", a cue sheet's REM LABEL "X"). Searched with the catalogue number;
    never evidence by themselves."""
    out = []
    found = sorted(list(_LABEL_LINE.finditer(text or "")) + list(_LABEL_CAT_LINE.finditer(text or "")),
                   key=lambda m: m.start())
    for m in found:
        for name in re.split(r"\s+/\s+|\s*;\s*", m.group(1)):
            name = name.strip(" \t\"'.,")
            if 2 <= len(name) <= 60 and re.search(r"[^\W\d_]", name) and name not in out:
                out.append(name)
    return out[:limit]


# "Label:", "Record label =", a cue's REM LABEL "X", and the Russian trackers' "Лейбл:",
# "Издатель (лейбл):"
_LABEL_WORD = r"(?:(?:record[ \t]+)?label|лейбл|издатель(?:[ \t]*\(лейбл\))?)"
_LABEL_LINE = re.compile(r"(?im)^[ \t]*(?:REM[ \t]+)?" + _LABEL_WORD +
                         r"[ \t]*(?:[:=][ \t]*|[ \t]+(?=\"))(.+?)[ \t]*$")
# the label and catalogue number on one line: "Label / Cat#: Century Media / 77587-2",
# "Лейбл / Номер по каталогу: Century Media / 77587-2" (the label is the part before the " / ")
_LABEL_CAT_LINE = re.compile(
    r"(?im)^[ \t]*" + _LABEL_WORD + r"[ \t]*/[ \t]*(?:cat(?:alog(?:ue)?)?\.?[ \t]*(?:#|no\.?|number)"
    r"|номер[ \t]+по[ \t]+каталогу|каталожный[ \t]+номер|кат\.?[ \t]*номер)[ \t]*[:=][ \t]*(.+?)[ \t]+/[ \t]+\S.*$")


def search_labels(tag_label, text=""):
    """Label names to search with the catalogue number: the tags' label (one per ";"),
    then any the notes name."""
    out = [x.strip() for x in re.split(r"\s*;\s*", tag_label or "") if x.strip()]
    return out + [x for x in labels_from_text(text) if x not in out]


_ISRC = re.compile(r"\b([A-Z]{2}[A-Z0-9]{3}\d{7})\b")

# What a shop writes into the files it sells: Bandcamp's "Visit http://band.bandcamp.com"
# comment, a Tidal track URL, an Amazon Music album URL, Qobuz's name. They say where the
# FILES came from (a download), not which release they were tagged as, so a blind run
# keeps them (King Goat - King Goat: whole CD sectors, but bought on Bandcamp).
_DOWNLOAD_MARKS = (("Bandcamp", re.compile(r"\bvisit\s+https?://[\w-]+\.bandcamp\.com", re.I)),
                   ("Tidal", re.compile(r"\btidal\.com/(?:browse/)?track/\d+", re.I)),
                   ("Amazon Music", re.compile(r"\bmusic\.amazon\.[a-z.]+/albums/", re.I)),
                   ("Qobuz", re.compile(r"(?<![a-z0-9])qobuz(?![a-z0-9])", re.I)))


def download_marker(text):
    """The shop a file's comments and URLs name as where it was bought, or ""."""
    return next((shop for shop, rx in _DOWNLOAD_MARKS if rx.search(text or "")), "")


def _source_clues(path, t):
    """ISRC and every comment, URL and store ID in the tags, as one text, for
    source_links() to read (Bandcamp/iTunes/Qobuz/Deezer/Spotify/Beatport pages,
    MusicBrainz and Discogs release links)."""
    try:
        f = tagio.read_only_mutagen_file(path)
    except Exception:
        return
    tags = getattr(f, "tags", None)
    if not tags:
        return
    parts, isrc = [], ""
    for k, v in tags.items():
        key = str(k).lower()
        if "tagmender" in key:
            # PRV-1: TagMender's own record (TAGMENDER_SOURCE: the shop page ITS web search found)
            # is no link the files came with - read back, it would prove the release it led to
            # ("the shop page your files' tags link to"): what TagMender wrote never corroborates
            # itself (as REP-1 reads the pressing fields its jobs wrote as they were before)
            continue
        vals = v if isinstance(v, list) else [v]
        text = " ".join(str(getattr(x, "text", x) if not isinstance(x, bytes) else x.decode("utf-8", "ignore"))
                        for x in vals)
        if "isrc" in key or key.startswith("tsrc"):
            isrc = isrc or text.strip().upper().replace("-", "")
        elif (key == "stamp" or key.endswith(":stamp")) and "Classical Extras" in text:
            parts.append(text)                                      # (CLS-2: Classical Extras' stamp)
        elif key in ("plid", "cnid"):                               # iTunes album / track IDs
            parts.append(f"itunes:{key}:{text.strip()}")
        elif any(w in key for w in ("comm", "comment", "description", "url", "wxxx", "woaf", "woas", "wors",
                                    "purl", "website", "source", "qobuz", "deezer", "spotify", "beatport",
                                    "bandcamp", "itunes", "encoded", "ripp", "\xa9cmt")):
            parts.append(text)
    t["isrc"] = isrc if _ISRC.fullmatch(isrc or "") else ""
    t["clue_text"] = " ".join(parts)[:4000]
    t["download_marker"] = download_marker(t["clue_text"])
    # A shop's own track ID, as its downloaders write it (SOURCE=Deezer, SOURCEID=1203751422):
    # the shop's album page, which MusicBrainz links to the digital release, follows from it.
    low = {str(k).lower(): v for k, v in tags.items()}
    src = " ".join(str(x) for x in (low.get("source") or [])) if isinstance(low.get("source"), list) else ""
    sid = " ".join(str(x) for x in (low.get("sourceid") or [])) if isinstance(low.get("sourceid"), list) else ""
    if src.strip().lower() == "deezer" and sid.strip().isdigit():
        t["store_track"] = f"deezer:{sid.strip()}"


_LINK_PATTERNS = (
    ("musicbrainz", re.compile(r"musicbrainz\.org/release/([0-9a-f-]{36})")),
    ("discogs", re.compile(r"discogs\.com/(?:[\w-]+/)?release/(\d+)")),
    ("url", re.compile(r"(https?://[\w-]+\.bandcamp\.com/album/[\w-]+)")),
    ("url", re.compile(r"(https?://(?:www\.)?deezer\.com/(?:\w{2}/)?album/\d+)")),
    ("url", re.compile(r"(https?://open\.spotify\.com/album/\w+)")),
    # with or without the country ("/us/"), the album's name and "id" before the number
    ("url", re.compile(r"(https?://(?:music|itunes)\.apple\.com/(?:[a-z]{2}/)?album/(?:[^/?#\s]+/)?(?:id)?\d+)")),
    ("url", re.compile(r"(https?://(?:www\.)?qobuz\.com/[\w/-]*album/[\w/-]+)")),
    ("url", re.compile(r"(https?://(?:www\.)?beatport\.com/release/[\w-]+/\d+)")),
)


def source_links(infos):
    """Release links found in the files' own tags: (MusicBrainz ids, Discogs ids, other URLs)."""
    text = " ".join(i.get("clue_text", "") for i in infos)
    mb, dg, urls = set(), set(), []
    for kind, rx in _LINK_PATTERNS:
        for m in rx.findall(text):
            if kind == "musicbrainz":
                mb.add(m)
            elif kind == "discogs":
                dg.add(m)
            elif m not in urls:
                urls.append(m)
    m = re.search(r"itunes:plid:(\d+)", text)
    if m:
        urls.append(f"https://music.apple.com/album/{m.group(1)}")
    return mb, dg, urls


_APPLE_ALBUM = re.compile(r"(?:music|itunes)\.apple\.com/(?:([a-z]{2})/)?album/(?:[^/?#\s]+/)?(?:id)?(\d+)")


def lookup_forms(url):
    """The forms of a shop link to ask MusicBrainz's /url lookup for. An Apple Music
    album is stored there as https://music.apple.com/<country>/album/<id> (the name
    and query left out), or without the country: both are tried, the link's own
    country first ("us" when it has none)."""
    m = _APPLE_ALBUM.search(url)
    if not m:
        return [url]
    country, aid = m.group(1) or "us", m.group(2)
    return [f"https://music.apple.com/{country}/album/{aid}", f"https://music.apple.com/album/{aid}"]


def deezer_isrc_releases(http, album):
    """Releases MusicBrainz holds for the ISRCs of this album on Deezer (Deezer
    lists every track's ISRC): finds a MusicBrainz release that a title search
    misses, e.g. one listed under another title or script."""
    artist = mc.artist_parts(album["artist"])[0]
    title = mc.search_title(album["title"])
    query = 'artist:"%s" album:"%s"' % (artist, title)
    data = http.get_json(f"https://api.deezer.com/search/album?q={q(query)}&limit=10", "deezer") or {}
    n = len(album["tracks"])        # (limit 10, read as [:3]: web_tag's identical search is a cache hit)
    for hit in (data.get("data") or [])[:3]:
        if int(hit.get("nb_tracks") or 0) != n:
            continue
        tracks = (http.get_json(f"https://api.deezer.com/album/{hit['id']}/tracks?limit=300", "deezer") or {}).get("data") or []
        if len(tracks) != n or not all(abs((t.get("duration") or 0) - a["secs"]) <= 3
                                       for t, a in zip(tracks, album["tracks"])):
            continue                                   # not this album
        if not album.get("barcodes") and not album.get("deezer_upc"):
            # QRY-7: the UPC Deezer sells this album under (its lengths are your files'): a barcode
            # to search the databases with - a clue, never your copy's barcode
            upc = str((http.get_json(f"https://api.deezer.com/album/{hit['id']}", "deezer") or {}).get("upc") or "")
            if upc.isdigit() and len(upc) >= 12:
                album["deezer_upc"] = upc
        common = None
        for t in [tracks[0], tracks[-1]]:
            isrc = t.get("isrc") or (http.get_json(f"https://api.deezer.com/track/{t['id']}", "deezer") or {}).get("isrc")
            if not isrc:
                continue
            d = http.get_json(f"https://musicbrainz.org/ws/2/isrc/{isrc}?inc=releases&fmt=json", "mb") or {}
            rels = {r["id"] for rec in d.get("recordings") or [] for r in rec.get("releases") or [] if r.get("id")}
            common = rels if common is None else common & rels
        if common:
            return common
    return set()


# --------------------------------------------------------------------------
# Shops by barcode: what Deezer and iTunes sell under the album's UPC
# --------------------------------------------------------------------------
DEEZER_NO_DATA = 800          # Deezer's "DataException: no data": it has no album under this code


def deezer_upc_album(http, code):
    """The album Deezer sells under this barcode, or None. Deezer answers every error with
    HTTP 200 and {"error": {"code": ...}}: only "no data" (800) means it has no such album.
    Any other error (4 = over its request limit, 700 = busy, ...) is not an answer: it is
    dropped from the cache, so a later run asks again, and raised so it is noted."""
    url = f"https://api.deezer.com/album/upc:{code}"
    data = http.get_json(url, "deezer-upc") or {}
    error = data.get("error")
    if error:
        code_no = error.get("code") if isinstance(error, dict) else None
        if code_no == DEEZER_NO_DATA:
            return None
        _forget(http, url)
        message = (error.get("message") if isinstance(error, dict) else str(error)) or "error"
        raise ProviderUnavailable("deezer-upc", "rate_limited" if code_no == 4 else "outage",
                                  f"Deezer error {code_no}: {message}")
    if not data.get("title"):
        return None
    tracks = [{"title": t.get("title") or "", "secs": float(t.get("duration") or 0)}
              for t in (data.get("tracks") or {}).get("data") or []]
    return {"shop": "Deezer", "barcode": code, "artist": (data.get("artist") or {}).get("name") or "",
            "title": data["title"], "tracks": tracks}


def _forget(http, url):
    """Drop a cached answer that was not a real answer (as get_json does for a body that is not JSON)."""
    db = getattr(http, "db", None)
    if db is not None:
        db.execute("DELETE FROM http_cache WHERE url=?", (url,))
        db.commit()


def itunes_upc_album(http, code):
    """The album the iTunes Store sells under this barcode, with its songs, or None."""
    data = http.get_json(f"https://itunes.apple.com/lookup?upc={code}&entity=song", "itunes-upc") or {}
    results = data.get("results") or []
    album = next((r for r in results if r.get("wrapperType") == "collection"), None)
    if not album or not album.get("collectionName"):
        return None
    songs = sorted((r for r in results if r.get("wrapperType") == "track"),
                   key=lambda r: (int(r.get("discNumber") or 1), int(r.get("trackNumber") or 0)))
    tracks = [{"title": r.get("trackName") or "", "secs": float(r.get("trackTimeMillis") or 0) / 1000}
              for r in songs]
    return {"shop": "iTunes", "barcode": code, "artist": album.get("artistName") or "",
            "title": _ITUNES_KIND.sub("", album["collectionName"]), "tracks": tracks}


# iTunes names the kind of release in its title ("First Light - EP", "Song - Single");
# MusicBrainz and Discogs do not, so the title is searched without it
_ITUNES_KIND = re.compile(r"\s+-\s+(?:EP|Single)$", re.I)


SHOP_UPC_LOOKUPS = (("Deezer", deezer_upc_album), ("iTunes", itunes_upc_album))


def shop_barcodes(barcodes):
    """The album's barcodes a shop can be asked for: those valid as an EAN-13 or a UPC-A
    (codes are kept without their leading zeros)."""
    return sorted(b for b in barcodes if any(mc.valid_barcode(f) for f in mc.barcode_variants(b)))


def shop_upc_albums(http, barcodes, limit=2):
    """What the shops sell under the album's barcodes: ([shop album], [failure notes]).
    Each barcode is asked as its EAN-13 and its UPC-A (a shop keeps one of them). A shop
    that cannot be reached is noted and the others are still asked."""
    found, failed = [], []
    for code in shop_barcodes(barcodes)[:limit]:
        for shop, lookup in SHOP_UPC_LOOKUPS:
            if shop in failed:
                continue
            for form in [f for f in mc.barcode_variants(code) if mc.valid_barcode(f)]:
                try:
                    hit = lookup(http, form)
                except AuthError:
                    raise
                except Exception:
                    failed.append(shop)
                    break
                if hit:
                    found.append(hit)
                    break
    return found, [f"{shop} barcode lookup failed (offline or unavailable); carried on without it"
                   for shop in failed]


def shop_fits(album, shop, cfg):
    """True when the shop's album has the files' track count and every known length agrees."""
    if len(shop["tracks"]) != len(album["tracks"]):
        return False
    pairs = [(a["secs"], s["secs"]) for a, s in zip(album["tracks"], shop["tracks"]) if s["secs"] > 0]
    return bool(pairs) and all(mc.duration_ok(a, s, cfg) for a, s in pairs)


def shop_note(album, shop, cfg):
    """The shop's hit as a clue: "Deezer: UPC 0724... = Artist - Title (lengths agree)"."""
    fit = ("lengths agree" if shop_fits(album, shop, cfg)
           else f"{len(shop['tracks'])} tracks, does not fit your files")
    return f"{shop['shop']}: UPC {shop['barcode']} = {shop['artist']} - {shop['title']} ({fit})"


def shop_probe(album, shop):
    """The album searched under the shop's artist and title: only the title searches are
    new work (its codes, links and disc IDs were searched already). The shop's UPC is not
    evidence: the files' own barcode is still what candidates are compared with."""
    return dict(album, artist=shop["artist"] or album["artist"], title=shop["title"],
                barcodes=set(), asins=[], catno_search=[], search_labels=[], label_catnos=[],
                toc_releases=set(), link_releases=set(), isrc_releases=set(), tag_release_mb=set(),
                toc_discogs=set(), tag_discogs_links=set(), tag_release_discogs=set())


def _whole(sc):
    """The release a scored candidate was made from: for a match with tracks missing, the
    whole release rather than the view of the tracks you have (scoring that view again would
    lose which tracks are missing)."""
    c = (sc.get("whole_view") or {}).get("cand") or sc["cand"]
    return c.get("sparse_cand") or c              # (BAR-13: a code twin's view, scored again as made)


def _rescored(res, extra, name, album, cfg, text=""):
    """`res` with the candidates in `extra` added, all scored again against the files."""
    cands = [_whole(s) for s in (res or {}).get("scored", [])]
    ids = {str(c["id"]) for c in cands}
    new = [c for c in extra if str(c["id"]) not in ids]
    if not new:
        return res                                    # nothing new: the result stands as it is
    mc.settle_title_numbers(album, cands + new)
    scored = mc.code_twins(album, [mc.score_candidate(album, c, cfg, text) for c in cands + new], cfg, text)
    return dict(mc.classify(scored, cfg), scored=scored, source=name)


def printed_catnos(res, album, text):
    """CAT-6: the catalogue numbers the found Discogs releases list, as Discogs writes them, that
    your scans print (BAR-8's catno_printed: whole, on a scan or booklet), letters and digits and
    5+ characters. Searched like the numbers the scan reading picks out itself, which leaves a
    label's letters and ONE digit alone ("CDCCR 3": "TRACK 1" looks the same): the other
    pressings sharing it are then compared too (Creedence Clearwater Revival - Chronicle,
    Volume Two: four Discogs releases are CDCCR 3, the title found one)."""
    out = []
    # (every release fetched - a dozen or so - in the order found, not ranked yet)
    for s in (res or {}).get("scored") or ():
        for raw in str(s["cand"].get("catno_shown") or "").split(", "):
            if _distinctive(raw) and raw not in out and mc.catno_printed(album, raw, text):
                out.append(raw)
    return out[:3]


def printed_catno_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt, use_discogs, source_notes):
    """CAT-6, once all the steps that find releases are done (Creedence's CDCCR 3 release came
    in by gnudb's title): the numbers printed_catnos finds that no search asked for yet."""
    if not use_discogs or not ocr_txt or not (dg_res or {}).get("scored") or _barcode_settles(final, album):
        return mb_res, dg_res, final        # (a decoded barcode on the release sure of: that is it)
    asked = {mc.norm_code(c) for c in album.get("catno_search") or ()} | \
            {mc.norm_code(c) for c in album.get("scan_catnos_searched") or ()}
    more = [c for c in printed_catnos(dg_res, album, ocr_txt) if mc.norm_code(c) not in asked]
    if not more:
        return mb_res, dg_res, final
    album["scan_catnos_searched"] = list(album.get("scan_catnos_searched") or ()) + more
    probe = dict(album, barcodes=set(), catno_search=more, asins=[], search_labels=[],
                 label_catnos=[], narrow_codes_first=True)
    try:
        found = discogs_search(http, probe, cfg, dm)
    except AuthError:
        raise
    except Exception as exc:
        source_notes.append(f"Discogs lookup of the catalogue number your scans print failed ({exc})")
        return mb_res, dg_res, final
    seen_ids = _cand_ids(mb_res, dg_res)
    dg_res = _scored_again(dg_res, found, "discogs", album, cfg, ocr_txt)
    _note_found(album, seen_ids, (mb_res, dg_res), "printed_catno")
    return mb_res, dg_res, _combine(mb_res, dg_res, album=album)


def _scored_again(res, extra, name, album, cfg, text=""):
    """`res` scored again against the files with the candidates in `extra` added, even when
    none is new (something the files show changed: fingerprints, a barcode). Each match is
    scored as its whole release (_whole), so one with tracks missing keeps them."""
    cands = [_whole(s) for s in (res or {}).get("scored", [])]
    ids = {str(c["id"]) for c in cands}
    cands += [c for c in extra if str(c["id"]) not in ids]
    if not cands:
        return res
    mc.settle_title_numbers(album, cands)
    mc.note_titles(album, cands)                       # (FLD-1)
    scored = mc.code_twins(album, [mc.score_candidate(album, c, cfg, text) for c in cands], cfg, text)
    return dict(mc.classify(scored, cfg), scored=scored, source=name)


def _rescored_all(res, album, cfg, text=""):
    """`res` with every candidate scored again against the files (something about them changed)."""
    if not res or not res.get("scored"):
        return res
    scored = mc.code_twins(album, [mc.score_candidate(album, _whole(s), cfg, text) for s in res["scored"]], cfg, text)
    return dict(mc.classify(scored, cfg), scored=scored, source=res.get("source"))


def both_databases_answered(use_mb, use_discogs, provider_errors=None):
    """MusicBrainz and Discogs were both asked and neither failed: only then can a barcode
    be on "no release" (one only the other database lists is not)."""
    return bool(use_mb and use_discogs and not ({"musicbrainz", "discogs"} & set(provider_errors or ())))


def unlisted_scan_barcodes(http, album, results, args=None):
    """The album's barcodes that were read off the scans (not the tags) and that no release
    carries: none of the candidates MusicBrainz and Discogs gave (their barcode searches
    included) and no shop sells anything under it. Empty when a shop could not be asked."""
    tags = {mc.barcode_key(b) for b in album.get("tag_barcodes") or ()}   # your copy's own
    listed = {mc.barcode_key(b) for res in results for sc in (res or {}).get("scored") or ()
              for b in sc["cand"].get("barcodes") or ()}
    # (only the barcodes the databases were searched by: one the scans show beside a different
    # barcode in the tags was not, and is never called unlisted - BAR-4)
    left = sorted(b for b in album.get("barcodes") or () if mc.barcode_key(b) not in listed | tags)
    if not left or (args is not None and not getattr(args, "use_shops", True)):
        return set()
    try:
        shops, failed = shop_upc_albums(http, left)
    except AuthError:
        raise
    except Exception:
        return set()
    if failed:
        return set()                                   # a shop not asked may sell it
    sold = {mc.barcode_key(s.get("barcode") or "") for s in shops} - {""}
    if shops and not sold:
        return set()                                   # sold, but under which barcode is unknown
    return {b for b in left if mc.barcode_key(b) not in sold}


def _search_key(title, artist):
    """What the title searches are made of: the same key means the same requests."""
    return mc.search_title(title).casefold(), mc.artist_parts(artist)[0].casefold()


def shop_upc_search(http, album, cfg, dm, mb_res, dg_res, text, use_mb, use_discogs, provider_errors=None,
                    barcodes=None):
    """When the album's barcode found nothing sure: what Deezer and iTunes sell under it.
    A shop album that fits the files (track count and lengths) under another title or
    artist is searched by that name on MusicBrainz and Discogs, and what comes back is
    scored like any other candidate. Returns (mb_res, dg_res, notes, source_failures).
    MusicBrainz or Discogs unavailable is a source failure, as for the other searches: it
    is returned in `source_failures` (a "no match" then becomes an error, retried later:
    the shop's title may be the only way to the album) and recorded in `provider_errors`;
    with Discogs off, MusicBrainz unavailable is raised, as the first search does.
    `barcodes` (default: all the album's) are the ones the shops are asked for."""
    shops, failed = shop_upc_albums(http, album["barcodes"] if barcodes is None else barcodes)
    source_failures = []
    notes = [shop_note(album, shop, cfg) for shop in shops]
    # the album's own name was searched already: only another spelling is new work
    searched = {_search_key(album["title"], album["artist"])}
    for shop in shops:
        key = _search_key(shop["title"], shop["artist"] or album["artist"])
        if key in searched or not shop_fits(album, shop, cfg):
            continue                                    # nothing new to search
        searched.add(key)
        mb_res, dg_res, more, failures = probe_search(
            http, shop_probe(album, shop), f"{shop['shop']} title", album, cfg, dm, mb_res, dg_res, text,
            use_mb, use_discogs, provider_errors)
        notes += more
        source_failures += failures
    return mb_res, dg_res, notes + failed, source_failures


def probe_search(http, probe, what, album, cfg, dm, mb_res, dg_res, text, use_mb, use_discogs,
                 provider_errors=None):
    """MusicBrainz and Discogs searched under another name (`probe`: a shop's or gnudb's
    title and artist); what comes back is scored against the files (`album`) like any other
    candidate. Returns (mb_res, dg_res, notes, source_failures): a provider unavailable is a
    source failure (recorded in `provider_errors`; MusicBrainz with Discogs off is raised),
    any other error a note. `what` names the title in the messages ("Deezer title")."""
    notes, source_failures = [], []
    extra = {"mb": [], "discogs": []}
    try:
        extra["mb"] = mb_search(http, probe, cfg) if use_mb else []
    except ProviderUnavailable as exc:
        if not use_discogs:
            raise
        source_failures.append(f"MusicBrainz search of the {what} failed ({exc})")
        if provider_errors is not None:
            provider_errors["musicbrainz"] = exc.kind
    except Exception as exc:
        notes.append(f"MusicBrainz search of the {what} failed ({exc})")
    try:
        extra["discogs"] = discogs_search(http, probe, cfg, dm) if use_discogs else []
    except AuthError:
        raise
    except ProviderUnavailable as exc:
        source_failures.append(f"Discogs search of the {what} failed ({exc})")
        if provider_errors is not None:
            provider_errors["discogs"] = exc.kind
    except Exception as exc:
        notes.append(f"Discogs search of the {what} failed ({exc})")
    mb_res = _rescored(mb_res, extra["mb"], "mb", album, cfg, text)
    dg_res = _rescored(dg_res, extra["discogs"], "discogs", album, cfg, text)
    return mb_res, dg_res, notes, source_failures


def shop_step(http, album, cfg, dm, mb_res, dg_res, final, text, args, use_mb, use_discogs, out,
              source_notes, asked):
    """The shops' step of `process`: when the album is still unsure and has barcodes the
    shops were not asked for yet (`asked` holds those that were), ask them and search
    what they sell. Returns (mb_res, dg_res, final); the clues go to out["shop_notes"],
    MusicBrainz or Discogs failing to `source_notes`."""
    # the ripper's notes' barcode is asked too: what a shop sells under it is a clue to
    # search, and it stays out of album["barcodes"] (never your copy's own, R3)
    codes = set(album["barcodes"]) | set(album.get("note_barcodes") or ())
    new = [b for b in shop_barcodes(codes) if mc.barcode_key(b) not in asked]
    if (final["status"] == "auto" or not getattr(args, "use_shops", True) or not (use_mb or use_discogs)
            or not new):
        return mb_res, dg_res, final
    asked.update(mc.barcode_key(b) for b in new)
    failures = []
    try:
        new_mb, new_dg, notes, failures = shop_upc_search(
            http, album, cfg, dm, mb_res, dg_res, text, use_mb, use_discogs,
            getattr(args, "provider_errors", None), barcodes=new)
    except AuthError:
        raise
    except ProviderUnavailable:         # only MusicBrainz with Discogs off gets here: retried later
        raise
    except Exception as exc:
        new_mb, new_dg = mb_res, dg_res
        notes = [f"shop barcode lookup failed ({type(exc).__name__}: {exc}); carried on without it"]
    source_notes.extend(failures)
    if notes:
        out["shop_notes"] = list(out.get("shop_notes") or []) + notes
    if new_mb is mb_res and new_dg is dg_res:
        return mb_res, dg_res, final                   # nothing new found: the result stands
    new_final = _combine(new_mb, new_dg, album=album)
    if new_final["status"] != "auto":                  # what the investigation said still holds
        new_final["why"] = list(new_final.get("why") or []) + [
            w for w in final.get("why") or [] if w.startswith("investigated:")]
    return new_mb, new_dg, new_final


def link_releases(http, album):
    """MusicBrainz releases the files' shop pages lead to (Bandcamp, Deezer, Spotify,
    Apple, Qobuz, Beatport: MusicBrainz's /url lookup of the page the files were bought
    from), and the releases holding the files' ISRCs.

    A MusicBrainz or Discogs release link in the tags is not read here: whoever tagged the
    files wrote it (like a release ID tag), so it is a candidate to fetch and score
    (album["tag_release_mb"] / ["tag_release_discogs"]), never proof. A failed /url or /isrc lookup is recorded in album["clue_failures"]
    ("musicbrainz link lookup"), never read as "no release": the album is retried. When an
    ISRC lookup failed, no ISRC evidence is used at all (the releases of fewer codes would
    be a looser match than the releases of all of them)."""
    found = set()
    album["link_releases"] = set()               # (what stands if every lookup below fails)
    album["isrc_releases"] = set()
    failed = []

    def mb_lookup(url):
        try:
            return http.get_json(url, "mb") or {}
        except _CLUE_ERRORS as exc:             # a lead lost to MusicBrainz failing: reported
            failed.append(exc)
            return None
    for ref in sorted(album.get("store_tracks") or ())[:2]:
        shop, tid = ref.split(":", 1)
        if shop == "deezer":
            try:
                track = http.get_json(f"https://api.deezer.com/track/{tid}", "deezer") or {}
            except Exception:
                track = {}
            aid = (track.get("album") or {}).get("id")
            url = f"https://www.deezer.com/album/{aid}" if aid else ""
            if url and url not in (album.get("tag_urls") or []):
                album["tag_urls"] = [url] + list(album.get("tag_urls") or [])
    for link in (album.get("tag_urls") or [])[:4]:
        for url in lookup_forms(link):
            data = mb_lookup("https://musicbrainz.org/ws/2/url?resource=" + q(url) + "&inc=release-rels&fmt=json")
            if data is None:
                continue                         # (this form failed: the next one may answer)
            rids = {(r.get("release") or {}).get("id") for r in data.get("relations") or []} - {None}
            found |= rids
            if rids:
                break
    album["link_releases"] = set(found)
    isrc_rels, isrc_failed = None, False
    for code in [c for c in album.get("isrcs") or [] if c][:3]:
        data = mb_lookup(f"https://musicbrainz.org/ws/2/isrc/{code}?inc=releases&fmt=json")
        if data is None:
            isrc_failed = True
            continue
        rels = {rel["id"] for rec in data.get("recordings") or [] for rel in rec.get("releases") or [] if rel.get("id")}
        if rels:
            isrc_rels = rels if isrc_rels is None else (isrc_rels & rels)
    if isrc_failed:
        isrc_rels = None                         # a partial intersection is looser: none at all
    if failed:
        exc = failed[-1]
        album.setdefault("clue_failures", {})["musicbrainz link lookup"] = (
            _clue_error_text(exc), getattr(exc, "kind", "outage"))
    album["isrc_releases"] = isrc_rels or set()
    return found | (isrc_rels or set())


# "01 - Title", "1-03 Title", "A2. Title", "03. Artist - Title": tracks named by file only
_NAME_NUM = re.compile(r"^(?:(\d)\s*[-.]\s*)?(\d{1,3})\s*(?:[-._)]\s*|\s+)(.+)$")
_NAME_SIDE = re.compile(r"^([A-Ha-h])(\d{1,2})\s*[-._)]?\s+(.+)$")
# TRK-13: a disc written tight against its track, "11-01 - Title": disc 11's track 1 - only when
# the whole folder reads so (_two_digit_discs); "11 - Title" and "12 - 99 Problems" stay a track
# number and its title, and so does "02-2 Minutes To Midnight" in an album of "01-Aces High". A
# one-digit disc takes a two-digit track ("1-01 Title" .. "9-12 Title" beside "10-01 Title": a box)
_NAME_DISC2 = re.compile(r"^(?:(\d{2})[-.](\d{1,3})|(\d)[-.](\d{2,3}))\s*(?:[-._)]\s*|\s+)(.+)$")


def _two_digit_discs(infos):
    """TRK-13: the files' (disc, track, rest) read off names "NN-NN Title" (or "N-NN Title"), by
    position in INFOS - None unless the whole folder agrees: every numbered file is so named (a
    hidden track "00. Hidden" aside), each disc's tracks are told apart and start at 1 (or 0), and a
    file's track tag is the second number. A disc starting at track 2 (its first track missing) is
    read only beside another disc starting at 1. A title starting with a number ("08-22 Acacia
    Avenue", "01-99 Luftballons") is no disc."""
    got, by_disc = {}, {}
    for k, (p, i) in enumerate(infos):
        stem = Path(p).stem
        m = _NAME_DISC2.match(stem)
        if not m:
            n = _NAME_NUM.match(stem)
            if n and not n.group(1) and int(n.group(2)) == 0:
                continue                                   # (a hidden track numbered 0: read as before)
            if n or _NAME_SIDE.match(stem):
                return None                                # (numbered otherwise: the folder disagrees)
            continue
        disc, num = int(m.group(1) or m.group(3)), int(m.group(2) or m.group(4))
        if not disc or (i.get("num") and i["num"] != num):
            return None
        got[k] = (disc, num, m.group(5).strip())
        by_disc.setdefault(disc, []).append(num)
    if not got or any(len(set(ns)) != len(ns) for ns in by_disc.values()):
        return None
    starts = [min(ns) for ns in by_disc.values()]
    if any(s > 2 for s in starts) or (2 in starts and (len(starts) < 2 or min(starts) > 1)):
        return None
    # (wave B review: "01-1. Allegro", "02-2. Presto", "03-1. Largo" are a sonata's movements, no
    # discs - a disc from track 2 counts only with two tracks on it, and discs are fewer than files)
    if any(min(ns) == 2 and len(ns) < 2 for ns in by_disc.values()) or len(got) <= len(by_disc):
        return None
    return got


def names_from_files(infos):
    """Fill track number, disc and title from the file names where the tags have none."""
    parsed = []
    discs2 = _two_digit_discs(infos)
    for k, (p, i) in enumerate(infos):
        stem = Path(p).stem
        m, side = _NAME_NUM.match(stem), _NAME_SIDE.match(stem)
        if discs2 and k in discs2:
            parsed.append((p, i, *discs2[k]))
        elif m:
            parsed.append((p, i, int(m.group(1) or 0), int(m.group(2)), m.group(3).strip()))
        elif side:
            parsed.append((p, i, 0, (ord(side.group(1).upper()) - 64) * 100 + int(side.group(2)), side.group(3).strip()))
        else:
            parsed.append((p, i, 0, 0, stem))
    rests = [r for *_x, r in parsed]
    heads = {r.split(" - ", 1)[0] for r in rests if " - " in r}
    common = next(iter(heads)) if len(heads) == 1 and all(" - " in r for r in rests) and len(rests) > 1 else None
    sides = sorted({n for _p, _i, _d, n, _r in parsed if n >= 100})
    for p, i, disc, num, rest in parsed:
        title = rest.split(" - ", 1)[1] if common else rest
        if re.fullmatch(r"[A-Z0-9-]{1,14}", title) and len(rests) > 1:
            title = ""                                     # "001.ITKWEDTSIM": initials, not a title
        if num >= 100 and sides:
            num = sides.index(num) + 1                     # vinyl sides A1, A2, B1 ... in order
        if not i.get("num") and num:
            i["num"] = num
        elif not i.get("num") and num == 0 and _NAME_NUM.match(Path(p).stem):
            i["num0"] = True                               # "00 - Hidden": numbered 0
        if not i.get("disc") and disc:
            i["disc"] = disc
        if not i.get("title") and title:
            i["title"] = title.replace("_", " ").strip()


_MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# a bare MBID in a comment (not part of a link: those are read by source_links), and a
# Discogs release number written out ("Discogs: 1441661", "DISCOGS_RELEASE_ID=1441661")
_BARE_MBID = re.compile(r"(?<![0-9a-zA-Z/=-])(" + _MBID.pattern + r")(?![0-9a-zA-Z-])", re.I)
_BARE_DISCOGS = re.compile(r"\bdiscogs[ _-]?(?:release[ _-]?(?:id)?\s*[:#=]?|(?:id)?\s*[:#=]|r)\s*r?(\d{3,10})\b", re.I)


def _release_id(t, key, value):
    """A release ID tag: the files were tagged before. Kept as a candidate to look up
    and score like any other, never as proof (the tags may be wrong)."""
    t["has_ids"] = True
    value = str(value or "").strip()
    # (TAG-3: the value as it stands, whatever its spelling - "r123", "[r123]" - for the
    # plan's one release per file: engine._one_release reads it normalised)
    if value:
        t["id_tags"] = dict(t.get("id_tags") or {}, **{_ID_FIELDS[key]: value})
    if key == "musicbrainzalbumid" and _MBID.fullmatch(value.lower()):
        t["mb_albumid"] = value.lower()
    elif key == "discogsreleaseid" and value.isdigit():
        t["discogs_releaseid"] = value


# REP-1: the pressing details (and the album title holding the edition) a job of TagMender's
# wrote, read again as they were before it when its own album is planned again
# (not ISRCs: they name the recordings, shared by every pressing, and never pick one - Q4)
# ... and the disc and track numbers it gave them (from the release's media: a bonus disc
# numbered 3 after a DVD the files lack), which lay out the discs it is matched by
# (and their totals, so restored numbers never sit beside TagMender's totals; MP4's trkn/disk
# pairs are not restored: read as they are)
REPLAN_FIELDS = ("barcode", "catalognumber", "label", "releasecountry", "media", "date", "album", "asin", "isrc",
                 "discnumber", "tracknumber", "totaltracks", "totaldiscs")
# Vorbis names TagMender writes a field under besides its own (TOTALTRACKS and TRACKTOTAL)
_VORBIS_ALIASES = {"totaltracks": ("tracktotal",), "totaldiscs": ("disctotal",)}
# ... where read_file finds them in ID3 and MP4 files (Vorbis comments: by the field's name)
_ID3_FIELD = {"TPUB": "label", "TMED": "media", "TDRC": "date", "TDRL": "date", "TALB": "album",
              "TPOS": "discnumber", "TRCK": "tracknumber"}
_ID3_TXXX_FIELD = {"catalognumber": "catalognumber", "barcode": "barcode", "asin": "asin",
                   "musicbrainzalbumreleasecountry": "releasecountry"}
_MP4_FIELD = {"\xa9alb": "album", "\xa9day": "date", "catalognumber": "catalognumber", "barcode": "barcode",
              "asin": "asin"}
# ... and in ASF (WMA) files, their WM/ names (as read_file's other keys see them: spaces,
# "_" and "-" dropped, lower case), beside the field's own name
_ASF_FIELD = {"catalognumber": "wm/catalogno", "label": "wm/publisher", "media": "wm/media",
              "barcode": "wm/barcode", "date": "wm/year", "album": "wm/albumtitle",
              "releasecountry": "musicbrainz/albumreleasecountry"}
# TagMender's own jobs, parsed once per plan file: {job: (plan.json mtime, albums)}
_OWN_JOBS = {}
# the path index built from them: (signature of the job history, {path: (MusicBrainz ids, Discogs ids)})
_OWN_INDEX = [None, {}]
_OWN_LOCK = threading.Lock()


def _own_job_files(job):
    """[(source folder, exact, [(src, dst, op, MusicBrainz ids, Discogs ids)])] for each album
    of a job's plan. The IDs are those the file holds afterwards that TagMender may own: the
    ones it wrote of the release it identified exactly, or (no ID changed) any ID of that
    release the file kept; never a preserved ID of another release. Cached per plan file."""
    path = exclusions.STATE_DIR / "jobs" / str(job) / "plan.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    with _OWN_LOCK:
        hit = _OWN_JOBS.get(job)
        if hit and hit[0] == mtime:
            return hit[1]
    albums = []
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        plan = {}
    for a in plan.get("albums") or ():
        ident = a.get("identification") or {}
        exact = ident.get("tier") == "exact"
        rid = str(ident.get("release_id") or "").lower()
        chosen = frozenset(({rid} | set(_MB_DISCOGS_RE.findall(str(ident.get("url") or "")))) - {""})
        # REP-1: a release identified by both databases ("musicbrainz+discogs") names one of
        # them by its URL; the other's ID the job wrote came from that same pick (its field's
        # provenance is that database), so it is TagMender's too
        providers = set(str(ident.get("provider") or "").split("+")) - {""}
        prov = ident.get("provenance") or {}
        files = []
        for fe in a.get("files") or ():
            if not fe.get("dst"):
                continue
            rows = [r for r in fe.get("diff") or () if r.get("field")]
            # (an ID row whose value the job left as it was - "kept (confidence below replace
            # threshold)", preserved, locked - is no ID it wrote: the file kept the one it had)
            after = {r.get("field"): str((r.get("after") or [""])[0] or "") for r in rows
                     if r.get("field") in ("musicbrainz_albumid", "discogs_release_id")
                     and _norm_values(r.get("before")) != _norm_values(r.get("after"))}
            ids = []
            for field in ("musicbrainz_albumid", "discogs_release_id"):
                if field in after:          # written: only an ID of the release it identified
                    v = after[field].lower() if field == "musicbrainz_albumid" else after[field]
                    mine = chosen | ({v} if prov.get(field) in providers else set())
                    ids.append(frozenset({v}) & mine)
                else:                       # kept: the file's own ID, when it is that release's
                    ids.append(chosen)
            # REP-1: the pressing details the job wrote, as they were before it and as it left them
            wrote = {r["field"]: (tuple(str(x) for x in r.get("before") or ()),
                                  tuple(str(x) for x in r.get("after") or ()))
                     for r in rows if r["field"] in REPLAN_FIELDS or pressing_field(r["field"])
                     or credit_field(r["field"]) or r["field"] in ("tagmender", "tagmender_reason",
                                                                    "musicbrainz_recordingid")}
            # REP-1: the file named a release before this job: an ID row whose value before is not
            # empty (whose, _own_index decides). Never inferred from a missing row: a job writes
            # none for an ID it left alone, held or not (a preserved empty field, a source left out)
            named = any(r.get("before") for r in rows if r["field"] in ("musicbrainz_albumid", "discogs_release_id"))
            # (which IDs the job left as the file had them: an earlier job's own ID stays its own)
            kept = tuple(f not in after for f in ("musicbrainz_albumid", "discogs_release_id"))
            files.append((str(fe.get("src") or fe["dst"]), str(fe["dst"]), fe.get("op"), *ids, wrote, named, kept))
        # REP-1 / TAG-1: what decided the pressing in this job ("pressing chosen by catalogue
        # number 636834 on the scans", "... by track lengths closest ..."), or "": a later plan
        # asks whether your copy still shows it (match_core._still_decides)
        # (CHG-1: a release you chose is recorded as yours, whatever other clue the job also had)
        said = [str(e) for e in ident.get("evidence") or () if str(e).startswith("pressing chosen by ")]
        decided = "pressing chosen by you" if "pressing chosen by you" in said else (said[0] if said else "")
        # (DSC-12a / DSC-14b / DSC-16: a held box or disc you ticked is your choice - kept by a later
        # run as a release you chose is, unless a barcode or catalogue number of yours disagrees)
        if a.get("held") and a.get("held_ok") and set(ident.get("reason_codes") or ()) & {
                "disc_not_proven", "disc_id_box_disc", "lengths_box_disc"}:
            decided = "pressing chosen by you"
        albums.append((a.get("source_dir"), exact, files, decided))
    with _OWN_LOCK:
        _OWN_JOBS[job] = (mtime, albums)
    return albums


def _own_index():
    """{file path: (MusicBrainz ids, Discogs ids)} TagMender's jobs own, built once per process
    and again only when the job history changed (state.db, its WAL, its job rows)."""
    db_path = exclusions.STATE_DIR / "state.db"
    try:
        st = db_path.stat()
    except OSError:
        return {}
    try:
        wal = os.stat(str(db_path) + "-wal")
        wal = (wal.st_mtime_ns, wal.st_size)
    except OSError:
        wal = None
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            # the newest job and album row (job_albums is only ever appended to: its newest
            # rowid is enough), and how many jobs were undone (jobs: one row per job, few)
            sig = (str(db_path), st.st_mtime_ns, st.st_size, wal,
                   db.execute("SELECT MAX(rowid), COUNT(*), SUM(status LIKE 'undone%') FROM jobs").fetchone(),
                   db.execute("SELECT MAX(rowid) FROM job_albums").fetchone())
            with _OWN_LOCK:
                if _OWN_INDEX[0] == sig:
                    return _OWN_INDEX[1]
            rows = db.execute("SELECT a.job, a.album FROM job_albums a JOIN jobs j ON j.job = a.job "
                              "WHERE a.status IN ('done', 'unchanged') AND COALESCE(j.status, '') NOT LIKE 'undone%' "
                              "ORDER BY a.ts").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    done, last = {}, {}
    for i, (job, folder) in enumerate(rows):
        done.setdefault(job, set()).add(folder)
        last[job] = i
    owned, wrote, why = {}, {}, {}
    # Jobs in order: a file a job moved carries what was owned at its old path to the new one
    # (a copy to both); an album identified exactly owns the IDs that job left in its files.
    # REP-1: wrote[path] = (the album folder the file was in before TagMender's first job on
    # it, {field: (value before TagMender, value it left)}): the earliest job's "before" stands
    for job in sorted(done, key=last.get):
        for folder, exact, files, decided in _own_job_files(job):
            if folder not in done[job]:
                continue
            for src, dst, op, mb, dg, fields, named, kept in files:
                carried = owned.get(src)
                # (release IDs the file had before this job that were not TagMender's: another
                # tagger's - what it wrote beside them stays another tagger's word, REP-1)
                foreign = bool(named) and carried is None
                if src != dst and carried is not None:
                    if op != "copy":
                        owned.pop(src, None)
                    owned[dst] = carried
                if src != dst and src in why:
                    why[dst] = why.pop(src) if op != "copy" else why[src]
                if exact and (mb or dg) and decided:
                    why[dst] = decided           # (a job that only kept the release keeps its reason)
                elif exact and (mb or dg) and not all(kept):
                    why.pop(dst, None)           # (a release chosen anew, its reason not recorded)
                if exact and (mb or dg):
                    # REP-1: an ID an earlier job of TagMender's wrote, which this job left as it
                    # was (its pick below the replace threshold kept it), is still TagMender's own -
                    # never another tagger's because a later job did not write it again
                    was = carried or (frozenset(), frozenset())
                    owned[dst] = (mb | (was[0] if kept[0] else frozenset()),
                                  dg | (was[1] if kept[1] else frozenset()))
                prior = wrote.get(src)
                if src != dst and prior is not None and op != "copy":
                    wrote.pop(src, None)
                # (the folder the file lay in itself before TagMender's first job on it: the
                # album folder only when that is the job's own folder, not one disc folder of a
                # set the job planned under its first disc's name)
                first_folder, first_dir, earlier, was_foreign = prior if prior else (folder, os.path.dirname(src), {},
                                                                                     foreign)
                # the earliest job's "before" stands while the chain is unbroken; a later job that
                # found the field otherwise than the earlier one left it (you edited it in between)
                # starts it again from what it found
                merged = {f: (earlier[f][0] if f in earlier and _same_values(earlier[f][1], b) else b, a)
                          for f, (b, a) in fields.items()}
                merged.update({f: v for f, v in earlier.items() if f not in merged})
                wrote[dst] = (first_folder, first_dir, merged, was_foreign)
    with _OWN_LOCK:
        _OWN_INDEX[:] = [sig, owned, wrote, why]
    return owned


def tagmender_decided(paths) -> str:
    """REP-1 / TAG-1: what decided the pressing when TagMender's own job chose the release these
    files carry ("pressing chosen by ..."), the same for every file; "" when no job recorded one
    (a job before this was kept, a pick no clue of your copy decided) or the files disagree."""
    if not paths:
        return ""
    _own_index()
    with _OWN_LOCK:
        why = _OWN_INDEX[3] if len(_OWN_INDEX) > 3 else {}
    found = {why.get(str(p)) or why.get(os.path.realpath(str(p))) or "" for p in paths}
    return found.pop() if len(found) == 1 else ""


def tagmender_wrote(files):
    """True when TagMender itself wrote the release IDs these files carry: for every file
    [(path, MusicBrainz id, Discogs id)], a job of TagMender's (not undone) that ended done
    or unchanged identified that release exactly and left that very ID in that file (written,
    or kept as it was), and every later job of TagMender's that moved the file carried it to
    this path. Read from the state database's job history and the jobs' plans (read only).
    Re-processing such an album (a watched folder given a profile that moves it) keeps its
    release IDs as TagMender's own (TAG-1); the pressing details its job wrote are read as they
    were before it (REP-1, tagmender_originals).
    False when any file's IDs are not TagMender's (another tagger, or edited since), or the
    history is gone (pruned jobs, the album moved by hand since)."""
    if not files:
        return False
    owned = _own_index()
    if not owned:
        return False
    for path, mb, dg in files:
        own = owned.get(str(path)) or owned.get(os.path.realpath(str(path)))
        if not own or not (mb or dg) or (mb and str(mb).lower() not in own[0]) or (dg and str(dg) not in own[1]):
            return False
    return True


def tagmender_originals(paths):
    """REP-1: what TagMender's own jobs changed in these files, to read them as the copy was
    before TagMender tagged it: (the album folder name before TagMender's first job on them,
    {path: {field: (value before TagMender, value it left)}}, {path: whether that file named
    another tagger's release before TagMender's first job on it}). read_file uses a value before
    only where the field still holds what TagMender left (a field edited since is yours, and
    read as it is). Only when TagMender's jobs tagged every one of the files; else ("", {})."""
    if not paths:
        return "", {}, {}
    _own_index()
    with _OWN_LOCK:
        wrote = _OWN_INDEX[2] if len(_OWN_INDEX) > 2 else {}
    folders, out, foreign = set(), {}, {}
    for p in paths:
        hit = wrote.get(str(p)) or wrote.get(os.path.realpath(str(p)))
        if hit is None:
            return "", {}, {}
        folder, first_dir, fields, by_tagger = hit
        foreign[str(p)] = bool(by_tagger)
        # (a folder name only when every file lay in the job's own album folder or a disc folder
        # inside it: never a disc folder of a set side by side, "Album CD1" / "Album CD2", whose
        # job is named after its first disc - DSC-1)
        top, own = os.path.normpath(str(folder or "")), os.path.normpath(str(first_dir or ""))
        folders.add(os.path.basename(top) if own == top or own.startswith(top + os.sep) else None)
        out[str(p)] = {f: v for f, v in fields.items() if f in REPLAN_FIELDS}
    one = folders.pop() if len(folders) == 1 else None
    return one or "", out, foreign


# TAG-3: the fields of one pressing a job of TagMender's may have written (its release IDs, its
# release track IDs, barcode, catalogue number, label, country, media, ASIN, the Discogs
# plugin's fields of one release): what an album found album only again takes back
RESTORE_FIELDS = ("musicbrainz_albumid", "musicbrainz_trackid", "discogs_release_id", "barcode", "catalognumber",
                  "label", "releasecountry", "media", "asin")
DG_ALBUM_FIELDS = ("discogs_master_id", "discogs_artist_id", "discogs_albumartist_id", "discogs_style")


def pressing_field(field) -> bool:
    """TAG-3: a field of one pressing (RESTORE_FIELDS, or a Discogs field of one release)."""
    f = str(field or "")
    return f in RESTORE_FIELDS or (f.startswith("discogs_") and f not in DG_ALBUM_FIELDS)


# REP-2: the credit and performer roles of a track (Picard's names, the Discogs plugin's
# discogs_credit_*): what a later identification of the same album may no longer give a file
# (CRD-1 scoped Discogs credits to their tracks), taken back where TagMender's own job wrote it
CREDIT_FIELDS = ("composer", "lyricist", "writer", "arranger", "conductor", "producer", "engineer", "mixer",
                 "remixer", "djmixer", "orchestra", "chorusmaster")


def credit_field(field) -> bool:
    """REP-2: a credit or performer role (performer:*, producer, engineer, discogs_credit_*,
    CRD-5's credit:* and publisher ...)."""
    f = str(field or "").lower()
    return f in CREDIT_FIELDS or f == "publisher" or f.startswith(("performer:", "discogs_credit_", "credit:"))


def tagmender_credit_writes(paths) -> dict:
    """REP-2: {path: {field: (value before TagMender, value it left)}} of the credit fields
    (credit_field) TagMender's own jobs wrote in each of these files, read from the job history
    as tagmender_originals reads it; files TagMender's jobs never tagged are left out."""
    if not paths:
        return {}
    _own_index()
    with _OWN_LOCK:
        wrote = _OWN_INDEX[2] if len(_OWN_INDEX) > 2 else {}
    out = {}
    for p in paths:
        hit = wrote.get(str(p)) or wrote.get(os.path.realpath(str(p)))
        if hit is None:
            continue
        own = {f: v for f, v in hit[2].items() if credit_field(f)}
        if own:
            out[str(p)] = own
    return out


def tagmender_left(path, field) -> tuple | None:
    """REC-10: the value TagMender's own jobs left in FIELD of the file at PATH (as the job history
    has it: _own_index), or None when no job of TagMender's wrote that field there."""
    _own_index()
    with _OWN_LOCK:
        wrote = _OWN_INDEX[2] if len(_OWN_INDEX) > 2 else {}
    hit = wrote.get(str(path)) or wrote.get(os.path.realpath(str(path)))
    got = (hit[2] if hit else {}).get(field)
    # (a job that kept the file's own value - below the replace threshold, preserved, locked -
    # wrote nothing: its history row has the same value before and after, and the value is yours)
    if not got or _same_values(got[0], got[1]):
        return None
    return tuple(got[1])


def tagmender_pressing_writes(paths, title=False) -> dict:
    """TAG-3: {path: {field: (value before TagMender, value it left)}} of the pressing fields
    TagMender's own jobs wrote in these files (pressing_field), as tagmender_originals reads
    the history; {} when TagMender's jobs did not tag every one of them."""
    if not paths:
        return {}
    _own_index()
    with _OWN_LOCK:
        wrote = _OWN_INDEX[2] if len(_OWN_INDEX) > 2 else {}
    out = {}
    for p in paths:
        hit = wrote.get(str(p)) or wrote.get(os.path.realpath(str(p)))
        if hit is None:
            return {}
        # (and the date: a pressing's own date is taken back only when it is the losing one's -
        # engine._restore_own decides)
        # (title: the album title too - what a held album whose pick TagMender withdrew takes back)
        out[str(p)] = {f: v for f, v in hit[2].items() if pressing_field(f) or f == "date"
                       or (title and f in ("album", "tagmender", "tagmender_reason"))}
    return out


def _norm_values(values):
    return tuple(str(v).strip() for v in values or () if str(v).strip())


# how formats store several values in one (ID3v2.3 "/", APEv2 a NUL, some taggers "; ")
_JOINS = ("/", "\x00", "; ", ";", " / ")


def _same_values(current, written):
    """The field holds what was written: the same values, or them joined as one (an ID3v2.3
    frame "IOM 290/SPV 79690 CD", an APE item joined by NUL)."""
    cur, want = _norm_values(current), _norm_values(written)
    if cur == want:
        return True
    if len(cur) == 1 and len(want) > 1:
        return cur[0] in {j.join(want) for j in _JOINS}
    if len(want) == 1 and len(cur) > 1:
        return want[0] in {j.join(cur) for j in _JOINS}
    return False


# TRK-8: the tags naming a file's MusicBrainz recording ("MUSICBRAINZ_TRACKID") or track
# ("MUSICBRAINZ_RELEASETRACKID") - keys without spaces, dashes or underscores, lower-case
_TRACK_ID_KEYS = ("musicbrainztrackid", "musicbrainzrecordingid", "musicbrainzreleasetrackid")


def _track_id(t, value):
    """TRK-8: add a MusicBrainz recording or track ID a file's tag gives to t["track_ids"]."""
    v = str(value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", v) and v not in t["track_ids"]:
        t["track_ids"].append(v)


def tag_release_ids(infos):
    """(MusicBrainz ids, Discogs ids) the files' tags and comments name as their release."""
    mb, dg = set(), set()
    for i in infos:
        if i.get("mb_albumid"):
            mb.add(i["mb_albumid"])
        if i.get("discogs_releaseid"):
            dg.add(i["discogs_releaseid"])
        text = i.get("clue_text") or ""
        mb |= {m.lower() for m in _BARE_MBID.findall(text)}
        dg |= set(_BARE_DISCOGS.findall(text))
    return mb, dg


def _before_tagmender(before, field, current):
    """REP-1: the value a field had before TagMender's job wrote it, when it still holds what
    the job left (`before`: {field: (before, after)}); else None (read the field as it is)."""
    hit = (before or {}).get(field)
    if hit is None or not _same_values(current, hit[1]):
        return None
    return list(hit[0])


def read_file(path, before=None):
    """The tags and audio facts of one file. `before` (REP-1, tagmender_originals): the
    pressing details TagMender's own job wrote, read as they were before it. SPD-2: within
    tagio.reading() an unchanged file is read once (each caller gets its own copy)."""
    memo, key = tagio.read_memo("read_file", path) if not before else (None, None)
    if memo is None:
        return _read_file(path, before)
    if key not in memo:
        memo[key] = _read_file(path, before)
    return copy.deepcopy(memo[key])


def _read_file(path, before=None):
    t = {"title": "", "num": 0, "disc": 0, "album": "", "artist": "", "track_artist": "", "year": 0,
         "barcode": "", "barcode_from": "", "asin": "", "catno": "", "secs": 0.0,
         "label": "", "country": "", "media": "", "date": "",   # pressing details in the tags
         "country_plain": "",                                   # (CAT-10: a plain COUNTRY tag)
         "rate": 0, "bits": 0, "samples": 0, "lossless": False,  # the audio itself
         "has_ids": False,      # already carries a MusicBrainz or Discogs release ID
         "mb_albumid": "", "discogs_releaseid": "",    # ... and which (a candidate, not evidence)
         "id_tags": {},         # ... as written: {field: value} (TAG-3, engine._one_release)
         "audio_md5": 0,        # FLAC's checksum of the decoded audio (0 = unknown)
         "isrc": "", "clue_text": "",   # ISRC, and comments/URLs/store IDs left by shops and rippers
         "download_marker": "",         # the shop those comments name (kept when blind)
         "tracktotal": 0,               # the album's track count, as the tags have it
         "write_failed_total": 0,       # TagMender's own "write_failed: ... 10 of 12" marker: the 12
         "cdtoc": "",                   # the ripper's CDTOC tag: the whole disc's TOC ("20+96+1937+...")
         "credit": "",                  # who the files say performed/wrote it: track artist, copyright, composer
         "track_ids": []}               # TRK-8: the MusicBrainz recording and track IDs it is tagged with
    try:
        _source_clues(path, t)
        # PRV-1: ISRCs TagMender's job wrote (from the release it chose) are read as they were
        # before it - read back they would prove that release's recordings as the album's
        hit = (before or {}).get("isrc")
        if hit is not None and t.get("isrc"):
            def _k(v):
                return str(v or "").strip().upper().replace("-", "")
            if t["isrc"] in {_k(v) for v in hit[1] or ()}:
                was = [_k(v) for v in hit[0] or () if _k(v)]
                t["isrc"] = was[0] if was and _ISRC.fullmatch(was[0]) else ""
        if path.suffix.lower() in (".m4a", ".mp4"):
            f = MP4(path)
            t["secs"] = f.info.length
            for k, v in (f.tags or {}).items():
                nk = re.sub(r"[\s_\-]", "", (k.decode() if isinstance(k, bytes) else k).lower()
                            .replace("----:com.apple.itunes:", ""))
                field = _MP4_FIELD.get(k) or _MP4_FIELD.get(nk) if before else None
                if field:
                    cur = [x.decode("utf-8", "ignore") if isinstance(x, bytes) else str(x) for x in v]
                    was = _before_tagmender(before, field, cur)
                    if was is not None:
                        v = was
                if k == "\xa9nam": t["title"] = _txt(v)
                elif k == "\xa9alb": t["album"] = _txt(v)
                elif k == "aART": t["artist"] = _names(v)
                elif k == "\xa9ART":
                    t["track_artist"] = _txt(v)
                    t["artist"] = t["artist"] or _txt(v)
                elif k == "\xa9day": t["year"] = _int(v[0] if v else "")
                elif k == "trkn" and v:
                    t["num"], t["tracktotal"] = v[0][0], (v[0][1] if len(v[0]) > 1 else 0)
                    # (trkn (0, N) is the total alone, no number: a file numbered 0 only when
                    # its name says 00 too, names_from_files)
                elif k == "disk" and v: t["disc"] = v[0][0]
                elif _plain_key(nk) in _BARCODE_KEYS + _ASIN_KEYS: _code_tag(t, nk, _txt(v))
                elif nk in _CATNO_KEYS and not t["catno"]: t["catno"] = _txt(v)
                elif nk in _ID_KEYS: _release_id(t, nk, _txt(v))
                elif nk in _TRACK_ID_KEYS: _track_id(t, _txt(v))
                if nk in ("tagmender", "tagmenderreason"): t["tm_mark"] = True
                if k in ("\xa9ART", "cprt", "\xa9wrt"): t["credit"] += " " + _txt(v)
            return t
        f = tagio.read_only_mutagen_file(path)
        if f is None:
            return t
        t["secs"] = getattr(f.info, "length", 0.0) or 0.0
        t["audio_md5"] = getattr(f.info, "md5_signature", 0) or 0
        t["rate"] = getattr(f.info, "sample_rate", 0) or 0
        t["bits"] = getattr(f.info, "bits_per_sample", 0) or 0
        t["samples"] = getattr(f.info, "total_samples", 0) or 0
        t["channels"] = getattr(f.info, "channels", 0) or 0
        t["lossless"] = path.suffix.lower() in _LOSSLESS_EXT
        t["codec"] = _CODEC_OF_EXT.get(path.suffix.lower(), "")
        if t["lossless"] and not t["samples"] and t["rate"]:
            t["samples"] = round(t["secs"] * t["rate"])        # WAV/AIFF/WavPack: from the length
        tags = f.tags
        if tags is None:
            return t
        if isinstance(tags, ID3) or tags.__class__.__module__.startswith("mutagen.id3"):
            def fr(fid):
                x = tags.getall(fid)
                cur = [str(s) for s in x[0].text] if x else []
                if fid in ("TRCK", "TPOS") and before:
                    # (the number with its total, "5/11": TagMender wrote the number alone, "5", and
                    # the total as its own field; the total read back is the job's or the one before)
                    num = [c.split("/")[0].strip() for c in cur]
                    field = _ID3_FIELD[fid]
                    total = "totaltracks" if fid == "TRCK" else "totaldiscs"
                    was = _before_tagmender(before, field, num)
                    if was is not None:
                        tot = _before_tagmender(before, total, [c.split("/")[1] for c in cur if "/" in c])
                        tot = tot if tot is not None else [c.split("/")[1] for c in cur if "/" in c]
                        return _txt([f"{was[0]}/{tot[0]}" if was and tot and tot[0] else (was[0] if was else "")])
                    return _txt(cur)
                was = _before_tagmender(before, _ID3_FIELD.get(fid, ""), cur) if before else None
                return _txt(was if was is not None else cur)
            def names(fid):
                x = tags.getall(fid)
                return _names([str(s) for s in x[0].text]) if x else ""
            t["track_artist"] = names("TPE1")
            t.update(title=fr("TIT2"), album=fr("TALB"), artist=names("TPE2") or names("TPE1"),
                     year=_int(fr("TDRC")), num=_int(fr("TRCK")), disc=_int(fr("TPOS")),
                     label=fr("TPUB"), media=fr("TMED"), date=fr("TDRL") or fr("TDRC"),
                     credit=" ".join(fr(x) for x in ("TPE1", "TCOP", "TCOM", "TPE3")))
            for frame in tags.getall("TXXX"):
                nk = re.sub(r"[\s_\-]", "", frame.desc.lower())
                if before and nk in _ID3_TXXX_FIELD:
                    was = _before_tagmender(before, _ID3_TXXX_FIELD[nk], [str(x) for x in frame.text])
                    if was is not None:
                        frame = type("Frame", (), {"desc": frame.desc, "text": was})()
                if _plain_key(nk) in _BARCODE_KEYS + _ASIN_KEYS: _code_tag(t, nk, _txt(frame.text))
                elif nk in ("musicbrainzalbumreleasecountry", "releasecountry"): t["country"] = _txt(frame.text)
                elif nk in _CATNO_KEYS and not t["catno"]: t["catno"] = _txt(frame.text)
                elif nk in _ID_KEYS: _release_id(t, nk, _txt(frame.text))
                elif nk in _TRACK_ID_KEYS: _track_id(t, _txt(frame.text))
                elif nk == "tagmenderreason": _write_failed(t, _txt(frame.text))
                if nk in ("tagmender", "tagmenderreason"): t["tm_mark"] = True
                elif nk == "cdtoc": t["cdtoc"] = _txt(frame.text)
            for frame in tags.getall("UFID"):            # (the recording's ID, as MusicBrainz taggers write it)
                if "musicbrainz" in str(getattr(frame, "owner", "")).lower():
                    _track_id(t, (frame.data or b"").decode("ascii", "ignore"))
            t["tracktotal"] = _total(fr("TRCK"))
            t["num0"] = _numbered_zero(fr("TRCK"))
            t["disc_raw"] = fr("TPOS")                # (VIN-10: a record's side, "A", "B2")
            _source_tags(t, [(fr_.desc, fr_.text) for fr_ in tags.getall("TXXX")])
            return t
        low = {}
        for k, v in tags.items():
            low.setdefault(re.sub(r"[\s_\-]", "", str(k).lower()), v)
        for key in _TRACK_ID_KEYS:
            if key in low:
                _track_id(t, _txt(low[key] if isinstance(low[key], (list, tuple)) else [low[key]]))
        every = {}                    # (FLAC/Ogg list one value per item: every value of a field)
        for k, v in tags.items() if before else ():
            every.setdefault(re.sub(r"[\s_\-]", "", str(k).lower()), []).extend(
                v if isinstance(v, (list, tuple)) else [v])
        for field in before or ():
            for key in (re.sub(r"[\s_\-]", "", field.lower()), _ASF_FIELD.get(field), *_VORBIS_ALIASES.get(field, ())):
                if not key or (key != field and key not in every):
                    continue
                was = _before_tagmender(before, field, [str(x) for x in every.get(key) or ()])
                if was is not None:
                    if was:
                        low[key] = was
                    else:
                        low.pop(key, None)
        t["has_ids"] = any(k in low for k in _ID_KEYS)
        for k in _ID_KEYS:
            if k in low:
                _release_id(t, k, _txt(low[k]))
        g = lambda k: _txt(low.get(k, ""))  # noqa: E731
        n = lambda k: _names(low.get(k, ""))  # noqa: E731
        t["track_artist"] = n("artist")              # (VAR-1: each file's own, beside a "Various" album artist)
        t.update(title=g("title"), album=g("album"), artist=n("albumartist") or n("artist"),
                 year=_int(g("date") or g("year")), num=_int(g("tracknumber")),
                 disc=_int(g("discnumber")), barcode=g("barcode"),
                 catno=next((g(k) for k in _CATNO_KEYS if g(k)), ""),
                 label=g("label") or g("organization") or g("publisher"),
                 country=g("releasecountry"), media=g("media"), date=g("date"),
                 # (CAT-10: a plain COUNTRY tag, "U.S.A.": a vinyl copy's positive clue only)
                 country_plain=g("country"),
                 credit=" ".join(g(k) for k in ("artist", "copyright", "composer", "performer", "conductor")))
        t["tracktotal"] = _int(g("tracktotal") or g("totaltracks")) or _total(g("tracknumber"))
        t["num0"] = _numbered_zero(g("tracknumber"))
        t["disc_raw"] = g("discnumber")               # (VIN-10: a record's side, "A", "B2")
        _source_tags(t, low.items())
        _write_failed(t, g("tagmenderreason"))
        t["tm_mark"] = bool(g("tagmender") or g("tagmenderreason"))     # (REP-1: may be TagMender's)
        t["cdtoc"] = g("cdtoc")
        t["sacd_area"] = g("sacdarea")                 # an SACD rip's area: "Stereo", "Multichannel"
        for k, v in low.items():                     # UPC / EAN / ASIN under their other names
            if k != "barcode" and _plain_key(k) in _BARCODE_KEYS + _ASIN_KEYS:
                _code_tag(t, k, _txt(v))
    except Exception as exc:
        t["_error"] = str(exc)
    return t


def _numbered_zero(number):
    """A track number of 0 written out ("0", "00", "0/12"): the hidden track before track 1
    (HTOA), as Picard numbers a release's pregap track. Not a missing number."""
    return bool(re.fullmatch(r"\s*0+\s*(?:/\s*\d*\s*)?", str(number or "")))


def _total(number):
    """The track count of a "3/12" track number, or 0."""
    m = re.match(r"\s*\d+\s*/\s*(\d+)", str(number or ""))
    return int(m.group(1)) if m else 0


def _write_failed(t, reason):
    """TagMender's own marker on files it could not finish ("write_failed: saved 10 of 12
    files"): the album has 12 tracks, though only some may be in this folder."""
    m = re.search(r"\b(\d+)\s+of\s+(\d+)\b", str(reason or ""))
    if m and "write_failed" in str(reason) and int(m.group(1)) <= int(m.group(2)):
        t["write_failed_total"] = int(m.group(2))


def _natural_key(text):
    """'2 - x' before '10 - x' (plain string order puts 10 and 11 before 2)."""
    return [int(t) if t.isdigit() else t.casefold() for t in re.split(r"(\d+)", str(text))]


# When the same album sits in a folder twice in different formats, keep one copy.
_FORMAT_PREFERENCE = [".flac", ".wav", ".aiff", ".aif", ".ape", ".wv", ".dsf", ".dff",
                      ".m4a", ".mp4", ".mp3", ".ogg", ".oga", ".opus", ".mpc", ".wma"]


# Copies of the same audio differ in length by hundredths of a second (encoder
# padding); different tracks are practically never this close.
_SAME_AUDIO_S = 0.25


def _same_copy(g1, g2, info):
    """Two file groups hold the same recording when they have the same number
    of tracks, the lengths agree track by track (within _SAME_AUDIO_S) AND the titles - or failing that the file names -
    agree. Lengths alone are not enough: two discs of one 60-minute piece each
    can be equally long."""
    if len(g1) != len(g2) or not g1:
        return False
    if _layouts(g1, info) != _layouts(g2, info):
        return False                     # (stereo and multichannel: two versions, not two copies)
    close = sum(1 for a, b in zip(g1, g2)
                if abs(info[a]["secs"] - info[b]["secs"]) <= _SAME_AUDIO_S)
    if close / len(g1) < 0.9:
        return False

    def name(p):
        t = info[p]["title"].strip().casefold()
        return t or re.sub(r"\W+", " ", p.stem).strip().casefold()
    same = sum(1 for a, b in zip(g1, g2) if name(a) == name(b))
    return same / len(g1) >= 0.8


def _layouts(files, info):
    """The channel layouts of these files: their folder's name ("2.0", "Stereo") and their
    audio's channel count or SACD_AREA tag. Two groups whose layouts differ are two versions."""
    out = {mc.layout_of_channels(info[p].get("channels"), info[p].get("sacd_area")) for p in files}
    out |= {mc.version_layout(p.parent.name) for p in files}
    out.discard("")
    return out


def _drop_duplicate_copies(files, info, album_dir):
    """Folders with the same album twice - FLAC + Opus side by side, or the
    same format in two folders ('16-44/' and '24-96/') - count once. Real
    discs (different tracks) are never merged, whatever their format.
    Keeps the preferred format, then the larger (higher-resolution) copy."""
    groups = {}
    for p in files:
        groups.setdefault((p.parent, p.suffix.lower()), []).append(p)
    for k in groups:
        groups[k].sort(key=lambda p: (info[p]["num"] or 9999, _natural_key(p.name)))
    rank = {k: (not any(info[p]["has_ids"] for p in g),   # the copy already tagged
                _FORMAT_PREFERENCE.index(k[1]) if k[1] in _FORMAT_PREFERENCE else 99,
                -sum(p.stat().st_size for p in g)) for k, g in groups.items()}
    keys = sorted(groups, key=lambda k: _natural_key(f"{k[0]}{k[1]}"))
    removed = []
    for i, k1 in enumerate(keys):
        if k1 in removed:
            continue
        for k2 in keys[i + 1:]:
            if k2 in removed or not _same_copy(groups[k1], groups[k2], info):
                continue
            loser = k2 if rank[k1] <= rank[k2] else k1
            removed.append(loser)
            if loser == k1:
                break
    if not removed:
        return files, []
    gone = {p for k in removed for p in groups[k]}
    label = [f"{(Path(os.path.relpath(k[0], album_dir)).as_posix() + '/') if k[0] != Path(album_dir) else ''}"
             f"*{k[1]}" for k in removed]
    return [p for p in files if p not in gone], label


def _track_key(p, i):
    """What identifies a track for duplicate detection: its title tag, or the
    file name without the leading track number ("001.ACAaM" and "01.ACAAM"
    are the same track saved by two versions of a naming script)."""
    t = i["title"].strip()
    if not t:
        t = re.sub(r"^[\d\s._\-]+", "", p.stem)
    # (TRK-10: a featured artist in brackets and accents apart - "Le Détenteur [feat. Youri Raymond]"
    # beside "Le Detenteur", the same length: one track saved twice, Beyond Creation - The Aura)
    t = re.sub(r"\s*[\(\[]\s*(?:feat|ft|featuring)\b\.?[^\)\]]*[\)\]]", "", t, flags=re.I)
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if unicodedata.category(c) != "Mn") or t
    return re.sub(r"\W+", " ", t).strip().casefold()


def _other_disc(a, b, info) -> bool:
    """a and b are on two different discs of a set: both carry a disc tag and the two
    differ, or they sit in two different disc folders ("Disc 1", "Disc 2"). A file without
    a disc tag fits any disc ("01 Song.flac" tagged disc 1 and its MP3 copy untagged)."""
    def num(i):
        try:
            return int(str(i.get("disc") or 0).split("/")[0])
        except ValueError:
            return 0
    da, db = num(info[a]), num(info[b])
    if da and db and da != db:
        return True
    sa, sb = info[a].get("set_disc"), info[b].get("set_disc")
    if sa and sb and sa != sb:
        return True                                   # (two discs of a set shown by their lengths)
    if a.parent == b.parent:
        return False
    if mc.version_layout(a.parent.name) and mc.version_layout(b.parent.name) and \
            _layouts([a], info) != _layouts([b], info):
        return True                                   # ("2.0/" and "5.0/": a version each)
    from engine import is_disc_dir                    # (engine imports this module)
    return is_disc_dir(a.parent) or is_disc_dir(b.parent)


def _other_audio(a, b, info) -> bool:
    """a and b are two FLAC files whose decoded audio has a checksum each, and the two differ:
    two recordings, however alike their titles and lengths (a suite played twice on one CD,
    its "Gnomus" 2:43 both times). A file without one (another format, a FLAC whose encoder
    left it empty) says nothing."""
    ma_, mb_ = info[a].get("audio_md5"), info[b].get("audio_md5")
    return bool(ma_ and mb_ and ma_ != mb_)


# DSC-20: a set's own notes - a text file at its root (.txt, .nfo, .md) - never a rip log, cue
# sheet, DR or auCDtect report, checksum list or spectrogram note beside the audio
_NOTES_EXT = (".txt", ".nfo", ".md")
_NOT_NOTES = re.compile(r"foo_dr|\bdr\b|aucdtect|audiochecker|\blog\b|ripping|\beac\b|\bxld\b|"
                        r"accurip|cuetools|ffp|md5|sfv|sha1|spectr|checksum", re.I)
_LOG_TEXT = re.compile(r"Exact Audio Copy V|X Lossless Decoder version|foo_dr|auCDtect|"
                       r"Dynamic Range Meter|Used drive", re.I)
_DASHES = re.compile(r"[‐-―−﹘﹣－]")

# DSC-20: a folder named only by a disc word and its number ("CD1", "Disc 2", "CD-01", "02"): a
# notes line naming it is any tracklist's header, never the set's own list of its parts
_BARE_DISC = re.compile(r"^(?:(?:cd|disc|disk|dvd|sacd|bd|lp|part|pt|vol|volume|side)\s*[-_.#]?\s*)?"
                        r"(?:\d{1,3}|[ivx]{1,5}|[a-d])$", re.I)


def noted_line(text) -> str:
    """DSC-20: a line of a set's notes, or a folder's name, as the two are compared: case,
    whitespace, dash kinds and trailing punctuation aside."""
    t = unicodedata.normalize("NFKC", str(text or ""))
    t = _DASHES.sub("-", t).casefold()
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"[\s.,;:!?]+$", "", t)


def set_notes(folder) -> list:
    """DSC-20: the notes files at FOLDER's root, each as its lines (noted_line), read tolerantly
    (a cp1252 byte in a UTF-8 file is no reason to ignore it): [[line, ...], ...]."""
    out = []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return out
    for n in names:
        p = Path(folder) / n
        if Path(n).suffix.lower() not in _NOTES_EXT or _NOT_NOTES.search(Path(n).stem) or not p.is_file():
            continue
        try:
            if p.stat().st_size > 2_000_000:
                continue
            raw = p.read_bytes()
        except OSError:
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
        if _LOG_TEXT.search(text[:4000]):
            continue                                     # (a rip log or DR report, whatever its name)
        out.append([noted_line(x) for x in text.splitlines()])
    return out


def noted_set_discs(folder, dirs) -> dict:
    """DSC-20: {audio folder: its disc number} of a set whose own notes list its parts: a folder
    whose name says it is a set (engine.says_box's words or a CD count) with no tracks of its own,
    its audio folders DIRS each at its root or one level deeper beneath a folder holding no audio
    ("Bonus/"), none a version folder, and one notes file at its root naming every audio folder by
    its own name on a line of its own, each once: the discs numbered in the notes' order. {} when
    any of that fails."""
    from engine import says_box, box_cd_count         # (engine imports this module)
    folder, dirs = Path(folder), sorted({Path(d) for d in dirs})
    if len(dirs) < 2 or not (says_box(folder.name) or box_cd_count(folder.name)) or folder in dirs:
        return {}
    for d in dirs:
        if d.parent != folder and not (d.parent.parent == folder and d.parent not in dirs):
            return {}
        if mc.version_layout(d.name):
            return {}
    names = {d: noted_line(d.name) for d in dirs}
    if len(set(names.values())) != len(dirs) or not all(names.values()):
        return {}
    if any(_BARE_DISC.match(n) for n in names.values()):
        return {}                                    # ("CD1", "Disc 2": a tracklist's headers name no part)
    for lines in set_notes(folder):
        at = {}
        for d, n in names.items():
            hits = [i for i, x in enumerate(lines) if x == n]
            if len(hits) != 1:
                break
            at[d] = hits[0]
        else:
            order = sorted(dirs, key=lambda d: at[d])
            return {d: i for i, d in enumerate(order, 1)}
    return {}


def _drop_duplicate_tracks(files, info):
    """The same track twice in one album - same title (or same name apart
    from the number) and the same length (within _SAME_AUDIO_S), in any folder
    of it and in any format - counts once. Two different tracks that merely
    share a title differ in length; the same title on two discs (two disc
    tags, or two disc folders) is another disc's track (a remaster on disc 1,
    its remix on disc 2), never a copy unless the audio itself is the same
    (its checksum, below)."""
    buckets = {}
    for p in files:
        key = _track_key(p, info[p])
        if key:
            buckets.setdefault(key, []).append(p)

    def preference(p):
        # Keep the copy that already carries release IDs (the one Picard
        # saved last), then the preferred format, then the newest file.
        ext = p.suffix.lower()
        st = p.stat()
        return (not info[p]["has_ids"],
                _FORMAT_PREFERENCE.index(ext) if ext in _FORMAT_PREFERENCE else 99,
                -st.st_mtime, -st.st_size, _natural_key(p.name))
    # FLAC files whose decoded audio has the same checksum are the same
    # recording, whatever their names or titles say.
    for p in files:
        md5 = info[p].get("audio_md5")
        if md5:
            buckets.setdefault(f"md5:{md5:x}", []).append(p)
    # (TRK-10: a folder whose track numbers repeat with other titles is a set's discs side by side,
    # no disc tags - its track 1s are each disc's, never another encode of one track)
    by_num = {}
    for p in files:
        if info[p].get("num"):
            by_num.setdefault((p.parent, info[p]["num"]), set()).add(_track_key(p, info[p]))
    flat_set = any(len(keys) > 1 for keys in by_num.values())
    gone = []
    for key, group in buckets.items():
        group = [p for p in group if p not in gone]
        if len(group) < 2:
            continue
        kept = []
        by_title = not str(key).startswith("md5:")
        def close(p, k):
            # (TRK-10: the same title and the same track number - another encode of one track - within
            # 1.5 s; otherwise copies of the same audio, within hundredths)
            d = abs(info[p]["secs"] - info[k]["secs"])
            if d <= _SAME_AUDIO_S:
                return True
            # (another encode: another format or folder, or both on one disc by their disc tags -
            # never two files of one flat folder without disc tags, a two-disc set's track 1s)
            apart = p.suffix.lower() != k.suffix.lower() or p.parent != k.parent or \
                (info[p].get("disc") and info[p].get("disc") == info[k].get("disc")) or not flat_set
            return bool(by_title and apart and info[p].get("num") and
                        info[p].get("num") == info[k].get("num") and d <= 1.5)
        def other_number(p, k):
            # (TRK-10b: two files of one folder numbered apart - "4-Track 01" and "10-Track 01", 0.03 s
            # apart - are two tracks however alike their titles and lengths; only the same audio
            # (its checksum, by_title False) makes them one)
            return p.parent == k.parent and bool(info[p].get("num")) and bool(info[k].get("num")) and \
                info[p]["num"] != info[k]["num"]
        for p in sorted(group, key=preference):
            if any(close(p, k)
                   and not (by_title and (_other_disc(p, k, info) or _other_audio(p, k, info) or other_number(p, k)))
                   for k in kept):
                gone.append(p)
            else:
                kept.append(p)
    if not gone:
        return files, []
    gone_set = set(gone)
    return [p for p in files if p not in gone_set], sorted(p.name for p in gone_set)


BLIND_KEYS = ("barcode", "barcode_from", "asin", "catno", "label", "country", "media", "date", "isrc", "clue_text", "credit",
              "mb_albumid", "discogs_releaseid", "id_tags")


def notes_text(album_dir, limit=20000):
    """Text the ripper or shop left next to the music (.info, .txt, .nfo), in subfolders
    too ("covers/tech.info/tXt.txt"): it often names the performer, the label ("Label:
    Dobles Music / Tidal") and the edition ripped ("Century Media – 8513-2")."""
    out = []
    for dirpath, dirs, names in os.walk(album_dir):
        dirs.sort()
        for n in sorted(names):
            p = Path(dirpath) / n
            try:
                if p.suffix.lower() in (".info", ".txt", ".nfo", ".md") and p.is_file() and p.stat().st_size < limit:
                    out.append(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    return " ".join(out)[:limit]


# A line of the notes that names the edition: "Cat#: QDISS0201CDD", "Catalogue number = X",
# "[b]Исходное издание:[/b] Century Media – 8513-2" (a tracker's "source edition").
_NOTE_CODE_LINE = re.compile(
    r"(?im)^[ \t]*(?:cat(?:alog(?:ue)?)?\.?[ \t]*(?:no\.?|nr\.?|number|num|#)?|catno|"
    r"source(?:[ \t]+(?:edition|release))?|original[ \t]+(?:edition|release)|"
    r"исходное[ \t]+издание|номер[ \t]+по[ \t]+каталогу|каталожный[ \t]+номер)[ \t]*[:=][ \t]*(.+?)[ \t]*$")
_NOTE_BARCODE_LINE = re.compile(r"(?im)^[ \t]*(?:barcode|upc|ean)(?:[ \t]*/[ \t]*(?:upc|ean))?[ \t]*(?:code|#|no\.?)?"
                                r"[ \t]*[:=][ \t]*(\d[\d \t-]{10,18}\d)\b")
_BBCODE = re.compile(r"\[/?[a-z*]+(?:=[^\]]*)?\]", re.I)
_RATE = re.compile(r"^(?:[A-Za-z]+[ -]?)?\d{2}\s*[-/]\s*\d{2,3}(?:[.,]\d)?$")      # "Qobuz 24-96": bits and kHz


# A word of a catalogue number: one with a digit ("8513-2", "QDISS0201CDD"), or a label's
# prefix in capitals ("MASS", "RR"); "Bandcamp", "Japan" or "kbps" end it
_CODE_WORD = re.compile(r"^(?=[^\s]*\d)[\w.\-/]+$|^[A-Z]{1,6}$")
_UNIT = re.compile(r"\d\s*(?:-?bits?|k?hz|kbps|kbit)", re.I)


def _note_code(seg):
    """The catalogue number at the end of one segment of a notes line ("Century Media 8513-2":
    "8513-2"), or "": a year ("CD 2005"), bits and kHz ("16-44", "24bit/96kHz"), a bit rate
    ("Bandcamp 320") or a short plain number is none."""
    words = []
    for w in reversed(seg.split()):
        if not _CODE_WORD.match(w):
            break
        words.insert(0, w)
    while words and not re.search(r"\d", words[0]) and mc._NOT_CATNO_WORD.match(words[0]):
        words.pop(0)                               # "CD 2005", "WEB FLAC 16-44": a format word
    code = " ".join(words)
    digits = re.sub(r"\D", "", code)
    if (not code or len(code) > 24 or len(words) > 4 or len(digits) < 3 or _UNIT.search(code)
            or any(mc._YEAR.match(w) or _RATE.match(w) for w in words)):
        return ""
    if not re.search(r"[A-Za-z]", code) and not re.search(r"\d[-/]\d", code) and len(digits) < 5:
        return ""                                  # "320", "1491": a rate or a count, not a number
    return code


def codes_from_notes(text):
    """Catalogue numbers and barcodes the notes name on a line of their own ("Cat#:",
    "Barcode:", a tracker's "source edition"). Typed by the ripper, like a folder name:
    they count as the folder name's (catalogue number (folder name)), never as a scan's."""
    catnos, barcodes = [], []
    text = _BBCODE.sub("", text or "")
    for m in _NOTE_CODE_LINE.finditer(text):
        for seg in reversed(re.split(r"\s+[–—-]\s+|\s*[,;]\s*|\s+/\s+", m.group(1))):
            code = _note_code(seg.strip(" .\t\"'"))
            if code and code not in catnos:
                catnos.append(code)
                break                              # the edition's number: the rest is its label
    for m in _NOTE_BARCODE_LINE.finditer(text):
        code = re.sub(r"\D", "", m.group(1))
        if mc.valid_barcode(code) and code not in barcodes:
            barcodes.append(code)
    return catnos[:3], barcodes[:2]


# Every document in an album folder may name the release: the ripper's notes and logs,
# the shop's or label's PDF booklet, a Word or HTML page saved with the download.
TEXT_DOC_EXT = {".txt", ".nfo", ".info", ".md", ".log", ".cue", ".m3u", ".m3u8", ".csv", ".json", ".xml",
                ".accurip", ".sfv", ".ffp", ".rtf", ".htm", ".html"}
OFFICE_DOC_EXT = {".docx", ".odt", ".doc", ".pdf"}
DOC_EXT = TEXT_DOC_EXT | OFFICE_DOC_EXT


def album_documents(album_dir, max_bytes=60_000_000):
    """The documents under the album folder (subfolders too), small ones first."""
    found = []
    for dirpath, _d, names in os.walk(album_dir):
        for n in sorted(names):
            p = Path(dirpath) / n
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if p.suffix.lower() in DOC_EXT and 0 < size <= max_bytes:
                found.append((size, str(p).lower(), p))
    return [p for _s, _n, p in sorted(found)]


def _decode(raw):
    """Text in whatever encoding the ripper wrote (EAC logs are UTF-16)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw.count(b"\x00") > len(raw) // 4:
        return raw.decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _xml_text(xml):
    xml = re.sub(r"<(?:w:p|text:p|w:br|text:line-break|w:tab|text:tab)\b[^>]*>", "\n", xml)
    import html as _html
    return _html.unescape(re.sub(r"<[^>]+>", " ", xml))


def pdf_text(path, ocr=True, max_pages=40):
    """A PDF's text; pages that are only pictures (a scanned booklet) are rendered and
    read like any other scan, barcode digits and spines included."""
    import subprocess
    import tempfile
    text = ""
    if shutil.which("pdftotext"):
        try:
            text = subprocess.run(["pdftotext", "-layout", "-l", str(max_pages), str(path), "-"],
                                  capture_output=True, text=True, timeout=120).stdout
        except Exception:
            text = ""
    else:
        try:
            import pypdf
            text = "\n".join((pg.extract_text() or "") for pg in pypdf.PdfReader(str(path)).pages[:max_pages])
        except Exception:
            text = ""
    pages = text.count("\f") + 1
    if not ocr or len(re.sub(r"\s", "", text)) >= 80 * pages or not shutil.which("pdftoppm"):
        return text
    with tempfile.TemporaryDirectory() as tmp:
        try:
            subprocess.run(["pdftoppm", "-r", "300", "-gray", "-png", "-l", str(max_pages), str(path),
                            str(Path(tmp) / "page")], capture_output=True, timeout=600)
        except Exception:
            return text
        imgs = sorted(str(x) for x in Path(tmp).glob("page*.png"))
        if imgs:
            text += "\n" + ocr_text(imgs) + "\n" + ocr_spines(imgs) + "\n" + ocr_barcode_digits(imgs, 40)
    return text


def document_text(path, ocr=True):
    """The text of one document, whatever its kind."""
    import zipfile
    ext = Path(path).suffix.lower()
    try:
        if ext == ".pdf":
            return pdf_text(path, ocr=ocr)
        if ext in (".docx", ".odt"):
            with zipfile.ZipFile(path) as z:
                part = "word/document.xml" if ext == ".docx" else "content.xml"
                return _xml_text(z.read(part).decode("utf-8", errors="replace"))
        raw = Path(path).read_bytes()[:2_000_000]
        if ext == ".doc":
            import subprocess
            for tool in ("antiword", "catdoc"):
                if shutil.which(tool):
                    return subprocess.run([tool, str(path)], capture_output=True, text=True, timeout=60).stdout
            return " ".join(re.findall(r"[\x20-\x7e]{4,}", raw.decode("latin-1")))
        text = _decode(raw)
        if ext in (".log", ".cue", ".accurip", ".sfv", ".ffp", ".m3u", ".m3u8"):
            # rip logs and cue sheets: only the lines naming the release (a cue's CATALOG
            # is the barcode); drive models and checksums would be searched as codes
            return "\n".join(l for l in text.splitlines()
                              if re.search(r"catalog|barcode|upc|ean|label|^\s*(?:REM\s+)?(?:PERFORMER|TITLE)\b",
                                           l, re.I) and not re.search(r"\.(?:wav|flac|ape|mp3)\b", l, re.I))
        if ext in (".htm", ".html", ".xml"):
            text = _xml_text(re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text))
        elif ext == ".rtf":
            text = re.sub(r"\\'[0-9a-f]{2}|\\[a-z]+-?\d* ?|[{}]", " ", text)
        return text
    except Exception:
        return ""


_URL = re.compile(r"(?:https?://|www\.)\S+|\[/?(?:img|url|hide|spoiler|code|b|i|br|hr)[^\]]*\]", re.I)


def documents_text(album_dir, ocr=True, db=None):
    """Every document in the folder as one text (cached while the files are unchanged)."""
    import hashlib
    docs = album_documents(album_dir)
    if not docs:
        return ""
    key = hashlib.md5(("docs-2|" + "|".join(f"{p}:{p.stat().st_size}:{int(p.stat().st_mtime)}"
                                            for p in docs) + f"|{ocr}").encode()).hexdigest()
    # links and forum markup out: an image host's hash would be read as a barcode
    return _cached(db, "docs", key, lambda: "\n".join(
        f"({p.name})\n{_URL.sub(' ', document_text(p, ocr=ocr))}" for p in docs))


DISC_DIR = re.compile(r"^(?:cd|disc|disk|dvd|side)\s*[-_.]?\s*\d+\b|^\d{1,2}$", re.I)



# DSC-9: a set's volume folder ("Volume 1", "Vol. II", "Volume Two", "Volume 2 - 1978-1985"); its number
_VOLUME_DIR = re.compile(r"^vol(?:ume)?\.?\s*[-_.]?\s*(?P<n>\d{1,2}|[ivx]{1,4}|one|two|three|four|five|six|"
                         r"seven|eight|nine|ten)(?![\w])(?:\s*[-–:.,]\s+.*|\s*[\(\[].*)?$", re.I)
_NUMBER_WORDS = {w: i + 1 for i, w in enumerate(("one", "two", "three", "four", "five", "six", "seven",
                                                 "eight", "nine", "ten"))}
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
# a folder's name naming the volumes it holds: "Volume I & II", "Vol. 1-2", "1 + 2" ...
_VOLUME_RANGE = re.compile(r"(?<![\w.])(?P<a>1|i|one)\s*(?:&|\+|-|–|/|and|to)\s*(?:vol(?:ume)?s?\.?\s*)?"
                           r"(?P<b>\d{1,2}|[ivx]{1,4}|two|three|four|five|six|seven|eight|nine|ten)(?![\w])", re.I)
# ... or their count: "(2 Hybrid SACD MFSL 2017)", "2CD", "2-CD", "2 Discs", "3xLP"
_VOLUME_DISCS = re.compile(r"(?<![\w.\-])(?P<n>\d{1,2})\s*[x×-]?\s*(?:[a-z][\w\-]*\s+){0,2}?"
                           r"(?:cds?|discs?|disks?|sacds?|lps?)(?![a-z0-9])", re.I)


def _volume_word(text) -> int:
    t = str(text or "").casefold()
    if t.isdigit():
        return int(t)
    return _NUMBER_WORDS.get(t) or _ROMAN.get(t) or 0


def volume_number(d) -> int:
    """DSC-9: the number of a volume folder ("Volume 2" -> 2, "Vol. II" -> 2), else 0."""
    m = _VOLUME_DIR.match(Path(d).name)
    return _volume_word(m["n"]) if m else 0


def named_volume_count(name) -> int:
    """DSC-9: how many volumes a folder's name says it holds - every range ("Volume I & II", "Vol 1-3")
    and disc count ("2 Hybrid SACD", "2CD") in it saying the same k, at least two; else 0 ("Hits 1 & 2
    (3CD)" says two things)."""
    name = str(name or "")
    said = {_volume_word(m["b"]) for m in _VOLUME_RANGE.finditer(name) if _volume_word(m["a"]) == 1}
    said |= {int(m["n"]) for m in _VOLUME_DISCS.finditer(name)}
    return said.pop() if len(said) == 1 and min(said) >= 2 else 0


def names_volumes(name, k) -> bool:
    """DSC-9: a folder's name says it holds volumes 1 to k (named_volume_count)."""
    return named_volume_count(name) == k >= 2


def volume_discs(album_dir, folders) -> dict:
    """DSC-9: {volume folder: its disc} when the album's folders are all volume folders of
    album_dir numbered 1 to k and album_dir's name says it holds k volumes; else {}."""
    album_dir = Path(album_dir)
    nums = {d: volume_number(d) for d in folders}
    if len(nums) < 2 or any(d.parent != album_dir for d in nums) or \
            sorted(nums.values()) != list(range(1, len(nums) + 1)) or not names_volumes(album_dir.name, len(nums)):
        return {}
    return nums


def album_dirs(top):
    """The album folders under an artist folder, however deep (Rotting Christ/Albums/
    1993 - Thy Mighty Contract): every folder holding audio, a disc folder ("Disc 02",
    "CD1") counting as its parent's. Hidden, "_" and 2delete folders are skipped."""
    top, audio = Path(top), []
    for dirpath, dirs, names in os.walk(top):
        dirs[:] = sorted(d for d in dirs if not d.startswith((".", "_")) and d != "2delete")
        d = Path(dirpath)
        if d != top and any(Path(n).suffix.lower() in AUDIO_EXT and not n.startswith(".") for n in names):
            audio.append(d)
    owners = _owners(top, audio, DISC_DIR)
    merged = {deluxe_sibling(d) for d in owners} - {None}
    return [d for d in owners if d not in merged]       # read with the album it completes


# "2019 - The Heretics (Deluxe Edition)" beside "2019 - The Heretics": the deluxe tracks
# saved apart from the rest of the album
_DELUXE_DIR = r"\s*[\(\[]\s*deluxe(?:\s+edition)?\s*[\)\]]\s*$"


def _audio_files(d):
    try:
        return sorted(p for p in Path(d).iterdir()
                      if p.is_file() and p.suffix.lower() in AUDIO_EXT and not p.name.startswith("."))
    except OSError:
        return []


@functools.lru_cache(maxsize=8192)
def _deluxe_pattern(album_name):
    # (one pattern per album name: a folder of thousands asks each deluxe folder of every other -
    # re's own cache of 512 was spent, each pattern compiled again)
    return re.compile(re.escape(album_name) + _DELUXE_DIR, re.I)


def deluxe_named(album_name, name) -> bool:
    """NAME is "<album_name> (Deluxe Edition)" or "[Deluxe]": the name deluxe_sibling looks for
    (engine._splits asks the same, so the two never disagree)."""
    return _deluxe_pattern(album_name).fullmatch(name) is not None


_DELUXE_NAMES = {}
_DELUXE_NAMES_LOCK = threading.Lock()


def _deluxe_names(parent) -> list:
    """The names in folder PARENT holding "deluxe", sorted: listed once while the folder is
    unchanged (its modification time), not once for each album in it (SPD-5: 5000 albums side by
    side were 5000 listings of 5000 names over a network share)."""
    key = str(parent)
    stamp = os.stat(parent).st_mtime_ns
    with _DELUXE_NAMES_LOCK:
        got = _DELUXE_NAMES.get(key)
    if got is not None and got[0] == stamp:
        return got[1]
    names = sorted(n for n in os.listdir(parent) if "deluxe" in n.casefold())
    with _DELUXE_NAMES_LOCK:
        if len(_DELUXE_NAMES) > 4096:
            _DELUXE_NAMES.clear()
        _DELUXE_NAMES[key] = (stamp, names)
    return names


def deluxe_sibling(album_dir):
    """The sibling folder holding the rest of this album, or None: "<this folder's name>
    (Deluxe Edition)", whose files have the same album artist and the same track total
    (the tags' TRACKTOTAL or TagMender's "write_failed: ... 10 of 12" marker) as these,
    the two folders together holding exactly that many tracks, none twice (Rotting Christ -
    The Heretics: tracks 1-10 here, 11 and 12 in the deluxe folder)."""
    album_dir = Path(album_dir)
    try:
        # (the name first: a stat for each sibling is slow in a large folder, once per album there;
        # the folder's deluxe names read once while it is unchanged - SPD-5)
        sib = next((d for d in (album_dir.parent / n for n in _deluxe_names(album_dir.parent)
                                if deluxe_named(album_dir.name, n))
                    if d != album_dir and d.is_dir()), None)
    except OSError:
        return None
    if sib is None:
        return None
    mine, theirs = _audio_files(album_dir), _audio_files(sib)
    if not mine or not theirs:
        return None
    tags = [read_file(p) for p in mine + theirs]
    artists = {mc.fold(t["artist"]) for t in tags}
    totals = {t["tracktotal"] or t["write_failed_total"] for t in tags}
    nums = [t["num"] for t in tags]
    if (len(artists) != 1 or "" in artists or len(totals) != 1 or totals == {0}
            or len(tags) != next(iter(totals)) or 0 in nums or len(set(nums)) != len(nums)
            or any(t["disc"] > 1 for t in tags)):
        return None
    return sib


def vinyl_marks(album_dir, audio_names, sides_count=True):
    """Why the folder looks ripped from vinyl whatever its name says ("[WEB]"), or "": side
    letters on two sides or more in the audio files' names ("A1 Title", "... side B") or the cue
    sheet's (FILE "... side A).wv", TITLE "B1. Eternal Return"), pictures of each side
    ("SUNN200, side A.png": needle-drop screenshots) or a picture named after a needle drop
    (Sunn O))) & Ulver - Terrestrials [WEB]: a 32/192 rip of the LP). sides_count=False: only
    the needle-drop picture, as a tape has sides A and B too."""
    def sides(names, pattern):
        return {m.group(1).upper() for n in names for m in [re.search(pattern, n, re.I)] if m}
    side_word = r"(?<![a-z])side[ _-]*([a-h])(?![a-z0-9])"
    stems = [Path(n).stem for n in audio_names]
    if sides_count and len(sides(stems, r"^([a-h])\d{1,2}(?=[ ._)-])") | sides(stems, side_word)) >= 2:
        return "the audio files are named by vinyl side"
    cue_names, images = [], []
    for dirpath, _d, names in os.walk(album_dir):
        for n in names:
            p = Path(dirpath) / n
            if p.suffix.lower() == ".cue":
                try:
                    cue_names += re.findall(r'(?im)^\s*(?:FILE|TITLE)\s+"([^"]+)"', _read_log(p))
                except OSError:
                    pass
            elif p.suffix.lower() in IMAGE_EXT:
                images.append(p.stem)
    if sides_count and len(sides(cue_names, r"^([a-h])\d{1,2}[.)]?\s") | sides(cue_names, side_word)) >= 2:
        return "the cue sheet numbers the tracks by vinyl side"
    if sides_count and len(sides(images, side_word)) >= 2:
        return "the folder has pictures of each vinyl side"
    if any(re.search(r"needle[ _-]?drop", n, re.I) for n in images):
        return "the folder has a needle-drop picture"
    return ""


def enhanced_marks(album_dir, logs=()):
    """Why the disc ripped was an Enhanced CD (CD-Extra), or "": a CUETools/AccurateRip report
    of its data track, the data folder copied off it ("Data/CDPLUS"), or a rip log whose TOC
    has the data track (Pestilence - Mind Reflections: Metal Mind's 2006 Enhanced CD)."""
    if any(log.get("data_track") for log in logs):
        return "the rip log lists the disc's data track"
    for dirpath, dirs, names in os.walk(album_dir):
        if any(d.casefold() == "cdplus" for d in dirs):
            return "the folder holds the disc's CDPLUS data folder"
        for n in names:
            if n.lower().endswith(".accurip"):
                try:
                    if re.search(r"CD-Extra data track", _read_log(Path(dirpath) / n), re.I):
                        return "the AccurateRip report names the disc's CD-Extra data track"
                except OSError:
                    pass
    return ""


# The original names a checker logged (audiochecker, auCDtect): "Artist - Album - 01 Title.flac"
# is how Bandcamp names its downloads (Hypno5e - Des Deux L'Une Est L'Autre)
_BANDCAMP_NAME = re.compile(r"^\s*(.+?) - (.+?) - \d{2} (?![-.\s]).+\.(?:flac|wav|aiff?|mp3|m4a|alac)\s*$", re.I)


def bandcamp_names(album_dir, artist, n_tracks):
    """True when a checker's log under the folder names most tracks as Bandcamp does, under
    this album's artist."""
    found = 0
    for p in Path(album_dir).rglob("*.log"):
        if not re.search(r"audiochecker|aucdtect", p.name, re.I):
            continue
        try:
            text = _read_log(p)
        except OSError:
            continue
        names = [seg for line in text.splitlines() for seg in re.split(r"-=-|[\\/]|\t", line)]
        found = max(found, sum(1 for seg in names for m in [_BANDCAMP_NAME.match(seg)]
                               if m and mc.fold(m.group(1)) == mc.fold(artist)))
    return found >= 2 and found * 2 >= n_tracks


def _owners(top, audio, disc_re):
    """Each audio folder's album folder: a disc folder belongs to its parent, and so does any
    folder inside a folder that holds audio itself (Rotting Christ - A Dead Poem: its bonus
    disc "1997 - Darkness We Feel (free bonus CD)" sits inside the album's folder)."""
    have = set(audio) | {d.parent for d in audio if disc_re.match(d.name) and d.parent != top}
    owners = []
    for d in audio:
        owner = d.parent if disc_re.match(d.name) and d.parent != top else d
        up = owner.parent
        while up != top and top in up.parents:
            if up in have:
                owner = up
            up = up.parent
        if owner not in owners:
            owners.append(owner)
    return sorted(owners)


_ALBUM_DISC = re.compile(r"^(.*?)[\s\-\u2013\u2014:,_]*[(\[]?\s*(?:cd|disc|disk)\s*[-_.#]?\s*(\d{1,2})"
                         r"(?:\s*(?:of|/)\s*\d{1,2})?\s*[)\]]?\s*$", re.I)


def album_tag_discs(infos) -> tuple:
    """({path: disc}, title) when the files without a disc tag name their disc in their album
    tags ("The Principle Of Doubt (Compilation) CD 1" and "... CD 2"): every one of them does,
    all name the same album, and at least two discs. Else ({}, "")."""
    untagged = [(p, i) for p, i in infos if not i.get("disc")]
    if len(untagged) < 2:
        return {}, ""
    found, bases = {}, set()
    for p, i in untagged:
        m = _ALBUM_DISC.match(i.get("album") or "")
        if not m or not m.group(1).strip() or not int(m.group(2)):
            return {}, ""
        found[p] = int(m.group(2))
        bases.add(m.group(1).strip())
    if len({b.casefold() for b in bases}) != 1 or len(set(found.values())) < 2:
        return {}, ""
    return found, min(bases)


_CREDIT_SPLIT = re.compile(r"\s*(?:,|;|/|&|\band\b|\bfeat\.?|\bwith\b)\s*", re.I)


def set_artist(infos, folder="") -> str:
    """DSC-2d: the artist a set whose discs credit different album artists is compared and searched
    by - the one name every disc's album artist credits ("Francesco Tristano, Frederic Chopin, ...;
    Alice Sara Ott" and "Johann Sebastian Bach, John Field, ...; Alice Sara Ott" -> "Alice Sara
    Ott"), as written - only the name the album's FOLDER is named after ("Alice Sara Ott - Echoes of
    Life - 2023"), so a composer on every disc ("Chilly Gonzales") is none. "" when the files credit
    one album artist, or the folder's artist is not credited by every disc."""
    credits = {str(i.get("artist") or "") for _p, i in infos} - {""}
    if len({c.casefold() for c in credits}) < 2 or len({i["disc_eff"] for _p, i in infos}) < 2:
        return ""
    shared, spelled = None, {}
    for c in credits:
        names = {}
        for x in _CREDIT_SPLIT.split(re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", c)):
            if x.strip():
                names.setdefault(mc.fold(x), x.strip())
        spelled.update(names)
        shared = set(names) if shared is None else shared & set(names)
    shared = {n for n in shared or () if n}
    # (only a set its folder names after that performer: "Alice Sara Ott - Echoes of Life - 2023";
    # never an ordinary album whose discs credit "Bob Marley & The Wailers" and "Bob Marley")
    head = mc.fold(str(folder or "").partition(" - ")[0]) if " - " in str(folder or "") else ""
    shared = {head} & shared
    return spelled[next(iter(shared))] if len(shared) == 1 else ""


def _set_title(infos, folder_title) -> str:
    """DSC-2: the title a set is searched by when its disc folders each carry an album title of
    their own ("Holy Diver [2022 Barresi RMX]", "Holy Diver Live In Fresno CA 1983", ...): the
    words they all begin with ("Holy Diver"), else the folder's title. "" when the files are
    no such set (one folder, or one album title)."""
    by_dir = {}
    for p, i in infos:
        if i.get("album"):
            by_dir.setdefault(p.parent, set()).add(i["album"])
    if len(by_dir) < 2 or any(len(v) != 1 for v in by_dir.values()):
        return ""
    titles = [next(iter(v)) for v in by_dir.values()]
    if len({t.casefold() for t in titles}) < 2:
        return ""
    words = [re.findall(r"[^\s\[\]\(\)\{\}:,\-–]+", t) for t in titles]
    common = []
    for ws in zip(*words):
        if len({w.casefold() for w in ws}) != 1:
            break
        common.append(ws[0])
    shared = " ".join(common)
    if len(shared) >= 4:
        return shared                                     # (never "The" alone)
    # DSC-10: the folder's title without the artist and year before it and the brackets after it
    # ("Band - 1994 - A Voyage [FLAC]" -> "A Voyage"), as the set's release is titled
    # (only "Artist - ...": "Queen II", "Chicago 17", "Led Zeppelin IV (Deluxe)" are titles whole)
    t = str(folder_title or "")
    for a in sorted({str(i.get("albumartist") or i.get("artist") or "") for _p, i in infos} - {""}, key=len,
                    reverse=True):
        m = re.match(re.escape(a) + r"\s+[-–]\s+(.+)$", t, re.I)
        if m:
            t = m.group(1)
            break
    else:
        return folder_title
    t = re.sub(r"^\s*(?:19|20)\d\d\s*[-–]\s*", "", t)
    while True:
        cut = re.sub(r"\s*[\[\(\{][^\]\)\}]*[\]\)\}]\s*$", "", t)
        if cut == t:
            break
        t = cut
    t = t.strip()
    return t if len(t) >= 4 and not re.fullmatch(r"[\dIVXLC\s.#-]+", t) else folder_title


_DISC_HEAD = re.compile(r"[\(\[]?\s*(?:cd|disc|disk|dvd|lp|side|vol(?:ume)?|part|pt)\.?\s*[-_.#]?\s*"
                        r"(?:\d{1,3}|[ivx]{1,4}|[a-d])?\s*[\)\]]?", re.I)


# (a compilation's folder: "VA - Now 50" names no artist)
def _lead_track_artist(album_artist, track_artists) -> str:
    """VAR-3: the track artist two thirds of the files (two at least) credit, when it is another
    artist than the album artist - the performers of a composer's album ("Moondog", MusicBrainz's
    "Moondog; Ghost Train Orchestra, Kronos Quartet", its tracks by "Ghost Train Orchestra"):
    the release may credit them ("Ghost Train Orchestra And Kronos Quartet", Discogs). "" else."""
    names = [str(t or "").strip() for t in track_artists]
    named = [t for t in names if t]
    if len(named) < 2 or not album_artist:
        return ""
    lead, n = Counter(named).most_common(1)[0]
    # (the album artist's own name, or it with a guest - "Moondog feat. X" - is no other artist;
    # one of a joint credit's names - "Moondog; Ghost Train Orchestra, Kronos Quartet" - is)
    if n * 3 < len(names) * 2 or mc.fold(album_artist) in mc.fold(lead):
        return ""
    return lead


def _others_credited(album_artist, track_artists) -> bool:
    """VAR-2: the files' tracks are other artists' than the album artist - at least three of them,
    on two thirds of the files or more, none naming the album artist ("Motörhead feat. X" is the
    album artist's track): a compilation or tribute whose album artist is the artist it honours."""
    who = mc.fold(album_artist)
    if not who or len(track_artists) < 3:
        return False
    others = [a for a in track_artists if a and who not in mc.fold(a)]
    return len(set(map(mc.fold, others))) >= 3 and len(others) * 3 >= len(track_artists) * 2


_VARIOUS_HEAD = re.compile(r"v\.?\s*a\.?|various(?:\s+artists?)?", re.I)


def spaced_name(name) -> str:
    """FLD-3: a folder name written with underscores for spaces ("Band_Q_-_Red_Shoes_(Disc_1)")
    read as spaced ("Band Q - Red Shoes (Disc 1)"); a name with spaces keeps its underscores,
    only its "_-_" separators read as " - ". For reading the name only: the folder's own name and
    the files' tags are never changed."""
    s = str(name or "")
    if "_" not in s:
        return s
    if " " in s:
        return s.replace("_-_", " - ")
    if not re.search(r"[^\W\d_]", s):
        return s
    return re.sub(r"\s+", " ", s.replace("_", " ")).strip()


def folder_reading(album_folder):
    """FLD-2: a folder name read as "Artist - Album": (head, rest, year), else None.
    The leading year ("1997 - ...") is skipped, as read_album does, and a year between the two
    ("Artist - 1997 - Album") is the year; one after the album ("Album - 2010", "Album (2010)") is
    taken out of the rest, never made the year. Only " - " (or " – ") splits: "Jay-Z" is one
    name. Never a head that is a year, a disc word ("CD1 - ...", "Vol. 2 - ..."), a catalogue
    number, numbers alone or Various Artists ("VA - ..."); never an empty rest."""
    name = spaced_name(album_folder).strip()                    # (FLD-3)
    lead = re.match(r"\s*(\d{4})\s*[-–]\s*(.*)", name)
    year = int(lead.group(1)) if lead else 0
    name = lead.group(2) if lead else name
    parts = re.split(r"\s+[-–]\s+", name, maxsplit=1)
    if len(parts) != 2:
        return None
    head, rest = parts[0].strip(), parts[1].strip()
    mid = re.match(r"(\d{4})\s+[-–]\s+(.+)$", rest)
    if mid:
        year, rest = year or int(mid.group(1)), mid.group(2).strip()
    # a year after the album ("Album - 2010", "Album (2010)") is taken out of the title searched,
    # never made the album's year: it is as often a reissue's ("(2009)" of a 1997 album), and a
    # year that disagrees would lower a sure pick (YR-1). A range keeps its two years ("The Early
    # Years 1965 - 1972": no year cut off).
    tail = re.match(r"(.+?)\s*(?:\s[-–]\s+(\d{4})|[\(\[](\d{4})[\)\]])\s*$", rest)
    if tail and mc.fold(tail.group(1)) and not (tail.group(2) and re.search(r"\b\d{4}$", tail.group(1))):
        rest = tail.group(1).strip()
    if not mc.fold(head) or not mc.fold(rest):
        return None
    if re.fullmatch(r"[\d\W_]+", head) or _DISC_HEAD.fullmatch(head) or _VARIOUS_HEAD.fullmatch(head):
        return None
    if mc.catno_hints(head) or mc.catno_hints(f"[{head}]"):
        return None
    return head, rest, year


def with_reading(album, reading):
    """FLD-2: ALBUM read under its folder name's reading (read_album's "folder_reading"): its
    artist and title, and its year when the files and folder gave none. The same ALBUM when
    READING is empty."""
    if not reading:
        return album
    out = dict(album, artist=reading["artist"], title=reading["title"], read_from_folder=reading["folder"],
               artist_unknown=False)
    if not out.get("year") and reading.get("year"):
        out["year"] = reading["year"]
    return out


# ARU-1: the names of generic containers, never an artist's ("Downloads", "New folder (2)")
_GENERIC_CONTAINER = re.compile(
    r"(?i)\s*(?:my\s+)?(?:new\s+folder|untitled\s+folder|folder|downloads?|music|musik|musique|stuff|misc|"
    r"incoming|unsorted|temp|tmp|desktop|audio|media|mp3s?|flac|albums?|songs|torrents?|rips?)"
    r"(?:\s*\(\d+\)|\s+\d+)?\s*")


def generic_container(name) -> bool:
    """ARU-1: NAME is a generic container's ("Downloads", "New folder (2)", "Stuff"), not an
    artist's: an album of no artist tag in it has no artist known."""
    return bool(_GENERIC_CONTAINER.fullmatch(str(name or "")))


def best_split(parts, artist="", title="") -> int:
    """FLD-4: where a folder name of three " - " parts or more ("A - B - C - Album") splits into its
    artist and album: k, the artist parts[:k] and the album parts[k:]. The split whose album part
    agrees best with the files' album TITLE (0.85 at least, better than the first split's), else
    whose artist part agrees best with their ARTIST; else the first " - " (k = 1), as before."""
    if len(parts) < 3 or not (title or artist):
        return 1
    ks = range(1, len(parts))
    for sim, want, side in ((mc.title_sim, title, lambda k: mc.search_title(" - ".join(parts[k:]))),
                            (mc.artist_sim, artist, lambda k: " - ".join(parts[:k]))):
        if not want:
            continue
        got = {k: sim(side(k), want) for k in ks}
        k = max(ks, key=lambda k: (got[k], -k))
        if got[k] >= 0.85 and got[k] > got[1]:
            return k
        if got[1] >= 0.85:
            return 1
    return 1


def folder_artist_of(album_folder, title) -> str:
    """ARU-1: the artist the album folder's own name gives ("Elena Costa - Red Shoes",
    "Band Q - Red Shoes (2007)" -> its head), "" when it gives none: one part once its years are
    removed ("2007 - Red Shoes"), or a head that is the title ("Red Shoes - Disc 1") or names a
    disc or a generic container. (The split _folder_title_of reads.)"""
    name = re.sub(r"[\(\[\{]\s*(?:19|20)\d\d\s*[\)\]\}]", " ", spaced_name(album_folder))   # (FLD-3)
    parts = [x.strip() for x in re.split(r"\s+[-\u2013]\s+", name) if x.strip()]
    parts = [x for x in parts if not re.fullmatch(r"(?:19|20)\d\d", x)]
    if len(parts) < 2:
        return ""
    head = " - ".join(parts[:best_split(parts, "", title)])           # (FLD-4)
    if (not re.search(r"[^\W\d_]", head) or mc.title_sim(head, title or "") >= 0.85 or generic_container(head)
            or re.fullmatch(r"(?i)(?:cd|disc|disk|dvd|side)\s*\w{0,3}", head)):
        return ""
    return head


_FLAT_CACHE = {}


def flat_layout(album_dir, artist_folder):
    """FLD-2: the folder ALBUM_DIR sits in looks like a flat layout ("Downloads/Artist - Album"):
    at least three of its folders, and most of them, are named "Head - Rest" with a head that is
    not that folder's own name nor holds it ("Miles Davis Quintet - Relaxin'" in "Miles Davis/" is
    the artist's own), and two heads or more differ. One listing per folder, read again when the
    folder changes (its modification time: one stat)."""
    parent = Path(album_dir).parent
    try:
        key = (str(parent), os.stat(parent).st_mtime_ns)
    except OSError:
        return False
    flat = _FLAT_CACHE.get(key)
    if flat is None:
        try:
            names = [e.name for e in os.scandir(parent) if e.is_dir()]
        except OSError:
            names = []
        own = mc.fold(artist_folder)
        heads = [mc.fold(r[0]) for r in map(folder_reading, names) if r]
        heads = [h for h in heads if not own or (h != own and not re.search(rf"\b{re.escape(own)}\b", h))]
        flat = len(heads) >= 3 and 2 * len(heads) > len(names) and len(set(heads)) >= 2
        if len(_FLAT_CACHE) > 256:
            _FLAT_CACHE.clear()
        _FLAT_CACHE[key] = flat
    return flat


def read_album(album_dir, artist_folder, album_folder, exclude=(), blind=False, disc_dirs=None):
    """blind=True (validate.py): the files were tagged already, so their release IDs,
    ISRCs, label, catalogue number, barcode, country, date and year came FROM a release
    and would only confirm it. They are ignored; what is left is what an untagged copy
    has: names, track lengths, the audio, the disc TOC, the scans and the folder name.
    disc_dirs ({folder: disc}): folders already shown to be a release's discs (SET-1, DSC-10:
    by every disc's lengths) - a file in one is never a copy of a file in another ("Track
    04" of two untagged discs, alike in length)."""
    files = []
    exclude = {str(x) for x in exclude}
    album_dir = Path(album_dir)
    sibling = deluxe_sibling(album_dir)        # the deluxe tracks saved in a folder of their own
    for top_dir in (album_dir, sibling) if sibling else (album_dir,):
        for dirpath, _d, names in os.walk(top_dir):
            for n in names:
                p = Path(dirpath) / n
                if p.suffix.lower() in AUDIO_EXT and str(p) not in exclude:
                    files.append(p)
    info = {p: read_file(p) for p in files}
    if disc_dirs:
        for p in files:
            if p.parent in disc_dirs:
                info[p]["set_disc"] = disc_dirs[p.parent]
    title_written, before_by_tagger, before, own_decided = [], {}, {}, ""
    if not blind:
        # REP-1: an album TagMender tagged (and perhaps renamed) before is read as the copy was
        # before it: the pressing details its job wrote (and nobody changed since) as they were,
        # the folder under the name it had. What the job wrote came from the release it chose
        # and says nothing new; read back, it would vote for the other pressings sharing it (a
        # catalogue number on every one, the year of the edition its naming put in the folder
        # name). The release IDs stay as written: TAG-1 keeps that release when nothing tells
        # the pressings apart. Anything new beside the files (scans, a rip log) counts as ever.
        # (only files that may be TagMender's: release IDs or its TAGMENDER marker - the job
        # history is not read for an album never tagged)
        maybe = any(i.get("has_ids") or i.get("tm_mark") for i in info.values())
        first_folder, before, before_by_tagger = tagmender_originals(files) if maybe else ("", {}, {})
        own_decided = tagmender_decided(files) if maybe else ""
        if before:
            # (the media tag as TagMender wrote it stays what names each version folder's disc - a
            # DVD's "Stereo/" and "5.1/" lost their disc word to the naming: it points at the release
            # TagMender chose, never at another pressing)
            written = {p: info[p].get("media") for p in files}
            # (and the album title as the files have it: an outage keeps the version mark it holds,
            # engine._kept_own_version)
            title_written = Counter(i.get("album") for i in info.values() if i.get("album")).most_common(1)
            info = {p: read_file(p, before[str(p)]) if before.get(str(p)) else info[p] for p in files}
            for p in files:
                info[p]["media_written"] = written[p]
            if first_folder and album_folder == album_dir.name and first_folder != album_folder:
                album_folder = first_folder
    names_from_files([(p, info[p]) for p in files])
    # the release IDs the tags' track total was written with (read by _total_miscounted only).
    # Empty when blind: the IDs are the validation's truth, and a waiver that fires only when
    # the pick is the hidden release would turn an agreeing review into an agreeing auto
    # (a blind run reads the total against the databases' own count of the pick's pressing).
    total_releases = (set(), set()) if blind else tag_release_ids(info.values())
    if blind:
        for i in info.values():
            for k in BLIND_KEYS:
                i[k] = ""
            i["year"] = 0                                  # the folder's year is used instead
    files, dropped_formats = _drop_duplicate_copies(files, info, album_dir)
    files, dropped_tracks = _drop_duplicate_tracks(files, info)
    infos = [(p, info[p]) for p in files]

    # Files without a disc tag take their disc from their folder: "CD1/",
    # "CD2/" ... in natural order. Without this, two disc folders that each
    # start at track 1 interleave (1-1, 2-1, 1-2, 2-2 ...).
    # (the deluxe sibling's tracks continue the album's disc, after its own)
    def rel(p):
        return p.relative_to(album_dir).as_posix() if album_dir in p.parents else "\uffff" + p.name
    folders = sorted({p.parent for p in files if album_dir in p.parents},
                     key=lambda d: _natural_key(d.relative_to(album_dir).as_posix()))
    folder_disc = {d: i + 1 for i, d in enumerate(folders)} if len(folders) > 1 else {}
    # DSC-20: a set whose own notes list its parts ("Joy Division - Complete Studio Recordings
    # (MRB-001 v1)": 15 session folders, then "Bonus/<date> - ..."): each folder one disc, in the
    # notes' order, whatever disc tag its files carry (a bonus folder's "1 of 1")
    if len(folders) > 1:
        from engine import noted_set_order            # (engine imports this module)
        noted = noted_set_order(album_dir, [p for p in files if album_dir in p.parents])
    else:
        noted = {}
    if noted:
        folder_disc = noted
        for p, i in infos:
            i["disc"] = 0
    # versions of the album in folders of their own ("2.0/", "5.0/": an SACD's stereo and
    # multichannel areas): each folder its own disc, whatever disc tag the files carry (each
    # version's files say disc 1)
    versions = version_folders(infos, folders)
    kinds = {d: version_kind(v[2], [(p, i) for p, i in infos if p.parent == d]) for d, v in versions.items()}
    if len(versions) > 1 and any(k == ("video", "audio") for k in kinds.values()) and \
            not mc._VIDEO_FOLDER.search(str(album_folder or "")) and sacd_marks(album_dir, album_folder):
        # MED-13 / MED-22c: an SACD rip by its folder's name or its SACD ripper's log, its areas
        # converted to 24/96 PCM (Kodo - One Earth Tour Special, sacd_log.txt, "Stereo/" and
        # "Multichannel/"): the rate alone made them a DVD's; nothing names a video disc (a folder
        # "[SACD + DVD-A]" may hold the DVD's mixes: as before)
        kinds = {d: (("sacd", "sacd mark") if k == ("video", "audio") else k) for d, k in kinds.items()}
    if len(versions) == 1 and next(iter(kinds.values()))[1] == "audio":
        # one layout-named folder alone ("Stereo 24-96/" of a download): a version of a disc only
        # when its name's disc word, an SACD_AREA tag, DSD or its media tag says which disc
        versions, kinds = {}, {}
    # Files of one folder without disc tags whose album tags name their disc ("Title CD 1" and
    # "Title CD 2", as EAC writes each disc of a set): that disc. Without it, the two discs'
    # tracks 1, 1, 2, 2 ... interleave and are lined up with the wrong tracks of the release.
    tag_disc, tag_title = ({}, "") if versions else album_tag_discs(infos)
    # DSC-6: folders each tagged as a disc of their own album ("1977 - The Stranger" and "1983 -
    # An Innocent Man" of a twofer, each "disc 1 of 1"): their disc tags repeat across folders and
    # say nothing of the set - the folders number its discs
    # (the album's own folders only: a deluxe sibling's tracks continue the album's disc)
    # (and their track numbers overlap - each its own 1, 2, 3...: a "Bonus/" folder numbered on from
    # the album's tracks, both "disc 1", is the album's one disc still)
    per_folder, nums = {}, {}
    for p, i in infos:
        if p.parent in folder_disc:
            per_folder.setdefault(p.parent, set()).add(i["disc"] or 0)
            nums.setdefault(p.parent, set()).add(i["num"])
    overlap = len(nums) > 1 and all(len(a & b) for a in nums.values() for b in nums.values() if a is not b)
    if not versions and overlap and all(len(v) == 1 and 0 not in v for v in per_folder.values()) \
            and len({next(iter(v)) for v in per_folder.values()}) < len(per_folder):
        for p, i in infos:
            if p.parent in folder_disc:
                i["disc"] = 0
    # DSC-9: a set's volume folders ("Volume 1", "Volume II" in "Hits Volume I & II (2CD)"): the
    # volume is the disc, whatever disc tag its files carry (engine.volume_set joined them only where
    # their disc tags agree, or are no one numbering of the set: "1/2" beside an earlier job's "3/4")
    vols = {} if versions or noted else volume_discs(album_dir, folders)
    if vols:
        folder_disc = vols
        for p, i in infos:
            if p.parent in vols:
                i["disc"] = 0
    for p, i in infos:
        i["disc_eff"] = folder_disc.get(p.parent, 1) if versions else \
            i["disc"] or folder_disc.get(p.parent) or tag_disc.get(p, 1)
    # DSC-18: albums ripped from fewer CDs than they are ("Seven Classic Albums [4CD]": 7 album
    # folders, 4 rip logs): each file is the track of the CD its place in the folders' order gives
    split = None if versions or noted else cd_split(album_dir, infos)
    if split:
        for p, i in infos:
            i["disc_eff"], i["num"] = split[p]
            i["disc"] = split[p][0]
    # (or, filed already as discs of their release, by the layout each disc's tags name)
    if versions:
        found = {(folder_disc.get(d, 1) if folder_disc else 1): v for d, v in versions.items()}
        kinds = {(folder_disc.get(d, 1) if folder_disc else 1): k for d, k in kinds.items()}
    else:
        found = version_discs_by_tags(infos)
        kinds = {d: version_kind(v[2], [(p, i) for p, i in infos if i["disc_eff"] == d]) for d, v in found.items()}
    version_discs = {d: v[0] for d, v in found.items()}
    version_labels = {d: v[1] for d, v in found.items()}
    version_kinds = {d: k[0] for d, k in kinds.items()}
    # DSC-8: in a set of several discs, a barcode or catalogue number tagged on some of its discs
    # only is that disc's own album's ("An Innocent Man" tagged with the 1983 CD's CK 38837 beside
    # "The Stranger" untagged, in the 1992 twofer): the set's it is not, so neither agrees nor differs
    # (only when its discs are tagged as different albums: a set ripped with its barcode on disc
    # 1's files alone keeps it)
    # (the discs different albums: their titles, brackets and disc words aside - "Gamma (Disc 1)"
    # and "Gamma (Bonus Disc)" are one - two or more, neither holding the other)
    disc_only_codes = []
    discs_all = {i["disc_eff"] for _p, i in infos}

    def bare_title(t):
        t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", str(t or ""))
        m = _ALBUM_DISC.match(t)
        t = m.group(1) if m else t
        return re.sub(r"[\W_]+", " ", t.casefold()).strip()
    bare = {bare_title(i.get("album")) for _p, i in infos} - {""}
    different = len(bare) > 1 and not any(a != b and (a in b or b in a) for a in bare for b in bare)
    # (nor one set's discs with subtitles of their own: "Gamma: Dawn to Dusk" and "Gamma: Twilight to
    # Starlight" begin alike - an article aside, "The Stranger" and "The Nylon Curtain" do not)
    firsts = {next((w for w in t.split() if w not in ("the", "a", "an", "le", "la", "les", "der", "die", "das",
                                                         "el", "il")), "") for t in bare}
    if len(firsts) == 1 and "" not in firsts:
        different = False
    # (nor a box's own code on the discs titled as the box: "Original Album Classics" on discs 1-2,
    # "Songs in the Attic (Original Album Classics)" on the rest - a title is the set's name when
    # it is the whole of the brackets of two or more other discs, a set number after it aside
    # ("... (Original Album Classics #2)" - "#2", "No. 2", "Vol. 2", never a year), or the title of
    # two or more discs and in another disc's brackets or the set's folder (its year aside): never
    # one disc's word alone, so a twofer of two discs names no set; the code is kept only when every
    # disc carrying it is titled so - "Live" beside "Beta (Live)" with either's barcode stays theirs)
    def _fold(t):
        return re.sub(r"[\W_]+", " ", str(t or "").casefold()).strip()
    bracket_discs = {}
    for _p, i in infos:
        for b in re.findall(r"[\(\[\{]([^\)\]\}]*)[\)\]\}]", str(i.get("album") or "")):
            b = _fold(re.sub(r"\s*(?:#|no\.?|vol\.?|volume)\s*\d+\s*$", "", b, flags=re.I))
            if b:
                bracket_discs.setdefault(b, set()).add(i["disc_eff"])
    title_discs = {}
    for _p, i in infos:
        title_discs.setdefault(bare_title(i.get("album")), set()).add(i["disc_eff"])
    named = spaced_name(album_folder)          # FLD-3: the folder's name as read ("Band_Q_-_Red_Shoes")
    folder_name = _fold(re.sub(r"^\s*\d{4}\s*-\s*", "", named))
    set_names = {t for t in bare
                 if len(bracket_discs.get(t, set()) - title_discs[t]) >= 2
                 or (len(title_discs[t]) >= 2 and (t == folder_name or bracket_discs.get(t, set()) - title_discs[t]))}
    set_discs = {i["disc_eff"] for _p, i in infos if bare_title(i.get("album")) in set_names}
    if len(discs_all) > 1 and different:
        for field in ("barcode", "catno"):
            on = {}
            for _p, i in infos:
                if i.get(field):
                    on.setdefault(mc.norm_code(i[field]), set()).add(i["disc_eff"])
            partial = {code for code, ds in on.items() if ds != discs_all and not (ds <= set_discs)}
            for _p, i in infos:
                if i.get(field) and mc.norm_code(i[field]) in partial:
                    i[field] = ""
            disc_only_codes += sorted(partial)
    # (a file numbered 0, "00 - Hidden.flac": the hidden track before track 1, first on its disc)
    infos.sort(key=lambda x: (x[1]["disc_eff"], x[1]["num"] or (0 if x[1].get("num0") else 9999),
                              _natural_key(rel(x[0]))))

    def top(key):
        c = Counter(i[key] for _p, i in infos if i[key])
        return c.most_common(1)[0][0] if c else ""

    m = re.match(r"\s*(\d{4})\s*-\s*(.*)", named)
    year = top("year") or (int(m.group(1)) if m else 0)
    title = tag_title or _set_title(infos, m.group(2) if m else named) or top("album") or \
        (m.group(2) if m else named)
    # FLD-2: a folder named "Artist - Album" (a flat layout: "Music/Radiohead - OK Computer", or
    # inside its artist's folder). Its head the artist we know already (the folder above, or the
    # files' artist tag): the album is the rest. Its head another name, and the files naming no
    # artist: kept as a second reading, which the lookup tries too (process) - never proof of a
    # release, only a name to search.
    reading = folder_reading(album_folder)
    folder_read = None
    if reading:
        head, rest, r_year = reading
        untitled = not (tag_title or top("album"))
        if mc.fold(head) in {mc.fold(artist_folder), mc.fold(top("artist"))} - {""}:
            if untitled:
                title = rest
                year = year or r_year
        elif not top("artist"):
            folder_read = {"artist": head, "title": rest if untitled else title, "year": r_year or None,
                           "folder": str(album_folder)}
    n_discs =len({i["disc_eff"] for _p, i in infos}) or 1
    # VIN-2 / TAG-2: the folder's own name is your copy's word; a catalogue number in the album
    # tag's brackets only stands in for it where the folder name names none - an album title
    # another tagger (or an earlier name) wrote, "Hemispheres [Vinyl Rip ... 9100 059]", never
    # outvotes the folder's "[Vinyl Rip Fran Solo SRM-1-3743]"
    # (held aside, not dropped: where no candidate carries the folder's own number - a false
    # folder hint, "[Unit 731 101-1]" - the album tag's number counts again, mc.settle_title_numbers)
    own_hints = mc.catno_hints(album_folder)
    own_norm = {mc.norm_code(h) for h in mc.catno_hints(album_folder, variants=True)}
    title_all = mc.catno_hints(title, variants=True)
    held_title = {mc.norm_code(h) for h in title_all} - own_norm if own_hints else set()
    title_hints = [h for h in mc.catno_hints(title) if not own_hints or mc.norm_code(h) in own_norm]
    folder_hints = own_hints + [h for h in title_hints if h not in own_hints]
    folder_match = set(mc.catno_hints(album_folder, variants=True)) | {
        h for h in title_all if not own_hints or mc.norm_code(h) in own_norm}
    # a Japanese set's numbers as a range with "-" ("SICP 10151-4"): the "~" form MusicBrainz
    # and Discogs list it by is the folder's too, and searched as well (never its single numbers:
    # mc.catno_range)
    tilde = [f for h in folder_hints for f in mc.catno_range_forms(h)]
    folder_match |= set(tilde)
    folder_hints += [f for f in tilde if f not in folder_hints]
    # An EAC/XLD log: the copy was ripped from a CD. Only a log whose TOC fits the files
    # counts; one that fits no disc was made of another rip (R10), and its TOC, title and
    # paths say nothing of these files.
    logs, foreign_logs = fitting_logs(infos, rip_logs(album_dir))
    log_toc = {}
    for log in logs:
        if log["toc"] and log["toc"] not in log_toc.values():
            log_toc[len(log_toc) + 1] = log["toc"]
    notes = notes_text(album_dir)
    note_catnos, note_barcodes = codes_from_notes(notes)
    # catalogue numbers the ripper typed: the edition its notes name, the folders its log
    # ripped to, the log's own name. Read as the folder name's (R3). Only a rip log whose TOC
    # fits the files: a checker's log (audiochecker, auCDtect) or one without a TOC may name
    # the downloader's own folders.
    ripped = [log for log in logs if log["toc"]]
    log_codes = [c for log in ripped for c in log["codes"]]
    typed = {mc.norm_code(c) for c in note_catnos + log_codes}
    typed_search = [c for c in note_catnos + log_codes if c not in folder_hints]
    tags_barcodes = {mc.norm_code(i["barcode"]) for _p, i in infos if i["barcode"]}
    # BAR-14: a 12- or 13-digit number in the folder name whose check digit is valid is your copy's
    # barcode, as the ripper names it (Tool - Lateralus [Vinyl Rip 24bit 96khz Zomba 614223116013]),
    # not only a catalogue number: the copy's own code, as the folder's catalogue numbers are
    folder_barcodes = mc.folder_barcodes(album_folder)
    tag_codes, tag_search = _tag_catno_forms(infos)          # CAT-10
    sacd_disc = sacd_disc_catnos(album_dir, album_folder)
    headers = [log["header"] for log in ripped if log.get("header")]
    # DAT-3: the year your files were ripped, from a dated EAC/XLD log that is of these files
    log_year, log_year_from = rip_log_year(album_dir, logs)
    cdtocs = tag_tocs(infos)
    cue_toc = cue_tocs(album_dir, infos)
    tocs = merge_tocs(infos, log_toc, cue_toc, cdtocs)
    # TOC-1: the discs whose TOC fits their files to the sector (a log made of another rip or
    # pressing does not): only their disc ID speaks for the files' own lengths
    tocs_fit = sorted(d for d, t in tocs.items()
                      if toc_fits_audio(t, [i for _p, i in infos if i.get("disc_eff", 1) == d]))
    hint, hint_from = _media_hint(album_dir, album_folder, files, infos, top("artist") or artist_folder,
                                  bool(log_toc), notes,
                                  # (MED-21: a TOC that fits the files, or whole CD sectors, says CD)
                                  bool(tocs_fit) or audio_evidence([i for _p, i in infos])["cd_frames"])
    box_tags = "" if hint else _tags_box_count(infos)
    # The files name a release in their ID tags, and TagMender did not write them: another
    # tagger did (Picard, an older tool, the shop). Their barcode, ISRCs, country, date and
    # label came FROM that release and only confirm it; they never outrank the folder name
    # (match_core: TAGS_BARCODE, classify's "tags name" review). Release IDs TagMender wrote
    # itself (tagmender_wrote: its job history) are not another tagger's: they keep their
    # release in a tie (TAG-1); the pressing details beside them were read above as they were
    # before TagMender's job (REP-1).
    # A MusicBrainz or Discogs release link in the tags (a comment, a URL tag) names a
    # release the same way: whoever tagged the files wrote it.
    id_files, foreign_ids = [], False
    for p, i in infos:
        link_mb, link_dg, _urls = source_links([i])
        mbs = ({i["mb_albumid"]} if i.get("mb_albumid") else set()) | link_mb
        dgs = ({i["discogs_releaseid"]} if i.get("discogs_releaseid") else set()) | link_dg
        if len(mbs) > 1 or len(dgs) > 1:
            foreign_ids = True             # links to another release than its ID tag: not TagMender's
        if mbs or dgs:
            id_files.append((p, min(mbs) if mbs else "", min(dgs) if dgs else ""))
    by_tagger = bool(id_files) and not blind and (foreign_ids or not tagmender_wrote(id_files))
    tag_mb_links, tag_discogs_links, tag_urls = source_links([i for _p, i in infos])
    tag_release_mb, tag_release_discogs = tag_release_ids([i for _p, i in infos])
    tag_artist = set_artist(infos, named) or top("artist")
    # ARU-1: no artist tag, the files' album title, in a generic container: the artist the album
    # folder's name gives is the album's artist, compared ("Music/Elena Costa - Red Shoes") - untagged
    # files' folder name stays FLD-2's reading (capped: the folder name its only witness)
    named_artist = (folder_artist_of(album_folder, title)
                    if not tag_artist and top("album") and generic_container(artist_folder) else "")
    return {
        "tags_by_tagger": by_tagger,
        # TAG-1 / REP-1: what decided the pressing when TagMender's job chose the release your
        # files carry (its evidence line), while those IDs are still TagMender's own
        "own_decided": own_decided if (id_files and not by_tagger) else "",
        # REP-1: the pressing details were read as before TagMender, and then they stood beside
        # another tagger's release IDs: they are that tagger's word still (weak, as the first
        # plan read them), while TagMender's own IDs keep their release in a tie (TAG-1)
        # (file by file: only when every file whose details were read so stood beside another
        # tagger's IDs - one bonus track another tagger tagged does not make the rest his)
        "tag_values_by_tagger": by_tagger or (any(before.values()) and all(
            before_by_tagger.get(k) for k, v in before.items() if v)),
        # REP-1: the album title the files hold now, when it was read as before TagMender ("")
        "title_written": title_written[0][0] if title_written else "",
        "artist": tag_artist or named_artist or artist_folder, "title": title,
        # ARU-1: no artist in the files, and the folder they are taken from a generic container's
        # name ("Downloads", "Stuff"): the artist is unknown, not different - when the files carry
        # their album's title (a title read off the folder name is no second witness: FLD-2's) -
        # and the album folder's own name names none ("Music/Elena Costa - Red Shoes": hers, compared)
        "artist_unknown": bool(not tag_artist and not named_artist and top("album")
                               and generic_container(artist_folder)),
        # QRY-5: the title the folder name gives, when it is not the album tag's (searched too)
        "folder_title": _folder_title_of(album_folder, title, tag_artist or named_artist or artist_folder),
        # VAR-1: the files' own track artists, in order, when the album artist is "Various" - or
        # VAR-2: when they are other artists than the album artist (a tribute or compilation tagged
        # with the artist it honours: "All The Aces - Greek Motörbastards - A Tribute To Motörhead",
        # album artist "Motörhead", its tracks by 1000 Mods, Stone Cold Dead, Kemerov ...)
        "track_artists": (list(dict.fromkeys(i.get("track_artist") for _p, i in infos if i.get("track_artist")))
                          if _VARIOUS_HEAD.fullmatch((top("artist") or "").strip())
                          or _others_credited(top("artist") or "", [i.get("track_artist") or "" for _p, i in infos])
                          else []),
        # VAR-3: the one artist two thirds of the files credit, when it is not the album artist (a
        # composer's album artist, "Moondog", its performers "Ghost Train Orchestra" on every track)
        "lead_track_artist": _lead_track_artist(top("artist") or "",
                                                [i.get("track_artist") or "" for _p, i in infos]),
        "year": year or None, "discs": n_discs,
        "dropped_formats": dropped_formats, "dropped_tracks": dropped_tracks,
        "tracks": [{"disc": i["disc_eff"], "disc_tag": i["disc"] or 0, "num": i["num"], "title": i["title"],
                    "secs": i["secs"], "path": str(_p), "artist": i.get("artist") or "",
                    # TRK-8: the recording and track IDs the file is tagged with (never when blind)
                    "ids": [] if blind else list(i.get("track_ids") or ()),
                    # (MED-22: which layer of a hybrid SACD each disc is, engine._layer_prefer)
                    "audio": {"rate": i.get("rate") or 0, "bits": i.get("bits") or 0,
                              "channels": i.get("channels") or 0, "sacd_area": i.get("sacd_area") or ""}}
                   for _p, i in infos],
        # the tags' barcode, else one the ripper's notes name ("Barcode: 5013929020160")
        "barcodes": tags_barcodes | folder_barcodes,
        "tag_barcodes": set(tags_barcodes),
        "folder_barcodes": sorted(folder_barcodes),                 # BAR-14
        "disc_only_codes": disc_only_codes,                     # (DSC-8: one disc's album's, not the set's)
        # a barcode the ripper's notes name ("Barcode: 5013929020160"): typed, perhaps from another
        # edition's page, so never the tags' barcode; the documents step searches it as read print
        "note_barcodes": sorted({mc.norm_code(b) for b in note_barcodes} - tags_barcodes),
        # the tags a barcode came from when it is not Picard's BARCODE (UPC, EAN, ASIN)
        "barcode_sources": sorted({i["barcode_from"] for _p, i in infos if i["barcode"] and i.get("barcode_from")}),
        "asins": sorted({i["asin"] for _p, i in infos if i.get("asin")}),
        # catalogue numbers from the tags, plus any written in the folder name
        # or album title ("[20bit RM DOMO 71063-2]")
        "catnos": ({mc.norm_code(c) for c in tag_codes}
                   | {mc.norm_code(h) for h in folder_match} | typed | {mc.norm_code(c) for c in sacd_disc}),
        # MED-13: the number an SACD extraction log read off the disc itself: your copy's own
        "catnos_sacd_disc": sorted({mc.norm_code(c) for c in sacd_disc}),
        "catnos_from_folder": {mc.norm_code(h) for h in folder_match} | typed,
        # VIN-2: the album tag's bracket numbers the folder's own number differs from, held aside
        "catnos_title_held": sorted(held_title),
        "catnos_folder_own": sorted(own_norm),
        # VIN-5: a US record's number with its format suffix -> the bare number read with it
        "catnos_suffix_bare": {mc.norm_code(h): mc.norm_code(h.rsplit(" ", 1)[0]) for h in own_hints
                               if re.search(r"\s[A-Z]-\d$", h)},
        # CAT-3: of which one-digit label codes ("RHEADCDX 1"), not in the tags or notes too
        "catnos_cat3": ({mc.norm_code(h) for h in folder_match if mc.cat3_hint(h)} - typed
                        - {mc.norm_code(c) for c in tag_codes}),
        # ... and those from the tags (mc.tagger_catno: another tagger's word only)
        "tag_catnos": {mc.norm_code(c) for c in tag_codes},
        # ... of which the ripper typed in notes or a log (told apart from the folder's in the notes)
        "catnos_typed": typed - {mc.norm_code(h) for h in folder_match},
        "catnos_from_logs": sorted({mc.norm_code(c) for c in log_codes}),
        "catno_search": sorted(set(tag_search) | set(folder_hints)
                               | set(typed_search) | set(sacd_disc)),
        "pressing_year": mc.pressing_year(album_folder) or mc.pressing_year(title) or _log_year(album_dir, logs),
        # CTY-3: "Press 1986", "Re2015": a preference between pressings only (match_core.press_year)
        "press_year": mc.press_year(album_folder),
        "media_hint": hint, "media_hint_from": hint_from,
        # VIN-10: a vinyl rip's sides, by its names, disc numbers, pictures or notes (0: none shown)
        "vinyl_sides": vinyl_sides(album_dir, [p.name for p in files], infos, notes) if hint == "vinyl" else 0,
        # MED-14: a CD count in every disc's album tag - weaker than the folder name and the
        # audio (copy_source, match_core.copy_kind, file_clues): no media hint of its own
        "tags_media": "cd" if box_tags else "", "tags_media_from": box_tags,
        "sacd_hint": sacd_marks(album_dir, album_folder),     # MED-13
        # EDN-2: the labels your copy names as its edition's: the folder name's edition bracket
        # ("(2017 AP ISO)"), an SACD-Ripper log's disc image ("Analogue Productions - Title.iso")
        "edition_year": mc.edition_year(album_folder),
        "copy_labels": list(dict.fromkeys(mc.edition_labels(album_folder) + iso_labels(
            album_dir, album_folder, [title, m.group(2) if m else album_folder]))),
        # the album named in the rip logs' headers ("Jesu / Conqueror (Japanese Bonus Disc)"):
        # searched too when the folder's title finds nothing sure (one disc of a box)
        "log_titles": [h for h in headers if mc.fold(h[1]) != mc.fold(title)],
        "foreign_logs": [Path(log["path"]).name for log in foreign_logs],
        # cue sheets whose tracks fit no disc of the files: their CATALOG is typed, not print
        "foreign_cues": foreign_cues(album_dir, infos),
        "enhanced": enhanced_marks(album_dir, logs),
        "tracktotal": _track_total(infos),
        "folder": album_folder, "artist_folder": artist_folder,
        # FLD-2: the folder name's own "Artist - Album" reading, when the files name no artist
        # and its head is not the folder above (with_reading; None otherwise)
        "folder_reading": folder_read,
        "tag_label": top("label"), "tag_country": top("country"),
        # CAT-10: a plain COUNTRY tag of a vinyl copy (an artist's country as often): told, never weighed
        "tag_country_plain": top("country_plain") if hint == "vinyl" else "",
        # labels to search with the catalogue number: the tags', then the ripper's notes'
        "search_labels": search_labels(top("label"), notes),
        "tag_media": mc.media_kind(top("media")), "tag_date": top("date"),
        "audio": audio_evidence([i for _p, i in infos]),
        # per disc: the rip log's TOC first (the disc itself, its pregaps and the data track
        # of an Enhanced CD), then a cue sheet's, then the one rebuilt from the tracks' lengths
        "tocs": tocs,
        # TAG-3: the discs whose TOC was READ - from a rip log, or a cue sheet carrying more than
        # the files' lengths (an image's track starts, its pregaps) - and fits their files: the
        # disc's real TOC, pregaps and all. A TOC rebuilt from the files' lengths always fits
        # them and may lack the pregaps a rip left out: never evidence against a disc ID
        "tocs_read": tocs_read(tocs, tocs_fit, log_toc, cue_toc, disc_tocs(infos)),
        "tocs_fit": tocs_fit,
        "rip_log_toc": bool(log_toc),
        # DAT-3: a rip log of these files dated this year: no pressing first out later is your copy
        "rip_log_year": log_year, "rip_log_year_from": log_year_from,
        # discs whose hidden track before track 1 (a file numbered 0) a rip log's or CDTOC tag's
        # TOC shows in its first pregap: the disc itself has it (match_core.with_pregap)
        "htoa_toc_discs": htoa_toc_discs(infos, list(log_toc.values()) + list(cdtocs.values())),
        "scans": scan_evidence(album_dir),
        "packaging": packaging_evidence(album_dir),
        "isrcs": [i.get("isrc") for _p, i in infos if i.get("isrc")],
        "store_tracks": sorted({i["store_track"] for _p, i in infos if i.get("store_track")}),
        "credit_text": " ".join(sorted({i.get("credit") or "" for _p, i in infos})) + " " + notes,
        # shop pages the files came from: MusicBrainz's /url lookup ties them to a release
        # (link_releases: "source link")
        "tag_mb_links": tag_mb_links, "tag_discogs_links": tag_discogs_links, "tag_urls": tag_urls,
        # release IDs the files were tagged with, and the release links in their tags (another
        # tagger's word, like the ID tags): fetched and scored, not evidence
        # TAG-3: the release ID tags the files hold, as written ({field: [values]}; empty when
        # blind): what the plan would leave beside the release it writes (engine._one_release)
        "file_release_ids": {f: sorted({i["id_tags"][f] for _p, i in infos if (i.get("id_tags") or {}).get(f)})
                             for f in _ID_FIELDS.values()},
        "tag_release_mb": tag_release_mb | tag_mb_links,
        "tag_release_discogs": tag_release_discogs | tag_discogs_links,
        "total_releases": total_releases,
        # {disc: "stereo" | "multichannel" | "atmos" | "mono"}: the album's discs are versions of
        # one disc in folders named after their channel layout (match_core.version_view)
        "version_discs": version_discs,
        # {disc: "Stereo" | "5.1" | "Quad" | "Atmos" ...}: each version's name (%_version%)
        "version_labels": version_labels,
        # {disc: "sacd" | "video" | "cd" | ""}: the kind of disc each version's folder name or
        # audio says it was ripped from (_audio_kind); "" when nothing says
        "version_kinds": version_kinds,
        # {disc: "name" | "media" | "tags" | "audio"}: what says so (version_kind) - "audio" (the rate,
        # depth and channels alone) never proves which disc a version is (match_core.version_view)
        "version_kind_by": {d: k[1] for d, k in kinds.items()},
        # {disc: release IDs its files' tags name (MusicBrainz, Discogs)}: a media tag counts as the
        # disc's evidence only when they name the release it is scored against (version_view)
        "version_release_ids": {d: sorted({str(x) for _p, i in infos if i["disc_eff"] == d
                                          for x in (i.get("mb_albumid"), i.get("discogs_releaseid")) if x})
                                for d in kinds},
        # {disc: True} for a disc whose audio is no CD's (an SACD_AREA tag, hi-res or DSD audio,
        # more than two channels, a DVD or Blu-ray word in its folder name)
        "version_hires": {d: version_kinds[d] in ("sacd", "video") or
                          all(_not_cd_audio(p, i) for p, i in infos if i["disc_eff"] == d) for d in version_discs},
    }


def version_folders(infos, folders=()):
    """{folder: (layout, label, disc kind)} (match_core.parse_version) when the album's files are
    versions of one disc in folders named after their channel layout ("2.0/" and "5.0/",
    "Stereo 24-96/" and "DTS 5.1/"; or the album folder itself when it is one and holds them
    all): every folder holding its files is one, each a different version, and no file's
    channel count or SACD_AREA tag says otherwise. {} otherwise. folders: the album's
    subfolders holding files (read_album)."""
    dirs = sorted({p.parent for p, _i in infos})
    if not dirs or (len(dirs) > 1 and set(dirs) != set(folders or ())):
        return {}
    out = {}
    for d in dirs:
        got = mc.parse_version(d.name)
        if not got or any(mc.fold(i.get("album") or "") == mc.fold(d.name) for _p, i in infos):
            return {}                    # (an album called "Stereo" in its own folder)
        lay = got[0]
        mine = [i for p, i in infos if p.parent == d]
        if len({i.get("disc") for i in mine if i.get("disc")}) > 1:
            return {}                    # (a whole set in one version's folder: its discs stand)
        heard = {mc.layout_of_channels(i.get("channels"), i.get("sacd_area")) for i in mine}
        heard.discard("")
        if lay == "mono" and not any(i.get("sacd_area") for i in mine):
            heard.discard("stereo")     # (mono as two identical channels)
        if lay == "atmos":
            heard.discard("multichannel")   # (an immersive mix's bed, as ripped)
        if heard and heard != {lay}:
            return {}                    # (the audio is another layout than the folder's name)
        out[d] = got
    if len({mc.fold(v[1]) for v in out.values()}) != len(out):
        return {}
    return out


def version_discs_by_tags(infos):
    """{disc: (layout, label, "")} when every file of each disc names its layout in its
    SACD_AREA tag ("Stereo", "Multichannel") or its media tag ("Hybrid SACD (SACD layer, 2
    channels)", as TagMender wrote it), a different one each: versions of one disc already
    filed as discs of their release ("Disc 02/", "Disc 03/"). {} otherwise; never from the
    channel count alone."""
    by, plain = {}, {}
    for _p, i in infos:
        media = i.get("media_written", i.get("media"))
        lay = mc.layout_of_channels(0, i.get("sacd_area")) or mc.medium_layout(media)
        by.setdefault(i["disc_eff"], set()).add(lay)
        # (stereo read only off a CD's or a format description's media tag, no SACD area)
        plain.setdefault(i["disc_eff"], set()).add(
            lay == "stereo" and not i.get("sacd_area") and mc.medium_type(media) not in ("sacd", "video"))
    if not by or any(len(v) != 1 or "" in v for v in by.values()):
        return {}
    out = {d: next(iter(v)) for d, v in by.items()}
    # MIX-2: one disc whose CD media tag says "Stereo" (Discogs's format "CD, Album, Limited
    # Edition, Stereo", as TagMender wrote it: Spock's Beard - Day For Night) is the album, not
    # a version of a disc; a lone SACD area, an SACD layer or a DVD-Audio mix stays a version
    if len(out) == 1 and all(plain.get(d) == {True} for d in out):
        return {}
    if len(set(out.values())) != len(out):
        return {}
    return {d: (lay, lay.title(), "") for d, lay in out.items()}


def version_kind(name_kind, files):
    """(kind, what says so) of the disc a version's files were ripped from: the disc word in
    its folder's name ("DVD 5.1", "BD Stereo": "name"), else the media tag every file carries
    ("DVD-Video", "Blu-ray", "Hybrid SACD (SACD layer, ...)" as TagMender wrote it: "media"),
    else the audio (_audio_kind: "tags" for an SACD_AREA tag or DSD, "audio" otherwise)."""
    if name_kind:
        return name_kind, "name"
    media = {mc.medium_type(i.get("media_written", i.get("media"))) for _p, i in files}
    if len(media) == 1 and next(iter(media)):
        return media.pop(), "media"
    kind = _audio_kind(files)
    sure = any(i.get("sacd_area") for _p, i in files) or any(Path(p).suffix.lower() in (".dsf", ".dff")
                                                            for p, _i in files)
    return kind, ("tags" if sure else "audio")


def _audio_kind(files):
    """The kind of disc these files' audio says they were ripped from: "sacd" (an SACD_AREA tag,
    DSD, a 44.1 kHz-family rate past a CD's), "video" (a 48 kHz-family rate with more than a
    CD's depth or channels, or past 48 kHz: a DVD or Blu-ray), "cd" (16-bit/44.1 kHz stereo)
    or "" (48 kHz/16-bit stereo, mixed: nothing says)."""
    if not files:
        return ""
    infos = [i for _p, i in files]
    if any(i.get("sacd_area") for i in infos) or any(Path(p).suffix.lower() in (".dsf", ".dff") for p, _i in files):
        return "sacd"
    rates = {int(i.get("rate") or 0) for i in infos}
    if len(rates) != 1 or not next(iter(rates)):
        return ""
    rate = rates.pop()
    deep = any((i.get("bits") or 0) > 16 for i in infos)
    wide = any((i.get("channels") or 0) > 2 for i in infos)
    if rate % 44100 == 0 and rate > 44100:
        return "sacd"
    if rate % 48000 == 0 and (rate > 48000 or deep or wide):
        return "video"
    if rate == 44100 and not deep and not wide:
        return "cd"
    return ""


def _not_cd_audio(p, i):
    """The file's audio is no CD's: an SACD_AREA tag, a DSD file, a sample rate or depth past a
    CD's, or more than two channels."""
    return bool(i.get("sacd_area") or Path(p).suffix.lower() in (".dsf", ".dff")
                or (i.get("rate") or 0) > 48000 or (i.get("bits") or 0) > 16 or (i.get("channels") or 0) > 2)


def _log_year(album_dir, logs):
    """The edition year a ripper typed into the folder a rip log wrote to ("[2006 - reissue]"),
    from a log without a TOC that a CUETools report proves is of these files (a log with a
    TOC that fits is read for codes, not years). None otherwise; the folder name's year
    always comes first."""
    for log in logs:
        if not log["toc"] and log.get("out_parts") and accurip_confirms(album_dir, log):
            for part in log["out_parts"]:
                y = mc.pressing_year(part)
                if y:
                    return y
    return None


# MED-21: a vinyl rip in the ripper's words: "Vinyl Rip", "vinyl 24/96 rip", "ripped from vinyl",
# "needle drop", "VinylRip", "LP rip", and a tracker's "Source: Vinyl" / "Lineage: Vinyl > ..." (vinyl
# and rip at most a few words apart, within one sentence; never "vinyl" alone)
_SEP = r"[^\w.,;:!?()\[\]\n]+"           # (between words, within one clause or bracket)
_VINYL_RIP = re.compile(rf"\b(?:vinyl|LP)(?:{_SEP}\w+){{0,2}}?{_SEP}rip(?:ped)?\b|\bvinyl-?rip\b"
                        rf"|\brip(?:ped)?{_SEP}(?:from|of|off){_SEP}(?:\w+{_SEP}){{0,4}}?(?:vinyl|LP)\b"
                        r"|\bneedle[ _-]?drop|^[ \t]*(?:source|lineage|media|medium)[ \t]*[:=][ \t]*vinyl\b", re.I | re.M)
# (a vinyl rip denied or of another copy: "the 7\" vinyl was not ripped", "not the vinyl rip",
# "other versions: vinyl rip by X", "ripped from the CD")
_NOT_THIS = re.compile(r"\b(?:not|no|never|other|another|also|alternative|unlike)\b(?:\W+\w+){0,3}?\W*$", re.I)
_DENIED_AFTER = re.compile(r"^\W*(?:\w+\W+){0,2}?(?:not\W+(?:ripped|used|included|this|mine)\b|from\W+(?:(?:the|an?|my)\W+)?"
                           r"(?:CD|CDs|WEB|digital|download|stream|streaming|tape|cassette|files?|SACD|DVD|discogs)\b)", re.I)
_DENIED_WITHIN = re.compile(r"\b(?:not|never|no)\b|n't\b", re.I)


def _vinyl_rip_in(text) -> bool:
    for m in _VINYL_RIP.finditer(text or ""):
        line_start = text.rfind("\n", 0, m.start()) + 1
        before = re.split(r"[.,;!?(\[]", text[line_start:m.start()])[-1]
        after = re.split(r"[.;!?)\]\n]", text[m.end():m.end() + 60])[0]
        if not _NOT_THIS.search(before) and not _DENIED_AFTER.search(after) \
                and not _DENIED_WITHIN.search(m.group(0)):
            return True
    return False


def vinyl_rip_said(infos, notes) -> str:
    """MED-21: where the ripper says the files are a vinyl rip, or "": a closing bracket mark
    of every file's album tag, or the rip notes (.txt/.nfo beside the music)."""
    marks = []
    for _p, i in infos:
        m = re.search(r"[\(\[]([^\(\)\[\]]*)[\)\]]\s*$", str(i.get("album") or ""))
        marks.append(bool(m and _vinyl_rip_in(m.group(1))))
    if infos and all(marks):
        return "the album tags say vinyl rip"
    if _vinyl_rip_in(notes or ""):
        return "the rip notes say vinyl rip"
    return ""


# VIN-10: the record player a rip's notes name on a labelled line - its turntable ("TT:",
# "Turntable:"; never "TT: 44:12", a total time), its tonearm ("Tonearm:", "Arm:"), its cartridge
# ("Cartridge:", "Stylus:", "Needle:") and its phono stage ("Phono preamp:", "Phonopreamplifier:",
# "Phono stage:", "RIAA:"). Never "Deck:": a tape deck is one too.
_GEAR_LINE = (("turntable", re.compile(r"(?im)^[ \t*•-]*(?:TT|turntable)[ \t]*[:=][ \t]*(?!\d{1,3}[:.]\d\d\b)\S")),
              ("tonearm", re.compile(r"(?im)^[ \t*•-]*(?:tone[ \t-]?arm|arm)[ \t]*[:=][ \t]*\S")),
              ("cartridge", re.compile(r"(?im)^[ \t*•-]*(?:cartridge|stylus|needle)[ \t]*[:=][ \t]*\S")),
              ("phono stage", re.compile(r"(?im)^[ \t*•-]*(?:phono[ \t-]*(?:pre[ \t-]*)?(?:amp(?:lifier)?|stage|pre)|riaa"
                                         r"(?:[ \t]+(?:pre[ \t-]*)?amp(?:lifier)?|[ \t]+stage)?)[ \t]*[:=][ \t]*\S")))
# VIN-10: a record's sides the notes list on lines of their own ("Side A  EX / NM", "Side C: ...")
_SIDE_LINE = re.compile(r"(?im)^[ \t*•-]*side[ \t]*([A-H])\b(?![\w'’])")
# VIN-10: a tape's words - in the notes, the tags or a picture's name - veto vinyl from own evidence
_TAPE_WORD = re.compile(r"\b(?:cassettes?|tapes?|tape[ \t-]?deck|reel(?:[ \t-]?to[ \t-]?reel)?|dolby|j-?card|nakamichi)\b", re.I)
# (a disc folder of a set: its side pictures are its own record's - "Disc1/side A", "LP 2/side B")
_DISC_DIR = re.compile(r"^(?:cd|disc|disk|lp|record|vinyl)[ _-]*\d{1,2}\b", re.I)


def rip_gear(notes) -> list:
    """VIN-10: which parts of a record player the rip notes name on labelled lines
    ("turntable", "tonearm", "cartridge", "phono stage")."""
    return [what for what, rx in _GEAR_LINE if rx.search(str(notes or ""))]


_SIDE_WORD = r"(?<![a-z])side[ _-]*([a-h])(?![a-z0-9])"


def _side_pictures(album_dir) -> dict:
    """The record sides the folder's pictures are named for ("side A.JPG", "_side B.jpg"), by the
    disc folder they lie in ("" for any other folder: artwork/, scans/ are one record's set)."""
    pics = {}
    for dirpath, _d, fnames in os.walk(album_dir):
        disc = next((part for part in Path(dirpath).relative_to(album_dir).parts if _DISC_DIR.match(part)), "")
        for n in fnames:
            m = re.search(_SIDE_WORD, Path(n).stem, re.I) if Path(n).suffix.lower() in IMAGE_EXT else None
            if m:
                pics.setdefault(disc.casefold(), set()).add(m.group(1).upper())
    return pics


def _image_names(album_dir) -> list:
    out = []
    for _dirpath, _d, fnames in os.walk(album_dir):
        out += [n for n in fnames if Path(n).suffix.lower() in IMAGE_EXT]
    return out


def vinyl_sides(album_dir, audio_names, infos, notes="") -> int:
    """VIN-10: how many sides of records the copy shows - side letters of its audio files' names
    ("A1 ..."), its disc numbers ("A" .. "D"), its pictures of each side ("side A.JPG" ..
    "side D.JPG") or its notes' lines ("Side A  EX / NM"): the most of these (0 when none). Sides
    are counted per disc - by the files' disc numbers, the pictures' disc folders - and summed:
    "Disc 1/side A, B" and "Disc 2/side A, B" are 4 sides."""
    names = {}
    for k, (p, i) in enumerate(infos):
        n = Path(p).name if p else (audio_names[k] if k < len(audio_names) else "")
        m = re.search(r"^([a-h])\d{1,2}(?=[ ._)-])", Path(n).stem, re.I) or re.search(_SIDE_WORD, Path(n).stem, re.I)
        if m:
            disc = i.get("disc_eff") or (str(i.get("disc_raw") or "").split("/")[0].strip() if
                                         not _SIDE_DISC.match(str(i.get("disc_raw") or "")) else "") or 1
            names.setdefault(str(disc), set()).add(m.group(1).upper())
    if not infos:
        for n in audio_names:
            m = re.search(r"^([a-h])\d{1,2}(?=[ ._)-])", Path(n).stem, re.I) or re.search(_SIDE_WORD, Path(n).stem, re.I)
            if m:
                names.setdefault("1", set()).add(m.group(1).upper())
    discs = {m.group(1).upper() for _p, i in infos for m in [_SIDE_DISC.match(str(i.get("disc_raw") or ""))] if m}
    lines = {m.group(1).upper() for m in _SIDE_LINE.finditer(str(notes or ""))}
    return max(sum(len(v) for v in names.values()), len(discs),
               sum(len(v) for v in _side_pictures(album_dir).values()), len(lines))


def vinyl_own_evidence(album_dir, audio_names, infos, notes="") -> str:
    """VIN-10: why the copy's own evidence says it is a vinyl rip, whatever its folder is called,
    or "". Strong alone: the rip notes naming two parts of a record player on labelled lines (a
    turntable, tonearm, cartridge, phono stage: "TT: Clearaudio Emotion", "Cartridge: ..."), or
    every file's source tag naming the record ("SOURCE=Vinyl", "SCOURCE=VINYL"). Weak, two of
    them needed: one part of a record player alone, pictures of two sides or more ("side A.JPG"),
    the notes' lines of three sides or more ("Side C  EX / NM"), every file's disc number a side letter ("A", "B2"),
    every file's media or format tag naming the record (another tagger copies those from the
    release it chose). A tape's word anywhere - the notes, the tags, a picture's name
    ("cassette", "tape deck", "reel", "Dolby", "J-card", "Nakamichi") - says none of it."""
    infos = [i for _p, i in infos]
    tag_text = " ".join(str(i.get(k) or "") for i in infos
                        for k in ("album", "media", "source_any", "comment_text"))
    if _TAPE_WORD.search(str(notes or "")) or _TAPE_WORD.search(tag_text) or \
            any(_TAPE_WORD.search(Path(n).stem.replace("_", " ")) for n in _image_names(album_dir)):
        return ""
    gear = rip_gear(notes)
    if len(gear) >= 2:
        return f"the rip notes name the {' and '.join(gear[:2])}"
    if infos and all(i.get("source_vinyl") for i in infos):
        return f"the files' source tag says {infos[0]['source_vinyl']}"
    weak = []
    if gear:
        weak.append(f"the rip notes name the {gear[0]}")
    pics = set().union(*_side_pictures(album_dir).values()) if _side_pictures(album_dir) else set()
    lines = {m.group(1).upper() for m in _SIDE_LINE.finditer(str(notes or ""))}
    if len(pics) >= 2:
        weak.append(f"pictures of {len(pics)} vinyl sides")
    elif len(lines) >= 3:
        # (three sides at least: a tape's notes list sides A and B, and lyrics sheets do too)
        weak.append(f"the rip notes list {len(lines)} vinyl sides")
    if infos and all(_SIDE_DISC.match(str(i.get("disc_raw") or "")) for i in infos):
        weak.append("disc numbers that are vinyl sides")
    if infos and all(i.get("media_vinyl") or mc.media_kind(i.get("media")) == "vinyl" for i in infos):
        weak.append("the media tags say vinyl")
    return " and ".join(weak) if len(weak) >= 2 else ""


def copy_vinyl(album_dir, files) -> str:
    """VIN-10: "vinyl" when these files of ALBUM_DIR are a vinyl rip - by the folder name, the
    ripper's word (MED-21) or the copy's own evidence (vinyl_own_evidence) - as the matcher read
    the album (_media_hint), else "". For an album planned in parts, a version of a split or a
    release you chose (the matcher's own reading is the whole album's or none)."""
    album_dir = Path(album_dir)
    files = [Path(f) for f in files or ()]
    infos = [(f, read_file(f)) for f in files]
    logs, _foreign = fitting_logs(infos, rip_logs(album_dir))
    cd = any(log.get("toc") for log in logs) or audio_evidence([i for _p, i in infos])["cd_frames"]
    hint, _why = _media_hint(album_dir, album_dir.name, files, infos, "", bool(cd), notes_text(album_dir), bool(cd))
    audio = audio_evidence([i for _p, i in infos])
    return "vinyl" if mc.record_copy({"media_hint": hint, "audio": audio, "rip_log_toc": bool(cd),
                                      "folder": album_dir.name}) == "vinyl" else ""


def _media_hint(album_dir, album_folder, files, infos, artist, rip_log, notes="", cd_said=False):
    """What the copy was made from, and what says so: the folder name first ("[Vinyl Rip]",
    "[2CD]"), then signs the files carry whatever the folder is called (R4). Vinyl signs
    (sides, needle-drop pictures) outrank a "[WEB]" folder; a shop's comments in the tags or
    Bandcamp's original names in a checker's log make a download, unless a rip log that
    fits the files says it came off a CD. A rip log that fits the files outranks the vinyl
    signs too, and sides alone (named "A1 ...", "side A.jpg") make vinyl only of a folder
    named "[WEB]": a tape has sides, and side pictures may be scans of another pressing."""
    hint = mc.media_hint(album_folder)
    if hint in ("", "digital") and not rip_log:
        vinyl = vinyl_marks(album_dir, [p.name for p in files], sides_count=hint == "digital")
        if vinyl:
            return "vinyl", vinyl
        # MED-21: the ripper's own word, when the folder name has none: a closing mark in every
        # file's album tag ("Saturdays = Youth [Vinyl Rip 24bit 96khz]") or the rip notes beside
        # them ("Vinyl 24bit/96khz rip") - a rip of vinyl, never a mention of it ("also on vinyl")
        if not hint and not cd_said:
            said = vinyl_rip_said(infos, notes)
            if said:
                return "vinyl", said
        # VIN-10: the copy's own evidence of a record ripped - a record player in the rip notes,
        # a source tag naming the record, sides (pictures, disc numbers) beside another sign;
        # never against a TOC or whole CD sectors
        if not hint and not cd_said:
            own = vinyl_own_evidence(album_dir, [p.name for p in files], infos, notes)
            if own:
                return "vinyl", own
    if hint or rip_log:
        return hint, ("folder name" if hint else "")
    shops = Counter(i.get("download_marker") for _p, i in infos if i.get("download_marker"))
    if shops and shops.most_common(1)[0][1] * 2 >= len(infos):
        return "digital", f"{shops.most_common(1)[0][0]} comments or URLs in the tags"
    if bandcamp_names(album_dir, artist, len(infos)):
        return "digital", "Bandcamp's file names in a checker's log"
    # MED-23: an album folder that says nothing, in a folder whose name says vinyl ("Rush[LP]/
    # Rush - Permanent Waves (1980)", "Vinyl Rips/..."): its records - never over a CD's TOC or
    # whole CD sectors, nor a parent naming a CD or a shop too
    if not cd_said:
        parent = Path(album_dir).parent.name if album_dir else ""
        if mc.folder_says_vinyl(parent):
            return "vinyl", f"the folder it is in ({parent})"
    return "", ""


# MED-14: a set's disc count in the closing mark of each disc's album tag ("First Album [2020 The
# Recordings 10CD Box]")
_BOX_COUNT = re.compile(r"(?<![A-Za-z0-9])(\d{1,2})\s*-?\s*CDs?(?![A-Za-z0-9])", re.I)


def _tags_box_count(infos) -> str:
    """MED-14: why the copy is a CD set by its own album tags, or "": every file's album tag
    ends in a mark naming one count of CDs ("[... 10CD Box]", "(3 CD)") and that count is the
    number of discs the files make (two or more). A weak clue (album tags are copied with the
    titles): read only when the folder name says nothing, and below a rip log, the CD sectors
    and the audio (hi-res or not whole sectors: never a CD). Never a release ID, and no count
    the copy's own layout does not have."""
    counts, discs = set(), set()
    for _p, i in infos:
        m = re.search(r"[\(\[]([^\(\)\[\]]*)[\)\]]\s*$", str(i.get("album") or ""))
        found = _BOX_COUNT.findall(m.group(1)) if m else []
        if len(found) != 1:
            return ""
        counts.add(int(found[0]))
        discs.add(i.get("disc_eff") or i.get("disc") or 1)
    if len(counts) != 1 or len(discs) < 2 or counts != {len(discs)}:
        return ""
    return f"{len(discs)}CD in every disc's album tag"


_SACD_NAME = re.compile(r"(?<![A-Za-z0-9])(?:SACD|DS[DT]\d+)(?![A-Za-z])", re.I)   # ("DSD64", never "DST")
_SACD_TOOL = re.compile(r"SACD[- ]?Ripper|sacd_extract|SACD[- ]?Extract|ISO2DSD|DSD2PCM|SACD ISO", re.I)


def sacd_marks(album_dir, album_folder) -> str:
    """MED-13: what says the copy was ripped from an SACD, else "": "SACD" or "DSD64" in the
    folder's name, or the log an SACD ripping tool wrote in the folder ("misc/sacd_log.txt":
    SACD-Ripper, sacd_extract, ISO2DSD) - which stays when the folder is renamed. Only small
    text files are read, and only those named for the SACD or a log."""
    if _SACD_NAME.search(str(album_folder or "")):
        return "folder name"
    try:
        found = [p for p in Path(album_dir).rglob("*") if p.suffix.lower() in (".log", ".txt")
                 and ("sacd" in p.name.lower() or p.suffix.lower() == ".log")][:20]
    except OSError:
        return ""
    for p in found:
        try:
            if p.stat().st_size > 512 * 1024:
                continue
            with open(p, "rb") as fh:
                head = fh.read(4096)
        except OSError:
            continue
        text = head.decode("utf-16", "ignore") if head[:2] in (b"\xff\xfe", b"\xfe\xff") else \
            head.decode("utf-8", "ignore")
        if _SACD_TOOL.search(text):
            return f"an SACD rip log ({p.name})"
    return ""


# sacd_extract's report of the disc ("sacd_extract -P > sacd_log.txt"): the disc's own master
# TOC, its catalogue number among it ("Disc Information: ... Catalog Number: SICL-10001")
_SACD_DISC_INFO = re.compile(r"^\s*Disc Information:\s*$(.*?)^\s*(?:Album Information:|Area count:)", re.M | re.S)
_SACD_CATALOG = re.compile(r"^\s*(?:Disc )?Catalog Number:[ \t]*(\S[^\r\n]*?)[ \t]*$", re.M)


def sacd_disc_catnos(album_dir, album_folder) -> list:
    """MED-13, CAT-7: the catalogue number an SACD extraction log (sacd_extract's report, which
    SACD-Ripper and ISO2DSD print too) reads off the disc's own master TOC - "Disc Information:
    ... Catalog Number: SICL-10001" (Kodo - One Earth Tour Special): the disc's own number,
    as a CD's CATALOG in its cue is its barcode. In the album's folder, or for one version
    folder of the disc ("Stereo/" read with the set's name) in the disc's folder beside it.
    Only the disc's block (the album's "Catalog Number:" of a set is often empty; sacd_extract's
    "Disc_summary.txt" names it "Disc Catalog Number:"), only small text files and logs that are
    such a report (a "Disc Information:" block and an "Area count:"). A set's discs in folders
    of their own ("CD1/", "Disc 2/") are read each: every disc's number (Pierre Fournier - Bach
    Cello Suites, UCGA-9016/7: a Disc_summary.txt in each disc's folder)."""
    album_dir = Path(album_dir)
    # (a version folder planned alone - "Stereo/", "Multichannel/" - is one area of the disc
    # whose log sits beside it)
    version = bool(mc.version_layout(album_dir.name))
    try:
        discs = sorted(p for p in album_dir.iterdir() if p.is_dir())[:12]
    except OSError:
        discs = []
    tops = [[album_dir], discs] + ([[album_dir.parent]] if (album_folder and album_folder != album_dir.name)
                                   or version else [])
    out = []
    for group in tops:
        for top in group:
            _sacd_report_catnos(top, out)
        if out:
            break
    return out


def _sacd_report_catnos(top, out) -> None:
    """The disc numbers of the SACD reports in folder TOP, added to OUT (sacd_disc_catnos)."""
    try:
        found = sorted(p for p in top.iterdir() if p.is_file() and p.suffix.lower() in (".log", ".txt"))[:20]
    except OSError:
        return
    for p in found:
        try:
            if p.stat().st_size > 512 * 1024:
                continue
            raw = p.read_bytes()[:64 * 1024]
        except OSError:
            continue
        text = raw.decode("utf-16", "ignore") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", "ignore")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        m = _SACD_DISC_INFO.search(text)
        if not m or not re.search(r"^\s*Area count:", text, re.M):
            continue
        for c in _SACD_CATALOG.findall(m.group(1)):
            c = c.strip()
            core = re.sub(r"\W", "", c)
            # (a TOC field the mastering left filled with one character, "0000000000000000" or
            # "----", is no number)
            if len(set(core.casefold())) <= 1 or not re.sub(r"[\W0]", "", c):
                continue
            if len(core) >= 5 and re.search(r"\d", c) and c not in out:
                out.append(c)


# SACD-Ripper's line naming the disc image it wrote: "Queuing raw: /dev_usb000/Analogue
# Productions - Child Is Father To The Man.iso, start_lsn: ..." (or a Windows path)
_ISO_QUEUED = re.compile(r"Queuing raw:[ \t]*([^\r\n]*?)\.iso\b", re.I)


def iso_labels(album_dir, album_folder, titles) -> list:
    """EDN-2: the label an SACD-Ripper log names its disc image after ("<Label> - <Title>.iso"),
    in the album's folder - or, for one version or disc of a set read with the set's name
    (album_folder is not album_dir's own name), in the set's folder beside it. Only the
    "<Label> - <Title>.iso" form whose title is the album's, and only a label EDITION_LABELS
    knows ("Analogue Productions", "MFSL", "MoFi"): an artist, alias or catalogue number in
    that place ("Blood, Sweat & Tears - ...", "Various - ...") names no label."""
    album_dir = Path(album_dir)
    tops = [album_dir] + ([album_dir.parent] if album_folder and album_folder != album_dir.name else [])
    found = []
    for top in tops:
        try:
            found += sorted(p for p in top.iterdir() if p.is_file() and p.suffix.lower() in (".log", ".txt"))[:20]
        except OSError:
            continue
    want = {mc.fold(mc.strip_edition(mc.drop_trailing_brackets(t or ""))) for t in titles} - {""}
    out = []
    for p in found:
        try:
            if p.stat().st_size > 512 * 1024:
                continue
            text = p.read_bytes()[:64 * 1024].decode("utf-8", "ignore")
        except OSError:
            continue
        if not _SACD_TOOL.search(text):
            continue
        for path in _ISO_QUEUED.findall(text):
            name = re.split(r"[/\\]", path)[-1]
            if " - " not in name:
                continue
            label, iso_title = name.split(" - ", 1)
            label = mc.edition_label_of(label)
            if label and mc.fold(iso_title) in want and label not in out:
                out.append(label)
    return out


def _track_total(infos):
    """The album's track count as the tags have it: TRACKTOTAL ("3/12"), every file of a disc
    agreeing, summed over discs whose numbering starts again (1-10, 1-10: 20), counted once
    when the numbers run on over the discs (1-10, 11-20, each saying 20); else TagMender's
    write_failed marker ("saved 10 of 12 files"), which counts the whole album's files and is
    stamped on each, taken once. 0 when the files do not say, or say it in a way that adds up
    to neither."""
    per_disc = {}
    for _p, i in infos:
        per_disc.setdefault(i.get("disc_eff", 1), []).append(i)
    totals = {d: {i.get("tracktotal") or 0 for i in fs} for d, fs in per_disc.items()}
    if per_disc and all(len(v) == 1 and 0 not in v for v in totals.values()):
        total = {d: next(iter(v)) for d, v in totals.items()}
        nums = {d: [i.get("num") or 0 for i in fs] for d, fs in per_disc.items()}
        discs = sorted(per_disc)
        # One album-wide total over discs numbered from 1 (Voivod - The Wake: 1-8 and 1-11,
        # every file saying 19). Only when the per-disc reading cannot hold: discs of
        # different track counts, each numbered 1..n without a gap. Discs of equal counts
        # (1-5 and 1-5 saying 10) are Picard's per-disc totals with files missing: summed.
        # (DSC-4: or three discs and more, some of equal counts, adding up to it exactly - a
        # box's 2, 9, 6, ... 13 tracks each saying 74 - which per disc would be 740 tracks)
        counts = [len(nums[d]) for d in discs]
        if (len(discs) > 1 and len(set(total.values())) == 1 and (len(set(counts)) == len(counts) or len(discs) >= 3)
                and all(sorted(nums[d]) == list(range(1, len(nums[d]) + 1)) for d in discs)
                and sum(counts) == total[discs[0]]):
            return total[discs[0]]
        runs_on = len(discs) > 1 and all(min(nums[b]) > max(nums[a]) for a, b in zip(discs, discs[1:]))
        if runs_on and len(set(total.values())) == 1 and max(max(n) for n in nums.values()) <= total[discs[0]]:
            return total[discs[0]]                 # numbered straight through: the album's total
        if len(discs) == 1 or (not runs_on and all(max(nums[d]) <= total[d] for d in discs)):
            return sum(total.values())
        return 0
    if any(i.get("tracktotal") for _p, i in infos):
        return 0                                   # the tags disagree, or some have none
    return max((i.get("write_failed_total") or 0 for _p, i in infos), default=0)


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


def _sure_if_no_album_only(final, album, cfg):
    """FINAL, or the sure pick it set aside (match_core.combine, Discogs's pressings tied) when
    the album could not be tagged as "album known" after all: that would leave it unresolved. So
    too when the tied pressings are all of another media than your copy: a sure pick stands."""
    if final.get("sure_elsewhere"):
        ao = mc.album_only(final, cfg, tie_source(album, final))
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


def audio_evidence(infos):
    """What the audio itself says about its source.

    hires: more than 16 bits or 48 kHz, so not from a CD (a vinyl rip or a download).
    sacd: every file is DSD, an SACD area, or 88.2/176.4 kHz (an SACD's DSD64 converted: MED-3).
    cd_frames: every lossless track at 44.1 kHz is a whole number of CD sectors
    (588 samples), which a CD rip is and a download almost never is - or all but one of
    four or more (MED-24: a track trimmed after ripping, XTC - Go 2's first; a record split by
    hand lands on whole sectors by chance once in 588 tracks, never in three)."""
    lossless = [i for i in infos if i.get("lossless") and i.get("rate")]
    hires = bool(infos) and any(i.get("bits", 0) > 16 or i.get("rate", 0) > 48000 for i in infos)
    whole = sum(1 for i in lossless if i.get("samples") and i["samples"] % CD_FRAME == 0)
    cd_frames = (len(lossless) >= 2 and len(lossless) == len(infos)
                 and all(i["rate"] == 44100 and i.get("bits", 16) <= 16 and i["samples"] for i in lossless)
                 and (whole == len(lossless) or (len(lossless) >= 4 and whole == len(lossless) - 1)))
    # lossless CD-quality tracks that are NOT whole sectors: not a CD rip, so a download
    not_cd = (len(lossless) >= 2 and len(lossless) == len(infos) and not hires
              and all(i["rate"] == 44100 and i["samples"] for i in lossless)
              and sum(1 for i in lossless if i["samples"] % CD_FRAME == 0) == 0)
    # MED-3: an SACD's audio - DSD, an SACD_AREA tag, or DSD64 converted to 88.2 or 176.4 kHz
    sacd = bool(infos) and all(i.get("sacd_area") or i.get("rate") in (88200, 176400)
                               or (i.get("rate") or 0) >= 2822400 for i in infos)
    # every file lossless (FLAC, ALAC, WAV...): a download sold only as MP3 is not this copy
    every_lossless = bool(infos) and all(i.get("lossless") for i in infos)
    # the files' one lossless codec ("flac"), when every file is in it (CPT-1)
    kinds = {i.get("codec") or "" for i in infos}
    codecs = kinds if len(kinds) == 1 and "" not in kinds else set()
    # MED-12: whole PAL video frames too (1764 samples at 44.1 kHz, 3 sectors): a concert
    # DVD's sound cut at its chapters is whole sectors as well (a CD rip: by chance, rarely)
    pal_frames = cd_frames and all(i["samples"] % (3 * CD_FRAME) == 0 for i in lossless)
    return {"hires": hires, "cd_frames": cd_frames, "not_cd": not_cd, "sacd": sacd, "lossless": every_lossless,
            "pal_frames": pal_frames, "codecs": sorted(codecs)}


def disc_tocs(infos):
    """The table of contents of each disc, rebuilt from the tracks' exact
    lengths (as freeDB/MusicBrainz disc IDs are), for CD rips only:
    {disc: "1 N leadout offset1 ... offsetN"} in MusicBrainz's toc form."""
    out = {}
    discs = {}
    for _p, i in infos:
        discs.setdefault(i.get("disc_eff", 1), []).append(i)
    for d, tracks in discs.items():
        if not tracks or len(tracks) > 99:
            continue
        if not all(i.get("lossless") and i.get("rate") == 44100 and i.get("samples")
                   and i["samples"] % CD_FRAME == 0 for i in tracks):
            continue
        offsets, pos = [], 150
        hidden = htoa_file(tracks)
        if hidden is not None:
            # a hidden track before track 1 (a file numbered 0): the first track's pregap
            pos += hidden["samples"] // CD_FRAME
            tracks = [i for i in tracks if i is not hidden]
        for i in tracks:
            offsets.append(pos)
            pos += i["samples"] // CD_FRAME
        out[d] = " ".join(str(x) for x in [1, len(tracks), pos] + offsets)
    return out


def merge_tocs(infos, *sources):
    """One table of contents per disc: those of the rip logs and cue sheets (in the order
    given, the first wins) where they fit a disc, the ones rebuilt from the tracks'
    lengths for the other discs. A log or cue TOC goes to the disc with as many tracks
    (logs and cue sheets do not say which disc they are; of discs with as many, the one
    closest in length), else to a disc that has no TOC yet. One that fits no disc is left
    out: that disc's own TOC stands."""
    counts, sectors, per_disc = {}, {}, {}
    for _p, i in infos:
        d = i.get("disc_eff", 1)
        counts[d] = counts.get(d, 0) + 1
        per_disc.setdefault(d, []).append(i)
        sectors[d] = sectors.get(d, 0) + (i.get("secs") or 0) * 75
    out = dict(disc_tocs(infos))
    taken = set()
    for source in sources:
        for toc in (source or {}).values():
            same = [d for d, t in out.items() if t == toc]
            if same:                                   # the log agrees with the disc's lengths
                taken.update(same)
                continue
            n, leadout = (int(x) for x in toc.split()[1:3])
            free = [d for d in sorted(counts) if d not in taken]
            fits = [d for d in free if counts[d] == n]
            disc = min(fits, key=lambda d: abs(sectors[d] + 150 - leadout)) if fits else None
            if disc is None:
                # a disc whose files fit their own tracks of it, the rest missing (the TOC
                # rebuilt from those files is no disc's)
                disc = next((d for d in free if toc_fits_slots(toc, per_disc[d])), None)
            if disc is None:
                # a disc with a hidden track before track 1 ripped to a file numbered 0: the
                # TOC lists one track fewer (without_htoa)
                disc = next((d for d in free if counts[d] == n + 1 and htoa_file(per_disc[d]) is not None
                             and toc_fits_disc(toc, per_disc[d])), None)
            if disc is None:
                disc = next((d for d in free if d not in out), None)
            if disc is not None:
                out[disc] = toc
                taken.add(disc)
    return out


def tocs_read(tocs, fit, logs, cues, rebuilt):
    """TAG-3: {disc: TOC} of the discs whose TOC fits their files and was read from a rip log,
    or from a cue sheet whose TOC is not the one the files' lengths give (read_album)."""
    logs = set((logs or {}).values())
    cues = set((cues or {}).values()) - set((rebuilt or {}).values())
    return {d: tocs[d] for d in fit or () if tocs.get(d) and (tocs[d] in logs or tocs[d] in cues)}


# An Enhanced CD (CD-Extra) has its data track in a second session, 11400 sectors after
# the audio: MusicBrainz's disc ID covers the audio only, ending 11400 sectors before it.
SESSION_GAP = 11400


def audio_session(tracks):
    """The audio tracks of a log's TOC table [(start, end)] and the sector the audio
    ends at (its lead-out, from 0): an Enhanced CD's last track is its data track."""
    if len(tracks) >= 2 and tracks[-1][0] - tracks[-2][1] - 1 >= SESSION_GAP:
        return tracks[:-1], tracks[-1][0] - SESSION_GAP
    return tracks, tracks[-1][1] + 1


_LOG_TOC_ROW = re.compile(r"^\s*(\d{1,2})\s*\|\s*[\d:.]+\s*\|\s*[\d:.]+\s*\|\s*(\d+)\s*\|\s*(\d+)\s*$", re.M)


def _read_log(path):
    raw = Path(path).read_bytes()[:400000]
    for enc in ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", "ignore")


def log_tocs(album_dir):
    """Tables of contents from the rip logs next to the music (EAC, XLD): the
    exact disc that was ripped, whatever the files were converted to since."""
    out = []
    for log in rip_logs(album_dir):
        if log["toc"] and log["toc"] not in out:
            out.append(log["toc"])
    return {i + 1: toc for i, toc in enumerate(out)}


# The disc a log was made of, on its own line near the top: "Jesu / Conqueror (Japanese Bonus
# Disc)" (EAC, XLD; in any language of the program)
_LOG_HEADER = re.compile(r"^(\S[^\r\n:]*?)\s+/\s+(\S[^\r\n]*?)\s*$")
_WIN_PATH = re.compile(r"(?<![A-Za-z])[A-Za-z]:\\[^\r\n\t\"]+")
# where a log names the file it wrote ("     Filename D:\\EAC\\...\\01.wav", "Output file: ..."),
# a ripped file's own extension, and the parts of a path that are the program's
_OUTPUT_LINE = re.compile(r"(?i)\b(?:file\s*name|dateiname|nom\s+de\s+fichier|имя\s+файла|output)\b")
_AUDIO_PATH = re.compile(r"(?i)\.(?:wav|flac|ape|wv|mp3|m4a|aiff?|tak|ogg|opus)\s*$")
_PROGRAM_PART = re.compile(r"(?i)program\s*files|\(x(?:86|64)\)|^x(?:86|64)$|exact\s*audio\s*copy|\.exe$")


def _log_toc(text):
    """The TOC of one log's text in MusicBrainz's form, and whether its disc had a data
    track (an Enhanced CD), or ("", False)."""
    if "TOC" not in text and "toc" not in text:
        return "", False
    rows = [(int(n), int(s), int(e)) for n, s, e in _LOG_TOC_ROW.findall(text)]
    seen, tracks = set(), []
    for n, s, e in rows:                       # the TOC table only (first occurrence of each track)
        if n in seen:
            break
        seen.add(n)
        tracks.append((s, e))
    if not 1 <= len(tracks) <= 99:
        return "", False
    audio, leadout = audio_session(tracks)
    offsets = [s + 150 for s, _e in audio]
    return " ".join(str(x) for x in [1, len(audio), leadout + 150] + offsets), len(audio) < len(tracks)


def _log_header(text):
    """(artist, album) of the disc the log names in its first lines, or None."""
    lines = [l for l in text.splitlines()[:12] if l.strip()]
    for line in lines[:6]:
        m = _LOG_HEADER.match(line.strip())
        if m and not re.search(r"\d{1,2}:\d{2}|\\|https?:", line):
            return m.group(1).strip(), m.group(2).strip()
    return None


def _path_codes(text, name):
    """Catalogue numbers the ripper typed into the folders it ripped to ("D:\\EAC\\... (Prosthetic
    - 7930183432)\\...wav", "...\\2014-Metal Mind [Poland, MASS CD 1491 DG]\\...") and into the
    log's own name ("Candlemass (Metal Mind).log"): written like a folder name, read as one.
    Only the paths of the files ripped count: the encoder's ("C:\\Program Files (x86)\\Exact Audio
    Copy\\Flac\\flac.exe") names the program, and its "(x86)" is no number."""
    parts = [name]
    for m in _WIN_PATH.finditer(text):
        path = m.group(0).strip()
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        if not (_OUTPUT_LINE.search(line) or _AUDIO_PATH.search(path)):
            continue
        folders = re.split(r"[\\/]", path)[1:]
        if _AUDIO_PATH.search(path):             # (a track's own name is its title: "... (MC 900 Ft. Jesus Mix).wav")
            folders = folders[:-1]
        # CAT-13: only the album's own folder (and the one above a disc folder: "...\[MASS CD 1491]\CD1")
        # - the folders above are the ripper's library ("F:\FLAC (bruk67)\Enya (FLAC)\1988 -
        # Watermark (WEA 25P2-2465, Japan 1989)": "bruk67" is no catalogue number)
        keep = 2 if folders and re.match(r"(?i)(?:cd|dis[ck]|disque|side)\s*\d+\b", folders[-1]) else 1
        folders = folders[-keep:]
        parts += [x for x in folders if x and not _PROGRAM_PART.search(x)]
    out = []
    for part in parts:
        for c in mc.catno_hints(part):
            if c not in out:
                out.append(c)
    return out


def rip_logs(album_dir):
    """Every rip log under the album folder: {"path", "toc" (MusicBrainz form, "" when it has
    none), "data_track" (an Enhanced CD's), "header" ((artist, album) or None), "codes"
    (catalogue numbers in its output paths and its name), "crcs" (its CRC values), "out_parts"
    (the folders of the files it wrote)}, in natural order."""
    out = []
    for p in sorted(Path(album_dir).rglob("*.log"), key=lambda p: _natural_key(str(p))):
        try:
            text = _read_log(p)
        except OSError:
            continue
        toc, data = _log_toc(text)
        out.append({"path": str(p), "toc": toc, "data_track": data, "header": _log_header(text),
                    "codes": _path_codes(text, p.stem), "crcs": set(re.findall(r"\bCRC\s+([0-9A-F]{8})\b", text)),
                    "out_parts": _output_parts(text),
                    # DAT-3: the year the ripper made it (EAC, XLD)
                    "year": log_date_year(text)})
    return out


# DAT-3: the date a ripping program wrote at the top of its log. EAC, in any of its languages:
# "EAC extraction logfile from 27. August 2005, 15:28 for CD", "EAC Auslese-Logdatei vom 27.
# August 2005", "Отчёт EAC об извлечении, выполненном 27. августа 2005" (day, month, year; also
# CUERipper's logs, written in EAC's form). Never EAC 1.x's first line "Exact Audio Copy V1.0
# beta 3 from 29. August 2011": that is the program's own build date. XLD: "XLD extraction
# logfile from 2008-09-24 22:07:47 +0900". A checker's log (auCDtect, audiochecker) has neither.
_EAC_DATE = re.compile(r"(?<!\d)\d{1,2}\.\s*\S{1,15}?\s+((?:19|20)\d{2})(?!\d)")
_XLD_DATE = re.compile(r"^\s*XLD extraction logfile from\s+((?:19|20)\d{2})-\d{2}-\d{2}\b", re.M)
_EAC_WORD = re.compile(r"(?<![A-Za-z])EAC(?![A-Za-z])")


def log_date_year(text):
    """DAT-3: the year an EAC or XLD rip log says it was made, from its first lines, or None
    (another program's log, no date, or a year no ripper could have written: before EAC
    existed, or in the future)."""
    head = [l for l in str(text or "").splitlines()[:12] if l.strip()][:6]
    year = None
    m = _XLD_DATE.search("\n".join(head))
    if m:
        year = int(m.group(1))
    else:
        for line in head:
            if _EAC_WORD.search(line) and not re.search(r"(?i)exact\s+audio\s+copy", line):
                m = _EAC_DATE.search(line)
                if m:
                    year = int(m.group(1))
                    break
    if year is None or not 1998 <= year <= time.localtime().tm_year:
        return None
    return year


def rip_log_year(album_dir, logs):
    """DAT-3: (the earliest year a rip log of these files was made, its file name), or (None, "").
    A log counts only when it is an EAC or XLD log with a date and it is proven to be of these
    files: its TOC fits them (LOGS are fitting_logs' kept ones, so a TOC there fits), or, with
    no TOC (older EAC), a CUETools report in the folder confirms its CRCs (accurip_confirms).
    A log merely naming files like yours may be another rip's of the same album, and a
    checker's log (auCDtect, audiochecker) has no ripper's date: neither counts."""
    best = (None, "")
    for log in logs:
        y = log.get("year")
        if not y:
            continue
        if (log["toc"] or accurip_confirms(album_dir, log)) and (best[0] is None or y < best[0]):
            best = (y, Path(log["path"]).name)
    return best


def _output_parts(text):
    """The folders of the files a log says it wrote (its Filename/Output lines), without the
    program's own ("C:\\Lossrip\\Pestilence [2006 - reissue] [CD] Mind Reflections\\...wav")."""
    parts = []
    for m in _WIN_PATH.finditer(text):
        line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
        if _OUTPUT_LINE.search(line):
            parts += [x for x in re.split(r"[\\/]", m.group(0).strip())[1:-1] if x and not _PROGRAM_PART.search(x)]
    return parts


# A CUETools report's CRC row: "[CRC32] [W/O NULL]" then the LOG column: "CRC32" or "W/O NULL"
# when the log's CRC is that one, the log's own "[XXXXXXXX]" when it differs
_ACCURIP_ROW = re.compile(r"^\s*(?:--|\d{1,2})\s+[\d.,]+\s+\[([0-9A-F]{8})\]\s+\[([0-9A-F]{8})\]"
                          r"[ \t]*(CRC32|W/O NULL|\[[0-9A-F]{8}\])?", re.M)


def accurip_confirms(album_dir, log):
    """A CUETools .accurip report in the folder checked this log's CRC against the files:
    one of the log's CRCs is in the report with the LOG column "CRC32" or "W/O NULL", and no
    row shows a log CRC that differs. A log without a TOC (the old EAC kind) is then still
    proven to be of these files (Pestilence - Mind Reflections: CRC 90E183CD)."""
    if not log.get("crcs"):
        return False
    hit = False
    for p in Path(album_dir).rglob("*.accurip"):
        try:
            text = _read_log(p)
        except OSError:
            continue
        for crc32, wo_null, col in _ACCURIP_ROW.findall(text):
            if col.startswith("["):
                return False
            if (col == "CRC32" and crc32 in log["crcs"]) or (col == "W/O NULL" and wo_null in log["crcs"]):
                hit = True
    return hit


def _toc_lengths(toc):
    """Each track's length in sectors from a TOC string ("1 N leadout off1 ... offN")."""
    nums = [int(x) for x in toc.split()]
    n, leadout, offsets = nums[1], nums[2], nums[3:]
    return [b - a for a, b in zip(offsets, offsets[1:] + [leadout])][:n]


def toc_fits_audio(toc, tracks):
    """Does a rip log's TOC fit these files (one disc, in order)? Each lossless 44.1 kHz
    track must be the TOC's length within one sector (588 samples); any other file within
    0.1 s. A one-file image is compared as a whole. A log that does not fit was made of
    another rip or another pressing (Cynic - Traced in Air: a 2008 CD log beside the 2019
    download), so its disc ID is not your files'. TOC-2: never hi-res lossless audio (above 16
    bits or 48 kHz): no CD carries it, and a TOC beside it was made from a cue sheet whose
    index points are CD frames - fre:ac writes one as CDTOC when it splits a vinyl rip's image
    (Rush - Permanent Waves, 24/192: a disc ID of no disc, and the US cassette picked)."""
    lengths = _toc_lengths(toc)
    if not tracks or not lengths:
        return False
    if any(i.get("lossless") and ((i.get("bits") or 0) > 16 or (i.get("rate") or 0) > 48000) for i in tracks):
        return False
    if len(tracks) == 1 and len(lengths) > 1:
        lengths = [sum(lengths)]
    if len(tracks) != len(lengths):
        return False
    for i, sectors in zip(tracks, lengths):
        if i.get("lossless") and i.get("rate") == 44100 and i.get("samples"):
            if abs(i["samples"] / CD_FRAME - sectors) > 1:
                return False
        elif abs((i.get("secs") or 0) - sectors / 75) > 0.1:
            return False
    return True


def toc_fits_slots(toc, tracks):
    """A TOC with more tracks than these files (some are missing from the folder): does each
    file fit the TOC's track of its own number, as toc_fits_audio compares lengths? Every
    file needs a number of its own within the TOC."""
    lengths = _toc_lengths(toc)
    if any(i.get("lossless") and ((i.get("bits") or 0) > 16 or (i.get("rate") or 0) > 48000) for i in tracks):
        return False                    # (TOC-2: no CD carries hi-res audio)
    nums = [i.get("num") or 0 for i in tracks]
    if (not tracks or len(tracks) >= len(lengths) or len(set(nums)) != len(nums)
            or any(n < 1 or n > len(lengths) for n in nums)):
        return False
    for i, n in zip(tracks, nums):
        sectors = lengths[n - 1]
        if i.get("lossless") and i.get("rate") == 44100 and i.get("samples"):
            if abs(i["samples"] / CD_FRAME - sectors) > 1:
                return False
        elif abs((i.get("secs") or 0) - sectors / 75) > 0.1:
            return False
    return True


def htoa_file(tracks):
    """The disc's hidden track before track 1 (HTOA: the first track's pregap, ripped to a
    file of its own numbered 0), or None: the one file numbered 0, first on the disc, every
    other file numbered from 1. (read_album puts a file numbered 0 by its tags or its name,
    "00 - ...", first on its disc, and one without a number last: that is never one.)"""
    zero = [i for i in tracks if not i.get("num")]
    if (len(zero) != 1 or tracks[0] is not zero[0] or len(tracks) < 2
            or any((i.get("num") or 0) < 1 for i in tracks[1:])):
        return None
    return zero[0]


def without_htoa(toc, tracks):
    """The disc's files without its hidden track before track 1 (htoa_file) when that file
    fits in the TOC's first pregap (its length at most the first track's offset less the
    150-sector lead-in): a TOC lists no track 0. Else the files as they are."""
    first = htoa_file(tracks) if toc else None
    if first is None:
        return tracks
    try:
        pregap = (int(toc.split()[3]) - 150) / 75
    except (IndexError, ValueError):
        return tracks
    if pregap <= 0 or (first.get("secs") or 0) > pregap + 0.1:
        return tracks
    return [i for i in tracks if i is not first]


def htoa_toc_discs(infos, tocs):
    """The discs whose hidden track before track 1 (htoa_file) is in the first pregap of one
    of these TOCs (a rip log's, a CDTOC tag's) that fits the disc: the disc was read with that
    pregap, so the track is the disc's own, not just a file as long as a release's pregap."""
    discs = {}
    for _p, i in infos:
        discs.setdefault(i.get("disc_eff", 1), []).append(i)
    return sorted(d for d, tracks in discs.items()
                  if htoa_file(tracks) is not None
                  and any(toc and len(without_htoa(toc, tracks)) < len(tracks) and toc_fits_disc(toc, tracks)
                          for toc in tocs))


def toc_fits_disc(toc, tracks):
    """The TOC is this disc's: every track there (toc_fits_audio), or the files there fit
    their own tracks of it (toc_fits_slots). A hidden track before track 1 ripped to a file
    numbered 0 is left out when it fits the TOC's first pregap (without_htoa)."""
    tracks = without_htoa(toc, tracks)
    return toc_fits_audio(toc, tracks) or toc_fits_slots(toc, tracks)


_CDTOC_TAG = re.compile(r"^\s*([0-9A-Fa-f]{1,2})((?:\+[0-9A-Fa-f]+)+)\s*$")


def cdtoc_tag_toc(value):
    """The CDTOC tag rippers write ("20+96+1937+...+4E6E9": the track count, each track's
    start and the lead-out, in hex sectors with the 150-sector lead-in) in MusicBrainz's
    TOC form ("1 32 321257 150 6455 ..."), or ""."""
    m = _CDTOC_TAG.match(str(value or ""))
    if not m:
        return ""
    n = int(m.group(1), 16)
    nums = [int(x, 16) for x in m.group(2).strip("+").split("+")]
    if not 1 <= n <= 99 or len(nums) != n + 1 or nums != sorted(nums):
        return ""
    return " ".join(str(x) for x in [1, n, nums[-1]] + nums[:-1])


def tag_tocs(infos):
    """The TOCs the files' CDTOC tags hold, one per disc, where it fits that disc's files."""
    discs = {}
    for _p, i in infos:
        discs.setdefault(i.get("disc_eff", 1), []).append(i)
    out = {}
    for d, tracks in sorted(discs.items()):
        tocs = {cdtoc_tag_toc(i.get("cdtoc")) for i in tracks} - {""}
        if len(tocs) == 1 and toc_fits_disc(next(iter(tocs)), tracks):
            out[len(out) + 1] = next(iter(tocs))
    return out


def cd_split(album_dir, infos):
    """DSC-18: {file: (CD, track)} for albums filed as the original records they were (one folder
    each: Buddy Rich - Seven Classic Albums [4CD], "Disc 1" .. "Disc 7" each an LP of its own) but
    ripped from fewer CDs, whose rip logs say so: two or more logs with a table of contents, fewer
    than the folders (three at least), each lying in a folder that holds a track of its CD, their
    track counts adding up to the files - and, the files taken in the folders' order (each
    folder's tracks by number), every CD's run of files fits its log's table of contents to the
    sector (toc_fits_audio), at least one CD's run crossing from one folder into the next. None
    otherwise (the folders are the discs, as before)."""
    album_dir = Path(album_dir)
    folders = sorted({p.parent for p, _i in infos if album_dir in p.parents},
                     key=lambda d: _natural_key(d.relative_to(album_dir).as_posix()))
    if len(folders) < 3 or len(folders) != len({p.parent for p, _i in infos}):
        return None
    logs, seen = [], set()
    for log in rip_logs(album_dir):
        if log["toc"] and log["toc"] not in seen:
            seen.add(log["toc"])
            logs.append(log)
    if not 2 <= len(logs) < len(folders):
        return None
    counts = [len(_toc_lengths(log["toc"])) for log in logs]
    if sum(counts) != len(infos):
        return None
    place = {d: k for k, d in enumerate(folders)}
    seq = sorted(infos, key=lambda x: (place[x[0].parent], x[1].get("num") or 9999, _natural_key(x[0].name)))
    out, at, crosses = {}, 0, False
    for k, (log, n) in enumerate(zip(logs, counts), 1):
        part = seq[at:at + n]
        at += n
        dirs = {p.parent for p, _i in part}
        if Path(log["path"]).parent not in dirs | {album_dir}:
            return None                                   # (a log away from its CD's tracks)
        if not toc_fits_audio(log["toc"], [i for _p, i in part]):
            return None
        crosses = crosses or len(dirs) > 1
        for j, (p, _i) in enumerate(part, 1):
            out[p] = (k, j)
    return out if crosses else None


def fitting_logs(infos, logs):
    """The logs whose TOC fits one disc of the files (or that have no TOC to check), and the
    foreign ones: a TOC that fits no disc. A disc whose files fit their own tracks of the
    TOC (the others missing from the folder) fits too."""
    discs = {}
    for _p, i in infos:
        discs.setdefault(i.get("disc_eff", 1), []).append(i)
    kept, foreign = [], []
    for log in logs:
        if not log["toc"] or any(toc_fits_disc(log["toc"], tracks) for tracks in discs.values()):
            kept.append(log)
        else:
            foreign.append(log)
    return kept, foreign


# --------------------------------------------------------------------------
# AcoustID fingerprints (Picard's "Scan"): identify the recordings from the audio
# --------------------------------------------------------------------------
def picard_preferred_countries(ini=None, overrides=None, follow_picard=True):
    """Picard's Options > Metadata > Preferred Releases > countries, when set: read as
    tagger_settings reads Picard's settings (the Picard.ini TagMender uses, one country in Qt's
    binary form, Picard 3's option profiles); ini: that file instead. As the release types and
    formats (picard_release_preferences): a profile's "picard" entries override them, and
    follow_picard False reads no Picard.ini."""
    import tagger_settings
    path = Path("/nonexistent/Picard.ini") if not follow_picard else Path(ini).expanduser() if ini else None
    try:
        s = tagger_settings.tag_settings(overrides or {}, path=path)
    except Exception:
        s = {"preferred_release_countries": (overrides or {}).get("preferred_release_countries") or []}
    return [str(c).strip().upper() for c in s.get("preferred_release_countries") or []
            if re.fullmatch(r"\s*[A-Za-z]{2}\s*", str(c))]


def picard_release_preferences(ini=None, overrides=None, follow_picard=True):
    """Picard's Options > Metadata > Preferred Releases beside the countries: the release
    types to prefer and to discourage and the medium formats to prefer, as match_core's
    settings (cfg.update(...); tagger_settings.matching_preferences reads them, with a
    profile's "picard" entries as overrides). Picard 3's defaults (none) and the overrides when
    unreadable.
    Like the country order, only the very last tie-break between pressings of one album."""
    import tagger_settings
    try:
        return tagger_settings.matching_preferences(overrides, path=Path(ini).expanduser() if ini else None,
                                                  follow_picard=follow_picard)
    except Exception:                                  # (an odd Picard.ini: the overrides still apply)
        return tagger_settings.matching_preferences(overrides, follow_picard=False)


def _discogs_token():
    """DISCOGS_TOKEN from the environment, else ~/.config/tagmender/discogs_token (mode 600)."""
    import credentials
    try:
        return credentials.get("discogs")
    except credentials.CredentialError as exc:
        sys.exit(str(exc))


def acoustid_key():
    """TAGMENDER_ACOUSTID_KEY from the environment, else acoustid_key in TagMender's config folder
    (mode 600). "" when not set up, or when other users can read the file: it is then not sent,
    and requirements' notice says how to fix it."""
    import credentials
    try:
        return credentials.get("acoustid")
    except credentials.CredentialError:
        return ""


def fingerprint_ready():
    return bool(shutil.which("fpcalc") and acoustid_key())


def fingerprint(path, db=None):
    """Chromaprint fingerprint of a file (fpcalc), cached by file size and time."""
    import subprocess
    try:
        st = Path(path).stat()
    except OSError:
        return None
    key = f"{path}|{st.st_size}|{int(st.st_mtime)}"

    def compute():
        try:
            with stagetimes.stage("fingerprint"):
                r = subprocess.run(["fpcalc", "-json", "-length", "120", str(path)],
                                   capture_output=True, text=True, timeout=120)
            d = json.loads(r.stdout)
            return {"duration": round(d["duration"]), "fingerprint": d["fingerprint"]}
        except Exception:
            return None
    return _cached(db, "fp", key, compute)


ACOUSTID_MODES = ("unsure", "always", "off")


def acoustid_mode(value):
    """The profile's "acoustid": unsure (only albums not identified for sure; the default),
    always (every album: a fingerprint that disagrees with a sure pick is noted) or off."""
    value = str(value or "unsure").strip().lower()
    return value if value in ACOUSTID_MODES else "unsure"


def acoustid_picks(album, n=3):
    """The tracks fingerprinted: [(position in the album, track)], first, middle and last."""
    tracks = [(i, t) for i, t in enumerate(album["tracks"]) if t.get("path")]
    if len(tracks) < 3:
        return tracks
    return [tracks[0], tracks[len(tracks) // 2], tracks[-1]][:n]


def acoustid_matches(http, album, db=None, n=3):
    """What AcoustID says of the picked tracks: [(position, {recording ids}, {release ids})],
    results scored 0.8 or more only; a track without a fingerprint or an answer is left out."""
    key = acoustid_key()
    if not key or not album["tracks"] or not shutil.which("fpcalc"):
        return []
    out = []
    for pos, t in acoustid_picks(album, n):
        fp = fingerprint(t["path"], db)
        if not fp:
            continue
        data = http.get_json(f"https://api.acoustid.org/v2/lookup?client={q(key)}&format=json"
                             f"&meta=recordings+releaseids&duration={fp['duration']}"
                             f"&fingerprint={q(fp['fingerprint'])}", "acoustid")
        recs = [rec for res in (data or {}).get("results", []) if res.get("score", 0) >= 0.8
                for rec in res.get("recordings") or []]
        rels = {rel["id"] for rec in recs for rel in rec.get("releases") or [] if rel.get("id")}
        if recs:
            out.append((pos, {rec["id"] for rec in recs if rec.get("id")}, rels))
    return out


def acoustid_releases(http, album, db=None, n=3):
    """MusicBrainz releases that hold the recordings AcoustID finds for several
    tracks of the album (first, middle and last): the releases common to all of
    them. Empty when fingerprinting is not set up or nothing is found."""
    # FBK-5: the releases holding the most of the matched tracks, two at least where two or more
    # matched - never only those holding every one: a track also on a compilation or a single made
    # the common set empty, and the album went unfound
    matched = [rels for _pos, _recs, rels in acoustid_matches(http, album, db, n) if rels]
    # (those holding every matched track are proof - album["fp_proof"]; the others only candidates)
    album["fp_proof"] = set.intersection(*map(set, matched)) if matched else set()
    if not matched:
        return set()
    from collections import Counter
    counts = Counter(r for rels in matched for r in rels)
    most = max(counts.values())
    if len(matched) >= 2 and most < 2:
        return set()                                  # (no release holds two of them: nothing in common)
    return {r for r, k in counts.items() if k == most}


def mb_recordings(http, release_id):
    """The recording ID of each audio track of a MusicBrainz release, in order ([] when unknown)."""
    det = http.get_json(f"https://musicbrainz.org/ws/2/release/{release_id}"
                        f"?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb") or {}
    import mb_tags
    det = mb_tags.one_layer(det)              # (MED-22: a hybrid SACD's layers are one disc)
    return [(t.get("recording") or {}).get("id") or ""
            for m in det.get("media") or [] if str(m.get("format") or "").lower() not in _MB_VIDEO_FORMATS
            for t in m.get("tracks") or [] if not (t.get("recording") or {}).get("video")]


def acoustid_disagreement(http, album, release_id, db=None):
    """With acoustid: always, for an album identified for sure: a note when the fingerprints
    point to other recordings than the pick's MusicBrainz release has at those tracks
    ("" when they agree, or nothing can be compared). Never changes the pick."""
    if not release_id:
        return ""                              # a Discogs-only pick: nothing to compare against
    found = acoustid_matches(http, album, db)
    if not found:
        return ""
    recs = mb_recordings(http, release_id)
    if len(recs) != len(album["tracks"]):
        return ""
    off = [pos + 1 for pos, ids, _rels in found if recs[pos] and recs[pos] not in ids]
    if not off:
        return ""
    many = len(off) > 1
    return (f"AcoustID disagrees: the fingerprint{'s' if many else ''} of track"
            f"{'s' if many else ''} {', '.join(map(str, off))} point{'' if many else 's'} to other recordings "
            f"than the pick's (of {len(found)} fingerprinted)")


def acoustid_unchecked(result, mode):
    """True for a stored sure match that acoustid: always has not fingerprinted yet (it was
    matched by a run without it), when fingerprints can be taken now."""
    return (acoustid_mode(mode) == "always" and result.get("status") == "auto"
            and not result.get("acoustid_checked") and fingerprint_ready())


def mb_discid(toc):
    """The MusicBrainz disc ID of a table of contents ("1 N leadout off1 ... offN")."""
    import base64
    import hashlib
    nums = [int(x) for x in toc.split()]
    first, last, leadout, offsets = nums[0], nums[1], nums[2], nums[3:]
    text = f"{first:02X}{last:02X}{leadout:08X}" + "".join(
        f"{(offsets[i] if i < len(offsets) else 0):08X}" for i in range(99))
    digest = hashlib.sha1(text.encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii").replace("+", ".").replace("/", "_").replace("=", "-")


def ctdb_toc(toc):
    """The same table of contents in CUETools DB form (sectors from 0, colon separated)."""
    nums = [int(x) for x in toc.split()]
    return ":".join(str(x - 150) for x in nums[3:] + [nums[2]])


def toc_releases(http, album):
    """Releases whose disc matches a disc of these files, from the tables of
    contents (audio, rip log or cue sheet):

    - MusicBrainz by disc ID: exact when that disc ID is attached to a release,
      else fuzzy, as Picard's CD lookup does;
    - the CUETools database (CTDB), which links rips to MusicBrainz AND Discogs
      releases, including pressings MusicBrainz has no disc ID for.

    Sets album["toc_discogs"] (Discogs ids from CTDB), album["toc_discogs_fuzzy"] ({id:
    relevance} of those CTDB matched only fuzzily, TOC-2: never proof), album["discids"]
    ([(disc ID, toc, attached in MusicBrainz? None when the lookup failed)]) and album["exact_toc_releases"] (the
    MusicBrainz releases a disc ID of these files is attached to), album["exact_toc_media"]
    ({release: {medium positions carrying that disc ID}}) and, for a lookup that failed,
    album["clue_failures"] ({what: error}); returns MusicBrainz ids."""
    found, discogs, discids, exact_found, media, on = set(), set(), [], set(), {}, {}
    fuzzy = {}            # TOC-2: {Discogs id: best relevance} of CTDB's fuzzy entries
    for toc in (album.get("tocs") or {}).values():
        did = mb_discid(toc)
        failed = False
        try:
            data = http.get_json(_discid_url(did, toc), "mb")
        except _CLUE_ERRORS as exc:          # the other discs, and CTDB, may still answer
            album.setdefault("clue_failures", {})["musicbrainz disc ID"] = (
                _clue_error_text(exc), getattr(exc, "kind", "outage"))
            data, failed = None, True
        # None: the lookup failed, so whether MusicBrainz has this disc ID is unknown
        # (not "no such disc ID": no attach link is offered for it)
        exact = None if failed else bool(data and data.get("id") == did)
        discids.append((did, toc, exact))
        _discid_releases(data, did, exact, found, exact_found, media, toc, on)
        for r in (data or {}).get("releases") or ():      # (DSC-14: their codes, to fetch yours first)
            if r.get("id"):
                album.setdefault("toc_release_codes", {})[r["id"]] = {mc.norm_code(x) for x in [r.get("barcode")] + [
                    i.get("catalog-number") for i in r.get("label-info") or ()] if x}
        get_text = getattr(http, "get_text", None)
        if get_text:
            try:
                xml = get_text(f"https://db.cue.tools/lookup2.php?version=3&ctdb=1&metadata=extensive"
                               f"&fuzzy=1&toc={ctdb_toc(toc)}", "ctdb") or ""
            except _CLUE_ERRORS as exc:          # not "CTDB knows no release": the lookup failed
                xml = ""
                album.setdefault("clue_failures", {})["ctdb"] = (_clue_error_text(exc), "outage")
            for tag in re.findall(r"<metadata\b[^>]*>", xml):
                attrs = dict(re.findall(r'(\w+)="([^"]*)"', tag))
                if attrs.get("source") == "musicbrainz" and re.fullmatch(r"[0-9a-f-]{36}", attrs.get("id", "")):
                    found.add(attrs["id"])
                elif attrs.get("source") == "discogs" and attrs.get("id", "").isdigit():
                    discogs.add(attrs["id"])
                    # TOC-2: an entry with a "relevance" is CTDB's fuzzy match ("a CD of about
                    # these lengths", any score: even 100). CTDB sends every Discogs entry with
                    # one, so a Discogs release is proven only through MusicBrainz
                    # (disc_id_discogs); an entry without one (older fixtures only) stays exact
                    # (exact on any disc: None, kept)
                    rel, did_ = attrs.get("relevance"), attrs["id"]
                    if rel is None:
                        fuzzy[did_] = None
                    elif fuzzy.get(did_, -1) is not None:
                        fuzzy[did_] = max(fuzzy.get(did_, -1), int(rel) if rel.isdigit() else 0)
    album["toc_discogs"] = discogs
    album["toc_discogs_fuzzy"] = {k: v for k, v in fuzzy.items() if v is not None}
    album["discids"] = discids
    album["exact_toc_releases"] = exact_found
    album["exact_toc_media"] = media
    album["exact_toc_on"] = on
    return found


def disc_id_discogs(album, mb_res):
    """TOC-2: the Discogs releases linked by a MusicBrainz release your exact disc ID is attached
    to (Radiohead - Pablo Honey box: MusicBrainz 8bc2ad8e carries both disc IDs and links
    Discogs 1705354). They inherit that proof: added to album["toc_discogs"] and taken out of
    album["toc_discogs_fuzzy"], so file_clues gives them the disc ID clue. Never a release
    linked only by a fuzzy or CTDB match. Returns their ids, in the order they are fetched:
    by CTDB's relevance for them (best first; none known last), then by id."""
    links = set()
    for s in (mb_res or {}).get("scored") or ():
        if mc.exact_disc_id(album, s["cand"]):
            links |= mc.linked_discogs(s["cand"])
    links = {x for x in links if x.isdigit()}
    fuzzy = album.get("toc_discogs_fuzzy") or {}
    order = sorted(links, key=lambda x: (-fuzzy.get(x, -1), int(x)))
    if links:
        album["toc_discogs"] = set(album.get("toc_discogs") or ()) | links
        album["toc_discogs_fuzzy"] = {k: v for k, v in fuzzy.items() if k not in links}
    return order


def with_discogs_ids(http, dm, cands, ids, limit=4):
    """cands with the Discogs releases of ids (TOC-2: disc_id_discogs, in its order) that are not
    among them fetched and added (the first limit of them). A fetch or a release that fails
    leaves that one out, never the search's own candidates (a credentials failure is raised)."""
    have = {str(c.get("id")) for c in cands}
    out = list(cands)
    for rid in [x for x in ids if x not in have][:limit]:
        try:
            det = http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            if det:
                out.append(discogs_candidate(det, dm))
        except AuthError:
            raise
        except Exception:                # (one bad release: the others, and the search, stand)
            continue
    return out


def toc_discogs_order(album):
    """The Discogs releases the CUETools database links to your disc, and your tags link to,
    in the order they are fetched (TOC-2): CTDB's exact entries, then the tags' links, then
    CTDB's fuzzy ones by relevance, best first (each group by id: the same every run)."""
    fuzzy = album.get("toc_discogs_fuzzy") or {}
    toc = set(album.get("toc_discogs") or ())
    exact = {x for x in toc if x not in fuzzy}
    tags = set(album.get("tag_discogs_links") or ()) - exact
    num = lambda x: (int(x) if str(x).isdigit() else 0, str(x))  # noqa: E731
    return (sorted(exact, key=num) + sorted(tags, key=num)
            + sorted(toc - exact - tags, key=lambda x: (-fuzzy[x], num(x))))


def _discid_url(did, toc):
    return f"https://musicbrainz.org/ws/2/discid/{did}?toc={toc.replace(' ', '+')}&cdstubs=no&fmt=json"


def _discid_releases(data, did, exact, found, exact_found, media, toc=None, on=None):
    """Add the releases of a disc ID answer to found / exact_found / media (toc_releases), and
    to ON ({release: {toc: medium positions}}: which medium each TOC's disc ID is on, TOC-1)."""
    for r in (data or {}).get("releases", []):
        if r.get("id"):
            found.add(r["id"])
            if exact:
                exact_found.add(r["id"])     # this very disc ID is attached to it
                for m in r.get("media") or ():
                    if any(d.get("id") == did for d in m.get("discs") or ()) and m.get("position"):
                        media.setdefault(r["id"], set()).add(int(m["position"]))
                        if on is not None and toc:
                            on.setdefault(r["id"], {}).setdefault(toc, set()).add(int(m["position"]))


def retry_disc_ids(http, album):
    """Ask MusicBrainz once more for the disc IDs whose lookup failed (toc_releases), a single
    try each (no 503 retry ladder: by now the request pace has adapted, and a short burst
    has usually cleared). Only when every failed disc ID answers now are the answers used
    and the failure cleared; True then. False (nothing changed) otherwise."""
    fails = album.get("clue_failures") or {}
    discids = list(album.get("discids") or ())
    if "musicbrainz disc ID" not in fails or not any(e is None for _d, _t, e in discids):
        return False
    found = set(album.get("toc_releases") or ())
    exact_found = set(album.get("exact_toc_releases") or ())
    media = {k: set(v) for k, v in (album.get("exact_toc_media") or {}).items()}
    on = {k: {t: set(p) for t, p in v.items()} for k, v in (album.get("exact_toc_on") or {}).items()}
    answered = []
    for did, toc, exact in discids:
        if exact is not None:
            answered.append((did, toc, exact))
            continue
        try:
            if isinstance(http, Http):
                data = http.get_json(_discid_url(did, toc), "mb", attempts=1)
            else:
                data = http.get_json(_discid_url(did, toc), "mb")
        except _CLUE_ERRORS as exc:          # still failing: the album keeps its failure (retried)
            fails["musicbrainz disc ID"] = (_clue_error_text(exc), getattr(exc, "kind", "outage"))
            return False
        exact = bool(data and data.get("id") == did)
        answered.append((did, toc, exact))
        _discid_releases(data, did, exact, found, exact_found, media, toc, on)
    del fails["musicbrainz disc ID"]
    album.update(discids=answered, toc_releases=found, exact_toc_releases=exact_found, exact_toc_media=media,
                 exact_toc_on=on)
    return True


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


_CLUE_FAILED = {"ctdb": "CUETools DB lookup of the disc failed ({msg}); its MusicBrainz/Discogs links were not used",
                "musicbrainz disc ID": "MusicBrainz disc ID lookup failed ({msg}); the disc ID was not checked",
                "musicbrainz link lookup": "MusicBrainz lookup of the files' links or ISRCs failed ({msg}); "
                                           "their releases were not checked",
                "musicbrainz release group": "MusicBrainz listing of the album's other releases failed ({msg}); "
                                             "only the releases its search found were compared"}
# the lookups whose failure counts as MusicBrainz's (a source note: the album is retried)
MB_CLUES = ("musicbrainz disc ID", "musicbrainz link lookup", "musicbrainz release group")


def clue_failure_notes(album, provider_errors=None):
    """A note for each disc lookup that failed (toc_releases' "clue_failures"), so a failure
    is never read as "no release has this disc". CTDB is a clue: recorded as an outage in
    provider_errors, which engine._unresolved does not turn into a reason code; a
    MusicBrainz disc ID or link lookup failure counts as MusicBrainz's, as a failed search
    does (an error MusicBrainz's search already recorded is kept)."""
    notes = []
    for what, (msg, kind) in (album.get("clue_failures") or {}).items():
        notes.append(_CLUE_FAILED.get(what, what + " failed ({msg})").format(msg=msg))
        if provider_errors is None:
            continue
        if what in MB_CLUES:
            provider_errors.setdefault("musicbrainz", kind)
        elif what == "ctdb":
            provider_errors["ctdb"] = "outage"
    return notes


def cue_tocs(album_dir, infos):
    """Tables of contents from cue sheets: track starts from INDEX 01, the end
    from the length of the audio (per-track files are added up in order)."""
    out = []
    secs_by_name = {Path(p).name.casefold(): i["secs"] for p, i in infos if p is not None}
    track_secs = [i["secs"] for _p, i in infos]
    for cue in sorted(Path(album_dir).rglob("*.cue"), key=lambda p: _natural_key(str(p))):
        try:
            text = _read_log(cue)
        except OSError:
            continue
        files, current, starts = [], None, []
        for line in text.splitlines():
            m = re.match(r'\s*FILE\s+"?(.+?)"?\s+(WAVE|FLAC|MP3|AIFF|BINARY)?\s*$', line, re.I)
            if m:
                current = {"name": m.group(1), "tracks": []}
                files.append(current)
                continue
            m = re.match(r"\s*INDEX\s+01\s+(\d+):(\d+):(\d+)", line)
            if m and current is not None:
                current["tracks"].append(int(m.group(1)) * 4500 + int(m.group(2)) * 75 + int(m.group(3)))
        n = sum(len(f["tracks"]) for f in files)
        if not n or n > 99:
            continue
        pos, offsets = 0, []
        ok = True
        for k, f in enumerate(files):
            length = secs_by_name.get(Path(f["name"]).name.casefold())
            if length is None:
                # converted since (names changed): one file per track, in order
                length = track_secs[k] if len(files) == len(track_secs) else None
            if length is None and k < len(files) - 1:
                ok = False
                break
            offsets += [pos + s for s in f["tracks"]]
            if length is None:                         # single-file cue whose file is gone
                ok = False
                break
            pos += round(length * 75)
        if ok and offsets:
            toc = " ".join(str(x) for x in [1, len(offsets), pos + 150] + [o + 150 for o in offsets])
            if toc not in out:
                out.append(toc)
    return {i + 1: toc for i, toc in enumerate(out)}


def cue_fits(cue, infos):
    """Is this cue sheet of these files? True when every file it names is a file of the
    folder (the rip's own cue, an image's), or its tracks' lengths (from its INDEX lines, and
    the length of a file of the folder it names) fit one disc of the files, or it names some
    of their files but gives no length to compare; False when it gives lengths and they fit no
    disc (another edition's cue, a downloaded one); None when there is nothing to compare
    (no audio read, or nothing of it known): unverifiable. A track's length is taken each
    way a rip is split: the gap before the next track (INDEX 00) appended to it, left out,
    or prepended to the next track (the track then starts at its own INDEX 00 too). A hidden
    track before track 1 ripped to a file numbered 0 (htoa_file; the cue lists no track 0)
    is left out of the comparison, and fits when it is as long as track 1's pregap (its
    INDEX 01 less its INDEX 00)."""
    try:
        text = _read_log(cue)
    except OSError:
        return None
    secs_by_name = {Path(p).name.casefold(): i.get("secs") for p, i in infos if p is not None}
    files, current, pending_gap = [], None, None
    for line in text.splitlines():
        m = re.match(r'\s*FILE\s+"?(.+?)"?\s+(WAVE|FLAC|MP3|AIFF|BINARY)?\s*$', line, re.I)
        if m:
            current = {"name": m.group(1), "starts": [], "gaps": []}
            files.append(current)
            continue
        m = re.match(r"\s*INDEX\s+(00|01)\s+(\d+):(\d+):(\d+)", line)
        if m and current is not None:
            at = int(m.group(2)) * 4500 + int(m.group(3)) * 75 + int(m.group(4))
            if m.group(1) == "00":
                pending_gap = (current, at)
            else:
                current["starts"].append(at)
                current["gaps"].append(pending_gap[1] if pending_gap and pending_gap[0] is current else None)
                pending_gap = None
    if not files or not any(f["starts"] for f in files):
        return None
    if all(Path(f["name"]).name.casefold() in secs_by_name for f in files):
        return True                 # it names the folder's own files (an image and its cue)
    # [(lengths in seconds it may have)] per track, [] when unknown
    lengths, named = [], False
    for f in files:
        file_secs = secs_by_name.get(Path(f["name"]).name.casefold())
        named = named or file_secs is not None
        for k, start in enumerate(f["starts"]):
            own = f["gaps"][k]
            if k + 1 < len(f["starts"]):
                nxt = f["starts"][k + 1]
                gap = f["gaps"][k + 1]
                opts = {(nxt - start) / 75}
                if gap is not None:
                    opts.add((gap - start) / 75)
                    if own is not None:
                        opts.add((gap - own) / 75)            # gaps prepended
                lengths.append(opts)
            elif file_secs:
                lengths.append({file_secs - start / 75} | ({file_secs - own / 75} if own is not None else set()))
            else:
                lengths.append(set())
    # track 1's pregap in the cue (seconds), for a hidden track ripped to a file of its own
    first = next((f for f in files if f["starts"]), None)
    pregap = (first["starts"][0] - (first["gaps"][0] or 0)) / 75 if first else 0
    if not any(lengths):
        return True if named else None
    discs = {}
    for _p, i in infos:
        if i.get("secs"):
            discs.setdefault(i.get("disc_eff", 1), []).append(i)
    if not discs:
        return None

    def near(secs, options):
        return not options or any(abs(secs - o) <= 0.5 for o in options)
    for tracks in discs.values():
        hidden = htoa_file(tracks)
        if hidden is not None and len(tracks) == len(lengths) + 1:
            if pregap <= 0 or abs(hidden["secs"] - pregap) > 0.5:
                continue
            tracks = [i for i in tracks if i is not hidden]
        if len(tracks) == len(lengths):
            if all(near(i["secs"], opt) for i, opt in zip(tracks, lengths)):
                return True
        elif len(tracks) < len(lengths):
            nums = [i.get("num") or 0 for i in tracks]
            if (len(set(nums)) == len(nums) and all(1 <= n <= len(lengths) for n in nums)
                    and all(near(i["secs"], lengths[n - 1]) for i, n in zip(tracks, nums))):
                return True
    return False


def foreign_cues(album_dir, infos):
    """The names of the cue sheets in the folder that fit no disc of the files (cue_fits
    False): another edition's or a downloaded cue, whose CATALOG is no print of this copy."""
    return sorted({cue.name for cue in Path(album_dir).rglob("*.cue")
                   if not cue.name.startswith(".") and cue_fits(cue, infos) is False})


# --------------------------------------------------------------------------
# gnudb.org (freedb's successor): what someone once typed in for a disc with this
# table of contents. Free text, often wrong or for another pressing: a clue and a
# new title to search, never proof of a release.
# --------------------------------------------------------------------------
GNUDB_URL = "https://gnudb.gnudb.org/~cddb/cddb.cgi"
GNUDB_NOT_SET = requirements.notice("gnudb", state=requirements.NOT_SET)


def gnudb_problem():
    """Why gnudb lookups are off, or "" when a registered address is set up. A key file
    other users can read says so (and how to fix it: chmod 600), rather than asking for
    an address that is already there."""
    import credentials
    try:
        return "" if gnudb_user() else GNUDB_NOT_SET
    except credentials.CredentialError:
        return requirements.notice("gnudb", state=requirements.UNSAFE)


def _gnudb_ready():
    """True when a registered address is set up (a key file others can read is not)."""
    return not gnudb_problem()


def gnudb_user():
    """The e-mail address registered at gnudb.org: TAGMENDER_GNUDB_USER, else gnudb_user in
    TagMender's config folder (mode 600). "" when not set up. Raises
    credentials.CredentialError for a file other users can read."""
    import credentials
    return credentials.get("gnudb")


def cddb_discid(toc):
    """The CDDB (freedb/gnudb) disc ID of a table of contents ("1 N leadout off1 ... offN",
    frames with the 150-frame lead-in): the digit sum of each track's start second, the
    disc's playing time in seconds and the track count, as eight hex digits."""
    nums = [int(x) for x in toc.split()]
    count, leadout, offsets = nums[1], nums[2], nums[3:]
    digits = sum(sum(int(c) for c in str(off // 75)) for off in offsets)
    seconds = leadout // 75 - offsets[0] // 75
    return f"{((digits % 255) << 24) | (seconds << 8) | count:08x}"


def _gnudb_hello(user):
    """The CDDB "hello" words: the registered address as user + host, then TagMender."""
    name, _at, host = user.partition("@")
    return "+".join(q(x) for x in (name, host or "localhost", "TagMender", _VERSION))


def _gnudb_get(http, cmd, user):
    """One CDDB-over-HTTP command (protocol 6: UTF-8). Cached and spaced under "gnudb"; the
    cache key leaves the address out, so it never sits in the cache next to the answer."""
    url = f"{GNUDB_URL}?cmd={cmd}&hello={_gnudb_hello(user)}&proto=6"
    return http.get_text(url, "gnudb", key=f"{GNUDB_URL}?cmd={cmd}&proto=6") or ""


def _cddb_reply(body):
    """(status code, first line, the lines after it up to the closing ".")."""
    lines = body.replace("\r\n", "\n").split("\n")
    first = lines[0].strip() if lines else ""
    m = re.match(r"(\d{3})\s", first + " ")
    rest = []
    for line in lines[1:]:
        if line.strip() == ".":
            break
        rest.append(line)
    return (int(m.group(1)) if m else 0), first, rest


def _gnudb_answered(http):
    """gnudb gave a real answer (an entry, a match or none): its refusals so far are forgotten."""
    ok = getattr(http, "host_ok", None)
    if ok:
        ok("gnudb")


def _gnudb_refused(http, cmd, first):
    """Anything but an answer (bad hello, server busy): forgotten, so a later run asks again,
    and counted as a failure of the host, so an address gnudb does not accept pauses gnudb
    (three refusals, then 30 minutes) instead of asking for every album."""
    _forget(http, f"{GNUDB_URL}?cmd={cmd}&proto=6")
    failed = getattr(http, "host_failed", None)
    if failed:
        failed("gnudb")
    raise GnudbRefused(first)


def gnudb_matches(http, toc, user, exact=None):
    """[(category, disc ID)] gnudb holds for this table of contents (exact and fuzzy). exact:
    a set the (category, disc ID) of gnudb's exact matches are added to (its reply 200 or
    210; 211 is fuzzy) - gnudb files a disc whose ID another disc has under an ID of its
    own, so the ID alone does not say it."""
    nums = [int(x) for x in toc.split()]
    cmd = "+".join(["cddb", "query", cddb_discid(toc), str(nums[1])] + [str(x) for x in nums[3:]]
                   + [str(nums[2] // 75)])
    code, first, rest = _cddb_reply(_gnudb_get(http, cmd, user))
    if code not in (200, 202, 210, 211):
        _gnudb_refused(http, cmd, first)
    _gnudb_answered(http)
    if code == 202:                                    # no match
        return []
    rows = [first.split(None, 1)[1]] if code == 200 else rest
    out = []
    for row in rows:
        parts = row.split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{8}", parts[1]):
            out.append((parts[0].lower(), parts[1].lower()))
    if exact is not None and code in (200, 210):
        exact.update(out)
    return out


def parse_xmcd(text):
    """The fields of an xmcd entry: {"artist", "title", "year", "genre", "tracks": [titles],
    "offsets": [frames], "seconds": disc length}. A field may run over several lines."""
    fields, offsets, seconds, in_offsets = {}, [], 0, False
    for line in text.splitlines():
        if line.startswith("#"):
            body = line[1:].strip()
            if body.lower().startswith("track frame offsets"):
                in_offsets = True
            elif in_offsets and body.isdigit():
                offsets.append(int(body))
            else:
                in_offsets = False
                m = re.match(r"disc length:\s*(\d+)", body, re.I)
                if m:
                    seconds = int(m.group(1))
            continue
        key, eq, value = line.partition("=")
        if eq:
            fields[key.strip().upper()] = fields.get(key.strip().upper(), "") + value
    dtitle = fields.get("DTITLE", "").strip()
    artist, sep, title = dtitle.partition(" / ")
    if not sep:
        artist, title = dtitle, dtitle             # freedb's rule: one name is both
    tracks, i = [], 0
    while f"TTITLE{i}" in fields:
        tracks.append(fields[f"TTITLE{i}"].strip())
        i += 1
    year = fields.get("DYEAR", "").strip()
    return {"artist": artist.strip(), "title": title.strip(), "year": int(year) if year.isdigit() else None,
            "genre": fields.get("DGENRE", "").strip(), "tracks": tracks, "offsets": offsets, "seconds": seconds}


def gnudb_entry(http, category, discid, user):
    """The entry gnudb keeps under category + disc ID, or None."""
    cmd = f"cddb+read+{q(category)}+{discid}"
    code, first, rest = _cddb_reply(_gnudb_get(http, cmd, user))
    if code not in (210, 401):
        _gnudb_refused(http, cmd, first)
    _gnudb_answered(http)
    if code == 401:                                    # no such entry
        return None
    entry = parse_xmcd("\n".join(rest))
    entry.update(category=category, discid=discid)
    return entry


def gnudb_fits(toc, entry, cfg):
    """True when the entry has the disc's track count and every track length agrees (a
    fuzzy match can be another disc that only came close)."""
    nums = [int(x) for x in toc.split()]
    mine = nums[3:] + [nums[2]]
    theirs = entry["offsets"] + [entry["seconds"] * 75]
    if len(entry["offsets"]) != nums[1] or len(entry["tracks"]) != nums[1] or not entry["seconds"]:
        return False
    return all(mc.duration_ok((mine[k + 1] - mine[k]) / 75, (theirs[k + 1] - theirs[k]) / 75, cfg)
               for k in range(nums[1]))          # the last track too: it ends at the disc length


def gnudb_lookup(http, album, cfg, user, discs=2, per_disc=3):
    """The gnudb entries that fit the album's discs (the first two discs, three entries
    each at most): ([entry], [failure notes]). gnudb unreachable is noted, never raised."""
    found, seen = [], set()
    for disc in sorted(album.get("tocs") or {})[:discs]:
        toc = album["tocs"][disc]
        try:
            exact = set()
            rows = gnudb_matches(http, toc, user, exact)
            # (more exact entries than are read: a rival unread may disagree - none is exact)
            crowded = len(exact) > per_disc
            for category, discid in rows[:per_disc]:
                if (category, discid) in seen:
                    continue
                seen.add((category, discid))
                entry = gnudb_entry(http, category, discid, user)
                if entry and entry["title"] and gnudb_fits(toc, entry, cfg):
                    # (exact: gnudb's exact match for this table of contents, not a fuzzy one - GNU-1)
                    found.append(dict(entry, disc=disc, exact=(category, discid) in exact and not crowded))
        except AuthError:
            raise
        except GnudbRefused as exc:                    # it answered, but not with an entry
            if "unknown application" in exc.answer.lower():   # gnudb lists the apps it answers
                return found, ["gnudb refused the lookup: gnudb.org does not accept this version "
                               "of TagMender yet (it answers registered applications only); "
                               "carried on without it"]
            return found, [f"gnudb refused the lookup ({exc.answer}): check the e-mail address "
                           f"registered at gnudb.org (tagmender setup); carried on without it"]
        except Exception:
            return found, ["gnudb lookup failed (offline or unavailable); carried on without it"]
    return found, []


def gnudb_title(entry):
    """The album title without the disc number freedb users put in it ("Title (CD1)")."""
    return re.sub(r"\s*[\(\[]?\b(?:cd|disc|disk)\s*\d+[\)\]]?\s*$", "", entry["title"], flags=re.I).strip() \
        or entry["title"]


def gnudb_probe(album, entry):
    """The album searched under gnudb's artist and title (its year when the files have
    none). Only the title searches are new work; the files' own codes are not resent."""
    probe = dict(album, artist=entry["artist"] or album["artist"], title=gnudb_title(entry),
                 barcodes=set(), asins=[], catno_search=[], search_labels=[], label_catnos=[],
                 toc_releases=set(), link_releases=set(), isrc_releases=set(), tag_release_mb=set(),
                 toc_discogs=set(), tag_discogs_links=set(), tag_release_discogs=set())
    if not album.get("year") and entry.get("year"):
        probe["year"] = entry["year"]
    return probe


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


def gnudb_step(http, album, cfg, dm, mb_res, dg_res, final, text, args, use_mb, use_discogs, out,
               source_notes):
    """gnudb's step of `process`: when the album is still unsure and has a table of contents,
    what gnudb holds for its discs. A title or artist that differs from the files' is
    searched on MusicBrainz and Discogs; what comes back is scored against the files like
    any other candidate. The entries are kept in album["gnudb"] (their notes are made once
    the pick is final, by note_gnudb). Not set up (no registered address): skipped."""
    if (final["status"] == "auto" or not getattr(args, "use_gnudb", True) or not album.get("tocs")
            or not (use_mb or use_discogs)):
        return mb_res, dg_res, final
    if not _gnudb_ready():                             # not set up: the run's one note says so
        return mb_res, dg_res, final
    user = gnudb_user()
    entries, failed = gnudb_lookup(http, album, cfg, user)
    album["gnudb"] = entries
    notes = list(failed)
    searched = {_search_key(album["title"], album["artist"])}
    new_mb, new_dg = mb_res, dg_res
    for entry in entries:
        key = _search_key(gnudb_title(entry), entry["artist"] or album["artist"])
        if key in searched:
            continue
        searched.add(key)
        new_mb, new_dg, more, failures = probe_search(
            http, gnudb_probe(album, entry), "gnudb title", album, cfg, dm, new_mb, new_dg, text,
            use_mb, use_discogs, getattr(args, "provider_errors", None))
        notes += more
        source_notes.extend(failures)
    if notes:
        out["gnudb_notes"] = list(out.get("gnudb_notes") or []) + notes
    if new_mb is mb_res and new_dg is dg_res:
        return mb_res, dg_res, final
    return new_mb, new_dg, _combine(new_mb, new_dg, album=album)


def note_gnudb(out, album, final):
    """The gnudb entries as clues for whoever reviews the album, compared with the final
    pick's track titles; kept out of the match's own notes and `why` (never proof)."""
    entries = album.get("gnudb") or []
    if not entries:
        return
    out["gnudb"] = list(entries)                 # (GNU-1: the engine's web step may use them)
    cand = ((final or {}).get("best") or {}).get("cand")
    out["gnudb_notes"] = [gnudb_note(e, cand) for e in entries] + list(out.get("gnudb_notes") or [])


# --------------------------------------------------------------------------
# HTTP with rate limiting and a persistent cache
# --------------------------------------------------------------------------
class AuthError(RuntimeError):
    """Discogs rejected the token. Fatal: retrying cannot help."""


class ProviderUnavailable(RuntimeError):
    """A provider could not answer: kind is "rate_limited", "outage" or "invalid_response".
    Recorded per album; another provider may still identify it."""

    def __init__(self, host, kind, detail=""):
        super().__init__(f"{host} {kind.replace('_', ' ')}: {detail}")
        self.host, self.kind = host, kind


# What a disc lookup (a clue) can fail with besides ProviderUnavailable: an HTTP error
# Http re-raises (400, 403, 410), a connection reset or cut-short read, an SSL error while
# reading, an answer that is not UTF-8 or JSON. A failed clue is a note, never the album's
# error; anything else (KeyError, TypeError) is a bug and is raised.
_CLUE_ERRORS = (ProviderUnavailable, OSError, _HTTPException, ValueError)


def _clue_error_text(exc):
    return str(exc) if isinstance(exc, ProviderUnavailable) else f"{type(exc).__name__}: {exc}"


class GnudbRefused(ProviderUnavailable):
    """gnudb answered with a refusal (an address it does not accept, a busy server)
    instead of an entry; `answer` is its status line."""

    def __init__(self, answer):
        self.answer = answer[:80]
        super().__init__("gnudb", "outage", f"gnudb answered {self.answer!r}")


def check_discogs_token(token):
    """One uncached call so a bad token stops the run before any work is done."""
    req = urllib.request.Request(
        "https://api.discogs.com/oauth/identity",
        headers={"User-Agent": USER_AGENT, "Authorization": f"Discogs token={token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8")).get("username", "?")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AuthError(
                f"Discogs rejected the token (HTTP {e.code}).\n"
                "  - Create one at https://www.discogs.com/settings/developers -> 'Generate new token'\n"
                "  - Paste only the token itself, no quotes or the words 'token=':\n"
                "      export DISCOGS_TOKEN=abcdEFGH...\n"
                "  - The export only lasts for that terminal window.")
        raise
    except (urllib.error.URLError, TimeoutError):
        return None   # offline check inconclusive; real calls will retry


def post_cache_key(url, payload):
    """The cache key of a JSON POST: Http.post_json stores the answer under it, and web_search
    looks it up to know a Tavily search is free (one key, so the two cannot drift apart)."""
    return f"POST {url} {json.dumps(payload, sort_keys=True)}"


# One pace per host for the whole process (share_pace): every Http the app, the watcher and
# the command line make for their look-ups (engine.Engine, the app's search and versions
# sheet, match_albums' own run) takes the last-call times and the per-host locks from here,
# so two look-ups at once (a versions sheet open during a Look Up) never ask a host faster
# than its delay between them. (An Http made on its own keeps its own, as a test's does.)
_SHARED_LAST: dict = {}              # host (SAME_LIMIT name) -> when it was last asked
_SHARED_HOST_LOCKS: dict = {}        # host (SAME_LIMIT name) -> its lock, held across pacing and request
_HOST_LOCKS_GUARD = threading.Lock()


# SPD-3: Http's GETs go over a connection kept open per thread and site, so a look-up's tens
# of requests to MusicBrainz or Discogs do not each open a new one (name look-up, TCP, TLS:
# 0.3 s and more each, over a second where the IPv6 route is refused and IPv4 is tried after).
_REAL_URLOPEN = urllib.request.urlopen
_KEPT = threading.local()
# a kept connection the site closed while it was idle: asked again once on a new connection
_STALE_CONNECTION = (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError,
                     BrokenPipeError, ConnectionAbortedError)


class _KeptAnswer(io.BytesIO):
    """What urlopen's answer offers Http (read, status, headers, a with block)."""

    def __init__(self, data, status, headers, url):
        super().__init__(data)
        self.status, self.code, self.headers, self.url = status, status, headers, url

    def getcode(self):
        return self.status

    def geturl(self):
        return self.url


def ipv4_first(address, timeout=None, source_address=None, **_kw):
    """socket.create_connection with the site's IPv4 addresses tried first, then its IPv6 ones (NET-1,
    user 2026-12-02): where IPv6 is routed but refused - a router or firewall that drops it - every
    new connection otherwise lost a second or two on each IPv6 address before falling back
    (MusicBrainz 1.3 s, Discogs 2.1 s on the user's machine). The same errors as create_connection
    when no address answers."""
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    infos.sort(key=lambda i: i[0] != socket.AF_INET)
    err = None
    for family, kind, proto, _name, sockaddr in infos:
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            if timeout is not None:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            err = exc
            if sock is not None:
                sock.close()
    raise err if err is not None else OSError(f"getaddrinfo returned nothing for {host}")


def open_kept(req, timeout):
    """urllib.request.urlopen(req, timeout=timeout) for a plain GET, over this thread's kept
    connection to the site: the same answer, the same errors (HTTPError for a refusal, URLError
    for a network failure). A redirect, a request with a body, or urlopen replaced (a test's
    stand-in) goes through urlopen itself."""
    if urllib.request.urlopen is not _REAL_URLOPEN or req.data is not None or req.get_method() != "GET":
        return urllib.request.urlopen(req, timeout=timeout)
    u = urllib.parse.urlsplit(req.full_url)
    if u.scheme not in ("http", "https") or not u.netloc:
        return urllib.request.urlopen(req, timeout=timeout)
    conns = _KEPT.__dict__.setdefault("conns", {})
    key = (u.scheme, u.netloc, timeout)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    headers = dict(req.header_items())
    while True:
        conn = conns.pop(key, None)
        reused = conn is not None
        if conn is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = cls(u.netloc, timeout=timeout)
            conn._create_connection = ipv4_first            # (NET-1)
        try:
            conn.request("GET", path, headers=headers)
            r = conn.getresponse()
            data = r.read()
        except Exception as exc:
            conn.close()
            if reused and isinstance(exc, _STALE_CONNECTION):
                continue
            if isinstance(exc, (TimeoutError, http.client.HTTPException)) or not isinstance(exc, OSError):
                raise
            raise urllib.error.URLError(exc) from None   # (as urlopen: a network error)
        if r.will_close:
            conn.close()
        else:
            conns[key] = conn
        if 300 <= r.status < 400:
            return urllib.request.urlopen(req, timeout=timeout)   # (a redirect: urllib follows it)
        if not 200 <= r.status < 300:
            raise urllib.error.HTTPError(req.full_url, r.status, r.reason, r.headers, io.BytesIO(data))
        return _KeptAnswer(data, r.status, r.headers, req.full_url)


# The longest a Retry-After is waited out between two tries of one request: a server's (or a
# proxy's) hour is not sat through five times over; the request gives up as rate limited instead.
RETRY_AFTER_MAX = 300


def retry_after(headers, now=None):
    """The seconds a 429's or 503's Retry-After asks for (RFC 9110: whole seconds or an HTTP
    date), at most RETRY_AFTER_MAX; 0 when it is missing, unreadable or already past (the
    caller's own back-off then). Never raises: a header in another form is no reason for the
    request to fail as anything but rate limited or unavailable."""
    try:
        value = str((headers.get("Retry-After") if headers is not None else None) or "").strip()
    except Exception:
        return 0
    if not value:
        return 0
    try:
        secs = float(value)
    except ValueError:
        try:
            import email.utils
            when = email.utils.parsedate_to_datetime(value)
            secs = when.timestamp() - (time.time() if now is None else now)
        except (TypeError, ValueError, IndexError, OverflowError):
            return 0
    if secs != secs or secs <= 0:        # (NaN, negative, now)
        return 0
    return min(float(RETRY_AFTER_MAX), secs)


class _PaceLog:
    """SPD-12: what a host's requests did, written to the log once a minute while it is asked:
    requests started, their answers (ok, not found, 503/429, network errors), the gap between
    starts and the slowest answer - so a slow look-up shows whether the database or the pacing
    held it back. Never a URL, never a token."""
    EVERY = 60.0

    def __init__(self):
        self.lock = threading.Lock()
        self.by = {}

    def note(self, host, what, secs=0.0, gap=0.0):
        line = None
        with self.lock:
            now = time.time()
            c = self.by.setdefault(host, {"since": now, "started": 0, "ok": 0, "not found": 0, "busy": 0,
                                          "failed": 0, "slowest": 0.0, "gap": 0.0})
            c[what] = c.get(what, 0) + 1
            c["slowest"] = max(c["slowest"], secs)
            c["gap"] = max(c["gap"], gap)
            if now - c["since"] >= self.EVERY:
                took = max(1.0, now - c["since"])
                line = (f"pace {host}: {took:.0f} s: {c['started']} started ({c['started'] / took * 60:.0f}/min), "
                        f"{c['ok']} ok, {c['not found']} not found, {c['busy']} busy (503/429), {c['failed']} failed; "
                        f"gap between starts {c['gap']:.2f} s, slowest answer {c['slowest']:.1f} s")
                del self.by[host]
        if line:
            import logging
            logging.getLogger("tagmender.http").info(line)


_PACE_LOG = _PaceLog()


def _pace_file(limit) -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "tagmender" / f"pace-{limit}"


def _shared_slot(limit, slot, delay) -> float:
    """SPD-11: SLOT, or later - DELAY after the last start any TagMender process took for host
    LIMIT (a small file, locked while read and written). Unreadable: SLOT as it is."""
    if os.environ.get("TAGMENDER_PACE_ALONE"):          # (tests: their clocks are their own)
        return slot
    try:
        import fcntl
        p = _pace_file(limit)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                fh.seek(0)
                try:
                    prev = float(fh.read().strip() or 0)
                except ValueError:
                    prev = 0.0
                if prev - time.time() > 60:               # (a clock set back: not waited out)
                    prev = 0.0
                slot = max(slot, prev + delay)
                fh.seek(0)
                fh.truncate()
                fh.write(repr(slot))
                fh.flush()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    except (OSError, ImportError):
        pass
    return slot


def share_pace(http):
    """`http` (an Http) pacing its requests with every other shared Http of this process:
    their last-call times and per-host locks are the process's (_SHARED_LAST,
    _SHARED_HOST_LOCKS). Its thread clones share them too. Returns http."""
    http.last = _SHARED_LAST
    http._host_locks = _SHARED_HOST_LOCKS
    return http


class Http:
    def __init__(self, db, cfg, discogs_token):
        self.db, self.cfg, self.token = db, cfg, discogs_token
        self.last = {}
        db.execute("CREATE TABLE IF NOT EXISTS http_cache (url TEXT PRIMARY KEY, body TEXT)")
        cols = [r[1] for r in db.execute("PRAGMA table_info(http_cache)")]
        if "ts" not in cols:                              # when each answer was fetched
            db.execute("ALTER TABLE http_cache ADD COLUMN ts REAL DEFAULT 0")
            db.commit()
        # each host's last outcome, kept across runs for `doctor` (never a URL or a token)
        db.execute("CREATE TABLE IF NOT EXISTS provider_health (host TEXT PRIMARY KEY, fails INT, "
                   "last_error TEXT, last_fail REAL, last_ok REAL)")
        db.commit()
        # (answers cached by an older version under a URL holding the AcoustID application key:
        # the key is a credential and never stays in the cache)
        # (looked for first, so an ordinary start never takes the write lock; a DELETE that
        # matched nothing would leave its transaction open and hold every other Engine back)
        old = "url LIKE 'https://api.acoustid.org/%client=%'"
        try:
            if db.execute(f"SELECT 1 FROM http_cache WHERE {old} LIMIT 1").fetchone():
                db.execute(f"DELETE FROM http_cache WHERE {old}")
        except sqlite3.Error:
            pass
        finally:
            if db.in_transaction:
                try:
                    db.commit()
                except sqlite3.Error:
                    db.rollback()
        self.max_age = None
        self.run_failures, self.run_ok, self.run_errors = Counter(), set(), {}
        # (LOC-1: the run's MusicBrainz answers from local data, shared with the clones)
        self.mb_local_stats = {"answers": 0, "dump": "", "lock": threading.Lock()}
        self._mb_base = max(1.0, float(cfg.get("mb_delay") or 1.0))  # mb_delay recovers toward this

    def _health(self, host, error=None):
        """Record a live call's outcome: error=None for an answer, else what went wrong
        (the network's reason, e.g. an SSL hostname mismatch)."""
        try:
            if error is None:
                getattr(self, "run_ok", set()).add(host)
                self.db.execute("INSERT INTO provider_health (host, fails, last_error, last_fail, last_ok) "
                                "VALUES (?, 0, '', 0, ?) ON CONFLICT(host) DO UPDATE SET fails=0, last_ok=?",
                                (host, time.time(), time.time()))
            else:
                error = str(error)[:200]
                if hasattr(self, "run_failures"):
                    self.run_failures[host] += 1
                    self.run_errors[host] = error
                self.db.execute("INSERT INTO provider_health (host, fails, last_error, last_fail, last_ok) "
                                "VALUES (?, 1, ?, ?, 0) ON CONFLICT(host) DO UPDATE SET fails=fails+1, "
                                "last_error=?, last_fail=?", (host, error, time.time(), error, time.time()))
            self.db.commit()
        except Exception:      # (an old cache file, a locked db) a record never stops a lookup
            pass

    # Query parameters that are credentials, per host: left out of the cache key (cache_key)
    CREDENTIAL_PARAMS = {"acoustid": ("client",)}

    def cache_key(self, url, host):
        """The cache key of a GET: its URL, without a credential the host takes in the query
        (AcoustID's application key, client=), which must never be stored in the cache."""
        names = self.CREDENTIAL_PARAMS.get(host)
        if not names or "?" not in url:
            return url
        base, query = url.split("?", 1)
        kept = [p for p in query.split("&") if p.split("=", 1)[0] not in names]
        return base + ("?" + "&".join(kept) if kept else "")

    def get_json(self, url, host, attempts=None):
        body = self.get_text(url, host, attempts=attempts)
        if body is None:
            return None
        try:
            data = json.loads(body)
        except ValueError:
            self.db.execute("DELETE FROM http_cache WHERE url=?", (self.cache_key(url, host),))
            self.db.commit()
            raise ProviderUnavailable(host, "invalid_response", f"not JSON from {url.split('?')[0]}") from None
        error = data.get("error") if host == "deezer" and isinstance(data, dict) else None
        if error:
            # Deezer answers every error with HTTP 200 (deezer_upc_album): only "no data" (800) is
            # an answer; a quota (4) or busy (700) reply is not kept as "no results"
            code_no = error.get("code") if isinstance(error, dict) else None
            if code_no != DEEZER_NO_DATA:
                self.db.execute("DELETE FROM http_cache WHERE url=?", (self.cache_key(url, host),))
                self.db.commit()
                raise ProviderUnavailable(host, "rate_limited" if code_no == 4 else "outage",
                                          f"Deezer error {code_no}")
        return data

    # Hosts that only add evidence (the web search of an investigation): asked once with a
    # short timeout, and left alone for a while after failing, so an unreachable search
    # engine cannot hold every album up for minutes (6 retries x 60 s per query).
    OPTIONAL_HOSTS = {"mojeek": (1, 20, 3, 1800),        # attempts, timeout s, failures, pause s: the
                                                         # optional web search engines
                      "marginalia": (1, 20, 3, 1800),
                      "tavily": (1, 30, 3, 1800),
                      "deezer-upc": (1, 20, 3, 1800),    # the shops' barcode lookups
                      "itunes-upc": (1, 20, 3, 1800),
                      "gnudb": (1, 20, 3, 1800),         # a clue from a disc's TOC
                      "deezer": (2, 20, 3, 1800),        # the web fallback (and Deezer's track and ISRC leads)
                      "itunes": (1, 20, 3, 1800),
                      "bandcamp": (1, 20, 3, 1800),
                      "wikipedia": (1, 20, 3, 1800),
                      "ctdb": (2, 20, 3, 1800)}          # likewise: CUETools DB's links from the TOC
    # Seconds between requests to a host with its own limit (iTunes: about 20 a minute)
    # (mb and discogs have their own settings, mb_delay and discogs_delay; any other host: 1 s)
    HOST_DELAYS = {"itunes": 3.0, "itunes-upc": 3.0, "gnudb": 2.0, "deezer": 0.2, "deezer-upc": 0.2,
                   "acoustid": 0.4, "wikipedia": 0.5, "ctdb": 1.0, "bandcamp": 1.0,
                   # SPD-15: LRCLIB (no limit of its own) asked once a track: 1 s each was a 27-track
                   # album's 27 s, more than its whole matching
                   "lrclib": 0.25}
    # Hosts that are one service under two names: their requests are spaced as one
    SAME_LIMIT = {"itunes-upc": "itunes", "deezer-upc": "deezer"}
    # Hosts that can answer with a refusal (gnudb: an address it does not accept): a reply
    # is not yet a success, so their failures are cleared by the caller (host_ok) once the
    # reply is read as a real answer
    ANSWER_CHECKED = {"gnudb"}

    def host_down(self, host):
        down = getattr(self, "down", None) or {}
        return down.get(host, (0, 0))[1] > time.time()

    def host_ok(self, host):
        """The host gave a real answer: its failures so far are forgotten."""
        (getattr(self, "down", None) or {}).pop(host, None)

    def host_failed(self, host):
        down = getattr(self, "down", None)
        if down is None:
            down = self.down = {}
        _a, _t, max_fail, pause_s = self.OPTIONAL_HOSTS[host]
        fails = down.get(host, (0, 0))[0] + 1
        until = time.time() + pause_s if fails >= max_fail else 0
        down[host] = (0 if until else fails, until)
        if until:
            _tell(f"    {host} failed {max_fail} times in a row (unreachable or refusing), "
                  f"not asked again for {pause_s // 60} minutes")

    def post_json(self, url, payload, host, headers=None):
        """A JSON POST (Tavily), cached by URL and body; never retried (an optional host).
        Credentials go in `headers` only, so they are never part of the cache key."""
        body = json.dumps(payload, sort_keys=True)
        key = post_cache_key(url, payload)
        row = self.db.execute("SELECT body FROM http_cache WHERE url=?", (key,)).fetchone()
        if row:
            return json.loads(row[0])
        if self.host_down(host):
            raise ProviderUnavailable(host, "outage", "skipped: failed repeatedly, trying again later")
        _a, timeout, _f, _p = self.OPTIONAL_HOSTS.get(host, (1, 30, 3, 1800))
        req = urllib.request.Request(url, data=body.encode(), method="POST",
                                     headers=dict({"User-Agent": USER_AGENT, "Content-Type": "application/json",
                                                   "Accept": "application/json"}, **(headers or {})))
        try:
            with stagetimes.stage(stagetimes.provider_of(host)), urllib.request.urlopen(req, timeout=timeout) as r:
                text = r.read().decode("utf-8")
            data = json.loads(text)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            if host in self.OPTIONAL_HOSTS:
                self.host_failed(host)
            self._health(host, f"{type(exc).__name__}: {getattr(exc, 'reason', '') or exc}")
            raise ProviderUnavailable(host, "outage", f"{type(exc).__name__}") from None
        (getattr(self, "down", None) or {}).pop(host, None)
        self._health(host)
        self.db.execute("INSERT OR REPLACE INTO http_cache (url, body, ts) VALUES (?,?,?)", (key, text, time.time()))
        self.db.commit()
        return data

    # MusicBrainz and Discogs: after a request gave up because the host does not answer
    # (kind "outage": every attempt a network error or a 5xx that is no request to slow
    # down), the host's requests that miss the cache fail at once for BREAKER_S seconds,
    # instead of each sitting through its own 6-try ladder (about 10 minutes); then one real
    # request is the trial. Never after "rate_limited": that is the host asking us to slow
    # down, which the pacing does. A request skipped so is still that provider's outage:
    # the album is an error, retried later, never a no match.
    BREAKER_HOSTS = ("mb", "discogs")
    BREAKER_S = 300

    def _breaker(self):
        """(state, lock): state is {host: [open until, trial request under way]}."""
        lock = self.__dict__.get("_breaker_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_breaker_lock", threading.Lock())
        return self.__dict__.setdefault("_breaker_state", {}), lock

    def _breaker_gate(self, host):
        """Raise ProviderUnavailable while the host's breaker is open; True when this request
        is the one trial after the window (asked once), False for an ordinary request."""
        if host not in self.BREAKER_HOSTS:
            return False
        state, lock = self._breaker()
        with lock:
            st = state.get(host)
            if not st:
                return False
            until, trial = st
            if until > time.time() or trial:          # (another thread is making the trial)
                left = max(0, int(until - time.time()))
                raise ProviderUnavailable(host, "outage", "skipped: it gave up on an earlier request; "
                                          + (f"asked again in {left} s" if left else "a trial request is under way"))
            st[1] = True
            return True

    def _breaker_trip(self, host):
        if host not in self.BREAKER_HOSTS:
            return
        state, lock = self._breaker()
        with lock:
            state[host] = [time.time() + self.BREAKER_S, False]
        _tell(f"    {host} is not answering: its uncached requests are skipped for "
              f"{self.BREAKER_S // 60} minutes, then tried again")

    def _breaker_trial_done(self, host):
        """The trial request finished: closed, unless it gave up again (re-tripped)."""
        state, lock = self._breaker()
        with lock:
            st = state.get(host)
            if st and st[0] <= time.time():
                del state[host]
            elif st:
                st[1] = False

    def get_text(self, url, host, key=None, headers=None, attempts=None):
        """The answer to a GET, cached under `key` (default: the URL; a key lets what must not
        be stored, such as gnudb's registered address, stay out of the cache). `headers` are
        sent as well (an API key), never part of the cache key. attempts: at most this many
        tries (a single-try re-ask) instead of the host's own number."""
        key = key or self.cache_key(url, host)
        self._check_stop(host)
        row = self.db.execute("SELECT body, ts FROM http_cache WHERE url=?", (key,)).fetchone()
        if row and not (self.max_age and time.time() - float(row[1] or 0) > self.max_age):
            if host == "mb":                             # (LOC-1: a saved answer older than the dump)
                local = self._mb_local(url, float(row[1] or 0))
                if local is not None:
                    return local
            return row[0]
        if host == "mb" and self._missing(key):
            return None                                  # (SPD-10: MusicBrainz said none, today)
        if host == "mb" and not row:                     # (LOC-1; a saved answer too old: asked live)
            local = self._mb_local(url, None)
            if local is not None:
                return local
        try:
            trial = self._breaker_gate(host)
            try:
                return self._fetch(url, host, key, headers, 1 if trial else attempts, trial)
            finally:
                if trial:
                    self._breaker_trial_done(host)
        except ProviderUnavailable as exc:
            # (LOC-1: MusicBrainz busy or down - no verdict, ARCHITECTURE_V2 1b item 6: a dump
            # older than the refresh window, or than nothing saved newer, still answers)
            if host == "mb" and exc.kind in self.MB_LOCAL_FALLBACK:
                local = self._mb_local(url, float(row[1] or 0) if row else None, fallback=True)
                if local is not None:
                    return local
            raise

    # LOC-1 (mb_local.py): MusicBrainz answered from the local data built from its dump, before
    # the network - not kept in http_cache, no pacing slot, never the host's health or busy
    # state, never an http_missing "none" (a local miss is not MusicBrainz's). A saved answer
    # newer than the dump wins; a saved answer older than --recheck-days (max_age) is asked live.
    # The dump is itself a saved answer of its date: older than max_age, the network is asked
    # first and the dump answers only when MusicBrainz is busy or down (MB_LOCAL_FALLBACK).
    # Off with TAGMENDER_NO_MB_LOCAL=1 or network.musicbrainz_local false.
    MB_LOCAL_FALLBACK = ("outage", "rate_limited", "invalid_response")

    def _mb_local_info(self, fallback=False):
        """(mb_local, dump info) when the local data may answer now, else None: none there,
        switched off, a stand-in Http answering by itself (a replay), or - unless FALLBACK -
        a dump older than max_age."""
        if type(self).get_text is not Http.get_text:
            return None
        import mb_local
        info = mb_local.dump_info()
        max_age = getattr(self, "max_age", None)
        if info is None or (not fallback and max_age and time.time() - info[0] > max_age):
            return None
        return mb_local, info

    def _mb_local(self, url, saved_ts, fallback=False):
        """The local answer to URL, or None (none there, switched off, too old - see
        _mb_local_info - or SAVED_TS - the time of the answer in the cache - newer than the
        dump). FALLBACK: MusicBrainz did not answer (said in the album's notes)."""
        try:
            got = self._mb_local_info(fallback)
            if got is None or (saved_ts is not None and saved_ts >= got[1][0]):
                return None
            mb_local, info = got
            text = mb_local.answer(url, fallback=fallback)
        except Exception:                   # noqa: BLE001 - the data unreadable: the network
            return None
        if text is not None:
            stats = self.__dict__.setdefault("mb_local_stats", {"answers": 0, "dump": "",
                                                                "lock": threading.Lock()})
            with stats["lock"]:
                stats["answers"] += 1
                stats["dump"] = info[1]
                if fallback:
                    stats["fallbacks"] = stats.get("fallbacks", 0) + 1
        return text

    def mb_local_has(self, url) -> bool:
        """LOC-1: would get_text answer URL locally (nothing saved for it), before the network?"""
        try:
            got = self._mb_local_info()
            return got is not None and got[0].has(url)
        except Exception:                   # noqa: BLE001
            return False

    # A clone for one more thread (thread_clone): it shares the pacing (last request times),
    # the down/breaker state and the run's health records with the Http it came from, and has
    # its own SQLite connection to the same cache. A host's live requests are taken one at a
    # time across the clones (_host_lock), so a host's limit is never multiplied.
    MISSING_AGE = 24 * 3600.0           # (SPD-10: a MusicBrainz "not found" trusted this long)
    PACE_SHARED = ("mb", "discogs")     # (SPD-11: hosts paced with the other TagMender processes)

    def _missing(self, key, now=None):
        """SPD-10: MusicBrainz answered "not found" for KEY within MISSING_AGE (now given: it
        just did - remembered). A disc ID or ISRC nobody submitted was asked again each look-up."""
        try:
            self.db.execute("CREATE TABLE IF NOT EXISTS http_missing (url TEXT PRIMARY KEY, ts REAL)")
            if now is not None:
                self.db.execute("INSERT OR REPLACE INTO http_missing (url, ts) VALUES (?,?)", (key, now))
                self.db.commit()
                return True
            row = self.db.execute("SELECT ts FROM http_missing WHERE url=?", (key,)).fetchone()
        except sqlite3.Error:
            return False
        return bool(row) and 0 <= time.time() - float(row[0] or 0) <= self.MISSING_AGE

    def _reserve(self, limit, delay) -> float:
        """SPD-9: the next start for host LIMIT, DELAY after the one before (this process's
        requests, and SPD-11: the other TagMender processes' - the watcher and the app each kept
        their own pace, together too fast, and MusicBrainz answered 503); the seconds to wait
        for it. The lock is held only while the start is taken."""
        with self._host_lock(limit):
            now = time.time()
            slot = max(now, self.last.get(limit, 0) + delay)
            if limit in self.PACE_SHARED:
                slot = _shared_slot(limit, slot, delay)
            self.last[limit] = slot
        return slot - now

    def _host_lock(self, host):
        with _HOST_LOCKS_GUARD:
            locks = self.__dict__.setdefault("_host_locks", {})
            return locks.setdefault(self.SAME_LIMIT.get(host, host), threading.RLock())

    def _pause(self, seconds):
        """Sleep, but a clone whose look-up was given up (_stop) wakes at once and raises."""
        stop = self.__dict__.get("_stop")
        if stop is None:
            time.sleep(seconds)
            return
        stop.wait(max(0.0, seconds))

    def _check_stop(self, host):
        stop = self.__dict__.get("_stop")
        if stop is not None and stop.is_set():
            raise ProviderUnavailable(host, "outage", "stopped: the look-up was given up")

    def thread_clone(self):
        """A shallow clone of this Http for one worker thread (see _host_lock), or None when
        this one cannot be cloned safely: its cache is not a file another connection can open,
        or its requests are wrapped on the instance (a test's stand-in). Close it with its
        close_clone() on any thread once the worker is done."""
        if any(k in self.__dict__ for k in ("get_text", "get_json", "post_json", "_fetch")):
            return None
        try:
            files = [r[2] for r in self.db.execute("PRAGMA database_list") if r[1] == "main"]
        except Exception:
            return None
        path = files[0] if files else ""
        if not path:                                   # an in-memory cache: nothing to share
            return None
        if getattr(self.db, "in_transaction", False):  # (its writes would wait for this one)
            return None
        # the state every clone shares, made now (each is created lazily otherwise)
        self._breaker()
        with _HOST_LOCKS_GUARD:
            self.__dict__.setdefault("_host_locks", {})
        with self._breaker()[1]:
            if getattr(self, "down", None) is None:
                self.down = {}
        clone = copy.copy(self)
        # own connection (journal_mode delete: a writer waits for the other, up to 60 s)
        clone.db = sqlite3.connect(path, timeout=60, check_same_thread=False)
        clone._stop = threading.Event()
        return clone

    def close_clone(self):
        try:
            self.db.close()
        except Exception:
            pass

    def _fetch(self, url, host, key, extra, at_most, trial):
        """_fetch_paced, the host's live requests one at a time across this Http's clones (and,
        shared, every Http of the process: share_pace). A clone whose look-up is given up while
        it waits for the host stops waiting."""
        # SPD-9: the host's lock is held only to take the request's start (_reserve), never
        # through the request: a 1.5 s answer held every other album's request back 1.5 s, and
        # MusicBrainz ran at a fifth of its rate. Starts stay DELAY apart, as before.
        with stagetimes.stage(stagetimes.provider_of(host)):
            return self._fetch_paced(url, host, key, extra, at_most, trial)

    def _fetch_paced(self, url, host, key, extra, at_most, trial):
        """get_text's live request, with the host's retries (at_most: fewer)."""
        attempts, timeout, max_fail, pause_s = self.OPTIONAL_HOSTS.get(host, (6, 60, 0, 0))
        # only the host's full ladder (or the breaker's own trial) giving up shows the host is
        # down; a single-try re-ask (retry_disc_ids) failing once does not open the breaker
        full_ladder = trial or not at_most or at_most >= attempts
        if at_most:
            attempts = max(1, min(attempts, at_most))
        down = getattr(self, "down", None)
        if down is None:
            down = self.down = {}
        if host in self.OPTIONAL_HOSTS and down.get(host, (0, 0))[1] > time.time():
            raise ProviderUnavailable(host, "outage", "skipped: failed repeatedly, trying again later")
        if host == "mb":
            delay = self.cfg["mb_delay"]
        elif host == "discogs":
            delay = self.cfg["discogs_delay"]
        else:
            delay = self.HOST_DELAYS.get(host, 1.0)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if host == "discogs":
            headers["Authorization"] = f"Discogs token={self.token}"
        headers.update(extra or {})
        last_kind, last_err = "outage", ""
        limit = self.SAME_LIMIT.get(host, host)
        for attempt in range(attempts):
            if attempt:
                self._check_stop(host)                   # (a clone whose look-up was given up)
            wait = self._reserve(limit, delay)
            _PACE_LOG.note(limit, "started", gap=delay)
            if wait > 0:
                with stagetimes.stage(stagetimes.provider_of(host) + " queue"):
                    self._pause(wait)
                self._check_stop(host)
            try:
                asked = time.time()
                with open_kept(urllib.request.Request(url, headers=headers), timeout) as r:
                    body = r.read().decode("utf-8")
                _PACE_LOG.note(limit, "ok", time.time() - asked)
                if host not in self.ANSWER_CHECKED:
                    down.pop(host, None)
                if host == "mb":                           # every answer wears the 503 slow-down off
                    # (SPD-13: a little each answer, not after 5 in a row - with MusicBrainz shedding
                    # a fifth of requests whatever the pace, 5 in a row seldom came and a run sat at
                    # its slowest for hours: 20 requests a minute, a fifth of them still 503)
                    base = getattr(self, "_mb_base", 1.0)
                    if self.cfg["mb_delay"] > base:
                        self.cfg["mb_delay"] = max(base, self.cfg["mb_delay"] * MB_EASE)
                self._health(host)
                self.db.execute("INSERT OR REPLACE INTO http_cache (url, body, ts) VALUES (?,?,?)",
                                (key, body, time.time()))
                self.db.commit()
                return body
            except urllib.error.HTTPError as e:
                _PACE_LOG.note(limit, "not found" if e.code == 404 else "busy" if e.code in (429, 503) else "failed")
                if e.code == 404:
                    self._health(host)                     # an answer: there is no such thing
                    if host == "mb":
                        self._missing(key, time.time())
                    return None
                if e.code in (401, 403) and host == "discogs":
                    raise AuthError("Discogs rejected the token (HTTP %d)" % e.code)
                if e.code in (429, 500, 502, 503, 504):
                    last_err = f"HTTP {e.code}"
                    last_kind = "rate_limited" if e.code == 429 or (host == "mb" and e.code == 503) else "outage"
                    if host == "mb" and e.code == 503:
                        # MusicBrainz answers 503 when requests come too fast:
                        # slow down for the rest of the run, and retry soon.
                        self.cfg["mb_delay"] = min(max(MB_SLOWEST, getattr(self, "_mb_base", 1.0)),
                                                   self.cfg["mb_delay"] * 1.2)
                        delay = self.cfg["mb_delay"]
                        pause = retry_after(e.headers) or 3 * (attempt + 1)
                    else:
                        pause = retry_after(e.headers) or 15 * (attempt + 1)
                    pause += random.uniform(0, 1)                   # jitter: parallel runs do not retry in step
                    if attempt == attempts - 1:
                        # giving up: no sleep now, but the host's next request still waits the
                        # pause out (the pacing wait is delay - (now - last))
                        with self._host_lock(host):
                            self.last[limit] = max(self.last.get(limit, 0), time.time() + pause - delay)
                        break
                    _tell(f"    {host} HTTP {e.code}, waiting {pause:.0f}s")
                    stagetimes.back_off(stagetimes.provider_of(host), pause)   # (the app shows the wait)
                    with stagetimes.stage(stagetimes.provider_of(host) + " back-off"):
                        self._pause(pause)                  # (a given-up clone: stops at once)
                    continue
                # another refusal (400, 403, 410): no retry, but the failure is recorded
                # so outage_notes and doctor see it and an optional host backs off
                self._health(host, f"HTTP {e.code}")
                if host in self.OPTIONAL_HOSTS:
                    self.host_failed(host)
                raise
            except (urllib.error.URLError, TimeoutError) as e:
                _PACE_LOG.note(limit, "failed")
                last_err = f"{type(e).__name__}: {getattr(e, 'reason', '') or e}"
                if attempt == attempts - 1:
                    break                                   # giving up: no sleep first
                _tell(f"    {host} network error {e}, retrying")
                pause = 10 * (attempt + 1) + random.uniform(0, 1)
                stagetimes.back_off(stagetimes.provider_of(host), pause)       # (the app shows the wait)
                with stagetimes.stage(stagetimes.provider_of(host) + " back-off"):
                    self._pause(pause)
            except (OSError, _HTTPException, ValueError) as e:
                # a broken answer (connection reset, incomplete read, SSL error, not UTF-8)
                last_err = f"{type(e).__name__}: {e}"
                # EVI-10: a cut-off answer from a database itself (a large box's release page
                # read in part, a reset connection) is asked again, twice: one broken read must
                # not leave a release your files name unfetched. (Not text that is not UTF-8:
                # asked again, it comes back the same.)
                if (host not in self.OPTIONAL_HOSTS and not isinstance(e, ValueError)
                        and attempt < min(2, attempts - 1)):
                    _tell(f"    {host} broken answer ({type(e).__name__}), asking again")
                    self._pause(2 * (attempt + 1) + random.uniform(0, 1))
                    continue
                if host in self.OPTIONAL_HOSTS:
                    self.host_failed(host)
                if trial:                                   # the trial got no answer: open again
                    self._breaker_trip(host)
                self._health(host, last_err)
                raise ProviderUnavailable(host, "outage", f"giving up on {url.split('?')[0]}"
                                          f" ({last_err})") from None
        if host in self.OPTIONAL_HOSTS:
            self.host_failed(host)
        if last_kind == "outage" and full_ladder:           # (never "rate_limited")
            self._breaker_trip(host)
        self._health(host, last_err or last_kind)
        raise ProviderUnavailable(host, last_kind, f"giving up on {url.split('?')[0]}"
                                  + (f" ({last_err})" if last_err else ""))


def outage_notes(http):
    """{host: note} for every host whose every live call failed this run (Http's
    run_failures / run_ok): a host down for the whole run, or a bad hostname, would
    otherwise show only as missing evidence (engine's provider_notes, validate's notes)."""
    fails, ok = getattr(http, "run_failures", None) or {}, getattr(http, "run_ok", None) or set()
    errs = getattr(http, "run_errors", None) or {}
    out = {h: f"outage: every {h} call failed this run ({n}x, last: {errs.get(h, '?')})"
           for h, n in fails.items() if n and h not in ok}
    local = getattr(http, "mb_local_stats", None)
    if isinstance(local, dict) and local.get("answers"):      # (LOC-1: the run's count, said once)
        out["musicbrainz (local)"] = (f"{local['answers']} answers from the local MusicBrainz data "
                                      f"(dump {local.get('dump') or '?'})")
    return out


def q(s):
    return urllib.parse.quote(str(s))


# --------------------------------------------------------------------------
# MusicBrainz
# --------------------------------------------------------------------------
def mb_credit(rel):
    """The credit as printed on the release ("credited as" names)."""
    return "".join(a.get("name", "") + a.get("joinphrase", "")
                   for a in rel.get("artist-credit", []) if isinstance(a, dict))


def mb_canonical_artists(rel):
    """The artists' own MusicBrainz names, one per artist - the list Picard
    exposes as %_albumartists% and the plugin writes one name per artist."""
    return "; ".join((a.get("artist") or {}).get("name") or a.get("name", "")
                     for a in rel.get("artist-credit", []) if isinstance(a, dict))


_MB_DISCOGS_RE = re.compile(r"discogs\.com/(?:[a-zA-Z-]+/)?release/(\d+)", re.I)
_MB_MASTER_RE = re.compile(r"discogs\.com/(?:[a-zA-Z-]+/)?master/(\d+)", re.I)


def mb_group_master(group):
    """The one Discogs MASTER id a MusicBrainz release group links (its discogs.com/master/N
    URL relationship), when the group's relationships were fetched; "" when none, or several
    (a group linked to two duplicate masters: neither is known to be the album's)."""
    found = {m.group(1) for r in (group or {}).get("relations") or [] if r.get("target-type") in (None, "url")
             for m in [_MB_MASTER_RE.search(str((r.get("url") or {}).get("resource") or ""))] if m}
    return found.pop() if len(found) == 1 else ""


def mb_group_types(group):
    """A release group's primary and secondary types ("Album", "Compilation"), as Picard
    compares them with your preferred release types; [] when the group was not fetched."""
    group = group or {}
    return [str(t).strip() for t in [group.get("primary-type"), *(group.get("secondary-types") or [])]
            if t and str(t).strip()]


def mb_linked_discogs_ids(rel):
    """Every Discogs RELEASE id MusicBrainz links this release to, in the order listed
    (several when Discogs lists the pressing twice). Master links are ignored: a master is
    the work, not a pressing. match_core.same_pressing reads them all: a Discogs release
    not among them is another pressing for MusicBrainz."""
    out = []
    for r in rel.get("relations") or []:
        if r.get("target-type") != "url":
            continue
        m = _MB_DISCOGS_RE.search((r.get("url") or {}).get("resource") or "")
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def mb_linked_discogs_id(rel):
    """The (first) Discogs RELEASE id MusicBrainz links this release to, if any - the
    same rule as the plugin's discogs_release_id_from_mb(); mb_linked_discogs_ids has all."""
    ids = mb_linked_discogs_ids(rel)
    return ids[0] if ids else ""


_MB_VIDEO_FORMATS = ("dvd-video", "blu-ray", "dvd", "vhs", "hd-dvd", "vcd", "svcd")
# (an audio disc of hi-res a CD rip never holds: MusicBrainz's "DVD-Audio", "Blu-ray Audio";
# SACDs are MED-22's)
_DVD_AUDIO = re.compile(r"^\s*(?:dvd-?audio|blu-?ray[- ]audio)\b", re.I)


def mb_sort_names(rel):
    """Each artist's MusicBrainz sort name (Latin script, e.g. "Kitaro" for 喜多郎)."""
    return "; ".join((a.get("artist") or {}).get("sort-name", "")
                     for a in rel.get("artist-credit", []) if isinstance(a, dict))


def _year_of(date) -> int:
    """The year of a database date ("1988-05-02", "1988"), 0 when there is none."""
    d = str(date or "")
    return int(d[:4]) if d[:4].isdigit() and d[:4] != "0000" else 0


def mb_candidate(rel):
    import mb_tags
    full_media = [m for m in rel.get("media", [])
                  if str(m.get("format") or "").lower() not in _MB_VIDEO_FORMATS]
    # MED-22: a hybrid SACD's layers, listed as media of their own, are one disc: its tracks,
    # discs and formats are its CD layer's (a rip of the 2 discs is 26 files of 2 discs, not
    # 52 of 4); every medium stays in media_info (an SACD's stereo and multichannel layers
    # are version folders' own: match_core.version_view)
    whole, rel = rel, mb_tags.one_layer(rel, "cd")
    layer_positions = {}
    if rel is not whole:
        # (each medium's position as the candidate numbers its discs: the audio discs in order,
        # a video disc none)
        audio_groups = [g for g in mb_tags.layer_groups(whole)
                        if str(g[0].get("format") or "").lower() not in _MB_VIDEO_FORMATS]
        for disc, g in enumerate(audio_groups, 1):
            for m in g:
                layer_positions[int(m.get("position") or 0)] = disc
    tracks = []
    audio_media = [m for m in rel.get("media", [])
                   if str(m.get("format") or "").lower() not in _MB_VIDEO_FORMATS]
    kinds = {mc.media_kind(m.get("format")) for m in audio_media} - {""}
    mixed_vinyl = bool(kinds & {"vinyl", "cassette"}) and bool(kinds & {"cd", "digital"})
    disc_titles, pregaps = {}, []
    # MED-23: a CD box's DVD-Audio or Blu-ray Audio (hi-res audio a CD rip does not hold) and its
    # downloads after the last physical disc (MED-20) - the media a rip of its CDs leaves out
    # (King Crimson - Larks' Tongues In Aspic: The Complete Recordings, 13 CDs, a DVD-Audio, a
    # Blu-ray and 2 downloads): compared without them only for a CD rip (match_core.score_candidate)
    cd_media = [mi for mi, m in enumerate(audio_media, 1) if mc.media_kind(m.get("format")) == "cd"
                and not mc.hires_media([m.get("format")])]
    physical = [mi for mi, m in enumerate(audio_media, 1) if mc.media_kind(m.get("format")) != "digital"]
    box_extra = {}
    if cd_media:
        for mi, m in enumerate(audio_media, 1):
            fmt = str(m.get("format") or "")
            if mc.media_kind(fmt) == "digital" and physical and mi > max(physical):
                box_extra[mi] = "download"
            elif mc.media_kind(fmt) != "cd" and _DVD_AUDIO.search(fmt):
                box_extra[mi] = "hires"
    for mi, media in enumerate(audio_media, 1):
        if media.get("title"):
            disc_titles[mi] = media["title"]       # a box set's discs: "The Legacy", "The New Order"
        box_vinyl = mixed_vinyl and mc.media_kind(media.get("format")) in ("vinyl", "cassette")
        pregap = media.get("pregap")
        if pregap and not (pregap.get("recording") or {}).get("video"):
            # the hidden track before track 1 (HTOA), numbered 0: compared only with a rip
            # that has it as a file numbered 0 (match_core.with_pregap)
            pregaps.append({"disc": mi, "title": pregap.get("title", ""), "num": 0, "pregap": True,
                            "secs": (pregap.get("length") or 0) / 1000.0})
        for t in media.get("tracks", []):
            if (t.get("recording") or {}).get("video"):
                continue                               # an enhanced CD's video, never an audio file
            tracks.append({"disc": mi, "title": t.get("title", ""),
                           "secs": (t.get("length") or 0) / 1000.0,
                           # TRK-8: the IDs a file tagged before may name it by
                           "rec_id": str((t.get("recording") or {}).get("id") or ""), "track_id": str(t.get("id") or "")})
            if box_vinyl:
                tracks[-1]["box_vinyl"] = True         # a 7" in a CD box (Kreator - Dying Alive)
            if mi in box_extra:
                tracks[-1]["box_extra"] = box_extra[mi]
    infos = rel.get("label-info") or []
    group = rel.get("release-group") or {}
    # each medium's format name as Picard compares it with your preferred formats ("CD",
    # '12" Vinyl'); unknown (none) when a medium names none
    names = [str(m.get("format") or "").strip() for m in audio_media]
    return {
        "source": "mb", "id": rel["id"], "url": f"https://musicbrainz.org/release/{rel['id']}",
        "discogs_id": mb_linked_discogs_id(rel),
        "discogs_ids": mb_linked_discogs_ids(rel),       # every one linked (same_pressing)
        "comment": str(rel.get("disambiguation") or ""),   # (its disambiguation: "instrumental")
        # the album (release group), its types and its Discogs master: what tells pressings of
        # one album from other albums (match_core.same_album, Picard's preferred types/formats)
        "release_group": str(group.get("id") or ""), "release_types": mb_group_types(group),
        "discogs_master": mb_group_master(group),
        # YR-1: the album's first release (its release group's), as against this pressing's year
        "original_year": _year_of(group.get("first-release-date")),
        "media_formats": names if names and all(names) else [],
        # every medium (a DVD's and Blu-ray's too), its format and its audio tracks ("index": the
        # track's place on its medium): which tracks of it a version folder of yours is
        # (match_core.version_view; the tags are made for those, mb_tags.track_keys)
        "media_info": mb_media_info(whole),
        # MED-22: the hybrid SACD's layers taken as one disc each ({medium position: disc})
        "layers": bool(layer_positions), "layer_positions": layer_positions,
        "artist": mb_credit(rel), "artist_alt": mb_canonical_artists(rel),
        "artist_sort": mb_sort_names(rel),
        "title": rel.get("title", ""),
        "year": int(rel["date"][:4]) if str(rel.get("date") or "")[:4].isdigit() else None,
        "date": str(rel.get("date") or ""),
        "script": (rel.get("text-representation") or {}).get("script") or "",
        "country": rel.get("country", ""),
        "label": "; ".join(sorted({i["label"]["name"] for i in infos if i.get("label")})),
        "catnos": {mc.norm_code(i.get("catalog-number")) for i in infos if i.get("catalog-number")},
        "catno_shown": ", ".join(dict.fromkeys(i["catalog-number"] for i in infos if i.get("catalog-number"))),
        "barcodes": {mc.norm_code(rel["barcode"])} if rel.get("barcode") else set(),
        "disc_count": len([m for m in audio_media if m.get("tracks")]) or len(audio_media) or 1,
        "tracks": tracks, "pregap_tracks": pregaps, "disc_titles": disc_titles, "packaging": mc.packaging_kind(rel.get("packaging")),
        "formats": {k for k in (mc.media_kind(m.get("format")) for m in audio_media) if k},
        "hires_media": mc.hires_media(m.get("format") for m in full_media),
        "sacd_media": mc.sacd_media(m.get("format") for m in full_media),        # MED-3
        "enhanced": any("enhanced" in str(m.get("format") or "").casefold() for m in whole.get("media") or []),
        "unofficial": str(rel.get("status") or "").casefold() == "bootleg",       # R9
        # (the release's and its group's genres, when the lookup carried them: what an album
        # rule on the identified release's genre checks)
        "genre": _genre_names(list(rel.get("genres") or []) + list((rel.get("release-group") or {}).get("genres") or [])),
    }


def mb_media_info(rel):
    """[{"position", "format", "tracks": [{"title", "secs", "index"}]}] of every medium of a
    MusicBrainz release, video recordings left out (as mb_tags.track_keys leaves them out)."""
    out = []
    for disc, m in enumerate(rel.get("media") or [], 1):
        tracks = [{"title": t.get("title", ""), "secs": (t.get("length") or 0) / 1000.0, "index": k}
                  for k, t in enumerate(m.get("tracks") or []) if not (t.get("recording") or {}).get("video")]
        out.append({"position": m.get("position") or disc, "format": str(m.get("format") or ""), "tracks": tracks})
    return out


def _genre_names(genres):
    """MusicBrainz genres ([{"name": ...}]) or Discogs ones (strings): their names, once each, in order."""
    out = []
    for g in genres:
        name = str((g.get("name") if isinstance(g, dict) else g) or "").strip()
        if name and name.casefold() not in {x.casefold() for x in out}:
            out.append(name)
    return out


def _mb_track_total(rel):
    # (MED-22: a hybrid SACD's layers listed apart counted once: mb_tags.one_layer)
    import mb_tags
    return sum(int(m.get("track-count") or 0) for m in mb_tags.one_layer(rel).get("media") or []
               if str(m.get("format") or "").lower() not in _MB_VIDEO_FORMATS)


def _mb_hit_tracks(r):
    """A search hit's track count: the release's own, a hybrid SACD's layers listed apart
    counted once (MED-22), when its media name their track counts."""
    import mb_tags
    media = r.get("media") or []
    if not (media and all(isinstance(m.get("track-count"), int) for m in media)):
        return r.get("track-count")
    one = mb_tags.one_layer(r)
    return r.get("track-count") if one is r else sum(m["track-count"] for m in one["media"])


def version_priority(album, catnos=(), country="", formats=(), title="", year=None):
    """Which versions of an album to fetch first (lower is sooner): your
    catalogue number, then the country and format your folder names, then the pressing's year
    your folder names (CTY-3's press year: "(1984)(2015)")."""
    mine = {mc.norm_code(c) for c in album.get("catnos") or ()}
    theirs = {mc.norm_code(c) for c in catnos if c}
    folder = mc.fold(album.get("folder") or "")
    cc = mc.country_code(country)
    named = {c for n, c in mc._COUNTRY_NAMES.items() if len(n) > 2 and f" {n} " in f" {folder} "}
    # (CTY-3: "{South Korean Press}" - the brackets file_clues reads, never the title's words)
    # (CTY-4: "(US)" - with file_clues' own filter: never a bracket of the release's own title, FLD-1)
    named |= mc.demonym_countries(mc._bracket_text(album.get("folder"), pressing_only=True, title=title or ""))
    named |= mc.code_countries(mc._bracket_parts(album.get("folder"), pressing_only=True, title=title or ""))
    kinds = {mc.media_kind(f) for f in formats if f}
    want = fetch_kinds(album)
    press = album.get("press_year")
    y = re.match(r"\s*(\d{4})", str(year or ""))
    return (0 if mine & theirs else 1, 0 if cc and cc in named else 1, 0 if want & kinds else 1,
            0 if press and y and int(y.group(1)) == press else 1)


def fetch_kinds(album):
    """The formats your copy points to, to fetch those versions first: what copy_source
    says (folder name, rip log, whole CD sectors, a shop's track ID), else hi-res audio (a
    download, or a vinyl rip), else scans of a physical copy (a CD). Slayer - South Of
    Heaven [RM 2015] is 24/192: its 2015 download is one version among dozens of CDs."""
    kind = copy_source(album)
    hires = (album.get("audio") or {}).get("hires")
    if kind == "cd" and hires and not album.get("media_hint"):
        # a rip log or cue sheet beside hi-res audio is left from an earlier CD rip, as
        # format_against has it (Cynic - Traced in Air: 24-bit files, a 2008 CD log)
        kind = ""
    if kind:
        return {kind}
    if hires:
        return {"digital", "vinyl"}
    return {"cd"} if (album.get("scans") or {}).get("physical") else set()


# Versions of a Discogs master fetched: a few, or more when the album has a barcode or
# catalogue number to tell them apart (each is one request; Discogs allows 60 a minute)
MASTER_VERSIONS = 6
# RET-1: releases a search by your own barcode or catalogue number finds are always fetched -
# when that search found this many or fewer (a number shared by more names no pressing alone)
RET_CODED_MAX = 6
MASTER_VERSIONS_WITH_CODES = 25


def label_catnos(album, limit=4):
    """(label, catalogue number) pairs to search: the album's labels (tags, notes) with its
    catalogue numbers, at most `limit` (each is one more request). Inside a quoted Lucene
    phrase only " and \\ are special, so both become spaces."""
    def clean(x):
        return str(x).replace("\\", " ").replace('"', " ").strip()
    labels = [clean(x) for x in album.get("search_labels") or () if clean(x)][:2]
    # "label_catnos": the numbers to pair with the labels when they differ from the ones
    # searched alone (the documents step searches only a new label with the old numbers)
    catnos = album.get("label_catnos", album.get("catno_search")) or ()
    catnos = [clean(x) for x in catnos if clean(x)][:3]
    return [(label, c) for label in labels for c in catnos][:limit]


def _folder_title_of(album_folder, title, artist="") -> str:
    """QRY-5: the album title the folder's name gives ("1999 - Hits 1999 [FLAC]" -> "Hits 1999"),
    "" when it is the title already, names a disc or is too short to search."""
    name = re.sub(r"[\(\[\{]\s*(?:19|20)\d\d\s*[\)\]\}]", " ", spaced_name(album_folder))   # ("[1979] The Wall"; FLD-3)
    parts = [x.strip() for x in re.split(r"\s+[-\u2013]\s+", name) if x.strip()]
    parts = [x for x in parts if not re.fullmatch(r"(?:19|20)\d\d", x)]                  # ("Artist - 1979 - Album")
    k = best_split(parts, artist, title)                                                 # (FLD-4: "A - B - C - Album")
    if k > 1:
        parts = parts[k:]
    elif len(parts) >= 2 and artist and mc.artist_sim(parts[0], artist) >= 0.85:
        parts = parts[1:]                                                                # ("Pink Floyd - The Wall")
    ft = mc.search_title(" - ".join(parts)).strip()
    ft = re.sub(r"(?i)[\s,\-]*\b(?:cd|disc|disk)\s*\d{1,2}\s*$", "", ft).strip()           # ("The Wall CD1")
    if len(re.sub(r"\W", "", ft)) < 3 or re.fullmatch(r"(?i)(?:cd|disc|disk|dvd|side)\s*\w{0,3}|\d+", ft):
        return ""
    # (QRY-12: kept whenever it is not the tag's title, however similar - "Back 2 Basics" for "Back 2
    # Basic"; the same title written otherwise gives none)
    return "" if mc.title_sim(ft, title or "") >= 1.0 else ft


_TITLE_STOP = {"the", "a", "an", "of", "and", "in", "on", "to", "for", "la", "le", "les", "de", "der", "die",
               "das", "el", "los", "part", "pt", "vol", "volume", "no", "cd", "disc", "edition", "remastered"}


_EDITION_WORDS = {"remix", "remixed", "remaster", "remastered", "deluxe", "expanded", "anniversary", "live",
                  "acoustic", "mono", "stereo", "demo", "demos", "instrumental", "edition", "reissue", "bonus"}


def _edition_words(album) -> set:
    """QRY-9: the edition words and years an album's title, folder title and folder name give
    ("The Silent Circus (2020 Remix / Remaster)" -> {"2020", "remix", "remaster"})."""
    text = " ".join(str(album.get(k) or "") for k in ("title", "folder_title", "title_written", "folder"))
    ws = set(re.findall(r"[a-z]+|(?:19|20)\d\d", text.casefold()))
    return {w for w in ws if w in _EDITION_WORDS or w.isdigit()}


def title_words(title, most=4) -> list:
    """QRY-1: the title's distinctive words for a word search (no stop words, numbers or
    punctuation; Lucene's own words dropped), longest first, at most MOST; [] for a title of
    fewer than two such words (a one-word title is the exact-phrase search's)."""
    ws = [w for w in re.findall(r"[^\W\d_]{3,}", str(title or "").casefold())
          if w not in _TITLE_STOP and w not in ("and", "or", "not")]
    ws = list(dict.fromkeys(ws))
    return sorted(ws, key=len, reverse=True)[:most] if len(ws) >= 2 else []


# SPD-14: the releases of one release group fetched together - MusicBrainz's browse of a group's
# releases with their tracklists gives each release exactly as its own lookup does (the same JSON,
# URL relationships too), up to MB_BROWSE_TRACKS tracks a page; each is kept in the cache under its
# lookup's address, so the lookups that follow are answered there. Done only when it takes fewer
# requests than the lookups it replaces (Picard asks once for the album it loads; TagMender
# compares the tracklists of many pressings, and asked for each on its own)
MB_DETAIL_INC = "recordings+artist-credits+labels+url-rels"
MB_BROWSE_TRACKS = 500
MB_BROWSE_PAGES = 4


def mb_detail_url(rid):
    return f"https://musicbrainz.org/ws/2/release/{rid}?inc={MB_DETAIL_INC}&fmt=json"


def _fresh_in_cache(http, url):
    try:
        row = http.db.execute("SELECT ts FROM http_cache WHERE url=?", (url,)).fetchone()
    except Exception:
        return False
    max_age = getattr(http, "max_age", None)
    if row:
        return not (max_age and time.time() - float(row[0] or 0) > max_age)
    has = getattr(http, "mb_local_has", None)            # (LOC-1: answered from the local data)
    return callable(has) and has(url) is True


def browse_group_details(http, rg, listing, ids):
    """SPD-14: the lookups of IDS (releases of group RG, as LISTING - its browse with media -
    lists them) answered by browsing the group's releases with their tracklists, when that takes
    fewer requests than asking for each not yet in the cache. Returns how many were kept."""
    if not rg or not hasattr(http, "db"):
        return 0
    listed = (listing or {}).get("releases") or []
    in_group = {v.get("id") for v in listed}
    need = {i for i in ids if i in in_group and not _fresh_in_cache(http, mb_detail_url(i))}
    count = int((listing or {}).get("release-count") or len(listed))
    if len(need) < 2 or count > len(listed):
        return 0                       # (more versions than one listing shows: pages unknown)
    pages, tracks = 1, 0
    for v in listed:
        n = sum(int(m.get("track-count") or 0) for m in v.get("media") or ())
        if tracks and tracks + n > MB_BROWSE_TRACKS:
            pages, tracks = pages + 1, 0
        tracks += n
    if pages >= len(need) or pages > MB_BROWSE_PAGES:
        return 0
    url = f"https://musicbrainz.org/ws/2/release?release-group={rg}&inc={MB_DETAIL_INC}&limit=100&fmt=json"
    has = getattr(http, "mb_local_has", None)
    if callable(has) and has(url) is True:
        # (LOC-1: the page would be the dump's, never kept as live lookups; what is not fresh
        # here - a saved lookup older than the recheck days - is asked on its own)
        return 0
    try:
        return _browse_pages(http, url, need)
    except (sqlite3.Error, TypeError, ValueError, AttributeError, ProviderUnavailable):
        # (only a shortcut: a page MusicBrainz did not give - busy, cut short - leaves the
        # lookups to be asked one by one, as before)
        return 0


def _browse_pages(http, url, need):
    offset = kept = 0
    for _ in range(MB_BROWSE_PAGES):
        page = url + (f"&offset={offset}" if offset else "")
        local = _mb_local_answers()
        data = http.get_json(page, "mb") or {}
        if _mb_local_answers() > local:
            break                       # (LOC-1: a page from the dump - MusicBrainz busy - is never kept)
        rels = data.get("releases") or []
        now = time.time()
        http.db.execute("DELETE FROM http_cache WHERE url=?", (page,))   # (kept release by release)
        for r in rels:
            key = mb_detail_url(r.get("id"))
            # (a release only with its tracklists, as its lookup has them)
            whole = bool(r.get("media")) and all(isinstance(m.get("tracks"), list) for m in r["media"])
            if r.get("id") and whole and not _fresh_in_cache(http, key):
                http.db.execute("INSERT OR REPLACE INTO http_cache (url, body, ts) VALUES (?,?,?)",
                                (key, json.dumps(r, ensure_ascii=False), now))
                kept += 1
        http.db.commit()
        need -= {r.get("id") for r in rels}
        offset += len(rels)
        if not rels or not need or offset >= int(data.get("release-count") or 0):
            break
    return kept


def _mb_hit_artist_agrees(album, r) -> bool:
    """SPD-16: a search hit credited to your album's artist (a bare catalogue number's hit by
    another artist with your title - "Greatest Hits" - ends no search)."""
    credit = "".join(f"{(c or {}).get('name') or ''}{(c or {}).get('joinphrase') or ''}"
                     for c in r.get("artist-credit") or ())
    return bool(credit) and mc.artist_sim(album.get("artist") or "", credit) >= 0.85


def mb_search(http, album, cfg):
    # Inside a quoted Lucene phrase only " and \ are special.
    title = mc.search_title(album["title"]).replace("\\", " ").replace('"', " ")
    first = mc.artist_parts(album["artist"])[0].replace("\\", " ").replace('"', " ")
    short = re.split(r"\s+[-:–]\s+", title)[0].strip() or title
    queries = []
    for b in sorted(album["barcodes"]):
        for form in mc.barcode_variants(b):
            queries.append(f"barcode:{form}")
    for a in album.get("asins") or ():
        queries.append(f"asin:{a}")
    catnos = [c.replace("\\", " ").replace('"', " ") for c in album.get("catno_search", [])[:3]]
    narrow = [f'catno:"{c}" AND artist:"{first}"' for c in catnos]
    queries += narrow
    # The label with the catalogue number: finds the pressing when the artist is credited
    # differently (an alias, Various Artists) and a bare number is shared by other labels.
    # Asked before the bare number, whose hits from other labels would end the search first.
    wide = [f'label:"{label}" AND catno:"{c}"' for label, c in label_catnos(album)]
    wide += [f'catno:"{c}"' for c in catnos]
    queries += wide
    if album.get("pressing_year"):
        queries.append(f'release:"{title}" AND artist:"{first}" AND date:{album["pressing_year"]}*')
    # The format the folder names ("[Vinyl Rip]") searched for itself: the title alone
    # turns up the CDs first (Sunn O))) & Ulver - Terrestrials: only CDs were fetched)
    fmt = {"vinyl": "vinyl", "cd": "cd", "digital": '"digital media"'}.get(album.get("media_hint") or "")
    if fmt:
        queries.append(f'release:"{title}" AND artist:"{first}" AND format:{fmt}')
    # Collaborators are separate artists in MusicBrainz, so search ONE name.
    queries.append(f'release:"{title}" AND artist:"{first}"')
    typeless = mc.drop_release_type(title)
    if typeless != title:                                   # "Garbage EP" is listed as "Garbage"
        queries.append(f'release:"{typeless}" AND artist:"{first}"')
    ft = (album.get("folder_title") or "").replace("\\", " ").replace('"', " ").strip()
    if ft:                                                  # QRY-5: the folder's title, the tag's another
        # (QRY-12: asked next, before five hits of the tag's title end the search - an album tag
        # naming another album, "Live" for "Back 2 Basic", left the folder's never asked)
        queries.append(f'release:"{ft}" AND artist:"{first}"')
    ft_query = f'release:"{ft}" AND artist:"{first}"' if ft else ""
    queries.append(f'release:"{title}"')
    if short != title:
        queries.append(f'release:"{short}" AND artist:"{first}"')
    queries.append(f'"{title}" AND "{first}"')
    n_files = len(album["tracks"])
    # QRY-1: the title's words, not its exact phrase ("The Exuviae of Gods, Pt. 2" is listed as
    # "..., Part II"; "Pt." read as "Part"), with the artist, then with the track count alone
    words = title_words(title)
    if words:
        queries.append(f'release:({" AND ".join(words)}) AND artist:"{first}"')
    # QRY-2: an album of "Various" credited by its track artists (VAR-1: The Minimalists, credited
    # "Reich, Riley, Andriessen ..."): the title with the first of them, and with the track count
    lead = next((a for a in album.get("track_artists") or () if a), "")
    if lead:
        lead = mc.artist_parts(lead)[0].replace("\\", " ").replace('"', " ")
        queries.append(f'release:"{title}" AND artist:"{lead}"')
    if words and (lead or _VARIOUS_HEAD.fullmatch(first.strip())):
        queries.append(f'release:({" AND ".join(words)}) AND tracks:{n_files}')
    seen, hits = set(), []
    # numbers read off scans (narrow_codes_first): a misread one matches some other
    # release when asked alone, so the wider queries go only when the artist's found nothing
    skip_wide = set(wide) if album.get("narrow_codes_first") and narrow else set()
    narrow_found = coded_found = False
    ft_asked = not ft_query
    for query in queries:
        if query in skip_wide and narrow_found:
            continue
        data = http.get_json(f"https://musicbrainz.org/ws/2/release/?query={q(query)}&fmt=json&limit=15", "mb")
        if query in narrow and (data or {}).get("releases"):
            narrow_found = True
        if (query in narrow or query in wide) and (data or {}).get("releases"):
            coded_found = True
        for r in (data or {}).get("releases", []):
            if r["id"] not in seen:
                seen.add(r["id"])
                hits.append(r)
        # (QRY-3: a hit with your track count whose title is your album's - catalogue-number hits
        # of other releases do not end the search before the title is asked)
        # (QRY-12: nor before your folder's title is asked)
        ft_asked = ft_asked or query == ft_query
        if len(hits) >= 5 and ft_asked and any(_mb_hit_tracks(r) == n_files and mc.title_sim(album["title"], r.get("title") or "")
                                  > 0.6 for r in hits):
            break
        # SPD-16: your barcode or catalogue number found a release of your title and track count:
        # its group's other pressings come with the group's listing, so the title searches that
        # follow would only find what is already there (Picard asks once)
        if query not in skip_wide and (query in narrow or query in wide or query.startswith(("barcode:", "asin:"))) \
                and any(_mb_hit_tracks(r) == n_files and mc.title_sim(album["title"], r.get("title") or "") > 0.85
                        and _mb_hit_artist_agrees(album, r) for r in (data or {}).get("releases") or ()):
            break
    if catnos and not coded_found:
        # QRY-6: your catalogue numbers found nothing as written: their other spellings, with the
        # artist (MusicBrainz matches a number whole - "214/215" is not "mode 214/215")
        def bare(x):
            return re.sub(r"[\s\-.]", "", x).casefold()
        for c in catnos[:2]:
            # (a number from your tags or folder: its separators first, the O/0 and I/1 readings -
            # a scan's misreadings - after)
            vs = code_variants(c, limit=8)
            for v in ([v for v in vs if bare(v) == bare(c)] + [v for v in vs if bare(v) != bare(c)])[:3]:
                v = v.replace("\\", " ").replace('"', " ")
                data = http.get_json(f"https://musicbrainz.org/ws/2/release/?query="
                                     f"{q(f'catno:{chr(34)}{v}{chr(34)} AND artist:{chr(34)}{first}{chr(34)}')}"
                                     "&fmt=json&limit=15", "mb")
                for r in (data or {}).get("releases", []):
                    if r["id"] not in seen:
                        seen.add(r["id"])
                        hits.append(r)
    same = [r for r in hits if _mb_hit_tracks(r) == n_files]
    if album.get("artist_unknown"):
        # ARU-1: the artists the title's hits are credited to (two or more: no length decides)
        album["title_hit_artists"] = sorted({
            credit for r in hits if mc.title_sim(album["title"], r.get("title") or "") >= cfg["auto_min_title"]
            for credit in ["".join(f"{(c or {}).get('name') or ''}{(c or {}).get('joinphrase') or ''}"
                                   for c in r.get("artist-credit") or ())] if credit.strip()})

    def prio(r):
        return version_priority(album, catnos=[i.get("catalog-number") for i in r.get("label-info") or []],
                                country=r.get("country"), formats=[m.get("format") for m in r.get("media") or []],
                                title=r.get("title") or "", year=r.get("date"))

    def agrees(r):
        # QRY-11: a hit titled as your album and credited to your artist
        return _mb_hit_artist_agrees(album, r) and mc.title_sim(album["title"], r.get("title") or "") > 0.85

    def off_count(r):
        t = _mb_hit_tracks(r)
        return abs(t - n_files) if isinstance(t, int) else n_files
    # (QRY-11: your catalogue number first, then your artist's before another's - another artist's
    # same-titled release with your track count no longer goes before yours; stable: search rank)
    same.sort(key=lambda r: (prio(r)[0], not _mb_hit_artist_agrees(album, r), prio(r)))
    chosen = (same or hits)[:cfg["mb_detail_fetch"] if same else 2]
    # QRY-11: the hits whose title and artist are yours fetched whatever their track count (a file
    # missing or one too many: Pendragon's 3-track "Red Shoes" for two files, never fetched while
    # Elvis Costello's 2-track one was) - the three nearest your count (never more than
    # mb_detail_fetch: none when it is 0)
    have = {r.get("id") for r in chosen}
    chosen += [r for r in sorted((r for r in hits if r.get("id") and agrees(r)),
                                 key=off_count)[:min(3, cfg["mb_detail_fetch"])] if r["id"] not in have]
    # The pressing your folder names (its catalogue number or country) is fetched
    # whatever its track count: Kreator Endorama (2003 Art Music, AMG 099, Russia) is
    # a 15-track enhanced CD, and must not lose to the 13-track Japanese one unseen.
    have = {r["id"] for r in chosen}
    named = [r for r in hits if r["id"] not in have and prio(r)[:2] != (1, 1)]
    chosen += sorted(named, key=prio)[:4]
    # Releases whose disc ID matches the files are fetched whatever their title
    # (a freeDB-style lookup finds an album the folder names differently).
    have = {r["id"] for r in chosen}
    # (DSC-14: those whose barcode or catalogue number is your files' first, then those carrying
    # the most of the album's disc IDs - a box holding every disc before each disc's own single -
    # then those carrying one exactly, then by ID)
    on, exact = album.get("exact_toc_on") or {}, album.get("exact_toc_releases") or set()
    yours = {mc.norm_code(x) for x in (album.get("barcodes") or ())} | \
        {mc.norm_code(x) for x in (album.get("catnos") or ())}
    yours.discard("")
    codes = album.get("toc_release_codes") or {}
    chosen += [{"id": rid} for rid in sorted(album.get("toc_releases") or (),
                                             key=lambda r: (not (codes.get(r, set()) & yours),
                                                            -len(on.get(r) or ()), r not in exact, r))
               if rid not in have][:6]
    have = {r["id"] for r in chosen}
    chosen += [{"id": rid} for rid in sorted((album.get("link_releases") or set()) |
                                             (album.get("isrc_releases") or set())) if rid not in have][:6]
    # The release the files were tagged with before: a candidate scored like the others
    # (its lengths and track count must agree), never taken on the tags' word.
    have = {r["id"] for r in chosen}
    chosen += [{"id": rid} for rid in sorted(album.get("tag_release_mb") or ()) if rid not in have][:4]
    # Every version of the album (its release group): the edition with your track
    # count (bonus tracks, deluxe 2CD) or your pressing may not be among the hits.
    have = {r["id"] for r in chosen}
    # (QRY-11: the group of a hit whose title and artist are yours - the nearest your track count -
    # before another artist's with your count)
    mine = sorted((r for r in hits if agrees(r)), key=lambda r: (_mb_hit_tracks(r) != n_files, off_count(r)))
    rg = next(((r.get("release-group") or {}).get("id") for r in mine + (same or hits)
               if (r.get("release-group") or {}).get("id")), None)
    group = {}
    rg2_info, data2 = None, None
    if rg:
        data = _group_listing(http, album, rg)
        group = _digital_count(data, "releases", "release-count",
                               lambda v: [m.get("format") for m in v.get("media") or []])
        versions = [v for v in (data or {}).get("releases", []) if v.get("id") not in have]
        exact = [v for v in versions if _mb_track_total(v) == n_files]
        exact.sort(key=prio)
        chosen += [{"id": v["id"]} for v in exact[:4 if same else 8]]
        have = {r["id"] for r in chosen}
        chosen += [{"id": v["id"]} for v in sorted((v for v in versions if v["id"] not in have
                                                     and prio(v)[:2] != (1, 1)), key=prio)[:4]]
        # QRY-9: versions within two tracks of yours (a hidden track ripped as a file of its own, a
        # work in two files): the three your folder's edition words or year name first - "The Silent
        # Circus (2020 Remix / Remaster)" is MusicBrainz's 10-track "2020 remix / remaster" for 11 files
        have = {r["id"] for r in chosen}
        words = _edition_words(album)
        near = [v for v in versions if v["id"] not in have and v.get("id")
                and 0 < abs(_mb_track_total(v) - n_files) <= 2]
        near.sort(key=lambda v: (-len(words & _edition_words({"title": " ".join(
            [str(v.get("disambiguation") or ""), str(v.get("title") or "")])}) | (
            {str(v.get("date") or "")[:4]} & words)), prio(v)))
        if not exact or any(words & _edition_words({"title": f"{v.get('disambiguation') or ''} "
                                                              f"{str(v.get('date') or '')[:4]}"}) for v in near[:3]):
            chosen += [{"id": v["id"]} for v in near[:3]]      # (only when none has your count, or one is named)
        if not exact:
            # QRY-4: no version of that group has your track count (a single or a compilation of the
            # album's name came first: self-titled albums): the next group titled as your album too
            # (QRY-11: your artist's first)
            rg2 = next((g["id"] for g in ((r.get("release-group") or {}) for r in mine + hits)
                        if g.get("id") and g["id"] != rg
                        and mc.title_sim(album["title"], g.get("title") or "") > 0.85), None)
            if rg2:
                data2 = _group_listing(http, album, rg2)
                rg2_info = next((r["release-group"] for r in hits if (r.get("release-group") or {}).get("id") == rg2), None)
                have = {r["id"] for r in chosen}
                more = sorted((v for v in (data2 or {}).get("releases", [])
                               if v.get("id") not in have and _mb_track_total(v) == n_files), key=prio)
                chosen += [{"id": v["id"]} for v in more[:4]]
    # Which album each release is a pressing of: the search hits name their release group
    # (with its types), the group's listing its members. A release lookup does not carry
    # it (inc=release-groups would change every cached lookup's address).
    groups = {r["id"]: r["release-group"] for r in hits if (r.get("release-group") or {}).get("id")}
    if rg2_info:                                         # (QRY-4: the second group's releases are its)
        groups.update({v["id"]: rg2_info for v in (data2 or {}).get("releases", []) if v.get("id")})
    if rg:
        # (YR-1: the album's first release - a folder year with no pressing named is the album's)
        # (asked only when some pressing's own year differs from the folder's: one request then)
        need_date = bool(album.get("year") and not album.get("pressing_year") and any(
            str(h.get("date") or "")[:4] not in ("", str(album["year"]))
            for h in list(hits) + list((data or {}).get("releases") or [])))
        rels, first = _group_relations(http, rg, cfg, need_date=need_date)
        info = dict(next((g for g in groups.values() if g["id"] == rg), {}), id=rg, relations=rels)
        if first:
            info["first-release-date"] = first
        groups.update({k: info for k, g in groups.items() if g["id"] == rg})
        groups.update({v["id"]: info for v in (data or {}).get("releases", []) if v.get("id")})
    if rg:                                               # SPD-14: a group's pressings in one go
        ids = [r["id"] for r in chosen]
        browse_group_details(http, rg, data, ids)
        if rg2_info:
            browse_group_details(http, rg2_info.get("id"), data2, ids)
    out = []
    for r in chosen:
        det = http.get_json(mb_detail_url(r["id"]), "mb")
        if det:
            if not det.get("release-group") and groups.get(det["id"]):
                det = dict(det, **{"release-group": groups[det["id"]]})
            out.append(dict(mb_candidate(det), **group.get(det["id"], {})))
    return out


def _group_listing(http, album, rg):
    """A release group's releases (their media and labels), None when MusicBrainz did not answer
    (busy, down, a broken answer): the hits already found are still fetched and scored - a busy
    site is no verdict (ARCHITECTURE_V2 1b item 6) - and the failure is recorded as a MusicBrainz
    clue's (album["clue_failures"], MB_CLUES): MusicBrainz's error, so the album is looked up
    again, and a pick nothing else proves is the album's tags only (OUT-1), as for a disc ID."""
    try:
        return http.get_json(f"https://musicbrainz.org/ws/2/release?release-group={rg}"
                             f"&inc=media+labels&limit=100&fmt=json", "mb")
    except ProviderUnavailable as exc:
        album.setdefault("clue_failures", {})["musicbrainz release group"] = (
            _clue_error_text(exc), getattr(exc, "kind", "outage"))
        return None


def _group_relations(http, rg, cfg, need_date=False):
    """The release group's URL relationships (its Discogs master link: discogs_master),
    one request per album, not per pressing, and only when something can act on it: Picard's
    preferred formats, between a MusicBrainz and a Discogs pick (match_core.combine,
    same_album). The release types cannot (a Discogs pick has none: its types are unknown,
    and a discouraged MusicBrainz pick leaves one pressing, no choice), so they ask nothing.
    Otherwise only an answer already in the cache, or the local data's (LOC-1: never cached),
    is used, so no request is added - unless need_date (YR-1: the group's first release date
    is wanted). Returns (relations, first release date or "")."""
    url = f"https://musicbrainz.org/ws/2/release-group/{rg}?inc=url-rels&fmt=json"
    try:
        if mc.release_preferences(cfg)["formats"] or need_date:
            data = http.get_json(url, "mb") or {}
        else:
            row = http.db.execute("SELECT body FROM http_cache WHERE url=?", (url,)).fetchone()
            has = getattr(http, "mb_local_has", None)
            if callable(has) and has(url) is True and (not row or _fresh_in_cache(http, url)):
                # (LOC-1: get_text answers it without a request - the local data, or a saved
                # answer newer than the dump; a saved one older than the recheck days stays it)
                data = http.get_json(url, "mb") or {}
            else:
                data = (json.loads(row[0]) or {}) if row and row[0] else {}
        data = data if isinstance(data, dict) else {}
        return data.get("relations") or [], str(data.get("first-release-date") or "")
    except Exception:                                  # a missing link only leaves it unknown
        return [], ""


def _digital_count(data, key, total_key, formats):
    """{id: {"group_digital"/"master_digital": n}} for every entry of a FULL listing of an
    album's versions (a MusicBrainz release group, a Discogs master): how many of them are
    downloads only. Empty when the listing is missing or runs to more than one page, so
    "the only download" is never claimed from part of the list (same_pressing, R7)."""
    entries = (data or {}).get(key) or []
    total = (data or {}).get(total_key)
    if key == "versions":
        pages = (data or {}).get("pagination") or {}
        total = None if (pages.get("pages") or 1) > 1 else pages.get("items", len(entries))
    if not entries or total is None or total > len(entries):
        return {}
    name = "group_digital" if key == "releases" else "master_digital"
    n = sum({mc.media_kind(f) for f in formats(v) if f} - {""} == {"digital"} for v in entries)
    return {str(v.get("id")): {name: n} for v in entries if v.get("id")}


# --------------------------------------------------------------------------
# Discogs
# --------------------------------------------------------------------------
_POS_DISC = re.compile(r"^\s*(?:[A-Za-z]{1,4})?(\d+)\s*[-.]\s*\d+")


def _row_kind(e) -> str:
    return str(e.get("type_") or e.get("type") or "track").strip().casefold()


# a movement's place within its work: "7.I", "7-II", "7a" - letters or roman numerals, never a
# number ("2-2", "1.7": a disc's track)
_MOVEMENT_REST = re.compile(r"^\s*(?:[.\-]\s*[ivxlc]+|\.?\s*[a-z])\s*$", re.I)   # (never a number: "2-2")


def _movement_of(position, parent) -> bool:
    """POSITION numbers a movement of the track at PARENT ("7.I", "7a" of "7"; never "10" of "1")."""
    p, s = str(parent or "").strip(), str(position or "").strip()
    # (only a track's own number has movements: "7", "1-7", "A7" - never "7.I", whose "7.II" follows)
    return bool(p) and p[-1].isdigit() and s.startswith(p) and bool(_MOVEMENT_REST.match(s[len(p):]))


def one_track_movements(tracklist, whole_works=False) -> list:
    """TRK-1: a work Discogs lists with its movements under it - an index entry with its own
    length whose sub-tracks list none (Blood, Sweat & Tears - Mirror Image & New City: "Mirror
    Image" 11:09, movements 7a-7d), or a track with its own length followed by rows of its
    movements without lengths ("Symphony For The Devil" 7:49, then 7.I, 7.II, 7.III, on BS&T 3)
    - is ONE track of the disc: the movements are index points or the sleeve's headings, not
    tracks. Any movement listing its own length keeps the work as listed (each its own track,
    never half merged).
    Every reader of a Discogs tracklist (the matcher, the tags written) uses this; applied twice
    it changes nothing."""
    rows = [e for e in tracklist or []]
    out, i = [], 0
    while i < len(rows):
        e = rows[i]
        if not isinstance(e, dict):
            out.append(e)
            i += 1
            continue
        kind = _row_kind(e)
        if kind == "index":
            subs = [s for s in e.get("sub_tracks") or [] if isinstance(s, dict) and _row_kind(s) == "track"]
            # (TRK-5, WHOLE_WORKS: a work listing no length either, its parts lettered as one
            # track's - read so only where your files' discs hold one file per work)
            if (str(e.get("duration") or "").strip() or whole_works) and subs and \
                    not any(str(s.get("duration") or "").strip() for s in subs):
                pos = str(e.get("position") or "").strip()
                if not pos:                          # ("" over 7a-7d: the work is track 7)
                    m = re.match(r"^(.*\d)(?:[.\-]\s*[ivxlc]+|\.?\s*[a-z])\s*$", str(subs[0].get("position") or ""), re.I)
                    pos = m.group(1) if m else ""
                if not pos or not all(_movement_of(s.get("position"), pos) for s in subs):
                    out.append(e)                    # (sub-tracks numbered as tracks: listed as they are)
                    i += 1
                    continue
                one = {k: v for k, v in e.items() if k != "sub_tracks"}
                one.update(type_="track", position=pos)
                if not one.get("artists") and subs[0].get("artists"):
                    one["artists"] = subs[0]["artists"]
                out.append(one)
                i += 1
                continue
        elif kind == "track" and str(e.get("duration") or "").strip():
            j = i + 1
            while (j < len(rows) and isinstance(rows[j], dict) and _row_kind(rows[j]) == "track"
                   and _movement_of(rows[j].get("position"), e.get("position"))):
                j += 1
            out.append(e)
            # (its movements: no tracks of their own - only when NONE lists a length; one that
            # does keeps the work as listed, every row its own track, never half merged)
            if not any(str(r.get("duration") or "").strip() for r in rows[i + 1:j]):
                i = j
            else:
                i += 1
            continue
        out.append(e)
        i += 1
    return out


def discogs_one_track_movements(rel, whole_works=False):
    """REL with its tracklist read as TRK-1 has it (one_track_movements); REL itself when that
    changes nothing. WHOLE_WORKS: TRK-5's reading too (a work without lengths, one track)."""
    if not isinstance(rel, dict) or not rel.get("tracklist"):
        return rel
    flat = one_track_movements(rel["tracklist"], whole_works)
    return rel if len(flat) == len(rel["tracklist"]) and all(a is b for a, b in zip(flat, rel["tracklist"])) \
        else dict(rel, tracklist=flat)


# TRK-3: a position that names its disc with a hyphen ("2-3", "CD2-3"): a disc's track, never a
# movement's number within its work ("3.1", "2a")
# (TRK-6: also a video medium's name with no number - "DVD-2.1", the DVD's index of a CD + DVD -
# so the work's parts go with the DVD, not onto the CD before it)
_HYPHEN_DISC = re.compile(r"^\s*(?:(?:[A-Za-z]{1,4})?\d+|(?:dvd|bd|br|blu-?ray|hd-?dvd|vhs|video))\s*-\s*\d+", re.I)


def flatten_tracklist(tracklist, dm, parent_position=None, movements=True):
    """Audio tracks in order. Discogs 'index' entries (a work split into
    movements) carry their audio in nested sub_tracks; headings carry none.
    The plugin's parse_discs() skips index entries, so it cannot be used
    alone for counting.

    A sub-track's own position ("2.1", "2a") numbers it WITHIN its work, not
    a disc, so it takes its parent entry's position for disc numbering."""
    out = []
    if parent_position is None and movements:
        tracklist = one_track_movements(tracklist)          # TRK-1
    for e in tracklist or []:
        if not isinstance(e, dict):
            continue
        kind = str(e.get("type_") or e.get("type") or "track").strip().casefold()
        if kind == "heading":
            continue
        if kind == "index":
            subs = flatten_tracklist(e.get("sub_tracks"), dm,
                                     parent_position=e.get("position") or "")
            if subs:
                # one work: its rows are counted as one track where they list no lengths
                n = len(out)
                # TRK-9: movements listing no lengths, the work its own ("City Life" 23:20, its five
                # movements none): the work's length, compared with its files' added up
                whole = dm._parse_duration(e.get("duration")) if not any(t.get("secs") for t in subs) else 0
                out.extend(dict(t, index=t.get("index", n), **({"work_secs": whole} if whole else {}))
                           for t in subs)
                continue
        pos = parent_position if parent_position is not None else (e.get("position") or "")
        if parent_position == "" and _HYPHEN_DISC.match(str(e.get("position") or "")):
            pos = str(e.get("position"))                   # (TRK-3: "2-3" of a work with no position)
        out.append({"position": pos, "title": e.get("title", ""),
                    "secs": dm._parse_duration(e.get("duration"))})
    return out


_VIDEO_POS = re.compile(r"^\s*(?:video(?:\s*clip)?s?|vid|clip|v\d|dvd|bd|blu-?ray|hd-?dvd|vhs|cd-?rom|data|enh(?:anced)?|multimedia|mm)\b",
                        re.I)
_VIDEO_TITLE = re.compile(r"\((?:video|videoclip|video clip|music video|live video|multimedia)[^)]*\)\s*$|"
                          r"^\s*(?:video|videoclip|multimedia|cd-?rom)(?:\s+(?:track|part|section|clip))?\s*[:\-]|"
                          r"\b(?:screensaver|wallpapers?|bonus multimedia|enhanced (?:part|section))\b", re.I)


def drop_video_tracks(tracks, rel, boxed=True):
    """An enhanced CD's videos and data are listed as tracks on Discogs (Kreator -
    Endorama, Art Music AMG 099: 13 songs + 2 videos), but are never audio files. Only
    entries marked as such are dropped: a position like "Video" or "CD-ROM", or a title
    ending "(Video)", and only at the end of a release whose format says Enhanced or
    lists a DVD/CD-ROM part, so a song called "Video Killed the Radio Star" stays."""
    desc = " ".join(" ".join([f.get("name") or ""] + list(f.get("descriptions") or []))
                    for f in rel.get("formats") or []).casefold()
    if not re.search(r"enhanced|dvd|blu-?ray|cd-?rom|multimedia|video", desc):
        return tracks
    out = list(tracks)
    while out and (_VIDEO_POS.match(str(out[-1].get("position") or "")) or _VIDEO_TITLE.search(out[-1]["title"])):
        out.pop()
    # videos marked anywhere by their position ("Video 1") are never audio
    out = [t for t in out if not _VIDEO_POS.match(str(t.get("position") or ""))]
    # MED-16: a box's video discs numbered by their position ("BD1-3", "DVD2-1") beside its CDs
    # (Soft Machine - Slightly All The Time: 14 CDs and 3 Blu-rays of TV footage) - chapters,
    # never files of the CD rip, nor discs 1-3 of it. Kept where a video format says it holds
    # audio (a Blu-ray Audio, a DVD-Audio) and where nothing else would remain (MED-12)
    audio_video = _audio_video(rel)
    # (BOXED false: the rows another tagger counted for its track total, chapters among them)
    rest = [t for t in out if not _video_medium(t.get("position"), rel)]
    return rest if boxed and rest and not audio_video else out


# a position on a video disc of a box ("DVD1-3", "BD2-1"): a chapter, never an audio file
_VIDEO_MEDIUM = re.compile(r"^\s*(?:dvd|bd|blu-?ray|hd-?dvd|vhs|video)\s*\d*\s*[-.]?\s*\d", re.I)
# Discogs's other abbreviation of a Blu-ray's positions ("BR-1", "BR2-3"): read so only where
# the release lists a Blu-ray (Pink Floyd - The Dark Side Of The Moon Immersion, USA & Canada
# 3137117: its "BR-1".."BR-7" kept as audio tracks of the CD box, 43 for 36 files, while the
# European 3142241's "BD-1-1".. were left out - so the pressing of your copy lost the tie)
_BLURAY_POS = re.compile(r"^\s*br\s*\d*\s*[-.]?\s*\d", re.I)


def _audio_video(rel) -> bool:
    """MED-16: a video format of the release says it holds audio (a Blu-ray Audio, a DVD-Audio):
    its positions ("BR-1", "DVD1-3") are audio tracks, never chapters."""
    return any(re.search(r"\b(?:dvd|bd|blu-?ray|hd-?dvd)\b", str(f.get("name") or ""), re.I)
               and re.search(r"audio", " ".join([str(f.get("name") or "")] +
                                                [str(d) for d in f.get("descriptions") or []]), re.I)
               for f in rel.get("formats") or [] if isinstance(f, dict))


def _video_medium(position, rel) -> bool:
    """MED-16: the position is on a video disc of the box ("DVD1-3", "BD2-1"; "BR-1" when the
    release lists a Blu-ray)."""
    pos = str(position or "")
    if _VIDEO_MEDIUM.match(pos):
        return True
    return bool(_BLURAY_POS.match(pos)) and any(
        re.search(r"blu-?ray", str(f.get("name") or ""), re.I) for f in rel.get("formats") or [] if isinstance(f, dict))


# a vinyl or tape side: "A", "B2", "LP-C1", '10"-A1', "MC-B2" (Kreator - Gods Of Violence box)
_SIDE_POS = re.compile(r'(?:(?:LP|MC|Cass(?:ette)?|Tape|Vinyl|\d{1,2}(?:"|\u201d|in(?:ch)?)?)\d*[-.\s])?[A-H]\d{0,2}',
                       re.I)


_NOTES_PACKAGING = re.compile(r"\b(?:packaged|comes|housed|issued|sold)\s+in\s+(?:a\s+|an\s+)?"
                              r"(jewel[- ]?case|digi-?pa(?:c?k)|digi-?book|media-?book)", re.I)


def discogs_club_marks(rel):
    """CLB-1: the marks a Discogs club edition (format "Club Edition") lists as printed on its
    sleeve or disc - "CRC" (Columbia House, "Back cover"), "BMG Direct" - a short word or two
    from its Other identifiers. Ring text and long notes ("Made in USA - Digital Audio Disc
    Corp.") are none. Empty for any other release."""
    club = any("club edition" in str(d).casefold() for f in rel.get("formats") or []
               for d in f.get("descriptions") or [])
    if not club:
        return []
    out = []
    for i in rel.get("identifiers") or []:
        v, where = str(i.get("value") or "").strip(), str(i.get("description") or "").casefold()
        # (a mark on the sleeve - back cover, spine, inlay - where your back cover's scan shows it;
        # never a ring or disc text, nor a sentence: "Made in USA")
        if str(i.get("type") or "").casefold() == "other" and \
                re.search(r"back|cover|sleeve|spine|inlay|insert|tray", where) and \
                not re.search(r"ring|disc|label|matrix|runout", where) and \
                re.fullmatch(r"[A-Za-z][A-Za-z&.'-]*(?: [A-Za-z][A-Za-z&.'-]*)?", v) and len(v) <= 16 and \
                not v.casefold().startswith(("made", "printed", "manufactured")) and v not in out:
            out.append(v)
    return out


def discogs_packaging(rel):
    """A Discogs entry's packaging: its formats' descriptions, then their free text
    ("Digipak" typed there), then its notes ("Packaged in jewel case"; Sadist - Spellbound:
    Fono's jewel case and 300-copy digipak share every number)."""
    for f in rel.get("formats") or []:
        for d in list(f.get("descriptions") or []):
            if mc.packaging_kind(d):
                return mc.packaging_kind(d)
    for f in rel.get("formats") or []:
        if mc.packaging_kind(f.get("text")):
            return mc.packaging_kind(f.get("text"))
    m = _NOTES_PACKAGING.search(str(rel.get("notes") or ""))
    return mc.packaging_kind(m.group(1)) if m else ""


# Discogs format names that are one physical disc each (qty counts the discs)
_DISC_MEDIA = {"cd", "cdr", "sacd", "dvd", "dvdr", "blu-ray", "blu-ray-r", "hd dvd", "vinyl", "minidisc"}
# a heading that names a disc: "CD 1", "CD2", "Disc Two", "CD 2 - Instrumentals", "Bonus CD"
_DISC_HEADING = re.compile(r"^\s*(?:(?:bonus|extra|live)\s+)?(?:cd|disc|disk|dvd|sacd)(?:\s*-?\s*"
                           r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|[ivx]+)\b|\s*$|\s*[-:(])",
                           re.I)


def _disc_media_total(rel):
    """How many physical discs the formats list (CD qty 1 + CD qty 1 = 2), or 0 when a
    format is not a disc (a file, a box) or names no quantity we can read."""
    total = 0
    for f in rel.get("formats") or []:
        if not isinstance(f, dict):
            return 0
        name = str(f.get("name") or "").strip().casefold()
        if name not in _DISC_MEDIA:
            if name in ("box set", "all media"):
                continue                       # the box holds the discs, it is not one
            return 0
        try:
            total += int(str(f.get("qty") or "1").strip())
        except (TypeError, ValueError):
            return 0
    return total


def discogs_discs(rel, dm):
    """(discs, disc count) of a Discogs release: the plugin's parse_discs and
    release_disc_count, except where heading rows split the release into more discs than
    its formats hold (Feared - Reborn, 2 CDs listed "CD 1 - Album", "SIDE A", "SIDE B",
    "CD 2 - Instrumentals"). Then only a heading that names a disc starts one; the sides
    and parts under it stay on its disc, numbered on through it. Vinyl and tape keep the
    plugin's rule (their sides are real)."""
    discs = dm.parse_discs(rel)
    count = dm.release_disc_count(rel)
    media = _disc_media_total(rel)
    # MED-18: discs numbered by position prefixes ("1-01" .. "4-14") under no heading of their
    # own count one each, beside a disc listed without them (Judas Priest - Metalogy: 4 CDs as
    # one run of "1-01" .. "4-14", then a "Judas Priest Live" heading over "DVD-1" ..: the
    # headings alone made it 2 discs)
    # Only a video disc is counted so (its tracks are no disc's of a CD rip, MED-16); an audio
    # disc under a heading would be counted but its tracks left on disc 1. Vinyl and tape keep
    # the plugin's rule.
    sides = {mc.media_kind(f.get("name")) for f in rel.get("formats") or [] if isinstance(f, dict)}
    prefixed = {int(m.group(1)) for d in discs for t in d["tracks"]
                for m in [_POS_DISC.match(str(t.get("position") or ""))] if m}
    if len(prefixed) > 1 and not sides & {"vinyl", "cassette"}:
        bare = [d for d in discs if d["tracks"] and not any(
            _POS_DISC.match(str(t.get("position") or "")) for t in d["tracks"])]
        video = [d for d in bare if all(_video_medium(t.get("position"), rel) for t in d["tracks"])]
        unprefixed = len(video) if len(video) == len(bare) else None
        by_position = len(prefixed) + (unprefixed or 0)
        # (only where the formats declare that many discs: a work's sub-tracks "1.1", "2.1" on
        # one CD are no discs; and not at all beside an audio disc listed without prefixes)
        if unprefixed is not None and count < by_position <= media:
            count = by_position
    kinds = {mc.media_kind(f.get("name")) for f in rel.get("formats") or [] if isinstance(f, dict)}
    if media < 2 or len(discs) <= media or kinds & {"vinyl", "cassette"}:
        return discs, count
    if any(_POS_DISC.match(str(t.get("position") or "")) for d in discs for t in d["tracks"]):
        return discs, count                     # numbered by position prefixes, not headings
    rows = [r for r in rel.get("tracklist") or [] if isinstance(r, dict)]
    flatten = getattr(dm, "_flatten_index_entries", None)   # a work's movements, as parse_discs
    rows = flatten(rows) if flatten else rows
    out, current = [], None
    for row in rows:
        kind = str(row.get("type_") or "track").strip().casefold()
        title = str(row.get("title") or "").strip()
        if kind == "heading" and _DISC_HEADING.match(title):
            current = {"number": len(out) + 1, "title": title, "tracks": []}
            out.append(current)
        elif kind == "track":
            if current is None:
                current = {"number": 1, "title": "", "tracks": []}
                out.append(current)
            current["tracks"].append(row)
    out = [d for d in out if d["tracks"]]
    if len(out) != media:
        return discs, count                     # the headings do not say which disc is which
    for n, d in enumerate(out, start=1):
        d["number"] = n
    return out, media


def discogs_candidate(rel, dm, whole_works=False):
    # The credit exactly as the plugin writes it (format_artist_credit honours
    # Discogs' "credited as" names and join words), plus the canonical names,
    # since files may carry either form.
    # (the rows as Discogs lists them, a work's movements each counted: what a tagger that wrote
    # the files' track total counted - _total_miscounted)
    raw_rows = len(drop_video_tracks(flatten_tracklist(rel.get("tracklist"), dm, movements=False), rel, boxed=False))
    listed = rel
    rel = discogs_one_track_movements(rel, whole_works)     # TRK-1 (the plugin's disc split too)
    artists = dm.format_artist_credit(rel.get("artists"))
    canonical = " & ".join(dm.clean_artist_name(a.get("name")) for a in rel.get("artists", [])
                           if isinstance(a, dict))
    flat = drop_video_tracks(flatten_tracklist(rel.get("tracklist"), dm), rel)
    discs, disc_count = discogs_discs(rel, dm)  # the plugin's rule, sub-headings kept on their disc
    tracks = []
    kinds = {mc.media_kind(f.get("name")) for f in rel.get("formats") or []} - {""}
    mixed_vinyl = bool(kinds & {"vinyl", "cassette"}) and bool(kinds & {"cd", "digital"})
    audio_video = _audio_video(rel)                  # (MED-16: its "BR-1" are audio tracks, as listed)
    for t in flat:
        m = _POS_DISC.match(str(t["position"]))
        tracks.append({"disc": int(m.group(1)) if m else 1, "title": t["title"], "secs": t["secs"]})
        if "index" in t:
            tracks[-1]["index"] = t["index"]          # a sub-track of an index track
            if t.get("work_secs"):
                tracks[-1]["work_secs"] = t["work_secs"]     # TRK-9: its work's length, its own none
        if not audio_video and _video_medium(t["position"], rel):
            tracks[-1]["video"] = True                # on a DVD or other video disc ("DVD1-3")
        if mixed_vinyl and _SIDE_POS.fullmatch(str(t["position"]).strip()):
            tracks[-1]["box_vinyl"] = True        # a 7" in a CD box: side A / B
    if discs and len(discs) > 1 and not any(_POS_DISC.match(str(t["position"])) for t in flat):
        # numbered by heading rows instead of position prefixes
        n = 0
        for d in discs:
            for _ in d["tracks"]:
                if n < len(tracks):
                    tracks[n]["disc"] = d["number"]
                n += 1
    # MED-11: a DVD or Blu-ray in the set (its film, its videos) is no disc of a CD rip: the
    # discs counted are those with audio tracks (Popol Vuh - Kailash, Soul Jazz: 2 CDs and a
    # DVD, scored "disc count 2 vs 3" against the 2 CDs ripped)
    audio_discs = {t["disc"] for t in tracks if not t.get("video")}
    video = any(re.search(r"\b(?:dvd|blu-?ray|hd-?dvd|vhs)\b", str(f.get("name") or ""), re.I)
                and not re.search(r"audio", " ".join(f.get("descriptions") or []), re.I)
                for f in rel.get("formats") or [])
    if video and audio_discs and len(audio_discs) < disc_count:
        disc_count = len(audio_discs)
    # MED-12: a release that is video only (the DVD of a concert, its songs listed as chapters
    # without lengths: AC/DC - Live At Donington) is no CD's (match_core.file_clues)
    video_only = bool(rel.get("formats")) and all(
        re.search(r"\b(?:dvd|blu-?ray|hd-?dvd|vhs|laserdisc|umd)\b", str(f.get("name") or ""), re.I)
        and not re.search(r"audio", " ".join([str(f.get("name") or "")] + list(f.get("descriptions") or [])), re.I)
        for f in rel.get("formats") or [])
    # a box set's discs named by the heading rows before them ("The Legacy", "The New Order")
    disc_titles, heading = {}, ""
    for row in rel.get("tracklist") or []:
        if row.get("type_") == "heading":
            heading = str(row.get("title") or "").strip()
        elif row.get("type_", "track") == "track":
            m = _POS_DISC.match(str(row.get("position") or ""))
            if m and heading and int(m.group(1)) not in disc_titles:
                disc_titles[int(m.group(1))] = heading
    labels = rel.get("labels") or []
    barcodes = {mc.norm_code(i["value"]) for i in rel.get("identifiers", [])
                if i.get("type") == "Barcode" and i.get("value")}
    year = rel.get("year") or 0
    if not year and str(rel.get("released") or "")[:4].isdigit():
        year = int(rel["released"][:4])
    # TRK-5: works listing no length, their parts lettered as one track's ("CD4-3a".."CD4-3e"
    # under "Esther's Nose Job"): the tracks read as one per work, compared only where your
    # files' discs hold exactly that (match_core.score_candidate) - never decided here
    works_view = None
    if not whole_works:
        whole = discogs_one_track_movements(listed, True)
        if whole is not listed:
            alt = discogs_candidate(listed, dm, whole_works=True)["tracks"]
            works_view = alt if len(alt) < len(tracks) else None
    return {
        **({"works_view": works_view} if works_view else {}),
        **({"whole_works": True} if whole_works else {}),
        "source": "discogs", "id": str(rel["id"]),
        "url": rel.get("uri") or f"https://www.discogs.com/release/{rel['id']}",
        "artist": artists or canonical, "artist_alt": canonical,
        # VAR-1: the artists its tracks credit (a compilation's composers: "Steve Reich", "Kyle
        # Gann" ... under performers credited on the release), each once, in order
        "track_artists": list(dict.fromkeys(
            dm.clean_artist_name(a.get("name")) for e in listed.get("tracklist") or [] if isinstance(e, dict)
            for row in [e, *(x for x in e.get("sub_tracks") or [] if isinstance(x, dict))]
            for a in row.get("artists") or [] if isinstance(a, dict) and a.get("name"))),
        "title": rel.get("title", ""), "year": year or None,
        "date": str(rel.get("released") or ""),
        "country": rel.get("country", ""),
        # CTY-2: the "Made in ..." its notes give its parts ("Made in West Germany (Booklet)")
        "notes_made_in": sorted(mc.countries_made_in(rel.get("notes") or "")),
        "label": "; ".join(sorted({dm.clean_artist_name(l.get("name")) for l in labels})),
        "catnos": {mc.norm_code(l["catno"]) for l in labels
                   if l.get("catno") and str(l["catno"]).casefold() != "none"},
        "catno_shown": ", ".join(dict.fromkeys(l["catno"] for l in labels
                                               if l.get("catno") and str(l["catno"]).casefold() != "none")),
        "barcodes": barcodes, "disc_count": disc_count, "tracks": tracks, "disc_titles": disc_titles,
        # CAT-7: the numbers it lists among its "Other" identifiers - a set's discs' own product
        # numbers ("0602557093414": Enigma - The Fall Of A Rebel Angel, disc 2) - distinctive only
        "other_codes": {k for k in (mc.norm_code(i["value"]) for i in rel.get("identifiers", [])
                                    if i.get("type") == "Other" and i.get("value"))
                        if mc.distinctive_number(k)},
        "video_only": video_only,
        "rows": raw_rows,                                   # (TRK-1: the rows before movements are one track)
        # matrix / runout, SID and label codes: compared with what the disc scans read
        "matrix": [(str(i.get("type")), str(i["value"])) for i in rel.get("identifiers", [])
                   if str(i.get("type") or "").casefold() in mc.MATRIX_KINDS and i.get("value")],
        # (EVI-8: the matrices Discogs says are on a video disc: "DVD Layer 1", "Blu-ray")
        "matrix_video": [str(i["value"]) for i in rel.get("identifiers", [])
                         if str(i.get("type") or "").casefold() in mc.MATRIX_KINDS and i.get("value")
                         and re.search(r"\b(?:dvd|blu-?ray|bd|vhs|video)\b", str(i.get("description") or ""), re.I)],
        # CLB-1: a club edition's own mark printed on its sleeve ("CRC" on the back cover: Columbia
        # House), from its identifiers - its absence from a legibly read back is evidence
        "club_marks": discogs_club_marks(rel),
        "packaging": discogs_packaging(rel),
        "formats": {k for k in (mc.media_kind(f.get("name")) for f in rel.get("formats") or []) if k},
        # the album (its master) and its format names, for Picard's preferred formats
        # (match_core.same_album, release_format_score: compared by kind only)
        "master_id": str(rel.get("master_id") or "") if rel.get("master_id") else "",
        "media_formats": discogs_format_names(rel),
        # an SACD's descriptions may name it ("CD" with "SACD", "Hybrid")
        "hires_media": mc.hires_media([f.get("name") for f in rel.get("formats") or []]
                                      + [d for f in rel.get("formats") or [] for d in f.get("descriptions") or []]),
        "sacd_media": mc.sacd_media([f.get("name") for f in rel.get("formats") or []]         # MED-3
                                    + [d for f in rel.get("formats") or [] for d in f.get("descriptions") or []]),
        "enhanced": "enhanced" in _format_words(rel),
        # a download's codecs as its format names them ("File: FLAC", "File: MP3, 320 kbps")
        "file_codecs": {d for f in rel.get("formats") or [] if str(f.get("name") or "").casefold() == "file"
                        for d in (str(x).strip().casefold() for x in f.get("descriptions") or [])
                        if d in mc.LOSSLESS_CODECS or d in mc.LOSSY_CODECS},
        # Discogs marks a bootleg "Unofficial Release" among the format's descriptions (R9:
        # Kreator - Enemy Of God Revisited, the Russian 8382890; BTBAM - Alaska)
        "unofficial": "unofficial release" in _format_words(rel),
        "genre": _genre_names(rel.get("genres") or []),
    }


# Discogs format descriptions that make a medium a sub-format in Picard's names (a CD
# described "HDCD" is MusicBrainz's "HDCD", a vinyl described '7"' its '7" Vinyl')
_DISCOGS_SUB_FORMATS = {"hdcd": "HDCD", "shm-cd": "SHM-CD", "blu-spec cd": "Blu-spec CD", "hybrid": "Hybrid SACD",
                        "enhanced": "Enhanced CD", '7"': '7" Vinyl', '10"': '10" Vinyl', '12"': '12" Vinyl'}


def discogs_format_names(rel):
    """Each Discogs format's name, made a sub-format's when its descriptions say so ('7"' on
    a vinyl, "HDCD" on a CD; "CDr" is "CD-R"), so a sized vinyl or special CD is never read
    as the generic "Vinyl" or "CD" your preferred formats name. [] when a format has no name."""
    out = []
    for f in rel.get("formats") or []:
        name = str(f.get("name") or "").strip()
        if not name:
            return []
        name = {"cdr": "CD-R"}.get(name.casefold(), name)
        subs = [_DISCOGS_SUB_FORMATS[d] for d in (str(x).strip().casefold() for x in f.get("descriptions") or [])
                if d in _DISCOGS_SUB_FORMATS and mc.media_kind(_DISCOGS_SUB_FORMATS[d]) == mc.media_kind(name)]
        out.append(subs[0] if subs else name)
    return out


def _format_words(rel):
    """A Discogs release's format names, descriptions and free text, lower case, one per item."""
    return {str(x).strip().casefold() for f in rel.get("formats") or []
            for x in [f.get("name"), f.get("text"), *(f.get("descriptions") or [])] if x}


def discogs_search(http, album, cfg, dm):
    title = mc.search_title(album["title"])
    first = mc.artist_parts(album["artist"])[0]
    short = re.split(r"\s+[-:–]\s+", title)[0].strip() or title
    searches = []
    for b in sorted(album["barcodes"]):
        for form in mc.barcode_variants(b):
            searches.append(f"barcode={q(form)}")
    catnos = album.get("catno_search", [])[:3]
    narrow = [f"catno={q(c)}&artist={q(first)}" for c in catnos]
    searches += narrow
    # The label with the number before the bare number: a number other labels share
    # fills the results first and the search stops before asking for the label
    wide = [f"label={q(label)}&catno={q(c)}" for label, c in label_catnos(album)]
    wide += [f"catno={q(c)}" for c in catnos]
    searches += wide
    if album.get("sacd_hint") and album.get("media_hint") != "vinyl":
        # MED-13: an SACD rip - Discogs files an SACD under its own format, never under CD; asked
        # before the title searches, whose first results (the LPs of its year) would end the loop
        searches.append(f"artist={q(first)}&release_title={q(title)}&format=SACD")
    if album.get("pressing_year"):
        searches.append(f"artist={q(first)}&release_title={q(title)}&year={album['pressing_year']}")
    dfmt = {"vinyl": "Vinyl", "cd": "CD", "digital": "File"}.get(album.get("media_hint") or "")
    if dfmt:                                                # the format the folder names, first
        searches.append(f"artist={q(first)}&release_title={q(title)}&format={dfmt}")
    searches.append(f"artist={q(first)}&release_title={q(title)}")
    typeless = mc.drop_release_type(title)
    if typeless != title:                                   # "Garbage EP" is listed as "Garbage"
        searches.append(f"artist={q(first)}&release_title={q(typeless)}")
    # Compilations are filed under "Various" and works under their performers,
    # so also search the title without any artist.
    searches.append(f"release_title={q(title)}")
    searches.append(f"q={q(first + ' ' + title)}")
    if short != title:
        searches.append(f"artist={q(first)}&release_title={q(short)}")
    # QRY-2: an album of "Various" credited by its track artists (VAR-1): the title with the first
    lead = next((a for a in album.get("track_artists") or () if a), "")
    if lead:
        searches.append(f"artist={q(mc.artist_parts(lead)[0])}&release_title={q(title)}")
    if album.get("folder_title"):                           # QRY-5: the folder's title, the tag's another
        searches.append(f"artist={q(first)}&release_title={q(album['folder_title'])}")
    seen, results = set(), []
    must = []                       # (MED-13: the SACD search's own finds: always fetched, below)
    # RET-1: what a search by your copy's own barcode or catalogue number finds is always fetched
    # - never cut by the title ranking below (Rick Wakeman - Zodiaque: the retail CD 5459861, found
    # by barcode and catalogue number, ranked below title-only finds of 1988 and never compared)
    # (the barcode, the number with the artist, the label with the number - never the bare number:
    # other artists' releases sharing it are no candidates, and would count as its rivals)
    coded_searches = {s for s in searches if s.startswith(("barcode=", "label="))
                      or (s.startswith("catno=") and "&artist=" in s)}
    coded = []
    # numbers read off scans: the wider searches only when the artist's found nothing (as mb_search)
    skip_wide = set(wide) if album.get("narrow_codes_first") and narrow else set()
    narrow_found = False
    for s in searches:
        if s in skip_wide and narrow_found:
            continue
        data = http.get_json(f"https://api.discogs.com/database/search?type=release&per_page=15&{s}", "discogs")
        if s in narrow and (data or {}).get("results"):
            narrow_found = True
        hits = (data or {}).get("results", [])
        for r in hits:
            if r["id"] not in seen:
                seen.add(r["id"])
                results.append(r)
                if s.endswith("&format=SACD"):
                    must.append(r)
            # (a number few releases carry: a common one - "catno=1" - names no pressing)
            if s in coded_searches and len(hits) <= RET_CODED_MAX and r not in coded \
                    and all(c["id"] != r["id"] for c in coded):
                coded.append(r)
        # (QRY-3: eight results, one of them titled as your album - a barcode's or number's finds
        # of other releases do not end the search before the title is asked)
        if len(results) >= 8 and any(mc.title_sim(album["title"], dm.split_discogs_title(r.get("title", ""))[1])
                                     > 0.6 for r in results):
            break

    by_track = set()
    if not any(mc.title_sim(album["title"], dm.split_discogs_title(r.get("title", ""))[1]) > 0.6 for r in results):
        # QRY-8: nothing titled as your album: the album tag may be wrong or missing - your most
        # distinctive track title (the longest that names something) with the artist
        named = sorted((t.get("title") or "" for t in album.get("tracks") or ()
                        if len(title_words(t.get("title") or "", most=9)) >= 2), key=len, reverse=True)
        if named and first.strip() and not _VARIOUS_HEAD.fullmatch(first.strip()):
            data = http.get_json(f"https://api.discogs.com/database/search?type=release&per_page=15"
                                 f"&artist={q(first)}&track={q(named[0])}", "discogs")
            for r in (data or {}).get("results", [])[:3]:
                if r["id"] not in seen:
                    seen.add(r["id"])
                    results.append(r)
                    by_track.add(r["id"])

    def pre(r):
        # QRY-9: Discogs joins several artists with " - " too ("Danielsson* - Fresu* - Summerwind"):
        # every place the artists may end is tried, the best split ranks the result (splitting at
        # the first alone made the title "Fresu* - Summerwind", and the album was never fetched)
        full = str(r.get("title", "") or "")
        parts = full.split(" - ")
        splits = [(" - ".join(parts[:i]), " - ".join(parts[i:])) for i in range(1, len(parts))] \
            or [dm.split_discogs_title(full)]
        s = max(0.35 * mc.artist_sim(album["artist"], dm.clean_artist_name(a)) + 0.65 * mc.title_sim(album["title"], t)
                for a, t in splits)
        return s + (0.05 if str(r.get("year") or "") == str(album["year"] or "") else 0)

    results.sort(key=pre, reverse=True)
    if album.get("artist_unknown"):
        # ARU-1: the artists the title's hits are credited to (its own key: MusicBrainz's search
        # may run beside this one)
        album["title_hit_artists_dg"] = sorted({
            dm.clean_artist_name(a) for a, t in (dm.split_discogs_title(r.get("title", "")) for r in results)
            if a.strip() and mc.title_sim(album["title"], t) >= cfg["auto_min_title"]})
    out = []
    picked = results[:cfg["discogs_detail_fetch"]]
    picked += [r for r in must[:3] if r not in picked]       # (a 2016 SACD among the 1971 LPs)
    picked += [r for r in coded[:RET_CODED_MAX] if all(p["id"] != r["id"] for p in picked)]   # (RET-1)
    picked += [r for r in results if r["id"] in by_track and all(p["id"] != r["id"] for p in picked)]   # (QRY-8)
    # QRY-10: a result titled exactly as your album, whoever it is credited to, is always compared -
    # a compilation is filed under "Various" whatever your files' album artist says, so the title
    # ranking's artist part sank it below the artist's own albums of a shorter title (All The
    # Aces - Greek Motörbastards - A Tribute To Motörhead, tagged "Motörhead": its five cassettes
    # of "All The Aces" were compared, the tribute CD never)
    whole = [r for r in results if mc.title_sim(album["title"], dm.split_discogs_title(r.get("title", ""))[1]) >= 0.95]
    picked += [r for r in whole[:3] if all(p["id"] != r["id"] for p in picked)]
    for r in picked:
        if pre(r) < 0.5 and not album["barcodes"] and not album.get("catno_search") and r["id"] not in by_track:
            continue
        det = http.get_json(f"https://api.discogs.com/releases/{r['id']}", "discogs")
        if det:
            out.append(discogs_candidate(det, dm))
    # Discogs releases the CUETools database links to your disc, or your tags link to; then
    # the release the files were tagged with before (scored like the others, not evidence)
    have = {str(c["id"]) for c in out}
    linked = toc_discogs_order(album)[:4]
    tagged = sorted(set(album.get("tag_release_discogs") or ()) - set(linked))[:4]
    for rid in linked + tagged:
        if rid not in have:
            det = http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            if det:
                out.append(discogs_candidate(det, dm))
    # Every version of the album (its Discogs master) when none of these has your
    # track count or your catalogue number.
    n_files = len(album["tracks"])
    mine = {mc.norm_code(c) for c in album.get("catnos") or ()}
    found_count = any(len(c["tracks"]) == n_files for c in out)
    found_catno = not mine or any(mine & set(c["catnos"]) for c in out)
    hint = album.get("media_hint") or ""
    want = fetch_kinds(album)
    found_format = not want or any(want & set(c.get("formats") or ()) for c in out)
    # (VIN-11: the pressing's year your folder names - "Tool - 2001 - Lateralus (2020)" - on none
    # of these: the master's versions are read for it)
    # (a record copy only - VIN-9's record_copy: for a CD the press year stays a preference, and
    # never costs a fetch)
    press = album.get("press_year") if mc.record_copy(album) else None
    found_year = not press or any(str(c.get("year") or "")[:4] == str(press) for c in out)
    year_only = bool(found_count and found_catno and found_format and not found_year)
    master = next((r.get("master_id") for r in results if r.get("master_id") and pre(r) >= 0.7), None)
    # a download among them: the master's listing tells whether it is the only one (R7)
    has_download = any(c.get("formats") == {"digital"} for c in out)
    data = None
    if master and (has_download or not (found_count and found_catno and found_format and found_year)):
        data = http.get_json(f"https://api.discogs.com/masters/{master}/versions?per_page=100", "discogs")
    if master and not (found_count and found_catno and found_format and found_year):
        have = {str(c["id"]) for c in out}
        versions = [v for v in (data or {}).get("versions", []) if str(v.get("id")) not in have]
        def vprio(v):
            return version_priority(album, catnos=[v.get("catno") or ""], country=v.get("country"),
                                    formats=str(v.get("format") or "").split(","), title=v.get("title") or "",
                                    year=v.get("released"))
        versions.sort(key=vprio)
        # With a barcode or catalogue number to compare, look further down the list (a
        # master can have a hundred pressings, and the list rarely shows barcodes). After
        # the first six it stops once one carries your code and no other listed version
        # has your catalogue number, so every pressing that shares it is still compared.
        barcodes = {mc.barcode_key(b) for b in album["barcodes"]} - {""}
        found = False
        for i, v in enumerate(versions[:MASTER_VERSIONS_WITH_CODES if (barcodes or mine) else MASTER_VERSIONS]):
            if found and i >= MASTER_VERSIONS and vprio(v)[0]:
                break
            det = http.get_json(f"https://api.discogs.com/releases/{v['id']}", "discogs")
            if det:
                cand = discogs_candidate(det, dm)
                code = bool((mine & set(cand["catnos"]))
                            or barcodes & {mc.barcode_key(b) for b in cand["barcodes"]})
                if (len(cand["tracks"]) == n_files or code
                        or (hint and hint in (cand.get("formats") or ()))):
                    out.append(cand)
                found = found or code
                if year_only and str(cand.get("year") or "")[:4] == str(press) and \
                        len(cand["tracks"]) == n_files and not cand.get("unofficial"):
                    break                      # (VIN-11: the press year's official version found: enough)
    if master and not any(len(c["tracks"]) == n_files for c in out):
        # QRY-4: none of that master's versions has your track count (a same-titled single's or
        # compilation's master came first): the next master titled as your album too
        master2 = next((r.get("master_id") for r in results if r.get("master_id")
                        and str(r.get("master_id")) != str(master) and pre(r) >= 0.7), None)
        if master2:
            data2 = http.get_json(f"https://api.discogs.com/masters/{master2}/versions?per_page=100", "discogs")
            have = {str(c["id"]) for c in out}
            vs = sorted((v for v in (data2 or {}).get("versions", []) if str(v.get("id")) not in have),
                        key=lambda v: version_priority(album, catnos=[v.get("catno") or ""], country=v.get("country"),
                                                       formats=str(v.get("format") or "").split(","),
                                                       title=v.get("title") or "", year=v.get("released")))
            for v in vs[:MASTER_VERSIONS]:
                det = http.get_json(f"https://api.discogs.com/releases/{v['id']}", "discogs")
                if det:
                    cand = discogs_candidate(det, dm)
                    if len(cand["tracks"]) == n_files:
                        out.append(cand)
    counts = _digital_count(data, "versions", None,
                            lambda v: v.get("major_formats") or [v.get("format") or ""])
    out = [dict(c, **counts.get(str(c["id"]), {})) for c in out]
    _master_years(http, album, out)
    return out


def _master_years(http, album, cands, limit=2):
    """YR-1: a Discogs pressing's album year - its master's - where the folder gives a year
    (no pressing year beside it) that this pressing's own does not match: a folder named by the
    album's original year ("1988 - Zodiaque") against its 1989 reissue. At most `limit` masters
    per album, each one request (cached)."""
    want = album.get("year")
    if not want or album.get("pressing_year"):
        return
    masters = {}
    for c in cands:
        mid = str(c.get("master_id") or "")
        if not mid or c.get("year") == want or c.get("original_year"):
            continue
        if mid not in masters:
            if len(masters) >= limit:
                continue
            try:                         # (an extra: a master not answering costs only it)
                m = http.get_json(f"https://api.discogs.com/masters/{mid}", "discogs") or {}
            except Exception:
                m = {}
            y = m.get("year") if isinstance(m, dict) else None
            masters[mid] = int(y) if str(y or "").isdigit() else 0
        if masters.get(mid):
            c["original_year"] = masters[mid]


# --------------------------------------------------------------------------
# Optional OCR
# --------------------------------------------------------------------------
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff"}


OCR_VERSION = "ocr-4"   # bump when the OCR code changes, so cached OCR is redone


# Images that are not scans of the release: covers saved from the web, rip
# screenshots and spectrum/analysis pictures ("tech.info/Au.jpg", "ksnip_...").
_NOT_A_SCAN = re.compile(r"^(cover|folder|front|albumart\w*|thumb\w*|ksnip\S*|screenshot\S*|spectr\S*|au\d*|"
                         r"expose\d*|mv|dr|dynamic\S*|\d{2,4}x\d{2,4}\S*)$", re.I)
_NOT_A_SCAN_DIR = re.compile(r"^(tech[ ._-]?info|info|spectr\S*|analysis|screens?(hots)?)$", re.I)
# Pictures saved from shops and databases, not scanned from your copy: Amazon product
# images ("71-Q6hBQwTL._UF1000,1000_QL80_.jpg", "._AC_SL1500_"), Discogs release images
# ("R-4847696-1388801849-4582.jpg"). Their barcode is some other pressing's (Samael -
# Ceremony Of Opposites: the 2021 MDD reissue's, in a folder ripped in 2005).
_WEB_IMAGE = re.compile(r"\._(?:[A-Z]{2}\d|[A-Z]{2}_)|^R-\d{3,}-\d{9,}(?:-\d+)?$", re.I)


def web_image(path):
    return bool(_WEB_IMAGE.search(Path(path).stem))


_PHYSICAL_NAME = re.compile(r"back|rear|tray|inlay|disc|disk|(?<![a-z])cd\d*(?![a-z])|obi|matrix|spine|booklet|"
                            r"inside|insert|(?<![a-z])label|sticker|case", re.I)


def scan_evidence(album_dir):
    """Does the folder hold scans of a physical copy (a back cover, tray card,
    booklet, disc or obi)? A download comes with a cover image at most, so such
    scans mean the disc was owned. Returns {"physical": bool, "why": str}."""
    try:
        from PIL import Image
    except ImportError:
        Image = None
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if not _NOT_A_SCAN_DIR.match(d)]
        for n in sorted(names):
            p = Path(dirpath) / n
            if p.suffix.lower() not in IMAGE_EXT or p.suffix.lower() == ".gif" or _NOT_A_SCAN.match(p.stem) \
                    or web_image(p):
                continue
            if _PHYSICAL_NAME.search(p.stem):
                return {"physical": True, "why": f"a scan named {p.name}"}
            if Image is not None:
                try:
                    with Image.open(p) as im:
                        w, h = im.size
                except Exception:
                    continue
                if w >= 1000 and 1.15 <= w / max(h, 1) <= 1.5:
                    return {"physical": True, "why": f"a tray-card scan ({p.name})"}
    return {"physical": False, "why": ""}


def packaging_evidence(album_dir):
    """The packaging your scans are named after: "scan-digipak.jpg", "Digi Cover.png",
    "Digibook 01.jpg", "Jewel case back.jpg" (Cynic - Carbon-Based Anatomy: the jewel case
    and digipak pressings share barcode and number; only the scans tell them apart).
    Returns a set of mc.packaging_kind values; empty when the names say nothing. A scan
    named "Inlay" or "Tray" (a jewel case's back card and tray) is a jewel case when no
    scan names another packaging (Sadist - Spellbound)."""
    out, jewel_parts = set(), False
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if not _NOT_A_SCAN_DIR.match(d)]
        for n in names:
            p = Path(dirpath) / n
            if p.suffix.lower() in IMAGE_EXT and not web_image(p):
                k = mc.packaging_kind(p.stem)
                if k:
                    out.add(k)
                elif re.search(r"(?<![a-z])(?:inlay|tray)(?![a-z])", p.stem.casefold()):
                    jewel_parts = True
    return out or ({"jewel"} if jewel_parts else set())


_EDITION_YEAR = re.compile(r"(?<![\d.])(?:19[5-9]\d|20\d\d)(?![\d.])")
# EVI-11: an image size in a folder's name ("Covers 2000x2000", "2048px", "600 dpi"): no year
_IMAGE_SIZE = re.compile(r"\d+\s*[x\u00d7]\s*\d+|\d+\s*(?:px|dpi|ppi)\b", re.I)
_EDITION_WORD = re.compile(r"\b(?:re-?issue|edition|re-?master(?:ed)?|re-?press(?:ing)?|pressing|original|first press)\b",
                           re.I)
# a catalogue number written in a folder's name, outside brackets too ("scans, A 421 (2004)")
_FOLDER_CODE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{1,6})[ -]?(\d{3,6})(?![\d])")


def _folder_codes(name) -> set:
    return {f"{m.group(1)}{m.group(2)}".casefold() for m in _FOLDER_CODE.finditer(_IMAGE_SIZE.sub(" ", str(name or "")))
            if not _EDITION_YEAR.fullmatch(m.group(2))}


def other_edition_scans(base, folder) -> bool:
    """EVI-11: a sub-folder of the album folder, holding no audio, named for another edition: the
    scans of that edition, kept for reference ("Bach - 6 Suites ... (2015 [2004])/scans, A 421
    (2004)": the 2004 CD's) - never your copy's print, so its barcode and numbers are not read.
    Another edition's name: a catalogue number the album folder's name does not carry ("A 421"),
    or a year the album folder's name gives nowhere together with an edition word ("reissue",
    "edition", "remaster" ...) or a country. Image sizes ("2000x2000", "2048px") are no years; a
    disc folder holding audio is your copy's disc."""
    try:
        rel = Path(folder).relative_to(base)
    except ValueError:
        return False
    if not rel.parts:
        return False
    own = _IMAGE_SIZE.sub(" ", Path(base).name)
    own_years, own_codes = set(_EDITION_YEAR.findall(own)), _folder_codes(own)
    at = Path(base)
    for part in rel.parts:
        at = at / part
        bare = _IMAGE_SIZE.sub(" ", part)
        years = set(_EDITION_YEAR.findall(bare))
        country = any(len(w) > 3 and w in mc._COUNTRY_NAMES for w in re.findall(r"[a-z]+", bare.casefold()))
        named = bool(_folder_codes(bare) - own_codes) or bool(
            years and not years & own_years and (_EDITION_WORD.search(bare) or country))
        if not named:
            continue
        try:
            if not any(q.suffix.lower() in AUDIO_EXT for q in at.iterdir()):
                return True
        except OSError:
            return False
    return False


def list_images(base, max_n, inventory=None):
    """Every image under the album folder (subfolders included), most likely
    to carry a barcode or catalogue number first (ocr_order: the roles whose scans paid
    off most, learned). Exact duplicate files (e.g. 'scan 1 (copy).jpg') are scanned once.

    Returns (paths, key): the key identifies exactly these image contents, so
    OCR results can be cached and reused while the images are unchanged.
    inventory (a dict, SCN-1): filled with what was found - found (image files), duplicates
    (exact copies of another found), unique (found less duplicates and unreadable), listed,
    cap, left_out (unique images after the cap, not listed: not read) and unreadable (files
    that could not be read). A copy of a listed image is no image left out."""
    import hashlib
    found = []
    for dirpath, _d, names in os.walk(base):
        if other_edition_scans(base, dirpath):
            continue                                     # EVI-11
        for n in sorted(names):
            p = Path(dirpath) / n
            if p.suffix.lower() in IMAGE_EXT and not web_image(p):
                found.append(p)
    found = ocr_order.rank(found, tie=_scan_shape)
    seen, out, digests = set(), [], []
    unreadable = duplicates = left_out = 0
    rest = []
    for k, p in enumerate(found):
        try:
            digest = hashlib.md5(p.read_bytes()).hexdigest()
        except OSError:
            unreadable += 1
            continue
        if digest in seen:
            duplicates += 1
            continue
        seen.add(digest)
        out.append(str(p))
        digests.append(digest)
        _DIGESTS[str(p)] = digest
        if max_n and len(out) >= max_n:
            rest = found[k + 1:]
            break
    if rest:
        # SCN-1: the images after the cap are not read; each is a copy of one already seen or
        # a unique image left out. Only one of a size already seen can be a copy, so only those
        # are read for their contents (a box's 80 further scans are not all read over the network)
        # (of one size, the first 64 KiB told apart before the whole: same-size scans of a box,
        # uncompressed at one resolution, differ there)
        def head(q):
            with open(q, "rb") as fh:
                return hashlib.md5(fh.read(65536)).hexdigest()
        by_size = {}                                   # size -> {path: [head, digest]} (None: not read yet)
        for p in [Path(x) for x in out]:
            try:
                by_size.setdefault(p.stat().st_size, {})[str(p)] = [None, _DIGESTS.get(str(p))]
            except OSError:
                by_size.setdefault(None, {})[str(p)] = [None, _DIGESTS.get(str(p))]
        for p in rest:
            try:
                size = p.stat().st_size
                same = by_size.setdefault(size, {})
                mine = [None, None]
                if same:
                    mine[0] = head(p)
                    for q, hd in list(same.items()):
                        try:                           # another's failing read is no fault of this one
                            if hd[0] is None:
                                hd[0] = head(q)
                            if hd[0] == mine[0]:
                                if hd[1] is None:
                                    hd[1] = hashlib.md5(Path(q).read_bytes()).hexdigest()
                                if mine[1] is None:
                                    mine[1] = hashlib.md5(p.read_bytes()).hexdigest()
                        except OSError:
                            same.pop(q, None)          # (counted already, as listed or left out)
                    # (a listed image whose size could not be told: compared by its whole contents)
                    if None in by_size and mine[1] is None:
                        mine[1] = hashlib.md5(p.read_bytes()).hexdigest()
                elif None in by_size:
                    mine[1] = hashlib.md5(p.read_bytes()).hexdigest()
            except OSError:
                unreadable += 1
                continue
            if mine[1] is not None and any(hd[1] == mine[1] for g in (same, by_size.get(None) or {})
                                           for hd in g.values()):
                duplicates += 1
                continue
            same[str(p)] = mine
            left_out += 1
    if inventory is not None:
        inventory.update(found=len(found), duplicates=duplicates,
                         unique=len(found) - duplicates - unreadable, listed=len(out), cap=max_n,
                         left_out=left_out, unreadable=unreadable)
    key = hashlib.md5((OCR_VERSION + "|" + "|".join(digests)).encode()).hexdigest()
    return out, key


# each scan's contents (md5), as list_images last read them: the per-scan cache keys
_DIGESTS = {}


def _scan_digest(path):
    import hashlib
    d = _DIGESTS.get(str(path))
    if d is None:
        try:
            d = hashlib.md5(Path(path).read_bytes()).hexdigest()
        except OSError:
            d = "path:" + str(path)                   # not readable: a reading of nothing
        _DIGESTS[str(path)] = d
    return d


def images_key(paths):
    """list_images' key for these scans (in this order)."""
    import hashlib
    return hashlib.md5((OCR_VERSION + "|" + "|".join(_scan_digest(p) for p in paths)).encode()).hexdigest()


def scan_key(path):
    """One scan's cache key: its contents and the OCR version, wherever it is in the list."""
    import hashlib
    return hashlib.md5((OCR_VERSION + "|scan|" + _scan_digest(path)).encode()).hexdigest()


def _scan_shape(p):
    """Within one role: single panels first (a back cover, tray card, obi, sticker or
    disc: up to 1.7 times as wide as tall), then the rest, such as booklet spreads.
    Alcest - Les Voyages De L'âme: 28 booklet spreads named img001-img028 came before the
    back with its sticker barcode, and only the first 15 scans are read."""
    try:
        from PIL import Image
        with Image.open(p) as im:
            w, h = im.size
    except Exception:
        return 2
    return 0 if w <= 1.7 * h else 1


def _cached(db, kind, key, compute):
    """OCR is slow (seconds per image); store its result so re-evaluating an
    album after a script fix does not redo it."""
    if db is None:
        return compute()
    db.execute("CREATE TABLE IF NOT EXISTS ocr_cache (key TEXT PRIMARY KEY, value TEXT)")
    row = db.execute("SELECT value FROM ocr_cache WHERE key=?", (f"{kind}:{key}",)).fetchone()
    if row:
        return json.loads(row[0])
    value = compute()
    db.execute("INSERT OR REPLACE INTO ocr_cache VALUES (?,?)", (f"{kind}:{key}", json.dumps(value)))
    db.commit()
    return value


def ocr_workers():
    """How many tesseract runs at once: a few, leaving one processor free."""
    return max(1, min(4, (os.cpu_count() or 2) - 1))


_POOL = threading.local()
_TESSERACT_SLOTS = None
_TESSERACT_GUARD = threading.Lock()


def _tesseract(*args, **kw):
    """subprocess.run of tesseract, no more at a time in the process than ocr_workers() (albums
    looked up at once each read their scans: their pools must not add up)."""
    import subprocess
    global _TESSERACT_SLOTS
    with _TESSERACT_GUARD:
        if _TESSERACT_SLOTS is None:
            _TESSERACT_SLOTS = threading.BoundedSemaphore(max(1, ocr_workers()))
    with _TESSERACT_SLOTS, stagetimes.stage("ocr"):
        return subprocess.run(*args, **kw)


def _pmap(fn, items):
    """[fn(x) for x in items], up to ocr_workers() at once, results in the same order.
    Called from inside a worker, it runs in turn (no pool inside a pool)."""
    items = list(items)
    n = ocr_workers()
    if n <= 1 or len(items) <= 1 or getattr(_POOL, "inside", False):
        return [fn(x) for x in items]
    from concurrent.futures import ThreadPoolExecutor

    def run(x):
        _POOL.inside = True
        try:
            return fn(x)
        finally:
            _POOL.inside = False
    with ThreadPoolExecutor(max_workers=min(n, len(items))) as pool, stagetimes.stage("ocr"):
        return list(pool.map(run, items))           # (the pool's wall time: its scans' reading)


def _tess_env():
    """tesseract's environment: one thread each (several run at once, see _pmap), unless
    you set OMP_THREAD_LIMIT yourself."""
    env = dict(os.environ)
    env.setdefault("OMP_THREAD_LIMIT", "1")
    return env


def new_scan_log():
    """What OCR read on each scan of one album, for ocr_order.record: "read" the scans
    read (not from the cache) this time, "text" each scan's readings, "barcodes" the
    barcodes decoded on each, "no_bars" the scans already decoded without a result."""
    return {"read": set(), "text": {}, "barcodes": {}, "no_bars": set()}


# SCN-1: a scan read with no text on it is cached as this, not "": before 0.8.56 a reading that
# failed in the read-ahead (_ScanReads) was cached as "" too, so a "" in the cache may be a
# failure - it is read again (once: what it gives is cached the new way). Readings with text
# keep their cached value. (A string, one space: an older TagMender sharing the cache joins it
# as a blank line, where a marker of another type would stop it.)
BLANK_READING = " "


def _read_ahead_kinds():
    """The kinds _ScanReads reads ahead: only their "" can be a failure kept as a blank page."""
    return {page_kind("text"), page_kind("spines"), "barcode-digits", "disc-rings-4"}


def _cached_reading(raw, kind):
    """A per-scan cache value as a reading; None: read it again (a "" of before 0.8.56 of a
    kind read ahead - a deep reading's "" was never a failure)."""
    v = json.loads(raw)
    if v == "" and kind in _read_ahead_kinds():
        return None
    return "" if isinstance(v, str) and not v.strip() else v


def _cache_value(v):
    return json.dumps(BLANK_READING if v == "" else v)


def each_scan(*args, **kw):
    """_each_scan, charged to the "ocr" stage of an album being timed (stagetimes): reading the scans."""
    with stagetimes.stage("ocr"):
        return _each_scan(*args, **kw)


def _each_scan(db, kind, images, read, log=None, budget_s=None, ahead=None):
    """read(path) for each scan, cached per scan (its contents and the OCR version, so a
    scan read once is not read again wherever it is in the list), several at once.
    Returns the readings in the order of IMAGES; a scan not started within budget_s
    reads as "". The scans read now (not from the cache) go to log["read"].
    ahead: a _ScanReads that may have read some of them already (the same reading,
    and its own budget for the kind); the others are read here."""
    images = [str(p) for p in images]
    keys = [f"{kind}:{scan_key(p)}" for p in images]
    vals = [None] * len(images)
    if db is not None:
        db.execute("CREATE TABLE IF NOT EXISTS ocr_cache (key TEXT PRIMARY KEY, value TEXT)")
        for i, k in enumerate(keys):
            row = db.execute("SELECT value FROM ocr_cache WHERE key=?", (k,)).fetchone()
            if row:
                vals[i] = _cached_reading(row[0], kind)
    todo = [i for i, v in enumerate(vals) if v is None]
    started = time.time()

    def one(i):
        if budget_s is not None and time.time() - started > budget_s:
            return None
        try:
            return read(images[i]) or ""
        except Exception:
            return False                               # (failed: not read, not cached)
    got = ahead.take(kind, [images[i] for i in todo]) if ahead is not None and todo else {}
    rest = [i for i in todo if images[i] not in got]
    started = time.time()                              # (the budget of what is read here)
    done = dict(zip(rest, _pmap(one, rest)))
    for i in todo:
        v = got[images[i]] if images[i] in got else done[i]
        if v is None or v is False:
            vals[i] = ""                               # over the time budget, or failed: not read
            if log is not None:
                log.setdefault("unread", set()).add(images[i])
            continue
        vals[i] = v
        if db is not None:
            db.execute("INSERT OR REPLACE INTO ocr_cache VALUES (?,?)", (keys[i], _cache_value(v)))
        if log is not None:
            log["read"].add(images[i])
    if db is not None and todo:
        db.commit()
    if log is not None:
        for p, v in zip(images, vals):
            if v:
                log["text"].setdefault(p, []).append(v)
    return vals


class _ScanReads:
    """The scans' readings (each_scan's text, spines, barcode digits and disc rings) made on
    a background pool while the databases are searched. Each reading is read the way
    each_scan reads it, so taking it from here gives the same readings - unless a time budget
    runs out under load: the barcode digits' and disc rings' budgets (BUDGETS, as each_scan's
    budget_s) start here when the kind's first reading does, not when each_scan asks, so on a
    busy machine a different set of scans may be left unread ("") than in turn. Only
    each_scan writes the cache and the album's scan log, and only for the scans it uses: a
    reading made ahead and not used (the decoded barcode settled the album: page text of
    three scans) is dropped, as never read.

    Its own read-only connection to the cache (so a scan read before is not read again)."""

    BUDGETS = {"barcode-digits": 120.0, "disc-rings-4": 60.0}

    @classmethod
    def start(cls, db, images, want_digits):
        conn = None
        if db is not None:
            try:
                files = [r[2] for r in db.execute("PRAGMA database_list") if r[1] == "main"]
            except Exception:
                return None
            if not files or not files[0]:
                return None                            # an in-memory cache: read in turn
            try:
                conn = sqlite3.connect(Path(files[0]).resolve().as_uri() + "?mode=ro", uri=True,
                                       timeout=60, check_same_thread=False)
            except sqlite3.Error:
                return None
        return cls(conn, [str(p) for p in images], want_digits)

    def __init__(self, conn, images, want_digits):
        from concurrent.futures import ThreadPoolExecutor
        self.conn, self.lock, self.closed = conn, threading.Lock(), False
        self.started = {}
        self.futures = {}
        text, spines = page_kind("text"), page_kind("spines")
        reads = {text: lambda p: ocr_text([p]), spines: lambda p: ocr_spines([p]),
                 "barcode-digits": lambda p: ocr_barcode_digits([p]),
                 "disc-rings-4": lambda p: ocr_disc_rings([p])}
        # what _process reads for sure first (the first three scans' page text, which is all
        # it reads when the decoded barcode settles the album, every disc), the rest after
        order = [(text, p) for p in images[:3]] + [(spines, p) for p in images[:3]]
        order += [("disc-rings-4", p) for p in images[:40]]
        if want_digits:
            order += [("barcode-digits", p) for p in images[:15]]
        order += [(text, p) for p in images[3:]] + [(spines, p) for p in images[3:]]
        self.pool = ThreadPoolExecutor(max_workers=ocr_workers(), thread_name_prefix="scan-reads")
        for kind, p in order:
            self.futures[(kind, p)] = self.pool.submit(self._one, kind, p, reads[kind])

    def _one(self, kind, path, read):
        with self.lock:
            if self.closed:
                return None
            began = self.started.setdefault(kind, time.time())
            if self.conn is not None:
                try:
                    row = self.conn.execute("SELECT value FROM ocr_cache WHERE key=?",
                                            (f"{kind}:{scan_key(path)}",)).fetchone()
                except sqlite3.Error:
                    row = None
                if row:
                    v = _cached_reading(row[0], kind)
                    if v is not None:          # (a "" of before 0.8.56: read again - SCN-1)
                        return v
        budget = self.BUDGETS.get(kind)
        if budget is not None and time.time() - began > budget:
            return None
        _POOL.inside = True                            # (no pool inside this pool)
        try:
            return read(path) or ""
        except Exception:
            return False                               # SCN-1: failed - not read, not cached (each_scan)
        finally:
            _POOL.inside = False

    def take(self, kind, paths):
        """{path: reading (None: over the kind's budget)} for the paths read here."""
        out = {}
        for p in paths:
            fut = self.futures.get((kind, str(p)))
            if fut is None or fut.cancelled():
                continue
            try:
                out[str(p)] = fut.result()
            except Exception:                          # (cancelled meanwhile)
                continue
        return out

    def close(self, wait=False):
        """Readings not started are dropped; one under way finishes on its own (never kept).
        Not waited for (wait=False, the album's normal end): those readings, at most one scan
        per pool worker, may still run while the next album's reads start, briefly using more
        OCR workers than ocr_workers(); they write nothing. abort() waits for them."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.conn is not None:
                self.conn.close()
        self.pool.shutdown(wait=wait, cancel_futures=True)

    def abort(self):
        """The look-up was given up: nothing left running once this returns."""
        self.close(wait=True)
        self.pool.shutdown(wait=True)


class _DiscogsAhead:
    """discogs_search(http, album, ...) on one worker thread, with a clone of the Http
    (Http.thread_clone: the pacing, down and breaker state shared, its own connection to the
    cache). result() waits for it and returns its candidates or raises what it raised."""

    @classmethod
    def start(cls, http, album, cfg, dm):
        # (an Http: a test's stand-in has no thread_clone and is searched in turn)
        clone = http.thread_clone() if callable(getattr(http, "thread_clone", None)) else None
        return cls(clone, album, cfg, dm) if clone is not None else None

    def __init__(self, clone, album, cfg, dm):
        self.clone, self.value, self.error = clone, None, None
        self.thread = threading.Thread(target=self._run, args=(album, cfg, dm), name="discogs-search", daemon=True)
        self.thread.start()

    def _run(self, album, cfg, dm):
        try:
            self.value = discogs_search(self.clone, album, cfg, dm)
        except BaseException as exc:
            self.error = exc

    def result(self):
        self.thread.join()
        if self.error is not None:
            raise self.error
        return self.value

    def abort(self):
        self.clone._stop.set()                         # its next request is not made
        self.thread.join()

    def close(self):
        self.thread.join()
        self.clone.close_clone()


def decoded_barcodes(*args, **kw):
    """_scan_barcodes, charged to the "ocr" stage of an album being timed (stagetimes): reading the scans."""
    with stagetimes.stage("ocr"):
        return _scan_barcodes(*args, **kw)


def _scan_barcodes(db, images, log=None):
    """ocr_barcodes(images), cached for exactly these scans ("barcodes4"), with the scan
    each code was decoded on noted in log["barcodes"]. Older readings ("barcodes2",
    "barcodes3") are read again once: their codes were not checked against the bars'
    widths (BAR-18), so a misreading zbar gave may be among them."""
    images = [str(p) for p in images]
    if not images:
        return set()
    key = images_key(images)

    def compute():
        codes = sorted(ocr_barcodes(images))           # (albums looked up at once share _DECODED_ON)
        where = {c: [p for p in list(_DECODED_ON.get(c, ())) if p in images] for c in codes}
        return {"codes": codes, "from": {c: min(images.index(p) for p in on) for c, on in where.items() if on}}
    value = _cached(db, "barcodes4", key, compute)
    if isinstance(value, list):                        # a reading stored as the codes alone
        value = {"codes": value, "from": {}}
    found = set(value.get("codes") or ())
    if log is not None:
        for c, i in (value.get("from") or {}).items():
            if isinstance(i, int) and 0 <= i < len(images):
                log["barcodes"].setdefault(str(images[i]), set()).add(c)
        if not found:
            log["no_bars"].update(str(p) for p in images)
    return found


# the scan each barcode ocr_barcodes returned was decoded on (set as it returns)
_DECODED_ON = {}


def barcode_from_symbol(kind, data):
    """The barcode a decoded symbol stands for, or "" when its check digit fails (noise).
    A UPC-E is kept as the UPC-A it is short for: that is how the databases list it."""
    code = re.sub(r"\D", "", str(data or ""))
    if not mc.valid_barcode(code, kind):
        return ""
    # zbar may hand a UPC-E back already expanded (12 or 13 digits): kept as read
    return mc.upce_to_upca(code) if kind == "UPCE" and len(code) == 8 else code


def _decoded_barcodes(decode, image, symbols):
    """zbar's codes on one image, each checked against the bars' own widths (BAR-18): a
    code the widths read clearly the same way on most lines replaces a different one zbar
    gave, as zbar can misread clean bars into a code that passes the check digit (XTC -
    Oranges & Lemons, MFSL: "015115768820" and, smaller, "015175768280" for the printed
    0 15775 16822 0). Where the widths read nothing, zbar's code is kept."""
    found = set()
    for d in decode(image, symbols=symbols):
        code = barcode_from_symbol(d.type, d.data.decode("ascii", "ignore"))
        if code:
            found.add(code)
    if found:
        measured = barcode_by_widths(image)
        if measured and not {mc.barcode_key(c) for c in found} & {mc.barcode_key(measured)}:
            found = {measured}
    return found


_EAN_L = {"0001101": 0, "0011001": 1, "0010011": 2, "0111101": 3, "0100011": 4,
          "0110001": 5, "0101111": 6, "0111011": 7, "0110111": 8, "0001011": 9}
_EAN_R = {"".join("1" if b == "0" else "0" for b in k): v for k, v in _EAN_L.items()}
_EAN_G = {k[::-1]: v for k, v in _EAN_R.items()}
# the first digit of an EAN-13, from the L (odd) / G (even) parities of the left six
_EAN_FIRST = {"LLLLLL": 0, "LLGLGG": 1, "LLGGLG": 2, "LLGGGL": 3, "LGLLGG": 4,
              "LGGLLG": 5, "LGGGLL": 6, "LGLGLG": 7, "LGLGGL": 8, "LGGLGL": 9}


def _ean_from_runs(runs):
    """The EAN-13 (a UPC-A as 13 digits) that 59 alternating bar/space widths spell, read
    left to right, or "" (a digit no pattern fits, a parity no first digit has, a failed
    check digit)."""
    if len(runs) != 59:
        return ""
    left, right, parity = [], [], ""
    for i, base in enumerate([3 + 4 * k for k in range(6)] + [32 + 4 * k for k in range(6)]):
        group = runs[base:base + 4]
        total = sum(group)
        modules = [max(1, round(w * 7 / total)) for w in group]
        if sum(modules) != 7 or max(modules) > 4:
            return ""
        # a digit starts with a space on the left half, with a bar on the right half
        pattern = "".join(str(1 - (base + j) % 2) * m for j, m in enumerate(modules))   # (even runs: bars)
        if i < 6:
            if pattern in _EAN_L:
                left.append(_EAN_L[pattern])
                parity += "L"
            elif pattern in _EAN_G:
                left.append(_EAN_G[pattern])
                parity += "G"
            else:
                return ""
        elif pattern in _EAN_R:
            right.append(_EAN_R[pattern])
        else:
            return ""
    if parity not in _EAN_FIRST:
        return ""
    code = "".join(map(str, [_EAN_FIRST[parity]] + left + right))
    return code if mc.valid_barcode(code) else ""


def barcode_by_widths(image, rows=24):
    """The EAN-13 / UPC-A an image of one barcode spells by its bars' widths, measured along
    `rows` lines across the bars (upright or sideways, either way round): the code most lines
    read, when at least three read it and no other code as often; else "". A check on zbar,
    not a decoder of whole pages (lines through a picture beside the bars read nothing)."""
    try:
        from PIL import Image, ImageOps
        gray = ImageOps.grayscale(image)
    except Exception:
        return ""
    counts = {}
    for turned in (False, True):
        g = gray.transpose(Image.Transpose.ROTATE_90) if turned else gray      # sideways bars
        w, h = g.size
        if w < 95 or h < 4:
            continue
        data = g.tobytes()
        for k in range(rows):
            y = int(h * (0.15 + 0.7 * k / max(1, rows - 1)))
            line = data[y * w:(y + 1) * w]
            lo, hi = min(line), max(line)
            if hi - lo < 60:
                continue
            for cut in ((lo + hi) // 2, lo + (hi - lo) * 3 // 5):
                dark = [v < cut for v in line]
                if True not in dark:
                    continue
                s = dark.index(True)
                runs, n = [], 1
                for a, b in zip(dark[s:], dark[s + 1:]):
                    if a == b:
                        n += 1
                    else:
                        runs.append(n)
                        n = 1
                runs.append(n)
                # runs[0] is a bar; the barcode is the 59 runs from some bar on (a picture
                # or a frame beside it adds runs either side), its guards a module wide
                read = set()
                for i in range(0, len(runs) - 58, 2):
                    seq = runs[i:i + 59]
                    module = sum(seq) / 95
                    if module < 1 or any(not 0.4 * module <= x <= 2.2 * module for x in seq[:3] + seq[-3:]):
                        continue
                    read |= {c for c in (_ean_from_runs(seq), _ean_from_runs(seq[::-1])) if c}
                for code in read:
                    counts[code] = counts.get(code, 0) + 1
    if not counts:
        return ""
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    best, n = ranked[0]
    return best if n >= 3 and (len(ranked) == 1 or ranked[1][1] < n) else ""


def _barcode_variants(im):
    """Progressively more effortful versions of one scan. A barcode is often a
    small part of a big page, slightly blurred, or tiny: enlarge it, sharpen
    it, and try each part of the page on its own."""
    from PIL import Image, ImageFilter, ImageOps
    gray = ImageOps.grayscale(im)
    yield gray
    enhanced = ImageOps.autocontrast(gray).filter(ImageFilter.UnsharpMask(radius=2, percent=180))
    yield enhanced
    w, h = gray.size
    longest = max(w, h)
    for scale in (2, 3):
        if longest * scale <= 6500:
            yield enhanced.resize((w * scale, h * scale), Image.LANCZOS)
    # overlapping tiles (3x3 grid, 50% overlap), each enlarged to ~2400px
    tw, th = w // 2, h // 2
    for gx in range(3):
        for gy in range(3):
            x0, y0 = min(gx * tw // 2 * 1, w - tw), min(gy * th // 2 * 1, h - th)
            tile = enhanced.crop((x0, y0, x0 + tw, y0 + th))
            factor = max(1.0, min(3.0, 2400 / max(tile.size)))
            if factor > 1.0:
                tile = tile.resize((int(tile.size[0] * factor), int(tile.size[1] * factor)), Image.LANCZOS)
            yield tile


def ocr_barcodes(paths, per_image_s=8.0, total_s=40.0, patches_s=60.0):
    """Decode product barcodes from scans. Returns validated codes only.

    Stops at the first image that yields one. Time-boxed (the bar patches of all
    scans in `patches_s`, then whole pages in `total_s`), because an image with no
    readable barcode would otherwise cost the full multi-pass search."""
    try:
        from PIL import Image
        from pyzbar.pyzbar import decode, ZBarSymbol
    except ImportError:
        return set()
    symbols = [ZBarSymbol.EAN13, ZBarSymbol.EAN8, ZBarSymbol.UPCA, ZBarSymbol.UPCE]

    def codes_in(img):
        found = set()
        for rotation in (0, 90, 180, 270):
            v = img if rotation == 0 else img.rotate(rotation, expand=True)
            try:
                found |= _decoded_barcodes(decode, v, symbols)
            except Exception:
                continue
            if found:
                break
        return found

    # First where barcodes ARE: the bar patches of every scan, found cheaply and decoded
    # on their own (Enslaved - Axioma Ethica Odini: nine 7019x5100 scans; the whole-page
    # passes used the time budget up before the 8th, the back of the digipak). Upright or
    # sideways, the bars cut out alone first: zbar fails on a printed frame or a busy
    # picture beside them, which page passes cannot avoid.
    with_bars, started = [], time.time()
    for p in paths:
        if time.time() - started > patches_s:
            break
        try:
            im = Image.open(p)
            im.load()
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
        except Exception:
            continue
        patches = barcode_patches(im)
        if patches:
            with_bars.append(p)
        for g, box, _turned in patches:
            if time.time() - started > patches_s:
                break                              # a scan full of bar-like lines: stop within it too
            for crop in _bar_crops(g, box):
                try:
                    hit = _decoded_barcodes(decode, crop, symbols)
                except Exception:
                    continue
                if hit:
                    return _decoded_on(hit, p)
            x0, y0, x1, y1 = box
            bw, bh = x1 - x0, y1 - y0
            crop = g.crop((int(max(0, x0 - bw * 0.3)), int(max(0, y0 - bh * 0.5)),
                           int(min(g.width, x1 + bw * 0.3)), int(min(g.height, y1 + bh * 0.8))))
            for variant in list(_barcode_variants(crop))[:4]:
                hit = codes_in(variant)
                if hit:
                    return _decoded_on(hit, p)
    # then whole pages, those with bar patches first: within the time box, the likely
    # scans are read before a run of booklet pages uses it up (Alcest - Les Chants De
    # L'aurore: the obi was the tenth of ten scans)
    paths = with_bars + [p for p in paths if p not in with_bars]
    started = time.time()
    for p in paths:
        if time.time() - started > total_s:
            break
        try:
            im = Image.open(p)
            im.load()
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
        except Exception:
            continue
        t_img = time.time()
        small = max(im.size) < 1000          # too few pixels for the heavy passes
        hit = set()
        for n, variant in enumerate(_barcode_variants(im)):
            if n >= 2 and small:
                break
            for rotation in (0, 90, 180, 270):
                if time.time() - t_img > per_image_s:
                    break
                v = variant if rotation == 0 else variant.rotate(rotation, expand=True)
                try:
                    hit |= _decoded_barcodes(decode, v, symbols)
                except Exception:
                    continue
                if hit:
                    break
            if hit or time.time() - t_img > per_image_s:
                break
        if hit:
            return _decoded_on(hit, p)
    return set()


def _decoded_on(codes, path):
    for c in codes:
        _DECODED_ON.setdefault(c, set()).add(str(path))
    return codes


_LANGS = None


def ocr_langs():
    """English, plus Russian and Japanese when their tesseract packs are installed
    (tesseract-ocr-rus, tesseract-ocr-jpn): FONO sleeves, Japanese obi strips."""
    global _LANGS
    if _LANGS is None:
        import subprocess
        try:
            have = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True,
                                  timeout=30).stdout.split()
        except Exception:
            have = []
        _LANGS = "+".join(x for x in ("eng", "rus", "jpn") if x in have) or "eng"
    return _LANGS


# OCR-3: each scan is read in its own script. The language packs of scripts other than the
# Latin alphabet, by the script tesseract's OSD names; every other pack is a Latin one.
_SCRIPT_PACKS = {"Cyrillic": {"rus", "ukr", "bul", "srp", "mkd", "bel"},
                 "Japanese": {"jpn", "jpn_vert"}, "Hiragana": {"jpn", "jpn_vert"},
                 "Katakana": {"jpn", "jpn_vert"},
                 "Han": {"chi_sim", "chi_tra", "chi_sim_vert", "chi_tra_vert", "jpn", "jpn_vert"},
                 "Hangul": {"kor", "kor_vert"}, "Greek": {"ell", "grc"}, "Arabic": {"ara", "fas", "urd"},
                 "Hebrew": {"heb", "yid"}}
_NON_LATIN = set().union(*_SCRIPT_PACKS.values())
OSD_MIN_CONFIDENCE = 1.0      # under it OSD's script is a guess (a German label read as "Japanese, 0.25")
PAGE_OCR = "p3"               # the page text's and spines' reading (OCR-3: colour, own script); in their kinds


def page_kind(base):
    """The cache kind of a page reading ("text", "spines", "cover"): the reading's version and
    the language set, so readings made another way (greyscale, every pack at once) are not reused."""
    return f"{base}-{PAGE_OCR}-{ocr_langs()}"


def _latin_langs(langs):
    """The Latin-alphabet packs of a language set ("eng+deu" of "eng+deu+rus+jpn"), English
    at least."""
    return "+".join([x for x in langs.split("+") if x not in _NON_LATIN] or ["eng"])


def _open_reduced(path, box):
    """A scan in colour (RGB), at most BOX pixels, reduced BEFORE it is converted (a JPEG
    decoded at a fraction of its size, the rest shrunk first), so a 6000 x 6000 scan is never
    held in colour at full size. Returns (image, its original size, its dpi or None)."""
    from PIL import Image
    with Image.open(path) as src:
        size, dpi = src.size, src.info.get("dpi")
        try:
            src.draft("RGB", box)                     # (JPEG: decoded reduced; others: no-op)
        except Exception:
            pass
        im = src
        if im.mode not in ("1", "P"):                 # (palette images are shrunk in colour)
            try:
                im = im.copy()
                im.thumbnail(box)
            except Exception:
                im = src
        im = im.convert("RGB")
    im.thumbnail(box)
    return im, size, dpi


def _page_image(path):
    """A scan as tesseract reads it best: in colour (tesseract picks the channel the print
    stands out in; a greyscale copy loses blue-on-black print: Popol Vuh's label) at most
    2400 pixels, with its resolution carried over. Returns (image, save options)."""
    im, (w, _h), dpi = _open_reduced(path, (2400, 2400))
    opts = {}
    try:
        if dpi and float(dpi[0]) >= 50:
            opts["dpi"] = (round(float(dpi[0]) * im.size[0] / max(w, 1)),) * 2
    except (TypeError, ValueError, IndexError):
        pass
    return im, opts


def scan_script(png):
    """The script tesseract's OSD finds on an image file ("Latin", "Cyrillic", "Japanese"...),
    or "" when it finds none (too little text) or is unsure (OSD_MIN_CONFIDENCE)."""
    try:
        r = _tesseract(["tesseract", str(png), "stdout", "--psm", "0"], capture_output=True, text=True,
                       timeout=30, env=_tess_env())
    except Exception:
        return ""
    m = re.search(r"^Script: (\w+)\s*$", r.stdout or "", re.M)
    c = re.search(r"^Script confidence: ([\d.]+)", r.stdout or "", re.M)
    if not m or not c or float(c.group(1)) < OSD_MIN_CONFIDENCE:
        return ""
    return m.group(1)


def _osd_script(im, opts, png=None):
    """scan_script of a page image (_page_image's), on a copy at most 1600 pixels: OSD on a
    whole 2400-pixel back cover took over a second, on that copy about half."""
    import tempfile
    if png is not None and max(im.size) <= 1600:
        return scan_script(png)
    small = im.copy()
    small.thumbnail((1600, 1600))
    o = dict(opts)
    if "dpi" in o:
        o["dpi"] = (max(50, round(o["dpi"][0] * small.size[0] / max(im.size[0], 1))),) * 2
    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
        small.save(tmp.name, **o)
        return scan_script(tmp.name)


def _tess_page(png, langs, timeout=120):
    """tesseract's sparse-text reading of an image file in LANGS: (text, words), words being
    (confidence, word) of each word read."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "page")
        _tesseract(["tesseract", str(png), out, "--psm", "11", "-l", langs, "txt", "tsv"],
                   capture_output=True, text=True, timeout=timeout, env=_tess_env())
        try:
            text = Path(out + ".txt").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        words = []
        try:
            for row in Path(out + ".tsv").read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
                f = row.split("\t")
                if len(f) >= 12 and f[0] == "5" and f[11].strip():
                    try:
                        words.append((float(f[10]), f[11].strip()))
                    except ValueError:
                        continue
        except OSError:
            pass
    return text, words


_LATIN_WORD = re.compile(r"[A-Za-z][a-z]{2,}|[A-Z]{3,}")


def _latin_poor(words):
    """Too little read in the Latin alphabet to trust: fewer than three sure (confidence 70)
    words of three letters or codes."""
    good = [w for c, w in words if c >= 70 and (_LATIN_WORD.fullmatch(w.strip(".,:;()'\"")) or
                                                _CODE_LIKE.fullmatch(w.strip(".,:;()")))]
    return len(good) < 3


def _sure_chars(words):
    """How much a reading read for sure: the letters and digits of its words of confidence 70
    (not the long-vowel marks and dots noise reads as "ーー")."""
    return sum(n for c, w in words if c >= 70
               for n in [sum(ch.isalnum() and ch not in "ー〜・" for ch in w)] if n)


# OCR-3: one decision per scan and language set, shared by its page text and its spines:
# (scan digest, language set) -> (the packs chosen, the page text). The first to ask reads the
# page (one OSD a scan); the other waits for it and takes its reading. The newest 256 kept.
_SCAN_PAGES = {}
_SCAN_PAGE_LOCKS = {}
_SCAN_PAGES_GUARD = threading.Lock()
_SCAN_PAGES_MAX = 256


def _read_page(path):
    """scan_page's reading, not shared: (packs chosen, text)."""
    import tempfile
    langs = ocr_langs()
    latin = _latin_langs(langs)
    im, opts = _page_image(path)
    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
        im.save(tmp.name, **opts)
        if latin == langs:
            return latin, _tess_page(tmp.name, latin)[0]
        script = _osd_script(im, opts, tmp.name)
        own = [x for x in langs.split("+") if x in _SCRIPT_PACKS.get(script, ())]
        if script == "Latin":
            return latin, _tess_page(tmp.name, latin)[0]
        if own:
            chosen = "+".join(own + ["eng"])
            return chosen, _tess_page(tmp.name, chosen)[0]
        text, words = _tess_page(tmp.name, latin)
        if _latin_poor(words):
            text_all, words_all = _tess_page(tmp.name, langs)
            if _sure_chars(words_all) >= max(6, 1.5 * _sure_chars(words) + 1):
                # the Latin reading is kept with it: what it read is never lost
                return langs, text_all + "\n" + text
        return latin, text


def scan_page(path):
    """OCR-3: one scan's page text, read in its own script. Returns (langs, text). With only
    Latin packs set, it is read in those. Otherwise OSD names the script: Latin is read in
    the Latin packs alone, another script in its packs and English; with no sure script, in
    the Latin packs first and, only when that reads too little, in every pack too, which is
    kept (with the Latin reading) when it reads clearly more for sure. A Latin cover is never
    read only through every pack at once. Read once a scan: its spines (scan_langs) take the
    packs chosen here."""
    key = (_scan_digest(path), ocr_langs())
    with _SCAN_PAGES_GUARD:
        lock = _SCAN_PAGE_LOCKS.setdefault(key, threading.Lock())
    with lock:
        with _SCAN_PAGES_GUARD:
            got = _SCAN_PAGES.get(key)
        if got is None:
            got = _read_page(path)
            with _SCAN_PAGES_GUARD:
                _SCAN_PAGES[key] = got
                while len(_SCAN_PAGES) > _SCAN_PAGES_MAX:
                    old = next(iter(_SCAN_PAGES))
                    _SCAN_PAGES.pop(old)
                    _SCAN_PAGE_LOCKS.pop(old, None)
    return got


def scan_langs(path):
    """The packs a scan's spines are read in: those its page text was read in (scan_page,
    which reads the page now when nobody has yet). Only Latin packs set: those, unread."""
    langs = ocr_langs()
    latin = _latin_langs(langs)
    if latin == langs:
        return latin
    try:
        return scan_page(path)[0]
    except Exception:
        return latin


def ocr_spines(paths):
    """Text printed along the spines of a CD tray card (catalogue numbers often
    appear only there), which page OCR misses: it runs sideways. Each side strip
    of a landscape scan is cut off, turned upright, enlarged and read."""
    import subprocess
    import tempfile
    try:
        from PIL import Image
    except ImportError:
        return ""
    chunks = []
    for p in paths:
        try:
            with Image.open(p) as src:
                w, h = src.size
        except Exception:
            continue
        spread = w / max(h, 1) >= 1.8 and w >= 1200
        if not spread and (not (1.15 <= w / max(h, 1) <= 1.6) or w < 600):
            continue                                   # tray cards are about 151 x 118 mm
        try:
            # in colour, as the page, and in the packs its page was read in (OCR-3); never
            # larger than read (a spread at 3600, a tray card's strips at 3000 tall at most)
            im = _open_reduced(p, (3600, 3600) if spread else (int(4000 * w / max(h, 1)), 4000))[0]
            langs = scan_langs(p)
        except Exception:
            continue
        w, h = im.size
        if spread:
            # a digipak or booklet spread scanned open: its spine runs down the middle
            # (Cryptopsy - Tome II: "HHR 2018-23" only there). Read the whole spread sideways.
            whole = im.copy()
            whole.thumbnail((3600, 3600))
            for angle in (90, 270):
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
                        whole.rotate(angle, expand=True).save(tmp.name)
                        r = _tesseract(["tesseract", tmp.name, "stdout", "--psm", "11", "-l", langs],
                                           capture_output=True, text=True, timeout=120, env=_tess_env())
                    chunks.append(r.stdout)
                except Exception:
                    continue
            continue
        strip_w = max(int(w * 0.07), 30)
        for box in ((0, 0, strip_w, h), (w - strip_w, 0, w, h)):
            strip = im.crop(box)
            scale = max(1.0, min(3.0, 3000 / h))
            if scale > 1.0:
                strip = strip.resize((int(strip.size[0] * scale), int(strip.size[1] * scale)))
            for angle in (90, 270):
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
                        strip.rotate(angle, expand=True).save(tmp.name)
                        r = _tesseract(["tesseract", tmp.name, "stdout", "--psm", "11", "-l", langs],
                                           capture_output=True, text=True, timeout=60, env=_tess_env())
                    chunks.append(r.stdout)
                except Exception:
                    continue
    return "\n".join(chunks)


def barcode_regions(im, max_regions=3):
    """Where barcodes are on a scan: patches of dense vertical bars (strong horizontal
    contrast, weak vertical contrast), found on a small copy. Returns boxes in the
    image's own pixels, largest first. Needs numpy; without it, none."""
    try:
        import numpy as np
        from PIL import ImageFilter
    except ImportError:
        return []
    from collections import deque
    g = im.convert("L")
    W, H = g.size
    s = 1200 / max(W, H, 1)
    a = np.asarray(g.resize((max(1, int(W * s)), max(1, int(H * s)))), dtype=np.float32)
    if a.shape[0] < 3 or a.shape[1] < 3:
        return []
    gx = np.abs(np.diff(a, axis=1))[:-1, :]
    gy = np.abs(np.diff(a, axis=0))[:, :-1]
    energy = Image_from(np.uint8(np.clip(np.clip(gx - gy, 0, None) * 2, 0, 255))).filter(ImageFilter.BoxBlur(6))
    m = np.asarray(energy) > 60
    h, w = m.shape
    seen = np.zeros_like(m, bool)
    found = []
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            if not m[y, x] or seen[y, x]:
                continue
            q, ys, xs = deque([(y, x)]), [], []
            seen[y, x] = True
            while q:
                cy, cx = q.popleft()
                ys.append(cy)
                xs.append(cx)
                for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                    if 0 <= ny < h and 0 <= nx < w and m[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        q.append((ny, nx))
            x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
            bw, bh = x1 - x0, y1 - y0
            if len(ys) > 150 and bw > 20 and bh > 8 and len(ys) > 0.5 * bw * bh:
                found.append((len(ys), (x0 / s, y0 / s, x1 / s, y1 / s)))
    found = _merge_bar_rows(found)
    found.sort(reverse=True)
    return [b for _n, b in found[:max_regions]]


def _merge_bar_rows(found):
    """Patches side by side on one row joined into one: wide black bars have no edges
    inside, so a big barcode is found as two or three pieces (Lamb of God - Omens, Alcest's
    obi). `found` holds (pixels, box) pairs; the joined patch sums the pixels."""
    found = list(found)
    joined = True
    while joined:
        joined = False
        for i in range(len(found)):
            for j in range(i + 1, len(found)):
                (na, a), (nb, b) = found[i], found[j]
                overlap = min(a[3], b[3]) - max(a[1], b[1])
                gap = max(a[0], b[0]) - min(a[2], b[2])
                if overlap >= 0.5 * min(a[3] - a[1], b[3] - b[1]) and gap <= 0.6 * max(a[3] - a[1], b[3] - b[1]):
                    found[i] = (na + nb, (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])))
                    del found[j]
                    joined = True
                    break
            if joined:
                break
    return found


def barcode_patches(im, max_regions=3):
    """The barcodes on a scan, each with its bars standing upright: (grey image, box,
    turned) triples. A barcode printed sideways, along a tray card's edge (BTBAM - The Great
    Misdirect), is found on the scan turned a quarter."""
    from PIL import Image
    g = im.convert("L")
    out = [(g, b, False) for b in barcode_regions(g, max_regions)]
    turned = g.transpose(Image.ROTATE_90)
    out += [(turned, b, True) for b in barcode_regions(turned, max_regions)]
    return out


def _bars_span(g, box):
    """Where the bars of the barcode found at `box` start and end, as (left, right,
    module, inner left, inner right; see _lone_edge_lines): walked out along the middle rows from the patch until a white gap wider
    than any inside it (the quiet zone round a barcode is 7+ bar widths; inside, gaps
    are at most 4). The patch found may be half the code, or run into a printed frame
    (Candlemass's digipak). None when the patch holds no bars."""
    import numpy as np
    x0, y0, x1, y1 = (int(v) for v in box)
    bw, bh = x1 - x0, y1 - y0
    lo, hi = int(max(0, x0 - 1.5 * bw)), int(min(g.width, x1 + 1.5 * bw))
    top, bottom = int(y0 + bh * 0.3), int(y1 - bh * 0.3)
    if hi - lo < 10 or bottom <= top:
        return None
    profile = np.asarray(g.crop((lo, top, hi, bottom)), dtype=np.float32).mean(axis=0)
    inside = profile[x0 - lo:x1 - lo]
    if len(inside) < 10:
        return None
    p10, p90 = np.percentile(inside, [10, 90])
    if p90 - p10 < 30:
        return None
    dark = profile < (p10 + p90) / 2
    gaps, run = [], 0
    for d in dark[x0 - lo:x1 - lo]:
        if not d:
            run += 1
        elif run:
            gaps.append(run)
            run = 0
    marks = np.nonzero(dark)[0]
    if not gaps or not len(marks):
        return None
    quiet = max(4.0, 1.6 * max(gaps))
    start = int(marks[np.argmin(np.abs(marks - ((x0 + x1) // 2 - lo)))])
    left = right = start
    for i in range(start, len(dark)):
        if dark[i]:
            right = i
        elif i - right > quiet:
            break
    for i in range(start, -1, -1):
        if dark[i]:
            left = i
        elif left - i > quiet:
            break
    module = max(1, min(gaps))
    inner_left, inner_right = _lone_edge_lines(dark, left, right, module)
    return lo + left, lo + right + 1, module, lo + inner_left, lo + inner_right + 1


def _lone_edge_lines(dark, left, right, module):
    """The span without a lone line at either end: a frame drawn a few bar widths from
    the bars is walked into as one more bar. Returns (left, right) inside it; the
    same ends when there is none."""
    def next_run(i, step):
        while left <= i <= right and dark[i]:
            i += step
        gap = 0
        while left <= i <= right and not dark[i]:
            i, gap = i + step, gap + 1
        return i, gap
    i, gap = next_run(left, 1)
    inner_left = i if gap >= 3 * module and i < right else left
    i, gap = next_run(right, -1)
    inner_right = i if gap >= 3 * module and i > inner_left else right
    return inner_left, inner_right


def _bar_crops(g, box):
    """Crops of one barcode for the decoder, closest first, each in a white margin: the
    bars alone (a frame, a sticker's edge or a busy picture beside them stops zbar), then
    slightly narrower and wider spans, as the patch found is seldom exact; small ones
    also enlarged."""
    from PIL import Image, ImageOps
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    spans = []
    found = _bars_span(g, box)
    if found:
        left, right, module, inner_left, inner_right = found
        spans.append((left - 2 * module, right + 2 * module))
        if (inner_left, inner_right) != (left, right):         # without a frame's line
            spans += [(inner_left - module, inner_right + module), (inner_left - module, right + 2 * module),
                      (left - 2 * module, inner_right + module)]
    spans += [(x0 - bw * m, x1 + bw * m) for m in (-0.02, 0.03, 0.1, 0.2, 0.35)]
    for a, b in spans:
        a, b = int(max(0, a)), int(min(g.width, b))
        for inset in (0.1, 0.3):
            c = g.crop((a, int(y0 + bh * inset), b, int(y1 - bh * inset)))
            if c.width < 8 or c.height < 4:
                continue
            bare = c
            c = ImageOps.expand(c, border=max(12, int((b - a) * 0.08)), fill=255)
            yield c
            if c.width < 900:
                yield c.resize((c.width * 2, c.height * 2), Image.LANCZOS)
            # as cut, too: a barcode with little white beside it (its label's edge a few bar
            # widths away) is read as one more bar once a white margin is put round that edge
            # (Mekong Delta - Visions Fugitives: the dark spine 4 bar widths after the bars)
            yield bare


def Image_from(arr):
    from PIL import Image
    return Image.fromarray(arr)


def _digit_band_reads(g, box):
    """tesseract's readings of the digits under one upright barcode: the patch with its
    surroundings enlarged, and tight bands at the foot of the bars, read as a line and
    as digits only."""
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    crop = g.crop((int(max(0, x0 - bw * 0.15)), int(max(0, y0 - bh * 0.4)),
                   int(min(g.width, x1 + bw * 0.15)), int(min(g.height, y1 + bh * 0.6))))
    crops = [(crop.resize((crop.width * 2, crop.height * 2)), 6, "")]
    # the digits alone: a tight band at the foot of the bars, at the scan's own
    # resolution (Exhorder's Dissonance digipak: enlarged, or with the bars in
    # view, tesseract reads noise; the band alone reads "5 013929 020160")
    for f0, f1 in ((-0.1, 0.3), (-0.05, 0.35), (0.0, 0.3)):
        band = (int(max(0, x0 - bw * 0.15)), int(max(0, y1 + bh * f0)),
                int(min(g.width, x1 + bw * 0.1)), int(min(g.height, y1 + bh * f1)))
        if band[3] - band[1] > 8:
            crops.append((g.crop(band), 7, ""))
            crops.append((g.crop(band), 7, "0123456789"))   # no letters for a smudged digit
    out = []
    for c, psm, only in crops:
        try:
            out.append(_tess(c, psm, only=only))
        except Exception:
            continue
    return out


def ocr_barcode_digits(paths, max_images=15, budget_s=120.0):
    """The digits printed under a barcode, read from the barcode's own patch at full
    resolution (page OCR on a reduced scan misses them: Cryptopsy - Tome II's
    8715392182327). For when no barcode decoder (pyzbar) is installed, or it read none.
    A sideways barcode is read turned upright both ways (its digits may run up or down)."""
    try:
        from PIL import Image
    except ImportError:
        return ""
    chunks, started = [], time.time()
    for p in list(paths)[:max_images]:
        if time.time() - started > budget_s:
            break
        try:
            im = Image.open(p)
            im.load()
        except Exception:
            continue
        for g, box, turned in barcode_patches(im):
            frames = [(g, box)]
            if turned:
                x0, y0, x1, y1 = box
                frames.append((g.transpose(Image.ROTATE_180), (g.width - x1, g.height - y1, g.width - x0, g.height - y0)))
            for frame, fbox in frames:
                # checked before each read too: one scan holds up to six patches, 7 reads each
                if time.time() - started > budget_s:
                    break
                chunks += _digit_band_reads(frame, fbox)
    # the first digit sits apart and is often misread: complete 6+6 digit groups by
    # the check digit - groups read on ONE line only (OCR-5): two crops each reading the left
    # group "006759" once joined into an invented "2006759006759"
    text = "\n".join(chunks)
    for m in re.finditer(r"(?<!\d)(\d{6})[^\d\n]{0,3}(\d{6})(?!\d)", text):
        code = mc.complete_ean(m.group(1) + m.group(2))
        if code:
            chunks.append(mc.COMPLETED + code)
    return "\n".join(chunks)


def find_disc(g):
    """A disc on a scan as (centre x, centre y, radius) in the image's own pixels, from
    the extent of everything darker than the scanner's lid; None when the scan is not
    a disc (too little of it, or not round)."""
    try:
        import numpy as np
    except ImportError:
        return None
    s = 800 / max(g.size)
    small = np.asarray(g.resize((max(1, int(g.width * s)), max(1, int(g.height * s)))), dtype=np.float32)
    ys, xs = np.nonzero(small < 235)
    if len(xs) < 1000:
        return None
    x0, x1 = np.percentile(xs, [0.5, 99.5])
    y0, y1 = np.percentile(ys, [0.5, 99.5])
    w, h = x1 - x0, y1 - y0
    if min(w, h) < 0.5 * min(small.shape) or not 0.85 <= w / max(h, 1) <= 1.15:
        return None
    return (x0 + x1) / 2 / s, (y0 + y1) / 2 / s, min(w, h) / 2 / s


def unwrap_ring(g, cx, cy, r0, r1):
    """The ring between radii r0 and r1 laid out flat, outer edge up, so text printed
    round the hub reads left to right; the start is repeated at the end, so a line
    crossing the cut is read whole."""
    import numpy as np
    a = np.asarray(g, dtype=np.uint8)
    n, rows = int(2 * np.pi * r1), int(r1 - r0)
    if n < 50 or rows < 8:
        return None
    th = np.linspace(0, 2 * np.pi, n, endpoint=False)
    th = np.concatenate([th, th[: n // 4]])
    T, R = np.meshgrid(th, np.linspace(r1, r0, rows))
    X = np.clip(cx + R * np.cos(T), 0, a.shape[1] - 1).astype(int)
    Y = np.clip(cy + R * np.sin(T), 0, a.shape[0] - 1).astype(int)
    return Image_from(a[Y, X])


def ocr_disc_rings(paths, max_images=8, budget_s=60.0):
    """The matrix / runout codes etched or printed round a disc's hub (Exhorder's
    Dissonance CD: "QDISS0201CDD-1 15 A00"), which page OCR cannot read because the
    text runs in a circle: the ring is unwrapped from the disc's centre and read flat.
    The rim is read too: catalogue numbers and the maker's line are printed along the
    edge (Lamb of God - Omens: "NB 6570-2"; Alcest's "Made in Japan GQCS-91470").
    Time-boxed (`budget_s` for all discs): a rim strip of a big scan is a slow read."""
    try:
        from PIL import Image
        import numpy  # noqa: F401
    except ImportError:
        return ""
    chunks, discs, started = [], 0, time.time()
    for p in list(paths)[:40]:
        if discs >= max_images or time.time() - started > budget_s:
            break
        try:
            g = Image.open(p).convert("L")
        except Exception:
            continue
        # (a hub close-up may be small: OCR-7 reads one of 555 px; the whole-ring strips need 800)
        if not 0.8 <= g.width / max(g.height, 1) <= 1.25 or min(g.size) < 400:
            continue
        found = find_disc(g)
        if not found:
            continue
        discs += 1
        cx, cy, r = found
        if min(g.size) >= 800:
            for strip in _hub_strips(g, cx, cy, r) + _rim_strips(g, cx, cy, r):
                if time.time() - started > budget_s:
                    break
                try:
                    chunks.append(_tess(strip, 11))
                except Exception:
                    continue
        if time.time() - started <= budget_s:
            chunks.append(ocr_hub_closeup(g, found, started + budget_s))
    return "\n".join(c for c in chunks if c)


def _hub_strips(g, cx, cy, r):
    """The ring round the hub laid flat, twice, and once for text running the other way."""
    from PIL import Image
    out = []
    # (a band a little further out too: a printed hub line on a wide clamping ring sits there,
    # and the inner bands cut through it - Pallas - wearewhoweare: "398478 @1 MTS5503")
    # OCR-6: and a band well out from the hub, for a close-up of the hub that fills the scan:
    # the disc found is then the frame, and the matrix runs at about 0.7-0.86 of it, between
    # the hub bands and the rim (Opeth - Blackwater Park, Legacy Edition: "A0102309767-0102
    # 13 A00", Sony DADC, read nowhere else)
    for f0, f1, flip in ((0.28, 0.40, False), (0.30, 0.38, False), (0.28, 0.40, True), (0.33, 0.42, False),
                         (0.70, 0.86, False)):
        if flip:                                   # text running the other way round
            strip = unwrap_ring(g.transpose(Image.FLIP_LEFT_RIGHT), g.width - cx, cy, r * f0, r * f1)
            strip = strip.rotate(180) if strip is not None else None
        else:
            strip = unwrap_ring(g, cx, cy, r * f0, r * f1)
        if strip is not None:
            out.append(strip)
    return out


def _rim_strips(g, cx, cy, r):
    """The band along a disc's edge laid flat, read as it comes and upside down (text on
    the lower half is often printed to read from inside). A big scan is reduced first, a
    small one's band enlarged, so the letters come out about the size tesseract reads best."""
    from PIL import Image
    scale = min(1.0, 1500 / max(r, 1))
    if scale < 1.0:
        g = g.resize((int(g.width * scale), int(g.height * scale)), Image.LANCZOS)
        cx, cy, r = cx * scale, cy * scale, r * scale
    strip = unwrap_ring(g, cx, cy, r * 0.85, r * 1.02)      # find_disc may find it a little small
    if strip is None:
        return []
    if r < 900:
        strip = strip.resize((strip.width * 2, strip.height * 2), Image.LANCZOS)
    return [strip, strip.rotate(180)]


# OCR-7: a close-up of the hub, read band by band. The ring is laid flat round a centre
# fitted to the disc's own rings (a close-up cut off at the scan's edge puts find_disc's centre
# off, and the text then wanders up and down the strip); the strip is cut where a ring's edge
# runs all the way round, each band into the runs of marks along it, and each run is read
# tight, its letters brought to one height, as light print on dark and dark on light, in the
# four ways it can run (as it comes, upside down, mirrored - a matrix photographed through the
# disc - and both). Thin stencil letters on a hub read nowhere else (Creedence Clearwater
# Revival - Chronicle, Volume Two: "MASTERED BY MAYKING"; Univers Zero - Heatwave, a 555 px
# photo: "U.S. OPTICAL DISC").
HUB_R = 700.0                       # the disc brought to this radius before its rings are found
HUB_BAND = (0.25, 0.97)             # the part of the radius laid flat
HUB_LETTERS = (13.0, 16.0)          # letter heights each run is read at (px)
HUB_FIT = 0.04                      # a close-up: the rings fit a circle within 4% of the radius


def hub_centre(g, cx, cy, r):
    """The centre of the rings round a disc's hub, and how far (a share of r) the strongest
    ring edge at each angle lies from a circle round it: (cx, cy, misfit). A close-up of a
    hub fits within a percent or two; a cover or a printed disc face does not."""
    import numpy as np
    a = np.asarray(g, dtype=np.float32)
    h, w = a.shape
    th = np.linspace(0, 2 * np.pi, 360, endpoint=False)
    M = np.c_[np.ones(len(th)), np.cos(th), np.sin(th)]
    misfit = 1.0
    for _ in range(3):
        R = np.linspace(r * 0.45, r, max(20, int(r * 0.55)))
        T, RR = np.meshgrid(th, R)
        X = np.clip(cx + RR * np.cos(T), 0, w - 1).astype(int)
        Y = np.clip(cy + RR * np.sin(T), 0, h - 1).astype(int)
        edge = R[np.abs(np.diff(a[Y, X], axis=0)).argmax(axis=0)]
        keep = np.ones(len(th), bool)
        for _k in range(3):
            sol = np.linalg.lstsq(M[keep], edge[keep], rcond=None)[0]
            res = np.abs(M @ sol - edge)
            keep = res < max(3.0, float(np.median(res[keep])) * 2.5)
        misfit = float(np.median(res)) / r
        if misfit > HUB_FIT:
            break
        cx, cy = cx + sol[1], cy + sol[2]
    return cx, cy, misfit


def _hub_bands(strip):
    """The rows of a flat ring between two ring edges (rows whose median change down the
    strip is strong all the way round), 12-150 rows tall."""
    import numpy as np
    a = np.asarray(strip, dtype=np.float32)
    dy = np.convolve(np.median(np.abs(np.diff(a, axis=0)), axis=1), np.ones(3) / 3, "same")
    edge = dy > max(6.0, 0.15 * float(dy.max()))
    cuts = [0] + [i for i in range(1, len(edge)) if edge[i] != edge[i - 1]] + [len(edge)]
    return [(y0, y1) for y0, y1 in zip(cuts, cuts[1:]) if not edge[y0] and 12 <= y1 - y0 <= 150]


def _otsu(a):
    import numpy as np
    hist, edges = np.histogram(a, bins=64)
    w = np.cumsum(hist).astype(float)
    mu = np.cumsum(hist * edges[:-1])
    w2 = w[-1] - w
    ok = (w > 0) & (w2 > 0)
    between = np.zeros_like(w)
    between[ok] = (mu[-1] * w[ok] / w[-1] - mu[ok]) ** 2 / (w[ok] * w2[ok])
    return float(edges[int(between.argmax()) + 1])


def _mark_runs(mask, h):
    """Column spans of a band holding marks, joined across gaps under 2.5 band heights."""
    import numpy as np
    on = np.convolve(mask.mean(axis=0), np.ones(5) / 5, "same") > 0.07
    out, x0, last = [], None, 0
    for x in np.flatnonzero(on):
        if x0 is None:
            x0 = x
        elif x - last > 2.5 * h:
            out.append((x0, last + 1))
            x0 = x
        last = x
    if x0 is not None:
        out.append((x0, last + 1))
    return [(a, b) for a, b in out if 1.5 * h <= b - a <= 40 * h]


def _letters_at(piece, light, height):
    """A run's grey pixels brought to letters `height` px tall (the median line of marks)."""
    import numpy as np
    from PIL import Image
    t = _otsu(piece)
    marks = piece > t if light else piece < t
    marks[marks.mean(axis=1) > 0.6] = False
    lines, cur = [], 0
    for on in list(marks.mean(axis=1) > 0.04) + [False]:
        if on:
            cur += 1
        elif cur:
            lines.append(cur)
            cur = 0
    lines = [n for n in lines if n >= 5]
    if not lines:
        return None
    f = height / float(np.median(lines))
    im = Image.fromarray(piece.astype("uint8")).resize(
        (max(1, int(piece.shape[1] * f)), max(8, int(piece.shape[0] * f))), Image.LANCZOS)
    return np.asarray(im, dtype=np.float32)


def _hub_pieces(g, cx, cy, r):
    """The runs of marks round a hub close-up, each as black-on-white images ready to read:
    at each letter height, cut at Otsu's level and at one between it and the background
    (faint letters beside bright blocks: Heatwave's "OPTICAL" between grey bars)."""
    import numpy as np
    from PIL import Image, ImageFilter, ImageOps
    k = HUB_R / r
    g = g.resize((max(1, int(g.width * k)), max(1, int(g.height * k))), Image.LANCZOS)
    cx, cy, r = cx * k, cy * k, HUB_R
    cx, cy, misfit = hub_centre(g, cx, cy, r)
    if misfit > HUB_FIT:
        return []
    f0, f1 = HUB_BAND
    strip = unwrap_ring(g, cx, cy, r * f0, r * f1)
    if strip is None:
        return []
    out = []
    for y0, y1 in _hub_bands(strip):
        pad = max(3, (y1 - y0) // 6)
        band = strip.crop((0, max(0, y0 - pad), strip.width, min(strip.height, y1 + pad)))
        # the strip is as long as the outer edge: a band further in is drawn out, put right
        at = f1 - (f1 - f0) * ((y0 + y1) / 2) / strip.height
        band = band.resize((max(1, int(band.width * at / f1)), band.height), Image.LANCZOS)
        a = np.asarray(band, dtype=np.float32)
        mean = np.asarray(band.filter(ImageFilter.BoxBlur(max(4, int(band.height * 0.4)))), dtype=np.float32)
        d = max(12.0, float(np.percentile(np.abs(a - mean), 90)) * 0.6)
        h = y1 - y0
        for light, mask in ((True, a > mean + d), (False, a < mean - d)):
            mask[mask.mean(axis=1) > 0.25] = False          # a ring's edge, not letters
            for x0, x1 in _mark_runs(mask, h)[:8]:
                piece = a[:, max(0, x0 - h):min(a.shape[1], x1 + h)]
                for height in HUB_LETTERS:
                    p = _letters_at(piece, light, height)
                    if p is None:
                        continue
                    t = _otsu(p)
                    marks = p > t if light else p < t
                    bg = float(np.median(p[~marks])) if (~marks).any() else t
                    for cut in (t, (bg + t) / 2):
                        ink = p > cut if light else p < cut
                        ink[ink.mean(axis=1) > 0.6] = False
                        im = Image.fromarray(np.where(ink, 0, 255).astype("uint8")).filter(ImageFilter.MinFilter(3))
                        out.append(ImageOps.expand(im, 20, fill=255))
    return out


HUB_SURE = 55.0                     # tesseract's mean confidence a run's reading needs


def _read_stacked(images, deadline=None):
    """Each small image read the way it runs: all four ways of each (as it comes, upside
    down, mirrored, both) stacked on pages (12000 px tall at most: a taller page reads
    nothing), one tesseract run a page, not one an image; of each image's four readings the
    one tesseract is surest of, kept when its words average HUB_SURE or more. Returns
    [(text, confidence)] in the images' order."""
    from PIL import Image
    rows = []                                   # (image index, picture)
    for i, im in enumerate(images):
        rows += [(i, v) for v in (im, im.rotate(180), im.transpose(Image.FLIP_LEFT_RIGHT),
                                  im.transpose(Image.FLIP_TOP_BOTTOM))]
    pages, cur, tall = [], [], 0
    for row in rows:
        if cur and tall + row[1].height + 10 > 12000:
            pages.append(cur)
            cur, tall = [], 0
        cur.append(row)
        tall += row[1].height + 10
    if cur:
        pages.append(cur)

    def read(page_rows):
        canvas = Image.new("L", (max(v.width for _i, v in page_rows) + 40,
                                 sum(v.height + 10 for _i, v in page_rows) + 40), 255)
        spans, y = [], 20
        for k, (_i, v) in enumerate(page_rows):
            canvas.paste(v, (20, y))
            spans.append((y, y + v.height, k))
            y += v.height + 10
        tsv = _tess_or_tsv(canvas, deadline)
        words = {}                              # row on the page -> [(line key, left, word, conf)]
        for line in tsv.splitlines()[1:]:
            f = line.split("\t")
            if len(f) < 12 or not f[11].strip():
                continue
            try:
                top, height, conf = int(f[7]), int(f[9]), float(f[10])
            except ValueError:
                continue
            mid = top + height / 2
            row = next((k for y0, y1, k in spans if y0 - 5 <= mid <= y1 + 5), None)
            if row is not None:
                words.setdefault(row, []).append(((f[2], f[3], f[4]), int(f[6]), f[11], conf))
        out = []
        for k, (i, _v) in enumerate(page_rows):
            ws = words.get(k) or []
            text, lines = "", {}
            for key, left, w, _c in ws:
                lines.setdefault(key, []).append((left, w))
            text = "\n".join(" ".join(w for _l, w in sorted(v)) for _key, v in sorted(lines.items()))
            chars = sum(len(w) for _k, _l, w, _c in ws)
            conf = sum(c * len(w) for _k, _l, w, c in ws) / chars if chars else 0.0
            out.append((i, text, conf))
        return out
    best = {}
    for page_out in _pmap(read, pages):
        for i, text, conf in page_out:
            if sum(ch.isalnum() for ch in text) >= 4 and conf > best.get(i, ("", -1.0))[1]:
                best[i] = (text, conf)
    return [best[i] for i in sorted(best) if best[i][1] >= HUB_SURE]


def _tess_or_tsv(img, deadline=None):
    if deadline is not None and time.time() >= deadline:
        return ""
    try:
        return _tess(img, 4, tsv=True, deadline=deadline)
    except Exception:
        return ""


def ocr_hub_closeup(g, found, deadline=None):
    """The text round a hub close-up (OCR-7), or "" when the scan is not one."""
    try:
        pieces = _hub_pieces(g, *found)
        return "\n".join(text for text, _conf in _read_stacked(pieces, deadline)) if pieces else ""
    except Exception:
        return ""                           # (the scan's other readings are kept)


_CODE_LIKE = re.compile(r"(?=[A-Za-z0-9-]*\d)(?=[A-Za-z0-9-]*[A-Za-z])[A-Za-z0-9-]{5,}|\d[\d ]{9,}\d")


def _tess(img, psm, langs=None, tsv=False, only="", deadline=None):
    """tesseract's reading of one image; `only` limits it to those characters. DEADLINE (a
    time.time()): stopped then, at 180 s at most (TimeoutExpired, as at 180 s)."""
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".png") as tmp:
        img.save(tmp.name)
        cmd = ["tesseract", tmp.name, "stdout", "--psm", str(psm)] + (["-l", langs] if langs else [])
        cmd += ["-c", "tessedit_char_whitelist=" + only] if only else []
        timeout = 180.0 if deadline is None else max(1.0, min(180.0, deadline - time.time()))
        r = _tesseract(cmd + (["tsv"] if tsv else []), capture_output=True, text=True, timeout=timeout,
                           env=_tess_env())
    return r.stdout


def ocr_located_codes(im, deadline=None):
    """Codes re-read where they are: tesseract finds the lines on a reduced copy (in
    every orientation), and each line holding something code-like is cut from the
    FULL-resolution scan and read alone. Small print that page OCR mangles reads
    cleanly this way (Exhorder's barcode and spine): locating the text helps, not
    enlarging it."""
    chunks = []
    g = im.convert("L")
    for angle in (0, 90, 270, 180):
        if deadline is not None and time.time() >= deadline:
            break                              # (the investigation's time is used up: OCR-1)
        full = g if angle == 0 else g.rotate(angle, expand=True)
        small = full.copy()
        small.thumbnail((2400, 2400))
        sc = full.width / max(small.width, 1)
        try:
            rows = _tess(small, 11, tsv=True, deadline=deadline).splitlines()[1:]
        except Exception:
            continue
        lines = {}
        for row in rows:
            f = row.split("\t")
            if len(f) < 12 or not f[11].strip():
                continue
            key = (f[2], f[3], f[4])
            x, y, w, h = (int(v) for v in f[6:10])
            box = lines.setdefault(key, [x, y, x + w, y + h, ""])
            box[:4] = [min(box[0], x), min(box[1], y), max(box[2], x + w), max(box[3], y + h)]
            box[4] += " " + f[11]
        boxes = []
        for x0, y0, x1, y1, text in lines.values():
            if not _CODE_LIKE.search(text):
                continue
            hgt = (y1 - y0) * sc
            boxes.append((int(max(0, x0 * sc - hgt)), int(max(0, y0 * sc - hgt * 0.5)),
                          int(min(full.width, x1 * sc + hgt)), int(min(full.height, y1 * sc + hgt * 0.5))))
        chunks += [c for c in _pmap(lambda box: _tess_or_empty(full.crop(box), 7, deadline), boxes)
                   if c is not None]
    return "\n".join(chunks)


def _tess_or_empty(img, psm, deadline=None):
    if deadline is not None and time.time() >= deadline:
        return None
    try:
        return _tess(img, psm, deadline=deadline)
    except Exception:
        return None


def ocr_deep(paths, max_images=80, budget_s=900):
    """Investigation: every scan, every zone. Each image at its full resolution in
    overlapping tiles (page OCR reads a reduced copy), the code-like lines re-read
    where they are, in every orientation, plus the barcode bands and disc rings."""
    try:
        from PIL import Image
    except ImportError:
        return ""
    started, chunks = time.time(), []
    # OCR-1: the budget holds within a scan too (a grainy photograph read sideways took
    # tesseract minutes a turn: Food - Food's 19 scans ran far past it)
    deadline = started + budget_s
    for p in list(paths)[:max_images]:
        if time.time() > deadline:
            chunks.append("(investigation stopped: time budget used)")
            break
        try:
            im = Image.open(p)
            im.load()
            g = im.convert("L")
        except Exception:
            continue
        tile = 1800
        nx, ny = max(1, -(-g.width // tile)), max(1, -(-g.height // tile))
        if nx * ny > 1:
            tw, th = -(-g.width // nx), -(-g.height // ny)
            boxes = [(max(0, i * tw - tw // 8), max(0, j * th - th // 8),
                      min(g.width, (i + 1) * tw + tw // 8), min(g.height, (j + 1) * th + th // 8))
                     for i in range(nx) for j in range(ny)]
            # the tiles hunt codes (Latin letters and digits): English only, which reads
            # them as well as eng+rus+jpn in a third of the time; the page text keeps
            # your languages for the words (label names, titles)
            chunks += [c for c in _pmap(lambda box: _tess_or_empty(g.crop(box), 11, deadline), boxes) if c]
        try:
            chunks.append(ocr_located_codes(g, deadline))
        except Exception:
            pass
    chunks.append(ocr_barcode_digits(paths, max_images=max_images))
    chunks.append(ocr_disc_rings(paths, max_images=max_images))
    return "\n".join(c for c in chunks if c)


def pdf_deep(base, db=None):
    """Investigation of PDF booklets: their pages rendered and read like scans, in full."""
    import hashlib
    import subprocess
    import tempfile
    pdfs = [p for p in album_documents(base) if p.suffix.lower() == ".pdf"]
    if not pdfs or not shutil.which("pdftoppm"):
        return ""
    key = hashlib.md5("|".join(f"{p}:{p.stat().st_size}" for p in pdfs).encode()).hexdigest()

    def read():
        chunks = []
        for p in pdfs:
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    subprocess.run(["pdftoppm", "-r", "300", "-gray", "-png", "-l", "40", str(p),
                                    str(Path(tmp) / "page")], capture_output=True, timeout=600)
                except Exception:
                    continue
                chunks.append(ocr_deep(sorted(str(x) for x in Path(tmp).glob("page*.png"))))
        return "\n".join(chunks)
    return _cached(db, "pdf-deep", key, read)


_WEB_DISCOGS = re.compile(r"discogs\.com/(?:[a-z]{2}/)?(?:[^/\s\"'<>]+/)?release/(\d+)")
_WEB_MB = re.compile(r"musicbrainz\.org/release/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")


def _setting(env, name):
    """A setting from the environment, else from <name> in TagMender's config folder
    ($XDG_CONFIG_HOME/tagmender, normally ~/.config/tagmender)."""
    value = os.environ.get(env, "").strip()
    if not value:
        f = exclusions.CONFIG_DIR / name
        if f.is_file():
            value = f.read_text().strip()
    return value


# The general web search: off unless a profile chooses engines (providers.web.search.engines,
# an ordered chain, carried into the matcher's cfg as "web_search"; TAGMENDER_WEB_SEARCH,
# comma-separated, for match_albums.py run alone). Free services only by default: no AI search
# engine, no scraping of a search page (DuckDuckGo's HTML answered its CAPTCHA page 480 times
# in 480, 2026-10-31). Tavily, a paid AI search, only when chosen by name, and never alone
# (user decision 2026-10-31): a chain with Tavily and no free engine gets Marginalia after it.
# Each engine has a monthly cap, counted in state.db.
WEB_ENGINES = ("mojeek", "marginalia", "tavily")
WEB_FREE_ENGINES = ("mojeek", "marginalia")      # not AI searches
WEB_CAPS = {"mojeek": 1000, "marginalia": 500, "tavily": 1000}
WEB_CODES_PER_ALBUM = 3
MARGINALIA_PUBLIC_KEY = "public"


def web_chain(ws):
    """The engine names a web_search setting lists, in order, as given: "engines" (a list, or
    one name), else the older single "engine" string; "none" and unknown names dropped,
    each name once."""
    if isinstance(ws, str):
        ws = {"engine": ws}
    if not isinstance(ws, dict):
        return []
    names = ws.get("engines")
    if isinstance(names, str):
        names = [n for n in re.split(r"[,\s]+", names) if n]
    if not names:                                            # the older form: one engine
        names = [ws.get("engine")] if ws.get("engine") else []
    out = []
    for n in names if isinstance(names, (list, tuple)) else ():
        n = str(n or "").strip().casefold()
        if n in WEB_ENGINES and n not in out:
            out.append(n)
    return out


def web_cap(engine, cap):
    """An engine's monthly cap from monthly_cap: null (its default), a number (every engine in
    the chain), or {engine: number} (an engine not named keeps its default)."""
    if isinstance(cap, dict):
        cap = cap.get(engine)
    if cap is None or isinstance(cap, bool):
        return WEB_CAPS[engine]
    try:
        return max(0, int(cap))
    except (TypeError, ValueError):
        return WEB_CAPS[engine]


def web_engines(cfg=None):
    """[(engine, monthly cap), ...]: the chain the matcher's settings choose, tried in order;
    [] for no web search (the default). Marginalia is added after Tavily when no free engine
    is in the chain, so Tavily is never the only one."""
    ws = (cfg or {}).get("web_search")
    if not isinstance(ws, (str, dict)):
        ws = {"engines": os.environ.get("TAGMENDER_WEB_SEARCH", "")}
    chain = web_chain(ws)
    cap = ws.get("monthly_cap") if isinstance(ws, dict) else None
    out = [(e, web_cap(e, cap)) for e in chain]
    if "tavily" in chain and not any(e in WEB_FREE_ENGINES for e in chain):
        # a plain number caps the engines the profile lists; the added one keeps its own
        out.append(("marginalia", web_cap("marginalia", cap) if isinstance(cap, dict)
                    else WEB_CAPS["marginalia"]))
    return out


def web_engine(cfg=None):
    """(engine names joined by ", ", the first one's monthly cap) for the chain the matcher's
    settings choose; ("none", 0) for no web search."""
    chain = web_engines(cfg)
    if not chain:
        return "none", 0
    return ", ".join(e for e, _c in chain), chain[0][1]


def web_engine_setting(engine):
    """(value, problem): the engine's address or key (environment, else its 0600 file in the
    config folder), or "" and why it cannot be used, as one sentence (Setup's notice). Never
    logged."""
    import credentials
    try:
        value = credentials.get(engine)
    except credentials.CredentialError:
        return "", requirements.notice(engine, state=requirements.UNSAFE)
    if engine == "marginalia":
        return value or MARGINALIA_PUBLIC_KEY, ""
    if engine == "tavily":
        m = re.search(r"tavilyApiKey=([\w-]+)", value)          # the MCP URL pasted whole
        value = m.group(1) if m else value
    if not value:
        return "", requirements.notice(engine, state=requirements.NOT_SET)
    return value, ""


def _month(now=None):
    return time.strftime("%Y-%m", time.localtime(now))


def _usage_db():
    exclusions.STATE_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(exclusions.STATE_DIR / "state.db", timeout=60)
    db.execute("CREATE TABLE IF NOT EXISTS web_search_usage (engine TEXT, month TEXT, count INT, "
               "PRIMARY KEY (engine, month))")
    return db


def web_search_count(engine, month=None):
    """Searches sent to the engine this month (or `month`, "YYYY-MM"), over every run."""
    try:
        db = _usage_db()
        try:
            row = db.execute("SELECT count FROM web_search_usage WHERE engine=? AND month=?",
                             (engine, month or _month())).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


def _count_web_search(engine):
    try:
        db = _usage_db()
        try:
            db.execute("INSERT INTO web_search_usage VALUES (?, ?, 1) ON CONFLICT(engine, month) "
                       "DO UPDATE SET count=count+1", (engine, _month()))
            db.commit()
        finally:
            db.close()
    except sqlite3.Error:
        pass


def _note_web_answer(engine, linked, now=None):
    """Remember when the engine last answered a search (from the cache too) and whether its
    answer linked a release: doctor says which engine of the chain answered last."""
    try:
        db = _usage_db()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS web_search_answers (engine TEXT PRIMARY KEY, ts REAL, linked INT)")
            db.execute("INSERT OR REPLACE INTO web_search_answers VALUES (?, ?, ?)",
                       (engine, time.time() if now is None else now, int(bool(linked))))
            db.commit()
        finally:
            db.close()
    except sqlite3.Error:
        pass


def web_search_answers():
    """{engine: (time of its last answer, did it link a release)}, over every run."""
    try:
        db = _usage_db()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS web_search_answers (engine TEXT PRIMARY KEY, ts REAL, linked INT)")
            rows = db.execute("SELECT engine, ts, linked FROM web_search_answers").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    return {e: (float(ts or 0), bool(linked)) for e, ts, linked in rows}


def _web_cached(http, key):
    """Will Http answer this search from its cache? Not when the answer is older than
    --recheck-days (Http.max_age): get_text then asks the engine again, and that counts.
    (post_json, Tavily's, keeps an answer whatever its age.)"""
    db = getattr(http, "db", None)
    if db is None:
        return False
    try:
        row = db.execute("SELECT ts FROM http_cache WHERE url=?", (key,)).fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    max_age = getattr(http, "max_age", None)
    stale = max_age and time.time() - float(row[0] or 0) > max_age
    return not (stale and not key.startswith("POST "))


def _reached_engine(exc):
    """Did a failed search reach the engine (it answered with an HTTP error or a broken
    answer), so that it counts toward the cap? Not when the host was never reached
    (refused, timed out) or Http skipped it (paused after repeated failures)."""
    if isinstance(exc, urllib.error.HTTPError):
        return True
    if isinstance(exc, (urllib.error.URLError, TimeoutError)):
        return False
    text = str(exc)
    return not any(w in text for w in ("skipped:", "URLError", "TimeoutError", "timed out"))


def _web_note(http, notes, text):
    """Said once a run (the first album it happens on), and on stderr."""
    said = getattr(http, "web_notes_said", None)
    if said is None:
        said = set()
        try:
            http.web_notes_said = said
        except AttributeError:
            pass
    if text in said:
        return
    said.add(text)
    _tell(f"    {text}")
    if notes is not None:
        notes.append(text)


def _result_urls(body):
    """The result URLs in an engine's JSON answer (Marginalia: results[].url;
    Mojeek: response.results[].url), one per line."""
    try:
        data = json.loads(body) if isinstance(body, str) else body
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    results = data.get("results")
    if results is None and isinstance(data.get("response"), dict):
        results = data["response"].get("results")
    return "\n".join(str(r.get("url") or "") for r in results or () if isinstance(r, dict))


TAVILY_URL = "https://api.tavily.com/search"


def _web_request(engine, setting, query):
    """(url, cache key, headers) of one search; the cache key never holds the API key."""
    if engine == "mojeek":
        tail = f"fmt=json&q={q(query)}"
        return f"https://www.mojeek.com/search?api_key={q(setting)}&{tail}", f"https://www.mojeek.com/search?{tail}", None
    url = f"https://api2.marginalia-search.com/search?query={q(query)}&count=20"
    return url, url, {"API-Key": setting}


def _web_links(text):
    """Does an engine's answer link a Discogs or MusicBrainz release?"""
    text = urllib.parse.unquote(text or "")
    return bool(_WEB_DISCOGS.search(text) or _WEB_MB.search(text))


def web_search(http, query, cfg=None, notes=None):
    """Web results for a query, as text holding their URLs, from the engines the profile
    chose, in order (none by default: ("", "")). An engine that is not set up, is paused
    after failures, fails, is at its monthly cap or answers without a release link hands
    over to the next. A cached answer is free; a search that reaches an engine counts toward
    that engine's cap (one refused or skipped on the way does not). Returns (text, engine):
    the answer and engine that linked a release, else every answer's URLs and the last
    engine asked ("" when none was)."""
    texts, last = [], ""
    for engine, cap in web_engines(cfg if cfg is not None else getattr(http, "cfg", None)):
        text, asked = _web_search_one(http, engine, cap, query, notes)
        last = engine if asked else last
        if _web_links(text):
            return text, engine
        if text:
            texts.append(text)
    return "\n".join(texts), last


def _web_search_one(http, engine, cap, query, notes=None):
    """(text, asked) from one engine: asked is False when it was not set up or at its cap
    (nothing was tried), True when it was asked, answered from the cache or skipped as
    paused. The cap note is said once a run."""
    setting, problem = web_engine_setting(engine)
    if problem:
        _web_note(http, notes, problem)
        return "", False
    if engine == "tavily":
        body = {"query": query, "max_results": 10}
        key = post_cache_key(TAVILY_URL, body)
    else:
        url, key, headers = _web_request(engine, setting, query)
    fresh = not _web_cached(http, key)
    if fresh:
        down = getattr(http, "host_down", None)
        if down and down(engine):
            return "", True              # paused after repeated failures: nothing is sent or counted
        if web_search_count(engine) >= cap:
            _web_note(http, notes, f"web search ({engine}) is off for the rest of {_month()}: its monthly cap "
                                   f"of {cap} searches is reached (providers.web.search.monthly_cap)")
            return "", False
    try:
        if engine == "tavily":
            if not hasattr(http, "post_json"):
                return "", True
            data = http.post_json(TAVILY_URL, body, "tavily",
                                  headers={"Authorization": f"Bearer {setting}"}) or {}
            text = _result_urls(data)
        elif headers:
            text = _result_urls(http.get_text(url, engine, key=key, headers=headers) or "")
        elif key != url:
            text = _result_urls(http.get_text(url, engine, key=key) or "")
        else:
            text = _result_urls(http.get_text(url, engine) or "")
    except Exception as exc:             # an optional host: noted by Http (doctor), never a failure
        if fresh and _reached_engine(exc):
            _count_web_search(engine)
        return "", True
    if fresh:
        _count_web_search(engine)        # the engine answered (a cached answer is free)
    _note_web_answer(engine, _web_links(text))
    return text, True


def web_release_links(http, codes, artist, limit=WEB_CODES_PER_ALBUM, cfg=None, notes=None):
    """Releases the web ties to codes read from the scans: one search for each code (strongest
    first, at most `limit`), stopping at the first that turns up a Discogs or MusicBrainz
    release page. For a pressing the databases' own search does not turn up. Nothing without
    a web search engine set up."""
    dg, mb = [], []
    if not web_engines(cfg if cfg is not None else getattr(http, "cfg", None)):
        return dg, mb
    for code in list(codes)[:limit]:
        text, _engine = web_search(http, f'"{code}" {artist}'.strip(), cfg, notes)
        text = urllib.parse.unquote(text)
        for rid in _WEB_DISCOGS.findall(text):
            if rid not in dg:
                dg.append(rid)
        for rid in _WEB_MB.findall(text):
            if rid not in mb:
                mb.append(rid)
        if dg or mb:
            break
    return dg[:8], mb[:8]


def code_kind(code):
    """"barcode" for a number of a barcode's length (8, 12, 13 or 14 digits, spaces aside),
    else "catno". A guess, for a code whose origin is not known."""
    k = re.sub(r"[\s]", "", str(code or ""))
    return "barcode" if k.isdigit() and len(k) in (8, 12, 13, 14) else "catno"


def junk_code(code, kind=None):
    """A code not worth a search: under 5 characters, one digit over and over
    ("0000000000000" passes the check digit), a barcode failing its check digit, or
    letters without digits (an OCR fragment). A catalogue number of digits only
    ("9362-47305-2", Warner's) is no barcode: the check digit is not asked of it.
    `kind` is "barcode" or "catno"; guessed from the code (code_kind) when not given."""
    k = re.sub(r"[\s\-./]", "", str(code or ""))
    if len(k) < 5:
        return True
    kind = kind or code_kind(code)
    if k.isdigit():
        return len(set(k)) == 1 or (kind == "barcode" and not mc.valid_barcode(k))
    return kind == "barcode" or not _distinctive(k)


def _digits_printed_as_catno(code, text):
    """A catalogue number of digits only is taken only as printed with its separators
    ("9362-47305-2", "4509 91234 2"): at least 8 digits in two or more groups, read whole.
    A bare run of digits is as likely a phone number or a part of something else."""
    groups = re.findall(r"\d+", str(code or ""))
    return len(groups) >= 2 and sum(map(len, groups)) >= 8 and _read_whole(code, text)


def _read_whole(code, text):
    """Is the catalogue number printed as one in the text (any case and separators, O/0 and
    I/1 aside), not only assembled from letters taken as digits?"""
    chars = re.sub(r"[^A-Za-z0-9]", "", str(code or ""))
    if not chars:
        return False
    cls = {"O": "[O0o]", "0": "[O0o]", "I": "[I1l]", "1": "[I1l]"}
    body = r"[\s\-.]?".join(cls.get(ch.upper(), re.escape(ch)) for ch in chars)
    return re.search(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", str(text or ""), re.I) is not None


def strong_codes(text, codes, decoded=(), limit=WEB_CODES_PER_ALBUM):
    """The codes worth searching beyond the databases, strongest first: barcodes decoded from
    the bars, then barcodes printed and read whole (not completed by the check digit), then
    catalogue numbers read whole (as printed, O/0 and I/1 aside; not a reading assembled
    from letters taken as digits). Junk codes never; at most `limit`."""
    out = []
    whole = set(mc.barcodes_read_whole(text, codes.get("barcodes") or ()))
    for b in sorted(decoded or ()) + [b for b in codes.get("barcodes") or () if b in whole]:
        if not junk_code(b, "barcode") and mc.barcode_key(b) not in {mc.barcode_key(x) for x in out}:
            out.append(b)
    for c in codes.get("catnos") or ():
        if junk_code(c, "catno") or any(mc.norm_code(c) == mc.norm_code(x) for x in out):
            continue
        digits_only = not re.search(r"[A-Za-z]", str(c))
        if (_digits_printed_as_catno(c, text) if digits_only else _read_whole(c, text)):
            out.append(c)
    return out[:limit]


def code_kinds(codes, decoded=()):
    """{code: "barcode" | "catno"} for the codes codes_from_ocr_text found and the barcodes
    decoded from the bars: what each was read as, for variant_release_links."""
    kinds = {str(c): "catno" for c in codes.get("catnos") or ()}
    kinds.update({str(b): "barcode" for b in list(codes.get("barcodes") or ()) + list(decoded or ())})
    return kinds


def _numbers_as_digits(code):
    """O read for 0 and I for 1 beside a digit: "QDISSO201CDD" -> "QDISS0201CDD"."""
    s = str(code)
    while True:
        t = re.sub(r"(?<=\d)[Oo]|[Oo](?=\d)", "0", s)
        t = re.sub(r"(?<=\d)I|I(?=\d)", "1", t)
        if t == s:
            return s
        s = t


def _words_as_letters(code):
    """0 read for O and 1 for I between letters: "QD1SS0201" -> "QDISS0201"."""
    s = str(code)
    s = re.sub(r"(?<=[A-Za-z])0(?=[A-Za-z])|^0(?=[A-Za-z]{2})|(?<=[A-Za-z]{2})0$", "O", s)
    return re.sub(r"(?<=[A-Za-z])1(?=[A-Za-z])|^1(?=[A-Za-z]{2})|(?<=[A-Za-z]{2})1$", "I", s)


def code_variants(code, limit=5, kind="catno"):
    """Other spellings of a catalogue number to search when it found nothing as read:
    separators removed, or a space, hyphen or dot between its letter and digit groups,
    and (only for a code of letters and digits) O/0 and I/1 told apart by what stands
    beside them. Never the code itself; at most `limit`."""
    s = str(code or "").strip()
    bases = [s]
    if re.search(r"[A-Za-z]", s) and re.search(r"\d", s):
        # the readings with O/0 and I/1 changed first (when they differ), then the code as read
        bases = [b for b in (_numbers_as_digits(s), _words_as_letters(s)) if b != s] + [s]
    forms, dotted = [], []
    for b in bases:
        compact = re.sub(r"[\s\-.]", "", b)
        groups = re.findall(r"[A-Za-z]+|\d+", compact)
        forms += [b, compact] + ([" ".join(groups), "-".join(groups)] if len(groups) > 1 else [])
        dotted += [".".join(groups)] if len(groups) > 1 else []
    out = []
    for f in forms + dotted:
        same_kind = bool(re.search(r"[A-Za-z]", f)) == bool(re.search(r"[A-Za-z]", s))
        if f and f != s and f not in out and same_kind and not junk_code(f, kind):
            out.append(f)
    return out[:limit]


def barcode_spellings(code):
    """A barcode as sleeves and Discogs print it: EAN-13 "5 013929 020160", UPC-A
    "0 16861 84112 7"."""
    k = re.sub(r"\D", "", str(code or ""))
    out = []
    if len(k) == 13:
        out.append(f"{k[0]} {k[1:7]} {k[7:]}")
    if len(k.lstrip("0")) <= 12:
        u = k.lstrip("0").zfill(12)
        out.append(f"{u[0]} {u[1:6]} {u[6:11]} {u[11]}")
    return out


def _carries(cand, code, kind=None):
    """Does a candidate list this barcode or catalogue number? (`kind` as junk_code's)"""
    if (kind or code_kind(code)) == "barcode":
        return mc.barcode_key(code) in {mc.barcode_key(b) for b in cand.get("barcodes") or ()}
    return mc.catnos_agree([code, _numbers_as_digits(code)], cand.get("catnos") or ())


def variant_release_links(http, codes, known, use_mb=True, use_discogs=True, per_search=3,
                          kinds=None, notes=None):
    """Releases found for a code under another spelling: for each code no candidate in
    `known` lists, its variants (code_variants; a barcode spaced as printed) asked of
    MusicBrainz (catno:) and Discogs (catno= / barcode=) until one finds something, then
    Discogs' free-text search for the code (it reads notes and identifiers too). What the
    free search used to cover. `kinds` says which codes are barcodes and which catalogue
    numbers ({code: "barcode" | "catno"}; guessed by code_kind when missing). Answers are
    cached by Http. A database that fails is asked no more in this call (a note in
    `notes`); only a rejected token is raised. Returns (discogs ids, mb ids)."""
    dg, mb = [], []
    failed = set()

    def ask(host, url):
        if host in failed:
            return None
        try:
            return http.get_json(url, host)
        except AuthError:
            raise
        except Exception as exc:
            failed.add(host)
            name = "MusicBrainz" if host == "mb" else "Discogs"
            if notes is not None:
                notes.append(f"{name} search of other spellings of the codes failed ({exc})")
            return None

    def add(into, ids):
        for rid in ids[:per_search]:
            if str(rid) not in into:
                into.append(str(rid))
        return bool(ids)

    def mb_ids(query):
        data = ask("mb", f"https://musicbrainz.org/ws/2/release/?query={q(query)}&fmt=json&limit=15")
        return [r["id"] for r in (data or {}).get("releases", []) if r.get("id")]

    def dg_ids(search):
        data = ask("discogs", f"https://api.discogs.com/database/search?type=release&per_page=15&{search}")
        return [r["id"] for r in (data or {}).get("results", []) if r.get("id")]

    for code in codes:
        kind = (kinds or {}).get(str(code)) or code_kind(code)
        if any(_carries(c, code, kind) for c in known):
            continue
        barcode = kind == "barcode"
        hit = False
        for form in (barcode_spellings(code) if barcode else code_variants(code, kind=kind)):
            if use_mb and not barcode:
                hit = add(mb, mb_ids(f'catno:"{form}"')) or hit
            if use_discogs:
                hit = add(dg, dg_ids(f"{'barcode' if barcode else 'catno'}={q(form)}")) or hit
            if hit:
                break
        if not hit and use_discogs:
            add(dg, dg_ids(f"q={q(code)}"))
    return dg[:8], mb[:8]


def ocr_text(paths):
    """OCR via the tesseract program itself (no pytesseract needed): each scan's page text."""
    try:
        import PIL.Image  # noqa: F401
    except ImportError:
        return ""
    chunks = []
    for p in paths:
        try:
            chunks.append(scan_page(p)[1])            # in colour, in its own script (OCR-3)
        except Exception:
            continue
    return "\n".join(chunks)


OCR_MODES = ("auto", "on", "off")


def ocr_mode(value):
    """--ocr or a profile's "ocr" as one of OCR_MODES: True (the --ocr flag) is on,
    False/None/"" off; anything unknown is off."""
    if value is True:
        return "on"
    v = str(value or "off").strip().casefold()
    return v if v in OCR_MODES else "off"


def has_scans(album_dir):
    """Does the folder hold scans to read (images other than a plain cover.jpg or a
    picture saved from a shop) or a PDF booklet? What `ocr: auto` asks."""
    for dirpath, dirs, names in os.walk(album_dir):
        dirs[:] = [d for d in dirs if not _NOT_A_SCAN_DIR.match(d)]
        for n in names:
            p = Path(dirpath) / n
            ext = p.suffix.lower()
            if ext == ".pdf":
                return True
            if ext in IMAGE_EXT and not _NOT_A_SCAN.match(p.stem) and not web_image(p):
                return True
    return False


def ocr_wanted(value, album_dir):
    """Is OCR run for this album? on: always; off: never; auto: when it has scans or a PDF."""
    mode = ocr_mode(value)
    return mode == "on" or (mode == "auto" and has_scans(album_dir))


def embedded_cover(album, max_tracks=4):
    """The front cover embedded in the album's first tracks, as (bytes, key) or (None, "")."""
    import hashlib
    try:
        import artwork
    except Exception:
        return None, ""
    for t in list(album.get("tracks") or ())[:max_tracks]:
        try:
            data = artwork.embedded_front(t.get("path") or "")
        except Exception:
            data = None
        if data:
            return data, hashlib.md5((OCR_VERSION + "|cover|").encode() + data).hexdigest()
    return None, ""


# A long printed number: on a small embedded cover the digits under a barcode are never
# trusted as read (only a barcode zbar decodes whole is), so OCR text loses them.
_LONG_NUMBER = re.compile(r"(?<![\w-])\d(?:[ \t°'’·.\-]{0,2}\d){10,}")


def ocr_cover(data):
    """Text and barcodes on an embedded front cover: {"text", "barcodes"}. The text keeps
    words and codes (catalogue number, label), not long numbers; a barcode counts only when
    decoded whole with a right check digit (a full UPC-A or EAN-13, as on scans)."""
    import tempfile
    try:
        with tempfile.NamedTemporaryFile(suffix=".img") as tmp:
            tmp.write(data)
            tmp.flush()
            try:
                text = ocr_text([tmp.name])
                codes = ocr_barcodes([tmp.name])
            finally:
                _DIGESTS.pop(tmp.name, None)          # (a temporary file's: not kept per cover)
    except Exception:
        return {"text": "", "barcodes": []}
    return {"text": _LONG_NUMBER.sub(" ", text or ""),
            "barcodes": sorted(c for c in codes or () if len(c) >= 12 and mc.valid_barcode(c))}


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------
def release_fields(c):
    """What the rules check of an identified release (a candidate or its summary): its album,
    artist and, when it names any, genres (no genre is no value, not an empty one)."""
    genre = c.get("genre") or []
    genre = [genre] if isinstance(genre, str) else [g for g in genre if g]
    return {"album": [c.get("title") or ""], "albumartist": [c.get("artist") or ""],
            "artist": [c.get("artist") or ""], **({"genre": genre} if genre else {})}


TWIN_LENGTHS_MIN_FRAC = 0.55     # (FIL-3: as auto_min_duration_frac_with_code)


def legacy_view(o):
    """TIE-1, for the tools that read saved results (tag_albums.py, web_tag.py, inbox.py): a sure
    result whose pressing a tie-break only suggested (best "tie_guess") is album known - status
    "review" with the tied pressings as an album-only answer - never a pressing to tag in full.
    Any other result as it is."""
    best = (o or {}).get("best") or {}
    guess = best.get("tie_guess")
    if not isinstance(o, dict) or o.get("status") != "auto" or not guess:
        return o
    keys = ("source", "id", "label", "country", "formats", "year", "layout")
    tied = [{k: x.get(k) for k in keys} for x in [guess.get("pick") or {}] + list(guess.get("others") or [])]
    return dict(o, status="review", album_only={"source": "", "no_lengths": False, "other_kind": False,
                                                 "tied": tied, "suggested": True},
                why=list(o.get("why") or []) + [f"pressing suggested ({guess.get('by')}), not proven (TIE-1)"])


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


def discid_less_tie(http, album, res, cfg, at_most=3):
    """TOC-3 / TIE-1: MusicBrainz's pick carries your exact disc ID, and a pressing within the
    margin of it, of as many tracks, does not: when that pressing has no disc ID attached to any
    of its audio media (one look-up of its disc IDs, cached; at most AT_MOST), the disc ID's
    absence from it is unknown, not another disc (Madlib - Medicine Show: The Brick, the 2016
    reissue d9c407e9 beside the 2012 box 7bc10ce4) - album["discid_less"] names it and the
    candidates are scored again, so the tie rules propose a pressing (album known), never the
    disc ID choosing it. res, or the result scored again."""
    best = (res or {}).get("best")
    if not best or not album.get("exact_toc_releases") or not mc._exact_toc(best):
        return res
    n = len(best["cand"].get("tracks") or ())
    # (pressings of this one release's title and shape - never a one-disc album beside a box's disc
    # view, DSC-12a decides those)
    if best["cand"].get("box_disc"):
        return res
    pool = [s for s in res.get("scored") or () if s is not best and s["cand"].get("source") == "mb"
            and not s["cand"].get("box_disc")
            and mc.title_sim(str(s["cand"].get("title") or ""), str(best["cand"].get("title") or "")) >= 0.85
            and (s["cand"].get("disc_count") or 1) == (best["cand"].get("disc_count") or 1)
            and not mc._exact_toc(s) and s.get("tracks_ok") and len(s["cand"].get("tracks") or ()) == n
            and abs(float(s["confidence"]) - float(best["confidence"])) < cfg["auto_min_margin"]
            and str(s["cand"]["id"]) not in (album.get("discid_less") or ())]
    found = set()
    for s in pool[:at_most]:
        rid = str(s["cand"]["id"])
        try:
            det = http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}?inc=discids&fmt=json", "mb")
        except ProviderUnavailable:
            continue
        media = [m for m in (det or {}).get("media") or () if str(m.get("format") or "").lower() not in _MB_VIDEO_FORMATS]
        # (an answer listing each medium's disc IDs - none on any: "discs": [] each)
        if media and all("discs" in m for m in media) and not any(m["discs"] for m in media):
            found.add(rid)
    if not found:
        return res
    album["discid_less"] = set(album.get("discid_less") or ()) | found
    cands = [_whole(s) for s in res.get("scored") or ()]
    scored = mc.code_twins(album, [mc.score_candidate(album, c, cfg) for c in cands], cfg)
    return dict(mc.classify(scored, cfg), scored=scored, source=res.get("source") or "mb")


def run_source(name, finder, album, cfg, ocr_txt=""):
    cands = finder()
    mc.note_titles(album, cands)                       # (FLD-1: one decision for every pressing)
    # (BAR-13: an entry carrying your code, too sparse to compare, scored with its full twin's tracks)
    mc.settle_title_numbers(album, cands)
    scored = mc.code_twins(album, [mc.score_candidate(album, c, cfg, ocr_txt) for c in cands], cfg, ocr_txt)
    res = mc.classify(scored, cfg)
    res["scored"] = scored
    res["source"] = name
    return res


def _combine(mb_res, dg_res, countries=None, prefs=None, album=None):
    """match_core.combine, but always a result: when neither provider gave one (MusicBrainz
    down and Discogs failing too) it is a "no match" whose reasons the provider errors
    in the album's notes complete (the album is then retried, not filed). prefs
    (match_core.release_preferences): Picard's preferred release types and formats. album:
    an album whose artist is unknown gives its title searches' artists to ARU-1's rival check
    (a rival Discogs' search found counts when its details fail: _aru1_hits)."""
    return mc.combine(mb_res, dg_res, countries, prefs, _aru1_hits(album)) or {
        "status": "nomatch", "best": None, "runner_up": None, "margin": None,
        "why": ["no provider gave a result"]}


def _aru1_hits(album):
    """ARU-1: the artists an unknown-artist album's title searches found so far (MusicBrainz's
    and Discogs'), for the rival check of combine; () when the artist is known."""
    if not (album or {}).get("artist_unknown"):
        return ()
    return tuple(album.get("title_hit_artists") or ()) + tuple(album.get("title_hit_artists_dg") or ())


def _distinctive(code):
    """A catalogue number OCR cannot make up from a year or a phone number: 5+ characters,
    letters and digits ("omm0132")."""
    k = mc.norm_code(code)
    return len(k) >= 5 and bool(re.search(r"[a-z]", k)) and bool(re.search(r"\d", k))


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
              for b in s["cand"].get("barcodes") or ()}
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


def log_title_step(http, album, cfg, dm, mb_res, dg_res, final, text, use_mb, use_discogs, out, source_notes,
                   provider_errors=None):
    """The album a rip log's header names, searched when it differs from the folder's and
    the result is not sure (Jesu - Sun Down / Sun Rise: the log reads "Jesu / Conqueror
    (Japanese Bonus Disc)", and only Conqueror's disc 2 is this folder, _box_disc). Its name is
    a title to search, never evidence. Returns (mb_res, dg_res, final)."""
    if final.get("status") == "auto" or not (use_mb or use_discogs):
        return mb_res, dg_res, final
    searched = {_search_key(album["title"], album["artist"])}
    for artist, title in album.get("log_titles") or ():
        key = _search_key(title, artist or album["artist"])
        if key in searched:
            continue
        searched.add(key)
        new_mb, new_dg, notes, failures = probe_search(
            http, shop_probe(album, {"artist": artist, "title": title}), "rip log's album title", album, cfg, dm,
            mb_res, dg_res, text, use_mb, use_discogs, provider_errors)
        source_notes.extend(failures)
        out["log_title_searched"] = list(out.get("log_title_searched") or []) + [f"{artist} / {title}"] + notes
        if new_mb is not mb_res or new_dg is not dg_res:
            mb_res, dg_res = new_mb, new_dg
            final = _combine(mb_res, dg_res, album=album)
    return mb_res, dg_res, final


# Programs whose window title an OCR of a screenshot reads (iZotope RX, Audacity, Spek ...)
_APP_TITLE = re.compile(r"\b(?:izotope|rx\s*\d+\s*(?:audio\s*)?editor|audacity|spek|adobe\s+audition|sound\s*forge|"
                        r"foobar2000|spectrogram|spectral\s+frequency)\b", re.I)
_FILE_EXT = re.compile(r"\.(?:wav|wv|flac|ape|mp3|m4a|aiff?|dsf|png|jpe?g|tiff?|bmp|cue|log|txt|nfo|pdf)\b", re.I)


def _is_code(name):
    """Whether a file's name is one catalogue number or barcode and nothing else."""
    codes = mc.codes_from_ocr_text(name)
    return any(mc.norm_code(c) == mc.norm_code(name) for c in codes["catnos"] + codes["barcodes"])


# Documents someone TYPED (a ripper's notes, an .nfo, a saved web page): a barcode found only
# in them is perhaps copied from another edition's page, so it never proves the pressing
# (match_core.typed_only_barcode). Rip logs, cue sheets (CATALOG: the disc's own MCN), PDF
# and Word booklets are the copy's own print.
TYPED_DOC_EXT = {".txt", ".nfo", ".info", ".md", ".htm", ".html", ".xml", ".json", ".csv", ".rtf"}


def split_documents(docs_txt, foreign=()):
    """(typed, printed): documents_text's sections by kind of document (TYPED_DOC_EXT).
    foreign: the names of cue sheets that fit no disc of the files (foreign_cues): their
    CATALOG is not this copy's, so they go with the typed text (a cue sheet that cannot be
    checked stays printed)."""
    typed, printed = [], []
    foreign = set(foreign or ())
    parts = re.split(r"(?m)^\(([^\n]*)\)\n", docs_txt or "")
    printed.append(parts[0])
    for name, body in zip(parts[1::2], parts[2::2]):
        (typed if Path(name).suffix.lower() in TYPED_DOC_EXT or name in foreign else printed).append(body)
    return "\n".join(typed), "\n".join(printed)


def drop_file_name_lines(text, album_dir):
    """The text without its lines that are a file's name: a document's "(name.cue)" heading,
    a screenshot's title bar ("Terrestrials (2014, SUNN200, side A).wv - iZotope RX 7") or
    any line naming a file of the folder (or one its cue sheet names)."""
    stems = set()
    for dirpath, _d, files in os.walk(album_dir):
        for n in files:
            stems.add(Path(n).stem)
            if n.lower().endswith(".cue"):
                try:
                    stems.update(Path(f).stem for f in
                                 re.findall(r'(?im)^\s*FILE\s+"([^"]+)"', _read_log(Path(dirpath) / n)))
                except OSError:
                    pass
    # only names holding a code ("sunn200", a long number): a track's name read off the
    # back cover ("01 acid mist tomorrow") is print, and stays. A name that is the code alone
    # ("QDISS0201CDD.jpg", "5013929020160.jpg") is the print the scan shows: it stays too.
    names = {mc.fold(n) for n in stems if not _is_code(n)}
    names = {n for n in names if len(n) >= 8 and re.search(r"[a-z]+\d|\d[a-z]+|\d{5,}", n)}
    kept = []
    for line in str(text or "").splitlines():
        low = mc.fold(line)
        if _APP_TITLE.search(line) or _FILE_EXT.search(line) or any(n in low for n in names):
            continue
        kept.append(line)
    return "\n".join(kept)


def _needs_investigation(final, album, ocr_txt, base):
    if not any(Path(d).suffix.lower() in IMAGE_EXT | DOC_EXT for _r, _d, fs in os.walk(base) for d in fs):
        return False
    if final.get("status") != "auto":
        return True
    best = final.get("best") or {}
    cand = best.get("cand") or {}
    have = {mc.barcode_key(b) for b in cand.get("barcodes") or ()}
    codes = mc.codes_from_ocr_text(ocr_txt)
    # the barcodes printed on the scans, and those decoded from them (cached by ocr_barcodes:
    # Kreator - Enemy Of God Revisited, 693723019529, while the pick had none)
    read = {mc.barcode_key(b) for b in list(codes["barcodes"]) + sorted(album.get("ocr_barcodes") or ())}
    if read and not (read & have):
        return True                                # the scans name another pressing
    if best.get("code") and best["code"] not in mc.WEAK_BARCODES:
        return False                               # a number of yours is on the pick already
    # catalogue numbers read on the scans (distinctive ones: letters and digits, as
    # score_candidate counts them) or typed in the rip log's paths, on the pick not at all
    theirs = cand.get("catnos") or ()
    mine = [c for c in codes["catnos"] if _distinctive(c)] + list(album.get("catnos_from_logs") or ())
    return bool(mine and theirs and not mc.catnos_agree(mine, theirs))


def _joined(readings):
    return "\n".join(r for r in readings if r)


def _barcode_settles(final, album):
    """A barcode decoded off the scans found the release the matcher is sure of: it is
    sure ("auto") and its pick carries that barcode."""
    decoded = {mc.barcode_key(b) for b in album.get("ocr_barcodes") or ()} - {""}
    if not decoded or final.get("status") != "auto":
        return False
    cand = (final.get("best") or {}).get("cand") or {}
    return bool(decoded & {mc.barcode_key(b) for b in cand.get("barcodes") or ()})


def plausible_scan_catno(code):
    """A catalogue number OCR read off a scan that may be one, not a misreading ("ZB 44",
    "Aq30" on a sleeve's artwork): the shape codes_from_ocr_text reads and no junk_code
    (5+ characters, letters and digits: "AMG 099", "NB 6570-2", "FO40CD" stay). Codes
    from tags, rip logs and file names are not asked this."""
    return not junk_code(code, "catno")


def scan_catnos(codes, kept_text=""):
    """codes["catnos"] without the misreadings (plausible_scan_catno), except those KEPT_TEXT
    (the folder's documents: rip logs, notes) names as well."""
    kept = {mc.norm_code(c) for c in mc.codes_from_ocr_text(kept_text, limit=50)["catnos"]} if kept_text else set()
    return [c for c in codes if mc.norm_code(c) in kept or plausible_scan_catno(c)]


INVESTIGATE_FIRST = 6        # scans the investigation reads first, in ocr_order's order
INVESTIGATE_BUDGET_S = 900


def investigate(http, base, album, cfg, dm, mb_res, dg_res, final, ocr_txt, out, notes, use_mb, use_discogs, db):
    """Read everything again, harder, and search every code found everywhere. In stages:
    the first INVESTIGATE_FIRST scans (those most likely to carry a code), their codes
    searched; the rest only when that leaves the album unsure. One time budget for all."""
    inventory = {}
    images, _key = list_images(base, 80, inventory)
    log = album.setdefault("scan_log", new_scan_log())
    reread, stopped, deep_failed = [], [], set()       # SCN-1: what this reading covered
    stages = [images[:INVESTIGATE_FIRST], images[INVESTIGATE_FIRST:]] if images else [[]]
    started = time.time()
    state = {"deep": "", "tried": ({mc.barcode_key(b) for b in album["barcodes"]}
                                   | {mc.norm_code(c) for c in album.get("catno_search", [])}),
             "asked": set(), "titled": False, "codes": [], "strong": [], "dg_ids": [], "mb_ids": [],
             "found": 0, "kept_text": "", "rings": not album.get("ring_text")}
    text = ocr_txt
    for n, stage in enumerate(stages):
        if n and not stage:
            break
        left = INVESTIGATE_BUDGET_S - (time.time() - started)
        dlog = new_scan_log()                          # (this reading's own: which of these failed)
        deep = _joined(each_scan(db, "deep", stage, lambda p: ocr_deep([p]), dlog, budget_s=left))
        reread += [p for p in stage if str(p) not in (dlog.get("unread") or ())]
        log["read"] |= dlog["read"]
        for p, v in dlog["text"].items():
            log["text"].setdefault(p, []).extend(v)
        if dlog.get("unread"):
            log.setdefault("unread", set()).update(dlog["unread"])
            deep_failed.update(str(x) for x in dlog["unread"])
        if stage and time.time() - started > INVESTIGATE_BUDGET_S:
            deep += "\n(investigation stopped: time budget used)"
            stopped.append("its time budget used")
        if stage and state["rings"]:
            # the disc rings on their own as well: a matrix that clearly differs is told from them only
            rings = _joined(each_scan(db, "disc-rings-4", stage[:40], lambda p: ocr_disc_rings([p]), log,
                                      budget_s=60.0))
            if rings:
                album["ring_text"] = _joined([album.get("ring_text") or "", rings])
        if stage and not album.get("ocr_barcodes"):
            # the bars decoded on every scan, not only the first ones the first pass read; a
            # decoded code is in the text whole, so it is searched and counts as read. Scans
            # the first pass decoded without a result are not decoded again (~100 s)
            todo = [p for p in stage if p not in log["no_bars"]]
            decoded = decoded_barcodes(db, todo, log) if todo else set()
            if decoded:
                album["ocr_barcodes"] = decoded
                deep = deep + "\n" + "\n".join(sorted(decoded))
        if n == 0:
            deep = deep + "\n" + pdf_deep(base, db)
        state["deep"] = (state["deep"] + "\n" + deep).strip()
        # file names and screenshot title bars are no print, read deep as in _process (R12)
        text = drop_file_name_lines(ocr_txt + "\n" + state["deep"], base).strip()
        mb_res, dg_res, new_final = _investigate_codes(http, base, album, cfg, dm, mb_res, dg_res, final,
                                                       text, state, notes, use_mb, use_discogs)
        if n + 1 < len(stages) and stages[n + 1] and not _needs_investigation(new_final, album, text, base):
            stopped.append("the rest not needed")
            break                                      # sure now: the other scans are not read
    engine = web_engine(cfg)[0]
    web_codes = state["codes"]
    out["investigated"] = {"codes": web_codes, "strong": state["strong"], "web_engine": engine,
                           "web_discogs": state["dg_ids"], "web_mb": state["mb_ids"],
                           "found": state["found"]}
    where = "MusicBrainz, Discogs" + (f" and the web ({engine})" if engine != "none" else
                                      " (other spellings too)")
    if inventory.get("left_out"):
        stopped.append(f"only the first {len(images)} images looked at, "
                       f"{inventory['left_out']} others not read")
    failed = len(deep_failed)                          # (this investigation's own readings only)
    if failed:
        stopped.append(f"{failed} could not be read")
    elif len(reread) < len(images) and not stopped:
        stopped.append("the others could not be read")
    if inventory.get("unreadable"):
        stopped.append(f"{inventory['unreadable']} image file(s) unreadable")
    # counted among the folder's unique images: a copy of a scan read is no scan unread
    unique = inventory.get("unique", len(images))
    read_again = (f"{len(reread)} of {unique}"
                  f" scans read again in full" + (f" ({'; '.join(stopped)})" if stopped else ""))
    out["investigated"]["scans"] = {"read_again": len(reread), "listed": len(images), "unique": unique,
                                    "found": inventory.get("found", len(images)),
                                    "duplicates": inventory.get("duplicates", 0),
                                    "left_out": inventory.get("left_out", 0),
                                    "unreadable": inventory.get("unreadable", 0), "stopped": stopped}
    web_codes = _codes_of_this_album(web_codes, new_final, (mb_res, dg_res))     # EVI-12
    if new_final.get("best"):
        new_final["best"]["notes"] = new_final["best"]["notes"] + [
            f"investigated: {read_again}; codes "
            + (", ".join(web_codes[:6]) or "none") + f" searched on {where}"]
    if new_final.get("status") != "auto":
        new_final["why"] = list(new_final.get("why") or []) + [
            "investigated: " + (f"codes {', '.join(web_codes[:6])} searched on {where}"
                                if web_codes else "no catalogue number or barcode readable on any scan")]
    return mb_res, dg_res, new_final, text


def _investigate_codes(http, base, album, cfg, dm, mb_res, dg_res, final, text, state, notes, use_mb,
                       use_discogs):
    """One stage of investigate: the codes in TEXT not searched yet, searched on MusicBrainz
    and Discogs (other spellings too) and the web; every candidate scored again with TEXT."""
    codes = mc.codes_from_ocr_text(text, limit=10)
    if not state["kept_text"]:
        state["kept_text"] = documents_text(base, ocr=False) or " "
    # a misreading ("ZB 44") is not searched; the documents' numbers are, as typed
    codes["catnos"] = scan_catnos(codes["catnos"], state["kept_text"])
    tried = state["tried"]
    new_b = [b for b in codes["barcodes"] if mc.barcode_key(b) not in tried]
    new_c = [c for c in codes["catnos"] if mc.norm_code(c) not in tried]
    tried.update(mc.barcode_key(b) for b in new_b)
    tried.update(mc.norm_code(c) for c in new_c)
    found = {"mb": [], "discogs": []}
    probe = dict(album, barcodes=set(new_b), catno_search=new_c, narrow_codes_first=True)
    if new_b or new_c:
        if use_mb:
            try:
                found["mb"] = mb_search(http, probe, cfg)
            except Exception:
                # (BAR-4: a barcode whose search failed is never "on no release")
                album["investigation_search_failed"] = True
                raise
        if use_discogs:
            try:
                found["discogs"] = discogs_search(http, probe, cfg, dm)
            except AuthError:
                raise
            except Exception as exc:
                album["investigation_search_failed"] = True          # (BAR-4)
                notes.append(f"Discogs search of codes from the investigation failed ({exc})")
    for c in codes["barcodes"] + codes["catnos"]:
        if c not in state["codes"]:
            state["codes"].append(c)
    first = mc.artist_parts(album["artist"])[0]
    # the strongest codes (at most 3, never junk) that no candidate lists: first their other
    # spellings on MusicBrainz and Discogs (free, cached), then the web when an engine is set up
    strong = strong_codes(text, codes, album.get("ocr_barcodes"))
    state["strong"] = strong
    kinds = code_kinds(codes, album.get("ocr_barcodes"))
    known = (found["mb"] + found["discogs"] + [s["cand"] for s in (mb_res or {}).get("scored", [])]
             + [s["cand"] for s in (dg_res or {}).get("scored", [])])
    # each code asked once, whichever stage read it
    missing = [c for c in strong if not any(_carries(k, c, kinds.get(c)) for k in known)
               and c not in state["asked"]]
    state["asked"].update(missing)
    dg_ids, mb_ids = (variant_release_links(http, missing, known, use_mb, use_discogs, kinds=kinds, notes=notes)
                      if missing else ([], []))
    engine = web_engine(cfg)[0]
    if engine != "none" and not dg_ids and not mb_ids:
        # the web: pages naming the codes, linking to the release on Discogs or MusicBrainz
        dg_ids, mb_ids = web_release_links(http, missing, first, cfg=cfg, notes=notes) if missing else ([], [])
        if not dg_ids and not mb_ids and not strong and not state["titled"]:
            # no code to tie it to: the album's own name on the web, once
            state["titled"] = True
            album["web_titled"] = True                 # (WEB-2 does not search it again)
            title = mc.search_title(album["title"])
            dg_ids, mb_ids = web_release_links(http, [f"{title}\" \"{first}"], "", limit=1, cfg=cfg, notes=notes)
    state["dg_ids"] += [x for x in dg_ids if x not in state["dg_ids"]]
    state["mb_ids"] += [x for x in mb_ids if x not in state["mb_ids"]]
    have = {str(c["id"]) for c in found["discogs"]} | {str(s["cand"]["id"]) for s in (dg_res or {}).get("scored", [])}
    for rid in dg_ids:
        if use_discogs and rid not in have:
            det = http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            if det:
                found["discogs"].append(discogs_candidate(det, dm))
    have = {c["id"] for c in found["mb"]} | {s["cand"]["id"] for s in (mb_res or {}).get("scored", [])}
    for rid in mb_ids:
        if use_mb and rid not in have:
            det = http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                f"?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb")
            if det:
                found["mb"].append(mb_candidate(det))
    # (a barcode only typed in the notes or a saved page is searched, never your copy's own)
    sure = [b for b in mc.barcodes_read_whole(text, new_b) if not mc.typed_only_barcode(album, b)]
    if sure and not album["barcodes"]:
        album["barcodes"] = set(sure)
    state["found"] += len(found["mb"]) + len(found["discogs"])
    mb_res = _scored_again(mb_res, found["mb"], "mb", album, cfg, text)
    dg_res = _scored_again(dg_res, found["discogs"], "discogs", album, cfg, text)
    return mb_res, dg_res, mc.combine(mb_res, dg_res, hits=_aru1_hits(album)) or final


WEB_TITLE_LINKS = 3
_WEB_BANDCAMP = re.compile(r"https?://[a-z0-9-]+\.bandcamp\.com/album/[A-Za-z0-9_-]+")


def _fetch_linked(http, dm, ids, source, have):
    """The candidates of the release IDs a web page linked (not already scored)."""
    out = []
    for rid in ids:
        if rid in have:
            continue
        if source == "discogs":
            det = http.get_json(f"https://api.discogs.com/releases/{rid}", "discogs")
            if det:
                out.append(discogs_candidate(det, dm))
        else:
            det = http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                f"?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb")
            if det:
                out.append(mb_candidate(det))
    return out


def _files_name_another(album, final) -> bool:
    """The files' release ID tags name a release other than the pick (its own ID, its twin)."""
    best = (final or {}).get("best") or {}
    c = best.get("cand") or {}
    pick = {norm_release_id("discogs_release_id" if c.get("source") == "discogs" else "musicbrainz_albumid",
                            c.get("id")),
            norm_release_id("musicbrainz_albumid", final.get("mb_twin") or ""),
            norm_release_id("discogs_release_id", final.get("dg_twin") or "")} - {""}
    held = {norm_release_id(f, v) for f, vs in ((album or {}).get("file_release_ids") or {}).items() for v in vs or ()}
    return bool(held - pick)


MB_LINKED_CANDIDATES = 3       # (the best MusicBrainz candidates whose Discogs links are fetched)
MB_LINKED_FETCHES = 4          # (at most this many Discogs releases fetched for one album)


def mb_linked_step(http, dm, album, cfg, mb_res, dg_res, final, text, notes):
    """The Discogs releases the best MusicBrainz candidates link (url-rels) that Discogs's
    search did not return: fetched (the client's cache and pacing) and scored with the others.
    (dg_res, final), unchanged when there are none or the lookups fail."""
    have = {str(s["cand"]["id"]) for s in (dg_res or {}).get("scored") or ()}
    best = sorted(mb_res.get("scored") or (), key=lambda s: -(s.get("confidence") or 0))[:MB_LINKED_CANDIDATES]
    ids = [d for s in best for d in sorted(mc.linked_discogs(s["cand"])) if d not in have]
    ids = list(dict.fromkeys(ids))[:MB_LINKED_FETCHES]
    if not ids:
        return dg_res, final
    new = []
    for rid in ids:                          # (each apart: one failing keeps those fetched)
        try:
            new += _fetch_linked(http, dm, [rid], "discogs", have)
        except AuthError:
            raise                            # (the token rejected: as every Discogs call site)
        except Exception as exc:             # (an outage: no evidence either way)
            notes.append(f"Discogs lookup of release {rid}, which MusicBrainz links, failed ({exc})")
    if not new:
        return dg_res, final
    seen_ids = _cand_ids(mb_res, dg_res)
    dg_res = _scored_again(dg_res, new, "discogs", album, cfg, text)
    _note_found(album, seen_ids, (mb_res, dg_res), "mb_link")
    return dg_res, _combine(mb_res, dg_res, album=album)


def title_web_step(http, album, cfg, dm, mb_res, dg_res, final, text, use_mb, use_discogs, out, notes):
    """WEB-2, the last search: an album still unsure after the databases, the scans, the
    shops and gnudb (not even the album known) is searched once on the web by its own name,
    with the engines the profile chose (none: skipped). Only links are kept: MusicBrainz and
    Discogs release pages, fetched through their APIs and scored against the files like any
    other candidate (they may prove the pressing as any match does), and Bandcamp album pages,
    for the web step's Partial tags (out["web_bandcamp"]). Nothing is ever tagged from a
    search result's own text."""
    if (final or {}).get("status") == "auto" or album.get("web_titled") or not web_engines(cfg):
        return mb_res, dg_res, final
    if final and final.get("best") and mc.album_only(final, cfg, tie_source(album, final)):
        return mb_res, dg_res, final
    first = mc.artist_parts(album.get("artist") or "")[0].replace('"', "")
    title = mc.search_title(album.get("title") or "").replace('"', "")
    if not first or not title:
        return mb_res, dg_res, final
    album["web_titled"] = True
    raw, engine = web_search(http, f'"{title}" "{first}"', cfg, notes)
    raw = urllib.parse.unquote(raw or "")
    # (a few of each: the databases' request limits are shared with every other album)
    dg_ids = list(dict.fromkeys(_WEB_DISCOGS.findall(raw)))[:WEB_TITLE_LINKS]
    mb_ids = list(dict.fromkeys(_WEB_MB.findall(raw)))[:WEB_TITLE_LINKS]
    bandcamp = list(dict.fromkeys(u.rstrip("/") for u in _WEB_BANDCAMP.findall(raw)))[:2]
    out["web_title_search"] = {"engine": engine, "discogs": dg_ids, "mb": mb_ids, "bandcamp": bandcamp}
    if bandcamp:
        out["web_bandcamp"] = bandcamp
    new_dg = _fetch_linked(http, dm, dg_ids, "discogs", {str(s["cand"]["id"]) for s in (dg_res or {}).get("scored", [])}) \
        if use_discogs else []
    new_mb = _fetch_linked(http, dm, mb_ids, "mb", {s["cand"]["id"] for s in (mb_res or {}).get("scored", [])}) \
        if use_mb else []
    if not new_dg and not new_mb:
        return mb_res, dg_res, final
    mb_res = _scored_again(mb_res, new_mb, "mb", album, cfg, text) if new_mb else mb_res
    dg_res = _scored_again(dg_res, new_dg, "discogs", album, cfg, text) if new_dg else dg_res
    return mb_res, dg_res, mc.combine(mb_res, dg_res, hits=_aru1_hits(album)) or final


def process(row, http, cfg, dm, args):
    """Decide one album. Every kind of evidence is tried first with the country
    preference switched off: it is the LAST resort, and a tie it settled early
    would skip the steps that can really tell the pressings apart (the scans,
    fingerprints, ISRCs)."""
    full_cfg = cfg
    # (evidence_pass: a pick by date or entry is held back for the country order: TIE-2)
    cfg = dict(cfg, preferred_countries=[], evidence_pass=bool(full_cfg.get("preferred_countries")))
    # FLD-2: a folder named "Artist - Album" whose files name no artist is read two ways: the
    # folder above as the artist (an artist's folder), and the folder name's own head (a flat
    # layout, "Downloads/Radiohead - OK Computer"). The first reading is looked up first - the
    # folder name's own when the folder above looks like a flat layout (flat_layout); the other
    # only when the first is not sure, and it is taken only when its result is strictly better
    # by tier (sure, over album known or for review, over no match): never on a score alone.
    # Every gate applies to either reading as to any album (artist, title, lengths, pressings).
    # Only beside a flat layout may the folder name's reading be sure: elsewhere the folder above
    # may well be the artist ("Radiohead/Live - At Wembley"), and what that reading finds is
    # proposed for you to confirm (review), never tagged by itself - also not as album known or
    # Partial (engine: reading_capped).
    # The cap comes before the comparison: away from a flat layout the folder name's reading is
    # at best for review, so it is never preferred to an album-known or review result of the
    # folder above's reading - only to no match.
    # (row "LayoutDir": the folder the album folder's name belongs to, when the matcher reads
    # another - one disc's or version's folder, a set's stage - engine._identify_album)
    first = dict(row)
    flat = bool(folder_reading(row.get("AlbumFolder")) and
                flat_layout(row.get("LayoutDir") or row["FullPath"], row.get("AlbumArtistFolder")))
    if flat:
        first["FolderReading"] = True
    local_before, fell_before = _mb_local_answers(), _mb_local_answers(fallbacks=True)
    out = _process(first, http, cfg, dm, args, full_cfg)
    out = _process_other_reading(out, row, first, flat, http, cfg, dm, args, full_cfg)
    if _mb_local_answers() > local_before:
        # LOC-1: said once in the album's evidence (a clue for the reviewer, never a reason);
        # a too-old dump's answer given because MusicBrainz did not answer says so
        import mb_local
        said = mb_local.note(fallback=_mb_local_answers(fallbacks=True) > fell_before)
        if said not in (out.get("reading_notes") or ()):
            out["reading_notes"] = list(out.get("reading_notes") or []) + [said]
    return out


def _mb_local_answers(fallbacks=False) -> int:
    """LOC-1: the MusicBrainz answers this thread was given from the local data so far
    (FALLBACKS: those of a too-old dump, given because MusicBrainz did not answer)."""
    try:
        import mb_local
        return mb_local.thread_fallbacks() if fallbacks else mb_local.thread_answers()
    except Exception:                                # noqa: BLE001
        return 0


def _process_other_reading(out, row, first, flat, http, cfg, dm, args, full_cfg):
    """process's FLD-2 second reading of the folder name, when the first was not sure."""
    best_other = 3 if flat else 2               # (what the other reading can reach)
    if out.pop("_other_reading", False) and out.get("status") not in ("auto", "error", "moved", "ignored",
                                                                      "skipped") \
            and _reading_tier(out) < best_other:
        other = dict(row, FolderReading=not first.get("FolderReading"), ReadingCapped=not flat)
        # (the optional AI step had its turn with the first reading: not asked twice for one album)
        args2 = copy.copy(args)
        args2.ai = None
        try:
            again = _process(other, http, cfg, dm, args2, full_cfg)
        except (ProviderUnavailable, AuthError):
            raise                                   # (an outage: retried as any lookup)
        except Exception as exc:                    # (the first reading's answer stands)
            _tell(f"FLD-2: the folder name's other reading of {row.get('FullPath')} failed "
                  f"({type(exc).__name__}: {exc}); the first reading's result is kept")
            again = None
        if again is not None:
            again.pop("_other_reading", None)
            if other["ReadingCapped"] and again.get("folder_reading"):
                _cap_reading(again, row)
            if _reading_tier(again) > _reading_tier(out):
                out = again
    if out.get("reading_notes") and out.get("status") != "auto":
        out["why"] = list(out.get("why") or []) + out["reading_notes"]       # (a sure pick: its evidence)
    return out


def _cap_reading(out, row):
    """FLD-2: OUT, found under the folder name's reading away from a flat layout: proposed for you
    to confirm (review), never sure - nor album known or Partial (engine: reading_capped)."""
    out["reading_capped"] = True
    parent = row.get("AlbumArtistFolder") or ""
    cap = (f"artist read from the folder name; the folder above, '{parent}', names another artist - "
           "confirm the release (FLD-2)" if parent else
           "artist read from the folder name; the folder above names no artist - confirm the release (FLD-2)")
    if out.get("status") == "auto":
        out["status"] = "review"
    out["why"] = list(out.get("why") or []) + [cap]


def _reading_tier(out):
    """FLD-2: how far a result got - sure 3, album known or for review 2, no match 1, an error
    or a lookup that failed (or nothing looked up) 0."""
    status = (out or {}).get("status")
    if status in ("error", "moved", "ignored", "skipped") or not status:
        return 0
    if status == "auto":
        return 3
    if status == "review" or (out or {}).get("album_only"):
        return 2
    return 1 if status == "nomatch" else 0


# The Discogs search runs on a worker thread while MusicBrainz is searched (each host on one
# thread, its pacing shared: Http.thread_clone), and the scans are read while the databases
# are searched (_ScanReads). Only the order of the work changes, never the result; False
# runs everything in turn (tests compare the two).
CONCURRENT_SOURCES = True
CONCURRENT_SCANS = True


def _process(row, http, cfg, dm, args, full_cfg):
    started = []                    # the worker threads and pools this album started
    try:
        return _process_album(row, http, cfg, dm, args, full_cfg, started)
    except BaseException:
        for w in started:           # given up (an error, a cancel): nothing left running
            w.abort()
        raise
    finally:
        for w in started:
            w.close()


def _process_album(row, http, cfg, dm, args, full_cfg, started):
    base = Path(row["FullPath"])
    if not base.is_dir():
        # Moved or renamed since the audit (Picard moves a folder when it tags the album).
        # Not a "no match": nobody looked it up. Its new folder is picked up by a fresh audit.
        return {"path": row["FullPath"], "artist_folder": row["AlbumArtistFolder"],
                "album_folder": row["AlbumFolder"], "tag_artist": "", "tag_title": "", "tag_year": None,
                "tracks": 0, "status": "moved", "best": None, "alts": [], "version": result_version(),
                "why": ["folder no longer exists (moved or renamed, e.g. by the tagger after tagging); "
                        "run audit_untagged.py again to pick up its new folder"]}
    # Ignore/Skip rules, as early as the files' own tags and names allow: no
    # lookups, fingerprints or OCR for what is excluded anyway.
    anyway = getattr(args, "process_anyway", False)
    # (the engine hands its profile's rules over; the standalone tool reads them here)
    rules = getattr(args, "rules", None)
    rules = exclusions.load_rules() if rules is None else rules
    dec = exclusions.gate(base, "match", rules, process_anyway=anyway)
    if dec.all_excluded:
        whole = dec.summary()
        return {"path": row["FullPath"], "artist_folder": row["AlbumArtistFolder"],
                "album_folder": row["AlbumFolder"], "tag_artist": "", "tag_title": "", "tag_year": None,
                "tracks": len(dec.excluded), "status": "ignored" if whole.action == "ignore" else "skipped",
                "best": None, "alts": [], "why": [whole.reason()], "excluded_by": whole.rule.id,
                "rules_hash": exclusions.rules_hash(rules), "version": result_version(), "checked": round(time.time())}
    # a mixed folder is matched one album at a time: the engine names the other files
    others = {str(x) for x in getattr(args, "exclude_files", ()) or ()}
    album = read_album(base, row["AlbumArtistFolder"], row["AlbumFolder"],
                       exclude={str(x) for x in dec.excluded} | others, blind=getattr(args, "blind", False))
    # FLD-2: looked up under the folder name's "Artist - Album" reading when process asks for it
    # (row "FolderReading"); either way process is told a second reading exists
    reading = album.get("folder_reading")
    if reading and row.get("FolderReading"):
        album = with_reading(album, reading)
    out = {"path": row["FullPath"], "artist_folder": row["AlbumArtistFolder"],
           "album_folder": row["AlbumFolder"], "tag_artist": album["artist"],
           "tag_title": album["title"], "tag_year": album["year"],
           "tracks": len(album["tracks"]), "_other_reading": bool(reading)}
    if reading and row.get("FolderReading"):
        out["folder_reading"] = reading
        out["reading_notes"] = [f"artist and album read from the folder name '{reading['folder']}' (FLD-2)"]
    if dec.excluded:                                     # a mixed folder: the rest is still matched
        out["excluded_files"] = [[p.name, e.label, e.rule.name] for p, e in dec.excluded.items()]
    if not album["tracks"]:
        out.update(status="nomatch", why=["no audio files"], best=None, alts=[])
        return out
    if album.get("dropped_formats"):
        out["dropped_formats"] = album["dropped_formats"]
    if album.get("dropped_tracks"):
        out["dropped_tracks"] = album["dropped_tracks"]

    images, img_key = [], ""
    scans_ahead = None
    db = getattr(http, "db", None)
    scan_log = album["scan_log"] = new_scan_log()     # what each scan gave (ocr_order.record)
    # --ocr / the profile's "ocr": on, off, or auto (only folders with scans or a PDF)
    use_ocr = ocr_wanted(getattr(args, "ocr", False), base)
    if use_ocr:
        album["scan_inventory"] = inventory = {}           # SCN-1: what the cap left out
        with stagetimes.stage("ocr"):                   # (finding and ordering the scans)
            images, img_key = list_images(base, getattr(args, "max_images", 15), inventory)
        if images:
            found = decoded_barcodes(db, images, scan_log)
            album["ocr_barcodes"] = found               # decoded off the scans, whatever the tags say
            if found and not album["barcodes"]:
                album["barcodes"] = found
                out["barcodes_from_ocr"] = ";".join(sorted(found))
            if CONCURRENT_SCANS:
                # read while the databases are searched; what each_scan reads below is taken
                # from here (the scans _process would read, in the order it needs them)
                scans_ahead = _ScanReads.start(db, images, not album["barcodes"])
                if scans_ahead is not None:
                    started.append(scans_ahead)
        elif not getattr(args, "blind", False) and ocr_mode(getattr(args, "ocr", False)) == "on":
            # No scans: the front cover embedded in the files is read instead, for a
            # catalogue number or label (a clue and codes to search). Only with OCR on
            # (auto runs for a folder with only a PDF, whose cover came from anywhere), and
            # never when blind: a tagged album's embedded cover came with the release it was
            # tagged as.
            cover_bytes, cover_key = embedded_cover(album)
            if cover_bytes:
                # cached per language set, as the scans: a new language pack reads it again
                kind = page_kind("cover")
                with stagetimes.stage("ocr"):
                    cover = _cached(db, kind, cover_key, lambda: ocr_cover(cover_bytes))
                album["cover_text"] = cover.get("text") or ""
                found = set(cover.get("barcodes") or ())
                if found and not album["barcodes"]:
                    album["barcodes"] = found          # decoded whole: read, as from a scan
                    out["barcodes_from_ocr"] = ";".join(sorted(found))
                if album["cover_text"].strip():
                    out["cover_read"] = True

    source_notes = []
    if album.get("disc_only_codes"):
        # DSC-8: told, never silently dropped
        source_notes.append("tagged on some discs of this set only, so that disc's own album's and not the "
                            f"set's: {', '.join(album['disc_only_codes'][:3]).upper()} (DSC-8)")
    # A clue host's failure (CTDB): a note in `why`, never what turns a no match into an
    # error (engine.CLUE_HOSTS); a MusicBrainz disc ID failure counts as MusicBrainz's.
    clue_notes = []
    provider_errors = getattr(args, "provider_errors", None)
    if album.get("tocs"):
        try:
            album["toc_releases"] = toc_releases(http, album)
        except Exception as exc:          # a clue: its failure never costs the album its match
            album["toc_releases"] = set()
            album.setdefault("clue_failures", {})["disc lookup"] = (f"{type(exc).__name__}: {exc}", "outage")
    if album.get("tag_urls") or album.get("isrcs") or album.get("store_tracks"):
        try:
            link_releases(http, album)
        except Exception as exc:          # (link_releases catches the lookups' own failures)
            # (the tags' own release links are candidates, tag_release_mb: never proof)
            album.setdefault("link_releases", set())
            album["isrc_releases"] = set()
            album.setdefault("clue_failures", {})["musicbrainz link lookup"] = (
                f"{type(exc).__name__}: {exc}", "outage")
    use_mb = getattr(args, "use_mb", True)
    use_discogs = getattr(args, "use_discogs", True) and dm is not None
    # Discogs searched on a worker while MusicBrainz is (its result used below, where the
    # search ran before: the notes and errors in the same order)
    dg_ahead = _DiscogsAhead.start(http, album, cfg, dm) if (CONCURRENT_SOURCES and use_mb and use_discogs) else None
    if dg_ahead is not None:
        started.append(dg_ahead)
    if use_mb:
        try:
            mb_res = run_source("mb", lambda: mb_search(http, album, cfg), album, cfg)
        except ProviderUnavailable as exc:             # Discogs may still identify the album
            if not use_discogs:
                raise
            mb_res = None
            source_notes.append(f"MusicBrainz lookup failed ({exc}); result is Discogs-only")
            if provider_errors is not None:
                provider_errors["musicbrainz"] = exc.kind
        # the disc ID lookup failed (a 503 burst): asked once more now; when it answers, the
        # MusicBrainz candidates are scored again with it (what was fetched is cached)
        if mb_res is not None and retry_disc_ids(http, album):
            if album["toc_releases"]:
                out["toc_releases"] = len(album["toc_releases"])
            try:
                mb_res = run_source("mb", lambda: mb_search(http, album, cfg), album, cfg)
            except ProviderUnavailable as exc:
                if not use_discogs:
                    raise
                mb_res = None
                source_notes.append(f"MusicBrainz lookup failed ({exc}); result is Discogs-only")
                if provider_errors is not None:
                    provider_errors["musicbrainz"] = exc.kind
        mb_res = discid_less_tie(http, album, mb_res, cfg)     # TOC-3 / TIE-1
    else:
        mb_res = None
    # each failed disc or link lookup: a note (a MusicBrainz one is a source note, the
    # album retried; CTDB's a clue note), ahead of the searches' own notes
    mb_clue_notes = []
    for what, note in zip(album.get("clue_failures") or {}, clue_failure_notes(album, provider_errors)):
        (mb_clue_notes if what in MB_CLUES else clue_notes).append(note)
    source_notes[:0] = mb_clue_notes
    dg_res = None
    # Discogs is asked too, also when MusicBrainz is sure: your pressing may be listed
    # only there (Kreator Endorama, Art Music AMG 099), and its catalogue number then
    # outranks a MusicBrainz release that contradicts the folder name.
    if use_discogs:
        # TOC-2: the Discogs releases a MusicBrainz release carrying your exact disc ID links
        # are that disc's own (scored with it, fetched when the search did not find them; marked
        # once the search is done: its worker reads album["toc_discogs"])
        finder = dg_ahead.result if dg_ahead is not None else lambda: discogs_search(http, album, cfg, dm)
        try:
            dg_res = run_source("discogs", lambda: with_discogs_ids(
                http, dm, finder(), disc_id_discogs(album, mb_res)), album, cfg)
        except AuthError:
            raise
        except Exception as exc:     # keep what MusicBrainz found
            source_notes.append(f"Discogs lookup failed ({type(exc).__name__}: {exc}); "
                                "result is MusicBrainz-only")
            if provider_errors is not None:
                provider_errors["discogs"] = getattr(exc, "kind", "outage")
    final = _combine(mb_res, dg_res, album=album)

    ocr_txt = ""
    # Every document in the folder (notes, logs, PDF booklets, Word/HTML pages) is read
    # with the scans: the codes in it are searched and compared like printed ones.
    docs_txt = documents_text(base, ocr=use_ocr, db=db)
    if docs_txt.strip():
        out["documents_read"] = len(album_documents(base))
    # The scans are read for EVERY album that has them, also when a database is already
    # sure: the back and credits (a catalogue number, "Made in", the label's address)
    # tell which pressing your copy is, which a title match cannot.
    cover_txt = album.get("cover_text") or ""
    if (use_ocr and images) or docs_txt.strip() or cover_txt.strip():
        scans = images if use_ocr else []
        # A barcode decoded off the scans that already found a release the matcher is sure
        # of (and that carries it): the page text of the first three scans is enough, the
        # rest are not read. Otherwise every scan is, as always.
        page_scans = scans[:3] if _barcode_settles(final, album) else scans
        if len(page_scans) < len(scans):
            out["scans_read"] = f"{len(page_scans)} of {len(scans)} (the decoded barcode found the release)"
        # cached per scan and language set: installing a language pack reads the scans again
        kind = page_kind("text")
        text = _joined(each_scan(db, kind, page_scans, lambda p: ocr_text([p]), scan_log, ahead=scans_ahead))
        # TAG-1: every image of the folder read as an image now (none left out, none failing): only
        # then is a clue an earlier reading found and this one does not disproved, not missing
        # (SCN-1: none left out by the scan cap or unreadable either - "quick" reads 8 of a folder's)
        inv = album.get("scan_inventory") or {}
        album["scans_complete"] = bool(use_ocr and images and len(page_scans) == len(images)
                                       and not (scan_log or {}).get("unread")
                                       and not inv.get("left_out") and not inv.get("unreadable"))
        if use_ocr and inv:
            # SCN-1: found, copies, unique and read told apart: completeness is of the unique ones
            unread = {str(x) for x in (scan_log or {}).get("unread") or ()}
            inv["read"] = sum(1 for p in page_scans if str(p) not in unread)
        # a file's name (a document's heading, a screenshot's title bar) is not print on the
        # copy: "SUNN200" in an RX window's title is no "catalogue number (OCR)" (R12)
        # which barcodes were only typed (notes, .nfo, saved pages) and which printed on the
        # copy (scans, booklets, a cue's CATALOG): score_candidate weighs them apart (Q3)
        typed_docs, printed_docs = split_documents(docs_txt, album.get("foreign_cues"))
        album["typed_text"] = typed_docs
        album["printed_text"] = printed_docs + "\n" + text
        text = drop_file_name_lines(docs_txt + "\n" + text, base).strip()
        # spreads are read sideways too
        spines = _joined(each_scan(db, page_kind("spines"),
                                   page_scans, lambda p: ocr_spines([p]), scan_log, ahead=scans_ahead))
        if spines.strip():
            text = text + "\n" + spines
            album["printed_text"] += "\n" + spines
        if not album["barcodes"] and scans:
            # the digit band read alone, the first digit completed (15 scans, 2 minutes)
            digits = _joined(each_scan(db, "barcode-digits", scans[:15], lambda p: ocr_barcode_digits([p]),
                                       scan_log, budget_s=120.0, ahead=scans_ahead))
            if digits.strip():
                text = text + "\n" + digits
                album["printed_text"] += "\n" + digits
        # every disc read, also when the barcode settled it: a matrix that differs is told only here
        rings = _joined(each_scan(db, "disc-rings-4", scans[:40], lambda p: ocr_disc_rings([p]), scan_log,
                                  budget_s=60.0, ahead=scans_ahead))
        if scans_ahead is not None:
            scans_ahead.close()                        # what was read ahead and not needed: dropped
        if rings.strip():
            text = text + "\n" + rings
            album["printed_text"] += "\n" + rings
            album["ring_text"] = rings                 # matrix codes: a conflict is told only here
        if text.strip() or cover_txt.strip():
            # Barcodes and catalogue numbers printed on the scans are SEARCHED, not only
            # compared: the release they identify may not be among what the title found.
            # The embedded cover's codes are searched too, but its text is not scored as
            # scans (it may show another pressing's cover): only cover_clue weighs it.
            codes = mc.codes_from_ocr_text((text + "\n" + cover_txt).strip())
            known_b = {mc.barcode_key(b) for b in album["barcodes"]}
            known_c = {mc.norm_code(c) for c in album.get("catno_search", [])}
            new_b = [b for b in codes["barcodes"] if mc.barcode_key(b) not in known_b]
            # a misreading ("ZB 44") is not searched; the documents' numbers are, as typed
            new_c = [c for c in scan_catnos(codes["catnos"], docs_txt) if mc.norm_code(c) not in known_c]
            album["scan_catnos_searched"] = list(new_c)        # (CAT-6 asks for the rest)
            extra = {"mb": [], "discogs": []}
            # a label the documents name ("Label: X") is searched with the catalogue numbers
            labels = album.get("search_labels") or []
            # new: not among the two labels the first search paired (label_catnos); the notes
            # in subfolders name labels too, after the tags' own
            new_l = [x for x in labels_from_text(text) if x not in labels[:2]]
            labels = [x for x in labels if x not in new_l]
            if new_l and not new_c and not album.get("catno_search"):
                new_l = []                               # nothing to search the label with
            if new_b or new_c or new_l:
                if new_b or new_c:
                    out["codes_from_ocr"] = ";".join(new_b + new_c)
                # Only new work: the new codes, and the labels paired with them. A label only
                # the documents name goes FIRST (label_catnos keeps two labels), and with no new
                # number it is searched alone with the album's numbers; the album's ASINs and
                # numbers alone were searched already.
                # each number with the artist first; the label with it and the number alone
                # only when that finds nothing (narrow_codes_first)
                probe = dict(album, barcodes=set(new_b), catno_search=new_c, asins=[],
                             search_labels=(new_l + labels) if new_c else new_l, narrow_codes_first=True)
                if not new_c:
                    probe["label_catnos"] = album.get("catno_search", [])
                try:
                    extra["mb"] = mb_search(http, probe, cfg) if use_mb else []
                except ProviderUnavailable as exc:      # as for the title search: retried later
                    if not use_discogs:
                        raise
                    source_notes.append(f"MusicBrainz lookup of codes read from scans failed ({exc})")
                    if provider_errors is not None:
                        provider_errors["musicbrainz"] = exc.kind
                try:
                    extra["discogs"] = discogs_search(http, probe, cfg, dm) if use_discogs else []
                except AuthError:
                    raise
                except Exception as exc:
                    source_notes.append(f"Discogs lookup of codes read from scans failed ({exc})")
                # a barcode the ripper's notes typed is searched, never your copy's own (R3): it
                # may be copied from another edition's page; decoded off the scans, it is
                # (a saved web page or .nfo typing it is no more your copy's than the notes)
                sure = [b for b in mc.barcodes_read_whole(text, new_b)
                        if not mc.typed_only_barcode(album, b)]
                if not album["barcodes"] and sure:
                    album["barcodes"] = set(sure)        # as for barcodes decoded from the scans

            seen_ids = _cand_ids(mb_res, dg_res)
            mb_res = _scored_again(mb_res, extra["mb"], "mb", album, cfg, text)
            dg_res = _scored_again(dg_res, extra["discogs"], "discogs", album, cfg, text)
            _note_found(album, seen_ids, (mb_res, dg_res), "scan_search")
            final = _combine(mb_res, dg_res, album=album)
            ocr_txt = text

    # Still unsure with a barcode (tags, scans, documents): the album the shops sell under
    # it, searched by the shop's own title and artist. The shop agreeing is a clue, never
    # barcode proof for a release that does not list the barcode itself.
    # The Discogs releases the best MusicBrainz candidates link to, not found by the Discogs
    # search: leads, fetched and scored like the others (the files' own IDs are, TAG-2) - a
    # pressing Discogs's search does not return may be the one your scans prove (Popol Vuh - In
    # Den Gärten Pharaos: Pilz's first edition, 525272, its matrix on the label scan). A few only
    # (the requests are shared with every other album); a failed lookup is no evidence.
    # (only while unsure, or while your files name a release other than the pick: a sure pick
    # that is your files' own release needs no more leads)
    if use_discogs and dm is not None and mb_res and mb_res.get("scored") and \
            (final.get("status") != "auto" or _files_name_another(album, final)):
        dg_res, final = mb_linked_step(http, dm, album, cfg, mb_res, dg_res, final, ocr_txt, source_notes)
    shops_asked = set()
    seen_ids = _cand_ids(mb_res, dg_res)
    mb_res, dg_res, final = shop_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt, args, use_mb,
                                      use_discogs, out, source_notes, shops_asked)
    _note_found(album, seen_ids, (mb_res, dg_res), "barcode_lookup")
    # a barcode on the scans that no release anywhere carries: a shop's sticker, perhaps
    # (match_core._shop_sticker); each candidate is scored again with it known
    if (final["status"] != "auto" and not album.get("unlisted_barcodes")
            and not album.get("investigation_search_failed")                  # (BAR-4)
            and both_databases_answered(use_mb, use_discogs, provider_errors)):
        unlisted = unlisted_scan_barcodes(http, album, (mb_res, dg_res), args)
        if unlisted:
            album["unlisted_barcodes"] = unlisted
            mb_res, dg_res = (_rescored_all(r, album, cfg, ocr_txt) for r in (mb_res, dg_res))
            final = _combine(mb_res, dg_res, album=album)

    # Still unsure with a table of contents: what gnudb (freedb) holds for the disc. Its
    # title and artist are searched; never proof (typed in by anyone, for any pressing).
    mb_res, dg_res, final = gnudb_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt, args, use_mb,
                                       use_discogs, out, source_notes)

    # Still unsure with a rip log naming another album ("Jesu / Conqueror (Japanese Bonus
    # Disc)"): that album searched too, so one disc of a set can be matched as that disc
    mb_res, dg_res, final = log_title_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt, use_mb,
                                           use_discogs, out, source_notes, provider_errors)

    # CAT-6: a catalogue number a found Discogs release lists and your scans print, not searched
    # yet: searched with the artist, so the other pressings sharing it are compared too
    mb_res, dg_res, final = printed_catno_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt,
                                               use_discogs, source_notes)

    # Still unsure: fingerprint a few tracks (AcoustID) and add the releases that
    # hold those recordings; they also prove the album when its title differs.
    # (profile "acoustid": unsure - this; always - sure albums are checked below; off - never)
    fp_mode = acoustid_mode(getattr(args, "acoustid", "unsure"))
    if final["status"] != "auto" and fp_mode != "off" and use_mb and fingerprint_ready():
        try:
            rels = acoustid_releases(http, album, db)
        except Exception as exc:
            rels = set()
            source_notes.append(f"fingerprint lookup failed ({exc})")
        if rels:
            # (FBK-5: proof only for the releases holding every matched track; the others are fetched
            # as candidates to compare, nothing more)
            album["fp_releases"] = set(album.get("fp_proof") or ())
            out["fingerprint_releases"] = len(rels)
            have = {s["cand"]["id"] for s in (mb_res or {}).get("scored", [])}
            new = []
            for rid in sorted(rels - have)[:6]:
                try:
                    det = http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                        f"?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb")
                except ProviderUnavailable as exc:
                    # (OUT-1: a candidate MusicBrainz cannot give now is not compared; the album is
                    # still decided on what both databases gave - never abandoned)
                    source_notes.append(f"MusicBrainz lookup failed ({exc}); a release it holds was not compared")
                    break
                if det:
                    new.append(mb_candidate(det))
            if (mb_res or {}).get("scored") or new:
                seen_ids = _cand_ids(mb_res, dg_res)
                mb_res = _scored_again(mb_res, new, "mb", album, cfg, ocr_txt)
                _note_found(album, seen_ids, (mb_res, dg_res), "fingerprint")
                final = _combine(mb_res, dg_res, album=album)
    # Still unsure: the album on Deezer, through its ISRCs, to the MusicBrainz release
    if final["status"] != "auto" and use_mb and not album.get("isrcs"):
        try:
            rels = deezer_isrc_releases(http, album)
        except Exception:
            rels = set()
        if rels:
            album["isrc_releases"] = rels
            out["isrc_releases"] = len(rels)
            have = {s["cand"]["id"] for s in (mb_res or {}).get("scored", [])}
            new = []
            for rid in sorted(rels - have)[:6]:
                try:
                    det = http.get_json(f"https://musicbrainz.org/ws/2/release/{rid}"
                                        f"?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb")
                except ProviderUnavailable as exc:
                    # (OUT-1: a candidate MusicBrainz cannot give now is not compared; the album is
                    # still decided on what both databases gave - never abandoned)
                    source_notes.append(f"MusicBrainz lookup failed ({exc}); a release it holds was not compared")
                    break
                if det:
                    new.append(mb_candidate(det))
            if (mb_res or {}).get("scored") or new:
                mb_res = _scored_again(mb_res, new, "mb", album, cfg, ocr_txt)
                final = _combine(mb_res, dg_res, album=album)
    if final["status"] != "auto" and album.get("deezer_upc") and not album.get("barcodes"):
        # QRY-7: the shop's UPC of the album whose lengths are your files', searched as a barcode
        # on MusicBrainz and Discogs: their releases under it are compared as any candidate (the
        # code is the shop's, never your copy's: no barcode evidence)
        upc = album["deezer_upc"]
        try:
            new_mb = []
            if use_mb:
                have = {s["cand"]["id"] for s in (mb_res or {}).get("scored", [])}
                for form in mc.barcode_variants(upc):
                    data = http.get_json(f"https://musicbrainz.org/ws/2/release/?query={q('barcode:' + form)}"
                                         "&fmt=json&limit=15", "mb") or {}
                    for r in data.get("releases") or []:
                        if len(new_mb) >= 6:
                            break
                        if r["id"] not in have:
                            have.add(r["id"])
                            det = http.get_json(f"https://musicbrainz.org/ws/2/release/{r['id']}"
                                                f"?inc=recordings+artist-credits+labels+url-rels&fmt=json", "mb")
                            if det:
                                new_mb.append(mb_candidate(det))
            new_dg = []
            if use_discogs and dm is not None:
                have = {str(s["cand"]["id"]) for s in (dg_res or {}).get("scored", [])}
                data = http.get_json(f"https://api.discogs.com/database/search?type=release&per_page=15"
                                     f"&barcode={q(upc)}", "discogs") or {}
                for r in (data.get("results") or [])[:5]:
                    if str(r["id"]) not in have:
                        det = http.get_json(f"https://api.discogs.com/releases/{r['id']}", "discogs")
                        if det:
                            new_dg.append(discogs_candidate(det, dm))
            if new_mb or new_dg:
                seen_ids = _cand_ids(mb_res, dg_res)
                if new_mb:
                    mb_res = _scored_again(mb_res, new_mb, "mb", album, cfg, ocr_txt)
                if new_dg:
                    dg_res = _scored_again(dg_res, new_dg, "discogs", album, cfg, ocr_txt)
                _note_found(album, seen_ids, (mb_res, dg_res), "Deezer's barcode for the album")
                final = _combine(mb_res, dg_res, album=album)
        except AuthError:
            raise
        except Exception as exc:
            source_notes.append(f"searching Deezer's barcode {upc} failed ({exc})")
    if album.get("discids"):
        out["discids"] = album["discids"]

    # Still unsure, or the scans show a barcode the pick does not carry: investigate.
    # Every scan (not only the first few), every zone at full resolution and every
    # orientation; every code found is searched on MusicBrainz and Discogs (other spellings
    # too) and, with a web search engine set up, the strongest three on the web.
    # An album with scans goes to a person only after all of that has failed.
    if use_ocr and getattr(args, "investigate", True) and _needs_investigation(final, album, ocr_txt, base):
        seen_ids = _cand_ids(mb_res, dg_res)
        try:
            mb_res, dg_res, final, ocr_txt = investigate(
                http, base, album, cfg, dm, mb_res, dg_res, final, ocr_txt, out, source_notes,
                use_mb, use_discogs, db)
        except AuthError:
            raise
        except Exception as exc:
            album["investigation_search_failed"] = True               # (BAR-4)
            source_notes.append(f"investigation of the scans failed ({type(exc).__name__}: {exc})")
        _note_found(album, seen_ids, (mb_res, dg_res), "scan_search")
        # a barcode only the deep reading found is asked of the shops too
        seen_ids = _cand_ids(mb_res, dg_res)
        mb_res, dg_res, final = shop_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt, args, use_mb,
                                          use_discogs, out, source_notes, shops_asked)
        _note_found(album, seen_ids, (mb_res, dg_res), "barcode_lookup")
        # BAR-4: ... and, on no release anywhere, weighed as the first reading's are (a sticker,
        # or OCR's misreading of a printed number - The Alan Parsons Project - Complete Albums
        # Collection: "88007200550 5" for disc 5's "88697890552-5" - beside the release's own
        # printed number: _shop_sticker)
        # (one a shop sold, by the shop step's notes, is not asked again)
        shop_told = " ".join(out.get("shop_notes") or ())
        # (... and only when both databases answered the investigation's searches too: a barcode
        # whose search failed was never looked up, and is never "on no release")
        if (final["status"] != "auto" and not album.get("unlisted_barcodes")
                and not album.get("investigation_search_failed")
                and any(mc.barcode_key(b) not in shop_told for b in album.get("barcodes") or ())
                and both_databases_answered(use_mb, use_discogs, provider_errors)):
            unlisted = unlisted_scan_barcodes(http, album, (mb_res, dg_res), args)
            if unlisted:
                album["unlisted_barcodes"] = unlisted
                mb_res, dg_res = (_rescored_all(r, album, cfg, ocr_txt) for r in (mb_res, dg_res))
                final = _combine(mb_res, dg_res, album=album)

    # WEB-2: the album's own name on the web, the last search (an engine set up only). Only a
    # database that answered this album is asked for what the web linked; a database that
    # fails now is noted, never makes the album an outage (the step is optional)
    down = getattr(args, "provider_errors", None) or {}
    ask_mb = use_mb and mb_res is not None and not down.get("musicbrainz")
    ask_dg = use_discogs and dg_res is not None and not down.get("discogs")
    if ask_mb or ask_dg:
        try:
            mb_res, dg_res, final = title_web_step(http, album, cfg, dm, mb_res, dg_res, final, ocr_txt,
                                                   ask_mb, ask_dg, out, source_notes)
        except AuthError:
            raise
        except Exception as exc:
            source_notes.append(f"web search of the album's name failed ({type(exc).__name__}: {exc})")

    # Last resort: the country preference, between pressings nothing else told apart
    if final["status"] != "auto" and full_cfg.get("preferred_countries"):
        again = []
        for res in (mb_res, dg_res):
            if res and res.get("scored"):
                res = dict(mc.classify(res["scored"], full_cfg), scored=res["scored"], source=res.get("source"))
            again.append(res)
        mb_res, dg_res = again
        final = _combine(mb_res, dg_res, album=album)
    # Both databases sure of different pressings, and nothing about your copy tells them
    # apart: your country order decides between them as it does within one database, then
    # Picard's preferred release types and formats (only for one album, and a guess).
    if full_cfg.get("preferred_countries"):
        final = _combine(mb_res, dg_res, full_cfg.get("preferred_countries"), mc.release_preferences(full_cfg), album=album)

    # The rules again, with what identification found (a release titled "[no vox]")
    if final.get("best") and not anyway:
        c = final["best"]["cand"]
        release = release_fields(c)
        kept = [Path(t["path"]) for t in album["tracks"] if t.get("path")]
        dec2 = exclusions.gate(kept, "match", rules, release=release) if kept else None
        if dec2 is not None and dec2.all_excluded:
            whole = dec2.summary()
            out.update(status="ignored" if whole.action == "ignore" else "skipped", why=[whole.reason()],
                       best=summarize(final), alts=[], excluded_by=whole.rule.id,
                       rules_hash=exclusions.rules_hash(rules), version=result_version(), checked=round(time.time()))
            return out

    final = _sure_if_no_album_only(final, album, cfg)
    # R9: an unofficial pick your copy proves (its own number printed, the disc ID, a link) is
    # yours - decided against both databases' candidates, an official one keeps winning
    final = mc.unofficial_settled(final, (mb_res, dg_res), album, cfg, ocr_txt)
    ai = getattr(args, "ai", None)
    if ai is not None and final["status"] != "auto":
        # AI-1 (optional AI, a profile's own choice): clues for an album still unsure, which a
        # database release must carry; never a sure pick on its own (ai_assist.clue_step)
        import ai_assist
        mb_res, dg_res, final = ai_assist.clue_step(
            http, album, cfg, dm, mb_res, dg_res, final, ocr_txt, docs_txt, images if use_ocr else [],
            use_mb, use_discogs, out, ai, provider_errors)
        tie = out.pop("_ai_tie_scored", None)
        if tie is not None and not _ai_tie_keeps(final, dict(final, best=tie, runner_up=final.get("best")), album,
                                                 cfg, rules, anyway, mb_res, dg_res, ocr_txt):
            # (AI-1: a release the rules after the databases would treat otherwise - an excluded one,
            # album known, the version your copy names, R9 - is not even suggested)
            out.pop("ai_tie_pick", None)
            out["ai_notes"] = list(out.get("ai_notes") or []) + [
                "AI-1: the release AI's clue points to among the tied ones is not suggested (the rules "
                "decide it otherwise)"]
    status = final["status"]
    why = list(final["why"]) + source_notes + clue_notes
    if (status == "auto" and not album.get("unlisted_barcodes")
            and not album.get("investigation_search_failed")                  # (BAR-4)
            and scans_barcode_why(final, album, ocr_txt, (mb_res, dg_res))
            and both_databases_answered(use_mb, use_discogs, provider_errors)):
        # BAR-4: a barcode on the scans no candidate carries is searched (databases, shops)
        # before it is ignored as a sticker or kept as another pressing's
        album["unlisted_barcodes"] = unlisted_scan_barcodes(http, album, (mb_res, dg_res), args)
    disagrees = _copy_disagrees(final, album, ocr_txt, (mb_res, dg_res)) if status == "auto" else []
    if disagrees:
        status = "review"
        why += disagrees
    if album.get("foreign_logs"):
        out["foreign_logs"] = album["foreign_logs"]
    if album.get("media_hint_from") not in (None, "", "folder name"):
        out["media_hint"] = f"{album['media_hint']} ({album['media_hint_from']})"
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
    if row.get("Status") == "partial" and status == "auto":
        status = "review"
        why.append("album is partially tagged already")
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
                              "title_sim": s.get("title_sim"),
                              # ORG-2: it carries your copy's code (catalogue number, barcode), nothing against it
                              "carries": mc.carries_copy_code(s) and not (s.get("clues_against") or s.get("conflict")),
                              # PRF-5 (the plugin's album_pick): your copy proves it / something of it is against it
                              "proven": bool(mc.copy_proves(s)),
                              "against": bool(s.get("clues_against") or s.get("conflict"))}
                             for s in sorted((dg_res or {}).get("scored") or [], key=lambda s: -s["confidence"])]
    # MBW-1: the MusicBrainz releases scored, the same way (engine._album_mb_pick: an unproven album
    # Discogs found takes the album's MusicBrainz tags - release group, artists, recordings - from them)
    out["mb_scored"] = [{"id": str(s["cand"]["id"]), "confidence": s.get("confidence"),
                         "tracks_ok": bool(s.get("tracks_ok")), "artist_sim": s.get("artist_sim"),
                         "title_sim": s.get("title_sim"), "n_tracks": len(s["cand"].get("tracks") or ())}
                        for s in sorted((mb_res or {}).get("scored") or [], key=lambda s: -s["confidence"])]
    out.update(status=status, why=why, best=summarize(final), alts=alts, pool=pool, choices=release_choices((mb_res, dg_res)),
               sure_picks=sure_picks, release_ids=release_ids_view(final, (mb_res, dg_res), album),
               # TAG-1: TagMender's own earlier pick whose deciding clue your copy no longer shows
               own_disproved=next((str(s["own_disproved"]) for res in (mb_res, dg_res)
                                   for s in (res or {}).get("scored") or () if s.get("own_disproved")), ""),
               margin=final.get("margin"), version=result_version(), checked=round(time.time()))
    # VIN-10 / ED-5: what the copy itself is made from, by its own evidence (a vinyl rip: named so
    # and never "[HD]", its pressing proven or not)
    out["copy_media"] = "vinyl" if mc.record_copy(album) == "vinyl" else ""      # (never a CD rip of a "CD + LP" set)
    note_barcode_sources(out, album)
    note_gnudb(out, album, final)
    # (reporting only: what the scans showed about the pick, and how it was found)
    if final.get("best"):
        report = scans_report(final["best"], album, ocr_txt, (mb_res, dg_res),
                              bool(use_ocr and (images or _has_pdf(base))))
        if report:
            out["scans"] = report
            cov = scan_coverage(album, out) if use_ocr else None
            if cov:
                report["coverage"] = cov
        out["via"] = found_via(final["best"], album)
    # (FLD-2: a sure pick on the folder name's capped reading is unconfirmed: nothing learnt or
    # checked on it)
    unconfirmed = bool(row.get("ReadingCapped") and row.get("FolderReading"))
    if status == "auto" and getattr(args, "learn_scan_order", True) and not unconfirmed:
        learn_scan_order(scan_log, final)
    mb_pick = (out.get("best") or {}).get("mb_id")
    if status == "auto" and fp_mode == "always" and fingerprint_ready() and not unconfirmed:
        # acoustid: always - a sure album is fingerprinted too; a disagreement is noted for
        # whoever reviews it, and the pick stands (the fingerprint is one more clue).
        # "acoustid_checked" marks it done (or nothing to compare: a pick without
        # MusicBrainz), so a later --acoustid always run does not redo it; a failed check
        # is left unmarked and tried again.
        note, checked = "", True
        if use_mb and mb_pick:
            try:
                note = acoustid_disagreement(http, album, mb_pick, db)
            except Exception as exc:
                note, checked = f"AcoustID check failed ({exc}); carried on without it", False
        if note:
            out["acoustid_notes"] = [note]
        out["acoustid_checked"] = checked
    if status != "auto":
        ao = mc.album_only(final, cfg, tie_source(album, final))
        if ao:
            named = mc.edition_named_another(final, album, cfg)       # EDN-2
            if named:
                ao["edition"], ao["pick_year"] = named["edition"], named["pick_year"]
        else:
            # EDN-2: one pressing, another label's
            ao = mc.edition_named_another(final, album, cfg, tie_source(album, final))
        if not ao:
            # R9: an unofficial release nothing of your copy proves: the album, not the pressing
            ao = mc.unofficial_album_only(final, cfg, tie_source(album, final), (mb_res, dg_res))
        if ao:
            out["album_only"] = ao              # the album is certain, its pressing is not
            twin = album_only_twin(final, mb_res, ao, album, cfg)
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
            mc.edition_named_another(final, album, cfg, tie_source(album, final))
        if not ao and final.get("best") and lost_hold:
            # OUT-1 (decided 2026-12-04 by the user): the album is as sure as an automatic pick;
            # only the pressing MusicBrainz's disc ID might have named is unchecked - the album's
            # tags, no pressing's, with a note; looked up again soon (watcher: an outage's album)
            ao = mc.unproven_album_only(final, list(final.get("scored") or [final["best"]]), cfg,
                                        tie_source(album, final))
            if ao:
                out["why"] = [lost_hold + ": the album's tags only, looked up again later (OUT-1)"] + \
                    list(out.get("why") or [])
                twin = album_only_twin(final, mb_res, ao, album, cfg)
                if twin and out.get("best") and not out["best"].get("mb_id"):
                    out["best"]["mb_id"] = twin["mb_id"]
            else:
                out["status"] = "error"
                out["why"] = list(out.get("why") or []) + [lost_hold + ": tried again later"]
        elif not ao and final.get("best") and not os.environ.get("TAGMENDER_TESTS_UNPROVEN_EXACT"):
            # (TAGMENDER_TESTS_UNPROVEN_EXACT: a test hook only - the test files written before PRF-1
            # whose fixtures carry no evidence of a copy, testing other rules on a pick, set it)
            # PRF-1: a pressing's tags only when your copy proves it (its disc ID, its barcode or
            # catalogue number, its shop's tags); the matcher's confidence alone, a tie-break, a
            # database's link or the format are no proof - the album is tagged as unproven (ORG-1)
            rank, scored_all = pressing_proof(final, mb_res, dg_res)
            out["proof"] = rank
            if rank:
                out["proof_facts"] = mc.pressing_facts(final["best"])     # (REL-2: the notes of a catalogue pick)
            if not rank:
                ao = mc.unproven_album_only(final, scored_all, cfg, tie_source(album, final))
                if ao:
                    out["why"] = ["nothing of your copy proves the pressing (its disc ID, barcode, catalogue "
                                  "number or shop tags): the album's tags only (PRF-1)"] + list(out.get("why") or [])
                    twin = album_only_twin(final, mb_res, ao, album, cfg)
                    if twin and out.get("best") and not out["best"].get("mb_id"):
                        out["best"]["mb_id"] = twin["mb_id"]
                    if catalogue_pick(out, final, ao, scored_all):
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
    if not best or not summary or not (ao or {}).get("code_tie") or best["cand"].get("box_disc"):
        return False
    rank = mc.copy_proves(best)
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
    summary["tie_guess"] = {"by": by, "pick": pick, "others": others}
    summary["pressing_catalogue"] = {"code": code, "pick": pick, "others": others}
    out["status"] = "auto"
    out.pop("album_only", None)
    out["why"] = [f"release by {code} ({pick['ref']}): {by}; written in full, marked catalogue (REL-2)"] + \
        [w for w in out.get("why") or [] if "the album's tags only (PRF-1)" not in str(w)]
    return True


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


def album_only_twin(final, mb_res, ao, album, cfg):
    """ALB-5 (decided 2026-11-20): FINAL is Discogs's pick of an album whose pressings tie (AO, its
    album-only answer) and MusicBrainz's own answer is album-only too - its pick as sure as an
    automatic one, its only doubt pressings of the same album - for the same album: the same title,
    the same number of tracks, the artist agreeing (and, where the databases link them, one
    release group and master). Then {"mb_id": MusicBrainz's pick, "tied": its tied pressings}: the
    album's own fields are MusicBrainz's as well as Discogs's (Agalloch - Ashes Against the Grain,
    a declipped mix: six Discogs pressings and six MusicBrainz ones tie, and none of MusicBrainz's
    album, artist or recording IDs was written). None otherwise."""
    best = (final or {}).get("best") or {}
    mb_best = (mb_res or {}).get("best") or {}
    if (best.get("cand") or {}).get("source") != "discogs" or not mb_best or \
            (mb_best.get("cand") or {}).get("source") != "mb" or (mb_res or {}).get("status") == "auto":
        return None
    mine = mc.album_only(mb_res, cfg, tie_source(album, mb_res))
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


def _album_only_of(final, album, cfg, results):
    """What _process_album's end makes of an unsure FINAL: its album-only answer (album known,
    EDN-2, R9), as a truth value."""
    ao = mc.album_only(final, cfg, tie_source(album, final)) or \
        mc.edition_named_another(final, album, cfg, tie_source(album, final))
    if not ao:
        ao = mc.unofficial_album_only(final, cfg, tie_source(album, final), results)
    return bool(ao)


def _ai_tie_keeps(before, after, album, cfg, rules, anyway, mb_res, dg_res, ocr_txt):
    """AI-1: the tie AI broke (AFTER's pick instead of BEFORE's) leaves every later rule as it
    was: the same status, an exclusion rule does not exclude the new pick, the album-only answer
    is the same, the version your copy names is the same, and R9 settles it no differently."""
    if after.get("status") != before.get("status"):
        return False
    best = after.get("best") or {}
    if not anyway:
        kept = [Path(t["path"]) for t in album["tracks"] if t.get("path")]
        dec = exclusions.gate(kept, "match", rules, release=release_fields(best["cand"])) if kept else None
        if dec is not None and dec.all_excluded:
            return False
    results = (mb_res, dg_res)
    if _album_only_of(after, album, cfg, results) != _album_only_of(before, album, cfg, results):
        return False
    if (best.get("copy_version") or "") != ((before.get("best") or {}).get("copy_version") or ""):
        return False
    return mc.unofficial_settled(after, results, album, cfg, ocr_txt).get("status") == \
        mc.unofficial_settled(before, results, album, cfg, ocr_txt).get("status")


# --- Reporting only: what the scans showed about the pick, and how it was found. Nothing
# here is read by scoring or classification; a score is a heuristic, never proof.

def _cand_ids(*results):
    """"source:id" of every candidate scored in these results."""
    return {f"{s['cand']['source']}:{s['cand']['id']}" for res in results
            for s in (res or {}).get("scored") or ()}


def _note_found(album, before, results, via):
    """The candidates RESULTS hold that BEFORE did not: found by the step VIA ("scan_search",
    "barcode_lookup", "fingerprint"), kept in album["found_via"] (the first step wins)."""
    found = album.setdefault("found_via", {})
    for key in _cand_ids(*results) - set(before):
        found.setdefault(key, via)


def _has_pdf(base):
    return any(p.suffix.lower() == ".pdf" for p in album_documents(base))


# a clue pressing_clues found on the scans -> the kind of thing read
_SCAN_CLUE_KINDS = {"barcode": "barcode", "catalogue number": "catalogue_number", "label": "label",
                    "country": "country", "matrix": "matrix", "sid code": "matrix", "label code": "matrix",
                    "packaging": "format"}
# a clue against that pressing_clues / file_clues took from the scans -> its kind
_SCAN_AGAINST_KINDS = (("scans say made in ", "country"), ("disc ring reads ", "matrix"),
                       ("your scans show a ", "format"))
SCAN_STATES = ("proven", "agrees", "differs", "unread")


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


def _another_album(c, cand) -> bool:
    """BOX-4: C is a release of another album than CAND - both titled, the titles apart (a box's
    disc's own album, "Birds Of Fire", beside "The Complete Columbia Albums Collection")."""
    a, b = str(c.get("title") or ""), str(cand.get("title") or "")
    if not (a and b) or mc.title_sim(a, b) >= 0.85:
        return False
    # (only for a set, CAND of two discs or more, and only an album that is one of its discs - a
    # disc's title, or a track's of it: another-language title of this same album still counts)
    if (cand.get("disc_count") or 1) < 2:
        return False
    parts = [str(t) for t in (cand.get("disc_titles") or {}).values()] + \
        [str(t.get("title") or "") for t in cand.get("tracks") or ()]
    return any(p and mc.title_sim(a, p) >= 0.85 for p in parts)


def _another_artist(c, cand) -> bool:
    """EVI-12: C is credited to another artist than CAND (both credited, the names apart)."""
    a, b = str(c.get("artist") or ""), str(cand.get("artist") or "")
    return bool(a and b) and mc.artist_sim(a, b) < 0.85 and mc.artist_sim(b, a) < 0.85


def _codes_of_this_album(codes, final, results):
    """EVI-12: the codes read off the scans, without those whose search found only other artists'
    records (OCR noise, "SSV19" for Time Travel's Spandangle Selection): the evidence line names
    no code that says nothing of this album."""
    best = ((final or {}).get("best") or {}).get("cand")
    if not best:
        return list(codes)
    scored = [s["cand"] for res in results for s in (res or {}).get("scored") or ()]
    out = []
    for c in codes:
        hits = [x for x in scored if x.get("catnos") and mc.catnos_agree([c], x["catnos"])]
        if hits and all(_another_artist(x, best) for x in hits):
            continue
        out.append(c)
    return out


def scans_report(best, album, ocr_txt, results, had_scans):
    """What the album's scans (and the barcodes decoded off them) showed about BEST, the
    scored pick: {"state", "found", "against"}, or None when the folder has no scans or
    OCR did not run. state: "proven" (a barcode or catalogue number read on the scans is on
    the pick), "agrees" (only weaker clues: label, country, matrix, packaging), "differs"
    (the scans name another pressing), "unread" (nothing usable about the pick was read).
    "printed": True when the barcode or catalogue number on the pick is printed on your copy, not
    only typed in a note (plan._files_on_evidence, the one thing that reads this report)."""
    if not had_scans or not best:
        return None
    cand = best.get("cand") or {}
    clues = best.get("clues") or {}
    found, against = [], []

    def add(lst, kind):
        if kind not in lst:
            lst.append(kind)

    for key, kind in _SCAN_CLUE_KINDS.items():
        if key in clues:
            add(found, kind)
    code = str(best.get("code") or "")
    if code == "barcode (OCR)":
        add(found, "barcode")
    elif code == "catalogue number (OCR)":
        add(found, "catalogue_number")
    have = {mc.barcode_key(b) for b in cand.get("barcodes") or ()} - {""}
    # the barcodes read on the scans: decoded, or printed and read whole (not the notes'
    # typed ones, nor a sticker no release carries)
    printed = mc.codes_from_ocr_text(ocr_txt or "", limit=10)["barcodes"]
    typed = {mc.barcode_key(b) for b in album.get("note_barcodes") or ()}
    printed = [b for b in printed if mc.barcode_key(b) not in typed and not mc.typed_only_barcode(album, b)]
    stickers = {mc.barcode_key(b) for b in album.get("unlisted_barcodes") or ()}
    read = {mc.barcode_key(b) for b in sorted(album.get("ocr_barcodes") or ())
            + mc.barcodes_read_whole(ocr_txt or "", printed)} - {""} - stickers
    if read & have:
        add(found, "barcode")
    elif read and have:                           # (a release that lists no barcode contradicts none)
        add(against, "barcode")
    # a catalogue number read on the scans that another scored pressing carries, not this one
    # (EVI-2: a download's entry that lists no catalogue number is unknown, not another number -
    # the CD's sleeve bundled with a download names the CD: John Mayer - Paradise Valley)
    unlisted_download = not cand.get("catnos") and set(cand.get("formats") or ()) == {"digital"}
    others_number = False
    if "catalogue_number" not in found and ocr_txt:
        mine = [c for c in scan_catnos(mc.codes_from_ocr_text(ocr_txt)["catnos"]) if _distinctive(c)]
        theirs = cand.get("catnos") or ()
        # BOX-4: only another pressing of this album: a number that only another album's releases
        # carry - a box's replica sleeve printing its disc's original LP number (Mahavishnu
        # Orchestra - The Complete Columbia Albums Collection: "KC 31996", Birds Of Fire) - names
        # no other pressing of the box
        # EVI-12: and only a pressing of this artist - OCR noise ("SSV19" off a booklet's text) that
        # a code search matched to another artist's record names no pressing of this album
        others = [s["cand"].get("catnos") or () for res in results for s in (res or {}).get("scored") or ()
                  if s.get("cand") is not cand and str(s["cand"].get("id")) != str(cand.get("id"))
                  and not _another_album(s["cand"], cand)
                  and not _another_artist(s["cand"], cand)]
        others_number = any(not mc.catnos_agree([c], theirs) and any(mc.catnos_agree([c], o) for o in others)
                            for c in mine)
        if others_number and not unlisted_download:
            add(against, "catalogue_number")
    for words in best.get("clues_against") or ():
        for prefix, kind in _SCAN_AGAINST_KINDS:
            if str(words).startswith(prefix):
                add(against, kind)
    numbers = {"barcode", "catalogue_number"}
    if set(found) & numbers and not set(against) & numbers and not (unlisted_download and others_number):
        # (a download's entry with no number of its own, while your scans print another
        # pressing's: not against it, but not proof of it either - "agrees" at most)
        state = "proven"
    elif against:
        state = "differs"
    elif found:
        state = "agrees"
    else:
        state = "unread"
    out = {"state": state, "found": found, "against": against}
    on_copy = mc.codes_from_ocr_text(album.get("printed_text") or "", limit=50)["catnos"]
    if state == "proven" and (read & have or any(mc.catnos_agree([c], cand.get("catnos") or ()) for c in on_copy)):
        out["printed"] = True
    return out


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


def scans_confirmed(log, cand):
    """The scans of LOG whose own reading holds a code CAND carries: a barcode (decoded off
    that scan, or printed on it and read whole), a distinctive catalogue number, a matrix."""
    barcodes = [b for b in cand.get("barcodes") or () if mc.barcode_key(b)]
    keys = {mc.barcode_key(b) for b in barcodes}
    catnos = [c for c in cand.get("catnos") or () if _distinctive(c)]
    matrices = mc.cand_matrices(cand)
    own = {"".join(mc.matrix_tokens(c)) for c in cand.get("catnos") or ()} | keys
    hits = []
    for p in sorted(set(log.get("text") or {}) | set(log.get("barcodes") or {})):
        text = "\n".join(log.get("text", {}).get(p) or ())
        hay = mc.norm_code(text)
        if ({mc.barcode_key(b) for b in log.get("barcodes", {}).get(p) or ()} & keys
                or any(mc.barcode_printed(text, b) for b in barcodes)
                or any(mc.norm_code(c) in hay for c in catnos)
                or any(mc.matrix_read(text, v, own) for _k, v in matrices)):
            hits.append(p)
    return hits


def learn_scan_order(log, final):
    """After a sure identification: count, per role (ocr_order), the scans OCR read this
    time and those whose code the identified release carries. Only role counts are kept."""
    cand = (final.get("best") or {}).get("cand")
    if not log or not log.get("read") or not cand:
        return
    try:
        ocr_order.record(sorted(log["read"]), scans_confirmed(log, cand))
    except OSError:
        pass


COLS = ["Status", "Confidence", "Source", "ID", "URL", "MatchedArtist", "MatchedTitle",
        "MatchedYear", "MatchedCountry", "MatchedLabel", "Margin", "Evidence",
        "WhyNotAuto", "Alternatives", "TagArtist", "TagAlbum", "TagYear", "Tracks",
        "AlbumArtistFolder", "AlbumFolder", "FullPath", "BarcodeFromOCR", "CodesFromOCR", "LinkedDiscogsID",
        "Notes"]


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


def to_row(o):
    b = o.get("best") or {}
    return {"Status": o["status"], "Confidence": b.get("confidence", ""),
            "Source": b.get("source", ""), "ID": b.get("id", ""), "URL": b.get("url", ""),
            "MatchedArtist": b.get("artist", ""), "MatchedTitle": b.get("title", ""),
            "MatchedYear": b.get("year", ""), "MatchedCountry": b.get("country", ""),
            "MatchedLabel": b.get("label", ""), "Margin": o.get("margin", ""),
            "Evidence": " | ".join(b.get("notes", [])), "WhyNotAuto": " | ".join(o.get("why", [])),
            "Alternatives": " || ".join(o.get("alts", [])),
            "TagArtist": o["tag_artist"], "TagAlbum": o["tag_title"], "TagYear": o["tag_year"],
            "Tracks": o["tracks"], "AlbumArtistFolder": o["artist_folder"],
            "AlbumFolder": o["album_folder"], "FullPath": o["path"],
            "BarcodeFromOCR": o.get("barcodes_from_ocr", ""),
            "CodesFromOCR": o.get("codes_from_ocr", ""),
            "LinkedDiscogsID": b.get("discogs_id", ""),
            "Notes": " | ".join(filter(None, [
                barcode_source_note(o),
                " | ".join(o.get("shop_notes") or []),
                " | ".join(o.get("gnudb_notes") or []),
                " | ".join(o.get("acoustid_notes") or []),
                ("duplicate copies ignored: " + ", ".join(o["dropped_formats"]))
                if o.get("dropped_formats") else "",
                (f"{len(o['dropped_tracks'])} duplicate track file(s) ignored, e.g. "
                 + ", ".join(o["dropped_tracks"][:3]))
                if o.get("dropped_tracks") else ""]))}


def export(db, out_dir):
    out_dir = Path(out_dir)
    rows = {"auto": [], "review": [], "nomatch": [], "moved": [], "excluded": []}
    for (blob,) in db.execute("SELECT result FROM results"):
        o = json.loads(blob)
        if o["status"] in ("ignored", "skipped"):
            r = to_row(o)
            r["Status"] = "Ignored" if o["status"] == "ignored" else "Skipped"
            rows["excluded"].append(r)
        elif o["status"] in rows:
            rows[o["status"]].append(to_row(o))
    # Discs MusicBrainz has no disc ID for: one link each to attach it (you check
    # the release on the MusicBrainz page and confirm; nothing is sent from here).
    subs = []
    for (blob,) in db.execute("SELECT result FROM results ORDER BY path"):
        o = json.loads(blob)
        b = o.get("best") or {}
        for did, toc, exact in o.get("discids") or []:
            if exact is not False:          # attached, or the lookup failed (unknown)
                continue
            n = toc.split()[1]
            subs.append({"Album": o["path"], "DiscID": did, "Tracks": n,
                         "MatchedRelease": (f"https://musicbrainz.org/release/{b['mb_id']}" if o["status"] == "auto"
                                            and b.get("mb_id") else ""),
                         "AttachLink": f"https://musicbrainz.org/cdtoc/attach?id={did}&tracks={n}"
                                       f"&toc={toc.replace(' ', '+')}"})
    with open(out_dir / "discid_submissions.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["Album", "DiscID", "Tracks", "MatchedRelease", "AttachLink"])
        w.writeheader()
        w.writerows(subs)
    for status, items in rows.items():
        key = (lambda r: -float(r["Confidence"] or 0))
        with open(out_dir / f"matches_{status}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=COLS)
            w.writeheader()
            w.writerows(sorted(items, key=key))
    return {k: len(v) for k, v in rows.items()}


def load_plugin(plugin_dir):
    d = Path(plugin_dir).expanduser()
    if not (d / "discogs_mapping.py").exists():
        sys.exit(f"discogs_mapping.py not found in {d}: reinstall TagMender, or name a copy with --plugin-dir")
    sys.path.insert(0, str(d))
    import discogs_mapping
    return discogs_mapping


def ocr_problems():
    """What OCR is missing to work (Pillow, pyzbar/zbar, tesseract), as lines saying how to
    install each; [] when it is ready."""
    import shutil
    problems = []
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        problems.append("Pillow missing        -> sudo apt install python3-pil")
    try:
        from pyzbar.pyzbar import decode  # noqa: F401
    except ImportError as exc:
        # pyzbar raises ImportError both when it is not installed and when it
        # is installed but cannot find the zbar library itself.
        if "zbar" in str(exc).lower() and "librar" in str(exc).lower():
            problems.append(f"zbar library missing ({exc}) -> sudo apt install libzbar0")
        else:
            problems.append("pyzbar missing        -> sudo apt install python3-pyzbar")
    except Exception as exc:
        problems.append(f"pyzbar failed to load ({exc}) -> sudo apt install libzbar0 python3-pyzbar")
    if not shutil.which("tesseract"):
        problems.append("tesseract binary missing -> sudo apt install tesseract-ocr")
    return problems


def check_ocr_ready():
    """Fail loudly if --ocr was asked for but cannot actually work."""
    problems = ocr_problems()
    if problems:
        sys.exit("--ocr was requested but OCR is not ready:\n  " + "\n  ".join(problems)
                 + "\n(Or in a venv made with --system-site-packages: pip install pillow pyzbar)")


def arg_parser():
    """The command line main() reads (a function of its own so tests can parse with it)."""
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("audit_csv")
    ap.add_argument("--out-dir", default="~/Downloads/matching")
    ap.add_argument("--plugin-dir", default=DEFAULT_PLUGIN_DIR)
    ap.add_argument("--include-partial", action="store_true",
                    help="also look up partially tagged albums (never auto-applied)")
    ap.add_argument("--sample", type=int, help="random sample of N albums (seeded)")
    ap.add_argument("--limit", type=int, help="first N albums only")
    ap.add_argument("--artist", help="only artist folders containing this text")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--ocr", action="store_true", help="barcode + text OCR on scan images")
    ap.add_argument("--max-images", type=int, default=15,
                    help="most images to OCR per album, back/disc-named first "
                         "(default 15; 0 = no limit)")
    ap.add_argument("--no-investigate", dest="investigate", action="store_false",
                    help="do not re-read every scan in full and search the codes found on the web "
                         "when an album is still unsure (on by default)")
    ap.add_argument("--no-shops", dest="use_shops", action="store_false",
                    help="do not ask Deezer and iTunes what they sell under the album's barcode "
                         "when the barcode search found nothing sure (on by default)")
    ap.add_argument("--no-gnudb", dest="use_gnudb", action="store_false",
                    help="do not ask gnudb.org (freedb) what it holds for the disc's table of contents "
                         "when an album is still unsure (on by default; needs a registered e-mail address)")
    ap.add_argument("--acoustid", choices=ACOUSTID_MODES, default="unsure",
                    help="fingerprint (AcoustID): unsure - only albums not identified for sure (default); "
                         "always - every album, noting when the fingerprints disagree with a sure pick "
                         "(albums matched by earlier runs are checked too); off")
    ap.add_argument("--redo", action="store_true", help="ignore saved results")
    ap.add_argument("--retry-review", action="store_true",
                    help="re-evaluate albums previously filed as review (cheap: lookups "
                         "come from the cache)")
    ap.add_argument("--process-anyway", action="store_true",
                    help="ignore the Ignore/Skip rules for this run (exclusions.json, profiles)")
    ap.add_argument("--recheck-days", type=float,
                    help="look up again, with fresh data, the review/nomatch albums last checked more than "
                         "this many days ago (MusicBrainz and Discogs grow daily); e.g. 30")
    ap.add_argument("--retry-nomatch", action="store_true",
                    help="look up again the albums previously filed as nomatch "
                         "(use after a script fix); matched/review results are kept")
    ap.add_argument("--keep-old-results", action="store_true",
                    help="do not re-evaluate results made by an older version of the scripts")
    ap.add_argument("--config", help="JSON file overriding thresholds/weights")
    return ap


def main():
    args = arg_parser().parse_args()

    if args.ocr:
        check_ocr_ready()
    cfg = dict(mc.DEFAULT_CFG)
    picard_countries = picard_preferred_countries()
    if picard_countries:
        cfg["preferred_countries"] = picard_countries
    cfg.update(picard_release_preferences())
    try:                                           # rules learned from your library (learn_rules.py)
        cfg["artist_aliases"] = json.loads((exclusions.CONFIG_DIR / "rules.json")
                                           .read_text()).get("artist_aliases") or {}
    except (OSError, ValueError):
        pass
    if args.config:
        cfg.update(json.load(open(Path(args.config).expanduser())))
    for need in ("fpcalc", "acoustid"):
        if requirements.problem(need, "cli"):
            print(f"Note: {requirements.problem(need, 'cli')}", file=sys.stderr)
    if args.use_gnudb and gnudb_problem():
        print(f"Note: {gnudb_problem()}", file=sys.stderr)
    if not companions.discogs_on():
        sys.exit("This tool identifies with Discogs. The Discogs plugin is switched off (Preferences › Plugins, or: tagmender plugins enable discogs).")
    token = _discogs_token()
    if not token:
        sys.exit("This tool needs a Discogs token. " + requirements.notice("discogs", "cli", requirements.NOT_SET))

    dm = load_plugin(args.plugin_dir)
    global _PLUGIN_STAMP
    _PLUGIN_STAMP = _script_version(plugin_files(dm))[:6]
    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    import fcntl
    lock = open(out_dir / "match.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"Another match_albums.py is already working in {out_dir} "
                 "(is auto_ambient.sh running?). Stop it first, or use a different --out-dir.")
    db = sqlite3.connect(out_dir / "match_state.db")
    db.execute("CREATE TABLE IF NOT EXISTS results (path TEXT PRIMARY KEY, result TEXT)")
    if args.redo:
        db.execute("DELETE FROM results")
    else:
        pass  # --retry-* are handled below without deleting anything
    try:
        who = check_discogs_token(token)
    except AuthError as exc:
        sys.exit(f"\n{exc}")
    if who:
        print(f"Discogs token OK (user: {who})")
    # Earlier versions saved failed lookups as final results; drop them so
    # those albums are looked up again.
    stale = [p for (p, b) in db.execute("SELECT path, result FROM results")
             if json.loads(b).get("status") == "error"
             or any(str(w).startswith("error:") for w in json.loads(b).get("why", []))]
    for p in stale:
        db.execute("DELETE FROM results WHERE path=?", (p,))
    db.commit()
    if stale:
        print(f"Re-queued {len(stale)} albums whose earlier lookup had failed")
    # Albums to decide again. Their old results are NOT deleted first: they stay
    # in the CSVs until the new decision replaces them, so an interrupted run
    # never leaves the review/nomatch lists half empty.
    #   - results from an older version of the scripts (including auto matches),
    #     unless --keep-old-results; lookups and OCR come from the caches;
    #   - with --retry-nomatch / --retry-review, results with that status.
    redo = {}
    current_rules = exclusions.rules_hash(exclusions.load_rules())
    retry = {s for s, on in (("nomatch", args.retry_nomatch), ("review", args.retry_review)) if on}
    for (p, b) in db.execute("SELECT path, result FROM results"):
        o = json.loads(b)
        if not args.keep_old_results and o.get("version") != result_version():
            redo[p] = o["status"]
        elif o["status"] in retry:
            redo[p] = o["status"]
        elif acoustid_unchecked(o, args.acoustid):
            redo[p] = o["status"]                    # matched before the fingerprint check: check it
        elif (args.recheck_days and o["status"] in ("review", "nomatch")
              and time.time() - float(o.get("checked") or 0) > args.recheck_days * 86400):
            redo[p] = o["status"]
        elif o["status"] == "moved" and Path(p).is_dir():
            redo[p] = o["status"]                    # the folder is back: match it
        elif o["status"] == "skipped" or args.process_anyway:
            redo[p] = o["status"]                    # a skip lasts one job only
        elif o["status"] == "ignored" and o.get("rules_hash") != current_rules:
            redo[p] = o["status"]                    # the rules changed: does it still apply?
    if redo:
        print(f"Re-evaluating {len(redo)} albums ("
              + ", ".join(f"{n} {s}" for s, n in sorted(Counter(redo.values()).items())) + ")")
    http = share_pace(Http(db, cfg, token))
    if args.recheck_days:
        http.max_age = args.recheck_days * 86400        # older lookups are fetched again

    wanted = {"untagged"} | ({"partial"} if args.include_partial else set())
    rows = [r for r in csv.DictReader(open(Path(args.audit_csv).expanduser(), encoding="utf-8"))
            if r["Status"] in wanted]
    if args.artist:
        rows = [r for r in rows if args.artist.lower() in r["AlbumArtistFolder"].lower()]
    if args.sample:
        random.Random(args.seed).shuffle(rows)
        rows = rows[:args.sample]
    if args.limit:
        rows = rows[:args.limit]

    # The loop runner stops a round with SIGTERM when the scripts change, so
    # the next round uses the fix right away. Treat it like Ctrl+C: the album
    # in progress is simply redone next time; finished ones are already saved.
    import signal

    def _stop(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _stop)

    done = {p for (p,) in db.execute("SELECT path FROM results")} - set(redo)
    todo = [r for r in rows if r["FullPath"] not in done]
    # Re-evaluations first (nomatch, then review, then auto), new albums after,
    # so the effect of a fix shows up in the CSVs quickly.
    order = {"nomatch": 0, "review": 1, "auto": 2}
    todo.sort(key=lambda r: order.get(redo.get(r["FullPath"]), 3))
    print(f"{len(rows)} albums selected, {len(rows) - len(todo)} already done, {len(todo)} to go")
    t0 = time.time()
    try:
        for i, row in enumerate(todo, 1):
            try:
                o = process(row, http, cfg, dm, args)
            except KeyboardInterrupt:
                raise
            except AuthError as exc:
                print(f"\nSTOPPED: {exc}\nFix the token and run the same command again; "
                      "finished albums are kept.")
                break
            except Exception as exc:
                # Not filed: it will be retried on the next run.
                print(f"[{i}/{len(todo)}] ERROR (will retry next run) "
                      f"{row['AlbumArtistFolder']} | {row['AlbumFolder']}: "
                      f"{type(exc).__name__}: {exc}")
                continue
            if o["status"] == "error":
                print(f"[{i}/{len(todo)}] LOOKUP FAILED (will retry next run) "
                      f"{o['artist_folder']} | {o['album_folder']}: {'; '.join(o['why'])}")
                continue
            db.execute("INSERT OR REPLACE INTO results VALUES (?,?)",
                       (o["path"], json.dumps(o, default=list)))
            db.commit()
            b = o.get("best") or {}
            print(f"[{i}/{len(todo)}] {o['status']:7s} {str(b.get('confidence', '')):>5} "
                  f"{o['artist_folder']} | {o['album_folder']}"
                  f"{'  <- ' + b['source'] + ':' + b['id'] if b and o['status'] == 'auto' else ''}")
            if i % 25 == 0:
                export(db, out_dir)
    except KeyboardInterrupt:
        print("\nInterrupted - progress is saved; run the same command to resume.")
    counts = export(db, out_dir)
    print(f"\nTotals so far: {counts}\nFiles in {out_dir}: matches_auto/review/nomatch/moved.csv "
          f"({(time.time() - t0) / 60:.1f} min this run)")


if __name__ == "__main__":
    main()
