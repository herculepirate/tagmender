"""mb_local.py - MusicBrainz web-service answers from local data (LOC-1, ARCHITECTURE_V2 3.3b).

``mb_data.sqlite`` (next to ``release_index.sqlite``; built in the same pass of the MusicBrainz
core dump by ``release_index.build_index(with_data=True)``, ``tools/build_release_index.py
--with-data``) holds what the engine reads from MusicBrainz: releases, media, tracks, recordings,
artist credits, labels, release events, release groups, ISRCs, disc IDs and URL relationships.

:func:`answer` turns one MusicBrainz WS/2 GET URL into the JSON text MusicBrainz gives for it,
in its shape, for the fields the engine reads - or None, and then the network is asked:

* ``release/<mbid>?inc=...``                      (inc: recordings, artist-credits, labels,
  url-rels, release-groups, discids, media)
* ``release?release-group=<mbid>&inc=...&limit=N[&offset=M]``   (MusicBrainz's order: by MBID;
  with recordings a page stops before it would pass BROWSE_TRACKS tracks, as MusicBrainz's)
* ``discid/<id>[?toc=...&cdstubs=no]``            only on an exact disc ID hit (MusicBrainz
  also matches the TOC loosely: a local miss is not its answer)
* ``isrc/<code>[?inc=releases]``                  (MusicBrainz lists the recordings only)
* ``release-group/<mbid>[?inc=url-rels]``

Anything else - a search, another inc or parameter, an MBID or code not in the data - is None.
A local miss is never "MusicBrainz has none": the data is a dump of one day.

Read-only; one connection per thread. Switched off by TAGMENDER_NO_MB_LOCAL=1 or the setting
``network.musicbrainz_local`` (app_settings) set to false.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.parse
import uuid
from pathlib import Path

#: Version of the data file's layout (2: area_link, an artist's country through the areas its
#: area is part of). :func:`open_data` refuses versions not in READABLE_VERSIONS (a version 1
#: file is read: an artist's country is then its own area's code only).
DATA_SCHEMA_VERSION = 2
READABLE_VERSIONS = frozenset({"1", "2"})
FILE_NAME = "mb_data.sqlite"
#: A browse page with tracklists stops before this many tracks (MusicBrainz's own limit).
BROWSE_TRACKS = 500
MAX_LIMIT = 100

_QUALITY = {-1: "normal", 0: "low", 1: "normal", 2: "high"}
_GID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_DISCID_RE = re.compile(r"^[A-Za-z0-9._-]{27}-?$")
_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")
_ASIN_RE = re.compile(r"/([0-9A-Z]{10})(?:[/?#]|$)")
WS = "https://musicbrainz.org/ws/2/"

# kinds of the enum table, of l_url and of redirect
K_RELEASE, K_RG, K_RECORDING, K_ARTIST = 0, 1, 2, 3

DDL = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE enum (kind TEXT, id INTEGER, name TEXT, gid BLOB, PRIMARY KEY (kind, id)) WITHOUT ROWID;
CREATE TABLE area (id INTEGER PRIMARY KEY, gid BLOB, name TEXT, comment TEXT);
CREATE TABLE iso (area INTEGER, code TEXT);
CREATE TABLE area_link (link INTEGER, parent INTEGER, child INTEGER);
CREATE TABLE release (id INTEGER PRIMARY KEY, gid BLOB, name TEXT, ac INTEGER, rg INTEGER,
    status INTEGER, packaging INTEGER, language INTEGER, script INTEGER, barcode TEXT,
    comment TEXT, quality INTEGER);
CREATE TABLE release_event (release INTEGER, area INTEGER, year INTEGER, month INTEGER, day INTEGER);
CREATE TABLE release_label (id INTEGER PRIMARY KEY, release INTEGER, label INTEGER, catno TEXT);
CREATE TABLE label (id INTEGER PRIMARY KEY, gid BLOB, name TEXT, label_code INTEGER, type INTEGER,
    comment TEXT);
CREATE TABLE release_group (id INTEGER PRIMARY KEY, gid BLOB, name TEXT, ac INTEGER, type INTEGER,
    comment TEXT);
CREATE TABLE rg_secondary (rg INTEGER, type INTEGER);
CREATE TABLE medium (id INTEGER PRIMARY KEY, gid BLOB, release INTEGER, position INTEGER,
    format INTEGER, name TEXT);
CREATE TABLE track (id INTEGER PRIMARY KEY, gid BLOB, recording INTEGER, medium INTEGER,
    position INTEGER, number TEXT, name TEXT, ac INTEGER, length INTEGER, data INTEGER);
CREATE TABLE recording (id INTEGER PRIMARY KEY, gid BLOB, name TEXT, ac INTEGER, length INTEGER,
    comment TEXT, video INTEGER);
CREATE TABLE recording_first (recording INTEGER PRIMARY KEY, k INTEGER);
CREATE TABLE rg_first (rg INTEGER PRIMARY KEY, k INTEGER);
CREATE TABLE isrc (isrc TEXT, recording INTEGER, PRIMARY KEY (isrc, recording)) WITHOUT ROWID;
CREATE TABLE cdtoc (id INTEGER PRIMARY KEY, discid TEXT, track_count INTEGER, leadout INTEGER,
    offsets TEXT);
CREATE TABLE medium_cdtoc (id INTEGER PRIMARY KEY, medium INTEGER, cdtoc INTEGER);
CREATE TABLE acn (ac INTEGER, position INTEGER, artist INTEGER, name TEXT, join_phrase TEXT,
    PRIMARY KEY (ac, position)) WITHOUT ROWID;
CREATE TABLE artist (id INTEGER PRIMARY KEY, gid BLOB, name TEXT, sort_name TEXT, type INTEGER,
    area INTEGER, comment TEXT);
CREATE TABLE url (id INTEGER PRIMARY KEY, gid BLOB, url TEXT);
CREATE TABLE l_url (kind INTEGER, entity INTEGER, id INTEGER, link INTEGER, url INTEGER,
    link_order INTEGER, credit0 TEXT, credit1 TEXT);
CREATE TABLE link (id INTEGER PRIMARY KEY, link_type INTEGER, by INTEGER, bm INTEGER, bd INTEGER,
    ey INTEGER, em INTEGER, ed INTEGER, ended INTEGER);
CREATE TABLE link_type (id INTEGER PRIMARY KEY, gid BLOB, name TEXT);
CREATE TABLE redirect (kind INTEGER, gid BLOB, new_id INTEGER, PRIMARY KEY (kind, gid)) WITHOUT ROWID;
"""

