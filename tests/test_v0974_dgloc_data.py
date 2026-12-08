"""DGL-LOC: Discogs answered from its monthly data dump (discogs_local.py). A tiny synthetic
Discogs XML dump is built into discogs_data.sqlite, and each supported URL shape is answered with
Discogs' field names and values; anything the data cannot answer as Discogs would is None.

    ./run_tests.sh tests/test_v0974_dgloc_data.py
"""
import contextlib
import gzip
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import discogs_local as dl  # noqa: E402

API = "https://api.discogs.com/"
SEARCH = API + "database/search?type=release&per_page=15&"

# Three releases of master 500 (one a box with a heading and an index track), one without a
# master, and 16 releases sharing a catalogue number nobody can tell apart (more than a page).
DUMP_XML = """<releases>
<release id="101" status="Accepted"><artists><artist><id>11</id><name>Ann &amp; Bo</name><join>=</join></artist><artist><id>12</id><name>Cé (2)</name><anv>Ce</anv></artist></artists><title>Songs &lt;One&gt;</title><labels><label name="Lab" catno="LAB-001" id="5"/><label name="Lab Two" catno="none" id="6"/></labels><series><series name="Ser" catno="S1" id="7"/></series><extraartists><artist><id>13</id><name>Dee</name><role>Producer</role><tracks>A1 to A2</tracks></artist><artist><name>Nobody</name><role>Liner Notes</role></artist></extraartists><formats><format name="Vinyl" qty="2" text="180g"><descriptions><description>LP</description><description>Album</description></descriptions></format><format name="CD" qty="1" text=""><descriptions><description>Album</description></descriptions></format></formats><genres><genre>Jazz</genre></genres><styles><style>Modal</style></styles><country>UK</country><released>1999-03-00</released><notes>Made in Germany.
Second line.</notes><data_quality>Correct</data_quality><master_id is_main_release="true">500</master_id><tracklist><track><position></position><title>Side One</title><duration></duration></track><track><position>A1</position><title>First</title><duration>3:10</duration><artists><artist><id>14</id><name>Eve</name></artist></artists><extraartists><artist><id>15</id><name>Fay</name><anv>F.</anv><role>Written-By</role></artist></extraartists></track><track><position>A2</position><title>Suite</title><duration></duration><sub_tracks><track><position>A2a</position><title>Part I</title><duration>1:00</duration></track><track><position>A2b</position><title>Part II</title></track></sub_tracks></track></tracklist><identifiers><identifier type="Barcode" value="0 12345 67890 5"/><identifier type="Matrix / Runout" description="Side A" value="LAB-001-A1"/><identifier type="Other" value="999"/></identifiers><videos><video src="https://example.invalid/v" duration="1" embed="true"><title>v</title></video></videos><companies><company><id>31</id><name>Pressing Co</name><entity_type>17</entity_type><entity_type_name>Pressed By</entity_type_name></company><company><id>32</id><name>Pub</name><catno>P-1</catno><entity_type>21</entity_type><entity_type_name>Published By</entity_type_name></company></companies></release>
<release id="102" status="Accepted"><artists><artist><id>11</id><name>Ann &amp; Bo</name></artist></artists><title>Songs One</title><labels><label name="Lab" catno="LAB 1" id="5"/></labels><formats><format name="CD" qty="1" text=""><descriptions><description>Album</description><description>Reissue</description></descriptions></format></formats><country>US</country><released>1998-05-14</released><data_quality>Needs Vote</data_quality><master_id is_main_release="false">500</master_id><tracklist><track><position>1</position><title>First</title><duration>3:11</duration></track></tracklist><identifiers><identifier type="Barcode" value="5012345678900"/></identifiers></release>
<release id="103" status="Accepted"><artists><artist><id>11</id><name>Ann &amp; Bo</name></artist></artists><title>Songs One</title><labels><label name="Other" catno="OT 9" id="8"/></labels><formats><format name="Cassette" qty="1" text=""/></formats><country>Japan</country><master_id is_main_release="false">500</master_id><tracklist/></release>
<release id="104"><artists><artist><id>16</id><name>Solo</name></artist></artists><title>Lone</title><labels><label name="Lab" catno="LONE1" id="5"/></labels><formats><format name="File" qty="1" text=""><descriptions><description>FLAC</description></descriptions></format></formats><released>2001</released><master_id is_main_release="false">0</master_id><tracklist><track><position>1</position><title>Only</title><duration>2:00</duration></track></tracklist></release>
""" + "".join(
    f'<release id="{200 + i}" status="Accepted"><artists><artist><id>17</id><name>Many</name></artist></artists>'
    f'<title>Common {i}</title><labels><label name="Big" catno="CD 1" id="9"/></labels>'
    f'<master_id is_main_release="false">600</master_id><tracklist/></release>\n' for i in range(16)) + "</releases>\n"


