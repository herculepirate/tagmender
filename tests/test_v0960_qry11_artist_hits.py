# QRY-11 (docs/MATCHING_RULES.md): MusicBrainz's search found your album - a hit whose title and
# artist are yours - but a file missing (or one too many) left it with another track count than
# your files, so another artist's same-titled release with your track count was the one fetched,
# its release group the one listed, and your album's release never compared (benchmark C2: Pendragon
# "Red Shoes", two of its three tracks; Elvis Costello's 2-track "Red Shoes" fetched instead).
# Now the hits whose title and artist agree are fetched whatever their track count, ranked before
# another artist's among those with your count (a catalogue number of yours still first), and the
# release group listed is an agreeing hit's. Synthetic hits, no network.
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import executor  # noqa: E402
import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402
import plan as planmod  # noqa: E402

CFG = dict(mc.DEFAULT_CFG, preferred_countries=[])


def hit(rid, title, artist, n, rg, rg_title=None):
    return {"id": rid, "title": title, "track-count": n, "media": [{"track-count": n}],
            "artist-credit": [{"name": artist, "joinphrase": ""}],
            "release-group": {"id": rg, "title": rg_title or title}}


def album(**kw):
    a = {"artist": "Pendragon", "title": "Red Shoes", "year": 2007, "discs": 1,
         "tracks": [{"disc": 1, "num": i + 1, "title": f"T{i}", "secs": 200.0} for i in range(2)],
         "barcodes": set(), "catnos": set()}
    a.update(kw)
    return a


class Spy:
    """MusicBrainz as the search sees it: HITS for every query, each group's listing in GROUPS."""

    def __init__(self, hits, groups=None):
        self.hits, self.groups, self.urls = hits, groups or {}, []

    def get_json(self, url, host):
        u = unquote(url)
        self.urls.append(u)
        if "release-group=" in u:
            rg = u.split("release-group=")[1].split("&")[0]
            rels = self.groups.get(rg, [])
            return {"releases": rels, "release-count": len(rels)}
        if "query=" in u:
            return {"releases": self.hits}
        if "/release/" in u:
            rid = u.split("/release/")[1].split("?")[0]
            h = next((x for x in self.hits if x["id"] == rid), None)
            return None if h is None else {"id": rid, "title": h["title"], "artist-credit": h["artist-credit"],
                                            "media": [{"position": 1, "format": "CD", "tracks": []}]}
        return None

    def fetched(self):
        return [u.split("/release/")[1].split("?")[0] for u in self.urls if "/release/" in u and "query=" not in u]

    def listed(self):
        return [u.split("release-group=")[1].split("&")[0] for u in self.urls if "release-group=" in u]


# (the ambiguous search: another artist's same-titled release with your track count first, a
# third artist's same-titled release with your track count too, your album's 3-track release)
COSTELLO = hit("costello", "Red Shoes", "Elvis Costello", 2, "rg-costello")
KELLY = hit("kelly", "Red Shoes", "The Kelly Family", 2, "rg-kelly")
PENDRAGON = hit("pendragon", "Red Shoes", "Pendragon", 3, "rg-pendragon")
MASQ = hit("pendragon-masq", "Masquerade Overture", "Pendragon", 1, "rg-pendragon-masq")


