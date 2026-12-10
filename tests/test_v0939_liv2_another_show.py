"""LIV-2 (decision 51, 2026-12-09): a live show no database lists, whose closest listing is a show
of the same name on another date (owner's real test: Gov't Mule "2009-12-31 Live At The Beacon
Theatre, New York, NY [3 disc]", an official soundboard download no database lists, re-encoded
into three folders, "Disc 2" holding two official discs so that 18 files share their track
numbers; its closest listing, "Live at the Beacon Theatre (New York City, 12/31/2017)", scored
48.9 and the album was left Unresolved with nothing done).

- the closest listing's title names a full date and none of its readings is your show's date:
  another show, so LIV-1 keeps your own tags (album_only, no release ID, nothing of a database
  written) instead of Unresolved - the clashing track numbers are left as your files have them
  (no disc number invented);
- a listing whose title names your show's date, or no date at all, is still read as a listing of
  this album: matched as before (identified when it fits), and two that tie are never replaced
  by your own tags."""
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import engine  # noqa: E402
import tagio  # noqa: E402

ARTIST = "Gov't Mule"
SHOW = "2009-12-31 Live At The Beacon Theatre, New York, NY [3 disc]"
OTHER = "Live at the Beacon Theatre (New York City, 12/31/2017)"
LAYOUT = {1: [1, 2, 3, 4], 2: [1, 1, 2, 2, 3, 3], 3: [1, 2, 3]}     # (disc 2: two discs interleaved)
ID_KEYS = ("musicbrainz_albumid", "musicbrainz_releasegroupid", "musicbrainz_trackid", "discogs_release_id",
           "musicbrainz_recordingid")


