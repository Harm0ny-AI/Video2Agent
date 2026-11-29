<p align="right">
  <a href="README.md">English</a> · <b>简体中文</b>
</p>

<p align="center">
  <img src="docs/assets/hero-brand.svg" alt="Video2Agent — 让 Agent 拥有视频检索和理解能力，支持 MCP、DSH 插件与 CLI" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Harm0ny-AI/Video2Agent/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Harm0ny-AI/Video2Agent/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-6ee7b7"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776ab">
  <img alt="MCP compatible" src="https://img.shields.io/badge/MCP-compatible-10b981">
  <a href="https://github.com/topics/dsh-plugin"><img alt="DSH plugin" src="https://img.shields.io/badge/DSH-plugin-60a5fa"></a>
  <img alt="Local-first" src="https://img.shields.io/badge/local--first-8b5cf6">
</p>

<h1 align="center">让 Agent 拥有视频检索和理解能力。</h1>

<p align="center">
  想要Agent获得视频检索和理解能力？欢迎选择Video2Agent！一键安装，让Agent获取顶尖视频理解能力，并获取网络视频作为信息源。支持 <b>YouTube、B 站、抖音与本地视频</b>，既可通过标准 <b>MCP</b> 接入 Claude / Cursor / Codex / Cherry Studio，也可作为原生 <b>DSH 插件</b> 或命令行使用。读收藏夹、看长视频、多条对比，答案都能回原片核对（<b>Video-MME 87.8%</b>，省 <b>~99%</b> tokens）；默认本地优先，云端识别与平台登录按需开启。
</p>

<p align="center">
  <a href="#mcp-快速接入">MCP 快速接入</a> ·
  <a href="#内置本地设置页">内置设置页</a> ·
  <a href="#更快更全面更省">实测</a> ·
  <a href="#它能做什么">它能做什么</a> ·
  <a href="#dsh-插件与命令行安装">DSH 与 CLI</a> ·
  <a href="#工作原理">工作原理</a> ·
  <a href="#文档">文档</a>
</p>

<p align="center">
  <img src="docs/assets/demo/video2agent-demo.gif" alt="真实录制：视频输入、处理、回答" width="860">
  <br>
  <sub>实录；等待部分已压缩。</sub>
</p>

<p align="center"><sub><b>1 贴链接</b> → <b>2 处理</b> → <b>3 提问并回原片核对</b></sub></p>

---

<h2 id="mcp-快速接入">MCP 快速接入（Claude / Cursor / Windsurf / Cline / Codex / Cherry Studio）</h2>

用 `uvx video2agent mcp` 无需预先安装即可启动，适合直接使用视频字幕，也可按需配置云端语音识别和 OCR。在 MCP 客户端中添加以下配置，即可与 DSH 插件及命令行共享本地视频库。

