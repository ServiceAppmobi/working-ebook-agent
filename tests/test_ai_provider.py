"""Chinese AI provider: selection, sanitising, mocked HTTP, history, fallback."""
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_provider  # noqa: E402


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ["AI_TEXT_PROVIDER", "QWEN_API_KEY", "DEEPSEEK_API_KEY",
                "QWEN_BASE_URL", "QWEN_MODEL", "DEEPSEEK_BASE_URL",
                "DEEPSEEK_MODEL", "GEMINI_API_KEY"]:
        monkeypatch.delenv(var, raising=False)
    ai_provider._CONVERSATIONS.clear()


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def mock_http(monkeypatch, replies, capture=None):
    queue = list(replies)

    def fake_urlopen(req, timeout=None):
        if capture is not None:
            capture.append({
                "url": req.full_url,
                "payload": json.loads(req.data.decode("utf-8")),
            })
        body = json.dumps(
            {"choices": [{"message": {"content": queue.pop(0)}}]}).encode()
        return FakeResponse(body)
    monkeypatch.setattr(ai_provider.urllib.request, "urlopen", fake_urlopen)


def test_sanitize_strips_email_and_phone():
    out = ai_provider.sanitize_for_chinese_ai(
        "pisz na jan@example.com albo +48 601 234 567, cena 49 PLN w 2026")
    assert "jan@example.com" not in out and "601" not in out
    assert "[email]" in out and "[phone]" in out and "2026" in out


def test_qwen_preferred_singapore_defaults(monkeypatch):
    monkeypatch.setenv("QWEN_API_KEY", "q-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-test")
    name, base, _key, model = ai_provider.chinese_provider()
    assert (name, model) == ("qwen", "qwen-flash")
    assert base == "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"


def test_deepseek_override_and_gemini_disable(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-custom")
    assert ai_provider.chinese_provider()[0] == "deepseek"
    assert ai_provider.chinese_provider()[3] == "deepseek-custom"
    monkeypatch.setenv("AI_TEXT_PROVIDER", "gemini")
    assert ai_provider.chinese_provider() is None
    assert not ai_provider.any_ai_key_configured()


def test_chat_sanitizes_and_replays_history(monkeypatch):
    monkeypatch.setenv("QWEN_API_KEY", "q-test")
    capture = []
    mock_http(monkeypatch, ["outline", "chapter"], capture)
    text, cid, error = ai_provider.chinese_chat("sys", "temat, kontakt a@b.com")
    assert (text, error) == ("outline", None) and cid.startswith("qwen-")
    text2, cid2, _ = ai_provider.chinese_chat("sys", "pisz rozdzial", cid)
    assert text2 == "chapter" and cid2 == cid
    first = capture[0]["payload"]["messages"]
    assert "a@b.com" not in first[-1]["content"]
    second = capture[1]["payload"]["messages"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "user"]
    assert capture[0]["url"].endswith("/compatible-mode/v1/chat/completions")


def test_chat_http_error_returns_none_for_fallback(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "d-test")

    def boom(req, timeout=None):
        raise urllib.error.URLError("down")
    monkeypatch.setattr(ai_provider.urllib.request, "urlopen", boom)
    text, cid, error = ai_provider.chinese_chat("sys", "prompt")
    assert text is None and cid is None and "deepseek" in error
