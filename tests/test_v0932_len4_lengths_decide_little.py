"""LEN-4: track lengths hold no album whose every track title agrees in order unless they are
outrageous (a track off by more than half a minute and a quarter of its length, or the whole
running time by more than a tenth). SPD-13 is in test_match."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import match_core as mc  # noqa: E402

CFG = dict(mc.DEFAULT_CFG)
NAMES = ["Sunrise Road", "Iron Harbour", "The Long Way", "Glass Rivers", "Northern Lights"]
LENS = [200.0, 305.0, 410.0, 250.0, 330.0]


def album(titles=NAMES, lens=LENS, **kw):
    a = {"artist": "Artist Alpha", "title": "First Light", "year": 2010, "discs": 1,
         "tracks": [{"disc": 1, "num": i + 1, "title": t, "secs": s} for i, (t, s) in enumerate(zip(titles, lens))],
         "barcodes": set(), "catnos": set()}
    a.update(kw)
    return a


def cand(lens, titles=NAMES, **kw):
    c = {"source": "mb", "id": "x1", "url": "u", "artist": "Artist Alpha", "title": "First Light",
         "year": 2010, "country": "CA", "label": "L", "catnos": set(), "barcodes": set(), "disc_count": 1,
         "tracks": [{"disc": 1, "title": t, "secs": s} for t, s in zip(titles, lens)]}
    c.update(kw)
    return c


def pick(a, c, cfg=CFG):
    return mc.classify([mc.score_candidate(a, c, cfg)], cfg)


# a remaster's lengths: 2 of 5 agreeing, none more than 25 s off, the running time 2% off
REMASTER = [200.0, 320.0, 390.0, 250.0, 352.0]


class Len4(unittest.TestCase):
    def test_lengths_that_are_not_outrageous_hold_nothing(self):
        r = pick(album(), cand(REMASTER))
        self.assertEqual(r["status"], "auto", r["why"])
        self.assertIn("LEN-4", " ".join(r["best"]["notes"]))

    def test_a_release_listing_no_lengths(self):
        r = pick(album(), cand([0.0] * 5))
        self.assertEqual(r["status"], "auto", r["why"])

    def test_one_track_another_recording_holds_it(self):
        r = pick(album(), cand([200.0, 320.0, 390.0, 250.0, 520.0]))      # 5:30 listed 8:40
        self.assertNotEqual(r["status"], "auto")

    def test_the_whole_running_time_a_tenth_off_holds_it(self):
        r = pick(album(), cand([s * 1.12 for s in LENS]))
        self.assertNotEqual(r["status"], "auto")

    def test_untitled_or_generic_titles_leave_it_to_the_lengths(self):
        self.assertNotEqual(pick(album(titles=[""] * 5), cand(REMASTER, titles=[""] * 5))["status"], "auto")
        gen = [f"Track {i + 1}" for i in range(5)]
        self.assertNotEqual(pick(album(titles=gen), cand(REMASTER, titles=gen))["status"], "auto")

    def test_one_title_differing_leaves_it_to_the_lengths(self):
        other = NAMES[:4] + ["Southern Cross"]
        self.assertNotEqual(pick(album(), cand(REMASTER, titles=other))["status"], "auto")

    def test_a_title_agreeing_in_part_may_be_another_edition(self):
        # (Blade Runner - Esper Definitive Collectors Edition against Esper Edition: 0.9)
        r = pick(album(title="First Light Expanded Sessions"), cand(REMASTER))
        self.assertNotEqual(r["status"], "auto")

    def test_extra_careful_still_wants_the_lengths(self):
        self.assertNotEqual(pick(album(), cand(REMASTER), dict(CFG, lengths_required=True))["status"], "auto")

    def test_the_other_databases_agreeing_lengths_rank_first(self):
        # (sure by its titles alone on Discogs, while MusicBrainz lists your lengths: MusicBrainz's)
        a = album()
        mb = pick(a, cand(LENS, id="mb1"))
        dg = pick(a, cand(REMASTER, source="discogs", id="9", country="JP"))
        self.assertEqual((mb["status"], dg["status"]), ("auto", "auto"))
        out = mc.combine(mb, dg)
        self.assertEqual((out["status"], out["best"]["cand"]["id"]), ("auto", "mb1"), out.get("why"))
        # (both by their titles alone: neither yields)
        self.assertEqual(mc._yields_to_lengths(dg, pick(a, cand(REMASTER, id="mb2")))["status"], "auto")

    def test_the_wild_check(self):
        self.assertEqual(mc.lengths_wild([(200, 225), (300, 300)]), "")
        self.assertIn("0:40", mc.lengths_wild([(40, 100), (300, 300)]))
        self.assertIn("in all", mc.lengths_wild([(100, 112), (100, 112)]))
        self.assertEqual(mc.lengths_wild([(100, 0), (300, 300)]), "")    # (a length not listed: not compared)


if __name__ == "__main__":
    unittest.main()
