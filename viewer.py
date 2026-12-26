#!/usr/bin/env python3
"""
viewer.py — local kneeboard viewer for the FAA chart library.

Rung 2 toward a tablet kneeboard: a cockpit packet viewer, not a
document viewer.  Dark, high-contrast, glanceable.  Left rail is the
packet index (airports -> plates, charts) with big tap targets; the
main pane is the current page, large; a persistent currency strip
shows edition effective -> superseded dates so currency is never more
than a glance away.

  python3 viewer.py --target /volume1/work/aviation/charts KVLD KATL \
      --chart Atlanta --enroute ENR_L19
  # then open http://127.0.0.1:8766

Keyboard-first (laptop beside the sim, one hand on the yoke):
  j / k or arrows   next / previous page
  1..9              jump to visible section (current order)
  Shift+J / Shift+K move current section down / up ([ ] too)
  drag section head rearrange sections into flight order
  0                 reset section order to command order
  drag item grip    rearrange items within their group (category for
                    airport plates, section otherwise)
  Alt+J / Alt+K     move current item down / up within its group
  Alt+0             reset item order (0 alone resets sections only)
  x                 tuck current item out of the flight flow
                    (airport plates group by category — Diagram /
                    Departures / Arrivals / Approaches / Other — with
                    per-category tuck/untuck and collapse; sections
                    and groups with nothing visible leave the rail
                    entirely, and one tucked area at the bottom
                    recreates section -> category -> items for
                    sifting and untucking)
  Shift+X           untuck all items in the current section
  r                 rotate current page 90 degrees (many SID/STAR/
                    diagram plates are landscape); remembered per page
  Shift+R           reset current page rotation to 0
  + / -             zoom, remembered per page
  drag/wheel/pinch  sectional/enroute charts are tiled pan/zoom
                    surfaces (drag pan, wheel zoom to cursor,
                    pinch, double-click step); center+scale are
                    remembered per chart across flips and reloads
  f                 fullscreen
  ?                 help

Sectional/enroute charts render as server-side tile pyramids
(512px JPEG tiles, power-of-two levels) on a client pan/zoom
canvas — the browser's native PDF viewer proved unable to keep
small print readable on a native 24000px enroute chart
(GmI01-verified Dec 26, 2026), so charts are maps here, not
documents.  View state (center+scale) persists per chart.
Charts decode lazily on first uncached tile; generated tiles
persist in ~/.cache/faa-chart-manager/tiles (--tile-cache-dir,
"none" = memory-only), never in --target.  Dragging draws a
coarse underlay, defers sharp-tile requests until settle, and
prefetches a ring at idle.
Airport plates/supplements stay in the keep-alive PDF pool:
visited pages stay alive hidden, pinned for charts that fall
back to PDF, LRU-capped otherwise.

Touch targets are sized for the future tablet version.  No external
dependencies in the page itself — it works offline on a LAN/NAS.
Binds localhost by default; pass --host 0.0.0.0 to serve the LAN
(there is no auth — only do that on a network you trust).

Currency rules are kneeboard.py's, reused by import: expired
editions refuse to serve; --allow-expired serves watermarked for
ground study only.
"""

import argparse
import collections
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import sys
import threading
import time
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kneeboard as kb

# FAA d-TPP chart_code -> pilot-facing category.  MIN (minimums) is
# excluded upstream as whole-volume books; unknown codes (LAH, HOT,
# radar, ...) land in Other rather than vanishing.
CATEGORIES = {
    "APD": "Airport Diagram",
    "DP": "Departures (SID/DP)",
    "STR": "Arrivals (STAR)",
    "STAR": "Arrivals (STAR)",
    "IAP": "Approaches",
}

# ---------------------------------------------------------------------
# Tiled chart renderer (rung 3 seed).
#
# Why: Dec 26, 2026 Julian verified on GmI01 that even a native
# 24000x8000 enroute chart, encoded q95 4:4:4 as a one-page PDF
# (45.9 MB, terminal-verified), is unreadable zoomed in the
# browser's native PDF viewer — the PDF plugin is the bottleneck
# for huge rasters, not the pixels.  So sectional/enroute charts
# no longer go through an iframe: the server holds the source
# raster and serves 512px JPEG tiles from a power-of-two pyramid;
# the client is a pan/zoom canvas that only ever requests the
# tiles intersecting the viewport, at the level whose texel
# density matches the screen.  Airport plates/supplements keep
# the keep-alive PDF pool (they are documents; charts are maps).
#
# The canvas surface carries an overlay layer (second canvas,
# same transform) where bearing/distance measurement will hook
# in: overlay drawing happens in source-pixel coordinates via
# the same center/scale/rotation transform as the tiles.

TILE_PX = 512
# GeoTIFF tags that carry georeferencing (for future measurement):
# 33550 ModelPixelScale, 33922 ModelTiepoint, 34264
# ModelTransformation, 34735 GeoKeyDirectory, 34736 GeoDoubleParams,
# 34737 GeoAsciiParams.
GEO_TAGS = (33550, 33922, 34264, 34735, 34736, 34737)


# Disk tile cache: generated tiles persist across runs under
# ~/.cache/faa-chart-manager/tiles/<chart-key>/ (never inside the
# chart library — --target may be a read-only NAS mount).  The key
# hashes kind+edition+label+source size/mtime+dims, so a new
# edition or a replaced file gets a fresh directory; stale chart
# directories beyond the newest few are pruned at startup.  If the
# cache dir is unwritable the viewer logs once and runs
# memory-only.  --tile-cache-dir overrides; "none" disables.
TILE_CACHE_KEEP = 12          # chart directories kept on disk
TILE_MEM_CACHE_BYTES = 64 * 1024 * 1024
_tile_cache_warned = False


def _tile_cache_root(args):
    raw = getattr(args, "tile_cache_dir", None)
    if raw is None:
        raw = os.environ.get("FAA_TILE_CACHE") or os.path.join(
            os.path.expanduser("~"), ".cache",
            "faa-chart-manager", "tiles")
    if str(raw).lower() == "none":
        return None
    return raw


def _chart_cache_dir(root, kind, edition, label, src_path, w, h):
    """Per-chart cache dir, or None if caching is unavailable."""
    global _tile_cache_warned
    if not root:
        return None
    try:
        st = os.stat(src_path)
        ident = "|".join([kind, str(edition), label, str(w), str(h),
                          str(st.st_size), str(int(st.st_mtime))])
    except OSError:
        ident = "|".join([kind, str(edition), label, str(w), str(h)])
    key = "%s-%s-%s" % (
        re.sub(r"[^A-Za-z0-9_.-]+", "_", "%s-%s" % (kind, label)),
        re.sub(r"[^A-Za-z0-9_.-]+", "_", str(edition)),
        hashlib.sha1(ident.encode()).hexdigest()[:12])
    path = os.path.join(root, key)
    try:
        os.makedirs(path, exist_ok=True)
        os.utime(path, None)  # prune recency = last opened
        probe = os.path.join(path, ".write-test")
        with open(probe, "wb") as fh:
            fh.write(b"ok")
        os.remove(probe)
    except OSError as e:
        if not _tile_cache_warned:
            _tile_cache_warned = True
            print("Tile cache: %s unwritable (%s) — memory-only "
                  "tile cache this run" % (root, e),
                  file=sys.stderr, flush=True)
        return None
    # Prune stale chart dirs (old editions) beyond the newest few.
    try:
        dirs = [os.path.join(root, d) for d in os.listdir(root)]
        dirs = [d for d in dirs if os.path.isdir(d)]
        dirs.sort(key=lambda d: os.path.getmtime(d), reverse=True)
        import shutil
        for d in dirs[TILE_CACHE_KEEP:]:
            if os.path.abspath(d) != os.path.abspath(path):
                shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass
    return path


class ChartSource:
    """One chart raster, served as pyramid tiles, opened lazily.

    Level d (0 = full resolution) is the source downsampled by
    2**d; a tile at level d covers a (512*2**d)px square of
    source.  Construction is cheap: dimensions come from headers
    (TIFF header / PDF image dict) and the full raster decodes on
    first tile that misses both caches — so startup no longer
    pays ~1.2 GB of decode for sectional+enroute, and a warm
    disk tile cache may avoid decoding a chart at all in a
    session that only revisits known territory.  Once decoded
    the source stays resident (native enroute ~576 MB as RGB,
    ~192 MB if the GeoTIFF is palette mode, kept as-is); that is
    Julian's max-res-first ruling, logged at decode time.
    Tiles: memory LRU (byte-bounded) -> disk cache -> generate
    (crop + reduce + JPEG) under a lock, then populate both.
    """

    def __init__(self, label, w, h, loader, cache_dir=None):
        self.label = label
        self.w, self.h = w, h
        self._loader = loader      # () -> PIL Image, full decode
        self.img = None
        self.cache_dir = cache_dir
        self.lock = threading.Lock()
        self.tile_cache = collections.OrderedDict()
        self.tile_cache_bytes = 0
        self.geo = {}
        self.members = []
        # Coarsest level: whole chart fits in about one tile.
        self.max_level = max(0, math.ceil(
            math.log2(max(self.w, self.h) / TILE_PX)))

    @property
    def decoded(self):
        return self.img is not None

    def _ensure_img(self):
        """Decode the raster once (caller holds self.lock)."""
        if self.img is None:
            t0 = time.time()
            img = self._loader()
            self.img = img
            print("Chart %s: decoded %dx%d mode %s, ~%.0f MB "
                  "resident, in %.1fs"
                  % (self.label, self.w, self.h, img.mode,
                     self.w * self.h * len(img.getbands()) / 1e6,
                     time.time() - t0),
                  file=sys.stderr, flush=True)
        return self.img

    def level_dims(self, d):
        f = 2 ** d
        return (math.ceil(self.w / f), math.ceil(self.h / f))

    def _disk_path(self, d, x, y):
        if not self.cache_dir:
            return None
        return os.path.join(self.cache_dir, str(d),
                            "%d_%d.jpg" % (x, y))

    def _mem_put(self, key, data):
        old = self.tile_cache.pop(key, None)
        if old is not None:
            self.tile_cache_bytes -= len(old)
        self.tile_cache[key] = data
        self.tile_cache_bytes += len(data)
        while (self.tile_cache_bytes > TILE_MEM_CACHE_BYTES
               and len(self.tile_cache) > 1):
            _, evicted = self.tile_cache.popitem(last=False)
            self.tile_cache_bytes -= len(evicted)

    def tile(self, d, x, y):
        """JPEG bytes for tile (d,x,y), or None if out of bounds."""
        if d < 0 or d > self.max_level:
            return None
        lw, lh = self.level_dims(d)
        if x < 0 or y < 0 or x * TILE_PX >= lw or y * TILE_PX >= lh:
            return None
        key = (d, x, y)
        # Fast paths first, without the generation lock and —
        # crucially — without decoding the raster: a warm disk
        # cache serves revisits with zero chart decode.
        hit = self.tile_cache.get(key)
        if hit is not None:
            self.tile_cache.move_to_end(key)
            return hit
        disk = self._disk_path(d, x, y)
        if disk:
            try:
                with open(disk, "rb") as fh:
                    data = fh.read()
                if data:
                    self._mem_put(key, data)
                    return data
            except OSError:
                pass
        with self.lock:
            hit = self.tile_cache.get(key)
            if hit is not None:
                self.tile_cache.move_to_end(key)
                return hit
            img = self._ensure_img()
            f = 2 ** d
            box = (x * TILE_PX * f, y * TILE_PX * f,
                   min(self.w, (x + 1) * TILE_PX * f),
                   min(self.h, (y + 1) * TILE_PX * f))
            crop = img.crop(box)
            if crop.mode not in ("RGB", "L"):
                # Palette/CMYK/etc: convert the tile-sized crop,
                # never the whole chart (palette source stays
                # 1 byte/px resident).  Convert before reducing:
                # averaging palette indices would invent colors.
                crop = crop.convert("RGB")
            if f > 1:
                # reduce() is exact box averaging in C — far
                # faster than LANCZOS resize on a huge crop, and
                # the right filter for power-of-two levels.
                crop = crop.reduce(f)
            buf = io.BytesIO()
            crop.save(buf, "JPEG", quality=90, subsampling=0)
            data = buf.getvalue()
            self._mem_put(key, data)
            if disk:
                try:
                    os.makedirs(os.path.dirname(disk),
                                exist_ok=True)
                    tmp = disk + ".tmp-%d" % os.getpid()
                    with open(tmp, "wb") as fh:
                        fh.write(data)
                    os.replace(tmp, disk)
                except OSError:
                    pass  # cache is an optimization, never fatal
            return data


def _pil():
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError(
            "Tiled chart rendering needs Pillow:  pip install Pillow")
    Image.MAX_IMAGE_PIXELS = None  # charts are legitimately huge
    return type("P", (), {"Image": Image})


def _to_rgb(img):
    """Load; keep RGB/L/palette as-is (palette = 1 byte/px
    resident, tiles convert per-crop), convert anything else."""
    img.load()
    if img.mode not in ("RGB", "L", "P"):
        img = img.convert("RGB")
    return img


def open_enroute_source(target, edition_iso, chart,
                        cache_root=None):
    """GeoTIFF inside the enroute ZIP -> lazy ChartSource.

    Probe only: TIFF header for dims/mode/geo tags, no pixel
    decode.  The loader reopens the ZIP and decodes on first
    cache-missing tile.
    """
    edition_dir = os.path.join(target, "enroute", edition_iso)
    wanted = chart.lower()
    for name in sorted(os.listdir(edition_dir)):
        if name.lower().rsplit(".", 1)[0] != wanted:
            continue
        if not name.lower().endswith(".zip"):
            continue
        zip_path = os.path.join(edition_dir, name)
        with zipfile.ZipFile(zip_path) as z:
            members = z.namelist()
            tifs = [n for n in members
                    if n.lower().endswith((".tif", ".tiff"))]
            if not tifs:
                raise RuntimeError(
                    "%s contains no TIF (contents: %s)"
                    % (name, members))
            member = tifs[0]
            with z.open(member) as fh:
                img = _pil().Image.open(fh)
                w, h, mode = img.size[0], img.size[1], img.mode
                geo = {}
                try:
                    tags = img.tag_v2
                    for t in GEO_TAGS:
                        if t in tags:
                            v = tags[t]
                            geo[str(t)] = (list(v)
                                           if isinstance(v, tuple)
                                           else v)
                except Exception:
                    pass

        def loader(zip_path=zip_path, member=member):
            with zipfile.ZipFile(zip_path) as z:
                raw = z.read(member)
            return _to_rgb(_pil().Image.open(io.BytesIO(raw)))

        cache_dir = _chart_cache_dir(
            cache_root, "enroute", edition_iso, chart,
            zip_path, w, h)
        src = ChartSource(chart, w, h, loader, cache_dir)
        bands = 1 if mode in ("P", "L") else 3
        print("Chart %s: GeoTIFF %dx%d mode %s (lazy; ~%.0f MB "
              "when decoded), tiles to level %d; ZIP members %s; "
              "geo tags %s; tile cache %s"
              % (chart, w, h, mode, w * h * bands / 1e6,
                 src.max_level, members, sorted(geo) or "none",
                 cache_dir or "memory-only"),
              file=sys.stderr, flush=True)
        src.geo = geo
        src.members = members
        return src
    raise RuntimeError("Enroute chart %r not in edition %s"
                       % (chart, edition_iso))


