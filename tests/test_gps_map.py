#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
test_gps_map.py - standalone checks for gpsMap.py (no panel needed).

Covers the parts that are easy to get subtly wrong and impossible to debug
on a 2.4" screen:

  1. ROTATION CONVENTION. "Heading up" means a place ahead along your course
     appears ABOVE the centre marker. A feature due east must end up above
     centre when heading is 90, and a feature due north must end up to the
     LEFT when heading is 90. This pins PIL's rotate() direction down; if the
     sign is ever flipped the map would swing the wrong way on every turn.
     The compass rose (N/E/S/W) is checked against the same convention, and
     sized so its labels cannot leave the panel.
  2. SMOOTH SCROLL. gpsd fixes land ~1 Hz. Dead reckoning must turn that into
     even per-frame motion (no 1 s stall then a jump) and still land on the
     right ground distance after a few seconds.
  3. HEADING HOLD. Below MIN_TRACK_SPEED, course over ground is noise. Heading
     must freeze (and report heading_held) instead of following it, then
     converge once the vehicle is genuinely moving.
  4. ZOOM HYSTERESIS. Speed dithering around a band boundary must not thrash
     the tile pyramid; zooming out must still be quick.
  5. TILE SOURCE OFFLINE. A tile on disk loads; a tile that is missing returns
     None immediately (the render thread must never wait on the network).
  6. FRAME COST + LOOK. Renders real cached tiles along a drive near Concord NH
     at several headings, prints ms/frame against the panel's ~123 ms full
     frame budget, and writes PNGs to /tmp for eyeballing.
  7. HEADER TEXT. The panel reads mph, feet and miles; the scale bar must land
     on a round imperial rung (and stay inside its pixel allowance) at every
     zoom the view can pick; the three GPS states must read as three different
     things -- a receiver still searching is not a missing receiver; "MAP OK"
     must mean every tile in the window actually drew; and the battery readout
     must fit the corner, colour by charge, and draw nothing with no sensor.
  8. FIX UNCERTAINTY DISC. The blue disc must be the reported error at map
     scale, centred on the marker, clipped to the map window, translucent
     (it qualifies the map, it does not cover it) and cheap.

Usage:  .venv/bin/python tests/test_gps_map.py [--online]
        (--online also fetches one real tile into the writable cache)
