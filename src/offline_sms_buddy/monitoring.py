"""Optional crash reporting with Sentry.

Sentry is OFF unless SENTRY_DSN is set in the .env file, so the app stays
fully offline by default. When it is on, only the error type and stack trace
are sent: never the SMS text, the AI prompt or the AI answer.
"""

import os
from importlib.metadata import PackageNotFoundError, version

import sentry_sdk
from dotenv import load_dotenv

load_dotenv()

_REDACTED = "[redacted]"


def _release() -> str | None:
    try:
        return f"offline-sms-buddy@{version('offline-sms-buddy')}"
    except PackageNotFoundError:
        return None


def _scrub_event(event, hint):
    """Last line of defence: strip anything that could hold SMS content."""
    for exc in (event.get("exception") or {}).get("values", []):
        # Messages like pydantic's ValidationError echo the AI answer.
        if exc.get("value"):
            exc["value"] = _REDACTED
    # Stack frames can carry local variables (e.g. the SMS): drop them all.
    for group in ("exception", "threads"):
        for item in (event.get(group) or {}).get("values", []):
            for frame in (item.get("stacktrace") or {}).get("frames", []):
                frame.pop("vars", None)
    for key in ("request", "extra", "user"):
        event.pop(key, None)
    if event.get("logentry"):
        event["logentry"] = {"message": _REDACTED}
    return event


def _scrub_breadcrumb(crumb, hint):
    # Keep only HTTP breadcrumbs (URL + status code), drop their bodies.
    if crumb.get("category") != "httplib":
        return None
    crumb.pop("message", None)
    data = crumb.get("data") or {}
    crumb["data"] = {k: v for k, v in data.items() if k in ("url", "method", "status_code")}
    return crumb


# Span attributes whose names suggest text content are dropped.
_SPAN_TEXT_HINTS = ("body", "prompt", "message", "content", "input", "output", "query")


# Token counts are numbers, not text, and Sentry's AI dashboards need them.
_SPAN_SAFE_KEYS = {
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.total_tokens",
}


def _scrub_span(span, hint):
    attrs = span.get("attributes") or {}
    for key in list(attrs):
        if key in _SPAN_SAFE_KEYS:
            continue
        if any(h in key.lower() for h in _SPAN_TEXT_HINTS):
            attrs.pop(key)
    return span


def init_sentry() -> bool:
    """Start Sentry once per process. Returns True if it is active."""
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    if sentry_sdk.is_initialized():
        return True  # Streamlit reruns the script on every click

    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
        release=_release(),
        server_name="",  # don't send the computer's hostname
        # Trace every button press (set lower if traffic grows)
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "1.0")),
        trace_propagation_targets=[],  # don't add trace headers to Ollama calls
        data_collection={
            "user_info": False,
            "http_bodies": [],  # the request to Ollama contains the SMS
            "gen_ai": {"inputs": False, "outputs": False},
            "stack_frame_variables": False,  # local vars hold the SMS
            "url_query_params": {"mode": "off"},
            "cookies": {"mode": "off"},
        },
        before_send=_scrub_event,
        before_breadcrumb=_scrub_breadcrumb,
        before_send_span=_scrub_span,
    )
    return True


def report_warning(kind: str) -> None:
    """Report an expected problem as a warning, using only its fixed label."""
    if not sentry_sdk.is_initialized():
        return
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("error_kind", kind)
        scope.fingerprint = ["sms-buddy-warning", kind]  # one issue per kind
        sentry_sdk.capture_message(f"Expected problem: {kind}", level="warning")
