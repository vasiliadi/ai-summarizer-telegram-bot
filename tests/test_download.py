import itertools
import json

import pytest
from curl_cffi import CurlOpt
from curl_cffi.requests.exceptions import ConnectionError as RequestsConnectionError
from curl_cffi.requests.exceptions import HTTPError, Timeout
from tenacity import RetryError
from yt_dlp.utils import DownloadError

from download import Downloader
from exceptions import (
    DownloadTooSlowError,
    LiveStreamNotSupportedError,
    PlaylistNotSupportedError,
    PodcastAudioNotFoundError,
    PodcastAudioTooLargeError,
)
from utils import proxy_rotation

PINS = {CurlOpt.RESOLVE: ["*:443:93.184.216.34"], CurlOpt.PROXY: ""}
OTHER_PINS = {CurlOpt.RESOLVE: ["*:443:93.184.216.35"], CurlOpt.PROXY: ""}
NO_DEADLINE = 1e9


@pytest.fixture(autouse=True)
def public_urls(mocker):
    """Treat every audio URL as public, so no test resolves DNS."""
    return mocker.patch("download.pin_public_url", return_value=PINS)


def _audio_only_info():
    """Return a fresh single-audio-format extract_info payload.

    A function, not a module constant: yt-dlp callers commonly annotate the info
    dict in place, so a shared object would leak state between tests.
    """
    return {
        "formats": [
            {
                "format_id": "139",
                "acodec": "mp4a.40.5",
                "vcodec": "none",
                "abr": 49,
                "tbr": 49,
            },
        ],
    }


@pytest.fixture
def downloader():
    """Downloader instance wired to a fixed test token."""
    return Downloader("TEST_TOKEN")


def _arrange_failing_yt_download(mocker, temp_dir):
    """Drive download_yt to a DownloadError on both attempts, leaving one partial.

    The temp name is pinned so the partial can be named ahead of the call, and
    the YoutubeDL contexts alternate extract_info/download across both attempts.

    Returns:
        (partial, other) — the leftover file and one from another download.

    """
    mock_ydl = mocker.patch("download.YoutubeDL")
    temp_dir.mkdir()
    partial, other = temp_dir / "temp_yt.part", temp_dir / "other.mp3"
    partial.touch()
    other.touch()
    mocker.patch(
        "download.generate_temporary_name",
        return_value=str(temp_dir / "temp_yt"),
    )
    mocker.patch("time.sleep")  # suppress tenacity wait between retries

    info_ydl = mocker.MagicMock()
    info_ydl.extract_info.return_value = _audio_only_info()
    download_ydl = mocker.MagicMock()
    download_ydl.download.side_effect = DownloadError("boom")
    mock_ydl.side_effect = [
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=info_ydl)),
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=download_ydl)),
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=info_ydl)),
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=download_ydl)),
    ]

    return partial, other


def test_download_tg_happy_path(mocker, downloader):
    """Test downloading a file from Telegram successfully."""
    mock_resp = mocker.MagicMock()
    mock_resp.iter_content.return_value = [b"test ", b"content"]
    mock_resp.status_code = 200
    mock_get = mocker.patch("download.requests.get", return_value=mock_resp)

    mock_file = mocker.MagicMock()
    mock_file.file_path = "path/to/file"

    # We need to mock Path.open to avoid actual file system writes
    mock_path_open = mocker.patch("pathlib.Path.open", mocker.mock_open())

    result = downloader.download_tg(mock_file, ext=".ext")

    assert result.endswith(".ext")
    mock_get.assert_called_once_with(
        "https://api.telegram.org/file/botTEST_TOKEN/path/to/file",
        stream=True,
        impersonate="chrome",
        verify=True,
        timeout=(30, 120),
        allow_redirects=True,
        curl_options={CurlOpt.TIMEOUT_MS: mocker.ANY},
    )
    mock_resp.iter_content.assert_called_once_with(chunk_size=8192)
    mock_resp.raise_for_status.assert_called_once()
    mock_resp.close.assert_called_once()
    mock_path_open.assert_called_once_with("wb")
    mock_path_open().write.assert_has_calls(
        [
            mocker.call(b"test "),
            mocker.call(b"content"),
        ],
    )
    assert mock_path_open().write.call_count == 2


def test_download_tg_skips_empty_chunks(mocker, downloader):
    """Test download_tg skips empty chunks from iter_content."""
    mock_resp = mocker.MagicMock()
    mock_resp.iter_content.return_value = [b"", b"data", b""]
    mock_resp.status_code = 200
    mocker.patch("download.requests.get", return_value=mock_resp)

    mock_file = mocker.MagicMock()
    mock_file.file_path = "path/to/file"

    mock_path_open = mocker.patch("pathlib.Path.open", mocker.mock_open())

    result = downloader.download_tg(mock_file, ext=".ext")

    assert result.endswith(".ext")
    mock_resp.iter_content.assert_called_once_with(chunk_size=8192)
    mock_path_open().write.assert_has_calls([mocker.call(b"data")])
    assert mock_path_open().write.call_count == 1


