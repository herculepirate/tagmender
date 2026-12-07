"""Local release index built from the MusicBrainz core data dump.

Identifies multi-disc releases and box sets by CONTENT -- disc count, per-disc
track counts, track lengths and disc IDs -- instead of folder names, with no
network access.

Two halves:

* **Builder** (:func:`build_index`, CLI in ``tools/build_release_index.py``):
  streams ``mbdump.tar.bz2`` once, keeps only what is needed in a staging
  SQLite file, and writes a compact index SQLite to a temporary path that is
  renamed atomically over the destination when complete.
* **Queries** (:func:`open_index`, :func:`media_for_disc`,
  :func:`releases_for_discs`, :func:`release_info` and a few look-up helpers):
  pure functions over a read-only connection.

Dump format (MusicBrainz ``admin/sql/CreateTables.sql``, schema sequence 31):
tar members ``mbdump/<table>`` in PostgreSQL COPY text format -- one row per
line, tab separated, ``\\N`` is NULL, backslash escapes, arrays as ``{a,b}``.
Columns are addressed by position (see ``_COLS``).

Track lengths in the index are the medium's AUDIO tracks in position order:
the hidden pregap track (position 0) and data tracks (``is_data_track``) are
left out, because rips hold neither as an audio file.  0 means "length
unknown".
"""

from __future__ import annotations

import array
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

# --------------------------------------------------------------------------
# Constants (thresholds and layout)
# --------------------------------------------------------------------------

#: Version of the index layout; :func:`open_index` refuses other versions.
INDEX_SCHEMA_VERSION = 1

#: Width of a ``length_sig`` bucket: a medium's total length // this.
LENGTH_SIG_BUCKET_MS = 10_000
#: ``length_sig`` of a medium with some (but enough) unknown track lengths.
SIG_PARTIAL = -1
#: Default per-track tolerance when comparing a track length.
DEFAULT_TOL_MS = 2_000
#: A medium must have at least this fraction of its track lengths known (and
#: compared) to match by lengths alone.  A disc-ID hit does not need it.
MIN_KNOWN_FRACTION = 0.8
#: How many "partial" release candidates :func:`releases_for_discs` returns
#: by default (all "whole" and "slice" candidates are always returned).
DEFAULT_PARTIAL_LIMIT = 25

#: Medium formats that do not hold audio a rip would have as tracks; they are
#: ignored when deciding whether a folder covers a whole release.
NON_AUDIO_FORMATS = frozenset({
    "DVD", "DVD-Video", "Blu-ray", "Blu-ray-R", "HD-DVD", "VHS", "Betamax",
    "VCD", "SVCD", "LaserDisc", "CED", "VHD", "UMD", "Data CD", "CD-ROM",
    "Floppy Disk", '3.5" Floppy Disk', "Zip Disk", "DVDplus (video side)",
})

#: Kinds returned by :func:`releases_for_discs`, best first.
KIND_WHOLE, KIND_SLICE, KIND_PARTIAL = "whole", "slice", "partial"
_KIND_RANK = {KIND_WHOLE: 0, KIND_SLICE: 1, KIND_PARTIAL: 2}


def default_index_path() -> Path:
    """Default index location: ``$XDG_DATA_HOME/tagmender/release_index.sqlite``."""
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "tagmender" / "release_index.sqlite"


# Column positions (0-based) in the COPY rows, from CreateTables.sql.
_COLS = {
    "release": {"id": 0, "gid": 1, "name": 2, "artist_credit": 3,
                "release_group": 4, "status": 5, "barcode": 9},
    "medium": {"id": 0, "release": 1, "position": 2, "format": 3, "name": 4,
               "track_count": 7},
    "track": {"medium": 3, "position": 4, "length": 8, "is_data_track": 11},
    "cdtoc": {"id": 0, "discid": 1},
    "medium_cdtoc": {"medium": 1, "cdtoc": 2},
    "release_label": {"release": 1, "catalog_number": 3},
    "medium_format": {"id": 0, "name": 1},
    "release_group": {"id": 0, "gid": 1},
    "release_status": {"id": 0, "name": 1},
    "artist_credit": {"id": 0, "name": 1},
    "url": {"id": 0, "url": 2},
    "l_release_url": {"link": 1, "entity0": 2, "entity1": 3},
    "link": {"id": 0, "link_type": 1},
    "link_type": {"id": 0, "name": 6},
}
#: Column count of each table in schema sequence 31 (a mismatch is reported).
_EXPECTED_NCOLS = {
    "release": 14, "medium": 9, "track": 12, "cdtoc": 7, "medium_cdtoc": 5,
    "release_label": 5, "medium_format": 8, "release_group": 8,
    "release_status": 6, "artist_credit": 7, "url": 5, "l_release_url": 9,
    "link": 11, "link_type": 16,
}
REQUIRED_TABLES = frozenset(_COLS)

# LOC-1 (mb_local.py): the tables of mb_data.sqlite, built in the same pass when asked
# (build_index(with_data=True)). dump table -> (data table, constant leading values, columns);
# a column is (position in the COPY row, kind): i integer, t text, g MBID (16 bytes), b boolean,
# None a NULL. Positions from CreateTables.sql, schema sequence 31.
_I, _T, _G, _B = "i", "t", "g", "b"
_ENUM6 = [(0, _I), (1, _T), (5, _G)]               # (id, name, ..., gid: the *_type tables)
DATA_SPEC = {
    "release": ("release", (), [(0, _I), (1, _G), (2, _T), (3, _I), (4, _I), (5, _I), (6, _I),
                                (7, _I), (8, _I), (9, _T), (10, _T), (12, _I)]),
    "release_country": ("release_event", (), [(0, _I), (1, _I), (2, _I), (3, _I), (4, _I)]),
    "release_unknown_country": ("release_event", (), [(0, _I), (None, None), (1, _I), (2, _I), (3, _I)]),
    "area": ("area", (), [(0, _I), (1, _G), (2, _T), (13, _T)]),
    "iso_3166_1": ("iso", (), [(0, _I), (1, _T)]),
    "l_area_area": ("area_link", (), [(1, _I), (2, _I), (3, _I)]),     # (link, entity0: the parent, entity1)
    "release_status": ("enum", ("status",), _ENUM6),
    "release_packaging": ("enum", ("packaging",), _ENUM6),
    "medium_format": ("enum", ("format",), [(0, _I), (1, _T), (7, _G)]),
    "label_type": ("enum", ("label_type",), _ENUM6),
    "artist_type": ("enum", ("artist_type",), _ENUM6),
    "release_group_primary_type": ("enum", ("rg_primary",), _ENUM6),
    "release_group_secondary_type": ("enum", ("rg_secondary",), _ENUM6),
    "language": ("enum", ("language",), [(0, _I), (6, _T), (None, None)]),
    "script": ("enum", ("script",), [(0, _I), (1, _T), (None, None)]),
    "release_label": ("release_label", (), [(0, _I), (1, _I), (2, _I), (3, _T)]),
    "label": ("label", (), [(0, _I), (1, _G), (2, _T), (9, _I), (10, _I), (12, _T)]),
    "release_group": ("release_group", (), [(0, _I), (1, _G), (2, _T), (3, _I), (4, _I), (5, _T)]),
    "release_group_secondary_type_join": ("rg_secondary", (), [(0, _I), (1, _I)]),
    "medium": ("medium", (), [(0, _I), (8, _G), (1, _I), (2, _I), (3, _I), (4, _T)]),
    "track": ("track", (), [(0, _I), (1, _G), (2, _I), (3, _I), (4, _I), (5, _T), (6, _T), (7, _I),
                            (8, _I), (11, _B)]),
    "recording": ("recording", (), [(0, _I), (1, _G), (2, _T), (3, _I), (4, _I), (5, _T), (8, _B)]),
    "isrc": ("isrc", (), [(2, _T), (1, _I)]),
    "cdtoc": ("cdtoc", (), [(0, _I), (1, _T), (3, _I), (4, _I), (5, _T)]),
    "medium_cdtoc": ("medium_cdtoc", (), [(0, _I), (1, _I), (2, _I)]),
    "artist_credit_name": ("acn", (), [(0, _I), (1, _I), (2, _I), (3, _T), (4, _T)]),
    "artist": ("artist", (), [(0, _I), (1, _G), (2, _T), (3, _T), (10, _I), (11, _I), (13, _T)]),
    "url": ("s_url", (), [(0, _I), (1, _G), (2, _T)]),              # (staged: only those linked kept)
    "l_release_url": ("l_url", (0,), [(2, _I), (0, _I), (1, _I), (3, _I), (6, _I), (7, _T), (8, _T)]),
    "l_release_group_url": ("l_url", (1,), [(2, _I), (0, _I), (1, _I), (3, _I), (6, _I), (7, _T), (8, _T)]),
    "link": ("link", (), [(0, _I), (1, _I), (2, _I), (3, _I), (4, _I), (5, _I), (6, _I), (7, _I), (10, _B)]),
    "link_type": ("link_type", (), [(0, _I), (3, _G), (6, _T)]),
    "release_gid_redirect": ("redirect", (0,), [(0, _G), (1, _I)]),
    "release_group_gid_redirect": ("redirect", (1,), [(0, _G), (1, _I)]),
    "recording_gid_redirect": ("redirect", (2,), [(0, _G), (1, _I)]),
    "artist_gid_redirect": ("redirect", (3,), [(0, _G), (1, _I)]),
}
DATA_TABLES = frozenset(DATA_SPEC)
#: Column count of each data table in schema sequence 31 (checked against the real dump).
_EXPECTED_NCOLS.update({
    "release_country": 5, "release_unknown_country": 4, "area": 14, "iso_3166_1": 2, "l_area_area": 9,
    "release_packaging": 6, "label_type": 6, "artist_type": 6, "release_group_primary_type": 6,
    "release_group_secondary_type": 6, "release_group_secondary_type_join": 3, "language": 7,
    "script": 5, "label": 16, "recording": 9, "isrc": 5, "artist_credit_name": 5, "artist": 19,
    "l_release_group_url": 9, "release_gid_redirect": 3, "release_group_gid_redirect": 3,
    "recording_gid_redirect": 3, "artist_gid_redirect": 3,
})

