import itertools
import logging
import os
import threading
import time
from uuid import UUID

import pytest
from curl_cffi import CurlOpt
from curl_cffi.requests.exceptions import Timeout

import utils
from utils import (
    classify_url,
    clean_up,
    compress_audio,
    generate_temporary_name,
    is_pocketcasts_share_link,
    is_srt_document,
    pocketcasts_episode,
    pocketcasts_uuids,
    srt_to_text,
    with_total_timeout,
)

NO_DEADLINE = 1e9


@pytest.mark.parametrize(
    ("deadline", "limit"),
    [(110.0, 10_000), (100.0, 1), (90.0, 1)],
    ids=["time left", "at the deadline", "past the deadline"],
)
def test_with_total_timeout_never_disables_the_limit(mocker, deadline, limit):
    """Test a spent deadline gives 1 ms, not 0, which curl reads as no limit."""
    mocker.patch("utils.time.monotonic", return_value=100.0)

    options = with_total_timeout({CurlOpt.PROXY: ""}, deadline)

    assert options == {CurlOpt.PROXY: "", CurlOpt.TIMEOUT_MS: limit}


def test_classify_url_uppercase_youtube_host():
    """Test classify_url normalises uppercase YouTube hostnames to 'youtube'."""
    assert classify_url("https://YOUTU.BE/dQw4w9WgXcQ") == "youtube"
    assert classify_url("https://WWW.YOUTUBE.COM/watch?v=dQw4w9WgXcQ") == "youtube"


def test_classify_url_strips_www_prefix():
    """Test classify_url routes www-prefixed media hosts to their media kind.

    Regression: routing used to be duplicated, and the second classifier matched
    three literal lowercase prefixes. A www-prefixed Overcast or youtu.be link was
    classified as media in handlers, then failed the second check and reached the
    file upload with the URL string as its file path.
    """
    assert classify_url("https://www.overcast.fm/+AA8GVBlKoJo") == "overcast"
    assert classify_url("https://www.youtu.be/dQw4w9WgXcQ") == "youtube"


def test_classify_url_castro_episode_is_web():
    """Test a Castro episode link is an ordinary webpage: Castro is not a media kind."""
    assert classify_url("https://castro.fm/episode/123") == "web"


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://overcast.fm/+AA8GVBlKoJo", "overcast"),
        ("https://overcast.fm/itunes256504435", "web"),
        (
            (
                "https://pocketcasts.com/podcast/show/40e2b0c0-3818-0134-eba6-0d50f522381b"
                "/episode/fbbc5ded-e5bc-4577-a5da-31d408e2ff66"
            ),
            "pocketcasts",
        ),
        (
            "https://pocketcasts.com/podcast/show/40e2b0c0-3818-0134-eba6-0d50f522381b",
            "web",
        ),
        (
            "https://podcasts.apple.com/us/podcast/show/id256504435?i=1000805934894",
            "apple_podcasts",
        ),
        ("https://podcasts.apple.com/us/podcast/show/id256504435", "web"),
        ("http://overcast.fm/+AA8GVBlKoJo", "web"),
        ("https://pocketcasts.com/podcast/x/../y/z", "web"),
        (
            (
                "https://pocketcasts.com/podcast/s/40E2B0C0-3818-0134-EBA6-0D50F522381B"
                "/e/FBBC5DED-E5BC-4577-A5DA-31D408E2FF66"
            ),
            "pocketcasts",
        ),
        ("https://pocketcasts.com/podcast/slug/not-a-uuid/slug/also-not", "web"),
    ],
)
def test_classify_url_podcast_services(url, kind):
    """Test classify_url treats only https episode links as podcast media."""
    assert classify_url(url) == kind


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a", True),
        ("https://WWW.PCA.ST/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a", True),
        ("http://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a", True),
        ("https://pca.st/podcast/7c6de350-c538-012f-7d91-723c91aeae46", False),
        ("https://castro.fm/episode/123", False),
        ("https://[", False),
    ],
)
def test_is_pocketcasts_share_link(url, expected):
    """Test only http(s) pca.st episode links count as Pocket Casts share links."""
    assert is_pocketcasts_share_link(url) is expected


