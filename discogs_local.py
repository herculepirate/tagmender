"""discogs_local.py - Discogs API answers from its monthly data dump (DGL-LOC, ARCHITECTURE_V2 3.3b).

``discogs_data.sqlite`` (next to ``release_index.sqlite``; built from the releases file of a
Discogs data dump, ``discogs_YYYYMMDD_releases.xml.gz``, by :func:`build` /
``tools/build_discogs_data.py``) holds every release as the dump gives it, its barcodes and
catalogue numbers indexed for exact look-up, and its master.

:func:`answer` turns one Discogs API GET URL into the JSON text Discogs gives for it, in its
shape, for the fields the engine reads - or None, and then the network is asked:

* ``releases/<id>``                                   (no images, no marketplace or community
  figures, no dates added or changed: the dump has none of them)
* ``masters/<id>/versions?per_page=N``               only when every version fits on the one
  page (the order: by release date, then id - Discogs orders a year's versions by popularity,
  which the dump does not give), and only when Discogs is busy or down (:func:`busy_only`)
* ``database/search?type=release&per_page=N&barcode=X`` - that parameter alone (no artist,
  label or title: those are Discogs' free-text search) - only when the dump has between 1 and
  N releases carrying that barcode (its digits; leading zeros ignored, as Discogs does:
  :func:`barcode_keys`) or those digits in a matrix or "Other" identifier (K_FUZZY: Discogs'
  search finds them there too; more than it lists is harmless - each release found is fetched
  and compared on its own barcodes); a catalogue number search only with
  SEARCH_CATNO (off: Discogs matches a number's words anywhere)

Anything else - masters/<id> (the dump's masters have no tracklist), artists, a free-text
search, another parameter, a page past the first, an id or code not in the data - is None. A
local miss is never "Discogs has none": the data is a dump of one day.

Read-only; one connection per thread. Switched off by TAGMENDER_NO_DISCOGS_LOCAL=1 or the
setting ``network.discogs_local`` (app_settings) set to false.
"""
from __future__ import annotations

import datetime as _dt
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import zlib
from pathlib import Path

#: Version of the data file's layout. :func:`open_data` refuses versions not in READABLE_VERSIONS.
DATA_SCHEMA_VERSION = 2
#: (2: a "complete" meta row written last, digit runs of matrix and "Other" identifiers indexed
#: (K_FUZZY); 1 is still read - its barcode answers may miss releases Discogs finds by those)
READABLE_VERSIONS = frozenset({"1", "2"})
FILE_NAME = "discogs_data.sqlite"
API = "https://api.discogs.com/"
SITE = "https://www.discogs.com/"
#: Discogs' own page size limit.
MAX_PER_PAGE = 100

#: The key TagMender's Http adds to a release it answered locally (answer(mark=True); never one of
#: Discogs'): {"dump": "YYYY-MM-DD"}. Such an answer has no LIVE_ONLY key: its cover is asked of
#: Discogs (match_albums.discogs_images), and a tag only those keys give is never removed or
#: changed by it - it is simply not in the answer (decision 33).
LOCAL_KEY = "_tagmender_local"
#: What a live releases/<id> answer has and the dump does not: pictures, marketplace and community
#: figures, the dates the release was added and changed, its estimated weight, the sale flags,
#: videos (tools/discogs_local_oracle.py IGNORED; the Discogs plugin writes discogs_date_added,
#: discogs_date_changed, discogs_estimated_weight, discogs_blocked_from_sale, discogs_is_offensive,
#: discogs_num_for_sale, discogs_lowest_price and discogs_community_* from them) - and its page
#: address ("uri": Discogs' slug of the names as they are now, so a local answer would change
#: discogs_uri whenever a name was edited since the dump; what reads it falls back to
#: https://www.discogs.com/release/<id>).
LIVE_ONLY = ("images", "thumb", "community", "date_added", "date_changed", "num_for_sale", "lowest_price",
             "estimated_weight", "blocked_from_sale", "is_offensive", "videos", "uri")
#: The tags the Discogs plugin writes from LIVE_ONLY keys alone (plan: changes made only of these,
#: on an album whose files already carry that discogs_release_id, are no reason to write - they ride
#: along with another change; a run gives the same writes whichever answered).
LIVE_ONLY_TAGS = frozenset({
    "discogs_date_added", "discogs_date_changed", "discogs_estimated_weight", "discogs_blocked_from_sale",
    "discogs_is_offensive", "discogs_num_for_sale", "discogs_lowest_price", "discogs_community_have",
    "discogs_community_want", "discogs_community_rating", "discogs_community_rating_count", "discogs_uri"})

