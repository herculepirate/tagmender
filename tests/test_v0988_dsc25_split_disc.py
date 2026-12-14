# DSC-25 (docs/MATCHING_RULES.md, decision 65): one CD split into two folders inside a folder named
# as that CD ("2009 - Legrand Jazz + Ascenseur Pour L'Echafaud/Disc Legrand Jazz" tracks 1-11 and
# "Disc Ascenseur Pour L'Echafaud" tracks 12-21). The folder whose own copy proves the release (its
# barcode) claims the other when the other's files are exactly the tracks it lacks, every length
# agreeing: one album of that release. Found live 2026-12-13: the Ascenseur half was matched to the
# CD by its scans' barcode (tracks 1-11 missing), the Legrand Jazz half was planned alone as the 1958
# LP, Partial, and the app offered other releases for it. Synthetic data only.
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402

ARTIST = t10.ARTIST
BARCODE = "0123456789012"
A_LENS, B_LENS = (10, 20, 30), (15, 25, 35)


def half(parent, name, album, words, first, lens, freq, **extra):
    """A folder of len(LENS) tracks titled "<words> i", numbered FIRST, FIRST+1 ..."""
    for k, secs in enumerate(lens):
        flac(parent / name, f"{first + k:03d}.flac", secs, freq=freq + 10 * k, title=f"{words} {k}", album=album,
             albumartist=ARTIST, artist=ARTIST, track=str(first + k), **extra)
    return parent / name


def cd(rid="mb-ab", title="Alpha + Beta", barcode=BARCODE):
    """One CD of six tracks: "Alpha 0..2" (10/20/30 s), then "Beta 0..2" (15/25/35 s)."""
    rel = te.mb_release(rid, ARTIST, title)
    rel["barcode"] = barcode
    lens = [s * 1000 for s in A_LENS + B_LENS]
    names = [f"Alpha {k}" for k in range(3)] + [f"Beta {k}" for k in range(3)]
    rel["media"] = [{"format": "CD", "position": 1, "tracks": [
        {"id": f"{rid}-t{i}", "position": i + 1, "title": n, "length": ms,
         "recording": {"id": f"{rid}-r{i}", "title": n}} for i, (n, ms) in enumerate(zip(names, lens))]}]
    return rel


def lp(rid="mb-alpha", title="First Half"):
    """The first half's own album: three tracks, its own release (no barcode of yours)."""
    rel = te.mb_release(rid, ARTIST, title, lens=[s * 1000 for s in A_LENS])
    rel["barcode"] = ""
    for k, t in enumerate(rel["media"][0]["tracks"]):
        t["title"] = t["recording"]["title"] = f"Alpha {k}"
    return rel


