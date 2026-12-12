# 0.9.85 (2026-12-11): a box of three single CDs - "Miles Davis/Great Sessions/CD1 - Birth Of The
# Cool", "/CD2 - Vol.1", "/CD3 - Vol.2", each with its EAC rip log (made with "Gap handling: Left
# out") in a "misc/" folder - was written by 0.9.40 as discs 1-2 of another release found by its
# two discs' lengths alone (SET-1: a 2-CD Italian reissue), its pressing's IDs, label, catalogue
# number, country and date written, while the rip logs' disc IDs prove the discs are the single CDs
# and MusicBrainz was answering 503. Synthetic: the case's shape with three tracks a disc, its logs
# written as EAC writes them, a tiny release index, MusicBrainz searches and disc ID look-ups busy
# (its releases answered as the local copy answers them), Discogs mocked.
#   TOC-6  a rip log of a CD ripped with its gaps left out fits the files (the gaps it lists)
#   SET-1  (PRF-1) a release found by its discs' lengths alone writes no pressing: album only
#   SET-3  a join by lengths is refused when the discs' own rip-log disc IDs say other releases
#   OUT-4  a disc ID MusicBrainz could not be asked for holds the join by lengths
#   DSC-24 a parent whose sub-folders are its discs "CDn - Title" is one album named after it
# Second review (2026-12-11):
#   IDX-1  one release whose medium carries the copy's rip-log disc ID is proven, not lengths alone
#   SET-0  disc folders numbered as later discs than a release places them are not its discs
#   SET-1  a release ID TagMender wrote as its guess (TAGMENDER_PRESSING=inferred) is not the files'
# Third review (2026-12-11): the SET-3 and SET-0/IDX-1 tests below each also hold a layout only their own rule
# refuses (tests/test_v0985_box_r3.py holds the review's other findings)
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402
import engine  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST = "Miles Davis"
SET = "Great Sessions"
DISCS = {1: ("CD1 - Birth Of The Cool", "Birth Of The Cool", "Birth"),
         2: ("CD2 - Vol.1", "Miles Davis Volume 1", "One"),
         3: ("CD3 - Vol.2", "Miles Davis Volume 2", "Two")}
# (tracks 2-4's pre-gaps, sectors: 2.00, 2.40 and 2.20 s, left out of the files; four tracks a disc, so the
# index's per-track tolerance is a disc's of four or more, as the case's 12, 15 and 11 tracks)
GAPS = (150, 180, 165)
PREGAPS = ("0:00:02.00", "0:00:02.00", "0:00:02.40", "0:00:02.20")
N = 4
PRESSING = ("musicbrainz_albumid", "label", "catalognumber", "barcode", "releasecountry", "asin",
            "discogs_release_id")


def secs(k):
    """Disc k's files' lengths, s (each disc its own)."""
    return [20 + k, 25 + 2 * k, 30 + 3 * k, 35 + k]


def toc_sectors(k):
    """Disc k's tracks on the CD, sectors: each file and the next track's pre-gap EAC left out."""
    s = secs(k)
    return [x * 75 + g for x, g in zip(s, GAPS + (0,))]


def eac_log(k, gaps_left_out=True):
    """Disc k's EAC log, as EAC 0.99 writes it (CRLF lines, a TOC table, each track's pre-gap)."""
    lens = toc_sectors(k)
    starts = [sum(lens[:i]) for i in range(N)]
    rows = "\n".join(f"        {i + 1}  |  0:00.00 |  0:00.00 |     {s:>6}    |    {s + n - 1:>6}   "
                     for i, (s, n) in enumerate(zip(starts, lens)))
    tracks = "\n\n".join(f"Track {i + 1:2d}\n\n     Filename D:\\Music\\{SET}\\{DISCS[k][0]}\\{i + 1:02d}.wav\n\n"
                         f"     Pre-gap length  {PREGAPS[i]}\n\n     Peak level 97.9 %\n     Copy CRC 70A171B{i}\n"
                         f"     Copy OK" for i in range(N))
    text = (f"Exact Audio Copy V0.99 prebeta 4 from 23. January 2008\n\nEAC extraction logfile from 8. January "
            f"2009, 16:07\n\n{ARTIST} / {DISCS[k][1]}\n\nUsed drive  : PIONEER DVD-RW  DVR-111D\n\n"
            f"Read mode               : Secure\nGap handling                                : "
            f"{'Left out' if gaps_left_out else 'Appended to previous track'}\n\n\nTOC of the extracted CD\n\n"
            f"     Track |   Start  |  Length  | Start sector | End sector \n"
            f"    ---------------------------------------------------------\n{rows}\n\n\n{tracks}\n\nEnd of status report\n")
    return text.replace("\n", "\r\n")


def log_toc(k):
    return ma._log_toc(eac_log(k))[0]


def disc_id(k):
    return ma.mb_discid(log_toc(k))


def index_ms(k):
    """Disc k's lengths as a database lists them (the CD's tracks, gaps included), ms."""
    return [round(s * 1000 / 75) for s in toc_sectors(k)]


