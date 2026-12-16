"""Cheap text-AI provider (Qwen / DeepSeek) with Gemini fallback.

Policy (Pawel, 2026-12-16): Chinese AI is the default for public,
non-personal text tasks (e-book / sales-copy generation) to cut costs.
Gemini stays the fallback here and, elsewhere, for AI Receptionist
voice / client personal data / GDPR-LGPD work. Prompts sent to the
Chinese provider are stripped of e-mail addresses and phone numbers
first; the customer e-mail used for delivery never enters a prompt.

Configuration (environment, see .env.example):
  QWEN_API_KEY     -> Qwen (Singapore, OpenAI-compatible), tried first
  DEEPSEEK_API_KEY -> DeepSeek (OpenAI-compatible), tried second
  QWEN_BASE_URL / QWEN_MODEL, DEEPSEEK_BASE_URL / DEEPSEEK_MODEL override
  AI_TEXT_PROVIDER = auto (default) | qwen | deepseek | gemini
                     ("gemini" disables the Chinese provider entirely)
With no Chinese key configured, behaviour is exactly as before (Gemini).
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
import uuid
from typing import Optional, Tuple

QWEN_BASE_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"  # Singapore
DEEPSEEK_BASE_URL = "https://api.deepseek.com"

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE_RE = re.compile(
    r"(\+\d{1,3}[\s().-]?\(?\d{2,4}\)?[\s().-]\d{3,5}[\s.-]\d{3,5}"
    r"|\(\d{2,4}\)\s?\d{3,5}[\s.-]\d{3,5}"
    r"|\b\d{3}[\s.-]\d{3,4}[\s.-]\d{4}\b"
    r"|\b\d{9,15}\b)"
)

# In-memory conversation history for the Chinese provider, keyed by the
# opaque id returned to callers (mirrors Gemini previous_interaction_id).
_CONVERSATIONS: dict[str, list[dict]] = {}


def sanitize_for_chinese_ai(text: str) -> str:
    """Strip e-mail addresses and phone numbers before a Chinese provider."""
    text = _EMAIL_RE.sub("[email]", text or "")
    return _PHONE_RE.sub("[phone]", text)


def chinese_provider() -> Optional[Tuple[str, str, str, str]]:
    """(name, base_url, api_key, model) or None. Qwen first, then DeepSeek."""
    choice = os.getenv("AI_TEXT_PROVIDER", "auto").strip().lower()
    if choice == "gemini":
        return None
    if choice in ("auto", "qwen") and os.getenv("QWEN_API_KEY", "").strip():
        return (
            "qwen",
            os.getenv("QWEN_BASE_URL", QWEN_BASE_URL).rstrip("/"),
            os.getenv("QWEN_API_KEY", "").strip(),
            os.getenv("QWEN_MODEL", "qwen-flash").strip() or "qwen-flash",
        )
    if choice in ("auto", "deepseek") and os.getenv("DEEPSEEK_API_KEY", "").strip():
        return (
            "deepseek",
            os.getenv("DEEPSEEK_BASE_URL", DEEPSEEK_BASE_URL).rstrip("/"),
            os.getenv("DEEPSEEK_API_KEY", "").strip(),
            os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat",
        )
    return None


def any_ai_key_configured() -> bool:
    return bool(chinese_provider() or os.getenv("GEMINI_API_KEY", "").strip())


def chinese_chat(
    system_instruction: str,
    prompt: str,
    previous_id: Optional[str] = None,
    timeout: float = 300.0,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (text, conversation_id, error); text None => caller falls back.

    History from a previous Chinese call is replayed (sanitized); a
    previous_id from Gemini is unknown here and simply starts fresh.
    """
    provider = chinese_provider()
    if not provider:
        return None, None, "no QWEN_API_KEY/DEEPSEEK_API_KEY configured"
    name, base_url, api_key, model = provider
    history = list(_CONVERSATIONS.get(previous_id or "", []))
    messages = [{"role": "system", "content": sanitize_for_chinese_ai(system_instruction)}]
    messages += history
    messages.append({"role": "user", "content": sanitize_for_chinese_ai(prompt)})
    payload = {"model": model, "messages": messages, "temperature": 0.7}
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # caller falls back to Gemini
        return None, None, f"{name}: {type(exc).__name__}: {exc}"
    if not text:
        return None, None, f"{name}: empty response"
    conversation_id = previous_id if previous_id in _CONVERSATIONS else f"{name}-{uuid.uuid4().hex}"
    _CONVERSATIONS[conversation_id] = history + [
        {"role": "user", "content": sanitize_for_chinese_ai(prompt)},
        {"role": "assistant", "content": text},
    ]
    return text, conversation_id, None
