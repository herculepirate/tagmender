"""mb_tags.py - the tags of a MusicBrainz release, the way Picard writes them, without Picard.

release_tags(rel, settings=None) -> [{field: [values]}, ...]   one entry per audio track, in
the order the matcher scored them (match_albums.mb_candidate): video media (DVD, Blu-ray, ...)
and video recordings of enhanced CDs are left out, so entry n belongs to the album's n-th
audio file.

The release is fetched with inc_for(settings) (Picard's own includes, picard/album.py).

What is written follows Picard 3.0.2 (picard/mbjson.py, picard/album.py), and the settings
are Picard's own, read from Picard.ini (tagger_settings.tag_settings):
  - artist names as credited, or standardized: "none", "variations" (Picard 3's default: the
    artist's name unless the credit is one of the artist's former names) or "all"; sort
    names from the alias that matches the credited name; translated artist names
    (translation_locales, translate_from_sortname), album and track titles;
  - release, release-group and URL relationships (release_ars, on by default): producer,
    engineer, mixer, composer ... credited on the release, license, ASIN; track and work
    relationships (track_ars): performer:<instrument>, composer, lyricist, writer, arranger,
    conductor, remixer, work, MusicBrainz work ID, the works' languages, with standardized
    or credited instrument and vocal names (standardize_instruments, standardize_vocals);
  - the Various Artists name (va_name) and compilation=1 on Various Artists releases;
    Unicode punctuation as ASCII (convert_punctuation); the release country from the
    preferred release countries;
  - the track title (not the recording's), sort names, release type and status in lower
    case, release-group first release date as originaldate, label and catalogue number per
    label, the text representation's script, every MusicBrainz ID.
Picard's hidden variables (~...) are not written. Translation script exceptions are applied
as Picard applies them (its weighted script detection).

Parts are ports of Picard's code (GPL-2.0-or-later), credited where they are.
"""
from __future__ import annotations

import re
import unicodedata

VIDEO_FORMATS = ("dvd-video", "blu-ray", "dvd", "vhs", "hd-dvd", "vcd", "svcd")
VARIOUS_ARTISTS_ID = "89ad4ac3-39f7-470e-963a-56509c546377"
ALIAS_TYPE_ARTIST_NAME_ID = "894afba6-2816-3c24-8072-eadb66bd04bc"
ALIAS_TYPE_LEGAL_NAME_ID = "d4dcd0c0-b341-3612-a332-c0ce797b25cf"
ALIAS_TYPE_RECORDING_NAME_ID = "5d564c8f-97de-3572-94bb-7f40ad661499"

BASE_INC = ("aliases", "artist-credits", "artists", "isrcs", "labels", "media", "recordings",
            "release-groups", "url-rels")
RELEASE_INC = ("artist-rels", "recording-rels", "label-rels", "release-group-level-rels", "release-rels",
               "series-rels", "url-rels", "work-rels")
TRACK_INC = ("recording-level-rels", "work-level-rels")
INC = "+".join(BASE_INC)          # (without relationships)


def inc_for(settings: dict | None = None) -> str:
    """The release's includes, as Picard asks for them with these settings."""
    s = _settings(settings)
    inc = list(BASE_INC)
    if s["use_genres"] and not s["only_my_genres"]:
        inc += ["tags", "genres"]           # (your own genres need a MusicBrainz login: not asked for)
    if s["release_ars"] or s["track_ars"]:
        inc += [x for x in RELEASE_INC if x not in inc]
        if s["track_ars"]:
            inc += list(TRACK_INC)
    return "+".join(inc)


def _settings(settings):
    if settings is None:
        import tagger_settings
        return tagger_settings.tag_settings()
    import tagger_settings
    out = dict(tagger_settings.TAG_DEFAULTS)
    out.update(settings)
    return out


# ---- names: standardize, translate, sort (picard/mbjson.py) ----------------------------
def _linear(parts):
    total = sum(w for _v, w in parts)
    return sum(v * w for v, w in parts) / total if total else 0.0


def _locales_from_aliases(aliases):
    locales = {}
    for alias in aliases or []:
        if not alias.get("primary"):
            continue
        full = alias.get("locale")
        if not full:
            continue
        root = full.split("_")[0]
        full_parts, root_parts = [(0.8, 5)], [(0.4 if "_" in full else 0.8, 5)]
        tid = alias.get("type-id")
        score = 0.8 if tid in (ALIAS_TYPE_ARTIST_NAME_ID, ALIAS_TYPE_RECORDING_NAME_ID) else \
            0.5 if tid == ALIAS_TYPE_LEGAL_NAME_ID else 0.0
        full_parts.append((score, 5))
        root_parts.append((score, 5))
        for loc, parts in ((full, full_parts), (root, root_parts)):
            comb = _linear(parts)
            if loc not in locales or comb > locales[loc][0]:
                locales[loc] = (comb, (alias.get("name") or "", alias.get("sort-name") or ""))
    return locales


def _localized_alias(aliases, preferred):
    if not aliases:
        return None
    locales = _locales_from_aliases(aliases)
    for loc in preferred:
        if loc in locales:
            return locales[loc][1]
    for loc in (x.split("_")[0] for x in preferred if "_" in x):
        if loc in locales:
            return locales[loc][1]
    return None


def _reverse_sortname(sortname: str) -> str:
    chunks = [a.strip() for a in sortname.split(",")]
    if len(chunks) == 2:
        return "%s %s" % (chunks[1], chunks[0])
    if len(chunks) == 3:
        return "%s %s %s" % (chunks[2], chunks[1], chunks[0])
    if len(chunks) == 4:
        return "%s %s, %s %s" % (chunks[1], chunks[0], chunks[3], chunks[2])
    return sortname.strip()


def translate_from_sortname(name: str, sortname: str) -> str:
    """'Translate' a name in a non-Latin script by reversing its (Latin) sort name."""
    for c in name:
        if unicodedata.category(c)[0] == "L" and "LATIN" not in unicodedata.name(c, ""):
            for sep in (" & ", "; ", " and ", " vs. ", " with ", " y "):
                if sep in sortname:
                    return sep.join(map(_reverse_sortname, sortname.split(sep)))
            return _reverse_sortname(sortname)
    return name


# Picard's weighted script detection (picard/util/script_detector_weighted.py) and its
# translation exceptions (picard/mbjson.py _should_skip_translation_due_to_scripts)
SCRIPT_WEIGHTING_FACTORS = {"LATIN": 1.0, "CYRILLIC": 1.02, "GREEK": 0.92, "ARABIC": 1.08, "HEBREW": 0.85,
                            "CJK": 2.5, "HANGUL": 0.92, "HIRAGANA": 1.77, "KATAKANA": 1.77, "THAI": 1.69}


def detect_script_weighted(text: str) -> dict:
    import unicodedata as ud
    scripts, total = {}, 0
    for ch in text:
        if ch.isalpha():
            try:
                sid = ud.name(ch).split(" ")[0]
            except ValueError:
                continue
            w = SCRIPT_WEIGHTING_FACTORS.get(sid, 1)
            scripts[sid] = scripts.get(sid, 0) + w
            total += w
    return {k: v / total for k, v in scripts.items()} if total else {}


def skip_translation(text, s) -> bool:
    """A name or title written in one of the scripts the user keeps (Picard's "translation
    script exceptions") is not translated."""
    if not text or not s.get("translate_artist_names_script_exception"):
        return False
    found = detect_script_weighted(str(text))
    for sid, pct in s.get("script_exceptions") or []:
        if sid in found and found[sid] >= pct / 100:
            return True
    return False