def other_id(tag, k):
    return (f"{tag}{k}" + "x" * 30)[:27] + "-"


def build(tmp, enigma_ids=False, singles=True, twins=1, box_carrier=False):
    """The release index: the three single CDs (each carrying its disc ID), and TWINS 2-CD releases of
    discs 2 and 3 ("Enigma", another label's: its media carrying no disc ID, or ENIGMA_IDS other disc
    IDs). BOX_CARRIER: disc 2's disc ID on a 4-disc release of other discs instead of its single CD (a
    box holding it). {name: gid} ("enigma", "enigma2" ..)."""
    d = FakeDump(seed=5)
    out = {}
    if singles:
        for k, name in ((1, "birth"), (2, "vol1"), (3, "vol2")):
            out[name] = d.add_release(DISCS[k][1], [{"lengths": index_ms(k), "discid": disc_id(k)}])[1]
    if box_carrier:
        out["box"] = d.add_release("Anthology", [{"lengths": index_ms(2), "discid": disc_id(2)}] + [
            {"lengths": [61_000 + 1000 * j + 7000 * x for x in range(5)]} for j in range(3)])[1]
    for t in range(twins):
        out["enigma" + ("" if not t else str(t + 1))] = d.add_release("Enigma", [
            {"lengths": index_ms(k), "discid": other_id("ENIGMA", k) if enigma_ids else None} for k in (2, 3)])[1]
    dump = Path(tmp) / "dump.tar.bz2"
    d.write(dump)
    ri.default_index_path().unlink(missing_ok=True)
    ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
    return out


def mb_rel(gid, title, ks, barcode="8012345678901"):
    """A MusicBrainz release (as the local copy answers it) of discs KS, its own label and codes."""
    rel = t10.release(gid, title, [DISCS[k][2] for k in ks], barcode=barcode, artist=ARTIST,
                      lens={n: index_ms(k) for n, k in enumerate(ks)})
    rel["country"], rel["asin"], rel["date"] = "IT", "B0000ENIGMA", "2003"
    rel["label-info"] = [{"label": {"name": "Birdland"}, "catalog-number": "BLJ 205"}]
    for n, k in enumerate(ks):
        rel["media"][n]["discs"] = []
    return rel


class BusyMB(t10.DiscHttp):
    """MusicBrainz busy (503) for its searches and disc ID look-ups - its releases answered, as the
    local copy answers them; DISCIDS {disc ID: [(release id, position, audio discs)]} answers the
    disc ID look-ups instead when given, SEARCH its searches (by title, DiscHttp's)."""

    def __init__(self, discids=None, search=False, **kw):
        super().__init__(**kw)
        self.discids, self.search = discids, search

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/discid/" in url:
            self.calls.append((host, url))
            if self.discids is None:
                raise ma.ProviderUnavailable("mb", "rate_limited", "HTTP 503")
            did = url.split("/ws/2/discid/")[1].split("?")[0]
            rels = [{"id": rid, "title": rid, "media": [
                {"position": p, "format": "CD", "discs": [{"id": did}] if p == pos else []}
                for p in range(1, n + 1)]} for rid, pos, n in self.discids.get(did, ())]
            return {"id": did, "releases": rels} if rels else None
        if host == "mb" and not self.search and ("query=" in url or "/ws/2/release/?" in url):
            self.calls.append((host, url))
            raise ma.ProviderUnavailable("mb", "rate_limited", "HTTP 503")
        return super().get_json(url, host)