def test_classify_url_malformed_no_host():
    """Test classify_url returns None for URLs with no parseable hostname."""
    assert classify_url("https://") is None


def test_classify_url_rejects_non_http_scheme():
    """Test classify_url returns None for non-http(s) schemes."""
    assert classify_url("ftp://example.com/file.txt") is None


def test_classify_url_returns_none_for_unparseable_authority():
    """Test classify_url returns None when urlsplit rejects the authority.

    urlsplit raises ValueError on bracket-malformed hosts. Left uncaught it
    escapes handle_url's kind check and reaches handle_message's catch-all, so
    the user sees "Unexpected: ValueError" instead of "No data to proceed.".
    """
    assert classify_url("https://[") is None
    assert classify_url("http://[::1") is None


def test_classify_url_http_youtube_is_web():
    """Test classify_url only treats https media hosts as media."""
    assert classify_url("http://youtube.com/watch?v=dQw4w9WgXcQ") == "web"


def test_generate_temporary_name_no_ext(temp_dir):
    """Test the name is a UUID in the temp directory, which is created on demand."""
    path = utils.Path(generate_temporary_name())
    assert path.parent == temp_dir
    assert temp_dir.is_dir()
    assert str(UUID(path.name)) == path.name


@pytest.mark.parametrize("exists", [False, True])
def test_generate_temporary_name_keeps_the_temp_dir_private(temp_dir, exists):
    """Test only the bot's user can enter the temp directory, new or left over."""
    if exists:
        temp_dir.mkdir()
        temp_dir.chmod(0o755)

    generate_temporary_name()

    assert temp_dir.stat().st_mode & 0o777 == 0o700


def test_generate_temporary_name_refuses_another_users_temp_dir(temp_dir, monkeypatch):
    """Test a directory whose owner could still enter it is never written to."""
    temp_dir.mkdir()
    other_uid = os.geteuid() + 1
    monkeypatch.setattr("utils.os.geteuid", lambda: other_uid)

    with pytest.raises(PermissionError, match="owned by the bot's user"):
        generate_temporary_name()


def test_generate_temporary_name_refuses_a_symlink(temp_dir, tmp_path):
    """Test a symlinked temp directory is refused and its target's mode is kept."""
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(0o755)
    temp_dir.symlink_to(target)

    with pytest.raises(PermissionError, match="not a symlink"):
        generate_temporary_name()

    assert target.stat().st_mode & 0o777 == 0o755


def test_generate_temporary_name_refuses_an_ignored_chmod(temp_dir, mocker):
    """Test a mount that ignores the chmod without an error is refused."""
    temp_dir.mkdir()
    temp_dir.chmod(0o755)
    mocker.patch("utils.Path.chmod")

    with pytest.raises(PermissionError, match="accepts mode 0700"):
        generate_temporary_name()


@pytest.mark.parametrize(("platform", "calls"), [("darwin", 1), ("linux", 0)])
def test_generate_temporary_name_drops_acls_on_macos(
    temp_dir,
    mocker,
    platform,
    calls,
):
    """Test macOS ACL grants, which outlive a chmod to 0700, are removed."""
    mocker.patch("utils.sys.platform", platform)
    run = mocker.patch("utils.subprocess.run")

    generate_temporary_name()

    assert (
        run.call_args_list
        == [
            mocker.call(["/bin/chmod", "-N", str(temp_dir)], check=True),
        ]
        * calls
    )


def test_generate_temporary_name_with_ext():
    """Test generating a temporary name with an extension."""
    path = utils.Path(generate_temporary_name(".ogg"))
    assert path.suffix == ".ogg"
    assert str(UUID(path.stem)) == path.stem


