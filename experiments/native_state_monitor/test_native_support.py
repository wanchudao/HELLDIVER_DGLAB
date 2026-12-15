"""Offline coverage for the optional support page and the built-in guide."""
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from PIL import Image

import native_ui
from native_app import NativeApp


class NativeSupportTest(unittest.TestCase):
    def test_local_image_and_guide_do_not_start_a_session(self):
        with tempfile.TemporaryDirectory() as folder, patch("dghub_plugin.hotkey.RegisteredF8Hotkey") as hotkey:
            hotkey.return_value.consume.return_value = False
            path = Path(folder) / "sample.png"
            root = tk.Tk()
            root.withdraw()
            with patch.object(native_ui, "SUPPORT_CODE", path):
                self.assertIsNone(native_ui.support_image(root))
                path.write_bytes(b"invalid")
                self.assertIsNone(native_ui.support_image(root))
                Image.new("RGB", (100, 120)).save(path)
                self.assertIsNone(native_ui.support_image(root))
                Image.new("RGB", (380, 380)).save(path)
                app = NativeApp(root, Path(folder) / "settings.json", autodetect=False)
                try:
                    self.assertEqual(app.active_page, "overview")
                    button = app.nav_buttons["support"]
                    button.invoke()
                    self.assertEqual(app.active_page, "support")
                    self.assertEqual(app.pages["support"].support_image.width(), 190)
                    app.begin_guide()
                    button.invoke()
                    self.assertEqual(app.active_page, "overview")
                    self.assertTrue(button.instate(["disabled"]))
                    app.finish_guide()
                    self.assertEqual(app.active_page, "support")
                    self.assertFalse(button.instate(["disabled"]))
                    app.navigate("sources")
                    self.assertIsNone(app.qr_image)
                    self.assertIsNone(app.worker)
                finally:
                    app.close()
                    root.mainloop()
