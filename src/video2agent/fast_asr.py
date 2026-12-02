"""Optional speech recognition with local sherpa-onnx models."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import Config
from .ffmpeg_tools import require_tool as require_media_tool
from .text import normalize_text
from .util import Video2AgentError, no_window_kwargs, try_file_lock

DEFAULT_MODEL = "sensevoice"


@dataclass(frozen=True)
class FastAsrSpec:
    aliases: tuple[str, ...]
    directory: str
    repo: str
    files: dict[str, int]
    factory: str
    options: dict[str, Any]


FAST_ASR_SPECS = {
    "sensevoice": FastAsrSpec(
        aliases=("sensevoice", "sensevoice-int8", "sensevoice-small"),
        directory="sensevoice-int8",
        repo="csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        files={"model.int8.onnx": 50 * 1024 * 1024, "tokens.txt": 1024},
        factory="from_sense_voice",
        options={"use_itn": True},
    ),
    "parakeet-v3": FastAsrSpec(
        aliases=("parakeet-v3", "parakeet", "parakeet-tdt", "parakeet-tdt-v3"),
        directory="parakeet-tdt-v3-int8",
        repo="csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
        files={"encoder.int8.onnx": 100 * 1024 * 1024, "decoder.int8.onnx": 1024 * 1024,
               "joiner.int8.onnx": 512 * 1024, "tokens.txt": 512},
        factory="from_transducer",
        options={"model_type": "nemo_transducer", "feature_dim": 128, "decoding_method": "greedy_search"},
    ),
    "whisper-turbo": FastAsrSpec(
        aliases=("whisper-turbo", "large-v3-turbo", "turbo"),
        directory="whisper-turbo-int8",
        repo="csukuangfj/sherpa-onnx-whisper-turbo",
        files={
            "turbo-encoder.int8.onnx": 200 * 1024 * 1024,
            "turbo-decoder.int8.onnx": 100 * 1024 * 1024,
            "turbo-tokens.txt": 1024,
        },
        factory="from_whisper",
        options={"task": "transcribe"},
    ),
    "firered-asr": FastAsrSpec(
        aliases=("firered-asr", "firered", "firered-large", "fire-red-asr"),
        directory="firered-asr-large-int8",
        repo="csukuangfj/sherpa-onnx-fire-red-asr-large-zh_en-2025-02-16",
        files={"encoder.int8.onnx": 200 * 1024 * 1024, "decoder.int8.onnx": 50 * 1024 * 1024,
               "tokens.txt": 512},
        factory="from_fire_red_asr",
        options={"decoding_method": "greedy_search"},
    ),
}
_ALIASES = {alias: name for name, spec in FAST_ASR_SPECS.items() for alias in spec.aliases}
_VAD_FILE = "silero_vad.onnx"
_VAD_MINIMUM = 100 * 1024
_VAD_REPO = "csukuangfj/vad"
_VAD_RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
_MODEL_FILES_LOCK = ".model-files.lock"
_DOWNLOAD_LOCK = threading.Lock()
_RECOGNIZER_LOCK = threading.Lock()
_SAMPLE_RATE = 16_000
_LANGUAGES = {"zh", "en", "ja", "ko", "yue"}
_METADATA = re.compile(r"<\|([^|<>]+)\|>")


def canonical_fast_asr_model(name: str) -> str | None:
    return _ALIASES.get(name.strip().lower())


def is_fast_asr_model(name: str) -> bool:
    return canonical_fast_asr_model(name) is not None


def fast_asr_runtime_available(model: str | None = None) -> bool:
    spec = FAST_ASR_SPECS.get(canonical_fast_asr_model(model) if model is not None else DEFAULT_MODEL)
    if spec is None:
        return False
    try:
        import sherpa_onnx

        return (
            callable(getattr(sherpa_onnx.OfflineRecognizer, spec.factory, None))
            and callable(sherpa_onnx.VoiceActivityDetector)
        )
    except Exception:
        return False


def _model_spec(model: str) -> FastAsrSpec:
    canonical = canonical_fast_asr_model(model)
    if canonical is None:
        raise Video2AgentError("E_MODEL_ARGS", "无法识别所选语音模型。", "请选择支持的本地语音模型后重试。")
    return FAST_ASR_SPECS[canonical]


def _cache_root(cfg_or_home: Config | str | Path) -> Path:
    home = cfg_or_home.home if isinstance(cfg_or_home, Config) else Path(cfg_or_home).expanduser()
    return home / "models" / "asr"


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def fast_asr_cache_state(cfg_or_home: Config | str | Path, model: str = DEFAULT_MODEL) -> dict[str, Any]:
    spec = _model_spec(model)
    root = _cache_root(cfg_or_home)
    model_dir = root / spec.directory
    files = {model_dir / name: minimum for name, minimum in spec.files.items()}
    files[root / _VAD_FILE] = _VAD_MINIMUM
    sizes = {path: _file_size(path) for path in files}
    missing = [path.name for path, minimum in files.items() if sizes[path] <= minimum]
    return {
        "cached": not missing,
        "bytes": sum(sizes.values()),
        "path": str(model_dir),
        "missing_files": missing,
    }


def _download_urls(repo: str, filename: str) -> list[str]:
    override = (os.environ.get("VIDEO2AGENT_HF_MIRROR") or os.environ.get("HF_ENDPOINT") or "").rstrip("/")
    suffix = f"/{repo}/resolve/main/{filename}"
    urls = [override + suffix] if override else []
    urls.extend(host + suffix for host in ("https://hf-mirror.com", "https://huggingface.co"))
    if repo == _VAD_REPO:
        urls.append(_VAD_RELEASE)
    return list(dict.fromkeys(urls))


def _download_file(dest: Path, repo: str, minimum: int, progress, completed: int) -> None:
    import requests

    error = None
    for url in _download_urls(repo, dest.name):
        part = None
        try:
            with requests.get(url, stream=True, timeout=(10, 60)) as response:
                response.raise_for_status()
                content_length = response.headers.get("Content-Length", "")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    content_length = ""
                # A unique sibling keeps overlapping downloads from sharing partial data.
                with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=dest.name + ".", suffix=".part",
                                                 delete=False) as out:
                    part = Path(out.name)
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        out.write(chunk)
                        if progress:
                            progress(completed + out.tell())
            size = _file_size(part)
            if size <= minimum or (content_length.isdecimal() and size != int(content_length)):
                raise OSError("Incomplete model file")
            os.replace(part, dest)
            return
        except (OSError, requests.RequestException) as exc:
            if _file_size(dest) > minimum:
                return  # Another process installed the complete file.
            error = exc
        finally:
            if part is not None:
                part.unlink(missing_ok=True)
    raise Video2AgentError("E_MODEL_DOWNLOAD", "无法下载语音模型。", "检查网络和磁盘空间后重试。") from error


def download_fast_asr(cfg: Config, model: str = DEFAULT_MODEL, progress=None) -> dict[str, Any]:
    """Download missing model files. Progress receives downloaded bytes."""
    spec = _model_spec(model)
    root = _cache_root(cfg)
    files = [(root / spec.directory / name, spec.repo, minimum) for name, minimum in spec.files.items()]
    files.append((root / _VAD_FILE, _VAD_REPO, _VAD_MINIMUM))
    with _DOWNLOAD_LOCK, try_file_lock(root / _MODEL_FILES_LOCK) as acquired:
        if not acquired:
            raise Video2AgentError("E_MODEL_BUSY", "本地语音模型正在更新。", "请稍后重试。")
        completed = 0
        for dest, repo, minimum in files:
            if _file_size(dest) <= minimum:
                dest.parent.mkdir(parents=True, exist_ok=True)
                _download_file(dest, repo, minimum, progress, completed)
            completed += _file_size(dest)
        return {"ok": True, "model": model, **fast_asr_cache_state(cfg, model)}


def uninstall_fast_asr(cfg: Config, model: str) -> bool:
    spec = _model_spec(model)
    root = _cache_root(cfg)
    model_dir = root / spec.directory
    expected = cfg.home.resolve() / "models" / "asr"
    if root.resolve() != expected or model_dir.resolve() != expected / spec.directory:
        raise Video2AgentError("E_MODEL_UNINSTALL", "无法移除本地语音模型。", "请检查模型存放位置。")
    if not root.is_dir():
        return False
    removed = False
    with _DOWNLOAD_LOCK, try_file_lock(root / _MODEL_FILES_LOCK) as acquired, _RECOGNIZER_LOCK:
        if not acquired:
            raise Video2AgentError("E_MODEL_BUSY", "本地语音模型正在更新。", "请稍后重试。")
        _load_recognizer.cache_clear()
        files = [model_dir / name for name in spec.files]
        if not any(
            path.is_file()
            for other in FAST_ASR_SPECS.values() if other != spec
            for path in (root / other.directory).rglob("*")
        ):
            files.append(root / _VAD_FILE)
        for path in files:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            removed = True
    return removed


def _decode_audio(audio_path, home: Path, start_ms: int, end_ms: int | None):
    import numpy as np

    command = [require_media_tool("ffmpeg", home, auto_install=True), "-nostdin", "-v", "error"]
    if start_ms:
        command += ["-ss", f"{start_ms / 1000:.3f}"]
    command += ["-i", str(audio_path)]
    if end_ms is not None:
        command += ["-t", f"{(end_ms - start_ms) / 1000:.3f}"]
    command += ["-map", "0:a:0", "-ac", "1", "-ar", str(_SAMPLE_RATE), "-f", "f32le", "pipe:1"]
    try:
        decoded = subprocess.run(command, capture_output=True, check=True, timeout=1200, **no_window_kwargs())
    except (subprocess.SubprocessError, OSError) as exc:
        raise Video2AgentError("E_AUDIO", "无法读取音频。", "请检查视频的音轨。") from exc
    return np.frombuffer(decoded.stdout, dtype="<f4")


@lru_cache(maxsize=2)
def _load_recognizer(model_dir: Path, model: str, language: str):
    import sherpa_onnx

    spec = FAST_ASR_SPECS[model]
    paths = {name.split(".", 1)[0].removeprefix("turbo-"): str(model_dir / name) for name in spec.files}
    options = dict(spec.options)
    if model in {DEFAULT_MODEL, "whisper-turbo"}:
        options["language"] = language
    factory = getattr(sherpa_onnx.OfflineRecognizer, spec.factory)
    recognizer = factory(
        num_threads=max(1, min(8, (os.cpu_count() or 4) // 2)),
        provider="cpu",
        **paths,
        **options,
    )
    return recognizer, threading.Lock()


def _speech_chunks(samples, vad_path: Path):
    import numpy as np
    import sherpa_onnx

    config = sherpa_onnx.VadModelConfig()
    config.sample_rate = _SAMPLE_RATE
    config.silero_vad.model = str(vad_path)
    config.silero_vad.threshold = 0.42
    config.silero_vad.min_silence_duration = 0.35
    config.silero_vad.min_speech_duration = 0.25
    config.silero_vad.max_speech_duration = 12.0
    vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=30)
    window = config.silero_vad.window_size

    def drain():
        while not vad.empty():
            segment = vad.front
            # The binding may return views into memory owned by the VAD queue.
            seg_samples = np.asarray(segment.samples, dtype=np.float32).copy()
            start_sample = int(segment.start)
            vad.pop()
            if 0 <= start_sample < len(samples) and seg_samples.size:
                yield start_sample, seg_samples[:len(samples) - start_sample]

    emitted = False
    for start in range(0, len(samples), window):
        chunk = samples[start:start + window]
        if len(chunk) < window:
            chunk = np.pad(chunk, (0, window - len(chunk)))
        vad.accept_waveform(chunk)
        for segment in drain():
            emitted = True
            yield segment
    vad.flush()
    for segment in drain():
        emitted = True
        yield segment
    if not emitted and 0 < len(samples) < 30 * _SAMPLE_RATE and np.any(samples):
        yield 0, samples


def _language_code(language: str | None) -> str:
    return (language or "").strip().removeprefix("<|").removesuffix("|>").lower().replace("_", "-").split("-")[0]


def transcribe_with_fast_asr(
    audio_path: str | Path, *, home: str | Path, model: str = DEFAULT_MODEL, language: str | None = None,
    start_ms: int | None = None, end_ms: int | None = None, progress=None, stage=None,
) -> tuple[list[dict[str, Any]], str | None]:
    offset = max(0, int(start_ms or 0))
    if end_ms is not None and end_ms <= offset:
        return [], language
    cache = fast_asr_cache_state(home, model)
    if not fast_asr_runtime_available(model) or not cache["cached"]:
        raise Video2AgentError("E_ASR_MISSING", "所选本地语音识别尚未就绪。", "请在设置中准备本地语音识别后重试。")
    canonical = canonical_fast_asr_model(model)
    model_dir = Path(cache["path"]).resolve()
    if stage:
        stage("正在准备本地语音识别")
    samples = _decode_audio(audio_path, Path(home).expanduser(), offset, end_ms)
    if not len(samples):
        return [], language
    hint = _language_code(language)
    if canonical == DEFAULT_MODEL:
        hint = hint if hint in _LANGUAGES else "auto"
    elif canonical != "whisper-turbo" or hint == "auto":
        hint = ""
    with _RECOGNIZER_LOCK:
        recognizer, lock = _load_recognizer(model_dir, canonical, hint)
    segments = []
    languages: Counter[str] = Counter()
    for start, chunk in _speech_chunks(samples, model_dir.parent / _VAD_FILE):
        with lock:
            stream = recognizer.create_stream()
            stream.accept_waveform(_SAMPLE_RATE, chunk)
            recognizer.decode_stream(stream)
            result = stream.result
        raw = result.text
        detected = _language_code(getattr(result, "lang", None))
        if canonical == DEFAULT_MODEL and detected not in _LANGUAGES:
            detected = next((tag for tag in _METADATA.findall(raw) if tag in _LANGUAGES), "")
        start_at = offset + round(start * 1000 / _SAMPLE_RATE)
        end_at = offset + round((start + len(chunk)) * 1000 / _SAMPLE_RATE)
        text = normalize_text(_METADATA.sub("", raw))
        if text:
            if detected:
                languages[detected] += len(chunk)
            segments.append({"start_ms": start_at, "end_ms": end_at, "text": text,
                             "confidence": None, "source": "asr"})
        if progress:
            progress(end_at)
    return segments, languages.most_common(1)[0][0] if languages else language


def transcribe_with_sensevoice(
    audio_path: str | Path, *, home: str | Path, language: str | None = None,
    start_ms: int | None = None, end_ms: int | None = None, progress=None, stage=None,
) -> tuple[list[dict[str, Any]], str | None]:
    return transcribe_with_fast_asr(
        audio_path, home=home, model=DEFAULT_MODEL, language=language,
        start_ms=start_ms, end_ms=end_ms, progress=progress, stage=stage,
    )
