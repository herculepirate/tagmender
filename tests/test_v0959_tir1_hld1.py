# TIR-1 and HLD-1 (docs/MATCHING_RULES.md; ARCHITECTURE_V2 1b, 1d item 1, §6 decisions 8-10).
# TIR-1: an identified album whose pressing tier is "inferred" (a guessed pick: the box's disc DSC-12a
# proposes, the country order's fallback) is TAGMENDER=Partial "pressing guessed: <release> (...)", never
# Resolved; a barcode-proven album stays Resolved; each planned again on its own written output is the
# same release, the same marks, nothing to change.
# HLD-1: a filing conflict (MED-22c, DSC-11, versions split together or not at all, linked tracks, a
# Windows path too long) never blocks the tags: the album is tagged in place with a note naming the
# conflict; a destination missing still blocks (the watcher retries). Synthetic files, no network.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
from test_v0821_engine_rules import flac  # noqa: E402
import test_v0877_dsc12a_disc_not_box as dsc12a  # noqa: E402
import executor  # noqa: E402
import plan as planmod  # noqa: E402
import tagio  # noqa: E402

GUESSED_MB_Y = ("ambiguous_release: pressing guessed: mb-y "
                "(the closest: nothing of your copy proves this pressing)")


def first(f, key):
    return (tagio.read(str(f)).get(key) or [""])[0]


class TIR1_ConfidenceTier(te.Base):
    def folder(self, name="Band T - Album"):
        d = self.lib / name
        for i, s in enumerate(te.LENS):
            flac(d, f"{i + 1:02d}.flac", s / 1000, freq=300 + 10 * i, title=f"T{i}", album="Album",
                 albumartist="Band T", artist="Band T", track=str(i + 1))
        return d

    def prop(self, d, **kw):
        files = [str(f) for f in sorted(d.glob("*.flac"))]
        base = dict(source_dir=str(d), files=files, status="identified", tier="exact", provider="musicbrainz",
                    release_id="mb-y", confidence=89.0, reason_codes=[],
                    targets=[{"album": ["Album"], "title": [f"T{i}"], "musicbrainz_albumid": ["mb-y"],
                              "barcode": ["222222222222"], "label": ["Pick Label"]} for i in range(len(files))])
        base.update(kw)
        return planmod.Proposal(**base)

    def twice(self, make):
        """Plan, execute, plan again on the written files: (first entry, second entry)."""
        prof = self.engine(te.FakeHttp()).profile
        plan = planmod.build([make()], prof, "job1")
        a = plan["albums"][0]
        executor.Executor(plan).run()
        b = planmod.build([make()], prof, "job2")["albums"][0]
        return a, b

    def test_TIR1_a_country_order_pick_is_partial_never_resolved(self):
        # (match_core: a pick among tied pressings by the country order alone - guessed_pick - with no
        # tie-break's account: its tier "inferred", so Partial; before TIR-1 it was written Resolved)
        d = self.folder()
        p = self.prop(d, guessed_pick=True)
        self.assertEqual(planmod.pressing_tier_of(p), "inferred")
        a, b = self.twice(lambda: self.prop(d, guessed_pick=True))
        ch = a["files"][0]["changes"]
        self.assertEqual((ch.get("tagmender"), ch.get("tagmender_reason"), ch.get("tagmender_pressing")),
                         (["Partial"], [GUESSED_MB_Y], ["inferred"]), ch)
        self.assertEqual(a["identification"]["guessed"]["ref"], "mb-y")
        f = sorted(d.glob("*.flac"))[0]
        self.assertEqual((first(f, "tagmender"), first(f, "tagmender_reason"), first(f, "musicbrainz_albumid")),
                         ("Partial", GUESSED_MB_Y, "mb-y"))
        # (idempotent: the second plan on its own output changes nothing)
        self.assertEqual(b["identification"]["release_id"], "mb-y")
        self.assertFalse(planmod.has_work(b), [fe.get("changes") for fe in b["files"]])

    def test_TIR1_a_discogs_guessed_pick_names_its_discogs_release(self):
        d = self.folder()
        p = self.prop(d, guessed_pick=True, provider="discogs", release_id="908",
                      targets=[{"album": ["Album"], "discogs_release_id": ["908"]} for _ in range(3)])
        a = planmod.build([p], self.engine(te.FakeHttp()).profile)["albums"][0]
        self.assertEqual(a["files"][0]["changes"].get("tagmender_reason"),
                         ["ambiguous_release: pressing guessed: discogs:908 "
                          "(the closest: nothing of your copy proves this pressing)"])

    def test_TIR1_a_barcode_proven_album_stays_resolved(self):
        d = self.folder()
        self.assertEqual(planmod.pressing_tier_of(self.prop(d)), "proven")
        a, b = self.twice(lambda: self.prop(d, confidence=99.0, margin=30.0))
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("tagmender"), ["Resolved"], ch)
        self.assertNotIn("tagmender_pressing", ch)
        self.assertNotIn("guessed", a["identification"])
        self.assertEqual(first(sorted(d.glob("*.flac"))[0], "tagmender"), "Resolved")
        self.assertFalse(planmod.has_work(b), [fe.get("changes") for fe in b["files"]])

    def test_TIR1_a_set_hold_keeps_its_own_reason(self):
        # (DSC-14b / DSC-16: already Partial with disc_not_proven - unchanged by TIR-1)
        d = self.folder()
        p = self.prop(d, guessed_pick=True, reason="disc_not_proven: One album of 'Box' ...",
                      reason_codes=["disc_not_proven"])
        a = planmod.build([p], self.engine(te.FakeHttp()).profile)["albums"][0]
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("tagmender"), ["Partial"])
        self.assertTrue(ch["tagmender_reason"][0].startswith("disc_not_proven: "), ch)
        self.assertNotIn("guessed", a["identification"])


class TIR1_BoxDisc(te.Base):
    """DSC-12a: the box's disc, proposed only (its own album's release not fetchable)."""

    folder = dsc12a.DSC12a_DiscNotBox.folder

    def test_TIR1_the_box_disc_is_partial_guessed_and_idempotent(self):
        d = self.folder()
        reason = ("ambiguous_release: pressing guessed: mb-box "
                  "(the closest: nothing of your copy proves this pressing)")

        def run():
            http = dsc12a.Http(mb=[dsc12a.release("mb-alpha", "Alpha", [1]),
                                   dsc12a.release("mb-box", "Heart", [1, 2, 3], barcode="999")], skip={"mb-alpha"})
            return self.engine(http).plan(d)

        plan = run()
        a = plan["albums"][0]
        ch = a["files"][0]["changes"]
        self.assertEqual((a["identification"]["release_id"], ch.get("tagmender"), ch.get("tagmender_reason"),
                          ch.get("tagmender_pressing")), ("mb-box", ["Partial"], [reason], ["inferred"]), ch)
        executor.Executor(plan).run()
        f = sorted(d.glob("*.flac"))[0]
        marks = (first(f, "tagmender"), first(f, "tagmender_reason"), first(f, "tagmender_pressing"),
                 first(f, "musicbrainz_albumid"))
        self.assertEqual(marks, ("Partial", reason, "inferred", "mb-box"))
        again = run()["albums"][0]
        self.assertEqual(again["identification"]["release_id"], "mb-box")
        self.assertTrue(again["identification"].get("guessed"), again["identification"])
        self.assertFalse(planmod.has_work(again), [fe.get("changes") for fe in again["files"]])


if __name__ == "__main__":
    import unittest
    unittest.main()
