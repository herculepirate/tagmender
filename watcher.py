"""watcher.py - keeps watched folders processed, unattended, without a desktop session.

Folders come from the profiles' sources with "watch": true (the deepest profile wins
where roots overlap). Every interval_seconds the folders are scanned - polling, so it
works the same on local disks, NFS/SMB shares and removable drives, where change
notifications are unreliable; each scan is also the periodic reconciliation.

An album is processed when:
  - nothing in it changed for settle_minutes (copies and downloads have finished);
  - it holds no partial download (.part, .crdownload, .tmp, .!qB, ~ files, TagMender's
    own staging files);
  - its files differ from what TagMender last left there: after a job, the album's
    signature is stored, so TagMender's own writes never queue it again;
  - it is not remembered as Ignored (until its files or the rules change);
  - an unresolved album is looked up again every 10 minutes for its first day, then daily for
    the rest of its first week, then only when you ask (Look Up, `tagmender retry`) - HF-3;
    and once more after each TagMender update, whatever its schedule (HF-8: the new version
    may identify it);
    retry.after_days 0 (Never) leaves it for you at once. A Partial one is retried after
    retry.after_days, at most retry.max_attempts times; a provider outage or throttling is
    retried sooner, with growing pauses; meanwhile it is written album-wide from the other database or
    the best candidate so far, never filed on it (HF-4, OUT-2 amended: ARCHITECTURE_V2 1b);
  - new albums go before retries in every pass, and the retries of one pass stop after a
    watch interval (RETRY_PASS_SECONDS at least), so they never keep a new drop waiting;
  - with a move profile, one that is not unresolved but still here after it was handled -
    done, up to date, or Partial (unless retry.after_days is 0, Never) - is looked at on every
    pass until it is filed.

An interrupted job found at start is recovered first. An `unattended` profile applies an
album when every part of it is planned - a Partial or album-known album too, marked Partial, and an
Unresolved one marked where it is (ARCHITECTURE_V2 1b: no hold for tags; "leave" reads as "mark");
every album of a profile that is not `unattended` is planned and waits: the plans wait in ~/.local/state/tagmender/plans/ for approval
(`tagmender watch --approve`, or Apply on the app's Watched folders page).

WAT-2 (owner decision 2026-12-06, ARCHITECTURE_V2 3.6): with a move profile the watcher moves what
the engine gave tags into the library - one drop's albums each into its own folder (SET-0's
plan-wide check still never splits a set) - and an Unresolved album is marked where it is, never
moved aside. A dropped top-level folder is held until the whole of it has settled (a disc settled
beside another still being copied is not filed alone): it is left for the next pass, unrecorded.
Copy profiles never touch the originals; TAGMENDER_WATCH_MAY_MOVE=1 runs the profile as written.
"""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import time
from itertools import chain
from pathlib import Path

import engine as eng_mod
import exclusions as ex
import levels
import executor
import logsetup
import plan as planmod
import profiles as pf
from version import VERSION

RECHECK_PER_PASS = 10     # filed albums looked up again in one pass (the databases' limits are shared)
PARTIAL = (".part", ".crdownload", ".tmp", ".!qb", ".partial", ".download", ".opdownload")
import re as _re
# rsync's temporary file: ".01 Track.flac.Xy12Ab" next to where 01 Track.flac will be
_RSYNC_TMP = _re.compile(r"^\..+\.[A-Za-z0-9]{1,5}\.[A-Za-z0-9]{6}$")


def _partial(name: str) -> bool:
    n = name.lower()
    return n.endswith(PARTIAL) or n.startswith(("~$", ".~lock.")) or bool(_RSYNC_TMP.match(name))


# A modification time further ahead of the clock than this says nothing of when the entry
# changed (a copy keeping the times a device with a wrong clock or a FAT stick's time zone gave
# it): its status-change time, which the system sets, stands for it then
_FUTURE_SLACK = 60


def _changed_at(st, now=None) -> float:
    """When the entry last changed: its modification time, or, that being in the future, its
    status-change time (else an album holding one such file would wait as "still changing"
    until the clock reached it - hours or years)."""
    now = time.time() if now is None else now
    if st.st_mtime > now + _FUTURE_SLACK:
        return min(st.st_ctime, now)
    return st.st_mtime
PROVIDER_RETRY = [600, 1800, 3600, 4 * 3600, 12 * 3600, 24 * 3600]
# HF-3: an Unresolved album in a watched folder is looked up again every 10 minutes for its
# first day, then daily for the rest of the week, then only when you ask. The clock starts when
# it was first found Unresolved with these files (table unresolved_since); a provider outage
# meanwhile (HF-4: held, retried on PROVIDER_RETRY) does not restart it, new files do.
UNRESOLVED_FAST_EVERY = 10 * 60          # HF-3: every 10 minutes...
UNRESOLVED_FAST_FOR = 24 * 3600          # HF-3: ...for its first day,
UNRESOLVED_SLOW_EVERY = 24 * 3600        # HF-3: then daily...
UNRESOLVED_RETRY_FOR = 7 * 24 * 3600     # HF-3: ...for the rest of the week,
DISC_WAIT_FOR = 24 * 3600                # DSC-12: a set's disc waited for this long, then filed alone
ASK_ONLY = -1.0                          # HF-3: then only when you ask (processed.next_try)
# HF-3: new albums always go before retries; the retries of one pass stop after the watch
# interval (this at least), so a pass full of retries never keeps the next pass's new drops waiting
RETRY_PASS_SECONDS = 10 * 60


def unresolved_next_try(since: float, now: float) -> float:
    """HF-3: when an album Unresolved since SINCE, looked up at NOW, is looked up next;
    ASK_ONLY once its week is over."""
    if now - since < UNRESOLVED_FAST_FOR:
        return now + UNRESOLVED_FAST_EVERY
    nxt = now + UNRESOLVED_SLOW_EVERY
    return nxt if nxt - since < UNRESOLVED_RETRY_FOR else ASK_ONLY


def _since_table(db):
    db.execute("CREATE TABLE IF NOT EXISTS unresolved_since (folder TEXT PRIMARY KEY, signature TEXT, since REAL)")
# outcomes tried again later: a provider outage, an unresolved album, a Partial one (its album
# known, its release not: MusicBrainz or Discogs may later have its barcode or disc ID), and an
# album that failed or was blocked for what may be a passing reason (a share dropping, a locked file)
RETRIED = ("unresolved", "partial", "provider_error", "failed", "conflict", "blocked")
# (a move profile's album still in the watched folder with one of these: looked at on every pass)
LOOPED = ("partial", "done", "unchanged")


def _disc_count(v) -> int:
    try:
        return int(str((v or [""])[0] if isinstance(v, (list, tuple)) else v).strip() or 0)
    except ValueError:
        return 0


def _network_error(exc) -> bool:
    """The failure is a database or the network not answering (an outage, a timeout, a 5xx
    or 429), not a fault in the album or in TagMender."""
    import socket
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code == 429
    if isinstance(exc, (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError)):
        return True
    return any(t.__name__ == "ProviderUnavailable" for t in type(exc).__mro__)


def missing_discs(g, props) -> str:
    """DSC-1: why a set of disc folders side by side ("Album CD1" beside "Album CD2"; one such
    folder alone too) waits: the discs its files' tags count (totaldiscs, "1/2"), else the
    matched release's, against the disc folders there - "disc 2 of 2 is not here yet"; ""
    when none is missing, or for any other album."""
    discs = list(getattr(g, "discs", None) or [])
    if not discs:
        return ""
    have = set()
    for d in discs:
        sd = eng_mod.sibling_disc(d)
        if sd:
            have.add(sd[1])
    total = 0
    for f in g.files:
        m = ex.read_meta(f)
        total = max(total, _disc_count(m.get("totaldiscs")), _disc_count(m.get("disctotal")),
                    _disc_count(str((m.get("discnumber") or [""])[0]).partition("/")[2]))
    from_release = not total
    if not total:                                  # (the files do not say: the matched release)
        for p in props or []:
            if getattr(p, "status", "") != "identified":
                continue
            for t in (getattr(p, "full_targets", None) or p.targets or []):
                total = max(total, _disc_count(t.get("totaldiscs")), _disc_count(t.get("disctotal")))
    gone = [n for n in range(1, total + 1) if n not in have]
    if from_release and have:
        # (the release's count may hold a DVD or Blu-ray no audio folder will ever bring: only a
        # gap below the highest disc here is waited for)
        gone = [n for n in gone if n < max(have)]
    if not gone or not have:
        return ""
    words = ", ".join(map(str, gone))
    return f"disc{'s' if len(gone) > 1 else ''} {words} of {total} {'are' if len(gone) > 1 else 'is'} not here yet"


def _is_partial(entry) -> bool:
    """A plan entry tagged Partial (its album known, its release not; an album-only one, its
    album known and its pressing tied, is tagged Partial too): tried again later, as an
    unresolved album is."""
    ident = entry.get("identification") or {}
    # (TIE-1, 2026-11-20: a pressing a tie-break guessed is written in full, its tier exact, but it is
    # marked Partial and tried again as one)
    return ident.get("tier") in levels.ALBUM_TIERS or bool(ident.get("guessed"))


# which status a set of albums is remembered by: the one most in need of another look first
_NEEDS = ("provider_error", "failed", "conflict", "waiting_destination", "blocked", "unresolved",
          "partial", "planned", "excluded")


def _worst(statuses):
    """The status of a set from its discs' (each disc tagged as its own album): the first
    of _NEEDS any disc has, else the first disc's ("done", "unchanged")."""
    for s in _NEEDS:
        if s in statuses:
            return s
    return statuses[0] if statuses else "unchanged"


def _db():
    ex.STATE_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ex.STATE_DIR / "state.db", timeout=60)
    db.execute("CREATE TABLE IF NOT EXISTS processed (folder TEXT PRIMARY KEY, profile TEXT, signature TEXT,"
               " status TEXT, attempts INTEGER, next_try REAL, ts REAL, detail TEXT)")
    # how each album was identified (match_of), for the Recently list: a table of its own, so
    # the processed rows keep their eight columns (executor's undo record writes them by
    # position); a row counts only while its ts is its processed row's (recent)
    db.execute("CREATE TABLE IF NOT EXISTS processed_match (folder TEXT PRIMARY KEY, ts REAL, match TEXT)")
    _since_table(db)                     # (HF-3: since when each album has been Unresolved)
    return db


