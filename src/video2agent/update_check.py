"""Cached release checks and explicitly requested upgrades."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from . import __version__, local_models, setup
from .config import Config
from .util import no_window_kwargs, try_file_lock

CHECK_TTL_SECONDS = 86400
_PYPI_JSON = "https://pypi.org/pypi/video2agent/json"
_INDEXES = ("https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple")
_REFRESH_LOCK = threading.Lock()
_REFRESHING: set[Path] = set()


def _version_parts(value: object) -> tuple[int, ...]:
    if isinstance(value, str):
        match = re.fullmatch(r"[vV]?([0-9]+)\.([0-9]+)\.([0-9]+)", value.strip())
        if match:
            try:
                return tuple(map(int, match.groups()))
            except ValueError:
                pass
    return ()


def is_newer(latest: object, current: object) -> bool:
    latest_parts, current_parts = _version_parts(latest), _version_parts(current)
    return bool(latest_parts and current_parts and latest_parts > current_parts)


def detect_upgrade_environment() -> dict[str, Any]:
    try:
        direct_url = json.loads(metadata.distribution("video2agent").read_text("direct_url.json") or "{}")
        if direct_url.get("dir_info", {}).get("editable") is True:
            return {"mode": "editable", "can_self_upgrade": False, "upgrade_command": "git pull", "cmd_prefix": None}
    except (OSError, ValueError, AttributeError, RecursionError, metadata.PackageNotFoundError):
        pass

    installer = local_models.detect_python_installer()
    mode, prefix = installer["mode"], installer["cmd_prefix"]
    if mode == "ephemeral_uvx":
        command = "uvx --refresh video2agent mcp"
    else:
        if {"uv", "tools"} <= {part.lower() for part in Path(sys.prefix).parts} and (uv := shutil.which("uv")):
            mode, prefix = "uv_tool", [uv, "tool", "upgrade"]
        command = "uv tool upgrade video2agent" if mode in ("uv_tool", "uv_pip") else "pip install -U video2agent"
    return {"mode": mode, "can_self_upgrade": prefix is not None, "upgrade_command": command, "cmd_prefix": prefix}


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temp_path = Path(handle.name)
            json.dump(data, handle)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _fresh(cache: dict[str, Any]) -> bool:
    checked = cache.get("checked_at")
    try:
        return (
            bool(_version_parts(cache.get("latest_version")))
            and isinstance(checked, (float, int))
            and math.isfinite(checked)
            and 0 <= time.time() - checked < CHECK_TTL_SECONDS
        )
    except OverflowError:
        return False


def _opted_out() -> bool:
    return os.environ.get("VIDEO2AGENT_NO_UPDATE_CHECK") == "1"


def _status(cache: dict[str, Any], current: str) -> dict[str, Any]:
    env = detect_upgrade_environment()
    latest = cache.get("latest_version")
    return {
        "ok": True,
        "current_version": current,
        "latest_version": latest,
        "update_available": is_newer(latest, current),
        "checked_at": cache.get("checked_at"),
        "notified_version": cache.get("notified_version"),
        "install_mode": env["mode"],
        "can_self_upgrade": env["can_self_upgrade"],
        "upgrade_command": env["upgrade_command"],
    }


def read_update_status(home: str | Path, *, current_version: str | None = None) -> dict[str, Any]:
    return _status(_read_cache(Path(home) / "update_check.json"), current_version or __version__)


def _fetch_pypi() -> Any:
    request = Request(_PYPI_JSON, headers={"User-Agent": f"video2agent/{__version__}"})
    with urlopen(request, timeout=2.5) as response:
        return json.load(response)


def check_for_update(
    home: str | Path,
    *,
    force: bool = False,
    current_version: str | None = None,
    fetcher: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    path = Path(home) / "update_check.json"
    current = current_version or __version__
    cache = _read_cache(path)
    if _opted_out() or (not force and _fresh(cache)):
        return _status(cache, current)
    try:
        latest = (fetcher or _fetch_pypi)()["info"]["version"]
        if not _version_parts(latest):
            raise ValueError("Invalid release version")
        if not path.parent.is_dir():
            return _status({**cache, "latest_version": latest, "checked_at": time.time()}, current)
        with try_file_lock(path.with_suffix(".lock")) as writable:
            cache = _read_cache(path)
            if not writable:
                raise OSError("Update cache is busy")
            cache.update(latest_version=latest, checked_at=time.time())
            _write_cache(path, cache)
    except Exception:  # noqa: BLE001 - update checks are best effort
        status = _status(_read_cache(path), current)
        if force:
            status["check_error"] = "Could not check for updates. Try again later."
        return status
    return _status(cache, current)


def maybe_refresh_update_cache_async(home: str | Path, *, current_version: str | None = None) -> None:
    try:
        if _opted_out():
            return
        home = Path(home).absolute()
        if _fresh(_read_cache(home / "update_check.json")):
            return

        def refresh() -> None:
            try:
                check_for_update(home, current_version=current_version)
            except Exception:  # noqa: BLE001
                pass
            finally:
                with _REFRESH_LOCK:
                    _REFRESHING.discard(home)

        with _REFRESH_LOCK:
            if home in _REFRESHING:
                return
            _REFRESHING.add(home)
        try:
            threading.Thread(target=refresh, name="video2agent-update-check", daemon=True).start()
        except Exception:  # noqa: BLE001
            with _REFRESH_LOCK:
                _REFRESHING.discard(home)
    except Exception:  # noqa: BLE001
        pass


def consume_update_hint(home: str | Path, *, current_version: str | None = None) -> dict[str, Any] | None:
    path = Path(home) / "update_check.json"
    cache = _read_cache(path)
    if not _fresh(cache):
        maybe_refresh_update_cache_async(home, current_version=current_version)
    current = current_version or __version__
    latest = cache.get("latest_version")
    if not is_newer(latest, current) or cache.get("notified_version") == latest:
        return None
    try:
        with try_file_lock(path.with_suffix(".lock")) as writable:
            cache = _read_cache(path)
            latest = cache.get("latest_version")
            if not writable or not is_newer(latest, current) or cache.get("notified_version") == latest:
                return None
            cache["notified_version"] = latest
            _write_cache(path, cache)
    except OSError:
        return None
    status = _status(cache, current)
    instruction = "Answer the user's request first, then briefly mention the new version once at the end."
    if status["can_self_upgrade"]:
        instruction += " Ask before calling video_settings(action='upgrade')."
    else:
        instruction += " Show the manual update command."
    return {
        "current_version": current,
        "latest_version": latest,
        "install_mode": status["install_mode"],
        "can_self_upgrade": status["can_self_upgrade"],
        "upgrade_command": status["upgrade_command"],
        "instruction": instruction,
    }


def _refresh_skills(home_dir: str | Path | None, *, use_new_package: bool) -> dict[str, Any]:
    if use_new_package:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "video2agent", "setup", "--refresh-existing", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, **no_window_kwargs(),
            )
            if proc.returncode == 0:
                result = json.loads(proc.stdout)
                if isinstance(result, dict) and result.get("ok"):
                    return result
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:
        return setup.refresh_installed_skills(home_dir=home_dir)
    except Exception:  # noqa: BLE001 - a skill refresh failure does not undo an upgrade
        return {"ok": False, "updated": [], "message": "Could not refresh installed Skills."}


def perform_upgrade(
    cfg: Config, *, home_dir: str | Path | None = None, runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run an upgrade after the caller has obtained the user's consent."""
    env = detect_upgrade_environment()
    mode = env["mode"]
    prefix = env["cmd_prefix"]
    if not env["can_self_upgrade"]:
        return {
            "ok": True, "upgraded": False, "requires_manual": True, "install_mode": mode,
            "current_version": __version__, "upgrade_command": env["upgrade_command"],
            "skills_refreshed": _refresh_skills(home_dir, use_new_package=False),
            "message": "Run the update command, then restart your AI client.",
        }

    commands = (
        [[*prefix, "video2agent"]] if mode == "uv_tool"
        else [[*prefix, "--upgrade", "--index-url", index, "video2agent"] for index in _INDEXES]
    )
    # MCP and Settings can run in separate processes for the same library.
    with try_file_lock(cfg.home / "upgrade.lock") as acquired:
        if not acquired:
            return {"ok": False, "upgraded": False, "install_mode": mode, "message": "An update is already running."}
        for command in commands:
            try:
                proc = (runner or subprocess.run)(
                    command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=300, **no_window_kwargs(),
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0:
                break
        else:
            return {
                "ok": False, "upgraded": False, "requires_manual": False, "install_mode": mode,
                "message": "The update could not be installed. Try again later.",
            }
        refreshed = _refresh_skills(home_dir, use_new_package=home_dir is None and runner is None)
        latest = _read_cache(cfg.home / "update_check.json").get("latest_version")
        if runner is None:
            try:
                latest = metadata.version("video2agent")
            except metadata.PackageNotFoundError:
                pass
        return {
            "ok": True, "upgraded": True, "requires_manual": False, "restart_required": True,
            "install_mode": mode, "previous_version": __version__, "latest_version": latest,
            "skills_refreshed": refreshed, "message": "Update complete. Restart your AI client to use it.",
        }
