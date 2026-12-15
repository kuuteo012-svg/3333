#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phân tích log bot theo độ trễ và nhóm lỗi.

Chỉ đọc:
- logs/bot_activity.log
- logs/code_history/code_history_*.jsonl

Không đọc .env, không in tài khoản, mã, token, cookie, IP hoặc channel ID.
Dùng:
  python phan_tich_log_bot.py duong_dan_zip_hoac_thu_muc_bot
  python phan_tich_log_bot.py duong_dan_zip --out bao_cao.md
  python phan_tich_log_bot.py C:\\Tool --since "2026-12-13 21:59:00" --out bao_cao_sau_restart.md
"""

import argparse
import collections
import json
import re
import sys
import zipfile
from pathlib import Path


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    index = min(len(values) - 1, int(len(values) * p))
    return values[index]


def number(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        return float(match.group()) if match else None
    return None


def stat_line(label, values):
    values = [v for v in values if v is not None]
    if not values:
        return f"- {label}: không có dữ liệu"
    return (
        f"- {label}: n={len(values)}, trung vị={percentile(values, 0.50):.2f}s, "
        f"p90={percentile(values, 0.90):.2f}s, p95={percentile(values, 0.95):.2f}s, "
        f"max={max(values):.2f}s"
    )


def grouped_stats(rows, group_key, value_key, min_count=1):
    groups = collections.defaultdict(list)
    for row in rows:
        value = number(row.get(value_key))
        if value is not None:
            groups[str(row.get(group_key) or "(empty)")].append(value)

    lines = []
    for group, values in sorted(groups.items(), key=lambda item: -len(item[1])):
        if len(values) >= min_count:
            lines.append(
                f"- {group}: n={len(values)}, trung vị={percentile(values, 0.50):.2f}s, "
                f"p90={percentile(values, 0.90):.2f}s, max={max(values):.2f}s"
            )
    return lines or ["- Không đủ dữ liệu"]


def read_inputs(path):
    path = Path(path)
    log_text = ""
    history_text = ""
    history_name = ""

    if path.is_file() and path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if "logs/bot_activity.log" in names:
                log_text = archive.read("logs/bot_activity.log").decode("utf-8", "replace")
            history_names = sorted(
                name for name in names
                if re.fullmatch(r"logs/code_history/code_history_\d{4}-\d{2}-\d{2}\.jsonl", name)
            )
            if history_names:
                history_name = ", ".join(history_names)
                history_text = "\n".join(
                    archive.read(name).decode("utf-8", "replace")
                    for name in history_names
                )
    elif path.is_dir():
        log_path = path / "logs" / "bot_activity.log"
        if log_path.exists():
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
        history_files = sorted((path / "logs" / "code_history").glob("code_history_*.jsonl"))
        if history_files:
            history_name = ", ".join(str(file) for file in history_files)
            history_text = "\n".join(
                file.read_text(encoding="utf-8", errors="replace")
                for file in history_files
            )
    else:
        raise SystemExit(f"Không tìm thấy zip hoặc thư mục bot: {path}")

    return log_text, history_text, history_name


def message_category(message):
    text = (message or "").lower()
    if not text:
        return None
    if any(x in text for x in ("hết hạn", "het han", "expired", "đã được sử dụng", "da duoc su dung", "used up", "hết lượt", "het luot")):
        return "expired_or_used"
    if any(x in text for x in ("không hợp lệ", "khong hop le", "invalid")):
        return "invalid_code"
    if "captcha" in text or "turnstile" in text:
        return "captcha_turnstile"
    if any(x in text for x in ("rate", "too many", "429", "quá nhanh", "qua nhanh", "delay")):
        return "rate_or_delay"
    if any(x in text for x in ("timeout", "timed out", "connection", "network", "econn", "ssl", "proxy")):
        return "network_timeout_proxy"
    if any(x in text for x in ("no tab", "không có tab", "khong co tab", "account_no_tab")):
        return "no_tab"
    if any(x in text for x in ("limit", "giới hạn", "gioi han", "quota")):
        return "limit_quota"
    return "other"


def filter_log_since(log_text, since):
    if not since:
        return log_text
    kept = []
    keep_continuation = False
    for line in log_text.splitlines():
        match = re.match(r"\[(\d{2})/(\d{2})/(\d{4}) (\d{2}:\d{2}:\d{2})\]", line)
        if match:
            stamp = f"{match.group(3)}-{match.group(2)}-{match.group(1)} {match.group(4)}"
            keep_continuation = stamp >= since
        if keep_continuation:
            kept.append(line)
    return "\n".join(kept)


def build_report(log_text, history_text, history_name, since=None):
    rows = []
    for line in history_text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if since and str(row.get("time", "")) < since:
            continue
        rows.append(row)
    log_text = filter_log_since(log_text, since)

    detected = [r for r in rows if r.get("event_type") == "DETECTED"]
    results = [r for r in rows if r.get("event_type") == "RESULT"]
    attempts = [r for r in rows if r.get("event_type") == "SUBMIT_ATTEMPT"]

    lines = []
    lines.append("# Báo cáo độ trễ và lỗi bot")
    lines.append("")
    lines.append(f"- Code history: `{history_name or 'không tìm thấy'}`")
    if since:
        lines.append(f"- Chỉ tính từ: {since}")
    lines.append(f"- Tổng sự kiện: {len(rows)}")
    if rows:
        lines.append(f"- Khoảng thời gian: {min(r.get('time', '') for r in rows)} đến {max(r.get('time', '') for r in rows)}")
    lines.append("")

    # Một tin có thể chứa nhiều mã; các mã đó dùng chung telegram_delay.
    # Gộp theo thời điểm DETECTED + site + source + delay để tránh một tin
    # nhiều mã làm lệch trung vị như thể đó là nhiều tin độc lập.
    detected_batches = {}
    for row in detected:
        key = (
            row.get("time"),
            row.get("site"),
            row.get("source"),
            row.get("telegram_delay"),
        )
        detected_batches[key] = row
    detected_batch_rows = list(detected_batches.values())

    lines.append("## Độ trễ tổng")
    lines.append(stat_line("telegram_delay theo mã", [number(r.get("telegram_delay")) for r in detected]))
    lines.append(stat_line("telegram_delay theo đợt tin (ước lượng)", [number(r.get("telegram_delay")) for r in detected_batch_rows]))
    lines.append(stat_line("submit_elapsed", [number(r.get("submit_elapsed")) for r in results]))
    lines.append("")

    lines.append("## telegram_delay theo source")
    lines.extend(grouped_stats(detected, "source", "telegram_delay"))
    lines.append("")
    lines.append("## telegram_delay theo site")
    lines.extend(grouped_stats(detected, "site", "telegram_delay"))
    lines.append("")
    lines.append("## telegram_delay theo đợt tin và site (ước lượng)")
    lines.extend(grouped_stats(detected_batch_rows, "site", "telegram_delay"))
    lines.append("")
    lines.append("## submit_elapsed theo site")
    lines.extend(grouped_stats(results, "site", "submit_elapsed"))
    lines.append("")

    lines.append("## Sự kiện theo type")
    for event_type, count in collections.Counter(r.get("event_type") for r in rows).most_common():
        lines.append(f"- {event_type}: {count}")
    lines.append("")

    lines.append("## Trạng thái result")
    for status, count in collections.Counter(r.get("status") for r in results).most_common():
        lines.append(f"- {status}: {count}")
    lines.append("")

    lines.append("## Trạng thái submit attempt")
    for status, count in collections.Counter(r.get("status") for r in attempts).most_common():
        lines.append(f"- {status}: {count}")
    lines.append("")

    categories = collections.Counter(
        category for category in (message_category(r.get("message")) for r in rows) if category
    )
    lines.append("## Nhóm message")
    for category, count in categories.most_common():
        lines.append(f"- {category}: {count}")
    lines.append("")

    log_lines = log_text.splitlines()
    keyword_patterns = {
        "CDP disconnect": ("mất kết nối cdp", "econnrefused 127.0.0.1:9224"),
        "CMD close": ("cmd-close", "ctrl_close_event"),
        "Timeout": ("timeout", "timed out"),
        "Rate limited": ("rate_limited", "rate limit", "429"),
        "Token not ready": ("token_not_ready", "kho token rỗng"),
        "Account no tab": ("account_no_tab",),
    }
    lines.append("## Dấu hiệu ổn định trong bot_activity.log")
    lines.append(f"- Tổng dòng log: {len(log_lines)}")
    lower_log = [line.lower() for line in log_lines]
    for label, terms in keyword_patterns.items():
        count = sum(1 for line in lower_log if any(term in line for term in terms))
        lines.append(f"- {label}: {count} dòng")

    rx_totals = collections.Counter()
    rx_intervals = []
    rx_age_weighted = 0.0
    rx_age_count = 0
    rx_pattern = re.compile(
        r"\[Rx-Stat\].*poll ok=(\d+) timeout=(\d+) lỗi=(\d+) flood=(\d+) nhịp=([\d.]+)s.*"
        r"push_seen=(\d+) push_accepted=(\d+) poll_accepted=(\d+).*channel_diff=(\d+).*"
        r"tuổi lúc thấy TB=([\d.]+)s"
    )
    for line in log_lines:
        match = rx_pattern.search(line)
        if not match:
            continue
        poll_ok, timeout, error, flood, interval, push_seen, push_accepted, poll_accepted, channel_diff, age_avg = match.groups()
        rx_totals.update({
            "poll_ok": int(poll_ok),
            "poll_timeout": int(timeout),
            "poll_error": int(error),
            "flood": int(flood),
            "push_seen": int(push_seen),
            "push_accepted": int(push_accepted),
            "poll_accepted": int(poll_accepted),
            "channel_diff": int(channel_diff),
        })
        rx_intervals.append(float(interval))
        accepted = int(push_accepted) + int(poll_accepted) + int(channel_diff)
        if accepted:
            rx_age_weighted += float(age_avg) * accepted
            rx_age_count += accepted
    if rx_intervals:
        lines.append(
            "- Rx-Stat tổng: "
            f"poll_ok={rx_totals['poll_ok']}, timeout={rx_totals['poll_timeout']}, "
            f"error={rx_totals['poll_error']}, flood={rx_totals['flood']}, "
            f"push_seen={rx_totals['push_seen']}, push_accepted={rx_totals['push_accepted']}, "
            f"poll_accepted={rx_totals['poll_accepted']}, channel_diff={rx_totals['channel_diff']}"
        )
        lines.append(
            f"- Rx-Stat nhịp poll: cuối={rx_intervals[-1]:.1f}s, "
            f"max={max(rx_intervals):.1f}s"
        )
        if rx_age_count:
            lines.append(f"- Rx-Stat tuổi tin lúc thấy trung bình có trọng số: {rx_age_weighted / rx_age_count:.2f}s")

    accepted_rows = []
    accepted_pattern = re.compile(
        r"\[Telegram accepted\].*name=(.*?) message_id=.*?source=(\S+) edited=(\S+) "
        r"age=([\d.]+)s ingress_to_durable_ms=([\d.]+)"
    )
    for line in log_lines:
        match = accepted_pattern.search(line)
        if match:
            name, source, edited, age, ingress_ms = match.groups()
            accepted_rows.append({
                "name": name,
                "source": source,
                "edited": edited,
                "age": float(age),
                "ingress_ms": float(ingress_ms),
            })
    if accepted_rows:
        lines.append(stat_line("Tuổi tin khi Telegram accepted", [r["age"] for r in accepted_rows]))
        lines.append("## Tuổi tin khi accepted theo kênh")
        lines.extend(grouped_stats(accepted_rows, "name", "age"))
        lines.append("## Tuổi tin khi accepted theo source/edited")
        for key in sorted({(r["source"], r["edited"]) for r in accepted_rows}):
            values = [r["age"] for r in accepted_rows if (r["source"], r["edited"]) == key]
            lines.append(
                f"- source={key[0]}, edited={key[1]}: n={len(values)}, "
                f"trung vị={percentile(values, 0.50):.2f}s, p90={percentile(values, 0.90):.2f}s, max={max(values):.2f}s"
            )
        ingress_values = [r["ingress_ms"] / 1000 for r in accepted_rows]
        lines.append(stat_line("Ingress tới durable inbox", ingress_values))

    fast_rows = []
    fast_pattern = re.compile(
        r"\[FAST-SPOILER\|([^|]+)\|[^]]+\].*rx_to_fire=([\d.]+)ms \| tg_delay=([\d.]+)s"
    )
    for line in log_lines:
        match = fast_pattern.search(line)
        if match:
            domain, rx_to_fire_ms, tg_delay = match.groups()
            fast_rows.append({
                "site": domain,
                "rx_to_fire": float(rx_to_fire_ms) / 1000,
                "tg_delay": float(tg_delay),
            })
    if fast_rows:
        lines.append("## FAST-SPOILER rx_to_fire theo site")
        lines.extend(grouped_stats(fast_rows, "site", "rx_to_fire"))
        lines.append("## FAST-SPOILER tg_delay theo site")
        lines.extend(grouped_stats(fast_rows, "site", "tg_delay"))

    loop_p95 = []
    cpu = []
    stalls = []
    for line in log_lines:
        match = re.search(
            r"\[LoopProfile\].*p95_ms=([\d.]+) max_ms=([\d.]+) stalls_1s=(\d+) process_cpu_one_core_pct=([\d.]+)",
            line,
        )
        if match:
            loop_p95.append(float(match.group(1)) / 1000)
            stalls.append(int(match.group(3)))
            cpu.append(float(match.group(4)))
    if loop_p95:
        lines.append(stat_line("LoopProfile p95", loop_p95))
        lines.append(f"- Stall trên 1 giây: tổng {sum(stalls)}, max mỗi cửa sổ {max(stalls)}")
        lines.append(
            f"- CPU một lõi: trung vị {percentile(cpu, 0.50):.1f}%, "
            f"p95 {percentile(cpu, 0.95):.1f}%, max {max(cpu):.1f}%"
        )

    lines.append("")
    lines.append("## Cách đọc")
    lines.append("- telegram_delay cao theo source/site/giờ: chậm trước thời điểm DETECTED, gồm Telegram delivery, inbox queue và handler.")
    lines.append("- submit_elapsed cao theo site: chậm sau khi bắt đầu submit, gồm chờ tab/token, browser/API và chờ kết quả.")
    lines.append("- ACCOUNT_NO_TAB bùng theo giờ: lỗi tab pool/CDP/trạng thái trình duyệt, không phải ping mạng.")
    lines.append("- Expired/used cao cùng telegram_delay và submit_elapsed cao: mã chết vì tổng tuổi mã quá lớn.")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Phân tích log bot, không đọc .env")
    parser.add_argument("path", help="File zip hoặc thư mục gốc của bot")
    parser.add_argument("--out", help="Ghi báo cáo ra file markdown")
    parser.add_argument(
        "--since",
        help='Chỉ tính sự kiện từ thời điểm này, định dạng "YYYY-MM-DD HH:MM:SS"',
    )
    args = parser.parse_args()

    if args.since and not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", args.since):
        parser.error('--since phải có định dạng "YYYY-MM-DD HH:MM:SS"')

    log_text, history_text, history_name = read_inputs(args.path)
    report = build_report(log_text, history_text, history_name, since=args.since)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"Đã ghi báo cáo: {args.out}")
    print(report)


if __name__ == "__main__":
    main()
