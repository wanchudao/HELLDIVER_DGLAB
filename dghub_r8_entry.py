"""DGHub SDK v1 entry for the HELLDIVER DG-LAB R8 feedback window."""

from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
from pathlib import Path
import sys
import tempfile


NATIVE_SOURCE = Path(__file__).resolve().parent / "experiments" / "native_state_monitor"
if NATIVE_SOURCE.is_dir():
    sys.path.insert(0, str(NATIVE_SOURCE))


def profile_directory() -> Path:
    local_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_data) if local_data else Path.home() / "AppData" / "Local"
    return base / "HELLDIVER_DGLAB" / "DGHub" / "r8"


def check_environment() -> int:
    missing = []
    for name in ("tkinter", "PIL.ImageTk", "websockets", "native_app", "native_session",
                 "dghub_native.transport", "dghub_native.bridge"):
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    try:
        from icon_live import load_templates
        local_templates = profile_directory() / "icon_cnn" / "templates"
        use_local = local_templates.is_dir() and not os.environ.get("HELLDIVER_HUD_TEMPLATE_DIR")
        load_templates(local_templates if use_local else None)
        icon_status = "ready"
    except (ImportError, OSError, ValueError):
        icon_status = "unavailable"
    print(json.dumps({"ready": not missing, "missing": missing,
                      "optional": {"hud_templates": icon_status}}, ensure_ascii=False))
    return 2 if missing else 0


def run_window(profile: Path, gateway=None) -> int:
    import tkinter as tk

    from native_app import NativeApp

    root = tk.Tk()
    failed = False
    gateway_closed = False

    def close_gateway():
        nonlocal gateway_closed
        if gateway is not None and not gateway_closed:
            gateway_closed = True
            gateway.close()

    try:
        app = NativeApp(root, profile / "native_settings.json", dghub=True, gateway=gateway,
                        on_closed=close_gateway, autodetect=gateway is not None)

        def callback_error(kind, value, traceback):
            nonlocal failed
            failed = True
            logging.error("DGHub UI callback failed", exc_info=(kind, value, traceback))
            app.close()
            root.after_idle(app.poll)

        root.report_callback_exception = callback_error
        if gateway is None:
            root.after(600, app.close)
        else:
            gateway.start()
        root.mainloop()
    finally:
        close_gateway()
        try:
            root.destroy()
        except tk.TclError:
            pass

    if gateway is not None and gateway.error:
        logging.error("DGHub session ended: %s", gateway.error)
        failed = True
    return 2 if failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check imports without connecting to DGHub")
    mode.add_argument("--smoke", action="store_true", help="Open the DGHub UI without starting a reader or connection")
    args = parser.parse_args(argv)
    if args.check:
        return check_environment()
    if args.smoke:
        with tempfile.TemporaryDirectory(prefix="helldiver-dghub-smoke-") as scratch:
            return run_window(Path(scratch))

    try:
        profile = profile_directory()
        logs = profile / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=logs / "native_app.log", encoding="utf-8", level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        from dghub_native.transport import DGHubGateway, HostEnvironment
        return run_window(profile, DGHubGateway(HostEnvironment.from_environ()))
    except Exception:
        logging.exception("Unable to start HELLDIVER DG-LAB for DGHub")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
