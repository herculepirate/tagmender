"""Review of accuracy wave A's engine changes (2026-12-07): a wrong album written is worse than an
unresolved one (ARCHITECTURE_V2 1b, 3.8b).
IDX-1: an index hit by lengths alone that the release's own read of the files turns away is written
album-wide only when the files' or folder's album and artist agree with it (an aligned hit, whatever
its count: decision 17 - eight tracks or more no longer enough); five tracks prove nothing
(CONTENT_MIN_TRACKS 6, measured: random real lengths of five tracks find an aligned hit 40% of the
time); never when the profile accepts no Partial.
ORN-1: the lengths are compared from the candidates' own tracklists (a track missing or one too
many), the group chosen by its lengths first; a release listing no lengths and another track count
needs the year too.
WAT-2: an album written album-wide by names (ORN-1) or by an aligned index hit (IDX-1) stays where it
is under the watcher's move profile.
Synthetic albums, mocked providers."""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0960_orn1_names_original as orn  # noqa: E402
import test_v0960_idx1_content_blocked as idx  # noqa: E402
import test_watch_folders as twf  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402
import watcher  # noqa: E402

SIX = (63, 76, 89, 101, 114, 127)
SEVEN = SIX + (140,)
EIGHT = SEVEN + (153,)
NINE = EIGHT + (166,)


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