def _pdf_image_via_pypdf(path):
    """Largest embedded raster via pypdf; (img, info) or raise.

    Fallback only (stdlib path is primary now): pypdf's default
    75 MB declared-stream / zlib-output limits reject real FAA
    sectionals (Atlanta: 92,580,161-byte stream, ~666 MB raw).
    Those limits are documented, user-adjustable constants in
    pypdf.filters (Security docs), not private internals; raise
    them for this local, trusted chart file and restore after.
    """
    from pypdf import PdfReader
    saved = {}
    try:
        from pypdf import filters as _pf
        for name in ("MAX_DECLARED_STREAM_LENGTH",
                     "ZLIB_MAX_OUTPUT_LENGTH"):
            if hasattr(_pf, name):
                saved[name] = getattr(_pf, name)
                setattr(_pf, name, 2_000_000_000)
    except Exception:
        _pf = None
    try:
        reader = PdfReader(path)
        best, infos = None, []
        for page in reader.pages:
            for im in page.images:
                try:
                    pil = im.image
                except Exception as e:
                    infos.append("%s: decode failed %s" % (im.name, e))
                    continue
                infos.append("%s %dx%d mode %s" % (
                    im.name, pil.size[0], pil.size[1], pil.mode))
                score = (pil.size[0] * pil.size[1],
                         len(pil.getbands()))
                if best is None or score > best[0]:
                    best = (score, pil)
        if best is None:
            raise RuntimeError("pypdf found no decodable images (%s)"
                               % "; ".join(infos))
        return best[1], infos
    finally:
        if _pf is not None:
            for name, val in saved.items():
                setattr(_pf, name, val)


# --- Minimal PDF object scan for embedded chart rasters -----------
# FAA sectional PDFs carry the chart as one (or two: image + soft
# mask) huge FlateDecode image XObjects whose /ColorSpace is an
# array ([/ICCBased n 0 R]) or an indirect reference — the old
# regex only recognized /ColorSpace /Name, hence "?" in the log
# and a PDF-iframe fallback on the real Atlanta sectional
# (17934x12375, Dec 26, 2026).  This scanner parses indirect
# objects properly enough for image extraction: balanced dicts,
# indirect /Length and /ColorSpace, array colorspaces, /SMask.
# The file is mmap'd and streams are memoryview slices, so a
# 92 MB compressed stream is never copied just to be decoded.

def _pdf_token(data, pos):
    """One PDF token at pos -> (token_bytes, end_pos)."""
    n = len(data)
    while pos < n and bytes(data[pos:pos + 1]).isspace():
        pos += 1
    if pos >= n:
        return b"", pos
    two = bytes(data[pos:pos + 2])
    if two == b"<<":
        end = _pdf_dict_end(data, pos)
        return bytes(data[pos:end]), end
    c = bytes(data[pos:pos + 1])
    if c == b"[":
        depth, i = 0, pos
        while i < n:
            ch = bytes(data[i:i + 1])
            if ch == b"(":
                _, i = _pdf_token(data, i)
                continue
            if bytes(data[i:i + 2]) == b"<<":
                i = _pdf_dict_end(data, i)
                continue
            if ch == b"[":
                depth += 1
            elif ch == b"]":
                depth -= 1
                if depth == 0:
                    return bytes(data[pos:i + 1]), i + 1
            i += 1
        return bytes(data[pos:]), n
    if c == b"(":
        depth, i = 0, pos
        while i < n:
            ch = data[i]
            if ch == 0x5C:  # backslash escape
                i += 2
                continue
            if ch == 0x28:
                depth += 1
            elif ch == 0x29:
                depth -= 1
                if depth == 0:
                    return bytes(data[pos:i + 1]), i + 1
            i += 1
        return bytes(data[pos:]), n
    if c == b"<":
        m = re.search(rb">", data[pos:])
        end = pos + m.start() if m else -1
        end = n if end < 0 else end + 1
        return bytes(data[pos:end]), end
    if c == b"/":
        m = re.match(rb"/[^\s<>\[\]{}/%()]+", bytes(data[pos:pos + 128]))
        return m.group(0), pos + len(m.group(0))
    m = re.match(rb"(\d+)\s+(\d+)\s+R\b", bytes(data[pos:pos + 64]))
    if m:
        return m.group(0), pos + len(m.group(0))
    m = re.match(rb"[^\s<>\[\]{}/%()]+", bytes(data[pos:pos + 128]))
    if m:
        return m.group(0), pos + len(m.group(0))
    return c, pos + 1


def _pdf_dict_end(data, pos):
    """Index just past the >> matching the << at pos."""
    depth, i, n = 0, pos, len(data)
    while i < n:
        two = bytes(data[i:i + 2])
        if two == b"<<":
            depth += 1
            i += 2
        elif two == b">>":
            depth -= 1
            i += 2
            if depth == 0:
                return i
        elif data[i] == 0x28:  # literal string: skip balanced
            _, i = _pdf_token(data, i)
        elif data[i] == 0x25:  # comment to end of line
            m = re.search(rb"\n", data[i:])
            i = n if m is None else i + m.start() + 1
        else:
            i += 1
    return n


def _pdf_value(d, key):
    """Raw value token bytes for /key in dict bytes d, or None."""
    for m in re.finditer(rb"/" + key + rb"(?![A-Za-z0-9])", d):
        tok, _ = _pdf_token(d, m.end())
        if tok:
            return tok
    return None


def _pdf_ref(tok):
    m = re.fullmatch(rb"(\d+)\s+\d+\s+R", tok or b"")
    return int(m.group(1)) if m else None


def _pdf_num(d, key, objects):
    tok = _pdf_value(d, key)
    if tok is None:
        return None
    ref = _pdf_ref(tok)
    if ref is not None:
        body = objects.get(ref, (None, None, b""))[2] or b""
        tok = body.strip()
    try:
        return int(float(tok))
    except ValueError:
        return None


def _pdf_string_bytes(tok):
    """Decode a PDF literal/hex string token to bytes."""
    if tok.startswith(b"<"):
        hexs = re.sub(rb"\s+", b"", tok[1:-1])
        if len(hexs) % 2:
            hexs += b"0"
        return bytes.fromhex(hexs.decode("ascii"))
    body, out, i = tok[1:-1], bytearray(), 0
    escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9,
               ord("b"): 8, ord("f"): 12, ord("("): 40,
               ord(")"): 41, ord("\\"): 92}
    while i < len(body):
        c = body[i]
        if c == 0x5C and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
            elif 48 <= nxt <= 55:  # up to 3 octal digits
                j = i + 1
                while j < min(i + 4, len(body)) and \
                        48 <= body[j] <= 55:
                    j += 1
                out.append(int(body[i + 1:j], 8) & 0xFF)
                i = j
            elif nxt in (10, 13):  # line continuation
                i += 2
                if nxt == 13 and i < len(body) and body[i] == 10:
                    i += 1
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(c)
            i += 1
    return bytes(out)


def _pdf_array_items(tok):
    """Top-level tokens inside a [...] array token."""
    items, pos = [], 1
    while pos < len(tok):
        while pos < len(tok) and tok[pos:pos + 1].isspace():
            pos += 1
        if pos >= len(tok) or tok[pos:pos + 1] == b"]":
            break
        item, pos = _pdf_token(tok, pos)
        if not item:
            break
        items.append(item)
    return items


def _pdf_objects(mm):
    """{objnum: (dict_bytes|None, stream_memoryview|None, body)}.

    Streams are located by /Length (direct or indirect) when
    available so fake "obj" patterns inside compressed data are
    skipped; otherwise by the next endstream marker.
    """
    mv = memoryview(mm)
    int_objects = {}
    for m in re.finditer(
            rb"(?<!\d)(\d+)\s+\d+\s+obj\s*(\d+)\s*endobj", mv):
        int_objects[int(m.group(1))] = int(m.group(2))
    objects, covered = {}, -1
    for m in re.finditer(rb"(?<!\d)(\d+)\s+\d+\s+obj\b", mv):
        if m.start() < covered:
            continue  # inside a stream we already spanned
        num, pos = int(m.group(1)), m.end()
        while pos < len(mv) and bytes(mv[pos:pos + 1]).isspace():
            pos += 1
        d, stream, body = None, None, b""
        if bytes(mv[pos:pos + 2]) == b"<<":
            end = _pdf_dict_end(mv, pos)
            d = bytes(mv[pos:end])
            pos = end
            while pos < len(mv) and bytes(mv[pos:pos + 1]).isspace():
                pos += 1
            if bytes(mv[pos:pos + 6]) == b"stream":
                start = pos + 6
                if bytes(mv[start:start + 2]) == b"\r\n":
                    start += 2
                elif mv[start:start + 1] in (b"\n", b"\r"):
                    start += 1
                length = None
                ltok = _pdf_value(d, b"Length")
                ref = _pdf_ref(ltok)
                if ref is not None:
                    length = int_objects.get(ref)
                elif ltok is not None:
                    try:
                        length = int(ltok)
                    except ValueError:
                        length = None
                if length is not None and \
                        start + length <= len(mv):
                    stream = mv[start:start + length]
                    covered = start + length
                else:
                    epos = mm.find(b"endstream", start)
                    if epos < 0:
                        epos = len(mv)
                    stop = epos
                    while stop > start and \
                            mv[stop - 1:stop] in (b"\r", b"\n"):
                        stop -= 1
                    stream = mv[start:stop]
                    covered = epos
            else:
                body = d
        else:
            epos = mm.find(b"endobj", pos, pos + 2_000_000)
            body = bytes(mv[pos:epos if epos >= 0 else pos])
        objects[num] = (d, stream, body)
    return objects


def _colorspace(tok, objects, depth=0):
    """(mode, palette_rgb|None, description, components).

    mode is a Pillow mode or None when undecodable.  Handles
    device names, [/ICCBased ref] by profile /N, [/Indexed base
    hival lookup] with string/hex/stream lookup, CalRGB/CalGray,
    Lab, Separation (approximated as gray).  The description is
    for the startup log — real structure, never '?'.
    """
    if tok is None:
        return None, None, "absent", 0
    ref = _pdf_ref(tok)
    if ref is not None:
        if depth > 4 or ref not in objects:
            return None, None, "ref %d unresolved" % ref, 0
        d, stream, body = objects[ref]
        inner = body.strip() if body else (d or b"")
        mode, pal, desc, comp = _colorspace(inner, objects,
                                             depth + 1)
        return mode, pal, "obj%d:%s" % (ref, desc), comp
    if tok.startswith(b"/"):
        name = tok[1:].decode("latin1")
        mode = {"DeviceRGB": "RGB", "RGB": "RGB",
                "DeviceGray": "L", "G": "L",
                "DeviceCMYK": "CMYK", "CMYK": "CMYK"}.get(name)
        comp = {"RGB": 3, "L": 1, "CMYK": 4}.get(mode, 0)
        return mode, None, name, comp
    if tok.startswith(b"["):
        items = _pdf_array_items(tok)
        if not items:
            return None, None, "empty array", 0
        head = items[0][1:].decode("latin1") \
            if items[0].startswith(b"/") else "?"
        if head == "ICCBased" and len(items) > 1:
            pref = _pdf_ref(items[1])
            pd = objects.get(pref, (None, None, b""))[0] or b""
            n = _pdf_num(pd, b"N", objects)
            alt = _pdf_value(pd, b"Alternate")
            mode = {1: "L", 3: "RGB", 4: "CMYK"}.get(n)
            if mode is None and alt is not None:
                mode, _, _, n = _colorspace(alt, objects, depth + 1)
            return mode, None, "ICCBased N=%s alt=%s" % (
                n, alt.decode("latin1") if alt else "-"), n or 0
        if head in ("Indexed", "I") and len(items) > 3:
            bmode, _, bdesc, bcomp = _colorspace(
                items[1], objects, depth + 1)
            lookup_tok = items[3]
            lref = _pdf_ref(lookup_tok)
            if lref is not None:
                _, lstream, lbody = objects.get(
                    lref, (None, None, b""))
                lookup = bytes(lstream) if lstream is not None \
                    else _pdf_string_bytes(lbody.strip())
            else:
                lookup = _pdf_string_bytes(lookup_tok)
            if bmode is None or not bcomp:
                return None, None, "Indexed base %s" % bdesc, 1
            # Expand lookup entries to an RGB palette for Pillow.
            entries = [lookup[i:i + bcomp]
                       for i in range(0, len(lookup) - bcomp + 1,
                                      bcomp)][:256]
            if bmode == "RGB":
                pal = b"".join(entries)
            elif bmode == "L":
                pal = b"".join(bytes((e[0], e[0], e[0]))
                               for e in entries)
            else:  # CMYK / LAB entries via a 1-row Pillow image
                strip = _pil().Image.frombytes(
                    bmode, (len(entries), 1), b"".join(entries))
                pal = strip.convert("RGB").tobytes()
            pal = pal[:768].ljust(768, b"\x00")
            return "P", pal, "Indexed base=%s entries=%d" % (
                bdesc, len(entries)), 1
        if head == "CalRGB":
            return "RGB", None, "CalRGB", 3
        if head == "CalGray":
            return "L", None, "CalGray", 1
        if head == "Lab":
            return "LAB", None, "Lab", 3
        if head == "Separation":
            return "L", None, "Separation (gray approx)", 1
        return None, None, "%s array" % head, 0
    return None, None, tok[:40].decode("latin1"), 0