_DISCOGS_RELEASE_RE = re.compile(r"discogs\.com/(?:[^/]+/)?release/(\d+)")

# --------------------------------------------------------------------------
# PostgreSQL COPY text parsing
# --------------------------------------------------------------------------

_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
                   "v": "\v", "\\": "\\"}
_ESC_RE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|[0-7]{1,3}|.)", re.S)


def _esc_sub(m: re.Match) -> str:
    s = m.group(1)
    if s in _SIMPLE_ESCAPES:
        return _SIMPLE_ESCAPES[s]
    if s[0] == "x" and len(s) > 1:
        return chr(int(s[1:], 16))
    if s[0] in "01234567":
        return chr(int(s, 8))
    return s  # PostgreSQL: any other escaped character stands for itself


def unescape_copy(field: str | None) -> str | None:
    """Decode one COPY text field: ``\\N`` -> None, backslash escapes resolved."""
    if field is None or field == "\\N":
        return None
    if "\\" not in field:
        return field
    return _ESC_RE.sub(_esc_sub, field)


def parse_copy_line(line: bytes | str) -> list[str | None]:
    """Split one COPY text row into decoded fields (None for NULL)."""
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    if line.endswith("\n"):
        line = line[:-1]
    if line.endswith("\r"):
        line = line[:-1]
    return [unescape_copy(f) for f in line.split("\t")]


def parse_pg_array(text: str | None) -> list[str | None] | None:
    """Parse a one-dimensional PostgreSQL array literal (``{1,2,"a b",NULL}``).

    Returns a list of strings (None for NULL elements), or None for a NULL
    array.  Callers convert element types themselves.
    """
    if text is None:
        return None
    text = text.strip()
    if not (text.startswith("{") and text.endswith("}")):
        raise ValueError(f"not an array literal: {text[:40]!r}")
    body = text[1:-1]
    out: list[str | None] = []
    if not body:
        return out
    i, n = 0, len(body)
    while i <= n:
        if i < n and body[i] == '"':
            i += 1
            buf = []
            while i < n and body[i] != '"':
                if body[i] == "\\" and i + 1 < n:
                    i += 1
                buf.append(body[i])
                i += 1
            i += 1  # closing quote
            out.append("".join(buf))
            j = body.find(",", i)
            i = n + 1 if j < 0 else j + 1
        else:
            j = body.find(",", i)
            tok = body[i:] if j < 0 else body[i:j]
            tok = tok.strip()
            out.append(None if tok.upper() == "NULL" else tok)
            i = n + 1 if j < 0 else j + 1
    return out


def _decode_field(b: bytes) -> str | None:
    """Decode one raw COPY field (bytes) like :func:`unescape_copy`."""
    if b == b"\\N":
        return None
    t = b.decode("utf-8", "replace")
    return _ESC_RE.sub(_esc_sub, t) if "\\" in t else t


def _int(v: str | None) -> int | None:
    return None if v is None else int(v)


def normalize_catno(catno: str | None) -> str:
    """Catalogue number key: upper case, letters and digits only."""
    if not catno:
        return ""
    return re.sub(r"[^0-9A-Z]", "", catno.upper())


def normalize_barcode(barcode: str | None) -> str:
    """Barcode key: digits only (empty when none)."""
    return re.sub(r"\D", "", barcode or "")


def pack_lengths(lengths) -> bytes:
    """Pack track lengths (ms, 0 = unknown) as little-endian int32."""
    a = array.array("i", (max(0, min(int(x or 0), 2**31 - 1)) for x in lengths))
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def unpack_lengths(blob: bytes | None) -> list[int]:
    """Inverse of :func:`pack_lengths`."""
    a = array.array("i")
    if blob:
        a.frombytes(blob)
        if sys.byteorder == "big":
            a.byteswap()
    return a.tolist()


def medium_keys(lengths: list[int]) -> tuple[int, int | None, int, int, int]:
    """Lookup keys of a medium: (known, length_sig, total_ms, first_ms, last_ms).

    ``length_sig`` is total // LENGTH_SIG_BUCKET_MS when every length is known,
    :data:`SIG_PARTIAL` when at least MIN_KNOWN_FRACTION are known, else None
    (only findable by disc ID).
    """
    n = len(lengths)
    known = sum(1 for x in lengths if x > 0)
    total = sum(x for x in lengths if x > 0)
    if n and known == n:
        sig = total // LENGTH_SIG_BUCKET_MS
    elif n and known >= MIN_KNOWN_FRACTION * n:
        sig = SIG_PARTIAL
    else:
        sig = None
    first = lengths[0] if n else 0
    last = lengths[-1] if n else 0
    return known, sig, total, first, last


# --------------------------------------------------------------------------
# Index schema
# --------------------------------------------------------------------------

_INDEX_DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE release (
    id INTEGER PRIMARY KEY, gid TEXT NOT NULL, title TEXT,
    artist_credit_name TEXT, release_group_gid TEXT, barcode TEXT,
    status TEXT, medium_count INTEGER, audio_medium_count INTEGER,
    discogs_release_ids TEXT);
CREATE TABLE release_label (release INTEGER, catno TEXT, catno_norm TEXT);
CREATE TABLE medium (
    id INTEGER PRIMARY KEY, release INTEGER NOT NULL, position INTEGER,
    format TEXT, title TEXT, track_count INTEGER, raw_track_count INTEGER,
    is_audio INTEGER, lengths BLOB, known INTEGER, total_ms INTEGER,
    length_sig INTEGER, first_ms INTEGER, last_ms INTEGER);