def write_dump(folder: Path, xml: str = DUMP_XML, date="20261201") -> Path:
    """The synthetic dump as a Discogs releases file (gzip) in FOLDER."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"discogs_{date}_releases.xml.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(xml)
    return path


def _quiet(*_a):
    pass


class DglocCase(unittest.TestCase):
    """The synthetic dump built once into a data file used through discogs_local.DATA_PATH."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="dgloc-"))
        cls.env = os.environ.pop("TAGMENDER_NO_DISCOGS_LOCAL", None)
        cls.dump = write_dump(cls.tmp / "dump")
        cls.data = cls.tmp / "discogs_data.sqlite"
        cls.built = dl.build(cls.dump, cls.data, progress=_quiet, workers=1)
        dl.DATA_PATH = cls.data
        dl._TL.__dict__.pop("state", None)
        dl._SETTING.update(at=float("inf"), on=True)

    @classmethod
    def tearDownClass(cls):
        dl.DATA_PATH = None
        dl._TL.__dict__.pop("state", None)
        dl._SETTING.update(at=0.0, on=True)
        if cls.env is not None:
            os.environ["TAGMENDER_NO_DISCOGS_LOCAL"] = cls.env
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, url):
        text = dl.answer(url)
        return None if text is None else json.loads(text)


RELEASE_101 = {
    "id": 101, "status": "Accepted", "year": 1999,
    "resource_url": API + "releases/101",
    # (no "uri": live only - DGL-LOC review L4; discogs_local.page_uri below)
    "artists": [
        {"name": "Ann & Bo", "anv": "", "join": "=", "role": "", "tracks": "", "id": 11,
         "resource_url": API + "artists/11"},
        {"name": "Cé (2)", "anv": "Ce", "join": "", "role": "", "tracks": "", "id": 12,
         "resource_url": API + "artists/12"}],
    "artists_sort": "Ann & Bo = Cé (2)",
    "labels": [
        {"name": "Lab", "catno": "LAB-001", "entity_type": "1", "entity_type_name": "Label", "id": 5,
         "resource_url": API + "labels/5"},
        {"name": "Lab Two", "catno": "none", "entity_type": "1", "entity_type_name": "Label", "id": 6,
         "resource_url": API + "labels/6"}],
    "series": [{"name": "Ser", "catno": "S1", "entity_type": "2", "entity_type_name": "Series", "id": 7,
                "resource_url": API + "labels/7"}],
    "companies": [
        {"name": "Pressing Co", "catno": "", "entity_type": "17", "entity_type_name": "Pressed By", "id": 31,
         "resource_url": API + "labels/31"},
        {"name": "Pub", "catno": "P-1", "entity_type": "21", "entity_type_name": "Published By", "id": 32,
         "resource_url": API + "labels/32"}],
    "formats": [{"name": "Vinyl", "qty": "2", "text": "180g", "descriptions": ["LP", "Album"]},
                {"name": "CD", "qty": "1", "descriptions": ["Album"]}],
    "data_quality": "Correct", "format_quantity": 3,
    "master_id": 500, "master_url": API + "masters/500",
    "title": "Songs <One>", "country": "UK",
    "released": "1999-03-00", "released_formatted": "Mar 1999",
    "notes": "Made in Germany.\nSecond line.",
    "identifiers": [{"type": "Barcode", "value": "0 12345 67890 5"},
                    {"type": "Matrix / Runout", "value": "LAB-001-A1", "description": "Side A"},
                    {"type": "Other", "value": "999"}],
    "genres": ["Jazz"], "styles": ["Modal"],
    "tracklist": [
        {"position": "", "type_": "heading", "title": "Side One", "duration": ""},
        {"position": "A1", "type_": "track", "title": "First", "duration": "3:10",
         "artists": [{"name": "Eve", "anv": "", "join": "", "role": "", "tracks": "", "id": 14,
                      "resource_url": API + "artists/14"}],
         "extraartists": [{"name": "Fay", "anv": "F.", "join": "", "role": "Written-By", "tracks": "", "id": 15,
                           "resource_url": API + "artists/15"}]},
        {"position": "A2", "type_": "index", "title": "Suite", "duration": "",
         "sub_tracks": [{"position": "A2a", "type_": "track", "title": "Part I", "duration": "1:00"},
                        {"position": "A2b", "type_": "track", "title": "Part II", "duration": ""}]}],
    "extraartists": [
        {"name": "Dee", "anv": "", "join": "", "role": "Producer", "tracks": "A1 to A2", "id": 13,
         "resource_url": API + "artists/13"},
        {"name": "Nobody", "anv": "", "join": "", "role": "Liner Notes", "tracks": "", "id": 0,
         "resource_url": ""}],
}


