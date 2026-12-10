/*
 * imgterm_core.c  -  native engine for imgterm
 *
 * Plain C99, no dependencies (libc + libm only). It is loaded from Python with
 * ctypes, so there is no Python C-API in here: every function takes flat byte
 * buffers (RGB = 3 bytes per pixel, row after row) and returns a status code.
 *
 * The code is a line-by-line port of the pure Python implementation in
 * imgterm.py and it is meant to give the SAME output (same pixels, same
 * escape sequences). Floating point maths is done in double precision and in the
 * same order as the Python code, so build WITHOUT -ffast-math and with
 * -ffp-contract=off (build_native.py does both).
 *
 *   PNG    unfilter + color conversion (zlib inflate stays in Python)
 *   JPEG   Huffman scans (baseline + progressive), IDCT, upsampling, YCbCr
 *   GIF    LZW and frame composition
 *   resize gamma-correct (linear light) area / bilinear resize
 *   blocks quadrant characters renderer
 *   sixel  median-cut quantizer + sixel encoder
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#  define EXPORT __declspec(dllexport)
#elif defined(__GNUC__)
#  define EXPORT __attribute__((visibility("default")))
#else
#  define EXPORT
#endif

#define IMGTERM_ABI 5

EXPORT int imgterm_abi(void) { return IMGTERM_ABI; }
EXPORT void imgterm_free(void *p) { free(p); }

/* ------------------------------------------------------------------------- */
/* growable output buffer                                                    */
/* ------------------------------------------------------------------------- */
typedef struct {
    uint8_t *p;
    size_t n, cap;
    int err;
} Buf;

static void buf_need(Buf *b, size_t k) {
    if (b->err) return;
    if (b->n + k <= b->cap) return;
    size_t nc = b->cap ? b->cap : 4096;
    while (nc < b->n + k) nc *= 2;
    uint8_t *q = (uint8_t *)realloc(b->p, nc);
    if (!q) { b->err = 1; return; }
    b->p = q;
    b->cap = nc;
}

static void buf_put(Buf *b, const void *s, size_t k) {
    buf_need(b, k);
    if (b->err) return;
    memcpy(b->p + b->n, s, k);
    b->n += k;
}

static void buf_byte(Buf *b, uint8_t c) {
    buf_need(b, 1);
    if (b->err) return;
    b->p[b->n++] = c;
}

static void buf_int(Buf *b, long v) {
    char tmp[24];
    int n = 0;
    if (v == 0) tmp[n++] = '0';
    while (v > 0) { tmp[n++] = (char)('0' + v % 10); v /= 10; }
    buf_need(b, (size_t)n);
    if (b->err) return;
    while (n) b->p[b->n++] = (uint8_t)tmp[--n];
}

/* ------------------------------------------------------------------------- */
/* 1. PNG: unfilter + convert every scanline to RGB                          */
/* ------------------------------------------------------------------------- */
static const int ADAM7[7][4] = {{0, 0, 8, 8}, {4, 0, 8, 8}, {0, 4, 4, 8}, {2, 0, 4, 4},
                                {0, 2, 2, 4}, {1, 0, 2, 2}, {0, 1, 1, 2}};

static inline int sample_at(const uint8_t *line, int i, int depth) {
    if (depth == 8) return line[i];
    if (depth == 16) return line[2 * i];            /* keep the high byte */
    int per = 8 / depth;
    int k = i % per;
    return (line[i / per] >> (8 - depth * (k + 1))) & ((1 << depth) - 1);
}

static inline void blend(uint8_t *d, int r, int g, int b, int a, const int *bg) {
    if (a != 255) {
        r = (r * a + bg[0] * (255 - a)) / 255;
        g = (g * a + bg[1] * (255 - a)) / 255;
        b = (b * a + bg[2] * (255 - a)) / 255;
    }
    d[0] = (uint8_t)r; d[1] = (uint8_t)g; d[2] = (uint8_t)b;
}

static void row_to_rgb(const uint8_t *line, int pw, int color, int depth,
                       const uint8_t *pal, int trns_mode, const int *trns, const int *bg,
                       uint8_t *row, int xs, int dx) {
    int scale = depth < 8 ? 255 / ((1 << depth) - 1) : 1;
    uint8_t *d = row + 3 * (size_t)xs;
    size_t step = 3 * (size_t)dx;
    if (color == 6 && depth == 8) {
        for (int i = 0; i < pw; i++, d += step) blend(d, line[4 * i], line[4 * i + 1], line[4 * i + 2], line[4 * i + 3], bg);
        return;
    }
    if (color == 2 && depth == 8 && !trns_mode) {
        for (int i = 0; i < pw; i++, d += step) { d[0] = line[3 * i]; d[1] = line[3 * i + 1]; d[2] = line[3 * i + 2]; }
        return;
    }
    for (int i = 0; i < pw; i++, d += step) {
        int r, g, b, a = 255;
        switch (color) {
        case 0: {
            int v = sample_at(line, i, depth);
            if (trns_mode && v == trns[0]) a = 0;
            r = g = b = v * scale;
            break;
        }
        case 2:
            r = sample_at(line, 3 * i, depth);
            g = sample_at(line, 3 * i + 1, depth);
            b = sample_at(line, 3 * i + 2, depth);
            if (trns_mode && r == trns[0] && g == trns[1] && b == trns[2]) a = 0;
            break;
        case 3: {
            int idx = sample_at(line, i, depth);
            r = pal[3 * idx]; g = pal[3 * idx + 1]; b = pal[3 * idx + 2];
            break;
        }
        case 4:
            r = g = b = sample_at(line, 2 * i, depth);
            a = sample_at(line, 2 * i + 1, depth);
            break;
        default:
            r = sample_at(line, 4 * i, depth);
            g = sample_at(line, 4 * i + 1, depth);
            b = sample_at(line, 4 * i + 2, depth);
            a = sample_at(line, 4 * i + 3, depth);
            break;
        }
        blend(d, r, g, b, a, bg);
    }
}

/*
 * raw      inflated IDAT data
 * pal      768 bytes, already blended with the background (color type 3)
 * trns_mode 0 = none, 1 = color key in trns[0..2] (gray uses trns[0])
 * out      w*h*3 bytes
 * returns 0, or -1 when the data is too short
 */
EXPORT int png_to_rgb(const uint8_t *raw, size_t raw_len, int w, int h, int depth, int color,
                      int interlaced, const uint8_t *pal, int trns_mode, const int *trns,
                      const int *bg, uint8_t *out) {
    int channels = color == 0 ? 1 : color == 2 ? 3 : color == 3 ? 1 : color == 4 ? 2 : 4;
    int bits = channels * depth;
    int bpp = bits / 8 < 1 ? 1 : bits / 8;
    size_t maxstride = ((size_t)w * bits + 7) / 8;
    uint8_t *bufs = (uint8_t *)calloc(2 * (maxstride + 16), 1);
    if (!bufs) return -1;
    uint8_t *prev = bufs, *cur = bufs + maxstride + 16;
    size_t pos = 0;
    int rc = 0;

    for (int pass = 0; pass < (interlaced ? 7 : 1); pass++) {
        int xs = 0, ys = 0, dx = 1, dy = 1;
        if (interlaced) { xs = ADAM7[pass][0]; ys = ADAM7[pass][1]; dx = ADAM7[pass][2]; dy = ADAM7[pass][3]; }
        int pw = (w - xs + dx - 1) / dx, ph = (h - ys + dy - 1) / dy;
        if (pw <= 0 || ph <= 0) continue;
        size_t stride = ((size_t)pw * bits + 7) / 8;
        memset(prev, 0, stride);
        for (int j = 0; j < ph; j++) {
            if (pos + 1 + stride > raw_len) { rc = -1; goto done; }
            int ft = raw[pos];
            memcpy(cur, raw + pos + 1, stride);
            pos += 1 + stride;
            switch (ft) {
            case 1:
                for (size_t i = bpp; i < stride; i++) cur[i] = (uint8_t)(cur[i] + cur[i - bpp]);
                break;
            case 2:
                for (size_t i = 0; i < stride; i++) cur[i] = (uint8_t)(cur[i] + prev[i]);
                break;
            case 3:
                for (size_t i = 0; i < stride; i++) {
                    int left = i >= (size_t)bpp ? cur[i - bpp] : 0;
                    cur[i] = (uint8_t)(cur[i] + ((left + prev[i]) >> 1));
                }
                break;
            case 4:
                for (size_t i = 0; i < stride; i++) {
                    int a = i >= (size_t)bpp ? cur[i - bpp] : 0;
                    int b = prev[i];
                    int c = i >= (size_t)bpp ? prev[i - bpp] : 0;
                    int p = a + b - c, pa = abs(p - a), pb = abs(p - b), pc = abs(p - c);
                    int pr = (pa <= pb && pa <= pc) ? a : (pb <= pc) ? b : c;
                    cur[i] = (uint8_t)(cur[i] + pr);
                }
                break;
            default: break;
            }
            row_to_rgb(cur, pw, color, depth, pal, trns_mode, trns, bg,
                       out + (size_t)(ys + j * dy) * w * 3, xs, dx);
            uint8_t *t = prev; prev = cur; cur = t;
        }
    }
done:
    free(bufs);
    return rc;
}

/* ------------------------------------------------------------------------- */
/* 2. Resize in linear light (area average when shrinking, bilinear otherwise) */
/* ------------------------------------------------------------------------- */
static double TO_LINEAR[256];
static uint8_t FROM_LINEAR[4096];

/* Tables are computed by Python (same numbers as the pure Python path). */
EXPORT void resize_init(const double *to_linear, const uint8_t *from_linear) {
    memcpy(TO_LINEAR, to_linear, sizeof TO_LINEAR);
    memcpy(FROM_LINEAR, from_linear, sizeof FROM_LINEAR);
}

typedef struct { int *off; int *src; double *w; } Taps;

static int taps_make(Taps *t, int src_n, int dst_n) {
    size_t cap = (size_t)src_n + 2 * (size_t)dst_n + 16;
    t->off = (int *)malloc(sizeof(int) * ((size_t)dst_n + 1));
    t->src = (int *)malloc(sizeof(int) * cap);
    t->w = (double *)malloc(sizeof(double) * cap);
    if (!t->off || !t->src || !t->w) return -1;
    double ratio = (double)src_n / (double)dst_n;
    int n = 0;
    for (int d = 0; d < dst_n; d++) {
        t->off[d] = n;
        if (ratio >= 1) {
            double a = d * ratio, b = (d + 1) * ratio;
            int start = n;
            int hi = (int)ceil(b);
            if (hi > src_n) hi = src_n;
            for (int i = (int)a; i < hi; i++) {
                double lo_ = a > i ? a : i;
                double hi_ = b < i + 1 ? b : i + 1;
                double w = hi_ - lo_;
                if (w > 1e-9) { t->src[n] = i; t->w[n] = w / ratio; n++; }
            }
            if (n == start) {
                int i = (int)a;
                if (i > src_n - 1) i = src_n - 1;
                t->src[n] = i; t->w[n] = 1.0; n++;
            }
        } else {
            double c = (d + 0.5) * ratio - 0.5;
            int i0 = (int)floor(c);
            double f = c - i0;
            int lo = i0 < 0 ? 0 : i0 > src_n - 1 ? src_n - 1 : i0;
            int hi = i0 + 1 < 0 ? 0 : i0 + 1 > src_n - 1 ? src_n - 1 : i0 + 1;
            if (lo != hi && f > 1e-9) {
                t->src[n] = lo; t->w[n] = 1 - f; n++;
                t->src[n] = hi; t->w[n] = f; n++;
            } else { t->src[n] = lo; t->w[n] = 1.0; n++; }
        }
    }
    t->off[dst_n] = n;
    return 0;
}

static void taps_free(Taps *t) { free(t->off); free(t->src); free(t->w); }

/* in: w*h*3 sRGB bytes -> out: new_w*new_h*3 sRGB bytes */
EXPORT int resize_rgb(const uint8_t *in, int w, int h, int new_w, int new_h, uint8_t *out) {
    Taps ty = {0}, tx = {0};
    double *tmp = NULL;
    int rc = -1;
    if (taps_make(&ty, h, new_h) || taps_make(&tx, w, new_w)) goto done;
    size_t rowlen = (size_t)w * 3;
    tmp = (double *)malloc(sizeof(double) * rowlen * (size_t)new_h);
    if (!tmp) goto done;

    /* vertical pass (same tap order as the Python code) */
    for (int y = 0; y < new_h; y++) {
        double *dst = tmp + rowlen * y;
        int k0 = ty.off[y], k1 = ty.off[y + 1];
        const uint8_t *s = in + rowlen * ty.src[k0];
        double wt = ty.w[k0];
        if (k1 - k0 == 1 && wt == 1.0) {
            for (size_t i = 0; i < rowlen; i++) dst[i] = TO_LINEAR[s[i]];
            continue;
        }
        for (size_t i = 0; i < rowlen; i++) dst[i] = wt * TO_LINEAR[s[i]];
        for (int k = k0 + 1; k < k1; k++) {
            s = in + rowlen * ty.src[k];
            wt = ty.w[k];
            for (size_t i = 0; i < rowlen; i++) dst[i] = dst[i] + wt * TO_LINEAR[s[i]];
        }
    }
    /* horizontal pass + back to sRGB */
    for (int y = 0; y < new_h; y++) {
        const double *row = tmp + rowlen * y;
        uint8_t *o = out + (size_t)y * new_w * 3;
        for (int x = 0; x < new_w; x++) {
            int k0 = tx.off[x], k1 = tx.off[x + 1];
            double acc[3];
            const double *s = row + 3 * (size_t)tx.src[k0];
            double wt = tx.w[k0];
            if (k1 - k0 == 1 && wt == 1.0) { acc[0] = s[0]; acc[1] = s[1]; acc[2] = s[2]; }
            else { acc[0] = wt * s[0]; acc[1] = wt * s[1]; acc[2] = wt * s[2]; }
            for (int k = k0 + 1; k < k1; k++) {
                s = row + 3 * (size_t)tx.src[k];
                wt = tx.w[k];
                acc[0] = acc[0] + wt * s[0];
                acc[1] = acc[1] + wt * s[1];
                acc[2] = acc[2] + wt * s[2];
            }
            for (int c = 0; c < 3; c++) {
                int t = (int)(acc[c] * 4095 + 0.5);
                if (t > 4095) t = 4095;
                if (t < 0) t = 0;
                o[3 * x + c] = FROM_LINEAR[t];
            }
        }
    }
    rc = 0;
done:
    taps_free(&ty); taps_free(&tx); free(tmp);
    return rc;
}

/* ------------------------------------------------------------------------- */
/* 3. "blocks" renderer: best-fit quadrant glyph per character cell          */
/* ------------------------------------------------------------------------- */
static const struct { int mask; const char *glyph; } PARTS[8] = {
    {0, " "}, {1, "\xe2\x96\x98"}, {2, "\xe2\x96\x9d"}, {4, "\xe2\x96\x96"},
    {8, "\xe2\x96\x97"}, {3, "\xe2\x96\x80"}, {5, "\xe2\x96\x8c"}, {6, "\xe2\x96\x9e"}};

static void group(const uint8_t *const *px, int mask, int want, int *mean, double *err) {
    int n = 0, sr = 0, sg = 0, sb = 0, sq = 0;
    for (int i = 0; i < 4; i++) {
        if (((mask >> i) & 1) != want) continue;
        int r = px[i][0], g = px[i][1], b = px[i][2];
        n++; sr += r; sg += g; sb += b; sq += r * r + g * g + b * b;
    }
    mean[0] = (int)((double)sr / n + 0.5);
    mean[1] = (int)((double)sg / n + 0.5);
    mean[2] = (int)((double)sb / n + 0.5);
    *err = (double)sq - (double)(sr * sr + sg * sg + sb * sb) / n;
}

static const int LEVELS[6] = {0, 95, 135, 175, 215, 255};

static int to_256(int r, int g, int b) {
    int v[3] = {r, g, b}, ci[3];
    for (int c = 0; c < 3; c++) {
        int best = 0, bd = abs(LEVELS[0] - v[c]);
        for (int k = 1; k < 6; k++) { int d = abs(LEVELS[k] - v[c]); if (d < bd) { bd = d; best = k; } }
        ci[c] = best;
    }
    int cr = LEVELS[ci[0]], cg = LEVELS[ci[1]], cb = LEVELS[ci[2]];
    int cube = 16 + 36 * ci[0] + 6 * ci[1] + ci[2];
    int gi = (r + g + b) / 3 - 3;
    if (gi < 0) gi = 0;
    gi /= 10;
    if (gi > 23) gi = 23;
    int gv = 8 + 10 * gi;
    int dc = (r - cr) * (r - cr) + (g - cg) * (g - cg) + (b - cb) * (b - cb);
    int dg = (r - gv) * (r - gv) + (g - gv) * (g - gv) + (b - gv) * (b - gv);
    return dc <= dg ? cube : 232 + gi;
}

static void put_sgr(Buf *o, int base, const int *rgb, int truecolor) {
    buf_put(o, "\x1b[", 2);
    buf_int(o, base);
    if (truecolor) {
        buf_put(o, ";2;", 3);
        buf_int(o, rgb[0]); buf_byte(o, ';'); buf_int(o, rgb[1]); buf_byte(o, ';'); buf_int(o, rgb[2]);
    } else {
        buf_put(o, ";5;", 3);
        buf_int(o, to_256(rgb[0], rgb[1], rgb[2]));
    }
    buf_byte(o, 'm');
}

