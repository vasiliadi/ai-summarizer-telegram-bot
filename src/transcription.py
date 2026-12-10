from __future__ import annotations

import codecs
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from curl_cffi import requests as curl_requests
from curl_cffi.requests.exceptions import RequestException
from curl_cffi.requests.utils import requote_uri
from defusedxml.ElementTree import ParseError
from openai import APIError
from openai.types.audio import Transcription
from requests.exceptions import ChunkedEncodingError, ProxyError, SSLError
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    IpBlocked,
    NoTranscriptFound,
    RequestBlocked,
)
from youtube_transcript_api.formatters import TextFormatter
from youtube_transcript_api.proxies import GenericProxyConfig
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from config import YT_HOSTS
from domain import PrefixedText
from exceptions import (
    FetchTranscriptError,
    TranscriptDownloadError,
    TranscriptionError,
)
from utils import (
    clean_up,
    generate_temporary_name,
    is_public_url,
    pocketcasts_episode,
    pocketcasts_uuids,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from openai import OpenAI
    from tenacity import _utils as tenacity_utils
    from yt_dlp import _YoutubeDLOptions

logger = logging.getLogger(__name__)
tenacity_logger = cast("tenacity_utils.LoggerProtocol", logger)


class AudioTranscriber:
    """Transcribes audio files with MAI-Transcribe-2.5 on OpenRouter."""

    _MODEL: ClassVar[str] = "microsoft/mai-transcribe-2.5"
    # OpenRouter's cap on a multipart upload: 25 MB, as OpenAI's.
    _MAX_BYTES: ClassVar[int] = 25_000_000

    def __init__(self, client: OpenAI) -> None:
        """Store the injected `openai` client, pointed at OpenRouter."""
        self._client = client

    def transcribe(self, file: str) -> str:
        """Transcribe an audio file with MAI-Transcribe-2.5 on OpenRouter.

        Raises:
            TranscriptionError: If the file is over the upload cap, the
                request fails after the SDK's own retries, or a 200 response
                carries no text.

        """
        # See architecture.md → *Transcription on OpenRouter*.
        path = Path(file)
        if path.stat().st_size > self._MAX_BYTES:
            msg = f"Audio is over OpenRouter's {self._MAX_BYTES} byte upload cap"
            raise TranscriptionError(msg)
        try:
            with path.open("rb") as audio:
                raw = self._client.audio.transcriptions.with_raw_response.create(
                    model=self._MODEL,
                    file=audio,
                )
        except APIError as e:
            msg = "OpenRouter transcription failed"
            raise TranscriptionError(msg) from e
        try:
            parsed = raw.parse(to=Transcription)
        except APIError, ValueError:
            parsed = None
        # The SDK hands back a non-JSON body as a plain string.
        text = parsed.text if isinstance(parsed, Transcription) else None
        if not isinstance(text, str):
            msg = (
                f"OpenRouter transcription {raw.headers.get('x-generation-id')} "
                f"(HTTP {raw.status_code}) returned no text: "
                f"{raw.http_response.text[:500]!r}"
            )
            raise TranscriptionError(msg)
        return text


class TranscriptBackend(ABC):
    """Abstract base for YouTube transcript-fetching backends."""

    name: str
    prefix: str

    @abstractmethod
    def fetch(
        self,
        url: str,
        video_id: str,
        proxies: Iterator[str],
    ) -> str:
        """Fetch transcript text; backends use the argument(s) they need.

        Each retry attempt draws the next proxy from `proxies`.
        """


class ApiBackend(TranscriptBackend):
    """youtube_transcript_api transcript backend (primary by default)."""

    name = "youtube_transcript_api"
    prefix = "📺"

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_fixed(10),
        retry=retry_if_exception_type(
            (
                ParseError,
                IpBlocked,
                RequestBlocked,
                ProxyError,
                SSLError,
                ChunkedEncodingError,
            ),
        ),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=False,
    )
    def fetch(
        self,
        url: str,  # noqa: ARG002
        video_id: str,
        proxies: Iterator[str],
    ) -> str:
        """Retrieve and format a YouTube transcript via youtube_transcript_api.

        Raises:
            NoTranscriptFound: If no transcript is found in any language.
            CouldNotRetrieveTranscript: Subclasses propagate to the caller.
            RetryError: If transient errors persist after retries.

        """
        proxy = next(proxies)
        if proxy:
            ytt_api = YouTubeTranscriptApi(
                proxy_config=GenericProxyConfig(https_url=proxy),
            )
        else:
            ytt_api = YouTubeTranscriptApi()

        try:
            transcript = ytt_api.fetch(video_id)
        except NoTranscriptFound:
            transcript_list = ytt_api.list(video_id)
            language_codes = [t.language_code for t in transcript_list]
            # Deliberate; do not shorten. See architecture.md →
            # *YouTube transcript cooldown*.
            time.sleep(60)
            transcript = ytt_api.fetch(video_id, languages=language_codes)
        return TextFormatter().format_transcript(transcript)


