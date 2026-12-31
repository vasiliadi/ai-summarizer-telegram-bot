# Architecture

Use this stable document for high-level orientation. Update it only for an architectural
change (a new component, flow, or routing/fallback rewrite) or a durable external-service
gotcha (see *Cross-cutting patterns*), not for every handoff. Read the source for function
signatures, dependencies, and environment variables; do not mirror them here.

State facts inline instead of pointing to an issue, PR, or dashboard a reader may not be
able to access. Record provider behaviour the repo cannot demonstrate as the provider's
gotcha, so readers do not search for it in the source.

- Stack → `pyproject.toml` + `README.md`

---

## What it is

A private Telegram bot that summarizes content — webpages, YouTube and podcast
links (Overcast, Pocket Casts, Apple Podcasts), audio, voice, video, video notes, documents and `.srt` subtitle files — with an LLM, and
replies with the summary in the user's chosen language. Synchronous,
polling-based (`bot.infinity_polling`); no webhooks, no async framework.

## Why this stack

Rationale for the standing infrastructure choices — mostly not derivable from
`pyproject.toml` or `README.md`. Treat each as settled unless its bullet says
otherwise; reverse one only as a deliberate decision, not incidental cleanup.

- **Synchronous polling** (see above) — no webhooks or async framework are needed
  for this workload.
- **Valkey over Redis** — Aiven offers a free managed Valkey instance (linked in
  `README.md`); that is the whole reason. **Not** a settled constraint: the client
  speaks the Redis protocol, so either server works and swapping is fair game.
- **`redis` is declared directly, never as the `limits[redis]` extra** — that extra caps the
  client below 8.0.0, and carries nothing else: `limits`' Redis storage backend ships in the
  core package. Re-adding `limits[redis]`
  silently rolls the client back under the cap; check the extra's own requirement before
  assuming a newer `limits` has lifted it. `scripts/cron.py` builds its Modal image with
  `--only-group modal`, so the `modal` group declares `redis` a second time; the two must
  move together.
- **One model provider: OpenRouter** — every summarizing model is an OpenRouter id; there is no
  direct Google provider, `google-genai` or Gemini Files API. Accepted consequences: an OpenRouter outage stops all summarization, and Gemini's native audio and
  video understanding is lost. Transcription runs on OpenRouter too (MAI-Transcribe-2.5), and is
  never a swappable summarization model.
- **The `openai` SDK, pointed at OpenRouter** — `config.openrouter_client` is one
  `openai.OpenAI` on `https://openrouter.ai/api/v1`, and every summarizing call goes through
  `llm.py` on it; `AudioTranscriber` calls the same client directly for transcription. With a
  single provider there is no seam for a framework to own, so an agent framework is **rejected**
  (pydantic-ai also refused OpenRouter file ids). OpenRouter's own Python SDK
  was **rejected** (checked 2026-10-01): it caps `pydantic` below 2.13 and has no Langfuse
  integration. Revisit only if the cap is lifted and a Langfuse integration exists. The SDK
  retries on its own — twice by default, on
  connection errors and 408/409/429/5xx — inside one `@retry` attempt, so those repeats
  consume no extra quota unit.
- **Dropping or renaming a model id needs an Alembic data migration in the same PR** — the
  migration rewrites rows whose stored `summarizing_model` left the registry onto a surviving
  id, so `/myinfo` and the user's real model agree. It cannot be the only guard: the Deploy
  workflow runs `alembic upgrade head` on every push to `main`, while the previous container is
  still serving and still writes its own default into every new row, so a user registered in
  that window (or after a rollback) keeps the dropped id. `MessageHandlers._settings` therefore
  substitutes `DEFAULT_MODEL_ID_FOR_SUMMARY` for an id outside `MODEL_SPECS`, logged at WARNING;
  the stored row is left alone, and `/myinfo` shows its raw id. The migration's rewrite alone
  changes no schema, so `uv-guide.md`'s schema-change rule is not what requires it. *Adding* an
  id needs no migration. Moving `DEFAULT_MODEL_ID_FOR_SUMMARY` also moves `models.UsersOrm`'s
  `server_default` (pinned by `test_orm_server_defaults_match_config`) and the column's own
  default.