def test_download_tg_missing_file_path(mocker, downloader):
    """Test download_tg raises ValueError when file_path is missing."""
    mock_file = mocker.MagicMock()
    mock_file.file_path = None

    with pytest.raises(ValueError, match=r"Telegram file path is missing\."):
        downloader.download_tg(mock_file)


def test_download_yt_happy_path(mocker, downloader):
    """Test downloading a YouTube audio successfully."""
    mock_ydl = mocker.patch("download.YoutubeDL")

    info_ydl = mocker.MagicMock()
    info_ydl.extract_info.return_value = {
        "formats": [
            {
                "format_id": "251",
                "acodec": "opus",
                "vcodec": "none",
                "abr": 111,
                "tbr": 111,
            },
            {
                "format_id": "139",
                "acodec": "mp4a.40.5",
                "vcodec": "none",
                "abr": 49,
                "tbr": 49,
            },
        ],
    }
    download_ydl = mocker.MagicMock()
    mock_ydl.side_effect = [
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=info_ydl)),
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=download_ydl)),
    ]

    result = downloader.download_yt("https://youtube.com/watch?v=123", proxy_rotation())

    assert result.endswith(".mp3")
    output_stem = result.removesuffix(".mp3")
    info_ydl.extract_info.assert_called_once_with(
        "https://youtube.com/watch?v=123",
        download=False,
    )
    mock_ydl.assert_any_call(
        {
            "proxy": mocker.ANY,
            "nocheckcertificate": False,
            "noplaylist": True,
            "extract_flat": "in_playlist",
            "playlist_items": "1",
            "match_filter": mocker.ANY,
        },
    )
    mock_ydl.assert_any_call(
        {
            "format": "139",
            "outtmpl": output_stem,
            "noplaylist": True,
            "match_filter": mocker.ANY,
            "nocheckcertificate": False,
            "proxy": mocker.ANY,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                },
            ],
        },
    )
    download_ydl.download.assert_called_once_with("https://youtube.com/watch?v=123")


def test_download_yt_extract_info_returns_none(mocker, downloader):
    """Test download_yt raises RetryError when extract_info returns None."""
    mock_ydl = mocker.patch("download.YoutubeDL")
    mocker.patch("time.sleep")  # suppress tenacity wait between retries

    info_ydl = mocker.MagicMock()
    info_ydl.extract_info.return_value = None
    mock_ydl.return_value.__enter__.return_value = info_ydl

    with pytest.raises(RetryError):
        downloader.download_yt("https://youtube.com/watch?v=123", proxy_rotation())


def test_download_yt_refuses_playlist(mocker, downloader):
    """Test a playlist or channel is refused after one probe, with no download."""
    mock_ydl = mocker.patch("download.YoutubeDL")
    ydl = mock_ydl.return_value.__enter__.return_value
    ydl.extract_info.return_value = {"_type": "playlist", "entries": []}

    with pytest.raises(PlaylistNotSupportedError):
        downloader.download_yt(
            "https://youtube.com/playlist?list=PL123",
            proxy_rotation(),
        )

    ydl.extract_info.assert_called_once()
    ydl.download.assert_not_called()


@pytest.mark.parametrize("statuses", [["is_live"], ["was_live", "is_live"]])
def test_download_yt_refuses_running_live_stream(
    mocker,
    downloader,
    temp_dir,
    statuses,
):
    """Test a real YoutubeDL refuses a live stream in the probe and in the download.

    Each request extracts the link again, so it can go live after the probe.
    """
    extract = mocker.patch(
        "yt_dlp.extractor.youtube.YoutubeIE._real_extract",
        side_effect=[
            {
                "id": "jNQXAC9IVRw",
                "title": "stream",
                "live_status": status,
                "formats": [
                    {
                        "format_id": "139",
                        "url": "https://media.invalid/audio",
                        "ext": "m4a",
                        "acodec": "mp4a.40.5",
                        "vcodec": "none",
                    },
                ],
            }
            for status in statuses
        ],
    )
    transfer = mocker.patch("download.YoutubeDL.dl")

    with pytest.raises(LiveStreamNotSupportedError):
        downloader.download_yt(
            "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            proxy_rotation(),
        )

    assert extract.call_count == len(statuses)
    transfer.assert_not_called()
    assert list(temp_dir.glob("*")) == []


def test_download_yt_refuses_playlist_that_starts_with_live_stream(mocker, downloader):
    """Test a live first entry does not turn the playlist refusal into a live one."""
    mocker.patch(
        "yt_dlp.extractor.youtube.YoutubeTabIE._real_extract",
        return_value={
            "_type": "playlist",
            "id": "PL123",
            "title": "playlist",
            "entries": [
                {
                    "_type": "url",
                    "ie_key": "Youtube",
                    "id": "jNQXAC9IVRw",
                    "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                    "title": "stream",
                    "live_status": "is_live",
                },
            ],
        },
    )

    with pytest.raises(PlaylistNotSupportedError):
        downloader.download_yt(
            "https://www.youtube.com/playlist?list=PL123",
            proxy_rotation(),
        )