class DglocReleaseTest(DglocCase):
    def test_dgloc_release_every_field_as_discogs(self):
        self.assertEqual(self.get(API + "releases/101"), RELEASE_101)
        # (its page address as the dump's names make it - as credited: the ANV)
        self.assertEqual(dl.page_uri(dl._record(dl._conn(), 101)),
                         "https://www.discogs.com/release/101-Ann-Bo-Ce-Songs-One")

    def test_dgloc_release_without_master_or_date(self):
        got = self.get(API + "releases/103")
        self.assertEqual((got["year"], got["master_id"], got["format_quantity"]), (0, 500, 1))
        self.assertNotIn("released", got)
        self.assertEqual(got["formats"], [{"name": "Cassette", "qty": "1", "descriptions": []}])
        lone = self.get(API + "releases/104")
        self.assertNotIn("master_id", lone)
        self.assertNotIn("master_url", lone)
        self.assertEqual((lone["status"], lone["released_formatted"], lone["tracklist"][0]["type_"]),
                         ("Accepted", "2001", "track"))

    def test_dgloc_release_read_by_the_engine(self):
        # (the candidate the matcher makes of it: barcodes, catalogue numbers, tracks, the master)
        import match_albums as ma
        sys.path.insert(0, str(HERE.parent / "plugins_builtin" / "discogs"))
        import discogs_mapping as dm
        c = ma.discogs_candidate(self.get(API + "releases/101"), dm)
        self.assertEqual((c["id"], c["master_id"], c["year"], c["country"]), ("101", "500", 1999, "UK"))
        self.assertEqual(c["catnos"], {"lab1"})
        self.assertEqual(c["barcodes"], {"12345678905"})              # (match_core.norm_code)
        self.assertEqual(c["formats"], {"vinyl", "cd"})

    def test_dgloc_release_not_in_the_dump_or_unsupported(self):
        for url in (API + "releases/999", API + "releases/101?curr_abbr=EUR", API + "releases/abc",
                    API + "masters/500", API + "artists/11", API + "labels/5",
                    "https://musicbrainz.org/ws/2/release/101?fmt=json", API + "releases/101/rating"):
            with self.subTest(url=url):
                self.assertIsNone(dl.answer(url))


