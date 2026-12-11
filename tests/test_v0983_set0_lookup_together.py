# 0.9.83 SET-0 / DSC-11 / LKP-1 (decision 52, docs/MATCHING_RULES.md): a release of two CDs split
# by an old job into two sibling album folders, "2010 - Blue Hours/Disc 01" and "2010 - Blue Hours
# ~128b/Disc 02", each listed in the app from its own folder and looked up in two look-ups (row 1,
# then row 2). Each was planned alone: SET-0 kept each where it is (held with the folder beside it)
# with "disc N missing", and Apply ran both stale plans - the release never filed as one album,
# though one look-up of both rows (or a plan of their parent) joins them. Now a listed row one
# release may join a chosen row with - by their folders' names, or by a row's SET-0 set_kept sibling
# (the release index's content tie) - is looked up with it; a row applied, left out by you or of
# another profile is not; a lone disc stays where it is. Synthetic data, a synthetic index, mocked
# MusicBrainz.
import os as _prf_os


def setUpModule():   # PRF-1: this file's fixtures carry no evidence of a copy - its picks tested
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"   # as exact (pre-PRF-1); its own tests only


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gui as tg  # noqa: E402  (sets the isolated config, offscreen Qt)
import test_engine as te  # noqa: E402,F401
from test_gui import wait  # noqa: E402
from test_v0868_med22c_layer_copies import Base as LayersBase  # noqa: E402
from test_v0984_dsc12_held_by_sibling import ARTIST, D1, D2, TITLE, build_index, drop_index, two_cds, write_halves  # noqa: E402
from test_version_folders import SetHttp  # noqa: E402
import engine  # noqa: E402
import profiles as pf  # noqa: E402
from gui.models import PlanModel  # noqa: E402

RENAMED = "Late Session"                    # (disc 2's folder, named as no set of disc 1's: only content ties them)


class Mates(unittest.TestCase):
    """engine.set_mates / set_sibling_roots' TIED: which listed rows are looked up with a chosen one
    (only names and the pairs given: no folder is read)."""
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="set-mates-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.parent = self.tmp / "music" / ARTIST

    def key(self, name):
        d = self.parent / name
        return str(d), engine.group_key(d, [d / "01.flac"])

    def prof(self, **kw):
        return pf.from_dict(dict({"name": "default"}, **kw))

    def test_SET0_tied_pair_is_read_from_its_parent(self):
        (ra, ka), (rb, kb) = self.key(D1), self.key(RENAMED)
        roots = {ra: [ka], rb: [kb]}
        self.assertEqual(engine.set_sibling_roots(self.prof(), roots), roots)          # (names: no set)
        self.assertEqual(engine.set_sibling_roots(self.prof(), roots, [(ra, rb)]), {str(self.parent): [ka, kb]})
        self.assertEqual(engine.set_mates(self.prof(), {ra: [ka]}, {rb: [kb]}, [(ra, rb)]), {kb})
        self.assertEqual(engine.set_mates(self.prof(), {ra: [ka]}, {rb: [kb]}), set())

    def test_SET0_set_mates_only_the_chosen_rows_set(self):
        """Of the listed rows, only those of the chosen row's set - not another set in the same parent,
        not a row read from a folder of more albums, never under the profile's own folders."""
        (ra, ka), (rb, kb) = self.key(D1), self.key(D2)
        (r1, k1), (r2, k2) = self.key("01 - One"), self.key("02 - Two")
        listed = {rb: [kb], r1: [k1], r2: [k2]}
        self.assertEqual(engine.set_mates(self.prof(), {ra: [ka]}, listed), {kb})
        self.assertEqual(engine.set_mates(self.prof(), {r1: [k1]}, listed), {k2})
        self.assertEqual(engine.set_mates(self.prof(), {ra: [ka]}, {str(self.parent): [kb, k1]}), set())
        lib = self.prof(operation="move", destination=str(self.parent))
        self.assertEqual(engine.set_mates(lib, {ra: [ka]}, listed), set())


