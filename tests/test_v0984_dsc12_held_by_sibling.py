# 0.9.84 DSC-12 / SET-0 (decision 52, docs/MATCHING_RULES.md): a release of two CDs split by an
# old job into two sibling album folders, "2010 - Blue Hours/Disc 01" and "2010 - Blue Hours
# ~128b/Disc 02", each planned from its own folder (two look-ups). SET-0 keeps each where it is,
# held with the folder beside it by every disc's track lengths (the release index) - and DSC-12
# said "disc 2 missing" of the one and "disc 1 missing" of the other, though the folder beside
# each holds that disc. Now the disc a tied sibling folder holds, by the index's hypothesis of the
# album's own release, is not missing; a disc nobody holds still is, and so is every disc when the
# index's release is not the album's. Synthetic data, a synthetic index, mocked MusicBrainz.
import os as _prf_os


def setUpModule():   # PRF-1: this file's fixtures carry no evidence of a copy - its picks tested
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"   # as exact (pre-PRF-1); its own tests only


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401
from test_release_index import FakeDump, _quiet  # noqa: E402
from test_v0868_med22c_layer_copies import Base  # noqa: E402
from test_version_folders import SetHttp, release  # noqa: E402
import engine  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST, TITLE = "Band Q", "Blue Hours"
D1, D2 = "2010 - Blue Hours", "2010 - Blue Hours ~128b"
OTHER_RID = "7e0c6a35-0d1f-4b9e-9a51-2f6c1c0b9d83"           # (not the index's release)
L1 = [5000 + 1000 * i for i in range(5)]
L2 = [11000 + 1000 * i for i in range(15)]
TAGS = {"album": TITLE, "albumartist": ARTIST, "artist": ARTIST, "date": "2010", "BARCODE": "5060000000017"}


def medium(pos, lens):
    return {"format": "CD", "position": pos, "track-count": len(lens), "tracks": [
        {"id": f"t{pos}-{i}", "position": i + 1, "number": str(i + 1), "title": f"D{pos} T{i + 1}", "length": ms,
         "recording": {"id": f"r{pos}-{i}", "title": f"D{pos} T{i + 1}", "isrcs": [f"QZBQ{pos}10{i:02d}"]}}
        for i, ms in enumerate(lens)]}


def two_cds(rid):
    """The release of two CDs (MusicBrainz RID)."""
    r = release(rid, [medium(1, L1), medium(2, L2)], date="2010", country="GB", catno="BQ2CD1",
                label="Synthetic Records", barcode=TAGS["BARCODE"])
    r["title"] = TITLE
    r["release-group"]["first-release-date"] = "1999"
    for ac in r["artist-credit"]:
        ac["name"] = ac["artist"]["name"] = ARTIST
        ac["artist"]["sort-name"] = "Q, Band"
        ac["artist"]["id"] = "band-q"
    return r


def write_halves(t, parent, first=D1, second=D2, discs=(1, 2)):
    """Disc 1 in PARENT/FIRST/Disc 01, disc 2 in PARENT/SECOND/Disc 02 (T: a Base). SECOND None:
    disc 1 alone. Returns the folders."""
    out = []
    for name, disc, lens, shift in ((first, 1, L1, 1), (second, 2, L2, 5)):
        if name is None or disc not in discs:
            continue
        d = parent / name
        for i, ms in enumerate(lens):
            t.track(d / f"Disc 0{disc}" / f"{100 * disc + 1 + i}.flac", i, 2, ms / 1000, hires=False, shift=shift,
                    **{**TAGS, "title": f"D{disc} T{i + 1}", "DISCNUMBER": str(disc), "track": str(i + 1),
                       "TRACKTOTAL": str(len(lens)), "ISRC": f"QZBQ{disc}10{i:02d}"})
        (d / "misc").mkdir(exist_ok=True)
        (d / "misc" / f"CD{disc}.log").write_text(f"log{disc}")
        out.append(d)
    return out


def build_index(tmp):
    """The local release index holding the two-CD release (by every disc's track lengths): its
    MusicBrainz ID."""
    dump = FakeDump(seed=7)
    dump.add("artist_credit", id=3, name=ARTIST)
    _rid, gid = dump.add_release(TITLE, [{"lengths": L1}, {"lengths": L2}], ac=3)
    path = Path(tmp) / "dump.tar.bz2"
    dump.write(path)
    forget_index()
    ri.build_index(path, ri.default_index_path(), progress=_quiet, decompressor="python")
    forget_index()
    return gid


def forget_index():
    engine._INDEX_CONN.__dict__.clear()
    engine._TIES.clear()
    engine._KID_SETS.clear()


def drop_index():
    forget_index()
    try:
        ri.default_index_path().unlink(missing_ok=True)
    except OSError:
        pass


