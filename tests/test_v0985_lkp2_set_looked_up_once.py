# 0.9.85 LKP-2 (docs/MATCHING_RULES.md): a box set whose album folders SET-1 joins into one release
# ("Miles Davis/TheCompleteColumbiaAlbumCollection", 52 album folders, 70 discs) was looked up once per
# album folder. A look-up of one folder's album reads its sibling folders too (Engine.proposals: a
# set's album is looked up with its siblings), so each of the 52 rows' look-ups worked the whole set
# out again - its artwork, its level and the plan of its 418 files, 25 to 45 s each, the joined row
# replaced each time - and the other 51 rows, listed with no files of their own, stayed in the list
# Waiting… / Looking up… until their own turn came (2026-12-10: 937 "timing" lines in 12 minutes, the
# look-up a half-hour's work). Now a look-up of the set works it out once: an album of the look-up
# that a look-up of another already reached is given that album's answer, and the joined album
# takes the listed rows of its folders at once. Synthetic files, a synthetic release index, mocked
# MusicBrainz.
import os as _prf_os


def setUpModule():   # PRF-1: this file's fixtures carry no evidence of a copy - its picks tested
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"   # as exact (pre-PRF-1); its own tests only


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gui as tg  # noqa: E402  (sets the isolated config, offscreen Qt)
import test_engine as te  # noqa: E402
from test_gui import wait  # noqa: E402
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_release_index import FakeDump, _quiet  # noqa: E402
from test_v0984_dsc12_held_by_sibling import drop_index, forget_index  # noqa: E402
import engine  # noqa: E402
import profiles as pf  # noqa: E402
import release_index as ri  # noqa: E402

ARTIST = t10.ARTIST
BOX = "1999 - The Collection"
LENS = [(61, 122, 183), (74, 135, 196), (87, 148, 209), (99, 161, 222)]
WORDS = ("Alpha", "Beta", "Gamma", "Delta")
MEMBERS = ["01 - Alpha (1970)", "02 - Middle (1971)", "03 - Delta (1972)"]
OTHER = "2001 - Other"


class CloningDiscHttp(t10.DiscHttp):
    """DiscHttp plan_each may clone: several albums looked up at once (LKP-1's workers)."""
    def thread_clone(self):
        return self

    def close_clone(self):
        pass


def write_box(lib):
    """ARTIST/BOX: three album folders, the second of two discs, together the four discs of one
    release (SET-1); ARTIST/OTHER beside it, an album of its own. Returns the box's folder."""
    top = lib / ARTIST / BOX
    t10.disc(top, MEMBERS[0], "Alpha", "Alpha 0", lens=LENS[0], freq=300)
    t10.disc(top / MEMBERS[1], "Disc 1", "Middle", "Beta 0", lens=LENS[1], freq=500)
    t10.disc(top / MEMBERS[1], "Disc 2", "Middle", "Gamma 0", lens=LENS[2], freq=700)
    t10.disc(top, MEMBERS[2], "Delta", "Delta 0", lens=LENS[3], freq=900)
    t10.disc(lib / ARTIST, OTHER, "Other", "Other 0", lens=(45, 95, 145), freq=1100)
    return top


def build_index(tmp):
    """The release index holding the four-disc release: its MusicBrainz ID."""
    d = FakeDump(seed=7)
    _rid, gid = d.add_release("The Collection", [{"lengths": [s * 1000 for s in m]} for m in LENS])
    dump = Path(tmp) / "dump.tar.bz2"
    d.write(dump)
    forget_index()
    ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
    forget_index()
    return gid


def mb_release(gid):
    return t10.release(gid, "The Collection", WORDS, disc_titles=WORDS,
                       lens={n: [s * 1000 for s in m] for n, m in enumerate(LENS)})


class Spies:
    """Engine.proposals counted by the albums asked (their folders' names), and Engine.apply_level by
    the album it levels, on every thread."""
    def __init__(self, t):
        self.asked, self.levelled, self.lock = [], [], threading.Lock()
        rp, rl = engine.Engine.proposals, engine.Engine.apply_level

        def proposals(e, path, *a, **k):
            with self.lock:
                self.asked.append(tuple(sorted(Path(x.split("|", 1)[0]).name for x in (k.get("only") or ()))))
            return rp(e, path, *a, **k)

        def apply_level(e, p, *a, **k):
            with self.lock:
                self.levelled.append(Path(str(p.source_dir)).name)
            return rl(e, p, *a, **k)
        for name, fn in (("proposals", proposals), ("apply_level", apply_level)):
            p = mock.patch.object(engine.Engine, name, fn)
            p.start()
            t.addCleanup(p.stop)

    def of_box(self):
        """The look-ups of the box's albums (each a tuple of the folders asked)."""
        return [a for a in self.asked if set(a) & set(MEMBERS)]


