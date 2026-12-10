"""WebP (lossless and lossy): container, error handling and the public API (stdlib only):  python -m unittest discover -s tests

Pixel-exactness against Pillow for every sample picture is in test_engines.py (the webp_* files)."""
import struct
import sys
import unittest
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import imgterm  # noqa: E402

FIXTURES = HERE / "fixtures"
RGB = (FIXTURES / "images" / "webp_rgb.webp").read_bytes()
RGBA = (FIXTURES / "images" / "webp_rgba.webp").read_bytes()
VP8X = (FIXTURES / "webp_vp8x.webp").read_bytes()
LOSSY = (FIXTURES / "images" / "webp_lossy_q50.webp").read_bytes()
LOSSY_ODD = (FIXTURES / "images" / "webp_lossy_odd.webp").read_bytes()
LOSSY_ALPHA = (FIXTURES / "images" / "webp_lossy_rgba_filter_h.webp").read_bytes()
ANIM = (FIXTURES / "webp_anim.webp").read_bytes()


def flat(rows):
    return bytes(c for row in rows for px in row for c in px)


class Container(unittest.TestCase):
    def test_simple_and_extended_container_give_the_same_picture(self):
        w, h, rows = imgterm._decode_image(VP8X)  # VP8X + VP8L + EXIF chunks
        self.assertEqual((w, h), (96, 64))
        self.assertEqual(flat(rows), flat(imgterm._decode_image(RGB)[2]))  # same source, lossless

    def test_detected_by_content_not_by_name(self):
        self.assertEqual(imgterm.read_image(RGB)[:2], (96, 64))  # bytes, no file name at all

    def test_background_shows_through_transparency(self):
        black = flat(imgterm._decode_image(RGBA, (0, 0, 0))[2])
        white = flat(imgterm._decode_image(RGBA, (255, 255, 255))[2])
        self.assertNotEqual(black, white)
        self.assertTrue(all(b <= w for b, w in zip(black, white)))
        w, h, rows = imgterm._decode_image(RGBA, (9, 8, 7))
        self.assertEqual(rows[0][0], (9, 8, 7))  # the alpha ramp is fully transparent at the left edge

    def test_flat_result_matches_rows(self):
        w, h, rows = imgterm._decode_image(RGBA, flat=True)
        pixels = rows if isinstance(rows, bytes) else flat(rows)
        self.assertEqual(len(pixels), w * h * 3)


class Unsupported(unittest.TestCase):
    def test_riff_that_is_not_webp(self):
        with self.assertRaises(ValueError):
            imgterm._decode_image(b"RIFF\x04\x00\x00\x00WAVE")


