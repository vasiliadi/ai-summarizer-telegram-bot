import json
import textwrap

import httpx2
import pytest
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
from curl_cffi.requests.exceptions import HTTPError as CurlHTTPError
from defusedxml.ElementTree import ParseError
from openai import APIError, APIStatusError, OpenAI
from requests.exceptions import ChunkedEncodingError, ProxyError, SSLError
from tenacity import RetryError
from youtube_transcript_api._errors import (
    IpBlocked,
    NoTranscriptFound,
    RequestBlocked,
    TranscriptsDisabled,
)
from yt_dlp.utils import DownloadError

from domain import PrefixedText
from exceptions import (
    FetchTranscriptError,
    TranscriptDownloadError,
    TranscriptionError,
)
from transcription import (
    ApiBackend,
    AudioTranscriber,
    CastroTranscriber,
    PocketCastsTranscriber,
    YouTubeTranscriber,
    YtDlpBackend,
)
from utils import proxy_rotation

URL = "https://www.youtube.com/watch?v=test"


def _install_mock_ydl(mocker, tmp_path, info, vtt_name, vtt_text, probe_errors=()):
    """Patch YoutubeDL with a stub that probes `info` and writes one vtt file.

    Each of `probe_errors` is raised by one probe before `info` is returned.

    Pins the temp basename so the fixture file can be named before the call —
    YtDlpBackend.fetch never returns it — and points Path.cwd at tmp_path so the
    production glob and the real clean_up both operate there.

    Returns:
        The list each download() call appends its requested `subtitleslangs` to.

    """
    download_calls: list[list[str]] = []
    pending_errors = list(probe_errors)
    vtt_path = tmp_path / vtt_name

    class MockYDL:
        def __init__(self, opts: dict) -> None:
            self.opts = opts

        def __enter__(self) -> MockYDL:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def extract_info(self, url: str, download: bool = True) -> dict:
            if pending_errors:
                raise pending_errors.pop(0)
            return info

        def download(self, url_list: list[str]) -> int:
            download_calls.append(self.opts.get("subtitleslangs", []))
            vtt_path.write_text(
                f"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n{vtt_text}\n",
                encoding="utf-8",
            )
            return 0

    mocker.patch("transcription.generate_temporary_name", return_value="fake-uuid")
    mocker.patch("transcription.YoutubeDL", MockYDL)
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    return download_calls, vtt_path


def _make_transcriber():
    """Return (transcriber, primary, fallback) wired to freshly constructed backends.

    Callers patch fetch on the returned backends
    so orchestration tests never touch the network or the module singletons.
    """
    primary = ApiBackend()
    fallback = YtDlpBackend()
    return YouTubeTranscriber(primary, fallback), primary, fallback


def test_get_yt_transcript_uses_api_primary(mocker):
    """Test get_yt_transcript uses the API first and does not touch yt-dlp on success."""
    transcriber, primary, fallback = _make_transcriber()
    mock_api = mocker.patch.object(
        primary,
        "fetch",
        return_value="from api",
    )
    mock_ytdlp = mocker.patch.object(fallback, "fetch")

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    result = transcriber.get_transcript(url, proxy_rotation())

    assert result == PrefixedText(text="from api", prefix="📺")
    mock_api.assert_called_once_with(url, "dQw4w9WgXcQ", mocker.ANY)
    mock_ytdlp.assert_not_called()


def test_get_yt_transcript_fallback_starts_on_the_next_proxy(mocker):
    """Test the fallback backend continues the primary's rotation instead of restarting it."""
    mocker.patch("utils.PROXIES", ["http://a:1", "http://b:2"])
    transcriber, primary, fallback = _make_transcriber()
    used = []

    def draw(result):
        def fetch(url, video_id, proxies):  # noqa: ARG001
            used.append(next(proxies))
            if isinstance(result, Exception):
                raise result
            return result

        return fetch

    mocker.patch.object(primary, "fetch", side_effect=draw(ConnectionError("down")))
    mocker.patch.object(fallback, "fetch", side_effect=draw("from fallback"))

    transcriber.get_transcript("https://youtu.be/dQw4w9WgXcQ", proxy_rotation())

    assert sorted(used) == ["http://a:1", "http://b:2"]


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
    ],
)
def test_get_yt_transcript_falls_back_to_ytdlp(mocker, url):
    """Test get_yt_transcript falls back to yt-dlp when the API fails.

    Parametrized across URL formats to confirm each resolves to the same
    video_id that is handed to the yt-dlp backend.
    """
    transcriber, primary, fallback = _make_transcriber()
    mocker.patch.object(
        primary,
        "fetch",
        side_effect=TranscriptsDisabled("dQw4w9WgXcQ"),
    )
    mock_ytdlp = mocker.patch.object(
        fallback,
        "fetch",
        return_value="from fallback",
    )

    result = transcriber.get_transcript(url, proxy_rotation())

    assert result == PrefixedText(text="from fallback", prefix="📹")
    mock_ytdlp.assert_called_once_with(url, "dQw4w9WgXcQ", mocker.ANY)


def test_get_yt_transcript_falls_back_on_unexpected_primary_error(mocker):
    """Test get_yt_transcript falls back when the primary raises an unexpected error.

    A primary failure outside the known transcript-exception types (e.g. a raw
    network error) must still trigger the fallback rather than escaping.
    """
    transcriber, primary, fallback = _make_transcriber()
    mocker.patch.object(
        primary,
        "fetch",
        side_effect=ConnectionError("network down"),
    )
    mock_ytdlp = mocker.patch.object(
        fallback,
        "fetch",
        return_value="from fallback",
    )

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    result = transcriber.get_transcript(url, proxy_rotation())

    assert result == PrefixedText(text="from fallback", prefix="📹")
    mock_ytdlp.assert_called_once_with(url, "dQw4w9WgXcQ", mocker.ANY)


