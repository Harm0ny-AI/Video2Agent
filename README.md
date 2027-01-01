<!-- mcp-name: io.github.Harm0ny-AI/video2agent -->

<p align="right"><b>English</b>　/　<a href="README.zh.md">简体中文</a></p>

<p align="center"><img src="docs/assets/video2agent-hero.svg" width="100%" alt="Video2Agent · video frames slide into an open book"></p>

<h1 align="center">Let your agent understand online videos</h1>

<p align="center">Search <b>YouTube, Bilibili and Douyin</b> and analyze videos in batches.<br>Compare reviews, study a creator’s work and check quotes against the original clips.</p>

<p align="center"><b>Install</b>　<a href="#quick-start">Codex &amp; Claude Code</a> &nbsp;·&nbsp; <a href="https://cursor.com/install-mcp?name=video2agent&amp;config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJ2aWRlbzJhZ2VudCIsIm1jcCJdfQ%3D%3D">Cursor</a> &nbsp;·&nbsp; <a href="https://insiders.vscode.dev/redirect/mcp/install?name=video2agent&amp;config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22video2agent%22%2C%22mcp%22%5D%7D">VS Code</a> &nbsp;·&nbsp; <a href="https://awesome-dsh-plugin.com/p/Harm0ny-AI/Video2Agent--packages-dsh-video2agent/">DeepSeek Harness</a></p>

## Start with a question, even if you don’t have a link

> I’m new to voice acting. Find three beginner lessons on YouTube. Which one gets me practicing out loud first? Recommend one and link me to the first exercise.

Your agent can search for candidates, read the captions and watch the demonstrations to compare what each instructor teaches. You can also ask it to search Bilibili for tutorials or Douyin for short clips.

## From 308 uploads to three videos worth watching