def test_download_yt_removes_partials_on_download_error(mocker, downloader, temp_dir):
    """Test download_yt deletes yt-dlp partial files when the download fails."""
    partial, other = _arrange_failing_yt_download(mocker, temp_dir)

    with pytest.raises(RetryError):
        downloader.download_yt("https://youtube.com/watch?v=123", proxy_rotation())

    assert not partial.exists()
    assert other.exists()


def test_download_yt_unlink_oserror_does_not_hide_download_error(
    mocker,
    downloader,
    temp_dir,
):
    """Test that an OSError from unlink is suppressed and DownloadError still propagates."""
    _arrange_failing_yt_download(mocker, temp_dir)
    mock_unlink = mocker.patch(
        "download.Path.unlink",
        side_effect=PermissionError("locked"),
    )

    # PermissionError from unlink must not surface; RetryError wraps DownloadError.
    with pytest.raises(RetryError):
        downloader.download_yt("https://youtube.com/watch?v=123", proxy_rotation())

    mock_unlink.assert_called_with(missing_ok=True)


def test_download_yt_keeps_file_on_success(mocker, downloader):
    """Test download_yt does not run partial cleanup on the happy path."""
    mock_ydl = mocker.patch("download.YoutubeDL")

    info_ydl = mocker.MagicMock()
    info_ydl.extract_info.return_value = _audio_only_info()
    download_ydl = mocker.MagicMock()
    mock_ydl.side_effect = [
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=info_ydl)),
        mocker.MagicMock(__enter__=mocker.MagicMock(return_value=download_ydl)),
    ]
    mock_unlink = mocker.patch("download.Path.unlink")

    result = downloader.download_yt("https://youtube.com/watch?v=123", proxy_rotation())

    assert result.endswith(".mp3")
    mock_unlink.assert_not_called()


def test_choose_yt_audio_format_falls_back_when_no_audio_only_formats(downloader):
    """Test selector fallback when yt-dlp has no audio-only format ids."""
    info = {
        "formats": [
            {
                "format_id": "18",
                "acodec": "mp4a.40.2",
                "vcodec": "avc1.42001E",
                "abr": 44,
                "tbr": 365,
            },
        ],
    }

    result = downloader._choose_yt_audio_format(info)

    assert result == "bestaudio/worst[acodec!=none]"


def test_choose_yt_audio_format_ranks_missing_bitrates_last(downloader):
    """Test choose_yt_audio_format keeps numeric 0 bitrates ahead of missing values."""
    info = {
        "formats": [
            {"format_id": "unknown", "acodec": "opus", "vcodec": "none"},
            {
                "format_id": "zero",
                "acodec": "mp4a.40.5",
                "vcodec": "none",
                "abr": 0,
                "tbr": 0,
            },
            {
                "format_id": "known",
                "acodec": "mp4a.40.5",
                "vcodec": "none",
                "abr": 49,
                "tbr": 49,
            },
        ],
    }

    result = downloader._choose_yt_audio_format(info)

    assert result == "zero"


def test_download_podcast_happy_path(mocker, downloader):
    """Test downloading an Overcast podcast successfully."""
    # Mock requests.get for the page content
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.content = (
        b'<audio><source src="https://audio.link/file.mp3"></audio>'
    )

    # Mock requests.get for the audio download
    mock_audio_resp = mocker.MagicMock()
    mock_audio_resp.iter_content.return_value = [b"chunk1", b"chunk2"]
    mock_audio_resp.status_code = 200

    # Side effect for the two requests.get calls
    mocker.patch("download.requests.get", side_effect=[mock_page_resp, mock_audio_resp])
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    # Mock Path.open
    mock_path_open = mocker.patch("pathlib.Path.open", mocker.mock_open())

    result = downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    assert result.endswith(".mp3")
    mock_audio_resp.iter_content.assert_called_once_with(chunk_size=8192)
    mock_audio_resp.raise_for_status.assert_called_once()
    mock_path_open.assert_called_once_with("wb")
    mock_path_open().write.assert_has_calls(
        [
            mocker.call(b"chunk1"),
            mocker.call(b"chunk2"),
        ],
    )
    assert mock_path_open().write.call_count == 2


def test_download_podcast_missing_source_tag(mocker, downloader):
    """Test download_podcast raises ValueError when <source> tag is missing."""
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.content = b"<html><body>No source here</body></html>"
    mocker.patch("download.requests.get", return_value=mock_page_resp)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(
        ValueError,
        match=r"Audio source tag not found in Overcast page\.",
    ):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")