def test_compress_audio_calls_ffmpeg(mocker):
    """Test that compress_audio calls subprocess.run with correct arguments."""
    mock_run = mocker.patch("subprocess.run")

    input_file = "test_input.mp3"
    output_file = "test_output.ogg"

    compress_audio(input_file, output_file)

    expected_args = [
        "ffmpeg",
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
    ]

    mock_run.assert_called_once_with(
        expected_args,
        check=True,
        capture_output=False,
    )


def test_proxy_rotation_repeats_a_sole_proxy(mocker):
    """Test proxy_rotation keeps yielding the only configured proxy."""
    mocker.patch.object(utils, "PROXIES", ["http://only:1"])
    rotation = utils.proxy_rotation()
    assert [next(rotation) for _ in range(3)] == ["http://only:1"] * 3


def test_proxy_rotation_yields_empty_when_no_proxies(mocker):
    """Test proxy_rotation yields '' indefinitely when no proxies are configured."""
    mocker.patch.object(utils, "PROXIES", [])
    rotation = utils.proxy_rotation()
    assert [next(rotation) for _ in range(3)] == ["", "", ""]


def test_proxy_rotation_never_repeats_consecutively(mocker):
    """Test proxy_rotation visits every proxy before reusing one, never back to back."""
    pool = ["http://a:1", "http://b:2", "http://c:3"]
    mocker.patch.object(utils, "PROXIES", pool)
    rotation = utils.proxy_rotation()
    drawn = [next(rotation) for _ in range(7)]
    assert sorted(drawn[:3]) == sorted(pool)
    assert all(a != b for a, b in itertools.pairwise(drawn))


def test_proxy_rotation_logs_host_without_credentials(mocker, caplog):
    """Test proxy_rotation logs each drawn proxy as host:port, never its credentials."""
    mocker.patch.object(utils, "PROXIES", ["https://user:secret@proxy.com:1234"])
    with caplog.at_level(logging.INFO, logger="utils"):
        next(utils.proxy_rotation())
    assert "Using proxy proxy.com:1234" in caplog.text
    assert "secret" not in caplog.text


def test_clean_up_removes_a_file(tmp_path):
    """Test that clean_up removes the file it is given."""
    file = tmp_path / "temp.mp3"
    file.touch()

    clean_up(file=str(file))

    assert not file.exists()


def test_clean_up_accepts_a_file_that_was_never_created(tmp_path):
    """Test that clean_up does not raise for output a failed ffmpeg never wrote."""
    file = tmp_path / "missing.ogg"

    clean_up(file=str(file))

    assert not file.exists()


def test_clean_up_no_args_is_noop(temp_dir):
    """Test that clean_up() with no arguments removes nothing."""
    temp_dir.mkdir()
    (temp_dir / "temp.mp3").touch()

    clean_up()

    assert (temp_dir / "temp.mp3").exists()


def test_clean_up_all_downloads_stays_in_the_temp_dir(tmp_path, monkeypatch, temp_dir):
    """Test that the sweep never touches the CWD, whatever its files are named."""
    monkeypatch.chdir(tmp_path)
    temp_file = utils.Path(generate_temporary_name(".mp3"))
    temp_file.touch()
    (temp_dir / "dir").mkdir()
    mine = tmp_path / temp_file.name
    mine.touch()

    clean_up(all_downloads=True)

    assert [p.name for p in temp_dir.iterdir()] == ["dir"]
    assert mine.exists()


def test_clean_up_all_downloads_without_a_temp_dir(temp_dir):
    """Test that the sweep before the first download has nothing to do."""
    clean_up(all_downloads=True)

    assert not temp_dir.exists()


def test_clean_up_all_downloads_skips_a_symlink(temp_dir, tmp_path, caplog):
    """Test the sweep never deletes files through a symlinked temp directory."""
    target = tmp_path / "shared"
    target.mkdir()
    (target / "mine.mp3").touch()
    temp_dir.symlink_to(target)

    clean_up(all_downloads=True)

    assert (target / "mine.mp3").exists()
    assert "is a symlink" in caplog.text


