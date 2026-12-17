#!/usr/bin/env python3
"""gt76-fanctld: root service owning the fan curves, CPU clock cap, CPU power limits and GPU
clock ceiling of an MSI GT76 Titan DT 10SGS (EC firmware 17H3EMS1.102).

Clients (the GUI) talk to it over a Unix socket, one JSON object per line:
  {"cmd": "status"}
  {"cmd": "apply", "settings": {...partial settings...}}
  {"cmd": "load_mode", "name": "travel"}
  {"cmd": "save_mode", "name": "travel"}     (saves the live settings under a name)
  {"cmd": "delete_mode", "name": "travel"}
Every reply carries the status, including "charger": when the charger last went offline.
Two modes are built in: "factory" (read-only) and "default" (applied at every boot; saving
over it changes the boot settings; it can't be deleted).
  {"cmd": "lights", "lights": {"name", "stops", "sides", "brightness", "rear"}}   (saved; null = leave alone;
      rear is the rear strip's red level 0-255, default 255)
  {"cmd": "keyboard", "keyboard": {"preset": name} or {"name", "stops"}}   (saved; null = leave alone)
  {"cmd": "game_port", "open": true|false}   (ufw rule letting the home subnet reach the Gairos server)
Every hardware write is validated here. A background loop re-applies the requested
settings if anything drifts (EC reset, resume from sleep, other tools), and reverts the
fans to the factory curve if temperatures get dangerous while a custom curve is active.

Temperature control (per mode, "temp_control"): instead of holding the clock cap at
max_clock_mhz, a second loop moves it in 100 MHz steps between min_clock_mhz and
max_clock_mhz to keep the hottest on-die sensor near temp_target_c. Switched off, the cap
is simply max_clock_mhz.

EC access goes through the msi-ec driver's debug interface
(/sys/devices/platform/msi-ec/debug), which works under Secure Boot when msi-ec is a
signed module loaded with debug=1.

This EC raises two ACPI events (GPE 0x13, query 0xD1: a GPU performance notification) after
EVERY host read, each costing the kernel an EC query and an ACPI method call. Reading the
whole 256-byte map twice a second kept ~1,000 events/s and ~40% of a CPU thread busy, so
the service reads single registers, only the ones it needs, and shares recent readings.

The light bars and the keyboard backlight are two SteelSeries USB controllers (see
tools/lightbar.py and tools/keyboard.py). The light bars lose their colors during sleep without
re-enumerating, so the service re-sends each saved setting at boot, whenever its controller
reappears, and for a few passes after each resume (detected as a jump between CLOCK_BOOTTIME,
which counts sleep, and CLOCK_MONOTONIC, which doesn't). While the lid is closed the keyboard
backlight is turned off, and the saved setting is restored when it opens.
"""
import copy
import ctypes
import fcntl
import glob
import grp
import importlib.util
import json
import logging
import math
import os
import socket
import socketserver
import subprocess
import threading
import time

SYSROOT = os.environ.get("FANCTL_SYSROOT", "")  # tests point this at a fake /sys tree
SOCKET_PATH = os.environ.get("FANCTL_SOCKET", "/run/gt76-fanctl.sock")
STATE_DIR = os.environ.get("FANCTL_STATE_DIR", "/etc/gt76-fanctl")
SOCKET_GROUP = os.environ.get("FANCTL_GROUP", "")
ENFORCE_INTERVAL = 2.0
PKG_POWER_INTERVAL = 0.5   # s; shortest interval CPU package power is averaged over

MSI_EC = SYSROOT + "/sys/devices/platform/msi-ec/debug"
CPU_DIR = SYSROOT + "/sys/devices/system/cpu"
RAPL = SYSROOT + "/sys/class/powercap/intel-rapl:0"
HWMON = SYSROOT + "/sys/class/hwmon"
NVML_LIB = os.environ.get("FANCTL_NVML_LIB", "libnvidia-ml.so.1")  # "" disables GPU access (tests)

# --- EC layout (verified on 17H3EMS1.102) -------------------------------------------
EC_FW_ADDR, EC_FW = 0xA0, b"17H3EMS1.102"
CPU_TEMP, GPU_TEMP = 0x68, 0x80            # degrees C
CPU_LEVEL, GPU_LEVEL = 0x71, 0x89          # current fan-curve target, percent
CPU_THRESH, GPU_THRESH = 0x6A, 0x82        # 6 band boundaries each, degrees C
CPU_CURVE, GPU_CURVE = 0x72, 0x8A          # 7 band speeds each, percent
EXPECTED_CPU_THRESH = [50, 61, 68, 75, 80, 90]
EXPECTED_GPU_THRESH = [50, 61, 69, 74, 80, 88]
FAN_MODE = 0xF4                            # EC follows the curves only in advanced mode
FAN_MODES = {"auto": 0x0C, "advanced": 0x8C}
CPU_TACH, GPU_TACH = 0xCC, 0xCA            # 16-bit big-endian tach period
RPM_CONST = 478000                         # rpm = RPM_CONST / period

# Registers read for each purpose (every read costs two ACPI events; see the module docstring)
EC_GUARD_REGS = [*range(EC_FW_ADDR, EC_FW_ADDR + 12), *range(CPU_THRESH, CPU_THRESH + 6),
                 *range(GPU_THRESH, GPU_THRESH + 6)]                       # before any write
EC_STATE_REGS = [*range(CPU_CURVE, CPU_CURVE + 7), *range(GPU_CURVE, GPU_CURVE + 7), FAN_MODE]
EC_LIVE_REGS = [CPU_TEMP, GPU_TEMP, CPU_LEVEL, GPU_LEVEL, FAN_MODE,
                CPU_TACH, CPU_TACH + 1, GPU_TACH, GPU_TACH + 1]
LIVE_MAX_AGE = 0.9                         # seconds a live reading is shared between callers

