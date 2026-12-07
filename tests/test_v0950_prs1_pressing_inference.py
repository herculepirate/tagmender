"""PRS-1 (ARCHITECTURE_V2 1b item 4, decided 2026-12-06): the pressing is inferred from every clue
of the copy - its track lengths against each pressing's own, track and disc count, what its audio
is made from, the matcher's clues of names, tags and scans - and written with all its fields at
the tier "pressing inferred"; only when nothing separates the pressings does the original in the
copy's format stand in. Pure scorer, the matcher's hand-over, the plan's tier and notes."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest  # noqa: E402

import pressing_infer as pi  # noqa: E402
import match_albums as ma  # noqa: E402
import engine  # noqa: E402
import plan as pl  # noqa: E402

CD_RIP = {"kind": "cd", "not_cd": False, "hires": False, "sacd": False, "why": "a CD rip"}
UNKNOWN = {"kind": "", "not_cd": False, "hires": False, "sacd": False, "why": ""}
NOT_CD = {"kind": "", "not_cd": True, "hires": False, "sacd": False, "why": "not whole CD sectors"}
HIRES = {"kind": "", "not_cd": False, "hires": True, "sacd": False, "why": "hi-res"}


def cand(key, lengths, formats=("cd",), country="", clues=None, against=(), discs=None, **kw):
    tracks = [{"secs": x, "disc": (discs[i] if discs else 1), "title": f"Song {i}"} for i, x in enumerate(lengths)]
    c = dict({"source": "mb", "id": key, "title": "Album", "tracks": tracks, "formats": set(formats),
              "country": country}, **kw)
    return {"key": key, "cand": c, "clues": clues or {}, "clues_against": list(against)}


BASE = [201.0, 187.333, 254.6, 312.04, 178.9, 240.12, 199.99, 305.5]


class PRS1_Scorer(unittest.TestCase):
    def test_PRS1_a_cd_rip_fits_its_mastering_to_the_millisecond(self):
        other = [x + 1.3 for x in BASE]                       # (another mastering, seconds apart)
        got = pi.infer(BASE, [cand("a", BASE), cand("b", other)], CD_RIP)
        self.assertEqual((got["pick"], got["runner_up"], got["tier"]), ("a", "b", "inferred"))
        self.assertGreater(got["margin"], pi.INFER_MARGIN)
        self.assertIn("track lengths", got["why"])

    def test_PRS1_pressings_alike_in_every_clue_are_not_separated(self):
        got = pi.infer(BASE, [cand("a", BASE), cand("b", BASE)], CD_RIP)
        self.assertEqual(got["tier"], "original")
        self.assertEqual(got["margin"], 0.0)

    def test_PRS1_the_preferred_country_alone_never_infers(self):
        got = pi.infer(BASE, [cand("a", BASE, country="GB"), cand("b", BASE, country="US")], CD_RIP,
                       {"countries": ["GB"]})
        self.assertEqual(got["pick"], "a")                    # (ranked first by the prior...)
        self.assertEqual(got["tier"], "original")             # (...but a prior decides nothing)

    def test_PRS1_whole_cd_sectors_tell_the_cd_from_the_record(self):
        got = pi.infer(BASE, [cand("lp", BASE, formats=("vinyl",)), cand("cd", BASE)], CD_RIP)
        self.assertEqual((got["pick"], got["tier"]), ("cd", "inferred"))
        self.assertIn("media", got["why"])

    def test_PRS1_a_rip_that_is_not_whole_sectors_is_no_cd(self):
        got = pi.infer(BASE, [cand("cd", BASE), cand("lp", BASE, formats=("vinyl",))], NOT_CD)
        self.assertEqual(got["pick"], "lp")
        self.assertEqual(pi.format_cost(NOT_CD, cand("dl", BASE, formats=("digital",))["cand"]), 0.0)

    def test_PRS1_hires_audio_never_came_off_a_cd(self):
        self.assertEqual(pi.format_cost(HIRES, cand("cd", BASE)["cand"]), 3.0)
        self.assertEqual(pi.format_cost(HIRES, cand("dl", BASE, formats=("digital",))["cand"]), 0.0)

    def test_PRS1_a_drifting_rip_does_not_separate_masterings_a_second_apart(self):
        drift = [x * (1.01 if i % 2 else 0.99) for i, x in enumerate(BASE)]
        other = [x + 1.0 for x in BASE]
        got = pi.infer(drift, [cand("a", BASE), cand("b", other)], UNKNOWN)
        self.assertEqual(got["tier"], "original")
        self.assertGreater(got["noise"], 0.005)

    def test_PRS1_the_disc_count_tells_the_album_from_the_set_holding_it(self):
        bonus = [100.0 + 7 * i for i in range(10)]
        two = cand("set", bonus + BASE, discs=[1] * 10 + [2] * 8)
        got = pi.infer(BASE, [two, cand("one", BASE)], CD_RIP)
        self.assertEqual((got["pick"], got["tier"]), ("one", "inferred"))

    def test_PRS1_a_track_missing_is_lined_up_in_order(self):
        copy = BASE[:3] + BASE[4:]
        self.assertEqual(pi.align(copy, BASE), [(0, 0), (1, 1), (2, 2), (3, 4), (4, 5), (5, 6), (6, 7)])

    def test_PRS1_one_disc_of_a_box_is_not_the_album(self):
        box = cand("box", BASE, box_disc=3, media_info=[{"tracks": [{}] * 11}, {"tracks": [{}] * 9},
                                                         {"tracks": [{}] * len(BASE)}])
        got = pi.infer(BASE, [box, cand("one", BASE)], CD_RIP)
        self.assertEqual((got["pick"], got["tier"]), ("one", "inferred"))
        self.assertIn("track and disc count", got["why"])

    def test_PRS1_lengths_unknown_neither_fit_nor_misfit(self):
        unknown = cand("u", [0.0] * len(BASE))
        off = cand("off", [x + 30 for x in BASE])
        got = pi.infer(BASE, [off, unknown], CD_RIP)
        self.assertEqual(got["tier"], "original")              # (lengths only one lists separate nothing)
        self.assertEqual(got["margin"], 0.0)

    # (review 2026-12-06: the margin came from how precisely a pressing lists its lengths)
    def test_PRS1_one_mastering_listed_to_the_ms_and_in_whole_seconds_is_not_separated(self):
        files = [x + 0.0004 for x in BASE]
        for listed in ([float(round(x)) for x in BASE], [float(int(x)) for x in BASE], [0.0] * len(BASE)):
            got = pi.infer(files, [cand("ms", BASE), cand("s", listed)], CD_RIP)
            self.assertEqual(got["tier"], "original", listed)
            self.assertLess(abs(got["margin"]), 0.5, listed)

    def test_PRS1_whole_seconds_still_tell_masterings_seconds_apart(self):
        other = [float(round(x + 4.0)) for x in BASE]          # (another mastering, listed to the second)
        got = pi.infer(BASE, [cand("ms", BASE), cand("other", other)], CD_RIP)
        self.assertEqual((got["pick"], got["tier"]), ("ms", "inferred"))
        self.assertIn("track lengths", got["why"])

    def test_PRS1_no_inference_from_a_pool_cut_short(self):
        other = [x + 1.3 for x in BASE]
        got = pi.infer(BASE, [cand("a", BASE), cand("b", other)], CD_RIP, complete=False)
        self.assertEqual(got["tier"], "original")
        self.assertIn("not every pressing", got["why"])
        only = cand("a", BASE, clues={"barcode": "on your scans"})
        self.assertEqual(pi.infer(BASE, [only], CD_RIP)["tier"], "inferred")
        self.assertEqual(pi.infer(BASE, [only], CD_RIP, complete=False)["tier"], "original")

    def test_PRS1_a_single_pressing_needs_positive_evidence(self):
        self.assertEqual(pi.infer(BASE, [cand("a", BASE)], CD_RIP)["tier"], "inferred")         # (lengths fit)
        self.assertEqual(pi.infer(BASE, [cand("a", [x + 30 for x in BASE])], CD_RIP)["tier"], "original")
        lp = cand("lp", BASE, formats=("vinyl",))                                             # (media against)
        self.assertEqual(pi.infer(BASE, [lp], CD_RIP)["tier"], "original")

    def test_PRS1_the_only_pressing_listed_of_the_copys_media(self):
        only = cand("u", [0.0] * len(BASE))
        self.assertEqual(pi.infer(BASE, [only], CD_RIP)["tier"], "inferred")
        self.assertEqual(pi.infer(BASE, [only], UNKNOWN)["tier"], "original")          # (media unknown)
        lp = cand("lp", [0.0] * len(BASE), formats=("vinyl",))
        self.assertEqual(pi.infer(BASE, [lp], CD_RIP)["tier"], "original")             # (another media)
        self.assertEqual(pi.infer(BASE, [cand("u", [0.0] * len(BASE), against=["x"])], CD_RIP)["tier"], "original")

    def test_PRS1_a_code_on_one_pressing_and_a_clue_against_the_other(self):
        a = cand("a", BASE, clues={"catalogue number": "on your scans"})
        b = cand("b", BASE, against=["your scans say made in another country"])
        got = pi.infer(BASE, [b, a], CD_RIP)
        self.assertEqual((got["pick"], got["tier"]), ("a", "inferred"))
        self.assertIn(("clue", "catalogue number"), got["clues"]["a"])

    def test_PRS1_copy_kind_from_the_folder_name_and_the_audio(self):
        self.assertEqual(pi.copy_kind({"media_hint": "vinyl", "audio": {"not_cd": True}})["kind"], "vinyl")
        self.assertEqual(pi.copy_kind({"audio": {"cd_frames": True}})["kind"], "cd")
        k = pi.copy_kind({"audio": {"not_cd": True}})
        self.assertEqual((k["kind"], k["not_cd"]), ("", True))
        self.assertEqual(pi.copy_kind({"audio": {"hires": True}, "rip_log_toc": True})["kind"], "")


def scored(key, lengths, formats=("cd",), rg="rg1", confidence=95.0, **kw):
    c = cand(key, lengths, formats=formats)["cand"]
    c.update(url=f"https://musicbrainz.org/release/{key}", artist="Artist", year=2001, label="Label",
             catnos=set(), barcodes=set(), release_group=rg)
    return dict({"cand": c, "confidence": confidence, "tracks_ok": True, "clues": {}, "clues_against": [], "notes": []},
                **kw)


class PRS1_Matcher(unittest.TestCase):
    """match_albums.infer_pressing: an album only becomes the inferred pressing, written in full."""
    def setUp(self):
        self.a = scored("a", BASE)
        self.b = scored("b", [x + 1.5 for x in BASE])
        self.album = {"tracks": [{"secs": x} for x in BASE], "audio": {"cd_frames": True}}

    def run_it(self, out, scored_list, album=None):
        final = {"best": scored_list[0], "scored": scored_list}
        return ma.infer_pressing(out, final, {"scored": scored_list}, None, album or self.album,
                                 {"preferred_countries": []})

    def test_PRS1_the_album_only_becomes_the_pressing_inferred(self):
        out = {"status": "auto", "album_only": {"unproven": True, "tied": []}, "why": ["x (PRF-1)"]}
        got = self.run_it(out, [self.b, self.a])               # (the matcher's pick was the other mastering)
        self.assertEqual(got["tier"], "inferred")
        self.assertEqual(out["status"], "auto")
        self.assertNotIn("album_only", out)
        self.assertEqual(out["best"]["id"], "a")
        self.assertEqual(out["best"]["mb_id"], "a")
        self.assertEqual(out["best"]["tie_guess"]["others"][0]["id"], "b")
        self.assertEqual(out["best"]["pressing_inferred"]["runner_up"]["id"], "b")
        self.assertTrue(out["why"][0].startswith("pressing inferred (a)"))

    def test_PRS1_never_inferred_when_not_every_pressing_was_compared(self):
        for cut, tier in ((["mb"], "original"), (["a lookup failed"], "original"), (["discogs"], "inferred")):
            out = {"status": "auto", "album_only": {"unproven": True, "tied": []}, "why": []}
            final = {"best": self.b, "scored": [self.b, self.a]}
            got = ma.infer_pressing(out, final, {"scored": [self.b, self.a]}, None, self.album,
                                    {"preferred_countries": []}, incomplete=cut)
            self.assertEqual(got["tier"], tier, cut)
            self.assertEqual("album_only" in out, tier == "original", cut)
        album = {"title": "x"}
        ma.pool_cut(album, "mb")
        self.assertEqual(album["pool_cut"], {"mb"})

    def test_PRS1_nothing_separates_them_the_album_stays_album_only(self):
        out = {"status": "auto", "album_only": {"unproven": True, "tied": []}, "why": []}
        got = self.run_it(out, [self.a, scored("c", BASE)])
        self.assertEqual(got["tier"], "original")
        self.assertIn("album_only", out)
        self.assertIn("original release in your copy's format stands in (PRS-1)", out["why"][-1])

    def test_PRS1_never_an_edition_named_another_nor_a_media_your_audio_is_not(self):
        for ao in ({"edition": "x"}, {"media": "hi-res audio cannot come from this CD"}, {"doubt": "unofficial"}):
            out = {"status": "review", "album_only": dict(ao, tied=[])}
            self.assertIsNone(self.run_it(out, [self.b, self.a]))
            self.assertIn("album_only", out)
        out = {"status": "auto", "album_only": {"unproven": True, "tied": []}}
        lps = [scored("a", BASE, formats=("vinyl",)), scored("b", BASE, formats=("vinyl",))]
        self.assertIsNone(self.run_it(out, lps))              # (a CD rip of an album listed on vinyl only)

    def test_PRS1_never_one_disc_of_a_box_alone(self):
        out = {"status": "auto", "album_only": {"unproven": True, "tied": []}}
        box = scored("box", BASE)
        box["cand"]["box_disc"] = 8
        self.assertIsNone(self.run_it(out, [box]))            # (the set rules decide a box's discs)
        self.assertIn("album_only", out)

    def test_PRS1_only_pressings_of_the_album(self):
        out = {"status": "auto", "album_only": {"unproven": True, "tied": []}}
        other = scored("x", BASE, rg="rg2")                    # (another release group: never a pressing of it)
        got = self.run_it(out, [self.b, other])
        self.assertEqual(got["candidates"], 1)
        self.assertEqual(out["best"]["id"], "b")               # (the only pressing of the album listed that fits)


class PRS1_Plan(unittest.TestCase):
    def prop(self, **kw):
        return pl.Proposal(**dict({"source_dir": "x", "files": [], "status": "identified", "tier": "exact"}, **kw))

    def test_PRS1_the_tier_written(self):
        self.assertEqual(pl.pressing_tier_of(self.prop()), "proven")
        self.assertEqual(pl.pressing_tier_of(self.prop(guessed={"id": "a"})), "inferred")
        self.assertEqual(pl.pressing_tier_of(self.prop(guessed_pick=True)), "inferred")
        self.assertEqual(pl.pressing_tier_of(self.prop(tier="album_only")), "original")
        self.assertEqual(pl.pressing_tier_of(self.prop(tier="partial")), "original")
        self.assertEqual(pl.pressing_tier_of(self.prop(tier="recording")), "")
        self.assertEqual(pl.pressing_tier_of(self.prop(status="unresolved", tier="unresolved")), "")
        self.assertEqual(pl.pressing_tier_of(self.prop(pressing_tier="inferred")), "inferred")

    def test_PRS1_the_notes_name_the_pick_its_runner_up_and_the_clues(self):
        a = {"tier": "inferred", "pick": {"source": "mb", "id": "a", "formats": ["cd"], "country": "GB", "year": 2001,
                                          "catnos": ["ABC 1"]},
             "runner_up": {"source": "mb", "id": "b", "formats": ["vinyl"]}, "margin": 5.5,
             "why": "inferred by track lengths +5.5", "clues": [["lengths", -0.1], ["clue", "label"]]}
        note = engine.pressing_note(a)
        self.assertTrue(note.startswith("pressing inferred: musicbrainz a (cd; GB; 2001; ABC 1)"), note)
        self.assertIn("runner-up musicbrainz b (vinyl)", note)
        self.assertIn("margin 5.5", note)
        self.assertIn("clues: label", note)
        self.assertTrue(engine.pressing_note(dict(a, tier="original")).startswith("pressing not separated"))
        self.assertEqual(engine.pressing_note(None), "")

    def test_PRS1_the_tags_are_written_in_every_format(self):
        import tagio
        import levels
        for f in ("tagmender_pressing", "tagmender_notes"):
            self.assertIn(f, levels.ALWAYS)
            self.assertIn(f, tagio.MP4_FREE)
            self.assertIn(f, tagio.ID3_FREETEXT)
            self.assertIn(f, tagio.APE)


if __name__ == "__main__":
    unittest.main()
