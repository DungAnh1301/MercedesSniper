"""Offline regressions for extraction context and media HTTP 403 recovery.

All YoutubeDL, media transfer, capability detection, and FFmpeg calls are mocked.
The only files written are synthetic bytes inside TemporaryDirectory.
Run with: python -m unittest discover -s tests -p test_download_recovery.py -v
"""
import contextlib
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

from core import turbo_downloader as downloader


VIDEO_ID = "offline0001"
VIDEO_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
MEDIA_403 = "ERROR: unable to download video data: HTTP Error 403: Forbidden"


def video_info(prefix="old", codec="avc1.640028"):
    return {
        "id": VIDEO_ID,
        "title": f"Offline {prefix} title",
        "timestamp": 1,
        "duration": 20,
        "formats": [
            {
                "format_id": f"{prefix}_video",
                "url": f"https://media.invalid/{prefix}/video",
                "ext": "mp4" if codec.startswith("avc1") else "webm",
                "protocol": "https",
                "height": 1080,
                "width": 1920,
                "vcodec": codec,
                "acodec": "none",
                "filesize": 10,
            },
            {
                "format_id": f"{prefix}_audio",
                "url": f"https://media.invalid/{prefix}/audio",
                "ext": "m4a",
                "protocol": "https",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "filesize": 10,
            },
        ],
    }


def bare_engine():
    engine = downloader.TurboDownloaderEngine.__new__(downloader.TurboDownloaderEngine)
    engine._lock = threading.Lock()
    engine._cookie_required_vids = set()
    engine._bot_gate_until = 0.0
    engine._log = Mock()
    return engine


class ExtractionContextTests(unittest.TestCase):
    def setUp(self):
        self.engine = bare_engine()
        self.engine._guarded_extract_slot = Mock(side_effect=lambda _: contextlib.nullcontext())
        self.engine._build_ydl_extract_opts = Mock(side_effect=lambda **kwargs: dict(kwargs))

    def extract(self, has_cookie, **kwargs):
        self.engine._has_cookie_configured = Mock(return_value=has_cookie)
        ydl = MagicMock()
        ydl.__enter__.return_value.extract_info.return_value = video_info()
        with patch.object(downloader.yt_dlp, "YoutubeDL", return_value=ydl) as factory:
            result = self.engine._extract_video_info_once(VIDEO_URL, vid=VIDEO_ID, **kwargs)
        return result, factory

    def test_configured_cookie_is_used_before_anonymous_client(self):
        result, factory = self.extract(has_cookie=True)
        self.assertEqual(factory.call_count, 1)
        options = factory.call_args.args[0]
        self.assertTrue(options["use_cookies"])
        self.assertIsNone(options.get("player_clients"))
        self.assertEqual(result["_sniper_source"], "cookie")

    def test_forced_default_client_skips_visionos_without_cookie(self):
        result, factory = self.extract(has_cookie=False, force_default_client=True)
        self.assertEqual(factory.call_count, 1)
        options = factory.call_args.args[0]
        self.assertFalse(options["use_cookies"])
        self.assertIsNone(options.get("player_clients"))
        self.assertEqual(result["_sniper_source"], "default")

    def test_normal_anonymous_extraction_keeps_supported_fast_path(self):
        result, factory = self.extract(has_cookie=False)
        self.assertEqual(factory.call_count, 1)
        options = factory.call_args.args[0]
        self.assertFalse(options["use_cookies"])
        self.assertEqual(options["player_clients"], ["visionos"])
        self.assertEqual(result["_sniper_source"], "visionos")