class GreatSessionsBase(te.Base):
    def setUp(self):
        super().setUp()
        engine._INDEX_CONN.__dict__.clear()
        ri.default_index_path().unlink(missing_ok=True)
        getattr(ma, "_GAPS_LEFT_OUT", {}).clear()       # (TOC-6: what earlier tests' logs said)

    def tearDown(self):
        engine._INDEX_CONN.__dict__.clear()
        super().tearDown()

    def great_sessions(self, gaps_left_out=True, logs=(1, 2, 3), scans=True, names=None, only=(1, 2, 3)):
        """The case's folders (NAMES {disc: folder name} renaming some; ONLY the discs there)."""
        top = self.lib / ARTIST / SET
        for k, (name, album, word) in DISCS.items():
            if k not in only:
                continue
            name = (names or {}).get(k, name)
            for i, s in enumerate(secs(k)):
                flac(top / name, f"{i + 1:03d}.{word[0]}.flac", s, freq=300 + 90 * k + 10 * i, title=f"{word} {i}",
                     album=album, albumartist=ARTIST, artist=ARTIST, track=str(i + 1))
            if k in logs:
                (top / name / "misc").mkdir()
                (top / name / "misc" / f"{ARTIST} - {album}.log").write_bytes(
                    eac_log(k, gaps_left_out).encode("ascii"))
        if 1 not in only:
            return top
        (top / DISCS[1][0] / "covers").mkdir()
        for k in (1, 2, 3) if scans else ():
            (top / DISCS[1][0] / "covers" / f"Great_Sessions_cd_0{k}_cover.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        return top

    def releases(self, gids):
        return [mb_rel(gids[x], "Enigma", (2, 3)) for x in gids if x.startswith("enigma")] + [
            mb_rel(gids[n], DISCS[k][1], (k,), barcode=f"72435{k}0117{k}7") for n, k in
            (("birth", 1), ("vol1", 2), ("vol2", 3)) if n in gids]

    def written(self, props):
        """[(the album's folders, tier, release ID, {pressing field written})] of each album planned."""
        out = []
        for p in props:
            if not p.files:
                continue
            fields = {k for t in p.targets or () for k in PRESSING if t.get(k)}
            out.append((tuple(sorted({Path(f).parent.name for f in p.files})), p.status,
                        pl.tier_of(p) if p.status == "identified" else "", str(p.release_id or ""), fields))
        return sorted(out)


class TOC6_GapsLeftOut(GreatSessionsBase):
    """TOC-6: the case's logs say "Gap handling : Left out" - each file is its CD track less the next
    track's pre-gap - and were taken for another rip's (TOC-1's fit to the sector), their disc IDs never
    read: the root cause of the disc IDs going unused."""

    def infos(self, d):
        return [ma.read_file(f) for f in sorted(Path(d).glob("*.flac"))]

    def test_TOC6_a_gaps_left_out_log_fits_its_files(self):
        top = self.great_sessions()
        for k, (name, _album, _w) in DISCS.items():
            logs = ma.rip_logs(top / name)
            self.assertEqual([x["toc"] for x in logs], [log_toc(k)])
            kept, foreign = ma.fitting_logs([(None, dict(i, disc_eff=1)) for i in self.infos(top / name)], logs)
            self.assertEqual((len(kept), foreign), (1, []), name)

    def test_TOC6_the_album_reads_its_logs_disc_id(self):
        top = self.great_sessions()
        album = ma.read_album(top / DISCS[2][0], SET, DISCS[2][0])
        self.assertEqual((album["tocs"].get(1), album["tocs_fit"]), (log_toc(2), [1]))

    def test_TOC6_files_shorter_by_other_amounts_still_another_rip(self):
        # (the log appends the gaps - its files would be each track whole - or lists other pre-gaps)
        top = self.great_sessions(gaps_left_out=False)
        logs = ma.rip_logs(top / DISCS[1][0])
        kept, foreign = ma.fitting_logs([(None, dict(i, disc_eff=1)) for i in self.infos(top / DISCS[1][0])], logs)
        self.assertEqual((kept, len(foreign)), ([], 1))
        other = eac_log(3).replace("Pre-gap length  0:00:02.40", "Pre-gap length  0:00:04.40")
        toc, _data = ma._log_toc(other)
        getattr(ma, "_GAPS_LEFT_OUT", {}).pop(toc, None)
        (top / DISCS[3][0] / "misc" / f"{ARTIST} - {DISCS[3][1]}.log").write_text(other)
        logs = ma.rip_logs(top / DISCS[3][0])
        kept, foreign = ma.fitting_logs([(None, dict(i, disc_eff=1)) for i in self.infos(top / DISCS[3][0])], logs)
        self.assertEqual((kept, len(foreign)), ([], 1))


def discs_of(p):
    """{folder name: {disc number written}} of an album planned."""
    out = {}
    for f, t in zip(p.files, p.targets or ()):
        out.setdefault(Path(f).parent.name, set()).add((t.get("discnumber") or [""])[0])
    return out


# (two of the case's discs in folders not numbered as discs - "Vol.1", "Vol.2" - two albums SET-1 may join;
# the case's own "CD2", "CD3" beside "CD1" are their set's discs 2 and 3: SET0_* below)
VOLS = {2: "Vol.1", 3: "Vol.2"}


class SET1_PRF1_LengthsWriteNoPressing(GreatSessionsBase):
    """SET-1 (PRF-1, ORG-1; owner 2026-12-11, superseding decision 43's one holder "inferred"): a release
    the index finds by its discs' lengths alone - nothing of the copy proving it - is the album's tags,
    never that release's pressing."""

    def joined(self, props):
        return [p for p in props if p.files and len({Path(f).parent for f in p.files}) == 2]

    def test_SET1_PRF1_one_release_by_lengths_is_written_album_only(self):
        self.great_sessions(logs=(), names=VOLS, only=(2, 3))
        gids = build(self.tmp, singles=False)
        props = self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib)
        got = self.joined(props)
        self.assertEqual(len(got), 1, self.written(props))
        p = got[0]
        self.assertEqual((p.status, pl.tier_of(p), p.release_id, pl.pressing_tier_of(p)),
                         ("identified", "album_only", "", "original"), p.notes)
        self.assertEqual({k for t in p.targets for k in PRESSING if t.get(k)}, set())
        self.assertEqual({t.get("date", [""])[0] for t in p.targets}, {"1999-01-01"})   # (the album's first date)
        self.assertEqual({k for t in p.targets for k in ("media",) if t.get(k)}, set())
        self.assertEqual(discs_of(p), {VOLS[2]: {"1"}, VOLS[3]: {"2"}})
        self.assertEqual({t["album"][0] for t in p.targets}, {"Enigma"})
        self.assertTrue(any("(SET-1)" in n and "PRF-1" in n for n in p.notes), p.notes)
        a = pl.build([p], self.engine(BusyMB()).profile)["albums"][0]
        ch = {k for fe in a["files"] for k in fe.get("changes") or {}}
        self.assertFalse(ch & set(PRESSING), ch)

    def test_SET1_PRF1_several_pressings_alike_are_album_only(self):
        self.great_sessions(logs=(), names=VOLS, only=(2, 3))
        gids = build(self.tmp, singles=False, twins=2)
        props = self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib)
        got = self.joined(props)
        self.assertEqual(len(got), 1, self.written(props))
        p = got[0]
        self.assertEqual((p.status, pl.tier_of(p), p.release_id), ("identified", "album_only", ""), p.notes)
        self.assertEqual({k for t in p.targets for k in PRESSING if t.get(k)}, set())
        self.assertEqual(discs_of(p), {VOLS[2]: {"1"}, VOLS[3]: {"2"}})


