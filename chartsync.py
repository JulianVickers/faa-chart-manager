#!/usr/bin/env python3
"""
chartsync.py — keep a local library of FAA aeronautical charts current.

Downloads, from the FAA's own server (aeronav.faa.gov), the complete
United States sets of:

  visual    VFR sectional / TAC / helicopter / Caribbean / Grand Canyon
            charts as print-ready PDFs          (56-day cycle)
  enroute   IFR enroute low / high / area charts, as the FAA's ZIPs
            (each ZIP holds the chart PDF)       (56-day cycle)
  dtpp      Digital Terminal Procedures: every approach plate, DP,
            STAR, airport diagram, minima page, plus the metafile XML
            that maps airports to plates         (28-day cycle)
  afd       Chart Supplements (all volumes, page PDFs + index XML)
                                                 (56-day cycle)

Design rules, because these charts may be flown with:

  * Provenance: manifest.json records, for every file, its source URL,
    edition effective/superseded dates, download timestamp, byte size
    and SHA-256.  --check re-verifies hashes against disk.
  * Currency honesty: editions are computed from the FAA cycle anchor
    (2026-12-24).  The script keeps the current edition and, once the
    FAA posts it (~20 days before it takes effect), the next edition.
    It never relabels an old edition as current; --check fails loudly
    if the current edition is missing, incomplete, or expired.
  * Atomicity: downloads land in "<name>.part", are size-checked and
    hashed, then renamed into place.  A crash or power loss can leave
    a .part file, never a truncated chart masquerading as good.
  * Idempotence / resume: files already on disk at the listed size are
    skipped; a leftover .part is resumed with an HTTP Range request
    when the server allows it, otherwise restarted.
  * Politeness: sequential downloads with a small delay; identifying
    User-Agent.  This is a weekly cron job, not a race.

Known gap (deliberate, documented): FAA charting notices / safety
alerts that amend a chart between cycles are NOT fetched.  See README.

Stdlib only.  Python 3.9+.

Examples:
  python3 chartsync.py --target /volume1/charts --dry-run
  python3 chartsync.py --target /volume1/charts
  python3 chartsync.py --target /volume1/charts --check
  python3 chartsync.py --target /volume1/charts --prune
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request

BASE = "https://aeronav.faa.gov"
USER_AGENT = "chartsync/1.0 (personal FAA chart library updater; stdlib urllib)"

# FAA cycle anchor: an edition effective date shared by all four
# products, verified against live directory listings on 2026-12-24
# (/visual/12-24-2026/, /enroute/12-24-2026/, /afd/24DEC2026/,
#  /d-tpp/2613/).  Visual/enroute/supplement editions step 56 days
# from here; d-TPP steps 28 days.  If the FAA ever re-anchors its
# cycle, this date and DTPP_ANCHOR_CODE are the two things to change,
# and --dry-run will show the mismatch (listings will 404).
ANCHOR = dt.date(2026, 12, 24)
DTPP_ANCHOR_CODE = 2613          # d-TPP cycle code effective on ANCHOR
DTPP_CYCLES_PER_YEAR = 13        # 13 x 28 days = 364-day charting year


# ---------------------------------------------------------------- cycles

def edition_dates(today, cycle_days):
    """(current_effective, next_effective) for a cycle anchored at ANCHOR."""
    steps = (today - ANCHOR).days // cycle_days
    current = ANCHOR + dt.timedelta(days=steps * cycle_days)
    return current, current + dt.timedelta(days=cycle_days)


def dtpp_code(effective):
    """d-TPP directory code (e.g. 2613) for an edition effective date.

    Codes are YYCC: two-digit year + cycle number 01..13.  Derived by
    counting 28-day steps from the anchor edition 2613 (2026-12-24);
    the following edition, 2027-01-21, is therefore 2701.
    """
    steps = (effective - ANCHOR).days // 28
    total = (DTPP_ANCHOR_CODE % 100 - 1) + steps
    year = DTPP_ANCHOR_CODE // 100 + total // DTPP_CYCLES_PER_YEAR
    cycle = total % DTPP_CYCLES_PER_YEAR + 1
    return "%02d%02d" % (year % 100, cycle)


# ---------------------------------------------------------------- products
# Each product: cycle length, how to build its listing URL(s) for an
# edition date, and which listed files to take.

def _visual_listings(eff, fmt):
    d = eff.strftime("%m-%d-%Y")
    if fmt == "pdf":
        return ["%s/visual/%s/PDFs/" % (BASE, d)]
    return ["%s/visual/%s/sectional-files/" % (BASE, d),
            "%s/visual/%s/tac-files/" % (BASE, d),
            "%s/visual/%s/Heli_files/" % (BASE, d),
            "%s/visual/%s/Caribbean/" % (BASE, d),
            "%s/visual/%s/Grand_Canyon_files/" % (BASE, d)]


PRODUCTS = {
    "visual": {
        "cycle": 56,
        "listings": _visual_listings,
        "take": lambda name: name.lower().endswith((".pdf", ".zip")),
    },
    "enroute": {
        "cycle": 56,
        # *_tif.zip duplicates the same charts as GeoTIFF; the plain
        # ZIPs already contain the print PDF.  Skip the duplicates.
        "listings": lambda eff, fmt: [
            "%s/enroute/%s/" % (BASE, eff.strftime("%m-%d-%Y"))],
        "take": lambda name: name.lower().endswith(".zip")
                             and "_tif" not in name.lower(),
    },
    "dtpp": {
        "cycle": 28,
        "listings": lambda eff, fmt: [
            "%s/d-tpp/%s/" % (BASE, dtpp_code(eff)),
            "%s/d-tpp/%s/xml_data/" % (BASE, dtpp_code(eff))],
        "take": lambda name: name.lower().endswith((".pdf", ".xml")),
    },
    "afd": {
        "cycle": 56,
        "listings": lambda eff, fmt: [
            "%s/afd/%s/" % (BASE, eff.strftime("%d%b%Y").upper())],
        "take": lambda name: name.lower().endswith((".pdf", ".xml")),
    },
}


# ---------------------------------------------------------------- http

def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# IIS directory-listing rows look like:
#   12/3/2026  2:13 PM    88595793 <A HREF="/visual/.../Atlanta.zip">Atlanta.zip</A>
_LISTING_ROW = re.compile(
    r'(\d[\d,]*)\s*<A HREF="([^"]+)">', re.IGNORECASE)


def list_remote(url):
    """Return [(filename, size_bytes, absolute_url)] or None on 404."""
    try:
        html = fetch(url).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    out = []
    for size, href in _LISTING_ROW.findall(html):
        name = href.rstrip("/").rsplit("/", 1)[-1]
        if not name or name.lower() == "web.config":
            continue
        absolute = href if href.startswith("http") else BASE + href
        out.append((name, int(size.replace(",", "")), absolute))
    return out


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, expected_size, delay):
    """Download url to dest atomically; resume a leftover .part.

    Returns (size, sha256).  Raises on size mismatch — the .part file
    is left in place for the next run to resume, and dest is never
    created from unverified bytes.
    """
    part = dest + ".part"
    have = os.path.getsize(part) if os.path.exists(part) else 0
    if have > expected_size:
        os.remove(part)
        have = 0
    headers = {"User-Agent": USER_AGENT}
    if have:
        headers["Range"] = "bytes=%d-" % have
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        resumed = have and resp.status == 206
        mode = "ab" if resumed else "wb"
        with open(part, mode) as f:
            shutil.copyfileobj(resp, f, 1 << 20)
    size = os.path.getsize(part)
    if size != expected_size:
        raise IOError("size mismatch for %s: got %d, listing said %d "
                      "(kept .part for resume)" % (url, size, expected_size))
    digest = sha256_of(part)
    os.replace(part, dest)          # atomic on the same filesystem
    if delay:
        time.sleep(delay)
    return size, digest


# ---------------------------------------------------------------- manifest

def manifest_path(target):
    return os.path.join(target, "manifest.json")


def load_manifest(target):
    path = manifest_path(target)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {"generated_by": "chartsync.py", "products": {}}


def save_manifest(target, manifest):
    manifest["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    tmp = manifest_path(target) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(manifest, f, indent=1, sort_keys=True)
    os.replace(tmp, manifest_path(target))


# ---------------------------------------------------------------- sync

def sync(target, products, fmt, dry_run, prune, delay, limit, today):
    manifest = load_manifest(target)
    failures = 0
    for product in products:
        spec = PRODUCTS[product]
        current, nxt = edition_dates(today, spec["cycle"])
        for eff, label in ((current, "current"), (nxt, "next")):
            superseded = eff + dt.timedelta(days=spec["cycle"])
            files = []
            for listing_url in spec["listings"](eff, fmt):
                listed = list_remote(listing_url)
                if listed is None:
                    print("%s %s edition %s: not posted yet (%s)"
                          % (product, label, eff, listing_url))
                    files = None
                    break
                files.extend(f for f in listed if spec["take"](f[0]))
            if files is None:
                continue
            if limit:
                files = files[:limit]
            total = sum(s for _, s, _ in files)
            edition_dir = os.path.join(target, product, eff.isoformat())
            todo = [(n, s, u) for n, s, u in files
                    if not (os.path.exists(os.path.join(edition_dir, n))
                            and os.path.getsize(os.path.join(edition_dir, n)) == s)]
            print("%s %s edition %s (superseded %s): %d files, %.2f GB; "
                  "%d to download (%.2f GB)"
                  % (product, label, eff, superseded, len(files),
                     total / 1e9, len(todo),
                     sum(s for _, s, _ in todo) / 1e9))
            if dry_run:
                continue
            os.makedirs(edition_dir, exist_ok=True)
            entry = manifest["products"].setdefault(product, {}) \
                        .setdefault(eff.isoformat(), {})
            entry.update({
                "effective": eff.isoformat(),
                "superseded": superseded.isoformat(),
                "cycle_days": spec["cycle"],
            })
            recorded = entry.setdefault("files", {})
            for i, (name, size, url) in enumerate(files, 1):
                dest = os.path.join(edition_dir, name)
                if os.path.exists(dest) and os.path.getsize(dest) == size:
                    if name not in recorded:   # adopt pre-existing file
                        recorded[name] = {
                            "url": url, "size": size,
                            "sha256": sha256_of(dest),
                            "downloaded_at": None,
                            "note": "adopted: already on disk at listed size",
                        }
                    continue
                try:
                    got_size, digest = download(url, dest, size, delay)
                except Exception as e:         # keep going; report at end
                    failures += 1
                    print("  FAILED %s: %s" % (name, e), file=sys.stderr)
                    continue
                recorded[name] = {
                    "url": url, "size": got_size, "sha256": digest,
                    "downloaded_at":
                        dt.datetime.now(dt.timezone.utc).isoformat(),
                }
                if i % 200 == 0 or len(files) < 200:
                    print("  %d/%d %s" % (i, len(files), name))
                if i % 100 == 0:
                    save_manifest(target, manifest)   # crash-safe progress
            entry["complete"] = all(
                os.path.exists(os.path.join(edition_dir, n))
                and os.path.getsize(os.path.join(edition_dir, n)) == s
                for n, s, _ in files) and not limit
            entry["file_count"] = len(files)
            entry["total_bytes"] = total
            save_manifest(target, manifest)
        if prune and not dry_run:
            keep = {current.isoformat(), nxt.isoformat()}
            product_dir = os.path.join(target, product)
            if os.path.isdir(product_dir):
                for name in sorted(os.listdir(product_dir)):
                    if name not in keep:
                        print("pruning %s/%s" % (product, name))
                        shutil.rmtree(os.path.join(product_dir, name))
                        manifest["products"].get(product, {}).pop(name, None)
            save_manifest(target, manifest)
    if failures:
        print("WARNING: %d download(s) failed; re-run to resume."
              % failures, file=sys.stderr)
    return 1 if failures else 0


# ---------------------------------------------------------------- check

def check(target, products, today, verify_hashes):
    """Offline currency/integrity audit.  Exit nonzero on any problem."""
    manifest = load_manifest(target)
    problems = []
    for product in products:
        spec = PRODUCTS[product]
        current, nxt = edition_dates(today, spec["cycle"])
        editions = manifest["products"].get(product, {})
        entry = editions.get(current.isoformat())
        if entry is None:
            problems.append(
                "%s: CURRENT edition %s is NOT in the library "
                "(expired or never downloaded)" % (product, current))
            continue
        if not entry.get("complete"):
            problems.append("%s: current edition %s is marked INCOMPLETE"
                            % (product, current))
        edition_dir = os.path.join(target, product, current.isoformat())
        missing = corrupt = 0
        for name, rec in entry.get("files", {}).items():
            path = os.path.join(edition_dir, name)
            if not os.path.exists(path) or \
                    os.path.getsize(path) != rec["size"]:
                missing += 1
            elif verify_hashes and sha256_of(path) != rec["sha256"]:
                corrupt += 1
        if missing:
            problems.append("%s: %d file(s) missing/wrong size in %s"
                            % (product, missing, current))
        if corrupt:
            problems.append("%s: %d file(s) FAIL SHA-256 in %s"
                            % (product, corrupt, current))
        have_next = nxt.isoformat() in editions and \
            editions[nxt.isoformat()].get("complete")
        print("%s: current %s..%s %s; next edition %s %s"
              % (product, current,
                 current + dt.timedelta(days=spec["cycle"]),
                 "OK" if not (missing or corrupt) and entry.get("complete")
                 else "PROBLEM",
                 nxt, "on disk" if have_next else "not yet (FAA posts "
                 "~20 days before effective)"))
    if problems:
        print("\n" + "!" * 70, file=sys.stderr)
        print("CHART LIBRARY STALENESS / INTEGRITY WARNING", file=sys.stderr)
        for p in problems:
            print("  * " + p, file=sys.stderr)
        print("Do not fly on this library until chartsync.py completes "
              "a clean run.", file=sys.stderr)
        print("!" * 70, file=sys.stderr)
        return 2
    print("All current editions present and verified.")
    return 0


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[2])
    ap.add_argument("--target", default="./charts",
                    help="library directory (point at the NAS share)")
    ap.add_argument("--only", default=",".join(PRODUCTS),
                    help="comma list: visual,enroute,dtpp,afd")
    ap.add_argument("--visual-format", choices=("pdf", "geotiff"),
                    default="pdf",
                    help="visual charts as print PDFs (default, ~9.4 GB) "
                         "or GeoTIFF ZIPs (~4.1 GB, for moving-map apps)")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch listings and print the plan; download "
                         "nothing, write nothing")
    ap.add_argument("--check", action="store_true",
                    help="offline audit: current editions present, "
                         "complete, hashes match; nonzero exit if not")
    ap.add_argument("--no-hash", action="store_true",
                    help="with --check, skip SHA-256 verification")
    ap.add_argument("--prune", action="store_true",
                    help="delete editions older than current "
                         "(current + next are always kept)")
    ap.add_argument("--delay", type=float, default=0.2,
                    help="seconds between downloads (politeness)")
    ap.add_argument("--limit", type=int, default=0,
                    help="download at most N files per edition "
                         "(testing only; edition marked incomplete)")
    ap.add_argument("--today", default=None,
                    help="pretend today is YYYY-MM-DD (testing cycles)")
    args = ap.parse_args(argv)

    products = [p.strip() for p in args.only.split(",") if p.strip()]
    unknown = set(products) - set(PRODUCTS)
    if unknown:
        ap.error("unknown product(s): %s" % ", ".join(sorted(unknown)))
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()

    if args.check:
        return check(args.target, products, today,
                     verify_hashes=not args.no_hash)
    if not args.dry_run:
        os.makedirs(args.target, exist_ok=True)
    return sync(args.target, products, args.visual_format, args.dry_run,
                args.prune, args.delay, args.limit, today)


if __name__ == "__main__":
    sys.exit(main())
