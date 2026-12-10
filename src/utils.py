from __future__ import annotations

import itertools
import logging
import random
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from config import (
    APPLE_PODCASTS_HOST,
    CASTRO_HOST,
    OVERCAST_HOST,
    POCKETCASTS_HOST,
    PROTECTED_FILES,
    PROXIES,
    YT_HOSTS,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

# `classify_url` kinds summarized from audio rather than parsed as a webpage.
PODCAST_KINDS = frozenset({"castro", "overcast", "pocketcasts", "apple_podcasts"})
MEDIA_KINDS = PODCAST_KINDS | {"youtube"}


def proxy_rotation() -> Iterator[str]:
    """Cycle PROXIES in a random order, or yield '' forever if none configured.

    Each retry attempt draws the next value, so it never reuses the previous proxy.
    """
    if not PROXIES:
        return itertools.repeat("")
    return map(_log_proxy, itertools.cycle(random.sample(PROXIES, len(PROXIES))))


def _log_proxy(proxy: str) -> str:
    # host:port only; the URL's userinfo carries the credentials.
    logger.info("Using proxy %s", urlsplit(proxy).netloc.rpartition("@")[2])
    return proxy


def classify_url(url: str) -> str | None:  # noqa: PLR0911
    """Classify a URL by the pipeline that can summarize it.

    Single source of truth for URL routing: `handlers.handle_url` uses it to pick
    the summarize path, and `summary.summarize` uses it to pick the download path.
    Both must agree, so neither may re-derive the kind on its own.

    Returns:
        str | None: a `MEDIA_KINDS` member for an https media URL, "web" for any
            other http(s) URL, None when the URL has no usable scheme or host.

    """
    try:
        parts = urlsplit(url)
    except ValueError:
        # urlsplit rejects bracket-malformed authorities ("https://[") outright,
        # so treat them as unusable rather than letting the error reach the user.
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower().removeprefix("www.")
    if not host:
        return None
    if parts.scheme != "https":
        return "web"
    if host in YT_HOSTS:
        return "youtube"
    if host == CASTRO_HOST and parts.path.startswith("/episode/"):
        return "castro"
    if host == OVERCAST_HOST and parts.path.startswith("/+"):
        return "overcast"
    segments = parts.path.strip("/").split("/")
    if host == POCKETCASTS_HOST and len(segments) == 5 and segments[0] == "podcast":  # noqa: PLR2004
        return "pocketcasts"
    if (
        host == APPLE_PODCASTS_HOST
        and "podcast" in segments
        and parse_qs(parts.query).get("i")
    ):
        return "apple_podcasts"
    return "web"


def generate_temporary_name(ext: str = "") -> str:
    """Generate a UUID filename, with `ext` appended when given."""
    return f"{uuid4()!s}{ext}"


def compress_audio(input_file: str, output_file: str) -> None:
    """Compress an audio file to mono 16 kbps Opus, stripping any video stream.

    Requires ffmpeg on PATH.

    Raises:
        subprocess.CalledProcessError: If the ffmpeg command fails.

    """
    subprocess.run(
        [
            "ffmpeg",  # /usr/bin/ffmpeg
            "-y",
            "-i",
            input_file,
            "-vn",
            "-ac",
            "1",
            "-c:a",
            "libopus",
            "-b:a",
            "16k",
            output_file,
        ],
        check=True,
        capture_output=False,
    )


def clean_up(file: str | None = None, all_downloads: bool = False) -> None:
    """Remove `file`, or sweep the working directory when `all_downloads` is set.

    The sweep unlinks every regular file in the CWD, not only downloads. Both paths
    skip `config.PROTECTED_FILES`, the startup snapshot — in PROD the container's
    CWD is `src/`, so that snapshot covers the source tree.
    """
    if all_downloads:
        for file_name in Path.cwd().iterdir():
            if file_name.is_file() and file_name.name not in PROTECTED_FILES:
                Path.unlink(file_name)
    elif file is not None:
        file_path = Path(file)
        if file_path.is_file() and file_path.name not in PROTECTED_FILES:
            Path.unlink(file_path)