def test_get_yt_transcript_falls_back_on_empty_primary(mocker):
    """Test get_yt_transcript falls back when the primary returns an empty transcript."""
    transcriber, primary, fallback = _make_transcriber()
    mocker.patch.object(
        primary,
        "fetch",
        return_value="   \n  ",
    )
    mock_ytdlp = mocker.patch.object(
        fallback,
        "fetch",
        return_value="from fallback",
    )

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    result = transcriber.get_transcript(url, proxy_rotation())

    assert result == PrefixedText(text="from fallback", prefix="📹")
    mock_ytdlp.assert_called_once_with(url, "dQw4w9WgXcQ", mocker.ANY)


def test_get_yt_transcript_both_backends_fail_raises_error(mocker):
    """Test get_yt_transcript raises FetchTranscriptError chained from the fallback failure."""
    transcriber, primary, fallback = _make_transcriber()
    api_error = TranscriptsDisabled("dQw4w9WgXcQ")
    ytdlp_error = DownloadError("no subs")
    mocker.patch.object(
        primary,
        "fetch",
        side_effect=api_error,
    )
    mocker.patch.object(
        fallback,
        "fetch",
        side_effect=ytdlp_error,
    )

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    with pytest.raises(FetchTranscriptError) as exc_info:
        transcriber.get_transcript(url, proxy_rotation())

    assert exc_info.value.__cause__ is ytdlp_error


def test_get_yt_transcript_both_empty_raises_error(mocker):
    """Test get_yt_transcript raises FetchTranscriptError when both backends return empty."""
    transcriber, primary, fallback = _make_transcriber()
    mocker.patch.object(primary, "fetch", return_value="")
    mocker.patch.object(
        fallback,
        "fetch",
        return_value="  ",
    )

    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    with pytest.raises(FetchTranscriptError, match="Both transcript backends failed"):
        transcriber.get_transcript(url, proxy_rotation())


def test_get_yt_transcript_unknown_url(mocker):
    """Test get_yt_transcript raises ValueError for unknown URL formats."""
    transcriber, primary, fallback = _make_transcriber()
    mock_api = mocker.patch.object(primary, "fetch")
    mock_ytdlp = mocker.patch.object(fallback, "fetch")

    with pytest.raises(ValueError, match="Unknown URL"):
        transcriber.get_transcript("https://example.com/not-youtube", proxy_rotation())

    mock_api.assert_not_called()
    mock_ytdlp.assert_not_called()


def test_api_fetch_falls_back_to_other_languages(mocker):
    """Test ApiBackend.fetch retries other languages on NoTranscriptFound."""
    mocker.patch("transcription.time.sleep")  # don't actually wait 60s
    mock_ytt = mocker.patch("transcription.YouTubeTranscriptApi")
    mock_formatter = mocker.patch("transcription.TextFormatter")

    # First call to fetch raises NoTranscriptFound
    mock_ytt.return_value.fetch.side_effect = [
        NoTranscriptFound("vid", "en", []),
        [{"text": "Hola"}],
    ]
    # Mock list to return language codes
    mock_transcript = mocker.MagicMock()
    mock_transcript.language_code = "es"
    mock_ytt.return_value.list.return_value = [mock_transcript]

    mock_formatter.return_value.format_transcript.return_value = "Hola"

    result = ApiBackend().fetch(URL, "dQw4w9WgXcQ", proxy_rotation())

    assert result == "Hola"
    # Verify it was called twice, once without languages, once with languages
    calls = mock_ytt.return_value.fetch.call_args_list
    assert calls[0].args == ("dQw4w9WgXcQ",)
    assert calls[1].args == ("dQw4w9WgXcQ",)
    assert calls[1].kwargs == {"languages": ["es"]}


def test_vtt_to_text_dedupes_and_strips_tags(tmp_path):
    """Test vtt_to_text removes headers, timestamps, HTML tags, entities, and duplicates."""
    vtt_content = textwrap.dedent("""\
        WEBVTT
        Kind: captions
        Language: en

        NOTE This is a note

        00:00:01.000 --> 00:00:03.000
        <00:00:01.500><c>Hello</c> &amp; world

        00:00:03.000 --> 00:00:05.000
        Hello &amp; world

        00:00:05.000 --> 00:00:07.000
        Second line
    """)
    vtt_path = tmp_path / "test.vtt"
    vtt_path.write_text(vtt_content, encoding="utf-8")

    result = YtDlpBackend._vtt_to_text(vtt_path)

    assert result == "Hello & world\nSecond line"


def test_vtt_to_text_skips_cue_identifiers(tmp_path):
    """Test vtt_to_text skips cue identifier lines (numeric or text) before timestamps."""
    vtt_content = textwrap.dedent("""\
        WEBVTT

        1
        00:00:01.000 --> 00:00:03.000
        Hello

        intro
        00:00:03.000 --> 00:00:05.000
        World
    """)
    vtt_path = tmp_path / "test.vtt"
    vtt_path.write_text(vtt_content, encoding="utf-8")

    result = YtDlpBackend._vtt_to_text(vtt_path)

    assert result == "Hello\nWorld"


def test_vtt_to_text_skips_multiline_note_block(tmp_path):
    """Test vtt_to_text skips all lines inside a multiline NOTE block."""
    vtt_content = textwrap.dedent("""\
        WEBVTT

        NOTE
        This comment should not appear
        in the transcript output.

        00:00:01.000 --> 00:00:03.000
        Hello

        NOTE This inline note also skipped

        00:00:03.000 --> 00:00:05.000
        World
    """)
    vtt_path = tmp_path / "test.vtt"
    vtt_path.write_text(vtt_content, encoding="utf-8")

    result = YtDlpBackend._vtt_to_text(vtt_path)

    assert result == "Hello\nWorld"
    assert "comment" not in result
    assert "inline" not in result


def test_vtt_to_text_keeps_nonconsecutive_duplicates(tmp_path):
    """Test vtt_to_text only skips consecutive duplicate lines, not non-consecutive ones."""
    vtt_content = textwrap.dedent("""\
        WEBVTT

        00:00:01.000 --> 00:00:03.000
        Hello

        00:00:03.000 --> 00:00:05.000
        World

        00:00:05.000 --> 00:00:07.000
        Hello
    """)
    vtt_path = tmp_path / "test.vtt"
    vtt_path.write_text(vtt_content, encoding="utf-8")

    result = YtDlpBackend._vtt_to_text(vtt_path)

    assert result == "Hello\nWorld\nHello"


