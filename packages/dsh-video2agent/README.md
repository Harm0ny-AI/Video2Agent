# dsh-video2agent

[GitHub 仓库（⭐ Star & 反馈）](https://github.com/Harm0ny-AI/Video2Agent) · [English README](https://github.com/Harm0ny-AI/Video2Agent/blob/main/README.md) · [MCP 通用接入（Claude / Cursor / Codex）](https://github.com/Harm0ny-AI/Video2Agent/blob/main/README.zh.md#快速上手) · **简体中文**

**盘活吃灰收藏夹，让 Agent 真正看懂视频。**

在 DSH 中检索和分析 YouTube、B 站、抖音与本地视频。你可以读取收藏、查看长视频、比较多条视频，并通过时间码与原始画面核对答案。视频库默认保存在本机，云端识别和平台登录可按需开启。

![Video2Agent 功能概览](assets/marketplace-card.png)

## 你可以直接这样问

- 「我收藏夹里这几条，哪条最值得看？」→ 1–10 条批量读完后对比共识与分歧；
- 「这条 40 分钟的视频到底讲了什么？」→ 几分钟读完，带时间码；
- 「第 12 分钟那张表写了什么？」→ 按时间码取同一帧，配同一帧上的文字作证据；
- 「这个视频值不值得看？」→ 用转写、画面上的字和关键帧回答，不靠标题。

## 安装

```bash
dsh plugin --profile web add dsh-video2agent
```

核心安装轻量，仅需 Python 3.11 或更高版本。首次处理音视频时，Video2Agent 会按需自动安装 FFmpeg。

macOS 使用系统自带的文字识别。Windows 和 Linux 内置轻量文字识别，多语种识别包按需下载。各平台均可读取画面文字和硬字幕，并可在插件设置中切换「画面字幕优先」或「语音识别优先」，两者自动兜底；本机语音识别（默认 SenseVoice ~230 MB，4 档可选）、高精度画面识字和抖音登录组件均可按需开启。需要时可在插件设置中一步启用本机语音识别，或在 **「环境检查」** 中按需安装其他可选组件。

- PyPI: <https://pypi.org/project/video2agent/>
- npm: <https://www.npmjs.com/package/dsh-video2agent>
- Releases: <https://github.com/Harm0ny-AI/Video2Agent/releases>

## 截图

**单条视频深度分析与关键帧速览**

![单条视频深度分析与关键帧速览](assets/screenshot-1.png)

**详细分析：关键帧、时间码，以及同一帧上的文字证据**

![关键帧与同帧文字证据](assets/screenshot-2.png)

**设置：环境检查**

![设置页面环境检查](assets/screenshot-3.png)

**本地语音与画面文字设置**

![本地语音与画面文字设置](assets/screenshot-4.png)

**B 站 / 抖音登录**

![B 站与抖音登录卡片](assets/screenshot-5.png)

## 插件包含的能力

- 注册 `video2agent` 工具与 `/video` 命令。
- 输入框识别 YouTube、B 站和抖音视频链接，自动预览封面、标题与时长。也可选择本地视频进行分析。
- **自动搜索（`auto`）**：中文查询优先搜索 B 站，英文查询优先搜索 YouTube。YouTube 无法连接时会尝试搜索 B 站。可在设置中更改默认搜索平台。
- 会话内选片状态条：展示封面、标题、当前处理阶段，支持随时停止。
- **跨视频检索**（默认范围）、**1–10 条批量对比**、**3×3 九宫格视觉速览**，以及带转写/画面文字的原帧证据。
- 可选 B 站扫码登录，在 DSH 中查看收藏夹、历史、文件夹及 CC/AI 字幕。
- 可选抖音登录，在任意会话查看自己的作品、收藏与喜欢列表。平台限制访问时会显示原因。
- 默认本机处理；只有你明确请求的图文证据会进入当前对话模型，云端识别按设置页开关单独启用。
- **兼容 MCP**：在 Cursor、VS Code 或其他 MCP 客户端中使用同一份本地视频库。接入步骤见 [30 秒上手](https://github.com/Harm0ny-AI/Video2Agent/blob/main/README.zh.md#快速上手)。

## 文档

- [GitHub 仓库与完整说明](https://github.com/Harm0ny-AI/Video2Agent#readme)
- [架构与设计约束](https://github.com/Harm0ny-AI/Video2Agent/blob/main/docs/ARCHITECTURE.md)
- [基准方法与逐题结果](https://github.com/Harm0ny-AI/Video2Agent/blob/main/docs/BENCH-VIDEOMME.md)
- [安全说明](https://github.com/Harm0ny-AI/Video2Agent/blob/main/SECURITY.md)

Apache-2.0.
