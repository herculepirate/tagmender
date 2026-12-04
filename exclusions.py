"""exclusions.py - Ignore and Skip rules, shared by every TagMender tool.

A rule says which files or albums TagMender leaves alone:

  Ignore  excluded persistently, for as long as the rule still applies (the item
          is remembered, so watched folders do not queue it again until its files
          or the rules change);
  Skip    left out of the current job only (looked at again next time).

  target  "file"  - only the matching files;
          "album" - every file of the matching album. An album is the files that
          share an album (and album artist) tag, or, once identified, the matched
          release; never simply every file in the same folder.

Conditions test fields of the files or of the identified release:
  album, title (track title), artist, albumartist, genre, filename, folder,
  path, format, and tag:<NAME> for any other tag.
Operators: contains, equals, starts_with, ends_with (literal text, case-insensitive
by default: "[no vox]" means those exact characters), and glob or regex only when
chosen. Conditions combine with {"all": [...]} (AND) and {"any": [...]} (OR),
nested as deep as needed; "not": true inverts one condition.

Rules live in ~/.config/tagmender/exclusions.json (global) and in profiles
(~/.config/tagmender/profiles/<name>.json, key "exclusions"). Remembered ignores
and "process anyway" overrides live in ~/.local/state/tagmender/state.db.
"""
from __future__ import annotations

import contextvars
import fnmatch
import hashlib
import json
import marshal
import os
import re
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import mutagen

import stagetimes

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "tagmender"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "tagmender"
AUDIO_EXT = {".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".oga", ".wv", ".ape", ".wav", ".aiff", ".aif",
             ".dsf", ".dff", ".wma", ".mpc", ".aac", ".alac"}
FIELDS = ("album", "title", "artist", "albumartist", "genre", "filename", "folder", "path", "format")
OPS = ("contains", "equals", "starts_with", "ends_with", "glob", "regex")
ACTIONS = ("ignore", "skip")
TARGETS = ("file", "album")

# Shipped once, the first time rules are read (it replaces TagMender's earlier
# built-in "[no vox]" handling, so it can be switched off or changed).
DEFAULT_RULES = [{
    "id": "no-vox", "name": "[no vox] instrumental editions", "enabled": True,
    "action": "ignore", "target": "album",
    "when": {"any": [{"field": "album", "op": "contains", "value": "[no vox]"},
                     {"field": "folder", "op": "contains", "value": "[no vox]"},
                     {"field": "path", "op": "regex", "value": r"(?<![a-z])no[ ._-]?vox(?![a-z])"}]},
}]


class RuleError(ValueError):
    """A rule that cannot work (unknown field or operator, broken pattern)."""


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------
@dataclass
class Rule:
    id: str
    name: str
    action: str
    target: str
    when: dict
    enabled: bool = True
    scope: str = "global"                       # "global" or the profile's name

    @staticmethod
    def from_dict(d, scope="global"):
        when = d.get("when")
        if when is None:                                   # flat form: conditions + match all/any
            when = {"any" if d.get("match") == "any" else "all": d.get("conditions") or []}
        r = Rule(id=str(d.get("id") or _slug(d.get("name") or "rule")), name=d.get("name") or d.get("id") or "rule",
                 action=d.get("action", "skip"), target=d.get("target", "file"), when=when,
                 enabled=bool(d.get("enabled", True)), scope=scope)
        r.validate()
        return r

    def to_dict(self):
        return {"id": self.id, "name": self.name, "enabled": self.enabled, "action": self.action,
                "target": self.target, "when": self.when}

    def validate(self):
        if self.action not in ACTIONS:
            raise RuleError(f"rule {self.id}: action must be one of {', '.join(ACTIONS)}")
        if self.target not in TARGETS:
            raise RuleError(f"rule {self.id}: target must be one of {', '.join(TARGETS)}")
        _validate(self.when, self.id)

    def describe(self):
        return f"{self.name} ({self.id})"


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).casefold()).strip("-") or "rule"