/* img: w*h*3 (w and h even). Returns a malloc'ed UTF-8 string (free with imgterm_free). */
EXPORT int render_blocks(const uint8_t *img, int w, int h, int truecolor, uint8_t **out, size_t *out_len) {
    Buf o = {0};
    for (int y = 0; y < h; y += 2) {
        const uint8_t *top = img + (size_t)y * w * 3, *bot = img + (size_t)(y + 1) * w * 3;
        int cur_fg[3] = {-1, -1, -1}, cur_bg[3] = {-1, -1, -1};
        for (int x = 0; x < w; x += 2) {
            const uint8_t *px[4] = {top + 3 * x, top + 3 * (x + 1), bot + 3 * x, bot + 3 * (x + 1)};
            int has_fg = 0, fg[3] = {0, 0, 0}, bg[3];
            const char *glyph;
            if (!memcmp(px[0], px[1], 3) && !memcmp(px[0], px[2], 3) && !memcmp(px[0], px[3], 3)) {
                glyph = " ";
                bg[0] = px[0][0]; bg[1] = px[0][1]; bg[2] = px[0][2];
            } else {
                double best = 0;
                int first = 1;
                glyph = " ";
                for (int p = 0; p < 8; p++) {
                    int f[3] = {0, 0, 0}, b[3];
                    double err, e1, e2;
                    int hf;
                    if (PARTS[p].mask == 0) { hf = 0; group(px, 0, 0, b, &err); }
                    else {
                        hf = 1;
                        group(px, PARTS[p].mask, 1, f, &e1);
                        group(px, PARTS[p].mask, 0, b, &e2);
                        err = e1 + e2;
                    }
                    if (first || err < best) {
                        first = 0; best = err; glyph = PARTS[p].glyph; has_fg = hf;
                        memcpy(fg, f, sizeof f); memcpy(bg, b, sizeof b);
                    }
                }
            }
            if (has_fg && memcmp(fg, cur_fg, sizeof fg)) { put_sgr(&o, 38, fg, truecolor); memcpy(cur_fg, fg, sizeof fg); }
            if (memcmp(bg, cur_bg, sizeof bg)) { put_sgr(&o, 48, bg, truecolor); memcpy(cur_bg, bg, sizeof bg); }
            buf_put(&o, glyph, strlen(glyph));
        }
        buf_put(&o, "\x1b[0m", 4);
        if (y + 2 < h) buf_byte(&o, '\n');
    }
    if (o.err) { free(o.p); return -1; }
    *out = o.p; *out_len = o.n;
    return 0;
}

/* ------------------------------------------------------------------------- */
/* 4. Sixel: median-cut quantizer (same algorithm as the Python version)     */
/* ------------------------------------------------------------------------- */
typedef struct { int key; int count; long long r, g, b; } Item;   /* r,g,b are sums */
typedef struct { long long neg; int serial; int axis; int start, len; } HeapEnt;

static int less(const HeapEnt *a, const HeapEnt *b) {
    return a->neg < b->neg || (a->neg == b->neg && a->serial < b->serial);
}

static void siftdown(HeapEnt *h, int startpos, int pos) {
    HeapEnt item = h[pos];
    while (pos > startpos) {
        int parent = (pos - 1) >> 1;
        if (less(&item, &h[parent])) { h[pos] = h[parent]; pos = parent; continue; }
        break;
    }
    h[pos] = item;
}

static void siftup(HeapEnt *h, int endpos, int pos) {
    int startpos = pos;
    HeapEnt item = h[pos];
    int child = 2 * pos + 1;
    while (child < endpos) {
        int right = child + 1;
        if (right < endpos && !less(&h[child], &h[right])) child = right;
        h[pos] = h[child];
        pos = child;
        child = 2 * pos + 1;
    }
    h[pos] = item;
    siftdown(h, startpos, pos);
}

static void heap_push(HeapEnt *h, int *n, HeapEnt e) { h[*n] = e; (*n)++; siftdown(h, 0, *n - 1); }

static void heap_pop(HeapEnt *h, int *n) {
    HeapEnt last = h[--(*n)];
    if (*n) { h[0] = last; siftup(h, *n, 0); }
}

static int axis_val(const Item *it, int axis) {
    return axis == 0 ? (it->key >> 12) & 63 : axis == 1 ? (it->key >> 6) & 63 : it->key & 63;
}

/* stable merge sort of perm[start .. start+len) by the value of one axis */
static void msort(int *perm, int *tmp, const Item *items, int len, int axis) {
    if (len < 2) return;
    int mid = len / 2;
    msort(perm, tmp, items, mid, axis);
    msort(perm + mid, tmp, items, len - mid, axis);
    int i = 0, j = mid, k = 0;
    while (i < mid && j < len) {
        if (axis_val(&items[perm[j]], axis) < axis_val(&items[perm[i]], axis)) tmp[k++] = perm[j++];
        else tmp[k++] = perm[i++];
    }
    while (i < mid) tmp[k++] = perm[i++];
    while (j < len) tmp[k++] = perm[j++];
    memcpy(perm, tmp, sizeof(int) * len);
}

static HeapEnt make_box(const Item *items, const int *perm, int start, int len, int *serial) {
    long long count = 0;
    int best_axis = 0, best_range = 0;
    for (int i = 0; i < len; i++) count += items[perm[start + i]].count;
    for (int axis = 0; axis < 3; axis++) {
        int lo = 99, hi = -1;
        for (int i = 0; i < len; i++) {
            int v = axis_val(&items[perm[start + i]], axis);
            if (v < lo) lo = v;
            if (v > hi) hi = v;
        }
        if (hi - lo > best_range) { best_axis = axis; best_range = hi - lo; }
    }
    HeapEnt e;
    e.neg = -(count * best_range);
    e.serial = (*serial)++;
    e.axis = best_axis; e.start = start; e.len = len;
    return e;
}

/* Quantize w*h RGB pixels to <= 256 colors. pal: 768 bytes, idx: w*h bytes. Returns palette size. */
static int quantize(const uint8_t *img, size_t npix, uint8_t *pal, uint8_t *idx) {
    const int NB = 1 << 18;
    uint32_t *cnt = (uint32_t *)calloc(NB, sizeof(uint32_t));
    uint64_t *sums = (uint64_t *)calloc((size_t)NB * 3, sizeof(uint64_t));
    uint8_t *listed = (uint8_t *)calloc(NB, 1);
    uint8_t *lookup = (uint8_t *)malloc(NB);
    int nitems = 0;
    Item *items = NULL;
    int *perm = NULL, *tmp = NULL;
    int ncol = -1;
    if (!cnt || !sums || !listed || !lookup) goto done;
    for (size_t i = 0; i < npix; i++) {
        int r = img[3 * i], g = img[3 * i + 1], b = img[3 * i + 2];
        int key = ((r >> 2) << 12) | ((g >> 2) << 6) | (b >> 2);
        if (cnt[key] == 0) nitems++;
        cnt[key]++;
        sums[3 * (size_t)key] += r; sums[3 * (size_t)key + 1] += g; sums[3 * (size_t)key + 2] += b;
    }
    /* insertion order = first appearance in raster order, like a Python dict */
    items = (Item *)malloc(sizeof(Item) * nitems);
    perm = (int *)malloc(sizeof(int) * nitems);
    tmp = (int *)malloc(sizeof(int) * nitems);
    if (!items || !perm || !tmp) goto done;
    {
        int n = 0;
        for (size_t i = 0; i < npix; i++) {
            int key = ((img[3 * i] >> 2) << 12) | ((img[3 * i + 1] >> 2) << 6) | (img[3 * i + 2] >> 2);
            if (!listed[key]) {
                listed[key] = 1;
                items[n].key = key;
                items[n].count = (int)cnt[key];
                items[n].r = (long long)sums[3 * (size_t)key];
                items[n].g = (long long)sums[3 * (size_t)key + 1];
                items[n].b = (long long)sums[3 * (size_t)key + 2];
                perm[n] = n;
                n++;
            }
        }
    }
    HeapEnt heap[257];
    int hn = 0, serial = 0;
    heap_push(heap, &hn, make_box(items, perm, 0, nitems, &serial));
    while (hn < 256) {
        HeapEnt top = heap[0];
        if (top.neg == 0) break;
        heap_pop(heap, &hn);
        msort(perm + top.start, tmp, items, top.len, top.axis);
        long long total = 0;
        for (int i = 0; i < top.len; i++) total += items[perm[top.start + i]].count;
        long long acc = 0;
        int cut = 1;
        for (int n = 0; n < top.len; n++) {
            acc += items[perm[top.start + n]].count;
            if (2 * acc >= total) {
                cut = n + 1;
                if (cut < 1) cut = 1;
                if (cut > top.len - 1) cut = top.len - 1;
                break;
            }
        }
        heap_push(heap, &hn, make_box(items, perm, top.start, cut, &serial));
        heap_push(heap, &hn, make_box(items, perm, top.start + cut, top.len - cut, &serial));
    }
    for (int index = 0; index < hn; index++) {
        long long n = 0, r = 0, g = 0, b = 0;
        for (int i = 0; i < heap[index].len; i++) {
            const Item *it = &items[perm[heap[index].start + i]];
            n += it->count; r += it->r; g += it->g; b += it->b;
            lookup[it->key] = (uint8_t)index;
        }
        pal[3 * index] = (uint8_t)(r / n); pal[3 * index + 1] = (uint8_t)(g / n); pal[3 * index + 2] = (uint8_t)(b / n);
    }
    for (size_t i = 0; i < npix; i++)
        idx[i] = lookup[((img[3 * i] >> 2) << 12) | ((img[3 * i + 1] >> 2) << 6) | (img[3 * i + 2] >> 2)];
    ncol = hn;
done:
    free(cnt); free(sums); free(listed); free(lookup); free(items); free(perm); free(tmp);
    return ncol;
}

static void rle(Buf *o, const uint8_t *a, int n) {
    int i = 0;
    while (i < n) {
        int j = i;
        while (j < n && a[j] == a[i]) j++;
        int run = j - i;
        char ch = (char)(63 + a[i]);
        if (run > 3) { buf_byte(o, '!'); buf_int(o, run); buf_byte(o, (uint8_t)ch); }
        else for (int k = 0; k < run; k++) buf_byte(o, (uint8_t)ch);
        i = j;
    }
}

EXPORT int render_sixel(const uint8_t *img, int w, int h, uint8_t **out, size_t *out_len) {
    uint8_t pal[768];
    uint8_t *idx = (uint8_t *)malloc((size_t)w * h);
    uint8_t *cols = (uint8_t *)malloc((size_t)256 * w);
    Buf o = {0};
    int rc = -1;
    if (!idx || !cols) goto done;
    int ncol = quantize(img, (size_t)w * h, pal, idx);
    if (ncol < 0) goto done;
    buf_put(&o, "\x1bP0;1;0q\"1;1;", strlen("\x1bP0;1;0q\"1;1;"));
    buf_int(&o, w); buf_byte(&o, ';'); buf_int(&o, h);
    for (int i = 0; i < ncol; i++) {
        buf_byte(&o, '#'); buf_int(&o, i); buf_put(&o, ";2;", 3);
        for (int c = 0; c < 3; c++) {
            buf_int(&o, (200L * pal[3 * i + c] + 255) / 510);
            if (c < 2) buf_byte(&o, ';');
        }
    }
    for (int y0 = 0; y0 < h; y0 += 6) {
        int order[256], used[256] = {0}, nord = 0;
        int rows = h - y0 < 6 ? h - y0 : 6;
        for (int dy = 0; dy < rows; dy++) {
            const uint8_t *src = idx + (size_t)(y0 + dy) * w;
            for (int x = 0; x < w; x++) {
                int ci = src[x];
                if (!used[ci]) { used[ci] = 1; order[nord++] = ci; memset(cols + (size_t)ci * w, 0, w); }
                cols[(size_t)ci * w + x] |= (uint8_t)(1 << dy);
            }
        }
        for (int k = 0; k < nord; k++) {
            int ci = order[k];
            const uint8_t *col = cols + (size_t)ci * w;
            int n = w;
            while (n > 0 && col[n - 1] == 0) n--;
            if (k) buf_byte(&o, '$');
            buf_byte(&o, '#'); buf_int(&o, ci);
            /* the column holds bit masks 0..63 */
            rle(&o, col, n);
        }
        buf_byte(&o, '-');
    }
    buf_put(&o, "\x1b\\", 2);
    if (o.err) goto done;
    *out = o.p; *out_len = o.n; o.p = NULL;
    rc = 0;
done:
    free(idx); free(cols); free(o.p);
    return rc;
}

/* ------------------------------------------------------------------------- */
/* 5. GIF: LZW + frame composition                                           */
/* ------------------------------------------------------------------------- */
/*
 * Decodes LZW data into 'out' (at most 'limit' bytes). Returns the number of bytes
 * produced, or -1 when the stream is corrupt.
 */
EXPORT long gif_lzw(const uint8_t *data, size_t n, int min_code, uint8_t *out, size_t limit) {
    int clear = 1 << min_code, eoi = clear + 1, first_size = min_code + 1;
    static const int MAXC = 4096;
    int16_t prefix[4096];
    uint8_t suffix[4096], first[4096];
    uint16_t length[4096];
    uint8_t tmp[4097];
    for (int i = 0; i < clear; i++) { prefix[i] = -1; suffix[i] = (uint8_t)i; first[i] = (uint8_t)i; length[i] = 1; }
    int size = first_size, nxt = eoi + 1, prev = -1;
    unsigned mask = (1u << size) - 1;
    uint64_t buf = 0;
    int bits = 0;
    size_t produced = 0;
    for (size_t pos = 0; pos < n; pos++) {
        buf |= (uint64_t)data[pos] << bits;
        bits += 8;
        while (bits >= size) {
            int code = (int)(buf & mask);
            buf >>= size; bits -= size;
            if (code == clear) { size = first_size; mask = (1u << size) - 1; nxt = eoi + 1; prev = -1; continue; }
            if (code == eoi) return (long)produced;
            int emit;
            int extra = 0;
            if (prev < 0) {
                if (code >= clear) return -1;
                emit = code;
            } else if (code < nxt) {
                emit = code;
            } else if (code == nxt) {
                emit = prev; extra = 1;                       /* KwKwK: prev + prev[0] */
            } else return -1;
            int len = length[emit] + extra;
            uint8_t *dst = (produced + (size_t)len <= limit) ? out + produced : tmp;
            {
                int p = emit;
                for (int i = length[emit] - 1; i >= 0; i--) { dst[i] = suffix[p]; p = prefix[p]; }
                if (extra) dst[len - 1] = first[emit];
            }
            if (dst == tmp) { size_t room = limit - produced; memcpy(out + produced, tmp, room); produced = limit; }
            else produced += (size_t)len;
            if (prev >= 0 && nxt < MAXC) {
                prefix[nxt] = (int16_t)prev;
                suffix[nxt] = extra ? first[prev] : first[emit];
                first[nxt] = first[prev];
                length[nxt] = (uint16_t)(length[prev] + 1);
                nxt++;
                if (nxt == (1 << size) && size < 12) { size++; mask = (1u << size) - 1; }
            }
            prev = extra ? nxt - 1 : emit;
            if (produced >= limit) return (long)produced;
        }
    }
    return (long)produced;
}

/* Paint one rectangle of an RGB canvas with one color (disposal method 2). */
EXPORT void gif_fill(uint8_t *canvas, int W, int H, int x0, int y0, int x1, int y1, int r, int g, int b) {
    if (x0 < 0) x0 = 0;
    if (y0 < 0) y0 = 0;
    if (x1 > W) x1 = W;
    if (y1 > H) y1 = H;
    for (int y = y0; y < y1; y++) {
        uint8_t *p = canvas + ((size_t)y * W + x0) * 3;
        for (int x = x0; x < x1; x++, p += 3) { p[0] = (uint8_t)r; p[1] = (uint8_t)g; p[2] = (uint8_t)b; }
    }
}

/* Draw one decoded frame (palette indexes) on the canvas. trans < 0 = no transparency. */
EXPORT void gif_draw(uint8_t *canvas, int W, int H, const uint8_t *idx, int left, int top, int fw, int fh,
                     int interlaced, const uint8_t *pal, int trans) {
    int x0 = left, x1 = left + fw < W ? left + fw : W;
    if (x1 <= x0) return;
    int span = x1 - x0;
    int k = 0;
    int passes = interlaced ? 4 : 1;
    static const int start[4] = {0, 4, 2, 1}, step[4] = {8, 8, 4, 2};
    for (int ps = 0; ps < passes; ps++) {
        int s = interlaced ? start[ps] : 0, st = interlaced ? step[ps] : 1;
        for (int y = s; y < fh; y += st, k++) {
            int cy = top + y;
            if (cy >= H) continue;
            const uint8_t *line = idx + (size_t)k * fw;
            uint8_t *dst = canvas + ((size_t)cy * W + x0) * 3;
            for (int x = 0; x < span; x++, dst += 3) {
                int i = line[x];
                if (i == trans) continue;
                dst[0] = pal[3 * i]; dst[1] = pal[3 * i + 1]; dst[2] = pal[3 * i + 2];
            }
        }
    }
}

/* ------------------------------------------------------------------------- */
/* 6. JPEG                                                                   */
/* ------------------------------------------------------------------------- */
static const uint8_t ZZ[64] = {0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48,
                               41, 34, 27, 20, 13, 6, 7, 14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15,
                               23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63};

/* 16-bit lookup: table[next 16 bits] = (code length << 8) | symbol. 0 on success. */
EXPORT int jpeg_huffman_table(const uint8_t *counts, const uint8_t *symbols, int nsym, uint16_t *table) {
    memset(table, 0, 65536 * sizeof(uint16_t));
    int code = 0, k = 0;
    for (int length = 1; length <= 16; length++) {
        for (int i = 0; i < counts[length - 1]; i++) {
            if (k >= nsym) return -1;
            int lo = code << (16 - length), hi = (code + 1) << (16 - length);
            if (hi > 65536) return -1;
            uint16_t e = (uint16_t)((length << 8) | symbols[k]);
            for (int j = lo; j < hi; j++) table[j] = e;
            code++; k++;
        }
        code <<= 1;
    }
    return 0;
}

typedef struct {
    int h, v, bw, bh, bwm, bhm;
    int16_t *coef;
    int pred;
    const uint16_t *dc, *ac;
} JComp;

typedef struct {
    const uint8_t *data;
    size_t len;
    size_t p;
    uint64_t b;
    int c;
    int eobrun;
    int err;
} BitSt;

static inline uint32_t next32(const BitSt *s, size_t p) {
    uint32_t v = 0;
    for (int i = 0; i < 4; i++) v = (v << 8) | (p + i < s->len ? s->data[p + i] : 0);
    return v;
}

#define REFILL()                                                              \
    if (c < 32) {                                                             \
        b = ((b & ((1ULL << c) - 1)) << 32) | next32(st, p);                  \
        c += 32;                                                              \
        p += 4;                                                               \
    }
