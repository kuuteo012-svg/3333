"""LLWIN numbered & unnumbered KT riddle parser, without network or site access."""
from __future__ import annotations

import re
import unicodedata

# Ký tự đặc biệt LLwin thường dùng để che 1 ký tự trong mã 6 ký tự
_MASKS = "%*^&$#@!?~+=-_/"
_CORE_MASKS = frozenset("%*^&$~=")
_UNICODE_MASK_CHARS = "•●○◉★☆✦✧✱✲✳✴✵✶✷✸✹✖✕×❖◆◇■□▪▫❓❔❗"
_BOUND = r"[A-Za-z0-9" + re.escape(_MASKS) + r"]"
_TOKEN = re.compile(r"(?<!" + _BOUND + r")" + _BOUND + r"{6}(?!" + _BOUND + r")")

# Tách nhãn CODE 1: / MÃ 1: bị dính sát vào mã phía trước (vd "K#BZ7TCODE 1: KT2_NỜ", "DWGKB3CODE 1:KT3_CHÍN")
_GLUED_SECTION_RE = re.compile(
    r"(?<=[^\s])(?=(?:M[ÃA]\s+CODE|CODE|M[ÃA]|C[ÂA]U)[ \t#]*\d+[ \t]*(?:[:\-–—]|KT[ \t_]*[1-6]\b))",
    re.I,
)

# Cho phép: CODE 1, CODE1, CODE #1, MÃ 1, MÃ CODE 1, CÂU 1
_SECTION = re.compile(
    r"(?<!\w)(?:M[ÃA]\s+CODE|CODE|M[ÃA]|C[ÂA]U)[ \t#:\-–—]*(\d+)\b",
    re.I,
)
# Cho phép: KT3_LỜ, KT 3 _ LỜ, KT_3_LỜ, KT3 - LỜ, KT3: LỜ, KT3_VÊ ĐÚP, KT3_8, KT3_L,
# KÝ TỰ 3: LỜ, KÝ TỰ THỨ 3: LỜ, KT3_CHỮ L, KT3_SỐ 8, KT3: SỐ TÁM
_HINT = re.compile(
    r"(?<!\w)(?:KT|K[ÝY][ \t]*T[ỰU](?:[ \t]+TH[ỨU])?)[ \t_]*([1-6])[ \t]*[_\-:=\s][ \t]*"
    r"(?:(?:CH[ỮU]|S[ỐO])[ \t_]+)?([^\s,;:.!?()\[\]{}\"'/\\|]+(?:[ \t]+(?:Đ[ÚU]P|DUP|K[ÉE]P|KEP|X[ÌI]|XI|S[ÌI]|SI))?)",
    re.I,
)
_HINT_START = re.compile(
    r"(?<!\w)(?:KT|K[ÝY][ \t]*T[ỰU](?:[ \t]+TH[ỨU])?)[ \t_]*[1-6][ \t]*[_\-:=]",
    re.I,
)

