import logging
import os
import re
import sys
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

import sentry_sdk
import telebot
from exa_py import Exa
from langfuse import Langfuse
from limits import parse as parse_rate_limit
from limits.storage import RedisStorage
from limits.strategies import FixedWindowRateLimiter
from openai import OpenAI
from sentry_sdk.integrations.logging import LoggingIntegration
from tavily import TavilyClient

if TYPE_CHECKING:
    from sentry_sdk._types import DataCollectionUserOptions

if os.environ.get("ENV") != "PROD":
    from dotenv import load_dotenv

    load_dotenv()


# Sentry.io config
# See architecture.md → *Sentry log collection needs the integration listed* and
# *Sentry events carry no summarized content*.
SENTRY_DATA_COLLECTION: DataCollectionUserOptions = {"stack_frame_variables": False}
sentry_sdk.init(
    dsn=os.environ["SENTRY_DSN"],
    integrations=[LoggingIntegration()],
    data_collection=SENTRY_DATA_COLLECTION,
)

# Logging
LOG_LEVEL = os.environ.get("LOG_LEVEL", "ERROR").upper()
NUMERIC_LOG_LEVEL = logging.getLevelNamesMapping().get(LOG_LEVEL, logging.ERROR)
LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"

# Ensure root logger is configured for all modules, not just telebot.
logging.basicConfig(
    level=NUMERIC_LOG_LEVEL,
    format=LOG_FORMAT,
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
telebot.logger.setLevel(NUMERIC_LOG_LEVEL)


# DB
DSN = os.environ["DSN"]
REDIS_URL = os.environ["REDIS_URL"]
RATE_LIMITER_URL = f"{REDIS_URL}/0"


# Deduplicated; see architecture.md → *A retry moves to the next proxy*.
PROXIES: list[str] = list(
    dict.fromkeys(
        p.strip() for p in os.environ.get("PROXY", "").split(",") if p.strip()
    ),
)


# Telegram bot config
TG_API_TOKEN = os.environ["TG_API_TOKEN"]
bot = telebot.TeleBot(token=TG_API_TOKEN, disable_web_page_preview=True)


# OpenRouter config
# Hardcoded, not read from env. See architecture.md →
# *OpenRouter calls identify the app*.
OPENROUTER_APP_URL = "https://github.com/vasiliadi/ai-summarizer-telegram-bot"
OPENROUTER_APP_TITLE = "ai-summarizer-telegram-bot"
OPENROUTER_API_KEY = os.environ["OPENROUTER_API_KEY"]
# The global endpoint: the Files API answers 403 on the regional ones.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
openrouter_client = OpenAI(
    api_key=OPENROUTER_API_KEY,
    base_url=OPENROUTER_BASE_URL,
    default_headers={
        "HTTP-Referer": OPENROUTER_APP_URL,
        "X-Title": OPENROUTER_APP_TITLE,
    },
)
# JEV is a decisions model, not a chat model: OpenRouter serves it only on this
# endpoint, outside the chat-completions API.
OPENROUTER_DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
BLOCK_DETECTOR_MODEL_ID = "~typesafe/jev-latest"


# Summarizing model registry
@dataclass(frozen=True)
class ModelSpec:
    """A selectable summarizing model, keyed in `MODEL_SPECS` by its OpenRouter id.

    `supports_files` says whether a document is handed to this model. Nothing
    reads `supports_audio` yet; see architecture.md → *Modality routing*.
    """

    label: str
    supports_audio: bool
    supports_files: bool


MODEL_SPECS: dict[str, ModelSpec] = {
    "deepseek/deepseek-v4.1-flash": ModelSpec(
        label="DeepSeek V4.1 Flash",
        supports_audio=False,
        supports_files=False,
    ),
    "openai/gpt-6-luna": ModelSpec(
        label="GPT-6 Luna",
        supports_audio=False,
        supports_files=True,
    ),
}
MODEL_LABELS: dict[str, str] = {k: v.label for k, v in MODEL_SPECS.items()}
MODEL_LABELS_REVERSE: dict[str, str] = {v: k for k, v in MODEL_LABELS.items()}
ALLOWED_MODELS_FOR_SUMMARY = list(MODEL_SPECS.keys())
# If you change DEFAULT_MODEL_ID_FOR_SUMMARY, also change it in models.py.
# It must keep supports_files=True: see architecture.md → *Modality routing*.
DEFAULT_MODEL_ID_FOR_SUMMARY = "openai/gpt-6-luna"
DEFAULT_THINKING_LEVEL = "medium"
# Keys are sent to OpenRouter as `reasoning.effort`, untranslated; values are only
# the keyboard's button text, in the order shown (low to high).
THINKING_LEVEL_LABELS: dict[str, str] = {
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
}
THINKING_LEVEL_LABELS_REVERSE: dict[str, str] = {
    v: k for k, v in THINKING_LEVEL_LABELS.items()
}
ALLOWED_THINKING_LEVELS = list(THINKING_LEVEL_LABELS.keys())


# Langfuse config
# Optional, so local runs and tests work without it. See architecture.md →
# *Tracing (optional), text input only*.
LANGFUSE_PUBLIC_KEY = os.environ.get("LANGFUSE_PUBLIC_KEY")
LANGFUSE_SECRET_KEY = os.environ.get("LANGFUSE_SECRET_KEY")
LANGFUSE_BASE_URL = os.environ.get("LANGFUSE_BASE_URL")
# Also bounds a span-batch export: at the SDK's 5 s default, a batch that misses
# it is dropped. See architecture.md → *Tracing (optional), text input only*.
LANGFUSE_TIMEOUT = int(os.environ.get("LANGFUSE_TIMEOUT") or 30)
langfuse_client: Langfuse | None = None
if LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY:
    langfuse_client = Langfuse(
        public_key=LANGFUSE_PUBLIC_KEY,
        secret_key=LANGFUSE_SECRET_KEY,
        base_url=LANGFUSE_BASE_URL,
        timeout=LANGFUSE_TIMEOUT,
    )
    # Importing the drop-in is what patches the `openai` SDK, process-wide.
    import_module("langfuse.openai")


# Prompts
# If you change DEFAULT_PROMPT_KEY, also change it in models.py.
DEFAULT_PROMPT_KEY = "basic_prompt_for_transcript"
PROMPT_STRATEGY_LABELS: dict[str, str] = {
    "basic_prompt_for_transcript": "Detailed Summary",
    "key_points_for_transcript": "Key Points",
}
PROMPT_STRATEGY_LABELS_REVERSE: dict[str, str] = {
    v: k for k, v in PROMPT_STRATEGY_LABELS.items()
}
ALLOWED_PROMPT_KEYS = list(PROMPT_STRATEGY_LABELS.keys())


# Tavily config
TAVILY_API_KEY = os.environ["TAVILY_API_KEY"]
tavily_client = TavilyClient(api_key=TAVILY_API_KEY)


# Exa.ai config
EXA_API_KEY = os.environ["EXA_API_KEY"]
exa_client = Exa(api_key=EXA_API_KEY)


# Rate limits
MINUTE_LIMIT_KEY = "RPM"
DAILY_LIMIT_KEY = "RPD"
MINUTE_LIMIT = 5
rate_limiter = FixedWindowRateLimiter(RedisStorage(RATE_LIMITER_URL))
per_minute_rate = parse_rate_limit(f"{MINUTE_LIMIT} per minute")


# Telegram bot API caps incoming-file downloads at 20MB.
# https://core.telegram.org/bots/api#getfile
TG_MAX_FILE_SIZE = 20 * 1024 * 1024


# MIME types accepted by /document handler.
SUPPORTED_DOCUMENT_MIME_TYPES = (
    "application/pdf",
    "text/plain",
    "application/rtf",
    "text/csv",
    "audio/ogg",
)

# Telegram passes the sender's guess for a .srt file, so the extension decides too.
SRT_MIME_TYPE = "application/x-subrip"
# About ten hours of speech. See architecture.md →
# *Subtitle files are summarized as text*.
SRT_MAX_CHARS = 500_000


# YouTube host allow-list for URL routing.
YT_HOSTS = frozenset({"youtu.be", "youtube.com"})
OVERCAST_HOST = "overcast.fm"
POCKETCASTS_HOST = "pocketcasts.com"
POCKETCASTS_SHARE_HOST = "pca.st"
APPLE_PODCASTS_HOST = "podcasts.apple.com"


UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)

# For cleanup: snapshot of files present at startup; treated as do-not-delete.
# See architecture.md → *Temp-file hygiene*.
PROTECTED_FILES = [
    name
    for name in os.listdir(Path.cwd())  # noqa: PTH208
    if not UUID_RE.fullmatch(name.split(".", maxsplit=1)[0])
]


# Translation
DEFAULT_LANG = "English"
SUPPORTED_LANGUAGES = [
    "Arabic",
    "Bengali",
    "English",
    "French",
    "German",
    "Hindi",
    "Indonesian",
    "Japanese",
    "Korean",
    "Marathi",
    "Portuguese",
    "Russian",
    "Spanish",
    "Swahili",
    "Tamil",
    "Telugu",
    "Turkish",
    "Ukrainian",
    "Urdu",
    "Vietnamese",
]