def test_api_fetch_uses_proxy_when_configured(mocker):
    """Test ApiBackend.fetch passes GenericProxyConfig when PROXY is set."""
    # proxy_rotation() reads config.PROXIES, which python-dotenv backfills from the
    # developer's real .env (conftest.py never sets PROXY) — patch it so the
    # test result does not depend on what happens to be in that file.
    mocker.patch("utils.PROXIES", ["http://proxy:8080"])
    mock_proxy_cfg = mocker.patch("transcription.GenericProxyConfig")
    mock_ytt = mocker.patch("transcription.YouTubeTranscriptApi")
    mocker.patch(
        "transcription.TextFormatter",
    ).return_value.format_transcript.return_value = "Hello"
    mock_ytt.return_value.fetch.return_value = []

    result = ApiBackend().fetch(URL, "vid", proxy_rotation())

    assert result == "Hello"
    mock_proxy_cfg.assert_called_once_with(https_url="http://proxy:8080")
    mock_ytt.assert_called_once_with(proxy_config=mock_proxy_cfg.return_value)


def test_api_fetch_connects_directly_when_no_proxy(mocker):
    """Test ApiBackend.fetch builds YouTubeTranscriptApi without a proxy config."""
    mocker.patch("utils.PROXIES", [])
    mock_proxy_cfg = mocker.patch("transcription.GenericProxyConfig")
    mock_ytt = mocker.patch("transcription.YouTubeTranscriptApi")
    mocker.patch(
        "transcription.TextFormatter",
    ).return_value.format_transcript.return_value = "Hello"
    mock_ytt.return_value.fetch.return_value = []

    result = ApiBackend().fetch(URL, "vid", proxy_rotation())

    assert result == "Hello"
    mock_proxy_cfg.assert_not_called()
    mock_ytt.assert_called_once_with()


def test_ytdlp_fetch_download_error_logged_and_retried(mocker, tmp_path):
    """Test YtDlpBackend.fetch retries DownloadError from yt-dlp twice then raises RetryError."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mocker.patch("time.sleep")
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {
        "subtitles": {"en": [{}]},
        "automatic_captions": {},
    }
    ctx.download.side_effect = DownloadError("Sign in to confirm")
    mock_logger = mocker.patch("transcription.logger")

    with pytest.raises(RetryError):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    assert ctx.download.call_count == 2
    mock_logger.warning.assert_any_call(
        "yt-dlp subtitle fetch failed: %s: %s",
        "DownloadError",
        mocker.ANY,
    )


def test_ytdlp_fetch_unexpected_error_wrapped_and_retried(
    mocker,
    tmp_path,
):
    """Test YtDlpBackend.fetch wraps non-DownloadError exceptions and retries."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mocker.patch("time.sleep")
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {
        "subtitles": {"en": [{}]},
        "automatic_captions": {},
    }
    ctx.download.side_effect = ConnectionError("network failure")
    mock_logger = mocker.patch("transcription.logger")

    with pytest.raises(RetryError):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    assert ctx.download.call_count == 2
    mock_logger.warning.assert_any_call(
        "yt-dlp subtitle fetch failed unexpectedly: %s: %s",
        "ConnectionError",
        mocker.ANY,
    )


def test_ytdlp_fetch_unexpected_error_preserves_cause(mocker, tmp_path):
    """Test YtDlpBackend.fetch preserves original cause through RetryError on exhaustion."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mocker.patch("time.sleep")
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {
        "subtitles": {"en": [{}]},
        "automatic_captions": {},
    }
    original_exc = ConnectionError("network failure")
    ctx.download.side_effect = original_exc

    with pytest.raises(RetryError) as exc_info:
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    last_exc = exc_info.value.last_attempt.exception()
    assert isinstance(last_exc, TranscriptDownloadError)
    assert last_exc.__cause__ is original_exc


def test_ytdlp_fetch_probe_download_error_logged_and_retried(
    mocker,
    tmp_path,
):
    """Test YtDlpBackend.fetch retries probe DownloadError twice then raises RetryError."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mocker.patch("time.sleep")
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.side_effect = DownloadError("Private video")
    mock_logger = mocker.patch("transcription.logger")

    with pytest.raises(RetryError):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    assert ctx.extract_info.call_count == 2
    mock_logger.warning.assert_any_call(
        "yt-dlp probe failed: %s: %s",
        "DownloadError",
        mocker.ANY,
    )
    ctx.download.assert_not_called()


