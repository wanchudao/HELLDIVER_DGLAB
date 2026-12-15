# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import os
import shutil
import sys

ROOT = Path(SPECPATH)
NATIVE = ROOT / "experiments/native_state_monitor"
NODE = shutil.which("node")
BACKEND = ROOT / "official_v2/socket/v2/backend/src"
NODE_MODULES = ROOT / "packaging/backend/node_modules"
if not NODE:
    raise RuntimeError("Build requires Node.js on PATH")
if not (BACKEND / "managed.js").is_file() or not (NODE_MODULES / "ws/package.json").is_file():
    raise RuntimeError("Build from the source checkout after running npm ci --omit=dev --prefix packaging/backend")

sys.path.insert(0, str(NATIVE))
from native_ui import brand_image
sys.path.pop(0)
ICON = Path(workpath) / "helldiver_feedback.ico"
BRAND = os.environ.get("HELLDIVER_BRANDING_FILE")
brand_icon = brand_image(256, Path(BRAND).expanduser() if BRAND else None)
brand_icon.save(ICON)

optional_data = []
support_code = NATIVE / "wechat_support.png"
if support_code.is_file():
    optional_data.append((str(support_code), "."))
if BRAND:
    brand_asset = Path(workpath) / "branding.png"
    brand_icon.save(brand_asset)
    optional_data.append((str(brand_asset), "."))
HUD_DIR = os.environ.get("HELLDIVER_HUD_TEMPLATE_DIR")
if HUD_DIR:
    sys.path.insert(0, str(NATIVE / "icon_cnn"))
    from template_matcher import PARTS, load_templates
    sys.path.pop(0)
    template_root = Path(HUD_DIR).expanduser().resolve()
    load_templates(template_root)
    optional_data.extend((str(template_root / f"{part}.png"), "icon_cnn/templates")
                         for part in PARTS)

a = Analysis(
    [str(NATIVE / "native_app.py")],
    pathex=[str(ROOT), str(NATIVE), str(NATIVE / "icon_cnn")],
    binaries=[],
    datas=[(str(NATIVE / "custom_source_example/自定义数据源指南.txt"), "custom_source_example"),
           (str(NATIVE / "custom_source_example/demo_weapon_source.py"), "custom_source_example"),
           (str(BACKEND), "backend/src"),
           (str(NODE_MODULES), "backend/node_modules"),
           (NODE, "runtime"), *optional_data],
    hiddenimports=["native_session", "native_settings", "native_output", "native_hud",
                   "icon_live", "icon_feedback", "red_box_counter", "template_matcher",
                   "native_debug_gui", "src.settings_dialog", "src.desktop_runtime",
                   "src.firewall_dialog", "src.firewall_access", "src.ui_theme", "src.network_addresses",
                   "src.dglab_sender", "dghub_plugin.hotkey", "mss", "cv2", "numpy",
                   "qrcode", "PIL.ImageTk", "tkinter", "websocket"],
    hookspath=[], hooksconfig={}, runtime_hooks=[],
    excludes=["torch", "torchvision", "torchaudio", "scipy", "pandas", "matplotlib",
              "pytest", "IPython", "notebook", "dxcam", "websockets"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True,
          name="HELLDIVER_Native_Test", console=False, upx=False, strip=False, icon=str(ICON))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="HELLDIVER_Native_Test")
