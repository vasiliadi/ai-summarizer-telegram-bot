import logging
from types import SimpleNamespace

import pytest
from tavily.errors import ForbiddenError
from telebot import types

from config import DEFAULT_MODEL_ID_FOR_SUMMARY
from domain import PrefixedText, Resolution
from exceptions import LimitExceededError, ShareLinkResolveError, WebParseError
from handlers import MessageHandlers

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_handlers(mocker):
    """Return (handlers, fakes) with every collaborator injected as a MagicMock."""
    fakes = SimpleNamespace(
        bot=mocker.MagicMock(),
        messenger=mocker.MagicMock(),
        summarizer=mocker.MagicMock(),
        web_parser=mocker.MagicMock(),
        quota_manager=mocker.MagicMock(),
        url_resolver=mocker.MagicMock(),
    )
    handlers = MessageHandlers(
        fakes.bot,
        fakes.messenger,
        fakes.summarizer,
        fakes.web_parser,
        fakes.quota_manager,
        fakes.url_resolver,
    )
    return handlers, fakes


def test_successful_document_flow(message_factory, mocker):
    """Test a valid user sending a document receives the generated summary."""
    msg = message_factory(content_type="document")
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock(
        approved=True,
        summarizing_model="mock-model",
        prompt_key_for_summary="mock-prompt",
        target_language="English",
    )
    mock_file = mocker.MagicMock(spec=types.File)
    fakes.messenger.get_file_with_retry.return_value = mock_file
    fakes.summarizer.summarize_with_document.return_value = (
        "Here is your awesome summary"
    )

    handlers.handle_document(msg, user)

    fakes.messenger.send_answer.assert_called_once_with(
        msg,
        "Here is your awesome summary",
    )


def test_handle_document_passes_srt_as_subrip(message_factory, mocker):
    """Test an SRT file reaches the summarizer as SRT, not as the sender's MIME guess."""
    msg = message_factory(content_type="document")
    msg.document.file_name = "episode.srt"
    msg.document.mime_type = "application/octet-stream"
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock(summarizing_model=DEFAULT_MODEL_ID_FOR_SUMMARY)

    handlers.handle_document(msg, user)

    kwargs = fakes.summarizer.summarize_with_document.call_args.kwargs
    assert kwargs["mime_type"] == "application/x-subrip"


# Every media handler funnels its size check through the one _fetch_media guard,
# so the four content types share a single test rather than one apiece.
@pytest.mark.parametrize(
    ("content_type", "handler_name"),
    [
        ("audio", "handle_audio"),
        ("voice", "handle_voice"),
        ("video", "handle_video"),
        ("video_note", "handle_video_note"),
    ],
)
def test_handle_media_rejects_file_over_the_telegram_cap(
    message_factory,
    mocker,
    content_type,
    handler_name,
):
    """Test each media handler rejects a file above Telegram's 20MB getFile cap."""
    msg = message_factory(content_type=content_type)
    getattr(msg, content_type).file_size = 21 * 1024 * 1024
    handlers, fakes = _make_handlers(mocker)

    getattr(handlers, handler_name)(msg, mocker.MagicMock())

    fakes.bot.reply_to.assert_called_once_with(msg, "File is too big.")
    # The cap exists because Telegram's getFile refuses files above it, so the
    # guard has to short-circuit before the fetch, not just before summarizing.
    fakes.messenger.get_file_with_retry.assert_not_called()
    fakes.summarizer.summarize.assert_not_called()


@pytest.mark.parametrize(
    ("content_type", "handler_name"),
    [
        ("audio", "handle_audio"),
        ("voice", "handle_voice"),
        ("video", "handle_video"),
        ("video_note", "handle_video_note"),
    ],
)
def test_handle_media_summarizes_the_fetched_file(
    message_factory,
    mocker,
    content_type,
    handler_name,
):
    """Test every spoken-media handler hands its Telegram file to summarize."""
    msg = message_factory(content_type=content_type)
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock(
        approved=True,
        summarizing_model="model",
        prompt_key_for_summary="prompt",
        target_language="English",
    )
    mock_file = mocker.MagicMock(spec=types.File)
    fakes.messenger.get_file_with_retry.return_value = mock_file
    fakes.summarizer.summarize.return_value = "summary"

    getattr(handlers, handler_name)(msg, user)

    assert fakes.summarizer.summarize.call_args.kwargs["data"] == mock_file
    fakes.messenger.send_answer.assert_called_once_with(msg, "summary")


