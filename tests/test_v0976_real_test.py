# The owner's real test (tools/real_test.py): random box sets and soundboards planned online,
# scored against the releases their ORIGINAL files name. This checks the ground truth and the
# scoring on a synthetic folder (tiny stand-in files written here): no library, no credentials,
# no network.
import os as _os
import tempfile as _tempfile

_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")
_os.environ["XDG_CACHE_HOME"] = _tempfile.mkdtemp(prefix="tm-cache-")
_os.environ["XDG_DATA_HOME"] = _tempfile.mkdtemp(prefix="tm-data-")
_os.environ["TAGMENDER_PACE_ALONE"] = "1"
_os.environ["TAGMENDER_NO_PLUGINS"] = "1"
_os.environ["TAGMENDER_REPLAY_HOME"] = _tempfile.mkdtemp(prefix="tm-replay-home-")

import shutil  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT, ROOT / "tools"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
_os.environ.setdefault("TAGMENDER_DISCOGS_PLUGIN", str(ROOT / "plugins_builtin" / "discogs"))

import real_test as rt  # noqa: E402
import replay_lib as rl  # noqa: E402
import tagio  # noqa: E402

BOX = "11111111-2222-3333-4444-555555555555"
OTHER_PRESSING = "aaaaaaaa-2222-3333-4444-555555555555"
OTHER_ALBUM = "bbbbbbbb-2222-3333-4444-555555555555"


def keys(prov, rid):
    """Which album each release is (AlbumKeys' stand-in)."""
    return {("mb", BOX): {"rg:rg-box", "master:77"}, ("mb", OTHER_PRESSING): {"rg:rg-box"},
            ("mb", OTHER_ALBUM): {"rg:rg-other"}, ("discogs", "900"): {"master:77"}}.get((prov, rid), set())


