#!/usr/bin/env python3
"""tools/index_http.py - an offline stand-in for MusicBrainz, answered from the local release index.

The generated benchmark (tools/gen_benchmark.py, tools/run_gen_benchmark.py) plans generated
folders with no network at all. ``IndexHttp`` is the ``http`` object the engine is given
(``get_json(url, host)``, as tests/test_engine.py ``FakeHttp``); it answers:

* ``/ws/2/release/<gid>``            - the release from ``release_index.release_info``
* ``/ws/2/release/?query=...``       - MusicBrainz's search, from a word index of every
  release's title and artist credit (a sidecar SQLite FTS5 file built once per index)
* ``/ws/2/release?release-group=..`` - the releases of a release group
* ``/ws/2/release-group/<gid>``      - the group (title, type)
* ``/ws/2/discid/...``               - nothing found (generated files carry no TOC)
* every other MusicBrainz address (isrc, url, recording, artist) - an empty answer
* Discogs, AcoustID, shops, lyrics ... - None (nothing there)

Releases can be HIDDEN (a release "not in the database"; ``hidden_db_create`` / ``set_hidden``
/ ``install_hiding``): a small SQLite file lists the release and medium ids to hide, and a
connection to the index is given TEMP views named as the index's tables (``release``,
``medium``, ``medium_discid``, ``release_label``) that leave them out - unqualified names
resolve to the temp schema first, so every query of release_index.py, the engine's and this
stub's sees the index without them. The index file itself is opened read-only and never
written; the hidden list can change between cases while the connections stay open.

The index has no track titles, recording IDs or dates. They are made up here, consistently:
``track_title`` / ``recording_id`` (``release_tracks``: a release's, unique within it) are a function of (artist, track length rounded to the
second) when the length is known - so one recording on a compilation and on its standalone
album has one title and one ID, as in MusicBrainz - else of (release, disc, track);
``group_year`` is a function of the release group. The generator writes the same titles and
years into the files' tags and folder names.

REAL MODE (generator version 6, ``--real``; ARCHITECTURE_V2 decision 20): given the local
MusicBrainz data file (``mb_data.sqlite``, read by mb_local.py, built from the same dump as the
index), a release, a search hit, a release group's releases, a disc ID's releases, a release
group and an artist are answered from it instead - real track titles, artist credits, recording
IDs and lengths, dates, labels, barcodes (``real_release``; nothing made up). Only releases the
(hidden-filtered) index still shows are answered: a hidden release is absent here too. The search
sidecar (``build_sidecar(..., mb_data=)``) then indexes each release's credited artists' names
beside its artist credit, as MusicBrainz's search does. The generator writes the same real
titles, track artists and dates into the files (``real_tracks``, ``real_year``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import urllib.parse as up
from pathlib import Path

import sys
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import release_index as ri  # noqa: E402
import mb_local  # noqa: E402

# --------------------------------------------------------------------------
# Deterministic stand-ins for what the index does not hold
# --------------------------------------------------------------------------

_WORDS = (
    "amber", "anchor", "apple", "arrow", "ash", "autumn", "beacon", "bell", "birch", "black", "blue",
    "bone", "bridge", "bright", "broken", "brother", "burning", "candle", "canyon", "carbon", "cedar",
    "chain", "city", "clay", "cloud", "coal", "cobalt", "cold", "copper", "coral", "crane", "crimson",
    "crystal", "dancer", "dark", "dawn", "deep", "desert", "dream", "drift", "dust", "eagle", "earth",
    "echo", "ember", "empire", "engine", "evening", "falcon", "fever", "field", "fire", "flood", "flower",
    "fog", "forest", "fortune", "fountain", "fox", "frost", "garden", "ghost", "glass", "gold", "grace",
    "granite", "grey", "harbor", "harvest", "hawk", "heart", "heaven", "hollow", "honey", "horizon",
    "hunter", "ice", "iron", "island", "ivory", "jade", "jungle", "kingdom", "lake", "lantern", "last",
    "leaf", "light", "lily", "lion", "little", "lonely", "lost", "lunar", "machine", "marble", "meadow",
    "mercury", "midnight", "mirror", "mist", "moon", "morning", "mountain", "night", "north", "ocean",
    "orange", "orchid", "paper", "pearl", "phantom", "pine", "planet", "prairie", "prism", "quiet", "rain",
    "raven", "red", "river", "rose", "ruby", "rust", "sacred", "saint", "salt", "sand", "scarlet", "shadow",
    "signal", "silent", "silver", "sky", "slow", "smoke", "snow", "solar", "sorrow", "south", "spark",
    "spirit", "spring", "star", "steel", "stone", "storm", "summer", "sun", "swan", "tide", "tiger",
    "timber", "thunder", "tower", "train", "velvet", "violet", "voice", "wall", "water", "wave", "west",
    "whisper", "white", "wild", "willow", "wind", "winter", "wolf", "wonder", "yellow", "young", "zero",
)


def _h(*parts) -> int:
    return int.from_bytes(hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).digest()[:8], "big")


def _track_key(gid: str, artist: str, disc: int, track: int, length_ms: int):
    if length_ms and length_ms > 0:
        return ("len", (artist or "").casefold(), int(round(length_ms / 1000.0)))
    return ("pos", gid, disc, track)


def track_title(gid: str, artist: str, disc: int, track: int, length_ms: int) -> str:
    """A placeholder title for a track (two or three words, title case), the same for every
    release holding a recording of this artist and length."""
    h = _h(*_track_key(gid, artist, disc, track, length_ms))
    n = 2 + (h & 1)
    words = []
    for _ in range(n):
        h >>= 9
        words.append(_WORDS[h % len(_WORDS)])
    return " ".join(w.capitalize() for w in words)


_NUMBERS = (1, 2, 3, 4, 5, 7, 9, 10, 12, 16, 21, 99)


def numeric_title(title: str) -> str:
    """TITLE starting with a number ("2 Minutes To Midnight"-style), the same number for the same
    title (so every release of the recording agrees): tools/gen_benchmark.py's numeric_titles."""
    return f"{_NUMBERS[_h('num', title) % len(_NUMBERS)]} {title}"