def match_of(entry) -> dict | None:
    """What identification said of a plan album, for the Recently list and Needs attention:
    {"tier", "confidence", "provider", "scans", "via", "codes", "reason"}; None when the plan
    does not say (a listed folder, no tier)."""
    ident = (entry or {}).get("identification") or {}
    if not ident.get("tier"):
        return None
    conf = ident.get("confidence")
    try:
        conf = None if conf is None else float(conf)
    except (TypeError, ValueError):
        conf = None
    codes, words = list(ident.get("reason_codes") or []), ""
    if ident.get("reason"):
        try:
            import reasons
            parsed, words = reasons.parse(str(ident["reason"]))
            codes = codes or list(parsed or [])
        except Exception:
            words = str(ident["reason"])
    out = {"tier": ident.get("tier"), "confidence": conf, "provider": ident.get("provider") or "",
           "scans": ident.get("scans") or None, "via": ident.get("via") or ""}
    words = words or "; ".join(str(w) for w in ident.get("why") or [])
    if codes or words:                                 # (why it is not filed: Needs attention, HF-8)
        out.update(codes=codes, reason=words)
    return out


def version_since(db) -> float:
    """When the TagMender version running now first ran here (table recheck_since)."""
    db.execute("CREATE TABLE IF NOT EXISTS recheck_since (version TEXT PRIMARY KEY, since REAL)")
    db.execute("INSERT OR IGNORE INTO recheck_since VALUES (?,?)", (VERSION, time.time()))
    db.commit()
    return float(db.execute("SELECT since FROM recheck_since WHERE version=?", (VERSION,)).fetchone()[0])


def unresolved_records(path=None) -> list[dict]:
    """The albums the watcher left Unresolved (HF-8: also with Unresolved set to "leave", when
    nothing is written to their files), under PATH or anywhere: [{"folder", "codes", "reason",
    "files", "mark", "profile", "since"}], those whose folder is still there."""
    try:
        db = _db()
        rows = db.execute("SELECT p.folder, p.profile, p.ts, p.detail, m.match FROM processed p"
                          " LEFT JOIN processed_match m ON m.folder = p.folder AND m.ts = p.ts"
                          " WHERE p.status = 'unresolved' ORDER BY p.ts DESC").fetchall()
        db.close()
    except sqlite3.Error:
        return []
    root = os.path.normpath(str(path)) if path else None
    out, seen = [], set()
    for key, prof, ts, detail, raw in rows:
        folder = str(planmod.db_path(key))
        if "#" in folder and len(folder.rsplit("#", 1)[1]) == 12:     # one album of a mixed folder
            folder = folder.rsplit("#", 1)[0]
        here = os.path.normpath(folder)
        if here in seen or not os.path.isdir(here):
            continue
        if root and here != root and not here.startswith(root.rstrip(os.sep) + os.sep):
            continue
        seen.add(here)
        try:
            match = json.loads(raw) if raw else {}
        except ValueError:
            match = {}
        match = match if isinstance(match, dict) else {}
        reason = match.get("reason") or ""
        if not reason and match.get("confidence") is not None:
            reason = f"best match scored {match['confidence']:g}" + \
                (f" ({match['provider']})" if match.get("provider") else "")
        out.append({"folder": here, "codes": list(match.get("codes") or []),
                    "reason": reason or (detail or ""), "files": 0, "mark": "Unresolved",
                    "profile": prof or "", "since": ts or 0, "watcher": True})
    return out


def _files_key(folder, files) -> str:
    import hashlib
    h = hashlib.sha1("\n".join(sorted(map(str, files))).encode("utf-8", "surrogateescape")).hexdigest()[:12]
    return planmod.db_text(f"{folder}#{h}")


def album_key(folder: Path, files) -> str:
    """Watcher.key for an album known by its folder and files (as undo knows it): the folder,
    or the folder and its files when the folder holds other music too."""
    mine = {str(f) for f in files}
    from engine import is_disc_dir
    others = []
    try:                                  # (the folder's own music: in it and in its disc folders)
        for p in Path(folder).iterdir():
            kids = [p] if p.is_file() else ([x for x in p.rglob("*") if x.is_file()] if is_disc_dir(p) else [])
            others += [x for x in kids if x.suffix.lower() in ex.AUDIO_EXT and not x.name.startswith(".")
                       and str(x) not in mine]
    except OSError:
        others = []
    return _files_key(folder, files) if others else planmod.db_text(folder)


def shape(folder: Path, files=None, **how) -> str:
    """Which audio files there are, their sizes and their tags (not their times): what undo
    leaves is compared with this - a track added, removed or retagged changes it (tags
    rewritten inside their padding keep the size), a touched time not."""
    import hashlib
    import json
    import tagio
    h = hashlib.sha1()
    paths = sorted(Path(x) for x in files) if files is not None else sorted(Path(folder).rglob("*"))
    for p in paths:
        if p.suffix.lower() in ex.AUDIO_EXT and executor.STAGE_TAG not in p.name:
            try:
                tags = tagio.read(p, **how)
            except Exception:
                tags = {}
            try:
                h.update(f"{p}|{p.stat().st_size}|".encode("utf-8", "surrogateescape"))
            except OSError:
                continue
            h.update(json.dumps(sorted((k, [str(x) for x in v] if isinstance(v, list) else str(v))
                                       for k, v in tags.items()), ensure_ascii=True).encode() + b"\n")
    return "shape:" + h.hexdigest()[:16]


def shape_in(folder: Path, files, signature) -> bool:
    """The folder's shape is one recorded (as this version reads tags, or as earlier versions
    did: an M4A's track 0, a user tag spelled like a field merged into it)."""
    sigs = set((signature or "").split("|"))
    return any(shape(folder, files, **how) in sigs for how in
               ({"mp4_zero": z, "split_custom": sc} if (sc, z) != (True, True) else {}
                for sc in (True, "deferred", False) for z in (True, False)))


def _listed(folder, deep):
    """The entries below FOLDER as Path.rglob("*") (deep) or Path.iterdir() gives them, in that
    order, as os.DirEntry: one directory read each, no stat of its own. Like rglob, a folder is
    looked into only when it is a folder itself (a symlink to one is listed, not followed), and
    one that cannot be read is passed over."""
    def entries(d):
        try:
            with os.scandir(d) as it:
                return list(it)
        except OSError:
            return None

    def subdirs(listed):
        out = []
        for e in listed:
            try:
                if e.is_dir(follow_symlinks=False):
                    out.append(e.path)
            except OSError:
                pass
        return out
    top = entries(folder)
    if top is None:
        if not deep:
            raise OSError(f"cannot read {folder}")
        return
    yield from top
    if not deep:
        return
    # (rglob's order: each folder listed as its parent's walk reaches it - its parent's
    # subfolders one after the other - and the walk itself depth first)
    under = {}                                    # folder: its subfolders, from its own listing
    under[str(folder)] = subdirs(top)
    stack = [str(folder)]
    while stack:
        d = stack.pop()
        kids = under.pop(d, None)
        if kids is None:                           # (a folder that could not be read)
            continue
        for k in kids:
            listed = entries(k)
            if listed is None:
                continue
            under[k] = subdirs(listed)
            yield from listed
        stack += reversed(kids)


def snapshot(folder: Path, files=None, deep=True):
    """(signature, newest mtime, has a partial file) of a folder, or only of `files` (an album
    is judged by its own files: loose tracks at a watched root not by everything below the
    root, one album of a mixed folder not by the other). A download in progress is looked
    for in the folder - below it too when deep (an album folder; not a watched root).
    Each entry is stat-ed once; the files' own stats make the signature."""
    entries, newest, partial = [], 0.0, False
    stats = {}                            # path: os.stat_result (links followed) of a regular file
    if files is not None:                # (anything new in the folder is "still changing" too)
        if deep:                          # (an album folder; a watched root's time is everyone's)
            try:
                newest = _changed_at(os.stat(folder))
            except OSError:
                pass
        try:
            for e in _listed(folder, deep):
                n = e.name.lower()
                if executor.STAGE_TAG in n:
                    continue
                if _partial(e.name):
                    partial = True
                    break
                try:
                    # a file, or a folder: a copy that keeps the files' own times (cp -a,
                    # rsync -a, file managers) still changes the folder's time as files arrive
                    if deep:
                        st = e.stat()
                        if stat.S_ISREG(st.st_mode):
                            stats[e.path] = st
                        elif not stat.S_ISDIR(st.st_mode):
                            continue
                        newest = max(newest, _changed_at(st))
                    elif Path(e.name).suffix.lower() in ex.AUDIO_EXT:
                        # (loose tracks at a watched root: one still being copied - its tags not
                        # readable yet, grouped on its own - holds the others back too)
                        st = e.stat()
                        if stat.S_ISREG(st.st_mode):
                            stats[e.path] = st
                            newest = max(newest, _changed_at(st))
                except OSError:
                    pass
        except OSError:
            pass
    for p in sorted(Path(x) for x in files) if files is not None else sorted(Path(folder).rglob("*")):
        st = stats.get(str(p))
        if st is None:
            try:
                st = p.stat()
            except OSError as exc:
                if exc.errno not in _GONE:            # (as Path.is_file: anything else is raised)
                    raise
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
        name = p.name.lower()
        if executor.STAGE_TAG in name:                     # TagMender's own staging files
            continue
        if _partial(p.name):
            partial = True
            continue
        stats[str(p)] = st
        entries.append(p)
        newest = max(newest, _changed_at(st))
    return ex.signature(entries, stats), newest, partial


# (errors Path.is_file takes for "not a file")
_GONE = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)


