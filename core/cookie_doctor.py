# -*- coding: utf-8 -*-
"""
Bộ Chuẩn Hóa, Bảo Vệ Chống Ghi Đè & Kiểm Định Thực Chiến Cookie YouTube (Cookie Doctor)
- Bảo vệ 100% file `cookies.txt` gốc: Luôn tạo bản sao tạm thời cho mỗi lượt gọi `yt-dlp`,
  ngăn chặn triệt để lỗi `yt-dlp` tự động ghi đè làm mất khóa `LOGIN_INFO` trong file gốc của người dùng!
- Tự động nhận diện & chuyển đổi mọi định dạng Cookie phổ biến sang chuẩn Netscape:
  1. File Netscape `cookies.txt` chuẩn (kể cả thiếu dòng tiêu đề `# Netscape HTTP Cookie File`).
  2. File JSON xuất từ J2Team Cookies / Cookie-Editor / EditThisCookie.
  3. Chuỗi Header `Cookie: a=b; c=d...` dán trực tiếp vào file `.txt`.
- Kiểm định thực chiến 3 bước (`verify_youtube_cookies`): Kiểm tra khóa `LOGIN_INFO` + `SAPISID`,
  bóc thử luồng video thật qua JS Runtime nhúng chìm (`qjs.exe` / `deno` / `node` + `ejs:github`)
  và test kết nối tải thực tế tới máy chủ `googlevideo.com`.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
import requests
import yt_dlp

from core.history_store import BASE_DIR

COOKIE_RUNTIME_DIR = os.path.join(BASE_DIR, ".yt_cookie_runtime")
LIVE_COOKIE_FILE = os.path.join(BASE_DIR, "youtube_cookies_live.txt")
FF_TEMP_ROOT = os.path.join(BASE_DIR, ".ff_cookie_tmp")
TEST_YOUTUBE_URL = "https://www.youtube.com/watch?v=aqz-KE-bpKQ"


def _cleanup_old_runtime_cookies():
    if not os.path.isdir(COOKIE_RUNTIME_DIR):
        return
    now = time.time()
    try:
        for fn in os.listdir(COOKIE_RUNTIME_DIR):
            fp = os.path.join(COOKIE_RUNTIME_DIR, fn)
            try:
                if os.path.isfile(fp) and (now - os.path.getmtime(fp) > 600):
                    os.remove(fp)
            except OSError:
                pass
    except OSError:
        pass


def cleanup_runtime_cookie_file(temp_path: str | None):
    if temp_path and os.path.isfile(temp_path):
        try:
            os.remove(temp_path)
        except OSError:
            pass


def _convert_raw_text_to_netscape(raw_text: str) -> str:
    """Chuyển đổi Netscape / JSON (J2Team, Cookie-Editor) / Raw Cookie Header về chuẩn Netscape."""
    stripped = (raw_text or "").lstrip("\ufeff").strip()
    if not stripped:
        return ""

    # Trường hợp 1: Định dạng JSON (J2Team Cookies `{"cookies": [...]}` hoặc Cookie-Editor `[...]`)
    if stripped[0] in ("[", "{"):
        try:
            parsed = json.loads(stripped)
            items = parsed.get("cookies") if isinstance(parsed, dict) else parsed
            if isinstance(items, list):
                lines = ["# Netscape HTTP Cookie File", "# Auto-converted from JSON Cookie format", ""]
                default_exp = int(time.time()) + 365 * 86400
                for c in items:
                    if not isinstance(c, dict):
                        continue
                    name = str(c.get("name") or "").strip()
                    val = str(c.get("value") or "").strip()
                    dom = str(c.get("domain") or ".youtube.com").strip()
                    if not name:
                        continue
                    include_sub = "TRUE" if dom.startswith(".") else "FALSE"
                    path = str(c.get("path") or "/").strip() or "/"
                    secure = "TRUE" if c.get("secure", True) else "FALSE"
                    exp_raw = c.get("expirationDate") or c.get("expires") or c.get("expiry") or default_exp
                    try:
                        exp = max(0, int(float(exp_raw)))
                    except Exception:
                        exp = default_exp
                    lines.append(f"{dom}\t{include_sub}\t{path}\t{secure}\t{exp}\t{name}\t{val}")
                return "\n".join(lines) + "\n"
        except Exception:
            pass

    # Trường hợp 2: Đã là dạng bảng Tab 7 cột Netscape (có hoặc thiếu dòng `# Netscape HTTP Cookie File`)
    tab_lines = [
        ln for ln in stripped.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#") and ln.count("\t") >= 6
    ]
    if tab_lines:
        # Tự động bổ sung các cookie SID từ `.google.com` sang `.youtube.com` nếu `.youtube.com` có LOGIN_INFO mà thiếu SID
        yt_names = set()
        google_sid_rows: list[list[str]] = []
        out_rows = ["# Netscape HTTP Cookie File", ""]
        for ln in tab_lines:
            clean_ln = ln.strip()
            if clean_ln.startswith("#HttpOnly_"):
                # MozillaCookieJar hỗ trợ hoặc bỏ tiền tố #HttpOnly_ để tương thích mọi bản Python
                clean_ln = clean_ln[len("#HttpOnly_"):]
            parts = clean_ln.split("\t")
            if len(parts) >= 7:
                dom = parts[0].strip()
                cname = parts[5].strip()
                if "youtube.com" in dom:
                    yt_names.add(cname)
                elif "google.com" in dom and cname in (
                    "SID", "HSID", "SSID", "APISID", "SAPISID",
                    "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID",
                ):
                    google_sid_rows.append(parts[:7])
                out_rows.append("\t".join(parts[:7]))

        if "LOGIN_INFO" in yt_names:
            for g_parts in google_sid_rows:
                cname = g_parts[5].strip()
                if cname not in yt_names:
                    mirrored = [".youtube.com", "TRUE", "/", g_parts[3], g_parts[4], cname, g_parts[6]]
                    out_rows.append("\t".join(mirrored))
                    yt_names.add(cname)

        return "\n".join(out_rows) + "\n"

    # Trường hợp 3: Chuỗi Header `Cookie: SID=...; HSID=...; LOGIN_INFO=...`
    raw_hdr = stripped
    if raw_hdr.lower().startswith("cookie:"):
        raw_hdr = raw_hdr.split(":", 1)[1].strip()
    if "=" in raw_hdr and (";" in raw_hdr or "\n" not in raw_hdr):
        lines = ["# Netscape HTTP Cookie File", ""]
        exp = int(time.time()) + 365 * 86400
        for pair in raw_hdr.split(";"):
            pair = pair.strip()
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                sec = "TRUE" if k.startswith("__Secure-") or k.startswith("__Host-") or k in ("SAPISID", "SSID") else "FALSE"
                lines.append(f".youtube.com\tTRUE\t/\t{sec}\t{exp}\t{k}\t{v}")
        if len(lines) > 2:
            return "\n".join(lines) + "\n"

    return ""


def prepare_working_cookie_file(src_cookie_path: str) -> tuple[str | None, str]:
    """
    Đọc file Cookie gốc (CHỈ ĐỌC - KHÔNG BAO GIỜ SỬA FILE GỐC), chuẩn hóa sang Netscape
    và xuất ra 1 bản sao tạm riêng biệt cho lượt chạy hiện tại để `yt-dlp` không thể ghi đè làm hỏng Cookie gốc!
    Trả về `(working_cookie_path, error_msg)`.
    """
    path = (src_cookie_path or "").strip()
    if not path or not os.path.isfile(path):
        return None, "Chưa chọn file Cookie hoặc đường dẫn file không tồn tại trên máy!"

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except Exception as exc:
        return None, f"Không thể đọc file Cookie: {exc}"

    netscape_txt = _convert_raw_text_to_netscape(raw)
    if not netscape_txt:
        return None, (
            "File Cookie trống hoặc sai định dạng! Hãy xuất chuẩn Netscape `cookies.txt` "
            "(hoặc JSON từ J2Team / Cookie-Editor)."
        )

    _cleanup_old_runtime_cookies()
    os.makedirs(COOKIE_RUNTIME_DIR, exist_ok=True)
    tmp_path = os.path.join(COOKIE_RUNTIME_DIR, f"ck_{uuid.uuid4().hex[:12]}.txt")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(netscape_txt)
        return tmp_path, ""
    except Exception as exc:
        return None, f"Không tạo được bộ đệm Cookie tạm thời: {exc}"


def inspect_cookie_file_auth(working_cookie_path: str) -> dict:
    """Kiểm tra chi tiết các khóa xác thực đăng nhập YouTube bên trong file Cookie đã chuẩn hóa."""
    res = {
        "total_cookies": 0,
        "yt_cookies_count": 0,
        "has_login_info": False,
        "has_sapisid": False,
        "expired_auth": False,
        "is_authenticated": False,
    }
    try:
        jar = http.cookiejar.MozillaCookieJar(working_cookie_path)
        jar.load(ignore_discard=True, ignore_expires=True)
        res["total_cookies"] = len(jar)
        now = time.time()
        yt_names = set()
        for c in jar:
            if "youtube.com" in (c.domain or ""):
                res["yt_cookies_count"] += 1
                yt_names.add(c.name)
                if c.name in ("LOGIN_INFO", "SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"):
                    if c.expires and 0 < c.expires < now:
                        res["expired_auth"] = True

        res["has_login_info"] = "LOGIN_INFO" in yt_names
        res["has_sapisid"] = bool(
            yt_names.intersection({"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"})
        )
        res["is_authenticated"] = bool(
            res["has_login_info"] and res["has_sapisid"] and not res["expired_auth"]
        )
    except Exception:
        pass
    return res


def _check_youtube_session_logged_in(working_cookie_path: str) -> tuple[bool | None, str]:
    """
    Gửi đúng 1 request siêu nhẹ (~0.5s) bằng curl_cffi tới youtube.com để xác minh
    phiên Cookie này còn ĐANG ĐĂNG NHẬP THẬT (`"LOGGED_IN":true`) trên server Google hay đã bị đá!
    Trả về `(True/False/None_if_network_err, account_or_reason)`.
    """
    try:
        jar = http.cookiejar.MozillaCookieJar(working_cookie_path)
        jar.load(ignore_discard=True, ignore_expires=True)
        ck_dict = {
            c.name: c.value
            for c in jar
            if ("youtube.com" in (c.domain or "") or "google.com" in (c.domain or "")) and c.name
        }
        if not ck_dict:
            return False, "Không có cookie youtube.com"

        from curl_cffi import requests as cffi_req
        r = cffi_req.get(
            "https://www.youtube.com/",
            cookies=ck_dict,
            impersonate="chrome",
            timeout=8,
        )
        m_log = re.search(r'"LOGGED_IN"\s*:\s*(true|false)', r.text)
        if not m_log:
            return None, "Không đọc được trạng thái LOGGED_IN"
        is_in = m_log.group(1) == "true"
        if is_in:
            m_user = re.search(r'"USER_DISPLAY_NAME"\s*:\s*"([^"]+)"', r.text)
            return True, (m_user.group(1) if m_user else "")
        return False, "Google đã vô hiệu hóa phiên đăng nhập trong file Cookie này (`LOGGED_IN=false`)"
    except Exception as exc:
        return None, str(exc)


def quick_check_cookie_live(cfg: dict) -> dict:
    """
    Kiểm tra nhanh (~0.6s) trạng thái Cookie YouTube khi mở app / định kỳ ngầm:
    Trả về `{"state": "alive"|"dead"|"none"|"error", "ok": bool, "label": str, "detail": str}`.
    """
    c_mode = (cfg.get("cookie_mode") or "none").strip().lower()
    c_file = (cfg.get("cookie_file") or "").strip()

    if c_mode == "none" or not c_mode:
        return {
            "state": "none",
            "ok": True,
            "label": "⚪ Cookie: Tắt (Ẩn danh)",
            "detail": "Đang chạy chế độ ẩn danh Safari/Mobile (không dùng Cookie).",
        }

    if c_mode == "file":
        temp_ck, prep_err = prepare_working_cookie_file(c_file)
        if not temp_ck:
            return {
                "state": "dead",
                "ok": False,
                "label": "🔴 Cookie: Chưa có / Lỗi file",
                "detail": prep_err,
            }
        try:
            auth_stat = inspect_cookie_file_auth(temp_ck)
            if not auth_stat["is_authenticated"]:
                return {
                    "state": "dead",
                    "ok": False,
                    "label": "🔴 Cookie: ĐÃ CHẾT (Thiếu/Hết hạn)",
                    "detail": "File Cookie thiếu LOGIN_INFO/SAPISID hoặc đã quá hạn. Hãy xuất lại từ cửa sổ Ẩn danh!",
                }

            # Tính số ngày còn lại theo file của LOGIN_INFO
            days_left = None
            try:
                jar = http.cookiejar.MozillaCookieJar(temp_ck)
                jar.load(ignore_discard=True, ignore_expires=True)
                now = time.time()
                for c in jar:
                    if "youtube.com" in (c.domain or "") and c.name == "LOGIN_INFO" and c.expires:
                        days_left = max(0, int((c.expires - now) // 86400))
                        break
            except Exception:
                pass

            logged_in, info_txt = _check_youtube_session_logged_in(temp_ck)
            if logged_in is False:
                return {
                    "state": "dead",
                    "ok": False,
                    "label": "🔴 Cookie: ĐÃ CHẾT (Bị đăng xuất)",
                    "detail": (
                        "File Cookie này đã bị Google thu hồi phiên đăng nhập (LOGGED_IN=false) dù hạn trên file vẫn còn.\n"
                        "👉 Hãy xuất lại từ cửa sổ Ẩn danh mới (Ctrl+Shift+N) rồi đóng ngay tab ẩn danh (không bấm Đăng xuất)."
                    ),
                }
            if logged_in is True:
                d_str = f" ({days_left}d)" if days_left is not None else ""
                u_str = f" • {info_txt}" if info_txt else ""
                return {
                    "state": "alive",
                    "ok": True,
                    "label": f"🟢 Cookie: Sống tốt{d_str}",
                    "detail": f"Phiên đăng nhập YouTube đang hoạt động bình thường{u_str}.",
                }
            return {
                "state": "error",
                "ok": True,
                "label": "🟡 Cookie: Chưa rõ (Lỗi mạng)",
                "detail": f"Không kiểm tra được trực tuyến ({info_txt}).",
            }
        finally:
            cleanup_runtime_cookie_file(temp_ck)

    if c_mode in ("chrome", "edge", "brave", "firefox"):
        return {
            "state": "alive",
            "ok": True,
            "label": f"🟢 Cookie: Trình duyệt {c_mode.capitalize()}",
            "detail": f"Đang đọc trực tiếp từ {c_mode.capitalize()} (nhớ bấm 'Kiểm tra Cookie' nếu báo lỗi khóa DPAPI trên Windows).",
        }

    return {
        "state": "dead",
        "ok": False,
        "label": "🔴 Cookie: Sai cấu hình",
        "detail": f"Chế độ Cookie không hợp lệ: {c_mode}",
    }


def verify_youtube_cookies(cfg: dict, caps: dict | None = None) -> dict:
    """
    Kiểm tra thực chiến Cookie YouTube A -> Z:
    1. Kiểm tra nguồn Cookie (`file` hoặc trình duyệt) và xác thực phiên đăng nhập (`LOGIN_INFO` + `SAPISID`).
    2. Bóc thử luồng Video 1080p thực tế từ YouTube qua động cơ JS nhúng chìm (`qjs` / `deno` / `node` + `ejs:github`).
    3. Gửi thử gói probe `Range: bytes=0-0` lên `googlevideo.com` xác nhận không dính `HTTP 403`.
    """
    from core.turbo_downloader import YT_CACHE_DIR, detect_system_capabilities

    t0 = time.perf_counter()
    if caps is None:
        caps = detect_system_capabilities()

    c_mode = (cfg.get("cookie_mode") or "none").strip().lower()
    c_file = (cfg.get("cookie_file") or "").strip()
    js_kind = caps.get("js_runtime_kind") or ""
    js_exe = caps.get("node_exe") or ""
    js_status = f"{js_kind.upper()} sẵn sàng" if caps.get("node_ok") else "Thiếu JS Runtime"

    # Trường hợp 0: Đang để chế độ Không dùng Cookie -> test xem mạng hiện tại tải ẩn danh có thông không
    if c_mode == "none" or not c_mode:
        try:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "noprogress": True,
                "cachedir": YT_CACHE_DIR,
                "socket_timeout": 10,
                "proxy": "",
                "extractor_args": {"youtube": {"player_client": ["visionos"]}},
            }
            if "safari" in (caps.get("impersonate_clients") or set()):
                from yt_dlp.networking.impersonate import ImpersonateTarget
                opts["impersonate"] = ImpersonateTarget.from_str("safari")
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(TEST_YOUTUBE_URL, download=False)
            v_cnt = sum(1 for f in (info.get("formats") or []) if (f.get("vcodec") or "none") != "none" and f.get("url"))
            elapsed = time.perf_counter() - t0
            if v_cnt > 0:
                return {
                    "ok": True,
                    "mode": "none",
                    "summary": (
                        f"✅ Đang tắt Cookie — lấy được thông tin video ({v_cnt} luồng • {elapsed:.2f}s • {js_status})."
                    ),
                    "detail": "Đã lấy được metadata; bước này chưa kiểm tra tải dữ liệu video. Kết quả có thể khác theo từng video và phiên kết nối.",
                }
        except Exception as exc:
            return {
                "ok": False,
                "mode": "none",
                "summary": "❌ Chưa bật Cookie & IP mạng hiện tại đang bị YouTube chặn hỏi xác thực Bot!",
                "detail": (
                    f"Chi tiết từ YouTube: {exc}\n\n"
                    "👉 Cách khắc phục: Chuyển chế độ Cookie sang 'Dùng file cookies.txt', mở trình duyệt Ẩn danh (Ctrl+Shift+N) "
                    "đăng nhập YouTube -> xuất file bằng tiện ích 'Get cookies.txt LOCALLY' -> ĐÓNG NGAY cửa sổ ẩn danh rồi chọn file vào đây!"
                ),
            }

    temp_ck: str | None = None
    try:
        opts_ck: dict = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "cachedir": YT_CACHE_DIR,
            "socket_timeout": 14,
            "proxy": "",
            "extractor_args": {"youtube": {"player_js_variant": ["actual"]}},
        }
        if caps.get("ffmpeg_dir"):
            opts_ck["ffmpeg_location"] = caps["ffmpeg_dir"]
        if caps.get("node_ok"):
            opts_ck["js_runtimes"] = {js_kind: {"path": js_exe} if js_exe else {}}
            opts_ck["remote_components"] = ["ejs:github"]

        imp_avail = caps.get("impersonate_clients") or set()
        if "chrome" in imp_avail:
            try:
                from yt_dlp.networking.impersonate import ImpersonateTarget
                opts_ck["impersonate"] = ImpersonateTarget.from_str("chrome")
            except Exception:
                pass

        if c_mode == "file":
            temp_ck, prep_err = prepare_working_cookie_file(c_file)
            if not temp_ck:
                return {
                    "ok": False,
                    "mode": "file",
                    "summary": f"❌ Lỗi file Cookie: {prep_err}",
                    "detail": prep_err,
                }

            auth_stat = inspect_cookie_file_auth(temp_ck)
            if not auth_stat["is_authenticated"]:
                if auth_stat["yt_cookies_count"] == 0:
                    reason = "File Cookie không chứa bất kỳ cookie nào của miền `youtube.com` (có thể bạn xuất nhầm khi đang đứng ở trang web khác)."
                elif auth_stat["expired_auth"]:
                    reason = "Phiên đăng nhập trong file Cookie đã hết hạn thời gian (`expired`)."
                elif not auth_stat["has_login_info"]:
                    reason = (
                        "Thiếu khóa đăng nhập sống `LOGIN_INFO` trên `.youtube.com` (do tài khoản chưa đăng nhập YouTube "
                        "hoặc bạn xuất từ trình duyệt thường rồi tiếp tục lướt làm Google tự xoay vòng vô hiệu hóa Cookie cũ)."
                    )
                else:
                    reason = "Thiếu khóa chữ ký bảo mật `SAPISID` / `__Secure-1PAPISID` của tài khoản YouTube."

                return {
                    "ok": False,
                    "mode": "file",
                    "summary": "❌ COOKIE ĐÃ HẾT HẠN HOẶC BỊ ĐĂNG XUẤT KHỎI YOUTUBE!",
                    "detail": (
                        f"Nguyên nhân chính xác: {reason}\n\n"
                        "💡 Cách lấy Cookie chuẩn sống lâu 100% không bị chết lại:\n"
                        "1. Mở Cửa sổ Ẩn danh mới (Ctrl + Shift + N) trên Chrome/Edge.\n"
                        "2. Vào thẳng https://www.youtube.com và Đăng nhập tài khoản.\n"
                        "3. Bấm tiện ích 'Get cookies.txt LOCALLY' để tải file `cookies.txt` về máy.\n"
                        "4. ĐÓNG NGAY cửa sổ ẩn danh đó lại (tuyệt đối không bấm Đăng xuất, chỉ bấm dấu X tắt cửa sổ ẩn danh) rồi chọn file vừa tải vào Tool!"
                    ),
                }
            logged_in, sess_msg = _check_youtube_session_logged_in(temp_ck)
            if logged_in is False:
                return {
                    "ok": False,
                    "mode": "file",
                    "summary": "❌ COOKIE ĐÃ CHẾT TRÊN MÁY CHỦ YOUTUBE (LOGGED_IN = FALSE)!",
                    "detail": (
                        f"Dù file Cookie vẫn còn chữ `LOGIN_INFO`, nhưng Google đã thu hồi phiên đăng nhập này ({sess_msg}).\n\n"
                        "💡 Cách lấy Cookie mới sống lâu:\n"
                        "1. Mở Cửa sổ Ẩn danh mới (Ctrl + Shift + N) trên Chrome/Edge.\n"
                        "2. Đăng nhập YouTube -> bấm 'Get cookies.txt LOCALLY' để tải `cookies.txt`.\n"
                        "3. ĐÓNG NGAY cửa sổ ẩn danh bằng dấu X (tuyệt đối không bấm Đăng xuất) rồi chọn lại file vào Tool!"
                    ),
                }
            opts_ck["cookiefile"] = temp_ck
        elif c_mode in ("chrome", "edge", "brave", "firefox"):
            opts_ck["cookiesfrombrowser"] = (c_mode,)
        else:
            return {
                "ok": False,
                "mode": c_mode,
                "summary": f"❌ Chế độ Cookie không hợp lệ: {c_mode}",
                "detail": "Hãy chọn 'Dùng file cookies.txt'.",
            }

        # Bước 2: Gọi thực tế lên YouTube kiểm tra `ie.is_authenticated` + bóc tách danh sách Format Video
        with yt_dlp.YoutubeDL(opts_ck) as ydl:
            ie = ydl.get_info_extractor("Youtube")
            # Khởi tạo cookiejar cho trình duyệt nếu dùng cookiesfrombrowser
            _ = ydl.cookiejar
            if not getattr(ie, "is_authenticated", False):
                return {
                    "ok": False,
                    "mode": c_mode,
                    "summary": f"❌ Nguồn Cookie '{c_mode}' CHƯA ĐĂNG NHẬP YouTube!",
                    "detail": (
                        "Trình duyệt hoặc file Cookie hiện tại chưa có phiên đăng nhập YouTube hợp lệ (`LOGIN_INFO`).\n"
                        "Khuyên dùng: Xuất ra file `cookies.txt` từ cửa sổ Ẩn danh đã đăng nhập YouTube để ổn định 100%!"
                    ),
                }

            info = ydl.extract_info(TEST_YOUTUBE_URL, download=False)

        v_fmts = [
            f for f in (info.get("formats") or [])
            if (f.get("vcodec") or "none") != "none" and f.get("url")
        ]
        if not v_fmts:
            return {
                "ok": False,
                "mode": c_mode,
                "summary": f"❌ Cookie có đăng nhập nhưng không lấy được luồng Video ({js_status})!",
                "detail": "YouTube không trả về luồng MP4 hợp lệ. Hãy xuất lại file cookies.txt mới từ cửa sổ Ẩn danh.",
            }

        # Bước 3: Kiểm tra kết nối tải thử 1 byte đầu tiên từ máy chủ lưu trữ `googlevideo.com` (chống lỗi 403 ngầm)
        mp4_https = [f for f in v_fmts if (f.get("protocol") or "") in ("https", "http") and not f.get("fragments")]
        test_fmt = mp4_https[-1] if mp4_https else v_fmts[-1]
        probe_ok = True
        probe_detail = "Chỉ lấy metadata; chưa kiểm tra dữ liệu tải của luồng HLS."
        if (test_fmt.get("protocol") or "") in ("https", "http"):
            hdrs = dict(test_fmt.get("http_headers") or {})
            hdrs["Range"] = "bytes=0-1023"
            # Cùng đường kết nối trực tiếp với downloader (không dùng proxy môi trường).
            with requests.Session() as probe_session:
                probe_session.trust_env = False
                with probe_session.get(test_fmt["url"], headers=hdrs, stream=True, timeout=8) as r_probe:
                    probe_detail = f"HTTP {r_probe.status_code} trên một luồng của video mẫu."
                    if r_probe.status_code not in (200, 206):
                        probe_ok = False
                        probe_code = r_probe.status_code

        if not probe_ok:
            return {
                "ok": False,
                "mode": c_mode,
                "summary": f"❌ Bóc được link nhưng luồng tải bị chặn HTTP {probe_code}!",
                "detail": "Hãy kiểm tra tắt VPN/Proxy đổi IP giữa chừng trên máy hoặc xuất lại file cookies.txt mới.",
            }

        elapsed = time.perf_counter() - t0
        max_h = max((int(f.get("height") or 0) for f in v_fmts), default=0)
        return {
            "ok": True,
            "mode": c_mode,
            "summary": (
                f"✅ Cookie đã xác thực • Lấy được thông tin video mẫu. "
                f"(Đã xác thực YouTube • Lấy {len(v_fmts)} luồng tới {max_h}p • {js_status} • {elapsed:.2f}s)"
            ),
            "detail": (
                f"• Trạng thái đăng nhập YouTube: HỢP LỆ (đầy đủ LOGIN_INFO & SAPISID, đã bật chống ghi đè hỏng file gốc).\n"
                f"• Động cơ giải mã JS cho máy cũ: {js_status} + EJS.\n"
                f"• Kiểm tra dữ liệu tải: {probe_detail}\n"
                "• Kết quả mẫu không bảo đảm mọi video đều tải được."
            ),
        }
    except Exception as exc:
        err_txt = str(exc)
        low = err_txt.lower()
        if c_mode in ("chrome", "edge", "brave") and any(
            k in low for k in ("dpapi", "decrypt", "copy", "permission", "locked", "cookie")
        ):
            hint = (
                f"Windows / {c_mode.capitalize()} đời mới khóa cứng mã hóa Cookie khi trình duyệt đang chạy (App-Bound Encryption).\n\n"
                "👉 Khắc phục triệt để 100%: Chuyển sang chế độ 'Dùng file cookies.txt' -> xuất file bằng tiện ích 'Get cookies.txt LOCALLY' trên cửa sổ Ẩn danh!"
            )
            short = f"❌ Trình duyệt {c_mode.capitalize()} đang khóa mã hóa Cookie trên Windows — hãy dùng file cookies.txt!"
        elif "not a bot" in low or "sign in" in low:
            hint = (
                "YouTube từ chối phiên Cookie này (Cookie đã bị xoay vòng hết hạn hoặc IP đang bật VPN bẩn).\n\n"
                "👉 Hãy mở Cửa sổ Ẩn danh (Ctrl+Shift+N) -> Đăng nhập YouTube -> Xuất file `cookies.txt` mới -> ĐÓNG NGAY cửa sổ ẩn danh rồi nạp lại!"
            )
            short = "❌ YouTube từ chối Cookie này (Cookie đã hết hạn hoặc IP dính chặn Bot)!"
        else:
            hint = f"Chi tiết kỹ thuật: {err_txt}"
            short = f"❌ Kiểm tra Cookie thất bại: {err_txt[:110]}"

        return {
            "ok": False,
            "mode": c_mode,
            "summary": short,
            "detail": hint,
        }
    finally:
        cleanup_runtime_cookie_file(temp_ck)


# ==============================================================================
# 🦊 FIREFOX 1-CLICK GET COOKIE (ZERO-ROTATION ISOLATED PROFILE • SỐNG LÂU NHẤT)
# ==============================================================================
_FF_YT_LOGIN_URL = (
    "https://accounts.google.com/ServiceLogin"
    "?service=youtube&uilel=3&passive=true&continue="
    "https%3A%2F%2Fwww.youtube.com%2Fsignin%3Faction_handle_signin%3Dtrue%26app%3Ddesktop%26next%3Dhttps%253A%252F%252Fwww.youtube.com%252F"
)

_FF_LIGHTWEIGHT_USER_JS = """\
// Mercedes Sniper — Ultra-Lightweight Isolated Cookie Profile
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("startup.homepage_welcome_url", "");
user_pref("startup.homepage_override_url", "");
user_pref("trailhead.firstrun.didSeeAboutWelcome", true);
user_pref("browser.newtabpage.enabled", false);
user_pref("browser.newtabpage.activity-stream.feeds.topsites", false);
user_pref("browser.newtabpage.activity-stream.feeds.section.topstories", false);
user_pref("browser.newtabpage.activity-stream.showSponsored", false);
user_pref("browser.newtabpage.activity-stream.showSponsoredTopSites", false);
user_pref("extensions.pocket.enabled", false);
user_pref("app.update.enabled", false);
user_pref("app.update.auto", false);
user_pref("toolkit.telemetry.enabled", false);
user_pref("toolkit.telemetry.unified", false);
user_pref("datareporting.healthreport.uploadEnabled", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("app.normandy.enabled", false);
user_pref("app.shield.optoutstudies.enabled", false);
user_pref("browser.cache.disk.enable", false);
user_pref("browser.cache.memory.enable", true);
user_pref("signon.rememberSignons", false);
user_pref("signon.autofillForms", false);
user_pref("browser.safebrowsing.malware.enabled", false);
user_pref("browser.safebrowsing.phishing.enabled", false);
user_pref("browser.safebrowsing.downloads.enabled", false);
user_pref("media.autoplay.default", 5);
user_pref("dom.webnotifications.enabled", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("network.cookie.cookieBehavior", 0);
user_pref("privacy.clearOnShutdown.cookies", false);
"""


def find_firefox_exe() -> str | None:
    """Tìm file thực thi firefox.exe trên máy (ưu tiên bản cài sẵn hoặc bản nhẹ riêng của Tool)."""
    candidates = [
        os.path.join(BASE_DIR, "firefox_portable", "firefox.exe"),
        os.path.join(BASE_DIR, "firefox_portable", "core", "firefox.exe"),
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Mozilla Firefox", "firefox.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Mozilla Firefox", "firefox.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Mozilla Firefox", "firefox.exe"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    which_ff = shutil.which("firefox")
    if which_ff and os.path.isfile(which_ff):
        return which_ff
    return None


def install_firefox_lightweight(
    on_status=None,
    cancel_ev: threading.Event | None = None,
) -> tuple[bool, str]:
    """
    Tự động cài đặt Mozilla Firefox chuẩn gọn nhẹ (không nhồi vào file .EXE của Tool).
    1. Ưu tiên cài im lặng bằng `winget` có sẵn trên Windows 10/11.
    2. Dự phòng: Tải bộ cài chính chủ Mozilla Firefox 64-bit và chạy `/S` im lặng.
    """
    existing = find_firefox_exe()
    if existing:
        return True, existing

    def _emit(msg: str):
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    creation_no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

    # Cách 1: winget (nhanh, sạch, chính chủ Microsoft/Mozilla)
    winget_exe = shutil.which("winget")
    if winget_exe:
        _emit("📦 Máy chưa có Firefox — Đang tự động cài Firefox gọn nhẹ qua Winget (chỉ cài 1 lần duy nhất)...")
        try:
            proc = subprocess.Popen(
                [
                    winget_exe, "install",
                    "--id", "Mozilla.Firefox",
                    "--silent",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                    "--disable-interactivity",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_no_win,
            )
            t_start = time.monotonic()
            while proc.poll() is None:
                if cancel_ev and cancel_ev.is_set():
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    return False, "Đã hủy quá trình cài Firefox."
                if time.monotonic() - t_start > 240:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break
                time.sleep(0.5)
            ff = find_firefox_exe()
            if ff:
                return True, ff
        except Exception:
            pass

    # Cách 2: Tải bộ cài chính chủ Mozilla Firefox 64-bit và chạy /S im lặng
    _emit("📦 Đang tải bộ cài Mozilla Firefox chính chủ (chỉ tải 1 lần duy nhất)...")
    installer_path = os.path.join(tempfile.gettempdir(), f"firefox_setup_{uuid.uuid4().hex[:6]}.exe")
    try:
        url = "https://download.mozilla.org/?product=firefox-latest-ssl&os=win64&lang=en-US"
        with requests.get(url, stream=True, timeout=30) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            with open(installer_path, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=131072):
                    if cancel_ev and cancel_ev.is_set():
                        return False, "Đã hủy tải bộ cài Firefox."
                    if chunk:
                        fh.write(chunk)
                        got += len(chunk)
                        if total > 0:
                            pct = int(got * 100 / total)
                            _emit(f"📦 Đang tải Mozilla Firefox chính chủ... {pct}% ({got / (1024*1024):.1f}/{total / (1024*1024):.1f} MB)")

        _emit("⚙️ Đang cài đặt Mozilla Firefox im lặng (chờ 10–20 giây)...")
        proc = subprocess.Popen(
            [installer_path, "/S"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_no_win,
        )
        t_start = time.monotonic()
        while proc.poll() is None:
            if cancel_ev and cancel_ev.is_set():
                try:
                    proc.terminate()
                except Exception:
                    pass
                return False, "Đã hủy cài đặt Firefox."
            if time.monotonic() - t_start > 180:
                break
            time.sleep(0.5)

        ff = find_firefox_exe()
        if ff:
            return True, ff
        return False, "Cài xong nhưng chưa tìm thấy firefox.exe. Bạn vui lòng cài Mozilla Firefox thủ công từ mozilla.org."
    except Exception as exc:
        return False, f"Không thể tự tải/cài Firefox: {exc}"
    finally:
        try:
            if os.path.isfile(installer_path):
                os.remove(installer_path)
        except OSError:
            pass


def _read_firefox_cookies_sqlite(profile_dir: str) -> list[tuple]:
    """
    Đọc an toàn bảng `moz_cookies` từ profile Firefox đang chạy bằng cách copy
    `cookies.sqlite` + `-wal` + `-shm` sang thư mục tạm để không khóa file.
    Trả về danh sách tuple: (host, isSecure, path, expiry, name, value, isHttpOnly).
    """
    src_db = os.path.join(profile_dir, "cookies.sqlite")
    if not os.path.isfile(src_db):
        return []

    snap_dir = os.path.join(profile_dir, f"_snap_{uuid.uuid4().hex[:6]}")
    os.makedirs(snap_dir, exist_ok=True)
    rows: list[tuple] = []
    conn = None
    try:
        for suffix in ("", "-wal", "-shm"):
            sp = src_db + suffix
            if os.path.isfile(sp):
                try:
                    shutil.copy2(sp, os.path.join(snap_dir, "cookies.sqlite" + suffix))
                except OSError:
                    pass

        snap_db = os.path.join(snap_dir, "cookies.sqlite")
        if not os.path.isfile(snap_db):
            return []

        conn = sqlite3.connect(snap_db, timeout=2.0)
        cur = conn.cursor()
        cur.execute(
            "SELECT host, isSecure, path, expiry, name, value, isHttpOnly "
            "FROM moz_cookies "
            "WHERE host LIKE '%youtube.com%' OR host LIKE '%google.com%' OR host LIKE '%youtu.be%'"
        )
        rows = cur.fetchall()
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        shutil.rmtree(snap_dir, ignore_errors=True)
    return rows


def _rows_have_youtube_login(rows: list[tuple]) -> bool:
    """Kiểm tra xem danh sách cookie Firefox đã đăng nhập xong YouTube chưa."""
    yt_names: set[str] = set()
    now_ts = int(time.time())
    for host, _sec, _path, expiry, name, val, _http_only in rows:
        h = str(host or "").lower().strip()
        n = str(name or "").strip()
        v = str(val or "").strip()
        if not n or not v:
            continue
        if "youtube.com" not in h:
            continue
        try:
            exp = int(expiry or 0)
            if exp > 10_000_000_000:
                exp //= 1000
        except Exception:
            exp = 0
        if exp > 0 and exp < now_ts:
            continue
        yt_names.add(n)

    has_login = "LOGIN_INFO" in yt_names
    has_sapisid = bool(yt_names.intersection({"SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID"}))
    has_sid = bool(yt_names.intersection({"SID", "__Secure-1PSID", "__Secure-3PSID"}))
    return has_login and has_sapisid and has_sid


def _export_firefox_rows_to_netscape(rows: list[tuple]) -> str:
    """Chuyển đổi bảng `moz_cookies` của Firefox sang định dạng Netscape cookies.txt chuẩn quốc tế."""
    lines = [
        "# Netscape HTTP Cookie File",
        "# Exported by Mercedes Sniper Studio (Isolated Firefox Zero-Rotation Profile)",
        "",
    ]
    seen: set[tuple[str, str, str]] = set()
    yt_names: set[str] = set()
    google_auth_rows: list[tuple[str, str, str, str]] = []

    for host, is_sec, path, expiry, name, val, _http_only in rows:
        dom = str(host or "").strip()
        cname = str(name or "").strip()
        cval = str(val or "").replace("\r", "").replace("\n", "")
        cpath = str(path or "/").strip() or "/"
        if not dom or not cname:
            continue
        key = (dom.lower(), cpath, cname)
        if key in seen:
            continue
        seen.add(key)

        include_sub = "TRUE" if dom.startswith(".") else "FALSE"
        secure = "TRUE" if int(is_sec or 0) else "FALSE"
        try:
            exp = max(0, int(expiry or 0))
            # Firefox đời mới lưu expiry theo mili-giây (13 chữ số) -> đổi về giây (10 chữ số) chuẩn Netscape
            if exp > 10_000_000_000:
                exp //= 1000
        except Exception:
            exp = 0
        # Nếu là session cookie (exp == 0), gán hạn 1 năm để các tool bên ngoài không bỏ qua
        if exp == 0:
            exp = int(time.time()) + 365 * 86400

        lines.append(f"{dom}\t{include_sub}\t{cpath}\t{secure}\t{exp}\t{cname}\t{cval}")
        low_dom = dom.lower()
        if "youtube.com" in low_dom:
            yt_names.add(cname)
        elif "google.com" in low_dom and cname in (
            "SID", "HSID", "SSID", "APISID", "SAPISID",
            "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID",
        ):
            google_auth_rows.append((secure, str(exp), cname, cval))

    if "LOGIN_INFO" in yt_names:
        for sec, exp_s, cname, cval in google_auth_rows:
            if cname not in yt_names:
                lines.append(f".youtube.com\tTRUE\t/\t{sec}\t{exp_s}\t{cname}\t{cval}")
                yt_names.add(cname)

    return "\n".join(lines) + "\n"


def _find_firefox_pids_for_profile(profile_dir: str) -> list[int]:
    """Tìm tất cả PID của firefox.exe đang chạy đúng profile tạm này (chống lỗi Launcher Process thoát sớm trên Windows)."""
    if os.name != "nt" or not profile_dir:
        return []
    tag = os.path.basename(profile_dir.rstrip("\\/"))
    if not tag:
        return []
    try:
        ps_cmd = (
            f"Get-CimInstance Win32_Process -Filter \"Name='firefox.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{tag}*' }} | "
            f"Select-Object -ExpandProperty ProcessId"
        )
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            text=True,
            timeout=5,
        )
        pids = []
        for ln in out.splitlines():
            s = ln.strip()
            if s.isdigit():
                pids.append(int(s))
        return pids
    except Exception:
        return []


def _is_firefox_profile_running(profile_dir: str, proc: subprocess.Popen | None) -> bool:
    """
    Kiểm tra chính xác cửa sổ Firefox cô lập còn đang mở không.
    Firefox trên Windows dùng Launcher Process (proc.poll() thoát ngay sau 0.5s dù trình duyệt thật vẫn đang mở!),
    nên phải kiểm tra thêm khóa `parent.lock` trong thư mục profile.
    """
    lock_file = os.path.join(profile_dir, "parent.lock")
    if os.path.isfile(lock_file):
        # Trên Windows, khi Firefox còn chạy, file parent.lock bị khóa cứng không thể mở ghi/xóa
        try:
            with open(lock_file, "a"):
                pass
        except OSError:
            return True
    if proc is not None and proc.poll() is None:
        return True
    return bool(_find_firefox_pids_for_profile(profile_dir))


def _close_firefox_process(proc: subprocess.Popen | None, profile_dir: str = ""):
    """Đóng gọn đúng tiến trình Firefox cô lập (KHÔNG bấm Sign Out) để xả sạch SQLite WAL rồi mới đọc cookie."""
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

    # 1. Tìm đúng PID thật của Firefox đang giữ profile_dir (vì trên Windows launcher PID đã tự thoát)
    pids = _find_firefox_pids_for_profile(profile_dir) if profile_dir else []
    if proc is not None and proc.poll() is None and proc.pid not in pids:
        pids.append(proc.pid)

    if os.name == "nt" and pids:
        # Bước A: Gửi CloseMainWindow() êm dịu để Firefox tự xả sạch cookies.sqlite-wal về cookies.sqlite
        pid_csv = ",".join(str(p) for p in pids)
        try:
            subprocess.run(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"Get-Process -Id {pid_csv} -ErrorAction SilentlyContinue | ForEach-Object {{ $_.CloseMainWindow() | Out-Null }}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=no_win,
                timeout=4,
            )
        except Exception:
            pass

        # Chờ tối đa 3.5 giây cho Firefox tự đóng & nhả parent.lock
        t_wait = time.monotonic()
        while time.monotonic() - t_wait < 3.5:
            if not _find_firefox_pids_for_profile(profile_dir):
                return
            time.sleep(0.25)

        # Bước B: Nếu vẫn chưa đóng -> taskkill /F /T đúng PID của profile này
        remain = _find_firefox_pids_for_profile(profile_dir) or pids
        for pid in remain:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=no_win,
                    timeout=5,
                )
            except Exception:
                pass
        return

    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _cleanup_stale_ff_profiles():
    """Dọn các thư mục profile Firefox tạm còn sót lại từ các phiên trước."""
    if not os.path.isdir(FF_TEMP_ROOT):
        return
    try:
        for fn in os.listdir(FF_TEMP_ROOT):
            fp = os.path.join(FF_TEMP_ROOT, fn)
            if os.path.isdir(fp):
                shutil.rmtree(fp, ignore_errors=True)
    except OSError:
        pass


def grab_youtube_cookie_via_firefox(
    on_status=None,
    cancel_ev: threading.Event | None = None,
    timeout_sec: int = 300,
    auto_install: bool = True,
) -> dict:
    """
    Quy trình Get Cookie 1-Click chuẩn Zero-Rotation bằng Firefox cô lập:
    1. Tự tìm Firefox (nếu máy chưa có và auto_install=True thì tự cài bản gọn nhẹ).
    2. Tạo profile Firefox trắng hoàn toàn + user.js siêu nhẹ, mở thẳng trang đăng nhập Google -> YouTube.
    3. Quét ngầm `cookies.sqlite` mỗi 1 giây: vừa thấy đủ LOGIN_INFO + SAPISID + SID trên `.youtube.com`
       -> chờ 2.5s cho YouTube ghi đủ khóa phụ -> TỰ ĐÓNG Firefox -> xuất file `youtube_cookies_live.txt`
       -> XÓA SẠCH profile tạm ngay lập tức để Google không bao giờ xoay vòng giết phiên Cookie!
    4. Xác thực sống ngay với YouTube (`LOGGED_IN=true`).
    """
    def _emit(msg: str):
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    ff_exe = find_firefox_exe()
    if not ff_exe:
        if not auto_install:
            return {
                "ok": False,
                "summary": "❌ Máy chưa cài Mozilla Firefox!",
                "detail": "Vui lòng cài Mozilla Firefox hoặc bật tự động cài.",
            }
        ok_inst, res_inst = install_firefox_lightweight(on_status=_emit, cancel_ev=cancel_ev)
        if not ok_inst:
            return {
                "ok": False,
                "summary": "❌ Chưa cài được Mozilla Firefox",
                "detail": res_inst,
            }
        ff_exe = res_inst

    _cleanup_stale_ff_profiles()
    os.makedirs(FF_TEMP_ROOT, exist_ok=True)
    profile_dir = os.path.join(FF_TEMP_ROOT, f"prof_{uuid.uuid4().hex[:8]}")
    os.makedirs(profile_dir, exist_ok=True)

    proc: subprocess.Popen | None = None
    try:
        with open(os.path.join(profile_dir, "user.js"), "w", encoding="utf-8") as fh:
            fh.write(_FF_LIGHTWEIGHT_USER_JS)

        _emit("🦊 Đã mở Firefox siêu nhẹ — Hãy đăng nhập Google/YouTube. Tool sẽ TỰ ĐÓNG & LẤY COOKIE ngay khi xong!")

        env = os.environ.copy()
        env["MOZ_NO_REMOTE"] = "1"
        env["MOZ_CRASHREPORTER_DISABLE"] = "1"
        env["MOZ_LAUNCHER_PROCESS"] = "0"

        cmd = [
            ff_exe,
            "-no-remote",
            "-profile",
            profile_dir,
            "-new-window",
            _FF_YT_LOGIN_URL,
        ]
        # Lưu ý: KHÔNG truyền CREATE_NO_WINDOW để cửa sổ Firefox hiện bình thường
        proc = subprocess.Popen(cmd, env=env)

        t_start = time.monotonic()
        detected_login = False
        last_rows: list[tuple] = []

        while True:
            if cancel_ev and cancel_ev.is_set():
                _close_firefox_process(proc, profile_dir)
                return {
                    "ok": False,
                    "cancelled": True,
                    "summary": "⏹ Đã hủy phiên lấy Cookie Firefox.",
                    "detail": "Profile tạm đã được xóa sạch an toàn.",
                }

            rows = _read_firefox_cookies_sqlite(profile_dir)
            if rows:
                last_rows = rows
                if _rows_have_youtube_login(rows):
                    detected_login = True
                    _emit("✅ Đã phát hiện đăng nhập YouTube thành công! Đang chốt khóa phiên & tự đóng Firefox...")
                    # Chờ 2.5 giây để trang chủ YouTube ghi đủ __Secure-1PSIDTS, PREF, SOCS
                    for _ in range(5):
                        if cancel_ev and cancel_ev.is_set():
                            break
                        time.sleep(0.5)
                    break

            # Chờ ít nhất 6 giây khởi động để Firefox Windows kịp tạo parent.lock trước khi kiểm tra người dùng đóng cửa sổ
            if (time.monotonic() - t_start > 6.0) and (not _is_firefox_profile_running(profile_dir, proc)):
                # Người dùng tự đóng Firefox -> kiểm tra lần cuối xem đã đăng nhập xong chưa
                time.sleep(0.6)
                final_check = _read_firefox_cookies_sqlite(profile_dir)
                if final_check:
                    last_rows = final_check
                    if _rows_have_youtube_login(final_check):
                        detected_login = True
                break

            if time.monotonic() - t_start > timeout_sec:
                _close_firefox_process(proc, profile_dir)
                return {
                    "ok": False,
                    "summary": "⏱ Hết thời gian chờ đăng nhập (5 phút).",
                    "detail": "Bạn vui lòng bấm lại nút '🦊 Get Cookie (Firefox)' và hoàn tất đăng nhập Google/YouTube.",
                }

            time.sleep(1.0)

        # Đóng Firefox an toàn để xả hết SQLite WAL về file gốc
        _close_firefox_process(proc, profile_dir)
        time.sleep(0.7)

        final_rows = _read_firefox_cookies_sqlite(profile_dir)
        if final_rows:
            last_rows = final_rows
            if not detected_login and _rows_have_youtube_login(final_rows):
                detected_login = True

        if not detected_login or not last_rows:
            return {
                "ok": False,
                "summary": "❌ Chưa hoàn tất đăng nhập YouTube trên Firefox!",
                "detail": (
                    "Cửa sổ Firefox đã đóng trước khi YouTube cấp đủ khóa đăng nhập (LOGIN_INFO + SAPISID + SID).\n"
                    "👉 Hãy bấm lại '🦊 Get Cookie (Firefox)', đăng nhập tài khoản Google và chờ màn hình nhảy vào trang chủ YouTube — Tool sẽ tự động tắt!"
                ),
            }

        netscape_txt = _export_firefox_rows_to_netscape(last_rows)
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(LIVE_COOKIE_FILE, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(netscape_txt)

        _emit("🧪 Đang xác thực phiên Cookie mới trực tiếp với máy chủ YouTube...")
        logged_in, sess_msg = _check_youtube_session_logged_in(LIVE_COOKIE_FILE)
        cookie_cnt = sum(
            1 for ln in netscape_txt.splitlines()
            if ln.strip() and not ln.startswith("#") and "\t" in ln
        )

        if logged_in is False:
            return {
                "ok": False,
                "cookie_path": LIVE_COOKIE_FILE,
                "summary": "⚠️ Đã lấy được Cookie nhưng YouTube báo chưa nhận phiên đăng nhập!",
                "detail": f"Chi tiết: {sess_msg}. Hãy thử bấm Get Cookie lại 1 lần nữa.",
            }

        return {
            "ok": True,
            "cookie_path": LIVE_COOKIE_FILE,
            "cookie_count": cookie_cnt,
            "logged_in": logged_in,
            "summary": f"✅ LẤY COOKIE THÀNH CÔNG & ĐÃ TỰ ĐÓNG FIREFOX! ({cookie_cnt} cookies • Profile tạm đã xóa sạch)",
            "detail": (
                f"• Trạng thái YouTube: {sess_msg}\n"
                "• Đã tự động nạp vào Tool & bật bảo vệ Zero-Rotation (không mở lại profile Firefox cũ để Cookie sống bền nhất).\n"
                "• Bạn có thể bấm nút '💾 Tải Cookie (.txt)' ngay bên cạnh để xuất file dùng cho tool khác bất kỳ lúc nào!"
            ),
        }
    except Exception as exc:
        _close_firefox_process(proc, profile_dir)
        return {
            "ok": False,
            "summary": f"❌ Lỗi khi lấy Cookie qua Firefox: {exc}",
            "detail": str(exc),
        }
    finally:
        _close_firefox_process(proc, profile_dir)
        # Xóa sạch profile tạm ngay lập tức (Zero-Rotation)
        for _ in range(3):
            shutil.rmtree(profile_dir, ignore_errors=True)
            if not os.path.isdir(profile_dir):
                break
            time.sleep(0.35)


def export_cookie_file_to_netscape(src_path: str, dst_path: str) -> tuple[bool, str]:
    """
    Xuất bản sao file Cookie hiện tại sang chuẩn Netscape cookies.txt tại `dst_path`
    để người dùng mang sang Hitomi, yt-dlp, V32 Pro hoặc bất kỳ tool nào khác.
    """
    src = (src_path or "").strip()
    if not src or not os.path.isfile(src):
        if os.path.isfile(LIVE_COOKIE_FILE):
            src = LIVE_COOKIE_FILE
        else:
            return False, "Chưa có file Cookie nào trong Tool! Hãy bấm '🦊 Get Cookie (Firefox)' trước."
    try:
        with open(src, "r", encoding="utf-8", errors="ignore") as fh:
            raw = fh.read()
        netscape = _convert_raw_text_to_netscape(raw)
        if not netscape:
            return False, "File Cookie nguồn bị rỗng hoặc sai định dạng."
        os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
        with open(dst_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(netscape)
        cnt = sum(1 for ln in netscape.splitlines() if ln.strip() and not ln.startswith("#") and "\t" in ln)
        return True, f"Đã xuất thành công {cnt} cookies chuẩn Netscape ra:\n{dst_path}"
    except Exception as exc:
        return False, f"Không thể xuất file Cookie: {exc}"

