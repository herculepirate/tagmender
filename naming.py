"""naming.py - file and folder names from tags, with the full tagging script language.

A template gives the path of a file below the destination, without the extension;
"/" separates folders. Example (the "tagmender" preset):

    $join(%_albumartists_sorted%, & )/$if(%_year%,%_year% - )$words(%album%,5)/
    $if($gt(%totaldiscs%,1),Disc $num(%discnumber%,2)/$num(%discnumber%,1)$num(%tracknumber%,2),
    $num(%tracknumber%,2)).$initials($upper(%title%))

The script runs on the full engine (tagscript): every function of the language, as in
Picard, plus TagMender's $words(t,n) (the first n words). docs/SCRIPTING.md documents
the syntax and every function. TagMender's own variables:
  %_year%                    year of originaldate, else of date
  %_albumartists_sorted%     the album artists (ALBUMARTISTS tag), A to Z; else the album artist as written
  %_multiartist%             "1" when the release's tracks are by more than one artist
  %_edition%                 the edition: "<reissue year> <kind>" ("2019 Vinyl", "Vinyl", "2015 WEB",
                             "2014 CD"); empty for an original CD and when the media is unknown
  %_edition_kind%            the kind alone ("Vinyl", "WEB", "Tape"); empty for a CD
  %_riptag%                  VIN-3: a vinyl rip's ripper and catalogue number ("PBTHAL SRM-1-1184"),
                             in the folder's edition after ED-2's "1977 Vinyl Rip"; empty otherwise
  %_ripper%, %_rip_catalog%  its parts; %_rip_year% the year ripped, when known; %_rip_resolution%
                             the audio's own bits and kHz ("24-96": in no preset's folder name);
                             %_vinylrip% a vinyl rip's bracket with editions off ("Vinyl Rip ...")

Naming never changes tags: $set, $copy, $delete ... only change variables for the rest of
the name. An unknown function is an error when the template is checked, not a silent
empty string. A "/" inside a tag value becomes "_" (it would otherwise create a folder),
as in Picard; empty path parts are dropped.
"""
from __future__ import annotations

import re

PRESETS = {
    "tagmender": ("$join(%_albumartists_sorted%, & )/$if(%_year%,%_year% - )$words(%album%,5)/"
                  "$if($gt(%totaldiscs%,1),Disc $num(%discnumber%,2)/$num(%discnumber%,1)$num(%tracknumber%,2),"
                  "$num(%tracknumber%,2)).$initials($upper(%title%))"),
    # (Picard 3.0.2's default file naming script, picard/const/defaults.py)
    "standard": ("$if2(%albumartist%,%artist%)/$if(%albumartist%,%album%/,)"
                 "$if($gt(%totaldiscs%,1),$if($gt(%totaldiscs%,9),$num(%discnumber%,2),%discnumber%)-,)"
                 "$if($and(%albumartist%,%tracknumber%),$num(%tracknumber%,2) ,)$if(%_multiartist%,%artist% - ,)%title%"),
    "artist-album-track": ("$if2(%albumartist%,%artist%)/$if(%_year%,%_year% - )%album%/"
                           "$if($gt(%totaldiscs%,1),$num(%discnumber%,1)-)$num(%tracknumber%,2) - %title%"),
    "singleton": "$if2(%albumartist%,%artist%)/Singles/%artist% - %title%",
    "classical": ("$if2(%composer%,%albumartist%,%artist%)/$if(%_year%,%_year% - )%album%/"
                  "$if($gt(%totaldiscs%,1),$num(%discnumber%,1)-)$num(%tracknumber%,2) - %title%"),
    # file naming scripts shared by users of the other tagger, as it runs them (the edition part follows the
    # profile's "Separate editions in folder names")
    "all-music": '$noop( Folder artist: collaborators sorted A to Z, so "A & B" and "B & A" share one folder )\n$set(_folderartist,%albumartist%)\n$if($gt($lenmulti(%_albumartists%),1),$set(_folderartist,$join($sortmulti(%_albumartists%), & )))\n$if($gt($lenmulti(%albumartist%),1),$set(_folderartist,$join($sortmulti(%albumartist%), & )))\n$if2(%_folderartist%,%artist%)/\n$set(usedate,$if(%originaldate%,%originaldate%,%date%))\n\n$noop( Folder album name: at most this many words. Folder only, the ALBUM tag is untouched )\n$set(_maxwords,5)\n$set(_foldalbum,$if2($rsearch(%album%,^\\(\\(?:\\\\S+\\\\s+\\){0\\,$sub(%_maxwords%,1)}\\\\S+\\)),%album%))\n$set(_foldalbum,$rreplace(%_foldalbum%,[\\\\s/:;\\,.&+_-]+\\$,))\n\n$noop( Edition: Vinyl / WEB / Tape, plus the pressing\'s own year for a reissue.\n       Original CD = no suffix; unknown media = no suffix )\n$set(_edkind,$if($in(%media%,Vinyl),Vinyl,$if($or($in(%media%,Digital),$in(%media%,File)),WEB,$if($in(%media%,Cassette),Tape,$if($in(%media%,SACD layer),SACD,$if($in(%media%,CD layer),CD,$if($in(%media%,CD side),CD,$if($in(%media%,SACD),SACD,$if($in(%media%,DVD-Audio),DVD-A,$if($in(%media%,Blu-ray),Blu-ray,$if(%media%,CD,)))))))))))\n$set(_edyear,$if($and(%date%,$ne($left(%date%,4),$left(%usedate%,4))),$left(%date%,4),))\n$set(_edition,$if(%_edkind%,$if($or($ne(%_edkind%,CD),%_edyear%),$trim(%_edyear% %_edkind%)),))\n\n$left(%usedate%,4) - %_foldalbum%$if(%_edition%, [%_edition%])/\n$if($and(%totaldiscs%,$ne(%totaldiscs%,1)),Disc $num(%discnumber%,2)/,)\n$if($and(%totaldiscs%,$ne(%totaldiscs%,1)),\n$num($add($mul(%discnumber%,100),%tracknumber%),3),\n$num(%tracknumber%,2)\n).$initials($upper(%title%))',
    "various-artists": "$if2(%albumartist%,$if(%compilation%,Various Artists,%artist%))/\n$set(usedate,$if($and(%originalyear%,$lt(%originalyear%,$left(%date%,4))),%originalyear%,%date%))\n\n$noop( Folder album name: at most this many words. Folder only, the ALBUM tag is untouched )\n$set(_maxwords,5)\n$set(_foldalbum,$if2($rsearch(%album%,^\\(\\(?:\\\\S+\\\\s+\\){0\\,$sub(%_maxwords%,1)}\\\\S+\\)),%album%))\n$set(_foldalbum,$rreplace(%_foldalbum%,[\\\\s/:;\\,.&+_-]+\\$,))\n\n$noop( Edition: Vinyl / WEB / Tape, plus the pressing's own year for a reissue.\n       Original CD = no suffix; unknown media = no suffix )\n$set(_edkind,$if($in(%media%,Vinyl),Vinyl,$if($or($in(%media%,Digital),$in(%media%,File)),WEB,$if($in(%media%,Cassette),Tape,$if($in(%media%,SACD layer),SACD,$if($in(%media%,CD layer),CD,$if($in(%media%,CD side),CD,$if($in(%media%,SACD),SACD,$if($in(%media%,DVD-Audio),DVD-A,$if($in(%media%,Blu-ray),Blu-ray,$if(%media%,CD,)))))))))))\n$set(_edyear,$if($and(%date%,$ne($left(%date%,4),$left(%usedate%,4))),$left(%date%,4),))\n$set(_edition,$if(%_edkind%,$if($or($ne(%_edkind%,CD),%_edyear%),$trim(%_edyear% %_edkind%)),))\n\n%_foldalbum% - $left(%usedate%,4)$if(%_edition%, [%_edition%])/\n$if($and(%totaldiscs%,$ne(%totaldiscs%,1)),Disc $num(%discnumber%,2)/,)\n$if($and(%totaldiscs%,$ne(%totaldiscs%,1)),\n$num($add($mul(%discnumber%,100),%tracknumber%),3),\n$num(%tracknumber%,2)\n).$initials($upper(%title%))",
    "classical-performer": '$noop(Classical library naming — Performer/Album. Composers are browsed from the COMPOSER tags, not folders.)\n\n$noop(Folder artist: album artist only, never the per-track composer, so an album is never split across folders.\nCollaborations are sorted A to Z so "A & B" and "B & A" share one folder - but never a classical album\'s:\nits folder is the release\'s credit as written, "Schumann; Musica Viva, Alexander Rudin", rule CLS-4.)\n$set(_folderartist,%albumartist%)\n$if(%_classical%,,$if($gt($lenmulti(%_albumartists%),1),$set(_folderartist,$join($sortmulti(%_albumartists%), & ))))\n$if(%_classical%,,$if($gt($lenmulti(%albumartist%),1),$set(_folderartist,$join($sortmulti(%albumartist%), & ))))\n$replace($if2(%_folderartist%,%artist%),/,-)/\n\n$noop(Year prefix, preferring ORIGINALDATE over DATE)\n$set(usedate,$if2(%originaldate%,%date%))\n\n$noop( Folder album name: at most this many words, forward slashes stripped. Folder only, the ALBUM tag is untouched )\n$set(_maxwords,5)\n$set(_foldalbum,$replace($if2($rsearch(%album%,^\\(\\(?:\\\\S+\\\\s+\\){0\\,$sub(%_maxwords%,1)}\\\\S+\\)),%album%),/,-))\n$set(_foldalbum,$rreplace(%_foldalbum%,[\\\\s/:;\\,.&+_-]+\\$,))\n\n$noop( Edition: Vinyl / WEB / Tape, plus the pressing\'s own year for a reissue.\n       Original CD = no suffix; unknown media = no suffix )\n$set(_edkind,$if($in(%media%,Vinyl),Vinyl,$if($or($in(%media%,Digital),$in(%media%,File)),WEB,$if($in(%media%,Cassette),Tape,$if($in(%media%,SACD layer),SACD,$if($in(%media%,CD layer),CD,$if($in(%media%,CD side),CD,$if($in(%media%,SACD),SACD,$if($in(%media%,DVD-Audio),DVD-A,$if($in(%media%,Blu-ray),Blu-ray,$if(%media%,CD,)))))))))))\n$set(_edyear,$if($and(%date%,$ne($left(%date%,4),$left(%usedate%,4))),$left(%date%,4),))\n$set(_edition,$if(%_edkind%,$if($or($ne(%_edkind%,CD),%_edyear%),$trim(%_edyear% %_edkind%)),))\n\n$left(%usedate%,4) - %_foldalbum%$if(%_edition%, [%_edition%])/\n\n$noop(\nDisc subfolder unless confident this is a genuine single-disc release.\nErrs toward creating a Disc NN folder whenever there\'s any ambiguity.\n)\n$if($and($or($not(%totaldiscs%),$eq(%totaldiscs%,1)),$or($not(%discnumber%),$eq(%discnumber%,1))),,Disc $num($if2(%discnumber%,1),2)/)\n\n$noop(Track number + title, forward slashes stripped)\n$num(%tracknumber%,2) $replace(%title%,/,-)',
}

