# tools/align_run.py (ARCHITECTURE_V2 1d): the Picard plugin's release choice against TagMender's
# on the same recorded evidence. Synthetic data only: no library, no credentials, no network.
# The end-to-end check needs the plugin's checkout beside the repository (skipped without it);
# the plugin is only read (imported as a package, no bytecode written).
import os as _os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_replay_harness as h  # noqa: E402  (its isolated XDG folders, fixtures and fake MusicBrainz)

rl = h.rl
ma = h.ma


def _import_align_run():
    env = dict(_os.environ)
    argv = sys.argv[:]
    sys.argv = [sys.argv[0]]
    try:
        import align_run as ar
    finally:
        sys.argv = argv
        _os.environ.clear()
        _os.environ.update(env)
    return ar


ar = _import_align_run()


class AlignPieces(unittest.TestCase):
    def test_compare(self):
        # (decision 22 step 1: compare() judges releases, tier, pressing label and proof rank, and a
        # recording miss makes the row inconclusive - the full contract: tests/test_alignment_gate.py)
        tm = {"tier": "exact", "pressing": "proven", "mb": "m1", "discogs": "11", "proof": 2}
        same = ar.compare(tm, {"mb": "m1", "discogs": "11", "outcome": "auto", "proof": 2})
        self.assertEqual((same["verdict"], same["differs"]), ("agree", []))
        other = ar.compare(tm, {"mb": "m2", "discogs": "", "outcome": "album_only"})
        self.assertEqual((other["verdict"], other["differs"]),
                         ("disagree", ["musicbrainz", "discogs", "tier", "pressing"]))
        self.assertEqual(ar.compare(tm, {"mb": "m1", "discogs": "11", "outcome": "auto", "proof": 2,
                                         "misses": ["x"]})["verdict"], "inconclusive")

    def test_recorded_http_answers_only_the_recording(self):
        rec = rl.Recording({"http": {
            "https://api.discogs.com/releases/5": {"host": "discogs", "body": '{"id": 5, "title": "T"}'},
            "https://musicbrainz.org/ws/2/x": {"host": "mb", "error": ["outage", "503"]},
            "https://musicbrainz.org/ws/2/y": {"host": "mb", "none": True}}})
        http = ar.RecordedHttp(rec)
        self.assertEqual(http.get_json("https://api.discogs.com/releases/5", "discogs"), {"id": 5, "title": "T"})
        self.assertEqual(http.releases, {"5": {"id": 5, "title": "T"}})
        self.assertIsNone(http.get_json("https://musicbrainz.org/ws/2/x", "mb"))
        self.assertEqual(http.unavailable, {"mb"})
        self.assertIsNone(http.get_json("https://musicbrainz.org/ws/2/y", "mb"))
        self.assertEqual(http.get_text("https://db.cue.tools/z", "ctdb"), "")
        self.assertEqual(http.misses, ["ctdb https://db.cue.tools/z"])
        self.assertEqual(rec.miss_count, 0)                  # (the plugin's misses are its own)

    def test_mb_facts_and_node(self):
        node = h.mb_release()
        node["media"] = node["media"] * 2
        self.assertEqual(ar.mb_facts(node), {"barcode": "5012345678900", "catalognumber": "HR 001",
                                             "date": "2001-05-01", "releasecountry": "GB", "media": "2×CD"})
        rec = rl.Recording({"http": {
            f"https://musicbrainz.org/ws/2/release/{h.RID}?inc=labels&fmt=json": {"host": "mb", "body": '{"id": "a"}'},
            f"https://musicbrainz.org/ws/2/release/{h.RID}?inc=recordings+url-rels&fmt=json":
                {"host": "mb", "body": '{"id": "b", "media": [{}]}'}}})
        self.assertEqual(ar.mb_node(rec, h.RID)["id"], "b")
        self.assertEqual(ar.mb_node(rec, "other"), {})

    def test_recorded_scans(self):
        self.assertIsNone(ar.recorded_scans(rl.Recording(), ""))
        rec = rl.Recording({"ocr": {"text-p3-eng:abc": '"SIDE ONE\\n7E-1101-A"',
                                    "barcodes4:abc": '{"codes": ["5012345678900"], "from": {}}'}})
        s = ar.recorded_scans(rec, "docs")
        self.assertEqual((s["ok"], s["page_text"], s["ocr_barcodes"], s["docs_text"]),
                         (True, "SIDE ONE\n7E-1101-A", ["5012345678900"], "docs"))

    def test_tagmender_albums(self):
        plan = {"albums": [
            {"identification": {"tier": "exact", "provider": "musicbrainz", "release_id": h.RID}, "files": [
                {"src": "/a/1.flac", "changes": {"discogs_release_id": ["77"], "discogs_master_id": ["9"]}}]},
            {"identification": {"tier": "exact", "provider": "discogs", "release_id": "88"},
             "files": [{"src": "/b/1.flac", "changes": {}}]},
            {"status": "ignored", "files": [{"src": "/c/1.flac"}]}, {"files": []}]}
        got = ar.tagmender_albums(plan)
        self.assertEqual([(a["tier"], a["mb"], a["discogs"], a["discogs_master"], a["paths"]) for a in got],
                         [("exact", h.RID, "77", "9", ["/a/1.flac"]), ("exact", "", "88", "", ["/b/1.flac"])])


