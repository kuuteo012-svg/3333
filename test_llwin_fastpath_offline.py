"""Test offline cho PATCH 2026-12-15 (llwin-refresh-fast-click + llwin-queue-metric).

Không cần Telegram/Edge/site thật:
  * llwin_slider._refresh_llwin_captcha chạy với page/locator giả.
  * _submit_wait_metrics trích từ main_script.py bằng ast rồi chạy trong môi trường giả.

LƯU Ý: test chỉ chứng minh logic (không còn đứng 1,5 s, có dự phòng, có đường quay về hành vi cũ).
Nó KHÔNG chứng minh nút làm mới thật sự bấm được trên site LLWIN thật.
"""
from __future__ import annotations

import ast
import asyncio
import contextvars
import os
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import llwin_slider

SRC_PATH = Path(__file__).resolve().parent / "main_script.py"
SRC = SRC_PATH.read_text(encoding="utf-8")


class FakeIcon:
    """Giả lập Playwright: click thường chờ actionability (treo tới hết timeout rồi lỗi)."""

    def __init__(self, *, force_works: bool, js_works: bool = True, hang_without_force: bool = True):
        self.force_works = force_works
        self.js_works = js_works
        self.hang_without_force = hang_without_force
        self.click_calls: list[dict] = []
        self.eval_calls = 0

    async def click(self, timeout: float = 30000, force: bool = False, **_kw):
        self.click_calls.append({"timeout": timeout, "force": force})
        if force and self.force_works:
            return None
        if not force and self.hang_without_force:
            await asyncio.sleep(timeout / 1000.0)  # đúng kiểu "Timeout 1500ms exceeded"
        raise TimeoutError(f"Locator.click: Timeout {timeout}ms exceeded.")

    async def evaluate(self, _js: str):
        self.eval_calls += 1
        if not self.js_works:
            raise RuntimeError("evaluate lỗi")
        return True


class FakeLocator:
    def __init__(self, icon: FakeIcon):
        self._icon = icon

    async def count(self) -> int:
        return 2

    def nth(self, _i: int) -> FakeIcon:
        return self._icon


class FakePage:
    def __init__(self, icon: FakeIcon):
        self._icon = icon

    def locator(self, _sel: str) -> FakeLocator:
        return FakeLocator(self._icon)


def _run_refresh(icon: FakeIcon, *, image_changes: bool = True):
    """Chạy _refresh_llwin_captcha với ảnh nền đổi (hoặc không đổi) sau khi bấm."""
    seq = {"n": 0}

    async def fake_state(_page, timeout_s: float = 1.5):
        seq["n"] += 1
        # lần đọc đầu (trước khi bấm) luôn là ảnh A; sau khi bấm mới là ảnh B nếu image_changes
        return {"bgDataUrl": "A" if (seq["n"] == 1 or not image_changes) else "B"}

    original = llwin_slider._read_dom_slider_state
    llwin_slider._read_dom_slider_state = fake_state
    started = time.monotonic()
    try:
        ok = asyncio.run(llwin_slider._refresh_llwin_captcha(FakePage(icon), wait_s=0.3))
    finally:
        llwin_slider._read_dom_slider_state = original
    return ok, time.monotonic() - started