class SET3_RipLogDiscIdsFirst(GreatSessionsBase):
    """SET-3: the rip logs' disc IDs are read and looked up in the local release index before SET-1
    joins folders by their lengths; a disc proven another release's medium refuses the join."""

    def shapes(self, eng):
        return sorted((Path(g.files[0]).parent.name, g.set_shape, len(g.siblings or ()))
                      for g in eng.albums_in(self.lib))

    def test_SET3_disc_ids_of_single_cds_refuse_a_join_by_lengths(self):
        self.great_sessions()
        gids = build(self.tmp)
        http = BusyMB(mb=self.releases(gids))
        eng = self.engine(http)
        # (no join: the three folders stay DSC-10's one set of disc folders, as their names say)
        self.assertEqual(self.shapes(eng), [(DISCS[k][0], "discs", 3) for k in (1, 2, 3)])
        self.assertEqual(http.calls, [])                 # (the local index answered: nothing asked online)
        got = self.written(eng.proposals(self.lib))
        self.assertFalse([w for w in got if w[3] == gids["enigma"] or len(w[0]) == 2], got)
        # (third review, 2026-12-11: above, SET-0's numbering refuses "Enigma" first; below only SET-3 does - the
        # same discs in two album folders, none numbered against it, under a parent named as a box, in which
        # SET-1 joins any release of its folders: each disc's rip-log disc ID is on its single CD, every disc of
        # the hypothesis so, and the parent does not name "Enigma")
        shutil.rmtree(self.lib)
        engine._INDEX_CONN.__dict__.clear()
        top = self.great_sessions(names=VOLS, only=(2, 3))
        top.rename(top.with_name(f"{SET} (Box Set)"))
        gids = build(self.tmp)
        http = BusyMB(mb=self.releases(gids))
        eng = self.engine(http)
        self.assertFalse([s for s in self.shapes(eng) if s[1] == "index"])
        self.assertEqual(http.calls, [])
        got = self.written(eng.proposals(self.lib))
        self.assertFalse([w for w in got if w[3] == gids["enigma"] or len(w[0]) == 2], got)

    def test_SET3_a_release_listing_other_disc_ids_where_a_proven_disc_sits_is_refused(self):
        # (disc 2's ID on a 4-disc box - no album of its own - and the 2-CD release lists other IDs there)
        self.great_sessions(names=VOLS, only=(2, 3))
        build(self.tmp, singles=False, box_carrier=True, enigma_ids=True)
        eng = self.engine(BusyMB(mb=[]))
        self.assertFalse([s for s in self.shapes(eng) if s[1] == "index"])

    def test_SET3_a_disc_id_on_a_box_does_not_refuse_a_release_listing_none(self):
        # (the same, the 2-CD release listing no disc ID: unknown, never against - and a box holding a
        # disc is no album of its own: the join by lengths stands, album only - SET-1; two album folders,
        # not the case's "CD2", "CD3" beside "CD1", which SET-0 keeps their set's)
        self.great_sessions(names=VOLS, only=(2, 3))
        build(self.tmp, singles=False, box_carrier=True)
        eng = self.engine(BusyMB(mb=[]))
        self.assertEqual([s for s in self.shapes(eng) if s[1] == "index"],
                         [(VOLS[2], "index", 2), (VOLS[3], "index", 2)])

    def test_SET3_disc_numbers_against_the_release_say_no_join(self):
        # (no logs: "CD2 - Vol.1" and "CD3 - Vol.2" taken as discs 1 and 2 while their "CD1" stands
        # beside them are no folders named as that release's discs; each disc an album of its own)
        self.great_sessions(logs=())
        build(self.tmp)
        eng = self.engine(BusyMB(mb=[]))
        self.assertFalse([s for s in self.shapes(eng) if s[1] == "index"])


