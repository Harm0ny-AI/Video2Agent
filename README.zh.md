<!-- mcp-name: io.github.Harm0ny-AI/video2agent -->

<p align="right"><a href="README.md">English</a>　/　<b>简体中文</b></p>

<p align="center"><img src="docs/assets/video2agent-hero.svg" width="100%" alt="Video2Agent · 视频画面汇入一本书"></p>

<h1 align="center">让你的 Agent 也能理解网络视频</h1>

<p align="center">在 <b>B 站、抖音和 YouTube</b> 搜索视频，批量分析你选中的内容。<br>找教程、筛选博主投稿、对比不同观点，随时点回原片。</p>

<p align="center"><b>安装</b>　<a href="#快速上手">Codex &amp; Claude Code</a> &nbsp;·&nbsp; <a href="https://cursor.com/install-mcp?name=video2agent&amp;config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyJ2aWRlbzJhZ2VudCIsIm1jcCJdfQ%3D%3D">Cursor</a> &nbsp;·&nbsp; <a href="https://insiders.vscode.dev/redirect/mcp/install?name=video2agent&amp;config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22video2agent%22%2C%22mcp%22%5D%7D">VS Code</a> &nbsp;·&nbsp; <a href="https://awesome-dsh-plugin.com/p/Harm0ny-AI/Video2Agent--packages-dsh-video2agent/">DeepSeek Harness</a></p>

## 不用先找链接，直接说你想看什么

> 我想学配音，完全零基础。帮我在 B 站找三节入门课，看看哪节最早带我开口练习。推荐一节，告诉我从哪里开始跟练。

Agent 可以先搜视频，再读字幕、看示范，比较每节课教什么、练什么。你也可以指定去 YouTube 找英文教程，或去抖音找短视频。

## 给一个 B 站主页，从 308 条投稿里挑出 3 条

