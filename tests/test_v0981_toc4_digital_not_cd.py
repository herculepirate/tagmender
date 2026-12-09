"""TOC-4 (2026-12-09, open to the owner; ARCHITECTURE_V2 decision 49): a copy that is no CD rip - two or
more of its CD-quality lossless tracks not whole CD sectors - has no disc ID rebuilt from its lengths, on
any disc. A download made from the CD's master can have the CD's lengths, whole sectors, on some discs;
the TOC rebuilt from them is the CD's, its disc ID the physical box's, but the copy is not that box.
Found on Nektar - Remember The Future [50th Annv 4CD] (the owner's real test, 2026-12-09): the 2023
digital release (4 "Digital Media", no barcode), discs 3 and 4 whole sectors, their disc IDs the 4CD +
Blu-ray box's - written as that box, exact, in place of the files' own MusicBrainz release ID (as_is),
and as that box, exact, with the IDs stripped (no_ids).
Synthetic albums, mocked providers: a digital release and a physical box with the same track lengths;
the files name the digital one (as_is) or none (no_ids); with and without the local release index."""
import subprocess
import sys
import unittest
import urllib.parse as up
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
from test_release_index import FakeDump, _quiet  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
import engine  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST, TITLE = "Band N", "Recall the Future"
DIG, BOX = "d1d1d1d1-0000-4000-8000-000000000001", "b0b0b0b0-0000-4000-8000-000000000002"
BOX_BARCODE = "5013929484696"
OTHER_DISCID = "AAAAAAAAAAAAAAAAAAAAAAAAAAA-"
# disc 1: not whole CD sectors (the download's own cut); disc 2: whole sectors (the CD master's lengths)
DISC1 = [10.01, 20.02, 30.03]
DISC2 = [11.0, 21.0, 31.0]


def _flac(path, secs, freq, **meta):
    path.parent.mkdir(parents=True, exist_ok=True)
    tags = sum((["-metadata", f"{k}={v}"] for k, v in meta.items()), [])
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={secs}",
                    "-ar", "44100", "-ac", "1", "-sample_fmt", "s16", *tags, str(path), "-y"], check=True)


def _release(rid, fmt, barcode, catno, discids):
    rel = te.mb_release(rid, ARTIST, TITLE, country="GB", catno=catno)
    rel.update({"date": "2023-11-24", "barcode": barcode,
                "release-group": {"id": "rg-recall", "primary-type": "Album", "secondary-types": [],
                                  "first-release-date": "1973"}})
    rel["media"] = [{"format": fmt, "position": n, "discs": [{"id": d}] if d else [], "tracks": [
        {"id": f"{rid}-{n}-t{i}", "position": i + 1, "title": f"S{n}{i}", "length": round(s * 1000),
         "recording": {"id": f"rec-{n}-{i}", "title": f"S{n}{i}"}} for i, s in enumerate(lens)]}
        for n, (lens, d) in enumerate(zip((DISC1, DISC2), discids), 1)]
    return rel