class _ConcatReader(io.RawIOBase):
    """Seekable reader over concatenated bytes/memoryview parts.

    Lets Pillow's PNG decoder consume a PDF FlateDecode stream
    in place (mmap slice) without copying ~92 MB of compressed
    data into a bytes object first.
    """

    def __init__(self, parts):
        self.parts = [memoryview(p) for p in parts]
        self.lengths = [len(p) for p in self.parts]
        self.total = sum(self.lengths)
        self.pos = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            self.pos = offset
        elif whence == io.SEEK_CUR:
            self.pos += offset
        else:
            self.pos = self.total + offset
        self.pos = max(0, min(self.total, self.pos))
        return self.pos

    def readinto(self, b):
        want, done = len(b), 0
        skip = self.pos
        for part, plen in zip(self.parts, self.lengths):
            if done >= want:
                break
            if skip >= plen:
                skip -= plen
                continue
            take = min(plen - skip, want - done)
            b[done:done + take] = part[skip:skip + take]
            done += take
            skip = 0
        self.pos += done
        return done


def _png_wrap(stream, w, h, mode, palette):
    """Decode PNG-predictor Flate data via libpng, in place.

    A PDF FlateDecode stream with Predictor >= 10 is byte-for-
    byte a PNG IDAT payload (zlib of filter-byte-prefixed rows),
    so wrap it in PNG chunks and let Pillow/libpng unfilter in
    C — no Python row loop over ~666 MB, no decoded copy.
    """
    import struct
    color_type = {"L": 0, "RGB": 2, "P": 3}[mode]

    def chunk(kind, data):
        crc = zlib.crc32(kind)
        crc = zlib.crc32(data, crc) & 0xFFFFFFFF
        return (struct.pack(">I", len(data)) + kind, data,
                struct.pack(">I", crc))

    parts = [b"\x89PNG\r\n\x1a\n"]
    parts += chunk(b"IHDR", struct.pack(
        ">IIBBBBB", w, h, 8, color_type, 0, 0, 0))
    if mode == "P" and palette:
        parts += chunk(b"PLTE", palette)
    parts += chunk(b"IDAT", stream)
    parts += chunk(b"IEND", b"")
    img = _pil().Image.open(_ConcatReader(parts))
    img.load()
    return img


def _swar_add(a, b):
    """Per-byte (a+b) mod 256 for equal-length bytes, via big ints."""
    n = len(a)
    x = int.from_bytes(a, "big")
    y = int.from_bytes(b, "big")
    mask7 = int.from_bytes(b"\x7f" * n, "big")
    mask8 = int.from_bytes(b"\x80" * n, "big")
    r = ((x & mask7) + (y & mask7)) ^ ((x ^ y) & mask8)
    return r.to_bytes(n, "big")


def _unfilter_rows(buf, w, h, bpp, predictor):
    """Undo PNG/TIFF predictors in a bytearray, compacting rows.

    buf holds h rows of (1 filter byte + w*bpp) for predictor
    >= 10, or w*bpp for predictor 2 (TIFF horizontal).  Returns
    a memoryview of the first w*h*bpp bytes.  Filters 0/1/2 use
    SWAR big-int adds (C speed); 3/4 fall back to a Python loop
    — only reached for modes PNG-wrapping cannot take (CMYK,
    Lab), since L/RGB/P go through libpng.
    """
    stride = w * bpp
    prev = bytes(stride)
    src = 0
    for row_i in range(h):
        if predictor >= 10:
            ft = buf[src]
            src += 1
        else:
            ft = 1  # TIFF predictor 2 == Sub on every row
        row = bytes(buf[src:src + stride])
        src += stride
        if ft == 1:
            shift = bpp
            while shift < stride:
                row = _swar_add(
                    row, b"\x00" * shift + row[:-shift])
                shift *= 2
        elif ft == 2:
            row = _swar_add(row, prev)
        elif ft in (3, 4):
            r = bytearray(row)
            for i in range(stride):
                a = r[i - bpp] if i >= bpp else 0
                b = prev[i]
                if ft == 3:
                    pr = (a + b) >> 1
                else:
                    c = prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else \
                        (b if pb <= pc else c)
                r[i] = (r[i] + pr) & 0xFF
            row = bytes(r)
        elif ft != 0:
            raise RuntimeError("bad PNG row filter %d" % ft)
        buf[row_i * stride:(row_i + 1) * stride] = row
        prev = row
    return memoryview(buf)[:stride * h]


def _decode_flate(stream, w, h, mode, palette, parms, objects):
    """FlateDecode image stream -> Pillow image, memory-sensibly."""
    predictor = _pdf_num(parms, b"Predictor", objects) or 1 \
        if parms else 1
    columns = _pdf_num(parms, b"Columns", objects) or w \
        if parms else w
    comp = len(mode) if mode != "LAB" else 3
    if mode == "P":
        comp = 1
    colors = _pdf_num(parms, b"Colors", objects) if parms else None
    if predictor >= 10 and mode in ("L", "RGB", "P") \
            and columns == w and colors in (None, comp):
        return _png_wrap(stream, w, h, mode, palette)
    # Generic path: stream-decompress into one preallocated
    # buffer (never raw+decoded+image triple copies), unfilter
    # in place, hand to Pillow.
    row_bytes = columns * comp
    total = h * (row_bytes + (1 if predictor >= 10 else 0))
    buf = bytearray(total)
    view = memoryview(buf)
    decomp = zlib.decompressobj()
    filled = 0
    step = 1 << 22
    for off in range(0, len(stream), step):
        chunk = decomp.decompress(
            bytes(stream[off:off + step]), total - filled)
        view[filled:filled + len(chunk)] = chunk
        filled += len(chunk)
    if filled < total:
        chunk = decomp.flush(total - filled)
        view[filled:filled + len(chunk)] = chunk
        filled += len(chunk)
    if filled < total:
        raise RuntimeError(
            "FlateDecode stream short: %d of %d bytes"
            % (filled, total))
    if predictor >= 10 or predictor == 2:
        raw = _unfilter_rows(buf, columns, h, comp, predictor)
    else:
        raw = view[:w * h * comp]
    img = _pil().Image.frombytes(mode, (w, h), bytes(raw))
    if mode == "P" and palette:
        img.putpalette(list(palette))
    return img


def _pdf_image_stdlib(path):
    """Largest embedded raster via a minimal stdlib PDF scan.

    Handles DCTDecode/JPXDecode (straight to Pillow) and
    FlateDecode with array/indirect colorspaces (ICCBased,
    Indexed, CalRGB/Lab, device) and PNG/TIFF predictors.
    Soft masks are never chosen as the chart; when the chosen
    image carries an /SMask it is composited over paper white.
    Anything undecodable raises with per-image detail -> caller
    falls back (pypdf, then the PDF iframe).
    """
    import mmap
    with open(path, "rb") as fh:
        mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        mv = memoryview(mm)
        objects = _pdf_objects(mm)
        candidates, infos = [], []
        smask_refs = set()
        for num, (d, stream, _body) in objects.items():
            if not d or stream is None:
                continue
            if _pdf_value(d, b"Subtype") != b"/Image":
                continue
            ref = _pdf_ref(_pdf_value(d, b"SMask"))
            if ref is not None:
                smask_refs.add(ref)
        for num, (d, stream, _body) in sorted(objects.items()):
            if not d or stream is None:
                continue
            if _pdf_value(d, b"Subtype") != b"/Image":
                continue
            w = _pdf_num(d, b"Width", objects)
            h = _pdf_num(d, b"Height", objects)
            if not w or not h:
                continue
            ftok = _pdf_value(d, b"Filter")
            if ftok and ftok.startswith(b"["):
                filters = [t[1:].decode("latin1")
                           for t in _pdf_array_items(ftok)]
            elif ftok and ftok.startswith(b"/"):
                filters = [ftok[1:].decode("latin1")]
            else:
                filters = []
            filt = "+".join(filters) or "none"
            cstok = _pdf_value(d, b"ColorSpace")
            mode, palette, csdesc, comp = _colorspace(
                cstok, objects)
            bpc = _pdf_num(d, b"BitsPerComponent", objects) or 8
            smask = _pdf_ref(_pdf_value(d, b"SMask"))
            is_mask = num in smask_refs or \
                _pdf_value(d, b"ImageMask") == b"true"
            raw_cs = (cstok or b"absent")[:80].decode("latin1")
            info = ("obj%d %dx%d %s cs=%s raw=%r %dbpc len=%d "
                    "smask=%s%s" % (
                        num, w, h, filt, csdesc, raw_cs, bpc,
                        len(stream),
                        "obj%d" % smask if smask else "no",
                        " [is-mask]" if is_mask else ""))
            infos.append(info)
            candidates.append({
                "num": num, "d": d, "stream": stream, "w": w,
                "h": h, "filters": filters, "mode": mode,
                "palette": palette, "comp": comp, "bpc": bpc,
                "smask": smask, "is_mask": is_mask, "info": info,
            })
        if not candidates:
            raise RuntimeError("no image XObjects found")
        # Prefer non-mask, then area, then components, then
        # stream size (two same-size layers: the richer wins;
        # the log line above keeps both visible either way).
        candidates.sort(key=lambda c: (
            not c["is_mask"], c["w"] * c["h"], c["comp"],
            len(c["stream"])), reverse=True)
        by_num = {c["num"]: c for c in candidates}
        errors = []
        for cand in candidates:
            try:
                img = _decode_candidate(cand, objects)
            except Exception as e:
                errors.append("obj%d: %s" % (cand["num"], e))
                continue
            if cand["smask"] in by_num:
                try:
                    mask_c = by_num[cand["smask"]]
                    mask = _decode_candidate(mask_c, objects)
                    if mask.size == img.size:
                        base = _pil().Image.new(
                            "RGB", img.size, (255, 255, 255))
                        base.paste(_to_rgb(img),
                                   mask=mask.convert("L"))
                        img = base
                        infos.append(
                            "composited obj%d over white with "
                            "SMask obj%d" % (cand["num"],
                                             cand["smask"]))
                    else:
                        infos.append(
                            "SMask obj%d size %s != chart %s; "
                            "ignored" % (cand["smask"], mask.size,
                                         img.size))
                except Exception as e:
                    infos.append("SMask obj%d not composited: %s"
                                 % (cand["smask"], e))
            infos.append("chose obj%d" % cand["num"])
            return img, infos
        raise RuntimeError("no decodable image XObject (%s; %s)"
                           % ("; ".join(infos), "; ".join(errors)))


def _decode_candidate(cand, objects):
    filters = cand["filters"]
    stream = cand["stream"]
    if len(filters) == 1 and filters[0] in (
            "DCTDecode", "DCT", "JPXDecode"):
        img = _pil().Image.open(io.BytesIO(bytes(stream)))
        img.load()
        return img
    if filters == ["FlateDecode"] or filters == ["Fl"]:
        if cand["mode"] is None:
            raise RuntimeError("undecodable colorspace")
        if cand["bpc"] != 8:
            raise RuntimeError("%d bpc unsupported" % cand["bpc"])
        parms_tok = _pdf_value(cand["d"], b"DecodeParms") or \
            _pdf_value(cand["d"], b"DP")
        parms = None
        if parms_tok:
            pref = _pdf_ref(parms_tok)
            if pref is not None:
                parms = objects.get(pref, (None, None, b""))[0]
            elif parms_tok.startswith(b"<<"):
                parms = parms_tok
            elif parms_tok.startswith(b"["):
                items = _pdf_array_items(parms_tok)
                if items and items[0].startswith(b"<<"):
                    parms = items[0]
        img = _decode_flate(stream, cand["w"], cand["h"],
                            cand["mode"], cand["palette"],
                            parms, objects)
        # /Decode [1 0 ...] inverts; honor the simple full case.
        dtok = _pdf_value(cand["d"], b"Decode")
        if dtok and dtok.startswith(b"[") and \
                cand["mode"] in ("L", "RGB"):
            nums = [float(t) for t in _pdf_array_items(dtok)
                    if re.fullmatch(rb"[\d.]+", t)]
            if nums and all(nums[i] == 1 and nums[i + 1] == 0
                            for i in range(0, len(nums) - 1, 2)):
                from PIL import ImageOps
                img = ImageOps.invert(img)
        return img
    raise RuntimeError("filter %s unsupported"
                       % ("+".join(filters) or "none"))


def _pdf_probe(path):
    """Cheap sectional probe: scan image dicts, no stream decode.

    Returns (w, h, infos) for the candidate the decoder would
    choose (same ranking: non-mask, area, components, stream
    size), validating filter/colorspace/bpc are decodable so a
    doomed chart still falls back to PDF at startup rather than
    failing on first tile.  Raises if nothing qualifies.
    """
    import mmap
    with open(path, "rb") as fh:
        mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        objects = _pdf_objects(mm)
        smask_refs = set()
        for num, (d, stream, _body) in objects.items():
            if d and stream is not None and \
                    _pdf_value(d, b"Subtype") == b"/Image":
                ref = _pdf_ref(_pdf_value(d, b"SMask"))
                if ref is not None:
                    smask_refs.add(ref)
        cands, infos = [], []
        for num, (d, stream, _body) in sorted(objects.items()):
            if not d or stream is None:
                continue
            if _pdf_value(d, b"Subtype") != b"/Image":
                continue
            w = _pdf_num(d, b"Width", objects)
            h = _pdf_num(d, b"Height", objects)
            if not w or not h:
                continue
            ftok = _pdf_value(d, b"Filter")
            if ftok and ftok.startswith(b"["):
                filters = [t[1:].decode("latin1")
                           for t in _pdf_array_items(ftok)]
            elif ftok and ftok.startswith(b"/"):
                filters = [ftok[1:].decode("latin1")]
            else:
                filters = []
            mode, _pal, csdesc, comp = _colorspace(
                _pdf_value(d, b"ColorSpace"), objects)
            bpc = _pdf_num(d, b"BitsPerComponent", objects) or 8
            is_mask = num in smask_refs or \
                _pdf_value(d, b"ImageMask") == b"true"
            ok = (filters in (["FlateDecode"], ["Fl"],
                              ["DCTDecode"], ["DCT"],
                              ["JPXDecode"])
                  and mode is not None and bpc == 8)
            infos.append("obj%d %dx%d %s cs=%s %dbpc len=%d%s%s"
                         % (num, w, h, "+".join(filters) or "none",
                            csdesc, bpc, len(stream),
                            " [is-mask]" if is_mask else "",
                            "" if ok else " [undecodable]"))
            if ok:
                cands.append((not is_mask, w * h, comp,
                              len(stream), w, h))
        # mmap left to GC: object stream slices are memoryviews
        # into it; explicit close raises with exported pointers.
    if not cands:
        raise RuntimeError("no decodable image XObject (%s)"
                           % "; ".join(infos))
    cands.sort(reverse=True)
    return cands[0][4], cands[0][5], infos