class YtDlpBackend(TranscriptBackend):
    """yt-dlp subtitle-download transcript backend (fallback by default)."""

    name = "yt-dlp"
    prefix = "📹"

    @staticmethod
    def _vtt_to_text(vtt_path: Path) -> str:
        """Convert a VTT subtitle file to plain text, collapsing consecutive repeats.

        Only adjacent duplicates are dropped; a line recurring later is kept.
        """
        lines = vtt_path.read_text(encoding="utf-8").splitlines()
        out: list[str] = []
        prev = ""
        in_note = False
        for i, raw in enumerate(lines):
            line = raw.strip()
            if not line:
                in_note = False
                continue
            if in_note:
                continue
            if "-->" in line:
                continue
            if line.startswith(("WEBVTT", "Kind:", "Language:")):
                continue
            if line.startswith("NOTE"):
                in_note = True
                continue
            next_line = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if "-->" in next_line:
                continue
            clean = re.sub(r"<[^>]*>", "", line)
            clean = (
                clean.replace("&amp;", "&").replace("&gt;", ">").replace("&lt;", "<")
            )
            if clean and clean != prev:
                out.append(clean)
                prev = clean
        return "\n".join(out)

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_fixed(10),
        retry=retry_if_exception_type(TranscriptDownloadError),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=False,
    )
    def fetch(  # noqa: C901, PLR0912, PLR0915
        self,
        url: str,
        video_id: str,  # noqa: ARG002
        proxies: Iterator[str],
    ) -> str:
        """Retrieve a YouTube transcript by downloading subtitles via yt-dlp.

        Prefers manual subtitles (English first), else original-language auto captions.

        Raises:
            DownloadError: If no subtitles are available or vtt conversion fails.
            TranscriptDownloadError: Wraps transient yt-dlp failures; retried once.
            RetryError: If TranscriptDownloadError persists after all retries.

        """
        temp_basename = generate_temporary_name()
        proxy = next(proxies)
        probe_opts: _YoutubeDLOptions = {
            "proxy": proxy,
            "noplaylist": True,
            "skip_download": True,  # ty: ignore[invalid-argument-type]  # pyrefly: ignore[bad-assignment]
            "quiet": True,
            "nocheckcertificate": False,
        }

        # Phase 1: probe available subtitle tracks (no download, no temp files).
        try:
            with YoutubeDL(probe_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except DownloadError as e:
            logger.warning("yt-dlp probe failed: %s: %s", type(e).__name__, e)
            raise TranscriptDownloadError(str(e)) from e
        except Exception as e:
            logger.warning(
                "yt-dlp probe failed unexpectedly: %s: %s",
                type(e).__name__,
                e,
            )
            msg = "yt-dlp probe failed"
            raise TranscriptDownloadError(msg) from e

        if info is None:
            msg = "No subtitles available via yt-dlp"
            raise DownloadError(msg)

        manual = info.get("subtitles") or {}
        auto = info.get("automatic_captions") or {}

        # yt-dlp lists "live_chat" under subtitles for live-stream replays; it is not
        # a real subtitle track and cannot be converted to vtt, so drop it.
        manual_langs = [lang for lang in manual if lang != "live_chat"]

        chosen_langs: list[str]
        if manual_langs:
            en_manual = next(
                (lang for lang in manual_langs if lang.startswith("en")),
                None,
            )
            orig = info.get("language")
            chosen_langs = [
                en_manual
                or next(
                    (lang for lang in manual_langs if lang == orig),
                    manual_langs[0],
                ),
            ]
        elif auto:
            orig = info.get("language")
            if orig and orig in auto:
                chosen_langs = [orig]
            else:
                chosen_langs = [
                    next(
                        (lang for lang in auto if lang.endswith("-orig")),
                        next(iter(auto)),
                    ),
                ]
        else:
            msg = "No subtitles available via yt-dlp"
            raise DownloadError(msg)

        ydl_opts: _YoutubeDLOptions = {
            **probe_opts,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": chosen_langs,
            "subtitlesformat": "vtt/best",
            "postprocessors": [
                {
                    "key": "FFmpegSubtitlesConvertor",
                    "format": "vtt",
                    "when": "before_dl",
                },
            ],
            "outtmpl": temp_basename,
        }

        # Phase 2: download and convert subtitles.
        try:
            try:
                with YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])
            except DownloadError as e:
                logger.warning(
                    "yt-dlp subtitle fetch failed: %s: %s",
                    type(e).__name__,
                    e,
                )
                raise TranscriptDownloadError(str(e)) from e
            except Exception as e:
                logger.warning(
                    "yt-dlp subtitle fetch failed unexpectedly: %s: %s",
                    type(e).__name__,
                    e,
                )
                msg = "yt-dlp subtitle fetch failed"
                raise TranscriptDownloadError(msg) from e

            vtt_files = list(Path.cwd().glob(f"{temp_basename}.*.vtt"))

            if not vtt_files:
                msg = "No subtitles available via yt-dlp"
                raise DownloadError(msg)

            try:
                return self._vtt_to_text(min(vtt_files))
            except Exception as e:
                msg = "Failed to read downloaded VTT file"
                raise DownloadError(msg) from e
        finally:
            for f in Path.cwd().glob(f"{temp_basename}.*"):
                clean_up(file=str(f))


