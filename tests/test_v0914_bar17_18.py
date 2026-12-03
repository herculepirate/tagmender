"""BAR-17: one digit repeated is no barcode (a ripper's empty MCN). BAR-18: zbar's code is
checked against the bars' own widths (XTC - Oranges & Lemons, MFSL Ultradisc: zbar read
"015115768820" off the clean bars of 0 15775 16822 0)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import match_albums as ma  # noqa: E402
import match_core as mc  # noqa: E402

try:
    from PIL import Image, ImageDraw
except ImportError:                                   # pragma: no cover
    Image = None


def ean_modules(code):
    """The 95 modules (1 = bar) of an EAN-13 (a UPC-A as 13 digits)."""
    code = code.zfill(13)
    inv_l = {v: k for k, v in ma._EAN_L.items()}
    inv_g = {v: k for k, v in ma._EAN_G.items()}
    inv_r = {v: k for k, v in ma._EAN_R.items()}
    parity = {v: k for k, v in ma._EAN_FIRST.items()}[int(code[0])]
    bits = "101"
    for p, d in zip(parity, code[1:7]):
        bits += (inv_l if p == "L" else inv_g)[int(d)]
    bits += "01010"
    for d in code[7:]:
        bits += inv_r[int(d)]
    return bits + "101"


def barcode_image(code, module=6, height=160, margin=40, spread=0, picture=False):
    """The bars of `code` drawn black on white; `spread` widens each bar by that many pixels
    (ink spread), `picture` puts dark shapes beside the bars."""
    bits = ean_modules(code)
    w = margin * 2 + module * 95
    im = Image.new("L", (w + (200 if picture else 0), height), 255)
    d = ImageDraw.Draw(im)
    x0 = margin + (200 if picture else 0)
    for i, b in enumerate(bits):
        if b == "1":
            d.rectangle((x0 + i * module - spread, 10, x0 + (i + 1) * module - 1 + spread, height - 10), fill=0)
    if picture:
        for x in range(0, 160, 23):
            d.rectangle((x, 0, x + 9, height), fill=30)
    return im


class EmptyMcnIsNoBarcode(unittest.TestCase):
    def test_one_digit_repeated_is_no_barcode(self):
        for code in ("0000000000000", "000000000000", "7777777777777"):
            self.assertFalse(mc.valid_barcode(code), code)
        self.assertTrue(mc.valid_barcode("015775168220"))
        self.assertTrue(mc.valid_barcode("0015775168220"))

    def test_a_cues_empty_catalog_names_no_other_pressing(self):
        """The cue's "CATALOG 0000000000000" (EAC's empty MCN) in the folder's text: the scans
        show no barcode against the release (it was "scans show barcode 0000000000000")."""
        final = {"best": {"cand": {"barcodes": []}}}
        album = {"ocr_barcodes": set(), "note_barcodes": set()}
        why = ma.scans_barcode_why(final, album, "CATALOG 0000000000000\nPERFORMER \"XTC\"", [])
        self.assertEqual(why, "")


@unittest.skipIf(Image is None, "Pillow not installed")
class BarsWidthsCheckZbar(unittest.TestCase):
    def test_widths_read_a_clean_upc(self):
        self.assertEqual(ma.barcode_by_widths(barcode_image("015775168220")), "0015775168220")

    def test_widths_read_an_ean13_with_its_first_digit(self):
        self.assertEqual(ma.barcode_by_widths(barcode_image("5018766931068")), "5018766931068")

    def test_widths_read_with_ink_spread_sideways_and_upside_down(self):
        im = barcode_image("8715392182327", spread=1)
        self.assertEqual(ma.barcode_by_widths(im), "8715392182327")
        self.assertEqual(ma.barcode_by_widths(im.rotate(90, expand=True)), "8715392182327")
        self.assertEqual(ma.barcode_by_widths(im.rotate(180, expand=True)), "8715392182327")

    def test_widths_read_beside_a_picture(self):
        self.assertEqual(ma.barcode_by_widths(barcode_image("015775168220", picture=True)), "0015775168220")

    def test_no_bars_read_nothing(self):
        self.assertEqual(ma.barcode_by_widths(Image.new("L", (800, 200), 255)), "")

    def _symbol(self, data):
        return type("Sym", (), {"type": "EAN13", "data": data.encode()})()

    def test_zbars_misreading_is_replaced_by_the_widths(self):
        """zbar's "0015115768820" (passes the check digit) for bars that spell 0015775168220."""
        img = barcode_image("015775168220")
        got = ma._decoded_barcodes(lambda image, symbols: [self._symbol("0015115768820")], img, [])
        self.assertEqual(got, {"0015775168220"})

    def test_zbars_code_kept_when_the_widths_agree_or_read_nothing(self):
        img = barcode_image("015775168220")
        self.assertEqual(ma._decoded_barcodes(lambda image, symbols: [self._symbol("0015775168220")], img, []),
                         {"0015775168220"})
        blank = Image.new("L", (800, 200), 255)
        self.assertEqual(ma._decoded_barcodes(lambda image, symbols: [self._symbol("0015775168220")], blank, []),
                         {"0015775168220"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
