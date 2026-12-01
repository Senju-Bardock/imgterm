"""
The C engine against pure Python, and both against pictures decoded by other programs.

    python -m unittest discover -s tests

* C vs Python: decoding (every sample file), resizing, every renderer, GIF animations. The README promises
  that both give EXACTLY the same output, so these comparisons are exact (==), never approximate.
* Reference: tests/fixtures/expected/ holds what Pillow (PNG, JPEG) and ImageMagick (GIF) decode the sample
  files to, see tests/make_fixtures.py. Without it, a bug present in both engines would go unnoticed.
Without a C compiler the C comparisons are skipped and the rest still runs.
"""
import contextlib
import json
import os
import sys
import unittest
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import imgterm  # noqa: E402

IMAGES = HERE / "fixtures" / "images"
EXPECTED = HERE / "fixtures" / "expected"
MANIFEST = json.loads((EXPECTED / "manifest.json").read_text())
LIB = imgterm._native()  # None when there is no C compiler
NAMES = sorted(p.stem for p in IMAGES.iterdir())
STILLS = [n for n in NAMES if not n.startswith("gif_anim")]
ANIMATIONS = [n for n in NAMES if n.startswith("gif_anim")]


def path_of(name):
    return next(p for p in IMAGES.iterdir() if p.stem == name)


@contextlib.contextmanager
def engine(use_c):
    """Run the code inside with the C engine (use_c=True) or with pure Python."""
    saved = imgterm._NATIVE
    imgterm._NATIVE = LIB if use_c else None
    try:
        yield
    finally:
        imgterm._NATIVE = saved


@contextlib.contextmanager
def env(**values):
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def flat(rows):
    return bytes(c for row in rows for px in row for c in px)


def decode(name, use_c):
    with engine(use_c):
        return imgterm._decode_image(path_of(name).read_bytes())  # (w, h, rows)


def decode_gif(name, use_c):
    with engine(use_c):
        w, h, info, frames = imgterm._decode_gif(path_of(name).read_bytes())
        return w, h, info, [(flat(rows), delay) for rows, delay in frames]


def expected_pixels(name):
    return zlib.decompress((EXPECTED / (name + ".z")).read_bytes())


def luma(buf):
    return [(299 * buf[i] + 587 * buf[i + 1] + 114 * buf[i + 2]) / 1000 for i in range(0, len(buf), 3)]


class Case(unittest.TestCase):
    def assert_like(self, check, got, want, label):
        self.assertEqual(len(got), len(want), label)
        if check == "exact":
            if got != want:
                bad = next(i for i in range(len(got)) if got[i] != want[i])
                self.fail("%s: first difference at byte %d (%d != %d)" % (label, bad, got[bad], want[bad]))
        elif check in ("tol1", "rgb3"):
            tol = 1 if check == "tol1" else 3
            worst = max(abs(a - b) for a, b in zip(got, want))
            self.assertLessEqual(worst, tol, label)
        else:  # "luma": brightness only (chroma upsampling is a free choice), on average
            a, b = luma(got), luma(want)
            mean = sum(abs(x - y) for x, y in zip(a, b)) / len(a)
            self.assertLess(mean, 1.5, "%s: mean brightness difference %.2f" % (label, mean))


# ---------------------------------------------------------------------------
# Both engines against the reference decoders
# ---------------------------------------------------------------------------
class AgainstReference(Case):
    def check_all(self, use_c):
        for name in STILLS:
            with self.subTest(name=name, engine="C" if use_c else "Python"):
                w, h, rows = decode(name, use_c)
                info = MANIFEST[name]
                self.assertEqual((w, h), (info["w"], info["h"]))
                self.assert_like(info["check"], flat(rows), expected_pixels(name), name)
        for name in ANIMATIONS:
            with self.subTest(name=name, engine="C" if use_c else "Python"):
                w, h, gif, frames = decode_gif(name, use_c)
                info = MANIFEST[name]
                self.assertEqual((w, h, len(frames)), (info["w"], info["h"], info["frames"]))
                self.assertEqual(gif["loops"], info["loops"])
                for got, want in zip((d for _, d in frames), info["delays"]):
                    self.assertAlmostEqual(got, want, places=6)
                size = w * h * 3
                everything = expected_pixels(name)
                for n, (pixels, _) in enumerate(frames):
                    self.assert_like("exact", pixels, everything[n * size:(n + 1) * size], "%s frame %d" % (name, n))

    def test_python(self):
        self.check_all(False)

    @unittest.skipIf(LIB is None, "C engine not available: " + str(imgterm._NATIVE_WHY))
    def test_c(self):
        self.check_all(True)


