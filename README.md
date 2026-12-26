# faa-chart-manager

Keeps a complete, current, verifiable copy of the FAA's United States
aeronautical charts on local disk (NAS), and builds print-ready
kneeboard packets from it. Built for actual flight use: provenance and
currency integrity come first, convenience second.

## What it downloads (whole US, from aeronav.faa.gov)

| Product | Contents | Cycle | Size/edition* |
|---|---|---|---|
| `visual` | Sectional, TAC, helicopter, Caribbean, Grand Canyon charts (print PDFs) | 56 days | 95 files, 9.35 GB |
| `enroute` | IFR enroute low/high/area charts (FAA ZIPs containing GeoTIFF charts) | 56 days | 96 files, 2.33 GB |
| `dtpp` | Every approach plate, DP, STAR, airport diagram + metafile XML | 28 days | 16,406 files, 3.84 GB |
| `afd` | Chart Supplements, all volumes (page PDFs + index XML) | 56 days | 3,201 files, 0.49 GB |

\* Measured from FAA directory listings, edition effective 2026-12-24.
Total ≈ **16 GB per edition set**; the library keeps current + next
edition, so budget **≈ 32 GB** (less with `--visual-format geotiff`,
which swaps the 9.35 GB of visual PDFs for ~4.1 GB of GeoTIFF ZIPs —
better for moving-map apps, worse for printing).

URL patterns (verified live 2026-12-24):
`visual/MM-DD-YYYY/PDFs/`, `enroute/MM-DD-YYYY/`,
`d-tpp/YYCC/` (+ `xml_data/d-TPP_Metafile.xml`), `afd/DDMMMYYYY/`.
Editions are computed from the FAA cycle anchor 2026-12-24
(56-day and 28-day steps). The next edition is downloaded as soon as
the FAA posts it, roughly 20 days before it takes effect, so cycle
changeover day needs no download at all.

## Integrity model

- `manifest.json` in the library root records, per file: source URL,
  edition effective/superseded dates, download timestamp, byte size,
  SHA-256.
- Downloads land in `<name>.part`, are size-checked against the FAA
  listing and hashed, then atomically renamed. A crash leaves a
  `.part` (resumed next run), never a truncated chart.
- Re-runs are idempotent: files already present at the listed size
  are skipped.
- `--check` audits offline: current edition present, complete, every
  hash matching. Any problem exits nonzero with a loud warning.
- Kneeboard packets stamp edition dates + generation date + the
  NOTAM/TFR disclaimer on the cover, and **refuse** to build from an
  expired edition (`--allow-expired` builds a watermarked
  ground-study packet instead).

**Known gap:** FAA charting notices / safety alerts that amend charts
between cycles are *not* fetched. Neither are NOTAMs or TFRs. This
library is the chart shelf, not a preflight briefing — brief live,
every flight.

## Usage

```sh
# See the plan (fetches listings, downloads/writes nothing):
python3 chartsync.py --target /volume1/charts --dry-run

# First full download (~16 GB; sequential and polite, let it run):
python3 chartsync.py --target /volume1/charts

# Weekly update (only new editions download; usually a no-op):
python3 chartsync.py --target /volume1/charts --prune

# Audit before trusting it:
python3 chartsync.py --target /volume1/charts --check

# Kneeboard packet: Valdosta plates + Atlanta sectional:
pip install pypdf Pillow  # kneeboard only; chartsync is stdlib-only
python3 kneeboard.py --target /volume1/charts KVLD \
    --chart Atlanta -o kvld-packet.pdf
python3 kneeboard.py --target /volume1/charts KVLD KATL \
    --chart Atlanta --chart Charlotte_TAC --enroute ENR_L19 \
    -o trip-packet.pdf
```

`kneeboard.py` includes the airport diagram and all instrument
procedure plates per airport (takeoff/alternate minima volume books
excluded), plus any `--chart` visual, `--enroute` chart, or
`--supplement SE` Chart Supplement volume you name.

## Kneeboard viewer (laptop / sim, tablet later)

`viewer.py` serves the same packet kneeboard.py prints, as a cockpit
viewer in the browser — dark, glanceable, left-rail index with big
tap targets, persistent currency strip (edition dates always
visible), keyboard-first: `j`/`k` flip, `1..9` jump sections,
`+`/`-` zoom, `f` fullscreen, `?` help. Sections are NOT assumed to
be in flight order just because of argument order (a third airport
might be a fuel stop): drag a section header (☰) to rearrange the
groups manually, or `Shift+J`/`Shift+K` (`[`/`]`) to move the current
section; badges renumber live, `1..9` jumps in the current order,
`0` (or the rail button) resets section order to command order.
Items rearrange too: drag an item's ☰ grip, or `Alt+J`/`Alt+K` for
the current item, to reorder **within its group** (category for
airport plates, section otherwise — items never cross group lines);
`Alt+0` resets item order only. Your orders are remembered in the
browser (localStorage) for the same packet.