def open_sectional_source(path, label, edition_iso="",
                          cache_root=None):
    """Embedded raster from a visual-chart PDF -> lazy source.

    Probe scans image dicts only (dims for the packet, no
    decode); the loader runs the stdlib extraction (pypdf
    fallback) on first cache-missing tile.  Probe failure
    raises here — caller serves the PDF iframe and logs why.
    """
    w, h, infos = _pdf_probe(path)

    def loader(path=path, label=label):
        errors = []
        for opener in (_pdf_image_stdlib, _pdf_image_via_pypdf):
            try:
                img, dinfos = opener(path)
                print("Chart %s: sectional raster via %s; "
                      "images: %s"
                      % (label, opener.__name__,
                         "; ".join(dinfos)),
                      file=sys.stderr, flush=True)
                return _to_rgb(img)
            except Exception as e:
                errors.append("%s: %s" % (opener.__name__, e))
        raise RuntimeError("; ".join(errors))

    cache_dir = _chart_cache_dir(cache_root, "sectional",
                                 edition_iso, label, path, w, h)
    src = ChartSource(label, w, h, loader, cache_dir)
    print("Chart %s: sectional raster %dx%d (lazy; ~%.0f MB "
          "when decoded), tiles to level %d; images: %s; "
          "tile cache %s"
          % (label, w, h, w * h * 3 / 1e6, src.max_level,
             "; ".join(infos), cache_dir or "memory-only"),
          file=sys.stderr, flush=True)
    src.geo = {}
    src.members = infos
    return src


