---
name: video2agent
description: >-
  Find and inspect videos, local files and screen recordings. Use for video
  links, visual tutorials, reviews, game builds, UI QA, transcripts, timestamps,
  exact frames and Bilibili favorites/history/folders (writes need consent).
---

# Video2Agent

For local video, pass the absolute path as `video_id` to `frames`. Use `at` for
a known moment or omit times for a 10-frame overview. Reuse the returned ID.
Narrow with `start/end` and `windows`, raise `fps` for brief motion or crop for
small text. Stop when supported. For dialogue use `ingest` and `read`.

## When video is the better source

Use `find` for questions best answered by video, including game loadouts (新赛季枪械排行、配装),
reviews and tutorials. Check the upload date and patch for time-sensitive advice.

## Call it directly

Use `video2agent` for video tasks. Custom code may analyze authorized local media. Skip unrelated requests.

## The eight commands

| command | returns | use when |
|---|---|---|
| `find` | Candidates (`auto` EN→YouTube / ZH→Bilibili; Douyin opt-in) | search YT/Bilibili, Douyin w/ `scope:"douyin"` or setting, library, or `url` |
| `ingest` | job id(s) | index a path/URL; `video_ids` starts the selected shortlist; `job_id` polls; `campaign_id` advances a campaign |
| `outline` | transcript/OCR, frames, cuts (`digest`), metadata (`overview`), map, or index counts without downloads (`detail:"state"`) | first look |
| `read` | compact timestamped transcript, or a 2-10 video comparison | text answer or comparison |
| `evidence` | the frame at a timestamp + its OCR text + transcript | prove a moment; the normal image path |
| `frames` | exact frames, dense window, sheet, shot candidates, OCR window | pixels the text cannot answer |
| `perceive` | number-only map: cuts, per-cell motion, ranked moments, loop, capture quality — never images | motion/UI/animation questions |
| `admin` | library, export, accounts, setup | explicit local speech setup uses `admin_action:"setup-local-asr"` |

## Workflow

### 1. Find

Use `find(query, scope)` or `find(url)`. List Bilibili uploads with `find(creator: UID or space URL)`. Filter by `titles` (any), `after`, `before`, `sort:"views"`. `saved:true` reads a dated local list only. Repeat filters with `cursor:next_cursor` until complete or blocked. Pass `default_selected`, `primary`, `video_ids` to ingest. Multiple batches: `campaign:true`.

### 2. Ingest

`ingest(source)`: poll with `job_id` + `wait_ms` (max 90s). Read finished videos meanwhile. Use `read` once captions are ready; frames or digest for visuals. Wrong ASR language → `ingest(language)`.

Without speech use titles, descriptions, chapters or frames. Attribute audience reactions from `find(url, community:true)` separately from video evidence.

### 3. Read

`outline` (`detail:"digest"`) is the cheapest first look: a bounded index with
timestamped transcript/OCR lines, keyframes, scene cuts, and coverage. Then:

- content question → `read` (`scope:"transcript"`) with `start`/`end`; the
  reply carries `next_start_ms`, so continue instead of asking for the whole file.
- compare 2-10 videos → `read` (`scope:"compare"`) with `compare_video_ids` and
  `aspects`.
- Try 2–8 terms with `read(video_id, queries)`. Across sources, use `find(scope:"library", queries, per_video:2)`. Narrow with `video_ids` or exact `uploader`. Read context before citing.
- For order use `query`, `followed_by`, `max_gap_ms` instead of `queries`. Same video/source, first cue end to second start. Cite both.
- a zero-hit search is not proof: read `NO_MATCH`, `OCR_NOT_INDEXED`,
  `OCR_INDEX_PARTIAL`; they say whether the text was ever read.

### 3b. Short-video fast path

For speech clips under ~6 min, use the complete transcript preview when present
or call `read`. If `next_start_ms` appears,
search with `find(scope:"library")`. Use `outline(detail:"digest")` for structure,
on-screen text, or visuals (3×3 sheet + `visual_highlights`). Answer directly
when the transcript or digest suffices.