def release_tracks(info, numeric: bool = False) -> dict:
    """{(medium position, track position): (title, recording ID)} of a release (release_info):
    track_title / recording_id, except that a second track of one release with the same key (two
    tracks of one artist and length) gets one of its own position - never two tracks of one
    release taken for one recording. NUMERIC: every title starts with a number (numeric_title)."""
    gid, artist = info["gid"], info.get("artist") or ""
    seen, out = set(), {}
    for m in info["media"]:
        lens = m["lengths_ms"] or [0] * (m["track_count"] or 0)
        for i, ln in enumerate(lens, 1):
            key = _track_key(gid, artist, m["position"], i, ln)
            if key in seen:
                ln = 0                                    # (falls back to the position key)
            seen.add(key)
            t = track_title(gid, artist, m["position"], i, ln)
            out[(m["position"], i)] = (numeric_title(t) if numeric else t,
                                       recording_id(gid, artist, m["position"], i, ln))
    return out


def _uuid(*parts) -> str:
    x = hashlib.sha1("\x1f".join(str(p) for p in parts).encode("utf-8")).hexdigest()
    return f"{x[:8]}-{x[8:12]}-4{x[13:16]}-8{x[17:20]}-{x[20:32]}"


def recording_id(gid: str, artist: str, disc: int, track: int, length_ms: int) -> str:
    return _uuid("rec", *_track_key(gid, artist, disc, track, length_ms))


def track_id(gid: str, disc: int, track: int) -> str:
    return _uuid("trk", gid, disc, track)


def artist_id(name: str) -> str:
    return _uuid("artist", (name or "").casefold())


def group_year(rg_gid: str | None, gid: str = "") -> int:
    """A made-up first-release year of a release group (1960-2022)."""
    return 1960 + _h("year", rg_gid or gid) % 63


def is_vinyl(fmt: str | None) -> bool:
    f = (fmt or "").casefold()
    return "vinyl" in f or bool(re.match(r'^\d+"', f))


def toc_lengths(toc: str) -> list[int]:
    """Track lengths (ms) of a TOC "first last leadout off1 ... offN" (75 sectors a second)."""
    try:
        nums = [int(x) for x in (toc or "").replace("+", " ").split()]
    except ValueError:
        return []
    if len(nums) < 4:
        return []
    leadout, offs = nums[2], nums[3:]
    ends = offs[1:] + [leadout]
    return [int(round((e - o) * 1000 / 75)) for o, e in zip(offs, ends)]


def toc_of(lengths_ms) -> str:
    """The TOC a gapless rip of tracks of these lengths gives (first offset 150)."""
    offs, at = [], 150
    for ln in lengths_ms:
        offs.append(at)
        at += int(round(ln * 75 / 1000))
    return " ".join(str(x) for x in [1, len(offs), at] + offs)