# kinds of the code table (K_FUZZY: a run of 12 or 13 digits in a matrix or "Other" identifier -
# Discogs' barcode search finds those too)
K_BARCODE, K_CATNO, K_FUZZY = 0, 1, 2
#: The identifier types whose digit runs Discogs' barcode search also matches.
FUZZY_TYPES = ("Matrix / Runout", "Other")
_RUN = re.compile(r"(?<!\d)\d{12,13}(?!\d)")
#: Answer ``database/search?...&catno=X`` from the catalogue numbers. Off: Discogs' catalogue
#: number search matches the number's words anywhere ("MAS 70": 498 releases), so the dump's
#: exact numbers are not its answer (tools/discogs_local_oracle.py, 2026-12-07: 76 of 132
#: answers listed other releases). The numbers stay indexed.
SEARCH_CATNO = False

DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE release (id INTEGER PRIMARY KEY, master INTEGER, data BLOB);
CREATE TABLE code (kind INTEGER, key TEXT, release INTEGER);
"""

INDEXES = """
CREATE INDEX release_master ON release (master) WHERE master IS NOT NULL;
CREATE INDEX code_key ON code (kind, key, release);
"""


def default_data_path() -> Path:
    """``$XDG_DATA_HOME/tagmender/discogs_data.sqlite``."""
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "tagmender" / FILE_NAME


def barcode_key(value) -> str:
    """A barcode as the index keeps it: its digits ("0 094637 50 59 22" -> "0094637505922")."""
    return re.sub(r"\D", "", str(value or ""))


#: Leading zeros a barcode search also matches: Discogs ignores them ("075678153020", a 12-digit
#: UPC, and "0075678153020", the 13-digit EAN, list the same releases - 75 of 75 recorded pairs).
BARCODE_ZEROS = 3


def barcode_keys(value) -> list[str]:
    """The index keys a barcode search matches: its digits without leading zeros, then with one
    to BARCODE_ZEROS of them ("075678153020" -> "75678153020", "075678153020", ...); [] for no
    digit but zeros."""
    core = barcode_key(value).lstrip("0")
    return ["0" * z + core for z in range(BARCODE_ZEROS + 1)] if core else []


def catno_key(value) -> str:
    """A catalogue number as the index keeps it (match_core.norm_code)."""
    import match_core
    return match_core.norm_code(value)


# --------------------------------------------------------------------------
# The dump: one <release> element -> the record kept (the dump's fields, as the API names them)
# --------------------------------------------------------------------------

def _text(el, tag):
    c = el.find(tag)
    return None if c is None or c.text is None else c.text


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _artists(el):
    out = []
    for a in el.findall("artist"):
        d = {}
        for k in ("name", "anv", "join", "role", "tracks"):
            v = _text(a, k)
            if v:
                d[k] = v
        i = _int(_text(a, "id"))
        if i is not None:
            d["id"] = i
        out.append(d)
    return out


def _track(el):
    t = {}
    for k in ("position", "title", "duration"):
        v = _text(el, k)
        if v:
            t[k] = v
    for k in ("artists", "extraartists"):
        c = el.find(k)
        if c is not None and len(c):
            t[k] = _artists(c)
    subs = el.find("sub_tracks")
    if subs is not None and len(subs):
        t["sub_tracks"] = [_track(s) for s in subs.findall("track")]
    return t


def release_record(el) -> dict:
    """The record kept for one dump <release> element: what the dump gives, keyed as the API."""
    r = {"id": int(el.get("id"))}
    if el.get("status"):
        r["status"] = el.get("status")
    for k in ("title", "country", "released", "notes", "data_quality"):
        v = _text(el, k)
        if v is not None:
            r[k] = v
    for k in ("artists", "extraartists"):
        c = el.find(k)
        if c is not None and len(c):
            r[k] = _artists(c)
    for k, item in (("genres", "genre"), ("styles", "style")):
        c = el.find(k)
        if c is not None:
            r[k] = [x.text for x in c.findall(item) if x.text]
    for k, item in (("labels", "label"), ("series", "series")):
        c = el.find(k)
        if c is not None:
            r[k] = [{"name": x.get("name") or "", "catno": x.get("catno") or "",
                     **({"id": _int(x.get("id"))} if _int(x.get("id")) is not None else {})}
                    for x in c.findall(item)]
    c = el.find("companies")
    if c is not None:
        r["companies"] = []
        for x in c.findall("company"):
            d = {k: _text(x, k) or "" for k in ("name", "catno", "entity_type", "entity_type_name")}
            if _int(_text(x, "id")) is not None:
                d["id"] = _int(_text(x, "id"))
            r["companies"].append(d)
    c = el.find("formats")
    if c is not None:
        r["formats"] = []
        for f in c.findall("format"):
            d = {"name": f.get("name") or "", "qty": f.get("qty") or ""}
            if f.get("text"):
                d["text"] = f.get("text")
            ds = f.find("descriptions")
            d["descriptions"] = [x.text for x in ds.findall("description") if x.text] if ds is not None else []
            r["formats"].append(d)
    c = el.find("identifiers")
    if c is not None:
        r["identifiers"] = [{"type": x.get("type") or "", "value": x.get("value") or "",
                             **({"description": x.get("description")} if x.get("description") else {})}
                            for x in c.findall("identifier")]
    m = el.find("master_id")
    if m is not None and _int(m.text):
        r["master_id"] = _int(m.text)
        r["is_main_release"] = m.get("is_main_release") == "true"
    c = el.find("tracklist")
    if c is not None:
        r["tracklist"] = [_track(t) for t in c.findall("track")]
    return r


def record_codes(rec) -> list[tuple[int, str]]:
    """[(kind, key)] the record is found by: its barcodes (digits), the runs of 12 or 13 digits
    in its matrix and "Other" identifiers (K_FUZZY) and its catalogue numbers."""
    out = set()
    for i in rec.get("identifiers") or ():
        if i.get("type") == "Barcode":
            k = barcode_key(i.get("value"))
            if k:
                out.add((K_BARCODE, k))
        elif i.get("type") in FUZZY_TYPES:
            out.update((K_FUZZY, k) for k in _RUN.findall(str(i.get("value") or "")))
    for lb in rec.get("labels") or ():
        c = str(lb.get("catno") or "").strip()
        if c and c.casefold() != "none":
            k = catno_key(c)
            if k:
                out.add((K_CATNO, k))
    return sorted(out)


def pack(rec) -> bytes:
    return zlib.compress(json.dumps(rec, ensure_ascii=False, separators=(",", ":")).encode(), 6)


def unpack(blob) -> dict:
    return json.loads(zlib.decompress(bytes(blob)).decode())


# --------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------

def dump_date(path) -> str:
    """The date a dump file's name gives ("discogs_20261201_releases.xml.gz" -> "2026-12-01"), or ""."""
    m = re.search(r"discogs_(\d{4})(\d{2})(\d{2})_", Path(path).name)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