> Check [this Bilibili creator’s uploads](https://space.bilibili.com/509330030) from the first half of 2026. How many titles contain “实习” (internship)? Show me the three most viewed.

We tested this on a saved list of **308 public uploads**. **16 matched.** Here are the top three, with the titles translated from Chinese.

| Video | Published | Views when collected |
| :-- | :-- | --: |
| [Taking time off during an internship](https://www.bilibili.com/video/BV1Jy5T64EFW/) | 2026-05-12 | 32,845 |
| [Why big tech companies don’t offer interns full-time jobs](https://www.bilibili.com/video/BV1f1V26NESj/) | 2026-06-03 | 25,291 |
| [Why big tech companies turn down unpaid interns](https://www.bilibili.com/video/BV1tTEc6AEWe/) | 2026-06-04 | 21,230 |

Your agent can filter the upload list without downloading the videos. Then ask it to watch just the ones you picked.

> Watch those three together. Quote each opening line, compare how the creator gets your attention, and list the advice for interns with links and timestamps.

## Compare several videos at once

| Task | Try asking |
| :-- | :-- |
| Compare reviews | Find three YouTube reviews of the same laptop. Put the battery results next to the test conditions. What could explain the differences? |
| Study short videos | Look at these five Douyin favorites. What do viewers see and hear in the first three seconds of each? |
| Check competing advice | Which speakers in my library recommend naming a price up front, and who says to wait? Give me one quote and source for each. |

In DeepSeek Harness you can queue **1–10 videos per batch**. Search across videos already in your library, narrow the search to one creator, or pick a few recordings. Sign in to the relevant platform to read private favorites.

## Give your agent a bug recording and find the step that triggered it

> Watch this Excalidraw recording. The yellow rectangle started behind the pink ellipse. Did it move in front when I grouped the shapes or when I dragged them?

Astra got a 25-second recording with no timestamps to guide it. It called Video2Agent three times. Each call returned a grid of frames labeled with their times.

1. **See the whole sequence.** Video2Agent put 12 frames on one sheet. Astra spotted a change in the stacking order between the start and the end.
2. **Focus on the canvas.** Astra picked 16 moments and asked the plugin to crop out the surrounding interface. The rectangle was already in front before the group moved left.
3. **Zoom in on the overlap.** Astra asked for close-ups from 15.30 to 15.52 seconds. The stacking order flipped just as a single selection box appeared around the two shapes.

**Grouping changed the stacking order.** The first two frames from the original recording are just 40 milliseconds apart. The group moves left several seconds later.

| **15.48 s** · Before grouping | **15.52 s** · Grouped, yellow in front | **19.80 s** · Group moves left |
| :--: | :--: | :--: |
| ![Pink on top](docs/assets/layers-1548.png) | ![Yellow on top](docs/assets/layers-1552.png) | ![Group moves left](docs/assets/layers-1980.png) |

**To reproduce it, stop before dragging.** Overlap the green diamond, pink ellipse and yellow rectangle in that order from front to back. Select only the diamond and rectangle, group them, then check whether the rectangle covers the ellipse.

[Original Excalidraw issue and recording](https://github.com/excalidraw/excalidraw/issues/9960) · [How three tools handled this clip](docs/screen-recording-study.md)

## What’s new in 0.10.0

- **Compare two states of the same screen.** On recordings up to a minute long, the overview can suggest a pair of moments to compare. Ask the agent to zoom in on a counter or button.
- **Keep both sides of a cut.** When a slide changes, the index gives priority to frames around the transition. On 16 held-out clips, we checked 111 transitions with requests 100 ms before and after each one. Correct pairs rose from 18 to 38. [See the frame test](docs/screen-recording-study.md#frames)
- **Find two quotes in order.** “Where did they say ‘price cut’ and then ‘in stock’ within 30 seconds?” Each match includes both quotes, their timestamps and the gap. Both passages must come from the same video and text source.

<a id="quick-start"></a>

## Install

Use Python 3.11 or later. A CPU is enough. If you already have `uv`, pick your client below.

**Codex**

```bash
codex mcp add video2agent -- uvx video2agent mcp
```

**Claude Code**

```bash
claude mcp add video2agent -- uvx video2agent mcp
```

Reopen your client, paste a video link and ask for three key moments with timestamps.

<details>
<summary>Other MCP clients, pip and source installs</summary>

For clients that use mcpServers, add the following entry.

```json
{
  "mcpServers": {
    "video2agent": {
      "command": "uvx",
      "args": ["video2agent", "mcp"]
    }
  }
}
```

Without uv, install the Python package and copy the configuration printed by the second command.

```bash
python -m pip install video2agent
video2agent mcp --print-config
```

For a source install, run these commands in a virtual environment.

```bash
git clone https://github.com/Harm0ny-AI/Video2Agent.git
cd Video2Agent
python -m pip install -e .
video2agent doctor
```

</details>

### DeepSeek Harness

Install **Video2Agent** from the [DSH Plugin Marketplace](https://awesome-dsh-plugin.com/p/Harm0ny-AI/Video2Agent--packages-dsh-video2agent/). Paste a link to preview the cover, title and duration. Follow progress and inspect frames in the conversation. Queue 1–10 videos at a time.

<p align="center"><img src="docs/preview-shot.png" width="710" alt="A real DSH conversation in Chinese with six video frames and the agent’s analysis"></p>

<details>
<summary>Local settings, account sign-in and command line</summary>

Run `video2agent ui` or ask your agent to open Video2Agent settings. Choose a local speech model, set how to read captions, sign in to Bilibili or Douyin, or enable optional cloud services. Some profiles, favorites and watch histories require sign-in.

```bash
video2agent doctor
video2agent ingest "https://youtu.be/jNQXAC9IVRw"
video2agent search "elephants"
```

Run `video2agent setup --target codex` to install the companion Skill and help your agent recognize video tasks. Other targets include `claude`, `antigravity` and `dsh`.

</details>

## Same Astra, three video tools

We gave GPT‑6.3 Astra six real software bug recordings. All three setups got all 30 checks right. With the Video2Agent 0.10 preview, Astra finished sooner on five of six tasks and spent **41.8% less time from first video call to answer** across the six tasks than with OpenAI’s video tool.

| Video tool | Checks | Calls | First call to answer, six tasks combined |
| :-- | --: | --: | --: |
| Video2Agent 0.9.0 | 30/30 | 16 | 98.56 s |
| Video2Agent 0.10 preview | 30/30 | 17 | 99.19 s |
| OpenAI Video Understanding | 30/30 | 30 | 170.39 s |

<details>
<summary>Startup time, token counts and test conditions</summary>

| Tool | Incl. startup (s) | Tool time (s) | Total tokens | Uncached input + output |
| :-- | --: | --: | --: | --: |
| Video2Agent 0.9.0 | 272.14 | 19.31 | 482,951 | 131,535 |
| Video2Agent 0.10 preview | 266.17 | 19.53 | 502,619 | 125,210 |
| OpenAI Video Understanding | 335.00 | 48.88 | 702,473 | 120,736 |

We set five checks per recording and ran each setup once per task, for 18 independent sessions. The model could inspect the picture only, with up to six tool calls. Time from first call to answer includes reasoning. The two V2A versions finished less than a second apart in combined reading time. OpenAI used the fewest uncached input and output tokens.

[All six recordings, per-task timings and scoring](docs/screen-recording-study.md)

</details>

<a id="lvbench"></a>

### How much does a second look help Flash?

“What word is printed inside the ceramic cup?” With evenly spaced frames, Flash saw the cup at 19:40 and answered *Flower*. With Video2Agent it went back six seconds and read **FROZEN** on the rim. [See the cup at 19:34](https://www.youtube.com/watch?v=jp2M1hIEtsk&t=1174s)

On an internal LVBench subset of eight long videos and 118 questions, DeepSeek V4.1 Flash Max got 68 right with 256 evenly spaced frames per video. With transcript search, frame selection and replay, it got **91 right**. Accuracy went from 57.63% to 77.12%. These eight videos were used during development, and the two setups had access to different evidence.

[Results by video](docs/long-video-evidence.md) · [Flash and Astra on the same three short clips](docs/video-comparison-070.md)

## What stays local? What reaches the model?

Video2Agent searches available captions locally and reads the relevant footage when a question calls for frames. If captions are missing, it can transcribe speech or read subtitles from the picture. Local MP4, MOV, MKV and WebM recordings can also use adjacent SRT and VTT files.

MCP, the command line and DSH share a library under `~/.video2agent`. Your agent receives the text and frames returned by its tools. If you use a hosted model, that content goes to its provider. Optional cloud transcription or text recognition sends the relevant audio or images to the provider you select.

<details>
<summary>How processing and caching work</summary>

![From a video to a replayable passage](docs/assets/architecture.en.svg)

Media tools are prepared on first use. The media cache defaults to a 20 GB limit. Clearing cached media keeps indexed text searchable. Replaying frames requires access to the original footage.

</details>

## Docs and feedback

[Known limitations](docs/LIMITS.md) · [Long-video performance](docs/LONG-VIDEO-BENCH.md) · [Video-MME subset](docs/BENCH-VIDEOMME.md) · [Bilibili captions](docs/BILIBILI-SUBTITLES.md) · [Architecture](docs/ARCHITECTURE.md) · [Changelog](CHANGELOG.md)

Found a missed frame or a timestamp that lands too late? [Open an issue](https://github.com/Harm0ny-AI/Video2Agent/issues) with a shareable clip, your question and the expected time. You can also [discuss workflows](https://github.com/Harm0ny-AI/Video2Agent/discussions) or [contribute](CONTRIBUTING.md).

[Apache 2.0](LICENSE) · [Third-party notices](THIRD_PARTY_LICENSES.md)
