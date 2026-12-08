"""TAG-6 and BOX-5 (2026-12-08, open to the owner; ARCHITECTURE_V2 1b item 4a), from the owner's real
test (Radiohead - I Might Be Wrong, disc 6 of the 2007 box set Discogs 2412294, its disc ID on five
standalone pressings): a disc ID several pressings carry proves none of them (REL-2's catalogue tier),
so the release your files already name - its disc your files, title for title, nothing of your copy
against it - is kept rather than replaced by one of those carriers. BOX-5: that release is seen as the
disc your files' disc number names when it lists no lengths for it.

Synthetic results through match_core.score_candidate and decide.decide (pure: nothing outside reached)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import decide  # noqa: E402
import match_core as mc  # noqa: E402

CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])
TITLES = ["The National Anthem", "I Might Be Wrong", "Morning Bell"]
LENS = [297.5, 292.1, 254.3]


def album(**kw):
    a = {"artist": "Radiohead", "title": "I Might Be Wrong", "year": 2001, "discs": 1,
         "tracks": [{"disc": 1, "disc_tag": 6, "num": i + 1, "title": t, "secs": s,
                     "path": f"/nowhere/{i}.flac"} for i, (t, s) in enumerate(zip(TITLES, LENS))],
         "barcodes": set(), "catnos": set(), "tag_release_mb": set(), "tag_release_discogs": {"2412294"}}
    a.update(kw)
    return a


def box(**kw):
    """A 7-disc box listing no lengths; disc 6 holds the files' three tracks."""
    tracks = []
    for d in range(1, 8):
        names = TITLES if d == 6 else [f"Song {d}-{k}" for k in range(4)]
        tracks += [{"disc": d, "title": t, "secs": 0} for t in names]
    c = {"source": "discogs", "id": "2412294", "url": "u", "artist": "Radiohead", "title": "Album Box Set",
         "year": 2007, "country": "UK", "label": "Parlophone", "catnos": {"5099951722968"}, "barcodes": set(),
         "disc_count": 7, "formats": set(), "tracks": tracks,
         "disc_titles": {6: "I Might Be Wrong - Live Recordings"}}
    c.update(kw)
    return c


class BOX5_FilesReleaseIdNamesTheDisc(unittest.TestCase):
    def test_BOX5_the_box_your_files_name_is_seen_as_the_disc_their_disc_number_names(self):
        s = mc.score_candidate(album(), box(), CFG)
        self.assertEqual(s["cand"].get("box_disc"), 6)
        self.assertEqual([t["title"] for t in s["cand"]["tracks"]], TITLES)
        self.assertTrue(s["tracks_ok"])

    def test_BOX5_not_named_by_your_files_it_stays_the_whole_box(self):
        s = mc.score_candidate(album(tag_release_discogs=set()), box(), CFG)
        self.assertFalse(s["cand"].get("box_disc"))
        self.assertFalse(s["tracks_ok"])

    def test_BOX5_titles_or_a_listed_length_against_the_disc_give_no_view(self):
        other = album()
        other["tracks"][1] = dict(other["tracks"][1], title="Paranoid Android")
        self.assertFalse(mc.score_candidate(other, box(), CFG)["cand"].get("box_disc"))
        c = box()
        c["tracks"] = [dict(t, secs=400.0) if t["disc"] == 6 and t["title"] == TITLES[0] else t for t in c["tracks"]]
        self.assertFalse(mc.score_candidate(album(), c, CFG)["cand"].get("box_disc"))

    def test_BOX5_another_disc_number_gives_no_view(self):
        a = album()
        a["tracks"] = [dict(t, disc_tag=5) for t in a["tracks"]]
        self.assertFalse(mc.score_candidate(a, box(), CFG)["cand"].get("box_disc"))


