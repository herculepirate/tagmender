"""IDX-1 (amended 2026-12-07, accuracy wave A): an album the search could not identify, found by its
content in the local release index, is no longer turned away by how its files are named or by a
track it lacks:
(a) an untagged flat folder of a two-disc set whose file names carry the disc ("1-Track 01.flac",
    "2-Track 01.flac") is read as its two discs - not as one disc, and not as two versions of an
    album mixed in one folder (each "Track 01" once per disc);
(b) a disc the index aligned with a track missing is taken at album level (album only, the
    album's original release, never its pressing's IDs) when the release's own read of the files
    turns it away for its track count - and its names agree or eight tracks were compared
    (review 2026-12-07: tests/test_v0961_wa_review_engine.py);
(c) CONTENT_MIN_TRACKS stays 6 (review 2026-12-07: five random real lengths find an aligned hit 40%
    of the time).
Another album's names on the files still win over the lengths. Synthetic, mocked providers."""
import os as _prf_os  # noqa: E402


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import executor  # noqa: E402
import plan as pl  # noqa: E402

A = (61, 74, 87, 99, 112, 125, 138, 151)          # (disc 1's track lengths, s)
B = (66, 79, 92, 104, 117, 130, 143)              # (disc 2's)
EIGHT = (63, 76, 89, 101, 114, 127, 140, 153)     # (a one-disc album's)
NINE = EIGHT + (166,)                             # (one of nine tracks: eight compared)
FIVE = (67, 81, 95, 108, 121)                     # (an EP's)


class GroupDiscHttp(t10.DiscHttp):
    """DiscHttp that also answers a release group's browse (release?release-group=...)."""

    def get_json(self, url, host):
        if host == "mb" and not self.mb_down and "/ws/2/release?" in url and "release-group=" in url:
            self.calls.append((host, url))
            gid = url.split("release-group=")[1].split("&")[0]
            return {"releases": [{"id": r["id"], "title": r["title"], "date": r.get("date"), "status": "Official",
                                  "media": [{"format": m.get("format"), "position": m.get("position"),
                                             "track-count": len(m.get("tracks") or ())} for m in r["media"]]}
                                 for r in self.mb.values() if r["release-group"]["id"] == gid]}
        return super().get_json(url, host)


def index_group(gid):
    """The release group the release index gives release GID (as MusicBrainz's own: one dump)."""
    import sqlite3
    import release_index as ri
    conn = sqlite3.connect(str(ri.default_index_path()))
    try:
        row = conn.execute("SELECT release_group_gid FROM release WHERE gid = ?", (gid,)).fetchone()
    finally:
        conn.close()
    return row[0] if row and row[0] else f"rg-{gid}"


def mb(gid, title, discs):
    rel = t10.release(gid, title, tuple(f"P{k}" for k in range(len(discs))),
                      lens={k: [s * 1000 for s in d] for k, d in enumerate(discs)}, barcode="",
                      disc_titles=[""] * len(discs))
    rel["release-group"] = dict(rel["release-group"], id=index_group(gid), title=title)
    return rel


