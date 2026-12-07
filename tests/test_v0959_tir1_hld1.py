# TIR-1 and HLD-1 (docs/MATCHING_RULES.md; ARCHITECTURE_V2 1b, 1d item 1, §6 decisions 8-10).
# TIR-1: an identified album whose pressing tier is "inferred" (a guessed pick: the box's disc DSC-12a
# proposes, the country order's fallback) is TAGMENDER=Partial "pressing guessed: <release> (...)", never
# Resolved; a barcode-proven album stays Resolved; each planned again on its own written output is the
# same release, the same marks, nothing to change.
# HLD-1: a filing conflict (MED-22c, DSC-11, versions split together or not at all, a Windows path too
# long) never blocks the tags: the album is tagged in place with a note naming the conflict; a destination
# missing still blocks (the watcher retries), as does a linked track (tagging it would write through the
# link). Synthetic files, no network.
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
from test_v0821_engine_rules import flac  # noqa: E402
import test_v0877_dsc12a_disc_not_box as dsc12a  # noqa: E402
import test_v0871_dsc11_one_release_folders as dsc11  # noqa: E402
import test_v0868_med22c_layer_copies as med22c  # noqa: E402
import test_split_versions as split_versions  # noqa: E402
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

    def test_TIR1_a_discogs_led_pick_with_its_musicbrainz_twin_names_both(self):
        # (review 2026-12-07: provider "discogs+musicbrainz" is a Discogs pick - its ref is TIE-1's
        # "discogs:<id>+<mbid>", never the bare Discogs number labelled MusicBrainz)
        d = self.folder()
        p = self.prop(d, guessed_pick=True, provider="discogs+musicbrainz", release_id="908",
                      targets=[{"album": ["Album"], "discogs_release_id": ["908"],
                                "musicbrainz_albumid": ["mb-twin"]} for _ in range(3)])
        a = planmod.build([p], self.engine(te.FakeHttp()).profile)["albums"][0]
        self.assertEqual(a["files"][0]["changes"].get("tagmender_reason"),
                         ["ambiguous_release: pressing guessed: discogs:908+mb-twin "
                          "(the closest: nothing of your copy proves this pressing)"])
        self.assertEqual((a["identification"]["guessed"]["source"], a["identification"]["guessed"]["id"]),
                         ("discogs", "908"))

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


