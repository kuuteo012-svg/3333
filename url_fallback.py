"""URL dự phòng + tự học URL RR88/MM88 từ Telegram và redirect.

Canonical domain nội bộ của bot không đổi (``rr88live02.com`` /
``livemm88.net``). Module này chỉ quản lý URL điều hướng đang hoạt động cho
canonical domain đó, để account/TabPool/token pool/selector không bị tách
thành nhiều domain khi nhà cung cấp đổi mirror.

PATCH_MARKER_2026-12-15-url-auto-learn
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

# canonical_domain -> (link đang dùng trong RAM, thời điểm chuyển sang link đó)
# Giữ lại cho tương thích với các bản cũ; nguồn bền là site_active_urls.json.
_ACTIVE: dict[str, tuple[str, float]] = {}
_LOCK = threading.RLock()

_AUTO_BRANDS = {
    "rr88live02.com": "rr88",
    "livemm88.net": "mm88",
}
_API_MARKERS = {
    "rr88live02.com": ("api.rr88code.com",),
    "livemm88.net": (),
}
_URL_TOKEN_RE = re.compile(
    r"(?i)\b(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[^\s<>()\[\]{}'\"`]*)?"
)
_BRAND_SPACED_RE = re.compile(
    r"(?i)(?<![\w:/.-])(?:rr88|mm88)[a-z0-9-]*\s*\.\s*[a-z]{2,}(?:\s*/\s*[^\s<>()\[\]{}'\"`]*)?"
)


def _config():
    from config import Config
    return Config


def _norm_domain(domain: str) -> str:
    raw = str(domain or "").strip().lower()
    if "://" in raw:
        raw = urlparse(raw).hostname or raw
    else:
        raw = raw.split("/", 1)[0]
    return raw.removeprefix("www.").strip(".")


def _norm_url(url: str) -> str:
    raw = str(url or "").strip().strip("<>()[]{}\"'`.,;:!?")
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw.lstrip('/')}"
    return raw


def _is_ip_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _clean_https_url(url: str) -> str:
    """Chuẩn hóa URL học được; bỏ query/fragment để không lưu token/tracking."""
    raw = _norm_url(url)
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if parsed.scheme.lower() != "https":
            return ""
        if parsed.username or parsed.password:
            return ""
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host or host == "localhost" or host.endswith(".local"):
            return ""
        if _is_ip_host(host):
            return ""
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
        if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
            return ""
        if parsed.port not in (None, 443):
            return ""
    except ValueError:
        return ""
    path = re.sub(r"/+", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/") or "/"
    return f"https://{host}{path}"


def host_path(url: str) -> tuple[str, str]:
    normalized = _norm_url(url)
    parsed = urlparse(normalized)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    path = (parsed.path or "/").rstrip("/") or "/"
    return host, path


def auto_learn_enabled(domain: str) -> bool:
    key = _norm_domain(domain)
    if key not in _AUTO_BRANDS:
        return False
    env_value = os.getenv("AUTO_URL_LEARN_ENABLED")
    if env_value is not None:
        return env_value.strip().lower() in {"1", "true", "yes", "on"}
    try:
        cfg = _config()
        if not bool(getattr(cfg, "AUTO_URL_LEARN_ENABLED", True)):
            return False
        domains = getattr(cfg, "AUTO_URL_LEARN_DOMAINS", tuple(_AUTO_BRANDS))
        return key in {_norm_domain(d) for d in domains}
    except Exception:
        return True


def normalize_learned_candidate(domain: str, url: str, source: str = "") -> str:
    """Chỉ nhận candidate có khả năng là trang nhập code RR88/MM88.

    - Telegram: host phải chứa brand (rr88/mm88) hoặc path chứa nhap-code.
    - Redirect/seed/browser: host ngẫu nhiên được phép đi tiếp tới bước
      fingerprint; chưa fingerprint thì chưa được kích hoạt.
    """
    key = _norm_domain(domain)
    brand = _AUTO_BRANDS.get(key)
    if not brand:
        return ""
    cleaned = _clean_https_url(url)
    if not cleaned:
        return ""
    host, path = host_path(cleaned)
    source_key = str(source or "").lower()
    if source_key.startswith("telegram"):
        if brand not in host and "nhap-code" not in path.lower():
            return ""
        # PATCH_MARKER_2026-12-15-url-auto-official-filter: entity/button
        # không có ngữ cảnh dòng MB/PC như text. Chặn trực tiếp các host
        # website chính thức dạng mm88cd4.com, mm88m4.com, rr88cd2.com,
        # rrcd2.com để chúng không bị biến thành candidate /nhap-code.
        if re.fullmatch(r"(?:mm88|rr88|gg88)(?:cd|mb|pc|m)\d*\.com", host) or re.fullmatch(
            r"rrcd\d*\.com", host
        ):
            return ""
    if path == "/" or "nhap-code" not in path.lower():
        # Trang chủ/link quảng bá của RR88/MM88 đều dùng /nhap-code cho form.
        # Fingerprint ở bước mở trang sẽ quyết định candidate này có thật không.
        cleaned = f"https://{host}/nhap-code"
    return cleaned


def extract_candidate_entries(domain: str, text: str) -> list[dict[str, Any]]:
    """Trích candidate kèm ưu tiên theo ngữ cảnh Telegram.

    PATCH_MARKER_2026-12-15-url-auto-learn-v2: link cạnh nhãn NHẬP CODE
    thắng domain MB/PC của website chính thức; MB/PC không bị biến thành
    URL /nhap-code.
    """
    if not auto_learn_enabled(domain) or not text:
        return []
    raw_text = str(text)
    matches: list[tuple[int, int, str]] = []
    explicit_spans: list[tuple[int, int]] = []
    for match in _URL_TOKEN_RE.finditer(raw_text):
        matches.append((match.start(), match.end(), match.group(0)))
        explicit_spans.append((match.start(), match.end()))
    for match in _BRAND_SPACED_RE.finditer(raw_text):
        if any(start <= match.start() < end for start, end in explicit_spans):
            continue
        matches.append((match.start(), match.end(), re.sub(r"\s+", "", match.group(0))))

    entries: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for appearance, (start, end, token) in enumerate(sorted(matches)):
        candidate = normalize_learned_candidate(domain, token, source="telegram-text")
        if not candidate:
            continue
        line_start = raw_text.rfind("\n", 0, start) + 1
        prev_line_end = max(0, line_start - 1)
        prev_line_start = raw_text.rfind("\n", 0, prev_line_end) + 1 if prev_line_end else 0
        context = (
            raw_text[prev_line_start:prev_line_end]
            + "\n"
            + raw_text[line_start:end]
        ).lower()
        _host, path = host_path(candidate)
        if any(label in context for label in ("nhập code", "nhap code", "link code")):
            priority = 100
        elif "nhap-code" in path:
            priority = 90
        elif token.lower().startswith(("http://", "https://")):
            priority = 70
        else:
            priority = 50
        is_official_site_line = bool(
            re.search(r"\b(?:mb|pc)\s*[:：]", context)
            or "website chính thức" in context
            or "website chinh thuc" in context
        )
        if is_official_site_line and priority < 100:
            continue
        hp = host_path(candidate)
        existing = seen.get(hp)
        if existing is not None:
            existing["priority"] = max(int(existing["priority"]), priority)
            continue
        entry = {"url": candidate, "priority": priority, "appearance": appearance}
        seen[hp] = entry
        entries.append(entry)
    return sorted(entries, key=lambda e: (-int(e["priority"]), int(e["appearance"])))


def extract_candidate_urls(domain: str, text: str) -> list[str]:
    """Trích URL ứng viên từ text Telegram, kể cả domain viết cách dấu chấm."""
    return [str(entry["url"]) for entry in extract_candidate_entries(domain, text)]


def _state_path() -> Path:
    raw = os.getenv("AUTO_URL_STATE_FILE", "").strip()
    if not raw:
        try:
            raw = str(getattr(_config(), "AUTO_URL_STATE_FILE", "") or "").strip()
        except Exception:
            raw = ""
    return Path(raw or "data/site_active_urls.json")


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "sites": {}}


def _load_state_unlocked() -> dict[str, Any]:
    path = _state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _empty_state()
    if not isinstance(data, dict) or not isinstance(data.get("sites"), dict):
        return _empty_state()
    data.setdefault("version", 1)
    return data


def _save_state_unlocked(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _site_state_unlocked(state: dict[str, Any], domain: str) -> dict[str, Any]:
    sites = state.setdefault("sites", {})
    site = sites.setdefault(_norm_domain(domain), {})
    if not isinstance(site, dict):
        site = {}
        sites[_norm_domain(domain)] = site
    site.setdefault("active", None)
    site.setdefault("candidates", [])
    site.setdefault("history", [])
    return site


def _append_history_unlocked(site: dict[str, Any], event: str, url: str, source: str) -> None:
    history = site.setdefault("history", [])
    history.append({
        "event": event,
        "url": url,
        "source": source,
        "at": int(time.time()),
    })
    del history[:-50]


def fallback_urls(domain: str) -> list[str]:
    key = _norm_domain(domain)
    if not key:
        return []
    try:
        table = getattr(_config(), "DOMAIN_FALLBACK_URLS", {}) or {}
    except Exception:
        table = {}
    raw_urls = table.get(key)
    if raw_urls is None:
        for k, v in table.items():
            if _norm_domain(k) == key:
                raw_urls = v
                break
    out: list[str] = []
    seen: set[tuple[str, str]] = set()
    for u in raw_urls or []:
        normalized = _clean_https_url(u) if key in _AUTO_BRANDS else _norm_url(u)
        if not normalized:
            continue
        hp = host_path(normalized)
        if hp[0] and hp not in seen:
            seen.add(hp)
            out.append(normalized)
    return out


def _candidate_records_unlocked(domain: str) -> list[dict[str, Any]]:
    state = _load_state_unlocked()
    site = _site_state_unlocked(state, domain)
    records = [r for r in site.get("candidates", []) if isinstance(r, dict) and r.get("url")]
    return sorted(
        records,
        key=lambda r: (
            int(r.get("priority") or 0),
            float(r.get("last_seen_at") or r.get("first_seen_at") or 0),
        ),
        reverse=True,
    )


def active_info(domain: str) -> dict[str, Any] | None:
    key = _norm_domain(domain)
    with _LOCK:
        state = _load_state_unlocked()
        site = _site_state_unlocked(state, key)
        active = site.get("active")
        if isinstance(active, dict) and active.get("url"):
            return dict(active)
    entry = _ACTIVE.get(key)
    if entry:
        return {"url": entry[0], "source": "ram", "learned_at": int(entry[1])}
    return None


def _cooldown_map_unlocked(domain: str) -> dict[tuple[str, str], float]:
    now = time.time()
    out: dict[tuple[str, str], float] = {}
    for record in _candidate_records_unlocked(domain):
        until = float(record.get("cooldown_until") or 0)
        if until > now:
            out[host_path(str(record["url"]))] = until
    return out


def candidate_entries(domain: str, primary: str) -> list[dict[str, str]]:
    """Danh sách URL thử theo thứ tự, kèm nguồn để log/kích hoạt đúng."""
    key = _norm_domain(domain)
    primary_norm = _clean_https_url(primary) if key in _AUTO_BRANDS else _norm_url(primary)
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    with _LOCK:
        cooldowns = _cooldown_map_unlocked(key) if key in _AUTO_BRANDS else {}
        records = _candidate_records_unlocked(key) if key in _AUTO_BRANDS else []
    active = active_info(key)
    active_url = _clean_https_url(str(active.get("url") or "")) if active else ""

    def add(url: str, source: str, *, allow_cooldown: bool = False) -> None:
        normalized = _clean_https_url(url) if key in _AUTO_BRANDS else _norm_url(url)
        if not normalized:
            return
        hp = host_path(normalized)
        if not hp[0] or hp in seen:
            return
        if hp in cooldowns and not allow_cooldown:
            return
        seen.add(hp)
        entries.append({"url": normalized, "source": source})

    if active_url:
        active_learned_at = float((active or {}).get("learned_at") or 0)
        # Candidate Telegram mới hơn active được thử ở lần điều hướng/reload
        # kế tiếp; fingerprint sai sẽ cooldown rồi quay về active cũ.
        for record in records:
            if (
                str(record.get("source") or "").startswith("telegram")
                and float(record.get("last_seen_at") or record.get("first_seen_at") or 0) >= active_learned_at
            ):
                add(str(record["url"]), str(record.get("source") or "telegram"))
        add(active_url, str((active or {}).get("source") or "active"))
        for record in records:
            if str(record.get("source") or "").startswith("telegram"):
                add(str(record["url"]), str(record.get("source") or "telegram"))
        for url in fallback_urls(key):
            add(url, "seed")
        for record in records:
            if int(record.get("priority") or 0) < 50:
                add(str(record["url"]), str(record.get("source") or "candidate"))
        add(primary_norm, "primary")
    else:
        add(primary_norm, "primary")
        for record in records:
            if int(record.get("priority") or 0) >= 50:
                add(str(record["url"]), str(record.get("source") or "candidate"))
        for url in fallback_urls(key):
            add(url, "seed")
        for record in records:
            if int(record.get("priority") or 0) < 50:
                add(str(record["url"]), str(record.get("source") or "candidate"))

    if not entries and cooldowns:
        # Mọi URL đều đang cooldown: thử URL sắp hết cooldown trước thay vì
        # kết luận không có đường nào.
        cooled: list[tuple[float, str, str]] = []
        if active_url:
            cooled.append((cooldowns.get(host_path(active_url), 0), active_url, "active"))
        if primary_norm:
            cooled.append((cooldowns.get(host_path(primary_norm), 0), primary_norm, "primary"))
        for record in records:
            url = str(record["url"])
            cooled.append((cooldowns.get(host_path(url), 0), url, str(record.get("source") or "candidate")))
        for url in fallback_urls(key):
            cooled.append((cooldowns.get(host_path(url), 0), url, "seed"))
        for _, url, source in sorted(cooled):
            add(url, source, allow_cooldown=True)
    return entries


def candidate_urls(domain: str, primary: str) -> list[str]:
    return [entry["url"] for entry in candidate_entries(domain, primary)]


def resolve_active_url(domain: str, primary: str) -> str:
    key = _norm_domain(domain)
    active = active_info(key)
    if active and active.get("url"):
        active_url = _clean_https_url(str(active["url"])) if key in _AUTO_BRANDS else _norm_url(str(active["url"]))
        with _LOCK:
            cooldowns = _cooldown_map_unlocked(key) if key in _AUTO_BRANDS else {}
        if active_url and host_path(active_url) not in cooldowns:
            return active_url
    entries = candidate_entries(domain, primary)
    if entries:
        return entries[0]["url"]
    return _clean_https_url(primary) if key in _AUTO_BRANDS else _norm_url(primary)


def learn_candidate(
    domain: str,
    url: str,
    source: str,
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
    priority: int | None = None,
) -> str | None:
    """Lưu candidate chưa xác thực. Trả URL nếu mới/được làm mới cooldown."""
    key = _norm_domain(domain)
    if not auto_learn_enabled(key):
        return None
    candidate = normalize_learned_candidate(key, url, source=source)
    if not candidate:
        return None
    if priority is None:
        if source in {"telegram-button", "telegram-entity"}:
            priority = 90
        elif source == "validated-redirect":
            priority = 20
        elif source.startswith("telegram"):
            priority = 50
        else:
            priority = 40
        if "nhap-code" in host_path(candidate)[1]:
            priority = max(priority, 80)
    now = int(time.time())
    with _LOCK:
        state = _load_state_unlocked()
        site = _site_state_unlocked(state, key)
        active = site.get("active") if isinstance(site.get("active"), dict) else None
        if active and host_path(str(active.get("url") or "")) == host_path(candidate):
            return None
        records = site.setdefault("candidates", [])
        for record in records:
            if not isinstance(record, dict):
                continue
            if host_path(str(record.get("url") or "")) != host_path(candidate):
                continue
            was_cooldown = float(record.get("cooldown_until") or 0) > now
            previous_seen = int(record.get("last_seen_at") or 0)
            previous_source = str(record.get("source") or "")
            record["last_seen_at"] = now
            record["seen_count"] = int(record.get("seen_count") or 0) + 1
            record["source"] = source
            record["priority"] = max(int(record.get("priority") or 0), int(priority))
            if chat_id is not None:
                record["chat_id"] = int(chat_id)
            if message_id is not None:
                record["message_id"] = int(message_id)
            if source.startswith("telegram") and was_cooldown:
                record["cooldown_until"] = 0
                record["fail_count"] = 0
                record.pop("last_error", None)
                _append_history_unlocked(site, "candidate_refreshed", candidate, source)
                _save_state_unlocked(state)
                return candidate
            if now - previous_seen >= 60 or previous_source != source:
                _save_state_unlocked(state)
            return None
        record: dict[str, Any] = {
            "url": candidate,
            "source": source,
            "priority": int(priority),
            "first_seen_at": now,
            "last_seen_at": now,
            "seen_count": 1,
            "fail_count": 0,
            "cooldown_until": 0,
        }
        if chat_id is not None:
            record["chat_id"] = int(chat_id)
        if message_id is not None:
            record["message_id"] = int(message_id)
        records.append(record)
        records.sort(key=lambda r: (int(r.get("priority") or 0), float(r.get("last_seen_at") or 0)), reverse=True)
        del records[20:]
        _append_history_unlocked(site, "candidate_learned", candidate, source)
        _save_state_unlocked(state)
        return candidate


def learn_from_text(
    domain: str,
    text: str,
    source: str = "telegram-text",
    *,
    chat_id: int | None = None,
    message_id: int | None = None,
) -> list[str]:
    learned: list[str] = []
    for entry in extract_candidate_entries(domain, text):
        result = learn_candidate(
            domain,
            str(entry["url"]),
            source,
            chat_id=chat_id,
            message_id=message_id,
            priority=int(entry["priority"]),
        )
        if result:
            learned.append(result)
    return learned


def mark_active(
    domain: str,
    url: str,
    primary: str,
    *,
    source: str = "browser",
    fingerprint: str = "",
    landed_url: str = "",
) -> bool:
    """Kích hoạt URL đã qua fingerprint và lưu bền. Trả True nếu đổi URL."""
    key = _norm_domain(domain)
    url_norm = _clean_https_url(url) if key in _AUTO_BRANDS else _norm_url(url)
    primary_norm = _clean_https_url(primary) if key in _AUTO_BRANDS else _norm_url(primary)
    landed_norm = (
        normalize_learned_candidate(key, landed_url, source="redirect")
        if landed_url and key in _AUTO_BRANDS
        else ""
    )
    if not key or not url_norm:
        return False
    now = int(time.time())
    with _LOCK:
        state = _load_state_unlocked()
        site = _site_state_unlocked(state, key)
        old = site.get("active") if isinstance(site.get("active"), dict) else None
        old_url = str((old or {}).get("url") or "")
        changed = host_path(old_url) != host_path(url_norm)
        if (
            not changed
            and str((old or {}).get("source") or "") == source
            and str((old or {}).get("fingerprint") or "") == fingerprint
            and host_path(str((old or {}).get("landed_url") or "")) == host_path(landed_norm)
            and now - int((old or {}).get("last_ok_at") or 0) < 60
        ):
            return False
        site["active"] = {
            "url": url_norm,
            "source": source,
            "learned_at": int((old or {}).get("learned_at") or now) if not changed else now,
            "last_ok_at": now,
            "fingerprint": fingerprint,
            "primary_url": primary_norm,
            "landed_url": landed_norm,
            "landed_at": now if landed_norm else 0,
        }
        records = site.setdefault("candidates", [])
        site["candidates"] = [
            r for r in records
            if not isinstance(r, dict) or host_path(str(r.get("url") or "")) != host_path(url_norm)
        ]
        if changed:
            _append_history_unlocked(site, "active_changed", url_norm, source)
        if landed_norm and host_path(landed_norm) != host_path(url_norm):
            _append_history_unlocked(site, "validated_redirect", landed_norm, source)
        _save_state_unlocked(state)
    if host_path(url_norm) == host_path(primary_norm):
        _ACTIVE.pop(key, None)
    else:
        _ACTIVE[key] = (url_norm, time.monotonic())
    return changed


def mark_candidate_bad(domain: str, url: str, error: str = "") -> float:
    """Đưa URL lỗi vào cooldown tăng dần; trả thời điểm được thử lại."""
    key = _norm_domain(domain)
    if key not in _AUTO_BRANDS:
        return 0.0
    candidate = normalize_learned_candidate(key, url, source="redirect") or _clean_https_url(url)
    if not candidate:
        return 0.0
    try:
        max_cooldown = max(
            60.0,
            float(getattr(_config(), "AUTO_URL_CANDIDATE_COOLDOWN_SECONDS", 900.0)),
        )
    except Exception:
        max_cooldown = 900.0
    now = int(time.time())
    with _LOCK:
        state = _load_state_unlocked()
        site = _site_state_unlocked(state, key)
        records = site.setdefault("candidates", [])
        record = next(
            (
                r for r in records
                if isinstance(r, dict) and host_path(str(r.get("url") or "")) == host_path(candidate)
            ),
            None,
        )
        if record is None:
            record = {
                "url": candidate,
                "source": "failed-url",
                "first_seen_at": now,
                "last_seen_at": now,
                "seen_count": 0,
            }
            records.append(record)
        fail_count = int(record.get("fail_count") or 0) + 1
        cooldown = min(max_cooldown, 60.0 * (2 ** min(fail_count - 1, 4)))
        until = now + cooldown
        record.update({
            "fail_count": fail_count,
            "cooldown_until": until,
            "last_error": str(error or "")[:160],
            "last_failed_at": now,
        })
        records.sort(key=lambda r: (int(r.get("priority") or 0), float(r.get("last_seen_at") or 0)), reverse=True)
        del records[20:]
        _append_history_unlocked(site, "candidate_bad", candidate, str(error or "error")[:80])
        _save_state_unlocked(state)
        return until


def known_hosts(domain: str) -> set[str]:
    """Host đã seed/đã xác thực; candidate Telegram chưa xác thực không gồm."""
    key = _norm_domain(domain)
    hosts = {host_path(u)[0] for u in fallback_urls(key) if host_path(u)[0]}
    active = active_info(key)
    if active and active.get("url"):
        hosts.add(host_path(str(active["url"]))[0])
    if active and active.get("landed_url"):
        hosts.add(host_path(str(active["landed_url"]))[0])
    with _LOCK:
        state = _load_state_unlocked()
        site = _site_state_unlocked(state, key)
        for item in site.get("history", []):
            if isinstance(item, dict) and item.get("event") in {"active_changed", "validated_redirect"}:
                host = host_path(str(item.get("url") or ""))[0]
                if host:
                    hosts.add(host)
    return {h for h in hosts if h}


def fallback_hosts(domain: str) -> set[str]:
    return known_hosts(domain)


def is_fallback_page(domain: str, page_url: str, primary: str) -> bool:
    if not page_url:
        return False
    page_hp = host_path(page_url)
    if not page_hp[0]:
        return False
    active = active_info(domain)
    if active and active.get("url") and page_hp == host_path(str(active["url"])):
        return True
    if active and active.get("landed_url") and page_hp == host_path(str(active["landed_url"])):
        return True
    if page_hp[0] in known_hosts(domain) and page_hp[1] in {"/", "/nhap-code"}:
        return True
    for fb_url in fallback_urls(domain):
        fb_hp = host_path(fb_url)
        if page_hp[0] == fb_hp[0] and (fb_hp[1] == "/" or page_hp[1] == fb_hp[1]):
            return True
    return False


_FINGERPRINT_JS = """
({usernameSelectors, codeSelectors, brand, apiMarkers}) => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
  };
  const anyVisible = (selectors) => selectors.some((selector) => {
    try { return visible(document.querySelector(selector)); } catch (_) { return false; }
  });
  const bodyText = (document.body?.innerText || '').slice(0, 30000);
  const title = document.title || '';
  const scripts = [...document.scripts].map((s) => s.src || '').join(' ');
  const links = [...document.querySelectorAll('link[href]')].map((l) => l.href || '').join(' ');
  const haystack = `${location.hostname} ${title} ${bodyText} ${scripts} ${links}`.toLowerCase();
  const submitNodes = [...document.querySelectorAll(
    "button[type='submit'], form button, button.code-submit-btn, img[alt='KIỂM TRA'], img[alt='Kiểm tra ngay']"
  )];
  return {
    url: location.href,
    title,
    exactUsername: visible(document.querySelector('#enter-code-username')),
    exactCode: visible(document.querySelector('#enter-code-code')),
    profileUsername: anyVisible(usernameSelectors),
    profileCode: anyVisible(codeSelectors),
    submit: submitNodes.some(visible),
    brand: haystack.includes(brand),
    apiMarker: apiMarkers.some((marker) => haystack.includes(marker)),
    shell: /nhập code|nhap code/i.test(bodyText),
    parked: /domain for sale|parked domain|website is unavailable|this site can.t be reached/i.test(bodyText),
  };
}
"""


async def validate_page_fingerprint(
    page: Any,
    domain: str,
    timeout_s: float | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Xác thực trang RR88/MM88 bằng form + brand/API, không submit."""
    key = _norm_domain(domain)
    brand = _AUTO_BRANDS.get(key)
    if not brand or not auto_learn_enabled(key):
        return True, "not-auto-domain", {}
    if timeout_s is None:
        try:
            timeout_s = float(getattr(_config(), "AUTO_URL_FINGERPRINT_TIMEOUT_SECONDS", 4.0))
        except Exception:
            timeout_s = 4.0
    timeout_s = max(0.2, min(float(timeout_s), 10.0))
    try:
        from browser_site_profiles import get_site_profile
        profile = get_site_profile(key)
    except Exception:
        profile = None
    username_selectors = list(getattr(profile, "username_selectors", ()) or ())
    code_selectors = list(getattr(profile, "code_selectors", ()) or ())
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    last_error = ""
    while True:
        try:
            result = await page.evaluate(
                _FINGERPRINT_JS,
                {
                    "usernameSelectors": username_selectors,
                    "codeSelectors": code_selectors,
                    "brand": brand,
                    "apiMarkers": list(_API_MARKERS.get(key, ())),
                },
            )
            if isinstance(result, dict):
                last = result
                exact_form = bool(result.get("exactUsername") and result.get("exactCode"))
                profile_form = bool(result.get("profileUsername") and result.get("profileCode"))
                trusted_marker = bool(result.get("brand") or result.get("apiMarker"))
                if (
                    (exact_form or profile_form)
                    and result.get("submit")
                    and trusted_marker
                    and not result.get("parked")
                ):
                    reason = "exact-form+brand" if exact_form else "profile-form+brand"
                    if result.get("apiMarker"):
                        reason += "+api"
                    return True, reason, result
        except Exception as exc:
            last_error = type(exc).__name__
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.2)
    if last:
        missing = []
        if not (last.get("exactUsername") or last.get("profileUsername")):
            missing.append("username")
        if not (last.get("exactCode") or last.get("profileCode")):
            missing.append("code")
        if not last.get("submit"):
            missing.append("submit")
        if not (last.get("brand") or last.get("apiMarker")):
            missing.append("brand/api")
        if last.get("parked"):
            missing.append("parked")
        return False, "fingerprint-missing:" + ",".join(missing or ["unknown"]), last
    return False, f"fingerprint-error:{last_error or 'unknown'}", {}