def test_clean_up_all_downloads_goes_on_after_a_failure(temp_dir, mocker, caplog):
    """Test that a file the sweep cannot remove is logged and the rest are removed."""
    temp_dir.mkdir()
    for name in ("a.mp3", "b.mp3", "c.mp3"):
        (temp_dir / name).touch()
    stuck = next(temp_dir.glob("*")).name  # first in the sweep's own order
    unlink = utils.Path.unlink

    def fail_on_stuck(path):
        if path.name == stuck:
            msg = "device busy"
            raise OSError(msg)
        unlink(path)

    mocker.patch("utils.Path.unlink", fail_on_stuck)

    clean_up(all_downloads=True)

    assert [p.name for p in temp_dir.iterdir()] == [stuck]
    assert f"Failed to remove temp file {stuck}" in caplog.text


def test_pin_public_url_stops_waiting_for_dns_at_the_deadline(mocker):
    """Test a hung lookup raises Timeout rather than reading as a non-public host."""
    release = threading.Event()
    mocker.patch(
        "utils.socket.getaddrinfo",
        side_effect=lambda *_a, **_k: release.wait(5),
    )

    try:
        with pytest.raises(Timeout, match="DNS"):
            utils.pin_public_url("https://slow.example/", time.monotonic() + 0.05)
    finally:
        release.set()


def test_pin_public_url_rejects_unparseable_authority():
    """Test a bracket-malformed URL is reported as not public instead of raising."""
    assert utils.pin_public_url("https://[", NO_DEADLINE) is None


def test_pocketcasts_uuids_are_lowercased():
    """Test uppercase UUIDs in a link match the lowercase ids Pocket Casts lists."""
    url = (
        "https://pocketcasts.com/podcast/s/40E2B0C0-3818-0134-EBA6-0D50F522381B"
        "/e/FBBC5DED-E5BC-4577-A5DA-31D408E2FF66"
    )
    podcast_uuid, episode_uuid = pocketcasts_uuids(url)
    feed = {"podcast": {"episodes": [{"uuid": "FbBc5ded-e5bc-4577-a5da-31d408e2ff66"}]}}

    assert podcast_uuid == "40e2b0c0-3818-0134-eba6-0d50f522381b"
    assert pocketcasts_episode(feed, episode_uuid) == feed["podcast"]["episodes"][0]


# Cues as Overcast exports them: a sentence can run across cues, and a cue's
# timing can overlap the next one.
_OVERCAST_SRT = """1
00:00:00,360 --> 00:00:06,580
This episode is brought to you by Social Media Marketing World.

2
00:00:06,580 --> 00:00:18,680
Now, here's Jerry. It's great to be here. They're calling it Features on

3
00:00:18,680 --> 00:00:23,520
Instagram.

4
00:00:23,520 --> 00:00:24,600
I think that's a must.
"""


@pytest.mark.parametrize(
    ("file_name", "mime_type", "expected"),
    [
        ("episode.srt", "application/octet-stream", True),
        ("Episode.SRT", "text/plain", True),
        ("episode.srt", None, True),
        (None, "application/x-subrip", True),
        ("episode.txt", "text/plain", False),
        (None, None, False),
    ],
)
def test_is_srt_document_checks_the_extension_or_the_mime_type(
    file_name,
    mime_type,
    expected,
):
    """Test an SRT file is recognized by its extension, whatever MIME type it carries."""
    assert is_srt_document(file_name, mime_type) is expected


def test_srt_to_text_keeps_one_line_per_cue():
    """Test cue numbers and timings are dropped and each cue becomes one line."""
    assert srt_to_text(_OVERCAST_SRT.encode()) == (
        "This episode is brought to you by Social Media Marketing World.\n"
        "Now, here's Jerry. It's great to be here. They're calling it Features on\n"
        "Instagram.\n"
        "I think that's a must."
    )


def test_srt_to_text_joins_lines_and_strips_markup():
    """Test a multi-line cue is joined and its styling tags are removed."""
    raw = (
        "1\r\n00:00:01,000 --> 00:00:02,000\r\n{\\an8}<i>First line</i>\r\n"
        "second line\r\n\r\n2\r\n00:00:03,000 --> 00:00:04,000\r\n"
        '<font color="red">2</font>\r\n'
    )

    assert srt_to_text(raw.encode()) == "First line second line\n2"


