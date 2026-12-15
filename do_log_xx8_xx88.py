#!/usr/bin/env python3
"""Đo lại timeout xx88 và tỷ lệ bị chặn "thao tác liên tục" của XX8 từ bot_activity.log.

Cách chạy:
    python do_log_xx8_xx88.py logs\\bot_activity.log
    python do_log_xx8_xx88.py logs\\bot_activity.log --split "15/12/2026 15:00"   # so sánh trước / sau mốc đổi cấu hình
    python do_log_xx8_xx88.py logs\\archive\\*.gz logs\\bot_activity_prev.log logs\\bot_activity.log --split "15/12/2026 15:00"
    python do_log_xx8_xx88.py a.log b.log --all                                    # nhiều file, mọi domain Hybrid

Chỉ đọc log, không ghi gì. Định dạng thời gian: DD/MM/YYYY HH:MM[:SS].
"""
from __future__ import annotations

import argparse
import glob
import gzip
import re
import sys
from collections import defaultdict
from datetime import datetime

TS_RE = re.compile(r"^\[(\d\d/\d\d/\d{4} \d\d:\d\d:\d\d)\]")
SHOT_RE = re.compile(
    r"\[HybridV5\|([^|]+)\|([^|]+)\|([^\]]+)\] (\S+) → HTTP (\d{3}) "
    r"\((\d+)ms \| wait=(\d+)ms[^)]*\) \| (.*)"
)
TIMEOUT_RE = re.compile(r"\[HybridV5\|([^|]+)\|([^|]+)\|([^\]]+)\] HTTP lỗi \((\w+): [^)]*\) cho (\S+)")
AMBIG_RE = re.compile(r"\[AmbiguousSubmit\|([^|]+)\|([^\]]+)\] (\S+)")
RATE_STOP_RE = re.compile(r"\[RateLimit\] (\S+): dừng retry tự động của item")
WIN_RE = re.compile(r"chúc mừng|thành công|success", re.IGNORECASE)

DEFAULT_DOMAINS = ("xx88code.com", "getcodexx8bonus.pages.dev")
THROTTLE_MARKERS = ("không thao tác liên tục", "too many requests")
FMT = "%d/%m/%Y %H:%M:%S"


def parse_when(text: str) -> datetime:
    text = text.strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise argparse.ArgumentTypeError(
        f"Không hiểu thời gian {text!r}. Hãy gõ ngày giờ thật theo dạng ngày/tháng/năm giờ:phút, "
        'ví dụ: --split "15/12/2026 14:30"'
    )


def expand(patterns: list[str]) -> list[str]:
    """Mở rộng ký tự * và ? (cmd của Windows không tự làm việc này) và báo lỗi rõ khi sai đường dẫn."""
    out: list[str] = []
    for pattern in patterns:
        hits = sorted(glob.glob(pattern))
        if not hits:
            raise SystemExit(
                f"Không tìm thấy file: {pattern}\n"
                "Log của bot thường nằm ở logs\\bot_activity.log, bản cũ ở logs\\bot_activity_prev.log "
                "và logs\\archive\\*.log.gz"
            )
        out.extend(hits)
    return out


def open_log(path: str):
    if path.lower().endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def load(paths: list[str]) -> dict:
    """Đọc log (.log hoặc .gz), bỏ dòng trùng khi gộp nhiều file chồng nhau, gom sự kiện theo loại."""
    seen: set[tuple[str, str]] = set()
    data = {"shots": [], "timeouts": [], "ambiguous": [], "rate_stops": []}
    for path in expand(paths):
        with open_log(path) as fh:
            for raw in fh:
                m = TS_RE.match(raw)
                if not m:
                    continue
                line = raw.rstrip("\r\n")
                key = (m.group(1), line[len(m.group(0)):])
                if key in seen:
                    continue
                seen.add(key)
                when = datetime.strptime(m.group(1), FMT)
                if (s := SHOT_RE.search(line)):
                    msg = s.group(8)
                    data["shots"].append({
                        "t": when, "domain": s.group(1), "user": s.group(2), "code": s.group(4),
                        "http": int(s.group(5)), "ms": int(s.group(6)), "wait": int(s.group(7)),
                        "msg": msg,
                        "throttled": s.group(5) == "429" or any(k in msg.lower() for k in THROTTLE_MARKERS),
                        "win": bool(WIN_RE.search(msg)) and s.group(5).startswith("2"),
                    })
                elif (t := TIMEOUT_RE.search(line)):
                    data["timeouts"].append({"t": when, "domain": t.group(1), "user": t.group(2), "code": t.group(5)})
                elif (a := AMBIG_RE.search(line)):
                    data["ambiguous"].append({"t": when, "domain": a.group(1), "user": a.group(2), "code": a.group(3)})
                elif (r := RATE_STOP_RE.search(line)):
                    data["rate_stops"].append({"t": when, "domain": r.group(1)})
    return data