class _Http(te.FakeHttp):
    """MusicBrainz: the search (whole track counts), each release, and the disc ID look-up (the
    releases whose media carry it)."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/discid/" in url:
            self.calls.append((host, url))
            did = url.split("/ws/2/discid/")[1].split("?")[0]
            rels = [r for r in self.mb.values() if any(did == d["id"] for m in r["media"] for d in m["discs"])]
            return {"id": did, "releases": rels} if rels else None
        if host == "mb" and "/ws/2/release/?" in url:
            self.calls.append((host, url))
            q = up.unquote(url.split("query=")[1].split("&")[0])
            return {"releases": [{"id": r["id"], "track-count": sum(len(m["tracks"]) for m in r["media"]),
                                  "release-group": dict(r["release-group"])}
                                 for r in self.mb.values() if r["title"] in q]}
        return super().get_json(url, host)


def disc_id(folder):
    fs = sorted(folder.glob("*.flac"))
    toc = ma.disc_tocs([(f, dict(ma.read_file(f), disc_eff=1)) for f in fs]).get(1)
    return ma.mb_discid(toc) if toc else None


class _Copy:
    dig, box = DIG, BOX

    def copy(self, own_id=None):
        """The digital release's files as another tagger (Picard) tagged them; OWN_ID: their
        MusicBrainz release ID (None: stripped). Disc 2's disc ID: self.did2."""
        top = self.lib / ARTIST / f"1973 - {TITLE} [50th Annv 2CD]"
        for n, lens in enumerate((DISC1, DISC2), 1):
            for i, s in enumerate(lens):
                meta = {"title": f"S{n}{i}", "album": f"{TITLE} [50th Annv 2CD]", "albumartist": ARTIST,
                        "artist": ARTIST, "track": str(i + 1), "disc": f"{n}/2", "media": "Digital Media",
                        "date": "2023-11-24", "label": "Red Records"}
                if own_id:
                    meta.update({"musicbrainz_albumid": own_id, "musicbrainz_releasegroupid": "rg-recall"})
                _flac(top / f"Disc {n:02d}" / f"{n}{i + 1:02d}.flac", s, 300 + 40 * n + 10 * i, **meta)
        self.did2 = disc_id(top / "Disc 02")
        self.assertTrue(self.did2, "disc 2 is whole CD sectors: a TOC rebuilt from its lengths")
        self.assertIsNone(disc_id(top / "Disc 01"))
        return top

    def retag(self, top, own_id):
        """The files' MusicBrainz release ID set to OWN_ID (the index's gid of the digital release)."""
        import mutagen
        for f in top.rglob("*.flac"):
            m = mutagen.File(f)
            m["musicbrainz_albumid"] = own_id
            m.save()

    def plan_of(self):
        http = _Http(mb=[_release(self.dig, "Digital Media", "", "[none]", (None, None)),
                         _release(self.box, "CD", BOX_BARCODE, "ECLEC 1", (OTHER_DISCID, self.did2))])
        engine._INDEX_CONN.__dict__.clear()
        eng = self.engine(http)
        props = [p for p in eng.proposals(self.lib) if p.files]
        self.assertEqual(len(props), 1, [(p.source_dir, p.status) for p in props])
        p = props[0]
        build = pl.build([p], eng.profile)
        written = {k: {v for a in build["albums"] for fe in a["files"]
                       for v in ((fe.get("changes") or {}).get(k) or ())} for k in ("musicbrainz_albumid", "barcode")}
        return p, written

    def assertNotTheBox(self, p, written):
        self.assertNotIn(self.box, written["musicbrainz_albumid"], p.notes)
        self.assertNotIn(BOX_BARCODE, written["barcode"], p.notes)
        self.assertFalse(p.release_id == self.box and pl.tier_of(p) == "exact", (p.status, p.notes))
        self.assertNotIn(pl.pressing_tier_of(p), ("proven", "catalogue"), p.notes)
        self.assertFalse(any("TAG-3" in n and "replace" in n for n in p.notes or ()), p.notes)

    def check_no_ids(self, top):
        discs = [(top / d, sorted((top / d).glob("*.flac"))) for d in ("Disc 01", "Disc 02")]
        self.assertEqual(engine._disc_ids(discs), [None, None], "no disc ID of a copy that is no CD rip")
        p, written = self.plan_of()
        self.assertEqual(p.status, "identified", (p.reason, p.notes))
        self.assertNotTheBox(p, written)
        self.assertTrue(pl.tier_of(p) == "album_only" or p.release_id == self.dig, (pl.tier_of(p), p.release_id))
        return p

    def check_as_is(self):
        p, written = self.plan_of()
        self.assertNotTheBox(p, written)
        self.assertEqual(written["musicbrainz_albumid"] - {self.dig}, set(), "the files' own release ID stays")
        return p


