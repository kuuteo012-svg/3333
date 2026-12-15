"""Xử lý thông báo đẩy Telegram đúng phạm vi của bot desktop luôn online.

PATCH_MARKER_2026-12-15-telegram-push-p0

Nguyên tắc:
- MTProto Updates là đường chính. Không đăng ký token giả APNS/FCM/WNS.
- Chỉ gọi account.registerDevice khi người dùng cung cấp token thật qua file.
- Token/secret không đi vào log, .env mẫu hay báo cáo; log chỉ có loại token
  và 8 ký tự đầu của SHA-256 để đối chiếu.
- Payload push bên ngoài chỉ là tín hiệu đánh thức/cleanup; nội dung tin thật
  vẫn phải lấy qua MTProto catch-up, không tin loc_args làm dữ liệu nghiệp vụ.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlparse

TOKEN_TYPE_NAMES = {
    1: "APNS",
    2: "FCM",
    3: "MPNS",
    4: "SimplePush",
    5: "Ubuntu",
    6: "Blackberry",
    8: "WNS",
    9: "APNS_VOIP",
    10: "WebPush",
    11: "MPNS_VOIP",
    12: "Tizen",
    13: "Huawei",
}
SECRET_TOKEN_TYPES = {2, 9}  # FCM, APNS VoIP
ENDPOINT_TOKEN_TYPES = {3, 4, 8, 11}
LOC_KEY_RE = re.compile(r"^[A-Z_0-9]+$")
SERVICE_WAKEUP_KEYS = {
    "MUTED",
    "GEO_LIVE_PENDING",
    "STORY_NOTEXT",
    "STORY_LIVE",
    "STORY_HIDDEN_AUTHOR",
}
SERVICE_CLEANUP_KEYS = {
    "MESSAGE_DELETED",
    "READ_REACTIONS",
    "READ_HISTORY",
    "READ_STORIES",
    "STORY_DELETED",
}


@dataclass(frozen=True)
class PushDeviceConfig:
    token_type: int = 0
    token_file: str = ""
    secret_file: str = ""
    no_muted: bool = False
    app_sandbox: bool = False
    reregister_hours: float = 24.0
    unregister_on_shutdown: bool = False

    @classmethod
    def from_config(cls, cfg: Any) -> "PushDeviceConfig":
        return cls(
            token_type=int(getattr(cfg, "TELEGRAM_PUSH_TOKEN_TYPE", 0) or 0),
            token_file=str(getattr(cfg, "TELEGRAM_PUSH_TOKEN_FILE", "") or "").strip(),
            secret_file=str(getattr(cfg, "TELEGRAM_PUSH_SECRET_FILE", "") or "").strip(),
            no_muted=bool(getattr(cfg, "TELEGRAM_PUSH_NO_MUTED", False)),
            app_sandbox=bool(getattr(cfg, "TELEGRAM_PUSH_APP_SANDBOX", False)),
            reregister_hours=max(
                1.0, min(24.0, float(getattr(cfg, "TELEGRAM_PUSH_REREGISTER_HOURS", 24.0) or 24.0))
            ),
            unregister_on_shutdown=bool(
                getattr(cfg, "TELEGRAM_PUSH_UNREGISTER_ON_SHUTDOWN", False)
            ),
        )

    @property
    def enabled(self) -> bool:
        return self.token_type != 0 or bool(self.token_file)


@dataclass(frozen=True)
class PushAction:
    kind: str
    loc_key: str
    custom: dict[str, Any]
    message_ids: tuple[int, ...] = ()
    announcement_id: Optional[int] = None
    message: str = ""


def _b64url_decode(value: str) -> bytes:
    raw = str(value or "").strip()
    if not raw or re.search(r"[^A-Za-z0-9_-]", raw):
        raise ValueError("base64url không hợp lệ")
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def validate_push_token(token_type: int, token: str, secret: bytes = b"") -> None:
    """Kiểm tra token trước khi gọi registerDevice; không log token."""
    if token_type == 7:
        raise ValueError(
            "token_type=7 là phiên MTProto riêng, bot không dùng vì có thể "
            "chia update sang phiên khác; hãy giữ một phiên MTProto chính"
        )
    if token_type not in TOKEN_TYPE_NAMES:
        raise ValueError(f"token_type không hỗ trợ: {token_type}")
    token = str(token or "").strip()
    if not token:
        raise ValueError("token rỗng")
    if len(token) > 4096 or any(ord(ch) < 32 for ch in token):
        raise ValueError("token quá dài hoặc chứa ký tự điều khiển")
    if secret and token_type not in SECRET_TOKEN_TYPES:
        raise ValueError("secret chỉ dùng cho FCM (2) hoặc APNS VoIP (9)")
    if len(secret) > 4096:
        raise ValueError("secret quá dài")

    if token_type in ENDPOINT_TOKEN_TYPES:
        parsed = urlparse(token)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("endpoint push phải là URL HTTPS tuyệt đối")
    elif token_type == 10:
        try:
            payload = json.loads(token)
        except Exception as exc:
            raise ValueError("WebPush token phải là JSON") from exc
        endpoint = str(payload.get("endpoint") or "")
        parsed = urlparse(endpoint)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("WebPush endpoint phải là URL HTTPS tuyệt đối")
        keys = payload.get("keys") or {}
        p256dh = _b64url_decode(str(keys.get("p256dh") or ""))
        auth = _b64url_decode(str(keys.get("auth") or ""))
        if len(p256dh) != 65 or p256dh[0] != 0x04:
            raise ValueError("WebPush p256dh phải là điểm P-256 không nén 65 byte")
        if len(auth) < 16:
            raise ValueError("WebPush auth secret quá ngắn")


def _read_secret_file(path_text: str, *, binary: bool = False) -> str | bytes:
    path = Path(path_text).expanduser()
    if not path.is_file():
        raise ValueError(f"không thấy file push: {path.name}")
    if binary:
        return path.read_bytes().strip()
    return path.read_text(encoding="utf-8").strip()


def load_push_credentials(cfg: PushDeviceConfig) -> tuple[str, bytes]:
    if not cfg.token_file:
        raise ValueError("thiếu TELEGRAM_PUSH_TOKEN_FILE")
    token = str(_read_secret_file(cfg.token_file))
    secret = b""
    if cfg.secret_file:
        secret = bytes(_read_secret_file(cfg.secret_file, binary=True))
    validate_push_token(cfg.token_type, token, secret)
    return token, secret


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]


class PushDeviceRegistrar:
    """Đăng ký lại mỗi 24 giờ khi có token thật; mặc định tắt an toàn."""

    def __init__(
        self,
        client: Any,
        cfg: PushDeviceConfig,
        *,
        log: Optional[logging.Logger] = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        self._client = client
        self._cfg = cfg
        self._log = log or logging.getLogger("push_notifications")
        self._sleep = sleep
        self._token = ""
        self._registered = False

    async def register_once(self) -> bool:
        if not self._cfg.enabled:
            self._log.info(
                "[PushP0] device push tắt (không có token thật); MTProto Updates là đường chính"
            )
            return False
        token, secret = load_push_credentials(self._cfg)
        from telethon.tl.functions.account import RegisterDeviceRequest

        await self._client(
            RegisterDeviceRequest(
                token_type=self._cfg.token_type,
                token=token,
                app_sandbox=self._cfg.app_sandbox,
                secret=secret,
                other_uids=[],
                no_muted=self._cfg.no_muted or None,
            )
        )
        self._token = token
        self._registered = True
        self._log.info(
            "[PushP0] registerDevice OK type=%s(%s) token_sha=%s no_muted=%s",
            self._cfg.token_type,
            TOKEN_TYPE_NAMES[self._cfg.token_type],
            token_fingerprint(token),
            self._cfg.no_muted,
        )
        return True

    async def run(self, shutdown_event: asyncio.Event) -> None:
        if not self._cfg.enabled:
            await self.register_once()
            return
        delay = 5.0
        while not shutdown_event.is_set():
            try:
                await self.register_once()
                delay = 5.0
                timeout = self._cfg.reregister_hours * 3600.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Không đưa token/secret vào log; chỉ ghi loại lỗi.
                self._log.warning(
                    "[PushP0] registerDevice lỗi type=%s: %s",
                    self._cfg.token_type,
                    type(exc).__name__,
                )
                timeout = delay
                delay = min(900.0, delay * 2)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=timeout)
                break
            except asyncio.TimeoutError:
                continue

    async def unregister(self) -> None:
        if not self._registered or not self._cfg.unregister_on_shutdown:
            return
        from telethon.tl.functions.account import UnregisterDeviceRequest

        await self._client(
            UnregisterDeviceRequest(
                token_type=self._cfg.token_type,
                token=self._token,
                other_uids=[],
            )
        )
        self._registered = False
        self._log.info(
            "[PushP0] unregisterDevice OK type=%s token_sha=%s",
            self._cfg.token_type,
            token_fingerprint(self._token),
        )


def _parse_id_list(value: Any) -> tuple[int, ...]:
    out: list[int] = []
    for part in str(value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            continue
    return tuple(dict.fromkeys(out))


def classify_push_payload(
    payload: dict[str, Any],
    *,
    self_user_id: Optional[int] = None,
    encrypted: bool = False,
) -> PushAction:
    """Phân loại payload push; không coi loc_args là dữ liệu tin cậy."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ValueError("payload thiếu data")
    loc_key = str(data.get("loc_key") or "").strip()
    if not LOC_KEY_RE.fullmatch(loc_key):
        raise ValueError("loc_key không hợp lệ")
    custom = data.get("custom") if isinstance(data.get("custom"), dict) else {}
    user_id = data.get("user_id")
    if self_user_id is not None and user_id is not None:
        try:
            if int(user_id) != int(self_user_id):
                return PushAction("ignore_other_account", loc_key, custom)
        except (TypeError, ValueError):
            return PushAction("ignore_invalid_user", loc_key, custom)

    if loc_key == "SESSION_REVOKE":
        # Chỉ tin khi payload đến từ kênh mã hóa MTProto như tài liệu yêu cầu.
        return PushAction(
            "session_revoke" if encrypted else "ignore_unencrypted_session_revoke",
            loc_key,
            custom,
        )
    if loc_key == "DC_UPDATE":
        return PushAction("refresh_config", loc_key, custom)
    if loc_key == "ANNOUNCEMENT":
        try:
            announcement_id = int(custom.get("announcement"))
        except (TypeError, ValueError):
            announcement_id = None
        return PushAction(
            "announcement",
            loc_key,
            custom,
            announcement_id=announcement_id,
            message=str(data.get("message") or ""),
        )
    if loc_key in SERVICE_CLEANUP_KEYS:
        ids = _parse_id_list(custom.get("messages") or custom.get("story_id"))
        return PushAction("cleanup", loc_key, custom, message_ids=ids)
    if loc_key in SERVICE_WAKEUP_KEYS:
        return PushAction("wakeup", loc_key, custom)
    # Mọi thông báo tin/cuộc gọi/mention còn lại chỉ đánh thức MTProto.
    return PushAction("wakeup", loc_key, custom)


class AnnouncementDedup:
    """Lưu ID announcement 7 ngày, sống qua restart."""

    def __init__(self, path: str | Path, *, ttl_seconds: float = 7 * 24 * 3600):
        self._path = Path(path)
        self._ttl = ttl_seconds

    def _load(self) -> dict[str, float]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return {str(k): float(v) for k, v in data.items()}
        except Exception:
            return {}

    def seen_or_add(self, announcement_id: int, *, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        data = {k: v for k, v in self._load().items() if now - v <= self._ttl}
        key = str(int(announcement_id))
        seen = key in data
        if not seen:
            data[key] = now
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(self._path)
        return seen