#define PEEK16(tab) ((tab)[(b >> (c - 16)) & 0xFFFF])

static void j_baseline(BitSt *st, JComp *comp, int off) {
    int16_t *coef = comp->coef;
    const uint16_t *dc = comp->dc, *ac = comp->ac;
    size_t p = st->p;
    uint64_t b = st->b;
    int c = st->c;
    REFILL();
    unsigned e = PEEK16(dc);
    c -= e >> 8;
    int s = e & 255;
    if (s > 16) { st->err = 1; return; }
    if (s) {
        int v = (int)((b >> (c - s)) & ((1ULL << s) - 1));
        c -= s;
        comp->pred += v >= (1 << (s - 1)) ? v : v - (1 << s) + 1;
    }
    coef[off] = (int16_t)comp->pred;
    int k = 1;
    while (k < 64) {
        REFILL();
        e = PEEK16(ac);
        c -= e >> 8;
        int rs = e & 255;
        s = rs & 15;
        if (s == 0) {
            if (rs != 0xF0) break;
            k += 16;
            continue;
        }
        k += rs >> 4;
        if (k > 63) break;
        int v = (int)((b >> (c - s)) & ((1ULL << s) - 1));
        c -= s;
        coef[off + ZZ[k]] = (int16_t)(v >= (1 << (s - 1)) ? v : v - (1 << s) + 1);
        k++;
    }
    st->p = p; st->b = b; st->c = c;
}

static void j_dc_first(BitSt *st, JComp *comp, int off, int al) {
    const uint16_t *dc = comp->dc;
    size_t p = st->p;
    uint64_t b = st->b;
    int c = st->c;
    REFILL();
    unsigned e = PEEK16(dc);
    c -= e >> 8;
    int s = e & 255;
    if (s > 16) { st->err = 1; return; }
    if (s) {
        int v = (int)((b >> (c - s)) & ((1ULL << s) - 1));
        c -= s;
        comp->pred += v >= (1 << (s - 1)) ? v : v - (1 << s) + 1;
    }
    comp->coef[off] = (int16_t)(comp->pred * (1 << al));
    st->p = p; st->b = b; st->c = c;
}

static void j_dc_refine(BitSt *st, JComp *comp, int off, int al) {
    size_t p = st->p;
    uint64_t b = st->b;
    int c = st->c;
    REFILL();
    c -= 1;
    if ((b >> c) & 1) comp->coef[off] |= (int16_t)(1 << al);
    st->p = p; st->b = b; st->c = c;
}

static void j_ac_first(BitSt *st, JComp *comp, int off, int ss, int se, int al) {
    if (st->eobrun > 0) { st->eobrun--; return; }
    int16_t *coef = comp->coef;
    const uint16_t *ac = comp->ac;
    size_t p = st->p;
    uint64_t b = st->b;
    int c = st->c;
    int k = ss;
    while (k <= se) {
        REFILL();
        unsigned e = PEEK16(ac);
        c -= e >> 8;
        int rs = e & 255, s = rs & 15, r = rs >> 4;
        if (s == 0) {
            if (r < 15) {
                int n = 1 << r;
                if (r) { n += (int)((b >> (c - r)) & ((1ULL << r) - 1)); c -= r; }
                st->eobrun = n - 1;
                break;
            }
            k += 16;
            continue;
        }
        k += r;
        if (k > se) break;
        int v = (int)((b >> (c - s)) & ((1ULL << s) - 1));
        c -= s;
        if (v < (1 << (s - 1))) v -= (1 << s) - 1;
        coef[off + ZZ[k]] = (int16_t)(v * (1 << al));
        k++;
    }
    st->p = p; st->b = b; st->c = c;
}

static void j_ac_refine(BitSt *st, JComp *comp, int off, int ss, int se, int al) {
    int16_t *coef = comp->coef;
    const uint16_t *ac = comp->ac;
    int p1 = 1 << al, m1 = -p1;
    size_t p = st->p;
    uint64_t b = st->b;
    int c = st->c;
    int k = ss;
    if (st->eobrun == 0) {
        while (k <= se) {
            REFILL();
            unsigned e = PEEK16(ac);
            c -= e >> 8;
            int rs = e & 255, r = rs >> 4, value = 0;
            if (rs & 15) {
                c -= 1;
                value = ((b >> c) & 1) ? p1 : m1;
            } else if (r != 15) {
                int n = 1 << r;
                if (r) { n += (int)((b >> (c - r)) & ((1ULL << r) - 1)); c -= r; }
                st->eobrun = n;
                break;
            }
            while (k <= se) {
                REFILL();
                int z = off + ZZ[k];
                int v = coef[z];
                if (v) {
                    c -= 1;
                    if (((b >> c) & 1) && !(v & p1)) coef[z] = (int16_t)(v >= 0 ? v + p1 : v + m1);
                } else {
                    r -= 1;
                    if (r < 0) break;
                }
                k++;
            }
            if (value && k <= se) coef[off + ZZ[k]] = (int16_t)value;
            k++;
        }
    }
    if (st->eobrun > 0) {
        while (k <= se) {
            REFILL();
            int z = off + ZZ[k];
            int v = coef[z];
            if (v) {
                c -= 1;
                if (((b >> c) & 1) && !(v & p1)) coef[z] = (int16_t)(v >= 0 ? v + p1 : v + m1);
            }
            k++;
        }
        st->eobrun--;
    }
    st->p = p; st->b = b; st->c = c;
}

/*
 * Entropy-decode one scan. 'data' holds all restart intervals (already unstuffed and
 * concatenated), lens[i] is the size of interval i. 'sel' lists the components of
 * the scan (indexes into comps). Returns 0, or -1 on corrupt input.
 */
EXPORT int jpeg_scan(const uint8_t *data, const int *lens, int nchunks, int mcus_x, int mcus_y,
                     JComp *comps, const int *sel, int nsel, int ri, int progressive,
                     int ss, int se, int ah, int al) {
    if (nsel < 1 || nsel > 4) return -1;
    if (se > 63 || ss > se || ss < 0 || al > 13) return -1;
    JComp *first = &comps[sel[0]];
    int single = nsel == 1;
    for (int i = 0; i < nsel; i++) {
        JComp *sc = &comps[sel[i]];
        if (!progressive) { if (!sc->dc || !sc->ac) return -1; }
        else if (ss == 0) { if (ah == 0 && !sc->dc) return -1; }
        else if (!sc->ac) return -1;
    }
    long total = single ? (long)first->bw * first->bh : (long)mcus_x * mcus_y;
    long interval = ri ? ri : total;
    long mcu = 0;
    size_t base = 0;
    BitSt st;
    for (int ch = 0; ch < nchunks; ch++) {
        if (mcu >= total) break;
        st.data = data + base; st.len = (size_t)lens[ch]; st.p = 0; st.b = 0; st.c = 0; st.eobrun = 0; st.err = 0;
        base += (size_t)lens[ch];
        for (int i = 0; i < nsel; i++) comps[sel[i]].pred = 0;
        long end = mcu + interval < total ? mcu + interval : total;
#define HANDLE(sc, off)                                                                   \
        do {                                                                              \
            if (!progressive) j_baseline(&st, sc, off);                                   \
            else if (ss == 0) { if (ah == 0) j_dc_first(&st, sc, off, al); else j_dc_refine(&st, sc, off, al); } \
            else if (ah == 0) j_ac_first(&st, sc, off, ss, se, al);                       \
            else j_ac_refine(&st, sc, off, ss, se, al);                                   \
        } while (0)
        if (single) {
            while (mcu < end) {
                long row = mcu / first->bw, col = mcu % first->bw;
                HANDLE(first, (int)((row * first->bwm + col) * 64));
                if (st.err) return -1;
                mcu++;
            }
        } else {
            while (mcu < end) {
                int mrow = (int)(mcu / mcus_x), mcol = (int)(mcu % mcus_x);
                for (int i = 0; i < nsel; i++) {
                    JComp *sc = &comps[sel[i]];
                    for (int j = 0; j < sc->v; j++) {
                        int bs = (mrow * sc->v + j) * sc->bwm + mcol * sc->h;
                        for (int ii = 0; ii < sc->h; ii++) HANDLE(sc, (bs + ii) * 64);
                    }
                }
                if (st.err) return -1;
                mcu++;
            }
        }
    }
    return 0;
}

typedef struct { double K[8]; double m2[4]; double m4[16]; } JConst;

static inline void idct8(double *o, double x0, double x1, double x2, double x3, double x4, double x5, double x6,
                         double x7, const double *K) {
    double K1 = K[1], K2 = K[2], K3 = K[3], K4 = K[4], K5 = K[5], K6 = K[6], K7 = K[7];
    double a = x0 * K4;
    double e0 = a + x2 * K2 + x4 * K4 + x6 * K6;
    double e1 = a + x2 * K6 - x4 * K4 - x6 * K2;
    double e2 = a - x2 * K6 - x4 * K4 + x6 * K2;
    double e3 = a - x2 * K2 + x4 * K4 - x6 * K6;
    double o0 = x1 * K1 + x3 * K3 + x5 * K5 + x7 * K7;
    double o1 = x1 * K3 - x3 * K7 - x5 * K1 - x7 * K5;
    double o2 = x1 * K5 - x3 * K1 + x5 * K7 + x7 * K3;
    double o3 = x1 * K7 - x3 * K5 + x5 * K3 - x7 * K1;
    o[0] = e0 + o0; o[1] = e1 + o1; o[2] = e2 + o2; o[3] = e3 + o3;
    o[4] = e3 - o3; o[5] = e2 - o2; o[6] = e1 - o1; o[7] = e0 - o0;
}

static inline uint8_t to_byte(double v) {
    double t = v + 128.5;
    if (t < 0) return 0;
    if (t >= 255) return 255;
    return (uint8_t)(int)t;
}

/* Dequantize + inverse DCT of one block into an n x n square of 'dst' (n = 8, 4, 2, 1). */
static void jblock(const int16_t *blk, const int *qt, int n, uint8_t *dst, int stride, const JConst *kc) {
    int flat = 1;
    for (int i = 1; i < 64; i++) if (blk[i]) { flat = 0; break; }
    if (n == 1 || flat) {
        uint8_t v = to_byte((double)(blk[0] * qt[0]) / 8);
        for (int y = 0; y < n; y++) memset(dst + (size_t)y * stride, v, n);
        return;
    }
    if (n == 8) {
        double tmp[8][8], col[8], res[8];
        for (int v = 0; v < 8; v++) {
            double q[8];
            int any = 0;
            for (int u = 0; u < 8; u++) { q[u] = (double)(blk[8 * v + u] * qt[8 * v + u]); if (u && q[u] != 0) any = 1; }
            if (any) idct8(tmp[v], q[0], q[1], q[2], q[3], q[4], q[5], q[6], q[7], kc->K);
            else for (int x = 0; x < 8; x++) tmp[v][x] = q[0] * kc->K[4];
        }
        for (int x = 0; x < 8; x++) {
            for (int v = 0; v < 8; v++) col[v] = tmp[v][x];
            idct8(res, col[0], col[1], col[2], col[3], col[4], col[5], col[6], col[7], kc->K);
            for (int y = 0; y < 8; y++) dst[(size_t)y * stride + x] = to_byte(res[y]);
        }
        return;
    }
    const double *m = n == 4 ? kc->m4 : kc->m2;
    double f[4][4], t[4][4];
    for (int v = 0; v < n; v++) for (int u = 0; u < n; u++) f[v][u] = (double)(blk[8 * v + u] * qt[8 * v + u]);
    for (int v = 0; v < n; v++)
        for (int x = 0; x < n; x++) {
            double s = m[x * n + 0] * f[v][0];
            for (int u = 1; u < n; u++) s = s + m[x * n + u] * f[v][u];
            t[v][x] = s;
        }
    for (int y = 0; y < n; y++)
        for (int x = 0; x < n; x++) {
            double s = m[y * n + 0] * t[0][x];
            for (int v = 1; v < n; v++) s = s + m[y * n + v] * t[v][x];
            dst[(size_t)y * stride + x] = to_byte(s);
        }
}

static inline uint8_t clamp_idx(int v) { return v < 0 ? 0 : v > 255 ? 255 : (uint8_t)v; }

/*
 * IDCT of every component, chroma upsampling and color conversion.
 * qts: ncomp tables of 64 ints (natural order). mode: 0 = one component, 1 = plain RGB, 2 = YCbCr.
 * out: out_w*out_h*3 bytes. Returns 0 or -1.
 */
EXPORT int jpeg_output(const JComp *comps, int ncomp, const int *qts, int n, int out_w, int out_h, int hmax,
                       int vmax, int mode, const JConst *kc, const int *cr_r, const int *cb_b,
                       const int *cb_g, const int *cr_g, uint8_t *out) {
    uint8_t *planes[4] = {0};
    int pw[4], ph[4];
    int rc = -1;
    for (int ci = 0; ci < ncomp; ci++) {
        const JComp *cp = &comps[ci];
        pw[ci] = cp->bwm * n; ph[ci] = cp->bhm * n;
        planes[ci] = (uint8_t *)malloc((size_t)pw[ci] * ph[ci]);
        if (!planes[ci]) goto done;
        for (int br = 0; br < cp->bhm; br++)
            for (int bc = 0; bc < cp->bwm; bc++)
                jblock(cp->coef + ((size_t)br * cp->bwm + bc) * 64, qts + 64 * ci, n,
                       planes[ci] + (size_t)br * n * pw[ci] + (size_t)bc * n, pw[ci], kc);
    }
    for (int y = 0; y < out_h; y++) {
        const uint8_t *src[4];
        int sx_mul[4];
        for (int ci = 0; ci < ncomp; ci++) {
            int sy = y * comps[ci].v / vmax;
            if (sy >= ph[ci]) sy = ph[ci] - 1;
            src[ci] = planes[ci] + (size_t)sy * pw[ci];
            sx_mul[ci] = comps[ci].h;
        }
        uint8_t *o = out + (size_t)y * out_w * 3;
        for (int x = 0; x < out_w; x++, o += 3) {
            int v[4] = {0, 0, 0, 0};
            for (int ci = 0; ci < ncomp; ci++) {
                int sx = x * sx_mul[ci] / hmax;
                if (sx >= pw[ci]) sx = pw[ci] - 1;
                v[ci] = src[ci][sx];
            }
            if (mode == 0) { o[0] = o[1] = o[2] = (uint8_t)v[0]; }
            else if (mode == 1) { o[0] = (uint8_t)v[0]; o[1] = (uint8_t)v[1]; o[2] = (uint8_t)v[2]; }
            else {
                int Y = v[0], cb = v[1], cr = v[2];
                o[0] = clamp_idx(Y + cr_r[cr]);
                o[1] = clamp_idx(Y + cb_g[cb] + cr_g[cr]);
                o[2] = clamp_idx(Y + cb_b[cb]);
            }
        }
    }
    rc = 0;
done:
    for (int ci = 0; ci < 4; ci++) free(planes[ci]);
    return rc;
}

/* ------------------------------------------------------------------------- */
/* 7. helper: "raw PNG" scanlines (filter byte 0 + RGB) for kitty / iterm2   */
/* ------------------------------------------------------------------------- */
EXPORT void png_raw_rows(const uint8_t *rgb, int w, int h, uint8_t *out) {
    size_t stride = (size_t)w * 3;
    for (int y = 0; y < h; y++) {
        out[(size_t)y * (stride + 1)] = 0;
        memcpy(out + (size_t)y * (stride + 1) + 1, rgb + (size_t)y * stride, stride);
    }
}

/* ------------------------------------------------------------------------- */
/* 8. EXIF orientation: move pixels so the picture is shown upright          */
/* ------------------------------------------------------------------------- */
/* ------------------------------------------------------------------------- */
/* WebP lossy: a VP8 key frame (RFC 6386) -> RGB.                            */
/* A port of _vp8_decode() / _vp8_to_rgb() of imgterm.py, integer maths      */
/* only, so the pixels are the same as the Python code (and as libwebp).     */
/* Returns 0, or a negative number when the data is damaged: Python then     */
/* decodes it again (slowly) to give the exact error message.                */
/* ------------------------------------------------------------------------- */
static const uint8_t kVp8Zigzag[16] = {0, 1, 4, 8, 5, 2, 3, 6, 9, 12, 13, 10, 7, 11, 14, 15};
static const uint8_t kVp8Bands[17] = {0, 1, 2, 3, 6, 4, 5, 6, 6, 6, 6, 6, 6, 6, 6, 7, 0};
static const uint8_t kVp8Cat3[] = {173, 148, 140, 0};
static const uint8_t kVp8Cat4[] = {176, 155, 140, 135, 0};
static const uint8_t kVp8Cat5[] = {180, 157, 141, 134, 130, 0};
static const uint8_t kVp8Cat6[] = {254, 254, 243, 230, 196, 177, 153, 140, 133, 130, 129, 0};
static const uint8_t *const kVp8Cats[4] = {kVp8Cat3, kVp8Cat4, kVp8Cat5, kVp8Cat6};
static const int8_t kVp8BTree[18] = {0, 1, -1, 2, -2, 3, 4, 6, -3, 5, -4, -5, -6, 7, -7, 8, -8, -9};

