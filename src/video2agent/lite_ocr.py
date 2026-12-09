"""Lightweight detection and recognition with on-demand language packs."""

from __future__ import annotations

import hashlib
import importlib.util
import math
import os
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from functools import lru_cache, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from .config import default_home
from .errors import OcrFailed
from .text import normalize_text
from .util import Video2AgentError, try_file_lock

if TYPE_CHECKING:
    import numpy as np
    from PIL import Image


@dataclass(frozen=True)
class _ModelSpec:
    kind: str
    size: int
    sha256: str
    version: str = "PP-OCRv4"
    prefix: str = "ch"

    @property
    def filename(self) -> str:
        return f"{self.prefix}_{self.version}_{self.kind}_mobile.onnx"

    def urls(self) -> list[str]:
        model_path = f"/RapidAI/RapidOCR/resolve/v3.10.0/onnx/{self.version}/{self.kind}/{self.filename}"
        urls = ["https://www.modelscope.cn/models" + model_path]
        if self.version == "PP-OCRv5":
            mirror = os.environ.get("VIDEO2AGENT_LITE_OCR_MIRROR", "").rstrip("/")
            hf_mirror = os.environ.get("VIDEO2AGENT_HF_MIRROR", "").rstrip("/")
            if mirror:
                urls.append(mirror + "/models" + model_path)
            if hf_mirror:
                urls.append(hf_mirror + model_path)
            return list(dict.fromkeys(urls))

        override = (os.environ.get("VIDEO2AGENT_HF_MIRROR") or os.environ.get("HF_ENDPOINT") or "").rstrip("/")
        suffix = f"/SWHL/RapidOCR/resolve/main/PP-OCRv4/ch_PP-OCRv4_{self.kind}_infer.onnx"
        if override:
            urls.append(override + suffix)
        urls.extend(host + suffix for host in ("https://hf-mirror.com", "https://huggingface.co"))
        return list(dict.fromkeys(urls))


_DET = _ModelSpec("det", 4745517, "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9")
_REC = _ModelSpec("rec", 10857958, "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b")
_V4_DIR = "ppocr-v4-lite"
_V5_DIR = "ppocr-v5-lite"
_V5_DET = _ModelSpec("det", 4819576, "4d97c44a20d30a81aad087d6a396b08f786c4635742afc391f6621f5c6ae78ae",
                     version="PP-OCRv5")
_V5_REC = {
    "v5_cjk": _ModelSpec("rec", 16631306, "5825fc7ebf84ae7a412be049820b4d86d77620f204a041697b0494669b1742c5",
                         version="PP-OCRv5"),
    "v5_ko": _ModelSpec("rec", 13488748, "cd6e2ea50f6943ca7271eb8c56a877a5a90720b7047fe9c41a2e541a25773c9b",
                        version="PP-OCRv5", prefix="korean"),
    "v5_latin": _ModelSpec("rec", 7904513, "b20bd37c168a570f583afbc8cd7925603890efbcdc000a59e22c269d160b5f5a",
                           version="PP-OCRv5", prefix="latin"),
    "v5_cyrillic": _ModelSpec("rec", 8074092, "90f761b4bfcce0c8c561c0cb5c887b0971d3ec01c32164bdf7374a35b0982711",
                              version="PP-OCRv5", prefix="cyrillic"),
}
_LATIN_LANGS = {
    "fr", "de", "es", "pt", "it", "nl", "pl", "tr", "vi", "id", "ms", "ro", "cs", "sv", "da", "no",
    "nb", "nn", "fi", "hu", "sk", "hr", "sl", "ca", "eu", "gl", "tl", "fil", "latin",
}
_CYRILLIC_LANGS = {"ru", "uk", "be", "bg", "sr", "mk", "kk", "ky", "mn", "cyrillic"}
_DOWNLOAD_LOCK = threading.Lock()
_FAILURE_UNTIL: dict[tuple[Path, str], float] = {}
_FAILURE_COOLDOWN = 300
_ENGINE_LOCK = threading.Lock()
_Box = tuple[int, int, int, int]
_Bounds = tuple[float, float, float, float]
_Detection = TypeVar("_Detection")


