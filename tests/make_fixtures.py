#!/usr/bin/env python3
"""
Regenerates tests/fixtures/images/ (sample PNG, JPEG and GIF files) and tests/fixtures/expected/ (what
other programs decode them to), both used by test_engines.py.

DEVELOPMENT ONLY: it needs Pillow and ImageMagick ("convert"); the tests themselves do not.
The pictures are deterministic, so running it again gives the same files.

    python tests/make_fixtures.py
"""
import io
import json
import random
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent / "fixtures" / "images"
EXPECTED = Path(__file__).resolve().parent / "fixtures" / "expected"


def scene(w, h, seed=1):
    """A synthetic 'photo': smooth gradients, hard edges, thin lines and some noise."""
    rnd = random.Random(seed)
    im = Image.new("RGB", (w, h))
    px = im.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = (int(255 * x / max(1, w - 1)), int(255 * y / max(1, h - 1)),
                        int(127 + 127 * ((x * 3 + y * 2) % 41) / 40))
    d = ImageDraw.Draw(im)
    d.ellipse((w * .15, h * .2, w * .6, h * .8), fill=(250, 220, 40), outline=(10, 10, 10), width=2)
    d.rectangle((w * .55, h * .1, w * .9, h * .45), fill=(20, 40, 200))
    d.polygon([(w * .5, h * .95), (w * .75, h * .5), (w * .95, h * .9)], fill=(200, 30, 60))
    for k in range(6):
        d.line((0, k * h // 6, w, h - k * h // 6), fill=(255, 255, 255) if k % 2 else (0, 0, 0), width=1)
    for _ in range(w * h // 12):
        x, y = rnd.randrange(w), rnd.randrange(h)
        r, g, b = px[x, y]
        n = rnd.randint(-18, 18)
        px[x, y] = (max(0, min(255, r + n)), max(0, min(255, g + n)), max(0, min(255, b + n)))
    return im


def alpha_ramp(w, h):
    a = Image.new("L", (w, h))
    px = a.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = 0 if x < w // 8 else min(255, int(255 * x / (w - 1)))
    return a


def convert(src, dst, *args):
    subprocess.run(["convert", str(src), *args, str(dst)], check=True)


def png_filter(ftype, line, prev, bpp):
    """PNG scanline filter 'ftype' (0 None, 1 Sub, 2 Up, 3 Average, 4 Paeth) of 'line' given the row above."""
    out = bytearray()
    for i, v in enumerate(line):
        a = line[i - bpp] if i >= bpp else 0
        b = prev[i]
        c = prev[i - bpp] if i >= bpp else 0
        if ftype == 0:
            pred = 0
        elif ftype == 1:
            pred = a
        elif ftype == 2:
            pred = b
        elif ftype == 3:
            pred = (a + b) // 2
        else:
            pp = a + b - c
            pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
            pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
        out.append((v - pred) & 255)
    return bytes(out)


def png_chunk(kind, body):
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def write_png_filtered(path, img, sixteen=False):
    """Non-interlaced 8-bit (or 16-bit, each sample doubled = value * 257) PNG whose rows cycle through ALL five
    filter types, with the real bytes-per-pixel of the format (the encoders in Pillow/ImageMagick
    almost never pick 'Average' for multi-byte pixels)."""
    w, h = img.size
    ctype = {"L": 0, "RGB": 2, "LA": 4, "RGBA": 6}[img.mode]
    chans = len(img.mode)
    depth = 16 if sixteen else 8
    data = img.tobytes()
    stride = w * chans
    bpp = chans * depth // 8
    raw, prev = b"", bytes(stride * depth // 8)
    for y in range(h):
        line = data[y * stride:(y + 1) * stride]
        if sixteen:
            line = bytes(b for v in line for b in (v, v))
        ftype = y % 5
        raw += bytes([ftype]) + png_filter(ftype, line, prev, bpp)
        prev = line
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, 0))
                     + png_chunk(b"IDAT", zlib.compress(raw)) + png_chunk(b"IEND", b""))


def write_png_adam7(path, img, depth):
    """Hand-made interlaced (Adam7) palette or gray PNG with a sub-byte depth (1, 2 or 4 bits), which
    ImageMagick will not write. img: Pillow 'P' (or '1' / 'L') image whose pixel values fit in 'depth' bits.
    Every pass uses a different PNG filter type so all five filters are exercised too."""
    w, h = img.size
    px = img.load()
    mode = img.mode
    raw = b""
    passes = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
    for n, (x0, y0, dx, dy) in enumerate(passes):
        xs = list(range(x0, w, dx))
        ys = list(range(y0, h, dy))
        if not xs or not ys:
            continue
        prev = bytearray(-(-len(xs) * depth // 8))
        for y in ys:
            bits = "".join(format(1 if mode == "1" and px[x, y] else 0 if mode == "1" else px[x, y], "0%db" % depth)
                           for x in xs)
            bits += "0" * (-len(bits) % 8)
            line = bytearray(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))
            ftype = n % 5
            out = png_filter(ftype, line, prev, 1)  # bpp is 1 byte for sub-byte depths
            raw += bytes([ftype]) + out
            prev = line
    ctype = 3 if mode == "P" else 0
    data = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, 1))
    if mode == "P":
        data += png_chunk(b"PLTE", bytes(img.getpalette()[:3 * (1 << depth)]))
    path.write_bytes(data + png_chunk(b"IDAT", zlib.compress(raw)) + png_chunk(b"IEND", b""))


