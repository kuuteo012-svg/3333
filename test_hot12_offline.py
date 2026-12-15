"""Offline test exact hot12."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")
from config import Config

EXPECTED = [
    "E39 PHÁT CODE NỔ HŨ - BẮN CÁ",
    "V79 | Phát Code Tri Ân",
    "KJC - ĐỒNG HÀNH THỂ THAO",
    "XX88 THỂ THAO ESPORT",
    "GG88 DỊCH VỤ GIAI NHÂN",
    "RR88 DỊCH VỤ GIAI NHÂN",
    "SOI KÈO CÙNG XX88",
    "XX88 DỊCH VỤ GIAI NHÂN",
    "KJC GÁI XINH",
    "RR88 SOI KÈO",
    "LLwin GIẢI TRÍ 24H",
    "LLwin DỊCH VỤ GIAI NHÂN",
]


def main():
    assert len(Config.HOT_CHANNEL_IDS) == 12
    assert len(set(Config.HOT_CHANNEL_IDS)) == 12
    names = [Config.CHANNEL_CONFIG[cid]["name"] for cid in Config.HOT_CHANNEL_IDS]
    assert names == EXPECTED, names
    assert all(Config.CHANNEL_CONFIG[cid].get("enabled", True) for cid in Config.HOT_CHANNEL_IDS)
    marker = "PATCH_MARKER_2026-12-15-hot12-exact"
    for name in ("config.py", "main_script.py"):
        assert marker in (ROOT / name).read_text(encoding="utf-8")
    print("HOT12_TEST_PASS")


if __name__ == "__main__":
    main()
