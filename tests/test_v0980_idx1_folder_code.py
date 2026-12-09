"""IDX-1 / REL-2 (owner, 2026-12-08, ARCHITECTURE_V2 decision 48): an album identified by its content in
the local release index, several pressings holding its discs alike, is no longer written as "the
closest" when the folder's own name carries a code that points to one of them:
- a folder barcode (BAR-14) on exactly one of the tied pressings proves it (TAGMENDER_PRESSING proven),
  as a barcode does elsewhere;
- a folder catalogue number on exactly one gives the catalogue tier (TAGMENDER_PRESSING=catalogue);
- a code on several narrows the tie to those, no promotion; on none, nothing changes;
- a pressing whose barcode is another than your copy's is never promoted by a catalogue number.
Found on "[2009.03.23, RHEADCDX 1] PAblo HONEY [2 CD + DVD, box set, ltd.]": seven pressings alike, the
one carrying RHEADCDX 1 written only as "inferred". Synthetic albums, mocked providers."""
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0960_idx1_content_blocked as idx  # noqa: E402
import test_v0961_wa_review_engine as wa  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import executor  # noqa: E402
import plan as pl  # noqa: E402
import release_index as ri  # noqa: E402

EIGHT = wa.EIGHT
TITLE = "Gathered"
CATNO = "RHEADCDX 1"


def ean(body12):
    """BODY12 with its EAN-13 check digit."""
    t = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(body12))
    return body12 + str((10 - t % 10) % 10)


BARCODE = ean("509999640791")
OTHER_BARCODE = ean("509999640792")
THIRD_BARCODE = ean("509999640793")


def folder_name(catno=None, barcode=None):
    bits = ", ".join(x for x in ("2009.03.23", catno, barcode) if x)
    return f"[{bits}] PAblo HONEY [2 CD + DVD, box set, ltd.]"


class _IDX1FolderCode(IDXBase):
    def pressings(self, n=7, catnos=None, barcodes=None, discids=None):
        """N releases of EIGHT, one release group; release k with catalogue number CATNOS[k], barcode
        BARCODES[k] and its medium's disc ID DISCIDS[k] when given. Their gids, in the index's order."""
        d = FakeDump(seed=11)
        gids = [d.add_release(TITLE, [{"lengths": [s * 1000 for s in EIGHT], "discid": (discids or {}).get(k)}],
                              catno=(catnos or {}).get(k), barcode=(barcodes or {}).get(k))[1] for k in range(n)]
        rows = d.rows["release"]
        for k in range(1, n):
            rows[k][ri._COLS["release"]["release_group"]] = rows[0][ri._COLS["release"]["release_group"]]
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        return gids

    def album(self, name, cd=False, **tags):
        """EIGHT untagged files (TAGS: tags each carries) in Stuff/NAME - a CD rip's (44.1 kHz, whole
        seconds: a TOC, so a disc ID) when CD."""
        top = self.lib / "Stuff" / name
        top.mkdir(parents=True, exist_ok=True)
        for i, s in enumerate(EIGHT):
            if cd:
                subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                                f"sine=frequency={300 + 20 * i}:duration={s}", "-ar", "44100", "-ac", "1",
                                str(top / f"Track {i + 1:02d}.flac"), "-y"], check=True)
            else:
                flac(top, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i, **tags)
        return top

    @staticmethod
    def disc_id(folder):
        import match_albums as ma
        fs = sorted(folder.glob("*.flac"))
        return ma.mb_discid(ma.disc_tocs([(f, dict(ma.read_file(f), disc_eff=1)) for f in fs])[1])

    def plan_of(self, gids):
        engine._INDEX_CONN.__dict__.clear()
        eng = self.engine(wa.NoSearchHttp(mb=[idx.mb(g, TITLE, [EIGHT]) for g in gids]))
        props = [p for p in eng.proposals(self.lib) if p.files]
        self.assertEqual(len(props), 1, [(p.source_dir, p.status) for p in props])
        p = props[0]
        self.assertEqual(p.status, "identified", (p.reason, p.notes))
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)
        return eng, p

    def assertGuessed(self, p):
        self.assertTrue(p.guessed_pick, p.notes)
        self.assertNotIn(pl.pressing_tier_of(p), ("proven", "catalogue"), p.notes)
        self.assertFalse(pl._code_proven(p))


