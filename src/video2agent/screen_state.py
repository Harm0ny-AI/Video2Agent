"""Find two useful views of the same layout without interpreting UI content."""

from __future__ import annotations

import math
from collections.abc import Iterator
from typing import Any

import numpy as np
from PIL import Image


def _pairs(pictures: list[Image.Image]) -> list[tuple[int, int, bool]]:
    # Shared edges identify the layout even when most of the page is blank.
    gray = np.stack([np.asarray(p.convert("L").resize((96, 60), Image.Resampling.BILINEAR))
                     for p in pictures]).astype(np.int16)
    edges = np.maximum(np.abs(gray[:, 1:, :-1] - gray[:, :-1, :-1]),
                       np.abs(gray[:, :-1, 1:] - gray[:, :-1, :-1])) > 13
    counts = edges.sum(axis=(1, 2))
    n = len(pictures)
    distance = np.zeros((n, n))
    candidates = []
    for i in range(n - 1):
        delta = np.abs(gray[i, :-1, :-1] - gray[i + 1:, :-1, :-1])
        distance[i, i + 1:] = np.minimum(delta, 48).mean(axis=(1, 2))
        shared = ((delta < 20) & edges[i] & edges[i + 1:]).sum(axis=(1, 2))
        for j in range(i + max(2, n // 2), n):
            matched = int(shared[j - i - 1])
            overlap = matched / max(1, int(counts[i]), int(counts[j]))
            if matched >= 60 and overlap >= 0.60 and distance[i, j] < 6:
                candidates.append((i, j, overlap))
    ranked = []
    for i, j, overlap in candidates:
        # Did the screen leave this layout between the two observations?
        away = float(np.minimum(distance[i, i + 1:j], distance[i + 1:j, j]).max())
        if away >= max(4, distance[i, j] * 2):
            # Prefer the original page over a recurring dialog.
            score = (j - i) * overlap * min(12, away) * (1.75 if i == 0 else 1)
            ranked.append((score, i, j, True))
        elif i == 0 and j == n - 1 and overlap >= .86 and distance.max() < 2:
            ranked.append((0., i, j, False))
    return [(i, j, away) for _, i, j, away in sorted(ranked, reverse=True)[:3]]


def _groups(mask: np.ndarray) -> Iterator[tuple[int, int, int, int]]:
    pending = set(zip(*np.nonzero(mask)))
    while pending:
        y, x = pending.pop()
        left = right = x
        top = bottom = y
        stack = [(y, x)]
        while stack:
            y, x = stack.pop()
            left, right = min(left, x), max(right, x)
            top, bottom = min(top, y), max(bottom, y)
            for r in range(y - 1, y + 2):
                for c in range(x - 1, x + 2):
                    if (r, c) in pending:
                        pending.remove((r, c))
                        stack.append((r, c))
        yield int(left), int(top), int(right + 1), int(bottom + 1)


def _region(before: Image.Image, after: Image.Image, returned: bool) -> str | None:
    # Keep small edits near unchanged lettering. Large moving backgrounds,
    # isolated cursors and the outermost system bars are poor comparison cues.
    planes = []
    for p in (before, after):
        planes.append(np.asarray(p.convert("L"), dtype=np.int16))
    a, b = planes
    h, w = a.shape
    diff = np.abs(a - b)
    changed = diff > 21
    changed[:round(h * .045)] = changed[round(h * .96):] = False
    if changed.mean() > .16:
        return None
    def strokes(plane: np.ndarray) -> np.ndarray:
        edges = np.maximum(np.abs(plane - np.roll(plane, 1, axis=1)),
                           np.abs(plane - np.roll(plane, 1, axis=0)))
        edges[0, :] = edges[:, 0] = 0
        return edges > 20

    first, second = strokes(a), strokes(b)
    steady = first & second & (diff < 13)
    # Look for stable UI around the perimeter, not just a rotating object
    # in the middle. An empty string means compare the whole view.
    border = steady.sum() - steady[h // 5:h * 4 // 5, w // 5:w * 4 // 5].sum()
    if border < w * h * .007:
        return None
    fallback = "" if returned and changed.mean() < .04 else None
    if changed.sum() < 6:
        return fallback
    step = 6
    tiled = np.pad(changed, ((0, -h % step), (0, -w % step)))
    groups = tiled.reshape(tiled.shape[0] // step, step, -1, step).sum(axis=(1, 3))
    parts = []
    for x, y, r, s in _groups(groups >= 2):
        x, y, r, s = x * step, y * step, min(w, r * step), min(h, s * step)
        box = np.s_[y:s, x:r]
        near = np.s_[max(0, y - 10):s + 10, max(0, x - 23):r + 23]
        area = int(changed[box].sum())
        signal = int(diff[box].max())
        if area < 3 or signal < 38 or (r - x) * (s - y) > w * h * .26:
            continue
        # A moving pointer leaves a mark in only one of the views.
        if any((side[box] & changed[box]).sum() < area * .45 for side in (first, second)):
            continue
        support = int(steady[near].sum())
        score = support * min(signal, 110) / (10 + int(changed[near].sum()))
        if support >= 36 and steady[box].sum() >= 5:
            parts.append((score, x, y, r, s))
    if len(parts) < 2:
        return fallback
    parts.sort(reverse=True)
    if not returned and len(parts) >= 4:
        return ""
    _, x, y, r, s = parts[0]
    related = [p for p in parts[1:] if p[0] >= parts[0][0] * .18
               and abs((p[1]+p[3]) - (x+r)) < w * .44 and abs((p[2]+p[4]) - (y+s)) < h * .42]
    if not related:
        return fallback
    left = max(0, math.floor(1000 * (min(x, *(p[1] for p in related)) / w - .14)))
    t = max(0, math.floor(1000 * (min(y, *(p[2] for p in related)) / h - .075)))
    u = min(1000, math.ceil(1000 * (max(r, *(p[3] for p in related)) / w + .14)))
    v = min(1000, math.ceil(1000 * (max(s, *(p[4] for p in related)) / h + .075)))
    if (u - left) * (v - t) > 240_000:
        return fallback
    return ",".join(f"{n / 1000:g}" for n in (left, t, u - left, v - t))


def screen_pair(samples: list[tuple[Image.Image, dict[str, Any]]]) -> dict[str, str] | None:
    """One optional exact replay request from an already decoded short overview."""
    if not 4 <= len(samples) <= 17 or len({p.size for p, _ in samples}) != 1:
        return None
    pictures = []
    for p, _ in samples:
        thumb = p.copy()
        thumb.thumbnail((480, 480), Image.Resampling.BILINEAR)
        pictures.append(thumb)
    for i, j, returned in _pairs(pictures):
        crop = _region(pictures[i], pictures[j], returned)
        if crop is not None:
            at = f"{samples[i][1]['t_ms']}ms,{samples[j][1]['t_ms']}ms"
            return {"at": at, **({"crop": crop} if crop else {})}
    return None
