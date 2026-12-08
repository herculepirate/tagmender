"""Wave D part 2, box accuracy (2026-12-07; ARCHITECTURE_V2 3.6b, decisions 14-28).
SET-2: some discs of a box - one disc alone in a neutral folder, discs 2 and 4 of 5 - whose every disc
matches a medium of one release track for track (IDX-1's content look-up), no other album's release
holding them and not every disc an album of its own, are those discs of that box (tagged as discs
N of M, album = the box). A rival release of another album, or a disc that is an album of its own,
leaves them as they were (a wrong album is worse than none).
Synthetic albums, mocked providers, a FakeDump index."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402

WORDS = ("Alpha", "Beta", "Gamma", "Delta", "Omega")
# (five discs of eight tracks, s: each disc its own, 9 s apart track for track)
BOX8 = [tuple(41 + 9 * k + 17 * i for i in range(8)) for k in range(5)]
# (discs of a rival release beside the box's: it holds more discs than the box, so the box ranks first)
FILLER = [(300 + 11 * k, 420 + 11 * k, 540 + 11 * k) for k in range(5)]


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def box_release(gid, title="Gathered", media=BOX8):
    return t10.release(gid, title, WORDS[:len(media)], barcode="",
                       lens={n: [s * 1000 for s in m] for n, m in enumerate(media)})


def _disc_of(t):
    return (str((t.get("discnumber") or [""])[0]).split("/")[0],
            str((t.get("totaldiscs") or t.get("disctotal") or [""])[0]))


class SET2Base(IDXBase):
    def untagged_disc(self, folder, k):
        for i, s in enumerate(BOX8[k]):
            flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i)
        return folder

    def plan(self, ks, others=(), flat=True):
        """Discs KS (0-based) of BOX8 untagged in "Stuff/rip" (one disc: its files there; several: a
        folder "CD n" each); OTHERS: more index releases [(title, media)]."""
        top = self.lib / "Stuff" / "rip"
        for k in ks:
            self.untagged_disc(top if len(ks) == 1 and flat else top / f"CD {k + 1}", k)
        gid, *rest = self.build([("Gathered", BOX8)] + list(others))
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid)]))
        return top, gid, rest, eng.proposals(self.lib)


class SET2LoneDisc(SET2Base):
    def test_SET2_one_disc_of_a_box_alone_is_that_disc_of_the_box(self):
        top, gid, _rest, props = self.plan([2])
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.source_dir), ("identified", gid, str(top)), (p.reason, p.why))
        self.assertEqual(len(p.files), 8)
        self.assertEqual({_disc_of(t) for t in p.targets}, {("3", "5")})
        self.assertEqual({(t.get("album") or [""])[0] for t in p.targets}, {"Gathered"})
        self.assertTrue(any("IDX-1" in n for n in p.notes), p.notes)

    def test_SET2_a_rival_release_of_another_album_holding_the_disc_takes_nothing(self):
        # (disc 3's lengths are also disc 1 of another album's six-disc release: which box is unknown)
        _top, gid, (other,), props = self.plan([2], [("Elsewhere", [BOX8[2]] + FILLER)])
        self.assertFalse(any(p.status == "identified" and p.release_id in (gid, other) for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])

    def test_SET2_a_disc_that_is_an_album_of_its_own_is_never_taken_for_the_box(self):
        # (disc 3's lengths are a one-disc release too: its own album, more often than a box's disc alone)
        _top, gid, _rest, props = self.plan([2], [("Gamma", [BOX8[2]])])
        self.assertFalse(any(p.status == "identified" and p.release_id == gid for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])


class SET2PartialBox(SET2Base):
    def test_SET2_discs_2_and_4_of_five_are_those_discs_of_the_box(self):
        top, gid, _rest, props = self.plan([1, 3])
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id), ("identified", gid), (p.reason, p.why))
        self.assertEqual(len(p.files), 16)
        by = {Path(f).parent.name: _disc_of(t) for f, t in zip(p.files, p.targets)}
        self.assertEqual(by, {"CD 2": ("2", "5"), "CD 4": ("4", "5")})

    def test_SET2_a_partial_box_with_a_rival_album_holding_both_discs_takes_nothing(self):
        _top, gid, (other,), props = self.plan([1, 3], [("Elsewhere", [BOX8[1], BOX8[3]] + FILLER)])
        self.assertFalse(any(p.status == "identified" and p.release_id in (gid, other) for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])


class SET2WrittenDisc(SET2Base):
    """Review of SET-2 (S1, 2026-12-07): the disc the index proved is the disc written, wherever the
    files sit and whatever disc numbers the owner's own tags carry - or nothing is written."""

    def test_SET2_one_disc_in_a_sub_folder_is_written_as_the_box_disc_it_is(self):
        top = self.lib / "Stuff" / "rip"
        self.untagged_disc(top / "CD 1", 2)            # (box disc 3, in a folder named as disc 1)
        gid, = self.build([("Gathered", BOX8)])
        props = self.engine(t10.DiscHttp(mb=[box_release(gid)])).proposals(self.lib)
        got = [p for p in props if p.status == "identified" and p.release_id == gid]
        for p in got:
            self.assertEqual({_disc_of(t) for t in p.targets}, {("3", "5")}, p.reason)
            self.assertEqual({(t.get("title") or [""])[0].split()[0] for t in p.targets}, {WORDS[2]})
        self.assertEqual(len(got), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])

    def test_SET2_discs_tagged_with_the_owners_own_numbers_in_one_folder_never_take_those_numbers(self):
        # (box discs 2 and 4 in one folder, the owner's tags numbering them discs 1 and 2: never box
        # discs 1 and 2's titles on them)
        top = self.lib / "Stuff" / "rip"
        for own, k in ((1, 1), (2, 3)):
            for i, s in enumerate(BOX8[k]):
                flac(top, f"{'ab'[own - 1]}{i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i,
                     discnumber=str(own), tracknumber=str(i + 1))
        gid, = self.build([("Gathered", BOX8)])
        props = self.engine(t10.DiscHttp(mb=[box_release(gid)])).proposals(self.lib)
        want = {"a": (("2", "5"), WORDS[1]), "b": (("4", "5"), WORDS[3])}
        for p in props:
            if p.status != "identified" or not p.release_id:
                continue
            for f, t in zip(p.files, p.targets):
                disc, word = want[Path(f).name[0]]
                self.assertEqual((_disc_of(t), (t.get("title") or [""])[0].split()[0]), (disc, word), f)


