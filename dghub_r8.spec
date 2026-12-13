# -*- mode: python ; coding: utf-8 -*-
"""Windows onedir build for the DGHub SDK v1 entry."""
from pathlib import Path

ROOT = Path(SPECPATH)
NATIVE = ROOT / "experiments" / "native_state_monitor"
EXAMPLE = NATIVE / "custom_source_example"
DISTRIBUTION = "HELLDIVER_DGHub_R8"

analysis = Analysis(
    [str(ROOT / "dghub_r8_entry.py")],
    pathex=[str(ROOT), str(NATIVE), str(NATIVE / "icon_cnn")],
    binaries=[],
    datas=[
        (str(EXAMPLE / "自定义数据源指南.txt"), "custom_source_example"),
        (str(EXAMPLE / "demo_weapon_source.py"), "custom_source_example"),
    ],
    hiddenimports=[
        "native_session", "native_settings", "native_output", "native_hud",
        "icon_live", "icon_feedback", "red_box_counter", "template_matcher",
        "native_debug_gui", "src.settings_dialog", "src.ui_theme",
        "dghub_plugin.hotkey", "mss", "cv2", "numpy", "PIL.ImageTk",
        "tkinter", "websockets.asyncio.client",
    ],
    excludes=[
        "src.dglab_sender", "src.desktop_runtime", "src.firewall_access",
        "src.firewall_dialog", "websocket", "qrcode", "dxcam", "torch",
        "torchvision", "torchaudio", "scipy", "pandas", "matplotlib",
        "pytest", "IPython", "notebook",
    ],
)

modules = {name: Path(path) for name, path, _ in analysis.pure}
required = {
    "native_app", "native_session", "native_output", "src.feedback_mixer",
    "native_hud", "native_rules", "monitor", "dghub_native.manifest",
    "dghub_native.bridge", "dghub_native.transport", "native_rules_page",
    "icon_live", "template_matcher", "websockets.asyncio.client",
}
if missing := required - modules.keys():
    raise RuntimeError(f"Missing plugin modules: {', '.join(sorted(missing))}")
for name, directory in [(n, NATIVE) for n in ("native_app", "native_hud", "monitor", "native_rules",
                                               "native_output", "native_session", "native_rules_page")] + [
    ("src.feedback_mixer", ROOT / "src"), ("dghub_native.bridge", ROOT / "dghub_native"),
    ("dghub_native.manifest", ROOT / "dghub_native"), ("dghub_native.transport", ROOT / "dghub_native"),
]:
    if not modules[name].resolve().is_relative_to(directory.resolve()):
        raise RuntimeError(f"Unexpected source for {name}: {modules[name]}")

pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, [], exclude_binaries=True, name=DISTRIBUTION,
    console=False, upx=False, strip=False,
)
coll = COLLECT(
    exe, analysis.binaries, analysis.datas, name=DISTRIBUTION, upx=False, strip=False,
)
