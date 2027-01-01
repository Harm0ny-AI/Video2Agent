"""Plan one bounded evidence pass without choosing or repeating candidate answers."""

from __future__ import annotations

import re
from typing import Any

from .db import Database
from .text import fts_match_query, normalize_text
from .util import Video2AgentError, parse_time_ms

_TIME = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?(?:ms|s)?|(?:[0-9]+:)?[0-9]+:[0-5][0-9](?:\.[0-9]+)?)")
_UNKNOWN = {"?", "？", "unknown", "unclear", "unsure", "uncertain", "n/a", "不确定", "未知", "看不清"}


def _find_cue(db: Database, video_id: str, cue: str) -> set[int]:
    """Use only existing timed text. A literal hit locates candidates, never confirms a claim."""
    match = fts_match_query(cue)
    if not match:
        return set()
    # Stream only the fields needed for timing. A short quote can rank below
    # many partial matches. Preserve the original top-eight hits if any, then
    # look deeper only on a miss, without loading word timings or OCR boxes.
    times: set[int] = set()
    deeper: set[int] = set()
    for table, index, key in (("ocr_tracks", "ocr_fts", "track_id"), ("segments", "segment_fts", "segment_id")):
        hits = db.conn.execute(
            f"SELECT t.start_ms,t.end_ms,t.text FROM {index} "
            f"JOIN {table} t ON t.id={index}.{key} JOIN videos v ON v.id=t.video_id "
            f"WHERE {index} MATCH ? AND {index}.video_id=? AND t.video_id={index}.video_id AND v.status='ready' "
            f"ORDER BY bm25({index}) LIMIT 32", (match, video_id),
        )
        for i, hit in enumerate(hits):
            if i >= 8 and (times or len(deeper) == 2):
                break
            if cue in normalize_text(hit["text"]).casefold():
                target = times if i < 8 else deeper
                target.add((hit["start_ms"] + hit["end_ms"]) // 2)
                if len(times) == 2:
                    return times
    return times or deeper


def plan(checks: Any, duration_ms: int, *, db: Database | None = None,
         video_id: str = "") -> tuple[list[dict[str, Any]], list[int]]:
    if not isinstance(checks, list) or not 1 <= len(checks) <= 32:
        raise Video2AgentError("E_ARGS", "Provide 1–32 checks.")
    ids = set()
    rows = []
    cues: dict[str, set[int]] = {}
    for i, item in enumerate(checks, 1):
        if not isinstance(item, dict) or item.keys() - {"id", "at", "cue", "answers", "uncertain"}:
            raise Video2AgentError("E_ARGS", "Each check accepts id, at or cue, answers and uncertain only.")
        key = item.get("id", str(i))
        if not isinstance(key, str) or not re.fullmatch(r"[\w.-]{1,32}", key) or key in ids:
            raise Video2AgentError("E_ARGS", "Use unique short check IDs.")
        ids.add(key)
        pair = item.get("answers", [])
        if ("answers" in item and (not isinstance(pair, list) or len(pair) != 2 or
                not all(isinstance(a, str) and a.strip() and len(a) <= 64 for a in pair))):
            raise Video2AgentError("E_ARGS", "Supply two short observations or omit answers.")
        if not isinstance(item.get("uncertain", False), bool):
            raise Video2AgentError("E_ARGS", "uncertain must be a boolean.")
        at = item.get("at", "")
        if not isinstance(at, str) or len(at) > 64:
            raise Video2AgentError("E_ARGS", "Use one or two comma-separated timestamps per check.")
        parts = [s.strip() for s in at.split(",")] if at else []
        if len(parts) > 2 or any(not _TIME.fullmatch(s) or
                                (s.count(":") == 2 and int(s.split(":")[1]) >= 60) for s in parts):
            raise Video2AgentError("E_ARGS", "Use seconds or MM:SS / HH:MM:SS for each timestamp.")
        times = {parse_time_ms(s) for s in parts}
        cue = item.get("cue", "")
        if not isinstance(cue, str) or len(cue) > 64 or (times and cue):
            raise Video2AgentError("E_ARGS", "Use a short text cue only when the time is unknown.")
        conflict = bool(pair and pair[0].strip() != pair[1].strip())
        uncertain = not pair or item.get("uncertain") or any(a.strip().casefold() in _UNKNOWN for a in pair)
        row = {"id": key, "reason": "conflict" if conflict else "uncertain" if uncertain else "agreement"}
        if cue and db is not None and video_id and duration_ms > 0:
            term = normalize_text(cue).casefold()
            if term not in cues:
                if len(cues) >= 8:
                    raise Video2AgentError("E_ARGS", "Use up to eight different text cues per batch.")
                cues[term] = _find_cue(db, video_id, term)
            times = cues[term]
            row["cue_hit"] = bool(times)
        if not times or duration_ms <= 0 or max(times) > duration_ms:
            row["action"] = "locate"
        elif not conflict and not uncertain and not cue:
            row["action"] = "reuse"
        else:
            row["at_ms"] = sorted({t if t < duration_ms else max(0, duration_ms - 200) for t in times})
        rows.append(row)

    # Keep both sides together. A shared timestamp costs only one group of tiles.
    selected: set[int] = set()
    for row in sorted(rows, key=lambda r: r["reason"] != "conflict"):
        if "at_ms" in row:
            if len(selected.union(row["at_ms"])) <= 5:
                selected.update(row["at_ms"])
                row["action"] = "inspect"
            else:
                row["action"] = "defer"
    return rows, sorted(selected)


def neighbors(centers: list[int], duration_ms: int, step: int) -> set[int]:
    """Keep real centers and neighbors. Only pad a sample beyond the end."""
    return {max(0, t + dt) if not duration_ms or t + dt < duration_ms else max(t, duration_ms - 200)
            for t in centers for dt in (-step, 0, step)}


def annotate(data: dict[str, Any], rows: list[dict[str, Any]], duration_ms: int) -> None:
    """Map each check to the images actually returned, including partial decodes."""
    tiles = data.get("sheet_tiles") or data.get("images") or []
    # Standard frame sheets use zero-based offsets. For a review, expose the
    # same one-based tile numbers as the per-claim references and reading hint.
    for i, tile in enumerate(data.get("sheet_tiles") or [], 1):
        tile["tile"] = i
    positions = {tile["t_ms"]: i for i, tile in enumerate(tiles, 1) if isinstance(tile, dict)}
    for row in rows:
        if row["action"] != "inspect":
            continue
        wanted = neighbors(row["at_ms"], duration_ms, 1000)
        row["tiles"] = sorted(positions[t] for t in wanted if t in positions)
        if wanted - positions.keys():
            row["action"] = "partial" if row["tiles"] else "missing"
            row["missing_ms"] = sorted(wanted - positions.keys())
    data["review"] = rows
    actions = {row["action"] for row in rows}
    hints = []
    if positions:
        hints.append("Compare the indicated tiles in time order (1-based). Test alternatives against visible evidence.")
    if any(row.get("cue_hit") for row in rows):
        hints.append("Text matches are leads only. Verify that the scene matches.")
    if "locate" in actions:
        hints.append("Unlocated: try a distinctive text cue or survey a relevant interval. Do not infer absence.")
    if "defer" in actions:
        hints.append("Batch deferred checks separately.")
    if actions & {"partial", "missing"}:
        hints.append("Missing frames cannot support a conclusion.")
    hints.append("Reuse supported facts, cite times and flag remaining uncertainty.")
    data["review_hint"] = " ".join(hints)