class SET2SetOfUntaggedFolders(SET2Base):
    """Review of SET-2 (S2, c0100): two untagged sibling folders, "Track 01.flac" .., discs 1 and 2 of
    a four-disc release - SET-1 joins them as one album on the first run (each file numbered by the
    place the index proved), not each folder alone, and the plan of its own output is the same."""

    def test_SET2_untagged_sibling_folders_are_one_album_on_the_first_run_and_again(self):
        import executor
        import plan as pl
        top = self.lib / "Stuff"
        for k in (0, 1):
            self.untagged_disc(top / f"GatheredDisc{k + 1}", k)
        gid, = self.build([("Gathered", BOX8[:4])])

        def run():
            eng = self.engine(t10.DiscHttp(mb=[box_release(gid, media=BOX8[:4])]))
            return eng, [p for p in eng.proposals(self.lib) if p.files]

        eng, props = run()
        self.assertEqual([(p.status, p.release_id, len(p.files)) for p in props], [("identified", gid, 16)],
                         [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        by = {(Path(f).parent.name, Path(f).name): _disc_of(t) + ((t.get("tracknumber") or [""])[0],)
              for f, t in zip(props[0].files, props[0].targets)}
        self.assertEqual(by[("GatheredDisc2", "Track 03.flac")], ("2", "4", "3"))
        plan = pl.build(props, eng.profile)
        executor.Executor(plan).run()
        eng, again = run()
        self.assertEqual([(p.status, p.release_id, len(p.files)) for p in again], [("identified", gid, 16)],
                         [(p.source_dir, p.status, p.release_id, p.reason) for p in again])
        changes = [fe["changes"] for a in pl.build(again, eng.profile)["albums"] for fe in a["files"]]
        self.assertEqual(changes, [{}] * len(changes), "re-planned, the set writes nothing")


if __name__ == "__main__":
    unittest.main()