def carrier(i, source="mb", **kw):
    c = {"source": source, "id": i, "url": f"https://example.invalid/{i}", "artist": "Radiohead",
         "title": "I Might Be Wrong - Live Recordings", "year": 2001, "country": "UK", "label": "Parlophone",
         "formats": {"cd"}, "catnos": [f"CAT-{i}"], "barcodes": [],
         "tracks": [{"title": t, "disc": 1, "secs": s} for t, s in zip(TITLES, LENS)]}
    c.update(kw)
    return {"cand": c, "code": "", "clues": {"disc TOC": mc.EXACT_TOC_CLUE}, "conflict": False, "tracks_ok": True,
            "confidence": 100.0, "artist_sim": 1.0, "title_sim": 1.0, "titles_agree": 3, "dur_frac": 1.0,
            "notes": []}


def files_box(**kw):
    s = mc.score_candidate(album(), box(), CFG)
    s.update(kw)
    return s


def res(*scored, status="auto", source="mb"):
    return {"status": status, "best": scored[0] if scored else None, "scored": list(scored), "why": [],
            "margin": 10.0, "source": source}


def run(final, mb_res, dg_res, alb=None):
    return decide.decide(album() if alb is None else alb, mb_res, dg_res, dict(CFG), "",
                         facts={"final": final, "out": {"path": "/nowhere"}, "tie": "cd", "tie_mb": "cd"})


class TAG6_FilesReleaseOverSharedCode(unittest.TestCase):
    def test_TAG6_a_disc_id_on_several_pressings_keeps_the_release_your_files_name(self):
        a, b = carrier("mb-a"), carrier("mb-b")
        mbr, dgr = res(a, b), res(files_box(), status="review", source="discogs")
        out = run(dict(mbr), mbr, dgr)
        self.assertEqual(out["status"], "auto", out["why"])
        self.assertEqual((out["best"]["source"], str(out["best"]["id"])), ("discogs", "2412294"), out["why"])
        cat = out["best"].get("pressing_catalogue") or {}
        self.assertTrue(cat.get("kept"), "written at the catalogue tier, never proven")
        self.assertEqual(sorted(str(o["id"]) for o in cat.get("others") or ()), ["mb-a", "mb-b"])
        self.assertNotIn("proof", [k for k, v in out.items() if k == "proof" and v])

    def test_TAG6_a_disc_id_on_one_pressing_alone_proves_it_over_your_files_release(self):
        a = carrier("mb-a")
        mbr, dgr = res(a), res(files_box(), status="review", source="discogs")
        out = run(dict(mbr), mbr, dgr)
        self.assertEqual(str(out["best"]["id"]), "mb-a", out["why"])
        self.assertEqual(out.get("proof"), 3)

    def test_TAG6_your_files_release_your_copy_is_against_is_not_kept(self):
        a, b = carrier("mb-a"), carrier("mb-b")
        kept = files_box(clues_against=["your folder has a CD rip log, so not this digital release"])
        mbr, dgr = res(a, b), res(kept, status="review", source="discogs")
        out = run(dict(mbr), mbr, dgr)
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])

    def test_TAG6_a_release_your_files_do_not_name_is_not_kept(self):
        a, b = carrier("mb-a"), carrier("mb-b")
        other = files_box(tagged=False)
        mbr, dgr = res(a, b), res(other, status="review", source="discogs")
        out = run(dict(mbr), mbr, dgr)
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])

    def test_TAG6_an_unofficial_release_your_files_name_is_not_kept(self):
        a, b = carrier("mb-a"), carrier("mb-b")
        boot = files_box()
        boot["cand"] = dict(boot["cand"], unofficial=True)
        mbr, dgr = res(a, b), res(boot, status="review", source="discogs")
        out = run(dict(mbr), mbr, dgr)
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])


def mb_files_release(**kw):
    """The files' own MusicBrainz release D: the same album, no disc ID clue of yours."""
    s = carrier("mb-d", country="US")
    s.update(clues={}, tagged=True, tagger_tagged=True, **kw)
    return s