def build_packet(args):
    """Resolve editions + sections, enforcing the currency gate.

    Returns (packet_dict, expired_list).  Exits 2 on expired editions
    unless --allow-expired, exactly like kneeboard.py.
    """
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    manifest = kb.load_manifest(args.target)

    wanted = []
    if args.airports:
        wanted.append("dtpp")
    if args.chart:
        wanted.append("visual")
    if args.enroute:
        wanted.append("enroute")
    if args.supplement:
        wanted.append("afd")

    editions, expired = {}, []
    for product in wanted:
        iso, entry = kb.current_edition(manifest, product, today)
        editions[product] = (iso, entry)
        if today >= dt.date.fromisoformat(entry["superseded"]):
            expired.append("%s edition %s superseded %s"
                           % (product, entry["effective"],
                              entry["superseded"]))
    if expired and not args.allow_expired:
        print("REFUSING to serve packet — expired chart edition(s):",
              file=sys.stderr)
        for e in expired:
            print("  * " + e, file=sys.stderr)
        print("Run chartsync.py to update the library, or pass "
              "--allow-expired for watermarked ground study.",
              file=sys.stderr)
        sys.exit(2)

    sections = []   # [{title, items:[{label, kind, src}]}]
    if args.airports:
        iso, _ = editions["dtpp"]
        for ident in args.airports:
            edition_dir, plates = kb.plates_for_airport(args.target, iso, ident)
            if not plates:
                sys.exit("No plates found for %r in d-TPP edition %s"
                         % (ident, iso))
            sections.append({
                "title": ident.upper(),
                "items": [{"label": chart_name or pdf, "kind": "pdf",
                           "pkind": "plate",
                           "cat": CATEGORIES.get(code, "Other"),
                           "src": os.path.join(edition_dir, pdf)}
                          for pdf, chart_name, code in plates],
            })
    if args.chart:
        iso, _ = editions["visual"]
        sections.append({
            "title": "Sectional / TAC",
            "items": [{"label": c, "kind": "pdf", "pkind": "sectional",
                       "src": kb.find_visual(args.target, iso, c)}
                      for c in args.chart],
        })
    if args.enroute:
        iso, _ = editions["enroute"]
        sections.append({
            "title": "Enroute",
            "items": [{"label": c, "kind": "enroute", "pkind": "enroute",
                       "chart": c,
                       "edition": iso} for c in args.enroute],
        })
    if args.supplement:
        iso, _ = editions["afd"]
        edition_dir = os.path.join(args.target, "afd", iso)
        for prefix in args.supplement:
            pages = sorted(n for n in os.listdir(edition_dir)
                           if n.upper().startswith(prefix.upper() + "_")
                           and n.lower().endswith(".pdf"))
            if not pages:
                sys.exit("No Chart Supplement pages with prefix %r in %s"
                         % (prefix, iso))
            sections.append({
                "title": "Supplement %s" % prefix.upper(),
                "items": [{"label": p, "kind": "pdf",
                           "pkind": "supplement",
                           "src": os.path.join(edition_dir, p)}
                          for p in pages],
            })

    # Tiled rendering for sectional/enroute: probe headers now
    # (dims for the packet/client view math), decode lazily on
    # first cache-missing tile.  Probe failure (no Pillow,
    # undecodable sectional image) falls back to the PDF iframe
    # for that page — logged, never silent.
    cache_root = _tile_cache_root(args)
    for sec in sections:
        for item in sec["items"]:
            if item.get("pkind") not in ("sectional", "enroute"):
                continue
            try:
                if item["pkind"] == "enroute":
                    item["source"] = open_enroute_source(
                        args.target, item["edition"], item["chart"],
                        cache_root)
                else:
                    item["source"] = open_sectional_source(
                        item["src"], item["label"],
                        editions["visual"][0], cache_root)
            except Exception as e:
                print("Chart %s: tiled rendering unavailable (%s) — "
                      "serving PDF page instead"
                      % (item["label"], e),
                      file=sys.stderr, flush=True)
                item["source"] = None

    packet = {
        "generated": today.isoformat(),
        "expired": expired,
        "editions": {p: {"effective": editions[p][1]["effective"],
                         "superseded": editions[p][1]["superseded"]}
                     for p in wanted},
        "disclaimer": kb.DISCLAIMER,
        "sections": [{"title": s["title"],
                      "items": [{"label": i["label"],
                                 "cat": i.get("cat"),
                                 # Client pins sectional/enroute pages
                                 # in its keep-alive pool (view state
                                 # must survive flipping away/back).
                                 "kind": i.get("pkind", "plate"),
                                 # Tiled chart surface when the
                                 # server holds the raster; dims let
                                 # the client fit/zoom before tiles.
                                 "tiled": bool(i.get("source")),
                                 "w": i["source"].w if i.get("source")
                                      else None,
                                 "h": i["source"].h if i.get("source")
                                      else None}
                                for i in s["items"]]}
                     for s in sections],
    }
    return packet, sections


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kneeboard</title>
<style>
  * { box-sizing: border-box; margin: 0; }
  body { background:#0b0e13; color:#e8edf4; font:16px/1.4 system-ui,sans-serif;
         height:100vh; display:flex; flex-direction:column; overflow:hidden; }
  #strip { display:flex; gap:1.2em; align-items:center; padding:.45em .9em;
           background:#131926; border-bottom:2px solid #2a9d8f; flex-wrap:wrap; }
  #strip.expired { border-bottom-color:#e63946; background:#2a1215; }
  #strip b { color:#ffd166; letter-spacing:.04em; }
  #strip .ed { color:#aeb9c9; font-size:.92em; }
  #strip .ed b { color:#e8edf4; }
  #strip button { margin-left:auto; }
  button { background:#1d2739; color:#e8edf4; border:1px solid #3a4a66;
           border-radius:8px; padding:.5em 1em; font-size:1em; cursor:pointer;
           min-height:48px; }
  button:active, button:focus-visible { outline:2px solid #ffd166; }
  #main { flex:1; display:flex; min-height:0; }
  #rail { width:300px; min-width:220px; overflow-y:auto; background:#0f141f;
          border-right:1px solid #26314a; padding:.6em; }
  #rail h2 { font-size:.95em; text-transform:uppercase; letter-spacing:.12em;
             color:#ffd166; margin:.9em .3em .4em; }
  #rail h2:first-child { margin-top:.2em; }
  #rail .sec { border-radius:8px; }
  #rail .sec.dragging { opacity:.45; outline:2px dashed #ffd166; }
  #rail h2 .grip { cursor:grab; touch-action:none; user-select:none;
                   -webkit-user-select:none; display:inline-block;
                   padding:.35em .45em; margin:-.35em 0; color:#aeb9c9; }
  #rail h2 .grip:active { cursor:grabbing; }
  #resetorder, #resetitems { width:100%; margin-top:.5em; min-height:44px; }
  #resetorder { margin-top:1em; }
  #rail .item { display:block; width:100%; text-align:left; margin:.25em 0;
                padding:.7em .8em; min-height:52px; font-size:1.02em; }
  #rail .item.active { background:#2a9d8f; color:#06231f; font-weight:700;
                       border-color:#2a9d8f; }
  #rail .row { display:flex; gap:.3em; align-items:stretch; }
  #rail .row .item { flex:1; min-width:0; }
  #rail .row.dragging { opacity:.45; outline:2px dashed #ffd166;
                        border-radius:8px; }
  #rail .igrip { width:44px; min-height:52px; margin:.25em 0; padding:0;
                 font-size:1em; color:#aeb9c9; flex:none; cursor:grab;
                 touch-action:none; user-select:none;
                 -webkit-user-select:none; }
  #rail .igrip:active { cursor:grabbing; }
  #rail .tuckbtn { width:52px; min-height:52px; margin:.25em 0; padding:0;
                   font-size:1.15em; color:#aeb9c9; flex:none; }
  /* One global tucked area at the rail's bottom: the main rail above
     it holds only sections/groups with visible items. */
  #tuckedarea { margin-top:1.1em; border-top:1px dashed #3a4a66;
                padding-top:.6em; }
  #tuckedarea .drawer { width:100%; margin:.25em 0; min-height:48px;
                  text-align:left; color:#aeb9c9; border-style:dashed;
                  font-size:.95em; }
  #tuckedarea h3 { font-size:.9em; text-transform:uppercase;
                   letter-spacing:.1em; color:#aeb9c9;
                   margin:.9em .3em .3em; }
  #rail .tucked .item { opacity:.55; font-size:.95em; }
  #rail .tuckedcat .catname { opacity:.75; display:flex;
                   align-items:center; }
  #rail .cathead { display:flex; gap:.3em; align-items:stretch;
                   margin:.7em 0 .15em; }
  #rail .cathead .catname { flex:1; min-width:0; text-align:left;
                   min-height:48px; padding:.55em .7em; color:#ffd166;
                   text-transform:uppercase; letter-spacing:.08em;
                   font-size:.92em; font-weight:700; }
  #rail .cathead .cattuck { width:52px; min-height:48px; padding:0;
                   font-size:1.1em; color:#aeb9c9; flex:none; }
  #rail .untuckall { width:100%; margin:.25em 0; min-height:44px;
                     color:#ffd166; font-size:.95em; }
  #stage { flex:1; position:relative; background:#05070a; overflow:hidden; }
  /* Keep-alive pool: every visited page keeps its own iframe, hidden
     with visibility (NOT display:none, which can tear down the PDF
     plugin and its zoom/pan state).  Flipping back to a sectional
     shows the exact view the pilot left. */
  .pagewrap { position:absolute; inset:0; visibility:hidden;
              pointer-events:none; }
  .pagewrap.current { visibility:visible; pointer-events:auto; z-index:1; }
  /* Rotation wrapper: JS sizes it to the pane (dimensions swapped at
     90/270) and centers it, then rotate+scale fits it to the pane
     with no clipping.  The watermark stays outside, always upright. */
  .rotwrap { position:absolute; left:50%; top:50%; }
  .rotwrap iframe { width:100%; height:100%; border:0; display:block; }
  /* Tiled chart surface: canvas tiles + overlay canvas (future
     bearing/distance drawing lives on the overlay, same
     transform).  touch-action none so pointer events own pan and
     pinch instead of the browser scrolling/zooming the page. */
  .chartsurf { position:absolute; inset:0; overflow:hidden;
               background:#05070a; cursor:grab; touch-action:none; }
  .chartsurf:active { cursor:grabbing; }
  .chartsurf canvas { position:absolute; inset:0; display:block; }
  #wm { position:absolute; inset:0; display:none; place-items:center;
        pointer-events:none; z-index:2; }
  #wm span { font-size:15vw; font-weight:900; color:rgba(230,57,70,.28);
             transform:rotate(-24deg); letter-spacing:.1em; }
  body.expired #wm { display:grid; }
  #bar { display:flex; gap:.6em; align-items:center; padding:.5em .9em;
         background:#131926; border-top:1px solid #26314a; }
  #bar .nav { flex:1; font-size:1.25em; min-height:60px; }
  #pos { color:#aeb9c9; min-width:9em; text-align:center; }
  #rotate { min-height:60px; min-width:7.5em; font-size:1.1em; }
  .overlay { position:fixed; inset:0; background:rgba(4,6,10,.88);
             display:none; place-items:center; z-index:9; }
  .overlay.open { display:grid; }
  .card { background:#131926; border:1px solid #3a4a66; border-radius:12px;
          padding:1.4em 1.6em; max-width:min(92vw,560px); }
  .card h2 { color:#ffd166; margin-bottom:.6em; }
  .card td { padding:.25em 1em .25em 0; }
  @media (max-width:760px) { #rail { width:38vw; } }
</style></head><body>
<div id="strip"></div>
<div id="main">
  <nav id="rail" aria-label="Packet index"></nav>
  <div id="stage"><div id="pool"></div>
    <div id="wm"><span>EXPIRED</span></div></div>
</div>
<div id="bar">
  <button class="nav" id="prev">&#9664; Prev</button>
  <div id="pos"></div>
  <button id="rotate" title="Rotate page 90&deg; (r); Shift+R resets">&#10227; Rotate</button>
  <button class="nav" id="next">Next &#9654;</button>
</div>
<div class="overlay" id="help"><div class="card"><h2>Keys</h2><table>
<tr><td><b>j / k</b> or arrows</td><td>next / previous page</td></tr>
<tr><td><b>1..9</b></td><td>jump to visible section (current order;
a section with everything tucked leaves the rail and its number
goes to the next visible section)</td></tr>
<tr><td><b>Shift+J / Shift+K</b></td><td><b>move current section down /
up</b> ([ and ] too) — the reliable path for a section taller than
the screen, where dragging is awkward</td></tr>
<tr><td><b>drag &#9776;</b></td><td>drag a section header to rearrange
sections into flight order</td></tr>
<tr><td><b>0</b></td><td>reset <b>section</b> order to command order
(item order is Alt+0)</td></tr>
<tr><td><b>drag item &#9776;</b></td><td>drag an item's grip to
rearrange items <b>within their group</b> — within the category for
airport plates, within the section otherwise. Works in the tucked
area too, so you can order plates before untucking them. Item order
is remembered per packet</td></tr>
<tr><td><b>Alt+J / Alt+K</b></td><td>move current item down / up
within its group (Shift+J/K moves the whole section)</td></tr>
<tr><td><b>Alt+0</b></td><td>reset item order to chart order
(section order untouched)</td></tr>
<tr><td><b>category &#2935;</b></td><td>airport plates group by category
(Diagram / Departures / Arrivals / Approaches / Other); the button on a
category header tucks the whole category at once, and the header
itself collapses/expands the list (collapse only hides rail rows —
j/k still flows through them; tuck is what skips). A category down
to one visible document flattens: no header, the document sits
directly in the section; untuck another and the group returns. The
sidebar is ruthless: any group or section with nothing visible
disappears from the main rail entirely. Everything tucked waits in
<b>one tucked area at the bottom</b>, which recreates the full
structure — section, then category, then items, with the same
one-document flattening — each level with a &#8617; button to untuck
that item, category, or whole section at once</td></tr>
<tr><td><b>x</b></td><td>tuck current item out of the flight flow
(skipped by j/k and Prev/Next; still in the tucked area below)</td></tr>
<tr><td><b>Shift+X</b></td><td>untuck all items in the current section
(works even while viewing a tucked page whose section has left the
rail)</td></tr>
<tr><td><b>r</b> / <b>&#10227; Rotate</b></td><td>rotate current page
90&deg; (0&rarr;90&rarr;180&rarr;270) for landscape plates; remembered
per page, so flipping away and back keeps orientation. Never
auto-rotates — the pilot decides</td></tr>
<tr><td><b>Shift+R</b></td><td>reset current page rotation to 0&deg;</td></tr>
<tr><td><b>+ / -</b></td><td>zoom, remembered <b>per page</b></td></tr>
<tr><td><b>drag / wheel / pinch</b></td><td>sectional and enroute
charts render as tiles on a pan/zoom surface (the browser PDF
viewer cannot keep small print readable on a 24000px chart):
drag to pan, wheel zooms to the cursor, pinch zooms, double-click
steps in (Shift+double-click steps out), + / - zoom the center.
Your exact center and scale are remembered per chart — flip to a
plate and back and the chart is precisely where you left it, even
after a reload</td></tr>
<tr><td><b>f</b></td><td>fullscreen</td></tr>
<tr><td><b>?</b></td><td>this help</td></tr></table>
<p style="margin-top:.8em"><button onclick="toggle('help')">Close</button></p>
</div></div>
<div class="overlay" id="disc"><div class="card"><h2>Preflight disclaimer</h2>
<div id="discbody"></div>
<p style="margin-top:.8em"><button onclick="toggle('disc')">Close</button></p>
</div></div>
<script>
let packet=null, flat=[], cur=0, order=[], storeKey=null;
// Tucked items: server page indices folded out of the flight flow.
// They stay loaded and viewable (one tucked area at the rail's
// bottom), but j/k and Prev/Next skip them. Nothing is removed —
// tucking is reversible.  Sections/groups with zero visible items
// leave the main rail entirely.
let tucked=new Set(), tuckedOpen=false, collapsedCats=new Set();
// Per-page rotation in degrees, keyed by server page index.  Manual
// only — landscape plates are never auto-rotated; the pilot decides,
// and the choice is remembered for that page in this packet.
let rotations={};
// Per-page zoom percent (+/- keys), keyed by server page index, so
// returning to a page restores its zoom instead of a global one.
let zooms={};
// Pilot item order within each group, keyed 'sectionIdx|category'
// (category '' for ungrouped sections): arrays of server page
// indices.  Absent group = chart order.  Persisted per packet.
let itemOrder={};
// Tiled-chart view state per server index: {cx, cy, scale} —
// center in source pixels, scale = screen px per source px.
// Persisted with the rest, so a chart reopens exactly as left.
let chartViews={};
// Keep-alive page pool: server index -> {wrap, rot, iframe, pinned,
// lastUsed}.  A visited page's iframe is hidden, never reloaded, so
// the native PDF viewer's zoom/pan survives flipping away and back
// (the cross-country sim lesson: re-finding your place on the
// sectional cost more cockpit time than the chart was worth).
// Sectional/enroute pages are pinned; other pages LRU-evict past
// POOL_CAP so a hub packet cannot hold 115 PDF plugins in memory.
const pool=new Map(), POOL_CAP=8;
let poolClock=0;
const CAT_ORDER=['Airport Diagram','Departures (SID/DP)','Arrivals (STAR)',
                 'Approaches','Other'];
// Smart flattening: a category with exactly one visible document
// drops its header level and the document sits at section root (in
// taxonomy position).  Zero visible hides the category entirely —
// no empty header; its documents wait in the tucked area at the
// rail's bottom, and untucking from there (or Shift+X) brings the
// category back.  A section with zero visible items leaves the
// main rail the same way.  2+ visible gets the full group.  The
// tucked area applies the same rule to its tucked counts,
// recreating section -> category -> items for sifting.  Purely
// derived from the tucked set — no extra stored state, so tucking
// down to one flattens, tucking all hides, untucking regroups.
function catDisplay(visCount){
  return visCount===0?'hidden':visCount===1?'flat':'group';
}
function itemLabel(it){ return typeof it==='string'?it:it.label; }
function itemCat(it){ return typeof it==='string'?null:(it.cat||null); }
function itemKind(it){ return typeof it==='string'?'plate':(it.kind||'plate'); }
function groupKey(sec, cat){ return sec+'|'+(cat||''); }
function visibleSections(){
  // Sections with at least one untucked item, in display order.
  // Rail numbering and 1..9 jump keys count these only.
  return order.filter(si=>flat.some(
    f=>f.sec===si && !tucked.has(f.server)));
}
const $=id=>document.getElementById(id);
function toggle(id){ $(id).classList.toggle('open'); }
// Sections keep their server identity (original index); `order` is the
// display permutation the pilot chose. The server is never told to
// infer flight sequence from argument order — rearranging is manual.
function signature(){
  return 'kneeboard-order:' + packet.sections.map(
    s=>s.title+'('+s.items.map(itemLabel).join(',')+')').join('|');
}
function saveOrder(){
  try{ localStorage.setItem(storeKey, JSON.stringify(
    {order, tucked:[...tucked], collapsedCats:[...collapsedCats],
     rotations, zooms, itemOrder, chartViews}));
  }catch(e){}
}
function loadOrder(){
  order = packet.sections.map((_,i)=>i);
  tucked = new Set();
  rotations = {}; zooms = {}; itemOrder = {}; chartViews = {};
  const total = packet.sections.reduce((n,s)=>n+s.items.length,0);
  try{
    const saved = JSON.parse(localStorage.getItem(storeKey)||'null');
    // Back-compat: earlier builds stored the bare order array.
    const savedOrder = Array.isArray(saved) ? saved
                     : (saved && saved.order);
    if(Array.isArray(savedOrder) && savedOrder.length===order.length &&
       [...savedOrder].sort((a,b)=>a-b).every((v,i)=>v===i))
      order=savedOrder;
    if(saved && Array.isArray(saved.tucked))
      tucked = new Set(saved.tucked.filter(
        v=>Number.isInteger(v) && v>=0 && v<total));
    if(saved && Array.isArray(saved.collapsedCats))
      collapsedCats = new Set(saved.collapsedCats.filter(
        c=>typeof c==='string'));
    if(saved && saved.rotations && typeof saved.rotations==='object')
      for(const [k,v] of Object.entries(saved.rotations)){
        const idx=+k;
        if(Number.isInteger(idx) && idx>=0 && idx<total &&
           [90,180,270].includes(v)) rotations[idx]=v;
      }
    if(saved && saved.zooms && typeof saved.zooms==='object')
      for(const [k,v] of Object.entries(saved.zooms)){
        const idx=+k;
        if(Number.isInteger(idx) && idx>=0 && idx<total &&
           Number.isFinite(v) && v>=25 && v<=400 && v!==100)
          zooms[idx]=v;
      }
    // Item order: absent in older saves (chart order then).  Keep
    // only in-range, de-duplicated server indices per group.
    if(saved && saved.itemOrder && typeof saved.itemOrder==='object')
      for(const [k,v] of Object.entries(saved.itemOrder)){
        if(!Array.isArray(v)) continue;
        const clean=[...new Set(v.filter(
          x=>Number.isInteger(x) && x>=0 && x<total))];
        if(clean.length>1) itemOrder[k]=clean;
      }
    if(saved && saved.chartViews &&
       typeof saved.chartViews==='object')
      for(const [k,v] of Object.entries(saved.chartViews)){
        const idx=+k;
        if(Number.isInteger(idx) && idx>=0 && idx<total && v &&
           Number.isFinite(v.cx) && Number.isFinite(v.cy) &&
           Number.isFinite(v.scale) && v.scale>0)
          chartViews[idx]={cx:v.cx, cy:v.cy, scale:v.scale};
      }
  }catch(e){}
}
function orderedFlat(){
  // Pages in display order, each carrying its server page index.
  const out=[];
  order.forEach(si=>packet.sections[si].items.forEach((it,ii)=>{
    let server=0;
    for(let s=0;s<si;s++) server+=packet.sections[s].items.length;
    out.push({sec:si, title:packet.sections[si].title,
              label:itemLabel(it), cat:itemCat(it), kind:itemKind(it),
              tiled:!!(it && it.tiled), w:it&&it.w, h:it&&it.h,
              server:server+ii});
  }));
  // Pilot item order: within each group (category for airport
  // plates, section otherwise) the members permute among the slots
  // the group already occupies — category positions and section
  // boundaries never move, only the sequence inside the group.
  // Members missing from a saved order (new chart edition) keep
  // chart order after the ranked ones.
  const groups=new Map();
  out.forEach((f,idx)=>{
    const k=groupKey(f.sec,f.cat);
    if(!groups.has(k)) groups.set(k,[]);
    groups.get(k).push(idx);
  });
  groups.forEach((slots,k)=>{
    const saved=itemOrder[k];
    if(!saved || slots.length<2) return;
    const rank=new Map(saved.map((srv,i)=>[srv,i]));
    const members=slots.map(i=>out[i]).sort((a,b)=>
      (rank.has(a.server)?rank.get(a.server):Infinity)-
      (rank.has(b.server)?rank.get(b.server):Infinity) ||
      a.server-b.server);
    slots.forEach((slot,i)=>{ out[slot]=members[i]; });
  });
  return out;
}
function groupMembers(sec, cat){
  // Current group sequence as server indices, in flight-flow order.
  return flat.filter(f=>f.sec===sec && (f.cat||null)===(cat||null))
             .map(f=>f.server);
}
function setGroupOrder(sec, cat, servers){
  itemOrder[groupKey(sec,cat)]=servers;
}
function sectionCats(si){
  const cats=[...new Set(flat.filter(f=>f.sec===si).map(f=>f.cat))]
    .sort((a,b)=>CAT_ORDER.indexOf(a)-CAT_ORDER.indexOf(b));
  return {cats, grouped: cats.length>1 || (cats.length===1 && !!cats[0])};
}
function makeItemRow({f,idx}, isTucked){
  const row=document.createElement('div');
  row.className='row'+(isTucked?' tucked':'');
  row.dataset.server=f.server;
  row.dataset.group=groupKey(f.sec,f.cat);
  const grip=document.createElement('button');
  grip.className='igrip'; grip.textContent='\u2630';
  grip.title='Drag to rearrange within group (Alt+J/K too)';
  grip.setAttribute('aria-label','Drag to rearrange '+f.label);
  row.appendChild(grip);
  const b=document.createElement('button');
  b.className='item'; b.textContent=f.label; b.id='item-'+idx;
  b.onclick=()=>show(idx); row.appendChild(b);
  const t=document.createElement('button');
  t.className='tuckbtn';
  t.textContent=isTucked?'\u21a9':'\u2935';
  t.title=isTucked?'Untuck back into the flight flow'
                  :'Tuck out of the flight flow (x)';
  t.setAttribute('aria-label',(isTucked?'Untuck ':'Tuck ')+f.label);
  t.onclick=()=>isTucked?untuckItem(idx):tuckItem(idx);
  row.appendChild(t);
  attachItemDrag(grip, row, f);
  return row;
}
function renderRail(){
  flat = orderedFlat();
  const rail=$('rail'); rail.innerHTML='';
  // Main rail: ONLY sections with visible items.  A section whose
  // items are all tucked vanishes from here (numbering and jump
  // keys count visible sections); its pages wait in the one tucked
  // area at the bottom.  Same for categories inside a section.
  visibleSections().forEach((si,pos)=>{
    const sec=packet.sections[si];
    const wrap=document.createElement('div');
    wrap.className='sec'; wrap.dataset.sec=si;
    const h=document.createElement('h2');
    const grip=document.createElement('span');
    grip.className='grip'; grip.textContent='\u2630 ';
    grip.title='Drag to rearrange section';
    grip.setAttribute('aria-label','Drag to rearrange '+sec.title);
    h.appendChild(grip);
    const mine=flat.map((f,idx)=>({f,idx})).filter(x=>x.f.sec===si);
    const nTucked=mine.filter(x=>tucked.has(x.f.server)).length;
    h.appendChild(document.createTextNode((pos+1)+' \u00b7 '+sec.title+
      ' ('+(mine.length-nTucked)+
      (nTucked?'/'+mine.length:'')+')'));
    wrap.appendChild(h);
    const visible=mine.filter(x=>!tucked.has(x.f.server));
    const {cats, grouped}=sectionCats(si);
    if(!grouped) visible.forEach(x=>wrap.appendChild(makeItemRow(x,false)));
    else cats.forEach(cat=>{
      const inCat=mine.filter(x=>x.f.cat===cat);
      const visCat=inCat.filter(x=>!tucked.has(x.f.server));
      const disp=catDisplay(visCat.length);
      if(disp==='hidden') return;  // all tucked: tucked area holds them
      if(disp==='flat'){
        // One visible doc: no header, no collapse, no category
        // tuck button — the item's own tuck button suffices.
        wrap.appendChild(makeItemRow(visCat[0],false)); return;
      }
      const key=si+'|'+cat;
      const head=document.createElement('div'); head.className='cathead';
      const name=document.createElement('button');
      name.className='catname';
      name.textContent=(collapsedCats.has(key)?'\u25b8 ':'\u25be ')+cat+
        ' ('+visCat.length+(visCat.length<inCat.length?
          '/'+inCat.length:'')+')';
      name.setAttribute('aria-expanded', !collapsedCats.has(key));
      name.title='Collapse/expand list (j/k still flows through)';
      name.onclick=()=>{ collapsedCats.has(key)?
          collapsedCats.delete(key):collapsedCats.add(key);
        rerenderKeep(); };
      head.appendChild(name);
      // Header only renders with 2+ visible, so this button always
      // tucks; untucking a hidden category happens in the tucked area.
      const tb=document.createElement('button');
      tb.className='cattuck';
      tb.textContent='\u2935';
      tb.title='Tuck whole category';
      tb.setAttribute('aria-label','Tuck '+cat+' in '+sec.title);
      tb.onclick=()=>tuckCategory(si,cat,false);
      head.appendChild(tb); wrap.appendChild(head);
      if(!collapsedCats.has(key))
        visCat.forEach(x=>wrap.appendChild(makeItemRow(x,false)));
    });
    rail.appendChild(wrap);
    attachDrag(grip, wrap, si);
  });
  // One global tucked area: full structure recreated — section,
  // then category, then items — so sifting a hub's tucked plates
  // is by type, not by scroll.  Untuck works at every level.
  const nTuckedAll=flat.filter(f=>tucked.has(f.server)).length;
  if(nTuckedAll){
    const area=document.createElement('div'); area.id='tuckedarea';
    const d=document.createElement('button');
    d.className='drawer';
    d.textContent=(tuckedOpen?'\u25be':'\u25b8')+
      ' tucked ('+nTuckedAll+')';
    d.setAttribute('aria-expanded', tuckedOpen);
    d.onclick=()=>{ tuckedOpen=!tuckedOpen; rerenderKeep(); };
    area.appendChild(d);
    if(tuckedOpen) order.forEach(si=>{
      const sec=packet.sections[si];
      const mine=flat.map((f,idx)=>({f,idx}))
        .filter(x=>x.f.sec===si && tucked.has(x.f.server));
      if(!mine.length) return;
      const h=document.createElement('h3');
      h.textContent=sec.title+' ('+mine.length+' tucked)';
      area.appendChild(h);
      const {cats, grouped}=sectionCats(si);
      if(!grouped) mine.forEach(x=>area.appendChild(makeItemRow(x,true)));
      else cats.forEach(cat=>{
        const inCat=mine.filter(x=>x.f.cat===cat);
        const disp=catDisplay(inCat.length);
        if(disp==='hidden') return;
        if(disp==='flat'){
          area.appendChild(makeItemRow(inCat[0],true)); return;
        }
        const head=document.createElement('div');
        head.className='cathead tuckedcat';
        const name=document.createElement('div');
        name.className='catname';
        name.textContent=cat+' ('+inCat.length+' tucked)';
        head.appendChild(name);
        const tb=document.createElement('button');
        tb.className='cattuck';
        tb.textContent='\u21a9';
        tb.title='Untuck whole category back into the flight flow';
        tb.setAttribute('aria-label',
          'Untuck all '+cat+' in '+sec.title);
        tb.onclick=()=>tuckCategory(si,cat,true);
        head.appendChild(tb); area.appendChild(head);
        inCat.forEach(x=>area.appendChild(makeItemRow(x,true)));
      });
      const all=document.createElement('button');
      all.className='untuckall';
      all.textContent='Untuck all in '+sec.title;
      all.onclick=()=>untuckSection(si); area.appendChild(all);
    });
    rail.appendChild(area);
  }
  const reset=document.createElement('button');
  reset.id='resetorder'; reset.textContent='Reset section order (0)';
  reset.onclick=resetOrder; rail.appendChild(reset);
  const resetItems=document.createElement('button');
  resetItems.id='resetitems';
  resetItems.textContent='Reset item order (Alt+0)';
  resetItems.onclick=resetItemOrder; rail.appendChild(resetItems);
}
function applyOrder(keepServer){
  renderRail(); saveOrder();
  const idx=flat.findIndex(f=>f.server===keepServer);
  show(idx<0?0:idx, true);
}
function moveSection(si, delta){
  // Swap with the next VISIBLE section that way: hidden (all-tucked)
  // sections keep their place in the full order, and moving a
  // section the pilot can see always has a visible effect — even
  // when the current page is tucked and its section has left the rail.
  const pos=order.indexOf(si);
  if(pos<0) return;
  const vis=new Set(visibleSections());
  let next=pos+delta;
  while(next>=0 && next<order.length && !vis.has(order[next]))
    next+=delta;
  if(next<0||next>=order.length) return;
  const keep=flat[cur].server;
  [order[pos],order[next]]=[order[next],order[pos]];
  applyOrder(keep);
}
function moveItem(delta){
  // Alt+J/K: move the current item within its group.  At the group
  // boundary it stops — items never cross into another category or
  // section; that structure is the chart's, not the pilot's to break.
  if(!flat.length) return;
  const f=flat[cur];
  const members=groupMembers(f.sec,f.cat);
  const pos=members.indexOf(f.server), next=pos+delta;
  if(pos<0||next<0||next>=members.length) return;
  [members[pos],members[next]]=[members[next],members[pos]];
  setGroupOrder(f.sec,f.cat,members);
  rerenderKeep();
}
function resetItemOrder(){
  itemOrder={};
  rerenderKeep();  // section order and tucked state untouched
}
function resetOrder(){
  const keep=flat.length?flat[cur].server:0;
  order=packet.sections.map((_,i)=>i);
  saveOrder();  // order resets; tucked items stay tucked
  renderRail();
  const idx=flat.findIndex(f=>f.server===keep);
  show(idx<0?0:idx, true);
}
function rerenderKeep(noScroll){
  const keep=flat.length?flat[cur].server:0;
  renderRail(); saveOrder();
  const idx=flat.findIndex(f=>f.server===keep);
  show(idx<0?0:idx, true, noScroll);
}
function nextVisible(from, dir){
  // Next untucked page in flight flow; -1 if none that way.
  for(let i=from+dir;i>=0&&i<flat.length;i+=dir)
    if(!tucked.has(flat[i].server)) return i;
  return -1;
}
function step(dir){
  const idx=nextVisible(cur, dir);
  if(idx>=0) show(idx);
}
function tuckItem(idx){
  tucked.add(flat[idx].server);
  if(idx===cur){
    // Advance to the next visible page (else previous, else stay).
    let dest=nextVisible(cur,1);
    if(dest<0) dest=nextVisible(cur,-1);
    renderRail(); saveOrder();
    show(dest<0?cur:dest);
  } else rerenderKeep();
}
function untuckItem(idx){
  tucked.delete(flat[idx].server);
  rerenderKeep();
}
function untuckSection(si){
  flat.forEach(f=>{ if(f.sec===si) tucked.delete(f.server); });
  rerenderKeep();
}
function tuckCategory(si, cat, untuck){
  // Whole-category tuck/untuck: same tucked state as per-item tuck,
  // so tucked area, j/k skip and persistence compose unchanged.
  const inCat=flat.filter(f=>f.sec===si&&f.cat===cat);
  if(untuck){ inCat.forEach(f=>tucked.delete(f.server)); rerenderKeep();
    return; }
  const curTucked=inCat.some(f=>f.server===flat[cur].server);
  inCat.forEach(f=>tucked.add(f.server));
  if(curTucked){
    let dest=nextVisible(cur,1);
    if(dest<0) dest=nextVisible(cur,-1);
    renderRail(); saveOrder(); show(dest<0?cur:dest);
  } else rerenderKeep();
}
function attachDrag(grip, wrap, si){
  // Pointer events: one path for mouse and touch.  Reorder only when
  // the pointer crosses the target section's midpoint (plus a small
  // hysteresis band) — crossing a tall section's edge alone no
  // longer flip-flops the order (the jitter Julian felt at KATL).
  // Near the rail's top/bottom edge the rail auto-scrolls, so a
  // section taller than the viewport can still be dragged; for
  // those, Shift+J/K remains the reliable path (see help).
  grip.addEventListener('pointerdown', e=>{
    e.preventDefault();
    grip.setPointerCapture(e.pointerId);
    wrap.classList.add('dragging');
    let lastY=e.clientY, scrollTimer=null;
    const rail=$('rail');
    const tryReorder=y=>{
      const secs=[...document.querySelectorAll('#rail .sec')];
      const target=secs.find(el=>{
        const r=el.getBoundingClientRect();
        return y>=r.top && y<=r.bottom;
      });
      if(!target || target===wrap) return;
      const from=order.indexOf(si), to=order.indexOf(+target.dataset.sec);
      if(from<0||to<0||from===to) return;
      const r=target.getBoundingClientRect(), mid=r.top+r.height/2;
      const HYST=10;
      if(to>from && y<mid+HYST) return;   // dragging down: pass midpoint
      if(to<from && y>mid-HYST) return;   // dragging up: pass midpoint
      const keep=flat[cur].server;
      order.splice(from,1); order.splice(to,0,si);
      applyOrder(keep);
      wrap=document.querySelector('#rail .sec[data-sec="'+si+'"]')||wrap;
      wrap.classList.add('dragging');
    };
    const move=ev=>{
      lastY=ev.clientY;
      tryReorder(lastY);
      const rr=rail.getBoundingClientRect(), EDGE=56;
      const dy = lastY<rr.top+EDGE ? -Math.ceil((rr.top+EDGE-lastY)/4)
               : lastY>rr.bottom-EDGE ? Math.ceil((lastY-(rr.bottom-EDGE))/4)
               : 0;
      if(dy && !scrollTimer){
        scrollTimer=setInterval(()=>{
          const rr2=rail.getBoundingClientRect();
          const d = lastY<rr2.top+EDGE ? -12
                  : lastY>rr2.bottom-EDGE ? 12 : 0;
          if(!d){ clearInterval(scrollTimer); scrollTimer=null; return; }
          rail.scrollTop+=d;
          tryReorder(lastY);
        }, 30);
      }
    };
    const up=()=>{
      if(scrollTimer) clearInterval(scrollTimer);
      document.removeEventListener('pointermove',move);
      document.removeEventListener('pointerup',up);
      document.removeEventListener('pointercancel',up);
      document.querySelectorAll('#rail .sec.dragging')
        .forEach(el=>el.classList.remove('dragging'));
      saveOrder();
    };
    document.addEventListener('pointermove',move);
    document.addEventListener('pointerup',up);
    document.addEventListener('pointercancel',up);
  });
}
function attachItemDrag(grip, row, f){
  // Drag an item within its group (category for plates, section
  // otherwise) — same pointer/midpoint-hysteresis/edge-autoscroll
  // discipline as section drag.  Only rows of the same group are
  // targets, in whichever rail area they currently sit (main rail
  // or tucked area), so ordering tucked plates works too.
  grip.addEventListener('pointerdown', e=>{
    e.preventDefault();
    try{ grip.setPointerCapture(e.pointerId); }catch(err){}
    const key=groupKey(f.sec,f.cat);
    let lastY=e.clientY, scrollTimer=null;
    const rail=$('rail');
    const mark=()=>{
      document.querySelectorAll('#rail .row.dragging')
        .forEach(el=>el.classList.remove('dragging'));
      const el=document.querySelector(
        '#rail .row[data-server="'+f.server+'"]');
      if(el) el.classList.add('dragging');
    };
    mark();
    const tryReorder=y=>{
      const rows=[...document.querySelectorAll('#rail .row')]
        .filter(el=>el.dataset.group===key);
      const target=rows.find(el=>{
        const r=el.getBoundingClientRect();
        return y>=r.top && y<=r.bottom;
      });
      if(!target || +target.dataset.server===f.server) return;
      const members=groupMembers(f.sec,f.cat);
      const from=members.indexOf(f.server);
      const to=members.indexOf(+target.dataset.server);
      if(from<0||to<0||from===to) return;
      const r=target.getBoundingClientRect(), mid=r.top+r.height/2;
      const HYST=8;
      if(to>from && y<mid+HYST) return;
      if(to<from && y>mid-HYST) return;
      members.splice(from,1); members.splice(to,0,f.server);
      setGroupOrder(f.sec,f.cat,members);
      rerenderKeep(true);  // no scroll-into-view fighting the drag
      mark();
    };
    const move=ev=>{
      lastY=ev.clientY;
      tryReorder(lastY);
      const rr=rail.getBoundingClientRect(), EDGE=56;
      const dy = lastY<rr.top+EDGE || lastY>rr.bottom-EDGE;
      if(dy && !scrollTimer){
        scrollTimer=setInterval(()=>{
          const rr2=rail.getBoundingClientRect();
          const d = lastY<rr2.top+EDGE ? -12
                  : lastY>rr2.bottom-EDGE ? 12 : 0;
          if(!d){ clearInterval(scrollTimer); scrollTimer=null; return; }
          rail.scrollTop+=d;
          tryReorder(lastY);
        }, 30);
      }
    };
    const up=()=>{
      if(scrollTimer) clearInterval(scrollTimer);
      document.removeEventListener('pointermove',move);
      document.removeEventListener('pointerup',up);
      document.removeEventListener('pointercancel',up);
      document.querySelectorAll('#rail .row.dragging')
        .forEach(el=>el.classList.remove('dragging'));
      saveOrder();
    };
    document.addEventListener('pointermove',move);
    document.addEventListener('pointerup',up);
    document.addEventListener('pointercancel',up);
  });
}
async function load(){
  packet = await (await fetch('/api/packet.json')).json();
  storeKey = signature(); loadOrder();
  if(packet.expired.length) document.body.classList.add('expired');
  const eds = Object.entries(packet.editions).map(([p,e]) =>
    `<span class="ed">${p} <b>${e.effective} \u2192 ${e.superseded}</b></span>`).join('');
  $('strip').className = packet.expired.length ? 'expired' : '';
  $('strip').innerHTML = `<b>KNEEBOARD</b>${packet.expired.length?' <b style="color:#e63946">EXPIRED — GROUND STUDY ONLY</b>':''}`
    + eds + `<span class="ed">generated ${packet.generated}</span>`
    + `<button onclick="toggle('disc')">NOTAMs / disclaimer</button>`;
  $('discbody').innerHTML = packet.disclaimer.map(l=>`<p>${l}</p>`).join('');
  renderRail();
  const first=flat.findIndex(f=>!tucked.has(f.server));
  show(first<0?0:first);
}
function pageZoom(server){ return zooms[server]||100; }
function pageSrc(server){
  return '/page/'+server+'#zoom='+pageZoom(server)+
         '&toolbar=0&navpanes=0';
}
/*CHARTMATH*/
// --- Tiled chart view math (pure; harness-tested) ----------------
// A chart view is {cx, cy, scale}: center in source pixels, scale
// in screen px per source px (CSS px, in the surface's local,
// pre-rotation coordinate frame).  Rotation is a CSS transform on
// the wrapper; pointer deltas are converted into the local frame
// with screenDeltaToLocal so pan direction is always "grab the
// chart" at 0/90/180/270.
const TILE_PX=512;
function chartFitScale(W,H,w,h){ return Math.min(W/w,H/h); }
function chartMaxLevel(w,h){
  return Math.max(0,Math.ceil(Math.log2(Math.max(w,h)/TILE_PX)));
}
function chartLevelForScale(scale,w,h,dpr){
  // Coarsest level whose texel density still meets the screen:
  // level d texels are 2^-d source px; want 2^-d >= scale*dpr,
  // i.e. d <= log2(1/(scale*dpr)).  Floor keeps density >= screen.
  const d=Math.floor(Math.log2(1/(scale*(dpr||1))));
  return Math.max(0,Math.min(chartMaxLevel(w,h),d));
}
function chartClampView(view,W,H,w,h){
  const fit=chartFitScale(W,H,w,h);
  view.scale=Math.max(fit*0.95,Math.min(2,view.scale));
  // Pan clamp: center may leave the chart by a quarter viewport
  // (in source px) so edges can be centered, but the chart can
  // never be lost off-screen.
  const mx=0.25*W/view.scale, my=0.25*H/view.scale;
  view.cx=Math.max(-mx,Math.min(w+mx,view.cx));
  view.cy=Math.max(-my,Math.min(h+my,view.cy));
  return view;
}
function chartZoomAt(view,px,py,W,H,w,h,factor){
  // Zoom keeping the source point under (px,py) fixed on screen.
  const sx=view.cx+(px-W/2)/view.scale;
  const sy=view.cy+(py-H/2)/view.scale;
  view.scale*=factor;
  chartClampView(view,W,H,w,h);
  view.cx=sx-(px-W/2)/view.scale;
  view.cy=sy-(py-H/2)/view.scale;
  chartClampView(view,W,H,w,h);
  return view;
}
function chartVisibleTiles(view,W,H,w,h,dpr){
  const d=chartLevelForScale(view.scale,w,h,dpr);
  const S=TILE_PX*Math.pow(2,d);
  const left=view.cx-W/2/view.scale, right=view.cx+W/2/view.scale;
  const top=view.cy-H/2/view.scale, bottom=view.cy+H/2/view.scale;
  const x0=Math.max(0,Math.floor(left/S));
  const y0=Math.max(0,Math.floor(top/S));
  const x1=Math.min(Math.ceil(w/S)-1,Math.floor((right-1)/S));
  const y1=Math.min(Math.ceil(h/S)-1,Math.floor((bottom-1)/S));
  const tiles=[];
  for(let y=y0;y<=y1;y++) for(let x=x0;x<=x1;x++)
    tiles.push({d,x,y});
  return tiles;
}
function screenDeltaToLocal(dx,dy,deg){
  // Inverse-rotate a screen-space pointer delta into the surface's
  // local frame (wrapper is rotated by deg clockwise).
  switch(((deg%360)+360)%360){
    case 90:  return {dx:dy,  dy:-dx};
    case 180: return {dx:-dx, dy:-dy};
    case 270: return {dx:-dy, dy:dx};
    default:  return {dx, dy};
  }
}
function chartUnderlayTiles(w,h){
  // Coarsest pyramid level: whole chart in ~1-4 tiles.  Drawn
  // scaled beneath the sharp level so dragging never shows
  // blank paper while sharp tiles generate/stream.
  const d=chartMaxLevel(w,h), S=TILE_PX*Math.pow(2,d), tiles=[];
  for(let y=0;y*S<h;y++) for(let x=0;x*S<w;x++) tiles.push({d,x,y});
  return tiles;
}
function chartPrefetchTiles(view,W,H,w,h,dpr){
  // One-tile ring around the visible set, same level: the
  // territory a short drag/zoom reaches next.
  const vis=chartVisibleTiles(view,W,H,w,h,dpr);
  if(!vis.length) return [];
  const d=vis[0].d, S=TILE_PX*Math.pow(2,d);
  const have=new Set(vis.map(t=>t.x+','+t.y));
  const xs=vis.map(t=>t.x), ys=vis.map(t=>t.y);
  const out=[];
  for(let y=Math.min(...ys)-1;y<=Math.max(...ys)+1;y++)
    for(let x=Math.min(...xs)-1;x<=Math.max(...xs)+1;x++){
      if(x<0||y<0||x*S>=w||y*S>=h) continue;
      if(!have.has(x+','+y)) out.push({d,x,y});
    }
  return out;
}
function localPointFromScreen(px,py,W,H,deg){
  // Pointer position relative to stage center -> surface-local px
  // coordinates (surface is W x H local, swapped on screen at
  // 90/270, centered in the stage).
  const d=screenDeltaToLocal(px,py,deg);
  const odd=(deg%180!==0);
  return {x:d.dx+(odd?H:W)/2, y:d.dy+(odd?W:H)/2};
}
/*/CHARTMATH*/

// Tile image cache: url -> {img, loaded, failed}.  Bounded FIFO;
// tiles the browser has are also HTTP-cached immutable, so a
// re-request is cheap even after eviction here.  decode() moves
// JPEG decode off the draw path: a tile only becomes drawable
// once decoded, so drawImage never stalls on a fresh tile.
const tileCache=new Map();
function tileUrl(server,d,x,y){
  return '/tile/'+server+'/'+d+'/'+x+'/'+y+'.jpg';
}
function tilePeek(server,d,x,y){
  return tileCache.get(tileUrl(server,d,x,y))||null;
}
function tileImage(server,d,x,y,onload){
  const url=tileUrl(server,d,x,y);
  let e=tileCache.get(url);
  if(!e){
    e={img:new Image(), loaded:false, failed:false};
    const done=ok=>{
      if(e.loaded||e.failed) return;
      e.loaded=ok; e.failed=!ok; onload();
    };
    e.img.onload=()=>{
      if(e.img.decode) e.img.decode().then(()=>done(true),
                                           ()=>done(true));
      else done(true);
    };
    e.img.onerror=()=>done(false);
    e.img.src=url;
    tileCache.set(url,e);
    if(tileCache.size>384){
      for(const k of tileCache.keys()){
        if(k!==url){ tileCache.delete(k); break; }
      }
    }
  }
  return e;
}
let prefetchTimer=null;
function schedulePrefetch(entry){
  // Idle-time ring prefetch: warm the tiles around the viewport
  // so the next short drag lands on loaded tiles.  Deferred
  // while interacting; one timer, latest entry wins.
  clearTimeout(prefetchTimer);
  const run=()=>{
    if(entry.interacting) return;
    const f=entry.f, surf=entry.surf;
    if(!surf||!surf.clientWidth) return;
    const view=chartViewFor(f,surf.clientWidth,surf.clientHeight);
    for(const t of chartPrefetchTiles(
        view,surf.clientWidth,surf.clientHeight,f.w,f.h,
        window.devicePixelRatio||1))
      tileImage(f.server,t.d,t.x,t.y,()=>{});
  };
  prefetchTimer=setTimeout(()=>{
    if(window.requestIdleCallback)
      requestIdleCallback(run,{timeout:800});
    else run();
  },250);
}
function scheduleDraw(entry){
  // Coalesce redraws to animation frames: pointermove can fire
  // far faster than the canvas can paint.
  if(entry.drawQueued) return;
  entry.drawQueued=true;
  requestAnimationFrame(()=>{
    entry.drawQueued=false;
    if(flat[cur] && flat[cur].server===entry.f.server)
      drawChart(entry);
  });
}
function chartViewFor(f,W,H){
  let v=chartViews[f.server];
  if(!v){
    v={cx:f.w/2, cy:f.h/2, scale:chartFitScale(W,H,f.w,f.h)};
    chartViews[f.server]=v;
  }
  return chartClampView(v,W,H,f.w,f.h);
}
function drawChart(entry){
  const f=entry.f, surf=entry.surf;
  if(!surf) return;
  const W=surf.clientWidth, H=surf.clientHeight;
  if(!W||!H) return;
  const dpr=window.devicePixelRatio||1;
  for(const cv of [entry.canvas, entry.overlay]){
    if(cv.width!==Math.round(W*dpr)||cv.height!==Math.round(H*dpr)){
      cv.width=Math.round(W*dpr); cv.height=Math.round(H*dpr);
      cv.style.width=W+'px'; cv.style.height=H+'px';
    }
  }
  const view=chartViewFor(f,W,H);
  const ctx=entry.canvas.getContext('2d');
  ctx.setTransform(dpr,0,0,dpr,0,0);
  ctx.fillStyle='#05070a'; ctx.fillRect(0,0,W,H);
  const bx=(0-view.cx)*view.scale+W/2, by=(0-view.cy)*view.scale+H/2;
  ctx.fillStyle='#e9e4d8';
  ctx.fillRect(bx,by,f.w*view.scale,f.h*view.scale);
  ctx.imageSmoothingEnabled=true;
  const redraw=()=>{
    if(pool.get(f.server)===entry &&
       flat[cur] && flat[cur].server===f.server)
      scheduleDraw(entry);
  };
  const drawTile=(t,e)=>{
    const S=TILE_PX*Math.pow(2,t.d);
    const sx=t.x*S, sy=t.y*S;
    const sw=Math.min(S,f.w-sx), sh=Math.min(S,f.h-sy);
    ctx.drawImage(e.img,(sx-view.cx)*view.scale+W/2,
                  (sy-view.cy)*view.scale+H/2,
                  sw*view.scale,sh*view.scale);
  };
  // 1) Coarse underlay, always: whole chart in a few tiles,
  //    scaled up beneath the sharp level.  Movement is
  //    continuous even into never-visited territory; sharp
  //    tiles replace it region by region as they land.
  let anyLoaded=false;
  for(const t of chartUnderlayTiles(f.w,f.h)){
    const e=tileImage(f.server,t.d,t.x,t.y,redraw);
    if(e.loaded){ drawTile(t,e); anyLoaded=true; }
  }
  // 2) Sharp viewport tiles.  While dragging/zooming, draw only
  //    tiles already loaded and defer new requests until settle
  //    (~120ms after release/last wheel tick): generation and
  //    decode never fight the gesture; it sharpens on release.
  const sharp=chartVisibleTiles(view,W,H,f.w,f.h,dpr);
  const underlayLevel=chartMaxLevel(f.w,f.h);
  for(const t of sharp){
    if(t.d>=underlayLevel) continue;  // already drawn above
    let e=tilePeek(f.server,t.d,t.x,t.y);
    if(!e && !entry.interacting)
      e=tileImage(f.server,t.d,t.x,t.y,redraw);
    if(e && e.loaded){ drawTile(t,e); anyLoaded=true; }
  }
  if(!anyLoaded){
    ctx.fillStyle='#3a4a66';
    ctx.font='600 20px system-ui,sans-serif';
    ctx.textAlign='center';
    ctx.fillText('Loading chart\u2026',W/2,H/2);
  }
  if(!entry.interacting) schedulePrefetch(entry);
  // Overlay layer: cleared each draw; bearing/distance lines and
  // labels will draw here in source-pixel coordinates using the
  // same transform (origin at chart 0,0, unit = source px).
  const octx=entry.overlay.getContext('2d');
  octx.setTransform(dpr,0,0,dpr,0,0);
  octx.clearRect(0,0,W,H);
  entry.overlayTransform={view:{...view},W,H};
}
function attachChartGestures(entry){
  const f=entry.f, surf=entry.surf;
  const pointers=new Map();
  let pinch=null, saveTimer=null;
  const persist=()=>{
    clearTimeout(saveTimer);
    saveTimer=setTimeout(saveOrder,250);
  };
  const localPt=e=>{
    const stage=$('stage').getBoundingClientRect();
    return localPointFromScreen(
      e.clientX-(stage.left+stage.width/2),
      e.clientY-(stage.top+stage.height/2),
      stage.width,stage.height,rotations[f.server]||0);
  };
  surf.addEventListener('pointerdown',e=>{
    entry.interacting=true;
    clearTimeout(entry.settleTimer);
    surf.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId,{x:e.clientX,y:e.clientY});
    if(pointers.size===2){
      const [a,b]=[...pointers.values()];
      pinch={dist:Math.hypot(a.x-b.x,a.y-b.y),
             mid:{x:(a.x+b.x)/2,y:(a.y+b.y)/2}};
    }
    e.preventDefault();
  });
  surf.addEventListener('pointermove',e=>{
    if(!pointers.has(e.pointerId)) return;
    const prev=pointers.get(e.pointerId);
    pointers.set(e.pointerId,{x:e.clientX,y:e.clientY});
    const W=surf.clientWidth,H=surf.clientHeight;
    const view=chartViewFor(f,W,H);
    if(pointers.size===2&&pinch){
      const [a,b]=[...pointers.values()];
      const dist=Math.hypot(a.x-b.x,a.y-b.y);
      const mid={x:(a.x+b.x)/2,y:(a.y+b.y)/2};
      const lp=localPt({clientX:mid.x,clientY:mid.y});
      if(pinch.dist>0)
        chartZoomAt(view,lp.x,lp.y,W,H,f.w,f.h,dist/pinch.dist);
      const dm=screenDeltaToLocal(mid.x-pinch.mid.x,
                                  mid.y-pinch.mid.y,
                                  rotations[f.server]||0);
      view.cx-=dm.dx/view.scale; view.cy-=dm.dy/view.scale;
      chartClampView(view,W,H,f.w,f.h);
      pinch={dist,mid};
    }else if(pointers.size===1){
      const d=screenDeltaToLocal(e.clientX-prev.x,e.clientY-prev.y,
                                 rotations[f.server]||0);
      view.cx-=d.dx/view.scale; view.cy-=d.dy/view.scale;
      chartClampView(view,W,H,f.w,f.h);
    }
    scheduleDraw(entry); persist();
  });
  const up=e=>{
    pointers.delete(e.pointerId);
    if(pointers.size<2) pinch=null;
    if(pointers.size===0){
      // Settle: now fetch the sharp tiles for where we landed.
      clearTimeout(entry.settleTimer);
      entry.settleTimer=setTimeout(()=>{
        entry.interacting=false; drawChart(entry);
      },120);
    }
    saveOrder();
  };
  surf.addEventListener('pointerup',up);
  surf.addEventListener('pointercancel',up);
  surf.addEventListener('wheel',e=>{
    e.preventDefault();
    const W=surf.clientWidth,H=surf.clientHeight;
    const view=chartViewFor(f,W,H);
    const lp=localPt(e);
    chartZoomAt(view,lp.x,lp.y,W,H,f.w,f.h,
                Math.exp(-e.deltaY*0.0015));
    entry.interacting=true;
    clearTimeout(entry.settleTimer);
    entry.settleTimer=setTimeout(()=>{
      entry.interacting=false; drawChart(entry);
    },120);
    scheduleDraw(entry); persist();
  },{passive:false});
  surf.addEventListener('dblclick',e=>{
    e.preventDefault();
    const W=surf.clientWidth,H=surf.clientHeight;
    const view=chartViewFor(f,W,H);
    const lp=localPt(e);
    chartZoomAt(view,lp.x,lp.y,W,H,f.w,f.h,e.shiftKey?0.5:2);
    drawChart(entry); saveOrder();
  });
}
function ensurePage(f){
  // One iframe per visited page, kept alive hidden.  Returning to a
  // page never touches its src, so the PDF viewer's zoom and pan
  // are exactly where the pilot left them.
  let entry=pool.get(f.server);
  if(!entry){
    const wrap=document.createElement('div');
    wrap.className='pagewrap';
    const rot=document.createElement('div');
    rot.className='rotwrap';
    let iframe=null, surf=null, canvas=null, overlay=null;
    if(f.tiled){
      // Sectional/enroute: tiled pan/zoom surface, not the PDF
      // iframe (native PDF viewer cannot render a 24000px chart
      // readably — Dec 26, 2026, GmI01-verified).
      surf=document.createElement('div');
      surf.className='chartsurf';
      canvas=document.createElement('canvas');
      overlay=document.createElement('canvas');
      surf.appendChild(canvas); surf.appendChild(overlay);
      rot.appendChild(surf);
    }else{
      iframe=document.createElement('iframe');
      iframe.title=f.label;
      iframe.src=pageSrc(f.server);
      rot.appendChild(iframe);
    }
    wrap.appendChild(rot);
    $('pool').appendChild(wrap);
    entry={wrap, rot, iframe, surf, canvas, overlay, f,
           pinned: f.kind==='sectional' || f.kind==='enroute',
           lastUsed:0};
    if(surf) attachChartGestures(entry);
    pool.set(f.server, entry);
  }
  entry.lastUsed=++poolClock;
  // Bound memory: evict least-recently-used non-pinned pages past
  // the cap (never the page on screen).  An evicted plate reloads
  // on revisit at its remembered zoom; pan is the price, and it is
  // never charged on a sectional/enroute chart.
  const evictable=[...pool.entries()]
    .filter(([srv,e])=>!e.pinned && srv!==f.server)
    .sort((a,b)=>a[1].lastUsed-b[1].lastUsed);
  let nonPinned=[...pool.values()].filter(e=>!e.pinned).length;
  for(const [srv,e] of evictable){
    if(nonPinned<=POOL_CAP) break;
    e.wrap.remove(); pool.delete(srv); nonPinned--;
  }
  return entry;
}
function pageRotation(){
  return flat.length ? (rotations[flat[cur].server]||0) : 0;
}
function applyRotation(){
  // Fit-to-pane: at 90/270 the wrapper takes the pane's dimensions
  // swapped, so its rotated bounding box is exactly the pane — the
  // page fills it, aspect preserved, nothing clipped.  The scale
  // term is computed from the pane so any future wrapper sizing
  // still fits; today it evaluates to 1.  Rotation is a CSS
  // transform on the current page's own wrapper — the iframe and
  // its PDF view state are untouched.
  if(!flat.length) return;
  const entry=pool.get(flat[cur].server);
  const stage=$('stage');
  const W=stage.clientWidth, H=stage.clientHeight;
  const deg=pageRotation();
  if(entry && W && H){
    const odd=(deg%180!==0);
    const w=odd?H:W, h=odd?W:H;
    const bw=odd?h:w, bh=odd?w:h;   // rotated bounding box
    const s=Math.min(W/bw, H/bh);
    entry.rot.style.width=w+'px'; entry.rot.style.height=h+'px';
    entry.rot.style.transform='translate(-50%,-50%) rotate('+deg+
      'deg) scale('+s+')';
  }
  $('rotate').innerHTML='\u27f3 Rotate'+(deg?' '+deg+'\u00b0':'');
  if(entry && entry.surf) drawChart(entry);
}
function rotatePage(reset){
  if(!flat.length) return;
  const server=flat[cur].server;
  const deg=reset?0:((rotations[server]||0)+90)%360;
  if(deg) rotations[server]=deg; else delete rotations[server];
  saveOrder(); applyRotation();
}
function zoomPage(delta){
  if(!flat.length) return;
  const f=flat[cur], server=f.server;
  if(f.tiled){
    const entry=pool.get(server);
    if(entry && entry.surf){
      const W=entry.surf.clientWidth,H=entry.surf.clientHeight;
      const view=chartViewFor(f,W,H);
      chartZoomAt(view,W/2,H/2,W,H,f.w,f.h,delta>0?1.4:1/1.4);
      drawChart(entry); saveOrder(); show(cur,true,true);
    }
    return;
  }
  const z=Math.max(25,Math.min(400,pageZoom(server)+delta));
  if(z===pageZoom(server)) return;
  if(z===100) delete zooms[server]; else zooms[server]=z;
  saveOrder();
  // Changing zoom reloads this page's PDF view at the new zoom
  // (pan resets — that is the +/- bargain).  Merely returning to
  // the page never reloads it; the pool keeps the view as left.
  const entry=pool.get(server);
  if(entry) entry.iframe.src=pageSrc(server);
  show(cur, true, true);
}
window.addEventListener('resize', applyRotation);
function show(i, keepView, noScroll){
  if(!flat.length) return;
  cur=Math.max(0,Math.min(flat.length-1,i));
  document.querySelectorAll('#rail .item').forEach(el=>el.classList.remove('active'));
  const el=$('item-'+cur);
  if(el){ el.classList.add('active');
    if(!noScroll) el.scrollIntoView({block:'nearest'}); }
  const entry=ensurePage(flat[cur]);
  pool.forEach((e,srv)=>e.wrap.classList.toggle(
    'current', srv===flat[cur].server));
  applyRotation();
  const visible=flat.filter(f=>!tucked.has(f.server));
  let zlabel='';
  if(flat[cur].tiled){
    const v=chartViews[flat[cur].server];
    if(v) zlabel=' \u00b7 '+Math.round(v.scale*100)+'%';
  }else{
    const z=pageZoom(flat[cur].server);
    zlabel=z!==100?' \u00b7 '+z+'%':'';
  }
  // Position stays sane even when the current page is tucked and
  // its section has left the rail: name it, don't count it.
  $('pos').textContent = tucked.has(flat[cur].server)
    ? 'tucked — '+flat[cur].label+zlabel
    : (visible.indexOf(flat[cur])+1)+' / '+visible.length+
      ' — '+flat[cur].label+zlabel;
}
document.addEventListener('keydown',e=>{
  if(e.altKey){
    // Alt+J/K moves the item (e.code, so Option-key layouts that
    // remap e.key still work); Alt+0 resets item order only.
    if(e.code==='KeyJ'){ e.preventDefault(); moveItem(1); }
    else if(e.code==='KeyK'){ e.preventDefault(); moveItem(-1); }
    else if(e.code==='Digit0'){ e.preventDefault(); resetItemOrder(); }
    return;
  }
  if(e.ctrlKey||e.metaKey) return;
  if(!flat.length) return;
  if(e.key==='J'||e.key===']') moveSection(flat[cur].sec, 1);
  else if(e.key==='K'||e.key==='[') moveSection(flat[cur].sec, -1);
  else if(e.key==='j'||e.key==='ArrowDown'||e.key==='ArrowRight') step(1);
  else if(e.key==='k'||e.key==='ArrowUp'||e.key==='ArrowLeft') step(-1);
  else if(e.key==='r') rotatePage(false);
  else if(e.key==='R') rotatePage(true);
  else if(e.key==='x') tuckItem(cur);
  else if(e.key==='X') untuckSection(flat[cur].sec);
  else if(e.key==='0') resetOrder();
  else if(e.key>='1'&&e.key<='9'){
    // Jump keys count visible sections only, matching the rail.
    const si=visibleSections()[+e.key-1];
    if(si!==undefined){
      const idx=flat.findIndex(f=>f.sec===si&&!tucked.has(f.server));
      if(idx>=0) show(idx); }
  }
  else if(e.key==='+'||e.key==='=') zoomPage(25);
  else if(e.key==='-') zoomPage(-25);
  else if(e.key==='f'){ document.fullscreenElement?document.exitFullscreen()
                        :document.documentElement.requestFullscreen(); }
  else if(e.key==='?') toggle('help');
  else if(e.key==='Escape'){ $('help').classList.remove('open');
                             $('disc').classList.remove('open'); }
});
$('rotate').onclick=()=>rotatePage(false);
$('next').onclick=()=>step(1);
$('prev').onclick=()=>step(-1);
load();
</script></body></html>
"""


def make_handler(packet, sections, args):
    flat = [item for s in sections for item in s["items"]]
    cache = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):  # keep the terminal quiet
            pass

        def send_bytes(self, body, ctype, status=200,
                       cache="no-store"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self.send_bytes(PAGE.encode(), "text/html; charset=utf-8")
            if self.path == "/api/packet.json":
                return self.send_bytes(json.dumps(packet).encode(),
                                       "application/json")
            if self.path.startswith("/tile/"):
                # /tile/<server>/<level>/<x>/<y>.jpg — pyramid tile
                # from the chart raster the server holds.  Tiles
                # are immutable for a given edition+packet, so let
                # the browser cache them hard.
                try:
                    parts = self.path.split("/")
                    idx = int(parts[2]); level = int(parts[3])
                    tx = int(parts[4])
                    ty = int(parts[5].rsplit(".", 1)[0])
                    item = flat[idx]
                except (ValueError, IndexError):
                    return self.send_error(404)
                src = item.get("source")
                if src is None:
                    return self.send_error(404)
                try:
                    data = src.tile(level, tx, ty)
                except Exception as e:  # never drop the connection
                    return self.send_bytes(
                        ("Tile failed: %s" % e).encode(),
                        "text/plain; charset=utf-8", status=500)
                if data is None:
                    return self.send_error(404)
                return self.send_bytes(
                    data, "image/jpeg",
                    cache="public, max-age=31536000, immutable")
            if self.path.startswith("/page/"):
                try:
                    idx = int(self.path.split("/")[2].split("#")[0])
                    item = flat[idx]
                except (ValueError, IndexError):
                    return self.send_error(404)
                if idx not in cache:
                    try:
                        if item["kind"] == "enroute":
                            buf = kb.find_enroute_pdf(
                                args.target, item["edition"],
                                item["chart"], args.enroute_max_px)
                            cache[idx] = buf.read()
                        else:
                            with open(item["src"], "rb") as f:
                                cache[idx] = f.read()
                    except Exception as e:  # never drop the connection
                        return self.send_bytes(
                            ("Page failed to load: %s" % e).encode(),
                            "text/plain; charset=utf-8", status=500)
                return self.send_bytes(cache[idx], "application/pdf")
            return self.send_error(404)

    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[2])
    ap.add_argument("airports", nargs="*", help="airport IDs, e.g. KVLD KATL")
    ap.add_argument("--target", default="./charts")
    ap.add_argument("--chart", action="append", default=[],
                    help="visual chart name, e.g. Atlanta, Charlotte_TAC")
    ap.add_argument("--enroute", action="append", default=[],
                    help="enroute chart name, e.g. ENR_L19")
    ap.add_argument("--supplement", action="append", default=[],
                    help="Chart Supplement volume prefix, e.g. SE, NE")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default localhost; 0.0.0.0 = LAN, "
                         "no auth — trusted networks only)")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--enroute-max-px", type=int, default=0,
                    help="cap enroute chart long edge in pixels "
                         "(default 0 = native, no cap, FAA ~24000 — "
                         "sharpest small print, heaviest memory; "
                         "pass a cap if RAM complains)")
    ap.add_argument("--tile-cache-dir", default=None,
                    help="disk cache for generated chart tiles "
                         "(default ~/.cache/faa-chart-manager/"
                         "tiles, or $FAA_TILE_CACHE; 'none' = "
                         "memory-only). Never writes to --target.")
    ap.add_argument("--allow-expired", action="store_true",
                    help="serve expired editions watermarked (ground study)")
    ap.add_argument("--today", default=None, help="testing: YYYY-MM-DD")
    args = ap.parse_args(argv)
    if args.enroute_max_px < 0:
        ap.error("--enroute-max-px must be >= 0 (0 = native resolution)")
    if not (args.airports or args.chart or args.enroute or args.supplement):
        ap.error("give at least one airport ID or --chart/--enroute/"
                 "--supplement")

    packet, sections = build_packet(args)

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            # Client navigating away mid-page (broken pipe / reset) is
            # normal browsing, not a server fault: stay quiet.
            import sys
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    server = Server((args.host, args.port),
                    make_handler(packet, sections, args))
    n = sum(len(s["items"]) for s in sections)
    print("Kneeboard viewer: %d page(s), %d section(s)%s"
          % (n, len(sections),
             "  [EXPIRED - watermarked]" if packet["expired"] else ""))
    print("Open http://%s:%d  (Ctrl-C to stop)"
          % ("127.0.0.1" if args.host == "0.0.0.0" else args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
