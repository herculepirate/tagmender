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


# --------------------------------------------------------------------------
# LOC-1: mb_data.sqlite (built with with_data=True) and mb_local.answer
# --------------------------------------------------------------------------

def _g(prefix, n):
    """A synthetic MBID."""
    return "%s-0000-4000-8000-%012x" % (prefix * 8 if len(prefix) == 1 else prefix, n)


class DataDump(FakeDump):
    """FakeDump with the tables of the data file (rows by column position, schema 31)."""

    def __init__(self):
        self.rng = random.Random(7)
        self.rows = defaultdict(list)
        self.next = defaultdict(lambda: 1)
        for t in ri.DATA_TABLES | ri.REQUIRED_TABLES:
            self.rows[t]                                     # (every table, empty or not)

    def put(self, table, vals: dict):
        row = [None] * ri._EXPECTED_NCOLS[table]
        for i, v in vals.items():
            row[i] = v
        self.rows[table].append(row)


R1, R2, R_OLD = _g("b", 1), _g("a", 2), _g("c", 3)
RG1, RG_OLD = _g("d", 200), _g("e", 201)
DISCID = "SynthDiscIdAAAAAAAAAAAAAAA1-"
ISRC_SHARED, ISRC_ONE = "XXA011234567", "XXA019999999"


