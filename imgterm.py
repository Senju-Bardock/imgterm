"""
imgterm.py
Display a PNG, JPEG, WebP, SVG or (animated) GIF image in the terminal (Windows, Linux,
macOS) using ONLY the Python standard library: nothing to pip install.

It picks the best renderer your terminal supports:

    sixel   real pixels (Windows Terminal, WezTerm, foot, xterm -ti vt340, ...)
    kitty   real pixels (kitty, Ghostty)
    iterm2  real pixels (iTerm2, WezTerm)
    blocks  universal fallback: quadrant characters, 2x2 sub-pixels per cell,
            best-fit glyph and gamma-correct resizing

Usage as a module:
    from imgterm import show_image
    show_image("photo.png")                         # relative or absolute path
    show_image("photo.jpg")                         # JPEG works the same way
    show_image("photo.webp")                        # WebP, lossless or lossy, with transparency (animated too)
    show_image("logo.svg")                          # SVG (a subset: shapes, paths, gradients...), drawn sharp at the size it is shown
    show_image("dance.gif")                         # GIFs and animated WebPs are animated (Ctrl+C stops it)
    show_image("dance.gif", loops=2)                # play it twice (0 = forever)
    show_image("Senju_Bardock.png", folder="visual")
    show_image("https://site.com/image.png")        # URLs work too
    show_image("photo.png", max_width=60)           # limit width (columns)
    show_image("photo.png", mode="blocks")          # force a renderer
    show_image(image_bytes)                         # the bytes of a PNG/JPEG/WebP/GIF you already have

Usage from the terminal:
    python imgterm.py photo.png
    python imgterm.py photo.png --folder visual --width 60 --mode sixel
    python imgterm.py dance.gif --loops 3
    curl -s https://site.com/image.png | python imgterm.py -    # "-" reads the image from stdin
    python imgterm.py --version

Speed: there is an optional native engine written in C (imgterm_core.c) that does
the heavy lifting (PNG/JPEG/GIF decoding, resizing, rendering). It is found next to
this file, or compiled once with the C compiler of the machine; when it is not
available everything runs in pure Python with the same output, only slower.

Environment variables (optional):
    IMGTERM_MODE    sixel | kitty | iterm2 | blocks   (skips auto-detection)
    IMGTERM_CELL    WxH size of one character cell in pixels, e.g. 10x20
    IMGTERM_NATIVE  0 = never use the C engine (pure Python)
"""

import argparse
import base64
import heapq
import math
import os
import re
import shutil
import struct
import sys
import threading
import time
import urllib.request
import zlib
from array import array
from functools import lru_cache
from itertools import accumulate, chain, count, groupby
from pathlib import Path

__version__ = "1.3.1"

__all__ = ["show_image", "preload", "read_image", "read_gif", "read_png", "render", "detect_mode",
           "native_available"]

MODES = ("auto", "sixel", "kitty", "iterm2", "blocks")
DEFAULT_CELL = (9, 18)  # pixels (width, height) of a character cell if unknown


# ---------------------------------------------------------------------------
# 1. Terminal preparation and capability detection
# ---------------------------------------------------------------------------
def prepare_terminal():
    """Enable ANSI escape sequences on Windows and UTF-8 output everywhere."""
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                # 0x0004 = ENABLE_VIRTUAL_TERMINAL_PROCESSING
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            os.system("")
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


_DA1 = re.compile(r"\x1b\[\?([\d;]*)c")
_CELL = re.compile(r"\x1b\[6;(\d+);(\d+)t")


def _query_terminal(timeout=0.5):
    """
    Ask the terminal two things in one go:
        CSI 16 t -> size of a character cell in pixels
        CSI c    -> device attributes (the list contains 4 when sixel is supported)
    Returns (supports_sixel, (cell_w, cell_h) or None).
    """
    try:
        if not sys.stdout.isatty():
            return False, None
        # With a pipe on stdin (curl ... | imgterm -) the reply can still be read from
        # the controlling terminal on Linux/macOS; on Windows there is no safe way, so
        # auto-detection of sixel is skipped there (use --mode).
        own_tty = not sys.stdin.isatty()
        if own_tty and os.name == "nt":
            return False, None
    except Exception:
        return False, None

    query = "\x1b[16t\x1b[c"
    buf = ""
    try:
        if os.name == "nt":
            import ctypes
            import msvcrt

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-10)
            old = ctypes.c_ulong()
            have_mode = kernel32.GetConsoleMode(handle, ctypes.byref(old))
            if have_mode:
                # 0x0200 = ENABLE_VIRTUAL_TERMINAL_INPUT (receive the reply raw)
                kernel32.SetConsoleMode(handle, old.value | 0x0200)
            try:
                sys.stdout.write(query)
                sys.stdout.flush()
                end = time.time() + timeout
                while time.time() < end and not _DA1.search(buf):
                    if msvcrt.kbhit():
                        buf += msvcrt.getwch()
                    else:
                        time.sleep(0.005)
                time.sleep(0.02)
                while msvcrt.kbhit():  # drain leftovers so input() stays clean
                    msvcrt.getwch()
            finally:
                if have_mode:
                    kernel32.SetConsoleMode(handle, old.value)
        else:
            import select
            import termios
            import tty

            fd = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY) if own_tty else sys.stdin.fileno()
            try:
                saved = termios.tcgetattr(fd)
            except Exception:
                if own_tty:
                    os.close(fd)
                raise
            try:
                tty.setcbreak(fd)
                sys.stdout.write(query)
                sys.stdout.flush()
                end = time.time() + timeout
                while time.time() < end and not _DA1.search(buf):
                    ready, _, _ = select.select([fd], [], [], max(0.0, end - time.time()))
                    if ready:
                        buf += os.read(fd, 256).decode("latin-1")
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                termios.tcflush(fd, termios.TCIFLUSH)
                if own_tty:
                    os.close(fd)
    except Exception:
        return False, None

    sixel = False
    cell = None
    match = _DA1.search(buf)
    if match:
        sixel = "4" in match.group(1).split(";")
    match = _CELL.search(buf)
    if match and int(match.group(1)) > 0 and int(match.group(2)) > 0:
        cell = (int(match.group(2)), int(match.group(1)))
    return sixel, cell


_CAPS = None


def _terminal_caps():
    """Detect (once) the best renderer and the cell size. Cached."""
    global _CAPS
    if _CAPS is not None:
        return _CAPS
    prepare_terminal()
    env = os.environ

    sixel, cell = _query_terminal()

    mode = "blocks"
    forced = env.get("IMGTERM_MODE", "").strip().lower()
    if forced in MODES[1:]:
        mode = forced
    elif env.get("KITTY_WINDOW_ID") or env.get("TERM") == "xterm-kitty" \
            or env.get("TERM_PROGRAM") == "ghostty":
        mode = "kitty"
    elif env.get("TERM_PROGRAM") in ("iTerm.app", "WezTerm"):
        mode = "iterm2"
    elif sixel:
        mode = "sixel"

    custom = re.fullmatch(r"(\d+)[xX](\d+)", env.get("IMGTERM_CELL", "").strip())
    if custom:
        cell = (int(custom.group(1)), int(custom.group(2)))
    _CAPS = {"mode": mode, "cell": cell or DEFAULT_CELL}
    return _CAPS


def detect_mode():
    """Return the renderer that auto-detection would use."""
    return _terminal_caps()["mode"]


def _truecolor():
    if os.environ.get("IMGTERM_COLORS") == "256":
        return False
    if os.name == "nt":
        return True
    return os.environ.get("TERM", "") not in ("linux", "dumb", "vt100", "vt220")


# ---------------------------------------------------------------------------
# 1b. Native engine (optional): imgterm_core.c, loaded with ctypes
#
# Pictures travel through the native code as FLAT buffers: bytes of r,g,b,r,g,b...
# row after row (width * height * 3). The pure Python code keeps using lists of
# rows of (r, g, b) tuples. Both give exactly the same output.
# ---------------------------------------------------------------------------
_NATIVE = False  # False = not tried yet, None = not available, else the loaded library
_NATIVE_WHY = "not loaded yet"
_NATIVE_LOCK = threading.Lock()
_NATIVE_ABI = 5


def _lib_name():
    if os.name == "nt":
        return "imgterm_core.dll"
    return "imgterm_core.dylib" if sys.platform == "darwin" else "imgterm_core.so"


def _module_dir():
    try:
        return Path(__file__).resolve().parent
    except NameError:  # exec()'d from a string (README option 2): nothing to look for
        return None


def _compile_native(source, target):
    """Compile imgterm_core.c with whatever C compiler is installed. True on success."""
    import shlex
    import subprocess

    flags = ["-O3", "-ffp-contract=off", "-std=c99", "-shared"] + ([] if os.name == "nt" else ["-fPIC"])
    tmp = target.with_name("%s.%d.tmp" % (target.name, os.getpid()))
    for name in (os.environ.get("CC"), "cc", "gcc", "clang"):
        if not name:
            continue
        cmd = shlex.split(name)
        exe = shutil.which(cmd[0])
        if not exe:
            continue
        try:
            done = subprocess.run([exe] + cmd[1:] + flags + ["-o", str(tmp), str(source), "-lm"],
                                  capture_output=True, timeout=120)
        except Exception:
            continue
        if done.returncode == 0 and tmp.exists():
            os.replace(tmp, target)
            return True
    try:
        tmp.unlink()
    except OSError:
        pass
    return False


def _open_library(path):
    import ctypes

    lib = ctypes.CDLL(str(path))
    if lib.imgterm_abi() != _NATIVE_ABI:
        raise OSError("imgterm_core was built for another version of imgterm")
    return lib


def _find_native():
    """Look for a built library next to this file; otherwise build it once (cached)."""
    global _NATIVE_WHY
    here = _module_dir()
    if here is None:
        _NATIVE_WHY = "running from a string, there is no file to look next to"
        return None
    name = _lib_name()
    folders = [here, here / "imgterm_native"]
    for folder in folders:
        if (folder / name).is_file():
            try:
                return _open_library(folder / name)
            except Exception as error:
                _NATIVE_WHY = "could not load %s: %s" % (folder / name, error)
    source = next((f / "imgterm_core.c" for f in folders if (f / "imgterm_core.c").is_file()), None)
    if source is None:
        _NATIVE_WHY = "%s not found (build it with: python build_native.py)" % name
        return None
    import hashlib
    import platform

    if os.name == "nt":
        cache = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "imgterm"
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "imgterm"
    tag = hashlib.sha1(source.read_bytes()).hexdigest()[:12]
    target = cache / ("imgterm_core-%s-%s-%s%s" % (tag, sys.platform, platform.machine() or "any",
                                                   Path(name).suffix))
    failed = target.with_name(target.name + ".failed")
    try:
        if target.is_file():
            return _open_library(target)
        if failed.is_file() and time.time() - failed.stat().st_mtime < 86400:
            _NATIVE_WHY = "no C compiler found the last time it was tried (retried once a day)"
            return None
        cache.mkdir(parents=True, exist_ok=True)
        if _compile_native(source, target):
            return _open_library(target)
        failed.write_bytes(b"")
        _NATIVE_WHY = "no working C compiler (cc, gcc or clang) to build imgterm_core.c"
    except Exception as error:
        _NATIVE_WHY = "could not build/load the native engine: %s" % error
    return None


def _bind(lib):
    """Declare the C signatures and hand the lookup tables (computed here) to C."""
    import ctypes as C

    vp, i, st = C.c_void_p, C.c_int, C.c_size_t
    pp = C.POINTER(C.c_void_p)
    sig = {
        "png_to_rgb": (i, [vp, st, i, i, i, i, i, vp, i, vp, vp, vp]),
        "resize_init": (None, [vp, vp]),
        "resize_rgb": (i, [vp, i, i, i, i, vp]),
        "render_blocks": (i, [vp, i, i, i, pp, C.POINTER(st)]),
        "render_sixel": (i, [vp, i, i, pp, C.POINTER(st)]),
        "gif_lzw": (C.c_long, [vp, st, i, vp, st]),
        "gif_fill": (None, [vp, i, i, i, i, i, i, i, i, i]),
        "gif_draw": (None, [vp, i, i, vp, i, i, i, i, i, vp, i]),
        "jpeg_huffman_table": (i, [vp, vp, i, vp]),
        "jpeg_scan": (i, [vp, vp, i, i, i, vp, vp, i, i, i, i, i, i, i]),
        "jpeg_output": (i, [vp, i, vp, i, i, i, i, i, i, vp, vp, vp, vp, vp, vp]),
        "png_raw_rows": (None, [vp, i, i, vp]),
        "orient_rgb": (i, [vp, i, i, i, vp]),
        "webp_vp8": (i, [vp, st, vp, i, i, i, vp]),
        "webp_vp8l": (i, [vp, st, i, i, i, i, i, i, i, i, vp]),
        "webp_over": (i, [vp, i, i, vp, i, i, i, i, i]),
        "webp_flatten": (i, [vp, st, i, i, i, vp]),
        "svg_fill": (i, [vp, i, i, vp, vp, i, i, i, vp, vp, vp, C.c_float]),
        "svg_layer": (i, [vp, vp, st, C.c_float]),
        "svg_finish": (i, [vp, st, i, i, i, vp]),
        "imgterm_free": (None, [vp]),
    }
    for name, (res, args) in sig.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = res, args
    to_linear = (C.c_double * 256)(*_TO_LINEAR)
    from_linear = (C.c_ubyte * _N_LIN)(*_FROM_LINEAR)
    lib.resize_init(to_linear, from_linear)


def _native():
    """The loaded C engine, or None. Loaded lazily (and once) on first use."""
    global _NATIVE, _NATIVE_WHY
    if _NATIVE is not False:
        return _NATIVE
    with _NATIVE_LOCK:
        if _NATIVE is not False:
            return _NATIVE
        lib = None
        if os.environ.get("IMGTERM_NATIVE", "").strip().lower() in ("0", "off", "no", "false"):
            _NATIVE_WHY = "disabled with IMGTERM_NATIVE=0"
        else:
            try:
                lib = _find_native()
                if lib is not None:
                    _bind(lib)
                    _NATIVE_WHY = "ok"
            except Exception as error:
                lib = None
                _NATIVE_WHY = "could not start the native engine: %s" % error
        _NATIVE = lib
        return lib


def native_available():
    """True when the C engine is in use (False = pure Python, slower, same output)."""
    return _native() is not None


def _flatten(rows):
    """List of rows of (r, g, b) -> flat bytes."""
    return bytes(chain.from_iterable(chain.from_iterable(rows)))


def _unflatten(flat, width, height):
    """Flat r,g,b bytes -> list of rows of (r, g, b) tuples."""
    stride = width * 3
    rows = []
    for y in range(height):
        line = flat[y * stride:(y + 1) * stride]
        rows.append(list(zip(line[0::3], line[1::3], line[2::3])))
    return rows


def _as_flat(img):
    """Anything a renderer may receive (flat buffer or list of rows) -> flat bytes."""
    if isinstance(img, bytes):
        return img
    if isinstance(img, (bytearray, memoryview)):
        return bytes(img)
    return _flatten(img)


def _out_buffer(n):
    """A writable buffer of n bytes and a ctypes view of it (to hand to C)."""
    import ctypes

    data = bytearray(n)
    return data, (ctypes.c_char * n).from_buffer(data)


def _take_string(lib, ptr, size):
    """Copy a malloc'ed C buffer into bytes and free it."""
    import ctypes

    try:
        return ctypes.string_at(ptr.value, size.value)
    finally:
        lib.imgterm_free(ptr)


# ---------------------------------------------------------------------------
# 2. PNG decoder (zlib + struct only): all color types, 1-16 bit, tRNS, Adam7
# ---------------------------------------------------------------------------
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def _samples(line, width, channels, depth):
    total = width * channels
    if depth == 8:
        return line[:total]
    if depth == 16:
        return line[0:total * 2:2]  # keep the high byte
    mask = (1 << depth) - 1
    per_byte = 8 // depth
    output = []
    for byte in line:
        for k in range(per_byte):
            output.append((byte >> (8 - depth * (k + 1))) & mask)
    return output[:total]


