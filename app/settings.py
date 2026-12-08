"""Local configuration storage for AI vision review and OMR options."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
SETTINGS_PATH = DATA_DIR / "settings.json"

KEEP_KEY_SENTINEL = "__KEEP_EXISTING_KEY__"

DEFAULT_SETTINGS = {
    "ai_enabled": False,
    "provider": "openai",           # "openai" | "gemini" | "anthropic"
    "base_url": "https://api.openai.com/v1",
    "api_key": "",
    "model": "gpt-4o",
    "review_mode": "smart",         # "smart" | "thorough"
    "use_homr": True,
}

PROVIDER_PRESETS = [
    {
        "id": "deepseek_flash",
        "label": "DeepSeek 官方（V4.1 Flash，支持看图）",
        "provider": "openai",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
    },
    {
        "id": "deepseek_pro",
        "label": "DeepSeek 官方（V4 Pro，高精度看图）",
        "provider": "openai",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-v4-pro",
    },
    {
        "id": "gemini_native",
        "label": "Google Gemini 官方（推荐，看谱准且便宜）",
        "provider": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "model": "gemini-2.5-pro",
    },
    {
        "id": "gemini_flash",
        "label": "Google Gemini 2.5 Flash（速度快、极省钱）",
        "provider": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "model": "gemini-2.5-flash",
    },
    {
        "id": "openai",
        "label": "OpenAI 官方（GPT-4o）",
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude 官方",
        "provider": "anthropic",
        "base_url": "https://api.anthropic.com",
        "model": "claude-sonnet-4-5",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter（支持多模型）",
        "provider": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "google/gemini-2.5-pro",
    },
    {
        "id": "qwen_vl",
        "label": "阿里百炼 · 通义千问 VL（国内直连）",
        "provider": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-max",
    },
    {
        "id": "zhipu_glm",
        "label": "智谱清言 · GLM-4V（国内直连）",
        "provider": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-plus",
    },
    {
        "id": "custom_openai",
        "label": "自定义 OpenAI 兼容接口（中转站等）",
        "provider": "openai",
        "base_url": "",
        "model": "",
    },
]


def load_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    if SETTINGS_PATH.exists():
        try:
            saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                s.update({k: saved[k] for k in DEFAULT_SETTINGS if k in saved})
        except Exception:
            pass
    return s


def save_settings(patch: dict) -> dict:
    cur = load_settings()
    for k in DEFAULT_SETTINGS:
        if k not in patch:
            continue
        val = patch[k]
        if k == "api_key":
            if val == KEEP_KEY_SENTINEL:
                continue
            cur[k] = str(val or "").strip()
        elif k in ("ai_enabled", "use_homr"):
            cur[k] = bool(val)
        else:
            cur[k] = str(val or "").strip()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


def get_public_settings() -> dict:
    s = load_settings()
    key = s.pop("api_key", "")
    s["has_api_key"] = bool(key)
    s["api_key_masked"] = mask_key(key)
    s["presets"] = PROVIDER_PRESETS
    return s