class _Unproven:
    """The MED-22c / DSC-11 fixtures carry no evidence of a copy: their picks tested as exact, as in
    their own files (TAGMENDER_TESTS_UNPROVEN_EXACT, PRF-1)."""

    def setUp(self):
        super().setUp()
        os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"
        self.addCleanup(os.environ.pop, "TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def in_place(test, a, plan):
    """Every audio file of A tagged where it is (op tag, dst its src), nothing moved or copied."""
    test.assertEqual(a["status"], "ready", planmod.preview(plan))
    test.assertEqual(a["conflicts"], [])
    test.assertTrue(a["files"])
    for fe in a["files"]:
        test.assertEqual((fe["op"], fe["dst"]), ("tag", fe["src"]), fe)
    test.assertFalse(planmod._moves_a_file(a))


class HLD1_DSC11(_Unproven, dsc11.DSC11Base):
    named = dsc11.DSC11Review.named

    def test_HLD1_DSC11_folders_filed_apart_are_tagged_in_place(self):
        cd, layers = self.both(extras=False)
        before = sorted(str(f) for f in self.artist().rglob("*.flac"))
        plan = self.named("%albumartist%/%album% [%media%]/%tracknumber%. %title%").plan(self.artist())
        [x] = plan["albums"]
        in_place(self, x, plan)
        self.assertIn("the album folders of this release would be filed into different album folders (DSC-11): "
                      "tagged in place, not moved (HLD-1)", x["notes"])
        executor.Executor(plan).run()
        self.assertEqual(sorted(str(f) for f in self.artist().rglob("*.flac")), before)    # (nothing moved)
        self.assertEqual(list(self.dest.rglob("*.flac")), [])
        f = sorted(cd.rglob("*.flac"))[0]
        self.assertEqual(first(f, "musicbrainz_albumid"), x["identification"]["release_id"])   # (tags written)


class HLD1_MED22c(_Unproven, med22c.Base):
    cd_copy = med22c.MED22c_Filed.cd_copy
    layers_copy = med22c.MED22c_Filed.layers_copy

    def test_HLD1_MED22c_a_layer_into_another_layers_folder_is_tagged_in_place(self):
        a, plan = self.plan_of(self.cd_copy())
        executor.Executor(plan).run()
        album_dir = {Path(fe["dst"]).parent.parent for fe in a["files"]}.pop()
        with mock.patch.object(planmod, "_layer_dir", lambda dst, label, disc, compat, **k: dst):
            b, plan2 = self.plan_of(self.layers_copy(multichannel=False))
        in_place(self, b, plan2)
        self.assertTrue(any(n.endswith("(MED-22c): tagged in place, not moved (HLD-1)") and "another layer of disc 1"
                            in n and "held for review" not in n for n in b["notes"]), b["notes"])
        executor.Executor(plan2).run()
        self.assertEqual(len(list((album_dir / "Disc 01").iterdir())), 3)        # (never put beside it)
        src = Path(b["files"][0]["src"])
        self.assertTrue(src.exists())
        self.assertEqual(first(src, "musicbrainz_albumid"), b["identification"]["release_id"])


class HLD1_SplitTogether(_Unproven, split_versions.Folders):
    def test_HLD1_versions_not_split_together_are_tagged_in_place(self):
        # (one version of a folder of two planned alone: the versions split together or not at all - before
        # HLD-1 it was blocked, nothing written)
        top = self.mixed_folder()
        before = sorted(str(f) for f in top.rglob("*.flac"))
        eng = self.engine_()
        props = eng.identify_all(eng.albums_in(top)[0])
        rm = next(p for p in props if p.release_id == "rel-rm")
        plan = planmod.build([rm], eng.profile, extra_roots=[top])
        [a] = plan["albums"]
        in_place(self, a, plan)
        self.assertNotIn("split", a)
        self.assertIn(f"the versions in {top} are split together or not at all: a version of this "
                      "album is not in this plan: tagged in place, not moved (HLD-1)", a["notes"])
        executor.Executor(plan).run()
        self.assertEqual(sorted(str(f) for f in top.rglob("*.flac")), before)
        self.assertEqual(first(rm.files[0], "album"), "Album M (Remaster 2024)")


class HLD1_StillBlocked(te.Base):
    def folder(self):
        d = self.lib / "Band B - Album"
        for i, s in enumerate(te.LENS):
            flac(d, f"{i + 1:02d}.flac", s / 1000, freq=300 + 10 * i, title=f"T{i}", album="Album",
                 albumartist="Band B", artist="Band B", track=str(i + 1))
        return d

    def prop(self, d):
        files = [str(f) for f in sorted(d.glob("*.flac"))]
        return planmod.Proposal(source_dir=str(d), files=files, status="identified", tier="exact",
                                provider="musicbrainz", release_id="mb-b", confidence=99.0, margin=30.0,
                                targets=[{"album": ["Album"], "albumartist": ["Band B"], "artist": ["Band B"],
                                          "title": [f"T{i}"], "tracknumber": [str(i + 1)],
                                          "musicbrainz_albumid": ["mb-b"]} for i in range(len(files))])

    def test_HLD1_a_destination_missing_still_blocks_a_move(self):
        d = self.folder()
        prof = self.engine(te.FakeHttp(), operation="move", destination=str(self.tmp / "unmounted" / "lib")).profile
        a = planmod.build([self.prop(d)], prof, "job", extra_roots=[self.lib])["albums"][0]
        self.assertEqual(a["status"], "blocked", a["notes"])
        self.assertTrue(any("is not available (unmounted?)" in c for c in a["conflicts"]), a["conflicts"])
        self.assertFalse(any("(HLD-1)" in n for n in a["notes"]), a["notes"])

    def test_HLD1_a_linked_track_still_blocks(self):
        # (a link is never written through - tagging it in place would: no filing conflict)
        d = self.folder()
        real = self.tmp / "elsewhere"
        real.mkdir()
        f = sorted(d.glob("*.flac"))[0]
        os.replace(f, real / f.name)
        os.symlink(real / f.name, f)
        dest = self.tmp / "filed"
        dest.mkdir()
        prof = self.engine(te.FakeHttp(), operation="move", destination=str(dest)).profile
        a = planmod.build([self.prop(d)], prof, "job", extra_roots=[self.lib])["albums"][0]
        self.assertEqual(a["status"], "blocked", a["notes"])
        self.assertTrue(any("is a symbolic link" in c for c in a["conflicts"]), a["conflicts"])

    def test_HLD1_which_conflicts_are_filing_only(self):
        filing = ["01.flac and 01.flac would be filed as one 01.flac: versions of a disc are never put in one "
                  "folder; held for review (MED-22c)",
                  "Disc 01: two layers (media) of one disc would share this folder; held for review (MED-22c)",
                  "the album folders of this release would be filed into different album folders; held for review "
                  "(DSC-11)",
                  "the versions in /x are split together or not at all: two versions would go to the same folder",
                  "the album's folders are too long for Windows' path length and could not be shortened alike"]
        for c in filing:
            self.assertTrue(planmod._filing_only([c]), c)
        for c in ("destination /mnt/lib is not available (unmounted?); ...", "a tagger script failed on 01.flac: x",
                  "the plugin p failed while this album's files were named and is switched off; ...",
                  "held for review: the lossless files look converted from lossy (x)",
                  "01.flac is a symbolic link (to /y): TagMender does not move or write through links"):
            self.assertFalse(planmod._filing_only([c]), c)
            self.assertFalse(planmod._filing_only(filing + [c]), c)
        self.assertFalse(planmod._filing_only([]))
        self.assertEqual(planmod._filing_why(filing[1:3]),
                         "Disc 01: two layers (media) of one disc would share this folder (MED-22c); the album "
                         "folders of this release would be filed into different album folders (DSC-11)")


if __name__ == "__main__":
    import unittest
    unittest.main()
