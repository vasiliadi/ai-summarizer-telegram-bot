from __future__ import annotations

import logging
import time
import traceback
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import urljoin

from curl_cffi import requests
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
from curl_cffi.requests.exceptions import ProxyError, Timeout
from curl_cffi.requests.utils import requote_uri
from tavily.errors import TimeoutError as TavilyTimeoutError
from tenacity import (
    RetryError,
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)

from config import (
    BLOCK_DETECTOR_MODEL_ID,
    OPENROUTER_APP_TITLE,
    OPENROUTER_APP_URL,
    OPENROUTER_DECISIONS_URL,
)
from domain import PrefixedText, Resolution
from exceptions import WebParseError
from redaction import redact_text, redact_url
from utils import pin_public_url, proxy_rotation, with_total_timeout

if TYPE_CHECKING:
    from curl_cffi import CurlOpt
    from exa_py import Exa
    from tavily import TavilyClient
    from tenacity import _utils as tenacity_utils

logger = logging.getLogger(__name__)
tenacity_logger = cast("tenacity_utils.LoggerProtocol", logger)


class BlockedPageDetector:
    """Asks JEV whether an extraction is a block page rather than the content.

    Exa and Tavily are sometimes refused by the site and return what it shows
    instead — a region block, a bot check, an access-denied or login page — as
    ordinary non-empty text. JEV answers one yes/no question over the text with
    a probability; calibrated on 2026-09-30, block pages scored 0.83-0.99 and
    real pages (including an article *about* regional blocking) 0.01-0.03.
    """

    _QUESTION: ClassVar[str] = (
        "Is this page a block, access-denied or error page instead of the "
        "requested content?"
    )
    _CRITERIA: ClassVar[dict[str, str]] = {
        "true": (
            "The text is what a site shows instead of its content: a region or "
            "access block, a bot check or CAPTCHA, a login or paywall, a "
            "JavaScript-required notice, or an error page."
        ),
        "false": (
            "The text carries the page's actual content, such as an article, "
            "documentation, a post or a discussion, even if it mentions blocking "
            "or errors."
        ),
    }

    _THRESHOLD: ClassVar[float] = 0.5
    _TIMEOUT: ClassVar[int] = 30
    # Only the head goes to JEV: a block page is short, and an uncapped
    # extraction can overflow JEV's input limit.
    _MAX_CHARS: ClassVar[int] = 20000

    def __init__(self, api_key: str) -> None:
        """Store the injected OpenRouter API key."""
        self._api_key = api_key

    def is_blocked(self, content: str, url: str) -> bool:
        """Return True when JEV judges the extraction to be a block page.

        Fails open: any detector error is logged and treated as not blocked, so
        a JEV outage can never break web parsing.
        """
        body = {
            "model": BLOCK_DETECTOR_MODEL_ID,
            "state": content[: self._MAX_CHARS],
            "questions": {
                "blocked": {
                    "type": "noul",
                    "instructions": self._QUESTION,
                    "criteria": self._CRITERIA,
                },
            },
        }
        try:
            response = requests.post(
                OPENROUTER_DECISIONS_URL,
                json=body,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "HTTP-Referer": OPENROUTER_APP_URL,
                    "X-Title": OPENROUTER_APP_TITLE,
                },
                timeout=self._TIMEOUT,
            )
            response.raise_for_status()
            probability = float(response.json()["answers"]["blocked"]["noul"])
        except Exception:  # best-effort: never let detection break parsing
            logger.warning(
                "Block-page check failed for %s",
                redact_url(url),
                exc_info=True,
            )
            return False
        if probability >= self._THRESHOLD:
            logger.warning(
                "JEV flagged %s as a block page (p=%.2f)",
                redact_url(url),
                probability,
            )
            return True
        return False


class ParserBackend(ABC):
    """Abstract base for URL content-extraction backends."""

    name: str
    prefix: str

    @abstractmethod
    def parse(self, url: str) -> str:
        """Extract main textual content from a URL."""


