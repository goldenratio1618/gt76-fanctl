#!/usr/bin/env python3
"""Tests for tools/keyboard.py's report building (no hardware touched)."""
import argparse
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("keyboard", os.path.join(HERE, "..", "tools", "keyboard.py"))
kb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kb)


class KeyboardTest(unittest.TestCase):
    def test_parse_color(self):
        self.assertEqual(kb.parse_color("#00aaff"), (0, 170, 255))
        for bad in ("fff", "gg0000"):
            with self.assertRaises(argparse.ArgumentTypeError):
                kb.parse_color(bad)

    def test_static_reports(self):
        colors = {4: (1, 2, 3), 44: (9, 8, 7)}   # A and Space (green this low is sent unchanged)
        reports = kb.static_reports(colors)
        self.assertEqual([r[2] for r in reports], list(kb.REGIONS))
        for r in reports:
            self.assertEqual(len(r), kb.FEATURE)
            self.assertEqual(r[:2], bytes([0x0E, 0x00]))
            self.assertEqual(r[-2:], bytes([0x08, 0x39]))
            keys = kb.REGIONS[r[2]]
            self.assertLessEqual(len(keys), 42)
            for i, key in enumerate(keys):  # color (off unless given), static mode, usage ID
                frag = r[4 + 12 * i:16 + 12 * i]
                self.assertEqual((frag[:3], frag[9], frag[11]), (bytes(colors.get(key, (0, 0, 0))), 0x01, key))
            self.assertFalse(any(r[4 + 12 * len(keys):-2]))  # unused slots are empty

    def test_green_correction(self):
        self.assertEqual(kb.correct_color((255, 255, 255)), (255, 140, 255))
        self.assertEqual(kb.correct_color((255, 128, 0))[1], 93)
        self.assertEqual(kb.correct_color((0, 0, 0)), (0, 0, 0))
        greens = [kb.correct_color((0, g, 0))[1] for g in range(256)]
        self.assertEqual(greens, sorted(greens))                # never reverses
        self.assertTrue(all(out <= g for g, out in enumerate(greens)))  # never boosts

    def test_gradient_follows_key_positions(self):
        self.assertEqual(len(kb.KEY_POSITIONS), 102)
        self.assertTrue(set(kb.KEY_POSITIONS) <= {k for keys in kb.REGIONS.values() for k in keys})
        g = kb.gradient_colors([(255, 0, 0), (0, 0, 255)])
        self.assertEqual(g[41], (255, 0, 0))    # Esc: the leftmost key
        self.assertEqual(g[88], (0, 0, 255))    # keypad Enter: the rightmost key
        self.assertGreater(g[20][0], g[19][0])  # Q is redder than P
        self.assertEqual(set(kb.gradient_colors([(5, 6, 7)]).values()), {(5, 6, 7)})

    def test_presets(self):
        self.assertEqual(len(kb.PRESETS), 8)
        for name in kb.PRESETS:
            reports = kb.preset_reports(name)
            self.assertTrue(all(r[0] in kb.ALLOWED_FEATURES for r in reports), name)
            self.assertEqual({r[2] for r in reports if r[0] == 0x0E}, set(kb.REGIONS), name)  # every key assigned
        # drain assigns only one region itself, so the base preset goes first
        self.assertEqual(kb.preset_reports("drain")[:len(kb.PRESETS["default"])], kb.PRESETS["default"])

    def test_reports_for(self):
        self.assertEqual(kb.reports_for({"preset": "aqua"}), kb.preset_reports("aqua"))
        self.assertEqual(kb.reports_for({"stops": [[0, 0, 0]]}), kb.static_reports({}))

    def test_unknown_report_refused(self):
        k = kb.Keyboard.__new__(kb.Keyboard)
        k.fd = -1
        with self.assertRaises(AssertionError):
            k.feature(bytes([0xF1, 0x00]))


if __name__ == "__main__":
    unittest.main()
