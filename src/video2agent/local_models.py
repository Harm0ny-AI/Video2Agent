"""Local ASR model management.

Hardware tiers are recommendations, not a whitelist: any faster-whisper
model ID or local CTranslate2 directory can still be selected under Advanced.
Downloads are explicit user actions.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

from . import __version__, fast_asr
from .config import Config, default_home, save_config
from .os_ocr import os_ocr_info
from .text import whisper_cache_dir, whisper_cache_state, whisper_hub_dir
from .util import Video2AgentError, no_window_kwargs
from .visual import _custom_ocr_model_paths, ocr_engine

_LOG = logging.getLogger(__name__)
_ASR_EXTRAS = {"fast-asr", "asr"}
LEGACY_WHISPER_MODELS = ("small", "base", "tiny", "medium", "large-v3", "distil-large-v3", "large-v2", "large-v3-turbo")

TIERS = [
    {
        "id": "fast",
        "label": "极速推荐",
        "model": "sensevoice",
        "size": "约 229MB",
        "engine": "sherpa-onnx",
        "cpu": "任意 4 核 CPU",
        "cpu_short": "任意 4 核 CPU",
        "note": "默认推荐：中/英/日/韩/粤 5 语合一，纯 CPU 极速转写。",
    },
    {
        "id": "en_pro",
        "label": "英文/欧语专精",
        "model": "parakeet-v3",
        "size": "约 640MB",
        "engine": "sherpa-onnx",
        "cpu": "6 核 CPU / 8GB",
        "cpu_short": "6 核 8GB",
        "note": "英语及 25 种欧洲语言高精度与高吞吐，适合纯外语视频。",
    },
    {
        "id": "multi",
        "label": "99 语种全能",
        "model": "whisper-turbo",
        "size": "约 989MB",
        "engine": "sherpa-onnx",
        "cpu": "6–8 核 CPU / 8GB",
        "cpu_short": "6–8 核 8GB",
        "note": "覆盖 99 种语言与小语种的高速多语模型，兼顾准确率与速度。",
    },
    {
        "id": "zh_pro",
        "label": "中文/中英旗舰",
        "model": "firered-asr",
        "size": "约 1.66GB",
        "engine": "sherpa-onnx",
        "cpu": "8 核 CPU / 16GB",
        "cpu_short": "8 核 16GB",
        "note": "中文与中英混排（技术/编程词）高精度转写。",
    },
]


def _clean_model(model: str) -> str:
    value = str(model or "").strip()
    if not value or len(value) > 300 or any(ord(c) < 32 for c in value):
        raise Video2AgentError("E_MODEL_ARGS", "模型名称/路径格式不正确。", "填写模型 ID 或本地 CTranslate2 目录。")
    return value


def _package_version(name: str) -> str:
    if not name:
        return ""
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return ""


def asr_runtime_available() -> bool:
    """Check that the local recognizer can be imported without loading weights."""
    try:
        from faster_whisper import WhisperModel
    except Exception:
        return False
    return callable(WhisperModel)


def asr_model_for_runtime(model: str) -> str:
    # These Whisper presets became aliases for a different engine in 0.5.0.
    # A repo ID keeps downstream routing on Whisper when old weights exist.
    if model in {"large-v3-turbo", "turbo"} and not Path(model).is_dir():
        try:
            if whisper_cache_state(model)["cached"]:
                return "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
        except OSError:
            pass
    return model


def _is_cache_managed_asr_model(model: str) -> bool:
    if fast_asr.is_fast_asr_model(model):
        return True
    if Path(str(model)).expanduser().is_dir():
        return False
    path = whisper_cache_dir(model)
    return (path.parent == whisper_hub_dir() and path.name.startswith("models--")
            and path.resolve() == path.parent.resolve() / path.name)


def list_cached_asr_models(cfg: Config) -> list[dict[str, Any]]:
    models = []
    for model in fast_asr.FAST_ASR_SPECS:
        state = fast_asr.fast_asr_cache_state(cfg.home, model)
        if state["cached"]:
            models.append({"model": model, "bytes": state.get("bytes", 0), "path": state.get("path"),
                           "engine": "sherpa-onnx", "legacy": False, "uninstallable": True})

    hub = whisper_hub_dir()
    repos = {whisper_cache_dir(model): model for model in LEGACY_WHISPER_MODELS}
    for path in sorted(hub.glob("models--*")):
        if "whisper" not in path.name.lower() or not path.is_dir():
            continue
        parts = path.name.split("--")
        if len(parts) == 3 and all(parts):
            repos.setdefault(path, "/".join(parts[1:]))
    for path, model in repos.items():
        if path.parent != hub or not _is_cache_managed_asr_model(model):
            continue
        state = whisper_cache_state(model)
        if state["cached"]:
            models.append({"model": model, "bytes": state.get("bytes", 0), "path": state.get("path"),
                           "engine": "faster-whisper", "legacy": True, "uninstallable": True})
    return models


def asr_capability(model: str, home: str | Path | None = None) -> dict[str, Any]:
    """Report the runtime and weight-cache readiness independently."""
    model = asr_model_for_runtime(model)
    if fast_asr.is_fast_asr_model(model):
        state = fast_asr.fast_asr_cache_state(home or default_home(), model)
        runtime = fast_asr.fast_asr_runtime_available(model)
    else:
        state = whisper_cache_state(model)
        runtime = asr_runtime_available()
    return {**state, "model": model, "runtime_available": runtime, "usable": runtime and state["cached"]}


def cached_asr_route(cfg: Config, *, whisper_only: bool = False) -> tuple[bool, str | None]:
    """Return whether a runtime is available and the first ready local model."""
    preferred = asr_model_for_runtime(str(cfg.get("asr_model") or fast_asr.DEFAULT_MODEL))
    preferred_fast = fast_asr.canonical_fast_asr_model(preferred)
    whisper_runtime = None

    def whisper_cached(model: str) -> bool:
        try:
            return bool(whisper_cache_state(model).get("cached"))
        except OSError:
            return False

    if preferred_fast is None:
        whisper_runtime = asr_runtime_available()
        if whisper_runtime and whisper_cached(preferred):
            return True, preferred

    fast_runtime = False
    if not whisper_only:
        models = [name for name in fast_asr.FAST_ASR_SPECS if name != preferred_fast]
        if preferred_fast is not None:
            models.insert(0, preferred)
        for model in models:
            state = asr_capability(model, cfg.home)
            if state["usable"]:
                return True, model
            fast_runtime |= state["runtime_available"]

    if whisper_runtime is None:
        whisper_runtime = asr_runtime_available()
    if whisper_runtime:
        for model in LEGACY_WHISPER_MODELS:
            if model != preferred and whisper_cached(model):
                return True, asr_model_for_runtime(model)
        for item in list_cached_asr_models(cfg):
            if item["legacy"]:
                return True, asr_model_for_runtime(item["model"])
    return whisper_runtime or fast_runtime, None


def status(cfg: Config, model: str | None = None) -> dict[str, Any]:
    selected = _clean_model(model or str(cfg.get("asr_model") or fast_asr.DEFAULT_MODEL))
    state = asr_capability(selected, cfg.home)
    effective = state.get("model", selected)
    fast = fast_asr.is_fast_asr_model(effective)
    tier_model = fast_asr.canonical_fast_asr_model(effective) or selected
    tier = next((t for t in TIERS if t["model"] == tier_model), None)
    config_path = str(cfg.get("ocr_local_config") or "")
    engine_package, _ = ocr_engine()
    system = os_ocr_info() if engine_package == "os_ocr" else {}
    system_available = bool(system.get("available"))
    zero_install = system_available or engine_package == "lite_ocr"
    if engine_package == "os_ocr":
        engine_package = system.get("engine", "")
    ocr_name = {"windows_ocr": "Windows OCR", "apple_vision": "Apple Vision", "lite_ocr": "Built-in OCR"}.get(
        engine_package, "RapidOCR",
    )
    ocr_model = "System Built-in" if system_available else ("PP-OCRv6" if engine_package == "rapidocr" else "PP-OCRv4")
    distribution = "rapidocr-onnxruntime" if engine_package == "legacy" else engine_package
    return {
        "ok": True,
        "asr": {
            "selected": selected,
            "extra": "fast-asr" if fast else "asr",
            "cached": bool(state.get("cached")),
            "uninstallable": bool(state.get("cached")) and _is_cache_managed_asr_model(effective),
            "runtime_available": state["runtime_available"],
            "usable": state["usable"],
            "bytes": int(state.get("bytes") or 0),
            "path": state.get("path"),
        },
        "tiers": TIERS,
        "cached_models": list_cached_asr_models(cfg),
        "tier": tier["id"] if tier else "custom",
        "custom": tier is None,
        "ocr": {
            "available": bool(engine_package),
            "engine": ocr_name,
            # rapidocr 3.x ships a pure-Python wheel (works on 3.13); the legacy
            # rapidocr-onnxruntime is kept as a fallback for existing installs.
            "engine_package": engine_package,
            "version": "" if zero_install else _package_version(distribution),
            "model": ocr_model,
            "zero_install": zero_install,
            "builtin": not bool(config_path),
            "selected": "custom" if config_path else "builtin",
            "config_path": config_path,
            "config_exists": bool(config_path and Path(config_path).expanduser().is_file()),
            "uninstallable": bool(config_path),
            "python": "%d.%d" % sys.version_info[:2],
            "extra_available": True,
        },
    }


def _ocr_config_from_path(raw: str) -> str:
    path = Path(raw).expanduser()
    if path.is_file() and path.suffix.lower() in (".yaml", ".yml"):
        return str(path.resolve())
    if path.is_dir():
        for name in ("config.yaml", "config.yml"):
            candidate = path / name
            if candidate.is_file():
                return str(candidate.resolve())
    return ""


def _ocr_config_from_huggingface(cfg: Config, repo_id: str) -> str:
    try:
        from huggingface_hub import snapshot_download
    except Exception as exc:  # noqa: BLE001
        raise Video2AgentError("E_OCR_MODEL", "huggingface_hub 未安装，无法下载 OCR 模型。", "pip install huggingface_hub") from exc
    try:
        root = Path(snapshot_download(
            repo_id=repo_id,
            allow_patterns=["*.yaml", "*.yml", "*.onnx", "*.txt", "*.json"],
        ))
    except Exception as exc:  # noqa: BLE001
        raise Video2AgentError(
            "E_OCR_MODEL",
            f"无法下载 HuggingFace OCR 模型：{exc}",
            "检查模型 ID/网络；该仓库需要提供 RapidOCR 模型或配置。",
        ) from exc

    onnx = [p for p in root.rglob("*.onnx") if p.is_file()]
    if not onnx:
        for candidate in sorted(root.rglob("config.y*ml")):
            if candidate.is_file():
                return str(candidate.resolve())
        raise Video2AgentError(
            "E_OCR_MODEL",
            "该 HuggingFace 仓库没有 ONNX 模型或 RapidOCR 配置。",
            "使用包含 det/rec ONNX 文件的 RapidOCR 仓库，或本地模型目录。",
        )

    def pick(kind: str) -> Path | None:
        candidates = [p for p in onnx if kind in p.name.lower()]
        if not candidates:
            return None
        return sorted(
            candidates,
            key=lambda p: (
                0 if "pp-ocrv4" in p.name.lower() and "server" not in p.name.lower() else 1,
                0 if "pp-ocrv4" in p.name.lower() else 1,
                len(p.name),
            ),
        )[0]

    det, rec, cls = pick("det"), pick("rec"), pick("cls")
    if not det or not rec:
        raise Video2AgentError(
            "E_OCR_MODEL",
            "HuggingFace 仓库缺少 det/rec ONNX 模型。",
            "使用包含检测和识别 ONNX 的 RapidOCR 模型仓库。",
        )
    try:
        import yaml
    except Exception as exc:  # noqa: BLE001
        raise Video2AgentError("E_OCR_MODEL", "无法生成 RapidOCR 配置。", "检查 PyYAML 和 RapidOCR 安装。") from exc
    try:
        import rapidocr_onnxruntime
    except Exception:  # The legacy runtime may not be installed or importable.
        data = {}
    else:
        base = Path(rapidocr_onnxruntime.__file__).parent / "config.yaml"
        data = yaml.safe_load(base.read_text(encoding="utf-8"))
    data.setdefault("Det", {})["model_path"] = str(det.absolute())
    data.setdefault("Rec", {})["model_path"] = str(rec.absolute())
    if cls:
        data.setdefault("Cls", {})["model_path"] = str(cls.absolute())
    slug = repo_id.replace("/", "__").replace("\\", "__")
    out = cfg.home / "models" / "ocr" / f"{slug}.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return str(out.resolve())


def select_ocr(cfg: Config, config_path: str = "") -> dict[str, Any]:
    """Select built-in RapidOCR, a local config/path, or a HuggingFace repo.

    HuggingFace repos are downloaded as ONNX files and a RapidOCR config is
    generated, so the model ID alone is enough. Repos that ship a config are
    accepted too.
    """
    raw = str(config_path or "").strip()
    if raw:
        resolved = _ocr_config_from_path(raw)
        if not resolved:
            hf_like = (
                "/" in raw and "\\" not in raw and ":" not in raw
                and raw.count("/") == 1 and not raw.startswith(("/", "."))
            )
            if hf_like:
                resolved = _ocr_config_from_huggingface(cfg, raw)
            if not resolved:
                raise Video2AgentError(
                    "E_OCR_MODEL",
                    "需要 HuggingFace 模型 ID、本地 RapidOCR 配置，或包含 config.yaml 的目录。",
                    "例如 SWHL/RapidOCR 这类仓库，或本地 .yaml/.yml 文件。",
                )
        cfg.set("ocr_local_config", resolved)
    else:
        cfg.set("ocr_local_config", None)
    save_config(cfg)
    return status(cfg)


def uninstall_ocr(cfg: Config, config_path: str = "") -> dict[str, Any]:
    target = str(config_path or cfg.get("ocr_local_config") or "")
    removed = False
    if target:
        path = Path(os.path.abspath(Path(target).expanduser()))
        root = Path(os.path.abspath(cfg.home / "models" / "ocr"))
        if (path.suffix.lower() in {".yaml", ".yml"} and path.is_file()
                and path.is_relative_to(root) and path.resolve() == path
                and root.resolve().is_relative_to(cfg.home.resolve())):
            hub = whisper_hub_dir().resolve()
            repos = set()
            for value in (_custom_ocr_model_paths(str(path)) or {}).values():
                model = Path(os.path.abspath(value))
                # Preserve the snapshot's lexical path for HF's blob symlinks.
                # Resolve the parent separately to support a linked cache root.
                for repo in model.parents:
                    if (repo.name.startswith("models--") and repo.parent.resolve() == hub
                            and repo.resolve() == hub / repo.name and repo.is_dir()):
                        repos.add(repo)
                        break
            for repo in sorted(repos):
                shutil.rmtree(repo)
            path.unlink()
            removed = True
    cfg.set("ocr_local_config", None)
    save_config(cfg)
    return {"ok": True, "removed": removed, **status(cfg)}


def select(cfg: Config, model: str) -> dict[str, Any]:
    value = asr_model_for_runtime(_clean_model(model))
    cfg.set("asr_model", value)
    save_config(cfg)
    return status(cfg, value)


def _is_ephemeral_uvx() -> bool:
    def path_parts(path: Path) -> tuple[str, ...]:
        return tuple(part.casefold() for part in path.parts)

    cache_dir = os.environ.get("UV_CACHE_DIR")
    cache = Path(cache_dir).expanduser() if cache_dir else None
    cache_roots = {path_parts(cache.absolute()), path_parts(cache.resolve())} if cache else set()
    for runtime in (Path(sys.executable), Path(sys.prefix)):
        # A uv environment can point at a shared Python via a symlink.
        for parts in {path_parts(runtime.absolute()), path_parts(runtime.resolve())}:
            for index, part in enumerate(parts):
                if not part.startswith(("archive-v", "ephemeral", "environments-v")):
                    continue
                parent = parts[:index]
                if (any(parent[:len(root)] == root for root in cache_roots)
                        or parent[-1:] in {("uv",), ("uv-cache",)}
                        or parent[-2:] == ("uv", "cache")):
                    return True
    return False


def detect_python_installer() -> dict[str, Any]:
    if _is_ephemeral_uvx():
        mode, prefix = "ephemeral_uvx", None
    elif importlib.util.find_spec("pip") is not None:
        mode, prefix = "pip", [sys.executable, "-m", "pip", "install"]
    elif uv := shutil.which("uv"):
        mode, prefix = "uv_pip", [uv, "pip", "install", "--python", sys.executable]
    else:
        mode, prefix = "unavailable", None
    return {"mode": mode, "can_install_python_extras": prefix is not None, "cmd_prefix": prefix}


def install_extra_runtime(extra: str) -> dict[str, Any]:
    if extra not in _ASR_EXTRAS:
        raise Video2AgentError("E_INSTALL_COMPONENT", "无法启用所选本地语音识别组件。")
    installer = detect_python_installer()
    pkg = f"video2agent[{extra}]=={__version__}"
    mode = installer["mode"]
    prefix = installer["cmd_prefix"]
    if mode == "ephemeral_uvx":
        raise Video2AgentError(
            "E_EPHEMERAL_ENV", "当前是临时会话，请先长期安装再启用本地语音识别。",
            f'uv tool install "video2agent[{extra}]"',
        )
    command = "uv tool install" if mode == "uv_pip" else "pip install"
    remedy = f'{command} "{pkg}"'
    if prefix is None:
        raise Video2AgentError("E_INSTALL_COMPONENT", "当前环境无法自动启用本地语音识别。", remedy)

    for index in ("https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple"):
        try:
            proc = subprocess.run(
                [*prefix, "--index-url", index, pkg],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=300, **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _LOG.debug("ASR runtime install failed at %s: %s", index, exc)
            continue
        if proc.returncode == 0:
            importlib.invalidate_caches()
            return {"ok": True, "extra": extra}
        _LOG.debug("ASR runtime install failed at %s: %s", index, proc.stderr or proc.stdout)
    raise Video2AgentError("E_INSTALL_COMPONENT", "无法启用本地语音识别。", remedy)


def setup_local_asr(cfg: Config, model: str = "") -> dict[str, Any]:
    value = asr_model_for_runtime(_clean_model(model or str(cfg.get("asr_model") or fast_asr.DEFAULT_MODEL)))
    asr = select(cfg, value)["asr"]
    extra = asr["extra"]
    install_needed = not asr["runtime_available"]
    download_needed = not asr["cached"]
    if install_needed:
        install_extra_runtime(extra)
        available = (
            fast_asr.fast_asr_runtime_available(value) if extra == "fast-asr" else asr_runtime_available()
        )
        if not available:
            raise Video2AgentError(
                "E_ASR_MISSING", "本地语音识别尚未就绪。", "请重新打开终端后再运行 video2agent models setup。",
            )
    if download_needed:
        download(cfg, value)
    result = status(cfg, value)
    if not result["asr"]["usable"]:
        raise Video2AgentError("E_ASR_MISSING", "本地语音识别尚未就绪。", "请再次运行 video2agent models setup。")
    return {
        "ok": True, "model": value, "extra": extra,
        "installed_runtime": install_needed, "downloaded_model": download_needed,
        **result,
    }


def download(cfg: Config, model: str = "") -> dict[str, Any]:
    value = _clean_model(model or str(cfg.get("asr_model") or fast_asr.DEFAULT_MODEL))
    effective = asr_model_for_runtime(value)
    if fast_asr.is_fast_asr_model(effective):
        return fast_asr.download_fast_asr(cfg, value)
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        raise Video2AgentError("E_ASR_MISSING", "尚未启用本地语音识别。", "请打开设置页（video2agent ui）启用本地识别，再下载模型。") from exc
    try:
        WhisperModel(os.path.expanduser(effective), device="cpu", compute_type="int8")
    except Exception as exc:  # noqa: BLE001
        raise Video2AgentError("E_MODEL_DOWNLOAD", "无法下载或加载语音模型。", "检查模型名称、网络和磁盘空间后重试。") from exc
    state = whisper_cache_state(effective)
    if not state.get("cached"):
        raise Video2AgentError("E_MODEL_DOWNLOAD", "模型还没有落盘。", "检查网络和磁盘空间后重试。")
    return {
        "ok": True,
        "model": value,
        "cached": True,
        "bytes": state.get("bytes", 0),
        "path": state.get("path"),
    }


def uninstall(cfg: Config, model: str = "") -> dict[str, Any]:
    value = _clean_model(model or str(cfg.get("asr_model") or fast_asr.DEFAULT_MODEL))
    effective = asr_model_for_runtime(value)
    if fast_asr.is_fast_asr_model(effective):
        removed = fast_asr.uninstall_fast_asr(cfg, value)
        return {"ok": True, "model": value, "removed": removed, **status(cfg, value)}
    path = whisper_cache_dir(effective)
    if not path.is_dir():
        return {"ok": True, "model": value, "removed": False, **status(cfg, value)}
    # Only remove HuggingFace cache directories. A user-supplied local
    # CTranslate2 directory is theirs; never delete it from Settings.
    if not _is_cache_managed_asr_model(effective):
        raise Video2AgentError(
            "E_MODEL_UNINSTALL",
            "这是自定义本地模型路径，设置页不会删除它。",
            "如需删除，请手动管理该目录。",
        )
    if effective != value and cfg.get("asr_model") == value:
        # Keep old saved aliases pointing at Whisper after its cache is gone.
        cfg.set("asr_model", effective)
        save_config(cfg)
    shutil.rmtree(path)
    return {"ok": True, "model": value, "removed": True, **status(cfg, effective)}
