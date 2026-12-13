"""Build a Windows onedir DGHub plugin and package its importable ZIP."""

import argparse
import hashlib
from importlib.metadata import distribution
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent
ENTRY = "HELLDIVER_DGHub_R8.exe"
PLUGIN_ID = "helldiver_dglab_r8"
RUNTIME_DISTRIBUTIONS = ("PyInstaller", "websockets", "opencv-python", "numpy", "mss", "Pillow")


def copy_runtime_licenses(bundle):
    target = bundle / "LICENSES"
    for project in RUNTIME_DISTRIBUTIONS:
        installed = distribution(project)
        files = [
            entry for entry in installed.files or ()
            if entry.parts[0].endswith(".dist-info")
            and ("licenses" in entry.parts or entry.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")))
        ]
        if not files:
            raise FileNotFoundError(f"Missing licensing metadata in {project}")
        for entry in files:
            destination = target / project / Path(*entry.parts[1:])
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(installed.locate_file(entry), destination)
    python_license = target / "Python" / "LICENSE.txt"
    python_license.parent.mkdir(parents=True)
    shutil.copyfile(Path(sys.base_prefix) / "LICENSE.txt", python_license)
    for project in ("tcl", "tk"):
        license_path = target / project / "license.terms"
        license_path.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "runtime_licenses" / project / "license.terms", license_path)


def read_manifest():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    if (manifest.get("id"), manifest.get("entry"), manifest.get("sdk")) != (PLUGIN_ID, ENTRY, "1"):
        raise ValueError("Unexpected plugin manifest id, entry or SDK")
    from dghub_native.manifest import manifest as sdk_manifest
    if manifest != sdk_manifest():
        raise ValueError("The import manifest must match the SDK handshake")
    version = manifest.get("version")
    if not isinstance(version, str) or any(not item.isdecimal() for item in version.split(".")) \
            or len(version.split(".")) != 3:
        raise ValueError("Plugin version must be three dot-separated nonnegative integers")
    return manifest


def package(bundle, destination):
    if not (bundle / ENTRY).is_file() or not (bundle / "_internal").is_dir():
        raise FileNotFoundError("The onedir bundle is incomplete")
    shutil.copyfile(ROOT / "manifest.json", bundle / "manifest.json")
    shutil.copyfile(ROOT / "README.md", bundle / "README.md")
    docs = bundle / "docs"
    docs.mkdir()
    shutil.copyfile(ROOT / "docs" / "waveform_sources.md", docs / "waveform_sources.md")
    copy_runtime_licenses(bundle)

    files = []
    for path in sorted(bundle.rglob("*")):
        relative = path.relative_to(bundle)
        if path.is_symlink() or path.is_junction() or not path.resolve().is_relative_to(bundle):
            raise ValueError(f"Linked entry in bundle: {relative}")
        parts = {part.casefold() for part in relative.parts}
        if parts & {"node.exe", "node_modules", "backend", "templates", "addons", "logs",
                    "sessions", "__pycache__", "native_settings.json"} or path.suffix.lower() in {".log", ".jsonl"}:
            raise ValueError(f"Unexpected runtime or user data in bundle: {relative}")
        if path.is_file():
            files.append(path)

    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(bundle).as_posix())
    with ZipFile(destination) as archive:
        if bad_file := archive.testzip():
            raise ValueError(f"Invalid archive CRC: {bad_file}")
    with destination.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    destination.with_suffix(".zip.sha256").write_text(
        f"{digest}  {destination.name}\n", encoding="ascii",
    )
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "output")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Run the Windows build on Windows")
    manifest = read_manifest()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    destination = output / f"HELLDIVER_DGHub_R8_{manifest['version']}_windows_x64.zip"
    if destination.exists() or destination.with_suffix(".zip.sha256").exists():
        parser.error("Output already exists. Select a fresh --output-dir.")
    build_root = Path(tempfile.mkdtemp(prefix="build-", dir=output))
    dist_path = build_root / "dist"
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--distpath", str(dist_path),
        "--workpath", str(build_root / "work"), str(ROOT / "dghub_r8.spec"),
    ], cwd=ROOT, check=True)
    bundle = dist_path / Path(ENTRY).stem
    sha256 = package(bundle, destination)
    print(json.dumps(
        {"bundle": str(bundle), "zip": str(destination), "sha256": sha256},
        ensure_ascii=False,
    ))


if __name__ == "__main__":
    main()
