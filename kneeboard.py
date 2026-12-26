#!/usr/bin/env python3
"""
kneeboard.py — assemble a print-ready kneeboard packet from the local
FAA chart library maintained by chartsync.py.

Give it airport identifiers and/or chart names; it produces one PDF:

  python3 kneeboard.py --target /volume1/charts KVLD KATL \
      --chart Atlanta --chart Charlotte_TAC -o packet.pdf

For each airport it includes, from the CURRENT d-TPP edition, the
airport diagram and every instrument procedure plate (IAP/DP/STAR),
found via the FAA's own d-TPP metafile XML.  --chart adds a visual
(sectional/TAC) PDF by name; --enroute adds an enroute chart (FAA GeoTIFF ZIP,
converted to a PDF page) by name (e.g. ENR_L19); --supplement adds Chart Supplement pages
by volume prefix (e.g. SE).

Currency integrity (these packets may be flown with):
  * The cover page stamps every included product's edition effective
    and superseded dates, the packet generation date, and the
    NOTAM/TFR preflight disclaimer.
  * If any included edition is past its superseded date, the tool
    REFUSES to build the packet.  --allow-expired overrides for
    ground study only and watermarks every page EXPIRED.
  * It reads edition dates from the library manifest, never from
    file timestamps.

Dependencies: pypdf (merge PDFs, stamp cover) and Pillow (convert
enroute GeoTIFF to PDF) — kneeboard only; chartsync.py is stdlib-only.
Without it the tool says so and exits; it never fakes a packet.
"""

import argparse
import datetime as dt
import io
import json
import os
import sys
import zipfile
import xml.etree.ElementTree as ET

DISCLAIMER = [
    "PREFLIGHT DISCLAIMER",
    "Charts do not replace a live preflight briefing.",
    "Check NOTAMs, TFRs, weather, and FAA charting notices /",
    "safety alerts before flight.  Verify edition dates above",
    "against the current FAA cycle before use.",
]


def load_manifest(target):
    path = os.path.join(target, "manifest.json")
    if not os.path.exists(path):
        sys.exit("No manifest.json in %s — run chartsync.py first." % target)
    with open(path) as f:
        return json.load(f)


def current_edition(manifest, product, today):
    """(edition_iso, entry) for the edition effective today, or exit."""
    editions = manifest["products"].get(product, {})
    for iso in sorted(editions):
        entry = editions[iso]
        eff = dt.date.fromisoformat(entry["effective"])
        sup = dt.date.fromisoformat(entry["superseded"])
        if eff <= today < sup:
            return iso, entry
    # Nothing current: return the newest so the caller can refuse
    # with the actual dates rather than a bare error.
    if editions:
        iso = max(editions)
        return iso, editions[iso]
    sys.exit("Library has no %s edition at all — run chartsync.py." % product)


def plates_for_airport(target, edition_iso, ident):
    """[(pdf_filename, chart_name, chart_code)] for an airport.

    chart_code is the FAA metafile type: APD (airport diagram),
    DP (departure/SID), STR (STAR), IAP (approach), MIN (minimums,
    skipped here), plus occasional others (LAH, HOT, ...).
    """
    edition_dir = os.path.join(target, "dtpp", edition_iso)
    metafile = os.path.join(edition_dir, "d-TPP_Metafile.xml")
    if not os.path.exists(metafile):
        sys.exit("d-TPP metafile missing: %s" % metafile)
    ident = ident.upper().lstrip("K") if len(ident) == 4 else ident.upper()
    found = []
    # Metafile shape (verified against cycle 2613):
    #   <airport_name apt_ident="VLD" icao_ident="KVLD">...<record>
    #     <chart_name>...</chart_name><pdf_name>....PDF</pdf_name>
    # Parsed generically so minor FAA schema drift doesn't break it.
    # (16 MB file; a plain parse is fine and avoids iterparse
    # clear()-ing child text before the airport element closes.)
    root = ET.parse(metafile).getroot()
    for elem in root.iter():
        if elem.get("apt_ident", "").upper() == ident or \
                elem.get("icao_ident", "").upper() == "K" + ident:
            for rec in elem.iter("record"):
                # Skip MIN records: takeoff/alternate minima are
                # whole-volume books (100+ pages), not airport plates.
                code = (rec.findtext("chart_code") or "").strip().upper()
                if code == "MIN":
                    continue
                pdf = rec.findtext("pdf_name")
                if pdf:
                    found.append((pdf.strip(),
                                  (rec.findtext("chart_name") or "").strip(),
                                  code))
            break
    # Airport diagram first, then the rest alphabetically.
    found.sort(key=lambda t: (0 if t[0].endswith("AD.PDF") else 1, t[1]))
    return edition_dir, found


