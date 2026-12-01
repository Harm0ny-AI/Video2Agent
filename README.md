<!-- mcp-name: io.github.Harm0ny-AI/video2agent -->

<p align="right">
  <b>English</b> · <a href="README.zh.md">简体中文</a>
</p>

<p align="center">
  <img src="docs/assets/hero-brand.png" alt="Video2Agent — Local-first video search and frame-verified understanding MCP server for YouTube, Bilibili, Douyin, and local videos" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Harm0ny-AI/Video2Agent/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Harm0ny-AI/Video2Agent/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/video2agent/"><img alt="PyPI" src="https://img.shields.io/pypi/v/video2agent?color=38bdf8&label=PyPI"></a>
  <a href="https://registry.modelcontextprotocol.io/v0/servers?search=video2agent"><img alt="Official MCP Registry" src="https://img.shields.io/badge/MCP_Registry-official-10b981"></a>
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-6ee7b7"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab">
</p>

<h1 align="center">Give Claude &amp; Cursor video eyes — without burning tokens.</h1>

<p align="center">
  <b>Local-first MCP server</b> that lets AI agents search and inspect 1-hour <b>YouTube talks</b>, <b>local screen recordings</b>, <b>Bilibili</b>, and <b>Douyin</b> videos. Search transcripts and on-screen text first, then pull exact source frames only when visual proof matters — using <b>~99% fewer tokens</b> than sending raw video frames to a multimodal model.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#why-video2agent">Why Video2Agent</a> ·
  <a href="#measured-performance">Measured Performance</a> ·
  <a href="#what-it-does">Capabilities</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#docs">Docs</a>
</p>

<p align="center">
  <img src="docs/assets/mcp-showcase.en.png" alt="Video2Agent MCP workflow in Cursor and Claude Code: instant captions, search hit, and on-demand verified source frame with same-frame OCR" width="900">
  <br>
  <sub><b>Text first, pixels on request</b> — captions load immediately; video downloads and exact frames are fetched only when your agent needs visual proof.</sub>
</p>

---

<h2 id="quick-start">Quick Start (30 seconds · Choose <code>uvx</code> or <code>pip</code>)</h2>

Core install is **~24 MB** (no GPU, no Docker, no heavy vision bundle required). Works with **Claude Code**, **Claude Desktop**, **Cursor**, **VS Code**, **Windsurf**, **Cline**, **Codex**, **Cherry Studio**, and **DSH**.