def check_checksum(dump: Path) -> str | None:
    """None when CHECKSUM.txt beside DUMP lists its SHA-256 and it matches (or lists none);
    else what is wrong."""
    sums = dump.parent / "CHECKSUM.txt"
    if not sums.is_file():
        return None
    want = None
    for line in sums.read_text(errors="replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == dump.name:
            want = parts[0].lower()
    if want is None:
        return None
    h = hashlib.sha256()
    with open(dump, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 22), b""):
            h.update(chunk)
    return None if h.hexdigest() == want else f"{dump.name}: its SHA-256 is not the one CHECKSUM.txt lists"


def _open_stream(dump: Path, decompressor="auto"):
    """(a binary stream of the dump's XML, the gzip process or None)."""
    if str(dump).endswith(".gz"):
        prog = shutil.which("gzip") if decompressor == "auto" else (None if decompressor == "python" else decompressor)
        if prog:
            proc = subprocess.Popen([prog, "-dc", "--", str(dump)], stdout=subprocess.PIPE)
            return proc.stdout, proc
        return gzip.open(dump, "rb"), None
    return open(dump, "rb"), None


def _chunks(stream, size=8 << 20):
    """The dump's XML in pieces of whole <release> elements (cut before "<release ": a "<" in
    text or an attribute is always escaped in XML), the <releases> wrapper left out."""
    buf, started = b"", False
    while True:
        block = stream.read(size)
        if not block:
            break
        buf += block
        if not started:
            i = buf.find(b"<release ")
            if i < 0:
                continue
            buf, started = buf[i:], True
        cut = buf.rfind(b"<release ", 1)
        if cut > 0:
            yield buf[:cut]
            buf = buf[cut:]
    end = buf.rfind(b"</releases>")
    if end >= 0:
        buf = buf[:end]
    if started and buf.strip():
        yield buf


