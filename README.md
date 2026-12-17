# gt76-fanctl

Fan-curve, CPU clock-cap and temperature control for the **MSI GT76 Titan DT 10SGS** on Linux
(KDE Plasma), working **with Secure Boot enabled**. It's an unofficial community tool, not
affiliated with MSI.

![screenshot](docs/screenshot.png)

- **Fan curves**: set the CPU and GPU fan speed for each of the EC's seven temperature bands,
  like MSI's Windows "Advanced" fan mode.
- **Clock cap**: one slider (0.1 GHz steps) caps every core's maximum clock, so clock speed stays
  fixed regardless of how many cores are busy.
- **Temperature control** (on or off per mode): instead of a fixed cap, the service moves the cap
  in 0.1 GHz steps to keep the hottest core near a target temperature, between a floor you set
  and the slider (which becomes the ceiling). See [Temperature control](#temperature-control).
- **GPU clock ceiling**: a second slider (1100 to 2100 MHz in 50 MHz steps) caps the graphics
  card's clock, and with it its power draw. All the way right there is no ceiling.
- **Power limit**: set the sustained package power limit (PL1) separately, or tick **Auto** to set
  it a little above the full-AVX draw measured at the chosen clock, so it binds only for
  unusually heavy loads. A lower PL1 caps temperature and noise under heavy vector loads while
  lighter work still runs at the full clock.
- **Live readings**: CPU and GPU temperature, fan RPM and fan level, average clock, CPU package power and GPU power (read through NVIDIA's NVML library, about 2.5 ms per reading while the app is open).
- **Last power reset**: when the charger last went offline and the laptop fell back to its
  battery, with the time since, in red for the first minute. The service records it from the
  kernel's power-supply events (also while the app is closed) in `/etc/gt76-fanctl/charger.json`.
- **Modes**: load, save and delete named settings (e.g. a quieter "travel" mode) from the **Modes**
  row, which also shows which mode is active. Two are built in: **factory** (read-only) and
  **default**, which is applied at every boot (save over it to change the boot settings). Saved
  modes are kept in `/etc/gt76-fanctl/modes.json`, the default in `/etc/gt76-fanctl/defaults.json`.
- **Lighting**: colors for the light bars, and animated effects or static color presets for the
  per-key keyboard backlight, restored at every boot and after sleep. The keyboard backlight
  turns off while the lid is closed.
- **Firewall**: one button allows or blocks devices on the home network (`10.0.0.0/24`) reaching
  the Gairos game server on TCP port 3000, so the server can keep running while the port stays
  closed between games. The service adds or deletes that single ufw rule (it can't change any
  other firewall rule); ufw keeps it through reboots.
- Fits small screens: on a short display the tabs scroll instead of squeezing their controls.

> **Only for this exact hardware.** The service refuses to write to the embedded controller (EC)
> unless the EC firmware is `17H3EMS1.102` and the fan-curve tables are where expected. Writing
> to the EC of other models can misbehave until the EC is reset by a full power-off.

## How it works

| Part | Runs as | Does |
|---|---|---|
| `fanctld.py` (systemd `gt76-fanctld`) | root | Owns all hardware writes; validates requests; applies your defaults at boot; re-applies settings every 2 s if anything drifts (EC reset, resume from sleep); temperature control of the clock cap; thermal failsafe |
| `fanctl_gui.py` (PyQt6) | you | Talks to the service over `/run/gt76-fanctl.sock` (mode 0660, your group) |

**Thermal failsafe:** if a custom curve lets the CPU reach 95 °C or the GPU 94 °C for about 6 s,
the service switches the fans back to the factory curve until you apply new settings. The GPU
threshold sits above NVIDIA's 87 °C boost target, which a fan-capped GPU will hover near, so normal
overshoot doesn't trip it. The CPU's own throttle (about 97 °C), the GPU's own slowdown (97 °C) and
both chips' shutdown protection work independently of this.

### Hardware details discovered for this model

| What | Where |
|---|---|
| CPU / GPU temperature | EC `0x68` / `0x80` (°C) |
| CPU fan curve: 6 thresholds, 7 speeds | EC `0x6A–0x6F` (50/61/68/75/80/90 °C), `0x72–0x78` (%) |
| GPU fan curve: 6 thresholds, 7 speeds | EC `0x82–0x87` (50/61/69/74/80/88 °C), `0x8A–0x90` (%) |
| Current fan level | EC `0x71` (CPU), `0x89` (GPU) |
| Fan mode | EC `0xF4`: `0x0C` auto (EC ignores the speed tables), `0x8C` advanced (EC follows them) |
| Fan tachometers | EC `0xCC–0xCD` (CPU), `0xCA–0xCB` (GPU): 16-bit big-endian period, rpm = 478000 / value |

Fans ramp gradually: about 45 s for the CPU fan and 90 s for the GPU fan. Measured speed by level:

| Level | 20 % | 30 % | 40 % | 50 % | 60 % | 70 % | 80 % | 90 % |
|---|---|---|---|---|---|---|---|---|
| rpm | 1,200 | 1,800 | 2,400 | 3,000 | 3,600 | 4,150 | 4,750 | 5,300 |

Levels between 1 and 20 % behave like 20 %, levels above 90 % behave like 90 %, and 0 % stops the fan.

The full register map, including how MSI Center's Windows settings map to EC registers, is in
[docs/ec-map.md](docs/ec-map.md).

**Every EC read costs two ACPI events.** After each host read of any register, this EC raises
ACPI event GPE 0x13 twice with query 0xD1, a GPU performance notification. Reading the whole
256-byte map (msi-ec's `ec_dump`) twice a second kept about 1,000 events/s and roughly 40 % of a
CPU thread busy in the kernel's `irq/9-acpi`. The service therefore reads only the registers it
needs, one at a time through `ec_get`, and shares recent readings: about 38 events/s with the app
open. Avoid polling `ec_dump` in your own tools.

The CPU (i9-10900K) shares one clock across all cores; package power scales roughly with the
cube of clock (about 100 W at 3.7 GHz up to about 147 W at 4.2 GHz under full AVX2 load).
Keep PL2 well above real draw: a PL2 near actual draw is enforced every 2.4 ms and makes the clock
oscillate. Ubuntu's `thermald` can silently reset PL1, so masking it is recommended
(`sudo systemctl mask --now thermald`); the CPU still protects itself thermally.

## Temperature control

A fixed clock cap or power limit doesn't hold the hottest core at a temperature: with half the
cores busy the cores in use run much hotter than the idle ones, and under full load this
machine's cores spread over about 13 °C at the same clock. With **Temperature control** ticked,
the service instead adjusts the clock cap (all cores share one clock) to keep the hottest
on-die sensor near the target. Unticked, the slider is a fixed cap as before. It is saved per
mode; modes saved before it existed load with it on (85 °C, floor 3.0 GHz), and the read-only
factory mode has it off.

Every 0.5 s it reads coretemp's "Package id 0" (the hottest of the on-die sensors; reading it
costs no EC access), averages the last 2 s, and:

| Hottest-core temperature (2 s average) | Clock cap |
|---|---|
| above target + 1 °C | down 0.1 GHz per 2 °C over the target (at most 0.5 GHz), then waits 2 s to see the effect |
| one reading 8 °C or more above target | down 0.5 GHz at once (at most once a second) |
| target − 4 °C to target + 1 °C | held |
| below target − 4 °C for 15 s while the CPU draws at least 40 W | up 0.1 GHz, and again every 15 s |
| below target − 4 °C with a light load | held |

The 5 °C hold band is wider than one 0.1 GHz step under full load (about 4.5 °C in the
post-repaste sweep), so the cap settles on one step instead of hunting. It steps down within
seconds because the die heats within about a second, and up slowly because the heatsink and fans
take minutes. Because it doesn't rise at idle, the next load starts at the clock the last one
settled at. The cap stays between the floor and the slider; the PL1 limit (including **Auto**,
which follows the slider), the 95 °C failsafe and the CPU's own throttle work as before.

The fan curve follows the same temperature, so at a steady load the fan sits at the curve's level
for the target band: a quieter curve trades clock for silence. Keep the target away from the band
edges (50/61/68/75/80/90 °C) so the fan doesn't switch between two levels. After a load starts,
expect the clock to dip and recover over a minute or two while the fans speed up. The app shows
the hottest-core temperature, the cap it chose and what it is doing (holding, lowering, raising,
at floor, at ceiling). `tools/clock_sweep.py` turns it off while it tests fixed clocks.

## Light bars

The front, side and rear light bars are on a SteelSeries USB lighting controller (USB `1038:1130`),
not the EC. It speaks the protocol documented for the MSI GE66 Raider
([Negraldi/ge66-lighting](https://github.com/Negraldi/ge66-lighting)). On this machine the front bar
is zones 0–23, left to right, the red-only rear strip is zone 24 (it ignores green and blue), and
both side bars share zone 25. Zones 26–34 are accepted but light nothing.

The app's **Lights** tab has presets, a custom gradient editor and a **Rear strip** slider for the
rear strip's red level (0 % turns it off; it stays as set when you switch presets). The service saves the choice to
`/etc/gt76-fanctl/lights.json` and re-sends it at boot, when the controller reappears, and for
about 10 s after every resume: the controller loses its colors during sleep without disconnecting.

For scripts, `tools/lightbar.py` sets the bars directly (until the next sleep). `install.sh` adds a
udev rule giving the logged-in user access, so no root is needed:

```bash
python3 tools/lightbar.py color 00aaff                       # one color everywhere
python3 tools/lightbar.py gradient ff0000 00ff00 0000ff --sides ffffff --brightness 128
python3 tools/lightbar.py off
python3 tools/lightbar.py color 00ff00 --rear 0                # green bars, rear strip off
```

Colors are live only. The tool never sends the controller's save-to-flash or reset commands, so a
full power-off returns the bars to whatever was last saved from Windows.

## Keyboard lighting

The per-key keyboard backlight is a second SteelSeries controller (USB `1038:1122`). The protocol
and the eight effect presets (`tools/keyboard_presets.json`, recorded from MSI's software for the
GE63/GE73/GE75) come from [msi-perkeyrgb](https://github.com/Askannz/msi-perkeyrgb)
(MIT License, Copyright (c) 2018 Askannz); its GE75 key layout matches this keyboard.

The app's **Keyboard** tab picks an animated effect, a static color preset (the light bars' presets,
fading left to right across the keys by each key's measured position), or one color of your choice. Static colors are green-corrected (the green LEDs outshine the red ones; the
curve in `tools/keyboard.py` was calibrated by eye so yellows and oranges look right). The service saves the choice
to `/etc/gt76-fanctl/keyboard.json` and re-sends it at boot, when the controller reappears, and after
every resume. The controller can't be read back, so the app shows what was last sent.

While the lid is closed (e.g. running on an external monitor) the service turns the keyboard
backlight off, and it restores the saved choice when the lid opens, within about 2 s either way. It
reads the lid from the kernel's "Lid Switch" input device. The light bars stay on. If no keyboard
lighting was ever chosen, the service leaves the controller alone.

For scripts (same udev rule as the light bars, until the next power cycle):

```bash
python3 tools/keyboard.py preset chakra     # aqua, chakra, default, disco, drain, freeway, rainbow-split, roulette
python3 tools/keyboard.py color 00aaff
python3 tools/keyboard.py gradient ff0000 ffff00 00ff00 0080ff   # static, left to right
python3 tools/keyboard.py off
```

**Hardware faults on this machine's keyboard** (checked with solid green, red and off):

- **No green** on 15 keys: Esc, `` ` ``, F3, F5, 4, T, J, 0, Num Lock, keypad + and 0, left Ctrl,
  Fn, left Alt and right Ctrl; Alt Gr's green is weak. These keys show only the red and blue part
  of a color: yellow and orange look red, green looks dark, cyan looks blue, white looks magenta.
- **Green that never turns off** on 19 keys in a column pattern (3, Q, A, 6, Y, H, N, …): with the
  lighting off or very dim they glow faintly green.

## Requirements

1. **EC access under Secure Boot: the msi-ec driver in debug mode, signed.** Kernel lockdown
   blocks `ec_sys` writes, but a signed `msi-ec` module may write the EC. Ubuntu's built-in
   msi-ec doesn't support this EC firmware and has no debug option, so build the upstream
   [BeardOverflow/msi-ec](https://github.com/BeardOverflow/msi-ec) with DKMS (DKMS signs it with
   your machine's MOK key):
   ```bash
   sudo apt install dkms
   git clone --depth 1 https://github.com/BeardOverflow/msi-ec.git && cd msi-ec
   VER=$(sed -n 's/^VERSION := //p' Makefile.vars)
   sudo mkdir -p /usr/src/msi-ec-$VER
   sudo cp dkms.conf Makefile Makefile.vars msi-ec.c ec_memory_configuration.h /usr/src/msi-ec-$VER/
   sudo sed -i "s/@VERSION@/$VER/" /usr/src/msi-ec-$VER/dkms.conf
   sudo dkms install msi-ec/$VER
   ```
   If the MOK key isn't enrolled yet (`mokutil --test-key /var/lib/shim-signed/mok/MOK.der`):
   run `sudo mokutil --import /var/lib/shim-signed/mok/MOK.der`, set a one-time password,
   reboot, and choose **Enroll MOK** on the blue screen. `install.sh` configures the
   `debug=1` option and loads the module at boot.
2. Python 3 with PyQt6 (`sudo apt install python3-pyqt6`), KDE Plasma 6 for taskbar pinning.

## Install

```bash
./install.sh            # asks for your password once; pins "GT76 Fan Control" to the taskbar
./install.sh --no-pin   # same, without touching the taskbar
```

## Uninstall

```bash
./uninstall.sh          # restores factory settings, removes the service and app
```

## Finding a quiet configuration

1. In **Advanced** mode, use **Set all bands** to pin a fan at one speed and listen; repeat to find
   the loudest acceptable speed. (In testing, fans became noticeable around 2,400 rpm over an idle of
   about 1,200 rpm.)
2. Keep that curve and find the highest clock where temperatures settle below about 90 °C.
   `tools/clock_sweep.py` automates this through the service (no root needed): for each clock
   it cools the CPU, runs 2 minutes of full all-core load with power limits off, records
   temperatures, fan speed, power and throughput, stops at the first clock that throttles or
   trips the failsafe, and restores your settings:
   ```bash
   python3 tools/clock_sweep.py sweep.json 3800 3900 4000 4100 4200
   ```
   With the CPU fan capped at 65 % (about 3,900 rpm), this machine reached 76 / 83 / 87 / 92 °C
   at 3.8 / 3.9 / 4.0 / 4.1 GHz after 2 minutes, and throttled at 4.2 GHz. After a repaste
   (`results/post-repaste/`), 5-minute runs settled at 76 / 81 / 84 / 89 / 93 °C at
   3.8–4.2 GHz with no throttling. `tools/compare_sweeps.py` charts two sweeps side by side.
3. Save it as a mode (**Save current as…**); pick **default** to apply it at every boot.

## GPU clock ceiling

This card refuses a power limit (`nvidia-smi -pl`: "not supported"), but it accepts a ceiling on
its graphics clock, which caps its power. The service sets it through NVML's locked clock range
(what `nvidia-smi -lgc` sets) and it is saved per mode like the other settings. NVML can't report
the range in force, so the service sends it at start, when it changes, after a resume from sleep
and whenever NVML had to be re-initialized; a range set by hand with `nvidia-smi` goes unnoticed
until then.

Measured at 100 % utilisation with `tools/gpu_stress.py --dtype fp32` while moving the slider
(`results/gpu-clock-ceiling/sweep.json`); idle with four displays attached the card draws about
42 W:

| Ceiling | Clock reached | GPU power | Throughput |
|---|---|---|---|
| 1100 MHz or lower | about 1090 MHz | 94 W | 6.0 TFLOP/s |
| 1200 MHz | 1200 MHz | 103 W | 6.4 TFLOP/s |
| 1300 MHz | 1290 MHz | 123 W | 7.2 TFLOP/s |
| 1500 MHz | 1500 MHz | 156 W | 8.2 TFLOP/s |
| 1700 MHz or higher, or none | about 1685 MHz | 187 W | 9.2 TFLOP/s |

Ceilings below 1100 MHz change nothing further, so the setting starts there. Under this load
the card reaches its power limit near 1685 MHz; a lighter load can clock higher, which is why
the top of the range (no ceiling) stays at the card's 2100 MHz maximum. To repeat the
measurement, start a long `tools/gpu_stress.py` run, move the slider, and read the per-ceiling
lines it prints at the end.

## GPU heat-soak test

`tools/gpu_stress.py` waits for the GPU to cool to 50 °C, then runs back-to-back fp16 matrix
multiplies for 5 minutes. It records GPU temperature, clock, power, NVIDIA's slowdown reasons,
fan speed and throughput every second, and summarizes the last 60 s. It leaves fan settings
alone, so compare runs made with the same fan curve. It needs a Python with CUDA PyTorch:

```bash
/path/to/venv/bin/python tools/gpu_stress.py gpu.json            # --seconds, --dtype fp32, --size
```

## Before/after comparisons (e.g. a repaste)

`results/pre-repaste/` holds this machine's baseline: the CPU clock sweep (plot with
`tools/plot_clock_sweep.py`) with the CPU fan capped at 65 %, and a 5-minute GPU run with both
fans capped at 65 % (exact curves are in each JSON file). Rerun both tools with the same fan settings and compare the temperatures; under a GPU load the GPU
gives up clock rather than getting hotter, so compare its sustained clock and TFLOP/s too.

## Tests

```bash
python3 -m unittest discover -s tests   # fake /sys tree + in-memory EC; no hardware touched
```

## License

MIT
