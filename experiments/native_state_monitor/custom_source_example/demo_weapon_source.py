"""Publish simulated weapon readings for the custom-source preview."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import tempfile
import time
import uuid


SOURCE_ID = "demo_weapon"
MANIFEST = {
    "schema": 1,
    "id": SOURCE_ID,
    "name": "示例武器（模拟）",
    "snapshot": "weapon_reading.json",
    "stale_after_s": 1.0,
    "fields": {
        "held": {"label": "手持", "type": "boolean"},
        "rounds": {"label": "当前弹数", "type": "integer", "unit": "发"},
        "reserve": {"label": "备用弹药", "type": "integer", "unit": "发"},
        "chamber_empty": {"label": "空膛", "type": "boolean"},
    },
}
SCENES = (
    (True, 2, 3, False),
    (True, 1, 3, False),
    (True, 0, 3, True),
    (True, 2, 1, False),
    (False, None, None, None),
    (True, 1, None, False),
)


def publish(path: Path, sample: dict) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(sample, allow_nan=False), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Destination directory. Defaults to a new temporary folder.")
    parser.add_argument("--samples", type=int, help="Stop after this many samples. Defaults to running until Ctrl+C.")
    args = parser.parse_args()
    if args.samples is not None and args.samples < 1:
        parser.error("--samples must be positive")
    folder = args.output or Path(tempfile.mkdtemp(prefix="helldiver-custom-source-"))
    folder.mkdir(parents=True, exist_ok=True)
    manifest_path = folder / "weapon_source.json"
    snapshot_path = folder / MANIFEST["snapshot"]
    if snapshot_path.exists():
        parser.error("use a new destination directory or omit --output")
    with manifest_path.open("x", encoding="utf-8") as stream:
        json.dump(MANIFEST, stream, ensure_ascii=False, indent=2)
    print(manifest_path.resolve(), flush=True)
    print("Simulated publisher running. Press Ctrl+C to stop.", flush=True)
    run = uuid.uuid4().hex
    seq = 0
    try:
        while args.samples is None or seq < args.samples:
            values = dict(zip(MANIFEST["fields"], SCENES[(seq // 10) % len(SCENES)]))
            publish(snapshot_path, {"schema": 1, "source": SOURCE_ID, "run": run,
                                    "seq": seq, "values": values})
            seq += 1
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
