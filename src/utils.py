from __future__ import annotations

import codecs
import ipaddress
import itertools
import logging
import math
import os
import random
import re
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from curl_cffi import CurlOpt
from curl_cffi.requests.exceptions import Timeout

from config import (
    APPLE_PODCASTS_HOST,
    OVERCAST_HOST,
    POCKETCASTS_HOST,
    POCKETCASTS_SHARE_HOST,
    PROXIES,
    SRT_MIME_TYPE,
    TEMP_DIR,
    YT_HOSTS,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

# `classify_url` kinds summarized from audio rather than parsed as a webpage.
PODCAST_KINDS = frozenset({"overcast", "pocketcasts", "apple_podcasts"})
MEDIA_KINDS = PODCAST_KINDS | {"youtube"}
_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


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
    if host == OVERCAST_HOST and parts.path.startswith("/+"):
        return "overcast"
    segments = parts.path.strip("/").split("/")
    if host == POCKETCASTS_HOST and _is_pocketcasts_episode_path(segments):
        return "pocketcasts"
    if (
        host == APPLE_PODCASTS_HOST
        and "podcast" in segments
        and parse_qs(parts.query).get("i")
    ):
        return "apple_podcasts"
    return "web"


def _is_pocketcasts_episode_path(segments: list[str]) -> bool:
    # podcast/<slug>/<podcast uuid>/<slug>/<episode uuid>
    return (
        len(segments) == 5  # noqa: PLR2004
        and segments[0] == "podcast"
        and bool(_UUID_RE.fullmatch(segments[2]))
        and bool(_UUID_RE.fullmatch(segments[4]))
    )


def is_pocketcasts_share_link(url: str) -> bool:
    """Return True for a `pca.st/episode/…` Pocket Casts share link."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().removeprefix("www.")
    return (
        parts.scheme in ("http", "https")
        and host == POCKETCASTS_SHARE_HOST
        and parts.path.startswith("/episode/")
    )


def pocketcasts_uuids(url: str) -> tuple[str, str]:
    """Return the (podcast uuid, episode uuid) of a "pocketcasts" `classify_url` URL."""
    segments = urlsplit(url).path.strip("/").split("/")
    return segments[2].lower(), segments[4].lower()


def pocketcasts_episode(data: Any, episode_uuid: str) -> dict[str, Any]:  # noqa: ANN401
    """Return the episode `episode_uuid` from a Pocket Casts episode list, or {}."""
    podcast = data.get("podcast") if isinstance(data, dict) else None
    episodes = podcast.get("episodes") if isinstance(podcast, dict) else None
    for episode in episodes if isinstance(episodes, list) else []:
        if (
            isinstance(episode, dict)
            and str(episode.get("uuid")).lower() == episode_uuid.lower()
        ):
            return episode
    return {}


_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")


def _is_global(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip in _NAT64_NETWORK:
        # A NAT64 gateway connects to the IPv4 address in the low 32 bits.
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global


def _addresses(hostname: str, deadline: float) -> list[str]:
    """Look `hostname` up on a thread, because getaddrinfo takes no timeout."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        lookup = pool.submit(
            socket.getaddrinfo,
            hostname,
            None,
            type=socket.SOCK_STREAM,
        )
        results = lookup.result(timeout=max(0.0, deadline - time.monotonic()))
    except TimeoutError as e:
        msg = "DNS lookup ran past the deadline"
        raise Timeout(msg) from e
    finally:
        pool.shutdown(wait=False)
    return [str(addr[4][0]) for addr in results]


def pin_public_url(
    url: str,
    deadline: float,
) -> dict[CurlOpt, list[str] | str] | None:
    """Return curl options pinning `url` to its checked IPs, or None if not public.

    Public means http(s) with a host that resolves only to global addresses. See
    architecture.md → *Checked addresses are pinned*.

    Raises:
        Timeout: If the DNS lookup runs past `deadline`, a `time.monotonic()` value.

    """
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        # urlsplit rejects bracket-malformed authorities ("https://[") and bad ports.
        return None
    if parts.scheme not in ("http", "https") or not hostname:
        return None
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    try:
        addresses = _addresses(hostname, deadline)
    except Timeout:
        raise  # an OSError too, but it says nothing about the host
    except OSError, UnicodeError:
        # UnicodeError: getaddrinfo rejects invalid/over-long IDNA labels.
        return None
    ips = [ipaddress.ip_address(address) for address in addresses]
    if not ips or not all(_is_global(ip) for ip in ips):
        return None
    pinned = ",".join(f"[{ip}]" if ip.version == 6 else str(ip) for ip in ips)  # noqa: PLR2004
    # "*" pins the connection however curl spells the host (IDNA, trailing dot).
    # The empty PROXY turns off environment proxies, whose host "*" would also match.
    return {CurlOpt.RESOLVE: [f"*:{port}:{pinned}"], CurlOpt.PROXY: ""}


