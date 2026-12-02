"""Template-matching fallback for the five fixed HUD debuff icons.

Normalize each candidate to 48x48 and compare it to the local templates.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from red_box_counter import find_red_boxes  # noqa: E402

def template_directory() -> Path:
    override = os.environ.get("HELLDIVER_HUD_TEMPLATE_DIR")
    if override:
        return Path(override).expanduser()
    if getattr(sys, "frozen", False):
        local = Path(sys.executable).resolve().parent / "icon_cnn" / "templates"
        bundled = Path(sys._MEIPASS) / "icon_cnn" / "templates"
        if bundled.is_dir() and not local.is_dir():
            return bundled
        return local
    return HERE / "templates"


PARTS = ("chest", "arm_left", "arm_right", "leg_left", "leg_right")
SIZE = 48


def load_templates(directory: Path | None = None):
    directory = directory if directory is not None else template_directory()
    loaded = {}
    for part in PARTS:
        path = directory / f"{part}.png"
        if not path.is_file():
            raise FileNotFoundError(f"HUD 图标模板缺失：{path}")
        data = path.read_bytes()
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError(f"HUD 图标模板不是有效的 PNG：{path}")
        try:
            image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        except cv2.error as exc:
            raise ValueError(f"HUD 图标模板无法解码：{path}") from exc
        if image is None or image.shape != (SIZE, SIZE) or image.min() == image.max():
            raise ValueError(f"HUD 图标模板需要可读取的 {SIZE} × {SIZE} PNG：{path}")
        loaded[part] = image
    return loaded


def classify_candidate(candidate, templates):
    gray = cv2.cvtColor(candidate, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, (SIZE, SIZE), interpolation=cv2.INTER_AREA)
    best_part, best_score = None, -1.0
    for part, templ in templates.items():
        score = float(cv2.matchTemplate(gray, templ, cv2.TM_CCOEFF_NORMED)[0, 0])
        if score > best_score:
            best_part, best_score = part, score
    return best_part, best_score


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    parser.add_argument("--threshold", type=float, default=0.45)
    parser.add_argument("--roi", default="0.30,0.80,0.70,0.98")
    parser.add_argument("--min-px", type=int, default=None)
    parser.add_argument("--max-px", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    templates = load_templates()
    image = cv2.imread(args.image)
    if image is None:
        raise SystemExit(f"cannot read {args.image}")
    roi = tuple(float(v) for v in args.roi.split(","))
    boxes = find_red_boxes(image, roi=roi, min_px=args.min_px, max_px=args.max_px)
    kept = []
    for box in boxes:
        x, y, w, h = box["x"], box["y"], box["w"], box["h"]
        crop = image[y:y + h, x:x + w]
        if crop.size == 0:
            continue
        part, score = classify_candidate(crop, templates)
        if score >= args.threshold:
            kept.append({**box, "part": part, "score": round(score, 4)})
    result = {"image": args.image, "candidates": len(boxes),
              "count": len(kept), "boxes": kept,
              "templates": sorted(templates)}
    if args.json:
        import json
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"candidates={len(boxes)} count={len(kept)}")
        for box in kept:
            print(f"  {box['part']} {box['score']:.3f} "
                  f"x={box['x']} y={box['y']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