def test_download_podcast_missing_audio_url(mocker, downloader):
    """Test download_podcast raises ValueError when source tag has no src."""
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.content = b"<audio><source></audio>"
    mocker.patch("download.requests.get", return_value=mock_page_resp)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(ValueError, match=r"Audio URL not found in Overcast page\."):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")


def test_download_podcast_non_string_audio_url(mocker, downloader):
    """Test download_podcast raises TypeError when src attribute is a list."""
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.content = b'<html><source src="a.mp3 b.mp3"></html>'
    mocker.patch("download.requests.get", return_value=mock_page_resp)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    mock_source = mocker.MagicMock()
    mock_source.get.return_value = ["a.mp3", "b.mp3"]
    mock_soup = mocker.MagicMock()
    mock_soup.select_one.return_value = mock_source
    mocker.patch("download.BeautifulSoup", return_value=mock_soup)

    with pytest.raises(TypeError, match=r"Audio URL is not a string\."):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")


def test_download_podcast_http_error(mocker, downloader):
    """Test download_podcast logs status code and re-raises HTTPError."""
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.content = (
        b'<audio><source src="https://audio.link/file.mp3"></audio>'
    )

    mock_audio_resp = mocker.MagicMock()
    mock_audio_resp.status_code = 500
    mock_audio_resp.raise_for_status.side_effect = HTTPError("500 Server Error")

    mocker.patch("download.requests.get", side_effect=[mock_page_resp, mock_audio_resp])
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_logger = mocker.patch("download.logger")

    with pytest.raises(HTTPError):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    mock_logger.exception.assert_called_once_with("%s: status code", 500)


def test_download_podcast_page_http_error(mocker, downloader):
    """Test download_podcast surfaces an HTTP error from the page fetch."""
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.raise_for_status.side_effect = HTTPError("404 Not Found")

    mock_get = mocker.patch("download.requests.get", return_value=mock_page_resp)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(HTTPError):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    # Only the page fetch happens; the audio download is never reached.
    mock_get.assert_called_once()
    mock_page_resp.close.assert_called_once()


