"""SiliconFlow cloud ASR/OCR and the local secret store.

The key is never written to `ui-settings.json`, never put in argv, never returned
by a route, and never logged. Storage is per platform:

- Windows: DPAPI (encryption bound to the current Windows user);
- macOS: the login Keychain (`security find/add/delete-generic-password`);
- Linux/other: a 0600 file under `$VIDEO2AGENT_HOME/secrets/cloud.key`.

`SILICONFLOW_API_KEY` / `VIDEO2AGENT_CLOUD_API_KEY` still work everywhere and win
over a stored key. Saving in Settings used to be Windows-only; that made the
cloud ASR/OCR path unusable on macOS (DPAPI error), which is fixed here.
"""

from __future__ import annotations

import base64
import ctypes
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, wait
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from typing import Any
from urllib.parse import urlparse

import requests

from .config import Config
from .ffmpeg_tools import require_tool as require_media_tool
from .util import Video2AgentError, run

PROVIDER = "siliconflow"
BASE_URL = "https://api.siliconflow.cn/v1"
SITE_URL = "https://cloud.siliconflow.cn"
INTERNATIONAL_URL = "https://www.siliconflow.com"
DEFAULT_ASR = "FunAudioLLM/SenseVoiceSmall"
_LEGACY_DEFAULT_ASR = frozenset({"XingChenAGI/XingChenASR-V3.2-Ultra"})
DEFAULT_OCR = "deepseek-ai/DeepSeek-OCR"
MODEL_OPTIONS = {
    "asr": [DEFAULT_ASR, "XingChenAGI/XingChenASR-V3.2-Ultra", "whisper-1"],
    "ocr": [DEFAULT_OCR, "gpt-4o-mini", "gpt-4o"],
}
PROVIDER_PRESETS = [
    {
        "id": "siliconflow",
        "label": "SiliconFlow",
        "base_url": BASE_URL,
        "site_url": SITE_URL,
        "international_url": INTERNATIONAL_URL,
    },
    {
        "id": "custom",
        "label": "自定义（OpenAI 兼容）",
        "base_url": "",
        "site_url": None,
        "international_url": None,
    },
]


