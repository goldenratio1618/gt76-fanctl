#!/usr/bin/env python3
"""GT76 Fan Control: desktop UI for gt76-fanctld (fan curves, CPU clock cap, GPU clock ceiling,
temperatures, light bars, keyboard lighting, Gairos game-port firewall rule).

Runs as the normal user; all hardware changes go through the root service's socket.
"""
import html
import importlib.util
import json
import os
import socket
import sys
import time

from PyQt6.QtCore import QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout,
    QInputDialog, QLabel, QMainWindow, QMessageBox, QPushButton, QRadioButton, QScrollArea, QSlider,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

SOCKET_PATH = os.environ.get("FANCTL_SOCKET", "/run/gt76-fanctl.sock")
CLOCK_MIN_MHZ = 1000
GPU_CLOCK_MIN_MHZ, GPU_CLOCK_MAX_MHZ, GPU_CLOCK_STEP_MHZ = 1100, 2100, 50   # the service's accepted GPU ceilings
PL1_MIN_W, PL1_MAX_W = 30, 250   # the service's accepted PL1 range
TEMP_TARGET_MIN_C, TEMP_TARGET_MAX_C = 60, 94   # the service's accepted temperature targets
BANDS = 7
FACTORY_MODE, DEFAULT_MODE = "factory", "default"   # built-in modes (see fanctld.py)
MODE_LABELS = {FACTORY_MODE: "factory (read-only)", DEFAULT_MODE: "default (applied at boot)"}