@unittest.skipUnless((ar.PLUGIN_DEFAULT / "discogs_decide.py").is_file(), "the Picard plugin's checkout is not here")
class AlignEndToEnd(h.ReplayHarness):
    def test_one_case_both_sides_from_the_recording(self):
        cid = "synthetic-align"
        cdir = Path(h._tempfile.mkdtemp(prefix="tm-align-home-")) / "cases" / cid
        skel = rl.capture_skeleton(self.folder, cdir)
        rl.write_json(cdir / "skeleton.json", skel)
        case = dict(self._case(skel, cdir), id=cid)
        rec, calls = rl.Recording(), []
        with mock.patch.object(ma.Http, "_fetch", h.fake_fetch(calls)):
            with rl.CaseSession(case, rec, "record", self.tmp / "w1") as s:
                rl.plan_variants(case, skel, cdir, self.tmp / "w1" / "trees", s.make_engine, originals=self.folder,
                                 rec=rec, mode="record", progress=lambda *a: None)
                case["settings"] = s.snap
        rl.write_json(cdir / "case.json", case)
        rl.write_json(cdir / "record.json.gz", rec.as_dict())
        P = ar.load_plugin(ar.PLUGIN_DEFAULT)
        before = {p for p in Path(P.folder).rglob("__pycache__")}
        with mock.patch.object(ma.Http, "_fetch", h.no_fetch):
            r = ar.align_case(P, cdir, self.tmp / "al", "no_ids", True)
        self.assertIsNone(r["error"])
        self.assertEqual(len(r["albums"]), 1)
        row = r["albums"][0]
        # (no IDs: found by names and lengths, its pressing not proven - no release named, ORG-1)
        self.assertEqual((row["tagmender"]["tier"], row["tagmender"]["mb"]), ("album_only", ""))
        self.assertEqual(row["plugin"]["mb_matched_from"], "owner_tags")      # (the owner's files carry it)
        self.assertEqual(row["plugin"]["mb_matched"], h.RID)
        # (its files' lengths give a disc ID: the plugin searches Discogs, which this profile never
        # asked - each a miss, answered "nothing there": no Discogs release found)
        pl = row["plugin"]
        self.assertEqual((pl["status"], pl["outcome"], pl["discogs"], pl["mb"], pl["proven"]),
                         ("nomatch", "nomatch", "", h.RID, False), {k: v for k, v in pl.items() if k != "trace"})
        self.assertIn("discogs https://api.discogs.com/database/search?type=release&per_page=15&release_title="
                      "Glass%20Harbour", pl["misses"])
        # (decision 22 step 1: the plugin asked what the recording lacks - inconclusive, never judged)
        self.assertEqual(row["compare"]["verdict"], "inconclusive")
        self.assertEqual((row["files"], row["tm_misses"], row["plugin_misses"]), (3, 0, len(pl["misses"])))
        s = ar.summarize([r])
        self.assertEqual((s["cases"], s["cases_fully_offline"], s["all"]["albums"], s["all"]["verdict"],
                          s["fully_offline"]["albums"]), (1, 0, 1, {"inconclusive": 1}, 0))
        self.assertIn("| Glass Harbour", ar.report_md(s, [dict(r, name="Glass Harbour")], "no_ids", P.folder))
        self.assertEqual({p for p in Path(P.folder).rglob("__pycache__")}, before)   # (the plugin only read)

    # (the harness's own tests are run by its file)
    test_capture_rebuild_replay_and_score = None
    test_recapture_missing_fetches_only_what_the_replay_missed = None
    test_capture_gives_a_recorded_url_answer_without_asking_again = None
    test_capture_never_records_local_musicbrainz_answers = None
    test_not_idempotent_with_misses_is_inconclusive = None
    test_run_report_counts_inconclusive_apart = None
    test_scoring_catches_a_split_a_hold_and_a_wrong_release = None
    test_urls_never_keep_a_credential = None


if __name__ == "__main__":
    unittest.main()
