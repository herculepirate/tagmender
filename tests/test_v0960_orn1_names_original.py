"""ORN-1 (ARCHITECTURE_V2 1b items 2 and 4a; REL-2's third tier): the album title, album artist and
year agree with one release group, and only a number stands in the way of a release - the track
count, the lengths, the confidence, a tie of pressings, track numbers repeated - while some release
of that group still holds your copy's discs within a track each (or half its lengths agree): the
group's original release is written album-wide (album only, Partial, the original tier with a notes
reason), never filed on it. Another artist's album of that title, a same-named group whose releases
hold other track counts, or two same-named groups nothing of your copy tells apart write nothing.
Synthetic albums, mocked providers."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)

import engine as em  # noqa: E402
import executor  # noqa: E402
import plan as pl  # noqa: E402


def release(rid, artist, title, group, n=3, date="2005-03-01", aid="a-1", step=10000):
    """A one-CD MusicBrainz release of N tracks (10 s, 20 s, ... long) in release group GROUP, its
    tracks titled otherwise than your files ("Q0", "Q1" ...: nothing lines them up by title)."""
    r = te.mb_release(rid, artist, title, lens=[step * (i + 1) for i in range(n)], aid=aid)
    r["media"] = r["media"][:1]
    for t in r["media"][0]["tracks"]:
        t["title"] = t["recording"]["title"] = "Q" + t["title"][1:]
    r["date"] = date
    r["release-group"] = {"id": group, "title": title, "primary-type": "Album", "secondary-types": [],
                          "first-release-date": date}
    return r


class GroupHttp(te.FakeHttp):
    """FakeHttp that also answers a release group's browse (release?release-group=...&inc=media)."""

    def get_json(self, url, host):
        if host == "mb" and not self.mb_down and "/ws/2/release?" in url and "release-group=" in url:
            self.calls.append((host, url))
            gid = url.split("release-group=")[1].split("&")[0]
            return {"releases": [{"id": r["id"], "title": r["title"], "date": r.get("date"), "status": "Official",
                                  "media": [{"format": m.get("format"), "position": m.get("position"),
                                             "track-count": len(m.get("tracks") or ())} for m in r["media"]]}
                                 for r in self.mb.values() if r["release-group"]["id"] == gid]}
        return super().get_json(url, host)