def _validate(node, rid):
    if not isinstance(node, dict):
        raise RuleError(f"rule {rid}: a condition must be an object")
    for key in ("all", "any"):
        if key in node:
            if not isinstance(node[key], list) or not node[key]:
                raise RuleError(f"rule {rid}: '{key}' needs a list of conditions")
            for child in node[key]:
                _validate(child, rid)
            return
    f, op = node.get("field", ""), node.get("op", "contains")
    if f not in FIELDS and not f.startswith("tag:"):
        raise RuleError(f"rule {rid}: unknown field '{f}' (use {', '.join(FIELDS)} or tag:NAME)")
    if op not in OPS:
        raise RuleError(f"rule {rid}: unknown operator '{op}' (use {', '.join(OPS)})")
    if "value" not in node:
        raise RuleError(f"rule {rid}: condition on '{f}' has no value")
    if op == "regex":
        try:
            re.compile(str(node["value"]))
        except re.error as exc:
            raise RuleError(f"rule {rid}: bad regular expression {node['value']!r}: {exc}") from exc


def _read_json(path):
    """The file's JSON; None when there is no such file. A file that is there but cannot be
    read as JSON (a hand edit with a stray comma) is an error - never taken for a missing
    one and overwritten with the defaults (the user's rules would be lost)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuleError(f"{path} cannot be read: {exc}") from None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise RuleError(f"{path} is not valid JSON ({exc}); fix it, or move it away to start again "
                        "with the default rules - it is left as it is") from None


def rules_file():
    return CONFIG_DIR / "exclusions.json"


def profile_file(profile):
    return CONFIG_DIR / "profiles" / f"{profile}.json"


def _raw_rules(scope="global", create_defaults=True):
    if scope == "global":
        data = _read_json(rules_file())
        if data is None:
            data = {"rules": DEFAULT_RULES if create_defaults else []}
            if create_defaults:
                _write(rules_file(), data)
        return data
    data = _read_json(profile_file(scope)) or {"name": scope}
    data.setdefault("exclusions", [])
    return data


def _write(path, data):
    """Whole or not at all: a temp file of this process, synced, renamed over path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_rules(profile=None, include_disabled=False):
    """Global rules, then the profile's (profile: argument, else $TAGMENDER_PROFILE)."""
    profile = profile if profile is not None else os.environ.get("TAGMENDER_PROFILE") or None
    out = [Rule.from_dict(d, "global") for d in _raw_rules("global").get("rules", [])]
    if profile:
        out += [Rule.from_dict(d, profile) for d in _raw_rules(profile).get("exclusions", [])]
    return out if include_disabled else [r for r in out if r.enabled]


def save_rule(rule, scope="global"):
    data = _raw_rules(scope)
    key = "rules" if scope == "global" else "exclusions"
    lst = [d for d in data.get(key, []) if d.get("id") != rule.id]
    lst.append(rule.to_dict())
    data[key] = lst
    _write(rules_file() if scope == "global" else profile_file(scope), data)


def remove_rule(rule_id, scope="global"):
    data = _raw_rules(scope)
    key = "rules" if scope == "global" else "exclusions"
    before = len(data.get(key, []))
    data[key] = [d for d in data.get(key, []) if d.get("id") != rule_id]
    _write(rules_file() if scope == "global" else profile_file(scope), data)
    return before != len(data[key])


def set_enabled(rule_id, enabled, scope="global"):
    data = _raw_rules(scope)
    key = "rules" if scope == "global" else "exclusions"
    hit = False
    for d in data.get(key, []):
        if d.get("id") == rule_id:
            d["enabled"] = bool(enabled)
            hit = True
    if hit:
        _write(rules_file() if scope == "global" else profile_file(scope), data)
    return hit


