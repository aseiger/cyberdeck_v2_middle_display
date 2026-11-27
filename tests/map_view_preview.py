#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
map_view_preview.py - render what the LCD "Map" view (view 4) looks like,
to a PNG, without touching the panel.

Uses the same helpers the view uses (gpsMap.MovingMap for the tile mosaic and
rotation, gpsMap.draw_map_overlay for the marker/north/scale bar,
gpsMap.map_header_lines for the status text, gpsMap.gps_state_text and
gpsMap.draw_no_position_note for the no-fix screens), so the picture is what the
panel will show — only the background image and the SPI write are missing.

Position comes from live gpsd when it has a fix, otherwise from the arguments.
Tiles come from the local caches first; pass --online to let missing ones be
fetched (off by default so a preview run never hits a tile server).

Usage:
    .venv/bin/python tests/map_view_preview.py                 # live GPS, 4 headings
    .venv/bin/python tests/map_view_preview.py 43.209 -71.5   # a place you pick
    .venv/bin/python tests/map_view_preview.py --zoom 15
    .venv/bin/python tests/map_view_preview.py --states        # all three GPS states
Writes /tmp/gpsmap-test/view-preview.png, or gps-states.png with --states.
"""

import math
import os
import sys
import time

sys.path.insert(0, "/home/alex/DisplayControl")

from PIL import Image, ImageDraw, ImageFont

import gpsMap

OUT = "/tmp/gpsmap-test/view-preview.png"
PANEL_W, PANEL_H = 240, 320
MAP_LEFT, MAP_TOP = 4, 46
MAP_W = PANEL_W - 2 * MAP_LEFT
MAP_H = PANEL_H - MAP_TOP - 6

FONT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "Font", "Font02.ttf")


def live_position():
    """(lat, lon, speed_mps, track) from gpsd, or None if there is no fix."""
    import json
    import socket
    try:
        s = socket.create_connection(("127.0.0.1", 2947), timeout=3)
    except OSError:
        return None
    s.settimeout(4)
    s.sendall(b'?WATCH={"enable":true,"json":true};\n')
    buf, last = "", None
    t0 = time.time()
    while time.time() - t0 < 5:
        try:
            chunk = s.recv(4096)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk.decode("utf-8", "ignore")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            try:
                r = json.loads(line.strip())
            except ValueError:
                continue
            if r.get("class") == "TPV" and r.get("mode", 0) >= 2:
                last = (float(r.get("lat", 0)), float(r.get("lon", 0)),
                        float(r.get("speed", 0) or 0), r.get("track"))
    s.close()
    return last


def render_frame(tiles, lat, lon, heading, speed_mps, zoom, fonts,
                 sats=(8, 20), err_m=12.0, held=False,
                 gps_state=(True, 3, "3D"), battery_pct=78.0):
    """One full-panel frame of view 4.

    `gps_state` is (connected, fix_mode, fix_text) and drives both the header
    word and whether the map window shows tiles at all -- the same three states
    the panel has, so the acquiring/no-GPS screens can be eyeballed indoors.
    `battery_pct` is the top-right readout; None draws nothing, as on a deck
    with no INA219.
    """
    connected, fix_mode, _ = gps_state
    has_pos = connected and fix_mode >= 2
    fix_text, fix_fill = gpsMap.gps_state_text(*gps_state)
    mmap = gpsMap.MovingMap(tiles, MAP_W, MAP_H)

    frame = Image.new("RGB", (PANEL_W, PANEL_H), (0, 0, 0))
    draw = ImageDraw.Draw(frame)
    info = None
    if has_pos:
        img, info = mmap.render(lat, lon, heading, zoom)
        frame.paste(img, (MAP_LEFT, MAP_TOP))

    line1, line2 = gpsMap.map_header_lines(
        fix_text, speed_mps if has_pos else 0.0, heading if has_pos else None,
        bool(held and has_pos), sats[0], sats[1], err_m if has_pos else 0.0, zoom,
        online=tiles.online if hasattr(tiles, "online") else True,
        pending=(getattr(tiles, "pending", 0) + getattr(tiles, "inflight", 0)),
        position_ok=has_pos,
        tiles_have=info["tiles_have"] if has_pos else None,
        tiles_want=info["tiles_want"] if has_pos else None)
    draw.text((8, 6), line1, fill=fix_fill, font=fonts["small"])
    draw.text((8, 6 + 18 + 1), line2, fill=(170, 170, 170), font=fonts["tiny"])
    draw.line([(0, MAP_TOP - 4), (PANEL_W, MAP_TOP - 4)], fill=(50, 50, 50), width=2)
    gpsMap.draw_battery_readout(draw, PANEL_W - 8, 6, battery_pct, fonts["small"])

    if has_pos:
        sample = gpsMap.MapSample(lat, lon, heading, speed_mps, held, False, 0.0)
        gpsMap.draw_map_overlay(draw, sample, info,
                                (MAP_LEFT, MAP_TOP, MAP_W, MAP_H), fonts["tiny"],
                                image=frame, pos_error_m=err_m)
    else:
        gpsMap.draw_no_position_note(draw, (MAP_LEFT, MAP_TOP, MAP_W, MAP_H),
                                     connected, sats[0], sats[1],
                                     fonts["small"], PANEL_W)
    draw.rectangle([(0, 0), (PANEL_W, PANEL_H)], outline=(50, 50, 50), width=5)
    return frame, info


def render_states(tiles, pos, fonts, out):
    """The GPS states side by side -- each at the zoom its own fix allows."""
    lat, lon, speed_mps, track = pos
    cases = (
        ("3D fix", (True, 3, "3D"), (9, 20), 12.0, 78.0),
        ("3D, poor fix", (True, 3, "3D"), (4, 12), 60.0, 12.0),
        ("live, no fix yet", (True, 1, "No Fix"), (0, 19), 0.0, 44.0),
        ("nothing connected", (False, 0, "No Fix"), (0, 0), 0.0, None),
    )
    gap = 8
    sheet = Image.new("RGB", (PANEL_W * len(cases) + gap * (len(cases) - 1),
                              PANEL_H + 18), (0, 0, 0))
    d = ImageDraw.Draw(sheet)
    for i, (label, state, sats, err, batt) in enumerate(cases):
        # Settle the zoom the way the view does, including the accuracy floor,
        # so a poor-fix panel is shown at the zoom the deck would actually pick.
        zc = gpsMap.ZoomController()
        tt = 0.0
        for _ in range(300):
            tt += 0.1
            case_zoom = zc.update(speed_mps, now=tt, pos_error_m=err, lat=lat)
        frame, _ = render_frame(tiles, lat, lon, track, speed_mps, case_zoom,
                                fonts, sats=sats, err_m=err, gps_state=state,
                                battery_pct=batt)
        x = i * (PANEL_W + gap)
        sheet.paste(frame, (x, 18))
        d.text((x + 4, 3), f"{label} · z{case_zoom}", fill=(255, 255, 0),
               font=fonts["tiny"])
    os.makedirs(os.path.dirname(out), exist_ok=True)
    sheet.save(out)
    print(f"saved: {out}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    explicit_zoom = "--zoom" in sys.argv
    zoom = int(sys.argv[sys.argv.index("--zoom") + 1]) if explicit_zoom else None
    online = "--online" in sys.argv

    pos = None
    if len(args) >= 2:
        pos = (float(args[0]), float(args[1]), 12.0, 90.0)
    else:
        pos = live_position()
        if pos is None:
            pos = (43.1769, -71.1018, 12.0, 90.0)
            print("gpsd unavailable — using Concord NH default position")
    lat, lon, speed_mps, track = pos
    if track is None:
        # Normal below walking pace -- gpsd omits `track` when course over
        # ground is meaningless. The view holds heading in that case; a static
        # preview just points north.
        track = 0.0
    if zoom is None:
        # Let the real controller settle at this speed, so the preview shows
        # the zoom the view would actually be at (speed-adaptive bands).
        zc = gpsMap.ZoomController()
        t = 0.0
        for _ in range(300):
            t += 0.1
            zoom = zc.update(speed_mps, now=t)
    print(f"position {lat:.5f} {lon:.5f}, {speed_mps * gpsMap.MPH_PER_MPS:.0f} mph, "
          f"track {track}, zoom z{zoom}, online={online}")

    tiles = gpsMap.TileCache()
    if online:
        tiles.start()
    fonts = {"small": ImageFont.truetype(FONT, 18),
             "tiny": ImageFont.truetype(FONT, 14)}

    if "--states" in sys.argv:
        # No fix needed to check the wording: renders all three GPS states.
        render_states(tiles, (lat, lon, speed_mps, track), fonts,
                      "/tmp/gpsmap-test/gps-states.png")
        if online:
            tiles.stop()
        return

    headings = [0, 90, 180, 270]
    frames = []
    for h in headings:
        frame, info = render_frame(tiles, lat, lon, h, speed_mps, zoom, fonts)
        frames.append((h, frame, info))
        print(f"  heading {h:>3}: tiles {info['tiles_have']}/{info['tiles_want']},"
              f" {info['meters_per_pixel']:.2f} m/px")

    gap = 8
    sheet = Image.new("RGB", (PANEL_W * len(frames) + gap * (len(frames) - 1),
                              PANEL_H + 18), (0, 0, 0))
    d = ImageDraw.Draw(sheet)
    for i, (h, frame, info) in enumerate(frames):
        x = i * (PANEL_W + gap)
        sheet.paste(frame, (x, 18))
        d.text((x + 4, 3), f"heading {h}", fill=(255, 255, 0), font=fonts["tiny"])
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    sheet.save(OUT)
    if online:
        tiles.stop()
    print(f"saved: {OUT}")


if __name__ == "__main__":
    main()