INDEXES = """
CREATE UNIQUE INDEX release_gid ON release (gid);
CREATE INDEX release_rg ON release (rg);
CREATE INDEX release_event_release ON release_event (release);
CREATE INDEX release_label_release ON release_label (release);
CREATE UNIQUE INDEX rg_gid ON release_group (gid);
CREATE INDEX rg_secondary_rg ON rg_secondary (rg);
CREATE INDEX medium_release ON medium (release, position);
CREATE INDEX track_medium ON track (medium, position);
CREATE INDEX cdtoc_discid ON cdtoc (discid);
CREATE INDEX medium_cdtoc_cdtoc ON medium_cdtoc (cdtoc);
CREATE INDEX medium_cdtoc_medium ON medium_cdtoc (medium);
CREATE INDEX l_url_entity ON l_url (kind, entity);
CREATE INDEX iso_area ON iso (area);
CREATE INDEX area_link_child ON area_link (child);
"""

# A date as one sortable number: year * 10000 + month * 100 + day, an unknown month or day 99
# (MusicBrainz sorts unknown parts last: "2007-12-07" before "2007").
DATE_KEY_SQL = "year * 10000 + coalesce(month, 99) * 100 + coalesce(day, 99)"

FINISH = f"""
CREATE TEMP TABLE rel_first AS
  SELECT release, min({DATE_KEY_SQL}) AS k FROM release_event WHERE year IS NOT NULL GROUP BY release;
CREATE INDEX temp.rel_first_release ON rel_first (release);
INSERT INTO rg_first
  SELECT r.rg, min(f.k) FROM release r JOIN temp.rel_first f ON f.release = r.id
   WHERE r.rg IS NOT NULL GROUP BY r.rg;
INSERT INTO recording_first
  SELECT t.recording, min(f.k) FROM track t JOIN medium m ON m.id = t.medium
    JOIN temp.rel_first f ON f.release = m.release GROUP BY t.recording;
DROP TABLE temp.rel_first;
"""


def default_data_path() -> Path:
    """``$XDG_DATA_HOME/tagmender/mb_data.sqlite``."""
    base = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(base).expanduser() / "tagmender" / FILE_NAME