class TOC4_DigitalCopyIsNoCD(_Copy, te.Base):
    """No release index: the search and MusicBrainz's disc ID look-up."""

    def test_TOC4_no_ids_never_the_physical_box_as_exact(self):
        self.check_no_ids(self.copy())

    def test_TOC4_as_is_keeps_the_files_own_release_id(self):
        self.copy(own_id=DIG)
        p = self.check_as_is()
        # (the folder's "2CD" against the tags' digital release: nothing of the copy decides - as before)
        self.assertNotEqual(p.status, "identified", p.notes)

    def test_TOC4_a_cd_rip_still_has_its_disc_ids(self):
        # (every track whole sectors: a CD rip - its rebuilt TOCs stand, on every disc)
        top = self.copy()
        for f in (top / "Disc 01").glob("*.flac"):
            f.unlink()
        for i, s in enumerate(DISC2):
            _flac(top / "Disc 01" / f"1{i + 1:02d}.flac", s + 1, 500 + 10 * i)
        discs = [(top / d, sorted((top / d).glob("*.flac"))) for d in ("Disc 01", "Disc 02")]
        self.assertTrue(all(engine._disc_ids(discs)), engine._disc_ids(discs))
        infos = [(f, dict(ma.read_file(f), disc_eff=n)) for n, (_d, fs) in enumerate(discs, 1) for f in fs]
        self.assertEqual(sorted(ma.merge_tocs(infos)), [1, 2])


class TOC4_DigitalSetJudgedWhole(_Copy, IDXBase):
    """Review 2026-12-09: a set of disc folders each planned alone first (DSC-10 "discs":
    Engine._release_set_groups, identify_all) - the download's whole-sector disc folder read alone
    looked like a CD rip, got its rebuilt disc ID and the box. TOC-4 is judged over the whole copy:
    every sibling disc folder of the set (Group.siblings). (IDXBase: no release index left behind.)"""

    def set_copy(self, own_id=None):
        parent = self.lib / ARTIST / f"{ARTIST} - 1973 - {TITLE} [FLAC]"
        for n, (lens, part) in enumerate(zip((DISC1, DISC2), ("Part One", "Part Two")), 1):
            for i, s in enumerate(lens):
                meta = {"title": f"S{n}{i}", "album": part, "albumartist": ARTIST, "artist": ARTIST,
                        "track": str(i + 1), "media": "Digital Media", "date": "2023-11-24"}
                if own_id:
                    meta["musicbrainz_albumid"] = own_id
                _flac(parent / f"Disc {n} - {part}" / f"{n}{i + 1:02d}.flac", s, 300 + 40 * n + 10 * i, **meta)
        self.did2 = disc_id(parent / "Disc 2 - Part Two")
        self.assertTrue(self.did2)
        return parent

    def plan_set(self):
        http = _Http(mb=[_release(self.dig, "Digital Media", "", "[none]", (None, None)),
                         _release(self.box, "CD", BOX_BARCODE, "ECLEC 1", (OTHER_DISCID, self.did2))])
        engine._INDEX_CONN.__dict__.clear()
        eng = self.engine(http)
        groups = eng.albums_in(self.lib)
        self.assertEqual({g.set_shape for g in groups}, {"discs"}, [(str(g.folder), g.set_shape, len(g.files)) for g in groups])
        self.assertEqual([engine._copy_files(g) for g in groups][0], [f for g in groups for f in g.files])
        props = [p for p in eng.proposals(self.lib) if p.files]
        build = pl.build(props, eng.profile)
        written = {k: {v for a in build["albums"] for fe in a["files"]
                       for v in ((fe.get("changes") or {}).get(k) or ())} for k in ("musicbrainz_albumid", "barcode")}
        for p in props:
            self.assertNotTheBox(p, written)
        self.assertFalse([u for _h, u in http.calls if "/ws/2/discid/" in u], "no disc ID of a download looked up")
        return props, written

    def test_TOC4_set_of_disc_folders_no_ids_never_the_box(self):
        self.set_copy()
        self.plan_set()

    def test_TOC4_set_of_disc_folders_as_is_keeps_the_files_own_release_id(self):
        self.set_copy(own_id=DIG)
        _props, written = self.plan_set()
        self.assertEqual(written["musicbrainz_albumid"] - {DIG}, set())


