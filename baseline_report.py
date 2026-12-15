"""Báo cáo baseline từ log `[METRIC] submit` (Giai đoạn 1 & 4 của kỹ năng tối ưu).

Chỉ ĐỌC log, không sửa gì. Dùng để so trước/sau khi đổi cấu hình:

    python baseline_report.py                      # mọi log trong ./logs
    python baseline_report.py --date 09/12/2026    # một ngày
    python baseline_report.py --domain e39code.com # một domain
    python baseline_report.py --logs D:\\bot\\logs

Cột chính:
  total_submit_ms   thời gian bản thân lượt nộp
  api_ms            thời gian gọi API (DirectAPI)
  429               số lượt bị Too Many Requests / tỷ lệ
  queue_wait_ms     thời gian chờ slot domain + token bucket + slot toàn cục TRƯỚC khi nộp
                    (chỉ có ở log ghi từ bản v4.7.7 trở đi)
  code_age_ms       tuổi mã tính từ lúc đăng tới lúc bắt đầu nộp (chỉ v4.7.7+)
"""
from __future__ import annotations

import argparse
import ast
import collections
import glob
import gzip
import os
import re
import sys

# PATCH_MARKER_2026-12-14-telethon-dc-diag-metric
# Log thật có các dạng:
#   [09/12/2026 19:35:05] [INFO] [METRIC] submit ...
#   [05/12/2026 23:53:41] [INFO    ] [XX88] [METRIC] submit ...
# Regex cũ chỉ khớp dạng đầu với level không đệm khoảng trắng nên báo 0 dòng.
LINE_RE = re.compile(
    r"\[(\d\d/\d\d/\d{4}) (\d\d:\d\d):\d\d\].*?\[METRIC\] submit "
    r"domain=(\S+) account=(\S+) code=(\S+) latency=(\{.*\})\s*$"
)


def percentile(sorted_vals: list[float], pct: float) -> float:
    """Nội suy tuyến tính; danh sách rỗng -> nan."""
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * pct / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def stats(values: list[float]) -> str:
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return "—"
    return f"median {percentile(vals, 50):,.0f} | p90 {percentile(vals, 90):,.0f} | max {vals[-1]:,.0f}  (n={len(vals)})"


def open_text(path: str):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, "r", encoding="utf-8", errors="replace")


def read_rows(paths: list[str], date: str | None, domain: str | None):
    seen = set()
    for path in paths:
        try:
            with open_text(path) as fh:
                for line in fh:
                    m = LINE_RE.search(line.replace("\r", ""))
                    if not m:
                        continue
                    day, hhmm, dom, acc, code, raw = m.groups()
                    if date and day != date:
                        continue
                    if domain and dom != domain:
                        continue
                    try:
                        lat = ast.literal_eval(raw)
                    except (ValueError, SyntaxError):
                        continue
                    if not isinstance(lat, dict):
                        continue
                    # bot_activity.log và bot_activity_prev.log có thể chồng lấn khi xoay vòng.
                    key = (day, hhmm, dom, acc, code, raw)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield day, hhmm, dom, acc, code, lat
        except OSError as exc:
            print(f"[cảnh báo] không đọc được {path}: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--logs", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"))
    ap.add_argument("--date", help="dd/mm/yyyy")
    ap.add_argument("--domain", help="ví dụ e39code.com")
    ap.add_argument("--top-minutes", type=int, default=3, help="số phút dồn nhiều lượt nhất cần liệt kê")
    args = ap.parse_args(argv)

    # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric: gồm cả log nén theo
    # ngày và thư mục archive; trước đây baseline bỏ sót phần lớn lịch sử.
    patterns = (
        os.path.join(args.logs, "bot_activity*.log*"),
        os.path.join(args.logs, "archive", "bot_activity*.log*"),
    )
    paths = sorted({path for pattern in patterns for path in glob.glob(pattern)})
    if not paths:
        print(f"Không thấy bot_activity*.log trong {args.logs}")
        return 1

    by_dom: dict[str, list[dict]] = collections.defaultdict(list)
    per_minute: dict[str, dict[str, list[int]]] = collections.defaultdict(lambda: collections.defaultdict(list))
    total = 0
    for day, hhmm, dom, _acc, _code, lat in read_rows(paths, args.date, args.domain):
        by_dom[dom].append(lat)
        per_minute[dom][f"{day} {hhmm}"].append(1 if lat.get("api_status") == 429 else 0)
        total += 1

    scope = " | ".join(x for x in (args.date, args.domain) if x) or "toàn bộ log"
    print(f"BASELINE [{scope}] — {total} dòng [METRIC] submit từ {len(paths)} tệp\n")
    if not total:
        print("Không có dòng nào khớp bộ lọc.")
        return 0

    for dom in sorted(by_dom, key=lambda d: -len(by_dom[d])):
        rows = by_dom[dom]
        n429 = sum(1 for r in rows if r.get("api_status") == 429)
        with_api = sum(1 for r in rows if r.get("api_status") is not None)
        print(f"■ {dom}  ({len(rows)} lượt, {with_api} có gọi API)")
        print(f"  total_submit_ms : {stats([r.get('total_submit_ms') for r in rows])}")
        print(f"  api_ms          : {stats([r.get('api_ms') for r in rows])}")
        rate = f"{100.0 * n429 / with_api:.0f}%" if with_api else "n/a"
        print(f"  429             : {n429}/{with_api} lượt gọi API ({rate})")
        qw = [r.get("submit_gate_wait_ms", r.get("queue_wait_ms")) for r in rows
              if "submit_gate_wait_ms" in r or "queue_wait_ms" in r]
        if qw:
            print(f"  queue_wait_ms   : {stats(qw)}")
            for part in ("slot_wait_ms", "rate_wait_ms", "global_slot_wait_ms"):
                print(f"    └ {part:<20}: {stats([r.get(part) for r in rows if part in r])}")
            print(f"  code_age_ms     : {stats([r.get('code_age_ms') for r in rows])}")
        else:
            print("  queue_wait_ms   : chưa có số liệu (log trước v4.7.7)")
        if n429:
            hot = sorted(per_minute[dom].items(), key=lambda kv: -sum(kv[1]))[: args.top_minutes]
            for minute, flags in hot:
                if sum(flags):
                    print(f"  phút dồn 429    : {minute} → {len(flags)} lượt, {sum(flags)} bị 429")
        print()

    print("Gợi ý đọc: nếu rate_wait_ms chiếm phần lớn queue_wait_ms ở e39 thì bộ giới hạn đang chặn")
    print("mã đến dồn; nếu 429 vẫn cao thì giảm E39_REQUESTS_PER_MINUTE, nếu 429 ~0 mà code_age_ms")
    print("lớn thì có thể nới dần (đổi một thông số mỗi lần rồi đo lại).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