def gid_bytes(gid: str) -> bytes:
    return bytes.fromhex(gid.replace("-", ""))


def gid_text(b) -> str | None:
    return None if b is None else str(uuid.UUID(bytes=bytes(b)))


def key_date(k) -> str:
    """The partial date of a DATE_KEY_SQL number ("" when none)."""
    if k is None:
        return ""
    y, m, d = k // 10000, k // 100 % 100, k % 100
    return f"{y:04d}" if m == 99 else f"{y:04d}-{m:02d}" if d == 99 else f"{y:04d}-{m:02d}-{d:02d}"


def _pdate(y, m, d) -> str:
    if y is None:
        return ""
    return f"{y:04d}" + (f"-{m:02d}" + (f"-{d:02d}" if d is not None else "") if m is not None else "")


def _rdate(y, m, d):
    """A relationship's begin/end: None when unknown."""
    return _pdate(y, m, d) or None


def collate_key(s):
    """A sort key for S close to MusicBrainz's database collation (Unicode's, ICU root): letters
    compared without their accents and case first, spaces before punctuation before symbols
    before digits before letters ("[Worldwide]" before "Afghanistan", "Côte d'Ivoire" before
    "Croatia"); then the accents; then the case, small letters first ("xcd" before "XCD")."""
    s = unicodedata.normalize("NFKD", s or "")
    prim, sec, ter = [], [], []
    for ch in s:
        if unicodedata.combining(ch):
            if sec:
                sec[-1] += ch
            continue
        cat = unicodedata.category(ch)
        low = ch.casefold()
        if ch.isspace() or cat in ("Zs", "Cc"):
            cls = 0
        elif cat[0] == "P":
            cls = 1
        elif cat == "Sc":
            cls = 3
        elif cat[0] == "S":
            cls = 2
        elif cat[0] == "N" and unicodedata.digit(ch, None) is not None:
            cls, low = 4, str(unicodedata.digit(ch))
        else:
            cls = 5
        prim.append((cls, low))
        sec.append("")
        ter.append(0 if ch == low else 1)
    return prim, sec, ter


# --------------------------------------------------------------------------
# The connection (per thread), the switch and the dump's date
# --------------------------------------------------------------------------

_TL = threading.local()
_SETTING = {"at": 0.0, "on": True}
#: Another data file than the default (tools/mb_local_oracle.py --data); None: the default.
DATA_PATH = None


def open_data(path=None) -> sqlite3.Connection | None:
    """The data file read-only; None when absent, unreadable or of another layout."""
    p = Path(path).expanduser() if path else default_data_path()
    if not p.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        conn.execute("PRAGMA query_only=1")
        row = conn.execute("SELECT value FROM meta WHERE key='data_schema_version'").fetchone()
    except sqlite3.Error:
        return None
    if not row or row[0] not in READABLE_VERSIONS:
        conn.close()
        return None
    return conn


def enabled() -> bool:
    """Off with TAGMENDER_NO_MB_LOCAL=1 or network.musicbrainz_local false (read once a minute)."""
    if os.environ.get("TAGMENDER_NO_MB_LOCAL"):
        return False
    now = time.time()
    if now - _SETTING["at"] > 60:
        _SETTING["at"] = now
        try:
            import app_settings
            _SETTING["on"] = app_settings.stored("network.musicbrainz_local", True) is not False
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
    """What an album's notes say when MusicBrainz was answered locally for it (FALLBACK: from a
    dump older than the refresh window, because MusicBrainz did not answer)."""
    info = dump_info()
    said = f"MusicBrainz answered locally (dump {info[1] if info else '?'})"
    return said + (": MusicBrainz did not answer and the dump is older than the refresh window"
                   if fallback else "")


def thread_answers() -> int:
    """How many answers this thread was given locally (an album's look-up runs on one thread)."""
    return getattr(_TL, "answers", 0)


def thread_fallbacks() -> int:
    """How many of them came from a too-old dump because MusicBrainz did not answer."""
    return getattr(_TL, "fallbacks", 0)


# --------------------------------------------------------------------------
# URL -> answer
# --------------------------------------------------------------------------

