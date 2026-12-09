"""Persistent helpers for OCR supplied by the operating system."""

from __future__ import annotations

import atexit
import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .errors import OcrFailed
from .text import normalize_text
from .util import no_window_kwargs

_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])")
_LOCK = threading.Lock()
_WORKER: _Worker | None = None
_LAST_FAILURE: tuple[str, float] = ("", 0.0)
_REPLY_TIMEOUT = 60


class OcrLanguageUnavailable(OcrFailed):
    language_unavailable = True

    def __init__(self) -> None:
        super().__init__("系统文字识别尚未支持这条视频的字幕语言。")


class OcrLines(list[dict[str, Any]]):
    """List-compatible recognition result with the actual recognizer language."""

    def __init__(self, boxes: list[dict[str, Any]], reply: dict[str, Any]) -> None:
        super().__init__(boxes)
        self.effective_language = reply.get("effective_language")
        self.width = reply["width"]
        self.height = reply["height"]
        self.processed_width = reply.get("processed_width", self.width)
        self.processed_height = reply.get("processed_height", self.height)
        self.max_dimension = reply.get("max_dimension")

_WINDOWS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStreamWithContentType, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapTransform, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]

$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Length -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Await($operation, [Type] $resultType) {
    $task = $asTask.MakeGenericMethod($resultType).Invoke($null, @($operation))
    $task.GetAwaiter().GetResult()
}
function Reply($value) {
    [Console]::WriteLine(($value | ConvertTo-Json -Compress -Depth 6))
}

$limit = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
$tags = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag })
$engines = @{}
function Get-Engine([string] $requested) {
    $key = $requested.ToLowerInvariant()
    if (!$key -or $key -eq 'auto') { $key = 'auto' }
    if ($engines.ContainsKey($key)) { return $engines[$key] }
    $exact = $requested
    if ($key -in @('zh', 'zh-hans', 'zh-hant', 'en')) { $exact = '' }
    $candidates = switch -Regex ($key) {
        '^auto$' { 'zh-Hans-CN'; 'zh-CN'; 'zh-Hans'; 'en-US'; 'en'; break }
        '^zh(-hans(-.*)?|-(cn|sg))?$' { $exact; 'zh-Hans-CN'; 'zh-CN'; 'zh-Hans'; 'zh-SG'; $tags -like 'zh-Hans-*'; break }
        '^zh(-hant(-.*)?|-(tw|hk|mo))$' { $exact; 'zh-Hant-TW'; 'zh-Hant-HK'; 'zh-Hant'; 'zh-TW'; 'zh-HK'; 'zh-MO'; $tags -like 'zh-Hant-*'; break }
        '^en(-.*)?$' { $exact; 'en-US'; 'en'; $tags -like 'en-*'; break }
        default { $requested }
    }
    $found = $null
    foreach ($tag in $candidates) {
        if ($tag -notin $tags) { continue }
        if (!$engines.ContainsKey($tag)) {
            $engines[$tag] = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new($tag))
        }
        $found = $engines[$tag]
        if ($null -ne $found) { break }
    }
    if ($null -eq $found -and $key -eq 'auto') {
        $found = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -eq $found -and $tags.Count) { $found = Get-Engine $tags[0] }
    }
    $engines[$key] = $found
    return $found
}
$engine = Get-Engine 'auto'
if ($null -eq $engine) {
    Reply @{available=$false}
    exit
}
Reply @{available=$true; language=$engine.RecognizerLanguage.LanguageTag;
    languages=$tags; max_dimension=$limit}