class PlanEach(te.Base):
    """engine.Engine.plan_each of the box's three albums and the album beside it."""
    def setUp(self):
        super().setUp()
        self.addCleanup(drop_index)
        self.top = write_box(self.lib)
        self.gid = build_index(self.tmp)

    def keys(self, eng):
        listed = eng.listing(str(self.lib / ARTIST))["albums"]
        by = {Path(a["source_dir"]).name: a["key"] for a in listed}
        return [by[n] for n in MEMBERS + [OTHER]]

    def run_each(self, http, workers=1):
        eng = self.engine(http)
        keys = self.keys(eng)
        eng.lookup_workers = workers
        spies = Spies(self)
        emits = []
        eng.plan_each(str(self.lib / ARTIST), keys, lambda k, plan: emits.append((k, plan)))
        return keys, emits, spies

    def check(self, keys, emits):
        first = {}
        for k, plan in emits:
            first.setdefault(k, plan)
        self.assertEqual(set(first), set(keys))
        joined = [a for a in first[keys[0]]["albums"] if a.get("files")]
        self.assertEqual([(a["source_dir"], a["status"], len(a["files"])) for a in joined],
                         [(str(self.top), "ready", 12)])
        for k in keys[1:3]:                     # (the box's other albums: in the joined one, no row of their own)
            got = [(a["source_dir"], a.get("key")) for a in first[k]["albums"] if a.get("files")]
            # (an album taken by a worker while another works the set out: given the set as found)
            self.assertIn(got, ([], [(str(self.top), keys[0])]), k)
        self.assertEqual([a for a in first[keys[2]]["albums"] if a.get("files")], [])    # (never looked up)
        # (the plan of them all, last: one album of the box, under its first folder's key)
        last = {}
        for k, plan in emits:
            last[k] = plan
        held = [(k, len(a["files"])) for k, plan in last.items() for a in plan["albums"] if a.get("files")
                and a["source_dir"] == str(self.top)]
        self.assertEqual(held, [(keys[0], 12)])

    def test_LKP2_set_looked_up_once_in_turn(self):
        """One worker: the box is looked up by its first album's look-up only, levelled once; the
        album beside it by its own."""
        keys, emits, spies = self.run_each(t10.DiscHttp(mb=[mb_release(self.gid)]))
        self.assertEqual(spies.of_box(), [(MEMBERS[0],)])
        self.assertEqual(spies.levelled.count(BOX), 1, spies.levelled)
        self.assertIn((OTHER,), spies.asked)
        self.check(keys, emits)

    def test_LKP2_set_looked_up_once_at_once(self):
        """Two workers: the albums taken at the same time are looked up (the set worked out once
        between them: SharedSets), never the third - its answer is theirs."""
        keys, emits, spies = self.run_each(CloningDiscHttp(mb=[mb_release(self.gid)]), workers=2)
        box = spies.of_box()
        self.assertLessEqual(len(box), 2, box)
        self.assertNotIn((MEMBERS[2],), box)
        self.assertLessEqual(spies.levelled.count(BOX), 2, spies.levelled)
        self.check(keys, emits)


