"""LOC-1 oracle: the local answers (mb_local.py, from a small synthetic dump) field for field
equal to MusicBrainz's answers in the shape they are recorded (benchmark replay record.json.gz:
"http" -> url -> {"host", "body"}), and tools/mb_local_oracle.py's agree/drift/missing count.

Every value here is synthetic; only the answers' shape follows MusicBrainz's (its own key order
shuffled, the Cover Art Archive's counts, relations in another order).

    ./run_tests.sh tests/test_v0956_loc1_oracle.py
"""
import copy
import gzip
import io
import json
import os
import random
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE))

import mb_local  # noqa: E402
import mb_local_oracle as oracle  # noqa: E402
import release_index as ri  # noqa: E402
import test_release_index as tri  # noqa: E402

WS = tri.WS
DETAIL = tri.DETAIL


def shuffled(obj, rng):
    """OBJ with every object's keys in another order (MusicBrainz's JSON has no fixed order)."""
    if isinstance(obj, dict):
        items = list(obj.items())
        rng.shuffle(items)
        return {k: shuffled(v, rng) for k, v in items}
    if isinstance(obj, list):
        return [shuffled(x, rng) for x in obj]
    return obj


def as_recorded(release, rng):
    """A release as MusicBrainz answers it: with the Cover Art Archive's counts (another
    database: not in the dump), its relations in another order, its keys shuffled."""
    r = copy.deepcopy(release)
    r["cover-art-archive"] = {"artwork": True, "count": 2, "front": True, "back": True, "darkened": False}
    if "relations" in r:
        r["relations"] = list(reversed(r["relations"]))
    return shuffled(r, rng)


R1_DETAIL = dict(tri.R1_BASE, **{"artist-credit": tri.AC50, "label-info": tri.R1_LABELS,
                                 "media": tri.R1_MEDIA_TRACKS, "relations": tri.R1_RELATIONS})