Visited pages stay alive in a hidden pool, so flipping away from a
sectional or enroute chart and back restores the exact zoom and pan
you left — set the chart up once, then flip freely. Sectional and
enroute pages are pinned (never evicted); other pages are LRU-capped
to bound memory. `+`/`-` zoom is remembered per page.

All applicable charts load per airport — nothing is pre-filtered —
but any item can be **tucked** out of the flight flow (⤵ button on
the item, or `x` for the current page): tucked items are skipped by
`j`/`k` and Prev/Next, and wait in **one tucked area at the bottom
of the rail** for viewing or untucking (↩ per item or category,
"Untuck all" per section, or `Shift+X` for the current section).
The sidebar is ruthless: any group or section with nothing visible
leaves the main rail entirely, and section numbering / `1..9` count
visible sections only. Section headers show visible/total counts when items are
tucked. Tucks persist in localStorage with the section order, keyed
to the same packet. Airport plates group by category from the FAA
metafile `chart_code` — Airport Diagram (APD), Departures (DP),
Arrivals (STAR), Approaches (IAP), Other — each with a count, a
collapse toggle for the rail list (collapse hides rows only; `j`/`k`
still flows through), and a tuck/untuck-whole-category button, so a
115-plate hub airport is ~5 taps to curate instead of 110. A category
down to one visible document flattens — no header, the document sits
directly in the section — and regroups when another is untucked.
Tucking a whole category hides its header too (no empty group); the
documents wait in the tucked area, and untucking from there — per
item, per category, "Untuck all", or `Shift+X` — brings the
category back. The tucked area recreates the full structure —
section, then category, then items (with the same one-document
flattening) — so finding one file among a hub airport's tucked
plates is sifting by type, not scrolling. Items can be drag-ordered
inside the tucked area too, before untucking them.
Nothing is auto-tucked: everything loads visible, the pilot curates.
Dragging a section taller than the screen auto-scrolls the rail at
its edges and only reorders past the target's midpoint (no jitter);
`Shift+J`/`Shift+K` is the reliable path for tall sections.
Many SID/STAR/diagram plates are landscape: the **⟳ Rotate** button
(or `r`) rotates the current page in 90° steps, fit to the pane with
no clipping, and the orientation is remembered per page in the same
localStorage record — flip away and back and it stays turned.
`Shift+R` resets a page to 0°. Rotation is manual only, never
auto-applied, and composes with `+`/`-` zoom (changing zoom reloads
that page's PDF view; merely returning to a page never does, and
rotation is kept).

```sh
python3 viewer.py --target /volume1/work/aviation/charts KVLD KATL \
    --chart Atlanta --enroute ENR_L19
# open http://127.0.0.1:8766
```

Binds localhost by default. `--host 0.0.0.0` serves your LAN (no
auth — trusted networks only), which is the path to a tablet on
home/airport Wi-Fi. No CDN or external assets: it works offline.
Expired editions refuse to serve, same rule as the printed packet;
`--allow-expired` serves watermarked for ground study.

**Sectional and enroute charts render as tiles, not PDFs.** Dec 26,
2026 field result: even a native-resolution enroute chart
(24000×8000, JPEG q95 4:4:4, 45.9 MB, terminal-verified) was
unreadable zoomed in the browser's native PDF viewer — the PDF
plugin is the bottleneck for huge rasters, not the pixels. So the
viewer holds the chart raster server-side (enroute: the GeoTIFF
inside the ZIP; sectional: the raster embedded in the FAA PDF,
extracted by a stdlib PDF scan — array/indirect colorspaces
(ICCBased, Indexed, CalRGB/Lab, device), soft masks composited
over paper white, FlateDecode PNG-predictor streams decoded
through libpng without copying the ~92 MB compressed stream;
pypdf is the fallback, its documented 75 MB stream limits
raised for the local chart file) and serves 512px JPEG tiles
from a
power-of-two pyramid (`/tile/<page>/<level>/<x>/<y>.jpg`, level 0 =
full resolution). The client is a pan/zoom canvas — drag to pan,
wheel zooms to the cursor, pinch, double-click steps, `+`/`-` zoom
the center, `r` rotates — requesting only viewport tiles at the
level matching screen density. Center+scale persist per chart in
the same localStorage record as order/tucks/rotation: flip to a
plate and back, or reload, and the chart is exactly where you left
it. Zoom runs from fit-whole-chart to 2× native. If a sectional's
raster cannot be extracted, that page falls back to the PDF iframe
and the terminal says why. Airport plates and supplements remain
documents in the keep-alive PDF pool.