class TAG6_UnknownNotDifferent(unittest.TestCase):
    """Review 2026-12-08: the code must be unknown on the files' release, never another."""

    def test_TAG6_a_musicbrainz_release_listing_another_disc_id_is_not_kept(self):
        a, b, d = carrier("mb-a"), carrier("mb-b"), mb_files_release()
        mbr = res(a, b, d)
        out = run(dict(mbr), mbr, None)
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])

    def test_TAG6_a_musicbrainz_release_listing_no_disc_id_is_kept(self):
        a, b, d = carrier("mb-a"), carrier("mb-b"), mb_files_release(discid_less=True)
        mbr = res(a, b, d)
        out = run(dict(mbr), mbr, None)
        self.assertEqual(str(out["best"]["id"]), "mb-d", out["why"])
        self.assertTrue((out["best"].get("pressing_catalogue") or {}).get("kept"))

    def test_TAG6_a_files_release_with_another_catalogue_number_is_not_kept(self):
        a, b = carrier("mb-a"), carrier("mb-b")
        for s in (a, b):
            s.update(clues={"catalogue number": "on the folder name"}, code="catalogue number (folder name)")
        d = mb_files_release(folder_catno_absent=True, own_catno_absent=True)
        mbr = res(a, b, d)
        out = run(dict(mbr), mbr, None)
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])
        d2 = mb_files_release()
        mbr = res(a, b, d2)
        out = run(dict(mbr), mbr, None)
        self.assertEqual(str(out["best"]["id"]), "mb-d", "its number unknown, not another: kept")

    def test_TAG6_the_picks_own_twin_is_not_kept_in_its_place(self):
        a, b = carrier("mb-a", discogs_id="777"), carrier("mb-b")
        twin = files_box()
        twin["cand"] = dict(twin["cand"], id="777")
        mbr, dgr = res(a, b), res(twin, status="review", source="discogs")
        out = run(dict(mbr, dg_twin="777"), mbr, dgr)
        self.assertIn(str(out["best"]["id"]), ("mb-a", "mb-b"), out["why"])


class BOX5_UntitledDisc(unittest.TestCase):
    def test_BOX5_a_disc_without_a_title_is_named_as_the_box_and_kept_by_its_track_titles(self):
        c = box(disc_titles={})
        s = mc.score_candidate(album(), c, CFG)
        self.assertEqual((s["cand"].get("box_disc"), s["cand"]["title"], s["cand"].get("box_untitled")),
                         (6, "Album Box Set", True), "never your album's title by default")
        a, b = carrier("mb-a"), carrier("mb-b")
        mbr, dgr = res(a, b), res(s, status="review", source="discogs")
        out = run(dict(mbr), mbr, dgr)
        self.assertEqual(str(out["best"]["id"]), "2412294", out["why"])
        self.assertTrue(any("BOX-5" in str(n) for n in out["best"].get("notes") or ()), out["best"].get("notes"))


class _DiscIdsHttp:
    def __init__(self, answer):
        self.answer = answer

    def get_json(self, url, host):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class TAG6_DiscIdLookup(unittest.TestCase):
    def mark(self, answer):
        import match_albums as ma
        d = mb_files_release()
        alb = album(exact_toc_releases={"mb-a", "mb-b"})
        ma.tagged_discid_less(_DiscIdsHttp(answer), alb, res(carrier("mb-a"), d))
        return bool(d.get("discid_less"))

    def test_TAG6_no_disc_id_on_its_media_marks_it_unknown(self):
        self.assertTrue(self.mark({"media": [{"format": "CD", "position": 1, "discs": []}]}))

    def test_TAG6_another_disc_id_or_a_failed_lookup_marks_nothing(self):
        import match_albums as ma
        self.assertFalse(self.mark({"media": [{"format": "CD", "position": 1, "discs": [{"id": "x"}]}]}))
        self.assertFalse(self.mark(ma.ProviderUnavailable("mb", "outage", "HTTP 503")))
        self.assertFalse(self.mark(None))


# ---- end to end: identify, write, identify again --------------------------------------------
sys.path.insert(0, str(ROOT / "tests"))
import test_engine as te  # noqa: E402  (isolates XDG dirs)
import match_albums as ma  # noqa: E402
from test_v0877_dsc12a_disc_not_box import LENS as DLENS, flac, log_text, mb_toc, release  # noqa: E402
from test_v0821_engine_rules import SetHttp  # noqa: E402