async def goto_candidate_urls(
    page: Any,
    domain: str,
    primary: str,
    *,
    timeout_ms: int,
    open_form: Callable[[Any], Awaitable[Any]] | None = None,
    log: Any = None,
) -> str:
    """Mở URL theo candidate order; học redirect chỉ sau fingerprint."""
    key = _norm_domain(domain)
    last_exc: Exception | None = None
    for entry in candidate_entries(key, primary):
        url = entry["url"]
        source = entry["source"]
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            last_exc = exc
            if key in _AUTO_BRANDS:
                mark_candidate_bad(key, url, type(exc).__name__)
            if log is not None:
                log.warning(
                    "⚠️ [URL-AUTO|%s] mở %s lỗi (%s) — thử URL kế tiếp",
                    key,
                    url,
                    type(exc).__name__,
                )
            continue

        landed_url = str(getattr(page, "url", "") or url)
        landed_host = _norm_domain(landed_url)
        if key in _AUTO_BRANDS and auto_learn_enabled(key):
            ok, reason, _details = await validate_page_fingerprint(
                page,
                key,
                timeout_s=1.2,
            )
            if not ok and open_form is not None:
                try:
                    await open_form(page)
                except Exception:
                    pass
                landed_url = str(getattr(page, "url", "") or landed_url)
                landed_host = _norm_domain(landed_url)
                ok, reason, _details = await validate_page_fingerprint(page, key)
            if not ok:
                last_exc = RuntimeError(f"fingerprint rejected {landed_url}: {reason}")
                mark_candidate_bad(key, url, reason)
                if host_path(landed_url) != host_path(url):
                    mark_candidate_bad(key, landed_url, reason)
                if log is not None:
                    log.warning(
                        "🚫 [URL-AUTO|%s] từ chối %s (%s) — thử URL kế tiếp",
                        key,
                        landed_url,
                        reason,
                    )
                continue
            landed_norm = normalize_learned_candidate(key, landed_url, source="redirect") or url
            final_source = source
            if host_path(landed_norm) != host_path(url):
                final_source = f"redirect:{source}"
                # Host cuối thường là mirror ngẫu nhiên/rotating. Active phải
                # là link vào ổn định (vd mm88live.live), landed chỉ lưu làm
                # fallback ưu tiên thấp nếu link vào chết sau này.
                learn_candidate(
                    key,
                    landed_norm,
                    "validated-redirect",
                    priority=20,
                )
            changed = mark_active(
                key,
                url,
                primary,
                source=final_source,
                fingerprint=reason,
                landed_url=landed_norm,
            )
            if log is not None and (changed or final_source.startswith("redirect:")):
                log.warning(
                    "🔁 [URL-AUTO|%s] active=%s landed=%s source=%s fingerprint=%s",
                    key,
                    url,
                    landed_norm,
                    final_source,
                    reason,
                )
            return url

        if landed_host not in {key, _norm_domain(url)}:
            last_exc = RuntimeError(f"landed on {landed_host}")
            if log is not None:
                log.warning(
                    "⚠️ [%s] %s bị chuyển sang %s — thử link kế tiếp",
                    key,
                    url,
                    landed_host,
                )
            continue
        mark_active(key, url, primary, source=source)
        return url
    raise last_exc or RuntimeError(f"không mở được link nào cho {key}")