def _translate_artist(artist: dict, s, credited=None) -> tuple[str, str]:
    """(name, sort name) of the artist, translated when that is asked for. CLS-4: on a
    classical release (settings classical=True) an artist whose name is in another script than
    Latin is written in Latin script: as the release credits it when that credit (CREDITED) is
    Latin ("Mstislav Rostropovich" - never his sort name turned round); a credit in that
    script too, by its alias in the translation locales (English when none is set), else its
    Latin sort name turned round ("Шнитке, Альфред" has the sort name "Schnittke, Alfred":
    "Alfred Schnittke") - unless your script exceptions keep that script."""
    name, sort = artist.get("name") or "", artist.get("sort-name") or ""
    if s["translate_artist_names"] and not skip_translation(name, s):
        alias = _localized_alias(artist.get("aliases"), s["translation_locales"])
        if alias:
            return alias
        if s["translate_from_sortname"]:
            return translate_from_sortname(name, sort), sort
    if s.get("classical") and not_latin(name) and not skip_translation(name, s):
        if credited and not not_latin(credited):
            return credited, _sort_from_aliases(artist, credited, s)
        alias = _localized_alias(artist.get("aliases"), s["translation_locales"] or ["en"])
        if alias and alias[0] and not not_latin(alias[0]):
            return alias
        if sort and not not_latin(sort):
            return translate_from_sortname(name, sort), sort
    return name, sort


def not_latin(text) -> bool:
    """TEXT holds a letter of another script than Latin (Cyrillic, Greek, CJK ...)."""
    return any(unicodedata.category(c)[0] == "L" and "LATIN" not in unicodedata.name(c, "") for c in str(text or ""))


def should_standardize(mode: str, credited: str, artist: dict) -> bool:
    """Whether the artist's own name replaces the credited one: never ("none"), always
    ("all"), or ("variations") unless the credit is one of the artist's ended names - a
    name change, not a spelling variation."""
    if mode == "none":
        return False
    if mode == "all":
        return True
    for alias in artist.get("aliases") or []:
        if alias.get("type-id", None) in (ALIAS_TYPE_ARTIST_NAME_ID, None) and alias.get("ended", False) \
                and credited in (alias.get("name"), alias.get("sort-name")):
            return False
    return True


def _sort_from_aliases(artist: dict, name: str, s) -> str:
    """The sort name of the alias matching the credited name, else the artist's own."""
    cands = [a for a in artist.get("aliases") or [] if a.get("name") == name and a.get("sort-name")]
    if cands:
        if s["translate_artist_names"]:
            alias = _localized_alias(cands, s["translation_locales"])
            if alias:
                return alias[1]
        return cands[0]["sort-name"]
    return artist.get("sort-name") or name


def credit(ac, settings=None) -> tuple[str, str, list, list]:
    """(artist phrase, sort phrase, names, ids) of an artist-credit list, as Picard builds
    them (artist_credit_from_node)."""
    c = credit_info(ac, settings)
    return c["name"], c["sort"], c["names"], c["ids"]


def _fold_name(name) -> str:
    """A name compared without case, spacing or Unicode form."""
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).casefold().split())


def _repeats_credit(seen, artist_id, name) -> bool:
    """Whether a credit names an artist already credited: the same artist ID, or (where
    either has no ID) the same name. Two artists who share a name but not an ID both stay."""
    folded = _fold_name(name)
    for sid, sname, _jp in seen:
        if artist_id and sid:
            if artist_id == sid:
                return True
        elif folded and folded == sname:
            return True
    return False


def credit_info(ac, settings=None) -> dict:
    """Picard's ArtistCreditInfo of an artist-credit list: name, sort, names, sort_names,
    countries ("XX" unknown), comments (disambiguations) - and the IDs."""
    s = _settings(settings)
    phrase, sort, names, ids, sorts, countries, comments = [], [], [], [], [], [], []
    seen = []                  # (artist ID, folded name, join phrase) of each credit kept
    for c in ac or []:
        if not isinstance(c, dict):
            continue
        a = c.get("artist") or {}
        credited = c.get("name") or a.get("name") or ""
        use_credited = not should_standardize(s["standardize_artist_names"], credited, a) if a.get("name") \
            else True
        tname, tsort = _translate_artist(a, s, credited) if a.get("name") else (credited, a.get("sort-name") or credited)
        translated = bool(a.get("name")) and tname != a.get("name")
        if not translated and use_credited and c.get("name"):
            name, sname = credited, _sort_from_aliases(a, credited, s) if a.get("name") else credited
        else:
            name, sname = tname, tsort
        jp = c.get("joinphrase") or ""
        if _repeats_credit(seen, a.get("id"), name):
            # the same artist credited again (Discogs-style "Band = バンド": one artist in two
            # scripts): written once, the phrase keeping the first credit and the later join
            if phrase:
                phrase[-1] = phrase[-1][:len(phrase[-1]) - len(seen[-1][2])] + jp
                sort[-1] = sort[-1][:len(sort[-1]) - len(seen[-1][2])] + jp
                seen[-1] = (seen[-1][0], seen[-1][1], jp)
            continue
        seen.append((a.get("id") or "", _fold_name(name), jp))
        phrase.append(name + jp)
        sort.append((sname or "") + jp)
        multi = s["always_standardize_multivalue_artist"] and a.get("name")
        names.append(tname if multi else name)
        sorts.append((tsort if multi else sname) or "")
        if a.get("id"):
            ids.append(a["id"])
            countries.append(a.get("country") or "XX")
            comments.append(a.get("disambiguation", ""))
    return {"name": "".join(phrase), "sort": "".join(sort), "names": names, "sort_names": sorts, "ids": ids,
            "countries": countries, "comments": comments}


def _credit_tags(ac, s, release: bool) -> dict:
    """artist_credit_to_metadata: the tags (and Picard's hidden variables) of a credit."""
    c = credit_info(ac, s)
    p = "~albumartists" if release else "~artists"
    one = c["comments"][0] if len(c["comments"]) == 1 else ""
    if release:
        out = {"musicbrainz_albumartistid": c["ids"], "albumartist": [c["name"]], "albumartists": c["names"],
               "albumartistsort": [c["sort"]], "~albumartists": c["names"], "~albumartistcomment": [one]}
    else:
        out = {"musicbrainz_artistid": c["ids"], "artist": [c["name"]], "artistsort": [c["sort"]],
               "artists": c["names"], "~artistcomment": [one]}
    out.update({p + "_sort": c["sort_names"], p + "_countries": c["countries"], p + "_comments": c["comments"]})
    return out


# ---- relationships (picard/mbjson.py _relations_to_metadata) --------------------------
ARTIST_REL_TYPES = {
    "arranger": "arranger", "audio": "engineer", "chorus master": "performer:chorus master",
    "composer": "composer", "concertmaster": "performer:concertmaster", "conductor": "conductor",
    "engineer": "engineer", "instrument arranger": "arranger", "librettist": "lyricist",
    "live sound": "engineer", "lyricist": "lyricist", "mix-DJ": "djmixer", "mix": "mixer",
    "orchestrator": "arranger", "performing orchestra": "performer:orchestra", "producer": "producer",
    "remixer": "remixer", "sound": "engineer", "audio director": "director", "video director": "director",
    "vocal arranger": "arranger", "writer": "writer",
}
_PREFIX_ATTRS = {"guest", "additional", "minor", "solo"}
_BLANK_SPECIAL = {"instrument": "instruments", "vocal": "vocals"}


def _add(m: dict, key: str, value):
    if value in (None, ""):
        return
    vals = m.setdefault(key, [])
    if value not in vals:
        vals.append(value)