def loc1_dump():
    """Two pressings of one album (a pregap, a data track, two labels, release events in two
    countries, an unknown-country event), a disc ID, ISRCs, URL relationships and redirects."""
    d = DataDump()
    t = "f"
    d.put("area", {0: 10, 1: _g("1", 10), 2: "Freedonia", 3: 1, 12: t, 13: ""})
    d.put("area", {0: 11, 1: _g("1", 11), 2: "Sylvania", 3: 1, 12: t, 13: ""})
    d.put("area", {0: 12, 1: _g("1", 12), 2: "Elbonia", 3: 1, 12: t, 13: "synthetic"})
    for a, code in ((10, "FD"), (11, "SY"), (12, "EL")):
        d.put("iso_3166_1", {0: a, 1: code})
    d.put("artist_type", {0: 1, 1: "Person", 5: _g("2", 1)})
    d.put("artist", {0: 100, 1: _g("3", 100), 2: "Zed Alpha", 3: "Alpha, Zed", 10: 1, 11: 12,
                     13: "synthetic", 16: t})
    d.put("artist", {0: 101, 1: _g("3", 101), 2: "Quux Band", 3: "Quux Band", 13: "", 16: t})
    d.put("artist_credit", {0: 50, 1: "Zed Alpha & The Quux"})
    d.put("artist_credit", {0: 51, 1: "Zed"})
    d.put("artist_credit_name", {0: 50, 1: 0, 2: 100, 3: "Zed Alpha", 4: " & "})
    d.put("artist_credit_name", {0: 50, 1: 1, 2: 101, 3: "The Quux", 4: ""})
    d.put("artist_credit_name", {0: 51, 1: 0, 2: 100, 3: "Zed", 4: ""})
    d.put("release_status", {0: 1, 1: "Official", 5: _g("4", 1)})
    d.put("release_packaging", {0: 3, 1: "Jewel Case", 5: _g("4", 3)})
    d.put("medium_format", {0: 1, 1: "CD", 7: _g("5", 1)})
    d.put("medium_format", {0: 2, 1: '12" Vinyl', 7: _g("5", 2)})
    d.put("label_type", {0: 4, 1: "Original Production", 5: _g("6", 4)})
    d.put("release_group_primary_type", {0: 1, 1: "Album", 5: _g("7", 1)})
    d.put("release_group_secondary_type", {0: 2, 1: "Live", 5: _g("7", 2)})
    d.put("release_group_secondary_type", {0: 3, 1: "Compilation", 5: _g("7", 3)})
    d.put("language", {0: 120, 4: "English", 6: "eng"})
    d.put("script", {0: 28, 1: "Latn", 3: "Latin"})
    d.put("label", {0: 300, 1: _g("8", 300), 2: "Acme Records", 9: 1234, 10: 4, 12: "synthetic label",
                    15: t})
    d.put("release_group", {0: 200, 1: RG1, 2: "Synthetic Album", 3: 50, 4: 1, 5: ""})
    d.put("release_group_secondary_type_join", {0: 200, 1: 3})
    d.put("release_group_secondary_type_join", {0: 200, 1: 2})
    d.put("release", {0: 1000, 1: R1, 2: "Synthetic Album", 3: 50, 4: 200, 5: 1, 6: 3, 7: 120, 8: 28,
                      9: "0123456789012", 10: "remaster", 12: -1})
    d.put("release", {0: 1001, 1: R2, 2: "Synthetic Album", 3: 50, 4: 200, 5: 1, 9: "", 10: "", 12: 2})
    d.put("release_country", {0: 1000, 1: 11, 2: 2001, 3: 5})
    d.put("release_country", {0: 1000, 1: 10, 2: 2001, 3: 5, 4: 3})
    d.put("release_unknown_country", {0: 1001, 1: 1999})
    d.put("release_label", {0: 1, 1: 1000, 2: 300, 3: "ACME-1"})
    d.put("release_label", {0: 2, 1: 1000, 3: "ACME-1X"})
    # medium 1: a pregap (position 0), two audio tracks, a data track; medium 2: one side
    d.put("medium", {0: 2000, 1: 1000, 2: 1, 3: 1, 4: "", 7: 4, 8: _g("9", 2000)})
    d.put("medium", {0: 2001, 1: 1000, 2: 2, 3: 2, 4: "Bonus", 7: 1, 8: _g("9", 2001)})
    d.put("medium", {0: 2002, 1: 1001, 2: 1, 3: 1, 4: "", 7: 1, 8: _g("9", 2002)})
    tracks = [(3000, 2000, 0, 5000, "0", "Hidden Intro", 51, 31000, "f"),
              (3001, 2000, 1, 5001, "1", "First Song", 51, 200000, "f"),
              (3002, 2000, 2, 5002, "2", "Second Song", 50, None, "f"),
              (3003, 2000, 3, 5003, "3", "[data]", 50, None, "t"),
              (3004, 2001, 1, 5004, "A1", "Side A", 50, 300000, "f"),
              (3005, 2002, 1, 5001, "1", "First Song", 51, 199000, "f")]
    for tid, mid, pos, rec, num, name, ac, ln, data in tracks:
        d.put("track", {0: tid, 1: _g("f", tid), 2: rec, 3: mid, 4: pos, 5: num, 6: name, 7: ac,
                        8: ln, 9: 0, 11: data})
    for rec, name, ac, ln, comment, video in ((5000, "Hidden Intro", 51, 31000, "", "f"),
                                              (5001, "First Song", 51, 200500, "", "f"),
                                              (5002, "Second Song", 50, None, "live", "f"),
                                              (5003, "[data]", 50, None, "", "f"),
                                              (5004, "Side A", 50, 300000, "", "t")):
        d.put("recording", {0: rec, 1: _g("6", rec), 2: name, 3: ac, 4: ln, 5: comment, 8: video})
    d.put("isrc", {0: 1, 1: 5004, 2: ISRC_SHARED})
    d.put("isrc", {0: 2, 1: 5001, 2: ISRC_SHARED})
    d.put("isrc", {0: 3, 1: 5002, 2: ISRC_ONE})
    d.put("cdtoc", {0: 700, 1: DISCID, 3: 2, 4: 60000, 5: "{150,30000}"})
    d.put("medium_cdtoc", {0: 1, 1: 2000, 2: 700})
    d.put("link_type", {0: 1, 3: _g("2", 901), 6: "discogs"})
    d.put("link_type", {0: 2, 3: _g("2", 902), 6: "amazon asin"})
    d.put("link_type", {0: 3, 3: _g("2", 903), 6: "wikipedia"})
    d.put("link", {0: 10, 1: 1, 10: "f"})
    d.put("link", {0: 11, 1: 2, 10: "f"})
    d.put("link", {0: 12, 1: 3, 2: 1999, 10: "t"})
    d.put("url", {0: 800, 1: _g("7", 800), 2: "https://www.discogs.com/release/123"})
    d.put("url", {0: 801, 1: _g("7", 801), 2: "https://www.amazon.com/gp/product/B000SYNTH1"})
    d.put("url", {0: 802, 1: _g("7", 802), 2: "https://en.wikipedia.org/wiki/Synthetic_Album"})
    d.put("url", {0: 803, 1: _g("7", 803), 2: "https://example.org/never-linked"})
    d.put("l_release_url", {0: 1, 1: 10, 2: 1000, 3: 800, 6: 0, 7: "", 8: ""})
    d.put("l_release_url", {0: 2, 1: 11, 2: 1000, 3: 801, 6: 0, 7: "", 8: ""})
    d.put("l_release_group_url", {0: 3, 1: 12, 2: 200, 3: 802, 6: 0, 7: "", 8: "Wiki"})
    d.put("release_gid_redirect", {0: R_OLD, 1: 1000})
    d.put("release_group_gid_redirect", {0: RG_OLD, 1: 200})
    loc1_order_rows(d)
    return d


