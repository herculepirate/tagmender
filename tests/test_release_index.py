"""Local release index (release_index.py) from a synthetic MusicBrainz dump.

    python3 -m unittest tests.test_release_index
"""
import hashlib
import io
import os
import random
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
import unittest
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import release_index as ri  # noqa: E402


def _esc(v):
    if v is None:
        return "\\N"
    s = str(v)
    return s.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


class FakeDump:
    """A tiny mbdump.tar.bz2 in the real layout (COPY text, schema-31 columns)."""

    FORMATS = {1: "CD", 2: '10"', 3: "DVD-Video", 4: "12\""}

    def __init__(self, seed=1):
        self.rng = random.Random(seed)
        self.rows = defaultdict(list)
        self.next = defaultdict(lambda: 1)
        for fid, name in self.FORMATS.items():
            self.add("medium_format", id=fid, name=name)
        self.add("release_status", id=1, name="Official")
        self.add("link_type", id=1, name="discogs")
        self.add("link_type", id=2, name="amazon asin")
        self.add("link", id=10, link_type=1)
        self.add("link", id=11, link_type=2)
        self.add("artist_credit", id=1, name="Miles Davis")
        self.add("artist_credit", id=2, name="Odd\tName \\ with\nescapes")

    def _id(self, table):
        i = self.next[table]
        self.next[table] += 1
        return i

    def add(self, table, **vals):
        row = [None] * ri._EXPECTED_NCOLS[table]
        for k, v in vals.items():
            row[ri._COLS[table][k]] = v
        self.rows[table].append(row)

    def disc(self, n):
        return [self.rng.randint(120_000, 600_000) for _ in range(n)]

    def add_release(self, title, media, barcode=None, catno=None, discogs=None,
                    ac=1, extra_url=None):
        """media: list of dicts {lengths, fmt=1, discid=None, pregap=None,
        data=0, title=None}.  Lengths of None mean unknown."""
        rid = self._id("release")
        rg = self._id("release_group")
        gid = "%08x-0000-4000-8000-%012x" % (rid, rid)
        self.add("release_group", id=rg, gid="%08x-1111-4000-8000-%012x" % (rg, rg))
        self.add("release", id=rid, gid=gid, name=title, artist_credit=ac,
                 release_group=rg, status=1, barcode=barcode)
        if catno:
            self.add("release_label", release=rid, catalog_number=catno)
        for d_id, link in ((discogs, 10), (extra_url, 11)):
            if d_id is None:
                continue
            uid = self._id("url")
            url = d_id if isinstance(d_id, str) else f"https://www.discogs.com/release/{d_id}"
            self.add("url", id=uid, url=url)
            self.add("l_release_url", link=link, entity0=rid, entity1=uid)
        for pos, m in enumerate(media, 1):
            mid = self._id("medium")
            lengths = m["lengths"]
            tracks = []
            if m.get("pregap"):
                tracks.append((0, m["pregap"], "f"))
            for i, ln in enumerate(lengths, 1):
                tracks.append((i, ln, "f"))
            for k in range(m.get("data", 0)):
                tracks.append((len(lengths) + 1 + k, 600_000, "t"))
            self.add("medium", id=mid, release=rid, position=pos, format=m.get("fmt", 1),
                     name=m.get("title") or "", track_count=len(tracks))
            for p, ln, data in tracks:
                self.add("track", medium=mid, position=p, length=ln, is_data_track=data)
            if m.get("discid"):
                cid = self._id("cdtoc")
                self.add("cdtoc", id=cid, discid=m["discid"])
                self.add("medium_cdtoc", medium=mid, cdtoc=cid)
        return rid, gid

    def write(self, path, order=None, timestamp="2026-12-05 00:22:21.855108+00",
              tail=b""):
        tables = sorted(set(self.rows) | ri.REQUIRED_TABLES | {"artist"})
        if order:
            tables = order + [t for t in tables if t not in order]
        with tarfile.open(path, "w:bz2") as tf:
            def put(name, data):
                ti = tarfile.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            put("TIMESTAMP", timestamp.encode() + b"\n")
            put("SCHEMA_SEQUENCE", b"31\n")
            for t in tables:
                rows = self.rows.get(t, [["x", "y"]] if t == "artist" else [])
                text = "".join("\t".join(_esc(v) for v in r) + "\n" for r in rows)
                put(f"mbdump/{t}", text.encode("utf-8"))
            if tail:
                put("mbdump/zzz_tail", tail)


