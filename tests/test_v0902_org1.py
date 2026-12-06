"""ORG-1 (decided 2026-12-02 by the user): an album identified whose pressing is not proven (album
only, Partial) writes every tag of the album - from the album's original release in what your
copy was made from, and from all its other releases together - and none of one pressing. The same
rules as the Picard plugin's discogs_decide / discogs_mapping (0.17.7); MusicBrainz preferred
mirrors them. Mocked provider answers only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest  # noqa: E402
from unittest import mock  # noqa: E402

import levels  # noqa: E402
import match_core as mc  # noqa: E402
from test_partial import (Base, FakeHttp, PLUGIN, dg_master, dg_release, ma, mb_release,  # noqa: E402
                          engine, MB_BEST)

sys.path.insert(0, str(PLUGIN))
import discogs_mapping as dm  # noqa: E402


class DiscogsHttp:
    """A master's versions and the releases' own pages (each read counted)."""
    def __init__(self, versions, releases):
        self.versions = versions
        self.releases = {str(r["id"]): r for r in releases}
        self.read = []

    def get_json(self, url, host):
        if "/versions" in url:
            return {"versions": self.versions}
        rid = url.rsplit("/", 1)[1]
        self.read.append(rid)
        return self.releases.get(rid)


def rel(i, released, n=3, master=9):
    return {"id": i, "master_id": master, "released": released,
            "tracklist": [{"type_": "track", "title": str(t)} for t in range(n)]}


class ORG1_OriginalRelease(unittest.TestCase):
    """match_core.original_discogs_release: the plugin's OriginalRelease tests."""
    def test_ORG1_a_vinyl_rip_the_first_record_pressing(self):
        versions = [{"id": 5, "major_formats": ["Vinyl"], "released": "1980"},
                    {"id": 2, "major_formats": ["CD"], "released": "1977"},
                    {"id": 3, "major_formats": ["Vinyl"], "released": "1977"},
                    {"id": 4, "major_formats": ["Vinyl"], "released": "1977"}]
        http = DiscogsHttp(versions, [rel(5, "1980-01-01"), rel(2, "1977-01-01"), rel(3, "1977-06-00"),
                                      rel(4, "1977-02-04")])
        got = mc.original_discogs_release(http, {"id": 9, "main_release": 2}, "vinyl", 3)
        self.assertEqual(got["id"], 4)                  # (the earliest record; the CD is not one)

    def test_ORG1_an_undated_release_is_no_original(self):
        # PFM - Photos Of Ghosts vinyl rip: an undated reissue (Discogs' year 0) is not the 1973 LP
        versions = [{"id": 2200099, "major_formats": ["Vinyl"], "released": "0"},
                    {"id": 1268068, "major_formats": ["Vinyl"], "released": "1973"}]
        undated = dict(rel(2200099, None), year=0)
        http = DiscogsHttp(versions, [undated, rel(1268068, "1973")])
        got = mc.original_discogs_release(http, {"id": 9, "main_release": 1268068}, "vinyl", 3)
        self.assertEqual(got["id"], 1268068)
        self.assertEqual(mc.release_date_key(undated), "9999-99-99")
        self.assertEqual(mc.release_date_key(rel(1, "1973")), "1973-99-99")
        self.assertEqual(mc.release_date_key(rel(1, "1977-06-00")), "1977-06-99")
        self.assertEqual(mc.version_year({"released": "0"}), "9999")

    def test_ORG1_the_main_release_first_in_its_year(self):
        # Ron Thal - The Adventures of BumbleFoot: the US CD (main, "1995") before a Japanese CD
        # dated 1995-07-21 - a year alone says nothing of which came first
        versions = [{"id": 6466535, "major_formats": ["CD"], "released": "1995"},
                    {"id": 13507306, "major_formats": ["CD"], "released": "1995"},
                    {"id": 1, "major_formats": ["CD"], "released": "1994"}]
        http = DiscogsHttp(versions, [rel(6466535, "1995"), rel(13507306, "1995-07-21"), rel(1, "1994-12-01")])
        master = {"id": 9, "main_release": 6466535}
        self.assertEqual(mc.original_discogs_release(http, master, "cd", 3)["id"], 1)   # (an earlier year first)
        http.releases.pop("1")
        self.assertEqual(mc.original_discogs_release(http, master, "cd", 3)["id"], 6466535)

    def test_ORG1_the_original_whose_tracks_are_your_files(self):
        versions = [{"id": 3, "major_formats": ["Vinyl"], "released": "1977"},
                    {"id": 4, "major_formats": ["Vinyl"], "released": "1978"}]
        http = DiscogsHttp(versions, [rel(3, "1977", n=8), rel(4, "1978")])
        self.assertEqual(mc.original_discogs_release(http, {"id": 9}, "vinyl", 3)["id"], 4)
        # (no release fits: none)
        self.assertIsNone(mc.original_discogs_release(http, {"id": 9}, "vinyl", 5))
        # (only the first ORIGINAL_LOOKUPS by year are read)
        many = [{"id": i, "major_formats": ["CD"], "released": str(1990 + i)} for i in range(1, 9)]
        http = DiscogsHttp(many, [rel(i, str(1990 + i)) for i in range(1, 9)])
        mc.original_discogs_release(http, {"id": 9}, "cd", 3)
        self.assertEqual(http.read, ["1", "2", "3", "4"])

    def test_ORG1_a_download_the_file_release_else_the_cd(self):
        # Lord Huron - The Cosmic Selector Vol. 1: no file release; the CDs, not the main LP
        versions = [{"id": 34573393, "major_formats": ["Vinyl"], "released": "2025"},
                    {"id": 34581832, "major_formats": ["CD"], "released": "2025"}]
        http = DiscogsHttp(versions, [rel(34573393, "2025-07-18"), rel(34581832, "2025-07-18"),
                                      rel(777, "2025-07-25")])
        master = {"id": 9, "main_release": 34573393}
        self.assertEqual(mc.original_discogs_release(http, master, "digital", 3)["id"], 34581832)
        # (a file release listed: the file)
        http.versions = versions + [{"id": 777, "major_formats": ["File"], "released": "2025"}]
        self.assertEqual(mc.original_discogs_release(http, master, "digital", 3)["id"], 777)

    def test_ORG1_no_release_in_your_format_the_albums_main_release(self):
        # (what your copy was made from unknown, or a cassette rip of an album on record and CD only)
        versions = [{"id": 33924789, "major_formats": ["Vinyl"], "released": "2025"},
                    {"id": 33848571, "major_formats": ["CD"], "released": "2025"}]
        http = DiscogsHttp(versions, [rel(33924789, "2025-05-02"), rel(33848571, "2025-05-02")])
        for kind in ("", "cassette"):
            got = mc.original_discogs_release(http, {"id": 9, "main_release": 33848571}, kind, 3)
            self.assertEqual(got["id"], 33848571)

    def test_ORG1_a_details_callable_reads_the_releases(self):
        versions = [{"id": 4, "major_formats": ["Vinyl"], "released": "1977"}]
        http = DiscogsHttp(versions, [])
        got = mc.original_discogs_release(http, {"id": 9}, "vinyl", 3, details=lambda rid: rel(rid, "1977-02-04"))
        self.assertEqual(got["id"], 4)


