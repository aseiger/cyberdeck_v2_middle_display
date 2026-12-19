# Map screen (view 4)

A heading-up moving map: two lines of GPS status across the top, then the map
filling the panel, rotated so the direction of travel always points up and
scrolling underneath a marker that never moves.

```
┌──────────────────────────┐
│ 3D   63mph  337°         │  fix · ground speed (mph) · heading (H = held)
│ 8/20 sat +/-39ft z15 OK  │  sats · accuracy (feet) · zoom · tile source
├──────────────────────────┤
│         N                │
│      .--|--.             │   compass rose swings as the map rotates,
│    W-( ▲ )-E             │   north in red; a translucent blue disc of
│      `--|--'             │   the fix uncertainty sits under the marker
│         S                │
│                          │
│ ▇▇▇▇▇▇ 200 ft            │   scale bar
└──────────────────────────┘
```

**Units on screen are imperial** — mph, feet, miles. Everything underneath
stays metric (gpsd reports m/s, the estimator integrates metres, the zoom bands
are keyed on m/s); `MPH_PER_MPS`, `FT_PER_M` and the `SCALE_STEPS` ladder do the
conversion at the last step, inside the two shared formatters (`map_header_lines`,
`scale_bar`) that the preview tool also calls — so there is exactly one place a
unit is chosen, and `tests/test_gps_map.py` §7 keeps it that way.

**Battery, top-right corner** (`draw_battery_readout`). A glyph plus `NN%` from
the INA219 collector in `batteryStats.py`, which the main loop already reads once
per iteration for every view. It uses the same state-of-charge ramp as the
dashboard's SOC row — `soc_color()`, which `lcdstats.SOCColor` now delegates to,
so one ramp governs both (green above 25 %, yellow at the midpoint, red at empty).
It draws whether or not there is a fix, because charge is the number that changes
your plan when you are lost.

Two deliberate absences: **no sensor, nothing drawn** — an empty `0 %` cell reads
as a flat pack, which is the opposite of true, and the dashboard's Battery row
already reports the sensor being absent; and **no charge arrow**, because the
collector's signed current (measured −1.8 A while running on the pack) only
*implies* a convention, and a wrong bolt is worse than none.

Budget: 62 px wide, and the widest header line (`Acquiring    0mph  ---`, 133 px)
plus the widget still fits the 232 px between the margins — checked in §7.

**Three no-position states, three different words** (`gps_state_text`,
`draw_no_position_note`, both shared with the preview):

| state | header | map window |
|---|---|---|
| gpsd/receiver silent | `No GPS` (red) | `NO GPS` |
| receiver live, satellites not tracked yet | `Acquiring` (yellow) | `ACQUIRING 0/19` |
| 2D / 3D fix | `2D` / `3D` (green) | the map |

The middle one matters: this receiver can search for **over an hour** after a
boot before it reports mode 3, and the header used to key its wording on "do we
have a position", so a perfectly healthy deck indoors claimed **No GPS in red**
on the same screen that listed 19 satellites in view. `--states` on the preview
renders all three without needing sky view.

All of it lives in `gpsMap.py`; `lcdstats.py` only lays out the header, pastes
the window and gates the fetcher threads. Three pieces:

## 1. Tiles — `TileCache`

Lookup order for every tile, and this is the whole design:

1. **memory** (LRU, ~96 tiles)
2. **disk** — our own writable cache, then the read-only caches
3. **synthesised** by downsampling finer tiles we already have
4. **network**, on a background thread — never on the render thread

A tile that is not available renders as dark blue-grey ground and fills in
when the download lands. The SPI loop must never wait on a socket, so `get()`
returns `None` immediately (measured 0.1–4 ms) and queues the work.

**Why synthesis exists.** The offline set (`~/map-tile-downloader/tile-cache`,
2.1 M Standard-OSM tiles) is dense at **z17–19 and has nothing at z15/z16** —
and z15/z16 is exactly what you want at highway speed. So a coarse tile is
built by pasting the 2×2 (or 4×4) finer tiles and downsampling: 5–20 ms once
per tile, then it sits in the memory cache like any other tile. Zooming out to
z15 therefore needs **no network at all** inside the cached area. The fetcher
thread does this for the prefetch ring so the cost lands off the render thread
(worst frame at z15: 210 ms before that change, ~100 ms after).

**Cache layout** matches `map-tile-downloader` exactly — `{style}/{z}/{x}/{y}.png`
— so tiles fetched here show up in that tool's cache manager and vice versa.
Eviction (300 MB cap by default) only ever deletes files in *our* writable
cache, never the pre-downloaded set:

| Path | Role |
|---|---|
| `~/.cache/cyberdeck-map/tiles/Standard-OSM/` | ours: written by the fetcher, evictable |
| `~/map-tile-downloader/tile-cache/Standard-OSM/` | read-only: pre-downloaded, never touched |

Tile politeness (OSM tile usage policy): one request per worker with a fixed
250 ms spacing, a real `User-Agent`, only the visible tiles plus a ring of 2,
and a 60 s backoff after any network error instead of hammering through a dead
zone. Tiles that keep failing get a 3-minute retry backoff so driving outside
coverage does not spin.

### What the tile field in the header claims

The last field of line 2 is produced by `map_source_text()`, and it is keyed on
**what drew this frame**, not on the queue:

| on screen | fetcher | field |
|---|---|---|
| every tile in the window | anything | `MAP OK` |
| some missing | downloading | `+N` (queued **plus** in-flight) |
| some missing | in network backoff | `NO NET` |
| some missing | nothing queued or in flight | `NO DATA` |
| no position at all | — | `--` |

It used to be `online and queue-empty → MAP OK`, which was wrong three ways, all
of them reachable on a real drive:

- a tile whose fetch **fails** leaves the queue and sits in `_failed_until` for 3
  minutes, and `_enqueue_locked` refuses to re-queue it during that window — so
  the queue is empty and the ground stays dark. A non-PNG reply (404 page,
  captive portal) does not even trip the network-backoff flag, so `online` stayed
  true: **black ground under a cheerful "MAP OK"**;
- a job a worker has **popped** is not in `len(queue)` while it downloads, so the
  field could read "nothing happening" during every single fetch — hence
  `TileCache.inflight`, counted in the worker under `try/finally`;
- the header was drawn **before** `moving_map.render()`, so it could not have
  known what landed this frame even if it had asked. The view now renders first
  and writes the header from the returned `tiles_have` / `tiles_want`.

Note the order in the table: complete ground says `MAP OK` even with the network
down, because tiles served from cache are exactly the outcome we want. `NO DATA`
is also what the centre note says when *no* tile drew, so the two agree.

## 2. Motion — `PositionEstimator`

gpsd delivers TPV about **1.1 Hz** on this receiver (`?WATCH` probe: 11 reports
in 10 s). One position per second on an 8 fps screen is a stall and a jump, not
a scroll — so between fixes the last velocity is integrated forward (dead
reckoning) using the fix's own speed and course over ground. Extrapolation stops
after 3 s (`MAX_EXTRAPOLATION`): a fix that went stale is held rather than
flown.

Heading is the other half. Course over ground is **noise below ~1.5 m/s** — at a
stoplight it wanders through the whole compass. So:

- above `MIN_TRACK_SPEED`: exponential smoothing on the *shortest angular path*
  (`HEADING_TAU` 0.8 s), so a 359°→001° turn cuts the corner instead of swinging
  358° the other way
- below it: heading is **frozen** at the last trustworthy value and the header
  shows a trailing `H`, e.g. `337°H`

## 3. Rendering — `MovingMap`

Build a tile mosaic aligned to whole pixels around the estimated position
(the centre is therefore exact to within half a pixel, < 0.5 m at z17), rotate
it counter-clockwise by the heading, and crop the panel-sized window out of the
middle. Rotating CCW by `heading` is what puts a bearing-`heading` place
straight up — pinned down by `tests/test_gps_map.py` §1 with landmarks placed at
known offsets:

| heading | landmark due east appears | landmark due north appears |
|---|---|---|
| 0° | up | up |
| 90° | **up** | left |
| 180° | behind | down |
| 270° | down | right |

The canvas is one tile multiple larger than the panel diagonal so no unrotated
edge ever enters the crop. Marker, uncertainty disc, compass rose and scale bar
are drawn by `gpsMap.draw_map_overlay()`, shared with the preview tool so the two
cannot disagree; text gets a 1 px dark halo because OSM land is off-white and
plain white overlays vanish into it.

### Compass rose

Four cardinal letters on a faint ring that swings around the marker as the map
rotates, with short intercardinal ticks so it reads as an instrument rather than
four stray characters, and north in red because that is the question the rose
actually gets asked. There is deliberately **no spoke** from the centre: with
four labels the orientation is legible everywhere, and a line across the map only
hides the road you are on.

The radius is `ROSE_RADIUS_FRACTION` (0.31) of the *smaller* half-dimension —
35 px on this window — so the labels reach 49 px of the 116 available
horizontally, the ring clears the 11 px marker triangle, and it sits just outside
a normal fix's uncertainty disc (22 m is ~25 px at z17). Tick lengths scale with
the radius: fixed-length ticks on a small ring turn it into a spoked wheel. The
old north tick used `height // 2 - 18` = 116 px, which is wider than the window
once heading points east or west, so "N" was clipped by the screen edge half the
time.