static const uint8_t kVp8CoefProba[1056] = {
    128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128,
    128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 253, 136, 254, 255, 228, 219, 128,
    128, 128, 128, 128, 189, 129, 242, 255, 227, 213, 255, 219, 128, 128, 128, 106, 126, 227, 252, 214,
    209, 255, 255, 128, 128, 128, 1, 98, 248, 255, 236, 226, 255, 255, 128, 128, 128, 181, 133, 238,
    254, 221, 234, 255, 154, 128, 128, 128, 78, 134, 202, 247, 198, 180, 255, 219, 128, 128, 128, 1,
    185, 249, 255, 243, 255, 128, 128, 128, 128, 128, 184, 150, 247, 255, 236, 224, 128, 128, 128, 128,
    128, 77, 110, 216, 255, 236, 230, 128, 128, 128, 128, 128, 1, 101, 251, 255, 241, 255, 128, 128,
    128, 128, 128, 170, 139, 241, 252, 236, 209, 255, 255, 128, 128, 128, 37, 116, 196, 243, 228, 255,
    255, 255, 128, 128, 128, 1, 204, 254, 255, 245, 255, 128, 128, 128, 128, 128, 207, 160, 250, 255,
    238, 128, 128, 128, 128, 128, 128, 102, 103, 231, 255, 211, 171, 128, 128, 128, 128, 128, 1, 152,
    252, 255, 240, 255, 128, 128, 128, 128, 128, 177, 135, 243, 255, 234, 225, 128, 128, 128, 128, 128,
    80, 129, 211, 255, 194, 224, 128, 128, 128, 128, 128, 1, 1, 255, 128, 128, 128, 128, 128, 128,
    128, 128, 246, 1, 255, 128, 128, 128, 128, 128, 128, 128, 128, 255, 128, 128, 128, 128, 128, 128,
    128, 128, 128, 128, 198, 35, 237, 223, 193, 187, 162, 160, 145, 155, 62, 131, 45, 198, 221, 172,
    176, 220, 157, 252, 221, 1, 68, 47, 146, 208, 149, 167, 221, 162, 255, 223, 128, 1, 149, 241,
    255, 221, 224, 255, 255, 128, 128, 128, 184, 141, 234, 253, 222, 220, 255, 199, 128, 128, 128, 81,
    99, 181, 242, 176, 190, 249, 202, 255, 255, 128, 1, 129, 232, 253, 214, 197, 242, 196, 255, 255,
    128, 99, 121, 210, 250, 201, 198, 255, 202, 128, 128, 128, 23, 91, 163, 242, 170, 187, 247, 210,
    255, 255, 128, 1, 200, 246, 255, 234, 255, 128, 128, 128, 128, 128, 109, 178, 241, 255, 231, 245,
    255, 255, 128, 128, 128, 44, 130, 201, 253, 205, 192, 255, 255, 128, 128, 128, 1, 132, 239, 251,
    219, 209, 255, 165, 128, 128, 128, 94, 136, 225, 251, 218, 190, 255, 255, 128, 128, 128, 22, 100,
    174, 245, 186, 161, 255, 199, 128, 128, 128, 1, 182, 249, 255, 232, 235, 128, 128, 128, 128, 128,
    124, 143, 241, 255, 227, 234, 128, 128, 128, 128, 128, 35, 77, 181, 251, 193, 211, 255, 205, 128,
    128, 128, 1, 157, 247, 255, 236, 231, 255, 255, 128, 128, 128, 121, 141, 235, 255, 225, 227, 255,
    255, 128, 128, 128, 45, 99, 188, 251, 195, 217, 255, 224, 128, 128, 128, 1, 1, 251, 255, 213,
    255, 128, 128, 128, 128, 128, 203, 1, 248, 255, 255, 128, 128, 128, 128, 128, 128, 137, 1, 177,
    255, 224, 255, 128, 128, 128, 128, 128, 253, 9, 248, 251, 207, 208, 255, 192, 128, 128, 128, 175,
    13, 224, 243, 193, 185, 249, 198, 255, 255, 128, 73, 17, 171, 221, 161, 179, 236, 167, 255, 234,
    128, 1, 95, 247, 253, 212, 183, 255, 255, 128, 128, 128, 239, 90, 244, 250, 211, 209, 255, 255,
    128, 128, 128, 155, 77, 195, 248, 188, 195, 255, 255, 128, 128, 128, 1, 24, 239, 251, 218, 219,
    255, 205, 128, 128, 128, 201, 51, 219, 255, 196, 186, 128, 128, 128, 128, 128, 69, 46, 190, 239,
    201, 218, 255, 228, 128, 128, 128, 1, 191, 251, 255, 255, 128, 128, 128, 128, 128, 128, 223, 165,
    249, 255, 213, 255, 128, 128, 128, 128, 128, 141, 124, 248, 255, 255, 128, 128, 128, 128, 128, 128,
    1, 16, 248, 255, 255, 128, 128, 128, 128, 128, 128, 190, 36, 230, 255, 236, 255, 128, 128, 128,
    128, 128, 149, 1, 255, 128, 128, 128, 128, 128, 128, 128, 128, 1, 226, 255, 128, 128, 128, 128,
    128, 128, 128, 128, 247, 192, 255, 128, 128, 128, 128, 128, 128, 128, 128, 240, 128, 255, 128, 128,
    128, 128, 128, 128, 128, 128, 1, 134, 252, 255, 255, 128, 128, 128, 128, 128, 128, 213, 62, 250,
    255, 255, 128, 128, 128, 128, 128, 128, 55, 93, 255, 128, 128, 128, 128, 128, 128, 128, 128, 128,
    128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128,
    128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 128, 202, 24, 213, 235, 186, 191, 220, 160,
    240, 175, 255, 126, 38, 182, 232, 169, 184, 228, 174, 255, 187, 128, 61, 46, 138, 219, 151, 178,
    240, 170, 255, 216, 128, 1, 112, 230, 250, 199, 191, 247, 159, 255, 255, 128, 166, 109, 228, 252,
    211, 215, 255, 174, 128, 128, 128, 39, 77, 162, 232, 172, 180, 245, 178, 255, 255, 128, 1, 52,
    220, 246, 198, 199, 249, 220, 255, 255, 128, 124, 74, 191, 243, 183, 193, 250, 221, 255, 255, 128,
    24, 71, 130, 219, 154, 170, 243, 182, 255, 255, 128, 1, 182, 225, 249, 219, 240, 255, 224, 128,
    128, 128, 149, 150, 226, 252, 216, 205, 255, 171, 128, 128, 128, 28, 108, 170, 242, 183, 194, 254,
    223, 255, 255, 128, 1, 81, 230, 252, 204, 203, 255, 192, 128, 128, 128, 123, 102, 209, 247, 188,
    196, 255, 233, 128, 128, 128, 20, 95, 153, 243, 164, 173, 255, 203, 128, 128, 128, 1, 222, 248,
    255, 216, 213, 128, 128, 128, 128, 128, 168, 175, 246, 252, 235, 205, 255, 255, 128, 128, 128, 47,
    116, 215, 255, 211, 212, 255, 255, 128, 128, 128, 1, 121, 236, 253, 212, 214, 255, 255, 128, 128,
    128, 141, 84, 213, 252, 201, 202, 255, 219, 128, 128, 128, 42, 80, 160, 240, 162, 185, 255, 205,
    128, 128, 128, 1, 1, 255, 128, 128, 128, 128, 128, 128, 128, 128, 244, 1, 255, 128, 128, 128,
    128, 128, 128, 128, 128, 238, 1, 255, 128, 128, 128, 128, 128, 128, 128, 128
};
static const uint8_t kVp8CoefUpdate[1056] = {
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 176, 246, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 223, 241, 252, 255, 255, 255, 255, 255, 255, 255, 255, 249, 253, 253, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 244, 252, 255, 255, 255, 255, 255, 255, 255, 255, 234, 254, 254,
    255, 255, 255, 255, 255, 255, 255, 255, 253, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    246, 254, 255, 255, 255, 255, 255, 255, 255, 255, 239, 253, 254, 255, 255, 255, 255, 255, 255, 255,
    255, 254, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 248, 254, 255, 255, 255, 255, 255,
    255, 255, 255, 251, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 253, 254, 255, 255, 255, 255, 255, 255, 255, 255, 251, 254, 254, 255,
    255, 255, 255, 255, 255, 255, 255, 254, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 254,
    253, 255, 254, 255, 255, 255, 255, 255, 255, 250, 255, 254, 255, 254, 255, 255, 255, 255, 255, 255,
    254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 217, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 225, 252, 241, 253, 255,
    255, 254, 255, 255, 255, 255, 234, 250, 241, 250, 253, 255, 253, 254, 255, 255, 255, 255, 254, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 223, 254, 254, 255, 255, 255, 255, 255, 255, 255, 255, 238,
    253, 254, 254, 255, 255, 255, 255, 255, 255, 255, 255, 248, 254, 255, 255, 255, 255, 255, 255, 255,
    255, 249, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 253, 255, 255, 255, 255, 255, 255, 255, 255, 255, 247, 254, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 253, 254, 255,
    255, 255, 255, 255, 255, 255, 255, 252, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 254, 254, 255, 255, 255, 255, 255, 255, 255, 255,
    253, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 254, 253, 255, 255, 255, 255, 255, 255, 255, 255, 250, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 186, 251, 250, 255, 255, 255, 255, 255, 255, 255, 255, 234,
    251, 244, 254, 255, 255, 255, 255, 255, 255, 255, 251, 251, 243, 253, 254, 255, 254, 255, 255, 255,
    255, 255, 253, 254, 255, 255, 255, 255, 255, 255, 255, 255, 236, 253, 254, 255, 255, 255, 255, 255,
    255, 255, 255, 251, 253, 253, 254, 254, 255, 255, 255, 255, 255, 255, 255, 254, 254, 255, 255, 255,
    255, 255, 255, 255, 255, 254, 254, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 254, 254,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 248, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 250, 254, 252, 254, 255, 255, 255, 255, 255, 255, 255, 248, 254, 249, 253, 255, 255,
    255, 255, 255, 255, 255, 255, 253, 253, 255, 255, 255, 255, 255, 255, 255, 255, 246, 253, 253, 255,
    255, 255, 255, 255, 255, 255, 255, 252, 254, 251, 254, 254, 255, 255, 255, 255, 255, 255, 255, 254,
    252, 255, 255, 255, 255, 255, 255, 255, 255, 248, 254, 253, 255, 255, 255, 255, 255, 255, 255, 255,
    253, 255, 254, 254, 255, 255, 255, 255, 255, 255, 255, 255, 251, 254, 255, 255, 255, 255, 255, 255,
    255, 255, 245, 251, 254, 255, 255, 255, 255, 255, 255, 255, 255, 253, 253, 254, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 251, 253, 255, 255, 255, 255, 255, 255, 255, 255, 252, 253, 254, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 252, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 249, 255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 254, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 253, 255, 255, 255, 255, 255, 255, 255,
    255, 250, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 254, 255, 255, 255, 255, 255,
    255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255, 255
};
static const uint8_t kVp8BModeProba[900] = {
    231, 120, 48, 89, 115, 113, 120, 152, 112, 152, 179, 64, 126, 170, 118, 46, 70, 95,
    175, 69, 143, 80, 85, 82, 72, 155, 103, 56, 58, 10, 171, 218, 189, 17, 13, 152,
    114, 26, 17, 163, 44, 195, 21, 10, 173, 121, 24, 80, 195, 26, 62, 44, 64, 85,
    144, 71, 10, 38, 171, 213, 144, 34, 26, 170, 46, 55, 19, 136, 160, 33, 206, 71,
    63, 20, 8, 114, 114, 208, 12, 9, 226, 81, 40, 11, 96, 182, 84, 29, 16, 36,
    134, 183, 89, 137, 98, 101, 106, 165, 148, 72, 187, 100, 130, 157, 111, 32, 75, 80,
    66, 102, 167, 99, 74, 62, 40, 234, 128, 41, 53, 9, 178, 241, 141, 26, 8, 107,
    74, 43, 26, 146, 73, 166, 49, 23, 157, 65, 38, 105, 160, 51, 52, 31, 115, 128,
    104, 79, 12, 27, 217, 255, 87, 17, 7, 87, 68, 71, 44, 114, 51, 15, 186, 23,
    47, 41, 14, 110, 182, 183, 21, 17, 194, 66, 45, 25, 102, 197, 189, 23, 18, 22,
    88, 88, 147, 150, 42, 46, 45, 196, 205, 43, 97, 183, 117, 85, 38, 35, 179, 61,
    39, 53, 200, 87, 26, 21, 43, 232, 171, 56, 34, 51, 104, 114, 102, 29, 93, 77,
    39, 28, 85, 171, 58, 165, 90, 98, 64, 34, 22, 116, 206, 23, 34, 43, 166, 73,
    107, 54, 32, 26, 51, 1, 81, 43, 31, 68, 25, 106, 22, 64, 171, 36, 225, 114,
    34, 19, 21, 102, 132, 188, 16, 76, 124, 62, 18, 78, 95, 85, 57, 50, 48, 51,
    193, 101, 35, 159, 215, 111, 89, 46, 111, 60, 148, 31, 172, 219, 228, 21, 18, 111,
    112, 113, 77, 85, 179, 255, 38, 120, 114, 40, 42, 1, 196, 245, 209, 10, 25, 109,
    88, 43, 29, 140, 166, 213, 37, 43, 154, 61, 63, 30, 155, 67, 45, 68, 1, 209,
    100, 80, 8, 43, 154, 1, 51, 26, 71, 142, 78, 78, 16, 255, 128, 34, 197, 171,
    41, 40, 5, 102, 211, 183, 4, 1, 221, 51, 50, 17, 168, 209, 192, 23, 25, 82,
    138, 31, 36, 171, 27, 166, 38, 44, 229, 67, 87, 58, 169, 82, 115, 26, 59, 179,
    63, 59, 90, 180, 59, 166, 93, 73, 154, 40, 40, 21, 116, 143, 209, 34, 39, 175,
    47, 15, 16, 183, 34, 223, 49, 45, 183, 46, 17, 33, 183, 6, 98, 15, 32, 183,
    57, 46, 22, 24, 128, 1, 54, 17, 37, 65, 32, 73, 115, 28, 128, 23, 128, 205,
    40, 3, 9, 115, 51, 192, 18, 6, 223, 87, 37, 9, 115, 59, 77, 64, 21, 47,
    104, 55, 44, 218, 9, 54, 53, 130, 226, 64, 90, 70, 205, 40, 41, 23, 26, 57,
    54, 57, 112, 184, 5, 41, 38, 166, 213, 30, 34, 26, 133, 152, 116, 10, 32, 134,
    39, 19, 53, 221, 26, 114, 32, 73, 255, 31, 9, 65, 234, 2, 15, 1, 118, 73,
    75, 32, 12, 51, 192, 255, 160, 43, 51, 88, 31, 35, 67, 102, 85, 55, 186, 85,
    56, 21, 23, 111, 59, 205, 45, 37, 192, 55, 38, 70, 124, 73, 102, 1, 34, 98,
    125, 98, 42, 88, 104, 85, 117, 175, 82, 95, 84, 53, 89, 128, 100, 113, 101, 45,
    75, 79, 123, 47, 51, 128, 81, 171, 1, 57, 17, 5, 71, 102, 57, 53, 41, 49,
    38, 33, 13, 121, 57, 73, 26, 1, 85, 41, 10, 67, 138, 77, 110, 90, 47, 114,
    115, 21, 2, 10, 102, 255, 166, 23, 6, 101, 29, 16, 10, 85, 128, 101, 196, 26,
    57, 18, 10, 102, 102, 213, 34, 20, 43, 117, 20, 15, 36, 163, 128, 68, 1, 26,
    102, 61, 71, 37, 34, 53, 31, 243, 192, 69, 60, 71, 38, 73, 119, 28, 222, 37,
    68, 45, 128, 34, 1, 47, 11, 245, 171, 62, 17, 19, 70, 146, 85, 55, 62, 70,
    37, 43, 37, 154, 100, 163, 85, 160, 1, 63, 9, 92, 136, 28, 64, 32, 201, 85,
    75, 15, 9, 9, 64, 255, 184, 119, 16, 86, 6, 28, 5, 64, 255, 25, 248, 1,
    56, 8, 17, 132, 137, 255, 55, 116, 128, 58, 15, 20, 82, 135, 57, 26, 121, 40,
    164, 50, 31, 137, 154, 133, 25, 35, 218, 51, 103, 44, 131, 131, 123, 31, 6, 158,
    86, 40, 64, 135, 148, 224, 45, 183, 128, 22, 26, 17, 131, 240, 154, 14, 1, 209,
    45, 16, 21, 91, 64, 222, 7, 1, 197, 56, 21, 39, 155, 60, 138, 23, 102, 213,
    83, 12, 13, 54, 192, 255, 68, 47, 28, 85, 26, 85, 85, 128, 128, 32, 146, 171,
    18, 11, 7, 63, 144, 171, 4, 4, 246, 35, 27, 10, 146, 174, 171, 12, 26, 128,
    190, 80, 35, 99, 180, 80, 126, 54, 45, 85, 126, 47, 87, 176, 51, 41, 20, 32,
    101, 75, 128, 139, 118, 146, 116, 128, 85, 56, 41, 15, 176, 236, 85, 37, 9, 62,
    71, 30, 17, 119, 118, 255, 17, 18, 138, 101, 38, 60, 138, 55, 70, 43, 26, 142,
    146, 36, 19, 30, 171, 255, 97, 27, 20, 138, 45, 61, 62, 219, 1, 81, 188, 64,
    32, 41, 20, 117, 151, 142, 20, 21, 163, 112, 19, 12, 61, 195, 128, 48, 4, 24
};
static const uint8_t kVp8DcQ[128] = {
    4, 5, 6, 7, 8, 9, 10, 10, 11, 12, 13, 14, 15, 16, 17, 17, 18, 19, 20, 20,
    21, 21, 22, 22, 23, 23, 24, 25, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36,
    37, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 46, 47, 48, 49, 50, 51, 52, 53, 54,
    55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74,
    75, 76, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 91, 93, 95, 96,
    98, 100, 101, 102, 104, 106, 108, 110, 112, 114, 116, 118, 122, 124, 126, 128, 130, 132, 134, 136,
    138, 140, 143, 145, 148, 151, 154, 157
};
static const uint16_t kVp8AcQ[128] = {
    4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23,
    24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43,
    44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 60, 62, 64, 66, 68,
    70, 72, 74, 76, 78, 80, 82, 84, 86, 88, 90, 92, 94, 96, 98, 100, 102, 104, 106, 108,
    110, 112, 114, 116, 119, 122, 125, 128, 131, 134, 137, 140, 143, 146, 149, 152, 155, 158, 161, 164,
    167, 170, 173, 177, 181, 185, 189, 193, 197, 201, 205, 209, 213, 217, 221, 225, 229, 234, 239, 245,
    249, 254, 259, 264, 269, 274, 279, 284
};


typedef struct {
    const uint8_t *p, *end;
    uint64_t value;
    int range, bits, eof;
} Vp8Bits;

static void vb_init(Vp8Bits *b, const uint8_t *p, size_t n) {
    b->p = p; b->end = p + n;
    b->value = 0; b->range = 254; b->bits = -8; b->eof = 0;
}