class AnyQueryHttp(te.FakeHttp):
    """MusicBrainz's search finds every release given (its title need not be in the query)."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/release/?" in url:
            self.calls.append((host, url))
            return {"releases": [{"id": r["id"], "track-count": sum(len(m["tracks"]) for m in r["media"]),
                                  "release-group": dict(r.get("release-group") or {})} for r in self.mb.values()]}
        return super().get_json(url, host)


class AnotherShow(unittest.TestCase):
    def test_a_title_naming_another_date_is_another_show(self):
        for title in (OTHER, "Live 2017-12-31 Beacon", "Beacon 31.12.2017", "2009-12-30 Beacon Theatre"):
            self.assertTrue(engine._another_show(title, "2009-12-31"), title)

    def test_a_title_naming_this_date_or_none_is_not(self):
        for title in ("Live at the Beacon Theatre (New York City, 12/31/2009)", "Beacon 31.12.2009",
                      "2009-12-31 Beacon", "Live at the Beacon Theatre", "Live at the Beacon Theatre (2017)",
                      "Beacon 12/31/17", ""):
            self.assertFalse(engine._another_show(title, "2009-12-31"), title)

    def test_liv2_a_range_of_dates_holding_your_show_is_not_another_show(self):
        # (review of c80e8be: "30-31/2009" was read as months 30 and 31, "30/31" as no range)
        for title, show in (("Live at the Beacon Theatre (12/30-31/2009)", "2009-12-30"),
                            ("Live at the Beacon Theatre (12/30-31/2009)", "2009-12-31"),
                            ("Live 2009-12-30/31", "2009-12-31"), ("Live 2009-12-30/31", "2009-12-30"),
                            ("Live 2009.12.30-31", "2009-12-31"), ("Beacon 30-31.12.2009", "2009-12-31"),
                            ("Beacon 30-31.12.2009", "2009-12-30"), ("Beacon 30/31.12.2009", "2009-12-31")):
            self.assertFalse(engine._another_show(title, show), (title, show))

    def test_liv2_a_range_of_dates_not_holding_your_show_is_another_show(self):
        for title in ("Live at the Beacon Theatre (12/29-30/2009)", "Live 2009-12-29/30", "Beacon 29-30.12.2009",
                      "Live at the Beacon Theatre (12/30-31/2017)"):
            self.assertTrue(engine._another_show(title, "2009-12-31"), title)

    def test_liv2_a_range_across_months_or_years_holding_your_show_is_not_another_show(self):
        # (recheck of a6c0981: such a range was read as separate dates, or misread - 30.11.-1.12.2009
        # as 2009-01-12)
        for title, show in (("Live 12/30/2009-1/1/2010", "2009-12-31"), ("Live 2009-12-30 - 2010-01-01", "2009-12-31"),
                            ("Live 12/31-1/1/2010", "2009-12-31"), ("Live 12/31-1/1/2010", "2010-01-01"),
                            ("Beacon 30.11.-1.12.2009", "2009-11-30"), ("Beacon 30.11.-1.12.2009", "2009-12-01"),
                            ("Beacon 31.12.-1.1.2010", "2009-12-31")):
            self.assertFalse(engine._another_show(title, show), (title, show))

    def test_liv2_a_long_run_of_days_holding_your_show_is_not_another_show(self):
        # (recheck of a6c0981: a residency longer than 8 days fell back to its first day)
        for title, show in (("Beacon Run 12/15-31/2009", "2009-12-31"), ("Beacon Run 3/10-28/2009", "2009-03-20"),
                            ("Beacon Run 2009-03-10/28", "2009-03-20"), ("Beacon Run 10-28.3.2009", "2009-03-20")):
            self.assertFalse(engine._another_show(title, show), (title, show))

    def test_liv2_a_show_between_a_titles_dates_is_not_another_show(self):
        self.assertFalse(engine._another_show("Beacon 2009-03-10 and 2009-03-28", "2009-03-20"))

    def test_liv2_a_range_or_dates_not_holding_your_show_is_another_show(self):
        for title, show in (("Live 12/30/2009-1/1/2010", "2010-01-02"), ("Beacon Run 3/10-28/2009", "2009-03-29"),
                            ("Beacon 30.11.-1.12.2009", "2009-01-12"), ("Beacon 2009-03-10 and 2009-03-28", "2009-03-09"),
                            ("Live 12/31-1/1/2010", "2010-12-31")):
            self.assertTrue(engine._another_show(title, show), (title, show))

    def test_liv2_an_impossible_date_is_no_date(self):
        for title in ("Live 13/13/2009", "Live 2009-13-45", "Live 31/31/2017", "Live 2009-02-30"):
            self.assertFalse(engine._another_show(title, "2009-12-31"), title)
        # (an impossible date beside a real other one: the real one counts)
        self.assertTrue(engine._another_show("Live 13/13/2009 and 12/31/2017", "2009-12-31"))


class ClashingDiscsShow(te.Base):
    def show(self):
        d = self.lib / ARTIST / ("2009 - " + SHOW)
        k = 0
        for disc, nums in LAYOUT.items():
            (d / f"Disc {disc}").mkdir(parents=True, exist_ok=True)
            for j, n in enumerate(nums):
                k += 1
                meta = sum((["-metadata", f"{a}={b}"] for a, b in {
                    "title": f"Song {k}", "album": SHOW, "artist": ARTIST, "albumartist": ARTIST,
                    "date": "2009", "track": str(n), "disc": str(disc)}.items()), [])
                subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                                f"sine=frequency={200 + 20 * k}:duration={5 + k}", "-ar", "8000", "-ac", "1",
                                *meta, str(d / f"Disc {disc}" / f"{disc}{n:02d}.{j}.flac"), "-y"], check=True)
        return d

    def test_liv2_another_show_of_the_name_keeps_your_own_tags(self):
        d = self.show()
        other = te.mb_release("mb-2017", ARTIST, OTHER, lens=[60000 * (i + 3) for i in range(9)])
        a = self.engine(AnyQueryHttp(mb=[other])).plan(d)["albums"]
        self.assertEqual(len(a), 1, [x["identification"] for x in a])
        a = a[0]
        ident = a["identification"]
        self.assertEqual((ident["status"], ident["tier"]), ("identified", "album_only"), ident)
        self.assertFalse(ident.get("release_id"), ident)
        self.assertTrue(any("(LIV-1)" in w for w in ident["why"]), ident)
        self.assertTrue(any("(LIV-2)" in w for w in ident["why"]), ident)
        self.assertEqual(a["release"]["album"], [SHOW])
        self.assertEqual(len(a["files"]), sum(len(v) for v in LAYOUT.values()))
        for fe in a["files"]:
            ch = fe["changes"]
            self.assertFalse(set(ch) & set(ID_KEYS), ch)
            # (nothing of a database, and no disc or track number invented for the clashing ones)
            self.assertFalse(set(ch) - {"tagmender", "tagmender_reason", "discogs_pressing",
                                        "totaltracks", "totaldiscs"}, ch)
        # (the album's own tags are what it keeps: artist, album, date, disc and track as found)
        t = tagio.read(sorted((d / "Disc 2").glob("*.flac"))[0])
        self.assertEqual((t["album"], t["artist"], t["date"], t["discnumber"]), ([SHOW], [ARTIST], ["2009"], ["2"]))

    def test_liv2_a_listing_naming_your_date_is_not_another_show(self):
        d = self.show()
        same = te.mb_release("mb-2009", ARTIST, "Live at the Beacon Theatre (New York City, 12/31/2009)",
                             lens=[60000 * (i + 3) for i in range(9)])
        ident = self.engine(AnyQueryHttp(mb=[same])).plan(d)["albums"][0]["identification"]
        self.assertFalse(any("(LIV-1)" in w or "(LIV-2)" in w for w in ident.get("why") or []), ident)
        self.assertEqual((ident["status"], ident["tier"]), ("unresolved", "unresolved"), ident)

    def test_liv2_a_lower_listing_naming_your_date_keeps_the_album_for_review(self):
        # (review of c80e8be: only the best listing was checked - another date on top, your show's below)
        d = self.show()
        rels = [te.mb_release("mb-2017", ARTIST, OTHER, lens=[1000 * (5 + k) for k in range(1, 14)]),
                te.mb_release("mb-2009", ARTIST, "Live at the Beacon Theatre (New York City, 12/31/2009)",
                              lens=[60000 * (i + 3) for i in range(9)])]
        ident = self.engine(AnyQueryHttp(mb=rels)).plan(d)["albums"][0]["identification"]
        self.assertEqual(ident["candidates"][0]["id"], "mb-2017", ident)           # (the best is the other date)
        self.assertFalse(any("(LIV-1)" in w or "(LIV-2)" in w for w in ident.get("why") or []), ident)
        self.assertEqual((ident["status"], ident["tier"]), ("unresolved", "unresolved"), ident)

    def test_liv2_a_lower_listing_with_no_date_keeps_the_album_for_review(self):
        d = self.show()
        rels = [te.mb_release("mb-2017", ARTIST, OTHER, lens=[1000 * (5 + k) for k in range(1, 14)]),
                te.mb_release("mb-nodate", ARTIST, "Live at the Beacon Theatre, New York",
                              lens=[60000 * (i + 3) for i in range(9)])]
        ident = self.engine(AnyQueryHttp(mb=rels)).plan(d)["albums"][0]["identification"]
        self.assertFalse(any("(LIV-1)" in w or "(LIV-2)" in w for w in ident.get("why") or []), ident)
        self.assertEqual((ident["status"], ident["tier"]), ("unresolved", "unresolved"), ident)

    def test_liv2_every_similar_listing_another_date_keeps_your_own_tags(self):
        d = self.show()
        rels = [te.mb_release("mb-2017", ARTIST, OTHER, lens=[1000 * (5 + k) for k in range(1, 14)]),
                te.mb_release("mb-2012", ARTIST, "Live at the Beacon Theatre (New York City, 12/31/2012)",
                              lens=[60000 * (i + 3) for i in range(9)])]
        ident = self.engine(AnyQueryHttp(mb=rels)).plan(d)["albums"][0]["identification"]
        self.assertEqual((ident["status"], ident["tier"]), ("identified", "album_only"), ident)
        self.assertFalse(ident.get("release_id"), ident)
        self.assertTrue(any("(LIV-2)" in w for w in ident["why"]), ident)


class RealListingControls(te.Base):
    """A listing of this show (its title names the date) is matched from the database, as before."""
    TITLE = "2009-12-31 Beacon Theatre"

    def test_liv2_a_fitting_listing_stays_identified(self):
        d = self.album(ARTIST, self.TITLE, n=3, folder="2009 - " + self.TITLE)
        rel = te.mb_release("mb-fit", ARTIST, self.TITLE)
        ident = self.engine(te.FakeHttp(mb=[rel])).plan(d)["albums"][0]["identification"]
        # (PRF-1: nothing of the copy proves the pressing - the album's tags from the database)
        self.assertEqual((ident["status"], ident["provider"]), ("identified", "musicbrainz"), ident)
        self.assertEqual(ident["candidates"][0]["id"], "mb-fit", ident)
        self.assertEqual(ident["provenance"].get("album"), "musicbrainz", ident)
        self.assertFalse(any("(LIV-" in w for w in ident.get("why") or []), ident)

    def test_liv2_two_tied_listings_are_never_replaced_by_your_own_tags(self):
        d = self.album(ARTIST, self.TITLE, n=3, folder="2009 - " + self.TITLE)
        rels = [te.mb_release("mb-a", ARTIST, self.TITLE, country="DE", catno="A-1"),
                te.mb_release("mb-b", ARTIST, self.TITLE, country="US", catno="B-1")]
        ident = self.engine(te.FakeHttp(mb=rels)).plan(d)["albums"][0]["identification"]
        self.assertFalse(any("(LIV-" in w for w in ident.get("why") or []), ident)
        self.assertFalse(ident.get("known_from_tags"), ident)
        # (as before: TIE-1 - the album's database tags, the pressing suggested, no release ID)
        self.assertEqual((ident["status"], ident["tier"], ident["provider"], ident.get("release_id")),
                         ("identified", "album_only", "musicbrainz", ""), ident)
        self.assertEqual(ident["provenance"].get("album"), "musicbrainz", ident)
        self.assertIn(ident["suggested"]["id"], ("mb-a", "mb-b"), ident)


if __name__ == "__main__":
    unittest.main(verbosity=2)