class YouTubeTranscriber:
    """Orchestrate primary→fallback transcript fetching across backends."""

    def __init__(
        self,
        primary: TranscriptBackend,
        fallback: TranscriptBackend,
    ) -> None:
        """Store the primary and fallback transcript backends."""
        self._primary = primary
        self._fallback = fallback

    @staticmethod
    def _extract_video_id(url: str) -> str | None:
        """Extract the video id from any supported YouTube URL form.

        Returns:
            None if the host is not YouTube or the URL carries no id.

        """
        parts = urlsplit(url)
        hostname = (parts.hostname or "").lower()
        hostname = hostname.removeprefix("www.")
        if hostname not in YT_HOSTS:
            return None
        if hostname == "youtu.be":
            video_id = parts.path.lstrip("/").split("/", 1)[0]
            return video_id or None
        path_parts = [p for p in parts.path.split("/") if p]
        prefixed_paths = ("live", "shorts", "embed")
        if len(path_parts) >= 2 and path_parts[0] in prefixed_paths:  # noqa: PLR2004
            return path_parts[1]
        if path_parts and path_parts[0] == "watch":
            return parse_qs(parts.query).get("v", [None])[0]
        return None

    @staticmethod
    def _fetch_validated(
        backend: TranscriptBackend,
        url: str,
        video_id: str,
        proxies: Iterator[str],
    ) -> str:
        """Fetch from a backend; an empty transcript raises, so the caller falls back.

        Raises:
            FetchTranscriptError: If the backend returns empty content.

        """
        text = backend.fetch(url, video_id, proxies)
        if not text.strip():
            msg = f"{backend.name} returned an empty transcript"
            raise FetchTranscriptError(msg)
        return text

    def get_transcript(
        self,
        url: str,
        proxies: Iterator[str],
    ) -> PrefixedText:
        """Retrieve a YouTube video's transcript, falling back on any primary failure.

        Both backends share one proxy rotation; the fallback starts on the next proxy.

        Returns:
            PrefixedText: The transcript and the prefix of the backend that served it.

        Raises:
            ValueError: If the URL format is not recognized.
            FetchTranscriptError: If both backends fail.

        """
        video_id = self._extract_video_id(url)
        if video_id is None:
            msg = "Unknown URL"
            raise ValueError(msg)

        try:
            text = self._fetch_validated(self._primary, url, video_id, proxies)
        except Exception as primary_error:
            # Any primary failure — expected or not — should try the fallback;
            # crashing here would skip the second engine entirely.
            logger.warning(
                "%s transcript backend failed, falling back to %s: %s",
                self._primary.name,
                self._fallback.name,
                primary_error,
            )
            try:
                text = self._fetch_validated(self._fallback, url, video_id, proxies)
            except Exception as fallback_error:
                logger.warning(
                    "%s fallback backend also failed: %s",
                    self._fallback.name,
                    fallback_error,
                )
                msg = "Both transcript backends failed"
                raise FetchTranscriptError(msg) from fallback_error
            return PrefixedText(text=text, prefix=self._fallback.prefix)
        return PrefixedText(text=text, prefix=self._primary.prefix)


class CastroTranscriber:
    """Reads the transcript Castro publishes on an episode page."""

    prefix = "🎙️"
    _TIMEOUT: ClassVar[int] = 30

    def get_transcript(self, url: str) -> PrefixedText:
        """Scrape a Castro episode page for its transcript, timestamps included.

        Raises:
            FetchTranscriptError: If the page cannot be fetched or has no transcript.

        """
        try:
            response = curl_requests.get(
                requote_uri(url),
                impersonate="chrome",
                verify=True,
                timeout=self._TIMEOUT,
            )
            try:
                response.raise_for_status()
                soup = BeautifulSoup(response.content, "html.parser")
            finally:
                response.close()
        except RequestException as e:
            msg = "Failed to fetch the Castro episode page"
            raise FetchTranscriptError(msg) from e
        text = "\n".join(
            paragraph.get_text(" ", strip=True)
            for paragraph in soup.select("div.transcript-content p")
        )
        if not text.strip():
            msg = "Castro episode page has no transcript"
            raise FetchTranscriptError(msg)
        return PrefixedText(text=text, prefix=self.prefix)


