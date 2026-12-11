# AI Summarizer - telegram bot

![Python](https://img.shields.io/badge/Python-3.14-blue)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-blue)
![Valkey](https://img.shields.io/badge/Valkey-9-blue)
[![codecov](https://codecov.io/github/vasiliadi/ai-summarizer-telegram-bot/graph/badge.svg?token=JLUAET14RE)](https://codecov.io/github/vasiliadi/ai-summarizer-telegram-bot)
[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fvasiliadi%2Fai-summarizer-telegram-bot.svg?type=shield&issueType=license)](https://app.fossa.com/projects/git%2Bgithub.com%2Fvasiliadi%2Fai-summarizer-telegram-bot?ref=badge_shield&issueType=license)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![ty](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ty/main/assets/badge/v0.json)](https://github.com/astral-sh/ty)
[![Pixi](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/prefix-dev/pixi/main/assets/badge/v0.json&style=flat-square)](https://pixi.sh)

## About

A bot designed to summarize webpages, YouTube videos, podcast episodes from Castro, Overcast, Pocket Casts and Apple Podcasts (via transcripts or audio), and various Telegram content, including voice messages, videos, and files (PDF, RTF, CSV, etc.). Each user picks a summarizing model, served through OpenRouter, a prompt strategy, a thinking level, and the language of the summary.

## Usage

### General settings

1. Get API keys: [@BotFather](https://t.me/BotFather), [OpenRouter](https://openrouter.ai/), [Sentry](https://sentry.io/signup/), [Modal](https://modal.com/), [Tavily](https://app.tavily.com/), [Exa](https://dashboard.exa.ai/)
2. Set up PostgreSQL and Valkey (or Redis). For example [Supabase x Postgres](https://supabase.com/database) and [Aiven for Valkey](https://aiven.io/free-redis-database)
3. Edit `.env`
4. Set up the [Modal Secrets](https://modal.com/secrets) with name `resetlimit-secrets`. Only `REDIS_URL` from `.env` needed.

### Dockerfile

Run `docker compose up`. The `migrate` service creates the `users` table, applies migrations and deploys the Modal cron, and the bot starts only if it succeeds. Both read `.env` at run time; `migrate` gets only `DSN`, `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`.

Building `Dockerfile` without a target gives the bot alone; run the deploy steps first with `docker compose run --rm migrate`. Plain `docker run --env-file` keeps the quotes of a quoted `.env` value, which breaks `DSN`.

### Without docker

1. Apply [migrations](#migrations).
2. Run `uv run python src/main.py`
3. To reset daily rate limit you must run `uv run modal deploy scripts/cron.py`. Otherwise, the daily limit may become inaccurate.

### After start

After `/start`, you need to set approved to `True` for wanted user IDs and set a daily limit (default is 0). Depending on your database, you can use [SQL Editor](https://supabase.com/docs/guides/database/overview) for [Supabase x Postgres](https://supabase.com/database) or any other SQL client for another database.

## .env

Example of `.env` file:

```env
TG_API_TOKEN="your_api_key"
OPENROUTER_API_KEY="your_api_key"
TAVILY_API_KEY="your_api_key"
EXA_API_KEY="your_api_key"
DSN="postgresql+driver://user:password@host:port/database"
REDIS_URL="rediss://default:password@host:port"
SENTRY_DSN="your_sentry_dsn"
PROXY=""
LOG_LEVEL="ERROR"
MODAL_TOKEN_ID="your_token"
MODAL_TOKEN_SECRET="your_token_secret"
# Optional: set both keys to enable Langfuse tracing of text-input model calls.
LANGFUSE_PUBLIC_KEY=""
LANGFUSE_SECRET_KEY=""
LANGFUSE_BASE_URL=""
```

`LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are optional — set both to trace
model calls to [Langfuse](https://langfuse.com); leave them unset to disable
tracing. Only calls whose input is text (webpages and transcripts, including
the transcript of an audio or video message and the text of an `.srt` subtitle
file that decodes as UTF-8, or as UTF-16 with a BOM) are traced: any other
document, an `.srt` that fails to decode included, reaches the model as a file reference, which Langfuse would
record as token usage with no readable content. `LANGFUSE_BASE_URL`
defaults to Langfuse Cloud (EU); use
`https://us.cloud.langfuse.com` for the US region or your self-hosted URL
(a self-hosted server must run Langfuse v4.59.0 or newer, which the pinned
Python SDK v5 requires).
`LANGFUSE_TIMEOUT` (seconds) defaults to 30.

Tracing is off unless both keys are set. When it is on, each traced message sends the prompt, the
extracted webpage text, transcript or subtitle text, the generated summary, and the Telegram user ID to your
Langfuse project, where they are stored under that project's retention settings. If you run this bot
for anyone other than yourself, treat that as processing their content on a third-party service — or
point `LANGFUSE_BASE_URL` at a self-hosted instance.

Pass in an empty string to `PROXY` for direct connection. \
Or use `schema`://`username`:`password`@`proxy_address`:`port` \
For example `https://user:password@proxy.com:1234`

Multiple proxies can be supplied as a comma-separated list to mitigate IP blocking. A request starts on a random proxy, and each retry of a YouTube download or transcript fetch moves to a different one. Whitespace around entries is trimmed and duplicate entries are dropped.

Only HTTP/HTTPS proxies are supported. The last version with SOCKS proxy support is [0.13.0](https://github.com/vasiliadi/ai-summarizer-telegram-bot/releases/tag/0.13.0).

```env
PROXY="https://user:password@proxy.com:1234,https://user:password@proxy.com:1235"
```

Don't forget to enable `RLS` if you use [Supabase x Postgres](https://supabase.com/database).

After completing these steps, you are ready to send the bot links (webpages, YouTube, Castro, Overcast, Pocket Casts, Apple Podcasts), voice messages, audio, video, documents, and `.srt` subtitle files, and receive a summary.

## List of commands for BotFather

```text
set_summarizing_model - Choose which model you want to use for summary
set_prompt_strategy - Choose which prompt strategy to use for summary
set_thinking_level - Choose AI thinking level
set_target_language - Choose which language you want to translate into
myinfo - Show my settings
```

## Deploy

- Using `Dockerfile` on any cloud hosting
- On a platform that builds the `Dockerfile` from this repository, the `Deploy` GitHub Actions workflow runs the deploy steps on every push to `main`, once tests, linting and type checking pass. Add the repository secrets `DSN`, `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`, keep them out of the platform's build variables, and have it wait for CI so the bot deploys only after migrations finish.
- Using [Dokploy](https://dokploy.com/) or a similar tool and a cost-efficient cloud service like [Hetzner](https://www.hetzner.com/cloud/)

### For development

#### Migrations

Apply migrations before first run.

```bash
uv run python scripts/db.py
uv run alembic upgrade head
```

For developers, how to generate a migration.

```bash
uv run alembic revision --autogenerate
```

#### Developer tools

Install [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
# macOS/Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Homebrew (macOS)
brew install uv
```

Optionally, install [pixi](https://pixi.sh) for local development when `ffmpeg` is required:

```bash
# macOS/Linux
curl -fsSL https://pixi.sh/install.sh | sh

# Homebrew (macOS)
brew install pixi
```

```bash
pixi run start  # ffmpeg available
```

`ruff` and `ty` run in the pre-commit hooks, so you do not need to install or invoke them. The hooks
only fire on what you stage — to sweep the whole repo:

```bash
uvx ruff@latest check .
uvx ruff@latest format --check .
uvx ty@latest check .
```

The `@latest` is required: bare `uvx ruff` reuses a `uv tool install`ed copy, which silently lags
behind the Ruff that the pre-commit hooks and CI run.

Optionally, install [direnv](https://direnv.net/) to automatically load `.env` when entering the project directory:

```bash
brew install direnv
```

#### Git hooks

Install `pre-commit` — unlike `ruff` and `ty` it is not invoked through `uvx`, so a local install is
fine. Upgrade it later with `uv tool upgrade pre-commit`, or `uv tool upgrade --all` for every uv tool.

```bash
uv tool install pre-commit
```

Install pre-commit hooks. `default_install_hook_types` in `.pre-commit-config.yaml` makes this one command install
all four hook types: `pre-commit`, plus `post-merge`, `post-checkout` and `post-rewrite`, which run `uv sync`.

```bash
pre-commit install
```

#### Claude Cloud Sessions

To run [Claude Code cloud sessions](https://code.claude.com/docs/en/claude-code-on-the-web) on this repo, configure the
[cloud environment](https://code.claude.com/docs/en/cloud-environments) with **Full** network access (the uv installer's
host, `astral.sh`, is blocked on Trusted) and this setup script:

```bash
#!/bin/bash
set -euo pipefail
exec > >(tee /root/setup.log) 2>&1

curl -LsSf https://astral.sh/uv/install.sh | sh
uv --version

uv tool install pre-commit
```

No environment variables are needed, and the script installs no Python: uv follows `.python-version`
and downloads that exact patch on first use.

The setup script only provisions the VM. Project setup runs from the repo's SessionStart hook,
`scripts/cloud_session_start.sh`, which installs the git hooks above and runs `uv sync --frozen` in every cloud session.

#### Codex Cloud

To run [Codex cloud tasks](https://learn.chatgpt.com/docs/environments/cloud-environments) on this repo, turn on
internet access in the environment and use this install script. It is the counterpart of the Claude setup above;
see *Codex Cloud* in [docs/uv-guide.md](docs/uv-guide.md) for why each line is there. To change it
later, run the new script in the environment's **Edit** conversation, then **Save draft → Republish**; republishing
alone does not rerun it.

```bash
#!/bin/bash
set -euo pipefail
cd /workspace/ai-summarizer-telegram-bot

# $HOME is read-only: keep caches, uv's Python and tools, and Go under /workspace
cat > /workspace/env.sh <<'EOF'
export XDG_CACHE_HOME=/workspace/.cache
export XDG_CONFIG_HOME=/workspace/.config
export XDG_DATA_HOME=/workspace/.local/share
export XDG_BIN_HOME=/workspace/.local/bin
export PATH="/workspace/.local/bin:/workspace/go/bin:$PATH"
EOF
unset UV_OFFLINE  # a shell that sourced the previous env.sh would keep every download below offline
source /workspace/env.sh

# the image's uv can be too old to know the Python in .python-version; this one lands in XDG_BIN_HOME
curl -LsSf https://astral.sh/uv/install.sh | UV_NO_MODIFY_PATH=1 sh
uv --version

uv sync --frozen

# gitleaks' pre-commit hook builds with Go, and the image's /usr/bin/go is not Go.
# Install the latest stable Go, checked against the SHA-256 that go.dev publishes for it.
GO_INFO=$(curl -fsSL 'https://go.dev/dl/?mode=json' | uv run --frozen python -c '
import json, sys
release = json.load(sys.stdin)[0]
f = next(f for f in release["files"] if (f["os"], f["arch"], f["kind"]) == ("linux", "amd64", "archive"))
print(f["filename"], f["sha256"])')
read -r GO_FILE GO_SHA256 <<<"$GO_INFO"
curl -fsSL "https://go.dev/dl/${GO_FILE}" -o /workspace/go.tar.gz
echo "${GO_SHA256}  /workspace/go.tar.gz" | sha256sum -c -
rm -rf /workspace/go
tar -xzf /workspace/go.tar.gz -C /workspace
rm /workspace/go.tar.gz

uv tool install pre-commit
pre-commit install
pre-commit install-hooks

# tasks have no network: cache the tools the hooks run with uvx, then keep uv offline
uvx ruff@latest --version
uvx ty@latest --version
echo 'export UV_OFFLINE=1' >> /workspace/env.sh
```

And this start skill:

```markdown
In every new shell, before anything else:

    cd /workspace/ai-summarizer-telegram-bot
    source /workspace/env.sh
    uv sync --frozen

Follow AGENTS.md. This task has no network: uv works offline from the cache the install
script filled, so do not add or upgrade dependencies here. Tests need no live services. The
bot itself cannot run here, so do not start `src/main.py`, and do not run migrations or Modal
deploys.
```

#### Remote functions

To avoid multiple docker images, I use a [Modal](https://modal.com/) for cron jobs to reset the bot's own daily request counters. [Modal Secrets](https://modal.com/docs/guide/secrets) should include `REDIS_URL`.

Modal Image Builder Version must be `2025.06`, otherwise the image may fail to build. Set it in Settings -> Image Builder Version.

## Summarizing models

`/set_summarizing_model` offers the models registered in `MODEL_SPECS`. All of them are served
through [OpenRouter](https://openrouter.ai/), so `OPENROUTER_API_KEY` is the only model key the
bot needs. What reaches the model depends on the content:

- **Audio, voice, video, video notes, and podcast/YouTube audio** are transcribed by
  [MAI-Transcribe-2.5](https://openrouter.ai/microsoft/mai-transcribe-2.5) on OpenRouter first, then summarized by the model you chose (the 📝 prefix marks this).
- **Subtitle files** (`.srt`, such as an Overcast transcript export) that decode as UTF-8, or as
  UTF-16 with a BOM, are read as text, without their timings, and summarized by the model you
  chose (the 🎙️ prefix marks this). An `.srt` that fails to decode (CP1251, UTF-16 without a
  BOM) is handled like a plain-text document below instead: uploaded whole, timings included,
  with no prefix.
- **Documents** — PDF, RTF, CSV, plain text — are uploaded to OpenRouter's Files API, handed
  to the model you chose, and deleted afterwards. A model registered as unable to read files
  is replaced by the default model for that one message. Your saved model is not changed, and
  `/myinfo` keeps reporting it.
- **Webpages and YouTube, Castro or Pocket Casts transcripts** are text already, so they always go to the
  model you chose.

### Prompt data and training

Retention and training are each provider's policy, not this project's. OpenRouter's
[privacy setting](https://openrouter.ai/docs/features/privacy-and-logging) only filters out upstream
providers that train, so check the endpoint behind any model you register in `MODEL_SPECS`. The rest
of the pipeline sees content too: the transcription model receives the audio, OpenRouter's Files API
holds a document until the bot deletes it, Exa and Tavily only the URL. If you run this bot for
anyone other than yourself, that content is theirs.

## Webpage parsing

Webpage URLs are parsed into clean text before being passed to the model. This gives every model identical, well-structured input and removes the variability of a provider's server-side URL tools.

Parsing runs a fixed two-stage flow: [Exa.ai](https://exa.ai) is tried first, and [Tavily](https://tavily.com) is used as an automatic fallback when Exa.ai returns no usable content or a detected block page; other Exa.ai errors are not retried on Tavily. Each result is checked by TypeSafe's JEV model (through OpenRouter) for block pages — bot checks, region blocks, logins, paywalls — so a blocked page falls through to the fallback, or ends in "page is not available", instead of being summarized. If that check itself fails, the text is kept.

## Evaluating models

`scripts/eval/` is an optional harness for deciding whether a new model belongs in `MODEL_SPECS`:
it summarises a fixed set of real sources with a candidate over OpenRouter and scores the results
in [Langfuse](https://langfuse.com). Setup and usage are in [scripts/eval/README.md](scripts/eval/README.md).

## Docs

[pyTelegramBotAPI](https://pytba.readthedocs.io/en/latest/) \
[SQLAlchemy 2.0](https://docs.sqlalchemy.org/en/20/contents.html) \
[Alembic](https://alembic.sqlalchemy.org/en/latest/tutorial.html) \
[OpenAI Python SDK](https://github.com/openai/openai-python) \
[yt-dlp](https://github.com/yt-dlp/yt-dlp) \
[beautifulsoup4](https://www.crummy.com/software/BeautifulSoup/bs4/doc/) \
[OpenRouter speech-to-text](https://openrouter.ai/docs/guides/overview/multimodal/stt) \
[telegramify_markdown](https://github.com/sudoskys/telegramify-markdown) \
[youtube-transcript-api](https://github.com/jdepoix/youtube-transcript-api) \
[Tenacity](https://tenacity.readthedocs.io/en/latest/) \
[Sentry](https://docs.sentry.io/platforms/python/) \
[limits](https://github.com/alisaifee/limits) \
[tavily-python](https://docs.tavily.com/welcome) \
[exa-py](https://github.com/exa-labs/exa-py) \
[curl_cffi](https://github.com/lexiforest/curl_cffi) \
[langfuse](https://langfuse.com/docs/observability/sdk/overview) \
[OpenRouter API](https://openrouter.ai/docs/api-reference/overview)

[Telegram Bot API](https://core.telegram.org/bots/api) \
[Logging Levels](https://docs.python.org/3/library/logging.html#logging-levels), [LogRecord attributes](https://docs.python.org/3/library/logging.html#logrecord-attributes) \
[Google Python Style Guide | Docstrings](https://google.github.io/styleguide/pyguide.html#s3.8.1-comments-in-doc-strings) \
[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/), [Conventional Commits cheatsheet](https://cheatsheets.zip/conventional-commits), [gitmoji](https://gitmoji.dev/), [Stop Using Conventional Commits](https://sumnerevans.com/posts/software-engineering/stop-using-conventional-commits/) \
[Renovate bot](https://docs.renovatebot.com/), [Renovate Configuration Options](https://docs.renovatebot.com/configuration-options/) \
[crontab guru](https://crontab.guru/) \
[Best practices for Claude Code](https://code.claude.com/docs/en/best-practices)

### Cloud DBs

PostgreSQL: [PostgreSQL on Render](https://docs.render.com/databases), [Supabase x Postgres](https://supabase.com/database), [EdgeDB Cloud](https://www.edgedb.com/) \
Redis: [Redis.io](https://redis.io/), [Upstash x Redis](https://upstash.com/), [Aiven for Valkey](https://aiven.io/free-redis-database)

### SQL Clients

[TablePlus](https://tableplus.com/), [DBeaver Community](https://dbeaver.io/), [Valentina Studio](https://www.valentina-db.com/en/valentina-studio-overview)

### Linters and Checkers

[black](https://github.com/psf/black), [ruff](https://github.com/astral-sh/ruff), [ty](https://docs.astral.sh/ty/), [pyrefly](https://pyrefly.org/)

#### Error suppression

[ruff error suppression](https://docs.astral.sh/ruff/linter/#error-suppression) and [ruff block-level](https://docs.astral.sh/ruff/linter/#block-level), [ty](https://docs.astral.sh/ty/suppression/), [pyrefly](https://pyrefly.org/en/docs/error-suppressions/)

### Easy deploy

[Coolify](https://coolify.io/), [Appliku](https://appliku.com/), [CapRover](https://caprover.com/), [Dokku](https://dokku.com/)

### Logs

[Logtail](https://logs.betterstack.com/), [Papertrail](https://papertrailapp.com/)

## Possible improvements

- [Gitflow workflow](https://www.atlassian.com/git/tutorials/comparing-workflows/gitflow-workflow).
- Frontend to configure access.

## License

This project's own source code is released into the public domain under the [Unlicense](LICENSE).

Note that the app depends on copyleft-licensed components (notably `pyTelegramBotAPI`, GPL-2.0, and `mutagen`, GPL-2.0-or-later; plus the GPL-licensed `ffmpeg` binary installed into the Docker image). The project is distributed **source only**, so those obligations stay dormant — but any prebuilt artifact you build and distribute (e.g. a Docker image) is, as a whole, effectively **GPL-2.0**. See [NOTICE](NOTICE) for details. Not legal advice.
