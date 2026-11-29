# Marketplace listing copy

Prepared for **awesome-dsh-plugin** and DSH storefronts. Nothing here is published.
Claims are limited to what the repository and benchmark docs measure.

## Name

Video2Agent

## One line (EN)

Search and compare YouTube, Bilibili, Douyin, and local videos in DSH. Verify answers with timecodes and original frames.

## One line (ZH)

在 DSH 中检索与对比 YouTube、B 站、抖音和本地视频，使用时间码和原始画面核对答案。

## Short card

**EN:** Search a single library of YouTube, Bilibili, Douyin, and local videos, with timecodes that take you to the source. Compare up to ten videos in one request. The library stays on your device, and cloud recognition is optional.

**ZH:** 在同一个视频库里检索 YouTube、B 站、抖音和本地视频，通过时间码回到原片。一次最多对比十条视频。视频库保存在本机，云端识别可按需开启。

## Long description

Video2Agent gives your agent a searchable video library.

- **Cross-video search** returns matching transcript or on-screen text with timecodes.
- **Batch analysis** compares the findings, disagreements, and points of emphasis across up to ten videos.
- **Source evidence** lets you verify a claim against the original frame, transcript, and on-screen text at the same moment.
- **Optional recognition** includes local or cloud speech and on-screen text recognition. Evidence you request is shared with the model in your current conversation.
- **Optional account access** lets you read Bilibili favorites, history, folders, and additional subtitles, or view your Douyin works, favorites, and likes.
- **Shared library** lets you access your saved videos from DSH and MCP clients.

## Category

`vision`

## Topics

`dsh-plugin`, `dsh`, `deepseek-harness`, `video`, `youtube`, `bilibili`, `douyin`, `mcp`, `retrieval`, `transcript`, `ocr`, `asr`, `timestamp`, `search`, `local-first`

## Install from source

To install from the repository:

```bash
git clone https://github.com/Harm0ny-AI/Video2Agent.git
cd Video2Agent
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
video2agent setup
video2agent doctor
dsh plugin --profile web add ./packages/dsh-video2agent
```

## Media

- Card: `docs/assets/marketplace-card.png` (1200×630)
- Social preview: `docs/assets/social-preview.png` (1280×640)
- Storefront screenshots: `packages/dsh-video2agent/assets/screenshot-1..5.png`, declared in `packages/dsh-video2agent/screenshots.json`
- Icon: `packages/dsh-video2agent/assets/icon-180.png` (1:1, GitHub-hosted raw URL)

## What not to claim

Do not say “SOTA”, “best video understanding”, “full Video-MME score”, “200+ videos in production”, or “zero setup”. The measured 90-question subset, its configuration, and its confidence interval are in `docs/BENCH-VIDEOMME.md`.
