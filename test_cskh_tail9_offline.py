"""Offline test khối 9 mã CSKH GG88/RR88/MM88.

PATCH_MARKER_2026-12-15-cskh-tail9
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
dotenv = types.ModuleType("dotenv")
dotenv.load_dotenv = lambda *args, **kwargs: False
sys.modules.setdefault("dotenv", dotenv)

from cskh_code_parser import extract_cskh_codes, extract_cskh_tail9_codes
from config import Config

for chat_id in (9189498294, 8702768946, 8757206865):
    cfg = Config.CHANNEL_CONFIG[chat_id]
    assert cfg["bot_code_lists"] is True
    assert cfg["cskh_tail9"] is True

GG88 = """SIÊU BÃO LÌ XÌ NGHÌN TỶ – PHÁT THƯỞNG NGẪU NHIÊN TẠI GG88
CODE HOT – NHẬN NGAY NÀO
4KJ933 - AML8HG - LK6PM9 - W2JUVE - P2B8BJ
8YN9OD - IAIVFK - BFJVBO - S2H2N2
HƯỚNG DẪN TẢI APP 1.1.1.1 THAM GIA GG88.COM KHÔNG LO BỊ CHẶN
TẢI APP 1.1.1.1 ANDROID
TẢI APP 1.1.1.1 IOS
THAM GIA NGAY
MOBILE: GG88MB.COM
PC: GG88PC.COM"""

RR88 = """CODE ƯU ĐÃI – SĂN NGAY HÔM NAY!
V34J6Y- NDWEKH- F411IA
AM7J6H- 14MLOP- 1SSIMG
XOISIR- GW19ES- CUMII0
TẢI APP 1.1.1.1 ĐỂ TRUY CẬP RR88.COM KHÔNG LO BỊ CHẶN
Xem Live tại Kênh Chính Thức: RR88LIVE02.COM
Link truy cập:
PC : RR88CD2.COM
MB : RRCD2.COM"""

MM88 = """THỨ BA BÙNG NỔ – NẠP NGAY, NHẬN THƯỞNG 6% KHÔNG GIỚI HẠN!
IJZOWR-3IOG9A-IH2OLL-TL8689-LY9WNH-
TEIN5U-CA9UF7-58LUF3-V1CL5V
NHẬP CODE TẠI ĐÂY: MM88LIVE.LIVE
THÔNG TIN TRUY CẬP:
TẢI APP 1.1.1.1 ĐỂ TRUY CẬP MM88.COM KHÔNG LO BỊ CHẶN
Xem Live tại Kênh Chính Thức: MM88LIVE.LIVE
Link truy cập:
PC: MM88CD4.COM
MOBILE: MM88M4.COM"""

assert extract_cskh_tail9_codes(GG88) == [
    "4KJ933", "AML8HG", "LK6PM9", "W2JUVE", "P2B8BJ",
    "8YN9OD", "IAIVFK", "BFJVBO", "S2H2N2",
]
assert extract_cskh_tail9_codes(RR88) == [
    "V34J6Y", "NDWEKH", "F411IA", "AM7J6H", "14MLOP",
    "1SSIMG", "XOISIR", "GW19ES", "CUMII0",
]
assert extract_cskh_tail9_codes(MM88) == [
    "IJZOWR", "3IOG9A", "IH2OLL", "TL8689", "LY9WNH",
    "TEIN5U", "CA9UF7", "58LUF3", "V1CL5V",
]

# Biến thể live: chữ thường, Markdown, phẩy, xuống dòng và nhãn cùng dòng.
variant = """Khuyến mãi dài ở đầu bài.
🎁 CODE HOT: **a1b2c3**, d4e5f6, g7h8i9
j1k2l3 m4n5o6 p7q8r9
s1t2u3-v4w5x6-y7z8a9.
NHẬP CODE TẠI ĐÂY: MM88LIVE.LIVE
MOBILE: MM88M4.COM
PC: MM88CD4.COM"""
assert extract_cskh_codes(variant, tail9=True) == [
    "A1B2C3", "D4E5F6", "G7H8I9", "J1K2L3", "M4N5O6",
    "P7Q8R9", "S1T2U3", "V4W5X6", "Y7Z8A9",
]

# Không có khối mã: domain/footer không được biến thành code.
no_code = """THAM GIA NGAY
MOBILE: GG88MB.COM
PC: GG88PC.COM
NHẬP CODE TẠI ĐÂY: MM88LIVE.LIVE
PC: MM88CD4.COM
MOBILE: MM88M4.COM"""
assert extract_cskh_tail9_codes(no_code) == []

# Khác 9 chỉ nhận khi có cả header và footer rõ ràng.
eight = """CODE HOT
A1B2C3-D4E5F6-G7H8I9-J1K2L3
M4N5O6-P7Q8R9-S1T2U3-V4W5X6
NHẬP CODE TẠI ĐÂY"""
assert len(extract_cskh_tail9_codes(eight)) == 8
assert extract_cskh_tail9_codes(eight.replace("CODE HOT\n", "")) == []

print("CSKH_TAIL9_TEST_PASS")
