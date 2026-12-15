"""
📊 DATABASE MANAGEMENT (v4.0 - OPTIMIZED)
- WAL mode: đọc/ghi song song không block nhau
- Connection pool riêng cho async context
- Batch write: gom nhiều record ghi 1 lần thay vì từng dòng
- Prepared statements cache
"""

import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from logger_setup import logger


class CodeDatabase:
    """Quản lý database SQLite - tối ưu tốc độ cao"""

    def __init__(self, db_path: str = "data/code_history.db", stats_batch_size: int = 50):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.stats_batch_size = max(1, int(stats_batch_size))
        self._pending_account_stats: dict[str, dict] = {}
        self._pending_website_stats: dict[str, dict] = {}
        self._pending_stats_events = 0
        self._dispatch_known_codes: set[tuple[str, str]] = set()
        self._used_codes_cache: set[tuple[str, str]] = set()
        self._used_codes_loaded: bool = False
        # Timeout kết nối khớp PRAGMA busy_timeout=30000 bên dưới (cùng 30s).
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self._optimize_connection()
        self._init_tables()


    def _optimize_connection(self):
        """Bật các pragma tăng tốc SQLite đáng kể"""
        pragmas = [
            "PRAGMA journal_mode=WAL",        # Cho phép đọc/ghi song song
            "PRAGMA synchronous=NORMAL",       # Nhanh hơn FULL, vẫn an toàn
            "PRAGMA cache_size=-32000",        # 32MB cache trong RAM
            "PRAGMA temp_store=MEMORY",        # Temp tables trong RAM
            "PRAGMA mmap_size=268435456",      # 256MB memory-mapped I/O
            "PRAGMA wal_autocheckpoint=5000",  # Giảm checkpoint giữa các burst ghi
            "PRAGMA busy_timeout=30000",       # Tự retry 30s khi bị lock — khớp timeout kết nối
        ]
        for pragma in pragmas:
            try:
                self.conn.execute(pragma)
            except Exception:
                pass
        self.conn.commit()

    def _init_tables(self):
        """Tạo bảng và index"""
        try:
            with self._lock:
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS code_submission (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT NOT NULL,
                        account TEXT NOT NULL,
                        website TEXT NOT NULL,
                        status TEXT,
                        result TEXT,
                        submitted_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(code, account, website)
                    )
                """)
                # DEDUP VINH VIEN: 1 code chi xu ly 1 lan / domain
                # Older versions used UNIQUE(code, account), overwriting a
                # result when the same account/code was submitted to two sites.
                table_sql = self.conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='code_submission'"
                ).fetchone()[0]
                if "unique(code,account)" in "".join(table_sql.lower().split()):
                    self.conn.execute("BEGIN IMMEDIATE")
                    try:
                        self.conn.execute("ALTER TABLE code_submission RENAME TO code_submission_old")
                        self.conn.execute("""CREATE TABLE code_submission (
                            id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL,
                            account TEXT NOT NULL, website TEXT NOT NULL, status TEXT,
                            result TEXT, submitted_at TIMESTAMP,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            UNIQUE(code, account, website))""")
                        self.conn.execute("INSERT INTO code_submission SELECT * FROM code_submission_old")
                        self.conn.execute("DROP TABLE code_submission_old")
                        self.conn.commit()
                    except BaseException:
                        self.conn.rollback()
                        raise
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS used_codes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        domain TEXT NOT NULL,
                        code TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(domain, code)
                    )
                """)
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS code_dispatch_lanes (
                        domain TEXT NOT NULL,
                        code TEXT NOT NULL,
                        lane INTEGER NOT NULL,
                        batch TEXT NOT NULL,
                        account TEXT COLLATE NOCASE NOT NULL,
                        retryable INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY(domain, code, lane),
                        UNIQUE(domain, code, account)
                    )
                """)
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS submission_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        code TEXT NOT NULL,
                        account TEXT NOT NULL,
                        website TEXT NOT NULL,
                        status TEXT,
                        result TEXT,
                        attempt INTEGER,
                        submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS account_stats (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        account TEXT NOT NULL UNIQUE,
                        total_submitted INTEGER DEFAULT 0,
                        total_success INTEGER DEFAULT 0,
                        total_failed INTEGER DEFAULT 0,
                        last_submit TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS website_stats (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        website TEXT NOT NULL UNIQUE,
                        total_submitted INTEGER DEFAULT 0,
                        total_success INTEGER DEFAULT 0,
                        total_failed INTEGER DEFAULT 0,
                        last_submit TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_code ON code_submission(code)")
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_account ON submission_log(account)")
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_website ON submission_log(website)")
                self.conn.execute("CREATE INDEX IF NOT EXISTS idx_submitted_at ON submission_log(submitted_at)")
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_submission_status_time "
                    "ON submission_log(status, submitted_at)"
                )
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS account_rotation (
                        domain TEXT PRIMARY KEY,
                        rotation_date TEXT NOT NULL,
                        cursor INTEGER NOT NULL DEFAULT 0,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS account_exhausted (
                        domain TEXT NOT NULL,
                        account TEXT NOT NULL,
                        rotation_date TEXT NOT NULL,
                        marked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (domain, account, rotation_date)
                    )
                """)
                # v3.5+: chỉ SUCCESS thật sự mới làm account ngừng nhập trong ngày.
                # Không tái sử dụng account_exhausted vì các bản cũ đã ghi cả
                # trạng thái "đạt giới hạn" vào bảng đó. Dùng bảng mới để
                # migration không kế thừa nhầm dữ liệu cũ.
                self.conn.execute("""
                    CREATE TABLE IF NOT EXISTS account_success_done (
                        domain TEXT NOT NULL,
                        account TEXT NOT NULL,
                        rotation_date TEXT NOT NULL,
                        marked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (domain, account, rotation_date)
                    )
                """)
                # Covering index cho get_account_rotation(): vừa lọc theo
                # domain/ngày vừa trả account mà không cần lookup lại bảng.
                # Xóa index cũ (domain, rotation_date) để không nhân đôi chi
                # phí ghi khi số account/domain tăng cao.
                self.conn.execute("DROP INDEX IF EXISTS idx_account_exhausted_day")
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_account_exhausted_lookup "
                    "ON account_exhausted(domain, rotation_date, account)"
                )
                self.conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_account_success_done_lookup "
                    "ON account_success_done(domain, rotation_date, account)"
                )
                self.conn.commit()
                known_rows = self.conn.execute(
                    "SELECT DISTINCT domain, code FROM code_dispatch_lanes"
                ).fetchall()
                self._dispatch_known_codes = {
                    (str(r[0]), str(r[1]).upper()) for r in known_rows
                }
                used_rows = self.conn.execute(
                    "SELECT domain, code FROM used_codes"
                ).fetchall()
                self._used_codes_cache = {
                    (str(r[0]), str(r[1]).upper()) for r in used_rows
                }
                self._used_codes_loaded = True
            logger.info(
                "✅ Database tables khởi tạo xong (WAL mode | RAM cache: used=%s, lanes=%s)",
                len(self._used_codes_cache),
                len(self._dispatch_known_codes),
            )
        except Exception as e:
            logger.error(f"❌ Lỗi tạo tables: {e}")
            raise

    def get_account_rotation(self, domain: str, rotation_date: str):
        """Load round-robin cursor and accounts already SUCCESS today."""
        with self._lock:
            try:
                row = self.conn.execute(
                    "SELECT cursor FROM account_rotation "
                    "WHERE domain = ? AND rotation_date = ?",
                    (domain, rotation_date),
                ).fetchone()
                done_accounts = self.conn.execute(
                    "SELECT account FROM account_success_done "
                    "WHERE domain = ? AND rotation_date = ?",
                    (domain, rotation_date),
                ).fetchall()
                return (int(row[0]) if row else 0, {str(item[0]) for item in done_accounts})
            except Exception as e:
                logger.error("❌ Lỗi đọc account rotation: %s", e)
                return 0, set()

    def save_account_cursor(self, domain: str, cursor: int, rotation_date: str | None = None):
        """Persist the next account index for the current rotation day."""
        day = rotation_date or datetime.now().strftime("%Y-%m-%d")
        with self._lock:
            try:
                self.conn.execute(
                    "INSERT INTO account_rotation(domain, rotation_date, cursor, updated_at) "
                    "VALUES (?, ?, ?, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(domain) DO UPDATE SET "
                    "rotation_date=excluded.rotation_date, cursor=excluded.cursor, "
                    "updated_at=CURRENT_TIMESTAMP",
                    (domain, day, int(cursor)),
                )
                self.conn.commit()
            except Exception as e:
                logger.error("❌ Lỗi lưu account cursor: %s", e)
                self.conn.rollback()

    def mark_account_success_done(self, domain: str, account: str, rotation_date: str):
        """Persist that an account already had a real SUCCESS today."""
        with self._lock:
            try:
                self.conn.execute(
                    "INSERT OR IGNORE INTO account_success_done(domain, account, rotation_date) "
                    "VALUES (?, ?, ?)",
                    (domain, account, rotation_date),
                )
                self.conn.commit()
            except Exception as e:
                logger.error("❌ Lỗi lưu account success-done: %s", e)
                self.conn.rollback()

    def mark_account_exhausted(self, domain: str, account: str, rotation_date: str):
        """Legacy v3.4 storage; kept for compatibility, no longer read by rotation."""
        with self._lock:
            try:
                self.conn.execute(
                    "INSERT OR IGNORE INTO account_exhausted(domain, account, rotation_date) "
                    "VALUES (?, ?, ?)",
                    (domain, account, rotation_date),
                )
                self.conn.commit()
            except Exception as e:
                logger.error("❌ Lỗi lưu account exhausted: %s", e)
                self.conn.rollback()

    def _queue_stats_locked(self, account: str, website: str, status: str, now: datetime) -> None:
        """Accumulate dashboard counters without a commit per submission."""
        account_row = self._pending_account_stats.setdefault(
            account, {"total": 0, "success": 0, "failed": 0, "last_submit": now}
        )
        website_row = self._pending_website_stats.setdefault(
            website, {"total": 0, "success": 0, "failed": 0, "last_submit": now}
        )
        for row in (account_row, website_row):
            row["total"] += 1
            row["last_submit"] = now
            if status == "SUCCESS":
                row["success"] += 1
            elif status == "FAILED":
                row["failed"] += 1
        self._pending_stats_events += 1

    def _flush_stats_locked(self) -> int:
        if not self._pending_stats_events:
            return 0
        account_rows = list(self._pending_account_stats.items())
        website_rows = list(self._pending_website_stats.items())
        events = self._pending_stats_events
        try:
            self.conn.executemany(
                """INSERT INTO account_stats
                   (account, total_submitted, total_success, total_failed, last_submit)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(account) DO UPDATE SET
                     total_submitted=account_stats.total_submitted + excluded.total_submitted,
                     total_success=account_stats.total_success + excluded.total_success,
                     total_failed=account_stats.total_failed + excluded.total_failed,
                     last_submit=excluded.last_submit""",
                [(key, row["total"], row["success"], row["failed"], row["last_submit"])
                 for key, row in account_rows],
            )
            self.conn.executemany(
                """INSERT INTO website_stats
                   (website, total_submitted, total_success, total_failed, last_submit)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(website) DO UPDATE SET
                     total_submitted=website_stats.total_submitted + excluded.total_submitted,
                     total_success=website_stats.total_success + excluded.total_success,
                     total_failed=website_stats.total_failed + excluded.total_failed,
                     last_submit=excluded.last_submit""",
                [(key, row["total"], row["success"], row["failed"], row["last_submit"])
                 for key, row in website_rows],
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        self._pending_account_stats.clear()
        self._pending_website_stats.clear()
        self._pending_stats_events = 0
        return events


    def record_submission(self, code: str, account: str, website: str,
                          status: str, result: str = None, attempt: int = 1):
        """Ghi submission - thread-safe, non-blocking với WAL"""
        with self._lock:
            try:
                now = datetime.now()
                self.conn.execute("""
                    INSERT INTO submission_log (code, account, website, status, result, attempt)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (code, account, website, status, result, attempt))

                self.conn.execute("""
                    INSERT OR REPLACE INTO code_submission
                    (code, account, website, status, result, submitted_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (code, account, website, status, result, now))

                self.conn.commit()
                self._queue_stats_locked(account, website, status, now)
                if self._pending_stats_events >= self.stats_batch_size:
                    self._flush_stats_locked()
                logger.debug(f"💾 [{account}] Code {code}: {status}")

            except sqlite3.IntegrityError as e:
                logger.warning(f"⚠️ IntegrityError không mong đợi trong record_submission: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            except Exception as e:
                logger.error(f"❌ Lỗi record submission: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass

    # DEDUP VĨNH VIỄN - 1 code chỉ xử lý 1 lần / domain.
    # Không tự động xóa used_codes trong vacuum; chỉ clear thủ công khi cần.
    def is_code_used(self, domain: str, code: str) -> bool:
        key = (domain, str(code or "").strip().upper())
        if self._used_codes_loaded:
            return key in self._used_codes_cache
        with self._lock:
            try:
                row = self.conn.execute(
                    "SELECT 1 FROM used_codes WHERE domain = ? AND code = ?",
                    key,
                ).fetchone()
                if row is not None:
                    self._used_codes_cache.add(key)
                return row is not None
            except Exception as e:
                # Fail-safe: nếu DB lỗi, bỏ qua code thay vì mạo hiểm submit trùng.
                logger.error(
                    f"❌ Lỗi check used_codes, coi như đã dùng để tránh trùng: {e}"
                )
                return True

    def unused_codes(self, domain: str, codes) -> set[str]:
        """Trả về tập mã chưa dùng cho ``domain`` ngay trên RAM (~0.005ms, không khóa SQLite)."""
        normalized = list(dict.fromkeys(
            str(code or "").strip().upper() for code in (codes or []) if str(code or "").strip()
        ))
        if not normalized:
            return set()
        if self._used_codes_loaded:
            cache = self._used_codes_cache
            return {code for code in normalized if (domain, code) not in cache}
        with self._lock:
            try:
                used: set[str] = set()
                for offset in range(0, len(normalized), 500):
                    chunk = normalized[offset : offset + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self.conn.execute(
                        f"SELECT code FROM used_codes WHERE domain = ? AND code IN ({placeholders})",
                        (domain, *chunk),
                    ).fetchall()
                    used.update(str(row[0]).upper() for row in rows)
                return {code for code in normalized if code not in used}
            except Exception as e:
                logger.error("❌ Lỗi batch check used_codes, bỏ qua toàn bộ batch để tránh submit trùng: %s", e)
                return set()

    def _dispatch_lanes(self, domain: str, code: str):
        return self.conn.execute(
            "SELECT lane, batch, account, retryable FROM code_dispatch_lanes WHERE domain=? AND code=?",
            (domain, code.upper()),
        ).fetchall()

    def dispatch_target_fast(self, domain: str, code: str, batch: str, lane: int) -> tuple[bool, str | None] | None:
        """Zero-SQLite fast check on RAM for fresh codes not yet in code_dispatch_lanes.

        Returns ``(True, None)`` immediately when no lane exists for ``(domain, code)``;
        returns ``None`` when the code has an existing lane and must be checked in SQLite.
        """
        if (domain, code.upper()) not in self._dispatch_known_codes:
            return True, None
        return None

    def dispatch_target(self, domain: str, code: str, batch: str, lane: int) -> tuple[bool, str | None]:
        """Return the one pinned account for a safe retry of this site and code."""
        key = (domain, code.upper())
        with self._lock:
            if key not in self._dispatch_known_codes:
                return True, None
            rows = self._dispatch_lanes(domain, code)
            if not rows:
                self._dispatch_known_codes.discard(key)
                return True, None
            if len(rows) != 1 or rows[0]["batch"] != batch or rows[0]["lane"] != lane:
                return False, None
            return bool(rows[0]["retryable"]), rows[0]["account"]

    def reserve_dispatch(self, domain: str, code: str, batch: str, lane: int, account: str) -> bool:
        """Atomically claim a lane before interacting with a browser."""
        code = code.upper()
        key = (domain, code)
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            rows = self._dispatch_lanes(domain, code)
            if rows and (len(rows) != 1 or rows[0]["batch"] != batch or rows[0]["lane"] != lane):
                self._dispatch_known_codes.add(key)
                return False
            if not rows and self.conn.execute(
                "SELECT 1 FROM used_codes WHERE domain=? AND code=?", (domain, code)
            ).fetchone():
                return False
            if rows:
                ok = self.conn.execute(
                    """UPDATE code_dispatch_lanes SET retryable=0
                    WHERE domain=? AND code=? AND lane=? AND account=? AND retryable=1""",
                    (domain, code, lane, account),
                ).rowcount == 1
                self._dispatch_known_codes.add(key)
                return ok
            ok = self.conn.execute(
                """INSERT OR IGNORE INTO code_dispatch_lanes (domain, code, lane, batch, account)
                VALUES (?, ?, ?, ?, ?)""",
                (domain, code, lane, batch, account),
            ).rowcount == 1
            if ok:
                self._dispatch_known_codes.add(key)
            return ok

    def release_dispatch_unpinned(self, domain: str, code: str, batch: str, lane: int, account: str) -> None:
        """Remove a lane when an account has no usable tab so another account can take the code."""
        code_up = code.upper()
        key = (domain, code_up)
        with self._lock, self.conn:
            self.conn.execute(
                "DELETE FROM code_dispatch_lanes WHERE domain=? AND code=? AND batch=? AND lane=? AND account=?",
                (domain, code_up, batch, lane, account),
            )
            if not self._dispatch_lanes(domain, code_up):
                self._dispatch_known_codes.discard(key)

    def allow_dispatch_retry(self, domain: str, code: str, batch: str, lane: int, account: str) -> None:
        """Reopen a known retryable result without unpinning its account."""
        with self._lock, self.conn:
            self.conn.execute(
                """UPDATE code_dispatch_lanes SET retryable=1
                WHERE domain=? AND code=? AND batch=? AND lane=? AND account=?""",
                (domain, code.upper(), batch, lane, account),
            )

    def mark_code_used(self, domain: str, code: str) -> bool:
        """True = vua mark thanh cong (code moi). False = code da dung truoc do."""
        cu = str(code or "").strip().upper()
        if not cu:
            return False
        key = (domain, cu)
        self._used_codes_cache.add(key)
        with self._lock:
            try:
                self.conn.execute(
                    "INSERT INTO used_codes (domain, code) VALUES (?, ?)",
                    key,
                )
                self.conn.commit()
                return True
            except sqlite3.IntegrityError:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False
            except Exception as e:
                logger.error(f"❌ Lỗi mark_code_used: {e}")
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                return False

    # ✅ Clear dedup vĩnh viễn cho 1 domain (fix code bị dính) — công cụ bảo
    # trì thủ công, gọi tay khi cần (không nằm trong luồng tự động của bot),
    # ví dụ: get_database().clear_domain_dedup("qq88.com") từ 1 script riêng.

    def vacuum(self):
        """Dọn log cũ và chạy VACUUM thật; giữ used_codes để dedup vĩnh viễn."""
        try:
            with self._lock:
                self._flush_stats_locked()
                self.conn.execute(
                    "DELETE FROM submission_log WHERE submitted_at < datetime('now', '-30 days')"
                )
                self.conn.execute(
                    "DELETE FROM account_success_done WHERE marked_at < datetime('now', '-30 days')"
                )
                self.conn.execute(
                    "DELETE FROM account_exhausted WHERE marked_at < datetime('now', '-30 days')"
                )
                self.conn.commit()
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.execute("VACUUM")
                # In WAL mode, checkpoint again so the compacted image reaches the .db file.
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            logger.info("✅ Database vacuum + cleanup cũ xong")
        except Exception as e:
            logger.warning(f"⚠️ DB vacuum error: {e}")

    def close(self):
        with self._lock:
            flush_error = None
            try:
                self._flush_stats_locked()
            except Exception as e:
                flush_error = e
                logger.error(f"❌ Lỗi flush batch khi đóng database: {e}")
            finally:
                try:
                    self.conn.close()
                    logger.info("✅ Database đã đóng")
                except Exception as e:
                    logger.error(f"❌ Lỗi close database: {e}")
            if flush_error is not None:
                # Không làm crash luồng shutdown; critical submission data đã
                # commit trước khi stats được xếp hàng. Batch dashboard sẽ mất
                # nếu flush thất bại, nhưng lỗi đã được ghi log rõ ràng.
                return False
            return True


_db_instance = None

def init_database(db_path: str = "data/code_history.db") -> CodeDatabase:
    global _db_instance
    if _db_instance is None:
        _db_instance = CodeDatabase(db_path)
    elif Path(_db_instance.db_path).expanduser().resolve() != Path(db_path).expanduser().resolve():
        raise RuntimeError(
            "Database singleton đã được khởi tạo với path khác: "
            f"{_db_instance.db_path!r} != {db_path!r}"
        )
    return _db_instance

