"""Display preferences and HUD updates without creating a window."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from native_hud import HudState
from native_overlay import NativeOverlay
import native_settings


class OverlaySettingsTests(unittest.TestCase):
    def test_legacy_modes_and_new_explicit_preference(self):
        log = str(ROOT / "chef.log")
        for legacy, expected in (("compact", "compact"), ("standard", "full"), ("streamer", "full")):
            with self.subTest(legacy=legacy):
                settings = native_settings.validate({"log_path": log, "mode": legacy})
                self.assertEqual(settings["overlay_mode"], expected)
                self.assertEqual(settings["mode"], legacy)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            native_settings.save(path, {"log_path": log, "mode": "compact", "overlay_mode": "off"})
            self.assertEqual(native_settings.load(path)["overlay_mode"], "off")
        with self.assertRaisesRegex(ValueError, "悬浮 HUD"):
            native_settings.validate({"log_path": log, "overlay_mode": []})


class NativeOverlayTests(unittest.TestCase):
    @patch("native_overlay._apply_clickthrough")
    @patch("native_overlay.tk.Label")
    @patch("native_overlay.tk.Toplevel")
    def test_switch_close_reopen_and_skip_unchanged(self, toplevel, label, clickthrough):
        overlay = NativeOverlay(Mock())
        settings = dict(native_settings.defaults(), overlay_mode="off")
        state = HudState(valid=True, hp_pct=75, stamina_pct=42, stim_current=2,
                         levels=(3, 3, 3, 3, 3), icon_count=1)

        overlay.update(settings, state, "反馈运行中")
        toplevel.assert_not_called()
        settings["overlay_mode"] = "compact"
        overlay.update(settings, state, "反馈运行中")
        compact = label.return_value.configure.call_args.kwargs["text"]
        self.assertEqual(compact, "反馈运行中\nHP 75%   体力 42%   治疗针 2")
        clickthrough.assert_called_once_with(toplevel.return_value)
        label.return_value.configure.reset_mock()
        overlay.update(settings, replace(state, seq=2), "反馈运行中")
        label.return_value.configure.assert_not_called()

        overlay.update(settings, replace(state, valid=False), "反馈暂停")
        self.assertEqual(label.return_value.configure.call_args.kwargs["text"],
                         "反馈暂停\nHP —   体力 —   治疗针 —")
        settings["overlay_mode"] = "full"
        overlay.update(settings, state, "反馈运行中")
        toplevel.assert_called_once()
        full = label.return_value.configure.call_args.kwargs["text"]
        self.assertIn("部位状态", full)
        self.assertNotIn("TIER", full)
        self.assertIn("DEBUFF 1", full)
        overlay.update(settings, replace(state, zone_wide="ffffffffff700fff"), "反馈运行中")
        self.assertIn("右臂断伤 · 左腿断伤", label.return_value.configure.call_args.kwargs["text"])
        settings["overlay_mode"] = "off"
        overlay.update(settings, state, "反馈运行中")
        toplevel.return_value.destroy.assert_called_once()
        settings["overlay_mode"] = "compact"
        overlay.update(settings, state, "反馈运行中")
        self.assertEqual(toplevel.call_count, 2)
        self.assertEqual(label.return_value.configure.call_args.kwargs["text"], compact)
        overlay.update(settings, None, "")
        self.assertEqual(toplevel.return_value.destroy.call_count, 2)