static void vb_load(Vp8Bits *b) {
    if (b->end - b->p >= 4) {
        b->value = (b->value << 32) | ((uint64_t)b->p[0] << 24) | ((uint64_t)b->p[1] << 16)
                 | ((uint64_t)b->p[2] << 8) | (uint64_t)b->p[3];
        b->p += 4;
        b->bits += 32;
    } else if (b->p < b->end) {
        b->value = (b->value << 8) | *b->p++;
        b->bits += 8;
    } else if (!b->eof) {
        b->value <<= 8;
        b->bits += 8;
        b->eof = 1;
    } else {
        b->bits = 0;
    }
}

static int vb_bit(Vp8Bits *b, int prob) {
    if (b->bits < 0) vb_load(b);
    int rng = b->range, pos = b->bits, bit;
    uint32_t split = ((uint32_t)rng * (uint32_t)prob) >> 8;
    if ((b->value >> pos) > split) {
        rng -= (int)split;
        b->value -= (uint64_t)(split + 1) << pos;
        bit = 1;
    } else {
        rng = (int)split + 1;
        bit = 0;
    }
    int shift = 0;
    while (rng < 128) { rng <<= 1; shift++; }
    b->range = rng - 1;
    b->bits = pos - shift;
    return bit;
}

static int vb_bits(Vp8Bits *b, int n) {
    int v = 0;
    while (n-- > 0) v = (v << 1) | vb_bit(b, 128);
    return v;
}

static int vb_signed(Vp8Bits *b, int n) {
    int v = vb_bits(b, n);
    return vb_bit(b, 128) ? -v : v;
}

static int vp8_large(Vp8Bits *br, const uint8_t *p) {
    int v;
    if (!vb_bit(br, p[3])) {
        if (!vb_bit(br, p[4])) return 2;
        return 3 + vb_bit(br, p[5]);
    }
    if (!vb_bit(br, p[6])) {
        if (!vb_bit(br, p[7])) return 5 + vb_bit(br, 159);
        v = 7 + 2 * vb_bit(br, 165);
        return v + vb_bit(br, 145);
    }
    int b1 = vb_bit(br, p[8]);
    int b0 = vb_bit(br, p[9 + b1]);
    int cat = 2 * b1 + b0;
    v = 0;
    for (const uint8_t *t = kVp8Cats[cat]; *t; t++) v += v + vb_bit(br, *t);
    return v + 3 + (8 << cat);
}

/* prob = the [8 bands][3 contexts][11] table of one block type */
static int vp8_coeffs(Vp8Bits *br, uint8_t (*prob)[3][11], int ctx, const int *dq, int n, int *out) {
    const uint8_t *p = prob[kVp8Bands[n]][ctx];
    while (n < 16) {
        if (!vb_bit(br, p[0])) return n;
        while (!vb_bit(br, p[1])) {
            n++;
            p = prob[kVp8Bands[n]][0];
            if (n == 16) return 16;
        }
        int v;
        if (!vb_bit(br, p[2])) {
            v = 1;
            p = prob[kVp8Bands[n + 1]][1];
        } else {
            v = vp8_large(br, p);
            p = prob[kVp8Bands[n + 1]][2];
        }
        out[kVp8Zigzag[n]] = (vb_bit(br, 128) ? -v : v) * dq[n > 0];
        n++;
    }
    return 16;
}

static void vp8_wht(const int *c, int *out) {
    int t[16];
    for (int i = 0; i < 4; i++) {
        int a0 = c[i] + c[12 + i], a1 = c[4 + i] + c[8 + i];
        int a2 = c[4 + i] - c[8 + i], a3 = c[i] - c[12 + i];
        t[i] = a0 + a1; t[8 + i] = a0 - a1; t[4 + i] = a3 + a2; t[12 + i] = a3 - a2;
    }
    for (int i = 0; i < 4; i++) {
        int dc = t[4 * i] + 3;
        int a0 = dc + t[4 * i + 3], a1 = t[4 * i + 1] + t[4 * i + 2];
        int a2 = t[4 * i + 1] - t[4 * i + 2], a3 = dc - t[4 * i + 3];
        out[64 * i] = (a0 + a1) >> 3;
        out[64 * i + 16] = (a3 + a2) >> 3;
        out[64 * i + 32] = (a0 - a1) >> 3;
        out[64 * i + 48] = (a3 - a2) >> 3;
    }
}

static inline int vp8_clip255(long long v) { return v < 0 ? 0 : v > 255 ? 255 : (int)v; }

static void vp8_add_residual(uint8_t *pl, int stride, const int *c, int dc_only) {
    if (dc_only) {
        int d = (c[0] + 4) >> 3;
        if (d)
            for (int j = 0; j < 4; j++)
                for (int i = 0; i < 4; i++) pl[j * stride + i] = (uint8_t)vp8_clip255((long long)pl[j * stride + i] + d);
        return;
    }
    long long t[16];
    for (int i = 0; i < 4; i++) {
        long long i0 = c[i], i4 = c[4 + i], i8 = c[8 + i], i12 = c[12 + i];
        long long a = i0 + i8, b = i0 - i8;
        long long cc = ((i4 * 35468) >> 16) - (i12 + ((i12 * 20091) >> 16));
        long long d = (i4 + ((i4 * 20091) >> 16)) + ((i12 * 35468) >> 16);
        t[4 * i] = a + d; t[4 * i + 1] = b + cc; t[4 * i + 2] = b - cc; t[4 * i + 3] = a - d;
    }
    for (int i = 0; i < 4; i++) {
        long long dc = t[i] + 4, t4 = t[4 + i], t12 = t[12 + i];
        long long a = dc + t[8 + i], b = dc - t[8 + i];
        long long cc = ((t4 * 35468) >> 16) - (t12 + ((t12 * 20091) >> 16));
        long long d = (t4 + ((t4 * 20091) >> 16)) + ((t12 * 35468) >> 16);
        uint8_t *o = pl + i * stride;
        o[0] = (uint8_t)vp8_clip255(o[0] + ((a + d) >> 3));
        o[1] = (uint8_t)vp8_clip255(o[1] + ((b + cc) >> 3));
        o[2] = (uint8_t)vp8_clip255(o[2] + ((b - cc) >> 3));
        o[3] = (uint8_t)vp8_clip255(o[3] + ((a - d) >> 3));
    }
}

#define V3(a, b, c) (((a) + 2 * (b) + (c) + 2) >> 2)
#define V2(a, b) (((a) + (b) + 1) >> 1)

/* top[0..7] = 4 above + 4 above-right, left[0..3], x = corner; writes the 4x4 block at dst */
static void vp8_pred4(int mode, const int *top, const int *left, int x, uint8_t *dst, int stride) {
    int A = top[0], B = top[1], C = top[2], D = top[3], E = top[4], F = top[5], G = top[6], H = top[7];
    int I = left[0], J = left[1], K = left[2], L = left[3];
    int p[16];
    switch (mode) {
    case 0: { int dc = (A + B + C + D + I + J + K + L + 4) >> 3; for (int i = 0; i < 16; i++) p[i] = dc; break; }
    case 1:
        for (int j = 0; j < 4; j++) for (int i = 0; i < 4; i++) p[j * 4 + i] = vp8_clip255((long long)top[i] + left[j] - x);
        break;
    case 2: {
        int v[4] = {V3(x, A, B), V3(A, B, C), V3(B, C, D), V3(C, D, E)};
        for (int j = 0; j < 4; j++) for (int i = 0; i < 4; i++) p[j * 4 + i] = v[i];
        break; }
    case 3: {
        int r[4] = {V3(x, I, J), V3(I, J, K), V3(J, K, L), V3(K, L, L)};
        for (int j = 0; j < 4; j++) for (int i = 0; i < 4; i++) p[j * 4 + i] = r[j];
        break; }
#define S(cx, cy) p[(cy) * 4 + (cx)]
    case 4:
        S(0, 3) = V3(J, K, L);
        S(1, 3) = S(0, 2) = V3(I, J, K);
        S(2, 3) = S(1, 2) = S(0, 1) = V3(x, I, J);
        S(3, 3) = S(2, 2) = S(1, 1) = S(0, 0) = V3(A, x, I);
        S(3, 2) = S(2, 1) = S(1, 0) = V3(B, A, x);
        S(3, 1) = S(2, 0) = V3(C, B, A);
        S(3, 0) = V3(D, C, B);
        break;
    case 5:
        S(0, 0) = S(1, 2) = V2(x, A);
        S(1, 0) = S(2, 2) = V2(A, B);
        S(2, 0) = S(3, 2) = V2(B, C);
        S(3, 0) = V2(C, D);
        S(0, 3) = V3(K, J, I);
        S(0, 2) = V3(J, I, x);
        S(0, 1) = S(1, 3) = V3(I, x, A);
        S(1, 1) = S(2, 3) = V3(x, A, B);
        S(2, 1) = S(3, 3) = V3(A, B, C);
        S(3, 1) = V3(B, C, D);
        break;
    case 6:
        S(0, 0) = V3(A, B, C);
        S(1, 0) = S(0, 1) = V3(B, C, D);
        S(2, 0) = S(1, 1) = S(0, 2) = V3(C, D, E);
        S(3, 0) = S(2, 1) = S(1, 2) = S(0, 3) = V3(D, E, F);
        S(3, 1) = S(2, 2) = S(1, 3) = V3(E, F, G);
        S(3, 2) = S(2, 3) = V3(F, G, H);
        S(3, 3) = V3(G, H, H);
        break;
    case 7:
        S(0, 0) = V2(A, B);
        S(1, 0) = S(0, 2) = V2(B, C);
        S(2, 0) = S(1, 2) = V2(C, D);
        S(3, 0) = S(2, 2) = V2(D, E);
        S(0, 1) = V3(A, B, C);
        S(1, 1) = S(0, 3) = V3(B, C, D);
        S(2, 1) = S(1, 3) = V3(C, D, E);
        S(3, 1) = S(2, 3) = V3(D, E, F);
        S(3, 2) = V3(E, F, G);
        S(3, 3) = V3(F, G, H);
        break;
    case 8:
        S(0, 0) = S(2, 1) = V2(I, x);
        S(0, 1) = S(2, 2) = V2(J, I);
        S(0, 2) = S(2, 3) = V2(K, J);
        S(0, 3) = V2(L, K);
        S(3, 0) = V3(A, B, C);
        S(2, 0) = V3(x, A, B);
        S(1, 0) = S(3, 1) = V3(I, x, A);
        S(1, 1) = S(3, 2) = V3(J, I, x);
        S(1, 2) = S(3, 3) = V3(K, J, I);
        S(1, 3) = V3(L, K, J);
        break;
    default:
        S(0, 0) = V2(I, J);
        S(2, 0) = S(0, 1) = V2(J, K);
        S(2, 1) = S(0, 2) = V2(K, L);
        S(1, 0) = V3(I, J, K);
        S(3, 0) = S(1, 1) = V3(J, K, L);
        S(3, 1) = S(1, 2) = V3(K, L, L);
        S(3, 2) = S(2, 2) = S(0, 3) = S(1, 3) = S(2, 3) = S(3, 3) = L;
        break;
#undef S
    }
    for (int j = 0; j < 4; j++) for (int i = 0; i < 4; i++) dst[j * stride + i] = (uint8_t)p[j * 4 + i];
}

static void vp8_pred_big(uint8_t *base, int stride, int size, int mode, int mb_x, int mb_y) {
    const uint8_t *top = base - stride;
    if (mode == 0) {
        int sh = size == 16 ? 4 : 3, st = 0, sl = 0, dc;
        for (int i = 0; i < size; i++) { st += top[i]; sl += base[i * stride - 1]; }
        if (mb_y && mb_x) dc = (st + sl + size) >> (sh + 1);
        else if (mb_y) dc = (st + (size >> 1)) >> sh;
        else if (mb_x) dc = (sl + (size >> 1)) >> sh;
        else dc = 128;
        for (int j = 0; j < size; j++) memset(base + j * stride, dc, (size_t)size);
    } else if (mode == 2) {
        for (int j = 0; j < size; j++) memcpy(base + j * stride, top, (size_t)size);
    } else if (mode == 3) {
        for (int j = 0; j < size; j++) memset(base + j * stride, base[j * stride - 1], (size_t)size);
    } else {
        int corner = top[-1];
        for (int j = 0; j < size; j++) {
            int d = base[j * stride - 1] - corner;
            for (int i = 0; i < size; i++) base[j * stride + i] = (uint8_t)vp8_clip255((long long)top[i] + d);
        }
    }
}

/* loop filter along one edge: p = first pixel after the edge, hs = step across it, vs = step along it.
 * kind: 0 simple, 1 macroblock edge (6 taps), 2 inner edge (4 taps) */
static inline int sclip(int v, int lo, int hi) { return v < lo ? lo : v > hi ? hi : v; }

static void vp8_filter_edge(uint8_t *p, int hs, int vs, int size, int thresh, int ithresh, int hev, int kind) {
    int t2 = 2 * thresh + 1;
    for (int n = 0; n < size; n++, p += vs) {
        int p1 = p[-2 * hs], p0 = p[-hs], q0 = p[0], q1 = p[hs];
        if (4 * abs(p0 - q0) + abs(p1 - q1) > t2) continue;
        if (kind == 0) {
            int a = 3 * (q0 - p0) + sclip(p1 - q1, -128, 127);
            int a1 = sclip((a + 4) >> 3, -16, 15), a2 = sclip((a + 3) >> 3, -16, 15);
            p[-hs] = (uint8_t)vp8_clip255(p0 + a2);
            p[0] = (uint8_t)vp8_clip255(q0 - a1);
            continue;
        }
        int p3 = p[-4 * hs], p2 = p[-3 * hs], q2 = p[2 * hs], q3 = p[3 * hs];
        if (!(abs(p3 - p2) <= ithresh && abs(p2 - p1) <= ithresh && abs(p1 - p0) <= ithresh &&
              abs(q3 - q2) <= ithresh && abs(q2 - q1) <= ithresh && abs(q1 - q0) <= ithresh))
            continue;
        if (abs(p1 - p0) > hev || abs(q1 - q0) > hev) {
            int a = 3 * (q0 - p0) + sclip(p1 - q1, -128, 127);
            int a1 = sclip((a + 4) >> 3, -16, 15), a2 = sclip((a + 3) >> 3, -16, 15);
            p[-hs] = (uint8_t)vp8_clip255(p0 + a2);
            p[0] = (uint8_t)vp8_clip255(q0 - a1);
        } else if (kind == 1) {
            int a = sclip(3 * (q0 - p0) + sclip(p1 - q1, -128, 127), -128, 127);
            int a1 = (27 * a + 63) >> 7, a2 = (18 * a + 63) >> 7, a3 = (9 * a + 63) >> 7;
            p[-3 * hs] = (uint8_t)vp8_clip255(p2 + a3);
            p[-2 * hs] = (uint8_t)vp8_clip255(p1 + a2);
            p[-hs] = (uint8_t)vp8_clip255(p0 + a1);
            p[0] = (uint8_t)vp8_clip255(q0 - a1);
            p[hs] = (uint8_t)vp8_clip255(q1 - a2);
            p[2 * hs] = (uint8_t)vp8_clip255(q2 - a3);
        } else {
            int a = 3 * (q0 - p0);
            int a1 = sclip((a + 4) >> 3, -16, 15), a2 = sclip((a + 3) >> 3, -16, 15);
            int a3 = (a1 + 1) >> 1;
            p[-2 * hs] = (uint8_t)vp8_clip255(p1 + a3);
            p[-hs] = (uint8_t)vp8_clip255(p0 + a2);
            p[0] = (uint8_t)vp8_clip255(q0 - a1);
            p[hs] = (uint8_t)vp8_clip255(q1 - a3);
        }
    }
}

typedef struct {
    uint8_t segment, skip, i4, uv;
    uint8_t modes[16];
} Vp8MB;

typedef struct {
    int limit, il, hev, inner, active;
} Vp8Filter;

static inline int vp8_clip8(int v) { return (v & ~16383) == 0 ? v >> 6 : v < 0 ? 0 : 255; }

/* One output row of one chroma component from the chroma rows top and cur (see _vp8_to_rgb) */
static void vp8_upsample(const uint8_t *top, const uint8_t *cur, int near_top, int width, uint8_t *out) {
    const uint8_t *nearp = near_top ? top : cur, *farp = near_top ? cur : top;
    int last_pair = (width - 1) >> 1;
    out[0] = (uint8_t)((3 * nearp[0] + farp[0] + 2) >> 2);
    int tl = top[0], l = cur[0];
    for (int x = 1; x <= last_pair; x++) {
        int t = top[x], c = cur[x];
        int avg = tl + t + l + c + 8;
        int d12 = (avg + 2 * (t + l)) >> 3, d03 = (avg + 2 * (tl + c)) >> 3;
        if (near_top) {
            out[2 * x - 1] = (uint8_t)((d12 + tl) >> 1);
            out[2 * x] = (uint8_t)((d03 + t) >> 1);
        } else {
            out[2 * x - 1] = (uint8_t)((d03 + l) >> 1);
            out[2 * x] = (uint8_t)((d12 + c) >> 1);
        }
        tl = t; l = c;
    }
    if (!(width & 1)) out[width - 1] = (uint8_t)((3 * nearp[last_pair] + farp[last_pair] + 2) >> 2);
}