class FallbackMetadataTests(unittest.TestCase):
    def test_fallback_preserves_format_fields_and_merges_headers(self):
        engine = bare_engine()
        engine._has_cookie_configured = Mock(return_value=True)
        engine._build_ydl_extract_opts = Mock(return_value={})
        base_info = {
            "id": VIDEO_ID,
            "title": "Offline video",
            "http_headers": {"Referer": "https://example.invalid/", "User-Agent": "base"},
        }
        fmt = {
            "url": "https://media.invalid/track",
            "format_id": "offline_format",
            "ext": "mp4",
            "protocol": "https",
            "vcodec": "avc1",
            "acodec": "none",
            "http_headers": {"User-Agent": "format", "X-Offline": "yes"},
            "downloader_options": {"http_chunk_size": 12345},
            "request_data": b"offline-request",
            "impersonate": "chrome",
            "fragments": [{"url": "https://media.invalid/segment"}],
            "fragment_base_url": "https://media.invalid/",
            "width": 1920,
            "height": 1080,
        }
        ydl = MagicMock()
        with patch.object(downloader.yt_dlp, "YoutubeDL", return_value=ydl):
            engine._download_single_stream_ytdlp_fallback(
                base_info, fmt, "unused-output", 8, threading.Event(), Mock()
            )
        passed = ydl.__enter__.return_value.process_info.call_args.args[0]
        for key in ("downloader_options", "request_data", "impersonate", "fragments",
                    "fragment_base_url", "width", "height"):
            self.assertEqual(passed[key], fmt[key], key)
        self.assertEqual(passed["id"], VIDEO_ID)
        self.assertEqual(passed["title"], base_info["title"])
        self.assertEqual(passed["http_headers"], {
            "Referer": "https://example.invalid/",
            "User-Agent": "format", "X-Offline": "yes",
        })
        self.assertEqual(fmt["http_headers"], {"User-Agent": "format", "X-Offline": "yes"})
        self.assertEqual(base_info["http_headers"]["User-Agent"], "base")


class MediaRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory(prefix="sniper-offline-test-")
        self.addCleanup(temp_dir.cleanup)
        self.save_dir = temp_dir.name
        self.task = {
            "video_id": VIDEO_ID, "url": VIDEO_URL,
            "username": "offline-test", "channel": "Offline channel",
            "title": "Offline test", "note": "",
            "res_profile": "1080p_h264", "hd_mode": "current",
            "save_dir": self.save_dir, "subfolder_by_channel": False,
            "state": "queued",
        }
        self.engine = engine = bare_engine()
        engine.cfg = {"engine_mode": "turbo_hybrid", "threads_per_video": 8}
        engine.caps = {"ffmpeg_dir": "C:/offline-ffmpeg", "idm_ok": False, "nvenc_ok": False}
        engine.history = Mock()
        engine._active_tasks = {VIDEO_ID: self.task}
        engine._cancel_events = {VIDEO_ID: threading.Event()}
        engine._prefetch_cache = {VIDEO_ID: (0, Mock())}
        engine._has_cookie_configured = Mock(return_value=True)
        engine._consume_or_extract_info = Mock(return_value=(video_info(), False))
        engine._extract_video_info_once = Mock(return_value=video_info("fresh", "vp9"))
        engine._emit_update = Mock()
        engine._broadcast_aggregate_speed = Mock()
        engine.on_task_finished = Mock()
        engine.on_task_failed = Mock()
        self.cancel_event = threading.Event()
        self.downloaded_formats = []
        self.ffmpeg_commands = []
        self.addCleanup(patch.stopall)
        patch.object(downloader, "detect_system_capabilities", return_value=engine.caps).start()
        patch.object(downloader.subprocess, "run", side_effect=self.fake_ffmpeg).start()

    def fake_ffmpeg(self, command, **kwargs):
        self.ffmpeg_commands.append(command)
        Path(command[-1]).write_bytes(b"x" * 12000)
        return Mock(returncode=0)

    def track_downloader(self, failure):
        def download(base_info, fmt, out_path, num_threads, cancel_ev, on_bytes, on_segments=None):
            self.downloaded_formats.append(fmt["format_id"])
            error = failure(fmt["format_id"])
            if error is not None:
                raise error
            Path(out_path).write_bytes(b"offline synthetic track")
            on_bytes(23)
        self.engine._download_one_track = Mock(side_effect=download)

    def run_pipeline(self):
        self.engine._execute_download_pipeline(VIDEO_ID, self.task, self.cancel_event)

    def assert_final_failure_once(self):
        self.assertEqual(self.task["state"], "failed")
        self.engine.on_task_failed.assert_called_once()
        self.engine.on_task_finished.assert_not_called()
        self.assertEqual(self.engine.history.upsert_record.call_count, 1)
        self.assertEqual(self.engine.history.upsert_record.call_args.kwargs["status"], "failed")

    def test_media_403_refreshes_both_formats_and_new_codec(self):
        self.track_downloader(lambda fid: RuntimeError(MEDIA_403) if fid == "old_video" else None)
        self.run_pipeline()
        self.assertEqual(self.task["state"], "completed")
        self.engine._extract_video_info_once.assert_called_once()
        self.assertTrue(self.engine._extract_video_info_once.call_args.kwargs["force_default_client"])
        self.assertIn("fresh_video", self.downloaded_formats)
        self.assertIn("fresh_audio", self.downloaded_formats)
        self.assertIn("libx264", self.ffmpeg_commands[-1])
        self.engine.on_task_finished.assert_called_once()
        self.engine.on_task_failed.assert_not_called()
        self.assertEqual(self.engine.history.upsert_record.call_count, 1)
        self.assertEqual(self.engine.history.upsert_record.call_args.kwargs["status"], "completed")
        self.assertNotIn(VIDEO_ID, self.engine._prefetch_cache)
        self.assertNotIn(VIDEO_ID, self.engine._active_tasks)
        self.assertNotIn(VIDEO_ID, self.engine._cancel_events)

    def test_second_media_403_stops_after_one_refresh(self):
        self.track_downloader(lambda fid: RuntimeError(MEDIA_403) if fid.endswith("_video") else None)
        self.run_pipeline()
        self.engine._extract_video_info_once.assert_called_once()
        self.assertEqual(sum(fid.endswith("_video") for fid in self.downloaded_formats), 2)
        self.assert_final_failure_once()

    def test_media_404_does_not_refresh(self):
        self.track_downloader(lambda fid: RuntimeError("HTTP Error 404: Not Found") if fid == "old_video" else None)
        self.run_pipeline()
        self.engine._extract_video_info_once.assert_not_called()
        self.assert_final_failure_once()

    def test_extraction_403_does_not_trigger_media_recovery(self):
        self.engine._consume_or_extract_info.side_effect = RuntimeError("HTTP Error 403: Forbidden")
        self.track_downloader(lambda _: None)
        self.run_pipeline()
        self.engine._extract_video_info_once.assert_not_called()
        self.engine._download_one_track.assert_not_called()
        self.assert_final_failure_once()

    def test_cancelled_download_never_refreshes(self):
        self.track_downloader(
            lambda fid: downloader.DownloadCancelledError("cancelled") if fid == "old_video" else None
        )
        self.run_pipeline()
        self.assertEqual(self.task["state"], "cancelled")
        self.engine._extract_video_info_once.assert_not_called()
        self.engine.on_task_finished.assert_not_called()
        self.engine.on_task_failed.assert_not_called()
        self.assertEqual(self.engine.history.upsert_record.call_args.kwargs["status"], "cancelled")

    def test_already_cancelled_task_does_not_extract_or_download(self):
        self.cancel_event.set()
        self.track_downloader(lambda _: None)
        self.run_pipeline()
        self.assertEqual(self.task["state"], "cancelled")
        self.engine._consume_or_extract_info.assert_not_called()
        self.engine._extract_video_info_once.assert_not_called()
        self.engine._download_one_track.assert_not_called()


if __name__ == "__main__":
    unittest.main()