class DSC25(t10.DSC10Base):
    def split(self, name="2009 - Alpha + Beta", alpha_extra=None):
        top = self.lib / ARTIST / name
        half(top, "Disc Alpha", "First Half", "Alpha", 1, A_LENS, 300, **(alpha_extra or {}))
        half(top, "Disc Beta", "Alpha + Beta", "Beta", 4, B_LENS, 700, barcode=BARCODE)
        return top

    def test_DSC25_one_cd_in_two_folders_is_one_album_of_it(self):
        top = self.split()
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 1, [(p.release_id, Path(p.source_dir).name, p.status) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.tier), ("identified", "mb-ab", "exact"), p.why)
        self.assertEqual(len(p.files), 6)
        by_file = {Path(f).name: t for f, t in zip(p.files, p.targets)}
        self.assertEqual([by_file[f"{n:03d}.flac"]["tracknumber"][0] for n in range(1, 7)],
                         [str(n) for n in range(1, 7)])
        self.assertEqual({t["totaltracks"][0] for t in p.targets}, {"6"})
        self.assertEqual({t["album"][0] for t in p.targets}, {"Alpha + Beta"})
        self.assertNotIn("incomplete_album", p.reason_codes or [])
        self.assertIn("one CD in 2 folders", " ".join(p.notes))
        self.assertEqual(p.source_dir, str(top))

    def test_DSC25_a_second_run_changes_nothing(self):
        self.split()
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        first = [(p.release_id, len(p.files)) for p in eng.proposals(self.lib)]
        again = [(p.release_id, len(p.files)) for p in eng.proposals(self.lib)]
        self.assertEqual(first, again)

    def test_DSC25_a_folder_not_named_as_the_cd_keeps_them_apart(self):
        self.split(name="2009 - Something Else")
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 2, [(p.release_id, len(p.files)) for p in props])
        self.assertFalse(any(len(p.files) == 6 for p in props))

    def test_DSC25_a_half_proving_another_release_by_its_own_copy_stays_apart(self):
        # (the Alpha half carries its own LP's catalogue number and barcode: it is that copy)
        lp_rel = lp()
        lp_rel["barcode"] = "5099999999999"
        self.split(alpha_extra={"barcode": "5099999999999"})
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp_rel]))
        props = eng.proposals(self.lib)
        self.assertEqual(len(props), 2, [(p.release_id, len(p.files)) for p in props])
        self.assertEqual(sorted(p.release_id for p in props), ["mb-ab", "mb-alpha"])

    def test_DSC25_a_half_whose_lengths_differ_stays_apart(self):
        top = self.lib / ARTIST / "2009 - Alpha + Beta"
        half(top, "Disc Alpha", "First Half", "Alpha", 1, (12, 40, 31), 300)       # (another recording)
        half(top, "Disc Beta", "Alpha + Beta", "Beta", 4, B_LENS, 700, barcode=BARCODE)
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        props = eng.proposals(self.lib)
        self.assertFalse(any(len(p.files) == 6 for p in props), [(p.release_id, len(p.files)) for p in props])

    def test_DSC25_no_claim_without_the_copys_own_proof(self):
        # (neither half carries the barcode: the CD is not proven by your copy - no join on lengths alone)
        top = self.lib / ARTIST / "2009 - Alpha + Beta"
        half(top, "Disc Alpha", "First Half", "Alpha", 1, A_LENS, 300)
        half(top, "Disc Beta", "Alpha + Beta", "Beta", 4, B_LENS, 700)
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        props = eng.proposals(self.lib)
        self.assertFalse(any(len(p.files) == 6 for p in props), [(p.release_id, len(p.files), p.tier) for p in props])

    def test_DSC25_no_claim_by_a_match_not_resting_on_the_copy(self):
        # (the claiming half's match must rest on its own copy - its barcode, catalogue number or disc
        # ID: Engine._own_proof. Reported as not, the halves stay apart, whatever else agrees)
        from unittest import mock
        import engine
        self.split()
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        with mock.patch.object(engine.Engine, "_own_proof", staticmethod(lambda p, against="mb": False)):
            props = eng.proposals(self.lib)
        self.assertEqual(len(props), 2, [(p.release_id, len(p.files)) for p in props])
        self.assertFalse(any(len(p.files) == 6 for p in props))

    def test_DSC25_a_folder_with_a_track_more_than_the_cd_lacks_stays_apart(self):
        top = self.split()
        flac(top / "Disc Alpha", "004 bonus.flac", 45, freq=900, title="Bonus", album="First Half",
             albumartist=ARTIST, artist=ARTIST, track="4")
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        props = eng.proposals(self.lib)
        self.assertFalse(any(len(p.files) >= 6 for p in props), [(p.release_id, len(p.files)) for p in props])

    def joined(self, alpha, beta, alpha_lens=A_LENS, albums=("First Half", "Alpha + Beta")):
        top = self.lib / ARTIST / "2009 - Alpha + Beta"
        half(top, "Disc Alpha", albums[0], "Alpha", 1, alpha_lens, 300, **alpha)
        half(top, "Disc Beta", albums[1], "Beta", 4, B_LENS, 700, **beta)
        eng = self.engine(t10.DiscHttp(mb=[cd(), lp()]))
        return [(p.release_id, len(p.files), p.tier) for p in eng.proposals(self.lib)]

    def test_DSC25_the_proven_half_holding_the_first_tracks_claims_the_rest(self):
        self.assertEqual(self.joined({"barcode": BARCODE}, {}, albums=("Alpha + Beta", "Second Half")), [("mb-ab", 6, "exact")])

    def test_DSC25_both_halves_proven_by_their_copy_are_joined(self):
        self.assertEqual(self.joined({"barcode": BARCODE}, {"barcode": BARCODE}, albums=("Alpha + Beta", "Alpha + Beta")), [("mb-ab", 6, "exact")])

    def test_DSC25_lengths_two_seconds_off_are_another_copy(self):
        # (within the matcher's 3 s, not the disc's own lengths to the second: another master or pressing)
        got = self.joined({}, {"barcode": BARCODE}, alpha_lens=(12, 22, 32))
        self.assertFalse(any(n == 6 for _r, n, _t in got), got)

    def test_DSC25_a_half_whose_tags_show_another_release_stays_apart(self):
        got = self.joined({"date": "1958"}, {"barcode": BARCODE, "date": "2009"})
        self.assertFalse(any(n == 6 for _r, n, _t in got), got)

    def test_DSC25_another_taggers_ids_of_another_release_keep_it_apart(self):
        got = self.joined({"musicbrainz_albumid": "mb-alpha"}, {"barcode": BARCODE})
        self.assertFalse(any(n == 6 for _r, n, _t in got), got)


if __name__ == "__main__":
    unittest.main()
