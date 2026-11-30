#!/usr/bin/env python3
"""Set the GT76's per-key keyboard lighting from Linux.

The keyboard backlight is driven by a SteelSeries USB controller (USB 1038:1122, "KLC"), separate
from the light-bar controller (tools/lightbar.py). The protocol and the effect presets come from
msi-perkeyrgb (https://github.com/Askannz/msi-perkeyrgb, MIT License, Copyright (c) 2018 Askannz):
keyboard_presets.json is its GE63/GE73/GE75 preset file, recorded from MSI's software, unchanged.

Reports (all on the controller's vendor interface, usage page 0xFFC0):
  feature 0x0b  defines one animated effect (color transitions, wave origin and direction)
  feature 0x0e  assigns up to 42 keys of one key region to an effect or a static color
  output  0x09  refresh: the controller starts showing what was sent
Keys are addressed by their USB HID usage ID. The controller can't be read back, so the current
lighting is only known from what was last sent. Settings last until the next power cycle.

Static colors can differ per key: "gradient" fades left to right across the keyboard using each
key's measured position (KEY_POSITIONS). The green LEDs are much brighter than the red ones, so
static colors get a green correction (correct_color) calibrated by eye on this keyboard: without
it, yellow and orange look green-tinged.

Known hardware faults on this machine (see README.md): 15 keys have no working green LED (Esc, `,
F3, F5, 4, T, J, 0, Num Lock, keypad + and 0, left Ctrl, Fn, left Alt, right Ctrl; Alt Gr's is
weak), and 19 others glow faintly green when they should be off.

Needs read/write access to the controller's hidraw node (udev/70-gt76-lighting.rules grants it to
the logged-in user).

Usage:
  keyboard.py preset NAME                  one of the animated effects (see "list")
  keyboard.py color RRGGBB                 one static color on every key
  keyboard.py gradient RRGGBB RRGGBB [...] static colors fading left to right through the colors
  keyboard.py off
  keyboard.py list
"""
import argparse
import fcntl
import glob
import json
import os
import sys
import time

USB_ID = "HID_ID=0003:00001038:00001122"
FEATURE = 524        # feature report size
REPORT = 64          # output report size
PRESETS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keyboard_presets.json")
BASE_PRESET = "default"   # assigns every key; sent first for presets that assign only some keys

# Key regions: region id -> USB HID usage IDs of the keys in it (from msi-perkeyrgb)
REGIONS = {
    0x2A: [*range(4, 40), *range(58, 64)],                                   # letters, digits, F1-F6
    0x0B: [40, 49, 50, 100, 135, 136, 137, 138, 139, 144, 145],             # Enter and nearby keys
    0x18: [*range(41, 49), *range(51, 58), 101, *range(224, 231), 240],     # modifiers, punctuation
    0x24: [*range(64, 100)],                                                # F7-F12, navigation, numpad
}

# Centers of this keyboard's 102 keys (USB HID usage ID -> x, y), measured in pixels on a
# 2000 px wide photo of the GT76 keyboard. Usage IDs the keyboard doesn't have (Home, End, Menu,
# the international keys) are left out and stay dark.
_ROWS = [
    (300, [(41, 95), *zip(range(58, 70), (210, 310, 410, 515, 620, 720, 820, 915, 1015, 1110, 1200, 1290)),
           (70, 1385), (71, 1470), (72, 1555), (73, 1650), (76, 1725), (75, 1800), (78, 1875)]),
    (380, [(53, 120), *zip(range(30, 40), (255, 365, 475, 585, 690, 795, 900, 1005, 1105, 1200)),
           (45, 1300), (46, 1395), (42, 1520), (83, 1665), (84, 1745), (85, 1815), (86, 1890)]),
    (480, [(43, 120), *zip((20, 26, 8, 21, 23, 28, 24, 12, 18, 19), (270, 380, 490, 600, 710, 820, 925, 1025, 1125, 1225)),
           (47, 1325), (48, 1420), (49, 1540), (95, 1680), (96, 1755), (97, 1830), (87, 1910)]),
    (585, [(57, 130), *zip((4, 22, 7, 9, 10, 11, 13, 14, 15), (295, 405, 520, 630, 740, 850, 955, 1060, 1160)),
           (51, 1265), (52, 1360), (40, 1515), (92, 1690), (93, 1765), (94, 1840)]),
    (690, [(225, 150), *zip((29, 27, 6, 25, 5, 17, 16), (350, 460, 575, 690, 800, 905, 1010)),
           (54, 1115), (55, 1220), (56, 1320), (229, 1455), (82, 1595), (89, 1700), (90, 1780), (91, 1860),
           (88, 1940)]),
    (800, [(224, 110), (240, 275), (226, 405), (44, 760), (100, 1105), (230, 1210), (227, 1310), (228, 1410),
           (80, 1510), (81, 1610), (79, 1705), (98, 1790), (99, 1875)]),
]
KEY_POSITIONS = {usage: (x, y) for y, keys in _ROWS for usage, x in keys}

# Green correction: green g (0..255) is sent as min(g, GREEN_TOP * (g / 255) ** GREEN_POWER).
# Full green drops to GREEN_TOP; mid levels drop less, matching the LEDs' nonlinear response
# (half green 128 -> 93). The min() keeps green below about 57 unchanged rather than boosting it.
GREEN_TOP, GREEN_POWER = 140, 0.6