class OUT4_OutageIsNoEvidence(GreatSessionsBase):
    """OUT-4: a rip-log disc ID the local index does not know, MusicBrainz not answering for it: the
    join by lengths it might have contradicted is not written - each disc planned alone, looked up again."""

    def test_OUT4_musicbrainz_busy_for_a_rip_log_disc_id_holds_the_join(self):
        self.great_sessions(names=VOLS, only=(2, 3))
        gids = build(self.tmp, singles=False)
        http = BusyMB(mb=self.releases(gids))             # (disc ID look-ups: 503)
        props = self.engine(http).proposals(self.lib)
        got = self.written(props)
        self.assertFalse([w for w in got if len(w[0]) == 2 or w[3] == gids["enigma"]], got)
        self.assertTrue(any("/ws/2/discid/" + disc_id(2) in u for _h, u in http.calls), http.calls)

    def test_SET3_musicbrainz_puts_a_rip_log_disc_id_on_other_releases(self):
        self.great_sessions(names=VOLS, only=(2, 3))
        gids = build(self.tmp, singles=False)
        on = {disc_id(k): [(f"mb-single-{k}", 1, 1)] for k in (1, 2, 3)}
        props = self.engine(BusyMB(mb=self.releases(gids), discids=on)).proposals(self.lib)
        got = self.written(props)
        self.assertFalse([w for w in got if len(w[0]) == 2 or w[3] == gids["enigma"]], got)

    def test_OUT4_musicbrainz_knowing_none_of_them_keeps_the_join_album_only(self):
        self.great_sessions(names=VOLS, only=(2, 3))
        gids = build(self.tmp, singles=False)
        props = self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib)
        got = [w for w in self.written(props) if len(w[0]) == 2]
        self.assertEqual(got, [((VOLS[2], VOLS[3]), "identified", "album_only", "", set())],
                         self.written(props))



# (second review, 2026-12-11) one album folder with its EAC log, its disc ID on the one release the index
# finds by its lengths
LONE = [40 + 3 * i for i in range(10)]


def lone_log():
    lens = [s * 75 for s in LONE]
    starts = [sum(lens[:i]) for i in range(len(lens))]
    rows = "\n".join(f"        {i + 1}  |  0:00.00 |  0:00.00 |     {s:>6}    |    {s + n - 1:>6}   "
                     for i, (s, n) in enumerate(zip(starts, lens)))
    return (f"Exact Audio Copy V0.99 prebeta 4\n\nEAC extraction logfile\n\nSome Artist / Lone Album\n\n"
            f"Read mode : Secure\nGap handling : Appended to previous track\n\nTOC of the extracted CD\n\n"
            f"     Track |   Start  |  Length  | Start sector | End sector \n"
            f"    ---------------------------------------------------------\n{rows}\n\nEnd of status report\n"
            ).replace("\n", "\r\n")


class IDX1_OneHolderCarryingTheDiscId(GreatSessionsBase):
    """IDX-1 (PRF-1, decision 53b, second review): the one release the index finds by an album's lengths
    whose medium carries the copy's own disc ID is proven by that disc ID, not found by lengths alone -
    written in full, as before 0.9.85, with MusicBrainz busy (the local index answers offline)."""

    def lone(self, carried=True, discids=None):
        d = self.lib / "Some Artist" / "Lone Album"
        for i, s in enumerate(LONE):
            flac(d, f"{i + 1:02d}.flac", s, freq=300 + 20 * i, title=f"Song {i}", album="Lone Album",
                 albumartist="Some Artist", artist="Some Artist", track=str(i + 1))
        (d / "rip.log").write_bytes(lone_log().encode())
        did = ma.mb_discid(ma._log_toc(lone_log())[0])
        dump = FakeDump(seed=7)
        gid = dump.add_release("Lone Album", [{"lengths": [s * 1000 for s in LONE],
                                               "discid": did if carried else None}],
                               barcode="0123456789012", catno="LA-1")[1]
        p = Path(self.tmp) / "dump.tar.bz2"
        dump.write(p)
        ri.default_index_path().unlink(missing_ok=True)
        ri.build_index(p, ri.default_index_path(), progress=_quiet, decompressor="python")
        rel = t10.release(gid, "Lone Album", ["Song"], barcode="0123456789012", artist="Some Artist",
                          lens={0: [s * 1000 for s in LONE]})
        return gid, [p for p in self.engine(BusyMB(mb=[rel], discids=discids)).proposals(self.lib) if p.files]

    def test_IDX1_PRF1_one_holder_carrying_the_rip_log_disc_id_is_proven(self):
        gid, props = self.lone()
        self.assertEqual(len(props), 1)
        p = props[0]
        self.assertEqual((p.status, pl.tier_of(p), p.release_id, pl.pressing_tier_of(p)),
                         ("identified", "exact", gid, "proven"), p.notes)
        self.assertIn("musicbrainz_albumid", {k for t in p.targets for k in PRESSING if t.get(k)})
        self.assertFalse(any("PRF-1, ORG-1" in n for n in p.notes), p.notes)

    def test_IDX1_PRF1_one_holder_carrying_no_disc_id_is_album_only(self):
        # (MusicBrainz answering for the rip log's disc ID, which the local index does not know: on no release -
        # third review, 2026-12-11: busy for it, OUT-4 holds the pick by lengths, below)
        _gid, props = self.lone(carried=False, discids={})
        p = props[0]
        self.assertEqual((p.status, pl.tier_of(p), p.release_id), ("identified", "album_only", ""), p.notes)
        self.assertEqual({k for t in p.targets for k in PRESSING if t.get(k)}, set())

    def test_OUT4_IDX1_one_holder_and_a_rip_log_disc_id_musicbrainz_could_not_check(self):
        _gid, props = self.lone(carried=False)
        p = props[0]
        self.assertEqual(p.status, "unresolved", p.notes)
        self.assertTrue(any("(OUT-4)" in n and "could not be checked" in n for n in p.notes), p.notes)