def per_track_cue(names):
    """A cue sheet of one file per track, each track at its file's start (INDEX 01 00:00:00), as
    foobar2000 or a download tool writes it: its TOC is nothing but the files' lengths."""
    return 'PERFORMER "Band N"\nTITLE "Recall"\n' + "".join(
        f'FILE "{n}" WAVE\n  TRACK {k + 1:02d} AUDIO\n    INDEX 01 00:00:00\n' for k, n in enumerate(names))


class TOC4_LengthsOnlyCueOfADownload(_Copy, IDXBase):
    """Recheck 2026-12-09: a per-track cue sheet beside the download's whole-sector disc gave the TOC
    the lengths give - merge_tocs dropped its own rebuilt TOC but took the cue's, and the box was
    written, proven. A cue sheet that carries nothing beyond the files' lengths is dropped too; one
    with more (an image's track starts) stays."""

    def test_TOC4_per_track_cue_of_a_download_proves_no_box(self):
        top = self.copy()
        (top / "Disc 02" / "Disc 02.cue").write_text(per_track_cue([f"2{i + 1:02d}.flac" for i in range(3)]))
        self.assertEqual(len(ma.cue_tocs(top / "Disc 02", [(f, ma.read_file(f)) for f in
                                                            sorted((top / "Disc 02").glob("*.flac"))])), 1)
        self.check_no_ids(top)
        album = ma.read_album(top, ARTIST, top.name)
        self.assertEqual(album["tocs"], {}, "no TOC of a download from its lengths, by any source")

    def test_TOC4_image_cue_with_its_track_starts_stays(self):
        # (a single-file image's cue: its INDEX 01 lines are the CD's track starts - more than lengths)
        infos = [(Path("/x/1.flac"), {"lossless": True, "rate": 44100, "bits": 16, "samples": 588 * 750 + 441,
                                      "secs": 10.01, "disc_eff": 1}) for _ in range(2)]
        infos[1] = (Path("/x/2.flac"), dict(infos[0][1]))
        img = (Path("/x/img.flac"), {"lossless": True, "rate": 44100, "bits": 16, "samples": 588 * 4500,
                                     "secs": 60.0, "disc_eff": 2})
        self.lib.mkdir(parents=True, exist_ok=True)
        (self.lib / "img.cue").write_text('FILE "img.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
                                          '  TRACK 02 AUDIO\n    INDEX 01 00:20:00\n  TRACK 03 AUDIO\n'
                                          '    INDEX 01 00:40:00\n')
        cue = ma.cue_tocs(self.lib, infos + [img], bare=False)
        self.assertEqual(len(cue), 1, "an image's cue is no per-track cue: kept")
        self.assertEqual(list(ma.merge_tocs(infos + [img], cue, no_cd=True).values()), [cue[1]])


class TOC4_SeparateCopiesNotPooled(_Copy, te.Base):
    """Recheck 2026-12-09: DSC-11's album folders whose names may be one release's ("Album [CD]" beside
    "Album [WEB]") are separate copies, not parts of one: a CD rip keeps its rebuilt disc ID whatever
    the download beside it is. Only the parts of one copy are pooled (discs, numbered, titled,
    discids, index), never "albums"."""

    def test_TOC4_cd_rip_beside_a_web_copy_keeps_its_disc_id(self):
        art = self.lib / ARTIST
        cd, web = art / "1973 - Recall [CD]", art / "1973 - Recall [WEB]"
        for i, s in enumerate(DISC2):
            meta = dict(title=f"S{i}", track=str(i + 1), album="Recall", albumartist=ARTIST, artist=ARTIST)
            _flac(cd / f"{i + 1:02d}.flac", s, 300 + 10 * i, **meta)
            _flac(web / f"{i + 1:02d}.flac", DISC1[i], 500 + 10 * i, **meta)
        eng = self.engine(_Http(mb=[]))
        groups = eng.albums_in(self.lib)
        gcd = next(g for g in groups if g.folder == cd)
        self.assertEqual(gcd.set_shape, "albums", [(g.folder.name, g.set_shape) for g in groups])
        self.assertEqual(engine._copy_files(gcd), list(gcd.files))
        self.assertTrue(engine._disc_ids([(cd, sorted(cd.glob("*.flac")))], engine._copy_files(gcd))[0])
        self.assertTrue(ma.read_album(cd, ARTIST, cd.name, copy_files=engine._copy_files(gcd))["tocs"])


