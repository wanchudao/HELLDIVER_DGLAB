"""Saved settings for the native game test application."""
from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path

from src.feedback_settings import default_settings, validate_settings, validate_trigger_settings
from src.playback_priority import validate_playback_priority
from native_hp import initial_settings, validate_hp_settings
from native_rules import validate_rules


PRESET_LIMIT = 12
DEMO_PRESET = "HP 演示"
OVERLAY_MODE_LABELS = {"off": "关闭", "compact": "精简", "full": "完整"}
_CHANNEL_FIELDS = ("channel_mode", "max_strength", "max_strength_b")
_SETTINGS_LIMIT = 128 * 1024


def defaults() -> dict:
    return {
        "schema": 1,
        "log_path": str(Path(os.environ.get("APPDATA", "")) / "Arrowhead/Helldivers2/helldiver_native_state.log"),
        "custom_source_path": "",
        "hp_feedback": None,
        "feedback_rules": [],
        "playback_priority": validate_playback_priority({}),
        "legacy_feedback": {"limb": True, "stim": True, "death": True},
        "hp_presets": {},
        "guide_seen": False,
        "mode": "standard",
        "overlay_mode": "full",
        "opacity": 0.85,
        "scale": 1.0,
        "monitor_index": 1,
        "icons": True,
        "qr_host": "",
        "icon_strengths": [0, 15, 18, 21, 24, 27],
        "stim_strength_4": [0, 8, 15, 25, 34],
        "stim_strength_6": [0, 6, 12, 18, 24, 30, 34],
        "sender": default_settings(),
        "trigger": {"low_health_threshold_percent": 75, "death_feedback_mode": "pulse"},
    }


def validate(settings: dict) -> dict:
    result = defaults()
    if not isinstance(settings, dict) or settings.get("schema", 1) != 1:
        raise ValueError("不支持的设置文件版本")
    if set(settings) - set(result):
        raise ValueError("设置文件包含未支持的项目")
    result.update(settings)
    if not isinstance(result["log_path"], str) or not Path(result["log_path"]).is_absolute():
        raise ValueError("请选择 Chef 日志的完整路径")
    source_path = result["custom_source_path"]
    if not isinstance(source_path, str) or (source_path and not Path(source_path).is_absolute()):
        raise ValueError("请选择自定义数据源配置的完整路径")
    if result["mode"] not in ("standard", "compact", "streamer"):
        raise ValueError("HUD 模式无效")
    if "overlay_mode" not in settings and result["mode"] == "compact":
        result["overlay_mode"] = "compact"
    overlay_mode = result["overlay_mode"]
    if not isinstance(overlay_mode, str) or overlay_mode not in OVERLAY_MODE_LABELS:
        raise ValueError("悬浮 HUD 显示模式无效")
    for key, minimum, maximum in (("opacity", 0.02, 1.0), ("scale", 0.1, 3.0)):
        value = result[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"{key} 必须在 {minimum}–{maximum} 之间")
    if type(result["monitor_index"]) is not int or not 1 <= result["monitor_index"] <= 16:
        raise ValueError("显示器编号必须在 1–16 之间")
    if type(result["icons"]) is not bool:
        raise ValueError("图标读取设置必须是布尔值")
    if not isinstance(result["qr_host"], str):
        raise ValueError("局域网地址必须是字符串")
    if result["qr_host"]:
        from src.network_addresses import validate_advertised_ipv4
        result["qr_host"] = validate_advertised_ipv4(result["qr_host"])
    for key, length in (("icon_strengths", 6), ("stim_strength_4", 5), ("stim_strength_6", 7)):
        values = result[key]
        if not isinstance(values, (list, tuple)) or len(values) != length:
            raise ValueError(f"{key} 需要 {length} 个强度")
        if any(type(value) is not int or not 0 <= value <= 100 for value in values):
            raise ValueError(f"{key} 强度必须是 0–100 整数")
        if values[0] != 0:
            raise ValueError(f"{key} 首项必须是 0")
        result[key] = list(values)
    if any(a >= b for a, b in zip(result["icon_strengths"], result["icon_strengths"][1:])):
        raise ValueError("图标数量增加时强度应增加")
    result["sender"] = validate_settings(result["sender"])
    result["trigger"] = validate_trigger_settings(result["trigger"])
    if result["hp_feedback"] is not None:
        result["hp_feedback"] = validate_hp_settings(result["hp_feedback"], result)
    result["feedback_rules"] = validate_rules(result["feedback_rules"])
    result["playback_priority"] = validate_playback_priority(settings.get("playback_priority", {}),
                                                            custom_rules=result["feedback_rules"])
    legacy = result["legacy_feedback"]
    if (not isinstance(legacy, dict) or set(legacy) - {"limb", "stim", "death"}
            or any(type(value) is not bool for value in legacy.values())):
        raise ValueError("内置反馈开关无效")
    result["legacy_feedback"] = {key: legacy.get(key, True) for key in ("limb", "stim", "death")}
    if type(result["guide_seen"]) is not bool:
        raise ValueError("使用导航记录无效")
    presets = result["hp_presets"]
    if not isinstance(presets, dict) or len(presets) > PRESET_LIMIT:
        raise ValueError(f"最多保存 {PRESET_LIMIT} 个自定义 HP 预设")
    result["hp_presets"] = {preset_name(name): validate_hp_preset(profile, result)
                            for name, profile in presets.items()}
    return result