class SET0_NumberedDiscFoldersStayOneSet(GreatSessionsBase):
    """SET-0 / DSC-24 (second review, 2026-12-11): disc folders "CD2 - Vol.1" and "CD3 - Vol.2" beside
    their "CD1" are discs 2 and 3 of their set; a release holding their lengths as its discs 1 and 2 is
    not joined, even when no disc of them is an album of its own in the index."""

    def test_SET0_disc_folders_numbered_against_a_release_are_not_joined_by_it(self):
        self.great_sessions(logs=())
        gids = build(self.tmp, singles=False)
        eng = self.engine(BusyMB(mb=self.releases(gids), discids={}))
        self.assertFalse([g for g in eng.albums_in(self.lib) if g.set_shape == "index"])
        props = [p for p in eng.proposals(self.lib) if p.files]
        self.assertFalse([w for w in self.written(props) if len(w[0]) == 2 or w[3] == gids["enigma"]],
                         self.written(props))
        for p in props:
            self.assertNotIn("Enigma", {(t.get("album") or [""])[0] for t in p.targets or ()}, p.notes)

    def test_SET0_disc_folders_numbered_as_the_release_are_still_its_discs(self):
        # (the folders' numbers its discs' - "CD1 - Vol.1", "CD2 - Vol.2" alone: one album of the release,
        # album only - found by lengths alone)
        self.great_sessions(logs=(), names={2: "CD1 - Vol.1", 3: "CD2 - Vol.2"}, only=(2, 3))
        gids = build(self.tmp, singles=False)
        props = [p for p in self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib) if p.files]
        self.assertEqual(self.written(props), [(("CD1 - Vol.1", "CD2 - Vol.2"), "identified", "album_only", "", set())])
        self.assertEqual(discs_of(props[0]), {"CD1 - Vol.1": {"1"}, "CD2 - Vol.2": {"2"}})


class SET1_TagMendersOwnInferredPick(GreatSessionsBase):
    """SET-1 / IDX-1 (PRF-1, second review, 2026-12-11): the release ID 0.9.40 wrote from lengths alone
    (TAGMENDER_PRESSING=inferred) is TagMender's own guess, never "the release your files name": a
    second plan weighs the copy's rip-log disc IDs against it and writes no pressing of it."""

    def tag_as_0940(self, top, gid, names=None):
        from mutagen.flac import FLAC
        for k in (2, 3):
            for f in (top / (names or {}).get(k, DISCS[k][0])).glob("*.flac"):
                a = FLAC(f)
                a["musicbrainz_albumid"], a["album"], a["tagmender_pressing"] = gid, "Enigma", "inferred"
                a["discnumber"], a["label"], a["catalognumber"] = str(k - 1), "Birdland", "BLJ 205"
                a["releasecountry"] = "IT"
                a.save()

    def test_SET1_PRF1_an_inferred_release_id_tagmender_wrote_is_no_files_named_release(self):
        top = self.great_sessions()
        gids = build(self.tmp)
        self.tag_as_0940(top, gids["enigma"])
        self.assertEqual(engine._files_named(list((top / DISCS[2][0]).glob("*.flac"))[:1]), set())
        props = [p for p in self.engine(BusyMB(mb=self.releases(gids))).proposals(self.lib) if p.files]
        got = self.written(props)
        # (the folders TagMender's own tags group as "Enigma" discs 1 and 2: no pressing, no album of it)
        self.assertFalse([w for w in got if w[3] == gids["enigma"] or w[4] or
                          (len(w[0]) == 2 and w[1] == "identified")], got)

    def test_SET0_IDX1_disc_folders_tagmender_tagged_as_its_discs_are_not_that_release(self):
        # (no logs: the folders "CD2 - Vol.1", "CD3 - Vol.2" 0.9.40 tagged as "Enigma" discs 1 and 2 - one
        # album by those tags - are their set's discs 2 and 3: not taken as Enigma by IDX-1 either)
        top = self.great_sessions(logs=())
        gids = build(self.tmp, singles=False)
        self.tag_as_0940(top, gids["enigma"])
        props = [p for p in self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib)
                 if p.files]
        self.assertFalse([w for w in self.written(props) if w[1] == "identified"], self.written(props))
        # (third review, 2026-12-11: above, SET-0's numbering alone refuses "Enigma"; below no folder is
        # numbered - one folder, its discs told by the disc numbers 0.9.40 wrote with its inferred "Enigma" - so
        # only _files_named stands between TagMender's own guess and "the release your files name")
        shutil.rmtree(self.lib)
        engine._INDEX_CONN.__dict__.clear()
        d = self.lib / ARTIST / "Enigma"
        for k in (2, 3):
            for i, sec in enumerate(secs(k)):
                flac(d, f"{k - 1}-{i + 1:02d}.flac", sec, freq=300 + 90 * k + 10 * i, title=f"T{k}{i}",
                     album="Enigma", albumartist=ARTIST, artist=ARTIST, track=str(i + 1), disc=str(k - 1))
        gids = build(self.tmp, singles=False)
        from mutagen.flac import FLAC
        for f in d.glob("*.flac"):
            a = FLAC(f)
            a["musicbrainz_albumid"], a["tagmender_pressing"], a["label"] = gids["enigma"], "inferred", "Birdland"
            a.save()
        props = [p for p in self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib)
                 if p.files]
        self.assertFalse([w for w in self.written(props) if w[3] or w[4]], self.written(props))

    def test_SET1_PRF1_an_inferred_pick_without_logs_is_not_written_in_full_again(self):
        names = {2: "CD1 - Vol.1", 3: "CD2 - Vol.2"}
        top = self.great_sessions(logs=(), names=names, only=(2, 3))
        gids = build(self.tmp, singles=False)
        self.tag_as_0940(top, gids["enigma"], names)
        props = [p for p in self.engine(BusyMB(mb=self.releases(gids), discids={})).proposals(self.lib)
                 if p.files]
        self.assertFalse([w for w in self.written(props) if w[4] or w[3]], self.written(props))

