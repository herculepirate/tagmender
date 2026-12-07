# ARCHITECTURE_V2 1b (2026-12-06): the closest is written, never held and never filed on it -
# a busy database's best candidate so far (OUT-2), the other database while the preferred one is
# down (HF-4 amended), a version your copy names that no release is (VER-1); the profile defaults
# tag everything (identification.accept "partial", unresolved.allow_partial true). Rule IDs:
# docs/MATCHING_RULES.md. Mocked answers, generated audio only; no real album or artist.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import plan as pl  # noqa: E402
import profiles as pf  # noqa: E402
import tagio  # noqa: E402
import watcher  # noqa: E402


class Defaults(unittest.TestCase):
    def test_a_new_profile_tags_everything(self):
        p = pf.from_dict({"name": "n"})
        self.assertEqual((p["identification"]["accept"], p["unresolved"]["allow_partial"]), ("partial", True))
        self.assertTrue(p.accepts("partial") and p.accepts("album"))

    def test_an_older_profile_that_never_set_them_tags_everything(self):
        p = pf.from_dict({"name": "o", "version": 1, "unresolved": {"action": "mark"}})
        self.assertEqual((p["identification"]["accept"], p["unresolved"]["allow_partial"]), ("partial", True))

    def test_explicit_owner_choices_are_kept(self):
        p = pf.from_dict({"name": "x", "identification": {"accept": "exact"},
                          "unresolved": {"action": "mark", "allow_partial": False}})
        self.assertEqual((p["identification"]["accept"], p["unresolved"]["allow_partial"]), ("exact", False))


class Closest(te.Base):
    def mover(self, http, **kw):
        (self.tmp / "filed").mkdir(exist_ok=True)
        return self.engine(http, operation="move", destination=str(self.tmp / "filed"), **kw)

    def test_HF4_preferred_down_is_written_album_wide_and_never_moved(self):
        d = self.album("Band H", "Album H")
        eng = self.mover(te.FakeHttp(dg=[te.dg_release(905, "Band H", "Album H")], mb_down=True),
                         source="musicbrainz_preferred")
        p = eng.identify(eng.albums_in(d)[0])
        a = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        self.assertEqual(a["status"], "ready")
        self.assertFalse(pl.held(a))
        self.assertEqual({fe["dst"] for fe in a["files"]}, {fe["src"] for fe in a["files"]})
        st = watcher.Watcher.__new__(watcher.Watcher)._status_of(a, p, "done", eng.profile)
        self.assertEqual(st, "provider_error")                       # (looked up again soon)

    def test_OUT2_a_busy_database_keeps_an_earlier_mark_and_notes_it(self):
        d = self.album("Band H", "Album H")
        for f in d.glob("*.flac"):
            tagio.write(f, {"tagmender": ["Resolved"]})
        eng = self.mover(te.FakeHttp(dg=[te.dg_release(905, "Band H", "Album H")], mb_down=True),
                         source="musicbrainz_preferred")
        p = eng.identify(eng.albums_in(d)[0])
        a = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        self.assertNotIn("tagmender", a["files"][0]["changes"])
        self.assertTrue(any("earlier TagMender mark is kept" in n and "Resolved" in n for n in a["notes"]), a["notes"])

    def test_OUT2_the_best_candidate_so_far_fills_what_the_tags_lack(self):
        d = self.album("Band B", "Album B")
        for f in d.glob("*.flac"):
            tagio.write(f, {"album": None})
        eng = self.mover(te.FakeHttp())
        best = {"source": "musicbrainz", "id": "mb-b", "title": "Album B", "artist": "Band B", "confidence": 97.0}
        base = dict(source_dir=str(d), files=[str(f) for f in sorted(d.glob("*.flac"))],
                    provider_errors={"musicbrainz": "rate_limited"})
        eng._last_out = {"best": best}
        p = eng._closest_while_busy(pl.Proposal(**base, status="unresolved", reason_codes=["rate_limited"]))
        self.assertEqual((p.status, p.tier, p.busy_closest), ("identified", "album_only", "MusicBrainz"))
        self.assertLess(p.confidence, 90)                            # (fills only; the later answer replaces it)
        a = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("album"), ["Album B"])
        self.assertNotIn("musicbrainz_albumid", ch)
        self.assertEqual(ch.get("tagmender"), ["Partial"])
        self.assertEqual({fe["dst"] for fe in a["files"]}, {fe["src"] for fe in a["files"]})

    def test_VER1_a_version_no_release_is_is_tagged_in_place(self):
        d = self.album("Band I", "Album I", folder="1990 - Album I (Instrumental)")
        eng = self.mover(te.FakeHttp(mb=[te.mb_release("mb-i", "Band I", "Album I")]))
        p = eng.identify(eng.albums_in(d)[0])
        a = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        self.assertEqual(a["status"], "ready")
        self.assertEqual({fe["dst"] for fe in a["files"]}, {fe["src"] for fe in a["files"]})
        self.assertEqual(a["files"][0]["changes"].get("tagmender"), ["Partial"])


if __name__ == "__main__":
    unittest.main()