class QRY11_AgreeingHitsFetched(unittest.TestCase):
    def test_QRY11_your_artists_hit_is_fetched_whatever_its_track_count(self):
        spy = Spy([COSTELLO, KELLY, PENDRAGON])
        ma.mb_search(spy, album(), CFG)
        self.assertIn("pendragon", spy.fetched())

    def test_QRY11_the_group_listed_first_is_your_artists(self):
        spy = Spy([COSTELLO, KELLY, PENDRAGON],
                  groups={"rg-pendragon": [{"id": "pendragon", "media": [{"track-count": 3}]}]})
        ma.mb_search(spy, album(), CFG)
        self.assertEqual(spy.listed()[:1], ["rg-pendragon"])

    def test_QRY11_your_artists_release_with_your_count_comes_before_anothers(self):
        # (both have your count: the one credited to your artist is the first fetched)
        mine = hit("pendragon-2", "Red Shoes", "Pendragon", 2, "rg-pendragon")
        spy = Spy([COSTELLO, KELLY, mine])
        ma.mb_search(spy, album(), CFG)
        self.assertEqual(spy.fetched()[:1], ["pendragon-2"])

    def test_QRY11_another_artists_hits_only_stay_as_before(self):
        # (nothing credited to your artist: the hits with your count fetched, the first one's group listed)
        spy = Spy([COSTELLO, KELLY])
        ma.mb_search(spy, album(), CFG)
        self.assertEqual(set(spy.fetched()), {"costello", "kelly"})
        self.assertEqual(spy.listed()[:1], ["rg-costello"])

    def test_QRY11_an_agreeing_hit_of_another_title_is_not_your_album(self):
        # (your artist's other album: title similarity under 0.85 - not fetched on QRY-11's word)
        spy = Spy([COSTELLO, KELLY, MASQ])
        ma.mb_search(spy, album(), CFG)
        self.assertNotIn("pendragon-masq", spy.fetched())

    def test_QRY11_a_catalogue_number_of_yours_still_comes_first(self):
        # (a hit carrying your catalogue number is fetched first whoever it is credited to: an alias)
        alias = dict(hit("alias", "Red Shoes", "Nick Barrett", 2, "rg-alias"),
                     **{"label-info": [{"catalog-number": "TOFF 1"}]})
        mine = hit("pendragon-2", "Red Shoes", "Pendragon", 2, "rg-pendragon")
        spy = Spy([mine, alias])
        ma.mb_search(spy, album(catnos={"TOFF 1"}), dict(CFG, mb_detail_fetch=1))
        self.assertEqual(spy.fetched()[:1], ["alias"])

    def test_QRY11_the_same_search_fetches_the_same_releases(self):
        a, b = Spy([COSTELLO, KELLY, PENDRAGON]), Spy([COSTELLO, KELLY, PENDRAGON])
        ma.mb_search(a, album(), CFG)
        ma.mb_search(b, album(), CFG)
        self.assertEqual(a.fetched(), b.fetched())


class QRY11Http(te.FakeHttp):
    """FakeHttp whose search hits carry their title and artist, as MusicBrainz's do."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/release/?" in url:
            q = unquote(url.split("query=")[1].split("&")[0])
            return {"releases": [dict(hit(r["id"], r["title"], r["artist-credit"][0]["name"],
                                          len(r["media"][0]["tracks"]), r["release-group"]["id"]))
                                 for r in self.mb.values() if r["title"] in q]}
        return super().get_json(url, host)


class QRY11_Engine(te.Base):
    def run_it(self, d, other, mine):
        http = QRY11Http(mb=[other, mine])                       # (the other artist's first)
        eng = self.engine(http)
        return eng, http, eng.identify(eng.albums_in(d)[0])

    def test_QRY11_seven_files_of_your_artists_eight_track_release_not_anothers_seven(self):
        d = self.album("Band P", "Red Shoes", n=7)               # (files of 10 s, 20 s ... 70 s)
        other = te.mb_release("mb-q", "Elena Costa", "Red Shoes", lens=[45000 + 7000 * i for i in range(7)])
        mine = te.mb_release("mb-p", "Band P", "Red Shoes", lens=[10000 * (i + 1) for i in range(8)])
        eng, http, p = self.run_it(d, other, mine)
        self.assertTrue([u for h, u in http.calls if h == "mb" and "/release/mb-p?" in u], http.calls)
        # (the closest is your artist's release, its lengths in order with one track missing; the
        # engine's tiers decide what is written - never the other artist's)
        self.assertEqual([c.get("id") for c in p.candidates or ()][:2], ["mb-p", "mb-q"], p.why)
        self.assertEqual(p.release_id, "mb-p")
        self.assertNotIn(["mb-q"], [t.get("musicbrainz_albumid") for t in p.targets])
        # (idempotent: planned again on its own written files, the same album and nothing to change)
        plan = planmod.build([p], eng.profile, "job1")
        executor.Executor(plan).run()
        eng2, _, p2 = self.run_it(d, other, mine)
        self.assertEqual((p2.status, p2.release_id), (p.status, "mb-p"), p2.why)
        b = planmod.build([p2], eng2.profile, "job2")["albums"][0]
        self.assertFalse(planmod.has_work(b), [fe.get("changes") for fe in b["files"]])

    def test_QRY11_two_files_your_artists_release_is_compared(self):
        # (two files of a three-track release: compared now; another artist's two tracks of other
        # lengths not taken either way)
        d = self.album("Band P", "Red Shoes", n=2)
        other = te.mb_release("mb-q", "Elena Costa", "Red Shoes", lens=[45000, 61000])
        mine = te.mb_release("mb-p", "Band P", "Red Shoes", lens=[10000, 20000, 30000])
        _, _, p = self.run_it(d, other, mine)
        self.assertIn("mb-p", [c.get("id") for c in p.candidates or ()])
        self.assertNotEqual((p.status, p.release_id), ("identified", "mb-q"))


if __name__ == "__main__":
    unittest.main()