while ($null -ne ($line = [Console]::ReadLine())) {
    $stream = $bitmap = $null
    try {
        $request = ConvertFrom-Json -InputObject $line
        $engine = Get-Engine $request.language
        if ($null -eq $engine) {
            Reply @{language_unavailable=$true}
            continue
        }
        $path = $request.path
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $width = $decoder.PixelWidth
        $height = $decoder.PixelHeight
        $transform = [Windows.Graphics.Imaging.BitmapTransform]::new()
        if ([Math]::Max($width, $height) -gt $limit) {
            $scale = $limit / [Math]::Max($width, $height)
            $transform.ScaledWidth = [Math]::Max(1, [Math]::Floor($width * $scale))
            $transform.ScaledHeight = [Math]::Max(1, [Math]::Floor($height * $scale))
        }
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync('Bgra8', 'Premultiplied', $transform,
            'IgnoreExifOrientation', 'DoNotColorManage')) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $boxes = @(foreach ($row in $result.Lines) {
            $left = $bitmap.PixelWidth
            $top = $bitmap.PixelHeight
            $right = $bottom = 0
            foreach ($word in $row.Words) {
                $rect = $word.BoundingRect
                $left = [Math]::Min([double]$left, $rect.X)
                $top = [Math]::Min([double]$top, $rect.Y)
                $right = [Math]::Max([double]$right, $rect.X + $rect.Width)
                $bottom = [Math]::Max([double]$bottom, $rect.Y + $rect.Height)
            }
            if ($right -gt $left -and $bottom -gt $top) {
                @{text=$row.Text; confidence=0.9; rect=@(
                    ($left / $bitmap.PixelWidth), ($top / $bitmap.PixelHeight),
                    (($right - $left) / $bitmap.PixelWidth), (($bottom - $top) / $bitmap.PixelHeight))}
            }
        })
        $response = @{width=$width; height=$height; boxes=$boxes; max_dimension=$limit;
            processed_width=$bitmap.PixelWidth; processed_height=$bitmap.PixelHeight;
            effective_language=$engine.RecognizerLanguage.LanguageTag}
    } catch {
        $response = @{error=$true}
    } finally {
        try { if ($null -ne $bitmap) { $bitmap.Dispose() } } finally {
            if ($null -ne $stream) { $stream.Dispose() }
        }
    }
    Reply $response
}
"""

_SWIFT_SCRIPT = r"""
import Darwin
import Foundation
import ImageIO
import Vision

func reply(_ value: [String: Any]) {
    var data = try! JSONSerialization.data(withJSONObject: value)
    data.append(0x0a)
    FileHandle.standardOutput.write(data)
}

func family(_ tag: String) -> String {
    let key = tag.lowercased()
    if key == "zh" || key == "zh-cn" || key == "zh-sg" || key.hasPrefix("zh-hans") { return "zh-hans" }
    if ["zh-tw", "zh-hk", "zh-mo"].contains(key) || key.hasPrefix("zh-hant") { return "zh-hant" }
    if key == "en" || key.hasPrefix("en-") { return "en" }
    return key
}