def test_ytdlp_fetch_probe_unexpected_error_wrapped_and_retried(
    mocker,
    tmp_path,
):
    """Test YtDlpBackend.fetch wraps and retries unexpected errors from extract_info."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mocker.patch("time.sleep")
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    original_exc = ValueError("unexpected extractor failure")
    ctx.extract_info.side_effect = original_exc
    mock_logger = mocker.patch("transcription.logger")

    with pytest.raises(RetryError) as exc_info:
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    last_exc = exc_info.value.last_attempt.exception()
    assert isinstance(last_exc, TranscriptDownloadError)
    assert isinstance(last_exc.__cause__, ValueError)
    assert ctx.extract_info.call_count == 2
    mock_logger.warning.assert_any_call(
        "yt-dlp probe failed unexpectedly: %s: %s",
        "ValueError",
        mocker.ANY,
    )
    ctx.download.assert_not_called()


def test_ytdlp_fetch_succeeds_on_second_attempt(mocker, tmp_path):
    """Test YtDlpBackend.fetch returns the transcript when only the first probe fails."""
    mocker.patch("time.sleep")
    download_calls, vtt_path = _install_mock_ydl(
        mocker,
        tmp_path,
        {"subtitles": {"en": [{}]}, "automatic_captions": {}},
        "fake-uuid.en.vtt",
        "Hello",
        probe_errors=[DownloadError("transient network blip")],
    )

    result = YtDlpBackend().fetch(URL, "test", proxy_rotation())

    assert result == "Hello"
    assert download_calls == [["en"]]
    # Real clean_up runs (Path.cwd is patched to tmp_path): the vtt fixture
    # should be gone rather than merely asserting clean_up was called.
    assert not vtt_path.exists()


def test_api_fetch_propagates_non_retryable_error(mocker):
    """Test ApiBackend.fetch propagates CouldNotRetrieveTranscript subclasses."""
    mocker.patch("utils.PROXIES", [])
    mock_ytt = mocker.patch("transcription.YouTubeTranscriptApi")
    mock_ytt.return_value.fetch.side_effect = TranscriptsDisabled("vid")

    with pytest.raises(TranscriptsDisabled):
        ApiBackend().fetch(URL, "vid", proxy_rotation())


@pytest.mark.parametrize(
    "exc",
    [
        IpBlocked("vid"),
        RequestBlocked("vid"),
        ParseError(),
        ProxyError(),
        SSLError(),
        ChunkedEncodingError(),
    ],
)
def test_api_fetch_retries_on_retryable_exception(mocker, exc):
    """Test ApiBackend.fetch retries on each retryable exception then raises RetryError."""
    mocker.patch("time.sleep")
    mock_ytt = mocker.patch("transcription.YouTubeTranscriptApi")
    mock_ytt.return_value.fetch.side_effect = exc

    with pytest.raises(RetryError):
        ApiBackend().fetch(URL, "vid", proxy_rotation())

    assert mock_ytt.return_value.fetch.call_count == 2


def test_api_fetch_switches_proxy_on_retry(mocker):
    """Test ApiBackend.fetch uses a different proxy on the retry attempt."""
    mocker.patch("time.sleep")
    mocker.patch("utils.PROXIES", ["http://a:1", "http://b:2"])
    mock_proxy_cfg = mocker.patch("transcription.GenericProxyConfig")
    mock_ytt = mocker.patch("transcription.YouTubeTranscriptApi")
    mock_ytt.return_value.fetch.side_effect = RequestBlocked("vid")

    with pytest.raises(RetryError):
        ApiBackend().fetch(URL, "vid", proxy_rotation())

    used = [call.kwargs["https_url"] for call in mock_proxy_cfg.call_args_list]
    assert sorted(used) == ["http://a:1", "http://b:2"]


# Track selection, in the order YtDlpBackend.fetch applies it: genuine manual
# subtitles win (English first, else the video's original language, else the
# first key), and only if there are none do automatic captions apply the same
# preference — with a "*-orig" key standing in for a missing info["language"],
# since auto-captions list machine translations for ~every language. yt-dlp
# also lists a "live_chat" pseudo-track that is not convertible to vtt.
@pytest.mark.parametrize(
    ("info", "vtt_name", "expected_langs", "expected_text"),
    [
        pytest.param(
            {"subtitles": {"fr": [{}]}, "automatic_captions": {}},
            "fake-uuid.fr.vtt",
            ["fr"],
            "Bonjour",
            id="manual-sole-language",
        ),
        pytest.param(
            {"subtitles": {"fr": [{}], "en": [{}]}, "automatic_captions": {}},
            "fake-uuid.en.vtt",
            ["en"],
            "Hello",
            id="manual-prefers-english",
        ),
        pytest.param(
            {
                "subtitles": {"fr": [{}], "de": [{}]},
                "automatic_captions": {},
                "language": "de",
            },
            "fake-uuid.de.vtt",
            ["de"],
            "Guten Tag",
            id="manual-prefers-original-over-first-key",
        ),
        pytest.param(
            {
                "subtitles": {},
                "automatic_captions": {"en": [{}], "fr": [{}]},
                "language": "fr",
            },
            "fake-uuid.fr.vtt",
            ["fr"],
            "Bonjour",
            id="auto-prefers-original-over-translated-english",
        ),
        pytest.param(
            {
                "subtitles": {},
                "automatic_captions": {"en": [{}], "de-orig": [{}], "fr": [{}]},
            },
            "fake-uuid.de-orig.vtt",
            ["de-orig"],
            "Hallo",
            id="auto-prefers-orig-key-when-language-missing",
        ),
        pytest.param(
            {"subtitles": {}, "automatic_captions": {"es": [{}], "fr": [{}]}},
            "fake-uuid.es.vtt",
            ["es"],
            "Hola",
            id="auto-falls-back-to-first-key",
        ),
        pytest.param(
            {
                "subtitles": {"live_chat": [{}]},
                "automatic_captions": {"fr": [{}]},
                "language": "fr",
            },
            "fake-uuid.fr.vtt",
            ["fr"],
            "Bonjour",
            id="ignores-live-chat-pseudo-track",
        ),
    ],
)
def test_ytdlp_fetch_selects_subtitle_track(
    mocker,
    tmp_path,
    info,
    vtt_name,
    expected_langs,
    expected_text,
):
    """Test YtDlpBackend.fetch requests the right subtitle track for each track mix."""
    download_calls, vtt_path = _install_mock_ydl(
        mocker,
        tmp_path,
        info,
        vtt_name,
        expected_text,
    )

    result = YtDlpBackend().fetch(URL, "test", proxy_rotation())

    assert result == expected_text
    assert download_calls == [expected_langs]
    # Real clean_up runs (Path.cwd is patched to tmp_path): the vtt fixture
    # should be gone rather than merely asserting clean_up was called.
    assert not vtt_path.exists()


def test_ytdlp_fetch_no_subtitles_skips_download(mocker, tmp_path):
    """Test YtDlpBackend.fetch raises without calling download when no subtitles exist."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {"subtitles": {}, "automatic_captions": {}}

    with pytest.raises(DownloadError, match="No subtitles available via yt-dlp"):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    ctx.download.assert_not_called()