class DglocSearchTest(DglocCase):
    def test_dgloc_search_barcode_exact_digits(self):
        got = self.get(SEARCH + "barcode=012345678905")
        self.assertEqual(got["pagination"], {"page": 1, "pages": 1, "per_page": 15, "items": 1, "urls": {}})
        self.assertEqual(got["results"], [{
            "country": "UK", "format": ["Vinyl", "LP", "Album", "CD", "Album"],
            "label": ["Lab", "Lab Two", "Ser", "Pressing Co", "Pub"], "type": "release", "genre": ["Jazz"],
            "style": ["Modal"], "id": 101, "barcode": ["0 12345 67890 5", "LAB-001-A1", "999"],
            "master_id": 500, "master_url": API + "masters/500", "uri": "/release/101-Ann-Bo-Ce-Songs-One",
            "catno": "LAB-001", "title": "Ann & Bo = Ce* - Songs <One>", "resource_url": API + "releases/101",
            "format_quantity": 3, "formats": RELEASE_101["formats"], "year": "1999"}])
        # (the same digits spaced; a leading zero more or less is the same barcode - Discogs ignores
        # them (DGL-LOC review L1); other digits are another barcode)
        self.assertEqual([r["id"] for r in self.get(SEARCH + "barcode=0%2012345%2067890%205")["results"]], [101])
        self.assertEqual([r["id"] for r in self.get(SEARCH + "barcode=0012345678905")["results"]], [101])
        self.assertIsNone(dl.answer(SEARCH + "barcode=0123456789050"))
        # (a matrix or "Other" identifier is no barcode)
        self.assertIsNone(dl.answer(SEARCH + "barcode=999"))

    def setUp(self):
        dl.SEARCH_CATNO = True                 # (the catalogue-number searches below: switched on)

    def tearDown(self):
        dl.SEARCH_CATNO = False

    def test_dgloc_search_catno_off_by_default(self):
        # (the oracle: Discogs' catalogue number search matches a number's words anywhere)
        dl.SEARCH_CATNO = False
        self.assertIsNone(dl.answer(SEARCH + "catno=LAB1"))
        self.assertEqual([r["id"] for r in self.get(SEARCH + "barcode=012345678905")["results"]], [101])

    def test_dgloc_search_catno_normalised(self):
        # (LAB-001, "LAB 1": one number as match_core.norm_code reads it - both releases)
        for q in ("LAB-001", "lab%201", "LAB1"):
            with self.subTest(q=q):
                self.assertEqual([r["id"] for r in self.get(SEARCH + "catno=" + q)["results"]], [101, 102])
        self.assertIsNone(dl.answer(SEARCH + "catno=none"))           # ("none" is no number)

    def test_dgloc_search_unsupported_is_none(self):
        for url in (SEARCH + "catno=LAB1&artist=Ann",               # (free text beside it)
                    SEARCH + "label=Lab&catno=LAB1",
                    SEARCH + "artist=Ann&release_title=Songs",
                    SEARCH + "q=Songs",
                    SEARCH + "catno=CD%201",                         # (16 releases: more than the page)
                    SEARCH + "catno=NOPE",                           # (a miss is not "Discogs has none")
                    SEARCH + "barcode=ABC123",
                    SEARCH + "catno=LAB1&page=2",
                    SEARCH + "catno=LAB1&catno=LAB2",
                    API + "database/search?type=master&per_page=15&catno=LAB1",
                    API + "database/search?per_page=15&catno=LAB1"):
            with self.subTest(url=url):
                self.assertIsNone(dl.answer(url))
        # (all 16 fit a page of 50, Discogs' default)
        got = self.get(API + "database/search?type=release&catno=CD%201")
        self.assertEqual((got["pagination"]["items"], got["pagination"]["per_page"]), (16, 50))