#: The control characters XML 1.0 forbids (the dump has some, in titles and notes); as bytes they
#: are never part of a UTF-8 sequence, so they are dropped before a piece is parsed.
_XML_ILLEGAL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def parse_chunk(chunk: bytes):
    """([(id, master, packed record)], [(kind, key, id)]) of one piece of the dump. A piece that
    cannot be parsed is parsed again release by release: ValueError naming the first release that
    cannot be read (never skipped: a missing release would be a silent "not in the dump")."""
    import xml.etree.ElementTree as ET
    chunk = _XML_ILLEGAL.sub(b"", chunk)
    try:
        root = ET.fromstring(b"<releases>" + chunk + b"</releases>")
    except ET.ParseError:
        for piece in re.split(rb"(?=<release )", chunk):
            if not piece.strip():
                continue
            try:
                ET.fromstring(b"<releases>" + piece + b"</releases>")
            except ET.ParseError as exc:
                m = re.match(rb'<release id="(\d+)"', piece)
                raise ValueError(f"the dump's release {m.group(1).decode() if m else '?'} cannot be read "
                                 f"({exc}): the build stops (no release is left out)") from None
        raise
    rows, codes = [], []
    for el in root.iter("release"):
        rec = release_record(el)
        rows.append((rec["id"], rec.get("master_id"), pack(rec)))
        codes.extend((k, key, rec["id"]) for k, key in record_codes(rec))
    return rows, codes


def _parsed(chunks, workers):
    """parse_chunk of each piece, in order; WORKERS processes (1: this one), at most twice as
    many pieces in flight (bounded memory)."""
    if workers <= 1:
        for c in chunks:
            yield parse_chunk(c)
        return
    from collections import deque
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(max_workers=workers) as pool:
        pending = deque()
        for c in chunks:
            pending.append(pool.submit(parse_chunk, c))
            if len(pending) >= 2 * workers:
                yield pending.popleft().result()
        while pending:
            yield pending.popleft().result()


def build(dump, out=None, progress=print, decompressor="auto", date=None, workers=None,
          chunk_size=8 << 20) -> dict:
    """Write the data file from a Discogs releases dump (``discogs_YYYYMMDD_releases.xml.gz``):
    to ``<out>.building``, renamed over OUT (default: :func:`default_data_path`) only when
    complete - an interrupted or failed build leaves the old file. DATE: the dump's date
    ("YYYY-MM-DD"; default: from the file name). WORKERS: processes parsing the XML (default:
    up to 8). Returns {"releases", "seconds", "bytes"}."""
    dump = Path(dump).expanduser()
    out = Path(out).expanduser() if out else default_data_path()
    date = date or dump_date(dump)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        raise ValueError("the dump's date is unknown: name the file discogs_YYYYMMDD_releases.xml.gz or give it")
    workers = max(1, int(workers if workers is not None else min(8, os.cpu_count() or 1)))
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".building")
    tmp.unlink(missing_ok=True)
    t0 = time.time()
    db = sqlite3.connect(tmp)
    stream = proc = None
    n = 0
    try:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(DDL)
        stream, proc = _open_stream(dump, decompressor)
        step = 500000
        for rows, codes in _parsed(_chunks(stream, chunk_size), workers):
            db.executemany("INSERT INTO release (id, master, data) VALUES (?,?,?)", rows)
            db.executemany("INSERT INTO code (kind, key, release) VALUES (?,?,?)", codes)
            db.commit()
            if (n + len(rows)) // step > n // step:
                progress(f"  {n + len(rows):,} releases ({time.time() - t0:.0f} s)")
            n += len(rows)
        stream.close()
        if proc is not None:
            if proc.wait() != 0:
                raise OSError(f"{dump.name}: the decompressor failed (exit {proc.returncode})")
            proc = None
        if not n:
            raise ValueError(f"{dump.name}: no release in it")
        progress("indexing")
        db.executescript(INDEXES)
        meta = {"data_schema_version": str(DATA_SCHEMA_VERSION), "dump_date": date,
                "dump_timestamp": f"{date} 00:00:00", "dump_file": dump.name, "releases": str(n),
                "built": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")}
        db.executemany("INSERT INTO meta (key, value) VALUES (?,?)", sorted(meta.items()))
        db.commit()
        db.execute("ANALYZE")
        db.commit()
        db.execute("INSERT INTO meta (key, value) VALUES ('complete', '1')")    # (last: open_data)
        db.commit()
        db.close()
        db = None
        _fsync(tmp)                                    # (on disk before it takes the name)
        os.replace(tmp, out)
        _fsync(out.parent, directory=True)
    except BaseException:
        if db is not None:
            db.close()
        if proc is not None:
            proc.kill()
            proc.wait()
        tmp.unlink(missing_ok=True)
        raise
    return {"releases": n, "seconds": time.time() - t0, "bytes": out.stat().st_size}


def _fsync(path: Path, directory=False) -> None:
    fd = os.open(path, os.O_RDONLY | (getattr(os, "O_DIRECTORY", 0) if directory else 0))
    try:
        os.fsync(fd)
    except OSError:
        if not directory:                              # (some file systems cannot sync a folder)
            raise
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# The connection (per thread), the switch and the dump's date
# --------------------------------------------------------------------------

_TL = threading.local()
_SETTING = {"at": 0.0, "on": True}
#: Another data file than the default (tools/discogs_local_oracle.py --data); None: the default.
DATA_PATH = None


def open_data(path=None) -> sqlite3.Connection | None:
    """The data file read-only; None when absent, unreadable, of another layout or not marked
    complete (the build's last row, from layout 2 on: a layout 1 file was only ever renamed into
    place complete)."""
    p = Path(path).expanduser() if path else default_data_path()
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, check_same_thread=False)
        conn.execute("PRAGMA query_only=1")
        meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('data_schema_version', 'complete')"))
    except sqlite3.Error:
        return None
    version = meta.get("data_schema_version")
    if version not in READABLE_VERSIONS or (version != "1" and meta.get("complete") != "1"):
        conn.close()
        return None
    return conn


