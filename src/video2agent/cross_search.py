"""Find citable passages across sources using the library's existing full-text indexes."""

from __future__ import annotations

import re
from bisect import insort
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import date
from heapq import nsmallest
from itertools import groupby
from operator import itemgetter
from sqlite3 import Row as SqlRow
from typing import Any

from .config import Config
from .db import Database
from .links import extract_ref
from .text import (
    _T2S,
    count_unit_matches,
    fts_match_query,
    leading_timecode,
    normalize_text,
    query_units,
    to_simplified,
)
from .util import Video2AgentError, format_timecode

Row = dict[str, Any]
_SPLIT = re.compile(r"[\s,，、;；]+")
_CJK_SPACE = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")
_MAX_ROWS = 320
_TRANSCRIPT = {"segment", "transcript", "caption", "asr"}
_OCR = {"ocr", "ocr_track"}


def _public_ref(text: str) -> dict | None:
    try:
        ref = extract_ref(text)
    except (ValueError, Video2AgentError):
        return None
    # Never echo a local path, expiring query string or redirect.
    return ref if ref and ref["kind"] in {"bv", "youtube", "douyin"} else None


def _jump(uri: str, ms: int) -> str | None:
    ref = _public_ref(uri)
    if not ref:
        return None
    url = ref["url"]
    if ref["kind"] == "douyin":
        return url
    return url + ("&" if "?" in url else "?") + "t=" + str(ms // 1000)


def _resolve(db: Database, refs: list[str], unavailable: list[Row]) -> list[str]:
    if not isinstance(refs, list) or not 1 <= len(refs) <= 30:
        raise Video2AgentError("E_ARGS", "请选择 1 到 30 条已收录视频。")
    out = []
    for i, text in enumerate(refs):
        if not isinstance(text, str) or not text.strip():
            raise Video2AgentError("E_ARGS", "视频标识不能为空。")
        text = text.strip()
        video = db.one("SELECT id,status FROM videos WHERE id=?", [text])
        if not video:
            ref = _public_ref(text)
            if ref:
                url = ref["url"]
                video = db.one("SELECT id,status FROM videos WHERE status='ready' AND source_uri IN (?,?) "
                               "ORDER BY updated_at DESC,id LIMIT 1", [url, url.rstrip("/")])
                if not video and db.one("SELECT 1 FROM videos WHERE source_uri IN (?,?)", [url, url.rstrip("/")]):
                    unavailable.append({"index": i, "reason": "not_ready"})
                    continue
        if not video or video["status"] != "ready":
            unavailable.append({"index": i, "reason": "not_ready" if video else "not_indexed"})
        elif video["id"] not in out:
            out.append(video["id"])
    return out


def _scope(ids: list[str] | None, collection: str | None, uploader: str | None) -> tuple[str, list[str]]:
    sql = "v.status='ready'"
    args: list[str] = []
    if ids is not None:
        sql += " AND v.id IN (" + ",".join("?" * len(ids)) + ")" if ids else " AND 0"
        args.extend(ids)
    if collection is not None:
        if not isinstance(collection, str) or not collection.strip():
            raise Video2AgentError("E_ARGS", "收藏夹名不能为空。")
        sql += (" AND v.id IN (SELECT cv.video_id FROM collection_videos cv JOIN collections c "
                "ON c.id=cv.collection_id WHERE c.name=?)")
        args.append(collection.strip())
    if uploader is not None:
        if not isinstance(uploader, str) or not uploader.strip():
            raise Video2AgentError("E_ARGS", "作者名或 UID 不能为空。")
        sql += " AND CASE WHEN json_valid(v.meta_json) THEN ? COLLATE NOCASE IN (" + ",".join(
            f"CAST(json_extract(v.meta_json,'$.{k}') AS TEXT)"
            for k in ("uploader", "uploader_id", "channel", "channel_id")) + ") END"
        args.append(uploader.strip())
    return sql, args


def _candidates(db: Database, expr: str, scope: str, args: list[str], *,
                start: int | None, end: int | None, sources: list[str], ocr: bool) -> list[Row]:
    # Repeated captions must not occupy every candidate slot for a video.
    # Rank the first occurrence of each text ahead of repeats. Keep the
    # latter as fallbacks as the surrounding words may have changed.
    fts, table, key = ("ocr_fts", "ocr_tracks", "track_id") if ocr else ("segment_fts", "segments", "segment_id")
    tests = [f"{fts} MATCH ?", scope]
    params: list[Any] = [expr, *args]
    if start is not None:
        tests.append("s.end_ms>=?")
        params.append(start)
    if end is not None:
        tests.append("s.start_ms<=?")
        params.append(end)
    if sources and not ocr:
        tests.append("s.source IN (" + ",".join("?" * len(sources)) + ")")
        params.extend(sources)
    origin = "'ocr_track' AS source" if ocr else "s.source"
    track = "" if ocr else "s.source,"
    return db.all(
        f"WITH matched AS (SELECT s.id,s.video_id,{fts}.rank AS cost,"
        f"ROW_NUMBER() OVER (PARTITION BY s.video_id,{track}s.text ORDER BY s.id) AS occurrence "
        f"FROM {fts} JOIN {table} s ON s.id={fts}.{key} AND s.video_id={fts}.video_id "
        "JOIN videos v ON v.id=s.video_id "
        f"WHERE {' AND '.join(tests)}), "
        "ranked AS (SELECT id,cost,ROW_NUMBER() OVER (PARTITION BY video_id ORDER BY occurrence,cost,id) AS n FROM matched), "
        "kept AS (SELECT id,cost,n FROM ranked WHERE n<=25 ORDER BY n,cost,id LIMIT ?) "
        f"SELECT s.id,s.video_id,s.start_ms,s.end_ms,s.text,{origin},s.confidence,k.cost,k.n "
        f"FROM kept k JOIN {table} s ON s.id=k.id ORDER BY k.n,k.cost,k.id",
        [*params, _MAX_ROWS+1])


def _context(db: Database, row: Row, start: int | None, end: int | None,
             anchors: set[int]) -> Row:
    """Keep one continuous speaker/track around the hit. No inferred speech."""
    if row["source"] == "ocr_track" or len(row["text"]) >= 250:
        return row
    rows = db.all(
        "SELECT id,start_ms,end_ms,text,speaker,source FROM segments s WHERE video_id=? "
        "AND start_ms BETWEEN ? AND ? AND end_ms>=? AND start_ms<=? "
        "AND EXISTS (SELECT 1 FROM videos v WHERE v.id=s.video_id AND v.status='ready') "
        "ORDER BY start_ms,id LIMIT 16",
        [row["video_id"], row["start_ms"]-4500, row["start_ms"]+15000,
         start or 0, end if end is not None else row["start_ms"]+15000])
    i = next((i for i, r in enumerate(rows) if r["id"] == row["id"]), None)
    if i is None:
        return row

    def adjacent(a: Row, b: Row) -> bool:
        return (a["source"] == b["source"] and a["speaker"] == b["speaker"]
                and 0 <= b["start_ms"] - a["end_ms"] <= 1200)
    # Preserve a short lead-in, especially a quantity or a condition.
    # Start a fresh excerpt when another independent sentence begins.
    left = i
    if i and adjacent(rows[i-1], rows[i]):
        prev = rows[i-1]
        text = prev["text"].rstrip()
        separate = (text.endswith((".", "!", "?", "。", "！", "？", "）", ")"))
                    and prev["id"] not in anchors and not any(c.isdigit() for c in text))
        if (not separate and row["end_ms"] - prev["start_ms"] <= 15000
                and len(row["text"]) + len(prev["text"]) <= 250):
            left = i-1
    right = i
    length = sum(len(r["text"]) for r in rows[left:right+1])
    while right+1 < len(rows) and adjacent(rows[right], rows[right+1]):
        # Leave a second independent hit available instead of folding it
        # into the end of the first clip and then suppressing it as overlap.
        if (rows[right+1]["id"] in anchors and rows[right]["end_ms"] - rows[left]["start_ms"] >= 6000
                and rows[right]["text"].rstrip().endswith((".", "!", "?", "。", "！", "？"))):
            break
        nxt = rows[right+1]
        length += len(nxt["text"])
        if length > 250 or nxt["end_ms"]-rows[left]["start_ms"] > 15000:
            break
        right += 1
    return dict(row, start_ms=rows[left]["start_ms"], end_ms=rows[right]["end_ms"],
                text=" ".join(r["text"].strip() for r in rows[left:right+1]))


def _units(q: str) -> list[str]:
    # Spaces between Chinese keywords are intentional boundaries.
    return list(dict.fromkeys(u for part in _SPLIT.split(q) for u in query_units(part)))[:32]


def _match(text: str, units: list[list[str]], queries: list[str],
           matched: set[str] | None = None) -> tuple[float, tuple[int, ...]]:
    folded = to_simplified(normalize_text(text)).lower()
    if " " in folded and not folded.isascii():
        folded = _CJK_SPACE.sub("", folded)
    latin = None
    full = []
    best = 0.0
    for i, (q, words) in enumerate(zip(queries, units)):
        if not words:
            continue
        if any(any(ch.isdigit() for ch in w) for w in words):
            count = count_unit_matches(folded, words)
        else:
            if latin is None and any(w.isascii() for w in words):
                latin = set(query_units(folded, max_units=512))
            present = [w for w in words if ((w in latin) if w.isascii() else (w in folded))]
            count = len(present)
            if matched is not None:
                matched.update(present)
        if count == len(words):
            full.append(i)
        best = max(best, count / len(words) + (0.22 if count == len(words) and q in folded else 0))
    return best, tuple(full)


def _excerpt(text: str, terms: list[str], units: list[list[str]]) -> str:
    if len(text) <= 300:
        return text
    low = to_simplified(text).lower()
    # A multi-word query can match a single word deep inside a long cue.
    pos = next((i for q in terms if (i := low.find(q)) >= 0), None)
    if pos is None:
        pos = next((i for words in units for w in words if (i := low.find(w)) >= 0), 0)
    begin = max(0, min(len(text)-300, pos-72))
    return ("…" if begin else "") + text[begin:begin+300] + ("…" if begin+300 < len(text) else "")


def _select(db: Database, hits: list[Row], queries: list[str], limit: int, per_video: int,
            start: int | None, end: int | None, skipped: list[str], warnings: list[Row]) -> list[Row]:
    from .pipeline import _ocr_reliable, _stored_caption_mismatch

    units = [_units(q) for q in queries]
    titles: dict[str, tuple[str, str, str]] = {}
    caption_notes: dict[str, list[Row]] = {}
    pending: dict[str, list[Row]] = defaultdict(list)
    for r in hits:
        pending[r["video_id"]].append(r)
    clips = []
    for vid, rows in pending.items():
        video = db.get_video(vid)
        if not video or video["status"] != "ready":
            continue
        notes: list[Row] = []
        if any(row["source"] == "caption" for row in rows) and _stored_caption_mismatch(db, video, warnings=notes):
            skipped.append(vid)
            rows = [row for row in rows if row["source"] != "caption"]
            if not rows:
                continue
        if notes:
            caption_notes[vid] = notes
        # Descriptions and chapter lists can be large. Only retain display fields.
        title = video.get("title") or ""
        uri = video.get("source_uri") if video.get("source_kind") == "url" else ""
        titles[vid] = title, uri or "", str((video.get("meta") or {}).get("upload_date") or "")
        _, title_hits = _match(title, units, queries)
        # Keep title matches as a small tie-breaker. Only actual passages qualify.
        anchors = {r["id"] for r in rows if r["source"] != "ocr_track"}
        for row in rows:
            phrase = _context(db, row, start, end, anchors)
            words: set[str] = set()
            score, terms = _match(phrase["text"], units, queries, words)
            phrase["words"] = words
            if not score:
                continue
            phrase["score"] = score + 0.22 * min(4, len(terms)) + 0.12 * min(2, len(title_hits))
            phrase["terms"] = terms
            phrase["dedup"] = (vid, normalize_text(phrase["text"]))
            clips.append(phrase)

    used: Counter[str] = Counter()
    covered: set[int] = set()
    found: dict[str, set[str]] = defaultdict(set)
    selected = []
    seen = set()
    while clips and len(selected) < limit:
        def key(r: Row) -> tuple:
            new = len(set(r["terms"])-covered)
            # Prefer another part of a multi-keyword question over repeating
            # the same partial phrase. A lone anchor may still need two clips.
            vid = r["video_id"]
            repeat = len(r["words"]) > 1 and r["words"] <= found[vid]
            discount = 0.34 * used[vid] if r["terms"] or repeat else 0.0
            return (r["score"] + 0.33 * new - discount, -r["cost"], -r["id"])
        best = max(clips, key=key)
        vid = best["video_id"]
        selected.append(best)
        covered.update(best["terms"])
        found[vid].update(best["words"])
        used[vid] += 1
        seen.add(best["dedup"])
        clips = [r for r in clips if used[r["video_id"]] < per_video
                 and (r["video_id"] != vid or (
                    r["end_ms"] <= best["start_ms"] or r["start_ms"] >= best["end_ms"]))
                 and r["dedup"] not in seen]

    result = []
    for r in selected:
        title, uri, raw_date = titles[r["video_id"]]
        link = _jump(uri, r["start_ms"])
        source = r["source"]
        item = dict(video_id=r["video_id"], title=title, timecode=format_timecode(r["start_ms"]),
                    end_timecode=format_timecode(r["end_ms"]), source=source, snippet=_excerpt(r["text"], queries, units))
        if re.fullmatch(r"\d{8}", raw_date):
            try:
                item["published_at"] = date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:])).isoformat()
            except ValueError:
                pass
        if link:
            item["url"] = link
        if source == "caption" and r["video_id"] in caption_notes:
            item["possible_translation"] = True
            warnings.extend(w for w in caption_notes[r["video_id"]] if w not in warnings)
        if source == "ocr_track":
            item["confidence"] = r.get("confidence")
            item["ocr_reliable"] = _ocr_reliable(r.get("confidence"))
        if not r["terms"]:
            item["partial_match"] = True
        result.append(item)
    return result


