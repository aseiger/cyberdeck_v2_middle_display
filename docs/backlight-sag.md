# LCD backlight sag under SPI load — diagnosis & fix

**Status (2026-11-27):** fixed in hardware — the backlight runs from **5 V**.
GRAM is back up to 25 MHz (`SPI_FREQ_HZ`), which the old 3.3 V feed could not
hold without visible dimming. The sag table below was measured on the **old
all-3.3 V wiring** and is kept as history; it does not describe the current
build. Re-run `tests/camera_sag_test.py` if the screen ever looks dim while the
bus is busy.

## Symptom

The 2.8" Waveshare LCD (ST7789) looks dimmer during active display and
recovers to full brightness when the display goes quiet. Perceived as the
screen "fluctuating" or being "dimmer than it used to be."

## Ruled out (all tested)

| Suspect | Result |
|---|---|
| Backlight PWM duty | 100% (duty==period on pwmchip0/pwm2) |
| Applet brightness | holding 100 (`journalctl -u lcdstats \| grep "LCD brightness"`) |
| Panel NVCOM/gamma/init sequence | A/B of init @ xfer3/1 MHz vs writebytes/10 MHz → identical brightness |
| CPU load / thermal (delamination) | static frame under 4-core load to 71 °C → no change, no slow recovery; frame spatially uniform (no spots) |
| SPI clock rate being "wrong" | measured SCLK matches requested grid rate |
| White-screen fixes (xfer3, 1 MHz boot frames) | unrelated to brightness |

## Root cause

The module is **all 3.3 V**. The backlight white LEDs have Vf ≈ 3.0–3.2 V,
leaving only ~0.1–0.2 V of headroom on the 3.3 V rail. Every SPI transfer
bursts current (SSI switching at the SCLK rate + panel GRAM-write current),
dipping the shared 3.3 V; with almost no headroom, that dip cuts the LED
current a lot → visible dimming. It recovers as soon as the SPI goes idle.

## Measured sag (tests/camera_sag_test.py) — old 3.3 V backlight feed

Locked-exposure USB microscope on the panel, static mid-gray frame,
idle vs back-to-back full-frame pushes:

| GRAM rate | idle cam | busy cam | sag |
|---|---|---|---|
| 10 MHz | 84.4 | 82.1 | **2.7 %** |
| 20 MHz | 84.5 | 80.1 | 5.2 % |
| 25 MHz | 86.0 | 78.7 | 8.5 % |
| 33 MHz | 87.5 | 80.3 | 8.2 % |
| 50 MHz | 89.1 | 76.9 | **13.7 %** |

Sag depth scales with the clock rate (burst current rises with rate).
The 2026-09-06 bump from 28 → 50 MHz is what made the dimming noticeable.

## Fixes

1. **Done (2026-11-27): backlight on 5 V.** Restores ~1.8 V of headroom, so
   3.3 V-side dips stop mattering. GRAM went from the 10 MHz workaround back to
   25 MHz with it (~123 ms → ~49 ms per full frame, ~8 → ~20 fps worst case).
   Sag at 25 MHz on the new feed has **not** been re-measured — the numbers in
   the table above are pre-mod. Re-run `tests/camera_sag_test.py` at candidate
   rates to see how far this build can actually go (50 MHz is clean on the bus
   itself; see LCD_SPI_DRIVE.md).
2. **Alternative if it comes back: bulk decoupling cap** across the backlight
   supply at the LCD connector, as close to the LED/FET as possible (a few
   hundred µF low-ESR). Stiffens the rail against the burst dips at any rate.
3. **Old software workaround (removed):** `SPI_FREQ_HZ = 10 MHz`, which kept
   sag at ~2.7 % but cost a ~123 ms full frame (~8 fps worst case), leaving the
   fluid/waterfall/map views choppy.

## Re-testing after hardware changes

```
sudo systemctl stop lcdstats.service
.venv/bin/python tests/camera_sag_test.py   # idle vs busy sag at SPI_FREQ_HZ
sudo systemctl start lcdstats.service
```

Needs the USB microscope on `/dev/video0` (unplugged as of 2026-11-27 — only
the Pi's ISP nodes are present). `camera_sag_test.py` also drives the panel
itself, so `lcdstats.service` must be stopped or the two writers interleave.

Camera exposure must be locked before measuring (manual mode, this
microscope: `v4l2-ctl -d /dev/video0 -c auto_exposure=1` then
`-c exposure_time_absolute=<1..500>,gain=0`).
