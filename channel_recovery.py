# -*- coding: utf-8 -*-
"""P0-2: khôi phục kênh Telegram chưa resolve được lúc khởi động.

Bối cảnh (log 15/12/2026 07:27:54): session đổi từ @jamena12 sang @urabe11,
entity cache của session mới còn rỗng và TELEGRAM_SYNC_DIALOGS=false nên
22/53 kênh báo "Could not find the input entity". Code cũ gọi
``Config.CHANNEL_CONFIG.pop()`` => các kênh đó bị loại vĩnh viễn đến lần
khởi động sau (whitelist ở _process_telegram_message_impl bỏ tin của chúng).

Module này:
  * giữ lại cấu hình của kênh bị loại (``defer``);
  * thử lại nền theo backoff, định kỳ làm nóng entity cache bằng get_dialogs;
  * trả cấu hình về ``config_map`` ngay khi kênh truy cập được.

Không import telethon nên test offline được; truyền ``resolve`` / ``warm_cache``
/ ``fatal`` từ bên ngoài.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, MutableMapping, Optional, Sequence

PATCH_MARKER = "PATCH_MARKER_2026-12-15-channel-recovery-p0"

ResolveFn = Callable[[int], Awaitable[bool]]
WarmFn = Callable[[], Awaitable[Any]]
RecoveredFn = Callable[[int, Any], None]

DEFAULT_DELAYS = (15.0, 30.0, 60.0, 120.0, 300.0)


class DeferredChannelRecovery:
    """Giữ kênh chưa truy cập được và tự khôi phục nền."""

    def __init__(
        self,
        *,
        config_map: MutableMapping[int, Any],
        resolve: ResolveFn,
        warm_cache: Optional[WarmFn] = None,
        fatal: Sequence[type] = (),
        log: Optional[logging.Logger] = None,
        delays: Sequence[float] = DEFAULT_DELAYS,
        warm_every: int = 3,
        max_attempts: int = 60,
        concurrency: int = 4,
        resolve_timeout: float = 10.0,
        on_recovered: Optional[RecoveredFn] = None,
    ) -> None:
        self._config_map = config_map
        self._resolve = resolve
        self._warm = warm_cache
        self._fatal = tuple(fatal)
        self._log = log or logging.getLogger(__name__)
        self._delays = tuple(float(d) for d in delays) or (60.0,)
        self._warm_every = max(1, int(warm_every))
        self._max_attempts = max(1, int(max_attempts))
        self._concurrency = max(1, int(concurrency))
        self._resolve_timeout = max(0.01, float(resolve_timeout))
        self._on_recovered = on_recovered
        self._pending: dict[int, Any] = {}
        self.attempts = 0
        self.recovered_total = 0

    # ------------------------------------------------------------------ state
    @property
    def pending(self) -> list[int]:
        return sorted(self._pending)

    def defer(self, chat_id: int, cfg: Any) -> None:
        """Ghi nhớ kênh bị loại để thử lại sau."""
        self._pending[int(chat_id)] = cfg

    def delay_for(self, attempt: int) -> float:
        """Thời gian chờ trước lần thử thứ ``attempt`` (bắt đầu từ 1)."""
        idx = min(max(int(attempt), 1) - 1, len(self._delays) - 1)
        return self._delays[idx]

    # ---------------------------------------------------------------- attempt
    async def attempt_once(self) -> list[int]:
        """Thử resolve lại mọi kênh đang chờ; trả danh sách kênh vừa khôi phục."""
        if not self._pending:
            return []
        self.attempts += 1

        if self._warm is not None and (self.attempts - 1) % self._warm_every == 0:
            try:
                await self._warm()
            except asyncio.CancelledError:
                raise
            except self._fatal:
                raise
            except Exception as exc:  # warm-up lỗi không được chặn việc resolve
                self._log.warning(
                    "⚠️ [ChannelRecovery] làm nóng entity cache lỗi: %s: %r",
                    type(exc).__name__, exc,
                )

        sem = asyncio.Semaphore(self._concurrency)

        async def _one(cid: int) -> tuple[int, bool]:
            async with sem:
                try:
                    ok = await asyncio.wait_for(
                        self._resolve(cid), timeout=self._resolve_timeout
                    )
                    return cid, bool(ok)
                except asyncio.CancelledError:
                    raise
                except self._fatal:
                    raise
                except Exception as exc:
                    self._log.debug(
                        "[ChannelRecovery] chat=%s chưa resolve được: %s: %r",
                        cid, type(exc).__name__, exc,
                    )
                    return cid, False

        results = await asyncio.gather(*(_one(cid) for cid in list(self._pending)))

        recovered: list[int] = []
        for cid, ok in results:
            if not ok:
                continue
            cfg = self._pending.pop(cid, None)
            if cfg is None:
                continue
            # setdefault: không ghi đè nếu cấu hình đã được thêm lại bằng đường khác
            self._config_map.setdefault(cid, cfg)
            recovered.append(cid)
            self.recovered_total += 1
            if self._on_recovered is not None:
                try:
                    self._on_recovered(cid, cfg)
                except Exception as exc:
                    self._log.warning(
                        "⚠️ [ChannelRecovery] on_recovered lỗi chat=%s: %r", cid, exc
                    )

        if recovered:
            self._log.warning(
                "🟢 [ChannelRecovery] khôi phục %s kênh (lần thử %s), còn chờ %s",
                len(recovered), self.attempts, len(self._pending),
            )
        elif self._pending:
            self._log.info(
                "⏳ [ChannelRecovery] lần thử %s: còn %s kênh chưa truy cập được",
                self.attempts, len(self._pending),
            )
        return recovered

    # -------------------------------------------------------------------- run
    async def run(self, stop_event: asyncio.Event) -> None:
        """Vòng nền: chờ theo backoff rồi thử lại tới khi hết kênh chờ."""
        attempt = 0
        while self._pending and not stop_event.is_set():
            attempt += 1
            try:
                await asyncio.wait_for(
                    stop_event.wait(), timeout=self.delay_for(attempt)
                )
                return  # có lệnh dừng
            except asyncio.TimeoutError:
                pass

            try:
                await self.attempt_once()
            except asyncio.CancelledError:
                raise
            except self._fatal as exc:
                self._log.error(
                    "❌ [ChannelRecovery] lỗi nghiêm trọng, dừng khôi phục: %s: %r",
                    type(exc).__name__, exc,
                )
                return
            except Exception as exc:
                self._log.warning(
                    "⚠️ [ChannelRecovery] vòng thử lỗi: %s: %r", type(exc).__name__, exc
                )

            if self._pending and attempt >= self._max_attempts:
                self._log.warning(
                    "⚠️ [ChannelRecovery] dừng sau %s lần; còn %s kênh không truy cập "
                    "được (kiểm tra tài khoản có còn trong kênh không): %s",
                    attempt, len(self._pending),
                    ", ".join(str(c) for c in self.pending),
                )
                return

        if not self._pending:
            self._log.warning("✅ [ChannelRecovery] mọi kênh đã được khôi phục")