class DglocVersionsTest(DglocCase):
    def test_dgloc_versions_whole_page_by_date(self):
        got = self.get(API + "masters/500/versions?per_page=100")
        self.assertEqual(got["pagination"], {"page": 1, "pages": 1, "per_page": 100, "items": 3, "urls": {}})
        self.assertEqual(got["versions"][0], {
            "id": 102, "label": "Lab", "country": "US", "title": "Songs One", "major_formats": ["CD"],
            "format": "Album, Reissue", "catno": "LAB 1", "released": "1998", "status": "Accepted",
            "resource_url": API + "releases/102"})
        self.assertEqual([v["id"] for v in got["versions"]], [102, 101, 103])   # (no date last)
        # (the first format only, every catalogue number once as typed, "0" for no year: as Discogs)
        self.assertEqual({k: got["versions"][1][k] for k in ("major_formats", "format", "catno")},
                         {"major_formats": ["Vinyl"], "format": "LP, Album", "catno": "LAB-001, none"})
        self.assertEqual(got["versions"][2]["released"], "0")

    def test_dgloc_versions_more_than_a_page_or_unknown_is_none(self):
        for url in (API + "masters/600/versions?per_page=10", API + "masters/700/versions?per_page=100",
                    API + "masters/500/versions?per_page=100&page=2",
                    API + "masters/500/versions?per_page=100&format=CD"):
            with self.subTest(url=url):
                self.assertIsNone(dl.answer(url))
        self.assertEqual(len(self.get(API + "masters/600/versions?per_page=100")["versions"]), 16)


class DglocBuildTest(DglocCase):
    def test_dgloc_build_meta_and_codes(self):
        self.assertEqual(self.built["releases"], 20)
        conn = sqlite3.connect(self.data)
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        self.assertEqual((meta["data_schema_version"], meta["dump_date"], meta["releases"]),
                         (str(dl.DATA_SCHEMA_VERSION), "2026-12-01", "20"))
        self.assertEqual(sorted(conn.execute("SELECT kind, key, release FROM code WHERE release < 200")),
                         [(dl.K_BARCODE, "012345678905", 101), (dl.K_BARCODE, "5012345678900", 102),
                          (dl.K_CATNO, "lab1", 101), (dl.K_CATNO, "lab1", 102), (dl.K_CATNO, "lone1", 104),
                          (dl.K_CATNO, "ot9", 103)])
        conn.close()
        self.assertEqual(dl.dump_info()[1], "2026-12-01")
        self.assertEqual(dl.note(), "Discogs answered locally (dump 2026-12-01)")

    def test_dgloc_build_pieces_and_workers_give_the_same_data(self):
        # (the XML cut into pieces at every release, parsed in two processes)
        other = self.tmp / "pieces.sqlite"
        dl.build(self.dump, other, progress=_quiet, workers=2, chunk_size=64)

        def rows(p):
            c = sqlite3.connect(p)
            try:
                return (sorted((i, m, dl.unpack(b)["title"]) for i, m, b in c.execute("SELECT * FROM release")),
                        sorted(c.execute("SELECT * FROM code")))
            finally:
                c.close()
        self.assertEqual(rows(other), rows(self.data))

    def test_dgloc_rebuild_atomic(self):
        out = self.tmp / "atomic" / "discogs_data.sqlite"
        dl.build(self.dump, out, progress=_quiet, workers=1)
        before = out.read_bytes()
        # a truncated dump: the old file stays, no half-built file is left
        bad = write_dump(self.tmp / "bad", DUMP_XML[:900], date="20270101")
        with self.assertRaises(Exception):
            dl.build(bad, out, progress=_quiet, workers=1)
        self.assertEqual(out.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in out.parent.iterdir()), ["discogs_data.sqlite"])
        # a dump with no date in its name is refused before anything is written
        nodate = self.tmp / "bad" / "releases.xml.gz"
        shutil.copy(self.dump, nodate)
        with self.assertRaises(ValueError):
            dl.build(nodate, out, progress=_quiet, workers=1)
        # a complete newer dump replaces it
        newer = write_dump(self.tmp / "new", DUMP_XML.replace("Songs &lt;One&gt;", "Songs Two"), date="20270101")
        dl.build(newer, out, progress=_quiet, workers=1)
        conn = dl.open_data(out)
        self.assertEqual(dict(conn.execute("SELECT key, value FROM meta"))["dump_date"], "2027-01-01")
        self.assertEqual(dl.unpack(conn.execute("SELECT data FROM release WHERE id=101").fetchone()[0])["title"],
                         "Songs Two")
        conn.close()

    def test_dgloc_checksum(self):
        import hashlib
        d = self.tmp / "sums"
        dump = write_dump(d)
        self.assertIsNone(dl.check_checksum(dump))                    # (no CHECKSUM.txt)
        good = hashlib.sha256(dump.read_bytes()).hexdigest()
        (d / "CHECKSUM.txt").write_text(f"{good} {dump.name}\n{'0' * 64} other.xml.gz\n")
        self.assertIsNone(dl.check_checksum(dump))
        (d / "CHECKSUM.txt").write_text(f"{'0' * 64} {dump.name}\n")
        self.assertIn("SHA-256", dl.check_checksum(dump))

    def test_dgloc_build_tool_skips_a_dump_already_built(self):
        sys.path.insert(0, str(HERE.parent / "tools"))
        import build_discogs_data as tool
        out = self.tmp / "tool" / "discogs_data.sqlite"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tool.main(["--dump", str(self.dump), "--out", str(out), "--workers", "1"]), 0)
            mtime = out.stat().st_mtime_ns
            self.assertEqual(tool.main(["--dump", str(self.dump), "--out", str(out)]), 0)
        self.assertEqual(out.stat().st_mtime_ns, mtime)


