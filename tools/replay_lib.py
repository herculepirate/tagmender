#!/usr/bin/env python3
"""tools/replay_lib.py - the shared parts of the intervention replay harness.

Every past owner intervention (an album the owner had to step in for) becomes a case that is
replayed OFFLINE on every release, so a class of mistake once fixed cannot silently come back.

  tools/replay_capture.py  reads a library folder READ ONLY into a SKELETON (names, tags,
                           audio headers, small text files, image names/sizes/digests), rebuilds
                           it as tiny files in a temporary folder and plans it ONCE ONLINE,
                           recording every answer TagMender asked for (HTTP, the local release
                           index, fingerprints, scan readings).
  tools/replay_run.py      rebuilds every skeleton, plans it OFFLINE from the recording (sockets
                           blocked) and scores it.

Case folders live outside the repository (they name the owner's albums):
$TAGMENDER_REPLAY_HOME, default ~/.local/share/tagmender/benchmark/replay/cases/<id>/
  case.json        what the case is: the intervention(s), the folder, the profile and matcher
                   settings it was planned with, what is expected
  skeleton.json    the folder tree; per file its kind, size, mtime; audio: format, tags (TagMender's
                   own field names, tagio.read), length, rate, bits, channels; images: size,
                   dimensions, content digest (the scan-reading cache key)
  text/            the small text files (rip logs, cue sheets, info files) as they are
  record.json.gz   the recording: HTTP answers by cache key, other URL answers, release-index
                   rows by query, fingerprints by file, the scan readings (ocr_cache rows)
  capture.json     what the online plans decided (the baseline), how long they took

Nothing here writes outside the temporary folders it is given and the case folder.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

HOME = Path(os.environ.get("TAGMENDER_REPLAY_HOME") or "~/.local/share/tagmender/benchmark/replay").expanduser()

AUDIO_EXT = {".flac", ".mp3", ".m4a", ".mp4", ".ogg", ".oga", ".opus", ".wv", ".ape", ".dsf", ".dff",
             ".wav", ".aif", ".aiff", ".alac", ".mpc", ".wma", ".tak"}
TEXT_EXT = {".log", ".cue", ".txt", ".nfo", ".md5", ".sfv", ".m3u", ".m3u8", ".accurip", ".ffp", ".sha1",
            ".sha256", ".md", ".json", ".xml", ".htm", ".html", ".toc", ".st5", ".url", ".rtf", ".csv", ".ini"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".jfif"}
TEXT_MAX = 1_000_000                 # (a larger "text" file is recorded by name and size only)
COPY_MAX = 100_000_000               # (capture: an image or PDF larger than this gets a placeholder)
RAW_BODY_MAX = 5_000_000             # (a URL answer larger than this is not recorded)
VARIANTS = ("as_is", "no_ids")

# the fields the no_ids variant takes off: what a tagger wrote to name the release it chose,
# so the plan must identify the album again from its names, lengths, logs and scans
_ID_FIELD = re.compile(r"^(musicbrainz_|discogs_|tagmender|acoustid_)", re.I)
# the parameters of a URL that can hold a credential or an address (never recorded)
_SECRET_PARAMS = {"client", "key", "token", "api_key", "apikey", "hello", "user", "secret", "access_token"}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def case_id(folder) -> str:
    folder = str(folder)
    name = re.sub(r"[^A-Za-z0-9]+", "-", Path(folder).name).strip("-")[:40] or "case"
    return f"{name}-{hashlib.sha1(folder.encode('utf-8', 'surrogateescape')).hexdigest()[:8]}"


def redact_url(url: str) -> str:
    """URL without the query parameters that can carry a credential or the user's address."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if not u.query:
        return url
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True)
            if k.lower() not in _SECRET_PARAMS]
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(kept), u.fragment))


def _jsonable(v):
    if isinstance(v, bytes):
        return {"__b64__": base64.b64encode(v).decode("ascii")}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    return v


def _unjson(v):
    if isinstance(v, dict) and "__b64__" in v:
        return base64.b64decode(v["__b64__"])
    if isinstance(v, list):
        return tuple(_unjson(x) for x in v)
    return v


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    if path.suffix == ".gz":
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(data, fh)
    else:
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path):
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(path.read_text(encoding="utf-8"))


def md5_file(path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# The skeleton: a folder read READ ONLY
# --------------------------------------------------------------------------

def _audio_info(p: Path) -> dict:
    import mutagen
    import tagio
    out = {"kind": "audio", "format": p.suffix.lower().lstrip(".")}
    try:
        m = mutagen.File(str(p))
    except Exception as exc:                               # noqa: BLE001 - recorded, not fatal
        m, out["error"] = None, f"{type(exc).__name__}: {exc}"[:200]
    if m is not None:
        i = m.info
        for k in ("length", "sample_rate", "bits_per_sample", "channels", "bitrate", "total_samples", "codec"):
            v = getattr(i, k, None)
            if v is not None:
                out[k] = v if isinstance(v, (int, float)) else str(v)
        out["mutagen"] = type(m).__name__
        pics = getattr(m, "pictures", None)
        tags = getattr(m, "tags", None)
        has = bool(pics)
        try:
            has = has or any(str(k).startswith("APIC") for k in (tags or {}).keys()) or "covr" in (tags or {})
        except Exception:                                  # noqa: BLE001
            pass
        out["has_picture"] = bool(has)
    try:
        tags = tagio.read(str(p))
        out["tags"] = {str(k): [str(x) for x in (v if isinstance(v, (list, tuple)) else [v])]
                       for k, v in tags.items()}
    except Exception as exc:                               # noqa: BLE001
        out["tags"], out["tags_error"] = {}, f"{type(exc).__name__}: {exc}"[:200]
    return out


def _image_info(p: Path) -> dict:
    out = {"kind": "image"}
    try:
        from PIL import Image
        with Image.open(str(p)) as im:
            out["w"], out["h"], out["mode"] = im.size[0], im.size[1], im.mode
    except Exception:                                      # noqa: BLE001 - not an image Pillow reads
        pass
    try:
        out["digest"] = md5_file(p)
    except OSError:
        pass
    return out


def capture_skeleton(folder: Path, case_dir: Path) -> dict:
    """FOLDER's skeleton (READ ONLY: names, stat, tags, headers; small text files are copied into
    CASE_DIR/text). Never writes below FOLDER."""
    folder = Path(folder)
    text_dir = case_dir / "text"
    if text_dir.exists():
        shutil.rmtree(text_dir)
    dirs, files = [], []
    for dp, dns, fns in os.walk(folder):
        dns[:] = sorted(d for d in dns)
        rel_dp = os.path.relpath(dp, folder)
        if rel_dp != ".":
            dirs.append(rel_dp)
        for fn in sorted(fns):
            p = Path(dp) / fn
            rel = os.path.relpath(p, folder)
            try:
                st = p.lstat()
            except OSError:
                continue
            e = {"rel": rel, "size": st.st_size, "mtime": int(st.st_mtime)}
            ext = p.suffix.lower()
            if p.is_symlink():
                e["kind"] = "link"
            elif ext in AUDIO_EXT:
                e.update(_audio_info(p))
            elif ext in TEXT_EXT and st.st_size <= TEXT_MAX:
                dst = text_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, dst)                    # (a read of the library; written in CASE_DIR)
                e["kind"] = "text"
            elif ext in IMAGE_EXT:
                e.update(_image_info(p))
            else:
                e["kind"] = "other"
            files.append(e)
    return {"folder": str(folder), "name": folder.name, "dirs": dirs, "files": files,
            "captured": time.strftime("%Y-%m-%d %H:%M:%S")}


