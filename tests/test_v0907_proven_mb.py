"""0.9.7: a proven MusicBrainz pick and the album's Discogs tags, as the Discogs Enrichment plugin
writes them (TagMender 0.9.4 against the plugin on the user's albums, 2026-12-02).
- PRF-5: MusicBrainz proven by your copy (disc ID, barcode, shop UPC) and no Discogs twin of that
  pressing: the album's Discogs tags (credits, styles, companies, master) pooled from its Discogs
  releases (ORG-1/ORG-3), never one Discogs pressing's IDs, barcode, label, country, date or media
  (Daniel Rossen - Silent Hour Golden Mile, Lord Huron - The Cosmic Selector Vol. 1, Low Roar - 0).
- PRF-6: a Discogs release MusicBrainz links whose format your copy contradicts (an MP3-only
  download for FLAC files) is no twin: album-wide tags only (Low Roar - ross.).
- ALB-6: a title the proof of the album says is the database's replaces yours whatever the replace
  threshold (Nick Mulvey - First Mind 24-96).
- DAT-6: the album's original date as precisely as it is known, never cut to its year (Hollow
  Coves - Nothing To Lose).
Mocked provider answers only; this file does not opt out of the proof gate."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest  # noqa: E402
from unittest import mock  # noqa: E402

import match_core as mc  # noqa: E402
import plan as pl  # noqa: E402
from test_partial import MB_BEST, ma, mb_release  # noqa: E402
from test_v0902_org1 import PRESSING_NEVER, _Fixture  # noqa: E402

DG_PRESSING = ("discogs_release_id", "discogs_catalognumber", "discogs_identifier_barcode", "discogs_released",
               "discogs_company_pressed_by", "discogs_company_distributed_by", "discogs_notes", "discogs_uri")


class _Proven(_Fixture):
    def proven_out(self, best):
        """A sure MusicBrainz pick your copy proves (its disc ID): exact, no album-only."""
        out = self.out(best)
        out.update(status="auto", why=[], margin=20.0, proof=1)
        out.pop("album_only", None)
        return out

    def http_unlinked(self):
        http = self.setup_http(with_mb=True)
        for r in http.mb.values():
            r["relations"] = [x for x in r["relations"] if x.get("target-type") != "url"]
        return http


class PRF5_ProvenMusicBrainzNoTwin(_Proven):
    def test_PRF5_proven_musicbrainz_without_a_discogs_twin_gets_the_albums_discogs_tags(self):
        best = dict(MB_BEST, confidence=100.0, discogs_id="")
        p, plan = self.identify(self.http_unlinked(), self.proven_out(best))
        self.assertEqual((p.tier, p.release_id), ("exact", "mb-a"))
        t = p.targets[0]
        changes = plan["albums"][0]["files"][0]["changes"]
        # the album's Discogs tags, pooled from its releases (ORG-1/ORG-3)
        self.assertEqual(t.get("discogs_master_id"), ["500"])
        self.assertEqual(t.get("performer:bass"), ["Jon Bass"])           # (the original's)
        self.assertEqual(t.get("discogs_credit_artwork"), ["Ann Art"])    # (another release's)
        self.assertEqual(t.get("discogs_company_copyright"), ["EMI"])
        self.assertEqual(t.get("discogs_style"), ["Doom Metal"])          # (the master's)
        self.assertIn("discogs_master_id", changes)
        # MusicBrainz's pressing tags stay (it is proven); no Discogs pressing's
        self.assertEqual(t.get("musicbrainz_albumid"), ["mb-a"])
        self.assertEqual(t.get("catalognumber"), ["CAT-1"])
        self.assertEqual(t.get("label"), ["Label MB"])
        self.assertEqual(t.get("barcode"), ["0123456789012"])
        self.assertEqual(t.get("date"), ["2005-03-01"])
        self.assertEqual(t.get("releasecountry"), ["DE"])
        self.assertEqual(t.get("media"), ["CD"])
        for where in (t, changes):
            for k in DG_PRESSING:
                self.assertNotIn(k, where)
            self.assertNotIn("discogs_pressing", where)                   # (proven: no mark)
            self.assertNotEqual(where.get("tagmender"), ["Partial"])
        self.assertTrue(any("PRF-5" in w for w in p.why), p.why)

    def test_PRF5_no_discogs_release_of_the_album_fits_no_discogs_tags(self):
        best = dict(MB_BEST, confidence=100.0, discogs_id="")
        out = self.proven_out(best)
        for x in out["discogs_scored"]:
            x["tracks_ok"] = False
        p, _plan = self.identify(self.http_unlinked(), out)
        self.assertEqual(p.tier, "exact")
        self.assertNotIn("discogs_master_id", p.targets[0])

    def test_PRF5_a_twin_of_the_same_shape_is_still_written_in_full(self):
        # (the Discogs release MusicBrainz links, same discs: the same pressing, as before)
        best = dict(MB_BEST, confidence=100.0, discogs_id=900)
        p, _plan = self.identify(self.setup_http(with_mb=True), self.proven_out(best))
        self.assertEqual(p.targets[0].get("discogs_release_id"), ["900"])


class PRF6_TwinOfAnotherKind(_Proven):
    def http_mp3_twin(self):
        http = self.setup_http(with_mb=True)
        http.dg[900]["formats"] = [{"name": "File", "qty": "3", "descriptions": ["MP3", "Album"]}]
        return http

    def test_PRF6_an_mp3_download_linked_to_your_flacs_release_is_no_twin(self):
        best = dict(MB_BEST, confidence=100.0, discogs_id=900)
        out = self.proven_out(best)
        out["discogs_scored"][0]["against"] = True        # (the matcher: lossy only, your files lossless)
        p, plan = self.identify(self.http_mp3_twin(), out)
        t = p.targets[0]
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertEqual(p.tier, "exact")
        for where in (t, changes):
            for k in DG_PRESSING:
                self.assertNotIn(k, where)
            self.assertNotIn("discogs_format_descriptions", where)
        self.assertEqual(t.get("media"), ["CD"])                          # (MusicBrainz's, proven)
        self.assertEqual(t.get("musicbrainz_albumid"), ["mb-a"])
        self.assertEqual(t.get("discogs_master_id"), ["500"])             # (the album's, pooled)
        self.assertEqual(t.get("performer:bass"), ["Jon Bass"])
        self.assertTrue(any("PRF-6" in w for w in p.why), p.why)

    def test_PRF6_format_against_copy(self):
        album = {"audio": {"lossless": True, "rate": 44100}}
        mp3 = {"source": "discogs", "formats": {"digital"}, "file_codecs": ["mp3"]}
        flac = {"source": "discogs", "formats": {"digital"}, "file_codecs": ["flac"]}
        self.assertTrue(mc.format_against_copy(album, mp3))
        self.assertFalse(mc.format_against_copy(album, flac))
        self.assertFalse(mc.format_against_copy({"audio": {}}, mp3))      # (lossy files: an MP3 fits)
        vinyl = {"source": "discogs", "formats": {"vinyl"}}
        self.assertTrue(mc.format_against_copy({"media_hint": "cd", "media_hint_from": "folder name"}, vinyl))


CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])


def _album(n, **kw):
    a = {"artist": "Nick Mulvey", "title": "Nick Mulvey", "year": 2014, "discs": 1,
         "tracks": [{"disc": 1, "num": i + 1, "title": f"Song {i}", "secs": 200 + 7 * i} for i in range(n)],
         "barcodes": set(), "catnos": set(), "fp_releases": ["x1"]}
    a.update(kw)
    return a


def _cand(n, **kw):
    c = {"source": "mb", "id": "x1", "url": "u", "artist": "Nick Mulvey", "title": "First Mind",
         "year": 2014, "country": "", "label": "L", "catnos": set(), "barcodes": set(), "disc_count": 1,
         "formats": {"digital"}, "tracks": [{"disc": 1, "title": f"Song {i}", "secs": 200 + 7 * i} for i in range(n)]}
    c.update(kw)
    return c


class ALB6_ProvenTitle(unittest.TestCase):
    def prof(self):
        import profiles as pf
        return pf.from_dict({"name": "x", "thresholds": {"replace_min_confidence": 90}})

    def test_ALB6_a_proven_title_replaces_yours_under_the_replace_threshold(self):
        before = {"album": ["Nick Mulvey"], "artist": ["Nick Mulvey"]}
        target = {"album": ["First Mind"], "artist": ["Nick Mulvey"]}
        prop = pl.Proposal(source_dir="d", files=[], names_proven=["album"])
        ch, rows = pl.diff_tags(before, target, self.prof(), 83.0, (), pl.proven_fields(prop))
        self.assertEqual(ch.get("album"), ["First Mind"])
        self.assertIn({"field": "album", "before": ["Nick Mulvey"], "after": ["First Mind"], "action": "changed"},
                      rows)
        ch, _rows = pl.diff_tags(before, target, self.prof(), 83.0)
        self.assertNotIn("album", ch)                                    # (not proven: kept, as before)
        # (your policy still decides: fill_missing keeps your title)
        import profiles as pf
        keep = pf.from_dict({"name": "x", "thresholds": {"replace_min_confidence": 90},
                             "field_policy": {"fields": {"album": "fill_missing"}}})
        ch, _rows = pl.diff_tags(before, target, keep, 83.0, (), pl.proven_fields(prop))
        self.assertNotIn("album", ch)

    def test_ALB6_classify_marks_the_proven_title(self):
        s = mc.score_candidate(_album(12), _cand(12), CFG)
        self.assertIn("fingerprint", s["clues"])
        best = mc.classify([s], CFG)["best"]
        self.assertTrue(any("proves the album" in n for n in best["notes"]), best["notes"])
        self.assertIn("album", best.get("names_proven") or [])
        self.assertIn("album", ma.summarize({"best": best}).get("names_proven") or [])

    def test_ALB6_a_singles_fingerprint_proves_no_title(self):
        # (CONF-1: one or two recordings recur on many releases)
        s = mc.score_candidate(_album(2), _cand(2), CFG)
        best = mc.classify([s], CFG)["best"]
        self.assertNotIn("album", best.get("names_proven") or [])


class ALB6_Engine(_Proven):
    def plan_of(self, names_proven):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 83.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P", "names_proven": names_proven}
        out = self.out(best)
        out["status"] = "auto"
        out["album_only"] = dict(out["album_only"], unproven=True)
        d = self.album(album="Band P")                       # (your album tag: the artist's name)
        eng = self.engine(self.setup_http(), thresholds={"replace_min_confidence": 90})
        with mock.patch.object(ma, "process", return_value=out):
            p = eng.identify(eng.albums_in(d)[0])
            plan = eng.plan(d)
        return p, plan["albums"][0]

    def test_ALB6_the_proven_title_is_written_under_the_threshold(self):
        p, entry = self.plan_of(["album"])
        self.assertEqual(p.names_proven, ["album"])
        self.assertEqual(entry["files"][0]["changes"].get("album"), ["Album P"])

    def test_ALB6_unproven_title_is_kept_under_the_threshold(self):
        _p, entry = self.plan_of([])
        self.assertNotIn("album", entry["files"][0]["changes"])


class DAT6_FullOriginalDate(_Proven):
    def test_DAT6_an_unproven_albums_original_date_is_the_full_date_known(self):
        best = dict(MB_BEST, confidence=100.0, discogs_id="")
        out = self.out(best)
        out["status"] = "auto"
        out["album_only"] = dict(out["album_only"], unproven=True)
        out["album_only"]["tied"] = [{"source": "mb", "id": "mb-a", "label": "Label MB", "country": "DE",
                                      "formats": ["cd"], "year": 2005, "layout": [3]}]
        http = self.http_unlinked()
        for r in http.mb.values():
            r["release-group"]["first-release-date"] = "1999-06-01"
        for m in http.masters.values():
            m["year"] = 1999
        p, plan = self.identify(http, out, source="discogs_preferred")
        self.assertEqual(p.tier, "album_only")
        changes = plan["albums"][0]["files"][0]["changes"]
        for where in (p.targets[0], changes):
            self.assertEqual(where.get("originaldate"), ["1999-06-01"])
            self.assertEqual(where.get("date"), ["1999-06-01"])
            self.assertEqual(where.get("originalyear"), ["1999"])

    def test_DAT6_a_discogs_led_unproven_album_takes_its_pools_full_date(self):
        # (the master says 1999; its original CD, pooled, was released 1999-06-01)
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 100.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        out = self.out(best)
        out["status"] = "auto"
        out["album_only"] = dict(out["album_only"], unproven=True)
        p, plan = self.identify(self.setup_http(), out)
        self.assertEqual(p.tier, "album_only")
        changes = plan["albums"][0]["files"][0]["changes"]
        for where in (p.targets[0], changes):
            self.assertEqual(where.get("originaldate"), ["1999-06-01"])
            self.assertEqual(where.get("date"), ["1999-06-01"])
            self.assertEqual(where.get("originalyear"), ["1999"])

    def test_DAT6_pool_full_date(self):
        import engine
        self.assertEqual(engine._pool_full_date(["2024"], ["2024-05-02", "2024", "2024-03-01", "2023-01-01"]),
                         "2024-03-01")
        self.assertEqual(engine._pool_full_date("2024", ["2024-03-00", "2025-01-01"]), "")
        self.assertEqual(engine._pool_full_date(["2024-03-01"], ["2024-02-01"]), "")    # (already full)

    def test_DAT6_the_plan_never_cuts_your_full_date_to_its_year(self):
        import profiles as pf
        prof = pf.from_dict({"name": "x"})
        before = {"date": ["2024-03-01"], "originaldate": ["2023-11-30"]}
        target = {"date": ["2024"], "originaldate": ["2023"]}
        ch, rows = pl.diff_tags(before, target, prof, 100.0)
        self.assertNotIn("date", ch)
        self.assertNotIn("originaldate", ch)
        ch, _rows = pl.diff_tags({"date": ["2024-03-01"]}, {"date": ["2019"]}, prof, 100.0)
        self.assertEqual(ch.get("date"), ["2019"])                       # (another year: written)


if __name__ == "__main__":
    unittest.main()