class CancelledBehindAWholerReach(te.Base):
    """LKP-2 with two workers and a Cancel: the album taken first is looked up with only part of
    its siblings (Cancel stops Engine.proposals at its next album) while the other worker's
    look-up, done first, reached them all and took their keys with its answer. The plan of them
    all keeps every album a look-up found: none listed as found is given no album at the end."""
    NAMES = ("01 - A", "02 - B", "03 - C", "04 - D")

    def test_LKP2_cancel_partial_reach_keeps_the_albums_another_reach_found(self):
        import plan as planmod
        for n in self.NAMES:
            self.album("Artist", n, n=1, folder=n)
        eng = self.engine(CloningDiscHttp(mb=[]))
        eng.lookup_workers = 2
        listed = eng.listing(str(self.lib / "Artist"))["albums"]
        key = {Path(a["source_dir"]).name: a["key"] for a in listed}
        keys = [key[n] for n in self.NAMES]
        d_given, stop = threading.Event(), threading.Event()

        def prop(n):
            k = key[n]
            q = planmod.Proposal(source_dir=k.split("|")[0], files=k.split("|")[1:], status="unresolved",
                                 reason="x")
            q.group_key = k
            return q

        def proposals(e, path, progress=None, cancel=None, only=None, **_k):
            k = next(iter(only))
            if k == key["01 - A"]:                  # (stopped by Cancel after A and B: C is next)
                d_given.wait(30)
                stop.set()
                e.reached = {key["01 - A"], key["02 - B"]}
                return [prop("01 - A"), prop("02 - B")]
            e.reached = set(keys)                   # (B's look-up reached all four, A's still on)
            return [prop(n) for n in self.NAMES]
        emits = []

        def emit(k, plan):
            emits.append((k, plan))
            if k == key["04 - D"]:
                d_given.set()
        with mock.patch.object(engine.Engine, "proposals", proposals):
            eng.plan_each(str(self.lib / "Artist"), keys, emit, cancel=stop.is_set)
        last = {}
        for k, plan in emits:
            last[k] = plan
        self.assertEqual(set(last), set(keys))
        for n in self.NAMES:
            got = [a for a in last[key[n]]["albums"] if a.get("files")]
            self.assertEqual([Path(a["source_dir"]).name for a in got], [n], n)


