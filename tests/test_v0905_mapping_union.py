"""plugins_builtin/discogs/discogs_mapping.py is one file with the Discogs Enrichment plugin's
discogs_mapping.py (0.9.5): what TagMender gained from the plugin's copy - BAR-10/BAR-11 the
barcode as the digits its bars encode (the "Scanned" entry first, the check digit holding),
BAR-15 a "catalogue number" that is the barcode dropped, MED-25 the media the medium only with
Discogs's descriptions a tag of their own, NAM-14 a sort tag Discogs never overwrites, DAT-5 a
full date never replaced by its year, NAM-15 the album row's artist MusicBrainz's name of the
album artist ("Yellowjackets", not Discogs' "The Yellowjackets") - and a check that the two
copies have not drifted apart. No network."""
import os as _os, tempfile as _tempfile  # noqa: E401
_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
_os.environ.setdefault("TAGMENDER_TAGGER_INI", "/nonexistent")

import hashlib  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "plugins_builtin" / "discogs"))
import discogs_mapping as dmap  # noqa: E402

MINE = HERE / "plugins_builtin" / "discogs" / "discogs_mapping.py"
PLUGIN = HERE.parent / "picard-discogs-enrichment" / "discogs_mapping.py"


def barcodes(*values):
    return {"identifiers": [{"type": "Barcode", "value": v, "description": d} for v, d in values]}


class SameMapping(unittest.TestCase):
    @unittest.skipUnless(PLUGIN.exists(), "Discogs Enrichment checkout not found at ../picard-discogs-enrichment")
    def test_the_plugins_copy_is_this_one(self):
        self.assertEqual(hashlib.sha256(MINE.read_bytes()).hexdigest(),
                         hashlib.sha256(PLUGIN.read_bytes()).hexdigest(),
                         "plugins_builtin/discogs/discogs_mapping.py differs from the plugin's "
                         "discogs_mapping.py: change both together")


class BAR10_BAR11_ReleaseBarcode(unittest.TestCase):
    def test_BAR11_the_scanned_entry_first_as_its_digits(self):
        rel = barcodes(("0 9362-47031-2 9", "Text"), ("0093624703129", "Scanned"))
        self.assertEqual(dmap.release_barcode(rel), "093624703129")
        self.assertEqual(dmap.extract_discogs_fields(rel)["barcode"], "093624703129")

    def test_BAR11_an_entry_whose_check_digit_fails_is_passed_over(self):
        rel = barcodes(("0 7599-25204-2 4", "Text"), ("0 76732-6236-2 6", "Printed"))
        self.assertEqual(dmap.release_barcode(rel), "076732623626")

    def test_BAR10_digits_of_a_barcode_length_none_valid(self):
        self.assertEqual(dmap.release_barcode(barcodes(("0 7599-25204-2 4", "Text"))), "075992520424")
        self.assertEqual(dmap.release_barcode(barcodes(("1 2345", None))), "")

    def test_BAR10_a_price_add_on_is_dropped(self):
        self.assertEqual(dmap.barcode_digits("0 7599-25204-2 3 52"), "075992520423")

    def test_BAR15_a_catalogue_number_that_is_the_barcode_is_dropped(self):
        rel = dict(barcodes(("6 93723 40582 7", "Text")),
                   labels=[{"name": "Inside Out", "catno": "IOMCD 191"},
                           {"name": "Inside Out", "catno": "6 93723 40582 7"}])
        self.assertEqual(dmap.extract_discogs_fields(rel)["catalognumber"], ["IOMCD 191"])

    def test_BAR15_the_labels_only_number_stays_when_it_is_the_barcode(self):
        rel = dict(barcodes(("093624899051", "Scanned")),
                   labels=[{"name": "Reprise", "catno": "093624899051"}])
        self.assertEqual(dmap.extract_discogs_fields(rel)["catalognumber"], ["093624899051"])