R3, R4, RG2 = _g("b", 5), _g("b", 6), _g("d", 202)
ISRC_ORDER = "XXA012222222"
DISC_E, DISC_D, DISC_LOW = ("SynthDiscIdEEEEEEEEEEEEEEE5-", "SynthDiscIdDDDDDDDDDDDDDDD4-",
                            "synthDiscIdAAAAAAAAAAAAAAA6-")


def loc1_order_rows(d):
    """MusicBrainz's orders (LOC-1 oracle): two more releases of another group, stored in
    another order than MusicBrainz gives them - labels, release events, disc IDs, the releases
    of a disc ID, the recordings of an ISRC - and an artist from a town in a country."""
    t = "f"
    for a, name, code in ((13, "Côte d'Ivoire", "CI"), (14, "Croatia", "HR"), (15, "[Worldwide]", "XW"),
                          (16, "Freedonia City", None), (17, "Old Town", None)):
        d.put("area", {0: a, 1: _g("1", a), 2: name, 3: 1, 12: t, 13: ""})
        if code:
            d.put("iso_3166_1", {0: a, 1: code})
    d.put("link_type", {0: 4, 3: _g("2", 904), 6: "part of"})
    d.put("link", {0: 13, 1: 4, 10: "f"})
    d.put("l_area_area", {0: 1, 1: 13, 2: 10, 3: 16})       # Freedonia City is part of Freedonia
    d.put("l_area_area", {0: 2, 1: 13, 2: 16, 3: 17})       # Old Town is part of Freedonia City
    d.put("artist", {0: 102, 1: _g("3", 102), 2: "Towny", 3: "Towny", 11: 17, 13: "", 16: t})
    d.put("artist_credit", {0: 52, 1: "Towny"})
    d.put("artist_credit_name", {0: 52, 1: 0, 2: 102, 3: "Towny", 4: ""})
    d.put("label", {0: 301, 1: _g("8", 301), 2: "Beta Music", 15: t})
    d.put("label", {0: 302, 1: _g("8", 302), 2: "Zeta", 15: t})
    d.put("release_group", {0: 202, 1: RG2, 2: "Order Album", 3: 52, 5: ""})
    for rid, gid in ((1002, R3), (1003, R4)):
        d.put("release", {0: rid, 1: gid, 2: "Order Album", 3: 52, 4: 202, 9: "", 10: "", 12: -1})
    for rl, catno, label in ((3, None, 301), (4, "ZZ-9", 302), (5, "AB-1", 302), (6, "AB-1", 301)):
        d.put("release_label", {0: rl, 1: 1002, 2: label, 3: catno})
    for area in (15, 14, 13):
        d.put("release_country", {0: 1002, 1: area, 2: 2025, 3: 2, 4: 7})
    d.put("medium", {0: 2003, 1: 1002, 2: 1, 3: 1, 4: "", 7: 0, 8: _g("9", 2003)})
    d.put("medium", {0: 2004, 1: 1003, 2: 1, 3: 1, 4: "", 7: 0, 8: _g("9", 2004)})
    for cid, discid in ((701, DISC_E), (702, DISC_D), (703, DISC_LOW)):
        d.put("cdtoc", {0: cid, 1: discid, 3: 1, 4: 20000, 5: "{150}"})
    for mc, medium, cid in ((4, 2004, 701), (5, 2003, 703), (6, 2003, 701), (7, 2003, 702)):
        d.put("medium_cdtoc", {0: mc, 1: medium, 2: cid})
    for rec, name in ((5005, "Zebra Song"), (5006, "Ábaco")):
        d.put("recording", {0: rec, 1: _g("6", rec), 2: name, 3: 52, 4: 1000, 5: "", 8: t})
    d.put("isrc", {0: 4, 1: 5005, 2: ISRC_ORDER})
    d.put("isrc", {0: 5, 1: 5006, 2: ISRC_ORDER})