def enabled() -> bool:
    """Off with TAGMENDER_NO_DISCOGS_LOCAL=1 or network.discogs_local false (read once a minute)."""
    if os.environ.get("TAGMENDER_NO_DISCOGS_LOCAL"):
        return False
    now = time.time()
    if now - _SETTING["at"] > 60:
        _SETTING["at"] = now
        try:
            import app_settings
            _SETTING["on"] = app_settings.stored("network.discogs_local", True) is not False
        except Exception:                                # noqa: BLE001 - unreadable: the default
            _SETTING["on"] = True
    return _SETTING["on"]


def _conn():
    """This thread's connection (and the file's meta), or None. The file is looked for again
    after a minute when absent, and reopened when a new build replaced it."""
    if not enabled():
        return None
    p = Path(DATA_PATH) if DATA_PATH else default_data_path()
    now = time.time()
    st = getattr(_TL, "state", None)
    if st and st["path"] == p and now - st["at"] < 60:
        return st["conn"]
    try:
        s = p.stat()
        ident = (s.st_ino, s.st_mtime_ns, s.st_size)
    except OSError:
        ident = None
    if st and st["path"] == p and st["ident"] == ident:
        st["at"] = now
        return st["conn"]
    if st and st["conn"] is not None:
        try:
            st["conn"].close()
        except sqlite3.Error:
            pass
    conn = open_data(p) if ident else None
    meta = {}
    if conn is not None:
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta"))
        except sqlite3.Error:
            conn = None
    _TL.state = {"path": p, "at": now, "ident": ident, "conn": conn, "meta": meta}
    return conn


def dump_info() -> tuple[float, str] | None:
    """(the dump's time as epoch seconds, "YYYY-MM-DD") of the data in use, or None (none, or
    switched off)."""
    if _conn() is None:
        return None
    ts = str(_TL.state["meta"].get("dump_timestamp") or "")
    m = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})", ts)
    if not m:
        return None
    when = _dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}+00:00")
    return when.timestamp(), m.group(1)


def note(fallback=False) -> str:
    """What an album's notes say when Discogs was answered locally for it (FALLBACK: from a dump
    older than the refresh window, because Discogs did not answer)."""
    info = dump_info()
    said = f"Discogs answered locally (dump {info[1] if info else '?'})"
    return said + (": Discogs did not answer and the dump is older than the refresh window"
                   if fallback else "")


def thread_answers() -> int:
    """How many answers this thread was given locally (an album's look-up runs on one thread)."""
    return getattr(_TL, "answers", 0)


def thread_fallbacks() -> int:
    """How many of them came from a too-old dump because Discogs did not answer."""
    return getattr(_TL, "fallbacks", 0)


def add_thread_answers(answers: int, fallbacks: int = 0) -> None:
    """Count on this thread ANSWERS (FALLBACKS of them from a too-old dump) another thread was
    given for the same album (match_albums._DiscogsAhead: the search runs on a worker)."""
    if answers > 0:
        _TL.answers = thread_answers() + answers
    if fallbacks > 0:
        _TL.fallbacks = thread_fallbacks() + fallbacks


# --------------------------------------------------------------------------
# URL -> answer
# --------------------------------------------------------------------------