class Loc1OracleTest(tri.Loc1Case):
    def setUp(self):
        self.rng = random.Random(11)

    def recorded(self):
        """{url: recorded body} for each slice-1 shape (synthetic values, MusicBrainz's shape)."""
        rg_url = WS + f"release-group/{tri.RG1}?inc=url-rels&fmt=json"
        r2_media = self.ask(WS + f"release/{tri.R2}?inc=media&fmt=json")["media"]
        return {
            WS + f"release/{tri.R1}" + DETAIL: as_recorded(R1_DETAIL, self.rng),
            WS + f"release/{tri.R1}?inc=recordings+artist-credits+labels+url-rels+release-groups&fmt=json":
                as_recorded(dict(R1_DETAIL, **{"release-group": dict(tri.RG1_JSON, **{"artist-credit": tri.AC50})}),
                            self.rng),
            WS + f"release/{tri.R1}?inc=url-rels&fmt=json": as_recorded(
                dict(tri.R1_BASE, relations=tri.R1_RELATIONS), self.rng),
            rg_url: shuffled(dict(tri.RG1_JSON, relations=[tri._rel(
                "wikipedia", 903, 802, "https://en.wikipedia.org/wiki/Synthetic_Album", begin="1999", ended=True,
                target_credit="Wiki")]), self.rng),
            WS + f"release?release-group={tri.RG1}&inc=recordings+artist-credits+labels+url-rels&limit=100"
                 "&fmt=json&offset=1": {"release-count": 2, "release-offset": 1,
                                        "releases": [as_recorded(R1_DETAIL, self.rng)]},
            WS + f"discid/{tri.DISCID}?toc=1+2+60000+150+30000&cdstubs=no&fmt=json": shuffled({
                "id": tri.DISCID, "sectors": 60000, "offset-count": 2, "offsets": [150, 30000],
                "releases": [as_recorded(dict(tri.R1_BASE, media=[
                    {k: v for k, v in m.items() if k not in ("tracks", "pregap", "data-tracks", "track-offset")}
                    | {"discs": d} for m, d in zip(tri.R1_MEDIA_TRACKS, (
                        [{"id": tri.DISCID, "sectors": 60000, "offset-count": 2, "offsets": [150, 30000]}], []))]),
                    self.rng)]}, self.rng),
            WS + f"isrc/{tri.ISRC_SHARED}?inc=releases&fmt=json": shuffled({"isrc": tri.ISRC_SHARED, "recordings": [
                tri._rec(5001, "First Song", 200500, None, "1999"),
                tri._rec(5004, "Side A", 300000, None, "2001-05-03", video=True)]}, self.rng),
            WS + f"release?release-group={tri.RG1}&inc=media&limit=100&fmt=json": {
                "release-count": 2, "release-offset": 0, "releases": [
                    as_recorded(dict(self.ask(WS + f"release/{tri.R2}?inc=url-rels&fmt=json"), media=r2_media)
                                | {"relations": []}, self.rng),
                    as_recorded(dict(tri.R1_BASE, relations=[], media=self.ask(
                        WS + f"release/{tri.R1}?inc=media&fmt=json")["media"]), self.rng)]},
        }

    def test_loc1_every_slice1_shape_equals_the_recorded_answer(self):
        for url, body in self.recorded().items():
            with self.subTest(url=url):
                local = self.ask(url)
                if "inc=media&" in url:                    # (a browse's releases: no relations key)
                    for r in body["releases"]:
                        r.pop("relations")
                self.assertEqual(oracle.compare(local, body), [])
                self.assertIsNotNone(oracle.shape(url))

    def test_loc1_drift_is_found_field_by_field(self):
        body = as_recorded(R1_DETAIL, self.rng)
        body["media"][0]["tracks"][1]["title"] = "Second Song (edit)"
        body["label-info"][0]["catalog-number"] = "ACME-2"
        body["status"] = "Promotion"
        body["annotation"] = "only on MusicBrainz"
        del body["asin"]
        local = self.ask(WS + f"release/{tri.R1}" + DETAIL)
        self.assertEqual(sorted(oracle.compare(local, body)), [
            ("annotation", "missing"), ("asin", "extra"), ("label-info[0].catalog-number", "value"),
            ("media[0].tracks[1].title", "value"), ("status", "value")])

    def test_loc1_oracle_counts_per_shape(self):
        cases = Path(tempfile.mkdtemp(prefix="loc1-cases-", dir=self.tmp))
        rec = {url: {"host": "mb", "body": json.dumps(body)} for url, body in self.recorded().items()
               if "inc=media&" not in url}
        drifted = WS + f"release/{tri.R1}?inc=url-rels&fmt=json"
        rec[drifted]["body"] = json.dumps(dict(json.loads(rec[drifted]["body"]), title="Another Title"))
        rec[WS + f"release/{tri._g('0', 77)}" + DETAIL] = {"host": "mb", "body": "{}"}          # (not in the dump)
        rec[WS + "release/?query=release%3A%22Synthetic%22&fmt=json&limit=15"] = {"host": "mb", "body": "{}"}
        rec[WS + f"release/{tri.R1}?inc=aliases+artist-credits+tags&fmt=json"] = {"host": "mb", "body": "{}"}
        rec[WS + f"discid/{tri.DISCID}?toc=1+2+60000+150+30000&cdstubs=no&fmt=json"] = {
            "host": "mb", "error": ["outage", "HTTP 503"]}                                      # (no answer)
        rec["https://api.discogs.com/releases/1"] = {"host": "discogs", "body": "{}"}
        (cases / "case-1").mkdir()
        with gzip.open(cases / "case-1" / "record.json.gz", "wt") as f:
            json.dump({"http": rec}, f)
        lines = []
        counts = oracle.run(cases, out=lines.append)
        detail = "release/<mbid>?inc=recordings+artist-credits+labels+url-rels&fmt=json"
        self.assertEqual(dict(counts[detail]), {"agree": 1, "missing": 1})
        self.assertEqual(dict(counts["release/<mbid>?inc=url-rels&fmt=json"]), {"drift": 1})
        self.assertEqual(dict(counts["isrc/<isrc>?inc=releases&fmt=json"]), {"agree": 1})
        self.assertEqual(dict(counts["release-group/<mbid>?inc=url-rels&fmt=json"]), {"agree": 1})
        self.assertEqual(dict(counts["release?release-group=<mbid>&inc=recordings+artist-credits+labels+url-rels"
                                     "&limit=100&fmt=json"]), {"agree": 1})
        self.assertNotIn("discid/<id>?toc=<toc>&cdstubs=no&fmt=json", counts)
        self.assertEqual(len(counts), 6)
        self.assertIn("               1  title (value)", lines)
        self.assertIsNone(oracle.shape(WS + f"release/{tri.R1}?inc=aliases+artist-credits+tags&fmt=json"))


if __name__ == "__main__":
    unittest.main()
