"""Isolated background OCR pipeline: concurrent streaming download + live video OCR + immediate fire-first dispatch.

PATCH_MARKER_2026-12-02-v14.1-fix-xx88-pillgrid-name-and-xx8-step
Thay đổi chính:
- Vừa tải vừa OCR song song (streaming): tải theo hàng đợi chunk ưu tiên từ đầu file
  (head-first sliding window) qua các Media-DC channel tách biệt (nếu client hỗ trợ),
  tránh tranh chấp băng thông với socket chính Telegram. Tự mở sẵn Media-DC lúc khởi động
  theo biến MEDIA_DC_PREWARM.
- Tự kiểm tra hộp MP4 (ftyp/mdat/moov): nếu moov nằm cuối file thì ưu tiên tải khối moov
  ngay lập tức để OpenCV mở đọc được khung hình trong khi phần còn lại vẫn đang tải.
- Trả lại làn Media-DC khỏe về kho (release) cả khi OCR dừng sớm (early stop) nếu không có
  RPC dở dang, tránh mất 4-5s bắt tay lại DC1 ở video kế tiếp.
- Dùng chunk 256KB cho video >=1MB tải từ DC xa (giảm một nửa số vòng RTT tới DC1) trong khi
  giữ chunk 128KB cho file nhỏ <1MB.
- Nạp sẵn + chạy suy luận mồi RapidOCR trên toàn bộ luồng pool OCR (cả luồng chung và luồng
  riêng XX8) ngay khi khởi động để ảnh/video đầu tiên không bị khựng khởi tạo ONNX.
- XX88 (`xx88code.com`): chỉ bắt chuỗi chứa ký tự đặc biệt rồi xóa sạch dấu trước khi bắn,
  dùng `_XX88PillGrid` cắt trực tiếp 10 ô trắng độ phân giải gốc bỏ qua `text_det`.
- Mỗi site có hàng đợi riêng. XX8 giữ executor riêng và cắt cứng mốc 15s đầu (bỏ 15s lặp);
  dùng `_XX8FastPillGrid` tự định vị lưới 20 ô (5×4 hoặc 4×5, trái/phải, hồng/trắng viền hồng)
  và chỉ gọi `text_rec` theo lô trên các ô đang hiển thị chữ chưa xác nhận.
- Tua nhanh x2 toàn cục (`OCR_VIDEO_SPEED_MULTIPLIER=2.0`) cho toàn bộ site.
"""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import sys
from dataclasses import dataclass, field
import logging
import os
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
from pathlib import Path
import re
import struct
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlparse

from telethon import errors as tg_errors

from config import Config
from code_validator import CodeValidator


# This module was supplied from the package-based V3 tree.  The project in
# this repository is intentionally flat, so keep the pipeline self-contained
# instead of recreating fake ``core``/``ocr`` packages around it.
MIRROR_VIDEO_MUTE_IDS: frozenset[int] = frozenset()


@dataclass(slots=True)
class OCRPipelineSettings:
    """Small settings view required by :class:`MediaOCRService`."""

    max_concurrent_ocr: int
    default_code_max_age_sec: float
    max_ocr_video_mb: float
    sites: dict[str, dict[str, Any]]


def _cfg_domain(cfg: dict[str, Any] | None) -> str:
    if not isinstance(cfg, dict):
        return ""
    raw = str(cfg.get("domain") or cfg.get("url") or "").strip().lower()
    if "://" in raw:
        raw = urlparse(raw).hostname or raw
    else:
        raw = raw.split("/", 1)[0]
    return raw.removeprefix("www.").strip(".")


def build_ocr_settings(config_cls: type = Config) -> OCRPipelineSettings:
    """Adapt the existing flat ``Config`` without duplicating configuration."""
    default_age = max(1.0, float(getattr(config_cls, "CODE_MAX_AGE_SECONDS", 120.0)))
    sites: dict[str, dict[str, Any]] = {}
    for cfg in (getattr(config_cls, "CHANNEL_CONFIG", {}) or {}).values():
        if cfg.get("enabled", True) is False:
            continue
        domain = _cfg_domain(cfg)
        if domain:
            sites.setdefault(domain, {})["code_max_age_sec"] = float(
                cfg.get("code_max_age_sec", default_age)
            )
    return OCRPipelineSettings(
        max_concurrent_ocr=max(1, int(getattr(config_cls, "MAX_CONCURRENT_OCR", 2))),
        default_code_max_age_sec=default_age,
        max_ocr_video_mb=max(
            1.0,
            float(
                os.getenv("MAX_OCR_VIDEO_MB")
                or getattr(config_cls, "MAX_OCR_VIDEO_MB", 35.0)
            ),
        ),
        sites=sites,
    )


# Retained as a type alias for the original constructor annotation.
Settings = OCRPipelineSettings


def site_tag(domain: str) -> str:
    domain = str(domain or "").lower().removeprefix("www.").strip(".")
    labels = {
        "xx88code.com": "XX88",
        "rr88live02.com": "RR88",
        "gg88live.tv": "GG88",
        "livemm88.net": "MM88",
        "tangquaqq88.com": "QQ88",
        "hi88-freecode.pages.dev": "HI88",
        "llwincode.com": "LLWIN",
        "s8.codes": "S8",
        "getcodexx8bonus.pages.dev": "XX8",
        "v79code.com": "V79",
        "e39code.com": "E39",
        "b33code.net": "B33",
        "codecm88.com": "CM88",
        "code78k.online": "78WIN",
        "f168km.info": "F168",
        "fly88code.com": "FLY88",
        "f8bet9.co": "F8BET",
    }
    return labels.get(domain, domain.split(".", 1)[0].upper() or "SYSTEM")


_URGENT_SPOILER_UNTIL: float = 0.0


def mark_urgent_spoiler_active(seconds: float = 3.0) -> None:
    """Báo luồng OCR nhường CPU/GIL ngay khi có mã spoiler mới về."""
    global _URGENT_SPOILER_UNTIL
    until = time.monotonic() + max(0.2, float(seconds))
    if until > _URGENT_SPOILER_UNTIL:
        _URGENT_SPOILER_UNTIL = until


def _is_urgent_dispatch_active() -> bool:
    return time.monotonic() < _URGENT_SPOILER_UNTIL


def _ocr_extract_media(message: Any) -> tuple[Any | None, Any | None]:
    """Lấy (document, photo) từ message thường hoặc message.rich_message (Telegram Layer 228+)."""
    if message is None:
        return None, None
    doc = getattr(message, "document", None)
    photo = getattr(message, "photo", None)
    if doc is None or photo is None:
        media = getattr(message, "media", None)
        if media is not None:
            if doc is None:
                doc = getattr(media, "document", None)
            if photo is None:
                photo = getattr(media, "photo", None)
    if doc is not None or photo is not None:
        return doc, photo
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return None, None
    docs = list(getattr(rich, "documents", None) or ())
    photos = list(getattr(rich, "photos", None) or ())
    for block in (getattr(rich, "blocks", None) or ()):
        vid_id = getattr(block, "video_id", None)
        if vid_id is not None:
            for d in docs:
                if getattr(d, "id", None) == vid_id:
                    return d, None
        pid = getattr(block, "photo_id", None)
        if pid is not None:
            for p in photos:
                if getattr(p, "id", None) == pid:
                    return None, p
    if docs:
        return docs[0], None
    if photos:
        return None, photos[0]
    return None, None


def _ocr_walk_rich_spoilers(node: Any, out: list[str]) -> None:
    if node is None:
        return
    tname = type(node).__name__
    if tname == "TextSpoiler":
        def _plain(n: Any) -> str:
            if n is None:
                return ""
            if isinstance(n, str):
                return n
            tn = type(n).__name__
            if tn == "TextPlain":
                return str(getattr(n, "text", "") or "")
            if tn == "TextConcat":
                return "".join(_plain(c) for c in (getattr(n, "texts", None) or ()))
            return _plain(getattr(n, "text", None))
        val = _plain(getattr(node, "text", None)).strip()
        if val:
            out.append(val)
        return
    for attr in ("texts", "blocks", "items", "rows", "cells", "buttons"):
        for child in (getattr(node, attr, None) or ()):
            _ocr_walk_rich_spoilers(child, out)
    for attr in ("text", "title", "caption", "credit", "cover"):
        sub = getattr(node, attr, None)
        if sub is not None and sub is not node:
            _ocr_walk_rich_spoilers(sub, out)


def extract_spoilers_utf16(message: Any, _domain: str = "") -> list[str]:
    """Return Telegram spoiler spans (UTF-16 entities + RichMessage TextSpoiler)."""
    found: list[str] = []
    text = str(getattr(message, "message", None) or getattr(message, "text", None) or "")
    if text:
        raw = text.encode("utf-16-le")
        for entity in getattr(message, "entities", None) or ():
            if type(entity).__name__ != "MessageEntitySpoiler":
                continue
            start = max(0, int(getattr(entity, "offset", 0) or 0)) * 2
            end = start + max(0, int(getattr(entity, "length", 0) or 0)) * 2
            value = raw[start:end].decode("utf-16-le", errors="ignore").strip()
            if value:
                found.append(value)
    rich = getattr(message, "rich_message", None)
    if rich is not None:
        _ocr_walk_rich_spoilers(rich, found)
    return found


def extract_text_codes(
    text: str, domain: str, *, require_alnum_mix: bool = False, source: str = "image_ocr"
) -> list[str]:
    """Validate OCR tokens through the project's existing validator."""
    accepted: list[str] = []
    for token in re.findall(r"[A-Za-z0-9]{6,15}", str(text or "")):
        if require_alnum_mix and not (
            any(ch.isalpha() for ch in token) and any(ch.isdigit() for ch in token)
        ):
            continue
        verdict = CodeValidator.validate_code(
            token, target_url="https://" + str(domain or ""), source=source
        )
        if verdict.get("valid"):
            accepted.append(str(verdict.get("clean_code") or token))
    return accepted


class ChunkSchedule:
    """Event-loop-owned chunk scheduler with bounded retry and prioritization."""

    def __init__(self, total_chunks: int, max_attempts: int = 1):
        self.total_chunks = max(0, int(total_chunks))
        self.max_attempts = max(1, int(max_attempts))
        self.finished = asyncio.Event()
        self._pending = deque(range(self.total_chunks))
        self._queued = set(range(self.total_chunks))
        self._inflight: set[int] = set()
        self._done: set[int] = set()
        self._attempts: dict[int, int] = {}
        self._aborted = False
        self._lock = asyncio.Lock()
        self._available = asyncio.Event()
        if self._pending:
            self._available.set()
        if self.total_chunks == 0:
            self.finished.set()

    async def take(self) -> tuple[int, int] | None:
        while True:
            async with self._lock:
                if self._aborted or self.finished.is_set():
                    return None
                while self._pending:
                    idx = self._pending.popleft()
                    self._queued.discard(idx)
                    if idx in self._done or idx in self._inflight:
                        continue
                    self._inflight.add(idx)
                    attempt = self._attempts.get(idx, 0) + 1
                    self._attempts[idx] = attempt
                    return idx, attempt
                self._available.clear()
            await self._available.wait()

    def retry(self, idx: int) -> bool:
        self._inflight.discard(idx)
        if self._aborted or idx in self._done:
            return False
        if self._attempts.get(idx, 0) >= self.max_attempts:
            return False
        if idx not in self._queued:
            self._pending.appendleft(idx)
            self._queued.add(idx)
            self._available.set()
        return True

    def prioritize(self, indices: list[int]) -> None:
        wanted = [
            idx for idx in indices
            if 0 <= idx < self.total_chunks
            and idx not in self._done
            and idx not in self._inflight
        ]
        for idx in reversed(wanted):
            if idx in self._queued:
                try:
                    self._pending.remove(idx)
                except ValueError:
                    pass
            self._pending.appendleft(idx)
            self._queued.add(idx)
        if wanted:
            self._available.set()

    def complete(self, idx: int) -> None:
        self._inflight.discard(idx)
        self._done.add(idx)
        self._queued.discard(idx)
        try:
            self._pending.remove(idx)
        except ValueError:
            pass
        if len(self._done) >= self.total_chunks:
            self.finished.set()
        self._available.set()

    def abort(self) -> None:
        self._aborted = True
        self.finished.set()
        self._available.set()

_MAX_OCR_VIDEO_WIDTH = 1024
_SPLIT_RE = re.compile(r"[\s,;|:]+")
_TIME_TOKEN_RE = re.compile(r"^[0-9O]{1,2}H(?:[0-9O]{2})?[0-9O]{1,2}H(?:[0-9O]{2})?$")
_CASE_SENSITIVE_DOMAINS = ("qq88", "xx8bonus", "s8.codes", "code78k", "f168km", "fly88code", "f8bet9")
_PROMO_JUNK_RE = re.compile(r"^(?:NAP\d{2,4}[A-Z]?|KM\d{2,4}[A-Z]?)$")
_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]+")
_RAW_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{6,12}$")
_STRIP_CHARS = " \t\r\n.,:;!?\"'()[]{}*"

# Từ banner hay bị OCR đọc thành token toàn chữ; chỉ chặn khi token toàn chữ (mã thật qua validator)
_OCR_BANNER_WORDS = frozenset((
    "DANGKY", "DANGNHAP", "NHANCODE", "KHUYENMAI", "TRANGCHU", "FANPAGE",
    "YOUTUBE", "FACEBOOK", "TIKTOK", "TELEGRAM", "HOTLINE", "SUPPORT",
    "LIVESTREAM", "MINIGAME", "GIFTCODE", "TAIKHOAN", "CHAMSOC", "HOIDAP",
    "SUKIEN", "THUONG", "QUATANG", "MIENPHI", "CODEFREE", "CAPTCHA",
))
# Chuỗi banner dính liền trong token (VD BAOHIEM50, NHANHCHONG)
_OCR_BANNER_SUBSTRINGS = (
    "BAOHIEM", "CHIENTHANG", "UUDAI", "DINHCAO", "CASINO", "NHANHCHONG",
    "HANGTUAN", "BANCHOI", "BANCOTIEN", "COTIEN", "RUTNHANH", "SATNUT",
    "ABCVIP", "NOHUBANCA", "NAPRUT", "NHAN58K", "HAN58K", "DANGKYNGAY", "HIEM50",
    "DAITIEC", "DAITIEG", "TIEC3M", "TIEG3M",
)
_CONFUSABLE = (
    frozenset("0O"),
    frozenset("1I"),
    frozenset("5S"),
    frozenset("8B"),
    frozenset("2Z"),
    frozenset("6G"),
)

# XX88 OCR mới: mã luôn xen kẽ ký tự đặc biệt (VD: 1#M$I=8*P%V, M@G#A*I=D&R, M*9.O@9!J,X)
_XX88_STRONG_SPECIAL = frozenset("#$%&*@=?!+~^")
_XX88_WEAK_SPECIAL = frozenset(".,;:/_-|\\")
_XX88_ALL_SPECIAL = _XX88_STRONG_SPECIAL | _XX88_WEAK_SPECIAL
# Ký tự RapidOCR hay đọc nhầm từ dấu đặc biệt (! -> 1/I/l, $ -> S/5, & -> 8, ? -> 7/2, @ -> a/Q/0/O, * -> x)
_XX88_CONFUSED_SEPS = frozenset("1IlS58720OaxQB")
_XX88_PUNCT_TRANS = str.maketrans({
    "·": ".", "•": ".", "∙": ".", "。": ".", "．": ".",
    "，": ",", "、": ",", "；": ";", "：": ":",
    "–": "-", "—": "-", "−": "-", "－": "-",
    "×": "*", "＊": "*", "？": "?", "！": "!",
    "＃": "#", "＠": "@", "＄": "$", "％": "%",
    "＆": "&", "＝": "=", "＋": "+", "～": "~", "＾": "^", "／": "/", "＿": "_",
})
_XX88_OUTER_TRIM = " \t\r\n\"'()[]{}<>"
_XX88_MULTI_SPACE_RE = re.compile(r"(?:\s{2,}|\t)+")
_XX88_SEQ_JUNK = frozenset(("123456", "654321", "012345", "543210", "ABCDEF", "FEDCBA"))


def _env_bool(key: str, default: bool) -> bool:
    try:
        v = os.getenv(key)
        if v is None or not str(v).strip():
            return default
        return str(v).strip().lower() in ("1", "true", "yes", "y", "on")
    except Exception:
        return default


def _parse_xx88_special_token(raw: str, *, min_len: int = 6, max_len: int = 6) -> str | None:
    """Bóc mã XX88 có xen ký tự đặc biệt và xóa sạch ký tự đặc biệt trước khi trả về.

    - Chặn hoàn toàn chữ banner/quảng cáo không có ký tự đặc biệt (NT50, GT01, USDT-NV, 10H00-11H00...).
    - Chặn mã đang gõ dở (VD: 1#M$, W#L.Z=Q*U!, Q#6?) vì độ dài sau lọc < min_len.
    - Tự khôi phục mã 6 ký tự xen 5 dấu (độ dài 11) ngay cả khi OCR đọc nhầm 1-2 dấu (! -> 1, $ -> S, & -> 8).
    """
    token = raw.strip(_XX88_OUTER_TRIM)
    if not token:
        return None
    if any(ch.isalpha() and not ch.isascii() for ch in token):
        return None

    first_alnum = -1
    last_alnum = -1
    for i, ch in enumerate(token):
        if ch.isascii() and ch.isalnum():
            if first_alnum < 0:
                first_alnum = i
            last_alnum = i
    if first_alnum < 0 or last_alnum <= first_alnum:
        return None

    inner = token[first_alnum : last_alnum + 1]
    strong_inner = sum(1 for ch in inner if ch in _XX88_STRONG_SPECIAL)
    weak_inner = sum(1 for ch in inner if ch in _XX88_WEAK_SPECIAL)
    # Phải có ít nhất 1 ký tự đặc biệt mạnh (#$%&*@=?!+~^) HOẶC >=2 dấu phân tách bên trong chuỗi
    if strong_inner == 0 and weak_inner < 2:
        return None

    cand: str | None = None
    # Nhánh A: đúng cấu trúc 11 ký tự xen kẽ (A s A s A s A s A s A) — khôi phục nếu OCR nhầm dấu thành chữ/số
    if min_len <= 6 <= max_len and len(inner) == 11:
        evens = inner[0::2]
        odds = inner[1::2]
        if all(ch.isascii() and ch.isalnum() for ch in evens):
            sp_odds = sum(1 for ch in odds if ch in _XX88_ALL_SPECIAL)
            strong_odds = sum(1 for ch in odds if ch in _XX88_STRONG_SPECIAL)
            if sp_odds == 5:
                cand = evens.upper()
            elif (
                sp_odds >= 3
                and strong_odds >= 2
                and all(ch in _XX88_ALL_SPECIAL or ch in _XX88_CONFUSED_SEPS for ch in odds)
            ):
                cand = evens.upper()

    # Nhánh B: gỡ toàn bộ ký tự đặc biệt (xử lý khi OCR rơi mất dấu chấm/phẩy nhỏ như '.' ',')
    if cand is None:
        stripped = _NON_ALNUM_RE.sub("", inner).upper()
        if not (min_len <= len(stripped) <= max_len):
            return None
        cand = stripped

    if not cand.isascii() or not cand.isalnum():
        return None
    if cand.isdigit() and strong_inner == 0:
        return None
    if len(set(cand)) <= 1 or cand in _XX88_SEQ_JUNK:
        return None
    if cand.isalpha() and cand in _OCR_BANNER_WORDS:
        return None
    if _TIME_TOKEN_RE.match(cand) or _PROMO_JUNK_RE.match(cand):
        return None
    if any(sub in cand for sub in _OCR_BANNER_SUBSTRINGS):
        return None
    return cand


