"""0.9.9: the remaining differences between TagMender 0.9.7 and the Discogs Enrichment plugin
0.17.13 on the user's albums (2026-12-02).
- PRF-7: the matcher's combined pick (a Discogs release with its MusicBrainz twin) whose Discogs
  half your copy's format contradicts: MusicBrainz's pressing, the album's Discogs tags only
  (Low Roar - ross.).
- ALB-7: an album proven (ALB-6's proof) has the album-wide fields TagMender writes - genre, dates,
  credits - replace the file's whatever the replace threshold (Nick Mulvey - First Mind 24-96).
- MED-8a: a Various Artists album that is also hi-res, a vinyl or tape rip: Grouping holds both
  "Compilation" and the copy's mark, the compilation first.
- CRD-2: a credit a Discogs release scopes to tracks is never lost - on the matching tracks by
  position, else by title, else album-wide (Hollow Coves - Nothing To Lose, Daniel Rossen -
  Silent Hour Golden Mile).
Mocked provider answers only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest  # noqa: E402
from unittest import mock  # noqa: E402

import marks  # noqa: E402
import match_core as mc  # noqa: E402
import plan as pl  # noqa: E402
import profiles as pf  # noqa: E402

from test_partial import MB_BEST, ma  # noqa: E402
from test_v0907_proven_mb import CFG, DG_PRESSING, _album, _cand, _Proven  # noqa: E402
from test_v0902_org1 import _Fixture  # noqa: E402


class PRF7_CombinedPickOfAnotherKind(_Proven):
    def http_mp3(self):
        http = self.setup_http(with_mb=True)
        http.dg[900]["formats"] = [{"name": "File", "qty": "3", "descriptions": ["MP3", "Album"]}]
        return http

    def combined(self):
        # (the matcher's own pick: Discogs 900 with its MusicBrainz twin mb-a, "musicbrainz+discogs")
        return dict(MB_BEST, source="discogs", id=900, mb_id="mb-a", discogs_id="", confidence=95.0,
                    url="https://www.discogs.com/release/900")

    def test_PRF7_combined_pick_whose_discogs_half_is_an_mp3_download_writes_musicbrainz_pressing(self):
        p, plan = self.identify(self.http_mp3(), self.proven_out(self.combined()))
        t = p.targets[0]
        changes = plan["albums"][0]["files"][0]["changes"]
        self.assertEqual(p.tier, "exact")
        for where in (t, changes):
            for k in DG_PRESSING:
                self.assertNotIn(k, where)
            self.assertNotIn("discogs_format_descriptions", where)
            self.assertNotIn("discogs_pressing", where)
        self.assertEqual(t.get("musicbrainz_albumid"), ["mb-a"])
        self.assertEqual(t.get("media"), ["CD"])                          # (MusicBrainz's, proven)
        self.assertEqual(t.get("label"), ["Label MB"])
        self.assertEqual(t.get("discogs_master_id"), ["500"])             # (the album's, pooled)
        self.assertEqual(t.get("performer:bass"), ["Jon Bass"])
        self.assertNotIn("discogs.com/release/900", p.url)
        self.assertTrue(any("PRF-7" in w for w in p.why), p.why)

    def test_PRF7_combined_pick_of_your_copys_kind_is_written_in_full(self):
        p, _plan = self.identify(self.setup_http(with_mb=True), self.proven_out(self.combined()))
        self.assertEqual(p.targets[0].get("discogs_release_id"), ["900"])


class ALB7_ProvenAlbumWideFields(_Proven):
    def prof(self, **fields):
        return pf.from_dict({"name": "x", "thresholds": {"replace_min_confidence": 90},
                             **({"field_policy": {"fields": fields}} if fields else {})})

    def test_ALB7_a_proven_albums_wide_fields_replace_yours_under_the_threshold(self):
        before = {"genre": ["Indie Folk"], "date": ["2013"], "originaldate": ["2013"], "producer": ["Me"],
                  "performer:guitar": ["Me"], "label": ["Old Label"]}
        target = {"genre": ["Folk"], "date": ["2014-05-05"], "originaldate": ["2014-05-05"],
                  "producer": ["Paul Epworth"], "performer:guitar": ["Nick Mulvey"], "label": ["New Label"]}
        prop = pl.Proposal(source_dir="d", files=[], names_proven=["album"], album_proven=True)
        ch, _rows = pl.diff_tags(before, target, self.prof(), 83.0, (), pl.proven_fields(prop))
        for k in ("genre", "date", "originaldate", "producer", "performer:guitar"):
            self.assertEqual(ch.get(k), target[k], k)
        self.assertNotIn("label", ch)                                   # (a pressing's: the threshold holds)
        # (not proven: kept, as before)
        ch, _rows = pl.diff_tags(before, target, self.prof(), 83.0, (),
                                 pl.proven_fields(pl.Proposal(source_dir="d", files=[], names_proven=["album"])))
        self.assertNotIn("genre", ch)
        # (your policies still decide)
        ch, rows = pl.diff_tags(before, target, self.prof(genre="fill_missing", date="preserve", producer="lock"),
                                83.0, (), pl.proven_fields(prop))
        for k in ("genre", "date", "producer"):
            self.assertNotIn(k, ch)

    def test_ALB7_classify_marks_the_album_proven(self):
        best = mc.classify([mc.score_candidate(_album(12), _cand(12), CFG)], CFG)["best"]
        self.assertTrue(best.get("album_proven"))
        self.assertTrue(ma.summarize({"best": best}).get("album_proven"))
        best = mc.classify([mc.score_candidate(_album(2), _cand(2), CFG)], CFG)["best"]
        self.assertFalse(best.get("album_proven"))                      # (CONF-1: a single's fingerprint)

    def plan_of(self, album_proven):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 83.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P", "names_proven": ["album"],
                "album_proven": album_proven}
        out = self.out(best)
        out["status"] = "auto"
        out["album_only"] = dict(out["album_only"], unproven=True)
        d = self.album(album="Band P", genre="Indie Folk")
        eng = self.engine(self.setup_http(), thresholds={"replace_min_confidence": 90})
        with mock.patch.object(ma, "process", return_value=out):
            p = eng.identify(eng.albums_in(d)[0])
            plan = eng.plan(d)
        return p, plan["albums"][0]["files"][0]["changes"]

    def test_ALB7_engine_writes_the_proven_albums_genre(self):
        p, changes = self.plan_of(True)
        self.assertTrue(p.album_proven)
        self.assertEqual(changes.get("genre"), ["Rock"])
        self.assertEqual(changes.get("album"), ["Album P"])              # (ALB-6, as before)
        _p, changes = self.plan_of(False)
        self.assertNotIn("genre", changes)


class MED8a_CompilationAndCopyMark(unittest.TestCase):
    def apply(self, target, on_disk, hd=True):
        with mock.patch.object(marks, "is_hd", return_value=hd), \
                mock.patch.object(marks.tagio, "read", return_value={"grouping": on_disk} if on_disk else {}):
            return marks.apply([target], ["/x/1.flac"], "/x/Album", {"marks": {"grouping": True}})[0]

    def test_MED8a_a_hires_compilation_has_both_marks_compilation_first(self):
        self.assertEqual(self.apply({"grouping": ["Compilation"]}, [])["grouping"], ["Compilation", "HD Audio"])
        # (a Grouping holding only the marks an earlier job wrote: completed)
        self.assertEqual(self.apply({"grouping": ["Compilation"]}, ["HD Audio"])["grouping"],
                         ["Compilation", "HD Audio"])
        self.assertEqual(self.apply({"grouping": ["Compilation"]}, ["Compilation"])["grouping"],
                         ["Compilation", "HD Audio"])

    def test_MED8a_your_own_grouping_and_one_mark_alone_as_before(self):
        self.assertEqual(self.apply({"grouping": ["Compilation"]}, ["Jazz"])["grouping"], ["Compilation"])
        self.assertEqual(self.apply({"grouping": ["Compilation"]}, [], hd=False)["grouping"], ["Compilation"])
        self.assertEqual(self.apply({}, [])["grouping"], ["HD Audio"])
        self.assertNotIn("grouping", self.apply({}, ["HD Audio"]))      # (MED-8: only where empty)

    def prof(self, **kw):
        return pf.from_dict(dict({"name": "x", "compilations": {"grouping": True}}, **kw))

    def test_MED8a_the_pair_replaces_tagmenders_marks_never_yours(self):
        pair = {"grouping": ["Compilation", "HD Audio"]}
        for before in ([], ["HD Audio"], ["Compilation"]):
            ch, _rows = pl.diff_tags({"grouping": before}, pair, self.prof(), 100.0)
            self.assertEqual(ch.get("grouping"), ["Compilation", "HD Audio"], before)
        ch, _rows = pl.diff_tags({"grouping": ["Jazz"]}, pair, self.prof(), 100.0)
        self.assertNotIn("grouping", ch)
        # (Grouping fill-only by your own policy: yours decides)
        mine = self.prof(field_policy={"fields": {"grouping": "fill_missing"}})
        ch, _rows = pl.diff_tags({"grouping": ["HD Audio"]}, pair, mine, 100.0)
        self.assertNotIn("grouping", ch)
        # (one mark alone never replaces another: MED-8 as before)
        ch, _rows = pl.diff_tags({"grouping": ["HD Audio"]}, {"grouping": ["Compilation"]}, self.prof(), 100.0)
        self.assertNotIn("grouping", ch)


class CRD2_PooledScopedCredits(_Fixture):
    """engine._with_pooled_credits / discogs_mapping.pooled_track_credits: Daniel Rossen - Silent Hour
    Golden Mile (Jonathan Low, "Recorded By" tracks 3 and 5 of another CD of the album)."""
    def http(self):
        http = self.setup_http()
        other = http.dg[902]
        for t, pos in zip(other["tracklist"], ("A1", "A2", "B1")):
            t["position"] = pos
        other["tracklist"].append({"type_": "track", "position": "B2", "title": "Vinyl Bonus", "duration": "0:40"})
        other["extraartists"] += [{"name": "Jon Low", "role": "Recorded By", "tracks": "B1"},
                                  {"name": "Bonus Guy", "role": "Guitar", "tracks": "B2"},
                                  {"name": "Nobody", "role": "Drums", "tracks": "C9"}]
        return http

    def test_CRD2_a_pooled_releases_scoped_credit_goes_on_your_track_of_its_title(self):
        best = {"source": "discogs", "id": 900, "url": "u", "confidence": 90.0, "notes": [], "mb_id": "",
                "discogs_id": "", "artist": "Band P", "title": "Album P"}
        p, _plan = self.identify(self.http(), self.out(best))
        self.assertEqual(p.tier, "album_only")
        t = p.targets
        # (902's B1 is "T2": your third track, the base's "T2 (Original Mix)"), the album's names beside
        self.assertEqual(t[2].get("engineer"), ["Bob Ludwig", "Jon Low"])
        self.assertEqual(t[0].get("engineer"), ["Bob Ludwig"])
        self.assertEqual(t[1].get("performer:saxophone"), ["Solo Guy"])          # (the base's own, CRD-1)
        # (a track none of yours: album-wide; one naming no track of its release: left off, CRD-1)
        for x in t:
            self.assertEqual(x.get("performer:guitar"), ["Bonus Guy"])
            self.assertNotIn("performer:drums", x)


if __name__ == "__main__":
    unittest.main()
