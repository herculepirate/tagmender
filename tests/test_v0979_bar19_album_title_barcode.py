"""BAR-19 (2026-12-08, open to the owner; ARCHITECTURE_V2 1b item 4a, REL-2), from the owner's real
test (Radiohead - I Might Be Wrong, disc 6 of the 2007 7CD box, its files' album tag "I Might Be Wrong.
Live Recordings [7CD LTD Edn 2007 Box Set #5099951722920]", the box's barcode; its disc ID on five
standalone pressings): a 12- or 13-digit number standing alone in your files' album title, its check
digit valid, is your copy's barcode as the folder name's is (BAR-14). On one release, and the disc of
that release fitting your files (BOX-3: track count, titles in order, any listed length), it proves
that release over a disc ID shared by several pressings.

Synthetic folders (ffmpeg) and a stand-in for MusicBrainz and Discogs; nothing outside reached."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402
import plan as planmod  # noqa: E402
from test_v0821_engine_rules import SetHttp  # noqa: E402
from test_v0877_dsc12a_disc_not_box import LENS, flac, log_text, mb_toc, release  # noqa: E402

BOX_EAN = "5099951722920"          # (valid check digit)
BAD_EAN = "5099951722921"          # (the same digits, the check digit wrong)
ZERO_EAN = "0602475465928"         # (a Universal EAN-13: its leading zero ...)
ZERO_UPC = "602475465928"          # (... and the same code as a 12-digit UPC-A)
assert mc.valid_barcode(BOX_EAN) and not mc.valid_barcode(BAD_EAN)
assert mc.valid_barcode(ZERO_EAN) and mc.valid_barcode(ZERO_UPC)


def dg_box(rid=9001, barcode=BOX_EAN, disc2=None):
    """A two-disc box listing no lengths; disc 2 is "Alpha" (the files) unless DISC2 names others."""
    rows = [{"type_": "heading", "position": "", "title": "Omega"}]
    rows += [{"type_": "track", "position": f"1-{i + 1}", "title": f"Omega {i}", "duration": ""} for i in range(4)]
    rows += [{"type_": "heading", "position": "", "title": "Alpha"}]
    rows += [{"type_": "track", "position": f"2-{i + 1}", "title": t, "duration": ""}
             for i, t in enumerate(disc2 or [f"Alpha {i}" for i in range(3)])]
    return {"id": rid, "title": "Heart Box", "year": 2007, "released": "2007-12-10",
            "uri": f"https://www.discogs.com/release/{rid}", "artists": [{"name": "Band J", "id": 77}],
            "labels": [{"name": "Label DG", "catno": f"BOX-{rid}"}], "country": "UK",
            "identifiers": [{"type": "Barcode", "value": barcode, "description": "Box, scanned"}],
            "genres": ["Rock"], "styles": ["Rock"], "formats": [{"name": "CD", "qty": "2", "descriptions": ["Box Set"]}],
            "tracklist": rows}


class Http(SetHttp):
    """Disc 1's disc ID ("Alpha") on two standalone pressings, mb-a1 and mb-a2; a barcode search
    answers the releases listing that barcode (MusicBrainz: none; Discogs: its identifiers)."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/discid/" in url:
            did = url.split("/ws/2/discid/")[1].split("?")[0]
            if did != ma.mb_discid(mb_toc(1)):
                return None
            return {"id": did, "releases": [{"id": rid, "title": "Alpha", "media": [
                {"position": 1, "format": "CD", "discs": [{"id": did}]}]} for rid in ("mb-a1", "mb-a2")]}
        if host == "mb" and "/ws/2/release/?" in url and "barcode" in te.up.unquote(url):
            q = te.up.unquote(url.split("query=")[1].split("&")[0])
            return {"releases": [{"id": r["id"], "track-count": sum(len(m["tracks"]) for m in r["media"])}
                                 for r in self.mb.values() if r.get("barcode") and r["barcode"] in q]}
        if host == "discogs" and "/database/search" in url and "barcode=" in url:
            self.calls.append((host, url))
            code = te.up.unquote(url.split("barcode=")[1].split("&")[0])
            return {"results": [{"id": r["id"], "title": f"{r['artists'][0]['name']} - {r['title']}", "year": "2007"}
                                for r in self.dg.values()
                                if any(mc.barcode_key(i["value"]) == mc.barcode_key(code)
                                       for i in r.get("identifiers") or ())]}
        return super().get_json(url, host)


def carriers():
    rels = []
    for rid, country, catno in (("mb-a1", "US", "CAT-US"), ("mb-a2", "GB", "CAT-GB")):
        r = release(rid, "Alpha", [1], barcode="")
        r["country"], r["date"] = country, "2005"
        r["label-info"] = [{"catalog-number": catno, "label": {"name": "L"}}]
        r["media"][0]["discs"] = [{"id": ma.mb_discid(mb_toc(1))}]
        rels.append(r)
    return rels


class BAR19_Base(te.Base):
    def folder(self, album, name="Alpha", albums=None, **extra):
        d = self.lib / "Band J" / name
        for i, secs in enumerate(LENS[1]):
            flac(d, f"{i + 1:02d}.flac", secs + 1 / 75, freq=340 + 10 * i, title=f"Alpha {i}",
                 album=albums[i] if albums else album,
                 albumartist="Band J", artist="Band J", track=str(i + 1), disc="2", date="2001", **extra)
        (d / "Alpha.log").write_text(log_text(1))
        return d

    def plan(self, d, dg):
        http = Http(mb=carriers(), dg=dg)
        return self.engine(http).plan(d)["albums"][0], http