def _extract_xx88_special_codes(text: str, *, min_len: int = 6, max_len: int = 6) -> list[str]:
    """Tách mã XX88 chứa ký tự đặc biệt từ 1 dòng OCR (giữ dấu phẩy/chấm, xử lý khoảng trắng dính/tách)."""
    if not text:
        return []
    normalized = str(text).translate(_XX88_PUNCT_TRANS).strip()
    if not normalized:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for chunk in _XX88_MULTI_SPACE_RE.split(normalized):
        chunk = chunk.strip()
        if not chunk:
            continue
        # Thử ghép gọn khoảng trắng nội bộ (trường hợp OCR tự chèn space sau '.' ',' '!' '?')
        compact = re.sub(r"\s+", "", chunk)
        code = _parse_xx88_special_token(compact, min_len=min_len, max_len=max_len)
        if code:
            if code not in seen:
                seen.add(code)
                out.append(code)
            continue
        # Nếu 2 ô mã nằm cạnh nhau bị gộp bằng 1 dấu cách, tách thử theo khoảng trắng
        if " " in chunk:
            for part in chunk.split():
                sub_code = _parse_xx88_special_token(part, min_len=min_len, max_len=max_len)
                if sub_code and sub_code not in seen:
                    seen.add(sub_code)
                    out.append(sub_code)
    return out



# 78WIN OCR: chỉ nhận ô/chuỗi có kèm >= 2 ký tự đặc biệt rồi xóa sạch ký tự đặc biệt (nếu SEVEN8WIN_STRIP_SPECIAL_CHARS=true)
_78WIN_STRONG_SPECIAL = frozenset("#$%&*@=?!+~^")
_78WIN_ALL_SPECIAL = frozenset("~!@#$%^&*()_+{}|:\"<>?`=[]\\;',./»«-")
_78WIN_DATE_TIME_RE = re.compile(r"^\d{1,4}[/\-:]\d{1,2}(?:[/\-:]\d{1,4})?$")
_78WIN_MULTI_SPACE_RE = re.compile(r"(?:\s{2,}|\t)+")


def _parse_78win_special_token(
    raw: str,
    *,
    min_len: int = 6,
    max_len: int = 15,
    min_special: int = 2,
    strip_special: bool = True,
) -> str | None:
    """Bóc mã 78WIN có kèm tối thiểu `min_special` (mặc định 2) ký tự đặc biệt."""
    token = str(raw or "").translate(_XX88_PUNCT_TRANS).strip(" \t\r\n\"'«»")
    if not token:
        return None
    if any(ch.isalpha() and not ch.isascii() for ch in token):
        return None
    if _78WIN_DATE_TIME_RE.match(token):
        return None
    low_tok = token.lower()
    if "http" in low_tok or "www." in low_tok or ".com" in low_tok or ".online" in low_tok or "t.me/" in low_tok:
        return None

    total_special = sum(1 for ch in token if ch in _78WIN_ALL_SPECIAL)
    if total_special < max(1, int(min_special)):
        return None

    first_alnum = -1
    last_alnum = -1
    for i, ch in enumerate(token):
        if ch.isascii() and ch.isalnum():
            if first_alnum < 0:
                first_alnum = i
            last_alnum = i
    if first_alnum < 0 or last_alnum <= first_alnum:
        return None

    inner = token[first_alnum : last_alnum + 1]
    strong_total = sum(1 for ch in token if ch in _78WIN_STRONG_SPECIAL)
    inner_special = sum(1 for ch in inner if ch in _78WIN_ALL_SPECIAL)
    if strong_total == 0 and inner_special < max(2, int(min_special)):
        return None

    stripped = _NON_ALNUM_RE.sub("", token)
    if not (min_len <= len(stripped) <= max_len):
        return None
    if not stripped.isascii() or not stripped.isalnum():
        return None

    up = stripped.upper()
    if stripped.isdigit() and strong_total < 2:
        return None
    if len(set(up)) <= 2 or up in _XX88_SEQ_JUNK:
        return None
    if up.isalpha() and up in _OCR_BANNER_WORDS:
        return None
    if _TIME_TOKEN_RE.match(up) or _PROMO_JUNK_RE.match(up):
        return None
    if any(sub in up for sub in _OCR_BANNER_SUBSTRINGS):
        return None

    return stripped if strip_special else token


def _extract_78win_special_codes(
    text: str,
    *,
    min_len: int = 6,
    max_len: int = 15,
    min_special: int = 2,
    strip_special: bool = True,
) -> list[str]:
    if not text:
        return []
    normalized = str(text).translate(_XX88_PUNCT_TRANS).strip()
    if not normalized:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for chunk in _78WIN_MULTI_SPACE_RE.split(normalized):
        chunk = chunk.strip()
        if not chunk:
            continue
        matched_parts = False
        if " " in chunk:
            for part in chunk.split():
                code = _parse_78win_special_token(
                    part,
                    min_len=min_len,
                    max_len=max_len,
                    min_special=min_special,
                    strip_special=strip_special,
                )
                if code and code.upper() not in seen:
                    seen.add(code.upper())
                    out.append(code)
                    matched_parts = True
        if not matched_parts:
            compact = re.sub(r"\s+", "", chunk)
            code = _parse_78win_special_token(
                compact,
                min_len=min_len,
                max_len=max_len,
                min_special=min_special,
                strip_special=strip_special,
            )
            if code and code.upper() not in seen:
                seen.add(code.upper())
                out.append(code)
    return out


_FLY88_CAMEL_NOISE_RE = re.compile(r"^[A-Z][a-z]{3,}(?:[A-Z][a-z]{2,})*$")


def _extract_fly88_9char_codes(text: str) -> list[str]:
    """FLY88 OCR ảnh: bắt đoạn mã đúng 9 ký tự ASCII gồm CẢ chữ viết hoa và chữ viết thường (vd: RCVsjMcKk)."""
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw_tok in re.findall(r"[A-Za-z0-9]{9}", str(text)):
        if not raw_tok.isascii():
            continue
        has_upper = any(ch.isupper() for ch in raw_tok)
        has_lower = any(ch.islower() for ch in raw_tok)
        if not (has_upper and has_lower):
            continue
        up = raw_tok.upper()
        if up in _OCR_BANNER_WORDS or any(sub in up for sub in _OCR_BANNER_SUBSTRINGS):
            continue
        if len(set(up)) <= 2:
            continue
        if _FLY88_CAMEL_NOISE_RE.fullmatch(raw_tok):
            continue
        if raw_tok not in seen:
            seen.add(raw_tok)
            out.append(raw_tok)
    return out


def _env_int(key: str, default: int) -> int:
    try:
        v = os.getenv(key)
        return int(v) if v is not None and str(v).strip() != "" else default
    except Exception:
        return default


def _env_float(key: str, default: float) -> float:
    try:
        v = os.getenv(key)
        return float(v) if v is not None and str(v).strip() != "" else default
    except Exception:
        return default