def lite_ocr_runtime_available() -> bool:
    return importlib.util.find_spec("onnxruntime") is not None


def lite_ocr_language(requested: str | None) -> str | None:
    raw = (requested or "auto").strip().lower().replace("_", "-")
    if raw in {"", "auto", "zh", "zh-hans", "zh-cn", "zh-sg"}:
        return "zh-Hans"
    if raw in {"zh-hant", "zh-tw", "zh-hk", "zh-mo"} or raw.startswith("zh-hant-"):
        return "zh-Hant"
    family = raw.split("-", 1)[0]
    if family in {"en", "ja", "ko"} or family in _LATIN_LANGS or family in _CYRILLIC_LANGS:
        return family
    return None


def lite_ocr_supports_language(requested: str | None) -> bool:
    return lite_ocr_language(requested) is not None


def lite_ocr_pack(requested: str | None) -> tuple[str, _ModelSpec, _ModelSpec] | None:
    language = lite_ocr_language(requested)
    if language is None:
        return None
    if language in {"zh-Hans", "en"}:
        return _V4_DIR, _DET, _REC
    if language in {"zh-Hant", "ja"}:
        pack = "v5_cjk"
    elif language == "ko":
        pack = "v5_ko"
    elif language in _LATIN_LANGS:
        pack = "v5_latin"
    else:
        pack = "v5_cyrillic"
    return _V5_DIR, _V5_DET, _V5_REC[pack]


def _model_dir(home: Path | None, subdir: str) -> Path:
    return (Path(home) if home is not None else default_home()).expanduser() / "models" / "ocr" / subdir


def lite_ocr_model_dir(home: Path | None = None, *, language: str | None = None) -> Path:
    pack = lite_ocr_pack(language)
    return _model_dir(home, pack[0] if pack else _V4_DIR)


def _has_size(path: Path, size: int) -> bool:
    try:
        return path.is_file() and path.stat().st_size == size
    except OSError:
        return False


def lite_ocr_models_cached(home: Path | None = None, *, language: str | None = None) -> bool:
    pack = lite_ocr_pack(language)
    if pack is None:
        return False
    subdir, det, rec = pack
    root = _model_dir(home, subdir)
    return _has_size(root / det.filename, det.size) and _has_size(root / rec.filename, rec.size)


def _download_model(dest: Path, spec: _ModelSpec, check: Callable[[], None]) -> bool:
    import requests

    for url in spec.urls():
        check()
        part = None
        try:
            digest = hashlib.sha256()
            size = 0
            with requests.get(url, stream=True, timeout=(5, 15)) as response:
                check()
                response.raise_for_status()
                with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=dest.name + ".", suffix=".part",
                                                 delete=False) as out:
                    part = Path(out.name)
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        size += len(chunk)
                        if size > spec.size:
                            break
                        out.write(chunk)
                        digest.update(chunk)
                        check()
            check()
            if size == spec.size and digest.hexdigest() == spec.sha256:
                os.replace(part, dest)
                return True
        except (OSError, requests.RequestException):
            continue
        finally:
            if part is not None:
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
    return False