class BAR19_AlbumTitleBarcode(BAR19_Base):
    def test_BAR19_a_valid_barcode_in_the_album_title_is_the_copys_barcode(self):
        d = self.folder(f"Alpha [2CD LTD Edn 2007 Box Set #{BOX_EAN}]")
        a = ma.read_album(d, "Band J", d.name)
        self.assertEqual(set(a["barcodes"]), {BOX_EAN})
        self.assertIn(BOX_EAN, a["folder_barcodes"], "your own words, as the folder name's (BAR-14)")

    def test_BAR19_a_digit_run_failing_its_check_digit_is_no_barcode(self):
        for title in (f"Alpha [Box Set #{BAD_EAN}]", "Alpha [20071210]", "Alpha [CD-5099951722920]",
                      "Alpha [50999517229201]"):
            d = self.folder(title)
            a = ma.read_album(d, "Band J", d.name)
            self.assertEqual(set(a["barcodes"]), set(), title)

    def test_BAR19_the_box_your_album_title_names_by_barcode_is_written_proven(self):
        d = self.folder(f"Alpha [2CD LTD Edn 2007 Box Set #{BOX_EAN}]")
        a, _http = self.plan(d, [dg_box()])
        self.assertEqual((a["identification"]["provider"], str(a["identification"]["release_id"])),
                         ("discogs", "9001"), a.get("notes"))
        ch = a["files"][0]["changes"]
        self.assertNotIn("catalogue", ch.get("tagmender_pressing") or [], ch)
        self.assertEqual((ch.get("tagmender"), ch.get("barcode"), ch.get("totaldiscs")),
                         (["Resolved"], [BOX_EAN], ["2"]), ch)
        self.assertNotIn("discnumber", ch, "disc 2 of the box, as the files are")
        # a second run on the plan's own tags changes nothing
        import executor
        executor.Executor(self.engine(Http(mb=carriers(), dg=[dg_box()])).plan(d)).run()
        again = self.engine(Http(mb=carriers(), dg=[dg_box()])).plan(d)["albums"][0]
        self.assertEqual(str(again["identification"]["release_id"]), "9001", again.get("notes"))
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]))
        self.assertFalse(planmod.held(again))

    def test_BAR19_the_folder_names_barcode_likewise_keeps_the_box_disc(self):
        # (BAR-14's folder-name barcode is your files' code for DSC-12a as well)
        d = self.folder("Alpha", name=f"Alpha [{BOX_EAN}]")
        a, _http = self.plan(d, [dg_box()])
        self.assertEqual(str(a["identification"]["release_id"]), "9001", a.get("notes"))
        self.assertNotIn("catalogue", a["files"][0]["changes"].get("tagmender_pressing") or [])

    def proven_box(self, a, code):
        self.assertEqual(str(a["identification"]["release_id"]), "9001", a.get("notes"))
        ch = a["files"][0]["changes"]
        self.assertNotIn("catalogue", ch.get("tagmender_pressing") or [], ch)
        self.assertEqual(ch.get("tagmender"), ["Resolved"], ch)
        self.assertFalse(planmod.held(a))

    def test_BAR19_a_zero_leading_ean_in_the_album_title_proves_the_box(self):
        # (review 2026-12-08: DSC-12a compared it raw against codes without their leading zeros)
        d = self.folder(f"Alpha [Box Set #{ZERO_EAN}]")
        a, _http = self.plan(d, [dg_box(barcode=ZERO_EAN)])
        self.proven_box(a, ZERO_EAN)
        import executor
        executor.Executor(self.engine(Http(mb=carriers(), dg=[dg_box(barcode=ZERO_EAN)])).plan(d)).run()
        again = self.engine(Http(mb=carriers(), dg=[dg_box(barcode=ZERO_EAN)])).plan(d)["albums"][0]
        self.assertEqual(str(again["identification"]["release_id"]), "9001", again.get("notes"))
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]))

    def test_BAR19_a_upc_in_the_title_finds_the_box_listing_its_ean_and_the_reverse(self):
        for mine, listed in ((ZERO_UPC, ZERO_EAN), (ZERO_EAN, ZERO_UPC)):
            with self.subTest(title=mine, box=listed):
                d = self.folder(f"Alpha [Box Set #{mine}]", name=f"Alpha {mine}")
                a, _http = self.plan(d, [dg_box(barcode=listed)])
                self.proven_box(a, mine)

    def test_BAR19_a_zero_leading_folder_barcode_decides_when_no_title_names_the_box(self):
        # (the album tag neither the box's title nor its disc's: only the barcode keeps the box)
        d = self.folder("Alpha Sessions", name=f"Alpha Sessions [{ZERO_EAN}]")
        a, _http = self.plan(d, [dg_box(barcode=ZERO_EAN)])
        self.proven_box(a, ZERO_EAN)

    def test_BAR19_a_zero_leading_barcode_on_two_boxes_proves_none(self):
        d = self.folder(f"Alpha [Box Set #{ZERO_EAN}]")
        a, _http = self.plan(d, [dg_box(9001, barcode=ZERO_EAN), dg_box(9002, barcode=ZERO_EAN)])
        self.assertEqual(a["files"][0]["changes"].get("tagmender_pressing"), ["catalogue"], a.get("notes"))

    def test_BAR19_a_barcode_of_a_release_whose_discs_do_not_fit_is_not_taken(self):
        d = self.folder(f"Alpha [Box Set #{BOX_EAN}]")
        other = dg_box(disc2=["Paranoid Android", "Lucky", "Airbag"])
        a, _http = self.plan(d, [other])
        self.assertIn(str(a["identification"]["release_id"]), ("mb-a1", "mb-a2"), a.get("notes"))
        self.assertEqual(a["files"][0]["changes"].get("tagmender_pressing"), ["catalogue"])

    def test_BAR19_a_barcode_on_several_pressings_proves_none(self):
        d = self.folder(f"Alpha [Box Set #{BOX_EAN}]")
        a, _http = self.plan(d, [dg_box(9001), dg_box(9002)])
        self.assertEqual(a["files"][0]["changes"].get("tagmender_pressing"), ["catalogue"], a.get("notes"))

    def test_BAR19_a_bad_check_digit_is_not_searched_and_the_carriers_stay(self):
        d = self.folder(f"Alpha [Box Set #{BAD_EAN}]")
        a, http = self.plan(d, [dg_box(barcode=BAD_EAN)])
        self.assertFalse([u for h, u in http.calls if "barcode" in te.up.unquote(u)], "no barcode search")
        self.assertIn(str(a["identification"]["release_id"]), ("mb-a1", "mb-a2"), a.get("notes"))