class ORG1_AlbumWide(unittest.TestCase):
    """discogs_mapping's album-wide rule and pooling: the plugin's AlbumWide tests."""
    def test_ORG1_no_pressing_details(self):
        fields = {"genre": ["Rock"], "discogs_style": ["Prog Rock"], "discogs_master_id": "1517",
                  "originalyear": "2001", "performer:bass": "Justin Chancellor", "media": "CD",
                  "catalognumber": "61422-31160-2", "label": "Volcano", "barcode": "614223116020",
                  "releasecountry": "US", "date": "2003", "discogs_release_id": "7304432",
                  "discogs_company_pressed_by": "Sonopress USA", "discogs_notes": "Jewel case"}
        self.assertEqual(sorted(dm.album_wide_only(fields)),
                         ["discogs_master_id", "discogs_style", "genre", "originalyear", "performer:bass"])

    def test_ORG1_credits_and_the_albums_companies_are_the_albums(self):
        fields = {"discogs_credit_artwork": ["Jane Doe"], "discogs_credit_lacquer_cut_by": ["RRS"],
                  "discogs_company_copyright": ["Every Shade Of Music, LLC"],
                  "discogs_company_phonographic_copyright": ["Every Shade Of Music, LLC"],
                  "discogs_company_recorded_at": ["Sound City"],
                  "discogs_company_distributed_by": ["UMG Commercial Services"],
                  "discogs_company_licensed_to": ["Verve Label Group"],
                  "discogs_company_mastered_at": ["Sterling Sound"],
                  "discogs_identifier_matrix_runout": ["602475465928-A RE2"],
                  "discogs_community_have": "78", "discogs_uri": "https://www.discogs.com/release/1"}
        wide = sorted(dm.album_wide_only(fields))
        self.assertEqual(wide, ["discogs_company_copyright", "discogs_company_mastered_at",
                                "discogs_company_phonographic_copyright", "discogs_company_recorded_at",
                                "discogs_credit_artwork", "discogs_credit_lacquer_cut_by"])
        # (the same rule in match_core and levels: what album only and Partial may write)
        self.assertEqual(mc.ALBUM_WIDE_COMPANIES, dm.ALBUM_WIDE_COMPANIES)
        self.assertTrue(set(levels.ALBUM_WIDE_DISCOGS) <= dm.ALBUM_WIDE_DISCOGS)
        self.assertEqual(sorted(k for k in fields if levels.album_field(k) and k.startswith("discogs_")), wide)

    def test_ORG1_pooled_from_every_release_of_the_album(self):
        # The Head And The Heart - Aperture [24-96]: the picked Canadian LP lists one genre, no
        # style, no copyright; the other releases of its master do
        ca = {"genre": ["Folk, World, & Country"], "discogs_master_id": "3840351",
              "albumartistsort": "Head And The Heart, The", "originaldate": "2025-05-09"}
        us = {"originaldate": "2025-05-02", "genre": ["Folk, World, & Country"], "discogs_style": ["Folk"],
              "discogs_company_copyright": ["Every Shade Of Music, LLC"], "discogs_master_id": "3840351"}
        signed = {"genre": ["Rock", "Pop", "Folk, World, & Country"], "discogs_master_id": "3840351"}
        out = dm.pool_album_wide([ca, us, signed])
        self.assertEqual(out["genre"], ["Folk, World, & Country", "Rock", "Pop"])
        self.assertEqual(out["discogs_style"], ["Folk"])
        self.assertEqual(out["discogs_company_copyright"], ["Every Shade Of Music, LLC"])
        self.assertEqual(out["discogs_master_id"], "3840351")
        self.assertEqual(out["albumartistsort"], "Head And The Heart, The")
        self.assertEqual(out["originaldate"], "2025-05-02")     # (the album's first release)

    def test_ORG1_genres_and_styles_the_masters_when_it_lists_them(self):
        # Lord Huron - The Cosmic Selector Vol. 1: the cassette's stray genres stay out
        cd = {"genre": ["Rock"], "discogs_style": ["Indie Rock"], "producer": ["Ben Schneider"]}
        tape = {"genre": ["Jazz", "Rock", "Funk / Soul"], "mixer": ["Lars Stalfors"]}
        out = dm.pool_album_wide([cd, tape], {"genres": ["Rock"], "styles": ["Indie Rock"]})
        self.assertEqual((out["genre"], out["discogs_style"]), (["Rock"], ["Indie Rock"]))
        self.assertEqual((out["producer"], out["mixer"]), (["Ben Schneider"], ["Lars Stalfors"]))
        out = dm.pool_album_wide([cd, {"discogs_style": ["Folk"]}], {"genres": ["Folk, World, & Country"]})
        self.assertEqual((out["genre"], out["discogs_style"]), (["Folk, World, & Country"], ["Indie Rock", "Folk"]))


