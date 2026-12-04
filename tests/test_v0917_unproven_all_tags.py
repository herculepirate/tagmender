"""An unproven album (its pressing not proven by your copy) carries every tag that is not one
pressing's (user, 2026-12-03: "ensure ALL possible tags for releases not id'd"):

- MED-26: Media is your copy's own (a rip log, a disc TOC, whole CD sectors, a vinyl rip, a download's
  shop tags) - as the Discogs Enrichment plugin writes it; never the tied pressings' own.
- LBL-3: the label every release of the album has (each version of its Discogs master) is the album's.
- REC-9: the recordings are the album's when every MusicBrainz release of the group with as many
  tracks has the same ones - whatever Discogs pressings tie (Michael Angelo Batio - Tradition).
- MBW-1: an unproven album Discogs found, with no MusicBrainz release of your pressing, takes the
  album's MusicBrainz tags (release group, artists, recordings) from the group's original in what
  your copy was made from (Michael Lee Firkins - Michael Lee Firkins)."""
import os as _os
import sys
import tempfile as _tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_os.environ.setdefault("XDG_CONFIG_HOME", _tempfile.mkdtemp(prefix="tm-config-"))
_os.environ.setdefault("XDG_STATE_HOME", _tempfile.mkdtemp(prefix="tm-state-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import engine  # noqa: E402
import levels  # noqa: E402
import match_core as mc  # noqa: E402


def versions(*labels, pages=1):
    return {"pagination": {"pages": pages}, "versions": [{"id": i, "label": lab} for i, lab in enumerate(labels)]}


class OneAlbumLabel(unittest.TestCase):
    def test_every_version_on_one_label(self):
        self.assertEqual(mc.one_album_label(versions("M.A.C.E. Music", "M.A.C.E. Music")), "M.A.C.E. Music")
        self.assertEqual(mc.one_album_label(versions("Shrapnel Records", "Shrapnel Records (2)")), "Shrapnel Records")

    def test_several_labels_none_or_unread(self):
        self.assertEqual(mc.one_album_label(versions("M.A.C.E. Music", "Topline Music")), "")
        self.assertEqual(mc.one_album_label(versions("Not On Label (Self-released)", "Not On Label (Self-released)")), "")
        self.assertEqual(mc.one_album_label(versions("A", "")), "")
        self.assertEqual(mc.one_album_label(versions("A", "A", pages=2)), "")
        self.assertEqual(mc.one_album_label({}), "")
        self.assertEqual(mc.one_album_label(None), "")


def album_only(info, label="", target=None):
    p = SimpleNamespace(targets=[dict(target or {"album": ["Tradition"], "date": ["2000-01-01"], "originaldate": ["2000"],
                                                 "label": ["M.A.C.E. Music"], "releasecountry": ["US"],
                                                 "media": ["CD"], "discogs_master_id": ["2305948"]})],
                        source_dir="/x", provenance={}, why=[], release_id="x", url="")
    eng = engine.Engine.__new__(engine.Engine)
    eng._tied_recordings_agree = lambda *a: False
    eng._album_label = lambda master: label
    return eng._album_only(p, info).targets[0]


CDS = [{"source": "discogs", "id": "1", "label": "M.A.C.E. Music", "country": "US", "formats": ["cd"], "year": 2000,
        "layout": [12]},
       {"source": "discogs", "id": "2", "label": "Topline Music", "country": "Hong Kong", "formats": ["cd"],
        "year": 2000, "layout": [12]}]


class UnprovenMediaAndLabel(unittest.TestCase):
    def test_media_is_your_copys(self):
        t = album_only({"tied": CDS, "unproven": True, "source": "cd"})
        self.assertEqual(t.get("media"), ["CD"])
        self.assertNotIn("releasecountry", t)
        self.assertNotIn("label", t)                       # (two labels: none is the album's)
        self.assertIn("media", t.get("~shared_pressing") or ())
        vinyl = [dict(x, formats=["vinyl"]) for x in CDS]
        self.assertEqual(album_only({"tied": vinyl, "unproven": True, "source": "vinyl"}).get("media"), ["Vinyl"])

    def test_no_media_when_your_copy_does_not_say(self):
        """(the pressings' own media is not your copy's: PRF-1 E, an MP3 download's on your FLACs)"""
        self.assertNotIn("media", album_only({"tied": CDS, "unproven": True, "source": ""}))
        downloads = [dict(x, formats=["digital"]) for x in CDS]
        self.assertNotIn("media", album_only({"tied": downloads, "unproven": True, "source": ""}))

    def test_the_albums_label(self):
        t = album_only({"tied": CDS, "unproven": True, "source": "cd"}, label="M.A.C.E. Music")
        self.assertEqual(t.get("label"), ["M.A.C.E. Music"])
        self.assertIn("label", t.get("~shared_pressing") or ())

    def test_written_at_the_album_only_tier(self):
        """levels.restrict keeps them on an album-only album (the ~shared_pressing mark)."""
        t = album_only({"tied": CDS, "unproven": True, "source": "cd"}, label="M.A.C.E. Music")
        out = levels.restrict(t, {"tag_level": "enthusiast"}, "album_only")
        self.assertEqual(out.get("media"), ["CD"])
        self.assertEqual(out.get("label"), ["M.A.C.E. Music"])
        self.assertNotIn("releasecountry", out)
        self.assertNotIn("catalognumber", out)


def scored(src, rid, artist_sim, conf=100.0, title="Tradition"):
    return {"confidence": conf, "tracks_ok": True, "dur_frac": 1.0, "artist_sim": artist_sim,
            "cand": {"source": src, "id": rid, "title": title, "tracks": [{}] * 12, "formats": ["cd"]}}


class TiedPressingsOfTheAlbumsArtist(unittest.TestCase):
    """TIE-8: another artist's album of the same title and length is no tied pressing."""
    CFG = {"auto_min_confidence": 90, "auto_min_duration_frac": 0.8, "auto_min_margin": 8}

    def test_another_artists_album_left_out(self):
        best = scored("discogs", "8404708", 1.0)
        final = {"status": "review", "best": best,
                 "why": ["runner-up 20301994 within 0.0 points (likely another pressing)"],
                 "scored": [best, scored("discogs", "20301994", 0.75, 99.0),
                            scored("mb", "elden-calder", 0.1, 98.0, "(tradition)")]}
        ids = [t["id"] for t in mc.album_only(final, self.CFG)["tied"]]
        self.assertEqual(ids, ["8404708", "20301994"])


def group(*recs, whole=True):
    return {"ids": {f"r{i}" for i in range(len(recs))}, "whole": whole,
            "pressings": [{"id": f"r{i}", "tracks": [{"recording": x} for x in r]} for i, r in enumerate(recs)]}


class RecordingsOfTheAlbum(unittest.TestCase):
    def agree(self, grp, tied=()):
        eng = engine.Engine.__new__(engine.Engine)
        eng.use_mb, eng.http = True, None
        targets = [{"musicbrainz_albumid": ["r0"], "musicbrainz_releasegroupid": ["g"]}]
        with mock.patch.object(engine, "_mb_group", return_value=grp):
            return eng._tied_recordings_agree(list(tied), targets)

    def test_discogs_ties_and_one_musicbrainz_release(self):
        self.assertTrue(self.agree(group(["a", "b"])))
        self.assertTrue(self.agree(group(["a", "b"], ["a", "b"], ["x", "y", "z"]),
                                   [{"source": "discogs", "id": "8404708"}]))

    def test_a_release_with_other_recordings_or_the_group_unread(self):
        self.assertFalse(self.agree(group(["a", "b"], ["a", "c"])))
        self.assertFalse(self.agree(group(["a", "b"], whole=False)))
        self.assertFalse(self.agree(group(["a", ""])))


class AlbumMusicBrainzPick(unittest.TestCase):
    def pick(self, out, link=None, grp=None, n=9):
        eng = engine.Engine.__new__(engine.Engine)
        eng.dm, eng.use_discogs, eng.token = object(), True, ""
        answers = {"discogs": {"master_id": 315654}, "mb": link or {}}
        eng.http = SimpleNamespace(get_json=lambda url, host: answers[host])
        with mock.patch.object(mc, "original_mb_release", side_effect=lambda h, rid, kind, n: {"id": "orig-" + rid}), \
                mock.patch.object(engine, "_mb_group", return_value=grp), \
                mock.patch.object(engine, "_copy_made_from", return_value="cd"):
            return eng._album_mb_pick(out, {}, n, "3355006")

    def test_a_scored_musicbrainz_release_of_the_album(self):
        out = {"mb_scored": [
            {"id": "other-album", "confidence": 90, "tracks_ok": True, "artist_sim": 1.0, "title_sim": 0.3, "n_tracks": 9},
            {"id": "jp-cd", "confidence": 80, "tracks_ok": True, "artist_sim": 1.0, "title_sim": 1.0, "n_tracks": 9},
            {"id": "more-tracks", "confidence": 99, "tracks_ok": True, "artist_sim": 1.0, "title_sim": 1.0,
             "n_tracks": 12}]}
        self.assertEqual(self.pick(out), "orig-jp-cd")

    def test_the_group_musicbrainz_links_to_the_master(self):
        link = {"relations": [{"target-type": "release_group", "release_group": {"id": "rg"}}]}
        grp = {"pressings": [{"id": "lp", "tracks": [{}] * 10}, {"id": "cd", "tracks": [{}] * 9}]}
        self.assertEqual(self.pick({"mb_scored": []}, link, grp), "orig-cd")
        self.assertEqual(self.pick({"mb_scored": []}, {"relations": []}, grp), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