class BAR19_AnotherTaggersBarcode(BAR19_Base):
    """Review 2026-12-08: a barcode another tagger wrote, copied into the album title by its script
    ("%album% [%barcode%]"), is that tagger's word still (TAG-2, decision 36), never your copy's."""

    def read(self, title, name="Alpha", albums=None, **extra):
        d = self.folder(title, name=name, albums=albums, **extra)
        return ma.read_album(d, "Band J", d.name)

    def test_BAR19_a_taggers_barcode_copied_into_the_title_is_no_proof(self):
        import decide
        a = self.read(f"Alpha [{BOX_EAN}]", discogs_release_id="9001", barcode=BOX_EAN)
        self.assertTrue(a["tags_by_tagger"])
        self.assertNotIn(BOX_EAN, a["folder_barcodes"])
        self.assertTrue(mc.tagger_barcode(a, {BOX_EAN}))
        self.assertEqual(decide.copy_barcode(a), "")

    def test_BAR19_the_folder_name_naming_it_too_is_still_your_barcode(self):
        a = self.read(f"Alpha [{BOX_EAN}]", name=f"Alpha [{BOX_EAN}]", discogs_release_id="9001", barcode=BOX_EAN)
        self.assertIn(BOX_EAN, a["folder_barcodes"])
        self.assertFalse(mc.tagger_barcode(a, {BOX_EAN}))

    def test_BAR19_a_title_barcode_other_than_the_taggers_stays_yours(self):
        a = self.read(f"Alpha [{BOX_EAN}]", discogs_release_id="9001", barcode=ZERO_EAN)
        self.assertIn(BOX_EAN, a["folder_barcodes"], "case 20's shape: the title names another barcode")

    def test_BAR19_your_own_barcode_tag_and_title_agree_without_another_tagger(self):
        import decide
        a = self.read(f"Alpha [{BOX_EAN}]", barcode=BOX_EAN)
        self.assertFalse(a["tags_by_tagger"])
        self.assertIn(BOX_EAN, a["folder_barcodes"])
        self.assertEqual(decide.copy_barcode(a), BOX_EAN)

    def test_BAR19_the_taggers_upc_and_the_titles_ean_are_one_barcode(self):
        a = self.read(f"Alpha [{ZERO_EAN}]", discogs_release_id="9001", barcode=ZERO_UPC)
        self.assertEqual([b for b in a["folder_barcodes"] if mc.barcode_key(b) == mc.barcode_key(ZERO_EAN)], [])

    def test_BAR19_a_barcode_in_only_some_titles_is_not_read(self):
        a = self.read("", albums=[f"Alpha [{BOX_EAN}]", "Alpha", "Alpha"], discogs_release_id="9001")
        self.assertNotIn(BOX_EAN, a["folder_barcodes"])

    def test_BAR19_the_box_another_tagger_named_is_not_proven_by_its_own_barcode(self):
        # (never written Resolved on it: as before BAR-19 - the title's digits read as a catalogue
        # number none of the candidates lists leave this fixture for review, unchanged here)
        d = self.folder(f"Alpha [{BOX_EAN}]", discogs_release_id="9001", barcode=BOX_EAN)
        a, _http = self.plan(d, [dg_box()])
        ch = a["files"][0]["changes"]
        self.assertNotEqual(ch.get("tagmender"), ["Resolved"], a["identification"])
        self.assertNotEqual(a["identification"].get("tier"), "exact", a["identification"])

