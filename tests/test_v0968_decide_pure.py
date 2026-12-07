"""Decision 22 step 2: TagMender's final verdict is decide.py, pure - no file, network, database,
subprocess or clock; what needs them is found by match_albums first and passed in as facts.

The import graph of decide (in a fresh interpreter: nothing that talks to the outside comes with
it), the run itself with the outside refused, and synthetic results through decide(): REL-2's tiers
(proven by your barcode, a catalogue number on several pressings written and marked so, nothing of
your copy: the album only), PRF-1's proof rank, OUT-1's hold, and album known for an unsure pick."""
import ast
import builtins
import json
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import decide  # noqa: E402
import match_core as mc  # noqa: E402

# modules whose import means the outside can be reached (network, a database, another program)
TALKS_OUT = {"socket", "ssl", "http", "http.client", "urllib.request", "sqlite3", "_sqlite3", "subprocess",
             "requests", "match_albums", "engine", "release_index", "ai_assist", "tagio", "mutagen"}


def modules_after(code):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}          # (not the offline sitecustomize)
    out = subprocess.run([sys.executable, "-S", "-c", "import sys, json\n" + code +
                          "\nprint(json.dumps(sorted(sys.modules)))"],
                         cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60)
    return set(json.loads(out.stdout.decode().splitlines()[-1]))


class ImportGraph(unittest.TestCase):
    def test_decide_imports_only_the_match_core(self):
        tree = ast.parse((ROOT / "decide.py").read_text(encoding="utf-8"))
        names = set()
        for n in ast.walk(tree):                                   # (top level and inside functions alike)
            if isinstance(n, ast.Import):
                names |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                names.add(n.module)
        self.assertEqual(names - {"__future__", "re", "match_core"}, set(), names)

    def test_importing_decide_brings_nothing_that_talks_out(self):
        base = modules_after("pass")
        got = modules_after("sys.path.insert(0, '.')\nimport decide")
        self.assertIn("decide", got)
        self.assertEqual((got - base) & TALKS_OUT, set(), sorted(got - base))


def cand(i, source="mb", code="", catnos=(), barcodes=(), label="L", country="US", year=2020, n=3, **kw):
    c = {"source": source, "id": i, "url": f"https://example.invalid/{i}", "artist": "Band", "title": "Album",
         "year": year, "country": country, "label": label, "formats": {"cd"}, "catnos": list(catnos),
         "barcodes": list(barcodes), "tracks": [{"title": f"T{k}", "disc": 1} for k in range(n)]}
    c.update(kw)
    return {"cand": c, "code": code, "clues": {}, "conflict": False, "tracks_ok": True, "confidence": 95.0,
            "artist_sim": 1.0, "title_sim": 1.0, "notes": []}


def res(*scored, status="auto"):
    return {"status": status, "best": scored[0] if scored else None, "scored": list(scored), "why": [],
            "margin": 10.0, "source": "mb"}


def album(**kw):
    a = {"tracks": [{"path": f"/nowhere/{k}.flac", "title": f"T{k}"} for k in range(3)], "barcodes": set(),
         "artist": "Band", "title": "Album", "year": 2020}
    a.update(kw)
    return a


def run(final, mb_res, dg_res=None, alb=None, **facts):
    alb = album() if alb is None else alb
    return decide.decide(alb, mb_res, dg_res, dict(mc.DEFAULT_CFG), "",
                         facts=dict({"final": final, "out": {"path": "/nowhere"}, "tie": "cd", "tie_mb": "cd"}, **facts))


def refused(*_a, **_k):
    raise AssertionError("decide reached outside itself")