# --------------------------------------------------------------------------
# Rebuilding: tiny files with the same names, tags and header lengths
# --------------------------------------------------------------------------

_FLAC_RATE_MAX = (1 << 20) - 1


def _flac_frame(uniq: bytes) -> bytes:
    import gen_benchmark as gb
    return gb._frame(uniq)


def write_tiny_flac(path: Path, *, samples: int, rate: int, bits: int, channels: int, uniq: str) -> None:
    """A FLAC whose STREAMINFO says SAMPLES at RATE/BITS/CHANNELS (what mutagen reads), with one
    tiny real frame (unique per UNIQ) and no tags."""
    rate = max(1, min(int(rate or 44100), _FLAC_RATE_MAX))
    bits = max(4, min(int(bits or 16), 32))
    channels = max(1, min(int(channels or 2), 8))
    fr = _flac_frame(uniq.encode("utf-8", "surrogateescape"))
    total = max(1, int(samples)) & ((1 << 36) - 1)
    packed = (rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36) | total
    si = (struct.pack(">HH", 4096, 4096) + len(fr).to_bytes(3, "big") + len(fr).to_bytes(3, "big")
          + packed.to_bytes(8, "big") + hashlib.md5(uniq.encode("utf-8", "surrogateescape")).digest())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(si).to_bytes(3, "big") + si + fr)


_MP3_RATES = {44100: 0, 48000: 1, 32000: 2}
_MP3_KBPS = {32: 1, 40: 2, 48: 3, 56: 4, 64: 5, 80: 6, 96: 7, 112: 8, 128: 9, 160: 10, 192: 11, 224: 12,
             256: 13, 320: 14}