class Watcher:
    def __init__(self, profiles=None, once=False, log=None, only=None):
        self.fixed = profiles is not None        # else the profiles are read again on every pass
        self.log = log or logsetup.setup("watch")
        self.profiles = profiles if profiles is not None else self._watched_profiles(self.log)
        self.once = once
        self.stop = False
        # only: the watched folders to look in (Check Selected); None: all of them
        self.only = None if only is None else {os.path.realpath(os.path.expanduser(str(x))) for x in only}

    @staticmethod
    def _watched_profiles(log=None):
        out = []
        for n in pf.names():
            try:
                p = pf.load(n)
            except pf.ProfileError as exc:
                if log is not None:             # (its folders are not watched until it is fixed)
                    log.warning("watch: profile %s skipped: %s", n, exc)
                continue
            if any(s.get("watch") for s in p["sources"]):
                out.append(p)
        return out

    def roots(self):
        """(root, profile), deepest first, so overlapping roots go to the most specific profile."""
        pairs = [(Path(s["path"]).expanduser(), p) for p in self.profiles for s in p["sources"] if s.get("watch")]
        if getattr(self, "only", None) is not None:
            pairs = [(r, p) for r, p in pairs if os.path.realpath(str(r)) in self.only]
        return sorted(pairs, key=lambda rp: -len(str(rp[0])))

    @staticmethod
    def shallow(root, prof) -> bool:
        """The watched folder is set to look only at albums directly in it (no subfolders)."""
        mine = [x for x in prof["sources"] if x.get("watch") and Path(x["path"]).expanduser() == root]
        return bool(mine) and all(x.get("recursive", True) is False for x in mine)

    @staticmethod
    def key(g) -> str:
        """What the watcher remembers an album by: its folder, and in a folder holding
        several albums, which files are this album's."""
        if not g.others:
            return planmod.db_text(g.folder)
        return _files_key(g.folder, g.files)

    @staticmethod
    def discs_settled(g, prof) -> bool:
        """DSC-1: the other disc folders of a set side by side hold no download in progress and
        have not changed within the settle time (the first disc's folder is due()'s)."""
        for d in list(getattr(g, "discs", None) or [])[1:]:
            try:
                _sig, newest, partial = snapshot(Path(d), [f for f in g.files if Path(f).parent == Path(d)], True)
            except OSError:
                return False
            if partial or time.time() - newest < prof["watch"]["settle_minutes"] * 60:
                return False
        return True

    def siblings_settled(self, g, prof, db, top) -> tuple:
        """DSC-10: (whether album g is looked at now, whether alone). Its sibling folders (Group.
        siblings), any of which a release may file with it as one album: one still being copied
        in (a download in progress, files changing within the settle time) - the whole set waits;
        one not due (done or planned already, undone by you, Unresolved and not yet due again) -
        g is identified as itself only, as before DSC-10 (never filing a folder you undid, or
        identifying its siblings again at each retry); all due - as one set."""
        alone = False
        for m in getattr(g, "siblings", None) or ():
            if m is g:
                continue
            deep = Path(os.path.realpath(m.folder)) != top
            try:
                _sig, newest, partial = snapshot(Path(m.folder), m.files, deep)
            except OSError:
                return False, False
            if partial or time.time() - newest < prof["watch"]["settle_minutes"] * 60:
                return False, False
            go, _why = self.due(m.folder, prof, db, self.key(m), m.files, m.files, deep)
            alone = alone or not go
        return True, alone

    @staticmethod
    def destination_ready(prof) -> bool:
        """The folders a copy or move profile files albums into are there (mounted)."""
        roots = []
        if prof["operation"] in ("copy", "move"):
            roots += pf.filing_roots(getattr(prof, "data", prof))     # (a source folder's own library too)
        if (prof.get("unresolved") or {}).get("action") == "move":
            roots.append(prof["unresolved"].get("move_to"))
        guard = prof.mount_guard() if hasattr(prof, "mount_guard") else "auto"
        return all(r and Path(r).expanduser().is_dir() and planmod.mounted(Path(r).expanduser(), guard) for r in roots)

    def due(self, folder: Path, prof, db, key=None, files=None, members=None, deep=True) -> tuple[bool, str]:
        key = key or planmod.db_text(folder)
        sig, newest, partial = snapshot(folder, files, deep)
        if partial:
            return False, "partial download inside"
        if time.time() - newest < prof["watch"]["settle_minutes"] * 60:
            return False, "still changing"
        row = db.execute("SELECT signature, status, attempts, next_try, ts, profile FROM processed WHERE folder=?",
                         (key,)).fetchone()
        rules = ex.load_rules(prof.name)
        st = ex.State()
        # (only an ignored folder is signed: a watched root's loose track never walks the whole root)
        if st.ignored_item(folder) and \
                st.still_ignored(folder, ex.signature(ex.audio_files(folder)), ex.rules_hash(rules)):
            return False, "ignored (unchanged)"
        if not row or row[1] != "undone":
            # (an album undone while it was the folder's only music is remembered by the folder,
            # one undone beside other music by the folder and its files: music dropped beside it
            # since, or taken away, changes which - the undo, if it is newer than this key's own
            # record, still holds)
            alts = {planmod.db_text(folder)} | ({_files_key(folder, files)} if files else set())
            for alt in sorted(alts - {key}):
                other = db.execute("SELECT signature, status, ts FROM processed WHERE folder=?", (alt,)).fetchone()
                if other and other[1] == "undone" and (not row or (other[2] or 0) >= (row[4] or 0)) and \
                        shape_in(folder, files, other[0]):
                    return False, "undone"
        if not row:
            return True, "new"
        signature, status, attempts, next_try, ts, was = row
        if was and was != prof.name and status not in ("excluded", "undone"):
            # the folder is watched by another profile now: what it does with the album may differ
            # (one profile tagged it where it was; the new one files it in its library) - an album
            # undone by hand stays undone whichever profile ran the job
            return True, "profile changed"
        if status == "undone":                       # a job undone by hand is not done again by itself
            return (True, "changed since the undo") if not shape_in(folder, files, signature) \
                else (False, "undone")
        if signature != sig:
            return True, "changed"
        if status == "excluded":                     # looked at again when the rules or an override change
            detail = db.execute("SELECT detail FROM processed WHERE folder=?", (key,)).fetchone()[0]
            if detail != ex.rules_hash(rules):
                return True, "rules changed"
            ovr = ex.State().overrides()
            if any(ex._overridden(x, ovr) for x in [folder, *(members or files or [])]):
                return True, "process anyway"          # the folder, or one of its loose tracks
            return False, "excluded (unchanged)"
        if status == "waiting_destination":          # planned while the stick/share was out
            return (True, "destination back") if self.destination_ready(prof) else (False, status)
        if prof["operation"] == "move" and status in LOOPED and (status != "partial" or prof["retry"]["after_days"]):
            return True, "retry"                     # (found but not filed: every pass until it is)
        if status == "unresolved":                   # HF-3 (its own schedule: no max_attempts)
            if prof["retry"]["after_days"] and (ts or 0) < version_since(db):
                return True, "retry"                 # HF-8: once after each update, whatever its schedule
            _since_table(db)
            hf3 = db.execute("SELECT 1 FROM unresolved_since WHERE folder=?", (key,)).fetchone()
            if not prof["retry"]["after_days"] or (next_try or 0) < 0 or \
                    (not hf3 and (attempts or 0) >= prof["retry"]["max_attempts"]):
                return False, status                 # (Never; its week is over; an old record's tries used up)
            return (True, "retry") if time.time() >= (next_try or 0) else (False, status)
        if status == "provider_error":               # HF-4: held for an outage, retried until it answers
            return (True, "retry") if time.time() >= (next_try or 0) else (False, status)
        if status in RETRIED and (attempts or 0) < prof["retry"]["max_attempts"] \
                and time.time() >= (next_try or 0):
            return True, "retry"
        return False, status

    def record(self, db, folder, prof, status, attempts, detail="", key=None, files=None, deep=True, match=None):
        sig, _n, _p = snapshot(folder, files, deep) if Path(folder).exists() else ("gone", 0, False)
        key, now = key or planmod.db_text(folder), time.time()
        if status in ("provider_error", "failed", "conflict", "blocked"):
            nxt = now + PROVIDER_RETRY[min(attempts, len(PROVIDER_RETRY) - 1)]
        elif status == "unresolved" and not deep:
            # (loose tracks right in a watched folder: looking at them again reads the whole
            # folder, the library inside it too - they keep the slow schedule, not HF-3's)
            nxt = now + prof["retry"]["after_days"] * 86400 if prof["retry"]["after_days"] else ASK_ONLY
        elif status == "unresolved":
            since = self._unresolved_since(db, key, sig, now)
            nxt = unresolved_next_try(since, now) if prof["retry"]["after_days"] else ASK_ONLY   # HF-3
        elif status == "partial":
            nxt = now + prof["retry"]["after_days"] * 86400
        else:
            nxt = 0
        if status not in ("unresolved", "provider_error"):     # (HF-3's clock: only while it is Unresolved)
            _since_table(db)
            db.execute("DELETE FROM unresolved_since WHERE folder=?", (key,))
        db.execute("INSERT OR REPLACE INTO processed VALUES (?,?,?,?,?,?,?,?)",
                   (key, prof.name, sig, status, attempts, nxt, now, planmod.db_text(detail)))
        try:
            if match:
                db.execute("INSERT OR REPLACE INTO processed_match VALUES (?,?,?)",
                           (key, now, json.dumps(match, ensure_ascii=False)))
            else:
                db.execute("DELETE FROM processed_match WHERE folder=?", (key,))
        except sqlite3.Error:                # (a database without the table: the record stands)
            pass
        db.commit()

    @staticmethod
    def _supersede_box_parts(db, box):
        """DSC-5: a box set whose discs are all here is looked at as one album: what was recorded
        of its folders while it was being copied in (each "discs 2, 3 of 3 are not here yet",
        Unresolved) is no album any more - forgotten, so it is never retried, listed or planned
        on its own (a disc of the box tagged alone)."""
        pre = planmod.db_text(box).rstrip(os.sep) + os.sep
        try:
            _since_table(db)
            for table in ("processed", "processed_match", "unresolved_since"):
                if table == "processed":
                    db.execute("DELETE FROM processed WHERE status = 'unresolved' AND substr(folder, 1, ?) = ?",
                               (len(pre), pre))
                else:
                    db.execute(f"DELETE FROM {table} WHERE substr(folder, 1, ?) = ? AND folder NOT IN "
                               "(SELECT folder FROM processed)", (len(pre), pre))
            db.commit()
        except sqlite3.Error:
            pass

    @staticmethod
    def _unresolved_since(db, key, sig, now) -> float:
        """HF-3: since when the album (these files) has been Unresolved - recorded the first time.
        A record kept from before HF-3 (Unresolved, no clock) counts from its last look."""
        _since_table(db)
        row = db.execute("SELECT signature, since FROM unresolved_since WHERE folder=?", (key,)).fetchone()
        if row and row[0] == sig:
            return row[1]
        since = now
        if not row:
            old = db.execute("SELECT signature, status, ts FROM processed WHERE folder=?", (key,)).fetchone()
            if old and old[0] == sig and old[1] == "unresolved" and old[2]:
                since = min(old[2], now)
        db.execute("INSERT OR REPLACE INTO unresolved_since VALUES (?,?,?)", (key, sig, since))
        return since

    def _waited_long(self, db, g, key, files, deep) -> bool:
        """DSC-12: the album has waited for a disc of its set (DSC-1) for DISC_WAIT_FOR at least,
        its files unchanged - counted from the first look that found it waiting (its own clock,
        never an earlier Unresolved record of the folder's)."""
        try:
            sig = snapshot(g.folder, files, deep)[0]
            now = time.time()
            db.execute("CREATE TABLE IF NOT EXISTS disc_wait (folder TEXT PRIMARY KEY, signature TEXT, since REAL)")
            row = db.execute("SELECT signature, since FROM disc_wait WHERE folder=?", (key,)).fetchone()
            if not row or row[0] != sig:
                db.execute("INSERT OR REPLACE INTO disc_wait VALUES (?,?,?)", (key, sig, now))
                db.commit()
                return False
            return now - row[1] >= DISC_WAIT_FOR
        except (OSError, sqlite3.Error):
            return False

    def _status_of(self, a, prop, outcome, prof):
        """What the watcher remembers of one album of a plan: excluded, provider_error (an
        outage left it unresolved: tried again soon), blocked (waiting_destination while the
        library is not there), unresolved, partial, or what applying or planning it did."""
        errs = prop.provider_errors or {}
        # (the web only adds evidence: an album only the web did not answer for keeps the
        # unresolved schedule - a blocked web source would use up every quick retry in a day)
        # - unless the profile asks no database: then the web is all it has, and nobody answered)
        try:
            web_only = not any(prof.provider_on(n) for n in ("musicbrainz", "discogs"))
        except Exception:
            web_only = False
        # (OUT-1: an album written with its album's tags only while a database did not answer is
        # looked up again as soon as an outage's album is - its pressing may be proven then)
        retryable = (prop.status == "unresolved" or planmod.tier_of(prop) != "exact") and any(
            v in ("outage", "rate_limited", "invalid_response") for k, v in errs.items() if k != "web" or web_only)
        status = ("excluded" if a["status"] == "excluded" or outcome == "excluded" else
                  "provider_error" if retryable else
                  "blocked" if a["status"] == "blocked" or outcome == "blocked" else
                  # (WEB-1: a held album was not written: it keeps the Unresolved schedule)
                  "unresolved" if prop.status == "unresolved" or planmod.held(a) else
                  "partial" if _is_partial(a) and outcome not in ("failed", "conflict") else outcome)
        if status == "blocked" and not self.destination_ready(prof):
            status = "waiting_destination"      # tried again once it is back
        return status

    def filed(self, db, entry, prof, status):
        """Remember an album where a job filed it, as TagMender left it: a library inside the
        watched folder (or a watched library the album was moved within) does not take what
        was just filed for a new drop and identify it again."""
        if status not in ("done", "unchanged"):
            return
        dst = [Path(fe["dst"]) for fe in entry.get("files") or []
               if Path(fe["dst"]).suffix.lower() in ex.AUDIO_EXT]
        if not dst or {str(p) for p in dst} == {fe["src"] for fe in entry["files"]}:
            return                                     # tagged where it was: its own record covers it
        try:
            folder = Path(os.path.commonpath([str(p.parent) for p in dst]))
        except ValueError:
            return
        from engine import is_disc_dir
        if is_disc_dir(folder):
            folder = folder.parent
        if not all(p.exists() for p in dst):
            return
        self.record(db, folder, prof, status, 1, entry.get("label", ""), key=album_key(folder, dst), files=dst,
                    match=match_of(entry))

    def tick(self):
        """One pass over every watched root. Returns {folder: what happened}. One pass at a
        time across processes: the app watching while the background service runs too only
        lets one of them look (the other's pass is skipped, not queued)."""
        with pass_lock(blocking=False) as held:
            if not held:
                self.skipped = "another TagMender process is checking the watched folders"
                self.log.info("watch: %s; this pass is skipped", self.skipped)
                return {}
            self.skipped = ""
            return self._tick()

    @staticmethod
    def is_library(root: Path, prof) -> bool:
        """The watched folder is the profile's library, or inside it (a move or copy profile)."""
        if prof["operation"] not in ("copy", "move"):
            return False
        r = Path(os.path.realpath(os.path.expanduser(str(root))))
        for d in pf.filing_roots(getattr(prof, "data", prof)):
            if d:
                d = Path(os.path.realpath(os.path.expanduser(d)))
                if r == d or d in r.parents:
                    return True
        return False

    @staticmethod
    def library_inside(root: Path, prof) -> list:
        """The profile's library (and unresolved folder) where it lies inside the watched folder:
        what is already there - filed by TagMender or not - is never taken for a new drop."""
        out = []
        for d in (pf.filing_roots(getattr(prof, "data", prof)) if prof["operation"] in ("copy", "move") else []) + \
                ([prof["unresolved"].get("move_to")] if (prof.get("unresolved") or {}).get("action") == "move"
                 else []):
            if not d:
                continue
            d = Path(os.path.realpath(os.path.expanduser(d)))
            r = Path(os.path.realpath(root))
            if d != r and r in d.parents:
                out.append(d)
        return out

    def _tick(self):
        done = {}
        db = _db()
        busy = executor.busy_jobs()
        if busy:                                          # another process is changing files now
            self.log.info("job %s is running in another process; this pass waits", busy[0])
            db.close()
            return done
        for job in executor.pending_jobs():
            try:
                executor.recover(job)
                self.log.warning("recovered interrupted job %s", job)
            except executor.StepError as exc:            # started meanwhile in another process
                self.log.info("job %s: %s", job, exc)
                db.close()
                return done
        # the files' metadata, kept from pass to pass (ex.meta_memo): an unchanged file is not
        # opened again to find the albums; what a pass did not ask for is dropped
        if getattr(self, "_meta", None) is None:
            self._meta = {}
        with ex.meta_memo(self._meta, True):
            self._pass(db, done)
        db.close()
        return done

    def recheck_groups(self, e, prof, db, limit=RECHECK_PER_PASS) -> list:
        """A few albums this profile filed before the version running now, not touched since,
        to be looked up again (watch.recheck_after_update): the album's folder or a job undone,
        moved or edited after filing is left alone. Each is looked at once per version."""
        if not prof["watch"].get("recheck_after_update") or prof["operation"] == "copy" or prof.name in self._rechecked:
            return []                              # (a copy would leave the album filed twice)
        self._rechecked.add(prof.name)
        since = version_since(db)
        if not self.destination_ready(prof):       # (the library's share is out: looked at when it is back)
            return []
        rows = db.execute("SELECT folder, signature FROM processed WHERE profile=? AND status IN ('done','unchanged') "
                          "AND signature<>'gone' AND ts<? ORDER BY ts LIMIT ?", (prof.name, since, limit)).fetchall()
        out, state = [], ex.State()
        for folder, signature in rows:
            path = Path(planmod.db_path(folder))
            found = [g for g in e.albums_in(path) if self.key(g) == folder] if path.is_dir() else []
            snap = snapshot(found[0].folder, found[0].files, True) if found else None
            if snap and snap[0] == signature and not snap[2] and not state.ignored_item(found[0].folder):
                out.append(found[0])
            else:                                  # gone, changed by you since it was filed, or Ignored: yours
                self.seen_again(db, folder)
        return out

    @staticmethod
    def seen_again(db, key):
        db.execute("UPDATE processed SET ts=? WHERE folder=?", (time.time(), key))
        db.commit()

    def _pass(self, db, done):
        seen = set()
        self.stop_pass = False
        self._rechecked = set()
        self._drop_walks = {}            # (WAT-2: each dropped unit walked once a pass: drop_unit)
        self._own_moves = set()          # (WAT-2: the drops an album was filed from, this pass only)
        version_since(db)                # (HF-8: from before any album this version looks at)
        later = []                       # HF-3: retries (and re-checks), after every new album of the pass
        for root, prof in self.roots():
            orig, prof = prof, watch_profile(prof, self.log)   # WAT-2: an Unresolved album is marked, not moved
            if self.stop or self.stop_pass:
                break
            if not root.is_dir():
                self.log.warning("watched folder %s is not available (unmounted?)", root)
                continue
            if self.is_library(root, orig):
                # (the profile's own library, or inside it: what is there is filed already - looked at,
                # every album in it would be filed again; and a pass would never reach the other folders)
                self.log.warning("watched folder %s is profile %s's library (or inside it); not looked at. "
                                 "Watch the folder new music is dropped into.", root, prof.name)
                self.libraries = sorted(set(getattr(self, "libraries", [])) | {str(root)})
                continue
            e = eng_mod.Engine(prof, log=self.log)
            libs = self.library_inside(root, orig)
            # (by watched folder: the retries of every folder run after the pass's new albums)
            self.__dict__.setdefault("_libs", {})[str(root)] = libs
            flat = self.shallow(root, prof)
            top = Path(os.path.realpath(root))
            again = self.recheck_groups(e, prof, db)     # (after those dropped in: below)
            for g in chain(e.albums_in(root, skip=libs) if libs else e.albums_in(root), again):
                if self.stop:
                    break
                recheck = any(g is x for x in again)
                real = Path(os.path.realpath(g.folder))
                if not recheck and flat and real != top and real.parent != top:
                    continue                               # (Include subfolders is off: only albums directly in it)
                if not recheck and any(real == lb or lb in real.parents for lb in libs):
                    continue                               # already in the library
                key = (str(g.folder), tuple(sorted(map(str, g.files))))
                if key in seen and not recheck:
                    continue
                seen.add(key)
                k = self.key(g)
                deep = real != top
                scope = g.files                            # the album's own files (see snapshot)
                try:
                    go, why = (True, "recheck") if recheck else self.due(g.folder, prof, db, k, scope, g.files, deep)
                    if go and not recheck:
                        go = self.discs_settled(g, prof)         # DSC-1: the set's other disc folders too
                    alone = False
                    if go and not recheck:
                        go, alone = self.siblings_settled(g, prof, db, top)     # DSC-10
                except Exception:                              # one album never stops the watcher
                    self.log.exception("watch: %s could not be looked at", g.folder)
                    continue
                if not go:
                    continue
                if not recheck and self.drop_unsettled(root, prof, g, libs):
                    continue                               # WAT-2: the whole drop not settled: next pass
                if why in ("retry", "recheck"):            # HF-3: new albums always go first
                    row = db.execute("SELECT next_try FROM processed WHERE folder=?", (k,)).fetchone()
                    later.append(((recheck, (row and row[0]) or 0, len(later)),
                                  (root, prof, e, g, k, deep, scope, why, recheck, alone)))
                    continue
                if executor.job_running():                 # a plan being applied, an undo: it may be this album
                    self.log.info("watch: a job is changing files; the rest of this pass waits")
                    self.stop_pass = True
                    break
                self._look(db, done, root, prof, e, g, k, deep, scope, why, recheck, alone)
        # HF-3: then the retries, the longest overdue first (re-checks of filed albums last), one
        # at a time (the providers' limits are shared); they stop after a watch interval, and what
        # is left is due at the next pass - after its new albums
        budget = RETRY_PASS_SECONDS
        for _o, args in later:
            try:
                budget = max(budget, float(args[1]["watch"]["interval_seconds"]))
            except (KeyError, TypeError, ValueError):
                pass
        start = time.time()
        for n, (_order, args) in enumerate(sorted(later, key=lambda x: x[0])):
            if self.stop or self.stop_pass:
                break
            if n and time.time() - start >= budget:
                self.log.info("watch: %d retries left for the next pass (new albums go first)", len(later) - n)
                break
            if executor.job_running():
                self.log.info("watch: a job is changing files; the rest of this pass waits")
                self.stop_pass = True
                break
            self._look(db, done, *args)

    def _look(self, db, done, root, prof, e, g, k, deep, scope, why, recheck, alone=False):
        """Identify one album that is due and plan, file or remember it. alone: DSC-10 - an album
        of sibling folders identified as itself only (siblings_settled)."""
        prev = db.execute("SELECT attempts, status FROM processed WHERE folder=?", (k,)).fetchone()
        attempts = (prev[0] or 0) + 1 if prev and why == "retry" else 1
        try:
            # (a set whose discs are different releases: each disc an album of the plan)
            was = getattr(e, "_set_alone", False)
            e._set_alone = alone
            try:
                props = e.identify_all(g) if hasattr(e, "identify_all") else [e.identify(g)]
            finally:
                e._set_alone = was
            # DSC-10: sibling folders one release holds are one album, found by each of them: the
            # first folder looked at plans it and remembers the others with it (_look_set_members).
            # (The engine of this pass holds the set's Proposals once - Engine._set_member's memo,
            # one per scan - so a later member of this pass finds them marked; a later pass makes
            # new ones, and its members are not due then: remembered with the set.)
            if any(getattr(p, "set_looked", False) for p in props):
                return
            for p in props:
                if getattr(p, "set_members", None):
                    p.set_looked = True
            prop = props[0]
            wait = "" if recheck else missing_discs(g, props)
            if wait and planmod.completes_filed_set(props, prof):
                wait = ""                   # DSC-12: the album you have holds the discs it waits for
            if wait and self._waited_long(db, g, k, scope, deep):
                # DSC-12: a disc still not here a day after its set's other discs came (disc 1 of 2
                # alone, for good) is filed alone, as the release's disc - its album listed with
                # the disc missing, and that disc joining it whenever it comes
                self.log.info("%s: %s after a day of waiting; filed alone (DSC-12)", g.folder, wait)
                wait = ""
            if not wait and not recheck:
                # DSC-10: a folder whose release holds discs not here yet, its siblings all discs of
                # it (a set still being copied in): it waits for them
                wait = next((p.awaits for p in props if getattr(p, "awaits", "")), "")
            if not wait and not recheck:
                # DSC-5: one folder of a box set still being copied in (discs 1 .. k of N there)
                wait = eng_mod.box_still_arriving(
                    g.folder, e._skipper() if hasattr(e, "_skipper") else None,
                    (lambda b, ds: e._box_part_left_out(b, ds, None)) if hasattr(e, "_box_part_left_out") else None)
            if not wait and getattr(g, "box", False):
                self._supersede_box_parts(db, g.folder)
            if wait:
                # DSC-1: a set with a disc folder still missing is not filed: it waits (as an
                # Unresolved album, on its schedule) and is looked at again when the disc arrives
                self.log.info("%s: %s; not filed until it arrives", g.folder, wait)
                self.record(db, g.folder, prof, "unresolved", attempts, wait, key=k, files=scope, deep=deep)
                done[str(g.folder)] = "unresolved"
                return
            if not recheck:
                # SET-0 (ARCHITECTURE_V2 3.5, 3.6): the folders beside it one release of the index
                # holds with it - a box of original albums, a partial set of them - are planned in
                # this one plan, so the plan-wide check files them together, each as its own album,
                # or keeps them all where they are: never one filed apart. Not ready yet: next pass
                more = self._tied_groups(e, prof, db, root, g, props)
                if more is None:
                    self.log.info("%s: a folder one release holds with it is still being copied in; "
                                  "looked at again later (SET-0)", g.folder)
                    return
                for m in more:
                    props = props + list(e.identify_all(m) if hasattr(e, "identify_all") else [e.identify(m)])
            for p in props:
                for step in ("add_artwork", "apply_level"):   # as `tagmender run` does
                    if hasattr(e, step):
                        getattr(e, step)(p)
            n_jobs = getattr(self, "_n", 0) + 1
            self._n = n_jobs
            # (WAT-2: a move profile files every album the engine gave tags, Partial and below the
            # organize score too - the set holds stay; the override runs the profile as written)
            plan = planmod.build(props, prof, e.job + f"-{n_jobs}",
                                 extra_roots=[root, g.folder] if recheck else [root],
                                 file_tagged=drop_guard(prof))
            a = plan["albums"][0]
            for x in plan["albums"]:
                if x.get("joins"):            # DSC-12: the one move you approved beforehand, said so
                    self.log.info("%s: joins the album you have in %s (DSC-12)", x.get("source_dir"), x["joins"])
                for w in x.get("attention") or ():
                    self.log.info("%s: %s (DSC-12)", x.get("source_dir"), w)
            res = None
            # "File albums without asking" applies what it planned - a Partial or album-known album
            # too, marked Partial, and an Unresolved one marked where it is (ARCHITECTURE_V2 1b: every
            # record is tagged without a tick; only filing waits: an Unresolved album its profile
            # would move aside waits for your approval). DSC-12: another copy of an album you have is
            # tagged where it is and listed for your decision afterwards. A conflict or a failure waits.
            sure = all(x["status"] == "ready" or (x["status"] == "unresolved" and not planmod._moves_a_file(x))
                       for x in plan["albums"] if planmod.has_work(x))
            has_work = any(planmod.has_work(x) for x in plan["albums"])    # (none: no job to record)
            # (only a proven release: an album-known result never takes the place of a filed one)
            if recheck and not (sure and has_work and all(
                    (x.get("identification") or {}).get("tier") == "exact"
                    and not (x.get("identification") or {}).get("guessed")       # (TIE-1: a guess is no proof)
                    for x in plan["albums"] if planmod.has_work(x))):
                self.seen_again(db, k)                 # (nothing better known of it: it stays as filed)
                return
            if why == "retry" and has_work and prev and prev[1] == "partial" and \
                    not (prof["unattended"] and sure) and all(_is_partial(x) for x in plan["albums"]):
                return                                 # (still Partial, and it is yours to approve: no new plan)
            if prof["unattended"] and sure and has_work and not recheck and \
                    any(planmod._moves_a_file(x) for x in plan["albums"] if planmod.has_work(x)) and \
                    self.drop_unsettled(root, prof, g, (getattr(self, "_libs", None) or {}).get(str(root)) or (),
                                        fresh=True):
                # WAT-2: the drop changed during the pass (a file arrived): nothing moved, no record -
                # it is looked at again, whole, once it has settled
                return
            if prof["unattended"] and sure and has_work:
                res = executor.Executor(plan, log=self.log).run()
                outcome = res["albums"][0]["status"] if res["albums"] else a["status"]
            elif a["status"] == "blocked":                # nothing to apply: planned again later
                outcome = "blocked"
            elif not any(planmod.has_work(x) for x in plan["albums"]):   # nothing to change
                outcome = a["status"]
            else:
                plan["watch"] = {"key": k, "folder": planmod.db_text(g.folder),
                                 "files": [planmod.db_text(f) for f in scope], "deep": deep}
                pdir = plans_dir()
                pdir.mkdir(parents=True, exist_ok=True)
                planmod.save(plan, pdir / f"{plan['job']}.json")
                superseded = _supersede(k, but=plan["job"])   # one plan per album waits: this one
                outcome = "planned"
                if superseded:
                    self.log.info("%s: plan %s replaces %s", g.folder, plan["job"], ", ".join(superseded))
            # each album of the plan as it came out (each disc of a set tagged disc by disc)
            each = []
            for i, x in enumerate(plan["albums"]):
                out_i = outcome
                if res is not None:
                    out_i = next((r["status"] for r in res["albums"] if r.get("index") == i), x["status"])
                p_i = next((q for q in props if str(q.source_dir) == x.get("source_dir")), prop)
                each.append((x, out_i, self._status_of(x, p_i, out_i, prof)))
            status = _worst([st for _x, _o, st in each])
            if status == "provider_error" and prev and prev[1] == "unresolved":
                attempts = 1     # (HF-4: an outage's quick retries counted afresh, not with HF-3's lookups)
            if why == "retry" and res is None and prev and prev[1] == status and status in LOOPED:
                # (looked again, nothing new: no record, no notice - but the log says why it stayed)
                self.log.info("%s: not filed, still %s: %s", g.folder, status,
                              "; ".join(a.get("notes") or []) or "nothing to do")
                return
            shown = status
            if status == "waiting_destination":
                shown = "blocked"
            if len(each) > 1:
                # (each disc remembered as it came out, by its own folder; the set as its worst
                # disc, so a disc left Partial is tried again with the set)
                for x, _o, st in each:
                    dfiles = [Path(fe["src"]) for fe in x.get("files") or []
                              if Path(fe["src"]).suffix.lower() in ex.AUDIO_EXT and not fe.get("joined")]
                    self.record(db, Path(x["source_dir"]), prof, st, attempts, x.get("label", ""),
                                key=album_key(Path(x["source_dir"]), dfiles), files=dfiles, deep=True,
                                match=match_of(x))
            # (the set: as the album it is remembered by)
            worst = next((x for x, _o, st in each if st == status), a)
            self.record(db, g.folder, prof, status, attempts,
                        ex.rules_hash(ex.load_rules(prof.name)) if status == "excluded" else a.get("label", ""),
                        key=k, files=scope, deep=deep,
                        match=None if status == "excluded" else match_of(worst))
            self._look_set_members(db, g, props, prof, status, attempts, a, worst)
            if res is not None:
                for x, out_i, _st in each:
                    self.filed(db, x, prof, out_i)
                    self._left_drop(root, x, out_i)
            done[str(g.folder)] = shown
            self.log.info("%s: %s (%s)", g.folder, status, why)
        except Exception as exc:                       # one album never stops the watcher
            self.log.exception("watch: %s failed", g.folder)
            if recheck:                                # (it stays as filed)
                self.seen_again(db, k)
                return
            # (a database or network failing is an outage, retried until it answers - HF-4; anything
            # else - a damaged file, a permission, a fault of TagMender's - is "failed", tried a
            # few times only, never every day for ever)
            status = "provider_error" if _network_error(exc) else "failed"
            if prev and prev[1] == "unresolved" and status == "provider_error":
                attempts = 1                           # (HF-4: as above)
            self.record(db, g.folder, prof, status, attempts, str(exc)[:200], key=k, files=scope, deep=deep)
            done[str(g.folder)] = "error"

    def _left_drop(self, root, entry, outcome):
        """WAT-2: an album of a dropped folder was filed in this pass: its files are gone from the
        pass's walk of that drop, and the drop's own time changed by our doing - drop_unsettled
        (fresh) then does not take that for a file arriving."""
        if outcome != "done":
            return
        top = Path(os.path.realpath(str(root)))
        src = [os.path.realpath(str(fe["src"])) for fe in entry.get("files") or [] if fe.get("src")]
        for f in src:
            rel = Path(f).relative_to(top).parts if top in Path(f).parents else ()
            if len(rel) < 2:
                continue
            unit = str(top / rel[0])
            walks = self.__dict__.setdefault("_drop_walks", {})
            if unit in walks:
                walks[unit] = [a for a in walks[unit] if str(a) not in src]
            self.__dict__.setdefault("_own_moves", set()).add(unit)

    def drop_unsettled(self, root, prof, g, libs=(), fresh=False) -> bool:
        """WAT-2 (owner decision 2026-12-06, ARCHITECTURE_V2 3.6): True when album G belongs to a
        dropped top-level folder that is not settled as a whole (a file still arriving, a download
        in progress), and PROF would move it: a disc settled beside another still being copied is
        not filed alone - that would split a box. The album is then left for the next pass: no
        look-up, no record, no attempt counted. FRESH: the drop is walked again (right before the
        move) instead of answering from this pass's walk."""
        if not drop_guard(prof):
            return False
        walks = self.__dict__.setdefault("_drop_walks", {})
        try:
            unit = drop_unit(root, g, libs, walks=None if fresh else walks)
        except OSError:
            return False
        if unit is None or unit[0] is None:
            return False                       # (loose tracks of the watched folder: due() settled them)
        folder, audio = unit
        if fresh:
            mine = str(folder) in self.__dict__.get("_own_moves", ())
            expected = {str(f) for f in walks.get(str(folder)) or ()}
            walks.pop(("settled", str(folder)), None)
            if mine and expected and {str(f) for f in audio} == expected:
                # (an album of this drop was filed earlier in the pass: the drop's time is ours.
                # Nothing arrived and nothing is downloading in it: still settled)
                try:
                    if not snapshot(Path(folder), list(audio), True)[2]:
                        return False
                except OSError:
                    pass
            else:
                walks[str(folder)] = audio
        held = self.__dict__.setdefault("_held_since", {})
        if unit_settled(folder, audio, prof, walks):
            held.pop(str(folder), None)
            return False
        since = held.setdefault(str(folder), time.time())
        if time.time() - since >= DISC_WAIT_FOR:
            # (review 2026-12-06: a stale partial download or a file some program keeps changing
            # never holds a drop for ever - after DISC_WAIT_FOR each album settles on its own; the
            # plan's set holds (SET-0) still keep a set's discs together)
            if since not in self.__dict__.setdefault("_held_told", set()):
                self._held_told.add(since)
                self.log.warning("%s: the drop %s has not settled for %d hours (a partial download or a file "
                                 "still changing in it?) - its albums are looked at one by one now (WAT-2)",
                                 g.folder, folder, DISC_WAIT_FOR // 3600)
            return False
        if str(folder) not in self.__dict__.setdefault("_held_logged", set()):
            self._held_logged.add(str(folder))
            self.log.warning("%s: waiting - the drop %s is still being copied in or changing; it is filed "
                             "once all of it has settled (WAT-2)", g.folder, folder)
        else:
            self.log.info("%s: not looked at yet - the drop %s is still being copied in (WAT-2)", g.folder, folder)
        return True

    def _tied_groups(self, e, prof, db, root, g, props):
        """SET-0 (3.5, 3.6): the albums of the folders beside album g that one release of the index
        holds with it (plan.set_ties) and that are due - planned with g, in one plan. A folder not
        due (done, planned, undone by you, Unresolved and not yet due again) is left as it is: the
        plan keeps g where it is (plan._kept_in_set). None: one of them is still changing - g waits
        for it, looked at again at the next pass."""
        try:
            tied = set()
            for p in props:
                tied |= planmod.set_ties(p, {t for q in props for t in planmod._album_tops(q)})
        except Exception:                                  # noqa: BLE001 - no index: no ties
            self.log.debug("watch: %s: ties not read", g.folder, exc_info=True)
            return []
        out, have = [], {str(g.folder)}
        top = Path(os.path.realpath(root))
        for folder in sorted(tied):
            try:
                groups = e.albums_in(folder)
            except Exception:                              # noqa: BLE001 - unreadable: left as it is
                continue
            for m in groups:
                if str(m.folder) in have:
                    continue
                deep = Path(os.path.realpath(m.folder)) != top
                try:
                    _sig, newest, partial = snapshot(Path(m.folder), m.files, deep)
                except OSError:
                    continue
                if partial or time.time() - newest < prof["watch"]["settle_minutes"] * 60:
                    return None
                go, _why = self.due(m.folder, prof, db, self.key(m), m.files, m.files, deep)
                if go:
                    have.add(str(m.folder))
                    out.append(m)
        return out

    def _look_set_members(self, db, g, props, prof, status, attempts, a, worst):
        """DSC-10: the other folders of a set planned as one album with g's (Proposal.set_members),
        remembered as it was - each by its own key, as the watcher finds it - so none of them is
        looked at again until it changes."""
        for p in props:
            for m in getattr(p, "set_members", None) or ():
                if m is g or (m.folder == g.folder and sorted(map(str, m.files)) == sorted(map(str, g.files))):
                    continue
                self.record(db, m.folder, prof, status, attempts, a.get("label", ""), key=self.key(m),
                            files=list(m.files), deep=True, match=match_of(worst))

    def run(self):
        """Watch until stopped. One watching process at a time (the app's background
        watcher, the systemd service, a `tagmender watch` in a terminal): a second one says
        so and ends. A folder added or a profile changed is seen at the next pass."""
        with run_lock() as held:
            if not held:
                self.log.warning("another TagMender is already watching (pid %s); not starting a second",
                                 watching_pid() or "?")
                self.already = True
                return
            self.already = False
            started = time.time()
            while not self.stop:
                if stop_requested(started):
                    self.log.info("watch: asked to stop")
                    break
                if not self.fixed:
                    try:
                        self.profiles = self._watched_profiles(self.log)
                    except Exception:                       # a profile being saved: the last set
                        self.log.exception("watch: profiles could not be read; using the last ones")
                if self.profiles:
                    self.tick()
                else:
                    self.log.info("no profile watches a folder; waiting")
                if self.once:
                    return
                interval = min((p["watch"]["interval_seconds"] for p in self.profiles), default=300)
                end = next_on_clock(interval)              # (on the clock: 12:00, 12:10, 12:20...)
                while not self.stop and time.time() < end:
                    if stop_requested(started):
                        self.log.info("watch: asked to stop")
                        self.stop = True
                        break
                    time.sleep(min(1, max(0, end - time.time())))


def next_on_clock(interval, now=None) -> float:
    """The next time on the clock that is a whole number of INTERVAL seconds after midnight
    (local time): every 10 minutes is 12:00, 12:10, 12:20 - not 10 minutes after starting.
    Counted on the wall clock (a day that changes to or from summer time keeps 12:00, 14:00),
    and each day starts again at midnight (every 9 hours: 00:00, 09:00, 18:00, then 00:00)."""
    now = time.time() if now is None else now
    iv = max(1, int(interval))
    lt = time.localtime(now)
    into = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    slot = (into // iv + 1) * iv
    day = (lt.tm_year, lt.tm_mon, lt.tm_mday)
    if slot >= 86400:                                   # (past the last of today's: midnight)
        day, slot = (lt.tm_year, lt.tm_mon, lt.tm_mday + 1), 0
    at = time.mktime((*day, slot // 3600, slot // 60 % 60, slot % 60, 0, 0, -1))
    return at if at > now else now + iv                 # (a wall time that does not exist: later)


def watch_profile(prof, log=None):
    """WAT-2 (owner decision 2026-12-06, docs/ARCHITECTURE_V2.md 3.6): what the watcher runs a
    profile as - a move profile as it is written (a dropped album the engine gave tags is moved
    into the library; SET-0's plan-wide check still never splits a set; copy and in-place profiles
    are unchanged), except that an Unresolved album is marked where it is, never moved aside
    (unresolved action "move" becomes "mark"). TAGMENDER_WATCH_MAY_MOVE=1 runs the profile exactly
    as written. The profile itself is not changed."""
    if os.environ.get("TAGMENDER_WATCH_MAY_MOVE") == "1":
        return prof
    data = getattr(prof, "data", None)
    if not isinstance(data, dict) or (data.get("unresolved") or {}).get("action") != "move":
        return prof
    import copy as _copy
    d = _copy.deepcopy(data)
    d["unresolved"]["action"] = "mark"
    if log is not None:
        log.info("watcher: profile %s marks an Unresolved album where it is, never moves it aside (WAT-2)",
                 d.get("name"))
    return type(prof)(d)


def drop_guard(prof) -> bool:
    """WAT-2: whether the watcher holds a dropped folder until the whole of it has settled - when
    PROF moves albums (a copy or in-place profile never splits a drop) and
    TAGMENDER_WATCH_MAY_MOVE=1 does not say the profile runs exactly as written."""
    if os.environ.get("TAGMENDER_WATCH_MAY_MOVE") == "1":
        return False
    try:
        return prof["operation"] == "move"
    except (KeyError, TypeError):
        return False


def drop_unit(root, g, libs=(), walks=None):
    """WAT-2: the dropped unit album G belongs to - (folder, its audio files): the direct child of
    the watched folder ROOT holding it, or G's own loose tracks right in ROOT ((None, G's files)).
    None when there is no such unit: G outside ROOT, or a library (LIBS) inside the unit. WALKS: a
    pass's {unit folder: audio files}, so each unit is walked once a pass."""
    top = Path(os.path.realpath(str(root)))
    real = Path(os.path.realpath(str(g.folder)))
    if real == top:
        return None, [Path(os.path.realpath(str(f))) for f in g.files]
    if top not in real.parents:
        return None
    unit = top / real.relative_to(top).parts[0]
    for lb in libs or ():
        lb = Path(os.path.realpath(str(lb)))
        if lb == unit or unit in lb.parents or lb in unit.parents:
            return None
    if walks is not None and str(unit) in walks:
        return unit, walks[str(unit)]
    audio = []
    for dirpath, dirs, names in os.walk(unit):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        audio += [Path(os.path.realpath(os.path.join(dirpath, n))) for n in names
                  if not n.startswith(".") and Path(n).suffix.lower() in ex.AUDIO_EXT]
    if walks is not None:
        walks[str(unit)] = audio
    return unit, audio


def unit_settled(folder, audio, prof, cache=None) -> bool:
    """WAT-2: the whole dropped unit FOLDER - every file under it, AUDIO its music - is settled: no
    download in progress anywhere in it, nothing in it changed within the profile's settle_minutes.
    A disc settled beside another still being copied is no drop to file as one unit. CACHE: a pass's
    answers, by folder."""
    key = ("settled", str(folder))
    if cache is not None and key in cache:
        return cache[key]
    try:
        _sig, newest, partial = snapshot(Path(folder), list(audio), True)
        ok = not partial and time.time() - newest >= float(prof["watch"]["settle_minutes"]) * 60
    except (OSError, KeyError, TypeError):
        ok = False
    if cache is not None:
        cache[key] = ok
    return ok


def forget(root, undone=False) -> int:
    """Forget what was done with the albums under ROOT (a watched folder, or one album's
    folder in it), so the next pass looks at each again - as its profile says now. An album
    you undid stays undone (not done again by itself) unless UNDONE: you asked for it by hand
    (Process Again), and an album undone stays in the watched folder for good otherwise.
    Returns how many records were forgotten."""
    root = planmod.db_text(os.path.abspath(os.path.expanduser(str(root)))).rstrip("/")
    db = _db()
    try:
        rows = [r[0] for r in db.execute("SELECT folder, status FROM processed").fetchall()
                if (undone or r[1] != "undone") and (r[0] == root or r[0].startswith(root + "/") or r[0].startswith(root + "#"))]
        db.executemany("DELETE FROM processed WHERE folder=?", [(f,) for f in rows])
        db.executemany("DELETE FROM processed_match WHERE folder=?", [(f,) for f in rows])
        db.executemany("DELETE FROM unresolved_since WHERE folder=?", [(f,) for f in rows])   # (HF-3: asked)
        db.commit()
    finally:
        db.close()
    return len(rows)


def remember_saved(albums, profiles=None) -> int:
    """EDT-2: albums whose plain edits TagMender saved (Save Tags: [(folder, every file of the
    album)]) are not looked at again for that write alone - TagMender's own write, your edit.
    An album the watcher has a record of keeps it (its status, its schedule) with the files as
    they are now; one it has none of, in a watched folder, is remembered as "edited" - yours,
    looked at again only once its files change (a track added, removed, or written by another
    program) or you ask (Process Folder Again). Returns how many records were written."""
    profiles = Watcher._watched_profiles() if profiles is None else profiles
    # (each watched folder as the watcher spells it - its albums' records are keyed so - and where
    # it really is: an album saved through a symlink or another spelling is named the watcher's way)
    roots = sorted({(os.path.realpath(os.path.expanduser(str(s["path"]))),
                     os.path.abspath(os.path.expanduser(str(s["path"]))))
                    for p in profiles for s in p["sources"] if s.get("watch")}, key=lambda r: -len(r[0]))

    def spelled(path):
        real = os.path.realpath(str(path))
        for r, own in roots:
            if real == r or real.startswith(r.rstrip(os.sep) + os.sep):
                return Path(own + real[len(r.rstrip(os.sep)):]) if real != r else Path(own)
        return None
    n = 0
    db = _db()
    try:
        for folder, files in albums:
            folder = spelled(folder)
            files = [spelled(f) for f in files]
            if folder is None or not files or any(f is None for f in files):
                continue                              # (no watched folder holds it: nothing to remember)
            key, now = album_key(folder, files), time.time()
            row = db.execute("SELECT status FROM processed WHERE folder=?", (key,)).fetchone()
            if row and row[0] == "undone":            # (undone: its record is the files' shape)
                db.execute("UPDATE processed SET signature=? WHERE folder=?", (shape(folder, files), key))
            elif row:
                db.execute("UPDATE processed SET signature=? WHERE folder=?", (snapshot(folder, files)[0], key))
            else:
                db.execute("INSERT OR REPLACE INTO processed VALUES (?,?,?,?,?,?,?,?)",
                           (key, "", snapshot(folder, files)[0], "edited", 0, 0, now, ""))
            n += 1
        db.commit()
    finally:
        db.close()
    return n


def _stop_file() -> Path:
    return ex.STATE_DIR / "watch.stop"


def request_stop():
    """Ask the process watching now to stop (a signal cannot reach it from another Flatpak
    instance: each has its own process numbers)."""
    ex.STATE_DIR.mkdir(parents=True, exist_ok=True)
    _stop_file().write_text(str(time.time()))


def stop_requested(since: float) -> bool:
    """A stop was asked for after `since` (the watcher's start); the request is used up."""
    f = _stop_file()
    try:
        asked = float(f.read_text().strip() or 0)
    except (OSError, ValueError):
        return False
    if asked < since:
        return False
    try:
        f.unlink()
    except OSError:
        pass
    return True


def _run_lock_file() -> Path:
    return ex.STATE_DIR / "watching.pid"


class run_lock:
    """Held while a process watches; the file names its pid (for Stop)."""

    def __enter__(self):
        import fcntl
        ex.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.fh = open(_run_lock_file(), "a+")
        for n in range(20):                  # (watching_pid's brief look is not another watcher)
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if n == 19:
                    self.fh.close()
                    self.fh = None
                    return False
                time.sleep(0.1)
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(str(os.getpid()))
        self.fh.flush()
        return True

    def __exit__(self, *exc):
        if self.fh is not None:
            import fcntl
            try:
                self.fh.seek(0)
                self.fh.truncate()
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            finally:
                self.fh.close()
        return False


def watching_pid():
    """The pid of the process watching now, or None."""
    import fcntl
    try:
        with open(_run_lock_file(), "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.seek(0)
                txt = fh.read().strip()
                return int(txt) if txt.isdigit() else -1
            fcntl.flock(fh, fcntl.LOCK_UN)
            return None
    except OSError:
        return None


def plans_dir() -> Path:
    return ex.STATE_DIR / "plans"


def pending_plans() -> list[dict]:
    """Plans a watched folder made for a profile that asks first, not yet applied or
    dismissed, oldest first: {"path", "job", "profile", "albums": [(source, label, to)]}."""
    out = []
    try:
        paths = sorted(plans_dir().glob("*.json"), key=lambda x: x.stat().st_mtime)
    except OSError:
        return out
    for x in paths:
        if (executor.jobs_dir() / x.stem / "journal.jsonl").exists():     # applied
            continue
        try:
            p = planmod.load(x)
        except Exception:                                # unreadable: shown, so it can be dismissed
            out.append({"path": x, "job": x.stem, "profile": "?", "albums": [], "error": True})
            continue
        albums = []
        for a in p.get("albums") or []:
            dst = sorted({str(Path(fe["dst"]).parent) for fe in a.get("files") or []})
            albums.append((a.get("source_dir", ""), a.get("label") or a.get("status", ""),
                           dst[0] if len(dst) == 1 else os.path.commonpath(dst) if dst else ""))
        out.append({"path": x, "job": p.get("job", x.stem), "profile": p.get("profile", ""), "albums": albums})
    return out


class pass_lock:
    """Held while the watched folders are looked at, or a waiting plan is applied: a pass
    never looks at an album half moved by an approval."""

    def __init__(self, blocking=False):
        self.blocking = blocking

    def __enter__(self):
        import fcntl
        ex.STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.fh = open(ex.STATE_DIR / "watch.lock", "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            return False
        return True

    def __exit__(self, *exc):
        if self.fh is not None:
            import fcntl
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()
        return False


def _supersede(key, but=None) -> list:
    """Set aside the waiting plans made earlier for the album known by key."""
    out = []
    for x in pending_plans():
        if x["job"] == but:
            continue
        try:
            w = planmod.load(x["path"]).get("watch") or {}
        except Exception:
            continue
        if w.get("key") == key:
            dismiss_pending(x["path"], "superseded")
            out.append(x["job"])
    return out


def apply_pending(path, log=None) -> dict:
    """Carry out a plan waiting for approval (after any pass looking at the watched folders
    now), and remember the outcome: where each album was filed, and - when it could not be
    carried out (a drive out, a file changed) - the album is planned again later."""
    path = Path(path)
    log = log or logsetup.setup("watch")
    with pass_lock(blocking=True):
        p = planmod.load(path)
        res = executor.Executor(p, log=log).run()
        try:
            prof = pf.load_or_builtin(p.get("profile") or "default")
        except pf.ProfileError:
            prof = None
        if prof is None:
            return res
        db = _db()
        try:
            w = Watcher([prof], once=True, log=log)
            meta = p.get("watch") or {}
            each = []
            for r in res.get("albums") or []:
                a = p["albums"][r["index"]]
                w.filed(db, a, prof, r["status"])
                if r["status"] in ("excluded", "skipped"):
                    continue                              # a rule says leave it: it stays "planned"
                status = r["status"] if r["status"] in ("done", "unchanged") else \
                    "failed" if r["status"] == "failed" else "conflict"
                if status in ("done", "unchanged") and _is_partial(a):
                    status = "partial"                    # (its release not proven: tried again later)
                each.append((status, r.get("detail") or r.get("label", ""), a))
            if meta.get("key") and each:
                # (the plan's albums - a set's discs - remembered by one key: as the one most in
                # need of another look, as a pass remembers them, never as whichever ran last)
                status = _worst([st for st, _d, _a in each])
                detail, entry = next((d, x) for st, d, x in each if st == status)
                w.record(db, planmod.db_path(meta["folder"]), prof, status, 1, detail, key=meta["key"],
                         files=[planmod.db_path(f) for f in meta.get("files") or []], deep=meta.get("deep", True),
                         match=match_of(entry))
        finally:
            db.close()
    return res


def dismiss_pending(path, why="dismissed") -> Path:
    """Set a waiting plan aside (kept in plans/dismissed/, never deleted); the album stays
    as it is and is not planned again until its files change."""
    path = Path(path)
    to = plans_dir() / why
    to.mkdir(parents=True, exist_ok=True)
    dest = to / path.name
    n = 1
    while dest.exists():
        dest = to / f"{path.stem}.{n}{path.suffix}"
        n += 1
    os.replace(path, dest)
    return dest


def recent(limit=50) -> list[tuple]:
    """What the watcher did last: (folder, profile, status, when, label, match), newest first.
    match: how the album was identified ({"tier", "confidence", "provider", "scans", "via"},
    match_of), {} when not known (an older record, an error, an undo)."""
    try:
        db = _db()
        rows = db.execute("SELECT p.folder, p.profile, p.status, p.ts, p.detail, m.match FROM processed p"
                          " LEFT JOIN processed_match m ON m.folder = p.folder AND m.ts = p.ts"
                          " ORDER BY p.ts DESC LIMIT ?", (limit,)).fetchall()
        db.close()
    except sqlite3.Error:
        return []
    out = []
    for key, prof, status, ts, detail, raw in rows:
        try:
            match = json.loads(raw) if raw else {}
        except ValueError:
            match = {}
        if not isinstance(match, dict):
            match = {}
        folder = str(planmod.db_path(key))
        if "#" in folder and len(folder.rsplit("#", 1)[1]) == 12:     # one album of a mixed folder
            folder = folder.rsplit("#", 1)[0]
        label = "" if status == "excluded" else (detail or "")         # (an excluded row holds a rules hash)
        out.append((folder, prof, status, ts, label, match))
    return out


# ---- the background service (Linux: a systemd user service) -------------------
SERVICE = "tagmender-watch.service"


def service_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / SERVICE


def service_text(python=None, script=None) -> str:
    """The unit for `tagmender watch --nice`. It is not sandboxed: it reads and writes every
    folder you can (home, /media, /mnt, /run/media, /srv, shares), as the app does - a
    ProtectSystem sandbox made any other library read-only and, where unprivileged user
    namespaces are off (Ubuntu 24.04), kept the service from starting. Which folders it
    watches comes from the profiles, read again on every pass."""
    import sys
    here = Path(__file__).resolve().parent
    if python is None and script is None and os.environ.get("APPIMAGE"):
        start = _unit_quote(os.environ["APPIMAGE"])      # the AppImage itself: its mount path changes each run
    elif python is None and script is None and here == Path("/usr/lib/tagmender") \
            and os.access("/usr/bin/tagmender", os.X_OK):
        start = "/usr/bin/tagmender"                     # the .deb
    else:
        start = f"{_unit_quote(python or sys.executable)} -u {_unit_quote(script or str(here / 'tagmender.py'))}"
    return "\n".join([
        "# Written by TagMender (Watched folders > Run in the background); written again when you press",
        "# it. The watched folders and what is done with them are the profiles' settings, not this file's.",
        "[Unit]",
        "Description=TagMender watched folders (identify, tag and file new music)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        *[f"Environment={_unit_quote(k + '=' + os.environ[k])}" for k in _SERVICE_ENV if os.environ.get(k)],
        "EnvironmentFile=-%h/.config/tagmender/env",       # (keys: DISCOGS_TOKEN=..., mode 600; never in this file)
        f"ExecStart={start} watch --nice",
        "Restart=on-failure",
        "RestartSec=60",
        "Nice=10",
        "IOSchedulingClass=idle",
        "NoNewPrivileges=true",
        "",
        "[Install]",
        "WantedBy=default.target",
        ""])


# where the plugins and Picard's settings are, as this session knows them (a service has none of
# the shell's environment); keys are never written here
_SERVICE_ENV = ("TAGMENDER_COVERUP_DIR", "TAGMENDER_DISCOGS_PLUGIN", "TAGMENDER_TAGGER_INI", "TAGMENDER_PICARD_INI",
                "TAGMENDER_PROFILE")


def _unit_quote(s: str) -> str:
    s = str(s).replace("%", "%%")
    if any(c in s for c in " \t\"'\\"):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _systemctl(*args, run=None):
    import subprocess
    run = run or subprocess.run
    try:
        r = run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


FLATPAK_ID = "io.github.herculepirate.TagMender"


def in_flatpak() -> bool:
    return Path("/.flatpak-info").exists()


def service_supported() -> bool:
    """Watching after the app closes: a systemd user service, or in the Flatpak the
    Background portal (a Flatpak cannot install a systemd service)."""
    import shutil
    import sys
    if not sys.platform.startswith("linux"):
        return False
    return in_flatpak() or shutil.which("systemctl") is not None


def _autostart_file() -> Path:
    # where the Background portal puts it: the host's ~/.config/autostart (the Flatpak has
    # --filesystem=host, so the real home is visible; XDG_CONFIG_HOME is the sandbox's own)
    return Path.home() / ".config" / "autostart" / f"{FLATPAK_ID}.desktop"


def _gvariant(v) -> str:
    """Python value as GVariant text (gdbus call's argument format)."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return "'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if isinstance(v, list):
        return "[" + ", ".join(_gvariant(x) for x in v) + "]" if v else "@as []"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{_gvariant(k)}: <{_gvariant(x)}>" for k, x in v.items()) + "}" if v \
            else "@a{sv} {}"
    raise TypeError(type(v))


def _portal_background(autostart: bool, call=None) -> str:
    """Ask the Background portal to start `tagmender watch --nice` at login (or not), with
    gdbus (in every Flatpak runtime). Returns "" or what went wrong."""
    opts = {"reason": "Keep the watched folders processed when TagMender is closed",
            "autostart": autostart, "commandline": ["tagmender", "watch", "--nice"], "dbus-activatable": False}
    if call is not None:
        return call(opts)
    import shutil
    import subprocess
    if not shutil.which("gdbus"):
        return "gdbus is not available"
    try:
        r = subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.portal.Desktop",
                            "--object-path", "/org/freedesktop/portal/desktop", "--method",
                            "org.freedesktop.portal.Background.RequestBackground", "", _gvariant(opts)],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[:300]


def _start_detached():
    """Start `tagmender watch --nice` on its own. In the Flatpak through the Flatpak portal
    (flatpak-spawn): a new instance of the app's sandbox, which outlives the app - a process
    started inside the app's own sandbox ends with it."""
    import shutil
    import subprocess
    import sys
    if in_flatpak() and shutil.which("flatpak-spawn"):
        cmd = ["flatpak-spawn", "tagmender", "watch", "--nice"]
    else:
        cmd = [sys.executable, "-u", str(Path(__file__).resolve().parent / "tagmender.py"), "watch", "--nice"]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def service_status(run=None) -> str:
    """"running", "stopped", "failed" or "not installed"."""
    if in_flatpak():
        if watching_pid():
            return "running"
        return "stopped" if _autostart_file().exists() else "not installed"
    if not service_file().exists():
        return "not installed"
    code, out = _systemctl("is-active", SERVICE, run=run)
    out = out.strip().splitlines()[-1] if out.strip() else ""
    return "running" if out == "active" else "failed" if out == "failed" else "stopped"


def install_service(run=None, portal=None, spawn=None, **kw) -> str:
    """Start watching now and at every login, when TagMender is closed too. Returns
    "running" or what went wrong, for the user."""
    if in_flatpak():
        err = _portal_background(True, portal)
        if err:
            return f"The Background portal refused: {err}"
        try:                                   # a Stop asked for just before: no longer wanted
            _stop_file().unlink()
        except OSError:
            pass
        if not watching_pid():
            (spawn or _start_detached)()
        return "running"
    f = service_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    text = service_text(**kw)
    if f.exists() and f.read_text(errors="replace") != text:
        os.replace(f, f.with_name(f.name + ".old"))
    tmp = f.with_name(f".{f.name}.tmp")
    tmp.write_text(text)
    os.replace(tmp, f)
    for args in (("daemon-reload",), ("enable", "--now", SERVICE), ("restart", SERVICE)):
        code, out = _systemctl(*args, run=run)
        if code != 0:
            return f"systemctl --user {' '.join(args)} failed: {out.strip()[:300]}"
    return "running"


def stop_service(run=None, portal=None) -> str:
    """Stop watching in the background and stop it starting at login; the unit file stays
    (Run in the background starts it again)."""
    if in_flatpak():
        err = _portal_background(False, portal)
        if watching_pid():
            request_stop()
        return f"The Background portal refused: {err}" if err else "stopped"
    code, out = _systemctl("disable", "--now", SERVICE, run=run)
    return "stopped" if code == 0 else f"systemctl --user disable failed: {out.strip()[:300]}"


def lower_priority():
    """Be a polite background process: lowest CPU priority, idle I/O class when available."""
    try:
        os.nice(10)
    except OSError:
        pass
    try:
        import subprocess
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], capture_output=True, timeout=5)
    except Exception:
        pass
