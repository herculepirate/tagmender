"""PRS-1 review (2026-12-06): an inferred pressing is never proof - not in the plan's set and
filing rules (SET-0, MOV-5b, DSC-12), not on a second run that finds the files' own IDs (its tier
and its notes kept: the run is idempotent). Synthetic albums, mocked providers."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)

import executor  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402


def pressing(rid, lens, country):
    r = te.mb_release(rid, "Band P", "Album P", lens=lens, country=country)
    r["release-group"]["id"] = "rg-p"
    r["media"] = r["media"][:1]
    return r


class InferredTwice(te.Base):
    def http(self):
        return te.FakeHttp(mb=[pressing("mb-p1", [10000, 20000, 30000], "DE"),
                               pressing("mb-p2", [13000, 23500, 34000], "GB")])

    def identify(self):
        eng = self.engine(self.http())
        return eng, eng.identify(eng.albums_in(self.d)[0])

    def test_PRS1_an_inference_stays_one_on_the_second_run(self):
        self.d = self.album("Band P", "Album P")
        eng, p = self.identify()
        self.assertEqual(pl.pressing_tier_of(p), "inferred", (p.tier, p.why))
        self.assertFalse(pl._proven(p))
        plan = pl.build([p], eng.profile)
        executor.Executor(plan).run()
        f = sorted(self.d.glob("*.flac"))[0]
        written = tagio.read(f)
        self.assertEqual(written.get("tagmender_pressing"), ["inferred"])
        self.assertTrue(str(written["tagmender_notes"][0]).startswith("pressing inferred"))
        eng, p2 = self.identify()
        self.assertTrue((p2.guessed or {}).get("inferred"), (p2.why, p2.guessed))
        self.assertEqual(pl.pressing_tier_of(p2), "inferred")
        self.assertFalse(pl._proven(p2))
        again = pl.build([p2], eng.profile)["albums"][0]
        self.assertEqual([fe["changes"] for fe in again["files"]], [{}] * len(again["files"]),
                         "an inference re-planned writes nothing: its tier and notes stay")


class KeptFromTheFiles(te.Base):
    """engine._still_guessed: the matcher kept the release the files are tagged with, TagMender's own
    inference read back - still an inference, its notes kept."""
    def test_PRS1_an_inference_kept_from_the_files_stays_inferred_with_its_notes(self):
        d = self.album("Band Q", "Album Q")
        files = sorted(d.glob("*.flac"))
        note = "pressing inferred: musicbrainz mb-q1 (cd); runner-up musicbrainz mb-q2; margin 9.7"
        for f in files:
            tagio.write(f, {"tagmender": ["Partial"], "tagmender_pressing": ["inferred"], "tagmender_notes": [note],
                            "tagmender_reason": ["ambiguous_release: pressing guessed: mb-q1 (inferred: by track "
                                                 "lengths +9.7; runner-up mb-q2)"]})
        eng = self.engine(te.FakeHttp())
        out = {"best": {"id": "mb-q1", "mb_id": "mb-q1", "notes": ["release your files are tagged with"]}}
        got = eng._still_guessed([str(f) for f in files], out)
        self.assertTrue(got.get("inferred"), got)
        self.assertEqual(got.get("_notes"), note)
        self.assertEqual(got["ref"], "mb-q1")
        # (a TIE-1 guess, never inferred, stays a plain guess)
        for f in files:
            tagio.write(f, {"tagmender_pressing": [], "tagmender_notes": [],
                            "tagmender_reason": ["ambiguous_release: pressing guessed: mb-q1 (your country order)"]})
        self.assertNotIn("inferred", eng._still_guessed([str(f) for f in files], out))


class SetsKeepAnInference(unittest.TestCase):
    """SET-0 (plan._sets_split): a disc whose pressing is inferred is no proven album - it never leaves an
    unidentified sibling of a named set; a proven one is what it is."""
    def setUp(self):
        import test_v0942_set0_plan_wide as w
        self.w = w
        self.case = w.PlanWide("test_SET0_disc_numbered_siblings_by_their_stem")
        self.case.setUp()

    def tearDown(self):
        self.case.tearDown()

    def test_SET0_an_inferred_disc_never_leaves_its_named_set(self):
        w = self.w
        d1, f1 = self.case.folder("Band K", "Band K - The Box", "Alpha")
        d2, f2 = self.case.folder("Band K", "Band K - The Box", "Beta")
        inferred = w.prop(d1, f1, album="Alpha", rid="r-1")
        inferred.guessed = {"id": "r-1", "inferred": True}
        inferred.pressing_tier = "inferred"
        got = self.case.split([(inferred, w.entry(f1, "Alpha")), (w.prop(d2, f2, status="unresolved"), w.entry(f2))])
        self.assertEqual(set(got), {0, 1})


class NeverProof(unittest.TestCase):
    def prop(self, **kw):
        return pl.Proposal(**dict({"source_dir": "x", "files": [], "status": "identified", "tier": "exact"}, **kw))

    def test_PRS1_inferred_or_guessed_is_never_proven(self):
        self.assertTrue(pl._proven(self.prop()))
        for kw in ({"guessed": {"id": "a", "inferred": True}}, {"pressing_tier": "inferred"},
                   {"guessed": {"id": "a"}}, {"guessed_pick": True}, {"suggested": {"ref": "a"}}):
            self.assertFalse(pl._proven(self.prop(**kw)), kw)


if __name__ == "__main__":
    unittest.main()