def test_handle_document_missing_file_size(message_factory, mocker):
    """Test that a document with no file_size is rejected."""
    msg = message_factory(content_type="document")
    msg.document.file_size = None
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()

    handlers.handle_document(msg, user)

    fakes.bot.reply_to.assert_called_once_with(msg, "No document found.")
    fakes.summarizer.summarize_with_document.assert_not_called()


def test_handle_url_unsupported_pattern(message_factory, mocker):
    """Test that non-URL text is rejected."""
    msg = message_factory(content_type="text", text="This is not a url.")
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()

    handlers.handle_url(msg, user, "This is not a url.")

    fakes.bot.send_message.assert_called_once_with(msg.chat.id, "No data to proceed.")
    fakes.summarizer.summarize_text.assert_not_called()


def test_handle_url_youtube_pattern(message_factory, mocker):
    """Test that YouTube URLs trigger summarize."""
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()

    handlers.handle_url(msg, user, url)

    assert fakes.summarizer.summarize.call_args.kwargs["data"] == url


@pytest.mark.parametrize(
    "url",
    [
        "https://overcast.fm/+AA8GVBlKoJo",
        "https://podcasts.apple.com/us/podcast/show/id256504435?i=1000805934894",
    ],
)
def test_handle_url_podcast_pattern(message_factory, mocker, url):
    """Test that podcast episode URLs trigger summarize."""
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()

    handlers.handle_url(msg, user, url)

    assert fakes.summarizer.summarize.call_args.kwargs["data"] == url


def test_handle_url_pocketcasts_share_link_is_expanded(message_factory, mocker):
    """Test a pca.st share link is resolved, then summarized as the full episode URL."""
    url = "https://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a"
    full = (
        "https://pocketcasts.com/podcast/show/7c6de350-c538-012f-7d91-723c91aeae46"
        "/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a"
    )
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    fakes.url_resolver.resolution.return_value = Resolution(full, interrupted=False)

    handlers.handle_url(msg, mocker.MagicMock(), url)

    fakes.url_resolver.resolution.assert_called_once_with(url)
    assert fakes.summarizer.summarize.call_args.kwargs["data"] == full


def test_handle_url_share_link_checks_quota_before_resolving(message_factory, mocker):
    """Test an over-quota user's share link makes no redirect request."""
    url = "https://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    fakes.quota_manager.check_quota.side_effect = LimitExceededError

    with pytest.raises(LimitExceededError):
        handlers.handle_url(msg, mocker.MagicMock(), url)

    fakes.url_resolver.resolution.assert_not_called()


@pytest.mark.parametrize(
    ("resolved", "interrupted"),
    [
        ("https://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a", True),
        ("https://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a", False),
        ("https://pocketcasts.com/podcast/show/7c6de350", True),
        ("https://pocketcasts.com/podcast/show/7c6de350", False),
    ],
    ids=[
        "request-error-at-start",
        "blocked-or-redirect-cap",
        "request-error-mid-chain",
        "not-an-episode",
    ],
)
def test_handle_url_share_link_not_expanded_to_episode_raises(
    message_factory,
    mocker,
    resolved,
    interrupted,
):
    """Test a share link that does not reach an episode URL is never parsed as web."""
    url = "https://pca.st/episode/6dddea50-b3f6-4813-a96e-2ce9c67b3c8a"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    fakes.url_resolver.resolution.return_value = Resolution(resolved, interrupted)

    with pytest.raises(ShareLinkResolveError) as exc:
        handlers.handle_url(msg, mocker.MagicMock(), url)

    # Only a request error is worth retrying; the URL stays out of the message.
    assert exc.value.transient is interrupted
    assert "http" not in str(exc.value)
    fakes.web_parser.parse.assert_not_called()
    fakes.summarizer.summarize.assert_not_called()
    fakes.summarizer.summarize_text.assert_not_called()


