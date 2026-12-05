"""SPD-14: a release group's pressings fetched in one browse (each kept in the cache under its own
lookup's address) when that takes fewer requests than the lookups. SPD-15: LRCLIB's pace."""
import json
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import match_albums as ma  # noqa: E402


def release(i, tracks=10):
    return {"id": f"r{i}", "title": "Alpha", "media": [{"track-count": tracks,
                                                        "tracks": [{"title": f"t{n}"} for n in range(tracks)]}]}


class FakeHttp:
    """The cache table and get_json of match_albums.Http; pages served as MusicBrainz does (at
    most 500 tracks each)."""
    def __init__(self, rels):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE http_cache (url TEXT PRIMARY KEY, body TEXT, ts REAL)")
        self.rels, self.asked, self.max_age = rels, [], None

    def get_json(self, url, host):
        self.asked.append(url)
        if "/release/" in url:
            row = self.db.execute("SELECT body FROM http_cache WHERE url=?", (url,)).fetchone()
            if row:
                return json.loads(row[0])
            self.asked[-1] = "LIVE " + url
            rid = url.split("/release/")[1].split("?")[0]
            return next(r for r in self.rels if r["id"] == rid)
        offset = int(url.split("offset=")[1]) if "offset=" in url else 0
        page, tracks = [], 0
        for r in self.rels[offset:]:
            n = r["media"][0]["track-count"]
            if page and tracks + n > ma.MB_BROWSE_TRACKS:
                break
            page.append(r)
            tracks += n
        data = {"release-count": len(self.rels), "releases": page}
        self.db.execute("INSERT OR REPLACE INTO http_cache VALUES (?,?,0)", (url, json.dumps(data)))
        return data


def listing(rels):
    return {"release-count": len(rels), "releases": [{"id": r["id"], "media": [{"track-count": r["media"][0]["track-count"]}]}
                                                      for r in rels]}


class Spd14(unittest.TestCase):
    def test_one_browse_answers_the_pressings_lookups(self):
        rels = [release(i) for i in range(12)]
        http = FakeHttp(rels)
        kept = ma.browse_group_details(http, "g", listing(rels), [r["id"] for r in rels[:8]])
        self.assertEqual(kept, 12)
        self.assertEqual(len(http.asked), 1)
        for r in rels[:8]:
            self.assertEqual(http.get_json(ma.mb_detail_url(r["id"]), "mb"), r)
        self.assertFalse([u for u in http.asked if u.startswith("LIVE")])
        # (the page itself is not kept: its releases are, one by one)
        self.assertEqual(http.db.execute("SELECT COUNT(*) FROM http_cache WHERE url LIKE '%release-group%'").fetchone()[0], 0)

    def test_pages_as_many_as_the_tracks_need(self):
        rels = [release(i, 120) for i in range(10)]                   # (4 a page: 3 pages)
        http = FakeHttp(rels)
        ma.browse_group_details(http, "g", listing(rels), [r["id"] for r in rels])
        self.assertEqual(len(http.asked), 3)

    def test_not_when_it_saves_nothing(self):
        rels = [release(i, 120) for i in range(10)]
        http = FakeHttp(rels)
        self.assertEqual(ma.browse_group_details(http, "g", listing(rels), ["r0", "r9"]), 0)   # (3 pages for 2)
        self.assertEqual(ma.browse_group_details(http, "g", listing(rels), ["r0"]), 0)
        self.assertEqual(http.asked, [])

    def test_not_for_a_group_larger_than_its_listing(self):
        rels = [release(i) for i in range(5)]
        big = dict(listing(rels), **{"release-count": 300})
        http = FakeHttp(rels)
        self.assertEqual(ma.browse_group_details(http, "g", big, ["r0", "r1", "r2"]), 0)

    def test_what_the_cache_holds_is_not_asked_for_again(self):
        rels = [release(i) for i in range(4)]
        http = FakeHttp(rels)
        for r in rels[:3]:
            http.db.execute("INSERT INTO http_cache VALUES (?,?,?)", (ma.mb_detail_url(r["id"]), json.dumps(r), 9e9))
        self.assertEqual(ma.browse_group_details(http, "g", listing(rels), [r["id"] for r in rels]), 0)
        self.assertEqual(http.asked, [])

    def test_lrclib_is_asked_quickly(self):
        self.assertLessEqual(ma.Http.HOST_DELAYS["lrclib"], 0.25)


if __name__ == "__main__":
    unittest.main()