class Verdicts(unittest.TestCase):
    def setUp(self):
        # (nothing outside: a file opened, a socket, a program started, the clock read)
        for target in ((builtins, "open"), (socket, "socket"), (subprocess, "Popen"), (os, "listdir"),
                       (os, "stat")):
            p = mock.patch.object(*target, side_effect=refused)
            p.start()
            self.addCleanup(p.stop)

    def test_REL2_PRF1_your_barcode_proves_the_pressing(self):
        a = cand("a", code="barcode", barcodes=["0123456789012"])
        b = cand("b", catnos=["X-1"])
        out = run(res(a, b), res(a, b))
        self.assertEqual((out["status"], out["proof"]), ("auto", 2), out["why"])
        self.assertNotIn("album_only", out)
        self.assertEqual(out["best"]["id"], "a")
        self.assertEqual(out["path"], "/nowhere")                    # (the answer so far, continued)

    def test_PRF1_your_disc_id_is_rank_three(self):
        a = cand("a")
        a["clues"] = {"disc TOC": mc.EXACT_TOC_CLUE}
        out = run(res(a), res(a))
        self.assertEqual((out["status"], out["proof"]), ("auto", 3))

    def test_REL2_catalogue_pick_your_number_on_two_pressings_is_written_marked_catalogue(self):
        a = cand("a", code="catalogue number (folder name)", catnos=["SRCS-8123"], country="JP")
        b = cand("b", code="catalogue number (folder name)", catnos=["SRCS-8123"], country="JP", year=2021)
        out = run(res(a, b), res(a, b))
        self.assertEqual((out["status"], out["proof"]), ("auto", 0), out["why"])
        self.assertNotIn("album_only", out, "a catalogue pick is written in full")
        cat = out["best"]["pressing_catalogue"]
        self.assertEqual((cat["code"], cat["pick"]["id"], [o["id"] for o in cat["others"]]),
                         ("catalogue number", "a", ["b"]))
        self.assertTrue(out["why"][0].startswith("release by catalogue number"), out["why"])

    def test_REL2_a_stronger_code_on_another_pressing_is_no_catalogue_pick(self):
        a = cand("a", code="catalogue number (folder name)", catnos=["SRCS-8123"])
        b = cand("b", code="catalogue number (folder name)", catnos=["SRCS-8123"])
        out = {"best": {"id": "a"}}
        self.assertFalse(decide.catalogue_pick(out, {"best": a}, {"code_tie": True, "tied": []},
                                               [a, dict(b, code="barcode")]))
        self.assertNotIn("pressing_catalogue", out["best"])

    def test_REL2_ORG1_nothing_of_your_copy_the_album_only(self):
        a, b = cand("a"), cand("b", country="DE")
        out = run(res(a, b), res(a, b))
        self.assertEqual(out["status"], "auto")                     # (the album as sure as before)
        self.assertEqual(out["proof"], 0)
        self.assertTrue(out["album_only"]["unproven"], out["album_only"])
        self.assertIn("(PRF-1)", out["why"][0])

    def test_OUT1_a_disc_id_musicbrainz_could_not_check_holds_the_pressing(self):
        a, b = cand("a", catnos=["X-1"]), cand("b", country="DE")
        alb = album(tocs=["toc"], clue_failures={"musicbrainz disc ID": ("503", "outage")})
        out = run(res(a, b), res(a, b), alb=alb)
        self.assertNotIn("proof", out)
        self.assertTrue(out["why"][0].startswith("musicbrainz disc ID".replace("musicbrainz", "MusicBrainz")),
                        out["why"])
        self.assertIn("(OUT-1)", out["why"][0])

    def test_album_only_for_an_unsure_pick_is_reviewed(self):
        a, b = cand("a"), cand("b", country="DE")
        ao = {"tied": [{"source": "mb", "id": "a"}, {"source": "mb", "id": "b"}], "media": "", "no_lengths": False}
        with mock.patch.object(mc, "album_only", return_value=dict(ao)) as got:
            out = run(res(a, b, status="review"), res(a, b, status="review"))
        self.assertEqual(out["status"], "review")
        self.assertEqual([t["id"] for t in out["album_only"]["tied"]], ["a", "b"])
        self.assertEqual(got.call_args_list[0].args[2], "cd", "the caller's tie source")
        self.assertNotIn("proof", out)

    def test_verdict_given_or_computed_is_the_same_answer(self):
        def both(**facts):
            a = cand("a", code="barcode", barcodes=["0123456789012"])
            given = run(res(a), res(a), verdict=decide.verdict(res(a), album(), "", (res(a), None)), checked=1, **facts)
            a = cand("a", code="barcode", barcodes=["0123456789012"])
            computed = run(res(a), res(a), checked=1, **facts)
            return given, computed
        given, computed = both()
        self.assertEqual(given, computed)

    def test_verdict_partly_tagged_or_a_failed_database_is_no_sure_pick(self):
        a = cand("a", code="barcode", barcodes=["0123456789012"])
        v = decide.verdict(res(a), album(), "", (res(a), None), row_status="partial")
        self.assertEqual(v["status"], "review")
        self.assertIn("album is partially tagged already", v["why"])
        none = {"status": "nomatch", "best": None, "why": ["no provider gave a result"]}
        v = decide.verdict(none, album(), "", (None, None), source_notes=["MusicBrainz lookup failed (503)"])
        self.assertEqual(v["status"], "error")
        self.assertEqual(v["why"][-1], "MusicBrainz lookup failed (503)")

    def test_the_io_facts_are_written_as_given(self):
        a = cand("a", code="barcode", barcodes=["0123456789012"])
        out = run(res(a), res(a), version="v1", checked=12345, acoustid={"acoustid_checked": True},
                  scans_report={"state": "proven", "found": ["barcode"], "against": []})
        self.assertEqual((out["version"], out["checked"], out["acoustid_checked"]), ("v1", 12345, True))
        self.assertEqual(out["scans"]["state"], "proven")


if __name__ == "__main__":
    unittest.main()