def in_window(rows: list[dict], lo: datetime | None, hi: datetime | None) -> list[dict]:
    return [r for r in rows if (lo is None or r["t"] >= lo) and (hi is None or r["t"] < hi)]


def pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:5.1f}%" if whole else "    - "


def quantile(values: list[int], q: float) -> int:
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * q))]


def bursts(rows: list[dict], gap_seconds: float = 60.0) -> list[list[dict]]:
    out: list[list[dict]] = []
    for row in sorted(rows, key=lambda r: r["t"]):
        if out and (row["t"] - out[-1][-1]["t"]).total_seconds() <= gap_seconds:
            out[-1].append(row)
        else:
            out.append([row])
    return out


def report(data: dict, lo: datetime | None, hi: datetime | None, domains: list[str] | None, title: str) -> None:
    shots = in_window(data["shots"], lo, hi)
    touts = in_window(data["timeouts"], lo, hi)
    ambig = in_window(data["ambiguous"], lo, hi)
    stops = in_window(data["rate_stops"], lo, hi)
    times = [r["t"] for r in shots + touts]
    print("=" * 78)
    print(title)
    if times:
        print(f"Khoảng log: {min(times):{FMT}} -> {max(times):{FMT}}")
    else:
        print("Không có dòng HybridV5 nào trong khoảng này.")
        print("=" * 78)
        return

    names = domains or sorted({r["domain"] for r in shots + touts})
    print(f"\n{'domain':28}{'phản hồi':>9}{'timeout':>9}{'timeout%':>10}{'p50ms':>7}{'p90ms':>7}"
          f"{'bị chặn':>9}{'chặn%':>8}{'thắng':>7}")
    for name in names:
        s = [r for r in shots if r["domain"] == name]
        t = [r for r in touts if r["domain"] == name]
        lat = [r["ms"] for r in s]
        thr = sum(r["throttled"] for r in s)
        print(f"{name:28}{len(s):>9}{len(t):>9}{pct(len(t), len(s) + len(t)):>10}"
              f"{quantile(lat, .5):>7}{quantile(lat, .9):>7}{thr:>9}{pct(thr, len(s)):>8}"
              f"{sum(r['win'] for r in s):>7}")

    print("\nCờ [AmbiguousSubmit] (cần soi tay trên tài khoản):", len(ambig))
    for r in ambig:
        print(f"  {r['t']:{FMT}}  {r['domain']:26} {r['user']:14} {r['code']}")

    print("\nCode bị dừng retry vì 429/chặn tốc độ (-> REVIEW_REQUIRED), theo domain:")
    counts: dict[str, int] = defaultdict(int)
    for r in stops:
        counts[r["domain"]] += 1
    if counts:
        for name, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"  {name:28}{n:>4}")
    else:
        print("  (không có)")

    for name in names:
        s = [r for r in shots if r["domain"] == name and r["throttled"] is not None]
        if name != "getcodexx8bonus.pages.dev" or not s:
            continue
        print(f"\n{name}: từng đợt bắn (gom khi cách nhau <= 60s)")
        print(f"  {'bắt đầu':20}{'số lượt':>8}{'bị chặn':>9}{'qua':>6}{'thắng':>7}")
        for b in bursts(s):
            thr = sum(r["throttled"] for r in b)
            print(f"  {b[0]['t']:{FMT}}{len(b):>8}{thr:>9}{len(b) - thr:>6}{sum(r['win'] for r in b):>7}")
    print("=" * 78)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("logs", nargs="+", help="một hoặc nhiều file bot_activity.log")
    ap.add_argument("--since", type=parse_when, help="chỉ tính từ mốc này")
    ap.add_argument("--until", type=parse_when, help="chỉ tính trước mốc này")
    ap.add_argument("--split", type=parse_when, help="in 2 báo cáo: trước và sau mốc này (đo hiệu quả đổi cấu hình)")
    ap.add_argument("--all", action="store_true", help="in mọi domain Hybrid thay vì chỉ xx88 và XX8")
    args = ap.parse_args()

    data = load(args.logs)
    domains = None if args.all else list(DEFAULT_DOMAINS)
    if args.split:
        report(data, args.since, args.split, domains, f"TRƯỚC mốc {args.split:{FMT}}")
        report(data, args.split, args.until, domains, f"SAU mốc {args.split:{FMT}}")
    else:
        report(data, args.since, args.until, domains, "BÁO CÁO")
    return 0


if __name__ == "__main__":
    sys.exit(main())