class ORG1_EditionCredits(unittest.TestCase):
    def test_ORG1_remastering_credits_leave_a_pooled_release(self):
        reissue = {"id": 2, "master_id": 9,
                   "extraartists": [{"name": "Remaster Guy", "role": "Remastered By [2015]"},
                                    {"name": "Liner Writer", "role": "Liner Notes"},
                                    {"name": "Cutter", "role": "Lacquer Cut By"},
                                    {"name": "Two Jobs", "role": "Producer, Mastered-By"}],
                   "companies": [{"name": "Abbey Road", "entity_type_name": "Remastered At"},
                                 {"name": "EMI", "entity_type_name": "Phonographic Copyright (p)"}],
                   "tracklist": [{"title": "A", "extraartists": [{"name": "Trk", "role": "Mastered By"}]}]}
        bare = dm.without_edition_credits(reissue)
        self.assertEqual([c["name"] for c in bare["extraartists"]], ["Liner Writer"])
        self.assertEqual([c["name"] for c in bare["companies"]], ["EMI"])
        self.assertEqual(bare["tracklist"][0]["extraartists"], [])
        self.assertEqual(len(reissue["extraartists"]), 4)             # (the release itself unchanged)


class ORG1_CreditRoles(unittest.TestCase):
    def test_ORG1_jobs_are_no_performers(self):
        credits = [{"name": n, "role": r} for n, r in (
            ("Q Prime", "Management"), ("Ann Exec", "Executive-Producer"), ("Ben Schneider", "Written-By"),
            ("Sam PM", "Product Manager"), ("Cat Cover", "Cover"), ("Ted Text", "Adapted By (Text)"),
            ("Mark Barry", "Drums"), ("Ben Schneider", "Lead Vocals"), ("Pat Prog", "Programmed By"),
            ("Kim Strings", "Strings [Section]"), ("Sue Song", "Songwriter"), ("Rex", "Remastered By"))]
        got = dm.extract_credits(credits)
        self.assertEqual(sorted(k for k in got if k.startswith("performer:")),
                         ["performer:drums", "performer:lead vocals", "performer:programming", "performer:strings"])   # (CRD-5: MusicBrainz's name)
        self.assertEqual(got["producer"], ["Ann Exec"])
        self.assertEqual(got["writer"], ["Ben Schneider", "Sue Song"])
        self.assertEqual(got["engineer"], ["Rex"])
        for k in ("management", "product_manager", "cover", "adapted_by_text"):
            self.assertIn(f"discogs_credit_{k}", got)

    def test_ORG1_scoped_credits_still_their_tracks_only(self):
        # (CRD-1 unchanged: a credit naming its tracks is no album credit)
        wide, scoped = dm.split_scoped_credits([{"name": "A", "role": "Drums", "tracks": "1"},
                                                {"name": "B", "role": "Management", "tracks": ""}])
        self.assertEqual(dm.extract_credits(wide), {"discogs_credit_management": ["B"]})
        self.assertEqual([c["name"] for c in scoped], ["A"])