class RefreshFastClickTests(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.get("LLWIN_REFRESH_FAST_CLICK")
        os.environ.pop("LLWIN_REFRESH_FAST_CLICK", None)

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("LLWIN_REFRESH_FAST_CLICK", None)
        else:
            os.environ["LLWIN_REFRESH_FAST_CLICK"] = self._old_env

    def test_force_click_ok_khong_cho_1500ms(self):
        icon = FakeIcon(force_works=True)
        ok, dt = _run_refresh(icon)
        self.assertTrue(ok)
        self.assertLess(dt, 0.8)
        self.assertEqual(len(icon.click_calls), 1)
        self.assertTrue(icon.click_calls[0]["force"])
        self.assertLessEqual(icon.click_calls[0]["timeout"], 500)
        self.assertEqual(icon.eval_calls, 0)

    def test_force_click_loi_thi_dung_js_du_phong(self):
        icon = FakeIcon(force_works=False, js_works=True)
        ok, dt = _run_refresh(icon)
        self.assertTrue(ok)
        self.assertLess(dt, 1.2)  # trần thực tế ~0,35s click + JS; cũ là >=1,5s
        self.assertEqual(icon.eval_calls, 1)

    def test_ca_hai_deu_loi_tra_false_nhanh(self):
        icon = FakeIcon(force_works=False, js_works=False)
        ok, dt = _run_refresh(icon)
        self.assertFalse(ok)
        self.assertLess(dt, 1.2)

    def test_bam_duoc_nhung_anh_khong_doi_tra_false(self):
        icon = FakeIcon(force_works=True)
        ok, _dt = _run_refresh(icon, image_changes=False)
        self.assertFalse(ok)

    def test_tat_bang_env_ve_hanh_vi_cu(self):
        os.environ["LLWIN_REFRESH_FAST_CLICK"] = "0"
        icon = FakeIcon(force_works=True, hang_without_force=False)  # không treo thật cho test nhanh
        ok, _dt = _run_refresh(icon)
        self.assertFalse(ok)  # click cũ (không force) lỗi -> except ngoài -> False
        self.assertEqual(icon.click_calls[0], {"timeout": 1500, "force": False})
        self.assertEqual(icon.eval_calls, 0)


def _load_metrics_ns(now_values: list[float]) -> dict:
    tree = ast.parse(SRC)
    wanted = {"_submit_wait_metrics"}
    nodes = [n for n in tree.body if getattr(n, "name", None) in wanted]
    assert {n.name for n in nodes} == wanted, "Không tìm thấy _submit_wait_metrics"
    seq = iter(now_values)
    fake_time = SimpleNamespace(monotonic=lambda: next(seq))
    ctxvar: contextvars.ContextVar = contextvars.ContextVar("test_ctx", default=None)
    ns: dict = {"time": fake_time, "_submit_wait_ctx": ctxvar}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SRC_PATH), "exec"), ns)
    return ns


class QueueMetricTests(unittest.TestCase):
    def test_co_enq_to_pickup_ms(self):
        ns = _load_metrics_ns([106.0])
        ns["_submit_wait_ctx"].set({"pickup_mono": 105.0, "pickup_age_s": 2.0, "enq_mono": 100.0})
        out = ns["_submit_wait_metrics"]()
        self.assertEqual(out["enq_to_pickup_ms"], 5000.0)
        self.assertEqual(out["pickup_to_submit_ms"], 1000.0)
        self.assertEqual(out["code_age_ms"], 3000.0)  # 2000 + 1000: cách tính cũ không đổi

    def test_khong_co_enq_thi_khong_them_khoa(self):
        ns = _load_metrics_ns([106.0])
        ns["_submit_wait_ctx"].set({"pickup_mono": 105.0, "pickup_age_s": 2.0})
        out = ns["_submit_wait_metrics"]()
        self.assertNotIn("enq_to_pickup_ms", out)
        self.assertEqual(out["code_age_ms"], 3000.0)

    def test_enq_none_khong_loi(self):
        ns = _load_metrics_ns([106.0])
        ns["_submit_wait_ctx"].set({"pickup_mono": 105.0, "pickup_age_s": 2.0, "enq_mono": None})
        out = ns["_submit_wait_metrics"]()
        self.assertNotIn("enq_to_pickup_ms", out)


class WiringTests(unittest.TestCase):
    """Kiểm tra mã nguồn đã nối đủ các điểm (fast lane -> worker -> METRIC)."""

    def test_fast_lane_dong_dau_enq_mono(self):
        self.assertIn('"enq_mono": time.monotonic(),', SRC)

    def test_worker_chuyen_enq_mono_vao_ctx(self):
        self.assertIn('"enq_mono": item.get("enq_mono"),', SRC)

    def test_log_fast_llwin_dung_so_tab_that(self):
        self.assertIn('song song %s tab', SRC)
        self.assertIn('_domain_slot_limit("llwincode.com"),', SRC)
        self.assertNotIn('song song 2 tab', SRC)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(__import__(__name__))
    res = unittest.TextTestRunner(verbosity=1).run(suite)
    print("OK" if res.wasSuccessful() else "FAIL", f"({res.testsRun} test)")
    raise SystemExit(0 if res.wasSuccessful() else 1)