> 看看[这位 B 站 UP 主](https://space.bilibili.com/509330030) 2026 年上半年的投稿。标题里有“实习”的一共几条？按播放量列出前三名。

我们用这个主页的 **308 条公开投稿**做了实测。符合条件的有 **16 条**，排在前面的是这三条。

| 视频 | 发布时间 | 采集时播放量 |
| :-- | :-- | --: |
| [实习请假](https://www.bilibili.com/video/BV1Jy5T64EFW/) | 2026-05-12 | 32,845 |
| [为什么大厂不给实习生转正](https://www.bilibili.com/video/BV1f1V26NESj/) | 2026-06-03 | 25,291 |
| [为什么大厂不要免费实习生](https://www.bilibili.com/video/BV1tTEc6AEWe/) | 2026-06-04 | 21,230 |

按标题、日期和播放量选片时，只需要投稿清单。挑好后，可以在同一段对话里继续问。

> 把这三条一起看完。分别摘出开场第一句话，对比它们怎么吸引观众，再列出每条视频给实习生的建议，附上原片链接和时间点。

## 一次对比多条视频

| 想做什么 | 可以这样问 |
| :-- | :-- |
| 比较产品实测 | 在 YouTube 找三条测试同一台笔记本的评测。把续航成绩和测试条件放在一起，看看差异出在哪。 |
| 研究短视频开头 | 看看我在抖音收藏的这五条视频。每条前三秒说了什么、画面里出现了什么？ |
| 查证不同观点 | 我的视频库里，谁建议一开始就报价，谁主张晚点再报？各找一句原话，附上出处。 |

在 DeepSeek Harness 里，一批可提交 **1–10 条视频**。已经收录的视频可以跨片搜索，也可以只查某位作者或指定的几条。读取个人收藏需要登录对应平台。

## 把 Bug 录屏发给 Agent，定位出错的操作

> 帮我看一下这段 Excalidraw 录屏。黄色矩形本来在粉色椭圆下面，怎么跑到上面去了？是编组时变的，还是拖动时变的？

实测时，我们给了 Astra 一段 25 秒的录屏，没告诉它该看哪一秒。它向 Video2Agent 要了三张带时间标记的拼图。

1. **全片总览**　插件把 12 帧画面拼在一起，方便 Astra 对照开头和结尾，确认哪两个图形换了顺序。
2. **画布特写**　Astra 选出 16 个时刻，插件只截取画布。对比后发现，整组还没往左移，黄色矩形就已经在上面了。
3. **逐帧检查**　Astra 把范围缩到 15.30–15.52 秒，让插件放大三个图形重叠的地方。菱形和矩形刚被同一个虚线框圈住，矩形就盖住了椭圆。

**编组时就变了。** 下面是从原片截取的局部。前两帧只隔了 40 毫秒，整组左移发生在几秒之后。

| **15.48 秒** · 编组前，粉色在上 | **15.52 秒** · 刚编组，黄色在上 | **19.80 秒** · 整组左移 |
| :--: | :--: | :--: |
| ![粉色在上](docs/assets/layers-1548.png) | ![黄色在上](docs/assets/layers-1552.png) | ![整组左移](docs/assets/layers-1980.png) |

**复现时可以省掉拖动这一步。** 让三个图形重叠，从上到下依次是绿色菱形、粉色椭圆、黄色矩形。只选中菱形和矩形，执行编组，检查矩形是否盖住了椭圆。

[查看 Excalidraw 原帖和录屏](https://github.com/excalidraw/excalidraw/issues/9960) · [查看同一段录屏的三组测试](docs/screen-recording-study.zh.md)

## 0.10.0 新功能

- **看同一界面的前后变化。** 打开一分钟以内的录屏，自动总览可以建议两个值得对照的时刻。想看清一个小按钮或数字，再让 Agent 放大局部。
- **保留切换前后的画面。** 课程翻页、菜单闪现时，优先在变化点两侧留图。用 16 段留出视频模拟在变化点前后各 100 毫秒截图，111 处里两侧都取对的从 18 处增至 38 处。[看选帧测试](docs/screen-recording-study.zh.md#frames)
- **按先后顺序查原话。** “找出先说‘降价’，然后 30 秒内又说‘有货’的地方。”每组结果都带两段引文、时间和间隔。只在同一视频的同一来源内配对。

<a id="快速上手"></a>

## 安装

使用 Python 3.11 或更高版本，普通 CPU 即可。已有 `uv` 时，选择你正在用的客户端即可。

**Codex**

```bash
codex mcp add video2agent -- uvx video2agent mcp
```

**Claude Code**

```bash
claude mcp add video2agent -- uvx video2agent mcp
```

重新打开客户端，发一条视频链接，问“这条视频讲了什么？给我三个可以回看的时间点。”

<details>
<summary>其他 MCP 客户端、pip 安装与源码安装</summary>

使用 mcpServers 配置的客户端可以加入以下条目。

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

如果没有 uv，先安装 Python 包，再复制第二条命令输出的配置。

```bash
python -m pip install video2agent
video2agent mcp --print-config
```

从源码安装时，在独立的 Python 环境中运行以下命令。

```bash
git clone https://github.com/Harm0ny-AI/Video2Agent.git
cd Video2Agent
python -m pip install -e .
video2agent doctor
```

</details>

### DeepSeek Harness

在 [DSH 插件市场](https://awesome-dsh-plugin.com/p/Harm0ny-AI/Video2Agent--packages-dsh-video2agent/)安装 **Video2Agent**。粘贴视频链接可以预览封面、标题和时长，在对话里查看处理进度和返回的画面。一次可提交 1–10 条视频。

<p align="center"><img src="docs/preview-shot.png" width="710" alt="DSH 实际对话，Agent 展示六张原片截图并分析视频"></p>

<details>
<summary>本地设置、账号登录和命令行用法</summary>

运行 `video2agent ui` 打开本地设置页，或让 Agent 打开 Video2Agent 设置。可在这里选择本地语音模型，调整字幕识别方式，登录 B 站、抖音，或配置可选的云端服务。部分主页、收藏和历史记录需要登录。

```bash
video2agent doctor
video2agent ingest "https://youtu.be/jNQXAC9IVRw"
video2agent search "elephants"
```

想让客户端更容易识别视频任务，可以运行 `video2agent setup --target codex` 安装配套 Skill。其他可选目标有 `claude`、`antigravity` 和 `dsh`。

</details>

## 同一个 Astra，换三种视频工具

我们让 GPT‑6.3 Astra 分别查看 6 段真实的软件录屏。三组都答对了全部 30 个评分点。与 OpenAI 官方视频工具相比，用 Video2Agent 0.10 开发版时，6 题里有 5 题更快拿到答案，**从首次调用到交卷的累计用时缩短了 41.8%**。

| 视频工具 | 评分点 | 工具调用 | 首次调用到交卷，六题合计 |
| :-- | --: | --: | --: |
| Video2Agent 0.9.0 | 30/30 | 16 | 98.56 s |
| Video2Agent 0.10 开发版 | 30/30 | 17 | 99.19 s |
| OpenAI Video Understanding | 30/30 | 30 | 170.39 s |

<details>
<summary>展开看每组的耗时、Token 和测试条件</summary>

| 工具 | 含启动，秒 | 工具执行，秒 | 总 Token | 未缓存输入与输出 |
| :-- | --: | --: | --: | --: |
| Video2Agent 0.9.0 | 272.14 | 19.31 | 482,951 | 131,535 |
| Video2Agent 0.10 开发版 | 266.17 | 19.53 | 502,619 | 125,210 |
| OpenAI Video Understanding | 335.00 | 48.88 | 702,473 | 120,736 |

每段录屏预设 5 个评分点，三组各答一次，共 18 个独立会话。只看画面，每次最多调用 6 次工具。上表从首次工具调用计到交卷，包括模型推理。两版 V2A 的累计时间相差不到 1 秒。OpenAI 组的未缓存输入与输出最少。

[6 段原片、逐题用时与计分方法](docs/screen-recording-study.zh.md)

</details>

<a id="lvbench"></a>

### 换成 Flash，回看原片能多答对多少题？

“陶瓷杯内侧印着什么？”均匀抽帧组在 19:40 看到杯子，答的是 Flower。用 Video2Agent 的 Flash 往前回看了 6 秒，读出了杯沿上的 **FROZEN**。[回到 19:34](https://www.youtube.com/watch?v=jp2M1hIEtsk&t=1174s)

在 LVBench 的 8 部长视频、118 道内部抽测题上，DeepSeek V4.1 Flash Max 每部看 256 张均匀抽帧，答对 68 题。允许它查转写、自己选帧和回看后，答对 **91 题**，准确率从 57.63% 提高到 77.12%。这批视频参与过调试，两组可用的材料不同。

[查看 118 题的逐片结果](docs/long-video-evidence.md) · [Flash 和 Astra 看同三段实拍的表现](docs/video-comparison-070.md)

## 视频怎么处理，哪些内容会发给模型？

有可用字幕时，Video2Agent 先在本机搜字幕。需要查看画面时，再读取对应片段。没有字幕时，可以使用本地语音转写或识别画面中的字幕。本地录像支持 MP4、MOV、MKV、WebM，也能读取旁边的 SRT 或 VTT 文件。

MCP、命令行和 DSH 共用 `~/.video2agent` 下的视频库。检索结果里的文字和截图会交给当前 Agent。使用在线模型时，这部分内容会发给该模型的服务商。启用云端转写或识字时，对应音频或图片也会发送给所选服务商。

<details>
<summary>处理流程与缓存</summary>

![从视频到可回看的原始片段](docs/assets/architecture.svg)

媒体工具在首次需要时准备。媒体缓存默认上限为 20 GB，清理媒体缓存后仍能搜已保存的文字。回看画面时需要能访问原片。

</details>

## 文档与反馈

[已知限制](docs/LIMITS.md) · [长视频性能](docs/LONG-VIDEO-BENCH.md) · [Video-MME 抽测](docs/BENCH-VIDEOMME.md) · [B 站字幕](docs/BILIBILI-SUBTITLES.md) · [架构](docs/ARCHITECTURE.md) · [更新日志](CHANGELOG.md)

遇到漏掉的画面或引用错位，欢迎[提交问题](https://github.com/Harm0ny-AI/Video2Agent/issues)。附上可公开的示例、你的问题和预期时间点，会更容易复现。也可以[讨论用法](https://github.com/Harm0ny-AI/Video2Agent/discussions)或[参与开发](CONTRIBUTING.md)。

[Apache 2.0](LICENSE) · [第三方许可](THIRD_PARTY_LICENSES.md)