def answer(url: str, fallback=False) -> str | None:
    """The JSON text MusicBrainz gives for URL, from the local data; None when the data cannot
    answer it as MusicBrainz would (then the network is asked). FALLBACK: asked because
    MusicBrainz did not answer and the dump is older than the refresh window (thread_fallbacks)."""
    conn = _conn()
    if conn is None:
        return None
    try:
        data = _dispatch(conn, url, probe=False)
    except (sqlite3.Error, ValueError, TypeError):
        return None
    if data is None:
        return None
    _TL.answers = thread_answers() + 1
    if fallback:
        _TL.fallbacks = thread_fallbacks() + 1
    return json.dumps(data, ensure_ascii=False)


def has(url: str) -> bool:
    """Would :func:`answer` answer URL? (cheap: the entity is looked up, its answer not built)"""
    conn = _conn()
    if conn is None:
        return False
    try:
        return bool(_dispatch(conn, url, probe=True))
    except (sqlite3.Error, ValueError, TypeError):
        return False


def _parse(url: str):
    """(path segments after /ws/2/, {param: value}) or None (a repeated parameter, not JSON)."""
    if not url.startswith(WS):
        return None
    parts = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    params = dict(pairs)
    if len(params) != len(pairs) or params.pop("fmt", None) != "json":
        return None
    path = urllib.parse.unquote(parts.path[len("/ws/2/"):])
    return [s for s in path.split("/")], params


def _incs(params, allowed) -> set | None:
    raw = params.pop("inc", "")
    incs = {i for i in re.split(r"[+ ]", raw) if i}
    return incs if incs <= allowed else None


RELEASE_INCS = frozenset({"recordings", "artist-credits", "labels", "url-rels", "release-groups",
                          "discids", "media"})
BROWSE_INCS = frozenset({"recordings", "artist-credits", "labels", "url-rels", "media"})
RG_INCS = frozenset({"url-rels", "artist-credits"})


def _dispatch(conn, url, probe):
    got = _parse(url)
    if got is None:
        return None
    seg, params = got
    if len(seg) == 2 and seg[0] == "release" and seg[1]:
        incs = _incs(params, RELEASE_INCS)
        rid = _resolve(conn, "release", K_RELEASE, seg[1])
        if incs is None or params or rid is None:
            return None
        return True if probe else _Builder(conn).release(rid, incs)
    if seg in (["release"], ["release", ""]):
        return _browse(conn, params, probe)
    if len(seg) == 2 and seg[0] == "discid":
        return _discid(conn, seg[1], params, probe)
    if len(seg) == 2 and seg[0] == "isrc":
        return _isrc(conn, seg[1], params, probe)
    if len(seg) == 2 and seg[0] == "release-group":
        incs = _incs(params, RG_INCS)
        rg = _resolve(conn, "release_group", K_RG, seg[1])
        if incs is None or params or rg is None:
            return None
        if probe:
            return True
        b = _Builder(conn)
        out = b.release_group(rg, incs)
        if "url-rels" in incs:
            out["relations"] = b.url_rels(K_RG, rg)
        return out
    return None


def _resolve(conn, table, kind, gid):
    """The internal id of an MBID, following a merge's redirect; None when unknown."""
    gid = gid.lower()
    if not _GID_RE.match(gid):
        return None
    b = gid_bytes(gid)
    row = conn.execute(f"SELECT id FROM {table} WHERE gid=?", (b,)).fetchone()
    if row:
        return row[0]
    row = conn.execute("SELECT new_id FROM redirect WHERE kind=? AND gid=?", (kind, b)).fetchone()
    return row[0] if row else None


def _int_param(params, name, default, lo, hi):
    v = params.pop(name, None)
    if v is None:
        return default
    if not v.isdigit() or not lo <= int(v) <= hi:
        raise ValueError(name)
    return int(v)


def _browse(conn, params, probe):
    rg_gid = params.pop("release-group", None)
    incs = _incs(params, BROWSE_INCS)
    limit = _int_param(params, "limit", 25, 1, MAX_LIMIT)
    offset = _int_param(params, "offset", 0, 0, 10**9)
    if not rg_gid or incs is None or params:
        return None
    rg = _resolve(conn, "release_group", K_RG, rg_gid)
    if rg is None:
        return None
    if probe:
        return True
    ids = [r[0] for r in conn.execute("SELECT id FROM release WHERE rg=? ORDER BY gid", (rg,))]
    page = ids[offset: offset + limit]
    if "recordings" in incs:
        kept, tracks = [], 0
        for rid in page:
            n = conn.execute("SELECT count(*) FROM track t JOIN medium m ON m.id = t.medium "
                             "WHERE m.release=?", (rid,)).fetchone()[0]
            if kept and tracks + n > BROWSE_TRACKS:
                break
            kept.append(rid)
            tracks += n
        page = kept
    b = _Builder(conn)
    return {"release-count": len(ids), "release-offset": offset,
            "releases": [b.release(rid, incs) for rid in page]}