def test_ytdlp_fetch_extract_info_none_raises(mocker, tmp_path):
    """Test YtDlpBackend.fetch raises when extract_info returns None."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = None

    with pytest.raises(DownloadError, match="No subtitles available via yt-dlp"):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    ctx.download.assert_not_called()


def test_ytdlp_fetch_vtt_read_error_raises_download_error(
    mocker,
    tmp_path,
):
    """Test YtDlpBackend.fetch converts vtt_to_text OSError into DownloadError."""
    # Fixed name kept: the vtt fixture below is pre-created on disk before the
    # call, so the name must be known ahead of time (see the comment on
    # test_YtDlpBackend.fetch_succeeds_on_second_attempt for why it can't be
    # obtained after the fact).
    mocker.patch("transcription.generate_temporary_name", return_value="fake-uuid")
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {
        "subtitles": {"en": [{}]},
        "automatic_captions": {},
    }
    # create the vtt file so the glob finds it, but vtt_to_text raises OSError
    vtt_path = tmp_path / "fake-uuid.en.vtt"
    vtt_path.write_text("WEBVTT\n", encoding="utf-8")
    mocker.patch.object(YtDlpBackend, "_vtt_to_text", side_effect=OSError("disk full"))

    with pytest.raises(DownloadError, match="Failed to read downloaded VTT file"):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    # Real clean_up runs (Path.cwd is patched to tmp_path above): the vtt
    # fixture should be gone rather than merely asserting clean_up was called.
    assert not vtt_path.exists()


def test_ytdlp_fetch_no_vtt_after_download_raises(mocker, tmp_path):
    """Test YtDlpBackend.fetch raises when download writes no vtt file."""
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {
        "subtitles": {"en": [{}]},
        "automatic_captions": {},
    }
    # download() succeeds but writes nothing to tmp_path

    with pytest.raises(DownloadError, match="No subtitles available via yt-dlp"):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    ctx.download.assert_called_once()


def test_ytdlp_fetch_pins_proxy_across_probe_and_download(
    mocker,
    tmp_path,
):
    """Test YtDlpBackend.fetch resolves the proxy once and reuses it for both YoutubeDL instances."""
    mocker.patch("transcription.generate_temporary_name", return_value="fake-uuid")
    mocker.patch("transcription.Path.cwd", return_value=tmp_path)
    mocker.patch("utils.PROXIES", ["http://proxy.example:8080"])

    vtt_path = tmp_path / "fake-uuid.en.vtt"
    vtt_path.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nHello\n",
        encoding="utf-8",
    )

    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.return_value = {
        "subtitles": {"en": [{}]},
        "automatic_captions": {},
    }

    YtDlpBackend().fetch(URL, "test", proxy_rotation())

    assert mock_ydl_cls.call_count == 2
    probe_opts, download_opts = (call.args[0] for call in mock_ydl_cls.call_args_list)
    assert probe_opts["proxy"] == "http://proxy.example:8080"
    assert probe_opts["noplaylist"] is True
    assert download_opts["proxy"] == "http://proxy.example:8080"
    assert download_opts["noplaylist"] is True
    assert download_opts["subtitlesformat"] == "vtt/best"
    assert any(
        pp.get("key") == "FFmpegSubtitlesConvertor" and pp.get("format") == "vtt"
        for pp in download_opts.get("postprocessors", [])
    )
    # Real clean_up runs (Path.cwd is patched to tmp_path above): the vtt
    # fixture should be gone rather than merely asserting clean_up was called.
    assert not vtt_path.exists()


def _make_audio_transcriber(handler):
    """Return an AudioTranscriber on a real `openai` client answered by `handler`."""
    client = OpenAI(
        api_key="mock_openrouter_key",
        base_url="https://openrouter.ai/api/v1",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    return AudioTranscriber(client)


def _audio_fixture(tmp_path):
    audio = tmp_path / "test.ogg"
    audio.write_bytes(b"OggS mock")
    return str(audio)


def test_transcribe_happy_path(tmp_path):
    """Test transcribe posts the file to MAI-Transcribe-2.5 and returns its text."""
    requests = []

    def handler(request):
        requests.append((request, request.read()))
        return httpx2.Response(
            200,
            json={"text": "Hello world!", "usage": {"seconds": 2, "cost": 0.0001}},
        )

    result = _make_audio_transcriber(handler).transcribe(_audio_fixture(tmp_path))

    assert result == "Hello world!"
    ((request, body),) = requests
    assert request.method == "POST"
    assert request.url == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert request.headers["Authorization"] == "Bearer mock_openrouter_key"
    assert request.headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="model"\r\n\r\nmicrosoft/mai-transcribe-2.5\r\n' in body
    assert b'name="file"; filename="test.ogg"' in body
    assert b"OggS mock" in body


def test_transcribe_returns_empty_text_as_is(tmp_path):
    """Test audio with no speech yields "" rather than an error."""
    transcriber = _make_audio_transcriber(
        lambda _: httpx2.Response(200, json={"text": ""}),
    )

    assert transcriber.transcribe(_audio_fixture(tmp_path)) == ""


def test_transcribe_200_without_text_raises_transcription_error(tmp_path):
    """Test a 200 whose body is an error, not a transcript, fails loudly.

    OpenRouter sends the 200 before the model finishes, so a late failure
    arrives in the body; the SDK would hand it back as `text=None`.
    """
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(
            200,
            headers={
                "content-type": "application/json",
                "x-generation-id": "gen-stt-mock",
            },
            content=b'   {"error": {"code": 502, "message": "Provider returned error"}}',
        )

    with pytest.raises(TranscriptionError) as exc_info:
        _make_audio_transcriber(handler).transcribe(_audio_fixture(tmp_path))

    assert "gen-stt-mock" in str(exc_info.value)
    assert "Provider returned error" in str(exc_info.value)
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/json", b"      "),
        ("application/json", b'   {"text": "abc'),
        ("application/json", b'{"text": null}'),
        ("text/plain", b"upstream error"),
    ],
    ids=["padding-only", "truncated-json", "null-text", "non-json"],
)
def test_transcribe_malformed_200_raises_transcription_error(
    tmp_path,
    content_type,
    body,
):
    """Test a 200 with no parsable transcript is a TranscriptionError, not a crash."""
    transcriber = _make_audio_transcriber(
        lambda _: httpx2.Response(
            200,
            headers={"content-type": content_type},
            content=body,
        ),
    )

    with pytest.raises(TranscriptionError, match="HTTP 200"):
        transcriber.transcribe(_audio_fixture(tmp_path))


def test_transcribe_wraps_an_api_error_from_parsing(mocker, tmp_path):
    """Test an `APIError` raised while parsing never leaves `transcribe` raw."""
    mocker.patch(
        "openai._legacy_response.LegacyAPIResponse.parse",
        side_effect=APIError("invalid", httpx2.Request("POST", "https://x"), body=None),
    )
    transcriber = _make_audio_transcriber(
        lambda _: httpx2.Response(200, json={"text": "Hello"}),
    )

    with pytest.raises(TranscriptionError):
        transcriber.transcribe(_audio_fixture(tmp_path))


def test_transcribe_refuses_a_file_over_the_upload_cap(mocker, tmp_path):
    """Test a file over OpenRouter's 25 MB cap fails before any request."""
    mocker.patch.object(AudioTranscriber, "_MAX_BYTES", 4)
    handler = mocker.MagicMock()

    with pytest.raises(TranscriptionError, match="upload cap"):
        _make_audio_transcriber(handler).transcribe(_audio_fixture(tmp_path))

    handler.assert_not_called()


