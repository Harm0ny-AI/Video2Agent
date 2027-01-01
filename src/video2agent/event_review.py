"""Bounded event measurements using the existing FFmpeg runtime.

Both streams use the same input seek. Do not infer timestamps from nominal
fps or close up a silent gap. Return numbers, never the decoded media.
"""

from __future__ import annotations

import re
import subprocess
from bisect import bisect_left
from typing import Any

import numpy as np

from .screen_changes import inspection, local_changes
from .timing import MAX_FRAMES, MAX_MS, measure_window, track_patch
from .util import Video2AgentError, no_window_kwargs

WIDTH, HEIGHT = 160, 90
RATE = 16000
_VIDEO = re.compile(rb"\[Parsed_showinfo_\d+ @ [^\]]+\]\s+n:\s*\d+\s+pts:\s*(-?\d+)\s")
_AUDIO = re.compile(rb"\[Parsed_ashowinfo_\d+ @ [^\]]+\]\s+n:\s*\d+\s+pts:\s*(-?\d+)\s[^\r\n]*?nb_samples:(\d+)")


def seed_point(track: str | None) -> tuple[int, int] | None:
    if track is None:
        return None
    try:
        x, y = map(float, track.split(","))
        if 0 <= x <= 1 and 0 <= y <= 1:
            px, py = round(x * (WIDTH - 1)), round(y * (HEIGHT - 1))
            if 5 <= px < WIDTH - 5 and 5 <= py < HEIGHT - 5:
                return px, py
    except (ValueError, AttributeError):
        pass
    raise Video2AgentError("E_ARGS", "Choose track='x,y' inside the region, leaving five pixels around the point.")


def check_window(start: int, end: int | None) -> None:
    if end is None or not 0 <= start < end <= start + MAX_MS:
        raise Video2AgentError("E_ARGS", "Choose a positive event window of at most 8 seconds.",
                               "Use a motion survey first, then set start and end around a change.")


def peaks(times: list[float], changes: list[float], *, count: int = 5) -> list[float]:
    """Spaced motion candidates, strongest first. Each difference ends at i+1."""
    if not changes:
        return []
    # Keep a few independent events instead of returning every frame of a cut.
    separation = min(1000, max(120, (times[-1] - times[0]) / 12))
    chosen = []
    for i in sorted(range(len(changes)), key=changes.__getitem__, reverse=True):
        if changes[i] < 0.5:
            break
        t = times[i + 1]
        if all(abs(t - other) >= separation for other in chosen):
            chosen.append(t)
            if len(chosen) >= count:
                break
    return chosen


def inspect_at(times: list[float], targets: list[float]) -> str:
    """One chronological sheet of nearby samples, including the first seed.

    Derive neighbours from observed times, including gaps and variable rates.
    Round down for a seek which returns the first frame at or after its offset.
    """
    if not times or not targets:
        return ""
    selected = {int(times[0])}
    for t in dict.fromkeys(targets):
        i = bisect_left(times, t)
        if i == len(times) or times[i] != t:
            continue
        group = {int(x) for x in times[max(0, i - 1):i + 2]}
        if len(selected | group) <= 16:
            selected.update(group)
        if len(selected) == 16:
            break
    return ",".join(f"{t}ms" for t in sorted(selected))


def _decode(cmd: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, **no_window_kwargs())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Video2AgentError("E_DECODE", "Could not decode the event window. Try a shorter interval.") from exc


def _audio(common: list[str], start: int, end: int) -> tuple[np.ndarray | None, float | None, str]:
    # ashowinfo reports times in samples after resampling. Reject discontinuous
    # blocks rather than attributing a sound to the wrong frame.
    try:
        proc = _decode([*common, "-map", "0:a:0", "-vn", "-af",
                        "aresample=16000,aformat=sample_fmts=flt:channel_layouts=mono,ashowinfo",
                        "-t", f"{(end-start)/1000:.3f}", "-f", "f32le", "pipe:1"])
    except Video2AgentError:
        return None, None, "unavailable"
    if proc.returncode:
        absent = b"matches no streams" in proc.stderr
        return None, None, "absent" if absent else "unavailable"
    rows = _AUDIO.findall(proc.stderr)
    if not rows or not proc.stdout or len(proc.stdout) % 4:
        return None, None, "unavailable"
    first = int(rows[0][0])
    pos = first
    for stamp, n in rows:
        if abs(int(stamp) - pos) > 1:
            return None, None, "discontinuous"
        pos += int(n)
    offset = max(0, first)
    data = np.frombuffer(proc.stdout, dtype="<f4")[max(0, -first):]
    data = data[:max(0, (end-start)*16 - offset)]
    if not data.size or not np.isfinite(data).all():
        return None, None, "unavailable"
    return np.clip(data, -1, 1), start + offset * 1000 / RATE, "measured"