EXPORT int webp_vp8(const uint8_t *data, size_t len, const uint8_t *alpha, int bg_r, int bg_g, int bg_b,
                    uint8_t *out) {
    if (len < 10) return -1;
    unsigned tag = data[0] | (data[1] << 8) | (data[2] << 16);
    if ((tag & 1) || ((tag >> 1) & 7) > 3 || !((tag >> 4) & 1)) return -1;
    size_t first_len = tag >> 5;
    if (data[3] != 0x9d || data[4] != 0x01 || data[5] != 0x2a) return -1;
    int width = (data[6] | (data[7] << 8)) & 0x3FFF, height = (data[8] | (data[9] << 8)) & 0x3FFF;
    if (!width || !height || first_len > len - 10) return -1;

    Vp8Bits br;
    vb_init(&br, data + 10, first_len);
    vb_bit(&br, 128);
    vb_bit(&br, 128);
    int use_segment = vb_bit(&br, 128), update_map = 0, absolute = 0;
    int seg_quant[4] = {0, 0, 0, 0}, seg_filter[4] = {0, 0, 0, 0}, seg_proba[3] = {255, 255, 255};
    if (use_segment) {
        update_map = vb_bit(&br, 128);
        if (vb_bit(&br, 128)) {
            absolute = vb_bit(&br, 128);
            for (int i = 0; i < 4; i++) seg_quant[i] = vb_bit(&br, 128) ? vb_signed(&br, 7) : 0;
            for (int i = 0; i < 4; i++) seg_filter[i] = vb_bit(&br, 128) ? vb_signed(&br, 6) : 0;
        }
        if (update_map)
            for (int i = 0; i < 3; i++) seg_proba[i] = vb_bit(&br, 128) ? vb_bits(&br, 8) : 255;
    }
    int simple = vb_bit(&br, 128), level = vb_bits(&br, 6), sharpness = vb_bits(&br, 3);
    int use_delta = vb_bit(&br, 128), ref_delta[4] = {0, 0, 0, 0}, mode_delta[4] = {0, 0, 0, 0};
    if (use_delta && vb_bit(&br, 128)) {
        for (int i = 0; i < 4; i++) if (vb_bit(&br, 128)) ref_delta[i] = vb_signed(&br, 6);
        for (int i = 0; i < 4; i++) if (vb_bit(&br, 128)) mode_delta[i] = vb_signed(&br, 6);
    }
    int filter_type = level == 0 ? 0 : simple ? 1 : 2;

    int num_parts = 1 << vb_bits(&br, 2);
    size_t table = 10 + first_len, start = table + 3 * (size_t)(num_parts - 1);
    if (start > len) return -1;
    Vp8Bits parts[8];
    size_t left = len - start;
    for (int k = 0; k < num_parts - 1; k++) {
        size_t size = data[table + 3 * k] | (data[table + 3 * k + 1] << 8) | ((size_t)data[table + 3 * k + 2] << 16);
        if (size > left) size = left;
        vb_init(&parts[k], data + start, size);
        start += size; left -= size;
    }
    vb_init(&parts[num_parts - 1], data + start, len - start);

    int base_q = vb_bits(&br, 7), dq[5];
    for (int i = 0; i < 5; i++) dq[i] = vb_bit(&br, 128) ? vb_signed(&br, 4) : 0;
    int dq_y1dc = dq[0], dq_y2dc = dq[1], dq_y2ac = dq[2], dq_uvdc = dq[3], dq_uvac = dq[4];
    int quant[4][3][2];  /* [segment][y1, y2, uv][dc, ac] */
    for (int s = 0; s < 4; s++) {
        int q = use_segment ? (absolute ? seg_quant[s] : base_q + seg_quant[s]) : base_q;
        int y2ac = (kVp8AcQ[sclip(q + dq_y2ac, 0, 127)] * 101581) >> 16;
        quant[s][0][0] = kVp8DcQ[sclip(q + dq_y1dc, 0, 127)];
        quant[s][0][1] = kVp8AcQ[sclip(q, 0, 127)];
        quant[s][1][0] = kVp8DcQ[sclip(q + dq_y2dc, 0, 127)] * 2;
        quant[s][1][1] = y2ac < 8 ? 8 : y2ac;
        quant[s][2][0] = kVp8DcQ[sclip(q + dq_uvdc, 0, 117)];
        quant[s][2][1] = kVp8AcQ[sclip(q + dq_uvac, 0, 127)];
    }
    vb_bit(&br, 128);

    uint8_t probas[4][8][3][11];
    for (int k = 0, t = 0; t < 4; t++)
        for (int b = 0; b < 8; b++)
            for (int c = 0; c < 3; c++)
                for (int p = 0; p < 11; p++, k++)
                    probas[t][b][c][p] = vb_bit(&br, kVp8CoefUpdate[k]) ? (uint8_t)vb_bits(&br, 8) : kVp8CoefProba[k];
    int skip_proba = -1;
    if (vb_bit(&br, 128)) skip_proba = vb_bits(&br, 8);

    int mb_w = (width + 15) >> 4, mb_h = (height + 15) >> 4;
    int ys = mb_w * 16 + 1, cs = mb_w * 8 + 1;
    size_t ysize = (size_t)ys * (mb_h * 16 + 1), csize = (size_t)cs * (mb_h * 8 + 1);
    Vp8MB *infos = (Vp8MB *)malloc(sizeof(Vp8MB) * (size_t)mb_w * mb_h);
    Vp8Filter *filters = (Vp8Filter *)calloc((size_t)mb_w * mb_h, sizeof(Vp8Filter));
    uint8_t *yp = (uint8_t *)malloc(ysize), *up = (uint8_t *)malloc(csize), *vp = (uint8_t *)malloc(csize);
    uint8_t *top_modes = (uint8_t *)calloc((size_t)mb_w * 4, 1);
    uint8_t *top_nz = (uint8_t *)calloc((size_t)mb_w * 8, 1), *top_dc = (uint8_t *)calloc((size_t)mb_w, 1);
    uint8_t *urow = (uint8_t *)malloc((size_t)width * 2);
    int rc = -3;
    if (!infos || !filters || !yp || !up || !vp || !top_modes || !top_nz || !top_dc || !urow) goto done;
    rc = -1;

    for (int mb_y = 0; mb_y < mb_h; mb_y++) {
        uint8_t left_modes[4] = {0, 0, 0, 0};
        for (int mb_x = 0; mb_x < mb_w; mb_x++) {
            Vp8MB *m = &infos[mb_y * mb_w + mb_x];
            memset(m, 0, sizeof(*m));
            if (update_map)
                m->segment = (uint8_t)(!vb_bit(&br, seg_proba[0]) ? vb_bit(&br, seg_proba[1]) : 2 + vb_bit(&br, seg_proba[2]));
            if (skip_proba >= 0) m->skip = (uint8_t)vb_bit(&br, skip_proba);
            m->i4 = (uint8_t)!vb_bit(&br, 145);
            uint8_t *tm = top_modes + 4 * mb_x;
            if (!m->i4) {
                int ymode = vb_bit(&br, 156) ? (vb_bit(&br, 128) ? 1 : 3) : (vb_bit(&br, 163) ? 2 : 0);
                m->modes[0] = (uint8_t)ymode;
                for (int i = 0; i < 4; i++) tm[i] = left_modes[i] = (uint8_t)ymode;
            } else {
                for (int y = 0; y < 4; y++) {
                    int ym = left_modes[y];
                    for (int x = 0; x < 4; x++) {
                        const uint8_t *prob = kVp8BModeProba + (tm[x] * 10 + ym) * 9;
                        int i = kVp8BTree[vb_bit(&br, prob[0])];
                        while (i > 0) i = kVp8BTree[2 * i + vb_bit(&br, prob[i])];
                        ym = -i;
                        tm[x] = (uint8_t)ym;
                        m->modes[y * 4 + x] = (uint8_t)ym;
                    }
                    left_modes[y] = (uint8_t)ym;
                }
            }
            m->uv = (uint8_t)(!vb_bit(&br, 142) ? 0 : !vb_bit(&br, 114) ? 2 : (vb_bit(&br, 183) ? 1 : 3));
        }
        if (br.eof) goto done;
    }

    Vp8Filter fs[4][2];
    memset(fs, 0, sizeof(fs));
    if (filter_type) {
        for (int s = 0; s < 4; s++) {
            int base = use_segment ? (absolute ? seg_filter[s] : level + seg_filter[s]) : level;
            for (int i4 = 0; i4 < 2; i4++) {
                int lv = base;
                if (use_delta) lv += ref_delta[0] + (i4 ? mode_delta[0] : 0);
                lv = sclip(lv, 0, 63);
                if (lv > 0) {
                    int il = lv;
                    if (sharpness > 0) {
                        il >>= sharpness > 4 ? 2 : 1;
                        if (il > 9 - sharpness) il = 9 - sharpness;
                    }
                    if (il < 1) il = 1;
                    fs[s][i4].active = 1;
                    fs[s][i4].limit = 2 * lv + il;
                    fs[s][i4].il = il;
                    fs[s][i4].hev = lv >= 40 ? 2 : lv >= 15 ? 1 : 0;
                }
            }
        }
    }

    /* planes with a border: row -1 is 127, column -1 is 129 */
    for (int i = 0; i < ys; i++) yp[i] = 127;
    for (int r = 1; r <= mb_h * 16; r++) { yp[(size_t)r * ys] = 129; memset(yp + (size_t)r * ys + 1, 0, (size_t)ys - 1); }
    for (int i = 0; i < cs; i++) up[i] = vp[i] = 127;
    for (int r = 1; r <= mb_h * 8; r++) {
        up[(size_t)r * cs] = vp[(size_t)r * cs] = 129;
        memset(up + (size_t)r * cs + 1, 0, (size_t)cs - 1);
        memset(vp + (size_t)r * cs + 1, 0, (size_t)cs - 1);
    }

    for (int mb_y = 0; mb_y < mb_h; mb_y++) {
        Vp8Bits *tbr = &parts[mb_y & (num_parts - 1)];
        uint8_t left_nz[8] = {0, 0, 0, 0, 0, 0, 0, 0}, left_dc = 0;  /* y0-3, u 4-5, v 6-7 */
        for (int mb_x = 0; mb_x < mb_w; mb_x++) {
            const Vp8MB *m = &infos[mb_y * mb_w + mb_x];
            int coeffs[384], nzs[24], has = 0;
            uint8_t *tnz = top_nz + 8 * mb_x;  /* y0-3, u 4-5, v 6-7 */
            memset(coeffs, 0, sizeof(coeffs));
            memset(nzs, 0, sizeof(nzs));
            if (!m->skip) {
                int(*q)[2] = quant[m->segment];
                int first, ytype;
                if (!m->i4) {
                    int dc[16] = {0};
                    int nz = vp8_coeffs(tbr, probas[1], top_dc[mb_x] + left_dc, q[1], 0, dc);
                    top_dc[mb_x] = left_dc = nz > 0;
                    if (nz > 1) vp8_wht(dc, coeffs);
                    else { int d = (dc[0] + 3) >> 3; for (int i = 0; i < 256; i += 16) coeffs[i] = d; }
                    first = 1; ytype = 0;
                } else {
                    first = 0; ytype = 3;
                }
                for (int y = 0; y < 4; y++) {
                    int l = left_nz[y];
                    for (int x = 0; x < 4; x++) {
                        int nz = vp8_coeffs(tbr, probas[ytype], l + tnz[x], q[0], first, coeffs + (y * 4 + x) * 16);
                        l = nz > first;
                        tnz[x] = (uint8_t)l;
                        nzs[y * 4 + x] = nz;
                    }
                    left_nz[y] = (uint8_t)l;
                }
                for (int ch = 0; ch < 2; ch++) {
                    for (int y = 0; y < 2; y++) {
                        int l = left_nz[4 + ch * 2 + y];
                        for (int x = 0; x < 2; x++) {
                            int blk = 16 + ch * 4 + y * 2 + x;
                            int nz = vp8_coeffs(tbr, probas[2], l + tnz[4 + ch * 2 + x], q[2], 0, coeffs + blk * 16);
                            l = nz > 0;
                            tnz[4 + ch * 2 + x] = (uint8_t)l;
                            nzs[blk] = nz;
                        }
                        left_nz[4 + ch * 2 + y] = (uint8_t)l;
                    }
                }
                for (int b = 0; b < 24; b++) if (nzs[b] > 1 || coeffs[b * 16]) { has = 1; break; }
            } else {
                memset(tnz, 0, 8);
                memset(left_nz, 0, 8);
                if (!m->i4) top_dc[mb_x] = left_dc = 0;
            }
            if (tbr->eof) goto done;
            if (filter_type) {
                const Vp8Filter *st = &fs[m->segment][m->i4 ? 1 : 0];
                Vp8Filter *f = &filters[mb_y * mb_w + mb_x];
                *f = *st;
                f->inner = m->i4 || has;
            }

            int x0 = mb_x * 16, y0 = mb_y * 16;
            uint8_t *ybase = yp + (size_t)(y0 + 1) * ys + x0 + 1;
            if (m->i4) {
                int tr[4];
                if (mb_y == 0) { tr[0] = tr[1] = tr[2] = tr[3] = 127; }
                else if (mb_x == mb_w - 1) { tr[0] = tr[1] = tr[2] = tr[3] = ybase[-ys + 15]; }
                else for (int i = 0; i < 4; i++) tr[i] = ybase[-ys + 16 + i];
                for (int n = 0; n < 16; n++) {
                    int bx = n & 3, by = n >> 2;
                    uint8_t *o = ybase + 4 * by * ys + 4 * bx;
                    int top[8], lf[4];
                    for (int i = 0; i < 4; i++) top[i] = o[-ys + i];
                    for (int i = 0; i < 4; i++) top[4 + i] = bx == 3 ? tr[i] : o[-ys + 4 + i];
                    for (int i = 0; i < 4; i++) lf[i] = o[i * ys - 1];
                    vp8_pred4(m->modes[n], top, lf, o[-ys - 1], o, ys);
                    if (nzs[n] > 1 || coeffs[n * 16]) vp8_add_residual(o, ys, coeffs + n * 16, nzs[n] <= 1);
                }
            } else {
                vp8_pred_big(ybase, ys, 16, m->modes[0], mb_x, mb_y);
                for (int n = 0; n < 16; n++)
                    if (nzs[n] > 1 || coeffs[n * 16])
                        vp8_add_residual(ybase + 4 * (n >> 2) * ys + 4 * (n & 3), ys, coeffs + n * 16, nzs[n] <= 1);
            }
            for (int ch = 0; ch < 2; ch++) {
                uint8_t *pl = ch ? vp : up, *cb = pl + (size_t)(mb_y * 8 + 1) * cs + mb_x * 8 + 1;
                vp8_pred_big(cb, cs, 8, m->uv, mb_x, mb_y);
                for (int n = 0; n < 4; n++) {
                    int blk = 16 + ch * 4 + n;
                    if (nzs[blk] > 1 || coeffs[blk * 16])
                        vp8_add_residual(cb + 4 * (n >> 1) * cs + 4 * (n & 1), cs, coeffs + blk * 16, nzs[blk] <= 1);
                }
            }
        }
    }

    /* in-loop filter after the whole picture is rebuilt (prediction used unfiltered pixels) */
    if (filter_type) {
        for (int mb_y = 0; mb_y < mb_h; mb_y++)
            for (int mb_x = 0; mb_x < mb_w; mb_x++) {
                const Vp8Filter *f = &filters[mb_y * mb_w + mb_x];
                if (!f->active) continue;
                int limit = f->limit, il = f->il, hev = f->hev;
                uint8_t *yo = yp + (size_t)(mb_y * 16 + 1) * ys + mb_x * 16 + 1;
                uint8_t *uo = up + (size_t)(mb_y * 8 + 1) * cs + mb_x * 8 + 1;
                uint8_t *vo = vp + (size_t)(mb_y * 8 + 1) * cs + mb_x * 8 + 1;
                if (filter_type == 1) {
                    if (mb_x) vp8_filter_edge(yo, 1, ys, 16, limit + 4, 0, 0, 0);
                    if (f->inner) for (int k = 4; k < 16; k += 4) vp8_filter_edge(yo + k, 1, ys, 16, limit, 0, 0, 0);
                    if (mb_y) vp8_filter_edge(yo, ys, 1, 16, limit + 4, 0, 0, 0);
                    if (f->inner) for (int k = 4; k < 16; k += 4) vp8_filter_edge(yo + k * ys, ys, 1, 16, limit, 0, 0, 0);
                    continue;
                }
                if (mb_x) {
                    vp8_filter_edge(yo, 1, ys, 16, limit + 4, il, hev, 1);
                    vp8_filter_edge(uo, 1, cs, 8, limit + 4, il, hev, 1);
                    vp8_filter_edge(vo, 1, cs, 8, limit + 4, il, hev, 1);
                }
                if (f->inner) {
                    for (int k = 4; k < 16; k += 4) vp8_filter_edge(yo + k, 1, ys, 16, limit, il, hev, 2);
                    vp8_filter_edge(uo + 4, 1, cs, 8, limit, il, hev, 2);
                    vp8_filter_edge(vo + 4, 1, cs, 8, limit, il, hev, 2);
                }
                if (mb_y) {
                    vp8_filter_edge(yo, ys, 1, 16, limit + 4, il, hev, 1);
                    vp8_filter_edge(uo, cs, 1, 8, limit + 4, il, hev, 1);
                    vp8_filter_edge(vo, cs, 1, 8, limit + 4, il, hev, 1);
                }
                if (f->inner) {
                    for (int k = 4; k < 16; k += 4) vp8_filter_edge(yo + k * ys, ys, 1, 16, limit, il, hev, 2);
                    vp8_filter_edge(uo + 4 * cs, cs, 1, 8, limit, il, hev, 2);
                    vp8_filter_edge(vo + 4 * cs, cs, 1, 8, limit, il, hev, 2);
                }
            }
    }

    /* YUV -> RGB with libwebp's smooth chroma upsampling; alpha is blended with the background */
    {
        int cw = (width + 1) >> 1, ch = (height + 1) >> 1;
        uint8_t *vrow = urow + width;
        for (int y = 0; y < height; y++) {
            int top_row, cur_row, near_top;
            if (y == 0) { top_row = cur_row = 0; near_top = 1; }
            else if (y & 1) { top_row = (y - 1) >> 1; cur_row = (y + 1) >> 1; if (cur_row > ch - 1) cur_row = ch - 1; near_top = 1; }
            else { top_row = (y >> 1) - 1; cur_row = y >> 1; near_top = 0; }
            (void)cw;
            vp8_upsample(up + (size_t)(top_row + 1) * cs + 1, up + (size_t)(cur_row + 1) * cs + 1, near_top, width, urow);
            vp8_upsample(vp + (size_t)(top_row + 1) * cs + 1, vp + (size_t)(cur_row + 1) * cs + 1, near_top, width, vrow);
            const uint8_t *yrow = yp + (size_t)(y + 1) * ys + 1;
            const int rgba = bg_r < 0, bpp = rgba ? 4 : 3;
            uint8_t *o = out + (size_t)y * width * bpp;
            for (int x = 0; x < width; x++, o += bpp) {
                int yy = (yrow[x] * 19077) >> 8, u = urow[x], v = vrow[x];
                int r = vp8_clip8(yy + ((v * 26149) >> 8) - 14234);
                int g = vp8_clip8(yy - ((u * 6419) >> 8) - ((v * 13320) >> 8) + 8708);
                int b = vp8_clip8(yy + ((u * 33050) >> 8) - 17685);
                if (rgba) {
                    o[3] = alpha ? alpha[(size_t)y * width + x] : 255;  /* bg_r < 0: RGBA, nothing is blended */
                } else if (alpha) {
                    int a = alpha[(size_t)y * width + x];
                    if (a != 255) {
                        r = (r * a + bg_r * (255 - a)) / 255;
                        g = (g * a + bg_g * (255 - a)) / 255;
                        b = (b * a + bg_b * (255 - a)) / 255;
                    }
                }
                o[0] = (uint8_t)r; o[1] = (uint8_t)g; o[2] = (uint8_t)b;
            }
        }
    }
    rc = 0;
done:
    free(infos); free(filters); free(yp); free(up); free(vp);
    free(top_modes); free(top_nz); free(top_dc); free(urow);
    return rc;
}