class NamesOriginal(te.Base):
    def mover(self, http):
        (self.tmp / "filed").mkdir(exist_ok=True)
        return self.engine(http, operation="move", destination=str(self.tmp / "filed"))

    def plan_of(self, d, rels):
        eng = self.mover(GroupHttp(mb=rels))
        p = eng.identify(eng.albums_in(d)[0])
        return eng, p, pl.build([p], eng.profile, "job", extra_roots=[self.lib])["albums"][0]

    def test_ORN1_one_track_more_than_the_release_writes_its_groups_original_in_place(self):
        d = self.album("Band N", "Album N", n=4)
        rels = [release("mb-n2", "Band N", "Album N", "rg-n", date="2009-01-01"),
                release("mb-n1", "Band N", "Album N", "rg-n", date="2001-05-01")]
        eng, p, a = self.plan_of(d, rels)
        self.assertEqual((p.status, p.tier, pl.pressing_tier_of(p)), ("identified", "album_only", "original"), p.why)
        self.assertEqual(p.release_id, "")
        self.assertTrue(p.kept_in_place)
        self.assertFalse(getattr(p, "busy_closest", ""))
        self.assertLess(p.confidence, 90)                             # (fills only: a later proof replaces it)
        self.assertTrue(any("(ORN-1)" in w for w in p.why), p.why)
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("musicbrainz_releasegroupid"), ["rg-n"])
        self.assertNotIn("musicbrainz_albumid", ch, "no pressing's ID: the album's tags only")
        self.assertEqual(ch.get("tagmender"), ["Partial"])
        self.assertIn("ORN-1", (ch.get("tagmender_notes") or [""])[0])
        self.assertTrue((ch.get("tagmender_notes") or [""])[0].startswith("original release: "))
        self.assertEqual({fe["dst"] for fe in a["files"]}, {fe["src"] for fe in a["files"]}, "never filed on it")
        # (the original: the group's earliest release)
        self.assertTrue(any("mb-n1" in w for w in p.why), p.why)
        # (second run, the planned tags on the files: the same album, nothing more to write)
        executor.Executor(pl.build([p], eng.profile, "job", extra_roots=[self.lib])).run()
        _eng2, p2, a2 = self.plan_of(d, rels)
        self.assertEqual((p2.status, p2.tier, pl.pressing_tier_of(p2)), ("identified", "album_only", "original"),
                         p2.why)
        ch2 = a2["files"][0]["changes"]
        self.assertNotIn("musicbrainz_releasegroupid", ch2)
        self.assertNotIn("album", ch2)

    def test_ORN1_another_artists_album_of_that_title_writes_nothing(self):
        d = self.album("Band N", "Album N", n=4)
        _eng, p, a = self.plan_of(d, [release("mb-x", "Quite Other Ensemble", "Album N", "rg-x")])
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"])
        self.assertFalse(p.kept_in_place, p.why)

    def test_ORN1_a_same_named_group_of_other_track_counts_writes_nothing(self):
        # (your 4 tracks against a 9-track album of that name: no release of the group holds your disc)
        d = self.album("Band N", "Album N", n=4)
        _eng, p, a = self.plan_of(d, [release("mb-big", "Band N", "Album N", "rg-big", n=9)])
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)
        self.assertFalse(any("(ORN-1)" in w for w in p.why), p.why)

    def test_ORN1_two_same_named_groups_your_folder_year_chooses(self):
        d = self.album("Band N", "Album N", n=4, folder="2017 - Album N")
        rels = [release("mb-old", "Band N", "Album N", "rg-old", date="2011-11-01"),
                release("mb-new", "Band N", "Album N", "rg-new", date="2017-10-20")]
        _eng, p, a = self.plan_of(d, rels)
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_releasegroupid"), ["rg-new"], p.why)

    def test_ORN1_two_same_named_groups_nothing_tells_apart_write_nothing(self):
        d = self.album("Band N", "Album N", n=4, folder="Album N")
        rels = [release("mb-old", "Band N", "Album N", "rg-old", date="2011-11-01"),
                release("mb-new", "Band N", "Album N", "rg-new", date="2017-10-20")]
        _eng, p, a = self.plan_of(d, rels)
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)
        self.assertFalse(p.kept_in_place, p.why)

    def test_ORN1_lengths_compared_and_most_disagreeing_write_nothing(self):
        # (the benchmark's false identifications: as many tracks, every length another album's)
        d = self.album("Band N", "Album N", n=4)
        _eng, p, a = self.plan_of(d, [release("mb-long", "Band N", "Album N", "rg-long", n=4, step=170000)])
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)
        self.assertFalse(any("(ORN-1)" in w for w in p.why), p.why)

    def test_ORN1_various_artists_names_no_album(self):
        d = self.album("Various Artists", "Album N", n=4)
        _eng, p, a = self.plan_of(d, [release("mb-va", "Various Artists", "Album N", "rg-va")])
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)
        self.assertFalse(any("(ORN-1)" in w for w in p.why), p.why)

    def test_ORN1_a_set_of_other_disc_count_is_no_fit(self):
        # (your two discs of two tracks against the group's one 4-track CD: no release holds your discs)
        d = self.album("Band N", "Album N", n=4)
        for i, f in enumerate(sorted(d.glob("*.flac"))):
            import subprocess
            tmp = f.with_suffix(".tmp.flac")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(f), "-metadata", f"disc={1 + i // 2}",
                            "-metadata", f"track={1 + i % 2}", "-c", "copy", str(tmp), "-y"], check=True)
            tmp.replace(f)
        _eng, p, a = self.plan_of(d, [release("mb-one", "Band N", "Album N", "rg-one", n=5)])
        self.assertNotIn("musicbrainz_releasegroupid", a["files"][0]["changes"], p.why)


if __name__ == "__main__":
    unittest.main()