- **Tutorial to notes**: list the steps and prerequisites with timestamps. Verify settings or gestures from the frames.
- **Compare videos**: start the relevant videos together and use the same criteria for each. Cite the source and timestamp for each claim.
- **Favorites or playlists**: preview the list, pick the relevant entries, and answer from those videos. Expand an attached playlist with `find(url, playlist:true)`.

### 4. Look (evidence / frames)

`evidence` (`at`) returns frame + OCR + transcript (default 2 images; `images:0`
for text only, `1` for one picture). `frames` is for visual QA (counting, action,
colour, layout):

- `at` + `count` for exact frames. Use `count:1` for counts, small UI or unclear tiles.
- Use `sheet:true` for up to 16 moments (comma list or `visual_highlights.inspect_at`)
  or a full `start`/`end` range.
- For conflicts use `checks:[{at:"02:15,03:40",answers:["A","B"]}]` alone.
  Omit answers for a single doubt. If unlocated use a subtitle or screen text `cue`
  instead of `at`. Reuse supported facts. Cite what the tiles show.
- `view:"candidates"`: shot list (`include_images:true` for 1 sheet); `view:"ocr"`: OCR window.

### 5. Motion (perceive)

For a sequence, start with one frame sheet. For a motion survey use `perceive`
with `brief:true`. Over 10 min, set `start`/`end`. Check unresolved `peaks_ms`
in one `frames` call (`at=inspect_at`, `sheet:true`, crop small objects).

- For fast motion or sound timing, set `events:true` with up to 8s of video.
  Sound onsets cannot identify the sound. Check coverage before claiming absence.
- Use `roi` (normalized x,y,w,h) to zoom. `track:"0.5,0.5"` follows the center
  patch from the first frame, relative to roi. Verify the identity of a
  `candidate_only` path visually. Stop at lost or ambiguous matches.
- Use `compare_video_id` separately. `loop.found == false` is inconclusive.
- Caption trust is measured: `overview` reports `metrics.caption_check` (audio
  vs caption). `CAPTION_AUDIO_UNVERIFIED` means the captions could not be
  verified — say so instead of quoting them as exact.

### 6. Account and export

`admin` `account` reads Bilibili favorites, history and folders.
`admin` `douyin`: `douyin_action:"me|profile|videos|status|profiles"`; one via
`douyin_url`, 1-10 via `douyin_urls` (per-row errors), ids from `find`'s `profile_url`.
`admin` `admin_action:"export"` writes a knowledge pack only when asked.

## Hard rules

- **Never send local paths to the answer.** Use `image_urls` / `image_markdown`
  (only `image_attached: true` positions are real images); a raw path renders a
  broken placeholder.
- **Refer to the media length** when a timestamp is outside the video. A bare number in `at`/`start` means
  **seconds**; write `1234ms` or `HH:MM:SS.mmm` for milliseconds.
- **Explain failures in plain language.** Use the available evidence and share an actionable remedy when appropriate.
- **Speech setup.** Answer with available evidence first. If missing speech recognition blocks the answer, offer local (private, SenseVoice ~229 MB) or cloud (no local download). After explicit consent, call `admin` with `admin_action:"setup-local-asr"` for local, or guide the user to Settings → Cloud. Skip setup when captions or burned-in subtitles are ready, or for silent videos. Get consent before installing or opening Settings.
- **Text first, images second.** `transcript`/`search` answer most questions;
  every image costs tokens. Default `images:2`, use 0 or 1 when text suffices.
- **A picture and its text come from the same frame** — trust `ocr_frame_ms`.
- **Don't dump.** `read` is capped (default 6000 chars); `outline` is compact;
  use ranges and `next_start_ms`.
- **Visual QA.** Use `outline(detail:"digest")`, `visual_highlights.inspect_at`,
  `frames(sheet:true)`, and `count:1` zoom. Skip admin and repeated text searches
  on videos without a transcript. Find brief scenes with frames mode:"survey"
  (start/end only, ≤6 min). Check details at exact times. Sampling can miss events.
  For repeats, check later scenes. Group continuous phases and verify each ending.

## References

- `references/commands.md` — arguments for each command.
- `references/evidence.md` — evidence payload fields and citation format.
- `references/visual-types.md` — what frames can and cannot answer.
- `references/dsh.md` — DSH rendering rules.