def _discid(tag, i):
    return (f"{tag}{i:03d}" + "x" * 30)[:27] + "-"


def _quiet(_msg):
    pass


class Scenario:
    """The releases every build test uses."""

    def __init__(self):
        d = self.dump = FakeDump(seed=42)
        # 9-disc box with disc ids
        self.mono = [d.disc(n) for n in (6, 5, 5, 5, 6, 5, 4, 5, 6)]
        self.mono_rid, self.mono_gid = d.add_release(
            "The Original Mono Recordings",
            [{"lengths": L, "discid": _discid("MONO", i)} for i, L in enumerate(self.mono)],
            barcode="886973560529")
        # 70-disc box; its discs also on single-disc releases and a 5-disc set
        self.box = [d.disc(4 + i % 9) for i in range(70)]
        self.box_rid, _ = d.add_release(
            "The Complete Columbia Album Collection",
            [{"lengths": L, "discid": _discid("BOX", i)} for i, L in enumerate(self.box)],
            barcode="886975249220", catno="88697 52492 2", discogs=2027335,
            extra_url="https://www.amazon.com/dp/B002MZZ2YA")
        self.singles = []
        for i in range(0, 70, 7):
            jitter = [x + d.rng.randint(-300, 300) for x in self.box[i]]
            self.singles.append(d.add_release(f"Single album {i}", [{"lengths": jitter}])[0])
        self.oac_rid, _ = d.add_release(
            "Original Album Classics", [{"lengths": list(self.box[k])} for k in range(20, 25)])
        # 11 x 10" vinyl, no disc ids
        counts = [2, 2, 3, 2, 3, 2, 3, 4, 2, 2, 3]
        self.ten = [d.disc(n) for n in counts]
        self.ten[0] = [494_000, 802_000]
        self.ten_rid, self.ten_gid = d.add_release(
            "The Complete Prestige 10-Inch LP Collection",
            [{"lengths": L, "fmt": 2} for L in self.ten],
            discogs="https://www.discogs.com/Miles-Davis-Prestige/release/4471923")
        # 2 CDs + a DVD-Video
        self.cdv = [d.disc(7), d.disc(8)]
        self.cdv_rid, _ = d.add_release(
            "Live with video", [{"lengths": self.cdv[0]}, {"lengths": self.cdv[1]},
                                {"lengths": d.disc(3), "fmt": 3}])
        # pregap + enhanced-CD data track
        self.enh = d.disc(8)
        self.enh_rid, _ = d.add_release(
            "Enhanced", [{"lengths": self.enh, "pregap": 31_000, "data": 1}], ac=2)
        # one unknown length out of 10 (still matchable), and 5 of 10 (disc id only)
        self.gap = d.disc(10)
        g = list(self.gap)
        g[4] = None
        self.gap_rid, _ = d.add_release("One gap", [{"lengths": g}])
        self.holes = d.disc(10)
        h = [x if i % 2 else None for i, x in enumerate(self.holes)]
        self.holes_rid, _ = d.add_release(
            "Many holes", [{"lengths": h, "discid": _discid("HOLE", 0)}])
        # 2 CDs, the second without a tracklist: one disc is never "whole"
        self.unlisted = d.disc(9)
        self.unlisted_rid, _ = d.add_release(
            "Second disc unlisted", [{"lengths": self.unlisted}, {"lengths": []}])


class BuildCase(unittest.TestCase):
    order = None
    decompressor = "python"

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ri-test-"))
        cls.sc = Scenario()
        cls.dump_path = cls.tmp / "dump" / "mbdump.tar.bz2"
        cls.dump_path.parent.mkdir()
        cls.sc.dump.write(cls.dump_path, order=cls.order)
        cls.out = cls.tmp / "release_index.sqlite"
        cls.stats = ri.build_index(cls.dump_path, cls.out, progress=_quiet,
                                   decompressor=cls.decompressor)
        cls.conn = ri.open_index(cls.out)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)


