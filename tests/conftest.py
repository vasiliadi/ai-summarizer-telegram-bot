import sys
from pathlib import Path

import pytest
from telebot import types

# Ensure `src` is in the PYTHONPATH so we can import modules like config, database, etc.
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import os

# We must mock environment variables BEFORE any src.config imports happen,
# otherwise SQLAlchemy and Sentry will try to initialize with real credentials.
os.environ["ENV"] = "TEST"
os.environ["SENTRY_DSN"] = "http://public@localhost:9/1"
os.environ["DSN"] = "sqlite:///:memory:"
os.environ["REDIS_URL"] = "redis://localhost:6379"
os.environ["TG_API_TOKEN"] = "12345:mock_token"
os.environ["OPENROUTER_API_KEY"] = "mock_openrouter_key"
os.environ["TAVILY_API_KEY"] = "mock_tavily_key"
os.environ["EXA_API_KEY"] = "mock_exa_key"
# Dummy Langfuse keys keep tracing hermetic: config's enabled branch runs (so it
# is covered), while LANGFUSE_TRACING_ENABLED=false stops the client from
# exporting any spans to a real project during tests.
os.environ["LANGFUSE_PUBLIC_KEY"] = "pk-lf-mock"
os.environ["LANGFUSE_SECRET_KEY"] = "sk-lf-mock"
os.environ["LANGFUSE_BASE_URL"] = "http://localhost:3000"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"

import sentry_sdk

# Disable Sentry in tests to avoid connection errors
sentry_sdk.init = lambda *args, **kwargs: None


@pytest.fixture(autouse=True)
def _harness_env(monkeypatch):
    """Undo what `scripts/eval/_bootstrap.load()` writes, whichever test loads it."""
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "")  # records the original, if any
    monkeypatch.delenv("SENTRY_ENVIRONMENT")


@pytest.fixture(autouse=True)
def temp_dir(monkeypatch, tmp_path):
    """Point the bot's temp files at a directory of this test's own."""
    path = tmp_path / "bot_temp"
    monkeypatch.setattr("utils.TEMP_DIR", path)
    return path


@pytest.fixture
def message_factory():
    """Fixture to generate a mock telebot Message with variable content."""

    def _create_message(
        content_type="text",
        text="Hello world",
        user_id=12345678,
        username="testuser",
        first_name="Test",
        last_name="User",
    ):
        user = types.User(
            id=user_id,
            is_bot=False,
            first_name=first_name,
            last_name=last_name,
            username=username,
        )
        chat = types.Chat(id=user_id, type="private")

        # Message requires json_string and options in the constructor,
        # but they can be empty
        msg = types.Message(
            message_id=1,
            from_user=user,
            date=1234567890,
            chat=chat,
            content_type=content_type,
            options=[],
            json_string="",
        )

        if content_type == "text":
            msg.text = text
        elif content_type == "document":
            msg.document = types.Document(
                file_id="mock_doc_id",
                file_unique_id="mock_doc_uid",
                file_name="test.pdf",
                mime_type="application/pdf",
                file_size=1024,
            )
        elif content_type == "audio":
            msg.audio = types.Audio(
                file_id="mock_audio_id",
                file_unique_id="mock_audio_uid",
                duration=10,
                file_name="test.ogg",
                mime_type="audio/ogg",
                file_size=1024,
            )
        elif content_type == "video":
            msg.video = types.Video(
                file_id="mock_video_id",
                file_unique_id="mock_video_uid",
                duration=10,
                width=640,
                height=480,
                file_name="test.mp4",
                mime_type="video/mp4",
                file_size=1024,
            )
        elif content_type == "voice":
            msg.voice = types.Voice(
                file_id="mock_voice_id",
                file_unique_id="mock_voice_uid",
                duration=10,
                mime_type="audio/ogg",
                file_size=1024,
            )
        elif content_type == "video_note":
            msg.video_note = types.VideoNote(
                file_id="mock_vn_id",
                file_unique_id="mock_vn_uid",
                duration=10,
                length=200,
                file_size=1024,
            )

        return msg

    return _create_message