def _phrase(term: str) -> re.Pattern[str]:
    # FTS may recall plurals or just one word. Verify the whole normalized
    # phrase, including ASCII word and decimal boundaries, in this cue alone.
    left = r"(?<!\w)" if re.match(r"\w", term[0], re.ASCII) else ""
    right = r"(?!\w)" if re.match(r"\w", term[-1], re.ASCII) else ""
    if term[0].isdigit():
        left += r"(?<!\d[.,])"
    if term[-1].isdigit():
        right += r"(?![.,]\d)"
    return re.compile(left + re.escape(term) + right, re.ASCII)


def _ordered_pairs(db: Database, terms: list[str], scope: str, args: list[str], types: set[str],
                   sources: list[str], start: int | None, end: int | None,
                   max_gap: int) -> Iterator[tuple[SqlRow, SqlRow]]:
    # FTS5 NEAR measures tokens in one row, not milliseconds across cues. Use
    # FTS only for recall, before the ordinary ranking/context/row caps.
    arms, params, patterns = [], [], []
    for side, (term, edge) in enumerate(zip(terms, ("end_ms", "start_ms"))):
        expr = fts_match_query(term)
        if not expr:
            raise Video2AgentError("E_ARGS", "顺序检索需要两个可索引的关键词。")
        patterns.append(_phrase(term))
        # Chinese bigrams cannot recall a lone character inside a longer
        # cue. Only that side reads scoped text directly, including variants.
        chars = ""
        if re.fullmatch(r"[\u3400-\u9fff]", term):
            chars = term + "".join(chr(k) for k, v in _T2S.items() if v == term)
        for ocr in (False, True):
            if not types.intersection(_OCR if ocr else _TRANSCRIPT):
                continue
            fts, table, key = ("ocr_fts", "ocr_tracks", "track_id") if ocr else ("segment_fts", "segments", "segment_id")
            src = "'ocr_track'" if ocr else "s.source"
            if chars:
                rows = f"{table} s"
                match = "s.text GLOB ?"
                value = f"*[{chars}]*"
            else:
                rows = f"{fts} JOIN {table} s ON s.id={fts}.{key} AND s.video_id={fts}.video_id"
                match = f"{fts} MATCH ?"
                value = expr
            sql = (f"SELECT s.video_id AS vid,{int(ocr)} AS screen,{src} AS source,s.{edge} AS edge,{side} AS side,"
                   f"s.id AS id,s.start_ms,s.end_ms,s.text,s.confidence FROM {rows} "
                   f"JOIN videos v ON v.id=s.video_id "
                   f"WHERE {match} AND {scope} AND s.start_ms>=? AND s.end_ms>s.start_ms")
            params.extend([value, *args, max(0, start or 0)])
            if end is not None:
                sql += " AND s.end_ms<=?"
                params.append(end)
            if sources and not ocr:
                sql += " AND s.source IN (" + ",".join("?" * len(sources)) + ")"
                params.extend(sources)
            arms.append(sql)

    # Backward as-of join by video and source. Ends precede starts on ties;
    # positive durations rule out self-pairs. One predecessor, no A x B join.
    events = db.conn.execute(" UNION ALL ".join(arms) + " ORDER BY vid,screen,source,edge,side,id", params)
    for _, rows in groupby(events, itemgetter("vid", "screen", "source")):
        first = None
        for row in rows:
            if row["side"] and (first is None or row["start_ms"] - first["end_ms"] > max_gap):
                continue
            if not patterns[row["side"]].search(to_simplified(normalize_text(row["text"])).lower()):
                continue
            if row["side"] == 0:
                first = row
            else:
                yield first, row


