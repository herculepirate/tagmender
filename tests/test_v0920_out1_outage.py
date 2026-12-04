"""OUT-1 (user, 2026-12-04: "you found a release that fits it 100% and yet you held back. You should
have tagged it without the release info and with a note"): an album the databases established while
MusicBrainz or Discogs did not answer is written - its album-only or Partial tags, never a pressing's -
with a note saying which database did not answer, and the watcher looks it up again soon (as an
outage's album), when its pressing may be proven. Morse / Portnoy / George - Cover To Cover Anthology
and Motorpsycho - Lobotomizer were left Unresolved while MusicBrainz was busy."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import engine  # noqa: E402
import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import profiles as pf  # noqa: E402
import watcher  # noqa: E402
import web_tag  # noqa: E402


def prop(tier, errors):
    return pl.Proposal(source_dir="/x", files=[], status="identified" if tier != "unresolved" else "unresolved",
                       tier=tier, provider_errors=errors)


class OutageNote(unittest.TestCase):
    def test_an_album_only_album_written_during_an_outage_says_so(self):
        p = engine._outage_noted(prop("album_only", {"musicbrainz": "rate_limited"}))
        self.assertTrue(any("MusicBrainz did not answer (rate limited)" in w and "(OUT-1)" in w for w in p.why))
        self.assertEqual(p.notes, p.why[-1:])
        engine._outage_noted(p)
        self.assertEqual(sum("(OUT-1)" in w for w in p.why), 1)          # (once)

    def test_no_note_for_an_exact_match_an_unresolved_album_or_a_clue(self):
        for p in (prop("exact", {"musicbrainz": "outage"}), prop("unresolved", {"musicbrainz": "outage"}),
                  prop("partial", {"acoustid": "outage"}), prop("partial", {})):
            self.assertFalse(any("(OUT-1)" in w for w in engine._outage_noted(p).why or []))


class RetriedSoon(unittest.TestCase):
    def status(self, p, tier):
        w = watcher.Watcher.__new__(watcher.Watcher)
        prof = pf.from_dict({"name": "x", "version": 3})
        a = {"status": "planned", "identification": {"tier": tier}}
        return w._status_of(a, p, "done", prof)

    def test_written_during_an_outage_retried_as_an_outage(self):
        self.assertEqual(self.status(prop("album_only", {"musicbrainz": "rate_limited"}), "album_only"),
                         "provider_error")
        self.assertEqual(self.status(prop("partial", {"discogs": "outage"}), "partial"), "provider_error")

    def test_an_exact_match_or_no_outage_as_before(self):
        self.assertEqual(self.status(prop("exact", {"musicbrainz": "outage"}), "exact"), "done")
        self.assertEqual(self.status(prop("album_only", {}), "album_only"), "partial")


class ArtistIdsDuringAnOutage(unittest.TestCase):
    def test_a_busy_database_leaves_the_id_empty_and_remembers_nothing(self):
        def busy(url, host):
            raise ma.ProviderUnavailable(host, "rate_limited", "HTTP 503")
        cache = {}
        self.assertEqual(web_tag.artist_ids(SimpleNamespace(get_json=busy), "Motorpsycho", cache, "Lobotomizer",
                                            "token", 1991), ("", ""))
        self.assertFalse(any(v for v in cache.values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
