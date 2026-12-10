"""SVG (a subset, drawn by imgterm's own rasteriser): compared with what rsvg-convert draws, plus robustness
(stdlib only):  python -m unittest discover -s tests

The references (tests/fixtures/svg/*.ref.z) were made with rsvg-convert by make_fixtures.py. A vector renderer can
not match another one bit by bit (anti-aliasing differs), so the test is "the same picture": a tiny mean error and
almost no pixel that is clearly different."""
import struct
import sys
import unittest
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import imgterm  # noqa: E402

FOLDER = HERE / "fixtures" / "svg"
NAMES = ("a_shapes", "b_paths", "c_grad", "d_strokes", "e_misc", "f_none")


def load(name):
    data = (FOLDER / ("svg_%s.svg" % name)).read_bytes()
    raw = zlib.decompress((FOLDER / ("svg_%s.ref.z" % name)).read_bytes())
    w, h = struct.unpack("<II", raw[:8])
    return data, w, h, raw[8:]


def flat(rows):
    return rows if isinstance(rows, bytes) else bytes(c for row in rows for px in row for c in px)


def svg(body, attrs='width="40" height="30"'):
    return ('<svg xmlns="http://www.w3.org/2000/svg" %s>%s</svg>' % (attrs, body)).encode()


class Reference(unittest.TestCase):
    def test_same_picture_as_the_reference_renderer(self):
        for name in NAMES:
            with self.subTest(name=name):
                data, w, h, ref = load(name)
                gw, gh, rows = imgterm._decode_image(data, (0, 0, 0), (w, h))
                self.assertEqual((gw, gh), (w, h))
                got = flat(rows)
                diffs = [abs(a - b) for a, b in zip(got, ref)]
                self.assertLess(sum(diffs) / len(diffs), 1.0)
                self.assertLess(sum(d > 64 for d in diffs) / len(diffs), 0.002)

    def test_background_shows_through_transparency(self):
        data = svg('<rect x="0" y="0" width="20" height="30" fill="red"/>')
        for bg in ((0, 0, 0), (10, 200, 30)):
            _, _, rows = imgterm._decode_image(data, bg, (40, 30))
            self.assertEqual(rows[5][30], bg)       # nothing drawn there
            self.assertEqual(rows[5][5], (255, 0, 0))

    def test_flat_result_matches_rows(self):
        data = load("c_grad")[0]
        w, h, rows = imgterm._decode_image(data, (0, 0, 0), (200, 100), flat=True)
        self.assertEqual(len(flat(rows)), w * h * 3)
        self.assertEqual(flat(rows), flat(imgterm._decode_image(data, (0, 0, 0), (200, 100))[2]))


class Geometry(unittest.TestCase):
    def test_size_follows_the_box_or_a_default(self):
        data = svg('<rect width="40" height="30" fill="blue"/>')
        self.assertEqual(imgterm._decode_image(data, box=(120, 400))[:2], (120, 90))  # width limits
        self.assertEqual(imgterm._decode_image(data, box=(400, 60))[:2], (80, 60))    # height limits
        w, h, _ = imgterm._decode_image(data)  # no box: about 512 on the long side, same proportions
        self.assertEqual((w, h), (512, 384))

    def test_viewbox_and_aspect_ratio(self):
        data = svg('<rect width="10" height="10" fill="red"/>', 'width="40" height="20" viewBox="0 0 10 10"')
        w, h, rows = imgterm._decode_image(data, (0, 0, 0), (40, 20))
        self.assertEqual(rows[10][20], (255, 0, 0))   # centred (xMidYMid meet): a 20x20 square in the middle
        self.assertEqual(rows[10][2], (0, 0, 0))
        data = svg('<rect width="10" height="10" fill="red"/>',
                   'width="40" height="20" viewBox="0 0 10 10" preserveAspectRatio="none"')
        w, h, rows = imgterm._decode_image(data, (0, 0, 0), (40, 20))
        self.assertEqual(rows[10][2], (255, 0, 0))    # stretched over everything

    def test_units(self):
        self.assertAlmostEqual(imgterm._svg_length("1in"), 96)
        self.assertAlmostEqual(imgterm._svg_length("25.4mm"), 96)
        self.assertAlmostEqual(imgterm._svg_length("50%", 200), 100)