# older preset names, still read
PRESET_ALIASES = {"picard": "standard"}

MULTI_SEP = "; "

# "Separate editions in folder names" (profile naming.editions)
EDITIONS = ("off", "edition", "edition_year")
EDITION_VAR = {"edition": "_edition_kind", "edition_year": "_edition"}
_VINYL = re.compile(r'vinyl|\b(?:7|10|12)\s*(?:"|\u201d|\u2033|\'\'|-?inch\b|in\b)', re.I)


def _disc_kind(low: str) -> str:
    """A disc's edition word from its media (lower case): SACD (MusicBrainz "Hybrid SACD (SACD
    layer, ...)", "SACD", Discogs "SACD, Hybrid"), DVD-A ("DVD-Audio"), Blu-ray, else CD - an
    SACD's CD layer and a DualDisc's CD side too ("SACD" holds "CD": asked first). As the
    presets' Picard scripts have it (_edkind)."""
    if "sacd layer" in low:
        return "SACD"
    if "cd layer" in low or "cd side" in low:
        return "CD"
    if "sacd" in low:
        return "SACD"
    if "dvd-audio" in low:
        return "DVD-A"
    if "blu-ray" in low:
        return "Blu-ray"
    return "CD"


def edition_parts(tags: dict) -> tuple[str, str]:
    """(kind, reissue year) of a release from its tags. Kind from the media tag: Vinyl
    (vinyl, 7"/10"/12"), WEB (digital), Tape (cassette), SACD, DVD-A, Blu-ray (_disc_kind),
    CD for anything else, "" when
    there is no media tag. The reissue year is the release's own date year when it is not
    the original year. "~edition_media" (the release's first disc, set by the planner)
    wins over the file's own media, so a set mixing media stays in one folder."""
    def first(k):
        v = tags.get(k)
        v = (v if isinstance(v, list) else [v]) if v not in (None, "") else []
        return str(v[0]).strip() if v else ""
    media = first("~edition_media") or first("media")
    if not media:
        return "", ""
    low = media.lower()
    # a download: MusicBrainz "Digital Media", the Discogs plugin's "File, FLAC, Album" (Sunn O))) 2026)
    web = "digital" in low or low.split(",")[0].strip() in ("file", "download")
    kind = "Vinyl" if _VINYL.search(media) else "WEB" if web else "Tape" if "cassette" in low else _disc_kind(low)
    if first("~edition_media"):          # the release's first disc decides, its dates too
        orig = (first("~edition_originalyear") or first("~edition_originaldate"))[:4]
        year = first("~edition_date")[:4]
    else:
        orig = (first("originalyear") or first("originaldate"))[:4]
        year = first("date")[:4]
    reissue = year if year.isdigit() and orig.isdigit() and year != orig else ""
    return kind, reissue