[在 Cursor 中安装](https://cursor.com/install-mcp?name=video2agent&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJ2aWRlbzJhZ2VudCIsIm1jcCJdfQ%3D%3D)（[直链](cursor://anysphere.cursor-deeplink/mcp/install?name=video2agent&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJ2aWRlbzJhZ2VudCIsIm1jcCJdfQ==)） · [在 VS Code 中安装](https://insiders.vscode.dev/redirect/mcp/install?name=video2agent&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22video2agent%22%2C%22mcp%22%5D%7D)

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

**Claude Code** 一行命令接入：

```bash
claude mcp add video2agent -- uvx video2agent mcp
```

需要长期使用时，可以运行 `uv tool install video2agent` 或 `pip install video2agent`，再用 `video2agent mcp --print-config` 获取可直接复制的接入配置。两种安装方式都支持在 `video2agent ui` 中一键启用本机语音识别、本机 OCR 和抖音登录所需的浏览器组件。若要一次安装离线语音识别和 OCR，请运行 `uv tool install "video2agent[asr,ocr]"` 或 `pip install "video2agent[asr,ocr]"`，再到设置中下载语音模型。

### 安装配套 Skill，让 Agent 主动调用 MCP 工具

不少 MCP 客户端默认按需懒加载工具列表；运行下面命令安装配套 Agent Skill，可让 **Claude Code、Codex、Antigravity 和 DSH** 在看到视频链接、平台名或视频类问题时主动触发 Video2Agent：

```bash
video2agent setup --target all        # 或指定 claude / codex / antigravity / dsh
```

搜索默认使用 **自动路由（`auto`）**：英文提问优先搜 YouTube（直连不可达时快速自动回退 B 站），中文提问优先搜 B 站（不会卡在海外超时）；也可随时在 `video2agent ui` 或 DSH 设置页切换「默认搜索平台」。

### 内置本地设置页（MCP 用户也能可视化配置）

没有 DSH 界面？MCP 用户只需运行：

```bash
video2agent ui
```

在已接入的 MCP 客户端中，可使用 `open-settings` 提示词，或直接说 **「打开 Video2Agent 设置页」**。中英双语设置页会在本地浏览器打开，可配置云端识别、下载本机模型、登录 B 站或抖音，以及调整检索与缓存设置。API Key 保存在本机，不会进入对话记录。

---

### 为什么选择 Video2Agent

| 对比维度 | 纯文字字幕总结 | 单图分镜类插件 | **Video2Agent** |
| :--- | :---: | :---: | :---: |
| **覆盖平台** | 仅单条链接 | 仅单条链接 | **YouTube + B 站 + 抖音 + 本地视频** |
| **接入方式** | 单一界面 | 单一插件 | **全端 MCP 客户端 + DSH 插件 + CLI** |
| **多条对比** | 不支持 | 不支持 | **1–10 条批量对比共识与分歧** |
| **原片核对** | 无画面信息 | 无跨片全文检索 | **先搜文字与时间码，按需取原帧+同帧文字** |
| **本地与用量** | 仅文字 | 按次看图消耗较高 | **本地优先入库，省 ~99% tokens（Video-MME 87.8%）** |

---

## 把收藏夹与长视频变成知识库

B 站收藏夹、抖音收藏和喜欢、YouTube 稍后再看里的长视频和教程，收藏时觉得有用，真要找时却翻不到、看不完、记不住。

Video2Agent 先把视频读一遍——字幕与语音转写、画面上的字（OCR）、场景、关键画面——存成你自己的本地知识库。然后你只负责问：

- **“这条到底讲了什么？”** → 几分钟读完，带时间码和 3×3 概览图；
- **“第 12 分钟那张表写了什么？”** → 原帧 + 同一帧上的文字，不靠猜；
- **“这几条哪条讲得最全？”** → 1–10 条批量对比，共识和分歧都列出来。

---

## 更快、更全面、更省

一条视频：**2m09s** 做出 8 行速查表 + 6 张原片截图；走网页要 **2m26s**。信息源 **4 类**，纯文字只有 **1 类**；比视频大模型少 **~99%** tokens。

![更快、更全面、更省](docs/assets/task-fit.png)

## Video-MME 排行

在 [llm-stats](https://llm-stats.com/benchmarks/video-mme) 2026-11 的 Video-MME 全量榜（2,700 题）上，橙色那行是 **Video2Agent\* 87.8**（4.1 Flash Max），与前沿模型同榜；\* 表示 [90 题子集](docs/BENCH-VIDEOMME.md)。

![Video-MME 全量排行与本插件 90 题子集](docs/assets/videomme-compare.png)

## 它能做什么

### 1. 全面支持 YouTube、B 站、抖音与本地视频

- **YouTube（`youtube.com`、`youtu.be`、Shorts、Live）**：无需登录即可直接使用；智能挑选单条最佳字幕轨，避免多语言并发触发限流，并自动去重滚动字幕，同时支持通过 `video_discover(platform="youtube")` 搜索。
- **B 站（`bilibili.com`、`BV`/`av`、`b23.tv`）与抖音（`douyin.com`、`v.douyin.com`）**：支持预览、完整入库、跨片搜索以及可选账号登录（读写 B 站收藏夹与抖音作品/收藏/喜欢列表）。
- **本地视频文件**：直接对本机视频与配套 `.srt`/`.vtt` 字幕建索引，无需重复拷贝原片。

### 2. 给 Agent 的视频信息源

同一份视频库既是 MCP 工具库，也是 DSH 中的 `video2agent` 工具 + `/video` 命令：Agent 在回答前先检索视频库并回溯原片帧与时间码。所有数据与凭据统一保存在 `~/.video2agent`，各端互通。

### 3. 批量对比与运动分析

- 一次处理 1–10 条视频，横向对比教程、评测、访谈中的共识、分歧与遗漏点；
- 支持纯数值化的切镜、运动峰值与循环节奏分析，用于长课程、UI 动效和操作录屏。

### 4. 准确到帧，不装懂

- 核对 B 站字幕质量，异常时自动回退语音转写；引用画面时图与文字必定来自同一帧；未读 OCR、读取失败与时间码越界均如实说明。

## 本地、云端与账号

- **优先读取字幕。** 视频链接有可用字幕时，MCP 的默认模式 `media="auto"` 会立即读取字幕，等到需要原片截图或画面证据时才下载视频。没有可用字幕时，可用语音识别生成转写。
- **本机离线识别按需启用。** 可运行 `pip install "video2agent[asr]"`，或在 DSH 设置与 `video2agent ui` 中选择「启用本地识别」，随后按需下载语音模型（`small` 约 464 MB）。本机 OCR 也可单独安装（`pip install "video2agent[ocr]"`）。
- **云端可选。** 可接入任意兼容 OpenAI 接口的 ASR/OCR 服务（内置 SiliconFlow 预设，支持免费额度，国内站注册可获得赠金）。API Key 在 Windows 使用 DPAPI、macOS 使用钥匙串、Linux 使用 `0600` 文件存储，也可通过 `SILICONFLOW_API_KEY` 环境变量提供。
- **账号登录可选。** YouTube 与本地视频无需登录；B 站支持 MCP 对话内扫码与设置页扫码（解锁 CC/AI 字幕与只读收藏/历史）；抖音支持设置页/CLI 打开浏览器登录（需 `pip install "video2agent[browser]"`）。

<h2 id="dsh-插件与命令行安装">DSH 插件与命令行安装</h2>

**环境要求** · Python 3.11+。核心安装下载约 24 MB，占用不到 100 MB 磁盘空间，不包含 OpenCV 或 Whisper。首次需要处理音视频时，Video2Agent 会按需准备 FFmpeg 和 FFprobe，也可自行安装。

```bash
# 安装 CLI 与 MCP 服务
pip install video2agent

# 启动本地可视化设置页
video2agent ui

# 安装原生 DSH 插件
dsh plugin --profile web add dsh-video2agent
```

### 从源码安装或参与开发

```bash
git clone https://github.com/Harm0ny-AI/Video2Agent.git
cd Video2Agent

python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .

video2agent setup          # 把 Skill 安装到 ~/.dsh/skills
video2agent doctor
video2agent ui --no-open
video2agent ingest "https://youtu.be/jNQXAC9IVRw"
video2agent search "elephants"
```

## 工作原理

![Video2Agent 工作原理](docs/assets/architecture.svg)

## 截图

**单条视频的详细分析**

![单条视频的详细分析](docs/preview-shot.png)

**B 站 / 抖音登录**

![B 站和抖音登录卡片](docs/settings-page-shot.png)

深色社交分享图和插件市场卡片在 [`docs/assets/`](docs/assets)。

## 文档

- [架构与设计约束](docs/ARCHITECTURE.md)
- [基准方法与逐题结果](docs/BENCH-VIDEOMME.md)
- [限制与已知问题](docs/LIMITS.md)
- [插件基准：接口、延迟与轮询](docs/PLUGIN-BENCH.md)
- [长视频实测](docs/LONG-VIDEO-BENCH.md)
- [B 站字幕与登录](docs/BILIBILI-SUBTITLES.md)
- [CLI 命令参考](docs/ARCHITECTURE.md) · `video2agent --help`

## 插件市场

原生 DSH 插件（`dsh-video2agent`，分类 `vision`），已上架 [DSH 插件市场](https://awesome-dsh-plugin.com/p/Harm0ny-AI/DSH-Video2Agent--packages-dsh-video2agent/)。

## 参与贡献

欢迎提交 Issue 和 PR。先看 `CONTRIBUTING.md`；改代码后请运行：

```bash
python -m unittest discover -s tests -q
ruff check src tests --select E,F,I --ignore E501
node tests/test_plugin_card.mjs
node tests/test_plugin_manifest.mjs
node tests/test_plugin_host_settings.mjs
node tests/test_plugin_campaign.mjs
node tests/test_plugin_dock_state.mjs
```

## 许可证

Apache-2.0。第三方声明见 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)。

<p align="center"><sub>如果它帮你少拖了一次进度条，点个 ⭐ 能让更多 Agent 找到它。</sub></p>
