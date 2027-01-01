"""Local, time-relative changes in a bounded sequence of luma previews."""

from __future__ import annotations

import math

import numpy as np


def crop_layout(count: int, width: int, height: int, layout: tuple[int, int, int, int],
                label: int) -> tuple[int, int, int, int]:
    """Repack narrow or tall UI strips without increasing the original sheet area."""
    cols, rows, w, h = layout
    budget = cols * rows * w * (h + label)
    ratio = width / height
    # Avoid reshuffling familiar layouts for a negligible increase in size.
    best = 1.15 * min(w / width, h / height)
    for c in range(1, min(8, count) + 1):
        r = math.ceil(count / c)
        area = budget // (r * c)
        # tile_width * (tile_width / ratio + label) <= area
        bound = 2 * area / (math.sqrt(label * label + 4 * area / ratio) + label)
        tw = int(min(bound, 1280 // c, (1280 // r - label) * ratio))
        th = int(tw / ratio)
        scale = min(tw / width, th / height)
        if tw >= 128 and th >= 1 and scale > best:
            layout = c, r, tw, th
            best = scale
    return layout


def local_changes(times: list[float], frames: np.ndarray, motion: list[float]) -> list[float]:
    """Nominate changes in otherwise quiet areas, without classifying their cause."""
    if len(times) < 6 or frames.shape != (len(times), 90, 160):
        return []
    # Use the existing 160x90 decode. Subtract in small batches so a high-rate
    # input cannot allocate a second full sequence of signed pixels.
    cells = np.empty((len(times) - 1, 360), dtype=np.float32)
    for i in range(0, len(cells), 32):
        end = min(i + 32, len(cells))
        delta = np.subtract(frames[i + 1:end + 1], frames[i:end], dtype=np.int16)
        np.abs(delta, out=delta)
        cells[i:end] = delta.reshape(-1, 18, 5, 20, 8).mean(axis=(2, 4), dtype=np.float32).reshape(-1, 360)
    # Each 8x5 tile competes against its own motion floor, not the camera.
    # A small floor in luma units suppresses compression noise in flat areas.
    cells /= np.median(cells, axis=0) + 3
    where = cells.argmax(axis=1)
    cells.partition(-2, axis=1)
    score = cells[:, -2:].mean(axis=1)
    threshold = max(1.3, 2.2 * float(np.median(score)))
    choices: list[int] = []
    for index in np.argsort(-score, kind="stable"):
        i = int(index)
        if score[i] < threshold:
            break
        at = times[i + 1]
        if any(abs(at - t) < 85 for t in motion):
            continue
        # In a short burst of repeated flashes retain its first strong onset.
        for j in range(i - 1, max(-1, i - 45), -1):
            if at - times[j + 1] > 400:
                break
            if where[i] == where[j] and score[j] >= score[index] * .85:
                i = j
        at = times[i + 1]
        if (any(abs(at - t) < 85 for t in motion)
                or any(abs(at - times[j + 1]) < 220 for j in choices)):
            continue
        choices.append(i)
        if len(choices) == 3:
            break
    return [times[i + 1] for i in choices]


def inspection(times: list[float], motion: list[float], changes: list[float]) -> str:
    """Keep all original motion anchors and place adjacent frames in spare cells."""
    positions = {t: i for i, t in enumerate(times)}
    selected = {0}
    for step, targets in ((0, motion + changes), (-1, motion[:2]), (-1, changes),
                          (1, changes[::-1]), (-1, motion[2:]), (1, motion)):
        for t in targets:
            index = positions[t] + step
            if 0 <= index < len(times) and len(selected) < 16:
                selected.add(index)
    return ",".join(f"{t}ms" for t in sorted({int(times[i]) for i in selected}))