# ED-1/ED-2: what is always marked, with the pressing's own year; ED-3: a CD or download is
# marked only as a newer remaster or reissue
_ALWAYS_MARKED = {"Vinyl": "Vinyl Rip", "Tape": "Tape Rip", "SACD": "SACD", "DVD-A": "DVD-A", "Blu-ray": "Blu-ray"}


def _pressing_year(tags) -> str:
    def first(k):
        v = tags.get(k)
        v = (v if isinstance(v, list) else [v]) if v not in (None, "") else []
        return str(v[0]).strip() if v else ""
    y = (first("~edition_date") if first("~edition_media") else first("date"))[:4]
    return y if y.isdigit() else ""


# ED-3b: the edition names a release may call itself by ("Deluxe Edition" in Discogs's format, the
# release's title or comment): the edition is labelled with that name, not "Remaster"
_EDITION_NAME = re.compile(r"\b((?:super\s+)?deluxe|expanded|(?:\d{1,3}(?:st|nd|rd|th)\s+)?anniversary|special|"
                           r"collector'?s|legacy|definitive|complete)\s+edition\b", re.I)


def edition_name(tags) -> str:
    """ED-3b: the edition name the release itself carries - its media (Discogs's "CD, Album, Deluxe
    Edition, Stereo"), its comment or its title ("Echoes of Life (Deluxe Edition)") - in title case
    ("Deluxe Edition", "25th Anniversary Edition"); "" for none."""
    # (MED-25: the merged Discogs mapping writes the medium alone, "CD"; its descriptions -
    # "Album", "Deluxe Edition", "Reissue" - are a tag of their own)
    text = " ".join(str(x) for k in ("~edition_media", "media", "discogs_format_descriptions", "releasecomment",
                                     "~releasecomment", "album")
                    for x in (tags.get(k) if isinstance(tags.get(k), list) else [tags.get(k) or ""]))
    m = _EDITION_NAME.search(text)
    if not m:
        return ""
    words = " ".join(m.group(0).split())
    return " ".join(w if w[:1].isdigit() else w[:1].upper() + w[1:].lower() for w in words.split())


def _reissue_word(tags) -> str:
    """ED-3: "Reissue" when the release calls itself a reissue and not a remaster, else
    "Remaster"; ED-3b (decided 2026-11-20): the release's own edition name when it carries one
    ("Deluxe Edition")."""
    named = edition_name(tags)
    if named:
        return named
    text = " ".join(str(x) for k in ("~edition_media", "media", "discogs_format_descriptions", "releasecomment",
                                     "~releasecomment")
                    for x in (tags.get(k) if isinstance(tags.get(k), list) else [tags.get(k) or ""])).lower()
    return "Reissue" if "reissue" in text and "remaster" not in text else "Remaster"


def _unofficial(tags) -> bool:
    """MusicBrainz's release status "bootleg", or Discogs's "Unofficial Release" in the media."""
    def vals(k):
        v = tags.get(k)
        return [str(x) for x in (v if isinstance(v, list) else [v or ""])]
    return any(x.strip().lower() == "bootleg" for x in vals("releasestatus")) or any(
        "unofficial release" in x.lower() for k in ("media", "~edition_media", "discogs_format_descriptions")
        for x in vals(k))


# ED-10 (decided 2026-12-03; short marks the user asked for, "instantly recognizable": the
# collectors' own abbreviations - MFSL, DCC, AF, AP, ORG, ERC, RR, TBM - or the name's short form):
# the audiophile organizations - reissue houses, audiophile labels and
# their series - by the mark an edition names them with: (mark, label or series names, catalogue
# number prefixes). A release is theirs by its label, its series or its catalogue number.
AUDIOPHILE = (
    ("MFSL", ("Mobile Fidelity Sound Lab", "Mobile Fidelity", "MoFi", "MFSL", "Original Master Recording",
              "Ultradisc", "Ultradisc II", "UltraDisc UHR", "MoFi Silver Label", "MoFi Fidelity"),
     ("MFSL", "UDCD", "UDSACD", "MFQR")),
    ("DCC", ("DCC Compact Classics", "DCC"), ("GZS", "LPZ")),
    ("AF", ("Audio Fidelity",), ("AFZ",)),
    ("AP", ("Analogue Productions",), ("CAPP", "AAPP", "AAPJ")),
    ("Acoustic Sounds", ("Acoustic Sounds", "Acoustic Sounds Series"), ()),
    ("Tone Poet", ("Tone Poet", "Blue Note Tone Poet Series", "Tone Poet Audiophile Vinyl Reissue Series"), ()),
    ("Impex", ("Impex Records", "Impex"), ()),
    ("Intervention", ("Intervention Records",), ()),
    ("Speakers Corner", ("Speakers Corner Records", "Speakers Corner"), ()),
    ("ORG", ("Original Recordings Group", "ORG Music"), ()),
    ("Classic Records", ("Classic Records",), ()),
    ("Pure Pleasure", ("Pure Pleasure Records", "Pure Pleasure"), ()),
    ("Analog Spark", ("Analog Spark",), ()),
    ("Rhino HiFi", ("Rhino High Fidelity",), ()),
    ("ERC", ("The Electric Recording Company", "Electric Recording Company", "Electric Recording Co."), ()),
    ("Music Matters", ("Music Matters Jazz", "Music Matters Ltd.", "Music Matters"), ()),
    ("Mastersound", ("Mastersound", "Sony Mastersound"), ()),
    ("XRCD", ("XRCD", "XRCD2", "XRCD24", "JVC XRCD"), ()),
    ("Chesky", ("Chesky Records", "Chesky"), ()),
    ("RR", ("Reference Recordings",), ()),
    ("Sheffield", ("Sheffield Lab",), ()),
    ("Telarc", ("Telarc", "Telarc Digital", "Telarc International"), ()),
    ("Linn", ("Linn Records", "Linn"), ()),
    ("2L", ("2L",), ()),
    ("Opus 3", ("Opus 3", "Opus3"), ()),
    ("Stockfisch", ("Stockfisch Records", "Stockfisch"), ()),
    ("Proprius", ("Proprius",), ()),
    ("TBM", ("Three Blind Mice",), ()),
    ("FIM", ("First Impression Music", "FIM"), ()),
    ("LIM", ("Lasting Impression Music",), ()),
    ("AudioQuest", ("AudioQuest Music", "AudioQuest"), ()),
    ("Water Lily", ("Water Lily Acoustics",), ()),
    ("Esoteric", ("Esoteric",), ()),
    ("Wilson", ("Wilson Audiophile", "Wilson Audio"), ()),
    ("Groove Note", ("Groove Note",), ()),
    ("Cisco", ("Cisco Music",), ()),
    ("Naim", ("Naim Label", "Naim Records", "Naim Jazz", "Naim Edge", "Naim"), ()),
    ("Hi-Q", ("Hi-Q Records",), ()),
    ("Nautilus", ("Nautilus Recordings",), ()),
    ("Mapleshade", ("Mapleshade",), ()),
)
AUDIOPHILE_MARKS = tuple(m for m, _n, _c in AUDIOPHILE)
assert all(re.fullmatch(r"[A-Za-z0-9 -]+", m) for m in AUDIOPHILE_MARKS)   # (as they are in a Picard regex)