class Paint(unittest.TestCase):
    def pixel(self, body, x=10, y=10, **kw):
        _, _, rows = imgterm._decode_image(svg(body), (0, 0, 0), (40, 30))
        return rows[y][x]

    def test_colors(self):
        for text, want in (("red", (255, 0, 0)), ("#0f0", (0, 255, 0)), ("#0000ff", (0, 0, 255)),
                           ("rgb(10,20,30)", (10, 20, 30)), ("rgb(100%,0%,0%)", (255, 0, 0)),
                           ("hsl(120,100%,50%)", (0, 255, 0)), ("rebeccapurple", (102, 51, 153))):
            with self.subTest(text=text):
                self.assertEqual(self.pixel('<rect width="40" height="30" fill="%s"/>' % text), want)

    def test_opacity_and_stylesheet(self):
        self.assertEqual(self.pixel('<rect width="40" height="30" fill="white" opacity="0.5"/>'), (128, 128, 128))
        self.assertEqual(self.pixel('<rect width="40" height="30" fill="white" fill-opacity="0.5"/>'), (128, 128, 128))
        css = '<style>.a{fill:#00f} #b{fill:#0f0}</style><rect class="a" width="20" height="30"/>' \
              '<rect id="b" class="a" x="20" width="20" height="30"/>'
        self.assertEqual(self.pixel(css, 5), (0, 0, 255))
        self.assertEqual(self.pixel(css, 30), (0, 255, 0))  # the id beats the class
        self.assertEqual(self.pixel('<rect width="40" height="30" fill="red" style="fill:#123456"/>'), (18, 52, 86))

    def test_fill_rule(self):
        d = "M0 0H40V30H0Z M10 8H30V22H10Z"
        self.assertEqual(self.pixel('<path d="%s" fill="red" fill-rule="nonzero"/>' % d, 20, 15), (255, 0, 0))
        self.assertEqual(self.pixel('<path d="%s" fill="red" fill-rule="evenodd"/>' % d, 20, 15), (0, 0, 0))

    def test_gradient_ends_and_middle(self):
        body = ('<defs><linearGradient id="g"><stop offset="0" stop-color="#000"/><stop offset="1" stop-color="#fff"/>'
                '</linearGradient></defs><rect width="40" height="30" fill="url(#g)"/>')
        left, mid, right = self.pixel(body, 0), self.pixel(body, 20), self.pixel(body, 39)
        self.assertLess(left[0], 10)
        self.assertGreater(right[0], 245)
        self.assertTrue(115 <= mid[0] <= 140)

    def test_use_and_transform(self):
        body = '<defs><rect id="r" width="10" height="10" fill="red"/></defs><use href="#r" x="20" y="10"/>'
        self.assertEqual(self.pixel(body, 25, 15), (255, 0, 0))
        self.assertEqual(self.pixel(body, 5, 5), (0, 0, 0))
        self.assertEqual(self.pixel('<rect width="10" height="10" fill="red" transform="translate(20 10) scale(2)"/>',
                                    35, 25), (255, 0, 0))

    def test_stroke_only_and_dashes(self):
        body = '<line x1="0" y1="15" x2="40" y2="15" stroke="white" stroke-width="4" stroke-dasharray="10 10"/>'
        self.assertEqual(self.pixel(body, 5, 15), (255, 255, 255))
        self.assertEqual(self.pixel(body, 15, 15), (0, 0, 0))
        self.assertEqual(self.pixel(body, 5, 5), (0, 0, 0))

    def test_ignored_things_draw_nothing_and_do_not_fail(self):
        body = '<text x="1" y="10">hi</text><image href="x.png" width="5" height="5"/><filter id="f"/>' \
               '<rect width="40" height="30" fill="url(#missing)"/><rect width="10" height="10" display="none"/>'
        self.assertEqual(self.pixel(body), (0, 0, 0))


class Engines(unittest.TestCase):
    @unittest.skipIf(imgterm._native() is None, "no C engine here")
    def test_c_and_python_draw_the_same(self):
        for name in NAMES:
            with self.subTest(name=name):
                data, w, h, _ = load(name)
                with_c = flat(imgterm._decode_image(data, (7, 8, 9), (w, h))[2])
                saved, imgterm._NATIVE = imgterm._NATIVE, None  # pretend the engine is not there
                try:
                    pure = flat(imgterm._decode_image(data, (7, 8, 9), (w, h))[2])
                finally:
                    imgterm._NATIVE = saved
                self.assertEqual(len(with_c), len(pure))
                self.assertLessEqual(max(abs(a - b) for a, b in zip(with_c, pure)), 2)


class Corrupt(unittest.TestCase):
    def test_garbage_gives_a_clean_error(self):
        for data in (b"<svg", b"<svg xmlns='http://www.w3.org/2000/svg'><g></svg>", b"<html><svg></html>",
                     svg("", 'width="0" height="10"'), svg("", 'width="1e12" height="1e12"'),
                     b'<!DOCTYPE svg [<!ENTITY a "x">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>'):
            with self.subTest(data=data[:40]):
                with self.assertRaises(ValueError):
                    imgterm._decode_image(data)

    def test_damaged_path_keeps_what_was_read(self):
        _, _, rows = imgterm._decode_image(svg('<path d="M0 0H40V30H0Z M5 5 L oops" fill="red"/>'), (0, 0, 0), (40, 30))
        self.assertEqual(rows[15][20], (255, 0, 0))

    def test_use_loops_and_bombs_end(self):
        loop = svg('<g id="a"><use href="#a"/><rect width="5" height="5"/></g>')
        imgterm._decode_image(loop)
        bomb = svg('<g id="a"><rect width="1" height="1"/></g>' +
                   "".join('<g id="g%d"><use href="#%s"/><use href="#%s"/></g>' % (i, "a" if i == 0 else "g%d" % (i - 1),
                                                                                  "a" if i == 0 else "g%d" % (i - 1))
                           for i in range(30)) + '<use href="#g29"/>')
        imgterm._decode_image(bomb)

    def test_api(self):
        self.assertEqual(imgterm.read_image(svg('<rect width="4" height="3"/>'))[:2], (512, 384))
        self.assertTrue(imgterm._is_svg(b'<?xml version="1.0"?>\n<!-- c --><svg xmlns="x"/>'))
        self.assertFalse(imgterm._is_svg(b"<html></html>"))


if __name__ == "__main__":
    unittest.main()