def write_tiny_mp3(path: Path, *, length: float, rate: int, channels: int, bitrate: int) -> None:
    """An MPEG-1 Layer III file of three silent frames whose Xing header says LENGTH (mutagen's
    length), at RATE (32/44.1/48 kHz) and the nearest standard BITRATE."""
    sr = rate if rate in _MP3_RATES else 44100
    kbps = min(_MP3_KBPS, key=lambda k: abs(k - (int(bitrate or 128000) // 1000)))
    mode = 3 if channels == 1 else 0
    hdr = bytes([0xFF, 0xFB, (_MP3_KBPS[kbps] << 4) | (_MP3_RATES[sr] << 2), mode << 6])
    size = 144 * kbps * 1000 // sr
    side = 17 if channels == 1 else 32
    nframes = max(1, round(float(length or 0) * sr / 1152))
    f1 = hdr + b"\x00" * side + b"Xing" + struct.pack(">II", 1, nframes)
    f1 += b"\x00" * (size - len(f1))
    f2 = hdr + b"\x00" * (size - 4)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f1 + f2 + f2)


def _placeholder_image(path: Path, e: dict) -> None:
    w, h = int(e.get("w") or 600), int(e.get("h") or 600)
    while w * h > 80_000_000:                              # (a huge scan: its shape kept, not its size)
        w, h = max(1, w // 2), max(1, h // 2)
    try:
        from PIL import Image
        fmt = {".jpg": "JPEG", ".jpeg": "JPEG", ".jfif": "JPEG", ".png": "PNG", ".gif": "GIF", ".bmp": "BMP",
               ".tif": "TIFF", ".tiff": "TIFF", ".webp": "WEBP"}.get(path.suffix.lower(), "PNG")
        Image.new("L", (w, h), 255).save(str(path), fmt)
    except Exception:                                      # noqa: BLE001 - no Pillow: a sparse file
        with open(path, "wb") as fh:
            fh.truncate(int(e.get("size") or 0))


def strip_ids(tags: dict) -> dict:
    return {k: v for k, v in tags.items() if not _ID_FIELD.match(k)}


def rebuild(skel: dict, case_dir: Path, album_dir: Path, *, variant: str = "as_is",
            originals: Path | None = None) -> dict:
    """Rebuild SKEL's folder as ALBUM_DIR: tiny audio files with the captured tags (VARIANT no_ids:
    without the release IDs and TagMender's marks), the copied text files, images and other files
    as placeholders (ORIGINALS given - capture only - images and PDFs are COPIED from there when
    small enough: the library is only read). Returns {"paths": {rebuilt path: rel},
    "substituted": [...], "tag_errors": [...]}."""
    import tagio
    album_dir.mkdir(parents=True, exist_ok=True)
    for d in skel.get("dirs") or ():
        (album_dir / d).mkdir(parents=True, exist_ok=True)
    paths, subst, tag_errors = {}, [], []
    for e in skel.get("files") or ():
        rel, kind = e["rel"], e.get("kind")
        dst = album_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if kind == "audio":
            fmt = e.get("format")
            uniq = f"{skel.get('folder')}|{rel}"
            if fmt == "mp3":
                write_tiny_mp3(dst, length=e.get("length") or 0, rate=e.get("sample_rate") or 44100,
                               channels=e.get("channels") or 2, bitrate=e.get("bitrate") or 128000)
            else:
                if fmt != "flac":
                    dst = dst.with_name(dst.name + ".flac")         # (keeps the name; says it is a FLAC)
                    subst.append({"rel": rel, "as": os.path.relpath(dst, album_dir), "format": fmt})
                rate = int(e.get("sample_rate") or 44100)
                samples = e.get("total_samples") if fmt == "flac" and e.get("total_samples") else \
                    round(float(e.get("length") or 0) * min(rate, _FLAC_RATE_MAX))
                write_tiny_flac(dst, samples=samples, rate=rate, bits=e.get("bits_per_sample") or 16,
                                channels=e.get("channels") or 2, uniq=uniq)
            tags = {k: v for k, v in (e.get("tags") or {}).items() if not k.startswith("~") and v}
            if variant == "no_ids":
                tags = strip_ids(tags)
            if tags:
                try:
                    tagio.write(str(dst), tags)
                except Exception:                                   # noqa: BLE001 - field by field
                    for k, v in tags.items():
                        try:
                            tagio.write(str(dst), {k: v})
                        except Exception as exc:                    # noqa: BLE001
                            tag_errors.append(f"{rel}: {k}: {type(exc).__name__}")
        elif kind == "text":
            src = case_dir / "text" / rel
            if src.is_file():
                shutil.copyfile(src, dst)
            else:
                dst.write_bytes(b"")
        elif kind == "image":
            src = originals / rel if originals is not None else None
            if src is not None and src.is_file() and int(e.get("size") or 0) <= COPY_MAX:
                shutil.copyfile(src, dst)                           # (capture: read, copied to the temp tree)
            else:
                _placeholder_image(dst, e)
        else:
            src = originals / rel if originals is not None else None
            if (src is not None and src.suffix.lower() == ".pdf" and src.is_file()
                    and int(e.get("size") or 0) <= COPY_MAX):
                shutil.copyfile(src, dst)
            else:
                with open(dst, "wb") as fh:                         # (a sparse file of the same size)
                    fh.truncate(int(e.get("size") or 0))
        try:
            os.utime(dst, (e.get("mtime") or time.time(), e.get("mtime") or time.time()))
        except OSError:
            pass
        paths[str(dst)] = rel
    return {"paths": paths, "substituted": subst, "tag_errors": tag_errors}


# --------------------------------------------------------------------------
# The recording
# --------------------------------------------------------------------------

#: RPL-1: provider failures that say nothing of the answer (a recapture never records them)
BUSY_KINDS = ("outage", "rate_limited", "invalid_response")


class Recording:
    """Every answer a plan was given, by its key. Thread safe."""

    def __init__(self, data: dict | None = None):
        data = data or {}
        self.http = dict(data.get("http") or {})          # cache key -> {"host", "body" | "none" | "error"}
        self.raw = dict(data.get("raw") or {})            # "METHOD url [#body]" -> {"status", "body" (b64), "error"}
        self.index = dict(data.get("index") or {})        # sql \0 params -> rows
        self.fp = dict(data.get("fp") or {})              # file rel -> fingerprint (or None)
        self.ocr = dict(data.get("ocr") or {})            # ocr_cache key -> value (text)
        self.lock = threading.Lock()
        self.misses = []                                   # (replay) what was asked and not recorded
        self.miss_count = 0                                # (replay) how many (misses keeps the first 500)
        # (RPL-1 recapture: a busy or down answer is never recorded - every later replay would serve
        # it; it is counted, and the case is not saved: its gap stays, asked again later)
        self.no_busy = False
        self.busy = 0

    def as_dict(self) -> dict:
        with self.lock:
            return {"http": self.http, "raw": self.raw, "index": self.index, "fp": self.fp, "ocr": self.ocr}

    def miss(self, what: str) -> None:
        with self.lock:
            self.miss_count += 1
            if len(self.misses) < 500:
                self.misses.append(what[:300])

    @classmethod
    def load(cls, path: Path) -> "Recording":
        return cls(read_json(path)) if path.is_file() else cls()


def make_http_classes():
    """(RecordingHttp, ReplayHttp): match_albums.Http that records every answer, and one that is
    answered from a recording only (never the network)."""
    import match_albums as ma

    tls = _TLS

    def _serve(entry, host):
        if "error" in entry:
            kind, detail = entry["error"]
            raise ma.ProviderUnavailable(host, kind, detail)
        if entry.get("none"):
            return None
        return entry.get("body")

    class RecordingHttp(ma.Http):
        """Http that records each answer (by its cache key: never a credential). An answer the
        user's own TagMender cache already holds (SEED, opened read only) is taken from there,
        as TagMender itself would; the rest is asked live, at TagMender's own pace."""

        def __init__(self, db, cfg, token, rec: Recording, seed: Path | None = None, max_age=None):
            super().__init__(db, cfg, token)
            self.rec, self.seed, self.seed_max_age = rec, seed, max_age
            self.seed_hits = 0

        def _seed_conn(self):
            if not self.seed:
                return None
            c = getattr(tls, "seed_conn", None)
            if c is None:
                try:
                    c = sqlite3.connect(f"file:{self.seed}?mode=ro", uri=True, timeout=30, check_same_thread=False)
                except sqlite3.Error:
                    return None
                tls.seed_conn = c
            return c

        def _seeded(self, key):
            c = self._seed_conn()
            if c is None:
                return None
            try:
                row = c.execute("SELECT body, ts FROM http_cache WHERE url=?", (key,)).fetchone()
            except sqlite3.Error:
                return None
            if row and not (self.seed_max_age and time.time() - float(row[1] or 0) > self.seed_max_age):
                return row[0]
            return None

        def get_text(self, url, host, key=None, headers=None, attempts=None):
            k = key or self.cache_key(url, host)
            with self.rec.lock:
                hit = self.rec.http.get(k)
            if hit is not None:
                return _serve(hit, host)
            body = self._seeded(k)
            if body is not None:
                self.seed_hits += 1
            else:
                tls.in_http = True
                try:
                    body = super().get_text(url, host, key=key, headers=headers, attempts=attempts)
                except ma.ProviderUnavailable as exc:
                    if self.rec.no_busy and exc.kind in BUSY_KINDS:
                        with self.rec.lock:
                            self.rec.busy += 1
                    elif "stopped" not in str(exc):
                        with self.rec.lock:
                            self.rec.http[k] = {"host": host, "error": [exc.kind, str(exc).split(": ", 1)[-1]]}
                    raise
                finally:
                    tls.in_http = False
            with self.rec.lock:
                self.rec.http[k] = {"host": host, "none": True} if body is None else {"host": host, "body": body}
            return body

        def post_json(self, url, payload, host, headers=None):
            k = ma.post_cache_key(url, payload)
            with self.rec.lock:
                hit = self.rec.http.get(k)
            if hit is not None:
                body = _serve(hit, host)
                return None if body is None else json.loads(body)
            tls.in_http = True
            try:
                data = super().post_json(url, payload, host, headers=headers)
            except ma.ProviderUnavailable as exc:
                with self.rec.lock:
                    if self.rec.no_busy and exc.kind in BUSY_KINDS:
                        self.rec.busy += 1
                    else:
                        self.rec.http[k] = {"host": host, "error": [exc.kind, str(exc).split(": ", 1)[-1]]}
                raise
            finally:
                tls.in_http = False
            with self.rec.lock:
                self.rec.http[k] = {"host": host, "body": json.dumps(data)}
            return data

    class ReplayHttp(ma.Http):
        """Http answered from a recording only. What was not recorded is a miss (counted): a GET
        is answered "nothing there", a POST as the host being down."""

        def __init__(self, db, cfg, token, rec: Recording):
            super().__init__(db, cfg, token)
            self.rec = rec

        def get_text(self, url, host, key=None, headers=None, attempts=None):
            k = key or self.cache_key(url, host)
            hit = self.rec.http.get(k)
            if hit is None:
                self.rec.miss(f"http {host} {k}")
                return None
            return _serve(hit, host)

        def post_json(self, url, payload, host, headers=None):
            k = ma.post_cache_key(url, payload)
            hit = self.rec.http.get(k)
            if hit is None:
                self.rec.miss(f"post {host} {url}")
                raise ma.ProviderUnavailable(host, "outage", "replay: not recorded")
            body = _serve(hit, host)
            return None if body is None else json.loads(body)

        def _fetch(self, *a, **kw):                        # (never the network)
            raise ma.ProviderUnavailable(a[1] if len(a) > 1 else "?", "outage", "replay: no network")

    return RecordingHttp, ReplayHttp


_TLS = threading.local()


class _Answer(io.BytesIO):
    """What urlopen gives back, from a recording."""

    def __init__(self, body: bytes, status: int, url: str, headers: dict | None = None):
        super().__init__(body)
        self.status, self.url = status, url
        from email.message import Message
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def getcode(self):
        return self.status

    def geturl(self):
        return self.url

    def info(self):
        return self.headers

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _raw_key(req) -> tuple[str, str]:
    if isinstance(req, urllib.request.Request):
        url, data, method = req.full_url, req.data, req.get_method()
    else:
        url, data, method = str(req), None, "GET"
    key = f"{method} {redact_url(url)}"
    if data:
        key += " #" + hashlib.sha1(data if isinstance(data, bytes) else str(data).encode()).hexdigest()
    return key, url


def patch_urlopen(rec: Recording, mode: str):
    """urllib.request.urlopen recorded (mode "record": live, outside Http's own requests, which are
    recorded by RecordingHttp) or answered from REC (mode "replay"). Returns the original."""
    real = urllib.request.urlopen

    def serve(hit, url):
        if "error" in hit:
            raise urllib.error.URLError(f"replay: {hit['error']}")
        if hit.get("status", 200) >= 400:
            raise urllib.error.HTTPError(url, hit["status"], "replay", {}, io.BytesIO(b""))
        return _Answer(base64.b64decode(hit.get("body") or ""), hit.get("status", 200), url,
                       {"Content-Type": hit.get("ctype", "")})

    def recording(req, *a, **kw):
        if getattr(_TLS, "in_http", False):
            return real(req, *a, **kw)
        key, url = _raw_key(req)
        with rec.lock:
            hit = rec.raw.get(key)
        if hit is not None:                                # (recorded before - a re-capture: not asked again)
            return serve(hit, url)
        try:
            with real(req, *a, **kw) as r:
                body = r.read()
                status = getattr(r, "status", 200)
                ctype = r.headers.get("Content-Type", "") if getattr(r, "headers", None) else ""
        except urllib.error.HTTPError as e:
            with rec.lock:
                rec.raw[key] = {"status": e.code, "body": ""}
            raise
        except Exception as e:                             # noqa: BLE001 - recorded, raised as it was
            with rec.lock:
                rec.raw[key] = {"error": f"{type(e).__name__}"}
            raise
        with rec.lock:
            rec.raw[key] = ({"status": status, "ctype": ctype, "body": base64.b64encode(body).decode("ascii")}
                            if len(body) <= RAW_BODY_MAX else {"error": "too_big"})
        return _Answer(body, status, url, {"Content-Type": ctype})

    def replaying(req, *a, **kw):
        key, url = _raw_key(req)
        hit = rec.raw.get(key)
        if hit is None:
            rec.miss(f"url {key}")
            raise urllib.error.URLError("replay: not recorded")
        return serve(hit, url)

    urllib.request.urlopen = recording if mode == "record" else replaying
    return real


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)
        self._i = 0

    def fetchone(self):
        if self._i >= len(self._rows):
            return None
        self._i += 1
        return self._rows[self._i - 1]

    def fetchall(self):
        out, self._i = self._rows[self._i:], len(self._rows)
        return out

    def fetchmany(self, n=1):
        out = self._rows[self._i:self._i + n]
        self._i += len(out)
        return out

    def __iter__(self):
        while True:
            r = self.fetchone()
            if r is None:
                return
            yield r


class IndexConn:
    """The local release index's connection, recorded (REAL given) or answered from REC alone."""

    def __init__(self, rec: Recording, real=None):
        self.rec, self.real = rec, real

    def execute(self, sql, params=()):
        key = " ".join(str(sql).split()) + "\x00" + json.dumps(_jsonable(list(params)), default=str)
        if self.real is not None:
            rows = [tuple(r) for r in self.real.execute(sql, params).fetchall()]
            with self.rec.lock:
                self.rec.index[key] = [_jsonable(list(r)) for r in rows]
            return _Cursor(rows)
        got = self.rec.index.get(key)
        if got is None:
            self.rec.miss("index " + key[:200])
            return _Cursor([])
        return _Cursor([_unjson(r) for r in got])

    def close(self):
        pass


def patch_index(rec: Recording, mode: str, had_index: bool = True):
    """engine._index_conn: recorded around the real index (mode "record") or answered from REC
    (mode "replay"; None when the capture had no index)."""
    import engine
    real_fn = engine._index_conn
    local = threading.local()

    def conn():
        if mode == "replay":
            return IndexConn(rec) if had_index else None
        c = getattr(local, "c", None)
        if c is None:
            r = real_fn()
            if r is None:
                return None
            c = local.c = IndexConn(rec, r)
        return c

    engine._index_conn = conn
    return real_fn


# --------------------------------------------------------------------------
# Planning a rebuilt case
# --------------------------------------------------------------------------

def snapshot_cfg(cfg: dict) -> dict:
    """The matcher settings worth keeping (never anything named like a credential)."""
    out = {}
    for k, v in (cfg or {}).items():
        if re.search(r"token|secret|key$|password|login", str(k), re.I) and k not in ("artist_aliases",):
            continue
        try:
            json.dumps(v)
        except (TypeError, ValueError):
            continue
        out[k] = v
    return out


def summarize_plan(plan: dict, album_dir: Path, dest: Path, paths: dict) -> dict:
    """The plan in brief, paths relative to the case: per album its status, tier, release, held,
    and per file where it goes and the IDs it gets."""
    def rel_src(s):
        return paths.get(str(s)) or os.path.relpath(str(s), album_dir)

    def rel_dst(s):
        s = str(s)
        if s.startswith(str(dest) + os.sep):
            return "DEST/" + os.path.relpath(s, dest)
        if s.startswith(str(album_dir) + os.sep) or s == str(album_dir):
            return "SRC/" + os.path.relpath(s, album_dir)
        return "OTHER/" + Path(s).name
    albums = []
    for a in plan.get("albums") or []:
        if not a.get("files"):
            continue
        ident = a.get("identification") or {}
        files = []
        for fe in a["files"]:
            ch = fe.get("changes") or {}
            files.append({"src": rel_src(fe.get("src")), "dst": rel_dst(fe.get("dst") or fe.get("src")),
                          "op": fe.get("op"),
                          "ids": {k: ch.get(k) for k in ("musicbrainz_albumid", "discogs_release_id", "tagmender",
                                                         "album", "albumartist", "discnumber", "tracknumber")
                                  if k in ch}})
        albums.append({"source_dir": os.path.relpath(str(a.get("source_dir")), album_dir)
                       if a.get("source_dir") else "", "status": a.get("status"),
                       "held": a.get("held") or "", "held_ok": bool(a.get("held_ok")),
                       "tier": ident.get("tier"), "provider": ident.get("provider"),
                       "release_id": ident.get("release_id"), "confidence": ident.get("confidence"),
                       "reason_codes": ident.get("reason_codes"), "notes": [str(n)[:240] for n in (a.get("notes") or [])[:6]],
                       "files": files})
    return {"albums": albums, "provider_notes": {k: str(v)[:240] for k, v in (plan.get("provider_notes") or {}).items()}}


def apply_changes_copy(paths: dict, plan: dict, album_dir: Path, out_dir: Path) -> dict:
    """The tree as the plan would leave its tags: ALBUM_DIR copied to OUT_DIR, each audio file's
    planned changes written to the copy (tagio.write; names and places as they were, so the
    re-plan sees the same folder with the plan's own tags). Returns {copy path: rel}."""
    import tagio
    if out_dir.exists():
        shutil.rmtree(out_dir)
    shutil.copytree(album_dir, out_dir, symlinks=True)
    changes = {}
    for a in plan.get("albums") or []:
        for fe in a.get("files") or []:
            if fe.get("changes"):
                changes[str(fe.get("src"))] = fe["changes"]
    out = {}
    for p, rel in paths.items():
        q = out_dir / os.path.relpath(p, album_dir)
        out[str(q)] = rel
        ch = changes.get(p)
        if ch:
            ch = {k: v for k, v in ch.items() if not str(k).startswith("~")}
            try:
                tagio.write(str(q), ch)
            except Exception:                              # noqa: BLE001 - field by field
                for k, v in ch.items():
                    try:
                        tagio.write(str(q), {k: v})
                    except Exception:                      # noqa: BLE001
                        pass
    return out


def plan_variants(case: dict, skel: dict, case_dir: Path, work: Path, make_engine, *, originals=None,
                  rec: Recording | None = None, mode: str = "replay", progress=print,
                  variants=VARIANTS, replan: bool = True, keep=None) -> dict:
    """Each variant rebuilt in WORK and planned with make_engine(dest), then re-planned on its own
    output tags (idempotence; REPLAN false: not). Returns {variant: {"plan": brief, "replan":
    brief, "plan_seconds", "plan_misses" (what the step asked that REC does not hold), ...}}.
    KEEP(variant, album_dir, plan), given, is called with each first plan before its tree goes.
    The capture records the re-plan's answers too, so the replay's re-plan is answered (RPL-1)."""
    import match_albums as ma
    out = {}
    parents = [p for p in (case.get("parents") or []) if p]
    for variant in variants:
        vroot = work / variant
        if vroot.exists():
            shutil.rmtree(vroot)
        lib = vroot / "Music"
        album_dir = lib.joinpath(*parents, skel["name"])
        built = rebuild(skel, case_dir, album_dir, variant=variant, originals=originals)
        paths = built["paths"]
        digests = {}
        for e in skel.get("files") or ():
            if e.get("kind") == "image" and e.get("digest"):
                digests[str(album_dir / e["rel"])] = e["digest"]
        res = {"substituted": built["substituted"], "tag_errors": built["tag_errors"][:20]}
        for step in ("plan", "replan"):
            dest = vroot / f"Dest-{step}"
            dest.mkdir(parents=True, exist_ok=True)
            if step == "replan":
                if not res.get("_plan") or not replan:
                    break
                album2 = vroot / "Replan" / "Music"
                album2 = album2.joinpath(*parents, skel["name"])
                paths2 = apply_changes_copy(paths, res["_plan"], album_dir, album2)
                for e in skel.get("files") or ():
                    if e.get("kind") == "image" and e.get("digest"):
                        digests[str(album2 / e["rel"])] = e["digest"]
                target, tpaths = album2, paths2
            else:
                target, tpaths = album_dir, paths
            ma._DIGESTS.update(digests)                    # (the scans read as the originals: their cache keys)
            _REL.update(tpaths)
            eng = make_engine(dest)
            t = time.perf_counter()
            missed = rec.miss_count if rec is not None else 0
            try:
                plan = eng.plan(target)
                err = None
            except Exception as exc:                       # noqa: BLE001 - one case's failure is its result
                import traceback
                plan, err = None, f"{type(exc).__name__}: {exc}"[:300] + "\n" + traceback.format_exc()[-1500:]
            took = time.perf_counter() - t
            res[f"{step}_misses"] = (rec.miss_count - missed) if rec is not None else 0
            if plan is not None:
                res[step] = summarize_plan(plan, target, dest, tpaths)
                if step == "plan":
                    res["_plan"] = plan
            else:
                res[step] = {"error": err}
            res[f"{step}_seconds"] = round(took, 1)
            progress(f"    {variant} {step}: {took:.0f}s" + (f" ERROR {err.splitlines()[0]}" if err else ""))
        if keep is not None and res.get("_plan") is not None:
            keep(variant, album_dir, res["_plan"])
        res.pop("_plan", None)
        out[variant] = res
        shutil.rmtree(vroot, ignore_errors=True)
    return out


# rebuilt file -> its rel in the case (the fingerprint and document stand-ins)
_REL: dict = {}


def patch_fingerprint(rec: Recording, mode: str, originals: dict | None = None, seed_fp: dict | None = None):
    """match_albums.fingerprint for rebuilt files: capture - the ORIGINAL file's (the user's cache
    first, SEED_FP, else fpcalc on the library file, read only), recorded by rel; replay - the
    recorded one."""
    import match_albums as ma
    real = ma.fingerprint

    def fp(path, db=None):
        rel = _REL.get(str(path))
        if rel is None:
            return real(path, db) if mode == "record" else None
        if mode == "replay":
            if rel not in rec.fp:
                rec.miss(f"fp {rel}")
            return rec.fp.get(rel)
        with rec.lock:
            if rel in rec.fp:
                return rec.fp[rel]
        orig = (originals or {}).get(rel)
        val = None
        if orig is not None:
            try:
                st = Path(orig).stat()
                key = f"fp:{orig}|{st.st_size}|{int(st.st_mtime)}"
                if seed_fp and key in seed_fp:
                    val = seed_fp[key]
                else:
                    val = real(orig, None)
            except OSError:
                val = None
        with rec.lock:
            rec.fp[rel] = val
        return val

    ma.fingerprint = fp
    return real


def patch_documents(rec: Recording, mode: str):
    """match_albums.document_text of a rebuilt PDF or word-processor file: capture - read (from the
    copied original) and recorded by rel; replay - the recorded text. Text files are read as they
    are (they are copied into the case)."""
    import match_albums as ma
    real = ma.document_text

    def doc(path, ocr=True):
        rel = _REL.get(str(path))
        if rel is None or Path(str(path)).suffix.lower() not in (".pdf", ".docx", ".odt", ".doc", ".rtf"):
            return real(path, ocr=ocr)
        k = f"doc:{rel}|{bool(ocr)}"
        if mode == "replay":
            if k not in rec.ocr:
                rec.miss(k)
            return rec.ocr.get(k) or ""
        with rec.lock:
            if k in rec.ocr:
                return rec.ocr[k]
        val = real(path, ocr=ocr)
        with rec.lock:
            rec.ocr[k] = val
        return val

    ma.document_text = doc
    return real


def ocr_rows_for(db_path: Path, digests) -> dict:
    """The scan readings (ocr_cache rows) of the scans with these content digests, and the
    multi-scan readings (barcodes) of any order of them, from the cache at DB_PATH."""
    import match_albums as ma
    keys = {ma.scan_key_for_digest(d) if hasattr(ma, "scan_key_for_digest") else
            hashlib.md5((ma.OCR_VERSION + "|scan|" + d).encode()).hexdigest() for d in digests}
    out = {}
    if not keys or not Path(db_path).is_file():
        return out
    try:
        c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
        for k, v in c.execute("SELECT key, value FROM ocr_cache"):
            if k.rsplit(":", 1)[-1] in keys:
                out[k] = v
        c.close()
    except sqlite3.Error:
        pass
    return out


# --------------------------------------------------------------------------
# One case's engines: the same profile, settings and stand-ins at capture and at replay
# --------------------------------------------------------------------------

def _rules_json(rules):
    from dataclasses import asdict, is_dataclass
    try:
        return [asdict(r) if is_dataclass(r) else r for r in rules or ()]
    except Exception:                                      # noqa: BLE001
        return None


def _rules_back(data):
    import exclusions as ex
    try:
        return [ex.Rule(**d) if isinstance(d, dict) else d for d in data or ()]
    except Exception:                                      # noqa: BLE001
        return None


REPLAY_CREDS = ("discogs", "acoustid", "gnudb", "mojeek", "marginalia", "tavily")


def _creds_present() -> list:
    """Which of the providers' credentials TagMender has (their names only: never a value)."""
    try:
        import credentials
        return [n for n in REPLAY_CREDS if credentials.source(n)]
    except Exception:                                      # noqa: BLE001
        return []


def replay_credentials(case: dict) -> None:
    """Stand-in credentials (never real) for those the capture had, so the replay asks the same
    providers; the answers come from the recording."""
    import credentials
    have = set((case.get("settings") or {}).get("creds") or ("discogs",))
    for n in REPLAY_CREDS:
        env = credentials.ENV[n]
        if n in have:
            os.environ[env] = "replay@offline.invalid" if n == "gnudb" else "replay-offline"
        else:
            os.environ.pop(env, None)


class CaseSession:
    """The patches and the Http of one case. mode "record": live (seeded from the user's own cache,
    read only); mode "replay": the recording only. Use as a context manager."""

    def __init__(self, case: dict, rec: Recording, mode: str, work: Path, *, seed: Path | None = None,
                 max_age=None, originals: dict | None = None, seed_fp: dict | None = None,
                 seed_ocr: dict | None = None):
        self.case, self.rec, self.mode, self.work = case, rec, mode, work
        self.seed, self.max_age, self.originals, self.seed_fp = seed, max_age, originals, seed_fp
        self.db_path = work / "cache.sqlite"
        self.http = None
        self.snap = {}
        work.mkdir(parents=True, exist_ok=True)
        if self.db_path.exists():
            self.db_path.unlink()
        db = sqlite3.connect(str(self.db_path))
        db.execute("CREATE TABLE IF NOT EXISTS ocr_cache (key TEXT PRIMARY KEY, value TEXT)")
        # (record: the user's cache's readings, and any recorded before - a re-capture)
        rows = rec.ocr.items() if mode == "replay" else {**(seed_ocr or {}), **rec.ocr}.items()
        db.executemany("INSERT OR REPLACE INTO ocr_cache VALUES (?,?)",
                       [(k, v) for k, v in rows if not k.startswith("doc:")])
        db.commit()
        db.close()

    def __enter__(self):
        import ai_assist
        import match_albums as ma
        self._undo = []
        self._undo.append((ai_assist, "for_profile", ai_assist.for_profile))
        ai_assist.for_profile = lambda profile: None           # (AI never: TagMender tags without it)
        self._undo.append((urllib.request, "urlopen", patch_urlopen(self.rec, "record" if self.mode == "record" else "replay")))
        import engine
        self._undo.append((engine, "_index_conn", patch_index(self.rec, "record" if self.mode == "record" else "replay",
                                                              self.case.get("had_index", True))))
        self._undo.append((ma, "fingerprint", patch_fingerprint(self.rec, "record" if self.mode == "record" else "replay",
                                                                self.originals, self.seed_fp)))
        self._undo.append((ma, "document_text", patch_documents(self.rec, "record" if self.mode == "record" else "replay")))
        return self

    def __exit__(self, *exc):
        for mod, name, val in reversed(self._undo):
            setattr(mod, name, val)
        tls_conn = getattr(_TLS, "seed_conn", None)
        if tls_conn is not None:
            try:
                tls_conn.close()
            except Exception:                              # noqa: BLE001
                pass
            _TLS.seed_conn = None
        if self.http is not None:
            try:
                self.http.db.close()
            except Exception:                              # noqa: BLE001
                pass
        return False

    def profile(self, dest: Path):
        import profiles as pf
        data = dict(self.case["profile"], destination=str(dest), operation="move")
        try:
            return pf.from_dict(data)
        except Exception:                                  # noqa: BLE001 - as it was saved
            return pf.from_dict(data, check=False)

    def make_engine(self, dest: Path):
        import engine
        import match_albums as ma
        prof = self.profile(dest)
        if self.http is None:
            RecordingHttp, ReplayHttp = make_http_classes()
            probe = engine.Engine(prof, http=object())
            db = sqlite3.connect(str(self.db_path), timeout=60, check_same_thread=False)
            if self.mode == "record":
                self.http = ma.share_pace(RecordingHttp(db, dict(probe.cfg), probe.token, self.rec, self.seed,
                                                        self.max_age))
                # what this computer's settings made of the profile: kept for the replay
                self.snap = {"cfg": snapshot_cfg(probe.cfg), "langs": getattr(ma, "_LANGS", None),
                             "ocr_images": probe.ocr_images, "rules": _rules_json(probe.rules),
                             "use_mb": probe.use_mb, "use_discogs": probe.use_discogs, "ocr": probe.ocr,
                             "notes": {k: str(v)[:200] for k, v in probe.notes.items()},
                             "fingerprint_ready": bool(ma.fingerprint_ready()),
                             "creds": _creds_present()}
            else:
                self.http = ReplayHttp(db, dict(probe.cfg), "replay-offline", self.rec)
        eng = engine.Engine(prof, http=self.http)
        if self.mode == "replay" and os.environ.get("XDG_CONFIG_HOME", "").startswith(tempfile.gettempdir()):
            # (an isolated replay: the settings this computer gave the capture)
            snap = self.case.get("settings") or {}
            if snap.get("cfg"):
                eng.cfg.update(snap["cfg"])
            if snap.get("langs"):
                ma._LANGS = snap["langs"]
            if snap.get("ocr_images"):
                eng.ocr_images = snap["ocr_images"]
            if snap.get("rules") is not None:
                back = _rules_back(snap["rules"])
                if back is not None:
                    eng.rules = back
            if "ocr" in snap and snap["ocr"] == "off":
                eng.ocr = "off"
        return eng


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

_DISC_DIR = re.compile(r"^(disc|cd|disk|side|vol(ume)?)\s*[-_.]?\s*\d+\b", re.I)


def _first(v):
    if isinstance(v, (list, tuple)):
        return str(v[0]) if v else ""
    return "" if v is None else str(v)


def expected_of(skel: dict) -> dict:
    """What the case's folder is now: its albums (files grouped by release ID, else album and
    album artist) and, where every file of a group carries TAGMENDER=Resolved and one release ID
    (the owner's fix applied and confirmed by TagMender), that release as ground truth."""
    groups = {}
    for e in skel.get("files") or ():
        if e.get("kind") != "audio":
            continue
        t = e.get("tags") or {}
        mb, dg = _first(t.get("musicbrainz_albumid")), _first(t.get("discogs_release_id"))
        key = f"mb:{mb}" if mb else f"dg:{dg}" if dg else \
            f"tag:{_first(t.get('albumartist')) or _first(t.get('artist'))}|{_first(t.get('album'))}".lower()
        g = groups.setdefault(key, {"files": [], "mb": set(), "discogs": set(), "marks": set(), "has_id": bool(mb or dg)})
        g["files"].append(e["rel"])
        if mb:
            g["mb"].add(mb)
        if dg:
            g["discogs"].add(dg)
        g["marks"].add(_first(t.get("tagmender")))
    out = []
    for key, g in groups.items():
        resolved = g["marks"] == {"Resolved"} and (len(g["mb"]) <= 1 and len(g["discogs"]) <= 1) and g["has_id"]
        out.append({"key": key, "files": sorted(g["files"]), "has_id": g["has_id"], "resolved": resolved,
                    "release": {"mb": sorted(g["mb"]), "discogs": sorted(g["discogs"])} if resolved else None,
                    "marks": sorted(g["marks"])})
    return {"groups": out, "resolved_groups": sum(1 for g in out if g["resolved"])}


def _dst_root(dst: str) -> str:
    if not dst.startswith("DEST/"):
        return "SRC"                                   # (left in the case's folder, tagged or not)
    d = Path(dst).parent
    return str(d.parent if _DISC_DIR.match(d.name) else d)


def score_variant(skel: dict, expected: dict, res: dict, variant: str) -> dict:
    """The universal checks (no error, no hold, tagged, no file of one album split, no two
    albums joined, idempotent) and, where known, the release."""
    fails = []
    plan = res.get("plan") or {}
    if "error" in plan or not plan:
        return {"ok": False, "status": "fail", "fails": ["error"], "inconclusive": [],
                "error": (plan or {}).get("error", "no plan")[:300]}
    tags_now = {e["rel"]: (e.get("tags") or {}) for e in skel.get("files") or () if e.get("kind") == "audio"}
    subst = {s["as"]: s["rel"] for s in res.get("substituted") or ()}
    where, ids_of, album_of = {}, {}, {}
    held = unresolved = 0
    tiers = []
    for i, a in enumerate(plan.get("albums") or ()):
        tiers.append(a.get("tier"))
        if a.get("held") and not a.get("held_ok"):
            held += 1
        if a.get("tier") in ("unresolved", None) and a.get("status") not in ("ignored", "skipped"):
            unresolved += 1
        for f in a.get("files") or ():
            rel = subst.get(f["src"], f["src"])
            where[rel] = _dst_root(f.get("dst") or "")
            album_of[rel] = i
            now = tags_now.get(rel) or {}
            got = set()
            for k in ("musicbrainz_albumid", "discogs_release_id"):
                if k in (f.get("ids") or {}):
                    v = _first(f["ids"][k])
                elif variant == "as_is":
                    v = _first(now.get(k))
                else:
                    v = ""
                if v:
                    got.add(v)
            if a.get("release_id"):
                got.add(str(a["release_id"]))
            ids_of[rel] = got
    if held:
        fails.append("held")
    if unresolved:
        fails.append("unresolved")
    splits = joins = 0
    release_bad, unproven = [], []
    root_groups = {}
    for g in expected.get("groups") or ():
        files = [r for r in g["files"] if r in where]
        if not files:
            continue
        roots = {where[r] for r in files}
        if len(roots) > 1:
            splits += 1
        for r in roots - {"SRC"}:
            root_groups.setdefault(r, set()).add(g["key"] if g["has_id"] else "noid:" + g["key"])
        if g.get("release"):
            want = set(g["release"]["mb"]) | set(g["release"]["discogs"])
            got = set().union(*(ids_of.get(r, set()) for r in files))
            if got & want:
                pass
            elif got:
                release_bad.append(g["key"])           # (another release named: wrong)
            else:
                unproven.append(g["key"])              # (no release named: the pressing not proven - ORG-1)
    joins = sum(1 for keys in root_groups.values() if len([k for k in keys if not k.startswith("noid:")]) > 1)
    if splits:
        fails.append("wrong_move")
    if joins:
        fails.append("wrong_join")
    if release_bad:
        fails.append("wrong_release")
    # idempotence: the re-plan on the plan's own tags gives the same releases, and holds nothing.
    # RPL-1: when the plan or the re-plan asked what the recording does not hold (each such miss
    # answered "nothing there"), a difference proves nothing: inconclusive, neither pass nor fail
    rp = res.get("replan") or {}
    idem = None
    inconclusive = []
    misses = (res.get("plan_misses") or 0) + (res.get("replan_misses") or 0)
    if rp and "error" not in rp:
        a1 = sorted({str(a.get("release_id")) for a in plan.get("albums") or () if a.get("release_id")})
        a2 = sorted({str(a.get("release_id")) for a in rp.get("albums") or () if a.get("release_id")})
        idem = a1 == a2 and not any(a.get("held") and not a.get("held_ok") for a in rp.get("albums") or ())
        if a1 and not idem:
            (inconclusive if misses else fails).append("not_idempotent")
    elif rp and "error" in rp:
        fails.append("replan_error")
    status = "fail" if fails else "inconclusive" if inconclusive else "pass"
    return {"ok": status == "pass", "status": status, "fails": fails, "inconclusive": inconclusive,
            "misses": misses, "held": held, "unresolved": unresolved, "splits": splits,
            "joins": joins, "release_checked": sum(1 for g in expected.get("groups") or () if g.get("release")),
            "release_bad": len(release_bad), "pressing_unproven": len(unproven), "idempotent": idem, "tiers": tiers,
            "releases": sorted({str(a.get("release_id")) for a in plan.get("albums") or () if a.get("release_id")})}