CREATE TABLE medium_discid (medium INTEGER, discid TEXT);
"""
_INDEX_INDEXES = """
CREATE INDEX medium_lookup ON medium (track_count, length_sig, first_ms, last_ms);
CREATE INDEX medium_release ON medium (release, position);
CREATE INDEX medium_discid_discid ON medium_discid (discid);
CREATE INDEX medium_discid_medium ON medium_discid (medium);
CREATE INDEX release_gid ON release (gid);
CREATE INDEX release_barcode ON release (barcode) WHERE barcode IS NOT NULL AND barcode <> '';
CREATE INDEX release_label_catno ON release_label (catno_norm);
CREATE INDEX release_label_release ON release_label (release);
"""


def create_index_schema(conn: sqlite3.Connection) -> None:
    """Create the (empty) index tables.  Indexes come from :func:`finish_index`."""
    conn.executescript(_INDEX_DDL)


def finish_index(conn: sqlite3.Connection, meta: dict) -> None:
    """Create the lookup indexes, write ``meta`` and ANALYZE."""
    conn.executescript(_INDEX_INDEXES)
    meta = dict(meta)
    meta.setdefault("index_schema_version", str(INDEX_SCHEMA_VERSION))
    meta.setdefault("built_at", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)",
                     [(k, str(v)) for k, v in meta.items()])
    conn.commit()
    conn.execute("ANALYZE")
    conn.commit()


def medium_row(mid: int, release: int, position: int, fmt: str | None,
               title: str | None, lengths: list[int],
               raw_track_count: int | None = None) -> tuple:
    """Build one ``medium`` row (column order of the table) from its lengths."""
    known, sig, total, first, last = medium_keys(lengths)
    n = len(lengths)
    # By format only: a CD whose tracklist was never entered still counts, so
    # a folder cannot be "whole" while one of the release's discs is unknown.
    is_audio = int((fmt or "") not in NON_AUDIO_FORMATS)
    return (mid, release, position, fmt, title or None, n,
            n if raw_track_count is None else raw_track_count, is_audio,
            pack_lengths(lengths), known, total, sig, first, last)


_MEDIUM_INSERT = "INSERT INTO medium VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"

# --------------------------------------------------------------------------
# Builder
# --------------------------------------------------------------------------

_STAGING_DDL = """
CREATE TABLE s_ac (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE s_cdtoc (id INTEGER PRIMARY KEY, discid TEXT);
CREATE TABLE s_lru (release INTEGER, url INTEGER, link INTEGER);
CREATE TABLE s_link (id INTEGER PRIMARY KEY, link_type INTEGER);
CREATE TABLE s_link_type (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE s_medium (id INTEGER PRIMARY KEY, release INTEGER, position INTEGER,
                       format INTEGER, name TEXT, track_count INTEGER);
CREATE TABLE s_mcd (medium INTEGER, cdtoc INTEGER);
CREATE TABLE s_mformat (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE s_release (id INTEGER PRIMARY KEY, gid TEXT, name TEXT, ac INTEGER,
                        rg INTEGER, status INTEGER, barcode TEXT);
CREATE TABLE s_rg (id INTEGER PRIMARY KEY, gid TEXT);
CREATE TABLE s_rl (release INTEGER, catno TEXT);
CREATE TABLE s_rstatus (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE s_url (id INTEGER PRIMARY KEY, discogs_id INTEGER);
CREATE TABLE s_track (medium INTEGER, position INTEGER, length INTEGER, data INTEGER);
"""


def _row_release(f):
    c = _COLS["release"]
    return (int(f[c["id"]]), f[c["gid"]], f[c["name"]], _int(f[c["artist_credit"]]),
            _int(f[c["release_group"]]), _int(f[c["status"]]), f[c["barcode"]])


def _row_medium(f):
    c = _COLS["medium"]
    return (int(f[c["id"]]), int(f[c["release"]]), int(f[c["position"]]),
            _int(f[c["format"]]), f[c["name"]], int(f[c["track_count"]] or 0))


def _row_url(f):
    m = _DISCOGS_RELEASE_RE.search(f[_COLS["url"]["url"]] or "")
    return (int(f[0]), int(m.group(1))) if m else None


def _pick(table, *names, conv=None):
    idx = [_COLS[table][n] for n in names]
    conv = conv or [None] * len(idx)

    def row(f):
        return tuple(f[i] if c is None else c(f[i]) for i, c in zip(idx, conv))
    return row


# table -> (staging table, row function, placeholders)
_STAGE = {
    "artist_credit": ("s_ac", _pick("artist_credit", "id", "name", conv=[int, None])),
    "cdtoc": ("s_cdtoc", _pick("cdtoc", "id", "discid", conv=[int, None])),
    "l_release_url": ("s_lru", _pick("l_release_url", "entity0", "entity1", "link",
                                     conv=[int, int, int])),
    "link": ("s_link", _pick("link", "id", "link_type", conv=[int, int])),
    "link_type": ("s_link_type", _pick("link_type", "id", "name", conv=[int, None])),
    "medium": ("s_medium", _row_medium),
    "medium_cdtoc": ("s_mcd", _pick("medium_cdtoc", "medium", "cdtoc", conv=[int, int])),
    "medium_format": ("s_mformat", _pick("medium_format", "id", "name", conv=[int, None])),
    "release": ("s_release", _row_release),
    "release_group": ("s_rg", _pick("release_group", "id", "gid", conv=[int, None])),
    "release_label": ("s_rl", _pick("release_label", "release", "catalog_number",
                                    conv=[int, None])),
    "release_status": ("s_rstatus", _pick("release_status", "id", "name",
                                          conv=[int, None])),
    "url": ("s_url", _row_url),
}

_BATCH = 50_000
_PROGRESS_EVERY = 2_000_000


class BuildError(RuntimeError):
    """The dump could not be turned into an index (incomplete, wrong format...)."""


class _CountingReader:
    """File wrapper counting the compressed bytes read (for progress %)."""

    def __init__(self, f):
        self.f, self.n = f, 0

    def read(self, size=-1):
        b = self.f.read(size)
        self.n += len(b)
        return b

    def close(self):
        self.f.close()


class _TrackStore:
    """Per-medium track lengths kept in flat arrays (bounded memory).

    Slot ``offset[medium] + position`` holds the length in ms (0 unknown),
    -1 absent, -2 data track.  Needs the medium table first.
    """

    def __init__(self, staging: sqlite3.Connection):
        max_id = staging.execute("SELECT coalesce(max(id), 0) FROM s_medium").fetchone()[0]
        self.offset = array.array("q", [-1]) * (max_id + 1)
        self.count = array.array("i", [0]) * (max_id + 1)
        cum = 0
        for mid, tc in staging.execute("SELECT id, track_count FROM s_medium ORDER BY id"):
            self.offset[mid] = cum
            self.count[mid] = tc
            cum += tc + 1
        self.slots = array.array("i", [-1]) * cum
        self.anomalies = 0

    def put(self, medium: int, position: int, length: int, data: bool) -> None:
        if medium >= len(self.offset) or self.offset[medium] < 0 \
                or not 0 <= position <= self.count[medium]:
            self.anomalies += 1
            return
        self.slots[self.offset[medium] + position] = -2 if data else length

    def lengths(self, medium: int) -> tuple[list[int], int]:
        """Audio lengths (position >= 1, no data tracks) and raw track count."""
        if medium >= len(self.offset) or self.offset[medium] < 0:
            return [], 0
        off, tc = self.offset[medium], self.count[medium]
        vals = self.slots[off + 1: off + tc + 1]
        return [v for v in vals if v >= 0], tc


class _DataWriter:
    """LOC-1: mb_data.sqlite written while the dump streams (DATA_SPEC), finished by finish()."""

    def __init__(self, building: Path, staging: Path):
        import mb_local
        self.mb_local = mb_local
        self.building, self.staging = building, staging
        self.db = sqlite3.connect(building)
        for pragma in ("journal_mode=OFF", "synchronous=OFF", "cache_size=-262144",
                       "temp_store=FILE", "page_size=4096"):
            self.db.execute("PRAGMA " + pragma)
        self.db.executescript(mb_local.DDL)
        self.db.execute("ATTACH DATABASE ? AS s", (str(staging),))
        self.db.execute("PRAGMA s.journal_mode=OFF")
        self.db.execute("PRAGMA s.synchronous=OFF")
        self.db.execute("CREATE TABLE s.s_url (id INTEGER PRIMARY KEY, gid BLOB, url TEXT)")
        self.sql: dict = {}
        self.buf: dict = {}

    def handler(self, table):
        """f(raw fields) storing one COPY row of TABLE, or None when TABLE is not kept."""
        spec = DATA_SPEC.get(table)
        if spec is None:
            return None
        dest, const, cols = spec
        dest = "s.s_url" if dest == "s_url" else dest
        n = len(const) + len(cols)
        verb = "INSERT OR IGNORE" if dest in ("isrc", "acn", "redirect", "enum") else "INSERT OR REPLACE"
        sql = f"{verb} INTO {dest} VALUES ({','.join('?' * n)})"
        buf = self.buf.setdefault(sql, [])

        def conv(p, i, kind):
            if i is None or i >= len(p) or p[i] == b"\\N":
                return None
            if kind == _I:
                return int(p[i])
            if kind == _B:
                return int(p[i][:1] == b"t")
            if kind == _G:
                return bytes.fromhex(p[i].decode("ascii").replace("-", ""))
            return _decode_field(p[i])

        def put(p):
            buf.append(const + tuple(conv(p, i, k) for i, k in cols))
            if len(buf) >= _BATCH:
                self.flush(sql)
        return put

    def flush(self, sql=None):
        for s in ([sql] if sql else list(self.buf)):
            if self.buf.get(s):
                self.db.executemany(s, self.buf[s])
                self.buf[s].clear()
        self.db.commit()

    def finish(self, meta: dict, progress) -> None:
        self.flush()
        t0 = time.monotonic()
        self.db.execute("INSERT INTO url SELECT u.id, u.gid, u.url FROM s.s_url u "
                        "WHERE u.id IN (SELECT url FROM l_url)")
        self.db.commit()
        self.db.execute("DETACH DATABASE s")
        progress(f"  data: urls in {time.monotonic() - t0:.0f}s")
        t0 = time.monotonic()
        self.db.executescript(self.mb_local.INDEXES)
        progress(f"  data: indexes in {time.monotonic() - t0:.0f}s")
        t0 = time.monotonic()
        self.db.executescript(self.mb_local.FINISH)
        progress(f"  data: first release dates in {time.monotonic() - t0:.0f}s")
        meta = {k: v for k, v in meta.items() if k in ("dump_timestamp", "schema_sequence",
                                                       "replication_sequence")}
        meta["data_schema_version"] = str(self.mb_local.DATA_SCHEMA_VERSION)
        meta["built_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", list(meta.items()))
        self.db.commit()
        self.db.execute("ANALYZE")
        self.db.commit()
        self.db.close()

    def close(self):
        try:
            self.db.close()
        except sqlite3.Error:
            pass


def default_data_path() -> Path:
    """LOC-1: the data file beside the default index (mb_local.default_data_path)."""
    return default_index_path().with_name("mb_data.sqlite")


def _md5_file(path: Path, progress) -> str:
    h = hashlib.md5()
    size = path.stat().st_size or 1
    done, last = 0, 0.0
    with open(path, "rb") as f:
        while True:
            b = f.read(8 << 20)
            if not b:
                break
            h.update(b)
            done += len(b)
            now = time.monotonic()
            if now - last > 15:
                progress(f"md5: {100 * done / size:5.1f}%")
                last = now
    return h.hexdigest()


def verify_md5(dump: Path, progress=print) -> bool | None:
    """Check the dump against ``MD5SUMS`` beside it.

    Returns True/False, or None when there is no MD5SUMS entry for it.
    """
    sums = dump.with_name("MD5SUMS")
    if not sums.is_file():
        return None
    want = None
    for line in sums.read_text(errors="replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == dump.name:
            want = parts[0].lower()
    if not want:
        return None
    t0 = time.monotonic()
    got = _md5_file(dump, progress)
    progress(f"md5 {got} ({'OK' if got == want else 'MISMATCH, expected ' + want}) "
             f"in {time.monotonic() - t0:.0f}s")
    return got == want


def _open_tar_stream(dump: Path, decompressor: str):
    """Open the dump as a streaming tar.

    Returns (tarfile, counting reader, cleanup).  ``decompressor``: "python"
    (tarfile ``r|bz2``), a program name (lbzip2/pbzip2/bzip2, run as a
    subprocess so decompression overlaps parsing) or "auto".
    """
    raw = _CountingReader(open(dump, "rb"))
    prog = None
    if decompressor == "auto":
        for cand in ("lbzip2", "pbzip2", "bzip2"):
            if shutil.which(cand):
                prog = cand
                break
    elif decompressor != "python":
        prog = decompressor
    if not prog:
        try:
            tf = tarfile.open(fileobj=raw, mode="r|bz2")
        except BaseException:
            raw.close()
            raise
        return tf, raw, lambda: raw.close()

    proc = subprocess.Popen([prog, "-dc"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=1 << 20)
    feed_err: list[BaseException] = []

    def feed():
        try:
            while True:
                b = raw.read(1 << 20)
                if not b:
                    break
                proc.stdin.write(b)
        except BrokenPipeError:
            pass
        except BaseException as e:  # noqa: BLE001 -- reported by cleanup
            feed_err.append(e)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    th = threading.Thread(target=feed, name="dump-feed", daemon=True)
    th.start()

    def cleanup():
        try:
            proc.stdout.close()
        except OSError:
            pass
        th.join(timeout=5)
        rc = proc.wait()
        raw.close()
        if feed_err:
            raise BuildError(f"reading the dump failed: {feed_err[0]}")
        return rc

    try:
        tf = tarfile.open(fileobj=proc.stdout, mode="r|")
    except BaseException:
        cleanup()
        raise
    tf._tm_proc = proc  # for the return-code check after a full read
    return tf, raw, cleanup


def build_index(dump_path, out_path=None, *, progress=print,
                decompressor: str = "auto", check_md5: bool = True,
                force: bool = False, with_data: bool = False, data_out=None) -> dict:
    """Build the release index from ``mbdump.tar.bz2``.

    Writes to ``<out>.building`` (with a ``<out>.staging`` scratch database
    next to it) and renames it over ``out_path`` only when complete, so an
    interrupted run leaves any previous index untouched; rerunning starts
    over cleanly.  Skips the work (returns ``{"skipped": True}``) when the
    existing index was built from the same dump TIMESTAMP, unless ``force``.

    ``with_data`` (LOC-1): also write ``mb_data.sqlite`` (``data_out``, default beside ``out``;
    mb_local.py) in the same pass, the same way: ``<data>.building`` renamed over it when
    complete. An up-to-date index is rebuilt when the data file is missing or older.

    Returns a stats dict (rows per table, timings, size).
    """
    dump = Path(dump_path).expanduser()
    out = Path(out_path).expanduser() if out_path else default_index_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    if not dump.is_file():
        raise BuildError(f"no dump at {dump}")
    t_start = time.monotonic()
    stats: dict = {"rows": {}, "dump": str(dump), "out": str(out)}

    if check_md5:
        ok = verify_md5(dump, progress)
        if ok is False:
            raise BuildError("md5 mismatch: the dump is incomplete or damaged "
                             "(wait for the download to finish, or re-download)")
        stats["md5_verified"] = ok

    building = out.with_name(out.name + ".building")
    staging_path = out.with_name(out.name + ".staging")
    data_path = (Path(data_out).expanduser() if data_out else out.with_name("mb_data.sqlite")) \
        if with_data else None
    if data_path:
        data_path.parent.mkdir(parents=True, exist_ok=True)
    data_building = data_path.with_name(data_path.name + ".building") if data_path else None
    data_staging = data_path.with_name(data_path.name + ".staging") if data_path else None
    for p in [building, staging_path] + ([data_building, data_staging] if data_path else []):
        for suffix in ("", "-journal", "-wal", "-shm"):
            q = Path(str(p) + suffix)
            if q.exists():
                q.unlink()

    staging = sqlite3.connect(staging_path)
    for pragma in ("journal_mode=OFF", "synchronous=OFF", "cache_size=-262144",
                   "temp_store=FILE"):
        staging.execute("PRAGMA " + pragma)
    staging.executescript(_STAGING_DDL)
    data = _DataWriter(data_building, data_staging) if data_path else None
    wanted = REQUIRED_TABLES | (DATA_TABLES if data else frozenset())

    def run() -> dict | None:
        meta: dict = {}
        seen: set[str] = set()
        tracks: _TrackStore | None = None
        tracks_staged = 0
        dump_size = dump.stat().st_size or 1
        cleanup = lambda: None  # noqa: E731
        raw = None

        def pct() -> str:
            return f"{100 * raw.n / dump_size:5.1f}%"

        try:
            tf, raw, cleanup = _open_tar_stream(dump, decompressor)
            for member in tf:
                base = member.name.rsplit("/", 1)[-1]
                if member.isfile() and base in ("TIMESTAMP", "SCHEMA_SEQUENCE",
                                                "REPLICATION_SEQUENCE"):
                    val = tf.extractfile(member).read().decode("utf-8", "replace").strip()
                    meta[{"TIMESTAMP": "dump_timestamp",
                          "SCHEMA_SEQUENCE": "schema_sequence",
                          "REPLICATION_SEQUENCE": "replication_sequence"}[base]] = val
                    if base == "TIMESTAMP" and not force and out.is_file():
                        old = _read_meta(out)
                        old_data = _read_meta(data_path) if data_path else {}
                        if old.get("dump_timestamp") == val and \
                                old.get("index_schema_version") == str(INDEX_SCHEMA_VERSION) and (
                                    not data_path or (old_data.get("dump_timestamp") == val and
                                                      old_data.get("data_schema_version") ==
                                                      str(_data_version()))):
                            progress(f"index at {out} is already built from this dump "
                                     f"({val}); use --force to rebuild")
                            staging.close()
                            staging_path.unlink(missing_ok=True)
                            if data:
                                data.close()
                                data_building.unlink(missing_ok=True)
                                data_staging.unlink(missing_ok=True)
                            return {"skipped": True, **stats}
                    continue
                if not member.isfile() or not member.name.startswith("mbdump/") \
                        or base not in wanted:
                    continue
                t0 = time.monotonic()
                progress(f"[{pct()}] table {base} ({member.size / 1e6:,.0f} MB uncompressed)")
                f = tf.extractfile(member)
                rows = 0
                ncols_checked = False
                keep = data.handler(base) if data else None
                if base not in REQUIRED_TABLES:              # (LOC-1: a table of the data file only)
                    for line in f:
                        p = line.rstrip(b"\n").split(b"\t")
                        if not ncols_checked:
                            _check_ncols(base, len(p), progress)
                            ncols_checked = True
                        keep(p)
                        rows += 1
                        if rows % _PROGRESS_EVERY == 0:
                            progress(f"[{pct()}]   {base}: {rows:,} rows")
                    data.flush()
                elif base == "track":
                    if tracks is None and "medium" in seen:
                        tracks = _TrackStore(staging)
                    c = _COLS["track"]
                    im, ip, il, idt = c["medium"], c["position"], c["length"], c["is_data_track"]
                    buf = []
                    for line in f:
                        p = line.rstrip(b"\n").split(b"\t")
                        if not ncols_checked:
                            _check_ncols(base, len(p), progress)
                            ncols_checked = True
                        ln = p[il]
                        length = 0 if ln == b"\\N" else int(ln)
                        is_data = len(p) > idt and p[idt][:1] == b"t"
                        if keep:
                            keep(p)
                        if tracks is not None:
                            tracks.put(int(p[im]), int(p[ip]), length, is_data)
                        else:
                            buf.append((int(p[im]), int(p[ip]), length, int(is_data)))
                            if len(buf) >= _BATCH:
                                staging.executemany("INSERT INTO s_track VALUES (?,?,?,?)", buf)
                                tracks_staged += len(buf)
                                buf.clear()
                        rows += 1
                        if rows % _PROGRESS_EVERY == 0:
                            progress(f"[{pct()}]   track: {rows:,} rows")
                    if buf:
                        staging.executemany("INSERT INTO s_track VALUES (?,?,?,?)", buf)
                        tracks_staged += len(buf)
                    staging.commit()
                else:
                    stable, conv = _STAGE[base]
                    need = sorted(set(_COLS[base].values()))
                    prefilter = b"discogs.com" if base == "url" else None
                    buf = []
                    sql = None
                    for line in f:
                        rows += 1
                        if prefilter is not None and prefilter not in line:
                            if keep:
                                keep(line.rstrip(b"\n").split(b"\t"))
                            continue
                        p = line.rstrip(b"\n").split(b"\t")
                        if not ncols_checked:
                            _check_ncols(base, len(p), progress)
                            ncols_checked = True
                        if keep:
                            keep(p)
                        fields = [None] * len(p)
                        for i in need:
                            fields[i] = _decode_field(p[i])
                        r = conv(fields)
                        if r is None:
                            continue
                        if sql is None:
                            sql = f"INSERT OR REPLACE INTO {stable} VALUES ({','.join('?' * len(r))})"
                        buf.append(r)
                        if len(buf) >= _BATCH:
                            staging.executemany(sql, buf)
                            buf.clear()
                        if rows % _PROGRESS_EVERY == 0:
                            progress(f"[{pct()}]   {base}: {rows:,} rows")
                    if buf:
                        staging.executemany(sql, buf)
                    staging.commit()
                    if data:
                        data.flush()
                seen.add(base)
                stats["rows"][base] = rows
                progress(f"[{pct()}]   {base}: {rows:,} rows in {time.monotonic() - t0:.0f}s")
            proc = getattr(tf, "_tm_proc", None)
            # Read to the very end so a dump cut exactly between two members
            # is noticed (tarfile treats a missing header as end of archive).
            while tf.fileobj.read(1 << 20):
                pass
            cmp_ = getattr(tf.fileobj, "cmp", None)
            if proc is None and cmp_ is not None and not getattr(cmp_, "eof", True):
                raise BuildError("the dump ended early: the bz2 stream is incomplete")
            tf.close()
            rc = cleanup()
            cleanup = lambda: None  # noqa: E731
            if proc is not None and rc not in (0, None):
                raise BuildError(f"decompressor exited with status {rc}: dump damaged/incomplete")
        except (tarfile.ReadError, EOFError, OSError) as e:
            raise BuildError(f"the dump ended early or is damaged: {e}") from e
        finally:
            try:
                cleanup()
            except Exception:  # noqa: BLE001
                pass

        missing = wanted - seen
        if missing:
            staging.close()
            raise BuildError("dump is missing tables: " + ", ".join(sorted(missing)))
        stats["read_seconds"] = round(time.monotonic() - t_start, 1)

        if tracks is None:
            tracks = _TrackStore(staging)
        if tracks_staged:
            progress(f"replaying {tracks_staged:,} staged track rows")
            for m, pos, ln, d in staging.execute("SELECT * FROM s_track"):
                tracks.put(m, pos, ln, bool(d))
        stats["track_anomalies"] = tracks.anomalies

        t1 = time.monotonic()
        progress("writing index")
        _write_index(staging, staging_path, building, tracks, meta, progress, stats)
        del tracks
        staging.close()
        if data:
            progress("writing data (LOC-1)")
            data.finish(meta, progress)
        os.replace(building, out)
        if data:
            os.replace(data_building, data_path)
            data_staging.unlink(missing_ok=True)
            stats["data_out"] = str(data_path)
            stats["data_size_bytes"] = data_path.stat().st_size
        stats["write_seconds"] = round(time.monotonic() - t1, 1)
        stats["meta"] = meta
        return None

    try:
        skipped = run()
    except BaseException:
        try:
            staging.close()
        except sqlite3.Error:
            pass
        if data:
            data.close()
        for p in [building, staging_path] + ([data_building, data_staging] if data_path else []):
            Path(p).unlink(missing_ok=True)
        raise
    if skipped is not None:
        return skipped
    try:
        staging_path.unlink()
    except OSError:
        pass
    stats["total_seconds"] = round(time.monotonic() - t_start, 1)
    stats["size_bytes"] = out.stat().st_size
    progress(f"done: {out} {stats['size_bytes'] / 1e6:,.0f} MB in "
             f"{stats['total_seconds']:.0f}s (read {stats['read_seconds']:.0f}s, "
             f"write {stats['write_seconds']:.0f}s)")
    return stats


def _data_version() -> int:
    import mb_local
    return mb_local.DATA_SCHEMA_VERSION


def _check_ncols(table: str, n: int, progress) -> None:
    need = max(list(_COLS.get(table, {}).values())
               + [i for i, _k in DATA_SPEC.get(table, ("", (), []))[2] if i is not None]) + 1
    if table == "track":
        need = _COLS["track"]["length"] + 1  # is_data_track is optional
    if n < need:
        raise BuildError(f"table {table} has {n} columns, need at least {need}: "
                         "unsupported dump schema")
    if n != _EXPECTED_NCOLS[table]:
        progress(f"warning: table {table} has {n} columns (schema 31 has "
                 f"{_EXPECTED_NCOLS[table]}); check the column positions")


def _read_meta(path: Path) -> dict:
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return dict(c.execute("SELECT key, value FROM meta"))
        finally:
            c.close()
    except sqlite3.Error:
        return {}


def _write_index(staging, staging_path, building, tracks, meta, progress, stats):
    out = sqlite3.connect(building)
    try:
        _write_index_into(out, staging, staging_path, tracks, meta, progress, stats)
    finally:
        out.close()


def _write_index_into(out, staging, staging_path, tracks, meta, progress, stats):
    for pragma in ("journal_mode=OFF", "synchronous=OFF", "cache_size=-262144",
                   "temp_store=FILE", "page_size=4096"):
        out.execute("PRAGMA " + pragma)
    create_index_schema(out)
    fmt = dict(staging.execute("SELECT id, name FROM s_mformat"))

    t0 = time.monotonic()
    buf, n = [], 0
    for mid, rel, pos, fid, name, _tc in staging.execute(
            "SELECT id, release, position, format, name, track_count FROM s_medium ORDER BY id"):
        lengths, raw_tc = tracks.lengths(mid)
        buf.append(medium_row(mid, rel, pos, fmt.get(fid), name, lengths, raw_tc))
        n += 1
        if len(buf) >= _BATCH:
            out.executemany(_MEDIUM_INSERT, buf)
            buf.clear()
        if n % _PROGRESS_EVERY == 0:
            progress(f"  medium: {n:,}")
    if buf:
        out.executemany(_MEDIUM_INSERT, buf)
    out.commit()
    stats["media"] = n
    progress(f"  medium: {n:,} rows in {time.monotonic() - t0:.0f}s")

    out.execute("CREATE INDEX medium_release ON medium (release, position)")
    out.execute("ATTACH DATABASE ? AS s", (str(staging_path),))
    staging.commit()

    t0 = time.monotonic()
    out.execute("INSERT INTO medium_discid SELECT mc.medium, c.discid "
                "FROM s.s_mcd mc JOIN s.s_cdtoc c ON c.id = mc.cdtoc")
    out.commit()
    progress(f"  medium_discid in {time.monotonic() - t0:.0f}s")

    t0 = time.monotonic()
    # Discogs ids: url rows already filtered to discogs release URLs; also
    # require the link type to be "discogs" when it is known.
    out.executescript("""
        CREATE TEMP TABLE dg AS
          SELECT l.release AS release,
                 group_concat(DISTINCT u.discogs_id) AS ids
            FROM s.s_lru l
            JOIN s.s_url u ON u.id = l.url
            LEFT JOIN s.s_link k ON k.id = l.link
            LEFT JOIN s.s_link_type t ON t.id = k.link_type
           WHERE t.name IS NULL OR t.name = 'discogs'
           GROUP BY l.release;
        CREATE INDEX temp.dg_release ON dg (release);
        CREATE TEMP TABLE mc AS
          SELECT release, count(*) AS n, sum(is_audio) AS a
            FROM medium GROUP BY release;
        CREATE INDEX temp.mc_release ON mc (release);
    """)
    out.execute("""
        INSERT INTO release
        SELECT r.id, r.gid, r.name, ac.name, rg.gid, r.barcode, st.name,
               coalesce(mc.n, 0), coalesce(mc.a, 0), dg.ids
          FROM s.s_release r
          LEFT JOIN s.s_ac ac ON ac.id = r.ac
          LEFT JOIN s.s_rg rg ON rg.id = r.rg
          LEFT JOIN s.s_rstatus st ON st.id = r.status
          LEFT JOIN temp.mc mc ON mc.release = r.id
          LEFT JOIN temp.dg dg ON dg.release = r.id
         ORDER BY r.id""")
    out.commit()
    progress(f"  release in {time.monotonic() - t0:.0f}s")

    out.create_function("norm_catno", 1, normalize_catno, deterministic=True)
    out.execute("INSERT INTO release_label SELECT release, catno, norm_catno(catno) "
                "FROM s.s_rl WHERE catno IS NOT NULL AND catno <> ''")
    out.commit()
    out.execute("DROP TABLE temp.dg")
    out.execute("DROP TABLE temp.mc")
    out.commit()
    out.execute("DETACH DATABASE s")

    t0 = time.monotonic()
    out.execute("DROP INDEX medium_release")  # recreated by finish_index
    meta = dict(meta)
    meta["dump_path"] = stats["dump"]
    if stats.get("md5_verified"):
        meta["dump_md5_verified"] = "1"
    finish_index(out, meta)
    progress(f"  indexes in {time.monotonic() - t0:.0f}s")


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------

def open_index(path=None) -> sqlite3.Connection | None:
    """Open the index read-only; None when absent, unreadable or of another version.

    The connection is for the calling thread (sqlite3 default); open one per
    worker thread -- opening is cheap.
    """
    p = Path(path).expanduser() if path else default_index_path()
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only=1")
        conn.execute("PRAGMA mmap_size=268435456")
        conn.execute("PRAGMA cache_size=-65536")
        row = conn.execute("SELECT value FROM meta WHERE key='index_schema_version'").fetchone()
    except sqlite3.Error:
        return None
    if not row or row[0] != str(INDEX_SCHEMA_VERSION):
        conn.close()
        return None
    return conn


def index_meta(conn: sqlite3.Connection) -> dict:
    """The index's meta table (dump timestamp, schema, build time...)."""
    return dict(conn.execute("SELECT key, value FROM meta"))


# Real rips and database entries differ by more than a fixed few seconds: a track's length may be
# off by up to REL_TOL of itself (a database entry timed from another source, an LP's run-out),
# while the disc as a whole must agree within TOTAL_REL_TOL.
REL_TOL = 0.03
TOTAL_REL_TOL = 0.015
SHORT_TRACK_TOL_MS = 5_000       # (a short track - a spoken intro, a segue - timed seconds apart)


def _track_tol(tol_ms: int, ref: int, n: int = 4) -> int:
    if n < 4:
        return tol_ms                    # (a disc of 1-3 tracks: only the fixed tolerance)
    return max(tol_ms, int(REL_TOL * ref), SHORT_TRACK_TOL_MS if ref < 180_000 else 0)


def _compare(query: list[int], ref: list[int], tol_ms: int):
    """Compare lengths: (ok, known_compared, sum_abs_delta, max_delta). Each track within
    max(tol_ms, REL_TOL of it); the known tracks together within TOTAL_REL_TOL of their total
    (or tol_ms per track, whichever is larger)."""
    if len(query) != len(ref):
        return False, 0, 0, 0
    compared = total = worst = ref_total = outliers = 0
    for q, r in zip(query, ref):
        if q <= 0 or r <= 0:
            continue
        d = abs(q - r)
        if d > _track_tol(tol_ms, r, len(query)):
            # (one track of a disc of four or more may be further off - up to a tenth of itself -
            # when the disc as a whole agrees: one timing taken from another source)
            outliers += 1
            if outliers > 1 or len(query) < 4 or d > max(tol_ms, r // 10):
                return False, compared, total, d
        compared += 1
        total += d
        ref_total += r
        worst = max(worst, d)
    if compared and total > max(TOTAL_REL_TOL * ref_total if len(query) >= 4 else 0, tol_ms * compared):
        return False, compared, total, worst
    return True, compared, total, worst


def _known_enough(compared: int, n: int) -> bool:
    return n > 0 and compared >= MIN_KNOWN_FRACTION * n


def media_for_disc(conn: sqlite3.Connection, lengths_ms: list[int],
                   tol_ms: int = DEFAULT_TOL_MS, discid: str | None = None,
                   loose: bool = False) -> list[dict]:
    """Media matching one disc of a folder.

    ``lengths_ms``: the disc's audio tracks in order (0 = unknown).  A medium
    matches when its audio track count equals ``len(lengths_ms)``, every
    length known on both sides is within ``tol_ms`` and at least
    MIN_KNOWN_FRACTION of the tracks were compared.  A ``discid`` hit matches
    regardless of lengths and comes first.

    ``loose``: when no medium of the files' track count matches, the media the
    files ALIGN with - one track fewer (a file too many: a hidden track after
    the last, the pregap split off before the first) or one more (a track the
    files lack, anywhere) - each with ``aligned`` ({"extra": the file's index}
    or {"missing": the medium's track number}); they come after every exact hit.

    Returns dicts ``{medium, release, position, discid_match, compared,
    mean_delta_ms, max_delta_ms, track_count}`` sorted best first (disc-ID
    hits, then mean length delta).
    """
    q = [int(x or 0) for x in lengths_ms]
    n = len(q)
    found: dict[int, dict] = {}

    if discid:
        for mid, rel, pos, blob, tc in conn.execute(
                "SELECT m.id, m.release, m.position, m.lengths, m.track_count "
                "FROM medium_discid d JOIN medium m ON m.id = d.medium "
                "WHERE d.discid = ?", (discid,)):
            ok, cmp_, tot, worst = _compare(q, unpack_lengths(blob), tol_ms)
            found[mid] = {"medium": mid, "release": rel, "position": pos,
                          "discid_match": True, "compared": cmp_ if ok else 0,
                          "mean_delta_ms": (tot / cmp_) if ok and cmp_ else None,
                          "max_delta_ms": worst if ok else None, "track_count": tc}

    if n == 0:
        return list(found.values())
    known_q = [x for x in q if x > 0]
    if not _known_enough(len(known_q), n):
        return sorted(found.values(), key=_media_key)

    first, last = q[0], q[-1]
    if first <= 0 and last <= 0:
        # Neither the total nor the end lengths are usable as a key: a scan
        # would read every medium with this track count.  Disc ID only.
        return sorted(found.values(), key=_media_key)
    rows = []
    if len(known_q) == n:
        total = sum(q)
        span = max(n * tol_ms, int(TOTAL_REL_TOL * total) if n >= 4 else 0)
        lo = (total - span) // LENGTH_SIG_BUCKET_MS
        hi = (total + span) // LENGTH_SIG_BUCKET_MS
        tf, tl = (max(_track_tol(tol_ms, v, n), v // 10 if n >= 4 else 0) for v in (first, last))   # (the outlier may be first or last)
        rows += conn.execute(
            "SELECT id, release, position, lengths FROM medium "
            "WHERE track_count = ? AND length_sig BETWEEN ? AND ? "
            "AND first_ms BETWEEN ? AND ? AND last_ms BETWEEN ? AND ?",
            (n, max(lo, 0), hi, first - tf, first + tf,
             last - tl, last + tl)).fetchall()
        sig_partial_firstlast = (first, last)
    else:
        # The query itself has gaps: the total is unknown, so scan every
        # fully known medium of this track count, filtered on first/last.
        conds, args = ["track_count = ?", "length_sig >= 0"], [n]
        for col, v in (("first_ms", first), ("last_ms", last)):
            if v > 0:
                conds.append(f"{col} BETWEEN ? AND ?")
                args += [v - _track_tol(tol_ms, v, n), v + _track_tol(tol_ms, v, n)]
        rows += conn.execute("SELECT id, release, position, lengths FROM medium WHERE "
                             + " AND ".join(conds), args).fetchall()
        sig_partial_firstlast = (first, last)
    # Media with a few unknown lengths.
    conds, args = ["track_count = ?", "length_sig = ?"], [n, SIG_PARTIAL]
    for col, v in zip(("first_ms", "last_ms"), sig_partial_firstlast):
        if v > 0:
            conds.append(f"({col} = 0 OR {col} BETWEEN ? AND ?)")
            args += [v - _track_tol(tol_ms, v, n), v + _track_tol(tol_ms, v, n)]
    rows += conn.execute("SELECT id, release, position, lengths FROM medium WHERE "
                         + " AND ".join(conds), args).fetchall()

    for mid, rel, pos, blob in rows:
        if mid in found and found[mid]["compared"]:
            continue
        ok, cmp_, tot, worst = _compare(q, unpack_lengths(blob), tol_ms)
        if not ok or not _known_enough(cmp_, n):
            continue
        hit = found.get(mid)
        found[mid] = {"medium": mid, "release": rel, "position": pos,
                      "discid_match": bool(hit), "compared": cmp_,
                      "mean_delta_ms": tot / cmp_, "max_delta_ms": worst,
                      "track_count": n}
    if loose and not any(m["compared"] for m in found.values()):
        for m in _aligned_media(conn, q, tol_ms, set(found)):
            found[m["medium"]] = m
    return sorted(found.values(), key=_media_key)


def _media_key(m: dict):
    d = m["mean_delta_ms"]
    return (not m["discid_match"], bool(m.get("aligned")), d is None, d or 0.0, m["release"], m["position"])


# A disc's files and a medium's tracks aligned rather than counted (media_for_disc(loose=True)):
# a file the medium does not list (a hidden track after the last, the pregap of track 1 split
# off) or a track of it the files lack (a bonus track left out, one in the middle) - one, never
# more, and only on media of ALIGN_MIN_TRACKS tracks or more, where the others still prove it.
ALIGN_MIN_TRACKS = 4
ALIGN_MAX_MISSING_MS = 20 * 60_000     # (the longest track a disc's files may lack)


def _align_missing(q: list[int], ref: list[int], tol_ms: int):
    """REF (one track more than Q) with one of its tracks taken out, compared with Q: (ok,
    compared, sum_delta, worst, k: REF's 0-based track the files lack) for the closest such k."""
    n = len(q)

    def near(a, b):
        return a <= 0 or b <= 0 or abs(a - b) <= max(_track_tol(tol_ms, b, n + 1), b // 10)
    p = 0
    while p < n and near(q[p], ref[p]):
        p += 1
    s = 0
    while s < n and near(q[n - 1 - s], ref[n - s]):
        s += 1
    best = None
    for k in range(max(0, n - s), min(n, p) + 1):
        ok, cmp_, tot, worst = _compare(q, ref[:k] + ref[k + 1:], tol_ms)
        if ok and (best is None or tot < best[2]):
            best = (ok, cmp_, tot, worst, k)
    return best or (False, 0, 0, 0, -1)


def _aligned_media(conn, q: list[int], tol_ms: int, skip: set) -> list[dict]:
    """media_for_disc's aligned hits: media of one track fewer than the files (a file too many:
    the first or the last) or of one more (a track the files lack, anywhere). By lengths only,
    every length of the files known; the media in SKIP are left out."""
    n = len(q)
    out = []
    if n < ALIGN_MIN_TRACKS - 1 or any(x <= 0 for x in q):
        return out
    if n - 1 >= ALIGN_MIN_TRACKS:
        for idx, rest in ((n - 1, q[:-1]), (0, q[1:])):          # (a hidden track; a pregap split off)
            for m in media_for_disc(conn, rest, tol_ms):
                if m["medium"] in skip or m["discid_match"]:
                    continue
                skip.add(m["medium"])
                out.append(dict(m, aligned={"extra": idx}, track_count=n - 1))
    if n + 1 < ALIGN_MIN_TRACKS:
        return out
    total = sum(q)
    span = max(n * tol_ms, int(TOTAL_REL_TOL * total)) + LENGTH_SIG_BUCKET_MS
    lo, hi = max(0, (total - span) // LENGTH_SIG_BUCKET_MS), (total + ALIGN_MAX_MISSING_MS) // LENGTH_SIG_BUCKET_MS
    tf, tl = (_track_tol(tol_ms, v, n + 1) for v in (q[0], q[-1]))
    half = LENGTH_SIG_BUCKET_MS // 2
    rows = []
    # (the track missing is the last: the first agrees, and the medium's total less its last
    # track is the files'; the first: the same from the other end; one between: both ends agree)
    rows += conn.execute(
        "SELECT id, release, position, lengths FROM medium WHERE track_count = ? AND length_sig BETWEEN ? AND ? "
        "AND first_ms BETWEEN ? AND ? AND abs(length_sig * ? + ? - last_ms - ?) <= ?",
        (n + 1, lo, hi, q[0] - tf, q[0] + tf, LENGTH_SIG_BUCKET_MS, half, total, span)).fetchall()
    rows += conn.execute(
        "SELECT id, release, position, lengths FROM medium WHERE track_count = ? AND length_sig BETWEEN ? AND ? "
        "AND last_ms BETWEEN ? AND ? AND abs(length_sig * ? + ? - first_ms - ?) <= ?",
        (n + 1, lo, hi, q[-1] - tl, q[-1] + tl, LENGTH_SIG_BUCKET_MS, half, total, span)).fetchall()
    rows += conn.execute(
        "SELECT id, release, position, lengths FROM medium WHERE track_count = ? AND length_sig BETWEEN ? AND ? "
        "AND first_ms BETWEEN ? AND ? AND last_ms BETWEEN ? AND ?",
        (n + 1, lo, hi, q[0] - tf, q[0] + tf, q[-1] - tl, q[-1] + tl)).fetchall()
    for mid, rel, pos, blob in rows:
        if mid in skip:
            continue
        skip.add(mid)
        ok, cmp_, tot, worst, k = _align_missing(q, unpack_lengths(blob), tol_ms)
        if not ok or not _known_enough(cmp_, n):
            continue
        out.append({"medium": mid, "release": rel, "position": pos, "discid_match": False, "compared": cmp_,
                    "mean_delta_ms": tot / cmp_, "max_delta_ms": worst, "track_count": n + 1,
                    "aligned": {"missing": k + 1}})
    return out


def _best_chain(entries):
    """Order-consistent assignment: entries (disc_index, position, delta_sum,
    compared, discid) sorted by disc_index; returns the chain with strictly
    increasing positions maximising (count, disc-ID hits, -delta)."""
    m = len(entries)
    best = [None] * m  # (count, discids, -delta, prev)
    for j, (i, pos, dsum, _c, did) in enumerate(entries):
        cand = (1, int(did), -dsum, -1)
        for k in range(j):
            ik, pk = entries[k][0], entries[k][1]
            if ik < i and pk < pos:
                b = best[k]
                c = (b[0] + 1, b[1] + int(did), b[2] - dsum, k)
                if c[:3] > cand[:3]:
                    cand = c
        best[j] = cand
    j = max(range(m), key=lambda x: best[x][:3])
    chain = []
    while j >= 0:
        chain.append(entries[j])
        j = best[j][3]
    chain.reverse()
    return chain


def releases_for_discs(conn: sqlite3.Connection, discs: list[list[int]],
                       discids: list[str | None] | None = None,
                       tol_ms: int = DEFAULT_TOL_MS,
                       partial_limit: int = DEFAULT_PARTIAL_LIMIT) -> list[dict]:
    """Rank releases holding a folder's discs.

    ``discs``: the folder's discs in folder order (flatten folders holding
    several discs), each a list of track lengths in ms.  ``discids``: an
    optional parallel list of MusicBrainz disc IDs (None where unknown).

    Each release's folder discs are mapped to its medium positions keeping
    folder order (positions strictly increase).  Kinds:

    * ``whole``  -- every folder disc matched and every AUDIO medium of the
      release is covered (video/data media ignored);
    * ``slice``  -- every folder disc matched, onto a contiguous run of the
      release's audio media (e.g. discs 6-10 of 11);
    * ``partial`` -- otherwise (some folder discs matched).

    Returns dicts ``{release, gid, title, kind, matched, folder_discs,
    audio_media, mapping (list of (folder_index, position)), positions,
    discid_hits, score_ms (mean abs track delta), covers_release}`` ranked by
    kind, discs matched, disc-ID hits, score.  All whole/slice candidates and
    the best ``partial_limit`` partial ones are returned.
    """
    n = len(discs)
    if n == 0:
        return []
    discids = list(discids or []) + [None] * (n - len(discids or []))
    per_release: dict[int, list] = {}
    cache: dict = {}
    for i, disc in enumerate(discs):
        key = (tuple(disc), discids[i])
        if key not in cache:
            cache[key] = media_for_disc(conn, disc, tol_ms, discids[i])
        for m in cache[key]:
            dsum = (m["mean_delta_ms"] or 0.0) * m["compared"]
            per_release.setdefault(m["release"], []).append(
                (i, m["position"], dsum, m["compared"], m["discid_match"]))

    rels = list(per_release)
    info: dict[int, tuple] = {}
    for k in range(0, len(rels), 900):
        chunk = rels[k:k + 900]
        for rid, gid, title, am in conn.execute(
                "SELECT id, gid, title, audio_medium_count FROM release WHERE id IN (%s)"
                % ",".join("?" * len(chunk)), chunk):
            info[rid] = (gid, title, am or 0)

    # Audio positions of the releases that may be whole/slice/covered, batched.
    chains = {}
    want = []
    for rid, entries in per_release.items():
        entries.sort(key=lambda e: (e[0], e[1]))
        chains[rid] = _best_chain(entries) if len(entries) > 1 else entries
        audio_n = info.get(rid, (None, None, 0))[2]
        if len(chains[rid]) == n or len(chains[rid]) >= audio_n:
            want.append(rid)
    audio_positions: dict[int, list[int]] = {rid: [] for rid in want}
    for k in range(0, len(want), 900):
        chunk = want[k:k + 900]
        for rid, pos in conn.execute(
                "SELECT release, position FROM medium WHERE is_audio = 1 AND release IN (%s) "
                "ORDER BY release, position" % ",".join("?" * len(chunk)), chunk):
            audio_positions[rid].append(pos)

    out = []
    for rid, entries in per_release.items():
        chain = chains[rid]
        matched = len(chain)
        gid, title, audio_n = info.get(rid, (None, None, 0))
        positions = [e[1] for e in chain]
        kind = KIND_PARTIAL
        covers = False
        if rid in audio_positions:
            audio_pos = audio_positions[rid]
            pset = set(positions)
            covers = bool(audio_pos) and pset.issuperset(audio_pos)
            if matched == n:
                if covers:
                    kind = KIND_WHOLE
                else:
                    idx = [audio_pos.index(p) for p in positions if p in audio_pos]
                    if len(idx) == matched and idx == list(range(idx[0], idx[0] + matched)):
                        kind = KIND_SLICE
        compared = sum(e[3] for e in chain)
        score = (sum(e[2] for e in chain) / compared) if compared else None
        out.append({"release": rid, "gid": gid, "title": title, "kind": kind,
                    "matched": matched, "folder_discs": n, "audio_media": audio_n,
                    "mapping": [(e[0], e[1]) for e in chain], "positions": positions,
                    "discid_hits": sum(1 for e in chain if e[4]),
                    "score_ms": score, "covers_release": covers})
    out.sort(key=lambda r: (_KIND_RANK[r["kind"]], -r["matched"], -r["discid_hits"],
                            r["score_ms"] if r["score_ms"] is not None else 1e12,
                            r["release"]))
    keep, partial = [], 0
    for r in out:
        if r["kind"] == KIND_PARTIAL:
            partial += 1
            if partial > partial_limit:
                continue
        keep.append(r)
    return keep


def release_info(conn: sqlite3.Connection, release_id: int) -> dict | None:
    """Everything the index knows about one release (None when unknown).

    ``{id, gid, title, artist, release_group_gid, barcode, status,
    medium_count, audio_medium_count, catnos, discogs_ids, media}`` where each
    medium is ``{id, position, format, title, track_count, is_audio,
    total_ms (None if any length unknown), lengths_ms, discids}``.
    """
    row = conn.execute(
        "SELECT id, gid, title, artist_credit_name, release_group_gid, barcode, status, "
        "medium_count, audio_medium_count, discogs_release_ids FROM release WHERE id = ?",
        (release_id,)).fetchone()
    if not row:
        return None
    keys = ("id", "gid", "title", "artist", "release_group_gid", "barcode", "status",
            "medium_count", "audio_medium_count")
    info = dict(zip(keys, row[:9]))
    info["discogs_ids"] = [int(x) for x in (row[9] or "").split(",") if x]
    info["catnos"] = [r[0] for r in conn.execute(
        "SELECT DISTINCT catno FROM release_label WHERE release = ?", (release_id,))]
    media = []
    for mid, pos, fmt, title, tc, aud, blob, known, total in conn.execute(
            "SELECT id, position, format, title, track_count, is_audio, lengths, known, "
            "total_ms FROM medium WHERE release = ? ORDER BY position", (release_id,)):
        media.append({"id": mid, "position": pos, "format": fmt, "title": title,
                      "track_count": tc, "is_audio": bool(aud),
                      "total_ms": total if known == tc else None,
                      "lengths_ms": unpack_lengths(blob),
                      "discids": [r[0] for r in conn.execute(
                          "SELECT discid FROM medium_discid WHERE medium = ?", (mid,))]})
    info["media"] = media
    return info


def release_id_for_gid(conn: sqlite3.Connection, gid: str) -> int | None:
    """Internal release id for a MusicBrainz release MBID."""
    row = conn.execute("SELECT id FROM release WHERE gid = ?", (gid.lower(),)).fetchone()
    return row[0] if row else None


def releases_by_barcode(conn: sqlite3.Connection, barcode: str) -> list[int]:
    """Release ids with this barcode (UPC-A/EAN-13 leading-zero variants too)."""
    d = normalize_barcode(barcode)
    if not d:
        return []
    variants = {d, d.lstrip("0"), "0" + d}
    variants.discard("")
    return [r[0] for r in conn.execute(
        "SELECT id FROM release WHERE barcode IN (%s) ORDER BY id"
        % ",".join("?" * len(variants)), sorted(variants))]


def releases_by_catno(conn: sqlite3.Connection, catno: str) -> list[int]:
    """Release ids with this catalogue number (compared by :func:`normalize_catno`)."""
    key = normalize_catno(catno)
    if not key:
        return []
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT release FROM release_label WHERE catno_norm = ? ORDER BY release",
        (key,))]


def _assign(options: dict) -> dict:
    """A maximum assignment of discs to positions: ``options`` {disc index: [positions, best
    first]}; returns {disc index: position}, each position used once (augmenting paths; the
    discs taken in their order and each one's best position first, so a disc fitting several
    positions alike - a box of discs of one length - keeps the folders' order)."""
    owner: dict = {}

    def place(i, seen):
        for p in options[i]:                          # (a free position first: nothing moved)
            if p not in owner and p not in seen:
                seen.add(p)
                owner[p] = i
                return True
        for p in options[i]:
            if p in seen:
                continue
            seen.add(p)
            if p not in owner or place(owner[p], seen):
                owner[p] = i
                return True
        return False
    for i in sorted(options):
        place(i, set())
    return {i: p for p, i in owner.items()}


ALIGN_PENALTY_MS = 1_500          # (an aligned disc ranks after any disc matched track for track)
CONTEXT_RELEASES = 12             # (the releases a loose look-up compares the discs left with)


def _align_any(q: list[int], ref: list[int], tol_ms: int):
    """Q against REF track for track, or aligned (a file too many first or last, a track of REF
    missing): (mean delta, aligned or None), or None. Every length known on both sides."""
    if not q or not ref or any(x <= 0 for x in q) or any(x <= 0 for x in ref):
        return None
    if len(q) == len(ref):
        ok, cmp_, tot, _w = _compare(q, ref, tol_ms)
        return (tot / cmp_, None) if ok and cmp_ else None
    if len(q) == len(ref) + 1:
        got = []
        for idx, rest in ((len(q) - 1, q[:-1]), (0, q[1:])):
            ok, cmp_, tot, _w = _compare(rest, ref, tol_ms)
            if ok and cmp_:
                got.append((tot / cmp_, {"extra": idx}))
        return min(got, key=lambda x: x[0]) if got else None
    if len(q) + 1 == len(ref) and len(q) >= 2:
        ok, cmp_, tot, _w, k = _align_missing(q, ref, tol_ms)
        return (tot / cmp_, {"missing": k + 1}) if ok and cmp_ else None
    return None


def paired_lengths(conn: sqlite3.Connection, hit: dict, discs: list[list[int]]) -> list[list[tuple[int, int]]]:
    """A releases_any_order HIT's discs side by side with the media they matched: for each disc
    of DISCS it maps, [(file's length, the medium's track's length)] in track order, aligned as
    the hit was (a file too many left out; the track missing left out) - lengths unknown on
    either side left out."""
    out = []
    for i, p in sorted((hit.get("mapping") or {}).items()):
        row = conn.execute("SELECT lengths FROM medium WHERE release = ? AND position = ?",
                           (hit["release"], int(p))).fetchone()
        if not row or not (0 <= int(i) < len(discs)):
            continue
        q, ref = list(discs[int(i)]), unpack_lengths(row[0])
        al = (hit.get("aligned") or {}).get(i) or {}
        if "extra" in al and len(q) == len(ref) + 1:
            q = q[:al["extra"]] + q[al["extra"] + 1:]
        elif "missing" in al and len(ref) == len(q) + 1:
            k = int(al["missing"]) - 1
            ref = ref[:k] + ref[k + 1:]
        if len(q) != len(ref):
            continue
        out.append([(a, b) for a, b in zip(q, ref) if a > 0 and b > 0])
    return out


def _in_context(conn, rid, keys, mapping, audio, opts, how, tol_ms) -> bool:
    """releases_any_order(loose): the discs of KEYS no medium of release RID was found for,
    compared with its audio media no disc fills - track for track or aligned (_align_any), as
    small as a single's two tracks and a hidden one: the release's other discs prove it. Adds
    each fit to OPTS ({disc: {position: delta}}) and HOW; True when one was added."""
    filled = set(mapping.values())
    left = [p for p in audio if p not in filled]
    discs = [i for i in range(len(keys)) if i not in mapping and keys[i]]
    if not left or not discs:
        return False
    q = ",".join("?" * len(left))
    media = {p: unpack_lengths(b) for p, b in conn.execute(
        f"SELECT position, lengths FROM medium WHERE release = ? AND position IN ({q})", [rid, *left])}
    added = False
    for i in discs:
        for p, ref in media.items():
            got = _align_any(list(keys[i]), ref, tol_ms)
            if got is None:
                continue
            opts.setdefault(i, {})[p] = got[0] + (ALIGN_PENALTY_MS if got[1] else 0)
            if got[1]:
                how[(rid, i, p)] = got[1]
            added = True
    return added


def releases_any_order(conn: sqlite3.Connection, discs: list[list[int]],
                       tol_ms: int = DEFAULT_TOL_MS, min_matched: int = 2, loose: bool = False) -> list[dict]:
    """The releases holding two or more of a folder tree's discs, the discs in ANY order - an
    assignment, not a chain: a box's disc folders named by their titles sort in no order of
    the release's. ``discs``: each disc's track lengths in ms (0 = unknown).

    Returns dicts ``{release, gid, title, artist, release_group_gid, audio_positions,
    mapping ({disc index: position}), matched, missing (audio positions no disc fills),
    whole (every disc given matched AND every audio position filled), covers (every audio
    position filled), score_ms, aligned ({disc index: media_for_disc's "aligned"} of the discs
    matched only aligned)}``, best first: most discs matched, then covering, then the fewest
    missing, then the closest lengths. LOOSE: a disc no medium matches track for track is
    matched aligned (media_for_disc(loose=True): a file too many or a track missing) - when some
    disc found a release of two discs or more track for track ("always": whatever they found)."""
    per: dict = {}
    cache: dict = {}
    how: dict = {}
    keys0 = [tuple(int(x or 0) for x in disc) for disc in discs]
    for key in keys0:
        if key not in cache:
            cache[key] = media_for_disc(conn, list(key), tol_ms) if key else []
    if loose and loose != "always":
        # (aligned look-ups cost ~20 times an exact one: only where a disc found a release of two
        # discs or more track for track - a set to complete - never for a folder of unknown albums)
        rels0 = sorted({m["release"] for ms in cache.values() for m in ms})
        multi = False
        for k in range(0, len(rels0), 900):
            chunk = rels0[k:k + 900]
            if conn.execute("SELECT 1 FROM release WHERE id IN (%s) AND audio_medium_count >= 2 LIMIT 1"
                            % ",".join("?" * len(chunk)), chunk).fetchone():
                multi = True
                break
        loose = multi
    if loose:
        for key in set(keys0):
            if key and not any(m["compared"] for m in cache[key]):
                cache[key] = media_for_disc(conn, list(key), tol_ms, loose=True)
    for i, key in enumerate(keys0):
        for m in cache[key]:
            pen = ALIGN_PENALTY_MS if m.get("aligned") else 0
            per.setdefault(m["release"], {}).setdefault(i, {})[m["position"]] = (m["mean_delta_ms"] or 0.0) + pen
            if m.get("aligned"):
                how[(m["release"], i, m["position"])] = m["aligned"]
    rels = [r for r, v in per.items() if len(v) >= min_matched]
    info: dict = {}
    pos: dict = {r: [] for r in rels}
    for k in range(0, len(rels), 900):
        chunk = rels[k:k + 900]
        q = ",".join("?" * len(chunk))
        for rid, gid, title, artist, rg in conn.execute(
                f"SELECT id, gid, title, artist_credit_name, release_group_gid FROM release WHERE id IN ({q})", chunk):
            info[rid] = (gid, title, artist, rg)
        for rid, p in conn.execute(
                f"SELECT release, position FROM medium WHERE is_audio = 1 AND release IN ({q}) ORDER BY release, position",
                chunk):
            pos[rid].append(p)
    out = []
    n = len(discs)
    keys = [tuple(int(x or 0) for x in d) for d in discs]
    # (LOOSE, in a release's own context: the releases most of the discs found - a disc of it the
    # look-up alone could not prove, two tracks and a hidden one - compared with its media left)
    best = max((len(per[r]) for r in rels), default=0)
    context = sorted((r for r in rels if loose and len(per[r]) >= max(min_matched, best - 1, (best + 1) // 2)),
                     key=lambda r: -len(per[r]))[:CONTEXT_RELEASES]
    for rid in rels:
        audio = pos.get(rid) or []

        def mapped():
            opts = {i: sorted((p for p in ps if p in audio), key=lambda p, ps=ps, i=i: (round(ps[p] / 250), abs(p - 1 - i), p))
                    for i, ps in per[rid].items()}
            opts = {i: v for i, v in opts.items() if v}
            return _assign(opts) if len(opts) >= min_matched else {}
        mapping = mapped()
        if rid in context and len(mapping) >= min_matched and len(mapping) < n and len(mapping) < len(audio):
            if _in_context(conn, rid, keys, mapping, audio, per[rid], how, tol_ms):
                mapping = mapped()
        if len(mapping) < min_matched:
            continue
        filled = set(mapping.values())
        missing = [p for p in audio if p not in filled]
        deltas = [per[rid][i][p] for i, p in mapping.items()]
        gid, title, artist, rg = info.get(rid, (None, None, None, None))
        out.append({"release": rid, "gid": gid, "title": title, "artist": artist, "release_group_gid": rg,
                    "audio_positions": audio, "mapping": dict(sorted(mapping.items())), "matched": len(mapping),
                    "missing": missing, "covers": bool(audio) and not missing,
                    "whole": bool(audio) and not missing and len(mapping) == n,
                    "score_ms": sum(deltas) / len(deltas) if deltas else None,
                    "aligned": {i: how[(rid, i, p)] for i, p in mapping.items() if (rid, i, p) in how}})
    out.sort(key=lambda r: (-r["matched"], not r["covers"], len(r["missing"]),
                            r["score_ms"] if r["score_ms"] is not None else 1e12, r["release"]))
    return out