**One-click install:**
[Install in Cursor](https://cursor.com/install-mcp?name=video2agent&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJ2aWRlbzJhZ2VudCIsIm1jcCJdfQ%3D%3D) ([direct link](cursor://anysphere.cursor-deeplink/mcp/install?name=video2agent&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJ2aWRlbzJhZ2VudCIsIm1jcCJdfQ==)) · [Install in VS Code](https://insiders.vscode.dev/redirect/mcp/install?name=video2agent&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22video2agent%22%2C%22mcp%22%5D%7D)

### Option A — Zero-install with `uvx` (recommended if you have `uv`)

```bash
# Claude Code
claude mcp add video2agent -- uvx video2agent mcp
```

Or paste into `.cursor/mcp.json`, `claude_desktop_config.json`, or your MCP client:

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

### Option B — Standard Python with `pip` (no `uv` required)

```bash
pip install video2agent

# Claude Code
claude mcp add video2agent -- video2agent mcp
```

Or run `video2agent mcp --print-config` (or paste directly):

```json
{
  "mcpServers": {
    "video2agent": {
      "command": "video2agent",
      "args": ["mcp"]
    }
  }
}
```

**Try asking your agent right away:**
- *"Summarize this 45-minute YouTube talk with timestamps and check what the architecture slide around 14:20 says."*
- *"Compare these 3 tutorials side-by-side — where do they agree, and where do they contradict each other?"*
- *"Inspect this local `.mp4` UI screen recording and pinpoint where the layout flickers."*

> Worked on your first video? A ⭐ on GitHub helps more developers find it.

<details>
<summary><b>Optional setup: Proactive Agent Skill, Visual Settings UI, Offline ASR/OCR &amp; DSH Plugin</b></summary>

#### 1. Make agents trigger Video2Agent automatically
Some MCP clients lazy-load tool lists until prompted. Install the companion Agent Skill so **Claude Code**, **Codex**, **Antigravity**, and **DSH** proactively invoke Video2Agent whenever you share a video link or ask a video-oriented question:

```bash
video2agent setup --target all        # or claude / codex / antigravity / dsh
```

#### 2. Visual local Settings UI (no API keys in chat logs)
Configure optional cloud speech/OCR providers, download local Whisper models, check FFmpeg, change default search routing, or sign in to Bilibili/Douyin in a bilingual local web page:

```bash
video2agent ui
```

In a connected MCP client, you can also run the `open-settings` prompt or ask **"Open Video2Agent settings."**

#### 3. Optional offline speech recognition, offline OCR &amp; Douyin login
- **Subtitles first:** When a linked video has usable captions, MCP reads them immediately and defers downloading the video until frames or visual evidence are requested.
- **Offline speech recognition:** `pip install "video2agent[asr]"` (or enable in `video2agent ui`), then download a speech model in Settings (`small` is ~464 MB).
- **Offline on-screen text (OCR):** `pip install "video2agent[ocr]"` (or enable in `video2agent ui`).
- **Cloud recognition (optional):** Connect any OpenAI-compatible speech or OCR provider in `video2agent ui` (SiliconFlow preset included). Keys stay in your OS credential store, never in chat logs.
- **Optional account logins:** YouTube and local files require **no login**. Optional Bilibili QR login unlocks additional subtitles and read-only favorites/history; optional Douyin login (`pip install "video2agent[browser]"`) reads your profile, works, favorites, and likes.

#### 4. Native DSH Plugin &amp; Source Install

```bash
# Native DSH plugin (shares the same ~/.video2agent library)
dsh plugin --profile web add dsh-video2agent
```

```bash
# From source
git clone https://github.com/Harm0ny-AI/Video2Agent.git
cd Video2Agent
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .
video2agent doctor
video2agent ingest "https://youtu.be/jNQXAC9IVRw"
video2agent search "elephants"
```

</details>

---

<h2 id="why-video2agent">Why Video2Agent</h2>

Existing video tools usually fail in one of two ways: **caption-only summarizers** cannot read slides, charts, or UI state, while **frame-streaming tools** burn tens of thousands of tokens per question or silently return empty results on long videos.

| Capability | Caption-only summarizers | Frame-streaming tools | **Video2Agent** |
| :--- | :---: | :---: | :---: |
| **Video sources** | Single links | Local or single links | **YouTube + local recordings + Bilibili + Douyin** |
| **Token cost on 1h videos** | Text only (misses visuals) | Heavy per-query image dumps | **Search text first, pull exact frames on demand (~99% saved)** |
| **Source-frame proof** | No visual context | No cross-video search | **Exact frame + same-frame OCR + `HH:MM:SS` citation** |
| **Multi-video comparison** | Not supported | Not supported | **Compare 1–10 videos for consensus &amp; conflicts** |
| **Honesty on failure** | Guesses or hallucinates | Often silent empty outputs | **Explicit errors; unread frames stay marked unknown** |
| **Footprint** | Cloud SaaS | Heavy GPU / Docker stacks | **~24 MB core, CPU-first, shared local library** |

---

<h2 id="measured-performance">Measured Performance &amp; Honesty</h2>

We publish real measured numbers along with their scope and caveats — never cherry-picked full-benchmark claims.

| Measurement | Result | Scope &amp; Caveats |
| :--- | :--- | :--- |
| **Context token reduction** | **~99% fewer tokens** | Searching transcripts/OCR first and attaching only 1–6 requested source frames vs. feeding sampled frames of a full video directly to a vision model. |
| **Captioned video startup** | **Seconds** | Default MCP mode reads usable captions immediately and defers video download until visual evidence is actually requested. |
| **Long-video full indexing** | **61.2 s** for a 67-min lecture | Measured on CPU with AI captions, 1,976 transcript segments, 114 deduped frames, avg memory ~243 MB ([LONG-VIDEO-BENCH.md](docs/LONG-VIDEO-BENCH.md)). Uncaptioned long videos take longer when full speech recognition runs. |
| **Video-MME internal eval** | **87.8% (79/90)**, 0 guesses | Measured on a **90-question subset** (30 short/medium/long videos; 95% CI: 81.0%–94.6%), **not** the 2,700-question full leaderboard ([BENCH-VIDEOMME.md](docs/BENCH-VIDEOMME.md)). |

---

<h2 id="what-it-does">What It Does</h2>

### 1. First-class YouTube, local files, Bilibili &amp; Douyin
- **YouTube (`youtube.com`, `youtu.be`, Shorts, Live):** works out of the box with no login required; picks a single clean caption track to avoid rate limits and strips rolling auto-caption duplicates before indexing. Search directly with `video_discover(platform="youtube")`.
- **Local videos &amp; screen recordings (`.mp4`, `.mkv`, `.webm`, `.mov`):** indexed directly from disk without copying media files; sidecar `.srt`/`.vtt` subtitles supported.
- **Bilibili &amp; Douyin:** metadata preview, cross-platform search, full indexing, and optional account sign-in for favorites, likes, history, and creator lists.
- **Smart search routing (`auto`):** English queries search YouTube (with a quick fallback to Bilibili if unreachable); Chinese queries search Bilibili. Change anytime in `video2agent ui`.

### 2. 11 focused MCP tools with inline visual evidence
`video_ingest`, `video_digest`, `video_read`, `video_search`, `video_evidence`, `video_frames`, `video_perceive`, `video_discover`, `video_library`, `video_account`, and `video_settings`. Contact sheets (3×3 grids), exact source frames, and login QR codes return natively as inline images in supporting MCP clients.

### 3. Batch comparison &amp; UI motion analysis
- **Compare 1–10 videos side-by-side:** surface consensus, contradictions, and unique points across tutorials, reviews, or interviews.
- **UI &amp; motion recordings (`video_perceive`):** measure shot cuts, motion peaks, and looping cadence numerically before pulling a single frame.

### 4. Honest about gaps
Every citation binds to the exact frame returned (`HH:MM:SS`). Unread on-screen text stays explicitly marked unknown rather than guessing, out-of-range timestamps return clear errors, and caption tracks that mismatch the audio fall back cleanly to speech recognition.

---

<h2 id="how-it-works">How It Works</h2>

![How Video2Agent works](docs/assets/architecture.en.svg)

- **Shared local state:** MCP servers, CLI commands, `video2agent ui`, and the DSH plugin share the same local index and credentials under `~/.video2agent`.
- **Automatic media tools:** FFmpeg and FFprobe are prepared on demand (including native Apple Silicon builds) when media processing first needs them.
- **Bounded media cache:** A 20 GB default media cache limit keeps disk usage predictable while preserving your searchable text library.

---

<h2 id="docs">Docs</h2>

- [Architecture &amp; design invariants](docs/ARCHITECTURE.md)
- [Video-MME 90-question subset report](docs/BENCH-VIDEOMME.md)
- [Long-video runtime &amp; memory benchmark](docs/LONG-VIDEO-BENCH.md)
- [Limits, budgets &amp; known failure modes](docs/LIMITS.md)
- [Bilibili subtitles &amp; account notes](docs/BILIBILI-SUBTITLES.md)
- [DSH Plugin Marketplace listing](https://awesome-dsh-plugin.com/p/Harm0ny-AI/DSH-Video2Agent--packages-dsh-video2agent/)

## Contributing

Issues, workflow ideas, and PRs are welcome — jump into [Discussions](https://github.com/Harm0ny-AI/Video2Agent/discussions) or read [CONTRIBUTING.md](CONTRIBUTING.md). Before opening a PR, run:

```bash
python -m unittest discover -s tests -q
ruff check src tests --select E,F,I --ignore E501
node tests/test_plugin_card.mjs
node tests/test_plugin_manifest.mjs
node tests/test_plugin_host_settings.mjs
node tests/test_plugin_campaign.mjs
node tests/test_plugin_dock_state.mjs
```

## License

Apache-2.0. Third-party notices are in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).

<p align="center"><sub>If Video2Agent saved you from scrubbing another 1-hour timeline, a ⭐ helps more developers discover it.</sub></p>