def _parse_attributes(attrs, reltype, attr_credits) -> str:
    prefixes, nouns = [], []
    for attr in attrs:
        attr = attr_credits.get(attr, attr)
        (prefixes if attr in _PREFIX_ATTRS else nouns).append(attr)
    if len(nouns) > 1:
        result = "%s and %s" % (", ".join(nouns[:-1]), nouns[-1])
    elif nouns:
        result = nouns[0]
    else:
        result = _BLANK_SPECIAL.get(reltype, "")
    return " ".join([" ".join(prefixes), result]).strip()


def _rel_artist(rel, m, s, instrumental, per_medium):
    artist = rel.get("artist") or {}
    if not artist.get("name"):
        return
    name, sort = _translate_artist(artist, s, rel.get("target-credit"))
    if name == artist.get("name") and rel.get("target-credit"):
        credited = rel["target-credit"]
        if credited != artist["name"] and not should_standardize(s["standardize_artist_names"], credited, artist):
            name, sort = credited, _sort_from_aliases(artist, credited, s)
    reltype = rel.get("type") or ""
    attrs = tuple(rel.get("attributes") or ())
    if reltype in ("vocal", "instrument", "performer"):
        credits = rel.get("attribute-credits") or {} if (
            (reltype == "instrument" and not s["standardize_instruments"]) or
            (reltype == "vocal" and not s["standardize_vocals"])) else {}
        key = ("performer:" + _parse_attributes(attrs, reltype, credits)).rstrip(":")   # (Picard's "performer:" is "performer")
    elif reltype == "mix-DJ" and attrs:
        for attr in attrs:
            if attr.startswith("medium"):
                try:
                    _add(per_medium.setdefault(int(attr.split()[1]), {}), "djmixer", name)
                except (ValueError, IndexError):
                    pass
        return
    elif reltype in ARTIST_REL_TYPES:
        key = ARTIST_REL_TYPES[reltype]
    else:
        return
    if instrumental and key == "lyricist":
        return
    _add(m, key, name)
    if key == "composer":
        _add(m, "composersort", sort)
        _add(m, "musicbrainz_composerid", artist.get("id"))
    elif key == "lyricist":
        _add(m, "~lyricistsort", sort)
    elif key == "writer":
        _add(m, "~writersort", sort)


def _work(work, m, s, instrumental, per_medium):
    _add(m, "musicbrainz_workid", work.get("id"))
    if instrumental:
        _add(m, "language", "zxx")
    elif work.get("languages"):
        for lang in work["languages"]:
            _add(m, "language", lang)
    elif work.get("language"):
        _add(m, "language", work["language"])
    full = s.get("classical") and not s.get("~works_capped")   # (past CLS-3's cap: CLS-1, track by track)
    if full:
        _classical_work(work, m, s, instrumental, per_medium)
    elif work.get("title"):
        _add(m, "work", work["title"])
    if "disambiguation" in work:
        _add(m, "~workcomment", work["disambiguation"])
    if work.get("relations"):
        relations(work["relations"], m, s, instrumental, per_medium, entity="work")
        if s.get("classical"):
            _work_credits_from_parents(work, m, s, instrumental, per_medium)
        if not full:
            _movement(work, m)
    for iswc in work.get("iswcs") or []:
        if iswc:
            m.setdefault("~iswc", []).append(iswc)


_MOVEMENT_NO = re.compile(r"^\s*(?:[IVXLCDM]+|\d+)\s*[.:)-]\s+")


def _movement(work, m):
    """CLS-1: a work that MusicBrainz lists as a part of another (its backward "parts"
    relation, with the part's ordering-key) is that work's movement: movement (the name,
    the parent's title and the movement's number taken off: "Symphony No. 5: I. Allegro con
    brio" -> "Allegro con brio"), movementnumber (the ordering-key) and, when the parent work
    lists its parts, movementtotal. The first such relation only; nothing when none is given."""
    if "movementnumber" in m:
        return
    for rel in work.get("relations") or []:
        if rel.get("target-type") != "work" or rel.get("type") != "parts" or \
                rel.get("direction") != "backward" or not isinstance(rel.get("work"), dict):
            continue
        key = rel.get("ordering-key")
        if not isinstance(key, int) or isinstance(key, bool) or key < 1:
            continue
        parent = rel["work"]
        name, ptitle = str(work.get("title") or "").strip(), str(parent.get("title") or "").strip()
        if ptitle and name.casefold().startswith(ptitle.casefold()):
            rest = name[len(ptitle):].lstrip()
            if rest[:1] in (":", ",", "-", "–", "/"):
                name = rest[1:].strip()
        name = _MOVEMENT_NO.sub("", name, count=1).strip() or name
        if name:
            m["movement"] = [name]
        m["movementnumber"] = [str(key)]
        parts = [r for r in parent.get("relations") or [] if r.get("type") == "parts" and
                 r.get("target-type") == "work" and r.get("direction") == "forward"]
        if parts:
            m["movementtotal"] = [str(max(len(parts), key))]
        return


def _work_chain(work, s) -> list:
    """CLS-3: the works WORK is a part of, nearest first (a number's act, then the opera), as
    the release's work lookups give them (settings "~works": classical.work_lookups); a parent
    not looked up ends the chain with the little the relationship names (its ID and title)."""
    import classical
    works, chain, seen, cur = s.get("~works") or {}, [], {work.get("id")}, work
    while len(chain) < classical.MAX_DEPTH:
        link = classical.parent_link(cur)
        if not link or link["work"]["id"] in seen:
            break
        pid = link["work"]["id"]
        node = works.get(pid) or link["work"]
        chain.append((node, link))
        seen.add(pid)
        if pid not in works:
            break
        cur = node
    return chain


def _composed(work) -> str:
    """The year the work was composed, as its composer relationship dates it ("1841"); "" when
    MusicBrainz gives no date."""
    for r in work.get("relations") or ():
        if isinstance(r, dict) and r.get("type") == "composer" and r.get("target-type") == "artist":
            begin, end = str(r.get("begin") or "")[:4], str(r.get("end") or "")[:4]
            if begin.isdigit() and end.isdigit() and end != begin:
                return f"{begin}-{end}"          # ("1717-1723": composed over several years)
            year = begin if begin.isdigit() else end
            if year.isdigit():
                return year
    return ""


def _classical_work(work, m, s, instrumental, per_medium):
    """CLS-4: a classical recording's work. Work is the top work (the symphony, the opera -
    never the movement), with the years its composer relationship dates it in ("Symphony no. 4
    in D minor, op. 120 (1841)", "(1717-1723)"; none when MusicBrainz gives none), and where
    the movement's own parent is below it, that parent after "::" ("Six Suites for
    Unaccompanied Cello (1717-1723):: Suite no. 1 ...", "Die Zauberflöte, K. 620 (1791):: Akt
    I"), as Classical Extras wrote it in your files; a part of a work is its
    movement: Movement Name the part's title as MusicBrainz has it less its parent's title in
    front, its numeral kept ("I. Andante con moto - Allegro di molto"), Movement its place
    among the parent's parts (the ordering-key), Movement Total the parent's parts, Show
    Movement 1."""
    chain = _work_chain(work, s)
    top = chain[-1][0] if chain else work
    title = str(top.get("title") or "").strip()
    if title:
        year = _composed(top)
        whole = f"{title} ({year})" if year and not title.endswith(f"({year})") else title
        if len(chain) >= 2:
            # (the movement's own parent below the top work - Suite no. 1 of the Six Suites, an
            # opera's act - follows it: the movements numbered together share one Work)
            mid = str(chain[0][0].get("title") or "").strip()
            if mid.casefold().startswith(title.casefold()):
                mid = mid[len(title):].lstrip(" :,-–/.").strip()
            if mid:
                whole = f"{whole}:: {mid}"
        _add(m, "work", whole)
    if not chain or "movementnumber" in m or "movement" in m:
        return
    parent, link = chain[0]
    name = str(work.get("title") or "").strip()
    for ptitle in dict.fromkeys([str(parent.get("title") or "").strip(), title]):
        if ptitle and name.casefold().startswith(ptitle.casefold()):
            rest = name[len(ptitle):].lstrip()
            if rest[:1] in (":", ",", "-", "–", "/", "."):
                name = rest[1:].strip() or name
                break
    if name:
        m["movement"] = [name]
        m["showmovement"] = ["1"]
    parts = [r for r in parent.get("relations") or [] if isinstance(r, dict) and r.get("type") == "parts" and
             r.get("target-type") == "work" and r.get("direction") == "forward"]
    key = link.get("ordering-key")
    if not isinstance(key, int) or isinstance(key, bool) or key < 1:
        key = next((r.get("ordering-key") for r in parts if (r.get("work") or {}).get("id") == work.get("id")), None)
    if isinstance(key, int) and not isinstance(key, bool) and key >= 1:
        m["movementnumber"] = [str(key)]
        if parts:
            m["movementtotal"] = [str(max(len(parts), key))]