_URL_STRIP_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|t\.me/\S+|\b[A-Za-z0-9-]+\.(?:com|net|tv|live|dev|vn|org|io)(?:/\S*)?)",
    re.I,
)
_MD_WRAP_RE = re.compile(r"(\*\*|__|~~|`)")
# Các dấu gạch đầu dòng dính sát chữ (vd "-70%G7K") -> tách khỏi token
_EDGE_NOISE_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[{\"'👉👇🎁🔥🎉✅⭐•|]))[-–—]+(?=[A-Za-z0-9])")
_UNICODE_MASK_SUB_RE = re.compile(
    r"(?<=[A-Za-z0-9])[" + re.escape(_UNICODE_MASK_CHARS) + r"](?=[A-Za-z0-9])|"
    r"(?<=[A-Za-z0-9])[" + re.escape(_UNICODE_MASK_CHARS) + r"](?=\s|$)|"
    r"(?:(?<=^)|(?<=\s))[" + re.escape(_UNICODE_MASK_CHARS) + r"](?=[A-Za-z0-9]{5}\b)"
)
# Tách 2 mã 6 ký tự ghép liền nhau bằng dấu / hoặc - (vd "70%G7K/BDFC*Q" hoặc "70%G7K-BDFC*Q")
_JOINED_PAIR_RE = re.compile(
    r"(?<!" + _BOUND + r")(" + _BOUND + r"{6})[/\-–—](" + _BOUND + r"{6})(?!" + _BOUND + r")"
)
_PLAIN_6CHAR_RE = re.compile(r"(?<![A-Za-z0-9#@])([A-Z0-9]{6})(?![A-Za-z0-9])")

_WORDS: dict[str, str] = {
    # Số 0–9 (chữ tiếng Việt bỏ dấu + chữ số trực tiếp)
    "KHONG": "0", "0": "0",
    "MOT": "1", "1": "1",
    "HAI": "2", "2": "2",
    "BA": "3", "3": "3",
    "BON": "4", "TU": "4", "4": "4",
    "NAM": "5", "LAM": "5", "5": "5",
    "SAU": "6", "6": "6",
    "BAY": "7", "7": "7",
    "TAM": "8", "8": "8",
    "CHIN": "9", "9": "9",
    # Chữ cái A–Z và Đ (đúng bảng dịch LLwin + bổ sung F, W & biến thể đọc phổ biến)
    "A": "A",
    "BE": "B", "BO": "B", "B": "B",
    "XE": "C", "CE": "C", "C": "C",
    "DE": "D", "D": "D",
    "ĐE": "Đ", "Đ": "Đ",
    "E": "E",
    "EP": "F", "PHO": "F", "F": "F",
    "GO": "G", "GE": "G", "G": "G",
    "HAT": "H", "HO": "H", "H": "H",
    "I": "I",
    "GI": "J", "GIE": "J", "DI": "J", "J": "J",
    "KA": "K", "CA": "K", "KE": "K", "K": "K",
    "LO": "L", "L": "L",
    "MO": "M", "M": "M",
    "NO": "N", "N": "N",
    "O": "O",
    "PE": "P", "PO": "P", "P": "P",
    "QUY": "Q", "QUI": "Q", "CU": "Q", "Q": "Q",
    "RO": "R", "R": "R",
    "ET": "S", "SO": "S", "ETSI": "S", "S": "S",
    "TE": "T", "TO": "T", "T": "T",
    "U": "U",
    "VE": "V", "VO": "V", "V": "V",
    "VEDUP": "W", "VEĐUP": "W", "VEKEP": "W", "DUP": "W", "ĐUP": "W", "KEP": "W", "W": "W",
    "ICH": "X", "ICHXI": "X", "XO": "X", "X": "X",
    "Y": "Y", "YDAI": "Y",
    "ZET": "Z", "DET": "Z", "GIET": "Z", "ZE": "Z", "Z": "Z",
}

# Các từ rác 6 ký tự hay xuất hiện trong caption/hashtag/handle khi chứa #, @, !, -, /, +
_CAPTION_NOISE_STEMS = frozenset({
    "LLWIN", "CODE1", "CODE2", "CODE3", "CODE4", "CODE5",
    "24HVN", "CSKH1", "ADMIN", "NHAN1", "FREE1", "VIP88",
})
_PLAIN_NOISE_WORDS = frozenset({
    "CSKH24", "MOBILE", "ONLINE", "SERVER", "THUONG", "KHUYEN",
    "GAIXIN", "DANHBA", "QUATAN", "NHANMA", "CODEFR", "LLWIN1",
})


def _normalize(word: str) -> str:
    """Giữ phân biệt Đ với D; bỏ toàn bộ dấu thanh/mũ tiếng Việt + khoảng trắng."""
    compact = re.sub(r"\s+", "", str(word or "").strip().upper())
    return "".join(
        c for c in unicodedata.normalize("NFD", compact)
        if not unicodedata.combining(c)
    )


def _lookup_letter(raw_word: str) -> str | None:
    norm = _normalize(raw_word)
    if norm in _WORDS:
        return _WORDS[norm]
    stripped = re.sub(r"[^A-Z0-9Đ]", "", norm)
    if stripped in _WORDS:
        return _WORDS[stripped]
    for prefix in ("CHU", "SO"):
        if stripped.startswith(prefix) and len(stripped) > len(prefix):
            rest = stripped[len(prefix):]
            if rest in _WORDS:
                return _WORDS[rest]
    return None


def _preprocess_text(raw_text: str) -> str:
    text = unicodedata.normalize("NFKC", raw_text or "")
    text = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff]", "", text)
    text = _URL_STRIP_RE.sub(" ", text)
    text = _MD_WRAP_RE.sub(" ", text)
    # Tách nhãn CODE 1: / MÃ 1: khi bị dính trực tiếp sau mã 6 ký tự (vd K#BZ7TCODE 1:, DWGKB3CODE 1:)
    text = _GLUED_SECTION_RE.sub("\n", text)
    # Chỉ chuyển ký tự ẩn unicode nằm sát chữ/số thành '*' để không phá biểu tượng đầu dòng
    text = _UNICODE_MASK_SUB_RE.sub("*", text)
    return text