@unittest.skipIf(tg.QApplication is None, "PySide6 not installed")
class LookedUpApart(tg.Gui):
    track = LayersBase.track

    def setUp(self):
        super().setUp()
        import app_settings
        app_settings.set_value("add_folder", "list")
        self.addCleanup(drop_index)
        self.gid = build_index(self.tmp)
        self.http = SetHttp(mb=[two_cds(self.gid)])
        self.dest = self.tmp / "library"
        self.dest.mkdir(exist_ok=True)
        pf.save(pf.from_dict({"name": "Mover", "operation": "move", "destination": str(self.dest),
                              "naming": {"preset": "tagmender", "template": ""},
                              "providers": {"web": {"enabled": False}}, "artwork": {"enabled": False}}))
        self.ov = self.win.pages["Overview"]
        self.ov.refresh_profiles()
        self.ov.profile.setCurrentText("Mover")
        self.parent = self.lib / ARTIST
        self.calls = []
        real = engine.Engine.plan_each

        def spy(e, path, keys, *x, **k):          # (each look-up's plan_each: its folder and its rows' folders)
            self.calls.append((Path(path).name, sorted(Path(kk.split("|")[0]).name for kk in keys)))
            return real(e, path, keys, *x, **k)
        p = mock.patch.object(engine.Engine, "plan_each", spy)
        p.start()
        self.addCleanup(p.stop)

    # ---- helpers ----
    def settle(self):
        self.assertTrue(wait(lambda: not self.ov.running and not self.ov.queue, self.app, timeout=90),
                        self.ov.summary.text())

    def listed(self, first, second):
        ov = self.ov
        ov.set_path(str(first))
        self.assertTrue(wait(lambda: ov.plan is not None and not ov.running, self.app), ov.summary.text())
        if second is not None:
            ov.add_to_list([str(second)])
            self.assertTrue(wait(lambda: len(ov.model.albums) == 2 and not ov.running, self.app), ov.summary.text())

    def row(self, d):
        return next(x for x in self.ov.model.albums if Path(x["source_dir"]) == d)

    def look_up(self, d):
        self.ov.look_up("profile", [self.row(d)])
        self.settle()

    def rows(self):
        return [(Path(x["source_dir"]).name, x["status"], len(x["files"])) for x in self.ov.model.albums]

    def joined(self, n=1):
        """Both folders' 20 files in N rows (1: joined into one album), filed as one album: Disc 01
        and Disc 02 of one album folder, no disc missing, none kept back where it is."""
        rows = list(self.ov.model.albums)
        self.assertEqual(len(rows), n, self.rows())
        self.assertEqual([x["status"] for x in rows], ["ready"] * n, self.rows())
        self.assertEqual(sum(len(x["files"]) for x in rows), 20, self.rows())
        notes = [m for x in rows for m in x["notes"] if "missing (DSC-12)" in m or "(SET-0)" in m]
        self.assertEqual(notes, [])
        dst = [Path(fe["dst"]) for x in rows for fe in x["files"] if fe["src"].endswith(".flac")]
        self.assertEqual(len(dst), 20)
        self.assertEqual({d.parent.name for d in dst}, {"Disc 01", "Disc 02"})
        self.assertEqual(len({d.parent.parent for d in dst}), 1)

    def apply(self, n=1):
        ov = self.ov
        plans, _order = ov.apply_plans(ov.to_apply())
        # (the row-1 plan of its look-up alone is not applied beside the joined one)
        self.assertEqual([len(p["albums"]) for p in plans], [n])
        with mock.patch.object(self.gui.sheets, "confirm", return_value=True), \
                mock.patch.object(self.win, "show_run_report"):
            ov.apply()
            self.assertTrue(wait(lambda: not ov.running and ov.model.albums and
                                 all(x["status"] == "done" for x in ov.model.albums), self.app, timeout=90),
                            ov.summary.text())
        flacs = sorted(self.dest.rglob("*.flac"))
        self.assertEqual(len(flacs), 20)
        self.assertEqual(len({f.parent.parent for f in flacs}), 1)                 # (one album folder)
        self.assertEqual(sorted({f.parent.name for f in flacs}), ["Disc 01", "Disc 02"])
        self.assertEqual(list(self.parent.rglob("*.flac")), [])                     # (nothing left behind)

    # ---- must fail before decision 52 ----
    def test_SET0_DSC11_rows_looked_up_apart_join(self):
        """Row 1 looked up (alone in the list), row 2 added and looked up: row 1, already looked up,
        is looked up again with it - one album, filed as one by Apply."""
        a, b = write_halves(self, self.parent)
        self.listed(a, None)
        self.look_up(a)
        self.assertTrue(any("(SET-0)" in n for n in self.row(a)["notes"]))         # (alone: kept where it is)
        self.ov.add_to_list([str(b)])
        self.assertTrue(wait(lambda: len(self.ov.model.albums) == 2 and not self.ov.running, self.app))
        self.calls.clear()
        self.look_up(b)
        self.assertEqual(self.calls, [(ARTIST, sorted([D1, D2]))])               # (one look-up of both, from their parent)
        self.joined()
        self.assertIn("looked up with the set it belongs to", self.ov.lookup_words(0, ""))
        self.apply()

    def test_SET0_DSC11_looked_up_row_asked_again_with_new_mate(self):
        """Row 1 looked up alone, row 2 added, Look Up of row 1 again: row 1 (already looked up) is not
        skipped, leaving row 2 to be planned alone - both are looked up together."""
        a, b = write_halves(self, self.parent)
        self.listed(a, None)
        self.look_up(a)
        self.ov.add_to_list([str(b)])
        self.assertTrue(wait(lambda: len(self.ov.model.albums) == 2 and not self.ov.running, self.app))
        self.calls.clear()
        self.look_up(a)
        self.assertEqual(self.calls, [(ARTIST, sorted([D1, D2]))])
        self.joined()

    def test_SET0_DSC11_listed_mate_looked_up_with_row_1(self):
        """The owner's order: both listed, Look Up of row 1 - row 2 is looked up with it."""
        a, b = write_halves(self, self.parent)
        self.listed(a, b)
        self.calls.clear()
        self.look_up(a)
        self.assertEqual(self.calls, [(ARTIST, sorted([D1, D2]))])
        self.joined()
        self.apply()

    def test_LKP1_folder_wait_runs_with_its_set(self):
        """Row 2 asked while row 1 is looked up: it waits for that look-up (LKP-1's "folder") and is
        then looked up with row 1, never alone."""
        a, b = write_halves(self, self.parent)
        self.listed(a, None)
        ov = self.ov
        gate, started = threading.Event(), threading.Event()
        real = engine.Engine.plan_each

        def slow(e, path, keys, *x, **k):
            if not started.is_set():
                started.set()
                gate.wait(30)
            return real(e, path, keys, *x, **k)
        with mock.patch.object(engine.Engine, "plan_each", slow):
            ov.look_up("profile", [self.row(a)])
            self.assertTrue(wait(started.is_set, self.app))
            ov.add_to_list([str(b)])
            self.assertTrue(wait(lambda: len(ov.model.albums) == 2, self.app))
            left, joined, why = ov.join_look_up("profile", [self.row(b)])
            self.assertEqual((joined, list(why.values())), (0, ["folder"]))
            ov.enqueue("profile", left)
            self.calls.clear()
            gate.set()
            self.settle()
        self.joined()

    def test_LKP1_join_of_another_look_up_waits_for_its_set(self):
        """Row 2 asked while another album's look-up runs (row 1 looked up before): it does not join
        that look-up as a plan of its own folder alone - it waits, then is looked up with row 1."""
        a, b = write_halves(self, self.parent)
        self.listed(a, None)
        self.look_up(a)
        ov = self.ov
        ov.add_to_list([str(b), str(self.d)])
        self.assertTrue(wait(lambda: len(ov.model.albums) == 3 and not ov.running, self.app), self.rows())
        other = self.row(Path(self.d))
        gate, started = threading.Event(), threading.Event()
        real = engine.Engine.plan_each

        def slow(e, path, keys, *x, **k):
            if not started.is_set():
                started.set()
                gate.wait(30)
            return real(e, path, keys, *x, **k)
        with mock.patch.object(engine.Engine, "plan_each", slow):
            ov.look_up("profile", [other])
            self.assertTrue(wait(started.is_set, self.app))
            left, joined, why = ov.join_look_up("profile", [self.row(b)])
            self.assertEqual((joined, list(why.values())), (0, ["folder"]))
            ov.enqueue("profile", left)
            gate.set()
            self.settle()
        rows = [x for x in ov.model.albums if Path(x["source_dir"]) != Path(self.d)]
        self.assertEqual([(Path(x["source_dir"]).name, len(x["files"])) for x in rows], [(D1, 20)])

    def test_SET0_content_tie_mate_by_set_kept(self):
        """Disc 2's folder named as no set of disc 1's: only the index holds them together (row 1's
        set_kept sibling) - row 2 is looked up with row 1 all the same, from their parent."""
        a, b = write_halves(self, self.parent, second=RENAMED)
        self.listed(a, None)
        self.look_up(a)
        self.assertEqual((self.row(a).get("set_kept") or {}).get("sibling"), RENAMED)
        self.ov.add_to_list([str(b)])
        self.assertTrue(wait(lambda: len(self.ov.model.albums) == 2 and not self.ov.running, self.app))
        self.calls.clear()
        self.look_up(b)
        self.assertEqual(self.calls, [(ARTIST, sorted([D1, RENAMED]))])
        self.joined(n=2)                    # (no name joins them into one album: filed together, as two)
        self.apply(n=2)

    def test_SET0_cancelled_joined_look_up_replaces_the_mate_row(self):
        """Row 2 looked up alone (kept in place, SET-0), row 1 added, Look Up of row 1, cancelled while
        row 1 is looked up: the first album found is the joined one, holding row 2's files too - row 2's
        old in-place plan goes with it, so no Apply holds one file in two albums."""
        a, b = write_halves(self, self.parent)
        ov = self.ov
        self.listed(b, None)
        self.look_up(b)
        self.assertEqual({fe["op"] for fe in self.row(b)["files"]}, {"tag"})       # (alone: kept where it is)
        ov.add_to_list([str(a)])
        self.assertTrue(wait(lambda: len(ov.model.albums) == 2 and not ov.running, self.app), self.rows())
        gate, at_emit = threading.Event(), threading.Event()
        real = engine.Engine.plan_each

        def slow(e, path, keys, emit, *x, **k):
            def held(key, plan):
                if not at_emit.is_set():                # (the first album found: Cancel is pressed meanwhile)
                    at_emit.set()
                    gate.wait(30)
                return emit(key, plan)
            return real(e, path, keys, held, *x, **k)
        with mock.patch.object(engine.Engine, "plan_each", slow):
            ov.look_up("profile", [self.row(a)])
            self.assertTrue(wait(at_emit.is_set, self.app, timeout=90))
            ov.cancel()
            gate.set()
            self.settle()
        self.assertEqual(self.rows(), [(D1, "ready", 20)])                          # (row 2's old plan: gone)
        plans, _order = ov.apply_plans(ov.to_apply())
        srcs = [fe["src"] for p in plans for al in p["albums"] for fe in al["files"]]
        self.assertEqual(len(srcs), len(set(srcs)), "one file in two albums of one Apply")
        self.apply()

    # ---- review of decision 52: must fail before its fixes ----
    def mate_then_chosen(self):
        """Row 2 looked up alone (kept where it is), row 1 added: (row 1's folder, row 2's)."""
        a, b = write_halves(self, self.parent)
        self.listed(b, None)
        self.look_up(b)
        self.assertEqual({fe["op"] for fe in self.row(b)["files"]}, {"tag"})
        self.ov.add_to_list([str(a)])
        self.assertTrue(wait(lambda: len(self.ov.model.albums) == 2 and not self.ov.running, self.app), self.rows())
        return a, b

    def test_APL1_absorbed_row_keeps_its_folder_busy(self):
        """Row 1's look-up pulls row 2 in; row 1's album (the set's, holding row 2's files) arrives and
        takes row 2's row while row 2's key is still being read: Apply beside the look-up is not
        started - those files are the look-up's still (APL-1). (LKP-2, 2026-12-11: row 2's key, reached
        by row 1's look-up, is not read again - it is held here before its answer is given, as it was
        held before being read: either way the look-up has it in hand.)"""
        a, b = self.mate_then_chosen()
        ov = self.ov
        gate, second = threading.Event(), threading.Event()
        real = engine.Engine.plan_each

        def each(e, path, keys, emit, *x, **k):
            told = []

            def held(key, plan):
                if told and key not in told and not second.is_set():    # (row 2's key: held while Apply is asked)
                    second.set()
                    gate.wait(60)
                told.append(key)
                return emit(key, plan)
            return real(e, path, keys, held, *x, **k)
        self.addCleanup(gate.set)
        with mock.patch.object(engine.Engine, "plan_each", each):
            ov.look_up("profile", [self.row(a)])
            self.assertTrue(wait(lambda: second.is_set() and any(len(x["files"]) == 20 for x in ov.model.albums),
                                 self.app, timeout=90), self.rows())
            self.assertEqual(self.rows(), [(D1, "ready", 20)])
            with mock.patch.object(self.gui.sheets, "confirm", return_value=True), \
                    mock.patch.object(self.win, "show_run_report"):
                self.assertFalse(ov.apply_alongside())
            self.assertIsNone(getattr(ov, "apply_worker", None))
            self.assertIn(os.path.realpath(b), ov.looked_up_dirs())
            gate.set()
            self.settle()
        self.joined()

    def test_SET0_row_held_with_a_skipped_file_is_replaced(self):
        """The joined plan skips one of row 2's files (already there in the library, on_existing
        skip); Cancel before row 2's key: row 2's old plan goes all the same - no file in two albums."""
        pf.save(pf.from_dict({"name": "Mover", "operation": "move", "destination": str(self.dest),
                              "on_existing": "skip", "naming": {"preset": "tagmender", "template": ""},
                              "providers": {"web": {"enabled": False}}, "artwork": {"enabled": False}}))
        self.ov.refresh_profiles()
        self.ov.profile.setCurrentText("Mover")
        there = self.dest / ARTIST / ("1999 - " + TITLE) / "Disc 02" / "215.DT.flac"
        there.parent.mkdir(parents=True)
        there.write_bytes(b"another file")
        a, b = self.mate_then_chosen()
        ov = self.ov
        gate, at_emit = threading.Event(), threading.Event()
        real = engine.Engine.plan_each
        skips = []

        def slow(e, path, keys, emit, *x, **k):
            def held(key, plan):
                if not at_emit.is_set():
                    skips.extend(s_.get("rule") for al in plan["albums"] for s_ in al.get("skipped") or ())
                    at_emit.set()
                    gate.wait(30)
                return emit(key, plan)
            return real(e, path, keys, held, *x, **k)
        self.addCleanup(gate.set)
        with mock.patch.object(engine.Engine, "plan_each", slow):
            ov.look_up("profile", [self.row(a)])
            self.assertTrue(wait(at_emit.is_set, self.app, timeout=90))
            ov.cancel()
            gate.set()
            self.settle()
        self.assertEqual(skips, ["already there"])
        self.assertEqual(self.rows(), [(D1, "ready", 19)])
        plans, _order = ov.apply_plans(ov.to_apply())
        srcs = [fe["src"] for p in plans for al in p["albums"] for fe in al["files"]]
        self.assertEqual(len(srcs), len(set(srcs)), "one file in two albums of one Apply")

    def test_SET0_apply_refuses_one_file_in_two_albums(self):
        """Two albums to apply planning one file (a plan from before the set was looked up together,
        beside the set's): Apply applies neither and says why."""
        a, b = write_halves(self, self.parent)
        self.listed(a, b)
        ov = self.ov
        self.look_up(a)
        x = self.row(a)
        twin = __import__("copy").deepcopy(x)
        twin["key"] = ov.album_key(x) + "|twin"
        ov.model.set_plan({"albums": [x, twin]})
        ov.plan["albums"] = ov.model.albums
        ov.set_boxes(list(ov.model.albums), False)
        self.assertEqual(len(ov.to_apply()), 2)
        with mock.patch.object(self.gui.sheets, "information") as said, \
                mock.patch.object(self.gui.sheets, "confirm", return_value=True) as asked, \
                mock.patch.object(type(ov), "start_apply") as started:
            ov.apply()
        said.assert_called_once()
        asked.assert_not_called()
        started.assert_not_called()

    def test_SET0_left_out_disc_stays_left_out_in_its_set(self):
        """Row 2 left out by you, then every row refreshed: the set's album holding row 2's files is
        left out too - Apply never writes the disc you unticked."""
        a, b = self.mate_then_chosen()
        ov = self.ov
        ov.table.clearSelection()
        ov.forget_highlight_ticks()
        ov.set_boxes([self.row(b)], True)
        ov.reload(chosen=list(ov.model.albums))
        self.settle()
        d2 = {fe["src"] for x in ov.to_apply() for fe in x["files"] if Path(fe["src"]).parent.parent == b}
        self.assertEqual(d2, set(), self.rows())

    def test_SET0_held_row_replaced_not_its_whole_key(self):
        """Two rows of one key, an album found holding the files of one of them only: that row goes,
        the other stays (its files are in no album found)."""
        a, b = self.mate_then_chosen()
        ov = self.ov
        ra, rb = self.row(a), self.row(b)
        copy = __import__("copy")
        b1, b2 = copy.deepcopy(rb), copy.deepcopy(rb)
        b1["files"], b2["files"] = rb["files"][:5], rb["files"][5:]
        ov.model.set_plan({"albums": [ra, b1, b2]})
        ov.plan["albums"] = ov.model.albums
        found = copy.deepcopy(b1)
        found["key"] = ov.album_key(ra) + "|joined"
        ov.looked_up_one(ov.above(), ov.album_key(ra), {"albums": [found]})
        shown = {fe["src"] for x in ov.model.albums for fe in x["files"]}
        self.assertTrue({fe["src"] for fe in b2["files"]} <= shown, self.rows())
        self.assertFalse(any(x is b1 for x in ov.model.albums))

    def test_SET0_lookup_words_agree_with_the_count(self):
        """The line under the list: one album, or several, looked up with their set - each in words of
        its own (tr() of each, with .format())."""
        ov = self.ov
        ov._lookup_n, ov._lookup_skipped, ov.looked_with = 3, 0, "MusicBrainz"
        ov._lookup_mates = 1
        self.assertIn(" (1 album looked up with the set it belongs to)", ov.lookup_words(0, ""))
        ov._lookup_mates = 2
        words = ov.lookup_words(0, "")
        self.assertIn(" (2 albums looked up with the sets they belong to)", words)
        self.assertNotIn("set it belongs", words)

    # ---- guards: as before ----
    def test_SET0_lone_listed_disc_stays_in_place(self):
        """Only row 1 listed (disc 2's folder beside it, not in the list): looked up alone, kept where
        it is (SET-0) - nothing unlisted is pulled in."""
        a, b = write_halves(self, self.parent)
        self.listed(a, None)
        self.calls.clear()
        self.look_up(a)
        self.assertEqual(self.calls, [(D1, [D1])])
        x = self.row(a)
        self.assertEqual(len(self.ov.model.albums), 1)
        self.assertTrue(any("(SET-0)" in n and "tagged in place" in n for n in x["notes"]), x["notes"])
        self.assertEqual({fe["op"] for fe in x["files"]}, {"tag"})

    def test_SET0_left_out_or_done_mate_not_pulled(self):
        """Row 1 unticked by you, applied, or of another profile: row 2's look-up is its own."""
        a, b = write_halves(self, self.parent)
        pf.save(pf.from_dict({"name": "Other", "operation": "move", "destination": str(self.dest),
                              "naming": {"preset": "tagmender", "template": ""},
                              "providers": {"web": {"enabled": False}}, "artwork": {"enabled": False}}))
        self.ov.refresh_profiles()
        self.ov.profile.setCurrentText("Mover")
        for how in ("left out", "done", "profile"):
            with self.subTest(how):
                self.listed(a, b)
                ov = self.ov
                one = self.row(a)
                if how == "left out":
                    one[PlanModel.LEAVE_OUT] = True
                elif how == "done":
                    one["status"] = "done"
                else:
                    ov.set_album_profile([one], "Other")
                    self.settle()
                self.calls.clear()
                self.look_up(b)
                self.assertEqual(self.calls, [(D2, [D2])])
                self.assertEqual(sorted(r[0] for r in self.rows()), [D1, D2])
                if how == "profile":
                    ov.set_album_profile([self.row(a)], "")
                    self.settle()


for _n in dir(tg.Gui):                                  # (the base class's own tests run there)
    if _n.startswith("test_"):
        setattr(LookedUpApart, _n, None)


if __name__ == "__main__":
    unittest.main()