def _discid(conn, discid, params, probe):
    toc = params.pop("toc", None)
    cdstubs = params.pop("cdstubs", "no")
    if params or cdstubs != "no" or not _DISCID_RE.match(discid) or (
            toc is not None and not re.fullmatch(r"[0-9]+( [0-9]+)*", toc.replace("+", " "))):
        return None
    row = conn.execute("SELECT id, track_count, leadout, offsets FROM cdtoc WHERE discid=? ORDER BY id",
                       (discid,)).fetchone()
    if not row:
        return None                     # (MusicBrainz would look for the TOC too: the network)
    # (MusicBrainz's order: by the release's internal id - 33 recorded answers of several releases)
    rels = [r[0] for r in conn.execute("SELECT DISTINCT m.release FROM medium_cdtoc mc JOIN medium m "
                                       "ON m.id = mc.medium WHERE mc.cdtoc=? ORDER BY m.release", (row[0],))]
    if not rels:
        return None
    if probe:
        return True
    b = _Builder(conn)
    offsets = _offsets(row[3])
    return {"id": discid, "sectors": row[2], "offset-count": row[1], "offsets": offsets,
            "releases": [b.release(rid, {"discids"}) for rid in rels]}


def _isrc(conn, code, params, probe):
    incs = _incs(params, frozenset({"releases"}))
    if incs is None or params or not _ISRC_RE.match(code):
        return None
    recs = conn.execute("SELECT i.recording, r.name FROM isrc i LEFT JOIN recording r ON r.id = i.recording "
                        "WHERE i.isrc=? ORDER BY i.recording", (code,)).fetchall()
    if not recs:
        return None
    if probe:
        return True
    # (MusicBrainz's order: by title; recordings of one title in an order it does not keep)
    recs = [r for r, _name in sorted(recs, key=lambda x: collate_key(x[1]))]
    b = _Builder(conn)
    # (asked with inc=releases, MusicBrainz lists the recordings only: 241 recorded answers)
    return {"isrc": code, "recordings": [b.recording(r, set()) for r in recs]}


def _offsets(text) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", text or "")]


