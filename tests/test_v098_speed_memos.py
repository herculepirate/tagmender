# SPD-2 / SPD-3: what is remembered to go faster never changes an answer. read_file within
# tagio.reading() reads an unchanged file once and hands each caller its own copy, and reads a
# changed file again; fold, title_sim and _ratio answer as they did before their caches;
# Http's GETs keep the site's connection open and still answer, refuse and fail as urlopen.
import os as _os, tempfile as _tempfile
_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
import difflib
import http.server
import re
import sys
import threading
import unicodedata
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402
import tagio  # noqa: E402
import test_engine as te  # noqa: E402


def fold_before(text):
    """match_core.fold as it was before SPD-2 (no cache, no shortcuts)."""
    t = str(text or "")
    if mc._CJK.search(t):
        t = mc._romanize_cjk(t)
    t = unicodedata.normalize("NFKD", t)
    t = "".join(c for c in t if not unicodedata.combining(c)).translate(mc._SCRIPTS).translate(mc._PLAIN_LETTERS)
    t = t.casefold().replace("&", " and ")
    t = re.sub(r"[^\w\s]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if t.startswith("the "):
        t = t[4:]
    return t


TEXTS = ["", None, 0, 1987, "The Beatles", "Sigur Rós – Ágætis byrjun", "Łódź & Æsir", "Фоно",
         "Κατά τον δαίμονα", "  the   THE  ", "Café́ del Mar (Remastered) [24bit]", "ÆØÅ æøå ß",
         "X" * 600, ("Ağır " * 200), "ä́b", "Motörhead - Ace Of Spades (Deluxe Edition)"]


class FoldKept(unittest.TestCase):
    def test_fold_answers_as_before(self):
        for t in TEXTS:
            for _ in range(2):                     # (asked again: the kept answer)
                self.assertEqual(mc.fold(t), fold_before(t), repr(t)[:40])

    def test_long_texts_kept_apart_and_bounded(self):
        long = "Booklet text " * 100
        mc.fold(long)
        hits = mc._fold_long.cache_info().hits
        mc.fold(long)
        self.assertEqual(mc._fold_long.cache_info().hits, hits + 1)
        self.assertLessEqual(mc._fold_long.cache_info().maxsize, 64)
        self.assertGreater(len(long), mc._FOLD_LONG)
        self.assertEqual(mc.fold(long), fold_before(long))

    def test_title_sim_and_ratio_as_before(self):
        def ratio_before(a, b):
            if not a or not b:
                return 0.0
            if a == b:
                return 1.0
            sa, sb = " ".join(sorted(a.split())), " ".join(sorted(b.split()))
            return max(difflib.SequenceMatcher(None, a, b).ratio(), difflib.SequenceMatcher(None, sa, sb).ratio())
        pairs = [("Abbey Road", "Abbey Road (Remastered)"), ("Pt. 2", "Part II"), ("Vol. 1", "Vol. 2"),
                 ("", "x"), (None, "x"), ("a b c", "c b a")]
        for a, b in pairs:
            self.assertEqual(mc._ratio(mc.fold(a), mc.fold(b)), ratio_before(mc.fold(a), mc.fold(b)))
            first = mc.title_sim(a, b)
            self.assertEqual(first, mc.title_sim(a, b))
            self.assertEqual(first, mc._title_sim_parts(a, b))


class ReadFileOnce(te.Base):
    def test_read_once_copies_and_reread_when_changed(self):
        d = self.album("Band A", "Album A", n=1)
        f = next(d.glob("*.flac"))
        calls = []
        real = ma._read_file
        with mock.patch.object(ma, "_read_file", lambda p, b=None: calls.append(p) or real(p, b)):
            with tagio.reading():
                a = ma.read_file(f)
                a["track_ids"].append("junk")
                a["album"] = "changed by a caller"
                b = ma.read_file(f)
                self.assertEqual(b["album"], "Album A")
                self.assertNotIn("junk", b["track_ids"])
                self.assertEqual(len(calls), 1)
                tagio.write(f, {"album": ["Other"]})           # (the file changed: read again)
                self.assertEqual(ma.read_file(f)["album"], "Other")
                self.assertEqual(len(calls), 2)
            ma.read_file(f)                                     # (outside reading(): always read)
            ma.read_file(f)
            self.assertEqual(len(calls), 4)

    def test_before_is_never_remembered(self):
        d = self.album("Band A", "Album A", n=1)
        f = next(d.glob("*.flac"))
        with tagio.reading():
            plain = ma.read_file(f)
            self.assertEqual(ma.read_file(f, {"album": (["Was"], ["Album A"])})["album"], "Was")
            self.assertEqual(ma.read_file(f), plain)

    def test_same_answer_with_and_without_the_memo(self):
        d = self.album("Band A", "Album A", n=3)
        files = sorted(d.glob("*.flac"))
        without = [ma.read_file(f) for f in files]
        with tagio.reading():
            self.assertEqual([ma.read_file(f) for f in files], without)
            self.assertEqual([ma.read_file(f) for f in files], without)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    peers = []

    def do_GET(self):
        _Handler.peers.append(self.client_address)
        if self.path.startswith("/missing"):
            body, code = b"no", 404
        elif self.path.startswith("/moved"):
            self.send_response(302)
            self.send_header("Location", "/ok?from=moved")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        else:
            body, code = ("answer " + self.path + " " + self.headers.get("User-Agent", "")).encode(), 200
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith("/close"):
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class KeptConnections(unittest.TestCase):
    def setUp(self):
        _Handler.peers = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        ma._KEPT.__dict__.pop("conns", None)

    def tearDown(self):
        for c in (ma._KEPT.__dict__.pop("conns", None) or {}).values():
            c.close()
        self.server.shutdown()
        self.server.server_close()

    def get(self, path):
        req = urllib.request.Request(self.base + path, headers={"User-Agent": "tm-test"})
        with ma.open_kept(req, 5) as r:
            return r.status, r.read().decode()

    def test_one_connection_for_several_requests(self):
        for i in range(3):
            self.assertEqual(self.get(f"/ok{i}"), (200, f"answer /ok{i} tm-test"))
        self.assertEqual(len({p for p in _Handler.peers}), 1)

    def test_refusal_is_an_http_error_as_urlopen(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/missing")
        self.assertEqual(cm.exception.code, 404)
        self.assertEqual(self.get("/ok"), (200, "answer /ok tm-test"))     # (the connection still serves)

    def test_closed_by_the_site_then_asked_on_a_new_one(self):
        self.assertEqual(self.get("/close"), (200, "answer /close tm-test"))
        self.assertEqual(self.get("/ok"), (200, "answer /ok tm-test"))
        self.assertEqual(len({p for p in _Handler.peers}), 2)

    def test_a_redirect_is_followed(self):
        self.assertEqual(self.get("/moved"), (200, "answer /ok?from=moved tm-test"))

    def test_network_failure_is_a_url_error(self):
        self.server.shutdown()
        self.server.server_close()
        ma._KEPT.__dict__.pop("conns", None)
        with self.assertRaises(urllib.error.URLError):
            self.get("/ok")
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)   # (for tearDown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test_a_stand_in_urlopen_is_used(self):
        seen = []

        class Answer:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"stand-in"
        with mock.patch.object(urllib.request, "urlopen", lambda req, timeout=None: seen.append(req) or Answer()):
            self.assertEqual(self.get("/ok"), (200, "stand-in"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(_Handler.peers, [])


if __name__ == "__main__":
    unittest.main()