# --------------------------------------------------------------------------
# Reference pictures made by OTHER programs (so the tests do not only compare imgterm with itself):
#   PNG   Pillow          exact (alpha: +-1, the rounding of the blend differs)
#   JPEG  Pillow          exact when the chroma is not upsampled with libjpeg's "fancy" filter (4:4:4,
#                         gray, 4:1:1); otherwise only the brightness is compared (imgterm repeats each
#                         chroma sample, libjpeg smooths them, both are valid)
#   GIF   ImageMagick     "convert -coalesce": the frames exactly as they must look on the canvas
# --------------------------------------------------------------------------
PNG_SOURCE = {"png_gray16": "png_gray8", "png_rgb16": "png_rgb8", "png_rgba16": "png_rgba8",
              "png_rgb16_adam7": "png_rgb8", "png_rgb8_allfilters": "png_rgb8", "png_rgba8_allfilters": "png_rgba8",
              "png_graya8_allfilters": "png_graya8", "png_rgb16_allfilters": "png_rgb8",
              "png_gray16_allfilters": "png_gray8"}  # 16-bit files hold the 8-bit ones scaled by 257
JPEG_EXACT = ("jpg_444", "jpg_444_progressive", "jpg_gray", "jpg_411")


def over_black(im):
    im = im.convert("RGBA")
    return Image.alpha_composite(Image.new("RGBA", im.size, (0, 0, 0, 255)), im).convert("RGB")


