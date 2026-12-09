---
name: video2agent
description: >-
  Video search and understanding for local files, screen recordings, and
  platform links. Use proactively when a question is best answered by fresh,
  visual, or community-tested video — game season/patch tier lists, loadouts,
  product reviews, recipes, travel, breaking topics — as well as frontend/UI QA
  from a recording, tutorials and how-to, and work/study/life where video is
  richer than text. Also when the user asks what happens in a video, where a
  table/chart/code appears, wants a timestamped transcript or exact frames, or
  the Bilibili favorites/history/folders (writes only after explicit
  confirmation).
---

# Video2Agent

Answer from the video: transcript, on-screen text, structure, exact frames. The
model does the reasoning; this tool finds the moment when the answer depends on
seeing it.

## When video is the better source

Use `find` for questions best answered by video, including game loadouts (新赛季枪械排行、配装),
reviews and tutorials. Check the upload date and patch for time-sensitive advice.

## Call it directly

Call `video2agent` directly. Use `run_code` only when no top-level tool exists. Answer in chat unless the user asks to export.

## The eight commands

| command | returns | use when |
|---|---|---|
| `find` | Candidates (`auto` EN→YouTube / ZH→Bilibili; Douyin opt-in) | search YT/Bilibili, Douyin w/ `scope:"douyin"` or setting, library, or `url` |
| `ingest` | job id(s) | index a path/URL; `video_ids` starts the selected shortlist; `job_id` polls; `campaign_id` advances a campaign |
| `outline` | one-call index: transcript/OCR lines, keyframes, cuts, coverage (`detail:"digest"`), metadata (`overview`), visual map | first look at a video |
| `read` | compact timestamped transcript, or a 2-10 video comparison | text answer or comparison |
| `evidence` | the frame at a timestamp + its OCR text + transcript | prove a moment; the normal image path |
| `frames` | exact frames, dense window, sheet, shot candidates, OCR window | pixels the text cannot answer |
| `perceive` | number-only map: cuts, per-cell motion, ranked moments, loop, capture quality — never images | motion/UI/animation questions |
| `admin` | library, export, accounts, setup | explicit local speech setup uses `admin_action:"setup-local-asr"` |

## Workflow

### 1. Find

Use `find(query)` or preview a link with `find(url)`. Set `scope` to narrow the platforms. Pass recommended IDs in `default_selected` with `primary` and `video_ids`. Use `campaign:true` for more than one batch.

### 2. Ingest

`ingest(source)` starts a video. Wait with `job_id` + `wait_ms` (max 90s). While one video is queued or running, read the other finished videos. Use `read` when captions are ready. Ask for a frame or digest when visuals matter. Wrong speech recognition language → `ingest(language)`.

Use available titles, descriptions and chapters when speech is unavailable. Fetch frames when they can answer the question. Use `find(url, community:true)` for audience reactions and attribute those reactions separately from video evidence.

### 3. Read

`outline` (`detail:"digest"`) is the cheapest first look: a bounded index with
timestamped transcript/OCR lines, keyframes, scene cuts, and coverage. Then:

- content question → `read` (`scope:"transcript"`) with `start`/`end`; the
  reply carries `next_start_ms`, so continue instead of asking for the whole file.
- compare 2-10 videos → `read` (`scope:"compare"`) with `compare_video_ids` and
  `aspects`.
- Search across spelling and phrasing variants with 2–8 `queries` in `find(scope:"library")`.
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

- `at` + `count`: exact frames (`count:1` only when counting, reading small UI, or
  confirming an ambiguous tile). With `sheet:true`, a comma list (`at:"t1,t2,..."`,
  such as `visual_highlights.inspect_at`) packs up to 16 moments into **1** sheet.
- `start`/`end` + `sheet:true`: up to 16 tiles in **1** sheet; ranges >5s auto-cover
  the whole span instead of clamping to 5s. Always set `sheet:true` for range scans
  unless you intentionally want multiple image attachments.
- `view:"candidates"`: shot list (`include_images:true` for 1 sheet); `view:"ocr"`: OCR window.

### 5. Motion (perceive)

Use `perceive` before frames for motion and UI changes. It reports cuts, per-cell
motion, ranked `moments` (peak `t_ms`, start `onset_ms`, `cell`, `settles`),
loop state, and capture quality.

- Preview cuts and four moments with `brief:true`. For videos over 10 minutes,
  locate the moment by transcript or search and pass `start`/`end`.
- Pass `moments[].crop` to `frames(crop=...)` at the peak for visual evidence.
  Use `roi` (normalized `x,y,w,h`) for finer motion around small UI controls.
  Pass `compare_video_id` as the second video ID for a before/after diff.
- `loop.found == false` means "not detected here", not "no loop". Never call a
  video static without `regions` and `coverage`.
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
  on videos without a transcript. Stop after 2–3 full-range sheets (≤4 images)
  if the target is absent.

## References

- `references/commands.md` — arguments for each command.
- `references/evidence.md` — evidence payload fields and citation format.
- `references/visual-types.md` — what frames can and cannot answer.
- `references/dsh.md` — DSH rendering rules.
