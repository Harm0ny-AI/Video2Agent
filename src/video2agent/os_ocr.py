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

$engine = $null
foreach ($tag in @('zh-Hans-CN', 'zh-CN', 'zh-Hans', 'en-US', 'en')) {
    $language = [Windows.Globalization.Language]::new($tag)
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
    if ($null -ne $engine) { break }
}
if ($null -eq $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) {
    Reply @{available=$false}
    exit
}
Reply @{available=$true; language=$engine.RecognizerLanguage.LanguageTag;
    languages=@([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag })}

while ($null -ne ($line = [Console]::ReadLine())) {
    $stream = $bitmap = $null
    try {
        $path = (ConvertFrom-Json -InputObject $line).path
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenReadAsync()) ([Windows.Storage.Streams.IRandomAccessStreamWithContentType])
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $width = $decoder.PixelWidth
        $height = $decoder.PixelHeight
        $limit = [Windows.Media.Ocr.OcrEngine]::MaxImageDimension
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
        Reply @{width=$width; height=$height; boxes=$boxes}
    } catch {
        Reply @{error=$true}
    } finally {
        if ($null -ne $bitmap) { $bitmap.Dispose() }
        if ($null -ne $stream) { $stream.Dispose() }
    }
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

if #available(macOS 10.15, *) {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    let preferred = ["zh-Hans", "zh-Hant", "en-US"]
    let supported = (try? VNRecognizeTextRequest.supportedRecognitionLanguages(
        for: .accurate, revision: request.revision)) ?? []
    request.recognitionLanguages = preferred.filter { supported.contains($0) }
    if request.recognitionLanguages.isEmpty {
        reply(["available": false])
        exit(0)
    }
    reply(["available": true, "languages": request.recognitionLanguages])
    while let line = readLine() {
        do {
            guard let input = try JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: String],
                  let path = input["path"],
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
            reply(["width": image.width, "height": image.height, "boxes": boxes])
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

    def receive(self) -> dict[str, Any]:
        try:
            line = self.replies.get(timeout=_REPLY_TIMEOUT)
            if line is not None:
                reply = json.loads(line.lstrip("\ufeff"))
                if isinstance(reply, dict):
                    return reply
        except (queue.Empty, ValueError):
            pass
        raise OSError("OS OCR worker stopped responding")

    def image(self, path: Path) -> dict[str, Any]:
        self.process.stdin.write(json.dumps({"path": str(path)}, ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        return self.receive()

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


def _info_locked(engine: str, command: list[str]) -> dict[str, Any]:
    global _WORKER, _LAST_FAILURE
    if _WORKER is not None and (_WORKER.engine != engine or _WORKER.process.poll() is not None):
        _close_locked()
    if _WORKER is None:
        if _LAST_FAILURE[0] == engine and time.monotonic() - _LAST_FAILURE[1] < 30:
            return {}
        try:
            _WORKER = _Worker(engine, command)
            info = _WORKER.receive()
            if info.get("available"):
                languages = info.get("languages") or []
                _WORKER.info = {
                    "available": True, "engine": engine,
                    "language": info.get("language") or next(iter(languages), ""),
                    "languages": list(languages),
                }
                return _WORKER.info
        except OSError:
            pass
        _close_locked()
        _LAST_FAILURE = (engine, time.monotonic())
        return {}
    return _WORKER.info


def os_ocr_info() -> dict[str, Any]:
    if os.environ.get("VIDEO2AGENT_DISABLE_OS_OCR") != "1":
        engine, command = _command()
        if engine:
            with _LOCK:
                if info := _info_locked(engine, command):
                    return {**info, "languages": list(info["languages"])}
    return {"available": False, "engine": "", "language": "", "languages": []}


def os_ocr_available() -> bool:
    return os_ocr_info()["available"]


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


def os_ocr_image(path: str | Path) -> list[dict[str, Any]]:
    if os.environ.get("VIDEO2AGENT_DISABLE_OS_OCR") != "1":
        engine, command = _command()
        if engine:
            path = Path(path).resolve()
            with _LOCK:
                for _ in range(2):
                    if not _info_locked(engine, command) or _WORKER is None:
                        break
                    try:
                        reply = _WORKER.image(path)
                    except OSError:
                        _close_locked()
                        continue
                    if reply.get("error"):
                        raise OcrFailed("系统文字识别无法读取这张图片。")
                    return _boxes(reply, engine)
    raise OcrFailed("系统文字识别暂不可用。")