/* ------------------------------------------------------------------------- */
/* WebP lossless (VP8L), also the alpha plane of lossy WebP files.           */
/* A port of _vp8l_image() and friends of imgterm.py. Returns 0, or a        */
/* negative number when the data is damaged (Python then decodes it again    */
/* to give the exact error message).                                         */
/* ------------------------------------------------------------------------- */
static const uint8_t kVp8lOrder[19] = {17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15};
static const int8_t kVp8lDist[120][2] = {
    {0, 1}, {1, 0}, {1, 1}, {-1, 1}, {0, 2}, {2, 0}, {1, 2}, {-1, 2}, {2, 1}, {-2, 1}, {2, 2}, {-2, 2},
    {0, 3}, {3, 0}, {1, 3}, {-1, 3}, {3, 1}, {-3, 1}, {2, 3}, {-2, 3}, {3, 2}, {-3, 2}, {0, 4}, {4, 0},
    {1, 4}, {-1, 4}, {4, 1}, {-4, 1}, {3, 3}, {-3, 3}, {2, 4}, {-2, 4}, {4, 2}, {-4, 2}, {0, 5}, {3, 4},
    {-3, 4}, {4, 3}, {-4, 3}, {5, 0}, {1, 5}, {-1, 5}, {5, 1}, {-5, 1}, {2, 5}, {-2, 5}, {5, 2}, {-5, 2},
    {4, 4}, {-4, 4}, {3, 5}, {-3, 5}, {5, 3}, {-5, 3}, {0, 6}, {6, 0}, {1, 6}, {-1, 6}, {6, 1}, {-6, 1},
    {2, 6}, {-2, 6}, {6, 2}, {-6, 2}, {4, 5}, {-4, 5}, {5, 4}, {-5, 4}, {3, 6}, {-3, 6}, {6, 3}, {-6, 3},
    {0, 7}, {7, 0}, {1, 7}, {-1, 7}, {5, 5}, {-5, 5}, {7, 1}, {-7, 1}, {4, 6}, {-4, 6}, {6, 4}, {-6, 4},
    {2, 7}, {-2, 7}, {7, 2}, {-7, 2}, {3, 7}, {-3, 7}, {7, 3}, {-7, 3}, {5, 6}, {-5, 6}, {6, 5}, {-6, 5},
    {8, 0}, {4, 7}, {-4, 7}, {7, 4}, {-7, 4}, {8, 1}, {8, 2}, {6, 6}, {-6, 6}, {8, 3}, {5, 7}, {-5, 7},
    {7, 5}, {-7, 5}, {8, 4}, {6, 7}, {-6, 7}, {7, 6}, {-7, 6}, {8, 5}, {7, 7}, {-7, 7}, {8, 6}, {8, 7}};

typedef struct {
    const uint8_t *p;
    size_t n, pos;      /* pos counts bytes taken, also the virtual zero bytes past the end */
    uint64_t bits;
    int nbits;
} LBits;

static void lb_fill(LBits *b) {
    while (b->nbits <= 56) {
        uint64_t byte = b->pos < b->n ? b->p[b->pos] : 0;
        b->pos++;
        b->bits |= byte << b->nbits;
        b->nbits += 8;
    }
}

static uint32_t lb_read(LBits *b, int n) {
    if (b->nbits < n) lb_fill(b);
    uint32_t v = (uint32_t)(b->bits & (((uint64_t)1 << n) - 1));
    b->bits >>= n;
    b->nbits -= n;
    return v;
}

static int lb_overrun(const LBits *b) { return b->pos * 8 - (size_t)b->nbits > b->n * 8; }

typedef struct {
    uint16_t *tab;
    uint32_t mask;
} HCode;

static int lb_symbol(LBits *b, const HCode *h) {
    if (b->nbits < 16) lb_fill(b);
    uint16_t e = h->tab[b->bits & h->mask];
    b->bits >>= e & 15;
    b->nbits -= e & 15;
    return e >> 4;
}

static int vp8l_table(const uint8_t *lengths, int n, HCode *h) {
    int count[16] = {0}, used = 0, first = 0, top = 0;
    for (int s = 0; s < n; s++)
        if (lengths[s]) { if (!used) first = s; used++; count[lengths[s]]++; if (lengths[s] > top) top = lengths[s]; }
    if (!used) return -1;
    if (used == 1) {
        h->tab = (uint16_t *)malloc(sizeof(uint16_t));
        if (!h->tab) return -3;
        h->tab[0] = (uint16_t)(first << 4);
        h->mask = 0;
        return 0;
    }
    long kraft = 0;
    for (int l = 1; l < 16; l++) kraft += (long)count[l] << (15 - l);
    if (kraft != (1L << 15)) return -1;
    uint32_t next[17] = {0};
    for (int l = 2; l <= 15; l++) next[l] = (next[l - 1] + (uint32_t)count[l - 1]) << 1;
    size_t size = (size_t)1 << top;
    h->tab = (uint16_t *)malloc(size * sizeof(uint16_t));
    if (!h->tab) return -3;
    h->mask = (uint32_t)size - 1;
    for (int s = 0; s < n; s++) {
        int l = lengths[s];
        if (!l) continue;
        uint32_t code = next[l]++, rev = 0;
        for (int k = 0; k < l; k++) rev |= ((code >> k) & 1u) << (l - 1 - k);
        for (size_t i = rev; i < size; i += (size_t)1 << l) h->tab[i] = (uint16_t)((s << 4) | l);
    }
    return 0;
}

static int vp8l_read_code(LBits *rd, int alphabet, HCode *h) {
    uint8_t lengths[2328];
    memset(lengths, 0, sizeof(lengths));
    if (lb_read(rd, 1)) {
        int count = (int)lb_read(rd, 1) + 1;
        int first = (int)lb_read(rd, lb_read(rd, 1) ? 8 : 1);
        if (first >= alphabet) return -1;
        lengths[first] = 1;
        if (count == 2) {
            int second = (int)lb_read(rd, 8);
            if (second >= alphabet) return -1;
            lengths[second] = 1;
        }
    } else {
        uint8_t order[19] = {0};
        int num = (int)lb_read(rd, 4) + 4;
        for (int k = 0; k < num; k++) order[kVp8lOrder[k]] = (uint8_t)lb_read(rd, 3);
        HCode lc = {0, 0};
        int rc = vp8l_table(order, 19, &lc);
        if (rc) return rc;
        int max_symbol = alphabet;
        if (lb_read(rd, 1)) {
            int nb = 2 + 2 * (int)lb_read(rd, 3);
            max_symbol = 2 + (int)lb_read(rd, nb);
            if (max_symbol > alphabet) { free(lc.tab); return -1; }
        }
        int sym = 0, prev = 8;
        while (sym < alphabet && max_symbol > 0) {
            max_symbol--;
            int code = lb_symbol(rd, &lc);
            if (code < 16) {
                lengths[sym++] = (uint8_t)code;
                if (code) prev = code;
            } else {
                int repeat, value;
                if (code == 16) { repeat = 3 + (int)lb_read(rd, 2); value = prev; }
                else if (code == 17) { repeat = 3 + (int)lb_read(rd, 3); value = 0; }
                else { repeat = 11 + (int)lb_read(rd, 7); value = 0; }
                if (sym + repeat > alphabet) { free(lc.tab); return -1; }
                while (repeat--) lengths[sym++] = (uint8_t)value;
            }
        }
        free(lc.tab);
    }
    if (lb_overrun(rd)) return -1;
    return vp8l_table(lengths, alphabet, h);
}

#define ARGB_HASH(a, shift) ((uint32_t)((uint32_t)(a) * 0x1E35A7BDu) >> (shift))

/* returns a malloc'ed w*h array, or NULL with *err set */
static uint32_t *vp8l_image(LBits *rd, int width, int height, int is_main, int *err) {
    uint32_t *out = NULL, *meta = NULL, *cache = NULL;
    HCode *codes = NULL;
    int ngroups = 1, cache_bits = 0, meta_bits = 0, meta_w = 0, rc = -1;
    size_t total = (size_t)width * height;
    if (lb_read(rd, 1)) {
        cache_bits = (int)lb_read(rd, 4);
        if (cache_bits < 1 || cache_bits > 11) goto fail;
    }
    if (is_main && lb_read(rd, 1)) {
        meta_bits = (int)lb_read(rd, 3) + 2;
        meta_w = (width + (1 << meta_bits) - 1) >> meta_bits;
        int meta_h = (height + (1 << meta_bits) - 1) >> meta_bits;
        meta = vp8l_image(rd, meta_w, meta_h, 0, &rc);
        if (!meta) goto fail;
        uint32_t mx = 0;
        for (size_t i = 0; i < (size_t)meta_w * meta_h; i++) { meta[i] = (meta[i] >> 8) & 0xFFFF; if (meta[i] > mx) mx = meta[i]; }
        ngroups = (int)mx + 1;
    }
    int cache_size = cache_bits ? 1 << cache_bits : 0;
    codes = (HCode *)calloc((size_t)ngroups * 5, sizeof(HCode));
    if (!codes) { rc = -3; goto fail; }
    for (int g = 0; g < ngroups; g++) {
        static const int base[5] = {280, 256, 256, 256, 40};
        for (int k = 0; k < 5; k++) {
            rc = vp8l_read_code(rd, base[k] + (k == 0 ? cache_size : 0), &codes[g * 5 + k]);
            if (rc) goto fail;
        }
    }
    out = (uint32_t *)calloc(total, sizeof(uint32_t));
    if (cache_bits) cache = (uint32_t *)calloc((size_t)cache_size, sizeof(uint32_t));
    if (!out || (cache_bits && !cache)) { rc = -3; goto fail; }
    {
        int shift = 32 - cache_bits, meta_mask = (1 << meta_bits) - 1, x = 0, need_group = meta != NULL;
        size_t i = 0;
        const HCode *grp = codes;
        while (i < total) {
            if (need_group) {
                grp = codes + 5 * (size_t)meta[((i / width) >> meta_bits) * meta_w + (x >> meta_bits)];
                need_group = 0;
            }
            int s = lb_symbol(rd, &grp[0]);
            if (s < 256) {
                uint32_t red = (uint32_t)lb_symbol(rd, &grp[1]);
                uint32_t blue = (uint32_t)lb_symbol(rd, &grp[2]);
                uint32_t alpha = (uint32_t)lb_symbol(rd, &grp[3]);
                uint32_t argb = (alpha << 24) | (red << 16) | ((uint32_t)s << 8) | blue;
                out[i++] = argb;
                x++;
                if (cache) cache[ARGB_HASH(argb, shift)] = argb;
                if (x == width) { x = 0; need_group = meta != NULL; }
                else if (meta && !(x & meta_mask)) need_group = 1;
            } else if (s < 280) {
                int length, dcode, e;
                s -= 256;
                if (s < 4) length = s + 1;
                else {
                    e = (s - 2) >> 1;
                    length = (int)(((2 + (s & 1)) << e) + lb_read(rd, e) + 1);
                }
                s = lb_symbol(rd, &grp[4]);
                if (s < 4) dcode = s + 1;
                else {
                    e = (s - 2) >> 1;
                    dcode = (int)(((2 + (s & 1)) << e) + lb_read(rd, e) + 1);
                }
                long dist;
                if (dcode > 120) dist = dcode - 120;
                else {
                    dist = kVp8lDist[dcode - 1][0] + (long)kVp8lDist[dcode - 1][1] * width;
                    if (dist < 1) dist = 1;
                }
                if ((size_t)dist > i || i + (size_t)length > total) goto fail;
                for (int k = 0; k < length; k++, i++) {
                    uint32_t argb = out[i - (size_t)dist];
                    out[i] = argb;
                    if (cache) cache[ARGB_HASH(argb, shift)] = argb;
                }
                x = (int)(i % (size_t)width);
                need_group = meta != NULL;
            } else {
                if (!cache) goto fail;
                uint32_t argb = cache[s - 280];
                out[i++] = argb;
                x++;
                cache[ARGB_HASH(argb, shift)] = argb;
                if (x == width) { x = 0; need_group = meta != NULL; }
                else if (meta && !(x & meta_mask)) need_group = 1;
            }
            if (lb_overrun(rd)) goto fail;
        }
    }
    if (lb_overrun(rd)) goto fail;
    free(meta); free(cache);
    for (int k = 0; k < ngroups * 5; k++) free(codes[k].tab);
    free(codes);
    return out;
fail:
    *err = rc;
    free(out); free(meta); free(cache);
    if (codes) { for (int k = 0; k < ngroups * 5; k++) free(codes[k].tab); free(codes); }
    return NULL;
}

static inline uint32_t argb_add(uint32_t a, uint32_t b) {
    return (((a & 0xFF00FF00u) + (b & 0xFF00FF00u)) & 0xFF00FF00u) | (((a & 0x00FF00FFu) + (b & 0x00FF00FFu)) & 0x00FF00FFu);
}
static inline uint32_t argb_avg(uint32_t a, uint32_t b) { return (((a ^ b) & 0xFEFEFEFEu) >> 1) + (a & b); }
static inline int c255(int v) { return v < 0 ? 0 : v > 255 ? 255 : v; }

static uint32_t vp8l_predict(int mode, uint32_t L, uint32_t T, uint32_t TR, uint32_t TL) {
    switch (mode) {
    case 1: return L;
    case 2: return T;
    case 3: return TR;
    case 4: return TL;
    case 5: return argb_avg(argb_avg(L, TR), T);
    case 6: return argb_avg(L, TL);
    case 7: return argb_avg(L, T);
    case 8: return argb_avg(TL, T);
    case 9: return argb_avg(T, TR);
    case 10: return argb_avg(argb_avg(L, TL), argb_avg(T, TR));
    case 11: {
        int pl = 0, pt = 0;
        for (int s = 0; s < 32; s += 8) {
            int t = (T >> s) & 255, l = (L >> s) & 255, c = (TL >> s) & 255;
            pl += abs(t - c);
            pt += abs(l - c);
        }
        return pl < pt ? L : T;
    }
    case 12: {
        uint32_t o = 0;
        for (int s = 0; s < 32; s += 8)
            o |= (uint32_t)c255((int)((L >> s) & 255) + (int)((T >> s) & 255) - (int)((TL >> s) & 255)) << s;
        return o;
    }
    case 13: {
        uint32_t avg = argb_avg(L, T), o = 0;
        for (int s = 0; s < 32; s += 8) {
            int a = (avg >> s) & 255, b = (TL >> s) & 255, d = a - b;
            o |= (uint32_t)c255(a + (d >= 0 ? d / 2 : -((-d) / 2))) << s;
        }
        return o;
    }
    default: return 0xFF000000u;
    }
}

typedef struct {
    int kind, xsize, bits;
    uint32_t *aux;
    int naux;
} LTransform;

static inline int s8(int v) { return v >= 128 ? v - 256 : v; }