class IDX1Blocked(IDXBase):
    def run_plan(self, http):
        eng = self.engine(http)
        props = eng.proposals(self.lib)
        return eng, props

    def second_run_writes_nothing_more(self, eng, p, http):
        executor.Executor(pl.build([p], eng.profile, "job", extra_roots=[self.lib])).run()
        engine._INDEX_CONN.__dict__.clear()
        eng2 = self.engine(http)
        props = eng2.proposals(self.lib)
        a = pl.build(props, eng2.profile, "job2", extra_roots=[self.lib])["albums"]
        for alb in a:
            for fe in alb["files"]:
                ch = fe.get("changes") or {}
                for k in ("album", "albumartist", "musicbrainz_releasegroupid"):
                    self.assertNotIn(k, ch, (fe["src"], ch))

    def test_IDX1_a_flat_untagged_set_named_by_disc_is_read_as_its_discs(self):
        self.flat_set("{d}-Track {t:02d}.flac", (1, 2))

    def test_IDX1_two_digit_disc_prefixes_never_number_a_file_wrong(self):
        # (the benchmark's 12-disc audiobook: "10-01 - Title" read as track 10 by the release's own
        # read of the names, "10-" sorted before "2-" - its tracks tagged on another disc and place;
        # never so: the album's tags only, or every file on its own disc and place)
        discs = [tuple(40 + 13 * d + 3 * t for t in range(2)) for d in range(10)]
        self.flat_set("{d}-{t:02d} - Song {d}{t}.flac", tuple(range(1, 11)), discs)

    def flat_set(self, pattern, nums, discs=(A, B)):
        top = self.lib / "Stuff" / "rip"
        for d, lens in zip(nums, discs):
            for i, s in enumerate(lens):
                flac(top, pattern.format(d=d, t=i + 1), s, freq=300 + 40 * d + 9 * i)
        (gid,) = self.build([("Two Discs", list(discs))])
        http = GroupDiscHttp(mb=[mb(gid, "Two Discs", list(discs))])
        eng, props = self.run_plan(http)
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.reason) for p in props])
        p = props[0]
        self.assertFalse(str(p.reason or "").startswith(engine.MIXED_WORDS), p.reason)
        self.assertEqual(p.status, "identified", (p.reason, p.why))
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)
        self.assertEqual(len(p.files), sum(map(len, discs)))
        self.assertEqual({(t.get("album") or [""])[0] for t in p.targets}, {"Two Discs"})
        for f, t in zip(p.files, p.targets):
            if t.get("tracknumber") or t.get("discnumber"):
                d = int(Path(f).name.split("-")[0])
                k = int(Path(f).stem.split("-")[1].split()[-1] if "Track" in f else Path(f).stem.split("-")[1][:2])
                self.assertEqual(((t.get("discnumber") or ["1"])[0].split("/")[0], t["tracknumber"][0].split("/")[0]),
                                 (str(d), str(k)), f)
        self.second_run_writes_nothing_more(eng, p, http)

    def test_IDX1_name_discs_need_every_file_prefixed_and_two_discs(self):
        self.assertEqual(engine._name_discs(["/x/1-Track 01.flac", "/x/1-Track 02.flac",
                                             "/x/2-Track 01.flac", "/x/2-01 Song.flac"]),
                         {"/x/1-Track 01.flac": 1, "/x/1-Track 02.flac": 1, "/x/2-Track 01.flac": 2,
                          "/x/2-01 Song.flac": 2})
        self.assertEqual(engine._name_discs(["/x/11-01 Song.flac", "/x/12-01 Song.flac"]),
                         {"/x/11-01 Song.flac": 11, "/x/12-01 Song.flac": 12})
        # ("NN - title" is a track number; one disc only, or a file without the prefix: none)
        self.assertEqual(engine._name_discs(["/x/01 - Intro.flac", "/x/02 - Song.flac"]), {})
        self.assertEqual(engine._name_discs(["/x/01-Intro.flac", "/x/02-Song.flac"]), {})
        self.assertEqual(engine._name_discs(["/x/1-01 A.flac", "/x/1-02 B.flac"]), {})
        self.assertEqual(engine._name_discs(["/x/1-01 A.flac", "/x/2-01 B.flac", "/x/Bonus.flac"]), {})

    def test_IDX1_a_disc_missing_a_track_is_the_album_not_its_pressing(self):
        # (decision 17: an aligned content hit needs names that agree - the folder names the album)
        top = self.lib / "Stuff" / "Miles Davis - Nine Pieces"
        mine = NINE[:3] + NINE[4:]                         # (track 4 missing: eight compared, no names)
        for i, s in enumerate(mine):
            flac(top, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        (gid,) = self.build([("Nine Pieces", [NINE])])
        http = GroupDiscHttp(mb=[mb(gid, "Nine Pieces", [NINE])])
        eng, props = self.run_plan(http)
        p = props[0]
        self.assertEqual((p.status, p.tier, p.release_id), ("identified", "album_only", ""), (p.reason, p.why))
        self.assertEqual(pl.pressing_tier_of(p), "original")
        self.assertTrue(any("IDX-1" in n for n in p.notes or ()), p.notes)
        self.assertFalse(any(t.get("musicbrainz_albumid") or t.get("musicbrainz_recordingid") for t in p.targets))
        self.assertEqual({(t.get("musicbrainz_releasegroupid") or [""])[0] for t in p.targets}, {index_group(gid)})
        self.assertTrue(p.kept_in_place, "never filed on lengths alone")
        self.second_run_writes_nothing_more(eng, p, http)

    def test_IDX1_a_missing_track_never_over_another_albums_names(self):
        top = self.lib / "Other Artist" / "Hidden Album"
        mine = EIGHT[:3] + EIGHT[4:]
        for i, s in enumerate(mine):
            flac(top, f"{i + 1:02d}.flac", s, freq=300 + 20 * i, album="Hidden Album", artist="Other Artist",
                 albumartist="Other Artist", title=f"T{i}", track=str(i + 1))
        (gid,) = self.build([("Eight Pieces", [EIGHT])])
        _eng, props = self.run_plan(GroupDiscHttp(mb=[mb(gid, "Eight Pieces", [EIGHT])]))
        p = props[0]
        self.assertFalse(any("IDX-1" in n for n in p.notes or ()), p.notes)
        self.assertFalse(any((t.get("musicbrainz_releasegroupid") or [""])[0] == index_group(gid) for t in p.targets))

    def test_IDX1_five_tracks_are_not_enough(self):
        top = self.lib / "Stuff" / "ep rip"
        for i, s in enumerate(FIVE):
            flac(top, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        (gid,) = self.build([("Five Pieces", [FIVE])])
        _eng, props = self.run_plan(GroupDiscHttp(mb=[mb(gid, "Five Pieces", [FIVE])]))
        self.assertFalse(any("IDX-1" in n for n in props[0].notes or ()), props[0].notes)
        self.assertEqual(engine.CONTENT_MIN_TRACKS, 6)


if __name__ == "__main__":
    unittest.main()