_BARE_NUMERAL = re.compile(r"^(?:[IVXLC]+|\d+)\.?$")


def _named_movement(d):
    """CLS-4: a part MusicBrainz names by its numeral alone ("Concerto for Choir: I.") takes its
    name from the track's title, where that title holds the numeral after a colon and more
    ("Konzert für Chor: I. О Повелитель сущего всего" -> "I. О Повелитель сущего всего")."""
    mv = str((d.get("movement") or [""])[0]).strip()
    if not mv or not _BARE_NUMERAL.match(mv):
        return
    num = mv.rstrip(".")
    title = str((d.get("title") or [""])[0])
    hit = re.search(r":\s+(" + re.escape(num) + r"[.:)]?\s+\S.*)$", title)
    if hit:
        d["movement"] = [hit.group(1).strip()]


_WORK_CREDITS = ("composer", "lyricist", "writer")


def _work_credits_from_parents(work, m, s, instrumental, per_medium):
    """CLS-4: a part whose own work names no composer (lyricist, writer) takes its nearest
    parent work's: MusicBrainz often holds a movement's composer on the whole work only."""
    for node, _link in _work_chain(work, s):
        need = [k for k in _WORK_CREDITS if not m.get(k)]
        if not need:
            return
        got = {}
        for r in node.get("relations") or ():
            if isinstance(r, dict) and r.get("target-type") == "artist":
                _rel_artist(r, got, s, instrumental, per_medium)
        for k in need:
            if got.get(k):
                for x in got[k]:
                    _add(m, k, x)
                extra = {"composer": ("composersort", "musicbrainz_composerid"), "lyricist": ("~lyricistsort",),
                         "writer": ("~writersort",)}[k]
                for e in extra:
                    for x in got.get(e) or ():
                        _add(m, e, x)


_PERFORMS = {"instrument": 0, "vocal": 0, "performer": 0, "performing orchestra": 1, "conductor": 2}


_ENSEMBLE_TYPES = {"group", "orchestra"}


def _members(a) -> set:
    """The member IDs MusicBrainz lists for an ensemble ("member of band", where the lookup
    carries the ensemble's relationships)."""
    return {(r.get("artist") or {}).get("id") for r in a.get("relations") or ()
            if isinstance(r, dict) and r.get("type") == "member of band" and r.get("direction") == "backward"} - {None}


def _performers(rels, s) -> list:
    """CLS-4: (name, sort name, artist ID) of who performs, from relationships: the soloists
    (instrument, vocal, performer - a person), then orchestras, ensembles (MusicBrainz's
    group and orchestra types) and choirs (choir vocals, the choir type), then conductors. A
    player is left out only when the ensemble's node carries its members ("member of band")
    and names them - a release lookup does not carry them, so players credited beside an
    ensemble are listed beside it then; nothing more is looked up for this. A soloist beside
    an orchestra or an ensemble (a concerto's) always stays."""
    found, members = [], set()
    for r in rels or ():
        a = r.get("artist") if isinstance(r, dict) and r.get("target-type") == "artist" else None
        if not isinstance(a, dict) or not a.get("name") or r.get("type") not in _PERFORMS:
            continue
        rank = _PERFORMS[r["type"]]
        kind = str(a.get("type") or "").casefold()
        if r["type"] == "vocal" and (kind == "choir" or any("choir" in str(x) or "chorus" in str(x)
                                                            for x in r.get("attributes") or ())):
            rank = 1
        if rank == 0 and kind in _ENSEMBLE_TYPES | {"choir"}:
            rank = 1
        if rank == 1:
            members |= _members(a)
        name, sort = _translate_artist(a, s, r.get("target-credit"))
        if name == a.get("name") and r.get("target-credit") and r["target-credit"] != a["name"] and \
                not should_standardize(s["standardize_artist_names"], r["target-credit"], a):
            name, sort = r["target-credit"], _sort_from_aliases(a, r["target-credit"], s)
        if any((a.get("id") and a.get("id") == f[3]) or _fold_name(name) == _fold_name(f[1]) for f in found):
            continue
        found.append((rank, name, sort, a.get("id") or ""))
    found = [f for f in found if not (f[0] == 0 and f[3] and f[3] in members)]
    return [(n, so, i) for _r, n, so, i in sorted(found, key=lambda f: f[0])]


def _composer_performs_it(rec, r_ac, rel, composers) -> bool:
    """CLS-4: an artist of the release's credit composed this track and performs this recording
    (its recording credit, or a performer or conductor relationship of it)."""
    credited = {(c.get("artist") or {}).get("id") for c in (rel or {}).get("artist-credit") or ()
                if isinstance(c, dict)} - {None, ""}
    mine = credited & composers
    if not mine:
        return False
    plays = {(c.get("artist") or {}).get("id") for c in r_ac or () if isinstance(c, dict)}
    plays |= {(r.get("artist") or {}).get("id") for r in rec.get("relations") or ()
              if isinstance(r, dict) and r.get("target-type") == "artist" and r.get("type") in _PERFORMS}
    return bool(mine & plays)


def _classical_artist(d, rec, r_ac, rel, s):
    """CLS-4 (D1): a classical track's Artist is who performs it, never its composer alone -
    MusicBrainz's classical style credits the composer on the track. Where the track's credit
    names only composers of the track: the recording's credit (MusicBrainz's performers), else
    the performer, orchestra and conductor relationships (the recording's, else the
    release's); with none of them the track's credit stays."""
    composers = set(d.get("musicbrainz_composerid") or []) | {_fold_name(x) for x in d.get("composer") or []}
    if not composers:
        return

    def composers_only(ids, names):
        if not names:
            return False
        if len(ids) == len(names):
            return all(i in composers or _fold_name(n) in composers for i, n in zip(ids, names))
        return all(_fold_name(n) in composers for n in names)
    if not composers_only(d.get("musicbrainz_artistid") or [], d.get("artists") or []):
        return
    if s.get("classical_genre_only") and _composer_performs_it(rec, r_ac, rel, composers):
        return                    # (a film score's composer conducting it: his credit stays)
    if r_ac:
        # (a recording credited "Composer; performers" too: its performers - the composers
        # leading it left out, "Johann Sebastian Bach; Glenn Gould" -> "Glenn Gould")
        lead = 0
        for c in r_ac:
            a = c.get("artist") if isinstance(c, dict) else None
            if not isinstance(a, dict) or not (a.get("id") in composers or _fold_name(c.get("name") or a.get("name")) in composers):
                break
            lead += 1
        if 0 < lead < len(r_ac) and ";" in str(r_ac[lead - 1].get("joinphrase") or ""):
            r_ac = r_ac[lead:]
        rc = _credit_tags(r_ac, s, release=False)
        if rc.get("artists") and not composers_only(rc.get("musicbrainz_artistid") or [], rc["artists"]):
            for k in ("artist", "artistsort", "artists", "musicbrainz_artistid", "~artists_sort",
                      "~artists_countries", "~artists_comments", "~artistcomment"):
                if k in rc:
                    d[k] = list(rc[k])
            return
    people = _performers(rec.get("relations"), s) or _performers((rel or {}).get("relations"), s)
    if not people:
        return
    d["artist"] = [", ".join(n for n, _so, _i in people)]
    d["artistsort"] = [", ".join(so or n for n, so, _i in people)]
    d["artists"] = [n for n, _so, _i in people]
    d["~artists_sort"] = [so or n for n, so, _i in people]
    d["musicbrainz_artistid"] = [i for _n, _so, i in people if i]
    for k in ("~artists_countries", "~artists_comments", "~artistcomment"):
        d.pop(k, None)


