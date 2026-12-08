"""DGL-LOC: tools/discogs_local_oracle.py compares the local Discogs answers with recorded ones
(synthetic recordings; the fields the dump cannot give left out).

    ./run_tests.sh tests/test_v0974_dgloc_oracle.py
"""
import gzip
import json
import sys
import unittest

from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
sys.path.insert(0, str(HERE))

import discogs_local_oracle as oracle  # noqa: E402
import discogs_local as dl  # noqa: E402
from test_v0974_dgloc_data import API, SEARCH, DglocCase  # noqa: E402


class DglocOracleTest(DglocCase):
    def record(self, http):
        d = self.tmp / "cases" / "c1"
        d.mkdir(parents=True, exist_ok=True)
        with gzip.open(d / "record.json.gz", "wt") as f:
            json.dump({"http": {u: {"host": "discogs", "body": json.dumps(b)} for u, b in http.items()}}, f)
        return self.tmp / "cases"

    def test_dgloc_oracle_agree_drift_missing(self):
        same = json.loads(dl.answer(API + "releases/101"))
        same.update(images=[{"uri": "x"}], community={"have": 1}, date_changed="2026", num_for_sale=3)
        other = json.loads(dl.answer(API + "releases/102"))
        other["title"] = "Changed since the dump"
        search = json.loads(dl.answer(SEARCH + "barcode=012345678905"))
        search["results"].append(dict(search["results"][0], id=7))   # (a release newer than the dump)
        versions = json.loads(dl.answer(API + "masters/500/versions?per_page=100"))
        versions["versions"].reverse()                                # (Discogs' order: another)
        versions["versions"].append({"id": 999})                      # (a version newer than the dump)
        root = self.record({
            API + "releases/101": same, API + "releases/102": other, API + "releases/999": {"id": 999},
            SEARCH + "barcode=012345678905": search, API + "masters/500/versions?per_page=100": versions,
            API + "masters/500": {"id": 500}, SEARCH + "artist=A&release_title=B": {"results": []}})
        lines = []
        got = oracle.run(root, out=lines.append)
        self.assertEqual(dict(got["releases/<id>"]), {"agree": 1, "drift": 1, "missing": 1})
        self.assertEqual(dict(got["database/search barcode="]), {"drift": 1})
        self.assertEqual(dict(got["masters/<id>/versions"]), {"drift": 1})
        self.assertEqual(set(got), {"releases/<id>", "database/search barcode=", "masters/<id>/versions"})
        text = "\n".join(lines)
        self.assertIn("title (value)", text)
        self.assertIn("versions (order)", text)
        self.assertIn("results (set: Discogs has more)", text)
        self.assertIn("versions (set: Discogs has more)", text)
        self.assertNotIn("images", text)

    def test_dgloc_oracle_shapes(self):
        self.assertEqual(oracle.shape(API + "releases/5"), "releases/<id>")
        self.assertEqual(oracle.shape(SEARCH + "barcode=1"), "database/search barcode=")
        self.assertIsNone(oracle.shape(SEARCH + "catno=1&artist=x"))
        self.assertIsNone(oracle.shape(API + "masters/5"))


if __name__ == "__main__":
    unittest.main()