@pytest.mark.parametrize(
    "raw",
    [
        "\ufeff1\n00:00:01,000 --> 00:00:02,000\nCafé\n".encode(),
        "1\n00:00:01,000 --> 00:00:02,000\nCafé\n".encode("utf-16"),
    ],
)
def test_srt_to_text_decodes_by_bom(raw):
    """Test a UTF-8 BOM is dropped and a UTF-16 file is decoded by its BOM."""
    assert srt_to_text(raw) == "Café"


def test_srt_to_text_refuses_a_file_that_is_not_utf8():
    """Test an undeclared legacy encoding raises instead of decoding lossily."""
    raw = "1\n00:00:01,000 --> 00:00:02,000\nCafé\n".encode("latin-1")

    with pytest.raises(UnicodeDecodeError):
        srt_to_text(raw)


def test_srt_to_text_accepts_a_cue_without_a_number():
    """Test a cue that starts with its timing still drops the timing line."""
    raw = b"00:00:01,000 --> 00:00:02,000\nNo number here.\n"

    assert srt_to_text(raw) == "No number here."


def test_srt_to_text_keeps_angle_brackets_that_are_not_tags():
    """Test a comparison in the cue text survives the markup stripping."""
    raw = b"1\n00:00:01,000 --> 00:00:02,000\nif x < 5 and y > 3 then\n"

    assert srt_to_text(raw) == "if x < 5 and y > 3 then"


def test_srt_to_text_splits_cues_without_blank_lines():
    """Test numbers and timings are dropped when cues are not blank-separated."""
    raw = (
        b"1\n00:00:01,000 --> 00:00:02,000\nHi\n2\n00:00:03,000 --> 00:00:04,000\nBye\n"
    )

    assert srt_to_text(raw) == "Hi\nBye"


def test_srt_to_text_refuses_utf16_without_a_bom():
    """Test BOM-less UTF-16 raises instead of passing NUL-laced text on."""
    raw = "1\n00:00:01,000 --> 00:00:02,000\nHi\n".encode("utf-16-le")

    with pytest.raises(UnicodeDecodeError):
        srt_to_text(raw)


def test_srt_to_text_keeps_an_arrow_in_dialogue():
    """Test only a full timing line is dropped, not cue text holding an arrow."""
    raw = b"1\n00:00:01,000 --> 00:00:02,000\nclick File --> Export\n"

    assert srt_to_text(raw) == "click File --> Export"


def test_srt_to_text_ignores_text_outside_a_cue():
    """Test a file with no timing line yields no text."""
    assert srt_to_text(b"Just some notes\nwith --> an arrow\n") == ""


def test_srt_to_text_strips_unterminated_markup_in_linear_time():
    """Test a long line of unclosed tags is parsed quickly and kept as text."""
    line = "<a" * 200_000 + "{\\b" * 200_000
    raw = f"1\n00:00:01,000 --> 00:00:02,000\n{line}\n".encode()
    start = time.perf_counter()

    assert srt_to_text(raw) == line
    assert time.perf_counter() - start < 1


def test_srt_to_text_keeps_dialogue_after_a_timing_prefix():
    """Test a cue line that only starts like a timing line is kept as text."""
    raw = (
        b"1\n00:00:01,000 --> 00:00:02,000\n"
        b"00:00:03,000 --> 00:00:04,000 is the example to copy.\n"
    )

    assert srt_to_text(raw) == "00:00:03,000 --> 00:00:04,000 is the example to copy."


def test_srt_to_text_accepts_positioning_fields_on_a_timing_line():
    """Test a timing line with SubRip coordinates and trailing spaces is dropped."""
    raw = b"1\n00:00:01,000 --> 00:00:02,000 X1:100 X2:200 Y1:10 Y2:50  \nHi\n"

    assert srt_to_text(raw) == "Hi"