def test_transcribe_permanent_error_raises_transcription_error(tmp_path):
    """Test a 4xx is sent once and surfaces as TranscriptionError, not APIError.

    A raw `APIError` would make the summarizer rerun the whole transcription.
    """
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(402, json={"error": {"message": "no credits"}})

    with pytest.raises(TranscriptionError) as exc_info:
        _make_audio_transcriber(handler).transcribe(_audio_fixture(tmp_path))

    assert len(requests) == 1
    assert isinstance(exc_info.value.__cause__, APIStatusError)
    assert exc_info.value.__cause__.status_code == 402


def test_transcribe_survives_transient_errors_on_the_sdks_retries(mocker, tmp_path):
    """Test a 503 and a network error are repeated by the SDK itself."""
    mocker.patch("openai._base_client.time.sleep")
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx2.Response(503, json={"error": {"message": "unavailable"}})
        if len(requests) == 2:
            msg = "connection reset"
            raise httpx2.ConnectError(msg, request=request)
        return httpx2.Response(200, json={"text": "Hello"})

    result = _make_audio_transcriber(handler).transcribe(_audio_fixture(tmp_path))

    assert result == "Hello"
    assert len(requests) == 3


def test_extract_video_id_uppercase_host():
    """_extract_video_id handles uppercase and mixed-case hostnames."""
    assert (
        YouTubeTranscriber._extract_video_id("https://YOUTU.BE/dQw4w9WgXcQ")
        == "dQw4w9WgXcQ"
    )
    assert (
        YouTubeTranscriber._extract_video_id(
            "https://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ",
        )
        == "dQw4w9WgXcQ"
    )


def test_extract_video_id_malformed_url():
    """_extract_video_id returns None for malformed URLs with no hostname."""
    assert YouTubeTranscriber._extract_video_id("not-a-url") is None
    assert YouTubeTranscriber._extract_video_id("https://") is None


def test_extract_video_id_empty_path():
    """_extract_video_id returns None for youtu.be with no video ID and watch with no v param."""
    assert YouTubeTranscriber._extract_video_id("https://youtu.be/") is None
    assert YouTubeTranscriber._extract_video_id("https://www.youtube.com/watch") is None


def test_extract_video_id_unrecognized_path():
    """_extract_video_id returns None for youtube.com URLs with unrecognized paths."""
    assert (
        YouTubeTranscriber._extract_video_id("https://youtube.com/playlist?list=PLxxx")
        is None
    )
    assert YouTubeTranscriber._extract_video_id("https://youtube.com/") is None


CASTRO_URL = "https://castro.fm/episode/oZxdoA"

# Trimmed from a real episode page: the transcript sits in a collapsed <details>,
# and the page also carries the <source> the audio fallback reads.
CASTRO_PAGE_WITH_TRANSCRIPT = b"""
<html><body>
<details class="transcript-details">
  <summary class="transcript-header">
    <span class="episode-title">Transcript</span>
  </summary>
  <div class="transcript transcript-content">
    <p class="transcript-paragraph">
  <span class="transcript-ts">[00:16]</span>
  <span class="transcript-speaker">Matt Heinz:</span><br>
  All right.
</p>
<br>

<p class="transcript-paragraph">
  <span class="transcript-ts">[00:20]</span>
  <span class="transcript-speaker">Speaker:</span><br>
  I&#39;m your host, Matt Heinz.
</p>
<br>
  </div>
</details>
<audio><source src="https://audio.link/file.mp3" type="audio/mp3"></audio>
</body></html>
"""


def _mock_castro_page(mocker, content):
    """Patch the page fetch to answer with `content`, returning the response mock."""
    response = mocker.MagicMock()
    response.content = content
    mocker.patch("transcription.curl_requests.get", return_value=response)
    return response


def test_castro_transcript_keeps_timestamps_and_speakers(mocker):
    """Test the transcript is one line per paragraph, as scraped."""
    response = _mock_castro_page(mocker, CASTRO_PAGE_WITH_TRANSCRIPT)

    result = CastroTranscriber().get_transcript(CASTRO_URL)

    assert result == PrefixedText(
        text=(
            "[00:16] Matt Heinz: All right.\n"
            "[00:20] Speaker: I'm your host, Matt Heinz."
        ),
        prefix="🎙️",
    )
    response.close.assert_called_once()