def _is_suspect_noise_token(token: str, mask_pos: int) -> bool:
    """Nhận diện token 6 ký tự nhiều khả năng là rác caption (#LLWIN, @cskh1, LLWIN!, +88888, 12/12!, 24H-VN)."""
    ch = token[mask_pos]
    rest = token[:mask_pos] + token[mask_pos + 1:]
    rest_up = rest.upper()
    if rest_up in _CAPTION_NOISE_STEMS:
        return True
    if mask_pos == 0 and ch in ("#", "@") and rest.isalpha():
        return True
    if mask_pos == 5 and ch in ("!", "?", "-", "_", "/") and rest.isalpha():
        return True
    if ch in ("+", "-", "/") and rest.isdigit():
        return True
    if ch == "-" and re.fullmatch(r"\d{1,2}H[A-Z0-9]{1,3}", token.upper().replace("-", "")):
        return True
    return False


def _extract_masked_tokens_with_offsets(clean_text: str) -> list[tuple[int, str, int, bool]]:
    """Trả về danh sách (start_offset, token_6_char, mask_pos_0based, is_suspect) đúng thứ tự xuất hiện."""
    work = _EDGE_NOISE_RE.sub(" ", clean_text)
    tokens: list[tuple[int, str, int, bool]] = []
    seen_spans: set[tuple[int, int]] = set()

    # Lượt 1: token 6 ký tự chuẩn ranh giới _BOUND
    for match in _TOKEN.finditer(work):
        tok = match.group()
        positions = [i for i, c in enumerate(tok) if c in _MASKS]
        if len(positions) == 1 and all(c.isascii() for c in tok):
            pos = positions[0]
            tokens.append((match.start(), tok, pos, _is_suspect_noise_token(tok, pos)))
            seen_spans.add(match.span())

    # Lượt 2: cứu token bị dính dấu câu cuối câu (vd "70%G7K!" hoặc "BDFC*Q?")
    for match in re.finditer(r"(?<!" + _BOUND + r")(" + _BOUND + r"{6})([!?,.;:])(?!" + _BOUND + r")", work):
        span = (match.start(1), match.end(1))
        if span in seen_spans:
            continue
        tok = match.group(1)
        positions = [i for i, c in enumerate(tok) if c in _MASKS]
        if len(positions) == 1 and all(c.isascii() for c in tok):
            pos = positions[0]
            tokens.append((span[0], tok, pos, _is_suspect_noise_token(tok, pos)))
            seen_spans.add(span)

    # Lượt 3: cứu 2 mã 6 ký tự ghép liền nhau bằng dấu / hoặc - (vd "70%G7K/BDFC*Q", "70%G7K-BDFC*Q")
    for match in _JOINED_PAIR_RE.finditer(work):
        for grp_idx in (1, 2):
            span = match.span(grp_idx)
            if span in seen_spans:
                continue
            tok = match.group(grp_idx)
            positions = [i for i, c in enumerate(tok) if c in _MASKS]
            if len(positions) == 1 and all(c.isascii() for c in tok):
                pos = positions[0]
                tokens.append((span[0], tok, pos, _is_suspect_noise_token(tok, pos)))
                seen_spans.add(span)

    tokens.sort(key=lambda item: item[0])
    return tokens


def _extract_masked_tokens(clean_text: str) -> list[tuple[str, int, bool]]:
    return [(tok, pos, susp) for _off, tok, pos, susp in _extract_masked_tokens_with_offsets(clean_text)]


