"""Offline SMS Buddy: the Streamlit page."""

import sentry_sdk
import streamlit as st

from offline_sms_buddy.monitoring import init_sentry, report_warning
from offline_sms_buddy.llm import (
    SmsBuddyError,
    explain_sms,
    looks_risky,
    mentions_otp,
)

SENTRY_ON = init_sentry()

st.set_page_config(page_title="Offline SMS Buddy", page_icon="📱", layout="centered")

# Larger text and buttons for older users
st.markdown(
    """
    <style>
    html, body, p, li, label, .stMarkdown { font-size: 21px !important; line-height: 1.6; }
    h1 { font-size: 44px !important; text-align: center; }
    h2, h3 { font-size: 30px !important; }
    .stTextArea textarea { font-size: 22px !important; }
    div.stButton > button {
        font-size: 24px !important;
        padding: 0.6em 1.2em;
        width: 100%;
        border-radius: 12px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("📱 Offline SMS Buddy")

sms = st.text_area(
    "Paste a confusing SMS below:",
    height=180,
    placeholder="Paste SMS here...",
)

def analyse(sms: str):
    """One traced run: AI explanation, then the rule-based safety checks.

    Each button press is its own trace. Only numbers, true/false values and
    fixed labels go on the spans, never the SMS or the AI's answer.
    """
    sentry_sdk.new_trace()
    with sentry_sdk.start_span(
        name="sms_buddy.explain",
        attributes={
            "sentry.op": "gen_ai.invoke_agent",  # shows up under AI Agents
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "Offline SMS Buddy",
            "sms.chars": len(sms),
        },
    ) as root:
        try:
            result = explain_sms(sms)
        except SmsBuddyError as e:
            root.set_attribute("outcome", e.kind)
            raise
        with sentry_sdk.start_span(name="safety.rule_check", attributes={"sentry.op": "function"}) as check:
            risky, otp = looks_risky(sms), mentions_otp(sms)
            check.set_attributes({"safety.risky": risky, "safety.otp": otp})
        root.set_attribute("outcome", "ok")
    return result, risky, otp


if st.button("Explain SMS", type="primary"):
    if not sms.strip():
        st.warning("Please paste an SMS in the box first.")
    else:
        with st.spinner("Reading your SMS... this can take a few seconds."):
            try:
                result, risky, otp = analyse(sms.strip())
            except SmsBuddyError as e:
                report_warning(e.kind)
                st.error(str(e))
                st.stop()
            except Exception as e:
                sentry_sdk.capture_exception(e)
                st.error("Something went wrong. Please press the button again.")
                st.stop()

        # Safety warnings that don't depend on the AI
        if risky:
            st.error(
                "🚨 This SMS may be a scam. Do not click any link in it. "
                "Call your bank or company using the number on your card or their official app."
            )
        if otp:
            st.warning("🔑 Never share an OTP with anyone, even if they say they are from the bank.")

        st.divider()
        st.subheader("🧠 Simple Explanation")
        st.write(result.meaning)

        st.subheader("⚠️ What should I do?")
        st.write(result.what_to_do)

        st.subheader("🛑 Be careful about")
        st.write(result.be_careful)

st.divider()
st.subheader("🔒 Privacy")
st.write(
    "Your SMS is processed on this computer. "
    "No SMS is sent to a cloud AI service."
)
if SENTRY_ON:
    st.caption(
        "Crash reports (error type only, never your SMS) are sent to help fix bugs."
    )