class ParsingTest(unittest.TestCase):
    def test_escapes_null_arrays(self):
        self.assertIsNone(ri.unescape_copy("\\N"))
        self.assertEqual(ri.unescape_copy("a\\tb\\nc\\\\d"), "a\tb\nc\\d")
        self.assertEqual(ri.unescape_copy("\\101\\x42"), "AB")
        self.assertEqual(ri.unescape_copy("plain"), "plain")
        row = ri.parse_copy_line(b"1\t\\N\tx\\ty\t10\\\"\t\n")
        self.assertEqual(row, ["1", None, "x\ty", '10"', ""])
        self.assertEqual(ri.parse_pg_array("{150,18901,39738}"), ["150", "18901", "39738"])
        self.assertEqual(ri.parse_pg_array("{}"), [])
        self.assertEqual(ri.parse_pg_array('{"a,b",NULL,c}'), ["a,b", None, "c"])
        self.assertIsNone(ri.parse_pg_array(None))
        self.assertEqual(ri.unpack_lengths(ri.pack_lengths([1, 0, 494000])), [1, 0, 494000])
        self.assertEqual(ri.normalize_catno("88697 52492-2"), "88697524922")

    def test_open_index_absent(self):
        self.assertIsNone(ri.open_index("/nonexistent/release_index.sqlite"))


