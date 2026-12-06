#!/usr/bin/env python3
"""tools/gen_benchmark.py - a GENERATED, offline album/box-set benchmark for TagMender.

Samples releases from a local release index (release_index.py; seeded and reproducible,
stratified by disc count - 1, 2, 3-9, 10-80 - by format - CD, vinyl - and by whether the
index knows the track lengths) and writes, for each, a folder tree of tiny FLAC files laid
out the way people lay out music: every file in one folder; Disc N / CD N subfolders; one
folder per disc named by its disc title, its number, "(year) Artist - Title", CamelCase,
underscores; albums with their own Disc folders inside a box folder; the parent named like a
box or neutrally ("Stuff", "New folder", the artist); siblings created in a shuffled order; a
disc missing; a bonus or junk folder; tags none / the album only / correct / each disc tagged
as its own album. And negative cases: separate single-disc albums of one artist side by side
(never one album), and the standalone albums a 2-3 disc compilation also holds (each stays
its own).

Each FLAC is ~100 bytes of real (unique, verbatim) audio whose STREAMINFO claims the track's
length, so its header length - what TagMender reads, via mutagen - is the release's.

Ground truth per case in ``<case>/case.json`` (see ``make_case``); the run is scored by
tools/run_gen_benchmark.py.

    python3 tools/gen_benchmark.py --index PATH --n 100 --seed 1 --out DIR
    python3 tools/gen_benchmark.py --synthetic --n 20 --out DIR      # a FakeDump index
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import release_index as ri  # noqa: E402
import index_http as ih  # noqa: E402

GEN_VERSION = 1
# (the library root every case is planned from: named as a music library is, never read as an
# artist or an album)
LIB_NAME = "Music"
MAX_TRACKS = 1200                  # (a release of more audio tracks is not sampled)
STRATA = {"1": (1, 1), "2": (2, 2), "3-9": (3, 9), "10-80": (10, 80)}

# --------------------------------------------------------------------------
# FLAC writing: a real, tiny, unique stream whose STREAMINFO states the length
# --------------------------------------------------------------------------

_RATE = 44100
_BLOCK = 32


def _crc8(data: bytes) -> int:
    c = 0
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
    return c


def _crc16(data: bytes) -> int:
    c = 0
    for b in data:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x8005) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c


def _frame(uniq: bytes) -> bytes:
    """One FLAC frame: 32 stereo 16-bit samples, verbatim subframes, from UNIQ's bytes."""
    hdr = bytes([0xFF, 0xF8, (0b0110 << 4) | 0b1001, (0b0001 << 4) | (0b100 << 1), 0x00, _BLOCK - 1])
    hdr += bytes([_crc8(hdr)])
    seed = hashlib.sha256(uniq).digest()
    raw = (seed * ((_BLOCK * 4) // len(seed) + 1))[:_BLOCK * 2]
    # (quiet: samples in -256..255, distinct per file)
    samples = [((raw[i] << 1) - 256) for i in range(_BLOCK * 2)]
    body = b""
    for ch in range(2):
        body += b"\x02" + struct.pack(">%dh" % _BLOCK, *samples[ch * _BLOCK:(ch + 1) * _BLOCK])
    fr = hdr + body
    return fr + struct.pack(">H", _crc16(fr))


def _streaminfo(total_samples: int, frame_len: int) -> bytes:
    bits = (_RATE << 44) | (1 << 41) | (15 << 36) | (total_samples & ((1 << 36) - 1))
    return (struct.pack(">HH", 4096, 4096) + frame_len.to_bytes(3, "big") + frame_len.to_bytes(3, "big")
            + bits.to_bytes(8, "big") + b"\x00" * 16)


def _vorbis(tags: dict) -> bytes:
    vendor = b"tagmender-genbench"
    items = [f"{k.upper()}={v}".encode("utf-8") for k, v in tags.items() if v not in (None, "")]
    out = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(items))
    for it in items:
        out += struct.pack("<I", len(it)) + it
    return out


def write_flac(path: Path, length_ms: int, tags: dict | None, uniq: str, cd: bool = True) -> None:
    """PATH: a FLAC of LENGTH_MS by its STREAMINFO (mutagen, ffprobe), TAGS as Vorbis comments.
    CD: the length in whole CD sectors (588 samples), as a rip of a CD is."""
    fr = _frame(uniq.encode("utf-8"))
    samples = max(1, int(round(length_ms * _RATE / 1000)))
    if cd:
        samples = max(588, int(round(samples / 588)) * 588)
    blocks = [(0, _streaminfo(samples, len(fr)))]
    if tags:
        blocks.append((4, _vorbis(tags)))
    data = b"fLaC"
    for i, (t, body) in enumerate(blocks):
        last = 0x80 if i == len(blocks) - 1 else 0
        data += bytes([last | t]) + len(body).to_bytes(3, "big") + body
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data + fr)


_JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f"
                      "141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101"
                      "011100ffc4001f0000010501010101010100000000000000000102030405060708090a0bffc400b5100002010303020403"
                      "050504040000017d01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a1617"
                      "18191a25262728292a3435363738393a434445464748494a535455565758595a636465666768696a737475767778797a83"
                      "8485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7"
                      "d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda0008010100003f00fbd3ffd9")

# --------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------


def safe(name: str, limit: int = 110) -> str:
    s = re.sub(r'[/\\\x00-\x1f:*?"<>|]', "-", name or "").strip().strip(".") or "Untitled"
    while len(s.encode("utf-8")) > limit:
        s = s[:-1]
    return s.strip() or "Untitled"


def camel(s: str) -> str:
    return "".join(w[:1].upper() + w[1:] for w in re.findall(r"\w+", s)) or "Untitled"


def underscores(s: str) -> str:
    return re.sub(r"\s+", "_", s.strip())


# --------------------------------------------------------------------------
# Sampling
# --------------------------------------------------------------------------

def _audio(info):
    return [m for m in info["media"] if m["is_audio"]]


def _fmt_class(info) -> str:
    fm = [m["format"] for m in _audio(info)]
    if fm and all(ih.is_vinyl(f) for f in fm):
        return "vinyl"
    if fm and all("CD" in (f or "") for f in fm):
        return "cd"
    return "other"


def _known(info) -> bool:
    return all(x > 0 for m in _audio(info) for x in (m["lengths_ms"] or [0]))