def _unfilter(raw, pos, width, height, bits_pixel):
    """Undo the PNG scanline filters of one (sub)image. Returns (rows, new_pos)."""
    bpp = max(1, bits_pixel // 8)
    stride = (width * bits_pixel + 7) // 8
    channels = range(min(bpp, stride))
    rows = []
    previous = bytearray(stride)
    for _ in range(height):
        filter_type = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride

        if filter_type == 1:  # Sub: running sum along each channel
            for c in channels:
                line[c::bpp] = bytes([v & 255 for v in accumulate(line[c::bpp])])
        elif filter_type == 2:  # Up
            line = bytearray([(x + y) & 255 for x, y in zip(line, previous)])
        elif filter_type == 3:  # Average
            for c in channels:
                left = 0
                out = []
                for x, b in zip(line[c::bpp], previous[c::bpp]):
                    left = (x + ((left + b) >> 1)) & 255
                    out.append(left)
                line[c::bpp] = bytes(out)
        elif filter_type == 4:  # Paeth
            for c in channels:
                a = cc = 0
                out = []
                for x, b in zip(line[c::bpp], previous[c::bpp]):
                    p = a + b - cc
                    pa = p - a
                    pb = p - b
                    pc = p - cc
                    if pa < 0:
                        pa = -pa
                    if pb < 0:
                        pb = -pb
                    if pc < 0:
                        pc = -pc
                    if pa <= pb and pa <= pc:
                        pr = a
                    elif pb <= pc:
                        pr = b
                    else:
                        pr = cc
                    a = (x + pr) & 255
                    out.append(a)
                    cc = b
                line[c::bpp] = bytes(out)

        rows.append(line)
        previous = line
    return rows, pos


def _row_to_rgb(line, width, channels, depth, color, palette, trns, bg):
    """One decoded scanline -> list of (r, g, b), transparency blended over bg."""
    s = _samples(line, width, channels, depth)
    scale = 255 // ((1 << depth) - 1) if depth < 8 else 1
    br, bgg, bb = bg

    # Fast paths (vectorised with slices/zip); exactly the same maths as the
    # generic loop below. For palette images 'palette' is already blended.
    if trns is None:
        if color == 6:  # RGBA
            r, g, b, a = s[0::4], s[1::4], s[2::4], s[3::4]
            if min(a) == 255:
                return list(zip(r, g, b))
            return [(r_, g_, b_) if a_ == 255 else
                    ((r_ * a_ + br * (255 - a_)) // 255,
                     (g_ * a_ + bgg * (255 - a_)) // 255,
                     (b_ * a_ + bb * (255 - a_)) // 255)
                    for r_, g_, b_, a_ in zip(r, g, b, a)]
        if color == 2:  # RGB
            return list(zip(s[0::3], s[1::3], s[2::3]))
        if color == 3:  # palette
            return [palette[i] for i in s]
        if color == 0:  # gray
            if scale == 1:
                return [(v, v, v) for v in s]
            return [(v * scale,) * 3 for v in s]
        if color == 4:  # gray + alpha
            g, a = s[0::2], s[1::2]
            return [(v, v, v) if a_ == 255 else
                    (((v * a_ + br * (255 - a_)) // 255),
                     ((v * a_ + bgg * (255 - a_)) // 255),
                     ((v * a_ + bb * (255 - a_)) // 255))
                    for v, a_ in zip(g, a)]

    px = []
    for i in range(width):
        a = 255
        if color == 0:  # gray
            v = s[i]
            if trns is not None and v == trns:
                a = 0
            r = g = b = v * scale
        elif color == 2:  # RGB
            j = i * 3
            r, g, b = s[j], s[j + 1], s[j + 2]
            if trns is not None and (r, g, b) == trns:
                a = 0
        elif color == 3:  # palette
            idx = s[i]
            r, g, b = palette[idx]
            if trns is not None and idx < len(trns):
                a = trns[idx]
        elif color == 4:  # gray + alpha
            j = i * 2
            r = g = b = s[j]
            a = s[j + 1]
        else:  # RGBA
            j = i * 4
            r, g, b, a = s[j], s[j + 1], s[j + 2], s[j + 3]
        if a != 255:
            r = (r * a + br * (255 - a)) // 255
            g = (g * a + bgg * (255 - a)) // 255
            b = (b * a + bb * (255 - a)) // 255
        px.append((r, g, b))
    return px


def _decode_png(data, background=(0, 0, 0), flat=False):
    """Returns (width, height, rows) with rows = list of lists of (r, g, b).
    With flat=True (and the C engine available) 'rows' is a flat bytes buffer instead."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("The file is not a valid PNG.")

    pos = 8
    idat = bytearray()
    palette = None
    trns_raw = None
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, depth, color, _, _, interlaced = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = [tuple(body[i:i + 3]) for i in range(0, len(body), 3)]
        elif kind == b"tRNS":
            trns_raw = bytes(body)
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    bits_pixel = channels * depth

    trns = None
    if trns_raw is not None:
        if color == 3:
            trns = list(trns_raw)
        elif color == 0:
            v = struct.unpack(">H", trns_raw[:2])[0]
            trns = v >> 8 if depth == 16 else v
        elif color == 2:
            vals = struct.unpack(">3H", trns_raw[:6])
            trns = tuple(v >> 8 for v in vals) if depth == 16 else vals

    if color == 3 and palette is not None:
        # blend transparency into the palette once instead of once per pixel
        br, bgg, bb = background
        blended = []
        for n, (r, g, b) in enumerate(palette):
            a = trns[n] if trns is not None and n < len(trns) else 255
            if a != 255:
                r = (r * a + br * (255 - a)) // 255
                g = (g * a + bgg * (255 - a)) // 255
                b = (b * a + bb * (255 - a)) // 255
            blended.append((r, g, b))
        palette, trns = blended, None

    raw = zlib.decompress(bytes(idat))

    lib = _native()
    if lib is not None:
        import ctypes

        pal = bytearray(768)
        if palette:
            pal[:3 * min(256, len(palette))] = bytes(chain.from_iterable(palette[:256]))
        key = [0, 0, 0]
        if trns is not None:
            key = list(trns) if isinstance(trns, tuple) else [trns, 0, 0]
        out, ptr = _out_buffer(width * height * 3)
        status = lib.png_to_rgb(raw, len(raw), width, height, depth, color, interlaced, bytes(pal),
                                1 if trns is not None else 0, (ctypes.c_int * 3)(*key),
                                (ctypes.c_int * 3)(*background), ptr)
        if status:
            raise ValueError("Corrupt PNG data (it ends too early).")
        out = bytes(out)
        return width, height, (out if flat else _unflatten(out, width, height))

    if not interlaced:
        lines, _ = _unfilter(raw, 0, width, height, bits_pixel)
        rows = [_row_to_rgb(l, width, channels, depth, color, palette, trns, background)
                for l in lines]
        return width, height, rows

    # Adam7: seven smaller images interleaved
    rows = [[(0, 0, 0)] * width for _ in range(height)]
    pos = 0
    for xs, ys, dx, dy in _ADAM7:
        pw = (width - xs + dx - 1) // dx
        ph = (height - ys + dy - 1) // dy
        if pw <= 0 or ph <= 0:
            continue
        lines, pos = _unfilter(raw, pos, pw, ph, bits_pixel)
        for j, line in enumerate(lines):
            px = _row_to_rgb(line, pw, channels, depth, color, palette, trns, background)
            row = rows[ys + j * dy]
            for i, p in enumerate(px):
                row[xs + i * dx] = p
    return width, height, rows


# ---------------------------------------------------------------------------
# 2b. JPEG decoder (stdlib only): baseline + progressive, Huffman, 8-bit,
#     grayscale or YCbCr/RGB, any chroma subsampling, restart intervals.
#     Not supported: arithmetic coding, lossless, 12-bit, CMYK/YCCK.
# ---------------------------------------------------------------------------
_ZIGZAG = (0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48,
           41, 34, 27, 20, 13, 6, 7, 14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15,
           23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63)

_JPEG_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")  # first real marker after scan data
_JPEG_RESTART = re.compile(rb"\xff[\xd0-\xd7]")
_JPEG_UNSUPPORTED = (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)

# 1-D 8-point inverse DCT constants: K[n] = cos(n*pi/16) / 2
_K1, _K2, _K3, _K4, _K5, _K6, _K7 = (0.5 * math.cos(i * math.pi / 16) for i in range(1, 8))

# Clamp table indexed with y + offset where the offset may be negative (Python
# wraps negative indexes): 0..255 -> same, 256..511 -> 255, -256..-1 -> 0.
_CLAMP = bytes(range(256)) + bytes([255]) * 256 + bytes(256)
_CR_R = [round(1.402 * (i - 128)) for i in range(256)]
_CB_B = [round(1.772 * (i - 128)) for i in range(256)]
_CB_G = [round(-0.344136 * (i - 128)) for i in range(256)]
_CR_G = [round(-0.714136 * (i - 128)) for i in range(256)]


def _idct_matrix(n):
    """n-point inverse DCT matrix used to decode at 1/2, 1/4 or 1/8 size."""
    return [[math.sqrt(n / 8) * (math.sqrt(1 / n) if u == 0 else math.sqrt(2 / n))
             * math.cos((2 * x + 1) * u * math.pi / (2 * n)) for u in range(n)]
            for x in range(n)]


_IDCT_SMALL = {2: _idct_matrix(2), 4: _idct_matrix(4)}


class _Component:
    __slots__ = ("id", "h", "v", "tq", "bw", "bh", "bwm", "bhm", "coef", "pred", "dc", "ac", "idx")


def _huffman_table(counts, symbols):
    """16-bit lookup table: table[next 16 bits] = (code length << 8) | symbol."""
    table = [0] * 65536
    code = k = 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            lo = code << (16 - length)
            hi = (code + 1) << (16 - length)
            if hi > 65536:
                raise ValueError("Corrupt Huffman table.")
            table[lo:hi] = [(length << 8) | symbols[k]] * (hi - lo)
            code += 1
            k += 1
        code <<= 1
    return table


def _jpeg_scan(chunks, mcus_x, mcus_y, scomps, ri, progressive, ss, se, ah, al):
    """Entropy-decode one scan into the coefficient arrays of its components."""
    zz = _ZIGZAG
    data = b""
    pos = buf = cnt = eobrun = 0
    # Bit reader: 'buf' holds 'cnt' valid bits in its low end. Every handler tops
    # it up to >= 32 bits before a Huffman code (<= 16 bits) plus its extra bits.

    def baseline(comp, off):
        nonlocal pos, buf, cnt
        coef, dc, ac = comp.coef, comp.dc, comp.ac
        p, b, c = pos, buf, cnt
        if c < 32:
            b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
            c += 32
            p += 4
        e = dc[(b >> (c - 16)) & 0xFFFF]
        c -= e >> 8
        s = e & 255
        if s:
            v = (b >> (c - s)) & ((1 << s) - 1)
            c -= s
            comp.pred += v if v >= (1 << (s - 1)) else v - (1 << s) + 1
        coef[off] = comp.pred
        k = 1
        while k < 64:
            if c < 32:
                b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
                c += 32
                p += 4
            e = ac[(b >> (c - 16)) & 0xFFFF]
            c -= e >> 8
            rs = e & 255
            s = rs & 15
            if s == 0:
                if rs != 0xF0:  # end of block
                    break
                k += 16  # run of 16 zeros
                continue
            k += rs >> 4
            if k > 63:
                break
            v = (b >> (c - s)) & ((1 << s) - 1)
            c -= s
            coef[off + zz[k]] = v if v >= (1 << (s - 1)) else v - (1 << s) + 1
            k += 1
        pos, buf, cnt = p, b, c

    def dc_first(comp, off):
        nonlocal pos, buf, cnt
        dc = comp.dc
        p, b, c = pos, buf, cnt
        if c < 32:
            b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
            c += 32
            p += 4
        e = dc[(b >> (c - 16)) & 0xFFFF]
        c -= e >> 8
        s = e & 255
        if s:
            v = (b >> (c - s)) & ((1 << s) - 1)
            c -= s
            comp.pred += v if v >= (1 << (s - 1)) else v - (1 << s) + 1
        comp.coef[off] = comp.pred * (1 << al)
        pos, buf, cnt = p, b, c

    def dc_refine(comp, off):
        nonlocal pos, buf, cnt
        p, b, c = pos, buf, cnt
        if c < 32:
            b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
            c += 32
            p += 4
        c -= 1
        if (b >> c) & 1:
            comp.coef[off] |= 1 << al
        pos, buf, cnt = p, b, c

    def ac_first(comp, off):
        nonlocal pos, buf, cnt, eobrun
        if eobrun > 0:  # this block is inside a run of empty blocks
            eobrun -= 1
            return
        coef, ac = comp.coef, comp.ac
        p, b, c = pos, buf, cnt
        k = ss
        while k <= se:
            if c < 32:
                b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
                c += 32
                p += 4
            e = ac[(b >> (c - 16)) & 0xFFFF]
            c -= e >> 8
            rs = e & 255
            s = rs & 15
            r = rs >> 4
            if s == 0:
                if r < 15:  # EOBn: this block and (2^r + extra - 1) more are empty
                    n = 1 << r
                    if r:
                        n += (b >> (c - r)) & ((1 << r) - 1)
                        c -= r
                    eobrun = n - 1
                    break
                k += 16
                continue
            k += r
            if k > se:
                break
            v = (b >> (c - s)) & ((1 << s) - 1)
            c -= s
            if v < (1 << (s - 1)):
                v -= (1 << s) - 1
            coef[off + zz[k]] = v * (1 << al)
            k += 1
        pos, buf, cnt = p, b, c

    def ac_refine(comp, off):
        nonlocal pos, buf, cnt, eobrun
        coef, ac = comp.coef, comp.ac
        p1 = 1 << al
        m1 = -p1
        p, b, c = pos, buf, cnt
        k = ss
        if eobrun == 0:
            while k <= se:
                if c < 32:
                    b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
                    c += 32
                    p += 4
                e = ac[(b >> (c - 16)) & 0xFFFF]
                c -= e >> 8
                rs = e & 255
                r = rs >> 4
                value = 0
                if rs & 15:  # a newly non-zero coefficient: sign bit follows
                    c -= 1
                    value = p1 if (b >> c) & 1 else m1
                elif r != 15:  # EOBn
                    eobrun = 1 << r
                    if r:
                        eobrun += (b >> (c - r)) & ((1 << r) - 1)
                        c -= r
                    break
                # skip 'r' zero coefficients, refining the non-zero ones on the way
                while k <= se:
                    if c < 32:
                        b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
                        c += 32
                        p += 4
                    z = off + zz[k]
                    v = coef[z]
                    if v:
                        c -= 1
                        if (b >> c) & 1 and not v & p1:
                            coef[z] = v + p1 if v >= 0 else v + m1
                    else:
                        r -= 1
                        if r < 0:
                            break
                    k += 1
                if value and k <= se:
                    coef[off + zz[k]] = value
                k += 1
        if eobrun > 0:  # rest of the band: only refine the already non-zero coefficients
            while k <= se:
                if c < 32:
                    b = ((b & ((1 << c) - 1)) << 32) | int.from_bytes(data[p:p + 4], "big")
                    c += 32
                    p += 4
                z = off + zz[k]
                v = coef[z]
                if v:
                    c -= 1
                    if (b >> c) & 1 and not v & p1:
                        coef[z] = v + p1 if v >= 0 else v + m1
                k += 1
            eobrun -= 1
        pos, buf, cnt = p, b, c

    if not progressive:
        handler = baseline
    elif ss == 0:
        handler = dc_first if ah == 0 else dc_refine
    else:
        handler = ac_first if ah == 0 else ac_refine

    single = len(scomps) == 1
    first = scomps[0]
    total = first.bw * first.bh if single else mcus_x * mcus_y
    interval = ri or total
    mcu = 0
    for chunk in chunks:  # one chunk per restart interval
        if mcu >= total:
            break
        data = chunk + bytes(8)
        pos = buf = cnt = eobrun = 0
        for sc in scomps:
            sc.pred = 0
        end = min(mcu + interval, total)
        if single:
            while mcu < end:
                row, col = divmod(mcu, first.bw)
                handler(first, (row * first.bwm + col) * 64)
                mcu += 1
        else:
            while mcu < end:
                mrow, mcol = divmod(mcu, mcus_x)
                for sc in scomps:
                    for j in range(sc.v):
                        base = (mrow * sc.v + j) * sc.bwm + mcol * sc.h
                        for i in range(sc.h):
                            handler(sc, (base + i) * 64)
                mcu += 1


def _idct8(x0, x1, x2, x3, x4, x5, x6, x7,
           K1=_K1, K2=_K2, K3=_K3, K4=_K4, K5=_K5, K6=_K6, K7=_K7):
    """1-D 8-point inverse DCT (even/odd decomposition)."""
    a = x0 * K4
    e0 = a + x2 * K2 + x4 * K4 + x6 * K6
    e1 = a + x2 * K6 - x4 * K4 - x6 * K2
    e2 = a - x2 * K6 - x4 * K4 + x6 * K2
    e3 = a - x2 * K2 + x4 * K4 - x6 * K6
    o0 = x1 * K1 + x3 * K3 + x5 * K5 + x7 * K7
    o1 = x1 * K3 - x3 * K7 - x5 * K1 - x7 * K5
    o2 = x1 * K5 - x3 * K1 + x5 * K7 + x7 * K3
    o3 = x1 * K7 - x3 * K5 + x5 * K3 - x7 * K1
    return (e0 + o0, e1 + o1, e2 + o2, e3 + o3, e3 - o3, e2 - o2, e1 - o1, e0 - o0)


def _byte(v):
    v = int(v + 128.5)  # level shift + round
    return 0 if v < 0 else 255 if v > 255 else v


def _jpeg_block(blk, qt, n):
    """Dequantize + inverse DCT of one block, keeping an n x n output (n = 8, 4, 2, 1)."""
    if n == 1 or not any(blk[1:]):  # 1/8 size needs only the DC; or the block is flat
        return [bytes([_byte(blk[0] * qt[0] / 8)]) * n] * n
    if n == 8:
        q = [c * f for c, f in zip(blk, qt)]
        tmp = []
        for o in range(0, 64, 8):
            r0, r1, r2, r3, r4, r5, r6, r7 = q[o:o + 8]
            if r1 or r2 or r3 or r4 or r5 or r6 or r7:
                tmp.append(_idct8(r0, r1, r2, r3, r4, r5, r6, r7))
            else:
                tmp.append((r0 * _K4,) * 8)
        cols = [_idct8(*col) for col in zip(*tmp)]
        return [bytes([0 if t < 0 else 255 if t > 255 else t
                       for t in [int(v + 128.5) for v in row]])
                for row in zip(*cols)]
    m = _IDCT_SMALL[n]
    f = [[blk[8 * v + u] * qt[8 * v + u] for u in range(n)] for v in range(n)]
    tmp = [[sum(m[x][u] * f[v][u] for u in range(n)) for x in range(n)] for v in range(n)]
    return [bytes([_byte(sum(m[y][v] * tmp[v][x] for v in range(n))) for x in range(n)])
            for y in range(n)]


def _jpeg_plane(comp, qt, n):
    """Decode every block of a component -> list of bytearray rows (bwm*n wide)."""
    coef = comp.coef
    rows = []
    for br in range(comp.bhm):
        lines = [bytearray() for _ in range(n)]
        base = br * comp.bwm * 64
        for off in range(base, base + comp.bwm * 64, 64):
            out = _jpeg_block(coef[off:off + 64].tolist(), qt, n)
            for y in range(n):
                lines[y] += out[y]
        rows += lines
    return rows


def _jpeg_upsample(plane, comp, hmax, vmax, out_w, out_h):
    """Stretch a (sub-sampled) component plane to the full image size."""
    h, v = comp.h, comp.v
    if h == hmax and v == vmax:
        return [r[:out_w] for r in plane[:out_h]]
    cache = {}
    out = []
    for y in range(out_h):
        sy = y * v // vmax
        row = cache.get(sy)
        if row is None:
            src = plane[sy]
            if hmax % h == 0:
                f = hmax // h
                wide = bytearray(len(src) * f)
                for i in range(f):
                    wide[i::f] = src
                row = wide[:out_w]
            else:
                row = bytes([src[x * h // hmax] for x in range(out_w)])
            cache[sy] = row
        out.append(row)
    return out


def _jpeg_structs():
    """ctypes mirror of the C structs used by the native JPEG code (built once)."""
    global _JPEG_C
    if _JPEG_C is None:
        import ctypes as C

        class JComp(C.Structure):
            _fields_ = [("h", C.c_int), ("v", C.c_int), ("bw", C.c_int), ("bh", C.c_int),
                        ("bwm", C.c_int), ("bhm", C.c_int), ("coef", C.c_void_p), ("pred", C.c_int),
                        ("dc", C.c_void_p), ("ac", C.c_void_p)]

        class JConst(C.Structure):
            _fields_ = [("K", C.c_double * 8), ("m2", C.c_double * 4), ("m4", C.c_double * 16)]

        const = JConst()
        const.K[:] = [0.0, _K1, _K2, _K3, _K4, _K5, _K6, _K7]
        const.m2[:] = [v for row in _IDCT_SMALL[2] for v in row]
        const.m4[:] = [v for row in _IDCT_SMALL[4] for v in row]
        tables = [(C.c_int * 256)(*t) for t in (_CR_R, _CB_B, _CB_G, _CR_G)]
        _JPEG_C = (JComp, const, tables)
    return _JPEG_C


_JPEG_C = None


def _decode_jpeg(data, box=None, flat=False):
    """
    Returns (width, height, rows) with rows = list of lists of (r, g, b)
    (a flat bytes buffer instead when flat=True and the C engine is available).

    box: optional (pixels wide, pixels high) the picture will be drawn in. A big
    photo is then decoded at 1/2, 1/4 or 1/8 size (using only the low frequencies
    of every block), which is much faster and never goes below the needed size.
    """
    if data[:2] != b"\xff\xd8":
        raise ValueError("The file is not a valid JPEG.")

    lib = _native()
    if lib is not None:
        import ctypes
    qts, dc_tabs, ac_tabs = {}, {}, {}
    cstructs = None
    comps = None
    progressive = False
    ri = 0
    adobe = None
    width = height = mcus_x = mcus_y = hmax = vmax = 0
    pos = 2
    size = len(data)
    while pos + 2 <= size:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        pos += 2
        if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD8:  # no payload
            continue
        if marker == 0xD9:  # end of image
            break
        length = (data[pos] << 8) | data[pos + 1]
        body = data[pos + 2:pos + length]
        pos += length

        if marker == 0xDB:  # quantization tables
            i = 0
            while i < len(body):
                precision, tq = body[i] >> 4, body[i] & 15
                i += 1
                table = [0] * 64
                for k in range(64):
                    if precision:
                        table[_ZIGZAG[k]] = (body[i] << 8) | body[i + 1]
                        i += 2
                    else:
                        table[_ZIGZAG[k]] = body[i]
                        i += 1
                qts[tq] = table
        elif marker == 0xC4:  # Huffman tables
            i = 0
            while i < len(body):
                tc, th = body[i] >> 4, body[i] & 15
                counts = body[i + 1:i + 17]
                total = sum(counts)
                if lib is not None:
                    table = (ctypes.c_uint16 * 65536)()
                    if lib.jpeg_huffman_table(bytes(counts), bytes(body[i + 17:i + 17 + total]), total, table):
                        raise ValueError("Corrupt Huffman table.")
                else:
                    table = _huffman_table(counts, body[i + 17:i + 17 + total])
                (ac_tabs if tc else dc_tabs)[th] = table
                i += 17 + total
        elif marker in (0xC0, 0xC1, 0xC2):  # start of frame
            if body[0] != 8:
                raise ValueError("Only 8-bit JPEG is supported (this one is %d-bit)." % body[0])
            height = (body[1] << 8) | body[2]
            width = (body[3] << 8) | body[4]
            count = body[5]
            if width == 0 or height == 0:
                raise ValueError("Invalid JPEG size.")
            if count not in (1, 3):
                raise ValueError("Only grayscale and color (3 channel) JPEG is supported "
                                 "(this one has %d channels, e.g. CMYK)." % count)
            progressive = marker == 0xC2
            comps = []
            for i in range(count):
                comp = _Component()
                comp.id = body[6 + 3 * i]
                comp.h, comp.v = body[7 + 3 * i] >> 4, body[7 + 3 * i] & 15
                comp.tq = body[8 + 3 * i]
                comp.pred = 0
                comp.idx = i
                comp.dc = comp.ac = None
                if not (1 <= comp.h <= 4 and 1 <= comp.v <= 4):
                    raise ValueError("Invalid JPEG sampling factors.")
                comps.append(comp)
            hmax = max(c.h for c in comps)
            vmax = max(c.v for c in comps)
            mcus_x = -(-width // (8 * hmax))
            mcus_y = -(-height // (8 * vmax))
            for comp in comps:
                comp.bw = -(-(-(-width * comp.h // hmax)) // 8)
                comp.bh = -(-(-(-height * comp.v // vmax)) // 8)
                comp.bwm = mcus_x * comp.h
                comp.bhm = mcus_y * comp.v
                comp.coef = array("h", [0]) * (comp.bwm * comp.bhm * 64)
            if lib is not None:
                JComp = _jpeg_structs()[0]
                cstructs = (JComp * count)()
                for comp in comps:
                    cs = cstructs[comp.idx]
                    cs.h, cs.v, cs.bw, cs.bh, cs.bwm, cs.bhm = comp.h, comp.v, comp.bw, comp.bh, comp.bwm, comp.bhm
                    cs.coef = comp.coef.buffer_info()[0]
        elif marker in _JPEG_UNSUPPORTED:
            raise ValueError("This kind of JPEG is not supported (arithmetic coding, "
                             "lossless or hierarchical).")
        elif marker == 0xDD:  # restart interval
            ri = (body[0] << 8) | body[1]
        elif marker == 0xEE and body[:5] == b"Adobe" and len(body) > 11:
            adobe = body[11]  # color transform: 0 = RGB, 1 = YCbCr
        elif marker == 0xDA:  # start of scan
            if comps is None:
                raise ValueError("Corrupt JPEG (scan before frame header).")
            ns = body[0]
            scomps = []
            for i in range(ns):
                cid, tables = body[1 + 2 * i], body[2 + 2 * i]
                comp = next(c for c in comps if c.id == cid)
                comp.dc = dc_tabs.get(tables >> 4)
                comp.ac = ac_tabs.get(tables & 15)
                scomps.append(comp)
            ss, se, successive = body[1 + 2 * ns], body[2 + 2 * ns], body[3 + 2 * ns]
            found = _JPEG_SCAN_END.search(data, pos)
            end = found.start() if found else size
            chunks = [c.replace(b"\xff\x00", b"\xff")
                      for c in _JPEG_RESTART.split(data[pos:end])]
            if lib is not None:
                for comp in scomps:
                    cs = cstructs[comp.idx]
                    cs.dc = ctypes.addressof(comp.dc) if comp.dc is not None else None
                    cs.ac = ctypes.addressof(comp.ac) if comp.ac is not None else None
                status = lib.jpeg_scan(b"".join(chunks), (ctypes.c_int * len(chunks))(*map(len, chunks)),
                                       len(chunks), mcus_x, mcus_y, cstructs,
                                       (ctypes.c_int * len(scomps))(*[c.idx for c in scomps]),
                                       len(scomps), ri, int(progressive), ss, se,
                                       successive >> 4, successive & 15)
                if status:
                    raise ValueError("Corrupt JPEG data.")
            else:
                _jpeg_scan(chunks, mcus_x, mcus_y, scomps, ri, progressive,
                           ss, se, successive >> 4, successive & 15)
            pos = end

    if comps is None:
        raise ValueError("No image found in the JPEG file.")

    n = 8  # output size of every 8x8 block
    if box:
        scale = min(box[0] / width, box[1] / height)
        for d in (8, 4, 2):
            if d * scale <= 1:
                n = 8 // d
                break
    out_w = -(-width * n // 8)
    out_h = -(-height * n // 8)

    if lib is not None:
        _, const, color_tables = _jpeg_structs()
        qt_all = (ctypes.c_int * (64 * len(comps)))()
        for k, comp in enumerate(comps):
            qt_all[64 * k:64 * k + 64] = qts[comp.tq]
        if len(comps) == 1:
            mode = 0
        elif adobe == 0 or tuple(c.id for c in comps) == (82, 71, 66):  # stored as plain RGB
            mode = 1
        else:
            mode = 2
        out, ptr = _out_buffer(out_w * out_h * 3)
        if lib.jpeg_output(cstructs, len(comps), qt_all, n, out_w, out_h, hmax, vmax, mode,
                           ctypes.byref(const), *color_tables, ptr):
            raise ValueError("Corrupt JPEG data.")
        out = bytes(out)
        return out_w, out_h, (out if flat else _unflatten(out, out_w, out_h))

    ups = [_jpeg_upsample(_jpeg_plane(comp, qts[comp.tq], n), comp, hmax, vmax, out_w, out_h)
           for comp in comps]
    if len(comps) == 1:
        rows = [list(zip(r, r, r)) for r in ups[0]]
    elif adobe == 0 or tuple(c.id for c in comps) == (82, 71, 66):  # stored as plain RGB
        rows = [list(zip(r, g, b)) for r, g, b in zip(*ups)]
    else:  # YCbCr -> RGB
        cl, crr, cbb, cbg, crg = _CLAMP, _CR_R, _CB_B, _CB_G, _CR_G
        rows = [[(cl[y + crr[cr]], cl[y + cbg[cb] + crg[cr]], cl[y + cbb[cb]])
                 for y, cb, cr in zip(yr, cbr, crr_)]
                for yr, cbr, crr_ in zip(*ups)]
    return out_w, out_h, rows


# ---------------------------------------------------------------------------
# 2c. GIF decoder (stdlib only): GIF87a/GIF89a, LZW, interlacing, transparency,
#     disposal methods and animation. Every frame is composed on the full-size
#     canvas, so the caller just gets complete pictures.
# ---------------------------------------------------------------------------
_GIF_MAGIC = (b"GIF87a", b"GIF89a")
_GIF_INTERLACE = ((0, 8), (4, 8), (2, 4), (1, 2))  # (first row, step) of the 4 passes


def _gif_palette(raw):
    """Color table bytes -> list of 256 (r, g, b) tuples (padded with black)."""
    table = [tuple(raw[i:i + 3]) for i in range(0, len(raw) - 2, 3)]
    return table + [(0, 0, 0)] * (256 - len(table))


def _gif_subblocks(data, pos):
    """Join the data sub-blocks that start at 'pos'. Returns (bytes, position after)."""
    chunks = []
    size = len(data)
    while pos < size:
        n = data[pos]
        pos += 1
        if n == 0:
            break
        chunks.append(data[pos:pos + n])
        pos += n
    return b"".join(chunks), pos


def _gif_lzw(data, min_code, limit):
    """GIF flavour of LZW (LSB first, codes of 2-12 bits) -> bytearray of palette indexes."""
    clear = 1 << min_code
    eoi = clear + 1
    first_size = min_code + 1
    base = [bytes((i,)) for i in range(clear)]
    table = base + [b"", b""]
    size = first_size
    mask = (1 << size) - 1
    nxt = eoi + 1  # next free code == len(table)
    out = bytearray()
    prev = None
    buf = bits = 0
    for byte in data:
        buf |= byte << bits
        bits += 8
        while bits >= size:
            code = buf & mask
            buf >>= size
            bits -= size
            if code == clear:
                del table[eoi + 1:]
                size = first_size
                mask = (1 << size) - 1
                nxt = eoi + 1
                prev = None
                continue
            if code == eoi:
                return out
            if prev is None:  # first code after a clear: must be a literal
                if code >= clear:
                    raise ValueError("Corrupt GIF data.")
                entry = table[code]
            elif code < nxt:
                entry = table[code]
            elif code == nxt:  # the code being defined right now (KwKwK case)
                entry = prev + prev[:1]
            else:
                raise ValueError("Corrupt GIF data.")
            out += entry
            if prev is not None and nxt < 4096:
                table.append(prev + entry[:1])
                nxt += 1
                if nxt == (1 << size) and size < 12:
                    size += 1
                    mask = (1 << size) - 1
            prev = entry
        if len(out) >= limit:
            break
    return out


def _gif_fill(canvas, rect, color):
    """Paint a rectangle of the canvas with one color (rows are replaced, never edited)."""
    x0, y0, x1, y1 = rect
    for y in range(y0, y1):
        row = canvas[y][:]
        row[x0:x1] = [color] * (x1 - x0)
        canvas[y] = row


def _decode_gif(data, background=(0, 0, 0), flat=False):
    """
    Returns (width, height, info, frames).

    frames is a generator of (rows, delay_in_seconds). Each rows is the COMPLETE
    picture (previous frames, transparency and disposal methods already applied)
    as a list of lists of (r, g, b); treat it as read-only, rows are shared
    between frames. Decoding is lazy: a frame is only decoded when it is asked for.
    With flat=True (and the C engine available) 'rows' is a flat bytes buffer instead.

    info["loops"]: None = the file has no loop extension (play once),
                   0 = loop forever, n = repeat n more times.
    """
    if data[:6] not in _GIF_MAGIC:
        raise ValueError("The file is not a valid GIF.")
    if len(data) < 13:
        raise ValueError("Corrupt GIF header.")
    width, height, flags = struct.unpack("<HHB", data[6:11])
    if width == 0 or height == 0:
        raise ValueError("Invalid GIF size.")
    pos = 13
    global_table = None
    if flags & 0x80:
        n = 3 * (2 << (flags & 7))
        global_table = _gif_palette(data[pos:pos + n])
        pos += n
    info = {"loops": None}
    bg = tuple(background)
    lib = _native()
    if lib is not None:
        import ctypes

    def frames(pos):
        if lib is not None:
            canvas = bytearray(bytes(bg) * (width * height))
            canvas_c = (ctypes.c_char * len(canvas)).from_buffer(canvas)
        else:
            canvas = [[bg] * width for _ in range(height)]
        size = len(data)
        disposal = delay = 0  # of the NEXT image, set by the graphic control extension
        trans = None
        prev_disposal = 0
        prev_rect = saved = None
        produced = 0
        try:
            while pos < size:
                block = data[pos]
                pos += 1
                if block == 0x3B:  # trailer
                    break
                if block == 0x21:  # extension
                    label = data[pos]
                    body, pos = _gif_subblocks(data, pos + 1)
                    if label == 0xF9 and len(body) >= 4:  # graphic control
                        disposal = (body[0] >> 2) & 7
                        delay = body[1] | (body[2] << 8)
                        trans = body[3] if body[0] & 1 else None
                    elif label == 0xFF and body[:11] in (b"NETSCAPE2.0", b"ANIMEXTS1.0") \
                            and body[11:12] == b"\x01" and len(body) >= 14:
                        info["loops"] = body[12] | (body[13] << 8)
                    continue
                if block != 0x2C:  # not an image descriptor: skip garbage
                    continue

                left, top, fw, fh, fl = struct.unpack("<HHHHB", data[pos:pos + 9])
                pos += 9
                palette = global_table
                if fl & 0x80:
                    n = 3 * (2 << (fl & 7))
                    palette = _gif_palette(data[pos:pos + n])
                    pos += n
                if palette is None:  # no color table at all: fall back to grays
                    palette = [(i, i, i) for i in range(256)]
                min_code = data[pos]
                pos += 1
                if not 1 <= min_code <= 11:
                    raise ValueError("Corrupt GIF data.")
                body, pos = _gif_subblocks(data, pos)
                need = fw * fh
                if lib is not None:
                    idx = bytearray(need)
                    made = lib.gif_lzw(body, len(body), min_code, (ctypes.c_char * need).from_buffer(idx)
                                       if need else None, need)
                    if made < 0:
                        raise ValueError("Corrupt GIF data.")
                    idx = bytes(idx)
                    pal_bytes = bytes(chain.from_iterable(palette[:256]))
                    pal_bytes += bytes(768 - len(pal_bytes))

                    # 1) undo what the previous frame asked for
                    if prev_disposal == 2 and prev_rect:
                        lib.gif_fill(canvas_c, width, height, *prev_rect, *bg)
                    elif prev_disposal == 3 and saved is not None:
                        canvas[:] = saved
                    saved = bytes(canvas) if disposal == 3 else None

                    # 2) draw this frame
                    lib.gif_draw(canvas_c, width, height, idx, left, top, fw, fh, 1 if fl & 0x40 else 0,
                                 pal_bytes, -1 if trans is None else trans)
                    x0, x1 = left, min(left + fw, width)
                    y1 = min(top + fh, height)
                    seconds = delay / 100
                    if seconds < 0.02:
                        seconds = 0.1
                    prev_disposal, prev_rect = disposal, (x0, top, x1, y1)
                    disposal = delay = 0
                    trans = None
                    produced += 1
                    picture = bytes(canvas)
                    yield (picture if flat else _unflatten(picture, width, height)), seconds
                    continue
                idx = _gif_lzw(body, min_code, need)
                if len(idx) < need:
                    idx += bytes(need - len(idx))

                # 1) undo what the previous frame asked for
                if prev_disposal == 2 and prev_rect:
                    _gif_fill(canvas, prev_rect, bg)
                elif prev_disposal == 3 and saved is not None:
                    canvas = saved
                saved = list(canvas) if disposal == 3 else None

                # 2) draw this frame (rows are copied before being changed)
                if fl & 0x40:
                    order = [y for start, step in _GIF_INTERLACE for y in range(start, fh, step)]
                else:
                    order = range(fh)
                x0, x1 = left, min(left + fw, width)
                y1 = min(top + fh, height)
                if x1 > x0:
                    span = x1 - x0
                    for k, y in enumerate(order):
                        cy = top + y
                        if cy >= height:
                            continue
                        line = idx[k * fw:k * fw + span]
                        old = canvas[cy]
                        new = old[:]
                        if trans is None:
                            new[x0:x1] = [palette[i] for i in line]
                        else:
                            new[x0:x1] = [o if i == trans else palette[i]
                                          for i, o in zip(line, old[x0:x1])]
                        canvas[cy] = new

                seconds = delay / 100
                if seconds < 0.02:  # browsers treat 0 and 1 centiseconds as 10
                    seconds = 0.1
                prev_disposal, prev_rect = disposal, (x0, top, x1, y1)
                disposal = delay = 0
                trans = None
                produced += 1
                yield list(canvas), seconds
        except Exception as error:
            if produced == 0:
                if isinstance(error, ValueError):
                    raise
                raise ValueError("Corrupt or unsupported GIF.") from error
            return  # truncated file: keep the frames that were fine
        if produced == 0:
            raise ValueError("No image found in the GIF file.")

    return width, height, info, frames(pos)


# ---------------------------------------------------------------------------
# 2d. WebP decoder (stdlib only): lossless (VP8L) with every transform
#     (predictor, cross-color, subtract-green, color indexing), prefix codes,
#     color cache and LZ77 backward references, plain or inside a VP8X container.
#     Not supported yet: animated WebP.
# ---------------------------------------------------------------------------
_VP8L_ORDER = (17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15)
_VP8L_DISTANCES = (
    (0, 1), (1, 0), (1, 1), (-1, 1), (0, 2), (2, 0), (1, 2), (-1, 2), (2, 1), (-2, 1), (2, 2), (-2, 2),
    (0, 3), (3, 0), (1, 3), (-1, 3), (3, 1), (-3, 1), (2, 3), (-2, 3), (3, 2), (-3, 2), (0, 4), (4, 0),
    (1, 4), (-1, 4), (4, 1), (-4, 1), (3, 3), (-3, 3), (2, 4), (-2, 4), (4, 2), (-4, 2), (0, 5), (3, 4),
    (-3, 4), (4, 3), (-4, 3), (5, 0), (1, 5), (-1, 5), (5, 1), (-5, 1), (2, 5), (-2, 5), (5, 2), (-5, 2),
    (4, 4), (-4, 4), (3, 5), (-3, 5), (5, 3), (-5, 3), (0, 6), (6, 0), (1, 6), (-1, 6), (6, 1), (-6, 1),
    (2, 6), (-2, 6), (6, 2), (-6, 2), (4, 5), (-4, 5), (5, 4), (-5, 4), (3, 6), (-3, 6), (6, 3), (-6, 3),
    (0, 7), (7, 0), (1, 7), (-1, 7), (5, 5), (-5, 5), (7, 1), (-7, 1), (4, 6), (-4, 6), (6, 4), (-6, 4),
    (2, 7), (-2, 7), (7, 2), (-7, 2), (3, 7), (-3, 7), (7, 3), (-7, 3), (5, 6), (-5, 6), (6, 5), (-6, 5),
    (8, 0), (4, 7), (-4, 7), (7, 4), (-7, 4), (8, 1), (8, 2), (6, 6), (-6, 6), (8, 3), (5, 7), (-5, 7),
    (7, 5), (-7, 5), (8, 4), (6, 7), (-6, 7), (7, 6), (-7, 6), (8, 5), (7, 7), (-7, 7), (8, 6), (8, 7))
_WEBP_TRUNCATED = "Corrupt WebP data (it ends too early)."


class _BitsLE:
    """Bits read from the least significant end of each byte (the VP8L order)."""
    __slots__ = ("data", "pos", "bits", "nbits", "size")

    def __init__(self, data):
        self.size = len(data)
        self.data = bytes(data) + b"\0" * 8
        self.pos = self.bits = self.nbits = 0

    def read(self, n):
        if self.nbits < n:
            self.bits |= struct.unpack_from("<I", self.data, self.pos)[0] << self.nbits
            self.pos += 4
            self.nbits += 32
        value = self.bits & ((1 << n) - 1)
        self.bits >>= n
        self.nbits -= n
        return value

    def symbol(self, table):
        tab, mask = table
        if self.nbits < 16:
            self.bits |= struct.unpack_from("<I", self.data, self.pos)[0] << self.nbits
            self.pos += 4
            self.nbits += 32
        e = tab[self.bits & mask]
        self.bits >>= e & 15
        self.nbits -= e & 15
        return e >> 4

    def check(self):
        if self.pos * 8 - self.nbits > self.size * 8:
            raise ValueError(_WEBP_TRUNCATED)


def _vp8l_table(lengths):
    """Canonical prefix code -> (lookup table, mask). Entry = (symbol << 4) | code length, indexed by
    the next bits of the stream (the codes are packed bit-reversed). A code with one symbol takes 0 bits."""
    used = [(l, s) for s, l in enumerate(lengths) if l]
    if not used:
        raise ValueError("Corrupt WebP data (empty prefix code).")
    if len(used) == 1:
        return [used[0][1] << 4], 0
    if sum(1 << (15 - l) for l, _ in used) != 1 << 15:
        raise ValueError("Corrupt WebP data (invalid prefix code).")
    used.sort()
    top = used[-1][0]
    table = [0] * (1 << top)
    code = 0
    prev = used[0][0]
    for l, s in used:
        code <<= l - prev
        prev = l
        rev = int(format(code, "0%db" % l)[::-1], 2)
        table[rev::1 << l] = [(s << 4) | l] * (1 << (top - l))
        code += 1
    return table, (1 << top) - 1


def _vp8l_read_code(rd, alphabet):
    lengths = [0] * alphabet
    if rd.read(1):  # simple code: one or two symbols
        count = rd.read(1) + 1
        first = rd.read(8 if rd.read(1) else 1)
        if first >= alphabet:
            raise ValueError("Corrupt WebP data (symbol out of range).")
        lengths[first] = 1
        if count == 2:
            second = rd.read(8)
            if second >= alphabet:
                raise ValueError("Corrupt WebP data (symbol out of range).")
            lengths[second] = 1
    else:
        order = [0] * 19
        for k in range(rd.read(4) + 4):
            order[_VP8L_ORDER[k]] = rd.read(3)
        lengths_code = _vp8l_table(order)
        if rd.read(1):
            max_symbol = 2 + rd.read(2 + 2 * rd.read(3))
            if max_symbol > alphabet:
                raise ValueError("Corrupt WebP data (invalid prefix code).")
        else:
            max_symbol = alphabet
        sym, prev = 0, 8
        while sym < alphabet and max_symbol > 0:
            max_symbol -= 1
            code = rd.symbol(lengths_code)
            if code < 16:
                lengths[sym] = code
                sym += 1
                if code:
                    prev = code
            else:
                if code == 16:
                    repeat, value = 3 + rd.read(2), prev
                elif code == 17:
                    repeat, value = 3 + rd.read(3), 0
                else:
                    repeat, value = 11 + rd.read(7), 0
                if sym + repeat > alphabet:
                    raise ValueError("Corrupt WebP data (invalid prefix code).")
                lengths[sym:sym + repeat] = [value] * repeat
                sym += repeat
    rd.check()
    return _vp8l_table(lengths)


def _vp8l_image(rd, width, height, main=False):
    """One entropy-coded ARGB image (array of 32-bit pixels, row after row)."""
    cache_bits = 0
    if rd.read(1):
        cache_bits = rd.read(4)
        if not 1 <= cache_bits <= 11:
            raise ValueError("Corrupt WebP data (invalid color cache).")
    meta, meta_bits, meta_w, groups_n = None, 0, 0, 1
    if main and rd.read(1):
        meta_bits = rd.read(3) + 2
        meta_w = (width + (1 << meta_bits) - 1) >> meta_bits
        meta_h = (height + (1 << meta_bits) - 1) >> meta_bits
        meta = [(p >> 8) & 0xFFFF for p in _vp8l_image(rd, meta_w, meta_h)]
        groups_n = max(meta) + 1
    cache_size = (1 << cache_bits) if cache_bits else 0
    groups = []
    for _ in range(groups_n):
        g, r, b, a, d = (_vp8l_read_code(rd, n) for n in (280 + cache_size, 256, 256, 256, 40))
        groups.append((g[0], g[1], r[0], r[1], b[0], b[1], a[0], a[1], d[0], d[1]))

    total = width * height
    out = array("I", bytes(4 * total))
    cache = [0] * cache_size if cache_bits else None
    shift = 32 - cache_bits
    data, pos, bits, nbits = rd.data, rd.pos, rd.bits, rd.nbits
    unpack = struct.unpack_from
    meta_mask = (1 << meta_bits) - 1
    grp = groups[0]
    i = x = 0
    need_group = meta is not None
    try:
        while i < total:
            if need_group:
                grp = groups[meta[(i // width >> meta_bits) * meta_w + (x >> meta_bits)]]
                need_group = False
            tg, mg, tr, mr, tb, mb, ta, ma, td, md = grp
            if nbits < 32:
                bits |= unpack("<I", data, pos)[0] << nbits
                pos += 4
                nbits += 32
            e = tg[bits & mg]
            bits >>= e & 15
            nbits -= e & 15
            s = e >> 4
            if s < 256:
                if nbits < 32:
                    bits |= unpack("<I", data, pos)[0] << nbits
                    pos += 4
                    nbits += 32
                e = tr[bits & mr]
                bits >>= e & 15
                nbits -= e & 15
                red = e >> 4
                if nbits < 32:
                    bits |= unpack("<I", data, pos)[0] << nbits
                    pos += 4
                    nbits += 32
                e = tb[bits & mb]
                bits >>= e & 15
                nbits -= e & 15
                blue = e >> 4
                if nbits < 32:
                    bits |= unpack("<I", data, pos)[0] << nbits
                    pos += 4
                    nbits += 32
                e = ta[bits & ma]
                bits >>= e & 15
                nbits -= e & 15
                argb = ((e >> 4) << 24) | (red << 16) | (s << 8) | blue
                out[i] = argb
                i += 1
                x += 1
                if cache is not None:
                    cache[(argb * 0x1E35A7BD & 0xFFFFFFFF) >> shift] = argb
                if x == width:
                    x = 0
                    need_group = meta is not None
                elif meta is not None and not x & meta_mask:
                    need_group = True
            elif s < 280:
                s -= 256  # length prefix
                if s < 4:
                    length = s + 1
                else:
                    extra = (s - 2) >> 1
                    if nbits < 32:
                        bits |= unpack("<I", data, pos)[0] << nbits
                        pos += 4
                        nbits += 32
                    length = ((2 + (s & 1)) << extra) + (bits & ((1 << extra) - 1)) + 1
                    bits >>= extra
                    nbits -= extra
                if nbits < 32:
                    bits |= unpack("<I", data, pos)[0] << nbits
                    pos += 4
                    nbits += 32
                e = td[bits & md]
                bits >>= e & 15
                nbits -= e & 15
                s = e >> 4  # distance prefix
                if s < 4:
                    code = s + 1
                else:
                    extra = (s - 2) >> 1
                    if nbits < 32:
                        bits |= unpack("<I", data, pos)[0] << nbits
                        pos += 4
                        nbits += 32
                    code = ((2 + (s & 1)) << extra) + (bits & ((1 << extra) - 1)) + 1
                    bits >>= extra
                    nbits -= extra
                if code > 120:
                    dist = code - 120
                else:
                    dx, dy = _VP8L_DISTANCES[code - 1]
                    dist = max(1, dx + dy * width)
                if dist > i or i + length > total:
                    raise ValueError("Corrupt WebP data (bad backward reference).")
                if dist >= length:
                    out[i:i + length] = out[i - dist:i - dist + length]
                else:
                    for k in range(i, i + length):
                        out[k] = out[k - dist]
                if cache is not None:
                    for k in range(i, i + length):
                        argb = out[k]
                        cache[(argb * 0x1E35A7BD & 0xFFFFFFFF) >> shift] = argb
                i += length
                x = i % width
                need_group = meta is not None
            else:
                if cache is None:
                    raise ValueError("Corrupt WebP data (color cache used without being declared).")
                argb = cache[s - 280]
                out[i] = argb
                i += 1
                x += 1
                cache[(argb * 0x1E35A7BD & 0xFFFFFFFF) >> shift] = argb
                if x == width:
                    x = 0
                    need_group = meta is not None
                elif meta is not None and not x & meta_mask:
                    need_group = True
    except (struct.error, IndexError) as error:
        raise ValueError(_WEBP_TRUNCATED) from error
    rd.pos, rd.bits, rd.nbits = pos, bits, nbits
    rd.check()
    return out


def _vp8l_add(a, b):
    """Add two ARGB pixels channel by channel (modulo 256)."""
    return ((((a & 0xFF00FF00) + (b & 0xFF00FF00)) & 0xFF00FF00)
            | (((a & 0x00FF00FF) + (b & 0x00FF00FF)) & 0x00FF00FF))


def _vp8l_avg(a, b):
    return (((a ^ b) & 0xFEFEFEFE) >> 1) + (a & b)


def _vp8l_select(left, top, top_right, top_left):
    pl = pt = 0
    for s in (0, 8, 16, 24):
        t, l, c = (top >> s) & 255, (left >> s) & 255, (top_left >> s) & 255
        pl += abs(t - c)
        pt += abs(l - c)
    return left if pl < pt else top


def _vp8l_clamp(v):
    return 0 if v < 0 else 255 if v > 255 else v


def _vp8l_full(left, top, top_right, top_left):
    out = 0
    for s in (0, 8, 16, 24):
        out |= _vp8l_clamp(((left >> s) & 255) + ((top >> s) & 255) - ((top_left >> s) & 255)) << s
    return out


def _vp8l_half(left, top, top_right, top_left):
    avg = _vp8l_avg(left, top)
    out = 0
    for s in (0, 8, 16, 24):
        a, b = (avg >> s) & 255, (top_left >> s) & 255
        d = a - b
        out |= _vp8l_clamp(a + (d // 2 if d >= 0 else -((-d) // 2))) << s
    return out


_VP8L_PREDICTORS = {
    5: lambda l, t, tr, tl: _vp8l_avg(_vp8l_avg(l, tr), t),
    6: lambda l, t, tr, tl: _vp8l_avg(l, tl),
    7: lambda l, t, tr, tl: _vp8l_avg(l, t),
    8: lambda l, t, tr, tl: _vp8l_avg(tl, t),
    9: lambda l, t, tr, tl: _vp8l_avg(t, tr),
    10: lambda l, t, tr, tl: _vp8l_avg(_vp8l_avg(l, tl), _vp8l_avg(t, tr)),
    11: _vp8l_select,
    12: _vp8l_full,
    13: _vp8l_half,
}


def _vp8l_predictor(pix, w, h, bits, sub):
    """Inverse predictor transform, in place."""
    bw = (w + (1 << bits) - 1) >> bits
    add = _vp8l_add
    pix[0] = (pix[0] + 0xFF000000) & 0xFFFFFFFF
    for x in range(1, w):
        pix[x] = add(pix[x], pix[x - 1])
    for y in range(1, h):
        base = y * w
        pix[base] = add(pix[base], pix[base - w])
        row_blocks = (y >> bits) * bw
        x = 1
        while x < w:
            mode = (sub[row_blocks + (x >> bits)] >> 8) & 15
            end = min(w, ((x >> bits) + 1) << bits)
            i, stop = base + x, base + end
            if mode == 1:
                for i in range(i, stop):
                    pix[i] = add(pix[i], pix[i - 1])
            elif mode == 2:
                for i in range(i, stop):
                    pix[i] = add(pix[i], pix[i - w])
            elif mode == 3:
                for i in range(i, stop):
                    pix[i] = add(pix[i], pix[i - w + 1])
            elif mode == 4:
                for i in range(i, stop):
                    pix[i] = add(pix[i], pix[i - w - 1])
            elif mode in _VP8L_PREDICTORS:
                f = _VP8L_PREDICTORS[mode]
                for i in range(i, stop):
                    pix[i] = add(pix[i], f(pix[i - 1], pix[i - w], pix[i - w + 1], pix[i - w - 1]))
            else:  # 0, 14, 15: opaque black
                for i in range(i, stop):
                    pix[i] = (pix[i] + 0xFF000000) & 0xFFFFFFFF
            x = end


def _vp8l_cross_color(pix, w, h, bits, sub):
    bw = (w + (1 << bits) - 1) >> bits
    s8 = lambda v: v - 256 if v >= 128 else v
    for y in range(h):
        base = y * w
        for bx in range(bw):
            t = sub[(y >> bits) * bw + bx]
            g2r, g2b, r2b = s8(t & 255), s8((t >> 8) & 255), s8((t >> 16) & 255)
            for i in range(base + (bx << bits), base + min(w, (bx + 1) << bits)):
                p = pix[i]
                g = s8((p >> 8) & 255)
                red = (((p >> 16) & 255) + ((g2r * g) >> 5)) & 255
                blue = ((p & 255) + ((g2b * g) >> 5)) & 255
                blue = (blue + ((r2b * s8(red)) >> 5)) & 255
                pix[i] = (p & 0xFF00FF00) | (red << 16) | blue


def _vp8l_subtract_green(pix):
    for i, p in enumerate(pix):
        g = (p >> 8) & 255
        pix[i] = (p & 0xFF00FF00) | ((((p >> 16) + g) & 255) << 16) | (((p & 255) + g) & 255)


def _vp8l_color_index(pix, w, h, bits, palette):
    palette = palette + [0] * (256 - len(palette))
    if bits == 0:
        return array("I", [palette[(p >> 8) & 255] for p in pix])
    per, bpp = 1 << bits, 8 >> bits
    mask = (1 << bpp) - 1
    pw = (w + per - 1) >> bits
    out = array("I")
    for y in range(h):
        row = []
        for p in pix[y * pw:(y + 1) * pw]:
            v = (p >> 8) & 255
            row.extend(palette[(v >> (bpp * k)) & mask] for k in range(per))
        out.extend(row[:w])
    return out


def _decode_vp8l(data):
    """Payload of a VP8L chunk -> (width, height, array of ARGB pixels)."""
    rd = _BitsLE(data)
    if rd.read(8) != 0x2F:
        raise ValueError("The file is not a valid WebP (bad lossless signature).")
    width, height = rd.read(14) + 1, rd.read(14) + 1
    rd.read(1)  # "alpha is used": only a hint
    if rd.read(3) != 0:
        raise ValueError("Unsupported WebP version.")
    return width, height, _vp8l_stream(rd, width, height)


def _vp8l_stream(rd, width, height):
    """Transforms + entropy-coded image of a VP8L stream (after its header): array of ARGB pixels."""
    transforms, seen, xsize = [], set(), width
    while rd.read(1):
        kind = rd.read(2)
        if kind in seen:
            raise ValueError("Corrupt WebP data (repeated transform).")
        seen.add(kind)
        if kind in (0, 1):
            bits = rd.read(3) + 2
            sub = _vp8l_image(rd, (xsize + (1 << bits) - 1) >> bits, (height + (1 << bits) - 1) >> bits)
            transforms.append((kind, xsize, bits, sub))
        elif kind == 2:
            transforms.append((2, xsize, 0, None))
        else:
            palette = list(_vp8l_image(rd, rd.read(8) + 1, 1))
            for k in range(1, len(palette)):
                palette[k] = _vp8l_add(palette[k], palette[k - 1])
            bits = 3 if len(palette) <= 2 else 2 if len(palette) <= 4 else 1 if len(palette) <= 16 else 0
            transforms.append((3, xsize, bits, palette))
            xsize = (xsize + (1 << bits) - 1) >> bits
    pix = _vp8l_image(rd, xsize, height, main=True)
    for kind, xs, bits, aux in reversed(transforms):
        if kind == 0:
            _vp8l_predictor(pix, xs, height, bits, aux)
        elif kind == 1:
            _vp8l_cross_color(pix, xs, height, bits, aux)
        elif kind == 2:
            _vp8l_subtract_green(pix)
        else:
            pix = _vp8l_color_index(pix, xs, height, bits, aux)
    return pix


# ---- lossy WebP: a VP8 key frame (RFC 6386) -----------------------------------------------------
# default token probabilities [4 block types][8 bands][3 contexts][11] (RFC 6386, 13.5)
_VP8_COEF_PROBA = bytes.fromhex(
    "808080808080808080808080808080808080808080808080808080808080808080fd88feffe4db8080808080bd81f2ff"
    "e3d5ffdb8080806a7ee3fcd6d1ffff8080800162f8ffece2ffff808080b585eefeddeaff9a8080804e86caf7c6b4ffdb"
    "80808001b9f9fff3ff8080808080b896f7ffece080808080804d6ed8ffece680808080800165fbfff1ff8080808080aa"
    "8bf1fcecd1ffff8080802574c4f3e4ffffff80808001ccfefff5ff8080808080cfa0faffee8080808080806667e7ffd3"
    "ab80808080800198fcfff0ff8080808080b187f3ffeae180808080805081d3ffc2e080808080800101ff808080808080"
    "8080f601ff8080808080808080ff80808080808080808080c623eddfc1bba2a0919b3e832dc6ddacb0dc9dfcdd01442f"
    "92d095a7dda2ffdf800195f1ffdde0ffff808080b88deafddedcffc78080805163b5f2b0bef9caffff800181e8fdd6c5"
    "f2c4ffff806379d2fac9c6ffca808080175ba3f2aabbf7d2ffff8001c8f6ffeaff80808080806db2f1ffe7f5ffff8080"
    "802c82c9fdcdc0ffff8080800184effbdbd1ffa58080805e88e1fbdabeffff8080801664aef5baa1ffc780808001b6f9"
    "ffe8eb80808080807c8ff1ffe3ea8080808080234db5fbc1d3ffcd808080019df7ffece7ffff808080798debffe1e3ff"
    "ff8080802d63bcfbc3d9ffe08080800101fbffd5ff8080808080cb01f8ffff8080808080808901b1ffe0ff8080808080"
    "fd09f8fbcfd0ffc0808080af0de0f3c1b9f9c6ffff804911abdda1b3eca7ffea80015ff7fdd4b7ffff808080ef5af4fa"
    "d3d1ffff8080809b4dc3f8bcc3ffff8080800118effbdadbffcd808080c933dbffc4ba8080808080452ebeefc9daffe4"
    "80808001bffbffff808080808080dfa5f9ffd5ff80808080808d7cf8ffff8080808080800110f8ffff808080808080be"
    "24e6ffecff80808080809501ff808080808080808001e2ff8080808080808080f7c0ff8080808080808080f080ff8080"
    "8080808080800186fcffff808080808080d53efaffff808080808080375dff8080808080808080808080808080808080"
    "808080808080808080808080808080808080808080808080ca18d5ebbabfdca0f0afff7e26b6e8a9b8e4aeffbb803d2e"
    "8adb97b2f0aaffd8800170e6fac7bff79fffff80a66de4fcd3d7ffae808080274da2e8acb4f5b2ffff800134dcf6c6c7"
    "f9dcffff807c4abff3b7c1faddffff80184782db9aaaf3b6ffff8001b6e1f9dbf0ffe08080809596e2fcd8cdffab8080"
    "801c6caaf2b7c2fedfffff800151e6fccccbffc08080807b66d1f7bcc4ffe9808080145f99f3a4adffcb80808001def8"
    "ffd8d58080808080a8aff6fcebcdffff8080802f74d7ffd3d4ffff8080800179ecfdd4d6ffff8080808d54d5fcc9caff"
    "db8080802a50a0f0a2b9ffcd8080800101ff8080808080808080f401ff8080808080808080ee01ff8080808080808080"
)
# probabilities that a token probability is updated in the header [4][8][3][11] (RFC 6386, 13.4)
_VP8_COEF_UPDATE = bytes.fromhex(
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffb0f6ffffffffffffffffffdff1fcff"
    "fffffffffffffff9fdfdfffffffffffffffffff4fcffffffffffffffffeafefefffffffffffffffffdffffffffffffff"
    "fffffffff6feffffffffffffffffeffdfefffffffffffffffffefffefffffffffffffffffff8fefffffffffffffffffb"
    "fffefffffffffffffffffffffffffffffffffffffffffdfefffffffffffffffffbfefefffffffffffffffffefffeffff"
    "fffffffffffffffefdfffefffffffffffffafffefffefffffffffffffeffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffd9ffffffffffffffffffffe1fcf1fdfffffeffffffffeafa"
    "f1fafdfffdfefffffffffeffffffffffffffffffdffefeffffffffffffffffeefdfefefffffffffffffffff8feffffff"
    "fffffffffff9fefffffffffffffffffffffffffffffffffffffffffffdfffffffffffffffffff7feffffffffffffffff"
    "fffffffffffffffffffffffffffdfefffffffffffffffffcfffffffffffffffffffffffffffffffffffffffffffffefe"
    "fffffffffffffffffdfffffffffffffffffffffffffffffffffffffffffffffefdfffffffffffffffffaffffffffffff"
    "fffffffffeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "bafbfaffffffffffffffffeafbf4fefffffffffffffffbfbf3fdfefffefffffffffffdfeffffffffffffffffecfdfeff"
    "fffffffffffffffbfdfdfefefffffffffffffffefefffffffffffffffffefefeffffffffffffffffffffffffffffffff"
    "fffffffffefffffffffffffffffffefefffffffffffffffffffefffffffffffffffffffffffffffffffffffffffffffe"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
    "fffffffffffffffffffffffffffffffffffffffffffffffff8fffffffffffffffffffffafefcfefffffffffffffff8fe"
    "f9fdfffffffffffffffffdfdfffffffffffffffff6fdfdfffffffffffffffffcfefbfefefffffffffffffffefcffffff"
    "fffffffffff8fefdfffffffffffffffffdfffefefffffffffffffffffbfefffffffffffffffff5fbfeffffffffffffff"
    "fffdfdfefffffffffffffffffffbfdfffffffffffffffffcfdfefffffffffffffffffffefffffffffffffffffffffcff"
    "fffffffffffffffff9fffefffffffffffffffffffffefffffffffffffffffffffdfffffffffffffffffaffffffffffff"
    "fffffffffffffffffffffffffffffffffffffffffffffffffffffeffffffffffffffffffffffffffffffffffffffffff"
)
# key frame 4x4 sub-block mode probabilities [above mode 10][left mode 10][9] (RFC 6386, 11.5)
_VP8_BMODE_PROBA = bytes.fromhex(
    "e7783059737178987098b3407eaa762e465faf458f505552489b67383a0aabdabd110d98721a11a32cc3150aad791850"
    "c31a3e2c405590470a26abd590221aaa2e371388a021ce473f14087272d00c09e251280b60b6541d102486b759896265"
    "6aa59448bb64829d6f204b504266a7634a3e28ea80293509b2f18d1a086b4a2b1a9249a631179d412669a033341f7380"
    "684f0c1bd9ff5711075744472c72330fba172f290e6eb6b71511c2422d1966c5bd171216585893962a2e2dc4cd2b61b7"
    "75552623b33d2735c8571a152be8ab3822336872661d5d4d271c55ab3aa55a6240221674ce17222ba6496b36201a3301"
    "512b1f44196a1640ab24e1722213156684bc104c7c3e124e5f5539323033c165239fd76f592e6f3c941facdbe415126f"
    "70714d55b3ff267872282a01c4f5d10a196d582b1d8ca6d5252b9a3d3f1e9b432d4401d16450082b9a01331a478e4e4e"
    "10ff8022c5ab29280566d3b70401dd333211a8d1c01719528a1f24ab1ba6262ce543573aa952731a3bb33f3b5ab43ba6"
    "5d499a282815748fd12227af2f0f10b722df312db72e1121b706620f20b7392e16188001361125412049731c801780cd"
    "2803097333c01206df572509733b4d40152f68372cda09363582e2405a46cd2829171a39363970b8052926a6d51e221a"
    "8598740a2086271335dd1a722049ff1f0941ea020f0176494b200c33c0ffa02b33581f2343665537ba553815176f3bcd"
    "2d25c03726467c49660122627d622a58685575af525f543559806471652d4b4f7b2f338051ab01391105476639352931"
    "26210d7939491a0155290a438a4d6e5a2f727315020a66ffa61706651d100a558065c41a39120a6666d522142b75140f"
    "24a38044011a663d472522351ff3c0453c472649771cde25442d8022012f0bf5ab3e1113469255373e46252b259a64a3"
    "55a0013f095c881c4020c9554b0f090940ffb8771056061c0540ff19f8013808118489ff3774803a0f145287391a7928"
    "a4321f899a851923da33672c83837b1f069e5628408794e02db780161a1183f09a0e01d12d10155b40de0701c5381527"
    "9b3c8a1766d5530c0d36c0ff442f1c551a555580802092ab120b073f90ab0404f6231b0a92aeab0c1a80be502363b450"
    "7e362d557e2f57b033291420654b808b769274805538290fb0ec5525093e471e117776ff11128a65263c8a37462b1a8e"
    "9224131eabff611b148a2d3d3edb0151bc4020291475978e1415a370130c3dc380300418"
)
# DC quantizer step by index (RFC 6386, 14.1)
_VP8_DC_Q = (
    4, 5, 6, 7, 8, 9, 10, 10, 11, 12, 13, 14, 15, 16, 17, 17, 18, 19, 20, 20, 21, 21, 22, 22, 23, 23,
    24, 25, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46,
    46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70,
    71, 72, 73, 74, 75, 76, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 91, 93, 95, 96, 98,
    100, 101, 102, 104, 106, 108, 110, 112, 114, 116, 118, 122, 124, 126, 128, 130, 132, 134, 136, 138,
    140, 143, 145, 148, 151, 154, 157,
)
# AC quantizer step by index (RFC 6386, 14.1)
_VP8_AC_Q = (
    4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29,
    30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54,
    55, 56, 57, 58, 60, 62, 64, 66, 68, 70, 72, 74, 76, 78, 80, 82, 84, 86, 88, 90, 92, 94, 96, 98, 100,
    102, 104, 106, 108, 110, 112, 114, 116, 119, 122, 125, 128, 131, 134, 137, 140, 143, 146, 149, 152,
    155, 158, 161, 164, 167, 170, 173, 177, 181, 185, 189, 193, 197, 201, 205, 209, 213, 217, 221, 225,
    229, 234, 239, 245, 249, 254, 259, 264, 269, 274, 279, 284,
)

_VP8_ZIGZAG = (0, 1, 4, 8, 5, 2, 3, 6, 9, 12, 13, 10, 7, 11, 14, 15)
_VP8_BANDS = (0, 1, 2, 3, 6, 4, 5, 6, 6, 6, 6, 6, 6, 6, 6, 7, 0)  # band of coefficient n (17th: padding)
_VP8_CATS = ((173, 148, 140), (176, 155, 140, 135), (180, 157, 141, 134, 130),
             (254, 254, 243, 230, 196, 177, 153, 140, 133, 130, 129))
# 4x4 sub-block mode tree: B_DC, B_TM, B_VE, B_HE, B_RD, B_VR, B_LD, B_VL, B_HD, B_HU = 0..9
_VP8_BTREE = (0, 1, -1, 2, -2, 3, 4, 6, -3, 5, -4, -5, -6, 7, -7, 8, -8, -9)
_VP8_BMODES = None  # [above][left] -> 9 probabilities, unpacked on first use


class _Vp8Bits:
    """The VP8 boolean entropy decoder (RFC 6386, section 7)."""
    __slots__ = ("data", "pos", "end", "value", "range", "bits", "eof")

    def __init__(self, data):
        self.data, self.pos, self.end = data, 0, len(data)
        self.value, self.range, self.bits, self.eof = 0, 254, -8, False
        self._load()

    def _load(self):
        if self.pos + 4 <= self.end:
            self.value = (self.value << 32) | int.from_bytes(self.data[self.pos:self.pos + 4], "big")
            self.pos += 4
            self.bits += 32
        elif self.pos < self.end:
            self.value = (self.value << 8) | self.data[self.pos]
            self.pos += 1
            self.bits += 8
        elif not self.eof:
            self.value <<= 8
            self.bits += 8
            self.eof = True
        else:
            self.bits = 0

    def bit(self, prob):
        if self.bits < 0:
            self._load()
        rng, pos = self.range, self.bits
        split = (rng * prob) >> 8
        if (self.value >> pos) > split:
            rng -= split
            self.value -= (split + 1) << pos
            bit = 1
        else:
            rng = split + 1
            bit = 0
        shift = 8 - rng.bit_length()
        self.range = (rng << shift) - 1
        self.bits = pos - shift
        return bit

    def flag(self):
        return self.bit(128)

    def bits_(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | self.bit(128)
        return v

    def signed(self, n):
        v = self.bits_(n)
        return -v if self.bit(128) else v


def _vp8_large(br, p):
    """Value (>= 2) of a coefficient whose token is not 0 or 1 (RFC 6386, 13.2)."""
    bit = br.bit
    if not bit(p[3]):
        if not bit(p[4]):
            return 2
        return 3 + bit(p[5])
    if not bit(p[6]):
        if not bit(p[7]):
            return 5 + bit(159)
        v = 7 + 2 * bit(165)
        return v + bit(145)
    b1 = bit(p[8])
    b0 = bit(p[9 + b1])
    cat = 2 * b1 + b0
    v = 0
    for prob in _VP8_CATS[cat]:
        v += v + bit(prob)
    return v + 3 + (8 << cat)


def _vp8_coeffs(br, bands, ctx, dq, n, out, base):
    """Read the tokens of one 4x4 block into out[base:base+16] (dequantized, natural order).
    Returns the position after the last non-zero coefficient (like libwebp)."""
    bit = br.bit
    p = bands[n][ctx]
    while n < 16:
        if not bit(p[0]):
            return n  # end of block
        while not bit(p[1]):  # run of zeros
            n += 1
            p = bands[n][0]
            if n == 16:
                return 16
        nxt = bands[n + 1]
        if not bit(p[2]):
            v, p = 1, nxt[1]
        else:
            v, p = _vp8_large(br, p), nxt[2]
        out[base + _VP8_ZIGZAG[n]] = (-v if bit(128) else v) * dq[1 if n else 0]
        n += 1
    return 16


def _vp8_wht(c, out):
    """Inverse Walsh-Hadamard transform of the Y2 block: the DC of each of the 16 luma blocks."""
    t = [0] * 16
    for i in range(4):
        a0, a1 = c[i] + c[12 + i], c[4 + i] + c[8 + i]
        a2, a3 = c[4 + i] - c[8 + i], c[i] - c[12 + i]
        t[i], t[8 + i], t[4 + i], t[12 + i] = a0 + a1, a0 - a1, a3 + a2, a3 - a2
    for i in range(4):
        dc = t[4 * i] + 3
        a0, a1 = dc + t[4 * i + 3], t[4 * i + 1] + t[4 * i + 2]
        a2, a3 = t[4 * i + 1] - t[4 * i + 2], dc - t[4 * i + 3]
        o = 64 * i
        out[o] = (a0 + a1) >> 3
        out[o + 16] = (a3 + a2) >> 3
        out[o + 32] = (a0 - a1) >> 3
        out[o + 48] = (a3 - a2) >> 3


def _vp8_add_residual(pl, off, stride, c, cb, dc_only):
    """pixel = clip(prediction + inverse DCT of the 16 coefficients c[cb:cb+16]), 4x4 block at pl[off]."""
    if dc_only:
        d = (c[cb] + 4) >> 3
        if d:
            for j in range(4):
                o = off + j * stride
                pl[o:o + 4] = [0 if v < 0 else 255 if v > 255 else v for v in (pl[o] + d, pl[o + 1] + d, pl[o + 2] + d,
                                                                              pl[o + 3] + d)]
        return
    t = [0] * 16
    for i in range(4):
        i0, i4, i8, i12 = c[cb + i], c[cb + 4 + i], c[cb + 8 + i], c[cb + 12 + i]
        a, b = i0 + i8, i0 - i8
        cc = ((i4 * 35468) >> 16) - (i12 + ((i12 * 20091) >> 16))
        d = (i4 + ((i4 * 20091) >> 16)) + ((i12 * 35468) >> 16)
        t[4 * i], t[4 * i + 1], t[4 * i + 2], t[4 * i + 3] = a + d, b + cc, b - cc, a - d
    for i in range(4):
        dc = t[i] + 4
        t4, t12 = t[4 + i], t[12 + i]
        a, b = dc + t[8 + i], dc - t[8 + i]
        cc = ((t4 * 35468) >> 16) - (t12 + ((t12 * 20091) >> 16))
        d = (t4 + ((t4 * 20091) >> 16)) + ((t12 * 35468) >> 16)
        o = off + i * stride
        p0, p1, p2, p3 = pl[o], pl[o + 1], pl[o + 2], pl[o + 3]
        v0, v1, v2, v3 = p0 + ((a + d) >> 3), p1 + ((b + cc) >> 3), p2 + ((b - cc) >> 3), p3 + ((a - d) >> 3)
        pl[o:o + 4] = [0 if v < 0 else 255 if v > 255 else v for v in (v0, v1, v2, v3)]


def _vp8_pred4(mode, top, left, x):
    """Prediction of a 4x4 luma sub-block: 16 values, row by row.
    top = the 8 pixels above (4 above + 4 above-right), left = the 4 on the left, x = the corner."""
    A, B, C, D, E, F, G, H = top
    I, J, K, L = left
    if mode == 0:
        return [(A + B + C + D + I + J + K + L + 4) >> 3] * 16
    if mode == 1:
        return [min(255, max(0, top[i] + left[j] - x)) for j in range(4) for i in range(4)]
    if mode == 2:
        return [(x + 2 * A + B + 2) >> 2, (A + 2 * B + C + 2) >> 2, (B + 2 * C + D + 2) >> 2,
                (C + 2 * D + E + 2) >> 2] * 4
    if mode == 3:
        return ([(x + 2 * I + J + 2) >> 2] * 4 + [(I + 2 * J + K + 2) >> 2] * 4 + [(J + 2 * K + L + 2) >> 2] * 4
                + [(K + 3 * L + 2) >> 2] * 4)
    p = [0] * 16

    def put(v, *cells):
        for cx, cy in cells:
            p[cy * 4 + cx] = v

    def a3(u, v, w):
        return (u + 2 * v + w + 2) >> 2

    def a2(u, v):
        return (u + v + 1) >> 1

    if mode == 4:    # RD
        put(a3(J, K, L), (0, 3))
        put(a3(I, J, K), (1, 3), (0, 2))
        put(a3(x, I, J), (2, 3), (1, 2), (0, 1))
        put(a3(A, x, I), (3, 3), (2, 2), (1, 1), (0, 0))
        put(a3(B, A, x), (3, 2), (2, 1), (1, 0))
        put(a3(C, B, A), (3, 1), (2, 0))
        put(a3(D, C, B), (3, 0))
    elif mode == 5:  # VR
        put(a2(x, A), (0, 0), (1, 2))
        put(a2(A, B), (1, 0), (2, 2))
        put(a2(B, C), (2, 0), (3, 2))
        put(a2(C, D), (3, 0))
        put(a3(K, J, I), (0, 3))
        put(a3(J, I, x), (0, 2))
        put(a3(I, x, A), (0, 1), (1, 3))
        put(a3(x, A, B), (1, 1), (2, 3))
        put(a3(A, B, C), (2, 1), (3, 3))
        put(a3(B, C, D), (3, 1))
    elif mode == 6:  # LD
        put(a3(A, B, C), (0, 0))
        put(a3(B, C, D), (1, 0), (0, 1))
        put(a3(C, D, E), (2, 0), (1, 1), (0, 2))
        put(a3(D, E, F), (3, 0), (2, 1), (1, 2), (0, 3))
        put(a3(E, F, G), (3, 1), (2, 2), (1, 3))
        put(a3(F, G, H), (3, 2), (2, 3))
        put(a3(G, H, H), (3, 3))
    elif mode == 7:  # VL
        put(a2(A, B), (0, 0))
        put(a2(B, C), (1, 0), (0, 2))
        put(a2(C, D), (2, 0), (1, 2))
        put(a2(D, E), (3, 0), (2, 2))
        put(a3(A, B, C), (0, 1))
        put(a3(B, C, D), (1, 1), (0, 3))
        put(a3(C, D, E), (2, 1), (1, 3))
        put(a3(D, E, F), (3, 1), (2, 3))
        put(a3(E, F, G), (3, 2))
        put(a3(F, G, H), (3, 3))
    elif mode == 8:  # HD
        put(a2(I, x), (0, 0), (2, 1))
        put(a2(J, I), (0, 1), (2, 2))
        put(a2(K, J), (0, 2), (2, 3))
        put(a2(L, K), (0, 3))
        put(a3(A, B, C), (3, 0))
        put(a3(x, A, B), (2, 0))
        put(a3(I, x, A), (1, 0), (3, 1))
        put(a3(J, I, x), (1, 1), (3, 2))
        put(a3(K, J, I), (1, 2), (3, 3))
        put(a3(L, K, J), (1, 3))
    else:            # HU
        put(a2(I, J), (0, 0))
        put(a2(J, K), (2, 0), (0, 1))
        put(a2(K, L), (2, 1), (0, 2))
        put(a3(I, J, K), (1, 0))
        put(a3(J, K, L), (3, 0), (1, 1))
        put(a3(K, L, L), (3, 1), (1, 2))
        put(L, (3, 2), (2, 2), (0, 3), (1, 3), (2, 3), (3, 3))
    return p


def _vp8_pred_big(pl, stride, x0, y0, size, mode, mb_x, mb_y):
    """Whole-block prediction (16x16 luma or 8x8 chroma) written into the plane."""
    base = (y0 + 1) * stride + x0 + 1
    top = pl[base - stride:base - stride + size]
    if mode == 0:
        sh = size.bit_length() - 1
        left = [pl[base + j * stride - 1] for j in range(size)] if mb_x else None
        if mb_y and mb_x:
            dc = (sum(top) + sum(left) + size) >> (sh + 1)
        elif mb_y:
            dc = (sum(top) + (size >> 1)) >> sh
        elif mb_x:
            dc = (sum(left) + (size >> 1)) >> sh
        else:
            dc = 128
        row = bytes([dc]) * size
        for j in range(size):
            pl[base + j * stride:base + j * stride + size] = row
    elif mode == 2:
        for j in range(size):
            pl[base + j * stride:base + j * stride + size] = top
    elif mode == 3:
        for j in range(size):
            o = base + j * stride
            pl[o:o + size] = bytes([pl[o - 1]]) * size
    else:
        corner = pl[base - stride - 1]
        for j in range(size):
            o = base + j * stride
            d = pl[o - 1] - corner
            pl[o:o + size] = [0 if v < 0 else 255 if v > 255 else v for v in [t + d for t in top]]


def _vp8_filter_edge(pl, p, hs, vs, size, thresh, ithresh, hev, kind):
    """Loop filter along one edge: p = first pixel after the edge, hs = step across the edge, vs = step
    along it. kind: 0 simple, 1 macroblock edge (6 taps), 2 inner edge (4 taps)."""
    t2 = 2 * thresh + 1
    for _ in range(size):
        p1, p0, q0, q1 = pl[p - 2 * hs], pl[p - hs], pl[p], pl[p + hs]
        if 4 * abs(p0 - q0) + abs(p1 - q1) <= t2:
            if kind == 0:
                d = p1 - q1
                a = 3 * (q0 - p0) + (-128 if d < -128 else 127 if d > 127 else d)
                a1 = (a + 4) >> 3
                a2 = (a + 3) >> 3
                a1 = -16 if a1 < -16 else 15 if a1 > 15 else a1
                a2 = -16 if a2 < -16 else 15 if a2 > 15 else a2
                v = p0 + a2
                pl[p - hs] = 0 if v < 0 else 255 if v > 255 else v
                v = q0 - a1
                pl[p] = 0 if v < 0 else 255 if v > 255 else v
            else:
                p3, p2, q2, q3 = pl[p - 4 * hs], pl[p - 3 * hs], pl[p + 2 * hs], pl[p + 3 * hs]
                if (abs(p3 - p2) <= ithresh and abs(p2 - p1) <= ithresh and abs(p1 - p0) <= ithresh
                        and abs(q3 - q2) <= ithresh and abs(q2 - q1) <= ithresh and abs(q1 - q0) <= ithresh):
                    if abs(p1 - p0) > hev or abs(q1 - q0) > hev:  # high edge variance: only p0 and q0
                        d = p1 - q1
                        a = 3 * (q0 - p0) + (-128 if d < -128 else 127 if d > 127 else d)
                        a1 = (a + 4) >> 3
                        a2 = (a + 3) >> 3
                        a1 = -16 if a1 < -16 else 15 if a1 > 15 else a1
                        a2 = -16 if a2 < -16 else 15 if a2 > 15 else a2
                        v = p0 + a2
                        pl[p - hs] = 0 if v < 0 else 255 if v > 255 else v
                        v = q0 - a1
                        pl[p] = 0 if v < 0 else 255 if v > 255 else v
                    elif kind == 1:
                        d = p1 - q1
                        a = 3 * (q0 - p0) + (-128 if d < -128 else 127 if d > 127 else d)
                        a = -128 if a < -128 else 127 if a > 127 else a
                        a1 = (27 * a + 63) >> 7
                        a2 = (18 * a + 63) >> 7
                        a3 = (9 * a + 63) >> 7
                        for idx, v in ((p - 3 * hs, p2 + a3), (p - 2 * hs, p1 + a2), (p - hs, p0 + a1),
                                       (p, q0 - a1), (p + hs, q1 - a2), (p + 2 * hs, q2 - a3)):
                            pl[idx] = 0 if v < 0 else 255 if v > 255 else v
                    else:
                        a = 3 * (q0 - p0)
                        a1 = (a + 4) >> 3
                        a2 = (a + 3) >> 3
                        a1 = -16 if a1 < -16 else 15 if a1 > 15 else a1
                        a2 = -16 if a2 < -16 else 15 if a2 > 15 else a2
                        a3 = (a1 + 1) >> 1
                        for idx, v in ((p - 2 * hs, p1 + a3), (p - hs, p0 + a2), (p, q0 - a1), (p + hs, q1 - a3)):
                            pl[idx] = 0 if v < 0 else 255 if v > 255 else v
        p += vs


def _vp8_decode(data):
    """Payload of a 'VP8 ' chunk (a lossy key frame) -> (width, height, planes) with planes =
    ((Y, stride), (U, stride), (V, stride)): bytearrays with one extra row above and one column on the left."""
    global _VP8_BMODES
    if len(data) < 10:
        raise ValueError(_WEBP_TRUNCATED)
    tag = data[0] | (data[1] << 8) | (data[2] << 16)
    if tag & 1:
        raise ValueError("Corrupt WebP data (not a key frame).")
    if (tag >> 1) & 7 > 3:
        raise ValueError("Unsupported WebP version.")
    if not (tag >> 4) & 1:
        raise ValueError("Corrupt WebP data (frame not displayable).")
    first_len = tag >> 5
    if data[3:6] != b"\x9d\x01\x2a":
        raise ValueError("Corrupt WebP data (bad VP8 start code).")
    width = (data[6] | (data[7] << 8)) & 0x3FFF
    height = (data[8] | (data[9] << 8)) & 0x3FFF
    if not width or not height:
        raise ValueError("Corrupt WebP data (empty picture).")
    if first_len > len(data) - 10:
        raise ValueError(_WEBP_TRUNCATED)
    br = _Vp8Bits(data[10:10 + first_len])
    br.flag()  # color space
    br.flag()  # clamping type (we always clamp)

    use_segment, update_map, absolute = br.flag(), False, False
    seg_quant, seg_filter, seg_proba = [0] * 4, [0] * 4, [255] * 3
    if use_segment:
        update_map = br.flag()
        if br.flag():
            absolute = br.flag()
            seg_quant = [br.signed(7) if br.flag() else 0 for _ in range(4)]
            seg_filter = [br.signed(6) if br.flag() else 0 for _ in range(4)]
        if update_map:
            seg_proba = [br.bits_(8) if br.flag() else 255 for _ in range(3)]

    simple, level, sharpness = br.flag(), br.bits_(6), br.bits_(3)
    use_delta, ref_delta, mode_delta = br.flag(), [0] * 4, [0] * 4
    if use_delta and br.flag():
        for i in range(4):
            if br.flag():
                ref_delta[i] = br.signed(6)
        for i in range(4):
            if br.flag():
                mode_delta[i] = br.signed(6)
    filter_type = 0 if level == 0 else 1 if simple else 2

    num_parts = 1 << br.bits_(2)
    table = 10 + first_len
    start = table + 3 * (num_parts - 1)
    if start > len(data):
        raise ValueError(_WEBP_TRUNCATED)
    parts, left = [], len(data) - start
    for k in range(num_parts - 1):
        size = min(data[table + 3 * k] | (data[table + 3 * k + 1] << 8) | (data[table + 3 * k + 2] << 16), left)
        parts.append(_Vp8Bits(data[start:start + size]))
        start += size
        left -= size
    parts.append(_Vp8Bits(data[start:]))

    base_q = br.bits_(7)
    dq_y1dc, dq_y2dc, dq_y2ac, dq_uvdc, dq_uvac = (br.signed(4) if br.flag() else 0 for _ in range(5))

    def clip(v, hi):
        return 0 if v < 0 else hi if v > hi else v

    quant = []
    for s in range(4):
        if use_segment:
            q = seg_quant[s] if absolute else base_q + seg_quant[s]
        else:
            q = base_q
        y2ac = (_VP8_AC_Q[clip(q + dq_y2ac, 127)] * 101581) >> 16
        quant.append(((_VP8_DC_Q[clip(q + dq_y1dc, 127)], _VP8_AC_Q[clip(q, 127)]),
                      (_VP8_DC_Q[clip(q + dq_y2dc, 127)] * 2, max(8, y2ac)),
                      (_VP8_DC_Q[clip(q + dq_uvdc, 117)], _VP8_AC_Q[clip(q + dq_uvac, 127)])))
    br.flag()  # "refresh entropy probabilities": irrelevant for a single picture

    probas = []  # [type][position n 0..16] -> [3 contexts][11 probabilities]
    k = 0
    for t in range(4):
        bands = []
        for b in range(8):
            ctxs = []
            for c in range(3):
                ctxs.append([br.bits_(8) if br.bit(_VP8_COEF_UPDATE[k + p]) else _VP8_COEF_PROBA[k + p]
                             for p in range(11)])
                k += 11
            bands.append(ctxs)
        probas.append([bands[_VP8_BANDS[n]] for n in range(17)])
    skip_proba = br.bits_(8) if br.flag() else None

    if _VP8_BMODES is None:
        _VP8_BMODES = [[list(_VP8_BMODE_PROBA[(a * 10 + b) * 9:(a * 10 + b) * 9 + 9]) for b in range(10)]
                       for a in range(10)]
    bmodes = _VP8_BMODES

    mb_w, mb_h = (width + 15) >> 4, (height + 15) >> 4
    # ---- per-macroblock modes (all in the first partition) ----
    infos = []
    top_modes = [0] * (4 * mb_w)
    for mb_y in range(mb_h):
        left_modes = [0] * 4
        for mb_x in range(mb_w):
            segment = 0
            if update_map:
                segment = br.bit(seg_proba[1]) if not br.bit(seg_proba[0]) else 2 + br.bit(seg_proba[2])
            skip = br.bit(skip_proba) if skip_proba is not None else 0
            i4 = not br.bit(145)
            if not i4:
                ymode = (1 if br.bit(128) else 3) if br.bit(156) else (2 if br.bit(163) else 0)
                modes = ymode
                top_modes[4 * mb_x:4 * mb_x + 4] = [ymode] * 4
                left_modes = [ymode] * 4
            else:
                modes = []
                tm = top_modes[4 * mb_x:4 * mb_x + 4]
                for y in range(4):
                    ym = left_modes[y]
                    for x in range(4):
                        prob = bmodes[tm[x]][ym]
                        i = _VP8_BTREE[br.bit(prob[0])]
                        while i > 0:
                            i = _VP8_BTREE[2 * i + br.bit(prob[i])]
                        ym = -i
                        tm[x] = ym
                        modes.append(ym)
                    left_modes[y] = ym
                top_modes[4 * mb_x:4 * mb_x + 4] = tm
            uv = 0 if not br.bit(142) else 2 if not br.bit(114) else (1 if br.bit(183) else 3)
            infos.append((segment, skip, i4, modes, uv))
        if br.eof:
            raise ValueError("Corrupt WebP data (premature end of the first partition).")

    # ---- loop filter strengths per (segment, is 4x4) ----
    strengths = {}
    if filter_type:
        for s in range(4):
            base = (seg_filter[s] if absolute else level + seg_filter[s]) if use_segment else level
            for i4 in (0, 1):
                lv = base
                if use_delta:
                    lv += ref_delta[0] + (mode_delta[0] if i4 else 0)
                lv = clip(lv, 63)
                if lv > 0:
                    il = lv
                    if sharpness > 0:
                        il >>= 2 if sharpness > 4 else 1
                        il = min(il, 9 - sharpness)
                    il = max(il, 1)
                    strengths[s, i4] = (2 * lv + il, il, 2 if lv >= 40 else 1 if lv >= 15 else 0)
                else:
                    strengths[s, i4] = None

    # ---- planes with a border: row -1 is 127, column -1 is 129 ----
    ys, cs = mb_w * 16 + 1, mb_w * 8 + 1
    yp = bytearray([127]) * ys + (b"\x81" + bytes(ys - 1)) * (mb_h * 16)
    up = bytearray([127]) * cs + (b"\x81" + bytes(cs - 1)) * (mb_h * 8)
    vp = bytearray([127]) * cs + (b"\x81" + bytes(cs - 1)) * (mb_h * 8)

    top_nz = [[0] * 4 for _ in range(mb_w)], [[0] * 2 for _ in range(mb_w)], [[0] * 2 for _ in range(mb_w)]
    top_dc = [0] * mb_w
    filters = []
    scan = [(n & 3, n >> 2) for n in range(16)]
    for mb_y in range(mb_h):
        tbr = parts[mb_y & (num_parts - 1)]
        left_nz = [0] * 4, [0] * 2, [0] * 2
        left_dc = 0
        for mb_x in range(mb_w):
            segment, skip, i4, modes, uvmode = infos[mb_y * mb_w + mb_x]
            coeffs = [0] * 384
            nzs = [0] * 24
            has = False
            if not skip:
                q = quant[segment]
                if not i4:
                    dc = [0] * 16
                    nz = _vp8_coeffs(tbr, probas[1], top_dc[mb_x] + left_dc, q[1], 0, dc, 0)
                    top_dc[mb_x] = left_dc = 1 if nz > 0 else 0
                    if nz > 1:
                        _vp8_wht(dc, coeffs)
                    else:
                        d = (dc[0] + 3) >> 3
                        for i in range(0, 256, 16):
                            coeffs[i] = d
                    first, ytype = 1, probas[0]
                else:
                    first, ytype = 0, probas[3]
                tnz, lnz = top_nz[0][mb_x], left_nz[0]
                for y in range(4):
                    l = lnz[y]
                    for x in range(4):
                        nz = _vp8_coeffs(tbr, ytype, l + tnz[x], q[0], first, coeffs, (y * 4 + x) * 16)
                        l = 1 if nz > first else 0
                        tnz[x] = l
                        nzs[y * 4 + x] = nz
                    lnz[y] = l
                for ch in (1, 2):
                    tnz, lnz = top_nz[ch][mb_x], left_nz[ch]
                    for y in range(2):
                        l = lnz[y]
                        for x in range(2):
                            blk = 16 + (ch - 1) * 4 + y * 2 + x
                            nz = _vp8_coeffs(tbr, probas[2], l + tnz[x], q[2], 0, coeffs, blk * 16)
                            l = 1 if nz > 0 else 0
                            tnz[x] = l
                            nzs[blk] = nz
                        lnz[y] = l
                has = any(nzs[b] > 1 or coeffs[b * 16] for b in range(24))
            else:
                for arr in (top_nz[0][mb_x], left_nz[0], top_nz[1][mb_x], left_nz[1], top_nz[2][mb_x], left_nz[2]):
                    for i in range(len(arr)):
                        arr[i] = 0
                if not i4:
                    top_dc[mb_x] = left_dc = 0
            if tbr.eof:
                raise ValueError("Corrupt WebP data (premature end of the picture data).")
            if filter_type:
                st = strengths[segment, 1 if i4 else 0]
                filters.append(None if st is None else (st[0], st[1], st[2], bool(i4 or has)))

            # ---- reconstruction ----
            x0, y0 = mb_x * 16, mb_y * 16
            if i4:
                if mb_y == 0:
                    tr = [127] * 4
                elif mb_x == mb_w - 1:
                    tr = [yp[y0 * ys + x0 + 16]] * 4  # row y0-1, column x0+15 (offset by the border)
                else:
                    o = y0 * ys + x0 + 17
                    tr = list(yp[o:o + 4])
                for n in range(16):
                    bx, by = scan[n]
                    px, py = x0 + 4 * bx, y0 + 4 * by
                    o = (py + 1) * ys + px + 1
                    top = list(yp[o - ys:o - ys + 4]) + (tr if bx == 3 else list(yp[o - ys + 4:o - ys + 8]))
                    left = [yp[o - 1], yp[o + ys - 1], yp[o + 2 * ys - 1], yp[o + 3 * ys - 1]]
                    pred = _vp8_pred4(modes[n], top, left, yp[o - ys - 1])
                    for j in range(4):
                        yp[o + j * ys:o + j * ys + 4] = bytes(pred[4 * j:4 * j + 4])
                    if nzs[n] > 1 or coeffs[n * 16]:
                        _vp8_add_residual(yp, o, ys, coeffs, n * 16, nzs[n] <= 1)
            else:
                _vp8_pred_big(yp, ys, x0, y0, 16, modes, mb_x, mb_y)
                for n in range(16):
                    if nzs[n] > 1 or coeffs[n * 16]:
                        bx, by = scan[n]
                        _vp8_add_residual(yp, (y0 + 4 * by + 1) * ys + x0 + 4 * bx + 1, ys, coeffs, n * 16, nzs[n] <= 1)
            for pl, ch in ((up, 0), (vp, 1)):
                _vp8_pred_big(pl, cs, mb_x * 8, mb_y * 8, 8, uvmode, mb_x, mb_y)
                for n in range(4):
                    blk = 16 + ch * 4 + n
                    if nzs[blk] > 1 or coeffs[blk * 16]:
                        _vp8_add_residual(pl, (mb_y * 8 + 4 * (n >> 1) + 1) * cs + mb_x * 8 + 4 * (n & 1) + 1, cs,
                                          coeffs, blk * 16, nzs[blk] <= 1)

    # ---- in-loop filter, after the whole picture is rebuilt (prediction used unfiltered pixels) ----
    if filter_type:
        for mb_y in range(mb_h):
            for mb_x in range(mb_w):
                f = filters[mb_y * mb_w + mb_x]
                if f is None:
                    continue
                limit, il, hev, inner = f
                yo = (mb_y * 16 + 1) * ys + mb_x * 16 + 1
                if filter_type == 1:
                    if mb_x:
                        _vp8_filter_edge(yp, yo, 1, ys, 16, limit + 4, 0, 0, 0)
                    if inner:
                        for k in (4, 8, 12):
                            _vp8_filter_edge(yp, yo + k, 1, ys, 16, limit, 0, 0, 0)
                    if mb_y:
                        _vp8_filter_edge(yp, yo, ys, 1, 16, limit + 4, 0, 0, 0)
                    if inner:
                        for k in (4, 8, 12):
                            _vp8_filter_edge(yp, yo + k * ys, ys, 1, 16, limit, 0, 0, 0)
                    continue
                uo = (mb_y * 8 + 1) * cs + mb_x * 8 + 1
                if mb_x:
                    _vp8_filter_edge(yp, yo, 1, ys, 16, limit + 4, il, hev, 1)
                    _vp8_filter_edge(up, uo, 1, cs, 8, limit + 4, il, hev, 1)
                    _vp8_filter_edge(vp, uo, 1, cs, 8, limit + 4, il, hev, 1)
                if inner:
                    for k in (4, 8, 12):
                        _vp8_filter_edge(yp, yo + k, 1, ys, 16, limit, il, hev, 2)
                    _vp8_filter_edge(up, uo + 4, 1, cs, 8, limit, il, hev, 2)
                    _vp8_filter_edge(vp, uo + 4, 1, cs, 8, limit, il, hev, 2)
                if mb_y:
                    _vp8_filter_edge(yp, yo, ys, 1, 16, limit + 4, il, hev, 1)
                    _vp8_filter_edge(up, uo, cs, 1, 8, limit + 4, il, hev, 1)
                    _vp8_filter_edge(vp, uo, cs, 1, 8, limit + 4, il, hev, 1)
                if inner:
                    for k in (4, 8, 12):
                        _vp8_filter_edge(yp, yo + k * ys, ys, 1, 16, limit, il, hev, 2)
                    _vp8_filter_edge(up, uo + 4 * cs, cs, 1, 8, limit, il, hev, 2)
                    _vp8_filter_edge(vp, uo + 4 * cs, cs, 1, 8, limit, il, hev, 2)
    return width, height, ((yp, ys), (up, cs), (vp, cs))


_VP8_CLIP = None


def _vp8_to_rgb(width, height, planes, alpha, background):
    """YUV 4:2:0 -> flat RGB bytes like libwebp does it (smooth "fancy" chroma upsampling, same integer maths);
    alpha: None or width*height bytes, blended with 'background'.
    background=None: no blending, the result is RGBA (4 bytes per pixel; alpha 255 when there is no plane)."""
    global _VP8_CLIP
    if _VP8_CLIP is None:  # VP8Clip8: v >> 6 inside [0, 16384), else 0 or 255; index = v + 17700
        _VP8_CLIP = bytes(min(255, v >> 6) if v >= 0 else 0 for v in range(-17700, 34300))
    clip = _VP8_CLIP
    (yp, ys), (up, cs), (vp, _) = planes
    cw, ch = (width + 1) >> 1, (height + 1) >> 1
    ty = [(v * 19077) >> 8 for v in range(256)]
    tvr = [((v * 26149) >> 8) - 14234 + 17700 for v in range(256)]
    tug = [(v * 6419) >> 8 for v in range(256)]
    tvg = [((v * 13320) >> 8) for v in range(256)]
    tub = [((v * 33050) >> 8) - 17685 + 17700 for v in range(256)]
    gofs = 8708 + 17700

    def chroma_row(j):
        return up[(j + 1) * cs + 1:(j + 1) * cs + 1 + cw], vp[(j + 1) * cs + 1:(j + 1) * cs + 1 + cw]

    def upsample(top, cur, near_top):
        """Full-resolution row of one chroma component from the chroma rows 'top' and 'cur'.
        near_top: the output row is closer to 'top' (odd luma rows) rather than to 'cur'."""
        near, far = (top, cur) if near_top else (cur, top)
        out = [0] * width
        out[0] = (3 * near[0] + far[0] + 2) >> 2
        last_pair = (width - 1) >> 1
        tl, l = top[0], cur[0]
        for x in range(1, last_pair + 1):
            t, c = top[x], cur[x]
            avg = tl + t + l + c + 8
            d12 = (avg + 2 * (t + l)) >> 3
            d03 = (avg + 2 * (tl + c)) >> 3
            if near_top:
                out[2 * x - 1] = (d12 + tl) >> 1
                out[2 * x] = (d03 + t) >> 1
            else:
                out[2 * x - 1] = (d03 + l) >> 1
                out[2 * x] = (d12 + c) >> 1
            tl, l = t, c
        if not width & 1:
            out[width - 1] = (3 * near[last_pair] + far[last_pair] + 2) >> 2
        return out

    rgba = background is None
    br_, bg_, bb_ = (0, 0, 0) if rgba else background
    step = 4 if rgba else 3
    out = bytearray(width * height * step)
    o = 0
    for y in range(height):
        if y == 0:
            top_row = cur_row = 0
            near_top = True
        elif y & 1:
            top_row, cur_row, near_top = (y - 1) >> 1, min(((y + 1) >> 1), ch - 1), True
        else:
            top_row, cur_row, near_top = (y >> 1) - 1, y >> 1, False
        (tu, tv), (cu, cv) = chroma_row(top_row), chroma_row(cur_row)
        us, vs = upsample(tu, cu, near_top), upsample(tv, cv, near_top)
        yrow = yp[(y + 1) * ys + 1:(y + 1) * ys + 1 + width]
        for x in range(width):
            yy, u, v = ty[yrow[x]], us[x], vs[x]
            out[o] = clip[yy + tvr[v]]
            out[o + 1] = clip[yy - tug[u] - tvg[v] + gofs]
            out[o + 2] = clip[yy + tub[u]]
            o += step
    if rgba:
        out[3::4] = alpha if alpha is not None else b"\xff" * (width * height)
    elif alpha is not None:
        o = 0
        for a in alpha:
            if a != 255:
                out[o] = (out[o] * a + br_ * (255 - a)) // 255
                out[o + 1] = (out[o + 1] * a + bg_ * (255 - a)) // 255
                out[o + 2] = (out[o + 2] * a + bb_ * (255 - a)) // 255
            o += 3
    return bytes(out)


def _webp_chunks(data):
    """Chunks of a RIFF/WebP file: list of (fourcc, payload)."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ValueError("The file is not a valid WebP.")
    end = min(len(data), 8 + struct.unpack("<I", data[4:8])[0])
    pos, chunks = 12, []
    while pos + 8 <= end:
        kind, size = struct.unpack("<4sI", data[pos:pos + 8])
        chunks.append((kind, data[pos + 8:pos + 8 + size]))
        pos += 8 + size + (size & 1)
    return chunks


def _webp_alpha(payload, width, height):
    """Alpha plane of a lossy WebP (an 'ALPH' chunk): width*height bytes."""
    if len(payload) < 2:
        raise ValueError(_WEBP_TRUNCATED)
    method, filtering = payload[0] & 3, (payload[0] >> 2) & 3
    if method == 0:
        if len(payload) - 1 < width * height:
            raise ValueError(_WEBP_TRUNCATED)
        plane = bytearray(payload[1:1 + width * height])
    elif method == 1:  # VP8L stream without its header: the alpha is the green channel
        lib = _native()
        if lib is not None:  # the C engine decodes it (and undoes the filter); if it doubts, Python redoes it
            plane, ptr = _out_buffer(width * height)
            if lib.webp_vp8l(payload[1:], len(payload) - 1, 0, width, height, 1, filtering, 0, 0, 0, ptr) == 0:
                return plane
        plane = bytearray(((p >> 8) & 255) for p in _vp8l_stream(_BitsLE(payload[1:]), width, height))
    else:
        raise ValueError("Unsupported WebP alpha compression.")
    if filtering:  # undo the prediction filter (horizontal, vertical or gradient), modulo 256
        for y in range(height):
            row = y * width
            for x in range(width):
                if y == 0:
                    pred = plane[row + x - 1] if x else 0
                elif x == 0:
                    pred = plane[row - width]
                elif filtering == 1:
                    pred = plane[row + x - 1]
                elif filtering == 2:
                    pred = plane[row + x - width]
                else:
                    pred = plane[row + x - 1] + plane[row + x - width] - plane[row + x - width - 1]
                    pred = 0 if pred < 0 else 255 if pred > 255 else pred
                plane[row + x] = (plane[row + x] + pred) & 255
    return plane


def _webp_picture(chunk, background):
    """Decode one still picture from a dict {fourcc: payload} (VP8L, or VP8 with an optional ALPH).
    Returns (width, height, bytes): RGB blended with 'background', or RGBA (not blended) when background is None."""
    rgba = background is None
    bg = (-1, -1, -1) if rgba else background
    step = 4 if rgba else 3
    if b"VP8L" in chunk:
        out = None
        lib = _native()
        payload = chunk[b"VP8L"]
        if lib is not None and len(payload) >= 5 and payload[0] == 0x2F:  # the C engine; on any doubt Python redoes it
            size = int.from_bytes(payload[1:5], "little")
            width, height = (size & 0x3FFF) + 1, ((size >> 14) & 0x3FFF) + 1
            buffer, ptr = _out_buffer(width * height * step)
            if lib.webp_vp8l(payload, len(payload), 1, width, height, 0, 0, bg[0], bg[1], bg[2], ptr) == 0:
                out = bytes(buffer)
        if out is None:
            width, height, pix = _decode_vp8l(payload)
            out = bytearray(width * height * step)
            o = 0
            if rgba:
                for p in pix:
                    out[o] = (p >> 16) & 255
                    out[o + 1] = (p >> 8) & 255
                    out[o + 2] = p & 255
                    out[o + 3] = p >> 24
                    o += 4
            else:
                br, bgc, bb = background
                for p in pix:
                    a = p >> 24
                    if a == 255:
                        out[o] = (p >> 16) & 255
                        out[o + 1] = (p >> 8) & 255
                        out[o + 2] = p & 255
                    else:
                        out[o] = (((p >> 16) & 255) * a + br * (255 - a)) // 255
                        out[o + 1] = (((p >> 8) & 255) * a + bgc * (255 - a)) // 255
                        out[o + 2] = ((p & 255) * a + bb * (255 - a)) // 255
                    o += 3
            out = bytes(out)
    elif b"VP8 " in chunk:
        out = None
        lib = _native()
        frame = chunk[b"VP8 "]
        if lib is not None and len(frame) >= 10:  # the C engine does the whole frame; on any doubt Python redoes it
            width = (frame[6] | (frame[7] << 8)) & 0x3FFF
            height = (frame[8] | (frame[9] << 8)) & 0x3FFF
            try:
                alpha = bytes(_webp_alpha(chunk[b"ALPH"], width, height)) if b"ALPH" in chunk else None
                buffer, ptr = _out_buffer(width * height * step)
                if width and height and lib.webp_vp8(frame, len(frame), alpha, bg[0], bg[1], bg[2], ptr) == 0:
                    out = bytes(buffer)
            except ValueError:
                out = None
        if out is None:
            width, height, planes = _vp8_decode(frame)
            alpha = _webp_alpha(chunk[b"ALPH"], width, height) if b"ALPH" in chunk else None
            out = _vp8_to_rgb(width, height, planes, alpha, background)
    else:
        raise ValueError("No image found in the WebP file.")
    return width, height, out


def _decode_webp(data, background=(0, 0, 0), flat=False):
    """Returns (width, height, rows) like _decode_png (rows = flat bytes when flat=True and the C engine
    is available). Transparency is blended with 'background'. An animated WebP gives its first frame."""
    chunks = _webp_chunks(data)
    if any(k in (b"ANIM", b"ANMF") for k, _ in chunks):
        width, height, _, frames = _decode_webp_anim(data, background, flat)
        return width, height, next(frames)[0]
    chunk = {}
    for kind, payload in chunks:
        chunk.setdefault(kind, payload)
    width, height, out = _webp_picture(chunk, background)
    if flat and _native() is not None:
        return width, height, out
    return width, height, _unflatten(out, width, height)


def _webp_anmf(payload):
    """Header of an 'ANMF' chunk: (x, y, width, height, seconds, blend, dispose_to_background, {fourcc: payload})."""
    if len(payload) < 16:
        raise ValueError(_WEBP_TRUNCATED)
    x = 2 * int.from_bytes(payload[0:3], "little")
    y = 2 * int.from_bytes(payload[3:6], "little")
    width = 1 + int.from_bytes(payload[6:9], "little")
    height = 1 + int.from_bytes(payload[9:12], "little")
    millis = int.from_bytes(payload[12:15], "little")
    flags = payload[15]
    seconds = millis / 1000
    if seconds < 0.02:  # browsers treat 0 (and very short) as 100 ms, like GIF
        seconds = 0.1
    inner = {}
    pos, size = 16, len(payload)
    while pos + 8 <= size:
        kind, n = struct.unpack("<4sI", payload[pos:pos + 8])
        inner.setdefault(kind, payload[pos + 8:pos + 8 + n])
        pos += 8 + n + (n & 1)
    return x, y, width, height, seconds, not flags & 2, bool(flags & 1), inner


def _webp_delays(data):
    """Seconds of every frame of an animated WebP (cheap: no pixel is decoded), or None."""
    try:
        delays = [_webp_anmf(p)[4] for k, p in _webp_chunks(data) if k == b"ANMF"]
        return delays or None
    except Exception:
        return None


def _webp_is_animated(data):
    """True for a WebP file that has animation frames."""
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP" and b"ANMF" in data


def _webp_over(canvas, cw, ch, frame, x, y, fw, fh, blend):
    """Draw an RGBA frame onto the RGBA canvas (bytearray) at (x, y). blend=True: alpha blending exactly as
    libwebp's animation decoder does it (not premultiplied); blend=False: the frame replaces what is there."""
    lib = _native()
    if lib is not None:
        import ctypes
        c = (ctypes.c_char * len(canvas)).from_buffer(canvas)
        if lib.webp_over(c, cw, ch, frame, x, y, fw, fh, 1 if blend else 0) == 0:
            return
    for j in range(fh):
        src = frame[4 * fw * j:4 * fw * (j + 1)]
        dst = 4 * (cw * (y + j) + x)
        if not blend or min(src[3::4]) == 255:
            canvas[dst:dst + 4 * fw] = src
            continue
        for i in range(0, 4 * fw, 4):
            sa = src[i + 3]
            if sa == 255:
                canvas[dst + i:dst + i + 4] = src[i:i + 4]
            elif sa:
                da = canvas[dst + i + 3]
                dfa = (da * (256 - sa)) >> 8
                ba = sa + dfa
                scale = (1 << 24) // ba
                for k in range(3):
                    canvas[dst + i + k] = ((src[i + k] * sa + canvas[dst + i + k] * dfa) * scale) >> 24
                canvas[dst + i + 3] = ba


def _webp_flatten(canvas, count, background):
    """RGBA canvas -> flat RGB bytes with the transparency blended with 'background'."""
    lib = _native()
    if lib is not None:
        import ctypes
        out, ptr = _out_buffer(count * 3)
        c = (ctypes.c_char * len(canvas)).from_buffer(canvas)
        if lib.webp_flatten(c, count, background[0], background[1], background[2], ptr) == 0:
            return bytes(out)
    br, bg, bb = background
    out = bytearray(count * 3)
    alpha = canvas[3::4]
    out[0::3], out[1::3], out[2::3] = canvas[0::4], canvas[1::4], canvas[2::4]
    if min(alpha) != 255:
        for i, a in enumerate(alpha):
            if a != 255:
                o = 3 * i
                out[o] = (out[o] * a + br * (255 - a)) // 255
                out[o + 1] = (out[o + 1] * a + bg * (255 - a)) // 255
                out[o + 2] = (out[o + 2] * a + bb * (255 - a)) // 255
    return bytes(out)


def _decode_webp_anim(data, background=(0, 0, 0), flat=False):
    """
    Animated WebP, with the same result as _decode_gif: (width, height, info, frames).
    frames is a generator of (rows, seconds); every rows is the COMPLETE picture (blend and
    dispose methods applied, transparency blended with 'background'); flat=True gives flat
    bytes when the C engine is available. The canvas starts transparent, like in browsers
    (the background colour stored in the file is ignored, as libwebp's animation decoder does).
    info["loops"]: None = play once, 0 = forever, n = repeat n more times (as for GIF).
    """
    chunks = _webp_chunks(data)
    vp8x = next((p for k, p in chunks if k == b"VP8X"), None)
    if vp8x is None or len(vp8x) < 10:
        raise ValueError("Corrupt animated WebP (no VP8X chunk).")
    width = 1 + int.from_bytes(vp8x[4:7], "little")
    height = 1 + int.from_bytes(vp8x[7:10], "little")
    if width * height > 1 << 28:
        raise ValueError("The WebP canvas is too big.")
    anim = next((p for k, p in chunks if k == b"ANIM"), None)
    count = int.from_bytes(anim[4:6], "little") if anim and len(anim) >= 6 else 0
    info = {"loops": 0 if count == 0 else None if count == 1 else count - 1}
    parts = [p for k, p in chunks if k == b"ANMF"]
    if not parts:
        raise ValueError("No image found in the WebP file.")
    bg = tuple(background)
    use_flat = flat and _native() is not None

    def frames():
        canvas = bytearray(4 * width * height)  # RGBA, starts transparent
        prev = None  # rectangle of the previous frame when it must be cleared
        produced = 0
        try:
            for payload in parts:
                x, y, fw, fh, seconds, blend, dispose, inner = _webp_anmf(payload)
                if x + fw > width or y + fh > height:
                    raise ValueError("A WebP frame does not fit in the canvas.")
                if prev is not None:  # dispose of the previous frame to transparent
                    px, py, pw, ph = prev
                    for j in range(py, py + ph):
                        canvas[4 * (width * j + px):4 * (width * j + px + pw)] = bytes(4 * pw)
                fw2, fh2, rgba = _webp_picture(inner, None)
                if (fw2, fh2) != (fw, fh):
                    raise ValueError("A WebP frame does not match its declared size.")
                _webp_over(canvas, width, height, rgba, x, y, fw, fh, blend)
                prev = (x, y, fw, fh) if dispose else None
                out = _webp_flatten(canvas, width * height, bg)
                produced += 1
                yield (out if use_flat else _unflatten(out, width, height)), seconds
        except Exception as error:
            if produced == 0:
                if isinstance(error, ValueError):
                    raise
                raise ValueError("Corrupt or unsupported WebP.") from error
            return  # truncated file: keep the frames that were fine

    return width, height, info, frames()


# >>> 2e svg
# ---------------------------------------------------------------------------
# 2e. SVG (a useful subset), stdlib only
#     shapes, paths (every command, arcs included), transforms, viewBox/preserveAspectRatio, fill and stroke
#     (caps, joins, miter limit, dashes), opacity, groups, <use>, <defs>, CSS in <style> and style="",
#     linear and radial gradients. Not supported (ignored): text, images, patterns, clipping, masks, filters.
# ---------------------------------------------------------------------------

_SVG_COLORS = dict(item.split(":") for item in (
    "aliceblue:f0f8ff antiquewhite:faebd7 aqua:00ffff aquamarine:7fffd4 azure:f0ffff beige:f5f5dc bisque:ffe4c4 "
    "black:000000 blanchedalmond:ffebcd blue:0000ff blueviolet:8a2be2 brown:a52a2a burlywood:deb887 "
    "cadetblue:5f9ea0 chartreuse:7fff00 chocolate:d2691e coral:ff7f50 cornflowerblue:6495ed cornsilk:fff8dc "
    "crimson:dc143c cyan:00ffff darkblue:00008b darkcyan:008b8b darkgoldenrod:b8860b darkgray:a9a9a9 "
    "darkgreen:006400 darkgrey:a9a9a9 darkkhaki:bdb76b darkmagenta:8b008b darkolivegreen:556b2f "
    "darkorange:ff8c00 darkorchid:9932cc darkred:8b0000 darksalmon:e9967a darkseagreen:8fbc8f "
    "darkslateblue:483d8b darkslategray:2f4f4f darkslategrey:2f4f4f darkturquoise:00ced1 darkviolet:9400d3 "
    "deeppink:ff1493 deepskyblue:00bfff dimgray:696969 dimgrey:696969 dodgerblue:1e90ff firebrick:b22222 "
    "floralwhite:fffaf0 forestgreen:228b22 fuchsia:ff00ff gainsboro:dcdcdc ghostwhite:f8f8ff gold:ffd700 "
    "goldenrod:daa520 gray:808080 grey:808080 green:008000 greenyellow:adff2f honeydew:f0fff0 hotpink:ff69b4 "
    "indianred:cd5c5c indigo:4b0082 ivory:fffff0 khaki:f0e68c lavender:e6e6fa lavenderblush:fff0f5 "
    "lawngreen:7cfc00 lemonchiffon:fffacd lightblue:add8e6 lightcoral:f08080 lightcyan:e0ffff "
    "lightgoldenrodyellow:fafad2 lightgray:d3d3d3 lightgreen:90ee90 lightgrey:d3d3d3 lightpink:ffb6c1 "
    "lightsalmon:ffa07a lightseagreen:20b2aa lightskyblue:87cefa lightslategray:778899 lightslategrey:778899 "
    "lightsteelblue:b0c4de lightyellow:ffffe0 lime:00ff00 limegreen:32cd32 linen:faf0e6 magenta:ff00ff "
    "maroon:800000 mediumaquamarine:66cdaa mediumblue:0000cd mediumorchid:ba55d3 mediumpurple:9370db "
    "mediumseagreen:3cb371 mediumslateblue:7b68ee mediumspringgreen:00fa9a mediumturquoise:48d1cc "
    "mediumvioletred:c71585 midnightblue:191970 mintcream:f5fffa mistyrose:ffe4e1 moccasin:ffe4b5 "
    "navajowhite:ffdead navy:000080 oldlace:fdf5e6 olive:808000 olivedrab:6b8e23 orange:ffa500 "
    "orangered:ff4500 orchid:da70d6 palegoldenrod:eee8aa palegreen:98fb98 paleturquoise:afeeee "
    "palevioletred:db7093 papayawhip:ffefd5 peachpuff:ffdab9 peru:cd853f pink:ffc0cb plum:dda0dd "
    "powderblue:b0e0e6 purple:800080 rebeccapurple:663399 red:ff0000 rosybrown:bc8f8f royalblue:4169e1 "
    "saddlebrown:8b4513 salmon:fa8072 sandybrown:f4a460 seagreen:2e8b57 seashell:fff5ee sienna:a0522d "
    "silver:c0c0c0 skyblue:87ceeb slateblue:6a5acd slategray:708090 slategrey:708090 snow:fffafa "
    "springgreen:00ff7f steelblue:4682b4 tan:d2b48c teal:008080 thistle:d8bfd8 tomato:ff6347 "
    "turquoise:40e0d0 violet:ee82ee wheat:f5deb3 white:ffffff whitesmoke:f5f5f5 yellow:ffff00 "
    "yellowgreen:9acd32").split())

_SVG_NUM = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")
_SVG_UNITS = {"": 1.0, "px": 1.0, "pt": 4 / 3, "pc": 16.0, "mm": 96 / 25.4, "cm": 96 / 2.54, "in": 96.0,
              "em": 16.0, "ex": 8.0}
_SVG_INHERITED = ("fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-linecap",
                  "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "color",
                  "visibility")
_SVG_OWN = ("opacity", "display", "stop-color", "stop-opacity")
_SVG_DEFAULTS = {"fill": "black", "fill-opacity": "1", "fill-rule": "nonzero", "stroke": "none",
                 "stroke-width": "1", "stroke-opacity": "1", "stroke-linecap": "butt", "stroke-linejoin": "miter",
                 "stroke-miterlimit": "4", "stroke-dasharray": "none", "stroke-dashoffset": "0", "color": "black",
                 "visibility": "visible"}
_SVG_MAX_SIDE = 1600
_SVG_DEFAULT_SIDE = 512


def _svg_number(text, default=0.0):
    m = _SVG_NUM.match(text.strip()) if text else None
    return float(m.group()) if m else default


def _svg_length(text, ref=0.0, default=0.0):
    """A length with optional unit ('12', '3.5mm', '50%') in user units; ref = what 100% means."""
    if text is None:
        return default
    text = text.strip()
    m = _SVG_NUM.match(text)
    if not m:
        return default
    unit = text[m.end():].strip().lower()
    value = float(m.group())
    if unit == "%":
        return value * ref / 100
    return value * _SVG_UNITS.get(unit, 1.0)


def _svg_color(text, current=(0.0, 0.0, 0.0)):
    """CSS colour -> (r, g, b, a) floats 0..1, or None when it is not a colour."""
    t = text.strip().lower()
    if t in ("currentcolor", "inherit"):
        return current + (1.0,)
    if t == "transparent":
        return (0.0, 0.0, 0.0, 0.0)
    if t in _SVG_COLORS:
        t = "#" + _SVG_COLORS[t]
    if t.startswith("#"):
        h = t[1:]
        try:
            if len(h) in (3, 4):
                h = "".join(c * 2 for c in h)
            if len(h) == 6:
                h += "ff"
            if len(h) == 8:
                return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4, 6))
        except ValueError:
            pass
        return None
    m = re.match(r"(rgba?|hsla?)\(([^)]*)\)$", t)
    if not m:
        return None
    parts = [p for p in re.split(r"[\s,/]+", m.group(2).strip()) if p]
    if len(parts) < 3:
        return None
    try:
        alpha = 1.0
        if len(parts) > 3:
            alpha = float(parts[3][:-1]) / 100 if parts[3].endswith("%") else float(parts[3])
        if m.group(1).startswith("rgb"):
            rgb = [min(1.0, max(0.0, float(p[:-1]) / 100 if p.endswith("%") else float(p) / 255)) for p in parts[:3]]
        else:
            hue = (float(parts[0].rstrip("deg")) % 360) / 360
            sat = min(1.0, max(0.0, float(parts[1].rstrip("%")) / 100))
            lig = min(1.0, max(0.0, float(parts[2].rstrip("%")) / 100))
            q = lig * (1 + sat) if lig < 0.5 else lig + sat - lig * sat
            p = 2 * lig - q

            def channel(tc):
                tc %= 1
                if tc < 1 / 6:
                    return p + (q - p) * 6 * tc
                if tc < 1 / 2:
                    return q
                if tc < 2 / 3:
                    return p + (q - p) * (2 / 3 - tc) * 6
                return p
            rgb = [channel(hue + 1 / 3), channel(hue), channel(hue - 1 / 3)]
        return (rgb[0], rgb[1], rgb[2], min(1.0, max(0.0, alpha)))
    except ValueError:
        return None


# -- matrices: (a, b, c, d, e, f), x' = a x + c y + e, y' = b x + d y + f ---------------------------------------
_SVG_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _svg_mul(m, n):
    """m applied after n."""
    return (m[0] * n[0] + m[2] * n[1], m[1] * n[0] + m[3] * n[1],
            m[0] * n[2] + m[2] * n[3], m[1] * n[2] + m[3] * n[3],
            m[0] * n[4] + m[2] * n[5] + m[4], m[1] * n[4] + m[3] * n[5] + m[5])


def _svg_invert(m):
    det = m[0] * m[3] - m[1] * m[2]
    if abs(det) < 1e-12:
        return None
    a, b, c, d = m[3] / det, -m[1] / det, -m[2] / det, m[0] / det
    return (a, b, c, d, -(a * m[4] + c * m[5]), -(b * m[4] + d * m[5]))


def _svg_transform(text):
    """The value of a transform attribute -> matrix."""
    m = _SVG_IDENTITY
    for name, args in re.findall(r"([a-zA-Z]+)\s*\(([^)]*)\)", text or ""):
        v = [float(x) for x in _SVG_NUM.findall(args)]
        name = name.lower()
        if name == "matrix" and len(v) == 6:
            t = tuple(v)
        elif name == "translate" and v:
            t = (1, 0, 0, 1, v[0], v[1] if len(v) > 1 else 0.0)
        elif name == "scale" and v:
            t = (v[0], 0, 0, v[1] if len(v) > 1 else v[0], 0, 0)
        elif name == "rotate" and v:
            a = math.radians(v[0])
            c, s = math.cos(a), math.sin(a)
            t = (c, s, -s, c, 0, 0)
            if len(v) >= 3:
                t = _svg_mul(_svg_mul((1, 0, 0, 1, v[1], v[2]), t), (1, 0, 0, 1, -v[1], -v[2]))
        elif name == "skewx" and v:
            t = (1, 0, math.tan(math.radians(v[0])), 1, 0, 0)
        elif name == "skewy" and v:
            t = (1, math.tan(math.radians(v[0])), 0, 1, 0, 0)
        else:
            continue
        m = _svg_mul(m, t)
    return m


# -- paths ---------------------------------------------------------------------------------------------------------
_SVG_ARGS = {"m": 2, "l": 2, "h": 1, "v": 1, "c": 6, "s": 4, "q": 4, "t": 2, "a": 7, "z": 0}


def _svg_path_commands(d):
    """Path data -> list of (command letter, [numbers]) with every repeated set of arguments split out.
    On an error the commands read so far are kept (that is how browsers draw a damaged path)."""
    out = []
    try:
        _svg_path_read(d, out)
    except ValueError:
        pass
    return out


def _svg_path_read(d, out):
    pos, size = 0, len(d)
    cmd = None
    while True:
        while pos < size and (d[pos] in " \t\r\n," or d[pos] == "\x0c"):
            pos += 1
        if pos >= size:
            break
        ch = d[pos]
        if ch.isalpha():
            if ch.lower() not in _SVG_ARGS:
                raise ValueError("Bad SVG path data.")
            cmd = ch
            pos += 1
            if cmd in "zZ":
                out.append((cmd, []))
                cmd = None
                continue
        elif cmd is None:
            raise ValueError("Bad SVG path data.")
        n = _SVG_ARGS[cmd.lower()]
        args = []
        for k in range(n):
            while pos < size and (d[pos] in " \t\r\n," or d[pos] == "\x0c"):
                pos += 1
            if cmd.lower() == "a" and k in (3, 4):  # arc flags are one character, no separator needed
                if pos < size and d[pos] in "01":
                    args.append(float(d[pos]))
                    pos += 1
                    continue
                raise ValueError("Bad SVG path data.")
            m = _SVG_NUM.match(d, pos)
            if not m:
                raise ValueError("Bad SVG path data.")
            args.append(float(m.group()))
            pos = m.end()
        out.append((cmd, args))
        if cmd == "M":
            cmd = "L"
        elif cmd == "m":
            cmd = "l"
    return out


def _svg_arc(x0, y0, rx, ry, phi, large, sweep, x1, y1, steps_per_radian):
    """Points of an elliptical arc (endpoint parametrisation, SVG implementation notes F.6), without the start."""
    if (x0, y0) == (x1, y1):
        return []
    rx, ry = abs(rx), abs(ry)
    if rx < 1e-12 or ry < 1e-12:
        return [(x1, y1)]
    cp, sp = math.cos(phi), math.sin(phi)
    dx, dy = (x0 - x1) / 2, (y0 - y1) / 2
    x1p, y1p = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1:
        s = math.sqrt(lam)
        rx, ry = rx * s, ry * s
    num = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    coef = math.sqrt(max(0.0, num / den)) if den else 0.0
    if large == sweep:
        coef = -coef
    cxp, cyp = coef * rx * y1p / ry, -coef * ry * x1p / rx
    cx, cy = cp * cxp - sp * cyp + (x0 + x1) / 2, sp * cxp + cp * cyp + (y0 + y1) / 2

    def angle(ux, uy, vx, vy):
        a = math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)
        return a
    t1 = angle(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    dt = angle((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    n = max(2, min(400, int(math.ceil(abs(dt) * steps_per_radian * max(rx, ry) ** 0.5 / 2)) + 1))
    pts = []
    for i in range(1, n + 1):
        t = t1 + dt * i / n
        ct, st = math.cos(t), math.sin(t)
        pts.append((cp * rx * ct - sp * ry * st + cx, sp * rx * ct + cp * ry * st + cy))
    pts[-1] = (x1, y1)
    return pts


def _svg_subpaths(d, scale=1.0):
    """Path data -> [(points, closed)] in user units. Curves are flattened; 'scale' (device pixels per user
    unit) decides how finely."""
    subpaths, pts, closed = [], [], False
    x = y = sx = sy = 0.0
    last_c = last_q = None  # previous control point (for S and T)
    prev = ""
    steps = 3.0 * max(scale, 1e-6) ** 0.5

    def flush():
        nonlocal pts
        if pts:
            subpaths.append((pts, False))
        pts = []

    def curve_steps(*points):
        length = sum(math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
                     for i in range(len(points) - 1)) * max(scale, 1e-6)
        return max(2, min(200, int(math.sqrt(length) * 1.3) + 1))

    for cmd, a in _svg_path_commands(d):
        rel = cmd.islower()
        c = cmd.lower()
        if c == "m":
            flush()
            x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
            sx, sy = x, y
            pts = [(x, y)]
            last_c = last_q = None
        elif c == "z":
            if pts:
                subpaths.append((pts, True))
                pts = []
            x, y = sx, sy
            last_c = last_q = None
        else:
            if not pts:  # a drawing command right after Z starts a new subpath at the old start point
                pts = [(x, y)]
            if c == "l":
                x, y = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                pts.append((x, y))
                last_c = last_q = None
            elif c == "h":
                x = x + a[0] if rel else a[0]
                pts.append((x, y))
                last_c = last_q = None
            elif c == "v":
                y = y + a[0] if rel else a[0]
                pts.append((x, y))
                last_c = last_q = None
            elif c in "cs":
                if c == "c":
                    p1 = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                    p2 = (x + a[2], y + a[3]) if rel else (a[2], a[3])
                    p3 = (x + a[4], y + a[5]) if rel else (a[4], a[5])
                else:
                    p1 = (2 * x - last_c[0], 2 * y - last_c[1]) if last_c else (x, y)
                    p2 = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                    p3 = (x + a[2], y + a[3]) if rel else (a[2], a[3])
                n = curve_steps((x, y), p1, p2, p3)
                for i in range(1, n + 1):
                    t = i / n
                    u = 1 - t
                    pts.append((u * u * u * x + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t * t * t * p3[0],
                                u * u * u * y + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t * t * t * p3[1]))
                x, y = p3
                last_c, last_q = p2, None
            elif c in "qt":
                if c == "q":
                    p1 = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                    p2 = (x + a[2], y + a[3]) if rel else (a[2], a[3])
                else:
                    p1 = (2 * x - last_q[0], 2 * y - last_q[1]) if last_q else (x, y)
                    p2 = (x + a[0], y + a[1]) if rel else (a[0], a[1])
                n = curve_steps((x, y), p1, p2)
                for i in range(1, n + 1):
                    t = i / n
                    u = 1 - t
                    pts.append((u * u * x + 2 * u * t * p1[0] + t * t * p2[0],
                                u * u * y + 2 * u * t * p1[1] + t * t * p2[1]))
                x, y = p2
                last_q, last_c = p1, None
            elif c == "a":
                ex, ey = (x + a[5], y + a[6]) if rel else (a[5], a[6])
                pts.extend(_svg_arc(x, y, a[0], a[1], math.radians(a[2]), a[3] != 0, a[4] != 0, ex, ey, steps))
                x, y = ex, ey
                last_c = last_q = None
    flush()
    return subpaths


def _svg_shape_subpaths(tag, get, ref_w, ref_h, scale):
    """Geometry of a basic shape element: [(points, closed)] in user units, or None."""
    def L(name, ref, default=0.0):
        return _svg_length(get(name), ref, default)
    if tag == "path":
        return _svg_subpaths(get("d") or "", scale)
    if tag == "rect":
        x, y, w, h = L("x", ref_w), L("y", ref_h), L("width", ref_w), L("height", ref_h)
        if w <= 0 or h <= 0:
            return []
        rx, ry = get("rx"), get("ry")
        rx = _svg_length(rx, ref_w, -1) if rx is not None else -1
        ry = _svg_length(ry, ref_h, -1) if ry is not None else -1
        if rx < 0 and ry < 0:
            rx = ry = 0.0
        elif rx < 0:
            rx = ry
        elif ry < 0:
            ry = rx
        rx, ry = min(rx, w / 2), min(ry, h / 2)
        if rx <= 0 or ry <= 0:
            return [([(x, y), (x + w, y), (x + w, y + h), (x, y + h)], True)]
        d = ("M%g,%g H%g A%g,%g 0 0 1 %g,%g V%g A%g,%g 0 0 1 %g,%g H%g A%g,%g 0 0 1 %g,%g V%g A%g,%g 0 0 1 %g,%g Z"
             % (x + rx, y, x + w - rx, rx, ry, x + w, y + ry, y + h - ry, rx, ry, x + w - rx, y + h, x + rx,
                rx, ry, x, y + h - ry, y + ry, rx, ry, x + rx, y))
        return _svg_subpaths(d, scale)
    if tag in ("circle", "ellipse"):
        cx, cy = L("cx", ref_w), L("cy", ref_h)
        if tag == "circle":
            rx = ry = L("r", math.hypot(ref_w, ref_h) / math.sqrt(2))
        else:
            rx, ry = L("rx", ref_w), L("ry", ref_h)
        if rx <= 0 or ry <= 0:
            return []
        d = "M%g,%g A%g,%g 0 1 1 %g,%g A%g,%g 0 1 1 %g,%g Z" % (cx + rx, cy, rx, ry, cx - rx, cy, rx, ry, cx + rx, cy)
        return _svg_subpaths(d, scale)
    if tag == "line":
        return [([(L("x1", ref_w), L("y1", ref_h)), (L("x2", ref_w), L("y2", ref_h))], False)]
    if tag in ("polyline", "polygon"):
        v = [float(n) for n in _SVG_NUM.findall(get("points") or "")]
        pts = list(zip(v[0::2], v[1::2]))
        return [(pts, tag == "polygon")] if len(pts) >= 2 else []
    return None


# -- stroking: every piece is a simple polygon, all with the same orientation, filled with the non-zero rule --------
def _svg_circle(cx, cy, r, n):
    return [(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]


def _svg_dash(points, closed, pattern, offset):
    """Cut a polyline into dashes: list of open polylines."""
    if closed:
        points = points + [points[0]]
    total = sum(pattern)
    if total <= 0:
        return [points]
    offset %= total
    idx, on = 0, True
    left = pattern[0]
    while offset > 0:
        if offset >= left:
            offset -= left
            idx = (idx + 1) % len(pattern)
            left = pattern[idx]
            on = not on
        else:
            left -= offset
            offset = 0
    out, cur = [], ([points[0]] if on else None)
    for i in range(len(points) - 1):
        p, q = points[i], points[i + 1]
        seg = math.hypot(q[0] - p[0], q[1] - p[1])
        if seg == 0:
            continue
        pos = 0.0
        while seg - pos > left:
            pos += left
            t = pos / seg
            pt = (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
            if on:
                cur.append(pt)
                out.append(cur)
                cur = None
            else:
                cur = [pt]
            on = not on
            idx = (idx + 1) % len(pattern)
            left = pattern[idx]
        left -= seg - pos
        if on:
            cur.append(q)
    if on and cur and len(cur) > 1:
        out.append(cur)
    return out


def _svg_stroke_polygons(subpaths, width, cap, join, miter_limit, pattern, offset, scale):
    """Outline polygons (user units) of the stroke of the given subpaths."""
    hw = width / 2
    circle_n = max(8, min(72, int(2 * math.pi * hw * scale / 2.5)))
    polys = []
    lines = []
    for pts, closed in subpaths:
        clean = [pts[0]]
        for p in pts[1:]:
            if math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1e-9:
                clean.append(p)
        if closed and len(clean) > 1 and math.hypot(clean[0][0] - clean[-1][0], clean[0][1] - clean[-1][1]) <= 1e-9:
            clean.pop()
        if len(clean) == 1:  # a point: only round / square caps draw something
            if cap == "round":
                polys.append(_svg_circle(clean[0][0], clean[0][1], hw, circle_n))
            elif cap == "square":
                x, y = clean[0]
                polys.append([(x - hw, y - hw), (x + hw, y - hw), (x + hw, y + hw), (x - hw, y + hw)])
            continue
        if pattern:
            for dash in _svg_dash(clean, closed, pattern, offset):
                lines.append((dash, False))
        else:
            lines.append((clean, closed and len(clean) > 2))
    for pts, closed in lines:
        n = len(pts)
        segs = []
        for i in range(n if closed else n - 1):
            p, q = pts[i], pts[(i + 1) % n]
            length = math.hypot(q[0] - p[0], q[1] - p[1])
            if length <= 1e-12:
                continue
            d = ((q[0] - p[0]) / length, (q[1] - p[1]) / length)
            segs.append((p, q, d, (-d[1], d[0])))
        if not segs:
            continue
        for p, q, d, nn in segs:
            polys.append([(p[0] + nn[0] * hw, p[1] + nn[1] * hw), (q[0] + nn[0] * hw, q[1] + nn[1] * hw),
                          (q[0] - nn[0] * hw, q[1] - nn[1] * hw), (p[0] - nn[0] * hw, p[1] - nn[1] * hw)])
        # joins
        pairs = [(segs[i], segs[i + 1]) for i in range(len(segs) - 1)]
        if closed and len(segs) > 1:
            pairs.append((segs[-1], segs[0]))
        for (p0, q0, d0, n0), (p1, q1, d1, n1) in pairs:
            cross = d0[0] * d1[1] - d0[1] * d1[0]
            dot = d0[0] * d1[0] + d0[1] * d1[1]
            if abs(cross) < 1e-9 and dot > 0:
                continue
            x, y = q0
            if join == "round":
                polys.append(_svg_circle(x, y, hw, circle_n))
                continue
            s = -1.0 if cross > 0 else 1.0
            a = (x + s * n0[0] * hw, y + s * n0[1] * hw)
            b = (x + s * n1[0] * hw, y + s * n1[1] * hw)
            ratio = 1 / math.sqrt(max((1 + dot) / 2, 1e-12))
            if join in ("miter", "miter-clip", "arcs") and ratio <= miter_limit and 1 + dot > 1e-9:
                k = s * hw / (1 + dot)
                polys.append([(x, y), a, (x + (n0[0] + n1[0]) * k, y + (n0[1] + n1[1]) * k), b])
            else:
                polys.append([(x, y), a, b])
        # caps
        if not closed:
            for (x, y), d, nn in ((segs[0][0], (-segs[0][2][0], -segs[0][2][1]), segs[0][3]),
                                  (segs[-1][1], segs[-1][2], segs[-1][3])):
                if cap == "round":
                    polys.append(_svg_circle(x, y, hw, circle_n))
                elif cap == "square":
                    polys.append([(x + nn[0] * hw, y + nn[1] * hw), (x + nn[0] * hw + d[0] * hw, y + nn[1] * hw + d[1] * hw),
                                  (x - nn[0] * hw + d[0] * hw, y - nn[1] * hw + d[1] * hw), (x - nn[0] * hw, y - nn[1] * hw)])
    return polys


# -- the rasteriser (pure Python version; imgterm_core.c has the same algorithm as svg_fill) --------------------
_SVG_SS = 4  # sub-scanlines per pixel row; the horizontal coverage of every span is exact


def _svg_paint_pixel(canvas, o, cov, paint, x, y):
    """Blend one pixel (premultiplied float canvas). paint = (kind, color, gradient, lut, opacity)."""
    kind, color, grad, lut, opacity = paint
    if kind == 0:
        r, g, b, a = color
    else:
        t = _svg_gradient_t(kind, grad, x + 0.5, y + 0.5)
        k = 4 * int(t * 255 + 0.5)
        r, g, b, a = lut[k], lut[k + 1], lut[k + 2], lut[k + 3]
    a *= opacity * cov
    if a <= 0:
        return
    inv = 1 - a
    canvas[o] = r * a + canvas[o] * inv
    canvas[o + 1] = g * a + canvas[o + 1] * inv
    canvas[o + 2] = b * a + canvas[o + 2] * inv
    canvas[o + 3] = a + canvas[o + 3] * inv


def _svg_gradient_t(kind, g, px, py):
    """Position 0..1 along the gradient for the device pixel centre (px, py). g = 6 inverse matrix numbers,
    5 shape numbers, spread (0 pad, 1 reflect, 2 repeat)."""
    x = g[0] * px + g[2] * py + g[4]
    y = g[1] * px + g[3] * py + g[5]
    if kind == 1:
        dx, dy = g[8] - g[6], g[9] - g[7]
        den = dx * dx + dy * dy
        t = ((x - g[6]) * dx + (y - g[7]) * dy) / den if den > 0 else 0.0
    else:
        cx, cy, r, fx, fy = g[6], g[7], g[8], g[9], g[10]
        ddx, ddy = x - fx, y - fy
        cdx, cdy = cx - fx, cy - fy
        a = cdx * cdx + cdy * cdy - r * r
        b = ddx * cdx + ddy * cdy
        c = ddx * ddx + ddy * ddy
        if abs(a) < 1e-12:
            t = c / (2 * b) if b != 0 else 0.0
        else:
            disc = b * b - a * c
            if disc < 0:
                disc = 0.0
            root = math.sqrt(disc)
            t1, t2 = (b + root) / a, (b - root) / a
            t = max(t1, t2)
            if t < 0:
                t = min(t1, t2) if min(t1, t2) >= 0 else 0.0
    spread = int(g[11])
    if spread == 1:
        t = abs(((t % 2) + 2) % 2)
        t = 2 - t if t > 1 else t
    elif spread == 2:
        t = t - math.floor(t)
    if t < 0:
        t = 0.0
    elif t > 1:
        t = 1.0
    return t


def _svg_fill_py(canvas, w, h, polys, rule, paint):
    edges = []  # (ymin, ymax, x at ymin, dx/dy, winding)
    miny, maxy = h, 0.0
    for poly in polys:
        n = len(poly)
        for i in range(n):
            x0, y0 = poly[i]
            x1, y1 = poly[(i + 1) % n]
            if y0 == y1:
                continue
            slope = (x1 - x0) / (y1 - y0)
            if not math.isfinite(slope):
                continue
            if y0 < y1:
                edges.append((y0, y1, x0, slope, 1))
            else:
                edges.append((y1, y0, x1, slope, -1))
    if not edges:
        return
    edges.sort()
    row0 = max(0, int(math.floor(edges[0][0])))
    row1 = min(h - 1, int(math.ceil(max(e[1] for e in edges))))
    SS = _SVG_SS
    nxt, active = 0, []
    count = len(edges)
    for row in range(row0, row1 + 1):
        cov = [0.0] * (w + 2)
        diff = [0.0] * (w + 2)
        touched = False
        lo, hi = w, -1
        for k in range(SS):
            ys = row + (k + 0.5) / SS
            while nxt < count and edges[nxt][0] <= ys:
                active.append(edges[nxt])
                nxt += 1
            active = [e for e in active if e[1] > ys]
            if not active:
                continue
            xs = sorted((e[2] + (ys - e[0]) * e[3], e[4]) for e in active)
            wind = 0
            for i in range(len(xs) - 1):
                wind += xs[i][1]
                if (wind & 1) if rule else wind != 0:
                    xa, xb = xs[i][0], xs[i + 1][0]
                    if xa < 0:
                        xa = 0.0
                    if xb > w:
                        xb = float(w)
                    if xb <= xa:
                        continue
                    i0, i1 = int(xa), int(xb)
                    if i0 == i1:
                        cov[i0] += xb - xa
                    else:
                        cov[i0] += i0 + 1 - xa
                        cov[i1] += xb - i1
                        diff[i0 + 1] += 1.0
                        diff[i1] -= 1.0
                    touched = True
                    if i0 < lo:
                        lo = i0
                    if i1 > hi:
                        hi = i1
        if not touched:
            continue
        run = 0.0
        base = row * w * 4
        for x in range(lo, min(hi, w - 1) + 1):
            run += diff[x]
            c = (cov[x] + run) / SS
            if c > 1.0:
                c = 1.0
            if c > 0.0:
                _svg_paint_pixel(canvas, base + 4 * x, c, paint, x, row)


def _svg_fill(canvas, w, h, polys, rule, paint):
    """Fill polygons (device coordinates) on the premultiplied RGBA float canvas (array('f'))."""
    polys = [p for p in polys if len(p) >= 3 and all(math.isfinite(x) and math.isfinite(y) for x, y in p)]
    if not polys:
        return
    lib = _native()
    if lib is not None:
        import ctypes
        flat = array("d")
        counts = array("i")
        for poly in polys:
            counts.append(len(poly))
            for x, y in poly:
                flat.append(x)
                flat.append(y)
        kind, color, grad, lut, opacity = paint
        c_canvas = (ctypes.c_float * len(canvas)).from_buffer(canvas)
        col = array("f", color if kind == 0 else (0.0, 0.0, 0.0, 0.0))
        g = array("d", grad if kind else [0.0] * 12)
        lt = array("f", lut if kind else [0.0] * 4)
        if lib.svg_fill(c_canvas, w, h, flat.buffer_info()[0], counts.buffer_info()[0], len(counts), 1 if rule else 0,
                        kind, col.buffer_info()[0], g.buffer_info()[0], lt.buffer_info()[0], opacity) == 0:
            return
    _svg_fill_py(canvas, w, h, polys, rule, paint)


def _svg_layer_over(dst, src, opacity):
    """Composite the layer src (premultiplied) onto dst with the given opacity."""
    lib = _native()
    if lib is not None:
        import ctypes
        a = (ctypes.c_float * len(dst)).from_buffer(dst)
        b = (ctypes.c_float * len(src)).from_buffer(src)
        if lib.svg_layer(a, b, len(dst) // 4, opacity) == 0:
            return
    for i in range(0, len(dst), 4):
        sa = src[i + 3]
        if sa <= 0:
            continue
        inv = 1 - sa * opacity
        dst[i] = src[i] * opacity + dst[i] * inv
        dst[i + 1] = src[i + 1] * opacity + dst[i + 1] * inv
        dst[i + 2] = src[i + 2] * opacity + dst[i + 2] * inv
        dst[i + 3] = sa * opacity + dst[i + 3] * inv


def _svg_finish(canvas, count, background):
    """Premultiplied float canvas -> flat RGB bytes over 'background'."""
    out, ptr = _out_buffer(count * 3)
    lib = _native()
    if lib is not None:
        import ctypes
        c = (ctypes.c_float * len(canvas)).from_buffer(canvas)
        if lib.svg_finish(c, count, background[0], background[1], background[2], ptr) == 0:
            return bytes(out)
    result = bytearray(count * 3)
    br, bg, bb = background
    for i in range(count):
        inv = 1 - canvas[4 * i + 3]
        for k, bgc in enumerate((br, bg, bb)):
            v = int((canvas[4 * i + k] * 255 + bgc * inv) + 0.5)
            result[3 * i + k] = 0 if v < 0 else 255 if v > 255 else v
    return bytes(result)


# -- the document --------------------------------------------------------------------------------------------------
def _svg_css(text):
    """Very small CSS reader: [(specificity, order, selector parts, {property: value})]."""
    rules = []
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    for order, (sel, body) in enumerate(re.findall(r"([^{}@]+)\{([^{}]*)\}", text)):
        decl = {}
        for item in body.split(";"):
            if ":" in item:
                k, v = item.split(":", 1)
                decl[k.strip().lower()] = v.strip().replace("!important", "").strip()
        for one in sel.split(","):
            one = one.strip()
            m = re.fullmatch(r"([a-zA-Z0-9_-]*)((?:[.#][\w-]+)*)", one)
            if not m or not one:
                continue  # descendant / attribute / pseudo selectors are not supported
            tag = m.group(1)
            classes = re.findall(r"\.([\w-]+)", m.group(2))
            ids = re.findall(r"#([\w-]+)", m.group(2))
            spec = 100 * len(ids) + 10 * len(classes) + (1 if tag and tag != "*" else 0)
            rules.append((spec, order, (tag, classes, ids), decl))
    rules.sort(key=lambda r: (r[0], r[1]))
    return rules


class _SvgDoc:
    def __init__(self, data, background):
        if b"<!ENTITY" in data:
            raise ValueError("SVG files with entity declarations are not supported.")
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(data)
        except Exception as error:
            raise ValueError("Corrupt SVG file.") from error
        self.root = root
        if self.tag(root) != "svg":
            raise ValueError("The file is not a valid SVG.")
        self.by_id = {}
        css = []
        for el in root.iter():
            if "id" in el.attrib:
                self.by_id.setdefault(el.attrib["id"], el)
            if self.tag(el) == "style" and (el.text or "").strip():
                css.append(el.text)
        self.rules = _svg_css("\n".join(css))
        # intrinsic size and the viewBox
        vb = [float(n) for n in _SVG_NUM.findall(root.get("viewBox") or "")]
        self.viewbox = tuple(vb) if len(vb) == 4 and vb[2] > 0 and vb[3] > 0 else None
        w_attr, h_attr = root.get("width"), root.get("height")
        if self.viewbox:
            vw, vh = self.viewbox[2], self.viewbox[3]
            w = _svg_length(w_attr, vw, vw) if w_attr and not w_attr.strip().endswith("%") else None
            h = _svg_length(h_attr, vh, vh) if h_attr and not h_attr.strip().endswith("%") else None
            if w is None and h is None:
                w, h = vw, vh
            elif w is None:
                w = h * vw / vh
            elif h is None:
                h = w * vh / vw
        else:
            w = _svg_length(w_attr, 300, 300) if w_attr and not w_attr.strip().endswith("%") else 300.0
            h = _svg_length(h_attr, 150, 150) if h_attr and not h_attr.strip().endswith("%") else 150.0
        if not (w > 0 and h > 0) or w > 1e7 or h > 1e7:
            raise ValueError("Invalid SVG size.")
        self.width, self.height = w, h
        self.par = (root.get("preserveAspectRatio") or "xMidYMid meet").split()
        self.canvas = self.size = None
        self.scale = 1.0
        self.depth = 0
        self.background = background
        self.budget = 50000  # elements drawn: stops <use> bombs
        self.layers = 0  # nested opacity layers alive (each one is a whole canvas)

    @staticmethod
    def tag(el):
        t = el.tag
        return t.rsplit("}", 1)[-1] if isinstance(t, str) else ""

    # -- styles ------------------------------------------------------------------------------------------------
    def declared(self, el):
        """The property values an element sets itself: presentation attributes < CSS rules < style attribute."""
        d = {k: v for k, v in el.attrib.items() if k in _SVG_INHERITED or k in _SVG_OWN}
        tag = self.tag(el)
        classes = (el.get("class") or "").split()
        for _, _, (stag, sclasses, sids), decl in self.rules:
            if stag and stag != "*" and stag != tag:
                continue
            if any(c not in classes for c in sclasses):
                continue
            if sids and el.get("id") not in sids:
                continue
            d.update(decl)
        for item in (el.get("style") or "").split(";"):
            if ":" in item:
                k, v = item.split(":", 1)
                d[k.strip().lower()] = v.strip().replace("!important", "").strip()
        return d

    def style_for(self, el, parent):
        decl = self.declared(el)
        style = dict(parent)
        for k in _SVG_INHERITED:
            if k in decl and decl[k] != "inherit":
                style[k] = decl[k]
        return style, decl

    # -- paint servers -----------------------------------------------------------------------------------------
    def server(self, ref):
        m = re.match(r"url\(\s*['\"]?#([^'\")\s]+)['\"]?\s*\)\s*(.*)", ref.strip())
        if not m:
            return None, None
        return self.by_id.get(m.group(1)), m.group(2).strip() or None

    def gradient(self, el, style):
        """Resolve a gradient element: (kind, attribute getter, stops) following xlink:href."""
        chain, cur, seen = [], el, set()
        while cur is not None and id(cur) not in seen and self.tag(cur) in ("linearGradient", "radialGradient"):
            seen.add(id(cur))
            chain.append(cur)
            href = cur.get("{http://www.w3.org/1999/xlink}href") or cur.get("href")
            cur = self.by_id.get(href[1:]) if href and href.startswith("#") else None

        def attr(name, default=None):
            for c in chain:
                if name in c.attrib:
                    return c.attrib[name]
            return default
        stops = []
        for c in chain:
            for s in c:
                if self.tag(s) == "stop":
                    decl = self.declared(s)
                    off = decl.get("offset", s.get("offset", "0")).strip()
                    o = _svg_number(off, 0.0) / (100 if off.endswith("%") else 1)
                    col = _svg_color(decl.get("stop-color", "black"), (0.0, 0.0, 0.0)) or (0.0, 0.0, 0.0, 1.0)
                    op = _svg_number(decl.get("stop-opacity", "1"), 1.0)
                    stops.append((min(1.0, max(0.0, o)), col[:3] + (col[3] * min(1.0, max(0.0, op)),)))
            if stops:
                break
        return attr, stops

    def lut(self, stops):
        """256 straight RGBA entries."""
        out = []
        offs = []
        last = 0.0
        for o, c in stops:  # offsets never go backwards
            last = max(last, o)
            offs.append((last, c))
        for i in range(256):
            t = i / 255
            if t <= offs[0][0]:
                col = offs[0][1]
            elif t >= offs[-1][0]:
                col = offs[-1][1]
            else:
                col = offs[-1][1]
                for j in range(len(offs) - 1):
                    a, b = offs[j], offs[j + 1]
                    if a[0] <= t <= b[0]:
                        f = 0.0 if b[0] == a[0] else (t - a[0]) / (b[0] - a[0])
                        col = tuple(a[1][k] + (b[1][k] - a[1][k]) * f for k in range(4))
                        break
            out.extend(col)
        return out

    def make_paint(self, text, opacity, style, ctm, bbox):
        """paint text ('red', 'url(#g)', 'none'...) -> paint tuple or None."""
        text = (text or "none").strip()
        if text == "none":
            return None
        current = _svg_color(style.get("color", "black")) or (0.0, 0.0, 0.0, 1.0)
        if text.startswith("url("):
            el, fallback = self.server(text)
            if el is not None and self.tag(el) in ("linearGradient", "radialGradient"):
                return self.gradient_paint(el, opacity, style, ctm, bbox)
            if fallback:
                return self.make_paint(fallback, opacity, style, ctm, bbox)
            return None  # patterns and unknown servers
        col = _svg_color(text, current[:3])
        if col is None or col[3] * opacity <= 0:
            return None
        return (0, col, None, None, opacity)

    def gradient_paint(self, el, opacity, style, ctm, bbox):
        attr, stops = self.gradient(el, style)
        if not stops:
            return None
        if len(stops) == 1:
            c = stops[0][1]
            return (0, c, None, None, opacity) if c[3] * opacity > 0 else None
        kind = 1 if self.tag(el) == "linearGradient" else 2
        units = attr("gradientUnits", "objectBoundingBox")
        gt = _svg_transform(attr("gradientTransform"))
        vw, vh = (self.viewbox[2], self.viewbox[3]) if self.viewbox else (self.width, self.height)
        if units == "userSpaceOnUse":
            ref = (vw, vh)

            def L(name, default, axis):
                return _svg_length(attr(name), ref[axis] if axis < 2 else math.hypot(*ref) / math.sqrt(2), default)
            to_user = gt
            frac = False
        else:
            if bbox is None or bbox[2] <= 0 or bbox[3] <= 0:
                return None
            to_user = _svg_mul((bbox[2], 0, 0, bbox[3], bbox[0], bbox[1]), gt)
            ref = (1.0, 1.0)
            frac = True

        def L(name, default, axis):
            raw = attr(name)
            if raw is None:
                return default
            raw = raw.strip()
            if frac:
                return _svg_number(raw, default) / (100 if raw.endswith("%") else 1)
            base = ref[axis] if axis < 2 else math.hypot(*ref) / math.sqrt(2)
            return _svg_length(raw, base, default)
        if kind == 1:
            x1, y1 = L("x1", 0.0, 0), L("y1", 0.0, 1)
            x2 = L("x2", 1.0 if frac else vw, 0)
            y2 = L("y2", 0.0, 1)
            shape = (x1, y1, x2, y2, 0.0)
        else:
            cx, cy = L("cx", 0.5 if frac else vw / 2, 0), L("cy", 0.5 if frac else vh / 2, 1)
            r = L("r", 0.5 if frac else math.hypot(vw, vh) / math.sqrt(2) / 2, 2)
            fx, fy = L("fx", cx, 0), L("fy", cy, 1)
            if r <= 0:
                c = stops[-1][1]
                return (0, c, None, None, opacity)
            dist = math.hypot(fx - cx, fy - cy)
            if dist > r * 0.999:
                k = r * 0.999 / dist
                fx, fy = cx + (fx - cx) * k, cy + (fy - cy) * k
            shape = (cx, cy, r, fx, fy)
        inv = _svg_invert(_svg_mul(ctm, to_user))
        if inv is None:
            return None
        spread = {"pad": 0, "reflect": 1, "repeat": 2}.get(attr("spreadMethod", "pad"), 0)
        grad = list(inv) + list(shape) + [float(spread)]
        return (kind, None, grad, self.lut(stops), opacity)

    # -- drawing -----------------------------------------------------------------------------------------------
    def render(self, out_w, out_h):
        """Draw the document on a canvas of out_w x out_h pixels. Returns flat RGB bytes."""
        self.size = (out_w, out_h)
        self.canvas = array("f", bytes(16 * out_w * out_h))
        base = self.base_matrix(out_w, out_h)
        self.scale = math.sqrt(abs(base[0] * base[3] - base[1] * base[2])) or 1.0
        style = dict(_SVG_DEFAULTS)
        self.walk(self.root, base, style, True)
        return _svg_finish(self.canvas, out_w * out_h, self.background)

    def base_matrix(self, out_w, out_h):
        sx, sy = out_w / self.width, out_h / self.height
        if not self.viewbox:
            return (sx, 0.0, 0.0, sy, 0.0, 0.0)
        vx, vy, vw, vh = self.viewbox
        align = self.par[0] if self.par and self.par[0] != "defer" else "xMidYMid"
        if self.par and self.par[0] == "defer" and len(self.par) > 1:
            align = self.par[1]
        slice_ = "slice" in self.par
        if align == "none":
            kx, ky = out_w / vw, out_h / vh
            return (kx, 0.0, 0.0, ky, -vx * kx, -vy * ky)
        k = max(out_w / vw, out_h / vh) if slice_ else min(out_w / vw, out_h / vh)
        free_x, free_y = out_w - vw * k, out_h - vh * k
        ax = 0.0 if "xMin" in align else 1.0 if "xMax" in align else 0.5
        ay = 0.0 if "YMin" in align else 1.0 if "YMax" in align else 0.5
        return (k, 0.0, 0.0, k, free_x * ax - vx * k, free_y * ay - vy * k)

    def viewport(self):
        return (self.viewbox[2], self.viewbox[3]) if self.viewbox else (self.width, self.height)

    def walk(self, el, ctm, parent_style, is_root=False):
        self.budget -= 1
        if self.budget < 0 or self.depth > 24:
            return
        tag = self.tag(el)
        if tag in ("defs", "style", "title", "desc", "metadata", "linearGradient", "radialGradient", "pattern",
                   "clipPath", "mask", "filter", "marker", "symbol", "script", "text", "image", "foreignObject"):
            return
        style, decl = self.style_for(el, parent_style)
        if decl.get("display", "").strip() == "none":
            return
        if not is_root:
            local = _svg_transform(el.get("transform")) if tag != "svg" else _SVG_IDENTITY
            if "transform" in decl:
                local = _svg_transform(decl["transform"])
            ctm = _svg_mul(ctm, local)
        opacity = min(1.0, max(0.0, _svg_number(decl.get("opacity", "1"), 1.0)))
        if opacity <= 0:
            return
        vw, vh = self.viewport()
        if tag in ("g", "svg", "a", "switch") or tag == "use":
            if tag == "use":
                href = el.get("{http://www.w3.org/1999/xlink}href") or el.get("href") or ""
                target = self.by_id.get(href[1:]) if href.startswith("#") else None
                if target is None or target is el:
                    return
                shift = (1, 0, 0, 1, _svg_length(el.get("x"), vw), _svg_length(el.get("y"), vh))
                children = [(target, _svg_mul(ctm, shift))]
            else:
                if tag == "svg" and not is_root:
                    ctm = _svg_mul(ctm, (1, 0, 0, 1, _svg_length(el.get("x"), vw), _svg_length(el.get("y"), vh)))
                children = [(c, ctm) for c in el if isinstance(c.tag, str)]
            layered = opacity < 1 and self.layers < 4
            if layered:
                saved = self.canvas
                self.canvas = array("f", bytes(16 * self.size[0] * self.size[1]))
                self.layers += 1
            self.depth += 1
            try:
                for child, cctm in children:
                    self.walk(child, cctm, style)
            finally:
                self.depth -= 1
            if layered:
                layer, self.canvas = self.canvas, saved
                self.layers -= 1
                _svg_layer_over(self.canvas, layer, opacity)
            return
        shape = _svg_shape_subpaths(tag, el.get, vw, vh, self.scale_of(ctm))
        if shape is None or style.get("visibility", "visible") in ("hidden", "collapse"):
            return
        try:
            self.draw_with_opacity(shape, style, ctm, opacity)
        except (ArithmeticError, ValueError):
            return  # one broken element must not spoil the picture

    def draw_with_opacity(self, shape, style, ctm, opacity):
        if opacity < 1 and self.layers < 4:  # opacity applies to fill and stroke together: draw on a layer first
            saved = self.canvas
            self.canvas = array("f", bytes(16 * self.size[0] * self.size[1]))
            self.layers += 1
            try:
                self.draw_shape(shape, style, ctm, opacity)
            finally:
                layer, self.canvas = self.canvas, saved
                self.layers -= 1
            _svg_layer_over(self.canvas, layer, opacity)
        else:
            self.draw_shape(shape, style, ctm, opacity)


    def scale_of(self, ctm):
        return math.sqrt(abs(ctm[0] * ctm[3] - ctm[1] * ctm[2])) or 1e-9

    def draw_shape(self, subpaths, style, ctm, opacity):
        subpaths = [(p, c) for p, c in subpaths if p]
        if not subpaths:
            return
        w, h = self.size
        xs = [x for p, _ in subpaths for x, _ in p]
        ys = [y for p, _ in subpaths for _, y in p]
        bbox = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))

        def device(points):
            return [(ctm[0] * x + ctm[2] * y + ctm[4], ctm[1] * x + ctm[3] * y + ctm[5]) for x, y in points]
        fill_opacity = min(1.0, max(0.0, _svg_number(style["fill-opacity"], 1.0)))
        paint = self.make_paint(style["fill"], fill_opacity, style, ctm, bbox)
        if paint is not None:
            polys = [device(p) for p, _ in subpaths if len(p) >= 3]
            _svg_fill(self.canvas, w, h, polys, 1 if style["fill-rule"] == "evenodd" else 0, paint)
        sw = _svg_length(style["stroke-width"], math.hypot(*self.viewport()) / math.sqrt(2), 1.0)
        stroke = (style["stroke"] or "none").strip()
        if stroke != "none" and sw > 0:
            stroke_opacity = min(1.0, max(0.0, _svg_number(style["stroke-opacity"], 1.0)))
            spaint = self.make_paint(stroke, stroke_opacity, style, ctm, bbox)
            if spaint is not None:
                pattern = None
                dash = style["stroke-dasharray"].strip()
                if dash and dash != "none":
                    vals = [max(0.0, _svg_length(v, 0.0, 0.0)) for v in re.split(r"[\s,]+", dash) if v]
                    if vals and sum(vals) > 0:
                        pattern = vals * 2 if len(vals) % 2 else vals
                scale = self.scale_of(ctm)
                polys = _svg_stroke_polygons(
                    subpaths, sw, style["stroke-linecap"], style["stroke-linejoin"],
                    max(1.0, _svg_number(style["stroke-miterlimit"], 4.0)), pattern,
                    _svg_length(style["stroke-dashoffset"], 0.0, 0.0), scale)
                out = []
                for poly in polys:
                    dp = device(poly)
                    area = sum(dp[i][0] * dp[(i + 1) % len(dp)][1] - dp[(i + 1) % len(dp)][0] * dp[i][1]
                               for i in range(len(dp)))
                    if area < 0:
                        dp.reverse()
                    out.append(dp)
                _svg_fill(self.canvas, w, h, out, 0, spaint)


def _svg_output_size(doc, box):
    """Pixel size to draw at: fills the target box when there is one, else about _SVG_DEFAULT_SIDE on the long side."""
    if box and box[0] > 0 and box[1] > 0:
        k = min(box[0] / doc.width, box[1] / doc.height)
    else:
        k = _SVG_DEFAULT_SIDE / max(doc.width, doc.height)
    w, h = doc.width * k, doc.height * k
    if max(w, h) > _SVG_MAX_SIDE:
        s = _SVG_MAX_SIDE / max(w, h)
        w, h = w * s, h * s
    return max(1, int(round(w))), max(1, int(round(h)))


def _decode_svg(data, background=(0, 0, 0), box=None, flat=False):
    """SVG bytes -> (width, height, rows), like _decode_png. Vector: it is drawn at the size it will be shown at."""
    doc = _SvgDoc(data, background)
    w, h = _svg_output_size(doc, box)
    out = doc.render(w, h)
    if flat and _native() is not None:
        return w, h, out
    return w, h, _unflatten(out, w, h)


def _is_svg(data):
    """Looks like an SVG document (an '<svg' tag near the start, after an optional XML prolog / comments / doctype)."""
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    return head[:1] == b"<" and b"<svg" in data[:4096]
# <<< 2e svg


def _jpeg_orientation(data):
    """EXIF orientation (1-8) of a JPEG; 1 (upright) when there is none or it is unreadable."""
    try:
        pos, size = 2, len(data)
        while pos + 4 <= size and data[pos] == 0xFF:
            marker = data[pos + 1]
            if marker == 0xFF:  # fill byte
                pos += 1
                continue
            if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # no payload
                pos += 2
                continue
            if marker in (0xD9, 0xDA):  # end of image / start of scan: no EXIF after this
                break
            length = (data[pos + 2] << 8) | data[pos + 3]
            if marker == 0xE1 and data[pos + 4:pos + 10] == b"Exif\x00\x00":
                tiff = data[pos + 10:pos + 2 + length]
                order = "little" if tiff[:2] == b"II" else "big" if tiff[:2] == b"MM" else None
                if order is not None and int.from_bytes(tiff[2:4], order) == 42:
                    ifd = int.from_bytes(tiff[4:8], order)
                    count = int.from_bytes(tiff[ifd:ifd + 2], order)
                    for k in range(count):
                        entry = tiff[ifd + 2 + 12 * k:ifd + 14 + 12 * k]
                        if len(entry) == 12 and int.from_bytes(entry[0:2], order) == 0x0112:
                            value = int.from_bytes(entry[8:10], order)
                            return value if 1 <= value <= 8 else 1
            pos += 2 + length
    except Exception:
        pass
    return 1


def _apply_orientation(width, height, pic, o):
    """Turn/flip a decoded picture (rows or flat bytes) so that EXIF orientation o looks upright.
    Returns (width, height, picture) of the same kind it received."""
    if o == 1:
        return width, height, pic
    new_w, new_h = (height, width) if o >= 5 else (width, height)
    if isinstance(pic, list):
        if o == 2:
            rows = [r[::-1] for r in pic]
        elif o == 3:
            rows = [r[::-1] for r in pic[::-1]]
        elif o == 4:
            rows = pic[::-1]
        elif o == 5:    # transpose
            rows = [list(c) for c in zip(*pic)]
        elif o == 6:    # 90 degrees clockwise
            rows = [list(c) for c in zip(*pic[::-1])]
        elif o == 7:    # transverse
            rows = [list(c) for c in zip(*pic[::-1])][::-1]
        else:           # 8: 90 degrees counterclockwise
            rows = [list(c) for c in zip(*pic)][::-1]
        return new_w, new_h, rows
    lib = _native()
    data, ptr = _out_buffer(width * height * 3)
    if lib is None or lib.orient_rgb(_as_flat(pic), width, height, o, ptr):
        raise ValueError("Could not apply the EXIF orientation.")
    return new_w, new_h, bytes(data)


def _decode_image(data, background=(0, 0, 0), box=None, flat=False):
    """Decode PNG, JPEG, GIF, WebP or SVG bytes (detected from the first bytes, not from the name).
    For an animated GIF this returns the first frame. flat=True: see _decode_png."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return _decode_png(data, background, flat)
    if data[:2] == b"\xff\xd8":
        try:
            o = _jpeg_orientation(data)
            if o >= 5 and box:  # the picture will be turned a quarter: swap the target box
                box = (box[1], box[0])
            return _apply_orientation(*_decode_jpeg(data, box, flat), o)
        except ValueError:
            raise
        except Exception as error:
            raise ValueError("Corrupt or unsupported JPEG.") from error
    if data[:6] in _GIF_MAGIC:
        width, height, _, frames = _decode_gif(data, background, flat)
        return width, height, next(frames)[0]
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        try:
            return _decode_webp(data, background, flat)
        except ValueError:
            raise
        except Exception as error:
            raise ValueError("Corrupt or unsupported WebP.") from error
    if _is_svg(data):
        try:
            return _decode_svg(data, background, box, flat)
        except ValueError:
            raise
        except Exception as error:
            raise ValueError("Corrupt or unsupported SVG.") from error
    raise ValueError("Unsupported image format (only PNG, JPEG, GIF, WebP and SVG).")


def _read_bytes(source):
    """Contents of a file path, an http(s) URL, or the bytes themselves."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source)
    source = str(source)
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=15) as response:
            return response.read()
    return Path(source).read_bytes()


def read_image(source, background=(0, 0, 0), box=None):
    """
    Read a PNG, JPEG, GIF, WebP or SVG from a path or URL and return (width, height, rows).
    For an animated GIF this is the first frame (see read_gif for all of them).

    background: (r, g, b) color that PNG/GIF transparency is blended with.
    box:        optional (pixels wide, pixels high) of the area the picture will be
                drawn in; lets big JPEGs be decoded at a reduced size (faster).
    """
    return _decode_image(_read_bytes(source), background, box)


def read_gif(source, background=(0, 0, 0)):
    """
    Read a GIF from a path or URL. Returns (width, height, frames, loops):

        frames  list of (rows, delay_in_seconds); every rows is the complete picture
                (list of lists of (r, g, b)), do not modify it
        loops   None = play once, 0 = forever, n = repeat n more times
    """
    data = _read_bytes(source)
    decode = _decode_webp_anim if _webp_is_animated(data) else _decode_gif  # animated WebP works too
    width, height, info, frames = decode(data, background)
    return width, height, list(frames), info["loops"]


def read_png(source, background=(0, 0, 0)):
    """Read an image (PNG, JPEG, GIF, WebP or SVG) from a path or URL: (width, height, rows)."""
    return read_image(source, background)


# ---------------------------------------------------------------------------
# 3. Resizing: area averaging (shrink) / bilinear (enlarge) in LINEAR light
# ---------------------------------------------------------------------------
_TO_LINEAR = [(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
                for c in (i / 255 for i in range(256))]
_N_LIN = 4096
_FROM_LINEAR = [round(255 * (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055))
                for v in (i / (_N_LIN - 1) for i in range(_N_LIN))]


def _weights(src_n, dst_n):
    """For every destination index: list of (source index, weight); weights sum to 1."""
    out = []
    ratio = src_n / dst_n
    if ratio >= 1:  # shrinking: exact box coverage
        for d in range(dst_n):
            a, b = d * ratio, (d + 1) * ratio
            taps = []
            for i in range(int(a), min(src_n, int(math.ceil(b)))):
                w = min(b, i + 1) - max(a, i)
                if w > 1e-9:
                    taps.append((i, w / ratio))
            out.append(taps or [(min(src_n - 1, int(a)), 1.0)])
    else:  # enlarging: bilinear
        for d in range(dst_n):
            c = (d + 0.5) * ratio - 0.5
            i0 = math.floor(c)
            f = c - i0
            lo = min(max(i0, 0), src_n - 1)
            hi = min(max(i0 + 1, 0), src_n - 1)
            out.append([(lo, 1 - f), (hi, f)] if lo != hi and f > 1e-9 else [(lo, 1.0)])
    return out


def _mix(vectors, taps_list):
    """Weighted sum of whole vectors: one output vector per entry of taps_list."""
    out = []
    for taps in taps_list:
        if len(taps) == 1:
            i, w = taps[0]
            out.append(vectors[i] if w == 1.0 else [w * v for v in vectors[i]])
            continue
        i, w = taps[0]
        acc = [w * v for v in vectors[i]]
        for i, w in taps[1:]:
            acc = [a + w * v for a, v in zip(acc, vectors[i])]
        out.append(acc)
    return out


def _resize(rows, width, height, new_w, new_h):
    """Resize; returns the same kind of picture it received (rows or flat bytes).
    With the C engine the result is always flat bytes."""
    if (new_w, new_h) == (width, height):
        return rows
    lib = _native()
    if lib is not None:
        out, ptr = _out_buffer(new_w * new_h * 3)
        if lib.resize_rgb(_as_flat(rows), width, height, new_w, new_h, ptr):
            raise MemoryError("not enough memory to resize the image")
        return bytes(out)
    wy = _weights(height, new_h)
    wx = _weights(width, new_w)

    # sRGB -> linear light, one list of floats per channel and row
    get = _TO_LINEAR.__getitem__
    planes = ([], [], [])
    for row in rows:
        r, g, b = zip(*row)
        planes[0].append(list(map(get, r)))
        planes[1].append(list(map(get, g)))
        planes[2].append(list(map(get, b)))

    resized = []
    for plane in planes:
        vert = _mix(plane, wy)                    # new_h rows x width
        cols = _mix(list(zip(*vert)), wx)         # new_w columns x new_h (transposed trick)
        resized.append(list(zip(*cols)))          # back to new_h rows x new_w
        del plane[:], vert, cols

    top = _N_LIN - 1
    f = _FROM_LINEAR
    result = []
    for y in range(new_h):
        result.append([(f[min(top, int(r * top + 0.5))],
                        f[min(top, int(g * top + 0.5))],
                        f[min(top, int(b * top + 0.5))])
                        for r, g, b in zip(resized[0][y], resized[1][y], resized[2][y])])
    return result


def _fit(width, height, box_w, box_h):
    scale = min(box_w / width, box_h / height)
    return max(1, int(width * scale)), max(1, int(height * scale))


# ---------------------------------------------------------------------------
# 4a. Renderer "blocks": quadrant characters, best-fit glyph per cell
# ---------------------------------------------------------------------------
# bit 0 = upper-left, 1 = upper-right, 2 = lower-left, 3 = lower-right
_PARTS = []
for _mask, _glyph in ((0, " "), (1, "\u2598"), (2, "\u259d"), (4, "\u2596"), (8, "\u2597"),
                        (3, "\u2580"), (5, "\u258c"), (6, "\u259e")):
    _PARTS.append((_glyph,
                    [i for i in range(4) if _mask >> i & 1],
                    [i for i in range(4) if not _mask >> i & 1]))


def _group(px, ids):
    n = len(ids)
    sr = sg = sb = sq = 0
    for i in ids:
        r, g, b = px[i]
        sr += r
        sg += g
        sb += b
        sq += r * r + g * g + b * b
    mean = (int(sr / n + 0.5), int(sg / n + 0.5), int(sb / n + 0.5))
    return mean, sq - (sr * sr + sg * sg + sb * sb) / n


@lru_cache(maxsize=1 << 16)
def _best_cell(px):
    """Pick the glyph + (fg, bg) colors that best reproduce 4 sub-pixels."""
    if px[0] == px[1] == px[2] == px[3]:
        return " ", None, px[0]
    best = None
    for glyph, fg_ids, bg_ids in _PARTS:
        if not fg_ids:
            bg, err = _group(px, bg_ids)
            fg = None
        else:
            fg, e1 = _group(px, fg_ids)
            bg, e2 = _group(px, bg_ids)
            err = e1 + e2
        if best is None or err < best[0]:
            best = (err, glyph, fg, bg)
    return best[1], best[2], best[3]


_LEVELS = (0, 95, 135, 175, 215, 255)


def _to_256(r, g, b):
    ci = [min(range(6), key=lambda k: abs(_LEVELS[k] - v)) for v in (r, g, b)]
    cr, cg, cb = (_LEVELS[k] for k in ci)
    cube = 16 + 36 * ci[0] + 6 * ci[1] + ci[2]
    gi = min(23, max(0, (r + g + b) // 3 - 3) // 10)
    gv = 8 + 10 * gi
    d_cube = (r - cr) ** 2 + (g - cg) ** 2 + (b - cb) ** 2
    d_gray = (r - gv) ** 2 + (g - gv) ** 2 + (b - gv) ** 2
    return cube if d_cube <= d_gray else 232 + gi


def _sgr(base, rgb, truecolor):
    if truecolor:
        return "\x1b[%d;2;%d;%d;%dm" % (base, rgb[0], rgb[1], rgb[2])
    return "\x1b[%d;5;%dm" % (base, _to_256(*rgb))


def _render_blocks(img, w, h, truecolor):
    lib = _native()
    if lib is not None:
        import ctypes

        ptr, size = ctypes.c_void_p(), ctypes.c_size_t()
        if lib.render_blocks(_as_flat(img), w, h, int(truecolor), ctypes.byref(ptr), ctypes.byref(size)):
            raise MemoryError("not enough memory to draw the image")
        return _take_string(lib, ptr, size).decode("utf-8")
    lines = []
    for y in range(0, h, 2):
        top, bottom = img[y], img[y + 1]
        cur_fg = cur_bg = None
        parts = []
        for x in range(0, w, 2):
            glyph, fg, bg = _best_cell((top[x], top[x + 1], bottom[x], bottom[x + 1]))
            if fg is not None and fg != cur_fg:
                parts.append(_sgr(38, fg, truecolor))
                cur_fg = fg
            if bg != cur_bg:
                parts.append(_sgr(48, bg, truecolor))
                cur_bg = bg
            parts.append(glyph)
        lines.append("".join(parts) + "\x1b[0m")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4b. Renderer "sixel": median-cut palette (256 colors) + sixel encoding
# ---------------------------------------------------------------------------
def _quantize(img, colors=256):
    """Median cut on a 6-bit-per-channel histogram. Returns (palette, index rows)."""
    bins = {}
    for row in img:
        for r, g, b in row:
            key = ((r >> 2) << 12) | ((g >> 2) << 6) | (b >> 2)
            e = bins.get(key)
            if e is None:
                bins[key] = [1, r, g, b]
            else:
                e[0] += 1
                e[1] += r
                e[2] += g
                e[3] += b

    items = [(k, e[0], e[1], e[2], e[3]) for k, e in bins.items()]
    shifts = (12, 6, 0)

    def make_box(box):
        count = sum(i[1] for i in box)
        best_axis, best_range = 0, 0
        for axis, sh in enumerate(shifts):
            vals = [(i[0] >> sh) & 63 for i in box]
            rng = max(vals) - min(vals)
            if rng > best_range:
                best_axis, best_range = axis, rng
        return count * best_range, best_axis, box

    heap = []
    serial = 0
    score, axis, box = make_box(items)
    heapq.heappush(heap, (-score, serial, axis, box))
    while len(heap) < colors:
        neg, _, axis, box = heap[0]
        if neg == 0:  # nothing left to split
            break
        heapq.heappop(heap)
        sh = shifts[axis]
        box.sort(key=lambda i: (i[0] >> sh) & 63)
        half = sum(i[1] for i in box) / 2
        acc = 0
        cut = 1
        for n, item in enumerate(box):
            acc += item[1]
            if acc >= half:
                cut = min(max(n + 1, 1), len(box) - 1)
                break
        for part in (box[:cut], box[cut:]):
            serial += 1
            s, a, b = make_box(part)
            heapq.heappush(heap, (-s, serial, a, b))

    palette = []
    lookup = {}
    for index, (_, _, _, box) in enumerate(heap):
        n = sum(i[1] for i in box)
        palette.append((sum(i[2] for i in box) // n,
                        sum(i[3] for i in box) // n,
                        sum(i[4] for i in box) // n))
        for item in box:
            lookup[item[0]] = index

    idx = [[lookup[((r >> 2) << 12) | ((g >> 2) << 6) | (b >> 2)] for r, g, b in row]
            for row in img]
    return palette, idx


def _rle(arr):
    res = []
    for value, group in groupby(arr):
        n = sum(1 for _ in group)
        ch = chr(63 + value)
        res.append("!%d%s" % (n, ch) if n > 3 else ch * n)
    return "".join(res)


def _render_sixel(img, w, h):
    lib = _native()
    if lib is not None:
        import ctypes

        ptr, size = ctypes.c_void_p(), ctypes.c_size_t()
        if lib.render_sixel(_as_flat(img), w, h, ctypes.byref(ptr), ctypes.byref(size)):
            raise MemoryError("not enough memory to draw the image")
        return _take_string(lib, ptr, size).decode("ascii")
    palette, idx = _quantize(img)
    out = ['\x1bP0;1;0q"1;1;%d;%d' % (w, h)]
    for i, (r, g, b) in enumerate(palette):
        out.append("#%d;2;%d;%d;%d" % (i, round(r * 100 / 255), round(g * 100 / 255),
                                        round(b * 100 / 255)))
    for y0 in range(0, h, 6):
        band = {}
        for dy in range(min(6, h - y0)):
            bit = 1 << dy
            for x, ci in enumerate(idx[y0 + dy]):
                column = band.get(ci)
                if column is None:
                    column = band[ci] = bytearray(w)
                column[x] |= bit
        out.append("$".join("#%d%s" % (ci, _rle(col.rstrip(b"\x00")))
                            for ci, col in band.items()))
        out.append("-")
    out.append("\x1b\\")
    return "".join(out)


# ---------------------------------------------------------------------------
# 4c. Renderers "kitty" and "iterm2": the terminal draws a real PNG
# ---------------------------------------------------------------------------
def _encode_png(img, w, h):
    lib = _native()
    if lib is not None:
        raw, ptr = _out_buffer(h * (w * 3 + 1))
        lib.png_raw_rows(_as_flat(img), w, h, ptr)
        raw = bytes(raw)
    else:
        raw = bytearray()
        for row in img:
            raw.append(0)
            raw += bytes(chain.from_iterable(row))

    def chunk(kind, body):
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def _render_kitty(png, cols, image_id=None):
    """image_id is used by animations: the previous frame with that id is deleted first."""
    b64 = base64.standard_b64encode(png).decode("ascii")
    pieces = [b64[i:i + 4096] for i in range(0, len(b64), 4096)]
    extra = ",i=%d" % image_id if image_id else ""
    out = ["\x1b_Ga=d,d=I,i=%d,q=2\x1b\\" % image_id] if image_id else []
    for n, piece in enumerate(pieces):
        more = 1 if n < len(pieces) - 1 else 0
        control = "a=T,f=100,q=2,c=%d%s,m=%d" % (cols, extra, more) if n == 0 else "m=%d" % more
        out.append("\x1b_G%s;%s\x1b\\" % (control, piece))
    return "".join(out)


def _render_iterm2(png, cols):
    b64 = base64.standard_b64encode(png).decode("ascii")
    return "\x1b]1337;File=inline=1;size=%d;width=%d;preserveAspectRatio=1:%s\x07" % (
        len(png), cols, b64)


# ---------------------------------------------------------------------------
# 5. Public API
# ---------------------------------------------------------------------------
def _pixel_box(max_width, max_height, cell, term_size):
    """Size in pixels of the area an image may fill: (width, height)."""
    cw, ch = cell
    columns, lines = term_size
    cols_avail = max(1, min(columns, max_width or columns))
    rows_avail = max(1, max_height or max(1, lines - 2))
    return cols_avail * cw, rows_avail * ch


def render(width, height, rows, max_width=None, max_height=None, mode="auto", cell=None, _term_size=None,
           _kitty_id=None):
    """Turn decoded pixels into a string ready to print with the chosen renderer."""
    caps = _terminal_caps()
    if mode in (None, "auto"):
        mode = caps["mode"]
    if mode not in MODES[1:]:
        raise ValueError("mode must be one of: " + ", ".join(MODES))
    cw, ch = cell or caps["cell"]

    box_w, box_h = _pixel_box(max_width, max_height, (cw, ch),
                                _term_size or _terminal_size())

    if mode == "blocks":
        pw, ph = _fit(width, height, box_w, box_h)
        cols = max(1, round(pw / cw))
        text_rows = max(1, round(ph / ch))
        img = _resize(rows, width, height, cols * 2, text_rows * 2)
        return _render_blocks(img, cols * 2, text_rows * 2, _truecolor())

    if mode == "sixel":
        if not (max_width or max_height):  # don't blow tiny images up more than 2x
            box_w, box_h = min(box_w, 2 * width), min(box_h, 2 * height)
        pw, ph = _fit(width, height, box_w, box_h)
        return _render_sixel(_resize(rows, width, height, pw, ph), pw, ph)

    # kitty / iterm2: send the PNG, the terminal scales it on the GPU
    pw, ph = _fit(width, height, box_w, box_h)
    cols = max(1, round(pw / cw))
    if pw < width:
        png = _encode_png(_resize(rows, width, height, pw, ph), pw, ph)
    else:
        png = _encode_png(rows, width, height)
    return _render_kitty(png, cols, _kitty_id) if mode == "kitty" else _render_iterm2(png, cols)


# Rendered output is kept in memory: showing the same image again (a menu that
# redraws on every key press) is a dictionary lookup instead of a decode + render.
_CACHE = {}
_PENDING = {}
_LOCK = threading.Lock()
_CACHE_LIMIT = 32
_KITTY_IDS = count(1)  # one kitty image id per animation


def _gif_delays(data):
    """
    Frame delays (seconds) of a GIF, read by walking its blocks WITHOUT decoding any
    pixel (takes a few milliseconds). Used to know the length of the animation before
    it is rendered. Returns None if the structure can not be followed.
    """
    try:
        size = len(data)
        flags = data[10]
        pos = 13 + (3 * (2 << (flags & 7)) if flags & 0x80 else 0)
        delays = []
        delay = 0
        while pos < size:
            block = data[pos]
            pos += 1
            if block == 0x3B:
                break
            if block == 0x21:
                label = data[pos]
                if label == 0xF9 and data[pos + 1] >= 4:
                    delay = data[pos + 3] | (data[pos + 4] << 8)
                _, pos = _gif_subblocks(data, pos + 1)
            elif block == 0x2C:
                fl = data[pos + 8]
                pos += 9
                if fl & 0x80:
                    pos += 3 * (2 << (fl & 7))
                _, pos = _gif_subblocks(data, pos + 1)  # skip min code size + LZW data
                seconds = delay / 100
                delays.append(0.1 if seconds < 0.02 else seconds)
                delay = 0
        return delays or None
    except Exception:
        return None


class _Animation:
    """
    A GIF being rendered frame by frame by ONE background thread, while the main
    thread only plays what is ready. Frames are kept as ready to print strings, so
    every later loop is just a lookup. Thread safe: preload() and show_image() can
    share the same animation.
    """

    MARGIN = 1.3  # safety factor over the measured render time per frame

    def __init__(self, data, background, max_width, max_height, mode, cell, size):
        decode = _decode_webp_anim if _webp_is_animated(data) else _decode_gif
        self.width, self.height, self.info, self._frames = decode(data, background, flat=True)
        caps = _terminal_caps()  # detected here, in the caller's thread
        self.mode = caps["mode"] if mode in (None, "auto") else mode
        if self.mode not in MODES[1:]:
            raise ValueError("mode must be one of: " + ", ".join(MODES))
        self._args = (max_width, max_height, self.mode, cell)
        self._size = size
        self._kitty_id = next(_KITTY_IDS)
        self.outputs = []  # rendered frames
        self.delays = []   # seconds each frame stays on screen
        self.done = False
        self.error = None
        self._busy = 0.0   # seconds spent decoding + rendering so far
        self._cond = threading.Condition()
        self._worker = None
        plan = _webp_delays(data) if _webp_is_animated(data) else _gif_delays(data)  # whole timeline, known before rendering anything
        self.plan = plan
        self._cum = [0.0] + list(accumulate(plan)) if plan else None
        self.rows = self._text_rows(max_width, max_height, cell, size, caps)

    def _text_rows(self, max_width, max_height, cell, size, caps):
        """How many text lines one frame covers (to reserve room for the animation)."""
        cw, ch = cell or caps["cell"]
        width, height = self.width, self.height
        box_w, box_h = _pixel_box(max_width, max_height, (cw, ch), size)
        if self.mode == "sixel" and not (max_width or max_height):
            box_w, box_h = min(box_w, 2 * width), min(box_h, 2 * height)
        pw, ph = _fit(width, height, box_w, box_h)
        if self.mode == "blocks":
            return max(1, round(ph / ch))
        if self.mode == "sixel":
            return max(1, -(-ph // ch))
        cols = max(1, round(pw / cw))  # kitty / iterm2: the terminal keeps the aspect ratio
        return max(1, math.ceil(cols * cw * height / width / ch))

    # -- producer ---------------------------------------------------------
    def start(self):
        """Start rendering in the background (only the first call does anything)."""
        with self._cond:
            if self._worker is None and not self.done:
                self._worker = threading.Thread(target=self._run, name="imgterm-render", daemon=True)
                self._worker.start()

    def _run(self):
        max_width, max_height, mode, cell = self._args
        while True:
            began = time.perf_counter()
            try:
                rows, delay = next(self._frames)
                output = render(self.width, self.height, rows, max_width, max_height, mode,
                                cell, _term_size=self._size, _kitty_id=self._kitty_id)
            except StopIteration:
                break
            except Exception as error:
                if not self.outputs:
                    self.error = error
                break  # a damaged tail only shortens the animation
            spent = time.perf_counter() - began
            with self._cond:
                self.outputs.append(output)
                self.delays.append(delay)
                self._busy += spent
                self._cond.notify_all()
        with self._cond:
            self.done = True
            self._cond.notify_all()

    # -- consumer ---------------------------------------------------------
    def get(self, index):
        """Wait until frame 'index' is rendered. Returns False if the GIF has no such frame."""
        self.start()
        with self._cond:
            while len(self.outputs) <= index and not self.done:
                self._cond.wait()
            if index < len(self.outputs):
                return True
        if index == 0 and self.error is not None:
            raise self.error
        return False

    def load_all(self):
        self.start()
        with self._cond:
            while not self.done:
                self._cond.wait()

    def _can_play_smoothly(self):
        """True when, starting to play right now, no frame would be late (cond held)."""
        k = len(self.outputs)
        if self.done:
            return True
        if k == 0:
            return False
        if self._cum is None:  # timeline unknown: start as soon as there is a picture
            return True
        total = len(self._cum) - 1
        if k >= total:
            return True
        rate = self._busy / k * self.MARGIN
        cum = self._cum
        # frame j is drawn at cum[j] seconds from now; it is ready after (j - k + 1) renders
        return all((j - k + 1) * rate <= cum[j] for j in range(k, total))

    def wait_until_smooth(self, on_wait=None, patience=0.25):
        """Block until playing can not stutter. on_wait(done, total) is called while waiting."""
        self.start()
        began = time.perf_counter()
        with self._cond:
            while not self._can_play_smoothly():
                self._cond.wait(0.05)
                if on_wait and time.perf_counter() - began > patience:
                    total = len(self._cum) - 1 if self._cum else 0
                    on_wait(len(self.outputs), total)
        if self.error is not None and not self.outputs:
            raise self.error


def _animate(anim, loops=None, smooth=True):
    """Play an animation in place: every frame is drawn over the previous one."""
    out = sys.stdout
    if not anim.get(0):
        raise ValueError("No image found in the GIF file.")
    if not out.isatty() or not anim.get(1):  # output is not a terminal, or a single frame
        out.write(anim.outputs[0] + "\n")
        out.flush()
        return

    if loops is None:  # follow the GIF: no extension = once, 0 = forever, n = n repeats
        file_loops = anim.info["loops"]
        loops = 1 if file_loops is None else (0 if file_loops == 0 else file_loops + 1)

    rows = anim.rows
    # Reserve the lines first (so nothing scrolls while playing), go back to the top
    # of that area and remember it (ESC 7); every frame starts with ESC 8 to return.
    out.write("\r\x1b[?25l" + "\n" * rows + "\x1b[%dA" % rows + "\x1b7")
    out.flush()
    switch = sys.getswitchinterval()
    sys.setswitchinterval(0.001)  # the render thread must not make the player wait for the GIL
    try:
        if smooth:  # first pass: wait just long enough to never stutter afterwards
            shown = []

            def progress(done, total):
                text = "buffering %d%%" % (100 * done // total) if total else "buffering..."
                out.write("\x1b8\x1b[2K" + text)
                out.flush()
                shown.append(1)

            anim.wait_until_smooth(progress)
            if shown:
                out.write("\x1b8\x1b[2K")
        played = 0
        deadline = time.perf_counter()
        while loops == 0 or played < loops:
            index = 0
            while True:
                if len(anim.outputs) <= index:  # not ready yet (only with smooth=False)
                    if not anim.get(index):
                        break
                    deadline = time.perf_counter()  # don't try to catch up
                out.write("\x1b8" + anim.outputs[index])
                out.flush()
                deadline += anim.delays[index]
                wait = deadline - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                else:
                    deadline = time.perf_counter()
                index += 1
            played += 1
    except KeyboardInterrupt:
        pass
    finally:  # leave the cursor right below the picture, like a still image would
        sys.setswitchinterval(switch)
        out.write("\x1b8\x1b[%dB\r\x1b[?25h" % rows)
        out.flush()


def _resolve(path, folder):
    """Return (source, error_message). source is a Path, a URL string, or bytes (stdin / bytes given)."""
    if isinstance(path, (bytes, bytearray, memoryview)):  # the image itself, already in memory
        return bytes(path), None
    path = str(path)
    if path == "-":  # standard input: curl -s URL | imgterm -
        try:
            if sys.stdin is None or sys.stdin.isatty():
                return None, "Nothing to read: pipe an image into imgterm, e.g.  curl -s URL | imgterm -"
            data = sys.stdin.buffer.read()
        except Exception as error:
            return None, f"Could not read the image from standard input: {error}"
        if not data:
            return None, "Nothing was received on standard input (empty input)."
        return data, None
    if path.startswith(("http://", "https://")):
        return path, None
    target = Path(path).expanduser()
    if folder is not None and not target.is_absolute():
        target = Path(folder).expanduser() / target
    if target.suffix.lower() not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"):
        return None, (f"Only PNG, JPEG, GIF, WebP and SVG images can be displayed without external libraries "
                        f"(received: {target.suffix or 'no extension'}).")
    if not target.exists():
        return None, f"Image not found: {target.resolve()}"
    return target, None


def _terminal_size():
    """Terminal size in cells. A terminal that reports 0 columns or rows (a pseudo-terminal that was never
    resized; Python < 3.11 returns the 0 instead of the fallback) counts as unknown -> 80x24."""
    cols, rows = shutil.get_terminal_size((80, 24))
    return os.terminal_size((cols if cols > 0 else 80, rows if rows > 0 else 24))


def _make_key(source, max_width, max_height, mode, background, cell):
    caps = _terminal_caps()
    if isinstance(source, Path):
        st = source.stat()
        ident = (str(source.resolve()), st.st_mtime_ns, st.st_size)  # reload if the file changes
    elif isinstance(source, bytes):
        import hashlib
        ident = ("bytes", len(source), hashlib.sha1(source).hexdigest())
    else:
        ident = (source,)
    size = tuple(_terminal_size())
    return (ident, max_width, max_height, mode, tuple(background),
            tuple(cell) if cell else None, size, caps["mode"], caps["cell"], _truecolor())


def _cached_output(key, source, max_width, max_height, mode, background, cell, size):
    """Return the rendered string for 'key', building it at most once (even across threads)."""
    while True:
        with _LOCK:
            if key in _CACHE:
                return _CACHE[key]
            event = _PENDING.get(key)
            if event is None:
                event = _PENDING[key] = threading.Event()
                mine = True
            else:
                mine = False
        if not mine:
            event.wait()  # another thread (preload) is already building it
            continue
        try:
            box = _pixel_box(max_width, max_height, cell or _terminal_caps()["cell"], size)
            data = _read_bytes(source)
            if data[:6] in _GIF_MAGIC or _webp_is_animated(data):  # animation: frames are rendered on demand
                output = _Animation(data, background, max_width, max_height, mode, cell, size)
            else:
                width, height, rows = _decode_image(data, background, box, flat=True)
                output = render(width, height, rows, max_width, max_height, mode, cell,
                                _term_size=size)
            with _LOCK:
                if len(_CACHE) >= _CACHE_LIMIT:
                    _CACHE.pop(next(iter(_CACHE)))
                _CACHE[key] = output
            return output
        finally:
            with _LOCK:
                _PENDING.pop(key, None)
            event.set()


def show_image(path, folder=None, max_width=None, max_height=None, mode="auto", background=(0, 0, 0), cell=None,
               loops=None, smooth=True):
    """
    Draw a PNG, JPEG, WebP or GIF image in the terminal. GIFs are animated in place.

    path:        path (relative or absolute) or URL of the image; "-" reads it from
                 standard input; the bytes of an image are accepted too.
    folder:      folder to search in if 'path' is relative (optional).
    max_width:   maximum width in columns (optional).
    max_height:  maximum height in text lines (optional).
    mode:        "auto" (default), "sixel", "kitty", "iterm2" or "blocks".
    background:  (r, g, b) color that transparent pixels are blended with.
    cell:        (width, height) of a character cell in pixels (optional).
    loops:       GIF only: how many times to play it. None (default) follows the
                 file (most GIFs loop forever: press Ctrl+C to stop), 0 = forever,
                 1 = once, 2 = twice...  show_image() returns when it has finished.
    smooth:      GIF only: True (default) waits, only if needed, until the animation can
                 be played from the first frame to the last without stuttering (the rest
                 is rendered in the background while it plays). False starts at once and
                 may stutter during the first pass if rendering is slower than the GIF.

    The rendered result is cached: drawing the same image again is instant.
    """
    prepare_terminal()
    source, problem = _resolve(path, folder)
    if problem:
        print(problem)
        return

    try:
        key = _make_key(source, max_width, max_height, mode, background, cell)
        output = _cached_output(key, source, max_width, max_height, mode, background, cell,
                                tuple(_terminal_size()))
        if isinstance(output, _Animation):
            _animate(output, loops, smooth)
            return
    except Exception as error:
        print(f"The image could not be read: {error}")
        return

    sys.stdout.write(output + "\n")
    sys.stdout.flush()


def preload(path, folder=None, max_width=None, max_height=None, mode="auto", background=(0, 0, 0), cell=None, threaded=True):
    """
    Decode and render an image ahead of time so the first show_image() is instant.

    Call it with the same arguments you will pass to show_image(). By default the
    work runs in a background thread and preload() returns immediately; use
    threaded=False to wait until it is done. Errors are ignored here: show_image()
    will report them when it is called.
    """
    try:
        prepare_terminal()
        source, problem = _resolve(path, folder)
        if problem:
            return None
        # Terminal detection talks to stdin/stdout, so do it here in the caller's
        # thread (never in the background one, which would fight with key input).
        key = _make_key(source, max_width, max_height, mode, background, cell)
        size = tuple(_terminal_size())
    except Exception:
        return None

    def work():
        try:
            output = _cached_output(key, source, max_width, max_height, mode, background, cell, size)
            if isinstance(output, _Animation):
                output.load_all()  # every frame, so the first play has no waits
        except Exception:
            pass

    if not threaded:
        work()
        return None
    thread = threading.Thread(target=work, name="imgterm-preload", daemon=True)
    thread.start()
    return thread


def _parse_color(text):
    text = text.lstrip("#")
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if list(argv) == ["--info"]:  # which engine is running?
        if native_available():
            print("imgterm engine: native (C)")
        else:
            print("imgterm engine: pure Python (%s)" % _NATIVE_WHY)
        return
    parser = argparse.ArgumentParser(description="Show a PNG, JPEG, WebP or GIF in the terminal. "
                                                 "(imgterm --info tells which engine is in use.)")
    parser.add_argument("image", help="path or URL of the PNG, JPEG, WebP or GIF; use - to read it from stdin")
    parser.add_argument("-V", "--version", action="version", version="imgterm " + __version__)
    parser.add_argument("-f", "--folder", help="folder where the image is searched")
    parser.add_argument("-w", "--width", type=int, help="maximum width in columns")
    parser.add_argument("-H", "--height", type=int, help="maximum height in lines")
    parser.add_argument("-m", "--mode", choices=MODES, default="auto",
                        help="renderer (default: auto-detect)")
    parser.add_argument("--bg", default="000000", help="background for transparency, RRGGBB")
    parser.add_argument("--cell", help="character cell size in pixels, e.g. 10x20")
    parser.add_argument("-l", "--loops", type=int,
                        help="GIF: times to play it, 0 = forever (default: what the file says; Ctrl+C stops)")
    parser.add_argument("--no-smooth", action="store_true",
                        help="GIF: start at once even if the first pass may stutter")
    args = parser.parse_args(argv)

    cell = None
    if args.cell:
        m = re.fullmatch(r"(\d+)[xX](\d+)", args.cell)
        if not m:
            parser.error("--cell must look like 10x20")
        cell = (int(m.group(1)), int(m.group(2)))
    try:
        show_image(args.image, folder=args.folder, max_width=args.width, max_height=args.height,
                    mode=args.mode, background=_parse_color(args.bg), cell=cell, loops=args.loops,
                    smooth=not args.no_smooth)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