def answer(url: str, fallback=False, mark=False) -> str | None:
    """The JSON text Discogs gives for URL, from the local data; None when the data cannot
    answer it as Discogs would (then the network is asked). FALLBACK: asked because Discogs did
    not answer and the dump is older than the refresh window (thread_fallbacks). MARK: a
    release carries LOCAL_KEY (TagMender's Http; the oracle compares the unmarked shape)."""
    conn = _conn()
    if conn is None:
        return None
    try:
        data = _dispatch(conn, url)
    except (sqlite3.Error, ValueError, TypeError, KeyError, zlib.error):
        return None
    if data is None:
        return None
    if mark and "tracklist" in data:
        info = dump_info()
        marked(data, info[1] if info else "")
    _TL.answers = thread_answers() + 1
    if fallback:
        _TL.fallbacks = thread_fallbacks() + 1
    return json.dumps(data, ensure_ascii=False)


def busy_only(url: str) -> bool:
    """Is URL answered locally only when Discogs is busy or down (decision 33)? A master's
    versions: their order among equals is Discogs' own (by popularity, which the dump lacks), so
    Discogs is asked first."""
    got = _parse(url)
    return bool(got) and len(got[0]) == 3 and got[0][0] == "masters" and got[0][2] == "versions"


def marked(release: dict, dump: str) -> dict:
    """RELEASE (a releases/<id> answer) marked as answered from the dump of that date (LOCAL_KEY:
    a dict, so the Discogs plugin's generic discogs_<key> capture never makes a tag of it)."""
    release[LOCAL_KEY] = {"dump": dump}
    return release


def _parse(url: str):
    """(path segments after api.discogs.com/, {param: value}) or None (a repeated parameter,
    another host)."""
    if not url.startswith(API):
        return None
    parts = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    params = dict(pairs)
    if len(params) != len(pairs):
        return None
    path = urllib.parse.unquote(parts.path[1:])
    return path.split("/"), params


def _id(seg) -> int | None:
    return int(seg) if seg.isdigit() and 0 < int(seg) < 1 << 62 else None


def _per_page(params) -> int:
    """The page size asked for (Discogs' default 50), the first page only; ValueError for another."""
    if params.pop("page", "1") != "1":
        raise ValueError("page")
    v = params.pop("per_page", "50")
    if not v.isdigit() or not 1 <= int(v) <= MAX_PER_PAGE:
        raise ValueError("per_page")
    return int(v)


def _dispatch(conn, url):
    got = _parse(url)
    if got is None:
        return None
    seg, params = got
    if len(seg) == 2 and seg[0] == "releases" and not params:
        rid = _id(seg[1])
        rec = _record(conn, rid) if rid else None
        return api_release(rec) if rec else None
    if len(seg) == 3 and seg[0] == "masters" and seg[2] == "versions":
        mid = _id(seg[1])
        return _versions(conn, mid, params) if mid else None
    if seg == ["database", "search"]:
        return _search(conn, params)
    return None


def _record(conn, rid):
    row = conn.execute("SELECT data FROM release WHERE id=?", (rid,)).fetchone()
    return unpack(row[0]) if row else None


def _page(per_page, items):
    return {"page": 1, "pages": 1, "per_page": per_page, "items": items, "urls": {}}


def _versions(conn, mid, params):
    per_page = _per_page(params)
    if params:
        return None
    n = conn.execute("SELECT count(*) FROM release WHERE master=?", (mid,)).fetchone()[0]
    if not n or n > per_page:
        return None                     # (none: not in the dump; more: Discogs' order of a page is not ours)
    recs = [unpack(b) for (b,) in conn.execute("SELECT data FROM release WHERE master=?", (mid,))]
    recs.sort(key=lambda r: (_year(r.get("released")) or 9999, r["id"]))   # (by year; none last)
    return {"pagination": _page(per_page, n), "versions": [version_item(r) for r in recs]}


def _search(conn, params):
    if params.pop("type", None) != "release":
        return None
    per_page = _per_page(params)
    if len(params) != 1:
        return None
    (name, value), = params.items()
    if name == "barcode":
        if not re.fullmatch(r"[\d\s-]+", value or ""):
            return None
        kinds, keys = (K_BARCODE, K_FUZZY), barcode_keys(value)
    elif name == "catno" and SEARCH_CATNO:
        kinds, keys = (K_CATNO,), [catno_key(value)]
    else:
        return None
    if not keys or not all(keys):
        return None
    ids = [r for (r,) in conn.execute(
        "SELECT DISTINCT release FROM code WHERE kind IN (%s) AND key IN (%s) ORDER BY release LIMIT ?"
        % (",".join("?" * len(kinds)), ",".join("?" * len(keys))), (*kinds, *keys, per_page + 1))]
    if not ids or len(ids) > per_page:
        return None
    recs = [rec for rec in (_record(conn, r) for r in ids) if rec]
    return {"pagination": _page(per_page, len(recs)), "results": [search_item(r) for r in recs]}