ZED = {"id": _g("3", 100), "name": "Zed Alpha", "sort-name": "Alpha, Zed", "disambiguation": "synthetic",
       "type": "Person", "type-id": _g("2", 1), "country": "EL"}
QUUX = {"id": _g("3", 101), "name": "Quux Band", "sort-name": "Quux Band", "disambiguation": "",
        "type": None, "type-id": None, "country": None}
AC50 = [{"name": "Zed Alpha", "joinphrase": " & ", "artist": ZED},
        {"name": "The Quux", "joinphrase": "", "artist": QUUX}]
AC51 = [{"name": "Zed", "joinphrase": "", "artist": ZED}]


def _area(n, name, code):
    return {"id": _g("1", n), "name": name, "sort-name": name, "disambiguation": "",
            "iso-3166-1-codes": [code], "type": None, "type-id": None}


def _rec(n, title, ln, ac, first, comment="", video=False):
    out = {"id": _g("6", n), "title": title, "length": ln, "disambiguation": comment, "video": video}
    if first:
        out["first-release-date"] = first
    if ac is not None:
        out["artist-credit"] = ac
    return out


def _track(tid, pos, num, title, ln, ac, rec):
    return {"id": _g("f", tid), "position": pos, "number": num, "title": title, "length": ln,
            "artist-credit": ac, "recording": rec}


def _rel(type_, n_lt, n_url, url, begin=None, ended=False, target_credit=""):
    return {"type": type_, "type-id": _g("2", n_lt), "target-type": "url", "direction": "forward",
            "begin": begin, "end": None, "ended": ended, "attributes": [], "attribute-ids": {},
            "attribute-values": {}, "source-credit": "", "target-credit": target_credit,
            "url": {"id": _g("7", n_url), "resource": url}}


R1_BASE = {
    "id": R1, "title": "Synthetic Album", "status": "Official", "status-id": _g("4", 1),
    "packaging": "Jewel Case", "packaging-id": _g("4", 3), "quality": "normal",
    "disambiguation": "remaster", "barcode": "0123456789012", "asin": "B000SYNTH1",
    "text-representation": {"language": "eng", "script": "Latn"},
    "date": "2001-05-03", "country": "FD",
    "release-events": [{"date": "2001-05-03", "area": _area(10, "Freedonia", "FD")},
                       {"date": "2001-05", "area": _area(11, "Sylvania", "SY")}]}
R1_RELATIONS = [_rel("amazon asin", 902, 801, "https://www.amazon.com/gp/product/B000SYNTH1"),
                _rel("discogs", 901, 800, "https://www.discogs.com/release/123")]
R1_LABELS = [{"catalog-number": "ACME-1", "label": {
    "id": _g("8", 300), "name": "Acme Records", "sort-name": "Acme Records",
    "disambiguation": "synthetic label", "label-code": 1234, "type": "Original Production",
    "type-id": _g("6", 4)}}, {"catalog-number": "ACME-1X", "label": None}]
R1_MEDIA_TRACKS = [
    {"id": _g("9", 2000), "position": 1, "title": "", "format": "CD", "format-id": _g("5", 1),
     "track-count": 2, "track-offset": 0,
     "pregap": _track(3000, 0, "0", "Hidden Intro", 31000, AC51, _rec(5000, "Hidden Intro", 31000, AC51, "2001-05-03")),
     "tracks": [_track(3001, 1, "1", "First Song", 200000, AC51, _rec(5001, "First Song", 200500, AC51, "1999")),
                _track(3002, 2, "2", "Second Song", None, AC50,
                       _rec(5002, "Second Song", None, AC50, "2001-05-03", comment="live"))],
     "data-tracks": [_track(3003, 3, "3", "[data]", None, AC50, _rec(5003, "[data]", None, AC50, "2001-05-03"))]},
    {"id": _g("9", 2001), "position": 2, "title": "Bonus", "format": '12" Vinyl', "format-id": _g("5", 2),
     "track-count": 1, "track-offset": 0,
     "tracks": [_track(3004, 1, "A1", "Side A", 300000, AC50,
                       _rec(5004, "Side A", 300000, AC50, "2001-05-03", video=True))]}]