def review(ffmpeg: str, source: str, start: int, end: int, *, crop: str | None = None,
           center: tuple[int, int] | None = None, max_frames: int = MAX_FRAMES, brief: bool = False) -> dict[str, Any]:
    check_window(start, end)
    cap = min(MAX_FRAMES, max(1, max_frames))
    common = [ffmpeg, "-nostdin", "-nostats", "-hide_banner", "-loglevel", "info", "-filter_threads", "1",
              "-threads", "2", "-protocol_whitelist", "file,pipe", "-ss", f"{start/1000:.3f}",
              "-t", f"{(end-start)/1000:.3f}", "-i", source]
    filters = [f"scale={WIDTH}:{HEIGHT}", "format=gray", "settb=AVTB", "showinfo"]
    if crop:
        filters.insert(0, crop)
    proc = _decode([*common, "-map", "0:V:0", "-an", "-vf", ",".join(filters), "-fps_mode", "passthrough",
                    "-frames:v", str(cap + 1), "-threads", "1", "-f", "rawvideo", "pipe:1"])
    n, remainder = divmod(len(proc.stdout), WIDTH * HEIGHT)
    stamps = _VIDEO.findall(proc.stderr)
    if proc.returncode or remainder or not n or len(stamps) < n:
        raise Video2AgentError("E_DECODE", "No timestamped frames available. Try a wider window or a motion survey.")
    frames = np.frombuffer(proc.stdout, dtype=np.uint8).reshape(n, HEIGHT, WIDTH)
    pairs = []
    first_frame = 0
    for i, pts in enumerate(stamps[:n]):
        t = round(start + int(pts) / 1000, 3)
        if start <= t < end:
            if pairs and t <= pairs[-1][0]:
                raise Video2AgentError("E_DECODE", "Non-increasing frame times. Try a different window.")
            if not pairs:
                first_frame = i
            elif i != first_frame + len(pairs):
                raise Video2AgentError("E_DECODE", "Discontinuous frame order. Try a different window.")
            pairs.append((t, frames[i]))
    if not pairs:
        raise Video2AgentError("E_DECODE", "No frame starts in this window. Try a wider interval.")
    capped = len(pairs) > cap
    pairs = pairs[:cap]
    audio, offset, audio_status = _audio(common, start, end)
    data = measure_window(pairs, start_ms=start, end_ms=end, audio=audio,
                          audio_start_ms=offset, budget=5 if brief else 14)
    data["coverage"].update(frame_cap=capped, audio_status=audio_status)
    times = [p[0] for p in pairs]
    changes = [float(np.abs(b.astype(np.int16) - a).mean()) for (_, a), (_, b) in zip(pairs, pairs[1:])]
    data["peaks_ms"] = peaks(times, changes)
    levels = [float(frame.mean()) for _, frame in pairs]
    low = int(np.argmin(levels))
    if levels[low] < 8 and max(levels) - levels[low] > 12:
        data["darkest_ms"] = times[low]
    if center is not None:
        data["track"] = track_patch(pairs, center=center, search=16)
        data["track"]["coordinates"] = "time_ms,x,y in 160x90 ROI pixels, origin top left"
    targets = list(data["peaks_ms"])
    if "darkest_ms" in data:
        targets.insert(0, data["darkest_ms"])
    path = data.get("track", {}).get("path", [])
    if path:
        targets.insert(0, path[-1][0])
    data["inspect_at"] = inspect_at(times, targets)
    if center is None and "darkest_ms" not in data:
        changes_ms = local_changes(times, frames[first_frame:first_frame + len(times)], targets)
        if changes_ms:
            data["local_changes_ms"] = changes_ms
            data["inspect_at"] = inspection(times, targets, changes_ms)
    data["window_ms"] = [start, end]
    data["interpretation"] = ("Check missing evidence in one frames call (at=inspect_at, sheet=true). "
                              "Verify candidate identity visually. Cells are row,column from top left. "
                              "Sound onsets are not speech or proof of a cause.")
    return data