@pytest.mark.parametrize(
    "content",
    [
        b'<html><audio><source src="https://audio.link/file.mp3"></audio></html>',
        b'<html><div class="transcript transcript-content"> </div></html>',
    ],
    ids=["no transcript block", "empty transcript block"],
)
def test_castro_transcript_missing_raises_fetch_error(mocker, content):
    """Test a page with no transcript text raises, so the caller downloads audio."""
    _mock_castro_page(mocker, content)

    with pytest.raises(FetchTranscriptError, match="has no transcript"):
        CastroTranscriber().get_transcript(CASTRO_URL)


def test_castro_transcript_http_error_raises_fetch_error(mocker):
    """Test an HTTP error on the page is wrapped and the response is still closed."""
    response = _mock_castro_page(mocker, b"")
    response.raise_for_status.side_effect = CurlHTTPError("404")

    with pytest.raises(FetchTranscriptError, match="Failed to fetch"):
        CastroTranscriber().get_transcript(CASTRO_URL)

    response.close.assert_called_once()


def test_castro_transcript_connection_error_raises_fetch_error(mocker):
    """Test a network failure is wrapped rather than leaving as a curl-cffi error."""
    mocker.patch(
        "transcription.curl_requests.get",
        side_effect=CurlConnectionError("connection reset"),
    )

    with pytest.raises(FetchTranscriptError, match="Failed to fetch"):
        CastroTranscriber().get_transcript(CASTRO_URL)


PC_PODCAST = "40e2b0c0-3818-0134-eba6-0d50f522381b"
PC_EPISODE = "fbbc5ded-e5bc-4577-a5da-31d408e2ff66"
PC_URL = f"https://pocketcasts.com/podcast/show/{PC_PODCAST}/episode/{PC_EPISODE}"


def _show_notes(transcripts, uuid=PC_EPISODE):
    """Return a show-notes response body listing one episode with `transcripts`."""
    episodes = [{"uuid": "other", "transcripts": [{"url": "https://t/other.vtt"}]}]
    episodes.append({"uuid": uuid, "transcripts": transcripts})
    return json.dumps({"podcast": {"episodes": episodes}}).encode()


def _pc_response(mocker, body=b"", status=200, location=None, content_type=None):
    """Return a mocked response with `body`, `status` and optional headers."""
    response = mocker.MagicMock()
    response.content = body
    response.iter_content.return_value = [body]
    response.status_code = status
    response.headers = {}
    if location:
        response.headers["location"] = location
    if content_type:
        response.headers["content-type"] = content_type
    return response


def _mock_pocketcasts(mocker, *bodies):
    """Patch the fetches to answer with `bodies` in order, returning the get mock."""
    mocker.patch("transcription.is_public_url", return_value=True)
    responses = [
        b if not isinstance(b, bytes) else _pc_response(mocker, b) for b in bodies
    ]
    return mocker.patch("transcription.curl_requests.get", side_effect=responses)


def test_pocketcasts_transcript_prefers_vtt_and_passes_it_through(mocker):
    """Test the episode's VTT is chosen over other types and returned as is."""
    notes = _show_notes(
        [
            {"url": "https://t/ep.html", "type": "text/html"},
            {"url": "https://t/ep.vtt", "type": "text/vtt"},
            {"url": "https://t/ep.txt", "type": "text/plain"},
        ],
    )
    get = _mock_pocketcasts(mocker, notes, b"WEBVTT\n\n00:01.000 --> 00:02.000\nHi")

    result = PocketCastsTranscriber().get_transcript(PC_URL)

    assert result == PrefixedText(
        text="WEBVTT\n\n00:01.000 --> 00:02.000\nHi",
        prefix="🎙️",
    )
    assert get.call_args_list[0].args[0] == (
        f"https://podcast-api.pocketcasts.com/mobile/show_notes/full/{PC_PODCAST}"
    )
    assert get.call_args_list[1].args[0] == "https://t/ep.vtt"


def test_pocketcasts_transcript_unknown_type_ranks_last(mocker):
    """Test a transcript of an unranked type is still used when it is the only one."""
    get = _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.txt", "type": "text/plain"}]),
        b"plain text",
    )

    assert PocketCastsTranscriber().get_transcript(PC_URL).text == "plain text"
    assert get.call_args_list[1].args[0] == "https://t/ep.txt"


