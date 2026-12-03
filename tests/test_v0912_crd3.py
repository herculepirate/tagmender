# -*- coding: utf-8 -*-
"""0.9.12, CRD-3: the credits Discogs lists under a track itself (a tracklist entry's own
extraartists) are that track's - read as a release credit naming it (CRD-1), pooled (CRD-2) - and
a Featuring credit joins the track's artist. Neither tool read them: Nick Mulvey - First Mind lost
every player, Low Roar - Inure's "Low Roar & Emma Lindström" became "Low Roar"."""

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "plugins_builtin" / "discogs"))

import discogs_mapping as dm  # noqa: E402


def credit(name, role, tracks=""):
    return {"name": name, "anv": "", "join": "", "role": role, "tracks": tracks}


def track(pos, title, *credits, artists=None):
    t = {"type_": "track", "position": pos, "title": title, "extraartists": list(credits)}
    if artists:
        t["artists"] = [{"name": a, "anv": "", "join": ""} for a in artists]
    return t


INURE = {"id": 1, "artists": [{"name": "Low Roar", "anv": "", "join": ""}],
         "extraartists": [credit("Andrew Scheps", "Mixed By")],
         "tracklist": [track("1", "Time & Space"), track("2", "A Way Out"),
                       track("3", "Do You Miss Me?", credit("Emma Lindström", "Featuring")),
                       track("4", "The Shepherd", credit("Izzi Dunn", "Cello"), credit("Mike Lindsay", "Mixed By"))]}


def fields(release):
    return [dm.extract_track_fields(t, i + 1, 4) for i, t in enumerate(dm.parse_discs(release)[0]["tracks"])]


class CRD3_TracksOwnCredits(unittest.TestCase):
    def test_a_tracks_own_credit_is_written_on_it_only(self):
        f = fields(INURE)
        self.assertEqual(f[3].get("performer:cello"), ["Izzi Dunn"])
        self.assertNotIn("performer:cello", f[0])

    def test_the_tracks_tag_keeps_the_albums_names_beside(self):
        self.assertEqual(fields(INURE)[3].get("mixer"), ["Andrew Scheps", "Mike Lindsay"])

    def test_a_scope_exists_for_a_release_with_own_credits_only(self):
        self.assertIsNotNone(dm.track_credit_scope(dict(INURE, extraartists=[])))

    def test_sub_tracks_credits_are_theirs(self):
        idx = {"type_": "index", "position": "", "title": "Suite",
               "sub_tracks": [track("5a", "I", credit("A Player", "Oboe")), track("5b", "II")]}
        named = dm.track_own_credits([idx])
        self.assertEqual([(c["name"], n) for c, n in named], [("A Player", {"5a"})])

    def test_a_track_without_a_position_is_left_off(self):
        self.assertEqual(dm.track_own_credits([track("", "X", credit("A", "Bass"))]), [])

    def test_pooled_too(self):
        other = dict(INURE, id=2, extraartists=[])
        per, _wide = dm.pooled_track_credits(["Time & Space", "A Way Out", "Do You Miss Me?", "The Shepherd"],
                                             [other])
        self.assertEqual(per[3].get("performer:cello"), ["Izzi Dunn"])


class CRD3_Featuring(unittest.TestCase):
    def test_a_featuring_credit_joins_the_tracks_artist(self):
        f = fields(INURE)
        self.assertEqual(f[2]["artist"], "Low Roar feat. Emma Lindström")
        self.assertNotIn("artist", f[0])                    # (the release artist applies)

    def test_featuring_is_no_performer(self):
        self.assertFalse(any(k.startswith("performer:featuring") for f in fields(INURE) for k in f))
        self.assertEqual(dm.extract_credits([credit("X", "Featuring, Vocals")]), {"performer:vocals": ["X"]})

    def test_a_release_credit_naming_the_track_features_too(self):
        rel = dict(INURE, extraartists=[credit("Guest", "Featuring", "2")])
        self.assertEqual(fields(rel)[1]["artist"], "Low Roar feat. Guest")

    def test_the_tracks_own_artist_is_the_base(self):
        rel = dict(INURE, tracklist=[track("1", "A", credit("C", "Featuring"), artists=["B"])])
        self.assertEqual(dm.extract_track_fields(dm.parse_discs(rel)[0]["tracks"][0], 1, 1)["artist"], "B feat. C")

    def test_an_artist_already_named_is_not_featured_again(self):
        rel = dict(INURE, tracklist=[track("1", "A", credit("C", "Featuring"), artists=["B & C"])])
        self.assertEqual(dm.featured_artist(rel["tracklist"][0], rel, dm.track_credit_scope(rel)), "")

    def test_the_engine_writes_it(self):
        import engine
        src = Path(engine.__file__).read_text(encoding="utf-8")
        self.assertIn("dm.featured_artist(entry, det, scope)", src)
        self.assertIn("dm.track_own_credits(det.get(\"tracklist\"))", src)


class CRD3_Settled(unittest.TestCase):
    def meta(self, **tags):
        import engine
        return engine.Meta({k: v if isinstance(v, list) else [v] for k, v in tags.items()})

    def test_musicbrainz_artist_featuring_more_is_kept_with_its_ids(self):
        mb = dict(artist="Low Roar", artists="Low Roar", musicbrainz_artistid="id-lr", artistsort="Low Roar")
        m = self.meta(**mb)
        before = dm.snapshot_artist_credits(m)
        m["artist"] = ["Low Roar feat. Emma Lindström"]
        m["artistsort"] = ["Low Roar feat. Emma Lindström"]
        dm.settle_artist_credits(m, before, {"artist", "artistsort"}, True, None)
        self.assertEqual(m.getall("artist"), ["Low Roar feat. Emma Lindström"])
        self.assertEqual(m.getall("musicbrainz_artistid"), ["id-lr"])
        self.assertEqual(m.getall("artists"), ["Low Roar"])

    def test_another_artist_still_gets_musicbrainz_names(self):
        m = self.meta(artist="Low Roar", artists="Low Roar", musicbrainz_artistid="id-lr")
        before = dm.snapshot_artist_credits(m)
        m["artist"] = ["Someone Else feat. Emma Lindström"]
        dm.settle_artist_credits(m, before, {"artist"}, True, None)
        self.assertEqual(m.getall("artist"), ["Low Roar"])


if __name__ == "__main__":
    unittest.main()