_AMAZON = re.compile(r"^https?://(?:www.)?(?P<host>.*?)(?::[0-9]+)?/.*/(?P<asin>[0-9B][0-9A-Z]{9})(?:[^0-9A-Z]|$)")


def relations(rels, m: dict, settings=None, instrumental=False, per_medium=None, entity=None) -> dict:
    """Add the tags of a relationship list to m. Returns {medium number: tags} for credits
    on one medium only (a DJ mix of disc 2)."""
    s = _settings(settings)
    per_medium = {} if per_medium is None else per_medium
    series_cleared = False
    for rel in rels or []:
        target = rel.get("target-type")
        if target == "artist":
            _rel_artist(rel, m, s, instrumental, per_medium)
        elif target == "work" and rel.get("type") == "performance" and rel.get("work"):
            attrs = tuple(rel.get("attributes") or ())
            for a in attrs:
                _add(m, "~performance_attributes", a)
            _work(rel["work"], m, s, "instrumental" in attrs, per_medium)
        elif target == "series" and rel.get("type") == "part of" and rel.get("series"):
            pre = f"~{entity}_" if entity else "~"
            if not series_cleared:            # (once per list: picard's metadata_was_cleared)
                for x in ("series", "seriesid", "seriescomment", "seriesnumber"):
                    m.pop(pre + x, None)
                series_cleared = True
            sr = rel["series"]
            for x, v in (("series", sr.get("name")), ("seriesid", sr.get("id")),
                         ("seriescomment", sr.get("disambiguation")),
                         ("seriesnumber", (rel.get("attribute-values") or {}).get("number", ""))):
                if v or v == 0:
                    m.setdefault(pre + x, []).append(str(v))
        elif target == "label" and rel.get("type") == "broadcast" and "begin" in rel:
            m["~broadcast_date"] = [rel["begin"]]
        elif target == "url":
            res = (rel.get("url") or {}).get("resource") or ""
            if rel.get("type") == "amazon asin" and "asin" not in m:
                hit = _AMAZON.match(res)
                if hit:
                    m["asin"] = [hit.group("asin")]
            elif rel.get("type") == "license" and res:
                m.setdefault("license", []).append(res)
    return per_medium


# ---- the release ----------------------------------------------------------------------
def _asciipunct(v: str) -> str:
    import text_ascii
    return text_ascii.asciipunct(v)


def album_tags(rel, settings=None, per_medium=None) -> dict:
    s = _settings(settings)
    t = {}
    rg = rel.get("release-group") or {}
    # (release_group_to_metadata, then release_to_metadata: picard/album.py's order)
    if rg.get("id"):
        t["musicbrainz_releasegroupid"] = [rg["id"]]
    for k, name in (("disambiguation", "~releasegroupcomment"), ("first-release-date", "~releasegroup_firstreleasedate"),
                    ("title", "~releasegroup")):
        if rg.get(k):
            t[name] = [rg[k]]
    if rg.get("primary-type"):
        t["~primaryreleasetype"] = [str(rg["primary-type"]).lower()]
    for x in rg.get("secondary-types") or []:
        _add(t, "~secondaryreleasetype", str(x).lower())
    t["album"] = [rel.get("title", "")]
    if s["translate_album_titles"] and not skip_translation(rel.get("title"), s):
        alias = _localized_alias(rel.get("aliases"), s["translation_locales"])
        if alias:
            t["album"] = [alias[0]]
    ids = []
    if rel.get("artist-credit"):
        ct = _credit_tags(rel["artist-credit"], s, release=True)
        ids = ct["musicbrainz_albumartistid"]
        t.update(ct)
    t["musicbrainz_albumid"] = [rel["id"]]
    for k, name in (("annotation", "~releaseannotation"), ("disambiguation", "~releasecomment")):
        if rel.get(k):
            t[name] = [rel[k]]
    if rel.get("date"):
        t["date"] = [rel["date"]]
    if rg.get("first-release-date"):
        t["originaldate"] = [rg["first-release-date"]]
        t["originalyear"] = [rg["first-release-date"][:4]]
    countries = sorted(c for c in ((((ev.get("area") or {}).get("iso-3166-1-codes") or [None])[0])
                                   for ev in rel.get("release-events") or [] if isinstance(ev, dict)) if c)
    t["~releasecountries"] = countries
    pick = next((c for c in s["preferred_release_countries"] if c in countries), None)
    if pick or rel.get("country"):
        t["releasecountry"] = [pick or rel["country"]]
    if rel.get("status"):
        t["releasestatus"] = [str(rel["status"]).lower()]
    types = ([rg["primary-type"]] if rg.get("primary-type") else []) + list(rg.get("secondary-types") or [])
    if types:
        t["releasetype"] = list(dict.fromkeys(x.lower() for x in types))
    if rel.get("barcode"):
        t["barcode"] = [rel["barcode"]]
    if rel.get("asin"):
        t["asin"] = [rel["asin"]]
    labels = [li for li in rel.get("label-info") or [] if li]
    lnames = list(dict.fromkeys((li.get("label") or {}).get("name") for li in labels if (li.get("label") or {}).get("name")))
    # PRF-2: MusicBrainz's "[none]" says the release has no catalogue number - a placeholder, never
    # written as one (Lord Huron - Long Lost's digital release)
    catnos = list(dict.fromkeys(li["catalog-number"] for li in labels if li.get("catalog-number")
                                and str(li["catalog-number"]).strip().casefold() not in ("[none]", "none")))
    if lnames:
        t["label"] = lnames
    if catnos:
        t["catalognumber"] = catnos
    tr = rel.get("text-representation") or {}
    if tr.get("language"):
        t["~releaselanguage"] = [tr["language"]]
    if tr.get("script"):
        t["script"] = [tr["script"]]
    if s["release_ars"]:
        # the release group's first, then the release's (picard/album.py reads the release group
        # first); credits on one medium only (a DJ mix of disc 2) come from the release
        per_medium = {} if per_medium is None else per_medium
        relations(rg.get("relations"), t, s, per_medium={}, entity="releasegroup")
        relations(rel.get("relations"), t, s, per_medium=per_medium, entity="release")
    if VARIOUS_ARTISTS_ID in ids[:1] and len(ids) == 1:
        t["albumartist"] = t["albumartistsort"] = [s["va_name"]]
    return _kept(t)


def _kept(m: dict) -> dict:
    """As Picard's Metadata keeps values: a single empty value is no value; several are kept."""
    return {k: v for k, v in m.items() if v and (len(v) > 1 or v[0] not in ("", None))}


def format_time(ms) -> str:
    """picard/util format_time: "m:ss", or "h:mm:ss" from an hour."""
    secs = round(float(ms) / 1000)
    if secs < 3600:
        return "%d:%02d" % divmod(secs, 60)
    h, rest = divmod(secs, 3600)
    return "%d:%02d:%02d" % ((h,) + divmod(rest, 60))