def _cue(row: SqlRow, term: str, uri: str) -> Row:
    from .pipeline import _ocr_reliable

    start, end = row["start_ms"], row["end_ms"]
    text = row["text"]
    if len(text) > 300:
        text = normalize_text(text)
        hit = _phrase(term).search(to_simplified(text).lower())
        begin = max(0, min(hit.start()-72, len(text)-300), hit.end()-300)
        stop = begin+300
        text = ("…" if begin else "") + text[begin:stop] + ("…" if stop < len(text) else "")
    cue = dict(start_ms=start, end_ms=end, timecode=format_timecode(start), end_timecode=format_timecode(end),
               snippet=text)
    if link := _jump(uri, start):
        cue["url"] = link
    if row["screen"]:
        cue.update(confidence=row["confidence"], ocr_reliable=_ocr_reliable(row["confidence"]))
    return cue


def _select_ordered(db: Database, pairs: Iterator[tuple[SqlRow, SqlRow]], terms: list[str],
                    limit: int, per_video: int, skipped: list[str], warnings: list[Row]) -> tuple[list[Row], int]:
    from .pipeline import _stored_caption_mismatch

    total = 0
    selected = []
    for vid, group in groupby(pairs, lambda pair: pair[0]["vid"]):
        video = db.get_video(vid)
        notes: list[Row] = []
        mismatch = None
        best = []
        for first, second in group:
            if first["source"] == "caption":
                if mismatch is None:
                    mismatch = _stored_caption_mismatch(db, video, warnings=notes)
                    if mismatch:
                        skipped.append(vid)
                if mismatch:
                    continue
            total += 1
            key = (second["start_ms"] - first["end_ms"], second["start_ms"], first["start_ms"])
            # per_video <= 5, so this sorted buffer stays small even on long videos.
            insort(best, (key, first, second), key=itemgetter(0))
            if len(best) > per_video:
                best.pop()

        # Prefer the tightest pair per video before spending slots on repeats.
        for rank, (key, first, second) in enumerate(best):
            uri = video.get("source_uri") if video.get("source_kind") == "url" else ""
            item = _cue(first, terms[0], uri or "")
            item.update(video_id=vid, title=video.get("title") or "", source=first["source"],
                        gap_ms=key[0], followed_by=_cue(second, terms[1], uri or ""))
            selected.append(((rank, key, vid), item, notes if first["source"] == "caption" else []))
        selected = nsmallest(limit, selected, key=itemgetter(0))
    for _, item, notes in selected:
        if notes:
            item["possible_translation"] = True
            warnings.extend(w for w in notes if w not in warnings)
    return [item for _, item, _ in selected], total