class DglocSwitchTest(DglocCase):
    def tearDown(self):
        os.environ.pop("TAGMENDER_NO_DISCOGS_LOCAL", None)
        dl._SETTING.update(at=float("inf"), on=True)
        dl.DATA_PATH = self.data
        dl._TL.__dict__.pop("state", None)

    def test_dgloc_switched_off_by_env_or_setting(self):
        url = API + "releases/101"
        self.assertIsNotNone(dl.answer(url))
        os.environ["TAGMENDER_NO_DISCOGS_LOCAL"] = "1"
        self.assertIsNone(dl.answer(url))
        self.assertIsNone(dl.dump_info())
        os.environ.pop("TAGMENDER_NO_DISCOGS_LOCAL")
        dl._SETTING.update(at=float("inf"), on=False)
        self.assertIsNone(dl.answer(url))

    def test_dgloc_setting_read_from_app_settings(self):
        import app_settings
        from unittest import mock
        dl._SETTING.update(at=0.0, on=True)
        with mock.patch.object(app_settings, "stored", return_value=False) as st:
            self.assertFalse(dl.enabled())
        st.assert_called_with("network.discogs_local", True)
        self.assertEqual(app_settings.DEFAULTS["network"]["discogs_local"], True)
        self.assertIn("network.discogs_local must be true or false",
                      app_settings.validate({"network": {"discogs_local": "yes"}}))

    def test_dgloc_missing_corrupt_or_other_layout_is_none(self):
        old = self.tmp / "old.sqlite"
        conn = sqlite3.connect(old)
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('data_schema_version', '0'), ('dump_timestamp', '2026-12-01 00:00:00')")
        conn.commit()
        conn.close()
        corrupt = self.tmp / "corrupt.sqlite"
        corrupt.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
        for path in (old, corrupt, self.tmp / "absent.sqlite"):
            with self.subTest(path=path.name):
                dl.DATA_PATH = path
                dl._TL.__dict__.pop("state", None)
                self.assertIsNone(dl.answer(API + "releases/101"))
                self.assertIsNone(dl.dump_info())