RG1_JSON = {"id": RG1, "title": "Synthetic Album", "primary-type": "Album", "primary-type-id": _g("7", 1),
            "secondary-types": ["Compilation", "Live"], "secondary-type-ids": [_g("7", 3), _g("7", 2)],
            "first-release-date": "1999", "disambiguation": ""}
WS = "https://musicbrainz.org/ws/2/"
DETAIL = "?inc=recordings+artist-credits+labels+url-rels&fmt=json"


class Loc1Case(unittest.TestCase):
    """LOC-1: the data file built from a synthetic dump, answered through mb_local."""

    @classmethod
    def setUpClass(cls):
        import mb_local
        cls.mb_local = mb_local
        cls.tmp = Path(tempfile.mkdtemp(prefix="loc1-"))
        cls.env = {k: os.environ.get(k) for k in ("XDG_DATA_HOME", "TAGMENDER_NO_MB_LOCAL")}
        os.environ["XDG_DATA_HOME"] = str(cls.tmp / "data")
        os.environ.pop("TAGMENDER_NO_MB_LOCAL", None)
        cls.dump_path = cls.tmp / "mbdump.tar.bz2"
        loc1_dump().write(cls.dump_path)
        cls.out = cls.tmp / "data" / "tagmender" / "release_index.sqlite"
        cls.stats = ri.build_index(cls.dump_path, cls.out, progress=_quiet, decompressor="python",
                                   with_data=True)

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def ask(self, url):
        text = self.mb_local.answer(url)
        return None if text is None else __import__("json").loads(text)