def ensure_lite_ocr_models(
    home: Path | None = None, *, language: str | None = None,
    check_cancel: Callable[[], None] | None = None, allow_download: bool = True,
) -> tuple[Path, Path] | None:
    pack = lite_ocr_pack(language)
    if pack is None:
        return None
    subdir, det, rec = pack
    root = _model_dir(home, subdir)
    paths = root / det.filename, root / rec.filename
    failure_key = root, rec.filename
    if lite_ocr_models_cached(home, language=language):
        return paths
    if not allow_download or os.environ.get("VIDEO2AGENT_LITE_OCR_OFFLINE") == "1":
        return None

    def check() -> None:
        if check_cancel:
            check_cancel()

    deadline = time.monotonic() + 60

    def wait_for_download() -> None:
        check()
        if time.monotonic() >= deadline:
            raise Video2AgentError("E_BUSY", "文字识别资源正在准备。", "请稍后重试。")

    check()
    while not _DOWNLOAD_LOCK.acquire(timeout=0.1):
        wait_for_download()
        if lite_ocr_models_cached(home, language=language):
            return paths
    try:
        check()
        if lite_ocr_models_cached(home, language=language):
            return paths
        if _FAILURE_UNTIL.get(failure_key, 0) > time.monotonic():
            return None
        try:
            while True:
                check()
                with try_file_lock(root / ".model-files.lock") as acquired:
                    if lite_ocr_models_cached(home, language=language):
                        return paths
                    if acquired:
                        for dest, spec in zip(paths, (det, rec)):
                            if not _has_size(dest, spec.size) and not _download_model(dest, spec, check):
                                break
                        else:
                            _FAILURE_UNTIL.pop(failure_key, None)
                            return paths
                        break
                wait_for_download()
                time.sleep(0.1)
        except OSError:
            pass
        _FAILURE_UNTIL[failure_key] = time.monotonic() + _FAILURE_COOLDOWN
        return None
    finally:
        _DOWNLOAD_LOCK.release()


def _connected_boxes(
    mask: np.ndarray, prob: np.ndarray, *, min_area: int = 12, box_thresh: float = 0.5,
) -> list[_Box]:
    return [box for box, _ in _connected_box_bounds(mask, prob, min_area=min_area, box_thresh=box_thresh)]