def recording_tags(rec: dict, settings=None, title=None) -> dict:
    """The tags of a recording (picard/mbjson.py recording_to_metadata): its artist credit,
    relationships (with track_ars), ISRCs and title - the track's title (title) when given."""
    s = _settings(settings)
    m = {}
    if rec.get("id"):
        m["musicbrainz_recordingid"] = [rec["id"]]
    for k, name in (("disambiguation", "~recordingcomment"), ("first-release-date", "~recording_firstreleasedate")):
        if rec.get(k):
            m[name] = [rec[k]]
    if rec.get("artist-credit"):
        m.update(_credit_tags(rec["artist-credit"], s, release=False))
    if rec.get("relations"):
        relations(rec["relations"], m, s, entity="recording")
    if rec.get("isrcs"):
        m["isrc"] = list(rec["isrcs"])
    if rec.get("video"):
        m["~video"] = ["1"]
    rtitle = rec.get("title")
    if s["translate_track_titles"]:
        alias = _localized_alias(rec.get("aliases"), s["translation_locales"])
        if alias:
            if not skip_translation(rtitle, s):
                rtitle = alias[0]
            title = alias[0] if title and not skip_translation(title, s) else title
    m["title"] = [title or rtitle or ""]
    if rtitle:
        m["~recordingtitle"] = [rtitle]
    if rec.get("length"):
        m["~length"] = [format_time(rec["length"])]
    return _kept(m)


def track_tags(t: dict, settings=None) -> dict:
    """The tags of a release's track (picard/mbjson.py track_to_metadata): its recording's,
    then the track's own title, position, ID and artist credit."""
    s = _settings(settings)
    m = recording_tags(t.get("recording") or {}, s, t.get("title"))
    if t.get("id"):
        m["musicbrainz_trackid"] = [t["id"]]
    if t.get("number") or t.get("number") == 0:
        m["~musicbrainz_tracknumber"] = [str(t["number"])]
    if t.get("position") is not None and t.get("position") != "":
        m["tracknumber"] = [str(t["position"])]
    if t.get("length"):
        m["~length"] = [format_time(t["length"])]
    if t.get("artist-credit"):
        m.update(_credit_tags(t["artist-credit"], s, release=False))
    return _kept(m)


def _artist_nodes(ac) -> dict:
    return {c["artist"]["id"]: c["artist"] for c in ac or []
            if isinstance(c, dict) and isinstance(c.get("artist"), dict) and c["artist"].get("id")}


def _with_nodes(ac, nodes: dict):
    """The artist credit with its artists' nodes taken from nodes where the IDs match."""
    if not ac or not nodes:
        return ac
    out = []
    for c in ac:
        if isinstance(c, dict) and isinstance(c.get("artist"), dict) and c["artist"].get("id") in nodes:
            c = dict(c, artist=nodes[c["artist"]["id"]])
        out.append(c)
    return out


# ---- genres (picard/track.py _convert_folksonomy_tags_to_genre) -----------------------
def _counts(node, s):
    from collections import Counter
    c = Counter()
    for g in (node or {}).get("tags" if s["folksonomy_tags"] else "genres") or []:
        if isinstance(g, dict) and g.get("name"):
            c[g["name"]] += int(g.get("count") or 0)
    return c


def genres(track_nodes, rel, s, artist_nodes=()) -> list:
    """The GENRE values Picard writes for one track: the recording's, the release's and the
    release group's genres (or folksonomy tags) together - else, with "use album artist
    genres", the artists' - filtered, at least min_genre_usage % of the top one, the
    max_genres most used, title-cased and sorted (joined when asked)."""
    import text_util
    if not s["use_genres"] or s["only_my_genres"]:
        return []
    c = _counts(track_nodes, s) + _counts(rel, s) + _counts(rel.get("release-group"), s)
    if not c and s["artists_genres"]:
        for a in artist_nodes:
            c += _counts(a, s)
    limit = s["max_genres"]
    if limit is not None and limit < 1:
        return []
    c = +c
    if not c:
        return []
    c = text_util.TagGenreFilter(s["genres_filter"] or "").filter(c, minusage=s["min_genre_usage"])
    top = sorted(c.items(), key=lambda x: (-x[1], x[0]))[:limit]
    out = sorted(text_util.titlecase(name) for name, _n in top)
    return [s["join_genres"].join(out)] if s["join_genres"] and out else out


def audio_media(rel):
    return [m for m in rel.get("media") or [] if str(m.get("format") or "").lower() not in VIDEO_FORMATS]


_TRACK_SETS = {"title", "artist", "artistsort", "artists", "musicbrainz_artistid", "tracknumber",
               "musicbrainz_recordingid", "musicbrainz_trackid", "isrc", "~artists_sort", "~artists_countries",
               "~artists_comments", "~artistcomment", "~recordingcomment", "~recording_firstreleasedate",
               "~recordingtitle", "~video", "~length", "~musicbrainz_tracknumber"}
DATA_TRACK_TITLE, SILENCE_TRACK_TITLE = "[data track]", "[silence]"


def _audio_ids(rel, media=None, without=None) -> set:
    """id() of the media whose tracks are the album's audio files: every one but a video
    format's, and those at the positions in media (a DVD's or Blu-ray's audio, ripped as one
    version of the album: engine version folders)."""
    out = {id(m) for m in audio_media(rel)}
    if media:
        want = {int(x) for x in media}
        out |= {id(m) for disc, m in enumerate(rel.get("media") or [], 1) if int(m.get("position") or disc) in want}
    if without:                 # MED-19: media not in your files (a vinyl record of a CD box)
        drop = {int(x) for x in without}
        out -= {id(m) for disc, m in enumerate(rel.get("media") or [], 1) if int(m.get("position") or disc) in drop}
    return out


def _layer_kind(fmt) -> tuple:
    """MED-22: (family, layer) of a medium that is one layer of a hybrid SACD or one area of an
    SACD: family the format's name before its parentheses ("hybrid sacd", "sacd", "shm-sacd"),
    layer "cd" ("Hybrid SACD (CD layer)"), "stereo" / "multichannel" ("... (SACD layer, 2
    channels)", "SACD (multichannel)") or "sacd" (an SACD layer naming no channels); ("", "")
    for any other medium (a plain CD, a DVD, an SACD naming no layer or area)."""
    import match_core as mc
    f = str(fmt or "").casefold().strip()
    if "sacd" not in f or "(" not in f:
        return "", ""
    family = f.split("(")[0].strip()
    if mc.medium_type(fmt) == "cd":
        return (family, "cd") if re.search(r"(?<!sa)cd layer", f) else ("", "")
    lay = mc.medium_layout(fmt)
    if lay:
        return family, lay
    return (family, "sacd") if re.search(r"sacd layer", f) else ("", "")


def layer_label(fmt) -> str:
    """MED-22c: the folder label of an SACD layer's copy filed beside its disc's CD layer:
    "SACD Stereo" ("... (SACD layer, 2 channels)"), "SACD Multichannel", "SACD" (an SACD layer
    or area naming no channels); "" for a CD layer and any other medium."""
    kind = _layer_kind(fmt)[1]
    return {"stereo": "SACD Stereo", "multichannel": "SACD Multichannel", "sacd": "SACD"}.get(kind, "")


def _layer_count(m) -> int:
    try:
        return len(m.get("tracks") or ()) or int(m.get("track-count") or 0)
    except (TypeError, ValueError):
        return 0


