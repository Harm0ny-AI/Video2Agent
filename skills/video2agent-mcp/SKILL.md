---
name: video2agent
description: >-
  Video retrieval, analysis, and evidence verification via Video2Agent MCP tools.
  Use proactively whenever the user pastes or mentions a video link/ID (YouTube,
  youtu.be, Bilibili/B站/BV/av, Douyin/抖音/v.douyin.com), a local video file or
  screen recording (.mp4, .mkv, .webm, .mov), asks about video content, subtitles/字幕,
  favorites/收藏夹/likes, UI motion recordings, comparing multiple videos, or asks a
  question best answered by video tutorials/reviews/guides (e.g. game builds, product
  reviews, recipes, walkthroughs). Skip incidental mentions and unrelated tasks.
---

# Video2Agent

For a local video, pass the absolute path as `video_frames.video_id`. Add `at` for a known moment or omit times for a 10-frame overview. Reuse the returned ID. This registers the file without transcription.

- Narrow a search with `start`, `end` and `windows`. Use short ranges with `fps` for motion. Crop or inspect one frame for fine details. Stop when supported.
- For dialogue, use `video_ingest` and `video_read`. For remote videos, start with a URL or search.
- For product tests, game builds, tutorials and demos where video is the best source, try `video_discover` before a general web search.
- Reuse evidence. Custom analysis may read authorized local media. With the same Python installation and library, use `video2agent.observation.open_source(cfg, video_id, revision=state["revision"])` as a read-only context manager. A revision grants no permission. Otherwise use available evidence or frame tools.

## Choose the tools that fit the question

- `video_discover` searches YouTube, Bilibili and Douyin. Auto routes English to YouTube with Bilibili fallback, Chinese to Bilibili. Set `platform` to `youtube`, `bilibili`, `douyin`, `youtube_bilibili` or `all` on request. Use `sort="views"` or `sort="recent"`. Preview metadata, chapters and parts by URL. Use `playlist=true` for collections and `community=true` for pinned or top comments and Bilibili danmaku.
- `video_ingest(source)` indexes a link or file. Check `overview.capabilities.transcript`. For explicit registration alone use `profile="source_only"`. Poll running jobs by `job_id` with `wait_seconds` up to 90 while reading finished videos.
- `video_digest` gives transcript and OCR highlights with a contact sheet. Use `include_image=false` for text, `mode="overview"` for metadata, `map` for structure or `state` for index status without downloading. Counts alone cannot prove coverage.
- `video_read` returns timestamped text. Continue from `next_start_ms` or `next.start`. If `overview.transcript_preview_truncated == false`, use the complete preview directly unless you need pictures.
- To list a Bilibili creator's uploads, call `video_discover` with `creator` (UID or space URL) and no query. Filter with `titles` (any phrase), inclusive `after`/`before`, or `sort="views"`. Repeat filters with `cursor=next_cursor`. A partial list cannot establish a ranking. Use `saved=true` only to check the last local list and mention its age.
- `video_search` searches indexed speech, OCR and metadata. Use a primary `query` and up to 7 variants in `queries`. Across sources, set `per_video=2` for timed passages. Restrict to `video_ids`, a collection or exact `uploader` when relevant. Read the passage before citing it. Check for missing sources or incomplete coverage before concluding that no one mentioned something.
- For order use `video_search(query="price cut", followed_by="stock", max_gap_ms=30000)` without `queries`. Each later cue pairs with the most recently finished first cue in the same video and source. `gap_ms` runs from first end to second start, inclusive of zero and the maximum. Both cues must fit the requested time range. Cite both timestamps and check `truncated`.
- `video_evidence` pairs frames with OCR and speech at `at`, `start` and `end`, or `evidence_id`.
- `video_frames` accepts an overview `count` of 2–16. Use `sheet=true` for ranges and time lists, automatic with local paths. Set it to false for individual images. Pass a registered ID for shot candidates or dense OCR.
- `video_perceive` reports motion, cuts, loops and capture quality. Set a range for videos over 10 minutes. Use normalized `roi="x,y,w,h"` or compare separately via `compare_video_id`.
- `video_account` checks login and reads Bilibili folders, favorites and history or Douyin works, likes and favorites. With permission, use Bilibili `login_start` and `login_poll` or Douyin `login`.
- `video_library` lists videos, jobs and disk use. Check `doctor`, `models_status` or `cloud_status` when needed.
- `video_settings` manages non-secret preferences, speech models and cache. Local options include SenseVoice, Parakeet v3, Whisper Turbo, FireRedASR and custom Whisper models. Follow the consent rules below.

## Verify the parts that matter

- For brief events at unknown times, try `video_frames(video_id, sampling_mode="survey", start="0", end="300")` on a relevant interval up to six minutes. Sampling can miss events. Check fine details on original frames.
- For order or counts, compare events on one timeline. Inspect gaps and scene endings. Distinguish replays and phases of the same event from new occurrences.
- For conflicts, use `video_frames` with `video_id` and `checks:[{id:"sign",at:"02:15,03:40",answers:["A","B"]}]`. Omit answers for one doubt. Set `uncertain:true` for uncertain matches. Replace unknown times with a subtitle or screen text `cue`. Compare tiles and state remaining uncertainty.
- For fast changes or sound onsets use `video_perceive` directly on a local path or ID with `events=true` over at most 8 seconds. Review `events.inspect_at` with `video_frames` on one sheet. Compare the same `crop` across times. Use one original frame to read small text. Track a visible patch with `track="0.5,0.5"` for the center of the first frame or ROI. Stop at ambiguous or lost matches. Onsets alone cannot identify a sound. Check coverage before inferring absence.

## First answers

- **Tutorial to notes**: Turn the steps into timestamped notes. Check frames for settings, gestures, or values the speaker leaves out.
- **Multi-video comparison**: Start the relevant videos together, then use `video_read(compare_video_ids=...)` with shared criteria. Cite the video and time for each claim.
- **Favorites or playlists**: Read the chosen favorites folder or preview the playlist. Review the entries relevant to the question before selecting videos to read.
- **Missing speech**: Use the title, description, chapters and requested frames for an immediate partial answer. Fetch comments or danmaku with `video_discover(url=..., community=true)` when audience reactions matter. Follow the setup hint only when missing speech limits the answer.

## Hard Rules

- When a tool returns `update_hint`, answer the user first and briefly mention the new version once at the end.
  Ask before calling `video_settings(action="upgrade")`. If the update is manual, show the command in the hint.

- **Gentle setup follow-up.** Answer first with what is available. When missing speech recognition blocks the answer, ask one brief question offering local (private, no API key, SenseVoice ~229 MB) or cloud (no local download). If the user explicitly chooses local, call `video_settings(action="setup_local_asr", model="sensevoice")` directly or pass their chosen model. If they choose cloud, call `video_settings(action="open_ui", section="cloud")`. Skip the offer when captions or burned-in subtitles are ready, or there is no speech. For OCR or account hints, offer to open the relevant Settings section. Get explicit permission before installing, opening Settings, or sending a login QR code.
- **Cite exact timecodes (`HH:MM:SS`)** grounded in tool outputs; never invent timestamps or unseen slide details.
- **Be honest about unread OCR**: if OCR is pending/partial/failed or captions mismatched, say so clearly rather than claiming text does not exist.
- **Keep API keys out of chat.** With the user's permission, open Settings for private entry or other setup.