def _connected_box_bounds(
    mask: np.ndarray, prob: np.ndarray, *, min_area: int = 12, box_thresh: float = 0.5,
) -> list[tuple[_Box, _Box]]:
    import numpy as np

    h, w = mask.shape
    edges = np.diff(mask.astype(bool, copy=False), axis=1, prepend=False, append=False)
    ys, xs = np.nonzero(edges)
    rows, starts, ends = ys[::2], xs[::2], xs[1::2]
    if not len(rows):
        return []

    parents = list(range(len(rows)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    offsets = np.searchsorted(rows, np.arange(h + 1)).tolist()
    lefts, rights = starts.tolist(), ends.tolist()
    for y in range(1, h):
        previous, stop = offsets[y - 1], offsets[y]
        for run in range(stop, offsets[y + 1]):
            while previous < stop and rights[previous] < lefts[run]:
                previous += 1
            other = previous
            while other < stop and lefts[other] <= rights[run]:
                parents[find(run)] = find(other)
                other += 1

    labels = np.fromiter((find(i) for i in range(len(rows))), dtype=np.intp, count=len(rows))
    areas = np.bincount(labels, weights=ends - starts)
    prefix = np.pad(prob.cumsum(axis=1, dtype=np.float64), ((0, 0), (1, 0)))
    scores = np.bincount(labels, weights=prefix[rows, ends] - prefix[rows, starts])
    x0, y0 = np.full(len(areas), w), np.full(len(areas), h)
    x1, y1 = np.zeros(len(areas), dtype=int), np.zeros(len(areas), dtype=int)
    np.minimum.at(x0, labels, starts)
    np.minimum.at(y0, labels, rows)
    np.maximum.at(x1, labels, ends)
    np.maximum.at(y1, labels, rows + 1)
    widths, heights = x1 - x0, y1 - y0
    boxes = []
    eligible = (areas >= min_area) & (widths >= 4) & (heights >= 3) & (scores >= areas * box_thresh)
    for i in np.flatnonzero(eligible):
        bw, bh = widths[i], heights[i]
        dist = bw * bh * 1.6 / max(1.0, 2.0 * (bw + bh)) * 1.1
        expanded = (max(0, math.floor(x0[i] - dist)), max(0, math.floor(y0[i] - dist)),
                    min(w, math.ceil(x1[i] + dist)), min(h, math.ceil(y1[i] + dist)))
        raw = (int(x0[i]), int(y0[i]), int(x1[i]), int(y1[i]))
        boxes.append((expanded, raw))
    return sorted(boxes, key=lambda pair: (pair[0][1], pair[0][0]))


def _det_size(size: tuple[int, int], max_side: int) -> tuple[int, int]:
    limit = max(32, max_side // 32 * 32)
    scale = min(1.0, limit / max(size))
    w, h = size
    return max(32, round(w * scale / 32) * 32), max(32, round(h * scale / 32) * 32)


def _det_pixels(im: Image.Image, size: tuple[int, int]) -> np.ndarray:
    import numpy as np
    from PIL import Image

    resized = im.convert("RGB").resize(size, Image.Resampling.BILINEAR)
    pixels = np.asarray(resized, dtype=np.float32)[..., ::-1] / 255.0
    pixels -= np.array([0.485, 0.456, 0.406], dtype=np.float32)
    pixels /= np.array([0.229, 0.224, 0.225], dtype=np.float32)
    return pixels.transpose(2, 0, 1)


def _crop_bounds(box: _Box, size: tuple[int, int], source: tuple[int, int]) -> _Box:
    x0, y0, x1, y1 = box
    w, h = size
    sw, sh = source
    return (max(0, min(sw, math.floor(x0 * sw / w))), max(0, min(sh, math.floor(y0 * sh / h))),
            max(0, min(sw, math.ceil(x1 * sw / w))), max(0, min(sh, math.ceil(y1 * sh / h))))


def _union(a: _Box, b: _Box) -> _Box:
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


@dataclass(frozen=True)
class _CropBox:
    detector: _Box
    source: _Box
    raw: _Bounds | None


def _merge_close_crops(boxes: dict[int, _CropBox]) -> None:
    bounds = {i: box.raw or box.source for i, box in boxes.items()}
    nearest: dict[int, tuple[float, int | None]] = {}
    stacked = set()

    def record(i: int, j: int, distance: float) -> None:
        best, _ = nearest.get(i, (math.inf, None))
        if math.isclose(distance, best):
            nearest[i] = (best, None)
        elif distance < best:
            nearest[i] = (distance, j)

    ordered = sorted(bounds, key=lambda i: bounds[i][0] + bounds[i][2])
    for pos, i in enumerate(ordered):
        ax0, ay0, ax1, ay1 = bounds[i]
        for j in ordered[pos + 1:]:
            bx0, by0, bx1, by1 = bounds[j]
            ah, bh = ay1 - ay0, by1 - by0
            height = min(ah, bh)
            overlap = min(ay1, by1) - max(ay0, by0)
            center_diff = abs((ay0 + ay1) - (by0 + by1)) / 2
            if center_diff > 0.20 * height:
                # A vertically offset box with overlapping support makes the local row ambiguous.
                if overlap > 0 and min(ax1, bx1) - max(ax0, bx0) >= 0.5 * min(ax1 - ax0, bx1 - bx0):
                    stacked.update((i, j))
                continue
            if height < 0.80 * max(ah, bh) or overlap < 0.80 * height:
                continue
            gap = bx0 - ax1
            max_overlap = 0.15 if boxes[i].raw is not None and boxes[j].raw is not None else 0.35
            if not -max_overlap * height <= gap <= 0.50 * height:
                continue
            x0, y0, x1, y1 = _union(boxes[i].source, boxes[j].source)
            if math.ceil(48 * (x1 - x0) / max(1, y1 - y0)) <= 1280:
                record(i, j, abs(gap))
                record(j, i, abs(gap))

    for i, (_, j) in nearest.items():
        if j is None or i >= j or nearest[j][1] != i or i in stacked or j in stacked:
            continue
        a, b = boxes[i], boxes[j]
        boxes[i] = _CropBox(_union(a.detector, b.detector), _union(a.source, b.source), None)
        del boxes[j]


@dataclass(frozen=True)
class _CropTemplate:
    size: tuple[int, int]
    digest: bytes
    thumbnail: np.ndarray | None
    result: tuple[str, float]


class CropCache:
    """Reuse verified recognition results for caller-designated static crops."""

    def __init__(self, candidate: Callable[[float, float, float, float], tuple[int, str] | tuple[int, str, bool] | None]):
        self._candidate = candidate
        self._templates: dict[tuple[int, str], deque[_CropTemplate]] = {}
        self.stats = {"eligible": 0, "exact_hits": 0, "drift_hits": 0, "misses": 0, "admissions": 0}

    def recognize_batch(
        self, crops: list[Image.Image], boxes: list[tuple[float, float, float, float]], *,
        recognize: Callable[[list[Image.Image]], list[tuple[str, float]]], min_score: float,
    ) -> list[tuple[str, float]]:
        import numpy as np
        from PIL import Image

        pending: dict[tuple[int, str], deque[tuple[int, bool]]] = {}
        batch = []
        for i, box in enumerate(boxes):
            candidate = self._candidate(*box)
            if candidate is None:
                batch.append(i)
            else:
                index, text = candidate[:2]
                allow_drift = candidate[2] if len(candidate) == 3 else True
                pending.setdefault((index, text), deque()).append((i, allow_drift))
                self.stats["eligible"] += 1

        results = [("", 0.0)] * len(crops)
        while batch or any(pending.values()):
            misses = {}
            for candidate, indices in pending.items():
                templates = self._templates.setdefault(candidate, deque(maxlen=4))
                while indices:
                    i, allow_drift = indices.popleft()
                    crop = crops[i].convert("RGB") if crops[i].mode != "RGB" else crops[i]
                    digest = hashlib.blake2b(crop.tobytes(), digest_size=16).digest()
                    eligible = [t for t in templates if t.result[1] >= min_score]
                    exact = next((t for t in eligible if t.size == crop.size and t.digest == digest), None)
                    if exact is not None:
                        results[i] = exact.result
                        self.stats["exact_hits"] += 1
                        continue

                    thumbnail = drift = None
                    if allow_drift:
                        thumbnail = np.asarray(crop.resize((16, 8), Image.Resampling.BILINEAR))
                        for template in eligible:
                            if template.thumbnail is None or any(abs(a - b) > 4 for a, b in zip(crop.size, template.size)):
                                continue
                            diff = np.abs(thumbnail.astype(np.int16) - template.thumbnail)
                            if diff.mean() <= 4.0 and diff.max() <= 24 and np.percentile(diff, 95) <= 10:
                                drift = template
                                break
                    if drift is not None:
                        results[i] = drift.result
                        self.stats["drift_hits"] += 1
                        continue

                    batch.append(i)
                    misses[i] = (candidate, digest, thumbnail)
                    self.stats["misses"] += 1
                    # Only a real recognition can verify a template for later crops.
                    break
            if batch:
                batch.sort()
                for i, result in zip(batch, recognize([crops[i] for i in batch])):
                    results[i] = result
                    if i in misses:
                        candidate, digest, thumbnail = misses[i]
                        text, score = result
                        if score >= min_score and normalize_text(text) == candidate[1]:
                            self._templates[candidate].append(_CropTemplate(crops[i].size, digest, thumbnail, result))
                            self.stats["admissions"] += 1
                batch.clear()
        return results


class LitePaddleOCR:
    def __init__(
        self, det_path: Path, rec_path: Path, *, threads: int | None = None, workers: int | None = None,
    ):
        import onnxruntime as ort

        cpu = max(1, os.cpu_count() or 2)
        if threads is not None:
            intra, default_workers = threads, 1
        elif cpu >= 4:
            intra, default_workers = 1, min(6, cpu)
        else:
            intra, default_workers = cpu, 1
        self._workers = max(1, workers) if workers is not None else default_workers

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = intra
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self.det = ort.InferenceSession(str(det_path), opts, providers=["CPUExecutionProvider"])
        self.rec = ort.InferenceSession(str(rec_path), opts, providers=["CPUExecutionProvider"])
        self._det_input = self.det.get_inputs()[0].name
        self._rec_input = self.rec.get_inputs()[0].name
        raw_chars = self.rec.get_modelmeta().custom_metadata_map["character"].splitlines()
        self.vocab = ["blank", *raw_chars, " "]

    def detect(
        self, im: Image.Image, *, max_side: int = 640, thresh: float = 0.3, box_thresh: float = 0.5,
    ) -> list[tuple[int, int, int, int]]:
        return [box for box, _ in self._detect_with_raw(im, max_side=max_side, thresh=thresh, box_thresh=box_thresh)]

    def _detect_with_raw(
        self, im: Image.Image, *, max_side: int = 640, thresh: float = 0.3, box_thresh: float = 0.5,
    ) -> list[tuple[_Box, _Bounds]]:
        import numpy as np

        tensor = np.ascontiguousarray(_det_pixels(im, _det_size(im.size, max_side))[None])
        prob = self.det.run(None, {self._det_input: tensor})[0][0, 0]
        ph, pw = prob.shape
        w, h = im.size
        return [(_crop_bounds(box, (pw, ph), im.size), (x0 * w / pw, y0 * h / ph, x1 * w / pw, y1 * h / ph))
                for box, (x0, y0, x1, y1) in _connected_box_bounds(prob >= thresh, prob, box_thresh=box_thresh)]

    def detect_batch(
        self, images: list[Image.Image], *, max_side: int = 640, thresh: float = 0.3, box_thresh: float = 0.5,
    ) -> list[list[tuple[int, int, int, int]]]:
        detect = partial(self.detect, max_side=max_side, thresh=thresh, box_thresh=box_thresh)
        return self._run_detection(images, detect)

    _default_detect = detect
    _default_detect_batch = detect_batch

    def _run_detection(
        self, images: list[Image.Image], detect: Callable[[Image.Image], _Detection],
    ) -> list[_Detection]:
        workers = getattr(self, "_workers", 1)
        if len(images) <= 1 or "detect" in self.__dict__ or workers <= 1:
            return [detect(im) for im in images]
        with ThreadPoolExecutor(max_workers=min(workers, len(images))) as executor:
            return list(executor.map(detect, images))

    def _recognize_one(self, crop: Image.Image) -> tuple[str, float]:
        import numpy as np
        from PIL import Image

        width = min(1280, max(8, math.ceil(crop.width * 48 / crop.height)))
        resized = crop.convert("RGB").resize((width, 48), Image.Resampling.BILINEAR)
        bgr = np.asarray(resized, dtype=np.float32)[..., ::-1]
        pixels = (bgr.transpose(2, 0, 1) / 255.0 - 0.5) / 0.5
        batch = np.ascontiguousarray(pixels[None])
        probs = self.rec.run(None, {self._rec_input: batch})[0][0]
        tokens = probs.argmax(axis=1)
        distinct = np.diff(tokens, prepend=-1) != 0
        positions = np.flatnonzero(distinct & (tokens != 0))
        if not len(positions):
            return "", 0.0
        chars = tokens[positions]
        return "".join(self.vocab[c] for c in chars), float(probs[positions, chars].mean())

    def recognize_batch(self, crops: list[Image.Image]) -> list[tuple[str, float]]:
        if not crops:
            return []
        workers = getattr(self, "_workers", 1)
        if workers > 1 and len(crops) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(crops))) as executor:
                return list(executor.map(self._recognize_one, crops))

        import numpy as np
        from PIL import Image

        widths = [min(1280, max(8, math.ceil(crop.width * 48 / crop.height))) for crop in crops]
        order = sorted(range(len(crops)), key=widths.__getitem__)
        results = [("", 0.0)] * len(crops)
        batch_size = 8
        for offset in range(0, len(order), batch_size):
            batch_indices = order[offset:offset + batch_size]
            batch = np.zeros((len(batch_indices), 3, 48, widths[batch_indices[-1]]), dtype=np.float32)
            for i, idx in enumerate(batch_indices):
                width = widths[idx]
                resized = crops[idx].convert("RGB").resize((width, 48), Image.Resampling.BILINEAR)
                bgr = np.asarray(resized, dtype=np.float32)[..., ::-1]
                batch[i, :, :, :width] = (bgr.transpose(2, 0, 1) / 255.0 - 0.5) / 0.5
            probs = self.rec.run(None, {self._rec_input: batch})[0]
            indices = probs.argmax(axis=2)
            distinct = np.diff(indices, axis=1, prepend=-1) != 0
            for i, idx in enumerate(batch_indices):
                tokens = indices[i]
                positions = np.flatnonzero(distinct[i] & (tokens != 0))
                if len(positions):
                    chars = tokens[positions]
                    results[idx] = ("".join(self.vocab[c] for c in chars), float(probs[i, positions, chars].mean()))
        return results

    def read(
        self, im: Image.Image, *, max_height: int | None = None, max_side: int = 640, min_score: float = 0.45,
        crop_y_min: float = 0.0, rec_filter: Callable[[float, float, float, float], bool] | None = None,
        keep_unrecognized: bool = False, merge_close_boxes: bool = False,
    ) -> list[dict[str, Any]]:
        return self.read_batch(
            [im], max_height=max_height, max_side=max_side, min_score=min_score, crop_y_min=crop_y_min,
            rec_filter=rec_filter, keep_unrecognized=keep_unrecognized, merge_close_boxes=merge_close_boxes,
        )[0]

    def read_batch(
        self, images: list[Image.Image], *, max_height: int | None = None, max_side: int = 640,
        min_score: float = 0.45, crop_y_min: float = 0.0,
        rec_filter: Callable[[float, float, float, float], bool] | None = None, keep_unrecognized: bool = False,
        merge_close_boxes: bool = False, crop_cache: CropCache | None = None,
    ) -> list[list[dict[str, Any]]]:
        """Read images in order, using full-image normalized boxes for filtering."""
        from PIL import Image

        prepared = []
        for im in images:
            orig_w, orig_h = im.size
            y_off = int(orig_h * crop_y_min) if 0.0 < crop_y_min < 1.0 else 0
            src_im = im.crop((0, y_off, orig_w, orig_h)) if y_off else im
            det_im = src_im
            if max_height and src_im.height > max_height:
                width = max(1, round(src_im.width * max_height / src_im.height))
                det_im = src_im.resize((width, max_height), Image.Resampling.BILINEAR)
            prepared.append((src_im, det_im, y_off / orig_h, (orig_h - y_off) / orig_h))

        det_images = [item[1] for item in prepared]
        all_boxes: list[list[tuple[_Box, _Bounds | None]]]
        if (merge_close_boxes and getattr(self.detect, "__func__", None) is self._default_detect.__func__
                and getattr(self.detect_batch, "__func__", None) is self._default_detect_batch.__func__):
            all_boxes = self._run_detection(det_images, partial(self._detect_with_raw, max_side=max_side))
        else:
            all_boxes = [[(box, None) for box in boxes] for boxes in self.detect_batch(det_images, max_side=max_side)]
        results: list[list[dict[str, Any]]] = [[] for _ in images]
        crops = []
        crop_boxes = []
        to_recognize = []
        for entries, (src_im, det_im, crop_top, crop_height), boxes in zip(results, prepared, all_boxes):
            w, h = det_im.size
            sw, sh = src_im.size

            def normalize(box: _Box) -> list[float]:
                x0, y0, x1, y1 = box
                return [x0 / w, crop_top + y0 / h * crop_height, (x1 - x0) / w, (y1 - y0) / h * crop_height]

            accepted = {}
            rejected = {}
            for i, (box, raw) in enumerate(boxes):
                source = _crop_bounds(box, (w, h), (sw, sh))
                if source[2] <= source[0] or source[3] <= source[1]:
                    continue
                bbox = normalize(box)
                if rec_filter is None or rec_filter(*bbox):
                    if raw is not None:
                        x0, y0, x1, y1 = raw
                        raw = (x0 * sw / w, y0 * sh / h, x1 * sw / w, y1 * sh / h)
                    accepted[i] = _CropBox(box, source, raw)
                elif keep_unrecognized:
                    rejected[i] = bbox
            if merge_close_boxes and len(accepted) > 1:
                _merge_close_crops(accepted)
            for i in sorted(accepted.keys() | rejected.keys()):
                crop_box = accepted.get(i)
                bbox = normalize(crop_box.detector) if crop_box is not None else rejected[i]
                entry: dict[str, Any] = {"text": "", "bbox_norm": bbox}
                if keep_unrecognized:
                    entry.update(confidence=0.0, unrecognized=True)
                entries.append(entry)
                if crop_box is not None:
                    crops.append(src_im.crop(crop_box.source))
                    to_recognize.append(entry)
                    if crop_cache is not None:
                        x0, y0, x1, y1 = crop_box.source
                        crop_boxes.append((x0 / sw, crop_top + y0 / sh * crop_height,
                                           (x1 - x0) / sw, (y1 - y0) / sh * crop_height))
        if crops:
            recognized = (self.recognize_batch(crops) if crop_cache is None else crop_cache.recognize_batch(
                crops, crop_boxes, recognize=self.recognize_batch, min_score=min_score,
            ))
            for entry, (text, score) in zip(to_recognize, recognized):
                if text.strip() and score >= min_score:
                    entry.update(text=text, confidence=score)
                    entry.pop("unrecognized", None)
        return [[entry for entry in entries if "confidence" in entry] for entries in results]


@lru_cache(maxsize=4)
def _load_engine(det_path: Path, rec_path: Path) -> LitePaddleOCR:
    return LitePaddleOCR(det_path, rec_path)


def _get_engine(det_path: Path, rec_path: Path) -> LitePaddleOCR:
    with _ENGINE_LOCK:
        return _load_engine(det_path, rec_path)


def lite_ocr_image(
    image_or_path: Path | Image.Image, *, home: Path | None = None, max_height: int | None = None,
    max_side: int = 640, min_score: float = 0.45, check_cancel: Callable[[], None] | None = None,
    allow_download: bool = True, crop_y_min: float = 0.0, language: str | None = None,
    rec_filter: Callable[[float, float, float, float], bool] | None = None, keep_unrecognized: bool = False,
    merge_close_boxes: bool = False,
) -> list[dict[str, Any]] | None:
    results = lite_ocr_images(
        [image_or_path], home=home, max_height=max_height, max_side=max_side, min_score=min_score,
        check_cancel=check_cancel, allow_download=allow_download, crop_y_min=crop_y_min, language=language,
        rec_filter=rec_filter, keep_unrecognized=keep_unrecognized, merge_close_boxes=merge_close_boxes,
    )
    return None if results is None else results[0]


def lite_ocr_images(
    images_or_paths: list[Path | Image.Image], *, home: Path | None = None, max_height: int | None = None,
    max_side: int = 640, min_score: float = 0.45, check_cancel: Callable[[], None] | None = None,
    allow_download: bool = True, crop_y_min: float = 0.0, language: str | None = None,
    rec_filter: Callable[[float, float, float, float], bool] | None = None, keep_unrecognized: bool = False,
    merge_close_boxes: bool = False, crop_cache: CropCache | None = None,
) -> list[list[dict[str, Any]]] | None:
    from PIL import Image

    if not images_or_paths:
        return []
    if not lite_ocr_runtime_available():
        return None
    paths = ensure_lite_ocr_models(home, language=language, check_cancel=check_cancel, allow_download=allow_download)
    if paths is None:
        return None
    if check_cancel:
        check_cancel()
    try:
        engine = _get_engine(*paths)
        with ExitStack() as stack:
            images = [stack.enter_context(Image.open(item)) if isinstance(item, Path) else item
                      for item in images_or_paths]
            result = engine.read_batch(
                images, max_height=max_height, max_side=max_side, min_score=min_score, crop_y_min=crop_y_min,
                rec_filter=rec_filter, keep_unrecognized=keep_unrecognized, merge_close_boxes=merge_close_boxes,
                crop_cache=crop_cache,
            )
    except Exception as exc:
        raise OcrFailed("Unable to read text from the picture.") from exc
    if check_cancel:
        check_cancel()
    return result
