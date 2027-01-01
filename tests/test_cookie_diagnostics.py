"""Offline checks that cookie diagnostics describe the probe actually run."""
import unittest
from unittest.mock import MagicMock, patch

from core import cookie_doctor


class CookieDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"cookie_mode": "file", "cookie_file": "offline.cookies.txt"}
        self.caps = {
            "js_runtime_kind": "quickjs",
            "node_exe": "offline-qjs.exe",
            "node_ok": True,
            "ffmpeg_dir": "",
            "impersonate_clients": set(),
        }
        self.working_cookie = "offline-working.cookies.txt"
        self.start_patch("prepare_working_cookie_file", return_value=(self.working_cookie, ""))
        self.start_patch("inspect_cookie_file_auth", return_value={"is_authenticated": True})
        self.start_patch("_check_youtube_session_logged_in", return_value=(True, "offline authenticated"))
        self.cleanup_cookie = self.start_patch("cleanup_runtime_cookie_file")
        self.start_patch("TEST_YOUTUBE_URL", new="https://youtube.invalid/watch?v=offline0001")

        self.ydl = MagicMock()
        self.ydl.get_info_extractor.return_value.is_authenticated = True
        self.ydl_factory = MagicMock()
        self.ydl_factory.return_value.__enter__.return_value = self.ydl
        ydl_patch = patch.object(cookie_doctor.yt_dlp, "YoutubeDL", self.ydl_factory)
        ydl_patch.start()
        self.addCleanup(ydl_patch.stop)

        self.session = MagicMock()
        self.response = self.session.get.return_value.__enter__.return_value
        self.session_factory = MagicMock()
        self.session_factory.return_value.__enter__.return_value = self.session
        session_patch = patch.object(cookie_doctor.requests, "Session", self.session_factory)
        session_patch.start()
        self.addCleanup(session_patch.stop)

    def start_patch(self, name, **kwargs):
        patcher = patch.object(cookie_doctor, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def verify(self, protocol):
        self.ydl.extract_info.return_value = {
            "id": "offline0001",
            "formats": [{
                "url": "https://media.invalid/offline-track",
                "protocol": protocol,
                "vcodec": "avc1",
                "height": 1080,
                "http_headers": {"User-Agent": "offline-agent"},
            }],
        }
        return cookie_doctor.verify_youtube_cookies(self.cfg, caps=self.caps)

    def test_hls_reports_metadata_only_without_inventing_http_probe(self):
        result = self.verify("m3u8_native")
        self.assertTrue(result["ok"])
        self.assertIn("chưa kiểm tra", result["detail"])
        self.assertIn("HLS", result["detail"])
        self.assertNotIn("HTTP 206", result["detail"])
        self.assertNotIn("100%", result["summary"] + result["detail"])
        self.session_factory.assert_not_called()
        self.cleanup_cookie.assert_called_once_with(self.working_cookie)

    def test_direct_http_reports_actual_200_or_206_from_direct_session(self):
        for status in (200, 206):
            with self.subTest(status=status):
                self.response.status_code = status
                result = self.verify("https")
                self.assertTrue(result["ok"])
                self.assertIn(f"HTTP {status}", result["detail"])
                other_status = 206 if status == 200 else 200
                self.assertNotIn(f"HTTP {other_status}", result["detail"])
                self.assertNotIn("100%", result["summary"] + result["detail"])
                self.assertIs(self.session.trust_env, False)
                self.session.get.assert_called_with(
                    "https://media.invalid/offline-track",
                    headers={"User-Agent": "offline-agent", "Range": "bytes=0-1023"},
                    stream=True, timeout=8,
                )
                self.assertEqual(self.ydl_factory.call_args.args[0]["cookiefile"], self.working_cookie)
        self.assertEqual(self.cleanup_cookie.call_count, 2)

    def test_direct_http_403_is_failure_even_when_cookie_metadata_is_valid(self):
        self.response.status_code = 403
        result = self.verify("https")
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 403", result["summary"])
        self.assertNotIn("HTTP 206", result["summary"] + result["detail"])
        self.assertNotIn("100%", result["summary"] + result["detail"])
        self.assertIs(self.session.trust_env, False)
        self.session.get.assert_called_once()
        self.cleanup_cookie.assert_called_once_with(self.working_cookie)


if __name__ == "__main__":
    unittest.main()