class _Builder:
    """The JSON of one answer (artists, enums and areas remembered while it is built)."""

    def __init__(self, conn):
        self.c = conn
        self._enum, self._artist, self._area, self._ac = {}, {}, {}, {}

    def enum(self, kind, id_):
        if id_ is None:
            return None, None
        k = (kind, id_)
        if k not in self._enum:
            row = self.c.execute("SELECT name, gid FROM enum WHERE kind=? AND id=?", k).fetchone()
            self._enum[k] = (row[0], gid_text(row[1])) if row else (None, None)
        return self._enum[k]

    def area_codes(self, area):
        if area is None:
            return []
        return [r[0] for r in self.c.execute("SELECT code FROM iso WHERE area=? ORDER BY code", (area,))]

    def area(self, area):
        if area not in self._area:
            row = self.c.execute("SELECT gid, name, comment FROM area WHERE id=?", (area,)).fetchone()
            self._area[area] = None if not row else {
                "id": gid_text(row[0]), "name": row[1], "sort-name": row[1], "disambiguation": row[2] or "",
                "iso-3166-1-codes": self.area_codes(area), "type": None, "type-id": None}
        return self._area[area]

    def country(self, area):
        """An artist's country as MusicBrainz gives it: its area's ISO 3166-1 code, else that of
        the nearest area it is part of (London: GB)."""
        seen = set()
        while area is not None and area not in seen and len(seen) < 12:
            seen.add(area)
            codes = self.area_codes(area)
            if codes:
                return codes[0]
            try:
                row = self.c.execute("SELECT a.parent FROM area_link a JOIN link k ON k.id = a.link "
                                     "JOIN link_type lt ON lt.id = k.link_type WHERE a.child=? "
                                     "AND lt.name='part of' ORDER BY a.parent LIMIT 1", (area,)).fetchone()
            except sqlite3.OperationalError:              # (a version 1 file: no area_link)
                return None
            area = row[0] if row else None
        return None

    def artist(self, aid):
        if aid not in self._artist:
            row = self.c.execute("SELECT gid, name, sort_name, type, area, comment FROM artist WHERE id=?",
                                 (aid,)).fetchone()
            if not row:
                self._artist[aid] = None
            else:
                tname, tgid = self.enum("artist_type", row[3])
                self._artist[aid] = {"id": gid_text(row[0]), "name": row[1], "sort-name": row[2],
                                     "disambiguation": row[5] or "", "type": tname, "type-id": tgid,
                                     "country": self.country(row[4])}
        return self._artist[aid]

    def credit(self, ac):
        if ac not in self._ac:
            self._ac[ac] = [{"name": name, "joinphrase": join or "", "artist": self.artist(aid)}
                            for aid, name, join in self.c.execute(
                                "SELECT artist, name, join_phrase FROM acn WHERE ac=? ORDER BY position", (ac,))]
        return [dict(x) for x in self._ac[ac]]

    def url_rels(self, kind, entity):
        out = []
        for row in self.c.execute(
                "SELECT lt.name, lt.gid, u.gid, u.url, k.by, k.bm, k.bd, k.ey, k.em, k.ed, k.ended, "
                "l.credit0, l.credit1, l.link_order "
                "FROM l_url l JOIN url u ON u.id = l.url JOIN link k ON k.id = l.link "
                "JOIN link_type lt ON lt.id = k.link_type WHERE l.kind=? AND l.entity=? "
                "ORDER BY lt.name, l.link_order, u.url", (kind, entity)):
            out.append({"type": row[0], "type-id": gid_text(row[1]), "target-type": "url",
                        "direction": "forward", "begin": _rdate(*row[4:7]), "end": _rdate(*row[7:10]),
                        "ended": bool(row[10]), "attributes": [], "attribute-ids": {},
                        "attribute-values": {}, "source-credit": row[11] or "",
                        "target-credit": row[12] or "", "url": {"id": gid_text(row[2]), "resource": row[3]}})
        return out

    def events(self, rid):
        rows = self.c.execute("SELECT area, year, month, day FROM release_event WHERE release=?",
                              (rid,)).fetchall()
        evs = []
        for area, y, m, d in rows:
            a = self.area(area) if area is not None else None
            evs.append(((y is None, y or 0, m is None, m or 0, d is None, d or 0,
                         collate_key((a or {}).get("name") or "")),
                        {"date": _pdate(y, m, d), "area": a}))
        return [e for _k, e in sorted(evs, key=lambda x: x[0])]

    def release_group(self, rg, incs):
        row = self.c.execute("SELECT r.gid, r.name, r.ac, r.type, r.comment, f.k FROM release_group r "
                             "LEFT JOIN rg_first f ON f.rg = r.id WHERE r.id=?", (rg,)).fetchone()
        pname, pgid = self.enum("rg_primary", row[3])
        sec = sorted((self.enum("rg_secondary", t) for (t,) in
                      self.c.execute("SELECT type FROM rg_secondary WHERE rg=?", (rg,))), key=lambda x: x[0] or "")
        out = {"id": gid_text(row[0]), "title": row[1], "primary-type": pname, "primary-type-id": pgid,
               "secondary-types": [n for n, _g in sec], "secondary-type-ids": [g for _n, g in sec],
               "first-release-date": key_date(row[5]), "disambiguation": row[4] or ""}
        if "artist-credits" in incs:
            out["artist-credit"] = self.credit(row[2])
        return out

    def recording(self, rec, incs):
        row = self.c.execute("SELECT r.gid, r.name, r.ac, r.length, r.comment, r.video, f.k FROM recording r "
                             "LEFT JOIN recording_first f ON f.recording = r.id WHERE r.id=?", (rec,)).fetchone()
        out = {"id": gid_text(row[0]), "title": row[1], "length": row[3], "disambiguation": row[4] or "",
               "video": bool(row[5])}
        if row[6] is not None:
            out["first-release-date"] = key_date(row[6])
        if "artist-credits" in incs:
            out["artist-credit"] = self.credit(row[2])
        return out

    def track(self, row, incs):
        _id, gid, rec, _m, pos, number, name, ac, length, _data = row
        out = {"id": gid_text(gid), "position": pos, "number": number, "title": name, "length": length}
        if "artist-credits" in incs:
            out["artist-credit"] = self.credit(ac)
        out["recording"] = self.recording(rec, incs)
        return out

    def medium(self, mrow, incs):
        mid, gid, _rel, pos, fmt, name = mrow
        fname, fgid = self.enum("format", fmt)
        tracks = self.c.execute("SELECT id, gid, recording, medium, position, number, name, ac, length, data "
                                "FROM track WHERE medium=? ORDER BY position", (mid,)).fetchall()
        pregap = tracks.pop(0) if tracks and tracks[0][4] == 0 else None
        data = []
        while tracks and tracks[-1][9]:                  # (the data tracks at the end, as MusicBrainz)
            data.insert(0, tracks.pop())
        out = {"id": gid_text(gid), "position": pos, "title": name or "", "format": fname, "format-id": fgid,
               "track-count": len(tracks)}
        if "recordings" in incs:
            if tracks:
                out["track-offset"] = tracks[0][4] - 1
            if pregap is not None:
                out["pregap"] = self.track(pregap, incs)
            out["tracks"] = [self.track(t, incs) for t in tracks]
            if data:
                out["data-tracks"] = [self.track(t, incs) for t in data]
        if "discids" in incs:
            out["discs"] = [{"id": d, "sectors": lead, "offset-count": n, "offsets": _offsets(offs)}
                            for d, n, lead, offs in self.c.execute(
                                "SELECT c.discid, c.track_count, c.leadout, c.offsets FROM medium_cdtoc mc "
                                "JOIN cdtoc c ON c.id = mc.cdtoc WHERE mc.medium=? ORDER BY c.discid", (mid,))]
        return out

    def release(self, rid, incs):
        row = self.c.execute("SELECT gid, name, ac, rg, status, packaging, language, script, barcode, comment, "
                             "quality FROM release WHERE id=?", (rid,)).fetchone()
        gid, name, ac, rg, status, pack, lang, script, barcode, comment, quality = row
        sname, sgid = self.enum("status", status)
        pname, pgid = self.enum("packaging", pack)
        rels = self.url_rels(K_RELEASE, rid)
        asin = next((m.group(1) for r in rels if r["type"] == "amazon asin"
                     for m in [_ASIN_RE.search(r["url"]["resource"] or "")] if m), None)
        out = {"id": gid_text(gid), "title": name, "status": sname, "status-id": sgid,
               "packaging": pname, "packaging-id": pgid, "quality": _QUALITY.get(quality, "normal"),
               "disambiguation": comment or "", "barcode": barcode, "asin": asin,
               "text-representation": {"language": self.enum("language", lang)[0],
                                       "script": self.enum("script", script)[0]}}
        events = self.events(rid)
        if events:
            first = events[0]
            out["date"] = first["date"]
            codes = (first["area"] or {}).get("iso-3166-1-codes") or [None]
            out["country"] = codes[0]
            out["release-events"] = events
        if "artist-credits" in incs:
            out["artist-credit"] = self.credit(ac)
        if "labels" in incs:
            # (MusicBrainz's order: by catalogue number, none last, then label name - 187 of 235
            # recorded releases with several labels; the rest in an order it does not keep)
            rows = self.c.execute("SELECT rl.label, rl.catno, l.name FROM release_label rl LEFT JOIN label l "
                                  "ON l.id = rl.label WHERE rl.release=? ORDER BY rl.id", (rid,)).fetchall()
            rows.sort(key=lambda r: (r[1] is None, collate_key(r[1]), r[2] is None, collate_key(r[2])))
            out["label-info"] = [self.label_info(lab, catno) for lab, catno, _n in rows]
        if "release-groups" in incs and rg is not None:
            out["release-group"] = self.release_group(rg, incs)
        if incs & {"media", "recordings", "discids"}:
            out["media"] = [self.medium(m, incs) for m in self.c.execute(
                "SELECT id, gid, release, position, format, name FROM medium WHERE release=? ORDER BY position",
                (rid,)).fetchall()]
        if "url-rels" in incs:
            out["relations"] = rels
        return out

    def label_info(self, label, catno):
        lab = None
        if label is not None:
            row = self.c.execute("SELECT gid, name, label_code, type, comment FROM label WHERE id=?",
                                 (label,)).fetchone()
            if row:
                tname, tgid = self.enum("label_type", row[3])
                lab = {"id": gid_text(row[0]), "name": row[1], "sort-name": row[1],
                       "disambiguation": row[4] or "", "label-code": row[2], "type": tname, "type-id": tgid}
        return {"catalog-number": catno, "label": lab}