if #available(macOS 10.15, *) {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    let preferred = ["zh-Hans", "zh-Hant", "en-US"]
    let supported = (try? VNRecognizeTextRequest.supportedRecognitionLanguages(
        for: .accurate, revision: request.revision)) ?? []
    let defaults = preferred.filter { supported.contains($0) }
    guard let defaultLanguage = defaults.first ?? supported.first else {
        reply(["available": false])
        exit(0)
    }
    reply(["available": true, "language": defaultLanguage, "languages": supported])
    while let line = readLine() {
        do {
            guard let input = try JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                  let path = input["path"] as? String else {
                reply(["error": true])
                continue
            }
            let requested = (input["language"] as? String ?? "auto").lowercased()
            let matching = (defaults + supported).filter { family($0) == family(requested) }
            let aliases = ["zh", "zh-hans", "zh-hant", "en"]
            let exact = aliases.contains(requested) ? nil : matching.first { $0.lowercased() == requested }
            let first = requested == "auto" ? defaultLanguage :
                (exact ?? matching.first)
            guard let primary = first else {
                reply(["language_unavailable": true])
                continue
            }
            request.recognitionLanguages = [primary] + defaults.filter { $0 != primary }
            guard
                  let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
                  let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
                reply(["error": true])
                continue
            }
            try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
            let boxes: [[String: Any]] = (request.results ?? []).compactMap { observation in
                guard let candidate = observation.topCandidates(1).first else { return nil }
                let box = observation.boundingBox
                return ["text": candidate.string, "confidence": candidate.confidence,
                        "rect": [Double(box.minX), Double(box.minY), Double(box.width), Double(box.height)]]
            }
            reply(["width": image.width, "height": image.height, "boxes": boxes,
                   "processed_width": image.width, "processed_height": image.height,
                   "effective_language": primary])
        } catch {
            reply(["error": true])
        }
    }
} else {
    reply(["available": false])
}
"""


def _command() -> tuple[str, list[str]]:
    if os.name == "nt" and (executable := shutil.which("powershell.exe")):
        script = base64.b64encode(_WINDOWS_SCRIPT.encode("utf-16-le")).decode("ascii")
        return "windows_ocr", [executable, "-NoProfile", "-NonInteractive", "-MTA", "-EncodedCommand", script]
    if sys.platform == "darwin" and (executable := shutil.which("swift")):
        return "apple_vision", [executable, "-e", _SWIFT_SCRIPT]
    return "", []


class _Worker:
    def __init__(self, engine: str, command: list[str]) -> None:
        self.engine = engine
        self.replies: queue.Queue[str | None] = queue.Queue()
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", **no_window_kwargs(),
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        try:
            for line in self.process.stdout:
                self.replies.put(line)
        except (OSError, UnicodeError):
            pass
        finally:
            self.replies.put(None)

    def receive(
        self, deadline: float | None = None, check_cancel: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if deadline is None:
            deadline = time.monotonic() + _REPLY_TIMEOUT
        while True:
            wait = _wait_slice(deadline, check_cancel)
            try:
                line = self.replies.get(timeout=wait)
            except queue.Empty:
                continue
            try:
                reply = json.loads(line.lstrip("\ufeff")) if line is not None else None
                if isinstance(reply, dict):
                    return reply
            except ValueError:
                pass
            break
        raise OSError("OS OCR worker stopped responding")

    def image(
        self, path: Path, language: str | None, deadline: float, check_cancel: Callable[[], None] | None,
    ) -> dict[str, Any]:
        self.process.stdin.write(json.dumps({"path": str(path), "language": language}, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        return self.receive(deadline, check_cancel)

    def close(self) -> None:
        try:
            self.process.stdin.close()
        except OSError:
            pass
        if self.process.poll() is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=3)
        if not self.reader.is_alive():
            self.process.stdout.close()


def _close_locked() -> None:
    global _WORKER
    worker, _WORKER = _WORKER, None
    if worker is not None:
        worker.close()


def close_os_ocr_worker() -> None:
    global _LAST_FAILURE
    with _LOCK:
        _close_locked()
        _LAST_FAILURE = ("", 0.0)


atexit.register(close_os_ocr_worker)


def _wait_slice(deadline: float, check_cancel: Callable[[], None] | None) -> float:
    if check_cancel is not None:
        check_cancel()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Text recognition timed out.")
    return min(remaining, 0.1) if check_cancel is not None else remaining


@contextmanager
def _worker_lock(deadline: float, check_cancel: Callable[[], None] | None) -> Iterator[None]:
    while not _LOCK.acquire(timeout=_wait_slice(deadline, check_cancel)):
        pass
    try:
        _wait_slice(deadline, check_cancel)
        yield
    finally:
        _LOCK.release()


def _info_locked(
    engine: str, command: list[str], deadline: float | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> dict[str, Any]:
    global _WORKER, _LAST_FAILURE
    if _WORKER is not None and (_WORKER.engine != engine or _WORKER.process.poll() is not None):
        _close_locked()
    if _WORKER is None:
        if _LAST_FAILURE[0] == engine and time.monotonic() - _LAST_FAILURE[1] < 30:
            return {}
        try:
            _WORKER = _Worker(engine, command)
            info = _WORKER.receive(deadline, check_cancel)
            if info.get("available"):
                languages = info.get("languages") or []
                _WORKER.info = {
                    "available": True, "engine": engine,
                    "language": info.get("language") or next(iter(languages), ""),
                    "languages": list(languages),
                    "max_dimension": info.get("max_dimension"),
                }
                return _WORKER.info
        except TimeoutError:
            _close_locked()
            if deadline is not None:
                raise
        except OSError:
            pass
        except BaseException:
            _close_locked()
            raise
        _close_locked()
        _LAST_FAILURE = (engine, time.monotonic())
        return {}
    return _WORKER.info


def os_ocr_info(
    *, timeout: float = _REPLY_TIMEOUT, check_cancel: Callable[[], None] | None = None,
) -> dict[str, Any]:
    if os.environ.get("VIDEO2AGENT_DISABLE_OS_OCR") != "1":
        engine, command = _command()
        if engine:
            deadline = time.monotonic() + timeout
            try:
                with _worker_lock(deadline, check_cancel):
                    if info := _info_locked(engine, command, deadline, check_cancel):
                        return {**info, "languages": list(info["languages"])}
            except TimeoutError:
                pass
    return {"available": False, "engine": "", "language": "", "languages": [], "max_dimension": None}


def os_ocr_available() -> bool:
    return os_ocr_info()["available"]


def _language_family(tag: str) -> str:
    tag = tag.strip().lower().replace("_", "-")
    if tag == "zh" or tag in {"zh-cn", "zh-sg"} or tag.startswith("zh-hans"):
        return "zh-hans"
    if tag in {"zh-tw", "zh-hk", "zh-mo"} or tag.startswith("zh-hant"):
        return "zh-hant"
    if tag == "en" or tag.startswith("en-"):
        return "en"
    return tag


def os_ocr_supports_language(
    lang_hint: str | None, *, info: dict[str, Any] | None = None,
) -> bool:
    info = os_ocr_info() if info is None else info
    family = _language_family(lang_hint or "auto")
    return bool(info["available"] and (
        family in {"", "auto"} or any(_language_family(tag) == family for tag in info["languages"])
    ))


def _boxes(reply: dict[str, Any], engine: str) -> list[dict[str, Any]]:
    from .visual import _is_ocr_noise

    width, height = reply["width"], reply["height"]
    boxes = []
    for item in reply["boxes"]:
        text = normalize_text(_CJK_SPACE.sub("", item["text"]))
        score = float(item["confidence"])
        if not text or score < 0.35 or _is_ocr_noise(text):
            continue
        x, y, w, h = item["rect"]
        if engine == "apple_vision":
            y = 1 - y - h
        left, top = max(0.0, x), max(0.0, y)
        right, bottom = min(1.0, x + w), min(1.0, y + h)
        px, py = round(left * width), round(top * height)
        pw, ph = round(right * width) - px, round(bottom * height) - py
        if pw > 1 and ph > 1:
            boxes.append({
                "text": text, "confidence": round(score, 3),
                "bbox": [px, py, pw, ph],
                "bbox_norm": [round(value, 6) for value in (left, top, right - left, bottom - top)],
            })
    return sorted(boxes, key=lambda item: (item["bbox"][1], item["bbox"][0]))


def os_ocr_image(
    path: str | Path, *, language: str | None = None, timeout: float | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> OcrLines:
    deadline = time.monotonic() + (_REPLY_TIMEOUT if timeout is None else timeout)
    if os.environ.get("VIDEO2AGENT_DISABLE_OS_OCR") != "1":
        engine, command = _command()
        if engine:
            path = Path(path).resolve()
            with _worker_lock(deadline, check_cancel):
                for _ in range(2):
                    if not _info_locked(engine, command, deadline, check_cancel) or _WORKER is None:
                        break
                    _wait_slice(deadline, check_cancel)
                    try:
                        reply = _WORKER.image(
                            path, language.strip().replace("_", "-") if language else None, deadline, check_cancel,
                        )
                    except TimeoutError:
                        _close_locked()
                        raise
                    except OSError:
                        _close_locked()
                        continue
                    except BaseException:
                        _close_locked()
                        raise
                    if reply.get("error"):
                        raise OcrFailed("系统文字识别无法读取这张图片。")
                    if reply.get("language_unavailable"):
                        raise OcrLanguageUnavailable()
                    return OcrLines(_boxes(reply, engine), reply)
    raise OcrFailed("系统文字识别暂不可用。")