class Sampler:
    """Release ids of the index by disc stratum (one pass, ORDER BY id: reproducible)."""

    def __init__(self, conn, rng: random.Random):
        self.conn, self.rng = conn, rng
        self.buckets = {k: array.array("q") for k in STRATA}
        for rid, am in conn.execute("SELECT id, audio_medium_count FROM release ORDER BY id"):
            for k, (lo, hi) in STRATA.items():
                if am is not None and lo <= am <= hi:
                    self.buckets[k].append(rid)
                    break

    def usable(self, info) -> bool:
        aud = _audio(info)
        if not aud or any(not m["track_count"] for m in aud):
            return False
        if sum(m["track_count"] for m in aud) > MAX_TRACKS:
            return False
        return bool((info.get("title") or "").strip() and (info.get("artist") or "").strip())

    def pick(self, stratum, fmt=None, known=None, tries=4000, exclude=()):
        """A release of STRATUM (fmt "cd"/"vinyl", known lengths True/False when given); the
        constraints relaxed (known, then fmt) when none is found. (info, relaxed list)."""
        b = self.buckets[stratum]
        if not b:
            return None, ["empty stratum"]
        for relax in ([], ["known"], ["known", "fmt"]):
            for _ in range(tries if not relax else tries // 2):
                rid = b[self.rng.randrange(len(b))]
                if rid in exclude:
                    continue
                info = ri.release_info(self.conn, rid)
                if not info or not self.usable(info):
                    continue
                if fmt and "fmt" not in relax and _fmt_class(info) != fmt:
                    continue
                if known is not None and "known" not in relax and _known(info) != known:
                    continue
                return info, relax
        return None, ["none found"]


def equivalents(conn, discs_lengths, gid) -> list[str]:
    """The releases holding exactly these discs by their lengths ('whole'), GID first: any of
    them is a correct identification (nothing in the files tells them apart)."""
    out = [gid]
    if discs_lengths and all(all(x > 0 for x in d) for d in discs_lengths):
        try:
            for r in ri.releases_for_discs(conn, discs_lengths, partial_limit=0):
                if r["kind"] == "whole" and r["gid"] not in out:
                    out.append(r["gid"])
        except sqlite3.Error:
            pass
    return out


def groups_of(conn, gids) -> list[str]:
    """The release groups of these releases (an unproven pressing is tagged as its album -
    its release group - with no release ID: PRF-1)."""
    out = []
    for g in gids:
        row = conn.execute("SELECT release_group_gid FROM release WHERE gid = ?", (g,)).fetchone()
        if row and row[0] and row[0] not in out:
            out.append(row[0])
    return out


def containing(conn, discs_lengths, exclude=()) -> list[str]:
    """Releases holding every one of these discs among others (a box, a compilation): not the
    case's release, but one the discs truly are on."""
    out = []
    if discs_lengths and all(all(x > 0 for x in d) for d in discs_lengths):
        try:
            for r in ri.releases_for_discs(conn, discs_lengths, partial_limit=50):
                if r["matched"] == len(discs_lengths) and r["gid"] not in exclude and r["gid"] not in out:
                    out.append(r["gid"])
        except sqlite3.Error:
            pass
    return out[:50]


def slice_equivalents(conn, discs_lengths, gid) -> list[str]:
    """For a release with a disc missing: releases holding the discs there ('whole' or 'slice')
    plus GID itself."""
    out = [gid]
    if discs_lengths and all(all(x > 0 for x in d) for d in discs_lengths):
        try:
            for r in ri.releases_for_discs(conn, discs_lengths, partial_limit=0):
                if r["kind"] in ("whole", "slice") and r["gid"] not in out and len(out) < 50:
                    out.append(r["gid"])
        except sqlite3.Error:
            pass
    return out


# --------------------------------------------------------------------------
# Case building
# --------------------------------------------------------------------------

class CaseWriter:
    def __init__(self, case_dir: Path, rng: random.Random):
        self.dir, self.rng = case_dir, rng
        self.lib = case_dir / LIB_NAME
        self.units = []               # ground truth units
        self.free = []                # files nothing is scored on (scans, notes)
        self.n_files = 0

    def rel(self, p: Path) -> str:
        return str(p.relative_to(self.dir))

    def disc_files(self, info, medium, folder: Path, tags_mode: str, album_tag: str, total_discs: int,
                   year: int, name_style: str, flat_prefix: bool, lengths_override=None) -> dict:
        """Write one disc's tracks into FOLDER; {relpath: disc position}."""
        gid, artist, pos = info["gid"], info.get("artist") or "", medium["position"]
        lens = medium["lengths_ms"] or [0] * medium["track_count"]
        names = ih.release_tracks(info)
        out = {}
        for i, ln in enumerate(lens, 1):
            real = ln if ln > 0 else (lengths_override or {}).get((pos, i)) or self.rng.randint(90_000, 420_000)
            title = names[(pos, i)][0]
            if name_style == "track":
                base = f"Track {i:02d}"
            else:
                base = f"{i:02d} - {title}"
            if flat_prefix:
                base = f"{pos}-{base}" if name_style != "track" else f"{pos}-Track {i:02d}"
            tags = None
            if tags_mode != "none":
                tags = {"title": title, "artist": artist, "albumartist": artist, "album": album_tag,
                        "tracknumber": str(i), "date": str(year)}
                if tags_mode == "correct":
                    tags.update({"discnumber": str(pos), "totaldiscs": str(total_discs),
                                 "tracktotal": str(len(lens))})
            path = folder / (safe(base) + ".flac")
            write_flac(path, real, tags, f"{self.dir.name}|{gid}|{pos}|{i}", cd=not ih.is_vinyl(medium["format"]))
            out[self.rel(path)] = pos
            self.n_files += 1
        return out

    def junk(self, folder: Path):
        s = folder / "Scans"
        s.mkdir(parents=True, exist_ok=True)
        for n in ("front.jpg", "back.jpg"):
            (s / n).write_bytes(_JPEG)
            self.free.append(self.rel(s / n))
        (folder / "info.txt").write_text("ripped with care\n")
        self.free.append(self.rel(folder / "info.txt"))

    def bonus(self, folder: Path, artist: str, year: int, tagged: bool):
        name = self.rng.choice(["Bonus", "Extras", "Bonus Tracks", "Live Bonus"])
        d = folder / name
        files = {}
        for i in range(1, self.rng.randint(1, 3) + 1):
            title = f"Bonus {ih.track_title('bonus', artist, 99, i, 0)}"
            tags = ({"title": title, "artist": artist, "albumartist": artist, "album": f"{name} {year}",
                     "tracknumber": str(i)} if tagged else None)
            p = d / f"{i:02d} - {safe(title)}.flac"
            write_flac(p, self.rng.randint(61_000, 333_000), tags, f"{self.dir.name}|bonus|{i}")
            files[self.rel(p)] = 1
            self.n_files += 1
        self.units.append({"name": "bonus", "role": "foreign", "gid": None, "accept_gids": [],
                           "files": files, "keep_together": True, "must_join": False})


def disc_folder_name(conv, info, m, n_total, year) -> str:
    title, artist, pos = info.get("title") or "", info.get("artist") or "", m["position"]
    mt = (m.get("title") or "").strip()
    label = mt or f"{title} (Disc {pos})"
    if conv == "disc":
        return f"Disc {pos}"
    if conv == "cd":
        return f"CD {pos}"
    if conv == "cd0":
        return f"CD{pos:02d}"
    if conv == "disc_title":
        return f"Disc {pos} - {mt}" if mt else f"Disc {pos}"
    if conv == "title":
        return mt or f"{title} CD{pos}"
    if conv == "number":
        return f"{pos:02d}" if n_total >= 10 else str(pos)
    if conv == "year_artist_title":
        return f"({year}) {artist} - {label}"
    if conv == "camel":
        return camel(label)
    if conv == "underscore":
        return underscores(f"{artist} - {label}")
    raise ValueError(conv)


INSIDE = ("disc", "cd", "cd0", "disc_title")                          # (Disc N inside an album folder)
PER_DISC = ("title", "number", "year_artist_title", "camel", "underscore", "disc_title", "cd")


def box_name(rng, info, n, year, neutral):
    artist, title = info.get("artist") or "", info.get("title") or ""
    if neutral:
        return rng.choice(["Stuff", "New folder", "__ARTIST__"])
    return rng.choice([f"{artist} - {title}", f"{title} ({n}{'LP' if _fmt_class(info) == 'vinyl' else 'CD'} Box Set)" if n > 1 else title,
                       f"{artist} - {title} [{year}] [FLAC]", f"{year} - {title}"])


def make_set_case(cw: CaseWriter, conn, info, rng, relaxed, stratum):
    """A positive case: one release, its discs laid out one of the ways people do."""
    artist, title = info.get("artist") or "", info.get("title") or ""
    year = ih.group_year(info.get("release_group_gid"), info["gid"])
    media = _audio(info)
    n = len(media)
    layout = {"stratum": stratum, "discs": n, "format": _fmt_class(info), "known_lengths": _known(info),
              "relaxed": relaxed}
    partial = n >= 3 and rng.random() < 0.15
    if partial:
        drop = rng.choice(media[1:]) if rng.random() < 0.7 else media[0]
        media = [m for m in media if m is not drop]
        layout["missing_disc"] = drop["position"]
    if n == 1:
        shape = "flat"
    else:
        shape = rng.choices(["flat", "disc_dirs", "per_disc", "albums_with_discs"],
                            weights=[1, 3, 3, 2 if n >= 4 else 0])[0]
    layout["shape"] = shape
    neutral = rng.random() < 0.35
    layout["parent"] = "neutral" if neutral else "box"
    tags = rng.choice(["none", "album_only", "correct", "own_album"] if shape != "flat" and n > 1 else
                      ["none", "album_only", "correct"])
    if n == 1 and tags == "album_only":
        tags = "correct"
    layout["tags"] = tags
    pname = box_name(rng, info, n, year, neutral)
    if pname == "__ARTIST__":
        top = cw.lib / safe(artist)
        layout["parent_name"] = "artist"
    else:
        top = (cw.lib / safe(pname)) if neutral else (cw.lib / safe(artist) / safe(pname))
        layout["parent_name"] = pname if neutral else "box-like"
    name_style = "track" if tags == "none" and rng.random() < 0.3 else "title"
    files = {}

    def album_tag(m):
        if tags == "own_album":
            return (m.get("title") or "").strip() or f"{title} (Disc {m['position']})"
        return title

    order = list(media)
    rng.shuffle(order)                                    # (siblings created in a shuffled order)
    if shape == "flat":
        for m in order:
            files.update(cw.disc_files(info, m, top, tags, album_tag(m), len(media), year, name_style,
                                       flat_prefix=n > 1))
    elif shape == "disc_dirs":
        conv = rng.choice(INSIDE)
        layout["disc_names"] = conv
        for m in order:
            files.update(cw.disc_files(info, m, top / safe(disc_folder_name(conv, info, m, n, year)), tags,
                                       album_tag(m), len(media), year, name_style, False))
    elif shape == "per_disc":
        convs = [c for c in PER_DISC if c != "title" or any((m.get("title") or "").strip() for m in media)]
        conv = rng.choice(convs)
        layout["disc_names"] = conv
        names = {m["position"]: safe(disc_folder_name(conv, info, m, n, year)) for m in media}
        if len(set(names.values())) < len(names):          # (two discs of one title: numbered)
            names = {p: safe(f"{v} ({p})") for p, v in names.items()}
        for m in order:
            files.update(cw.disc_files(info, m, top / names[m["position"]], tags, album_tag(m), len(media),
                                       year, name_style, False))
    else:                                                 # albums_with_discs
        chunks, i = [], 0
        while i < len(media):
            k = rng.choice([1, 1, 2])
            chunks.append(media[i:i + k])
            i += k
        conv = rng.choice(("year_artist_title", "camel", "number", "title", "underscore"))
        inner = rng.choice(INSIDE[:3])
        layout["disc_names"] = f"{conv}+{inner}"
        rng.shuffle(chunks)
        for j, ch in enumerate(chunks):
            m0 = ch[0]
            label = (m0.get("title") or "").strip() or f"{title} Part {media.index(m0) + 1}"
            aname = {"year_artist_title": f"({year}) {artist} - {label}", "camel": camel(label),
                     "number": f"{media.index(m0) + 1:02d} - {label}", "title": label,
                     "underscore": underscores(label)}[conv]
            adir = top / safe(f"{aname} [{m0['position']}]" if any(
                c is not ch and ((c[0].get('title') or '').strip() or f"{title} Part {media.index(c[0]) + 1}") == label
                for c in chunks) else aname)
            for m in ch:
                d = adir / safe(disc_folder_name(inner, info, m, n, year)) if len(ch) > 1 else adir
                files.update(cw.disc_files(info, m, d, tags, album_tag(m) if tags != "own_album" else label,
                                           len(media), year, name_style, False))
    discs_lengths = [m["lengths_ms"] for m in media]
    accept = (slice_equivalents if partial else equivalents)(conn, discs_lengths, info["gid"])
    cw.units.append({"name": "release", "role": "release", "gid": info["gid"], "accept_gids": accept,
                     "accept_groups": groups_of(conn, accept),
                     "containing_gids": containing(conn, discs_lengths, accept),
                     "files": files, "keep_together": True, "must_join": True,
                     "check_discs": len(_audio(info)) > 1})
    if rng.random() < 0.15:
        cw.bonus(top, artist, year, tagged=tags != "none")
        layout["bonus"] = True
    if rng.random() < 0.2:
        cw.junk(top)
        layout["junk"] = True
    return {"kind": "set", "expect": "one_album_partial" if partial else "one_album", "layout": layout,
            "release": {"gid": info["gid"], "title": title, "artist": artist, "discs": len(_audio(info)),
                        "tracks": sum(m["track_count"] for m in _audio(info))}}


def album_folder_name(rng, info, year) -> str:
    artist, title = info.get("artist") or "", info.get("title") or ""
    return rng.choice([f"{year} - {title}", title, f"{artist} - {title} ({year})", f"({year}) {title}"])


def _standalone_unit(cw, conn, rng, info, folder, tags, year, accept=None):
    m = _audio(info)[0]
    files = cw.disc_files(info, m, folder, tags, info.get("title") or "", 1, year, "title", False)
    accept = accept or equivalents(conn, [m["lengths_ms"]], info["gid"])
    cw.units.append({"name": f"album:{info['title']}", "role": "album", "gid": info["gid"],
                     "accept_gids": accept, "accept_groups": groups_of(conn, accept),
                     "containing_gids": containing(conn, [m["lengths_ms"]], accept),
                     "files": files, "keep_together": True, "must_join": True, "check_discs": False})


def artist_releases(conn, side, artist, exclude_rg=(), limit=400) -> list[int]:
    """Release ids credited exactly to ARTIST (from the search sidecar)."""
    p = ih._fts_phrase("artist", artist)
    if not p:
        return []
    ids = [r[0] for r in side.execute("SELECT rowid FROM fts WHERE fts MATCH ? LIMIT ?", (p, limit))]
    ids.sort()
    out = []
    for i in ids:
        row = conn.execute("SELECT artist_credit_name, audio_medium_count, release_group_gid FROM release WHERE id=?",
                           (i,)).fetchone()
        if row and row[0] == artist and row[1] == 1 and row[2] not in exclude_rg:
            out.append(i)
    return out


def make_artist_case(cw: CaseWriter, conn, side, sampler, rng):
    """NEGATIVE: several separate single-disc albums of one artist in the artist's folder."""
    for _ in range(400):
        info, _r = sampler.pick("1", tries=200)
        if not info:
            break
        artist = info.get("artist") or ""
        if not artist or artist.casefold() in ("various artists", "[unknown]", "[anonymous]"):
            continue
        others = artist_releases(conn, side, artist)
        picked, groups, titles = [info], {info.get("release_group_gid")}, {(info["title"] or "").casefold()}
        rng.shuffle(others)
        for rid in others:
            o = ri.release_info(conn, rid)
            if not o or not sampler.usable(o) or o.get("release_group_gid") in groups:
                continue
            t = (o["title"] or "").casefold()
            if t in titles or len(_audio(o)[0]["lengths_ms"]) < 3:
                continue
            picked.append(o)
            groups.add(o.get("release_group_gid"))
            titles.add(t)
            if len(picked) >= rng.randint(3, 5):
                break
        if len(picked) < 2:
            continue
        tags = rng.choice(["none", "correct", "correct"])
        top = cw.lib / safe(artist)
        names = set()
        for o in picked:
            year = ih.group_year(o.get("release_group_gid"), o["gid"])
            nm = safe(album_folder_name(rng, o, year))
            while nm in names:
                nm += " (2)"
            names.add(nm)
            _standalone_unit(cw, conn, rng, o, top / nm, tags, year)
        return {"kind": "artist_albums", "expect": "separate",
                "layout": {"albums": len(picked), "tags": tags, "parent_name": "artist"},
                "release": {"artist": artist, "gids": [o["gid"] for o in picked]}}
    return None


def make_compilation_case(cw: CaseWriter, conn, sampler, rng):
    """NEGATIVE: the standalone albums a 2-3 disc compilation also holds, side by side in the
    artist's folder: each its own album, never the compilation."""
    for _ in range(6000):
        st = rng.choice(["2", "3-9"])
        info, _r = sampler.pick(st, known=True, tries=50)
        if not info or _r or len(_audio(info)) > 3:
            continue
        parts = []
        for m in _audio(info):
            got = None
            for hit in ri.media_for_disc(conn, m["lengths_ms"]):
                if hit["release"] == info["id"] or hit["position"] != 1:
                    continue
                o = ri.release_info(conn, hit["release"])
                if o and len(_audio(o)) == 1 and sampler.usable(o) and o["gid"] not in [p["gid"] for p in parts]:
                    got = o
                    break
            if not got:
                break
            parts.append(got)
        if len(parts) != len(_audio(info)):
            continue
        tags = rng.choice(["none", "correct", "correct"])
        names = set()
        for o in parts:
            year = ih.group_year(o.get("release_group_gid"), o["gid"])
            top = cw.lib / safe(o.get("artist") or "Unknown")
            nm = safe(album_folder_name(rng, o, year))
            while nm in names:
                nm += " (2)"
            names.add(nm)
            m = _audio(o)[0]
            acc = [g for g in equivalents(conn, [m["lengths_ms"]], o["gid"]) if g != info["gid"]]
            _standalone_unit(cw, conn, rng, o, top / nm, tags, year, accept=acc)
        return {"kind": "compilation_parts", "expect": "separate",
                "layout": {"albums": len(parts), "tags": tags, "parent_name": "artist"},
                "release": {"compilation": info["gid"], "compilation_title": info["title"],
                            "gids": [o["gid"] for o in parts]}}
    return None


def plan_mix(n, rng):
    """The kinds of N cases: ~70% sets (strata 20/30/30/20 %), ~15% artist albums, ~15% compilations."""
    kinds = []
    for i in range(n):
        x = rng.random()
        if x < 0.15:
            kinds.append(("artist_albums", None, None, None))
        elif x < 0.30:
            kinds.append(("compilation_parts", None, None, None))
        else:
            st = rng.choices(list(STRATA), weights=[20, 30, 30, 20])[0]
            fmt = "vinyl" if rng.random() < 0.2 else "cd"
            known = rng.random() >= 0.15
            kinds.append(("set", st, fmt, known))
    return kinds


def generate(index_path, out_dir, n=20, seed=1, work_dir=None, progress=print) -> list[dict]:
    """Write N cases into OUT_DIR (emptied first when it holds an earlier run); the case list."""
    out_dir = Path(out_dir)
    if out_dir.exists():
        if not (out_dir / "cases.json").exists() and any(out_dir.iterdir()):
            raise SystemExit(f"{out_dir} is not empty and holds no earlier benchmark: refused")
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    conn = ri.open_index(index_path)
    if conn is None:
        raise SystemExit(f"no usable release index at {index_path}")
    side_path = ih.build_sidecar(index_path, work_dir or out_dir.parent / "tm-genbench-cache", progress=progress)
    side = sqlite3.connect(f"file:{side_path}?mode=ro", uri=True)
    rng = random.Random(seed)
    t0 = time.time()
    sampler = Sampler(conn, random.Random(seed * 7919 + 1))
    if progress:
        progress(f"sampler: {', '.join(f'{k}: {len(v)}' for k, v in sampler.buckets.items())} releases "
                 f"({time.time() - t0:.0f}s)")
    cases = []
    used = set()
    for i, (kind, st, fmt, known) in enumerate(plan_mix(n, rng)):
        cid = f"c{i + 1:04d}"
        crng = random.Random(f"{seed}:{cid}")
        cdir = out_dir / cid
        cw = CaseWriter(cdir, crng)
        meta = None
        if kind == "set":
            info, relaxed = sampler.pick(st, fmt, known, exclude=used)
            if info:
                used.add(info["id"])
                meta = make_set_case(cw, conn, info, crng, relaxed, st)
        elif kind == "artist_albums":
            meta = make_artist_case(cw, conn, side, sampler, crng)
        else:
            meta = make_compilation_case(cw, conn, sampler, crng)
        if meta is None:                                  # (none found of that kind: a set instead)
            info, relaxed = sampler.pick("2", exclude=used)
            if not info:
                continue
            used.add(info["id"])
            meta = make_set_case(cw, conn, info, crng, relaxed + [f"no {kind} found"], "2")
        case = {"id": cid, "gen_version": GEN_VERSION, "seed": seed, "plan_path": LIB_NAME, **meta,
                "units": cw.units, "free_files": cw.free, "n_files": cw.n_files}
        (cdir / "case.json").write_text(json.dumps(case, indent=1, ensure_ascii=False), encoding="utf-8")
        cases.append({"id": cid, "kind": case["kind"], "expect": case["expect"], "files": cw.n_files})
        if progress:
            progress(f"{cid} {case['kind']:17} {case['expect']:17} {cw.n_files:5d} files  "
                     f"{json.dumps(case.get('layout'), ensure_ascii=False)[:150]}")
    (out_dir / "cases.json").write_text(json.dumps({"index": str(index_path), "seed": seed, "n": n,
                                                    "gen_version": GEN_VERSION, "cases": cases}, indent=1),
                                        encoding="utf-8")
    side.close()
    conn.close()
    return cases


# --------------------------------------------------------------------------
# A synthetic index (tests/test_release_index.py FakeDump) for development and tests
# --------------------------------------------------------------------------

def build_synthetic_index(path, seed=3) -> Path:
    """A small release index from a FakeDump: artists with several single-disc albums (CD and
    vinyl, some lengths unknown), 2-disc sets, 3-9 disc sets, 10-14 disc boxes, compilations
    whose discs are standalone albums too, and a second pressing of some releases."""
    sys.path.insert(0, str(ROOT / "tests"))
    from test_release_index import FakeDump  # noqa: E402
    rng = random.Random(seed)
    d = FakeDump(seed=seed)
    d.add("medium_format", id=5, name='12" Vinyl')
    d.add("medium_format", id=6, name="Vinyl")
    artists = []
    for k in range(10):
        ac = 100 + k
        name = " ".join(w.capitalize() for w in rng.sample(ih._WORDS, 2))
        d.add("artist_credit", id=ac, name=f"The {name}" if k % 3 == 0 else name)
        artists.append((ac, name if k % 3 else f"The {name}"))

    def disc(nt=None, known=True):
        nt = nt or rng.randint(4, 11)
        return [rng.randint(95_000, 470_000) if known or rng.random() < 0.5 else None for _ in range(nt)]

    def title():
        return " ".join(w.capitalize() for w in rng.sample(ih._WORDS, rng.choice([1, 2, 3])))

    real_add = d.add_release

    def add_release(title, media, **kw):
        for m in media:                                   # (half the CDs with their disc ID attached)
            L = m["lengths"]
            if m.get("fmt", 1) == 1 and all(x for x in L) and rng.random() < 0.5:
                m["discid"] = ih.mb_discid(ih.toc_of(L))
        return real_add(title, media, **kw)
    d.add_release = add_release
    singles = {}
    for ac, _name in artists:
        for _ in range(rng.randint(3, 5)):
            vin = rng.random() < 0.25
            L = disc(known=rng.random() > 0.15)
            t = title()
            d.add_release(t, [{"lengths": L, "fmt": 5 if vin else 1}], ac=ac, barcode=str(rng.randint(10**11, 10**12)))
            singles.setdefault(ac, []).append(L)
            if rng.random() < 0.2:                        # (a second pressing, same lengths)
                d.add_release(t, [{"lengths": L, "fmt": 1}], ac=ac)
    for n_discs, count in ((2, 6), (3, 3), (5, 2), (8, 1), (11, 2), (14, 1)):
        for _ in range(count):
            ac = rng.choice(artists)[0]
            vin = n_discs <= 3 and rng.random() < 0.3
            known = rng.random() > 0.15
            titled = rng.random() < 0.5
            media = [{"lengths": disc(known=known), "fmt": (5 if vin else 1),
                      "title": title() if titled else None} for _ in range(n_discs)]
            if n_discs >= 5 and rng.random() < 0.5:
                media.append({"lengths": [600_000], "fmt": 3})     # (a DVD in the box)
            d.add_release(title() + (" Box" if n_discs >= 5 else ""), media, ac=ac)
    for ac, _name in artists[:5]:                        # compilations of standalone albums
        L = singles[ac][:rng.choice([2, 3])]
        if all(x is not None for disc_ in L for x in disc_):
            d.add_release("Original Album Classics", [{"lengths": x} for x in L], ac=ac)
    dump = Path(tempfile.mkdtemp(prefix="tm-fakedump-")) / "mbdump.tar.bz2"
    d.write(dump)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ri.build_index(dump, path, progress=lambda _m: None, decompressor="python", check_md5=False, force=True)
    shutil.rmtree(dump.parent, ignore_errors=True)
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--index", help="release index (default: the synthetic one with --synthetic)")
    ap.add_argument("--synthetic", action="store_true", help="build and use a small FakeDump index")
    ap.add_argument("--out", default=str(Path(tempfile.gettempdir()) / "tm-genbench" / "cases"))
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    out = Path(a.out).expanduser().resolve()
    for bad in ("/media/", "/mnt/"):
        if str(out).startswith(bad):
            raise SystemExit(f"refused: {out} (generated cases never go under {bad})")
    index = a.index
    if a.synthetic:
        index = str(out.parent / "synthetic_index.sqlite")
        build_synthetic_index(index, seed=a.seed)
    if not index:
        index = str(ri.default_index_path())
    generate(index, out, n=a.n, seed=a.seed)
    print(f"written: {out}")


if __name__ == "__main__":
    main()