def find_visual(target, edition_iso, chart):
    edition_dir = os.path.join(target, "visual", edition_iso)
    wanted = chart.lower().replace(" ", "_")
    for name in sorted(os.listdir(edition_dir)):
        if name.lower().rsplit(".", 1)[0] == wanted:
            return os.path.join(edition_dir, name)
    sys.exit("Visual chart %r not in edition %s (names look like "
             "Atlanta, Charlotte_TAC, Miami_TAC)." % (chart, edition_iso))


def find_enroute_pdf(target, edition_iso, chart, max_px=0):
    """Enroute chart as a PDF buffer.

    The FAA ships digital enroute charts as ZIPs containing a
    GeoTIFF (.tif) — there is no official PDF edition.  Convert the
    TIF to a one-page PDF with Pillow, capping the long edge at
    max_px pixels (0 = native resolution, no cap).  FAA enroute
    GeoTIFFs are ~24000x8000 at 400 dpi.  Default is native
    resolution (max_px=0) everywhere — Julian's Dec 26, 2026
    ruling while developing: max res first, tackle RAM after we
    have a viewable set of charts.  Pass a cap (e.g. 6000) for a
    print-sized packet.  A PDF member, if the FAA ever adds one, is
    used as-is.
    """
    if max_px < 0:
        raise ValueError("max_px must be >= 0 (0 = native resolution)")
    edition_dir = os.path.join(target, "enroute", edition_iso)
    wanted = chart.lower()
    for name in sorted(os.listdir(edition_dir)):
        if name.lower().rsplit(".", 1)[0] == wanted and \
                name.lower().endswith(".zip"):
            with zipfile.ZipFile(os.path.join(edition_dir, name)) as z:
                pdfs = [n for n in z.namelist()
                        if n.lower().endswith(".pdf")]
                if pdfs:
                    return io.BytesIO(z.read(pdfs[0]))
                tifs = [n for n in z.namelist()
                        if n.lower().endswith((".tif", ".tiff"))]
                if not tifs:
                    sys.exit("%s contains no PDF or TIF (contents: %s)"
                             % (name, z.namelist()))
                raw = z.read(tifs[0])
            try:
                from PIL import Image
            except ImportError:
                raise RuntimeError(
                    "Enroute charts are GeoTIFF; converting them needs "
                    "Pillow:  pip install Pillow  "
                    "(chartsync.py itself is stdlib-only.)")
            Image.MAX_IMAGE_PIXELS = None  # charts are legitimately huge
            img = Image.open(io.BytesIO(raw))
            img.load()
            src_size, src_mode = img.size, img.mode
            # Source dpi from the TIFF tags (FAA enroute: 400) so the
            # PDF page keeps the chart's true physical size whatever
            # cap is chosen — see resolution= below.
            dpi = img.info.get("dpi") or (400, 400)
            src_dpi = float(dpi[0]) if dpi[0] else 400.0
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            if max_px and max(img.size) > max_px:
                img.thumbnail((max_px, max_px), Image.LANCZOS)
            buf = io.BytesIO()
            # quality/subsampling: Pillow's PDF driver embeds JPEG
            # (DCTDecode) and honors both.  The defaults (quality 75,
            # 4:2:0 chroma subsampling) smear exactly what a chart is
            # made of — thin colored linework and small text — so
            # encode at quality 95 with 4:4:4 (subsampling=0).
            # resolution: scale dpi with the cap so the page's
            # physical size (and therefore what a given zoom % means
            # on screen) is identical at every cap.  At a fixed dpi,
            # doubling max_px doubles the page size, so the same
            # zoom % shows the same pixelation, just bigger — the
            # cap looks like it did nothing.
            img.save(buf, "PDF", quality=95, subsampling=0,
                     resolution=src_dpi * img.size[0] / src_size[0])
            print("Enroute %s: GeoTIFF %dx%d (mode %s, %.0f dpi) -> "
                  "PDF image %dx%d (max_px=%s, JPEG q95 4:4:4, "
                  "%.1f MB)"
                  % (chart, src_size[0], src_size[1], src_mode, src_dpi,
                     img.size[0], img.size[1],
                     max_px if max_px else "native",
                     buf.tell() / 1e6),
                  file=sys.stderr, flush=True)
            buf.seek(0)
            return buf
    sys.exit("Enroute chart %r not in edition %s (names look like "
             "ENR_L19, ENR_H05, ENR_A01)." % (chart, edition_iso))