def rules_hash(rules):
    """Changes whenever an enabled rule changes: remembered ignores are then re-checked."""
    blob = json.dumps(sorted((r.scope, r.to_dict()) for r in rules if r.enabled), sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


# --------------------------------------------------------------------------
# Metadata of a file, for the conditions
# --------------------------------------------------------------------------
_ID3 = {"TALB": "album", "TIT2": "title", "TPE1": "artist", "TPE2": "albumartist", "TCON": "genre",
        "TRCK": "tracknumber", "TPOS": "discnumber", "TCMP": "compilation"}
_MP4 = {"\xa9alb": "album", "\xa9nam": "title", "\xa9ART": "artist", "aART": "albumartist", "\xa9gen": "genre",
        "trkn": "tracknumber", "disk": "discnumber", "cpil": "compilation"}


# While meta_memo() is active (one identification, one album's plan) read_meta remembers each
# file's metadata by (path, size, mtime, inode, ctime): the gates, the album keys and the
# planner ask for the same unchanged file over and over, each a full metadata read; a file
# edited meanwhile has other stamps and is read again.
# meta_memo(store) keeps them in STORE, a dict that outlives the block (the watcher's passes,
# the app's List first then Look Up): an unchanged file is not opened again on the next pass.
# A file whose metadata is large (its pictures as text) is only remembered for one inner
# meta_memo() block (one identification), never in the long-lived store. prune: on leaving
# the block (a pass that ended, not one that failed), what it never asked for (files gone or
# changed) is dropped from the store - every such entry (True), or only those inside the
# folders the pass read whole (a list of them: PRF-2, a listing of one folder keeps the rest
# of the library's).
# PRF-2: an entry is trusted while the file's stamps are the same, pass after pass: a library
# of 90,000 files on a network share takes over an hour to read, so a store that forgot by
# the half hour, or held fewer files than the library, had every file opened again on the next
# pass. The stamps miss some edits: on FAT/exFAT the ctime does not change when a file is
# written, and a tagger told to keep the modification time (and the size: a padded tag) leaves
# every stamp as it was. So an entry is still read again after META_STORE_AGE - a working day:
# the passes of one session read a file once, and such an edit is seen by the next day's.
# The store holds META_STORE_CAP files at most (the ones stored longest ago are dropped):
# more than a large library, each kept compressed (well under 1 kB for a typical file's tags:
# tens of MB for a library, a few hundred at the cap).
_META_MEMO = contextvars.ContextVar("tagmender_meta_memo", default=None)
META_STORE_MAX = 64 * 1024              # (characters of one file's metadata kept in a store)
META_STORE_AGE = 8 * 3600.0             # (seconds an entry of a long-lived store is trusted)
META_STORE_CAP = 500_000                # (files a long-lived store holds at most)
_META_STORE_LOCK = threading.Lock()     # (the app's store is shared by its worker threads)


class _Memo:
    __slots__ = ("store", "local", "seen")

    def __init__(self, store, local, seen):
        self.store, self.local, self.seen = store, local, seen


def _meta_size(meta) -> int:
    return sum(len(k) + sum(len(v) for v in vals) for k, vals in meta.items())


@contextmanager
def meta_memo(store=None, prune=False):
    cur = _META_MEMO.get()
    if cur is not None and (store is None or cur.store is store):
        if store is None and cur.local is None:      # (one identification inside a long-lived store)
            token = _META_MEMO.set(_Memo(cur.store, {}, cur.seen))
            try:
                yield
            finally:
                _META_MEMO.reset(token)
            return
        yield                                        # (nested: the outer block's memo)
        return
    if store is None:
        memo = _Memo(None, {}, None)
    else:
        memo = _Memo(store, None, set())
    token = _META_MEMO.set(memo)
    _ended = [False]
    try:
        yield
        _ended[0] = True
    finally:
        _META_MEMO.reset(token)
        if store is not None and prune and _ended[0]:
            _prune(store, memo.seen, None if prune is True else prune)


def _prune(store, seen, roots=None):
    """Drop the entries of STORE a pass did not ask for (SEEN): all of them, or only those of
    files inside ROOTS (the folders the pass read whole)."""
    if roots is not None:
        roots = [str(r).rstrip(os.sep) for r in roots]
        roots = [(r, r + os.sep) for r in roots]
    with _META_STORE_LOCK:
        for k in list(store):
            if k in seen:
                continue
            if roots is not None:
                where = str(k[0]) if isinstance(k, tuple) and k else ""
                if not any(where == r or where.startswith(sub) for r, sub in roots):
                    continue
            store.pop(k, None)


def read_meta(path):
    """{field: [values]} for one file: its tags (all of them, lower-case names)
    plus filename, folder, path and format. Never raises."""
    memo = _META_MEMO.get()
    if memo is None:
        return _read_meta(path)
    try:
        st = os.stat(path)
        key = (str(path), st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)
    except OSError:
        return _read_meta(path)
    if memo.seen is not None:
        memo.seen.add(key)
    meta = None
    if memo.store is not None:
        # (stored as (when, meta packed); one stored longer than META_STORE_AGE is read again)
        entry = memo.store.get(key)
        if entry is not None and 0 <= time.time() - entry[0] <= META_STORE_AGE:
            meta = _unpack(entry[1])
            if meta is not None:
                return meta                              # (a fresh dict: callers may change theirs)
    if meta is None and memo.local is not None:
        meta = memo.local.get(key)
    if meta is None:
        meta = _read_meta(path)
        if memo.store is not None and _meta_size(meta) <= META_STORE_MAX:
            _store_meta(memo.store, key, meta)
        elif memo.local is not None:
            memo.local[key] = meta
    return {k: list(v) for k, v in meta.items()}       # (a copy: callers may change theirs)


def _pack(meta):
    """META as a long-lived store keeps it: compressed (PRF-2: a tenth of its size in memory);
    as it is when it cannot be packed."""
    try:
        return zlib.compress(marshal.dumps(meta), 1)
    except (ValueError, TypeError):
        return meta


def _unpack(packed):
    """A fresh {field: [values]} of a stored entry (None when it cannot be read back)."""
    if isinstance(packed, bytes):
        try:
            return marshal.loads(zlib.decompress(packed))
        except (ValueError, TypeError, EOFError, zlib.error):
            return None
    return {k: list(v) for k, v in packed.items()}


def _store_meta(store, key, meta):
    """Keep META in a long-lived store, as stored now (last in its order), dropping the
    entries stored longest ago beyond META_STORE_CAP."""
    with _META_STORE_LOCK:
        store.pop(key, None)
        store[key] = (time.time(), _pack(meta))
        while len(store) > META_STORE_CAP:
            store.pop(next(iter(store)))


_STORE_MAGIC = b"TMtags1\n"


def store_file() -> Path:
    """Where the app keeps the tags it remembers between runs (SPD-7)."""
    return Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "tagmender" / "remembered-tags.bin"


def load_store(store, path=None) -> int:
    """The tags remembered by an earlier run into STORE (SPD-7: a restart read the whole library
    again; Picard, beets and Plex keep theirs too). Only entries still trusted (META_STORE_AGE)
    and well formed; anything else - a missing, old or broken file - is nothing. How many."""
    path = Path(path) if path is not None else store_file()
    try:
        with open(path, "rb") as fh:
            if fh.read(len(_STORE_MAGIC)) != _STORE_MAGIC:
                return 0
            got = marshal.load(fh)
    except (OSError, EOFError, ValueError, TypeError):
        return 0
    if not isinstance(got, dict):
        return 0
    now, n = time.time(), 0
    with _META_STORE_LOCK:
        for k, v in got.items():
            if (isinstance(k, tuple) and len(k) == 5 and isinstance(v, tuple) and len(v) == 2
                    and isinstance(v[0], float) and 0 <= now - v[0] <= META_STORE_AGE and isinstance(v[1], bytes)):
                store.setdefault(k, v)
                n += 1
    return n


def save_store(store, path=None) -> bool:
    """STORE kept for the next run (load_store), written whole and then put in place, so a run
    stopped meanwhile leaves the last one. Never raises."""
    path = Path(path) if path is not None else store_file()
    with _META_STORE_LOCK:
        snap = {k: v for k, v in store.items() if isinstance(v, tuple) and isinstance(v[1], bytes)}
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.write(_STORE_MAGIC)
            marshal.dump(snap, fh)
        os.replace(tmp, path)
        return True
    except (OSError, ValueError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


READ_THREADS = 8                        # (files whose tags are read at once: read_many)
_READ_POOL = None
_READ_POOL_LOCK = threading.Lock()


def _read_pool():
    global _READ_POOL
    with _READ_POOL_LOCK:
        if _READ_POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _READ_POOL = ThreadPoolExecutor(READ_THREADS, thread_name_prefix="tagmender-tags")
        return _READ_POOL


def read_many(files) -> dict:
    """{file: read_meta(file)} of FILES, in their order, READ_THREADS read at once (SPD-8: one at a
    time, each a network round trip or several, as Picard reads files on a thread pool). The
    remembered tags (meta_memo) are the caller's; the time spent is its "tags" stage."""
    files = list(dict.fromkeys(files))
    if len(files) < 4:
        return {f: read_meta(f) for f in files}

    here = contextvars.copy_context()           # (the caller's: its remembered tags)

    def one(f):
        return here.copy().run(_one_read, f)
    with stagetimes.stage("tags"):
        return dict(zip(files, _read_pool().map(one, files)))


def _one_read(f):
    stagetimes._CUR.set(None)                    # (a timer is one thread's: the caller's stage counts)
    return read_meta(f)


def _read_meta(path):
    """_read_file_meta, charged to the "tags" stage of an album being timed (stagetimes)."""
    with stagetimes.stage("tags"):
        return _read_file_meta(path)


# PRF-2: a picture or other binary item among the tags is no text: its value is "[binary data
# (N bytes)]" (as mutagen names an ASF one), never the picture's bytes written out as text - an
# APEv2 cover, an ID3 frame carrying bytes (APIC, GEOB, PRIV: a DJ program's data, UFID, MCDI),
# an MP4 covr or other non-text bytes, a Vorbis METADATA_BLOCK_PICTURE (base64). Text frames and
# text in bytes (an MP4 free-form tag's UTF-8) stay text. Nothing reads such data from here
# (artwork reads the files itself); written out, one picture or DJ frame made a file's
# metadata too large to be remembered (META_STORE_MAX), so every such track was opened again on
# each pass.
_PICTURE_FIELDS = {"metadata_block_picture", "coverart"}


def _binary_text(key, value):
    """The text a binary tag value stands as ("[binary data (N bytes)]"); None for text."""
    try:
        from mutagen.apev2 import APEBinaryValue
        from mutagen.mp4 import MP4Cover, MP4FreeForm, AtomDataType
    except ImportError:                              # pragma: no cover
        return None
    data = getattr(value, "data", None)
    if isinstance(value, APEBinaryValue):
        n = len(value.value)
    elif isinstance(value, MP4Cover):
        n = len(value)
    elif isinstance(data, (bytes, bytearray)) and not hasattr(value, "text"):
        n = len(data)                                # (an ID3 frame of bytes: APIC, GEOB, PRIV, UFID ...)
    elif isinstance(value, (bytes, bytearray)):
        if isinstance(value, MP4FreeForm) and value.dataformat in (AtomDataType.UTF8, AtomDataType.UTF16):
            return None                              # (a free-form tag's text)
        try:
            text = bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and not any(c < " " and c not in "\t\n\r" for c in text):
            return None                              # (text, as bytes)
        n = len(value)
    elif isinstance(value, str) and str(key).casefold() in _PICTURE_FIELDS:
        n = len(value) * 3 // 4                      # (base64: the picture's own size)
    else:
        return None
    return f"[binary data ({n} bytes)]"


def _flac_comments(p):
    """[(key lower-cased, [values])] of a FLAC file's Vorbis comment, read from its block headers
    and that block alone - the pictures and padding skipped, never read (SPD-4: mutagen reads
    every picture whole, 0.3-1 MB a track, 45 MB/s for many minutes for a library over a network
    share). None when the file is not plainly a FLAC this reader knows (mutagen reads it then)."""
    import struct
    with open(p, "rb", buffering=0) as fh:
        head = fh.read(10)
        at = 0
        if head[:3] == b"ID3" and len(head) == 10:      # (an ID3 tag before it: skipped, as mutagen does)
            at = 10 + ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 | (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
            if head[5] & 0x10:
                at += 10
            fh.seek(at)
            head = fh.read(4)
        if head[:4] != b"fLaC":
            return None
        fh.seek(at + 4)
        comment = None
        for _ in range(1024):
            bh = fh.read(4)
            if len(bh) < 4:
                return None
            last, kind, size = bh[0] & 0x80, bh[0] & 0x7F, int.from_bytes(bh[1:4], "big")
            if kind == 4:
                if comment is not None:
                    return None                          # (two comment blocks: mutagen's way)
                comment = fh.read(size)
                if len(comment) < size:
                    return None
            elif kind == 127:
                return None
            else:
                fh.seek(size, 1)
            if last:
                break
        else:
            return None
    if comment is None:
        return []
    try:
        n = struct.unpack_from("<I", comment, 0)[0]
        i = 4 + n
        count = struct.unpack_from("<I", comment, i)[0]
        i += 4
        out = {}
        for _ in range(count):
            n = struct.unpack_from("<I", comment, i)[0]
            i += 4
            raw = comment[i:i + n]
            if len(raw) < n:
                return None
            i += n
            k, eq, v = raw.partition(b"=")
            if not eq:
                return None                              # (a broken comment: mutagen decides)
            key = k.decode("ascii").lower()
            if not key or any(c < " " or c > "}" or c == "=" for c in key):
                return None
            out.setdefault(key, []).append(v.decode("utf-8", "replace"))
    except (struct.error, UnicodeDecodeError):
        return None
    return list(out.items())


def _read_file_meta(path):
    p = Path(path)
    meta = {"filename": [p.name], "folder": [p.parent.name], "path": [str(p)],
            "format": [p.suffix.lower().lstrip(".")]}
    items = None
    if meta["format"][0] == "flac":
        try:
            items = _flac_comments(p)
        except OSError:
            items = None
    if items is not None:
        meta["format"].append("flac")
    else:
        try:
            f = mutagen.File(p)
        except Exception:
            f = None
        if f is None:
            return meta
        meta["format"].append(type(f).__name__.lower())
        tags = getattr(f, "tags", None) or {}
        try:
            items = list(tags.items())
        except Exception:
            items = []
    for k, v in items:
        key = str(k)
        vals = v if isinstance(v, list) else [v]
        text = []
        for x in vals:
            x = getattr(x, "text", x)
            for y in (x if isinstance(x, list) else [x]):
                pic = _binary_text(key, y)
                if pic is not None:
                    text.append(pic)
                    continue
                if isinstance(y, (bytes, bytearray)):
                    y = y.decode("utf-8", "ignore")
                if isinstance(y, tuple):
                    y = "/".join(str(z) for z in y)
                text.append(str(y))
        name = _ID3.get(key[:4]) if key[:4] in _ID3 else _MP4.get(key)
        if key.startswith("TXXX:"):
            name = key[5:].casefold()
        elif key.startswith("----:com.apple.iTunes:"):
            name = key.split(":", 2)[2].casefold()
        name = name or key.casefold()
        meta.setdefault(name, []).extend(t for t in text if t)
    return meta


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------
def _test(op, value, wanted, case_sensitive):
    v, w = (value, wanted) if case_sensitive else (value.casefold(), wanted.casefold())
    if op == "contains":
        return w in v
    if op == "equals":
        return v == w
    if op == "starts_with":
        return v.startswith(w)
    if op == "ends_with":
        return v.endswith(w)
    if op == "glob":
        return fnmatch.fnmatchcase(v, w)
    if op == "regex":
        return re.search(wanted, value, 0 if case_sensitive else re.IGNORECASE) is not None
    return False


def matches(node, meta):
    """Does a condition tree hold for this metadata? Multi-valued fields match if any value does."""
    if "all" in node:
        return all(matches(c, meta) for c in node["all"])
    if "any" in node:
        return any(matches(c, meta) for c in node["any"])
    f = node["field"]
    key = f[4:].casefold() if f.startswith("tag:") else f
    values = meta.get(key) or []
    hit = any(_test(node.get("op", "contains"), str(v), str(node["value"]), bool(node.get("case_sensitive")))
              for v in values)
    return (not hit) if node.get("not") else hit


@dataclass
class Exclusion:
    action: str                       # "ignore" or "skip"
    rule: Rule
    where: str = ""                   # what matched: a file name, or "identified release"

    @property
    def label(self):
        return "Ignored" if self.action == "ignore" else "Skipped"

    def reason(self):
        return f"{self.label} by rule '{self.rule.name}'" + (f" ({self.where})" if self.where else "")


@dataclass
class Decision:
    excluded: dict = field(default_factory=dict)        # path -> Exclusion
    kept: list = field(default_factory=list)

    @property
    def all_excluded(self):
        return bool(self.excluded) and not self.kept

    def summary(self):
        """The exclusion that applies to the whole album (all files), or None."""
        if not self.all_excluded:
            return None
        ex = list(self.excluded.values())
        return next((e for e in ex if e.action == "ignore"), ex[0])


def album_key(meta):
    """Files of one album share album + album artist tags; untagged files are
    grouped by folder until identified."""
    album = (meta.get("album") or [""])[0].strip().casefold()
    artist = ((meta.get("albumartist") or meta.get("artist") or [""])[0]).strip().casefold()
    if album:
        return ("tags", artist, album)
    return ("folder", (meta.get("path") or [""])[0].rsplit("/", 1)[0])


def _overridden(path, overrides):
    """PATH is an overridden folder or file, or lies inside one (not a mere name prefix)."""
    p = str(Path(path).expanduser().resolve())
    return any(p == o or p.startswith(o.rstrip(os.sep) + os.sep) for o in overrides)


def evaluate(paths, rules=None, release=None, overrides=None, metas=None):
    """Which of these files the rules exclude.

    File rules test each file. Album rules test each album (its files grouped by
    album_key); when `release` (identified metadata, e.g. {"album": [...],
    "albumartist": [...], "genre": [...]}) is given, the files are one album and
    its metadata is tested too. Files under a "process anyway" override are kept."""
    rules = load_rules() if rules is None else rules
    overrides = overrides or set()
    metas = metas or {}
    paths = [Path(p) for p in paths]
    if not any(r.enabled for r in rules):            # (nothing can exclude: no file is opened)
        return Decision(kept=paths)
    meta = {p: metas.get(p) or read_meta(p) for p in paths}
    dec = Decision()
    groups = {}
    for p in paths:
        groups.setdefault(("release",) if release is not None else album_key(meta[p]), []).append(p)
    for p in paths:
        if _overridden(p, overrides):
            continue
        for r in rules:
            if r.enabled and r.target == "file" and matches(r.when, meta[p]):
                dec.excluded[p] = Exclusion(r.action, r, p.name)
                break
    for key, members in groups.items():
        live = [p for p in members if not _overridden(p, overrides)]
        if not live:
            continue
        for r in rules:
            if not (r.enabled and r.target == "album"):
                continue
            hit = None
            if release is not None and matches(r.when, dict(release, path=[str(live[0].parent)],
                                                            folder=[live[0].parent.name])):
                hit = "identified release"
            else:
                hit = next((p.name for p in live if matches(r.when, meta[p])), None)
            if hit:
                for p in live:
                    if p not in dec.excluded or (dec.excluded[p].action == "skip" and r.action == "ignore"):
                        dec.excluded[p] = Exclusion(r.action, r, hit)
                break
    dec.kept = [p for p in paths if p not in dec.excluded]
    return dec


def audio_files(folder):
    return sorted(p for p in Path(folder).rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXT
                  and not p.name.startswith("."))


def check_folder(folder, rules=None, release=None, overrides=None):
    return evaluate(audio_files(folder), rules, release, overrides if overrides is not None else State().overrides())


# --------------------------------------------------------------------------
# Remembered ignores and "process anyway"
# --------------------------------------------------------------------------
def signature(paths, stats=None):
    """Changes when any file is added, removed, rewritten or retagged. stats: {path: os.stat
    result} already taken of these files (not taken again)."""
    h = hashlib.sha1()
    stats = stats or {}
    for p in sorted(str(x) for x in paths):
        try:
            st = stats.get(p) or os.stat(p)
            h.update(f"{p}|{st.st_size}|{int(st.st_mtime)}\n".encode("utf-8", "surrogateescape"))
        except OSError:
            h.update(f"{p}|gone\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()[:16]


def _t(s) -> str:
    """A path as the state database can store it: one that is not valid UTF-8 (surrogate
    escapes, which sqlite refuses) as "bytes:" and its bytes in hex (as plan.db_text)."""
    s = str(s)
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return "bytes:" + os.fsencode(s).hex()


def _from_t(s: str) -> str:
    if s.startswith("bytes:"):
        try:
            return os.fsdecode(bytes.fromhex(s[6:]))
        except ValueError:
            pass
    return s


class State:
    def __init__(self, path=None):
        self.path = Path(path) if path else STATE_DIR / "state.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=60)
        self.db.execute("CREATE TABLE IF NOT EXISTS ignored (item TEXT PRIMARY KEY, rule_id TEXT, rule_name TEXT,"
                        " rules_hash TEXT, signature TEXT, ts REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS overrides (path TEXT PRIMARY KEY, ts REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS history (ts REAL, job TEXT, item TEXT, label TEXT, rule_id TEXT,"
                        " rule_name TEXT, detail TEXT)")
        self.db.commit()

    # ignores ----------------------------------------------------------------
    def remember(self, item, exclusion, sig, rhash):
        self.db.execute("INSERT OR REPLACE INTO ignored VALUES (?,?,?,?,?,?)",
                        (_t(item), exclusion.rule.id, exclusion.rule.name, rhash, sig, time.time()))
        self.db.commit()

    def ignored_item(self, item) -> bool:
        return self.db.execute("SELECT 1 FROM ignored WHERE item=?", (_t(item),)).fetchone() is not None

    def still_ignored(self, item, sig, rhash):
        """The item was ignored, and neither its files nor the rules changed since:
        no need to look at it again."""
        row = self.db.execute("SELECT signature, rules_hash, rule_name FROM ignored WHERE item=?",
                              (_t(item),)).fetchone()
        if row and row[0] == sig and row[1] == rhash and str(item) not in self.overrides():
            return row[2]
        return None

    def forget(self, item):
        self.db.execute("DELETE FROM ignored WHERE item=?", (_t(item),))
        self.db.commit()

    def ignored(self):
        return self.db.execute("SELECT item, rule_id, rule_name, ts FROM ignored ORDER BY item").fetchall()

    # process anyway ---------------------------------------------------------
    def allow(self, path):
        path = _t(Path(path).expanduser().resolve())
        self.db.execute("INSERT OR REPLACE INTO overrides VALUES (?,?)", (path, time.time()))
        self.db.execute("DELETE FROM ignored WHERE item = ? OR substr(item, 1, ?) = ?",
                        (path, len(path) + 1, path + os.sep))
        self.db.commit()

    def disallow(self, path):
        self.db.execute("DELETE FROM overrides WHERE path=?", (_t(Path(path).expanduser().resolve()),))
        self.db.commit()

    def overrides(self):
        return {_from_t(r[0]) for r in self.db.execute("SELECT path FROM overrides")}

    # history ----------------------------------------------------------------
    def log(self, job, item, exclusion, detail=""):
        self.db.execute("INSERT INTO history VALUES (?,?,?,?,?,?,?)",
                        (time.time(), job, _t(item), exclusion.label, exclusion.rule.id, exclusion.rule.name,
                         _t(detail or exclusion.where)))
        self.db.commit()

    def log_raw(self, job, item, label, rule_id, rule_name, detail=""):
        self.db.execute("INSERT INTO history VALUES (?,?,?,?,?,?,?)",
                        (time.time(), job, _t(item), label, rule_id, rule_name, _t(detail)))
        self.db.commit()

    def history(self, limit=200):
        return self.db.execute("SELECT ts, job, item, label, rule_name, detail FROM history ORDER BY ts DESC LIMIT ?",
                               (limit,)).fetchall()

    def clear_history(self, older_than_days=None) -> int:
        """Forget the exclusion history: all of it (None), or what is older than that many days.
        Only the log: what the rules remember (ignored items, overrides) stays. Returns how many."""
        if older_than_days is None:
            n = self.db.execute("DELETE FROM history").rowcount
        else:
            n = self.db.execute("DELETE FROM history WHERE ts < ?",
                                (time.time() - float(older_than_days) * 86400,)).rowcount
        self.db.commit()
        return n


def gate(folder_or_files, job, rules=None, release=None, process_anyway=False, state=None):
    """The one check every tool runs before touching an album (and again with
    the identified release before writing). Returns the Decision; remembers
    ignores and logs the exclusion in the history. process_anyway=True bypasses
    the rules for this job (it is logged too)."""
    state = state or State()
    files = audio_files(folder_or_files) if not isinstance(folder_or_files, (list, tuple)) else list(folder_or_files)
    rules = load_rules() if rules is None else rules
    if process_anyway:
        return Decision(kept=[Path(p) for p in files])
    dec = evaluate(files, rules, release, state.overrides())
    if dec.excluded:
        item = Path(folder_or_files) if not isinstance(folder_or_files, (list, tuple)) else Path(files[0]).parent
        rh, sig = rules_hash(rules), signature(files)
        whole = dec.summary()
        if whole is not None:
            if whole.action == "ignore":
                state.remember(item, whole, sig, rh)
            state.log(job, item, whole)
        else:
            for p, ex in dec.excluded.items():
                if ex.action == "ignore":
                    state.remember(p, ex, signature([p]), rh)
                state.log(job, p, ex)
    return dec