class MED25_MediaTheMediumOnly(unittest.TestCase):
    def test_MED25_media_and_descriptions(self):
        cases = [
            ([{"name": "CD", "qty": "1", "descriptions": ["Album"]}], "CD", ["Album"]),
            ([{"name": "CD", "qty": "2", "descriptions": ["Album"]}, {"name": "DVD", "qty": "1"}],
             "2×CD + DVD", ["Album"]),
            ([{"name": "File", "qty": "11", "descriptions": ["FLAC", "Album"]}], "Digital Media", ["FLAC", "Album"]),
            ([{"name": "SACD", "qty": "1", "descriptions": ["Hybrid", "Multichannel"]}], "Hybrid SACD",
             ["Hybrid", "Multichannel"]),
        ]
        for formats, media, descriptions in cases:
            self.assertEqual(dmap.media_of_formats(formats), (media, descriptions))

    def test_MED25_the_album_fields(self):
        f = dmap.extract_discogs_fields({"formats": [{"name": "CD", "qty": "1",
                                                      "descriptions": ["Album", "Deluxe Edition"]}]})
        self.assertEqual(f["media"], "CD")
        self.assertEqual(f["discogs_format_descriptions"], ["Album", "Deluxe Edition"])


class NAM14_DAT5_Guards(unittest.TestCase):
    def test_NAM14_a_sort_tag_is_only_filled(self):
        for mode in (dmap.MODE_OVERRIDE, dmap.MODE_COMBINE):
            self.assertIsNone(dmap.resolve_field_value(["Sherinian, Derek"], "Derek Sherinian", mode,
                                                       field="artistsort"))
        self.assertEqual(dmap.resolve_field_value([], "Derek Sherinian", dmap.MODE_OVERRIDE,
                                                  field="albumartistsort"), ["Derek Sherinian"])

    def test_DAT5_a_full_date_is_not_replaced_by_its_year(self):
        self.assertIsNone(dmap.resolve_field_value(["2004-11-08"], "2004", dmap.MODE_OVERRIDE, field="date"))
        self.assertEqual(dmap.resolve_field_value(["2004"], "2004-11-08", dmap.MODE_OVERRIDE, field="date"),
                         ["2004-11-08"])


class Meta(dict):
    """The little of Picard's Metadata settle_artist_credits uses."""
    def getall(self, k):
        v = self.get(k)
        return list(v) if isinstance(v, list) else ([v] if v not in (None, "") else [])

    def delete(self, k):
        self.pop(k, None)


class NAM15_AlbumArtistsMusicBrainzName(unittest.TestCase):
    def test_NAM15_the_album_row_takes_the_album_artists_name_the_aside(self):
        meta = Meta(albumartist=["Yellowjackets"], musicbrainz_albumartistid=["id-1"])
        before = dmap.snapshot_artist_credits(meta)
        meta["artist"] = ["The Yellowjackets"]                    # (Discogs' credit)
        dmap.settle_artist_credits(meta, before, {"artist"}, True, None)
        self.assertEqual(meta["artist"], ["Yellowjackets"])

    def test_NAM15_another_artist_stays(self):
        meta = Meta(albumartist=["Yellowjackets"], musicbrainz_albumartistid=["id-1"])
        before = dmap.snapshot_artist_credits(meta)
        meta["artist"] = ["Russell Ferrante"]
        dmap.settle_artist_credits(meta, before, {"artist"}, True, None)
        self.assertEqual(meta["artist"], ["Russell Ferrante"])



class MED25_EditionNameFromDescriptions(unittest.TestCase):
    def test_MED25_deluxe_edition_read_from_the_descriptions(self):
        # (the medium alone in media - "CD" -, Discogs's descriptions in their own tag: ED-3b still reads
        # "Deluxe Edition", ED-3 "Reissue", ED-7 an unofficial release)
        import naming
        t = {"media": ["CD"], "discogs_format_descriptions": ["Album", "Deluxe Edition"], "date": ["2023"],
             "originalyear": ["2019"]}
        self.assertEqual(naming.edition(t), "2023 Deluxe Edition")
        t = {"media": ["CD"], "discogs_format_descriptions": ["Album", "Reissue"], "date": ["2023"], "originalyear": ["2019"]}
        self.assertEqual(naming.edition(t), "2023 Reissue")
        t = {"media": ["CD"], "discogs_format_descriptions": ["Unofficial Release"], "date": ["2023"], "originalyear": ["2019"]}
        self.assertEqual(naming.edition(t), "")

if __name__ == "__main__":
    unittest.main()