def _org_key(name) -> str:
    """A label's name as compared: lower case, Discogs's "(2)" and a company's "Inc." / "Ltd."
    off, punctuation as spaces."""
    s = re.sub(r"\s*\(\d+\)\s*$", "", str(name or "")).casefold()
    s = re.sub(r"[,.]?\s*\b(?:inc|ltd|llc|gmbh|co|corp)\b\.?\s*$", "", s)
    return " ".join(re.sub(r"[^\w&+-]+", " ", s).split())


_AUDIOPHILE_NAMES = {_org_key(n): m for m, names, _c in AUDIOPHILE for n in names}
_AUDIOPHILE_PREFIX = re.compile(
    r"^(" + "|".join(sorted({p for _m, _n, ps in AUDIOPHILE for p in ps}, key=len, reverse=True)) + r")[\s\-]*\d",
    re.I)
_AUDIOPHILE_BY_PREFIX = {p.upper(): m for m, _n, ps in AUDIOPHILE for p in ps}


def audiophile_mark(tags: dict) -> str:
    """ED-10: the audiophile organization a release is of ("MFSL", "Analogue Productions"), by its
    label, its series (Discogs's, "Original Master Recording"), its catalogue number ("UDCD 615")
    or a format of its media ("XRCD"); "" for none, for a pressing not proven yours
    ("~edition_unproven": never by your folder or old tags) and with the setting off
    ("~audiophile_off": the profile's naming.audiophile, the plugin's option)."""
    if tags.get("~audiophile_off") or tags.get("~edition_unproven"):
        return ""

    def vals(*keys):
        for k in keys:
            v = tags.get(k)
            for x in (v if isinstance(v, list) else [v] if v not in (None, "") else []):
                for part in str(x).split(";"):
                    if part.strip():
                        yield part.strip()
    first_disc = bool(tags.get("~edition_media"))
    lab = ("~edition_label",) if first_disc and tags.get("~edition_label") else ("label",)
    ser = ("~edition_discogs_series",) if first_disc and tags.get("~edition_discogs_series") else ("discogs_series",)
    cat = ("~edition_catalognumber",) if first_disc and tags.get("~edition_catalognumber") else ("catalognumber",)
    for name in vals(*lab, *ser):
        mark = _AUDIOPHILE_NAMES.get(_org_key(name))
        if mark:
            return mark
    for number in vals(*cat):
        m = _AUDIOPHILE_PREFIX.match(number)
        if m:
            return _AUDIOPHILE_BY_PREFIX[m.group(1).upper()]
    media = " ".join(vals("~edition_media" if first_disc else "media", "discogs_format_descriptions")).lower()
    if re.search(r"\bxrcd(?:2|24)?\b", media):
        return "XRCD"
    return ""


def edition(tags: dict, mode: str = "edition_year") -> str:
    """The edition text for a folder and the album tag (ED-1 to ED-4): an SACD, DVD-Audio or
    Blu-ray always "1999 SACD"; a vinyl or tape rip always "1977 Vinyl Rip", "1984 Tape Rip"
    (the pressing's own year); a CD or download only when it is newer than the original:
    "2015 Remaster" ("2015 Reissue" when the release says reissue). "" for the original CD or
    download, unknown media or mode "off". ED-5: hi-res audio ("~edition_hd") on a CD-type
    or download edition adds HD: "HD", "2015 Remaster HD"; an album known ("~edition_unproven")
    shows only "HD". Mode "edition": the kind alone ("Vinyl Rip", "SACD", "Remaster"). ED-10: an
    audiophile organization's pressing by its name, always: "1994 MFSL", "2010 MFSL SACD"."""
    if mode not in EDITION_VAR:
        return ""
    hd = bool(tags.get("~edition_hd"))
    if tags.get("~edition_unproven"):
        # ED-5: an album known shows only its HD - never a vinyl rip's (vinyl never adds HD: its
        # pressing unproven, the copy is a vinyl rip by its own evidence, VIN-3's ~rip_vinyl)
        return "HD" if hd and not tags.get("~rip_vinyl") and edition_parts(tags)[0] != "Vinyl" else ""
    kind, reissue = edition_parts(tags)
    mark = audiophile_mark(tags) if kind and not _unofficial(tags) else ""
    if mark:
        # ED-10: an audiophile organization's pressing is always marked, by its name, with the
        # pressing's year: "1994 MFSL", "2010 MFSL SACD", "1980 MFSL Vinyl Rip", "2014 AP HD" - in place of "Remaster" / "Reissue" (and with any original of theirs)
        word = {"Vinyl": "Vinyl Rip", "Tape": "Tape Rip"}.get(kind) or \
            (kind if kind in _ALWAYS_MARKED else ("HD" if hd else ""))
        word = f"{mark} {word}".strip()
        return word if mode == "edition" else f"{_pressing_year(tags)} {word}".strip()
    if kind in _ALWAYS_MARKED:
        word = _ALWAYS_MARKED[kind]
        return word if mode == "edition" else f"{_pressing_year(tags)} {word}".strip()
    if not kind or not reissue:
        return "HD" if hd else ""                   # the original CD or download: no suffix (ED-3), or HD (ED-5)
    if _unofficial(tags):
        # ED-7: a bootleg is no remaster or reissue of anything (Talking Heads - The Complete Gig:
        # "[1991 Remaster]" for a 1991 bootleg of a 1990 show)
        return "HD" if hd else ""
    word = _reissue_word(tags) + (" HD" if hd else "")
    return word if mode == "edition" else f"{reissue} {word}"


# VIN-3: what a vinyl rip's folder adds (plan.Planner sets them; never in the Album tag)
RIP_FIELDS = ("~ripper", "~rip_version", "~rip_catalog")


def _tag1(tags, k) -> str:
    v = tags.get(k)
    v = (v if isinstance(v, list) else [v]) if v not in (None, "") else []
    return str(v[0]).strip() if v else ""


def riptag(tags: dict) -> str:
    """VIN-3: "PBTHAL SRM-1-1184" - the ripper and the catalogue number a vinyl rip's folder
    names (those known), "" for anything else."""
    return " ".join(x for x in (_tag1(tags, k) for k in RIP_FIELDS) if x)


