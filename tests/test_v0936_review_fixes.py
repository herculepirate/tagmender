"""0.9.36, a review of 0.9.33-0.9.35: MBW-2 writes a release ID only when the release the tags are
from is the original in your copy's format (one release's tags and ID); a busy browse page leaves
the lookups to be asked one by one (SPD-14); a code search ends the searches only on a hit of your
artist (SPD-16). No network."""
import json
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402


def rel(i, fmt="Digital Media", date="2020-06-26", n=9, status="Official"):
    return {"id": i, "date": date, "status": status, "media": [{"format": fmt, "track-count": n}]}


class OriginalInListing(unittest.TestCase):
    def test_the_earliest_in_your_copys_format_with_your_track_count(self):
        doc = {"releases": [rel("cd", "CD", "2020-06-26"), rel("web", "Digital Media", "2020-07-01"),
                            rel("web-early", "Digital Media", "2020-06-26", n=10)]}
        self.assertEqual(mc.original_in_listing(doc, "digital", 9), "web")
        self.assertEqual(mc.original_in_listing(doc, "cd", 9), "cd")

    def test_none_that_fits_none(self):
        self.assertEqual(mc.original_in_listing({"releases": [rel("x", status="Bootleg")]}, "cd", 9), "")
        self.assertEqual(mc.original_in_listing({}, "cd", 9), "")


class Http:
    def __init__(self, pages):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE http_cache (url TEXT PRIMARY KEY, body TEXT, ts REAL)")
        self.pages, self.asked, self.max_age = pages, [], None

    def get_json(self, url, host):
        self.asked.append(url)
        page = self.pages(url)
        if isinstance(page, Exception):
            raise page
        return page


class BrowseBusy(unittest.TestCase):
    def test_a_busy_page_leaves_the_lookups_as_before(self):
        rels = [{"id": f"r{i}", "media": [{"track-count": 10, "tracks": [{}] * 10}]} for i in range(5)]
        listing = {"release-count": 5, "releases": [{"id": r["id"], "media": [{"track-count": 10}]} for r in rels]}
        busy = ma.ProviderUnavailable("mb", "rate_limited", "giving up")
        http = Http(lambda url: busy)
        self.assertEqual(ma.browse_group_details(http, "g", listing, ["r0", "r1", "r2"]), 0)


class CodeSearchStops(unittest.TestCase):
    ALBUM = {"title": "Greatest Hits", "artist": "Band A", "barcodes": set(), "catno_search": ["CAT 1"],
             "tracks": [{"title": f"t{i}"} for i in range(10)], "asins": []}

    def search(self, credit):
        hit = {"id": "h1", "title": "Greatest Hits", "track-count": 10, "artist-credit": [{"name": credit}],
               "media": [{"track-count": 10}]}
        asked = []

        class H:
            db = None

            def get_json(self, url, host):
                asked.append(url)
                if "/release/?query=" in url and "catno" in url:
                    return {"releases": [hit]}
                return {"releases": []}
        with unittest.mock.patch.object(ma, "browse_group_details", return_value=0):
            ma.mb_search(H(), dict(self.ALBUM), dict(mc.DEFAULT_CFG, mb_detail_fetch=0))
        return [u for u in asked if "/release/?query=" in u]

    def test_your_artists_hit_ends_the_searches(self):
        self.assertEqual(len(self.search("Band A")), 1)

    def test_another_artists_hit_with_your_title_does_not(self):
        self.assertGreater(len(self.search("Someone Else")), 1)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()


sys.path.insert(0, os.path.dirname(__file__))
import test_v0847_tag3_one_release as t3  # noqa: E402
import engine  # noqa: E402
from unittest import mock as _mock  # noqa: E402