# --- Settings ----------------------------------------------------------------------
# Temperature control. temp_target_c sits mid fan band (80-90 C) so the fan doesn't toggle
# between two levels while the clock is held at the target.
TEMP_CONTROL_ON = {"temp_control": True, "temp_target_c": 85, "min_clock_mhz": 3000}
# GPU clock ceiling (gpu_max_clock_mhz). GPU_CLOCK_MAX_MHZ is this RTX 2080 Super's highest
# graphics clock (nvidia-smi's clocks.max.graphics) and means "no ceiling". Under load the clock
# doesn't go below about 1090 MHz whatever the ceiling, so GPU_CLOCK_MIN_MHZ is the lowest
# ceiling that still has an effect. GPU_LOCK_LOW_MHZ is the low end of the clock range the
# ceiling is set as, low enough to leave the idle clock alone.
GPU_CLOCK_MIN_MHZ, GPU_CLOCK_MAX_MHZ, GPU_CLOCK_STEP_MHZ = 1100, 2100, 50
GPU_LOCK_LOW_MHZ = 300
# Values read from this machine before any changes were made (fixed clock cap).
FACTORY = {
    "max_clock_mhz": 5300,
    "gpu_max_clock_mhz": GPU_CLOCK_MAX_MHZ,
    "pl1_w": 170, "pl1_window_s": 56, "pl2_w": 300,
    "fan_mode": "auto",
    "cpu_curve": [20, 40, 50, 60, 70, 80, 100],
    "gpu_curve": [20, 30, 45, 60, 70, 80, 100],
    **TEMP_CONTROL_ON, "temp_control": False,
}
# Starting defaults: 3.9 GHz ceiling, PL1 a little above the ~119 W full AVX load draws
# there (a noise safety net that normally never binds), PL2 far above real draw
# (a PL2 near actual draw makes the clock oscillate), factory fan curve, temperature control.
INITIAL_DEFAULTS = dict(FACTORY, max_clock_mhz=3900, pl1_w=135, pl1_window_s=10, **TEMP_CONTROL_ON)
# Settings added after modes could first be saved, with the values a mode saved before then
# loads with: temperature control on, no GPU clock ceiling. (defaults.json gets the same
# values through INITIAL_DEFAULTS.)
ADDED_SETTINGS = {**TEMP_CONTROL_ON, "gpu_max_clock_mhz": GPU_CLOCK_MAX_MHZ}
TEMP_TARGET_MIN_C, TEMP_TARGET_MAX_C = 60, 94   # below the 95 C thermal failsafe

# How temperature control moves the cap. The sensor is coretemp's "Package id 0", the hottest
# of the on-die sensors, averaged over TEMP_WINDOW_S (single readings jump several degrees).
# Under full load each 100 MHz costs about 4.5 C (post-repaste sweep), so the hold band
# (target - HOLD_BELOW_C .. target + HOLD_ABOVE_C) always contains a step and the cap settles
# instead of hunting. It steps down fast, since the die heats within about a second, and up
# slowly, since the heatsink and fans take minutes. It raises the cap only while the CPU is
# loaded (at idle the temperature says nothing about the clock), so after a pause the next
# load starts at the clock the last one settled at.
GOVERN_INTERVAL = 0.5          # s between decisions
TEMP_WINDOW_S = 2.0            # s of readings averaged
HOLD_ABOVE_C, HOLD_BELOW_C = 1, 4
DOWN_WAIT_S = 2.0              # after a step down, wait this long (one window) before the next
DOWN_C_PER_STEP = 2            # one 100 MHz step down per 2 C above target ...
MAX_DOWN_MHZ = 500             # ... up to this much at once
UP_WAIT_S = 15.0               # continuous time below the band (and loaded) per 100 MHz up
LOADED_W = 40                  # package power above which the CPU counts as loaded
SPIKE_C, SPIKE_WAIT_S = 8, 1.0  # one reading this far above target drops MAX_DOWN_MHZ at once
HOTTEST_LABEL = "Package id 0"
FACTORY_MODE, DEFAULT_MODE = "factory", "default"   # built-in mode names

# GPU threshold sits above NVIDIA's 87 C boost target (which a capped GPU fan will hold the
# GPU near) so normal overshoot doesn't trip it, and below the GPU's own 97 C slowdown.
FAILSAFE_CPU_C, FAILSAFE_GPU_C, FAILSAFE_SAMPLES = 95, 94, 3

log = logging.getLogger("gt76-fanctld")


def _load_tool(name):
    """tools/<name>.py: beside this file when installed, under tools/ in the repository."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (f"{here}/{name}.py", f"{here}/tools/{name}.py"):
        if os.path.exists(path):
            spec = importlib.util.spec_from_file_location(name, path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


lightbar = _load_tool("lightbar")
keyboard = _load_tool("keyboard")
RESUME_PASSES = 5   # enforcement passes (2 s apart) that re-send the lighting after a resume


# --- Low-level I/O -------------------------------------------------------------------
def read_text(path):
    with open(path) as f:
        return f.read().strip()


def read_int(path):
    try:
        return int(read_text(path))
    except (OSError, ValueError):
        return None


def write_text(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def cpu_dirs():
    return sorted((d for d in os.listdir(CPU_DIR) if d.startswith("cpu") and d[3:].isdigit()),
                  key=lambda d: int(d[3:]))


def write_clock_cap(mhz):
    for cpu in cpu_dirs():
        path = f"{CPU_DIR}/{cpu}/cpufreq/scaling_max_freq"
        if os.path.exists(path):
            write_text(path, mhz * 1000)


def hottest_sensor():
    """coretemp's temp*_input for the hottest on-die sensor, or None."""
    for d in sorted(glob.glob(f"{HWMON}/hwmon*")):
        try:
            if read_text(f"{d}/name") != "coretemp":
                continue
            for label in glob.glob(f"{d}/temp*_label"):
                if read_text(label) == HOTTEST_LABEL:
                    return label[:-len("_label")] + "_input"
        except OSError:
            continue
    return None


