---
name: video2agent
description: >-
  Video retrieval, analysis, and evidence verification via Video2Agent MCP tools.
  Use proactively whenever the user pastes or mentions a video link/ID (YouTube,
  youtu.be, Bilibili/B站/BV/av, Douyin/抖音/v.douyin.com), a local video file or
  screen recording (.mp4, .mkv, .webm, .mov), asks about video content, subtitles/字幕,
  favorites/收藏夹/likes, UI motion recordings, comparing multiple videos, or asks a
  question best answered by video tutorials/reviews/guides (e.g. game builds, product
  reviews, recipes, walkthroughs). Call `video_*` MCP tools instead of web search
  or shell scripts.
---

# Video2Agent (MCP Workflow)

Give answers grounded in the actual video: transcript/captions, on-screen text (OCR), structure, motion metrics, and exact source-frame screenshots.

## Proactive Trigger Rule

Whenever a request involves **YouTube**, **Bilibili (B站)**, **Douyin (抖音)**, local video files/screen recordings, video favorites/history, timestamps, or visual/video topics, call Video2Agent MCP tools directly instead of guessing from memory or running ad-hoc shell/curl commands.

Even when the user does not explicitly mention "video", if a question is best answered by fresh, visual, or community-tested videos — **product/hardware reviews & benchmarks (e.g. GPU/phone comparisons)**, **game tier lists/loadouts/patches**, **tutorials**, **recipes**, or **live demos** — call `video_discover` proactively before falling back to generic web search.

## Tool Map (11 MCP Tools)

- `video_discover`: Search YouTube, Bilibili, or Douyin (`platform="auto"` by default routes English → YouTube w/ fast fallback to Bilibili, Chinese → Bilibili; set `"youtube"`, `"bilibili"`, `"douyin"`, `"youtube_bilibili"`, or `"all"` when requested; pass `sort="views"` for most-played/popular videos or `sort="recent"` for latest uploads in **one** call), or pass `url` to preview metadata without downloading.
- `video_ingest`: Index any YouTube/Bilibili/Douyin link or local file (`wait_seconds` up to 90; poll `job_id` if `state="running"`).
- `video_digest`: First look at an indexed video — returns timestamped transcript/OCR outline + a 3×3 contact sheet (`mode="digest"`), metadata (`mode="overview"`), or visual structure (`mode="map"`).
- `video_read`: Read compact timestamped transcript lines (`start`/`end` + `next_start_ms`), or compare 2–10 videos side-by-side (`compare_video_ids`).
- `video_search`: Full-text search across indexed transcripts, OCR, and metadata (supply 2–8 query variants in `queries` so ASR wording differences never cause false misses).
- `video_evidence`: Fetch exact video frame(s) paired with transcript and OCR at the same timestamp (`at`, `start`/`end`, or `evidence_id`).
- `video_frames`: Extract raw frames/crops (`mode="frames"`, always pass `sheet=true` for ranges/multi-`at`), visual shot candidates (`mode="candidates"`), or dense OCR (`mode="ocr"`).
- `video_perceive`: Number-only shot cuts, motion peaks, loop detection, and capture-quality metrics (no images; videos >10 min require `start`/`end`).
- `video_account`: Check Bilibili/Douyin login status, show inline Bilibili login QR (`login_start` / `login_poll`), open Douyin browser login (`login`), and read Bilibili folders/favorites/history or Douyin works/likes/favorites.
- `video_library`: List indexed videos, check jobs, disk stats, run environment `doctor`, or inspect `models_status` / `cloud_status`.
- `video_settings`: Inspect or update non-secret preferences (`search_platform`, `douyin_search`, `cloud_asr`, `cloud_ocr`, `asr_model`, `cache_days`, `cache_limit_gb`), download/uninstall local Whisper models, clean expired cache, or launch the local Settings Web UI (`action="open_ui"`).

## Standard Workflow

1. **Discover / Preview** (optional): For keyword requests, call `video_discover(query, platform="auto")`. Pass `sort="views"` when asked for popular/top-played videos or `sort="recent"` for newest uploads (avoid fetching huge `limit=20` dumps repeatedly). Pass `url` to `video_discover` if the user wants title/duration before indexing.
2. **Ingest**: Call `video_ingest(source)`. If `media_state="deferred"`, subtitles are ready and visual tools will fetch the original when needed. Pass `media="full"` to prepare the original and visual index up front. Poll `job_id` if the video stays `running`.
3. **Read Text First**:
   - **Short-video fast path**: If `video_ingest` already returned `overview.transcript_preview_truncated == false`, the full transcript is already in `overview.transcript_preview` — answer directly without redundant `video_digest`/`video_read` calls unless you need visual frames.
   - Other speech-focused clips (<6 min): use `video_read(video_id)` or `video_digest(video_id, include_image=false)` for a text-only digest.
   - General / visual videos: `video_digest(video_id)` gives transcript/OCR highlights + a 3×3 contact sheet.
   - Keyword lookup: `video_search(query, queries=[...])`.
4. **Verify Pixels On Demand**: Only call `video_evidence` or `video_frames(..., sheet=True)` for timestamps where reading charts, UI, code, or actions matters.
5. **Motion / UI Recordings**: Call `video_perceive` before extracting dense frames.

## Hard Rules

- **Gentle setup follow-up.** When a tool returns a `setup_hint` for missing subtitles or speech recognition, unavailable OCR, or a signed-out Bilibili or Douyin account, answer first with what is available. End with one brief question asking whether the user wants you to open Settings (`video_settings(action="open_ui", section=...)`) to unlock the capability. Never open Settings or send an expiring login QR code in chat without the user's explicit permission.
- **Cite exact timecodes (`HH:MM:SS`)** grounded in tool outputs; never invent timestamps or unseen slide details.
- **Be honest about unread OCR**: if OCR is pending/partial/failed or captions mismatched, say so clearly rather than claiming text does not exist.
- **Never ask for API keys in chat**: if the user wants to configure a SiliconFlow / OpenAI-compatible API key, install Playwright/OCR, or change advanced preferences, call `video_settings(action="open_ui")` to open the local `127.0.0.1` Settings Web UI (or instruct them to run `video2agent ui`).
