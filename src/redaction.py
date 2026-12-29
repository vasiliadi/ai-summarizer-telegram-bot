"""Removes secrets from text and URLs on their way to logs and Sentry."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from sentry_sdk._types import Event, Hint, Log

_URL_RE = re.compile(r"https?://[^\s\"<>]+", re.IGNORECASE)
_PATH_PARAMS_RE = re.compile(r";[^/]*")
_BOT_TOKEN_RE = re.compile(r"/bot\d+:[\w-]+")
# `requests` names only the path and query of a URL it failed to reach.
_RELATIVE_QUERY_RE = re.compile(r"(with url: [^\s?]*)\?\S*")
# `urllib.parse` quotes the whole netloc, userinfo included, when it rejects it.
_NETLOC_USERINFO_RE = re.compile(r"(netloc ').*@")
_DROPPED_KEYS = frozenset({"url.query", "url.fragment"})


def redact_url(url: str) -> str:
    """Return `url` without userinfo, path parameters, query and fragment.

    See architecture.md → *Logs and exceptions carry redacted URLs*.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<malformed URL>"
    host = parts.netloc.rpartition("@")[2]
    path = _PATH_PARAMS_RE.sub("", parts.path)
    return urlunsplit((parts.scheme, host, path, "", ""))


def redact_text(text: str) -> str:
    """Redact every URL in `text`, and the bot token in a Telegram API path."""
    text = _URL_RE.sub(lambda match: redact_url(match[0]), text)
    text = _RELATIVE_QUERY_RE.sub(r"\1", text)
    text = _NETLOC_USERINFO_RE.sub(r"\1", text)
    return _BOT_TOKEN_RE.sub("/bot<token>", text)


def _redact(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items() if k not in _DROPPED_KEYS}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def redact_event(event: Event, _hint: Hint) -> Event:
    """Sentry `before_send` hook: redact an event, breadcrumbs included."""
    return cast("Event", _redact(event))


def redact_log(log: Log, _hint: Hint) -> Log:
    """Sentry `before_send_log` hook: redact a log record and its parameters."""
    return cast("Log", _redact(log))