def _extract_unmasked_rescue_tokens(
    clean_text: str,
    ordered_hints: list[tuple[int, int, str | None]],
    existing_spans: set[tuple[int, int]],
) -> list[tuple[int, str, int, bool]]:
    """Cứu mã 6 ký tự bị admin quên che (vd DWGKB3 với gợi ý CODE 2: KT3_GỜ mà ký tự thứ 3 đã sẵn là G)."""
    hint_targets: list[tuple[int, str]] = [
        (kt_pos, letter.upper())
        for _idx, kt_pos, letter in ordered_hints
        if letter and 1 <= kt_pos <= 6
    ]
    if not hint_targets:
        return []

    rescued: list[tuple[int, str, int, bool]] = []
    for match in _PLAIN_6CHAR_RE.finditer(clean_text):
        span = match.span(1)
        if any(not (span[1] <= s0 or span[0] >= s1) for s0, s1 in existing_spans):
            continue
        tok = match.group(1)
        if tok in _PLAIN_NOISE_WORDS or tok.isdigit():
            continue
        has_alpha = any(c.isalpha() for c in tok)
        has_digit = any(c.isdigit() for c in tok)
        if not (has_alpha and has_digit):
            continue
        if len(set(tok)) <= 2:
            continue
        for kt_pos, letter in hint_targets:
            if tok[kt_pos - 1] == letter:
                rescued.append((span[0], tok, kt_pos - 1, False))
                break
    return rescued


def _align_tokens_to_hints(
    candidates: list[tuple[str, int, bool]],
    ordered_hints: list[tuple[int, int, str | None]],
) -> list[tuple[int, str, int, int, str | None]]:
    """Ghép danh sách token ứng viên với danh sách gợi ý (code_idx, kt_pos, letter)."""
    n_hints = len(ordered_hints)
    if not candidates or not n_hints:
        return []

    non_suspect = [c for c in candidates if not c[2]]

    # Trường hợp đặc biệt: 1 gợi ý KT chung đặt trên đầu (vd "KT3_LỜ") áp dụng cho nhiều mã bên dưới (CODE 1, CODE 2...)
    if n_hints == 1:
        _cidx, kt_pos, letter = ordered_hints[0]
        pool_single = non_suspect if non_suspect else candidates
        all_matching = [
            (i, tok, pos, kt_pos, letter)
            for i, (tok, pos, _susp) in enumerate(pool_single, 1)
            if pos + 1 == kt_pos
        ]
        if len(all_matching) >= 2:
            return all_matching

    if len(non_suspect) == n_hints:
        return [
            (code_idx, tok, pos, kt_pos, letter)
            for (tok, pos, _), (code_idx, kt_pos, letter) in zip(non_suspect, ordered_hints)
        ]

    if len(candidates) == n_hints:
        return [
            (code_idx, tok, pos, kt_pos, letter)
            for (tok, pos, _), (code_idx, kt_pos, letter) in zip(candidates, ordered_hints)
        ]

    # Còn dư token từ caption: căn chỉnh tuần tự theo đúng vị trí mask `pos + 1 == kt_pos`
    for pool in (non_suspect, candidates):
        if len(pool) < n_hints:
            continue
        matched: list[tuple[int, str, int, int, str | None]] = []
        cursor = 0
        for code_idx, kt_pos, letter in ordered_hints:
            found_at = -1
            for j in range(cursor, len(pool)):
                if pool[j][1] + 1 == kt_pos:
                    found_at = j
                    break
            if found_at >= 0:
                tok, pos, _ = pool[found_at]
                matched.append((code_idx, tok, pos, kt_pos, letter))
                cursor = found_at + 1
        if len(matched) == n_hints:
            return matched

    # Cứu các cặp khớp vị trí (không để 1 mã lỗi làm mất sạch các mã còn lại)
    pool = non_suspect if non_suspect else candidates
    matched_partial: list[tuple[int, str, int, int, str | None]] = []
    cursor = 0
    for code_idx, kt_pos, letter in ordered_hints:
        for j in range(cursor, len(pool)):
            if pool[j][1] + 1 == kt_pos:
                tok, pos, _ = pool[j]
                matched_partial.append((code_idx, tok, pos, kt_pos, letter))
                cursor = j + 1
                break
    return matched_partial


def extract_llwin_kt_codes(raw_text, channel_cfg=None):
    """Return (valid results, recognized KT); invalid recognized batches fail closed."""
    codes, handled, _reason = extract_llwin_kt_codes_ex(raw_text, channel_cfg)
    return codes, handled