def dg_box():
    """Discogs 9001: a two-disc box listing no lengths; disc 2 is "Alpha" (the files)."""
    rows = [{"type_": "heading", "position": "", "title": "Omega"}]
    rows += [{"type_": "track", "position": f"1-{i + 1}", "title": f"Omega {i}", "duration": ""} for i in range(4)]
    rows += [{"type_": "heading", "position": "", "title": "Alpha"}]
    rows += [{"type_": "track", "position": f"2-{i + 1}", "title": f"Alpha {i}", "duration": ""} for i in range(3)]
    return {"id": 9001, "title": "Heart Box", "year": 2007, "released": "2007-12-10",
            "uri": "https://www.discogs.com/release/9001", "artists": [{"name": "Band J", "id": 77}],
            "labels": [{"name": "Label DG", "catno": "BOX-1"}], "identifiers": [], "country": "UK",
            "genres": ["Rock"], "styles": ["Rock"], "formats": [{"name": "CD", "qty": "2", "descriptions": ["Box Set"]}],
            "tracklist": rows}


class _DiscIdOnTwo(SetHttp):
    """Disc 1's disc ID ("Alpha") attached to two standalone pressings, mb-a1 and mb-a2."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/discid/" in url:
            did = url.split("/ws/2/discid/")[1].split("?")[0]
            if did != ma.mb_discid(mb_toc(1)):
                return None
            return {"id": did, "releases": [{"id": rid, "title": "Alpha", "media": [
                {"position": 1, "format": "CD", "discs": [{"id": did}]}]} for rid in ("mb-a1", "mb-a2")]}
        return super().get_json(url, host)


class TAG6_EndToEnd(te.Base):
    def folder(self, **extra):
        d = self.lib / "Band J" / "Heart Box" / "Alpha"
        for i, secs in enumerate(DLENS[1]):
            flac(d, f"{i + 1:02d}.flac", secs + 1 / 75, freq=340 + 10 * i, title=f"Alpha {i}", album="Alpha",
                 albumartist="Band J", artist="Band J", track=str(i + 1), disc="2", date="2005", **extra)
        (d / "Alpha.log").write_text(log_text(1))
        return d

    def http(self):
        rels = []
        for rid, country, catno in (("mb-a1", "US", "CAT-US"), ("mb-a2", "GB", "CAT-GB")):
            r = release(rid, "Alpha", [1], barcode="")
            r["country"], r["date"] = country, "2005"
            r["label-info"] = [{"catalog-number": catno, "label": {"name": "L"}}]
            r["media"][0]["discs"] = [{"id": ma.mb_discid(mb_toc(1))}]
            rels.append(r)
        return _DiscIdOnTwo(mb=rels, dg=[dg_box()])

    def test_TAG6_the_box_your_files_name_is_kept_and_a_second_run_changes_nothing(self):
        import executor
        import plan as planmod
        import tagio
        d = self.folder(discogs_release_id="9001")
        eng = self.engine(self.http())
        plan = eng.plan(d)
        [a] = plan["albums"]
        self.assertEqual((a["identification"]["provider"], str(a["identification"]["release_id"])),
                         ("discogs", "9001"), a.get("notes"))
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("tagmender_pressing"), ["catalogue"], ch)
        self.assertNotIn("discogs_release_id", ch, "your files' release ID stays")
        self.assertTrue(any("TAG-6" in n for n in a.get("notes") or ()), a.get("notes"))
        executor.Executor(plan).run()
        self.assertEqual({(tagio.read(str(f)).get("discogs_release_id") or [""])[0] for f in d.glob("*.flac")},
                         {"9001"})
        again = self.engine(self.http()).plan(d)["albums"][0]
        self.assertEqual(str(again["identification"]["release_id"]), "9001", again.get("notes"))
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]),
                         "re-planned, the kept release writes nothing")
        self.assertFalse(planmod.held(again))

    def test_TAG6_without_your_files_release_id_a_carrier_is_written_at_the_catalogue_tier(self):
        d = self.folder()
        [a] = self.engine(self.http()).plan(d)["albums"]
        self.assertIn(str(a["identification"]["release_id"]), ("mb-a1", "mb-a2"), a.get("notes"))
        self.assertEqual(a["files"][0]["changes"].get("tagmender_pressing"), ["catalogue"])


if __name__ == "__main__":
    unittest.main()
