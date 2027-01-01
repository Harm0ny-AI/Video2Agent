from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import wave
from bisect import bisect_right
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
from PIL import Image, ImageDraw, ImageOps

from .ffmpeg_tools import require_tool as require_media_tool
from .util import Video2AgentError, ensure_dir, no_window_kwargs, run, which


def _ffmpeg(*, home: Path | None = None, auto_install: bool = False) -> str:
    if auto_install:
        return require_media_tool("ffmpeg", home, auto_install=True)
    return os.environ.get("FFMPEG_BIN") or which("ffmpeg") or "ffmpeg"


def _ffprobe(*, home: Path | None = None, auto_install: bool = False) -> str:
    if auto_install:
        return require_media_tool("ffprobe", home, auto_install=True)
    return os.environ.get("FFPROBE_BIN") or which("ffprobe") or "ffprobe"


def _fps(value: str | None) -> float | None:
    if not value:
        return None
    try:
        if "/" in value:
            a, b = value.split("/", 1)
            return float(a) / float(b) if float(b) else None
        return float(value)
    except Exception:
        return None


def probe(
    path: str | Path, *, home: Path | None = None, check_cancel: Callable[[], None] | None = None,
) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        raise Video2AgentError("E_NOT_FOUND", f"Video not found: {p}", "Check the path.")
    res = run([
        _ffprobe(home=home, auto_install=True), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", str(p),
    ], timeout=60, check=True, error_code="E_PROBE", check_cancel=check_cancel)
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError as e:
        raise Video2AgentError("E_PROBE", "ffprobe returned invalid JSON", "Check the video file.") from e
    fmt = data.get("format", {}) or {}
    streams = data.get("streams", []) or []
    video_streams = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    subtitle_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    v = video_streams[0] if video_streams else {}
    rotation = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            try:
                rotation = int(float(sd["rotation"]))
            except Exception:
                pass
    if not rotation:
        try:
            rotation = int(float((v.get("tags") or {}).get("rotate", 0)))
        except Exception:
            rotation = 0
    duration = fmt.get("duration") or v.get("duration") or 0
    try:
        duration_ms = int(round(float(duration) * 1000))
    except Exception:
        duration_ms = 0
    tags = {**(fmt.get("tags") or {}), **(v.get("tags") or {})}
    return {
        "path": str(p.resolve()),
        "size": p.stat().st_size,
        "duration_ms": duration_ms,
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "fps": _fps(v.get("avg_frame_rate") or v.get("r_frame_rate")),
        "video_codec": v.get("codec_name"),
        "audio_codec": (audio_streams[0].get("codec_name") if audio_streams else None),
        "has_audio": bool(audio_streams),
        "has_video": bool(video_streams),
        "audio_streams": len(audio_streams),
        "subtitle_streams": len(subtitle_streams),
        "rotation": rotation,
        "video_stream_index": v.get("index"),
        "title": tags.get("title") or p.stem,
        "tags": tags,
        "chapters": data.get("chapters") or [],
        "format_name": fmt.get("format_name"),
        "bit_rate": fmt.get("bit_rate"),
    }


def extract_audio(video_path: str | Path, out_path: str | Path, *, audio_index: int = 0, home: Path | None = None,
                  check_cancel: Callable[[], None] | None = None) -> Path:
    out = Path(out_path)
    ensure_dir(out.parent)
    if out.exists() and out.stat().st_size > 0:
        return out
    temporary = out.with_name(f".{out.stem}-{uuid4().hex}{out.suffix}")
    try:
        res = run([
            _ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path), "-map", f"0:a:{audio_index}?",
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(temporary),
        ], timeout=1200, check_cancel=check_cancel)
        if not res.ok or not temporary.exists() or temporary.stat().st_size == 0:
            raise Video2AgentError("E_AUDIO", "Could not extract audio.", "Check whether the video has an audio track.")
        os.replace(temporary, out)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
    return out


def extract_audio_windows(
    video_path: str | Path,
    out_path: str | Path,
    windows: list[tuple[int, int]],
    *,
    audio_index: int = 0,
    home: Path | None = None,
) -> Path:
    """Extract a few short audio windows and concatenate them into one WAV.

    Caption trust checking needs only a handful of seconds of real speech, not the
    whole soundtrack. `windows` is a list of ``(start_ms, duration_ms)``; keeping
    it to two 8s windows makes the check cheap on a one-hour video.
    """
    out = Path(out_path)
    ensure_dir(out.parent)
    use = [(max(0, int(s)), max(1, int(d))) for s, d in windows][:3]
    if not use:
        raise Video2AgentError("E_AUDIO_SAMPLE", "No audio window was requested.", "Pass at least one window.")
    cmd = [_ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error"]
    for start_ms, dur_ms in use:
        cmd += ["-ss", f"{start_ms / 1000:.3f}", "-t", f"{dur_ms / 1000:.3f}", "-i", str(video_path)]
    if len(use) == 1:
        filt = "[0:a]anull[a]"
    else:
        joins = "".join(f"[{i}:a]" for i in range(len(use)))
        filt = f"{joins}concat=n={len(use)}:v=0:a=1[a]"
    cmd += [
        "-filter_complex", filt, "-map", "[a]", "-vn",
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out),
    ]
    res = run(cmd, timeout=180)
    if not res.ok or not out.exists() or out.stat().st_size == 0:
        raise Video2AgentError("E_AUDIO_SAMPLE", "Could not extract a caption-check audio sample.", "Check the video's audio track.")
    return out