class TOC4_DigitalCopyIsNoCDIndexed(_Copy, IDXBase):
    """The local release index holding both (the real case): the box's disc 2 carries the disc ID."""

    def index(self):
        d = FakeDump(seed=11)
        d.add("medium_format", id=5, name="Digital Media")
        ms = lambda lens: [round(s * 1000) for s in lens]  # noqa: E731
        _r, dig = d.add_release(TITLE, [{"lengths": ms(DISC1), "fmt": 5}, {"lengths": ms(DISC2), "fmt": 5}])
        _r, box = d.add_release(TITLE, [{"lengths": ms(DISC1), "discid": OTHER_DISCID},
                                        {"lengths": ms(DISC2), "discid": self.did2}], barcode=BOX_BARCODE,
                                catno="ECLEC 1")
        rows = d.rows["release"]
        rows[1][ri._COLS["release"]["release_group"]] = rows[0][ri._COLS["release"]["release_group"]]
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        self.dig, self.box = dig, box

    def test_TOC4_indexed_no_ids_never_the_physical_box_as_exact(self):
        top = self.copy()
        self.index()
        self.check_no_ids(top)

    def test_TOC4_indexed_as_is_keeps_the_files_own_release(self):
        top = self.copy()
        self.index()
        self.retag(top, self.dig)
        p = self.check_as_is()
        self.assertEqual((p.status, p.release_id), ("identified", self.dig), (p.reason, p.notes))


class TOC4_NotCdRip(unittest.TestCase):
    def info(self, samples, rate=44100, bits=16, lossless=True):
        return {"samples": samples, "rate": rate, "bits": bits, "lossless": lossless}

    def test_TOC4_two_tracks_off_the_sector_is_no_cd_rip(self):
        whole = [self.info(588 * 1000 + 588 * k) for k in range(6)]
        self.assertFalse(ma.not_cd_rip(whole))
        self.assertFalse(ma.not_cd_rip(whole + [self.info(588 * 900 + 7)]), "MED-24: one trimmed track")
        self.assertTrue(ma.not_cd_rip(whole + [self.info(588 * 900 + 7), self.info(588 * 901 + 9)]))

    def test_TOC4_hires_and_lossy_tracks_do_not_count(self):
        whole = [self.info(588 * 1000 + 588 * k) for k in range(3)]
        self.assertFalse(ma.not_cd_rip(whole + [self.info(96000 * 10 + 1, rate=96000, bits=24)] * 2))
        self.assertFalse(ma.not_cd_rip(whole + [self.info(441001, lossless=False)] * 2))

    def test_TOC4_merge_tocs_rebuilds_none_for_a_download_but_keeps_a_log_toc(self):
        d1 = [(None, dict(self.info(588 * 750 + 441), disc_eff=1, secs=10.01)) for _ in range(3)]
        d2 = [(None, dict(self.info(588 * (825 + k)), disc_eff=2, secs=11.0 + k)) for k in range(3)]
        self.assertIn(2, ma.disc_tocs(d1 + d2))
        self.assertEqual(ma.merge_tocs(d1 + d2), {})
        log_toc = ma.disc_tocs(d2)[2]
        self.assertEqual(ma.merge_tocs(d1 + d2, {"log": log_toc}), {2: log_toc})


if __name__ == "__main__":
    unittest.main()