# MED-22e: a multichannel layer's mix mark closing a track title ("Streetlife Serenader (4.0 mix)",
# "[5.1 Surround Mix]", "(quad mix)", "(Quadraphonic)", "(multichannel mix)"), left out when a disc's
# layers' titles are compared - never written so. A channel count only with "mix"; never "(Mono
# Version)", "(Stereo Mix)", "(2.0)", "(Surround)": versions of their own
_MIX_MARK = re.compile(
    r"\s*[(\[]\s*(?:\d\.\d\s+(?:surround\s+)?mix|quad(?:raphonic)?(?:\s+mix)?|(?:multi-?channel|surround)\s+mix)"
    r"\s*[)\]]\s*$", re.I)


def _layer_titles(m, marks=True) -> list:
    import match_core as mc
    return [mc.fold(_MIX_MARK.sub("", str(t.get("title") or "")) if marks else t.get("title"))
            for t in m.get("tracks") or ()]


def layer_groups(rel) -> list:
    """MED-22: the release's media as physical discs: [[medium, ...], ...] in order. The layers
    of one hybrid SACD that MusicBrainz lists as media of their own ("Hybrid SACD (CD layer)",
    then "Hybrid SACD (SACD layer, 2 channels)" and "... multichannel)", the same tracks on
    each) are one disc; so are an SACD's stereo and multichannel areas listed apart. A layer
    joins the disc listed right before it only when it is of the same kind of disc (a hybrid
    SACD's layer a hybrid's, a plain SACD's area a plain SACD's), that disc holds no layer of
    its kind yet, and it lists as many tracks with the same titles - or (MED-22b) it and that
    disc are a CD layer and an SACD layer, the CD layer's titles the SACD layer's followed by
    bonus tracks, up to as many again. Where the lookup carried no tracks (inc=discids+media)
    only the counts can be compared: then only a CD layer followed by its SACD layers (as many
    tracks, or fewer down to half) joins, and only when every layer of the release is in such a disc
    (CD layer, SACD layer, CD layer, SACD layer - never CD, CD, SACD, SACD). Any other medium
    is a disc of its own."""
    media = rel.get("media") or []
    counted = not all(m.get("tracks") for m in media if _layer_kind(m.get("format"))[1])
    groups, loose = _group_layers(media, counted, bonus=True, marks=True)
    if (counted or loose) and _layer_astray(groups):
        # (a layer left without its disc: the layers' order is not the discs' - joined only
        # as their own titles or counts say, MED-22b; with counts alone nothing joined)
        groups = [[x] for g in groups for x in g] if counted else _group_layers(media, False, bonus=False,
                                                                                 marks=False)[0]
    return [[m for m, _f, _k in g] for g in groups]


def _group_layers(media, counted, bonus, marks=False):
    """MED-22: layer_groups's grouping, as [[(medium, family, kind), ...], ...], and whether a
    layer joined on bonus tracks (MED-22b: its count other than its disc's CD layer's) or on
    titles the same only without their mix marks (MED-22e, MARKS: its titles' "(4.0 mix)" left
    out) - such a join is checked as MED-22b's are (_layer_astray)."""
    groups, loose = [], False
    for m in media:
        family, kind = _layer_kind(m.get("format"))
        last = groups[-1] if groups else None
        head = last[0] if last else None
        join = bool(kind and head and head[2] and head[1] == family and
                    kind not in {k for _m, _f, k in last} and
                    _layer_count(m) and _layer_count(head[0]))
        # (an SACD layer agrees with the disc's other SACD layer as MED-22 asks: the same
        # titles, or with counts alone as many tracks)
        twin = next((x for x, _f, k in (last or ()) if k and k != "cd"), None) if join and kind != "cd" else None
        if join and counted:
            same = _layer_count(head[0]) == _layer_count(m)
            # (MED-22b: the CD layer may count bonus tracks of its own - up to as many again)
            join = head[2] == "cd" and kind != "cd" and (same or bonus and _layer_count(head[0]) > _layer_count(m)
                                                         and _layer_count(m) * 2 >= _layer_count(head[0]))
            join = join and (twin is None or _layer_count(twin) == _layer_count(m))
        elif join:
            # MED-22b: the same titles - or a CD layer's bonus tracks after its SACD layers' own
            # (Billy Joel - Streetlife Serenade 50th, SICP 10157: CD layer 14 tracks, its SACD
            # layers the first 10), the shorter list at least half the longer
            a, b = _layer_titles(m, marks), _layer_titles(head[0], marks)
            n = min(len(a), len(b))
            same = a == b and _layer_titles(m, False) == _layer_titles(head[0], False)
            marked = a == b and not same
            join = same or marked or (bonus and "cd" in (kind, head[2]) and n * 2 >= max(len(a), len(b))
                                      and a[:n] == b[:n] and (len(a) > n) == (kind == "cd"))
            join = join and (twin is None or _layer_titles(twin, marks) == a)
        if join:
            loose = loose or not same
            last.append((m, family, kind))
        else:
            groups.append([(m, family, kind)])
    return groups, loose


def _layer_astray(groups) -> bool:
    """MED-22: a CD layer alone, or an SACD layer heading a disc of a kind that has CD layers,
    where some layers joined."""
    with_cd = {f for g in groups for _m, f, k in g if k == "cd"}
    return any(len(g) > 1 for g in groups) and any(
        (g[0][2] == "cd" and len(g) < 2) or (g[0][2] and g[0][2] != "cd" and g[0][1] in with_cd) for g in groups)


def _pick_layer(g, prefer):
    kinds = [_layer_kind(m.get("format"))[1] for m in g]
    if prefer == "cd" and "cd" in kinds:
        return g[kinds.index("cd")]
    if prefer in kinds and prefer != "cd":
        return g[kinds.index(prefer)]
    sacd = [m for m, k in zip(g, kinds) if k in ("stereo", "multichannel", "sacd")]
    return sacd[0] if sacd and prefer != "cd" else g[0]


def one_layer(rel, prefer="cd"):
    """MED-22: the release with one medium per physical disc (layer_groups): of a hybrid SACD's
    layers, the CD layer (prefer "cd"), or the SACD layer of the channel layout preferred
    ("stereo", "multichannel"; else its first SACD layer); every other medium as it is. PREFER
    is one layer for every disc, or {disc: layer} (the discs as numbered here, 1..n; a disc it
    does not name: "cd"). The media kept are numbered 1..n in order, as the discs are
    ("~layer_position": the medium's own position on the release). REL itself (no copy) when
    no disc is listed as two layers or more. Billy Joel - Greatest Hits Vol. I & II (MFSL, 2
    hybrid SACDs listed as 4 media): a rip of its CD layers is discs 1 and 2 of 2, not 1 and 3
    of 4."""
    groups = layer_groups(rel)
    if not any(len(g) > 1 for g in groups):
        return rel
    at = {id(m): m.get("position") or k for k, m in enumerate(rel.get("media") or [], 1)}
    media = []
    for disc, g in enumerate(groups, 1):
        want = (prefer.get(disc) or "cd") if isinstance(prefer, dict) else prefer
        pick = _pick_layer(g, want)
        media.append(dict(pick, position=disc, **{"~layer_position": at[id(pick)]}))
    return dict(rel, media=media)


