"""Resolve FFmpeg and deploy a validated pair when media work needs it."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from uuid import uuid4

from . import util

TOOLS = util.FFMPEG_TOOLS
_FFBINARIES = "https://github.com/ffbinaries/ffbinaries-prebuilt/releases/download/v6.1"
_LINUX_BUILDS = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest"
_GYAN = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
_MARTIN_RIEDL = "https://ffmpeg.martin-riedl.de"
_LOCK_TIMEOUT = 600
_LOCK_STALE = 3600
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024


def _home(home: Path | None) -> Path:
    return Path(home if home is not None else util._video2agent_home()).expanduser().resolve()


def _record(tools_dir: Path) -> dict:
    data = util.read_json(tools_dir / "ffmpeg.json", {})
    return data if isinstance(data, dict) else {}


def _executable(path: Path) -> bool:
    try:
        return path.is_file() and (os.name == "nt" or os.access(path, os.X_OK))
    except OSError:
        return False


def managed_tool_path(name: str, home: Path | None = None) -> str | None:
    value = _record(_home(home) / "tools").get(name)
    if isinstance(value, str) and value and _executable(Path(value)):
        return value
    return None


def _override(name: str, *, strict: bool) -> str | None:
    key = name.upper() + "_BIN"
    value = os.environ.get(key)
    if value is None:
        return None
    try:
        if Path(value).is_file():
            return value
    except OSError:
        pass
    if strict:
        raise util.Video2AgentError("E_FFMPEG", f"{key} 指向不存在或无法访问的文件：{value}", util.install_hint(name))
    return None


def _resolve_existing(name: str, home: Path | None, *, strict_override: bool) -> str | None:
    if name.upper() + "_BIN" in os.environ:
        return _override(name, strict=strict_override)
    managed = util._managed_tool_path(name) if home is None else managed_tool_path(name, home)
    return managed or shutil.which(name) or util._winget_tool_path(name)


def resolve_tool(name: str, home: Path | None = None, *, auto_install: bool = False,
                 strict: bool = False) -> str | None:
    if name not in TOOLS:
        raise ValueError(f"Unknown media tool: {name}")
    found = _resolve_existing(name, home, strict_override=strict or auto_install)
    if found:
        return found
    if auto_install:
        return require_media_tools(home)[name]
    if strict:
        raise util.Video2AgentError("E_FFMPEG", f"找不到 {name}，音视频处理需要 FFmpeg。", util.install_hint(name))
    return None


def require_tool(name: str, home: Path | None = None, *, auto_install: bool = False) -> str:
    found = resolve_tool(name, home, auto_install=auto_install, strict=True)
    assert found is not None
    return found


def inspect_tools(home: Path | None = None) -> dict[str, dict]:
    checks = {}
    for name in TOOLS:
        try:
            path = _resolve_existing(name, home, strict_override=True)
            checks[name] = {"ok": bool(path), "detail": path or "not found", "remedy": None if path else util.install_hint(name)}
        except util.Video2AgentError as exc:
            checks[name] = {"ok": False, "detail": exc.message, "remedy": exc.remedy}
    return checks


def _expired_lock(path: Path, stale: float) -> bool:
    age = time.time() - path.stat().st_mtime
    with path.open(encoding="ascii", errors="replace") as handle:
        owner = handle.read(32).strip()
    if owner.isascii() and owner.isdecimal() and 0 < int(owner) < 2**31:
        return not util.pid_alive(int(owner))
    return age > stale


@contextmanager
def _file_lock(path: Path, *, timeout: float, stale: float) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except (FileExistsError, PermissionError) as exc:
            try:
                expired = _expired_lock(path, stale)
            except FileNotFoundError:
                if isinstance(exc, PermissionError):
                    raise exc
                if time.monotonic() >= deadline:
                    raise TimeoutError("FFmpeg installation lock unavailable")
                continue
            if expired:
                with util.try_file_lock(path.with_suffix(".reap")) as acquired:
                    if acquired:
                        try:
                            if _expired_lock(path, stale):
                                path.unlink()
                        except FileNotFoundError:
                            pass
            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for another FFmpeg installation")
            time.sleep(0.1)
        else:
            break
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(str(os.getpid()))
        yield
    finally:
        path.unlink(missing_ok=True)


def _install_lock(tools_dir: Path):
    return _file_lock(tools_dir / "ffmpeg.install.lock", timeout=_LOCK_TIMEOUT, stale=_LOCK_STALE)


def _platform_builds() -> Iterator[tuple[str, tuple[str, ...]]]:
    machine = platform.machine().lower()
    x64 = machine in ("amd64", "x86_64")
    arm64 = machine in ("arm64", "aarch64")
    if sys.platform == "win32" and x64:
        flavor, fallback = "win-64", ("gyan-essentials", (_GYAN,))
    elif sys.platform == "darwin" and (x64 or arm64):
        flavor = "macos-64"
        fallback = ("evermeet", tuple(f"https://evermeet.cx/ffmpeg/info/{name}/release" for name in TOOLS))
        if arm64:
            yield "martin-riedl-arm64", _martin_riedl_urls(_MARTIN_RIEDL, "arm64")
    elif sys.platform.startswith("linux") and (x64 or arm64):
        flavor = "linux-64" if x64 else "linux-arm-64"
        arch = "linux64" if x64 else "linuxarm64"
        fallback = ("yt-dlp-gpl", (f"{_LINUX_BUILDS}/ffmpeg-master-latest-{arch}-gpl.tar.xz",))
    else:
        return
    yield "ffbinaries-6.1", tuple(f"{_FFBINARIES}/{name}-6.1-{flavor}.zip" for name in TOOLS)
    yield fallback


def _martin_riedl_urls(prefix: str, arch: str) -> tuple[str, ...]:
    path = urlsplit(prefix).path.rstrip("/")
    if not path:
        prefix += "/redirect/latest"
    if not path or path == "/redirect/latest":
        prefix += f"/macos/{arch}/snapshot"
    return tuple(f"{prefix}/{name}.zip" for name in TOOLS)


def _download(url: str, directory: Path, *, use_mirror: bool) -> Path:
    import requests

    if "/ffmpeg/info/" in url:
        with requests.get(url, timeout=(10, 30)) as response:
            response.raise_for_status()
            url = response.json()["download"]["zip"]["url"]
    filename = PurePosixPath(urlsplit(url).path).name
    if not filename.endswith((".zip", ".tar.xz", ".tar.gz")):
        raise ValueError("Unsupported FFmpeg archive URL")
    mirror = os.environ.get("VIDEO2AGENT_FFMPEG_MIRROR", "").rstrip("/")
    if use_mirror and mirror:
        url = f"{mirror}/{filename}"
    target = directory / filename
    deadline = time.monotonic() + 180
    size = 0
    # Requests uses certifi by default and honors the environment's proxy/CA settings.
    with requests.get(url, stream=True, timeout=(10, 30)) as response, target.open("wb") as output:
        response.raise_for_status()
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            size += len(chunk)
            if size > _MAX_ARCHIVE_BYTES:
                raise ValueError("FFmpeg archive exceeds download size limit")
            if time.monotonic() > deadline:
                raise TimeoutError("FFmpeg archive download timed out")
            output.write(chunk)
    return target


def _binary_name(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def _extract(archive: Path, directory: Path) -> list[dict[str, Path]]:
    names = {_binary_name(name): name for name in TOOLS}
    groups: dict[PurePosixPath, dict[str, Path]] = {}

    def copy(filename, size, opener):
        member = PurePosixPath(filename.replace("\\", "/"))
        basename = member.name.lower()
        if basename not in names:
            return
        name = names[basename]
        group = groups.setdefault(member.parent, {})
        if name in group:
            return
        if size > _MAX_ARCHIVE_BYTES:
            raise ValueError("FFmpeg executable exceeds size limit")
        # Ignore the archive's directory structure, links, and permissions.
        # Only the two known executable names can be written.
        folder = next(iter(group.values())).parent if group else directory / uuid4().hex
        folder.mkdir(exist_ok=True)
        dest = folder / basename
        with opener() as source, dest.open("wb") as output:
            shutil.copyfileobj(source, output)
        if os.name != "nt":
            dest.chmod(0o755)
        group[name] = dest

    if archive.name.lower().endswith(".zip"):
        import stat
        import zipfile

        with zipfile.ZipFile(archive) as zf:
            for item in zf.infolist():
                if not item.is_dir() and not stat.S_ISLNK(item.external_attr >> 16):
                    copy(item.filename, item.file_size, lambda: zf.open(item))
    else:
        import tarfile

        with tarfile.open(archive, "r:*") as tf:
            for member in tf:
                if member.isfile():
                    copy(member.name, member.size, lambda: tf.extractfile(member))
    return list(groups.values())


def _working(path: Path) -> bool:
    try:
        result = subprocess.run([str(path), "-version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=15, **util.no_window_kwargs())
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _write_record(tools_dir: Path, paths: dict[str, str]) -> None:
    # The legacy DSH setup and its CLI provenance writer share this short lock.
    with _file_lock(tools_dir / "ffmpeg.record.lock", timeout=10, stale=60):
        record = {**_record(tools_dir), **paths}
        with tempfile.TemporaryDirectory(prefix=".ffmpeg-record-", dir=tools_dir) as stage:
            temp = Path(stage) / "ffmpeg.json"
            temp.write_text(util.json_dumps(record), encoding="utf-8")
            temp.replace(tools_dir / "ffmpeg.json")


def _install_build(tools_dir: Path, tag: str, archives: tuple[str, ...], existing: dict[str, str],
                   *, offline: bool = False, use_mirror: bool = False) -> dict[str, str]:
    bin_dir = tools_dir / "bin"
    bin_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ffmpeg-build-", dir=bin_dir) as temp:
        stage = Path(temp)
        groups = []
        for archive in archives:
            path = Path(archive).expanduser() if offline else _download(archive, stage, use_mirror=use_mirror)
            groups.extend(_extract(path, stage))
        ready = stage / "ready"
        ready.mkdir()
        needed = set(TOOLS) - existing.keys()
        complete = [group for group in groups if needed <= group.keys()]
        attempts = [{name: [group[name]] for name in needed} for group in complete]
        # ffbinaries and Evermeet distribute the tools in separate archives.
        attempts.append({name: [group[name] for group in groups if name in group] for name in needed})
        checked: dict[Path, bool] = {}
        for candidates in attempts:
            installed = {}
            for name in TOOLS:
                for candidate in candidates.get(name, ()):
                    if candidate not in checked:
                        checked[candidate] = _working(candidate)
                    if checked[candidate]:
                        installed[name] = candidate
                        break
            if installed.keys() == needed:
                break
        else:
            raise ValueError(f"No working FFmpeg tools in archives for: {', '.join(sorted(needed))}")
        for path in installed.values():
            path.replace(ready / path.name)
        destination = bin_dir / f"{tag}-{uuid4().hex[:12]}"
        # Windows Defender often holds a brief handle on freshly written .exe files
        # right after -version; retry the directory publish before giving up.
        for attempt in range(8):
            try:
                ready.replace(destination)
                break
            except PermissionError:
                if os.name != "nt" or attempt >= 7:
                    raise
                time.sleep(0.25)
        paths = {name: str(destination / path.name) for name, path in installed.items()}
        # Persist tools we deployed. Explicit overrides are scoped to the caller.
        _write_record(tools_dir, paths)
        return {**existing, **paths}


def _available(home: Path | None, *, strict_override: bool) -> dict[str, str]:
    paths = {}
    for name in TOOLS:
        path = _resolve_existing(name, home, strict_override=strict_override)
        if path:
            paths[name] = path
    return paths


def _has_connection_failure(errors: list[Exception]) -> bool:
    from requests.exceptions import ConnectionError, RequestException, Timeout

    pending: list[BaseException] = list(errors)
    seen: set[int] = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, (Timeout, ConnectionError)) or (
            isinstance(error, OSError) and not isinstance(error, RequestException)
        ):
            return True
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)
        cause = error.__cause__ or error.__context__
        if cause is not None:
            pending.append(cause)
    return False


def _install_error(errors: list[Exception] | None = None) -> util.Video2AgentError:
    if errors and _has_connection_failure(errors):
        return util.Video2AgentError(
            "E_FFMPEG",
            "下载 FFmpeg 时连接失败或超时。",
            "请检查网络或代理设置后重试。如果直连下载站点不稳定，"
            f"可用系统包管理器安装 FFmpeg：{util.install_hint('ffmpeg')}"
            "也可将 VIDEO2AGENT_FFMPEG_MIRROR 设为可访问的镜像地址，"
            "或将 VIDEO2AGENT_FFMPEG_ARCHIVE 设为本地离线安装包的路径。",
        )
    return util.Video2AgentError(
        "E_FFMPEG", "无法准备音视频组件。",
        "请检查网络后重试，或设置 VIDEO2AGENT_FFMPEG_ARCHIVE 使用离线包。" + util.install_hint("ffmpeg"),
    )


def require_media_tools(home: Path | None = None) -> dict[str, str]:
    paths = _available(home, strict_override=True)
    if len(paths) == len(TOOLS):
        return paths
    try:
        tools_dir = _home(home) / "tools"
        with _install_lock(tools_dir):
            paths = _available(home, strict_override=True)
            if len(paths) == len(TOOLS):
                return paths
            offline = os.environ.get("VIDEO2AGENT_FFMPEG_ARCHIVE")
            if offline:
                preset = Path(offline).expanduser()
                archives = (str(preset),)
                if preset.is_dir():
                    archives = tuple(str(p) for p in sorted(preset.iterdir())
                                     if p.is_file() and p.name.lower().endswith((".zip", ".tar.xz", ".tar.gz")))
                return _install_build(tools_dir, "offline", archives, paths, offline=True)
            errors: list[Exception] = []
            mirror = os.environ.get("VIDEO2AGENT_FFMPEG_MIRROR", "").rstrip("/")
            martin_mirror = sys.platform == "darwin" and urlsplit(mirror).hostname == urlsplit(_MARTIN_RIEDL).hostname
            builds = list(_platform_builds())
            if martin_mirror:
                arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
                urls = _martin_riedl_urls(mirror, arch)
                builds = [("martin-riedl-mirror", urls), *(build for build in builds if build[1] != urls)]
            for tag, archives in builds:
                mirrored = (True, False) if mirror and not martin_mirror else (False,)
                for use_mirror in mirrored:
                    try:
                        return _install_build(tools_dir, tag, archives, paths, use_mirror=use_mirror)
                    except Exception as exc:
                        errors.append(exc)
            if errors:
                raise _install_error(errors) from ExceptionGroup("FFmpeg build attempts failed", errors)
            raise _install_error()
    except util.Video2AgentError:
        raise
    except Exception as exc:
        raise _install_error() from exc


def ffmpeg_location_for_ytdlp(home: Path | None = None, *, auto_install: bool = False) -> str | None:
    paths = require_media_tools(home) if auto_install else _available(home, strict_override=False)
    if len(paths) != len(TOOLS):
        return None
    pair = {name: Path(paths[name]).expanduser().absolute() for name in TOOLS}
    folder = pair["ffmpeg"].parent
    standard = all(path.parent == folder and path.name.lower() == _binary_name(name)
                   for name, path in pair.items())
    if standard:
        return str(folder)

    # Give each distinct pair a stable directory. A concurrent call or a changed
    # override cannot swap the executables out from under a running yt-dlp.
    tools_dir = _home(home) / "tools"
    try:
        key = util.stable_id("pair", *(f"{path}:{path.stat().st_size}:{path.stat().st_mtime_ns}" for path in pair.values()))
        target = tools_dir / "ytdlp-bin" / key
        with _install_lock(tools_dir):
            if all(_executable(target / _binary_name(name)) for name in TOOLS):
                return str(target)
            target.mkdir(parents=True, exist_ok=True)
            for name, source in pair.items():
                with tempfile.TemporaryDirectory(prefix=".tool-", dir=target) as temp:
                    staged = Path(temp) / _binary_name(name)
                    if os.name == "nt":
                        shutil.copy2(source, staged)
                    else:
                        staged.symlink_to(source)
                    staged.replace(target / staged.name)
        return str(target)
    except OSError as exc:
        raise _install_error() from exc