class NoSearchHttp(idx.GroupDiscHttp):
    """GroupDiscHttp whose search finds nothing: the album is found by its content only."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/release/?" in url:
            self.calls.append((host, url))
            return {"releases": []}
        return super().get_json(url, host)


def nolen(r):
    for t in r["media"][0]["tracks"]:
        t["length"] = None
    return r


class IDX1ChanceHits(IDXBase):
    def one_missing(self, folder, lens, gone=4, http=NoSearchHttp, title="Pieces", **prof):
        mine = lens[:gone] + lens[gone + 1:]
        for i, s in enumerate(mine):
            flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        (gid,) = self.build([(title, [lens])])
        h = http(mb=[idx.mb(gid, title, [lens])])
        eng = self.engine(h, **prof)
        props = eng.proposals(self.lib)
        a = pl.build(props, eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        return gid, props[0], a

    def assertNothingWritten(self, gid, p, a):
        self.assertFalse(any("IDX-1" in n for n in p.notes or ()), (p.status, p.notes, p.why))
        for fe in a["files"]:
            ch = fe.get("changes") or {}
            self.assertNotIn("musicbrainz_releasegroupid", ch, ch)
            self.assertNotIn("album", ch, ch)

    def test_IDX1_five_untagged_tracks_aligned_to_six_write_nothing(self):
        gid, p, a = self.one_missing(self.lib / "Stuff" / "unknown rip", SIX)
        self.assertNothingWritten(gid, p, a)

    def test_IDX1_six_untagged_tracks_aligned_to_seven_no_names_write_nothing(self):
        gid, p, a = self.one_missing(self.lib / "Stuff" / "unknown rip", SEVEN)
        self.assertNothingWritten(gid, p, a)

    def test_IDX1_seven_untagged_tracks_aligned_to_eight_no_names_write_nothing(self):
        # (the boundary: seven compared, no names agreeing - CONTENT_WIDE_MIN_TRACKS 7 would write it)
        gid, p, a = self.one_missing(self.lib / "Stuff" / "unknown rip", EIGHT)
        self.assertNothingWritten(gid, p, a)

    def test_IDX1_six_aligned_tracks_whose_folder_names_the_album_are_written_album_wide(self):
        gid, p, a = self.one_missing(self.lib / "Stuff" / "Miles Davis - Seven Pieces", SEVEN, title="Seven Pieces")
        self.assertEqual((p.status, p.tier, p.release_id), ("identified", "album_only", ""), (p.reason, p.why))
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), [idx.index_group(gid)])
        self.assertTrue(p.kept_in_place)

    def test_IDX1_eight_aligned_untagged_tracks_no_names_write_nothing(self):
        # (decision 17: an aligned hit needs agreeing names or its release ID, whatever its count)
        gid, p, a = self.one_missing(self.lib / "Stuff" / "unknown rip", NINE)
        self.assertNothingWritten(gid, p, a)

    def test_IDX1_eight_aligned_tracks_whose_folder_names_the_album_are_written_album_wide(self):
        gid, p, a = self.one_missing(self.lib / "Stuff" / "Miles Davis - Pieces", NINE)
        self.assertEqual((p.status, p.tier, p.release_id), ("identified", "album_only", ""), (p.reason, p.why))
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), [idx.index_group(gid)])

    def test_IDX1_album_wide_never_when_the_profile_takes_no_partial(self):
        # (named, so the profile is what refuses it: decision 17)
        gid, p, a = self.one_missing(self.lib / "Stuff" / "Miles Davis - Pieces", NINE,
                                     unresolved={"action": "mark", "move_to": "", "allow_partial": False})
        self.assertNothingWritten(gid, p, a)

    def test_IDX1_album_wide_never_when_the_profile_accepts_exact_only(self):
        gid, p, a = self.one_missing(self.lib / "Stuff" / "Miles Davis - Pieces", NINE,
                                     identification={"accept": "exact"})
        self.assertNothingWritten(gid, p, a)

    def test_IDX1_five_tracks_prove_nothing(self):
        self.assertEqual(engine.CONTENT_MIN_TRACKS, 6)


class ORN1Lengths(te.Base):
    def plan_of(self, d, rels):
        (self.tmp / "filed").mkdir(exist_ok=True)
        eng = self.engine(orn.GroupHttp(mb=rels), operation="move", destination=str(self.tmp / "filed"))
        p = eng.identify(eng.albums_in(d)[0])
        return eng, p, pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]

    def assertNothingWritten(self, p, a):
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)
        self.assertFalse(any("(ORN-1)" in w for w in p.why), p.why)
        self.assertFalse(p.kept_in_place, p.why)

    def test_ORN1_the_count_chosen_group_whose_lengths_agree_less_writes_nothing(self):
        # (your 4 tracks: the 5-track group's lengths agree 4/4, the 4-track group's only 2/4)
        d = self.album("Band N", "Album N", n=4, folder="Album N")
        g2 = orn.release("mb-g2", "Band N", "Album N", "rg-other", n=4, date="1992-01-01")
        g2["media"][0]["tracks"][3]["length"] = 400000
        g2["media"][0]["tracks"][2]["length"] = 300000
        rels = [orn.release("mb-g1", "Band N", "Album N", "rg-ours", n=5, date="1975-01-01"), g2]
        _eng, p, a = self.plan_of(d, rels)
        self.assertNothingWritten(p, a)

    def test_ORN1_a_group_of_another_count_whose_lengths_disagree_writes_nothing(self):
        # (no "durations" note: the matcher compares no lengths for another track count)
        d = self.album("Band N", "Album N", n=4, folder="1992 - Album N", date="1992")
        g = orn.release("mb-g1", "Band N", "Album N", "rg-1975", n=5, date="1975-01-01", step=30000)
        _eng, p, a = self.plan_of(d, [g])
        self.assertNothingWritten(p, a)

    def test_ORN1_the_exact_count_group_against_the_group_your_lengths_find_writes_nothing(self):
        d = self.album("Band N", "Album N", n=4, folder="Album N")
        rels = [orn.release("mb-g1", "Band N", "Album N", "rg-ours", n=5, date="1975-01-01"),
                orn.release("mb-g2", "Band N", "Album N", "rg-other", n=4, date="1992-01-01", step=170000)]
        _eng, p, a = self.plan_of(d, rels)
        self.assertNothingWritten(p, a)

    def test_ORN1_no_lengths_listed_and_another_count_without_the_year_writes_nothing(self):
        d = self.album("Band N", "Album N", n=4, folder="Album N")
        _eng, p, a = self.plan_of(d, [nolen(orn.release("mb-nl", "Band N", "Album N", "rg-nl", n=5))])
        self.assertNothingWritten(p, a)

    def test_ORN1_no_lengths_listed_and_another_count_with_another_year_writes_nothing(self):
        d = self.album("Band N", "Album N", n=4, folder="1992 - Album N", date="1992")
        _eng, p, a = self.plan_of(d, [nolen(orn.release("mb-g1", "Band N", "Album N", "rg-1975", n=5,
                                                        date="1975-01-01"))])
        self.assertNothingWritten(p, a)

    def test_ORN1_no_lengths_listed_another_count_and_the_year_agreeing_is_written(self):
        d = self.album("Band N", "Album N", n=4, folder="2005 - Album N")
        _eng, p, a = self.plan_of(d, [nolen(orn.release("mb-nl", "Band N", "Album N", "rg-nl", n=5,
                                                        date="2005-03-01"))])
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), ["rg-nl"], p.why)

    def two_groups(self, folder):
        # (your 5 tracks; two same-named groups of 4: rg-old's lengths agree 4/5, rg-new's 3/5)
        d = self.album("Band N", "Album N", n=5, folder=folder)
        new = orn.release("mb-new", "Band N", "Album N", "rg-new", n=4, date="2017-10-20")
        new["media"][0]["tracks"][3]["length"] = 99000
        return self.plan_of(d, [orn.release("mb-old", "Band N", "Album N", "rg-old", n=4, date="2011-11-01"), new])

    def test_ORN1_the_year_naming_the_group_your_lengths_agree_less_with_writes_nothing(self):
        _eng, p, a = self.two_groups("2017 - Album N")
        self.assertNothingWritten(p, a)

    def test_ORN1_your_lengths_choose_between_groups_nothing_else_tells_apart(self):
        _eng, p, a = self.two_groups("Album N")
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), ["rg-old"], p.why)

    def test_ORN1_a_track_missing_whose_lengths_agree_is_still_written(self):
        d = self.album("Band N", "Album N", n=4, folder="Album N")
        _eng, p, a = self.plan_of(d, [orn.release("mb-g1", "Band N", "Album N", "rg-ours", n=5)])
        self.assertEqual((p.status, p.tier, pl.pressing_tier_of(p)), ("identified", "album_only", "original"), p.why)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), ["rg-ours"], p.why)


class WAT2KeptInPlace(twf.DropBase):
    def setUp(self):
        super().setUp()
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)

    def tearDown(self):
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        super().tearDown()

    def test_WAT2_an_album_written_from_its_original_by_names_is_tagged_where_it_is(self):
        http = orn.GroupHttp(mb=[orn.release("mb-n1", "Band N", "Album N", "rg-n", date="2001-05-01")])
        prof = self.profile(providers={"web": {"enabled": False}, "discogs": {"enabled": False}})
        d = self.drop("Band N", "Album N", n=4)
        old = time.time() - 3600
        for f in [self.inbox, *self.inbox.rglob("*")]:
            os.utime(f, (old, old))

        class E(engine.Engine):
            def __init__(s, p, **kw):
                kw.pop("http", None)
                super().__init__(p, http=http, **kw)
        with mock.patch.object(watcher.eng_mod, "Engine", E):
            watcher.Watcher([prof], once=True).tick()
        self.assertEqual(self.audio_in(self.dest), [], "never filed on its names alone")
        kept = self.audio_in(d)
        self.assertEqual(len(kept), 4)
        self.assertEqual(tagio.read(kept[0]).get("musicbrainz_releasegroupid"), ["rg-n"])


class WAT2IndexKeptInPlace(IDXBase, twf.DropBase):
    def setUp(self):
        super().setUp()
        self._was = os.environ.pop("TAGMENDER_WATCH_MAY_MOVE", None)

    def tearDown(self):
        if self._was is not None:
            os.environ["TAGMENDER_WATCH_MAY_MOVE"] = self._was
        super().tearDown()

    def test_WAT2_an_album_written_album_wide_from_an_aligned_index_hit_is_tagged_where_it_is(self):
        d = self.inbox / "Miles Davis - Pieces"     # (named: an aligned hit needs it, decision 17)
        mine = NINE[:4] + NINE[5:]
        for i, s in enumerate(mine):
            flac(d, f"Track {i + 1:02d}.flac", s, freq=300 + 20 * i)
        (gid,) = self.build([("Pieces", [NINE])])
        http = NoSearchHttp(mb=[idx.mb(gid, "Pieces", [NINE])])
        prof = self.profile(providers={"web": {"enabled": False}, "discogs": {"enabled": False}})
        old = time.time() - 3600
        for f in [self.inbox, *self.inbox.rglob("*")]:
            os.utime(f, (old, old))

        class E(engine.Engine):
            def __init__(s, p, **kw):
                kw.pop("http", None)
                super().__init__(p, http=http, **kw)
        with mock.patch.object(watcher.eng_mod, "Engine", E):
            watcher.Watcher([prof], once=True).tick()
        self.assertEqual(self.audio_in(self.dest), [], "never filed on lengths alone")
        kept = self.audio_in(d)
        self.assertEqual(len(kept), 8)
        self.assertEqual(tagio.read(kept[0]).get("musicbrainz_releasegroupid"), [idx.index_group(gid)])


if __name__ == "__main__":
    unittest.main()