class MBHttp:
    def __init__(self, releases, links=None, rels=None):
        self.releases, self.links, self.rels = releases, links or {}, rels or {}

    def get_json(self, url, host):
        if "inc=release-groups" in url:
            return {"release-group": {"id": "rg"}}
        if "release-group=rg" in url:
            return {"releases": self.releases}
        rid = url.split("/release/")[1].split("?")[0]
        if "url-rels" in url:
            return {"relations": [{"url": {"resource": f"https://www.discogs.com/release/{d}"}}
                                  for d in self.links.get(rid, ())]}
        return {"relations": self.rels.get(rid, [])}


def mbr(i, date, fmt, n=3, status="Official"):
    return {"id": i, "date": date, "status": status, "media": [{"format": fmt, "track-count": n}]}


class ORG1_MusicBrainzOriginal(unittest.TestCase):
    """match_core.original_mb_release: the plugin's MusicBrainzOriginal tests."""
    def test_ORG1_a_vinyl_rip_the_first_record(self):
        rels = [mbr("cd77", "1977-01-01", "CD"), mbr("lp80", "1980", '12" Vinyl'),
                mbr("lp77", "1977-02-04", '12" Vinyl'), mbr("lp77b", "1977-03", '12" Vinyl', n=5)]
        artist = [{"target-type": "artist", "type": "producer", "artist": {"name": "P"}}]
        got = mc.original_mb_release(MBHttp(rels, {"lp77": ["123"]}, {"cd77": artist}), "cd77", "vinyl", 3)
        self.assertEqual((got["id"], got["discogs"]), ("lp77", "123"))
        self.assertEqual(got["pool"], [artist])         # (the other releases your files fit)

    def test_ORG1_a_download_digital_media_else_the_cd(self):
        rels = [mbr("lp", "2025-05-02", '12" Vinyl'), mbr("cd", "2025-05-02", "CD"),
                mbr("dl", "2025-05-09", "Digital Media")]
        self.assertEqual(mc.original_mb_release(MBHttp(rels), "lp", "digital", 3)["id"], "dl")
        self.assertEqual(mc.original_mb_release(MBHttp(rels[:2]), "lp", "digital", 3)["id"], "cd")

    def test_ORG1_a_bootleg_is_no_original_and_unknown_is_the_earliest(self):
        rels = [mbr("boot", "1975", "CD", status="Bootleg"), mbr("cd", "1978", "CD"),
                mbr("lp", "1977", '12" Vinyl')]
        self.assertEqual(mc.original_mb_release(MBHttp(rels), "cd", "", 3)["id"], "lp")
        self.assertEqual(mc.original_mb_release(MBHttp(rels), "cd", "cd", 3)["id"], "cd")

    def test_ORG1_a_full_date_before_its_year_alone_undated_last(self):
        rels = [mbr("none", "", "CD"), mbr("year", "1977", "CD"), mbr("day", "1977-05-01", "CD")]
        self.assertEqual(mc.original_mb_release(MBHttp(rels), "x", "cd", 3)["id"], "day")
        self.assertEqual(mc.original_mb_release(MBHttp(rels[:1] + rels[1:2]), "x", "cd", 3)["id"], "year")
        self.assertEqual(mc.original_mb_release(MBHttp(rels), "", "cd", 3), {})


# ---------------------------------------------------------------------------
# the engine: an album-only album's targets
# ---------------------------------------------------------------------------
def credited(rid, released, fmt="CD", credits=(), companies=(), **kw):
    r = dg_release(rid, **kw)
    r.update(released=released, year=int(released[:4]), formats=[{"name": fmt, "descriptions": ["Album"]}],
             extraartists=[{"name": n, "role": role, "tracks": ""} for n, role in credits],
             companies=[{"name": n, "entity_type_name": t} for n, t in companies])
    return r


