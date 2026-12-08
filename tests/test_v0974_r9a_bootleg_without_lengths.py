"""R9a (2026-12-08, open to the owner; ARCHITECTURE_V2 1b item 4a), from the owner's real test (The
Rolling Stones - Place Pigalle, a 4CD bootleg: 70 of 70 titles, its catalogue number on the scans, the
release listing no lengths): an unofficial release nothing of your copy proves, whose album the matcher
took as sure without its lengths (a number of your copy pointing to it, every title agreeing in order),
is the album known (Album only) - as one listing lengths that agree - never unresolved; and never the
exact release (its pressing is not proven: the lengths that would back its number are not listed).
Synthetic candidates through match_core."""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from test_v0849_bootleg_policy import CFG, FILES, NUM, SCANS, album, cand, res  # noqa: E402
import match_core as mc  # noqa: E402

NOLENS = [0] * len(FILES)


def boot(**kw):
    return cand("boot", NOLENS, **dict(dict(unofficial=True, country="Japan", catnos={NUM}), **kw))


class R9a_NoLengthsListed(unittest.TestCase):
    def test_R9a_its_number_on_your_copy_and_no_lengths_listed_is_album_only(self):
        a = album(printed_text=SCANS, catnos={NUM})
        r = res(a, boot(), ocr=SCANS)
        self.assertEqual(r["why"], [mc.R9_HELD], r["why"])
        f = mc.unofficial_settled(r, (r,), a, CFG, SCANS)
        self.assertNotEqual(f["status"], "auto", "no lengths to back its number: never the exact bootleg")
        ao = mc.unofficial_album_only(f, CFG, "", (r,))
        self.assertIsNotNone(ao, "the album is as sure as a pick listing lengths: Album only, not unresolved")
        self.assertEqual((ao["doubt"], [t["id"] for t in ao["tied"]]), (mc.UNOFFICIAL_DOUBT, ["boot"]))

    def test_R9a_no_lengths_and_nothing_making_the_album_sure_stays_out(self):
        # (titles off, no number: the album is not sure - no album-only answer)
        a = album()
        c = boot(catnos=set())
        c["tracks"] = [dict(t, title=f"Other {i}") for i, t in enumerate(c["tracks"])]
        r = res(a, c)
        self.assertIsNone(mc.unofficial_album_only(r, CFG, "", (r,)))

    def test_R9a_another_bootleg_of_another_title_as_close_gives_no_album(self):
        # (review 2026-12-08: a lengthless bootleg of another show, "Kailash 78", scored within the
        # margin - nothing tells the two albums apart: no album-only answer)
        a = album()
        other = cand("boot2", NOLENS, unofficial=True, country="Japan", title=a["title"] + " 78")
        r = res(a, boot(catnos=set()), other)
        self.assertLess(r["best"]["confidence"] - r["scored"][1]["confidence"], CFG["auto_min_margin"])
        self.assertIsNone(mc.unofficial_album_only(r, CFG, "", (r,)))
        alone = res(a, boot(catnos=set()))
        self.assertIsNotNone(mc.unofficial_album_only(alone, CFG, "", (alone,)), "alone, the album is sure")

    def test_R9a_half_the_titles_or_none_give_no_album(self):
        # (review 2026-12-08: another show of a like setlist - only half the titles agree; or files
        # without titles: the lengthless bootleg is no sure album)
        a = album()
        c = boot(catnos=set())
        c["tracks"] = [dict(t, title=t["title"] if i % 2 else f"Other {i}") for i, t in enumerate(c["tracks"])]
        r = res(a, c)
        self.assertIsNone(mc.unofficial_album_only(r, CFG, "", (r,)))
        bare = album()
        bare["tracks"] = [dict(t, title="") for t in bare["tracks"]]
        r = res(bare, boot(catnos=set()))
        self.assertIsNone(mc.unofficial_album_only(r, CFG, "", (r,)))


if __name__ == "__main__":
    unittest.main()