BOX_ID = 11326211


def dg_box(rid=BOX_ID, title=SET, discs=(1, 2, 3)):
    """Discogs's entry of the box: three CDs in a slipcase, the single CDs' tracks, its own barcode."""
    tl = []
    for n, k in enumerate(discs, 1):
        word = DISCS[k][2]
        for i, ms in enumerate(index_ms(k)):
            tl.append({"type_": "track", "position": f"{n}-{i + 1}", "title": f"{word} {i}",
                       "duration": f"{ms // 60000}:{ms // 1000 % 60:02d}"})
    return {"id": rid, "title": title, "year": 2005, "released": "2005", "country": "Europe",
            "uri": f"https://www.discogs.com/release/{rid}", "artists": [{"name": ARTIST, "id": 23755}],
            "labels": [{"name": "Blue Note", "catno": "0946 3 52767 2 5"}],
            "identifiers": [{"type": "Barcode", "value": "094635276725"}],
            "genres": ["Jazz"], "styles": ["Cool Jazz"],
            "formats": [{"name": "CD", "qty": str(len(discs)), "descriptions": ["Compilation"]},
                        {"name": "Box Set", "qty": "1", "descriptions": []}],
            "tracklist": tl}


class DSC24_SetNamedByItsFolder(GreatSessionsBase):
    """DSC-24: a parent folder whose sub-folders are its discs "CDn - Title" (no music of its own) is one
    album named after it - looked up as its artist and its name, its discs in CDn order - when a release
    of that name holds every folder's disc at its number; each disc's own disc ID proving its single CD
    (which the box holds) is no other album: the box, album only."""

    def singles_answered(self, gids):
        return {disc_id(k): [(gids[n], 1, 1)] for k, n in ((1, "birth"), (2, "vol1"), (3, "vol2"))}

    def plan_one(self, search, dg, scans=True):
        self.great_sessions(scans=scans)
        gids = build(self.tmp)
        http = BusyMB(mb=self.releases(gids), discids=self.singles_answered(gids), dg=dg, search=search)
        return gids, [p for p in self.engine(http).proposals(self.lib) if p.files]

    def assert_box(self, props):
        self.assertEqual(len(props), 1, self.written(props))
        p = props[0]
        self.assertEqual((p.status, pl.tier_of(p), p.release_id), ("identified", "album_only", ""), p.notes)
        self.assertEqual({t["album"][0] for t in p.targets}, {SET})
        self.assertEqual(discs_of(p), {DISCS[k][0]: {str(k)} for k in (1, 2, 3)})
        self.assertEqual({t.get("totaldiscs", [""])[0] for t in p.targets}, {"3"})
        self.assertEqual({k for t in p.targets for k in PRESSING if t.get(k)}, set())   # (no ID manufactured)
        self.assertTrue(any("DSC-24" in n for n in p.notes), p.notes)
        return p

    def test_DSC24_the_parent_is_one_album_found_by_its_name(self):
        # (MusicBrainz answering: each disc alone is its single CD, proven by its disc ID - the set's name
        # finds the box holding them, its own pressing unproven: album only)
        _gids, props = self.plan_one(True, [dg_box()])
        self.assert_box(props)

    def test_DSC24_musicbrainz_busy_the_set_is_found_on_discogs_by_its_name(self):
        # (the case: MusicBrainz's searches answering 503, its disc IDs answered locally)
        _gids, props = self.plan_one(False, [dg_box()])
        p = self.assert_box(props)
        self.assertTrue(any("(OUT-1)" in n for n in p.notes), p.notes)

    def tag_as_the_case(self, top, gid, mark="inferred"):
        """The case's own tags (2026-12-12): 0.9.40's job wrote its guess "Enigma" on CD2 and CD3 - as that
        release's discs 1 and 2 of 2 - each with its own album title and year, and CD1 as disc 1 of 1."""
        from mutagen.flac import FLAC
        for k, (disc, total, album, date) in {1: ("1", "1", "Birth of the Cool", "1957-02"),
                                              2: ("1", "2", "Volume One", "1952"),
                                              3: ("2", "2", "Volume Two", "1953")}.items():
            for f in (top / DISCS[k][0]).glob("*.flac"):
                a = FLAC(f)
                a["discnumber"], a["totaldiscs"], a["disctotal"] = disc, total, total
                a["album"], a["date"] = album, date
                if mark:
                    a["tagmender"] = "Partial"
                if k > 1:
                    a["musicbrainz_albumid"], a["label"], a["catalognumber"] = gid, "Birdland", "BLJ 205"
                    if mark:
                        a["tagmender_pressing"] = mark
                a.save()

    def plan_tagged(self, search=True, mark="inferred"):
        top = self.great_sessions()
        gids = build(self.tmp)
        self.tag_as_the_case(top, gids["enigma"], mark)
        http = BusyMB(mb=self.releases(gids), discids=self.singles_answered(gids), dg=[dg_box()], search=search)
        return gids, [p for p in self.engine(http).proposals(self.lib) if p.files]

    def test_DSC24_disc_numbers_of_tagmenders_own_guess_do_not_hide_the_set(self):
        # (the real folder: TagMender's guess numbered CD2 and CD3 as "Enigma" discs 1 and 2, against their
        # folders - its own guess is no evidence, so the set's name is searched for all the same)
        _gids, props = self.plan_tagged()
        self.assert_box(props)

    def test_DSC24_tagmenders_own_guess_and_musicbrainz_busy(self):
        _gids, props = self.plan_tagged(search=False)
        self.assert_box(props)

    def test_DSC10_disc_numbers_another_tagger_wrote_still_count(self):
        # (the same numbers: TagMender's guess is no evidence; with no mark of it they are yours or another
        # tagger's, and against the folders' numbers no whole-set search is tried, as before)
        import exclusions
        for mark, shape in (("inferred", "discs"), ("", "numbered")):
            with self.subTest(mark=mark):
                shutil.rmtree(self.lib, ignore_errors=True)
                top = self.great_sessions()
                self.tag_as_the_case(top, "ef107a09-9d28-4193-b08b-fa57d03d9765", mark)
                dirs = sorted(d for d in top.iterdir() if d.is_dir())
                found = {d: sorted(d.glob("*.flac")) for d in dirs}
                files = [f for d in dirs for f in found[d]]
                metas = {f: exclusions.read_meta(f) for f in files}
                keys = engine.album_keys(files, top, metas)
                self.assertEqual(engine.release_set_shape(top, dirs, files, keys, metas, found), shape)

    def test_DSC24_a_release_of_that_name_holding_the_discs_in_another_order_is_not_the_set(self):
        # (Discogs's "Great Sessions" holds Vol. 2 as its disc 2: the folders' CDn are not its discs - each
        # disc stays its own single CD, proven)
        gids, props = self.plan_one(True, [dg_box(discs=(1, 3, 2))])
        self.assertEqual(self.written(props), [((DISCS[k][0],), "identified", "exact", gids[n], set(PRESSING) - {
            "discogs_release_id"}) for k, n in ((1, "birth"), (2, "vol1"), (3, "vol2"))])

    def test_DSC24_discs_each_proven_their_own_cd_need_the_sets_name_twice(self):
        # (no scan named after the set: folders each proven a release of their own stay a series' volumes,
        # as DSC-10 keeps them - the folder's name alone does not search for a set of them)
        gids, props = self.plan_one(True, [dg_box()], scans=False)
        self.assertEqual([w[:4] for w in self.written(props)], [((DISCS[k][0],), "identified", "exact", gids[n])
                                                                 for k, n in ((1, "birth"), (2, "vol1"), (3, "vol2"))])

    def test_DSC24_needs_a_folder_named_as_a_set(self):
        self.assertTrue(engine._disc_set_named(self.lib / SET, [
            engine.Group(self.lib / SET / DISCS[k][0], [self.lib / SET / DISCS[k][0] / "01.flac"], [])
            for k in (1, 2, 3)]))
        # (a gap in the numbers, a folder of no disc's name, a parent named as a disc: no named set)
        for names, parent in ((("CD1 - A", "CD3 - B"), SET), (("CD1 - A", "Bonus"), SET),
                              (("CD1 - A", "CD2 - B"), "CD 1")):
            parts = [engine.Group(self.lib / parent / n, [self.lib / parent / n / "01.flac"], []) for n in names]
            self.assertFalse(engine._disc_set_named(self.lib / parent, parts), (names, parent))

if __name__ == "__main__":
    unittest.main()