class ReleaseIndexTest(BuildCase):
    def test_build_stats_and_meta(self):
        meta = ri.index_meta(self.conn)
        self.assertEqual(meta["dump_timestamp"], "2026-12-05 00:22:21.855108+00")
        self.assertEqual(meta["schema_sequence"], "31")
        self.assertEqual(meta["index_schema_version"], str(ri.INDEX_SCHEMA_VERSION))
        self.assertEqual(self.stats["track_anomalies"], 0)
        self.assertFalse(Path(str(self.out) + ".staging").exists())
        self.assertFalse(Path(str(self.out) + ".building").exists())

    def test_whole_nine_disc_box(self):
        res = ri.releases_for_discs(self.conn, self.sc.mono)
        self.assertEqual(res[0]["release"], self.sc.mono_rid)
        self.assertEqual(res[0]["kind"], "whole")
        self.assertEqual(res[0]["positions"], list(range(1, 10)))
        self.assertEqual(res[0]["gid"], self.sc.mono_gid)

    def test_seventy_disc_box_only_whole(self):
        res = ri.releases_for_discs(self.conn, self.sc.box)
        whole = [r for r in res if r["kind"] == "whole"]
        self.assertEqual([r["release"] for r in whole], [self.sc.box_rid])
        self.assertEqual(res[0]["positions"], list(range(1, 71)))
        oac = next(r for r in res if r["release"] == self.sc.oac_rid)
        self.assertEqual(oac["kind"], "partial")
        self.assertEqual(oac["positions"], [1, 2, 3, 4, 5])
        self.assertEqual(oac["mapping"][0], (20, 1))
        self.assertTrue(oac["covers_release"])
        singles = {r["release"] for r in res if r["matched"] == 1}
        self.assertTrue(set(self.sc.singles) <= singles)
        # the OAC's own five discs: the OAC is whole, the box is a slice
        res5 = ri.releases_for_discs(self.conn, self.sc.box[20:25])
        self.assertEqual((res5[0]["release"], res5[0]["kind"]), (self.sc.oac_rid, "whole"))
        box = next(r for r in res5 if r["release"] == self.sc.box_rid)
        self.assertEqual((box["kind"], box["positions"]), ("slice", [21, 22, 23, 24, 25]))

    def test_vinyl_slice(self):
        folder = self.sc.ten[5:10]
        self.assertEqual([len(x) for x in folder], [2, 3, 4, 2, 2])
        res = ri.releases_for_discs(self.conn, folder)
        self.assertEqual(res[0]["release"], self.sc.ten_rid)
        self.assertEqual(res[0]["kind"], "slice")
        self.assertEqual(res[0]["positions"], [6, 7, 8, 9, 10])
        self.assertEqual(res[0]["discid_hits"], 0)

    def test_out_of_order_folder_is_not_whole(self):
        folder = [self.sc.mono[1], self.sc.mono[0]] + self.sc.mono[2:]
        res = ri.releases_for_discs(self.conn, folder)
        self.assertEqual(res[0]["kind"], "partial")
        self.assertEqual(res[0]["matched"], 8)

    def test_tolerance(self):
        disc1 = [494_000 + 1_500, 802_000 - 1_500]
        hits = ri.media_for_disc(self.conn, disc1)
        self.assertIn(self.sc.ten_rid, [h["release"] for h in hits])
        self.assertAlmostEqual(hits[0]["mean_delta_ms"], 1500)
        # (a disc of two tracks keeps the fixed tolerance; drift is allowed on discs of four or
        # more: test_tolerance_disc_total_and_one_outlier)
        far = [494_000 + 25_000, 802_000]
        self.assertNotIn(self.sc.ten_rid, [h["release"] for h in ri.media_for_disc(self.conn, far)])
        self.assertIn(self.sc.ten_rid,
                      [h["release"] for h in ri.media_for_disc(self.conn, far, tol_ms=26_000)])

    def test_tolerance_is_fixed_for_discs_of_few_tracks(self):
        # (a disc of one to three long tracks: drift tolerance would match any such medium)
        disc1 = [494_000 + 5_000, 802_000]
        self.assertNotIn(self.sc.ten_rid, [h["release"] for h in ri.media_for_disc(self.conn, disc1)])

    def test_tolerance_disc_total_and_one_outlier(self):
        info = ri.release_info(self.conn, self.sc.box_rid)
        m = next(x for x in info["media"] if x["track_count"] >= 6 and all(x["lengths_ms"]))
        ref = list(m["lengths_ms"])
        one_off = list(ref)
        one_off[0] = ref[0] + ref[0] // 12                # (one track ~8 % off, the rest exact)
        self.assertIn(self.sc.box_rid, [h["release"] for h in ri.media_for_disc(self.conn, one_off)])
        two_off = list(one_off)
        two_off[1] = ref[1] + ref[1] // 12                # (two such tracks: another medium)
        self.assertNotIn(self.sc.box_rid, [h["release"] for h in ri.media_for_disc(self.conn, two_off)])
        near = [x + x * 12 // 1000 for x in ref]          # (every track 1.2 % long: drift of one rip)
        self.assertIn(self.sc.box_rid, [h["release"] for h in ri.media_for_disc(self.conn, near)])
        drift = [x + x * 25 // 1000 for x in ref]         # (every track 2.5 % long: the disc 2.5 % off)
        self.assertNotIn(self.sc.box_rid, [h["release"] for h in ri.media_for_disc(self.conn, drift)])

    def test_discid_exact_hit_first(self):
        off = [x + 10_000 for x in self.sc.mono[2]]
        self.assertEqual(ri.media_for_disc(self.conn, off), [])
        hits = ri.media_for_disc(self.conn, off, discid=_discid("MONO", 2))
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]["discid_match"])
        self.assertEqual((hits[0]["release"], hits[0]["position"]), (self.sc.mono_rid, 3))
        hits = ri.media_for_disc(self.conn, self.sc.box[0], discid=_discid("BOX", 0))
        self.assertTrue(hits[0]["discid_match"])
        self.assertEqual(hits[0]["release"], self.sc.box_rid)
        self.assertGreater(len(hits), 1)  # the single-disc release too, after it
        self.assertFalse(hits[1]["discid_match"])
        res = ri.releases_for_discs(self.conn, self.sc.mono,
                                    discids=[_discid("MONO", i) for i in range(9)])
        self.assertEqual(res[0]["discid_hits"], 9)

    def test_video_media_ignored_for_whole(self):
        res = ri.releases_for_discs(self.conn, self.sc.cdv)
        self.assertEqual((res[0]["release"], res[0]["kind"]), (self.sc.cdv_rid, "whole"))
        info = ri.release_info(self.conn, self.sc.cdv_rid)
        self.assertEqual((info["medium_count"], info["audio_medium_count"]), (3, 2))

    def test_unlisted_disc_blocks_whole(self):
        res = ri.releases_for_discs(self.conn, [self.sc.unlisted])
        r = next(r for r in res if r["release"] == self.sc.unlisted_rid)
        self.assertEqual((r["kind"], r["audio_media"], r["covers_release"]),
                         ("slice", 2, False))

    def test_pregap_and_data_track_left_out(self):
        hits = ri.media_for_disc(self.conn, self.sc.enh)
        self.assertEqual([h["release"] for h in hits], [self.sc.enh_rid])
        info = ri.release_info(self.conn, self.sc.enh_rid)
        self.assertEqual(info["media"][0]["track_count"], 8)
        self.assertEqual(info["artist"], "Odd\tName \\ with\nescapes")
        raw = self.conn.execute("SELECT raw_track_count FROM medium WHERE release=?",
                                (self.sc.enh_rid,)).fetchone()[0]
        self.assertEqual(raw, 10)

    def test_unknown_lengths(self):
        hits = ri.media_for_disc(self.conn, self.sc.gap)
        self.assertEqual([h["release"] for h in hits], [self.sc.gap_rid])
        self.assertEqual(hits[0]["compared"], 9)
        self.assertEqual(ri.media_for_disc(self.conn, self.sc.holes), [])
        hits = ri.media_for_disc(self.conn, self.sc.holes, discid=_discid("HOLE", 0))
        self.assertEqual([h["release"] for h in hits], [self.sc.holes_rid])

    def test_release_info_and_lookups(self):
        rid = ri.release_id_for_gid(self.conn, self.sc.mono_gid)
        self.assertEqual(rid, self.sc.mono_rid)
        self.assertEqual(ri.releases_by_barcode(self.conn, "0886975249220"), [self.sc.box_rid])
        self.assertEqual(ri.releases_by_catno(self.conn, "88697-524922"), [self.sc.box_rid])
        info = ri.release_info(self.conn, self.sc.box_rid)
        self.assertEqual(info["discogs_ids"], [2027335])  # not the amazon link
        self.assertEqual(info["catnos"], ["88697 52492 2"])
        self.assertEqual(len(info["media"]), 70)
        self.assertEqual(info["media"][0]["discids"], [_discid("BOX", 0)])
        self.assertEqual(info["status"], "Official")
        ten = ri.release_info(self.conn, self.sc.ten_rid)
        self.assertEqual(ten["discogs_ids"], [4471923])
        self.assertEqual(ten["media"][0]["format"], '10"')
        self.assertEqual(ten["media"][0]["lengths_ms"], [494_000, 802_000])
        self.assertEqual(ten["media"][0]["total_ms"], 1_296_000)
        self.assertIsNone(ri.release_info(self.conn, 999_999))

    def test_rerun_skips_then_force_rebuilds(self):
        st = ri.build_index(self.dump_path, self.out, progress=_quiet)
        self.assertTrue(st.get("skipped"))
        st = ri.build_index(self.dump_path, self.out, progress=_quiet, force=True)
        self.assertFalse(st.get("skipped"))
        conn = ri.open_index(self.out)
        self.assertEqual(ri.releases_for_discs(conn, self.sc.mono)[0]["kind"], "whole")
        conn.close()


