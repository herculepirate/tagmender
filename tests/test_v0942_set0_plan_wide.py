"""SET-0, the plan-wide check (docs/ARCHITECTURE_V2.md 3.5; plan._sets_split), 2026-12-06: after a
plan is made, before anything is executed, albums that belong together - one folder planned as
several albums, one parent's disc folders ("CD1", "CD2"; "Album (Disc 1)", "Album (Disc 2)"),
sibling folders tagged as one album, folders one release of the index holds - are filed into one
album folder or all stay where they are; one album is never filed into two album folders; an album
some discs only of a release of more never leaves music of its own folder behind; and in a folder
not its albums' artist's, an album no proof files never leaves a sibling the plan could not
identify. Names and tags are a prior: two albums each proven its own release are what they are.
Found by tools/run_gen_benchmark.py (no album named): 759 files of 22 sets filed partly - a disc
identified as its own album filed out of its unidentified box, a 19-disc box of singles one disc
filed, one album filed as "... (Disc 1)" and "... (Disc 2)".

    python3 -m unittest tests.test_v0942_set0_plan_wide
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import plan  # noqa: E402


def setUpModule():          # (names and tags only: no release index here)
    os.environ["TAGMENDER_NO_RELEASE_INDEX"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_NO_RELEASE_INDEX", None)

DEST = "/library"


def prop(src, files, status="identified", tier="exact", rid="", album="", artist="Band J", total=0, disc=1):
    targets = []
    if status == "identified":
        for _f in files:
            t = {"albumartist": [artist], "artist": [artist], "album": [album or "X"], "discnumber": [str(disc)]}
            if rid:
                t["musicbrainz_albumid"] = [rid]
            if total:
                t["totaldiscs"] = [str(total)]
            targets.append(t)
    return plan.Proposal(source_dir=str(src), files=[str(f) for f in files], targets=targets, status=status,
                         tier=tier if status == "identified" else "unresolved", release_id=rid)


def entry(files, to=None):
    """A plan entry: FILES moved into album folder TO (None: they stay)."""
    out = []
    for f in files:
        f = str(f)
        out.append({"src": f, "dst": f"{DEST}/{to}/{Path(f).name}" if to else f, "op": "move" if to else "none"})
    return {"files": out}


class PlanWide(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="set0-wide-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def folder(self, *parts, n=3):
        d = self.tmp.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        files = []
        for i in range(n):
            f = d / f"{i + 1:02d}.flac"
            f.write_bytes(b"")
            files.append(f)
        return d, files

    def split(self, pairs):
        return plan._sets_split([e for _p, e in pairs], [p for p, _e in pairs])

    def test_SET0_disc_folders_one_filed_one_not_none_filed(self):
        d1, f1 = self.folder("Stuff", "CD1")
        d2, f2 = self.folder("Stuff", "CD2")
        got = self.split([(prop(d1, f1, tier="album_only", album="Own One"), entry(f1, "Own One")),
                          (prop(d2, f2, status="unresolved"), entry(f2))])
        self.assertEqual(set(got), {0, 1})

    def test_SET0_disc_folders_filed_into_one_album_folder_are_fine(self):
        d1, f1 = self.folder("Stuff", "CD1")
        d2, f2 = self.folder("Stuff", "CD2")
        got = self.split([(prop(d1, f1, tier="album_only"), entry(f1, "Set")),
                          (prop(d2, f2, tier="album_only"), entry(f2, "Set"))])
        self.assertEqual(got, {})

    def test_SET0_one_folder_planned_as_two_albums_one_staying(self):
        top, _ = self.folder("Band J", n=0)
        _d1, f1 = self.folder("Band J", "1")
        _d2, f2 = self.folder("Band J", "2")
        got = self.split([(prop(top, f1, tier="partial"), entry(f1)),
                          (prop(top, f2, tier="album_only"), entry(f2, "Greatest Hits"))])
        self.assertEqual(set(got), {0, 1})

    def test_SET0_two_proven_releases_of_one_folder_are_what_they_are(self):
        # (a set's bonus disc of another release, both proven: filed apart, as DSC-10 has them)
        top, _ = self.folder("Band J", "Legacy", n=0)
        _d1, f1 = self.folder("Band J", "Legacy", "Disc 1")
        _d2, f2 = self.folder("Band J", "Legacy", "Bonus")
        got = self.split([(prop(top, f1, rid="mb-legacy", album="Legacy"), entry(f1, "Legacy")),
                          (prop(top, f2, rid="mb-bonus", album="Legacy"), entry(f2, "Bonus"))])
        self.assertEqual(got, {})

    def test_SET0_one_album_never_into_two_album_folders(self):
        d, f = self.folder("Stuff", "Hits")
        e = entry(f[:2], "Hits (Disc 1)")
        e["files"] += entry(f[2:], "Hits (Disc 2)")["files"]
        for k, fe in enumerate(e["files"]):              # (each disc keeping an album title of its own)
            fe["changes"] = {"album": [f"Hits (Disc {1 if k < 2 else 2})"]}
        self.assertEqual(set(self.split([(prop(d, f, tier="album_only"), e)])), {0})

    def test_SET0_disc_numbered_siblings_by_their_stem(self):
        d1, f1 = self.folder("Stuff", "Big Hits (Disc 1)")
        d2, f2 = self.folder("Stuff", "Big Hits (Disc 2)")
        got = self.split([(prop(d1, f1, rid="mb-a", album="A"), entry(f1, "A")),
                          (prop(d2, f2, status="unresolved"), entry(f2))])
        self.assertEqual(set(got), {0, 1})

    def test_SET0_an_unproven_album_never_leaves_an_unidentified_sibling_of_a_named_set(self):
        d1, f1 = self.folder("Band K", "Band K - The Box", "Alpha")
        d2, f2 = self.folder("Band K", "Band K - The Box", "Beta")
        got = self.split([(prop(d1, f1, tier="album_only", album="Alpha"), entry(f1, "Alpha")),
                          (prop(d2, f2, status="unresolved"), entry(f2))])
        self.assertEqual(set(got), {0, 1})

    def test_SET0_an_inbox_of_unrelated_albums_files_each_on_its_own_merits(self):
        # (one album known, one proven, one unidentified, one known: four artists, no set said)
        dq, fq = self.folder("New folder", "Band Q - Greatest Hits")
        da, fa = self.folder("New folder", "Band A - Gold")
        du, fu = self.folder("New folder", "unknown")
        dp, fp = self.folder("New folder", "Band P - Hits")
        got = self.split([(prop(dq, fq, tier="album_only", album="Greatest Hits", artist="Band Q"), entry(fq, "Q")),
                          (prop(da, fa, rid="mb-gold", album="Gold", artist="Band A"), entry(fa, "A")),
                          (prop(du, fu, status="unresolved"), entry(fu)),
                          (prop(dp, fp, tier="album_only", album="Greatest Hits", artist="Band P"), entry(fp, "P"))])
        self.assertEqual(got, {})

    def test_SET0_one_album_title_and_artist_tagged_on_both_folders(self):
        import tagio
        d1, f1 = self.folder("New folder", "Fest")
        d2, f2 = self.folder("New folder", "Panique")
        with mock.patch.object(plan, "_first_album_tag", lambda p: "fest + panique"), \
                mock.patch.object(plan, "_own_artist_tag", lambda p: "Band M"):
            got = self.split([(prop(d1, f1, tier="album_only"), entry(f1, "Fest")),
                              (prop(d2, f2, status="unresolved"), entry(f2))])
        self.assertEqual(set(got), {0, 1})

    def test_SET0_loose_tracks_of_two_albums_in_one_folder(self):
        d, f = self.folder("Downloads", n=6)
        got = self.split([(prop(d, f[:3], rid="mb-one", album="One"), entry(f[:3], "One")),
                          (prop(d, f[3:], status="unresolved"), entry(f[3:]))])
        self.assertEqual(got, {})

    def test_SET0_the_namings_own_disc_folders_beside_each_other_are_one_album(self):
        d, f = self.folder("Stuff", "Hits")
        e = entry(f[:2], "Hits CD1")
        e["files"] += entry(f[2:], "Hits CD2")["files"]
        for fe in e["files"]:
            fe["changes"] = {"album": ["Hits"]}
        self.assertEqual(self.split([(prop(d, f, tier="album_only"), e)]), {})

    def test_SET0_a_proven_album_is_filed_beside_an_unidentified_one(self):
        d1, f1 = self.folder("New folder", "Alpha")
        d2, f2 = self.folder("New folder", "Beta")
        got = self.split([(prop(d1, f1, rid="mb-alpha", album="Alpha"), entry(f1, "Alpha")),
                          (prop(d2, f2, status="unresolved"), entry(f2))])
        self.assertEqual(got, {})

    def test_SET0_an_artists_folder_holds_albums_not_a_set(self):
        d1, f1 = self.folder("Band J", "1999 - Alpha")
        d2, f2 = self.folder("Band J", "2001 - Beta")
        got = self.split([(prop(d1, f1, tier="album_only", album="Alpha"), entry(f1, "Alpha")),
                          (prop(d2, f2, status="unresolved"), entry(f2))])
        self.assertEqual(got, {})

    def test_SET0_some_discs_never_leave_their_own_folders_music(self):
        top, _ = self.folder("Box", n=0)
        _d1, f1 = self.folder("Box", "One")
        _d2, f2 = self.folder("Box", "Two")
        d3, f3 = self.folder("Box", "Three")
        got = self.split([(prop(top, f1 + f2, rid="mb-two-of-three", total=3), entry(f1 + f2, "Two of Three")),
                          (prop(d3, f3, status="unresolved"), entry(f3))])
        self.assertIn(0, got)

    def test_SET0_numbered_disc_folders_with_one_missing(self):
        # ("01" .. "35" with "25" missing: still one set's discs, a disc proven its own album or not)
        d1, f1 = self.folder("Stuff", "01")
        d3, f3 = self.folder("Stuff", "03")
        got = self.split([(prop(d1, f1, rid="mb-own", album="Own"), entry(f1, "Own")),
                          (prop(d3, f3, status="unresolved"), entry(f3))])
        self.assertEqual(set(got), {0, 1})

    def test_SET0_a_joined_set_never_leaves_an_unidentified_sibling(self):
        top, _ = self.folder("2007 - The Box", n=0)
        _d1, f1 = self.folder("2007 - The Box", "Alpha")
        _d2, f2 = self.folder("2007 - The Box", "Beta")
        d3, f3 = self.folder("2007 - The Box", "Gamma")
        joined = prop(top, f1 + f2, rid="mb-pair", total=2)
        joined.set_members = [object(), object()]
        got = self.split([(joined, entry(f1 + f2, "Pair")), (prop(d3, f3, status="unresolved"), entry(f3))])
        self.assertIn(0, got)

    def test_SET0_nothing_filed_nothing_split(self):
        d1, f1 = self.folder("Stuff", "CD1")
        d2, f2 = self.folder("Stuff", "CD2")
        self.assertEqual(self.split([(prop(d1, f1, status="unresolved"), entry(f1)),
                                     (prop(d2, f2, status="unresolved"), entry(f2))]), {})


if __name__ == "__main__":
    unittest.main()