"""

import math
import os
import sys
import time

sys.path.insert(0, "/home/alex/DisplayControl")

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import gpsMap

OUT_DIR = "/tmp/gpsmap-test"
LAT, LON = 43.1769, -71.1018          # live position seen from this deck
FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(name)


# ── synthetic tile source: white ground, coloured blobs at known places ──

class SyntheticTiles:
    """Duck-typed TileCache: renders pure-colour blobs at given lat/lon.

    Lets us place a landmark a known number of metres from the map centre and
    then measure where it lands on screen.
    """

    def __init__(self, blobs=None):
        self.blobs = blobs or []       # [(lat, lon, (r,g,b))]
        self.requested = set()

    def get(self, zoom, x, y):
        self.requested.add((zoom, x, y))
        img = Image.new("RGB", (256, 256), (235, 235, 235))
        # Tile-edge grid so rotation is visible in saved frames.
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, 255, 255], outline=(90, 90, 90), width=2)
        n = 2 ** zoom * 256
        for lat, lon, color in self.blobs:
            wx, wy = gpsMap.lonlat_to_world_px(lat, lon, zoom)
            tx, ty = wx / 256.0, wy / 256.0
            if int(tx) != x or int(ty) != y:
                continue
            lx, ly = wx - x * 256, wy - y * 256
            d.ellipse([lx - 14, ly - 14, lx + 14, ly + 14], fill=color)
        return img

    def set_focus(self, zoom, x, y):
        pass


def offset_meters(lat, lon, north_m=0.0, east_m=0.0):
    """Destination a known offset away, for placing test landmarks."""
    lat2 = lat + north_m / gpsMap.M_PER_DEG_LAT
    lon2 = lon + east_m / (gpsMap.EQUATOR_M_PER_DEG_LON * math.cos(math.radians(lat)))
    return lat2, lon2


def blob_centroid(img, color, tol=70):
    """Screen centroid of pixels near `color`, or None if not visible."""
    arr = np.asarray(img).astype(int)
    dist = np.abs(arr - np.array(color)).sum(axis=2)
    mask = dist < tol
    if mask.sum() < 12:
        return None
    ys, xs = np.nonzero(mask)
    return float(xs.mean()), float(ys.mean())


# ── 1. rotation convention ──────────────────────────────────────────────

def test_rotation():
    print("\n1. rotation convention (heading up)")
    north = (255, 0, 0)
    east = (0, 0, 255)
    # 60 m out is ~69 px at z17: comfortably inside the 240x276 window in
    # every direction (the horizontal half-extent is only 120 px ~ 104 m).
    blobs = [(*offset_meters(LAT, LON, north_m=60), north),
             (*offset_meters(LAT, LON, east_m=60), east)]
    mmap = gpsMap.MovingMap(SyntheticTiles(blobs), 240, 276)

    cases = [
        # heading, blob, where it should land relative to the centre marker
        (0,   north, "up"),
        (90,  east,  "up"),      # travelling east: a place east is ahead
        (90,  north, "left"),    # ...and north is over your left shoulder
        (180, north, "down"),    # heading south: north is behind you
        (270, north, "right"),   # heading west: north is on your right
        (270, east,  "down"),    # heading west: east is behind you
    ]
    cx, cy = 120.0, 138.0
    for heading, color, expect in cases:
        img, _info = mmap.render(LAT, LON, heading, 17)
        pos = blob_centroid(img, color)
        if pos is None:
            check(f"heading {heading}: {expect}", False, "blob not visible")
            continue
        dx, dy = pos[0] - cx, pos[1] - cy
        if expect == "up":
            ok = dy < -25 and abs(dx) < 25
        elif expect == "down":
            ok = dy > 25 and abs(dx) < 25
        elif expect == "left":
            ok = dx < -25 and abs(dy) < 25
        else:
            ok = dx > 25 and abs(dy) < 25
        check(f"heading {heading:>3}: landmark {expect}",
              ok, f"offset from centre ({dx:+.0f}, {dy:+.0f}) px")

    # The compass rose has to agree with the map it sits on: N is wherever
    # "not east" is, and all four letters must stay inside the panel.
    def card(heading, label):
        for name, dx, dy in gpsMap.compass_points(heading, 100.0):
            if name == label:
                return dx, dy
        raise AssertionError(f"no {label}")

    rose_cases = [
        (0,   "N", "up"), (0,   "E", "right"),
        (90,  "N", "left"), (90,  "E", "up"),      # travelling east: north is left
        (180, "N", "down"), (180, "E", "left"),   # travelling south: east is left
        (270, "N", "right"), (270, "W", "up"),     # travelling west: north is right
    ]
    for heading, label, expect in rose_cases:
        dx, dy = card(heading, label)
        ok = ((expect == "up" and dy < -60 and abs(dx) < 40) or
              (expect == "down" and dy > 60 and abs(dx) < 40) or
              (expect == "left" and dx < -60 and abs(dy) < 40) or
              (expect == "right" and dx > 60 and abs(dy) < 40))
        check(f"rose: heading {heading:>3} puts {label} {expect}", ok,
              f"offset ({dx:+.0f}, {dy:+.0f}) px")

    # Labels sit outside the ring, so size the ring off the smaller half-
    # dimension: the old tick used height//2 - 18 and ran off the side of the
    # panel whenever heading pointed east or west.
    win_w, win_h = 232, 268
    r = gpsMap.rose_radius_px(win_w, win_h)
    reach = r + gpsMap.ROSE_LABEL_CLEARANCE_PX + 5      # 5 px: half a wide glyph
    check("the whole rose stays inside the map window",
          reach <= min(win_w, win_h) // 2,
          f"radius {r} px, labels reach {reach} px of "
          f"{min(win_w, win_h) // 2} available")
    # ...and shrinks no further than the marker: the triangle reaches 11 px from
    # centre, so a ring inside that would be drawn through it.
    check("the ring clears the vehicle marker", r >= 18,
          f"ring {r} px, marker half-height 11 px")


# ── 2. smooth scroll between 1 Hz fixes ─────────────────────────────────

def test_smooth_scroll():
    print("\n2. smooth scroll (dead reckoning between ~1 Hz fixes)")
    est = gpsMap.PositionEstimator()
    speed = 20.0                      # m/s (45 mph)
    t0 = 1000.0
    frames = []                       # (time, lat, lon)
    frame_dt = 0.1                    # 10 fps render loop
    for i in range(50):               # 5 s of driving north
        now = t0 + i * frame_dt
        fix_i = int(i // 10)          # a fresh fix once a second
        fix_now = t0 + fix_i * 1.0
        lat = LAT + (speed * (fix_now - t0)) / gpsMap.M_PER_DEG_LAT
        est.update(lat, LON, speed, 0.0, now=fix_now)
        s = est.sample(now=now)
        frames.append((now, s.lat, s.lon, s.extrapolated))

    # Ground distance travelled per frame should be near-even, not 1 s of
    # nothing followed by a 20 m hop.
    steps = [math.dist((frames[i][1], frames[i][2]),
                       (frames[i + 1][1], frames[i + 1][2])) * gpsMap.M_PER_DEG_LAT
             for i in range(10, len(frames) - 1)]
    spread = max(steps) / max(1e-9, min(steps))
    total = sum(steps)
    check("per-frame steps are even", spread < 1.6,
          f"max/min step ratio {spread:.2f} (steps {min(steps):.2f}-{max(steps):.2f} m)")
    check("ground distance is right", abs(total - speed * 3.9) < 12.0,
          f"{total:.1f} m over ~3.9 s at {speed} m/s (expect ~{speed * 3.9:.1f})")
    check("marks interpolated frames as extrapolated",
          all(f[3] for f in frames[12:19]), "frames between fixes flagged")

    # A fix that goes stale must stop flying the last vector.
    est2 = gpsMap.PositionEstimator()
    est2.update(LAT, LON, 25.0, 0.0, now=0.0)
    far = est2.sample(now=99.0)
    near = est2.sample(now=est2.MAX_EXTRAPOLATION + 1.0)
    check("stale fix stops extrapolating",
          abs(far.lat - LAT) < 0.01 and not far.extrapolated,
          f"held at {(far.lat - LAT) * gpsMap.M_PER_DEG_LAT:+.1f} m north")


# ── 3. heading hold when slow ───────────────────────────────────────────

def test_heading_hold():
    print("\n3. heading hold below MIN_TRACK_SPEED")
    est = gpsMap.PositionEstimator()
    est.update(LAT, LON, 12.0, 90.0, now=0.0)      # established eastbound
    est.sample(now=0.0)
    start = est.sample(now=0.1).heading

    # Stopped at a light: gpsd wanders 90 -> 0 -> 270 while crawling.
    for i, wander in enumerate((0.0, 45.0, 350.0, 270.0, 180.0)):
        now = 1.0 + i * 0.2
        est.update(LAT + i * 1e-6, LON, 0.3, wander, now=now)
    held = est.sample(now=2.0)
    drift = abs(gpsMap.angle_delta(held.heading, start))
    check("heading frozen while crawling", drift < 2.0,
          f"drift {drift:.1f} deg while track wandered 360 deg")
    check("reports heading_held", held.heading_held is True)

    # Moving again: converges on the new course within a couple of seconds.
    for i in range(20):
        now = 2.0 + i * 0.1
        est.update(LAT, LON + i * 1e-5, 14.0, 300.0, now=now)
    moved = est.sample(now=4.0)
    err = abs(gpsMap.angle_delta(moved.heading, 300.0))
    check("converges once moving", err < 12.0, f"{err:.1f} deg from new course")
    check("reports heading live again", moved.heading_held is False)

    # Wrap must take the short way round, not swing 350 degrees the other way.
    est2 = gpsMap.PositionEstimator()
    est2.update(LAT, LON, 15.0, 359.0, now=0.0)
    for i in range(6):
        est2.update(LAT, LON + i * 1e-5, 15.0, 2.0, now=0.2 + i * 0.2)
    wrap = est2.sample(now=1.4).heading
    check("wraps 359 -> 002 the short way", wrap > 300.0 or wrap < 20.0,
          f"heading {wrap:.1f} deg")


# ── 4. zoom hysteresis ──────────────────────────────────────────────────

def test_zoom():
    print("\n4. zoom: speed bands, then the accuracy floor")
    zc = gpsMap.ZoomController(initial=17)
    # Dither around the 8 m/s boundary: must not thrash.
    t = 0.0
    seen = set()
    for i in range(60):                       # 6 s of dithering
        speed = 8.0 + (0.6 if i % 2 else -0.6)
        t += 0.1
        seen.add(zc.update(speed, now=t))
    check("no thrash while dithering at a boundary", seen == {17},
          f"zooms seen: {sorted(seen)}")

    # Real highway speed: zooms out promptly (within DWELL_OUT + slack).
    for i in range(40):
        t += 0.1
        z = zc.update(28.0, now=t)
        if z != 17:
            break
    check("zooms out at highway speed", z == 15, f"reached z{z} after {(i + 1) * 0.1:.1f} s")

    # Back to town: only after a decisive, sustained slowdown.
    for i in range(200):
        t += 0.1
        z = zc.update(3.0, now=t)
        if z == 17:
            break
    check("zooms back in when slow", z == 17, f"after {(i + 1) * 0.1:.1f} s below the band")

    # ── accuracy floor ───────────────────────────────────────────────────
    # A fix worse than the detail being drawn must pull the view out: a 60 m
    # error at z17 is a disc half the screen, which is a map of nowhere.
    r17 = gpsMap.accuracy_radius_px(60.0, gpsMap.meters_per_pixel(LAT, 17))
    check("the trigger really is a huge disc", r17 > gpsMap.ZoomController.MAX_DISC_PX,
          f"60 m at z17 = {r17} px radius (limit {gpsMap.ZoomController.MAX_DISC_PX})")

    zc = gpsMap.ZoomController(initial=17)
    t = 0.0
    for _ in range(100):                       # town speed: speed alone wants z17
        t += 0.1
        z = zc.update(5.0, now=t, pos_error_m=12.0, lat=LAT)
    check("a good fix leaves the speed zoom alone", z == 17,
          f"z{z} at 5 m/s with a 12 m fix "
          f"(disc {gpsMap.accuracy_radius_px(12.0, gpsMap.meters_per_pixel(LAT, 17))} px)")

    zc = gpsMap.ZoomController(initial=17)
    for i in range(100):
        t += 0.1
        z = zc.update(5.0, now=t, pos_error_m=60.0, lat=LAT)
        if z != 17:
            break
    check("a poor fix zooms out without being asked",
          z == 16, f"reached z{z} after {(i + 1) * 0.1:.1f} s of 60 m error at town speed")

    # Never coarser than the coarsest band: below it the offline tiles cannot be
    # synthesised (synth_depth is 2 levels), so the cure would be a blank screen.
    zc = gpsMap.ZoomController(initial=17)
    for _ in range(100):
        t += 0.1
        z = zc.update(5.0, now=t, pos_error_m=400.0, lat=LAT)
    floor = min(bz for _, bz in gpsMap.ZoomController.BANDS)
    check("never zooms past the tile-synthesis floor", z == floor,
          f"z{z} with a 400 m fix, floor is z{floor}")

    # eph wanders tens of percent between fixes; that must not walk the zoom.
    zc2 = gpsMap.ZoomController(initial=17)
    for _ in range(60):                        # settle on a poor fix
        t += 0.1
        zc2.update(5.0, now=t, pos_error_m=60.0, lat=LAT)
    seen = set()
    for i in range(400):
        t += 0.1
        seen.add(zc2.update(5.0, now=t, pos_error_m=36.0 if i % 2 else 48.0, lat=LAT))
    check("eph dither on the accuracy boundary does not thrash", seen == {16},
          f"zooms seen: {sorted(seen)}")

    for _ in range(200):                       # fix improves to 10 m
        t += 0.1
        z = zc2.update(5.0, now=t, pos_error_m=10.0, lat=LAT)
        if z == 17:
            break
    check("zooms back in once the fix improves", z == 17,
          f"z{z} after the error dropped to 10 m")

    check("no reported error constrains nothing",
          gpsMap.ZoomController().accuracy_zoom(0.0, LAT) == 17
          and gpsMap.ZoomController().accuracy_zoom(None, LAT) == 17)


# ── 5. tile source, offline ─────────────────────────────────────────────

def test_tile_source():
    print("\n5. tile source (local-first, never blocks)")
    tmp = "/tmp/gpsmap-test/tiles"
    os.makedirs(tmp, exist_ok=True)
    # Seed the writable cache with one known tile.
    z, x, y = 17, 39648, 48072
    os.makedirs(f"{tmp}/TestStyle/{z}/{x}", exist_ok=True)
    Image.new("RGB", (256, 256), (12, 200, 34)).save(f"{tmp}/TestStyle/{z}/{x}/{y}.png")

    tc = gpsMap.TileCache(writable=tmp, readonly=(), style="TestStyle")
    img = tc.get(z, x, y)
    check("loads a cached tile", img is not None and img.size == (256, 256),
          f"{getattr(img, 'size', None)} {getattr(img, 'mode', None)}")

    t0 = time.perf_counter()
    miss = tc.get(z, x + 500, y)
    dt_ms = (time.perf_counter() - t0) * 1000
    check("missing tile returns None at once", miss is None and dt_ms < 20.0,
          f"{dt_ms:.2f} ms (fetcher threads not even started)")
    check("second read hits memory cache", tc.get(z, x, y) is not None,
          f"hits={tc.hits} misses={tc.misses}")

    # Real pre-downloaded set must be readable through the read-only path.
    live = gpsMap.TileCache(writable=tmp + "/empty",
                            readonly=gpsMap.READONLY_CACHES,
                            style="Standard-OSM")
    real = live.get(17, x, y)
    check("reads the existing offline cache", real is not None,
          f"z17/{x}/{y} from {gpsMap.READONLY_CACHES[0]}")

    # Coarser zooms are not in the offline cache at all (it is z17-19), but
    # speed-adaptive zoom needs them. They must be synthesised by downsampling
    # the finer tiles, with no network involved.
    fresh = gpsMap.TileCache(writable=tmp + "/empty2",
                             readonly=gpsMap.READONLY_CACHES, style="Standard-OSM")
    t0 = time.perf_counter()
    coarse16 = fresh.get(16, x >> 1, y >> 1)
    dt16 = (time.perf_counter() - t0) * 1000
    check("synthesises z16 from cached z17",
          coarse16 is not None and coarse16.size == (256, 256),
          f"{dt16:.1f} ms first time, {fresh.synthesized} synthesised")
    t0 = time.perf_counter()
    coarse15 = fresh.get(15, x >> 2, y >> 2)
    dt15 = (time.perf_counter() - t0) * 1000
    check("synthesises z15 from cached z17",
          coarse15 is not None and coarse15.size == (256, 256),
          f"{dt15:.1f} ms first time")
    if coarse15 is not None:
        arr = np.asarray(coarse15)
        check("synthesised tile carries real map content", float(arr.std()) > 3.0,
              f"pixel std {float(arr.std()):.1f} (blank ground would be ~0)")
    t0 = time.perf_counter()
    again = fresh.get(16, x >> 1, y >> 1)
    check("synthesised tile is memoised", again is not None
          and (time.perf_counter() - t0) * 1000 < 1.0,
          f"second read {(time.perf_counter() - t0) * 1000:.2f} ms")

    # Why "queue empty" cannot mean "map complete": a tile in retry backoff is
    # refused by _enqueue_locked, so the queue drains while the ground stays
    # black. This is the mechanism behind the old "MAP OK over black tiles".
    back = gpsMap.TileCache(writable=tmp + "/empty3", readonly=(), style="TestStyle")
    back._failed_until[(z, x, y)] = time.monotonic() + 60.0     # pretend it failed
    check("a missing tile is normally queued", back.get(z, x + 7, y) is None
          and back.pending == 1, f"pending={back.pending}")
    back.get(z, x, y)
    check("a backed-off tile is NOT re-queued", back.pending == 1,
          f"pending still {back.pending} after asking for the failed tile")
    return live


def test_render_cost(live):
    print("\n6. render cost + look (real cached tiles, drive near Concord NH)")
    os.makedirs(OUT_DIR, exist_ok=True)
    est = gpsMap.PositionEstimator()
    speed = 24.0
    frames = 30
    t0 = time.monotonic()
    imgs = []
    for zoom in (17, 16, 15):
        times = []
        for i in range(frames):
            # Drive on a slowly curving heading so rotation and scroll both move.
            now = t0 + i * 0.1
            heading = (40 + i * 4) % 360
            lat = LAT + i * 2.0 / gpsMap.M_PER_DEG_LAT
            lon = LON + i * 1.5 / (gpsMap.EQUATOR_M_PER_DEG_LON
                                   * math.cos(math.radians(LAT)))
            est.update(lat, lon, speed, heading, now=now)
            s = est.sample(now=now)
            mmap = gpsMap.MovingMap(live, 240, 276)
            f0 = time.perf_counter()
            img, info = mmap.render(s.lat, s.lon, s.heading, zoom)
            times.append((time.perf_counter() - f0) * 1000)
            if i == frames - 1:
                imgs.append((zoom, heading, img, info))
        avg = sum(times) / len(times)
        check(f"z{zoom} render fits the frame budget", avg < 45.0,
              f"avg {avg:.1f} ms/frame (min {min(times):.1f}, max {max(times):.1f});"
              " panel full frame is ~123 ms at 10 MHz")

    # Contact sheet: one frame per zoom, marker drawn where the view puts it.
    sheet = Image.new("RGB", (240 * len(imgs) + 10 * (len(imgs) - 1), 276 + 24),
                      (0, 0, 0))
    for i, (zoom, heading, img, info) in enumerate(imgs):
        sheet.paste(img, (i * (240 + 10), 24))
        d = ImageDraw.Draw(sheet)
        cx, cy = i * (240 + 10) + 120, 24 + 138
        d.polygon([(cx, cy - 9), (cx - 7, cy + 8), (cx + 7, cy + 8)], fill=(0, 255, 255))
        d.text((i * (240 + 10) + 4, 4),
               f"z{zoom} hdg {heading} tiles {info['tiles_have']}/{info['tiles_want']}"
               f" {info['meters_per_pixel']:.1f} m/px", fill=(255, 255, 0))
    out = os.path.join(OUT_DIR, "contact_sheet.png")
    sheet.save(out)
    print(f"       contact sheet: {out}")


# ── 7. display units ────────────────────────────────────────────────────

def test_display_units():
    print("\n7. header text (units, scale bar, GPS state, tiles, battery)")
    # 20 m/s is 44.7 mph (and 72 km/h). The panel must show the mph number, and
    # must not have picked up a stray metric conversion on the way.
    line1, line2 = gpsMap.map_header_lines("3D", 20.0, 90.0, False,
                                           8, 20, 12.0, 15)
    check("speed reads in mph", "45mph" in line1, repr(line1))
    check("no km/h anywhere on the panel",
          "km" not in line1 and "km" not in line2, f"{line1!r} | {line2!r}")
    # 12 m of reported accuracy is 39 ft.
    check("accuracy reads in feet", "+/-39ft" in line2, repr(line2))

    # The scale bar must pick a round imperial rung, and fit its 70 px
    # allowance, at every zoom the speed-adaptive controller can select.
    for zoom, expect in ((17, "200 ft"), (16, "200 ft"), (15, "500 ft")):
        mpp = gpsMap.meters_per_pixel(LAT, zoom)
        px, label = gpsMap.scale_bar(mpp)
        check(f"scale bar at z{zoom} is {expect}",
              label == expect and 1 <= px <= 70,
              f"{label} = {px} px at {mpp:.2f} m/px")

    # Coarser than any band the view uses (e.g. someone widens BANDS): still a
    # bar, still imperial.
    for zoom in (13, 10):
        px, label = gpsMap.scale_bar(gpsMap.meters_per_pixel(LAT, zoom))
        check(f"scale bar still imperial at z{zoom}",
              px >= 1 and ("ft" in label or "mi" in label), f"{label} = {px} px")

    # Three states, three words. Keying the wording on "do we have a position"
    # made a live receiver that has not acquired satellites claim "No GPS", in
    # red, on the same screen reporting 19 satellites in view.
    check("nothing connected reads No GPS",
          gpsMap.gps_state_text(False, 0, "No Fix") == ("No GPS", "RED"))
    check("live receiver without fix reads Acquiring",
          gpsMap.gps_state_text(True, 1, "No Fix") == ("Acquiring", "YELLOW"),
          repr(gpsMap.gps_state_text(True, 1, "No Fix")))
    check("mode 0 also reads Acquiring, not No GPS",
          gpsMap.gps_state_text(True, 0, "No Fix") == ("Acquiring", "YELLOW"))
    check("2D fix is green", gpsMap.gps_state_text(True, 2, "2D") == ("2D", "GREEN"))
    check("3D fix is green", gpsMap.gps_state_text(True, 3, "3D") == ("3D", "GREEN"))
    # ...and the header line still fits the panel in the longest variant.
    wide, _ = gpsMap.map_header_lines("Acquiring", 0.0, None, False, 0, 19, 0.0, 17)
    check("acquiring header fits the panel", len(wide) <= 24, f"{len(wide)} chars: {wide!r}")

    # With no position there is no map, so the tile-source field must not claim
    # "MAP OK" next to a blank rectangle.
    _, noline = gpsMap.map_header_lines("Acquiring", 0.0, None, False,
                                        0, 19, 0.0, 15, position_ok=False)
    check("no position does not claim MAP OK", "MAP OK" not in noline,
          repr(noline))
    _, okline = gpsMap.map_header_lines("3D", 12.0, 90.0, False,
                                        9, 20, 12.0, 15, position_ok=True)
    check("with a position it still reports the tile source", "MAP OK" in okline,
          repr(okline))

    # "MAP OK" must mean the ground on screen is real map data, not merely that
    # the fetch queue is empty: failed tiles sit in a retry backoff outside the
    # queue, in-flight jobs are popped before they download, and a tile with no
    # cache and no network is never queued at all. All three used to print
    # "MAP OK" over black ground.
    st = gpsMap.map_source_text
    check("complete ground is OK even with the network down",
          st(online=False, pending=0, tiles_have=9, tiles_want=9) == "MAP OK")
    check("missing tiles with nothing queued is NOT ok",
          st(online=True, pending=0, tiles_have=6, tiles_want=9) == "NO DATA",
          st(online=True, pending=0, tiles_have=6, tiles_want=9))
    check("missing tiles while downloading shows the count",
          st(online=True, pending=3, tiles_have=6, tiles_want=9) == "+3")
    check("missing tiles with no network says NO NET",
          st(online=False, pending=0, tiles_have=6, tiles_want=9) == "NO NET")
    check("partial coverage never reads MAP OK",
          all(st(True, 0, have, 9) != "MAP OK" for have in range(9)),
          "any tile missing must change the field")
    # In-flight jobs are reported separately from the queue; the view adds them.
    tc = gpsMap.TileCache(writable="/tmp/gpsmap-test/tiles", readonly=(),
                          style="TestStyle")
    check("cache reports in-flight separately",
          tc.pending == 0 and tc.inflight == 0,
          f"pending={tc.pending} inflight={tc.inflight}")

    # Battery readout, top-right of the map header.
    small = ImageFont.truetype("/home/alex/DisplayControl/Font/Font02.ttf", 18)
    check("soc ramp is green above 25%",
          gpsMap.soc_color(78) == "GREEN" and gpsMap.soc_color(25) == "GREEN")
    check("soc ramp reddens towards empty",
          gpsMap.soc_color(0) == (255, 0, 0)
          and gpsMap.soc_color(-5) == (255, 0, 0)
          and gpsMap.soc_color(6)[0] > gpsMap.soc_color(6)[1]
          and gpsMap.soc_color(20)[1] > gpsMap.soc_color(20)[0],
          f"6%={gpsMap.soc_color(6)} 12.5%={gpsMap.soc_color(12.5)} "
          f"20%={gpsMap.soc_color(20)} (yellow at the midpoint)")
    check("glyph fill is clamped to the cell",
          gpsMap.battery_fill_fraction(-5) == 0.0
          and gpsMap.battery_fill_fraction(120) == 1.0
          and abs(gpsMap.battery_fill_fraction(44) - 0.44) < 0.001)

    panel = Image.new("RGB", (240, 320), (0, 0, 0))
    d = ImageDraw.Draw(panel)
    before = panel.tobytes()
    check("no sensor draws nothing",
          gpsMap.draw_battery_readout(d, 232, 6, None, small) == 0
          and panel.tobytes() == before,
          "an absent INA219 must not print an empty 0% cell")
    bw = gpsMap.draw_battery_readout(d, 232, 6, 44.0, small)
    lit = [(x, y) for x in range(240) for y in range(6, 26)
           if panel.getpixel((x, y)) != (0, 0, 0)]
    check("the readout lands in the top-right",
          bw > 0 and lit and min(p[0] for p in lit) > 140
          and max(p[0] for p in lit) <= 232,
          f"{bw} px wide, spans x {min(p[0] for p in lit)}..{max(p[0] for p in lit)}")
    # Worst-case header line plus the widget must still fit inside the margins.
    widest, _ = gpsMap.map_header_lines("Acquiring", 0.0, None, False,
                                        0, 19, 0.0, 17)
    check("battery does not collide with the widest header line",
          8 + d.textlength(widest, font=small) + bw <= 232,
          f"line1 {d.textlength(widest, font=small):.0f} px + battery {bw} px in 232")


# ── 8. fix-uncertainty disc ────────────────────────────────────────

def test_accuracy_disc():
    print("\n8. fix uncertainty disc (scaled, semi-transparent blue)")
    mpp = gpsMap.meters_per_pixel(LAT, 17)              # ~0.87 m/px at z17
    r30 = gpsMap.accuracy_radius_px(30.0, mpp)
    r60 = gpsMap.accuracy_radius_px(60.0, mpp)
    check("radius is the reported error at map scale",
          abs(r30 - 30.0 / mpp) <= 1.0, f"30 m -> {r30} px at {mpp:.2f} m/px")
    check("double the error, double the radius",
          abs(r60 - 2 * r30) <= 1, f"60 m -> {r60} px vs 2x{r30}")
    check("no reported error draws nothing",
          gpsMap.accuracy_radius_px(0.0, mpp) == 0
          and gpsMap.accuracy_radius_px(None, mpp) == 0)

    rect = (4, 46, 232, 268)                     # map window on the 240x320 panel
    base = (128, 128, 128)
    cx, cy = rect[0] + rect[2] // 2, rect[1] + rect[3] // 2
    img = Image.new("RGB", (240, 320), base)
    gpsMap.draw_accuracy_disc(img, rect, r30)
    inside = img.getpixel((cx + r30 // 2, cy))
    ring = img.getpixel((cx + r30, cy))
    outside = img.getpixel((cx + r30 + 4, cy))
    check("inside the disc the tint goes blue",
          inside[2] > inside[0] + 20 and inside != base, f"{base} -> {inside}")
    check("ring edge reads stronger than the fill", ring[2] > inside[2],
          f"ring {ring} vs fill {inside}")
    check("outside the disc nothing changes", outside == base, f"{outside}")
    check("disc is centred on the marker", img.getpixel((cx, cy)) == inside,
          "centre is plain fill, no ring through the marker")

    # A terrible fix must not wash the status header above the map window.
    big = Image.new("RGB", (240, 320), base)
    gpsMap.draw_accuracy_disc(big, rect, 5000)
    check("a huge disc stays clipped to the map window",
          all(big.getpixel((x, 20)) == base for x in range(0, 240, 7)),
          "header strip must be untouched")
    check("and still tints the map", big.getpixel((cx, cy)) != base)

    t0 = time.perf_counter()
    for _ in range(200):
        gpsMap.draw_accuracy_disc(big, rect, 40)
    ms = (time.perf_counter() - t0) / 200 * 1000
    check("disc cost is negligible next to the SPI write", ms < 3.0,
          f"{ms:.2f} ms per frame")


def test_online_fetch():
    print("\n9. online fetch (opt-in)")
    tmp = "/tmp/gpsmap-test/onlinetiles"
    tc = gpsMap.TileCache(writable=tmp, readonly=(), style="Standard-OSM",
                          workers=1, fetch_throttle=0.0, prefetch_radius=1)
    tc.start()
    # An ocean tile that is definitely not in the offline set.
    z, x, y = 8, 67, 105
    tc.set_focus(z, x, y)          # schedules the prefetch ring
    t0 = time.monotonic()
    got = None
    while got is None and time.monotonic() - t0 < 25.0:
        got = tc.get(z, x, y)      # needed now: must be fetched even before focus
        if got is None:
            time.sleep(0.3)
    check("fetched the tile we asked to draw", got is not None,
          f"{tc.fetched} fetched, {tc.failed} failed, online={tc.online}"
          f" after {time.monotonic() - t0:.1f} s")
    if got is not None:
        p = tc._local_path(z, x, y)
        check("stored in the downloader's {style}/{z}/{x}/{y}.png layout",
              os.path.isfile(p), p)

    # Prefetch: a neighbour we never asked to draw should arrive on its own.
    # (Check the file directly — calling get() would enqueue it as "needed" and
    # prove nothing.)
    ring_path = tc._local_path(z, x + 1, y)
    t1 = time.monotonic()
    while not os.path.isfile(ring_path) and time.monotonic() - t1 < 20.0:
        time.sleep(0.4)
    check("prefetches the surrounding ring", os.path.isfile(ring_path),
          f"neighbour z{z}/{x + 1}/{y} arrived without being drawn")

    # Driving away / changing zoom must cancel queued prefetch for the old view.
    def tiles_at_zoom(zz):
        root = os.path.join(tmp, "Standard-OSM", str(zz))
        return sum(len([f for f in files if f.endswith(".png")])
                   for _r, _d, files in os.walk(root)) if os.path.isdir(root) else 0
    before = tiles_at_zoom(z)
    tc.set_focus(z - 2, x // 4, y // 4)
    time.sleep(2.0)
    after = tiles_at_zoom(z)
    # At most one extra tile may still land: whatever a worker had already
    # popped and was mid-download when the focus moved. The rest of the ring
    # must be dropped, not fetched.
    check("zoom change cancels stale prefetch", after <= before + 1,
          f"{before} tiles at z{z} before, {after} after"
          f" ({tc.pending} queued for the new view)")
    tc.stop()


def main():
    print("=" * 72)
    print("gpsMap.py checks")
    print("=" * 72)
    test_rotation()
    test_smooth_scroll()
    test_heading_hold()
    test_zoom()
    live = test_tile_source()
    test_render_cost(live)
    test_display_units()
    test_accuracy_disc()
    if "--online" in sys.argv:
        test_online_fetch()
    else:
        print("\n9. online fetch skipped (pass --online to try it)")
    print("\n" + "=" * 72)
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} -> {', '.join(FAILURES)}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