def riff(*chunks):
    body = b"WEBP" + b"".join(k + struct.pack("<I", len(p)) + p + (b"\0" if len(p) & 1 else b"") for k, p in chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


class Lossy(unittest.TestCase):
    def test_lossy_decodes(self):
        w, h, rows = imgterm._decode_image(LOSSY)
        self.assertEqual((w, h), (96, 64))
        self.assertEqual(len(rows), 64)
        self.assertEqual(len(rows[0]), 96)

    def test_odd_size_is_cropped_not_padded(self):
        w, h, rows = imgterm._decode_image(LOSSY_ODD)  # 33x31 = 3x2 macroblocks of 16x16
        self.assertEqual((w, h, len(rows), len(rows[0])), (33, 31, 31, 33))

    def test_alpha_chunk_in_an_extended_container(self):
        chunks = dict(imgterm._webp_chunks(LOSSY_ALPHA))
        self.assertIn(b"ALPH", chunks)
        vp8x = bytes([0x10, 0, 0, 0]) + (95).to_bytes(3, "little") + (63).to_bytes(3, "little")  # alpha flag, 96x64
        wrapped = riff((b"VP8X", vp8x), (b"ALPH", chunks[b"ALPH"]), (b"VP8 ", chunks[b"VP8 "]))
        w, h, rows = imgterm._decode_image(wrapped, (0, 0, 0))
        self.assertEqual(flat(rows), flat(imgterm._decode_image(LOSSY_ALPHA, (0, 0, 0))[2]))
        white = flat(imgterm._decode_image(wrapped, (255, 255, 255))[2])
        self.assertNotEqual(white, flat(rows))  # the transparent part shows the background
        self.assertEqual(imgterm._decode_image(wrapped, (9, 8, 7))[2][0][0], (9, 8, 7))  # fully transparent corner

    def test_without_the_alpha_chunk_the_picture_is_opaque(self):
        chunks = dict(imgterm._webp_chunks(LOSSY_ALPHA))
        opaque = riff((b"VP8 ", chunks[b"VP8 "]))
        self.assertNotEqual(imgterm._decode_image(opaque, (9, 8, 7))[2][0][0], (9, 8, 7))

    def test_alpha_of_unknown_compression(self):
        chunks = dict(imgterm._webp_chunks(LOSSY_ALPHA))
        bad = riff((b"ALPH", bytes([0x02]) + chunks[b"ALPH"][1:]), (b"VP8 ", chunks[b"VP8 "]))
        with self.assertRaisesRegex(ValueError, "alpha"):
            imgterm._decode_image(bad)

    def test_bad_start_code_and_non_key_frame(self):
        vp8 = bytearray(dict(imgterm._webp_chunks(LOSSY_ODD))[b"VP8 "])
        for index, value in ((3, 0x9C), (0, vp8[0] | 1)):  # start code, "inter frame" bit
            broken = bytearray(vp8)
            broken[index] = value
            with self.subTest(index=index), self.assertRaises(ValueError):
                imgterm._decode_image(riff((b"VP8 ", bytes(broken))))

    def test_truncated(self):
        for cut in list(range(0, 40)) + list(range(40, len(LOSSY_ODD), 23)):
            with self.subTest(cut=cut):
                try:
                    imgterm._decode_image(LOSSY_ODD[:cut])
                except ValueError:
                    pass

    def test_flipped_bytes(self):
        import random
        rnd = random.Random(5)
        for source in (LOSSY_ODD, LOSSY_ALPHA):
            for _ in range(60):
                data = bytearray(source)
                for _ in range(rnd.randint(1, 4)):
                    data[rnd.randrange(20, len(data))] ^= 1 << rnd.randrange(8)
                try:
                    imgterm._decode_image(bytes(data))
                except ValueError:
                    pass


class Corrupt(unittest.TestCase):
    """Damaged files must raise ValueError (never hang, never another exception type)."""

    def test_truncated_at_every_length(self):
        for cut in list(range(0, 60)) + list(range(60, len(RGB), 97)):
            data = RGB[:cut]
            with self.subTest(cut=cut):
                try:
                    imgterm._decode_image(data)
                except ValueError:
                    pass

    def test_flipped_bytes(self):
        import random
        rnd = random.Random(11)
        for source in (RGB, RGBA):
            for _ in range(150):
                data = bytearray(source)
                for _ in range(rnd.randint(1, 4)):
                    data[rnd.randrange(30, len(data))] ^= 1 << rnd.randrange(8)
                try:
                    imgterm._decode_image(bytes(data))
                except ValueError:
                    pass

    def test_bad_signature_and_version(self):
        chunks = imgterm._webp_chunks(RGB)
        payload = bytearray(next(p for k, p in chunks if k == b"VP8L"))
        for index, value in ((0, 0x2E), (4, payload[4] | 0xE0)):  # signature, version bits
            broken = bytearray(payload)
            broken[index] = value
            data = b"WEBP" + b"VP8L" + struct.pack("<I", len(broken)) + bytes(broken)
            data = b"RIFF" + struct.pack("<I", len(data)) + data
            with self.subTest(index=index), self.assertRaises(ValueError):
                imgterm._decode_image(data)


@unittest.skipIf(imgterm._native() is None, "C engine not available")
class Engines(unittest.TestCase):
    """The C engine decodes WebP (lossy, lossless, alpha) with exactly the pixels of the Python code."""

    def both(self, data, background):
        c = imgterm._decode_image(data, background)
        saved, imgterm._NATIVE = imgterm._NATIVE, None
        try:
            py = imgterm._decode_image(data, background)
        finally:
            imgterm._NATIVE = saved
        return c, py

    def test_same_pixels_with_a_colored_background(self):
        names = ["webp_lossy_rgba_filter_h", "webp_lossy_rgba_filter_v", "webp_lossy_rgba_raw", "webp_lossy_q95",
                 "webp_lossy_odd", "webp_rgba", "webp_pal16", "webp_large"]
        for name in names:
            data = (FIXTURES / "images" / (name + ".webp")).read_bytes()
            for background in ((0, 0, 0), (200, 100, 50)):
                with self.subTest(name=name, background=background):
                    c, py = self.both(data, background)
                    self.assertEqual(c, py)

    def test_damaged_files_still_give_a_clean_error(self):
        for data in (LOSSY_ODD, LOSSY_ALPHA, RGB):
            for cut in (12, 30, 60, len(data) // 3, len(data) // 2):
                with self.subTest(size=len(data), cut=cut):
                    with self.assertRaises(ValueError):
                        imgterm._decode_image(data[:cut])


class Api(unittest.TestCase):
    def test_renders_and_resolves(self):
        w, h, rows = imgterm._decode_image(RGB)
        text = imgterm.render(w, h, rows, mode="blocks", max_width=20, cell=(9, 18), _term_size=(80, 24))
        self.assertGreater(len(text), 100)

    def test_extension_is_accepted(self):
        source, error = imgterm._resolve(str(FIXTURES / "images" / "webp_rgb.webp"), None)
        self.assertIsNone(error)


if __name__ == "__main__":
    unittest.main()


def canvases(name):
    """What libwebp's animation decoder composes: one full RGBA canvas per frame."""
    raw = zlib.decompress((FIXTURES / ("webp_anim_%s.rgba.z" % name)).read_bytes())
    return raw


def blend(rgba, background):
    out = bytearray()
    for i in range(0, len(rgba), 4):
        r, g, b, a = rgba[i:i + 4]
        if a == 255:
            out += bytes((r, g, b))
        else:
            out += bytes(((r * a + background[0] * (255 - a)) // 255, (g * a + background[1] * (255 - a)) // 255,
                          (b * a + background[2] * (255 - a)) // 255))
    return bytes(out)


ANIMATIONS = ("lossless", "lossless_alpha", "lossy", "lossy_alpha", "subrects", "mixed", "kmax1")


class Animated(unittest.TestCase):
    def decode(self, name, background=(0, 0, 0), flat_rows=False):
        data = (FIXTURES / ("webp_anim_%s.webp" % name)).read_bytes()
        w, h, info, frames = imgterm._decode_webp_anim(data, background, flat_rows)
        return data, w, h, info, list(frames)

    def test_every_frame_is_what_libwebp_composes(self):
        for name in ANIMATIONS:
            for background in ((0, 0, 0), (255, 255, 255), (30, 120, 200)):
                with self.subTest(name=name, background=background):
                    _, w, h, _, frames = self.decode(name, background)
                    raw = canvases(name)
                    self.assertEqual(len(raw), len(frames) * w * h * 4)
                    for i, (rows, _) in enumerate(frames):
                        want = blend(raw[i * w * h * 4:(i + 1) * w * h * 4], background)
                        got = rows if isinstance(rows, bytes) else flat(rows)
                        self.assertEqual(got, want, "frame %d" % i)

    def test_delays_and_loops(self):
        _, _, _, info, frames = self.decode("lossless_alpha")
        self.assertEqual([round(d * 1000) for _, d in frames], [40, 80, 120, 60, 100])
        self.assertEqual(info["loops"], 2)  # the file says "play 3 times" = 2 repeats
        self.assertEqual(self.decode("lossless")[3]["loops"], 0)  # 0 = forever
        self.assertIsNone(self.decode("lossy_alpha")[3]["loops"])  # 1 = once
        data = (FIXTURES / "webp_anim_lossless_alpha.webp").read_bytes()
        self.assertEqual([round(d * 1000) for d in imgterm._webp_delays(data)], [40, 80, 120, 60, 100])

    def test_still_api_gives_the_first_frame(self):
        data = (FIXTURES / "webp_anim_subrects.webp").read_bytes()
        w, h, rows = imgterm._decode_image(data, (5, 6, 7))
        raw = canvases("subrects")
        self.assertEqual(flat(rows), blend(raw[:w * h * 4], (5, 6, 7)))
        self.assertEqual(imgterm.read_image(data)[:2], (w, h))

    def test_read_gif_reads_animated_webp_too(self):
        data = (FIXTURES / "webp_anim_lossy.webp").read_bytes()
        w, h, frames, loops = imgterm.read_gif(data)
        self.assertEqual((w, h, len(frames), loops), (48, 32, 4, 0))

    def test_flat_frames(self):
        for name in ("lossless_alpha", "lossy"):
            _, w, h, _, flat_frames = self.decode(name, flat_rows=True)
            _, _, _, _, row_frames = self.decode(name)
            for (a, _), (b, _) in zip(flat_frames, row_frames):
                self.assertEqual(a if isinstance(a, bytes) else flat(a), flat(b))

    def test_detection(self):
        self.assertTrue(imgterm._webp_is_animated(ANIM))
        self.assertFalse(imgterm._webp_is_animated(RGB))
        self.assertFalse(imgterm._webp_is_animated(VP8X))

    def test_rendered_as_an_animation(self):
        data = (FIXTURES / "webp_anim_mixed.webp").read_bytes()
        anim = imgterm._Animation(data, (0, 0, 0), None, None, "blocks", (8, 16), (80, 24))
        self.assertEqual(len(anim.plan), 6)
        anim.start()
        self.assertTrue(anim.get(5))
        self.assertFalse(anim.get(6))
        self.assertEqual(len(anim.outputs), 6)

    def test_damaged_files_give_a_clean_error_or_fewer_frames(self):
        for name in ANIMATIONS:
            data = (FIXTURES / ("webp_anim_%s.webp" % name)).read_bytes()
            for cut in (12, 30, 40, 60, len(data) // 3, len(data) // 2, len(data) - 40):
                with self.subTest(name=name, cut=cut):
                    try:
                        _, _, _, frames = imgterm._decode_webp_anim(data[:cut], (0, 0, 0))
                        list(frames)
                    except ValueError:
                        pass

    def test_frame_outside_the_canvas(self):
        data = bytearray((FIXTURES / "webp_anim_lossless.webp").read_bytes())
        data[24:27] = (0).to_bytes(3, "little")  # canvas 1 pixel wide: the frames do not fit
        with self.assertRaises(ValueError):
            _, _, _, frames = imgterm._decode_webp_anim(bytes(data))
            list(frames)

    def test_animation_without_frames(self):
        with self.assertRaises(ValueError):
            imgterm._decode_webp_anim(riff((b"VP8X", bytes([2, 0, 0, 0, 3, 0, 0, 3, 0, 0])), (b"ANIM", bytes(6))))