def ec_available():
    if not os.path.isdir(MSI_EC) and not SYSROOT:
        subprocess.run(["modprobe", "msi-ec", "debug=1"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return os.path.isdir(MSI_EC)


_ec_get_lock = threading.Lock()  # msi-ec's ec_get keeps one global address


def ec_get(addr):
    """Read one EC register through msi-ec's ec_get (select the address, then read it)."""
    with _ec_get_lock:
        write_text(f"{MSI_EC}/ec_get", f"{addr:02x}")
        return int(read_text(f"{MSI_EC}/ec_get"), 16)


def read_ec(addrs):
    """Read just the given registers; returns a 256-byte map with only those filled in."""
    ec = bytearray(256)
    for a in addrs:
        ec[a] = ec_get(a)
    return ec


def ec_set(addr, value):
    write_text(f"{MSI_EC}/ec_set", f"{addr:02x}={value:02x}")


def ec_guard(ec):
    """Refuse EC writes unless this is the EC layout this service was written for."""
    if ec[EC_FW_ADDR:EC_FW_ADDR + 12] != EC_FW:
        raise RuntimeError(f"EC firmware {bytes(ec[EC_FW_ADDR:EC_FW_ADDR + 12])!r} is not {EC_FW!r}")
    if list(ec[CPU_THRESH:CPU_THRESH + 6]) != EXPECTED_CPU_THRESH or \
            list(ec[GPU_THRESH:GPU_THRESH + 6]) != EXPECTED_GPU_THRESH:
        raise RuntimeError("EC fan-curve thresholds are not where expected")


def rpm(ec, addr):
    period = ec[addr] << 8 | ec[addr + 1]
    return RPM_CONST // period if period else 0


def write_json(name, data):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = f"{STATE_DIR}/{name}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, f"{STATE_DIR}/{name}")


# --- USB lighting (light bars, keyboard) ---------------------------------------------
def rgb(c):
    c = [int(v) for v in c]
    if len(c) != 3 or not all(0 <= v <= 255 for v in c):
        raise ValueError("colors must be [r, g, b] with values 0..255")
    return c


def color_stops(stops):
    stops = [rgb(c) for c in stops]
    if not 1 <= len(stops) <= 8:
        raise ValueError("need 1..8 color stops")
    return stops


def validate_lights(l):
    if l is None:
        return None
    stops = color_stops(l["stops"])
    brightness = int(l.get("brightness", 255))
    if not 0 <= brightness <= 255:
        raise ValueError("brightness must be 0..255")
    rear = l.get("rear")
    rear = 255 if rear is None else int(rear)  # settings saved before the rear slider have none
    if not 0 <= rear <= 255:
        raise ValueError("rear must be 0..255")
    return {"name": str(l.get("name", "Custom"))[:40], "stops": stops, "sides": rgb(l["sides"]),
            "brightness": brightness, "rear": rear}


def validate_keyboard(k):
    """{"preset": name} (an animated effect) or {"name", "stops"} (static colors fading left to right)."""
    if k is None:
        return None
    if "preset" in k:
        if keyboard is None or k["preset"] not in keyboard.PRESETS:
            raise ValueError(f"unknown keyboard preset {k['preset']!r}")
        return {"name": k["preset"], "preset": k["preset"]}
    return {"name": str(k.get("name", "Custom"))[:40], "stops": color_stops(k["stops"])}


def show_lights(tool, path, l):
    ctl = tool.Controller(path)
    try:
        ctl.show(tool.gradient([tuple(c) for c in l["stops"]]), tuple(l["sides"]), l["brightness"], l["rear"])
    finally:
        ctl.close()


def show_keyboard(tool, path, k):
    kb = tool.Keyboard(path)
    try:
        kb.show(tool.reports_for(k))
    finally:
        kb.close()


KEYBOARD_OFF = {"name": "Off", "stops": [[0, 0, 0]]}


class UsbLighting:
    """One USB lighting controller. The chosen setting is saved to STATE_DIR/<key>.json and sent
    whenever the controller is new to the service (boot, re-enumeration) or when forced (a new
    choice, a resume, going dark or lit again). While dark, the `off` setting is sent instead.
    None means never set: the controller is left alone."""

    def __init__(self, key, label, tool, validate, show, off=None):
        self.key, self.label, self.tool, self.validate, self.show = key, label, tool, validate, show
        self.off = off
        self.dark = False     # True while `off` replaces the setting (the lid is closed)
        self.lock = threading.Lock()
        self.error = None
        self.sent_to = None   # sysfs identity of the controller last written
        self.setting = self._load()

    def set_dark(self, dark):
        """Show `off` instead of the setting (dark=True), or the setting again; sent on the next apply."""
        with self.lock:
            if dark == self.dark:
                return
            self.dark, self.sent_to = dark, None
            if self.setting is not None:
                log.info("%s %s", self.label, "off (lid closed)" if dark else f"back to {self.setting['name']}")

    def _load(self):
        try:
            with open(f"{STATE_DIR}/{self.key}.json") as f:
                return self.validate(json.load(f))
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError, OSError) as e:
            log.error("ignoring unreadable %s.json: %s", self.key, e)
            return None

    def set(self, setting):
        self.setting = self.validate(setting)
        if self.setting is None:
            try:
                os.remove(f"{STATE_DIR}/{self.key}.json")
            except FileNotFoundError:
                pass
            return
        write_json(f"{self.key}.json", self.setting)
        self.apply(force=True)
        log.info("%s set to %s", self.label, self.setting["name"])

    def apply(self, force=False):
        with self.lock:
            if self.setting is None or self.tool is None:
                return
            path = self.tool.find_device()
            if not path:
                self.error, self.sent_to = f"{self.label} controller not found", None
                return
            ident = self.tool.device_identity(path)
            if ident == self.sent_to and not force:
                return
            try:
                self.show(self.tool, path, self.off if self.dark else self.setting)
                self.sent_to, self.error = ident, None
            except OSError as e:
                self.error, self.sent_to = f"{self.label}: {e}", None
                log.error(self.error)


# --- Lid switch ----------------------------------------------------------------------
INPUT_CLASS = SYSROOT + "/sys/class/input"
DEV_INPUT = SYSROOT + "/dev/input"
EVIOCGSW_8 = (2 << 30) | (8 << 16) | (ord("E") << 8) | 0x1B   # _IOC_READ, 'E', 0x1b: switch states, 8 bytes
SW_LID = 0                                                    # bit in the switch-state bitmap


def lid_closed():
    """True/False from the "Lid Switch" input device, None if there is none or it can't be read.
    EVIOCGSW returns the kernel's cached switch state; reading /proc/acpi/button/lid instead would
    evaluate the ACPI _LID method every pass."""
    for dev in sorted(glob.glob(f"{INPUT_CLASS}/event*")):
        try:
            if read_text(f"{dev}/device/name") != "Lid Switch":
                continue
            fd = os.open(f"{DEV_INPUT}/{os.path.basename(dev)}", os.O_RDONLY | os.O_NONBLOCK)
            try:
                bits = bytearray(8)
                fcntl.ioctl(fd, EVIOCGSW_8, bits)
            finally:
                os.close(fd)
            return bool(bits[0] & 1 << SW_LID)
        except OSError:
            continue
    return None


# --- Firewall: inbound access to the Gairos game server ------------------------------
# Only this one fixed rule can be toggled, so socket clients get no other firewall control.
GAME_PORT, GAME_SUBNET, GAME_RULE_COMMENT = 3000, "10.0.0.0/24", "Gairos tabletop"
UFW = "/usr/sbin/ufw"
UFW_RULES = SYSROOT + "/etc/ufw/user.rules"   # ufw's saved IPv4 rules, one "### tuple ###" line each
GAME_RULE_TUPLE = f"### tuple ### allow tcp {GAME_PORT} 0.0.0.0/0 any {GAME_SUBNET} in"


def game_port_open():
    """True if ufw's saved rules let GAME_SUBNET reach GAME_PORT; None if the rules can't be read.
    Reading the file is cheap enough for every status request (running ufw is not)."""
    try:
        with open(UFW_RULES) as f:
            return any(line.split(" comment=")[0].rstrip() == GAME_RULE_TUPLE for line in f)
    except OSError:
        return None


def set_game_port(want_open):
    if game_port_open() == want_open:
        return
    rule = ["allow", "proto", "tcp", "from", GAME_SUBNET, "to", "any", "port", str(GAME_PORT)]
    args = [*rule, "comment", GAME_RULE_COMMENT] if want_open else ["delete", *rule]
    try:
        r = subprocess.run([UFW, *args], capture_output=True, text=True, timeout=30)
        output = (r.stderr or r.stdout).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        output = str(e)
    if game_port_open() != want_open:
        raise ValueError(f"ufw {' '.join(args)} failed: {output}")
    log.info("game port %d %s to %s", GAME_PORT, "opened" if want_open else "closed", GAME_SUBNET)


# --- GPU ----------------------------------------------------------------------------
class Gpu:
    """The NVIDIA GPU through its management library (NVML), which nvidia-smi also uses: board
    power and graphics clock for the status, and the clock ceiling. NVML stays initialized after
    the first call, so each reading costs about 2.5 ms. Power and clock are read only for status
    requests, i.e. while the app is open. This machine has no integrated GPU, so the NVIDIA GPU
    is always awake and reading it never wakes it.

    The ceiling is NVML's locked clock range (what nvidia-smi -lgc sets). This GPU refuses a
    power limit (nvidia-smi -pl), so the ceiling is the way to cap its power. NVML can't report
    the range in force, so `ceiling` is the one last set here (None: not set since NVML was
    initialized), and a range set behind the service's back goes unnoticed."""
    RETRY_S = 60
    CLOCK_GRAPHICS = 0   # NVML_CLOCK_GRAPHICS

    def __init__(self, lib_name=NVML_LIB):
        self.lib_name = lib_name
        self.lib = self.handle = None
        self.failed_at = None
        self.ceiling = None

    def _init(self):
        lib = ctypes.CDLL(self.lib_name)
        if lib.nvmlInit_v2() != 0:
            raise OSError("nvmlInit failed")
        handle = ctypes.c_void_p()
        if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
            lib.nvmlShutdown()
            raise OSError("no NVIDIA GPU")
        self.lib, self.handle = lib, handle

    def ready(self):
        """True once NVML is initialized; a failed attempt is retried every RETRY_S."""
        if not self.lib_name:
            return False
        if self.lib is None:
            if self.failed_at is not None and time.monotonic() - self.failed_at < self.RETRY_S:
                return False
            try:
                self._init()
            except OSError as e:
                if self.failed_at is None:
                    log.warning("GPU unavailable: %s", e)
                self.failed_at = time.monotonic()
                return False
        return True

    def _reading(self, func, *args):
        """An unsigned NVML reading, or None when unavailable (NVML is then re-initialized later)."""
        if not self.ready():
            return None
        value = ctypes.c_uint()
        if getattr(self.lib, func)(self.handle, *args, ctypes.byref(value)) != 0:
            self.lib.nvmlShutdown()
            self.lib = self.handle = self.ceiling = None
            self.failed_at = time.monotonic()
            return None
        return value.value

    def watts(self):
        """Current GPU power in W, or None when unavailable."""
        mw = self._reading("nvmlDeviceGetPowerUsage")
        return None if mw is None else round(mw / 1000, 1)

    def clock_mhz(self):
        """Current graphics clock in MHz, or None when unavailable."""
        return self._reading("nvmlDeviceGetClockInfo", self.CLOCK_GRAPHICS)

    def set_ceiling(self, mhz):
        """Cap the graphics clock at mhz; GPU_CLOCK_MAX_MHZ lifts the cap. Raises OSError."""
        if not self.ready():
            if self.lib_name and mhz < GPU_CLOCK_MAX_MHZ:
                raise OSError("NVIDIA management library unavailable")
            return
        if mhz >= GPU_CLOCK_MAX_MHZ:
            rc = self.lib.nvmlDeviceResetGpuLockedClocks(self.handle)
        else:
            rc = self.lib.nvmlDeviceSetGpuLockedClocks(self.handle, GPU_LOCK_LOW_MHZ, mhz)
        if rc != 0:
            raise OSError(f"NVML error {rc}")
        self.ceiling = mhz


# --- Charger -------------------------------------------------------------------------
NETLINK_KOBJECT_UEVENT, UEVENT_KERNEL_GROUP = 15, 1


def charger_went_offline(uevent):
    """True if uevent, a kernel uevent message (NUL-separated KEY=value fields), reports a mains
    supply going offline."""
    fields = uevent.split(b"\0")
    return all(f in fields for f in (b"SUBSYSTEM=power_supply", b"POWER_SUPPLY_TYPE=Mains",
                                     b"POWER_SUPPLY_ONLINE=0"))


# --- Controller ----------------------------------------------------------------------
class Controller:
    def __init__(self):
        self.lock = threading.RLock()
        self.charger = self._load_charger()
        self.defaults = self._load_defaults()
        self.live = copy.deepcopy(self.defaults)
        self.modes = self._load_modes()   # name -> settings
        self.failsafe = None      # message when the thermal failsafe has overridden the fans
        self.errors = []          # problems from the last apply
        self.hot_samples = 0
        self.last_energy = None   # (energy_uj, time) at the start of the current power interval
        self.pkg_w = None         # package power over the last completed interval
        self.gpu = Gpu()
        self.live_ec = None       # (time, map with EC_LIVE_REGS) shared by status and failsafe
        self.thresholds = None    # (cpu, gpu) band thresholds, verified by the last guard read
        self.lighting = {"lights": UsbLighting("lights", "light-bar", lightbar, validate_lights, show_lights),
                         "keyboard": UsbLighting("keyboard", "keyboard", keyboard, validate_keyboard, show_keyboard,
                                                 off=KEYBOARD_OFF)}
        self.resume_passes = 0      # passes left that re-send the lighting after a resume
        self.sleep_clock = self._slept()
        # Temperature control
        self.cap_mhz = None         # clock cap it has chosen; None while switched off
        self.temps = []             # (time, C) readings within TEMP_WINDOW_S
        self.temp_path = None       # cached hottest_sensor()
        self.last_down = -math.inf  # time of the last step down
        self.below_since = None     # start of the current loaded stretch below the hold band
        self.temp_state = None      # what it is doing, for the status

    # Charger
    def _load_charger(self):
        """{"last_disconnect": when the charger last went offline (Unix time) or None,
        "watching_since": when this began to be recorded}, kept in STATE_DIR/charger.json."""
        try:
            with open(f"{STATE_DIR}/charger.json") as f:
                c = json.load(f)
            last = c["last_disconnect"]
            return {"watching_since": int(c["watching_since"]), "last_disconnect": None if last is None else int(last)}
        except (OSError, ValueError, KeyError, TypeError):
            c = {"watching_since": round(time.time()), "last_disconnect": None}
            write_json("charger.json", c)
            return c

    def note_disconnect(self):
        self.charger = dict(self.charger, last_disconnect=round(time.time()))
        write_json("charger.json", self.charger)
        log.info("charger went offline")

    def watch_charger(self):
        """Record each time the charger goes offline, from the kernel's power_supply uevents (a
        dropout can be shorter than any polling interval)."""
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
        sock.bind((0, UEVENT_KERNEL_GROUP))
        while True:
            try:
                if charger_went_offline(sock.recv(65536)):
                    self.note_disconnect()
            except OSError:  # e.g. ENOBUFS after a burst of events; keep watching
                log.exception("charger watch failed")
                time.sleep(1)

    # Settings files
    def _load_defaults(self):
        try:
            with open(f"{STATE_DIR}/defaults.json") as f:
                return self.validate(dict(INITIAL_DEFAULTS, **json.load(f)))
        except FileNotFoundError:
            return copy.deepcopy(INITIAL_DEFAULTS)
        except (ValueError, OSError) as e:
            log.error("ignoring unreadable defaults.json: %s", e)
            return copy.deepcopy(INITIAL_DEFAULTS)

    def _load_modes(self):
        try:
            with open(f"{STATE_DIR}/modes.json") as f:
                saved = json.load(f)
        except FileNotFoundError:
            return {}
        except (ValueError, OSError) as e:
            log.error("ignoring unreadable modes.json: %s", e)
            return {}
        modes = {}
        for name, s in saved.items():
            try:
                name = self.validate_mode_name(name)
                if name in (FACTORY_MODE, DEFAULT_MODE):
                    raise ValueError("reserved name")
                modes[name] = self.validate({**ADDED_SETTINGS, **s})
            except (ValueError, KeyError, TypeError) as e:
                log.error("ignoring invalid mode %r: %s", name, e)
        return modes

    @staticmethod
    def validate_mode_name(name):
        """Stripped name; the built-in names match in any case."""
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
            raise ValueError("mode name must be 1..40 characters")
        name = name.strip()
        return name.lower() if name.lower() in (FACTORY_MODE, DEFAULT_MODE) else name

    def all_modes(self):
        """Built-in modes first, then the saved ones by name."""
        return {FACTORY_MODE: FACTORY, DEFAULT_MODE: self.defaults,
                **{k: self.modes[k] for k in sorted(self.modes, key=str.lower)}}

    @staticmethod
    def _slept():
        """Seconds spent asleep since boot (CLOCK_BOOTTIME counts sleep, CLOCK_MONOTONIC doesn't)."""
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()

    def lighting_pass(self):
        """Send each lighting setting to a controller that is new to us; resend all after a resume.
        The keyboard goes dark while the lid is closed."""
        self.lighting["keyboard"].set_dark(lid_closed() is True)
        slept = self._slept()
        if slept - self.sleep_clock > 1:
            log.info("resumed from sleep; re-sending lighting and the GPU clock ceiling")
            self.resume_passes = RESUME_PASSES
            self.gpu.ceiling = None   # the next enforcement pass sends it again
        self.sleep_clock = slept
        force = self.resume_passes > 0
        self.resume_passes = max(0, self.resume_passes - 1)
        for lighting in self.lighting.values():
            lighting.apply(force)

    def cpuinfo_max_mhz(self):
        return (read_int(f"{CPU_DIR}/cpu0/cpufreq/cpuinfo_max_freq") or 5300000) // 1000

    def validate(self, s):
        out = {}
        mhz = int(s["max_clock_mhz"])
        if mhz % 100 or not 1000 <= mhz <= self.cpuinfo_max_mhz():
            raise ValueError(f"max_clock_mhz must be a multiple of 100 in 1000..{self.cpuinfo_max_mhz()}")
        out["max_clock_mhz"] = mhz
        out["gpu_max_clock_mhz"] = int(s["gpu_max_clock_mhz"])
        if out["gpu_max_clock_mhz"] % GPU_CLOCK_STEP_MHZ or \
                not GPU_CLOCK_MIN_MHZ <= out["gpu_max_clock_mhz"] <= GPU_CLOCK_MAX_MHZ:
            raise ValueError(f"gpu_max_clock_mhz must be a multiple of {GPU_CLOCK_STEP_MHZ} in "
                             f"{GPU_CLOCK_MIN_MHZ}..{GPU_CLOCK_MAX_MHZ}")
        if not isinstance(s["temp_control"], bool):
            raise ValueError("temp_control must be true or false")
        out["temp_control"] = s["temp_control"]
        out["temp_target_c"] = int(s["temp_target_c"])
        if not TEMP_TARGET_MIN_C <= out["temp_target_c"] <= TEMP_TARGET_MAX_C:
            raise ValueError(f"temp_target_c must be {TEMP_TARGET_MIN_C}..{TEMP_TARGET_MAX_C}")
        out["min_clock_mhz"] = int(s["min_clock_mhz"])
        if out["min_clock_mhz"] % 100 or not 1000 <= out["min_clock_mhz"] <= self.cpuinfo_max_mhz():
            raise ValueError(f"min_clock_mhz must be a multiple of 100 in 1000..{self.cpuinfo_max_mhz()}")
        if out["temp_control"] and out["min_clock_mhz"] > mhz:
            raise ValueError("with temperature control on, min_clock_mhz must not exceed max_clock_mhz")
        out["pl1_w"], out["pl2_w"] = int(s["pl1_w"]), int(s["pl2_w"])
        if not 30 <= out["pl1_w"] <= 250 or not out["pl1_w"] <= out["pl2_w"] <= 300:
            raise ValueError("need 30 <= pl1_w <= 250 and pl1_w <= pl2_w <= 300")
        out["pl1_window_s"] = int(s["pl1_window_s"])
        if not 1 <= out["pl1_window_s"] <= 56:
            raise ValueError("pl1_window_s must be 1..56")
        if s["fan_mode"] not in FAN_MODES:
            raise ValueError(f"fan_mode must be one of {sorted(FAN_MODES)}")
        out["fan_mode"] = s["fan_mode"]
        for key in ("cpu_curve", "gpu_curve"):
            curve = [int(v) for v in s[key]]
            if len(curve) != 7 or not all(0 <= v <= 100 for v in curve):
                raise ValueError(f"{key} must be 7 values in 0..100")
            out[key] = curve
        return out

    # Hardware
    def apply_hw(self, s):
        """Write settings to hardware; returns a list of error strings."""
        errors = []
        try:
            write_clock_cap(s["max_clock_mhz"])
        except OSError as e:
            errors.append(f"clock cap: {e}")
        try:
            write_text(f"{RAPL}/constraint_0_power_limit_uw", s["pl1_w"] * 1_000_000)
            write_text(f"{RAPL}/constraint_0_time_window_us", s["pl1_window_s"] * 1_000_000)
            write_text(f"{RAPL}/constraint_1_power_limit_uw", s["pl2_w"] * 1_000_000)
        except OSError as e:
            errors.append(f"power limits: {e}")
        try:
            self.gpu.set_ceiling(s["gpu_max_clock_mhz"])
        except OSError as e:
            errors.append(f"GPU clock ceiling: {e}")
        if not ec_available():
            errors.append("fan control unavailable: msi-ec debug interface missing")
            return errors
        try:
            ec = read_ec(EC_GUARD_REGS + EC_STATE_REGS)
            ec_guard(ec)
            self.thresholds = (list(ec[CPU_THRESH:CPU_THRESH + 6]), list(ec[GPU_THRESH:GPU_THRESH + 6]))
            for base, curve in ((CPU_CURVE, s["cpu_curve"]), (GPU_CURVE, s["gpu_curve"])):
                for i, v in enumerate(curve):
                    if ec[base + i] != v:
                        ec_set(base + i, v)
            if ec[FAN_MODE] != FAN_MODES[s["fan_mode"]]:
                ec_set(FAN_MODE, FAN_MODES[s["fan_mode"]])
        except (OSError, RuntimeError) as e:
            errors.append(f"fan control: {e}")
        return errors

    def drift(self, s):
        """Names of settings whose hardware state differs from s."""
        out = []
        maxes = {read_int(f"{CPU_DIR}/{c}/cpufreq/scaling_max_freq") for c in cpu_dirs()} - {None}
        if maxes != {s["max_clock_mhz"] * 1000}:
            out.append("max_clock_mhz")
        if (read_int(f"{RAPL}/constraint_0_power_limit_uw") or 0) // 1_000_000 != s["pl1_w"]:
            out.append("pl1_w")
        if (read_int(f"{RAPL}/constraint_1_power_limit_uw") or 0) // 1_000_000 != s["pl2_w"]:
            out.append("pl2_w")
        window = (read_int(f"{RAPL}/constraint_0_time_window_us") or 0) / 1e6
        if abs(window - s["pl1_window_s"]) > 0.1 * s["pl1_window_s"]:  # hardware rounds it
            out.append("pl1_window_s")
        if self.gpu.ready() and self.gpu.ceiling != s["gpu_max_clock_mhz"]:
            out.append("gpu_max_clock_mhz")
        if os.path.isdir(MSI_EC):
            try:
                ec = read_ec(EC_STATE_REGS)
                if list(ec[CPU_CURVE:CPU_CURVE + 7]) != s["cpu_curve"] or \
                        list(ec[GPU_CURVE:GPU_CURVE + 7]) != s["gpu_curve"] or \
                        ec[FAN_MODE] != FAN_MODES[s["fan_mode"]]:
                    out.append("fan")
            except OSError:
                pass
        return out

    def effective(self):
        """Settings that should be on the hardware now: live, with the clock cap temperature control
        chose, and the factory fan curve if the failsafe took over the fans."""
        s = self.live
        if s["temp_control"]:
            s = dict(s, max_clock_mhz=self.cap_mhz)
        if self.failsafe:
            s = dict(s, fan_mode="auto", cpu_curve=FACTORY["cpu_curve"], gpu_curve=FACTORY["gpu_curve"])
        return s

    def set_live(self, s):
        with self.lock:
            self.live = self.validate(s)
            self.failsafe = None
            self.hot_samples = 0
            if self.live["temp_control"]:
                # Switched on: start at the ceiling. Already on: keep the chosen cap within the new limits.
                cap = self.live["max_clock_mhz"] if self.cap_mhz is None else self.cap_mhz
                self.cap_mhz = min(self.live["max_clock_mhz"], max(self.live["min_clock_mhz"], cap))
                self.below_since = None
            else:
                self.cap_mhz = self.temp_state = None
            self.errors = self.apply_hw(self.effective())
            for e in self.errors:
                log.error(e)
            log.info("applied %s", json.dumps(self.live))

    def enforce_once(self):
        with self.lock:
            if self.live["fan_mode"] == "advanced" and not self.failsafe and os.path.isdir(MSI_EC):
                try:
                    ec = self.read_live_ec()
                    hot = ec[CPU_TEMP] >= FAILSAFE_CPU_C or ec[GPU_TEMP] >= FAILSAFE_GPU_C
                    self.hot_samples = self.hot_samples + 1 if hot else 0
                    if self.hot_samples >= FAILSAFE_SAMPLES:
                        self.failsafe = (f"Thermal failsafe: CPU {ec[CPU_TEMP]} C / GPU {ec[GPU_TEMP]} C "
                                         f"with a custom curve; fans returned to the factory curve.")
                        log.warning(self.failsafe)
                except OSError:
                    pass
            target = self.effective()
            drifted = self.drift(target)
            if drifted:
                log.info("re-applying drifted settings: %s", ", ".join(drifted))
                self.errors = self.apply_hw(target)

    def enforce_loop(self):
        while True:
            for step in (self.enforce_once, self.lighting_pass):
                try:
                    step()
                except Exception:  # keep the service alive; the next pass retries
                    log.exception("%s failed", step.__name__)
            time.sleep(ENFORCE_INTERVAL)

    def read_hottest_c(self):
        """Hottest on-die temperature in C, or None without a coretemp sensor."""
        for _ in range(2):  # a cached path can go stale if coretemp is reloaded
            self.temp_path = self.temp_path or hottest_sensor()
            if self.temp_path is None:
                return None
            milli = read_int(self.temp_path)
            if milli is not None:
                return milli / 1000
            self.temp_path = None
        return None

    def govern_once(self):
        """One temperature-control decision: move the clock cap toward holding temp_target_c."""
        with self.lock:
            s = self.live
            if not s["temp_control"]:
                return
            now = time.monotonic()
            raw = self.read_hottest_c()
            if raw is None:
                self.temps, self.temp_state = [], "no temperature sensor"
                return
            self.temps = [(t, c) for t, c in self.temps if now - t < TEMP_WINDOW_S] + [(now, raw)]
            temp = sum(c for _, c in self.temps) / len(self.temps)
            watts = self.package_power()
            loaded = watts is not None and watts >= LOADED_W
            target, cap = s["temp_target_c"], self.cap_mhz
            new = cap
            if raw >= target + SPIKE_C and now - self.last_down >= SPIKE_WAIT_S:
                new = cap - MAX_DOWN_MHZ
            elif temp > target + HOLD_ABOVE_C and now - self.last_down >= DOWN_WAIT_S:
                new = cap - min(MAX_DOWN_MHZ, 100 * max(1, math.ceil((temp - target) / DOWN_C_PER_STEP)))
            elif temp < target - HOLD_BELOW_C and loaded:
                if self.below_since is None:
                    self.below_since = now
                elif now - self.below_since >= UP_WAIT_S:
                    new, self.below_since = cap + 100, now
            else:
                self.below_since = None
            new = min(s["max_clock_mhz"], max(s["min_clock_mhz"], new))
            if new < cap:
                self.last_down, self.below_since = now, None
            if new != cap:
                try:
                    write_clock_cap(new)
                except OSError as e:
                    self.temp_state = f"can't set the clock: {e}"
                    return
                self.cap_mhz = new
                log.info("temperature control: %.1f C (target %d C), cap %d -> %d MHz", temp, target, cap, new)
            if new < cap:
                self.temp_state = "lowering"
            elif new > cap:
                self.temp_state = "raising"
            elif new == s["min_clock_mhz"] and temp > target + HOLD_ABOVE_C:
                self.temp_state = "at floor"
            elif new == s["max_clock_mhz"] and temp <= target + HOLD_ABOVE_C:
                self.temp_state = "at ceiling"
            elif not loaded:
                self.temp_state = "light load, holding"
            else:
                self.temp_state = "holding"

    def govern_loop(self):
        while True:
            try:
                self.govern_once()
            except Exception:  # keep the service alive; the next pass retries
                log.exception("govern_once failed")
            time.sleep(GOVERN_INTERVAL)

    def package_power(self):
        """CPU package power in W over intervals of at least PKG_POWER_INTERVAL, or None. Calls that
        come sooner (temperature control, several clients) reuse the last value instead of measuring
        a uselessly short interval."""
        energy, now = read_int(f"{RAPL}/energy_uj"), time.monotonic()
        if energy is None:
            self.last_energy = self.pkg_w = None
        elif self.last_energy is None or now - self.last_energy[1] > 10:  # first or stale reference
            self.last_energy, self.pkg_w = (energy, now), None
        elif now - self.last_energy[1] >= PKG_POWER_INTERVAL:
            wrap = read_int(f"{RAPL}/max_energy_range_uj") or 2 ** 32
            self.pkg_w = round(((energy - self.last_energy[0]) % wrap) / 1e6 / (now - self.last_energy[1]), 1)
            self.last_energy = (energy, now)
        return self.pkg_w

    def read_live_ec(self):
        """Temperatures, fan levels, tachs and mode; reused if read within LIVE_MAX_AGE."""
        now = time.monotonic()
        if self.live_ec is None or now - self.live_ec[0] > LIVE_MAX_AGE:
            self.live_ec = (now, read_ec(EC_LIVE_REGS))
        return self.live_ec[1]

    def hw_status(self):
        hw = {}
        cpus = cpu_dirs()
        hw["max_clock_mhz"] = (read_int(f"{CPU_DIR}/cpu0/cpufreq/scaling_max_freq") or 0) // 1000
        cur = [read_int(f"{CPU_DIR}/{c}/cpufreq/scaling_cur_freq") for c in cpus]
        cur = [c for c in cur if c]
        hw["avg_mhz"] = round(sum(cur) / len(cur) / 1000) if cur else None
        hw["cpuinfo_max_mhz"] = self.cpuinfo_max_mhz()
        hw["pl1_w"] = (read_int(f"{RAPL}/constraint_0_power_limit_uw") or 0) // 1_000_000
        hw["pl2_w"] = (read_int(f"{RAPL}/constraint_1_power_limit_uw") or 0) // 1_000_000
        hw["pkg_w"] = self.package_power()
        hw["gpu_w"] = self.gpu.watts()
        hw["gpu_mhz"] = self.gpu.clock_mhz()
        hottest = self.read_hottest_c()
        hw["hottest_c"] = round(hottest, 1) if hottest is not None else None
        hw["temp_control"] = self.temp_state  # None while switched off
        if os.path.isdir(MSI_EC):
            try:
                if self.thresholds is None:  # normally filled by the guard read at the first apply
                    t = read_ec(EC_GUARD_REGS)
                    self.thresholds = (list(t[CPU_THRESH:CPU_THRESH + 6]), list(t[GPU_THRESH:GPU_THRESH + 6]))
                ec = self.read_live_ec()
                hw.update(
                    cpu_temp=ec[CPU_TEMP], gpu_temp=ec[GPU_TEMP],
                    cpu_rpm=rpm(ec, CPU_TACH), gpu_rpm=rpm(ec, GPU_TACH),
                    cpu_level=ec[CPU_LEVEL], gpu_level=ec[GPU_LEVEL],
                    cpu_thresholds=self.thresholds[0],
                    gpu_thresholds=self.thresholds[1],
                    fan_mode={v: k for k, v in FAN_MODES.items()}.get(ec[FAN_MODE], hex(ec[FAN_MODE])),
                )
            except OSError as e:
                hw["ec_error"] = str(e)
        else:
            hw["ec_error"] = "msi-ec debug interface missing"
        return hw

    # Requests
    def handle(self, req):
        cmd = req.get("cmd")
        with self.lock:
            if cmd == "apply":
                self.set_live(dict(self.live, **req.get("settings", {})))
            elif cmd == "load_mode":
                name = self.validate_mode_name(req.get("name"))
                modes = self.all_modes()
                if name not in modes:
                    raise ValueError(f"no mode named {name!r}")
                self.set_live(modes[name])
            elif cmd == "save_mode":
                name = self.validate_mode_name(req.get("name"))
                if name == FACTORY_MODE:
                    raise ValueError("the factory mode can't be overwritten")
                if name == DEFAULT_MODE:
                    self.defaults = copy.deepcopy(self.live)
                    write_json("defaults.json", self.defaults)
                else:
                    self.modes[name] = copy.deepcopy(self.live)
                    write_json("modes.json", self.modes)
                log.info("saved mode %r %s", name, json.dumps(self.live))
            elif cmd == "delete_mode":
                name = self.validate_mode_name(req.get("name"))
                if name in (FACTORY_MODE, DEFAULT_MODE):
                    raise ValueError(f"the {name} mode can't be deleted")
                if name not in self.modes:
                    raise ValueError(f"no mode named {name!r}")
                del self.modes[name]
                write_json("modes.json", self.modes)
                log.info("deleted mode %r", name)
            elif cmd in self.lighting:
                self.lighting[cmd].set(req[cmd])
            elif cmd == "game_port":
                if not isinstance(req.get("open"), bool):
                    raise ValueError("game_port needs \"open\": true or false")
                set_game_port(req["open"])
            elif cmd != "status":
                raise ValueError(f"unknown cmd {cmd!r}")
            resp = {"ok": True, "live": self.live, "modes": self.all_modes(), "hw": self.hw_status(),
                    "failsafe": self.failsafe, "errors": self.errors, "charger": self.charger,
                    "keyboard_presets": sorted(keyboard.PRESETS) if keyboard else [],
                    "game_port": {"port": GAME_PORT, "subnet": GAME_SUBNET, "open": game_port_open()}}
            for key, lighting in self.lighting.items():
                resp[key], resp[f"{key}_error"] = lighting.setting, lighting.error
            return resp


# --- Socket server -------------------------------------------------------------------
class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            try:
                resp = self.server.controller.handle(json.loads(line))
            except (ValueError, KeyError, TypeError) as e:
                resp = {"ok": False, "error": str(e)}
            self.wfile.write((json.dumps(resp) + "\n").encode())


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def serve(controller):
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    server = Server(SOCKET_PATH, Handler)
    server.controller = controller
    gid = grp.getgrnam(SOCKET_GROUP).gr_gid if SOCKET_GROUP else os.getgid()
    os.chown(SOCKET_PATH, 0 if not SYSROOT else os.getuid(), gid)
    os.chmod(SOCKET_PATH, 0o660)
    log.info("listening on %s (group %s)", SOCKET_PATH, SOCKET_GROUP or gid)
    server.serve_forever()


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    controller = Controller()
    controller.set_live(controller.defaults)
    threading.Thread(target=controller.enforce_loop, daemon=True).start()
    threading.Thread(target=controller.govern_loop, daemon=True).start()
    threading.Thread(target=controller.watch_charger, daemon=True).start()
    serve(controller)


if __name__ == "__main__":
    main()