# --------------------------------------------------------------------------
# A record -> the API's shapes
# --------------------------------------------------------------------------

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _year(released) -> int:
    s = str(released or "")
    return int(s[:4]) if re.match(r"\d{4}", s) else 0


def released_formatted(released) -> str:
    """Discogs' display of a release date: "1999", "Mar 1999", "15 Mar 1999"."""
    m = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", str(released or ""))
    if not m:
        return str(released or "")
    y, mo, d = m.group(1), int(m.group(2) or 0), int(m.group(3) or 0)
    if not 1 <= mo <= 12:
        return y
    return (f"{d:02d} " if d else "") + f"{_MONTHS[mo - 1]} {y}"


def slug(text: str) -> str:
    """The words of a Discogs page address, as Discogs makes them: letters and digits kept,
    other signs dropped, each run of spaces and dashes one "-", at most 100 bytes of UTF-8 ("Miles
    - Sketches Of Spain" -> "Miles-Sketches-Of-Spain", "Ma Mère l'Oye" -> "Ma-Mère-lOye")."""
    s = re.sub(r"[\s-]+", "-", re.sub(r"[^\w\s-]|_", "", str(text or "")))
    return s.encode()[:100].decode(errors="ignore")


def _credit_names(artists, sort=False, shown=False) -> str:
    """A release's artists with their join words between, as Discogs writes them ("Musica Nuda
    = Petra Magoni &  Ferruccio Spinetti": a join word's own spaces kept). SORT: each name with a
    leading "The" put last ("Dave Brubeck Quartet, The": Discogs' artists_sort). SHOWN: each as
    credited (its ANV: the words of a page address)."""
    out = ""
    for i, a in enumerate(artists or ()):
        name = (a.get("anv") or a.get("name", "")) if shown else a.get("name", "")
        if sort and name.startswith("The "):
            name = name[4:] + ", The"
        out += name
        j = a.get("join", "")
        if i < len(artists) - 1:
            out += ", " if j.strip() == "," else (" " + j + " ") if j else " "
    return out.strip()


def _api_artist(a):
    i = a.get("id") or 0
    return {"name": a.get("name", ""), "anv": a.get("anv", ""), "join": a.get("join", ""),
            "role": a.get("role", ""), "tracks": a.get("tracks", ""), "id": i,
            "resource_url": f"{API}artists/{i}" if i else ""}


def _entity(x, etype, ename):
    out = {"name": x.get("name", ""), "catno": str(x.get("catno") or "").strip(), "entity_type": etype,
           "entity_type_name": ename}
    if "id" in x:
        out["id"] = x["id"]
        out["resource_url"] = f"{API}labels/{x['id']}"
    return out


def duration(raw) -> str:
    """A track length as Discogs' API gives it: minutes and seconds ("09:53" -> "9:53",
    "4:03:1" -> "243:01"); "" for what is no length ("315")."""
    m = re.fullmatch(r"\s*(\d+)(?::(\d+))(?::(\d+))?\s*", str(raw or ""))
    if not m:
        return ""
    parts = [int(x) for x in m.groups() if x is not None]
    secs = 0
    for x in parts:
        secs = secs * 60 + x
    return f"{secs // 60}:{secs % 60:02d}"


def _api_track(t, sub=False):
    """One row of a tracklist: a row without a position is a heading (an index when it has
    sub-tracks); a sub-track carries no credits in the API."""
    out = {"position": t.get("position", ""),
           "type_": "index" if t.get("sub_tracks") else
           "heading" if not sub and not t.get("position") else "track",
           "title": t.get("title", "")}
    if not sub:
        for k in ("artists", "extraartists"):
            if t.get(k):
                out[k] = [_api_artist(a) for a in t[k]]
    out["duration"] = duration(t.get("duration"))
    if t.get("sub_tracks"):
        out["sub_tracks"] = [_api_track(s, True) for s in t["sub_tracks"]]
    return out


def _identifier(i):
    return dict(i)


