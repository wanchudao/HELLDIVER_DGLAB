"""Read visual HUD icons and retain their capture and matching evidence."""
from __future__ import annotations

import math
import sys
import time
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "icon_cnn"))
from red_box_counter import find_red_boxes  # noqa: E402
from template_matcher import PARTS, classify_candidate, load_templates  # noqa: E402


def foreground_game_bounds() -> tuple[int, int, int, int] | None:
    """Return the foreground Helldivers client's desktop bounds on Windows."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    user.ClientToScreen.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    window = user.GetForegroundWindow()
    if not window:
        return None
    pid = wintypes.DWORD()
    user.GetWindowThreadProcessId(window, ctypes.byref(pid))
    handle = kernel.OpenProcess(0x1000, False, pid.value)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return None
        if Path(path.value).name.casefold() != "helldivers2.exe":
            return None
    finally:
        kernel.CloseHandle(handle)
    rect = wintypes.RECT()
    origin = wintypes.POINT()
    if not user.GetClientRect(window, ctypes.byref(rect)):
        return None
    if not user.ClientToScreen(window, ctypes.byref(origin)):
        return None
    return origin.x, origin.y, rect.right - rect.left, rect.bottom - rect.top


class IconStabilizer:
    """Confirm each part twice and hold only previously confirmed parts."""

    def __init__(self, hold_s: float = 0.8, confirm_frames: int = 2) -> None:
        if not math.isfinite(hold_s) or hold_s < 0:
            raise ValueError("hold_s must be finite and >= 0")
        if type(confirm_frames) is not int or confirm_frames < 1:
            raise ValueError("confirm_frames must be a positive integer")
        self.hold_s = hold_s
        self.confirm_frames = confirm_frames
        self.reset()

    def reset(self) -> None:
        self._streaks: dict[str, int] = {}
        self._last_seen: dict[str, float] = {}
        self._scores: dict[str, float] = {}
        self._red_streak = 0
        self._last_time: float | None = None

    def update(self, raw: dict, now: float) -> dict:
        if (not math.isfinite(now)
                or (self._last_time is not None and now < self._last_time)):
            self.reset()
            return {**raw, "valid": False, "readable": False,
                    "count": None, "parts": [], "count_trusted": False,
                    "confidence": 0.0, "red_confirmed": False,
                    "reason": "clock_invalid"}
        if self._last_time is not None and now - self._last_time > self.hold_s:
            self.reset()
        self._last_time = now
        if not raw.get("valid") or not raw.get("readable"):
            self.reset()
            return {**raw, "count": None, "parts": [],
                    "count_trusted": False, "confidence": 0.0,
                    "red_confirmed": False}
        if raw["candidates"] == 0:
            # The user's explicit no-red-box rule takes precedence over hold.
            self.reset()
            return {**raw, "count": 0, "parts": [], "count_trusted": True,
                    "confidence": 1.0, "red_confirmed": False,
                    "reason": "no_red_boxes"}

        self._red_streak += 1
        matched = {box["part"]: box["score"] for box in raw["boxes"]
                   if box.get("matched") and box.get("part") in PARTS}
        self._streaks = {part: self._streaks.get(part, 0) + 1 for part in matched}
        for part, score in matched.items():
            if part in self._last_seen or self._streaks[part] >= self.confirm_frames:
                self._last_seen[part] = now
                self._scores[part] = score
        self._last_seen = {part: seen for part, seen in self._last_seen.items()
                           if now - seen <= self.hold_s}
        self._scores = {part: self._scores[part] for part in self._last_seen}
        parts = [part for part in PARTS if part in self._last_seen]
        trusted = (bool(parts) and len(matched) == raw["candidates"]
                   and set(parts) == set(matched))
        return {**raw, "count": len(parts) if parts else None, "parts": parts,
                "count_trusted": trusted,
                "confidence": min(self._scores.values(), default=0.0),
                "red_confirmed": self._red_streak >= self.confirm_frames,
                "held_parts": [part for part in parts if part not in matched],
                "reason": "matched" if trusted else "count_uncertain"}


class LiveIconReader:
    def __init__(self, threshold: float = 0.45, monitor_index: int = 1, *,
                 hold_s: float = 0.8, expected_size: tuple[int, int] = (1920, 1080),
                 capture=None, templates=None, game_bounds=None, clock=None) -> None:
        if not math.isfinite(threshold) or not 0 <= threshold <= 1:
            raise ValueError("threshold must be 0..1")
        self._capture_factory = None
        if capture is None:
            import mss
            self._capture_factory = mss.mss
            capture = self._capture_factory()
        self.sct = capture
        self._closed = False
        try:
            if templates is None:
                templates = load_templates()
            if set(templates) != set(PARTS):
                raise ValueError("all five visual icon templates are required")
            self.templates = templates
            self.threshold = threshold
            self.monitor_index = monitor_index
            self.expected_size = expected_size
            self._game_bounds = game_bounds or foreground_game_bounds
            self._clock = clock or time.monotonic
            self._stabilizer = IconStabilizer(hold_s=hold_s)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        self._closed = True
        if self.sct is not None:
            self.sct.close()
            self.sct = None
        if hasattr(self, "_stabilizer"):
            self._stabilizer.reset()

    def reset(self) -> None:
        """Discard temporal evidence while retaining the capture handle."""
        self._stabilizer.reset()

    def read(self) -> dict:
        now = self._clock()
        raw = self._read_raw()
        return self._stabilizer.update({**raw, "sampled_at": now,
                                        "source": "visual_icon_templates"}, now)

    @staticmethod
    def _invalid(reason: str, **details) -> dict:
        return {"valid": False, "readable": False, "count": None,
                "parts": [], "boxes": [], "candidates": None,
                "red_boxes_present": None, "reason": reason, **details}

    def _read_raw(self) -> dict:
        if self._closed:
            return self._invalid("reader_closed")
        try:
            bounds = self._game_bounds()
            if bounds is None:
                return self._invalid("game_not_foreground")
            if self.sct is None:
                if self._capture_factory is None:
                    return self._invalid("capture_unavailable")
                self.sct = self._capture_factory()
            monitor = self.sct.monitors[self.monitor_index]
            monitor_bounds = (monitor["left"], monitor["top"],
                              monitor["width"], monitor["height"])
            if bounds != monitor_bounds:
                return self._invalid("game_capture_bounds_mismatch")
            if (monitor["width"], monitor["height"]) != self.expected_size:
                return self._invalid("unsupported_capture_size")
            bgra = np.asarray(self.sct.grab(monitor))
            if (bgra.ndim != 3 or bgra.shape[2] != 4
                    or (bgra.shape[1], bgra.shape[0]) != self.expected_size):
                return self._invalid("capture_shape_mismatch")
            if self._game_bounds() != bounds:
                return self._invalid("foreground_changed_during_capture")
            image = cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR)
            boxes = []
            for box in find_red_boxes(image):
                x, y, w, h = box["x"], box["y"], box["w"], box["h"]
                crop = image[y:y + h, x:x + w]
                part, score = classify_candidate(crop, self.templates)
                matched = (part in PARTS and math.isfinite(score)
                           and score >= self.threshold)
                boxes.append({**box, "part": part, "score": score,
                              "matched": matched})
            return {"valid": True, "readable": True,
                    "candidates": len(boxes), "boxes": boxes,
                    "red_boxes_present": bool(boxes)}
        except Exception as exc:
            capture, self.sct = self.sct, None
            if capture is not None:
                try:
                    capture.close()
                except Exception:
                    pass
            return self._invalid("capture_failed", error=type(exc).__name__)
