"""Read recurring subtitles from the video picture before trying speech recognition."""

from __future__ import annotations

import hashlib
import math
import queue
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from functools import cached_property
from itertools import combinations
from pathlib import Path
from statistics import median
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from . import lite_ocr, media, os_ocr
from .errors import OcrFailed
from .text import normalize_text
from .util import Video2AgentError

MAX_DURATION_SEC: float | None = None
_GAP_MS = 2500
_SEGMENT_MS = 6000
_BLANK_SEGMENT_MS = 3000
_LITE_BATCH_SEGMENTS = 24
_CJK = re.compile(r"[\u3400-\u9fff]")
_HAN_ADJACENT_SPACE = re.compile(r"(?<=[\u3400-\u9fff]) | (?=[\u3400-\u9fff])")
_NUMERIC_TOKEN = re.compile(r"[0-9]+(?:[.,][0-9]+)*")
_THOUSANDS_TOKEN = re.compile(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?")
_KANA = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
_HANGUL = re.compile(r"[\uac00-\ud7af]")
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_TRAD_ONLY = re.compile(
    "[這個為們說對時會學國點與機發開關體實業經進動種問頭無從後過還將見樣現認讓給應該覺總數畫變題語測試訊網車長門間電飛馬魚鳥"
    "視聽讀寫銀錢愛廣東專樂書萬歲聲]"
)
_SIMP_ONLY = re.compile(
    "[这个为们说对时会学国点与机发开关体实业经进动种问头无从后过还将见样现认让给应该觉总数画变题语测试讯网车长门间电飞马鱼鸟"
    "视听读写银钱爱广东专乐书万岁声]"
)
_LATIN_DIACRITICS = re.compile(r"[àâçéèêëîïôùûüÿœæäößáíóúñ¿¡ãõğışłńśźżąćę]")
_PROTECTED = re.compile(r"\d+(?:[.,]\d+)*|[不没沒别別无無非]|\b(?:not|no|never|don['’]t|can['’]t|won['’]t)\b", re.I)
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class _Row:
    text: str
    x: float
    y: float
    w: float
    h: float


@dataclass(frozen=True)
class _ScanRead:
    rows: tuple[_Row, ...] = ()
    dense_stack: bool = False


@dataclass(frozen=True)
class SubtitleLineSpec:
    center_y: float
    height: float
    y_tol: float
    h_min: float
    h_max: float
    x_min: float
    x_max: float


@dataclass(frozen=True)
class _StaticOverlay:
    text: str
    box: _Row
    same_y_sidebar: bool = False


@dataclass(frozen=True)
class SubtitleBandModel:
    lines: tuple[SubtitleLineSpec, ...]
    roi: tuple[float, float, float, float]
    centered: bool
    y_mad: float
    h_mad: float
    static_overlays: tuple[_StaticOverlay, ...] = ()


@dataclass(frozen=True)
class _StrokeLane:
    features: np.ndarray
    columns: np.ndarray
    counts: np.ndarray
    occupied: np.ndarray
    norms: np.ndarray
    signed_features: np.ndarray | None = None
    signed_norms: np.ndarray | None = None


@dataclass(frozen=True)
class _StrokeSignature:
    digest: bytes
    primary: tuple[_StrokeLane, ...]
    auxiliary: tuple[_StrokeLane, ...]
    has_strokes: bool
    sharpness: float
    _thumb_pixels: np.ndarray

    @property
    def edges(self) -> np.ndarray:
        return self.primary[0].features >= 68 - 25

    @cached_property
    def thumb(self) -> np.ndarray:
        return _luma_thumb(self._thumb_pixels)


def _sample_lane(pixels: np.ndarray, max_height: int) -> np.ndarray:
    height, width = pixels.shape[:2]
    scale = min(1.0, max_height / height, 320 / width)
    if scale == 1.0:
        return pixels
    h, w = max(1, round(height * scale)), max(1, round(width * scale))
    ys = (2 * np.arange(h) + 1) * height // (2 * h)
    xs = (2 * np.arange(w) + 1) * width // (2 * w)
    return np.take(pixels[ys], xs, axis=1)


def _lane_features(pixels: np.ndarray, *, primary: bool) -> tuple[_StrokeLane, int]:
    channels = pixels.transpose(2, 0, 1).astype(np.int16, order="C")
    base = channels[:, :-1, :-1]
    dx = channels[:, :-1, 1:] - base
    dy = channels[:, 1:, :-1] - base
    if primary:
        sx = np.take_along_axis(dx, np.argmax(np.abs(dx), axis=0)[None], axis=0)[0]
        sy = np.take_along_axis(dy, np.argmax(np.abs(dy), axis=0)[None], axis=0)[0]
        grad = np.abs(sx) + np.abs(sy)
    else:
        grad = np.abs(dx).max(axis=0) + np.abs(dy).max(axis=0)
    height, width = grad.shape
    count = min(20, width)
    bins = np.arange(count + 1) * width // max(1, count)
    columns = bins[:-1]
    strong = grad >= 68
    counts = np.add.reduceat(strong.sum(axis=0), columns)
    min_px = np.maximum(6, (height * np.diff(bins) + 199) // 200)
    features = np.clip(grad - 25, 0, 192).astype(np.float32)
    squares = np.einsum("ij,ij->j", features, features)
    norms = np.sqrt(np.add.reduceat(squares, columns))
    strength = int((grad * strong).sum()) if primary else 0
    signed_features = signed_norms = None
    if primary:
        weight = features / np.maximum(grad, 1)
        signed_features = np.concatenate((weight * sx, weight * sy), axis=0)
        signed_squares = np.einsum("ij,ij->j", signed_features, signed_features)
        signed_norms = np.sqrt(np.add.reduceat(signed_squares, columns))
    return _StrokeLane(features, columns, counts, counts >= min_px, norms, signed_features, signed_norms), strength


def _luma_thumb(pixels: np.ndarray) -> np.ndarray:
    height, width = pixels.shape[:2]
    y_bins = np.arange(min(4, height) + 1) * height // min(4, height)
    x_bins = np.arange(min(16, width) + 1) * width // min(16, width)
    column_sums = np.add.reduceat(pixels, y_bins[:-1], axis=0, dtype=np.int32)
    red, green, blue = np.add.reduceat(column_sums, x_bins[:-1], axis=1).transpose(2, 0, 1)
    return (77 * red + 150 * green + 29 * blue) / (256 * np.diff(y_bins)[:, None] * np.diff(x_bins))


def _stroke_signature(
    rgb: bytes, width: int, height: int, *, band_model: SubtitleBandModel | None = None,
    crop_top: int = 0, display_height: int | None = None,
) -> _StrokeSignature:
    pixels = np.frombuffer(rgb, dtype=np.uint8).reshape(height, width, 3)
    modeled = bool(band_model and band_model.lines)
    primary_bounds = []
    auxiliary_bounds = []
    if band_model and band_model.lines:
        full_height = height if display_height is None else display_height
        for line in band_model.lines:
            y0 = max(0, math.floor((line.center_y - 0.55 * line.height) * full_height) - crop_top)
            y1 = min(height, math.ceil((line.center_y + 0.55 * line.height) * full_height) - crop_top)
            if y1 > y0:
                primary_bounds.append((y0, y1))
        if len(band_model.lines) == 1 and primary_bounds:
            y0, y1 = primary_bounds[0]
            auxiliary_bounds = [(a, b) for a, b in ((0, y0), (y1, height)) if b - a >= 8]
    if not primary_bounds:
        primary_bounds = [(0, height)]

    digest = hashlib.blake2b(digest_size=16)
    lanes = []
    strong_count = strength = 0
    for i, (y0, y1) in enumerate(primary_bounds + auxiliary_bounds):
        sampled = _sample_lane(pixels[y0:y1], 48 if modeled else 64)
        digest.update(np.ascontiguousarray(sampled))
        is_primary = i < len(primary_bounds)
        lane, lane_strength = _lane_features(sampled, primary=is_primary)
        lanes.append(lane)
        if i == 0:
            thumb_pixels = sampled
        if is_primary:
            strong_count += int(lane.counts.sum())
            strength += lane_strength
    primary = tuple(lanes[:len(primary_bounds)])
    auxiliary = tuple(lanes[len(primary_bounds):])
    has_strokes = any(lane.occupied.any() for lane in primary)
    size = primary[0].features.size
    if not modeled and 0 < size <= 1024:
        has_strokes |= strong_count >= 0.004 * size
    if len(primary_bounds) > 1:
        y0 = min(a for a, _ in primary_bounds)
        y1 = max(b for _, b in primary_bounds)
        thumb_pixels = _sample_lane(pixels[y0:y1], 48)
    return _StrokeSignature(
        digest.digest(), primary, auxiliary, has_strokes, strength / max(1, strong_count),
        thumb_pixels,
    )


def _lane_similarity(curr: _StrokeLane, anchor: _StrokeLane) -> np.ndarray:
    products = np.einsum("ij,ij->j", curr.features, anchor.features)
    dots = np.add.reduceat(products, curr.columns)
    norms = curr.norms * anchor.norms
    return np.divide(dots, norms, out=np.zeros_like(dots), where=(norms > 0) & (curr.occupied & anchor.occupied))


def _adjacent(mask: np.ndarray) -> bool:
    return bool(np.any(mask[:-1] & mask[1:]))


def _primary_lane_agrees(curr: _StrokeLane, anchor: _StrokeLane) -> bool:
    either = curr.occupied | anchor.occupied
    if not either.any():
        return True
    if not curr.occupied.any() or not anchor.occupied.any():
        return False
    sims = _lane_similarity(curr, anchor)
    core = curr.occupied & anchor.occupied
    changed = either & (sims < 0.65)
    span = np.flatnonzero(either)
    changes = np.flatnonzero(changed)
    left, right = changed[span[[0, -1]]]
    # Permit one contiguous change at an outer edge when the rest of the lane agrees.
    outer_event = False
    if left != right and changes[-1] - changes[0] + 1 == len(changes):
        remaining = sims[core & ~changed]
        total_a, total_c = anchor.counts.sum(), curr.counts.sum()
        outer_event = (len(remaining) >= 2 and remaining.mean() >= 0.85 and remaining.min() >= 0.70
                       and abs(total_c - total_a) < 0.22 * max(total_c, total_a))
    if not outer_event and (np.count_nonzero(core & changed) >= 2
                            or np.any(core & (sims < 0.45))
                            or _adjacent(either & (sims < 0.80))
                            or (left and right and len(span) > 1)
                            or (len(changes) and len(span) <= 4)):
        return False
    if (curr.signed_features is None or anchor.signed_features is None
            or curr.signed_norms is None or anchor.signed_norms is None):
        return True
    products = np.einsum("ij,ij->j", curr.signed_features, anchor.signed_features)
    dots = np.add.reduceat(products, curr.columns)
    norms = curr.signed_norms * anchor.signed_norms
    interior = core & (norms > 0)
    interior[span[[0, -1]]] = False
    if outer_event:
        interior &= ~changed
    signed_sims = np.divide(dots, norms, out=np.zeros_like(dots), where=interior)
    return not _adjacent(interior & (signed_sims < 0.60) & (sims - signed_sims >= 0.15))


def _visual_same_subtitle(curr: _StrokeSignature, anchor: _StrokeSignature) -> bool:
    if curr.digest == anchor.digest:
        return True
    if curr.has_strokes != anchor.has_strokes:
        return False
    if not curr.has_strokes:
        if np.ptp(curr.thumb) != 0.0 or np.ptp(anchor.thumb) != 0.0:
            return True
        return float(np.abs(curr.thumb - anchor.thumb).max()) < 2.0
    if not all(_primary_lane_agrees(c, a) for c, a in zip(curr.primary, anchor.primary)):
        return False
    for c, a in zip(curr.auxiliary, anchor.auxiliary):
        added = c.occupied & ~a.occupied
        removed = a.occupied & ~c.occupied
        if (len(added) >= 3 and np.any(added[:-2] & added[1:-1] & added[2:])) or (
            len(removed) >= 3 and np.any(removed[:-2] & removed[1:-1] & removed[2:])
        ):
            return False
    return True


@dataclass(frozen=True)
class _VisualCandidate:
    index: int
    rgb: bytes
    sharpness: float
    interior: bool = False

    @property
    def rank(self) -> tuple[bool, float, int]:
        return self.interior, self.sharpness, -self.index


@dataclass
class _VisualSegment:
    frames: list[tuple[int, int]]
    anchor_sig: _StrokeSignature
    anchor_rgb: bytes
    start_pts: int
    last_pts: int
    candidates: list[_VisualCandidate] = field(default_factory=list)
    eligible_count: int = 0
    last_eligible: _VisualCandidate | None = None
    last_has_predecessor: bool = False

    def extend(self, index: int, pts: int, rgb: bytes, sig: _StrokeSignature, *, representative: bool = True) -> None:
        self.frames.append((index, pts))
        self.last_pts = pts
        if not representative:
            self.last_eligible = None
            self.last_has_predecessor = False
            return
        if self.eligible_count >= 2 and self.last_eligible is not None and self.last_has_predecessor:
            self._rank_candidate(replace(self.last_eligible, interior=True))
        self.last_has_predecessor = self.last_eligible is not None
        self.last_eligible = _VisualCandidate(index, rgb, sig.sharpness)
        self.eligible_count += 1
        self._rank_candidate(self.last_eligible)

    def _rank_candidate(self, current: _VisualCandidate) -> None:
        for i, candidate in enumerate(self.candidates):
            if candidate.rgb == current.rgb:
                if candidate.rank >= current.rank:
                    return
                self.candidates.pop(i)
                break
        self.candidates.append(current)
        self.candidates.sort(key=lambda candidate: candidate.rank, reverse=True)
        del self.candidates[2:]


def hardsub_language(language: str | None, platform: str | None, title: str | None) -> str | None:
    if language:
        return language
    text = title or ""
    kana_count = len(_KANA.findall(text))
    if kana_count >= 2 and (kana_count >= 3 or not _SIMP_ONLY.search(text)):
        return "ja"
    if len(_HANGUL.findall(text)) >= 2:
        return "ko"
    if len(_CYRILLIC.findall(text)) >= 3:
        return "ru"
    has_cjk = _CJK.search(text) is not None
    if has_cjk and len(_TRAD_ONLY.findall(text)) >= 2 and not _SIMP_ONLY.search(text):
        return "zh-Hant"
    chinese_platform = (platform or "").lower() in {"bilibili", "douyin"}
    # IGNORECASE would also match plain i against the Turkish dotless ı.
    if not chinese_platform and not has_cjk and len(_LATIN_DIACRITICS.findall(text.lower())) >= 2:
        return "latin"
    if chinese_platform or has_cjk:
        return "zh-Hans"
    return None


def _horizontal_overlap(a: _Row, b: _Row) -> float:
    return (min(a.x + a.w, b.x + b.w) - max(a.x, b.x)) / min(a.w, b.w)


def _box_iou(a: _Row, b: _Row) -> float:
    w = max(0.0, min(a.x + a.w, b.x + b.w) - max(a.x, b.x))
    h = max(0.0, min(a.y + a.h, b.y + b.h) - max(a.y, b.y))
    intersection = w * h
    union = a.w * a.h + b.w * b.h - intersection
    return intersection / union if union > 0 else 0.0


_CJK_JOIN = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u31f0-\u31ff\u3400-\u9fff，。！？、：；（）《》“”‘’]")


def _join_row_text(left: str, right: str) -> str:
    if left and right and _CJK_JOIN.match(left[-1]) and _CJK_JOIN.match(right[0]):
        return left + right
    return f"{left} {right}".strip()


def _is_edge_duplicate(wide: _Row, narrow: _Row, full: str, part: str) -> bool:
    height = min(wide.h, narrow.h)
    vertical_overlap = min(wide.y + wide.h, narrow.y + narrow.h) - max(wide.y, narrow.y)
    if (abs(wide.y + wide.h / 2 - narrow.y - narrow.h / 2) >= 0.45 * height
            or vertical_overlap < 0.80 * height or _horizontal_overlap(wide, narrow) < 0.55):
        return False
    if part == full:
        return _box_iou(wide, narrow) >= 0.85
    if wide.w == narrow.w or not 0 < len(part) < len(full):
        return False
    center = narrow.x + narrow.w / 2
    reach = min(1.0, len(part) / len(full) + 0.04) * wide.w
    return (full.startswith(part) and wide.x <= center <= wide.x + reach
            or full.endswith(part) and wide.x + wide.w - reach <= center <= wide.x + wide.w)


def _merge_same_baseline(rows: list[_Row], *, max_gap: float) -> tuple[_Row, ...]:
    texts = [normalize_text(row.text) for row in rows]
    suppressed = set()
    for i, j in combinations(range(len(rows)), 2):
        wide, narrow = (i, j) if rows[i].w >= rows[j].w else (j, i)
        if _is_edge_duplicate(rows[wide], rows[narrow], texts[wide], texts[narrow]):
            suppressed.add(narrow)

    survivors = (row for i, row in enumerate(rows) if i not in suppressed)
    ordered: list[_Row] = []
    for row in sorted(survivors, key=lambda item: (item.y + item.h / 2, item.x)):
        if ordered:
            prev = ordered[-1]
            if (abs(row.y + row.h / 2 - prev.y - prev.h / 2) < min(row.h, prev.h) * 0.45
                    and _horizontal_overlap(prev, row) < 0.55
                    and max(row.x, prev.x) - min(row.x + row.w, prev.x + prev.w) < max_gap):
                left, top = min(prev.x, row.x), min(prev.y, row.y)
                first, second = sorted((prev, row), key=lambda item: item.x)
                ordered[-1] = _Row(_join_row_text(first.text, second.text), left, top,
                                   max(prev.x + prev.w, row.x + row.w) - left,
                                   max(prev.y + prev.h, row.y + row.h) - top)
                continue
        ordered.append(row)
    return tuple(ordered)


def _rows(boxes: list[dict[str, Any]]) -> tuple[_Row, ...]:
    rows: list[_Row] = []
    for box in boxes:
        text = normalize_text(box["text"])
        x, y, w, h = box["bbox_norm"]
        if text and min(w, h) > 0:
            rows.append(_Row(text, x, y, w, h))
    # Some recognizers return separate boxes for words on the same row.
    return _merge_same_baseline(rows, max_gap=0.035)


def _probe_pairs(duration_ms: int) -> list[tuple[int, int]]:
    start, end = round(duration_ms * 0.06), round(duration_ms * 0.92)
    if end - start < 1200:
        return []
    count = min(12, max(2, (end - start) // 1600))
    pairs = [(round(start + (end - start - 800) * i / (count - 1)),
              round(start + (end - start - 800) * i / (count - 1)) + 800) for i in range(count)]
    return list(dict.fromkeys(pairs))


def _bands(rows: tuple[_Row, ...]) -> Iterable[tuple[_Row, ...]]:
    rows = tuple(r for r in rows if 0.012 <= r.h <= 0.14 and r.w >= 0.055)
    for i, row in enumerate(rows):
        yield (row,)
        for below in rows[i + 1:]:
            gap = below.y - row.y - row.h
            if gap > max(row.h, below.h) * 0.75:
                break
            if (gap >= -min(row.h, below.h) * 0.2
                    and _horizontal_overlap(row, below) >= 0.55
                    and 0.45 <= below.h / row.h <= 2.2):
                yield (row, below)


def _band_distance(a: tuple[_Row, ...], b: tuple[_Row, ...]) -> float:
    if len(a) != len(b):
        return math.inf
    distances = []
    for left, right in zip(a, b):
        if _horizontal_overlap(left, right) < 0.45 or not 0.55 <= left.h / right.h <= 1.8:
            return math.inf
        distance = abs(left.y + left.h / 2 - right.y - right.h / 2)
        if distance > max(0.012, min(left.h, right.h) * 0.5):
            return math.inf
        distances.append(distance)
    return sum(distances)


def _text_key(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum() or ch in "'’")


def _meaningful_change(a: str, b: str) -> bool:
    a, b = _text_key(a), _text_key(b)
    if not a or not b or a == b:
        return False
    if max(len(a), len(b)) <= 2:
        return not (set(a) & set(b))
    if min(len(a), len(b)) <= 2:
        return not (abs(len(a) - len(b)) <= 1 and (a in b or b in a))
    if len(a) == len(b) <= 4 and sum(x != y for x, y in zip(a, b)) == 1:
        return False
    return SequenceMatcher(None, a, b, autojunk=False).ratio() < 0.78


def _pair_matches(
    anchor: tuple[_Row, ...], pairs: list[tuple[int, int]], candidates: dict[int, list[tuple[_Row, ...]]],
) -> list[dict[int, tuple[_Row, ...]]]:
    windows = []
    for pair in sorted(pairs):
        found = {}
        for pts in pair:
            distance, best = min(
                ((_band_distance(anchor, band), band) for band in candidates.get(pts, [])),
                key=lambda item: item[0], default=(math.inf, ()),
            )
            if math.isfinite(distance):
                found[pts] = best
        if found:
            windows.append(found)
    return windows


def _band_change(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    return any(_meaningful_change(left, right) for left, right in zip(a, b))


def _text_clusters(texts: list[tuple[str, ...]]) -> list[int]:
    representatives: list[tuple[str, ...]] = []
    counts: list[int] = []
    for text in texts:
        for i, representative in enumerate(representatives):
            if not _band_change(representative, text):
                counts[i] += 1
                break
        else:
            representatives.append(text)
            counts.append(1)
    return counts


def _diversity(texts: list[str]) -> float:
    clusters = _text_clusters([(text,) for text in texts if _text_key(text)])
    # Empty readings provide no evidence of a change.
    return (sum(clusters) - max(clusters)) / len(texts) if clusters else 0.0


@dataclass(frozen=True)
class _BandEvidence:
    line_geometry: tuple[tuple[float, float, float, float], ...]
    med_h: float
    y_mad: float
    h_mad: float
    isolation: float
    table_fraction: float
    min_diversity: float
    non_digit_diversity: float
    distinct_texts: int
    pair_transitions: int
    cross_transitions: int

    def structurally_valid(self) -> bool:
        return (self.y_mad <= max(0.014, self.med_h * 0.40)
                and self.h_mad <= max(0.008, self.med_h * 0.35)
                and self.table_fraction < 0.50)


def _band_evidence(
    windows: list[dict[int, tuple[_Row, ...]]], frames: dict[int, tuple[_Row, ...]],
    extra_neighbors: dict[int, tuple[_Row, ...]] | None = None,
) -> _BandEvidence:
    matches = {pts: band for window in windows for pts, band in window.items()}
    geometry = []
    min_diversity = non_digit_diversity = 1.0
    for line in zip(*matches.values()):
        centers = [row.y + row.h / 2 for row in line]
        center, height = median(centers), median(row.h for row in line)
        geometry.append((center, height, median(abs(y - center) for y in centers),
                         median(abs(row.h - height) for row in line)))
        min_diversity = min(min_diversity, _diversity([row.text for row in line]))
        letters = ["".join(ch for ch in row.text if ch.isalpha()) for row in line]
        non_digit_diversity = min(non_digit_diversity, _diversity(letters))

    med_h = median(row.h for band in matches.values() for row in band)
    isolated = tables = 0
    extra_neighbors = extra_neighbors or {}
    for pts, band in matches.items():
        top, bottom = band[0].y, max(row.y + row.h for row in band)
        band_left, band_right = min(row.x for row in band), max(row.x + row.w for row in band)
        neighbors = [(other, max(top - other.y - other.h, other.y - bottom, 0.0))
                     for other in (*frames[pts], *extra_neighbors.get(pts, ())) if other not in band]
        isolated += all(gap > 0.6 * med_h for _, gap in neighbors)
        tables += sum(0.65 * med_h <= other.h <= 1.55 * med_h and gap <= 3.2 * med_h
                      and min(band_right, other.x + other.w) > max(band_left, other.x)
                      for other, gap in neighbors) >= 2

    texts = {pts: tuple(row.text for row in band) for pts, band in matches.items()}
    ordered = sorted(windows, key=min)
    pair_transitions = sum(len(window) == 2 and _band_change(*(texts[pts] for pts in window))
                           for window in ordered)
    cross_transitions = 0
    for previous, current in zip(ordered, ordered[1:]):
        start = min(current)
        end = max((pts for pts in previous if pts < start), default=None)
        if end is not None and _band_change(texts[end], texts[start]):
            cross_transitions += 1
    return _BandEvidence(
        tuple(geometry), med_h, max(line[2] for line in geometry), max(line[3] for line in geometry),
        isolated / len(matches), tables / len(matches), min_diversity, non_digit_diversity,
        len(_text_clusters(list(texts.values()))), pair_transitions, cross_transitions,
    )


def _select_band(
    pairs: list[tuple[int, int]], frames: dict[int, tuple[_Row, ...]], *, short: bool,
    extra_neighbors: dict[int, tuple[_Row, ...]] | None = None, duration_ms: int | None = None,
) -> tuple[SubtitleBandModel | None, dict[str, Any]]:
    held = pairs[1::3]
    train = [pair for pair in pairs if pair not in held]
    dense_fraction = sum(len(rows) >= 5 for rows in frames.values()) / max(1, len(frames))
    diagnostics: dict[str, Any] = {"windows": len(pairs), "held_out_windows": len(held),
                                   "dense_fraction": round(dense_fraction, 3)}
    candidates = {pts: list(_bands(rows)) for pts, rows in frames.items()}
    train_times = {pts for pair in train for pts in pair}
    ranked = []
    for pts in sorted(train_times):
        for anchor in candidates.get(pts, []):
            middle = sum(row.y + row.h / 2 for row in anchor) / len(anchor)
            center = sum(abs(row.x + row.w / 2 - 0.5) for row in anchor) / len(anchor)
            if middle < 0.40 or center > 0.30:
                continue
            matches = _pair_matches(anchor, train, candidates)
            if len(matches) < (1 if short else 2):
                continue
            evidence = _band_evidence(matches, frames, extra_neighbors)
            score = (len(matches) + evidence.pair_transitions * 2 + evidence.min_diversity
                     + middle - center * 2 + (len(anchor) - 1) * 0.8 + evidence.isolation)
            ranked.append((evidence.structurally_valid(), evidence.non_digit_diversity > 0,
                           score, anchor, matches))
    if not ranked:
        return None, diagnostics
    # Choose from training data first. A weak held-out result cannot promote
    # another hypothesis that happened to match the validation examples.
    _, _, score, winner, matches = max(ranked, key=lambda item: item[:3])
    held_matches = _pair_matches(winner, held, candidates)
    all_matches = sorted(matches + held_matches, key=min)
    evidence = _band_evidence(all_matches, frames, extra_neighbors)
    held_windows = len(held_matches)
    diagnostics.update(
        matched_windows=len(all_matches), transitions=evidence.pair_transitions,
        held_out_matches=held_windows, rows=len(winner), distinct_texts=evidence.distinct_texts,
        cross_transitions=evidence.cross_transitions, pair_transitions=evidence.pair_transitions,
        y_mad=evidence.y_mad, h_mad=evidence.h_mad, table_fraction=evidence.table_fraction,
        non_digit_diversity=evidence.non_digit_diversity, isolation=evidence.isolation,
    )
    minimum = 2 if short else 3
    if (held_windows < (1 if len(held) == 1 else 2)
            or len(all_matches) < minimum or evidence.distinct_texts < minimum
            or (evidence.pair_transitions < 1 and evidence.cross_transitions < (1 if short else 3))
            or evidence.min_diversity < 0.18 or evidence.non_digit_diversity < 0.15
            or not evidence.structurally_valid()):
        return None, diagnostics
    for _, _, other_score, other, other_matches in ranked:
        if other_score < score * 0.74 or abs(other[0].y - winner[0].y) < max(winner[0].h * 3, 0.11):
            continue
        other_held = _pair_matches(other, held, candidates)
        if not other_held:
            continue
        competing = _band_evidence(sorted(other_matches + other_held, key=min), frames, extra_neighbors)
        if (competing.distinct_texts >= 2 and competing.non_digit_diversity >= 0.15
                and competing.structurally_valid()):
            diagnostics["competing_band"] = True
            return None, diagnostics
    flat = [row for window in all_matches for band in window.values() for row in band]
    left, right = min(row.x for row in flat), max(row.x + row.w for row in flat)
    top = min(row.y for row in flat)
    bottom = max(row.y + row.h for row in flat)
    # Leave room for lines longer than those seen in the sparse probes.
    centered = abs((left + right) / 2 - 0.5) < 0.18
    if centered:
        left, right = min(left, 0.02), max(right, 0.98)
    else:
        left = max(0.0, min(left - 0.12, 0.04))
        right = min(1.0, max(right + 0.12, 0.96))
    if bottom - top > 0.25:
        return None, diagnostics
    lines = tuple(
        SubtitleLineSpec(
            center, height, min(max(0.035, height * 0.95), max(0.015, height * 0.65, y_mad * 2.5)),
            height * 0.50, height * 1.95, left, right,
        )
        for center, height, y_mad, _ in evidence.line_geometry
    )
    roi = (left, top, right - left, bottom - top)
    model = SubtitleBandModel(lines, roi, centered, evidence.y_mad, evidence.h_mad)
    probe_span = max(map(max, pairs)) - min(map(min, pairs))
    overlays = _track_static_overlays(
        pairs, frames, model, duration_ms if duration_ms is not None else probe_span, winning_matches=all_matches,
    )
    return replace(model, static_overlays=overlays), diagnostics


def _probe_rec_filter(x: float, y: float, w: float, h: float) -> bool:
    return 0.011 <= h <= 0.15 and y + h / 2 >= 0.35


def probe_hardsub_band(
    video_path: str | Path, *, duration_ms: int | None = None, language: str | None = None,
    platform: str | None = None, title: str | None = None, home: Path | None = None,
    check_cancel: Callable[[], None] | None = None, scratch_dir: Path | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    requested = hardsub_language(language, platform, title)

    def result(status: str, model: SubtitleBandModel | None = None, **diagnostics: Any) -> dict[str, Any]:
        return {"status": status, "roi": model.roi if model else None, "model": model, "effective_language": effective,
                "diagnostics": {"engine": engine, "seconds": time.monotonic() - started, **diagnostics}}

    lite_language = lite_ocr.lite_ocr_language(requested)
    use_lite = (
        lite_language is not None and lite_ocr.lite_ocr_runtime_available()
        and lite_ocr.ensure_lite_ocr_models(home, language=requested, check_cancel=check_cancel) is not None
    )
    if use_lite:
        effective = lite_language
        engine = "lite_ocr"
    else:
        info = os_ocr.os_ocr_info(check_cancel=check_cancel)
        engine = info.get("engine")
        effective = None
        if not os_ocr.os_ocr_supports_language(requested, info=info):
            return result("language_unavailable" if info["available"] or lite_language is None else "unavailable")
        if not requested or requested.lower() == "auto":
            effective = info.get("language")
    try:
        video = media.probe(video_path, home=home, check_cancel=check_cancel)
    except Video2AgentError as exc:
        if exc.code == "E_CANCELED":
            raise
        return result("read_failed")
    except OSError:
        return result("read_failed")
    duration_ms = video["duration_ms"] if duration_ms is None else duration_ms
    pairs = _probe_pairs(duration_ms)
    if len(pairs) < 2:
        return result("inconclusive", windows=len(pairs))
    times = sorted({pts for pair in pairs for pts in pair})
    frames = {}
    layout_neighbors: dict[int, tuple[_Row, ...]] = {}
    frame_width, frame_format = (960, "jpg") if use_lite else (None, "png")

    def read_lite(paths: list[Path]) -> list[list[dict[str, Any]]] | None:
        return lite_ocr.lite_ocr_images(
            paths, home=home, language=requested, max_height=720, max_side=640, crop_y_min=0.32,
            check_cancel=check_cancel, allow_download=False, rec_filter=_probe_rec_filter, keep_unrecognized=True,
        )

    with tempfile.TemporaryDirectory(prefix="v2a-sub-probe-", dir=scratch_dir) as directory:
        for offset in range(0, len(times), 8):
            if check_cancel:
                check_cancel()
            batch = times[offset:offset + 8]
            if len(batch) == 1:
                batch = times[offset - 1:offset + 1]
            try:
                paths = media.extract_frames_batch(video_path, batch, directory, width=frame_width, fmt=frame_format,
                                                  home=home, check_cancel=check_cancel,
                                                  video_stream_index=video.get("video_stream_index"))
            except Video2AgentError as exc:
                if exc.code == "E_CANCELED":
                    raise
                continue
            except OSError:
                continue
            if use_lite:
                batch_items = [(pts, path) for pts, path in paths.items() if pts not in frames]
                try:
                    try:
                        batch_results = read_lite([path for _, path in batch_items])
                    except (OSError, OcrFailed):
                        batch_results = []
                        for _, path in batch_items:
                            try:
                                single = read_lite([path])
                            except (OSError, OcrFailed):
                                batch_results.append(None)
                                continue
                            if single is None:
                                return result("unavailable")
                            batch_results.append(single[0])
                    if batch_results is None:
                        return result("unavailable")
                    for (pts, _), lines in zip(batch_items, batch_results):
                        if lines is None:
                            continue
                        frames[pts] = _rows([item for item in lines if not item.get("unrecognized")])
                        layout_neighbors[pts] = tuple(
                            _Row("", *item["bbox_norm"]) for item in lines if item.get("unrecognized")
                        )
                finally:
                    for path in paths.values():
                        path.unlink(missing_ok=True)
                continue
            for pts, path in paths.items():
                if pts in frames:
                    continue
                try:
                    lines = os_ocr.os_ocr_image(path, language=requested, check_cancel=check_cancel)
                except os_ocr.OcrLanguageUnavailable:
                    return result("language_unavailable")
                except (OSError, OcrFailed):
                    continue
                finally:
                    path.unlink(missing_ok=True)
                effective = getattr(lines, "effective_language", None) or effective
                frames[pts] = _rows(lines)
    if len(frames) < math.ceil(len(times) * 0.75):
        return result("read_failed", samples_ok=len(frames), samples_total=len(times))
    model, diagnostics = _select_band(
        pairs, frames, short=duration_ms < 20_000, extra_neighbors=layout_neighbors, duration_ms=duration_ms,
    )
    return result("accepted" if model else "inconclusive", model, **diagnostics,
                  samples_ok=len(frames), samples_total=len(times))


def _short(text: str) -> bool:
    cjk_count = len(_CJK.findall(text))
    words = _WORDS.findall(_CJK.sub(" ", text))
    return len(words) <= 2 and cjk_count <= 4


def _jitter(left: tuple[str, ...], seen: tuple[str, ...]) -> bool:
    if len(left) != len(seen):
        return False
    for a, b in zip(left, seen):
        if a == b:
            continue
        if _short(a) or _short(b) or _PROTECTED.findall(a.casefold()) != _PROTECTED.findall(b.casefold()):
            return False
        if SequenceMatcher(None, a, b, autojunk=False).ratio() < 0.88:
            return False
    return True


def _single_frame_sub_flicker(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if len(a) != len(b):
        return False
    changed = [(left, right) for left, right in zip(a, b) if left != right]
    if len(changed) != 1:
        return False
    left, right = changed[0]
    if len(left) != len(right):
        return False
    differences = [i for i, (x, y) in enumerate(zip(left, right)) if x != y]
    if len(differences) != 1:
        return False
    k = differences[0]
    if not any(ch.isalnum() for i, ch in enumerate(left) if i != k):
        return False
    left_words = [word for word in _PROTECTED.findall(left.casefold()) if not word[0].isdigit()]
    right_words = [word for word in _PROTECTED.findall(right.casefold()) if not word[0].isdigit()]
    if left_words != right_words:
        return False
    left_digit, right_digit = left[k].isdigit(), right[k].isdigit()
    if left_digit and right_digit:
        return False
    if not (left_digit or right_digit):
        return True
    numeric = left if left_digit else right
    return numeric[k - 1:k].isdigit() or numeric[k + 1:k + 2].isdigit()


def _cue_compare_key(rows: tuple[str, ...]) -> tuple[str, ...]:
    def strip_thousands_commas(match: re.Match[str]) -> str:
        token = match.group()
        return token.replace(",", "") if _THOUSANDS_TOKEN.fullmatch(token) else token

    return tuple(_NUMERIC_TOKEN.sub(strip_thousands_commas, _HAN_ADJACENT_SPACE.sub("", row)) for row in rows)


@dataclass
class _Run:
    first: int
    last: int
    text: tuple[str, ...]
    rows: tuple[_Row, ...] | None
    key: tuple[str, ...]
    surfaces: dict[tuple[str, ...], tuple[int, int, tuple[_Row, ...] | None]]
    trailing_orig_count: int = 1

    def add_surface(
        self, text: tuple[str, ...], index: int, rows: tuple[_Row, ...] | None, *, count: int = 1,
    ) -> None:
        old_count, first_index, first_rows = self.surfaces.get(text, (0, index, rows))
        self.surfaces[text] = (old_count + count, first_index, first_rows)

    def choose_surface(self) -> None:
        if len(self.surfaces) == 1:
            return

        def rank(text: tuple[str, ...]) -> tuple[int, int, int]:
            count, index, _ = self.surfaces[text]
            removable_spaces = sum(len(row) - len(_HAN_ADJACENT_SPACE.sub("", row)) for row in text)
            return -count, removable_spaces, index

        self.text = min(self.surfaces, key=rank)
        self.rows = self.surfaces[self.text][2]

    def merge_matching(self, following: _Run) -> None:
        self.last = following.last
        self.trailing_orig_count = following.trailing_orig_count
        for text, (count, index, rows) in following.surfaces.items():
            self.add_surface(text, index, rows, count=count)
        self.choose_surface()


def _prefix_growth(a: _Run, b: _Run) -> bool:
    if len(a.text) != len(b.text) or a.text == b.text:
        return False
    if a.rows is not None and b.rows is not None:
        if any(abs(x.y + x.h / 2 - y.y - y.h / 2) > max(x.h, y.h) * 0.65
               or _horizontal_overlap(x, y) < 0.55 for x, y in zip(a.rows, b.rows)):
            return False
    return all(
        new.startswith(old) and _PROTECTED.findall(old.casefold()) == _PROTECTED.findall(new.casefold())
        for old, new in zip(a.text, b.text)
    )


def reconstruct_cues(
    samples: Iterable[tuple[int, tuple[_Row, ...] | Iterable[str] | None]], *, duration_ms: int,
) -> list[dict[str, Any]]:
    """Build cues from timestamped rows; empty rows or a failed read break a cue."""
    points = []
    runs: list[_Run] = []
    for pts, raw in samples:
        values = tuple(raw or ())
        rows = values if values and isinstance(values[0], _Row) else None
        text = tuple(filter(None, (normalize_text(row.text if isinstance(row, _Row) else row) for row in values)))
        index = len(points)
        points.append(pts)
        if not text:
            continue
        key = _cue_compare_key(text)
        if (runs and runs[-1].last == index - 1 and pts - points[index - 1] <= _GAP_MS
                and runs[-1].key == key):
            runs[-1].last = index
            runs[-1].trailing_orig_count += 1
            runs[-1].add_surface(text, index, rows)
        else:
            runs.append(_Run(index, index, text, rows, key, {text: (1, index, rows)}))
    for run in runs:
        run.choose_surface()

    def adjacent(a: _Run, b: _Run) -> bool:
        return a.last + 1 == b.first and points[b.first] - points[a.last] <= _GAP_MS

    def flank_support(edge: int, step: int, limit: int) -> int:
        # The limit confines support to the original run next to the flicker.
        count = 1
        while count < limit and abs(points[edge + step] - points[edge]) <= 375:
            count += 1
            edge += step
        return count

    def bounds(run: _Run) -> tuple[int, int]:
        start, end = points[run.first], points[run.last]
        if run.first and start - points[run.first - 1] <= _GAP_MS:
            start = (points[run.first - 1] + start) // 2
        if run.last + 1 < len(points) and points[run.last + 1] - end <= _GAP_MS:
            end = (end + points[run.last + 1]) // 2
        elif run.last + 1 == len(points) and duration_ms - end <= _GAP_MS:
            end = duration_ms
        return start, end

    def edge_clip(longer: _Run, shorter: _Run) -> bool:
        if len(longer.text) != len(shorter.text) or longer.text == shorter.text:
            return False
        return all(
            len(part) >= 2 and len(full) > len(part) and (full.startswith(part) or full.endswith(part))
            and len(full) - len(part) <= max(3, len(full) // 2)
            and _PROTECTED.findall(full.casefold()) == _PROTECTED.findall(part.casefold())
            for full, part in zip(longer.text, shorter.text)
        )

    clean: list[_Run] = []
    i = 0
    while i < len(runs):
        run = runs[i]
        run_start, run_end = bounds(run)
        if clean and i + 1 < len(runs):
            prev, following = clean[-1], runs[i + 1]
            if prev.key == following.key and adjacent(prev, run) and adjacent(run, following):
                jitter = (run.first == run.last or run_end - run_start <= 750) and _jitter(prev.text, run.text)
                flicker = (run.first == run.last
                           and 0 < points[run.first] - points[prev.last] <= 375
                           and 0 < points[following.first] - points[run.last] <= 375
                           and _single_frame_sub_flicker(prev.text, run.text)
                           and flank_support(prev.last, -1, prev.trailing_orig_count)
                           + flank_support(following.first, 1, following.trailing_orig_count) >= 4)
                if jitter or flicker:
                    prev.merge_matching(following)
                    i += 2
                    continue
        clean.append(run)
        i += 1
    without_fades: list[_Run] = []
    for i, run in enumerate(clean):
        start, end = bounds(run)
        if run.first == run.last and end - start <= 400:
            prev = without_fades[-1] if without_fades else None
            following = clean[i + 1] if i + 1 < len(clean) else None
            if (prev and prev.first < prev.last and adjacent(prev, run)
                    and _jitter(prev.text, run.text)):
                prev.last = run.last
                continue
            if (following and following.first < following.last and adjacent(run, following)
                    and _jitter(following.text, run.text)):
                following.first = run.first
                continue
        if end - start <= 750:
            prev = without_fades[-1] if without_fades else None
            following = clean[i + 1] if i + 1 < len(clean) else None
            run_frames = run.last - run.first + 1
            if (prev and prev.last - prev.first + 1 > run_frames and adjacent(prev, run)
                    and edge_clip(prev, run)):
                prev.last = run.last
                continue
            if (following and following.last - following.first + 1 > run_frames and adjacent(run, following)
                    and edge_clip(following, run)):
                following.first = run.first
                continue
        without_fades.append(run)

    merged: list[_Run] = []
    for run in without_fades:
        if merged and adjacent(merged[-1], run):
            prev = merged[-1]
            if prev.key == run.key:
                prev.merge_matching(run)
                continue
            if points[run.first] - points[prev.first] <= _GAP_MS and _prefix_growth(prev, run):
                run.first = prev.first
                merged[-1] = run
                continue
        merged.append(run)

    segments = []
    for run in merged:
        start, end = bounds(run)
        start = max(0, start)
        end = min(duration_ms, max(start + 1, end))
        if end > start:
            segments.append({"start_ms": start, "end_ms": end, "text": " / ".join(run.text)})
    return segments


class _BudgetExhausted(Exception):
    pass


_NOISE_PUNCT = re.compile(r"[^\w\s\u3000-\u303f\u3040-\u30ff\u31f0-\u31ff\u3400-\u9fff，。！？、：；（）《》“”‘’,.!?¡¿;:()\-/%'’]")
_EDGE_NOISE = re.compile(r"^(?:[_\-—~·•.,/\\|《》<>^`\"'&]+\s*)+|(?:\s*[_\-—~·•/\\|<>^`&]+)+$")


def _clean_ocr_text(text: str) -> str:
    cleaned = _EDGE_NOISE.sub("", normalize_text(text)).strip()
    if not cleaned:
        return ""
    valid = len(_CJK.findall(cleaned)) + sum(ch.isalnum() for ch in cleaned if not _CJK.match(ch))
    noise = len(_NOISE_PUNCT.findall(cleaned))
    if valid == 0 or (noise >= 2 and noise >= valid):
        return ""
    return cleaned


def _prepare_crop(rgb: bytes, width: int, height: int, *, mode: str, max_dim: int | None = None) -> tuple[Image.Image | None, int, int]:
    """Upscale short subtitle crops and add padding so OS OCR does not clip edge glyphs."""
    im = Image.frombytes("RGB", (width, height), rgb)
    pad = 24
    scale = 2 if height < 140 and (max_dim is None or max(width, height) * 2 + pad * 2 <= max_dim) else 1
    if scale > 1:
        im = im.resize((width * scale, height * scale), Image.Resampling.LANCZOS)
    if mode == "bright_bw":
        arr = np.asarray(im, dtype=np.uint8)
        mx = arr.max(axis=2)
        sat = mx - arr.min(axis=2)
        mask = ((mx >= 205) & (sat <= 85)) | (
            (arr[:, :, 0] >= 205) & (arr[:, :, 1] >= 185) & (arr[:, :, 2] <= 125)
        )
        ratio = float(mask.mean())
        if ratio < 0.002 or ratio > 0.45:
            return None, scale, pad
        bw = np.where(mask, 0, 255).astype(np.uint8)
        return ImageOps.expand(Image.fromarray(bw, mode="L").convert("RGB"), border=pad, fill=(255, 255, 255)), scale, pad
    return ImageOps.expand(im, border=pad, fill=(0, 0, 0)), scale, pad


def _ocr_readability_score(rows: tuple[_Row, ...]) -> float:
    text = " ".join(r.text for r in rows).strip()
    if not text:
        return 0.0
    valid = len(_CJK.findall(text)) + sum(ch.isalnum() for ch in text if not _CJK.match(ch))
    noise = len(_NOISE_PUNCT.findall(text))
    # Reward clean CJK/alphanumeric characters and penalize stray punctuation/symbol soup.
    return float(valid) - 3.0 * float(noise)


def _matches_line_model(row: _Row, model: SubtitleBandModel) -> bool:
    if model.centered and row.w < 0.03 and abs(row.x + row.w / 2 - 0.5) > 0.40:
        return False
    return any(
        abs(row.y + row.h / 2 - line.center_y) <= line.y_tol
        and line.h_min <= row.h <= line.h_max
        and row.x < line.x_max and row.x + row.w > line.x_min
        for line in model.lines
    )


def _track_static_overlays(
    pairs: list[tuple[int, int]], frames: dict[int, tuple[_Row, ...]], model: SubtitleBandModel, span_ms: int,
    *, winning_matches: list[dict[int, tuple[_Row, ...]]] | None = None,
) -> tuple[_StaticOverlay, ...]:
    # A timestamp shared by probe pairs can support only one window.
    window_by_pts: dict[int, int] = {}
    for window, pair in enumerate(sorted(pairs)):
        for pts in pair:
            window_by_pts.setdefault(pts, window)
    if winning_matches is None:
        winning_rows = {pts: tuple(row for row in rows if _matches_line_model(row, model))
                        for pts, rows in frames.items()}
    else:
        winning_rows = {pts: band for window in winning_matches for pts, band in window.items()}

    tracks: dict[str, list[tuple[_Row, dict[int, list[_Row]]]]] = {}
    for pts in sorted(window_by_pts):
        for row in frames.get(pts, ()):
            text = normalize_text(row.text)
            if not text:
                continue
            matching = tracks.setdefault(text, [])
            for representative, sightings in matching:
                if _box_iou(row, representative) >= 0.80:
                    break
            else:
                sightings = {}
                matching.append((row, sightings))
            sightings.setdefault(pts, []).append(row)

    overlays = []
    for text, matching in tracks.items():
        for representative, sightings in matching:
            if len({window_by_pts[pts] for pts in sightings}) < 4:
                continue
            if max(sightings) - min(sightings) < 0.30 * span_ms:
                continue
            same_y = _matches_line_model(representative, model)
            readings = []
            disjoint_windows = set()
            sides: set[str | None] = set()
            for pts, observed in sightings.items():
                band = winning_rows.get(pts, ())
                witnesses = [row for row in _ordered_rows(band)
                             if not any(_box_iou(row, candidate) >= 0.80 for candidate in observed)]
                if same_y and len(witnesses) != len(band):
                    break
                witnesses = [row for row in witnesses if normalize_text(row.text)]
                if not witnesses:
                    continue
                readings.append(tuple(normalize_text(row.text) for row in witnesses))
                if all(_horizontal_overlap(witness, row) <= 0 for witness in witnesses for row in observed):
                    disjoint_windows.add(window_by_pts[pts])
                    if same_y:
                        left = min(witness.x for witness in witnesses)
                        right = max(witness.x + witness.w for witness in witnesses)
                        if all(row.x + row.w <= left for row in observed):
                            sides.add("left")
                        elif all(row.x >= right for row in observed):
                            sides.add("right")
                        else:
                            sides.add(None)
            else:
                one_side = len(sides) == 1 and None not in sides
                if len(disjoint_windows) >= 2 and (not same_y or one_side) and len(_text_clusters(readings)) >= 3:
                    overlays.append(_StaticOverlay(text, representative, same_y_sidebar=same_y))
    return tuple(overlays)


def _make_scan_rec_filter(
    band_model: SubtitleBandModel | None, left: int, top: int, crop_w: int, crop_h: int, width: int, height: int,
) -> Callable[[float, float, float, float], bool] | None:
    if band_model is None or not band_model.lines:
        return None
    lines = band_model.lines
    bounds = tuple(
        (line.h_min * 0.85, line.h_max * 1.15,
         max(line.y_tol * 1.25, 2.4 * line.height) if len(lines) == 1 else line.y_tol * 1.25,
         line.center_y, line.x_min, line.x_max)
        for line in lines
    )

    def keep(rx: float, ry: float, rw: float, rh: float) -> bool:
        fx, fy = (left + rx * crop_w) / width, (top + ry * crop_h) / height
        fw, fh = rw * crop_w / width, rh * crop_h / height
        cy = fy + fh / 2
        return any(h_min <= fh <= h_max and abs(cy - center) <= tol and fx < x_max and fx + fw > x_min
                   for h_min, h_max, tol, center, x_min, x_max in bounds)

    return keep


def _make_scan_crop_cache(
    model: SubtitleBandModel | None, left: int, top: int, crop_w: int, crop_h: int, width: int, height: int,
) -> lite_ocr.CropCache | None:
    if model is None or not model.static_overlays:
        return None
    bands = [(line.center_y - line.y_tol, line.center_y + line.y_tol) for line in model.lines]

    def candidate(x: float, y: float, w: float, h: float) -> tuple[int, str, bool] | None:
        row = _Row("", (left + x * crop_w) / width, (top + y * crop_h) / height,
                   w * crop_w / width, h * crop_h / height)
        matches = [(i, overlay) for i, overlay in enumerate(model.static_overlays) if _box_iou(row, overlay.box) >= 0.75]
        if len(matches) != 1:
            return None
        (index, overlay), = matches
        if (not overlay.same_y_sidebar
                and (_matches_line_model(row, model) or _matches_line_model(overlay.box, model))):
            return None
        touches_old_band = any(row.y <= bottom and row.y + row.h >= upper for upper, bottom in bands)
        return index, overlay.text, not touches_old_band

    return lite_ocr.CropCache(candidate)


def _scan_roi_for_model(
    model: SubtitleBandModel | None, roi: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    if model is None or len(model.lines) != 1:
        return roi
    x, y, width, height = roi
    line_height = model.lines[0].height
    max_height = min(0.30, max(height, 3.7 * line_height))
    margin = min(1.35 * line_height, (max_height - height) / 2)
    if margin == 0:
        return roi
    top = max(0.0, y - margin)
    bottom = min(1.0, y + height + margin)
    return x, top, width, bottom - top


def _ordered_rows(rows: Iterable[_Row]) -> tuple[_Row, ...]:
    return tuple(sorted(rows, key=lambda row: (row.y, row.x)))


def _subtitle_stack_candidates(rows: tuple[_Row, ...], model: SubtitleBandModel) -> tuple[_Row, ...]:
    spec = model.lines[0]
    h = spec.height
    candidates = [
        row for row in rows
        if 0.65 * h <= row.h <= 1.45 * h
        and row.x < spec.x_max and row.x + row.w > spec.x_min
        and not (model.centered and row.w < 0.03 and abs(row.x + row.w / 2 - 0.5) > 0.40)
    ]
    return _ordered_rows(_merge_same_baseline(candidates, max_gap=0.14))


def _rows_stacked(a: _Row, b: _Row, h: float) -> bool:
    return -0.25 * h <= b.y - (a.y + a.h) <= 0.85 * h and 0.68 <= a.h / b.h <= 1.47


def _has_dense_paragraph_stack(
    rows: tuple[_Row, ...], model: SubtitleBandModel, *, cand_lines: tuple[_Row, ...] | None = None,
) -> bool:
    if len(model.lines) != 1:
        return False
    if cand_lines is None:
        cand_lines = _subtitle_stack_candidates(rows, model)
    spec = model.lines[0]
    h = spec.height
    nearby = [row for row in cand_lines if abs(row.y + row.h / 2 - spec.center_y) <= 2.2 * h]
    return any(
        any(_rows_stacked(above, middle, h) for above in nearby[:i])
        and any(_rows_stacked(middle, below, h) for below in nearby[i + 1:])
        for i, middle in enumerate(nearby[1:-1], start=1)
    )


def _select_subtitle_rows(rows: tuple[_Row, ...], model: SubtitleBandModel) -> tuple[_Row, ...]:
    return _select_subtitle_read(rows, model).rows


def _select_primary_anchor(
    p_lines: tuple[_Row, ...], spec: SubtitleLineSpec, *, centered: bool,
) -> tuple[_Row, list[_Row]]:
    if len(p_lines) == 1:
        return p_lines[0], [p_lines[0]]

    h = spec.height
    height_scale = max(h, 0.01)
    anchor = min(p_lines, key=lambda row: (
        abs(row.y + row.h / 2 - spec.center_y) / height_scale + abs(row.h - h) / height_scale
        + (abs(row.x + row.w / 2 - 0.5) if centered else 0.0)
    ))
    anchor_center_y = anchor.y + anchor.h / 2
    centered_anchor = centered and abs(anchor.x + anchor.w / 2 - 0.5) <= 0.20 and anchor.w >= 0.12
    partners = [anchor]
    for other in p_lines:
        if other is anchor:
            continue
        gap = max(other.x - (anchor.x + anchor.w), anchor.x - (other.x + other.w))
        far_edge = centered_anchor and abs(other.x + other.w / 2 - 0.5) > 0.25 and other.w < 0.12 and gap > 0.14
        if (abs(other.y + other.h / 2 - anchor_center_y) < 0.45 * min(other.h, anchor.h)
                and 0.68 <= other.h / anchor.h <= 1.47 and not far_edge):
            partners.append(other)
    return anchor, partners


def _select_subtitle_read(rows: tuple[_Row, ...], model: SubtitleBandModel) -> _ScanRead:
    cand_lines = _subtitle_stack_candidates(rows, model) if len(model.lines) == 1 else ()
    # A stack of three nearby lines can be a paragraph or a code block.
    dense_stack = _has_dense_paragraph_stack(rows, model, cand_lines=cand_lines)
    primary, wrap_rows = [], []
    for row in rows:
        matches_model = _matches_line_model(row, model)
        if model.static_overlays:
            text = normalize_text(row.text)
            if any(overlay.text == text and (not matches_model or overlay.same_y_sidebar)
                   and _box_iou(row, overlay.box) >= 0.65 for overlay in model.static_overlays):
                continue
        wrap_rows.append(row)
        if matches_model:
            primary.append(row)

    if len(model.lines) != 1:
        return _ScanRead(_ordered_rows(primary))
    if dense_stack and not primary:
        return _ScanRead((), dense_stack=True)

    spec = model.lines[0]
    h = spec.height
    if not dense_stack and len(wrap_rows) != len(rows):
        cand_lines = _subtitle_stack_candidates(tuple(wrap_rows), model)

    def _is_adjacent_wrap(a: _Row, b: _Row) -> bool:
        return _rows_stacked(a, b, h) and (
            _horizontal_overlap(a, b) >= 0.45
            or (model.centered and min(a.w, b.w) >= 0.06
                and abs(a.x + a.w / 2 - 0.5) <= 0.20 and abs(b.x + b.w / 2 - 0.5) <= 0.20)
        )

    def wrap_neighbor(anchor: _Row, other: _Row) -> bool:
        return ((other.y < anchor.y and _is_adjacent_wrap(other, anchor))
                or (other.y > anchor.y and _is_adjacent_wrap(anchor, other)))

    if primary:
        p_lines = _ordered_rows(_merge_same_baseline(primary, max_gap=0.14))
        anchor, partners = _select_primary_anchor(p_lines, spec, centered=model.centered)
        if dense_stack:
            return _ScanRead(_ordered_rows(partners), dense_stack=True)

        stacked = [other for other in p_lines if other not in partners and wrap_neighbor(anchor, other)]
        if stacked:
            partners.append(min(stacked, key=lambda row: abs(row.y - anchor.y)))
        if len(partners) >= 2:
            return _ScanRead(_ordered_rows(partners))

        neighbors = [other for other in cand_lines if wrap_neighbor(anchor, other)]
        if neighbors:
            other = min(neighbors, key=lambda row: abs(row.y - anchor.y))
            return _ScanRead(_ordered_rows((anchor, other)))
        return _ScanRead((anchor,))

    for top, bottom in zip(cand_lines, cand_lines[1:]):
        mid = (top.y + bottom.y + bottom.h) / 2
        if abs(mid - spec.center_y) <= max(0.025, 0.75 * h) and _is_adjacent_wrap(top, bottom):
            return _ScanRead((top, bottom))
    return _ScanRead()


class _StopProducer(Exception):
    pass


def extract_hardsub_transcript(
    video_path: str | Path, *, duration_ms: int | None = None, language: str | None = None,
    platform: str | None = None, title: str | None = None, fps: float = 4.0,
    max_duration_sec: float | None = MAX_DURATION_SEC, budget_sec: float | None = None,
    roi: tuple[float, float, float, float] | None = None, probe_result: dict[str, Any] | None = None,
    home: Path | None = None, check_cancel: Callable[[], None] | None = None,
    progress: Callable[[int, int], None] | None = None, scratch_dir: Path | None = None,
    scan_lock: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, Any]:
    """Return a transcript only after the candidate band and the full scan pass."""
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("Invalid frame sampling rate.")
    started = time.monotonic()
    scan_start = None
    failed_streak = 0
    metrics: dict[str, Any] = {
        "algorithm_version": "hardsub_ocr_v2", "engine": None, "effective_language": None,
        "fps": fps, "roi": roi, "probe_seconds": 0.0, "scan_seconds": 0.0,
        "samples_total": 0, "samples_ok": 0, "cache_hits": 0, "max_failed_streak": 0,
        "ocr_calls": 0, "visual_segments": 0, "visual_skips": 0,
    }

    def result(status: str, segments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if scan_start is not None:
            metrics["scan_seconds"] = round(time.monotonic() - scan_start, 3)
        return {"status": status, "segments": segments or [], "metrics": metrics}

    def check() -> None:
        if check_cancel:
            check_cancel()
        if budget_sec is not None and time.monotonic() - started >= budget_sec:
            raise _BudgetExhausted

    requested = hardsub_language(language, platform, title)
    band_model = probe_result.get("model") if probe_result is not None else None
    if requested is None and probe_result is not None:
        requested = probe_result.get("effective_language")
    try:
        check()
        if duration_ms is not None and max_duration_sec is not None and duration_ms > max_duration_sec * 1000:
            return result("budget_exhausted")
        video = media.probe(video_path, home=home, check_cancel=check)
        duration_ms = video["duration_ms"] if duration_ms is None else duration_ms
        if duration_ms <= 0:
            return result("inconclusive")
        if max_duration_sec is not None and duration_ms > max_duration_sec * 1000:
            return result("budget_exhausted")
        if roi is None:
            band = probe_result if probe_result is not None else probe_hardsub_band(
                video_path, duration_ms=duration_ms, language=requested, home=home,
                check_cancel=check, scratch_dir=scratch_dir,
            )
            diagnostics = band["diagnostics"]
            metrics.update(probe_seconds=round(diagnostics.get("seconds", 0), 3),
                           probe=diagnostics, engine=diagnostics.get("engine"),
                           effective_language=band["effective_language"])
            if band["status"] != "accepted":
                return result(band["status"])
            roi = band["roi"]
            band_model = band.get("model")
        lite_available = lite_ocr.lite_ocr_runtime_available()
        lite_language = lite_ocr.lite_ocr_language(requested)
        use_lite = (
            lite_available and lite_language is not None
            and lite_ocr.ensure_lite_ocr_models(home, language=requested, check_cancel=check) is not None
        )
        max_dim = None
        if use_lite:
            metrics.update(engine="lite_ocr", effective_language=lite_language, preprocess_mode="lite_ocr_rgb")
        else:
            info = os_ocr.os_ocr_info(check_cancel=check)
            metrics.update(engine=info.get("engine"), effective_language=None)
            if not info["available"]:
                return result("language_unavailable" if lite_language is None else "unavailable")
            if not os_ocr.os_ocr_supports_language(requested, info=info):
                return result("language_unavailable")
            max_dim = info.get("max_dimension")
        metrics["roi"] = roi
        scan_roi = _scan_roi_for_model(band_model, roi)
        left, top, crop_w, crop_h, width, height = media._display_crop(video, scan_roi)
        expected = max(1, round(duration_ms * fps / 1000))
        packets: queue.Queue[tuple[int, int, bytes, int, int] | Exception | None] = queue.Queue(maxsize=32)
        stop = threading.Event()

        def producer_check() -> None:
            if stop.is_set():
                raise _StopProducer
            check()

        def put(packet: tuple[int, int, bytes, int, int] | Exception | None) -> None:
            while not stop.is_set():
                try:
                    packets.put(packet, timeout=0.1)
                    return
                except queue.Full:
                    continue

        def produce() -> None:
            try:
                with closing(media.iter_cropped_frames(
                    video_path, roi=scan_roi, fps=fps, home=home, check_cancel=producer_check,
                )) as frames:
                    for frame in frames:
                        put(frame)
                        producer_check()
            except _StopProducer:
                return
            except Exception as exc:
                put(exc)
            finally:
                put(None)

        scan_start = time.monotonic()
        samples: list[tuple[int, tuple[_Row, ...] | None]] = []
        cache: dict[bytes, _ScanRead] = {}
        non_empty_segments = dense_scan_segments = 0
        x, y, w, h = roi
        x_min, x_max = x * width, (x + w) * width
        y_min, y_max = (y - 0.01) * height, (y + h + 0.01) * height
        lite_height = 64
        if band_model is not None:
            if len(band_model.lines) == 1:
                eff_lines = max(1.0, scan_roi[3] / max(0.02, band_model.lines[0].height))
                lite_height = max(128, min(192, round(eff_lines * 56)))
            elif band_model.lines:
                lite_height = max(128, min(256, 64 * len(band_model.lines)))
        chosen_mode = metrics.get("preprocess_mode")
        mode_scores = {"padded": 0.0, "bright_bw": 0.0}
        max_failed_frames = max(6, round(fps * 4))
        lite_batch: list[_VisualSegment] = []
        scan_rec_filter = _make_scan_rec_filter(band_model, left, top, crop_w, crop_h, width, height) if use_lite else None
        crop_cache = _make_scan_crop_cache(band_model, left, top, crop_w, crop_h, width, height) if use_lite else None

        def ocr_crop(frame_idx: int, raw: bytes, mode: str, directory: str) -> _ScanRead:
            check()
            prepared, scale, pad = _prepare_crop(raw, crop_w, crop_h, mode=mode, max_dim=max_dim)
            if prepared is None:
                return _ScanRead()
            pw, ph = prepared.size
            scratch = Path(directory) / f"sample-{frame_idx:07d}-{mode}.png"
            try:
                prepared.save(scratch, compress_level=1)
                metrics["ocr_calls"] += 1
                lines = os_ocr.os_ocr_image(scratch, language=requested, check_cancel=check)
                metrics["effective_language"] = (
                    getattr(lines, "effective_language", None) or metrics["effective_language"]
                )
            finally:
                scratch.unlink(missing_ok=True)
            return select_rows(lines, pw, ph, scale, pad)

        def select_rows(lines: list[dict[str, Any]], pw: int, ph: int, scale: float, pad: int) -> _ScanRead:
            frame_rows = []
            for row in _rows(lines):
                px = left + (row.x * pw - pad) / scale
                py = top + (row.y * ph - pad) / scale
                box_w, box_h = row.w * pw / scale, row.h * ph / scale
                selected = row
                if band_model is not None:
                    selected = _Row(row.text, px / width, py / height, box_w / width, box_h / height)
                elif not (x_min <= px + box_w / 2 <= x_max and y_min <= py + box_h / 2 <= y_max):
                    continue
                cleaned = _clean_ocr_text(selected.text)
                if cleaned:
                    frame_rows.append(_Row(cleaned, selected.x, selected.y, selected.w, selected.h))
            if band_model is not None:
                read = _select_subtitle_read(tuple(frame_rows), band_model)
                return _ScanRead(_merge_same_baseline(read.rows, max_gap=0.14), read.dense_stack)
            return _ScanRead(_merge_same_baseline(frame_rows, max_gap=0.14))

        def read_candidate(
            candidate: _VisualCandidate, directory: str, *, calibrate: bool,
        ) -> tuple[_ScanRead, bool]:
            index, rgb = candidate.index, candidate.rgb
            digest = hashlib.sha256(rgb).digest()
            if digest in cache:
                return cache[digest], True

            if calibrate:
                padded = ocr_crop(index, rgb, "padded", directory)
                bright = ocr_crop(index, rgb, "bright_bw", directory)
                padded_score = _ocr_readability_score(padded.rows)
                bright_score = _ocr_readability_score(bright.rows)
                if padded_score > 0 or bright_score > 0:
                    mode_scores["padded"] += padded_score
                    mode_scores["bright_bw"] += bright_score
                rows = bright if bright_score > padded_score + 1.0 else padded
            else:
                rows = ocr_crop(index, rgb, chosen_mode or "padded", directory)
            cache[digest] = rows
            return rows, False

        def evaluate_segment(seg: _VisualSegment, directory: str) -> str | None:
            nonlocal chosen_mode
            check()
            metrics["visual_segments"] += 1
            calibrate = chosen_mode is None
            try:
                read, cached = read_candidate(seg.candidates[0], directory, calibrate=calibrate)
                if cached:
                    # Extensions already count their reuse. The segment's first frame does not.
                    metrics["cache_hits"] += 1
            except os_ocr.OcrLanguageUnavailable:
                return "language_unavailable"
            except (OSError, OcrFailed):
                read = None
            if read is not None and seg.anchor_sig.has_strokes and len(seg.candidates) > 1:
                score = _ocr_readability_score(read.rows)
                if score <= 1.0:
                    try:
                        verified, _ = read_candidate(seg.candidates[1], directory, calibrate=False)
                    except (OSError, OcrFailed):
                        verified = None
                    if verified is not None and _ocr_readability_score(verified.rows) > score:
                        read = verified

            if metrics["visual_segments"] == 4:
                chosen_mode = "bright_bw" if mode_scores["bright_bw"] > mode_scores["padded"] * 1.08 else "padded"
            return commit_segment(seg, read)

        def commit_segment(seg: _VisualSegment, read: _ScanRead | None) -> str | None:
            nonlocal failed_streak, non_empty_segments, dense_scan_segments
            rows = read.rows if read is not None else None
            if read is not None and read.rows:
                non_empty_segments += 1
                dense_scan_segments += read.dense_stack
            for _, pts in seg.frames:
                samples.append((pts, rows))
                metrics["samples_total"] = len(samples)
                if rows is None:
                    failed_streak += 1
                    metrics["max_failed_streak"] = max(failed_streak, metrics["max_failed_streak"])
                else:
                    metrics["samples_ok"] += 1
                    failed_streak = 0
                if progress:
                    progress(len(samples), max(expected, len(samples)))
            return "read_failed" if failed_streak > max_failed_frames else None

        def read_lite_candidates(candidates: list[tuple[bytes, bytes]]) -> None:
            uncached = {digest: rgb for digest, rgb in candidates if digest not in cache}
            if not uncached:
                return
            try:
                images = [Image.frombytes("RGB", (crop_w, crop_h), rgb) for rgb in uncached.values()]
                metrics["ocr_calls"] += len(images)
                batch = lite_ocr.lite_ocr_images(
                    images, home=home, language=requested, max_height=lite_height, max_side=768, check_cancel=check,
                    allow_download=False, rec_filter=scan_rec_filter, merge_close_boxes=band_model is not None,
                    crop_cache=crop_cache,
                )
                if batch is None:
                    raise OcrFailed("Unable to read text from the picture.")
                cache.update((digest, select_rows(lines, crop_w, crop_h, 1, 0))
                             for digest, lines in zip(uncached, batch))
            except (OSError, OcrFailed):
                if len(uncached) > 1:
                    for digest, rgb in uncached.items():
                        read_lite_candidates([(digest, rgb)])
                # Failed frames stay uncached so a later segment can retry them.

        def flush_lite_batch(segs: list[_VisualSegment]) -> str | None:
            check()
            primary_images = [seg.candidates[0].rgb for seg in segs]
            primary = [(hashlib.blake2b(rgb, digest_size=16).digest(), rgb) for rgb in primary_images]
            # Count reuse in segment order even though the OCR reads are prefetched.
            seen = {digest for digest, _ in primary if digest in cache}
            read_lite_candidates(primary)
            reads_by_segment = [cache.get(digest) for digest, _ in primary]
            retries: dict[int, tuple[bytes, bytes]] = {}
            for i, (seg, read) in enumerate(zip(segs, reads_by_segment)):
                if (read is not None and seg.anchor_sig.has_strokes and len(seg.candidates) > 1
                        and _ocr_readability_score(read.rows) <= 1.0):
                    rgb = seg.candidates[1].rgb
                    retries[i] = hashlib.blake2b(rgb, digest_size=16).digest(), rgb
            read_lite_candidates(list(retries.values()))

            for i, (seg, (digest, _), read) in enumerate(zip(segs, primary, reads_by_segment)):
                check()
                metrics["visual_segments"] += 1
                if digest in seen:
                    metrics["cache_hits"] += 1
                if read is not None:
                    seen.add(digest)
                if read is not None and i in retries:
                    retry_digest, _ = retries[i]
                    verified = cache.get(retry_digest)
                    if verified is not None:
                        seen.add(retry_digest)
                        if _ocr_readability_score(verified.rows) > _ocr_readability_score(read.rows):
                            read = verified
                if (status := commit_segment(seg, read)) is not None:
                    return status
            segs.clear()
            return None

        def finish_segment(seg: _VisualSegment, directory: str | None) -> str | None:
            if directory is not None:
                return evaluate_segment(seg, directory)
            lite_batch.append(seg)
            return flush_lite_batch(lite_batch) if len(lite_batch) >= _LITE_BATCH_SEGMENTS else None

        def start_segment(index: int, pts: int, rgb: bytes, sig: _StrokeSignature) -> _VisualSegment:
            seg = _VisualSegment([], sig, rgb, pts, pts)
            seg.extend(index, pts, rgb, sig)
            return seg

        def extend_segment(
            seg: _VisualSegment, index: int, pts: int, rgb: bytes, sig: _StrokeSignature,
            *, representative: bool = True,
        ) -> None:
            seg.extend(index, pts, rgb, sig, representative=representative)
            metric = "cache_hits" if sig.digest == seg.anchor_sig.digest and rgb == seg.anchor_rgb else "visual_skips"
            metrics[metric] += 1

        def within_segment(seg: _VisualSegment, pts: int) -> bool:
            limit = _SEGMENT_MS if seg.anchor_sig.has_strokes else _BLANK_SEGMENT_MS
            return pts - seg.last_pts <= _GAP_MS and pts - seg.start_pts < limit

        reader = threading.Thread(target=produce, daemon=True)
        with (
            scan_lock() if scan_lock else nullcontext(),
            (nullcontext() if use_lite else
             tempfile.TemporaryDirectory(prefix="v2a-sub-scan-", dir=scratch_dir)) as directory,
        ):
            reader.start()
            seg: _VisualSegment | None = None
            pending: tuple[int, int, bytes, _StrokeSignature] | None = None
            chaotic_streak = 0
            try:
                while True:
                    check()
                    try:
                        frame = packets.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if frame is None:
                        break
                    if isinstance(frame, Exception):
                        raise frame
                    index, pts, rgb, frame_w, frame_h = frame
                    if pts >= duration_ms:
                        break
                    if (frame_w, frame_h) != (crop_w, crop_h):
                        return result("read_failed")
                    sig = _stroke_signature(rgb, frame_w, frame_h, band_model=band_model,
                                            crop_top=top, display_height=height)
                    current = (index, pts, rgb, sig)
                    if seg is None:
                        seg = start_segment(*current)
                        continue
                    if pending is not None:
                        if within_segment(seg, pts):
                            if _visual_same_subtitle(sig, seg.anchor_sig):
                                extend_segment(seg, *pending, representative=False)
                                extend_segment(seg, *current)
                                pending = None
                                chaotic_streak = 0
                                continue
                            if _visual_same_subtitle(sig, pending[3]):
                                if (status := finish_segment(seg, directory)) is not None:
                                    return result(status)
                                seg = start_segment(*pending)
                                extend_segment(seg, *current)
                                pending = None
                                chaotic_streak = 0
                                continue
                            if sig.has_strokes == pending[3].has_strokes == seg.anchor_sig.has_strokes:
                                chaotic_streak += 1
                                # Keep checking the newest pair during throttling so agreement ends it immediately.
                                if (chaotic_streak >= 4 and pending[1] - seg.start_pts < 1000
                                        and len(seg.frames) < 4):
                                    extend_segment(seg, *pending, representative=False)
                                    pending = current
                                    continue
                            else:
                                chaotic_streak = 0
                        else:
                            chaotic_streak = 0
                        if (status := finish_segment(seg, directory)) is not None:
                            return result(status)
                        seg = start_segment(*pending)
                        pending = None
                    if within_segment(seg, pts) and (seg.anchor_sig.has_strokes or not sig.has_strokes):
                        if _visual_same_subtitle(sig, seg.anchor_sig):
                            extend_segment(seg, *current)
                            chaotic_streak = 0
                        else:
                            pending = current
                    else:
                        if (status := finish_segment(seg, directory)) is not None:
                            return result(status)
                        seg = start_segment(*current)
                        chaotic_streak = 0
                if seg is not None and (status := finish_segment(seg, directory)) is not None:
                    return result(status)
                if pending is not None and (status := finish_segment(start_segment(*pending), directory)) is not None:
                    return result(status)
                if lite_batch and (status := flush_lite_batch(lite_batch)) is not None:
                    return result(status)
            finally:
                stop.set()
                reader.join()
        metrics["preprocess_mode"] = chosen_mode or "padded"
        metrics["samples_expected"] = expected
        metrics.update(dense_scan_segments=dense_scan_segments,
                       dense_scan_fraction=round(dense_scan_segments / max(1, non_empty_segments), 3))
        if (not samples or metrics["samples_ok"] * 100 < len(samples) * 95
                or len(samples) + 1 < expected):
            return result("read_failed")
        if non_empty_segments >= 3 and dense_scan_segments * 100 >= non_empty_segments * 45:
            return result("inconclusive")
        segments = reconstruct_cues(samples, duration_ms=duration_ms)
        previous = None
        transitions = []
        for cue in segments:
            if (previous and cue["start_ms"] - previous["end_ms"] <= _GAP_MS
                    and _meaningful_change(previous["text"], cue["text"])):
                transitions.append(cue["start_ms"])
            previous = cue
        periods = {min(3, pts * 4 // duration_ms) for pts in transitions}
        span = transitions[-1] - transitions[0] if transitions else 0
        if duration_ms >= 60_000:
            min_transitions = max(3, math.ceil(duration_ms / 30_000))
        else:
            min_transitions = 2 if duration_ms < 20_000 else 3
        valid_chars = sum(
            len(_CJK.findall(cue["text"])) + sum(ch.isalnum() for ch in cue["text"] if not _CJK.match(ch))
            for cue in segments
        )
        metrics.update(transitions=len(transitions), transition_periods=len(periods), transition_span_ms=span,
                       min_transitions=min_transitions, valid_chars=valid_chars)
        if (len(transitions) < min_transitions or len(periods) < 2 or span < duration_ms * 0.20
                or valid_chars < max(6, min_transitions * 2)):
            return result("inconclusive")
        return result("accepted", segments)
    except _BudgetExhausted:
        return result("budget_exhausted")
    except Video2AgentError as exc:
        if exc.code in {"E_CANCELED", "E_BUSY"}:
            raise
        return result("read_failed")
    except OSError:
        return result("read_failed")