class IDX1_FolderCatnoPicksAPressing(_IDX1FolderCode):
    def test_IDX1_folder_catno_on_one_of_seven_alike_is_the_catalogue_tier(self):
        g = self.pressings(catnos={3: CATNO, 0: "RHEADCD 1", 5: "XLCD 999"})
        self.album(folder_name(CATNO))
        _eng, p = self.plan_of(g)
        self.assertEqual(p.release_id, g[3], p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "catalogue", p.notes)
        self.assertFalse(p.guessed_pick, p.notes)
        self.assertTrue(any("catalogue number" in n and g[3] in n for n in p.notes), p.notes)
        self.assertIn("catalogue number", p.pressing_notes or "")

    def test_IDX1_folder_catno_pick_is_idempotent(self):
        g = self.pressings(catnos={3: CATNO})
        self.album(folder_name(CATNO))
        eng, p = self.plan_of(g)
        self.assertEqual((p.release_id, pl.pressing_tier_of(p)), (g[3], "catalogue"), p.notes)
        executor.Executor(pl.build([p], eng.profile)).run()
        eng, again = self.plan_of(g)
        self.assertEqual((again.release_id, pl.pressing_tier_of(again)), (g[3], "catalogue"), again.notes)
        changes = [fe["changes"] for a in pl.build([again], eng.profile)["albums"] for fe in a["files"]]
        self.assertEqual(changes, [{}] * len(changes), "re-planned, the pick writes nothing")


class IDX1_FolderBarcodeProvesAPressing(_IDX1FolderCode):
    def test_IDX1_folder_barcode_on_one_of_seven_alike_is_proven(self):
        g = self.pressings(barcodes={4: BARCODE, 1: OTHER_BARCODE})
        self.album(folder_name(barcode=BARCODE))
        _eng, p = self.plan_of(g)
        self.assertEqual(p.release_id, g[4], p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "proven", p.notes)
        self.assertFalse(p.guessed_pick, p.notes)
        self.assertTrue(any("barcode" in n and g[4] in n for n in p.notes), p.notes)