@unittest.skipIf(tg.QApplication is None, "PySide6 not installed")
class LookedUpOnce(tg.Gui):
    cloning = False

    def setUp(self):
        super().setUp()
        import app_settings
        app_settings.set_value("add_folder", "list")
        self.addCleanup(drop_index)
        self.top = write_box(self.lib)
        self.gid = build_index(self.tmp)
        self.http = (CloningDiscHttp if self.cloning else t10.DiscHttp)(mb=[mb_release(self.gid)])
        pf.save(pf.from_dict({"name": "Here", "providers": {"web": {"enabled": False}},
                              "artwork": {"enabled": False}}))
        self.ov = self.win.pages["Overview"]
        self.ov.refresh_profiles()
        self.ov.profile.setCurrentText("Here")
        self.each = []
        real = engine.Engine.plan_each

        def spy(e, path, keys, *x, **k):
            self.each.append(sorted(Path(kk.split("|")[0]).name for kk in keys))
            return real(e, path, keys, *x, **k)
        p = mock.patch.object(engine.Engine, "plan_each", spy)
        p.start()
        self.addCleanup(p.stop)
        self.spies = Spies(self)

    # ---- helpers ----
    def rows(self):
        return sorted((Path(x["source_dir"]).name, x["status"], len(x["files"])) for x in self.ov.model.albums)

    def settle(self):
        self.assertTrue(wait(lambda: not self.ov.running and not self.ov.queue, self.app, timeout=90),
                        self.ov.summary.text())

    def listed(self):
        ov = self.ov
        ov.set_path(str(self.lib / ARTIST))
        self.assertTrue(wait(lambda: ov.plan is not None and not ov.running, self.app), ov.summary.text())
        self.assertEqual(sorted(Path(x["source_dir"]).name for x in ov.model.albums), sorted(MEMBERS + [OTHER]))

    def joined(self):
        """The box one row, ready, its 12 files; the album beside it a row of its own; nothing
        waiting, nothing queued."""
        rows = self.rows()
        self.assertEqual([r for r in rows if r[0] != OTHER], [(BOX, "ready", 12)], rows)
        self.assertEqual([r[0] for r in rows].count(OTHER), 1, rows)
        self.assertEqual(self.ov.queue, {})
        self.assertFalse([k for k, s in self.ov.states.items() if s in ("waiting", "looking")], self.ov.states)

    def looked_up_quietly(self):
        """Look Up of every row: one look-up, the box's albums looked up once."""
        self.ov.look_up("profile", list(self.ov.model.albums))
        self.settle()
        self.assertEqual(len(self.each), 1, self.each)

    # ---- must fail before LKP-2 ----
    def test_LKP2_box_looked_up_once_listed_rows_taken_at_once(self):
        """Every row asked: the box's albums are looked up once (its first album's look-up) and,
        the moment the joined album is found, it takes the listed rows of its folders - none waits."""
        self.listed()
        ov = self.ov
        seen = []
        real = type(ov).looked_up_one

        def watch(o, name, key, new, *a, **k):
            out = real(o, name, key, new, *a, **k)
            if any(x.get("source_dir") == str(self.top) for x in new.get("albums") or ()) and not seen:
                seen.append(self.rows())
            return out
        with mock.patch.object(type(ov), "looked_up_one", watch):
            self.looked_up_quietly()
        self.assertTrue(seen)
        self.assertEqual([r for r in seen[0] if r[0] in MEMBERS], [], seen[0])
        n = 2 if self.cloning else 1
        self.assertLessEqual(len(self.spies.of_box()), n, self.spies.asked)
        self.assertNotIn((MEMBERS[2],), self.spies.of_box())
        self.assertLessEqual(self.spies.levelled.count(BOX), n, self.spies.levelled)
        self.joined()

    def test_LKP2_second_look_up_asks_nothing(self):
        """Look Up of the box's row again (idempotent): already looked up the same way - nothing is
        looked up, nothing queued."""
        self.listed()
        self.looked_up_quietly()
        ov = self.ov
        box = next(x for x in ov.model.albums if x["source_dir"] == str(self.top))
        self.each.clear()
        with mock.patch.object(self.gui.sheets, "question", return_value=False) as asked:
            ov.look_up("profile", [box])
            self.settle()
        asked.assert_called_once()                        # ("already looked up": Look Up Again is yours)
        self.assertEqual(self.each, [])
        ov.look_up("profile", [box], queued=True)        # (as a queued look-up asks it: nothing)
        self.settle()
        self.assertEqual(self.each, [])
        self.joined()

    def test_LKP2_cancelled_after_the_box_is_found(self):
        """Cancel the moment the joined album is found: the box's listed rows went with it - no row
        of its folders is left listed (Waiting…), and nothing is looked up again after."""
        self.listed()
        ov = self.ov
        gate, at_emit = threading.Event(), threading.Event()
        real = engine.Engine.plan_each
        self.addCleanup(gate.set)

        def slow(e, path, keys, emit, *x, **k):
            def held(key, plan):
                out = emit(key, plan)
                if not at_emit.is_set() and any(a.get("source_dir") == str(self.top) for a in plan["albums"]):
                    at_emit.set()
                    gate.wait(30)
                return out
            return real(e, path, keys, held, *x, **k)
        with mock.patch.object(engine.Engine, "plan_each", slow):
            ov.look_up("profile", list(ov.model.albums))
            self.assertTrue(wait(lambda: at_emit.is_set() and any(
                x["source_dir"] == str(self.top) for x in ov.model.albums), self.app, timeout=90), self.rows())
            ov.cancel()
            gate.set()
            self.settle()
        rows = self.rows()
        self.assertIn((BOX, "ready", 12), rows)
        self.assertEqual([r for r in rows if r[0] in MEMBERS], [], rows)
        self.assertEqual(ov.queue, {})
        self.each.clear()
        wait(lambda: False, self.app, timeout=1)
        self.assertEqual(self.each, [])

    def test_LKP2_stale_answer_after_the_join(self):
        """An answer for a box's album arriving after the joined row took its place (a worker's,
        given the set as each of its albums' look-ups is; or its album's own, empty) changes nothing:
        one row of the box."""
        self.listed()
        ov = self.ov
        second = next(x["key"] for x in ov.model.albums if Path(x["source_dir"]).name == MEMBERS[1])
        self.looked_up_quietly()
        box = next(x for x in ov.model.albums if x["source_dir"] == str(self.top))
        import copy
        name = ov.planned_with[ov.album_key(box)]
        ov.looked_up_one(name, second, dict(ov.headers[name], albums=[copy.deepcopy(box)]))
        self.joined()
        ov.looked_up_one(name, second, dict(ov.headers[name], albums=[]))
        self.joined()


class LookedUpOnceAtOnce(LookedUpOnce):
    """The same with two look-up workers (the multi-worker path of plan_each)."""
    cloning = True

    def setUp(self):
        p = mock.patch.object(engine, "LOOKUP_WORKERS", 2)
        p.start()
        self.addCleanup(p.stop)
        super().setUp()


for _cls in (LookedUpOnce, LookedUpOnceAtOnce):
    for _n in dir(tg.Gui):                              # (the base class's own tests run there)
        if _n.startswith("test_"):
            setattr(_cls, _n, None)


if __name__ == "__main__":
    unittest.main()
