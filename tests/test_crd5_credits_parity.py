"""CRD-5 (2026-12-06): every credit of a release and its recordings, the same in TagMender and the
Discogs Enrichment plugin. One MusicBrainz release and one Discogs release (tests/data/
credits_parity/, the same three files in the plugin's tests/data/credits_parity/) give
expected.json through TagMender's mapping here and through the plugin's in its
tests/test_credits_parity.py."""
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins_builtin" / "discogs"))

import credits_map  # noqa: E402
import mb_tags  # noqa: E402
import discogs_mapping as dm  # noqa: E402

DATA = HERE / "data" / "credits_parity"
PLUGIN = ROOT.parent / "picard-discogs-enrichment"


def load(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def discogs_tags(release, mapping):
    """Each track's credit, company and identifier tags of a Discogs release: the album's
    (extract_discogs_fields), a track's own credits (CRD-1, CRD-3) replacing the album's tag."""
    def keep(k):
        return mapping.credits_map.is_credit_tag(k) or k.startswith(("discogs_company_", "discogs_identifier_")) \
            or k == "barcode"
    album = {k: (list(v) if isinstance(v, list) else [v]) for k, v in mapping.extract_discogs_fields(release).items()
             if keep(k)}
    scope = mapping.track_credit_scope(release)
    out = []
    for entry in release.get("tracklist") or []:
        t = {k: list(v) for k, v in album.items()}
        t.update(mapping.track_credits(entry, scope, release))
        out.append(t)
    return out


class Parity(unittest.TestCase):
    def test_musicbrainz_release_gives_the_expected_tags(self):
        want = load("expected.json")["musicbrainz"]
        got = [{k: v for k, v in t.items() if credits_map.is_credit_tag(k)}
               for t in mb_tags.release_tags(load("mb_release.json"), {"release_ars": True, "track_ars": True})]
        self.assertEqual(got, want)
        # (the plugin's own walk of the same JSON: credits_map.mb_track_credits)
        self.assertEqual(credits_map.mb_track_credits(load("mb_release.json")), want)

    def test_discogs_release_gives_the_expected_tags(self):
        self.assertEqual(discogs_tags(load("discogs_release.json"), dm), load("expected.json")["discogs"])

    def test_every_credit_of_the_owner_list_is_written(self):
        mb = load("expected.json")["musicbrainz"]
        keys = set().union(*mb)
        for k in ("producer", "mixer", "engineer", "performer:bass guitar", "performer:lead vocals", "composer",
                  "lyricist", "writer", "arranger", "conductor", "performer:orchestra", "performer:chorus master",
                  "remixer", "credit:liner notes", "credit:design", "credit:photography", "publisher",
                  "credit:phonographic copyright", "credit:copyright", "isrc", "iswc", "work", "movement",
                  "credit:recorded at", "credit:recording date"):
            self.assertIn(k, keys)
        self.assertIn("Max Master", mb[0]["engineer"])               # (mastering)
        self.assertIn("Rae Recorder", mb[0]["engineer"])             # (recording)

    @unittest.skipUnless((PLUGIN / "tests" / "data" / "credits_parity").exists(),
                         "Discogs Enrichment checkout not found at ../picard-discogs-enrichment")
    def test_the_plugins_fixtures_are_these(self):
        for name in ("mb_release.json", "discogs_release.json", "expected.json"):
            self.assertEqual((PLUGIN / "tests" / "data" / "credits_parity" / name).read_bytes(),
                             (DATA / name).read_bytes(), name)


class DiscogsRoles(unittest.TestCase):
    def test_one_tag_for_each_job_whatever_its_spelling(self):
        self.assertEqual(credits_map.discogs_role_tag("Photography By"), "discogs_credit_photography")
        self.assertEqual(credits_map.discogs_role_tag("Photography"), "discogs_credit_photography")
        self.assertEqual(credits_map.discogs_role_tag("Liner Notes By"), "discogs_credit_liner_notes")
        self.assertEqual(credits_map.discogs_role_tag("Design By"), "discogs_credit_design")

    def test_librettist_choir_and_instruments_as_musicbrainz_names_them(self):
        for role, tag in (("Libretto By", "lyricist"), ("Choir", "performer:choir vocals"),
                          ("Chorus", "performer:choir vocals"), ("Backing Vocals", "performer:background vocals"),
                          ("Keyboards", "performer:keyboard"), ("Electric Bass", "performer:electric bass guitar"),
                          ("Bass Guitar", "performer:bass guitar"), ("Tenor Sax", "performer:tenor saxophone"),
                          ("Mastered By", "engineer"), ("Mastering", "engineer"), ("Programmed By",
                                                                                     "performer:programming"),
                          ("Chorus Director", "performer:chorus master"), ("Drums", "performer:drums")):
            self.assertEqual(credits_map.discogs_role_tag(role), tag, role)

    def test_renamed_tags_are_credits_rep2_takes_back(self):
        import match_albums
        for old in credits_map.renamed_discogs_tags():
            self.assertTrue(match_albums.credit_field(old), old)


class Defaults(unittest.TestCase):
    def test_track_relationships_and_places_are_asked_by_default(self):
        import tagger_settings
        self.assertTrue(tagger_settings.TAG_DEFAULTS["track_ars"])
        inc = mb_tags.inc_for(dict(tagger_settings.TAG_DEFAULTS))
        for x in ("recording-level-rels", "work-level-rels", "place-rels", "area-rels", "label-rels"):
            self.assertIn(x, inc.split("+"))

    def test_companies_and_identifiers_on_as_in_the_plugin(self):
        import profiles
        d = profiles.DEFAULTS["discogs_details"]
        self.assertIs(d["companies"], True)
        self.assertIs(d["identifiers"], True)

    def test_new_credit_tags_are_rep2_credits_and_partial_fields(self):
        import levels
        import match_albums
        for k in ("credit:liner notes", "publisher", "credit:recorded at"):
            self.assertTrue(match_albums.credit_field(k), k)
        self.assertTrue(levels.partial_field("credit:liner notes", {"tag_level": "enthusiast"}))
        self.assertTrue(levels.partial_field("iswc", {"tag_level": "enthusiast"}))


if __name__ == "__main__":
    unittest.main()
