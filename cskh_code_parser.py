"""Parse a standalone nine-token block from the three configured CSKH texts.
Pure text parser: no network, media download or browser calls.
"""
import re
import unicodedata

CODE_RE = re.compile(r"[A-Z0-9]{6}")
ROW_RE = re.compile(
    r"[A-Z0-9]{6}(?:(?:[^\S\n]+|[^\S\n]*[-–—][^\S\n]*)[A-Z0-9]{6})*"
    r"[^\S\n]*[-–—]?"
)
HEADER_RE = re.compile(r"\bCODE\s+(?:HOT|ƯU\s+ĐÃI)\b", re.IGNORECASE)
FOOTER_RE = re.compile(
    r"TẢI\s+APP|NHẬP\s+CODE\s+TẠI\s+ĐÂY|THÔNG\s+TIN\s+TRUY\s+CẬP|LINK\s+TRUY\s+CẬP",
    re.IGNORECASE,
)
INVISIBLE_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")

# PATCH_MARKER_2026-12-15-cskh-tail9
_TAIL_TOKEN_RE = re.compile(r"(?<![A-Z0-9])[A-Z0-9]{6}(?![A-Z0-9])", re.IGNORECASE)
_TAIL_GAP_RE = re.compile(r"^[\s\-–—_,;|/•·:.`~*]+$")
_TAIL_HEADER_RE = re.compile(
    r"CODE\s+(?:HOT|ƯU\s+ĐÃI)|MÃ\s+CODE|TẶNG\s+CODE|NHẬN\s+NGAY|SĂN\s+NGAY|CODE\s*[:：]",
    re.IGNORECASE,
)
_TAIL_FOOTER_RE = re.compile(
    r"NHẬP\s+CODE|TẢI\s+APP|THÔNG\s+TIN\s+TRUY\s+CẬP|LINK\s+TRUY\s+CẬP|"
    r"WEBSITE|MOBILE\s*[:：]|\bMB\s*[:：]|\bPC\s*[:：]",
    re.IGNORECASE,
)
_TAIL_BLACKLIST = {
    "GG88MB", "GG88PC", "MM88M4", "MM88CD", "RR88CD", "CSKH24",
    "ANDROID", "TELEGRAM", "FACEBOOK", "HOTLINE", "WEBSITE",
}
_DOMAIN_SUFFIX_RE = re.compile(r"^\.[A-Z]{2,}(?:\b|/)", re.IGNORECASE)


def _tail_token_is_code(text: str, match: re.Match[str]) -> bool:
    token = match.group(0).upper()
    if token in _TAIL_BLACKLIST or token.isdigit():
        return False
    before = text[max(0, match.start() - 24):match.start()]
    after = text[match.end():match.end() + 24]
    # Token là một phần của domain/URL/email/hashtag, không phải code rời.
    if _DOMAIN_SUFFIX_RE.match(after):
        return False
    if re.search(r"(?:https?://|www\.|@|#|/)$", before, re.IGNORECASE):
        return False
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_prefix = text[line_start:match.start()]
    if re.search(r"\b(?:MOBILE|MB|PC|WEBSITE|LINK)\s*[:：]", line_prefix, re.IGNORECASE):
        return False
    return True


def extract_cskh_tail9_codes(text: str) -> list[str]:
    """Bắt khối mã gần cuối tin của GG88/RR88/MM88 CSKH.

    Thuật toán không quét regex toàn bài rồi lấy mọi token 6 ký tự. Nó chỉ
    gom các token liên tiếp mà khoảng giữa thuần dấu ngăn (gạch, khoảng
    trắng, xuống dòng, phẩy...), chấm điểm theo số lượng 9, vị trí gần cuối
    và nhãn CODE/footer truy cập. Domain MB/PC bị loại trước khi gom khối.
    """
    if not text:
        return []
    normalized = unicodedata.normalize("NFKC", INVISIBLE_RE.sub("", text))
    # Bỏ định dạng Markdown quanh mã nhưng giữ nguyên vị trí tương đối.
    normalized = re.sub(r"[*`~]", " ", normalized)
    tail_start = max(0, len(normalized) - 1600)
    matches = [
        match
        for match in _TAIL_TOKEN_RE.finditer(normalized, tail_start)
        if _tail_token_is_code(normalized, match)
    ]
    if not matches:
        return []

    sequences: list[list[re.Match[str]]] = []
    current = [matches[0]]
    for previous, match in zip(matches, matches[1:]):
        gap = normalized[previous.end():match.start()]
        if len(gap) <= 12 and _TAIL_GAP_RE.fullmatch(gap):
            current.append(match)
        else:
            sequences.append(current)
            current = [match]
    sequences.append(current)

    best: tuple[int, list[str]] | None = None
    text_len = max(1, len(normalized))
    for sequence in sequences:
        codes = [match.group(0).upper() for match in sequence]
        unique_codes = list(dict.fromkeys(codes))
        count = len(codes)
        if count < 4 or count > 12 or len(unique_codes) < 4:
            continue
        start = sequence[0].start()
        end = sequence[-1].end()
        before = normalized[max(0, start - 220):start]
        after = normalized[end:end + 320]
        has_header = bool(_TAIL_HEADER_RE.search(before))
        has_footer = bool(_TAIL_FOOTER_RE.search(after))
        tail_ratio = start / text_len
        if count == 9:
            if not (has_header or has_footer or tail_ratio >= 0.45):
                continue
        elif not (has_header and has_footer):
            # Số lượng khác 9 chỉ nhận khi cả nhãn đầu và footer đều rõ.
            continue
        score = 0
        score += 1000 if count == 9 else 500 - abs(count - 9) * 40
        score += 180 if has_header else 0
        score += 180 if has_footer else 0
        score += int(tail_ratio * 200)
        score += sum(1 for code in codes if any(ch.isdigit() for ch in code)) * 3
        if best is None or score > best[0]:
            best = (score, unique_codes)
    return best[1] if best else []


def extract_cskh_codes(text: str, *, tail9: bool = False) -> list[str]:
    """Require nine occurrences before removing duplicates; never guess tokens."""
    if not text:
        return []
    if tail9:
        tail_codes = extract_cskh_tail9_codes(text)
        if tail_codes:
            return tail_codes
    text = unicodedata.normalize("NFKC", INVISIBLE_RE.sub("", text))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    i = len(lines) - 1
    while i >= 0:
        if not ROW_RE.fullmatch(lines[i]):
            i -= 1
            continue
        end = i + 1
        while i >= 0 and ROW_RE.fullmatch(lines[i]):
            i -= 1
        start = i + 1
        if not ((start > 0 and HEADER_RE.search(lines[start - 1])) or
                (end < len(lines) and FOOTER_RE.search(lines[end]))):
            continue
        codes = [token for line in lines[start:end] for token in CODE_RE.findall(line)]
        if len(codes) == 9:
            return list(dict.fromkeys(codes))
    return []