def preset_name(name) -> str:
    if (not isinstance(name, str) or name != name.strip() or not 1 <= len(name) <= 32
            or not name.isprintable() or name == DEMO_PRESET):
        raise ValueError("预设名称需为 1–32 个可显示字符，且与内置预设名称不同")
    return name


def hp_preset(settings: dict) -> dict:
    return {"hp_feedback": settings["hp_feedback"] or initial_settings(settings),
            "channels": {key: settings["sender"][key] for key in _CHANNEL_FIELDS}}


def demo_preset() -> dict:
    settings = defaults()
    settings["sender"].update(channel_mode="both", max_strength=25, max_strength_b=30)
    rules = initial_settings(settings)
    rules["low"].update(enter=65, exit=70, strength_a=10, strength_b=12, wave_b="official_tide")
    rules["drop"].update(enabled=True, minimum=10, duration=.65, cooldown=.4, strength_a=18,
                         strength_b=6, wave_b="official_taps")
    rules["B"].update(strength="max", waveform="max")
    settings["hp_feedback"] = rules
    return hp_preset(settings)


def validate_hp_preset(profile: dict, settings: dict) -> dict:
    if not isinstance(profile, dict) or set(profile) != {"hp_feedback", "channels"}:
        raise ValueError("HP 预设需要规则和通道配置")
    channels = profile["channels"]
    if not isinstance(channels, dict) or set(channels) != set(_CHANNEL_FIELDS):
        raise ValueError("HP 预设的通道配置无效")
    context = dict(settings, sender=validate_settings({**settings["sender"], **channels}))
    return {"hp_feedback": validate_hp_settings(profile["hp_feedback"], context),
            "channels": {key: context["sender"][key] for key in _CHANNEL_FIELDS}}


def load_hp_preset(path: Path, settings: dict) -> tuple[str, dict]:
    with path.open("rb") as stream:
        data = stream.read(16 * 1024 + 1)
    if len(data) > 16 * 1024:
        raise ValueError("HP 预设文件过大")
    document = json.loads(data.decode("utf-8-sig"))
    if (not isinstance(document, dict) or set(document) != {"schema", "name", "profile"}
            or type(document["schema"]) is not int or document["schema"] != 1):
        raise ValueError("HP 预设文件格式不受支持")
    return preset_name(document["name"]), validate_hp_preset(document["profile"], settings)


def export_hp_preset(path: Path, name: str, profile: dict, settings: dict) -> None:
    document = {"schema": 1, "name": preset_name(name), "profile": validate_hp_preset(profile, settings)}
    _write_json(path, document, 16 * 1024)


def output_config(settings: dict) -> dict:
    config = {"sender": dict(settings["sender"]),
              "trigger": dict(settings["trigger"], max_frame_gap_sec=0.6)}
    playback = settings.get("playback_priority")
    if playback and playback.get("enabled"):
        config["playback_priority"] = validate_playback_priority(playback, custom_rules=settings.get("feedback_rules", ()))
    hp = settings.get("hp_feedback")
    if hp is not None:
        config["hp_mix"] = {
            channel: dict(hp[channel], low_wave=hp["low"][f"wave_{channel.lower()}"],
                          drop_wave=hp["drop"][f"wave_{channel.lower()}"])
            for channel in ("A", "B")
        }
    return config


def load(path: Path) -> dict:
    if not path.exists():
        return defaults()
    if path.stat().st_size > _SETTINGS_LIMIT:
        raise ValueError("设置文件过大")
    return validate(json.loads(path.read_text(encoding="utf-8-sig")))


def save(path: Path, settings: dict) -> None:
    _write_json(path, validate(settings), _SETTINGS_LIMIT)


def _write_json(path: Path, value: dict, size_limit: int) -> None:
    data = (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if len(data) > size_limit:
        raise ValueError("设置文件过大")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