@pytest.mark.parametrize(
    "notes",
    [
        _show_notes([]),
        _show_notes([{"type": "text/vtt"}]),
        _show_notes([{"url": "https://t/ep.vtt"}], uuid="missing"),
    ],
    ids=["no transcripts", "transcript without url", "episode not listed"],
)
def test_pocketcasts_transcript_missing_raises_fetch_error(mocker, notes):
    """Test an episode with no usable transcript raises, so the caller downloads audio."""
    _mock_pocketcasts(mocker, notes)

    with pytest.raises(FetchTranscriptError, match="has no transcript"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_empty_file_raises_fetch_error(mocker):
    """Test a blank transcript file counts as no transcript."""
    _mock_pocketcasts(mocker, _show_notes([{"url": "https://t/ep.vtt"}]), b"  \n")

    with pytest.raises(FetchTranscriptError, match="has no transcript"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_bad_json_raises_fetch_error(mocker):
    """Test an unparseable show-notes body is wrapped as a FetchTranscriptError."""
    _mock_pocketcasts(mocker, b"<html>not json</html>")

    with pytest.raises(FetchTranscriptError, match="Failed to fetch"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_prefers_the_first_listed_language(mocker):
    """Test a translation in a preferred format does not beat the original language."""
    notes = _show_notes(
        [
            {"url": "https://t/en.srt", "type": "application/srt", "language": "en"},
            {"url": "https://t/es.vtt", "type": "text/vtt", "language": "es"},
            {"url": "https://t/en.vtt", "type": "text/vtt", "language": "en"},
        ],
    )
    get = _mock_pocketcasts(mocker, notes, b"WEBVTT")

    PocketCastsTranscriber().get_transcript(PC_URL)

    assert get.call_args_list[1].args[0] == "https://t/en.vtt"


@pytest.mark.parametrize(
    "content_type",
    ["text/plain; charset=windows-1251", 'text/plain; charset="windows-1251"'],
    ids=["unquoted", "quoted"],
)
def test_pocketcasts_transcript_honours_declared_charset(mocker, content_type):
    """Test a transcript in a declared non-UTF-8 charset is decoded, not mangled."""
    _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.srt"}]),
        _pc_response(mocker, "Привет".encode("cp1251"), content_type=content_type),
    )

    assert PocketCastsTranscriber().get_transcript(PC_URL).text == "Привет"


def test_pocketcasts_transcript_utf16_bom_is_decoded(mocker):
    """Test a UTF-16 transcript is recognised by its byte-order mark."""
    _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.vtt"}]),
        "WEBVTT Привет".encode("utf-16"),
    )

    assert PocketCastsTranscriber().get_transcript(PC_URL).text == "WEBVTT Привет"


@pytest.mark.parametrize(
    "content_type",
    [None, "text/vtt; charset=no-such-codec"],
    ids=["undeclared non-UTF-8", "unknown charset"],
)
def test_pocketcasts_transcript_undecodable_falls_back(mocker, content_type):
    """Test a transcript that cannot be decoded raises, so the audio path runs."""
    _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.srt"}]),
        _pc_response(mocker, "Привет".encode("cp1251"), content_type=content_type),
    )

    with pytest.raises(FetchTranscriptError, match="Failed to fetch"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_too_large_falls_back(mocker):
    """Test a body over the cap stops being read and raises for the audio path."""
    response = _pc_response(mocker)
    response.iter_content.return_value = iter([b"x" * (4 * 1024 * 1024)] * 3)
    _mock_pocketcasts(mocker, _show_notes([{"url": "https://t/big.vtt"}]), response)

    with pytest.raises(FetchTranscriptError, match="too large"):
        PocketCastsTranscriber().get_transcript(PC_URL)

    response.close.assert_called_once()


def test_pocketcasts_transcript_non_list_metadata_counts_as_none(mocker):
    """Test a malformed transcripts value is treated as no transcript, not TypeError."""
    _mock_pocketcasts(mocker, _show_notes(5))

    with pytest.raises(FetchTranscriptError, match="has no transcript"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_refuses_non_public_url(mocker):
    """Test a feed pointing at an internal address is never requested."""
    get = _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "http://169.254.169.254/latest/meta-data/"}]),
    )
    mocker.patch(
        "transcription.is_public_url",
        side_effect=lambda u: "169.254" not in u,
    )

    with pytest.raises(FetchTranscriptError, match="not a public address"):
        PocketCastsTranscriber().get_transcript(PC_URL)

    assert get.call_count == 1


def test_pocketcasts_transcript_follows_public_redirects(mocker):
    """Test a redirect to a public host is followed, each hop with redirects off."""
    get = _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.vtt"}]),
        _pc_response(mocker, status=302, location="/final.vtt"),
        _pc_response(mocker, b"WEBVTT"),
    )

    result = PocketCastsTranscriber().get_transcript(PC_URL)

    assert result.text == "WEBVTT"
    assert get.call_args_list[2].args[0] == "https://t/final.vtt"
    assert get.call_args_list[2].kwargs["allow_redirects"] is False


def test_pocketcasts_transcript_refuses_redirect_to_private_host(mocker):
    """Test a redirect hop to an internal address is refused before it is requested."""
    get = _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.vtt"}]),
        _pc_response(mocker, status=302, location="http://10.0.0.1/secret"),
    )
    mocker.patch(
        "transcription.is_public_url",
        side_effect=lambda u: "10.0.0.1" not in u,
    )

    with pytest.raises(FetchTranscriptError, match="not a public address"):
        PocketCastsTranscriber().get_transcript(PC_URL)

    assert get.call_count == 2


@pytest.mark.parametrize(
    ("status", "location"),
    [(302, None), (300, "/choice")],
    ids=["redirect without location", "non-redirect 3xx"],
)
def test_pocketcasts_transcript_dead_end_3xx_falls_back(mocker, status, location):
    """Test a 3xx that cannot be followed is never summarized as the transcript."""
    _mock_pocketcasts(
        mocker,
        _show_notes([{"url": "https://t/ep.vtt"}]),
        _pc_response(mocker, b"Moved", status=status, location=location),
    )

    with pytest.raises(FetchTranscriptError, match="redirects nowhere"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_too_many_redirects(mocker):
    """Test an endless redirect loop gives up with a FetchTranscriptError."""
    loop = [_pc_response(mocker, status=301, location="/again") for _ in range(10)]
    _mock_pocketcasts(mocker, _show_notes([{"url": "https://t/ep.vtt"}]), *loop)

    with pytest.raises(FetchTranscriptError, match="Too many redirects"):
        PocketCastsTranscriber().get_transcript(PC_URL)


def test_pocketcasts_transcript_http_error_raises_fetch_error(mocker):
    """Test an HTTP error is wrapped and the response is still closed."""
    response = mocker.MagicMock()
    response.status_code = 403
    response.raise_for_status.side_effect = CurlHTTPError("403")
    mocker.patch("transcription.curl_requests.get", return_value=response)

    with pytest.raises(FetchTranscriptError, match="Failed to fetch"):
        PocketCastsTranscriber().get_transcript(PC_URL)

    response.close.assert_called_once()


def test_ytdlp_fetch_switches_proxy_on_retry(mocker):
    """Test YtDlpBackend.fetch uses a different proxy on the retry attempt."""
    mocker.patch("time.sleep")
    mocker.patch("utils.PROXIES", ["http://a:1", "http://b:2"])
    mock_ydl_cls = mocker.patch("transcription.YoutubeDL")
    ctx = mock_ydl_cls.return_value.__enter__.return_value
    ctx.extract_info.side_effect = DownloadError("blocked")

    with pytest.raises(RetryError):
        YtDlpBackend().fetch(URL, "test", proxy_rotation())

    used = [call.args[0]["proxy"] for call in mock_ydl_cls.call_args_list]
    assert sorted(used) == ["http://a:1", "http://b:2"]