class Mbw2Decides(t3.TAG3_Engine):
    """MBW-2 in the engine: Discogs preferred, an unproven album whose MusicBrainz release is its
    group's original in your copy's format - that release's ID; no preference, none."""
    test_TAG3_state_to_state_barcodes_differ = None
    test_TAG3_rt_ro08_catalogue_numbers_and_links_differ = None
    test_TAG3_take_what_you_need_mb_links_the_rejected_discogs = None
    test_TAG3_afterglow_format_family_differs_corrected_without_contradiction = None
    test_TAG3_back_it_up_scans_barcode_proves_it_old_date_and_id_replaced = None
    test_TAG3_unproven_below_threshold_is_album_only_with_reason = None
    test_TAG3_policy_preserved_field_is_noted_as_kept_not_removed = None
    test_TAG3_bst_mb_release_linking_the_discogs_pick_stays = None
    test_TAG3_compendium_unlinked_same_barcode_and_catalogue_number_stays = None
    test_TAG3_sparse_mb_entry_is_no_clash = None
    test_TAG3_discogs_off_unlinked_discogs_id_is_no_clash = None
    test_TAG3_mb_id_the_engine_knows_nothing_of_is_no_clash = None
    test_TAG3_discogs_id_spelt_otherwise_is_the_same_release = None
    test_TAG3_unscored_id_is_looked_up_and_compared = None
    test_TAG3_lookup_outage_is_no_clash = None
    test_TAG3_old_result_without_the_matchers_view_is_no_clash = None
    test_TAG3_album_only_takes_back_what_tagmenders_job_wrote_of_the_losing_pressing = None
    test_TAG3_replan_of_the_release_tagmender_wrote_writes_nothing_to_it = None
    test_TAG3_back_it_up_disc_id_that_fits_no_disc_of_yours_is_another_pressing = None
    test_TAG3_back_it_up_end_to_end_proven_and_unproven = None
    test_TAG3_disc_ids_are_compared_medium_by_medium = None
    test_TAG3_a_dvd_listed_first_is_no_false_difference = None
    test_TAG3_one_disc_of_a_set_read_as_disc_one_is_no_false_difference = None
    test_TAG3_a_toc_rebuilt_from_the_files_lengths_is_no_evidence = None
    test_TAG3_back_it_up_toc_from_an_image_cue_sheet = None
    test_TAG3_bst_album_only_takes_back_the_vinyls_date = None
    test_TAG3_bst_date_empty_before_is_the_albums_original_date = None
    test_TAG3_a_date_of_the_picks_year_or_the_original_year_is_never_taken_back = None
    test_TAG3_none_catalogue_number_is_no_number = None
    test_TAG3_range_catalogue_numbers_agree = None
    test_TAG3_another_twin_of_the_pick_is_the_same_release = None
    test_TAG3_merged_old_id_looked_up_as_the_picks_twin_is_the_same_release = None
    test_TAG3_original_date_of_the_album_is_not_the_losing_pressings = None
    test_TAG3_extra_careful_never_proves = None
    test_TAG3_guessed_pick_is_no_proof = None
    test_TAG3_own_number_needs_every_length_and_not_on_the_other_release = None
    test_TAG3_barcode_on_scans_proves_with_partial_lengths = None
    test_TAG3_norm_release_id = None

    def setUp(self):
        super().setUp()
        t3.setUpModule()
        self.addCleanup(t3.tearDownModule)

    def run_it(self, preferred):
        d = self.make(MUSICBRAINZ_ALBUMID=t3.OLD_MB, date="1983")
        mb = t3._mb(t3.OLD_MB)
        http = t3.te.FakeHttp(mb=[mb], dg=[t3._dg(904, barcode=t3.PICK_BARCODE)])
        real = http.get_json
        n = len(list(d.glob("*.flac"))) + getattr(self, "extra", 0)   # (as many tracks as your files)

        def get_json(url, host):                 # (the group's listing: the release its original)
            if "release?release-group=" in url:
                return {"release-count": 1, "releases": [
                    {"id": t3.OLD_MB, "status": "Official", "date": "1983-03-01",
                     "media": [{"format": "CD", "track-count": n}]}]}
            return real(url, host)
        http.get_json = get_json
        with _mock.patch.object(engine.Engine, "_preferred", return_value=preferred):
            _e, p = self.ident(d, http)
        self.assertEqual(p.tier, "album_only", p.why)
        return {tuple(t.get("musicbrainz_albumid") or ()) for t in p.targets}

    def test_discogs_preferred_writes_the_originals_id(self):
        self.assertEqual(self.run_it("discogs"), {(t3.OLD_MB,)})

    def test_no_preference_writes_none(self):
        self.assertEqual(self.run_it(""), {()})

    def test_an_original_with_other_tracks_writes_none(self):
        self.extra = 1
        self.assertEqual(self.run_it("discogs"), {()})
