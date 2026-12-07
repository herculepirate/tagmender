# OUT-1 / OUT-2 (docs/MATCHING_RULES.md; ARCHITECTURE_V2 1b item 6, "a busy site is no verdict"):
# MusicBrainz not answering for the listing of a release group's releases (match_albums.mb_search)
# no longer ends the whole MusicBrainz search - the hits already found are fetched and scored, the
# failure is MusicBrainz's (recorded, the album looked up again). Found by review 2026-12-07: a
# 100-score match was left Unresolved, nothing written. Mocked answers, generated audio only.
import os as _prf_os  # noqa: E402


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy beyond what each test writes
    _prf_os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    _prf_os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


import os as _os, tempfile as _tempfile  # noqa: E402
_os.environ["XDG_CONFIG_HOME"] = _tempfile.mkdtemp(prefix="tm-config-")
_os.environ["XDG_STATE_HOME"] = _tempfile.mkdtemp(prefix="tm-state-")

import sys  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_versions_kept as tvk  # noqa: E402  (the repo's own helpers)
from test_versions_kept import GroupHttp, remaster  # noqa: E402

import match_albums as ma  # noqa: E402
import plan as pl  # noqa: E402
import tagio  # noqa: E402
import watcher  # noqa: E402


class GroupDown(GroupHttp):
    """MusicBrainz answers its search and each release, but not the release group's listing."""

    def get_json(self, url, host):
        if host == "mb" and "/ws/2/release?release-group=" in url:
            self.calls.append((host, url))
            raise ma.ProviderUnavailable("mb", "outage", "503")
        return super().get_json(url, host)


class OUT2_GroupListingBusy(tvk.Base):
    folder = tvk.KeepVersion.folder
    FOLDER = tvk.KeepVersion.FOLDER
    group = tvk.KeepVersion.group

    def planned(self, d):
        eng = self.engine(GroupDown(mb=[remaster()], groups=self.group()))
        prop = eng.identify(eng.albums_in(d)[0])
        a = pl.build([prop], eng.profile, "job", extra_roots=[self.lib])["albums"][0]
        return eng, prop, a

    def test_OUT2_a_busy_group_listing_writes_the_closest_and_looks_it_up_again(self):
        d = self.folder()
        eng, prop, a = self.planned(d)
        self.assertTrue(any("release-group=rg-v" in u for _h, u in eng.http.calls))   # (it was asked)
        i = a["identification"]
        self.assertEqual((a["status"], i["status"], i["tier"], i["release_id"]),
                         ("ready", "identified", "album_only", ""))
        self.assertEqual(i["provider_errors"], {"musicbrainz": "outage"})
        self.assertEqual(i["reason_codes"], ["musicbrainz_unavailable"])
        self.assertEqual(prop.busy_closest, "MusicBrainz")
        ch = a["files"][0]["changes"]
        self.assertEqual(ch.get("tagmender"), ["Partial"])
        self.assertTrue(ch["tagmender_reason"][0].startswith("musicbrainz_unavailable: MusicBrainz did not answer: "
                                                             "written from the closest found so far, Band V - "
                                                             "Album V"), ch["tagmender_reason"])
        for k in ("musicbrainz_albumid", "barcode", "catalognumber", "releasecountry", "album"):
            self.assertNotIn(k, ch, k)                       # (no pressing; the files' own title stays)
        self.assertEqual([fe["dst"] for fe in a["files"]], [fe["src"] for fe in a["files"]])
        st = watcher.Watcher.__new__(watcher.Watcher)._status_of(a, prop, "done", eng.profile)
        self.assertEqual(st, "provider_error")               # (looked up again on the outage schedule)

    def test_OUT1_your_barcode_still_proves_the_pick_without_the_listing(self):
        d = self.folder()
        for f in d.glob("*.flac"):
            tagio.write(f, {"barcode": ["0123456789012"]})
        _eng, _prop, a = self.planned(d)
        i = a["identification"]
        self.assertEqual((i["status"], i["tier"], i["provider"], i["release_id"]),
                         ("identified", "exact", "musicbrainz", "mb-v1"))
        self.assertEqual(i["provider_errors"], {"musicbrainz": "outage"})
        self.assertIn("MusicBrainz listing of the album's other releases failed (mb outage: 503); only the "
                      "releases its search found were compared", i["why"])
        self.assertEqual(a["files"][0]["changes"].get("musicbrainz_albumid"), ["mb-v1"])


if __name__ == "__main__":
    unittest.main()