class TrackBeforeMediumTest(BuildCase):
    """Tracks before media in the tar (not the real order) are staged then replayed."""
    order = ["track"]

    def test_same_answers(self):
        res = ri.releases_for_discs(self.conn, self.sc.mono)
        self.assertEqual((res[0]["release"], res[0]["kind"]), (self.sc.mono_rid, "whole"))
        self.assertEqual(self.stats["track_anomalies"], 0)


@unittest.skipUnless(shutil.which("bzip2"), "no bzip2 program")
class ExternalDecompressorTest(BuildCase):
    decompressor = "bzip2"

    def test_same_answers(self):
        res = ri.releases_for_discs(self.conn, self.sc.ten[5:10])
        self.assertEqual((res[0]["kind"], res[0]["positions"]), ("slice", [6, 7, 8, 9, 10]))


class DamagedDumpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ri-bad-"))
        self.dump = self.tmp / "mbdump.tar.bz2"
        Scenario().dump.write(self.dump)
        self.out = self.tmp / "idx.sqlite"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _truncate(self):
        data = self.dump.read_bytes()
        self.dump.write_bytes(data[: len(data) // 2])

    def test_truncated_dump_refused(self):
        for dec in ("python",) + (("bzip2",) if shutil.which("bzip2") else ()):
            with self.subTest(decompressor=dec):
                if dec == "python":
                    self._truncate()
                with self.assertRaises(ri.BuildError):
                    ri.build_index(self.dump, self.out, progress=_quiet, decompressor=dec)
                self.assertFalse(self.out.exists())

    def test_cut_after_all_tables_refused(self):
        rng = random.Random(3)
        tail = bytes(rng.getrandbits(8) for _ in range(3_000_000))
        Scenario().dump.write(self.dump, tail=tail)
        data = self.dump.read_bytes()
        self.dump.write_bytes(data[: len(data) - 200_000])
        for dec in ("python",) + (("bzip2",) if shutil.which("bzip2") else ()):
            with self.subTest(decompressor=dec):
                with self.assertRaises(ri.BuildError):
                    ri.build_index(self.dump, self.out, progress=_quiet, decompressor=dec)
                self.assertFalse(self.out.exists())
                self.assertFalse(Path(str(self.out) + ".staging").exists())

    def test_md5_mismatch_refused(self):
        good = hashlib.md5(self.dump.read_bytes()).hexdigest()
        (self.tmp / "MD5SUMS").write_text(f"{good} *mbdump.tar.bz2\n0 *other.tar.bz2\n")
        self.assertTrue(ri.verify_md5(self.dump, _quiet))
        self._truncate()
        with self.assertRaises(ri.BuildError) as cm:
            ri.build_index(self.dump, self.out, progress=_quiet)
        self.assertIn("md5", str(cm.exception))
        self.assertFalse(self.out.exists())


class PerformanceTest(unittest.TestCase):
    """~50k media; resolving a 70-disc box must take well under a second."""

    def test_seventy_disc_query_fast(self):
        rng = random.Random(5)
        tmp = Path(tempfile.mkdtemp(prefix="ri-perf-"))
        try:
            path = tmp / "idx.sqlite"
            conn = sqlite3.connect(path)
            ri.create_index_schema(conn)
            media, releases = [], []
            mid = rid = 0

            def add(discs):
                nonlocal mid, rid
                rid += 1
                for pos, L in enumerate(discs, 1):
                    mid += 1
                    media.append(ri.medium_row(mid, rid, pos, "CD", None, L))
                releases.append((rid, "gid-%d" % rid, "t", "a", None, None, None,
                                 len(discs), len(discs), None))
                return rid

            def disc():
                return [rng.randint(60_000, 700_000) for _ in range(rng.randint(3, 16))]

            box = [disc() for _ in range(70)]
            box_rid = add(box)
            for L in box:  # each box disc reissued 15 times on its own
                for _ in range(15):
                    add([[x + rng.randint(-800, 800) for x in L]])
            add(box[10:15])
            while mid < 50_000:
                add([disc() for _ in range(rng.choice((1, 1, 1, 2, 3)))])
            conn.executemany(ri._MEDIUM_INSERT, media)
            conn.executemany("INSERT INTO release VALUES (?,?,?,?,?,?,?,?,?,?)", releases)
            ri.finish_index(conn, {"dump_timestamp": "synthetic"})
            conn.close()
            conn = ri.open_index(path)
            t0 = time.perf_counter()
            res = ri.releases_for_discs(conn, box)
            elapsed = time.perf_counter() - t0
            conn.close()
            self.assertEqual((res[0]["release"], res[0]["kind"]), (box_rid, "whole"))
            self.assertEqual(sum(r["kind"] == "whole" for r in res), 1)
            self.assertLess(elapsed, 1.0, f"70-disc query took {elapsed:.3f}s")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