class _Blob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi(data: bytes, protect: bool) -> bytes:
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        # Unreachable through load_key/save_key on macOS/Linux (they use the
        # Keychain or a 0600 file); kept as a guard for direct callers.
        raise Video2AgentError(
            "E_CLOUD_SECRET_STORE",
            "当前系统没有可用的 Windows DPAPI 密钥存储。",
            "改用 SILICONFLOW_API_KEY 环境变量。",
        )
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    buffer = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    target = _Blob()
    ok = fn(
        ctypes.byref(source),
        ctypes.c_wchar_p("Video2Agent cloud API key") if protect else None,
        None, None, None, 0x01,  # CRYPTPROTECT_UI_FORBIDDEN
        ctypes.byref(target),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def _secret_path(cfg: Config) -> Path:
    return cfg.home / "secrets" / "cloud.bin"


def _secret_backend() -> str:
    """Which OS store protects the saved key."""
    if os.name == "nt":
        return "dpapi"
    if sys.platform == "darwin":
        return "keychain"
    return "file"


_KEYCHAIN_SERVICE = "video2agent.cloud"
_KEYCHAIN_ACCOUNT = "video2agent"


def _keychain(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["security", *args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Video2AgentError(
            "E_CLOUD_SECRET_STORE",
            "无法调用 macOS 钥匙串（security 命令）。",
            "重新打开设置页保存 Key；或改用 SILICONFLOW_API_KEY 环境变量。",
        ) from exc


def _keychain_missing(proc: subprocess.CompletedProcess) -> bool:
    text = ((proc.stderr or "") + (proc.stdout or "")).lower()
    return proc.returncode == 44 or "could not be found" in text or "找不到" in text


def _keychain_read() -> str | None:
    proc = _keychain(
        "find-generic-password", "-a", _KEYCHAIN_ACCOUNT, "-s", _KEYCHAIN_SERVICE, "-w"
    )
    if proc.returncode == 0:
        return (proc.stdout or "").strip() or None
    if _keychain_missing(proc):
        return None
    raise Video2AgentError(
        "E_CLOUD_SECRET_STORE",
        "无法从 macOS 钥匙串读取云端 Key。",
        "打开“钥匙串访问”检查 video2agent.cloud 条目，或重新保存 Key。",
    )


def _keychain_write(key: str) -> None:
    proc = _keychain(
        "add-generic-password", "-U",
        "-a", _KEYCHAIN_ACCOUNT, "-s", _KEYCHAIN_SERVICE, "-w", key,
    )
    if proc.returncode != 0:
        raise Video2AgentError(
            "E_CLOUD_SECRET_STORE",
            "无法把云端 Key 保存到 macOS 钥匙串。",
            "重试一次；仍失败时用 SILICONFLOW_API_KEY 环境变量。",
        )


def _keychain_clear() -> None:
    proc = _keychain(
        "delete-generic-password", "-a", _KEYCHAIN_ACCOUNT, "-s", _KEYCHAIN_SERVICE
    )
    if proc.returncode != 0 and not _keychain_missing(proc):
        raise Video2AgentError(
            "E_CLOUD_CLEAR",
            "无法从 macOS 钥匙串删除云端 Key。",
            "打开“钥匙串访问”手动删除 video2agent.cloud 条目。",
        )


def _file_secret_path(cfg: Config) -> Path:
    return cfg.home / "secrets" / "cloud.key"


def _file_read(cfg: Config) -> str | None:
    path = _file_secret_path(cfg)
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError as exc:
        raise Video2AgentError(
            "E_CLOUD_SECRET_STORE",
            "云端 Key 文件无法读取。",
            "重新保存 Key，或删除 secrets/cloud.key 后重试。",
        ) from exc


def _file_write(cfg: Config, key: str) -> None:
    path = _file_secret_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".key.tmp-" + str(os.getpid()))
    tmp.write_text(key, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _file_clear(cfg: Config) -> None:
    _file_secret_path(cfg).unlink(missing_ok=True)
    _file_secret_path(cfg).with_suffix(".key.tmp").unlink(missing_ok=True)


def _has_stored_key(cfg: Config) -> bool:
    backend = _secret_backend()
    if backend == "dpapi":
        return _secret_path(cfg).is_file()
    if backend == "keychain":
        try:
            return _keychain_read() is not None
        except Video2AgentError:
            return False
    return _file_secret_path(cfg).is_file()


def _config_path(cfg: Config) -> Path:
    return cfg.home / "cloud.json"


def _read_config(cfg: Config) -> dict[str, Any]:
    defaults = {
        "provider": PROVIDER,
        "base_url": BASE_URL,
        "asr_model": DEFAULT_ASR,
        "ocr_model": DEFAULT_OCR,
        "ocr_enabled": False,
        "asr_enabled": True,
        "generic_env_key_enabled": True,
    }
    path = _config_path(cfg)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update({k: data[k] for k in defaults if k in data})
                model = defaults["asr_model"]
                if defaults["provider"] == PROVIDER and isinstance(model, str) and model in _LEGACY_DEFAULT_ASR:
                    if data.get("asr_model_pinned"):
                        defaults["asr_model_pinned"] = True
                    else:
                        defaults["asr_model"] = DEFAULT_ASR
            else:
                defaults["corrupt"] = True
        except Exception:
            # A corrupt file must not silently retarget a stored key at the
            # default SiliconFlow endpoint: that uploads audio to a provider the
            # user never configured. Mark it so callers disable cloud instead.
            defaults["corrupt"] = True
    return defaults


def _write_config(cfg: Config, patch: dict[str, Any]) -> dict[str, Any]:
    data = _read_config(cfg)
    # Only a full provider reset may overwrite a corrupt file; a toggle must not
    # silently adopt the default provider while a custom key is still stored.
    if data.get("corrupt") and not {"provider", "base_url"} <= set(patch):
        raise Video2AgentError(
            "E_CLOUD_CONFIG",
            "cloud.json 已损坏，无法确定当前服务商",
            "在设置页重新填写服务商与 Base URL 并保存（会重建配置）。",
        )
    data.pop("corrupt", None)
    data.update({k: patch[k] for k in data if k in patch})
    if patch.get("asr_model_pinned", data.get("asr_model_pinned")):
        data["asr_model_pinned"] = True
    else:
        data.pop("asr_model_pinned", None)
    path = _config_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic: an interrupted write used to leave unparseable JSON, which then
    # silently changed the provider.
    # Unique per process: a fixed .tmp name lets two concurrent writers collide.
    tmp = path.with_suffix(".json.tmp-" + str(os.getpid()))
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return data


def _clean_text(value: Any, field: str, limit: int = 200) -> str:
    text = str(value or "").strip()
    if not text:
        raise Video2AgentError("E_CLOUD_CONFIG", f"{field}不能为空。", "填写服务商信息和模型 ID。")
    if len(text) > limit or any(ord(c) < 32 for c in text):
        raise Video2AgentError("E_CLOUD_CONFIG", f"{field}格式不正确。", "检查后重试。")
    return text


def _validate_base_url(value: Any) -> str:
    raw = _clean_text(value, "Base URL", 500).rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise Video2AgentError("E_CLOUD_CONFIG", "Base URL 必须是完整的 http(s) 地址。", "例如 https://api.example.com/v1。")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise Video2AgentError(
            "E_CLOUD_CONFIG",
            "远程服务必须使用 HTTPS；HTTP 只允许本机地址。",
            "换成 HTTPS 地址，或用 localhost 上的本地兼容服务。",
        )
    return raw


def save_config(cfg: Config, payload: dict[str, Any]) -> dict[str, Any]:
    """Save any OpenAI-compatible provider/model choice, not just SiliconFlow.

    The key is intentionally cleared when the provider/base URL changes: a key
    issued by one service must never be silently sent to another endpoint.
    """
    old = _read_config(cfg)
    provider = _clean_text(payload.get("provider") or old["provider"], "服务商", 80)
    base_url = _validate_base_url(payload.get("base_url") or old["base_url"])
    requested_asr = payload.get("asr_model")
    asr_model = _clean_text(requested_asr or old["asr_model"], "ASR 模型")
    asr_model_pinned = False
    if provider == PROVIDER and asr_model in _LEGACY_DEFAULT_ASR:
        asr_model_pinned = bool(requested_asr or old.get("asr_model_pinned"))
        if not asr_model_pinned:
            asr_model = DEFAULT_ASR
    ocr_model = _clean_text(payload.get("ocr_model") or old["ocr_model"], "OCR 模型")
    asr_enabled = bool(payload.get("asr_enabled", old.get("asr_enabled", True)))
    # A corrupt file means we never learned which endpoint the stored key belongs
    # to: treat the save as an endpoint change so the key is not silently reused.
    changed_endpoint = (provider != old["provider"] or base_url != old["base_url"]
                        or bool(old.get("corrupt")))
    # Clear the old key FIRST: if the new endpoint is persisted while the key
    # deletion fails, the next request would send the old key to the new host.
    cleared = False
    if changed_endpoint:
        clear_key(cfg)
        cleared = True
    try:
        data = _write_config(cfg, {
            "provider": provider,
            "base_url": base_url,
            "asr_model": asr_model,
            "asr_model_pinned": asr_model_pinned,
            "ocr_model": ocr_model,
            "asr_enabled": asr_enabled,
            # A generic environment key has no provider binding of its own.
            "generic_env_key_enabled": not changed_endpoint and old["generic_env_key_enabled"],
        })
    except Exception as exc:
        # The key is already gone at this point; say so instead of a bare failure
        # that leaves the user wondering why cloud turned itself off.
        if cleared:
            raise Video2AgentError(
                "E_CLOUD_CONFIG",
                f"切换服务商时已清除旧 Key，但保存新配置失败：{exc}",
                "重新填写服务商与 Base URL，再粘贴 Key 保存一次。",
            ) from exc
        raise
    # An environment key (VIDEO2AGENT_CLOUD_API_KEY / SILICONFLOW_API_KEY) survives
    # a clear, so claiming "key cleared" next to it told the UI cloud was off while
    # audio still went out with that key. Report what is actually in effect.
    state = status(cfg)
    return {
        "ok": True,
        "provider": data["provider"],
        "base_url": data["base_url"],
        "asr_model": data["asr_model"],
        "ocr_model": data["ocr_model"],
        "asr_enabled": bool(data.get("asr_enabled", True)),
        "key_cleared": bool(cleared and state.get("source") != "env"),
        "configured": bool(state.get("configured")),
        "source": state.get("source"),
        "last4": state.get("last4") or "",
    }


set_config = save_config


def _key_last4(key: str) -> str:
    return key[-4:] if len(key) >= 4 else ""


def load_key(cfg: Config, *, data: dict[str, Any] | None = None) -> str | None:
    backend = _secret_backend()
    stored: str | None = None
    try:
        if backend == "dpapi":
            path = _secret_path(cfg)
            if path.is_file():
                stored = _dpapi(path.read_bytes(), protect=False).decode("utf-8").strip() or None
        elif backend == "keychain":
            stored = _keychain_read()
        else:
            stored = _file_read(cfg)
    except Video2AgentError:
        raise
    except Exception as exc:
        raise Video2AgentError(
            "E_CLOUD_SECRET_STORE",
            "云端 Key 无法读取。",
            "重新在设置页保存 Key。" if backend != "dpapi" else "重新在设置页保存 Key；如果换了 Windows 用户，需要重新保存。",
        ) from exc
    if stored:
        return stored
    data = _read_config(cfg) if data is None else data
    if data.get("corrupt"):
        return None
    if data.get("generic_env_key_enabled", True) is True:
        generic_key = os.environ.get("VIDEO2AGENT_CLOUD_API_KEY")
        if generic_key:
            return generic_key
    if data.get("provider") == PROVIDER:
        base_url = data.get("base_url")
        if isinstance(base_url, str) and "\\" not in base_url and not any(ch.isspace() for ch in base_url):
            try:
                url = urlparse(base_url)
                if (url.scheme == "https" and url.username is None
                        and url.hostname in {"api.siliconflow.cn", "api.siliconflow.com"}):
                    return os.environ.get("SILICONFLOW_API_KEY") or None
            except ValueError:
                pass
    return None


def save_key(cfg: Config, key: str) -> dict[str, Any]:
    key = (key or "").strip()
    if len(key) < 8 or len(key) > 500 or any(c.isspace() for c in key):
        raise Video2AgentError("E_CLOUD_KEY", "API Key 格式不正确。", "粘贴服务商控制台生成的完整 Key。")
    backend = _secret_backend()
    if backend == "dpapi":
        path = _secret_path(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            encrypted = _dpapi(key.encode("utf-8"), protect=True)
        except OSError as exc:
            raise Video2AgentError(
                "E_CLOUD_SECRET_STORE",
                "当前 Windows 用户无法使用系统加密服务，新密钥未保存。",
                "请在已登录的 Windows 用户会话中重试，或通过 VIDEO2AGENT_CLOUD_API_KEY 提供密钥。",
            ) from exc
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(encrypted)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(path)
    elif backend == "keychain":
        _keychain_write(key)
    else:
        _file_write(cfg, key)
    return {"ok": True, "configured": True, "last4": _key_last4(key), "backend": backend}


def clear_key(cfg: Config) -> dict[str, Any]:
    backend = _secret_backend()
    try:
        if backend == "dpapi":
            path = _secret_path(cfg)
            path.unlink(missing_ok=True)
            path.with_suffix(".tmp").unlink(missing_ok=True)
        elif backend == "keychain":
            _keychain_clear()
        else:
            _file_clear(cfg)
        # Never leave a secret in another backend's legacy file behind.
        if backend != "dpapi":
            _secret_path(cfg).unlink(missing_ok=True)
        if backend != "file":
            _file_secret_path(cfg).unlink(missing_ok=True)
    except Video2AgentError:
        raise
    except OSError as exc:
        raise Video2AgentError(
            "E_CLOUD_CLEAR",
            "无法删除已保存的 API Key。",
            "关闭占用该文件的程序后重试，或手动删除 secrets/ 下的密钥文件。",
        ) from exc
    return {"ok": True, "configured": False}


def configured(cfg: Config) -> bool:
    try:
        # A corrupt cloud.json means we cannot know the provider; never upload
        # audio to a guessed endpoint just because a key exists.
        data = _read_config(cfg)
        if data.get("corrupt"):
            return False
        return bool(load_key(cfg, data=data))
    except Video2AgentError:
        return False


def ocr_enabled(cfg: Config) -> bool:
    return bool(_read_config(cfg).get("ocr_enabled"))


def ocr_ready(cfg: Config) -> bool:
    """Whether the user has connected and enabled cloud OCR."""
    return configured(cfg) and ocr_enabled(cfg)


def set_ocr_enabled(cfg: Config, enabled: bool) -> dict[str, Any]:
    data = _write_config(cfg, {"ocr_enabled": bool(enabled)})
    return {"ok": True, "ocr_enabled": data["ocr_enabled"]}


def asr_enabled(cfg: Config) -> bool:
    return bool(_read_config(cfg).get("asr_enabled", True))


def asr_ready(cfg: Config) -> bool:
    """Whether the user has connected and enabled cloud speech recognition."""
    return configured(cfg) and asr_enabled(cfg)


def set_asr_enabled(cfg: Config, enabled: bool) -> dict[str, Any]:
    data = _write_config(cfg, {"asr_enabled": bool(enabled)})
    return {"ok": True, "asr_enabled": data["asr_enabled"]}


def status(cfg: Config) -> dict[str, Any]:
    data = _read_config(cfg)
    try:
        key = load_key(cfg, data=data)
        key_error = None
    except Video2AgentError as exc:
        key = None
        key_error = exc.as_dict()
    preset = next((p for p in PROVIDER_PRESETS if p["id"] == data["provider"]), None)
    return {
        "ok": True,
        "provider": data["provider"],
        "provider_label": (preset or {}).get("label") or data["provider"],
        "base_url": data["base_url"],
        "asr_model": data["asr_model"],
        "ocr_model": data["ocr_model"],
        "ocr_enabled": bool(data["ocr_enabled"]),
        "asr_enabled": bool(data.get("asr_enabled", True)),
        "configured": bool(key) and not data.get("corrupt"),
        "backend": _secret_backend(),
        "source": (
            "env" if key and not _has_stored_key(cfg)
            else (_secret_backend() if key else None)
        ),
        "last4": _key_last4(key) if key else "",
        "site_url": SITE_URL,
        # Older DSH clients fall back to a bundled referral link if this is absent.
        "invite_url": SITE_URL,
        "international_url": INTERNATIONAL_URL,
        "models": MODEL_OPTIONS,
        "presets": PROVIDER_PRESETS,
        "default_models": {"asr": DEFAULT_ASR, "ocr": DEFAULT_OCR},
        "key_error": key_error,
        # The settings page must show 读取失败 rather than a guessed provider.
        "corrupt": bool(data.get("corrupt")),
    }


def _cloud_error(response: requests.Response, what: str) -> Video2AgentError:
    code = None
    try:
        code = response.json().get("code")
    except Exception:
        pass
    if response.status_code == 402 or code == 30001:
        return Video2AgentError(
            "E_CLOUD_BALANCE",
            "云端服务商返回余额不足。",
            "请检查服务商账户额度，或打开设置页（video2agent ui）更新 API Key。",
        )
    if response.status_code == 401 or code in (401, 10001):
        return Video2AgentError("E_CLOUD_AUTH", "服务商 API Key 无效或已失效。", "请打开设置页（video2agent ui）更新 API Key。")
    if response.status_code == 429:
        return Video2AgentError("E_CLOUD_RATE", "服务商限流。", "稍后再试；不要连续重试付费请求。")
    return Video2AgentError("E_CLOUD_API", f"{what}失败，服务商未能完成请求。", "请在设置页（video2agent ui）检查云端连接和模型。")


def _headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def test(cfg: Config) -> dict[str, Any]:
    data = _read_config(cfg)
    key = load_key(cfg, data=data)
    if not key:
        raise Video2AgentError("E_CLOUD_NOT_CONFIGURED", "尚未连接云端服务。", "请打开设置页（video2agent ui）填写服务商提供的 API Key。")
    if data.get("corrupt"):
        raise Video2AgentError(
            "E_CLOUD_CONFIG",
            "cloud.json 已损坏，无法确定要把 Key 发往哪个服务商",
            "在设置页重新填写服务商与 Base URL 并保存后再测试。",
        )
    try:
        response = requests.get(data["base_url"] + "/models", headers=_headers(key), timeout=20)
    except requests.RequestException as exc:
        raise Video2AgentError("E_CLOUD_NETWORK", "无法连接云端服务商。", "检查网络后重试。") from exc
    if response.status_code != 200:
        raise _cloud_error(response, "检查连接")
    ids = {str(item.get("id")) for item in (response.json().get("data") or []) if isinstance(item, dict)}
    return {
        "ok": True,
        "models_seen": len(ids),
        "asr_available": data["asr_model"] in ids,
        "ocr_available": data["ocr_model"] in ids,
        "last4": _key_last4(key),
    }


def _ffmpeg(home: Path | None = None) -> str:
    return require_media_tool("ffmpeg", home, auto_install=True)


def _ffprobe(home: Path | None = None) -> str:
    return require_media_tool("ffprobe", home, auto_install=True)


def _duration(path: Path, *, home: Path | None = None, check_cancel: Callable[[], None] | None = None) -> float:
    out = run(
        [_ffprobe(home), "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        timeout=30, check_cancel=check_cancel,
    )
    try:
        return max(0.0, float(out.stdout.strip()))
    except ValueError:
        return 0.0


def _chunks(
    audio_path: Path, seconds: int = 300, *, home: Path | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> list[tuple[Path, float]]:
    total = _duration(audio_path, home=home, check_cancel=check_cancel)
    if total <= seconds and audio_path.stat().st_size <= 8 * 1024 * 1024:
        return [(audio_path, 0.0)]
    tmpdir = Path(tempfile.mkdtemp(prefix="vp-cloud-asr-"))
    chunks: list[tuple[Path, float]] = []
    start = 0.0
    index = 0
    use_aac = False
    try:
        while start < total:
            command = [_ffmpeg(home), "-y", "-loglevel", "error", "-ss", str(start), "-t", str(seconds),
                       "-i", str(audio_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k"]
            target = tmpdir / f"chunk-{index}.mp3"
            if not use_aac:
                result = run([*command, str(target)], timeout=180, check_cancel=check_cancel)
                # Some Windows builds exit successfully after writing only an
                # MP3 header. Use AAC for those builds and installations without MP3.
                use_aac = not (result.ok and target.is_file()
                               and _duration(target, home=home, check_cancel=check_cancel) > 0)
            if use_aac:
                target = target.with_suffix(".m4a")
                run([*command, "-c:a", "aac", str(target)], timeout=180, check=True,
                    error_code="E_CLOUD_AUDIO", check_cancel=check_cancel)
            if target.is_file() and (not use_aac or _duration(target, home=home, check_cancel=check_cancel) > 0):
                chunks.append((target, start))
            start += seconds
            index += 1
        expected = max(0, math.ceil(total / seconds))
        if not chunks or len(chunks) != expected:
            raise Video2AgentError(
                "E_CLOUD_AUDIO",
                f"音频切分不完整（{len(chunks)}/{expected} 段）。",
                "检查磁盘空间和 FFmpeg 后重试。",
            )
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    return chunks


def _retry_after(response: requests.Response) -> float:
    value = response.headers.get("Retry-After")
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            until = parsedate_to_datetime(value)
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0.0


def _request_with_retry(
    send: Callable[[], requests.Response], *, stop: Event | None = None, retry_read_timeout: bool = True,
) -> requests.Response:
    for attempt in range(3):
        if stop is not None and stop.is_set():
            raise CancelledError()
        retry_after = 0.0
        try:
            response = send()
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            if (isinstance(exc, requests.exceptions.SSLError) or attempt == 2
                    or (not retry_read_timeout and isinstance(exc, requests.ReadTimeout))):
                raise
        else:
            if attempt == 2 or not (response.status_code == 429 or 500 <= response.status_code < 600):
                return response
            retry_after = _retry_after(response)
            if retry_after > 30:
                return response
            response.close()
        delay = max(retry_after, 0.5 * 2**attempt + random.uniform(0, 0.25))
        if stop is None:
            time.sleep(delay)
        elif stop.wait(delay):
            raise CancelledError()
    raise AssertionError("Retry loop must return or raise on its final attempt")


def _asr_workers(chunk_count: int) -> int:
    try:
        configured_workers = int(os.environ.get("VIDEO2AGENT_CLOUD_ASR_CONCURRENCY", "3"))
    except ValueError:
        configured_workers = 3
    return min(chunk_count, max(1, min(6, configured_workers)))


def _clean_sensevoice_text(text: str) -> str:
    text = re.sub(r"<\|[^|]{1,24}\|>|[🎼👏😀😭🤧😷😪😊😡😔🤢😰😮]", "", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def transcribe(
    cfg: Config, audio_path: str | Path, *, language: str | None = None,
    progress: Callable[[int, int], None] | None = None,
    check_cancel: Callable[[], None] | None = None,
) -> dict[str, Any]:
    data = _read_config(cfg)
    key = load_key(cfg, data=data)
    if not key:
        raise Video2AgentError("E_CLOUD_NOT_CONFIGURED", "尚未连接云端服务。", "请打开设置页（video2agent ui）填写服务商提供的 API Key。")
    if data.get("corrupt"):
        raise Video2AgentError("E_CLOUD_CONFIG", "无法读取云端服务设置。", "请在设置页重新保存服务商信息。")
    model = data["asr_model"]
    segments: list[dict[str, Any]] = []
    # Qwen3-ASR rejects verbose_json and returns no segment timestamps. A 120s
    # chunk keeps a citation inside two minutes instead of one 30-minute blob.
    model_lower = model.lower()
    sensevoice_like = "sensevoice" in model_lower
    qwen_like = model_lower.startswith("qwen/") and not sensevoice_like
    if check_cancel:
        check_cancel()
    chunk_seconds = 45 if sensevoice_like else 120 if qwen_like else 300
    chunk_list = _chunks(Path(audio_path), seconds=chunk_seconds, home=cfg.home,
                         check_cancel=check_cancel)
    detected_language: str | None = None

    stop = Event()

    def transcribe_chunk(chunk: Path, audio: bytes) -> dict[str, Any]:
        mime = {".wav": "audio/wav", ".wave": "audio/wav", ".m4a": "audio/mp4"}.get(
            chunk.suffix.lower(), "audio/mpeg",
        )

        def post(fmt: str) -> requests.Response:
            def send() -> requests.Response:
                # Keep retries independent of the temporary files, which can be
                # removed as soon as the job stops waiting for HTTP.
                with BytesIO(audio) as handle:
                    return requests.post(
                        data["base_url"] + "/audio/transcriptions",
                        headers=_headers(key),
                        files={"file": (chunk.name, handle, mime)},
                        data={"model": model, "response_format": fmt},
                        timeout=(10, 120),
                    )

            try:
                return _request_with_retry(send, stop=stop if asynchronous else None, retry_read_timeout=False)
            except requests.RequestException as exc:
                raise Video2AgentError("E_CLOUD_NETWORK", "Could not reach the speech service.",
                                       "Check your connection and try again.") from exc

        response = post("json" if qwen_like else "verbose_json")
        if response.status_code == 400 and not qwen_like:
            # Some providers only support chunk-level text and duration.
            response.close()
            response = post("json")
        try:
            try:
                payload = response.json()
            except ValueError as exc:
                if response.status_code == 200:
                    raise Video2AgentError("E_CLOUD_API", "The speech service returned an unreadable result.") from exc
                payload = {}
            if response.status_code != 200 or not isinstance(payload, dict) or payload.get("code") not in (None, 0) or payload.get("error"):
                raise _cloud_error(response, "Speech recognition")
            return payload
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

    def report(done: int) -> None:
        if check_cancel:
            check_cancel()
        if progress:
            progress(done, len(chunk_list))

    def submit(index: int) -> Future[dict[str, Any]]:
        chunk = chunk_list[index][0]
        audio = chunk.read_bytes()
        future: Future[dict[str, Any]] = Future()

        def request() -> None:
            try:
                future.set_result(transcribe_chunk(chunk, audio))
            except Exception as exc:
                future.set_exception(exc)

        # Requests cannot interrupt a blocked socket read from another thread.
        # Let an ingest publish its terminal state and exit without joining it.
        Thread(target=request, daemon=True, name="v2a-cloud-asr").start()
        return future

    try:
        workers = _asr_workers(len(chunk_list))
        asynchronous = workers > 1 or check_cancel is not None
        report(0)
        payloads = [{} for _ in chunk_list]
        if not asynchronous:
            for index, (chunk, _) in enumerate(chunk_list):
                payloads[index] = transcribe_chunk(chunk, chunk.read_bytes())
                report(index + 1)
        else:
            next_index = iter(range(workers, len(chunk_list)))
            pending = {submit(index): index for index in range(workers)}
            completed = 0
            while pending:
                done, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                if check_cancel:
                    check_cancel()
                for future in done:
                    payloads[pending.pop(future)] = future.result()
                    completed += 1
                    report(completed)
                for index in (next(next_index, None) for _ in done):
                    if index is not None:
                        pending[submit(index)] = index
        for (chunk, offset), payload in zip(chunk_list, payloads, strict=True):
            if check_cancel:
                check_cancel()
            detected_language = str(payload.get("language") or "") or detected_language
            for item in payload.get("segments") or []:
                start = float(item.get("start", 0.0))
                end = float(item.get("end", start))
                start_ms = round((start + offset) * 1000)
                end_ms = round((end + offset) * 1000)
                text = str(item.get("text") or "")
                text = _clean_sensevoice_text(text) if sensevoice_like else text.strip()
                if text:
                    segments.append({"start_ms": start_ms, "end_ms": end_ms, "text": text, "source": "cloud_asr"})
            if not payload.get("segments"):
                text = str(payload.get("text") or "")
                text = _clean_sensevoice_text(text) if sensevoice_like else text.strip()
                if text:
                    duration = float((payload.get("usage") or {}).get("duration") or payload.get("duration") or 0)
                    if not duration:
                        try:
                            duration = _duration(chunk, home=cfg.home)
                        except Exception:
                            duration = 0.0
                    segments.append({
                        "start_ms": round(offset * 1000),
                        "end_ms": round((offset + duration) * 1000),
                        "text": text,
                        "source": "cloud_asr",
                    })
    finally:
        stop.set()
        for chunk, _offset in chunk_list:
            if chunk != Path(audio_path) and chunk.parent.name.startswith("vp-cloud-asr-"):
                shutil.rmtree(chunk.parent, ignore_errors=True)
                break
    if not segments:
        raise Video2AgentError("E_CLOUD_ASR_EMPTY", "云端没有返回可用的转写。", "检查音频是否有人声。")
    return {
        "segments": segments,
        "language": detected_language or language,
        "model": model,
        "usage": {"type": "cloud", "provider": PROVIDER},
    }


def _image_data(path: Path) -> str:
    suffix = path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def ocr(cfg: Config, image_path: str | Path, *, prompt: str = "Free OCR.") -> dict[str, Any]:
    data = _read_config(cfg)
    key = load_key(cfg, data=data)
    if not key:
        raise Video2AgentError("E_CLOUD_NOT_CONFIGURED", "尚未连接云端服务。", "请打开设置页（video2agent ui）填写服务商提供的 API Key。")
    if data.get("corrupt"):
        raise Video2AgentError("E_CLOUD_CONFIG", "无法读取云端服务设置。", "请在设置页重新保存服务商信息。")
    image = _image_data(Path(image_path))
    try:
        response = _request_with_retry(lambda: requests.post(
            data["base_url"] + "/chat/completions",
            headers={**_headers(key), "Content-Type": "application/json"},
            json={
                "model": data["ocr_model"],
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image}},
                        {"type": "text", "text": str(prompt or "Free OCR.")},
                    ],
                }],
                "max_tokens": 2048,
                "temperature": 0,
            },
            timeout=120,
        ))
    except requests.RequestException as exc:
        raise Video2AgentError("E_CLOUD_NETWORK", "云端 OCR 连接失败。", "检查网络后重试。") from exc
    if response.status_code != 200:
        raise _cloud_error(response, "云端画面文字")
    payload = response.json()
    if payload.get("code") not in (None, 0) or payload.get("error"):
        raise _cloud_error(response, "云端画面文字")
    content = ((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return {"text": str(content).strip(), "model": data["ocr_model"]}