def with_total_timeout(
    options: dict[CurlOpt, list[str] | str] | None,
    deadline: float,
) -> dict[CurlOpt, list[str] | str | int]:
    """Return `options` plus a cap on the whole transfer, ending at `deadline`.

    `deadline` is a `time.monotonic()` value. See architecture.md → *A streamed
    download's timeout is not a total*.
    """
    # At least 1: curl reads 0 as no limit.
    left = max(1, math.ceil((deadline - time.monotonic()) * 1000))
    return {**(options or {}), CurlOpt.TIMEOUT_MS: left}


def is_srt_document(file_name: str | None, mime_type: str | None) -> bool:
    """Tell whether a Telegram document is an SRT subtitle file."""
    return mime_type == SRT_MIME_TYPE or (
        file_name is not None and file_name.lower().endswith(".srt")
    )


# Neither part may span another opener, which keeps unterminated markup linear.
_SRT_MARKUP_RE = re.compile(r"</?[a-zA-Z][^<>]*>|\{\\[^{}]*\}")
_SRT_TIMING_RE = re.compile(
    r"\s*\d+:\d{2}:\d{2}[,.]\d+\s*-->\s*\d+:\d{2}:\d{2}[,.]\d+(?:\s+\w+:\S+)*\s*",
)


def srt_to_text(raw: bytes) -> str:
    """Turn an SRT file into its cue text, one cue per line.

    Decodes by BOM, then UTF-8, never lossily. See architecture.md →
    *Subtitle files are summarized as text*.

    Raises:
        UnicodeDecodeError: If the file is not UTF-8, or holds a NUL (BOM-less UTF-16).

    """
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig")
    if "\x00" in text:
        reason = "NUL in subtitle text"
        raise UnicodeDecodeError("utf-8", raw, 0, len(raw), reason)  # noqa: EM101
    lines = text.splitlines()
    cues: list[str] = []
    cue: list[str] = []
    in_cue = False
    for i, line in enumerate(lines):
        is_timing = _SRT_TIMING_RE.fullmatch(line) is not None
        is_index = (
            line.strip().isdigit()
            and i + 1 < len(lines)
            and _SRT_TIMING_RE.fullmatch(lines[i + 1]) is not None
        )
        if is_timing or is_index or not line.strip():
            if cue:
                cues.append(" ".join(cue))
                cue = []
            in_cue = is_timing
            continue
        if in_cue and (clean := _SRT_MARKUP_RE.sub("", line).strip()):
            cue.append(clean)
    if cue:
        cues.append(" ".join(cue))
    return "\n".join(cues)


def generate_temporary_name(ext: str = "") -> str:
    """Return a new UUID path in `TEMP_DIR`, with `ext` appended when given.

    Raises:
        PermissionError: If `TEMP_DIR` is a symlink, belongs to another user or
            does not take mode 0700.

    """
    # See architecture.md → *Temp-file hygiene*.
    TEMP_DIR.mkdir(mode=0o700, exist_ok=True)
    if TEMP_DIR.is_symlink() or TEMP_DIR.stat().st_uid != os.geteuid():
        msg = f"{TEMP_DIR} must be a directory owned by the bot's user, not a symlink."
        raise PermissionError(msg)
    TEMP_DIR.chmod(0o700)  # mkdir leaves the mode of an existing directory alone
    # Some mounts ignore a chmod without an error.
    if TEMP_DIR.stat().st_mode & 0o777 != 0o700:  # noqa: PLR2004
        msg = f"{TEMP_DIR} must be on a filesystem that accepts mode 0700."
        raise PermissionError(msg)
    if sys.platform == "darwin":
        subprocess.run(["/bin/chmod", "-N", str(TEMP_DIR)], check=True)
    return str(TEMP_DIR / f"{uuid4()!s}{ext}")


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
    """Remove `file`, or every file in `TEMP_DIR` when `all_downloads` is set.

    The sweep skips a symlinked `TEMP_DIR`, and logs a file it cannot remove.
    """
    if all_downloads:
        if TEMP_DIR.is_symlink():
            logger.error("%s is a symlink, not removing the files in it", TEMP_DIR)
            return
        for file_name in TEMP_DIR.glob("*"):
            if file_name.is_file():
                try:
                    Path.unlink(file_name)
                except OSError:
                    logger.exception("Failed to remove temp file %s", file_name.name)
    elif file is not None:
        file_path = Path(file)
        if file_path.is_file():
            Path.unlink(file_path)
