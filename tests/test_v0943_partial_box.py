# SET-1 / DSC-12 (docs/MATCHING_RULES.md), the owner's requirement of 2026-12-06: PARTIAL BOX SETS.
# Discs 2 and 4 of a 5-disc box dropped together are discs 2/5 and 4/5 of THAT box - one album,
# filed into the box's own album folder (Disc 02, Disc 04). Discs arriving later, alone or together,
# are each their disc of the same box, filed into that same folder beside the others - never a
# second album folder. A disc of a release that no release of its own holds is the box's whatever
# how many of the box's discs are missing. Synthetic audio (ffmpeg), mocked MusicBrainz, a
# synthetic release index.
import os as _prf_os  # noqa: E402


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import subprocess  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs and Picard.ini first)
from test_version_folders import SetHttp, release  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402
import engine  # noqa: E402
import executor  # noqa: E402
import plan as pl  # noqa: E402
import release_index as ri  # noqa: E402
import tagio  # noqa: E402

N = 5
WORDS = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel", "India", "Juliet",
         "Kilo", "Lima", "Mike", "November", "Oscar"]
TITLES = {d: WORDS[3 * (d - 1):3 * d] for d in range(1, N + 1)}
LENS = {d: [11000 + 1000 * d, 23000 + 1700 * d, 37000 + 2300 * d] for d in range(1, N + 1)}
BOX = "The Box"


def medium(pos):
    return {"format": "CD", "position": pos, "track-count": 3, "tracks": [
        {"id": f"box-{pos}-{i}", "position": i + 1, "number": str(i + 1), "title": t, "length": ms,
         "recording": {"id": f"r-{t}", "title": t, "isrcs": [f"USBOX170{pos}{i}"]}}
        for i, (t, ms) in enumerate(zip(TITLES[pos], LENS[pos]))]}


def the_box(gid):
    r = release(gid, [medium(n) for n in range(1, N + 1)], barcode="4547366123456", catno="BOX 5")
    r["title"] = BOX
    return r


class PartialBox(te.Base):
    def setUp(self):
        super().setUp()
        engine._INDEX_CONN.__dict__.clear()
        d = FakeDump(seed=3)
        self.gid = d.add_release(BOX, [{"lengths": LENS[n]} for n in range(1, N + 1)])[1]
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.default_index_path().unlink(missing_ok=True)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        self.dest = self.tmp / "library"
        self.dest.mkdir()

    def tearDown(self):
        engine._INDEX_CONN.__dict__.clear()
        super().tearDown()

    def disc(self, top, n):
        """Disc N of the box ripped into TOP: tagged with the box's title, its ISRCs, no disc tag."""
        top.mkdir(parents=True, exist_ok=True)
        for i, (t, ms) in enumerate(zip(TITLES[n], LENS[n])):
            meta = {"title": t, "album": BOX, "albumartist": "Billy Joel", "artist": "Billy Joel",
                    "track": str(i + 1), "BARCODE": "4547366123456", "ISRC": f"USBOX170{n}{i}"}
            args = sum((["-metadata", f"{k}={v}"] for k, v in meta.items()), [])
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={300 + 40 * i + 90 * n}:duration={ms / 1000}", "-ar", "44100",
                            *args, str(top / f"{i + 1:02d} {t}.flac"), "-y"], check=True)
        return top

    def run_plan(self, top):
        eng = self.engine(SetHttp(mb=[the_box(self.gid)]), operation="move", destination=str(self.dest),
                          naming={"preset": "tagmender", "template": ""})
        plan = eng.plan(top)
        self.assertFalse([a for a in plan["albums"] if a.get("held")], pl.preview(plan))
        res = executor.Executor(plan).run()
        self.assertEqual([r["status"] for r in res["albums"]], ["done"] * len(plan["albums"]), pl.preview(plan))
        return plan

    def albums_filed(self):
        """{album folder (relative): {(disc, total) of its files}}"""
        out = {}
        for f in self.dest.rglob("*.flac"):
            d = f.parent.parent if f.parent.name.startswith("Disc ") else f.parent
            t = tagio.read(str(f))
            out.setdefault(str(d.relative_to(self.dest)), set()).add(
                ((t.get("discnumber") or [""])[0], (t.get("totaldiscs") or [""])[0], (t.get("album") or [""])[0]))
        return out

    def test_SET1_discs_two_and_four_then_one_then_three_and_five_fill_one_box(self):
        first = self.lib / "Inbox" / "Box bits"
        self.disc(first / "two", 2)
        self.disc(first / "four", 4)
        plan = self.run_plan(first)
        self.assertEqual(len([a for a in plan["albums"] if a.get("files")]), 1, pl.preview(plan))
        got = self.albums_filed()
        self.assertEqual(len(got), 1, got)
        home = next(iter(got))
        self.assertEqual(got[home], {("2", "5", BOX), ("4", "5", BOX)})
        self.assertEqual(sorted(p.name for p in (self.dest / home).iterdir() if p.is_dir()), ["Disc 02", "Disc 04"])

        self.run_plan(self.disc(self.lib / "Later" / "one", 1))
        got = self.albums_filed()
        self.assertEqual(list(got), [home], got)
        self.assertEqual(got[home], {("1", "5", BOX), ("2", "5", BOX), ("4", "5", BOX)})

        last = self.lib / "Last"
        self.disc(last / "three", 3)
        self.disc(last / "five", 5)
        self.run_plan(last)
        got = self.albums_filed()
        self.assertEqual(list(got), [home], got)
        self.assertEqual(got[home], {(str(n), "5", BOX) for n in range(1, N + 1)})
        self.assertEqual(sorted(p.name for p in (self.dest / home).iterdir() if p.is_dir()),
                         [f"Disc 0{n}" for n in range(1, N + 1)])

    def test_SET1_some_discs_of_a_box_each_an_album_of_its_own_are_not_the_box(self):
        # (discs 2 and 4 of 5 that are also albums of their own - an "Original Album Series": the
        # albums they are, unless the folders or tags say they are the box's)
        d = FakeDump(seed=4)
        d.add_release(BOX, [{"lengths": LENS[n]} for n in range(1, N + 1)])
        d.add_release("Two", [{"lengths": LENS[2]}])
        d.add_release("Four", [{"lengths": LENS[4]}])
        dump = self.tmp / "dump2.tar.bz2"
        d.write(dump)
        engine._INDEX_CONN.__dict__.clear()
        ri.default_index_path().unlink(missing_ok=True)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        first = self.lib / "Inbox" / "Box bits"
        self.disc(first / "two", 2)
        self.disc(first / "four", 4)
        eng = self.engine(SetHttp(mb=[]))
        self.assertFalse(any(g.set_shape == "index" for g in eng.albums_in(first)))


if __name__ == "__main__":
    unittest.main()
