"""DGHub SDK v1 manifest and host settings."""

from src.waveforms import WAVEFORM_NAMES

PLUGIN_ID = "helldiver_dglab_r8"
DEFAULT_PRESETS = {
    **WAVEFORM_NAMES,
    "heal_pulse": "心跳节奏",
    "death_pulse": "CS2-死亡",
}
PRESET_KEYS = {wave: f"preset_{wave}" for wave in DEFAULT_PRESETS}


def manifest():
    return {
        "id": PLUGIN_ID,
        "name": "绝地潜兵 2 · R8 反馈",
        "version": "0.2.0",
        "sdk": "1",
        "description": "从本地游戏日志读取角色状态，支持五部位伤势、空膛保持和 A/B 独立反馈。",
        "entry": "HELLDIVER_DGHub_R8.exe",
        "capabilities": {"startup_check": True},
        "config_schema": [
            {
                "section": "输出",
                "fields": [
                    {
                        "key": "output_allowed",
                        "type": "bool",
                        "label": "允许反馈输出",
                        "default": True,
                        "description": "进入任务并取得有效读数后按 F8 开始。关闭会立即申请归零。",
                    },
                ],
            },
            {
                "section": "R8 波形 → DGHub 预设",
                "fields": [
                    {"key": PRESET_KEYS[wave], "type": "preset", "label": name,
                     "default": DEFAULT_PRESETS[wave]}
                    for wave, name in WAVEFORM_NAMES.items()
                ],
            },
        ],
    }