class HeldBySibling(Base):
    def setUp(self):
        super().setUp()
        self.parent = self.lib / ARTIST
        self.addCleanup(drop_index)

    def eng(self, rid):
        return self.moving(SetHttp(mb=[two_cds(rid)]))

    def apart(self, folders, rid):
        """Each folder planned from itself, as two look-ups of the app plan them: its album."""
        keys = [self.eng(rid).listing(str(d))["albums"][0]["key"] for d in folders]
        out = []
        for d, k in zip(folders, keys):
            last = {}
            e = self.eng(rid)
            e.listed_keys = set(keys)
            e.plan_each(str(d), [k], lambda kk, p: last.__setitem__(kk, p))
            [p] = last.values()
            [a] = p["albums"]
            out.append(a)
        return out

    @staticmethod
    def missing(a):
        return [n for n in a["notes"] if "missing (DSC-12)" in n]

    def test_DSC12_set_kept_sibling_holds_disc(self):
        a, b = write_halves(self, self.parent)
        gid = build_index(self.tmp)
        first, second = self.apart([a, b], gid)
        for x, sib, held in ((first, D2, [2]), (second, D1, [1])):
            with self.subTest(Path(x["source_dir"]).name):
                self.assertEqual(x["status"], "ready")
                self.assertEqual({fe["op"] for fe in x["files"]}, {"tag"})          # (SET-0: tagged in place)
                self.assertEqual(x["set_kept"], {"sibling": sib, "total": 2, "held": held})
                self.assertTrue(any("(SET-0)" in n and "by every disc's track lengths" in n for n in x["notes"]))
                self.assertEqual(self.missing(x), [])
                self.assertFalse(any("missing" in w for w in x.get("attention") or ()), x.get("attention"))

    def test_DSC12_index_release_differs_still_missing(self):
        """The index's release that holds both folders is not the one the album is identified as:
        its sibling's disc is no disc of the album's release - still missing."""
        a, b = write_halves(self, self.parent)
        build_index(self.tmp)
        first, second = self.apart([a, b], OTHER_RID)
        for x, gone in ((first, "disc 2 missing (DSC-12)"), (second, "disc 1 missing (DSC-12)")):
            with self.subTest(Path(x["source_dir"]).name):
                self.assertEqual({fe["op"] for fe in x["files"]}, {"tag"})
                self.assertNotIn("held", x["set_kept"])
                self.assertEqual(self.missing(x), [gone])

    def test_DSC12_sibling_tagged_another_disc_holds_nothing(self):
        """A release whose two discs have the same track lengths; the folder beside disc 1 is a
        second copy of disc 1 (its files tagged disc 1). The index's hypothesis may place it as
        disc 2 by lengths alone - the sibling's own disc numbers say otherwise: disc 2 is still
        missing (review 2026-12-10)."""
        dump = FakeDump(seed=7)
        dump.add("artist_credit", id=3, name=ARTIST)
        _rid, gid = dump.add_release(TITLE, [{"lengths": L2}, {"lengths": L2}], ac=3)
        path = Path(self.tmp) / "dump.tar.bz2"
        dump.write(path)
        forget_index()
        ri.build_index(path, ri.default_index_path(), progress=_quiet, decompressor="python")
        forget_index()
        a, b = self.parent / D1, self.parent / "Late Session"
        for d in (a, b):
            for i, ms in enumerate(L2):
                self.track(d / "Disc 01" / f"{101 + i}.flac", i, 2, ms / 1000, hires=False, shift=1,
                           **{**TAGS, "title": f"D1 T{i + 1}", "DISCNUMBER": "1", "track": str(i + 1),
                              "TRACKTOTAL": str(len(L2)), "ISRC": f"QZBQ110{i:02d}"})
        r = two_cds(gid)
        r["media"] = [medium(1, L2), medium(2, L2)]
        keys = [self.moving(SetHttp(mb=[r])).listing(str(a))["albums"][0]["key"]]
        last = {}
        e = self.moving(SetHttp(mb=[r]))
        e.listed_keys = set(keys)
        e.plan_each(str(a), keys, lambda kk, p: last.__setitem__(kk, p))
        [x] = list(last.values())[0]["albums"]
        self.assertNotIn(2, (x.get("set_kept") or {}).get("held") or [])
        self.assertEqual(self.missing(x), ["disc 2 missing (DSC-12)"])

    def test_DSC12_lone_disc_still_missing(self):
        """Disc 1 alone, nothing beside it holding disc 2: disc 2 missing, as before."""
        [a] = write_halves(self, self.parent, second=None)
        gid = build_index(self.tmp)
        [x] = self.apart([a], gid)
        self.assertNotIn("held", x.get("set_kept") or {})
        self.assertEqual(self.missing(x), ["disc 2 missing (DSC-12)"])


if __name__ == "__main__":
    unittest.main()
