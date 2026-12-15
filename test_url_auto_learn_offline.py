"""Offline test tự học URL RR88/MM88.

PATCH_MARKER_2026-12-15-url-auto-learn
PATCH_MARKER_2026-12-15-url-auto-learn-v2
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# config.py cần python-dotenv trên máy user; test offline không cần đọc .env.
dotenv = types.ModuleType("dotenv")
dotenv.load_dotenv = lambda *args, **kwargs: False
sys.modules.setdefault("dotenv", dotenv)

with tempfile.TemporaryDirectory() as td:
    state_file = Path(td) / "site_active_urls.json"
    os.environ["AUTO_URL_STATE_FILE"] = str(state_file)
    os.environ["AUTO_URL_LEARN_ENABLED"] = "true"

    import url_fallback as uf
    from config import Config

    assert "rr88live02.com" in Config.DOMAIN_FALLBACK_URLS
    assert "livemm88.net" in Config.DOMAIN_FALLBACK_URLS
    assert Config.AUTO_URL_LEARN_ENABLED is True

    # Telegram text: URL đầy đủ, domain trần và domain viết cách dấu chấm.
    assert uf.extract_candidate_urls(
        "rr88live02.com",
        "Link mới https://rr88live03.com/nhap-code?token=secret",
    ) == ["https://rr88live03.com/nhap-code"]
    assert uf.extract_candidate_urls(
        "livemm88.net",
        "Vào mm88live02 . live để nhập code",
    ) == ["https://mm88live02.live/nhap-code"]
    # Ảnh Telegram 15/12: MB/PC là website chính thức, không phải link code.
    assert uf.extract_candidate_urls(
        "livemm88.net",
        "Website chính thức của MM88\nMB : MM88M4.COM\nPC : MM88CD4.COM\n"
        "LINK NHẬP CODE https://mm88live.live/",
    ) == ["https://mm88live.live/nhap-code"]
    assert uf.extract_candidate_urls(
        "rr88live02.com",
        "https://example.com/nhap-code http://rr88live03.com/nhap-code https://127.0.0.1/nhap-code",
    ) == ["https://example.com/nhap-code"]
    assert uf.normalize_learned_candidate(
        "rr88live02.com",
        "https://user:pass@rr88live03.com/nhap-code",
        source="telegram-button",
    ) == ""

    learned = uf.learn_from_text(
        "rr88live02.com",
        "RR88 đổi link: rr88live03.com",
        chat_id=-1002386905514,
        message_id=123,
    )
    assert learned == ["https://rr88live03.com/nhap-code"]
    assert uf.learn_from_text(
        "rr88live02.com",
        "RR88 đổi link: rr88live03.com",
        chat_id=-1002386905514,
        message_id=123,
    ) == []
    entries = uf.candidate_entries(
        "rr88live02.com",
        "https://rr88live02.com/nhap-code",
    )
    assert [e["url"] for e in entries[:2]] == [
        "https://rr88live02.com/nhap-code",
        "https://rr88live03.com/nhap-code",
    ]
    assert entries[1]["source"] == "telegram-text"

    # Primary lỗi -> cooldown, candidate Telegram được thử trước seed.
    uf.mark_candidate_bad(
        "rr88live02.com",
        "https://rr88live02.com/nhap-code",
        "TimeoutError",
    )
    entries = uf.candidate_entries(
        "rr88live02.com",
        "https://rr88live02.com/nhap-code",
    )
    assert entries[0]["url"] == "https://rr88live03.com/nhap-code"

    class FakePage:
        def __init__(self):
            self.url = "about:blank"
            self.visited = []

        async def goto(self, url, wait_until=None, timeout=None):
            self.visited.append(url)
            if "rr88live03.com" in url:
                self.url = "https://random-mirror.example/nhap-code"
            elif "mm88live.live" in url:
                self.url = "https://mlcqm6nj05yorrwc.mlolagye.com/nhap-code"
            else:
                self.url = url

        async def evaluate(self, _script, _arg):
            brand = "rr88" if "random-mirror" in self.url else "mm88"
            return {
                "url": self.url,
                "title": brand.upper(),
                "exactUsername": True,
                "exactCode": True,
                "profileUsername": True,
                "profileCode": True,
                "submit": True,
                "brand": True,
                "apiMarker": brand == "rr88",
                "shell": False,
                "parked": False,
            }

    async def run_redirect_tests():
        page = FakePage()
        final = await uf.goto_candidate_urls(
            page,
            "rr88live02.com",
            "https://rr88live02.com/nhap-code",
            timeout_ms=1000,
        )
        assert final == "https://rr88live03.com/nhap-code"
        assert uf.active_info("rr88live02.com")["url"] == final
        assert uf.active_info("rr88live02.com")["landed_url"] == "https://random-mirror.example/nhap-code"
        assert uf.active_info("rr88live02.com")["source"] == "redirect:telegram-text"
        assert "random-mirror.example" in uf.fallback_hosts("rr88live02.com")
        assert uf.resolve_active_url(
            "rr88live02.com",
            "https://rr88live02.com/nhap-code",
        ) == final

        # MM88: primary timeout, seed redirect host ngẫu nhiên nhưng form đúng.
        class MmPage(FakePage):
            async def goto(self, url, wait_until=None, timeout=None):
                self.visited.append(url)
                if "livemm88.net" in url:
                    raise TimeoutError("primary timeout")
                self.url = "https://mlcqm6nj05yorrwc.mlolagye.com/nhap-code"

        mm_page = MmPage()
        mm_final = await uf.goto_candidate_urls(
            mm_page,
            "livemm88.net",
            "https://livemm88.net/nhap-code",
            timeout_ms=1000,
        )
        assert mm_final == "https://mm88live.live/nhap-code"
        assert uf.active_info("livemm88.net")["url"] == mm_final
        assert uf.active_info("livemm88.net")["landed_url"] == "https://mlcqm6nj05yorrwc.mlolagye.com/nhap-code"
        assert uf.active_info("livemm88.net")["source"] == "redirect:seed"

        # Fingerprint sai -> không kích hoạt candidate.
        class BadPage(FakePage):
            async def goto(self, url, wait_until=None, timeout=None):
                self.visited.append(url)
                self.url = url

            async def evaluate(self, _script, _arg):
                return {
                    "url": self.url,
                    "title": "Parked",
                    "exactUsername": False,
                    "exactCode": False,
                    "profileUsername": False,
                    "profileCode": False,
                    "submit": False,
                    "brand": False,
                    "apiMarker": False,
                    "shell": False,
                    "parked": True,
                }

        uf.learn_candidate(
            "livemm88.net",
            "https://mm88fake.example/nhap-code",
            "telegram-button",
        )
        # Candidate Telegram mới hơn active được thử ở lần reload kế tiếp,
        # nhưng fingerprint sai thì không được kích hoạt.
        entries = uf.candidate_entries(
            "livemm88.net",
            "https://livemm88.net/nhap-code",
        )
        assert entries[0]["url"] == "https://mm88fake.example/nhap-code"
        assert entries[1]["url"] == mm_final
        ok, reason, _ = await uf.validate_page_fingerprint(
            BadPage(),
            "livemm88.net",
            timeout_s=0.2,
        )
        assert not ok and "fingerprint-missing" in reason

    asyncio.run(run_redirect_tests())

    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state["sites"]["rr88live02.com"]["active"]["url"] == "https://rr88live03.com/nhap-code"
    assert state["sites"]["rr88live02.com"]["active"]["landed_url"].startswith(
        "https://random-mirror.example/"
    )
    assert state["sites"]["livemm88.net"]["active"]["url"] == "https://mm88live.live/nhap-code"
    assert state["sites"]["livemm88.net"]["active"]["landed_url"].startswith(
        "https://mlcqm6nj05yorrwc.mlolagye.com/"
    )
    assert "secret" not in state_file.read_text(encoding="utf-8")

print("URL_AUTO_LEARN_TEST_PASS")
