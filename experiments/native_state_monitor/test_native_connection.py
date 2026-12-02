"""Connection entry regressions with hidden Tk windows and no real transport."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import queue
import sys
import tempfile
import tkinter as tk
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import native_app
import native_settings
from src.network_addresses import NetworkAddress


class FakeWorker:
    def __init__(self, settings, hardware, messages):
        self.settings = copy.deepcopy(settings)
        self.hardware = hardware
        self.messages = messages
        self.commands = queue.Queue()
        self.alive = False
        self.stop_called = False

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def stop(self):
        self.stop_called = True
        self.alive = False


class NativeConnectionTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.hotkey = mock.Mock(ready=True)
        self.hotkey.consume.return_value = False
        self.hotkey_patch = mock.patch("dghub_plugin.hotkey.RegisteredF8Hotkey", return_value=self.hotkey)
        self.worker_patch = mock.patch.object(native_app, "SessionWorker", side_effect=FakeWorker)
        self.hotkey_patch.start()
        self.worker_factory = self.worker_patch.start()
        self.app = native_app.NativeApp(self.root, Path(self.folder.name) / "settings.json", autodetect=False)

    def tearDown(self):
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()
        self.worker_patch.stop()
        self.hotkey_patch.stop()
        self.folder.cleanup()

    def supply_networks(self):
        choices = [NetworkAddress("Ethernet", "192.168.1.20", 3, True),
                   NetworkAddress("Wi-Fi", "192.168.2.30", 7, True)]
        self.app.messages.put(("networks", (choices, None, None)))
        self.app.poll()
        return choices

    def test_idle_startup_leaves_connect_entry_available_and_creates_no_worker(self):
        self.supply_networks()
        # Exercise the scheduled startup period that formerly launched preview.
        self.root.after(250, self.root.quit)
        self.root.mainloop()
        self.worker_factory.assert_not_called()
        self.assertIsNone(self.app.worker)
        self.assertEqual(str(self.app.connect_button.cget("state")), "normal")
        self.assertEqual(self.app.connect_button.cget("text"), "连接 APP")
        self.assertEqual(self.app.qr_label.cget("text"), "连接后显示配对码")

    def test_connect_button_uses_selected_adapter_and_locks_connection_controls(self):
        choices = self.supply_networks()
        self.app.network.current(1)
        self.app.connect_button.invoke()
        worker = self.app.worker
        self.assertTrue(worker.hardware)
        self.assertTrue(worker.is_alive())
        self.assertEqual(worker.settings["qr_host"], choices[1].address)
        self.assertEqual(str(self.app.network.cget("state")), "disabled")
        self.assertEqual(str(self.app.connect_button.cget("state")), "disabled")
        self.assertEqual(str(self.app.preview_button.cget("state")), "disabled")
        self.assertIn("反馈保持暂停", self.app.notice.get())

    def test_preview_button_needs_no_adapter_and_never_requests_hardware(self):
        self.app.preview_button.invoke()
        self.assertFalse(self.app.worker.hardware)
        self.assertEqual(self.app.qr_label.cget("text"), "仅测试识别，无需扫码")

    def test_stop_invalidates_qr_immediately_and_drops_late_qr(self):
        from PIL import Image

        self.supply_networks()
        self.app.connect_button.invoke()
        self.app.messages.put(("qr", Image.new("1", (240, 240))))
        self.app.poll()
        self.assertIsNotNone(self.app.qr_image)
        self.app.stop_button.invoke()
        self.assertTrue(self.app.worker.stop_called)
        self.assertIsNone(self.app.qr_image)
        self.assertIn("二维码已失效", self.app.qr_label.cget("text"))
        self.app.messages.put(("qr", "late-qr-must-not-return"))
        self.app.messages.put(("stopped", None))
        self.app.poll()
        self.assertIsNone(self.app.qr_image)
        self.assertIsNone(self.app.worker)
        self.assertEqual(str(self.app.connect_button.cget("state")), "normal")

    def test_network_refresh_result_preserves_previous_adapter(self):
        choices = self.supply_networks()
        self.app.messages.put(("networks", (list(reversed(choices)), (7, "192.168.2.30"), None)))
        self.app.poll()
        self.assertEqual(self.app.network.current(), 0)
        self.assertEqual(self.app.network.get(), choices[1].label)

    def test_overlay_explicitly_shows_paused_or_running_feedback(self):
        from native_hud import HudState
        self.supply_networks()
        self.app.connect_button.invoke()
        snapshot = {"state": HudState(valid=True, hp_pct=100), "outputs": {}, "commands": [],
                    "bridge": {"enabled": False, "paired": True}}
        self.assertTrue(self.app.toggle_button.instate(("disabled",)))
        with mock.patch.object(self.app.overlay, "update") as overlay:
            self.app.show_state(snapshot)
            self.assertEqual(overlay.call_args.args[2], "反馈已暂停 · F8 开始")
            self.assertFalse(self.app.toggle_button.instate(("disabled",)))
            snapshot["bridge"]["enabled"] = True
            self.app.show_state(snapshot)
            self.assertEqual(overlay.call_args.args[2], "反馈已开启 · F8 暂停")
            self.app.set_overlay_mode("off")
            self.assertEqual(overlay.call_args.args[0]["overlay_mode"], "off")
            self.assertFalse(self.app.worker.stop_called)
        self.assertEqual(native_settings.load(self.app.settings_path)["overlay_mode"], "off")

    def test_same_live_snapshot_does_not_write_to_controls_or_readouts_again(self):
        from native_hud import HudState

        snapshot = {"state": HudState(valid=True, hp_pct=90), "outputs": {},
                    "bridge": {"enabled": False, "paired": False}}
        self.app.set_overlay_mode("off")
        self.app.show_state(snapshot)
        with mock.patch.object(self.app.session_label, "configure") as session, \
             mock.patch.object(self.app.feedback_page, "update_controls") as editor, \
             mock.patch.object(self.app.readouts["hp"], "set") as hp:
            self.app.show_state(snapshot)
        for call in (session, editor, hp):
            call.assert_not_called()

    def test_hp_page_saves_draft_without_running_a_simulator(self):
        page = self.app.hp_page
        page.set_preset(native_settings.demo_preset())
        self.app.navigate("rules")
        self.assertFalse(hasattr(page, "preview"))
        page._fields["drop", "duration"][0].set("1.2")
        page.save()
        self.assertEqual(native_settings.load(self.app.settings_path)["hp_feedback"]["drop"]["duration"], 1.2)
        self.assertTrue(self.app.toggle_button.instate(("disabled",)))
        self.worker_factory.assert_not_called()

    def test_built_in_switches_save_and_rule_index_opens_editor(self):
        self.app.navigate("feedback")
        switch = self.app.feedback_page.switches["limb"][1]
        switch.invoke()
        saved = native_settings.load(self.app.settings_path)
        self.assertEqual(saved["legacy_feedback"], {"limb": False, "stim": True, "death": True})
        self.app.open_custom_rules("weapon")
        self.assertEqual(self.app.active_page, "custom")
        self.assertEqual(self.app.custom_rules_page._draft["conditions"][0]["field"],
                         "weapon.recoilless.chamber_empty")
        self.worker_factory.assert_not_called()

    def test_global_playback_page_saves_independent_settings_and_shows_selected_rule(self):
        from native_priority_page import _STRENGTH, _INTERRUPTION
        from src.playback_priority import playback_order

        self.app.navigate("priority")
        page = self.app.priority_page
        self.root.attributes("-alpha", 0.0)
        self.root.deiconify()
        self.root.update_idletasks()
        default_order = playback_order({})
        self.assertEqual(page.tree.get_children(), tuple(default_order))
        self.assertEqual(page.tree["columns"], ("drag", "title", "state"))
        self.assertFalse(page.enabled.get())
        page.enable_check.invoke()
        page.strength.set(_STRENGTH["max"])
        _, start, _, height = page.tree.bbox("builtin.hp_drop")
        _, top, _, _ = page.tree.bbox(default_order[0])
        page.tree.event_generate("<ButtonPress-1>", x=30, y=start + height // 2)
        page.tree.event_generate("<B1-Motion>", x=30, y=top + 3)
        page.tree.event_generate("<ButtonRelease-1>", x=30, y=top + 3)
        self.root.update_idletasks()
        self.assertEqual(page.tree.get_children()[0], "builtin.hp_drop")
        self.assertEqual(page.tree.selection(), ("builtin.hp_drop",))
        page._select_rule(force=True)
        page.interruption.set(_INTERRUPTION["queue"])
        page.select_channel("B")
        self.assertEqual(page.tree.get_children(), tuple(default_order))
        page.strength.set(_STRENGTH["priority"])
        page.save_button.invoke()
        saved = native_settings.load(self.app.settings_path)["playback_priority"]
        self.assertTrue(saved["enabled"])
        self.assertEqual(saved["A"]["strength"], "max")
        self.assertEqual(saved["A"]["order"][0], "builtin.hp_drop")
        self.assertEqual(saved["A"]["rules"]["builtin.hp_drop"], {"interruption": "queue"})
        self.assertEqual(saved["B"]["strength"], "priority")
        self.assertEqual(saved["B"]["order"], default_order)
        page.select_channel("A")
        page.reset_button.invoke()
        self.assertEqual(page.tree.get_children(), tuple(default_order))
        self.app.show_output({"A": {"strength": 20, "rule_id": "builtin.hp_drop"}}, hardware=True)
        self.assertIn("掉血短提示", self.app.output_values["A"][1].get())
        self.app.preview_button.invoke()
        self.assertTrue(page.save_button.instate(("disabled",)))

    def test_custom_source_selection_persists_without_starting_a_session(self):
        manifest = Path(self.folder.name) / "example.json"
        manifest.write_text(json.dumps(dict(schema=1, id="example", name="Example", snapshot="rounds.json",
                                            fields={"rounds": {"type": "integer", "label": "Rounds"}})),
                            encoding="utf-8")
        with mock.patch("tkinter.filedialog.askopenfilename", return_value=str(manifest)):
            self.app.choose_custom_source()
        self.assertEqual(native_settings.load(self.app.settings_path)["custom_source_path"], str(manifest))
        self.app.open_custom_rules("external")
        self.assertEqual(self.app.custom_rules_page._draft["conditions"][0]["field"], "custom.example.rounds")
        with mock.patch("tkinter.messagebox.showerror") as error:
            self.app.set_custom_source(str(manifest.with_name("missing.json")))
        error.assert_called_once()
        self.assertEqual(self.app.custom_path.get(), str(manifest))
        self.app.custom_clear.invoke()
        self.assertEqual(native_settings.load(self.app.settings_path)["custom_source_path"], "")
        self.worker_factory.assert_not_called()

    def test_guide_uses_demo_drafts_and_restores_unsaved_rule(self):
        page = self.app.hp_page
        page._fields["drop", "duration"][0].set("1.4")
        self.app.begin_guide()
        self.app.navigate("rules")
        try:
            self.assertTrue(self.app.guide_running)
            self.assertEqual(page._fields["drop", "duration"][0].get(), "0.65")
            self.assertTrue(page.save_button.instate(("disabled",)))
            self.app.finish_guide()
            self.assertFalse(self.app.guide_running)
            self.assertEqual(page._fields["drop", "duration"][0].get(), "1.4")
            self.assertEqual(self.app.active_page, "overview")
            saved = native_settings.load(self.app.settings_path)
            self.assertTrue(saved["guide_seen"])
            self.assertIsNone(saved["hp_feedback"])
        finally:
            page.deactivate()


class FirewallHelperEntryTests(unittest.TestCase):
    def test_helper_dispatches_before_tk_mutex_or_logs(self):
        with mock.patch.object(sys, "argv", ["native_app", "--firewall-helper", "configure"]), \
             mock.patch("src.firewall_access.run_helper", return_value=17) as helper, \
             mock.patch("tkinter.Tk") as make_root, \
             mock.patch("ctypes.WinDLL") as windll, \
             mock.patch.object(Path, "mkdir") as mkdir:
            self.assertEqual(native_app.main(), 17)
        helper.assert_called_once_with("configure")
        make_root.assert_not_called()
        windll.assert_not_called()
        mkdir.assert_not_called()


class SessionWorkerThreadTests(unittest.TestCase):
    def test_stop_only_cancels_and_leaves_output_cleanup_to_worker(self):
        worker = native_app.SessionWorker(native_settings.defaults(), False, queue.Queue())
        worker.session = mock.Mock()
        worker.stop()
        self.assertTrue(worker.cancelled.is_set())
        worker.session.bridge.stop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
