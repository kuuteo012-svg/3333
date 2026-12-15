"""Đường nhận tin Telegram v3 — Đồng bộ thời gian thực (Ưu tiên Spoiler, 0 mất tin).

    Push (NewMessage / MessageEdited / Raw) ──┐
    Urgent TooLong + Hot GetChannelDifference ┼─> TelegramReceiver.offer() ─ loại trùng ─> sink
    Hot/Cold GetPeerDialogs + Zero-RPC Fast ──┘

    sink = IngressStage.put() ─> gom lô ─> 1 commit SQLite ─> on_row() ─> message_queue
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import random
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Optional

from telethon.tl.functions import PingRequest

from freshness import age_seconds, telegram_message_time



def _walk_rich_text(node: Any, out_parts: list[str], spoilers: list[str], *, in_spoiler: bool = False) -> None:
    """Đệ quy trích xuất chữ và các đoạn TextSpoiler từ cây RichText của Telegram Layer 228+."""
    if node is None:
        return
    if isinstance(node, str):
        if node:
            out_parts.append(node)
        return
    tname = type(node).__name__
    if tname == "TextEmpty":
        return
    if tname == "TextPlain":
        val = str(getattr(node, "text", "") or "")
        if val:
            out_parts.append(val)
        return
    if tname == "TextCustomEmoji":
        alt = str(getattr(node, "alt", "") or "")
        if alt:
            out_parts.append(alt)
        return
    if tname == "TextConcat":
        for child in (getattr(node, "texts", None) or ()):
            _walk_rich_text(child, out_parts, spoilers, in_spoiler=in_spoiler)
        return
    if tname == "TextSpoiler":
        sp_parts: list[str] = []
        _walk_rich_text(getattr(node, "text", None), sp_parts, spoilers, in_spoiler=True)
        sp_text = "".join(sp_parts).strip()
        if sp_text:
            out_parts.append(sp_text)
            spoilers.append(sp_text)
        return
    inner = getattr(node, "text", None)
    if inner is not None and inner is not node:
        _walk_rich_text(inner, out_parts, spoilers, in_spoiler=in_spoiler)


def _walk_rich_block(block: Any, lines: list[str], spoilers: list[str]) -> None:
    if block is None:
        return
    bname = type(block).__name__
    # Bỏ qua nút bấm URL ở chữ thường để tránh nhận nhầm nhãn nút, nhưng vẫn quét spoiler nếu có
    if bname == "PageBlockButtonRow":
        for btn in (getattr(block, "buttons", None) or ()):
            _tmp: list[str] = []
            _walk_rich_text(getattr(btn, "text", None), _tmp, spoilers)
        return

    text_obj = getattr(block, "text", None)
    if text_obj is not None:
        parts: list[str] = []
        _walk_rich_text(text_obj, parts, spoilers)
        joined = "".join(parts).strip()
        if joined:
            lines.append(joined)

    title_obj = getattr(block, "title", None)
    if title_obj is not None:
        parts = []
        _walk_rich_text(title_obj, parts, spoilers)
        joined = "".join(parts).strip()
        if joined:
            lines.append(joined)

    caption_obj = getattr(block, "caption", None)
    if caption_obj is not None:
        for attr in ("text", "credit"):
            sub = getattr(caption_obj, attr, None)
            if sub is not None:
                parts = []
                _walk_rich_text(sub, parts, spoilers)
                joined = "".join(parts).strip()
                if joined:
                    lines.append(joined)

    # PageBlockTable -> rows -> cells -> text
    for row in (getattr(block, "rows", None) or ()):
        row_cells: list[str] = []
        for cell in (getattr(row, "cells", None) or ()):
            parts = []
            _walk_rich_text(getattr(cell, "text", None), parts, spoilers)
            joined = "".join(parts).strip()
            if joined:
                row_cells.append(joined)
        if row_cells:
            lines.append(" | ".join(row_cells))

    # PageBlockList / PageBlockOrderedList / Collage / Slideshow
    for item in (getattr(block, "items", None) or ()):
        if getattr(item, "blocks", None) is not None or getattr(item, "rows", None) is not None:
            _walk_rich_block(item, lines, spoilers)
        elif getattr(item, "text", None) is not None:
            parts = []
            _walk_rich_text(getattr(item, "text", None), parts, spoilers)
            joined = "".join(parts).strip()
            if joined:
                lines.append(joined)
        else:
            _walk_rich_block(item, lines, spoilers)

    for sub_block in (getattr(block, "blocks", None) or ()):
        _walk_rich_block(sub_block, lines, spoilers)

    cover = getattr(block, "cover", None)
    if cover is not None:
        _walk_rich_block(cover, lines, spoilers)


def extract_rich_message_text_and_spoilers(message: Any) -> tuple[str, list[str]]:
    """Trích toàn bộ chữ thường và danh sách TextSpoiler từ message.rich_message (Telegram Layer 228+)."""
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return "", []
    lines: list[str] = []
    spoilers: list[str] = []
    for block in (getattr(rich, "blocks", None) or ()):
        _walk_rich_block(block, lines, spoilers)
    return "\n".join(lines).strip(), spoilers


def extract_rich_message_media(message: Any) -> tuple[Any | None, Any | None]:
    """Trả về (document, photo) ưu tiên từ message chuẩn, fallback sang message.rich_message."""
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
    # Ưu tiên đúng video_id / photo_id được tham chiếu trong blocks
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


def telegram_attachment_key(message: Any) -> str:
    """Recognize a replaced attachment (standard media or RichMessage) even when caption is unchanged."""
    doc, photo = extract_rich_message_media(message)
    if doc is not None and getattr(doc, "id", None):
        return f"document:{doc.id}"
    if photo is not None and getattr(photo, "id", None):
        return f"photo:{photo.id}"
    return ""


def _marked_channel_id(raw_id: Any) -> Optional[int]:
    try:
        val = int(raw_id)
    except (TypeError, ValueError):
        return None
    if val == 0:
        return None
    return val if val < 0 else (-1000000000000 - val)


def _message_key(chat_id: int, message: Any, edited: bool) -> tuple:
    edit_date = getattr(message, "edit_date", None)
    edit_ts = int(edit_date.timestamp()) if edited and edit_date else 0
    revision = None
    if edited:
        text = getattr(message, "text", None) or getattr(message, "message", None) or ""
        rich_text, rich_spoilers = extract_rich_message_text_and_spoilers(message)
        if rich_text:
            text = f"{text}\n{rich_text}" if text else rich_text
        spoilers = tuple(
            (entity.offset, entity.length)
            for entity in (getattr(message, "entities", None) or ())
            if type(entity).__name__ == "MessageEntitySpoiler"
        ) + tuple(rich_spoilers)
        revision = hash((text, spoilers, telegram_attachment_key(message)))
    return chat_id, int(message.id), edit_ts, bool(edited), revision


async def wait_for_telegram_connection(
    client: Any,
    *,
    ping_timeout: float,
    on_healthy: Callable[[float], None],
    ping_interval: float = 15.0,
    critical_tasks: Iterable[asyncio.Task] = (),
    shutdown_event: Optional[asyncio.Event] = None,
) -> None:
    """Monitor MTProto replies even while Telethon still reports connected."""
    if shutdown_event is not None and shutdown_event.is_set():
        return
    updates = asyncio.create_task(client.run_until_disconnected(), name="telegram-updates")
    stop_wait: asyncio.Task | None = (
        asyncio.create_task(shutdown_event.wait(), name="telegram-shutdown-wait")
        if shutdown_event is not None
        else None
    )
    ping: asyncio.Task | None = None
    failures = 0
    healthy_since = None
    critical = set(critical_tasks)
    base_waiters = ({updates, stop_wait} if stop_wait is not None else {updates}) | critical

    def check_critical(done):
        if stop_wait is not None and stop_wait in done:
            return
        for task in done & critical:
            if task.cancelled():
                raise RuntimeError(f"Receive task cancelled: {task.get_name()}")
            exc = task.exception()
            raise RuntimeError(f"Receive task stopped: {task.get_name()}") from exc

    try:
        while True:
            done, _ = await asyncio.wait(base_waiters, timeout=ping_interval, return_when=asyncio.FIRST_COMPLETED)
            if stop_wait is not None and stop_wait in done:
                return
            check_critical(done)
            if done:
                await updates
                return
            if ping is None:
                ping = asyncio.create_task(
                    client(PingRequest(random.getrandbits(63))), name="telegram-ping"
                )
            done, _ = await asyncio.wait(base_waiters | {ping}, timeout=ping_timeout, return_when=asyncio.FIRST_COMPLETED)
            if stop_wait is not None and stop_wait in done:
                return
            check_critical(done)
            if updates in done:
                await updates
                return
            try:
                if ping not in done:
                    # A second failed probe must be a new RPC, not the same timed-out task.
                    expired, ping = ping, None
                    expired.cancel()
                    await asyncio.gather(expired, return_exceptions=True)
                    raise TimeoutError("MTProto pong timeout")
                response, ping = ping, None
                if response.cancelled():
                    raise ConnectionError("MTProto ping cancelled during disconnect")
                response.result()
            except (TimeoutError, EOFError, OSError) as exc:
                if updates.done():
                    await updates
                    return
                healthy_since = None
                failures += 1
                if failures >= 2:
                    raise ConnectionError(
                        "Telegram không phản hồi hai lần kiểm tra liên tiếp"
                    ) from exc
            else:
                failures = 0
                now = time.monotonic()
                if healthy_since is None:
                    healthy_since = now
                on_healthy(now - healthy_since)
    finally:
        if stop_wait is not None and not stop_wait.done():
            stop_wait.cancel()
        if not updates.done():
            updates.cancel()
        if ping is not None and not ping.done():
            ping.cancel()
        cleanup_set = [t for t in (updates, ping, stop_wait) if t is not None]
        if cleanup_set:
            try:
                await asyncio.wait_for(asyncio.gather(*cleanup_set, return_exceptions=True), timeout=2.0)
            except asyncio.TimeoutError:
                pass


_log = logging.getLogger("tg_ingest")


# ═══════════════════════════════════════════════════════════════
# Kiểu dữ liệu
# ═══════════════════════════════════════════════════════════════
@dataclass
class Envelope:
    """Một tin đã qua lọc kênh + loại trùng, chờ ghi vào hộp thư."""

    chat_id: int
    message: Any
    edited: bool
    source: str  # "push" | "channel_diff" | "poll"
    seen_perf: float
    age_s: float


class OfferResult(str, Enum):
    """Kết quả offer; sink lỗi phải giữ nguyên checkpoint để thử lại."""

    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    FILTERED = "filtered"
    INVALID = "invalid"
    SINK_FAILED = "sink_failed"


@dataclass
class ReceiverConfig:
    poll_interval: float = 5.5
    request_timeout: float = 5.0
    fetch_timeout: float = 8.0
    entity_timeout: float = 10.0
    stall_reconnect_seconds: float = 45.0
    reconnect_cooldown_seconds: float = 120.0
    peers_refresh_seconds: float = 300.0
    stat_interval: float = 60.0
    dedup_size: int = 8192
    backfill_batch_size: int = 100
    max_adaptive_interval: float = 12.0
    flood_decay_after: int = 15
    bootstrap_lookback: int = 2
    startup_delay_seconds: float = 3.0
    push_keepwarm_enabled: bool = True
    push_keepwarm_step_seconds: float = 1.2
    cold_poll_every: int = 4
    hot_refresh_seconds: float = 5.0
    poll_batch_size: int = 50
    # PATCH_MARKER_2026-12-15-telegram-updates-p0
    max_hot_channels: int = 10
    hot_window_seconds: float = 30.0
    channel_diff_limit: int = 10

    @classmethod
    def from_config(cls, cfg: Any) -> "ReceiverConfig":
        def f(name: str, default: float) -> float:
            raw = getattr(cfg, name, None)
            if raw is None:
                raw = os.getenv(name)
            try:
                value = float(raw) if raw is not None and str(raw).strip() != "" else default
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default

        def i(name: str, default: int) -> int:
            raw = getattr(cfg, name, None)
            if raw is None:
                raw = os.getenv(name)
            try:
                value = int(raw) if raw is not None and str(raw).strip() != "" else default
            except (TypeError, ValueError):
                return default
            return max(1, value)

        def b(name: str, default: bool) -> bool:
            raw = getattr(cfg, name, None)
            if raw is None:
                raw = os.getenv(name)
            if raw is None or str(raw).strip() == "":
                return default
            if isinstance(raw, bool):
                return raw
            return str(raw).strip().lower() in ("1", "true", "yes", "on")

        hot_diff_step = os.getenv("TG_HOT_DIFF_STEP_SEC")
        step_default = 1.2
        if hot_diff_step and hot_diff_step.strip():
            step_val = f("TG_HOT_DIFF_STEP_SEC", step_default)
        else:
            step_val = min(2.5, f("TG_PUSH_KEEPWARM_STEP_SEC", step_default))

        return cls(
            # PATCH_MARKER_2026-12-15-telegram-updates-p0: push là đường chính;
            # GetPeerDialogs chỉ là lưới cold, tối thiểu 60s để tránh FloodWait.
            poll_interval=max(60.0, f("CHANNEL_POLL_INTERVAL", 60.0)),
            request_timeout=max(2.0, f("CHANNEL_POLL_REQUEST_TIMEOUT", 5.0)),
            fetch_timeout=f("CHANNEL_POLL_FETCH_TIMEOUT", 8.0),
            entity_timeout=max(3.0, f("TELEGRAM_CHANNEL_TIMEOUT", 10.0)),
            stall_reconnect_seconds=f("POLL_STALL_RECONNECT_SECONDS", 45.0),
            reconnect_cooldown_seconds=f("POLL_RECONNECT_COOLDOWN_SECONDS", 120.0),
            backfill_batch_size=i("CHANNEL_BACKFILL_BATCH_SIZE", 100),
            max_adaptive_interval=max(1.0, f("CHANNEL_POLL_MAX_INTERVAL", 12.0)),
            flood_decay_after=min(30, i("CHANNEL_POLL_FLOOD_DECAY_AFTER", 15)),
            bootstrap_lookback=i("CHANNEL_BOOTSTRAP_LOOKBACK", 2),
            startup_delay_seconds=f("TG_POLL_STARTUP_DELAY_SEC", 3.0),
            push_keepwarm_enabled=b("TG_PUSH_KEEPWARM_ENABLED", True),
            # Short-poll tối đa 10 kênh, nhịp toàn cục không thưa hơn 1s.
            push_keepwarm_step_seconds=min(1.0, max(0.6, step_val)),
            cold_poll_every=max(1, i("TG_COLD_POLL_EVERY", 1)),
            poll_batch_size=max(50, min(100, i("TG_POLL_BATCH_SIZE", 50))),
            max_hot_channels=max(1, min(10, i("TG_MAX_HOT_CHANNELS", 10))),
            hot_window_seconds=max(10.0, f("TG_HOT_WINDOW_SEC", 30.0)),
            channel_diff_limit=max(10, min(100, i("TG_CHANNEL_DIFF_LIMIT", 10))),
        )


class TelethonAdapter:
    """Toàn bộ chỗ chạm vào API Telethon của receiver (import lười)."""

    def __init__(self, client: Any):
        self.client = client

    def make_request(self, peers: list):
        from telethon.tl.functions.messages import GetPeerDialogsRequest

        return GetPeerDialogsRequest(peers=peers)

    def make_peer(self, entity: Any):
        from telethon.tl.types import InputDialogPeer

        return InputDialogPeer(entity)

    def make_channel_diff_request(self, entity: Any, pts: int, limit: int = 10):
        from telethon.tl.functions.updates import GetChannelDifferenceRequest
        from telethon.tl.types import ChannelMessagesFilterEmpty, InputChannel

        channel_id = getattr(entity, "channel_id", None)
        access_hash = getattr(entity, "access_hash", None)
        if channel_id is None or access_hash is None:
            return None
        return GetChannelDifferenceRequest(
            channel=InputChannel(channel_id, access_hash),
            filter=ChannelMessagesFilterEmpty(),
            pts=max(1, int(pts)),
            limit=max(1, int(limit)),
            force=False,
        )

    def peer_id(self, peer: Any) -> int:
        from telethon.utils import get_peer_id

        return int(get_peer_id(peer))

    def flood_seconds(self, exc: BaseException) -> Optional[int]:
        try:
            from telethon.errors import FloodWaitError
        except ImportError:  # pragma: no cover
            return None
        if isinstance(exc, FloodWaitError):
            return int(getattr(exc, "seconds", 5) or 5) + 1
        return None

    async def call(self, request):
        """Gửi request trực tiếp mà KHÔNG để Telethon ngủ ngầm khi gặp FloodWait."""
        client = self.client
        sender = getattr(client, "_sender", None)
        send = getattr(sender, "send", None)
        if send is None:
            return await client(request)
        from telethon import utils

        started = time.perf_counter()
        await request.resolve(client, utils)
        resolved = time.perf_counter()
        result = await send(request)
        received = time.perf_counter()
        # PATCH_MARKER_2026-12-15-telegram-updates-p0: không gọi
        # session.process_entities() đồng bộ ở đây. Log 14/12 cho thấy
        # 53-56ms/chunk chặn event loop; entity đã resolve trước và
        # response chats/users vẫn được receiver dùng trực tiếp.
        finished = time.perf_counter()
        resolve_ms = (resolved - started) * 1000
        await_ms = (received - resolved) * 1000
        session_ms = (finished - received) * 1000
        if resolve_ms >= 100 or await_ms >= 1500 or session_ms >= 50:
            # await_ms includes network, scheduling AND decoding; not decode-only.
            # Counts only, no repr()/serialization of the Telegram response.
            counts = {name: len(value) for name in ("messages", "chats", "users", "updates", "new_messages")
                      if isinstance(value := getattr(result, name, None), (list, tuple))}
            logging.getLogger("bot_logger").info(
                "[RxRPCProfile] request=%s result=%s resolve_ms=%.1f await_ms=%.1f session_ms=%.1f counts=%s",
                type(request).__name__, type(result).__name__, resolve_ms, await_ms, session_ms, counts)
        return result


# ═══════════════════════════════════════════════════════════════
# TelegramReceiver
# ═══════════════════════════════════════════════════════════════
class TelegramReceiver:
    """Chủ sở hữu duy nhất của việc đồng bộ tin từ Telegram."""

    def __init__(
        self,
        client: Any,
        chats: Iterable[int],
        sink: Callable[[Envelope], None],
        *,
        priority_chats: Iterable[int] = (),
        hot_chats_provider: Optional[Callable[[], Iterable[int]]] = None,
        adapter: Any = None,
        accept: Optional[Callable[[Any], bool]] = None,
        accept_backfill: Optional[Callable[[Any], bool]] = None,
        commit_backfill: Optional[Callable[[int, list[Envelope], tuple[int, int]], Any]] = None,
        bootstrap_checkpoint: Optional[Callable[[int, int, int], Awaitable[tuple[int, int]]]] = None,
        cfg: Optional[ReceiverConfig] = None,
        log: Optional[logging.Logger] = None,
        clock: Callable[[], float] = time.monotonic,
        durable_ack: bool = False,
    ):
        self._client = client
        self._chats = tuple(dict.fromkeys(int(c) for c in chats))
        self._chat_set = set(self._chats)
        self._priority_chats = set(int(c) for c in priority_chats)
        self._hot_chats_provider = hot_chats_provider
        self._adapter = adapter or TelethonAdapter(client)
        self._sink = sink
        self._accept = accept
        self._accept_backfill = accept_backfill
        self._commit_backfill = commit_backfill
        self._bootstrap_checkpoint = bootstrap_checkpoint
        self._cfg = cfg or ReceiverConfig()
        self._log = log or _log
        self._clock = clock

        self._durable_ack = durable_ack
        # False: accepted into RAM only. True: persistence confirmed.
        self._seen: "OrderedDict[tuple, bool]" = OrderedDict()
        self._state: dict[int, tuple[int, int]] = {}
        self._fetch_q: "asyncio.Queue | None" = None
        self._fast_q: "asyncio.Queue | None" = None
        self._fast_inflight: set[int] = set()
        self._pending_targets: dict[int, tuple[int, int]] = {}
        self._fetch_scheduled: set[int] = set()
        self._retry_tasks: dict[int, asyncio.Task] = {}

        self._peers_by_cid: dict[int, Any] = {}
        self._all_peers: Optional[list] = None
        self._channel_entities: dict[int, Any] = {}
        self._channel_pts: dict[int, int] = {}
        self._channel_next_diff_at: dict[int, float] = {}
        self._urgent_diff_q: "deque[int]" = deque()
        self._urgent_diff_set: set[int] = set()
        self._diff_wake: "asyncio.Event | None" = None
        self._diff_step = max(0.6, float(self._cfg.push_keepwarm_step_seconds))
        self._diff_ok_streak = 0

        self._hot_cache: tuple[int, ...] = ()
        self._hot_cache_at = float("-inf")
        self._hot_window_offset = 0
        self._hot_window_at = float("-inf")
        self._diff_no_progress: dict[int, int] = {}
        self._peers_refresh_at = 0.0
        self._pause_until = 0.0
        self._diff_pause_until = 0.0
        self._started_at = clock()
        self._last_ok: Optional[float] = None
        self._last_reconnect = float("-inf")
        self._err_streak = 0
        self._timeout_streak = 0
        self._last_err_log = float("-inf")
        self._interval = self._cfg.poll_interval
        self._ok_streak = 0
        self._last_ok_start: Optional[float] = None
        self._last_flood_log: dict[str, float] = {}
        self._reset_stats()

        self.inflight_requests = 0
        self.max_inflight_requests = 0

    def restore_checkpoints(self, checkpoints: dict[int, tuple[int, int]]) -> None:
        """Restore cursors loaded from DurableInbox before starting poll."""
        for cid, value in checkpoints.items():
            key = int(cid)
            if key in self._chat_set:
                message_id, edit_ts = value
                self._state[key] = (int(message_id), int(edit_ts))

    # ── số liệu ────────────────────────────────────────────────
    def _reset_stats(self) -> None:
        self._st = {
            "ok": 0, "priority_ok": 0, "timeout": 0, "error": 0, "flood": 0,
            "lat_sum": 0.0, "lat_max": 0.0,
            "push": 0, "push_seen": 0, "channel_diff": 0, "poll": 0, "fast": 0,
            "dup": 0, "db_dup": 0, "rejected": 0, "too_long": 0,
            "age_sum": 0.0, "age_n": 0, "age_max": 0.0,
        }

    def _log_stats(self) -> None:
        s = self._st
        ok = s["ok"]
        hot_count = len(self._get_hot_chats())
        self._log.info(
            "📡 [Rx-Stat] %.0fs: poll ok=%s timeout=%s lỗi=%s flood=%s nhịp=%.1fs | "
            "trễ TB=%.0fms max=%.0fms "
            "| nguồn nhận: push_seen=%s push_accepted=%s poll_accepted=%s(fast=%s) "
            "channel_diff=%s trùng=%s db_trùng=%s loại=%s "
            "| tuổi lúc thấy TB=%.1fs max=%.1fs | backfill_pending=%s | hot=%s too_long=%s",
            self._cfg.stat_interval, ok, s["timeout"], s["error"], s["flood"], self._interval,
            (s["lat_sum"] / ok) if ok else 0.0, s["lat_max"],
            s["push_seen"], s["push"], s["poll"], s["fast"], s["channel_diff"],
            s["dup"], s["db_dup"], s["rejected"],
            (s["age_sum"] / s["age_n"]) if s["age_n"] else 0.0, s["age_max"],
            len(self._pending_targets),
            hot_count,
            s["too_long"],
        )
        self._reset_stats()

    # ── phân làn Nóng / Nguội ──────────────────────────────────
    def _get_hot_chats(self) -> tuple[int, ...]:
        """PATCH_MARKER_2026-12-15-telegram-updates-p0

        Telegram khuyến nghị tối đa 10 kênh short-poll tại một thời điểm.
        Danh sách nóng dài hơn được xoay cửa sổ 10 kênh; push vẫn nhận mọi
        kênh, cửa sổ chỉ giới hạn GetChannelDifference/GetPeerDialogs hot.
        """
        now = self._clock()
        if now - self._hot_cache_at >= self._cfg.hot_refresh_seconds or self._hot_cache_at == float("-inf"):
            self._hot_cache_at = now
            hot: list[int] = []
            for pcid in self._priority_chats:
                if pcid in self._chat_set:
                    hot.append(pcid)
            if self._hot_chats_provider is not None:
                try:
                    provided = self._hot_chats_provider() or ()
                    for raw in provided:
                        try:
                            cid = int(raw)
                        except (TypeError, ValueError):
                            continue
                        if cid in self._chat_set:
                            hot.append(cid)
                except Exception as exc:
                    self._log.debug("⚠️ [Rx] hot_chats_provider lỗi: %s", exc)
            self._hot_cache = tuple(dict.fromkeys(hot))
        cap = max(1, min(10, int(getattr(self._cfg, "max_hot_channels", 10) or 10)))
        if len(self._hot_cache) <= cap:
            return self._hot_cache
        if self._hot_window_at == float("-inf"):
            self._hot_window_at = now
        elif now - self._hot_window_at >= float(getattr(self._cfg, "hot_window_seconds", 30.0)):
            self._hot_window_at = now
            self._hot_window_offset = (self._hot_window_offset + cap) % len(self._hot_cache)
        start = self._hot_window_offset % len(self._hot_cache)
        window = [self._hot_cache[(start + idx) % len(self._hot_cache)] for idx in range(cap)]
        return tuple(window)

    def request_urgent_diff(self, cid: int) -> None:
        """Đánh thức ngay vòng GetChannelDifference khi nhận UpdateChannelTooLong hoặc pts tăng."""
        if cid not in self._chat_set or cid >= -1000000000000:
            return
        if cid in self._urgent_diff_set:
            return
        self._urgent_diff_set.add(cid)
        self._urgent_diff_q.append(cid)
        if self._diff_wake is not None:
            self._diff_wake.set()

    # ── cổng vào duy nhất ──────────────────────────────────────
    def offer(self, chat_id: Any, message: Any, *, edited: bool, source: str) -> bool:
        """Giao diện tương thích: True chỉ khi envelope mới được chuyển cho sink."""
        return self._offer_detailed(chat_id, message, edited=edited, source=source) == OfferResult.ACCEPTED

    def _offer_detailed(
        self, chat_id: Any, message: Any, *, edited: bool, source: str
    ) -> OfferResult:
        """Lọc + dedupe + handoff, phân biệt lỗi tạm thời với loại/trùng hợp lệ."""
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            return OfferResult.INVALID
        if cid not in self._chat_set or message is None:
            return OfferResult.INVALID
        mid = getattr(message, "id", None)
        if mid is None:
            return OfferResult.INVALID
        try:
            if self._accept is not None and not self._accept(message):
                self._st["rejected"] += 1
                return OfferResult.FILTERED
        except Exception as exc:
            self._log.error("❌ [Rx] accept lỗi chat=%s message=%s: %r", cid, mid, exc)
            return OfferResult.SINK_FAILED

        key = _message_key(cid, message, edited)
        if key in self._seen:
            self._seen.move_to_end(key)
            self._st["dup"] += 1
            return OfferResult.DUPLICATE
        self._seen[key] = not self._durable_ack
        while len(self._seen) > self._cfg.dedup_size:
            self._seen.popitem(last=False)

        age = age_seconds(telegram_message_time(message))
        age = age if age is not None else -1.0

        env = Envelope(cid, message, bool(edited), source, time.perf_counter(), age)
        try:
            self._sink(env)
        except Exception as exc:
            self._seen.pop(key, None)
            self._log.error("❌ [Rx] sink lỗi chat=%s message=%s: %r", cid, mid, exc)
            return OfferResult.SINK_FAILED

        self._st[source if source in ("push", "poll", "channel_diff") else "push"] += 1
        if age >= 0:
            self._st["age_sum"] += age
            self._st["age_n"] += 1
            self._st["age_max"] = max(self._st["age_max"], age)
        if source in ("poll", "channel_diff"):
            self._log.info(
                "📡 [%s] chat=%s message_id=%s edited=%s tuổi=%.1fs",
                "Diff" if source == "channel_diff" else "Poll",
                cid, mid, edited, age,
            )
        return OfferResult.ACCEPTED

    def acknowledge_persisted(self, env: Envelope) -> None:
        key = _message_key(env.chat_id, env.message, env.edited)
        self._seen[key] = True
        self._seen.move_to_end(key)
        while len(self._seen) > self._cfg.dedup_size:
            self._seen.popitem(last=False)

    def mark_fast_handled(
        self, chat_id: int, message: Any, *, edited: bool = False, pts: int = 0
    ) -> None:
        """Đánh dấu tin spoiler đã được RAM Fast-Lane bắn thẳng (bỏ qua DurableInbox + h_new/h_edit trùng)."""
        try:
            cid = int(chat_id)
            # PATCH_MARKER_2026-12-15-telegram-updates-p0: không nâng manual
            # pts theo push; Telethon MessageBox sở hữu pts/gap, manual diff
            # chỉ tiến cursor sau khi response đã được offer vào inbox.
            key = _message_key(cid, message, edited)
            if key not in self._seen:
                self._seen[key] = True
                self._seen.move_to_end(key)
                while len(self._seen) > self._cfg.dedup_size:
                    self._seen.popitem(last=False)
                self._st["push_seen"] += 1
                self._st["push"] += 1
                age = age_seconds(telegram_message_time(message))
                if age is not None and age >= 0:
                    self._st["age_sum"] += age
                    self._st["age_n"] += 1
                    self._st["age_max"] = max(self._st["age_max"], age)
        except Exception:
            pass

    def on_push(self, event: Any, *, edited: bool = False) -> None:
        """Gắn thẳng vào handler NewMessage/MessageEdited của Telethon."""
        try:
            chat_id = getattr(event, "chat_id", None)
            msg = getattr(event, "message", None)
            if chat_id in self._chat_set:
                key = _message_key(int(chat_id), msg, edited) if msg is not None and getattr(msg, "id", None) is not None else None
                if key is None or key not in self._seen:
                    self._st["push_seen"] += 1
            self.offer(chat_id, msg, edited=edited, source="push")
        except Exception as exc:
            self._log.error("❌ [Rx] push handler lỗi: %r", exc)

    def on_raw_update(self, update: Any) -> None:
        """Bắt trực tiếp UpdateChannelTooLong & UpdateNew/EditChannelMessage để đồng bộ 0ms."""
        if update is None:
            return
        try:
            # Build auxiliary data lazily, only for a monitored message.
            entity_map = None
            nested = getattr(update, "updates", None)
            items = nested if isinstance(nested, (list, tuple)) else (update,)
            for item in items:
                uname = type(item).__name__
                if uname == "UpdateChannelTooLong":
                    cid = _marked_channel_id(getattr(item, "channel_id", None))
                    if cid is not None and cid in self._chat_set:
                        self._st["too_long"] += 1
                        self.request_urgent_diff(cid)
                elif uname in ("UpdateNewChannelMessage", "UpdateEditChannelMessage"):
                    msg = getattr(item, "message", None)
                    peer = getattr(msg, "peer_id", None)
                    cid = _marked_channel_id(getattr(peer, "channel_id", None))
                    if cid is None or cid not in self._chat_set:
                        continue
                    # Không nâng _channel_pts tại đây: nhảy qua gap sẽ làm
                    # manual getChannelDifference mất các edit ở giữa.
                    edited = (uname == "UpdateEditChannelMessage")
                    if _message_key(cid, msg, edited) in self._seen:
                        continue
                    if entity_map is None:
                        entity_map = self._build_entity_map(update)
                    self._finish_init_message(msg, entity_map)
                    res = self._offer_detailed(cid, msg, edited=edited, source="push")
                    if res == OfferResult.ACCEPTED:
                        self._st["push_seen"] += 1
        except Exception as exc:
            self._log.debug("⚠️ [Rx] raw update lỗi: %s", exc)

    # ── vòng chạy ──────────────────────────────────────────────
    async def run(self) -> None:
        self._fetch_q = asyncio.Queue()
        self._fast_q = asyncio.Queue()
        self._diff_wake = asyncio.Event()
        self._fetch_scheduled.clear()
        self._fast_inflight.clear()
        for cid in tuple(self._pending_targets):
            self._schedule_fetch(cid)
        fetcher = asyncio.create_task(
            self._supervised("rx-fetch", self._fetch_loop), name="rx-fetch")
        fast_worker = asyncio.create_task(
            self._supervised("rx-fast-deliver", self._fast_loop), name="rx-fast-deliver")
        diff_worker = (
            asyncio.create_task(
                self._supervised("rx-channel-diff", self._channel_diff_loop),
                name="rx-channel-diff")
            if self._cfg.push_keepwarm_enabled
            and callable(getattr(self._adapter, "make_channel_diff_request", None))
            else None
        )
        poller = asyncio.create_task(
            self._supervised("rx-poll", self._poll_loop), name="rx-poll")
        workers = {t for t in (poller, fetcher, fast_worker, diff_worker) if t is not None}
        try:
            done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
            task = next(iter(done))
            if task.cancelled():
                raise RuntimeError(f"Receive worker cancelled: {task.get_name()}")
            raise RuntimeError(f"Receive worker stopped: {task.get_name()}") from task.exception()
        finally:
            for t in list(self._retry_tasks.values()):
                if not t.done():
                    t.cancel()
            self._retry_tasks.clear()
            for t in workers:
                t.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _supervised(self, name: str, factory: Callable[[], Any]) -> None:
        """Chạy một worker và tự dựng lại khi nó chết vì lý do tạm thời.

        Telethon huỷ mọi request đang chờ khi connection rớt, nên ``await client(req)``
        trong worker ném CancelledError dù chính worker KHÔNG bị huỷ. Trước đây
        ``run()`` coi đó là receiver đã chết -> main_script SystemExit(1) -> bot nằm
        im đến khi có người khởi động lại (11/12 17:28, mất 93 phút).

        Chỉ coi là huỷ thật (shutdown) khi ``Task.cancelling() > 0``. Worker dừng
        liên tục >10 lần/60s thì vẫn ném lỗi lên để bot dừng và báo, không lặp vô hạn.
        """
        me = asyncio.current_task()
        crashes: list[float] = []
        while True:
            try:
                await factory()
                return
            except asyncio.CancelledError:
                cancelling = getattr(me, "cancelling", None)
                if me is None or cancelling is None or cancelling():
                    raise  # bị huỷ thật (shutdown) hoặc Python < 3.11: giữ hành vi cũ
                reason = "request Telethon bị huỷ do mất kết nối"
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
            now = self._clock()
            crashes = [t for t in crashes if now - t < 60.0]
            crashes.append(now)
            if len(crashes) > 10:
                raise RuntimeError(
                    f"Receive worker {name} dừng liên tục ({len(crashes)} lần/60s): {reason}"
                )
            delay = min(5.0, 0.5 * len(crashes))
            self._log.warning(
                "🔁 [Rx] worker %s dừng (%s) — dựng lại sau %.1fs (lần %d/60s)",
                name, reason, delay, len(crashes),
            )
            await asyncio.sleep(delay)

    async def _poll_loop(self) -> None:
        """Lưới GetPeerDialogs tách Hot/Cold, nhịp đều không burst nên không dính FloodWait."""
        cfg = self._cfg
        last_stat = self._clock()
        err_backoff = 0.0
        cycle = 0
        if cfg.startup_delay_seconds > 0:
            await asyncio.sleep(cfg.startup_delay_seconds)
        while True:
            now = self._clock()
            if now - last_stat >= cfg.stat_interval:
                self._log_stats()
                last_stat = now

            if not self._client.is_connected():
                await asyncio.sleep(0.5)
                continue

            if now < self._pause_until:
                await asyncio.sleep(min(1.0, self._pause_until - now))
                continue

            if self._all_peers is None or (
                self._peers_refresh_at and now >= self._peers_refresh_at
            ):
                resolved = await self._resolve_peers()
                if not resolved:
                    self._log.error("❌ [Rx] không resolve được kênh nào — thử lại sau 5s")
                    await asyncio.sleep(5.0)
                    continue
                self._all_peers = resolved

            hot_cids = self._get_hot_chats()
            if cycle == 0 or not hot_cids or (cycle % cfg.cold_poll_every == 0):
                peers_to_poll = self._all_peers
            else:
                hot_peers = [self._peers_by_cid[c] for c in hot_cids if c in self._peers_by_cid]
                peers_to_poll = hot_peers if hot_peers else self._all_peers

            started = self._clock()
            outcome = await self._poll_once(peers_to_poll)
            if outcome == "ok":
                cycle += 1
                err_backoff = 0.0
                if cycle == 1 and self._diff_wake is not None:
                    self._diff_wake.set()
                await asyncio.sleep(max(0.0, started + self._interval - self._clock()))
            elif outcome == "timeout":
                err_backoff = min(6.0, max(1.0, err_backoff * 2 or 1.0))
                await asyncio.sleep(err_backoff)
            elif outcome == "error":
                err_backoff = min(5.0, max(0.5, err_backoff * 2 or 0.5))
                await asyncio.sleep(err_backoff)
            else:
                await asyncio.sleep(0)

    async def _resolve_peers(self) -> list:
        out: list = []
        by_cid: dict[int, Any] = {}
        missing = 0
        sem = asyncio.Semaphore(12)

        async def _one(cid: int):
            async with sem:
                try:
                    ent = await asyncio.wait_for(
                        self._client.get_input_entity(cid), timeout=self._cfg.entity_timeout
                    )
                    return cid, ent, None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return cid, None, exc

        results = await asyncio.gather(*(_one(cid) for cid in self._chats))
        for cid, ent, exc in results:
            if exc is not None or ent is None:
                missing += 1
                self._log.warning("⚠️ [Rx] không resolve được chat=%s: %s", cid, exc)
                continue
            if cid < -1000000000000:
                self._channel_entities[cid] = ent
            peer = self._adapter.make_peer(ent)
            out.append(peer)
            by_cid[cid] = peer
        self._peers_by_cid = by_cid
        self._peers_refresh_at = (
            self._clock() + self._cfg.peers_refresh_seconds if missing else 0.0
        )
        return out

    async def _poll_once(self, peers: list) -> str:
        cfg = self._cfg
        batch_size = max(2, int(getattr(cfg, "poll_batch_size", 8) or 8))
        chunks = [peers[idx : idx + batch_size] for idx in range(0, len(peers), batch_size)] or [peers]
        call = getattr(self._adapter, "call", None)
        t_total = self._clock()

        for chunk_idx, chunk in enumerate(chunks):
            if chunk_idx > 0:
                # Nhường event loop giữa các lô nhỏ để Telegram Push & HybridV5 HTTP không bị khựng
                await asyncio.sleep(0.08)
            t0 = self._clock()
            self.inflight_requests += 1
            self.max_inflight_requests = max(self.max_inflight_requests, self.inflight_requests)
            try:
                request = self._adapter.make_request(chunk)
                resp = await asyncio.wait_for(
                    call(request) if call is not None else self._client(request),
                    timeout=cfg.request_timeout,
                )
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                self._st["timeout"] += 1
                self._timeout_streak += 1
                if self._timeout_streak >= 3:
                    self._all_peers = None
                await self._maybe_reconnect()
                return "timeout"
            except Exception as exc:
                secs = self._adapter.flood_seconds(exc)
                if secs:
                    self._on_flood(secs, t0, lane="general")
                    return "flood"
                self._st["error"] += 1
                self._err_streak += 1
                now = self._clock()
                if now - self._last_err_log >= 30.0:
                    self._last_err_log = now
                    self._log.warning(
                        "⚠️ [Rx] poll lỗi (%s lần liên tiếp): %s: %r",
                        self._err_streak, type(exc).__name__, exc,
                    )
                if self._err_streak >= 3:
                    self._all_peers = None
                await self._maybe_reconnect()
                return "error"
            finally:
                self.inflight_requests -= 1

            try:
                await self._apply(resp)
            except Exception as exc:
                self._log.warning("⚠️ [Rx] xử lý phản hồi lỗi: %s: %r", type(exc).__name__, exc)

        lat_ms = (self._clock() - t_total) * 1000.0
        self._last_ok = self._clock()
        self._err_streak = 0
        self._timeout_streak = 0
        self._last_ok_start = t_total
        self._note_ok_for_interval()
        self._st["ok"] += 1
        self._st["lat_sum"] += lat_ms
        self._st["lat_max"] = max(self._st["lat_max"], lat_ms)
        return "ok"

    def _on_flood(self, secs: int, t0: float, *, lane: str = "general") -> None:
        cfg = self._cfg
        now = self._clock()
        self._pause_until = max(self._pause_until, now + secs)
        self._last_ok = now
        self._ok_streak = 0
        self._st["flood"] += 1
        raw = max(1, secs - 1)
        cap = max(cfg.poll_interval, cfg.max_adaptive_interval)
        if self._last_ok_start is None:
            new_interval = self._interval
        else:
            step_up = min(1.5, max(0.5, raw * 0.35))
            new_interval = min(cap, round(max(cfg.poll_interval, self._interval + step_up), 2))
        if new_interval > self._interval + 0.05 or now - self._last_flood_log.get(lane, float("-inf")) >= 30.0:
            self._last_flood_log[lane] = now
            self._log.warning(
                "⏳ [Rx] FloodWait %ss lane=%s — nghỉ poll, nhịp poll %.1fs -> %.1fs",
                raw, lane, self._interval, new_interval,
            )
        self._interval = new_interval

    def _note_ok_for_interval(self) -> None:
        cfg = self._cfg
        self._ok_streak += 1
        if self._interval > cfg.poll_interval and self._ok_streak >= cfg.flood_decay_after:
            self._ok_streak = 0
            self._interval = max(cfg.poll_interval, round(self._interval - 0.25, 2))

    async def _maybe_reconnect(self) -> None:
        cfg = self._cfg
        now = self._clock()
        since_ok = now - (self._last_ok if self._last_ok is not None else self._started_at)
        if since_ok < cfg.stall_reconnect_seconds:
            return
        if now - self._last_reconnect < cfg.reconnect_cooldown_seconds:
            return
        self._last_reconnect = now
        self._all_peers = None
        self._log.warning(
            "🔌 [Rx] %.0fs không có phản hồi OK — đóng connection để watchdog reconnect", since_ok
        )
        try:
            await asyncio.wait_for(self._client.disconnect(), timeout=5.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log.warning("⚠️ [Rx] disconnect lỗi: %s: %r", type(exc).__name__, exc)

    # ── đồng bộ tức thì & giữ Push ấm trên các kênh Nóng ───────
    async def _wait_diff_wake(self, timeout: float) -> None:
        if timeout <= 0:
            return
        if self._diff_wake is None:
            await asyncio.sleep(timeout)
            return
        try:
            await asyncio.wait_for(self._diff_wake.wait(), timeout=timeout)
            self._diff_wake.clear()
        except asyncio.TimeoutError:
            pass

    async def _channel_diff_loop(self) -> None:
        """Kéo GetChannelDifference ưu tiên tuyệt đối cho:
        1) Kênh vừa báo UpdateChannelTooLong hoặc pts tăng bất ngờ (0ms chờ);
        2) Các kênh broadcast Nóng (giữ Push ấm liên tục & bắt tin/edit mới).
        """
        cfg = self._cfg
        make_diff = getattr(self._adapter, "make_channel_diff_request", None)
        if not callable(make_diff):
            return
        rr_idx = 0
        await self._wait_diff_wake(max(1.5, cfg.startup_delay_seconds + 0.5))
        while True:
            try:
                now = self._clock()
                if not self._client.is_connected() or now < self._diff_pause_until:
                    await self._wait_diff_wake(1.0)
                    continue

                urgent = False
                cid: Optional[int] = None
                while self._urgent_diff_q:
                    cand = self._urgent_diff_q.popleft()
                    self._urgent_diff_set.discard(cand)
                    if cand in self._channel_entities and self._channel_pts.get(cand, 0) > 0:
                        cid = cand
                        urgent = True
                        break

                if cid is None:
                    hot = self._get_hot_chats()
                    pool_source = hot if hot else self._chats
                    candidates = [
                        c for c in pool_source
                        if c < -1000000000000
                        and c in self._channel_entities
                        and self._channel_pts.get(c, 0) > 0
                    ]
                    if not candidates:
                        await self._wait_diff_wake(1.5)
                        continue
                    picked = None
                    for offset in range(len(candidates)):
                        cand = candidates[(rr_idx + offset) % len(candidates)]
                        if now >= self._channel_next_diff_at.get(cand, 0.0):
                            picked = cand
                            rr_idx = (rr_idx + offset + 1) % len(candidates)
                            break
                    if picked is None:
                        next_at = min(self._channel_next_diff_at.get(c, now + self._diff_step) for c in candidates)
                        await self._wait_diff_wake(min(self._diff_step, max(0.2, next_at - now)))
                        continue
                    cid = picked

                pts = self._channel_pts.get(cid, 0)
                ent = self._channel_entities.get(cid)
                req = make_diff(ent, pts, limit=int(getattr(cfg, "channel_diff_limit", 10) or 10)) if (ent is not None and pts > 0) else None
                if req is None:
                    await self._wait_diff_wake(0.5)
                    continue

                call = getattr(self._adapter, "call", None)
                resp = await asyncio.wait_for(
                    call(req) if call is not None else self._client(req),
                    timeout=cfg.request_timeout,
                )
                self._diff_ok_streak += 1
                base_step = max(0.6, float(cfg.push_keepwarm_step_seconds))
                if self._diff_step > base_step and self._diff_ok_streak >= 20:
                    self._diff_ok_streak = 0
                    self._diff_step = max(base_step, round(self._diff_step - 0.25, 2))

                self._handle_channel_diff_response(cid, pts, resp)
                if not urgent and not self._urgent_diff_q:
                    await self._wait_diff_wake(self._diff_step)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                secs = self._adapter.flood_seconds(exc)
                if secs:
                    self._diff_ok_streak = 0
                    self._diff_pause_until = max(self._diff_pause_until, self._clock() + secs + 3.0)
                    self._diff_step = min(10.0, round(self._diff_step * 1.35, 2))
                    self._log.warning(
                        "⏳ [PushWarm] FloodWait %ss lane=channel_diff — giãn nhịp lên %.1fs",
                        max(1, secs - 1), self._diff_step,
                    )
                else:
                    await self._wait_diff_wake(self._diff_step)

    def _handle_channel_diff_response(self, cid: int, prev_pts: int, resp: Any) -> None:
        """PATCH_MARKER_2026-12-15-telegram-updates-p0

        Offer toàn bộ message/other_update trước, chỉ tiến manual pts khi
        không có SINK_FAILED. final=false luôn phân trang tiếp; cooldown
        tôn trọng timeout của server, mặc định 1s.
        """
        now = self._clock()
        new_pts = int(getattr(resp, "pts", 0) or 0)
        if new_pts <= 0:
            dlg = getattr(resp, "dialog", None)
            new_pts = int(getattr(dlg, "pts", 0) or 0)

        srv_timeout = getattr(resp, "timeout", None)
        try:
            cooldown = min(60.0, max(0.0, float(srv_timeout))) if srv_timeout is not None else 1.0
        except (TypeError, ValueError):
            cooldown = 1.0
        self._channel_next_diff_at[cid] = now + cooldown

        entity_map = self._build_entity_map(resp)
        sink_failed = False
        seen_any = False

        new_msgs = list(getattr(resp, "new_messages", None) or ())
        if not new_msgs:
            new_msgs = list(getattr(resp, "messages", None) or ())
        for msg in new_msgs:
            seen_any = True
            self._finish_init_message(msg, entity_map)
            is_edited = bool(getattr(msg, "edit_date", None))
            result = self._offer_detailed(cid, msg, edited=is_edited, source="channel_diff")
            if result == OfferResult.SINK_FAILED:
                sink_failed = True

        for upd in getattr(resp, "other_updates", None) or ():
            uname = type(upd).__name__
            if uname not in ("UpdateNewChannelMessage", "UpdateEditChannelMessage"):
                continue
            msg = getattr(upd, "message", None)
            if msg is None:
                continue
            seen_any = True
            self._finish_init_message(msg, entity_map)
            result = self._offer_detailed(
                cid, msg, edited=(uname == "UpdateEditChannelMessage"), source="channel_diff"
            )
            if result == OfferResult.SINK_FAILED:
                sink_failed = True

        if sink_failed:
            self._log.warning(
                "⚠️ [Diff] sink lỗi chat=%s — giữ pts=%s để thử lại, không tiến cursor",
                cid, prev_pts,
            )
            self._channel_next_diff_at[cid] = now + 1.0
            return

        if new_pts > prev_pts:
            self._channel_pts[cid] = new_pts
            self._diff_no_progress.pop(cid, None)
        elif seen_any:
            self._diff_no_progress.pop(cid, None)

        if getattr(resp, "final", True) is False:
            if new_pts > prev_pts or seen_any:
                self.request_urgent_diff(cid)
            else:
                count = self._diff_no_progress.get(cid, 0) + 1
                self._diff_no_progress[cid] = count
                if count <= 3:
                    self.request_urgent_diff(cid)
                else:
                    self._log.warning(
                        "⚠️ [Diff] final=false nhưng không tiến triển chat=%s pts=%s lần=%s — chờ cooldown",
                        cid, prev_pts, count,
                    )

    def _build_entity_map(self, resp: Any) -> dict[int, Any]:
        ad = self._adapter
        out: dict[int, Any] = {}
        for item in getattr(resp, "chats", None) or ():
            try:
                out[ad.peer_id(item)] = item
            except Exception:
                pass
        for item in getattr(resp, "users", None) or ():
            try:
                out[ad.peer_id(item)] = item
            except Exception:
                pass
        return out

    def _finish_init_message(self, msg: Any, entity_map: dict[int, Any]) -> None:
        if msg is None:
            return
        finish = getattr(msg, "_finish_init", None)
        if callable(finish) and getattr(msg, "_client", None) is None:
            try:
                finish(self._client, entity_map, None)
            except Exception:
                pass

    # ── xử lý phản hồi poll ────────────────────────────────────
    async def _apply(self, resp: Any) -> None:
        ad = self._adapter
        entity_map = self._build_entity_map(resp)
        raw_msgs: dict = {}
        for rm in getattr(resp, "messages", None) or []:
            peer = getattr(rm, "peer_id", None)
            if peer is not None:
                raw_msgs[(ad.peer_id(peer), int(rm.id))] = rm

        for dialog in getattr(resp, "dialogs", None) or []:
            try:
                cid = ad.peer_id(dialog.peer)
            except Exception:
                continue
            if cid not in self._chat_set:
                continue

            top = int(getattr(dialog, "top_message", 0) or 0)
            raw = raw_msgs.get((cid, top)) if top > 0 else None
            edit_dt = getattr(raw, "edit_date", None) if raw is not None else None
            edit_ts = int(edit_dt.timestamp()) if edit_dt else 0
            checkpoint = self._state.get(cid)

            # PATCH_MARKER_2026-12-15-telegram-updates-p0: chỉ seed manual
            # pts lần đầu. Không nhảy cursor khi dialog pts cách xa, vì như
            # vậy sẽ bỏ qua toàn bộ edit/event trong khoảng gap. Pts tăng mà
            # top_message không đổi -> kéo diff từ cursor cũ ngay.
            d_pts = int(getattr(dialog, "pts", 0) or 0)
            if d_pts > 0 and cid < -1000000000000:
                prev_pts = self._channel_pts.get(cid, 0)
                if prev_pts <= 0:
                    self._channel_pts[cid] = d_pts
                elif d_pts > prev_pts and checkpoint is not None and top <= checkpoint[0]:
                    self.request_urgent_diff(cid)

            if top <= 0:
                continue

            if checkpoint is None:
                stale_top = False
                validator = self._accept_backfill or self._accept
                if raw is not None and validator is not None:
                    try:
                        stale_top = not validator(raw)
                    except Exception:
                        stale_top = False
                if stale_top:
                    seed = (top, edit_ts)
                else:
                    seed = (max(0, top - max(0, int(self._cfg.bootstrap_lookback))), 0)
                if self._bootstrap_checkpoint is not None:
                    checkpoint = await self._bootstrap_checkpoint(cid, seed[0], seed[1])
                else:
                    checkpoint = seed
                self._state[cid] = checkpoint
                if top > checkpoint[0] or (top == checkpoint[0] and edit_ts > checkpoint[1]):
                    self._dispatch_poll_delta(cid, checkpoint, (top, edit_ts), raw, entity_map)
                continue
            if top < checkpoint[0] or (top == checkpoint[0] and edit_ts < checkpoint[1]):
                continue
            if top > checkpoint[0] or (top == checkpoint[0] and edit_ts > checkpoint[1]):
                self._dispatch_poll_delta(cid, checkpoint, (top, edit_ts), raw, entity_map)

    def _dispatch_poll_delta(
        self,
        cid: int,
        checkpoint: tuple[int, int],
        target: tuple[int, int],
        raw: Any,
        entity_map: dict[int, Any],
    ) -> None:
        top, edit_ts = target
        single_step = (top == checkpoint[0] + 1) or (
            top == checkpoint[0] and edit_ts > checkpoint[1]
        )
        if (
            single_step
            and raw is not None
            and int(getattr(raw, "id", 0) or 0) == top
            and self._fast_q is not None
            and cid not in self._pending_targets
            and cid not in self._fast_inflight
        ):
            self._finish_init_message(raw, entity_map)
            is_edited = (top == checkpoint[0]) or bool(getattr(raw, "edit_date", None))
            self._fast_inflight.add(cid)
            self._fast_q.put_nowait((cid, raw, is_edited, target))
            return
        self._request_backfill(cid, target)

    async def _fast_loop(self) -> None:
        """Ghi bền & giao thẳng tin mới từ GetPeerDialogs mà không gọi thêm get_messages."""
        assert self._fast_q is not None
        while True:
            cid, raw, is_edited, target = await self._fast_q.get()
            try:
                keys: set[tuple] = set()
                disposition, env, key = self._prepare_backfill_envelope(
                    cid, raw, edited=is_edited, local_keys=keys
                )
                if disposition == OfferResult.SINK_FAILED:
                    self._request_backfill(cid, target)
                    continue
                items = [(env, key)] if (env is not None and key is not None) else []
                written = await self._commit_backfill_batch(cid, items, target)
                if written < 0:
                    self._request_backfill(cid, target)
                elif written > 0:
                    self._st["fast"] += written
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("⚠️ [Rx-Fast] lỗi chat=%s: %s — rơi về backfill", cid, exc)
                self._request_backfill(cid, target)
            finally:
                self._fast_inflight.discard(cid)
                if cid in self._pending_targets:
                    self._schedule_fetch(cid)
                self._fast_q.task_done()

    def _request_backfill(self, cid: int, target: tuple[int, int]) -> None:
        previous = self._pending_targets.get(cid)
        if previous is None or target > previous:
            self._pending_targets[cid] = target
        self._schedule_fetch(cid)

    def _schedule_fetch(self, cid: int) -> None:
        if self._fetch_q is None or cid in self._fetch_scheduled or cid in self._fast_inflight:
            return
        self._fetch_scheduled.add(cid)
        self._fetch_q.put_nowait(cid)

    def _schedule_delayed_fetch(self, cid: int, delay: float) -> None:
        """Đặt lịch chạy lại backfill sau khi pause/lỗi tạm thời để không bỏ rơi tin."""
        if cid not in self._pending_targets:
            return
        existing = self._retry_tasks.get(cid)
        if existing is not None and not existing.done():
            return

        async def _delayed() -> None:
            try:
                await asyncio.sleep(max(0.5, float(delay)))
                if cid in self._pending_targets:
                    self._schedule_fetch(cid)
            except asyncio.CancelledError:
                pass
            finally:
                if self._retry_tasks.get(cid) is asyncio.current_task():
                    self._retry_tasks.pop(cid, None)

        try:
            self._retry_tasks[cid] = asyncio.create_task(_delayed(), name=f"rx-retry-{cid}")
        except RuntimeError:
            pass

    async def _fetch_loop(self) -> None:
        assert self._fetch_q is not None
        while True:
            cid = await self._fetch_q.get()
            try:
                await self._process_fetch_job(cid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning(
                    "⚠️ [Rx] backfill lỗi chat=%s: %s: %r — thử lại sau 2s",
                    cid, type(exc).__name__, exc,
                )
                self._fetch_scheduled.discard(cid)
                if cid in self._pending_targets:
                    self._schedule_delayed_fetch(cid, 2.0)
            finally:
                self._fetch_q.task_done()

    async def _process_fetch_job(self, cid: int) -> bool:
        resume = False
        retry_delay = 0.0
        try:
            target = self._pending_targets.get(cid)
            if target is None:
                return True
            now = self._clock()
            if now < self._pause_until:
                retry_delay = max(1.0, self._pause_until - now + 0.2)
                return False
            checkpoint = self._state.get(cid)
            if checkpoint is None:
                checkpoint = (
                    await self._bootstrap_checkpoint(cid, 0, 0)
                    if self._bootstrap_checkpoint is not None else (0, 0)
                )
                self._state[cid] = checkpoint
            if target <= checkpoint:
                if self._pending_targets.get(cid, target) <= checkpoint:
                    self._pending_targets.pop(cid, None)
                else:
                    resume = True
                return True
            if not await self._drain_to_target(cid, checkpoint, target):
                retry_delay = max(1.5, self._pause_until - self._clock() + 0.2)
                return False

            committed = self._state[cid]
            if committed >= self._pending_targets.get(cid, target):
                self._pending_targets.pop(cid, None)
                self._log.info(
                    "📥 [Rx] backfill hoàn tất chat=%s checkpoint=%s target=%s",
                    cid, checkpoint[0], committed[0],
                )
            else:
                resume = True
            return True
        finally:
            self._fetch_scheduled.discard(cid)
            if resume:
                self._schedule_fetch(cid)
            elif retry_delay > 0 and cid in self._pending_targets:
                self._schedule_delayed_fetch(cid, retry_delay)

    def _prepare_backfill_envelope(
        self, cid: int, message: Any, *, edited: bool, local_keys: set[tuple]
    ) -> tuple[OfferResult, Optional[Envelope], Optional[tuple]]:
        if message is None or int(cid) not in self._chat_set:
            return OfferResult.INVALID, None, None
        mid = getattr(message, "id", None)
        if mid is None:
            return OfferResult.INVALID, None, None
        validator = self._accept_backfill or self._accept
        try:
            if validator is not None and not validator(message):
                self._st["rejected"] += 1
                return OfferResult.FILTERED, None, None
        except Exception as exc:
            self._log.error("❌ [Rx] accept_backfill lỗi chat=%s message=%s: %r", cid, mid, exc)
            return OfferResult.SINK_FAILED, None, None

        key = _message_key(int(cid), message, edited)
        # A RAM-only push cannot justify advancing a durable poll cursor.
        if key in local_keys or self._seen.get(key, False):
            if key in self._seen:
                self._seen.move_to_end(key)
            self._st["dup"] += 1
            return OfferResult.DUPLICATE, None, key
        local_keys.add(key)

        age = age_seconds(telegram_message_time(message))
        age = age if age is not None else -1.0
        env = Envelope(int(cid), message, bool(edited), "poll", time.perf_counter(), age)
        return OfferResult.ACCEPTED, env, key

    def _mark_backfill_committed(
        self,
        items: list[tuple[Envelope, tuple]],
        written_indices: Optional[set[int]] = None,
    ) -> int:
        written_count = 0
        for idx, (env, key) in enumerate(items):
            was_seen = key in self._seen
            self.acknowledge_persisted(env)
            if written_indices is not None and idx not in written_indices:
                self._st["db_dup"] += 1
                continue
            if not was_seen:
                self._st["poll"] += 1
                if env.age_s >= 0:
                    self._st["age_sum"] += env.age_s
                    self._st["age_n"] += 1
                    self._st["age_max"] = max(self._st["age_max"], env.age_s)
            written_count += 1
        return written_count

    async def _commit_backfill_batch(
        self, cid: int, items: list[tuple[Envelope, tuple]], checkpoint: tuple[int, int]
    ) -> int:
        """Trả về số tin mới thực sự ghi được (>=0), hoặc -1 nếu lỗi commit."""
        envelopes = [env for env, _key in items]
        if self._commit_backfill is not None:
            try:
                committed = self._commit_backfill(cid, envelopes, checkpoint)
                if inspect.isawaitable(committed):
                    committed = await committed
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.error(
                    "❌ [Rx] commit backfill lỗi chat=%s cursor=%s: %r", cid, checkpoint, exc
                )
                return -1
            if not committed:
                return -1
            written_indices = None
            if isinstance(committed, dict) and "written_indices" in committed:
                written_indices = set(committed["written_indices"])
            written = self._mark_backfill_committed(items, written_indices=written_indices)
            self._state[cid] = checkpoint
            return written

        written = 0
        for env in envelopes:
            result = self._offer_detailed(
                cid, env.message, edited=env.edited, source="poll"
            )
            if result == OfferResult.SINK_FAILED:
                return -1
            if result == OfferResult.ACCEPTED:
                written += 1
        self._state[cid] = checkpoint
        return written

    async def _drain_to_target(
        self, cid: int, checkpoint: tuple[int, int], target: tuple[int, int]
    ) -> bool:
        checkpoint_id, _checkpoint_edit_ts = checkpoint
        target_id, target_edit_ts = target
        timeout = max(0.1, float(self._cfg.fetch_timeout))

        try:
            if target_id == checkpoint_id:
                result = await asyncio.wait_for(
                    self._client.get_messages(cid, ids=[target_id]), timeout=timeout
                )
                if isinstance(result, (list, tuple)):
                    messages = [message for message in result if message]
                else:
                    messages = [result] if result else []
                items: list[tuple[Envelope, tuple]] = []
                keys: set[tuple] = set()
                for message in messages:
                    disposition, env, key = self._prepare_backfill_envelope(
                        cid, message, edited=True, local_keys=keys
                    )
                    if disposition == OfferResult.SINK_FAILED:
                        return False
                    if env is not None and key is not None:
                        items.append((env, key))
                return (await self._commit_backfill_batch(cid, items, target)) >= 0

            batch_size = max(1, int(self._cfg.backfill_batch_size))
            iterator = self._client.iter_messages(
                cid,
                limit=min(batch_size, target_id - checkpoint_id),
                reverse=True,
                min_id=checkpoint_id,
                max_id=target_id + 1,
                wait_time=0,
            )
            last_seen_id = checkpoint_id
            scanned_in_batch = 0
            batch: list[tuple[Envelope, tuple]] = []
            local_keys: set[tuple] = set()
            try:
                async with asyncio.timeout(timeout):
                    async for message in iterator:
                        message_id = int(getattr(message, "id", 0) or 0)
                        if message_id <= checkpoint_id:
                            continue
                        if message_id > target_id or message_id < last_seen_id:
                            raise RuntimeError(
                                f"history iterator out of order: previous={last_seen_id} id={message_id} target={target_id}"
                            )
                        if message_id == last_seen_id:
                            continue
                        disposition, env, key = self._prepare_backfill_envelope(
                            cid, message, edited=bool(getattr(message, "edit_date", None)),
                            local_keys=local_keys,
                        )
                        if disposition == OfferResult.SINK_FAILED:
                            return False
                        if env is not None and key is not None:
                            batch.append((env, key))
                        last_seen_id = message_id
                        scanned_in_batch += 1
                        if scanned_in_batch >= batch_size:
                            break

                cursor = (target_id, target_edit_ts)
                if scanned_in_batch == batch_size and last_seen_id < target_id:
                    cursor = (last_seen_id, 0)
                return (await self._commit_backfill_batch(cid, batch, cursor)) >= 0
            finally:
                close = getattr(iterator, "aclose", None)
                if close is not None:
                    try:
                        await close()
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            flood_seconds = self._adapter.flood_seconds(exc)
            if flood_seconds:
                self._pause_until = max(
                    self._pause_until, self._clock() + max(1, flood_seconds)
                )
                self._log.warning(
                    "⚠️ [Rx] FloodWait %ss lane=general phase=backfill chat=%s — giữ checkpoint",
                    flood_seconds, cid,
                )
            else:
                self._log.warning(
                    "⚠️ [Rx] backfill lỗi chat=%s checkpoint=%s target=%s: %s: %r",
                    cid, checkpoint, target, type(exc).__name__, exc,
                )
            return False


# ═══════════════════════════════════════════════════════════════
# IngressStage — ghi hộp thư bền theo lô
# ═══════════════════════════════════════════════════════════════
class IngressStage:
    """Nhận Envelope, gom thành lô, ghi bền bằng MỘT commit, rồi giao cho on_row."""

    def __init__(
        self,
        *,
        build_row: Callable[[Envelope], tuple],
        persist: Callable[[list], list],
        on_row: Callable[[Envelope, int], Any],
        on_persisted: Optional[Callable[[Envelope], None]] = None,
        persist_checkpointed: Optional[Callable[[list, int, int, int], Any]] = None,
        executor: Any = None,
        max_batch: int = 64,
        retries: int = 3,
        log: Optional[logging.Logger] = None,
    ):
        self._build_row = build_row
        self._persist = persist
        self._persist_checkpointed = persist_checkpointed
        self._on_row = on_row
        self._on_persisted = on_persisted
        self._executor = executor
        self._max_batch = max(1, int(max_batch))
        self._retries = max(1, int(retries))
        self._log = log or _log
        self._q: "deque[Envelope]" = deque()
        self._wake = asyncio.Event()
        self._busy = 0
        self._checkpoint_busy = 0
        self.failed = False
        self.batches = 0
        self.rows_written = 0
        self.duplicates = 0
        self.lost = 0

    def put(self, env: Envelope) -> None:
        self._q.append(env)
        # PATCH_MARKER_2026-12-15-message-flow-p0: cảnh báo sớm khi ghi bền
        # không theo kịp nhận tin; không drop envelope.
        if len(self._q) >= 1000 and len(self._q) % 500 == 0:
            self._log.warning("[Ingress] pending=%s — SQLite ghi bền đang chậm, giữ nguyên không drop", len(self._q))
        self._wake.set()

    @property
    def pending(self) -> int:
        return len(self._q) + self._busy + self._checkpoint_busy

    async def run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._q:
                batch = [self._q.popleft() for _ in range(min(len(self._q), self._max_batch))]
                self._busy = len(batch)
                try:
                    await self._flush(batch)
                except asyncio.CancelledError:
                    self._q.extendleft(reversed(batch))
                    raise
                except Exception:
                    self.failed = True
                    self._q.extendleft(reversed(batch))
                    self._log.exception("[Ingress] FATAL: persistence failed; stopping receiver instead of silently dropping events")
                    raise
                finally:
                    self._busy = 0

    async def commit_backfill_batch(
        self, chat_id: int, envelopes: list[Envelope], checkpoint: tuple[int, int]
    ) -> dict | bool:
        """Persist batch+cursor atomically, then expose new row IDs to workers."""
        self._checkpoint_busy += len(envelopes)
        try:
            return await self._commit_checkpoint_impl(chat_id, envelopes, checkpoint)
        finally:
            self._checkpoint_busy -= len(envelopes)

    async def _commit_checkpoint_impl(
        self, chat_id: int, envelopes: list[Envelope], checkpoint: tuple[int, int]
    ) -> dict | bool:
        if self._persist_checkpointed is None:
            self._log.error("❌ [Ingress] thiếu persist_checkpointed; không tiến cursor poll")
            return False
        try:
            rows = [self._build_row(env) for env in envelopes]
        except Exception as exc:
            self._log.error("❌ [Ingress] build backfill row lỗi: %r", exc)
            return False

        loop = asyncio.get_running_loop()
        results = None
        for attempt in range(self._retries):
            try:
                results = await loop.run_in_executor(
                    self._executor,
                    self._persist_checkpointed,
                    rows,
                    int(chat_id),
                    int(checkpoint[0]),
                    int(checkpoint[1]),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("⚠️ [Ingress] atomic backfill persist lỗi: %r", exc)
                results = None

            if isinstance(results, (list, tuple)) and len(results) == len(envelopes) and all(
                type(row_id) is int and row_id >= 0 for row_id in results
            ):
                break
            if attempt + 1 < self._retries:
                self._log.warning(
                    "⚠️ [Ingress] atomic checkpoint chưa xác nhận; retry %s/%s",
                    attempt + 1, self._retries - 1,
                )
                await asyncio.sleep(min(0.5, 0.05 * (2 ** attempt)))

        if not isinstance(results, (list, tuple)) or len(results) != len(envelopes) or any(
            type(r) is not int or r < 0 for r in results
        ):
            self._log.error(
                "❌ [Ingress] atomic backfill chưa commit chat=%s checkpoint=%s",
                chat_id, checkpoint,
            )
            return False

        self.batches += 1
        written_indices: list[int] = []
        for idx, (env, row_id) in enumerate(zip(envelopes, results)):
            if int(row_id) == 0:
                self.duplicates += 1
            else:
                self.rows_written += 1
                written_indices.append(idx)
                await self._deliver(env, int(row_id))
        return {"ok": True, "written_indices": written_indices}

    async def _flush(self, batch: list) -> None:
        loop = asyncio.get_running_loop()
        pending = batch
        for attempt in range(self._retries):
            valid_pending = []
            rows = []
            for e in pending:
                try:
                    rows.append(self._build_row(e))
                    valid_pending.append(e)
                except Exception as exc:
                    raise RuntimeError(f"Cannot build inbox row chat={e.chat_id} message={getattr(e.message, 'id', '?')}") from exc
            if not valid_pending:
                return
            pending = valid_pending
            try:
                results = await loop.run_in_executor(self._executor, self._persist, rows)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.error("❌ [Ingress] persist lỗi: %r", exc)
                results = [None] * len(pending)
            if not isinstance(results, (list, tuple)) or len(results) != len(pending) or any(
                rid is not None and (type(rid) is not int or rid < 0) for rid in results
            ):
                self._log.error("[Ingress] invalid persist acknowledgement; retry full batch")
                results = [None] * len(pending)
            self.batches += 1
            retry: list = []
            for env, rid in zip(pending, results):
                if rid is None:
                    retry.append(env)
                else:
                    if self._on_persisted is not None:
                        self._on_persisted(env)
                    if rid == 0:
                        self.duplicates += 1
                    else:
                        self.rows_written += 1
                        await self._deliver(env, int(rid))
            if not retry:
                return
            pending = retry
            if attempt + 1 < self._retries:
                self._log.warning(
                    "⚠️ [Ingress] ghi DB chưa được %s tin, thử lại %s/%s",
                    len(pending), attempt + 1, self._retries - 1,
                )
                await asyncio.sleep(min(0.5, 0.05 * (2 ** attempt)))
        raise RuntimeError(f"SQLite write not acknowledged for {len(pending)} events after {self._retries} attempts")

    async def _deliver(self, env: Envelope, row_id: int) -> None:
        try:
            result = self._on_row(env, row_id)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log.error("❌ [Ingress] on_row lỗi row=%s: %r", row_id, exc)

    async def drain(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while self.pending and not self.failed and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        return not self.pending