class ExaBackend(ParserBackend):
    """Exa.ai URL extraction backend."""

    name = "Exa"
    prefix = "🌐"

    def __init__(self, client: Exa) -> None:
        """Store the injected Exa client."""
        self._client = client

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_fixed(5),
        retry=retry_if_exception_type(WebParseError),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=True,
    )
    def parse(self, url: str) -> str:
        """Extract main textual content from a URL using Exa.ai.

        Raises:
            WebParseError: If Exa returns no results or empty content. Retried
                once (2 total attempts) before re-raising.

        """
        response = self._client.get_contents(
            urls=[url],
            text={"verbosity": "compact"},
            max_age_hours=0,
        )
        results = response.results or []
        if not results:
            msg = f"Exa could not extract content from {redact_url(url)}"
            logger.warning(msg)
            raise WebParseError(msg)
        content = (results[0].text or "").strip()
        if not content:
            msg = f"Exa returned empty content for {redact_url(url)}"
            logger.warning(msg)
            raise WebParseError(msg)
        return content


class TavilyBackend(ParserBackend):
    """Tavily URL extraction backend."""

    name = "Tavily"
    prefix = "🕸️"

    def __init__(self, client: TavilyClient) -> None:
        """Store the injected Tavily client."""
        self._client = client

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_fixed(5),
        retry=retry_if_exception_type(TavilyTimeoutError),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=False,
    )
    def parse(self, url: str) -> str:
        """Extract main textual content from a URL using Tavily.

        Raises:
            WebParseError: If Tavily returns no results or empty content.
            RetryError: If Tavily keeps timing out after all retry attempts.

        """
        response = self._client.extract(urls=[url], format="markdown")
        results = response.get("results") or []
        if not results:
            failed = response.get("failed_results") or []
            # Only the reason: each entry also repeats the URL.
            reasons = redact_text(
                "; ".join(str(result.get("error")) for result in failed),
            )
            msg = f"Tavily could not extract content from {redact_url(url)}: {reasons}"
            logger.warning(msg)
            raise WebParseError(msg)
        content = (results[0].get("raw_content") or "").strip()
        if not content:
            msg = f"Tavily returned empty content for {redact_url(url)}"
            logger.warning(msg)
            raise WebParseError(msg)
        return content


class UrlResolver:
    """Resolves a URL to its final post-redirect destination, guarding against SSRF."""

    _TIMEOUT: ClassVar[int] = 10
    _MAX_SECONDS: ClassVar[int] = 60
    _MAX_REQUESTS: ClassVar[int] = 10
    _ATTEMPTS: ClassVar[int] = 3
    _RETRY_DELAY: ClassVar[float] = 1.0
    _REDIRECT_CODES: ClassVar[frozenset[int]] = frozenset({301, 302, 303, 307, 308})

    def resolve(self, url: str) -> str:
        """Return the final URL after following redirects; the original on failure.

        See `resolution`.
        """
        return self.resolution(url).url

    def resolution(self, url: str) -> Resolution:
        """Follow redirects and say whether a request error cut the chain short.

        See architecture.md → *Redirects are resolved before parsing, behind an SSRF
        guard*.
        """
        deadline = time.monotonic() + self._MAX_SECONDS
        try:
            pins = pin_public_url(url, deadline)
        except Timeout:
            logger.warning("DNS lookup timed out for %s", redact_url(url))
            return Resolution(url, interrupted=True)
        if pins is None:
            logger.warning("Blocked non-public URL: %s", redact_url(url))
            return Resolution(url, interrupted=False)
        proxies = proxy_rotation()
        # Every URL that passed the guard, with its pinned addresses, in order.
        hops = [(url, pins)]
        attempt = 0
        while True:  # each pass ends in a return or a retry; no exhausted-loop path
            attempt += 1
            try:
                return Resolution(
                    self._follow(url, hops, next(proxies) or None, deadline),
                    interrupted=False,
                )
            except Exception as e:  # best-effort: keep the last hop that passed
                if not self._retryable(e) or attempt == self._ATTEMPTS:
                    logger.warning(
                        "Could not resolve redirects for %s (attempt %d/%d)\n%s",
                        redact_url(url),
                        attempt,
                        self._ATTEMPTS,
                        # Not exc_info: urljoin's error can quote the userinfo.
                        redact_text(traceback.format_exc()),
                    )
                    return Resolution(
                        self._resolved(url, hops[-1][0]),
                        interrupted=True,
                    )
                logger.warning(
                    "Redirect request for %s failed (attempt %d/%d), retrying: %s: %s",
                    redact_url(url),
                    attempt,
                    self._ATTEMPTS,
                    type(e).__name__,
                    e,
                )
                time.sleep(self._RETRY_DELAY)

    @staticmethod
    def _retryable(error: Exception) -> bool:
        """Return True for a dropped connection or proxy failure, never a timeout."""
        return isinstance(
            error,
            (CurlConnectionError, ProxyError),
        ) and not isinstance(error, Timeout)

    def _follow(
        self,
        url: str,
        hops: list[tuple[str, dict[CurlOpt, list[str] | str]]],
        proxy: str | None,
        deadline: float,
    ) -> str:
        """Follow the chain from `hops[-1]`, appending each hop that passes the guard.

        `hops` outlives a raised request error, so a retry resumes where it stopped.
        """
        with requests.Session() as session:
            while len(hops) <= self._MAX_REQUESTS:
                current, pins = hops[-1]
                # See architecture.md → *Checked addresses are pinned*.
                session.curl_options = with_total_timeout(
                    None if proxy else pins,
                    deadline,
                )
                target = self._redirect_target(session, current, proxy)
                if target is None:
                    return self._resolved(url, current)
                target_pins = pin_public_url(target, deadline)
                if target_pins is None:
                    logger.warning(
                        "Blocked redirect to non-public host: %s -> %s",
                        redact_url(url),
                        redact_url(target),
                    )
                    return url
                hops.append((target, target_pins))
        logger.warning("Too many redirects for %s", redact_url(url))
        return url

    @staticmethod
    def _resolved(url: str, final: str) -> str:
        if final != url:
            logger.info("Resolved %s -> %s", redact_url(url), redact_url(final))
        return final

    def _redirect_target(
        self,
        session: requests.Session,
        url: str,
        proxy: str | None,
    ) -> str | None:
        """Request `url` without following redirects; return the absolute target."""
        response = session.get(
            url,
            stream=True,
            allow_redirects=False,
            impersonate="chrome",
            verify=True,
            timeout=self._TIMEOUT,
            proxy=proxy,
        )
        try:
            if response.status_code not in self._REDIRECT_CODES:
                return None
            location = response.headers.get("location")
        finally:
            response.close()
        return requote_uri(urljoin(url, location)) if location else None