- **Documents go to the model by `file_id`; audio never does** — a document is uploaded to
  OpenRouter's Files API and referenced as `{"type": "file", "file": {"file_id": "or_file_…"}}`.
  Observed 2026-09-29 – 2026-10-02:
  - The API is **beta** ("the API and behavior may change"): 100 MiB per upload, 10 GiB per
    workspace, no charge, and **files never expire**. A model request caps a referenced file at
    20 MB (seen on audio; ASSUMED the same for documents), which equals `TG_MAX_FILE_SIZE`.
  - It answers on the **global endpoint only**; `eu.`/`us.openrouter.ai` return 403, so
    `OPENROUTER_BASE_URL` must stay global (pinned by a test).
  - The `openai` SDK's own `files.create(purpose="user_data")` and `files.delete` work against
    it: OpenRouter replies in OpenAI's shape, and an upload is `processed` at once, so there is
    no state to poll. `files.list` works too, paging by `after` with a Unix `created_at`
    (observed 2026-12-30); a plain HTTP request gets another shape, with an ISO date.
  - `openai/gpt-6-luna` reads PDF, TXT, CSV and RTF by `file_id`; the extension-less temp
    names `download_tg` produces were enough. RTF is stored as `text/plain`, so the model sees
    raw RTF markup (quality on large files untested).
  - **Audio by `file_id` is refused by OpenRouter itself** (`400 Unsupported file type
    audio/…` for WAV, MP3 and OGG), even on an audio-capable model. Native audio does work
    inline (`input_audio`, base64, `format: "ogg"`), and is **deliberately unused**: spoken
    content is always transcribed. Offering it needs an inline delivery path, a request-size
    cap and a transcription fallback for long recordings; `ModelSpec.supports_audio` is kept
    for that day (see *Modality routing*).
  - A model without the `file` modality still answers from a PDF, because OpenRouter parses
    it — at what looked like about $0.002 a page on `deepseek/deepseek-v4.1-flash` (inferred
    from one request's cost, tariff not checked). That is why such a model is registered
    `supports_files=False` and routed to the failover model instead (see *Modality routing*).
- **OpenRouter calls identify the app** — `config.openrouter_client` sends
  `config.OPENROUTER_APP_URL`/`OPENROUTER_APP_TITLE` as the `HTTP-Referer`/`X-Title` default
  headers; without them all spend lands under "Unknown" in OpenRouter's app ranking.
  OpenRouter groups apps by the referer URL, so changing `OPENROUTER_APP_URL` starts a *new*
  Top Apps entry rather than renaming the old one. Hardcoded deliberately rather than read
  from the environment: the identity belongs to the repo, and an unset var in some deployment
  would silently revert attribution. The block-page detector and the eval judges call
  OpenRouter without the client and set the same headers by hand (`evals.md`).
- **Thinking levels are OpenRouter's `reasoning.effort`, sent untranslated** — the value stored
  in `users.thinking_level` goes out as `{"reasoning": {"effort": level}}`, and this codebase
  owns no per-model mapping; what a model does with a level is OpenRouter's and the model's
  business. The allow-list (`minimal|low|medium|high|xhigh`) is a subset of what OpenRouter
  accepts (`max|xhigh|high|medium|low|minimal|none`, observed 2026-10-01); all five returned
  200 on every registered model. A value outside OpenRouter's set is a 400, which is retried
  and ends in "try again later"; only a stale `users.thinking_level` can reach that, since
  `database.set_thinking_level` is the only writer.
- **PostgreSQL for persistent user data, Valkey for ephemeral rate-limit counters** —
  the two have different durability needs.
- **Modal for serverless cron** — clears the bot's own per-user daily counters in
  Valkey without running a second container. The sweep is what makes the budget a
  daily one: `limits` keys the counter without a window stamp and expires it on a
  plain 24 h TTL, so left alone each user's budget would roll over 24 h after
  their own first request of the day rather than at a shared hour. Deleting the
  keys on a schedule is what pins that hour, so the cron is load-bearing, not a
  tidy-up. Also stated in `README.md`; keep the two in step.

## Component map (`src/`)

| Module | Role |
|--------|------|
| `main.py` | `BotApp` — Telegram entry point. Command handlers + the unified `handle_message`; routes by `content_type`; top-level error → user-message mapping. `build_app(container)` wires it from the composition root and registers its handlers; `main()` (the `__main__` entry) just calls `build_app`, `run`, `shutdown`. |
| `handlers.py` | `MessageHandlers` — per-content-type handlers. Media validation, builds `SummarySettings` from the user record, picks the summarize path. |
| `summary.py` | `Summarizer` — the core summarization orchestrator. Owns the input-type branching and media download/cleanup lifecycle, assembles the message content, and calls the injected `LLMClient.run`. |
| `llm.py` | `LLMClient` — the one place a model is called. `run` turns the instructions, the user's thinking level and the content parts into a single chat-completions request on the injected `openai` client; `build_file_part` references an uploaded document by id. A text run goes through `chat.completions.create`, a run carrying a file through the client's generic `post` (see Tracing below). It never consults `MODEL_SPECS`, so the eval harness runs unregistered ids on it as is. |
| `transcription.py` | `AudioTranscriber` (MAI-Transcribe-2.5 on OpenRouter) + `YouTubeTranscriber` (orchestrator over `ApiBackend` primary → `YtDlpBackend` fallback, mirroring `parsing.py`'s `ParserBackend`; an empty or whitespace-only transcript counts as a backend failure, so it falls through too) + `PocketCastsTranscriber` (fetches the publisher's transcript file Pocket Casts lists for an episode). |
| `download.py` | `Downloader` — YouTube audio (yt-dlp→mp3), podcast audio (`download_podcast`: finds the episode's audio URL per service, then streams it; for Pocket Casts the fallback for an episode without a transcript), Telegram file fetch. |
| `parsing.py` | `WebParser` — webpage text extraction: `UrlResolver` follows redirects first, then Exa primary → Tavily fallback; each backend's output is block-page checked by JEV (`BlockedPageDetector`). |
| `services.py` | `Messenger` (Telegram send with retry + 4096-unit chunking), `QuotaManager` (rate limits), `OpenRouterFiles` (document upload/delete on OpenRouter's Files API, and the hourly sweep of leftover uploads), `Tracer` (names, tags and adds settings metadata to the Langfuse trace for a message, if one is opened). |
| `container.py` | `Container` + `build_container()` — the composition root; wires every collaborator to `config`'s clients. `Container` carries only the six roots `BotApp` holds (`bot`, `quota_manager`, `tracer`, `openrouter_files`, `user_repo`, `handlers`); the rest of the graph is reached through `handlers`. |
| `database.py` | `UserRepository` — users table access (SQLAlchemy + Postgres). |
| `models.py` | `UsersOrm` — the single `users` table (id, approval, per-user settings, `daily_limit`). |
| `exceptions.py` | Domain exceptions: `LimitExceededError`, `WebParseError`, `TranscriptDownloadError`, `FetchTranscriptError`, `PodcastAudioNotFoundError`, `PodcastAudioTooLargeError`, `DownloadTooSlowError`, `PlaylistNotSupportedError` and `LiveStreamNotSupportedError` (all `ValueError`s), `TranscriptionError`. |
| `config.py` | All third-party clients (by design — see Cross-cutting patterns) + the `MODEL_SPECS` registry, labels, defaults, limits, constants. Side-effectful import (Sentry, logging, env). |
| `prompts.py` | `PROMPTS` (strategy templates) + `SYSTEM_INSTRUCTION` + `prompt_version` (short hash over both, for trace metadata). |
| `domain.py` | `PrefixedText` + `format_prefixed_summary` — source-provenance prefixing. `SummarySettings` — the per-request settings every `Summarizer` entry point takes. |
| `utils.py` | Per-call proxy rotation (logs each drawn proxy as `host:port`), temp-name gen, `classify_url` (shared URL routing), `pin_public_url` (the SSRF check, returning the curl options that pin the checked addresses), `with_total_timeout` (caps a streamed request's total time), the Pocket Casts URL and episode-list helpers, the SRT helpers (`is_srt_document`, `srt_to_text`), `compress_audio` (ffmpeg Opus 16k mono), `clean_up`. |
| `redaction.py` | `redact_url` and `redact_text` for logs and exceptions, and the Sentry hooks built on them (`redact_event`, `redact_log`). Imports nothing from `src/`, so `config.py` can use it. |
| `scripts/cron.py` | Modal serverless cron — clears the bot's per-user daily request-limit counters (`RPD`) in Valkey at midnight UTC, resetting every user's daily budget. |
| `scripts/db.py` | Standalone bootstrap script — creates the `users` table via its own `Base`/engine (separate from `src/models.py`); runs `create_all` at import. |
| `scripts/cloud_session_start.sh` | Claude Code SessionStart hook — in cloud sessions only, runs `uv sync --frozen` and installs pre-commit hooks; see *Cloud Sessions* in `uv-guide.md`. |

## Request flow

```
Telegram update
  └─ BotApp.handle_message
       ├─ select_user (Postgres) ─ reject if not approved
       └─ process_message_content  ── routes by content_type ──┐
                                                               │
  handlers.py:                                                 ▼
    audio / voice / video / video_note ► summarize(File)
    document ────────────────────► summarize_with_document(File, mime)
    text (treated as URL) ─┬─ pca.st share link: quota pre-check → UrlResolver
                           ▼                    (not an episode URL ► error reply)
                      classify_url ──┬─ MEDIA_KINDS ► summarize(url)
                                     └─ "web"  ► WebParser.parse → summarize_text
                                                 (UrlResolver → Exa → Tavily)
```

### Summarizer input branching (`summary.py:summarize`)

`utils.classify_url` is the **single** source of URL routing: `handlers.handle_url`
calls it to pick the summarize path and `summarize` calls it again to pick the
download path. Neither may re-derive the kind on its own: a second classifier
drifts from the first, and a media URL it misses (www-prefixed, uppercase host)
skips the download and reaches `compress_audio` with the URL string as its file path.

- **YouTube URL** → try transcript (`YouTubeTranscriber.get_transcript`); on
  success summarize the transcript. On failure → `Downloader.download_yt`
  audio, then the file path below.
- **Pocket Casts URL** → try transcript (`PocketCastsTranscriber.get_transcript`); on
  success summarize the transcript. On failure → `Downloader.download_podcast` audio, then
  the file path below.
- **Overcast or Apple Podcasts URL** → `Downloader.download_podcast` audio, then the file
  path below. No transcript is tried: neither service was found to serve one.
`summarize` runs the non-consuming quota pre-check before any of these, so an exhausted user
triggers no transcript fetch or download.

- **Telegram File** → `Downloader.download_tg` → file path.
  Audio, voice, video and video notes share this path. Downloads have no extension;
  ffmpeg detects the input container from the bytes. `Summarizer` owns cleanup of
  both the download and the compressed audio; handlers never download media themselves.
- **File path** → `_summarize_via_transcription`: `compress_audio` →
  `AudioTranscriber.transcribe` (OpenRouter) → `summarize_text` with the user's model.

Spoken content therefore has one route — a transcript — and one fallback: the source's
own transcript first (YouTube, Pocket Casts), MAI-Transcribe-2.5 when there is none
or the service gives none (Overcast, Apple Podcasts). Every other
audio and video message is transcribed, so its cost and latency apply to it.

### Modality routing

Audio is routed by content, not by model: `summarize` and the `audio/` branch of
`summarize_with_document` (`SUPPORTED_DOCUMENT_MIME_TYPES` accepts `audio/ogg`) always
transcribe, and the transcript is summarized by the model the user chose.
`ModelSpec.supports_audio` is kept for a future native-audio route and is **read by
nothing**: it is `False` on every model, and setting it `True` changes no routing (pinned by
`test_no_model_claims_audio_before_a_native_route_exists`).

`ModelSpec.supports_files` decides who summarizes any other document. A model with the
flag is handed the document by `file_id`: download → `OpenRouterFiles.upload` → summarize →
`OpenRouterFiles.delete`. A model without it is replaced, for that request only, by
`DEFAULT_MODEL_ID_FOR_SUMMARY` — logged at WARNING, with no user-facing message and no
change to the stored setting. One constant is both the new-user default and this failover,
so it must stay a spec with `supports_files=True` (pinned by
`test_default_summarizing_model_accepts_files`). The audio branch keeps precedence over the
failover. Set the flag from a probe of the model, not from OpenRouter's catalog alone: see
*Documents go to the model by `file_id`* for what a model without the modality does.

#### Subtitle files are summarized as text

An `.srt` document that decodes (UTF-8, or UTF-16 with a BOM) never reaches the Files API. `utils.is_srt_document` recognizes it by its
file name or `application/x-subrip`, because Telegram passes the sender's MIME guess, and
`handle_document` hands it on as `SRT_MIME_TYPE` whatever that guess was. `srt_to_text` drops
cue numbers, timings and styling tags, keeps one cue per line, and the text goes to
`summarize_text` with the user's own model (no failover), prefixed 🎙️. A cue line is not merged with the next, although
Overcast splits sentences across cues: the model reads it fine. Decoding follows the Pocket
Casts rule (BOM, then UTF-8, never lossily). A file that does not decode — typically a CP1251
Russian or Ukrainian subtitle — is uploaded whole as `text/plain` and takes the document path
above (failover included, no prefix), as any `.srt` labelled `text/plain` did before SRT
support. Text holding a NUL counts as undecoded: it is BOM-less UTF-16, which decodes as
UTF-8 without error. Guessing a legacy codepage instead is **rejected**: a wrong guess decodes
without error into wrong text, and the model gets no signal. Cues are found line by line: text
counts only after a full timing line (so a `-->` in dialogue survives, and a file with no
timing line has no cue text), and a file without blank lines between cues still loses its
numbers and timings. Only tag-shaped markup is stripped, so `x < 5` survives, and its pattern
never spans another opener, which keeps a long run of unclosed tags linear. A file with no cue text, or with more than
`SRT_MAX_CHARS` (500,000 characters, about ten hours of speech, ASSUMED to fit the registered
models' context), raises `SubtitleError`, whose message `handle_message` sends as the reply. It is logged at
WARNING and **not** passed to `capture_exception`: it is the user's file, not a fault to track.

Overcast (from its 2026.12 release, observed 2026-12-11) exports its own transcript of an episode
as such an SRT, so an Overcast episode can be summarized from it instead of the
MAI-Transcribe-2.5 route its link takes.

## Source-provenance prefixes

Summaries made from a transcript or a parsed webpage are prefixed with an emoji marking
where the content came from (`format_prefixed_summary`). Only a document summarized by
`file_id` returns the raw model text with **no** prefix.

| Prefix | Source |
|--------|--------|
| 📺 | YouTube transcript via `youtube_transcript_api` (primary) |
| 📹 | YouTube transcript via yt-dlp (fallback) |
| 🎙️ | A ready-made transcript: the file Pocket Casts lists for the episode, or an `.srt` file sent as a document (e.g. an Overcast transcript export) |
| 📝 | Audio transcription via MAI-Transcribe-2.5 on OpenRouter — audio, voice, video, video notes, Overcast and Apple Podcasts, and Pocket Casts or YouTube without a transcript |
| 🌐 | Webpage via Exa |
| 🕸️ | Webpage via Tavily (fallback) |

## Cross-cutting patterns

- **Constructor injection.** Collaborators arrive via
  `__init__`, wired once by `container.py`'s `build_container()` from
  `config`'s third-party clients; `main.build_app` turns the graph into the
  running `BotApp`. No module-level service singletons or method aliases
  remain. `config.py` keeps the clients by design — `container.py`, not
  `config.py`, is the composition root. Unwinding to plain functions is
  **rejected**.
- **Quota model.** `check_quota(..., quantity=0)` is a pre-check that raises when
  the daily budget is exhausted but consumes nothing; `quantity=1` consumes one
  unit. A global per-minute limit throttles by sleeping. Counters live in Valkey;
  user data lives in Postgres. The cap is the bot's own cost control, not a
  mirror of any provider's allowance: `check_quota` takes no provider, so a
  request costs one unit whichever model was chosen, and the cap stands whether
  or not that model is free. Providers bill failed calls, so quota is counted
  per attempt by design — not a double-charge bug. The pre-check calls `limits`' `test()`,
  never `hit(cost=0)`: a zero-cost hit increments nothing, so an exhausted window still
  compares ≤ the limit and reads as open. A webpage whose parsing fails with any error, or audio
  whose transcription ends in `TranscriptionError`, never reaches `summarize_text`, which consumes
  the unit on success, so `charge_failure` consumes one instead. It counts against the daily and
  per-minute limits but never raises or sleeps: the paid work is over, and waiting would only delay
  the error reply and hold one of telebot's two worker threads. A Valkey error there is logged and
  the unit is lost, so the user still gets the reply for the original failure. Audio refused as over the upload cap
  is charged too, although nothing was sent. OpenRouter does not document whether a failed
  transcription is billed (checked 2026-12-30). Reserving a unit before the paid work is
  **rejected**: messages handled at the same moment can overshoot the daily limit, but only by as
  many as there are worker threads.
- **Retries.** Network/model calls use `tenacity` `@retry`; persistent failure
  surfaces as `RetryError`, which `handle_message` maps to a user-facing
  "try again later" message. Other mapped errors: `LimitExceededError`,
  `WebParseError`, `SubtitleError`, `PodcastAudioNotFoundError` (an episode page or feed gave no audio URL), `PodcastAudioTooLargeError`, `DownloadTooSlowError`, `ShareLinkResolveError`, `PlaylistNotSupportedError`, `LiveStreamNotSupportedError`. All exceptions except `SubtitleError` (see *Subtitle files are summarized as text*) and the last five, which are expected refusals, are sent to Sentry via `capture_exception`.
- **A streamed download's timeout is not a total.** With `stream=True`, curl_cffi's `(connect, read)`
  tuple sets a connect limit plus a stall limit (no bytes for connect + read seconds), never a cap on
  the whole transfer. So `Downloader` retries `Timeout` like a connection error: it means a stuck
  host, not a large file. The 30 s connect limit keeps three attempts against a dead host short.
  A host that keeps dripping bytes never trips the stall limit and would hold one of telebot's two
  worker threads. So every streamed request to a host a user can choose takes its `curl_options` from
  `with_total_timeout`, which sets curl's own total limit (`TIMEOUT_MS`) to the time left until a
  deadline shared by all redirects and retries: `_MAX_SECONDS` is 45 minutes in `Downloader`, 60 s in
  `UrlResolver` and `PocketCastsTranscriber`. Checking the clock between chunks instead is
  **rejected**: a gzip body of empty blocks counts as traffic but yields no chunk, and curl_cffi does
  not even return from `get` before the first one. curl does not see the DNS lookup of the SSRF
  check, and `getaddrinfo` takes no timeout, so `pin_public_url` runs it on a thread and raises
  `Timeout` at the deadline; the abandoned thread ends with the system resolver's own timeout.
  In `Downloader` the deadline also covers the episode page or feed request, and a failure too close
  to it for another attempt becomes `DownloadTooSlowError` instead of a retry.
- **A retry moves to the next proxy.** `Summarizer.summarize` builds one `proxy_rotation()` per
  YouTube request and passes it down the whole chain — `ApiBackend`, then `YtDlpBackend`, then
  `download_yt` — whose `@retry`-wrapped bodies draw `next()` on each attempt. Every attempt, across
  steps too, uses a different proxy from the last (when more than one is configured), and the pool is
  exhausted before any proxy repeats. `proxies` is a required argument on every step, so no step can
  silently fall back to a fresh rotation. `config.py` drops duplicate `PROXY` entries: a proxy listed
  twice could otherwise come up twice in a row.
  Picking a proxy with `random.choice` inside a retried body is **rejected**: an independent random
  pick repeats the failed proxy. The rotation is per request, not module-global, because telebot
  workers run concurrently.
- **Sentry events carry no summarized content.** By default the SDK attaches every frame's local
  variables to an event, and a failure on a text path (a `RetryError` after a model error, say)
  has frames holding the whole transcript, webpage text or subtitle — the `openai` SDK's own
  frames too, nested in request objects (`body`, `options`). `config.py` therefore passes
  `data_collection={"stack_frame_variables": False}`: events keep stack traces and source
  lines, but no variable values. A name-based denylist is **rejected**: it filters top-level
  names only, and a real request through the `openai` client still leaked the text through
  nested fields. `test_sentry_event_carries_no_subtitle_text` pins this with a real client on
  an HTTP 500, the SDK default as the control that does leak.
- **Logs and exceptions carry redacted URLs.** Exception messages (the whole `__cause__` chain) reach
  Sentry, and so do log records at or above `LOG_LEVEL`, while a user's link can hold a token. Pass
  any URL through `redaction.redact_url` before it enters either: it keeps scheme, host and path, and
  drops userinfo, path parameters (`;jsessionid=…`), query and fragment. The path stays because
  failures are not debuggable without it, so a secret in the path is still visible. Tavily's
  `failed_results` repeat the URL, so only their error text is kept, with any URL in it redacted.
  Text that libraries write is redacted on the way to Sentry only, by the `before_send` and
  `before_send_log` hooks in `config.py`; stdout still shows it as is, except the resolver's final
  traceback, which is redacted because `urljoin` quotes the userinfo it rejects. The hooks also cover the
  HTTP breadcrumbs the SDK records by default for every `requests` call, whatever `LOG_LEVEL` is:
  telebot puts the bot token in the path and the message text in the query. Percent-encoded and
  schemeless URLs in library text are not recognized.
- **Sentry log collection needs the integration listed.** sentry-sdk 3 no longer enables
  `LoggingIntegration` by default, so `config.py` passes `LoggingIntegration()` to `sentry_sdk.init`;
  without it stdlib `logging` records stop reaching Sentry Logs while error capture keeps working
  (pinned by `test_sentry_lists_logging_integration`). The SDK defaults apply: INFO and above go to
  Sentry Logs and breadcrumbs, and a log record never creates an issue (`event_level=None`). Issues
  come from `capture_exception` and the auto-enabled integrations (OpenAI, threading, excepthook).
  Tracing stays off (no `traces_sample_rate`), so the SDK's permissive `gen_ai` defaults never put
  prompts or model output on spans; set `data_collection["gen_ai"]` before turning tracing on.
  `logging.basicConfig(force=True)` after `init` does not unhook the integration: it patches
  `logging.Logger.callHandlers` rather than adding a root handler.
- **A failed delete is swept within hours.** `_summarize_uploaded_file` deletes
  the upload in a `finally`, whatever the model call did. A transient failure there is
  repeated by the SDK's own retries (pinned by a test, so `config.openrouter_client` must not
  be built with `max_retries=0`); a delete that still fails is logged at ERROR, the default
  `LOG_LEVEL`, with the file id. A `@retry`
  around the delete is **rejected**: it would cover no failure the SDK does not already retry
  except a 4xx, which repeating cannot fix, and its wait would hold back a summary that is
  already written. OpenRouter never expires a file, so `BotApp.run` starts
  a daemon thread that runs `OpenRouterFiles.delete_leftovers` at once and then every hour; it also
  covers a process killed between upload and delete. A sweep at startup only is **rejected**: a
  container restarted seconds after a kill would find its orphan too recent to delete. Keep it off
  the main thread, because the SDK's retries can stretch it to minutes and polling would wait. The
  sweep deletes only names that are `_NAME_PREFIX` plus a bare UUID
  (`_UPLOAD_NAME_RE`), because other applications may share the workspace, and only files over an hour old, because another
  instance of the bot may still be using a newer one. Changing the prefix, or how
  `generate_temporary_name` names a document, orphans the files uploaded under the old name. A listing that fails part-way still deletes the files found so far;
  the failure is logged and the sweep repeated an hour later.
  An upload that fails returns no id, so there is nothing to delete.
- **The `Dockerfile` uses no bind mounts.** Hosted Dockerfile builders may accept only cache mounts,
  so the uv Docker guide's `RUN --mount=type=bind` / `--mount=from=ghcr.io/astral-sh/uv` pattern can
  fail there. `uv sync` therefore runs in a separate `deps` stage and the final stage copies only
  `/opt/python` and `/app/.venv` — at the same paths, since the venv holds absolute paths and a
  symlink into `/opt/python`, and from the same `alpine` base, since its wheels are built for musl.
- **Both Docker stages use uv-managed Python, so the pinned uv decides the patch.** `uv sync
  --managed-python` fails with `No interpreter found for Python …` until the pinned
  `ghcr.io/astral-sh/uv` is a release that knows the `.python-version` patch. CI gets Python from
  uv too, with no `actions/setup-python`, and its `setup-uv` (`version: "latest"`) installs the
  newest uv, so CI can accept a patch before the Docker uv pin does (see *CI Workflows* in
  `git-guide.md`). A
  `python:*-slim` image is no alternative for `migrate`: Docker Hub publishes a patch after uv
  can download it, so the two pins would race. `migrate` is therefore a bare Debian slim image: it
  installs Python into `/opt/python` like the bot, so a non-root user can run it. It has no system
  CA store, so the stdlib's `ssl` defaults fail verification there, but uv ships its own roots and
  `modal` (gRPC and HTTP) verifies against `certifi`. A deploy step that needs the system store
  (stdlib `urllib`, a `DSN` with `sslrootcert=system`) must install `ca-certificates` first.
  `.github/renovate.json` exempts the uv image and `setup-uv` from the release-age gate and does
  not auto-merge the `.python-version` PR: merge it with, or after, the uv image pin — green CI
  does not prove the Docker build can install the patch. The uv image stays
  on `latest`.
- **Deploy steps run outside the image build.** A hosted Dockerfile builder may take build-time
  values only as `ARG`s (no `RUN --mount=type=secret`), which would store `DSN` and the Modal tokens
  as the platform's build variables. So `scripts/db.py`, `alembic upgrade head` and `modal deploy
  scripts/cron.py` run in `.github/workflows/deploy.yml` for each push to `main` still at its tip
  when the job starts, from the `DSN`,
  `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` repository secrets, and only after the tests, linting
  and type checking (re-run as reusable workflows) pass. Schema-before-code holds only if the
  hosting platform waits for that run before deploying the bot; nothing in the repo enforces it, and
  without it a release that reads a new column fails until Deploy finishes. For `compose.yaml` the
  same steps are the Dockerfile's `migrate` stage, run as a one-shot container the bot `depends_on`.
  The bot must stay the **last** stage: a platform builds it when no target is set, and BuildKit
  skips `migrate` because nothing copies from it.
- **`.dockerignore` is an allowlist.** A local checkout holds large and private untracked paths
  (`.pixi/`, agent configs, `CLAUDE.local.md`), so the context is `*` plus a `!` line for each
  path a stage `COPY`s by name; both stages list their inputs explicitly. A new file a stage
  copies from the build context needs both a `COPY` and a `!` line, or the build fails to find
  it; that includes a file the `migrate` container's deploy steps read at run time, which
  `deploy.yml` instead gets from its checkout.
- **Temp-file hygiene.** Downloads/compression write UUID-named temp files in `config.TEMP_DIR`, a
  directory in the CWD that belongs to the bot; `clean_up` removes them. A new temp file must take
  its path from `generate_temporary_name`, which creates the directory and sets its mode to 0700.
  That mode is what keeps private uploads from other local users: the files inside get the
  default umask, and yt-dlp and ffmpeg create some of them.
  The bot's user must own the directory, it must not be a symlink, and its filesystem must accept
  the mode; otherwise `generate_temporary_name` raises `PermissionError` and every download fails,
  on purpose, rather than write private files where others can read them. On macOS it also runs
  `/bin/chmod -N`, because ACL grants inherited from the parent directory survive a chmod to 0700.
  `clean_up(all_downloads=True)` deletes every file in it and nothing outside it, so a file's name
  never decides whether it goes; if the directory is a symlink, it logs an error and deletes
  nothing. `BotApp.run` sweeps before polling, because a killed process
  (SIGKILL, out of memory) skips `shutdown` and a container restarted by `restart: always` keeps
  its disk; `shutdown` sweeps again. Run only one bot per working directory: a second one would
  delete the files the first is still using. Docker and hosting platforms stop the container with
  SIGTERM, whose default action kills Python without running `finally` (and which PID 1 ignores
  outright), so `BotApp.run` maps it to SIGINT's `KeyboardInterrupt`; telebot's polling catches
  that, returns, and `shutdown` runs; `main()` suppresses the interrupt when it lands outside
  `polling()` (such as infinity_polling's retry sleep). `shutdown` first closes telebot's
  `worker_pool`, which joins each worker after its current message, because the workers are daemon
  threads and the sweep would otherwise delete their files.
- **Fragmented downloads.** `download_yt` leaves yt-dlp's `skip_unavailable_fragments` at
  its default, so a download missing a few fragments still yields usable audio. Setting it
  to `False` is **rejected**: it would turn many tolerable downloads into hard failures,
  while the rare truncated file that crashes the ffmpeg fixup is retryable — `download_yt`
  makes at most two attempts on `DownloadError` (`stop_after_attempt(2)`).
- **YouTube playlists are refused.** `classify_url` calls every https YouTube URL "youtube", so a
  playlist or channel link reaches `download_yt`, where yt-dlp by default extracts and downloads
  every video. `noplaylist` alone is not enough: it only picks the video of a `watch?v=…&list=…`
  link. The probe therefore also sets `extract_flat="in_playlist"` and `playlist_items="1"`, which
  list one entry without extracting it, and any result with `entries` raises
  `PlaylistNotSupportedError`, which is not retried. `YtDlpBackend` probes with the same options,
  because an `embed/videoseries?list=…` link passes for a video with the id "videoseries" and
  reaches it first; a playlist has no subtitles there, so it falls through to `download_yt`.
- **Running live streams are refused.** yt-dlp records a live stream until it ends, so a 24/7
  stream would hold a worker and fill the disk. `download_yt` raises `LiveStreamNotSupportedError`
  when `live_status` is `is_live`; a finished stream downloads like any video. The check is a
  `match_filter` on both the probe and the download, because each extracts the link again and a
  channel's `/live` link can go live in between. For the same reason the reply asks for a direct
  link to the recording, not for the same link again.
- **yt-dlp options are typed by `types-yt-dlp`.** Annotate every named options variable
  passed to `YoutubeDL` as `_YoutubeDLOptions`, imported under `TYPE_CHECKING` (the name exists
  only in the stubs); an inline literal is checked through the parameter type. The stubs
  declare `skip_download` as `str | None`, but yt-dlp reads it as a boolean, so `True` carries
  per-tool ignores for `ty` and pyrefly. `ty` fails on an unused ignore
  (`unused-ignore-comment = "error"`), so a stub fix surfaces in its Renovate PR.
- **YouTube transcript cooldown.** When `ApiBackend.fetch` finds no transcript in the
  default languages, it lists the video's languages and sleeps 60 s before fetching again:
  back-to-back requests get rate-limited or blocked by YouTube (youtube-transcript-api issue
  #572). The sleep is deliberate — **do not shorten or remove it**.
- **Podcast pages give the audio URL.** Observed 2026-12-10, all fetched without cookies or
  JavaScript. `classify_url` routes only episode links; a show page stays "web".
  - **Overcast** (`overcast.fm/+<id>`): the page's `<audio><source src>` (the
    selector is scoped to `<audio>`, so a `<picture><source>` cannot shadow it). The `src` can
    end in `#t=0`; libcurl never sends a fragment, so it is left on.
  - **Pocket Casts** (`pocketcasts.com/podcast/<slug>/<podcast uuid>/<slug>/<episode uuid>`,
    both ids checked as UUIDs). A share link (`pca.st/episode/<episode uuid>`) carries no
    podcast UUID, so `handle_url` expands it with `UrlResolver` before `classify_url`: it
    redirects (302, observed 2026-12-10) to the full episode URL. The quota pre-check runs
    before that request. Unless `UrlResolver.resolution` returns a "pocketcasts" episode URL,
    `handle_url` raises `ShareLinkResolveError`. If a request error cut the chain short
    (`Resolution.interrupted`, after the retries) the user is asked to try again, whichever hop
    it stopped at; otherwise (a removed episode redirects to its show page, a blocked hop, the
    redirect cap) the reply says the link does not lead to an episode. It is an expected
    refusal, so `handle_message` logs it as a warning and does not capture it in Sentry. Its
    message carries no URL. An `http://` share link is handled the same way. Falling back to "web" is **rejected**: the share page holds
    only the show notes, and their summary passed for one of the episode (seen in 2026-12, when
    a proxy dropped the TLS handshake).
    Other `pca.st` links are plain "web" links, resolved by `WebParser.parse` as usual.
    `podcast-api.pocketcasts.com/podcast/full/<podcast uuid>` redirects to a gzipped JSON
    file listing **every** episode of the podcast, each with its
    `uuid` and audio `url`. The API is unofficial; it was chosen over the episode page's
    `<a download>` link because JSON outlives a markup change.
    The transcript comes from `podcast-api.pocketcasts.com/mobile/show_notes/full/<podcast uuid>`,
    the endpoint the web player reads (larger than `podcast/full`, as it also carries show
    notes). An episode's `transcripts` lists the publisher's files from the feed's
    `<podcast:transcript>`, linked without a login.
    `PocketCastsTranscriber` keeps the entries in the first-listed entry's `language` (the
    feed puts the original first, translations after), picks one by type in the web player's
    order (VTT, SRT, JSON, HTML), and passes the file through as is, timestamps included. It decodes by BOM (UTF-16), then the `Content-Type` charset,
    then UTF-8, never lossily: a file that does not decode, like one over 5 MB
    (`_MAX_BYTES`, read streamed) or slower than `_MAX_SECONDS`, falls back to the audio download. Decoding with
    `errors="replace"` is **rejected**: an undeclared CP1251 file came out as replacement
    characters that still passed the empty-text check, so the model got no text and no
    audio fallback ran. The
    separate `pocket_casts_transcripts` entry and the episode's `has_generated_transcript` flag
    are Pocket Casts' own generated transcripts: Plus-only, and their
    `shownotes.pocketcasts.com/generated_transcripts/…` URL answers 403 without a login, so they
    are ignored. Any failure is a `FetchTranscriptError`, which falls back to the audio download.
    That fallback fetches `podcast/full` after `show_notes/full`, although the
    latter also carries the audio `url`. Sharing the first response between
    `PocketCastsTranscriber` and `Downloader` was not worth the coupling; an
    in-process cache of the list is **rejected**: a long-running bot would miss new episodes.
  - **Apple Podcasts** (`podcasts.apple.com/<cc>/podcast/<slug>/id<show>?i=<episode>`): the
    page embeds `<script id="serialized-server-data">` JSON; the node whose `adamId` equals
    `i` carries `mediaEnclosures[].streamUrl`. The official iTunes Lookup API
    (`entity=podcastEpisode`) is **rejected**: it returns at most the 200 newest episodes,
    so an older episode is not found.
  - **Publisher URLs are SSRF-checked.** The transcript and audio URLs come from the
    publisher's feed, not from the service. `PocketCastsTranscriber._fetch_public` and
    `Downloader._stream_to_file(public_only=True)` follow redirects themselves
    (`allow_redirects=False`, at most `_MAX_REQUESTS` requests), checking every hop with
    `pin_public_url` before requesting it and connecting only to the addresses it checked,
    like `UrlResolver`. A 3xx that cannot be followed (no `Location`, or not a redirect code)
    is an error, never kept as the file: curl's
    `raise_for_status` accepts 3xx. Audio hosts chain through
    tracking redirects, so checking only the first URL is not enough: the request to a
    private hop would already have been sent. An audio file over 500 MiB
    (`Downloader._MAX_BYTES`) is deleted and refused with `PodcastAudioTooLargeError`: an endless
    body would otherwise fill the disk. Pocket Casts UUIDs are lowercased before the
    episode lookup, as the API lists them in lowercase.
- **Redirects are resolved before parsing, behind an SSRF guard.** `UrlResolver.resolve` sends
  streamed, browser-impersonated GETs on one session through one proxy (bodies never read) and
  hands the parsers the final URL. It follows the chain itself (`allow_redirects=False`),
  checking **before** each request that the URL is http(s) and its host resolves only to
  globally routable addresses: a URL that fails is never requested, and the original URL is
  passed on instead. Letting curl follow the
  chain is **rejected**: it requests every hop before the final URL can be checked.
  A dropped connection or a proxy error (curl_cffi `ConnectionError`/`ProxyError`, not a
  timeout) is retried from the same hop on a new session
  through the next proxy of `proxy_rotation()`, after `_RETRY_DELAY` (1 s), up to `_ATTEMPTS`
  (3) attempts in all: a proxy that drops the TLS handshake is the usual cause. The proxy only
  changes when two or more are configured. Timeouts are not retried, so a dead site still costs
  one `_TIMEOUT` before Exa is tried, and the whole chain at most `_MAX_SECONDS`. Any other error, or the last attempt, logs a warning with
  the traceback and passes on the last hop that passed the check; a chain longer than
  `_MAX_REQUESTS` requests passes on the original URL. Failed requests do not count toward
  that cap.
- **Checked addresses are pinned.** `pin_public_url` resolves the host once and returns a
  `CURLOPT_RESOLVE` entry with the addresses it checked, so curl connects to those instead of
  resolving the name again; otherwise a DNS answer that changes in between (DNS rebinding) would
  reach an internal host. The name is looked up as written: without its trailing dot, a DNS search
  list could turn it into another host. The entry's host is `*`, so it holds however curl spells the name; that is
  correct only because redirects are off and each hop gets its own entry. `UrlResolver` sets it as
  `session.curl_options` before each request, because `Session.get` rejects a `curl_options`
  argument although the type stubs allow it. **A proxied request is not pinned**: the proxy
  resolves the name itself, and `*` could match the proxy's own host. Only `PROXY` counts here:
  the pins carry an empty `CURLOPT_PROXY`, so a direct request ignores `http_proxy` and
  `https_proxy`, which would otherwise bypass the pin, or send the proxy login to the target when
  both use the same port. A NAT64 address (`64:ff9b::/96`) is judged by the IPv4 address inside it,
  since `is_global` accepts them all. The guard therefore does not
  cover what the proxy can reach, so do not run the proxy inside the bot's private network.
- **Exa returns the whole page as plain text.** `ExaBackend` requests
  `text={"verbosity": "compact"}`: no `max_characters` cap and no `include_html_tags`, so the
  summary sees the full article, as with Tavily. A cap cut long articles mid-sentence, and HTML
  tags counted against it while adding nothing the Markdown text lacks. `compact` is Exa's
  default, passed explicitly so a change of default cannot slip in; checked on three long
  articles on 2026-10-31, `standard` and `full` returned the same text, with only extra
  `![alt](url)` image lines. Nothing bounds the text against the summary model's context: a page
  too long for it fails as an `APIError` and ends in the `RetryError` reply, accepted.
- **Every extraction is screened for block pages by JEV.** A refused parser (region block, bot
  check, login or paywall) still returns non-empty text. `WebParser` passes each backend's output to
  `BlockedPageDetector`, which asks TypeSafe's JEV one `noul` question over the first 20k characters
  (block pages are short; an uncapped extraction can overflow JEV's input). At p ≥ 0.5 the
  output is a `WebParseError`: a blocked primary falls through to the fallback, a blocked fallback
  ends in "page is not available". The check lives in `WebParser`, not a backend, so it holds
  whichever backend is primary. JEV is a decisions model served only on OpenRouter's
  `POST /api/alpha/decisions`, so it is called with a direct HTTPS request, not through `LLMClient`.
  Calibrated on 2026-09-30 against `typesafe/jev-1.13-20260917`: block pages 0.83–0.99, real pages
  (including an article *about* regional blocking) 0.01–0.03; re-checked on 2026-10-31 after Exa
  dropped HTML tags, plain and tagged text scored the same (blocks 0.98–0.99, articles 0.01); ~0.4 s and ~$0.0002 per 20k-character
  page. Settled: **fail open** (a detector error logs a warning and keeps the text), **no retry on
  a block page** (outside the backends' `@retry`), **no quota unit of its own** (a page both
  backends fail on costs one unit in all; see *Quota model*). A bare
  marketing shell with no block wording is not a block page and is not caught.
- **Transcription on OpenRouter.** `AudioTranscriber` sends the compressed Opus file to
  `microsoft/mai-transcribe-2.5` with `audio.transcriptions.create` on `config.openrouter_client`
  (multipart `POST /api/v1/audio/transcriptions`) and returns the response's `text` as is. One
  synchronous request: no upload, no polling, language auto-detected. A multipart upload is
  capped at 25 MB (25,000,000 bytes, as OpenAI's; OpenRouter docs), about 3.5 hours at `compress_audio`'s 16 kbps; a larger
  file is refused before upload. The docs' 60 s upstream timeout did not hold for
  `mai-transcribe-2`: a 2 h 25 min episode took 134–136 s and came back whole
  (2026-10-12). It has not been re-measured on `mai-transcribe-2.5`.
  **OpenRouter answers 200 at once and keeps the connection open with whitespace** while the
  model runs (observed 2026-10-12 on `mai-transcribe-2`), so a failure after that arrives as a 200 whose body has no
  `text` — the SDK raises nothing and parses it to `text=None`. `transcribe` turns that into a
  `TranscriptionError` carrying the status, the start of the body and the `X-Generation-Id`
  header, as it does for a body that is only padding or cut-off JSON. It is not retried: a rerun repeats the whole billed
  recording. **Splitting audio into chunks is rejected** by the project owner — a transcript
  comes from one request.
  Retries are the SDK's own (408/409/429/5xx and network errors, with backoff and Retry-After);
  `transcribe` adds none. Whatever `APIError` outlasts them is re-raised as `TranscriptionError`.
  **Do not let a raw `APIError` leave `transcribe`**: `Summarizer.summarize_with_document`
  retries on `APIError` and would rerun the download and the transcription.
- **Settings commands** use a one-time reply keyboard + `register_next_step_handler`
  (`_prompt_choice` → `proceed_*`) and validate against the allow-lists in `config.py`.
- **One `openai` client for every thread.** `config.openrouter_client` is the synchronous
  client, whose HTTP pool is safe to share, so every telebot worker and eval-harness thread
  uses the same one.
- **Tracing (optional), text input only.** Enabled only when `LANGFUSE_PUBLIC_KEY` and
  `LANGFUSE_SECRET_KEY` are set (`config.langfuse_client`, else `None`). `config` then imports
  `langfuse.openai`, Langfuse's drop-in for the `openai` SDK, and that import is the whole
  integration: it patches `chat.completions.create` **process-wide**, for every client, and
  records one generation per call (pinned by `test_langfuse_patches_the_openai_sdk_when_enabled`).
  Independent of Sentry; `langfuse_client.shutdown()` flushes on exit.
  - **Test activation in a fresh process through `config` alone.** Other tests import
    the drop-in themselves and mask a missing activation import. `__wrapped__` is not
    evidence of tracing: OpenAI's own argument-validation decorator sets it too.
  - **The client timeout is 30 s, not the SDK's 5 s.** The same value bounds each span-batch
    export, and a batch that misses it is dropped with one log line: an eval sweep lost three
    items that way (evals.md → *A run can lose items on the way to Langfuse*), and the bot's
    long transcripts are the same kind of payload. `LANGFUSE_TIMEOUT` overrides it.
  - **File runs are never traced.** The patch cannot be switched off per client, so
    `LLMClient.run` sends a request carrying a file part through the client's generic `post`,
    which the drop-in does not wrap. A traced file run would hold token usage and an
    `or_file_…` id in place of the content, and would enter the eval dataset harvest as a
    generation with no source. **Do not move file runs onto `chat.completions.create`.** A media
    message is traced all the same, since it is summarized from a transcript — a plain string.
  - **Cost is OpenRouter's own.** The drop-in copies `usage.cost` from the reply onto the
    generation, so the trace shows what was charged; nothing in this codebase reports cost, and
    no `usage: {include: true}` is needed.
  - **A generation's model parameters are not what was sent.** The drop-in lists its own
    defaults (`temperature: 1`, `max_tokens: Infinity`, …) for parameters the request never
    carried, and does not record `reasoning.effort`, which travels in `extra_body`. The
    thinking level is on the trace as metadata instead (next bullet).
  - **`Tracer.observe_message` opens no span**, so a message whose every model call carries an
    uploaded file produces no trace at all. It names the trace `handle_message`, tags it with
    the content type, and adds `prompt_key`, `prompt_version`, `target_language` and
    `thinking_level` as metadata — values no generation carries, kept so a trace is
    filterable and replayable as a dataset item (the model id is already on the generation). `prompt_version`
    hashes `SYSTEM_INSTRUCTION` **and** the strategy template, so editing either moves it.
  - **Prompt and content are separate parts.** `summarize_text` sends them as two text parts, not
    one concatenated string, so a trace separates the wording from the content (a multi-part text
    prompt is still text-only, so it stays traced, as two `text` parts of the user message); blank content (e.g. `AudioTranscriber.transcribe` returns
    `""` for silence or music) sends the prompt part alone, so do not assume a content part.
  - A trace spans the model call only, not the download, parse or upload around it; a retried
    `summarize_text` produces one trace per attempt.
  - **Trace-level input/output is deprecated** in Langfuse — tables, judges and exports read an
    observation instead — and SDK v5 removed its setters (`set_current_trace_io()`,
    `span.set_trace_io()`). **Never emulate them**, not even for a legacy evaluator; migrate the
    evaluator to the root observation.
  - Everything built *on top* of these traces — datasets, scorers, judges, `scripts/eval/` — is
    owned by `evals.md`.