def _lower_current_thread_priority() -> None:
    """Hạ ưu tiên CPU của luồng nền OCR xuống BELOW_NORMAL trên Windows để Edge và luồng nhận tin không bao giờ bị khựng."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.GetCurrentThread()
        # THREAD_PRIORITY_BELOW_NORMAL = -1
        k32.SetThreadPriority(handle, -1)
    except Exception:
        pass


def _yield_if_spoiler_urgent(deadline: float | None = None) -> None:
    """Nhường CPU/GIL ngắn khi luồng spoiler/text đang bắn mã khẩn cấp."""
    if not _is_urgent_dispatch_active():
        return
    if deadline is not None and (deadline - time.monotonic()) <= 0.4:
        return
    time.sleep(0.15)


def _inspect_mp4_header(head: bytes, file_size: int) -> tuple[str, int, int]:
    """Đọc các hộp top-level MP4 ở đầu file để biết vị trí hộp moov.

    Trả về (kind, start, end):
    - ("head", pos, end): moov nằm ngay phần đầu (faststart), chỉ cần contiguous_bytes >= end.
    - ("tail", pos, end): mdat đứng trước moov -> cần ưu tiên tải đoạn [pos, end) ở cuối file trước.
    - ("unknown", 0, 0): không phải MP4 chuẩn hoặc cấu trúc đặc biệt.
    """
    pos = 0
    n = len(head)
    saw_ftyp = False
    while pos + 8 <= n:
        try:
            size, box_type = struct.unpack(">I4s", head[pos : pos + 8])
        except struct.error:
            break
        if size == 1:
            if pos + 16 > n:
                break
            size = struct.unpack(">Q", head[pos + 8 : pos + 16])[0]
        elif size == 0:
            size = max(0, file_size - pos)
        if size < 8:
            break
        if box_type == b"ftyp":
            saw_ftyp = True
        elif box_type == b"moov":
            return "head", pos, min(file_size, pos + size)
        elif box_type == b"mdat":
            mdat_end = pos + size
            if saw_ftyp and 0 < mdat_end < file_size:
                return "tail", mdat_end, file_size
            return "unknown", 0, 0
        pos += size
    return "unknown", 0, 0


class _XX8CodeGrid:
    """Read the interiors of the 4×5 XX8 panels without matching frame or text colors."""

    _centers = tuple((x, y) for y in (632, 763, 889, 1011) for x in (151, 421, 692, 961, 1231))

    def __init__(self, cv2, recognize):
        self.cv2 = cv2
        self.recognize = recognize
        self.clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(4, 2))
        self.background: dict[int, Any] = {}
        self.votes: dict[int, dict[str, int]] = {}
        self.confirmed: set[int] = set()

    def read(self, frame: Any) -> list[tuple[int, str, float]] | None:
        cv2 = self.cv2
        height, width = frame.shape[:2]
        if width < 320 or height < 180 or abs(width / height - 16 / 9) > 0.06:
            return None
        panels, images = [], []
        for idx, (x, y) in enumerate(self._centers):
            if idx in self.confirmed:
                continue
            x0, x1 = (round((x + dx) * width / 1920) for dx in (-94, 94))
            y0, y1 = (round((y + dy) * height / 1080) for dy in (-27, 27))
            panel = cv2.resize(frame[y0:y1, x0:x1], (188, 54))
            view = panel[3:-3, 5:-5]
            gray = cv2.cvtColor(view, cv2.COLOR_BGR2GRAY)
            # Flat interiors are empty. Local contrast, rather than hue, detects text.
            texture = max(float(cv2.absdiff(c, cv2.GaussianBlur(c, (0, 0), 2))[4:-4, 7:-7].mean())
                          for c in cv2.split(view))
            if texture < 2.5:
                self.background.setdefault(idx, panel)
                continue
            if gray.mean() < 128:
                view, gray = cv2.bitwise_not(view), cv2.bitwise_not(gray)
            panels.append((idx, panel))
            images.extend((view, cv2.cvtColor(self.clahe.apply(gray), cv2.COLOR_GRAY2BGR)))

        if not images:
            return []
        reading, _ = self.recognize(images)
        choices, fallback, images = {}, [], []
        for i, (idx, panel) in enumerate(panels):
            raw, normalized = reading[2*i:2*i+2]
            if self._agree(raw, normalized):
                choices[idx] = (raw[0], min(raw[1], normalized[1]))
            base = self.background.get(idx)
            if base is not None and idx not in choices:
                # Contrast both polarities against the empty panel. This removes the
                # frame decoration and keeps strokes even if their hue matches the backdrop.
                positive = cv2.subtract(panel, base).max(axis=2)
                negative = cv2.subtract(base, panel).max(axis=2)
                weights = (float(positive.mean()), float(negative.mean()))
                weaker = 0 if weights[0] <= weights[1] else 1
                # A broad shadow can be much stronger than the glyph fill.
                preferred = weaker if 1.0 <= weights[weaker] <= weights[1 - weaker] / 2 else None
                fallback.append((idx, preferred, (raw[0], normalized[0])))
                for contrast in (positive, negative):
                    contrast = cv2.normalize(contrast, None, 0, 255, cv2.NORM_MINMAX)
                    smoothed = cv2.GaussianBlur(contrast, (3, 3), 0.6)
                    images.extend(cv2.cvtColor(view, cv2.COLOR_GRAY2BGR) for view in (contrast, smoothed))
        if images:
            reading, _ = self.recognize(images)
            for i, (idx, preferred, originals) in enumerate(fallback):
                p1, p2, n1, n2 = reading[4*i:4*i+4]
                if preferred is not None:
                    pairs = ((p1, p2), (n1, n2))
                    a, b = pairs[preferred]
                    if self._agree(a, b):
                        choices[idx] = a[0], min(a[1], b[1])
                    else:
                        a, b = pairs[1 - preferred]
                        if self._agree(a, b) and a[0] in originals:
                            choices[idx] = a[0], min(a[1], b[1])
                    continue
                options = sorted(
                    ((min(a[1], b[1]), a[0]) for a, b in ((p1, p2), (n1, n2)) if self._agree(a, b)),
                    reverse=True,
                )
                if options:
                    confidence, code = options[0]
                    if len(options) == 1 or options[1][1] == code or confidence - options[1][0] >= 0.04:
                        choices[idx] = code, confidence

        found = []
        for idx, (code, confidence) in choices.items():
            votes = self.votes.setdefault(idx, {})
            count = votes.get(code, 0) + 1
            votes[code] = count
            if count >= 2 and all(other == code or total < count for other, total in votes.items()):
                self.confirmed.add(idx)
                found.append((idx, code, confidence))
        return found

    @staticmethod
    def _agree(first, second) -> bool:
        code = first[0]
        return (code == second[0] and len(code) == 8 and _RAW_TOKEN_RE.fullmatch(code) is not None
                and min(first[1], second[1]) >= 0.78)


class _XX8FastPillGrid:
    """Siêu tốc cho XX8: tự động tìm lưới 20 ô mã (5×4 hoặc 4×5, nằm trái/phải, nền hồng hoặc trắng viền hồng)
    bằng OpenCV (~15ms ở khung đầu rồi lưu đệm tọa độ), chỉ cắt các ô đang hiện chữ chưa xác nhận và gọi thẳng
    `engine.text_rec` theo lô (bỏ hoàn toàn bước `text_det` toàn khung).
    """

    def __init__(self, cv2, recognize, *, min_conf: float = 0.72, confirm_conf: float = 0.88):
        self.cv2 = cv2
        self.recognize = recognize
        self.min_conf = min_conf
        self.confirm_conf = min(0.95, max(0.82, confirm_conf))
        self.clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(4, 2))
        self.boxes: list[tuple[int, int, int, int]] | None = None
        self.boxes_locked = False
        self.miss_frames = 0
        self.background: dict[int, Any] = {}
        self.shared_bg: Any | None = None
        self.votes: dict[int, dict[str, int]] = {}
        self.confirmed: set[int] = set()

    def _find_pills_grid(self, frame: Any) -> list[tuple[int, int, int, int]]:
        cv2 = self.cv2
        import numpy as np

        fh, fw = frame.shape[:2]
        if fw < 320 or fh < 180 or abs(fw / float(fh) - 16.0 / 9.0) > 0.10:
            return []
        scale = min(1.0, 480.0 / float(max(fh, fw)))
        small = (
            cv2.resize(
                frame,
                (max(1, int(round(fw * scale))), max(1, int(round(fh * scale)))),
                interpolation=cv2.INTER_AREA,
            )
            if scale < 1.0
            else frame
        )
        sh, sw = small.shape[:2]
        y_off = int(sh * 0.28)
        roi = small[y_off:, :]
        if roi.shape[0] < 40 or roi.shape[1] < 100:
            return []

        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        s_ch = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)[:, :, 1]
        gx = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_16S, 0, 1, ksize=3)
        grad = cv2.convertScaleAbs(cv2.addWeighted(cv2.absdiff(gx, 0), 0.5, cv2.absdiff(gy, 0), 0.5, 0))
        sgx = cv2.Sobel(s_ch, cv2.CV_16S, 1, 0, ksize=3)
        sgy = cv2.Sobel(s_ch, cv2.CV_16S, 0, 1, ksize=3)
        sgrad = cv2.convertScaleAbs(cv2.addWeighted(cv2.absdiff(sgx, 0), 0.5, cv2.absdiff(sgy, 0), 0.5, 0))
        comb = cv2.max(grad, sgrad)

        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        seeds: list[tuple[int, int, int, int]] = []
        for thresh in (30, 50, 70):
            bw = cv2.morphologyEx((comb >= thresh).astype(np.uint8) * 255, cv2.MORPH_CLOSE, kernel)
            contours, _ = cv2.findContours(bw, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
            for cnt in contours:
                x, y, w, h = cv2.boundingRect(cnt)
                rw, rh = w / float(sw), h / float(sh)
                if not (0.09 <= rw <= 0.24 and 0.045 <= rh <= 0.14):
                    continue
                if not (2.2 <= w / float(h) <= 5.5):
                    continue
                if cv2.contourArea(cnt) / float(w * h) < 0.72:
                    continue
                seeds.append((x, y + y_off, w, h))

        dedup: list[tuple[int, int, int, int]] = []
        for b in sorted(seeds, key=lambda item: item[2] * item[3], reverse=True):
            cx, cy = b[0] + b[2] * 0.5, b[1] + b[3] * 0.5
            if any(
                abs(cx - (d[0] + d[2] * 0.5)) <= max(8, d[2] * 0.3)
                and abs(cy - (d[1] + d[3] * 0.5)) <= max(6, d[3] * 0.3)
                for d in dedup
            ):
                continue
            dedup.append(b)

        best: list[tuple[int, int, int, int]] = []
        for _, _, bw_i, bh_i in dedup:
            cl = [
                b
                for b in dedup
                if abs(b[2] - bw_i) <= max(4, bw_i * 0.18) and abs(b[3] - bh_i) <= max(3, bh_i * 0.18)
            ]
            if len(cl) > len(best):
                best = cl
        if len(best) < 4:
            return []

        def _interior_tex(b: tuple[int, int, int, int]) -> float:
            x, y, w, h = b
            px, py = max(3, int(w * 0.12)), max(3, int(h * 0.22))
            patch = small[y + py : y + h - py, x + px : x + w - px]
            if patch.size == 0:
                return 999.0
            g = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
            return float(cv2.absdiff(g, cv2.GaussianBlur(g, (0, 0), 1.5)).mean())

        tx, ty, tw, th = min(best, key=_interior_tex)
        mx, my = max(1, int(tw * 0.04)), max(1, int(th * 0.06))
        tmpl = small[ty + my : ty + th - my, tx + mx : tx + tw - mx]
        tt_h, tt_w = tmpl.shape[:2]
        if tt_h < 6 or tt_w < 16 or tt_h >= roi.shape[0] or tt_w >= roi.shape[1]:
            return []

        res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED)
        peaks: list[tuple[int, int, int, int, float]] = []
        work = res.copy()
        sup_x, sup_y = max(8, int(tt_w * 0.70)), max(6, int(tt_h * 0.70))
        for _ in range(25):
            _, max_val, _, (px, py) = cv2.minMaxLoc(work)
            if max_val < 0.58:
                break
            peaks.append((px - mx, py + y_off - my, tw, th, float(max_val)))
            work[
                max(0, py - sup_y) : min(work.shape[0], py + sup_y + 1),
                max(0, px - sup_x) : min(work.shape[1], px + sup_x + 1),
            ] = -1.0
        if len(peaks) < 10:
            return []

        def _cluster_1d(vals: list[float], tol: float) -> list[float]:
            groups: list[list[float]] = []
            for v in sorted(vals):
                if not groups or abs(v - groups[-1][-1]) > tol:
                    groups.append([v])
                else:
                    groups[-1].append(v)
            return sorted(float(np.median(g)) for g in groups if len(g) >= 2)

        xs = _cluster_1d([p[0] + tw * 0.5 for p in peaks], tw * 0.40)
        ys = _cluster_1d([p[1] + th * 0.5 for p in peaks], th * 0.40)

        def _regularize(coords: list[float]) -> tuple[list[float], float]:
            diffs = [coords[i + 1] - coords[i] for i in range(len(coords) - 1)]
            step = float(min(diffs))
            small_diffs = [d for d in diffs if d <= step * 1.3]
            step = float(np.median(small_diffs)) if small_diffs else step
            if step <= 0:
                return coords, 0.0
            best_run: list[float] = []
            for start in range(len(coords)):
                run = [coords[start]]
                for c in coords[start + 1 :]:
                    k = round((c - run[-1]) / step)
                    if k in (1, 2) and abs((c - run[-1]) - k * step) <= step * 0.16:
                        if k == 2:
                            run.append((run[-1] + c) * 0.5)
                        run.append(c)
                if len(run) > len(best_run):
                    best_run = run
            return best_run, step

        if len(xs) < 2 or len(ys) < 2:
            return []
        xs, _step_x = _regularize(xs)
        ys, step_y = _regularize(ys)

        # Kiểm tra thêm hàng trên/dưới nếu bị che bởi dãy mã đang sáng ở biên
        if len(xs) == 4 and len(ys) == 4 and step_y > 0:
            for cand_y, append_end in ((ys[-1] + step_y, True), (ys[0] - step_y, False)):
                if not (y_off + th * 0.3 <= cand_y <= sh - th * 0.3):
                    continue
                hits = 0
                for cx in xs:
                    ry = int(round(cand_y - tt_h * 0.5 - y_off))
                    rx = int(round(cx - tt_w * 0.5))
                    if 0 <= ry < res.shape[0] and 0 <= rx < res.shape[1]:
                        sub = res[max(0, ry - 5) : min(res.shape[0], ry + 6), max(0, rx - 5) : min(res.shape[1], rx + 6)]
                        if sub.size and float(sub.max()) >= 0.35:
                            hits += 1
                if hits >= 2:
                    if append_end:
                        ys.append(cand_y)
                    else:
                        ys.insert(0, cand_y)
                    break

        if len(xs) * len(ys) < 16 or len(xs) not in (4, 5) or len(ys) not in (4, 5):
            return []

        inv = 1.0 / scale
        return [
            (
                max(0, int(round((cx - tw * 0.5) * inv))),
                max(0, int(round((cy - th * 0.5) * inv))),
                min(fw, int(round((cx + tw * 0.5) * inv))),
                min(fh, int(round((cy + th * 0.5) * inv))),
            )
            for cy in ys
            for cx in xs
        ]

    def _call_rec(self, images: list[Any]) -> list[tuple[str, float]]:
        out = self.recognize(images)
        rows = out[0] if isinstance(out, tuple) else out
        parsed: list[tuple[str, float]] = []
        for row in rows or ():
            try:
                parsed.append((str(row[0]).strip(), float(row[1])))
            except Exception:
                parsed.append(("", 0.0))
        return parsed

    @staticmethod
    def _clean_xx8_text(text: str) -> str:
        clean = _NON_ALNUM_RE.sub("", text)
        # PATCH_MARKER_2026-12-02-xx8-ocr-v6: mã XX8 không chứa số 0 (kiểm chứng
        # 37 mã mẫu: mọi lần OCR đọc "0" đều là chữ O thật) — đổi 0 thành O.
        clean = clean.replace("0", "O")
        return clean if (len(clean) == 8 and _RAW_TOKEN_RE.fullmatch(clean) is not None) else ""

    def _contrast_variants(self, panel: Any, view: Any, base: Any | None) -> list[Any]:
        cv2 = self.cv2
        variants: list[Any] = []
        gray = cv2.cvtColor(view, cv2.COLOR_BGR2GRAY)
        if gray.mean() < 135:
            gray_inv = cv2.bitwise_not(gray)
            variants.append(cv2.cvtColor(self.clahe.apply(gray_inv), cv2.COLOR_GRAY2BGR))
        else:
            variants.append(cv2.cvtColor(self.clahe.apply(gray), cv2.COLOR_GRAY2BGR))
        if base is not None and base.shape == panel.shape:
            diff = cv2.absdiff(panel, base).max(axis=2)
            diff = cv2.normalize(diff, None, 0, 255, cv2.NORM_MINMAX)
            # Đảo cực để chữ trở thành nét đen trên nền trắng sạch, rất hợp đầu vào PP-OCRv4 text_rec
            inv_diff = cv2.bitwise_not(diff[6:-6, 10:-10])
            variants.append(cv2.cvtColor(inv_diff, cv2.COLOR_GRAY2BGR))
        return variants

    def read(self, frame: Any) -> list[tuple[int, str, float, bool]] | None:
        """Trả về [(cell_idx, code, conf, verified), ...] hoặc None nếu không phải bố cục lưới 20 ô XX8."""
        cv2 = self.cv2
        import numpy as np

        if not self.boxes_locked:
            found_boxes = self._find_pills_grid(frame)
            if not found_boxes:
                if self.boxes is None:
                    self.miss_frames += 1
                    return None if self.miss_frames >= 2 else []
            else:
                if self.boxes is None or len(found_boxes) > len(self.boxes):
                    self.boxes = found_boxes
                    self.background.clear()
                    self.shared_bg = None
                if len(self.boxes) >= 20:
                    self.boxes_locked = True
                self.miss_frames = 0

        if not self.boxes:
            return []

        fh, fw = frame.shape[:2]
        panels_info: list[tuple[int, Any, Any, float]] = []
        for idx, (x0, y0, x1, y1) in enumerate(self.boxes):
            if x1 > fw or y1 > fh or x1 <= x0 + 20 or y1 <= y0 + 12:
                continue
            panel = cv2.resize(frame[y0:y1, x0:x1], (200, 56), interpolation=cv2.INTER_AREA)
            view = panel[6:-6, 10:-10]
            tex = max(
                float(cv2.absdiff(c, cv2.GaussianBlur(c, (0, 0), 2.0))[2:-2, 4:-4].mean())
                for c in cv2.split(view)
            )
            panels_info.append((idx, panel, view, tex))

        if not panels_info:
            return []

        # Ngưỡng tương đối theo độ mịn nền của các ô trống trong chính khung hình hiện tại
        med_tex = float(np.median([t for _, _, _, t in panels_info]))
        active_thresh = max(6.5, med_tex + 4.0)

        active: list[tuple[int, Any, Any]] = []
        empty_panels: list[Any] = []
        for idx, panel, view, tex in panels_info:
            if tex < active_thresh:
                if idx not in self.background:
                    self.background[idx] = panel
                if self.shared_bg is None and len(empty_panels) < 5:
                    empty_panels.append(panel)
                continue
            if idx in self.confirmed:
                continue
            active.append((idx, panel, view))

        if self.shared_bg is None and empty_panels:
            self.shared_bg = np.median(np.stack(empty_panels, axis=0), axis=0).astype(np.uint8)

        if not active:
            return []

        # Lượt 1 (siêu nhanh): gọi 1 lô text_rec duy nhất trên ảnh gốc của 3-5 ô đang hiển thị
        raw_out = self._call_rec([view for _, _, view in active])
        choices: dict[int, tuple[str, float, bool]] = {}
        recheck: list[tuple[int, Any, Any, str, float]] = []

        for (idx, panel, view), (text, conf) in zip(active, raw_out):
            code = self._clean_xx8_text(text) if conf >= self.min_conf else ""
            if code and conf >= 0.93:
                choices[idx] = (code, conf, True)
            else:
                recheck.append((idx, panel, view, code, conf))

        # Lượt 2 (chỉ cho ô chưa chắc chắn): kiểm tra chéo bằng ảnh tăng tương phản / trừ nền
        if recheck:
            v_images: list[Any] = []
            v_slices: list[tuple[int, int, str, float]] = []
            for idx, panel, view, code1, conf1 in recheck:
                base = self.background.get(idx, self.shared_bg)
                variants = self._contrast_variants(panel, view, base)
                start = len(v_images)
                v_images.extend(variants)
                v_slices.append((idx, start, len(v_images), code1, conf1))

            if v_images:
                enh_out = self._call_rec(v_images)
                for idx, start, end, code1, conf1 in v_slices:
                    cands: list[tuple[str, float]] = []
                    if code1:
                        cands.append((code1, conf1))
                    for text2, conf2 in enh_out[start:end]:
                        c2 = self._clean_xx8_text(text2) if conf2 >= self.min_conf else ""
                        if c2:
                            cands.append((c2, conf2))
                    if not cands:
                        continue
                    # Nếu 2 góc nhìn cùng đọc ra đúng 1 mã (khớp cả hoa/thường) -> xác nhận ngay trên khung này!
                    counts: dict[str, list[float]] = {}
                    for c_val, cf in cands:
                        counts.setdefault(c_val, []).append(cf)
                    best_c, best_scores = max(counts.items(), key=lambda kv: (len(kv[1]), max(kv[1])))
                    if len(best_scores) >= 2 and min(best_scores) >= 0.78:
                        choices[idx] = (best_c, max(best_scores), True)
                    elif max(best_scores) >= self.confirm_conf:
                        choices[idx] = (best_c, max(best_scores), False)
                    else:
                        choices[idx] = (best_c, max(best_scores), False)

        found: list[tuple[int, str, float, bool]] = []
        for idx, (code, conf, agreed_in_frame) in choices.items():
            cell_votes = self.votes.setdefault(idx, {})
            total = cell_votes.get(code, 0) + (2 if agreed_in_frame else 1)
            cell_votes[code] = total
            if total >= 2 and all(other == code or cnt < total for other, cnt in cell_votes.items()):
                self.confirmed.add(idx)
                found.append((idx, code, conf, True))
        return found


class _XX88PillGrid:
    """Siêu tốc cho XX88: định vị trực tiếp các ô thuốc trắng (pill) bằng OpenCV (~3ms)
    rồi cắt ảnh gốc độ phân giải đầy đủ gửi thẳng vào engine.text_rec theo lô (bỏ qua text_det nặng 1.5-2s/khung).
    """

    def __init__(self, cv2, recognize, *, min_len: int = 6, max_len: int = 6, min_conf: float = 0.62, confirm_conf: float = 0.84):
        self.cv2 = cv2
        self.recognize = recognize
        self.min_len = min_len
        self.max_len = max_len
        self.min_conf = min_conf
        self.confirm_conf = min(0.86, max(min_conf, confirm_conf))
        self.boxes: list[tuple[int, int, int, int]] | None = None
        self.miss_frames = 0
        self.last_thumb: dict[int, Any] = {}
        self.done_cells: dict[int, Any] = {}
        self.static_fails: dict[int, int] = {}
        self.votes: dict[int, dict[str, int]] = {}
        # PATCH_MARKER_2026-12-12-xx88-bluepill: "white" = ô trắng chữ xanh đậm (bố cục cũ),
        # "blue" = ô xanh dương chữ trắng (bố cục 2 cột x 5 hàng, VD video "Thứ 6 hàng tuần")
        self.mode = "white"

    def _cluster_pills(
        self, mask: Any, sw: int, sh: int, scale: float, fw: int, fh: int
    ) -> list[tuple[int, int, int, int]]:
        """Từ mặt nạ nhị phân -> danh sách ô (x0,y0,x1,y1) ở độ phân giải gốc; [] nếu không giống lưới ô."""
        cv2 = self.cv2
        import numpy as np

        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        raw_boxes: list[tuple[int, int, int, int]] = []
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            rw = w / float(sw)
            rh = h / float(sh)
            if not (0.10 <= rw <= 0.36 and 0.032 <= rh <= 0.13):
                continue
            aspect = w / float(h)
            if not (2.0 <= aspect <= 6.8):
                continue
            if cv2.contourArea(cnt) / float(w * h) < 0.72:
                continue
            raw_boxes.append((x, y, w, h))

        if len(raw_boxes) < 4:
            return []

        dedup: list[tuple[int, int, int, int]] = []
        for b in sorted(raw_boxes, key=lambda item: item[2] * item[3], reverse=True):
            if any(abs(b[0] - d[0]) <= 5 and abs(b[1] - d[1]) <= 5 and abs(b[2] - d[2]) <= 8 for d in dedup):
                continue
            dedup.append(b)

        best_cluster: list[tuple[int, int, int, int]] = []
        for _, _, bw, bh in dedup:
            cluster = [
                b for b in dedup
                if abs(b[2] - bw) <= max(4, bw * 0.20) and abs(b[3] - bh) <= max(3, bh * 0.20)
            ]
            if len(cluster) > len(best_cluster):
                best_cluster = cluster

        if len(best_cluster) < 4:
            return []

        inv = 1.0 / scale
        med_h = float(np.median([b[3] for b in best_cluster]))
        best_cluster.sort(key=lambda b: (round(b[1] / max(1.0, med_h * 0.6)), b[0]))
        return [
            (
                max(0, int(round(x * inv))),
                max(0, int(round(y * inv))),
                min(fw, int(round((x + w) * inv))),
                min(fh, int(round((y + h) * inv))),
            )
            for x, y, w, h in best_cluster
        ]

    def _text_mask(self, crop: Any, gray: Any) -> Any:
        """Mặt nạ pixel chữ trong ô: chữ tối trên ô trắng, hoặc chữ trắng trên ô xanh dương."""
        if self.mode == "blue":
            cmin = crop.min(axis=2)
            cmax = crop.max(axis=2)
            return (cmin >= 170) & ((cmax - cmin) <= 70)
        return gray < 165

    def _find_pills(self, frame: Any) -> list[tuple[int, int, int, int]]:
        cv2 = self.cv2
        import numpy as np

        fh, fw = frame.shape[:2]
        if fw < 320 or fh < 240:
            return []
        scale = min(1.0, 520.0 / float(max(fh, fw)))
        if scale < 1.0:
            small = cv2.resize(
                frame,
                (max(1, int(round(fw * scale))), max(1, int(round(fh * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            small = frame
        sh, sw = small.shape[:2]

        # Ô thuốc trắng có độ sáng cao, độ lệch màu thấp; dùng ngưỡng chặt để không dính nền xanh sáng
        cmax = small.max(axis=2)
        cmin = small.min(axis=2)
        white = ((cmin >= 225) & ((cmax - cmin) <= 28)).astype(np.uint8) * 255
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
        white = cv2.morphologyEx(white, cv2.MORPH_OPEN, kernel)

        boxes = self._cluster_pills(white, sw, sh, scale, fw, fh)
        if boxes:
            self.mode = "white"
            return boxes

        # Bố cục ô xanh dương chữ trắng (VD "Thứ 6 hàng tuần"): ô xanh bão hòa cao, chữ trắng bên trong
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        blue = (
            (hsv[..., 0] >= 100) & (hsv[..., 0] <= 130) & (hsv[..., 1] >= 150) & (hsv[..., 2] >= 110)
        ).astype(np.uint8) * 255
        blue = cv2.morphologyEx(blue, cv2.MORPH_OPEN, kernel)
        boxes = self._cluster_pills(blue, sw, sh, scale, fw, fh)
        if boxes:
            self.mode = "blue"
            return boxes
        return []

    def _prepare_strip(self, crop: Any, gray: Any) -> Any | None:
        """Cắt sát vùng chữ tối trong ô trắng và nâng chiều cao lên ~44px khớp đầu vào text_rec."""
        cv2 = self.cv2
        import numpy as np

        ys, xs = np.where(self._text_mask(crop, gray))
        if xs.size < max(18, int(gray.size * 0.012)):
            return None
        ch, cw = crop.shape[:2]
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        th = y1 - y0
        if th < 8 or (x1 - x0) < 20:
            return None

        pad_y = max(5, int(round(th * 0.35)))
        pad_x = max(10, int(round(th * 0.55)))
        sy0 = max(0, y0 - pad_y)
        sy1 = min(ch, y1 + pad_y)
        sx0 = max(0, x0 - pad_x)
        sx1 = min(cw, x1 + pad_x)
        strip = crop[sy0:sy1, sx0:sx1]

        if self.mode == "blue":
            # Chữ trắng trên nền xanh -> đảo thành chữ đen trên nền sáng cho text_rec (kênh min: chữ=255, nền xanh~10)
            inv = 255 - strip.min(axis=2)
            lo = float(np.percentile(inv, 2))
            hi = float(np.percentile(inv, 75))
            inv = np.clip((inv.astype(np.float32) - lo) * (255.0 / max(1.0, hi - lo)), 0, 255).astype(np.uint8)
            strip = cv2.cvtColor(inv, cv2.COLOR_GRAY2BGR)

        sh, sw = strip.shape[:2]
        if sh < 42:
            scale = 44.0 / float(sh)
            strip = cv2.resize(
                strip,
                (max(1, int(round(sw * scale))), 44),
                interpolation=cv2.INTER_CUBIC,
            )
        return cv2.copyMakeBorder(strip, 3, 3, 6, 6, cv2.BORDER_CONSTANT, value=(255, 255, 255))

    def _enhance_strip(self, strip: Any) -> Any:
        cv2 = self.cv2
        blur = cv2.GaussianBlur(strip, (0, 0), 1.0)
        sharp = cv2.addWeighted(strip, 1.45, blur, -0.45, 0)
        return sharp

    def _call_rec(self, images: list[Any]) -> list[tuple[str, float]]:
        out = self.recognize(images)
        rows = out[0] if isinstance(out, tuple) else out
        parsed: list[tuple[str, float]] = []
        for row in rows or ():
            try:
                parsed.append((str(row[0]), float(row[1])))
            except Exception:
                parsed.append(("", 0.0))
        return parsed

    def read(self, frame: Any) -> list[tuple[int, str, float, bool]] | None:
        """Trả về danh sách (cell_idx, code, conf, verified) hoặc None nếu khung không có bố cục ô trắng."""
        cv2 = self.cv2
        if self.boxes is None:
            found_boxes = self._find_pills(frame)
            if not found_boxes:
                self.miss_frames += 1
                return None if self.miss_frames >= 4 else []
            self.boxes = found_boxes
            self.miss_frames = 0

        fh, fw = frame.shape[:2]
        to_ocr: list[tuple[int, Any, Any]] = []  # (idx, strip, thumb)
        for idx, (x0, y0, x1, y1) in enumerate(self.boxes):
            if x1 > fw or y1 > fh:
                continue
            w, h = x1 - x0, y1 - y0
            ix0, ix1 = x0 + max(5, int(w * 0.06)), x1 - max(5, int(w * 0.06))
            iy0, iy1 = y0 + max(4, int(h * 0.16)), y1 - max(4, int(h * 0.16))
            if ix1 <= ix0 + 10 or iy1 <= iy0 + 8:
                continue
            crop = frame[iy0:iy1, ix0:ix1]
            gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            dark_ratio = float(self._text_mask(crop, gray).mean())
            if dark_ratio < 0.012:
                # Ô trống -> xóa dấu vết cũ để nếu đợt sau có mã mới hiện vào đúng ô này vẫn đọc ngay
                self.done_cells.pop(idx, None)
                self.last_thumb.pop(idx, None)
                self.static_fails.pop(idx, None)
                self.votes.pop(idx, None)
                continue

            thumb = cv2.resize(gray, (64, 20), interpolation=cv2.INTER_AREA)
            done_thumb = self.done_cells.get(idx)
            if done_thumb is not None:
                if float(cv2.absdiff(thumb, done_thumb).mean()) < 2.5:
                    continue
                # Nội dung trong ô đã đổi sang mã mới
                self.done_cells.pop(idx, None)
                self.votes.pop(idx, None)
                self.static_fails.pop(idx, None)

            prev_thumb = self.last_thumb.get(idx)
            same_as_prev = prev_thumb is not None and float(cv2.absdiff(thumb, prev_thumb).mean()) < 2.0
            if same_as_prev and self.static_fails.get(idx, 0) >= 2:
                continue

            strip = self._prepare_strip(crop, gray)
            if strip is None:
                continue
            self.last_thumb[idx] = thumb
            to_ocr.append((idx, strip, thumb))

        if not to_ocr:
            return []

        raw_results = self._call_rec([strip for _, strip, _ in to_ocr])
        results: list[tuple[int, str, float, bool]] = []
        recheck: list[tuple[int, Any, Any, str, float]] = []

        for (idx, strip, thumb), (text, conf) in zip(to_ocr, raw_results):
            codes = (
                _extract_xx88_special_codes(text, min_len=self.min_len, max_len=self.max_len)
                if conf >= self.min_conf
                else []
            )
            if not codes:
                self.static_fails[idx] = self.static_fails.get(idx, 0) + 1
                continue
            code = codes[0]
            self.static_fails[idx] = 0
            if conf >= self.confirm_conf:
                self.done_cells[idx] = thumb
                results.append((idx, code, conf, True))
            else:
                recheck.append((idx, strip, thumb, code, conf))

        # Xác nhận chéo ngay trên cùng khung bằng bản làm nét cho các ô có độ tin cậy trung bình
        if recheck:
            enh_results = self._call_rec([self._enhance_strip(strip) for _, strip, _, _, _ in recheck])
            for (idx, _strip, thumb, code1, conf1), (text2, conf2) in zip(recheck, enh_results):
                codes2 = (
                    _extract_xx88_special_codes(text2, min_len=self.min_len, max_len=self.max_len)
                    if conf2 >= self.min_conf
                    else []
                )
                code2 = codes2[0] if codes2 else None
                if code2 == code1:
                    self.done_cells[idx] = thumb
                    results.append((idx, code1, max(conf1, conf2), True))
                else:
                    # Cho phép biểu quyết qua khung kế tiếp
                    cell_votes = self.votes.setdefault(idx, {})
                    cell_votes[code1] = cell_votes.get(code1, 0) + 1
                    if code2 and conf2 > conf1:
                        cell_votes[code2] = cell_votes.get(code2, 0) + 1
                        pick_code, pick_conf = code2, conf2
                    else:
                        pick_code, pick_conf = code1, conf1
                    verified = cell_votes.get(pick_code, 0) >= 2
                    if verified:
                        self.done_cells[idx] = thumb
                    results.append((idx, pick_code, pick_conf, verified))

        return results


class _StreamDownloadState:
    """Trạng thái chia sẻ an toàn giữa các luồng tải video và luồng OCR đang quét đồng thời."""

    def __init__(self, file_size: int, chunk_size: int):
        self.file_size = max(0, int(file_size))
        self.chunk_size = max(65536, int(chunk_size))
        self.total_chunks = (self.file_size + self.chunk_size - 1) // self.chunk_size if self.file_size > 0 else 0
        self.cond = threading.Condition()
        self.ready = asyncio.Event()
        self.done_chunks: set[int] = set()
        self.contiguous_bytes = 0
        self.bytes_downloaded = 0
        self.moov_ready = False
        self.moov_kind = "unknown"
        self.moov_range: tuple[int, int] = (0, 0)
        self.finished = False
        self.failed = False
        self.stop_requested = False

    def _chunk_bounds(self, idx: int) -> tuple[int, int]:
        start = idx * self.chunk_size
        return start, min(self.file_size, start + self.chunk_size)

    def chunks_for_range(self, start: int, end: int) -> list[int]:
        if self.file_size <= 0 or end <= start:
            return []
        s = max(0, start)
        e = min(self.file_size, end)
        first = s // self.chunk_size
        last = (e - 1) // self.chunk_size
        return list(range(first, min(self.total_chunks, last + 1)))

    def _recompute_locked(self) -> None:
        # Tính ngưỡng byte liên tục từ đầu file [0 .. contiguous_bytes)
        c = 0
        while c < self.total_chunks and c in self.done_chunks:
            c += 1
        self.contiguous_bytes = min(self.file_size, c * self.chunk_size)

        if not self.moov_ready:
            if self.moov_kind == "head":
                _, moov_end = self.moov_range
                if self.contiguous_bytes >= moov_end and moov_end > 0:
                    self.moov_ready = True
            elif self.moov_kind == "tail":
                req_chunks = self.chunks_for_range(*self.moov_range)
                if req_chunks and all(idx in self.done_chunks for idx in req_chunks) and (0 in self.done_chunks or self.contiguous_bytes > 0):
                    self.moov_ready = True
            elif self.moov_kind == "unknown" and self.contiguous_bytes >= min(self.file_size, self.chunk_size):
                self.moov_ready = True

    def register_mp4_layout(self, kind: str, start: int, end: int) -> list[int]:
        """Ghi nhận vị trí hộp moov và trả về danh sách chunk cần ưu tiên tải ngay."""
        with self.cond:
            self.moov_kind = kind
            self.moov_range = (start, end)
            priority = self.chunks_for_range(start, end) if kind in ("head", "tail") else []
            self._recompute_locked()
            if self.moov_ready:
                self.ready.set()
            self.cond.notify_all()
            return [idx for idx in priority if idx not in self.done_chunks]

    def mark_chunk_done(self, idx: int, nbytes: int) -> None:
        with self.cond:
            if idx not in self.done_chunks:
                self.done_chunks.add(idx)
                self.bytes_downloaded = min(self.file_size, self.bytes_downloaded + max(0, nbytes))
                self._recompute_locked()
                if self.moov_ready:
                    self.ready.set()
                self.cond.notify_all()

    def mark_finished(self) -> None:
        with self.cond:
            self.contiguous_bytes = self.file_size
            self.bytes_downloaded = self.file_size
            self.moov_ready = True
            self.finished = True
            self.ready.set()
            self.cond.notify_all()

    def mark_failed(self) -> None:
        with self.cond:
            self.failed = True
            self.ready.set()
            self.cond.notify_all()

    def request_stop(self) -> None:
        with self.cond:
            self.stop_requested = True
            self.cond.notify_all()

    def reset_for_retry(self) -> None:
        """PATCH_MARKER_2026-12-15-llwin-dc1-reset-retry: reset sau lượt tải 0 byte."""
        with self.cond:
            self.done_chunks.clear()
            self.contiguous_bytes = 0
            self.bytes_downloaded = 0
            self.moov_ready = False
            self.moov_kind = "unknown"
            self.moov_range = (0, 0)
            self.finished = False
            self.failed = False
            self.stop_requested = False
            self.ready.clear()
            self.cond.notify_all()

    def progress_pct(self) -> int:
        if self.file_size <= 0:
            return 100 if self.finished else 0
        return min(100, int((self.bytes_downloaded * 100) / self.file_size))


@dataclass
class OCRJob:
    chat_id: int
    domain: str
    channel_name: str
    message: Any
    tg_age_s: float
    is_video: bool
    fingerprint: str
    file_size: int = 0
    context: Any = None
    completion: asyncio.Future | None = None
    enqueued_at: float = field(default_factory=time.monotonic)


class _RapidEngineAdapter:
    """Normalize RapidOCR 2.x/3.x output to the legacy tuple used here."""

    def __init__(self, engine: Any):
        self.engine = engine

    @staticmethod
    def _rows(output: Any) -> list[list[Any]]:
        # rapidocr>=3 returns an object with txts/scores/boxes.  Older builds
        # return ``(rows, elapsed)`` where each row is [box, text, score].
        raw_txts = getattr(output, "txts", None)
        raw_scores = getattr(output, "scores", None)
        raw_boxes = getattr(output, "boxes", None)
        txts = list(raw_txts) if raw_txts is not None else []
        scores = list(raw_scores) if raw_scores is not None else []
        boxes = list(raw_boxes) if raw_boxes is not None else []
        if txts:
            return [
                [boxes[i] if i < len(boxes) else None, str(text),
                 float(scores[i]) if i < len(scores) else 0.0]
                for i, text in enumerate(txts)
            ]
        if isinstance(output, tuple) and output:
            candidate = output[0]
            if isinstance(candidate, (list, tuple)):
                return list(candidate)
        if isinstance(output, (list, tuple)):
            return list(output)
        return []

    def __call__(self, image: Any) -> tuple[list[list[Any]], None]:
        try:
            output = self.engine(image, use_cls=False)
        except TypeError:
            output = self.engine(image)
        return self._rows(output), None

    def text_rec(self, images: list[Any]) -> tuple[list[tuple[str, float]], None]:
        rows: list[tuple[str, float]] = []
        for image in images:
            try:
                try:
                    output = self.engine(
                        image, use_det=False, use_cls=False, use_rec=True
                    )
                except TypeError:
                    output = self.engine(image)
                parsed = self._rows(output)
                if parsed:
                    row = parsed[0]
                    rows.append((str(row[1]).strip(), float(row[2])))
                else:
                    rows.append(("", 0.0))
            except Exception:
                rows.append(("", 0.0))
        return rows, None


def _gg88_grid_crops(frame: Any) -> list[Any]:
    """Return visible text crops from the nine green GG88 promo-video cells."""
    import cv2

    height, width = frame.shape[:2]
    if not 0.76 <= width / height <= 0.84:
        return []

    def crop(left, top, right, bottom):
        return frame[
            round(top * height / 1350):round(bottom * height / 1350),
            round(left * width / 1080):round(right * width / 1080),
        ]

    cells = [(x, y) for y in (221, 284, 348, 409) for x in (4, 173)] + [(95, 477)]
    borders = 0
    visible = []
    for x, y in cells:
        edge = cv2.cvtColor(crop(x + 32, y, x + 122, y + 5), cv2.COLOR_BGR2HSV)
        green = cv2.inRange(edge, (64, 95, 145), (96, 255, 255))
        borders += cv2.countNonZero(green) >= green.size * 0.18
        text = crop(x + 10, y + 7, x + 145, y + 44)
        bright = cv2.inRange(cv2.cvtColor(text, cv2.COLOR_BGR2GRAY), 175, 255)
        if cv2.countNonZero(bright) >= bright.size * 0.045:
            visible.append(text)
    return visible if borders >= 7 else []


class MediaOCRService:
    def __init__(
        self,
        client: Any,
        settings: Settings,
        on_codes: Callable[..., int],
        logger: logging.Logger,
    ):
        self.client = client
        self.settings = settings
        self.on_codes = on_codes
        self.logger = logger
        self._queues: dict[str, asyncio.Queue[OCRJob]] = {}
        self._download_slots = asyncio.Semaphore(max(1, Config.MAX_CONCURRENT_MEDIA_DOWNLOADS))
        self._seen_media: dict[str, float] = {}
        # PATCH_MARKER_2026-12-09-media-breaker: domain nào vừa tải video 0 byte thì tạm không tải video
        # cùng domain trong OCR_MEDIA_BREAKER_SECONDS, tránh các bản sao cùng video chờ 40s rồi cũng hỏng.
        self._media_breaker_until: dict[str, float] = {}
        self._media_zero_byte_streak: dict[str, int] = {}
        self._workers: list[asyncio.Task] = []
        self._media_cleanup_tasks: set[asyncio.Task] = set()
        self._engine_local = threading.local()
        self._validator_cls = None
        # Pool luồng riêng ở mức ưu tiên thấp (BELOW_NORMAL) để OCR tách hẳn khỏi event loop và trình duyệt Edge
        self._pool_size = max(2, int(getattr(settings, "max_concurrent_ocr", 2)))
        self._ocr_executor = ThreadPoolExecutor(
            max_workers=self._pool_size,
            thread_name_prefix="autobot-ocr",
            initializer=_lower_current_thread_priority,
        )
        # Luồng executor riêng biệt cho XX8 để video XX8 không chiếm slot OCR của XX88 / LLWIN / kênh khác
        self._xx8_dedicated = _env_bool("XX8_DEDICATED_OCR_LANE", True)
        self._xx8_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="autobot-xx8-ocr",
            initializer=_lower_current_thread_priority,
        )
        self._dl_workers = max(2, min(6, _env_int("OCR_DL_WORKERS", 3)))
        self._same_dc_workers = max(2, min(6, _env_int("OCR_SAME_DC_WORKERS", 4)))
        self._media_chunk_timeout = max(1.0, min(15.0, _env_float("OCR_MEDIA_CHUNK_TIMEOUT_SEC", 4.0)))
        # Timeout riêng cho làn dùng chung (DC khác nhà, không có làn cách ly): mặc định 6s để chunk treo bị requeue sớm.
        self._shared_chunk_timeout = max(2.0, min(15.0, _env_float("OCR_SHARED_CHUNK_TIMEOUT_SEC", 6.0)))
        # Chunk streaming tối đa 256KB giúp chunk 0 + hộp moov về nhanh gấp đôi và OCR quét song song ngay (không chờ tải 100%)
        chunk_kb = _env_int("OCR_DL_CHUNK_KB", 256)
        self._dl_chunk_size = max(65536, min(262144, (chunk_kb // 64 or 1) * 65536))
        remote_kb = _env_int("OCR_REMOTE_CHUNK_KB", 256)
        self._remote_chunk_size = max(65536, min(262144, (remote_kb // 64 or 1) * 65536))
        self._max_image_side = max(640, min(2560, _env_int("OCR_MAX_IMAGE_SIDE", 1280)))
        self._sample_sec = max(0.25, _env_float("OCR_SAMPLE_SEC", 0.5))
        # LUÔN LUÔN tua nhanh tối thiểu x2.0 cho toàn bộ luồng OCR video (không bao giờ hạ dưới x2)
        self._video_speed = max(2.0, min(4.0, _env_float("OCR_VIDEO_SPEED_MULTIPLIER", 2.0)))
        self._frame_width = max(640, _env_int("OCR_FRAME_WIDTH", _MAX_OCR_VIDEO_WIDTH))
        # Ngưỡng xác nhận ngay khung đầu (0.84) để có mã chuẩn là bắn liền không chờ khung 2
        self._confirm_conf = min(0.99, max(0.75, _env_float("OCR_CONFIRM_CONF", 0.84)))
        # Luôn bằng 1: có mã nào bắn nhập ngay mã đó, không gom chờ mã tiếp theo
        self._emit_batch_size = 1
        self._max_codes_per_video = max(1, _env_int("OCR_MAX_CODES_PER_VIDEO", 40))
        # XX88 OCR mới: mặc định chỉ bắt chuỗi có ký tự đặc biệt rồi xóa sạch ký tự đặc biệt trước khi nhập
        self._xx88_require_special = _env_bool("XX88_OCR_REQUIRE_SPECIAL_CHARS", True)
        xx88_len = max(4, min(12, _env_int("XX88_OCR_CODE_LENGTH", 6)))
        self._xx88_min_len = max(4, min(12, _env_int("XX88_OCR_MIN_LENGTH", xx88_len)))
        self._xx88_max_len = max(self._xx88_min_len, min(12, _env_int("XX88_OCR_MAX_LENGTH", xx88_len)))
        self._xx88_min_conf = min(0.95, max(0.45, _env_float("XX88_OCR_MIN_CONF", 0.62)))
        self._xx88_confirm_conf = min(0.99, max(self._xx88_min_conf, _env_float("XX88_OCR_CONFIRM_CONF", 0.85)))
        # Tắt chế độ chờ 2 mốc cuối (7s/14s) làm mặc định để OCR trượt x2 ngay từ đầu file khi mới tải 10-20%
        self._xx88_two_point_mode = _env_bool("XX88_OCR_TWO_POINT_MODE", False)
        # XX8 OCR: cắt cứng ở giây 15 (15s sau lặp lại) + dùng lưới 20 ô tự động
        self._xx8_max_video_sec = max(5.0, min(30.0, _env_float("XX8_OCR_MAX_VIDEO_SEC", 15.0)))
        self._xx8_fast_pill_mode = _env_bool("XX8_OCR_FAST_PILL_MODE", True)
        # Bộ đọc XX8 đa màu (module tách riêng xx8_color_ocr.py). Tắt bằng XX8_COLOR_OCR=0.
        # XX8_COLOR_SHADOW=1: chỉ chạy song song và ghi log, vẫn bắn mã bằng đường cũ.
        self._xx8_color_mode = _env_bool("XX8_COLOR_OCR", True)
        self._xx8_color_shadow = _env_bool("XX8_COLOR_SHADOW", False)
        self._xx8_color_step_sec = max(0.25, min(1.0, _env_float("XX8_COLOR_STEP_SEC", 0.4)))
        # 78WIN OCR: chỉ bắt các ô có kèm >= 2 ký tự đặc biệt, tua nhanh x2 + bắn ngay
        self._78win_min_special = max(1, _env_int("SEVEN8WIN_OCR_MIN_SPECIAL_CHARS", int(getattr(Config, "SEVEN8WIN_OCR_MIN_SPECIAL_CHARS", 2))))
        self._78win_min_len = max(4, min(15, _env_int("SEVEN8WIN_OCR_MIN_LENGTH", int(getattr(Config, "SEVEN8WIN_OCR_MIN_LENGTH", 6)))))
        self._78win_max_len = max(self._78win_min_len, min(20, _env_int("SEVEN8WIN_OCR_MAX_LENGTH", int(getattr(Config, "SEVEN8WIN_OCR_MAX_LENGTH", 15)))))
        self._78win_strip_special = _env_bool("SEVEN8WIN_STRIP_SPECIAL_CHARS", bool(getattr(Config, "SEVEN8WIN_STRIP_SPECIAL_CHARS", True)))
        self._78win_min_conf = min(0.95, max(0.45, _env_float("SEVEN8WIN_OCR_MIN_CONF", 0.65)))
        self._78win_confirm_conf = min(0.99, max(self._78win_min_conf, _env_float("SEVEN8WIN_OCR_CONFIRM_CONF", 0.82)))

    def _get_validator(self):
        if self._validator_cls is None:
            self._validator_cls = CodeValidator
        return self._validator_cls

    def _recognized_codes(self, result, domain, *, min_conf: float = 0.75) -> list[str]:
        return [code for code, _ in self._recognized_pairs(result, domain, min_conf=min_conf)]

    def _validate_xx88_special_code(self, code: str, domain: str, validator: Any) -> str | None:
        """Kiểm duyệt mã XX88 đã gỡ ký tự đặc biệt (vẫn giữ mã 6 chữ cái không số như MGAIDR, JRWXXP)."""
        verdict = validator.validate_code(code, "https://" + domain, source="spoiler")
        if verdict.get("valid"):
            return str(verdict.get("clean_code") or code)
        # Nếu mã 100% chữ hoa (VD: MGAIDR, JRWXXP, ETRKBZ, VSVWWX, YYZEDA, LRPAHY) và chỉ bị chặn vì thiếu số
        if code.isalpha() and len(set(code)) >= 3:
            reason = str(verdict.get("reason") or "").lower()
            blocked_reasons = ("blacklist", "fake", "sequential", "domain", "link", "site", "length", "junk")
            if not any(tag in reason for tag in blocked_reasons):
                is_fake = getattr(validator, "is_likely_fake", None)
                is_seq = getattr(validator, "is_sequential_code", None)
                if (not callable(is_fake) or not is_fake(code)) and (not callable(is_seq) or not is_seq(code)):
                    return code
        return None

    def _recognized_pairs(self, result, domain, *, min_conf: float = 0.75, source: str = "ocr") -> list[tuple[str, float]]:
        """Bóc mã theo TỪNG dòng OCR: XX88 chỉ bắt chuỗi có ký tự đặc biệt rồi xóa sạch dấu; site khác giữ nguyên."""
        validator = self._get_validator()
        dom = (domain or "").lower()
        xx88_special_only = dom == "xx88code.com" and self._xx88_require_special
        is_78win_special = dom == "code78k.online"
        is_fly88_img = dom == "fly88code.com"
        accepted: list[tuple[str, float]] = []
        seen: set[str] = set()
        for item in result or ():
            try:
                if len(item) < 3 or float(item[2]) < min_conf:
                    continue
                text = str(item[1])
                item_conf = float(item[2])
            except (ValueError, TypeError, IndexError):
                continue
            if is_78win_special:
                for cand in _extract_78win_special_codes(
                    text,
                    min_len=self._78win_min_len,
                    max_len=self._78win_max_len,
                    min_special=self._78win_min_special,
                    strip_special=self._78win_strip_special,
                ):
                    key_u = cand.upper()
                    if key_u in seen:
                        continue
                    final = self._validate_xx88_special_code(cand, dom, validator) if self._78win_strip_special else cand
                    if not final or final.upper() in seen:
                        continue
                    seen.add(final.upper())
                    accepted.append((final, item_conf))
                continue
            if is_fly88_img:
                for cand in _extract_fly88_9char_codes(text):
                    if cand not in seen:
                        seen.add(cand)
                        accepted.append((cand, item_conf))
                continue
            if xx88_special_only:
                for cand in _extract_xx88_special_codes(
                    text, min_len=self._xx88_min_len, max_len=self._xx88_max_len
                ):
                    if cand in seen:
                        continue
                    final = self._validate_xx88_special_code(cand, dom, validator)
                    if not final or final in seen:
                        continue
                    seen.add(final)
                    accepted.append((final, item_conf))
                continue
            for part in _SPLIT_RE.split(text):
                raw = part.strip(_STRIP_CHARS)
                if not raw:
                    continue
                candidates: list[str] = []
                if _RAW_TOKEN_RE.match(raw):
                    candidates.append(raw)
                stripped = _NON_ALNUM_RE.sub("", raw)
                if 6 <= len(stripped) <= 10 and stripped != raw:
                    candidates.append(stripped)
                for cand in candidates:
                    up = cand.upper()
                    if cand.isalpha() and up in _OCR_BANNER_WORDS:
                        continue
                    if _TIME_TOKEN_RE.match(up) or _PROMO_JUNK_RE.match(up):
                        continue
                    if any(sub in up for sub in _OCR_BANNER_SUBSTRINGS):
                        continue
                    # Phải có cả chữ và số, trừ mã XX8 toàn chữ 8 ký tự trộn hoa/thường (VD wztKenlq)
                    has_mix = any(c.isalpha() for c in cand) and any(c.isdigit() for c in cand)
                    xx8_alpha = (
                        len(cand) == 8
                        and cand.isalpha()
                        and any(c.isupper() for c in cand)
                        and any(c.islower() for c in cand)
                    )
                    gg88_grid_alpha = source == "gg88_grid_ocr" and len(cand) == 6 and cand.isalpha()
                    if not has_mix and not xx8_alpha and not gg88_grid_alpha:
                        continue
                    for final in extract_text_codes(
                        cand, domain, require_alnum_mix=False, source=source
                    ):
                        if final in seen:
                            continue
                        seen.add(final)
                        accepted.append((final, item_conf))
        return accepted

    def _home_dc_id(self) -> int | None:
        session = getattr(self.client, "session", None)
        dc = getattr(session, "dc_id", None)
        try:
            return int(dc) if dc is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_case_sensitive(domain: str) -> bool:
        dom = (domain or "").lower()
        return any(hint in dom for hint in _CASE_SENSITIVE_DOMAINS)

    def _get_engine(self):
        engine = getattr(self._engine_local, "engine", None)
        if engine is None:
            from rapidocr import RapidOCR
            det_side = max(480, min(960, _env_int("OCR_DET_LIMIT_SIDE", 640)))
            ort_threads = max(1, min(4, _env_int("OMP_NUM_THREADS", 2)))
            try:
                raw_engine = RapidOCR(params={
                    "Det.limit_side_len": det_side,
                    "Det.limit_type": "max",
                    "EngineConfig.onnxruntime.intra_op_num_threads": ort_threads,
                    "EngineConfig.onnxruntime.inter_op_num_threads": 1,
                })
            except Exception:
                try:
                    raw_engine = RapidOCR(params={
                        "Det.limit_side_len": det_side,
                        "Det.limit_type": "max",
                    })
                except Exception:
                    raw_engine = RapidOCR()
            engine = _RapidEngineAdapter(raw_engine)
            self._engine_local.engine = engine
        return engine

    def _get_xx8_recognizer(self):
        """Tái sử dụng bộ rec của RapidOCR đã nạp sẵn trên luồng hiện tại (tránh nhân đôi RAM/cold-start)."""
        rec = getattr(self._engine_local, "xx8_recognizer", None)
        if rec is not None:
            return rec if rec is not False else None
        try:
            engine = self._get_engine()
            text_rec = getattr(engine, "text_rec", None)
            if callable(text_rec):
                self._engine_local.xx8_recognizer = text_rec
                return text_rec
        except Exception:
            pass
        self._engine_local.xx8_recognizer = False
        return None

    def _warmup_one_thread(self) -> None:
        """Nạp model và chạy 1 khung mồi siêu nhẹ để ONNX phân bổ sẵn bộ nhớ trên luồng này."""
        engine = self._get_engine()
        if getattr(self._engine_local, "warmed", False):
            return
        try:
            import numpy as np
            dummy = np.full((64, 128, 3), 255, dtype=np.uint8)
            engine(dummy)
        except Exception:
            pass
        self._engine_local.warmed = True

    @staticmethod
    def media_fingerprint(message: Any) -> tuple[str, bool, float]:
        doc, photo = _ocr_extract_media(message)
        if doc is not None:
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            size_mb = float(getattr(doc, "size", 0) or 0) / (1024 * 1024)
            is_video = mime.startswith("video/") or mime == "image/gif"
            dur = 0.0
            for attr in getattr(doc, "attributes", None) or ():
                if hasattr(attr, "duration"):
                    dur = round(float(getattr(attr, "duration", 0) or 0), 1)
                    break
            doc_id = getattr(doc, "id", None)
            fp = f"doc:{doc_id}:{int(getattr(doc, 'size', 0) or 0)}:{mime}:{dur}" if doc_id is not None else ""
            return fp, is_video, size_mb
        if photo is not None:
            pid = getattr(photo, "id", 0)
            sizes = getattr(photo, "sizes", None) or ()
            last_sz = getattr(sizes[-1], "size", 0) if sizes else 0
            return f"img:{pid}:{last_sz}", False, 0.2

        return "", False, 0.0

    def try_enqueue(
        self,
        chat_id: int,
        cfg: dict[str, Any],
        message: Any,
        tg_age_s: float,
        *,
        context: Any = None,
        completion: asyncio.Future | None = None,
    ) -> bool:
        # PATCH_MARKER_2026-12-02-xx8-video-skip-log: mọi nhánh bỏ qua đều ghi [OCR-SKIP] lý do,
        # thay vì return False im lặng khiến log chỉ hiện "nhận tin không có mã" không rõ nguyên nhân.
        _dom0 = _cfg_domain(cfg)
        _ch0 = str(cfg.get("name") or chat_id)
        _te_doc, _te_photo = _ocr_extract_media(message)
        if not getattr(message, "media", None) and _te_doc is None and _te_photo is None:
            return False

        def _skip(reason: str) -> bool:
            if completion is not None and not completion.done():
                completion.set_result({"accepted": False, "skip_reason": reason})
            return False

        if cfg.get("spoiler_only", False):
            self.logger.info("[OCR-SKIP] reason=spoiler_only [%s]", _ch0, extra={"site_tag": site_tag(_dom0)})
            return _skip("spoiler_only")

        ocr_enabled = bool(cfg.get("ocr_enabled", cfg.get("has_video", False)))
        if not ocr_enabled:
            self.logger.info("[OCR-SKIP] reason=ocr_disabled [%s]", _ch0, extra={"site_tag": site_tag(_dom0)})
            return _skip("ocr_disabled")

        dom = _dom0
        site_cfg = getattr(self.settings, "sites", {}).get(dom, {})
        max_age = float(site_cfg.get("code_max_age_sec", self.settings.default_code_max_age_sec))
        if float(tg_age_s) >= max_age:
            self.logger.info("[OCR-SKIP] reason=age tg_age=%.1fs max_age=%.1fs [%s]", float(tg_age_s), max_age, _ch0, extra={"site_tag": site_tag(_dom0)})
            # Tin đã quá hạn thì mã cũng hết hạn: báo "expired" để ocr_media_worker KHÔNG rơi sang
            # đường tải legacy (process_image_from_telegram chờ tới 300s và giữ luôn luồng site + slot OCR chung).
            if completion is not None and not completion.done():
                completion.set_result({"accepted": False, "skip_reason": "expired"})
            return False

        # Chỉ bỏ OCR khi spoiler thực sự chứa mã hợp lệ (tránh spoiler quảng cáo làm rơi video)
        entities = getattr(message, "entities", None) or ()
        if any(type(e).__name__ == "MessageEntitySpoiler" for e in entities) or getattr(message, "rich_message", None) is not None:
            try:
                spans = extract_spoilers_utf16(message, dom)
                if spans and any(extract_text_codes(sp, dom, require_alnum_mix=False) for sp in spans):
                    return _skip("has_valid_spoiler_code")
            except Exception:
                pass

        fp, is_video, size_mb = self.media_fingerprint(message)
        fp = f"{dom}:{fp}" if fp else ""
        if not fp:
            self.logger.info("[OCR-SKIP] reason=no_fingerprint [%s]", _ch0, extra={"site_tag": site_tag(_dom0)})
            return False

        video_allowed = bool(cfg.get("ocr_video_enabled", cfg.get("has_video", False)))
        if is_video and (
            not video_allowed or (chat_id in MIRROR_VIDEO_MUTE_IDS and "ocr_video_enabled" not in cfg)
        ):
            self.logger.info("[OCR-SKIP] reason=video_not_allowed [%s]", _ch0, extra={"site_tag": site_tag(_dom0)})
            return _skip("video_not_allowed")

        max_mb = float(cfg.get("max_video_mb", self.settings.max_ocr_video_mb))
        if is_video and dom == "getcodexx8bonus.pages.dev":
            xx8_env_mb = _env_float("XX8_MAX_OCR_VIDEO_MB", float(getattr(Config, "XX8_MAX_OCR_VIDEO_MB", 45.0)))
            if xx8_env_mb > 0:
                max_mb = max(max_mb, xx8_env_mb)
        elif is_video and dom == "llwincode.com":
            llwin_env_mb = _env_float("LLWIN_MAX_OCR_VIDEO_MB", float(getattr(Config, "LLWIN_MAX_OCR_VIDEO_MB", 50.0)))
            if llwin_env_mb > 0:
                max_mb = llwin_env_mb
        elif is_video and dom == "code78k.online":
            s78_env_mb = _env_float("SEVEN8WIN_MAX_OCR_VIDEO_MB", float(getattr(Config, "SEVEN8WIN_MAX_OCR_VIDEO_MB", 50.0)))
            if s78_env_mb > 0:
                max_mb = s78_env_mb
        if is_video and size_mb > max_mb:
            self.logger.info("[OCR-SKIP] reason=size size=%.1fMB max=%.1fMB [%s]", size_mb, max_mb, _ch0, extra={"site_tag": site_tag(_dom0)})
            return _skip("size_limit")

        now = time.monotonic()
        if len(self._seen_media) > 1000:
            self._seen_media = {k: v for k, v in self._seen_media.items() if now - v < 600}
        if fp in self._seen_media and (now - self._seen_media[fp]) < 600:
            self.logger.info("[OCR-SKIP] reason=dedupe fp=%s [%s]", fp, _ch0, extra={"site_tag": site_tag(_dom0)})
            if completion is not None and not completion.done():
                completion.set_result({"accepted": False, "skip_reason": "duplicate_media"})
            return False
        target_q = self._queues.get(dom)
        if target_q is None:
            target_q = asyncio.Queue(maxsize=8)
            self._queues[dom] = target_q
            executor = self._xx8_executor if self._xx8_dedicated and dom == "getcodexx8bonus.pages.dev" else None
            # PATCH 2026-12-13: nhiều video cùng domain (LLwin 4 kênh) quét song song thay vì xếp hàng 45s/video.
            # XX8 có executor riêng nên giữ 1 consumer như cũ.
            _n_scan = 1 if executor is not None else max(
                1, int(getattr(Config, "OCR_SCAN_WORKERS_PER_DOMAIN", 2) or 1)
            )
            for _si in range(_n_scan):
                self._workers.append(asyncio.create_task(
                    self._run_queue(target_q, executor=executor),
                    name=f"ocr-scan-{dom}" if _n_scan == 1 else f"ocr-scan-{dom}-{_si + 1}",
                ))
        if target_q.full():
            self.logger.warning("[OCR-SKIP] reason=site_queue_full [%s]", _ch0)
            return _skip("site_queue_full")
        self._seen_media[fp] = now

        doc, _ = _ocr_extract_media(message)
        job = OCRJob(
            chat_id=chat_id,
            domain=dom,
            channel_name=str(cfg.get("name") or chat_id),
            message=message,
            tg_age_s=tg_age_s,
            is_video=is_video,
            fingerprint=fp,
            file_size=int(getattr(doc, "size", 0) or 0) if doc is not None else 0,
            context=context,
            completion=completion,
        )
        target_q.put_nowait(job)
        self.logger.info(
            "🎞️ OCR nhận %s [%s] (%.1fMB • trễ %.1fs%s)",
            "video" if is_video else "ảnh",
            job.channel_name,
            size_mb,
            tg_age_s,
            f" • luồng {dom} • dc={getattr(doc, 'dc_id', None)}/home={self._home_dc_id()}",
            extra={"site_tag": site_tag(job.domain)},
        )
        return True

    async def enqueue_and_wait(
        self,
        chat_id: int,
        cfg: dict[str, Any],
        message: Any,
        tg_age_s: float,
        *,
        context: Any = None,
    ) -> dict[str, Any] | None:
        """Queue one media item and wait for its bounded OCR lifecycle."""
        completion = asyncio.get_running_loop().create_future()
        if not self.try_enqueue(
            chat_id,
            cfg,
            message,
            tg_age_s,
            context=context,
            completion=completion,
        ):
            return completion.result() if completion.done() else None
        return await asyncio.shield(completion)

    async def _warmup_engine(self) -> None:
        try:
            # Nhường CPU 2s đầu lúc khởi động cho Edge CDP và kết nối Telegram
            await asyncio.sleep(2.0)
            loop = asyncio.get_running_loop()
            # Nạp đồng thời trên mọi luồng pool chung + luồng riêng XX8 để không bị cold-start
            barrier = threading.Barrier(self._pool_size, timeout=10.0)

            def _warm_worker() -> None:
                self._warmup_one_thread()
                try:
                    barrier.wait()
                except Exception:
                    pass

            tasks = [loop.run_in_executor(self._ocr_executor, _warm_worker) for _ in range(self._pool_size)]
            if self._xx8_dedicated:
                tasks.append(loop.run_in_executor(self._xx8_executor, self._warmup_one_thread))
            await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as exc:
            self.logger.warning("Bỏ qua nạp trước OCR: %s", type(exc).__name__, extra={"site_tag": "SYSTEM"})

    async def _prewarm_media_dc(self) -> None:
        raw = (os.getenv("MEDIA_DC_PREWARM") or "").strip()
        fn = getattr(self.client, "prewarm_media_dc", None)
        if not raw or not callable(fn):
            return
        # Chờ Telegram client kết nối xong trước khi xuất auth sang Media-DC (tránh ConnectionError khi vừa khởi động)
        is_conn = getattr(self.client, "is_connected", None)
        if callable(is_conn):
            wait_end = time.monotonic() + 15.0
            while not is_conn() and time.monotonic() < wait_end:
                await asyncio.sleep(0.25)
            if not is_conn():
                return
        home_dc = self._home_dc_id()
        for item in raw.split(","):
            part = item.strip()
            if not part:
                continue
            try:
                dc_s, *lanes_s = part.split(":")
                dc_num = int(dc_s)
                if home_dc is not None and dc_num == home_dc:
                    continue
                await fn(dc_num, lanes=int(lanes_s[0]) if lanes_s else 2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.warning(
                    "Bỏ qua nạp trước Media-DC %s: %s",
                    part,
                    type(exc).__name__,
                    extra={"site_tag": "SYSTEM"},
                )

    async def start(self) -> None:
        self._workers.append(asyncio.create_task(self._warmup_engine(), name="ocr-warmup"))
        self._workers.append(asyncio.create_task(self._prewarm_media_dc(), name="ocr-media-prewarm"))

    async def stop(self) -> None:
        for q in list(self._queues.values()):
            while True:
                try:
                    pending_job = q.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if pending_job.completion is not None and not pending_job.completion.done():
                    pending_job.completion.set_result({"accepted": False, "skip_reason": "shutdown"})
                try:
                    q.task_done()
                except Exception:
                    pass
        for t in self._workers:
            t.cancel()
        if self._workers:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._workers, return_exceptions=True),
                    timeout=3.0,
                )
            except asyncio.TimeoutError:
                pass
        self._workers.clear()
        if self._media_cleanup_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(self._media_cleanup_tasks), return_exceptions=True),
                    timeout=3.0,
                )
            except asyncio.TimeoutError:
                for task in list(self._media_cleanup_tasks):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*list(self._media_cleanup_tasks), return_exceptions=True)
        for ex in (self._ocr_executor, self._xx8_executor):
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                try:
                    ex.shutdown(wait=False)
                except Exception:
                    pass
            except Exception:
                pass

    def _scan_image_sync(self, path: str, domain: str, deadline: float | None = None) -> list[str]:
        engine = self._get_engine()
        img = None
        view = None
        try:
            import cv2
            img = cv2.imread(path)
            if img is not None:
                h, w = img.shape[:2]
                max_side = max(h, w)
                if max_side > self._max_image_side:
                    scale = self._max_image_side / float(max_side)
                    view = cv2.resize(
                        img,
                        (max(1, int(w * scale)), max(1, int(h * scale))),
                        interpolation=cv2.INTER_AREA,
                    )
                else:
                    view = img
        except Exception:
            img = None
            view = None

        dom_low = (domain or "").lower()
        img_min_conf = self._xx88_min_conf if (dom_low == "xx88code.com" and self._xx88_require_special) else 0.75
        if dom_low == "xx88code.com" and self._xx88_require_special and img is not None:
            recognize = getattr(engine, "text_rec", None)
            if callable(recognize):
                try:
                    import cv2
                    pill_grid = _XX88PillGrid(
                        cv2,
                        recognize,
                        min_len=self._xx88_min_len,
                        max_len=self._xx88_max_len,
                        min_conf=self._xx88_min_conf,
                        confirm_conf=self._xx88_confirm_conf,
                    )
                    pill_hits = pill_grid.read(img)
                    if pill_hits:
                        validator = self._get_validator()
                        fast_codes: list[str] = []
                        seen_fast: set[str] = set()
                        for _cell, cand, _conf, _ver in pill_hits:
                            final = self._validate_xx88_special_code(cand, dom_low, validator)
                            if final and final not in seen_fast:
                                seen_fast.add(final)
                                fast_codes.append(final)
                        if fast_codes:
                            return fast_codes
                except Exception:
                    pass
        result, _ = engine(view if view is not None else path)
        codes = self._recognized_codes(result, domain, min_conf=img_min_conf) if result else []
        if codes:
            return codes
        if deadline is not None and time.monotonic() >= deadline:
            return []
        try:
            import cv2
            src = view if view is not None else cv2.imread(path)
            if src is None:
                return []
            h, w = src.shape[:2]
            if w > 0 and w < 960:
                scale = min(2.0, 1080.0 / w)
                src = cv2.resize(src, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            gray = cv2.cvtColor(src, cv2.COLOR_BGR2GRAY)
            enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
            res2, _ = engine(enhanced)
            return self._recognized_codes(res2, domain, min_conf=img_min_conf) if res2 else []
        except Exception:
            return []

    @staticmethod
    def _near_duplicate(a: str, b: str, *, case_sensitive: bool = False) -> bool:
        """Hai mã coi như một khi trùng nhau (hoặc lệch 1 ký tự dễ nhầm với site không phân biệt hoa/thường)."""
        if case_sensitive:
            return a == b
        if a.casefold() == b.casefold():
            return True
        if len(a) != len(b):
            return False
        diffs = [(x, y) for x, y in zip(a, b) if x != y]
        if len(diffs) != 1:
            return False
        x, y = diffs[0]
        return any(x in grp and y in grp for grp in _CONFUSABLE)

    def _scan_video_sync(
        self,
        path: str,
        domain: str,
        deadline: float | None = None,
        emit: Callable[[list[str]], None] | None = None,
        stream_state: _StreamDownloadState | None = None,
        channel_name: str = "",
    ) -> list[str]:
        """Quét video song song lúc đang tải, hỗ trợ tua nhanh x2 toàn cục + lưới ô siêu tốc XX8/XX88.

        - XX8: tự định vị lưới 20 ô (5×4 / 4×5, trái/phải), cắt cứng 15s đầu (bỏ 15s lặp), dừng sớm khi đủ 20 mã.
        - XX88 (`xx88code.com`): lưới 10 ô trắng `_XX88PillGrid` + lọc ký tự đặc biệt rồi xóa sạch dấu.
        - Có mã nào đạt xác nhận là gọi emit([code]) bắn ngay lập tức (batch=1).
        """
        import cv2

        engine = self._get_engine()
        dom = (domain or "").lower()
        is_xx8 = dom == "getcodexx8bonus.pages.dev"
        is_xx88 = dom == "xx88code.com"
        is_gg88 = dom == "gg88live.tv"
        is_78win = dom == "code78k.online"
        speed = max(2.0, float(self._video_speed))
        verify_speed = max(2.0, min(speed, 2.5))
        # Luôn bật tua nhanh x2 thích ứng cho toàn bộ mọi site
        fast_mode = True
        case_sensitive = self._is_case_sensitive(dom)

        xx8_grid = None
        xx8_fast_grid = None
        xx8_color = None
        xx8_color_rejects: dict[int, int] = {}
        xx88_grid = None
        xx8_max_sec = self._xx8_max_video_sec
        if is_xx8:
            skip_head_sec = 0.0
            base_cruise = max(0.35, _env_float("XX8_OCR_FAST_STEP_SEC", 0.5))
            base_verify = max(0.20, _env_float("XX8_OCR_VERIFY_STEP_SEC", 0.35))
            base_boost = max(base_cruise, _env_float("XX8_OCR_BOOST_STEP_SEC", 0.75))
            # Với bước x2 (giới hạn 0.85s / boost 1.05s), mọi ô trong 15s đầu xuất hiện ~3 khung và dừng ở ~14.7s (<15s)
            cruise_step_sec = min(1.00, base_cruise * speed)
            verify_step_sec = min(0.75, base_verify * verify_speed)
            boost_step_sec = min(1.30, max(cruise_step_sec, base_boost * speed))
            frame_width = max(self._frame_width, _env_int("XX8_OCR_FRAME_WIDTH", 960))
            min_conf = _env_float("XX8_OCR_MIN_CONF", 0.72)
            confirm_conf = _env_float("XX8_OCR_CONFIRM_CONF", 0.86)
            max_codes = 20
            clahe_left = 2
            recognize = self._get_xx8_recognizer() or getattr(engine, "text_rec", None)  # PATCH_MARKER_2026-12-02-xx8-ocr-v6
            if callable(recognize):
                if self._xx8_fast_pill_mode:
                    xx8_fast_grid = _XX8FastPillGrid(cv2, recognize, min_conf=min_conf, confirm_conf=confirm_conf)
                else:
                    xx8_grid = _XX8CodeGrid(cv2, recognize)
                if self._xx8_color_mode:
                    try:
                        from xx8_color_ocr import ColorAgnosticGridReader, XX8 as _XX8_PROFILE
                        xx8_color = ColorAgnosticGridReader(recognize, _XX8_PROFILE)
                        # Bước lấy mẫu mịn hơn để bắt lúc ô vừa gõ xong (chỉ grab tuần tự, không seek)
                        cruise_step_sec = min(cruise_step_sec, self._xx8_color_step_sec)
                    except Exception as exc:
                        xx8_color = None
                        self.logger.warning("[XX8-COLOR] không nạp được module: %s — dùng lưới cũ", exc)
        elif is_xx88:
            skip_head_sec = max(0.0, _env_float("XX88_OCR_SKIP_HEAD_SEC", 0.0))
            base_cruise = max(0.50, _env_float("XX88_OCR_FAST_STEP_SEC", 0.9))
            base_verify = max(0.30, _env_float("XX88_OCR_VERIFY_STEP_SEC", 0.45))
            base_boost = max(base_cruise, _env_float("XX88_OCR_BOOST_STEP_SEC", 1.2))
            cruise_step_sec = min(2.4, base_cruise * speed)
            verify_step_sec = min(1.2, base_verify * verify_speed)
            boost_step_sec = min(3.0, max(cruise_step_sec, base_boost * speed))
            # Nếu rơi về nhánh detector đầy đủ thì giới hạn gọn 768px để tránh nghẽn CPU; nhánh pill-grid cắt trực tiếp ảnh gốc
            frame_width = min(max(self._frame_width, 768), _env_int("XX88_OCR_FRAME_WIDTH", 1024))
            min_conf = self._xx88_min_conf if self._xx88_require_special else 0.75
            confirm_conf = self._xx88_confirm_conf if self._xx88_require_special else self._confirm_conf
            max_codes = self._max_codes_per_video
            clahe_left = 2
            if self._xx88_require_special:
                recognize = getattr(engine, "text_rec", None)
                if callable(recognize):
                    xx88_grid = _XX88PillGrid(
                        cv2,
                        recognize,
                        min_len=self._xx88_min_len,
                        max_len=self._xx88_max_len,
                        min_conf=min_conf,
                        confirm_conf=confirm_conf,
                    )
        elif is_78win:
            skip_head_sec = max(0.0, _env_float("SEVEN8WIN_OCR_SKIP_HEAD_SEC", 0.0))
            base_cruise = max(0.35, _env_float("SEVEN8WIN_OCR_FAST_STEP_SEC", 0.45))
            base_verify = max(0.20, _env_float("SEVEN8WIN_OCR_VERIFY_STEP_SEC", 0.25))
            base_boost = max(base_cruise, _env_float("SEVEN8WIN_OCR_BOOST_STEP_SEC", 0.70))
            cruise_step_sec = min(1.5, base_cruise * speed)
            verify_step_sec = min(0.8, base_verify * verify_speed)
            boost_step_sec = min(2.0, max(cruise_step_sec, base_boost * speed))
            frame_width = max(self._frame_width, _env_int("SEVEN8WIN_OCR_FRAME_WIDTH", 1024))
            min_conf = self._78win_min_conf
            confirm_conf = self._78win_confirm_conf
            max_codes = max(20, self._max_codes_per_video)
            clahe_left = 2
        elif is_gg88:
            skip_head_sec = 0.0
            cruise_step_sec = min(0.65, 0.25 * speed)
            verify_step_sec = min(0.30, 0.18 * verify_speed)
            boost_step_sec = cruise_step_sec
            frame_width = self._frame_width
            min_conf = 0.82
            confirm_conf = self._confirm_conf
            max_codes = self._max_codes_per_video
            clahe_left = 0
        else:
            skip_head_sec = 0.0
            base_cruise = self._sample_sec
            cruise_step_sec = min(2.4, max(0.80, base_cruise * speed))
            verify_step_sec = min(1.4, max(0.50, base_cruise * verify_speed))
            boost_step_sec = min(3.0, max(cruise_step_sec, base_cruise * speed * 1.3))
            frame_width = self._frame_width
            min_conf = 0.75
            confirm_conf = self._confirm_conf
            max_codes = self._max_codes_per_video
            clahe_left = 3
        stale_stop_samples = max(5, int(round(12.0 / max(1.0, speed))))

        votes: dict[str, list] = {}        # code -> [số khung thấy, độ tin cậy cao nhất]
        confirmed: dict[str, None] = {}    # mã đã xác nhận (giữ thứ tự)
        emitted: set[str] = set()
        pending: list[str] = []
        ambiguous_gg88: set[str] = set()
        samples_since_new = 0
        prev_thumb = None
        static_reads = 0

        def flush(force: bool = False) -> None:
            if emit is None or not pending:
                return
            if not force and len(pending) < self._emit_batch_size:
                return
            batch = list(pending)
            pending.clear()
            emitted.update(batch)
            try:
                emit(batch)
            except Exception:
                pass

        def consider(code: str, conf: float, *, verified: bool = False) -> str:
            nonlocal samples_since_new
            v = votes.get(code)
            if v is None:
                votes[code] = [1, conf]
            else:
                v[0] += 1
                v[1] = max(v[1], conf)

            cluster = [code] if is_gg88 else [
                candidate for candidate in votes
                if candidate == code or self._near_duplicate(candidate, code, case_sensitive=case_sensitive)
            ]
            total = sum(votes[c][0] for c in cluster)
            winner = max(cluster, key=lambda c: (votes[c][0], votes[c][1]))
            if winner in confirmed:
                return "already"
            if not verified and total < 2 and (is_gg88 or votes[winner][1] < confirm_conf):
                return "pending_vote"
            # Nếu đã bắn 1 biến thể gần trùng rồi thì không bắn trùng thêm
            if any(self._near_duplicate(winner, prev, case_sensitive=case_sensitive) for prev in emitted):
                return "already"
            for other in list(confirmed):
                if not self._near_duplicate(winner, other, case_sensitive=case_sensitive):
                    continue
                o_count, o_best = votes[other]
                if (votes[winner][0], votes[winner][1]) <= (o_count, o_best):
                    return "already"
                if other in emitted:
                    return "already"
                del confirmed[other]
                if other in pending:
                    pending.remove(other)
                break
            confirmed[winner] = None
            pending.append(winner)
            samples_since_new = 0
            flush()
            return "confirmed"

        def remaining_time() -> float:
            if deadline is None:
                return 60.0
            return max(0.0, deadline - time.monotonic())

        # Nếu đang tải streaming: chờ đủ hộp moov (hoặc tải xong/hết hạn) trước khi mở VideoCapture
        if stream_state is not None:
            with stream_state.cond:
                while not (
                    stream_state.moov_ready
                    or stream_state.finished
                    or stream_state.failed
                    or stream_state.stop_requested
                ):
                    rem = remaining_time()
                    if rem <= 0:
                        return []
                    stream_state.cond.wait(timeout=min(0.03, rem))
                if stream_state.failed and not stream_state.finished:
                    return []

        cap = None
        opened_after_finish = False
        head_skipped = False
        frame_idx = 0
        next_ocr_frame = 0
        fps = 25.0
        total_frames = 0
        # Trạng thái quét 2 mốc động cho XX88: (T-1)/2 và (T-1)
        xx88_two_point_active = False
        xx88_target_queue: deque[tuple[str, int]] = deque()
        xx88_current_target: tuple[str, int] | None = None
        xx88_tried_frames: set[int] = set()
        xx88_verified_tags: set[str] = set()
        xx88_backup_added = False
        xx88_dur_sec = 0.0
        # Giữ khoảng đệm nhỏ (~64KB-192KB) để mở VideoCapture & OCR x2 ngay từ 5-15% file (không chờ tải 100%)
        if stream_state is not None:
            safe_margin = (
                min(192 * 1024, max(65536, stream_state.file_size // 16))
                if stream_state.file_size > 0
                else 131072
            )
        else:
            safe_margin = 0

        def advance_xx88_two_point(read_f: int, has_pending: bool) -> bool:
            nonlocal xx88_current_target, next_ocr_frame, xx88_backup_added
            xx88_tried_frames.add(read_f)
            if len(confirmed) >= max_codes:
                if stream_state is not None:
                    stream_state.request_stop()
                return False
            # Nếu khung vừa đọc có mã chưa đủ 2 phiếu, đọc thêm 1 khung kế cận 0.25s để chốt
            if has_pending and xx88_current_target is not None:
                tag = xx88_current_target[0]
                if tag in ("mid", "end") and tag not in xx88_verified_tags:
                    xx88_verified_tags.add(tag)
                    step_f = max(1, int(round(fps * 0.25)))
                    vf = (
                        min(total_frames - 2, read_f + step_f)
                        if tag == "mid"
                        else max(0, read_f - step_f)
                    )
                    if vf not in xx88_tried_frames:
                        xx88_target_queue.appendleft((f"{tag}_verify", vf))
            # Chỉ quét thêm tối đa 2 mốc dự phòng nếu cả 2 mốc chính không ra mã nào
            if not xx88_target_queue and not confirmed and not xx88_backup_added and xx88_dur_sec > 3.0:
                xx88_backup_added = True
                end_s = max(0.0, xx88_dur_sec - 1.0)
                mid_s = end_s / 2.0
                for b_tag, b_sec in (
                    ("bak1", max(0.5, end_s - 2.0)),
                    ("bak2", min(max(0.5, end_s - 0.5), mid_s + 1.5)),
                ):
                    bf = max(0, min(total_frames - 2, int(round(b_sec * fps))))
                    if bf not in xx88_tried_frames:
                        xx88_target_queue.append((b_tag, bf))
            if not xx88_target_queue:
                if stream_state is not None:
                    stream_state.request_stop()
                return False
            xx88_current_target = xx88_target_queue.popleft()
            next_ocr_frame = xx88_current_target[1]
            return True

        def wait_more_bytes(contig: int, wait_s: float = 0.035) -> bool:
            if stream_state is None:
                return False
            with stream_state.cond:
                rem = remaining_time()
                if rem <= 0:
                    return False
                stream_state.cond.wait_for(
                    lambda: stream_state.contiguous_bytes > contig
                    or stream_state.finished
                    or stream_state.failed
                    or stream_state.stop_requested,
                    timeout=min(wait_s, rem),
                )
            return True

        try:
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if stream_state is not None and stream_state.stop_requested:
                    break

                if stream_state is not None:
                    with stream_state.cond:
                        contig = stream_state.contiguous_bytes
                        dl_finished = stream_state.finished
                        dl_failed = stream_state.failed
                    if dl_failed and not dl_finished:
                        break
                else:
                    contig = 0
                    dl_finished = True

                if cap is None:
                    if not dl_finished:
                        if contig < safe_margin:
                            if not wait_more_bytes(contig):
                                break
                            continue
                        cap = cv2.VideoCapture(path, cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
                    else:
                        cap = cv2.VideoCapture(path)
                    if not cap.isOpened():
                        cap.release()
                        cap = None
                        if dl_finished:
                            break
                        if not wait_more_bytes(contig, 0.04):
                            break
                        continue
                    opened_after_finish = dl_finished
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0) or 25.0
                    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    if not head_skipped and stream_state is not None:
                        self.logger.info(
                            "⏩ [OCR-STREAM x%.1f] Bắt đầu quét song song [%s] khi mới tải %d%% (bước=%.2fs | tổng=%d khung)",
                            speed,
                            channel_name or dom,
                            stream_state.progress_pct(),
                            cruise_step_sec,
                            total_frames,
                            extra={"site_tag": site_tag(dom)},
                        )

                    # Giới hạn phần bỏ đầu theo độ dài video (hoặc đặt lịch 2 mốc động cho XX88).
                    if not head_skipped:
                        head_skipped = True
                        dur_sec = (total_frames / fps) if (total_frames > 0 and fps > 0) else 0.0
                        if is_xx88 and self._xx88_two_point_mode and total_frames > 2 and dur_sec > 0.5:
                            xx88_two_point_active = True
                            xx88_dur_sec = dur_sec
                            end_sec = max(0.0, dur_sec - 1.0)
                            mid_sec = end_sec / 2.0
                            mid_f = max(0, min(total_frames - 2, int(round(mid_sec * fps))))
                            end_f = max(0, min(total_frames - 2, int(round(end_sec * fps))))
                            if dur_sec > 2.0 and mid_f != end_f:
                                xx88_target_queue.append(("mid", mid_f))
                                xx88_target_queue.append(("end", end_f))
                                self.logger.info(
                                    "🎯 [XX88-2P] Video %.1fs [%s] → quét 2 mốc: %.1fs (khung %d) & %.1fs (khung %d)",
                                    dur_sec,
                                    channel_name or dom,
                                    mid_sec,
                                    mid_f,
                                    end_sec,
                                    end_f,
                                    extra={"site_tag": site_tag(dom)},
                                )
                            else:
                                xx88_target_queue.append(("end", end_f))
                                self.logger.info(
                                    "🎯 [XX88-2P] Video %.1fs [%s] → quét mốc %.1fs (khung %d)",
                                    dur_sec,
                                    channel_name or dom,
                                    end_sec,
                                    end_f,
                                    extra={"site_tag": site_tag(dom)},
                                )
                            xx88_current_target = xx88_target_queue.popleft()
                            next_ocr_frame = xx88_current_target[1]
                        elif skip_head_sec > 0:
                            if dur_sec > 0 and dur_sec <= skip_head_sec + 1.5:
                                effective_skip = max(0.0, dur_sec - 2.5) if dur_sec > 3.0 else 0.0
                            else:
                                effective_skip = skip_head_sec
                            start_frame = int(round(fps * effective_skip))
                            if start_frame > 0:
                                next_ocr_frame = start_frame
                                self.logger.info(
                                    "⏩ OCR cắt bỏ %.1fs đầu [%s] (bắt đầu từ khung %d/%d • tua %.1fs)",
                                    effective_skip,
                                    channel_name or dom,
                                    start_frame,
                                    total_frames,
                                    cruise_step_sec,
                                    extra={"site_tag": site_tag(dom)},
                                )

                    frame_idx = 0
                    if next_ocr_frame > 0:
                        # Chỉ seek ngay khi dữ liệu tại next_ocr_frame đã tải xuống đĩa
                        can_seek_now = dl_finished or total_frames <= 0 or stream_state is None
                        if not can_seek_now and stream_state.file_size > 0:
                            usable = max(0, contig - safe_margin)
                            safe_frame = int((usable / float(stream_state.file_size)) * total_frames)
                            can_seek_now = next_ocr_frame < safe_frame
                        if can_seek_now:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, next_ocr_frame)
                            actual = int(cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
                            frame_idx = actual if actual > 0 else 0

                if is_xx8 and (next_ocr_frame / fps) >= xx8_max_sec:
                    if stream_state is not None:
                        stream_state.request_stop()
                    break
                if total_frames > 0 and next_ocr_frame >= total_frames:
                    break

                # Khi đang tải dở, chờ phần byte chứa next_ocr_frame tải xong trước khi tua/đọc
                if stream_state is not None and not dl_finished and total_frames > 0 and stream_state.file_size > 0:
                    usable = max(0, contig - safe_margin)
                    safe_frame = int((usable / float(stream_state.file_size)) * total_frames)
                    if next_ocr_frame > 0 and next_ocr_frame >= safe_frame:
                        if not wait_more_bytes(contig, 0.035):
                            break
                        continue

                # Tua nhanh tới đúng next_ocr_frame (hỗ trợ nhảy thẳng theo mốc 2 điểm của XX88)
                ok = True
                delta = next_ocr_frame - frame_idx
                seek_threshold = 30 if xx88_two_point_active else 150
                if delta < 0 or delta >= seek_threshold:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, next_ocr_frame)
                    actual = int(cap.get(cv2.CAP_PROP_POS_FRAMES) or 0)
                    if actual >= next_ocr_frame:
                        # Keyframe seek vượt nhẹ qua đích -> đọc ngay khung tại actual thay vì grab quá thêm delta khung
                        frame_idx = actual
                        delta = 0
                    elif actual >= 0:
                        frame_idx = actual
                        delta = max(0, next_ocr_frame - frame_idx)
                while delta > 0:
                    if not cap.grab():
                        ok = False
                        break
                    frame_idx += 1
                    delta -= 1

                frame = None
                if ok:
                    ok, frame = cap.read()
                    if ok:
                        read_frame_idx = frame_idx
                        frame_idx += 1
                    else:
                        read_frame_idx = frame_idx
                else:
                    read_frame_idx = frame_idx

                if not ok or frame is None:
                    cap.release()
                    cap = None
                    if total_frames > 0 and next_ocr_frame >= total_frames:
                        break
                    if dl_finished and opened_after_finish:
                        if xx88_two_point_active and advance_xx88_two_point(next_ocr_frame, False):
                            continue
                        break
                    if dl_finished and not opened_after_finish:
                        continue
                    if not wait_more_bytes(contig, 0.04):
                        break
                    continue

                if is_xx8 and (read_frame_idx / fps) >= xx8_max_sec:
                    if stream_state is not None:
                        stream_state.request_stop()
                    break

                if xx8_color is not None:
                    _yield_if_spoiler_urgent(deadline)
                    try:
                        color_found = xx8_color.feed(frame)
                    except Exception as exc:
                        self.logger.warning("[XX8-COLOR] lỗi khi đọc: %s — lùi về lưới cũ", exc)
                        color_found = None
                    if color_found is not None and xx8_color.frames_seen >= 4 and len(xx8_color.tracker.boxes) < 2:
                        self.logger.info("[XX8-COLOR] không thấy lưới sau %d khung — lùi về lưới cũ", xx8_color.frames_seen)
                        color_found = None
                    if color_found is None:
                        xx8_color = None
                    else:
                        for cell, code, confidence in color_found:
                            valid = self._recognized_pairs(
                                [(None, code, confidence)], dom, min_conf=min_conf, source="xx8_grid_ocr",
                            )
                            if valid == [(code, confidence)]:
                                if self._xx8_color_shadow:
                                    self.logger.info("[XX8-COLOR][shadow] ô=%d mã=%s conf=%.2f t=%.1fs",
                                                     cell, code, confidence, read_frame_idx / fps)
                                else:
                                    consider(code, confidence, verified=True)
                            else:
                                # Validator loại: cho đọc lại tối đa 2 lần rồi bỏ ô đó
                                xx8_color_rejects[cell] = xx8_color_rejects.get(cell, 0) + 1
                                if xx8_color_rejects[cell] < 2:
                                    st_cell = xx8_color.cells.get(cell)
                                    if st_cell is not None:
                                        st_cell.code = ""
                                        st_cell.frame_reads.clear()
                        if not self._xx8_color_shadow:
                            next_ocr_frame = read_frame_idx + max(1, int(round(fps * cruise_step_sec)))
                            if len(confirmed) >= max_codes or xx8_color.done or (next_ocr_frame / fps) >= xx8_max_sec:
                                if stream_state is not None:
                                    stream_state.request_stop()
                                break
                            continue

                if xx8_fast_grid is not None:
                    _yield_if_spoiler_urgent(deadline)
                    fast_found = xx8_fast_grid.read(frame)
                    if fast_found is None:
                        # Khung không theo bố cục lưới 20 ô mới -> rơi về lưới 4×5 cũ (hoặc detector thường)
                        xx8_fast_grid = None
                        recognize = getattr(engine, "text_rec", None)
                        if callable(recognize):
                            xx8_grid = _XX8CodeGrid(cv2, recognize)
                    else:
                        for cell, code, confidence, verified in fast_found:
                            valid = self._recognized_pairs(
                                [(None, code, confidence)], dom, min_conf=min_conf, source="xx8_grid_ocr",
                            )
                            if valid == [(code, confidence)]:
                                consider(code, confidence, verified=verified)
                            else:
                                xx8_fast_grid.confirmed.discard(cell)
                        next_ocr_frame = read_frame_idx + max(1, int(round(fps * cruise_step_sec)))
                        if len(confirmed) >= max_codes or (next_ocr_frame / fps) >= xx8_max_sec:
                            if stream_state is not None:
                                stream_state.request_stop()
                            break
                        continue

                if xx8_grid is not None:
                    _yield_if_spoiler_urgent(deadline)
                    grid_found = xx8_grid.read(frame)
                    if grid_found is None or (read_frame_idx / fps >= 2.5 and not xx8_grid.confirmed):
                        # A different layout still gets the usual detector within the same time limit.
                        xx8_grid = None
                    else:
                        for cell, code, confidence in grid_found:
                            valid = self._recognized_pairs(
                                [(None, code, confidence)], dom, min_conf=min_conf, source="xx8_grid_ocr",
                            )
                            if valid == [(code, confidence)]:
                                consider(code, confidence, verified=True)
                            else:
                                xx8_grid.confirmed.discard(cell)
                        next_ocr_frame = read_frame_idx + max(1, int(round(fps * cruise_step_sec)))
                        if len(confirmed) >= max_codes or (next_ocr_frame / fps) >= xx8_max_sec:
                            if stream_state is not None:
                                stream_state.request_stop()
                            break
                        continue

                if xx88_grid is not None:
                    _yield_if_spoiler_urgent(deadline)
                    pill_found = xx88_grid.read(frame)
                    if pill_found is None or (xx88_two_point_active and xx88_grid.boxes is None and not pill_found):
                        # Không tìm thấy bố cục ô trắng XX88 -> tự động rơi về nhánh detector thường ngay trên khung này
                        xx88_grid = None
                    else:
                        validator = self._get_validator()
                        has_pending_pill = False
                        for cell, code, confidence, verified in pill_found:
                            final = self._validate_xx88_special_code(code, dom, validator)
                            if not final:
                                xx88_grid.done_cells.pop(cell, None)
                                continue
                            st = consider(final, confidence, verified=verified)
                            if st == "pending_vote":
                                has_pending_pill = True
                        if xx88_two_point_active:
                            if not advance_xx88_two_point(read_frame_idx, has_pending_pill):
                                break
                            continue
                        if len(confirmed) >= max_codes:
                            if stream_state is not None:
                                stream_state.request_stop()
                            break
                        hop = verify_step_sec if has_pending_pill else cruise_step_sec
                        next_ocr_frame = read_frame_idx + max(1, int(round(fps * hop)))
                        continue

                if is_gg88:
                    _yield_if_spoiler_urgent(deadline)
                    crops = _gg88_grid_crops(frame)
                    readings, _ = engine.text_rec(crops) if crops else ([], None)
                    candidates = [
                        (None, word, conf) for word, conf in readings
                        if re.fullmatch(r"[A-Z0-9]{6}", word)
                    ]
                    pending_vote = False
                    for code, conf in self._recognized_pairs(
                        candidates, dom, min_conf=min_conf, source="gg88_grid_ocr"
                    ):
                        # This grid's font renders O and 0 almost identically.
                        # A real Telegram spoiler can provide the exact spelling.
                        if "O" in code or "0" in code:
                            ambiguous_gg88.add(code)
                            continue
                        if consider(code, conf) == "pending_vote":
                            pending_vote = True
                    step = verify_step_sec if pending_vote else cruise_step_sec
                    next_ocr_frame = read_frame_idx + max(1, round(fps * step))
                    if len(confirmed) >= max_codes:
                        if stream_state is not None:
                            stream_state.request_stop()
                        break
                    continue

                # Bỏ qua khung hình gần như đứng yên để tiết kiệm CPU (tắt khi đang quét 2 mốc XX88)
                skip_static = False
                if not xx88_two_point_active:
                    try:
                        thumb = cv2.cvtColor(cv2.resize(frame, (160, 90), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
                        if prev_thumb is not None:
                            diff_score = float(cv2.absdiff(thumb, prev_thumb).mean())
                            static_thresh = 1.4 if is_xx8 else 2.2
                            static_limit = 2
                            if diff_score < static_thresh:
                                static_reads += 1
                                if static_reads >= static_limit:
                                    skip_static = True
                            else:
                                static_reads = 0
                        prev_thumb = thumb
                    except Exception:
                        pass

                if skip_static:
                    samples_since_new += 1
                    hop_sec = boost_step_sec if (fast_mode and samples_since_new >= 2) else cruise_step_sec
                    next_ocr_frame = read_frame_idx + max(1, int(round(fps * hop_sec)))
                    continue

                samples_since_new += 1
                h, w = frame.shape[:2]
                view = frame
                if w > frame_width:
                    scale = frame_width / float(w)
                    view = cv2.resize(
                        frame,
                        (frame_width, max(1, int(h * scale))),
                        interpolation=cv2.INTER_AREA,
                    )
                _yield_if_spoiler_urgent(deadline)
                res, _ = engine(view)
                found = self._recognized_pairs(res, domain, min_conf=min_conf) if res else []
                clahe_trigger = 1 if xx88_two_point_active else (2 if is_xx8 else 3)
                if not found and clahe_left > 0 and samples_since_new >= clahe_trigger:
                    clahe_left -= 1
                    try:
                        gray = cv2.cvtColor(view, cv2.COLOR_BGR2GRAY)
                        enhanced = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
                        res2, _ = engine(enhanced)
                        found = self._recognized_pairs(res2, domain, min_conf=min_conf) if res2 else []
                    except Exception:
                        found = []

                has_pending_vote = False
                if found:
                    for code, conf in found:
                        st = consider(code, conf)
                        if st == "pending_vote":
                            has_pending_vote = True
                    if len(confirmed) >= max_codes:
                        if stream_state is not None:
                            stream_state.request_stop()
                        break

                if xx88_two_point_active:
                    if not advance_xx88_two_point(read_frame_idx, has_pending_vote):
                        break
                    continue

                if not is_xx8 and samples_since_new >= stale_stop_samples and len(confirmed) >= 8:
                    if stream_state is not None:
                        stream_state.request_stop()
                    break

                # Chọn bước nhảy tua nhanh tiếp theo
                if fast_mode:
                    if has_pending_vote:
                        hop_sec = verify_step_sec
                    elif not found and samples_since_new >= 2:
                        hop_sec = boost_step_sec
                    else:
                        hop_sec = cruise_step_sec
                else:
                    hop_sec = cruise_step_sec

                next_ocr_frame = read_frame_idx + max(1, int(round(fps * hop_sec)))
        finally:
            if cap is not None:
                cap.release()
        if ambiguous_gg88:
            self.logger.info(
                "[GG88-OCR] bỏ qua %d ứng viên không phân biệt được O/0",
                len(ambiguous_gg88), extra={"site_tag": "GG88"},
            )
        flush(force=True)
        return [c for c in confirmed if c not in emitted]

    def _retire_media_lane(
        self, channel: Any, *, failed_since: float | None = None, reusable: bool = False,
    ) -> None:
        async def cleanup() -> None:
            try:
                recover = getattr(channel, "recover", None)
                release = getattr(channel, "release", None)
                if failed_since is not None and callable(recover):
                    await recover(since=failed_since)
                    return
                if reusable and callable(release):
                    await release()
                    return
            except Exception:
                self.logger.debug("[OCR-MEDIA] lane recovery or release failed", exc_info=True)
            try:
                await channel.aclose()
            except Exception:
                self.logger.debug("[OCR-MEDIA] lane cleanup failed", exc_info=True)

        task = asyncio.create_task(cleanup(), name="ocr-media-lane-cleanup")
        self._media_cleanup_tasks.add(task)
        task.add_done_callback(self._media_cleanup_tasks.discard)

    @staticmethod
    def _revive_dead_exported_senders(client: Any, target_dc: int | None = None) -> int:
        """Đánh dấu nối lại sender DC media đã rớt (tránh kẹt 60s trên Telethon 1.35)."""
        borrowed = getattr(client, "_borrowed_senders", None)
        if not isinstance(borrowed, dict):
            return 0
        revived = 0
        for dc_id, pair in list(borrowed.items()):
            if target_dc is not None and int(dc_id) != int(target_dc):
                continue
            try:
                state_obj, sender = pair
                if sender is not None and not sender.is_connected():
                    state_obj._connected = False
                    revived += 1
            except Exception:
                continue
        return revived

    @staticmethod
    async def _reset_exported_sender(client: Any, target_dc: int) -> bool:
        """PATCH_MARKER_2026-12-15-llwin-dc1-reset-retry.

        Sender DC1 có thể vẫn báo connected nhưng mọi GetFile đều treo.
        Sau khi các worker đã dừng, đóng sender đó và đánh dấu chưa kết nối
        để Telethon nối lại ở lượt borrow kế tiếp, thay vì tái dùng socket treo.
        """
        borrowed = getattr(client, "_borrowed_senders", None)
        if not isinstance(borrowed, dict):
            return False
        lock = getattr(client, "_borrow_sender_lock", None)
        acquired = False
        try:
            if lock is not None:
                await asyncio.wait_for(lock.acquire(), timeout=3.0)
                acquired = True
            pair = borrowed.get(int(target_dc))
            if not pair:
                return False
            state_obj, sender = pair
            if sender is not None:
                await asyncio.wait_for(sender.disconnect(), timeout=3.0)
            state_obj._connected = False
            return True
        except Exception:
            return False
        finally:
            if acquired:
                lock.release()

    async def _download_streaming_parallel(
        self,
        doc: Any,
        tmp_path: str,
        state: _StreamDownloadState,
        deadline: float,
        *,
        domain: str = "",
    ) -> int:
        """Tải song song ưu tiên đầu file + tự ưu tiên khối moov ở cuối file (nếu không phải faststart)
        qua các làn Media-DC tách biệt để không ảnh hưởng luồng push Telegram chính.
        """
        file_size = state.file_size
        req = state.chunk_size
        total_chunks = state.total_chunks
        dc_id = getattr(doc, "dc_id", None)
        home_dc = self._home_dc_id()
        make_channel = getattr(self.client, "new_media_download_channel", None)
        isolated = bool(dc_id and (home_dc is None or int(dc_id) != home_dc) and callable(make_channel))
        same_dc = dc_id is None or home_dc is None or int(dc_id) == home_dc
        llwin_dc1_shared = domain == "llwincode.com" and not same_dc and not isolated and int(dc_id) == 1
        schedule = ChunkSchedule(total_chunks, max_attempts=3)
        with open(tmp_path, "wb") as f:
            f.truncate(file_size)

        # Mở giữ 1 file handle ghi tuần tự/ngẫu nhiên suốt quá trình tải để giảm độ trễ mở/đóng file trên Windows
        file_handle = open(tmp_path, "r+b")

        write_lock = threading.Lock()
        download_started = time.perf_counter()
        received_bytes = 0

        async def fetch_one_chunk(idx: int, dl_client: Any) -> bytes:
            nonlocal received_bytes
            r_start = idx * req
            r_end = min(file_size, r_start + req)
            expected_len = r_end - r_start
            restarts = 0
            while True:
                if state.stop_requested:
                    return b""
                if time.monotonic() >= deadline:
                    raise TimeoutError("download deadline")
                buf = bytearray()
                pos = r_start
                try:
                    # Read the remaining bytes if a request returns only part of the chunk.
                    while pos < r_end:
                        if state.stop_requested:
                            return b""
                        before = pos
                        stream = dl_client.iter_download(
                            doc, offset=pos, limit=1, chunk_size=min(req, r_end - pos),
                            request_size=req, file_size=file_size,
                        )
                        try:
                            async for block in stream:
                                if not block:
                                    break
                                piece = block[:r_end - pos]
                                buf.extend(piece)
                                pos += len(piece)
                                if llwin_dc1_shared:
                                    received_bytes += len(piece)
                                if pos >= r_end:
                                    break
                        finally:
                            close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
                            if callable(close):
                                await close()
                        if pos == before:
                            raise IOError(f"short read: {len(buf)}/{expected_len} bytes")
                    return bytes(buf)
                except (asyncio.CancelledError, tg_errors.FloodError):
                    raise
                except Exception:
                    restarts += 1
                    if not isolated:
                        self._revive_dead_exported_senders(self.client, dc_id)
                    if isolated or restarts > 2 or state.stop_requested:
                        raise
                    await asyncio.sleep(0.25)

        def write_chunk_sync(offset: int, payload: bytes) -> None:
            with write_lock:
                if file_handle.closed:
                    return
                file_handle.seek(offset)
                file_handle.write(payload)
                file_handle.flush()

        async def worker(lane_idx: int) -> None:
            channel = None
            ready = False
            reopened = False
            in_flight = False
            had_error = False
            try:
                while not state.stop_requested and time.monotonic() < deadline:
                    if isolated and channel is None:
                        try:
                            channel = make_channel(dc_id, lane_idx, chat_id=0, message_id=0)
                            prepare = getattr(channel, "prepare", None)
                            if callable(prepare):
                                await asyncio.wait_for(prepare(), timeout=max(0.1, min(12.0, deadline - time.monotonic())))
                            ready = True
                        except tg_errors.FloodError:
                            had_error = True
                            raise
                        except Exception as exc:
                            had_error = True
                            self.logger.info("[OCR-MEDIA] dc=%s lane=%d setup_error=%s",
                                             dc_id, lane_idx, type(exc).__name__)
                            return
                    work = await schedule.take()
                    if work is None:
                        return
                    idx, attempt = work
                    started = time.monotonic()
                    started_perf = time.perf_counter()
                    chunk_timeout = self._media_chunk_timeout if isolated else self._shared_chunk_timeout
                    if llwin_dc1_shared:
                        # PATCH_MARKER_2026-12-15-llwin-dc1-reset-retry:
                        # .env hiện tại để shared timeout 12s nên 2 lượt chunk 0
                        # đã tốn 24,3s. LLwin DC1 chốt trần 6s/chunk.
                        chunk_timeout = min(
                            chunk_timeout,
                            max(2.0, min(8.0, _env_float("LLWIN_DC1_CHUNK_TIMEOUT_SEC", 6.0))),
                        )
                    timeout = min(chunk_timeout, deadline - started)
                    try:
                        in_flight = True
                        data = await asyncio.wait_for(
                            fetch_one_chunk(idx, channel if isolated else self.client),
                            timeout=max(0.1, timeout),
                        )
                        in_flight = False
                    except (TimeoutError, OSError, ConnectionError, asyncio.IncompleteReadError, tg_errors.TimedOutError) as exc:
                        in_flight = False
                        if not isolated:
                            self._revive_dead_exported_senders(self.client, dc_id)
                            if llwin_dc1_shared and idx == 0 and attempt >= 1 and received_bytes == 0:
                                self.logger.info(
                                    "[OCR-MEDIA] LLWIN shared dc=%s chunk=0 attempt=%d elapsed_ms=%.0f "
                                    "first_chunk_ms=none received_bytes=0 error=%s action=stop_streaming",
                                    dc_id, attempt, (time.perf_counter() - download_started) * 1000,
                                    type(exc).__name__, extra={"site_tag": "LLWIN"},
                                )
                                had_error = True
                                raise
                            retrying = schedule.retry(idx)
                            self.logger.info(
                                "[OCR-MEDIA] shared dc=%s lane=%d chunk=%d attempt=%d read_ms=%.0f error=%s requeued=%s",
                                dc_id, lane_idx, idx, attempt, (time.monotonic() - started) * 1000,
                                type(exc).__name__, retrying,
                            )
                            if not retrying:
                                had_error = True
                                raise
                            await asyncio.sleep(0.25 * attempt)
                            continue
                        retrying = schedule.retry(idx)
                        self.logger.info(
                            "[OCR-MEDIA] dc=%s lane=%d chunk=%d attempt=%d read_ms=%.0f error=%s requeued=%s",
                            dc_id, lane_idx, idx, attempt, (time.monotonic() - started) * 1000,
                            type(exc).__name__, retrying,
                        )
                        self._retire_media_lane(channel, failed_since=started_perf)
                        channel = None
                        ready = False
                        if not retrying:
                            had_error = True
                            raise
                        if reopened:
                            return
                        reopened = True
                        continue
                    except BaseException:
                        had_error = True
                        raise
                    if state.stop_requested or not data:
                        schedule.abort()
                        return
                    offset = idx * req
                    await asyncio.to_thread(write_chunk_sync, offset, data)
                    if idx == 0:
                        kind, m_start, m_end = _inspect_mp4_header(data, file_size)
                        schedule.prioritize(state.register_mp4_layout(kind, m_start, m_end))
                        first_chunk_ms = (time.perf_counter() - download_started) * 1000
                        if llwin_dc1_shared:
                            self.logger.info(
                                "[OCR-MEDIA] LLWIN shared dc=%s first_chunk_ms=%.0f received_bytes=%d moov=%s",
                                dc_id, first_chunk_ms, received_bytes, kind,
                                extra={"site_tag": "LLWIN"},
                            )
                        else:
                            self.logger.debug("[OCR-MEDIA] dc=%s first_chunk_ms=%.0f moov=%s", dc_id, first_chunk_ms, kind)
                    state.mark_chunk_done(idx, len(data))
                    schedule.complete(idx)
            finally:
                if channel is not None:
                    # Chỉ giữ lại kết nối về kho khi làn sạch (không bị hủy giữa RPC và không gặp lỗi)
                    can_reuse = ready and not in_flight and not had_error and (
                        schedule.finished.is_set() or state.stop_requested
                    )
                    self._retire_media_lane(channel, reusable=can_reuse)

        # Cùng DC chính: giới hạn gọn (mặc định 3 luồng x 256KB) để không nghẽn gói tin spoiler/text trên socket chính;
        # Khác DC: dùng tối đa 4 làn Media-DC tách biệt theo OCR_DL_WORKERS
        desired_workers = self._same_dc_workers if same_dc else (max(2, min(4, self._dl_workers)) if isolated else max(2, min(3, self._dl_workers)))
        num_workers = min(desired_workers, max(1, total_chunks))
        tasks = [asyncio.create_task(worker(i)) for i in range(num_workers)]
        workers_done = asyncio.gather(*tasks)
        file_done = asyncio.create_task(schedule.finished.wait())
        try:
            done, _ = await asyncio.wait((workers_done, file_done), return_when=asyncio.FIRST_COMPLETED)
            if workers_done in done:
                workers_done.result()
            if not state.stop_requested:
                if len(state.done_chunks) != total_chunks or state.bytes_downloaded != file_size:
                    raise IOError("incomplete streaming download")
                state.mark_finished()
        finally:
            file_done.cancel()
            for t in tasks:
                if not t.done():
                    t.cancel()
            try:
                await asyncio.gather(*tasks, workers_done, file_done, return_exceptions=True)
            finally:
                with write_lock:
                    file_handle.close()

        return num_workers

    async def _download_video_with_fallback(
        self,
        message: Any,
        tmp_path: str,
        state: _StreamDownloadState,
        deadline: float,
        *,
        max_video_mb: float | None = None,
        domain: str = "",
    ) -> str:
        """Ưu tiên tải streaming song song; nếu lỗi hoặc không hỗ trợ iter_download thì rơi về download_media."""
        doc, _ = _ocr_extract_media(message)
        can_stream = (
            doc is not None
            and state.file_size > 0
            and callable(getattr(self.client, "iter_download", None))
        )
        if can_stream:
            # PATCH_MARKER_2026-12-15-llwin-dc1-reset-retry: LLwin DC1 treo
            # 0 byte thì reset borrowed sender và thử lại đúng 1 lần, thay vì
            # retry chunk trên cùng socket treo tới 24,3s.
            for stream_attempt in (1, 2):
                try:
                    timeout = max(0.05, deadline - time.monotonic())
                    used_workers = await asyncio.wait_for(
                        self._download_streaming_parallel(doc, tmp_path, state, deadline, domain=domain),
                        timeout=timeout,
                    )
                    return f"streaming x{used_workers}" + (
                        " (reset DC1 retry)" if stream_attempt == 2 else ""
                    )
                except asyncio.CancelledError:
                    raise
                except tg_errors.FloodError:
                    state.mark_failed()
                    raise
                except Exception as exc:
                    if state.finished:
                        return "streaming (đã tải đủ)"
                    if state.stop_requested:
                        return f"streaming x{self._dl_workers} (dừng sớm)"
                    _fb_dc = getattr(doc, "dc_id", None)
                    _fb_home = self._home_dc_id()
                    llwin_remote_zero = (
                        domain == "llwincode.com"
                        and state.bytes_downloaded == 0
                        and _fb_dc is not None
                        and _fb_home is not None
                        and int(_fb_dc) != _fb_home
                        and not callable(getattr(self.client, "new_media_download_channel", None))
                        and isinstance(exc, (TimeoutError, OSError, ConnectionError, tg_errors.TimedOutError))
                    )
                    if (
                        llwin_remote_zero
                        and stream_attempt == 1
                        and (deadline - time.monotonic()) > 8.0
                        and _env_bool("LLWIN_DC1_RESET_RETRY", True)
                    ):
                        reset_ok = await self._reset_exported_sender(self.client, int(_fb_dc))
                        self.logger.warning(
                            "[OCR-MEDIA] LLWIN DC%s treo 0 byte; reset sender=%s, thử lại 1 lần",
                            _fb_dc,
                            reset_ok,
                            extra={"site_tag": "LLWIN"},
                        )
                        state.reset_for_retry()
                        continue
                    # PATCH_MARKER_2026-12-09-llwin-skip-1stream: không rơi về
                    # tải 1 luồng trên cùng sender DC1 đã treo 0 byte.
                    if llwin_remote_zero and _env_bool("LLWIN_SKIP_1STREAM_ON_ZERO_BYTES", True):
                        state.mark_failed()
                        self.logger.info(
                            "[OCR-MEDIA] LLWIN bỏ tải 1 luồng: 0 byte sau streaming dc=%s error=%s",
                            _fb_dc, type(exc).__name__,
                            extra={"site_tag": "LLWIN"},
                        )
                        raise
                    self.logger.info(
                        "Tải streaming lỗi (%s) — rơi về tải 1 luồng",
                        type(exc).__name__,
                        extra={"site_tag": "SYSTEM"},
                    )
                    break

        if (
            state.stop_requested
            or (deadline - time.monotonic()) < 2.0
            or state.file_size > int(float(max_video_mb or self.settings.max_ocr_video_mb) * 1024 * 1024)
        ):
            if not state.finished:
                state.mark_failed()
            return "hết hạn streaming"
        timeout = min(30.0, max(0.05, deadline - time.monotonic()))
        fb_path = tmp_path + ".fb"
        try:
            self._revive_dead_exported_senders(self.client, getattr(doc, "dc_id", None))
            await asyncio.wait_for(self.client.download_media(doc if (doc is not None and getattr(message, "media", None) is None) else message, file=fb_path), timeout=timeout)
            fb_size = Path(fb_path).stat().st_size
            if state.file_size and fb_size != state.file_size:
                raise IOError("incomplete fallback download")
            max_bytes = int(float(max_video_mb or self.settings.max_ocr_video_mb) * 1024 * 1024)
            if fb_size <= 0 or (max_bytes > 0 and fb_size > max_bytes):
                raise IOError(f"invalid fallback file size: {fb_size}")
            if not state.file_size:
                state.file_size = fb_size

            # Copy in place so a video reader already holding the target sees the new bytes.
            def _copy_into_target() -> None:
                with open(fb_path, "rb") as src, open(tmp_path, "r+b") as dst:
                    while block := src.read(524288):
                        dst.write(block)
                    dst.truncate()

            await asyncio.to_thread(_copy_into_target)
            state.mark_finished()
            return "1 luồng"
        except BaseException:
            state.mark_failed()
            raise
        finally:
            try:
                Path(fb_path).unlink(missing_ok=True)
            except Exception:
                pass

    async def _run_queue(
        self,
        q: asyncio.Queue[OCRJob],
        *,
        executor: ThreadPoolExecutor | None = None,
    ) -> None:
        scan_executor = executor or self._ocr_executor
        while True:
            job = await q.get()
            tmp_path: str | None = None
            stream_state: _StreamDownloadState | None = None
            dl_task: asyncio.Task | None = None
            scan_task: asyncio.Task | None = None
            sent_total = 0
            emitted_codes: list[str] = []
            dl_bytes = 0
            job_error: str | None = None
            skip_reason: str | None = None
            scan_ms = 0.0
            try:
                t0 = time.perf_counter()
                queue_ms = (time.monotonic() - job.enqueued_at) * 1000.0
                age_now = job.tg_age_s + (queue_ms / 1000.0)
                max_age = float(
                    self.settings.sites.get(job.domain, {}).get(
                        "code_max_age_sec", self.settings.default_code_max_age_sec
                    )
                )
                if age_now >= max_age:
                    skip_reason = "expired"
                    self.logger.info(
                        "⏭️ OCR bỏ qua [%s]: quá hạn trước khi tải (%.1fs >= %.0fs)",
                        job.channel_name,
                        age_now,
                        max_age,
                        extra={"site_tag": site_tag(job.domain)},
                    )
                    continue

                breaker_remaining = self._media_breaker_until.get(job.domain, 0.0) - time.monotonic()
                if job.is_video and breaker_remaining > 0:
                    skip_reason = "media_breaker_open"
                    self._seen_media.pop(job.fingerprint, None)
                    self.logger.info(
                        "[OCR-SKIP] reason=media_breaker_open domain=%s msg=%s (vừa lỗi tải 0 byte)",
                        job.domain, getattr(job.message, "id", "?"),
                        extra={"site_tag": site_tag(job.domain)},
                    )
                    continue

                deadline = time.monotonic() + (max_age - age_now)
                suffix = ".mp4" if job.is_video else ".jpg"
                with tempfile.NamedTemporaryFile(delete=False, prefix="ocr_stream_", suffix=suffix) as f:
                    tmp_path = f.name

                def dispatch_batch(batch: list[str], live: bool = False) -> None:
                    nonlocal sent_total
                    if not batch:
                        return
                    total_age = job.tg_age_s + (time.monotonic() - job.enqueued_at)
                    try:
                        sent_now = self.on_codes(
                            job.domain,
                            list(batch),
                            job.channel_name,
                            tg_age_s=total_age,
                            source="ocr_video" if job.is_video else "ocr_image",
                            job=job,
                        )
                    except TypeError:
                        # Compatibility with the original callback contract.
                        sent_now = self.on_codes(
                            job.domain,
                            list(batch),
                            job.channel_name,
                            tg_age_s=total_age,
                            source="ocr_video" if job.is_video else "ocr_image",
                        )
                    sent_total += int(sent_now or 0)
                    emitted_codes.extend(batch)
                    if live:
                        pct = stream_state.progress_pct() if stream_state is not None else 100
                        self.logger.info(
                            "⚡ OCR bắn ngay [%s] %s (tải %d%% • %.1fs • gửi=%s)",
                            job.channel_name,
                            ",".join(batch),
                            pct,
                            time.perf_counter() - t0,
                            sent_now,
                            extra={"site_tag": site_tag(job.domain)},
                        )

                if not job.is_video:
                    # Ảnh nhỏ -> tải xong quét ngay trong 1 bước
                    dl_start = time.perf_counter()
                    async with self._download_slots:
                        _img_doc, _img_photo = _ocr_extract_media(job.message)
                        _img_target = (_img_photo or _img_doc) if getattr(job.message, "media", None) is None else job.message
                        await asyncio.wait_for(
                            self.client.download_media(_img_target or job.message, file=tmp_path),
                            timeout=max(0.05, deadline - time.monotonic()),
                        )
                    download_ms = (time.perf_counter() - dl_start) * 1000.0
                    dl_mode = "1 luồng"
                    if time.monotonic() >= deadline:
                        self.logger.info(
                            "⏭️ OCR bỏ qua [%s]: tải ảnh xong đã hết hạn (tải %.0fms)",
                            job.channel_name,
                            download_ms,
                            extra={"site_tag": site_tag(job.domain)},
                        )
                        continue
                    scan_start = time.perf_counter()
                    loop_img = asyncio.get_running_loop()

                    async def run_img_scan() -> list[str]:
                        return await loop_img.run_in_executor(
                            scan_executor, self._scan_image_sync, tmp_path, job.domain, deadline
                        )

                    scan_task = asyncio.create_task(run_img_scan(), name="ocr-image-scan")
                    codes = await asyncio.wait_for(
                        asyncio.shield(scan_task),
                        timeout=min(20.0, max(1.0, deadline - time.monotonic())),
                    )
                    scan_ms = (time.perf_counter() - scan_start) * 1000.0
                    if codes:
                        dispatch_batch(codes)
                else:
                    # VIDEO: Chạy TẢI STREAMING và QUÉT OCR ĐỒNG THỜI, có mã nào bắn ngay mã đó!
                    doc_obj, _ = _ocr_extract_media(job.message)
                    doc_dc = getattr(doc_obj, "dc_id", None)
                    home_dc = self._home_dc_id()
                    is_remote_dc = doc_dc is not None and home_dc is not None and int(doc_dc) != home_dc
                    if is_remote_dc:
                        # File thật >=1MB dùng chunk 256KB để giảm 50% vòng RTT sang DC1; file nhỏ <1MB giữ 128KB
                        eff_chunk = (
                            min(self._dl_chunk_size, self._remote_chunk_size)
                            if job.file_size >= 1048576
                            else min(self._dl_chunk_size, 131072)
                        )
                    else:
                        eff_chunk = self._dl_chunk_size
                    stream_state = _StreamDownloadState(job.file_size, eff_chunk)
                    loop = asyncio.get_running_loop()

                    def emit_now(batch: list[str]) -> None:
                        try:
                            loop.call_soon_threadsafe(dispatch_batch, list(batch), True)
                        except RuntimeError:
                            pass

                    dl_start = time.perf_counter()
                    dl_mode = "streaming"
                    download_ms = 0.0

                    async def run_dl() -> str:
                        nonlocal download_ms
                        try:
                            async with self._download_slots:
                                dom_max_mb = self.settings.max_ocr_video_mb
                                if job.domain == "getcodexx8bonus.pages.dev":
                                    dom_max_mb = max(dom_max_mb, _env_float("XX8_MAX_OCR_VIDEO_MB", float(getattr(Config, "XX8_MAX_OCR_VIDEO_MB", 45.0))))
                                elif job.domain == "llwincode.com":
                                    dom_max_mb = _env_float("LLWIN_MAX_OCR_VIDEO_MB", float(getattr(Config, "LLWIN_MAX_OCR_VIDEO_MB", 50.0)))
                                elif job.domain == "code78k.online":
                                    dom_max_mb = _env_float("SEVEN8WIN_MAX_OCR_VIDEO_MB", float(getattr(Config, "SEVEN8WIN_MAX_OCR_VIDEO_MB", 50.0)))
                                return await self._download_video_with_fallback(
                                    job.message, tmp_path, stream_state, deadline,
                                     max_video_mb=dom_max_mb, domain=job.domain,
                                )
                        finally:
                            download_ms = (time.perf_counter() - dl_start) * 1000.0

                    dl_task = asyncio.create_task(run_dl(), name="ocr-stream-dl")

                    async def run_vid_scan() -> list[str]:
                        nonlocal scan_ms
                        await stream_state.ready.wait()
                        if stream_state.failed and not stream_state.finished:
                            return []
                        scan_start = time.perf_counter()
                        try:
                            return await loop.run_in_executor(
                                scan_executor,
                                self._scan_video_sync,
                                tmp_path,
                                job.domain,
                                deadline,
                                emit_now,
                                stream_state,
                                job.channel_name,
                            )
                        finally:
                            scan_ms = (time.perf_counter() - scan_start) * 1000.0

                    scan_task = asyncio.create_task(run_vid_scan(), name="ocr-stream-scan")

                    total_budget = min(45.0, max(1.5, deadline - time.monotonic()))
                    try:
                        dl_res, scan_res = await asyncio.wait_for(
                            asyncio.gather(dl_task, scan_task, return_exceptions=True),
                            timeout=total_budget + 1.0,
                        )
                        dl_bytes = int(getattr(stream_state, "bytes_downloaded", 0) or 0) if stream_state is not None else 0
                        if dl_bytes > 0:
                            self._media_zero_byte_streak[job.domain] = 0
                        if isinstance(dl_res, str):
                            dl_mode = dl_res
                        elif isinstance(dl_res, BaseException) and not isinstance(dl_res, asyncio.CancelledError):
                            dl_mode = f"lỗi tải ({type(dl_res).__name__})"
                            job_error = dl_mode
                            if dl_bytes == 0:
                                streak = self._media_zero_byte_streak.get(job.domain, 0) + 1
                                self._media_zero_byte_streak[job.domain] = streak
                                # PATCH_MARKER_2026-12-15-llwin-dc1-reset-retry:
                                # một job LLwin đã gồm reset+retry; lỗi 0 byte thì mở breaker ngay.
                                threshold = 1 if job.domain == "llwincode.com" else max(1, _env_int("OCR_MEDIA_BREAKER_THRESHOLD", 2))
                                breaker_sec = max(45.0, _env_float("OCR_MEDIA_BREAKER_SECONDS", 20.0)) if job.domain == "llwincode.com" else _env_float("OCR_MEDIA_BREAKER_SECONDS", 20.0)
                                if breaker_sec > 0 and streak >= threshold:
                                    self._media_breaker_until[job.domain] = time.monotonic() + breaker_sec
                                    self._media_zero_byte_streak[job.domain] = 0
                        if isinstance(scan_res, Exception):
                            job_error = f"scan: {type(scan_res).__name__}: {scan_res}"
                        if stream_state.failed and job_error is None:
                            job_error = "stream_download_incomplete"
                        codes = scan_res if isinstance(scan_res, list) else []
                    except asyncio.TimeoutError:
                        job_error = "stream_timeout"
                        stream_state.request_stop()
                        dl_bytes = int(getattr(stream_state, "bytes_downloaded", 0) or 0)
                        if dl_bytes > 0:
                            self._media_zero_byte_streak[job.domain] = 0
                        else:
                            streak = self._media_zero_byte_streak.get(job.domain, 0) + 1
                            self._media_zero_byte_streak[job.domain] = streak
                            threshold = 1 if job.domain == "llwincode.com" else max(1, _env_int("OCR_MEDIA_BREAKER_THRESHOLD", 2))
                            breaker_sec = max(45.0, _env_float("OCR_MEDIA_BREAKER_SECONDS", 20.0)) if job.domain == "llwincode.com" else _env_float("OCR_MEDIA_BREAKER_SECONDS", 20.0)
                            if breaker_sec > 0 and streak >= threshold:
                                self._media_breaker_until[job.domain] = time.monotonic() + breaker_sec
                                self._media_zero_byte_streak[job.domain] = 0
                        self.logger.warning(
                            "⏱️ OCR quá hạn [%s] (>%.0fs | tải %d%%) — dừng để tránh treo luồng",
                            job.channel_name,
                            total_budget,
                            stream_state.progress_pct(),
                            extra={"site_tag": site_tag(job.domain)},
                        )
                        codes = []

                    # Để các callback call_soon_threadsafe vừa xếp lịch chạy xong trước khi tổng kết log
                    await asyncio.sleep(0)
                    if codes:
                        dispatch_batch(codes)

                elapsed = time.perf_counter() - t0
                if emitted_codes:
                    self.logger.info(
                        "🖼️ OCR [%s] tìm thấy %s (%.1fs | tải %.0fms %s • quét %.0fms • gửi %s)",
                        job.channel_name,
                        ",".join(emitted_codes[:8]),
                        elapsed,
                        download_ms,
                        dl_mode,
                        scan_ms,
                        sent_total,
                        extra={"site_tag": site_tag(job.domain), "diary": True},
                    )
                elif job_error and scan_ms <= 0:
                    self.logger.warning(
                        "[OCR] [%s] chưa quét được media (tải %.0fms • lỗi=%s)",
                        job.channel_name, download_ms, str(job_error)[:160],
                        extra={"site_tag": site_tag(job.domain)},
                    )
                else:
                    self.logger.info(
                        "🖼️ OCR [%s] không thấy mã hợp lệ (tải %.0fms %s • quét %.0fms)",
                        job.channel_name,
                        download_ms,
                        dl_mode,
                        scan_ms,
                        extra={"site_tag": site_tag(job.domain)},
                    )
            except asyncio.CancelledError:
                job_error = "cancelled"
                if stream_state is not None:
                    stream_state.request_stop()
                raise
            except Exception as exc:
                job_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                self._seen_media.pop(job.fingerprint, None)
                self.logger.warning(
                    "⚠️ Lỗi OCR [%s]: %s (%s)",
                    job.channel_name,
                    type(exc).__name__,
                    str(exc)[:180],
                    extra={"site_tag": site_tag(job.domain)},
                )
            finally:
                if stream_state is not None:
                    stream_state.request_stop()
                if dl_task is not None and not dl_task.done():
                    dl_task.cancel()
                # Chờ ngắn cho luồng OpenCV thoát vòng lặp và nhả handle tệp trên Windows trước khi unlink
                if scan_task is not None and not scan_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(scan_task), timeout=1.5)
                    except Exception:
                        if not scan_task.done():
                            scan_task.cancel()
                pending_tasks = [t for t in (dl_task, scan_task) if t is not None]
                if pending_tasks:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*pending_tasks, return_exceptions=True),
                            timeout=2.0,
                        )
                    except Exception:
                        pass
                if tmp_path:
                    try:
                        Path(tmp_path).unlink(missing_ok=True)
                    except Exception:
                        if scan_task is not None and not scan_task.done():
                            _deferred_tmp = tmp_path

                            def _unlink_later(_done_task, _p=_deferred_tmp):
                                try:
                                    Path(_p).unlink(missing_ok=True)
                                except Exception:
                                    pass

                            scan_task.add_done_callback(_unlink_later)
                if job_error and not sent_total:
                    # PATCH_MARKER_2026-12-15-llwin-dc1-reset-retry: giữ
                    # fingerprint video LLwin lỗi 0 byte để bản sao cùng media
                    # ở kênh khác không đốt thêm một lượt tải treo.
                    if not (job.domain == "llwincode.com" and job.is_video and dl_bytes == 0):
                        self._seen_media.pop(job.fingerprint, None)
                if job.completion is not None and not job.completion.done():
                    if skip_reason:
                        outcome = {"accepted": False, "skip_reason": skip_reason}
                        if skip_reason == "media_breaker_open":
                            # SQLite retry delay is stored at whole-second precision.
                            outcome["retry_after"] = int(breaker_remaining) + 1
                        job.completion.set_result(outcome)
                    else:
                        job.completion.set_result({
                            "accepted": True,
                            "codes": list(dict.fromkeys(emitted_codes)),
                            "sent_total": sent_total,
                            "error": job_error,
                        })
                q.task_done()