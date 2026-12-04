"""ED-10: an audiophile organization's pressing is named after it in the edition - "[1994 MFSL]",
not "[1994 Remaster]" (XTC - Skylarking, MFSL Ultradisc II UDCD 615) - in TagMender's folders and
Album tag, and in the Picard naming script's edition lines (%_audiophile%, set by the Discogs
Enrichment plugin). The profile's naming.audiophile (on by default) turns it off."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import naming  # noqa: E402
import profiles  # noqa: E402
import vinylrip  # noqa: E402

SKYLARKING = {"album": ["Skylarking"], "media": ["CD, Album, Reissue, Remastered"], "date": ["1994-11-15"],
              "originaldate": ["1986-10-27"], "originalyear": ["1986"],
              "label": ["Mobile Fidelity Sound Lab", "Geffen Records"], "catalognumber": ["UDCD 615"]}


class AudiophileMark(unittest.TestCase):
    def test_by_label_series_or_catalogue_number(self):
        self.assertEqual(naming.audiophile_mark(SKYLARKING), "MFSL")
        self.assertEqual(naming.audiophile_mark({"label": ["Mobile Fidelity Sound Lab (2)"]}), "MFSL")
        self.assertEqual(naming.audiophile_mark({"label": ["Geffen"], "discogs_series": ["Original Master Recording"]}),
                         "MFSL")
        self.assertEqual(naming.audiophile_mark({"label": ["Geffen"], "catalognumber": ["UDCD 682"]}), "MFSL")
        self.assertEqual(naming.audiophile_mark({"label": ["Warner"], "catalognumber": ["GZS-1031"]}), "DCC")
        self.assertEqual(naming.audiophile_mark({"label": ["Analogue Productions"]}), "AP")
        self.assertEqual(naming.audiophile_mark({"label": ["Reference Recordings"]}), "RR")
        self.assertEqual(naming.audiophile_mark({"label": ["Audio Fidelity"]}), "AF")
        self.assertEqual(naming.audiophile_mark({"label": ["DCC Compact Classics, Inc."]}), "DCC")
        self.assertEqual(naming.audiophile_mark({"label": ["Victor"], "media": ["CD, Album, Reissue, XRCD24"]}), "XRCD")

    def test_none_for_others_unproven_or_off(self):
        self.assertEqual(naming.audiophile_mark({"label": ["Geffen Records"], "catalognumber": ["GHSD-24118"]}), "")
        self.assertEqual(naming.audiophile_mark({**SKYLARKING, "~edition_unproven": ["1"]}), "")
        self.assertEqual(naming.audiophile_mark({**SKYLARKING, "~audiophile_off": ["1"]}), "")
        # (a word inside another label's name is not that label: "Linn" is not "Linnea Records")
        self.assertEqual(naming.audiophile_mark({"label": ["Linnea Records"]}), "")

    def test_the_first_discs_label_wins(self):
        t = {**SKYLARKING, "label": ["Geffen Records"], "~edition_media": ["CD"], "~edition_date": ["1994"],
             "~edition_label": ["Mobile Fidelity Sound Lab"]}
        self.assertEqual(naming.audiophile_mark(t), "MFSL")


class AudiophileEdition(unittest.TestCase):
    def test_skylarking_mfsl(self):
        self.assertEqual(naming.edition(SKYLARKING), "1994 MFSL")
        self.assertEqual(naming.edition(SKYLARKING, "edition"), "MFSL")
        self.assertEqual(naming.edition({**SKYLARKING, "~audiophile_off": ["1"]}), "1994 Remaster")
        self.assertEqual(naming.edition({**SKYLARKING, "~edition_hd": ["1"]}), "1994 MFSL HD")

    def test_sacd_vinyl_and_an_original(self):
        sacd = {"media": ["Hybrid SACD (SACD layer)"], "date": ["2010"], "originaldate": ["1975"],
                "catalognumber": ["UDSACD 2045"]}
        self.assertEqual(naming.edition(sacd), "2010 MFSL SACD")
        lp = {"media": ['12" Vinyl'], "date": ["1980"], "originaldate": ["1973"],
              "label": ["Mobile Fidelity Sound Lab"]}
        self.assertEqual(naming.edition(lp), "1980 MFSL Vinyl Rip")
        # an audiophile label's own first release is marked too (always, as an SACD is)
        self.assertEqual(naming.edition({"media": ["CD"], "date": ["1991"], "originaldate": ["1991"],
                                         "label": ["Chesky Records"]}), "1991 Chesky")

    def test_others_unchanged(self):
        t = {"media": ["CD"], "date": ["1999"], "originaldate": ["1991"], "label": ["Geffen"]}
        self.assertEqual(naming.edition(t), "1999 Remaster")
        self.assertEqual(naming.edition({**SKYLARKING, "~edition_unproven": ["1"]}), "")

    def test_a_vinyl_rip_bracket_with_the_mark_is_read_back(self):
        self.assertTrue(vinylrip._OWN_FOLDER.match("1980 MFSL Vinyl Rip PBTHAL MFSL 1-045 ripped 2012"))
        self.assertEqual(vinylrip._OWN_FOLDER.match("1980 MFSL Vinyl Rip PBTHAL ripped 2012").group("year"), "2012")


class AudiophileFolders(unittest.TestCase):
    TPL = "%albumartist%/%album%$if(%_edition%, [%_edition%])/%title%"

    def test_folder_named_after_it(self):
        t = {**SKYLARKING, "albumartist": ["XTC"], "title": ["Summer's Cauldron"]}
        self.assertEqual(naming.render(self.TPL, t)[1], "Skylarking [1994 MFSL]")

    def test_picard_lines_use_audiophile(self):
        """The lines pasted into Picard name it as TagMender does, from %_audiophile%."""
        lines = naming.tagscript("edition_year").replace("$noop( In the file naming script, before the folders: )", "")
        tpl = lines + "%albumartist%/%album%$if(%_edition%, [%_edition%])/%title%"
        naming.compile_template(tpl)
        base = {"albumartist": ["XTC"], "title": ["Summer's Cauldron"], "album": ["Skylarking"], "media": ["CD"],
                "date": ["1994-11-15"], "originaldate": ["1986-10-27"]}
        self.assertEqual(naming.render(tpl, {**base, "~audiophile": ["MFSL"]})[1], "Skylarking [1994 MFSL]")
        self.assertEqual(naming.render(tpl, base)[1], "Skylarking [1994 Remaster]")
        sacd = {**base, "media": ["SACD"], "date": ["2010"], "~audiophile": ["MFSL"]}
        self.assertEqual(naming.render(tpl, sacd)[1], "Skylarking [2010 MFSL SACD]")

    def test_a_script_strips_the_mark_off_the_album_tag(self):
        """A preset with its own edition lines takes "[1994 MFSL]" off the Album tag like "[1994 Remaster]",
        so the folder names it once."""
        out = naming.with_editions(naming.PRESETS["all-music"], "edition_year")
        t = {**SKYLARKING, "album": ["Skylarking [1994 MFSL]"], "albumartist": ["XTC"], "title": ["Summer's Cauldron"],
             "tracknumber": ["1"], "discnumber": ["1"], "totaldiscs": ["1"]}
        folder = [p for p in naming.render(out, t) if "Skylarking" in p][0]
        self.assertEqual(folder.count("1994 MFSL"), 1, folder)


class AudiophileSetting(unittest.TestCase):
    def test_default_on_and_validated(self):
        self.assertIs(profiles.DEFAULTS["naming"]["audiophile"], True)
        import copy
        data = copy.deepcopy(profiles.DEFAULTS)
        data["naming"]["audiophile"] = "yes"
        self.assertTrue(any("naming.audiophile" in x for x in profiles.validate(data)))
        data["naming"]["audiophile"] = False
        self.assertFalse(any("naming.audiophile" in x for x in profiles.validate(data)))

if __name__ == "__main__":
    unittest.main(verbosity=2)
