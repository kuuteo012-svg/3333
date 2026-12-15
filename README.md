# AutoBot Full-Parity v4.3

Mục tiêu của bản này là **không mất chức năng nào của AutoBot Runtime Clean v3.7**, đồng thời ghép các rule mới đã chốt ở v4.2.

## Nền runtime

Bản này lấy trực tiếp v3.7 làm nền. Toàn bộ 24 file runtime của v3.7 vẫn có mặt: browser adapter/engine/site profiles, validator, config, dashboard, database, durable inbox, features, freshness, OCR, logging, main, media manager/helpers, monitoring, queue manager, requirements, run/setup, submission outcomes, Telegram ingest và timing.

Các khối v3.7 vẫn giữ gồm: Telethon push + poll fallback/checkpoint, Durable Inbox + work-item retry/recovery, bounded retries, queue management, graceful shutdown, code history/daily summary, dashboard/statistics, browser existing-only qua Edge CDP, TabPool/account binding, site-specific selectors/result classifier, screenshot/debug evidence, monitoring/health/performance, media download/OCR cache/video-frame extraction, RAM Edge compaction, rate limiting, stale-code guard, reconnect/recovery và per-site logging.

## Rule mới ghép từ v4.2

- **Source-aware dispatch**: chỉ Telegram `spoiler` mới được fanout một code sang nhiều account. `plain text`, marker/link và OCR chỉ lấy code hợp lệ đầu tiên của một tin/đợt và chỉ submit một account.
- Khi đã có spoiler hợp lệ, không merge thêm plain/link/OCR vào cùng batch.
- QQ88 vẫn spoiler-only.
- QQ88 2 tab có **sync barrier**: cả hai tab phải fill xong cùng code và nút submit đều READY trước khi tab nào được click. Hai click được phát song song; log có `click_skew`.
- QQ88/HI88 vẫn giữ manual CAPTCHA/reCAPTCHA flow của v3.7: bot không giải CAPTCHA, giữ tab, chờ người dùng hoàn tất, sau đó bấm nút `Xác thực` bình thường và đọc outcome.
- Chỉ `SUCCESS` thật mới làm account nghỉ trong ngày. `ACCOUNT_LIMIT/đạt giới hạn` không khóa account.
- MM88 vẫn giữ 4 account / 3 slot round-robin của v3.7.
- Metadata `source_kind`, `fanout`, `sync_expected` được lưu trong Durable Inbox work-item để crash/restart không đổi cách dispatch.

## Cấu hình mới

```env
QQ88_PARALLEL_SLOTS=2
QQ88_SYNC_BARRIER=true
QQ88_SYNC_BARRIER_TIMEOUT_SECONDS=5.0
SOURCE_AWARE_DISPATCH=true
```

## Kiểm tra

Chạy:

```bat
python self_check.py
```

Phải thấy:

```text
SELF_CHECK_OK: v3.7 feature files retained + v4.2 behavior merged
```

Startup build marker:

```text
[Build] 2026-10-09-full-parity-v4.3
```

## v4.4 (trên nền v4.3)

- QQ88 sync barrier: nếu một tab thoát sớm (không lấy được tab, lỗi điền form, nút submit chưa READY) thì cả cặp bị hủy NGAY, tab còn lại không phải chờ hết `QQ88_SYNC_BARRIER_TIMEOUT_SECONDS`.
- Cặp bị hủy trước submit không còn là `INFRA_FAILURE`: trả `SYNC_ABORTED` và đi nhánh defer/retry (chưa gửi request nào nên code không bị mất). Lượt retry tạo barrier mới, không dính trạng thái hủy cũ.

## v4.5

- "Bạn không đủ điều kiện sử dụng mã code này" (RR88...) giờ được phân loại ACCOUNT_LIMIT thay vì AMBIGUOUS/UNKNOWN: không retry vô ích, không đánh dấu code sai cho account khác, không khóa account.

## v4.6 - tab luôn thức + nhảy tab (tab_awake.py)

Vấn đề: tab đứng ở nền (tab khác trong cùng cửa sổ, cửa sổ bị che/chia nhỏ) vẫn nhập
được mã, nhưng Turnstile/Cloudflare chạy trong iframe cross-origin chỉ chạy khi tab
thật sự visible -> bot phải chờ (XX88: `TOKEN_NOT_READY`, RR88: `PENDING_VERIFICATION`).

- **Tab luôn thức** (`TAB_KEEPALIVE_ENABLED`): mỗi `TAB_KEEPALIVE_INTERVAL_SECONDS` giây, mọi
  tab rảnh trong TabPool được bỏ trạng thái frozen (`Page.setWebLifecycleState`), bật focus
  emulation, giữ một Web Lock (mode `shared`) và ping. Tab không phản hồi (Edge sleeping tab/
  discard) được kích hoạt lại. Không đổi tab đang hiển thị, không nhấp nháy, không đụng `last_used`.
- **Nhảy tab** (`TAB_HOP_ENABLED`): khi chờ token mà chưa có, bot chọn tab đó TRONG Edge
  (`Page.bringToFront`, không `SetForegroundWindow`) rồi chờ widget của chính trang tự xong.
  Tab đã có token thì không nhảy. Mỗi cửa sổ có một lease FIFO: hai tab cùng cửa sổ lần lượt
  mỗi tab một lượt `TAB_HOP_DWELL_SECONDS`; khác cửa sổ chạy song song. Áp dụng cho XX88
  (chờ token) và RR88 (`TAB_HOP_RR88_BUDGET_SECONDS`). QQ88/HI88 giữ nguyên luồng xác minh thủ công.
- **Prewarm khi có tin** (`TAB_PREWARM_ON_MESSAGE`): tin Telegram vừa về là các tab của domain
  được đánh thức và lấy sẵn token song song với bước tách mã/OCR/dedup; lượt submit thật giành
  tab thì prewarm dừng ngay. KJC prewarm toàn bộ domain broadcast.
- `run.bat`: thêm `--disable-ipc-flooding-protection` và `IntensiveWakeUpThrottling` vào
  `--disable-features`. Cần đóng Edge của bot rồi chạy lại để Edge nhận cờ mới.
- Thủ công một lần: trong profile bot (`edge://settings/system`) tắt "Save resources with
  sleeping tabs" và "Efficiency mode".

Bot không giải và không bypass captcha: chỉ làm cho tab visible để widget của chính trang tự chạy.
Tắt từng phần: `TAB_KEEPALIVE_ENABLED=false`, `TAB_HOP_ENABLED=false`, `TAB_PREWARM_ON_MESSAGE=false`.
Kiểm tra: `python -m unittest test_tab_awake` và theo dõi log `[TabAwake]`.