Performance (Dec 26, 2026 pass, after Julian reported huge RAM,
long load, drag jumpiness): charts open **lazily** — startup reads
headers only (TIFF header / PDF image dicts) for dimensions, and
the raster decodes on the first tile that misses cache, with the
decode time and resident size logged then. Generated tiles persist
in a **disk cache** at `~/.cache/faa-chart-manager/tiles/`
(`--tile-cache-dir` to move it, `none` for memory-only; never
written into `--target`, which may be a read-only NAS mount),
keyed by kind+edition+source fingerprint, newest 12 chart
directories kept — a second run serves known territory from disk
without decoding the chart at all. Dragging draws a coarse
whole-chart **underlay** beneath the sharp tiles, defers new tile
requests until the gesture settles (~120 ms), prefetches a
one-tile ring at idle, and coalesces redraws to animation frames,
so movement stays continuous and sharpens on release.

Memory, honestly: once decoded, the source stays resident
server-side — ~576 MB for a native RGB enroute chart (~192 MB if
the GeoTIFF is palette mode, kept as-is), ~666 MB for the Atlanta
sectional. That is the max-res-first ruling; lazy open means you
only pay it for charts you actually view, and only on first
uncached tile. The canvas carries
an overlay layer in source-pixel coordinates — that is where
bearing/distance measurement will hook in, once georeferencing
(GeoTIFF tags / world file, logged at startup when present) is
wired to it.

For `kneeboard.py` packets, enroute GeoTIFFs still convert to a
one-page PDF, defaulting to **native resolution, no cap**
(`--enroute-max-px 0`); pass a cap (e.g. 6000) for a print-sized
packet. The PDF page keeps the chart's true physical size at every
cap, encoded JPEG quality 95 with no chroma subsampling.

## Scheduling on a NAS

**Synology:** Control Panel → Task Scheduler → Create → Scheduled
Task → User-defined script. User: an account that can write the chart
share. Schedule: weekly, e.g. Thursday 03:00 (FAA editions take
effect Thursdays 0901 UTC; the next edition is normally already
downloaded by then, so this mostly fetches the *following* edition
when posted). Script:

```sh
python3 /volume1/scripts/chart-library/chartsync.py \
  --target /volume1/charts --prune >> /volume1/charts/chartsync.log 2>&1
python3 /volume1/scripts/chart-library/chartsync.py \
  --target /volume1/charts --check >> /volume1/charts/chartsync.log 2>&1
```

Enable "Send run details by email" / notification on abnormal
termination so a failed `--check` reaches a human.

**Plain cron** (Linux box / Raspberry Pi / the NAS over SSH):

```cron
0 3 * * 4  python3 /path/chart-library/chartsync.py --target /path/charts --prune && python3 /path/chart-library/chartsync.py --target /path/charts --check
```

Weekly is enough; daily is harmless (idempotent, listings only).
Run `--check` on its own schedule too if you want the staleness alarm
independent of the updater.

## Airport deployment notes

If this graduates to serving pilots at the airport:

- **Read-only for consumers.** Pilots/kiosk get a read-only share or
  HTTP view of the library; only the scheduled job's account writes.
  A chart library anyone can edit is a chart library no one can trust.
- **Name an owner.** One person owns the update cadence and receives
  the failure notifications. "The NAS does it" is not an owner.
- **Offline at cycle change:** because the next edition downloads
  ~20 days early, a NAS outage spanning the effective date is
  survivable — the new edition is already on disk. The danger window
  is an outage longer than that, or a first-ever install mid-cycle.
  `--check` (and the kneeboard refusal) exist to make that state
  impossible to miss: expired editions announce themselves.
- **Display the manifest dates** wherever charts are served (edition
  effective → superseded, last successful sync). If a pilot can't see
  currency at a glance, the system is not finished.
- **Charting notices remain a human step** (see Known gap) until
  someone builds that fetch; post the FAA safety-alerts page next to
  the kiosk in the meantime.

## Files

- `chartsync.py` — updater/auditor. Python 3.9+, stdlib only.
- `kneeboard.py` — packet builder. Needs `pypdf` + `Pillow` (enroute GeoTIFF conversion).
- `viewer.py` — local kneeboard viewer (stdlib server; reuses kneeboard.py).
- Library layout: `<target>/<product>/<effective-date>/<files>` plus
  `<target>/manifest.json`. Chart data is never committed to git.

## Roadmap

- Tablet kneeboard: viewer.py is rung 2 (laptop/sim); PWA/offline
  caching for the airport is rung 3.
- Route-based kneeboard packets: sectional/enroute crops along a route,
  not just plates by airport.
- FAA charting notices / safety alerts fetch (currently a documented
  human step — see Known gap).
- Longer horizon: this is built to become a module of **AeroCore**, a
  more capable open flight system. The library/manifest layer is the
  foundation; packet generation is the first consumer.
