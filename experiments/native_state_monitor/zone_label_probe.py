#!/usr/bin/env python3
"""Offline zone_health label probe for the existing Chef native_state.lua log.

The addon already writes raw zone_health samples and MARK snapshots; this tool
only reads that log. It does not start the game, call Chef, read game memory,
or infer a body part by itself. You supply a mark->part label file after the
test, then this prints the six 2-bit groups for each labelled mark.

Usage:
    python -B zone_label_probe.py helldiver_native_state.log
    python -B zone_label_probe.py helldiver_native_state.log --labels labels.json
    python -B zone_label_probe.py helldiver_native_state.log --labels labels.json --out report.md
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ZONE_NAMES = ("g0_head", "g1_chest", "g2_arm_left", "g3_arm_right",
              "g4_leg_left", "g5_leg_right")
SHORT_NAMES = ("head", "chest", "arm_left", "arm_right", "leg_left", "leg_right")
LABEL_ALIASES = {
    "full": "full",
    "baseline": "full",
    "left_arm": "left_arm",
    "arm_left": "left_arm",
    "right_arm": "right_arm",
    "arm_right": "right_arm",
    "left_leg": "left_leg",
    "leg_left": "left_leg",
    "right_leg": "right_leg",
    "leg_right": "right_leg",
    "chest": "chest",
    "thorax": "chest",
    "head": "head",
    "mixed": "mixed",
    "unknown": "unknown",
}


def decode_all_groups(raw: int) -> tuple[int, ...]:
    """Decode all 16 two-bit groups in the 32-bit zone_health field.

    Only g0..g5 are used by the Helldiver six-zone mapping.  g6..g15 are kept
    for diagnostics only; on current Helldiver samples they are constant 3.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("zone_health must be an integer")
    if raw < -2147483648 or raw > 4294967295:
        raise ValueError("zone_health outside 32-bit range")
    u = raw & 0xFFFFFFFF
    return tuple((u >> (2 * i)) & 3 for i in range(16))


def decode_zone(raw: int) -> tuple[int, int, int, int, int, int]:
    """Decode signed/unsigned 32-bit zone_health into g0..g5, each 0..3."""
    return decode_all_groups(raw)[:6]  # type: ignore[return-value]


def raw_zone(record: dict[str, Any]) -> int | None:
    """Return raw zone_health from a MARK snapshot or a zone sample."""
    avatar = ((record.get("raw_snapshot") or {}).get("avatar") or {})
    fields = avatar.get("fields") or {}
    value = (fields.get("9d550ad3") or {}).get("value")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    sample = record.get("zone_health_sample") or {}
    value = sample.get("value")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def mark_number(record: dict[str, Any]) -> int | None:
    mark = record.get("mark")
    if isinstance(mark, int) and not isinstance(mark, bool):
        return mark
    return None


def load_labels(path: Path | None) -> dict[int, str]:
    if path is None:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SystemExit(f"cannot read labels: {exc}") from exc
    if not isinstance(raw, dict):
        raise SystemExit("labels must be a JSON object: {\"1\":\"full\", ...}")
    out: dict[int, str] = {}
    for key, value in raw.items():
        try:
            number = int(key)
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"label key is not an integer: {key!r}") from exc
        if not isinstance(value, str):
            raise SystemExit(f"label for {key!r} must be a string")
        label = LABEL_ALIASES.get(value.strip().lower())
        if label is None:
            raise SystemExit(
                f"unknown label {value!r}; use one of: {', '.join(sorted(LABEL_ALIASES))}")
        out[number] = label
    return out


def read_marks(path: Path) -> tuple[list[dict[str, Any]], int]:
    marks: list[dict[str, Any]] = []
    bad = 0
    for line_no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if not isinstance(record, dict):
            bad += 1
            continue
        number = mark_number(record)
        raw = raw_zone(record)
        if number is None or raw is None:
            continue
        marks.append({
            "line": line_no,
            "mark": number,
            "seq": record.get("seq"),
            "elapsed": record.get("elapsed_s"),
            "hp": record.get("hp"),
            "max_hp": record.get("max_hp"),
            "session": record.get("session"),
            "raw": raw,
            "levels": decode_zone(raw),
            "all_levels": decode_all_groups(raw),
        })
    return marks, bad


def render(marks: list[dict[str, Any]], labels: dict[int, str], log: Path) -> str:
    lines = [
        "# zone_health label probe",
        "",
        f"- log: `{log}`",
        f"- marks: **{len(marks)}**",
        f"- labelled: **{sum(1 for m in marks if m['mark'] in labels)}**",
        "",
        "| mark | line | elapsed_s | hp | raw | g0 head | g1 chest | g2 L arm | g3 R arm | g4 L leg | g5 R leg | g6-g15 reserved | your label |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for m in marks:
        levels = " | ".join(str(x) for x in m["levels"])
        reserved = "".join(str(x) for x in m["all_levels"][6:])
        label = labels.get(m["mark"], "")
        lines.append(
            f"| {m['mark']} | {m['line']} | {m['elapsed']} | {m['hp']} | {m['raw']} | "
            f"{levels} | {reserved} | {label} |"
        )
    lines += [
        "",
        "## Label reading",
        "",
        "- `3` = full/uninjured for that 2-bit group.",
        "- `<3` = that group is below full; this is a damage tier, not a bleeding/status proof.",
        "- `g0/g1` head/chest labels are candidates; `g1` is chest in the old HD2Runtime order and `body` in the current static schema.",
        "- Right arm and both leg sides are still candidates; one labelled sample per part is the goal.",
        "- `g6-g15 reserved` is the remaining 10 two-bit groups (20 bits), written as a compact string. On current Helldiver samples it is `3333333333` and is not used for body mapping; keep it only for diagnostics.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--labels", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.log.is_file():
        print(f"log not found: {args.log}", file=sys.stderr)
        return 2
    labels = load_labels(args.labels)
    marks, bad = read_marks(args.log)
    if not marks:
        print("no MARK/zone_health records found", file=sys.stderr)
        if bad:
            print(f"unparseable lines: {bad}", file=sys.stderr)
        return 1
    text = render(marks, labels, args.log)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