class BAR19_AsTheMatcherReadIt(BAR19_Base):
    """Review 2026-12-08: DSC-12a reads your barcodes as the matcher read them - the album title as it
    was before TagMender's job (REP-1), the folder's first name - so an album an earlier job tagged is
    repaired as a fresh copy would be; and a guess TagMender wrote is promoted by them (TIR-1 keeps
    only what that job wrote from counting)."""

    def test_BAR19_an_album_tagged_before_as_the_standalone_is_repaired_to_the_box(self):
        import executor
        d = self.folder(f"Alpha [Box Set #{BOX_EAN}]")
        first = self.engine(Http(mb=carriers(), dg=[])).plan(d)       # (the box not found then)
        self.assertIn(str(first["albums"][0]["identification"]["release_id"]), ("mb-a1", "mb-a2"))
        executor.Executor(first).run()
        from tagio import read
        self.assertNotIn(BOX_EAN, read(str(next(d.glob("*.flac")))).get("album", [""])[0], "the job rewrote it")
        a, _http = self.plan(d, [dg_box()])
        self.assertEqual(str(a["identification"]["release_id"]), "9001", a.get("notes"))
        self.assertEqual(a["files"][0]["changes"].get("tagmender"), ["Resolved"], a["files"][0]["changes"])

    def guessed(self, name):
        """Files a TagMender job left as its guess of the box (DSC-12a's step 2, ticked)."""
        import tagio
        d = self.folder("Alpha Sessions", name=name)
        for f in sorted(d.glob("*.flac")):
            tags = tagio.read(str(f))
            tags.update(album=["Heart Box"], discogs_release_id=["9001"], tagmender=["Partial"],
                        tagmender_reason=["ambiguous_release: pressing guessed: discogs:9001 (country order)"])
            tagio.write(str(f), tags)
        return d

    def test_BAR19_your_folder_barcode_promotes_tagmenders_guess_of_the_box(self):
        d = self.guessed(f"Alpha Sessions [{BOX_EAN}]")
        a, _http = self.plan(d, [dg_box()])
        self.assertEqual(str(a["identification"]["release_id"]), "9001", a.get("notes"))
        self.assertEqual(a["files"][0]["changes"].get("tagmender"), ["Resolved"], a["files"][0]["changes"])
        import executor
        executor.Executor(self.engine(Http(mb=carriers(), dg=[dg_box()])).plan(d)).run()
        again, _http = self.plan(d, [dg_box()])
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]), again.get("notes"))

    def test_BAR19_a_guess_without_your_barcode_stays_a_guess(self):
        d = self.guessed("Alpha Sessions")
        a, _http = self.plan(d, [dg_box()])
        self.assertNotEqual(a["files"][0]["changes"].get("tagmender"), ["Resolved"], a.get("notes"))

    def test_BAR19_your_folder_barcode_on_two_boxes_promotes_no_guess(self):
        d = self.guessed(f"Alpha Sessions [{BOX_EAN}]")
        a, _http = self.plan(d, [dg_box(9001), dg_box(9002)])
        self.assertNotEqual(a["files"][0]["changes"].get("tagmender"), ["Resolved"], a.get("notes"))


def dg_alpha(rid):
    """A Discogs standalone "Alpha", its lengths listed (the album's own CD)."""
    return {"id": rid, "title": "Alpha", "year": 2001, "released": "2001", "uri": f"https://www.discogs.com/release/{rid}",
            "artists": [{"name": "Band J", "id": 77}], "labels": [{"name": "L", "catno": f"DG-{rid}"}],
            "identifiers": [{"type": "Barcode", "value": "0123456789012"}], "country": "UK",
            "genres": ["Rock"], "styles": ["Rock"], "formats": [{"name": "CD", "qty": "1", "descriptions": ["Album"]}],
            "tracklist": [{"type_": "track", "position": str(i + 1), "title": f"Alpha {i}", "duration": f"0:{s:02d}"}
                          for i, s in enumerate(LENS[1])]}


def dg_box_timed(rid=9001):
    """The box as Discogs lists it: a heading row per disc, every length listed; disc 2 is "Alpha"."""
    box = dg_box(rid)
    for t in box["tracklist"]:
        if t["type_"] == "track":
            d, n = map(int, t["position"].split("-"))
            t["duration"] = f"0:{(LENS[1][n - 1] if d == 2 else 40 + n):02d}"
    return box


class BAR19_LiveShape(BAR19_Base):
    """Case 20 as it is live (2026-12-08): the disc ID on several standalone CDs on MusicBrainz, each
    linking its Discogs entry (so the Discogs standalones carry the disc ID too), and the box on both
    databases with your title's barcode. A disc ID several pressings carry proves none (REL-2): the
    box, the one release your barcode is on, is your pressing."""

    def http(self):
        mb = []
        for rid, dg in (("mb-a1", 801), ("mb-a2", 802)):
            r = carriers()[0 if rid == "mb-a1" else 1]
            r["relations"] = [{"type": "discogs", "url": {"resource": f"https://www.discogs.com/release/{dg}"}}]
            r["date"] = "2001"          # (the album's own year, as your files': they score ahead of the 2007 box)
            mb.append(r)
        hbox = release("mb-hbox", "Heart Box", [3, 1], barcode=BOX_EAN)
        hbox["date"], hbox["country"] = "2007-12-10", "XE"
        hbox["relations"] = [{"type": "discogs", "url": {"resource": "https://www.discogs.com/release/9001"}}]
        mb.append(hbox)
        return Http(mb=mb, dg=[dg_alpha(801), dg_alpha(802), dg_box_timed()])

    def test_BAR19_your_barcode_on_the_box_alone_beats_a_disc_id_on_several_pressings(self):
        d = self.folder(f"I Might Be Alpha [7CD LTD Edn 2007 Box Set #{BOX_EAN}]".replace("I Might Be ", ""))
        a = self.engine(self.http()).plan(d)["albums"][0]
        self.assertIn(str(a["identification"]["release_id"]), ("9001", "mb-hbox"), a["identification"])
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("tagmender"), ["Resolved"], a["identification"])
        self.assertNotIn("catalogue", ch.get("tagmender_pressing") or [], ch)

    def test_REL2_a_rule_ignoring_the_promoted_box_still_ignores_the_album(self):
        # (review of 2fc37ac: the release rules are asked of the pressing REL-2 switches to)
        import exclusions as ex
        ex._write(ex.rules_file(), {"rules": [{"id": "hb", "name": "no boxes", "action": "ignore", "target": "album",
                                               "when": {"all": [{"field": "genre", "op": "contains",
                                                                 "value": "Boxcore"}]}}]})
        d = self.folder(f"Alpha [7CD LTD Edn 2007 Box Set #{BOX_EAN}]")
        http = self.http()
        http.dg[9001]["genres"] = ["Boxcore"]          # (the rules see album, artist, genres: the box alone)
        a = self.engine(http).plan(d)["albums"][0]
        ident = a["identification"]
        self.assertNotEqual(ident.get("status"), "identified", ident)
        self.assertIn("Ignored by rule 'no boxes'", " ".join(ident.get("why") or []), ident)
        self.assertFalse([fe for fe in a["files"] if fe.get("changes")], "nothing written")