REFRESH = bytes([0x09]) + bytes(REPORT - 1)
ALLOWED_FEATURES = {0x09, 0x0B, 0x0D, 0x0E}   # every report type the presets contain


def hidiocsfeature(n):
    return (3 << 30) | (n << 16) | (ord("H") << 8) | 0x06


def find_device():
    """hidraw node of the controller's vendor interface (usage page 0xFFC0)."""
    for h in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(f"{h}/device/uevent") as f:
                uevent = f.read()
            with open(f"{h}/device/report_descriptor", "rb") as f:
                desc = f.read()
        except OSError:
            continue
        if USB_ID in uevent and desc[:3] == bytes([0x06, 0xC0, 0xFF]):
            return "/dev/" + os.path.basename(h)
    return None


def device_identity(path):
    """sysfs path of the HID device behind a hidraw node; its instance number changes on re-enumeration."""
    return os.path.realpath(f"/sys/class/hidraw/{os.path.basename(path)}/device")


def load_presets():
    """Preset name -> list of reports (bytes), in the order they must be sent."""
    with open(PRESETS_FILE) as f:
        return {name: [bytes.fromhex(r) for r in reports] for name, reports in json.load(f).items()}


PRESETS = load_presets()


def parse_color(s):
    s = s.lstrip("#")
    if len(s) != 6:
        raise argparse.ArgumentTypeError(f"color must be RRGGBB, got {s!r}")
    try:
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise argparse.ArgumentTypeError(f"color must be hex RRGGBB, got {s!r}") from None


def blend(stops, t):
    """Color at position t (0..1) of a linear fade through the stops."""
    if len(stops) == 1:
        return tuple(stops[0])
    pos = t * (len(stops) - 1)
    k = min(int(pos), len(stops) - 2)
    f = pos - k
    return tuple(round(a + (b - a) * f) for a, b in zip(stops[k], stops[k + 1]))


def correct_color(rgb):
    """Color to send so the key shows rgb (see GREEN_TOP)."""
    r, g, b = rgb
    return r, min(g, round(GREEN_TOP * (g / 255) ** GREEN_POWER)), b


def gradient_colors(stops):
    """Usage ID -> color for every key, fading left to right through the stops."""
    xs = [x for x, _ in KEY_POSITIONS.values()]
    lo, hi = min(xs), max(xs)
    return {usage: blend(stops, (x - lo) / (hi - lo)) for usage, (x, _) in KEY_POSITIONS.items()}


def static_reports(colors):
    """0x0e reports giving each key a static color, green-corrected (keys not in colors are off).
    Per key 12 bytes: R, G, B, 6 x 0 (the unused reactive color and duration), mode 1 = static, 0,
    usage ID."""
    reports = []
    for region, keys in REGIONS.items():
        body = bytearray([0x0E, 0x00, region, 0x00])
        for key in keys:
            body += bytes([*correct_color(colors.get(key, (0, 0, 0))), 0, 0, 0, 0, 0, 0, 0x01, 0x00, key])
        body += bytes(FEATURE - 16 - len(body)) + bytes(14) + bytes([0x08, 0x39])
        reports.append(bytes(body))
    return reports


def preset_reports(name):
    """Reports for an effect preset. One that doesn't assign every region (drain) only restyles
    keys already linked to its effect, so the base preset is sent first to link them all."""
    reports = PRESETS[name]
    regions = {r[2] for r in reports if r[0] == 0x0E}
    if regions != set(REGIONS) and name != BASE_PRESET:
        reports = PRESETS[BASE_PRESET] + reports
    return reports


class Keyboard:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR)

    def close(self):
        os.close(self.fd)

    def feature(self, report):
        assert report[0] in ALLOWED_FEATURES
        buf = bytearray(report)
        fcntl.ioctl(self.fd, hidiocsfeature(len(buf)), buf)
        time.sleep(0.01)  # the controller misbehaves if reports come too fast

    def show(self, reports):
        for r in reports:
            self.feature(r)
        os.write(self.fd, REFRESH)
        time.sleep(0.01)


def reports_for(setting):
    """Reports for a saved setting: {"preset": name} (an effect) or {"stops": [[r, g, b], ...]}
    (static colors fading left to right; one stop is one color, black is off)."""
    if "preset" in setting:
        return preset_reports(setting["preset"])
    return static_reports(gradient_colors([tuple(c) for c in setting["stops"]]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("preset").add_argument("name", choices=sorted(PRESETS))
    sub.add_parser("color").add_argument("color", type=parse_color)
    sub.add_parser("gradient").add_argument("colors", type=parse_color, nargs="+")
    sub.add_parser("off")
    sub.add_parser("list")
    a = ap.parse_args(argv)

    if a.cmd == "list":
        print("\n".join(sorted(PRESETS)))
        return
    setting = ({"preset": a.name} if a.cmd == "preset" else
               {"stops": [(0, 0, 0)]} if a.cmd == "off" else
               {"stops": [a.color]} if a.cmd == "color" else {"stops": a.colors})
    path = find_device()
    if not path:
        sys.exit("keyboard lighting controller (USB 1038:1122) not found")
    try:
        kb = Keyboard(path)
    except PermissionError:
        sys.exit(f"no access to {path}; install udev/70-gt76-lighting.rules (install.sh does this) and log in again")
    try:
        kb.show(reports_for(setting))
    finally:
        kb.close()


if __name__ == "__main__":
    main()
