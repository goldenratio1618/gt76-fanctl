#!/usr/bin/env python3
"""Tests for fanctld against a fake /sys tree and an in-memory EC (no hardware touched).

Run: python3 -m unittest discover -s tests
"""
import importlib.util
import json
import math
import os
import random
import shutil
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
NCPU = 4

# Factory EC image: firmware id, thresholds, curves, auto mode, idle temps and fans.
EC = bytearray(256)
EC[0xA0:0xAC] = b"17H3EMS1.102"
EC[0x6A:0x70] = bytes([50, 61, 68, 75, 80, 90])
EC[0x72:0x79] = bytes([20, 40, 50, 60, 70, 80, 100])
EC[0x82:0x88] = bytes([50, 61, 69, 74, 80, 88])
EC[0x8A:0x91] = bytes([20, 30, 45, 60, 70, 80, 100])
EC[0xF4] = 0x0C
EC[0x68], EC[0x80] = 45, 47
EC[0xCC:0xCE] = (390).to_bytes(2, "big")
EC[0xCA:0xCC] = (398).to_bytes(2, "big")


def put(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def ec_dump_text(ec):
    out = "|      | _0 _1 _2 _3 _4 _5 _6 _7 _8 _9 _a _b _c _d _e _f\n|------+------------------------------------------------\n"
    for i in range(16):
        out += f"| {hex(i) if i else '0'}_ |" + "".join(f" {b:02x}" for b in ec[i * 16:i * 16 + 16]) + "  |................|\n"
    return out


class FanctldTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.environ["FANCTL_SYSROOT"] = self.root
        os.environ["FANCTL_STATE_DIR"] = f"{self.root}/etc"
        os.environ["FANCTL_SOCKET"] = f"{self.root}/fanctl.sock"
        os.environ["FANCTL_NVML_LIB"] = ""   # no GPU library calls in tests
        for c in range(NCPU):
            d = f"{self.root}/sys/devices/system/cpu/cpu{c}/cpufreq"
            os.makedirs(d)
            for name, v in (("cpuinfo_max_freq", 5300000), ("scaling_max_freq", 5300000), ("scaling_cur_freq", 3800000)):
                put(f"{d}/{name}", str(v))
        rapl = f"{self.root}/sys/class/powercap/intel-rapl:0"
        os.makedirs(rapl)
        for name, v in (("constraint_0_power_limit_uw", 170000000), ("constraint_0_time_window_us", 55967744),
                        ("constraint_1_power_limit_uw", 300000000), ("energy_uj", 1000000),
                        ("max_energy_range_uj", 262143328850)):
            put(f"{rapl}/{name}", str(v))
        self.hwmon = f"{self.root}/sys/class/hwmon/hwmon3"
        os.makedirs(self.hwmon)
        put(f"{self.hwmon}/name", "coretemp\n")
        for i, (label, c) in enumerate((("Package id 0", 50), ("Core 0", 48), ("Core 1", 50)), start=1):
            put(f"{self.hwmon}/temp{i}_label", label + "\n")
            put(f"{self.hwmon}/temp{i}_input", c * 1000)
        self.ecdir = f"{self.root}/sys/devices/platform/msi-ec/debug"
        os.makedirs(self.ecdir)
        self.ec = bytearray(EC)
        self.sync_ec()

        spec = importlib.util.spec_from_file_location("fanctld", os.path.join(HERE, "..", "fanctld.py"))
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.writes = []

        def fake_ec_set(addr, value):
            self.writes.append((addr, value))
            self.ec[addr] = value
            self.sync_ec()
        self.m.ec_set = fake_ec_set
        self.reads = []

        def fake_ec_get(addr):
            self.reads.append(addr)
            return self.ec[addr]
        self.m.ec_get = fake_ec_get
        self.m.LIVE_MAX_AGE = 0  # tests change temperatures between passes
        self.c = self.m.Controller()

    def tearDown(self):
        shutil.rmtree(self.root)

    def sync_ec(self):
        put(f"{self.ecdir}/ec_dump", ec_dump_text(self.ec))

    def sysint(self, rel):
        with open(f"{self.root}/sys/{rel}") as f:
            return int(f.read())

    def test_validate_rejects_bad_settings(self):
        good = dict(self.m.INITIAL_DEFAULTS)
        for bad in ({"max_clock_mhz": 3950}, {"max_clock_mhz": 900}, {"max_clock_mhz": 5400},
                    {"gpu_max_clock_mhz": 1225}, {"gpu_max_clock_mhz": 1050}, {"gpu_max_clock_mhz": 2150},
                    {"pl1_w": 200, "pl2_w": 150}, {"pl1_window_s": 0}, {"fan_mode": "turbo"},
                    {"cpu_curve": [20] * 6}, {"gpu_curve": [20] * 6 + [101]}):
            with self.assertRaises(ValueError, msg=bad):
                self.c.validate(dict(good, **bad))
        self.assertEqual(self.c.validate(good), good)

    def test_defaults_applied_to_hardware(self):
        self.c.set_live(self.c.defaults)
        self.assertEqual(self.c.errors, [])
        for cpu in range(NCPU):
            self.assertEqual(self.sysint(f"devices/system/cpu/cpu{cpu}/cpufreq/scaling_max_freq"), 3900000)
        self.assertEqual(self.sysint("class/powercap/intel-rapl:0/constraint_0_power_limit_uw"), 135000000)
        self.assertEqual(self.sysint("class/powercap/intel-rapl:0/constraint_0_time_window_us"), 10000000)
        self.assertEqual(self.writes, [])  # factory fan settings already on the EC: nothing written

    def test_custom_curve_written_and_drift_reapplied(self):
        curve = [70, 70, 70, 70, 70, 80, 100]
        self.c.handle({"cmd": "apply", "settings": {"fan_mode": "advanced", "cpu_curve": curve}})
        self.assertEqual(list(self.ec[0x72:0x79]), curve)
        self.assertEqual(self.ec[0xF4], 0x8C)
        self.ec[0x72:0x79] = EC[0x72:0x79]  # EC resets (e.g. resume from sleep)
        self.ec[0xF4] = 0x0C
        self.sync_ec()
        put(f"{self.root}/sys/devices/system/cpu/cpu2/cpufreq/scaling_max_freq", "5300000")
        self.c.enforce_once()
        self.assertEqual(list(self.ec[0x72:0x79]), curve)
        self.assertEqual(self.ec[0xF4], 0x8C)
        self.assertEqual(self.sysint("devices/system/cpu/cpu2/cpufreq/scaling_max_freq"), 3900000)

    def test_thermal_failsafe_reverts_fans(self):
        self.c.handle({"cmd": "apply", "settings": {"fan_mode": "advanced", "cpu_curve": [30] * 7}})
        self.ec[0x68] = 96
        self.sync_ec()
        for _ in range(self.m.FAILSAFE_SAMPLES):
            self.c.enforce_once()
        st = self.c.handle({"cmd": "status"})
        self.assertIn("failsafe", st["failsafe"].lower())
        self.assertEqual(self.ec[0xF4], 0x0C)
        self.assertEqual(list(self.ec[0x72:0x79]), self.m.FACTORY["cpu_curve"])
        self.assertEqual(st["live"]["max_clock_mhz"], 3900)  # clock untouched
        self.c.handle({"cmd": "apply", "settings": {"fan_mode": "auto"}})  # a new apply clears it
        self.assertIsNone(self.c.failsafe)

    def test_gpu_near_boost_target_does_not_trip_failsafe(self):
        self.c.handle({"cmd": "apply", "settings": {"fan_mode": "advanced", "gpu_curve": [20, 30, 45, 60, 65, 65, 65]}})
        self.ec[0x80] = 91  # a fan-capped GPU hovering just above NVIDIA's 87 C target
        self.sync_ec()
        for _ in range(self.m.FAILSAFE_SAMPLES + 2):
            self.c.enforce_once()
        self.assertIsNone(self.c.failsafe)
        self.ec[0x80] = self.m.FAILSAFE_GPU_C
        self.sync_ec()
        for _ in range(self.m.FAILSAFE_SAMPLES):
            self.c.enforce_once()
        self.assertIsNotNone(self.c.failsafe)
        self.assertEqual(self.ec[0xF4], 0x0C)

    def test_ec_reads_are_few(self):
        # Every EC read makes this EC raise two ACPI events, so steady-state reads must stay small.
        self.c.handle({"cmd": "apply", "settings": {"fan_mode": "advanced", "cpu_curve": [30] * 7}})
        self.reads.clear()
        self.c.enforce_once()
        self.assertLessEqual(len(self.reads), len(self.m.EC_STATE_REGS) + len(self.m.EC_LIVE_REGS))
        self.reads.clear()
        self.c.handle({"cmd": "status"})
        self.assertLessEqual(len(self.reads), len(self.m.EC_LIVE_REGS))
        self.m.LIVE_MAX_AGE = 60  # a recent reading is shared rather than re-read
        self.c.handle({"cmd": "status"})
        self.reads.clear()
        self.c.handle({"cmd": "status"})
        self.assertEqual(self.reads, [])

    def test_wrong_firmware_blocks_ec_writes(self):
        self.ec[0xA0:0xAC] = b"17H1EMS1.104"
        self.sync_ec()
        self.c.handle({"cmd": "apply", "settings": {"fan_mode": "advanced"}})
        self.assertEqual(self.writes, [])
        self.assertTrue(any("firmware" in e for e in self.c.errors))

    def test_builtin_modes(self):
        self.c.handle({"cmd": "apply", "settings": {"max_clock_mhz": 4100, "pl1_w": 160}})
        self.c.handle({"cmd": "save_mode", "name": "Default"})  # built-in names match in any case
        with open(f"{self.root}/etc/defaults.json") as f:
            self.assertEqual(json.load(f)["max_clock_mhz"], 4100)
        self.assertEqual(self.m.Controller().defaults["max_clock_mhz"], 4100)
        st = self.c.handle({"cmd": "load_mode", "name": "factory"})
        self.assertEqual(st["live"], self.m.FACTORY)
        self.assertEqual(list(st["modes"]), ["factory", "default"])
        self.assertEqual(self.sysint("devices/system/cpu/cpu0/cpufreq/scaling_max_freq"), 5300000)
        self.assertEqual(self.c.handle({"cmd": "load_mode", "name": "default"})["live"]["max_clock_mhz"], 4100)
        for bad in ({"cmd": "save_mode", "name": "Factory"}, {"cmd": "delete_mode", "name": "factory"},
                    {"cmd": "delete_mode", "name": "default"}):
            with self.assertRaises(ValueError, msg=bad):
                self.c.handle(bad)
        self.assertEqual(self.c.handle({"cmd": "status"})["modes"]["factory"], self.m.FACTORY)

    def test_named_modes(self):
        self.c.handle({"cmd": "apply", "settings": {"max_clock_mhz": 3700, "pl1_w": 115,
                                                    "cpu_curve": [20, 40, 50, 50, 50, 50, 50]}})
        travel = dict(self.c.live)
        st = self.c.handle({"cmd": "save_mode", "name": " travel "})
        self.assertEqual(list(st["modes"]), ["factory", "default", "travel"])
        self.assertEqual(st["modes"]["travel"], travel)
        self.assertEqual(self.m.Controller().modes, {"travel": travel})  # persisted
        self.c.handle({"cmd": "load_mode", "name": "factory"})
        st = self.c.handle({"cmd": "load_mode", "name": "travel"})
        self.assertEqual(st["live"], travel)
        self.assertEqual(self.sysint("devices/system/cpu/cpu0/cpufreq/scaling_max_freq"), 3700000)
        for bad in ({"cmd": "load_mode", "name": "home"}, {"cmd": "save_mode", "name": " "},
                    {"cmd": "delete_mode"}):
            with self.assertRaises(ValueError, msg=bad):
                self.c.handle(bad)
        self.assertNotIn("travel", self.c.handle({"cmd": "delete_mode", "name": "travel"})["modes"])
        self.assertEqual(self.m.Controller().modes, {})

    def test_saved_mode_with_builtin_name_ignored(self):
        os.makedirs(f"{self.root}/etc", exist_ok=True)
        with open(f"{self.root}/etc/modes.json", "w") as f:
            json.dump({"factory": self.m.INITIAL_DEFAULTS, "quiet": self.m.INITIAL_DEFAULTS}, f)
        self.assertEqual(list(self.m.Controller().modes), ["quiet"])

    def test_charger_disconnects_recorded(self):
        event = lambda online: (b"change@/devices/LNXSYSTM:00/ACPI0003:00/power_supply/ADP1\0ACTION=change\0"
                                b"SUBSYSTEM=power_supply\0POWER_SUPPLY_NAME=ADP1\0POWER_SUPPLY_TYPE=Mains\0"
                                b"POWER_SUPPLY_ONLINE=" + online + b"\0SEQNUM=9\0")
        self.assertTrue(self.m.charger_went_offline(event(b"0")))
        self.assertFalse(self.m.charger_went_offline(event(b"1")))
        self.assertFalse(self.m.charger_went_offline(   # the battery reports no "online"
            b"change@/x\0SUBSYSTEM=power_supply\0POWER_SUPPLY_TYPE=Battery\0POWER_SUPPLY_STATUS=Discharging\0"))
        charger = self.c.handle({"cmd": "status"})["charger"]
        self.assertIsNone(charger["last_disconnect"])
        self.assertAlmostEqual(charger["watching_since"], time.time(), delta=60)
        self.c.note_disconnect()
        after = self.m.Controller().charger   # a restarted service still knows
        self.assertAlmostEqual(after["last_disconnect"], time.time(), delta=5)
        self.assertEqual(after["watching_since"], charger["watching_since"])

    def test_status_readings(self):
        hw = self.c.handle({"cmd": "status"})["hw"]
        self.assertEqual((hw["cpu_temp"], hw["gpu_temp"]), (45, 47))
        self.assertEqual(hw["cpu_rpm"], 478000 // 390)
        self.assertEqual(hw["fan_mode"], "auto")
        self.assertEqual(hw["cpu_thresholds"], [50, 61, 68, 75, 80, 90])
        self.assertIsNone(hw["gpu_w"])
        self.assertIsNone(hw["gpu_mhz"])

    def test_cpu_power_steady_with_several_clients(self):
        rapl = f"{self.root}/sys/class/powercap/intel-rapl:0"
        clock = [100.0]
        patch = mock.patch.object(self.m.time, "monotonic", lambda: clock[0])
        patch.start()
        self.addCleanup(patch.stop)
        energy = [1_000_000]

        def status_at(t):
            energy[0] += round((t - clock[0]) * 80e6)  # 80 W
            clock[0] = t
            put(f"{rapl}/energy_uj", energy[0])
            return self.c.handle({"cmd": "status"})["hw"]["pkg_w"]
        self.assertIsNone(status_at(100.0))           # no interval yet
        readings = [status_at(100.0 + i * 0.5 + d) for i in range(1, 7) for d in (0, 0.05)]
        self.assertEqual(readings, [80.0] * 12)       # the second client never gets None

    def test_gpu_missing_library_retried_later(self):
        g = self.m.Gpu("libnot-there.so")
        self.assertIsNone(g.watts())
        failed_at = g.failed_at
        self.assertIsNone(g.watts())
        self.assertEqual(g.failed_at, failed_at)  # not retried within RETRY_S
        with self.assertRaises(OSError):
            g.set_ceiling(1200)
        g.set_ceiling(self.m.GPU_CLOCK_MAX_MHZ)   # no ceiling wanted: nothing to do without the library

    def fake_nvml(self, rc=0):
        """Give the controller a stand-in for NVML; returns the list of clock-range calls made."""
        calls = []

        class Nvml:
            def nvmlDeviceSetGpuLockedClocks(self, handle, low, high):
                calls.append((low, high))
                return rc

            def nvmlDeviceResetGpuLockedClocks(self, handle):
                calls.append("reset")
                return rc

            def nvmlDeviceGetClockInfo(self, handle, kind, ref):
                ref._obj.value = 1110
                return 0

            def nvmlDeviceGetPowerUsage(self, handle, ref):
                ref._obj.value = 91500
                return 0
        self.c.gpu.lib_name, self.c.gpu.lib, self.c.gpu.handle = "fake", Nvml(), object()
        return calls

    def test_gpu_clock_ceiling_set_resent_and_lifted(self):
        calls = self.fake_nvml()
        st = self.c.handle({"cmd": "apply", "settings": {"gpu_max_clock_mhz": 1200}})
        self.assertEqual((calls, st["errors"]), ([(300, 1200)], []))
        self.c.enforce_once()
        self.assertEqual(calls, [(300, 1200)])           # in force: not sent again
        slept = self.c.sleep_clock
        self.c._slept = lambda: slept + 30               # 30 s asleep
        self.c.lighting_pass()
        self.c.enforce_once()
        self.assertEqual(calls, [(300, 1200)] * 2)       # sent again after a resume
        hw = self.c.handle({"cmd": "load_mode", "name": "factory"})["hw"]
        self.assertEqual(calls[-1], "reset")             # the top of the range lifts the ceiling
        self.assertEqual((hw["gpu_mhz"], hw["gpu_w"]), (1110, 91.5))

    def test_gpu_clock_ceiling_refused_is_reported(self):
        self.fake_nvml(rc=3)
        st = self.c.handle({"cmd": "apply", "settings": {"gpu_max_clock_mhz": 1200}})
        self.assertEqual(st["errors"], ["GPU clock ceiling: NVML error 3"])

    def fake_lights(self):
        """Replace the USB light-bar controller with a recorder; returns the list of shows."""
        shows, lb = [], self.m.lightbar
        self.light_ident = "/sys/devices/x/0003:1038:1130.0003"

        class FakeCtl:
            def __init__(self, path): pass
            def show(self, front, sides, brightness, rear): shows.append((front, sides, brightness, rear))
            def close(self): pass
        lb.find_device = lambda: "/dev/hidraw2"
        lb.device_identity = lambda path: self.light_ident
        lb.Controller = FakeCtl
        return shows

    def fake_keyboard(self):
        """Replace the USB keyboard controller with a recorder; returns the list of report lists shown."""
        shows, kb = [], self.m.keyboard
        self.kb_ident = "/sys/devices/x/0003:1038:1122.0005"

        class FakeKb:
            def __init__(self, path): pass
            def show(self, reports): shows.append(reports)
            def close(self): pass
        kb.find_device = lambda: "/dev/hidraw4"
        kb.device_identity = lambda path: self.kb_ident
        kb.Keyboard = FakeKb
        return shows

    def test_lights_saved_and_resent_after_sleep_or_replug(self):
        shows = self.fake_lights()
        self.c.lighting_pass()
        self.assertEqual(shows, [])  # nothing chosen yet: controller left alone
        st = self.c.handle({"cmd": "lights", "lights": {"name": "Ocean", "stops": [[0, 0, 255], [0, 255, 255]],
                                                        "sides": [0, 0, 255], "brightness": 128}})
        self.assertEqual(st["lights"]["name"], "Ocean")
        self.assertEqual(len(shows), 1)
        front, sides, brightness, rear = shows[0]
        self.assertEqual((front[0], front[-1], sides, brightness, rear),
                         ((0, 0, 255), (0, 255, 255), (0, 0, 255), 128, 255))
        self.assertEqual(self.m.Controller().lighting["lights"].setting["name"], "Ocean")  # saved for the next boot

        self.c.lighting_pass()
        self.assertEqual(len(shows), 1)  # same controller, no sleep: not re-sent
        slept = self.c.sleep_clock
        self.c._slept = lambda: slept + 30  # 30 s asleep
        for _ in range(self.m.RESUME_PASSES + 2):
            self.c.lighting_pass()
        self.assertEqual(len(shows), 1 + self.m.RESUME_PASSES)
        self.light_ident = "/sys/devices/x/0003:1038:1130.0009"  # re-enumerated
        self.c.lighting_pass()
        self.assertEqual(len(shows), 2 + self.m.RESUME_PASSES)

    def test_lights_rear_strip_level(self):
        shows = self.fake_lights()
        green = {"name": "Green", "stops": [[0, 255, 0]], "sides": [0, 255, 0]}
        st = self.c.handle({"cmd": "lights", "lights": dict(green, rear=200)})
        self.assertEqual(st["lights"]["rear"], 200)
        front, _, _, rear = shows[-1]
        self.assertEqual((front[-1], rear), ((0, 255, 0), 200))  # the front bar is untouched
        self.assertEqual(self.m.Controller().lighting["lights"].setting["rear"], 200)  # saved
        self.c.handle({"cmd": "lights", "lights": green})  # saved before the rear slider existed
        self.assertEqual(shows[-1][3], 255)
        for bad in (-1, 256):
            with self.assertRaises(ValueError):
                self.m.validate_lights(dict(green, rear=bad))

    def test_keyboard_saved_and_resent_independently(self):
        lights, keys = self.fake_lights(), self.fake_keyboard()
        self.c.lighting_pass()
        self.assertEqual(keys, [])  # nothing chosen yet: controller left alone
        st = self.c.handle({"cmd": "keyboard", "keyboard": {"preset": "chakra"}})
        self.assertEqual(st["keyboard"], {"name": "chakra", "preset": "chakra"})
        self.assertIn("chakra", st["keyboard_presets"])
        self.assertEqual(keys, [self.m.keyboard.preset_reports("chakra")])
        self.assertEqual(lights, [])  # the light bars weren't touched
        self.assertEqual(self.m.Controller().lighting["keyboard"].setting["preset"], "chakra")  # saved

        st = self.c.handle({"cmd": "keyboard", "keyboard": {"name": "Ocean", "stops": [[0, 0, 255], [0, 255, 255]]}})
        self.assertEqual(st["keyboard"], {"name": "Ocean", "stops": [[0, 0, 255], [0, 255, 255]]})
        self.assertEqual(keys[-1], self.m.keyboard.reports_for(st["keyboard"]))
        self.kb_ident = "/sys/devices/x/0003:1038:1122.0007"  # re-enumerated
        self.c.lighting_pass()
        self.assertEqual(len(keys), 3)
        self.c.lighting_pass()
        self.assertEqual(len(keys), 3)

    def test_keyboard_off_while_lid_closed(self):
        lights, keys = self.fake_lights(), self.fake_keyboard()
        lid = {"closed": False}
        self.m.lid_closed = lambda: lid["closed"]
        off = self.m.keyboard.reports_for(self.m.KEYBOARD_OFF)
        lid["closed"] = True
        self.c.lighting_pass()
        self.assertEqual(keys, [])  # nothing chosen yet: controller left alone even with the lid closed

        self.c.handle({"cmd": "keyboard", "keyboard": {"preset": "chakra"}})
        self.c.handle({"cmd": "lights", "lights": {"name": "Ocean", "stops": [[0, 0, 255]], "sides": [0, 0, 255]}})
        self.assertEqual(keys, [off])  # chosen while closed: saved but kept dark
        self.c.lighting_pass()
        self.assertEqual(keys, [off])  # not re-sent while nothing changes
        slept = self.c.sleep_clock
        self.c._slept = lambda: slept + 30  # resume with the lid still closed
        self.c.lighting_pass()
        self.assertEqual(keys, [off, off])
        self.c.resume_passes = 0

        lid["closed"] = False
        self.c.lighting_pass()
        self.assertEqual(keys[-1], self.m.keyboard.preset_reports("chakra"))
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(lights), 2)  # light bars: their own choice plus the resume, never turned off
        lid["closed"] = None  # no lid switch: treated as open
        self.c.lighting_pass()
        self.assertEqual(len(keys), 3)
        self.assertEqual(self.c.handle({"cmd": "status"})["keyboard"]["name"], "chakra")

    def test_lid_switch_missing(self):
        self.assertIsNone(self.m.lid_closed())
        d = f"{self.root}/sys/class/input/event0/device"
        os.makedirs(d)
        put(f"{d}/name", "Lid Switch\n")  # no /dev/input/event0 to query
        self.assertIsNone(self.m.lid_closed())

    def test_keyboard_validation(self):
        self.fake_keyboard()
        for bad in ({"preset": "nope"}, {"stops": [[0, 0]]}, {"stops": [[0, 0, 256]]}, {"stops": []},
                    {"stops": [[0, 0, 0]] * 9}, {}):
            with self.assertRaises((ValueError, KeyError), msg=bad):
                self.c.handle({"cmd": "keyboard", "keyboard": bad})

    def test_lights_validation(self):
        self.fake_lights()
        for bad in ({"stops": [], "sides": [0, 0, 0]}, {"stops": [[0, 0, 256]], "sides": [0, 0, 0]},
                    {"stops": [[0, 0, 0]], "sides": [0, 0]}, {"stops": [[0, 0, 0]] * 9, "sides": [0, 0, 0]}):
            with self.assertRaises(ValueError, msg=bad):
                self.c.handle({"cmd": "lights", "lights": bad})

    def test_game_port_toggled_through_ufw(self):
        rules = f"{self.root}/etc/ufw/user.rules"
        os.makedirs(os.path.dirname(rules))
        put(rules, "*filter\n### RULES ###\n\n### tuple ### allow tcp 3000 0.0.0.0/0 any 10.0.0.0/24 in_wlan0\n"
                   "### END RULES ###\n")
        calls = f"{self.root}/ufw-calls"
        fake = f"{self.root}/ufw"
        # Fake ufw: records its arguments and adds or removes the game rule in the rules file
        put(fake, f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
open({calls!r}, "a").write(" ".join(args) + "\\n")
line = "### tuple ### allow tcp 3000 0.0.0.0/0 any 10.0.0.0/24 in comment=4761697265730a\\n"
text = open({rules!r}).read()
text = text.replace(line, "") if args[0] == "delete" else text.replace("### END", line + "### END")
open({rules!r}, "w").write(text)
""")
        os.chmod(fake, 0o755)
        self.m.UFW = fake
        self.assertFalse(self.c.handle({"cmd": "status"})["game_port"]["open"])  # interface rule doesn't count
        self.assertTrue(self.c.handle({"cmd": "game_port", "open": True})["game_port"]["open"])
        self.c.handle({"cmd": "game_port", "open": True})   # already open: ufw not run again
        self.assertFalse(self.c.handle({"cmd": "game_port", "open": False})["game_port"]["open"])
        with open(calls) as f:
            self.assertEqual(f.read().splitlines(), [
                "allow proto tcp from 10.0.0.0/24 to any port 3000 comment Gairos tabletop",
                "delete allow proto tcp from 10.0.0.0/24 to any port 3000"])
        with self.assertRaises(ValueError):
            self.c.handle({"cmd": "game_port", "open": "yes"})
        self.m.UFW = f"{self.root}/missing-ufw"
        with self.assertRaisesRegex(ValueError, "failed"):
            self.c.handle({"cmd": "game_port", "open": True})
        os.remove(rules)
        self.assertIsNone(self.c.handle({"cmd": "status"})["game_port"]["open"])

    # --- Temperature control ---
    def cap(self):
        return self.sysint("devices/system/cpu/cpu0/cpufreq/scaling_max_freq") // 1000

    def simulate(self, seconds, load=True, plant=None):
        """Run temperature control against a model CPU: full load heats ~4.5 C per 100 MHz (76 C at
        3.8 GHz, as in the post-repaste sweep), 40 % of the rise through the die within ~1.5 s and
        60 % through the heatsink over ~2 min; readings are whole degrees with +-1.5 C noise.
        Returns [(time, reading C, cap MHz)] at every 0.5 s decision."""
        p = plant if plant is not None else self.plant
        rapl = f"{self.root}/sys/class/powercap/intel-rapl:0"
        out = []
        for _ in range(int(seconds / self.m.GOVERN_INTERVAL)):
            dt = self.m.GOVERN_INTERVAL
            p["t"] += dt
            rise = (76 + 0.045 * (self.cap() - 3800) - 35) if load else 10
            p["fast"] += (0.4 * rise - p["fast"]) * (1 - math.exp(-dt / 1.5))
            p["slow"] += (0.6 * rise - p["slow"]) * (1 - math.exp(-dt / 120))
            reading = round(35 + p["fast"] + p["slow"] + p["rng"].uniform(-1.5, 1.5))
            put(f"{self.hwmon}/temp1_input", reading * 1000)
            p["energy"] += round((0.03 * self.cap() if load else 10) * dt * 1e6)  # ~110-145 W loaded
            put(f"{rapl}/energy_uj", p["energy"])
            self.c.govern_once()
            out.append((p["t"], reading, self.cap()))
        return out

    def start_plant(self):
        self.plant = {"t": 1000.0, "fast": 6.0, "slow": 9.0, "energy": 1_000_000, "rng": random.Random(7)}
        patch = mock.patch.object(self.m.time, "monotonic", lambda: self.plant["t"])
        patch.start()
        self.addCleanup(patch.stop)

    def test_temp_control_settles_without_hunting(self):
        self.start_plant()
        self.c.handle({"cmd": "apply", "settings": {"temp_control": True, "temp_target_c": 85,
                                                    "min_clock_mhz": 3000, "max_clock_mhz": 4800}})
        self.assertEqual(self.cap(), 4800)  # switched on: starts at the ceiling
        trace = self.simulate(20 * 60)
        self.assertLess(max(r for _, r, _ in trace), 85 + 10)  # load-start overshoot stays brief and bounded
        last = [x for x in trace if x[0] > trace[-1][0] - 8 * 60]
        caps = {c for _, _, c in last}
        self.assertLessEqual(max(caps) - min(caps), 100, caps)  # settled: at most one step of dither
        mean = sum(r for _, r, _ in last) / len(last)
        self.assertTrue(85 - 4 <= mean <= 85 + 1, mean)
        self.assertEqual(self.c.handle({"cmd": "status"})["hw"]["max_clock_mhz"], self.cap())

        # A pause doesn't raise the cap, so the next load starts at the settled clock
        settled = self.cap()
        self.simulate(5 * 60, load=False)
        self.assertEqual(self.cap(), settled)
        self.assertEqual(self.c.temp_state, "light load, holding")

    def test_temp_control_floor_and_ceiling(self):
        self.start_plant()
        self.c.handle({"cmd": "apply", "settings": {"temp_control": True, "temp_target_c": 60,
                                                    "min_clock_mhz": 3500, "max_clock_mhz": 4100}})
        self.simulate(3 * 60)
        self.assertEqual(self.cap(), 3500)   # target unreachable: stops at the floor
        self.assertEqual(self.c.temp_state, "at floor")
        self.c.handle({"cmd": "apply", "settings": {"temp_target_c": 94}})
        self.assertEqual(self.cap(), 3500)   # still on: keeps its cap, then climbs slowly
        trace = self.simulate(10 * 60)
        self.assertEqual(self.cap(), 4100)   # target never reached: rises to the ceiling, 100 MHz per 15 s
        rises = [b - a for (_, _, a), (_, _, b) in zip(trace, trace[1:]) if b > a]
        self.assertEqual(set(rises), {100})
        self.assertEqual(self.c.temp_state, "at ceiling")
        self.c.handle({"cmd": "apply", "settings": {"max_clock_mhz": 3800}})
        self.assertEqual(self.cap(), 3800)   # a lower ceiling applies at once

    def test_temp_control_off_is_a_fixed_cap(self):
        self.start_plant()
        self.c.handle({"cmd": "apply", "settings": {"temp_control": True, "temp_target_c": 70,
                                                    "max_clock_mhz": 4800, "min_clock_mhz": 3000}})
        self.simulate(30)
        self.assertLess(self.cap(), 4800)
        put(f"{self.root}/sys/devices/system/cpu/cpu1/cpufreq/scaling_max_freq", "5300000")
        self.c.enforce_once()   # drift is measured against the chosen cap, not the ceiling
        self.assertEqual(self.sysint("devices/system/cpu/cpu1/cpufreq/scaling_max_freq") // 1000, self.cap())
        st = self.c.handle({"cmd": "apply", "settings": {"temp_control": False}})
        self.assertEqual(self.cap(), 4800)
        self.assertIsNone(st["hw"]["temp_control"])
        self.simulate(30)
        self.assertEqual(self.cap(), 4800)   # untouched while off
        self.c.enforce_once()
        self.assertEqual(self.cap(), 4800)

    def test_temp_control_without_sensor_holds(self):
        shutil.rmtree(self.hwmon)
        self.c.handle({"cmd": "apply", "settings": {"temp_control": True, "max_clock_mhz": 4400}})
        self.c.govern_once()
        st = self.c.handle({"cmd": "status"})
        self.assertEqual((st["hw"]["temp_control"], st["hw"]["hottest_c"]), ("no temperature sensor", None))
        self.assertEqual(self.cap(), 4400)

    def test_temp_control_validation(self):
        good = dict(self.m.INITIAL_DEFAULTS)
        for bad in ({"temp_control": "yes"}, {"temp_target_c": 59}, {"temp_target_c": 95},
                    {"min_clock_mhz": 3050}, {"min_clock_mhz": 900},
                    {"temp_control": True, "min_clock_mhz": 4000, "max_clock_mhz": 3900}):
            with self.assertRaises(ValueError, msg=bad):
                self.c.validate(dict(good, **bad))
        # Off, the floor isn't used, so it may sit above the cap
        self.c.validate(dict(good, temp_control=False, min_clock_mhz=4000, max_clock_mhz=3900))

    def test_settings_saved_before_later_additions_load(self):
        """Files saved before temperature control and the GPU clock ceiling existed: on, and no ceiling."""
        old = {k: v for k, v in self.m.INITIAL_DEFAULTS.items() if k not in self.m.ADDED_SETTINGS}
        os.makedirs(f"{self.root}/etc", exist_ok=True)
        for name, data in (("defaults.json", dict(old, max_clock_mhz=4400)),
                           ("modes.json", {"travel": dict(old, max_clock_mhz=3700)})):
            with open(f"{self.root}/etc/{name}", "w") as f:
                json.dump(data, f)
        c = self.m.Controller()
        for s in (c.defaults, c.modes["travel"]):
            self.assertEqual({k: s[k] for k in self.m.ADDED_SETTINGS}, self.m.ADDED_SETTINGS)
        self.assertEqual(c.modes["travel"]["max_clock_mhz"], 3700)
        self.assertFalse(c.all_modes()["factory"]["temp_control"])

    def test_socket_roundtrip(self):
        self.m.SOCKET_GROUP = ""
        threading.Thread(target=self.m.serve, args=(self.c,), daemon=True).start()
        for _ in range(50):
            if os.path.exists(os.environ["FANCTL_SOCKET"]):
                break
            time.sleep(0.02)
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(os.environ["FANCTL_SOCKET"])
            s.sendall(b'{"cmd": "apply", "settings": {"max_clock_mhz": 3950}}\n{"cmd": "status"}\n')
            f = s.makefile()
            bad, good = json.loads(f.readline()), json.loads(f.readline())
        self.assertFalse(bad["ok"])
        self.assertIn("multiple of 100", bad["error"])
        self.assertTrue(good["ok"])


if __name__ == "__main__":
    unittest.main()