class DglocFormatTest(unittest.TestCase):
    """The shapes the oracle against recorded Discogs answers settled (2026-12-07)."""

    def test_dgloc_slug_as_discogs(self):
        for text, want in (("Miles Sketches Of Spain", "Miles-Sketches-Of-Spain"),
                           ("Blood, Sweat & Tears 3", "Blood-Sweat-Tears-3"),
                           ("Joy Division 1977 - 1980", "Joy-Division-1977-1980"),
                           ("Ravel Ma Mère l'Oye", "Ravel-Ma-Mère-lOye"),
                           ("Billy Joel ビリー・ジョエル", "Billy-Joel-ビリージョエル"),
                           ("Rétrospective !", "Rétrospective-"),
                           ("Food Food²", "Food-Food²")):
            with self.subTest(text=text):
                self.assertEqual(dl.slug(text), want)
        long = dl.slug("x" * 95 + " 雅典卫城")                     # (100 bytes of UTF-8, whole letters)
        self.assertEqual(long, "x" * 95 + "-雅")
        self.assertEqual(len(long.encode()), 99)

    def test_dgloc_credit_names_and_sort(self):
        artists = [{"name": "Musica Nuda", "join": "="}, {"name": "Petra Magoni", "join": "& "},
                   {"name": "The Ferruccio Spinetti (2)", "anv": "Ferruccio"}]
        self.assertEqual(dl._credit_names(artists), "Musica Nuda = Petra Magoni &  The Ferruccio Spinetti (2)")
        self.assertEqual(dl._credit_names(artists, sort=True),
                         "Musica Nuda = Petra Magoni &  Ferruccio Spinetti (2), The")
        self.assertEqual(dl._credit_names(artists, shown=True), "Musica Nuda = Petra Magoni &  Ferruccio")
        self.assertEqual(dl._credit_names([{"name": "A", "join": ","}, {"name": "B"}]), "A, B")

    def test_dgloc_durations_and_headings(self):
        for raw, want in (("3:5", "3:05"), ("09:53", "9:53"), ("4:03:1", "243:01"), ("315", ""), ("", ""),
                          ("12:00", "12:00")):
            with self.subTest(raw=raw):
                self.assertEqual(dl.duration(raw), want)
        # (a row without a position is a heading, also when it lists a length; sub-tracks carry no credits)
        self.assertEqual(dl._api_track({"title": "Live At", "duration": "29:15"})["type_"], "heading")
        sub = dl._api_track({"title": "Suite", "sub_tracks": [{"position": "1a", "title": "I",
                                                               "extraartists": [{"name": "X", "id": 1}]}]})
        self.assertEqual(sub["sub_tracks"], [{"position": "1a", "type_": "track", "title": "I", "duration": ""}])

    def test_dgloc_search_item_names(self):
        rec = {"id": 5, "title": "T", "artists": [{"name": "Dio (2)", "id": 1}], "labels": [{"name": "Anthem (5)",
               "catno": "X1 "}], "formats": [{"name": "CD", "qty": "2", "descriptions": []},
                                            {"name": "Box Set", "qty": "1", "descriptions": ["Limited"]}]}
        got = dl.search_item(rec)
        self.assertEqual((got["uri"], got["title"], got["label"], got["catno"], got["country"]),
                         ("/release/5-Dio-T", "Dio (2) - T", ["Anthem"], "X1", "Unknown"))
        self.assertEqual((got["format_quantity"], got["formats"][0]), (2, {"name": "CD", "qty": "2"}))
        self.assertNotIn("year", got)
        self.assertIsNone(dl.api_release(rec)["country"])

    def test_dgloc_released_formatted(self):
        for raw, want in (("1999", "1999"), ("1999-03-00", "Mar 1999"), ("1999-03-15", "15 Mar 1999"),
                          ("1999-00-00", "1999"), ("", ""), ("unknown", "unknown")):
            with self.subTest(raw=raw):
                self.assertEqual(dl.released_formatted(raw), want)


if __name__ == "__main__":
    unittest.main()
