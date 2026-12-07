# HF-4 / REL-2 (review 2026-12-07; docs/MATCHING_RULES.md): while the preferred database does not
# answer, an album decided from the other one is written album-wide only (HF-4) - so it makes no
# pressing claim either: no TAGMENDER_PRESSING "catalogue"/"inferred" and no TAGMENDER_NOTES naming
# the other database's pick (REL-2 marks a tier only on the release actually written). And such a
# closest is never filed on it, a folder's versions split by it neither (OUT-2, 1b item 4b).
# Mocked answers, generated audio only; no real album or artist.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import plan as pl  # noqa: E402

PICK_NOTE = "release by catalogue number: discogs 905 (CD; GB; 1999; ABC 123); also on discogs 906"


class HF4_NoPressingClaim(te.Base):
    def setUp(self):
        super().setUp()
        (self.tmp / "filed").mkdir(exist_ok=True)

    def eng(self, **kw):
        e = self.engine(te.FakeHttp(), operation="move", destination=str(self.tmp / "filed"),
                        source="musicbrainz_preferred", **kw)
        e.cfg["prefer_source"] = "musicbrainz"
        return e

    def exact(self, d, tier="catalogue", **kw):
        fs = [str(f) for f in sorted(d.glob("*.flac"))]
        return pl.Proposal(source_dir=str(d), files=fs, status="identified", tier="exact", confidence=99.0,
                           provider="discogs", release_id="905", provider_errors={"musicbrainz": "outage"},
                           targets=[{"album": ["Album H"], "barcode": ["123"], "catalognumber": ["ABC 123"],
                                     "discogs_release_id": ["905"]} for _ in fs],
                           names_proven=["album"], album_proven=True, pressing_tier=tier,
                           pressing_notes=PICK_NOTE, guessed={"ref": "905", "by": "catalogue number"},
                           guessed_pick=True, **kw)

    def test_HF4_a_catalogue_pick_of_the_other_database_writes_no_tier_and_no_pick_notes(self):
        for tier in ("catalogue", "inferred"):
            d = self.album("Band H", "Album H", folder=f"2005 - Album H {tier}")
            eng = self.eng()
            p = eng._closest_while_busy(self.exact(d, tier))
            self.assertEqual((p.tier, p.busy_closest, pl.pressing_tier_of(p)), ("album_only", "MusicBrainz", "original"))
            self.assertEqual((p.pressing_notes, p.guessed, p.guessed_pick), ("", {}, False))
            ch = pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]["files"][0]["changes"]
            self.assertNotIn("tagmender_pressing", ch, tier)
            self.assertNotIn("tagmender_notes", ch, tier)
            for k in ("barcode", "catalognumber", "discogs_release_id"):
                self.assertNotIn(k, ch, (tier, k))


class OUT2_SplitVersionsNeverFiled(te.Base):
    def test_OUT2_a_closest_split_into_versions_is_never_filed_on_it(self):
        filed = self.tmp / "filed"
        filed.mkdir()
        d = self.album("Band H", "Album H", n=4)
        fs = [str(f) for f in sorted(d.glob("*.flac"))]
        self_eng = self.engine(te.FakeHttp(), operation="move", destination=str(filed))
        words = "MusicBrainz (preferred in Sources) did not answer (outage): decided from Discogs (HF-4)"

        def version(files, rid, title):
            return pl.Proposal(source_dir=str(d), files=files, status="identified", tier="album_only",
                               confidence=89.9, provider="discogs", release_id="",
                               targets=[{"album": [title], "albumartist": ["Band H"], "title": [Path(f).stem]}
                                        for f in files],
                               kept_in_place=words, busy_closest="MusicBrainz",
                               reason_codes=["musicbrainz_unavailable"])
        props = [version(fs[:2], "905", "Album H"), version(fs[2:], "906", "Album H (Live)")]
        for k, q in enumerate(props):          # (as engine._as_split makes a folder's versions)
            q.split = {"of": str(d), "parent": str(d.parent), "index": k, "count": 2,
                       "others": [f for j, x in enumerate(props) if j != k for f in x.files], "own_dirs": [],
                       "why": "2 versions of this album were in one folder"}
        plan = pl.build(props, self_eng.profile, "job", extra_roots=[self.lib])
        files = [fe for a in plan["albums"] for fe in a["files"]]
        self.assertEqual(len(files), 4, plan["albums"])
        self.assertEqual([(fe["op"] != "move", fe["dst"]) for fe in files], [(True, fe["src"]) for fe in files],
                         [a["notes"] for a in plan["albums"]])


if __name__ == "__main__":
    unittest.main()