class Loc1DataTest(Loc1Case):
    def test_loc1_data_file_beside_the_index_with_meta(self):
        data = self.out.with_name("mb_data.sqlite")
        self.assertEqual(self.mb_local.default_data_path(), data)
        self.assertEqual(self.stats["data_out"], str(data))
        conn = self.mb_local.open_data(data)
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        self.assertEqual(meta["dump_timestamp"], "2026-12-05 00:22:21.855108+00")
        self.assertEqual(meta["schema_sequence"], "31")
        self.assertEqual(meta["data_schema_version"], str(self.mb_local.DATA_SCHEMA_VERSION))
        # (only the URLs a release or release group links are kept)
        self.assertEqual(conn.execute("SELECT count(*) FROM url").fetchone()[0], 3)
        conn.close()
        self.assertFalse(Path(str(data) + ".building").exists())
        self.assertFalse(Path(str(data) + ".staging").exists())
        self.assertEqual(self.mb_local.dump_info()[1], "2026-12-05")
        self.assertEqual(self.mb_local.note(), "MusicBrainz answered locally (dump 2026-12-05)")
        # the index is the same as without the data
        conn = ri.open_index(self.out)
        self.assertEqual(ri.release_info(conn, 1000)["catnos"], ["ACME-1", "ACME-1X"])
        conn.close()

    def test_loc1_release_lookup_exact(self):
        got = self.ask(WS + f"release/{R1}" + DETAIL)
        want = dict(R1_BASE, **{"artist-credit": AC50, "label-info": R1_LABELS, "media": R1_MEDIA_TRACKS,
                                "relations": R1_RELATIONS})
        self.assertEqual(got, want)
        got = self.ask(WS + f"release/{R1}?inc=recordings+artist-credits+labels+url-rels+release-groups&fmt=json")
        self.assertEqual(got["release-group"], dict(RG1_JSON, **{"artist-credit": AC50}))

    def test_loc1_release_small_incs(self):
        got = self.ask(WS + f"release/{R1}?inc=url-rels&fmt=json")
        self.assertEqual(got, dict(R1_BASE, relations=R1_RELATIONS))
        got = self.ask(WS + f"release/{R1}?inc=release-groups&fmt=json")
        self.assertEqual(got, dict(R1_BASE, **{"release-group": RG1_JSON}))
        got = self.ask(WS + f"release/{R1}?inc=discids&fmt=json")
        self.assertEqual([m.get("discs") for m in got["media"]],
                         [[{"id": DISCID, "sectors": 60000, "offset-count": 2, "offsets": [150, 30000]}], []])
        self.assertNotIn("tracks", got["media"][0])
        self.assertEqual(got["media"][0]["track-count"], 2)        # (no pregap, no data track)

    def test_loc1_second_pressing_unknown_country_and_empty_barcode(self):
        got = self.ask(WS + f"release/{R2}?inc=url-rels&fmt=json")
        self.assertEqual((got["barcode"], got["date"], got["country"], got["quality"], got["asin"]),
                         ("", "1999", None, "high", None))
        self.assertEqual(got["release-events"], [{"date": "1999", "area": None}])
        self.assertEqual((got["status"], got["packaging"], got["packaging-id"]), ("Official", None, None))
        self.assertEqual(got["text-representation"], {"language": None, "script": None})
        self.assertEqual(got["relations"], [])

    def test_loc1_redirect_followed(self):
        got = self.ask(WS + f"release/{R_OLD}?inc=url-rels&fmt=json")
        self.assertEqual(got["id"], R1)
        got = self.ask(WS + f"release-group/{RG_OLD}?inc=url-rels&fmt=json")
        self.assertEqual(got["id"], RG1)

    def test_loc1_release_group_url_rels(self):
        got = self.ask(WS + f"release-group/{RG1}?inc=url-rels&fmt=json")
        self.assertEqual(got, dict(RG1_JSON, relations=[_rel(
            "wikipedia", 903, 802, "https://en.wikipedia.org/wiki/Synthetic_Album", begin="1999", ended=True,
            target_credit="Wiki")]))

    def test_loc1_browse_by_release_group(self):
        got = self.ask(WS + f"release?release-group={RG1}&inc=media+labels&limit=100&fmt=json")
        self.assertEqual((got["release-count"], got["release-offset"]), (2, 0))
        self.assertEqual([r["id"] for r in got["releases"]], [R2, R1])       # (MusicBrainz's: by MBID)
        self.assertEqual(got["releases"][1]["label-info"], R1_LABELS)
        self.assertEqual([m["track-count"] for m in got["releases"][1]["media"]], [2, 1])
        self.assertNotIn("artist-credit", got["releases"][1])
        got = self.ask(WS + f"release?release-group={RG1}&inc=recordings+artist-credits+labels+url-rels"
                       "&limit=100&fmt=json&offset=1")
        self.assertEqual((got["release-count"], got["release-offset"]), (2, 1))
        self.assertEqual(got["releases"], [dict(R1_BASE, **{
            "artist-credit": AC50, "label-info": R1_LABELS, "media": R1_MEDIA_TRACKS, "relations": R1_RELATIONS})])
        got = self.ask(WS + f"release?release-group={RG1}&inc=recordings+artist-credits+media&limit=100&fmt=json")
        self.assertEqual(got["releases"][1]["media"], R1_MEDIA_TRACKS)
        self.assertNotIn("label-info", got["releases"][1])

    def test_loc1_browse_page_stops_before_500_tracks(self):
        old = self.mb_local.BROWSE_TRACKS
        self.mb_local.BROWSE_TRACKS = 3                  # (R2: 1 track; R1: 5 - together more)
        try:
            got = self.ask(WS + f"release?release-group={RG1}&inc=recordings+artist-credits+labels+url-rels"
                           "&limit=100&fmt=json")
        finally:
            self.mb_local.BROWSE_TRACKS = old
        self.assertEqual(([r["id"] for r in got["releases"]], got["release-count"]), ([R2], 2))

    def test_loc1_browse_page_keeps_the_release_reaching_the_limit(self):
        # (R2: 1 track, R1: 5 - exactly the limit: both on the page, as MusicBrainz's and as
        # match_albums.browse_group_details counts its pages; one less: R1 on the next page)
        url = WS + f"release?release-group={RG1}&inc=recordings+artist-credits+labels+url-rels&limit=100&fmt=json"
        old = self.mb_local.BROWSE_TRACKS
        try:
            for limit, want in ((6, [R2, R1]), (5, [R2])):
                with self.subTest(limit=limit):
                    self.mb_local.BROWSE_TRACKS = limit
                    self.assertEqual([r["id"] for r in self.ask(url)["releases"]], want)
        finally:
            self.mb_local.BROWSE_TRACKS = old

    def test_loc1_repeated_parameter_is_none(self):
        for url in (WS + f"release/{R1}?inc=recordings&inc=url-rels&fmt=json",
                    WS + f"release/{R1}?inc=url-rels&fmt=json&fmt=json",
                    WS + f"release?release-group={RG1}&inc=media&inc=labels&limit=100&fmt=json"):
            with self.subTest(url=url):
                self.assertIsNone(self.mb_local.answer(url))
                self.assertFalse(self.mb_local.has(url))

    def test_loc1_discid_exact_hit_only(self):
        url = WS + f"discid/{DISCID}?toc=1+2+60000+150+30000&cdstubs=no&fmt=json"
        got = self.ask(url)
        self.assertEqual((got["id"], got["sectors"], got["offset-count"], got["offsets"]),
                         (DISCID, 60000, 2, [150, 30000]))
        self.assertEqual([r["id"] for r in got["releases"]], [R1])
        self.assertEqual(got["releases"][0]["media"][0]["discs"][0]["id"], DISCID)
        self.assertNotIn("artist-credit", got["releases"][0])
        # (another disc ID: MusicBrainz would also match the TOC loosely - the network)
        self.assertIsNone(self.ask(WS + "discid/SynthDiscIdBBBBBBBBBBBBBBB2-?toc=1+2+60000+150+30000"
                                   "&cdstubs=no&fmt=json"))

    def test_loc1_isrc(self):
        got = self.ask(WS + f"isrc/{ISRC_SHARED}?inc=releases&fmt=json")
        self.assertEqual(got, {"isrc": ISRC_SHARED, "recordings": [
            _rec(5001, "First Song", 200500, None, "1999"),
            _rec(5004, "Side A", 300000, None, "2001-05-03", video=True)]})
        self.assertIsNone(self.ask(WS + "isrc/XXA010000000?inc=releases&fmt=json"))

    def test_loc1_unsupported_or_unknown_is_none(self):
        for url in (WS + f"release/{R1}?inc=recordings+artist-credits+labels+url-rels+tags&fmt=json",
                    WS + f"release/{R1}?inc=aliases+artist-credits&fmt=json",
                    WS + f"release/{R1}?inc=url-rels",                                   # (not JSON)
                    WS + f"release/{_g('0', 99)}?inc=url-rels&fmt=json",                 # (not in the dump)
                    WS + "release/?query=release%3A%22Synthetic%22&fmt=json&limit=15",   # (a search)
                    WS + f"release?release-group={RG1}&inc=media&status=official&limit=100&fmt=json",
                    WS + f"release?release-group={_g('0', 98)}&inc=media&limit=100&fmt=json",
                    WS + f"release-group/{RG1}?inc=url-rels+tags&fmt=json",
                    WS + f"artist/{_g('3', 100)}?inc=artist-rels+url-rels&fmt=json",
                    WS + f"discid/{DISCID}?toc=1+2+60000+150+30000&cdstubs=yes&fmt=json",
                    "https://example.org/ws/2/release/" + R1 + "?inc=url-rels&fmt=json"):
            with self.subTest(url=url):
                self.assertIsNone(self.mb_local.answer(url))
                self.assertFalse(self.mb_local.has(url))
        self.assertTrue(self.mb_local.has(WS + f"release/{R1}" + DETAIL))

    def test_loc1_label_info_by_catalogue_number_then_label_name(self):
        got = self.ask(WS + f"release/{R3}?inc=labels&fmt=json")
        self.assertEqual([(i["catalog-number"], (i["label"] or {}).get("name")) for i in got["label-info"]],
                         [("AB-1", "Beta Music"), ("AB-1", "Zeta"), ("ZZ-9", "Zeta"), (None, "Beta Music")])

    def test_loc1_release_events_by_date_then_collated_country_name(self):
        got = self.ask(WS + f"release/{R3}?inc=labels&fmt=json")
        self.assertEqual([e["area"]["name"] for e in got["release-events"]],
                         ["[Worldwide]", "Côte d'Ivoire", "Croatia"])
        self.assertEqual((got["country"], got["date"]), ("XW", "2025-02-07"))

    def test_loc1_discs_by_disc_id_and_disc_id_releases_by_release(self):
        got = self.ask(WS + f"release/{R3}?inc=discids&fmt=json")
        self.assertEqual([d["id"] for d in got["media"][0]["discs"]], [DISC_D, DISC_E, DISC_LOW])
        got = self.ask(WS + f"discid/{DISC_E}?toc=1+1+20000+150&cdstubs=no&fmt=json")
        self.assertEqual([r["id"] for r in got["releases"]], [R3, R4])

    def test_loc1_isrc_recordings_by_collated_title(self):
        got = self.ask(WS + f"isrc/{ISRC_ORDER}?inc=releases&fmt=json")
        self.assertEqual([r["title"] for r in got["recordings"]], ["Ábaco", "Zebra Song"])

    def test_loc1_artist_country_through_the_areas_it_is_part_of(self):
        got = self.ask(WS + f"release/{R3}?inc=artist-credits&fmt=json")
        self.assertEqual(got["artist-credit"][0]["artist"]["country"], "FD")   # (Old Town < City < FD)
        self.assertEqual(AC50[0]["artist"]["country"], "EL")                  # (its own area's code)

    def test_loc1_collate_key(self):
        words = ["Zeta", "zeta", "Ábaco", "Abaco", "[Worldwide]", "10", "9 x", "Croatia", "Côte d'Ivoire", ""]
        self.assertEqual(sorted(words, key=self.mb_local.collate_key),
                         ["", "[Worldwide]", "10", "9 x", "Abaco", "Ábaco", "Côte d'Ivoire", "Croatia",
                          "zeta", "Zeta"])

    def test_loc1_switched_off(self):
        os.environ["TAGMENDER_NO_MB_LOCAL"] = "1"
        try:
            self.assertIsNone(self.mb_local.answer(WS + f"release/{R1}" + DETAIL))
            self.assertIsNone(self.mb_local.dump_info())
        finally:
            os.environ.pop("TAGMENDER_NO_MB_LOCAL", None)
        self.assertIsNotNone(self.mb_local.answer(WS + f"release/{R1}" + DETAIL))


