"""Regression checks for creating conditions through the desktop editor."""

import json
from pathlib import Path
import tempfile
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import native_settings
from native_rules_page import CustomRulesPage


class CustomRulesPageTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.addCleanup(self.root.destroy)
        self.root.withdraw()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "settings.json"
        self.app = SimpleNamespace(settings=native_settings.load(self.path), guide_running=False,
                                   custom_path=tk.StringVar(master=self.root), is_running=lambda: False)
        self.app.save_settings = self._save_settings
        self.page = CustomRulesPage(self.root, self.app)

    def _save_settings(self, settings):
        native_settings.save(self.path, settings)
        self.app.settings = native_settings.load(self.path)

    def _choose_field(self, row, field):
        row._field_var.set(next(label for label, key in row._labels.items() if key == field))
        row._field_changed(None)

    def test_hp_field_switch_keeps_comparator_and_added_number_requires_input(self):
        self.page.new_button.invoke()
        row = self.page._conditions[0]
        self.assertEqual(row.collect(), {"field": "hp.percent", "operator": "lt", "value": 25})
        self.assertFalse(self.page._hp_zero_note.winfo_manager())
        self._choose_field(row, "stamina.percent")
        self._choose_field(row, "hp.percent")
        self.assertEqual(row.collect(), {"field": "hp.percent", "operator": "lt", "value": 25})

        row.operator_box.current(0)
        row._value.set("0")
        self._choose_field(row, "stamina.percent")
        self._choose_field(row, "hp.percent")
        self.assertEqual(row.collect(), {"field": "hp.percent", "operator": "eq", "value": 0})
        self.assertEqual(self.page._hp_zero_note.winfo_manager(), "pack")

        self.page._add_button.invoke()
        self.page._save_button.invoke()
        self.assertIn("条件值", self.page.notice.get())
        self.assertFalse(self.path.exists())
        self._choose_field(self.page._conditions[1], "player.dead")
        self.assertFalse(self.page._hp_zero_note.winfo_manager())

    def test_hidden_duration_does_not_block_save_and_saved_rule_can_be_reopened(self):
        page = self.page
        page.focus_category("stim")
        page.new_button.invoke()
        page._controls["duration"].set("1.2")
        page._save_button.invoke()
        original, = native_settings.load(self.path)["feedback_rules"]

        page._controls["duration"].set("错误")
        page._save_button.invoke()
        self.assertIn("播放时长", page.notice.get())
        self.assertEqual(native_settings.load(self.path)["feedback_rules"], [original])
        page._controls["mode"].set("条件成立期间持续")
        page._update_mode()
        self.assertFalse(page._advanced["duration"].winfo_manager())
        page._save_button.invoke()
        saved, = native_settings.load(self.path)["feedback_rules"]
        self.assertEqual((saved["mode"], saved["duration"]), ("sustain", 1.2))

        page.duplicate()
        page._controls["name"].set("编辑中的副本")
        with patch("native_rules_page.messagebox.askyesno", return_value=False):
            page._tree.selection_set(saved["id"])
            page._select_saved(None)
        self.assertEqual(page._controls["name"].get(), "编辑中的副本")
        page._save_button.invoke()
        original, duplicate = native_settings.load(self.path)["feedback_rules"]
        self.assertNotEqual(duplicate["id"], original["id"])
        self.assertFalse(duplicate["enabled"])
        self.assertEqual(duplicate["conditions"], original["conditions"])

        self.app.settings = native_settings.load(self.path)
        reopened = CustomRulesPage(self.root, self.app)
        reopened._tree.selection_set(duplicate["id"])
        reopened._select_saved(None)
        with patch("native_rules_page.messagebox.askyesno", return_value=True):
            reopened._delete_button.invoke()
        self.assertEqual(native_settings.load(self.path)["feedback_rules"], [original])

    def test_leg_break_rule_roundtrips_native_choices_without_legacy_tiers(self):
        page = self.page
        page.focus_category("limb")
        page.new_button.invoke()
        self.assertFalse(page._enabled.get())
        row = page._conditions[0]
        self.assertEqual(row.field, "limb.leg_break")
        self.assertEqual(row._value.get(), "双腿")
        self.assertEqual(set(row._values_by_label), {"未断", "单腿", "双腿"})
        self.assertFalse(any(k.endswith(".tier") for k in row._labels.values()))
        self._choose_field(row, "limb.any_leg_broken")
        self.assertIs(row.collect()["value"], True)
        self._choose_field(row, "limb.leg_break")
        row._value.set("单腿")
        page._enabled.set(True)
        page._save_button.invoke()
        rule, = native_settings.load(self.path)["feedback_rules"]
        self.assertTrue(rule["enabled"])
        self.assertEqual(rule["mode"], "sustain")
        self.assertEqual(rule["conditions"], [dict(field="limb.leg_break", operator="eq", value="single")])

    def test_zero_injury_fields_can_be_selected_and_saved(self):
        page = self.page
        page.focus_category("limb")
        page.new_button.invoke()
        expected = ["limb.arm_right.broken", "limb.arm_left.broken", "limb.leg_left.broken",
                    "limb.leg_right.broken", "limb.chest.bleeding", "limb.any_arm_broken"]
        for i, key in enumerate(expected):
            if i:
                page._add_button.invoke()
            row = page._conditions[i]
            self._choose_field(row, key)
            self.assertIs(row.collect()["value"], True)
        page._enabled.set(True)
        page._save_button.invoke()
        rule, = native_settings.load(self.path)["feedback_rules"]
        self.assertEqual([c["field"] for c in rule["conditions"]], expected)
        self.assertTrue(rule["enabled"])

    def test_weapon_rule_uses_real_catalog_and_persists_conditions_and_playback(self):
        self.page.focus_category("weapon")
        self.page.new_button.invoke()
        self.assertFalse(self.page._enabled.get())
        self.page._enabled.set(True)
        self.page._controls["duration"].set("1.2")
        self.page._controls["strength_b"].set("17.5")
        self.page._add_button.invoke()
        row = self.page._conditions[1]
        self._choose_field(row, "weapon.kind")
        row._value.set("无后坐力炮")
        self.page._save_button.invoke()

        rule, = self.app.settings["feedback_rules"]
        self.assertEqual(rule["conditions"], [
            {"field": "weapon.recoilless.chamber_empty", "operator": "eq", "value": True},
            {"field": "weapon.kind", "operator": "eq", "value": "recoilless"},
        ])
        self.assertTrue(rule["enabled"])
        self.assertEqual((rule["duration"], rule["strength_b"]), (1.2, 17.5))
        self.assertTrue(self.page._tree.exists(rule["id"]))

    def test_external_manifest_field_is_typed_and_available_on_return(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "source.json"
            manifest.write_text(json.dumps({
                "schema": 1, "id": "demo", "name": "Demo", "snapshot": "state.json",
                "fields": {"held": {"label": "Held", "type": "boolean"}},
            }), encoding="utf-8")
            self.app.custom_path.set(str(manifest))
            self.page.focus_category("external")
            self.page.new_button.invoke()
            self.page._save_button.invoke()
            rule, = self.app.settings["feedback_rules"]
            self.assertEqual(rule["conditions"], [
                {"field": "custom.demo.held", "operator": "eq", "value": True},
            ])
            self.app.custom_path.set("")
            self.page.activate()
            self.assertIn("当前不可用", self.page._conditions[0]._field_var.get())
            self.assertEqual(self.page._conditions[0].collect(), rule["conditions"][0])


if __name__ == "__main__":
    unittest.main()