def mb_discid(toc: str) -> str:
    """The MusicBrainz disc ID of a TOC (as match_albums.mb_discid)."""
    import base64
    nums = [int(x) for x in toc.split()]
    first, last, leadout, offsets = nums[0], nums[1], nums[2], nums[3:]
    text = f"{first:02X}{last:02X}{leadout:08X}" + "".join(
        f"{(offsets[i] if i < len(offsets) else 0):08X}" for i in range(99))
    digest = hashlib.sha1(text.encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii").replace("+", ".").replace("/", "_").replace("=", "-")


# --------------------------------------------------------------------------
# Real mode: the local MusicBrainz data (mb_local.py) - nothing made up
# --------------------------------------------------------------------------

#: What a real-mode release answer holds (a lookup with every inc the engine asks for).
REAL_INCS = frozenset({"recordings", "artist-credits", "labels", "url-rels", "release-groups", "media",
                       "discids"})
#: A search hit, a disc ID's release, a browse page entry: no tracklists.
REAL_HIT_INCS = REAL_INCS - {"recordings"}


def open_real(path):
    """The data file (mb_data.sqlite) read-only, or None (absent, unreadable, another layout)."""
    return mb_local.open_data(Path(path).expanduser()) if path else None


def real_release(dconn, gid, incs=REAL_INCS) -> dict | None:
    """The WS/2 JSON MusicBrainz gives for release GID, from the data file (mb_local's builder);
    None when the data does not hold it."""
    if dconn is None or not gid:
        return None
    rid = mb_local._resolve(dconn, "release", mb_local.K_RELEASE, gid)
    if rid is None:
        return None
    return mb_local._Builder(dconn).release(rid, set(incs))


def credit_text(credit) -> str:
    """An artist credit (WS/2 list) as one name ("A & B")."""
    return "".join(f"{c.get('name') or ''}{c.get('joinphrase') or ''}" for c in credit or ())


def real_tracks(rel) -> dict:
    """{(medium position, track position as the index counts it - 1, 2, ... of the medium's
    tracks): {title, recording_id, recording_length, length, artist}} of a real release JSON."""
    out = {}
    for m in (rel or {}).get("media") or ():
        for i, t in enumerate(m.get("tracks") or (), 1):
            rec = t.get("recording") or {}
            out[(m["position"], i)] = {"title": t.get("title") or rec.get("title") or "",
                                       "recording_id": rec.get("id"), "recording_length": rec.get("length") or 0,
                                       "length": t.get("length") or 0,
                                       "artist": credit_text(t.get("artist-credit") or rec.get("artist-credit"))}
    return out


def real_year(rel) -> int | None:
    """The year of a real release JSON: its date's, else its release group's first release's."""
    for d in ((rel or {}).get("date"), ((rel or {}).get("release-group") or {}).get("first-release-date")):
        if d and str(d)[:4].isdigit() and int(str(d)[:4]) > 0:
            return int(str(d)[:4])
    return None


def _numeric_json(rel):
    """REL (a release JSON) with every track title starting with a number (numeric_title)."""
    for m in rel.get("media") or ():
        for t in m.get("tracks") or ():
            t["title"] = numeric_title(t.get("title") or "")
            if isinstance(t.get("recording"), dict):
                t["recording"]["title"] = numeric_title(t["recording"].get("title") or "")
    return rel


# --------------------------------------------------------------------------
# Search sidecar (FTS5 over title and artist credit; release group -> releases)
# --------------------------------------------------------------------------

def _sidecar_key(index_path: Path) -> str:
    st = index_path.stat()
    return hashlib.sha1(f"{index_path.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]


def _real_artists(dconn):
    """(release id, gid, "credit | artist name | ...") of every release of the data file, by
    id: its artist credit and its credited artists' own names (MusicBrainz's search fields
    "artist", "creditname" and "artistname")."""
    return dconn.execute(
        "SELECT r.id, r.gid, (SELECT group_concat(x, ' | ') FROM ("
        "  SELECT n.name AS x FROM acn n WHERE n.ac = r.ac"
        "  UNION ALL SELECT a.name FROM acn n JOIN artist a ON a.id = n.artist WHERE n.ac = r.ac)) "
        "FROM release r ORDER BY r.id")


def build_sidecar(index_path, work_dir, progress=print, mb_data=None) -> Path:
    """The search sidecar of INDEX_PATH in WORK_DIR (built once; reused while the index is
    unchanged). Never written next to the index. MB_DATA (real mode): the artist column also
    holds each release's credited artists' names from the data file - a sidecar of its own,
    cached per index and data file."""
    index_path = Path(index_path).expanduser()
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    key = _sidecar_key(index_path)
    if mb_data:
        mb_data = Path(mb_data).expanduser()
        key = "real-" + hashlib.sha1(f"{key}|{_sidecar_key(mb_data)}".encode()).hexdigest()[:16]
    out = work_dir / f"search-{key}.sqlite"
    if out.is_file():
        return out
    dconn = open_real(mb_data) if mb_data else None
    if mb_data and dconn is None:
        raise SystemExit(f"no usable MusicBrainz data file at {mb_data}")
    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    src = ri.open_index(index_path)
    if src is None:
        raise SystemExit(f"no usable release index at {index_path}")
    dst = sqlite3.connect(tmp)
    dst.executescript("""
        PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
        CREATE VIRTUAL TABLE fts USING fts5(title, artist, tokenize='unicode61 remove_diacritics 2',
                                            detail=column, columnsize=0);
        CREATE TABLE rg (rg TEXT, release INTEGER);
        CREATE TABLE tracks (release INTEGER PRIMARY KEY, n INTEGER);
    """)
    n = 0
    cur = src.execute("SELECT id, title, artist_credit_name, release_group_gid, gid FROM release ORDER BY id")
    real = _real_artists(dconn) if dconn is not None else None
    pend = [None, False]                              # (the data file's next row, its end: merged by id)

    def artists(r):
        if real is None:
            return r[2] or ""
        while not pend[1]:
            if pend[0] is None:
                pend[0] = real.fetchone()
                if pend[0] is None:
                    pend[1] = True
                    break
            if pend[0][0] < r[0]:
                pend[0] = None
                continue
            if pend[0][0] == r[0] and mb_local.gid_text(pend[0][1]) == r[4]:
                return " | ".join(x for x in (r[2] or "", pend[0][2] or "") if x)
            break
        return r[2] or ""
    while True:
        rows = cur.fetchmany(50_000)
        if not rows:
            break
        dst.executemany("INSERT INTO fts(rowid, title, artist) VALUES (?,?,?)",
                        [(r[0], r[1] or "", artists(r)) for r in rows])
        dst.executemany("INSERT INTO rg VALUES (?,?)", [(r[3], r[0]) for r in rows if r[3]])
        n += len(rows)
        if progress and n % 500_000 < 50_000:
            progress(f"  search sidecar: {n} releases")
    cur = src.execute("SELECT release, SUM(track_count) FROM medium WHERE is_audio = 1 GROUP BY release")
    while True:
        rows = cur.fetchmany(100_000)
        if not rows:
            break
        dst.executemany("INSERT INTO tracks VALUES (?,?)", rows)
    dst.execute("CREATE INDEX rg_rg ON rg (rg)")
    dst.commit()
    dst.close()
    src.close()
    if dconn is not None:
        dconn.close()
    os.replace(tmp, out)
    return out


_TERM = re.compile(r'(?:(\w+):)?(?:"([^"]*)"|\(([^)]*)\)|([^\s()"]+))')


def parse_query(q: str) -> list[tuple[str, str, str]]:
    """A MusicBrainz Lucene query as TagMender writes it: [(field, kind, text)], kind "phrase" or
    "words" or "term"; terms joined by AND (the only operator TagMender uses)."""
    out = []
    for m in _TERM.finditer(q):
        field, phrase, group, bare = m.group(1), m.group(2), m.group(3), m.group(4)
        if bare is not None and not field and bare.upper() in ("AND", "OR"):
            continue
        field = (field or "").lower()
        if phrase is not None:
            out.append((field, "phrase", phrase))
        elif group is not None:
            words = [w.strip('"') for w in re.split(r"\s+AND\s+|\s+", group) if w and w.upper() != "AND"]
            out.append((field, "words", " ".join(words)))
        else:
            out.append((field, "term", bare))
    return out


def _fts_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[^\W_]+", (text or "").casefold()) if t]   # (no "_": fts5 splits there - a phrase)


def _fts_phrase(col: str | None, text: str) -> str | None:
    """An FTS5 expression: every token of TEXT in column COL (the sidecar keeps no positions:
    a phrase's order is checked after, by contains_phrase)."""
    toks = _fts_tokens(text)
    if not toks:
        return None
    body = "(" + " AND ".join('"' + t.replace('"', '""') + '"' for t in toks) + ")"
    return f"{col} : {body}" if col else body


def contains_phrase(text: str, phrase: str) -> bool:
    """PHRASE's tokens appear in TEXT, in order, side by side (a Lucene phrase match)."""
    a, b = _fts_tokens(text), _fts_tokens(phrase)
    if not b:
        return True
    return any(a[i:i + len(b)] == b for i in range(len(a) - len(b) + 1))


# --------------------------------------------------------------------------
# Hiding releases ("not in the database") without writing the index
# --------------------------------------------------------------------------

_HIDE_VIEWS = (
    ("release", "SELECT * FROM main.release WHERE id NOT IN (SELECT id FROM tmhid.hidden_release)"),
    ("medium", "SELECT * FROM main.medium WHERE release NOT IN (SELECT id FROM tmhid.hidden_release)"),
    ("medium_discid", "SELECT * FROM main.medium_discid WHERE medium NOT IN (SELECT id FROM tmhid.hidden_medium)"),
    ("release_label", "SELECT * FROM main.release_label WHERE release NOT IN (SELECT id FROM tmhid.hidden_release)"),
)


def hidden_db_create(path) -> Path:
    """An (empty) hidden-release list at PATH (a scratch file, never the index)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.executescript("CREATE TABLE IF NOT EXISTS hidden_release (id INTEGER PRIMARY KEY);"
                    "CREATE TABLE IF NOT EXISTS hidden_medium (id INTEGER PRIMARY KEY);"
                    "DELETE FROM hidden_release; DELETE FROM hidden_medium;")
    c.commit()
    c.close()
    return path


def set_hidden(path, full_conn, gids=()) -> list[int]:
    """Hide these releases (by MBID) from every connection given install_hiding(PATH); () shows
    them all again. FULL_CONN: a plain (unhidden) connection to the index. Their release ids."""
    rids = sorted({r for r in (ri.release_id_for_gid(full_conn, g) for g in gids or ()) if r is not None})
    mids = []
    for i in range(0, len(rids), 500):
        part = rids[i:i + 500]
        mids += [r[0] for r in full_conn.execute(
            "SELECT id FROM main.medium WHERE release IN (%s)" % ",".join("?" * len(part)), part)]
    c = sqlite3.connect(path, timeout=30)
    with c:
        c.execute("DELETE FROM hidden_release")
        c.execute("DELETE FROM hidden_medium")
        c.executemany("INSERT OR IGNORE INTO hidden_release VALUES (?)", [(r,) for r in rids])
        c.executemany("INSERT OR IGNORE INTO hidden_medium VALUES (?)", [(m,) for m in mids])
    c.close()
    return rids


def install_hiding(conn, path):
    """CONN (a read-only connection to the index) leaves out the releases PATH lists, now and
    whenever set_hidden changes them. CONN is returned."""
    q = conn.execute("PRAGMA query_only").fetchone()[0]
    conn.execute("PRAGMA query_only=0")                # (the temp schema only: the index is mode=ro)
    try:
        conn.execute("ATTACH DATABASE ? AS tmhid", (f"file:{Path(path).resolve()}?mode=ro",))
        for name, sql in _HIDE_VIEWS:
            conn.execute(f"CREATE TEMP VIEW {name} AS {sql}")
    finally:
        conn.execute(f"PRAGMA query_only={int(q)}")
    return conn


# --------------------------------------------------------------------------
# The stub
# --------------------------------------------------------------------------

class IndexHttp:
    """``get_json(url, host)`` answered from the release index; no network."""

    def __init__(self, index_path, sidecar=None, work_dir=None, limit_default=25, hidden_db=None, mb_data=None):
        self.index_path = Path(index_path).expanduser()
        self.hidden_db = Path(hidden_db) if hidden_db else None      # (install_hiding)
        # (real mode: releases, groups and artists answered from the data file - real titles)
        self.mb_data = Path(mb_data).expanduser() if mb_data else None
        if self.mb_data and open_real(self.mb_data) is None:
            raise RuntimeError(f"no usable MusicBrainz data file at {self.mb_data}")
        self.sidecar = Path(sidecar) if sidecar else build_sidecar(
            self.index_path, work_dir or Path(os.environ.get("TMPDIR", "/tmp")) / "tm-genbench", progress=None,
            mb_data=self.mb_data)
        self._real_cache = {}
        self.db = None                      # (as FakeHttp: no HTTP cache)
        self.calls = []                     # (host, url) of every question, in order
        self.unknown = {}                   # address shape -> count of questions answered empty
        self._local = threading.local()
        self._cache = {}
        self.limit_default = limit_default
        self._artists = {}
        # (releases whose track titles start with a number: a numeric_titles case's, set per case)
        self.numeric_gids = set()

    # (one connection per thread: sqlite3's rule)
    def _conns(self):
        c = getattr(self._local, "c", None)
        if c is None:
            idx = ri.open_index(self.index_path)
            if idx is None:
                raise RuntimeError(f"no usable release index at {self.index_path}")
            if self.hidden_db:
                install_hiding(idx, self.hidden_db)
            side = sqlite3.connect(f"file:{self.sidecar}?mode=ro", uri=True)
            c = self._local.c = (idx, side)
        return c

    def _data(self):
        """This thread's connection to the data file (real mode), else None."""
        if not self.mb_data:
            return None
        d = getattr(self._local, "d", None)
        if d is None:
            d = self._local.d = open_real(self.mb_data)
        return d

    def _real_json(self, gid, with_tracks=True):
        """Release GID from the data file (real mode) - only while the index shows it (a hidden
        release is absent here too); None when not real or not there."""
        if not self.mb_data:
            return None
        gid = (gid or "").lower()
        key = (gid, with_tracks, gid in self.numeric_gids)
        if key not in self._real_cache:
            rel = real_release(self._data(), gid, REAL_INCS if with_tracks else REAL_HIT_INCS)
            if rel is not None and key[2]:
                rel = _numeric_json(rel)
            if len(self._real_cache) > 2000:
                self._real_cache.clear()
            self._real_cache[key] = None if rel is None else json.dumps(rel, ensure_ascii=False)
        txt = self._real_cache[key]
        return None if txt is None else json.loads(txt)

    def get_text(self, url, host):
        self.calls.append((host, url))
        return None

    def get_json(self, url, host):
        self.calls.append((host, url))
        if host != "mb" or "musicbrainz.org/ws/2/" not in url:
            self._note(f"{host}:{url.split('?')[0].rsplit('/', 1)[0][:60]}")
            return None
        path, _, query = url.split("musicbrainz.org/ws/2/", 1)[1].partition("?")
        params = dict(up.parse_qsl(query, keep_blank_values=True))
        parts = [p for p in path.split("/") if p]
        try:
            if parts[:1] == ["release"] and len(parts) == 2:
                return self.release(parts[1])
            if parts[:1] == ["release"] and "query" in params:
                return self.search(params["query"], int(params.get("limit") or self.limit_default))
            if parts[:1] == ["release"] and "release-group" in params:
                return self.group_releases(params["release-group"], "recordings" in params.get("inc", ""))
            if parts[:1] == ["artist"] and len(parts) == 2:
                got = self.real_artist(parts[1])
                if got is not None:
                    return got
                name = self._artists.get(parts[1])
                return {"id": parts[1], "name": name, "sort-name": name, "type": None, "relations": [],
                        "aliases": []} if name else None
            if parts[:1] == ["release-group"] and len(parts) == 2:
                return self.release_group(parts[1])
            if parts[:1] == ["discid"]:
                return self.discid(parts[1] if len(parts) > 1 else "", params.get("toc", ""))
        except sqlite3.Error as exc:
            self._note(f"error:{type(exc).__name__}")
            return None
        self._note("mb:" + "/".join(parts[:1]) + ("?" + ",".join(sorted(params)) if params else ""))
        return {"releases": [], "recordings": [], "artists": [], "release-groups": [], "count": 0}

    def reset(self):
        """Forget what was looked up (the hidden releases changed: a new case)."""
        self._cache.clear()

    def _note(self, key):
        self.unknown[key] = self.unknown.get(key, 0) + 1

    # ---- release ---------------------------------------------------------
    def _info(self, gid):
        gid = (gid or "").lower()
        if gid in self._cache:
            return self._cache[gid]
        idx, _side = self._conns()
        rid = ri.release_id_for_gid(idx, gid)
        info = ri.release_info(idx, rid) if rid is not None else None
        if len(self._cache) > 5000:
            self._cache.clear()
        self._cache[gid] = info
        return info

    def _credit(self, name):
        name = name or "[unknown]"
        self._artists[artist_id(name)] = name
        return [{"name": name, "joinphrase": "",
                 "artist": {"id": artist_id(name), "name": name, "sort-name": name}}]

    def _group(self, info):
        rg = info.get("release_group_gid") or _uuid("rg", info["gid"])
        y = group_year(info.get("release_group_gid"), info["gid"])
        return {"id": rg, "title": info.get("title") or "", "primary-type": "Album", "secondary-types": [],
                "first-release-date": f"{y}"}

    def real_artist(self, aid):
        """Artist AID from the data file (real mode), else None."""
        d = self._data()
        if d is None:
            return None
        try:
            row = d.execute("SELECT id FROM artist WHERE gid = ?", (mb_local.gid_bytes(aid),)).fetchone()
        except ValueError:
            return None
        a = mb_local._Builder(d).artist(row[0]) if row else None
        return dict(a, relations=[], aliases=[]) if a else None

    def release_json(self, info, with_tracks=True) -> dict:
        real = self._real_json(info["gid"], with_tracks)
        if real is not None:
            real.setdefault("track-count", sum(m["track_count"] or 0 for m in info["media"]))
            return real
        gid, artist = info["gid"], info.get("artist") or ""
        y = group_year(info.get("release_group_gid"), gid)
        names = release_tracks(info, numeric=gid in self.numeric_gids) if with_tracks else {}
        media = []
        for m in info["media"]:
            mj = {"position": m["position"], "format": m["format"], "title": m["title"] or "",
                  "track-count": m["track_count"], "discs": [{"id": d} for d in m["discids"]]}
            if with_tracks:
                tracks = []
                lens = m["lengths_ms"] or [0] * (m["track_count"] or 0)
                for i, ln in enumerate(lens, 1):
                    t, rec = names[(m["position"], i)]
                    tr = {"id": track_id(gid, m["position"], i), "position": i, "number": str(i), "title": t,
                          "length": ln or None,
                          "recording": {"id": rec, "title": t,
                                        "length": ln or None, "artist-credit": self._credit(artist)},
                          "artist-credit": self._credit(artist)}
                    tracks.append(tr)
                mj["tracks"] = tracks
            media.append(mj)
        rel = {"id": gid, "title": info.get("title") or "", "status": info.get("status") or "Official",
               "date": f"{y}", "barcode": info.get("barcode") or "", "disambiguation": "",
               "artist-credit": self._credit(artist),
               "release-group": self._group(info),
               "label-info": [{"catalog-number": c, "label": {"id": _uuid("label", c), "name": "[no label]"}} for c in info.get("catnos") or ()],
               "relations": [{"type": "discogs", "url": {"resource": f"https://www.discogs.com/release/{d}"}}
                             for d in info.get("discogs_ids") or ()],
               "media": media, "track-count": sum(m["track_count"] or 0 for m in info["media"]),
               "text-representation": {"script": "Latn", "language": "eng"}}
        return rel

    def release(self, gid):
        info = self._info(gid)
        return self.release_json(info) if info else None

    def _hit(self, info, score):
        r = self.release_json(info, with_tracks=False)
        r["score"] = score
        r["count"] = len(info["media"])
        return r

    # ---- search ----------------------------------------------------------
    def search(self, query, limit=25):
        idx, side = self._conns()
        terms = parse_query(query)
        fts, ids_sets, tracks, fmt, phrases = [], [], None, None, []
        for field, kind, text in terms:
            if field in ("release", "releaseaccent", "alias"):
                p = _fts_phrase("title", text)
                if p:
                    fts.append(p)
                    if kind == "phrase":
                        phrases.append(("title", text))
            elif field in ("artist", "artistname", "creditname"):
                p = _fts_phrase("artist", text)
                if p:
                    fts.append(p)
                    phrases.append(("artist", text))
            elif field == "":
                p = _fts_phrase(None, text)
                if p:
                    fts.append(p)
                    phrases.append((None, text))
            elif field == "barcode":
                ids_sets.append(set(ri.releases_by_barcode(idx, text)))
            elif field == "catno":
                ids_sets.append(set(ri.releases_by_catno(idx, text)))
            elif field == "tracks" and text.isdigit():
                tracks = int(text)
            elif field == "format":
                fmt = text.casefold().strip('"')
            elif field in ("asin", "label", "reid", "rgid", "arid", "laid", "discids"):
                # (the index has no ASINs or label names: as MusicBrainz finds nothing for a field it
                # cannot match, the query finds nothing)
                if field in ("asin", "reid", "rgid", "arid", "laid", "discids"):
                    return {"releases": [], "count": 0}
            # date:, status:, country: ... - the index has no dates: not a filter here
        cand: list[int] | None = None
        if fts:
            expr = " AND ".join(f"({x})" for x in fts)
            try:
                rows = side.execute("SELECT rowid, title, artist FROM fts WHERE fts MATCH ? LIMIT 20000",
                                    (expr,)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            # (phrases in order; then ranked as a search engine would: the title asked for whole
            # first, then the titles with the fewest other words; ties by id - reproducible)
            rows = [r for r in rows if all(
                contains_phrase(r[1] if col == "title" else r[2] if col == "artist" else f"{r[1]} | {r[2]}", ph)
                for col, ph in phrases)]
            want = [ph for col, ph in phrases if col == "title"] or [" ".join(
                t for f, k, t in terms if f in ("release", "releaseaccent", "alias"))]
            wt = _fts_tokens(want[0]) if want else []

            def rank(r):
                tt = _fts_tokens(r[1])
                return (tt != wt, abs(len(tt) - len(wt)), r[0])
            rows.sort(key=rank)
            cand = [r[0] for r in rows[:400]]
            phrases = []                                  # (checked)
        for s in ids_sets:
            cand = sorted(s) if cand is None else [c for c in cand if c in s]
        if not cand:
            return {"releases": [], "count": 0}
        if tracks is not None:
            have = dict(side.execute("SELECT release, n FROM tracks WHERE release IN (%s)"
                                     % ",".join("?" * len(cand)), cand).fetchall())
            cand = [c for c in cand if have.get(c) == tracks]
        out = []
        for c in cand:
            info = ri.release_info(idx, c)
            if not info:
                continue
            if any(not (contains_phrase(info.get("title") or "", ph) if col == "title" else
                        contains_phrase(info.get("artist") or "", ph) if col == "artist" else
                        contains_phrase(f"{info.get('title') or ''} | {info.get('artist') or ''}", ph))
                   for col, ph in phrases):
                continue
            if fmt and not any((fmt in (m["format"] or "").casefold()) or (fmt == "vinyl" and is_vinyl(m["format"]))
                               for m in info["media"]):
                continue
            out.append(self._hit(info, max(10, 100 - 3 * len(out))))
            if len(out) >= limit:
                break
        return {"releases": out, "count": len(out), "offset": 0}

    # ---- disc IDs ----------------------------------------------------------
    def discid(self, did, toc):
        """/discid/<id>?toc=: the releases this disc ID is attached to in the index (exact), else
        - as MusicBrainz's fuzzy TOC look-up - releases with a medium of these track lengths
        (no "id" in the answer: no proof)."""
        idx, _side = self._conns()
        rels = [r[0] for r in idx.execute(
            "SELECT DISTINCT m.release FROM medium_discid d JOIN medium m ON m.id = d.medium WHERE d.discid = ?",
            (did,))]
        if rels:
            infos = [i for i in (ri.release_info(idx, r) for r in rels[:50]) if i]
            return {"id": did, "releases": [self.release_json(i, with_tracks=False) for i in infos]}
        lengths = toc_lengths(toc)
        if not lengths:
            return None
        hits = []
        for m in ri.media_for_disc(idx, lengths):
            if m["release"] not in hits:
                hits.append(m["release"])
            if len(hits) >= 25:
                break
        infos = [i for i in (ri.release_info(idx, r) for r in hits) if i]
        if not infos:
            return None
        return {"releases": [self.release_json(i, with_tracks=False) for i in infos], "release-count": len(infos)}

    # ---- release groups --------------------------------------------------
    def group_releases(self, rg, with_tracks=False):
        idx, side = self._conns()
        ids = [r[0] for r in side.execute("SELECT release FROM rg WHERE rg = ? LIMIT 100", (rg.lower(),))]
        infos = [i for i in (ri.release_info(idx, x) for x in ids) if i]
        rels = [self.release_json(i) if with_tracks else self._hit(i, 100) for i in infos]
        return {"releases": rels, "release-count": len(rels), "release-offset": 0}

    def release_group(self, rg):
        idx, side = self._conns()
        row = side.execute("SELECT release FROM rg WHERE rg = ? LIMIT 1", (rg.lower(),)).fetchone()
        info = ri.release_info(idx, row[0]) if row else None
        if not info:
            return None
        d = self._data()
        if d is not None:
            rgid = mb_local._resolve(d, "release_group", mb_local.K_RG, rg)
            if rgid is not None:
                b = mb_local._Builder(d)
                g = b.release_group(rgid, {"artist-credits"})
                g.update({"relations": b.url_rels(mb_local.K_RG, rgid), "genres": [], "tags": []})
                return g
        g = self._group(info)
        g.update({"relations": [], "genres": [], "tags": [], "artist-credit": self._credit(info.get("artist"))})
        return g