### Fix uncertainty disc

The receiver's reported uncertainty (`eph`, shown in the header as `+/-Nft`) is
also drawn on the map: a blue disc of radius `pos_error_m / meters_per_pixel`,
centred on the marker. Centred on the marker because the uncertainty is about
*our* position — so it neither rotates with heading nor scrolls; it only changes
size when gpsd revises the error, about once a second.

It is drawn through an RGBA layer composited onto the panel image
(`draw_accuracy_disc`), not with `ImageDraw.ellipse`, because transparency is the
whole point: an opaque disc would hide the streets it exists to qualify. At
alpha 62/255 a pale-land tile at `(245, 242, 236)` becomes `(195, 212, 241)` —
obviously blue, still readable. The ring is stronger than the fill (alpha 150)
with a dark hairline just outside it, since blue alone vanishes into pale land
and a light outline vanishes into water.

It is clipped to the map window, so a terrible fix tints the map instead of
washing the status header above it — and a disc bigger than the screen is left
as it is: "we do not know where you are" is the message.

## Zoom

Speed-adaptive (`ZoomController`), with hysteresis and dwell, because switching
zoom re-requests every tile:

| ground speed | zoom | ≈ resolution across the panel |
|---|---|---|
| < 8 m/s (~18 mph) | z17 | 0.87 m/px → ~650 ft |
| < 20 m/s (~45 mph) | z16 | 1.74 m/px → ~1300 ft |
| ≥ 20 m/s | z15 | 3.48 m/px → ~1/4 mi |

