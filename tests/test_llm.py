"""Tests for offline_sms_buddy.llm. No Ollama server is needed: it is faked."""

from types import SimpleNamespace

import httpx
import pytest

from offline_sms_buddy import llm


# 1. The safety checks that don't depend on the AI
@pytest.mark.parametrize(
    "sms, risky",
    [
        ("Your KYC is pending. Update now at http://bit.ly/abc or account will be blocked", True),
        ("Congratulations! You won a lottery prize of Rs 50,000", True),
        ("Hi, I will reach home by 7 pm. Keep dinner ready.", False),
    ],
)
def test_looks_risky(sms, risky):
    assert llm.looks_risky(sms) is risky


@pytest.mark.parametrize(
    "sms, has_otp",
    [
        ("Your OTP is 123456. Do not share it with anyone.", True),
        ("Use verification code 9921 to log in", True),
        ("Your electricity bill of Rs 840 is due on 15th.", False),
    ],
)
def test_mentions_otp(sms, has_otp):
    assert llm.mentions_otp(sms) is has_otp


# Helpers to fake the Ollama client
@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(llm, "MODEL", "test-model")
    monkeypatch.setattr(llm, "OLLAMA_HOST", "http://localhost:11434")


def fake_client(monkeypatch, chat):
    monkeypatch.setattr(llm, "Client", lambda host: SimpleNamespace(chat=chat))


# 2. A good AI answer is turned into the three-part explanation
def test_explain_sms_returns_explanation(settings, monkeypatch):
    answer = '{"meaning": "Bill is due", "what_to_do": "Pay it", "be_careful": "Use the official app"}'
    fake_client(monkeypatch, lambda **kw: SimpleNamespace(message=SimpleNamespace(content=answer)))

    result = llm.explain_sms("Your bill is due")

    assert result.meaning == "Bill is due"
    assert result.what_to_do == "Pay it"
    assert result.be_careful == "Use the official app"


# 3. Each known problem gives a friendly error with the right kind
def test_missing_settings(monkeypatch):
    monkeypatch.setattr(llm, "MODEL", None)
    with pytest.raises(llm.SmsBuddyError) as err:
        llm.explain_sms("hello")
    assert err.value.kind == "settings_missing"


def test_ollama_not_running(settings, monkeypatch):
    def chat(**kw):
        raise httpx.ConnectError("connection refused")

    fake_client(monkeypatch, chat)
    with pytest.raises(llm.SmsBuddyError) as err:
        llm.explain_sms("hello")
    assert err.value.kind == "ollama_not_running"
    assert "start Ollama" in str(err.value)


def test_bad_ai_format(settings, monkeypatch):
    fake_client(monkeypatch, lambda **kw: SimpleNamespace(message=SimpleNamespace(content="not json")))
    with pytest.raises(llm.SmsBuddyError) as err:
        llm.explain_sms("hello")
    assert err.value.kind == "bad_ai_format"
