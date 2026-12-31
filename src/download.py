from __future__ import annotations

import contextlib
import json
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
from curl_cffi import requests
from curl_cffi.requests.exceptions import ConnectionError as RequestsConnectionError
from curl_cffi.requests.exceptions import HTTPError, SSLError, Timeout
from curl_cffi.requests.utils import requote_uri
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_fixed,
)
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

from exceptions import (
    DownloadTooSlowError,
    LiveStreamNotSupportedError,
    PlaylistNotSupportedError,
    PodcastAudioNotFoundError,
    PodcastAudioTooLargeError,
)
from utils import (
    generate_temporary_name,
    pin_public_url,
    pocketcasts_episode,
    pocketcasts_uuids,
    with_total_timeout,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Mapping
    from typing import Any

    from telebot.types import File
    from tenacity import _utils as tenacity_utils
    from yt_dlp import _YoutubeDLOptions

logger = logging.getLogger(__name__)
tenacity_logger = cast("tenacity_utils.LoggerProtocol", logger)


class Downloader:
    """Downloads media from YouTube, podcast services, and Telegram."""

    _MAX_REQUESTS: ClassVar[int] = 10
    _MAX_BYTES: ClassVar[int] = 500 * 1024 * 1024
    _MAX_SECONDS: ClassVar[int] = 45 * 60
    _PAGE_SECONDS: ClassVar[int] = 30
    _RETRY_WAIT: ClassVar[int] = 10
    _REDIRECT_CODES: ClassVar[frozenset[int]] = frozenset({301, 302, 303, 307, 308})

    def __init__(self, tg_api_token: str) -> None:
        """Store the injected Telegram bot API token."""
        self._tg_api_token = tg_api_token

    @staticmethod
    def _choose_yt_audio_format(info: dict[str, Any]) -> str:
        """Return the most suitable audio format id for a YouTube video.

        Prefer audio-only formats when yt-dlp exposes them. Fall back to the
        combined format selector when the extractor does not provide a concrete
        audio-only id.

        """
        formats = info.get("formats") or []
        audio_only_formats = [
            fmt
            for fmt in formats
            if fmt.get("acodec") not in (None, "none") and fmt.get("vcodec") == "none"
        ]
        if not audio_only_formats:
            return "bestaudio/worst[acodec!=none]"

        def sort_key(fmt: dict[str, Any]) -> tuple[float, float]:
            abr = fmt.get("abr")
            tbr = fmt.get("tbr")
            return (
                float(abr) if abr is not None else math.inf,
                float(tbr) if tbr is not None else math.inf,
            )

        return str(min(audio_only_formats, key=sort_key)["format_id"])

    @staticmethod
    def _refuse_live_stream(info: Mapping[str, Any], incomplete: bool) -> None:  # noqa: ARG004
        """Raise on a running live stream; yt-dlp's `match_filter` for every request."""
        # A playlist's flat entries (`_type` "url") come here too; see architecture.md →
        # *Running live streams are refused*.
        if (
            info.get("_type", "video") == "video"
            and info.get("live_status") == "is_live"
        ):
            msg = "YouTube video is a running live stream."
            raise LiveStreamNotSupportedError(msg)

    @classmethod
    @contextlib.contextmanager
    def _too_slow_after(cls, deadline: float) -> Generator[None]:
        """Refuse a retry that would start past `deadline`."""
        try:
            yield
        except (SSLError, RequestsConnectionError, Timeout) as e:
            if time.monotonic() + cls._RETRY_WAIT < deadline:
                raise
            msg = f"The download took over {cls._MAX_SECONDS // 60} minutes."
            raise DownloadTooSlowError(msg) from e

    @classmethod
    def _stream_to_file(  # noqa: C901
        cls,
        url: str,
        dest: str,
        timeout: tuple[float, float] = (30, 120),
        *,
        deadline: float,
        public_only: bool = False,
    ) -> None:
        """GET `url` and stream the body to `dest`, raising `Timeout` at `deadline`.

        With `public_only`, redirects are followed one hop at a time and every hop
        must pass `pin_public_url` before it is requested.
        """
        # See architecture.md → *Podcast pages give the audio URL*.
        for _ in range(cls._MAX_REQUESTS):
            pins = pin_public_url(url, deadline) if public_only else None
            if public_only and pins is None:
                msg = "Audio URL is not a public address."
                raise PodcastAudioNotFoundError(msg)
            r = requests.get(
                url,
                stream=True,
                impersonate="chrome",
                verify=True,
                timeout=timeout,
                allow_redirects=not public_only,
                curl_options=with_total_timeout(pins, deadline),
            )
            try:
                if public_only and 300 <= r.status_code < 400:  # noqa: PLR2004
                    location = r.headers.get("location")
                    if r.status_code not in cls._REDIRECT_CODES or not location:
                        msg = "Audio URL redirects nowhere."
                        raise PodcastAudioNotFoundError(msg)
                    try:
                        url = requote_uri(urljoin(url, location))
                    except ValueError as e:
                        msg = "Audio URL redirects to an invalid address."
                        raise PodcastAudioNotFoundError(msg) from e
                    continue
                try:
                    r.raise_for_status()
                except HTTPError:
                    logger.exception("%s: status code", r.status_code)
                    raise
                try:
                    size = 0
                    with Path(dest).open("wb") as f:
                        for chunk in r.iter_content(chunk_size=8192):
                            size += len(chunk)
                            if size > cls._MAX_BYTES:
                                limit = cls._MAX_BYTES // 1024**2
                                msg = f"The episode's audio is over {limit} MB."
                                raise PodcastAudioTooLargeError(msg)  # noqa: TRY301
                            if chunk:
                                f.write(chunk)
                except Exception:
                    with contextlib.suppress(OSError):
                        Path(dest).unlink(missing_ok=True)
                    raise
                return
            finally:
                r.close()
        msg = "Too many redirects for the audio URL."
        raise PodcastAudioNotFoundError(msg)

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_fixed(10),
        retry=retry_if_exception_type(DownloadError),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=False,
    )
    def download_yt(self, url: str, proxies: Iterator[str]) -> str:
        """Download a YouTube video's audio as MP3, returning the temp file path.

        Raises:
            PlaylistNotSupportedError: If the URL is a playlist or a channel.
            LiveStreamNotSupportedError: If the video is a running live stream.
            RetryError: If the download fails after 2 retry attempts.

        """
        output_stem = generate_temporary_name()
        temporary_file_name = f"{output_stem}.mp3"
        proxy = next(proxies)
        # See architecture.md → *YouTube playlists are refused*.
        probe_opts: _YoutubeDLOptions = {
            "proxy": proxy,
            "nocheckcertificate": False,
            "noplaylist": True,
            "extract_flat": "in_playlist",
            "playlist_items": "1",
            "match_filter": self._refuse_live_stream,
        }
        with YoutubeDL(probe_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if info is None:
            msg = "Failed to extract info from YouTube URL."
            raise DownloadError(msg)
        if "entries" in info:
            msg = "YouTube URL is a playlist or a channel."
            raise PlaylistNotSupportedError(msg)
        audio_format = self._choose_yt_audio_format(cast("dict[str, Any]", info))
        ydl_opts: _YoutubeDLOptions = {
            "format": audio_format,
            "outtmpl": output_stem,
            "noplaylist": True,
            "match_filter": self._refuse_live_stream,
            "nocheckcertificate": False,
            "proxy": proxy,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                },
            ],
        }
        with YoutubeDL(ydl_opts) as ydl:
            try:
                ydl.download(url)
            except DownloadError:
                # yt-dlp leaves partial fragment files (named after output_stem,
                # with no extension) on disk when a download or post-processing
                # step fails. Remove them so failed attempts don't accumulate.
                stem = Path(output_stem)
                for leftover in stem.parent.glob(f"{stem.name}*"):
                    with contextlib.suppress(OSError):
                        leftover.unlink(missing_ok=True)
                raise
        return temporary_file_name

    def download_podcast(self, url: str, kind: str) -> str:
        """Find a podcast episode's audio URL and stream the audio to a file.

        `kind` is the `classify_url` kind of `url`. The bytes are stored as
        fetched, with no transcoding; the `.mp3` temp name reflects the common
        case, not a verified container.

        Raises:
            PodcastAudioNotFoundError: If the page or feed gives no audio URL, or
                the audio URL or one of its redirects is not a public address.
            PodcastAudioTooLargeError: If the audio is over `_MAX_BYTES`.
            DownloadTooSlowError: If all attempts together take over `_MAX_SECONDS`.
            TypeError: If the audio URL found is not a string.
            HTTPError: If the HTTP request fails.
            RetryError: If SSL/connection/timeout failures persist after retries.

        """
        # Set outside the retried method, so all attempts share it.
        deadline = time.monotonic() + self._MAX_SECONDS
        return self._download_podcast(url, kind, deadline)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_fixed(_RETRY_WAIT),
        retry=retry_if_exception_type((SSLError, RequestsConnectionError, Timeout)),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=False,
    )
    def _download_podcast(self, url: str, kind: str, deadline: float) -> str:
        temporary_file_name = generate_temporary_name(ext=".mp3")
        with self._too_slow_after(deadline):
            logger.debug("Parsing URL...")
            if kind == "pocketcasts":
                audio_url = self._pocketcasts_audio_url(url, deadline)
            elif kind == "apple_podcasts":
                audio_url = self._apple_podcasts_audio_url(url, deadline)
            else:
                audio_url = self._source_tag_audio_url(url, kind.capitalize(), deadline)
            logger.debug("URL parsed! Starting download...")
            self._stream_to_file(
                requote_uri(audio_url),
                temporary_file_name,
                deadline=deadline,
                public_only=True,
            )
        logger.debug("File downloaded...")
        return temporary_file_name

    @classmethod
    def _fetch(cls, url: str, deadline: float) -> bytes:
        """GET `url` and return the response body."""
        page_deadline = min(deadline, time.monotonic() + cls._PAGE_SECONDS)
        response = requests.get(
            requote_uri(url),
            impersonate="chrome",
            verify=True,
            timeout=cls._PAGE_SECONDS,
            curl_options=with_total_timeout(None, page_deadline),
        )
        try:
            response.raise_for_status()
            return response.content
        finally:
            response.close()

    @classmethod
    def _source_tag_audio_url(cls, url: str, service: str, deadline: float) -> str:
        """Return the `src` of the first `<audio>`'s `<source>` on an episode page."""
        soup = BeautifulSoup(cls._fetch(url, deadline), "html.parser")
        source_tag = soup.select_one("audio source")
        if source_tag is None:
            msg = f"Audio source tag not found in {service} page."
            raise PodcastAudioNotFoundError(msg)
        audio_url = source_tag.get("src")
        if not audio_url:
            msg = f"Audio URL not found in {service} page."
            raise PodcastAudioNotFoundError(msg)
        if not isinstance(audio_url, str):
            msg = "Audio URL is not a string."
            raise TypeError(msg)
        return audio_url

    @classmethod
    def _pocketcasts_audio_url(cls, url: str, deadline: float) -> str:
        """Look up a Pocket Casts episode's audio URL in its podcast's episode list."""
        # See architecture.md → *Podcast pages give the audio URL*.
        podcast_uuid, episode_uuid = pocketcasts_uuids(url)
        feed = json.loads(
            cls._fetch(
                f"https://podcast-api.pocketcasts.com/podcast/full/{podcast_uuid}",
                deadline,
            ),
        )
        audio_url = pocketcasts_episode(feed, episode_uuid).get("url")
        if not isinstance(audio_url, str) or not audio_url:
            msg = "Episode not found in Pocket Casts podcast."
            raise PodcastAudioNotFoundError(msg)
        return audio_url

    @classmethod
    def _apple_podcasts_audio_url(cls, url: str, deadline: float) -> str:
        """Read an Apple Podcasts episode's audio URL from the page's embedded JSON."""
        # See architecture.md → *Podcast pages give the audio URL*.
        episode_id = parse_qs(urlsplit(url).query)["i"][0]
        soup = BeautifulSoup(cls._fetch(url, deadline), "html.parser")
        script = soup.find("script", id="serialized-server-data")
        if script is None or not script.string:
            msg = "Episode data not found in Apple Podcasts page."
            raise PodcastAudioNotFoundError(msg)
        nodes: list[Any] = [json.loads(script.string)]
        while nodes:
            node = nodes.pop()
            if isinstance(node, dict):
                if str(node.get("adamId")) == episode_id:
                    enclosures = node.get("mediaEnclosures")
                    for enclosure in enclosures if isinstance(enclosures, list) else []:
                        stream_url = (
                            enclosure.get("streamUrl")
                            if isinstance(enclosure, dict)
                            else None
                        )
                        if isinstance(stream_url, str) and stream_url:
                            return stream_url
                nodes.extend(node.values())
            elif isinstance(node, list):
                nodes.extend(node)
        msg = "Audio URL not found in Apple Podcasts page."
        raise PodcastAudioNotFoundError(msg)

    def download_tg(self, file_id: File, ext: str = "") -> str:
        """Fetch a Telegram file, returning the local temp path.

        Raises:
            ValueError: If the Telegram file path is missing.
            DownloadTooSlowError: If all attempts together take over `_MAX_SECONDS`.
            RetryError: If SSL/connection/timeout failures persist after retries.

        """
        temporary_file_name = generate_temporary_name(ext=ext)
        if file_id.file_path is None:
            msg = "Telegram file path is missing."
            raise ValueError(msg)
        file_url = (
            f"https://api.telegram.org/file/bot{self._tg_api_token}/{file_id.file_path}"
        )
        deadline = time.monotonic() + self._MAX_SECONDS
        self._download_tg(file_url, temporary_file_name, deadline)
        return temporary_file_name

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_fixed(_RETRY_WAIT),
        retry=retry_if_exception_type((SSLError, RequestsConnectionError, Timeout)),
        before_sleep=before_sleep_log(tenacity_logger, log_level=logging.WARNING),
        reraise=False,
    )
    def _download_tg(self, url: str, dest: str, deadline: float) -> None:
        with self._too_slow_after(deadline):
            self._stream_to_file(url, dest, deadline=deadline)