def _own_rip_bracket(b: str) -> bool:
    """VIN-12: B is a vinyl rip's bracket as TagMender writes it in an Album tag ("2005 Vinyl Rip
    61422-3116-1", "1977 Vinyl Rip PBTHAL SRM-1-1184 ripped 2012", a second copy's "... 32-192")."""
    import vinylrip
    return bool(vinylrip._OWN_FOLDER.match(b)) and not re.search(r"(?i)\bbit\b|khz", b)


def _rip_words(tags: dict, ed: str) -> str:
    """ED plus a vinyl rip's details: "1977 Vinyl Rip PBTHAL SRM-1-1184 ripped 2012"."""
    year = _tag1(tags, "~rip_year")
    return " ".join(x for x in (ed, riptag(tags), f"ripped {year}" if year else "") if x)


def folder_edition(tags: dict, mode: str = "edition_year") -> str:
    """The edition a folder name carries: naming.edition, with a vinyl rip's own details
    (VIN-3) after it - ED-2's "1977 Vinyl Rip" (the pressing's year kept, as ED-2 shows it),
    the ripper and the catalogue number, then the year ripped where the planner knows it:
    "1977 Vinyl Rip PBTHAL SRM-1-1184 ripped 2012". An album known (its pressing unproven) whose
    copy is a vinyl rip by its own evidence: "Vinyl Rip" and its ripper, never a catalogue number.
    Mode "off": "Vinyl Rip ..." for a vinyl rip all the same (decided 2026-11-17: always), else ""."""
    if tags.get("~rip_plain"):                     # (the profile's vinyl_rip_folders off: as any album)
        return edition(tags, mode) if mode in EDITION_VAR else ""
    if mode not in EDITION_VAR:
        if not (tags.get("~rip_vinyl") or (riptag(tags) and edition_parts(tags)[0] == "Vinyl")):
            return ""
        if tags.get("~edition_unproven"):
            return _rip_words({k: v for k, v in tags.items() if k != "~rip_catalog"}, "Vinyl Rip")
        return _rip_words(tags, "Vinyl Rip")
    ed = edition(tags, mode)
    if tags.get("~edition_unproven"):
        if tags.get("~rip_vinyl"):
            return _rip_words({k: v for k, v in tags.items() if k != "~rip_catalog"}, "Vinyl Rip")
        return ed
    if ed.endswith("Vinyl Rip") and (tags.get("~rip_vinyl") or riptag(tags)):
        return _rip_words(tags, ed)
    return ed


def album_rip_edition(tags: dict, mode: str = "edition_year") -> str:
    """VIN-12 / VIN-13 (user, 2026-11-29 and 2026-12-02): the bracket a vinyl rip's ALBUM TAG
    carries, the same in TagMender and the Discogs Enrichment plugin (tm_editions), "" for a copy
    that is no vinyl rip (~rip_vinyl unset). Always - whatever the album-edition option (MODE
    "off" too: VIN-3's "a vinyl rip still gets [Vinyl Rip ...]") and whatever is proven:
      * the pressing proven and the release a record: "1977 Vinyl Rip PBTHAL SRM-1-1184 ripped
        2012" - ED-2's edition, the ripper, his name for the transfer, the pressing's catalogue
        number (never a 12-13 digit barcode a database lists as one, VIN-11), the year ripped;
      * the pressing unproven (~edition_unproven), or the release no record: "Vinyl Rip PBTHAL
        ripped 2012" - never another pressing's year or catalogue number; "Vinyl Rip" alone when
        nothing of the rip is known;
      * the profile's vinyl_rip_folders off (~rip_plain): ED-2's "1977 Vinyl Rip" (or "Vinyl
        Rip"), without the rip's details."""
    if not tags.get("~rip_vinyl"):
        return ""
    t = dict(tags)
    cat = _tag1(t, "~rip_catalog")
    if cat and re.fullmatch(r"\d{12,13}", re.sub(r"[\s-]", "", cat)):
        t.pop("~rip_catalog", None)                 # (VIN-11: a barcode is no catalogue number)
    proven = not t.get("~edition_unproven")
    # (the profile's mode: "edition" names the kind alone, "Vinyl Rip"; off or any other: its year)
    ed = edition({k: v for k, v in t.items() if k != "~edition_unproven"},
                 mode if mode in EDITION_VAR else "edition_year") if proven else ""
    if not ed.endswith("Vinyl Rip"):
        ed, proven = "Vinyl Rip", False
    if t.get("~rip_plain"):
        return ed
    if not proven:
        t.pop("~rip_catalog", None)
    return _rip_words(t, ed)


_ALBUM_EXPR = re.compile(r"\$words\(%album%,\s*\d+\)|%album%", re.I)


# what a script's own edition lines strip off the album tag, and the words ED-1..4 add
_OWN_SUFFIX_WORDS = "\\(?:CD|WEB|Vinyl|Tape\\)"
_OWN_SUFFIX_WORDS_8 = "\\(?:CD|WEB|Vinyl|Tape|SACD|DVD-A|Blu-ray\\)"       # (ED-8: since 0.8.68)
_OLD_RULE_SUFFIX_WORDS = "\\(?:CD|WEB|Vinyl Rip|Tape Rip|Vinyl|Tape|SACD|DVD-A|Blu-ray|Remaster HD|Reissue HD|Remaster|Reissue|HD\\)"
# (ED-10: since 0.9.15 an audiophile organization's mark too, "MFSL", "MFSL SACD", "MFSL Vinyl Rip")
_RULE_SUFFIX_WORDS = ("\\(?:CD|WEB|Vinyl Rip|Tape Rip|Vinyl|Tape|SACD|DVD-A|Blu-ray|Remaster HD|Reissue HD|Remaster|Reissue|HD|"
                      "\\(?:" + "|".join(AUDIOPHILE_MARKS) + "\\)"
                      "\\(?: \\(?:Vinyl Rip|Tape Rip|SACD|DVD-A|Blu-ray|HD\\)\\)?\\)")


def with_editions(template: str, mode: str) -> str:
    """The template with [edition] after the album in its album folder ($if(%_edition%,
    [%_edition%])); unchanged for "off", or when the template names no %album% folder."""
    piece = "$if(%_edition%, [%_edition%])"
    off_piece = "$if(%_vinylrip%, [%_vinylrip%])"            # VIN-3: a vinyl rip's, editions off too
    if "$set(_edition," in template and piece in template:     # a Picard script with its own edition
        if mode == "off":
            return template.replace(piece, off_piece)
        # ED-1..4: the edition TagMender's rules give, in place of the script's own (an
        # original download is no "[WEB]"); and the album tag's suffix in those words is taken
        # off as the script takes off its own (" [2015 WEB]")
        template = template.replace(_OLD_RULE_SUFFIX_WORDS, _RULE_SUFFIX_WORDS).replace(
            _OWN_SUFFIX_WORDS_8, _RULE_SUFFIX_WORDS).replace(_OWN_SUFFIX_WORDS, _RULE_SUFFIX_WORDS)
        var = "_ed_rule_kind" if mode == "edition" else "_ed_rule"
        if _RULE_SUFFIX_WORDS not in template:
            var += "_add"                    # (the script names the album tag as it is: suffix once)
        return template.replace(piece, f"$set(_edition,%{var}%)" + piece)
    var = EDITION_VAR.get(mode)
    add = f"$if(%{var}%, [%{var}%])" if var else off_piece
    if not var and ("%_vinylrip%" in template or "%_edition" in template):
        return template                                    # (a script naming the edition itself)
    for m in _ALBUM_EXPR.finditer(template):
        rest = template[m.end():]
        # the album folder: an %album% followed (soon) by "/" - not the album inside a file name
        if "/" in rest:
            return template[:m.end()] + add + rest
    return template