PRESSING_NEVER = ("barcode", "catalognumber", "discogs_release_id", "discogs_catalognumber", "asin",
                  "discogs_company_pressed_by", "discogs_company_distributed_by", "discogs_notes",
                  "discogs_identifier_barcode", "musicbrainz_trackid")


class _Fixture(Base):
    """An album's Discogs releases and an album-only result tied between two of them."""
    def setup_http(self, with_mb=False):
        pick = credited(900, "2005-03-01", credits=[("Al Producer", "Producer"), ("Remaster Guy", "Remastered By"),
                                                     ("Mgmt Co", "Management")],
                        companies=[("Sonopress", "Pressed By"), ("EMI", "Copyright (c)")])
        original = credited(901, "1999-06-01", credits=[("Bob Ludwig", "Mastered By"), ("Jon Bass", "Bass")],
                            companies=[("Studio X", "Recorded At"), ("Sterling Sound", "Mastered At")])
        # (the base's own track credit and title spelling: its tracks' fields are the album's)
        original["extraartists"].append({"name": "Solo Guy", "role": "Saxophone", "tracks": "2"})
        original["tracklist"][2]["title"] = "T2 (Original Mix)"
        other = credited(902, "2010-01-01", fmt="Vinyl", credits=[("Cutter", "Lacquer Cut By"),
                                                                  ("Ann Art", "Artwork")],
                         companies=[("Pub Co", "Published By"), ("Dist Co", "Distributed By")])
        master = dict(dg_master(500), main_release=901)
        versions = {500: {"versions": [{"id": 900, "major_formats": ["CD"], "released": "2005"},
                                       {"id": 901, "major_formats": ["CD"], "released": "1999"},
                                       {"id": 902, "major_formats": ["Vinyl"], "released": "2010"}],
                          "pagination": {"pages": 1}}}
        mbs = []
        if with_mb:
            a = mb_release("mb-a", date="2005-03-01", discogs=900)
            o = mb_release("mb-o", date="1999-06-01", discogs=901)
            o["relations"].append({"type": "engineer", "target-type": "artist", "direction": "backward",
                                   "attributes": [], "artist": {"id": "eng-1", "name": "Orig Engineer",
                                                                "sort-name": "Engineer, Orig"}})
            c = mb_release("mb-c", date="2010-01-01")
            c["media"][0]["format"] = '12" Vinyl'
            c["relations"].append({"type": "mix", "target-type": "artist", "direction": "backward",
                                   "attributes": [], "artist": {"id": "mix-9", "name": "Pool Mixer",
                                                                "sort-name": "Mixer, Pool"}})
            mbs = [a, o, c]
        return FakeHttp(mb=mbs, dg=[pick, original, other], masters=[master], versions=versions)

    def out(self, best):
        tied = [{"source": "discogs", "id": "900", "label": "Label DG", "country": "Germany", "formats": ["cd"],
                 "year": 2005, "layout": [3]},
                {"source": "discogs", "id": "902", "label": "Label DG", "country": "Germany", "formats": ["vinyl"],
                 "year": 2010, "layout": [3]}]
        return {"status": "review", "why": ["runner-up discogs:902 within 0.0 points (likely another pressing)"],
                "best": best, "alts": [], "margin": 0.0, "album_only": {"tied": tied},
                "discogs_scored": [{"id": "900", "confidence": 90.0, "tracks_ok": True, "artist_sim": 1.0},
                                   {"id": "902", "confidence": 90.0, "tracks_ok": True, "artist_sim": 1.0},
                                   {"id": "903", "confidence": 89.0, "tracks_ok": True, "artist_sim": 0.1}]}

    def identify(self, http, out, **prof):
        d = self.album()
        eng = self.engine(http, **prof)
        with mock.patch.object(ma, "process", return_value=out):
            p = eng.identify(eng.albums_in(d)[0])
            plan = eng.plan(d)
        return p, plan