class RealTestScoring(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(_tempfile.mkdtemp(prefix="tm-realtest-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # a two-disc box naming one release (owner-confirmed) and a soundboard naming none
        box = self.tmp / "Box"
        for d in (1, 2):
            for t in (1, 2):
                p = box / f"CD{d}" / f"{t:02d} Song.flac"
                rl.write_tiny_flac(p, samples=44100 * 200, rate=44100, bits=16, channels=2, uniq=f"{d}{t}")
                tagio.write(str(p), {"album": "The Box", "albumartist": "Band", "title": f"Song {d}{t}",
                                     "discnumber": str(d), "tracknumber": str(t), "musicbrainz_albumid": BOX,
                                     "musicbrainz_releasegroupid": "rg-box", "tagmender": "Resolved"})
        sbd = self.tmp / "SBD"
        for t in (1, 2):
            p = sbd / f"{t:02d} Live.flac"
            rl.write_tiny_flac(p, samples=44100 * 300, rate=44100, bits=16, channels=2, uniq=f"s{t}")
            tagio.write(str(p), {"album": "1995-11-01 Delta Center", "artist": "Band", "title": f"Live {t}"})
        self.box_skel = rl.capture_skeleton(box, self.tmp / "case-box")
        self.sbd_skel = rl.capture_skeleton(sbd, self.tmp / "case-sbd")
        self.box_rels = sorted(e["rel"] for e in self.box_skel["files"] if e.get("kind") == "audio")
        self.sbd_rels = sorted(e["rel"] for e in self.sbd_skel["files"] if e.get("kind") == "audio")

    def tags(self, skel):
        return {e["rel"]: e.get("tags") or {} for e in skel["files"] if e.get("kind") == "audio"}

    def plan(self, rels, release="", provider="musicbrainz", tier="exact", dst="DEST/Band/The Box", ids=None,
             split=False, held=""):
        def album(files, rid):
            return {"status": "ready", "tier": tier, "provider": provider if rid else None, "release_id": rid,
                    "held": held, "held_ok": False, "why": ["because"], "reason_codes": [], "notes": [],
                    "files": [{"rel": r, "dst": f"{dst}/{Path(r).name}", "ids": dict(ids or {})} for r in files]}
        if split:
            half = len(rels) // 2
            return {"albums": [album(rels[:half], release), album(rels[half:], OTHER_ALBUM)], "provider_notes": {}}
        return {"albums": [album(rels, release)], "provider_notes": {}}

    def score(self, skel, kind, brief, variant="no_ids"):
        return rt.score_folder(kind, rt.ground_truth(skel), brief, self.tags(skel), variant, keys)

    def test_ground_truth_from_the_original_tags(self):
        box = rt.ground_truth(self.box_skel)
        self.assertEqual(len(box), 1)
        self.assertEqual(box[0]["mb"], [BOX])
        self.assertTrue(box[0]["resolved"])
        self.assertEqual(box[0]["rg"], ["rg-box"])
        self.assertIn("TAGMENDER=Resolved", rt.truth_text(box[0]))
        sbd = rt.ground_truth(self.sbd_skel)
        self.assertEqual([g["named"] for g in sbd], [False])
        self.assertEqual(rt.truth_text(sbd[0]), "none named")

    def test_PRF1_tagmenders_own_guess_is_no_ground_truth(self):
        # (Great Sessions, 2026-12-12: 0.9.40's guessed "Enigma" scored the right plan WRONG)
        for e in self.box_skel["files"]:
            if e.get("kind") == "audio":
                e["tags"] = dict(e["tags"], tagmender_pressing=["inferred"])
        (g,) = rt.ground_truth(self.box_skel)
        self.assertEqual((g["named"], g["mb"], g["discogs"], g["files"]), (False, [], [], self.box_rels))

    def test_a_folder_your_rules_exclude_is_not_counted(self):
        from unittest import mock
        import exclusions
        box = self.tmp / "Box [no vox]"
        shutil.copytree(self.tmp / "Box", box)
        with mock.patch.object(rt, "locate", return_value=("Any", [])):
            r = rt.run_folder(box, "box", self.tmp / "case-x", [], self.tmp / "none.sqlite", {}, None)
        self.assertEqual(r["status"], "excluded", r)
        self.assertIn(exclusions.load_rules()[0].name, r["error"])
        text = rt.report([r], "now", None)
        self.assertIn("| boxes right (right release) | 0/0 | 0/0 |", text)
        self.assertIn("| 1 | Box [no vox] | box | - | excluded | excluded |", text)

    def test_owners_correction_of_the_ground_truth(self):
        # the owner says the files name the wrong release: the corrected release is the one judged
        truth = rt.corrected_truth(rt.ground_truth(self.box_skel), {"discogs": ["1216703"], "why": "barcode"})
        self.assertEqual((truth[0]["mb"], truth[0]["discogs"], truth[0]["rg"]), ([], ["1216703"], ["rg-box"]))
        self.assertFalse(truth[0]["resolved"])
        self.assertIn("owner's correction: barcode", rt.truth_text(truth[0]))
        tags = self.tags(self.box_skel)
        right = rt.score_folder("box", truth, self.plan(self.box_rels, "1216703", provider="discogs"), tags, "as_is", keys)
        self.assertTrue(right["right"], right)
        old = rt.score_folder("box", truth, self.plan(self.box_rels, BOX), tags, "as_is", keys)
        self.assertFalse(old["right"], old)
        sbd = rt.corrected_truth(rt.ground_truth(self.sbd_skel), {"discogs": ["1"]})
        self.assertEqual([g["named"] for g in sbd], [False])          # (a folder naming none stays none)
        self.assertEqual(rt.corrected_truth(rt.ground_truth(self.box_skel), None)[0]["mb"], [BOX])

    def test_researched_truth_for_files_naming_none(self):
        # the owner 2026-12-09: look the right release up; a researched answer judges files naming none
        tags = self.tags(self.sbd_skel)
        truth = rt.corrected_truth(rt.ground_truth(self.sbd_skel), {"mb": [BOX], "researched": True, "why": "DGM"})
        self.assertEqual((truth[0]["named"], truth[0]["mb"]), (True, [BOX]))
        self.assertTrue(rt.score_folder("soundboard", truth, self.plan(self.sbd_rels, BOX), tags, "as_is", keys)["right"])
        self.assertFalse(rt.score_folder("soundboard", truth, self.plan(self.sbd_rels, "", tier="album_only"), tags, "as_is", keys)["right"])
        # researched "none": no release written is right, a release claimed is not - for a box too
        none = rt.corrected_truth(rt.ground_truth(self.box_skel), {"none": True, "researched": True, "why": "download"})
        self.assertTrue(none[0]["expect_none"])
        self.assertIn("no release (researched: download)", rt.truth_text(none[0]))
        btags = self.tags(self.box_skel)
        self.assertTrue(rt.score_folder("box", none, self.plan(self.box_rels, "", tier="album_only"), btags, "no_ids", keys)["right"])
        self.assertFalse(rt.score_folder("box", none, self.plan(self.box_rels, BOX), btags, "no_ids", keys)["right"])

    def test_box_verdicts(self):
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, BOX))
        self.assertTrue(r["right"])
        self.assertEqual(r["groups"][0]["verdict"], "right_release")
        # the same release group, another pressing: right album, not right
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, OTHER_PRESSING))
        self.assertEqual(r["groups"][0]["verdict"], "right_album")
        self.assertFalse(r["right"])
        self.assertIn("another pressing", r["groups"][0]["detail"])
        # a Discogs release of the same master
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, "900", provider="discogs"))
        self.assertEqual(r["groups"][0]["verdict"], "right_album")
        # a different album: WRONG
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, OTHER_ALBUM))
        self.assertEqual(r["groups"][0]["verdict"], "WRONG")
        # the box's discs planned apart, to two places
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, BOX, split=True))
        self.assertIn("split", r["groups"][0]["flags"])
        self.assertEqual(r["groups"][0]["verdict"], "WRONG")      # (half of it named another album)
        # one release, files planned to two places
        brief = self.plan(self.box_rels, BOX)
        brief["albums"][0]["files"][0]["dst"] = "DEST/Elsewhere/01 Song.flac"
        r = self.score(self.box_skel, "box", brief)
        self.assertEqual(r["groups"][0]["verdict"], "wrong_move")
        # held and unresolved
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, BOX, held="MusicBrainz busy"))
        self.assertEqual(r["groups"][0]["verdict"], "held")
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, "", tier="unresolved", dst="SRC"))
        self.assertEqual(r["groups"][0]["verdict"], "unresolved")
        # an unresolved album's closest candidate (shown for review, not written) is no claim
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, OTHER_ALBUM, tier="unresolved", dst="SRC"))
        self.assertEqual(r["groups"][0]["verdict"], "unresolved")
        self.assertEqual(r["groups"][0]["claimed"], [])
        # no release claimed (no_ids); in as_is the files' own IDs, kept, still name the release
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, "", tier="album_only"))
        self.assertEqual(r["groups"][0]["verdict"], "no_release")
        r = self.score(self.box_skel, "box", self.plan(self.box_rels, "", tier="album_only"), variant="as_is")
        self.assertEqual(r["groups"][0]["verdict"], "right_release")
        # ... unless the plan takes them off
        brief = self.plan(self.box_rels, "", tier="album_only", ids={"musicbrainz_albumid": []})
        r = self.score(self.box_skel, "box", brief, variant="as_is")
        self.assertEqual(r["groups"][0]["verdict"], "no_release")

    def test_box_of_albums_planned_as_releases(self):
        # a box folder whose files are four albums: four releases is no split, five would be
        skel = {"files": [{"rel": f"{d}/0{t}.flac", "kind": "audio",
                           "tags": {"album": f"Album {d}", "albumartist": "Band",
                                    "discogs_master_release_id": "55" if d == 1 else ""}}
                          for d in range(1, 5) for t in (1, 2)]}
        truth = rt.ground_truth(skel)
        self.assertEqual(len(truth), 4)
        self.assertEqual(truth[0]["master"], ["55"])            # (the Discogs plugin's master tag)
        brief = {"albums": [{"tier": "exact", "provider": "musicbrainz", "release_id": f"r{d}", "files":
                             [{"rel": f"{d}/0{t}.flac", "dst": f"DEST/Band/Album {d}/0{t}.flac", "ids": {}}
                              for t in (1, 2)]} for d in range(1, 5)]}
        sc = rt.score_folder("box", truth, brief, {}, "no_ids", None)
        self.assertEqual(sc["plan_releases"], 4)
        self.assertFalse(sc["box_split"])
        self.assertEqual({g["verdict"] for g in sc["groups"]}, {"claimed_unverified"})
        self.assertFalse(sc["right"])
        brief["albums"][0]["files"][1]["dst"] = "DEST/Band/Other/02.flac"
        brief["albums"].append({"tier": "exact", "provider": "musicbrainz", "release_id": "r9",
                                "files": [brief["albums"][0]["files"].pop()]})
        sc = rt.score_folder("box", truth, brief, {}, "no_ids", None)
        self.assertTrue(sc["box_split"])
        self.assertIn("split", sc["groups"][0]["flags"])

    def test_soundboard_verdicts(self):
        r = self.score(self.sbd_skel, "soundboard", self.plan(self.sbd_rels, "", tier="album_only"))
        self.assertTrue(r["right"])
        self.assertEqual(r["groups"][0]["verdict"], "no_release")
        r = self.score(self.sbd_skel, "soundboard", self.plan(self.sbd_rels, OTHER_ALBUM))
        self.assertFalse(r["right"])
        self.assertEqual(r["groups"][0]["verdict"], "WRONG")
        # a release ID written into the files is a claim too
        brief = self.plan(self.sbd_rels, "", tier="album_only", ids={"discogs_release_id": ["123"]})
        self.assertEqual(self.score(self.sbd_skel, "soundboard", brief)["groups"][0]["verdict"], "WRONG")
        # an error is never right
        r = self.score(self.sbd_skel, "soundboard", {"error": "boom"})
        self.assertFalse(r["right"])

    def test_a_soundboard_folder_naming_a_release_is_not_right_without_it(self):
        # (case 20: a live album in the soundboard pick whose files name a release - an official live
        # release, judged as a box: no release claimed is not right)
        truth = rt.ground_truth(self.box_skel)
        r = rt.score_folder("soundboard", truth, self.plan(self.box_rels, "", tier="album_only"),
                            self.tags(self.box_skel), "no_ids", keys)
        self.assertEqual(r["groups"][0]["verdict"], "no_release")
        self.assertFalse(r["right"], r)
        r = rt.score_folder("soundboard", truth, self.plan(self.box_rels, BOX), self.tags(self.box_skel), "no_ids", keys)
        self.assertTrue(r["right"], r)

    def test_report_totals(self):
        truth = rt.ground_truth(self.box_skel)
        ok = self.score(self.box_skel, "box", self.plan(self.box_rels, BOX))
        bad = self.score(self.box_skel, "box", self.plan(self.box_rels, OTHER_ALBUM))
        res = [{"status": "ok", "kind": "box", "folder": "/x/Box", "truth": truth,
                "variants": {"as_is": {"score": ok, "seconds": 1.0, "requests": 2,
                                       "brief": self.plan(self.box_rels, BOX)},
                             "no_ids": {"score": bad, "seconds": 2.0, "requests": 3,
                                        "brief": self.plan(self.box_rels, OTHER_ALBUM)}}}]
        md = rt.report(res, "now", 5.0)
        self.assertIn("| boxes right (right release) | 1/1 | 0/1 |", md)
        self.assertIn("| wrong albums | 0 | 1 |", md)
        self.assertIn("why: because", md)


if __name__ == "__main__":
    unittest.main()
