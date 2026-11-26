"""Streamlit-free helpers shared by the frontend UI and its unit tests.

Only the standard library is used here, so configuration and error parsing can
be tested without Streamlit, requests, a browser, or a running API. When
Streamlit runs ``frontend/main.py`` directly, this module is imported as the
top-level ``api_client`` module from the same directory.
"""

import math
import os
from urllib.parse import urlparse

DEFAULT_API_ENDPOINT = "http://localhost:8000/api/v1"
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_READ_TIMEOUT_SECONDS = 30.0


def get_api_endpoint():
    """Return the validated absolute http(s) API URL from the environment."""
    endpoint = os.getenv("FRONTEND_API_ENDPOINT", DEFAULT_API_ENDPOINT)
    parsed = urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(
            f"FRONTEND_API_ENDPOINT must be a valid absolute http(s) URL, got {endpoint!r}"
        )
    return endpoint


def _positive_timeout(name, default):
    """Parse a positive, finite timeout in seconds; fall back if invalid."""
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def get_request_timeout():
    """Return the ``(connect, read)`` requests timeout tuple from the environment."""
    return (
        _positive_timeout(
            "FRONTEND_CONNECT_TIMEOUT_SECONDS", DEFAULT_CONNECT_TIMEOUT_SECONDS
        ),
        _positive_timeout("FRONTEND_READ_TIMEOUT_SECONDS", DEFAULT_READ_TIMEOUT_SECONDS),
    )


def extract_error_detail(payload):
    """Read the unified `detail` field, falling back to the legacy `error` key."""
    if not isinstance(payload, dict):
        return str(payload)
    detail = payload.get("detail")
    if isinstance(detail, str) and detail:
        return detail
    if isinstance(detail, list):
        messages = []
        for item in detail:
            if isinstance(item, dict):
                location = ".".join(str(part) for part in item.get("loc", []))
                message = item.get("msg", "Invalid value")
                messages.append(f"{location}: {message}" if location else str(message))
            else:
                messages.append(str(item))
        if messages:
            return "; ".join(messages)
    legacy = payload.get("error")
    if legacy:
        return str(legacy)
    return "Unknown error"


def api_error_message(response):
    """Format an API error for display, including code/request_id when present."""
    try:
        payload = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    message = extract_error_detail(payload)
    if isinstance(payload, dict):
        context = []
        if payload.get("code"):
            context.append(f"code={payload['code']}")
        if payload.get("request_id"):
            context.append(f"request_id={payload['request_id']}")
        if context:
            return f"{message} ({', '.join(context)})"
    return message