def _load_lightbar():
    """tools/lightbar.py: beside this file when installed, under tools/ in the repository."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (f"{here}/lightbar.py", f"{here}/tools/lightbar.py"):
        if os.path.exists(path):
            spec = importlib.util.spec_from_file_location("lightbar", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise ImportError("lightbar.py not found")


lightbar = _load_lightbar()

# Color presets: name, color stops (left to right), light-bar side color. The keyboard uses the
# same names and stops, fading across the keys.
LIGHT_PRESETS = [
    ("Red", ["ff0000"], "ff0000"),
    ("Ember", ["ff1800", "ff7000", "ff1800"], "ff3000"),
    ("Sunset", ["ff4000", "ff0058", "7000ff"], "ff4000"),
    ("Ocean", ["0018ff", "00b0ff", "0018ff"], "0050ff"),
    ("Aurora", ["00ff60", "00c0ff", "8000ff"], "00ff60"),
    ("Synthwave", ["ff00c0", "6000ff", "00e0ff"], "ff00c0"),
    ("Toxic", ["40ff00", "00ff60", "40ff00"], "40ff00"),
    ("Rainbow", ["ff0000", "ff8000", "ffff00", "00ff00", "0080ff", "8000ff"], "ffffff"),
    ("White", ["ffffff"], "ffffff"),
    ("Warm white", ["ff9a40"], "ff9a40"),
    ("Off", ["000000"], "000000"),
]


def hex_rgb(h):
    return [int(h[i:i + 2], 16) for i in (0, 2, 4)]


def css_gradient(stops):
    if len(stops) == 1:
        return f"rgb({','.join(map(str, stops[0]))})"
    parts = ", ".join(f"stop:{i / (len(stops) - 1):.3f} rgb({','.join(map(str, c))})" for i, c in enumerate(stops))
    return f"qlineargradient(x1:0, y1:0, x2:1, y2:0, {parts})"


def preset_button(name, stops, checkable=False):
    """A preset button painted with its colors."""
    b = QPushButton(name)
    b.setMinimumHeight(44)
    b.setCheckable(checkable)
    dark = sum(stops[0]) < 200 and len(stops) == 1
    b.setStyleSheet(f"QPushButton {{ background: {css_gradient(stops)}; color: {'white' if dark else 'black'};"
                    " font-weight: bold; border-radius: 6px; border: 1px solid #555; }"
                    " QPushButton:hover { border: 2px solid palette(highlight); }"
                    " QPushButton:checked { border: 3px solid palette(highlight); }")
    return b


def request(req, timeout=5):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(SOCKET_PATH)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    resp = json.loads(buf)
    if not resp.get("ok"):
        raise ValueError(resp.get("error", "request failed"))
    return resp


class ScrollTab(QScrollArea):
    """A tab page that scrolls vertically on a small screen instead of squeezing its controls
    together, while still asking for its full size."""

    def __init__(self, widget):
        super().__init__()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidget(widget)

    def sizeHint(self):
        return self.widget().sizeHint() + QSize(self.verticalScrollBar().sizeHint().width(), 0)

    def minimumSizeHint(self):
        w = self.widget().minimumSizeHint()
        return QSize(w.width() + self.verticalScrollBar().sizeHint().width(), min(w.height(), 200))


POWER_RESET_RECENT_S = 60   # a charger dropout this recent is shown in red


def clock_time(t):
    """Unix time t as local day and time, e.g. 'Wed 16 Dec 22:35:58'."""
    return time.strftime("%a %d %b %H:%M:%S", time.localtime(t))


def elapsed_text(seconds):
    """A duration in its two largest units, e.g. '42 s', '3 min 05 s', '2 h 10 min', '3 d 4 h'."""
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60:02d} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


def pl1_for_clock(mhz):
    """Sustained power limit to pair with a clock cap: the measured full-AVX draw at that
    clock (about 110 W at 3.8 GHz, scaling with the cube of clock) plus 15 W, so it only
    binds for unusually heavy loads. Rounded to 5 W."""
    watts = 110 * (mhz / 3800) ** 3 + 15
    return int(min(PL1_MAX_W, max(60, 5 * round(watts / 5))))


def band_labels(thresholds):
    t = thresholds
    return [f"<{t[0]}"] + [f"{a}–{b}" for a, b in zip(t, t[1:])] + [f"{t[-1]}+"]


def active_band(temp, thresholds):
    return sum(temp >= t for t in thresholds)


class CurveRow:
    """Seven slider+spinbox columns for one fan."""

    def __init__(self, grid, row, name):
        self.title = QLabel(f"<b>{name}</b>")
        grid.addWidget(self.title, row, 0, 3, 1)
        self.band_labels, self.sliders, self.spins = [], [], []
        for i in range(BANDS):
            lab = QLabel("")
            lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sl = QSlider(Qt.Orientation.Vertical)
            sl.setRange(0, 100)
            sl.setFixedHeight(56)
            sp = QSpinBox()
            sp.setRange(0, 100)
            sp.setSuffix("%")
            sl.valueChanged.connect(sp.setValue)
            sp.valueChanged.connect(sl.setValue)
            grid.addWidget(lab, row, i + 1)
            grid.addWidget(sl, row + 1, i + 1, alignment=Qt.AlignmentFlag.AlignHCenter)
            grid.addWidget(sp, row + 2, i + 1)
            self.band_labels.append(lab)
            self.sliders.append(sl)
            self.spins.append(sp)
        self.all_spin = QSpinBox()
        self.all_spin.setRange(0, 100)
        self.all_spin.setSuffix("%")
        self.all_button = QPushButton("Set all bands")
        self.all_button.clicked.connect(lambda: self.set_values([self.all_spin.value()] * BANDS))
        box = QVBoxLayout()
        box.addStretch()
        box.addWidget(self.all_spin)
        box.addWidget(self.all_button)
        box.addStretch()
        grid.addLayout(box, row, BANDS + 1, 3, 1)

    def values(self):
        return [sp.value() for sp in self.spins]

    def set_values(self, values):
        for sp, v in zip(self.spins, values):
            sp.setValue(v)

    def set_bands(self, thresholds, active):
        for i, (lab, text) in enumerate(zip(self.band_labels, band_labels(thresholds))):
            text = html.escape(f"{text} °C")  # "<50" would otherwise parse as a tag
            lab.setText(f"<b>▶ {text}</b>" if i == active else text)


class LightPreview(QWidget):
    """Draws the 24 front-bar zones between the two side bars, as the controller will show them, and
    under them the red-only rear strip."""

    def __init__(self):
        super().__init__()
        self.front, self.sides, self.brightness = [(0, 0, 0)] * lightbar.FRONT_ZONES, (0, 0, 0), 255
        self.rear = 0
        self.setMinimumHeight(62)

    def set_colors(self, front, sides, brightness, rear):
        self.front, self.sides, self.brightness, self.rear = front, sides, brightness, rear
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        k = self.brightness / 255
        col = lambda c: QColor(*(round(v * k) for v in c))
        w, h = self.width(), self.height()
        side_w, gap = 18, 6
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(30, 30, 30))
        p.drawRoundedRect(QRectF(0, 0, w, h), 6, 6)
        for x in (gap, w - gap - side_w):
            p.setBrush(col(self.sides))
            p.drawRoundedRect(QRectF(x, gap, side_w, h - 2 * gap), 3, 3)
        x0, x1 = 2 * gap + side_w, w - 2 * gap - side_w
        zw = (x1 - x0) / len(self.front)
        for i, c in enumerate(self.front):
            p.setBrush(col(c))
            p.drawRect(QRectF(x0 + i * zw, h / 2 - 11, zw + 0.5, 14))
        p.setBrush(col((self.rear, 0, 0)))
        p.drawRoundedRect(QRectF(x0 + (x1 - x0) * 0.3, h - gap - 6, (x1 - x0) * 0.4, 5), 2, 2)


class LightsTab(QWidget):
    MAX_STOPS = 8

    def __init__(self, window):
        super().__init__()
        self.app_window = window
        self.stops, self.sides, self.name = [[255, 0, 0]], [255, 0, 0], "Custom"
        v = QVBoxLayout(self)

        presets = QGroupBox("Presets")
        g = QGridLayout(presets)
        for i, (name, stops, sides) in enumerate(LIGHT_PRESETS):
            rgb = [hex_rgb(c) for c in stops]
            b = preset_button(name, rgb)
            b.clicked.connect(lambda _, n=name, st=rgb, sd=hex_rgb(sides): self.choose(n, st, sd))
            g.addWidget(b, i // 4, i % 4)
        v.addWidget(presets)

        custom = QGroupBox("Custom")
        c = QVBoxLayout(custom)
        row = QHBoxLayout()
        row.addWidget(QLabel("Front bar, left to right:"))
        self.stop_box = QHBoxLayout()
        row.addLayout(self.stop_box)
        self.add_stop = QPushButton("+")
        self.add_stop.setToolTip("Add a color")
        self.add_stop.clicked.connect(lambda: self.edit_stops(+1))
        self.remove_stop = QPushButton("−")
        self.remove_stop.setToolTip("Remove the last color")
        self.remove_stop.clicked.connect(lambda: self.edit_stops(-1))
        for b in (self.add_stop, self.remove_stop):
            b.setFixedWidth(32)
            row.addWidget(b)
        row.addStretch()
        row.addWidget(QLabel("Side bars:"))
        self.sides_button = QPushButton()
        self.sides_button.setFixedSize(56, 30)
        self.sides_button.clicked.connect(self.pick_sides)
        row.addWidget(self.sides_button)
        c.addLayout(row)
        bright = QHBoxLayout()
        bright.addWidget(QLabel("Brightness:"))
        self.brightness = QSlider(Qt.Orientation.Horizontal)
        self.brightness.setRange(5, 255)
        self.brightness.setValue(255)
        self.bright_label = QLabel()
        self.bright_label.setMinimumWidth(44)
        self.brightness.valueChanged.connect(self.redraw)
        bright.addWidget(self.brightness, 1)
        bright.addWidget(self.bright_label)
        c.addLayout(bright)
        rear = QHBoxLayout()
        rear.addWidget(QLabel("Rear strip (red only):"))
        self.rear = QSlider(Qt.Orientation.Horizontal)
        self.rear.setRange(0, 255)
        self.rear.setValue(255)
        self.rear.valueChanged.connect(self.redraw)
        self.rear_label = QLabel()
        self.rear_label.setMinimumWidth(44)
        rear.addWidget(self.rear, 1)
        rear.addWidget(self.rear_label)
        c.addLayout(rear)
        self.preview = LightPreview()
        c.addWidget(self.preview)
        apply = QPushButton("Apply colors")
        apply.clicked.connect(lambda: self.send())
        c.addWidget(apply, alignment=Qt.AlignmentFlag.AlignRight)
        v.addWidget(custom)

        self.now = QLabel()
        self.now.setWordWrap(True)
        v.addWidget(self.now)
        note = QLabel("Your choice is saved and restored at every boot and after sleep. The colors are not "
                      "written to the controller's own memory, so Windows keeps its own lighting.")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch()
        self.redraw()

    def swatch(self, button, rgb):
        button.setStyleSheet(f"background: rgb({','.join(map(str, rgb))}); border: 1px solid #555; border-radius: 4px;")

    def redraw(self):
        while self.stop_box.count():
            self.stop_box.takeAt(0).widget().deleteLater()
        for i, rgb in enumerate(self.stops):
            b = QPushButton()
            b.setFixedSize(44, 30)
            b.setToolTip("Click to change")
            self.swatch(b, rgb)
            b.clicked.connect(lambda _, i=i: self.pick_stop(i))
            self.stop_box.addWidget(b)
        self.add_stop.setEnabled(len(self.stops) < self.MAX_STOPS)
        self.remove_stop.setEnabled(len(self.stops) > 1)
        self.swatch(self.sides_button, self.sides)
        self.bright_label.setText(f"{round(self.brightness.value() / 255 * 100)} %")
        self.rear_label.setText(f"{round(self.rear.value() / 255 * 100)} %")
        self.preview.set_colors(lightbar.gradient([tuple(c) for c in self.stops]), tuple(self.sides),
                                self.brightness.value(), self.rear.value())

    def pick(self, rgb, title):
        c = QColorDialog.getColor(QColor(*rgb), self, title)
        return [c.red(), c.green(), c.blue()] if c.isValid() else None

    def pick_stop(self, i):
        rgb = self.pick(self.stops[i], f"Front-bar color {i + 1}")
        if rgb:
            self.stops[i], self.name = rgb, "Custom"
            self.redraw()

    def pick_sides(self):
        rgb = self.pick(self.sides, "Side-bar color")
        if rgb:
            self.sides, self.name = rgb, "Custom"
            self.redraw()

    def edit_stops(self, d):
        if d > 0:
            self.stops.append(list(self.stops[-1]))
        else:
            self.stops.pop()
        self.name = "Custom"
        self.redraw()

    def choose(self, name, stops, sides):
        self.name, self.stops, self.sides = name, [list(c) for c in stops], list(sides)
        self.redraw()
        self.send()

    def send(self):
        lights = {"name": self.name, "stops": self.stops, "sides": self.sides,
                  "brightness": self.brightness.value(), "rear": self.rear.value()}
        self.app_window.send({"cmd": "lights", "lights": lights}, f"Light bars set to {self.name}.")

    def load(self, lights):
        if lights:
            self.name, self.stops, self.sides = lights["name"], [list(c) for c in lights["stops"]], list(lights["sides"])
            self.brightness.setValue(lights["brightness"])
            self.rear.setValue(lights["rear"])
            self.redraw()

    def show_status(self, st):
        l = st.get("lights")
        text = f"Now showing: <b>{html.escape(l['name'])}</b>" if l else "Not set yet: pick a preset."
        if st.get("lights_error"):
            text += f"  <span style='color:#c0392b'>{html.escape(st['lights_error'])}</span>"
        self.now.setText(text)


class KeyboardTab(QWidget):
    """Keyboard backlight: MSI's animated effects, static color presets (the light bars' presets,
    fading across the keys), or one color of your choice."""

    def __init__(self, window):
        super().__init__()
        self.app_window = window
        self.color = [0, 170, 255]
        self.effect_buttons = {}
        v = QVBoxLayout(self)

        self.presets_box = QGroupBox("Effects (animated)")
        self.presets_grid = QGridLayout(self.presets_box)
        v.addWidget(self.presets_box)

        colors = QGroupBox("Colors (static, left to right)")
        g = QGridLayout(colors)
        self.color_buttons = {}
        for i, (name, stops, _) in enumerate(LIGHT_PRESETS):
            rgb = [hex_rgb(c) for c in stops]
            b = preset_button(name, rgb, checkable=True)
            b.clicked.connect(lambda _, n=name, st=rgb: self.send({"name": n, "stops": st}))
            g.addWidget(b, i // 4, i % 4)
            self.color_buttons[name] = b
        v.addWidget(colors)

        static = QGroupBox("One color")
        h = QHBoxLayout(static)
        h.addWidget(QLabel("Color:"))
        self.color_button = QPushButton()
        self.color_button.setFixedSize(56, 30)
        self.color_button.setToolTip("Click to change")
        self.color_button.clicked.connect(self.pick_color)
        h.addWidget(self.color_button)
        h.addStretch()
        apply = QPushButton("Apply color")
        apply.clicked.connect(lambda: self.send({"name": "#{:02x}{:02x}{:02x}".format(*self.color),
                                                 "stops": [self.color]}))
        h.addWidget(apply)
        v.addWidget(static)

        self.now = QLabel()
        self.now.setWordWrap(True)
        v.addWidget(self.now)
        note = QLabel("Your choice is saved and restored at every boot and after sleep. Hardware faults: "
                      "15 keys (Esc, F3, F5, T, J, the left Ctrl/Fn/Alt and others) can't show green, so "
                      "yellows look red and greens look dark on them; with the lighting off, 19 other keys "
                      "glow faintly green.")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch()
        self.redraw()

    def redraw(self):
        self.color_button.setStyleSheet(f"background: rgb({','.join(map(str, self.color))}); "
                                        "border: 1px solid #555; border-radius: 4px;")

    def pick_color(self):
        c = QColorDialog.getColor(QColor(*self.color), self, "Keyboard color")
        if c.isValid():
            self.color = [c.red(), c.green(), c.blue()]
            self.redraw()

    def send(self, setting):
        label = setting.get("preset") or setting["name"]
        self.app_window.send({"cmd": "keyboard", "keyboard": setting}, f"Keyboard lighting set to {label}.")

    def load(self, setting):
        if setting and setting.get("name", "").startswith("#"):  # a color picked here
            self.color = list(setting["stops"][0])
            self.redraw()

    def show_status(self, st):
        if not self.effect_buttons:
            for i, name in enumerate(st.get("keyboard_presets", [])):
                b = QPushButton(name.replace("-", " ").capitalize())
                b.setMinimumHeight(44)
                b.setCheckable(True)
                b.clicked.connect(lambda _, n=name: self.send({"preset": n}))
                self.presets_grid.addWidget(b, i // 4, i % 4)
                self.effect_buttons[name] = b
        k = st.get("keyboard") or {}
        for name, b in self.effect_buttons.items():
            b.setChecked(k.get("preset") == name)
        for name, b in self.color_buttons.items():
            b.setChecked("stops" in k and k["name"] == name)
        text = f"Now showing: <b>{html.escape(k['name'])}</b>" if k else "Not set yet: pick an effect or a color."
        if st.get("keyboard_error"):
            text += f"  <span style='color:#c0392b'>{html.escape(st['keyboard_error'])}</span>"
        self.now.setText(text)


class FirewallTab(QWidget):
    """Lets devices on the home network reach the Gairos game server only while a game is on."""

    def __init__(self, window):
        super().__init__()
        self.app_window = window
        self.open = None
        v = QVBoxLayout(self)
        box = QGroupBox("Gairos game server")
        b = QVBoxLayout(box)
        self.state = QLabel("–")
        self.state.setWordWrap(True)
        b.addWidget(self.state)
        self.toggle = QPushButton()
        self.toggle.setMinimumHeight(44)
        self.toggle.clicked.connect(lambda: self.app_window.send(
            {"cmd": "game_port", "open": not self.open},
            "Game connections allowed." if not self.open else "Game connections blocked."))
        b.addWidget(self.toggle)
        v.addWidget(box)
        note = QLabel("The server keeps running either way; this only decides whether other devices can "
                      "reach it. The setting stays through reboots, so block connections again after the "
                      "game. Many public hotspots also hand out 10.0.0.x addresses, so on those networks an "
                      "open port is reachable by strangers.")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch()

    def show_status(self, st):
        g = st.get("game_port") or {}
        self.open = g.get("open")
        where = f"port {g.get('port')} from {g.get('subnet')}"
        if self.open is None:
            self.state.setText(f"<span style='color:#c0392b'>Can't read the firewall rules ({where}).</span>")
        elif self.open:
            self.state.setText(f"<b style='color:#d35400'>Open</b>: devices on the home network can connect "
                               f"({where}).")
        else:
            self.state.setText(f"<b style='color:#27ae60'>Blocked</b>: only this computer can connect ({where}).")
        self.toggle.setEnabled(self.open is not None)
        self.toggle.setText("Block game connections" if self.open else "Allow game connections")


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GT76 Fan Control")
        self.status = None
        self.loaded = False
        root = QWidget()
        outer = QVBoxLayout(root)
        self.setCentralWidget(root)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        fan_tab = QWidget()
        layout = QVBoxLayout(fan_tab)
        self.tabs.addTab(ScrollTab(fan_tab), "Fans && clock")
        self.lights_tab = LightsTab(self)
        self.tabs.addTab(ScrollTab(self.lights_tab), "Lights")
        self.keyboard_tab = KeyboardTab(self)
        self.tabs.addTab(ScrollTab(self.keyboard_tab), "Keyboard")
        self.firewall_tab = FirewallTab(self)
        self.tabs.addTab(ScrollTab(self.firewall_tab), "Firewall")

        # Live readings: one row of "title / value" pairs
        now = QFrame()
        now.setFrameShape(QFrame.Shape.StyledPanel)
        g = QGridLayout(now)
        self.readouts = {}
        big = QFont()
        big.setPointSize(big.pointSize() + 2)
        for col, (key, title) in enumerate([("cpu_temp", "CPU temp"), ("gpu_temp", "GPU temp"),
                                             ("cpu_fan", "CPU fan"), ("gpu_fan", "GPU fan"),
                                             ("clock", "CPU clock"), ("power", "CPU power"),
                                             ("gpu_clock", "GPU clock"), ("gpu_power", "GPU power")]):
            t = QLabel(f"<small>{title}</small>")
            v = QLabel("–")
            v.setFont(big)
            g.addWidget(t, 0, col)
            g.addWidget(v, 1, col)
            self.readouts[key] = v
        g.setVerticalSpacing(0)
        layout.addWidget(now)

        # Modes: built-in factory and default, plus saved ones
        self.modes_box = QGroupBox("Modes")
        m = QGridLayout(self.modes_box)
        self.mode_combo = QComboBox()
        self.mode_combo.currentIndexChanged.connect(self.show_mode)
        m.addWidget(self.mode_combo, 0, 0)
        m.setColumnStretch(0, 1)
        self.mode_buttons = {}
        for col, (key, text, slot) in enumerate([("load", "Load", self.load_mode),
                                                 ("save", "Save current as…", self.save_mode),
                                                 ("delete", "Delete", self.delete_mode)], start=1):
            b = QPushButton(text)
            b.clicked.connect(slot)
            m.addWidget(b, 0, col)
            self.mode_buttons[key] = b
        self.mode_label = QLabel()
        self.mode_label.setWordWrap(True)
        m.addWidget(self.mode_label, 1, 0, 1, 4)
        layout.addWidget(self.modes_box)

        # CPU clock cap, GPU clock ceiling and sustained CPU power limit
        clock = QFrame()
        clock.setFrameShape(QFrame.Shape.StyledPanel)
        h = QGridLayout(clock)
        self.clock_title = QLabel()
        h.addWidget(self.clock_title, 0, 0)
        self.clock_slider = QSlider(Qt.Orientation.Horizontal)
        self.clock_slider.setRange(CLOCK_MIN_MHZ // 100, 53)
        self.clock_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.clock_slider.setTickInterval(5)
        self.clock_label = QLabel()
        self.clock_slider.valueChanged.connect(self.update_clock_label)
        h.addWidget(self.clock_slider, 0, 1)
        h.addWidget(self.clock_label, 0, 2)
        h.addWidget(QLabel("GPU clock ceiling:"), 1, 0)
        self.gpu_clock_slider = QSlider(Qt.Orientation.Horizontal)
        self.gpu_clock_slider.setRange(GPU_CLOCK_MIN_MHZ // GPU_CLOCK_STEP_MHZ, GPU_CLOCK_MAX_MHZ // GPU_CLOCK_STEP_MHZ)
        self.gpu_clock_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.gpu_clock_slider.setTickInterval(200 // GPU_CLOCK_STEP_MHZ)
        self.gpu_clock_slider.setToolTip("Caps the graphics card's clock and with it its power draw (this card "
                                         "accepts no power limit): about 94 W at 1100 MHz, 187 W with no "
                                         "ceiling. All the way right, there is no ceiling.")
        self.gpu_clock_label = QLabel()
        self.gpu_clock_slider.valueChanged.connect(self.update_clock_label)
        h.addWidget(self.gpu_clock_slider, 1, 1)
        h.addWidget(self.gpu_clock_label, 1, 2)
        h.addWidget(QLabel("Max sustained power (PL1):"), 2, 0)
        power = QHBoxLayout()
        self.pl1_spin = QSpinBox()
        self.pl1_spin.setRange(PL1_MIN_W, PL1_MAX_W)
        self.pl1_spin.setSingleStep(5)
        self.pl1_spin.setSuffix(" W")
        self.pl1_spin.setToolTip("CPU package power allowed over the averaging window (PL1). Short bursts "
                                 "may exceed it; a lower limit caps temperature and noise under heavy "
                                 "loads by lowering the clock below the cap.")
        self.pl1_auto = QCheckBox("Auto (from clock)")
        self.pl1_auto.setToolTip("Set PL1 a little above the full-AVX draw measured at the chosen clock, "
                                 "so it only binds for unusually heavy loads.")
        self.pl1_auto.toggled.connect(self.update_clock_label)
        power.addWidget(self.pl1_spin)
        power.addWidget(self.pl1_auto)
        power.addStretch()
        h.addLayout(power, 2, 1)
        self.temp_control = QCheckBox("Temperature control:")
        self.temp_control.setToolTip(
            "Instead of a fixed clock, move the clock cap (all cores) in 0.1 GHz steps to keep the hottest core "
            "near the target: down within seconds when it is too hot, up slowly while the CPU is busy and cooler. "
            "The clock slider above becomes the ceiling. Unticked, the clock is fixed at the slider.")
        self.temp_control.toggled.connect(self.update_clock_label)
        self.temp_target = QSpinBox()
        self.temp_target.setRange(TEMP_TARGET_MIN_C, TEMP_TARGET_MAX_C)
        self.temp_target.setSuffix(" °C")
        self.min_clock = QDoubleSpinBox()
        self.min_clock.setDecimals(1)
        self.min_clock.setSingleStep(0.1)
        self.min_clock.setMinimum(CLOCK_MIN_MHZ / 1000)
        self.min_clock.setSuffix(" GHz")
        self.min_clock.setToolTip("The lowest clock temperature control may choose.")
        temp = QHBoxLayout()
        for w in (QLabel("hold the hottest core at"), self.temp_target, QLabel("with a clock of at least"),
                  self.min_clock):
            temp.addWidget(w)
        temp.addStretch()
        h.addWidget(self.temp_control, 3, 0)
        h.addLayout(temp, 3, 1)
        self.temp_status = QLabel()
        h.addWidget(self.temp_status, 4, 1)
        self.clock_apply = QPushButton("Apply clock && power")
        self.clock_apply.clicked.connect(self.apply_clock)
        h.addWidget(self.clock_apply, 0, 3, 5, 1)
        h.setColumnStretch(1, 1)
        layout.addWidget(clock)

        # Power supply: when the charger last dropped out
        supply = QGroupBox("Power supply")
        s = QHBoxLayout(supply)
        s.addWidget(QLabel("Last power reset:"))
        self.power_reset = QLabel("–")
        self.power_reset.setToolTip("When the charger last went offline and the laptop fell back to its "
                                    "battery. Shown in red for the first minute afterwards.")
        s.addWidget(self.power_reset)
        s.addStretch()
        layout.addWidget(supply)

        # Fan curves
        fans = QGroupBox("Fan curves (fan speed % per temperature band)")
        fans.setToolTip("Fans ramp gradually: about 45 s (CPU) to 90 s (GPU) to reach a new speed. "
                        "If a custom curve lets the CPU reach 95 °C or the GPU 94 °C, the service "
                        "switches the fans back to the factory curve.")
        v = QVBoxLayout(fans)
        modes = QHBoxLayout()
        self.mode_auto = QRadioButton("Auto (factory behaviour, curves ignored)")
        self.mode_adv = QRadioButton("Advanced (follow the curves)")
        self.mode_group = QButtonGroup(self)
        self.mode_group.addButton(self.mode_auto)
        self.mode_group.addButton(self.mode_adv)
        modes.addWidget(self.mode_auto)
        modes.addWidget(self.mode_adv)
        modes.addStretch()
        self.fan_apply = QPushButton("Apply fan settings")
        self.fan_apply.clicked.connect(self.apply_fans)
        modes.addWidget(self.fan_apply)
        v.addLayout(modes)
        grid = QGridLayout()
        grid.setVerticalSpacing(2)
        self.cpu_row = CurveRow(grid, 0, "CPU fan")
        grid.setRowMinimumHeight(3, 8)
        self.gpu_row = CurveRow(grid, 4, "GPU fan")
        v.addLayout(grid)
        layout.addWidget(fans)
        layout.addStretch()

        self.message = QLabel()
        self.message.setWordWrap(True)
        outer.addWidget(self.message)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.refresh()
        self.fit_to_screen()

    def fit_to_screen(self):
        """Open at full size when it fits; otherwise as large as the screen allows (the tabs scroll)."""
        avail = self.screen().availableGeometry()
        hint = self.sizeHint()
        self.resize(min(hint.width(), avail.width()), min(hint.height(), avail.height() - 40))

    # Helpers
    def update_clock_label(self):
        mhz = self.clock_slider.value() * 100
        self.clock_label.setText(f"{mhz / 1000:.1f} GHz")
        gpu_mhz = self.gpu_clock_slider.value() * GPU_CLOCK_STEP_MHZ
        self.gpu_clock_label.setText("no ceiling" if gpu_mhz == GPU_CLOCK_MAX_MHZ else f"{gpu_mhz} MHz")
        self.pl1_spin.setEnabled(not self.pl1_auto.isChecked())
        if self.pl1_auto.isChecked():
            self.pl1_spin.setValue(pl1_for_clock(mhz))
        on = self.temp_control.isChecked()
        self.clock_title.setText("CPU clock ceiling (all cores):" if on else "Max CPU clock (all cores):")
        self.temp_target.setEnabled(on)
        self.min_clock.setEnabled(on)
        self.min_clock.setMaximum(mhz / 1000)  # the floor can't exceed the ceiling

    def show_error(self, text):
        self.message.setText(f"<span style='color:#c0392b'>{text}</span>")

    def load_controls(self, live):
        self.clock_slider.setValue(live["max_clock_mhz"] // 100)
        self.gpu_clock_slider.setValue(live["gpu_max_clock_mhz"] // GPU_CLOCK_STEP_MHZ)
        self.pl1_auto.setChecked(live["pl1_w"] == pl1_for_clock(live["max_clock_mhz"]))
        self.pl1_spin.setValue(live["pl1_w"])
        self.temp_control.setChecked(live["temp_control"])
        self.temp_target.setValue(live["temp_target_c"])
        self.update_clock_label()
        self.min_clock.setValue(live["min_clock_mhz"] / 1000)
        (self.mode_adv if live["fan_mode"] == "advanced" else self.mode_auto).setChecked(True)
        self.cpu_row.set_values(live["cpu_curve"])
        self.gpu_row.set_values(live["gpu_curve"])
        self.loaded_live = dict(live)

    def controls_unedited(self):
        """True if the controls still show the settings last loaded into them."""
        live = self.loaded_live
        return (self.clock_settings() == {k: live[k] for k in self.clock_settings()}
                and self.mode_adv.isChecked() == (live["fan_mode"] == "advanced")
                and self.cpu_row.values() == live["cpu_curve"] and self.gpu_row.values() == live["gpu_curve"])

    def describe(self, s):
        fans = (f"fans: CPU {'/'.join(map(str, s['cpu_curve']))} %, GPU {'/'.join(map(str, s['gpu_curve']))} %"
                if s["fan_mode"] == "advanced" else "fans: auto")
        clock = (f"{s['min_clock_mhz'] / 1000:.1f}–{s['max_clock_mhz'] / 1000:.1f} GHz holding "
                 f"{s['temp_target_c']} °C" if s["temp_control"] else f"{s['max_clock_mhz'] / 1000:.1f} GHz cap")
        gpu = f", GPU up to {s['gpu_max_clock_mhz']} MHz" if s["gpu_max_clock_mhz"] < GPU_CLOCK_MAX_MHZ else ""
        return f"{clock}, PL1 {s['pl1_w']} W{gpu}, {fans}"

    def send(self, req, done=None):
        try:
            self.status = request(req)
        except (OSError, ValueError) as e:
            self.show_error(f"Request failed: {e}")
            return False
        self.load_controls(self.status["live"])
        self.message.setText(done or "")
        self.show_status()
        return True

    def clock_settings(self):
        return {"max_clock_mhz": self.clock_slider.value() * 100,
                "gpu_max_clock_mhz": self.gpu_clock_slider.value() * GPU_CLOCK_STEP_MHZ, "pl1_w": self.pl1_spin.value(),
                "temp_control": self.temp_control.isChecked(), "temp_target_c": self.temp_target.value(),
                "min_clock_mhz": round(self.min_clock.value() * 10) * 100}

    def fan_settings(self):
        return {"fan_mode": "advanced" if self.mode_adv.isChecked() else "auto",
                "cpu_curve": self.cpu_row.values(), "gpu_curve": self.gpu_row.values()}

    # Actions
    def apply_clock(self):
        s = self.clock_settings()
        self.send({"cmd": "apply", "settings": s}, f"Applied: {self.describe(dict(self.status['live'], **s))}."
                  if self.status else "Applied.")

    def apply_fans(self):
        s = self.fan_settings()
        self.send({"cmd": "apply", "settings": s}, f"Fan settings applied ({s['fan_mode']} mode).")

    def selected_mode(self):
        return self.mode_combo.currentData()

    def load_mode(self):
        name = self.selected_mode()
        if name:
            self.send({"cmd": "load_mode", "name": name}, f"Loaded mode “{name}”.")

    def save_mode(self):
        if not self.status:
            return
        modes = self.status["modes"]
        choices = [n for n in modes if n != FACTORY_MODE]
        current = self.selected_mode()
        name, ok = QInputDialog.getItem(
            self, "Save mode", "Save the current settings as mode (pick one to replace, or type a new name):",
            choices, choices.index(current) if current in choices else 0, True)
        name = name.strip()
        if not ok or not name:
            return
        if name.lower() == FACTORY_MODE:
            self.show_error("The factory mode can't be overwritten.")
            return
        # The service saves its live settings, so apply any edits still pending in the controls first.
        pending = {} if self.controls_unedited() else {**self.clock_settings(), **self.fan_settings()}
        if name.lower() == DEFAULT_MODE:
            name = DEFAULT_MODE
            question = f"Apply these at every boot?\n\n{self.describe(dict(self.status['live'], **pending))}"
        else:
            question = f"Replace mode “{name}”?" if name in modes else None
        if question and QMessageBox.question(self, "Save mode", question) != QMessageBox.StandardButton.Yes:
            return
        if pending and not self.send({"cmd": "apply", "settings": pending}):
            return
        if self.send({"cmd": "save_mode", "name": name},
                     f"Applied your edits and saved mode “{name}”." if pending else f"Saved mode “{name}”."):
            self.mode_combo.setCurrentIndex(self.mode_combo.findData(name))

    def delete_mode(self):
        name = self.selected_mode()
        if name and QMessageBox.question(self, "Delete mode", f"Delete mode “{name}”?") \
                == QMessageBox.StandardButton.Yes:
            self.send({"cmd": "delete_mode", "name": name}, f"Deleted mode “{name}”.")

    def show_mode(self, *_):
        if not self.status:
            return
        modes, name = self.status["modes"], self.selected_mode()
        self.mode_buttons["delete"].setEnabled(name not in (FACTORY_MODE, DEFAULT_MODE))
        self.mode_label.setText(f"<small>{self.describe(modes[name])}</small>" if name in modes else "")

    # Refresh
    def refresh(self):
        try:
            self.status = request({"cmd": "status"})
        except (OSError, ValueError) as e:
            self.show_error(f"Can't reach the gt76-fanctld service ({e}). "
                            "Check: systemctl status gt76-fanctld")
            return
        live = self.status["live"]
        if not self.loaded:
            self.load_controls(live)
            self.lights_tab.load(self.status.get("lights"))
            self.keyboard_tab.load(self.status.get("keyboard"))
            self.loaded = True
        elif live != self.loaded_live and self.controls_unedited():
            self.load_controls(live)  # changed elsewhere (another client or a script); follow it
        if self.message.text().startswith("<span"):  # clear a stale error; show_status re-raises live ones
            self.message.clear()
        self.show_status()

    def show_modes(self, st):
        modes = st["modes"]
        if list(modes) != [self.mode_combo.itemData(i) for i in range(self.mode_combo.count())]:
            current = self.selected_mode()
            self.mode_combo.blockSignals(True)
            self.mode_combo.clear()
            for name in modes:
                self.mode_combo.addItem(MODE_LABELS.get(name, name), name)
            self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(current if current in modes
                                                                             else DEFAULT_MODE)))
            self.mode_combo.blockSignals(False)
        active = [n for n, s in modes.items() if s == st["live"]]
        self.modes_box.setTitle(f"Modes (active: {', '.join(active)})" if active
                                else "Modes (active: unsaved settings)")
        self.show_mode()

    def show_power_reset(self, charger):
        last = charger["last_disconnect"]
        if last is None:
            text, recent = f"none since {clock_time(charger['watching_since'])}", False
        else:
            elapsed = max(0, time.time() - last)
            text, recent = f"{clock_time(last)} ({elapsed_text(elapsed)} ago)", elapsed < POWER_RESET_RECENT_S
        self.power_reset.setText(text)
        self.power_reset.setStyleSheet("color: #c0392b; font-weight: bold" if recent else "")

    def show_status(self):
        st, hw = self.status, self.status["hw"]
        r = self.readouts
        if "ec_error" in hw:
            for k in ("cpu_temp", "gpu_temp", "cpu_fan", "gpu_fan"):
                r[k].setText("n/a")
            self.show_error(f"EC unavailable: {hw['ec_error']}")
        else:
            r["cpu_temp"].setText(f"{hw['cpu_temp']} °C")
            r["gpu_temp"].setText(f"{hw['gpu_temp']} °C")
            r["cpu_fan"].setText(f"{hw['cpu_rpm']} rpm ({hw['cpu_level']}%)")
            r["gpu_fan"].setText(f"{hw['gpu_rpm']} rpm ({hw['gpu_level']}%)")
            self.cpu_row.set_bands(hw["cpu_thresholds"], active_band(hw["cpu_temp"], hw["cpu_thresholds"]))
            self.gpu_row.set_bands(hw["gpu_thresholds"], active_band(hw["gpu_temp"], hw["gpu_thresholds"]))
        avg = f"{hw['avg_mhz'] / 1000:.2f}" if hw.get("avg_mhz") else "–"
        r["clock"].setText(f"{avg} / {hw['max_clock_mhz'] / 1000:.1f} GHz")
        r["power"].setText(f"{hw['pkg_w']:.0f} W" if hw.get("pkg_w") is not None else "–")
        r["gpu_clock"].setText(f"{hw['gpu_mhz']} MHz" if hw.get("gpu_mhz") is not None else "–")
        r["gpu_power"].setText(f"{hw['gpu_w']:.0f} W" if hw.get("gpu_w") is not None else "–")
        hottest = f"{hw['hottest_c']:.0f} °C" if hw.get("hottest_c") is not None else "–"
        self.temp_status.setText(
            f"<small>Hottest core {hottest}, clock cap {hw['max_clock_mhz'] / 1000:.1f} GHz: "
            f"{hw['temp_control']}</small>" if hw.get("temp_control")
            else f"<small>Hottest core {hottest}; temperature control off</small>")
        self.show_power_reset(st["charger"])
        self.show_modes(st)
        self.lights_tab.show_status(st)
        self.keyboard_tab.show_status(st)
        self.firewall_tab.show_status(st)
        if st.get("failsafe"):
            self.show_error(st["failsafe"])
        elif st.get("errors"):
            self.show_error("; ".join(st["errors"]))


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("GT76 Fan Control")
    app.setDesktopFileName("gt76-fanctl")
    w = Window()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