def api_release(rec) -> dict:
    """GET /releases/<id> for a record, in Discogs' shape, for the fields the dump gives (none of
    LIVE_ONLY: no "uri" either - :func:`page_uri` is what it was at the dump's date)."""
    rid = rec["id"]
    artists = rec.get("artists") or []
    out = {
        "id": rid, "status": rec.get("status") or "Accepted",
        "year": _year(rec.get("released")),
        "resource_url": f"{API}releases/{rid}",
        "artists": [_api_artist(a) for a in artists],
        "artists_sort": _credit_names(artists, sort=True),
        "labels": [_entity(x, "1", "Label") for x in rec.get("labels") or ()],
        "series": [_entity(x, "2", "Series") for x in rec.get("series") or ()],
        "companies": [_entity(x, x.get("entity_type", ""), x.get("entity_type_name", ""))
                      for x in rec.get("companies") or ()],
        "formats": [dict(f) for f in rec.get("formats") or ()],
        "data_quality": rec.get("data_quality", ""),
        "format_quantity": sum(_int(f.get("qty")) or 0 for f in rec.get("formats") or ()),
        "title": rec.get("title", ""),
        "identifiers": [_identifier(i) for i in rec.get("identifiers") or ()],
        "genres": list(rec.get("genres") or ()),
        "styles": list(rec.get("styles") or ()),
        "tracklist": [_api_track(t) for t in rec.get("tracklist") or ()],
    }
    if rec.get("master_id"):
        out["master_id"] = rec["master_id"]
        out["master_url"] = f"{API}masters/{rec['master_id']}"
    if rec.get("released"):
        out["released"] = rec["released"]
        out["released_formatted"] = released_formatted(rec["released"])
    out["country"] = rec.get("country") or None          # (null when the release names none)
    if rec.get("notes"):
        out["notes"] = rec["notes"]
    if rec.get("extraartists"):
        out["extraartists"] = [_api_artist(a) for a in rec["extraartists"]]
    return out


def page_uri(rec) -> str:
    """The release's page address as Discogs made it from the dump's names - not in api_release
    (LIVE_ONLY): Discogs' own may have changed since."""
    return f"{SITE}release/{rec['id']}-{slug(_credit_names(rec.get('artists') or [], shown=True) + ' ' + rec.get('title', ''))}"


def _format_words(rec) -> list:
    """The flat format list of a search result or version: each format's name, then its
    descriptions."""
    out = []
    for f in rec.get("formats") or ():
        out += [f.get("name", "")] + list(f.get("descriptions") or ())
    return [x for x in out if x]


def version_item(rec) -> dict:
    """One entry of GET /masters/<id>/versions for a record: its first label, every catalogue
    number once (as typed), its first format's name and descriptions, its year ("0": none)."""
    labels = rec.get("labels") or [{}]
    first = (rec.get("formats") or [{}])[0]
    return {
        "id": rec["id"], "label": labels[0].get("name", ""), "country": rec.get("country", ""),
        "title": rec.get("title", ""),
        "major_formats": [first["name"]] if first.get("name") else [],
        "format": ", ".join(first.get("descriptions") or ()),
        "catno": ", ".join(dict.fromkeys(str(x.get("catno") or "") for x in labels)),
        "released": str(_year(rec.get("released"))),
        "status": rec.get("status") or "Accepted",
        "resource_url": f"{API}releases/{rec['id']}",
    }


def _unnumbered(name: str) -> str:
    """A name without the number Discogs gives one of several of that name ("Anthem (5)")."""
    return re.sub(r"\s+\(\d+\)$", "", name or "")


def search_item(rec) -> dict:
    """One result of GET /database/search?type=release for a record."""
    rid = rec["id"]
    shown = _credit_names([dict(a, name=a["anv"] + "*") if a.get("anv") else a for a in rec.get("artists") or ()])
    title = f"{shown} - {rec.get('title', '')}"
    labels = rec.get("labels") or []
    fmts = rec.get("formats") or ()
    out = {
        "country": rec.get("country") or "Unknown",
        "format": _format_words(rec),
        "label": [_unnumbered(x.get("name", ""))
                  for x in [*labels, *(rec.get("series") or ()), *(rec.get("companies") or ())]],
        "type": "release",
        "genre": list(rec.get("genres") or ()),
        "style": list(rec.get("styles") or ()),
        "id": rid,
        "barcode": [i.get("value", "") for i in rec.get("identifiers") or ()],
        "master_id": rec.get("master_id") or 0,
        "master_url": f"{API}masters/{rec['master_id']}" if rec.get("master_id") else None,
        "uri": f"/release/{rid}-" + urllib.parse.quote(
            slug(_credit_names([dict(a, name=_unnumbered(a.get("name", ""))) for a in rec.get("artists") or ()],
                               shown=True) + " " + rec.get("title", "")), safe="-"),
        "catno": str(labels[0].get("catno") or "").strip() if labels else "",
        "title": title,
        "resource_url": f"{API}releases/{rid}",
        # (a "Box Set" or "All Media" entry not counted, unlike the release's format_quantity)
        "format_quantity": sum(_int(f.get("qty")) or 0 for f in fmts
                               if f.get("name") not in ("Box Set", "All Media")),
        "formats": [{k: v for k, v in f.items() if k != "descriptions" or v} for f in fmts],
    }
    if _year(rec.get("released")):
        out["year"] = str(_year(rec.get("released")))
    return out
