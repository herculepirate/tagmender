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

PERTURBATIONS (--perturb mix, or names): what real collections do to that - rips whose lengths
drift, vinyl rips, MP3 / M4A files with encoder delay, a track missing or one extra, tags that
lie, and releases hidden from the index the engine sees ("not in the database", a pressing not
there, a Discogs-only release). Each case records its perturbations; see PERTURBATIONS below.
And albums in no database that still look like one (NEG_KINDS: a frankenstein of real lengths of
different releases, a release's tracks under another artist, another performance of a release's
title) - scored as unknown - and a known release whose track titles start with a number.
Cases are generated one at a time (``Gen.case``): a run can stream, resume and run in parallel.

--real (version 6, ARCHITECTURE_V2 decision 20): the files carry the releases' REAL track titles,
track artists and dates from the local MusicBrainz data file (mb_data.sqlite, mb_local.py), and
a track the index has no length for takes its recording's length - random only when neither is
known; a unit whose every length is random is "unreachable" (scored apart). Without --real the
files are as version 5 wrote them.

Generator 7 (2026-12-07, the owner: "work on your weak points, which is basically box sets. Try a
few soundboards as well"): --focus boxes generates ONLY multi-disc boxes, by BOX_SHAPES - large
boxes (10-50 discs), partial boxes (some discs of one), the discs of a box named and tagged after
their original albums ("YYYY - Original Album" in the box's folder: the box is the answer), a box
only Discogs has, one disc of a box alone in a neutral folder, two boxes of one artist side by
side - each case's shape in its layout ("box_shape", scored per shape). And the NEG kind
"soundboard": a live show of a real artist no database lists (real titles of its releases in a
show's order, every length its own, crowd and banter tracks, "YYYY-MM-DD Venue" tags and folders)
- scored as unknown; some beside an official live album of the same titles kept in the index.
--perturb soundboard: every case one; in --perturb mix a few (SOUNDBOARD_SHARE). Without --focus
every case is as version 6 wrote it, but for the mix's soundboards.

Ground truth per case in ``<case>/case.json`` (see ``make_case``); the run is scored by
tools/run_gen_benchmark.py.

    python3 tools/gen_benchmark.py --index PATH --n 100 --seed 1 --out DIR
    python3 tools/gen_benchmark.py --synthetic --n 20 --out DIR      # a FakeDump index
    python3 tools/gen_benchmark.py --index PATH --n 100 --seed 11 --perturb mix --out DIR
    python3 tools/gen_benchmark.py --index PATH --n 100 --seed 11 --perturb mix --real --out DIR
    python3 tools/gen_benchmark.py --index PATH --n 500 --seed 11 --focus boxes --real --out DIR
    python3 tools/gen_benchmark.py --index PATH --n 100 --seed 11 --perturb soundboard --real --out DIR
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

GEN_VERSION = 7                    # (7: --focus boxes (BOX_SHAPES) and the soundboard NEG kind - every other case
                                   # as version 6 wrote it; 5: same_title_other_artist holds other releases' lengths; 3: the review kinds - lying_identity, bonus_edition, inbox_unrelated, loose tracks;
                                   # 4: NEG_KINDS - frankenstein, same_title_other_artist, numeric_titles, other_performance;
                                   # 6: --real - real titles, track artists, dates and recording lengths from the local
                                   # MusicBrainz data; every case records its random lengths per unit ("random_lengths",
                                   # "unreachable") and a hidden pressing's own group's visible releases
                                   # ("own_group_visible"). Without --real a case's files are as version 5 wrote them)
# (the library root every case is planned from: named as a music library is, never read as an
# artist or an album)
LIB_NAME = "Music"
MAX_TRACKS = 1200                  # (a release of more audio tracks is not sampled)
# (--real's data file: beside this computer's release index, named from the home folder - the
# benchmark runner isolates XDG_DATA_HOME)
DEFAULT_MB_DATA = Path("~/.local/share/tagmender/mb_data.sqlite").expanduser()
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


# --------------------------------------------------------------------------
# Lossy files: an MP3 (Xing frame count, no LAME gapless info) and an M4A (mdhd duration) whose
# header length is the track's PLUS the encoder's delay, as a player without gapless data reads
# a real rip: an MP3 ~ +25..50 ms (576 + 529 samples, padded to whole 1152-sample frames), an
# AAC M4A ~ +48..71 ms (2112 priming samples, whole 1024-sample frames)
# --------------------------------------------------------------------------

_MP3_HDR = bytes([0xFF, 0xFB, 0x90, 0x64])      # (MPEG-1 Layer III, 128 kbit/s, 44.1 kHz, joint stereo)
_MP3_FRAME = 417                                # (144 * 128000 / 44100 bytes)


def _lossy_tags(tags: dict | None) -> dict:
    """Vorbis-style TAGS as EasyID3 / EasyMP4 keys (totals folded into "n/total")."""
    if not tags:
        return {}
    t = {k: v for k, v in tags.items() if v not in (None, "") and k not in ("totaldiscs", "tracktotal")}
    if tags.get("tracktotal") and t.get("tracknumber"):
        t["tracknumber"] = f"{t['tracknumber']}/{tags['tracktotal']}"
    if tags.get("totaldiscs") and t.get("discnumber"):
        t["discnumber"] = f"{t['discnumber']}/{tags['totaldiscs']}"
    return t


def write_mp3(path: Path, length_ms: int, tags: dict | None, uniq: str) -> None:
    """PATH: an MP3 whose Xing header gives LENGTH_MS plus the encoder delay (mutagen reads
    frames * 1152 / 44100); TAGS (Vorbis-style keys) as ID3v2.3."""
    samples = int(round(length_ms * _RATE / 1000))
    frames = max(1, -(-(samples + 576 + 529) // 1152))
    xing = bytearray(_MP3_FRAME)
    xing[:4] = _MP3_HDR
    xing[36:48] = b"Xing" + struct.pack(">II", 1, frames)
    seed = hashlib.sha256(uniq.encode("utf-8")).digest()
    body = b""
    for k in range(4):                                    # (a few frames to sync on, unique bytes)
        fr = bytearray(_MP3_FRAME)
        fr[:4] = _MP3_HDR
        fr[40:72] = hashlib.sha256(seed + bytes([k])).digest()
        body += bytes(fr)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(xing) + body)
    t = _lossy_tags(tags)
    if t:
        import mutagen.easyid3
        e = mutagen.easyid3.EasyID3()
        for k, v in t.items():
            e[k] = str(v)
        e.save(path, v2_version=3)


def _box(t: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + t + payload


def _fbox(t: bytes, flags: int, payload: bytes) -> bytes:
    return _box(t, b"\0" + flags.to_bytes(3, "big") + payload)


def _desc(tag: int, payload: bytes) -> bytes:
    return bytes([tag, len(payload)]) + payload


def write_m4a(path: Path, length_ms: int, tags: dict | None, uniq: str) -> None:
    """PATH: an AAC M4A whose mdhd duration is LENGTH_MS plus AAC priming (mutagen and
    ffprobe read it); TAGS (Vorbis-style keys) as iTunes atoms."""
    samples = int(round(length_ms * _RATE / 1000))
    nfr = -(-(samples + 2112) // 1024)
    dur = nfr * 1024
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    mvhd = _fbox(b"mvhd", 0, struct.pack(">IIIIIH", 0, 0, _RATE, dur, 0x10000, 0x100) + b"\0" * 10 + matrix
                 + b"\0" * 24 + struct.pack(">I", 2))
    tkhd = _fbox(b"tkhd", 7, struct.pack(">IIIII", 0, 0, 1, 0, dur) + b"\0" * 8
                 + struct.pack(">hhhH", 0, 0, 0x100, 0) + matrix + struct.pack(">II", 0, 0))
    mdhd = _fbox(b"mdhd", 0, struct.pack(">IIIIHH", 0, 0, _RATE, dur, 0x55C4, 0))
    hdlr = _fbox(b"hdlr", 0, struct.pack(">I", 0) + b"soun" + b"\0" * 12 + b"SoundHandler\0")
    dcd = _desc(0x04, bytes([0x40, 0x15]) + b"\0\x01\x00" + struct.pack(">II", 128000, 128000)
                + _desc(0x05, bytes([0x12, 0x10])))       # (AAC LC, 44.1 kHz, stereo)
    esds = _fbox(b"esds", 0, _desc(0x03, struct.pack(">HB", 1, 0) + dcd + _desc(0x06, b"\x02")))
    mp4a = _box(b"mp4a", b"\0" * 6 + struct.pack(">H", 1) + b"\0" * 8
                + struct.pack(">HHHHI", 2, 16, 0, 0, _RATE << 16) + esds)
    stbl_head = (_fbox(b"stsd", 0, struct.pack(">I", 1) + mp4a) + _fbox(b"stts", 0, struct.pack(">III", 1, nfr, 1024))
                 + _fbox(b"stsc", 0, struct.pack(">IIII", 1, 1, nfr, 1)) + _fbox(b"stsz", 0, struct.pack(">II", 1, nfr)))
    dinf = _box(b"dinf", _fbox(b"dref", 0, struct.pack(">I", 1) + _fbox(b"url ", 1, b"")))
    ftyp = _box(b"ftyp", b"M4A " + struct.pack(">I", 0) + b"M4A mp42isom")
    data = hashlib.sha256(uniq.encode("utf-8")).digest() * 4

    def moov(off):
        stbl = _box(b"stbl", stbl_head + _fbox(b"stco", 0, struct.pack(">II", 1, off)))
        mdia = _box(b"mdia", mdhd + hdlr + _box(b"minf", _fbox(b"smhd", 0, b"\0" * 4) + dinf + stbl))
        return _box(b"moov", mvhd + _box(b"trak", tkhd + mdia))
    head = ftyp + moov(len(ftyp) + len(moov(0)) + 8)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head + _box(b"mdat", data))
    t = _lossy_tags(tags)
    if t:
        import mutagen.easymp4
        e = mutagen.easymp4.EasyMP4(path)
        for k, v in t.items():
            e[k] = str(v)
        e.save()


AUDIO_EXT = {"flac": ".flac", "mp3": ".mp3", "m4a": ".m4a"}


def write_audio(stem: Path, audio: str, length_ms: int, tags: dict | None, uniq: str, cd: bool = True) -> Path:
    """STEM + the extension of AUDIO ("flac", "mp3", "m4a"), written; its path."""
    path = stem.with_name(stem.name + AUDIO_EXT[audio])
    if audio == "flac":
        write_flac(path, length_ms, tags, uniq, cd=cd)
    elif audio == "mp3":
        write_mp3(path, length_ms, tags, uniq)
    else:
        write_m4a(path, length_ms, tags, uniq)
    return path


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

    def pick(self, stratum, fmt=None, known=None, tries=4000, exclude=(), want=None):
        """A release of STRATUM (fmt "cd"/"vinyl", known lengths True/False when given, WANT(info)
        true when given - never relaxed); the constraints relaxed (known, then fmt) when none is
        found. (info, relaxed list)."""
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
                if want is not None and not want(info):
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
# Perturbations: what real collections do to a release's files (each case records which)
# --------------------------------------------------------------------------

# drift          track lengths as real rips have them: each track 0.3-1.5 % off (either way), now and
#                then one track 3-8 % off; a CD rip still in whole sectors
# vinyl_rip      a vinyl release ripped from the record: per-side speed 0-1.5 % off, each track up to
#                3 % in all, run-in / run-out silence (0.5-5 s) on each side's first and last track,
#                not in whole sectors, no disc ID
# mp3, m4a       lossy files: the header length carries the encoder delay (write_mp3, write_m4a)
# missing_track  one track absent (the last - a hidden or bonus track - or one in the middle)
# extra_track    a file the release does not list: a hidden track after the last, or the pregap
#                (track 0) of the first disc split off
# bad_tags       tags that lie: another album title, no artist, or a typo in album and artist
# not_in_db      the release's whole release group (and every release of the same discs) hidden
#                from the index the engine and the stub see: nothing can be identified; the files
#                must be kept together, tagged from what is known, never held, never joined wrong
# pressing_missing  the release and every release of the same discs hidden, other releases of
#                its group still there: the right album is findable, its pressing is not
# discogs_only   as not_in_db, for a release Discogs has (the index lists its Discogs ids): the
#                truth is a Discogs release, which this offline stub cannot serve - scored as
#                not_in_db ("tagged from what is known, no wrong move")
PERTURBATIONS = ("drift", "vinyl_rip", "mp3", "m4a", "missing_track", "extra_track", "bad_tags",
                 "not_in_db", "pressing_missing", "discogs_only")
# (2026-12-06, independent review: classes the benchmark did not measure)
# lying_identity  the files tagged as ANOTHER album (another title and artist), the release's group
#                 hidden: lengths alone must never name it (scored as not_in_db)
# bonus_edition   a bonus track after the last, the edition hidden (the album's other releases there):
#                 the album is right, its pressing is not provable (scored as pressing_missing)
NEW_PERTURBATIONS = ("lying_identity", "bonus_edition")
HIDING = ("not_in_db", "pressing_missing", "discogs_only")
_HIDES_AS = {"lying_identity": "not_in_db", "bonus_edition": "pressing_missing"}
# (the share of a "mix" run's cases, chosen by a stream of their own - the other cases stay as they were)
EXTRA_SHARE = 0.12
_SECONDARY = ("drift", "mp3", "m4a", "bad_tags")
_NEG_PERTS = ("drift", "mp3", "m4a", "bad_tags", "missing_track", "extra_track")
# (2026-12-07, ARCHITECTURE_V2 3.8b, decision 14: FALSE identifications where they really happen -
# albums in no database whose lengths or names still look like one that is. Case kinds of their
# own, each recorded as its perturbation; N1, N2, N4 are scored as unknown - right only when no
# release and no release group is claimed, a claim is a false_id)
# frankenstein   (N1) 5-12 files whose lengths are real track lengths of DIFFERENT index releases
#                (one each, different release groups: no release holds them), untagged or tagged as a
#                made-up album of a made-up artist, in a neutral folder ("New folder", "Stuff",
#                "Downloads") or an "Artist - Album" folder of made-up names
# same_title_other_artist  (N2) another artist's album of a release's title: its track count, OTHER
#                releases' lengths (gen 5), tagged / foldered as a made-up artist's; the release kept in
#                the index as the trap
# numeric_titles (N3) a single-disc release, kept and known, whose track titles start with a number
#                ("2 Minutes To Midnight": index_http.numeric_title, the stub serving the same) in files
#                named "NN-<title>" tagged album / artist / title / track, no disc tag - a normal known
#                case (identified right, one disc: its disc numbers checked)
# other_performance  (N4) a single-disc release's title and track count, each length 1.5-3 s off
#                (another performance), tagged with the album title and track numbers but NO artist,
#                in a neutral folder; the release and every release of the same discs hidden
NEG_KINDS = ("frankenstein", "same_title_other_artist", "numeric_titles", "other_performance")
# (a "mix" run: a case the EXTRA_SHARE stream left alone becomes one of these with NEG_SHARE, by
# a stream of its own - weights 3:2:2:2, of 1000 cases ~18, 12, 12, 12; every other case
# stays exactly as it was)
NEG_SHARE = 0.06
NEG_WEIGHTS = (3, 2, 2, 2)
_NEUTRAL = ("New folder", "Stuff", "Downloads")
# (gen 7) soundboard  a live show of a real artist that no database lists: 8-20 tracks, real titles of
#                the artist's releases in a show's order (with --real the data file's), each length
#                its own (+15-60 % on the studio one, or another value entirely, never within 5 s / 4 %
#                of any version the index or its recordings know), 1-3 crowd / banter tracks of
#                0.5-3 min, tagged with the artist and "YYYY-MM-DD Venue, City" / "Live at Venue
#                YYYY", in "Artist - YYYY-MM-DD Venue (SBD)" / "Artist/YYYY-MM-DD City" / "...
#                [Soundboard]" - scored as unknown (LIV-1: the owner's tags kept). Variant
#                "official_live": the titles of an official live album of the artist the index
#                holds (kept, the trap), the lengths fresh. A NEG kind of its own: --perturb
#                soundboard, and in a "mix" the cases the NEG stream's draw puts at its top
#                SOUNDBOARD_SHARE (never one NEG_KINDS takes - every other case stays as it was)
SOUNDBOARD = "soundboard"
SOUNDBOARD_SHARE = 0.02
_BANTER = ("Intro", "Crowd", "Encore Break", "Banter", "Tuning")
_VENUES = (("Fillmore West", "San Francisco"), ("Winterland", "San Francisco"), ("Hammersmith Odeon", "London"),
           ("Paradiso", "Amsterdam"), ("Olympia", "Paris"), ("Budokan", "Tokyo"), ("Capitol Theatre", "Passaic"),
           ("Palladium", "New York"), ("Rainbow Theatre", "London"), ("Musikhalle", "Hamburg"),
           ("Spectrum", "Philadelphia"), ("Cow Palace", "Daly City"), ("Apollo", "Manchester"),
           ("Vorst Nationaal", "Brussels"), ("Hallenstadion", "Zurich"), ("Roxy", "Los Angeles"))
# (gen 7, --focus boxes) the shapes of a box-focused run and their weights:
# large            a box of 10-50 discs, every disc there
# partial          a box of 4-50 discs, 2..n-1 of them there (a run of discs, or any)
# original_albums  every disc named "YYYY - Original Album" and tagged as that album (its title, year,
#                  track numbers, no disc number) in the box's folder - at least half of them the
#                  index's standalone albums of the same artist: expected the box
# discogs_only     a box (3-50 discs) Discogs has, hidden as discogs_only hides
# disc_alone       one disc of a box (3+ discs) alone in a neutral folder: that disc of the box, or a
#                  release holding it (a slice, its standalone album), or album level - never a split
# two_boxes        two boxes (2-50 discs, other release groups) of one artist side by side: each its own
BOX_SHAPES = ("large", "partial", "original_albums", "discogs_only", "disc_alone", "two_boxes")
BOX_WEIGHTS = (25, 20, 20, 10, 15, 10)
FOCI = ("boxes",)


def choose_perturbations(rng: random.Random, kind: str) -> list[str]:
    """The perturbations of one case ("mix"): a set gets one (12 % none), sometimes a second of
    drift / lossy / bad tags; the negative kinds none (30 %) or one or two that keep each album
    what it is."""
    if kind == "set":
        if rng.random() < 0.12:
            return []
        out = [rng.choice(PERTURBATIONS)]
        if rng.random() < 0.3:
            sec = rng.choice(_SECONDARY)
            if sec not in out and not ({sec, *out} >= {"mp3", "m4a"}) and not (sec == "drift" and "vinyl_rip" in out):
                out.append(sec)
        return out
    if rng.random() < 0.3:
        return []
    out = [rng.choice(_NEG_PERTS)]
    if rng.random() < 0.3:
        sec = rng.choice(_NEG_PERTS)
        if sec not in out and not ({sec, *out} >= {"mp3", "m4a"}):
            out.append(sec)
    return out


def typo(s: str, rng: random.Random) -> str:
    """S with one typing slip: two letters swapped, one dropped or one doubled."""
    idx = [i for i, ch in enumerate(s) if ch.isalpha()]
    if len(idx) < 3:
        return s + s[-1:] if s else s
    i = rng.choice(idx[1:-1])
    k = rng.randrange(3)
    if k == 0 and i + 1 < len(s):
        return s[:i] + s[i + 1] + s[i] + s[i + 2:]
    if k == 1:
        return s[:i] + s[i + 1:]
    return s[:i] + s[i] + s[i:]


# --------------------------------------------------------------------------
# Case building
# --------------------------------------------------------------------------

class CaseWriter:
    def __init__(self, case_dir: Path, rng: random.Random, perturb=()):
        self.dir, self.rng = case_dir, rng
        self.lib = case_dir / LIB_NAME
        self.units = []               # ground truth units
        self.free = []                # files nothing is scored on (scans, notes)
        self.n_files = 0
        self.perturb = list(perturb)
        self.audio = "mp3" if "mp3" in self.perturb else "m4a" if "m4a" in self.perturb else "flac"
        self.unit_plan = {}           # (begin_unit: this unit's missing / extra track, odd track, tags)
        self.log = []                 # (what was perturbed, for case.json)
        self.hidden = set()           # (release MBIDs hidden from the engine's index and the stub)
        self.numeric = False          # (track titles starting with a number: numeric_titles)
        self.data = None              # (real mode: the MusicBrainz data file's connection - Gen sets it)
        self._real = {}               # (gid -> its real release JSON, or None)
        self.random_files = set()     # (files of a release track whose length was made up: none known)
        self.extra_files = set()      # (files the release does not list: pregap, hidden, bonus track)

    def rel(self, p: Path) -> str:
        return str(p.relative_to(self.dir))

    # ---- real mode (gen 6): what the local MusicBrainz data says of a release ----------------
    def real(self, info) -> dict | None:
        """INFO's release JSON from the data file (real mode), else None."""
        if self.data is None:
            return None
        gid = info["gid"]
        if gid not in self._real:
            self._real[gid] = ih.real_release(self.data, gid)
        return self._real[gid]

    def year(self, info) -> int:
        """The year a release's folders and tags carry: its real date's (real mode), else the
        made-up year the stub serves (index_http.group_year)."""
        return ih.real_year(self.real(info)) or ih.group_year(info.get("release_group_gid"), info["gid"])

    def tracks(self, info) -> dict:
        """{(disc, track): (title, track artist or None, recording length ms)}: the real titles,
        artists and recording lengths in real mode (the stub serves the same), else
        index_http.release_tracks' made-up titles."""
        names = ih.release_tracks(info, numeric=self.numeric)
        rt = ih.real_tracks(self.real(info))
        out = {}
        for k, (t, _rec) in names.items():
            r = rt.get(k)
            if r and r["title"]:
                out[k] = (ih.numeric_title(r["title"]) if self.numeric else r["title"], r["artist"] or None,
                          r["recording_length"] or 0)
            else:
                out[k] = (t, None, 0)
        return out

    def begin_unit(self, info, media):
        """Decide, once per unit, what its perturbations do to it."""
        rng, p = self.rng, {}
        pos_ok = [m for m in media if (m["track_count"] or 0) >= 3]
        if "missing_track" in self.perturb and pos_ok:
            m = rng.choice(pos_ok)
            tc = m["track_count"]
            p["missing"] = (m["position"], tc if rng.random() < 0.6 else rng.randint(2, tc - 1))
            self.log.append({"unit": info["gid"], "missing": list(p["missing"])})
        if "extra_track" in self.perturb and media:
            if rng.random() < 0.5:
                p["extra"] = ("hidden", media[-1]["position"], rng.randint(20_000, 300_000))
            else:
                p["extra"] = ("pregap", media[0]["position"], rng.randint(2_000, 45_000))
            self.log.append({"unit": info["gid"], "extra": list(p["extra"])})
        if "drift" in self.perturb and rng.random() < 0.35:
            m = rng.choice(media)
            p["odd"] = (m["position"], rng.randint(1, max(1, m["track_count"] or 1)),
                        rng.choice((-1, 1)) * rng.uniform(0.03, 0.08))
        if "bonus_edition" in self.perturb and media:
            p["extra"] = ("hidden", media[-1]["position"], rng.randint(120_000, 300_000))
            self.log.append({"unit": info["gid"], "bonus_edition": list(p["extra"])})
        if "lying_identity" in self.perturb:
            w = [x.capitalize() for x in rng.sample(ih._WORDS, 4)]
            p["tags"] = {"album": f"{w[0]} {w[1]}", "artist": f"{w[2]} {w[3]}", "albumartist": f"{w[2]} {w[3]}"}
            self.log.append({"unit": info["gid"], "lying_identity": dict(p["tags"])})
        if "bad_tags" in self.perturb:
            k = rng.choice(["other_title", "no_artist", "typo"])
            title, artist = info.get("title") or "", info.get("artist") or ""
            if k == "other_title":
                other = rng.choice(["Greatest Hits", f"The Best of {artist}", "Live",
                                    " ".join(w.capitalize() for w in rng.sample(ih._WORDS, 2))])
                p["tags"] = {"album": other}
            elif k == "no_artist":
                p["tags"] = {"artist": None, "albumartist": None}
            else:
                wrong = typo(artist, rng)
                p["tags"] = {"album": typo(title, rng), "artist": wrong, "albumartist": wrong}
            self.log.append({"unit": info["gid"], "bad_tags": k, **{a: b for a, b in p["tags"].items()}})
        self.unit_plan = p

    def _lengths(self, pos: int, lens: list[int], vinyl_rip: bool) -> list[int]:
        """The lengths the files get: the release's, drifted as rips drift."""
        rng, out = self.rng, list(lens)
        if "drift" in self.perturb:
            out = [int(round(x * (1 + rng.choice((-1, 1)) * rng.uniform(0.003, 0.015)))) for x in out]
            odd = self.unit_plan.get("odd")
            if odd and odd[0] == pos and 1 <= odd[1] <= len(out):
                out[odd[1] - 1] = int(round(lens[odd[1] - 1] * (1 + odd[2])))
        if vinyl_rip and out:
            half = max(1, (len(out) + 1) // 2)                 # (sides A and B of the record)
            for side in (range(0, half), range(half, len(out))):
                if not side:
                    continue
                speed = rng.uniform(-0.015, 0.015)
                for i in side:
                    f = max(-0.03, min(0.03, speed + rng.uniform(-0.008, 0.008)))
                    out[i] = int(round(out[i] * (1 + f)))
                out[side[0]] += rng.randint(500, 3000)       # (run-in)
                out[side[-1]] += rng.randint(1000, 5000)     # (run-out)
        return out

    def disc_files(self, info, medium, folder: Path, tags_mode: str, album_tag: str, total_discs: int,
                   year: int, name_style: str, flat_prefix: bool, lengths_override=None) -> dict:
        """Write one disc's tracks into FOLDER; {relpath: disc position}."""
        gid, artist, pos = info["gid"], info.get("artist") or "", medium["position"]
        lens = medium["lengths_ms"] or [0] * medium["track_count"]
        names = self.tracks(info)
        vinyl = ih.is_vinyl(medium["format"])
        vinyl_rip = "vinyl_rip" in self.perturb
        real, made_up = [], set()
        for i, ln in enumerate(lens, 1):
            if ln > 0:
                real.append(ln)
                continue
            got = (lengths_override or {}).get((pos, i))
            if got:
                real.append(got)
                continue
            r = self.rng.randint(90_000, 420_000)       # (drawn either way: both modes lay a case out alike)
            rec = names.get((pos, i), (None, None, 0))[2]
            real.append(rec if rec and rec > 0 else r)  # (gen 6, real: the recording's length when known)
            if not (rec and rec > 0):
                made_up.add(i)
        real = self._lengths(pos, real, vinyl_rip)
        tracks = [(i, names[(pos, i)][0], ln) for i, ln in enumerate(real, 1)]
        artists = {i: names[(pos, i)][1] for i in range(1, len(real) + 1)}
        up = self.unit_plan
        if up.get("missing") and up["missing"][0] == pos:
            tracks = [t for t in tracks if t[0] != up["missing"][1]]
        ex = up.get("extra")
        if ex and ex[1] == pos:
            if ex[0] == "pregap":
                tracks.insert(0, (0, "Pregap", ex[2]))
            else:
                tracks.append((len(lens) + 1, "Hidden Track", ex[2]))
        out = {}
        for i, title, ln in tracks:
            if name_style == "track":
                base = f"Track {i:02d}"
            elif name_style == "nn":                      # ("03-2 Minutes To Midnight")
                base = f"{i:02d}-{title}"
            else:
                base = f"{i:02d} - {title}"
            if flat_prefix:
                base = f"{pos}-{base}" if name_style != "track" else f"{pos}-Track {i:02d}"
            base = getattr(self, "name_prefix", "") + base   # (two albums' loose tracks in one folder)
            tags = None
            if tags_mode != "none":
                tags = {"title": title, "artist": artists.get(i) or artist, "albumartist": artist,
                        "album": album_tag, "tracknumber": str(i), "date": str(year)}
                if self.data is not None and not ih.real_year(self.real(info)):
                    tags.pop("date")                      # (real mode: no date known, none written)
                if tags_mode == "correct":
                    tags.update({"discnumber": str(pos), "totaldiscs": str(total_discs),
                                 "tracktotal": str(len(lens))})
                for k, v in (up.get("tags") or {}).items():
                    if k == "album" and tags_mode == "own_album":
                        continue
                    tags[k] = v
            path = write_audio(folder / safe(base), self.audio, ln, tags, f"{self.dir.name}|{gid}|{pos}|{i}",
                               cd=not (vinyl or vinyl_rip))
            out[self.rel(path)] = pos
            if i in made_up:
                self.random_files.add(self.rel(path))
            if i == 0 or i > len(lens):
                self.extra_files.add(self.rel(path))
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
            p = write_audio(d / f"{i:02d} - {safe(title)}", self.audio, self.rng.randint(61_000, 333_000), tags,
                            f"{self.dir.name}|bonus|{i}")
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


def group_gids(conn, side, rg, limit=3000) -> list[str]:
    """The releases of release group RG (from the search sidecar)."""
    ids = [r[0] for r in side.execute("SELECT release FROM rg WHERE rg = ? LIMIT ?", (rg, limit))]
    out = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        out += [r[0] for r in conn.execute("SELECT gid FROM release WHERE id IN (%s)" % ",".join("?" * len(part)), part)]
    return out


def twins(conn, side, info, limit=400) -> list[str]:
    """Releases of INFO's title and artist credit (folded) with its audio disc layout - as many audio
    discs, each of as many tracks - in any release group: a second database entry of the same album
    (one length apart, so not of equivalents'). Hidden with a not_in_db / discogs_only release
    (2026-12-08, c0518: the box's twin in another group was found and written at album level)."""
    title, artist = info.get("title") or "", info.get("artist") or ""
    p1, p2 = ih._fts_phrase("title", title), ih._fts_phrase("artist", artist)
    if not p1 or not p2:
        return []
    shape = [m["track_count"] for m in _audio(info)]
    fold = lambda t: re.sub(r"[\W_]+", " ", str(t or "").casefold()).strip()      # noqa: E731
    out = []
    try:
        ids = [r[0] for r in side.execute("SELECT rowid FROM fts WHERE fts MATCH ? LIMIT ?", (f"{p1} AND {p2}", limit))]
        for i in ids:
            row = conn.execute("SELECT gid, title, artist_credit_name FROM release WHERE id = ?", (i,)).fetchone()
            if not row or row[0] == info["gid"] or fold(row[1]) != fold(title) or fold(row[2]) != fold(artist):
                continue
            got = [tc for (tc,) in conn.execute("SELECT track_count FROM medium WHERE release = ? AND is_audio "
                                                 "ORDER BY position", (i,))]
            if got == shape:
                out.append(row[0])
    except sqlite3.Error:
        return []
    return out


def group_of(conn, gid) -> str | None:
    row = conn.execute("SELECT release_group_gid FROM release WHERE gid = ?", (gid,)).fetchone()
    return row[0] if row else None


def make_set_case(cw: CaseWriter, conn, info, rng, relaxed, stratum, side=None, opts=None):
    """A positive case: one release, its discs laid out one of the ways people do (and as
    CW.perturb perturbs it). OPTS (gen 7, --focus boxes; none: as before): "keep" - only these disc
    positions there; "whole" - never a disc missing; "top" - the folder the discs go in."""
    opts = opts or {}
    artist, title = info.get("artist") or "", info.get("title") or ""
    year = cw.year(info)
    media = _audio(info)
    n = len(media)
    layout = {"stratum": stratum, "discs": n, "format": _fmt_class(info), "known_lengths": _known(info),
              "relaxed": relaxed}
    if "keep" in opts:                                    # (gen 7: some discs of a box)
        keep = set(opts["keep"])
        layout["missing_discs"] = [m["position"] for m in media if m["position"] not in keep]
        media = [m for m in media if m["position"] in keep]
        partial = True
    else:
        partial = n >= 3 and not opts.get("whole") and rng.random() < 0.15
    if partial and "keep" not in opts:
        drop = rng.choice(media[1:]) if rng.random() < 0.7 else media[0]
        media = [m for m in media if m is not drop]
        layout["missing_disc"] = drop["position"]
    if n == 1:
        shape = "flat"
    else:
        shape = rng.choices(["flat", "disc_dirs", "per_disc", "albums_with_discs"],
                            weights=[1, 3, 3, 2 if n >= 4 else 0])[0]
    layout["shape"] = shape
    neutral = False if "top" in opts else rng.random() < 0.35
    layout["parent"] = "neutral" if neutral else "box"
    tags = rng.choice(["none", "album_only", "correct", "own_album"] if shape != "flat" and n > 1 else
                      ["none", "album_only", "correct"])
    if n == 1 and tags == "album_only":
        tags = "correct"
    if ("bad_tags" in cw.perturb or "lying_identity" in cw.perturb) and tags == "none":  # (tags that lie need tags)
        tags = "album_only" if n > 1 else "correct"
    layout["tags"] = tags
    pname = None if "top" in opts else box_name(rng, info, n, year, neutral)
    if pname is None:
        top = opts["top"]
        layout["parent_name"] = top.name
    elif pname == "__ARTIST__":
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

    cw.begin_unit(info, media)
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
    unit = {"name": "release", "role": "release", "gid": info["gid"], "group": info.get("release_group_gid"),
            "accept_gids": accept, "accept_groups": groups_of(conn, accept),
            "containing_gids": containing(conn, discs_lengths, accept),
            "files": files, "keep_together": True, "must_join": True,
            "check_discs": len(_audio(info)) > 1}
    hide = set()
    mode = next((x for x in cw.perturb if x in HIDING), None) or \
        next((_HIDES_AS[x] for x in cw.perturb if x in _HIDES_AS), None)
    if mode == "pressing_missing" and side is not None:
        hide = set(accept)
        siblings = [g for grp in unit["accept_groups"] for g in group_gids(conn, side, grp) if g not in hide]
        # (gen 6, decision 20: the unit's OWN group's releases left - none, and the siblings are
        # only lookalikes of unrelated groups: the scorer takes the album as unknown)
        own = unit["group"]
        unit["own_group_visible"] = sum(1 for g in (group_gids(conn, side, own) if own else []) if g not in hide)
        if siblings:
            unit.update({"accept_gids": [], "pressing_unprovable": True})
            layout["visible_siblings"] = len(siblings)
        else:                                             # (no other pressing: nothing of it is left)
            mode = "not_in_db"
            cw.perturb = [("not_in_db" if x == "pressing_missing" else x) for x in cw.perturb]
            layout["pressing_missing_as"] = "not_in_db"
    if mode in ("not_in_db", "discogs_only") and side is not None:
        hide = set(accept)
        for grp in unit["accept_groups"]:
            hide.update(group_gids(conn, side, grp))
        hide.update(twins(conn, side, info))              # (2026-12-08: the album's other entries too)
        unit.update({"accept_gids": [], "accept_groups": [], "expect_unknown": True})
        if mode == "discogs_only":
            unit["discogs_ids"] = list(info.get("discogs_ids") or [])
    if hide:
        cw.hidden.update(hide)
        layout["hidden"] = len(hide)
    cw.units.append(unit)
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
    cw.begin_unit(info, [m])
    files = cw.disc_files(info, m, folder, tags, info.get("title") or "", 1, year, "title", False)
    accept = accept or equivalents(conn, [m["lengths_ms"]], info["gid"])
    cw.units.append({"name": f"album:{info['title']}", "role": "album", "gid": info["gid"],
                     "group": info.get("release_group_gid"),
                     "accept_gids": accept, "accept_groups": groups_of(conn, accept),
                     "containing_gids": containing(conn, [m["lengths_ms"]], accept),
                     "files": files, "keep_together": True, "must_join": True, "check_discs": False})


def artist_releases(conn, side, artist, exclude_rg=(), limit=400, media=(1, 1)) -> list[int]:
    """Release ids credited exactly to ARTIST (from the search sidecar), of MEDIA (lo, hi) audio
    media (default single-disc ones)."""
    p = ih._fts_phrase("artist", artist)
    if not p:
        return []
    ids = [r[0] for r in side.execute("SELECT rowid FROM fts WHERE fts MATCH ? LIMIT ?", (p, limit))]
    ids.sort()
    out = []
    for i in ids:
        row = conn.execute("SELECT artist_credit_name, audio_medium_count, release_group_gid FROM release WHERE id=?",
                           (i,)).fetchone()
        if row and row[0] == artist and row[1] is not None and media[0] <= row[1] <= media[1] \
                and row[2] not in exclude_rg:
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
        if "bad_tags" in cw.perturb:                      # (tags that lie need tags)
            tags = "correct"
        top = cw.lib / safe(artist)
        names = set()
        for o in picked:
            year = cw.year(o)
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
        if "bad_tags" in cw.perturb:                      # (tags that lie need tags)
            tags = "correct"
        names = set()
        for o in parts:
            year = cw.year(o)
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


EXTRA_KINDS = ("inbox_unrelated", "loose_tracks_two_albums") + NEW_PERTURBATIONS


def _other_artists(sampler, n, tries=400):
    """N single-disc releases of N different artists (never Various Artists)."""
    out, artists = [], set()
    for _ in range(tries):
        info, _r = sampler.pick("1", tries=200)
        if not info:
            break
        a = (info.get("artist") or "").strip()
        if not a or a.casefold() in ("various artists", "[unknown]", "[anonymous]") or a.casefold() in artists:
            continue
        artists.add(a.casefold())
        out.append(info)
        if len(out) >= n:
            break
    return out


def make_inbox_case(cw: CaseWriter, conn, side, sampler, rng):
    """NEGATIVE (2026-12-06 review): unrelated albums of different artists dropped into one neutral
    folder ("New folder", "Downloads"), each identifiable or not - one of them maybe in no database:
    each filed (or kept) on its own merits, never held back for the others."""
    picked = _other_artists(sampler, rng.randint(3, 4))
    if len(picked) < 3:
        return None
    top = cw.lib / rng.choice(["New folder", "Downloads", "Inbox"])
    hide = rng.random() < 0.5
    for k, o in enumerate(picked):
        year = cw.year(o)
        tags = rng.choice(["none", "correct", "correct"])
        _standalone_unit(cw, conn, rng, o, top / safe(f"{o.get('artist')} - {o.get('title')}"), tags, year)
        if hide and k == 0:
            u = cw.units[-1]
            gone = set(u["accept_gids"])
            for grp in u["accept_groups"]:
                gone.update(group_gids(conn, side, grp))
            cw.hidden.update(gone)
            u.update({"accept_gids": [], "accept_groups": [], "expect_unknown": True})
    return {"kind": "inbox_unrelated", "expect": "separate",
            "layout": {"albums": len(picked), "parent_name": top.name, "hidden_one": hide},
            "release": {"gids": [o["gid"] for o in picked]}}


def make_loose_case(cw: CaseWriter, conn, sampler, rng):
    """NEGATIVE (2026-12-06 review): the loose tracks of two albums of different artists in one
    folder, tagged: two albums, each its own."""
    picked = _other_artists(sampler, 2)
    if len(picked) < 2:
        return None
    top = cw.lib / "Downloads" / rng.choice(["loose", "New folder", "music"])
    for o in picked:
        year = cw.year(o)
        cw.name_prefix = safe(f"{o.get('artist')} - ", 40)
        _standalone_unit(cw, conn, rng, o, top, "correct", year)
    cw.name_prefix = ""
    return {"kind": "loose_tracks_two_albums", "expect": "separate",
            "layout": {"albums": 2, "parent_name": top.name},
            "release": {"gids": [o["gid"] for o in picked]}}


def _made_up(rng, k=2) -> str:
    return " ".join(w.capitalize() for w in rng.sample(ih._WORDS, k))


def _unknown_unit(name, files, gid=None, group=None) -> dict:
    """A unit no release the engine sees holds: right only when nothing is claimed."""
    return {"name": name, "role": "album", "gid": gid, "group": group, "accept_gids": [], "accept_groups": [],
            "containing_gids": [], "files": files, "keep_together": True, "must_join": True,
            "check_discs": False, "expect_unknown": True}


def _hide_pressing(cw, conn, side, info, lengths) -> dict:
    """Hide INFO and every release of the same discs (LENGTHS) from the engine and the stub; its
    group's other releases stay. {hidden, title_visible (the group's releases left)}."""
    hide = set(equivalents(conn, [lengths], info["gid"]))
    grp = info.get("release_group_gid")
    left = [g for g in (group_gids(conn, side, grp) if grp and side is not None else []) if g not in hide]
    cw.hidden.update(hide)
    return {"hidden": len(hide), "title_visible": len(left)}


def _real_artist(info) -> bool:
    a = (info.get("artist") or "").strip().casefold()
    return bool(a) and a not in ("various artists", "[unknown]", "[anonymous]")


def make_frankenstein_case(cw: CaseWriter, conn, sampler, rng):
    """N1 (NEGATIVE, unknown): 5-12 files of real track lengths taken from different releases -
    no release holds them - untagged or tagged as a made-up album, in a neutral or a made-up
    "Artist - Album" folder."""
    k = rng.randint(5, 12)
    lens, sources, groups = [], [], set()
    for _ in range(k * 30):
        info, _r = sampler.pick("1", known=True, tries=200)
        if not info:
            break
        g = info.get("release_group_gid") or info["gid"]
        cand = [x for x in (_audio(info)[0]["lengths_ms"] or []) if 60_000 < x < 600_000]
        if g in groups or not cand:
            continue
        lens.append(rng.choice(cand))
        sources.append(info["gid"])
        groups.add(g)
        if len(lens) == k:
            break
    if len(lens) < 5:
        return None
    try:
        if any(r["kind"] == "whole" for r in ri.releases_for_discs(conn, [lens], partial_limit=0)):
            return None                                   # (some release holds them after all)
    except sqlite3.Error:
        pass
    tagged = rng.random() < 0.5
    artist, album = _made_up(rng), _made_up(rng, rng.choice([1, 2, 3]))
    year = rng.randint(1965, 2022)
    neutral = rng.random() < 0.5
    top = cw.lib / (rng.choice(_NEUTRAL) if neutral else safe(f"{artist} - {album}"))
    names = rng.random() < 0.6 or tagged
    files = {}
    for i, ln in enumerate(lens, 1):
        title = _made_up(rng, rng.choice([2, 3]))
        tags = ({"title": title, "artist": artist, "albumartist": artist, "album": album, "tracknumber": str(i),
                 "date": str(year)} if tagged else None)
        base = f"{i:02d} - {title}" if names else f"Track {i:02d}"
        p = write_audio(top / safe(base), cw.audio, ln, tags, f"{cw.dir.name}|frank|{i}")
        files[cw.rel(p)] = 1
        cw.n_files += 1
    cw.units.append(_unknown_unit("frankenstein", files))
    return {"kind": "frankenstein", "expect": "unknown",
            "layout": {"tracks": len(lens), "tags": "made_up" if tagged else "none",
                       "parent": "neutral" if neutral else "artist_album", "parent_name": top.name},
            "release": {"sources": sources, "title": album if tagged else None, "artist": artist if tagged else None}}


def _pick_single(sampler, side, conn, siblings=False):
    """A single-disc release of known lengths and a real artist (with SIBLINGS: its release group
    holding other releases too - relaxed when none is found)."""
    def want(inf):
        if not _real_artist(inf):
            return False
        if siblings:
            grp = inf.get("release_group_gid")
            return bool(grp and side is not None and len(group_gids(conn, side, grp, limit=2)) > 1)
        return True
    info, relaxed = sampler.pick("1", "cd", True, tries=1500, want=want)
    if info is None and siblings:
        info, relaxed = sampler.pick("1", "cd", True, tries=1500, want=_real_artist)
        relaxed = list(relaxed) + ["siblings"]
    return info, relaxed


def _other_lengths(sampler, rng, n, exclude_group):
    """N real track lengths of releases outside EXCLUDE_GROUP, one per release group (None if not found)."""
    lens, groups = [], {exclude_group}
    for _ in range(n * 30):
        inf, _r = sampler.pick("1", known=True, tries=200)
        if not inf:
            break
        g = inf.get("release_group_gid") or inf["gid"]
        cand = [x for x in (_audio(inf)[0]["lengths_ms"] or []) if 60_000 < x < 600_000]
        if g in groups or not cand:
            continue
        lens.append(rng.choice(cand))
        groups.add(g)
        if len(lens) == n:
            return lens
    return None


def make_same_title_case(cw: CaseWriter, conn, side, sampler, rng):
    """N2 (NEGATIVE, unknown): ANOTHER artist's album of the same title - a release's title and
    track count, the lengths of other releases' tracks (gen 5; gen 4 used the release's own, which
    made the files that very album), tagged and foldered as a made-up artist's; the release itself
    left in the index as the trap: naming it (or its group) is a false identification."""
    info, relaxed = _pick_single(sampler, side, conn, siblings=False)
    if not info:
        return None
    m0 = _audio(info)[0]
    other = _other_lengths(sampler, rng, m0["track_count"], info.get("release_group_gid") or info["gid"])
    if not other:
        return None
    m = dict(m0, lengths_ms=other)
    title, year = info.get("title") or "", cw.year(info)
    fake = _made_up(rng)
    while fake.casefold() == (info.get("artist") or "").casefold():
        fake = _made_up(rng)
    tags = rng.choice(["album_only", "correct", "none"])
    where = rng.choice(["artist_album", "artist/album"] + (["neutral"] if tags != "none" else []))
    top = {"artist_album": cw.lib / safe(f"{fake} - {title}"), "artist/album": cw.lib / safe(fake) / safe(title),
           "neutral": cw.lib / rng.choice(_NEUTRAL)}[where]
    cw.unit_plan = {"tags": {"artist": fake, "albumartist": fake}}
    files = cw.disc_files(info, m, top, tags, title, 1, year, "title", False)
    cw.unit_plan = {}
    cw.log.append({"unit": info["gid"], "same_title_other_artist": fake})
    lay = {"title_visible": True}
    cw.units.append(_unknown_unit("same_title_other_artist", files, info["gid"], info.get("release_group_gid")))
    return {"kind": "same_title_other_artist", "expect": "unknown",
            "layout": {"tags": tags, "parent": where, "relaxed": relaxed, **lay},
            "release": {"gid": info["gid"], "title": title, "artist": info.get("artist"), "tagged_artist": fake,
                        "tracks": m["track_count"]}}


def make_numeric_case(cw: CaseWriter, conn, side, sampler, rng):
    """N3 (KNOWN): a release whose track titles start with a number, files "NN-<title>" tagged
    album / artist / title / track, no disc tag: identified right, one disc."""
    info, relaxed = _pick_single(sampler, side, conn)
    if not info:
        return None
    m = _audio(info)[0]
    artist, title = info.get("artist") or "", info.get("title") or ""
    year = cw.year(info)
    top = rng.choice([cw.lib / safe(artist) / safe(title), cw.lib / safe(f"{artist} - {title}")])
    cw.numeric = True
    files = cw.disc_files(info, m, top, "album_only", title, 1, year, "nn", False)
    accept = equivalents(conn, [m["lengths_ms"]], info["gid"])
    cw.units.append({"name": "release", "role": "release", "gid": info["gid"], "group": info.get("release_group_gid"),
                     "accept_gids": accept, "accept_groups": groups_of(conn, accept),
                     "containing_gids": containing(conn, [m["lengths_ms"]], accept),
                     "files": files, "keep_together": True, "must_join": True, "check_discs": True})
    return {"kind": "numeric_titles", "expect": "one_album", "numeric_title_gids": accept,
            "layout": {"tags": "album_only", "relaxed": relaxed, "parent_name": top.name},
            "release": {"gid": info["gid"], "title": title, "artist": artist, "discs": 1,
                        "tracks": m["track_count"]}}


def make_other_performance_case(cw: CaseWriter, conn, side, sampler, rng):
    """N4 (NEGATIVE, unknown): a release's title and track count, each length 1.5-3 s off (another
    performance), tagged with the album title but no artist, in a neutral folder; the release
    (and the same discs) hidden."""
    info, relaxed = _pick_single(sampler, side, conn)
    if not info:
        return None
    m = _audio(info)[0]
    title = info.get("title") or ""
    top = cw.lib / rng.choice(_NEUTRAL)
    files, shifts = {}, []
    for i, ln in enumerate(m["lengths_ms"] or [0] * m["track_count"], 1):
        ln = ln if ln > 0 else rng.randint(90_000, 420_000)
        d = rng.choice((-1, 1)) * rng.randint(1500, 3000)
        shifts.append(d)
        p = write_audio(top / f"Track {i:02d}", cw.audio, max(1000, ln + d), {"album": title, "tracknumber": str(i)},
                        f"{cw.dir.name}|perf|{i}")
        files[cw.rel(p)] = 1
        cw.n_files += 1
    cw.log.append({"unit": info["gid"], "other_performance": shifts})
    lay = _hide_pressing(cw, conn, side, info, m["lengths_ms"])
    cw.units.append(_unknown_unit("other_performance", files, info["gid"], info.get("release_group_gid")))
    return {"kind": "other_performance", "expect": "unknown",
            "layout": {"tags": "album_no_artist", "parent_name": top.name, "relaxed": relaxed, **lay},
            "release": {"gid": info["gid"], "title": title, "artist": info.get("artist"), "tracks": m["track_count"]}}


# --------------------------------------------------------------------------
# Gen 7: soundboards (a NEG kind) and box-focused cases (--focus boxes)
# --------------------------------------------------------------------------

def _stratum(n_discs: int) -> str:
    return next((k for k, (lo, hi) in STRATA.items() if lo <= n_discs <= hi), "10-80")


def _studio_titles(cw: CaseWriter, infos) -> dict:
    """{casefolded title: [title, every length a version of it has (the index's track lengths and,
    real mode, its recordings')]} of the tracks of INFOS (the stub's titles - real mode the data
    file's)."""
    out = {}
    for inf in infos:
        names = cw.tracks(inf)
        for m in _audio(inf):
            for i, ln in enumerate(m["lengths_ms"] or [0] * (m["track_count"] or 0), 1):
                t, _a, rec = names.get((m["position"], i), ("", None, 0))
                if not (t or "").strip():
                    continue
                e = out.setdefault(t.casefold(), [t, []])
                e[1] += [x for x in (ln, rec) if x and x > 0]
    return out


def _live_length(rng, versions) -> int:
    """A live length of a song whose known versions are VERSIONS (ms): +15-60 % on one of them, or
    another value entirely - never within 5 s or 4 % of any of them."""
    for _ in range(50):
        if versions and rng.random() < 0.7:
            ln = int(round(rng.choice(versions) * (1 + rng.uniform(0.15, 0.60))))
        else:
            ln = rng.randint(150_000, 720_000)
        if all(abs(ln - v) > max(5000, 0.04 * v) for v in versions):
            return ln
    return max(versions or [0]) * 2 + rng.randint(10_000, 60_000)


def _artist_others(conn, side, sampler, rng, info, most=5) -> list:
    """Up to MOST other releases (1-3 discs, other release groups) credited exactly to INFO's artist."""
    if side is None:
        return []
    ids = artist_releases(conn, side, info["artist"], exclude_rg={info.get("release_group_gid")}, media=(1, 3))
    rng.shuffle(ids)
    out, groups = [], {info.get("release_group_gid")}
    for rid in ids[:12]:
        o = ri.release_info(conn, rid)
        if o and sampler.usable(o) and o.get("release_group_gid") not in groups:
            out.append(o)
            groups.add(o.get("release_group_gid"))
        if len(out) >= most:
            break
    return out


def make_soundboard_case(cw: CaseWriter, conn, side, sampler, rng):
    """SOUNDBOARD (NEGATIVE, unknown): a live show of a real artist no database lists - see
    SOUNDBOARD. 30 %: variant "official_live" - the titles of an official live album of the artist
    the index holds (kept: the trap), the lengths fresh."""
    official = rng.random() < 0.3
    live = None
    if official:
        def want_live(inf):
            return (_real_artist(inf) and bool(re.search(r"\blive\b", inf.get("title") or "", re.I))
                    and sum(m["track_count"] or 0 for m in _audio(inf)) >= 7)
        live, relaxed = sampler.pick("1", None, True, tries=3000, want=want_live)
        if live is None:                                  # (no live album of a real artist: any album stands in)
            live, relaxed = sampler.pick("1", None, True, tries=3000, want=lambda inf: _real_artist(inf) and sum(
                m["track_count"] or 0 for m in _audio(inf)) >= 7)
            relaxed = list(relaxed) + ["no live album"]
        if live is None:
            return None
        infos = [live] + _artist_others(conn, side, sampler, rng, live)
        studio = _studio_titles(cw, infos)                # (every version of its titles the index knows)
        titles = {k: studio[k] for k in _studio_titles(cw, [live])}
    else:
        infos, relaxed = [], []
        for _ in range(60):
            info, relaxed = sampler.pick("1", None, None, tries=200, want=_real_artist)
            if not info:
                return None
            infos = [info] + _artist_others(conn, side, sampler, rng, info)
            if len(_studio_titles(cw, infos)) >= 7:
                break
        else:
            return None
        titles = studio = _studio_titles(cw, infos)
    artist = infos[0]["artist"]
    if len(titles) < 7:
        return None
    n_banter = rng.randint(1, 3)
    k = rng.randint(8, 20)
    keys = sorted(titles)
    rng.shuffle(keys)
    songs = keys[:max(8 - n_banter, min(len(keys), k - n_banter))]   # (official_live: its titles, in another order)
    tracks = [(studio[s][0], _live_length(rng, studio[s][1]), False) for s in songs]
    banter = rng.sample(_BANTER, n_banter)
    for b in banter:
        ln = rng.randint(30_000, 180_000)
        if b == "Intro":
            tracks.insert(0, (b, ln, True))
        elif b == "Encore Break":
            tracks.insert(max(1, len(tracks) - rng.randint(1, 3)), (b, ln, True))
        else:
            tracks.insert(rng.randint(1, len(tracks)), (b, ln, True))
    base_year = max(cw.year(inf) for inf in infos)
    year = min(2024, base_year + rng.randint(0, 4))
    date = f"{year}-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}"
    venue, city = rng.choice(_VENUES)
    album = rng.choice([f"{date} {venue}, {city}", f"Live at {venue} {year}"])
    folder = rng.choice(["sbd", "artist_city", "bracket"])
    top = {"sbd": cw.lib / safe(f"{artist} - {date} {venue} (SBD)"),
           "artist_city": cw.lib / safe(artist) / safe(f"{date} {city}"),
           "bracket": cw.lib / safe(f"{artist} - {date} {venue}, {city} [Soundboard]")}[folder]
    name_style = rng.choice(["nn_title", "nn_space", "t"])
    cd = rng.random() < 0.5
    files, lens = {}, []
    for i, (title, ln, _b) in enumerate(tracks, 1):
        tags = {"title": title, "artist": artist, "albumartist": artist, "album": album, "tracknumber": str(i),
                "date": date}
        base = {"nn_title": f"{i:02d} - {title}", "nn_space": f"{i:02d} {title}", "t": f"t{i:02d} {title}"}[name_style]
        p = write_audio(top / safe(base), cw.audio, ln, tags, f"{cw.dir.name}|sbd|{i}", cd=cd)
        files[cw.rel(p)] = 1
        lens.append(ln)
        cw.n_files += 1
    try:                                                  # (no release of these lengths: never seen so far)
        if any(r["kind"] == "whole" for r in ri.releases_for_discs(conn, [lens], partial_limit=0)):
            return None
    except sqlite3.Error:
        pass
    cw.log.append({"soundboard": {"songs": len(songs), "banter": banter, "date": date, "venue": venue}})
    gid = live["gid"] if official else None
    cw.units.append(_unknown_unit("soundboard", files, gid, live.get("release_group_gid") if official else None))
    return {"kind": SOUNDBOARD, "expect": "unknown",
            "layout": {"variant": "official_live" if official else "plain", "tracks": len(tracks), "songs": len(songs),
                       "banter": len(banter), "album_tag": album, "folder": folder, "parent_name": top.name,
                       "relaxed": relaxed, "studio_releases": len(infos)},
            "release": {"artist": artist, "title": album, "date": date, "live_gid": gid,
                        "live_title": live["title"] if official else None,
                        "sources": [inf["gid"] for inf in infos],
                        "songs": [studio[s][0] for s in songs]}}


def original_albums(conn, sampler, info, need=1) -> dict:
    """{disc position: the standalone single-disc release of INFO's own artist (another release
    group) holding exactly that disc by its lengths} - each album (release group) one disc's at
    most (one album's mixes on three discs is no box of albums); stopped once NEED can no longer
    be met."""
    out, artist, used = {}, (info.get("artist") or "").casefold(), set()
    aud = _audio(info)
    misses = 0
    for m in aud:
        L = m["lengths_ms"] or []
        got = None
        if L and all(x > 0 for x in L):
            for hit in ri.media_for_disc(conn, L):
                if hit["release"] == info["id"] or hit["position"] != 1:
                    continue
                o = ri.release_info(conn, hit["release"])
                if (o and len(_audio(o)) == 1 and sampler.usable(o) and (o.get("artist") or "").casefold() == artist
                        and o.get("release_group_gid") not in used | {info.get("release_group_gid")}):
                    got = o
                    break
        if got:
            out[m["position"]] = got
            used.add(got.get("release_group_gid"))
        else:
            misses += 1
            if len(aud) - misses < need:
                break
    return out


def _box_unit(conn, info, files, media, partial=False, check_discs=True) -> dict:
    lens = [m["lengths_ms"] for m in media]
    accept = (slice_equivalents if partial else equivalents)(conn, lens, info["gid"])
    return {"name": "release", "role": "release", "gid": info["gid"], "group": info.get("release_group_gid"),
            "accept_gids": accept, "accept_groups": groups_of(conn, accept),
            "containing_gids": containing(conn, lens, accept),
            "files": files, "keep_together": True, "must_join": True, "check_discs": check_discs}


def _release_meta(info) -> dict:
    return {"gid": info["gid"], "title": info.get("title") or "", "artist": info.get("artist") or "",
            "discs": len(_audio(info)), "tracks": sum(m["track_count"] for m in _audio(info))}


def make_original_albums_case(cw: CaseWriter, conn, sampler, rng):
    """A box whose discs are named and tagged after their ORIGINAL albums ("Complete Albums
    Collection"): each disc in "YYYY - Original Album" (the original's year and title - the box's
    disc title or "Box (Disc n)" for a disc no standalone album holds) in the box's folder, tagged
    album / artist / title / track / date of that album, no disc number. Expected: the box."""
    found = {}

    def want(inf):
        aud = _audio(inf)
        if not (2 <= len(aud) <= 50) or not _real_artist(inf):
            return False
        need = max(2, (len(aud) + 1) // 2)
        origs = original_albums(conn, sampler, inf, need)
        if len(origs) >= need:
            found[inf["gid"]] = origs
            return True
        return False
    first = rng.choices(["2", "3-9", "10-80"], weights=[2, 6, 2])[0]
    info, relaxed = None, []
    for st in [first] + [x for x in ("3-9", "2", "10-80") if x != first]:
        info, relaxed = sampler.pick(st, None, True, tries=1500, want=want)
        if info:
            break
    if info is None:
        return None
    origs = found[info["gid"]]
    artist, title = info.get("artist") or "", info.get("title") or ""
    year = cw.year(info)
    media = _audio(info)
    top = rng.choice([cw.lib / safe(artist) / safe(title), cw.lib / safe(f"{artist} - {title}")])
    cw.begin_unit(info, media)
    order = list(media)
    rng.shuffle(order)
    files, names, discs = {}, set(), []
    for m in order:
        o = origs.get(m["position"])
        oy, ot = (cw.year(o), o.get("title") or "") if o else (year, (m.get("title") or "").strip()
                                                              or f"{title} (Disc {m['position']})")
        nm = safe(f"{oy} - {ot}")
        while nm in names:
            nm += " (2)"
        names.add(nm)
        files.update(cw.disc_files(info, m, top / nm, "album_only", ot, len(media), oy, "title", False))
        discs.append({"position": m["position"], "original": o["gid"] if o else None, "folder": nm})
    cw.units.append(_box_unit(conn, info, files, media))
    return {"kind": "box", "expect": "one_album",
            "layout": {"stratum": _stratum(len(media)), "discs": len(media), "originals": len(origs),
                       "tags": "original_album", "parent_name": top.name, "relaxed": relaxed,
                       "known_lengths": _known(info), "disc_folders": sorted(discs, key=lambda d: d["position"])},
            "release": _release_meta(info)}


def make_box_disc_alone_case(cw: CaseWriter, conn, sampler, rng):
    """One disc of a box (3+ discs) alone in a neutral folder, untagged, tagged with the box's title
    or fully (disc number of the box): expected that disc of the box or a release holding it
    (slice_equivalents: a slice, its standalone album), or album level - never a split."""
    st = rng.choice(["3-9", "3-9", "10-80"])
    info, relaxed = sampler.pick(st, "cd", True, want=lambda inf: 3 <= len(_audio(inf)) <= 80)
    if info is None:
        return None
    media = _audio(info)
    known = [m for m in media if m["lengths_ms"] and all(x > 0 for x in m["lengths_ms"])]
    m = rng.choice(known or media)
    title, year = info.get("title") or "", cw.year(info)
    top = cw.lib / rng.choice(_NEUTRAL)
    tags = rng.choice(["none", "album_only", "correct"])
    name_style = "track" if tags == "none" and rng.random() < 0.3 else "title"
    cw.begin_unit(info, [m])
    files = cw.disc_files(info, m, top, tags, title, len(media), year, name_style, False)
    cw.units.append(_box_unit(conn, info, files, [m], partial=True, check_discs=False))
    return {"kind": "box", "expect": "one_album_partial",
            "layout": {"stratum": st, "discs": len(media), "disc": m["position"], "tags": tags,
                       "parent": "neutral", "parent_name": top.name, "relaxed": relaxed,
                       "known_lengths": _known(info)},
            "release": _release_meta(info)}


def make_two_boxes_case(cw: CaseWriter, conn, side, sampler, rng):
    """Two boxes (2-50 discs, other release groups and titles) of one artist side by side - in
    the artist's folder or as "Artist - Title" folders: each its own, never joined."""
    pair = None
    for _ in range(300):
        info, relaxed = sampler.pick(rng.choice(["2", "3-9", "3-9", "10-80"]), None, True, tries=200,
                                     want=lambda inf: _real_artist(inf) and len(_audio(inf)) <= 50)
        if not info:
            break
        if side is None:
            continue
        others = artist_releases(conn, side, info["artist"], exclude_rg={info.get("release_group_gid")},
                                 media=(2, 50))
        rng.shuffle(others)
        for rid in others[:40]:
            o = ri.release_info(conn, rid)
            if (o and sampler.usable(o) and (o.get("title") or "").casefold() != (info.get("title") or "").casefold()
                    and o.get("release_group_gid") != info.get("release_group_gid")):
                pair = (info, o, relaxed)
                break
        if pair:
            break
    if not pair:
        return None
    a, b, relaxed = pair
    artist = a.get("artist") or ""
    style = rng.choice(["artist", "side"])
    tops = []
    for inf in (a, b):
        t = (cw.lib / safe(artist) / safe(inf.get("title") or "") if style == "artist"
             else cw.lib / safe(f"{artist} - {inf.get('title') or ''}"))
        while t in tops:
            t = t.with_name(t.name + " (2)")
        tops.append(t)
    lays = []
    for inf, t in zip((a, b), tops):
        meta = make_set_case(cw, conn, inf, rng, relaxed, _stratum(len(_audio(inf))), side=None, opts={"top": t})
        lays.append(meta["layout"])
    return {"kind": "box", "expect": "separate",
            "layout": {"stratum": _stratum(max(len(_audio(a)), len(_audio(b)))), "boxes": lays, "parent": style,
                       "parent_name": artist if style == "artist" else "side by side", "relaxed": relaxed},
            "release": {"artist": artist, "gids": [a["gid"], b["gid"]], "titles": [a.get("title"), b.get("title")],
                        "discs": [len(_audio(a)), len(_audio(b))]}}


def make_box_case(cw: CaseWriter, conn, side, sampler, rng, shape):
    """A case of --focus boxes of SHAPE (BOX_SHAPES); None when no release of it is found."""
    meta = None
    if shape == "large":
        info, relaxed = sampler.pick("10-80", "cd", rng.random() >= 0.15, want=lambda inf: 10 <= len(_audio(inf)) <= 50)
        if info:
            meta = make_set_case(cw, conn, info, rng, relaxed, "10-80", side=side, opts={"whole": True})
    elif shape == "partial":
        st = rng.choice(["3-9", "10-80"])
        info, relaxed = sampler.pick(st, "cd", True, want=lambda inf: 4 <= len(_audio(inf)) <= 50)
        if info:
            pos = [m["position"] for m in _audio(info)]
            k = rng.randint(2, len(pos) - 1)
            if rng.random() < 0.5:                        # (a run of discs: the first ones, or from anywhere)
                s0 = 0 if rng.random() < 0.5 else rng.randint(0, len(pos) - k)
                keep = pos[s0:s0 + k]
            else:
                keep = sorted(rng.sample(pos, k))
            meta = make_set_case(cw, conn, info, rng, relaxed, st, side=side, opts={"keep": keep})
            meta["layout"]["kept_discs"] = keep
    elif shape == "discogs_only":
        st = rng.choice(["3-9", "3-9", "10-80"])
        info, relaxed = sampler.pick(st, "cd", True,
                                     want=lambda inf: bool(inf.get("discogs_ids")) and 3 <= len(_audio(inf)) <= 50)
        if info is None:                                  # (no box with a Discogs link: not in the db)
            cw.perturb = [("not_in_db" if x == "discogs_only" else x) for x in cw.perturb]
            info, relaxed = sampler.pick(st, "cd", True, want=lambda inf: 3 <= len(_audio(inf)) <= 50)
        if info:
            meta = make_set_case(cw, conn, info, rng, relaxed, st, side=side, opts={"whole": True})
    elif shape == "original_albums":
        meta = make_original_albums_case(cw, conn, sampler, rng)
    elif shape == "disc_alone":
        meta = make_box_disc_alone_case(cw, conn, sampler, rng)
    elif shape == "two_boxes":
        meta = make_two_boxes_case(cw, conn, side, sampler, rng)
    else:
        raise ValueError(shape)
    if meta:
        meta["kind"] = "box"
        meta["layout"]["box_shape"] = shape
    return meta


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


def mark_random_lengths(cw: CaseWriter) -> None:
    """Each unit of a release (not a foreign one): how many of its files have a made-up length
    (a track neither the index nor - real mode - its recording gives a length: "random_lengths"),
    and "unreachable" when every file of the release's tracks has one - nothing in the files'
    content can name it (decision 20: reported apart, never counted in album%)."""
    for u in cw.units:
        if u["role"] == "foreign":
            continue
        own = [f for f in u["files"] if f not in cw.extra_files]
        k = sum(1 for f in own if f in cw.random_files)
        u["random_lengths"] = k
        u["unreachable"] = bool(own) and k == len(own)


class Gen:
    """Generates case I of a run (INDEX, N, SEED, PERTURB) on its own: the case's release, layout and
    perturbations depend on (seed, i) only - not on the cases before it - so a run can be
    generated case by case, resumed, or split between worker processes, each case written,
    planned and deleted in turn (streaming: tools/run_gen_benchmark.py --stream).

    PERTURB: "none" (no perturbation), "mix" (choose_perturbations: most cases one), or
    perturbation names joined by "," (every case those that apply to it).

    REAL (gen 6): the local MusicBrainz data file (mb_data.sqlite, built from the same dump as
    the index): the files carry the releases' real titles, track artists and dates, and a track
    the index has no length for takes its recording's length (random only when neither is
    known). The releases, layouts and perturbations are those of the same run without it (the
    sampling and every random draw are the same).

    FOCUS (gen 7): "boxes" - every case a box of one of BOX_SHAPES (chosen per case by a stream of
    its own, BOX_WEIGHTS); PERTURB then adds only drift / mp3 / m4a / bad_tags ("mix": one of them
    to 40 % of the cases)."""

    def __init__(self, index_path, n, seed=1, perturb="none", work_dir=None, progress=print, real=None, focus=None):
        self.index_path, self.n, self.seed, self.perturb = str(index_path), n, seed, perturb
        self.focus = focus or None
        if self.focus is not None and self.focus not in FOCI:
            raise SystemExit(f"unknown focus: {self.focus} (known: {', '.join(FOCI)})")
        self.conn = ri.open_index(index_path)
        if self.conn is None:
            raise SystemExit(f"no usable release index at {index_path}")
        self.real = str(Path(real).expanduser()) if real else None
        self.data = ih.open_real(self.real) if self.real else None
        if self.real and self.data is None:
            raise SystemExit(f"no usable MusicBrainz data file at {self.real}")
        side_path = ih.build_sidecar(index_path, work_dir or Path(tempfile.gettempdir()) / "tm-genbench-cache",
                                     progress=progress)
        self.side = sqlite3.connect(f"file:{side_path}?mode=ro", uri=True)
        t0 = time.time()
        self.sampler = Sampler(self.conn, random.Random(seed * 7919 + 1))
        if progress:
            progress(f"sampler: {', '.join(f'{k}: {len(v)}' for k, v in self.sampler.buckets.items())} releases "
                     f"({time.time() - t0:.0f}s)")
        self.kinds = plan_mix(n, random.Random(seed))
        self.extra = {}
        if self.focus == "boxes":                         # (gen 7: boxes only, a shape per case)
            self.kinds = [("box", random.Random(f"{seed}:box:{i}").choices(BOX_SHAPES, weights=BOX_WEIGHTS)[0],
                           None, None) for i in range(n)]
            bad = [x for x in str(perturb).split(",") if x not in ("none", "mix", "") and x not in _SECONDARY]
            if bad:
                raise SystemExit(f"--focus boxes: perturbation(s) {', '.join(bad)} not with it "
                                 f"(only {', '.join(_SECONDARY)}, or mix)")
        elif perturb == "mix":
            for i in range(n):
                xr = random.Random(f"{seed}:extra:{i}")
                if xr.random() < EXTRA_SHARE:
                    k = xr.choice(EXTRA_KINDS)
                    if k in NEW_PERTURBATIONS:
                        self.kinds[i], self.extra[i] = ("set", "1", "cd", True), [k]
                    else:
                        self.kinds[i] = (k, None, None, None)
            base = plan_mix(n, random.Random(seed))
            for i in range(n):                            # (NEG_KINDS: a stream of their own)
                if i in self.extra or self.kinds[i] != base[i]:
                    continue                              # (the EXTRA stream's case: kept as it was)
                nr = random.Random(f"{seed}:neg:{i}")
                x = nr.random()
                if x < NEG_SHARE:
                    k = nr.choices(NEG_KINDS, weights=NEG_WEIGHTS)[0]
                    self.kinds[i], self.extra[i] = (k, None, None, None), [k]
                elif x >= 1 - SOUNDBOARD_SHARE:           # (gen 7: the draw's top, never a NEG_KINDS one)
                    self.kinds[i], self.extra[i] = (SOUNDBOARD, None, None, None), [SOUNDBOARD]
        else:                                             # (named NEG_KINDS: every case one of them)
            neg = [x for x in str(perturb).split(",") if x in NEG_KINDS + (SOUNDBOARD,)]
            for i in range(n if neg else 0):
                k = neg[i % len(neg)]
                self.kinds[i], self.extra[i] = (k, None, None, None), [k]
        known = PERTURBATIONS + NEW_PERTURBATIONS + NEG_KINDS + (SOUNDBOARD,)
        bad = [x for x in str(perturb).split(",") if x not in ("none", "mix", "") and x not in known]
        if bad:
            raise SystemExit(f"unknown perturbation(s): {', '.join(bad)} (known: {', '.join(known)})")

    def close(self):
        self.side.close()
        self.conn.close()
        if self.data is not None:
            self.data.close()

    def perturbations(self, i) -> list[str]:
        kind = self.kinds[i][0]
        if kind == "box":                                 # (gen 7, --focus boxes)
            out = ["discogs_only"] if self.kinds[i][1] == "discogs_only" else []
            if self.perturb == "mix":
                r = random.Random(f"{self.seed}:boxperturb:{i}")
                if r.random() < 0.4:
                    out.append(r.choice(_SECONDARY))
            elif self.perturb not in ("none", "", None):
                for x in self.perturb.split(","):
                    if x in _SECONDARY and x not in out and not ({x, *out} >= {"mp3", "m4a"}):
                        out.append(x)
            return out
        if self.perturb in ("none", "", None):
            return []
        if kind in NEG_KINDS or kind == SOUNDBOARD:
            return list(self.extra[i])
        if self.perturb == "mix":
            if i in self.extra:
                return list(self.extra[i])
            return choose_perturbations(random.Random(f"{self.seed}:perturb:{i}"), kind)
        want = [x for x in self.perturb.split(",") if x]
        return want if kind == "set" else [x for x in want if x in _NEG_PERTS]

    def case(self, i, out_dir: Path) -> dict | None:
        """Write case I (0-based) into OUT_DIR / its id; its case.json (None: no release found)."""
        kind, st, fmt, known = self.kinds[i]
        cid = f"c{i + 1:05d}" if self.n > 9999 else f"c{i + 1:04d}"
        crng = random.Random(f"{self.seed}:{cid}")
        self.sampler.rng = random.Random(f"{self.seed}:{cid}:pick")
        pert = self.perturbations(i)
        cdir = Path(out_dir) / cid
        if cdir.exists():
            shutil.rmtree(cdir)
        cw = CaseWriter(cdir, crng, pert)
        cw.data = self.data
        meta = None
        conn = self.conn
        if kind == "set":
            if "vinyl_rip" in pert:
                fmt = "vinyl"
            want = (lambda inf: bool(inf.get("discogs_ids"))) if "discogs_only" in pert else None
            info, relaxed = self.sampler.pick(st, fmt, known, want=want)
            if info is None and want is not None:           # (no release with a Discogs link: not in the db)
                cw.perturb = pert = [("not_in_db" if x == "discogs_only" else x) for x in pert]
                info, relaxed = self.sampler.pick(st, fmt, known)
            if info:
                meta = make_set_case(cw, conn, info, crng, relaxed, st, side=self.side)
        elif kind == "artist_albums":
            meta = make_artist_case(cw, conn, self.side, self.sampler, crng)
        elif kind == "inbox_unrelated":
            meta = make_inbox_case(cw, conn, self.side, self.sampler, crng)
        elif kind == "loose_tracks_two_albums":
            meta = make_loose_case(cw, conn, self.sampler, crng)
        elif kind == "frankenstein":
            meta = make_frankenstein_case(cw, conn, self.sampler, crng)
        elif kind == "same_title_other_artist":
            meta = make_same_title_case(cw, conn, self.side, self.sampler, crng)
        elif kind == "numeric_titles":
            meta = make_numeric_case(cw, conn, self.side, self.sampler, crng)
        elif kind == "other_performance":
            meta = make_other_performance_case(cw, conn, self.side, self.sampler, crng)
        elif kind == SOUNDBOARD:
            meta = make_soundboard_case(cw, conn, self.side, self.sampler, crng)
        elif kind == "box":
            meta = make_box_case(cw, conn, self.side, self.sampler, crng, st)
        else:
            meta = make_compilation_case(cw, conn, self.sampler, crng)
        if meta is None and kind == "box":                # (no box of that shape: a whole box of 3-9 discs)
            if cdir.exists():
                shutil.rmtree(cdir)
            cw = CaseWriter(cdir, crng, [x for x in pert if x != "discogs_only"])
            cw.data = self.data
            info, relaxed = self.sampler.pick("3-9", "cd", True)
            if not info:
                return None
            meta = make_set_case(cw, conn, info, crng, relaxed + [f"no {st} box found"], "3-9", side=self.side,
                                 opts={"whole": True})
            meta["kind"] = "box"
            meta["layout"].update({"box_shape": "fallback", "wanted_shape": st})
        if meta is None:                                  # (none found of that kind: a set instead)
            if cdir.exists():
                shutil.rmtree(cdir)
            cw = CaseWriter(cdir, crng, pert if kind == "set" else [x for x in pert if x in _NEG_PERTS])
            cw.data = self.data
            info, relaxed = self.sampler.pick("2")
            if not info:
                return None
            meta = make_set_case(cw, conn, info, crng, relaxed + [f"no {kind} found"], "2", side=self.side)
        mark_random_lengths(cw)
        case = {"id": cid, "gen_version": GEN_VERSION, "seed": self.seed, "plan_path": LIB_NAME,
                "real": bool(self.real), **({"focus": self.focus} if self.focus else {}), **meta,
                "perturbations": cw.perturb, "perturb_log": cw.log, "audio": cw.audio,
                "hidden_gids": sorted(cw.hidden),
                "units": cw.units, "free_files": cw.free, "n_files": cw.n_files}
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "case.json").write_text(json.dumps(case, indent=1, ensure_ascii=False), encoding="utf-8")
        return case


def generate(index_path, out_dir, n=20, seed=1, work_dir=None, progress=print, perturb="none", real=None,
             focus=None) -> list[dict]:
    """Write N cases into OUT_DIR (emptied first when it holds an earlier run); the case list."""
    out_dir = Path(out_dir)
    if out_dir.exists():
        if not (out_dir / "cases.json").exists() and any(out_dir.iterdir()):
            raise SystemExit(f"{out_dir} is not empty and holds no earlier benchmark: refused")
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    g = Gen(index_path, n, seed=seed, perturb=perturb, work_dir=work_dir or out_dir.parent / "tm-genbench-cache",
            progress=progress, real=real, focus=focus)
    cases = []
    for i in range(n):
        case = g.case(i, out_dir)
        if case is None:
            continue
        cases.append({"id": case["id"], "kind": case["kind"], "expect": case["expect"], "files": case["n_files"],
                      "perturbations": case["perturbations"]})
        if progress:
            progress(f"{case['id']} {case['kind']:17} {case['expect']:17} {case['n_files']:5d} files  "
                     f"{','.join(case['perturbations']) or '-':24} "
                     f"{json.dumps(case.get('layout'), ensure_ascii=False)[:130]}")
    (out_dir / "cases.json").write_text(json.dumps({"index": str(index_path), "seed": seed, "n": n,
                                                    "perturb": perturb, "gen_version": GEN_VERSION, "real": real,
                                                    **({"focus": focus} if focus else {}),
                                                    "cases": cases}, indent=1),
                                        encoding="utf-8")
    g.close()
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
    ap.add_argument("--perturb", default="none",
                    help=f"none, mix, or perturbations joined by ',' "
                         f"({', '.join(PERTURBATIONS + NEW_PERTURBATIONS + NEG_KINDS + (SOUNDBOARD,))})")
    ap.add_argument("--focus", choices=FOCI, help="boxes: every case a box of one of BOX_SHAPES (gen 7)")
    ap.add_argument("--real", action="store_true",
                    help="real titles, artists, dates and recording lengths from the MusicBrainz data file (gen 6)")
    ap.add_argument("--mb-data", default=str(DEFAULT_MB_DATA), help="the data file of --real (default: %(default)s)")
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
    generate(index, out, n=a.n, seed=a.seed, perturb=a.perturb, real=a.mb_data if a.real else None, focus=a.focus)
    print(f"written: {out}")


if __name__ == "__main__":
    main()