# ---------------------------------------------------------------------------
# C against Python: must be identical
# ---------------------------------------------------------------------------
@unittest.skipIf(LIB is None, "C engine not available: " + str(imgterm._NATIVE_WHY))
class CMatchesPython(Case):
    def test_decoding(self):
        for name in STILLS:
            with self.subTest(name=name):
                self.assertEqual(decode(name, True), decode(name, False))
        for name in ANIMATIONS:
            with self.subTest(name=name):
                self.assertEqual(decode_gif(name, True), decode_gif(name, False))

    def test_reduced_jpeg_decoding(self):
        # a big photo is decoded at 1/2, 1/4 or 1/8 size when the target box is small
        for name in ("jpg_420_large", "jpg_444", "jpg_420_odd_progressive", "jpg_gray"):
            full_w, full_h = MANIFEST[name]["w"], MANIFEST[name]["h"]
            for box in ((100, 75), (50, 38), (25, 19), (10, 8), (1, 1)):
                with self.subTest(name=name, box=box):
                    results = []
                    for use_c in (True, False):
                        with engine(use_c):
                            w, h, rows = imgterm._decode_image(path_of(name).read_bytes(), box=box)
                        results.append((w, h, flat(rows)))
                    self.assertEqual(results[0], results[1])
                    w, h = results[0][:2]
                    self.assertLessEqual((w, h), (full_w, full_h))
                    self.assertGreaterEqual(w, min(box[0], full_w) // 2)  # never far below what is needed

    def test_resize(self):
        for name in ("png_rgb8", "jpg_420_odd", "png_rgba8"):
            _, _, rows = decode(name, False)
            w, h = len(rows[0]), len(rows)
            for new in ((w // 2, h // 2), (37, 29), (w * 2 + 1, h * 2 + 1), (1, 1), (5, h), (w, 1), (w, h),
                        (w * 3, h // 3 + 1)):
                with self.subTest(name=name, size=new):
                    results = []
                    for use_c in (True, False):
                        with engine(use_c):
                            results.append(imgterm._as_flat(imgterm._resize(rows, w, h, *new)))
                    self.assertEqual(results[0], results[1])

    def test_renderers(self):
        cases = (dict(), dict(max_width=30), dict(max_height=10, cell=(10, 20)), dict(max_width=7, max_height=40))
        for name in ("png_rgb8", "png_rgba8", "png_pal4_adam7", "jpg_420_odd", "gif_static_trns", "png_gray1"):
            w, h, rows = decode(name, False)
            for mode in ("blocks", "sixel", "kitty", "iterm2"):
                for colors in ("truecolor", "256"):
                    if colors == "256" and mode != "blocks":
                        continue
                    for args in cases:
                        with self.subTest(name=name, mode=mode, colors=colors, args=args):
                            outputs = []
                            for use_c in (True, False):
                                with engine(use_c), env(IMGTERM_COLORS="256" if colors == "256" else "",
                                                        TERM="xterm"):
                                    outputs.append(imgterm.render(w, h, rows, mode=mode, _term_size=(100, 40),
                                                                  _kitty_id=7, **args))
                            self.assertEqual(outputs[0], outputs[1])

    def test_gif_animation(self):
        for name in ("gif_anim_transparent", "gif_anim_subrects", "gif_anim_dispose"):
            data = path_of(name).read_bytes()
            for mode in ("blocks", "sixel"):
                with self.subTest(name=name, mode=mode):
                    results = []
                    for use_c in (True, False):
                        with engine(use_c):
                            anim = imgterm._Animation(data, (0, 0, 0), 40, None, mode, None, (100, 40))
                            anim.load_all()
                            results.append((anim.outputs, anim.delays, anim.rows))
                    self.assertEqual(results[0], results[1])
                    self.assertEqual(len(results[0][0]), MANIFEST[name]["frames"])


# ---------------------------------------------------------------------------
# Independent checks of the resizer and of the renderers (they hold in BOTH engines)
# ---------------------------------------------------------------------------
def solid(w, h, rgb):
    return [[rgb] * w for _ in range(h)]


def sixel_to_pixels(text):
    """A small independent sixel decoder: returns (width, height, rows of (r, g, b)) of the picture."""
    start = text.index("\x1bP")
    body = text[text.index("q", start) + 1:text.rindex("\x1b\\")]
    palette, pixels = {}, {}
    x = band = color = 0
    width = height = 0
    i = 0
    if body.startswith('"'):  # raster attributes "Pan;Pad;Ph;Pv
        j = i = 1
        while body[j] in "0123456789;":
            j += 1
        width, height = (int(v) for v in body[1:j].split(";")[2:4])
        i = j
    while i < len(body):
        ch = body[i]
        if ch == "#":
            j = i + 1
            while j < len(body) and body[j] in "0123456789;":
                j += 1
            nums = [int(v) for v in body[i + 1:j].split(";")]
            color = nums[0]
            if len(nums) == 5:
                palette[color] = tuple(round(v * 255 / 100) for v in nums[2:5])
            i = j
        elif ch == "!":
            j = i + 1
            while body[j].isdigit():
                j += 1
            repeat, ch = int(body[i + 1:j]), body[j]
            for k in range(repeat):
                for bit in range(6):
                    if (ord(ch) - 63) >> bit & 1:
                        pixels[(x + k, band * 6 + bit)] = palette[color]
            x += repeat
            i = j + 1
        elif ch == "$":
            x = 0
            i += 1
        elif ch == "-":
            x = 0
            band += 1
            i += 1
        elif 63 <= ord(ch) <= 126:
            for bit in range(6):
                if (ord(ch) - 63) >> bit & 1:
                    pixels[(x, band * 6 + bit)] = palette[color]
            x += 1
            i += 1
        else:
            i += 1
    return width, height, [[pixels.get((cx, cy), (0, 0, 0)) for cx in range(width)] for cy in range(height)]


def kitty_payload(text):
    """The base64 data of every chunk of a kitty graphics sequence, joined (a chunk can be of any length)."""
    import re
    return "".join(re.findall(r"\x1b_G[^;\x1b]*;([A-Za-z0-9+/=]*)\x1b\\", text))


def iterm2_payload(text):
    import re
    return re.search(r"\x1b\]1337;File=[^:\x07]*:([A-Za-z0-9+/=]*)\x07", text).group(1)


class Independent(Case):
    def both_engines(self):
        yield False
        if LIB is not None:
            yield True

    def test_resize_properties(self):
        for use_c in self.both_engines():
            with engine(use_c):
                def resize(rows, new_w, new_h):
                    return imgterm._as_flat(imgterm._resize(rows, len(rows[0]), len(rows), new_w, new_h))
                _, _, photo = decode("png_rgb8", False)
                w, h = len(photo[0]), len(photo)
                # the same size changes nothing
                self.assertEqual(resize(photo, w, h), flat(photo))
                # a solid color stays that color whatever the size (shrinking and enlarging)
                for new in ((1, 1), (7, 3), (50, 90), (w * 2, h * 2)):
                    got = resize(solid(23, 17, (12, 200, 99)), *new)
                    self.assertEqual(got, bytes((12, 200, 99)) * (new[0] * new[1]), (use_c, new))
                # blocks of 2x2 equal pixels shrunk by 2 give exactly those pixels
                blocks = [[(10, 20, 30), (10, 20, 30), (250, 5, 5), (250, 5, 5)]] * 2
                self.assertEqual(resize(blocks, 2, 1), bytes((10, 20, 30, 250, 5, 5)))
                # averaging is done in LINEAR light: black + white is sRGB 188, not 127/128
                got = resize([[(0, 0, 0), (255, 255, 255)]], 1, 1)
                self.assertIn(got[0], (187, 188), use_c)
                self.assertEqual(got[0], got[1])

                # the same with two grays, using the standard sRGB formulas written out here
                def to_linear(v):
                    v /= 255
                    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

                def to_srgb(v):
                    return 255 * (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055)

                for a, b in ((100, 200), (30, 60), (10, 240)):
                    want = to_srgb((to_linear(a) + to_linear(b)) / 2)
                    got = resize([[(a, a, a), (b, b, b)]], 1, 1)
                    self.assertLessEqual(abs(got[0] - want), 1.01, (use_c, a, b, got[0], want))

    def test_png_sent_to_kitty_and_iterm2_is_a_valid_png_of_the_same_pixels(self):
        import base64
        for use_c in self.both_engines():
            for name in ("png_rgb8", "jpg_420_odd", "png_pal4"):
                _, _, rows = decode(name, False)
                w, h = len(rows[0]), len(rows)
                with engine(use_c):
                    for mode in ("kitty", "iterm2"):
                        out = imgterm.render(w, h, rows, mode=mode, _term_size=(500, 400), cell=(1, 1),
                                             max_width=w, max_height=h)
                        png = base64.b64decode(kitty_payload(out) if mode == "kitty" else iterm2_payload(out))
                        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n", (name, mode, use_c))
                        rw, rh, back = imgterm._decode_image(png)
                        self.assertEqual((rw, rh, flat(back)), (w, h, flat(rows)), (name, mode, use_c))
                        if mode == "kitty":  # control data: transmit+display, format 100 = PNG
                            self.assertIn("a=T", out)
                            self.assertIn("f=100", out)
                            self.assertTrue(out.startswith("\x1b_G"), name)
                        else:
                            self.assertIn("\x1b]1337;File=", out)
                            self.assertIn("inline=1", out)

    def test_kitty_chunking(self):
        # the base64 data goes in pieces of at most 4096 characters; the last piece may be tiny or full-size
        import base64
        import re
        for size in (1, 100, 3071, 3072, 3073, 6150, 6144, 9217):
            png = bytes((i * 7) % 256 for i in range(size))
            out = imgterm._render_kitty(png, 10)
            controls = re.findall(r"\x1b_G([^;\x1b]*);", out)
            pieces = re.findall(r"\x1b_G[^;\x1b]*;([^\x1b]*)\x1b\\", out)
            self.assertEqual(base64.b64decode(kitty_payload(out)), png, size)
            self.assertTrue(all(len(p) <= 4096 for p in pieces), size)
            self.assertTrue(all(len(p) == 4096 for p in pieces[:-1]), size)
            self.assertIn("a=T", controls[0])
            self.assertEqual([c.endswith("m=1") for c in controls], [True] * (len(controls) - 1) + [False], size)

    def test_sixel_stream_decodes_to_the_picture(self):
        for use_c in self.both_engines():
            # mean error per channel allowed (the palette has 256 colors; a 16-color picture is almost exact)
            for name, limit in (("png_rgb8", 6.0), ("jpg_420_odd", 7.0), ("png_pal4", 1.5), ("png_gray8", 2.0)):
                _, _, rows = decode(name, False)
                w, h = len(rows[0]), len(rows)
                with engine(use_c):
                    out = imgterm.render(w, h, rows, mode="sixel", _term_size=(500, 400), cell=(1, 1),
                                         max_width=w, max_height=h)
                sw, sh, pic = sixel_to_pixels(out)
                self.assertEqual((sw, sh), (w, h), (name, use_c))
                err = sum(abs(a - b) for ra, rb in zip(pic, rows) for pa, pb in zip(ra, rb) for a, b in zip(pa, pb))
                mean = err / (w * h * 3)
                self.assertLess(mean, limit, "%s (C=%s): mean error %.2f" % (name, use_c, mean))

    def test_solid_color_blocks(self):
        for use_c in self.both_engines():
            with engine(use_c), env(IMGTERM_COLORS="", TERM="xterm"):
                out = imgterm.render(8, 8, solid(8, 8, (255, 0, 0)), mode="blocks", max_width=4,
                                     _term_size=(100, 40), cell=(9, 18))
                self.assertIn("48;2;255;0;0", out)
                self.assertNotIn("38;2", out)  # one color only: no foreground needed


# ---------------------------------------------------------------------------
# Release check (CI sets IMGTERM_REQUIRE_NATIVE=1 when testing the built wheels)
# ---------------------------------------------------------------------------
class ShippedEngine(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("IMGTERM_REQUIRE_NATIVE"), "only when IMGTERM_REQUIRE_NATIVE=1")
    def test_engine_is_the_one_inside_the_package(self):
        self.assertIsNotNone(LIB, "no C engine: %s" % imgterm._NATIVE_WHY)
        # a library built on the fly would sit in the cache folder, not next to imgterm.py
        self.assertEqual(Path(LIB._name).parent.name, "imgterm_native", LIB._name)


if __name__ == "__main__":
    unittest.main()