def _picard_edition(mode: str, prefix: str = "") -> list:
    """Picard script lines setting %{prefix}_edition% as naming.edition does (ED-1..ED-5): an
    SACD, DVD-A or Blu-ray "1999 SACD" and a vinyl or tape rip "1977 Vinyl Rip" always; a CD
    or download only as a newer "2015 Remaster" ("Reissue"), with " HD" for lossless audio
    past 16 bits or 44.1 kHz, or "HD" alone; "edition" mode: without the year."""
    v = (prefix + "_") if prefix else "_"
    lossless = " flac wav aif aiff ape wv dsf dff tak alac "
    lines = [
        f"$set({v}usedate,$if(%originaldate%,%originaldate%,%date%))",
        f"$set({v}edkind,$if($in(%media%,Vinyl),Vinyl,$if($or($in(%media%,Digital),$in(%media%,File)),WEB,$if($in(%media%,Cassette),Tape,"
        f"$if($in(%media%,SACD layer),SACD,$if($in(%media%,CD layer),CD,$if($in(%media%,CD side),CD,$if($in(%media%,SACD),SACD,$if($in(%media%,DVD-Audio),DVD-A,$if($in(%media%,Blu-ray),Blu-ray,$if(%media%,CD,)))))))))))",
        f"$set({v}edyear,$if($and(%date%,$ne($left(%date%,4),$left(%{v}usedate%,4))),$left(%date%,4),))",
        f"$set({v}hd,$if($and($in({lossless},$lower( %_extension% )),$or($gt(%_bits_per_sample%,16),$gt(%_sample_rate%,44100))),HD,))",
        # ED-10: %_audiophile% (the Discogs Enrichment plugin's, the proven pressing's organization,
        # "MFSL"): always marked, by its name before the kind - "MFSL", "MFSL SACD", "MFSL HD"
        f"$set({v}edword,$if($eq(%{v}edkind%,Vinyl),$trim(%_audiophile% Vinyl Rip),$if($eq(%{v}edkind%,Tape),$trim(%_audiophile% Tape Rip),"
        f"$if($or($eq(%{v}edkind%,SACD),$eq(%{v}edkind%,DVD-A),$eq(%{v}edkind%,Blu-ray)),$trim(%_audiophile% %{v}edkind%),"
        f"$if($and(%_audiophile%,%{v}edkind%),%_audiophile%$if(%{v}hd%, HD),)))))",
        f"$set({v}reword,$if($and($in($lower(%media%),reissue),$not($in($lower(%media%),remaster))),Reissue,Remaster))",
    ]
    if mode == "edition":
        lines.append(f"$set({v}edition,$if(%{v}edword%,%{v}edword%,$if(%{v}edyear%,%{v}reword%$if(%{v}hd%, HD),%{v}hd%)))")
    else:
        lines.append(f"$set({v}edition,$if(%{v}edword%,$trim($left(%date%,4) %{v}edword%),"
                     f"$if(%{v}edyear%,%{v}edyear% %{v}reword%$if(%{v}hd%, HD),%{v}hd%)))")
    return lines


def tagscript(mode: str, album_tag: str = "off", template: str = "") -> str:
    """The Picard lines that do what these settings do: the file naming script (a preset
    that is a Picard script already - all-music, various-artists, classical-performer - with
    the edition as set; otherwise the edition lines and the piece to add after the album in
    the folder part), then, after a blank line, the tagger script that adds the edition to
    the Album tag. With the edition in the Album tag, the naming script takes it out of the
    album again before naming the folder, as TagMender does, so it never shows twice."""
    naming_part = []
    strip_tag = []
    if album_tag in EDITION_VAR:                 # the album as it was, for the folder name
        strip_tag = [*_picard_edition(album_tag, "_tmt"),
                     "$set(_tm_album,$if(%_tmt_edition%,$replace(%album%, [%_tmt_edition%],),%album%))"]
    if template and "$set(_edition," in template:
        script = with_editions(template, mode) if mode in EDITION_VAR else with_editions(template, "off")
        if mode in EDITION_VAR:                  # (what with_editions takes from TagMender: Picard works it out)
            script = "\n".join([*_picard_edition(mode, "_tmr"),
                                 "$set(_ed_rule,%_tmr_edition%)", "$set(_ed_rule_kind,%_tmr_edition%)",
                                 "$set(_ed_rule_add,$if($endswith(%album%,[%_tmr_edition%]),,%_tmr_edition%))",
                                 "$set(_ed_rule_kind_add,%_ed_rule_add%)", script])
        if strip_tag:
            script = script.replace("%album%", "%_tm_album%")
        script = re.sub(r"\n\s*\n", "\n", script)       # (a blank line separates the two scripts)
        naming_part = ["$noop( File naming script - Options, File Naming )", *strip_tag, script]
    elif mode in EDITION_VAR:
        naming_part = ["$noop( In the file naming script, before the folders: )", *strip_tag,
                       *_picard_edition(mode)]
        if strip_tag:
            naming_part.append("$noop( use %_tm_album% for the album in the folder part, and right after it: )")
        else:
            naming_part.append("$noop( and right after the album in the folder part: )")
        naming_part.append("$if(%_edition%, [%_edition%])")
    out = list(naming_part)
    if album_tag in EDITION_VAR:
        out += ["", "$noop( Tagger script - Options, Scripting: the edition in the Album tag )",
                *_picard_edition(album_tag), "$if(%_edition%,$set(album,%album% [%_edition%]))"]
    return "\n".join(out)


class TemplateError(ValueError):
    pass


# --------------------------------------------------------------------------
# the script language: Picard's own engine (tagscript, from Picard 3.0.2), so a naming
# script means here exactly what it means in Picard - every one of its functions
# --------------------------------------------------------------------------
def _prep(src: str) -> str:
    """As Picard prepares a file naming script: tabs and line breaks dropped."""
    return src.replace("\t", "").replace("\n", "")


def compile_template(src: str):
    """The parsed script (raises TemplateError)."""
    import tagscript as ps
    try:
        return ps.ScriptParser().parse(_prep(src))
    except ps.ScriptError as exc:
        raise TemplateError(str(exc)) from None


