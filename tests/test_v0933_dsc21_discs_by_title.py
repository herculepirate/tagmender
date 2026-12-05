"""DSC-21: two discs' files in one folder, no disc tags, each disc numbered from 1 (Musica Nuda 2,
"001.Ct.flac" Come Together on CD1 and "001.WJw.flac" Why Judy Why on CD2): each file is put on
the disc whose track of its number has its title - or, untitled, whose initials its file name is -
and the album is decided as any other."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import match_core as mc  # noqa: E402

CFG = dict(mc.DEFAULT_CFG)
CD1 = [("Come Together", 220.0), ("Io Sono Metà", 193.0), ("Non Andare Via = Ne Me Quitte Pas", 159.0),
       ("I Never Can Say Goodbye", 204.0), ("Splendido Splendente", 188.0)]
CD2 = [("Why Judy Why", 238.0), ("Some Other Time", 312.0), ("I Almost Had A Weakness", 203.0)]


def cand(lens=True, **kw):
    tracks = [{"disc": d, "title": t, "secs": s if lens else 0.0}
              for d, cd in ((1, CD1), (2, CD2)) for t, s in cd]
    c = {"source": "discogs", "id": "10217032", "url": "u", "artist": "Musica Nuda", "title": "Musica Nuda 2",
         "year": 2006, "country": "IT", "label": "L", "catnos": set(), "barcodes": {"0094637505922"},
         "disc_count": 2, "tracks": tracks}
    c.update(kw)
    return c


def files(titled=True, swap=False):
    """The folder's files in name order: the two discs interleaved, numbered from 1 each."""
    out = []
    for n in range(1, 6):
        for d, cd in ((1, CD1), (2, CD2)):
            if n <= len(cd):
                t, s = cd[n - 1]
                out.append({"disc": 1, "disc_tag": 0, "num": n, "title": t, "secs": s,
                            "path": f"/x/{n:03d}.{''.join(w[0] for w in t.split())}.flac"})
    if swap:      # (CD2's tracks 2 and 3 with each other's title tags)
        a = next(f for f in out if f["title"] == "Some Other Time")
        b = next(f for f in out if f["title"] == "I Almost Had A Weakness")
        a["title"], b["title"] = b["title"], a["title"]
    if not titled:
        for f in out:
            f["title"] = ""
    return out


def album(fs, **kw):
    a = {"artist": "Musica Nuda", "title": "Musica Nuda 2 (2 CD)", "year": 2006, "discs": 1,
         "tracks": fs, "barcodes": {"0094637505922"}, "catnos": set()}
    a.update(kw)
    return a


def placed(view):
    return [(t["disc"], t["title"]) for t in view["tracks"]]


class Dsc21(unittest.TestCase):
    def test_each_file_on_the_disc_of_its_title(self):
        a = album(files())
        view = mc.disc_view(a, cand())
        self.assertEqual(placed(view), [(1, "Come Together"), (2, "Why Judy Why"), (1, "Io Sono Metà"),
                                        (2, "Some Other Time"), (1, "Non Andare Via = Ne Me Quitte Pas"),
                                        (2, "I Almost Had A Weakness"), (1, "I Never Can Say Goodbye"),
                                        (1, "Splendido Splendente")])

    def test_the_album_is_decided_with_its_discs(self):
        r = mc.classify([mc.score_candidate(album(files()), cand(lens=False), CFG)], CFG)
        self.assertEqual(r["status"], "auto", r["why"])
        self.assertFalse(r["best"]["numbers_repeat"])
        self.assertIn("DSC-21", " ".join(r["best"]["notes"]))

    def test_untitled_files_by_their_names_initials(self):
        view = mc.disc_view(album(files(titled=False)), cand())
        self.assertEqual(placed(view)[:2], [(1, "Come Together"), (2, "Why Judy Why")])

    def test_the_last_file_of_a_number_by_its_number_when_its_title_is_on_that_disc(self):
        # (CD2's 2 and 3 tagged with each other's titles: still CD2's, at their own numbers - the
        # lengths say which recording each is)
        view = mc.disc_view(album(files(swap=True)), cand())
        self.assertEqual(placed(view)[3], (2, "Some Other Time"))
        self.assertEqual(placed(view)[5], (2, "I Almost Had A Weakness"))

    def test_a_title_on_the_other_disc_places_nothing(self):
        fs = files()
        next(f for f in fs if f["title"] == "Why Judy Why")["title"] = "Splendido Splendente"
        self.assertIsNone(mc.disc_view(album(fs), cand()))

    def test_two_files_of_a_number_neither_titled_nor_named_places_nothing(self):
        fs = files(titled=False)
        for f in fs:
            f["path"] = f"/x/{f['num']:03d}.flac"
        self.assertIsNone(mc.disc_view(album(fs), cand()))

    def test_disc_tags_or_a_one_disc_release_are_not_its_case(self):
        fs = files()
        fs[1]["disc_tag"] = 2
        self.assertIsNone(mc.disc_view(album(fs), cand()))
        one = cand(tracks=[dict(t, disc=1) for t in cand()["tracks"]])
        self.assertIsNone(mc.disc_view(album(files()), one))

    def test_abbr_fits(self):
        self.assertTrue(mc.abbr_fits("WJw", "Why Judy Why"))
        self.assertTrue(mc.abbr_fits("Ncsg", "I Never Can Say Goodbye"))
        self.assertTrue(mc.abbr_fits("Lcp", "Lascia Ch'io Pianga"))
        self.assertTrue(mc.abbr_fits("5", "5 + 7"))
        self.assertTrue(mc.abbr_fits("Sirene", "Sirene"))
        self.assertFalse(mc.abbr_fits("Ct", "Why Judy Why"))
        self.assertFalse(mc.abbr_fits("", "Why Judy Why"))


if __name__ == "__main__":
    unittest.main()