def test_download_podcast_retries_on_timeout(mocker, downloader):
    """Test download_podcast retries an audio-stream timeout, then raises RetryError."""
    mocker.patch("time.sleep")  # suppress tenacity wait between retries
    mock_page_resp = mocker.MagicMock()
    mock_page_resp.content = (
        b'<audio><source src="https://audio.link/file.mp3"></audio>'
    )
    timeout = Timeout("curl: (28) Connection timed out")
    mock_get = mocker.patch(
        "download.requests.get",
        side_effect=[mock_page_resp, timeout] * 3,
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(RetryError):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    assert mock_get.call_count == 6


PODCAST_UUID = "40e2b0c0-3818-0134-eba6-0d50f522381b"
EPISODE_UUID = "fbbc5ded-e5bc-4577-a5da-31d408e2ff66"
POCKETCASTS_URL = (
    f"https://pocketcasts.com/podcast/show/{PODCAST_UUID}/episode/{EPISODE_UUID}"
)
APPLE_URL = "https://podcasts.apple.com/us/podcast/show/id256504435?i=1000805934894"


def _page(mocker, content):
    """Return a mocked page response whose body is `content`."""
    response = mocker.MagicMock()
    response.content = content
    return response


def _apple_page(data):
    """Return an Apple Podcasts page embedding `data` as its server data."""
    return (
        b'<html><script type="application/json" id="serialized-server-data">'
        + json.dumps(data).encode()
        + b"</script></html>"
    )


def test_download_podcast_overcast_reads_source_tag(mocker, downloader):
    """Test download_podcast streams the audio named by an Overcast page's <source>."""
    page = _page(
        mocker,
        b'<audio><source src="https://audio.link/ep.mp3#t=0" type="audio/mpeg"/></audio>',
    )
    mocker.patch("download.requests.get", return_value=page)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_stream = mocker.patch.object(Downloader, "_stream_to_file")

    result = downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    mock_stream.assert_called_once_with(
        "https://audio.link/ep.mp3#t=0",
        result,
        deadline=mocker.ANY,
        public_only=True,
    )


def test_download_podcast_overcast_missing_source_names_overcast(mocker, downloader):
    """Test download_podcast names Overcast when its page has no <source>."""
    mocker.patch("download.requests.get", return_value=_page(mocker, b"<html></html>"))
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(ValueError, match=r"not found in Overcast page\."):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")


def test_download_podcast_pocketcasts_finds_episode_in_feed(mocker, downloader):
    """Test download_podcast looks the episode up in the podcast's episode list."""
    feed = {
        "podcast": {
            "episodes": [
                {"uuid": "other", "url": "https://audio.link/other.mp3"},
                {"uuid": EPISODE_UUID, "url": "https://audio.link/ep.mp3"},
            ],
        },
    }
    mock_get = mocker.patch(
        "download.requests.get",
        return_value=_page(mocker, json.dumps(feed).encode()),
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_stream = mocker.patch.object(Downloader, "_stream_to_file")

    result = downloader.download_podcast(POCKETCASTS_URL, "pocketcasts")

    assert mock_get.call_args.args[0] == (
        f"https://podcast-api.pocketcasts.com/podcast/full/{PODCAST_UUID}"
    )
    mock_stream.assert_called_once_with(
        "https://audio.link/ep.mp3",
        result,
        deadline=mocker.ANY,
        public_only=True,
    )


def test_download_podcast_pocketcasts_missing_episode(mocker, downloader):
    """Test download_podcast raises ValueError when the feed lacks the episode."""
    feed = {"podcast": {"episodes": [{"uuid": "other", "url": "https://a/b.mp3"}]}}
    mocker.patch(
        "download.requests.get",
        return_value=_page(mocker, json.dumps(feed).encode()),
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(ValueError, match=r"Episode not found in Pocket Casts"):
        downloader.download_podcast(POCKETCASTS_URL, "pocketcasts")


def test_download_podcast_apple_matches_episode_id(mocker, downloader):
    """Test download_podcast takes the streamUrl of the episode the URL names."""
    data = {
        "data": [
            {
                "shelves": [
                    {
                        "adamId": 1,
                        "mediaEnclosures": [{"streamUrl": "https://a/x.mp3"}],
                    },
                    {
                        "adamId": "1000805934894",
                        "mediaEnclosures": [
                            {"streamUrl": None},
                            {"streamUrl": "https://audio.link/ep.mp3"},
                        ],
                    },
                ],
            },
        ],
    }
    mocker.patch("download.requests.get", return_value=_page(mocker, _apple_page(data)))
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_stream = mocker.patch.object(Downloader, "_stream_to_file")

    result = downloader.download_podcast(APPLE_URL, "apple_podcasts")

    mock_stream.assert_called_once_with(
        "https://audio.link/ep.mp3",
        result,
        deadline=mocker.ANY,
        public_only=True,
    )


def test_download_podcast_apple_missing_server_data(mocker, downloader):
    """Test download_podcast raises ValueError when the page embeds no episode data."""
    mocker.patch("download.requests.get", return_value=_page(mocker, b"<html></html>"))
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(ValueError, match=r"Episode data not found"):
        downloader.download_podcast(APPLE_URL, "apple_podcasts")


def test_download_podcast_apple_episode_without_stream_url(mocker, downloader):
    """Test download_podcast raises ValueError when no node gives the episode's audio."""
    data = {"data": [{"adamId": "1000805934894", "mediaEnclosures": []}]}
    mocker.patch("download.requests.get", return_value=_page(mocker, _apple_page(data)))
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(ValueError, match=r"Audio URL not found in Apple Podcasts"):
        downloader.download_podcast(APPLE_URL, "apple_podcasts")


def _audio_response(mocker, status=200, location=None):
    """Return a mocked audio response with `status` and an optional Location."""
    response = mocker.MagicMock()
    response.status_code = status
    response.headers = {"location": location} if location else {}
    response.iter_content.return_value = [b"audio"]
    return response


def test_download_podcast_refuses_non_public_audio_url(
    mocker,
    downloader,
    public_urls,
):
    """Test download_podcast never requests an audio URL on a non-public address."""
    public_urls.return_value = None
    page = _page(mocker, b'<audio><source src="http://169.254.169.254/x"></audio>')
    mock_get = mocker.patch("download.requests.get", return_value=page)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(PodcastAudioNotFoundError, match="not a public address"):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    mock_get.assert_called_once()


@pytest.mark.parametrize(
    ("location", "final_url", "final_pins"),
    [
        ("https://b.link/final.mp3", "https://b.link/final.mp3", OTHER_PINS),
        ("/final.mp3", "https://a.link/final.mp3", PINS),
    ],
    ids=["absolute", "relative"],
)
def test_stream_to_file_public_only_follows_public_redirects(
    mocker,
    downloader,
    public_urls,
    location,
    final_url,
    final_pins,
):
    """Test each audio redirect hop is requested with redirects off, then streamed."""
    public_urls.side_effect = lambda u, _deadline: OTHER_PINS if "b.link" in u else PINS
    mock_get = mocker.patch(
        "download.requests.get",
        side_effect=[
            _audio_response(mocker, status=302, location=location),
            _audio_response(mocker),
        ],
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_open = mocker.patch("pathlib.Path.open", mocker.mock_open())

    downloader._stream_to_file(
        "https://a.link/ep.mp3",
        "dest.mp3",
        deadline=NO_DEADLINE,
        public_only=True,
    )

    assert mock_get.call_args_list[1].args[0] == final_url
    assert mock_get.call_args_list[1].kwargs["allow_redirects"] is False
    assert [c.kwargs["curl_options"] for c in mock_get.call_args_list] == [
        {**PINS, CurlOpt.TIMEOUT_MS: mocker.ANY},
        {**final_pins, CurlOpt.TIMEOUT_MS: mocker.ANY},
    ]
    mock_open().write.assert_called_once_with(b"audio")


def _slow_then(clock, elapsed, error):
    """Return a chunk iterator that takes `elapsed` seconds, then raises `error`."""
    yield b"a"
    clock[0] += elapsed
    raise error


def test_download_podcast_too_slow_is_not_retried(mocker, downloader, tmp_path):
    """Test curl's timeout at the deadline ends the download, leaving no file."""
    dest = tmp_path / "ep.mp3"
    mocker.patch("download.generate_temporary_name", return_value=str(dest))
    mocker.patch.object(
        Downloader,
        "_source_tag_audio_url",
        return_value="https://a.link/ep.mp3",
    )
    clock = [1000.0]
    mocker.patch("time.monotonic", side_effect=lambda: clock[0])
    response = _audio_response(mocker)
    response.iter_content.return_value = _slow_then(
        clock,
        Downloader._MAX_SECONDS,
        Timeout("curl: (28) Operation timed out"),
    )
    mock_get = mocker.patch("download.requests.get", return_value=response)

    with pytest.raises(DownloadTooSlowError, match="over 45 minutes"):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    assert not dest.exists()
    mock_get.assert_called_once()
    response.close.assert_called_once_with()


@pytest.mark.parametrize("left", [0, Downloader._RETRY_WAIT])
def test_download_podcast_no_retry_too_close_to_the_deadline(
    mocker,
    downloader,
    tmp_path,
    left,
):
    """Test a late reset ends the download: the retry would start past the deadline."""
    mock_sleep = mocker.patch("time.sleep")
    dest = tmp_path / "ep.mp3"
    mocker.patch("download.generate_temporary_name", return_value=str(dest))
    clock = [1000.0]
    mocker.patch("time.monotonic", side_effect=lambda: clock[0])
    page = _page(mocker, b'<audio><source src="https://a.link/ep.mp3"></audio>')
    audio = _audio_response(mocker)
    audio.iter_content.return_value = _slow_then(
        clock,
        Downloader._MAX_SECONDS - left,
        RequestsConnectionError("curl: (56) Connection reset by peer"),
    )
    mock_get = mocker.patch("download.requests.get", side_effect=[page, audio])

    with pytest.raises(DownloadTooSlowError):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    assert mock_get.call_count == 2
    mock_sleep.assert_not_called()


def test_download_podcast_page_request_gets_the_time_left(mocker, downloader):
    """Test a late retry's page request is cut to the deadline and ends as too slow."""
    mocker.patch("time.sleep")  # suppress tenacity wait between retries
    clock = [1000.0]
    mocker.patch("time.monotonic", side_effect=lambda: clock[0])
    left = 12

    def get(*_args, **_kwargs):
        if mock_get.call_count == 1:
            clock[0] += Downloader._MAX_SECONDS - left
        else:
            clock[0] += left
        raise Timeout("curl: (28) Operation timed out")

    mock_get = mocker.patch("download.requests.get", side_effect=get)

    with pytest.raises(DownloadTooSlowError):
        downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    limits = [
        c.kwargs["curl_options"][CurlOpt.TIMEOUT_MS] for c in mock_get.call_args_list
    ]
    assert limits == [Downloader._PAGE_SECONDS * 1000, left * 1000]


def test_download_tg_retries_share_one_deadline(mocker, downloader, tmp_path):
    """Test a retry after a late reset gets only the time that is left."""
    mocker.patch("time.sleep")  # suppress tenacity wait between retries
    dest = tmp_path / "file"
    mocker.patch("download.generate_temporary_name", return_value=str(dest))
    clock = [1000.0]
    mocker.patch("time.monotonic", side_effect=lambda: clock[0])
    first, second = _audio_response(mocker), _audio_response(mocker)
    first.iter_content.return_value = _slow_then(
        clock,
        Downloader._MAX_SECONDS - 60,
        RequestsConnectionError("curl: (56) Connection reset by peer"),
    )
    second.iter_content.return_value = _slow_then(clock, 60, Timeout("curl: (28)"))
    mock_get = mocker.patch("download.requests.get", side_effect=[first, second])

    with pytest.raises(DownloadTooSlowError):
        downloader.download_tg(mocker.MagicMock(file_path="path/to/file"))

    limits = [
        c.kwargs["curl_options"][CurlOpt.TIMEOUT_MS] for c in mock_get.call_args_list
    ]
    assert limits == [Downloader._MAX_SECONDS * 1000, 60_000]


def test_stream_to_file_deletes_a_file_over_the_size_limit(
    mocker,
    downloader,
    tmp_path,
):
    """Test an endless body is cut off at the limit and leaves no file behind."""
    mocker.patch.object(Downloader, "_MAX_BYTES", 10)
    response = _audio_response(mocker)
    response.iter_content.return_value = itertools.repeat(b"audio")
    mocker.patch("download.requests.get", return_value=response)
    dest = tmp_path / "ep.mp3"

    with pytest.raises(PodcastAudioTooLargeError, match="is over"):
        downloader._stream_to_file(
            "https://a.link/ep.mp3",
            str(dest),
            deadline=NO_DEADLINE,
            public_only=True,
        )

    assert not dest.exists()
    response.close.assert_called_once_with()


def test_stream_to_file_public_only_refuses_private_redirect(
    mocker,
    downloader,
    public_urls,
):
    """Test a redirect to an internal address is refused before it is requested."""
    public_urls.side_effect = lambda u, _deadline: None if "10.0.0.1" in u else PINS
    mock_get = mocker.patch(
        "download.requests.get",
        return_value=_audio_response(mocker, status=302, location="http://10.0.0.1/"),
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(PodcastAudioNotFoundError, match="not a public address"):
        downloader._stream_to_file(
            "https://a.link/ep.mp3",
            "d",
            deadline=NO_DEADLINE,
            public_only=True,
        )

    mock_get.assert_called_once()


def test_stream_to_file_public_only_too_many_redirects(mocker, downloader):
    """Test an endless audio redirect loop gives up with the no-audio error."""
    mocker.patch(
        "download.requests.get",
        side_effect=[_audio_response(mocker, 301, "/again") for _ in range(10)],
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(PodcastAudioNotFoundError, match="Too many redirects"):
        downloader._stream_to_file(
            "https://a.link/ep.mp3",
            "d",
            deadline=NO_DEADLINE,
            public_only=True,
        )


@pytest.mark.parametrize(
    ("status", "location"),
    [(302, None), (300, "/choice")],
    ids=["redirect without location", "non-redirect 3xx"],
)
def test_stream_to_file_public_only_rejects_dead_end_3xx(
    mocker,
    downloader,
    status,
    location,
):
    """Test a 3xx that cannot be followed is an error, not a saved redirect body."""
    response = _audio_response(mocker, status=status, location=location)
    mocker.patch("download.requests.get", return_value=response)
    mock_open = mocker.patch("pathlib.Path.open", mocker.mock_open())

    with pytest.raises(PodcastAudioNotFoundError, match="redirects nowhere"):
        downloader._stream_to_file(
            "https://a.link/ep.mp3",
            "d",
            deadline=NO_DEADLINE,
            public_only=True,
        )

    mock_open.assert_not_called()


def test_stream_to_file_public_only_rejects_malformed_location(mocker, downloader):
    """Test an unparseable redirect target is the no-audio error, not ValueError."""
    mocker.patch(
        "download.requests.get",
        return_value=_audio_response(mocker, status=302, location="https://["),
    )

    with pytest.raises(PodcastAudioNotFoundError, match="invalid address") as exc:
        downloader._stream_to_file(
            "https://a.link/ep.mp3",
            "d",
            deadline=NO_DEADLINE,
            public_only=True,
        )

    assert isinstance(exc.value.__cause__, ValueError)


def test_download_podcast_apple_skips_non_list_enclosures(mocker, downloader):
    """Test a malformed mediaEnclosures value is skipped, not a TypeError."""
    data = {
        "data": [
            {"adamId": "1000805934894", "mediaEnclosures": 5},
            {
                "adamId": "1000805934894",
                "mediaEnclosures": [{"streamUrl": "https://audio.link/ep.mp3"}],
            },
        ],
    }
    mocker.patch("download.requests.get", return_value=_page(mocker, _apple_page(data)))
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_stream = mocker.patch.object(Downloader, "_stream_to_file")

    result = downloader.download_podcast(APPLE_URL, "apple_podcasts")

    mock_stream.assert_called_once_with(
        "https://audio.link/ep.mp3",
        result,
        deadline=mocker.ANY,
        public_only=True,
    )


def test_download_podcast_overcast_skips_non_audio_source(mocker, downloader):
    """Test a <picture> <source> before the player does not hide the audio's."""
    page = _page(
        mocker,
        b'<picture><source srcset="art.webp"></picture>'
        b'<audio><source src="https://audio.link/ep.mp3"></audio>',
    )
    mocker.patch("download.requests.get", return_value=page)
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_stream = mocker.patch.object(Downloader, "_stream_to_file")

    result = downloader.download_podcast("https://overcast.fm/+AA8GVBlKoJo", "overcast")

    mock_stream.assert_called_once_with(
        "https://audio.link/ep.mp3",
        result,
        deadline=mocker.ANY,
        public_only=True,
    )


@pytest.mark.parametrize(
    "feed",
    [{"error": "not found"}, [], {"podcast": {"episodes": "x"}}],
    ids=["error object", "list", "episodes not a list"],
)
def test_download_podcast_pocketcasts_unexpected_json(mocker, downloader, feed):
    """Test an unexpected episode-list shape is the documented error, not KeyError."""
    mocker.patch(
        "download.requests.get",
        return_value=_page(mocker, json.dumps(feed).encode()),
    )
    mocker.patch("download.requote_uri", side_effect=lambda x: x)

    with pytest.raises(PodcastAudioNotFoundError, match="Episode not found"):
        downloader.download_podcast(POCKETCASTS_URL, "pocketcasts")


def test_download_podcast_apple_skips_non_dict_enclosure(mocker, downloader):
    """Test a malformed enclosure is skipped rather than raising AttributeError."""
    data = {
        "adamId": "1000805934894",
        "mediaEnclosures": ["bad", {"streamUrl": "https://audio.link/ep.mp3"}],
    }
    mocker.patch("download.requests.get", return_value=_page(mocker, _apple_page(data)))
    mocker.patch("download.requote_uri", side_effect=lambda x: x)
    mock_stream = mocker.patch.object(Downloader, "_stream_to_file")

    result = downloader.download_podcast(APPLE_URL, "apple_podcasts")

    mock_stream.assert_called_once_with(
        "https://audio.link/ep.mp3",
        result,
        deadline=mocker.ANY,
        public_only=True,
    )


def test_download_tg_retries_on_timeout(mocker, downloader):
    """Test download_tg retries a curl timeout, then raises RetryError."""
    mocker.patch("time.sleep")  # suppress tenacity wait between retries
    mock_file = mocker.MagicMock()
    mock_file.file_path = "path/to/file"
    mock_get = mocker.patch(
        "download.requests.get",
        side_effect=Timeout("curl: (28) Connection timed out"),
    )

    with pytest.raises(RetryError):
        downloader.download_tg(mock_file, ext=".ext")

    assert mock_get.call_count == 3


def test_download_tg_http_error(mocker, downloader):
    """Test download_tg logs status code and re-raises HTTPError."""
    mock_file = mocker.MagicMock()
    mock_file.file_path = "path/to/file"

    mock_resp = mocker.MagicMock()
    mock_resp.status_code = 403
    mock_resp.raise_for_status.side_effect = HTTPError("403 Forbidden")
    mocker.patch("download.requests.get", return_value=mock_resp)
    mock_logger = mocker.patch("download.logger")

    with pytest.raises(HTTPError):
        downloader.download_tg(mock_file, ext=".ext")

    mock_logger.exception.assert_called_once_with("%s: status code", 403)


def test_stream_to_file_removes_partial_on_failure(mocker, downloader):
    """Test _stream_to_file deletes the partial dest file when the write fails."""
    mock_file = mocker.MagicMock()
    mock_file.file_path = "path/to/file"

    mock_resp = mocker.MagicMock()
    mock_resp.status_code = 200
    mock_resp.iter_content.side_effect = OSError("connection reset")
    mocker.patch("download.requests.get", return_value=mock_resp)

    mocker.patch("pathlib.Path.open", mocker.mock_open())
    mock_unlink = mocker.patch("pathlib.Path.unlink")

    with pytest.raises(OSError, match="connection reset"):
        downloader.download_tg(mock_file, ext=".ext")

    mock_unlink.assert_called_once_with(missing_ok=True)
    mock_resp.close.assert_called_once()


def test_stream_to_file_unlink_oserror_does_not_hide_write_error(mocker, downloader):
    """Test that an OSError from unlink is suppressed and the original write error propagates."""
    mock_file = mocker.MagicMock()
    mock_file.file_path = "path/to/file"

    mock_resp = mocker.MagicMock()
    mock_resp.status_code = 200
    mock_resp.iter_content.side_effect = OSError("connection reset")
    mocker.patch("download.requests.get", return_value=mock_resp)

    mocker.patch("pathlib.Path.open", mocker.mock_open())
    mocker.patch("pathlib.Path.unlink", side_effect=PermissionError("locked"))

    # PermissionError from unlink must not surface; original OSError propagates.
    with pytest.raises(OSError, match="connection reset"):
        downloader.download_tg(mock_file, ext=".ext")


def test_download_yt_switches_proxy_on_retry(mocker, downloader):
    """Test download_yt uses a different proxy on the retry attempt."""
    mocker.patch("time.sleep")  # suppress tenacity wait between retries
    mocker.patch("utils.PROXIES", ["http://a:1", "http://b:2"])
    mock_ydl = mocker.patch("download.YoutubeDL")
    mock_ydl.return_value.__enter__.return_value.extract_info.return_value = None

    with pytest.raises(RetryError):
        downloader.download_yt("https://youtube.com/watch?v=123", proxy_rotation())

    used = [call.args[0]["proxy"] for call in mock_ydl.call_args_list]
    assert sorted(used) == ["http://a:1", "http://b:2"]