class IDX1_FolderCodeNoPromotion(_IDX1FolderCode):
    def test_IDX1_folder_catno_on_two_narrows_without_promotion(self):
        g = self.pressings(catnos={2: CATNO, 5: CATNO})
        self.album(folder_name(CATNO))
        _eng, p = self.plan_of(g)
        self.assertIn(p.release_id, (g[2], g[5]), p.notes)
        self.assertGuessed(p)

    def test_IDX1_folder_catno_on_none_changes_nothing(self):
        g = self.pressings(catnos={1: "XLCD 999", 4: "RHEADCD 2"})
        plain = self.album("unknown rip")
        _eng, p0 = self.plan_of(g)
        plain.rename(plain.parent / folder_name(CATNO))
        _eng, p = self.plan_of(g)
        self.assertEqual(p.release_id, p0.release_id, p.notes)
        self.assertGuessed(p)

    def test_IDX1_catno_pressing_with_another_barcode_than_the_folders_is_not_promoted(self):
        # (your folder's barcode is on none of them; the one carrying your catalogue number lists another
        # barcode - a different product, never promoted: unknown is fine, different never)
        g = self.pressings(catnos={3: CATNO}, barcodes={3: OTHER_BARCODE})
        self.album(folder_name(CATNO, BARCODE))
        _eng, p = self.plan_of(g)
        self.assertGuessed(p)
        self.assertFalse(any(f"is on MusicBrainz release {g[3]}" in n for n in p.notes), p.notes)

    def test_IDX1_folder_barcode_against_the_tags_own_barcode_is_not_used(self):
        # (your files' own barcode is another than your folder's: the folder's proves nothing)
        g = self.pressings(barcodes={4: BARCODE})
        self.album(folder_name(barcode=BARCODE), barcode=OTHER_BARCODE)
        _eng, p = self.plan_of(g)
        self.assertGuessed(p)

    def test_IDX1_folder_catno_on_a_pressing_your_disc_id_is_not_on_is_not_promoted(self):
        # (your disc ID is on two of them - stronger than a folder's number: the number on a third
        # promotes nothing; the pick stays among those carrying your disc ID, a guess)
        top = self.album(folder_name(CATNO), cd=True)
        did = self.disc_id(top)
        g = self.pressings(catnos={3: CATNO}, discids={1: did, 2: did, 3: "AAAAAAAAAAAAAAAAAAAAAAAAAAA-"})
        _eng, p = self.plan_of(g)
        self.assertIn(p.release_id, (g[1], g[2]), p.notes)
        self.assertGuessed(p)

    def test_IDX1_folder_barcode_on_a_pressing_listing_another_disc_id_is_not_promoted(self):
        # (review 2026-12-09: your disc ID is on none of them; the one carrying your folder's barcode lists
        # another disc ID on your medium - a different disc: unknown is fine, different never)
        self.album(folder_name(barcode=BARCODE), cd=True)
        g = self.pressings(barcodes={4: BARCODE}, discids={4: "AAAAAAAAAAAAAAAAAAAAAAAAAAA-"})
        _eng, p = self.plan_of(g)
        self.assertNotEqual(p.release_id, g[4], p.notes)
        self.assertGuessed(p)

    def test_IDX1_folder_catno_on_a_pressing_listing_another_disc_id_is_not_promoted(self):
        self.album(folder_name(CATNO), cd=True)
        g = self.pressings(catnos={4: CATNO}, discids={4: "AAAAAAAAAAAAAAAAAAAAAAAAAAA-"})
        _eng, p = self.plan_of(g)
        self.assertNotEqual(p.release_id, g[4], p.notes)
        self.assertGuessed(p)

    def test_IDX1_folder_catno_on_a_pressing_listing_no_disc_id_is_still_the_catalogue_tier(self):
        # (your disc ID unknown on every one of them: the folder's number still picks its pressing)
        self.album(folder_name(CATNO), cd=True)
        g = self.pressings(catnos={4: CATNO})
        _eng, p = self.plan_of(g)
        self.assertEqual((p.release_id, pl.pressing_tier_of(p)), (g[4], "catalogue"), p.notes)

    def test_IDX1_your_barcodes_conflicting_a_catno_never_picks_a_pressing_of_a_third_barcode(self):
        # (recheck 2026-12-09: your folder's barcode and your own tags' differ - your copy's barcode is
        # unknown, so a pressing listing a third barcode is not ruled out by it: no code of yours is used)
        g = self.pressings(catnos={3: CATNO}, barcodes={3: THIRD_BARCODE})
        self.album(folder_name(CATNO, BARCODE), barcode=OTHER_BARCODE)
        _eng, p = self.plan_of(g)
        self.assertGuessed(p)

    def test_IDX1_your_barcodes_conflicting_a_catno_never_picks_the_tags_barcodes_pressing(self):
        # (the catalogue number on the pressing of your tags' barcode, your folder's barcode on another)
        g = self.pressings(catnos={3: CATNO}, barcodes={3: OTHER_BARCODE, 1: BARCODE})
        self.album(folder_name(CATNO, BARCODE), barcode=OTHER_BARCODE)
        _eng, p = self.plan_of(g)
        self.assertGuessed(p)

    def test_IDX1_another_taggers_barcode_never_makes_a_shared_catno_one_pressings(self):
        # (review 2026-12-09: the barcode Picard wrote came from the release it picked - TAG-2 - so it
        # rules out no pressing: your folder's number on two of them only narrows the tie)
        g = self.pressings(catnos={2: CATNO, 5: CATNO}, barcodes={2: BARCODE, 5: OTHER_BARCODE})
        self.album(folder_name(CATNO), barcode=BARCODE, MUSICBRAINZ_ALBUMID=g[2])
        _eng, p = self.plan_of(g)
        self.assertGuessed(p)
        self.assertFalse(any("alone - that pressing" in n for n in p.notes), p.notes)


if __name__ == "__main__":
    unittest.main()
