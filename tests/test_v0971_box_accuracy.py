"""Wave D part 2, box accuracy (2026-12-07; ARCHITECTURE_V2 3.6b, decisions 14-28).
SET-2: some discs of a box - one disc alone in a neutral folder, discs 2 and 4 of 5 - whose every disc
matches a medium of one release track for track (IDX-1's content look-up), no other album's release
holding them and not every disc an album of its own, are those discs of that box (tagged as discs
N of M, album = the box). A rival release of another album, or a disc that is an album of its own,
leaves them as they were (a wrong album is worse than none).
Synthetic albums, mocked providers, a FakeDump index."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine as te  # noqa: E402,F401  (isolates XDG dirs first)
import test_v0868_dsc10_set_trial as t10  # noqa: E402
from test_v0942_idx_content import IDXBase  # noqa: E402
from test_v0821_engine_rules import flac  # noqa: E402
import engine  # noqa: E402

WORDS = ("Alpha", "Beta", "Gamma", "Delta", "Omega")
# (five discs of eight tracks, s: each disc its own, 9 s apart track for track)
BOX8 = [tuple(41 + 9 * k + 17 * i for i in range(8)) for k in range(5)]
# (discs of a rival release beside the box's: it holds more discs than the box, so the box ranks first)
FILLER = [(300 + 11 * k, 420 + 11 * k, 540 + 11 * k) for k in range(5)]


def setUpModule():   # PRF-1: these fixtures carry no evidence of a copy - picks tested as exact
    os.environ["TAGMENDER_TESTS_UNPROVEN_EXACT"] = "1"


def tearDownModule():
    os.environ.pop("TAGMENDER_TESTS_UNPROVEN_EXACT", None)


def box_release(gid, title="Gathered", media=BOX8):
    return t10.release(gid, title, WORDS[:len(media)], barcode="",
                       lens={n: [s * 1000 for s in m] for n, m in enumerate(media)})


def _disc_of(t):
    return (str((t.get("discnumber") or [""])[0]).split("/")[0],
            str((t.get("totaldiscs") or t.get("disctotal") or [""])[0]))


class SET2Base(IDXBase):
    def untagged_disc(self, folder, k):
        for i, s in enumerate(BOX8[k]):
            flac(folder, f"Track {i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i)
        return folder

    def plan(self, ks, others=(), flat=True):
        """Discs KS (0-based) of BOX8 untagged in "Stuff/rip" (one disc: its files there; several: a
        folder "CD n" each); OTHERS: more index releases [(title, media)]."""
        top = self.lib / "Stuff" / "rip"
        for k in ks:
            self.untagged_disc(top if len(ks) == 1 and flat else top / f"CD {k + 1}", k)
        gid, *rest = self.build([("Gathered", BOX8)] + list(others))
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid)]))
        return top, gid, rest, eng.proposals(self.lib)


class SET2LoneDisc(SET2Base):
    def test_SET2_one_disc_of_a_box_alone_is_that_disc_of_the_box(self):
        top, gid, _rest, props = self.plan([2])
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id, p.source_dir), ("identified", gid, str(top)), (p.reason, p.why))
        self.assertEqual(len(p.files), 8)
        self.assertEqual({_disc_of(t) for t in p.targets}, {("3", "5")})
        self.assertEqual({(t.get("album") or [""])[0] for t in p.targets}, {"Gathered"})
        self.assertTrue(any("IDX-1" in n for n in p.notes), p.notes)

    def test_SET2_a_rival_release_of_another_album_holding_the_disc_takes_nothing(self):
        # (disc 3's lengths are also disc 1 of another album's six-disc release: which box is unknown)
        _top, gid, (other,), props = self.plan([2], [("Elsewhere", [BOX8[2]] + FILLER)])
        self.assertFalse(any(p.status == "identified" and p.release_id in (gid, other) for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])

    def test_SET2_a_disc_that_is_an_album_of_its_own_is_never_taken_for_the_box(self):
        # (disc 3's lengths are a one-disc release too: its own album, more often than a box's disc alone)
        _top, gid, _rest, props = self.plan([2], [("Gamma", [BOX8[2]])])
        self.assertFalse(any(p.status == "identified" and p.release_id == gid for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])


class SET2PartialBox(SET2Base):
    def test_SET2_discs_2_and_4_of_five_are_those_discs_of_the_box(self):
        top, gid, _rest, props = self.plan([1, 3])
        self.assertEqual(len(props), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        p = props[0]
        self.assertEqual((p.status, p.release_id), ("identified", gid), (p.reason, p.why))
        self.assertEqual(len(p.files), 16)
        by = {Path(f).parent.name: _disc_of(t) for f, t in zip(p.files, p.targets)}
        self.assertEqual(by, {"CD 2": ("2", "5"), "CD 4": ("4", "5")})

    def test_SET2_a_partial_box_with_a_rival_album_holding_both_discs_takes_nothing(self):
        _top, gid, (other,), props = self.plan([1, 3], [("Elsewhere", [BOX8[1], BOX8[3]] + FILLER)])
        self.assertFalse(any(p.status == "identified" and p.release_id in (gid, other) for p in props),
                         [(p.source_dir, p.status, p.release_id) for p in props])



class SET2A1TaggedAsAnotherAlbum(SET2Base):
    """A1 (2026-12-08, decision 41; c0639: five discs of AC/DC's "Bonfire", every file tagged so, taken
    by their lengths as discs 8 and 21-24 of a 27-disc "The Complete Collection")."""

    def tagged(self, ks, album, disc_titles=None):
        top = self.lib / "Stuff" / "rip"
        for k in ks:
            folder = top / f"CD {k + 1}"
            for i, s in enumerate(BOX8[k]):
                flac(folder, f"{i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i, title=f"T{k}{i}", track=str(i + 1),
                     album=album if album is not None else (disc_titles or {})[k],
                     albumartist="Miles Davis", artist="Miles Davis")
        from test_release_index import FakeDump, _quiet
        import release_index as ri
        d = FakeDump(seed=11)
        gid = d.add_release("Gathered", [{"lengths": [x * 1000 for x in m], "title": WORDS[n]}
                                         for n, m in enumerate(BOX8)])[1]
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid)]))
        return gid, eng.proposals(self.lib)

    def taken(self, gid, props):
        return any(p.status == "identified" and p.release_id == gid for p in props)

    def test_SET2_A1_discs_tagged_as_another_album_take_nothing(self):
        gid, props = self.tagged([1, 3], "Bonfire")
        self.assertFalse(self.taken(gid, props), [(p.source_dir, p.status, p.release_id) for p in props])

    def test_SET2_A1_discs_tagged_as_the_box_are_its_discs(self):
        gid, props = self.tagged([1, 3], "Gathered")
        self.assertTrue(self.taken(gid, props), [(p.source_dir, p.status, p.release_id, p.reason) for p in props])

    def test_SET2_A1_a_disc_tagged_as_its_own_discs_title_is_the_boxs(self):
        import release_index as ri
        gid, _props = self.tagged([3], None, {3: "Delta"})
        conn = engine._index_conn()
        files = sorted((self.lib / "Stuff" / "rip" / "CD 4").glob("*.flac"))
        h = {"title": "Gathered", "release": ri.release_id_for_gid(conn, gid), "mapping": {0: 4}}
        self.assertFalse(engine._part_tags_other_album(conn, h, [(None, files)]))
        self.assertTrue(engine._part_tags_other_album(conn, dict(h, mapping={0: 3}), [(None, files)]))
        # (gate 2026-12-08, c0224: a release holding the discs alike titled as the tags - the album's
        # entry in another wording - is no other album)
        h3 = dict(h, mapping={0: 3})
        alike = {"title": "Delta", "mapping": {0: 1}}
        self.assertFalse(engine._part_tags_other_album(conn, h3, [(None, files)], [h3, alike]))
        self.assertTrue(engine._part_tags_other_album(conn, h3, [(None, files)], [h3, dict(alike, mapping={1: 1})]))


class SET2WrittenDisc(SET2Base):
    """Review of SET-2 (S1, 2026-12-07): the disc the index proved is the disc written, wherever the
    files sit and whatever disc numbers the owner's own tags carry - or nothing is written."""

    def test_SET2_one_disc_in_a_sub_folder_is_written_as_the_box_disc_it_is(self):
        top = self.lib / "Stuff" / "rip"
        self.untagged_disc(top / "CD 1", 2)            # (box disc 3, in a folder named as disc 1)
        gid, = self.build([("Gathered", BOX8)])
        props = self.engine(t10.DiscHttp(mb=[box_release(gid)])).proposals(self.lib)
        got = [p for p in props if p.status == "identified" and p.release_id == gid]
        for p in got:
            self.assertEqual({_disc_of(t) for t in p.targets}, {("3", "5")}, p.reason)
            self.assertEqual({(t.get("title") or [""])[0].split()[0] for t in p.targets}, {WORDS[2]})
        self.assertEqual(len(got), 1, [(p.source_dir, p.status, p.release_id, p.reason) for p in props])

    def test_SET2_discs_tagged_with_the_owners_own_numbers_in_one_folder_never_take_those_numbers(self):
        # (box discs 2 and 4 in one folder, the owner's tags numbering them discs 1 and 2: never box
        # discs 1 and 2's titles on them)
        top = self.lib / "Stuff" / "rip"
        for own, k in ((1, 1), (2, 3)):
            for i, s in enumerate(BOX8[k]):
                flac(top, f"{'ab'[own - 1]}{i + 1:02d}.flac", s, freq=300 + 40 * k + 9 * i,
                     discnumber=str(own), tracknumber=str(i + 1))
        gid, = self.build([("Gathered", BOX8)])
        props = self.engine(t10.DiscHttp(mb=[box_release(gid)])).proposals(self.lib)
        want = {"a": (("2", "5"), WORDS[1]), "b": (("4", "5"), WORDS[3])}
        for p in props:
            if p.status != "identified" or not p.release_id:
                continue
            for f, t in zip(p.files, p.targets):
                disc, word = want[Path(f).name[0]]
                self.assertEqual((_disc_of(t), (t.get("title") or [""])[0].split()[0]), (disc, word), f)


