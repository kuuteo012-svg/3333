"""
🧹 QUEUE MANAGER — Giám sát queue, không drop tin
PATCH_MARKER_2026-12-15-message-flow-p0

Mục đích: tránh hiện tượng queue đầy khiến tin nhắn/code bị drop âm thầm.

Cơ chế:
  - Vòng loop chạy mỗi QUEUE_CHECK_INTERVAL giây, kiểm tra qsize() của mọi
    queue đã đăng ký.
  - Khi queue đạt >= QUEUE_SOFT_LIMIT_PCT (mặc định 75%) → log cảnh báo
    (rate-limited: 1 lần mỗi 6 lần check ~ 30s, tránh spam). Có thể bật
    cleanup sớm để drop entry cũ nhất và giữ lại tin mới.
  - Khi queue đạt >= QUEUE_HARD_LIMIT_PCT (mặc định 95%) → drop bớt entry
    CŨ NHẤT cho tới khi về mức QUEUE_SOFT_LIMIT_PCT. Lý do drop cũ (không
    phải drop mới): giftcode/tin nhắn mới đăng còn hạn sử dụng, cái cũ có
    thể đã hết hạn — giữ cái mới hơn có giá trị hơn.

Module này KHÔNG import main_script.py — main_script.py gọi register()
để đăng ký queue vào manager, tránh circular import.
"""

import asyncio
import time
from logger_setup import logger


class QueueManager:
    def __init__(
        self,
        soft_pct: float = 0.75,
        hard_pct: float = 0.95,
        check_interval: float = 5.0,
        cleanup_on_soft_limit: bool = False,
        cleanup_target_pct: float = 0.50,
    ):
        self._queues: dict = {}
        self._stats: dict = {}
        self._on_drop: dict = {}
        self.soft_pct = max(0.10, min(0.99, float(soft_pct)))
        self.hard_pct = max(self.soft_pct + 0.01, min(1.00, float(hard_pct)))
        self.check_interval = max(1.0, float(check_interval))
        self.cleanup_on_soft_limit = bool(cleanup_on_soft_limit)
        self.cleanup_target_pct = max(0.10, min(self.soft_pct - 0.01, float(cleanup_target_pct)))
        self._stop = asyncio.Event()
        self._task = None
        self._lock = asyncio.Lock()
        self._started_at = 0.0

    def register(self, name: str, queue: asyncio.Queue, on_drop=None):
        if not isinstance(queue, asyncio.Queue):
            return
        if name in self._queues:
            return
        self._queues[name] = queue
        self._stats[name] = {"dropped": 0, "warn_count": 0, "peak": 0, "maxsize": queue.maxsize}
        self._on_drop[name] = on_drop


    async def start(self):
        if self._task is not None:
            return self
        self._stop.clear()
        self._started_at = time.time()
        self._task = asyncio.create_task(self._loop(), name="queue-manager")
        return self

    async def stop(self):
        self._stop.set()
        task = self._task
        self._task = None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except Exception:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def snapshot(self) -> dict:
        out = {}
        for name, q in self._queues.items():
            st = self._stats.get(name, {})
            maxsize = max(1, q.maxsize)
            try:
                size = q.qsize()
            except Exception:
                size = 0
            out[name] = {
                "size": size,
                "maxsize": q.maxsize,
                "pct": round(size / maxsize * 100, 1),
                "dropped": st.get("dropped", 0),
                "peak": st.get("peak", 0),
                "warn_count": st.get("warn_count", 0),
            }
        return out

    async def _loop(self):
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            pass
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.check_interval)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self._check_all()
            except Exception as e:
                logger.debug(f"⚠️ [QueueMgr] check error: {e}")

    async def _check_all(self):
        async with self._lock:
            for name, q in list(self._queues.items()):
                st = self._stats.setdefault(name, {"dropped": 0, "warn_count": 0, "peak": 0, "maxsize": q.maxsize})
                try:
                    size = q.qsize()
                except Exception:
                    continue
                if size > st["peak"]:
                    st["peak"] = size
                maxsize = q.maxsize
                if maxsize <= 0:
                    continue
                ratio = size / maxsize
                if ratio >= self.soft_pct:
                    # PATCH_MARKER_2026-12-15-message-flow-p0: không drop bất
                    # kỳ queue nào. Item bền nằm trong SQLite khi queue đầy;
                    # item đã vào RAM phải được worker xử lý hoặc retry bền.
                    if st["warn_count"] % 6 == 0:
                        logger.warning(
                            "⚠️ [QueueMgr] '%s' gần đầy (%s/%s = %s%%) — giữ nguyên, không drop; backpressure ở DurableInbox",
                            name, size, maxsize, round(ratio * 100),
                        )
                    st["warn_count"] += 1
                else:
                    st["warn_count"] = 0

    def _drop_oldest(self, name: str, q: asyncio.Queue, target_size: int) -> int:
        on_drop = self._on_drop.get(name)
        dropped = 0
        guard = 0
        while q.qsize() > target_size and guard < 10000:
            guard += 1
            try:
                item = q.get_nowait()
                if on_drop is not None:
                    try:
                        on_drop(item)
                    except Exception:
                        logger.debug("⚠️ [QueueMgr] on_drop lỗi cho '%s'", name, exc_info=True)
                try:
                    q.task_done()
                except Exception:
                    pass
                dropped += 1
            except asyncio.QueueEmpty:
                break
        return dropped


_queue_manager: "QueueManager | None" = None


def init_queue_manager(
    soft_pct: float = 0.75,
    hard_pct: float = 0.95,
    check_interval: float = 5.0,
    cleanup_on_soft_limit: bool = False,
    cleanup_target_pct: float = 0.50,
) -> QueueManager:
    global _queue_manager
    if _queue_manager is None:
        _queue_manager = QueueManager(
            soft_pct,
            hard_pct,
            check_interval,
            cleanup_on_soft_limit,
            cleanup_target_pct,
        )
    return _queue_manager


def get_queue_manager() -> "QueueManager | None":
    return _queue_manager