def search_sources(cfg: Config, queries: list[str], *, video_ids: list[str] | None = None,
                   per_video: int = 2, collection: str | None = None, uploader: str | None = None,
                   start_ms: int | None = None, end_ms: int | None = None, limit: int = 8,
                   modalities: list[str] | None = None, followed_by: str | None = None,
                   max_gap_ms: int | None = None) -> Row:
    """Search indexed speech and OCR. Never enqueue work or treat a title as spoken evidence."""
    from .pipeline import SEARCH_TARGET_LIMIT, SYNONYMS

    if type(per_video) is not int or not 1 <= per_video <= 5 or type(limit) is not int or not 1 <= limit <= 30:
        raise Video2AgentError("E_ARGS", "每条视频保留 1 至 5 处，总数应在 1 至 30 之间。")
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        raise Video2AgentError("E_ARGS", "开始时间晚于结束时间。")
    if not queries or any(not isinstance(q, str) or not q.strip() or len(q) > 256 for q in queries):
        raise Video2AgentError("E_ARGS", "请提供有效关键词，每条不超过 256 个字符。")
    ordered = followed_by is not None or max_gap_ms is not None
    if ordered:
        if (len(queries) != 1 or not isinstance(followed_by, str) or not followed_by.strip() or len(followed_by) > 256
                or type(max_gap_ms) is not int or not 0 <= max_gap_ms < 2**53):
            raise Video2AgentError("E_ARGS", "顺序检索请提供一个 query、followed_by 和非负整数 max_gap_ms，不加 queries。")
        unique = [queries[0].strip(), followed_by.strip()]  # Repeated terms need two different cues too.
    else:
        unique = list(dict.fromkeys(q.strip() for q in queries))
    if any(leading_timecode(q)[0] is not None for q in unique[:8]):
        raise Video2AgentError("E_ARGS", "请用开始和结束时间限定范围，检索词只填写要查找的内容。")
    terms = [to_simplified(normalize_text(q)).lower() for q in unique[:8]]
    if not ordered:
        parts = dict.fromkeys(x for q in terms for w in _SPLIT.split(q) for x in fts_match_query(w).split(" OR ") if x)
        if len(parts) > 384:
            raise Video2AgentError("E_ARGS", "关键词过长，请缩短或分批查询。")
        expr = " OR ".join(parts)
    types = set(modalities) if modalities is not None else {"transcript", "ocr"}
    if not types or types - _TRANSCRIPT - _OCR:
        raise Video2AgentError("E_ARGS", "跨视频查证支持字幕、语音转写和画面文字。")
    sources = []
    if not types.intersection({"segment", "transcript"}):
        sources = (["caption"] if "caption" in types else []) + (["asr", "cloud_asr"] if "asr" in types else [])
    warnings = []
    unavailable: list[Row] = []
    skipped: list[str] = []
    with Database(cfg.db_path) as db:
        db.conn.execute("BEGIN")
        ids = _resolve(db, video_ids, unavailable) if video_ids is not None else None
        scope, args = _scope(ids, collection, uploader)
        kind = " AND s.source IN (" + ",".join("?" * len(sources)) + ")" if sources else ""
        coverage = (
            f"SELECT v.id,EXISTS(SELECT 1 FROM segments s WHERE s.video_id=v.id{kind}) AS speech,"
            f"EXISTS(SELECT 1 FROM ocr_tracks t WHERE t.video_id=v.id) AS ocr FROM videos v WHERE {scope}")
        totals = db.one("SELECT count(*) AS ready,total(speech) AS speech,total(ocr) AS ocr "
                        f"FROM ({coverage})", [*sources, *args])
        totals = {k: int(v) for k, v in totals.items()}
        if ids:
            selected = {row["id"]: row for row in db.all(coverage, [*sources, *args])}
            for vid in ids:
                row = selected.get(vid)
                if row is None:
                    unavailable.append({"video_id": vid, "reason": "outside_scope"})
                elif not ((row["speech"] and types & _TRANSCRIPT) or (row["ocr"] and types & _OCR)):
                    unavailable.append({"video_id": vid, "reason": "no_indexed_text"})
        clipped = False

        def lookup(expression: str, words: list[str], count: int) -> list[Row]:
            nonlocal clipped
            rows = []
            for ocr in (False, True):
                if not types.intersection(_OCR if ocr else _TRANSCRIPT) or not totals["ocr" if ocr else "speech"]:
                    continue
                found = _candidates(db, expression, scope, args, start=start_ms, end=end_ms, sources=sources, ocr=ocr)
                rows.extend(r for r in found[:_MAX_ROWS] if r["n"] <= 24)
                clipped |= len(found) > _MAX_ROWS or any(r["n"] > 24 for r in found)
            return _select(db, rows, words, count, per_video, start_ms, end_ms, skipped, warnings)

        results = []
        if ordered:
            pairs = _ordered_pairs(db, terms, scope, args, types, sources, start_ms, end_ms, max_gap_ms)
            results, total_pairs = _select_ordered(db, pairs, terms, limit, per_video, skipped, warnings)
        elif not expr:
            warnings.append(dict(code="EMPTY_QUERY", message="请换用更完整的关键词。"))
        elif totals["ready"]:
            results = lookup(expr, terms, limit)
            # Reuse the ordinary search glossary only after a miss. Require an
            # actual alias in the passage and never count it as a verbatim match.
            if not results and not clipped:
                alternatives = list(dict.fromkeys(
                    a for term in terms for word in _units(term) if word.isascii()
                    for a in SYNONYMS.get(word, ()) if a not in terms
                ))[:8]
                other = " OR ".join(x for a in alternatives if (x := fts_match_query(a)))
                if other:
                    for item in lookup(other, alternatives, min(2, limit)):
                        if not item.get("partial_match"):
                            item.update(partial_match=True, alias_match=True)
                            results.append(item)
        if totals["ready"] > SEARCH_TARGET_LIMIT or clipped:
            warnings.append(dict(code="SEARCH_TARGETS_CAPPED", message="候选数量有限，可指定视频或收藏夹缩小范围。"))
    if not totals["ready"]:
        warnings.append(dict(code="NO_READY_VIDEO", message="所选范围内没有可用视频。"))
    elif not ((totals["speech"] and types & _TRANSCRIPT) or (totals["ocr"] and types & _OCR)):
        warnings.append(dict(code="NO_INDEXED_TEXT", message="所选视频暂无可检索的此类文字，无法核对原话。"))
    elif not results and (ordered or expr):
        warnings.append(dict(code="NO_MATCH", message="可检索的片段中未找到匹配项。"))
    out = dict(ok=True, queries=unique[:8], coverage=totals, results=results, empty=not results)
    if ordered:
        out.update(mode="ordered", max_gap_ms=max_gap_ms, total_pairs=total_pairs, truncated=total_pairs > len(results))
    if unavailable:
        out["unavailable"] = unavailable
    if skipped:
        out["caption_mismatch"] = list(dict.fromkeys(skipped))
    if len(unique) > 8:
        out["unsearched_queries"] = unique[8:]
    if warnings:
        out["warnings"] = warnings
    return out