/* the VP8L stream after its header: transforms + the image; returns a malloc'ed width*height ARGB array */
static uint32_t *vp8l_stream(LBits *rd, int width, int height, int *err) {
    LTransform tr[4];
    int ntr = 0, seen = 0, xsize = width, rc = -1;
    uint32_t *pix = NULL;
    while (lb_read(rd, 1)) {
        int kind = (int)lb_read(rd, 2);
        if (seen & (1 << kind)) goto fail;
        seen |= 1 << kind;
        LTransform *t = &tr[ntr++];
        t->kind = kind; t->xsize = xsize; t->bits = 0; t->aux = NULL; t->naux = 0;
        if (kind < 2) {
            t->bits = (int)lb_read(rd, 3) + 2;
            int bw = (xsize + (1 << t->bits) - 1) >> t->bits, bh = (height + (1 << t->bits) - 1) >> t->bits;
            t->aux = vp8l_image(rd, bw, bh, 0, &rc);
            if (!t->aux) goto fail;
        } else if (kind == 3) {
            int n = (int)lb_read(rd, 8) + 1;
            t->naux = n;
            t->aux = vp8l_image(rd, n, 1, 0, &rc);
            if (!t->aux) goto fail;
            for (int k = 1; k < n; k++) t->aux[k] = argb_add(t->aux[k], t->aux[k - 1]);
            t->bits = n <= 2 ? 3 : n <= 4 ? 2 : n <= 16 ? 1 : 0;
            xsize = (xsize + (1 << t->bits) - 1) >> t->bits;
        }
        if (lb_overrun(rd)) goto fail;
    }
    pix = vp8l_image(rd, xsize, height, 1, &rc);
    if (!pix) goto fail;
    for (int ti = ntr - 1; ti >= 0; ti--) {
        LTransform *t = &tr[ti];
        int w = t->xsize;
        if (t->kind == 0) {
            int bits = t->bits, bw = (w + (1 << bits) - 1) >> bits;
            pix[0] = pix[0] + 0xFF000000u;
            for (int x = 1; x < w; x++) pix[x] = argb_add(pix[x], pix[x - 1]);
            for (int y = 1; y < height; y++) {
                uint32_t *row = pix + (size_t)y * w;
                row[0] = argb_add(row[0], row[-w]);
                for (int x = 1; x < w; x++) {
                    int mode = (t->aux[(size_t)(y >> bits) * bw + (x >> bits)] >> 8) & 15;
                    row[x] = argb_add(row[x], vp8l_predict(mode, row[x - 1], row[x - w], row[x - w + 1], row[x - w - 1]));
                }
            }
        } else if (t->kind == 1) {
            int bits = t->bits, bw = (w + (1 << bits) - 1) >> bits;
            for (int y = 0; y < height; y++)
                for (int x = 0; x < w; x++) {
                    uint32_t blk = t->aux[(size_t)(y >> bits) * bw + (x >> bits)], p = pix[(size_t)y * w + x];
                    int g2r = s8(blk & 255), g2b = s8((blk >> 8) & 255), r2b = s8((blk >> 16) & 255);
                    int g = s8((p >> 8) & 255);
                    int red = (int)(((p >> 16) & 255) + ((g2r * g) >> 5)) & 255;
                    int blue = (int)((p & 255) + ((g2b * g) >> 5)) & 255;
                    blue = (blue + ((r2b * s8(red)) >> 5)) & 255;
                    pix[(size_t)y * w + x] = (p & 0xFF00FF00u) | ((uint32_t)red << 16) | (uint32_t)blue;
                }
        } else if (t->kind == 2) {
            size_t n = (size_t)w * height;
            for (size_t i = 0; i < n; i++) {
                uint32_t p = pix[i], g = (p >> 8) & 255;
                pix[i] = (p & 0xFF00FF00u) | ((((p >> 16) + g) & 255) << 16) | (((p & 255) + g) & 255);
            }
        } else {
            uint32_t pal[256];
            memset(pal, 0, sizeof(pal));
            memcpy(pal, t->aux, sizeof(uint32_t) * (size_t)t->naux);
            uint32_t *res = (uint32_t *)malloc((size_t)w * height * sizeof(uint32_t));
            if (!res) { rc = -3; goto fail; }
            int bits = t->bits, per = 1 << bits, bpp = 8 >> bits, mask = (1 << bpp) - 1, pw = (w + per - 1) >> bits;
            for (int y = 0; y < height; y++)
                for (int x = 0; x < w; x++) {
                    uint32_t v = (pix[(size_t)y * pw + (x >> bits)] >> 8) & 255;
                    res[(size_t)y * w + x] = pal[(v >> (bpp * (x & (per - 1)))) & mask];
                }
            free(pix);
            pix = res;
        }
    }
    for (int k = 0; k < ntr; k++) free(tr[k].aux);
    return pix;
fail:
    *err = rc;
    free(pix);
    for (int k = 0; k < ntr; k++) free(tr[k].aux);
    return NULL;
}

/* header = 1: a VP8L chunk (signature, size, version first); 0: the alpha plane of a lossy file, whose
 * size comes from the VP8 frame. mode 0: out = w*h*3 RGB over the background; mode 1: out = w*h bytes,
 * the green channel, with the alpha prediction filter 'filter' (0 none, 1 horizontal, 2 vertical,
 * 3 gradient) undone. */
EXPORT int webp_vp8l(const uint8_t *data, size_t len, int header, int w, int h, int mode, int filter,
                     int bg_r, int bg_g, int bg_b, uint8_t *out) {
    LBits rd = {data, len, 0, 0, 0};
    if (header) {
        if (lb_read(&rd, 8) != 0x2F) return -1;
        int pw = (int)lb_read(&rd, 14) + 1, ph = (int)lb_read(&rd, 14) + 1;
        lb_read(&rd, 1);
        if (lb_read(&rd, 3) != 0 || pw != w || ph != h) return -1;
    }
    int err = -1;
    uint32_t *pix = vp8l_stream(&rd, w, h, &err);
    if (!pix) return err ? err : -1;
    size_t n = (size_t)w * h;
    if (mode == 0 && bg_r < 0) {  /* RGBA, nothing is blended */
        for (size_t i = 0; i < n; i++) {
            uint32_t p = pix[i];
            out[4 * i] = (uint8_t)(p >> 16); out[4 * i + 1] = (uint8_t)(p >> 8);
            out[4 * i + 2] = (uint8_t)p;     out[4 * i + 3] = (uint8_t)(p >> 24);
        }
    } else if (mode == 0) {
        for (size_t i = 0; i < n; i++) {
            uint32_t p = pix[i];
            int a = (int)(p >> 24), r = (int)((p >> 16) & 255), g = (int)((p >> 8) & 255), b = (int)(p & 255);
            if (a != 255) {
                r = (r * a + bg_r * (255 - a)) / 255;
                g = (g * a + bg_g * (255 - a)) / 255;
                b = (b * a + bg_b * (255 - a)) / 255;
            }
            out[3 * i] = (uint8_t)r; out[3 * i + 1] = (uint8_t)g; out[3 * i + 2] = (uint8_t)b;
        }
    } else {
        for (size_t i = 0; i < n; i++) out[i] = (uint8_t)((pix[i] >> 8) & 255);
        if (filter) {
            for (int y = 0; y < h; y++) {
                uint8_t *row = out + (size_t)y * w;
                for (int x = 0; x < w; x++) {
                    int pred;
                    if (y == 0) pred = x ? row[x - 1] : 0;
                    else if (x == 0) pred = row[x - w];
                    else if (filter == 1) pred = row[x - 1];
                    else if (filter == 2) pred = row[x - w];
                    else pred = c255(row[x - 1] + row[x - w] - row[x - w - 1]);
                    row[x] = (uint8_t)(row[x] + pred);
                }
            }
        }
    }
    free(pix);
    return 0;
}

/*
 * Animated WebP: draw the RGBA frame (fw x fh) onto the RGBA canvas (cw wide) at (x, y).
 * blend=1 uses libwebp's non premultiplied blending (BlendPixelNonPremult of anim_decode.c),
 * blend=0 copies. The caller guarantees the frame fits; the checks here are for safety only.
 */
EXPORT int webp_over(uint8_t *canvas, int cw, int ch, const uint8_t *frame, int x, int y, int fw, int fh, int blend) {
    if (cw <= 0 || ch <= 0 || fw <= 0 || fh <= 0 || x < 0 || y < 0 || x + fw > cw || y + fh > ch) return -1;
    for (int j = 0; j < fh; j++) {
        uint8_t *dst = canvas + ((size_t)(y + j) * cw + x) * 4;
        const uint8_t *src = frame + (size_t)j * fw * 4;
        if (!blend) { memcpy(dst, src, (size_t)fw * 4); continue; }
        for (int i = 0; i < fw; i++, dst += 4, src += 4) {
            unsigned sa = src[3];
            if (sa == 255) { memcpy(dst, src, 4); continue; }
            if (sa == 0) continue;
            unsigned dfa = (dst[3] * (256 - sa)) >> 8;
            unsigned ba = sa + dfa;
            uint32_t scale = (uint32_t)((1UL << 24) / ba);
            for (int k = 0; k < 3; k++)
                dst[k] = (uint8_t)(((uint32_t)(src[k] * sa + dst[k] * dfa) * scale) >> 24);
            dst[3] = (uint8_t)ba;
        }
    }
    return 0;
}

/* RGBA canvas -> RGB, the transparency blended with the background colour. */
EXPORT int webp_flatten(const uint8_t *canvas, size_t count, int bg_r, int bg_g, int bg_b, uint8_t *out) {
    for (size_t i = 0; i < count; i++, canvas += 4, out += 3) {
        int a = canvas[3], r = canvas[0], g = canvas[1], b = canvas[2];
        if (a != 255) {
            r = (r * a + bg_r * (255 - a)) / 255;
            g = (g * a + bg_g * (255 - a)) / 255;
            b = (b * a + bg_b * (255 - a)) / 255;
        }
        out[0] = (uint8_t)r; out[1] = (uint8_t)g; out[2] = (uint8_t)b;
    }
    return 0;
}

/* ------------------------------------------------------------------------- */
/* SVG rasteriser: the same algorithm as _svg_fill_py() of imgterm.py        */
/* (4 sub-scanlines per row, exact horizontal coverage of every span).       */
/* The canvas is premultiplied RGBA floats.                                  */
/* ------------------------------------------------------------------------- */

typedef struct { double y0, y1, x0, dxdy; int dir; } SvgEdge;

static int svg_edge_cmp(const void *pa, const void *pb) {
    const SvgEdge *a = pa, *b = pb;
    if (a->y0 != b->y0) return a->y0 < b->y0 ? -1 : 1;
    if (a->y1 != b->y1) return a->y1 < b->y1 ? -1 : 1;
    if (a->x0 != b->x0) return a->x0 < b->x0 ? -1 : 1;
    return 0;
}

static double svg_gradient_t(int kind, const double *g, double px, double py) {
    double x = g[0] * px + g[2] * py + g[4], y = g[1] * px + g[3] * py + g[5], t;
    if (kind == 1) {
        double dx = g[8] - g[6], dy = g[9] - g[7], den = dx * dx + dy * dy;
        t = den > 0 ? ((x - g[6]) * dx + (y - g[7]) * dy) / den : 0.0;
    } else {
        double cx = g[6], cy = g[7], r = g[8], fx = g[9], fy = g[10];
        double ddx = x - fx, ddy = y - fy, cdx = cx - fx, cdy = cy - fy;
        double a = cdx * cdx + cdy * cdy - r * r, b = ddx * cdx + ddy * cdy, c = ddx * ddx + ddy * ddy;
        if (fabs(a) < 1e-12) {
            t = b != 0 ? c / (2 * b) : 0.0;
        } else {
            double disc = b * b - a * c;
            if (disc < 0) disc = 0.0;
            double root = sqrt(disc), t1 = (b + root) / a, t2 = (b - root) / a;
            t = t1 > t2 ? t1 : t2;
            if (t < 0) {
                double lo = t1 < t2 ? t1 : t2;
                t = lo >= 0 ? lo : 0.0;
            }
        }
    }
    int spread = (int)g[11];
    if (spread == 1) {
        t = fabs(fmod(fmod(t, 2.0) + 2.0, 2.0));
        if (t > 1) t = 2 - t;
    } else if (spread == 2) {
        t = t - floor(t);
    }
    if (t < 0) t = 0.0; else if (t > 1) t = 1.0;
    return t;
}

EXPORT int svg_fill(float *canvas, int w, int h, const double *pts, const int *counts, int npoly, int rule,
                    int kind, const float *color, const double *g, const float *lut, float opacity) {
    if (w <= 0 || h <= 0) return -1;
    size_t nedges = 0;
    const double *pp = pts;
    for (int i = 0; i < npoly; i++) { if (counts[i] < 3) return -1; nedges += counts[i]; }
    if (!nedges) return 0;
    SvgEdge *edges = malloc(nedges * sizeof(SvgEdge));
    int *active = malloc(nedges * sizeof(int));
    double *xs = malloc(nedges * sizeof(double));
    int *ds = malloc(nedges * sizeof(int));
    double *cov = malloc((size_t)(w + 2) * sizeof(double) * 2);
    if (!edges || !active || !xs || !ds || !cov) { free(edges); free(active); free(xs); free(ds); free(cov); return -1; }
    double *diff = cov + (w + 2);
    size_t ne = 0;
    for (int i = 0; i < npoly; i++) {
        int n = counts[i];
        for (int k = 0; k < n; k++) {
            double x0 = pp[2 * k], y0 = pp[2 * k + 1];
            double x1 = pp[2 * ((k + 1) % n)], y1 = pp[2 * ((k + 1) % n) + 1];
            if (y0 == y1) continue;
            double slope = (x1 - x0) / (y1 - y0);
            if (!isfinite(slope) || !isfinite(x0) || !isfinite(y0) || !isfinite(x1) || !isfinite(y1)) continue;
            if (y0 < y1) { edges[ne].y0 = y0; edges[ne].y1 = y1; edges[ne].x0 = x0; edges[ne].dxdy = slope; edges[ne].dir = 1; }
            else { edges[ne].y0 = y1; edges[ne].y1 = y0; edges[ne].x0 = x1; edges[ne].dxdy = slope; edges[ne].dir = -1; }
            ne++;
        }
        pp += 2 * (size_t)n;
    }
    int rc = 0;
    if (ne) {
        qsort(edges, ne, sizeof(SvgEdge), svg_edge_cmp);
        double maxy = edges[0].y1;
        for (size_t i = 1; i < ne; i++) if (edges[i].y1 > maxy) maxy = edges[i].y1;
        int row0 = (int)floor(edges[0].y0); if (row0 < 0) row0 = 0;
        double top = ceil(maxy);
        int row1 = top > h - 1 ? h - 1 : (int)top;
        size_t nxt = 0;
        int nact = 0;
        const int SS = 4;
        for (int row = row0; row <= row1; row++) {
            memset(cov, 0, (size_t)(w + 2) * sizeof(double) * 2);
            int touched = 0, lo = w, hi = -1;
            for (int k = 0; k < SS; k++) {
                double ys = row + (k + 0.5) / SS;
                while (nxt < ne && edges[nxt].y0 <= ys) active[nact++] = (int)nxt++;
                int m = 0;
                for (int a = 0; a < nact; a++) if (edges[active[a]].y1 > ys) active[m++] = active[a];
                nact = m;
                if (!nact) continue;
                for (int a = 0; a < nact; a++) {
                    const SvgEdge *e = &edges[active[a]];
                    double x = e->x0 + (ys - e->y0) * e->dxdy;
                    int j = a;  /* insertion sort by (x, dir) */
                    while (j > 0 && (xs[j - 1] > x || (xs[j - 1] == x && ds[j - 1] > e->dir))) { xs[j] = xs[j - 1]; ds[j] = ds[j - 1]; j--; }
                    xs[j] = x; ds[j] = e->dir;
                }
                int wind = 0;
                for (int a = 0; a + 1 < nact; a++) {
                    wind += ds[a];
                    if (rule ? (wind & 1) : wind != 0) {
                        double xa = xs[a], xb = xs[a + 1];
                        if (xa < 0) xa = 0.0;
                        if (xb > w) xb = (double)w;
                        if (xb <= xa) continue;
                        int i0 = (int)xa, i1 = (int)xb;
                        if (i0 == i1) cov[i0] += xb - xa;
                        else {
                            cov[i0] += i0 + 1 - xa;
                            cov[i1] += xb - i1;
                            diff[i0 + 1] += 1.0;
                            diff[i1] -= 1.0;
                        }
                        touched = 1;
                        if (i0 < lo) lo = i0;
                        if (i1 > hi) hi = i1;
                    }
                }
            }
            if (!touched) continue;
            double run = 0.0;
            int last = hi < w - 1 ? hi : w - 1;
            for (int x = lo; x <= last; x++) {
                run += diff[x];
                double c = (cov[x] + run) / SS;
                if (c > 1.0) c = 1.0;
                if (c <= 0.0) continue;
                double r, gg, b, a;
                if (kind == 0) { r = color[0]; gg = color[1]; b = color[2]; a = color[3]; }
                else {
                    double t = svg_gradient_t(kind, g, x + 0.5, row + 0.5);
                    int idx = 4 * (int)(t * 255 + 0.5);
                    r = lut[idx]; gg = lut[idx + 1]; b = lut[idx + 2]; a = lut[idx + 3];
                }
                a *= (double)opacity * c;
                if (a <= 0) continue;
                double inv = 1 - a;
                float *o = canvas + ((size_t)row * w + x) * 4;
                o[0] = (float)(r * a + o[0] * inv);
                o[1] = (float)(gg * a + o[1] * inv);
                o[2] = (float)(b * a + o[2] * inv);
                o[3] = (float)(a + o[3] * inv);
            }
        }
    }
    free(edges); free(active); free(xs); free(ds); free(cov);
    return rc;
}

/* dst = src * opacity over dst (both premultiplied) */
EXPORT int svg_layer(float *dst, const float *src, size_t npix, float opacity) {
    for (size_t i = 0; i < npix; i++, dst += 4, src += 4) {
        double sa = src[3];
        if (sa <= 0) continue;
        double inv = 1 - sa * opacity;
        dst[0] = (float)(src[0] * opacity + dst[0] * inv);
        dst[1] = (float)(src[1] * opacity + dst[1] * inv);
        dst[2] = (float)(src[2] * opacity + dst[2] * inv);
        dst[3] = (float)(sa * opacity + dst[3] * inv);
    }
    return 0;
}

/* premultiplied float canvas -> RGB bytes over the background */
EXPORT int svg_finish(const float *canvas, size_t npix, int bg_r, int bg_g, int bg_b, uint8_t *out) {
    const int bg[3] = {bg_r, bg_g, bg_b};
    for (size_t i = 0; i < npix; i++, canvas += 4, out += 3) {
        double inv = 1 - canvas[3];
        for (int k = 0; k < 3; k++) {
            int v = (int)((double)canvas[k] * 255 + bg[k] * inv + 0.5);
            out[k] = (uint8_t)(v < 0 ? 0 : v > 255 ? 255 : v);
        }
    }
    return 0;
}

/*
 * o is the EXIF orientation (2..8; 1 would be a plain copy). The output is h x w
 * for 5..8 (turned a quarter) and w x h otherwise. Pure pixel moves, so the result
 * is identical to the pure Python code in _apply_orientation().
 */
EXPORT int orient_rgb(const uint8_t *in, int w, int h, int o, uint8_t *out) {
    if (o < 1 || o > 8) return -1;
    int dw = o >= 5 ? h : w, dh = o >= 5 ? w : h;
    for (int y = 0; y < dh; y++) {
        for (int x = 0; x < dw; x++) {
            int sx, sy;
            switch (o) {
            case 1: sx = x;         sy = y;         break;
            case 2: sx = w - 1 - x; sy = y;         break;
            case 3: sx = w - 1 - x; sy = h - 1 - y; break;
            case 4: sx = x;         sy = h - 1 - y; break;
            case 5: sx = y;         sy = x;         break;
            case 6: sx = y;         sy = h - 1 - x; break;
            case 7: sx = w - 1 - y; sy = h - 1 - x; break;
            default: sx = w - 1 - y; sy = x;        break;
            }
            memcpy(out + ((size_t)y * dw + x) * 3, in + ((size_t)sy * w + sx) * 3, 3);
        }
    }
    return 0;
}