class Loc1BuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loc1-build-"))
        self.dump = self.tmp / "mbdump.tar.bz2"
        loc1_dump().write(self.dump)
        self.out = self.tmp / "release_index.sqlite"
        self.data = self.tmp / "mb_data.sqlite"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_loc1_without_the_flag_no_data_file(self):
        ri.build_index(self.dump, self.out, progress=_quiet, decompressor="python")
        self.assertTrue(self.out.is_file())
        self.assertFalse(self.data.exists())
        # (the index already built from this dump: asked with the data, it is built again)
        st = ri.build_index(self.dump, self.out, progress=_quiet, decompressor="python", with_data=True)
        self.assertFalse(st.get("skipped"))
        self.assertTrue(self.data.is_file())
        st = ri.build_index(self.dump, self.out, progress=_quiet, decompressor="python", with_data=True)
        self.assertTrue(st.get("skipped"))

    def test_loc1_interrupted_build_leaves_the_old_file(self):
        import mb_local
        ri.build_index(self.dump, self.out, progress=_quiet, decompressor="python", with_data=True)
        before = self.data.read_bytes()
        real = ri._DataWriter.finish

        def stop(*a, **kw):
            raise KeyboardInterrupt
        ri._DataWriter.finish = stop
        try:
            with self.assertRaises(KeyboardInterrupt):
                ri.build_index(self.dump, self.out, progress=_quiet, decompressor="python",
                               with_data=True, force=True)
        finally:
            ri._DataWriter.finish = real
        self.assertEqual(self.data.read_bytes(), before)
        for p in (self.data, self.out):
            for suffix in (".building", ".staging"):
                self.assertFalse(Path(str(p) + suffix).exists(), suffix)
        conn = mb_local.open_data(self.data)
        self.assertEqual(conn.execute("SELECT count(*) FROM release").fetchone()[0], 4)
        conn.close()

    def test_loc1_missing_data_table_refused(self):
        d = loc1_dump()
        del d.rows["isrc"]
        d.write(self.dump)
        with self.assertRaises(ri.BuildError) as cm:
            ri.build_index(self.dump, self.out, progress=_quiet, decompressor="python", with_data=True)
        self.assertIn("isrc", str(cm.exception))
        self.assertFalse(self.data.exists())
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