def test_handle_url_skips_resolver_for_other_links(message_factory, mocker):
    """Test only share links pay for a redirect lookup before routing."""
    url = "https://overcast.fm/+AA8GVBlKoJo"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)

    handlers.handle_url(msg, mocker.MagicMock(), url)

    fakes.url_resolver.resolution.assert_not_called()


def test_handle_url_other_http_pattern(message_factory, mocker):
    """Test that other URLs preflight quota, parse, then summarize with parsed text."""
    url = "https://example.com/article"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()
    fakes.web_parser.parse.return_value = PrefixedText(
        text="Parsed page content.",
        prefix="🌐",
    )
    fakes.summarizer.summarize_text.return_value = "Summary text."

    handlers.handle_url(msg, user, url)

    fakes.web_parser.parse.assert_called_once_with(url)
    assert (
        fakes.summarizer.summarize_text.call_args.kwargs["text"]
        == "Parsed page content."
    )
    answer = fakes.messenger.send_answer.call_args.args[1]
    assert answer.startswith("🌐")
    assert "Summary text." in answer
    # summarize_text consumes the unit, so the handler must only pre-check.
    fakes.quota_manager.check_quota.assert_called_once_with(
        user_id=user.user_id,
        daily_limit=user.daily_limit,
        quantity=0,
    )
    fakes.quota_manager.charge_failure.assert_not_called()


def test_handle_url_web_preflight_blocks_before_parse_url(message_factory, mocker):
    """Test that quota preflight blocks Tavily IO for over-quota users."""
    url = "https://example.com/article"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()
    fakes.quota_manager.check_quota.side_effect = LimitExceededError

    with pytest.raises(LimitExceededError):
        handlers.handle_url(msg, user, url)

    fakes.web_parser.parse.assert_not_called()
    fakes.summarizer.summarize_text.assert_not_called()


@pytest.mark.parametrize("error", [WebParseError("boom"), ForbiddenError("boom")])
def test_handle_url_web_parse_error_consumes_quota(message_factory, mocker, error):
    """Test that any failed parse costs one unit and never reaches summarize_text."""
    url = "https://example.com/article"
    msg = message_factory(content_type="text", text=url)
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()
    fakes.web_parser.parse.side_effect = error

    with pytest.raises(type(error)):
        handlers.handle_url(msg, user, url)

    fakes.summarizer.summarize_text.assert_not_called()
    fakes.quota_manager.charge_failure.assert_called_once_with(
        user_id=user.user_id,
        daily_limit=user.daily_limit,
    )


def test_handle_voice_missing_info(message_factory, mocker):
    """Test voice message rejection when voice attribute is missing."""
    msg = message_factory(content_type="text")
    msg.content_type = "voice"
    msg.voice = None
    handlers, fakes = _make_handlers(mocker)
    user = mocker.MagicMock()

    handlers.handle_voice(msg, user)

    fakes.bot.reply_to.assert_called_once_with(msg, "No voice message found.")


def test_settings_replace_a_model_that_left_the_registry(mocker, caplog):
    """Test a stored id outside MODEL_SPECS is summarized by the default model.

    A row written by the previous release after a data migration ran keeps the
    dropped id; without this it fails every message that user sends.
    """
    handlers, _ = _make_handlers(mocker)
    user = mocker.MagicMock(summarizing_model="gemini-3.8-flash")

    with caplog.at_level(logging.WARNING, logger="handlers"):
        settings = handlers._settings(user)

    assert settings.model == DEFAULT_MODEL_ID_FOR_SUMMARY
    assert "gemini-3.8-flash" in caplog.text


def test_settings_keep_a_registered_model(mocker, caplog):
    """Test a registered id passes through untouched and unlogged."""
    handlers, _ = _make_handlers(mocker)
    user = mocker.MagicMock(summarizing_model="deepseek/deepseek-v4.1-flash")

    with caplog.at_level(logging.WARNING, logger="handlers"):
        settings = handlers._settings(user)

    assert settings.model == "deepseek/deepseek-v4.1-flash"
    assert not caplog.records
