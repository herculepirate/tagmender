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
import engine as engine_mod  # noqa: E402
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
        eng._best_of = {str(d): best}
        p = eng._closest_while_busy(pl.Proposal(**base, status="unresolved", reason_codes=["rate_limited"]))
        self.assertEqual((p.status, p.tier, p.busy_closest), ("identified", "album_only", "MusicBrainz"))
        self.assertLess(p.confidence, 90)                            # (fills only; the later answer replaces it)
        a = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("album"), ["Album B"])
        self.assertNotIn("musicbrainz_albumid", ch)
        self.assertEqual(ch.get("tagmender"), ["Partial"])
        self.assertEqual({fe["dst"] for fe in a["files"]}, {fe["src"] for fe in a["files"]})

    # (review 2026-12-06: the album's own answer, above the review floor; every part of a set or split;
    # HF-4 at the exact tier fills only)
    def busy(self, d, **kw):
        base = dict(source_dir=str(d), files=[str(f) for f in sorted(d.glob("*.flac"))],
                    provider_errors={"musicbrainz": "rate_limited"})
        return pl.Proposal(**dict(base, status="unresolved", reason_codes=["rate_limited"], **kw))

    def test_OUT2_the_closest_is_the_albums_own_answer_above_the_review_floor(self):
        d = self.album("Band B", "Album B")
        eng = self.mover(te.FakeHttp())
        disc = {"source": "musicbrainz", "id": "mb-x", "title": "Other", "artist": "Band X", "confidence": 99.0}
        eng._last_out = {"best": disc}                               # (the last disc read, not this album)
        self.assertEqual(eng._closest_while_busy(self.busy(d)).status, "unresolved")
        weak = {"source": "musicbrainz", "id": "mb-b", "title": "Album B", "artist": "Band B", "confidence": 41.0}
        eng._best_of = {str(d): weak}
        self.assertEqual(eng._closest_while_busy(self.busy(d)).status, "unresolved")       # (below the floor)
        eng._best_of = {str(d): dict(weak, confidence=75.0)}
        self.assertEqual(eng._closest_while_busy(self.busy(d)).tier, "album_only")

    def test_OUT2_a_lookup_that_raises_leaves_no_earlier_answer(self):
        from unittest import mock
        d = self.album("Band B", "Album B")
        eng = self.mover(te.FakeHttp())
        eng._best_of = {str(d): {"source": "musicbrainz", "id": "mb-b", "title": "Album B", "artist": "Band B",
                                 "confidence": 97.0}}
        g = eng.albums_in(d)[0]
        with mock.patch.object(engine_mod.ma, "process", side_effect=RuntimeError("boom")):
            try:
                eng._identify_album(g)
            except Exception:
                pass
        self.assertNotIn(str(d), eng._best_of)

    def test_HF4_every_part_and_the_exact_tier_fills_only(self):
        d1, d2 = self.album("Band H", "Album H", folder="Album H/CD1"), self.album("Band H", "Album H", folder="Album H/CD2")
        eng = self.mover(te.FakeHttp(), source="musicbrainz_preferred")
        eng.cfg["prefer_source"] = "musicbrainz"
        errs = {"musicbrainz": "outage"}

        def exact(d):
            fs = [str(f) for f in sorted(d.glob("*.flac"))]
            return pl.Proposal(source_dir=str(d), files=fs, status="identified", tier="exact", confidence=99.0,
                               provider="discogs", release_id="905", provider_errors=dict(errs),
                               targets=[{"album": ["Album H"], "barcode": ["123"], "discogs_release_id": ["905"]}
                                        for _ in fs], names_proven=["album"], album_proven=True)
        first, part = exact(d1), exact(d2)
        first.parts = [part]
        got = eng._closest_while_busy(first)
        for q in [got] + list(got.parts):
            self.assertEqual((q.tier, q.busy_closest), ("album_only", "MusicBrainz"), q.source_dir)
            self.assertLess(q.confidence, 90)
            self.assertEqual((q.names_proven, q.album_proven), ([], False))
            self.assertNotIn("barcode", q.targets[0])
        self.assertIs(eng._closest_while_busy(got), got)                 # (once: never twice)
        self.assertEqual(sum("(HF-4)" in w for w in got.why), 1)

    def test_OUT2_an_album_title_tagmender_wrote_is_no_name_of_your_files(self):
        from unittest import mock
        import match_albums as ma
        d = self.album("Band K", "Album K")
        files = sorted(d.glob("*.flac"))
        eng = self.mover(te.FakeHttp())
        out = {"best": {"artist_sim": 1.0, "title_sim": 1.0, "confidence": 70.0}, "why": ["durations unavailable"]}
        base = dict(source_dir=str(d), files=[str(f) for f in files])
        self.assertIsNotNone(eng._known_from_own_tags(out, files, base))
        hist = ("", {str(f): {"album": ([], ["Album K"])} for f in files}, {})
        with mock.patch.object(ma, "tagmender_originals", return_value=hist):
            self.assertIsNone(eng._known_from_own_tags(out, files, base))   # (the busy closest, read back)
        hist = ("", {str(f): {"album": (["Album K (yours)"], ["Album K"])} for f in files}, {})
        with mock.patch.object(ma, "tagmender_originals", return_value=hist):
            self.assertIsNotNone(eng._known_from_own_tags(out, files, base))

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