def text_page_pdf(lines, size=13):
    """A minimal one-page PDF with the given text lines (stdlib only)."""
    def esc(s):
        return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    stream = ["BT /F1 %d Tf 56 720 Td 18 TL" % size]
    for line in lines:
        stream.append("(%s) Tj T*" % esc(line))
    stream.append("ET")
    content = "\n".join(stream).encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n%s\nendobj\n" % (i, body))
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF"
              % (len(objs) + 1, xref))
    out.seek(0)
    return out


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
    ap.add_argument("-o", "--output", default="kneeboard-packet.pdf")
    ap.add_argument("--allow-expired", action="store_true",
                    help="build anyway from expired editions, watermarked "
                         "EXPIRED on every page (ground study only)")
    ap.add_argument("--enroute-max-px", type=int, default=0,
                    help="cap enroute chart long edge in pixels "
                         "(default 0 = native, no cap, FAA ~24000; "
                         "pass e.g. 6000 for a print-sized packet)")
    ap.add_argument("--today", default=None, help="testing: YYYY-MM-DD")
    args = ap.parse_args(argv)
    if args.enroute_max_px < 0:
        ap.error("--enroute-max-px must be >= 0 (0 = native resolution)")
    if not (args.airports or args.chart or args.enroute or args.supplement):
        ap.error("give at least one airport ID or --chart/--enroute/"
                 "--supplement")

    try:
        from pypdf import PdfReader, PdfWriter
    except ImportError:
        sys.exit("kneeboard.py needs pypdf to merge PDFs:\n"
                 "  pip install pypdf\n"
                 "(chartsync.py itself is stdlib-only.)")

    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    manifest = load_manifest(args.target)

    # Resolve editions first; currency gate before any assembly.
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
        iso, entry = current_edition(manifest, product, today)
        editions[product] = (iso, entry)
        if today >= dt.date.fromisoformat(entry["superseded"]):
            expired.append("%s edition %s superseded %s"
                           % (product, entry["effective"],
                              entry["superseded"]))
    if expired and not args.allow_expired:
        print("REFUSING to build packet — expired chart edition(s):",
              file=sys.stderr)
        for e in expired:
            print("  * " + e, file=sys.stderr)
        print("Run chartsync.py to update the library, or pass "
              "--allow-expired for a watermarked ground-study packet.",
              file=sys.stderr)
        return 2

    sources = []      # (label, fileobj_or_path)
    contents = []
    if args.airports:
        iso, _ = editions["dtpp"]
        for ident in args.airports:
            edition_dir, plates = plates_for_airport(args.target, iso, ident)
            if not plates:
                sys.exit("No plates found for %r in d-TPP edition %s "
                         "(check the identifier)." % (ident, iso))
            contents.append("%s: %d plate(s)" % (ident.upper(), len(plates)))
            for pdf, chart_name, _code in plates:
                sources.append(("%s %s" % (ident.upper(), chart_name),
                                os.path.join(edition_dir, pdf)))
    if args.chart:
        iso, _ = editions["visual"]
        for chart in args.chart:
            contents.append("Sectional/TAC: %s" % chart)
            sources.append((chart, find_visual(args.target, iso, chart)))
    if args.enroute:
        iso, _ = editions["enroute"]
        for chart in args.enroute:
            contents.append("Enroute: %s" % chart)
            sources.append((chart, find_enroute_pdf(args.target, iso, chart, args.enroute_max_px)))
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
            contents.append("Chart Supplement %s: %d page(s)"
                            % (prefix.upper(), len(pages)))
            for page in pages:
                sources.append((page, os.path.join(edition_dir, page)))

    cover = ["KNEEBOARD PACKET", ""]
    if expired:
        cover += ["*** EXPIRED CHARTS - GROUND STUDY ONLY ***", ""]
    cover.append("Generated: %s" % today.isoformat())
    cover.append("")
    cover.append("Edition dates (effective -> superseded):")
    for product in wanted:
        _iso, entry = editions[product]
        cover.append("  %-8s %s -> %s" % (product, entry["effective"],
                                          entry["superseded"]))
    cover += ["", "Contents:"] + ["  " + c for c in contents]
    cover += ["", ""] + DISCLAIMER

    writer = PdfWriter()
    for page in PdfReader(text_page_pdf(cover)).pages:
        writer.add_page(page)
    for label, src in sources:
        reader = PdfReader(src)
        for page in reader.pages:
            writer.add_page(page)
    if expired:
        stamp = PdfReader(text_page_pdf(
            ["", "", "", "        E X P I R E D"], size=42)).pages[0]
        for page in writer.pages:
            page.merge_page(stamp)
    with open(args.output, "wb") as f:
        writer.write(f)
    print("Wrote %s: %d pages (%s)%s"
          % (args.output, len(writer.pages), "; ".join(contents),
             "  [EXPIRED - watermarked]" if expired else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