# the artist fields a path may join ("A & B"): each name once
_ARTIST_LISTS = ("albumartist", "albumartists", "artist", "artists", "_albumartists", "_artists")


def _once(names) -> list:
    """names with each one once (case and spacing ignored), first spelling kept."""
    out, seen = [], set()
    for n in names:
        key = " ".join(str(n).casefold().split())
        if key not in seen:
            seen.add(key)
            out.append(n)
    return out


_DASHES = re.compile("[\u2010-\u2015\u2212]")
_ROLE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
_CREDIT_SPLIT = re.compile(r"\s*(?:,|;|/|&|\band\b|\bfeat\.?|\bfeaturing\b|\bwith\b|\bx\b|\bvs\.?)\s*", re.I)


def _artist_fold(s) -> str:
    """A name compared without case, accents, a role in brackets or punctuation; letters of every
    script kept ("坂本龍一"), every kind of hyphen one ("JAY-Z", "JAY\u2010Z")."""
    import unicodedata
    s = _ROLE.sub(" ", str(s or "").replace("\u2019", "'"))
    s = unicodedata.normalize("NFKD", _DASHES.sub("-", s))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(re.sub(r"[^\w']+", " ", s.casefold()).split())


def names_agree(credit, names) -> bool:
    """NAM-13: whether the album artists' names (ALBUMARTISTS) still belong to the album artist
    (ALBUMARTIST, one text or one value per artist). They do not - names left from another credit -
    only when the album artist names some of them and nothing else: "Yelena Eckemoff" under
    MusicBrainz's three names (another source's credit), "Bill Bruford" under the five credited
    (your edit). Every name found in the album artist agrees ("Prince & The Revolution"); names
    the album artist does not use at all (standardized names beside a credited spelling) are left
    as they are."""
    names = [n for n in (names or []) if _artist_fold(n)]
    credit = [credit] if isinstance(credit, str) else list(credit or [])
    text = " " + " ".join(_artist_fold(c) for c in credit) + " "
    if len(names) < 2 or not text.strip():
        return True
    if all(" " + _artist_fold(n) + " " in text for n in names):
        return True
    mine = {_artist_fold(x) for c in credit for x in _CREDIT_SPLIT.split(_ROLE.sub(" ", str(c or "")))} - {""}
    theirs = {_artist_fold(n) for n in names}
    return not (mine and mine < theirs)


class Ctx:
    """The variables a naming script sees: the tags (a "/" in a value made "_", as Picard
    does for file names), and TagMender's own: %_year%, %_albumartists_sorted%,
    %_multiartist%, %_edition%, %_edition_kind% (Picard's %_name% is the hidden ~name)."""
    def __init__(self, tags: dict, dir_sep: str = "_", win_compat: bool = False):
        import tagscript as ps
        import text_ascii
        # (names as they are spelled: Picard's script variables are case-sensitive - a tagger
        # script's %_Shelf% or %MyTag% is not %_shelf%)
        self.tags = {k: (v if isinstance(v, list) else [v]) for k, v in tags.items() if v not in (None, "")}
        self._derive()
        self.metadata = ps.Metadata()
        sep = dir_sep if isinstance(dir_sep, str) and "/" not in dir_sep and "\\" not in dir_sep else "_"
        for k, v in self.tags.items():
            name = "~" + k[1:] if k.startswith("_") else k
            # (a "/" replaced with nothing leaves no double space behind: "Jon Hassell / Farafina")
            self.metadata[name] = [text_ascii.sanitize_filename(re.sub(r" +/ +", " ", str(x)) if not sep else str(x),
                                                                sep, win_compat) for x in v]
        self._start = {k: self.metadata.getall(k) for k in self.metadata}

    def _derive(self):
        t = self.tags
        for k in _ARTIST_LISTS:          # one artist credited twice is named once in a path
            if len(t.get(k) or []) > 1:
                t[k] = _once(t[k])
        date = (t.get("originalyear") or t.get("originaldate") or t.get("date") or [""])[0]
        y = str(date)[:4]
        if y.isdigit():
            t["_year"] = [y]
        names = t.get("albumartists") or []
        if names and t.get("albumartist") and not names_agree(t["albumartist"], names):
            # NAM-13: names left from another credit (an earlier source, before your edit of the
            # album artist): the album artist names the folder
            names = list(t["albumartist"])
            t["_albumartists"] = list(names)        # (the folder's inputs only; ALBUMARTISTS as it is)
        if not names:          # one credit: "Earth, Wind & Fire" is one band, never split
            aa = (t.get("albumartist") or t.get("artist") or [""])[0]
            names = [aa] if aa else []
        if names:
            t["_albumartists_sorted"] = sorted(dict.fromkeys(names), key=str.casefold)
        if t.get("albumartists") and "_albumartists" not in t:     # Picard's %_albumartists%
            t["_albumartists"] = list(t["albumartists"])
        album = str((t.get("album") or [""])[0])
        tag = riptag(t)
        if tag:                                            # VIN-3
            t["_riptag"] = [tag]
        aud = audiophile_mark(t)
        if aud and edition_parts(t)[0]:                    # ED-10: as the Discogs Enrichment plugin sets it
            t["_audiophile"] = [aud]
        off = folder_edition(t, "off")
        if off:
            t["_vinylrip"] = [off]                         # (editions "off": a vinyl rip's own bracket)
        carried = next((e for e in (edition(t, "edition_year"), edition(t, "edition"))
                        if e and e.endswith("Vinyl Rip") and album.endswith(f" [{e}]")), "")
        own_full = False
        if not carried:
            # (VIN-12: the Album tag carries a rip's whole bracket - "[2005 Vinyl Rip 61422-3116-1]",
            # written by this run or an earlier one: the folder names it once, never "[...] [2005
            # Vinyl Rip]" beside it nor cut by the album's word limit, whatever rip details are
            # known now - a second copy's resolution, "32-192" or "copy 2", never in a folder)
            m = re.search(r" \[([^\[\]]+)\]$", album)
            for mode_ in ("edition_year", "edition") if m else ():
                e, b_ = edition(t, mode_), m.group(1)
                if not e and t.get("~edition_unproven") and t.get("~rip_vinyl"):
                    # (VIN-13: an unproven rip's Album tag carries "[Vinyl Rip PBTHAL ripped 2012]",
                    # or "[Vinyl Rip]" written before its ripper was known: the folder names it once)
                    e = "Vinyl Rip"
                    if b_ == e:
                        b_ = e + " "
                if not (e and e.endswith("Vinyl Rip") and b_ != e and b_.startswith(e + " ")
                        and _own_rip_bracket(b_.strip())):
                    continue
                b_ = b_.strip()
                album = album[:-len(m.group(0))]
                t["album"] = [album] + list(t.get("album") or [])[1:]
                fresh = folder_edition(t, mode_)
                full = fresh if fresh != e and fresh.startswith(e + " ") else \
                    re.sub(r" (?:(?:16|20|24|32)-(?:44\.1|48|88\.2|96|176\.4|192|352\.8|384)|copy \d+)$", "", b_)
                for var in ("_edition", "_edition_kind", "_vinylrip"):
                    t[var] = [full]
                own_full = True
                break
        if carried and off:
            # (the Album tag carries ED-2's "[1977 Vinyl Rip]": the folder names it once, with the
            # rip's details inside the one bracket - in every mode, editions off too)
            album = album[:-len(f" [{carried}]")]
            t["album"] = [album] + list(t.get("album") or [])[1:]
            full = _rip_words({k: v for k, v in t.items() if k != "~rip_catalog"} if t.get("~edition_unproven")
                              else t, carried)
            for var in ("_edition", "_edition_kind", "_vinylrip"):
                t[var] = [full]
        for var, mode in (("_edition", "edition_year"), ("_edition_kind", "edition")):
            if (carried and off) or own_full:
                break
            ed = folder_edition(t, mode)
            if ed and not album.endswith(f"[{ed}]"):       # (the album tag may carry it already)
                t[var] = [ed]
        # (ED-1..4 for a script with its own edition lines: with_editions sets its %_edition%
        # from these, whatever the album tag carries)
        for var, mode in (("_ed_rule", "edition_year"), ("_ed_rule_kind", "edition")):
            ed = (t.get("_edition") or [""])[0] if carried and off else folder_edition(t, mode)
            if ed:
                t[var] = [ed]
                if not album.endswith(f"[{ed}]"):         # (for a script that keeps the album's suffix)
                    t[var + "_add"] = [ed]

    @property
    def local(self) -> dict:
        """What the script set ($set, $copy ...): {name: value}, "" for what it removed."""
        out = {}
        for k in set(self._start) | set(self.metadata):
            now = self.metadata.getall(k)
            if now != self._start.get(k, []):
                out[k.replace("~", "_", 1) if k.startswith("~") else k] = "; ".join(now)
        return out

    def var(self, name, joined=True):
        key = "~" + name[1:] if name.startswith("_") else name
        vals = self.metadata.getall(key)
        return "; ".join(vals) if joined else list(vals)