class SET2SetOfUntaggedFolders(SET2Base):
    """Review of SET-2 (S2, c0100): two untagged sibling folders, "Track 01.flac" .., discs 1 and 2 of
    a four-disc release - SET-1 joins them as one album on the first run (each file numbered by the
    place the index proved), not each folder alone, and the plan of its own output is the same."""

    def test_SET2_untagged_sibling_folders_are_one_album_on_the_first_run_and_again(self):
        import executor
        import plan as pl
        top = self.lib / "Stuff"
        for k in (0, 1):
            self.untagged_disc(top / f"GatheredDisc{k + 1}", k)
        gid, = self.build([("Gathered", BOX8[:4])])

        def run():
            eng = self.engine(t10.DiscHttp(mb=[box_release(gid, media=BOX8[:4])]))
            return eng, [p for p in eng.proposals(self.lib) if p.files]

        eng, props = run()
        self.assertEqual([(p.status, p.release_id, len(p.files)) for p in props], [("identified", gid, 16)],
                         [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        by = {(Path(f).parent.name, Path(f).name): _disc_of(t) + ((t.get("tracknumber") or [""])[0],)
              for f, t in zip(props[0].files, props[0].targets)}
        self.assertEqual(by[("GatheredDisc2", "Track 03.flac")], ("2", "4", "3"))
        plan = pl.build(props, eng.profile)
        executor.Executor(plan).run()
        eng, again = run()
        self.assertEqual([(p.status, p.release_id, len(p.files)) for p in again], [("identified", gid, 16)],
                         [(p.source_dir, p.status, p.release_id, p.reason) for p in again])
        changes = [fe["changes"] for a in pl.build(again, eng.profile)["albums"] for fe in a["files"]]
        self.assertEqual(changes, [{}] * len(changes), "re-planned, the set writes nothing")


class SET2PickAmongPressings(SET2Base):
    """Review of SET-2 (S3, c0370; REL-2 1b item 4a): box disc 3 alone, two releases of the box's own
    release group holding it alike - the one whose medium carries the copy's disc ID (its TOC rebuilt
    from a CD rip's exact lengths) is written, as proven, no guess; else an Official release over a
    Pseudo-Release; else the closest."""

    def cd_disc(self, folder, k):
        folder.mkdir(parents=True, exist_ok=True)
        for i, s in enumerate(BOX8[k]):          # (44.1 kHz, whole seconds: whole CD sectors - a TOC)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            f"sine=frequency={300 + 40 * k + 9 * i}:duration={s}", "-ar", "44100", "-ac", "1",
                            str(folder / f"Track {i + 1:02d}.flac"), "-y"], check=True)
        return folder

    def two_pressings(self, discids=None, first_pseudo=False, media=BOX8, both=False):
        """The index of two releases of MEDIA, one release group; the second's media carrying DISCIDS
        {medium index: disc ID} (BOTH: the first's too); the first a Pseudo-Release when FIRST_PSEUDO.
        Their gids."""
        import release_index as ri
        from test_release_index import FakeDump, _quiet
        d = FakeDump(seed=11)
        d.add("release_status", id=4, name="Pseudo-Release")
        # (decision 32 / P4: a pressing listing NO disc ID is unknown, not another disc - so where the
        # second carries the copy's disc ID, the first lists ANOTHER disc ID, unless BOTH carry it)
        _r1, g1 = d.add_release("Gathered", [dict(lengths=[s * 1000 for s in m],
                                                  discid=((discids or {}).get(n) if both else
                                                          ("AAAAAAAAAAAAAAAAAAAAAAAAAAA-" if n in (discids or {})
                                                           else None)))
                                             for n, m in enumerate(media)])
        _r2, g2 = d.add_release("Gathered", [dict(lengths=[s * 1000 for s in m], discid=(discids or {}).get(n))
                                             for n, m in enumerate(media)])
        rows = d.rows["release"]
        rows[1][ri._COLS["release"]["release_group"]] = rows[0][ri._COLS["release"]["release_group"]]
        if first_pseudo:
            rows[0][ri._COLS["release"]["status"]] = 4
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        return g1, g2

    def disc_id(self, folder):
        import match_albums as ma
        fs = sorted(folder.glob("*.flac"))
        toc = ma.disc_tocs([(f, dict(ma.read_file(f), disc_eff=1)) for f in fs])[1]
        return ma.mb_discid(toc)

    def plan_twice(self, gids, want, discs=(("3", "5"),), media=BOX8):
        import executor
        import plan as pl

        def run():
            eng = self.engine(t10.DiscHttp(mb=[box_release(g, media=media) for g in gids]))
            return eng, [p for p in eng.proposals(self.lib) if p.files]

        eng, props = run()
        self.assertEqual([(p.status, p.release_id) for p in props], [("identified", want)],
                         [(p.source_dir, p.status, p.release_id, p.reason, p.notes) for p in props])
        self.assertEqual({_disc_of(t) for t in props[0].targets}, set(discs))
        executor.Executor(pl.build(props, eng.profile)).run()
        eng, again = run()
        self.assertEqual([(p.status, p.release_id) for p in again], [("identified", want)],
                         [(p.source_dir, p.status, p.release_id, p.reason) for p in again])
        changes = [fe["changes"] for a in pl.build(again, eng.profile)["albums"] for fe in a["files"]]
        self.assertEqual(changes, [{}] * len(changes), "re-planned, the pick writes nothing")
        return props[0]

    def test_SET2_the_pressing_carrying_the_copys_disc_id_is_written_proven(self):
        import plan as pl
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.two_pressings({2: self.disc_id(top)})
        p = self.plan_twice((g1, g2), g2)
        self.assertFalse(p.guessed_pick, p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "proven")
        self.assertFalse(any("nothing of your copy names one" in n for n in p.notes), p.notes)
        self.assertTrue(any("disc ID" in n for n in p.notes), p.notes)

    def test_SET2_a_disc_id_on_several_pressings_proves_none_of_them(self):
        # (c0463: one TOC on several pressings - the closest of them written, a guess, and kept from the
        # files' own release ID on the next run)
        top = self.cd_disc(self.lib / "Stuff" / "rip", 2)
        g1, g2 = self.two_pressings({2: self.disc_id(top)}, both=True)
        p = self.plan_twice((g1, g2), g1)
        self.assertTrue(p.guessed_pick, p.notes)
        self.assertFalse(any("disc IDs are on" in n for n in p.notes), p.notes)

    def test_SET2_an_official_release_over_a_pseudo_release_still_a_guess(self):
        self.untagged_disc(self.lib / "Stuff" / "rip", 2)    # (8 kHz: no TOC, no disc ID)
        g1, g2 = self.two_pressings(first_pseudo=True)
        p = self.plan_twice((g1, g2), g2)
        self.assertTrue(p.guessed_pick, p.notes)

    def test_SET2_set1_sibling_discs_take_the_pressing_carrying_their_disc_ids(self):
        import plan as pl
        tops = [self.cd_disc(self.lib / "Stuff" / f"GatheredDisc{k + 1}", k) for k in (0, 1)]
        g1, g2 = self.two_pressings({k: self.disc_id(t) for k, t in enumerate(tops)}, media=BOX8[:4])
        p = self.plan_twice((g1, g2), g2, discs=(("1", "4"), ("2", "4")), media=BOX8[:4])
        self.assertFalse(p.guessed_pick, p.notes)
        self.assertEqual(pl.pressing_tier_of(p), "proven")
        self.assertTrue(any("disc ID" in n for n in p.notes), p.notes)

    def _tag(self, tops, **tags):
        import mutagen.flac
        for t in tops:
            for f in t.glob("*.flac"):
                m = mutagen.flac.FLAC(f)
                for k, v in tags.items():
                    m[k] = v
                m.save()

    def test_SET2_C_disc_ids_with_files_tagged_as_a_bigger_set_prove_no_pressing(self):
        # (decision 43, c0503: the disc IDs prove the CDs, not a product of fewer discs than your files say)
        import plan as pl
        tops = [self.cd_disc(self.lib / "Stuff" / f"GatheredDisc{k + 1}", k) for k in (0, 1)]
        g1, g2 = self.two_pressings({k: self.disc_id(t) for k, t in enumerate(tops)}, media=BOX8[:4])
        self._tag(tops, totaldiscs="10")
        engine._INDEX_CONN.__dict__.clear()
        eng = self.engine(t10.DiscHttp(mb=[box_release(g, media=BOX8[:4]) for g in (g1, g2)]))
        props = [p for p in eng.proposals(self.lib) if p.files and p.status == "identified"]
        self.assertTrue(props)
        self.assertFalse([p for p in props if pl.pressing_tier_of(p) == "proven"],
                         [(p.release_id, pl.pressing_tier_of(p), p.notes) for p in props])

    def test_SET2_C_tags_say_other_product(self):
        from types import SimpleNamespace
        top = self.cd_disc(self.lib / "Stuff" / "D1", 0)
        parts = [SimpleNamespace(files=sorted(top.glob("*.flac")))]
        info = {"audio": 4, "title": "Gathered"}
        self.assertFalse(engine._tags_say_other_product(parts, info, None, "g"))
        self._tag([top], totaldiscs="4", album="Gathered (Remastered)")
        self.assertFalse(engine._tags_say_other_product(parts, info, None, "g"))
        self._tag([top], totaldiscs="10")
        self.assertTrue(engine._tags_say_other_product(parts, info, None, "g"))
        self._tag([top], totaldiscs="4", album="1980–1981")
        self.assertTrue(engine._tags_say_other_product(parts, info, None, "g"))



