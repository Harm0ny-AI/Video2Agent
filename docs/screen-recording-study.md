[Back to Video2Agent](../README.md)　·　[简体中文](screen-recording-study.zh.md)

# Six screen recordings, three video tools

28 December 2026 · Internal comparison · GPT‑6.3 Astra with high reasoning effort

Each independent session received a clip and its task. The model chose its frames, crops and revisits. It saw only the visual track, without the issue, extra time hints or reference answers. No scripts or web search were allowed. The six-call limit included metadata queries and failed calls.

We checked frames independently to define five checks per recording. Each setup ran once per recording. Responses were shuffled within each task before grading. Evaluators knew the original footage. All three scored 30/30 on the predefined checks, so these tasks did not separate the setups on accuracy.

| Video tool | Checks | Calls | First call to answer, six tasks combined |
| :-- | --: | --: | --: |
| Video2Agent 0.9.0 | 30/30 | 16 | 98.56 s |
| Video2Agent 0.10 preview | 30/30 | 17 | 99.19 s |
| OpenAI Video Understanding | 30/30 | 30 | 170.39 s |

| Tool | Incl. startup (s) | Tool time (s) | Total tokens | Uncached input + output |
| :-- | --: | --: | --: | --: |
| Video2Agent 0.9.0 | 272.14 | 19.31 | 482,951 | 131,535 |
| Video2Agent 0.10 preview | 266.17 | 19.53 | 502,619 | 125,210 |
| OpenAI Video Understanding | 335.00 | 48.88 | 702,473 | 120,736 |

## Timings and source recordings

Seconds from first video call to answer, including reasoning. Each app links to the original issue and recording.

| Source | Task | V2A 0.9 | V2A 0.10 preview | OpenAI |
|:--|:--|--:|--:|--:|
| [Godot](https://github.com/godotengine/godot/issues/126912) | When did autocomplete disappear and return? | 20.78 | 18.72 | 27.98 |
| [AnkiDroid](https://github.com/ankidroid/Anki-Android/issues/18280) | Did the handwriting survive when the prompt vanished? | 18.31 | 24.67 | 23.28 |
| [Zed](https://github.com/zed-industries/zed/issues/35696) | Which comments did Quick Fix duplicate? | 16.30 | 12.95 | 36.12 |
| [Excalidraw](https://github.com/excalidraw/excalidraw/issues/9960) | Did the layers swap during grouping or dragging? | 16.59 | 15.56 | 24.77 |
| [FreeCAD](https://github.com/FreeCAD/FreeCAD/issues/35132) | What remained after declining to delete the inputs? | 11.12 | 11.25 | 32.42 |
| [Pencil2D](https://github.com/pencil2d/pencil/issues/1859) | Were Undo and Redo available after the canvas cleared? | 15.45 | 16.03 | 25.81 |

Each setup had one session with connection retries before the first read. Startup-inclusive totals retain those waits. Times are sums over sessions, some run in parallel. Service load, caching and the number of requests can change the result. Tool time includes transfer. Total tokens include cache reads, while the last column excludes them. Both include session context.

The setups used V2A 0.9.0 (4047ef4), development snapshot 547d3b5 and OpenAI Video Understanding. V2A exposed frame retrieval and visual inspection only. The OpenAI group made six metadata requests and 24 video views.

## What counted as a match

**Godot**　The annotation `@warning_ignore`, the first two options in order (assert_always_false, assert_always_true), the double quote, deleting back to the name and retyping the opening parenthesis, and both event times (3.8 ± 0.4 s and 8.2 ± 0.5 s).

**AnkiDroid**　Writing / convey, prompt gone with strokes intact, 說 or 説, Sound / 味, and green counter 5 to 4.

**Zed**　The field assignment changes to bracket notation, the action reads “Use element access for 'field'”, comments repeat, two examples from the duplicated block (such as the border style and focus listener), and the final line `// Duplicated comments from above it???`.

**Excalidraw**　Green–pink–yellow at first, green–yellow–pink at the end, green diamond grouped with yellow rectangle, change at 15.5 ± 0.8 s, and the change precedes dragging.

**FreeCAD**　Active Body Required, Create New Body, Fusion has two inputs, No, and a sphere and cube remain.

**Pencil2D**　Wavy left line and angular right line, clear at 5.2 ± 0.4 s, tilted three-sided U, Undo disabled, Redo enabled with 1 Pencil.

## Replay the layer change

| **15.48 s** · Pink on top | **15.52 s** · Yellow on top | **19.80 s** · Group moves left |
| :--: | :--: | :--: |
| ![Pink on top](assets/layers-1548.png) | ![Yellow on top](assets/layers-1552.png) | ![Group moves left](assets/layers-1980.png) |

The crops show the same area of the recording posted in [Excalidraw #9960](https://github.com/excalidraw/excalidraw/issues/9960). At 25 fps, 15.48 and 15.52 seconds are consecutive frames. The layers have already swapped before the group moves.

<a id="frames"></a>

## Separate test · Can we retrieve both sides of a cut?

This later test compared the image index in e112a36 and 5a964ce. We detected sustained changes on a 10 fps low-resolution reference track. We simulated one request 100 ms before and another 100 ms after each transition. The two images had to be distinct, on the right sides in time, and closer in pixel values to the corresponding reference images.

| Clips | Before | After |
|:--|--:|--:|
| 4 development clips | 3/56 | 21/56 |
| 16 held-out clips | 18/111 | 38/111 |
| All 20 clips | 21/167 | 59/167 |

Both versions scheduled 889 frames and retained 779 and 780 after deduplication. The new index gained 39 correct pairs and lost one. The SQL and Git clips account for 14 of the 20 net gains on held-out clips. Changes include camera cuts. This test used no model and measured no question-answering scores.