class WebParser:
    """Orchestrate redirect resolution, then primary→fallback content extraction."""

    def __init__(
        self,
        primary: ParserBackend,
        fallback: ParserBackend,
        resolver: UrlResolver,
        detector: BlockedPageDetector,
    ) -> None:
        """Store the backends, the URL resolver and the block-page detector."""
        self._primary = primary
        self._fallback = fallback
        self._resolver = resolver
        self._detector = detector

    def _extract(self, backend: ParserBackend, url: str) -> PrefixedText:
        """Parse with one backend, rejecting a block page as a parse failure.

        Checked here, outside the backends' own `@retry`, so a block page is not
        fetched again: the site would only refuse the backend a second time.
        """
        text = backend.parse(url)
        if self._detector.is_blocked(text, url):
            msg = f"{backend.name} returned a block page for {redact_url(url)}"
            logger.warning(msg)
            raise WebParseError(msg)
        return PrefixedText(text=text, prefix=backend.prefix)

    def parse(self, url: str) -> PrefixedText:
        """Resolve redirects, then extract main textual content from the URL.

        Resolves the final destination (best-effort, SSRF-guarded), parses with
        the primary backend first, and falls back to the secondary on failure —
        including a block page.

        Returns:
            PrefixedText: The extracted content and source display prefix.

        Raises:
            WebParseError: If both backends fail.
            Exception: Any non-retryable primary error propagates immediately
                without attempting the fallback.

        """
        url = self._resolver.resolve(url)
        try:
            return self._extract(self._primary, url)
        except WebParseError as primary_error:
            logger.warning(
                "%s parsing backend failed, falling back to %s: %s",
                self._primary.name,
                self._fallback.name,
                primary_error,
            )
            try:
                return self._extract(self._fallback, url)
            except (WebParseError, RetryError) as fallback_error:
                logger.warning(
                    "%s fallback backend also failed: %s",
                    self._fallback.name,
                    fallback_error,
                )
                msg = "Both parsing backends failed"
                raise WebParseError(msg) from fallback_error