(Values at ~43°N; resolution is `156543 · cos(lat) / 2^z`, so it is a few percent
finer in Florida and coarser in Maine.)

Zooming **out** happens within ~1 s (you want the context the moment you merge
onto the highway). Zooming **in** waits for the speed to clear the band boundary
by 1.5 m/s *and* hold for 5 s, so crawling through a slow patch does not thrash
the tile pyramid. Measured: dithering ±0.6 m/s around the 8 m/s boundary for 6 s
changes nothing; a real slowdown re-zooms in 5.2 s.

### Accuracy floor

Speed says how much ground you need to see; the fix says how well you know where
on it you are. The view may not show detail finer than the fix supports, so the
fix sets a ceiling: `accuracy_zoom()` walks the bands from finest down and picks
the first zoom where the uncertainty disc would be no bigger than
`MAX_DISC_PX` (48 px radius, ~40% of the panel width), and the controller takes
`min(speed_zoom, accuracy_zoom)`. A bad fix therefore pulls the view **out** on
its own, even at a speed that would otherwise hold a fine one.

| reported error | disc at z17 | zoom it allows |
|---|---|---|
| ≤ 43 m (~140 ft) | ≤ 48 px | z17 — a normal fix here reports 20–26 m, so healthy GPS never moves the zoom |
| 43–87 m (~285 ft) | 49–99 px | z16 |
| 87–174 m (~570 ft) | — | z15 |
| > 174 m | — | z15, and the disc is allowed to be big |