def scored(i, src="mb", clue=None, code="", box=None, carriers=3, links=(), **kw):
    """A scored entry; CARRIERS: how many MusicBrainz releases carry your exact disc ID (distinct
    pressings, album["exact_toc_releases"]); LINKS: the Discogs entries a MusicBrainz release links."""
    return dict({"cand": {"source": src, "id": i, "box_disc": box, "discogs_ids": list(links)},
                 "clues": {clue: "x"} if clue else {}, "code": code, "tracks_ok": True, "conflict": False,
                 "confidence": 100.0, "toc_carriers": carriers}, **kw)


NONE_ON_6 = [{"position": p, "discs": [] if p == 6 else [{"id": f"other-{p}"}]} for p in range(1, 8)]
NONE = [{"position": 1, "discs": []}]
OTHER = [{"position": 1, "discs": [{"id": "other-disc"}]}]


def mark(mb, dg=(), media=None, at_most=3):
    """mc.mark_sole_codes with MEDIA {MusicBrainz id: its media with their disc IDs} as the look-up's
    answers (an id not there: the look-up failed)."""
    asked = []

    def media_of(rid):
        asked.append(rid)
        return (media or {}).get(rid)
    mc.mark_sole_codes(list(mb), list(dg), media_of, at_most=at_most)
    return asked


class REL2_BarcodeOnOneOverSharedDiscId(unittest.TestCase):
    """Case 20 live (2026-12-08): your copy's disc ID on three standalone MusicBrainz releases (two
    Discogs entries through them), your title's barcode on the box alone - the box was proven by
    nothing, the disc ID's carriers counted as its rivals. REL-2: a code several pressings carry
    proves none of them, so it is no rival to a code on one release whose disc ID is unknown."""

    def test_REL2_a_barcode_on_one_release_is_proof_over_a_disc_id_on_several(self):
        box = scored("box", code="barcode", box=6)
        pool = [scored(f"cd{i}", clue="disc TOC") for i in range(3)] + [scored("other")] + [box]
        self.assertEqual(mc.copy_proves(box), 2)
        self.assertEqual(mc.pressing_proven(box, pool), 0, "not looked up: no proof")
        mark(pool, media={"box": NONE_ON_6})                 # (its disc 6 lists no disc ID)
        self.assertEqual(mc.pressing_proven(box, pool), 2)
        self.assertEqual(mc.pressing_proven(pool[0], pool), 0, "the disc ID on three proves none")

    def test_REL2_a_disc_id_on_one_other_release_still_contradicts_it(self):
        box = scored("box", code="barcode", box=6, carriers=1)
        pool = [scored("cd0", clue="disc TOC", carriers=1), box]
        mark(pool, media={"box": NONE_ON_6})
        self.assertEqual(mc.pressing_proven(box, pool), 0)

    def test_REL2_a_barcode_on_two_releases_proves_neither(self):
        a, b = scored("box", code="barcode"), scored("box2", code="barcode")
        pool = [scored("cd0", clue="disc TOC"), scored("cd1", clue="disc TOC"), a, b]
        mark(pool, media={"box": NONE, "box2": NONE})
        self.assertEqual(mc.pressing_proven(a, pool), 0)


