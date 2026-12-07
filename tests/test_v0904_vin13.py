# 0.9.4 VIN-13 (decided 2026-11-29 and 2026-12-02): a vinyl rip's Album tag always carries its
# bracket - whatever the album-edition option, its pressing unproven too ("[Vinyl Rip PBTHAL ripped
# 2012]", never another pressing's year or catalogue number), never a barcode a database lists as a
# catalogue number (VIN-11) - the same text in TagMender and the Discogs Enrichment plugin
# (naming.album_rip_edition, vendored as tm_editions). Synthetic data only.
import sys
import os
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import naming  # noqa: E402

REC = {"media": ['12" Vinyl'], "date": ["1977"], "originalyear": ["1977"], "~rip_vinyl": ["1"]}


def ed(extra=None, mode="edition_year", **rip):
    t = dict(REC, **(extra or {}))
    for k, v in rip.items():
        t["~" + k] = [v]
    return naming.album_rip_edition(t, mode)


class VIN13_AlbumRipEdition(unittest.TestCase):
    def test_VIN13_proven(self):
        self.assertEqual(ed(ripper="PBTHAL", rip_catalog="SRM-1-1184", rip_year="2012"),
                         "1977 Vinyl Rip PBTHAL SRM-1-1184 ripped 2012")
        self.assertEqual(ed(ripper="Yeraycito", rip_version="Master Series", rip_catalog="ECM 1047 ST"),
                         "1977 Vinyl Rip Yeraycito Master Series ECM 1047 ST")

    def test_VIN13_a_barcode_is_no_catalogue_number(self):
        # (VIN-11: Discogs 10315855 lists 0614223116013 as its catalogue number)
        self.assertEqual(ed(rip_catalog="0614223116013"), "1977 Vinyl Rip")
        self.assertEqual(ed(rip_catalog="61422-31160-1"), "1977 Vinyl Rip 61422-31160-1")

    def test_VIN13_unproven_names_the_rip_never_a_pressing(self):
        unproven = {"~edition_unproven": ["1"]}
        self.assertEqual(ed(unproven, ripper="PBTHAL", rip_catalog="SRM-1-1184", rip_year="2012"),
                         "Vinyl Rip PBTHAL ripped 2012")
        self.assertEqual(ed(unproven), "Vinyl Rip")

    def test_VIN13_whatever_the_edition_option(self):
        self.assertEqual(ed(mode="off", rip_catalog="CAT 1"), "1977 Vinyl Rip CAT 1")
        self.assertEqual(ed(mode="edition", rip_catalog="CAT 1"), "Vinyl Rip CAT 1")

    def test_VIN13_release_no_record_and_no_rip(self):
        self.assertEqual(ed({"media": ["CD"]}, ripper="PBTHAL", rip_catalog="X 1"), "Vinyl Rip PBTHAL")
        self.assertEqual(naming.album_rip_edition({"media": ['12" Vinyl'], "date": ["1977"]}), "")

    def test_VIN13_setting_off_plain(self):
        self.assertEqual(ed({"~rip_plain": ["1"]}, ripper="PBTHAL", rip_catalog="SRM-1-1184"), "1977 Vinyl Rip")


class VIN13_FolderNamesTheBracketOnce(unittest.TestCase):
    def test_VIN13_unproven_bracket_once_and_fresh(self):
        for album, extra, want in (
                ("Piano Man [Vinyl Rip PBTHAL ripped 2012]", {"~ripper": "PBTHAL", "~rip_year": "2012"},
                 "Vinyl Rip PBTHAL ripped 2012"),
                ("Piano Man [Vinyl Rip]", {"~ripper": "PBTHAL"}, "Vinyl Rip PBTHAL")):
            t = {"album": [album], "albumartist": ["Billy Joel"], "media": ['12" Vinyl'], "originalyear": ["1973"],
                 "~rip_vinyl": ["1"], "~edition_unproven": ["1"], **{k: [v] for k, v in extra.items()}}
            out = naming.render("%album%$if(%_edition%, [%_edition%])", t)
            self.assertEqual(out[0] if isinstance(out, list) else out, f"Piano Man [{want}]", (album, out))


import test_v0872_vin_vinyl_rips as vt  # noqa: E402,F811


def _albums(plan):
    return {Path(a["source_dir"]).name: {v for fe in a["files"] for v in (fe["changes"].get("album") or [])}
            for a in plan["albums"]}


class VIN13_UnprovenRipThroughThePlan(vt.VinBase):
    def test_VIN13_unproven_vinyl_rip_album_tag(self):
        # (PRF-1: nothing of the copy proves the pressing - no number in the folder - yet its Album
        # tag still names the rip; never the pressing's year nor its catalogue number. Since PRS-1
        # (ARCHITECTURE_V2 1b item 4, 2026-12-06) the only record pressing listed, of the rip's own
        # media and lengths, is inferred and written in full: this shape holds where no pressing is
        # inferred - here with the inference switched off)
        name = "1973 - Piano Man [Vinyl Rip PBTHAL 24bit 96khz]"
        self.rip(name, 96000)
        with mock.patch.dict(os.environ, {"TAGMENDER_NO_PRESSING_INFERENCE": "1"}):
            got = _albums(self.moving(self.http()).plan(self.lib / "Billy Joel"))
        titles = got.get(name) or set()
        self.assertTrue(titles, got)
        self.assertTrue(all(t.startswith("Piano Man [Vinyl Rip PBTHAL") and "SRM" not in t and "1977" not in t
                            for t in titles), got)
        # (PRS-1: the only record pressing listed is inferred, its year and number in the bracket)
        got = _albums(self.moving(self.http()).plan(self.lib / "Billy Joel"))
        self.assertTrue(got.get(name) and all(t.endswith(" [1977 Vinyl Rip PBTHAL SRM-1-1184]") for t in got[name]), got)


if __name__ == "__main__":
    unittest.main()