def _ev(expr, ctx):
    import tagscript as ps
    parser = ps.ScriptParser()
    parser.context = ctx.metadata
    parser.file = None
    parser.load_functions()
    return expr.eval(parser)


def _words_fn(parser, text, n):
    """$words(text,n): the first n words of text (TagMender's own; $firstwords cuts by
    length)."""
    words = str(text).split()
    try:
        n = int(n)
    except ValueError:
        return text
    # (an album whose version the tags name, ALBUMVERSION "Remaster 2024", or the hidden
    # %_albumversion% a level that writes no ALBUMVERSION still has: its "(Remaster 2024)" -
    # and an edition after it, "[2024 CD]" - is never cut, so two versions of one album keep
    # folders of their own)
    try:
        version = str(parser.context.get("albumversion") or parser.context.get("~albumversion") or "").strip()
    except Exception:
        version = ""
    mark = f"({version})" if version else ""
    at = str(text).rfind(mark) if mark and len(words) > n else -1
    if at > 0:
        head = str(text)[:at].split()
        if head:
            return " ".join(head[:n] + [str(text)[at:].strip()])
    return " ".join(words[:n])


def _register_own():
    import tagscript as ps  # noqa: F401
    from tagscript._shim import register_script_function
    register_script_function(_words_fn, name="words")


def functions() -> list[str]:
    """The names of the script functions (Picard's, and TagMender's $words)."""
    import tagscript as ps  # noqa: F401
    from tagscript._shim import script_functions
    _register_own()
    return sorted(dict(script_functions.ext_point_script_functions))


def template_for(naming: dict) -> str:
    tpl = (naming or {}).get("template") or ""
    if tpl.strip():
        return tpl
    preset = (naming or {}).get("preset") or "tagmender"
    preset = PRESET_ALIASES.get(preset, preset)
    if preset not in PRESETS:
        raise TemplateError(f"unknown naming preset {preset!r} (use {', '.join(PRESETS)})")
    return PRESETS[preset]


def effective_template(naming: dict, filenames: dict | None = None, editions: bool = True) -> str:
    """The naming script a profile runs: its own template, or its preset with the album folder
    cut to filenames.max_album_words words (0: not cut); with the edition piece (naming.editions) unless
    editions is False. Raises TemplateError for an unknown preset."""
    naming = naming or {}
    template = template_for(naming)
    words = (filenames or {}).get("max_album_words", 5)
    words = 5 if words is None or isinstance(words, bool) else int(words)
    if not naming.get("template", "").strip() and words != 5:
        # 0: the full title (the path-length limits still apply)
        template = template.replace("$words(%album%,5)", f"$words(%album%,{words})" if words else "%album%") \
            .replace("$set(_maxwords,5)", f"$set(_maxwords,{words})" if words else "$set(_maxwords,1000)")
    return with_editions(template, naming.get("editions", "off")) if editions else template


def render(template: str, tags: dict, settings: dict | None = None, compat: str = "", own: str = "") -> list[str]:
    """The path components (folders..., file name without extension). Empty components
    are dropped; each is stripped of surrounding spaces. own: the file's own name (without
    its extension), the file name when the script gives none ("%albumartist%/%album%/"), as
    Picard keeps it. settings: Picard's file naming
    options (tagger_settings.tag_settings): "/" in a value replaced with replace_dir_separator,
    then ascii_filenames and replace_spaces_with_underscores, as Picard's script_to_filename;
    compat "windows": with Picard's Windows compatibility (else filenames.make_path does it)."""
    import tagscript as ps
    _register_own()
    st = settings or {}
    ctx = Ctx(tags, st.get("replace_dir_separator", "_"), compat == "windows")
    try:
        text = _ev(compile_template(template), ctx)
    except ps.ScriptError as exc:
        raise TemplateError(str(exc)) from None
    except (TypeError, ValueError, OverflowError, MemoryError, RecursionError, IndexError, KeyError) as exc:
        raise TemplateError(f"{type(exc).__name__}: {exc}") from None      # ($delprefix(), $pad(x,1e12,y) ...)
    if st.get("ascii_filenames"):
        import text_ascii
        text = text_ascii.replace_non_ascii(text, pathsave=True, win_compat=compat == "windows")
    if compat == "windows":                      # (Picard's replace_win32_incompat, before the spaces go)
        text = re.sub(r'[*:<>?|"]', "_", text)
    if st.get("replace_spaces_with_underscores"):
        text = re.sub(r"[\s_]+", "_", text.strip())
    parts = text.replace("\x00", "").split("/")
    out = [p.strip() for p in parts if p.strip() and p != "."]       # ("./": none, as Picard's normpath)
    if own and not parts[-1].strip():
        out.append(own)
    return out


def check(template: str) -> list[str]:
    _register_own()
    try:
        compile_template(template)
        return []
    except TemplateError as exc:
        return [str(exc)]
