# LCD backlight sag under SPI load — diagnosis & fix

**Status (2026-11-27):** still worked around in software — GRAM at **10 MHz**.
The backlight **is** now on a 5 V supply, and 25 MHz on that feed still flashed
enough to be reverted the same day. LED-supply headroom was not the whole
story — see [5 V feed: tried, not sufficient](#5-v-feed--tried-2026-11-27-not-sufficient).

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

> Written when the backlight ran off the module's 3.3 V. It now runs from 5 V,
> and the dimming came back at 25 MHz anyway — so the headroom half of this
> theory was incomplete. The burst-current mechanism is still correct; see
> [5 V feed: tried, not sufficient](#5-v-feed--tried-2026-11-27-not-sufficient).

## Measured sag (tests/camera_sag_test.py)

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

## 5 V feed — tried 2026-11-27, not sufficient

The backlight was moved to a 5 V supply (fix 1 below), and `SPI_FREQ_HZ` went
10 → 25 MHz on the strength of it. On the panel that flashed during animation —
**the whole image dimming and pulsing while the bus writes, recovering when it
goes quiet** — and went straight back to 10 MHz.

That symptom is the signature of backlight LED current dipping (the same thing
the 2026-10-11 table measured), **not** FIFO underrun or bus corruption — those
would show white frames or garbage pixels, which were not seen. So the 5 V feed
is in place and the sag still tracks the clock rate: the mechanism is alive.

**No camera numbers for this.** The microscope on `/dev/video0` is unplugged
(only the Pi's ISP nodes are present) and `camera_sag_test.py` drives the panel
itself, so it needs `lcdstats.service` stopped. Treat the above as an
observation, not a measurement.

Two remaining explanations:

- **The 5 V run cannot source the spikes.** A few hundred mm of wire is an
  inductor; without local capacitance at the connector the panel sees every
  burst edge no matter how stiff the supply is at its end. This is the prime
  suspect now that dimming (not corruption) is confirmed.
- **The 5 V may be shared with the Pi.** A Pi 5 loads that rail hard; if the LCD
  and the Pi are on the same 5 V run, SPI bursts and CPU bursts compete.

What is **not** the explanation any more: 3.3 V LED headroom alone. That was the
2026-10-11 theory, and giving the backlight 1.8 V more did not fix it.

Before raising the rate again: microscope plugged in, service stopped, run
`tests/camera_sag_test.py` per candidate rate **on this wiring** — start at
12.5 and 16.7 MHz, the grid steps just below 25 — and fit fix 2 (bulk
capacitance at the connector). Cap first if you would rather fix than measure:
the symptom says the charge reservoir is missing locally, and no amount of
regulator headroom upstream substitutes for it.

## Fixes

1. **Done 2026-11-27, but not sufficient alone: backlight on 5 V.** Supposed to
   restore ~1.8 V of headroom so 3.3 V-side dips stop mattering. The feed is in
   place; 25 MHz still flashed (see above). Never confirmed by camera.
2. **Next, and now the leading candidate: bulk decoupling cap** across the
   backlight supply at the LCD connector, as close to the LED/FET as possible
   (a few hundred µF low-ESR electrolytic + 100 nF ceramic, observing
   polarity). A distant regulator cannot source a fast burst; local charge can.
   If the LCD shares a 5 V run with the Pi, a cap at the connector helps the
   bursts and a dedicated run helps the sustained load — do both if possible.
3. **Current software workaround:** `SPI_FREQ_HZ = 10 MHz`
   (sag ≈ 2.7 %, negligible). Cost: full frame ~123 ms (~8 fps worst case)
   — fluid/waterfall/map views are choppier.

## Re-testing after hardware changes

```
sudo systemctl stop lcdstats.service
.venv/bin/python tests/camera_sag_test.py   # idle vs busy sag at SPI_FREQ_HZ
sudo systemctl start lcdstats.service
```

Requires the USB microscope on `/dev/video0` — unplugged as of 2026-11-27, so
the last measurement in this file predates the 5 V feed.

Camera exposure must be locked before measuring (manual mode, this
microscope: `v4l2-ctl -d /dev/video0 -c auto_exposure=1` then
`-c exposure_time_absolute=<1..500>,gain=0`).