def make_expected():
    EXPECTED.mkdir(parents=True, exist_ok=True)
    for old in EXPECTED.iterdir():
        old.unlink()
    manifest = {}
    for path in sorted(OUT.iterdir()):
        name = path.stem
        if path.suffix == ".png":
            im = Image.open(OUT / (PNG_SOURCE.get(name, name) + ".png"))
            pic = over_black(im)
            check = "tol1" if ("rgba" in name or "graya" in name) else "exact"
            data, info = pic.tobytes(), dict(w=pic.width, h=pic.height, frames=1)
        elif path.suffix == ".jpg":
            pic = Image.open(path).convert("RGB")
            check = "rgb3" if name in JPEG_EXACT else "luma"
            data, info = pic.tobytes(), dict(w=pic.width, h=pic.height, frames=1)
        else:
            im = Image.open(path)
            delays = []
            for n in range(im.n_frames):
                im.seek(n)
                delays.append(im.info.get("duration", 0) / 1000)
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(["convert", str(path), "-coalesce", "-background", "black", "-alpha", "remove",
                                "-alpha", "off", str(Path(tmp) / "f-%d.ppm")], check=True)
                frames = []
                for n in range(im.n_frames):
                    ppm = (Path(tmp) / ("f-%d.ppm" % n)).read_bytes()
                    frames.append(ppm.split(b"\n", 3)[3])
            data = b"".join(frames)
            check = "exact"
            info = dict(w=im.width, h=im.height, frames=im.n_frames, delays=delays, loops=im.info.get("loop"))
        info["check"] = check
        manifest[name] = info
        (EXPECTED / (name + ".z")).write_bytes(zlib.compress(data, 9))
    (EXPECTED / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
    print("expected:", len(manifest), "pictures,", sum(p.stat().st_size for p in EXPECTED.iterdir()) // 1024, "KiB")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.iterdir():
        old.unlink()
    big = scene(96, 64)
    odd = scene(37, 29, seed=2)

    # ---- PNG ---------------------------------------------------------------
    big.save(OUT / "png_rgb8.png")
    odd.save(OUT / "png_rgb8_odd.png")
    rgba = big.copy()
    rgba.putalpha(alpha_ramp(*big.size))
    rgba.save(OUT / "png_rgba8.png")
    big.convert("L").save(OUT / "png_gray8.png")
    la = big.convert("LA")
    la.putalpha(alpha_ramp(*big.size))
    la.save(OUT / "png_graya8.png")
    pal16 = big.quantize(16, dither=Image.Dither.NONE)
    pal16.save(OUT / "png_pal4.png")
    big.quantize(4, dither=Image.Dither.NONE).save(OUT / "png_pal2.png")
    big.convert("1", dither=Image.Dither.NONE).save(OUT / "png_gray1.png")
    pal = big.quantize(64, dither=Image.Dither.NONE)
    pal.save(OUT / "png_pal8_trns.png", transparency=3)
    big.save(OUT / "png_rgb8_colorkey.png", transparency=big.getpixel((1, 1)))
    big.convert("L").save(OUT / "png_gray8_colorkey.png", transparency=big.convert("L").getpixel((1, 1)))
    write_png_filtered(OUT / "png_rgb8_allfilters.png", big)
    write_png_filtered(OUT / "png_rgba8_allfilters.png", rgba)
    write_png_filtered(OUT / "png_graya8_allfilters.png", la)
    write_png_filtered(OUT / "png_rgb16_allfilters.png", big, sixteen=True)
    write_png_filtered(OUT / "png_gray16_allfilters.png", big.convert("L"), sixteen=True)
    convert(OUT / "png_rgb8.png", OUT / "png_rgb8_adam7.png", "-interlace", "PNG")
    convert(OUT / "png_rgba8.png", OUT / "png_rgba8_adam7.png", "-interlace", "PNG")
    write_png_adam7(OUT / "png_pal4_adam7.png", pal16, 4)
    write_png_adam7(OUT / "png_pal2_adam7.png", big.quantize(4, dither=Image.Dither.NONE), 2)
    write_png_adam7(OUT / "png_gray1_adam7.png", big.convert("1", dither=Image.Dither.NONE), 1)
    convert(OUT / "png_rgb8_odd.png", OUT / "png_rgb8_odd_adam7.png", "-interlace", "PNG")
    for src, dst, ctype in (("png_rgb8", "png_rgb16", 2), ("png_rgba8", "png_rgba16", 6), ("png_gray8", "png_gray16", 0)):
        convert(OUT / (src + ".png"), OUT / (dst + ".png"), "-depth", "16", "-define", "png:bit-depth=16",
                "-define", "png:color-type=%d" % ctype)
    convert(OUT / "png_rgb16.png", OUT / "png_rgb16_adam7.png", "-define", "png:bit-depth=16",
            "-define", "png:color-type=2", "-interlace", "PNG")

    # ---- JPEG --------------------------------------------------------------
    for name, sub in (("444", 0), ("422", 1), ("420", 2)):
        big.save(OUT / ("jpg_%s.jpg" % name), quality=88, subsampling=sub)
    odd.save(OUT / "jpg_420_odd.jpg", quality=88, subsampling=2)
    big.convert("L").save(OUT / "jpg_gray.jpg", quality=88)
    big.save(OUT / "jpg_420_progressive.jpg", quality=88, subsampling=2, progressive=True)
    big.save(OUT / "jpg_444_progressive.jpg", quality=88, subsampling=0, progressive=True)
    odd.save(OUT / "jpg_420_odd_progressive.jpg", quality=88, subsampling=2, progressive=True)
    big.save(OUT / "jpg_420_optimized.jpg", quality=60, subsampling=2, optimize=True)
    big.save(OUT / "jpg_420_restart.jpg", quality=88, subsampling=2, restart_marker_blocks=3)
    convert(OUT / "jpg_444.jpg", OUT / "jpg_440.jpg", "-sampling-factor", "1x2", "-quality", "88")
    convert(OUT / "jpg_444.jpg", OUT / "jpg_411.jpg", "-sampling-factor", "4:1:1", "-quality", "88")
    convert(OUT / "jpg_444.jpg", OUT / "jpg_420_prog_scans.jpg", "-sampling-factor", "2x2", "-interlace", "JPEG",
            "-quality", "75")
    scene(200, 150, seed=3).save(OUT / "jpg_420_large.jpg", quality=85, subsampling=2)

    # ---- GIF ---------------------------------------------------------------
    big.quantize(64, dither=Image.Dither.NONE).save(OUT / "gif_static.gif", interlace=False)
    big.quantize(64, dither=Image.Dither.NONE).save(OUT / "gif_static_interlaced.gif", interlace=True)
    odd.quantize(32).save(OUT / "gif_static_odd.gif")
    big.quantize(64, dither=Image.Dither.NONE).save(OUT / "gif_static_trns.gif", transparency=5)

    frames = []
    for i in range(6):
        f = Image.new("RGB", (64, 48), (30, 30, 60))
        d = ImageDraw.Draw(f)
        d.rectangle((4 + i * 8, 6 + i * 3, 20 + i * 8, 22 + i * 3), fill=(220, 60 + i * 30, 40))
        d.ellipse((40 - i * 4, 24, 58 - i * 4, 42), fill=(40, 200, 90))
        frames.append(f.quantize(16, dither=Image.Dither.NONE))
    frames[0].save(OUT / "gif_anim.gif", save_all=True, append_images=frames[1:],
                   duration=[60, 80, 100, 60, 120, 40], loop=0, optimize=False)
    frames[0].save(OUT / "gif_anim_dispose.gif", save_all=True, append_images=frames[1:],
                   duration=50, loop=2, disposal=[0, 1, 2, 3, 2, 1], optimize=False)

    tr = []
    for i in range(5):
        f = Image.new("P", (48, 36), 0)
        f.putpalette([0, 0, 0] + [255, 0, 0] + [0, 255, 0] + [0, 0, 255] + [255, 255, 0] * 252)
        d = ImageDraw.Draw(f)
        d.rectangle((2 + i * 6, 4 + i * 2, 14 + i * 6, 16 + i * 2), fill=1 + i % 4)
        tr.append(f)
    tr[0].save(OUT / "gif_anim_transparent.gif", save_all=True, append_images=tr[1:], duration=70,
               loop=0, transparency=0, disposal=2)
    tr[0].save(OUT / "gif_anim_transparent_keep.gif", save_all=True, append_images=tr[1:], duration=70,
               loop=0, transparency=0, disposal=1)
    # animation that Pillow stores as small sub-rectangles with offsets
    sub = []
    base = scene(64, 48, seed=4).quantize(64, dither=Image.Dither.NONE).convert("RGB")
    for i in range(5):
        f = base.copy()
        ImageDraw.Draw(f).rectangle((10 + i * 7, 10, 20 + i * 7, 20), fill=(255, 255, 255))
        sub.append(f)
    sub[0].save(OUT / "gif_anim_subrects.gif", save_all=True, append_images=sub[1:], duration=40, loop=0,
                optimize=True)

    print(len(list(OUT.iterdir())), "files,", sum(p.stat().st_size for p in OUT.iterdir()) // 1024, "KiB")
    make_expected()


if __name__ == "__main__":
    main()