class ORG1_AlbumOnlyTargets(_Fixture):
    """engine._album_only: the album's Discogs tags pooled from its releases, its original first."""
    def test_ORG1_album_only_carries_the_albums_pooled_credits_and_no_pressing_tag(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 90.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        p, plan = self.identify(self.setup_http(), self.out(best))
        self.assertEqual(p.tier, "album_only")
        t = p.targets[0]
        self.assertEqual(t.get("producer"), ["Al Producer"])            # (the pick's)
        self.assertEqual(t.get("performer:bass"), ["Jon Bass"])         # (the original's)
        self.assertEqual(t.get("discogs_credit_artwork"), ["Ann Art"])  # (another release's)
        self.assertEqual(t.get("discogs_credit_management"), ["Mgmt Co"])   # (a job: no performer)
        self.assertNotIn("performer:management", t)
        self.assertEqual(t.get("engineer"), ["Bob Ludwig"])             # edition credits: the original's only
        self.assertNotIn("discogs_credit_lacquer_cut_by", t)
        self.assertEqual(t.get("discogs_company_copyright"), ["EMI"])
        self.assertEqual(t.get("discogs_company_recorded_at"), ["Studio X"])
        self.assertEqual(t.get("discogs_company_published_by"), ["Pub Co"])
        self.assertEqual(t.get("discogs_company_mastered_at"), ["Sterling Sound"])
        self.assertEqual(t.get("genre"), ["Rock"])
        self.assertEqual(t.get("discogs_style"), ["Doom Metal"])        # (the master's, not a pressing's)
        self.assertEqual(t.get("discogs_master_id"), ["500"])
        changes = plan["albums"][0]["files"][0]["changes"]
        for where in (t, changes):
            for k in PRESSING_NEVER:
                self.assertNotIn(k, where)
        self.assertIn("performer:bass", changes)
        self.assertIn("discogs_company_copyright", changes)
        self.assertTrue(any("ORG-1" in w and "901" in w for w in p.why), p.why)
        # ORG-1 (b): the tracks' own fields are the base's, by position; the numbering the pick's
        self.assertEqual(p.targets[1].get("performer:saxophone"), ["Solo Guy"])
        self.assertNotIn("performer:saxophone", p.targets[0])
        self.assertEqual(p.targets[2].get("title"), ["T2 (Original Mix)"])

    def test_ORG1_basic_level_writes_no_credits(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 90.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        _p, plan = self.identify(self.setup_http(), self.out(best), tag_level="basic")
        changes = plan["albums"][0]["files"][0]["changes"]
        for k in ("producer", "performer:bass", "discogs_company_copyright", "discogs_credit_artwork"):
            self.assertNotIn(k, changes)

    def test_ORG1_musicbrainz_preferred_writes_the_groups_original_and_follows_its_discogs_link(self):
        best = dict(MB_BEST, confidence=90.0, discogs_id=900)
        out = self.out(best)
        out["album_only"]["tied"] = [{"source": "mb", "id": "mb-a", "label": "Label MB", "country": "DE",
                                      "formats": ["cd"], "year": 2005, "layout": [3]},
                                     {"source": "mb", "id": "mb-c", "label": "Label MB", "country": "DE",
                                      "formats": ["vinyl"], "year": 2010, "layout": [3]}]
        p, plan = self.identify(self.setup_http(with_mb=True), out, source="musicbrainz_preferred")
        self.assertEqual(p.tier, "album_only")
        t = p.targets[0]
        # the release group's earliest release your files fit (the copy's format not told: any)
        self.assertEqual(t.get("musicbrainz_albumid"), ["mb-o"])
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertEqual(changes.get("musicbrainz_albumid"), ["mb-o"])
        self.assertEqual(changes.get("tagmender"), ["Partial"])
        # the other releases' MusicBrainz credits pooled
        self.assertIn("Orig Engineer", t.get("engineer") or [])
        self.assertIn("Pool Mixer", t.get("mixer") or [])
        # tagged from the original whole: its tracks' IDs, never the pick's (one release, not two)
        self.assertEqual([x.get("musicbrainz_trackid") for x in p.targets], [["mb-o-t0"], ["mb-o-t1"], ["mb-o-t2"]])
        self.assertEqual(changes.get("musicbrainz_trackid"), ["mb-o-t0"])
        # Discogs: the release MusicBrainz's original links (901) fills the gaps (its bass player)
        self.assertEqual(t.get("performer:bass"), ["Jon Bass"])
        self.assertNotIn("Al Producer", t.get("producer") or [])
        for k in ("barcode", "catalognumber", "asin", "discogs_release_id", "label", "releasecountry"):
            self.assertNotIn(k, t)
            self.assertNotIn(k, changes)
        self.assertEqual(t.get("date"), ["1999-06-01"])               # (the album's first release)

    def test_ORG1_musicbrainz_original_not_lining_up_keeps_the_pick_without_its_id(self):
        best = dict(MB_BEST, confidence=90.0, discogs_id=900)
        out = self.out(best)
        out["album_only"]["tied"] = [{"source": "mb", "id": "mb-a", "label": "Label MB", "country": "DE",
                                      "formats": ["cd"], "year": 2005, "layout": [3]}] * 2
        http = self.setup_http(with_mb=True)
        o = http.mb["mb-o"]
        for m in o["media"]:                     # (other titles and lengths: not your files' tracks)
            m["tracks"] = [dict(x, title=f"Other {k}", length=99000, recording=dict(x["recording"], length=99000))
                           for k, x in enumerate(m["tracks"])]
        p, plan = self.identify(http, out, source="musicbrainz_preferred")
        self.assertEqual(p.tier, "album_only")
        for x in p.targets + [plan["albums"][0]["files"][0]["changes"]]:
            self.assertNotIn("musicbrainz_albumid", x)
            self.assertNotIn("musicbrainz_trackid", x)

    def test_ORG1_musicbrainz_original_id_only_where_marked(self):
        import profiles as pf
        prof = pf.default()
        self.assertNotIn("musicbrainz_albumid", levels.restrict({"musicbrainz_albumid": ["x"]}, prof, "album_only"))
        self.assertIn("musicbrainz_albumid", levels.restrict({"musicbrainz_albumid": ["x"], "~mb_original": ["x"]},
                                                             prof, "album_only"))


class ORG1_OneCodePath(_Fixture):
    """Every unproven route builds its tags on the one path (_identified's album_wide), and
    Partial pools from the same _discogs_album_pool."""
    def test_ORG1_an_exact_pick_turned_album_only_is_built_again_pooled(self):
        eng = self.engine(FakeHttp())
        calls = []

        def identified(self_, out, album, files, base, versions=True, album_wide=False):
            calls.append(album_wide)
            return engine.planmod.Proposal(**base, targets=[{"album": ["A"], "producer": ["Pooled"]} for _ in files],
                                           why=["pooled (ORG-1)"], provenance={"producer": "discogs"})
        p = engine.planmod.Proposal(source_dir="/x", files=["/x/1.flac"], targets=[{"album": ["A"], "producer": ["Pick"]}],
                                    provenance={"producer": "discogs"}, release_id="900", tier="exact")
        tied = [{"source": "discogs", "id": "900", "year": 2005}, {"source": "discogs", "id": "902", "year": 2005}]
        with mock.patch.object(engine.Engine, "_identified", identified):
            got = eng._album_only(p, {"tied": tied}, ({"best": {"id": 900}}, {"tracks": []}))
        self.assertEqual(calls, [True])
        self.assertEqual(got.targets[0]["producer"], ["Pooled"])
        self.assertIn("pooled (ORG-1)", got.why)

    def test_ORG1_partial_pools_the_albums_releases(self):
        eng = self.engine(self.setup_http())
        out = self.out({"source": "discogs", "id": 900})
        det = eng.http.get_json("https://api.discogs.com/releases/900", "discogs")
        wide = eng._partial_wide(det, {"tracks": [{}] * 3}, 3, out)
        self.assertEqual(wide.get("performer:bass"), ["Jon Bass"])            # (the original's)
        self.assertEqual(wide.get("discogs_credit_artwork"), ["Ann Art"])     # (another release's)
        self.assertEqual(wide.get("engineer"), ["Bob Ludwig"])                # (edition credits: the base's)
        self.assertEqual(wide.get("discogs_company_copyright"), ["EMI"])
        self.assertNotIn("discogs_company_pressed_by", wide)


class ORG2_TiedBase(_Fixture):
    """ORG-2: your copy narrows the pressing to several carrying its code: the base is the
    earliest of those, not the album's first release."""
    def test_ORG2_match_core_the_earliest_of_the_tied(self):
        # Metallica - Ride the Lightning [1989 Vinyl Rip 838 140-1]: the 1989 Vertigo pressings
        rels = {1: rel(1, "1984-07-27"), 2: rel(2, "1989-05-00"), 3: rel(3, "1989-02-00")}
        got = mc.earliest_tied_release(["2", "3"], 3, 1, lambda i: rels[int(i)])
        self.assertEqual(got["id"], 3)
        self.assertEqual(mc.earliest_release([rels[1], rels[2], None], 3, 2)["id"], 1)
        self.assertIsNone(mc.earliest_release([rels[1]], 5, 1))

    def test_ORG2_the_engine_base_is_the_earliest_pressing_carrying_your_code(self):
        http = self.setup_http()
        eng = self.engine(http)
        det = http.get_json("https://api.discogs.com/releases/900", "discogs")
        out = self.out({"source": "discogs", "id": 900})
        for x in out["discogs_scored"][:2]:
            x["carries"] = True                    # (900 and 902 carry your catalogue number)
        _w, base, _m, _n = eng._discogs_album_pool(det, out, {"tracks": [{}] * 3}, 3)[:4]
        self.assertEqual(base["id"], 900)          # (the earliest of 900, 2005, and 902, 2010)
        out = self.out({"source": "discogs", "id": 900})
        _w, base, _m, _n = eng._discogs_album_pool(det, out, {"tracks": [{}] * 3}, 3)[:4]
        self.assertEqual(base["id"], 901)          # (nothing narrows it: the album's original)


class CAT14_Separators(unittest.TestCase):
    def test_CAT14_a_middle_dot_is_a_separator(self):
        # Rush - Signals [Vinyl Rip 32bit 96khz JP Epic 25-3P-378]: Discogs 10079045 lists "25·3P-378"
        for listed in ("25·3P-378", "25•3P-378", "25 3P 378", "25_3P_378", "25–3P–378", "25.3P.378", "25・3P-378"):
            self.assertEqual(mc.norm_code(listed), mc.norm_code("25-3P-378"), listed)
        self.assertNotEqual(mc.norm_code("mode 214/15"), mc.norm_code("mode 21415"))   # (CAT-9's ranges)
        self.assertTrue(mc.catnos_agree({mc.norm_code("25-3P-378")}, {mc.norm_code("25·3P-378")}))


class BAR14_FolderBarcode(unittest.TestCase):
    def test_BAR14_a_valid_ean_in_the_folder_name_is_the_copys_barcode(self):
        # Tool - Lateralus [Vinyl Rip 24bit 96khz Zomba 614223116013]
        self.assertEqual(mc.folder_barcodes("Tool - Lateralus [Vinyl Rip 24bit 96khz Zomba 614223116013]"),
                         {"614223116013"})
        self.assertEqual(mc.folder_barcodes("Album [0602475465928]"), {"0602475465928"})
        # (a bad check digit, a shorter number, a number inside a longer code: a catalogue number only)
        for name in ("Album [614223116014]", "Album [61422311601]", "Album [CD-614223116013]",
                     "Album [6142231160131]"):
            self.assertEqual(mc.folder_barcodes(name), set(), name)

    def test_BAR14_it_proves_the_pressing_as_your_barcode(self):
        album = {"barcodes": {"614223116013"}, "folder_barcodes": ["614223116013"],
                 "tag_barcodes": {"614223116013"}, "tags_by_tagger": True}
        # (another tagger wrote the same barcode: the folder names it too - not that tagger's guess)
        self.assertFalse(mc.tagger_barcode(album, {"614223116013"}))
        album["folder_barcodes"] = []
        self.assertTrue(mc.tagger_barcode(album, {"614223116013"}))


class ORG3_MasterVersions(_Fixture):
    """ORG-3: the pool takes the master's other versions too, not only the releases scored."""
    def test_ORG3_pool_versions_in_the_masters_order(self):
        # Low Roar - House In The Woods, master 3753543: five versions, three of them scored
        versions = [{"id": 33816567, "major_formats": ["Vinyl"], "released": "2025"},
                    {"id": 33103398, "major_formats": ["CD"], "released": "2025"},
                    {"id": 33152496, "major_formats": ["File"], "released": "2025"},
                    {"id": 33152520, "major_formats": ["File"], "released": "2025"},
                    {"id": 36947343, "major_formats": ["Vinyl"], "released": "2026"}]
        got = mc.pool_versions(versions, {"33103398", 33152496, "33152520"}, main=33816567)
        self.assertEqual(got, [33816567, 36947343])
        self.assertEqual(mc.pool_versions([{"id": 2, "released": "0"}, {"id": 3, "released": "1990"}]), [3, 2])

    def test_ORG3_an_unscored_version_joins_the_pool(self):
        http = self.setup_http()
        extra = credited(904, "2012-01-01", credits=[("Liner Person", "Liner Notes"), ("Re Master", "Remastered By")])
        longer = credited(905, "2013-01-01", credits=[("Bonus Person", "Liner Notes")],
                          durs=("0:10", "0:20", "0:30", "0:40"))
        other = credited(906, "2014-01-01", credits=[("Other Album", "Liner Notes")],
                         durs=("0:10", "0:20", "0:30", "0:40"))
        for i, t in enumerate(other["tracklist"]):
            t["title"] = f"Another Song {i}"
        http.dg.update({904: extra, 905: longer, 906: other})
        http.versions[500]["versions"] += [{"id": 904, "major_formats": ["Cassette"], "released": "2012"},
                                           {"id": 905, "major_formats": ["CD"], "released": "2013"},
                                           {"id": 906, "major_formats": ["CD"], "released": "2014"}]
        eng = self.engine(http)
        det = http.get_json("https://api.discogs.com/releases/900", "discogs")
        wide, _base, _m, count = eng._discogs_album_pool(det, self.out({"id": 900}), {"tracks": [{}] * 3}, 3)[:4]
        # (any format; ORG-4: 905, your three tracks and a bonus one, is the album too - 906, four
        # tracks none of which is yours, is not)
        self.assertEqual(wide.get("discogs_credit_liner_notes"), ["Liner Person", "Bonus Person"])
        self.assertNotIn("Re Master", wide.get("engineer") or [])                    # (edition credits: base's)
        self.assertEqual(count, 5)                       # 901 base, 900, 902 scored, 904, 905


if __name__ == "__main__":
    unittest.main()