def disc_total(rel, media=None, uncounted=None) -> int:
    """MED-17 (decided 2026-11-14): the disc total of a rip of the release's audio discs. A box
    of CDs with video discs (DVD-Video, Blu-ray, VHS: VIDEO_FORMATS), ripped as its CDs, counts
    only its audio discs: 3 CDs + a DVD-Video is "1 of 3", not the medium count 4. Each CD keeps
    its own number (its medium position, as Picard numbers it), so only the video discs after
    the last audio one drop out of the count: a DVD before or between the CDs stays counted
    (CD, DVD, CD: discs 1 and 3 of 3), and no disc number is ever more than the total. All
    media count where the rip holds a video disc's audio (MEDIA names one: a version folder of
    its mix), where no medium is video, and where no medium is audio."""
    # MED-20: a download of the release (its "Digital Media": a bonus track's code) is no disc
    # of it; at the end of the release's audio discs and none of its tracks your files
    # (UNCOUNTED, engine._unheld_digital_media), it is left out of the count as a video disc
    # after the last audio one is (Helge Lien Trio - Guzuguzu: CD + Digital Media, a CD rip is
    # "1 of 1", not "1 of 2")
    return _disc_total(rel, media, uncounted)


def _disc_total(rel, media=None, uncounted=None) -> int:
    all_media = rel.get("media") or []
    total = len(all_media) or 1
    audio = _audio_ids(rel, media, uncounted)
    if len(audio) == len(all_media) or not audio:
        return total
    if media:
        want, plain = {int(x) for x in media}, {id(a) for a in audio_media(rel)}
        if any(id(m) not in plain and int(m.get("position") or disc) in want for disc, m in enumerate(all_media, 1)):
            return total                      # (a video disc's audio is yours: every disc counts)
    return max(int(m.get("position") or disc) for disc, m in enumerate(all_media, 1) if id(m) in audio)


def track_keys(rel, pregap=False, media=None) -> list:
    """(medium position, track index on it) of each entry release_tags(rel, pregap=pregap,
    media=media) gives, in its order (a pregap track's index is -1)."""
    audio, out = _audio_ids(rel, media), []
    for disc, m in enumerate(rel.get("media") or [], 1):
        if id(m) not in audio:
            continue
        pos = m.get("position") or disc
        if pregap and m.get("pregap") and not (m["pregap"].get("recording") or {}).get("video"):
            out.append((pos, -1))
        for k, t in enumerate(m.get("tracks") or []):
            if not (t.get("recording") or {}).get("video"):
                out.append((pos, k))
    return out


def release_tags(rel, settings=None, pregap=False, media=None, without=None, uncounted=None) -> list[dict]:
    """pregap=True: a medium's hidden track before track 1 (its "pregap", numbered 0) is one
    of the album's audio files too (a rip that has it as a file numbered 0), first on its
    disc, as Picard lists it. media: positions of video-format media whose tracks are audio
    files too (a DVD's or Blu-ray's mix ripped as a version of the album; _audio_ids)."""
    s = _settings(settings)
    per_medium = {}
    common = album_tags(rel, s, per_medium)
    va = common.get("musicbrainz_albumartistid") == [VARIOUS_ARTISTS_ID]
    # the release's artist nodes carry what the tracks' may not (their aliases): copied to
    # wherever the artist IDs match, as Picard does (album.py _copy_artist_nodes)
    release_artists = _artist_nodes(rel.get("artist-credit"))
    # numbered as Picard numbers them: the medium's own position among all media (a CD + DVD +
    # CD release's second CD is disc 3 of 3), its own track count, every track counted in
    # %_absolutetracknumber% - only the audio tracks are written (the n-th entry is the
    # album's n-th audio file). MED-17: the total counts the audio discs, the video discs after
    # the last of them left out (3 CDs + a DVD-Video: of 3, not of 4; disc_total)
    all_media = rel.get("media") or []
    total_discs = disc_total(rel, media, uncounted)
    audio = _audio_ids(rel, media, without)
    absolute, out, artists = 0, [], set()
    for disc, m in enumerate(all_media, 1):
        loaded = ([("pregap", m["pregap"])] if m.get("pregap") else []) + \
            [("track", t) for t in m.get("tracks") or []] + [("data", t) for t in m.get("data-tracks") or []]
        for kind, t in loaded:
            absolute += 1
            rec = t.get("recording") or {}
            t_ac = _with_nodes(t.get("artist-credit"), release_artists)
            r_ac = _with_nodes(_with_nodes(rec.get("artist-credit"), release_artists), _artist_nodes(t_ac))
            tt = track_tags(dict(t, **{"artist-credit": t_ac, "recording": dict(rec, **{"artist-credit": r_ac})}), s)
            # (Picard counts the artist as Track._customize_metadata leaves it: the Various
            # Artists name, punctuation converted)
            who = (tt.get("artist") or common.get("albumartist") or [""])[0]
            if (tt.get("musicbrainz_artistid") or []) == [VARIOUS_ARTISTS_ID]:
                who = s["va_name"]
            artists.add(_asciipunct(who) if s["convert_punctuation"] and isinstance(who, str) else who)
            if (kind != "track" and not (pregap and kind == "pregap")) or id(m) not in audio or rec.get("video"):
                continue                      # (a pregap, data or video track: no audio file of the album's)
            d = {k: list(v) for k, v in common.items()}
            for k, v in (per_medium.get(m.get("~layer_position") or m.get("position") or disc) or {}).items():
                for x in v:
                    _add(d, k, x)
            for k, v in tt.items():
                if k in _TRACK_SETS:
                    d[k] = v
                elif k == "license":                  # (Picard adds the recording's beside the release's,
                    d.setdefault(k, []).extend(v)     # the same one twice too)
                else:
                    for x in v:
                        _add(d, k, x)
            d.setdefault("artist", common.get("albumartist", [""]))
            d.setdefault("artistsort", common.get("albumartistsort", [""]))
            d.setdefault("artists", common.get("albumartists", []))
            d.setdefault("musicbrainz_artistid", common.get("musicbrainz_albumartistid", []))
            if not d.get("tracknumber"):
                d["tracknumber"] = [str(len([x for x in out if x["discnumber"] == [str(m.get("position") or disc)]]) + 1)]
            count = m.get("track-count")
            count = (int(count) + (1 if m.get("pregap") else 0)) if isinstance(count, int) else \
                len(m.get("tracks") or [])
            d.update({"totaltracks": [str(count)], "discnumber": [str(m.get("position") or disc)],
                      "totaldiscs": [str(total_discs)], "~absolutetracknumber": [str(absolute)]})
            if m.get("pregap"):
                d["~discpregap"] = ["1"]
            if s["use_genres"]:
                # (a compilation: the recording's artists, as Picard takes them - not the track's credit)
                who = [c["artist"] for c in (r_ac or []) if isinstance(c, dict) and c.get("artist")] \
                    if va else list(release_artists.values())
                g = genres(rec, rel, s, who)
                if g:
                    d["genre"] = g
            if s.get("classical"):
                _classical_artist(d, rec, r_ac, rel, s)          # CLS-4: the performers (a compilation's too)
            if s.get("classical"):
                _named_movement(d)
            if d["musicbrainz_artistid"] == [VARIOUS_ARTISTS_ID]:
                d["artist"] = d["artistsort"] = [s["va_name"]]
            if (d.get("title") or [""])[0] == DATA_TRACK_TITLE:
                d["~datatrack"] = ["1"]
            if (d.get("title") or [""])[0] == SILENCE_TRACK_TITLE:
                d["~silence"] = ["1"]
            if va:
                d["compilation"] = ["1"]
            else:
                d["~remove"] = ["compilation"]          # (Picard deletes it on any other release)
            if m.get("format"):
                d["media"] = [m["format"]]
            if m.get("title"):
                d["discsubtitle"] = [m["title"]]
            out.append(d)
    for d in out:
        d["~totalalbumtracks"] = [str(absolute)]
        if len(artists) > 1:
            d["~multiartist"] = ["1"]
    if s["convert_punctuation"]:
        out = [{k: [_asciipunct(x) if isinstance(x, str) and not k.startswith(("musicbrainz_", "~remove")) else x
                    for x in v] for k, v in d.items()} for d in out]
    return [_kept(d) for d in out]