class PocketCastsTranscriber:
    """Reads the publisher's transcript Pocket Casts lists for an episode."""

    prefix = "🎙️"
    _TIMEOUT: ClassVar[int] = 30
    _MAX_REQUESTS: ClassVar[int] = 10
    _MAX_BYTES: ClassVar[int] = 5 * 1024 * 1024
    _REDIRECT_CODES: ClassVar[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
    _CHARSET_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"charset=\"?([\w.:-]+)",
        re.IGNORECASE,
    )
    _TYPE_PREFERENCE: ClassVar[tuple[str, ...]] = (
        "text/vtt",
        "application/srt",
        "application/x-subrip",
        "application/json",
        "text/html",
    )

    def get_transcript(self, url: str) -> PrefixedText:
        """Fetch the transcript file the podcast's feed links for this episode, as is.

        Raises:
            FetchTranscriptError: If the episode has no transcript or a fetch fails.

        """
        # See architecture.md → *Podcast pages give the audio URL*.
        podcast_uuid, episode_uuid = pocketcasts_uuids(url)
        try:
            notes = json.loads(
                self._fetch(
                    f"https://podcast-api.pocketcasts.com/mobile/show_notes/full/{podcast_uuid}",
                ),
            )
            listed = pocketcasts_episode(notes, episode_uuid).get("transcripts")
            transcripts = [
                t
                for t in (listed if isinstance(listed, list) else [])
                if isinstance(t, dict) and isinstance(t.get("url"), str) and t["url"]
            ]
            if not transcripts:
                msg = "Pocket Casts episode has no transcript"
                raise FetchTranscriptError(msg)
            # The feed lists the original language first; others are translations.
            language = transcripts[0].get("language")
            transcript = min(
                (t for t in transcripts if t.get("language") == language),
                key=self._type_rank,
            )
            text = self._fetch_public(transcript["url"])
        except (RequestException, ValueError, LookupError) as e:
            msg = "Failed to fetch the Pocket Casts transcript"
            raise FetchTranscriptError(msg) from e
        if not text.strip():
            msg = "Pocket Casts episode has no transcript"
            raise FetchTranscriptError(msg)
        return PrefixedText(text=text, prefix=self.prefix)

    @classmethod
    def _type_rank(cls, transcript: dict[str, str]) -> int:
        mime = transcript.get("type", "")
        if mime in cls._TYPE_PREFERENCE:
            return cls._TYPE_PREFERENCE.index(mime)
        return len(cls._TYPE_PREFERENCE)

    @classmethod
    def _fetch_public(cls, url: str) -> str:
        """GET a publisher-supplied text file, refusing non-public hops and big bodies.

        Raises:
            FetchTranscriptError: On a non-public hop, too many redirects, or a body
                over `_MAX_BYTES`.
            UnicodeDecodeError: If the body is not in its declared charset or UTF-8.
            LookupError: If the declared charset is unknown.

        """
        # See architecture.md → *Podcast pages give the audio URL*.
        for _ in range(cls._MAX_REQUESTS):
            if not is_public_url(url):
                msg = f"Transcript URL is not a public address: {url}"
                raise FetchTranscriptError(msg)
            response = curl_requests.get(
                requote_uri(url),
                impersonate="chrome",
                verify=True,
                timeout=cls._TIMEOUT,
                allow_redirects=False,
                stream=True,
            )
            try:
                if 300 <= response.status_code < 400:  # noqa: PLR2004
                    location = response.headers.get("location")
                    if response.status_code not in cls._REDIRECT_CODES or not location:
                        msg = "Pocket Casts transcript redirects nowhere"
                        raise FetchTranscriptError(msg)
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    body += chunk
                    if len(body) > cls._MAX_BYTES:
                        msg = "Pocket Casts transcript is too large"
                        raise FetchTranscriptError(msg)
                charset = cls._CHARSET_RE.search(
                    response.headers.get("content-type") or "",
                )
                return cls._decode(bytes(body), charset[1] if charset else None)
            finally:
                response.close()
        msg = "Too many redirects for the Pocket Casts transcript"
        raise FetchTranscriptError(msg)

    @staticmethod
    def _decode(body: bytes, charset: str | None) -> str:
        """Decode by BOM, then the declared charset, then UTF-8; never lossily."""
        if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return body.decode("utf-16")
        return body.decode(charset or "utf-8-sig")

    @classmethod
    def _fetch(cls, url: str) -> bytes:
        response = curl_requests.get(
            requote_uri(url),
            impersonate="chrome",
            verify=True,
            timeout=cls._TIMEOUT,
        )
        try:
            response.raise_for_status()
            return response.content
        finally:
            response.close()