Two guards keep this from becoming its own source of flicker:

- **Coming back in needs margin.** Zooming in requires the disc under
  `MAX_DISC_PX / ACCURACY_HYSTERESIS` (32 px), not merely under 48, because eph
  wanders by tens of percent between fixes. Plus the usual 5 s dwell.
- **z15 is a hard floor.** Below it the offline tile set has nothing to
  synthesise from (`synth_depth` is 2 levels above the cached z17), so zooming
  further out would trade a big bubble for a blank screen. A 400 m error gets a
  disc filling the map instead — which is the honest answer.

Measured in `tests/test_gps_map.py` §4: a 60 m error at town speed reaches z16 in
1.2 s; a 400 m error stops at z15; eph dithering 36↔48 m on the boundary for 40 s
changes nothing; and when the error drops to 10 m the view goes back to z17.

## Cost

| | measured |
|---|---|
| render (z17 / z16 / z15) | 10.0 / 11.6 / 12.9 ms per frame average |
| rotation alone | 9.4 ms (PIL bilinear, 512² canvas) |
| panel full frame at 10 MHz SPI | ~123 ms → the map runs ~8 fps |
| fix-uncertainty disc | 0.16 ms per frame (RGBA layer + masked paste) |
| process CPU, view 4 vs view 0 | 27.8% vs 10.4% |

A rotating map dirties nearly every tile, so the tile-diff optimisation buys
little here; the SPI write is the pacing (`FLUID_FRAME_INTERVAL_SECONDS`, no
artificial sleep).

## Tuning knobs

All in `gpsMap.py` at module level or on `TileCache.__init__`:
`WRITABLE_CACHE`, `READONLY_CACHES`, `OSM_URL`, `MISSING_TILE_RGB`,
`max_disk_bytes`, `prefetch_radius`, `synth_depth` / `max_synth_zoom` /
`synth_from_zoom`, on `ZoomController` the `BANDS` / hysteresis / dwell and the
accuracy floor `MAX_DISC_PX` / `ACCURACY_HYSTERESIS`, and for
the display units `MPH_PER_MPS`, `FT_PER_M` and `SCALE_STEPS` (the round
feet/miles the scale bar may pick from). For the compass rose:
`ROSE_RADIUS_FRACTION`, `ROSE_LABEL_CLEARANCE_PX`, `ROSE_NORTH_RGB`,
`ROSE_CARD_RGB`, `ROSE_RING_RGB`. For the battery readout: `BATT_BODY_PX`,
`BATT_NIB_PX`, `BATT_GAP_PX`, `BATT_EDGE_RGB`. For the uncertainty disc:
`ACCURACY_RGB`, `ACCURACY_ALPHA` (fill), `ACCURACY_EDGE_ALPHA` (ring) and
`ACCURACY_MIN_PX` (below which it would be a dot rather than an area).
Layout constants (`MAP_LEFT`, `MAP_TOP`) are in `lcdstats.py` next to where the
view is created.

To extend the offline coverage, pre-download with `~/map-tile-downloader` into
`tile-cache/Standard-OSM` (any zoom — coarser zooms simply skip synthesis).

## Checks

```bash
.venv/bin/python tests/test_gps_map.py            # rotation, motion, hold, zoom, tiles, cost
.venv/bin/python tests/test_gps_map.py --online   # + real fetch, prefetch ring, stale-cancel
.venv/bin/python tests/map_view_preview.py        # what the screen looks like → /tmp/gpsmap-test/
.venv/bin/python tests/map_view_preview.py --states  # all three GPS states, no fix needed
```
