"""What the copy is, written where a player can filter on it: GROUPING = "Vinyl Rip" for a vinyl
rip, "Tape Rip" for a cassette rip (MED-6) and GROUPING = "HD Audio" for anything finer than a CD (more than 16 bits or more than
44.1 kHz, DSD included). Only lossless audio counts: a lossy file's rate says nothing. Only
where the file has no Grouping: it never replaces yours. marks.grouping. MED-8a: a compilation's
"Compilation" (compilations.grouping) and the copy's mark are both written, the compilation first."""
from __future__ import annotations

from pathlib import Path

import match_core as mc
import tagio

LOSSLESS = {".flac", ".wav", ".aif", ".aiff", ".ape", ".wv", ".dsf", ".dff", ".m4a", ".alac", ".tak"}
HD, VINYL, TAPE = "HD Audio", "Vinyl Rip", "Tape Rip"      # MED-8
COMPILATION = "Compilation"                                 # (compilations.apply's Grouping)
# what TagMender's rules write to Grouping: a Grouping holding only these is theirs (MED-8a)
MARKS = frozenset({HD, VINYL, TAPE, COMPILATION})


def is_hd(path) -> bool:
    """True when this file's audio is lossless and finer than a CD's."""
    p = Path(str(path))
    if p.suffix.lower() not in LOSSLESS:
        return False
    try:
        info = tagio.read_only_mutagen_file(str(p)).info     # (SPD-2: once within tagio.reading())
    except Exception:                       # (no mark on a file that cannot be read: it is only a mark)
        return False
    if p.suffix.lower() == ".m4a" and "alac" not in str(getattr(info, "codec", "")).lower():
        return False
    return (getattr(info, "bits_per_sample", 0) or 0) > 16 or (getattr(info, "sample_rate", 0) or 0) > 44100


def of_album(targets, files, folder="", vinyl=False) -> str:
    """The album's mark: "Vinyl Rip" when its release is on vinyl, its folder says so or the
    copy's own evidence does (vinyl: VIN-10), "Tape Rip" likewise for a cassette, "HD
    Audio" when any of its files is finer than a CD, else ""."""
    kinds = {mc.media_kind(m) for t in targets or () for m in t.get("media") or ()}
    if "vinyl" in kinds or vinyl or mc.folder_says_vinyl(Path(str(folder)).name):
        return VINYL
    if "cassette" in kinds or mc._CASSETTE_HINT.search(Path(str(folder)).name):
        return TAPE                                                       # MED-6
    return HD if any(is_hd(f) for f in files or ()) else ""


def apply(targets, files, folder, profile, full_targets=None, vinyl=False) -> list:
    """The tracks' tags with the album's mark where the file and the tags have no Grouping
    (marks.grouping on, and Grouping not among the profile's level_fields.drop). full_targets:
    the tags before the tagging level cut them, for the release's media."""
    if not (profile.get("marks") or {}).get("grouping"):
        return targets
    if "grouping" in {str(x).lower() for x in (profile.get("level_fields") or {}).get("drop") or ()}:
        return targets
    mark = of_album(full_targets or targets, files, folder, vinyl)
    if not mark:
        return targets
    files = list(files or ())
    out = []
    for i, t in enumerate(targets):
        path = files[i] if len(files) == len(targets) else None
        tg = list(t.get("grouping") or ())
        if not tg:
            if not _has_grouping(path):
                t = dict(t, grouping=[mark])
        elif tg == [COMPILATION]:
            # MED-8a (user, 2026-12-02: "Both values"): a Various Artists album that is also hi-res,
            # a vinyl or a tape rip has both - "Compilation", then the copy's mark - neither lost,
            # as the Discogs Enrichment plugin writes them; over a Grouping holding only these
            # marks, never over yours (plan.diff_tags lets the pair replace the marks alone)
            on = _grouping_of(path)
            if on is not None and all(v in MARKS for v in on):
                t = dict(t, grouping=[COMPILATION, mark])
        out.append(t)
    return out


def _grouping_of(path):
    """The file's Grouping values, or None when the file is unknown or cannot be read."""
    if path is None:
        return None                              # (which file it is, unknown: nothing is risked)
    try:
        return [str(v) for v in tagio.read(path).get("grouping") or ()]
    except Exception:
        return None


def _has_grouping(path) -> bool:
    got = _grouping_of(path)
    return True if got is None else bool(got)


def both_marks(before, after) -> bool:
    """MED-8a: AFTER is "Compilation" and a copy's mark, and BEFORE (the file's Grouping) holds only
    TagMender's marks: the pair replaces them though Grouping is fill-only (compilations.grouping)."""
    a, b = [str(v) for v in after or ()], [str(v) for v in before or ()]
    return len(a) == 2 and a[0] == COMPILATION and a[1] in MARKS - {COMPILATION} and \
        all(v in MARKS for v in b) and a != b
