"""Validate optional local visual resources with synthetic fixtures."""
from __future__ import annotations

from pathlib import Path
import queue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

import icon_live
import native_app
from native_ui import brand_image
import template_matcher


class TemplateResourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        environment = patch.dict("os.environ", {"HELLDIVER_HUD_TEMPLATE_DIR": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def write_templates(self, directory):
        directory.mkdir(parents=True)
        for index, part in enumerate(template_matcher.PARTS):
            image = Image.new("L", (48, 48))
            ImageDraw.Draw(image).rectangle((2, 2, 15 + index, 20), fill=180)
            image.save(directory / f"{part}.png")

    def test_frozen_layout_reads_bundled_or_external_templates(self):
        resource_root = self.root / "_internal"
        local = self.root / "icon_cnn" / "templates"
        bundled = resource_root / "icon_cnn" / "templates"
        self.write_templates(bundled)
        with patch.object(sys, "frozen", True, create=True), patch.object(
                sys, "_MEIPASS", str(resource_root), create=True), patch.object(
                sys, "executable", str(self.root / "program.exe")):
            self.assertEqual(template_matcher.template_directory(), bundled)
            templates = template_matcher.load_templates()
            self.assertEqual(set(templates), set(template_matcher.PARTS))
            self.assertTrue(all(image.shape == (48, 48) for image in templates.values()))
            local.mkdir(parents=True)
            self.assertEqual(template_matcher.template_directory(), local)
            with self.assertRaisesRegex(FileNotFoundError, "chest.png"):
                template_matcher.load_templates()

    def test_external_path_supports_unicode_and_rejects_wrong_size(self):
        external = self.root / "图标"
        self.write_templates(external)
        with patch.dict("os.environ", {"HELLDIVER_HUD_TEMPLATE_DIR": str(external)}):
            self.assertEqual(set(template_matcher.load_templates()), set(template_matcher.PARTS))
            Image.new("L", (64, 48)).save(external / "chest.png")
            with self.assertRaisesRegex(ValueError, "chest.png"):
                template_matcher.load_templates()

    def test_missing_template_in_direct_reader_closes_capture(self):
        capture = Mock()
        with patch.dict("os.environ", {"HELLDIVER_HUD_TEMPLATE_DIR": str(self.root)}):
            with self.assertRaisesRegex(FileNotFoundError, "chest.png"):
                icon_live.LiveIconReader(capture=capture)
        capture.close.assert_called_once()

    def test_worker_keeps_reading_without_optional_templates(self):
        worker = native_app.SessionWorker({"icons": True}, False, queue.Queue())
        session = Mock()
        session.state = SimpleNamespace(session=1, generation=1, seq=1)
        session.last_commands = []
        session.custom_source = None
        worker.post = Mock(side_effect=lambda kind, _: worker.cancelled.set() if kind == "snapshot" else None)
        with patch("native_settings.output_config", return_value={}), patch(
                "native_output.NativeMockFeedbackBridge"), patch(
                "native_session.NativeSession", return_value=session) as create_session, patch(
                "icon_live.load_templates", side_effect=FileNotFoundError("chest.png")), patch(
                "icon_live.LiveIconReader") as live_reader, self.assertLogs(level="WARNING"):
            worker.run()
        live_reader.assert_not_called()
        self.assertIsNone(create_session.call_args.kwargs["icon_reader"])
        session.poll.assert_called_once()
        session.close.assert_called_once()
        snapshots = [call.args[1] for call in worker.post.call_args_list if call.args[0] == "snapshot"]
        self.assertEqual(snapshots[0]["icon_asset_status"], native_app._ICON_UNAVAILABLE)

    def test_branding_renders_without_any_external_image(self):
        image = brand_image(64)
        self.assertEqual((image.mode, image.size), ("RGBA", (64, 64)))
        self.assertEqual(image.getpixel((0, 0))[3], 0)
        self.assertEqual(image.getpixel((31, 31))[3], 255)


if __name__ == "__main__":
    unittest.main()