def extract_llwin_kt_codes_ex(raw_text, channel_cfg=None):
    """Giải đố tin KT LLwin và trả về (codes, handled, reason)."""
    text = _preprocess_text(raw_text)
    all_hints_raw = list(_HINT.finditer(text))
    hints_present = bool(all_hints_raw) or bool(_HINT_START.search(text))

    if not hints_present:
        if (channel_cfg or {}).get("content_mode") == "kt":
            probe_tokens = [t for t in _extract_masked_tokens(text) if not t[2] and t[0][t[1]] in _CORE_MASKS]
            if probe_tokens:
                return [], True, "kt_mode_masked_token_without_hint"
        return [], False, "no_kt_hint"

    sections = list(_SECTION.finditer(text))
    inline_pairs: list[tuple[int, str, int, int, str | None]] = []
    ordered_hints: list[tuple[int, int, str | None]] = []
    section_tokens_only: list[tuple[str, int, bool]] = []
    errors: list[str] = []

    if sections:
        seen_idx: set[int] = set()
        for i, section in enumerate(sections):
            body = text[section.end(): sections[i + 1].start() if i + 1 < len(sections) else len(text)]
            found = list(_HINT.finditer(body))
            idx = int(section.group(1))
            if idx in seen_idx:
                continue
            seen_idx.add(idx)
            body_no_hint = _HINT.sub(" ", body)
            sec_tokens = [t for t in _extract_masked_tokens(body_no_hint) if not t[2]]
            if not found:
                if sec_tokens:
                    section_tokens_only.extend(sec_tokens)
                else:
                    errors.append(f"CODE {idx}: no KT hint")
                continue
            h = found[0]
            kt_pos = int(h.group(1))
            letter = _lookup_letter(h.group(2))
            ordered_hints.append((idx, kt_pos, letter))
            if len(sec_tokens) == 1:
                tok, pos, _ = sec_tokens[0]
                inline_pairs.append((idx, tok, pos, kt_pos, letter))
        ordered_hints.sort(key=lambda item: item[0])

    # Fallback quan trọng: gợi ý KT đặt ở dòng TRÊN đầu (trước CODE 1: / CODE 2:)
    # trong khi CODE 1: / CODE 2: chỉ chứa các mã bị che 1 ký tự.
    if not ordered_hints and all_hints_raw:
        errors.clear()
        for idx, h in enumerate(all_hints_raw, 1):
            ordered_hints.append((idx, int(h.group(1)), _lookup_letter(h.group(2))))

    if not ordered_hints:
        return [], True, "hint_start_without_valid_KT_hint"

    if len(inline_pairs) == len(ordered_hints):
        pairs = sorted(inline_pairs, key=lambda item: item[0])
    else:
        clean = _HINT.sub(" ", text)
        clean = _SECTION.sub(" ", clean)
        if section_tokens_only:
            candidates = section_tokens_only
        else:
            with_off = _extract_masked_tokens_with_offsets(clean)
            non_susp_count = sum(1 for _o, _t, _p, susp in with_off if not susp)
            if non_susp_count < len(ordered_hints):
                existing_spans = {(o, o + len(t)) for o, t, _p, _s in with_off}
                rescued = _extract_unmasked_rescue_tokens(clean, ordered_hints, existing_spans)
                if rescued:
                    with_off = sorted(with_off + rescued, key=lambda item: item[0])
            candidates = [(tok, pos, susp) for _o, tok, pos, susp in with_off]
        if not candidates:
            return [], True, f"tokens=0 hints={len(ordered_hints)} (no 6-char masked token found)"
        pairs = _align_tokens_to_hints(candidates, ordered_hints)

    if not pairs:
        return [], True, f"alignment_failed hints={len(ordered_hints)}"

    out: list[str] = []
    for code_idx, token, pos, kt_pos, letter in pairs:
        if kt_pos != pos + 1 or letter is None:
            errors.append(f"CODE {code_idx}: KT{kt_pos}/{letter!r} != pos {pos + 1}")
            continue
        decoded = (token[:pos] + letter + token[pos + 1:]).upper()
        if not decoded.isalnum():
            errors.append(f"CODE {code_idx}: non-alnum {decoded!r}")
            continue
        out.append(decoded)

    deduped = list(dict.fromkeys(out))
    if not deduped:
        return [], True, "; ".join(errors) if errors else "no_valid_decoded_code"
    return deduped, True, ("; ".join(errors) if errors else "")
