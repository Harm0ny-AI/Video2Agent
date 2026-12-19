"""Prefer Bilibili's own upos mirror backups for DASH audio and video streams.

The upstream yt-dlp Bilibili extractor uses the first ``baseUrl`` for each
stream. Responses also carry signed ``backupUrl`` entries, which sometimes
point at an ``upos-*`` object-storage mirror when the primary mcdn/edge host is
slow or unreachable. Use an official signed mirror when one is provided; fall
back to the original URL otherwise. No URL is rewritten or fabricated.
"""

from urllib.parse import urlparse

from yt_dlp.extractor.bilibili import BiliBiliBangumiIE, BiliBiliIE

__all__ = ["BilibiliBackupCdnBangumiIE", "BilibiliBackupCdnIE"]


def _preferred_mirror_url(stream):
    """Return the first Bilibili-provided upos URL for a DASH stream, if any."""
    candidates = [stream.get("baseUrl"), stream.get("base_url"), stream.get("url")]
    backups = stream.get("backupUrl") or stream.get("backup_url") or []
    if isinstance(backups, list):
        candidates.extend(backups)
    for url in candidates:
        if not isinstance(url, str) or not url:
            continue
        hostname = (urlparse(url).hostname or "").lower()
        if hostname.startswith("upos-"):
            return url
    return None


class _BilibiliBackupCdnMixin:
    def extract_formats(self, play_info):
        dash = play_info.get("dash") if isinstance(play_info, dict) else None
        if isinstance(dash, dict):
            groups = [dash.get("video") or [], dash.get("audio") or []]
            for key in ("dolby", "flac"):
                audio = (dash.get(key) or {}).get("audio")
                if isinstance(audio, dict):
                    groups.append([audio])
                elif isinstance(audio, list):
                    groups.append(audio)
            for group in groups:
                if not isinstance(group, list):
                    continue
                for stream in group:
                    if not isinstance(stream, dict):
                        continue
                    url = _preferred_mirror_url(stream)
                    if not url:
                        continue
                    for key in ("baseUrl", "base_url", "url"):
                        if key in stream:
                            stream[key] = url
                    stream["baseUrl"] = url
        return super().extract_formats(play_info)


class BilibiliBackupCdnIE(_BilibiliBackupCdnMixin, BiliBiliIE):
    """Use Bilibili-provided upos mirror backups for regular Bilibili videos."""


class BilibiliBackupCdnBangumiIE(_BilibiliBackupCdnMixin, BiliBiliBangumiIE):
    """Use Bilibili-provided upos mirror backups for Bilibili bangumi videos."""
