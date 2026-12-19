import unittest

from yt_dlp import YoutubeDL
from yt_dlp.extractor.bilibili import BiliBiliBangumiIE, BiliBiliIE

from yt_dlp_plugins.extractor.bilibili_backup_cdn import (
    BilibiliBackupCdnBangumiIE,
    BilibiliBackupCdnIE,
    _preferred_mirror_url,
)


def _stream(fid, *, audio=False, backups=None):
    kind = "audio" if audio else "video"
    base = f"https://xy113x207x85x212xy.mcdn.bilivideo.cn:8082/{kind}-{fid}.m4s?sig=primary"
    return {
        "id": 30280 if audio else 80,
        "baseUrl": base,
        "backupUrl": backups if backups is not None else [
            f"https://b-ra761ad4guqmkj1ayta059rvmvcop6ir33e.edge.mountaintoys.cn:4483/{kind}-{fid}.m4s?sig=edge",
            f"https://upos-sz-mirrorcoso1.bilivideo.com/{kind}-{fid}.m4s?sig=mirror",
        ],
        "mimeType": "audio/mp4" if audio else "video/mp4",
        "codecs": "mp4a.40.2" if audio else "avc1.640033",
        "bandwidth": 175101 if audio else 1226841,
        "width": 0 if audio else 1920,
        "height": 0 if audio else 1080,
        "frameRate": 24,
    }


class BilibiliBackupCdnPlugin(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ydl = YoutubeDL({"quiet": True, "skip_download": True})
        cls.extractor = BilibiliBackupCdnIE(cls.ydl)

    @classmethod
    def tearDownClass(cls):
        cls.ydl.close()

    def test_regular_and_bangumi_extractors_are_installed_as_plugin_ies(self):
        self.assertTrue(issubclass(BilibiliBackupCdnIE, BiliBiliIE))
        self.assertTrue(issubclass(BilibiliBackupCdnBangumiIE, BiliBiliBangumiIE))
        self.assertNotEqual(BilibiliBackupCdnIE.IE_NAME, BiliBiliIE.IE_NAME)

    def test_video_and_audio_use_bilibili_signed_upos_backups(self):
        play_info = {
            "dash": {
                "video": [_stream("30080")],
                "audio": [_stream("30280", audio=True)],
            },
        }

        formats = self.extractor.extract_formats(play_info)
        by_id = {item["format_id"]: item for item in formats}

        self.assertEqual(
            by_id["30080"]["url"],
            "https://upos-sz-mirrorcoso1.bilivideo.com/video-30080.m4s?sig=mirror",
        )
        self.assertEqual(
            by_id["30280"]["url"],
            "https://upos-sz-mirrorcoso1.bilivideo.com/audio-30280.m4s?sig=mirror",
        )
        self.assertEqual(by_id["30080"]["downloader_options"], {"http_chunk_size": 10 << 20})

    def test_keeps_primary_url_when_no_official_mirror_backup_exists(self):
        stream = _stream(
            "30080",
            backups=["https://edge.example.test/video-30080.m4s?sig=edge"],
        )
        original = stream["baseUrl"]

        formats = self.extractor.extract_formats({"dash": {"video": [stream], "audio": []}})

        self.assertEqual(formats[0]["url"], original)

    def test_dolby_and_flac_audio_are_covered_too(self):
        dolby = _stream("30250", audio=True)
        flac = _stream("30251", audio=True)
        play_info = {
            "dash": {
                "video": [],
                "audio": [],
                "dolby": {"audio": [dolby]},
                "flac": {"audio": flac},
            },
        }

        formats = self.extractor.extract_formats(play_info)
        urls = [item["url"] for item in formats]

        self.assertEqual(len(urls), 2)
        self.assertTrue(all(url.startswith("https://upos-sz-mirrorcoso1.bilivideo.com/") for url in urls))

    def test_does_not_mutate_missing_or_non_string_candidates(self):
        self.assertIsNone(_preferred_mirror_url({}))
        self.assertIsNone(_preferred_mirror_url({"baseUrl": None, "backupUrl": [None, 42, ""]}))
        self.assertEqual(
            _preferred_mirror_url({"backupUrl": ["https://UPOS-sz-mirroros.example/audio-1.m4s"]}),
            "https://UPOS-sz-mirroros.example/audio-1.m4s",
        )


if __name__ == "__main__":
    unittest.main()
