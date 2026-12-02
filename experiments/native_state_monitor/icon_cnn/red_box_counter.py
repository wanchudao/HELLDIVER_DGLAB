"""Count red HUD injury boxes in a screenshot (classic CV, no CNN).

The game draws each active debuff as a fixed-size red square with a dark
silhouette.  This module finds red components in the bottom band, merges the
pieces of one frame, filters by size/aspect, and returns 0..5 boxes.

CLI:
  python red_box_counter.py IMAGE [--json]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import cv2
import numpy as np

DEFAULT_ROI = (0.30, 0.80, 0.70, 0.98)  # left, top, right, bottom (fractions)


def red_mask(bgr: np.ndarray) -> np.ndarray:
    b, g, r = cv2.split(bgr)
    return ((r > 145) & (r > g * 1.35) & (r > b * 1.35)
            & (g < 145) & (b < 145)).astype(np.uint8) * 255


def _merge_boxes(boxes: list[tuple[int, int, int, int]], gap: int = 6):
    """Merge red fragments that belong to the same icon frame."""
    changed = True
    while changed:
        changed = False
        out: list[list[int]] = []
        for x, y, w, h in boxes:
            for item in out:
                ix, iy, iw, ih = item
                if (x <= ix + iw + gap and ix <= x + w + gap
                        and y <= iy + ih + gap and iy <= y + h + gap):
                    nx, ny = min(x, ix), min(y, iy)
                    nx2, ny2 = max(x + w, ix + iw), max(y + h, iy + ih)
                    item[:] = [nx, ny, nx2 - nx, ny2 - ny]
                    changed = True
                    break
            else:
                out.append([x, y, w, h])
        boxes = [tuple(item) for item in out]
    return boxes


def find_red_boxes(image: np.ndarray, roi=DEFAULT_ROI, max_boxes: int = 5,
                   min_px: int | None = None, max_px: int | None = None):
    h, w = image.shape[:2]
    if min_px is None:
        min_px = max(12, int(min(w, h) * 0.020))
    if max_px is None:
        max_px = max(min_px + 1, int(min(w, h) * 0.045))
    l, t, r, b = roi
    x0, x1 = int(w * l), int(w * r)
    y0, y1 = int(h * t), int(h * b)
    band = image[max(0, y0):min(h, y1), max(0, x0):min(w, x1)]
    if band.size == 0:
        return []
    mask = red_mask(band)
    # Close the frame across the silhouette/JPEG gaps, but keep separate icons.
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    count, _labels, stats, _centroids = cv2.connectedComponentsWithStats(mask, 8)
    raw = []
    min_area = max(120, int(band.shape[0] * band.shape[1] * 0.00025))
    for i in range(1, count):
        x, y, bw, bh, area = stats[i]
        if area < min_area:
            continue
        aspect = bw / max(1, bh)
        if not (0.55 <= aspect <= 1.8):
            continue
        if bw < 14 or bh < 14:
            continue
        if bw < min_px or bh < min_px or bw > max_px or bh > max_px:
            continue
        raw.append((int(x), int(y), int(bw), int(bh)))
    merged = _merge_boxes(raw)
    boxes = []
    for x, y, bw, bh in merged:
        aspect = bw / max(1, bh)
        if 0.65 <= aspect <= 1.55 and bw >= min_px and bh >= min_px:
            boxes.append({"x": x + x0, "y": y + y0,
                          "w": bw, "h": bh, "area": bw * bh})
    if boxes:
        # The game's debuff icons share one size.  A small red HUD element is
        # not an icon; keep only boxes near the largest candidate.
        largest = max(item["area"] for item in boxes)
        boxes = [item for item in boxes if item["area"] >= largest * 0.20]
    boxes.sort(key=lambda item: (-item["area"], item["x"]))
    # Same-size icons: keep the largest boxes, cap at 5.
    return boxes[:max_boxes]


def count_image(path: str | Path, roi=DEFAULT_ROI,
                min_px: int | None = None, max_px: int | None = None) -> dict:
    image = cv2.imread(str(path))
    if image is None:
        raise FileNotFoundError(path)
    boxes = find_red_boxes(image, roi, min_px=min_px, max_px=max_px)
    return {"image": str(path), "count": len(boxes), "boxes": boxes,
            "width": image.shape[1], "height": image.shape[0]}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("image")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--roi", default="0.30,0.80,0.70,0.98")
    parser.add_argument("--min-px", type=int, default=None)
    parser.add_argument("--max-px", type=int, default=None)
    args = parser.parse_args()
    roi = tuple(float(v) for v in args.roi.split(","))
    if len(roi) != 4:
        parser.error("--roi must be left,top,right,bottom")
    result = count_image(args.image, roi, min_px=args.min_px, max_px=args.max_px)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"{result['image']}: count={result['count']}")
        for box in result["boxes"]:
            print(f"  x={box['x']} y={box['y']} w={box['w']} h={box['h']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