class SET2CSecondReview(SET2PickAmongPressings):
    """Second review of decisions 41 and 43 (2026-12-08): C compares your tags with the carrier of your
    disc IDs - its own title (a Pseudo-Release of the same discs too), every medium of it as a tagger
    counts them -, not with the index's top holder; one holder alone is never a pressing proven by
    lengths (1b 4a); A1 covers sibling folders joined as some discs of a box (SET-1)."""

    def index(self, releases):
        """[(title, media dicts, status id)] -> gids (status 4: Pseudo-Release)."""
        import release_index as ri
        from test_release_index import FakeDump, _quiet
        d = FakeDump(seed=11)
        d.add("release_status", id=4, name="Pseudo-Release")
        gids = []
        for title, media, status in releases:
            _r, g = d.add_release(title, media)
            d.rows["release"][-1][ri._COLS["release"]["status"]] = status
            gids.append(g)
        dump = self.tmp / "dump.tar.bz2"
        d.write(dump)
        ri.default_index_path().unlink(missing_ok=True)
        ri.build_index(dump, ri.default_index_path(), progress=_quiet, decompressor="python")
        engine._INDEX_CONN.__dict__.clear()
        return gids

    def files(self, **tags):
        from types import SimpleNamespace
        top = self.lib / "Stuff" / "D1"
        if not top.exists():
            self.untagged_disc(top, 0)
        self._tag([top], **tags)
        return [SimpleNamespace(files=sorted(top.glob("*.flac")))]

    def test_SET2_C_compares_with_the_carriers_title_not_the_top_holders(self):
        cd = [{"lengths": [x * 1000 for x in BOX8[0]]}]
        x, y, pseudo = self.index([("Xanadu Nights", cd, 1), ("Yellow Morning", cd, 1), ("Yellow Morning (EN)", cd, 4)])
        conn = engine._index_conn()
        info = {"audio": 1, "title": "Xanadu Nights"}          # (the index's top holder: X; the carrier: Y)
        self.assertTrue(engine._tags_say_other_product(self.files(album="Xanadu Nights"), info, conn, y, [x, y]))
        self.assertFalse(engine._tags_say_other_product(self.files(album="Yellow Morning"), info, conn, y, [x, y]))
        # (a Pseudo-Release holding the same discs: the same product under a translated title)
        self.assertFalse(engine._tags_say_other_product(self.files(album="Yellow Morning (EN)"), info, conn, y,
                                                        [y, pseudo]))

    def test_SET2_C_a_total_counting_a_dvd_is_no_bigger_set(self):
        cd = {"lengths": [x * 1000 for x in BOX8[0]]}
        (g,) = self.index([("Gathered", [cd, dict(cd, lengths=[x * 1000 for x in BOX8[1]]),
                                         {"lengths": [600_000], "fmt": 3}], 1)])
        conn = engine._index_conn()
        info = {"audio": 2, "title": "Gathered"}
        self.assertFalse(engine._tags_say_other_product(self.files(totaldiscs="3"), info, conn, g, [g]))
        self.assertTrue(engine._tags_say_other_product(self.files(totaldiscs="4"), info, conn, g, [g]))

    def test_SET2_one_holder_found_by_lengths_alone_is_no_proven_pressing(self):
        import plan as pl
        top = self.lib / "Stuff"
        for k in (0, 1):
            self.untagged_disc(top / f"GatheredDisc{k + 1}", k)
        (gid,) = self.index([("Gathered", [{"lengths": [x * 1000 for x in m]} for m in BOX8[:4]], 1)])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid, media=BOX8[:4])]))
        props = [p for p in eng.proposals(self.lib) if p.files]
        self.assertEqual([(p.status, p.release_id) for p in props], [("identified", gid)],
                         [(p.source_dir, p.status, p.release_id, p.reason) for p in props])
        self.assertEqual(pl.pressing_tier_of(props[0]), "inferred", props[0].notes)
        # (the album is sure: filed as any tagged album is - 3.6, 3.6b; only the pressing is unproven -
        # merge review 2026-12-08, tests/test_v0943_partial_box.py)
        self.assertFalse(props[0].guessed_pick)

    def test_SET2_one_holder_carrying_the_disc_ids_is_proven(self):
        import plan as pl
        tops = [self.cd_disc(self.lib / "Stuff" / f"GatheredDisc{k + 1}", k) for k in (0, 1)]
        ids = [self.disc_id(t) for t in tops]
        (gid,) = self.index([("Gathered", [dict(lengths=[x * 1000 for x in m], discid=ids[n] if n < 2 else None)
                                           for n, m in enumerate(BOX8[:4])], 1)])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid, media=BOX8[:4])]))
        props = [p for p in eng.proposals(self.lib) if p.files and p.status == "identified"]
        self.assertEqual([pl.pressing_tier_of(p) for p in props], ["proven"], [p.notes for p in props])

    def test_SET1_A1_sibling_folders_tagged_as_another_album_are_not_joined(self):
        top = self.lib / "Stuff"
        for k in (1, 3):
            folder = top / f"Bonfire CD{k + 1}"
            for i, sec in enumerate(BOX8[k]):
                flac(folder, f"{i + 1:02d}.flac", sec, freq=300 + 40 * k + 9 * i, title=f"T{k}{i}",
                     track=str(i + 1), album="Bonfire", albumartist="Miles Davis", artist="Miles Davis")
        (gid,) = self.index([("Gathered", [{"lengths": [x * 1000 for x in m]} for m in BOX8], 1)])
        eng = self.engine(t10.DiscHttp(mb=[box_release(gid)]))
        props = eng.proposals(self.lib)
        self.assertFalse([p for p in props if p.status == "identified" and p.release_id == gid],
                         [(p.source_dir, p.status, p.release_id) for p in props])

if __name__ == "__main__":
    unittest.main()
