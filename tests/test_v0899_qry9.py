"""Lars Danielsson & Paolo Fresu - Summerwind (2018): Discogs titles the CD "Danielsson* -
Fresu* - Summerwind", its artists joined with " - " too. Split at the first " - " its title was
"Fresu* - Summerwind": six other "Summerwind"s ranked above it and it was never fetched.
QRY-9: every place the artists may end is tried; the best split ranks the result."""
import os
import sys
import unittest
import urllib.parse as up
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import match_albums as ma  # noqa: E402
from test_match import album, CFG  # noqa: E402

PLUGIN_DIR = os.environ.get("TAGMENDER_DISCOGS_PLUGIN") or ma.DEFAULT_PLUGIN_DIR

OTHERS = ["Ray Brown, Monty Alexander, Johnny Griffin, Martin Drew - Summerwind",
          "Fruehbel Feat. Ben Sommerfeld - Summerwind", "Fruehbel W/ Ben Sommerfeld - Summerwind",
          "Peter Mathers - Summerwind", "Cindy Tamo - Summerwind", "Brown - Summerwind"]


def release(id_, title):
    return {"id": id_, "title": title, "year": 2018, "released": "2018", "uri": "",
            "artists": [{"name": "Lars Danielsson"}, {"name": "Paolo Fresu"}],
            "labels": [{"name": "ACT", "catno": "ACT 9850-2"}],
            "formats": [{"name": "CD", "qty": "1", "descriptions": ["Album"]}], "identifiers": [],
            "tracklist": [{"position": str(i + 1), "title": f"T{i}", "duration": "3:20", "type_": "track"}
                          for i in range(3)]}


class Http:
    def __init__(self):
        self.fetched = []

    def get_json(self, url, host):
        u = up.unquote(url)
        if host != "discogs":
            return None
        if "search?" in u:
            rows = [{"id": 100 + i, "title": t, "year": "1998"} for i, t in enumerate(OTHERS)]
            return {"results": rows + [{"id": 1, "title": "Danielsson* - Fresu* - Summerwind", "year": "2018"}]}
        rid = int(u.rsplit("/", 1)[1])
        self.fetched.append(rid)
        return release(rid, "x")


class QRY9_ArtistsJoinedWithAHyphen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dm = ma.load_plugin(PLUGIN_DIR)

    def test_the_collaboration_is_fetched(self):
        a = album(artist="Lars Danielsson & Paolo Fresu", title="Summerwind", year=2018, barcodes=set(),
                  catno_search=[], search_labels=[])
        h = Http()
        ma.discogs_search(h, a, dict(CFG, discogs_detail_fetch=5), self.dm)
        self.assertIn(1, h.fetched)
        self.assertEqual(h.fetched[0], 1, "ranked first")


if __name__ == "__main__":
    unittest.main()