class REL2_ReviewOfTheSoleCodeRule(unittest.TestCase):
    """Reviews 2026-12-08: your barcode (or catalogue number) on that pressing alone among distinct
    pressings of both databases, no rival carrying it, your disc ID unknown on it (MusicBrainz lists no
    disc ID on that medium of its MusicBrainz release - looked up -, or a Discogs entry no scored
    MusicBrainz release links), and the disc ID on several distinct pressings."""

    def test_REL2_a_barcode_the_disc_id_carriers_carry_too_proves_none(self):
        x = scored("X", code="barcode")
        a, b = scored("A", code="barcode", clue="disc TOC"), scored("B", code="barcode", clue="disc TOC")
        mark([x, a, b], media={"X": NONE})
        self.assertEqual(mc.pressing_proven(x, [x, a, b]), 0)
        z = scored("Z", code="catalogue number")
        y1, y2 = scored("Y1", code="barcode"), scored("Y2", code="barcode")
        mark([z, y1, y2], media={"Z": NONE})
        self.assertEqual(mc.pressing_proven(z, [z, y1, y2]), 0, "a number on three releases proves none")

    def test_REL2_several_is_distinct_pressings_not_scored_entries(self):
        # (one MusicBrainz release with your disc ID, linking two Discogs entries: one pressing)
        dx = scored("DX", src="discogs", code="barcode", carriers=1)
        d1 = scored("D1", src="discogs", clue="disc TOC", carriers=1)
        d2 = scored("D2", src="discogs", clue="disc TOC", carriers=1)
        mark([], [dx, d1, d2])
        self.assertEqual(mc.pressing_proven(dx, [dx, d1, d2]), 0)
        x = scored("X", code="barcode", carriers=1)
        a = scored("A", clue="disc TOC", carriers=1)
        mark([x, a, dict(a)], media={"X": NONE})
        self.assertEqual(mc.pressing_proven(x, [x, a, dict(a)]), 0, "a duplicate entry is one pressing")

    def test_REL2_a_musicbrainz_release_listing_other_disc_ids_is_contradicted(self):
        for media, want in ((OTHER, 0), (None, 0), (NONE, 2)):
            x = scored("X", code="barcode")
            pool = [x, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")]
            mark(pool, media={"X": media} if media is not None else {})
            self.assertEqual(mc.pressing_proven(x, pool), want, media)
        dx = scored("DX", src="discogs", code="barcode")      # (no MusicBrainz release links it: unknown)
        dg = [dx, scored("D1", src="discogs", clue="disc TOC"), scored("D2", src="discogs", clue="disc TOC")]
        mark([], dg)
        self.assertEqual(mc.pressing_proven(dx, dg), 2)

    def test_REL2_a_discogs_entry_is_judged_by_its_musicbrainz_release(self):
        # (review of 24d7226: Z lists other disc IDs; its Discogs entry D was proven as "unknown")
        for media, want in ((OTHER, 0), (NONE, 2)):
            z = scored("Z", code="barcode", links=["D"])
            mb = [scored("A", clue="disc TOC", links=["a"]), scored("B", clue="disc TOC", links=["b"]), z]
            d = scored("D", src="discogs", code="barcode")
            dg = [scored("a", src="discogs", clue="disc TOC"), scored("b", src="discogs", clue="disc TOC"), d]
            mark(mb, dg, media={"Z": media})
            self.assertEqual(mc.pressing_proven(d, dg), want, media)
            self.assertEqual(mc.pressing_proven(z, mb, (d, dg)), want, media)

    def test_REL2_a_barcode_the_other_database_lists_on_another_pressing_proves_none(self):
        # (review of 24d7226: your barcode on MusicBrainz's box Z and standalone S; Discogs lists it
        # on the box's entry D only)
        z = scored("Z", code="barcode", links=["D"])
        s = scored("S", code="barcode", clue="disc TOC", links=["s"])
        mb = [z, s, scored("A", clue="disc TOC")]
        d = scored("D", src="discogs", code="barcode")
        dg = [d, scored("s", src="discogs", clue="disc TOC"), scored("a", src="discogs", clue="disc TOC")]
        mark(mb, dg, media={"Z": NONE})
        self.assertEqual(mc.pressing_proven(d, dg), 0)
        self.assertEqual(mc.pressing_proven(z, mb, (d, dg)), 0)

    def test_REL2_the_look_ups_are_bounded(self):
        mb = [scored(f"X{i}", code="barcode") for i in range(5)] + [scored("A", clue="disc TOC")]
        asked = mark(mb, media={f"X{i}": NONE for i in range(5)}, at_most=2)
        self.assertLessEqual(len(set(asked)), 2)


class REL2_SoleCodeLookUp(unittest.TestCase):
    """match_albums.mb_audio_media: the inc=discids look-up of the barcode's MusicBrainz release
    (its audio media), None when it fails."""

    def test_REL2_the_look_up_reads_the_boxs_medium_and_a_failure_proves_nothing(self):
        import match_albums as ma

        class H:
            def __init__(self, answer):
                self.answer, self.urls = answer, []

            def get_json(self, url, host):
                self.urls.append(url)
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer
        box = {"media": [{"position": p, "format": "CD", "discs": [] if p == 6 else [{"id": "q"}]} for p in range(1, 8)]
               + [{"position": 8, "format": "DVD-Video", "discs": []}]}
        h = H(box)
        self.assertEqual([m["position"] for m in ma.mb_audio_media(h, "5fdd4427")], list(range(1, 8)))
        self.assertIn("5fdd4427?inc=discids", h.urls[0])
        self.assertIsNone(ma.mb_audio_media(H(ma.ProviderUnavailable("mb", "outage", "HTTP 503")), "5fdd4427"))
        self.assertIsNone(ma.mb_audio_media(H(None), "5fdd4427"))


class REL2_ClassifyPromotion(unittest.TestCase):
    """Review 2026-12-08: the promotion keeps _weigh's neutralised disc IDs and leaves no stale guess."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import test_match as tm
        self.tm = tm

    def test_REL2_a_borrowed_discogs_disc_id_still_picks_nothing(self):
        tm = self.tm
        a = tm.album(toc_discogs={"br"}, exact_toc_releases={"mbbr"})
        for order in (("br", "nb"), ("nb", "br")):
            cs = {"br": tm.cand(id="br", source="discogs", country="Brazil", label="Shinigami"),
                  "nb": tm.cand(id="nb", source="discogs", country="Germany", label="Nuclear Blast")}
            r = mc.classify([mc.score_candidate(a, cs[k], tm.CFG_PREF) for k in order], tm.CFG_PREF)
            self.assertNotEqual(r["best"]["cand"]["id"], "br", r["why"])

    def test_REL2_a_disc_id_a_discid_less_pressing_ties_with_picks_nothing(self):
        tm = self.tm
        a = tm.album(toc_releases={"br"}, exact_toc_releases={"br"}, discid_less={"nb"})
        r = mc.classify([mc.score_candidate(a, tm.cand(id="br", country="BR"), tm.CFG_PREF),
                         mc.score_candidate(a, tm.cand(id="nb", country="DE"), tm.CFG_PREF)], tm.CFG_PREF)
        self.assertEqual(r["best"]["cand"]["id"], "nb", r["why"])

    def test_REL2_a_promoted_pressing_carries_no_country_order_guess(self):
        tm = self.tm
        cfg = dict(tm.CFG_PREF, preferred_countries=["DE", "BR"])
        a = tm.album(toc_releases={"br"}, exact_toc_releases={"br"})
        br = mc.score_candidate(a, tm.cand(id="br", country="BR"), cfg)
        br["clues_against"] = ["scans say made in Germany"]
        nb = mc.score_candidate(a, tm.cand(id="nb", country="DE"), cfg)
        r = mc.classify([nb, br], cfg)
        best = r["best"]
        self.assertFalse(best["cand"]["id"] == "br" and best.get("guessed_pick"), (best["cand"]["id"], best["notes"]))
        # your barcode on one Discogs entry, your disc ID on two others: promoted, and never a guess
        b = tm.album(barcodes={BOX_EAN}, folder_barcodes=[BOX_EAN], toc_discogs={"d1", "d2"},
                     exact_toc_releases={"m1", "m2"})
        d1 = mc.score_candidate(b, tm.cand(id="d1", source="discogs", country="DE"), cfg)
        d2 = mc.score_candidate(b, tm.cand(id="d2", source="discogs", country="BR"), cfg)
        bx = mc.score_candidate(b, tm.cand(id="bx", source="discogs", country="UK", year=2014,
                                           barcodes={BOX_EAN}), cfg)
        bx["sole_code"] = True                     # (as the final step marks it: sole_code_marks)
        r = mc.classify([d1, d2, bx], cfg)
        self.assertEqual(r["best"]["cand"]["id"], "bx", r["best"]["notes"])
        self.assertFalse(r["best"].get("guessed_pick"), r["best"]["notes"])
        self.assertFalse([n for n in r["best"]["notes"] if "country order" in str(n)], r["best"]["notes"])


class TAG6_DiscogsReleaseJudgedByItsMusicBrainzRelease(unittest.TestCase):
    """Review of 24d7226 (decide.files_release_over_shared_code's unknown_here): your files' Discogs
    release is kept over a disc ID several pressings carry only where your disc ID is unknown on it -
    the MusicBrainz release linking it listing no disc ID there (looked up), or none scored."""

    def run_with_twin(self, **twin_kw):
        import test_v0973_files_release_over_shared_code as t6
        a, b = t6.carrier("mb-a"), t6.carrier("mb-b")
        twin = t6.carrier("mb-twin")
        twin["cand"] = dict(twin["cand"], discogs_ids=["2412294"])
        twin.update(clues={}, **twin_kw)
        mbr, dgr = t6.res(a, b, twin), t6.res(t6.files_box(), status="review", source="discogs")
        return t6.run(dict(t6.res(a, b)), mbr, dgr)

    def test_TAG6_a_discogs_release_whose_musicbrainz_release_lists_other_disc_ids_is_not_kept(self):
        out = self.run_with_twin()
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])

    def test_TAG6_one_whose_musicbrainz_release_lists_none_is_kept(self):
        out = self.run_with_twin(discid_less=True)
        self.assertEqual(str(out["best"]["id"]), "2412294", out["why"])

    def test_TAG6_the_musicbrainz_release_of_your_files_discogs_release_is_looked_up(self):
        import match_albums as ma
        import test_v0973_files_release_over_shared_code as t6

        class H:
            def __init__(self):
                self.urls = []

            def get_json(self, url, host):
                self.urls.append(url)
                return {"media": [{"position": 1, "format": "CD", "discs": []}]}
        twin = t6.carrier("mb-twin")
        twin["cand"] = dict(twin["cand"], discogs_ids=["2412294"])
        twin.update(clues={})
        alb = t6.album(exact_toc_releases={"mb-a", "mb-b"})
        h = H()
        ma.tagged_discid_less(h, alb, t6.res(t6.carrier("mb-a"), twin))
        self.assertTrue(twin.get("discid_less"), h.urls)
        self.assertIn("mb-twin?inc=discids", " ".join(h.urls))


class REL2_FinalStepKeepsTheCountryPick(unittest.TestCase):
    """Review of 2fc37ac: a pressing marked but not promoted (outside the tie) changes nothing - the
    country step's pick and status stand."""

    def test_REL2_a_mark_outside_the_tie_leaves_the_final_as_it_is(self):
        from unittest import mock
        import match_albums as ma
        import test_match as tm
        full = dict(tm.CFG_PREF, preferred_countries=["DE", "BR"])
        cfg = dict(full, preferred_countries=[], evidence_pass=True)
        a = tm.album(barcodes={BOX_EAN}, folder_barcodes=[BOX_EAN], toc_discogs={"d1", "d2"},
                     exact_toc_releases={"m1", "m2"})
        cands = [tm.cand(id="d1", source="discogs", country="DE", year=2003),
                 tm.cand(id="d2", source="discogs", country="BR", year=2001),
                 tm.cand(id="bx", source="discogs", country="UK", year=2007, barcodes={BOX_EAN},
                         tracks=[{"disc": 1, "title": f"T{i}", "secs": s} for i, s in enumerate((230, 335, 440))])]
        scored = [mc.score_candidate(a, c, cfg) for c in cands]
        dg = dict(mc.classify(scored, full), scored=scored, source="discogs")
        final = ma._combine(None, dg, full["preferred_countries"], mc.release_preferences(full), album=a)
        before = (final["status"], final["best"]["cand"]["id"])

        def marks(http, album, mb_res, dg_res, at_most=3):
            for s in (dg_res or {}).get("scored") or ():
                if s["cand"]["id"] == "bx":
                    s["sole_code"] = True
            return {"discogs:bx"}
        with mock.patch.object(ma, "sole_code_marks", marks):
            _mb, _dg, after = ma.sole_code_final(None, a, cfg, None, dg, final, full_cfg=full)
        self.assertEqual((after["status"], after["best"]["cand"]["id"]), before)
        self.assertIs(after, final)


class REL2_FourthReview(unittest.TestCase):
    """Review of b80cf1c + 6e900a8: strict one-to-one twins; the medium your files are, numbered as
    MusicBrainz positions; marks decided once, from the final candidates, never kept on the album."""

    def test_REL2_two_musicbrainz_releases_linking_one_discogs_entry_are_rivals(self):
        r1 = scored("R1", code="barcode", links=["D"])
        r2 = scored("R2", code="barcode", links=["D"])
        mb = [r1, r2, scored("A", clue="disc TOC", links=["DA"]), scored("B", clue="disc TOC", links=["DB"])]
        d = scored("D", src="discogs", code="barcode")
        dg = [d, scored("DA", src="discogs", clue="disc TOC"), scored("DB", src="discogs", clue="disc TOC")]
        mark(mb, dg, media={"R1": NONE, "R2": NONE})
        self.assertFalse(d.get("sole_code"))
        self.assertEqual(mc.pressing_proven(r1, mb, (d, dg)), 0)

    def test_REL2_one_musicbrainz_release_linking_two_discogs_entries_carrying_it_proves_none(self):
        x = scored("X", code="barcode", links=["D1", "D2"])
        mb = [x, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")]
        d1, d2 = scored("D1", src="discogs", code="barcode"), scored("D2", src="discogs", code="barcode")
        mark(mb, [d1, d2], media={"X": NONE})
        self.assertFalse(x.get("sole_code") or d1.get("sole_code") or d2.get("sole_code"))

    def test_REL2_the_medium_is_your_audio_disc_as_musicbrainz_numbers_it(self):
        # (a DVD at position 1: your 6th audio CD is position 7)
        def media(none_at):
            return [{"position": p, "format": "CD", "discs": [] if p == none_at else [{"id": f"d{p}"}]}
                    for p in range(2, 9)]
        for none_at, want in ((6, False), (7, True)):
            box = scored("box", code="barcode", box=6)
            mark([box, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")], media={"box": media(none_at)})
            self.assertEqual(bool(box.get("sole_code")), want, none_at)
        # (hybrid SACD layers listed as media of their own: disc 2 is positions 3 and 4)
        lp = {1: 1, 2: 1, 3: 2, 4: 2}
        for listed, want in (({3: [], 4: []}, True), ({3: [], 4: [{"id": "x"}]}, False)):
            box = scored("box", code="barcode", box=2)
            box["cand"]["layer_positions"] = lp
            m = [{"position": 1, "discs": [{"id": "a"}]}, {"position": 2, "discs": []}] + \
                [{"position": p, "discs": v} for p, v in listed.items()]
            mark([box, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")], media={"box": m})
            self.assertEqual(bool(box.get("sole_code")), want, listed)

    def test_REL2_a_discogs_box_disc_without_the_musicbrainz_releases_own_view_proves_nothing(self):
        z = scored("Z", code="barcode", links=["D"])                     # (no box view on MusicBrainz)
        d = scored("D", src="discogs", code="barcode", box=6)
        mark([z, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")], [d],
             media={"Z": [{"position": p, "discs": [] if p == 6 else [{"id": "q"}]} for p in range(1, 8)]})
        self.assertFalse(d.get("sole_code"))

    def test_REL2_marks_live_on_the_final_candidates_only(self):
        import test_match as tm
        a = tm.album(barcodes={BOX_EAN}, folder_barcodes=[BOX_EAN], exact_toc_releases={"m1", "m2"})
        self.assertNotIn("sole_code", mc.score_candidate(a, tm.cand(id="bx", barcodes={BOX_EAN}), tm.CFG))
        # (a rival found after the marks were made: the final marking sees it, the old mark is gone)
        x = scored("X", code="barcode")
        mb = [x, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")]
        mark(mb, [], media={"X": NONE})
        self.assertTrue(x.get("sole_code"))
        y = scored("Y", src="discogs", code="barcode")
        mark(mb, [y], media={"X": NONE})
        self.assertFalse(x.get("sole_code"))
        self.assertEqual(mc.pressing_proven(x, mb, (None, [y])), 0)

    def test_REL2_the_final_step_marks_from_the_final_pools(self):
        import match_albums as ma

        class H:
            def get_json(self, url, host):
                return {"media": [{"position": 1, "format": "CD", "discs": []}]}
        x = scored("X", code="barcode")
        mb = {"scored": [x, scored("A", clue="disc TOC"), scored("B", clue="disc TOC")], "source": "mb"}
        y = scored("Y", src="discogs", code="barcode")
        alb = {"exact_toc_releases": {"A", "B"}}
        self.assertEqual(ma.sole_code_marks(H(), alb, mb, {"scored": [y]}), set())
        self.assertEqual(ma.sole_code_marks(H(), alb, mb, {"scored": []}), {"mb:X"})
        self.assertNotIn("sole_code", alb)


if __name__ == "__main__":
    import unittest
    unittest.main()