def extract_frame(video_path: str | Path, at_ms: int, out_path: str | Path,
                  *, width: int | None = 1280, fmt: str = "jpg", exact: bool = True, home: Path | None = None,
                  check_cancel: Callable[[], None] | None = None) -> Path:
    if not Path(video_path).is_file():
        raise Video2AgentError("E_NOT_FOUND", f"Video not found: {video_path}", "Check the path.")
    out = Path(out_path)
    ensure_dir(out.parent)
    at_s = max(0.0, at_ms / 1000.0)
    if exact and at_s > 2.0:
        start = at_s - 2.0
        offset = 2.0
        cmd = [_ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-i", str(video_path),
               "-ss", f"{offset:.3f}"]
    else:
        cmd = [_ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{at_s:.3f}", "-i", str(video_path)]
    if width and width > 0:
        cmd += ["-vf", f"scale=w='min(iw,{int(width)})':h=-2"]
    cmd += ["-frames:v", "1", "-an"]
    if fmt.lower() in ("jpg", "jpeg"):
        cmd += ["-q:v", "2"]
    cmd += [str(out)]
    res = run(cmd, timeout=120, check_cancel=check_cancel)
    if not res.ok or not out.exists():
        # Fallback: fast seek at target.
        cmd2 = [_ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{at_s:.3f}", "-i", str(video_path), "-frames:v", "1", "-an"]
        if width and width > 0:
            cmd2 += ["-vf", f"scale=w='min(iw,{int(width)})':h=-2"]
        cmd2 += [str(out)]
        res = run(cmd2, timeout=120, check_cancel=check_cancel)
    if not res.ok or not out.exists():
        raise Video2AgentError("E_FRAME", f"Could not extract frame at {at_ms} ms.", "Try a smaller width or check the video.")
    return out


def extract_display_frame(video_path: str | Path, at_ms: int, out_path: str | Path,
                          *, width: int | None = 1280, fmt: str = "jpg", home: Path | None = None,
                          check_cancel: Callable[[], None] | None = None) -> Path:
    """Sample the picture displayed at an integer millisecond, not the next frame.

    For seekable videos with continuous presentation timestamps starting at
    media time zero. Use a separate output path from next-frame caches.
    """
    source, out = Path(video_path), Path(out_path)
    if not source.is_file():
        raise Video2AgentError("E_NOT_FOUND", f"Video not found: {source}", "Check the path.")
    if not isinstance(at_ms, int) or at_ms < 0 or source.resolve() == out.resolve():
        raise Video2AgentError("E_FRAME", "Expected a nonnegative millisecond and a separate output file.")
    ensure_dir(out.parent)
    # Keep the preceding keyframe even for a long VFR hold. Keep the original
    # timeline across seeks. A frame first appears at ceil(PTS * 1000) ms.
    seek_ms = max(0, at_ms - 2000)
    filters = [f"settb=AVTB,setpts=PTS-{at_ms * 1000},fps=fps=1000:start_time=0:round=up"]
    if width and width > 0:
        filters.append(f"scale=w='min(iw,{int(width)})':h=-2")
    cmd = [
        _ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error",
        "-copyts", "-start_at_zero", "-ss", f"{seek_ms / 1000:.3f}", "-noaccurate_seek",
        "-i", str(source), "-map", "0:V:0", "-vf", ",".join(filters),
        "-frames:v", "1", "-fps_mode", "passthrough", "-an",
    ]
    if fmt.lower() in ("jpg", "jpeg"):
        cmd += ["-q:v", "2"]
    # FFmpeg may exit successfully without an image at EOF.
    with tempfile.TemporaryDirectory(dir=out.parent) as folder:
        stage = Path(folder) / ("frame" + out.suffix)
        res = run([*cmd, str(stage)], timeout=120, check_cancel=check_cancel)
        if not res.ok or not stage.is_file() or not stage.stat().st_size:
            raise Video2AgentError("E_FRAME", f"No display frame at {at_ms} ms.", "Check the video and duration.")
        os.replace(stage, out)
    return out


def _display_pts(source: Path, times: list[int], home: Path | None) -> tuple[int, int, dict[int, int]] | None:
    """Map milliseconds to the preceding presentation tick on a short, seekable recording."""
    limit = 4096
    res = run([
        _ffprobe(home=home), "-v", "error", "-select_streams", "V:0",
        "-read_intervals", f"%+#{limit}", "-show_entries",
        "format=start_time:stream=index,time_base,start_pts,duration_ts,codec_name:packet=pts,flags",
        "-of", "json", str(source),
    ], timeout=5)
    if not res.ok:
        return None
    data = json.loads(res.stdout)
    stream = data["streams"][0]
    num, hz = map(int, str(stream["time_base"]).split("/"))
    if num != 1 or not 1 <= hz <= 1_000_000 or stream["codec_name"] != "h264":
        return None
    start = int(stream["start_pts"])
    end = int(stream["duration_ts"])
    origin = float(data["format"]["start_time"])
    if (start < 0 or not math.isclose(origin, start / hz, abs_tol=1e-6, rel_tol=0)
            or times[-1] * hz >= 1000 * end or len(data["packets"]) >= limit):
        return None
    # B-frames arrive in decode order. Discard edit-list preroll and don't
    # guess if a timestamp is ambiguous or no long hold was actually found.
    pts = sorted(int(p["pts"]) - start for p in data["packets"] if "D" not in p["flags"])
    if (not pts or pts[0] != 0 or pts[-1] >= end or len(set(pts)) != len(pts)
            or not any((b - a) * 1000 >= 120 * hz for a, b in zip(pts, [*pts[1:], end]))):
        return None
    return int(stream["index"]), hz, {t: pts[bisect_right(pts, t * hz // 1000) - 1] for t in times}


def extract_held_frames(video_path: str | Path, times_ms: list[int], out_dir: Path, *,
                        width: int | None, fmt: str, prefix: str, home: Path | None,
                        fps: float | None, duration_ms: int) -> dict[int, Path]:
    """Show what is on screen during a hold. Return {} to use the ordinary decoder."""
    source = Path(video_path)
    if (not times_ms or len(times_ms) > 24 or not 0 < duration_ms <= 40_000 or min(times_ms) < 0
            or fmt != "jpg" or source.suffix.lower() not in (".mp4", ".m4v", ".mov")
            or not fps or not 0 < fps <= 240):
        return {}
    # Avoid an additional probe on common frame rates. The average rate
    # alone is never enough to opt into the alternate decoding path.
    if fps >= 12 and (abs(fps - round(fps)) < .0001
                      or any(abs(fps - f * 1000 / 1001) < .0001 for f in (24, 30, 60, 120))):
        return {}
    result: dict[int, Path] = {}
    try:
        info = _display_pts(source, sorted(set(times_ms)), home)
        if not info:
            return {}
        stream, hz, schedule = info
        ticks = sorted(set(schedule.values()))
        expr = "+".join(f"eq(pts,{p})" for p in ticks)
        vf = f"settb=1/{hz},select='{expr}'"
        if width and width > 0:
            vf += f",scale=w='min(iw,{int(width)})':h=-2"
        cmd = [_ffmpeg(home=home), "-nostdin", "-v", "error", "-copyts", "-start_at_zero",
               "-filter_threads", "1", "-threads", "2"]
        if ticks[0] > 2 * hz:
            cmd.extend(["-ss", f"{ticks[0] / hz - 1:.6f}", "-noaccurate_seek"])
        # Name outputs by their actual timestamp. Never shift later labels
        # when a decoder skips a picture or rounds a seek differently.
        with tempfile.TemporaryDirectory(dir=out_dir) as stage:
            res = run([*cmd, "-i", str(source), "-map", f"0:{stream}", "-an", "-sn", "-dn",
                       "-vf", vf, "-fps_mode", "passthrough", "-enc_time_base", f"1:{hz}",
                       "-frame_pts", "1", "-frames:v", str(len(ticks)), "-threads:v", "1",
                       "-q:v", "2", str(Path(stage) / "%09d.jpg")], timeout=20)
            paths = {p: Path(stage) / f"{p:09d}.jpg" for p in ticks}
            if not res.ok or not all(p.is_file() and p.stat().st_size for p in paths.values()):
                return {}
            # Multiple requests may refer to one picture. Each crop must
            # operate on a private path, even if the decoder only ran once.
            for t, p in schedule.items():
                dst = out_dir / f"{prefix}_display_{t}.jpg"
                with paths[p].open("rb") as inp, dst.open("xb") as out:
                    result[t] = dst
                    shutil.copyfileobj(inp, out)
        return result
    except (OSError, KeyError, ValueError, TypeError, IndexError, OverflowError, Video2AgentError):
        for path in result.values():
            with suppress(OSError):
                path.unlink(missing_ok=True)
        return {}


def extract_frames_batch(video_path: str | Path, times_ms: list[int], out_dir: str | Path,
                         *, width: int | None = 1280, fmt: str = "jpg",
                         prefix: str = "batch", home: Path | None = None,
                         check_cancel: Callable[[], None] | None = None,
                         video_stream_index: int | None = None, preview: bool = False,
                         opening_ms: int | None = None) -> dict[int, Path]:
    """Extract several frames in one ffmpeg process, exactly like `extract_frame`.

    Nearby frames can share a decoder after one seek. Each output still
    selects the first frame at or after its own offset. Spread-out frames use
    independent seeks so the decoder doesn't have to walk the gaps.
    """
    times = sorted({int(t) for t in times_ms})
    if times and opening_ms is not None and 0 <= opening_ms < times[0]:
        times.insert(0, opening_ms)
    if len(times) < 2 or len(times) > 24:
        return {}
    out_root = ensure_dir(Path(out_dir))
    for old in out_root.glob(f"{prefix}_{times[0]}_*.{fmt}"):
        old.unlink(missing_ok=True)
    files = [out_root / f"{prefix}_{times[0]}_{i:04d}.{fmt}" for i in range(1, len(times) + 1)]
    base = [_ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error"]
    # A before/after sheet often has several tight clusters far apart. Share
    # within each cluster, without decoding the gaps or shifting later seeks.
    anchors: list[int] = []
    groups: list[int] = []
    for t in times:
        # Keep the overview's seek groups identical with or without the
        # extra opening frame, including the fast path for sparse previews.
        if not anchors or anchors[-1] == opening_ms or times[0] < 0 or t - anchors[-1] > 2500:
            anchors.append(t)
        groups.append(len(anchors) - 1)
    modes = (True, False) if len(anchors) < len(times) else (False,)
    # For a sparse preview, accurate input seeks already discard preroll.
    # Keep the conservative pass for clustered, full-size and failed seeks.
    quick = preview and len(anchors) == len(times) and width and width > 0 and times[0] >= 0
    for shared, preroll in ([(False, 0)] if quick else []) + [(m, 2000) for m in modes]:
        seeks = [max(0, t - preroll) for t in (anchors if shared else times)]
        cmd = base.copy()
        if not preroll:
            cmd += ["-filter_threads", "1"]
        for seek in seeks:
            cmd += ["-ss", f"{seek / 1000:.3f}", "-threads", "1", "-i", str(video_path)]
        for index, (t, out_path) in enumerate(zip(times, files)):
            input_index = groups[index] if shared else index
            offset_ms = t - seeks[input_index]
            cmd += ["-ss", f"{offset_ms / 1000:.3f}"]
            if width and width > 0:
                # The output seek happens after the filter chain. Drop most
                # preroll before scaling, without changing presentation times
                # or the final exact seek. Keep a margin for rounding.
                trim = f"trim=start={(offset_ms - 250) / 1000:.3f}," if offset_ms >= 500 else ""
                cmd += ["-vf", f"{trim}scale=w='min(iw,{int(width)})':h=-2"]
            stream = "v:0" if video_stream_index is None else str(video_stream_index)
            cmd += ["-map", f"{input_index}:{stream}", "-frames:v", "1", "-an"]
            if fmt.lower() in ("jpg", "jpeg"):
                cmd += ["-q:v", "2"]
            cmd += ["-threads:v", "1", str(out_path)]
        res = run(cmd, timeout=120 + len(times) * 10, check_cancel=check_cancel)
        if res.ok and all(path.exists() and path.stat().st_size for path in files):
            return dict(zip(times, files))
        for path in files:
            path.unlink(missing_ok=True)
    return {}


def _display_crop(
    info: dict[str, Any], roi: tuple[float, float, float, float],
) -> tuple[int, int, int, int, int, int]:
    x, y, w, h = roi
    if (not all(map(math.isfinite, roi)) or min(x, y) < 0 or min(w, h) <= 0
            or x + w > 1.000001 or y + h > 1.000001):
        raise ValueError("The subtitle region must fit inside the picture.")
    width, height = info["width"], info["height"]
    if info.get("rotation", 0) % 180 == 90:
        width, height = height, width
    if min(width, height) <= 0:
        raise Video2AgentError("E_PROBE", "The video has no readable picture.")
    height_px = math.ceil(h * height)
    pad_x, pad_y = max(12, int(height_px * 0.35)), max(8, int(height_px * 0.25))
    left = max(0, math.floor(x * width) - pad_x)
    top = max(0, math.floor(y * height) - pad_y)
    crop_w = min(width, math.ceil((x + w) * width) + pad_x) - left
    crop_h = min(height, math.ceil((y + h) * height) + pad_y) - top
    return left, top, crop_w, crop_h, width, height


def iter_cropped_frames(
    video_path: str | Path, *, roi: tuple[float, float, float, float], fps: float = 1.5,
    home: Path | None = None, check_cancel: Callable[[], None] | None = None,
    max_frames: int | None = None,
) -> Iterator[tuple[int, int, bytes, int, int]]:
    """Yield zero-based RGB samples on a uniform display-time grid."""
    if not math.isfinite(fps) or fps <= 0 or (max_frames is not None and max_frames < 0):
        raise ValueError("Invalid frame sampling settings.")
    if max_frames == 0:
        return
    if check_cancel:
        check_cancel()
    info = probe(video_path, home=home, check_cancel=check_cancel)
    left, top, crop_w, crop_h, _, _ = _display_crop(info, roi)
    stream = info.get("video_stream_index")
    video_filter = (
        f"crop={crop_w}:{crop_h}:{left}:{top}:exact=1,"
        f"setpts=PTS-STARTPTS,fps={fps:.12g}:start_time=0:eof_action=pass"
    )
    cmd = [_ffmpeg(home=home, auto_install=True), "-nostdin", "-v", "error", "-i", str(video_path),
           "-map", f"0:{stream}" if stream is not None else "0:V:0", "-an", "-sn",
           "-vf", video_filter, "-pix_fmt", "rgb24", "-threads:v", "1"]
    if max_frames is not None:
        cmd += ["-frames:v", str(max_frames)]
    cmd += ["-f", "rawvideo", "pipe:1"]
    if check_cancel:
        check_cancel()
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **no_window_kwargs())
    assert process.stdout is not None
    stdout = process.stdout
    frames: queue.Queue[bytes | OSError] = queue.Queue(maxsize=1)
    stop = threading.Event()
    frame_bytes = crop_w * crop_h * 3

    def read_frames() -> None:
        while not stop.is_set():
            try:
                packet = stdout.read(frame_bytes)
            except OSError as exc:
                packet = exc
            while not stop.is_set():
                try:
                    frames.put(packet, timeout=0.1)
                    break
                except queue.Full:
                    continue
            if isinstance(packet, OSError) or len(packet) != frame_bytes:
                return

    reader = threading.Thread(target=read_frames, daemon=True)
    reader.start()
    index = 0
    try:
        while max_frames is None or index < max_frames:
            deadline = time.monotonic() + 60
            while True:
                if check_cancel:
                    check_cancel()
                try:
                    raw = frames.get(timeout=0.1)
                    break
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Reading video frames timed out.") from None
            if isinstance(raw, OSError):
                raise raw
            if not raw:
                if process.wait(timeout=5):
                    raise OSError("Could not read the video frames.")
                break
            if len(raw) != frame_bytes:
                raise OSError("A video frame could not be read completely.")
            yield index, round(index * 1000 / fps), raw, crop_w, crop_h
            index += 1
    finally:
        stop.set()
        if process.poll() is None:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        reader.join()
        stdout.close()


def scene_times(video_path: str | Path, threshold: float = 0.05, *, home: Path | None = None,
                check_cancel: Callable[[], None] | None = None) -> list[float]:
    expr = f"select=gt(scene\\,{threshold}),showinfo"
    res = run([
        _ffmpeg(home=home, auto_install=True), "-hide_banner", "-i", str(video_path), "-filter:v", expr,
        "-an", "-sn", "-f", "null", "-",
    ], timeout=1800, check_cancel=check_cancel)
    text = (res.stderr or "") + "\n" + (res.stdout or "")
    times = []
    for m in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", text):
        try:
            t = float(m.group(1))
            if t > 0.05:
                times.append(t)
        except Exception:
            continue
    return sorted(set(round(t, 3) for t in times))


def vad_capability() -> str:
    """Identify whether Silero VAD is available for the audio profile."""
    try:
        from faster_whisper import vad
    except Exception:
        return "none"
    return "silero" if hasattr(vad, "get_speech_timestamps") and hasattr(vad, "VadOptions") else "none"


def speech_profile(path: str | Path, *, max_gaps: int = 4, min_gap_ms: int = 2000, home: Path | None = None) -> dict[str, Any] | None:
    """Speech / no-speech intervals from Silero VAD, no new dependency.

    faster-whisper already ships the Silero ONNX model (1.25 MB) and onnxruntime
    is installed with it, so this reuses that rather than adding a package.
    Returns None when the VAD stack or the audio is unavailable, so the caller
    can fall back to volume-based silence. Measured: 0.7 h audio → 3.6 s.
    """
    p = Path(path)
    if not p.exists():
        return None
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
    except Exception:
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            wav = extract_audio(p, Path(tmp) / "audio.wav", home=home)
            with wave.open(str(wav), "rb") as wf:
                rate = wf.getframerate() or 16000
                raw = wf.readframes(wf.getnframes())
    except Exception:
        return None
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if not len(audio):
        return None
    try:
        stamps = get_speech_timestamps(
            audio, VadOptions(min_silence_duration_ms=500), sampling_rate=rate,
        )
    except Exception:
        return None
    total_ms = int(len(audio) / rate * 1000)
    spans = sorted((int(s["start"] / rate * 1000), int(s["end"] / rate * 1000)) for s in stamps)
    if not spans:
        return {"speech_ratio": 0.0, "first_speech_ms": None,
                "no_speech_ms": [[0, total_ms]] if total_ms else []}
    speech_ms = sum(end - start for start, end in spans)
    gaps: list[list[int]] = []
    cursor = 0
    for start, end in spans:
        if start - cursor >= min_gap_ms:
            gaps.append([cursor, start])
        cursor = max(cursor, end)
    if total_ms - cursor >= min_gap_ms:
        gaps.append([cursor, total_ms])
    gaps.sort(key=lambda pair: pair[1] - pair[0], reverse=True)
    return {
        "speech_ratio": round(min(1.0, speech_ms / total_ms), 3) if total_ms else None,
        "first_speech_ms": spans[0][0],
        "no_speech_ms": sorted(gaps[:max_gaps]),
    }


def audio_profile(path: str | Path, *, silence_db: float = -30.0, min_silence_s: float = 0.8,
                  max_gaps: int = 4, home: Path | None = None) -> dict[str, Any]:
    """Compact audio hints for digest: loudness, speech ratio, no-speech gaps.

    Loudness and volume-based silence come from one ffmpeg pass; speech/no-speech
    comes from Silero VAD when faster-whisper is present, and falls back to the
    volume-based silence otherwise (`source` says which). Music with a loud bed
    is not silence, which is why the VAD path matters.

    Output is deliberately small (milliseconds, at most `max_gaps` intervals)
    because it rides along in every digest call. `has_audio: false` means there
    is no track; a missing file is unmeasured, never "silent".
    """
    p = Path(path)
    body: dict[str, Any] = {
        "has_audio": False,
        "mean_dbfs": None,
        "max_dbfs": None,
        "silence_ratio": None,
        "speech_ratio": None,
        "first_speech_ms": None,
        "no_speech_ms": [],
        "source": None,
    }
    if not p.exists():
        return body
    try:
        info = probe(p, home=home)
    except Video2AgentError as exc:
        if exc.code == "E_FFMPEG":
            raise
        return body
    duration_ms = int(info.get("duration_ms") or 0)
    if not info.get("has_audio"):
        return body
    body["has_audio"] = True
    res = run([
        _ffmpeg(home=home, auto_install=True), "-hide_banner", "-nostdin", "-v", "info", "-i", str(p),
        # The null muxer selects video too unless it is disabled. A digest only
        # needs the audio stream for these filters.
        "-vn", "-sn", "-dn",
        "-af", f"silencedetect=noise={silence_db}dB:d={min_silence_s},volumedetect",
        "-f", "null", "-",
    ], timeout=900)
    text = res.stderr or ""
    mean = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", text)
    peak = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", text)
    if mean:
        body["mean_dbfs"] = round(float(mean.group(1)), 1)
    if peak:
        body["max_dbfs"] = round(float(peak.group(1)), 1)
    starts = [float(m.group(1)) for m in re.finditer(r"silence_start:\s*(-?[0-9.]+)", text)]
    ends = [float(m.group(1)) for m in re.finditer(r"silence_end:\s*(-?[0-9.]+)", text)]
    silences: list[list[int]] = []
    for index, start in enumerate(starts):
        end = ends[index] if index < len(ends) else (duration_ms / 1000.0)
        start_ms = max(0, int(round(start * 1000)))
        end_ms = max(start_ms, int(round(end * 1000)))
        if end_ms - start_ms >= int(min_silence_s * 1000):
            silences.append([start_ms, end_ms])
    if duration_ms:
        # Scanned and found nothing: 0.0, not null. null means "not measured".
        body["silence_ratio"] = round(min(1.0, sum(e - s for s, e in silences) / duration_ms), 3)
    speech = speech_profile(p, max_gaps=max_gaps, home=home)
    if speech is not None:
        body.update({
            "speech_ratio": speech["speech_ratio"],
            "first_speech_ms": speech["first_speech_ms"],
            "no_speech_ms": speech["no_speech_ms"],
            "source": "silero",
        })
    else:
        longest = sorted(silences, key=lambda pair: pair[1] - pair[0], reverse=True)[:max_gaps]
        body["no_speech_ms"] = sorted(longest)
        body["source"] = "silence"
    return body


def extract_embedded_subtitle(video_path: str | Path, out_path: str | Path, stream_index: int = 0, *, home: Path | None = None) -> Path | None:
    out = Path(out_path)
    ensure_dir(out.parent)
    res = run([
        _ffmpeg(home=home, auto_install=True), "-y", "-hide_banner", "-loglevel", "error", "-i", str(video_path),
        "-map", f"0:s:{stream_index}", "-c:s", "webvtt", str(out),
    ], timeout=120)
    if res.ok and out.exists() and out.stat().st_size > 0:
        return out
    return None


def download_cover(url: str, out_path: str | Path, *, referer: str = "https://www.bilibili.com/",
                   allow_private: bool = False) -> Path | None:
    """Fetch a cover image from a public http(s) URL.

    The URL comes from search results, so it is untrusted: `file://` would read a local
    file, and 127.0.0.1 / 169.254.169.254 would reach the loopback or a metadata
    service.
    """
    from .net import assert_public_url, safe_urlopen

    out = Path(out_path)
    ensure_dir(out.parent)
    try:
        assert_public_url(url, allow_private=allow_private)
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
            "Referer": referer,
        })
        with safe_urlopen(req, timeout=20, allow_private=allow_private) as resp:
            data = resp.read(8 * 1024 * 1024)
        out.write_bytes(data)
        with Image.open(out) as im:
            im = im.convert("RGB")
            im.save(out, "JPEG", quality=86)
        return out
    except Exception:
        return None


def contact_sheet(paths: list[str | Path], out_path: str | Path, *, cols: int = 3,
                  thumb_width: int = 480, labels: bool = True) -> Path | None:
    paths = [Path(p) for p in paths if Path(p).exists()]
    if not paths:
        return None
    out = Path(out_path)
    ensure_dir(out.parent)
    thumb_h = int(thumb_width * 9 / 16)
    rows = math.ceil(len(paths) / cols)
    pad = 12
    label_h = 22 if labels else 0
    W = cols * thumb_width + (cols + 1) * pad
    H = rows * (thumb_h + label_h) + (rows + 1) * pad
    canvas = Image.new("RGB", (W, H), (245, 245, 242))
    draw = ImageDraw.Draw(canvas)
    for i, p in enumerate(paths):
        r, c = divmod(i, cols)
        x = pad + c * (thumb_width + pad)
        y = pad + r * (thumb_h + label_h + pad)
        try:
            with Image.open(p) as im:
                tile = ImageOps.fit(im.convert("RGB"), (thumb_width, thumb_h), method=Image.Resampling.LANCZOS)
                canvas.paste(tile, (x, y))
            if labels:
                draw.rectangle([x, y + thumb_h, x + thumb_width, y + thumb_h + label_h], fill=(32, 32, 30))
                draw.text((x + 8, y + thumb_h + 4), f"{i + 1:02d}", fill=(255, 255, 255))
        except Exception:
            continue
    canvas.save(out, "JPEG", quality=88)
    return out


def _canny(gray: np.ndarray, low: int, high: int) -> np.ndarray:
    """Return one-pixel edges using Sobel L1 magnitude and 8-connected hysteresis."""
    padded = np.pad(gray.astype(np.int32), 1, mode="edge")
    tl, top, tr = padded[:-2, :-2], padded[:-2, 1:-1], padded[:-2, 2:]
    left, right = padded[1:-1, :-2], padded[1:-1, 2:]
    bl, bottom, br = padded[2:, :-2], padded[2:, 1:-1], padded[2:, 2:]
    gx = tr + 2 * right + br - tl - 2 * left - bl
    gy = bl + 2 * bottom + br - tl - 2 * top - tr
    ax, ay = np.abs(gx), np.abs(gy)
    mag = ax + ay
    horizontal = (ay << 15) < ax * 13573  # tan(22.5 degrees) in fixed point
    vertical = (ay << 15) > ax * (13573 + 65536)
    diagonal = ~(horizontal | vertical)
    same_sign = (gx ^ gy) >= 0
    m = np.pad(mag, 1)
    peaks = (horizontal & (mag > m[1:-1, :-2]) & (mag >= m[1:-1, 2:]))
    peaks |= vertical & (mag > m[:-2, 1:-1]) & (mag >= m[2:, 1:-1])
    peaks |= diagonal & same_sign & (mag > m[:-2, :-2]) & (mag > m[2:, 2:])
    peaks |= diagonal & ~same_sign & (mag > m[:-2, 2:]) & (mag > m[2:, :-2])
    eligible = peaks & (mag > low)
    weak = eligible & (mag <= high)
    strong = eligible & (mag > high)
    if not weak.any() or not strong.any():
        return strong
    remaining = np.pad(weak, 1)
    edges = np.pad(strong, 1)
    # Seed only strong pixels next to a weak edge.
    neighbors = np.lib.stride_tricks.sliding_window_view(remaining, (3, 3)).any(axis=(-2, -1))
    frontier = [(y + 1, x + 1) for y, x in zip(*np.nonzero(strong & neighbors))]
    while frontier:
        y, x = frontier.pop()
        region = remaining[y - 1:y + 2, x - 1:x + 2]
        rows, cols = np.nonzero(region)
        region[rows, cols] = False
        edges[y + rows - 1, x + cols - 1] = True
        frontier.extend(zip(y + rows - 1, x + cols - 1))
    return edges[1:-1, 1:-1]


def _edge_density(gray: np.ndarray) -> float:
    return float(_canny(gray, 80, 160).mean())


def _line_score(gray: np.ndarray) -> float:
    """Score long supported segments in a bounded, deterministic Hough search."""
    height, width = gray.shape
    y, x = np.nonzero(_canny(gray, 60, 160))
    threshold = 60
    if x.size < threshold:
        return 0.0
    radius = math.ceil(math.hypot(width, height))
    angles = np.deg2rad(np.arange(180))
    cos, sin = np.cos(angles), np.sin(angles)
    bins = np.rint(cos[:, None] * x + sin[:, None] * y).astype(np.int32) + radius
    votes = np.array([np.bincount(row, minlength=2 * radius + 1) for row in bins])
    angle_ids, distances = np.nonzero(votes >= threshold)
    order = np.argsort(-votes[angle_ids, distances], kind="stable")[:240]
    active = np.ones(x.size, dtype=bool)
    minimum = max(40, width // 8)
    count = 0
    for angle, distance in zip(angle_ids[order], distances[order]):
        # One rounded rho bin supplies the votes. Use the dominant axis to
        # follow the segment in pixel steps and bridge gaps of up to 8 pixels.
        points = np.flatnonzero(active & (bins[angle] == distance))
        if points.size < threshold:
            continue
        axis = x if abs(sin[angle]) >= abs(cos[angle]) else y
        points = points[np.argsort(axis[points], kind="stable")]
        for span in np.split(points, np.flatnonzero(np.diff(axis[points]) > 9) + 1):
            dx, dy = np.ptp(x[span]), np.ptp(y[span])
            coverage = np.unique(axis[span]).size / (axis[span[-1]] - axis[span[0]] + 1)
            if coverage >= 0.60 and max(dx, dy) >= minimum and (dx > width * 0.35 or dy > height * 0.35):
                count += 1
                active[span] = False
                if count == 40:
                    return 1.0
    return count / 40.0


def _sharpness(gray: np.ndarray) -> float:
    """Smooth 0-1 sharpness from Laplacian variance.

    The old `min(1, var/900)` pinned 62-71% of real frames at exactly 1.0 (measured:
    var p50 = 1111, p90 = 3216), which made the feature useless downstream. An
    exponential saturates just as monotonically but keeps ordering: p50 -> 0.52,
    p90 -> 0.88 on the same 120 frames.
    """
    gray = gray.astype(np.float64)
    pixels = np.pad(gray, 1, mode="reflect")
    lap = pixels[:-2, 1:-1] + pixels[2:, 1:-1] + pixels[1:-1, :-2] + pixels[1:-1, 2:] - 4 * gray
    return 1.0 - math.exp(-float(lap.var()) / 1500.0)


def _phash(gray: np.ndarray) -> str:
    """Real perceptual hash (DCT), not an 8x8 average.

    The old version compared an 8x8 thumbnail against its own mean, which is an
    average hash: it only survives downscaling, not brightness/geometry changes, and
    it was never read anyway. This is the classic pHash: 32x32 DCT, keep the low
    8x8 block, threshold at its median. Same 16-hex output, now comparable with
    hamming distance (see hamming_distance).
    """
    small = gray if gray.shape == (32, 32) else np.asarray(
        Image.fromarray(gray).resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float32
    )
    small = small.astype(np.float32)
    n = 32
    k = np.arange(n)
    dct = np.cos(np.pi * (2 * k[:, None] + 1) * k[None, :] / (2 * n)) * np.sqrt(2.0 / n)
    dct[0, :] *= np.sqrt(1.0 / 2.0)
    low = dct @ small @ dct.T
    block = low[:8, :8].flatten().copy()
    median = float(np.median(block[1:]))  # drop DC: it encodes average brightness
    value = 0
    for b in block:
        value = (value << 1) | int(b > median)
    return f"{value:016x}"


def hamming_distance(a: str, b: str) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def frame_features(path: str | Path, prev_gray: np.ndarray | None = None) -> tuple[dict[str, Any], np.ndarray]:
    with Image.open(path) as im:
        im = im.convert("RGB")
        w, h = im.size
        gray = np.asarray(im.convert("L").resize((160, 90), Image.Resampling.BILINEAR), dtype=np.uint8)
    if prev_gray is not None and prev_gray.shape == gray.shape:
        motion = float(np.mean(np.abs(gray.astype(np.int16) - prev_gray.astype(np.int16))) / 255.0)
    else:
        motion = 0.0
    color_entropy = 0.0
    with Image.open(path) as im:
        hist = im.convert("RGB").histogram()
    total = sum(hist) or 1
    for i in range(0, len(hist), 256):
        channel = hist[i:i + 256]
        probs = [c / total for c in channel if c]
        ent = -sum(p * math.log(p + 1e-12, 2) for p in probs) / 8.0
        color_entropy += ent / 3.0
    return {
        "width": w,
        "height": h,
        "motion": round(motion, 4),
        "edge_density": round(_edge_density(gray), 4),
        "line_score": round(_line_score(gray), 4),
        "sharpness": round(_sharpness(gray), 4),
        "color_entropy": round(color_entropy, 4),
        "phash": _phash(gray),
        # Not measured yet, and deliberately not 0.0: "we never read this frame" and
        # "this frame has no text" are different facts, and the label scorer used to
        # treat the former as the latter (every slide became `animation`).
        "text_coverage": None,
        "ocr_status": "unmeasured",
    }, gray
