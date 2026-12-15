"""LLwin GoCaptcha slider solver — persistent CDP + 1-shot DOM extraction + rAF-synced drag.

Toi uu cho che do chay song song 2 tab LLwin (Trai/Phai) khong do man, khong khung:
  1. Giu persistent CDP session theo tung tab (khong new/detach moi luot -> cat ~100ms
     va giu Emulation.setFocusEmulationEnabled=True xuyen suot de Edge khong throttle tab).
  2. Doc truc tiep anh nen + manh ghep + toa do trong 1 lenh page.evaluate (~3ms,
     khong goi page.screenshot tren luong chinh).
  3. Pad 1px truoc khi tach duong vien kenh alpha (giu tron vien ngay ca khi manh ghep
     cham mep x=0/y=0) va tinh san ty le hanh trinh bar/picture de luot keo dau cham sat +/-1px.
  4. Keo muot 8 buoc khop nhip 60Hz (~100ms) + cho dung 1 requestAnimationFrame truoc khi
     doc toa do thuc cua manh ghep de vi-hieu-chinh chinh xac +/-0.5px (khong doc nham frame cu).
  5. Do ket qua sau khi tha chuot moi 60ms: phat hien ngay khi hop bien mat (thanh cong)
     HOAC anh doi moi / tile giat ve 0 (that bai) de thu lai ngay sau ~300ms thay vi do 1.8s.
"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import os
import time
import weakref
from pathlib import Path

try:
    from logger_setup import logger
except ImportError:
    logger = logging.getLogger("autobot.llwin_slider")

_OS_MOUSE_LOCK = asyncio.Lock()
_LLWIN_SOLVE_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_PAGE_CDP_SESSIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_CV_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="llwin-slider-cv")
_LLWIN_DRAG_STEPS = 5
# PATCH_MARKER_2026-12-15-llwin-verify-grace
# Sau khi tha chuot, site co luc xac thuc cham hon 1.6s (log: solved 1.1-1.5s, timeout 1.60-1.65s).
# "timeout" KHONG phai that bai: cho them truoc khi lam moi captcha / keo lai.
_LLWIN_VERIFY_GRACE_DEFAULT_S = 3.0
_LLWIN_VERIFY_GRACE_MAX_ERR_PX = 6.0
_PATCH_LOGGED = False

GOCAPTCHA = {
    "wrapper": '[class*="gocaptcha-module_wrapper"]',
    "body": '[class*="gocaptcha-module_body"]',
    "picture": '[class*="gocaptcha-module_picture"]',
    "tile_class": '[class*="index-module_tile"]',
    "drag_block": '[class*="gocaptcha-module_dragBlock"]',
    "drag_bar": '[class*="gocaptcha-module_dragSlideBar"]',
    "icon_block": '[class*="gocaptcha-module_iconBlock"]',
}

_READ_DOM_SLIDER_JS = r"""
(sel) => {
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const s = getComputedStyle(el);
        return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
    };
    const boxOf = (el) => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { x: r.left, y: r.top, width: r.width, height: r.height };
    };
    const firstVis = (q, root = document) => {
        for (const el of root.querySelectorAll(q)) {
            if (isVisible(el)) return el;
        }
        return null;
    };
    const extractDataUrl = (el) => {
        if (!el) return '';
        const img = el.tagName === 'IMG' ? el : el.querySelector('img');
        if (img) {
            const src = img.currentSrc || img.src || '';
            if (src.startsWith('data:image/')) return src;
            if (img.complete && img.naturalWidth > 0 && img.naturalHeight > 0) {
                try {
                    const c = document.createElement('canvas');
                    c.width = img.naturalWidth;
                    c.height = img.naturalHeight;
                    c.getContext('2d').drawImage(img, 0, 0);
                    return c.toDataURL('image/png');
                } catch (_) {}
            }
        }
        const canvas = el.tagName === 'CANVAS' ? el : el.querySelector('canvas');
        if (canvas && canvas.width > 0 && canvas.height > 0) {
            try { return canvas.toDataURL('image/png'); } catch (_) {}
        }
        return '';
    };

    const wrapper = firstVis(sel.wrapper);
    if (!wrapper) return { visible: false };
    const body = firstVis(sel.body, wrapper) || firstVis(sel.body);
    if (!body) return { visible: false };

    const pictureEl = firstVis(sel.picture, body) || firstVis('img', body) || firstVis('canvas', body);
    const tileEl = firstVis(sel.tile_class, body) || firstVis('div:has(img[src^="data:image/png"])', body);
    const dragBlock = firstVis(sel.drag_block, wrapper) || firstVis(sel.drag_block);
    const dragBar = firstVis(sel.drag_bar, wrapper) || firstVis(sel.drag_bar);

    const tileImg = tileEl ? (tileEl.tagName === 'IMG' ? tileEl : tileEl.querySelector('img,canvas')) : null;
    const picImg = pictureEl ? (pictureEl.tagName === 'IMG' ? pictureEl : pictureEl.querySelector('img,canvas')) : null;

    return {
        visible: true,
        bodyBox: boxOf(body),
        picBox: boxOf(picImg || pictureEl || body),
        tileBox: boxOf(tileImg || tileEl),
        dragBox: boxOf(dragBlock),
        barBox: boxOf(dragBar),
        bgDataUrl: extractDataUrl(picImg || pictureEl),
        tileDataUrl: extractDataUrl(tileImg || tileEl),
    };
}
"""

# Cho dung 1 requestAnimationFrame trong trinh duyet truoc khi doc toa do de bao dam
# React/Vue da paint xong frame mouseMoved cuoi cung (tranh doc toa do cu gay keo lo).
_READ_TILE_X_RAF_JS = r"""
(sel) => new Promise((resolve) => {
    const read = () => {
        const firstVis = (q, root = document) => {
            for (const el of root.querySelectorAll(q)) {
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return el;
            }
            return null;
        };
        const wrapper = firstVis(sel.wrapper);
        if (!wrapper) return resolve(null);
        const body = firstVis(sel.body, wrapper) || firstVis(sel.body);
        if (!body) return resolve(null);
        const tileEl = firstVis(sel.tile_class, body) || firstVis('div:has(img[src^="data:image/png"])', body);
        if (!tileEl) return resolve(null);
        const target = (tileEl.tagName === 'IMG' ? tileEl : tileEl.querySelector('img,canvas')) || tileEl;
        resolve(target.getBoundingClientRect().left);
    };
    if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => read());
    } else {
        setTimeout(read, 16);
    }
})
"""

# Probe nhe sau khi tha chuot: biet ngay thanh cong (hidden), dang xac thuc (verifying),
# hoac that bai som (anh moi duoc nap / manh ghep giat ve vi tri ban dau) ma khong treo 1.5s.
_POST_DRAG_PROBE_JS = r"""
(sel) => {
    const isVis = (el) => {
        if (!el || !el.isConnected) return false;
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const s = getComputedStyle(el);
        return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
    };
    const firstVis = (q, root = document) => {
        for (const el of root.querySelectorAll(q)) {
            if (isVis(el)) return el;
        }
        return null;
    };
    const wrapper = firstVis(sel.wrapper);
    if (!wrapper) return { visible: false, verifying: false, bgHead: '', tileX: null };
    const txt = String(wrapper.innerText || '').toUpperCase();
    const verifying = txt.includes('ĐANG XÁC THỰC') || txt.includes('DANG XAC THUC') || txt.includes('VERIFYING');
    const body = firstVis(sel.body, wrapper) || firstVis(sel.body);
    let bgHead = '';
    let tileX = null;
    if (body) {
        const pic = firstVis(sel.picture, body) || firstVis('img', body);
        const img = pic ? (pic.tagName === 'IMG' ? pic : pic.querySelector('img')) : null;
        if (img) {
            const src = img.currentSrc || img.src || '';
            bgHead = src.length > 160 ? (src.slice(0, 80) + '|' + src.slice(-80) + '|' + src.length) : src;
        }
        const tileEl = firstVis(sel.tile_class, body) || firstVis('div:has(img[src^="data:image/png"])', body);
        if (tileEl) {
            const t = (tileEl.tagName === 'IMG' ? tileEl : tileEl.querySelector('img,canvas')) || tileEl;
            tileX = t.getBoundingClientRect().left;
        }
    }
    return { visible: true, verifying, bgHead, tileX };
}
"""


def _slider_config():
    try:
        from runtime_config import Config
    except ImportError:
        from config import Config
    return Config


async def _get_persistent_cdp_session(page):
    """Tai su dung 1 CDP session ben cho moi tab LLwin de tranh attach/detach gay khựng Edge."""
    cached = _PAGE_CDP_SESSIONS.get(page)
    if cached is not None:
        return cached
    context = getattr(page, "context", None)
    if context is None:
        return None
    try:
        session = await asyncio.wait_for(context.new_cdp_session(page), 2.0)
        await asyncio.wait_for(
            session.send("Emulation.setFocusEmulationEnabled", {"enabled": True}),
            1.5,
        )
        _PAGE_CDP_SESSIONS[page] = session
        return session
    except Exception as exc:
        logger.debug("LLWIN CDP session fallback to page.mouse: %s", type(exc).__name__)
        return None


async def _drop_cached_cdp_session(page) -> None:
    sess = _PAGE_CDP_SESSIONS.pop(page, None)
    if sess is not None:
        try:
            await asyncio.wait_for(sess.detach(), 0.8)
        except Exception:
            pass


async def _activate_exact_tab_window(page, domain: str, mouse_locked: bool = False) -> bool:
    try:
        from runtime_config import _activate_exact_tab_window as impl
    except ImportError:
        impl = None
    if impl is not None:
        return await impl(page, domain, mouse_locked=mouse_locked)
    try:
        if domain not in (page.url or ""):
            return False
        try:
            from tab_awake import show_page_window
            return bool(await show_page_window(page))
        except Exception:
            await page.bring_to_front()
            return True
    except Exception:
        return False


def _decode_data_url(data_url: str) -> bytes:
    if not data_url or "," not in data_url:
        return b""
    try:
        return base64.b64decode(data_url.split(",", 1)[1], validate=False)
    except Exception:
        return b""


def _bg_fingerprint(data_url: str) -> str:
    src = str(data_url or "")
    if not src:
        return ""
    if len(src) > 160:
        return f"{src[:80]}|{src[-80:]}|{len(src)}"
    return src


def _find_gap_from_dual_png(bg_png: bytes, tile_png: bytes, pic_box: dict, tile_box: dict) -> dict:
    """Tim lo khuyet tu anh nen + manh ghep RGBA trong DOM (khong chup screenshot)."""
    import cv2
    import numpy as np

    bg = cv2.imdecode(np.frombuffer(bg_png, dtype=np.uint8), cv2.IMREAD_COLOR)
    tile = cv2.imdecode(np.frombuffer(tile_png, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if bg is None or tile is None:
        raise ValueError("Khong giai ma duoc anh bg/tile GoCaptcha")

    bh, bw = bg.shape[:2]
    pic_w, pic_h = float(pic_box["width"]), float(pic_box["height"])
    if pic_w <= 0 or pic_h <= 0:
        raise ValueError("Kich thuoc anh nen khong hop le")

    scale_x, scale_y = bw / pic_w, bh / pic_h
    expected_tw = max(8, round(float(tile_box["width"]) * scale_x))
    expected_th = max(8, round(float(tile_box["height"]) * scale_y))
    if abs(tile.shape[1] - expected_tw) > 1 or abs(tile.shape[0] - expected_th) > 1:
        interp = cv2.INTER_AREA if tile.shape[1] > expected_tw else cv2.INTER_LINEAR
        tile = cv2.resize(tile, (expected_tw, expected_th), interpolation=interp)

    th, tw = tile.shape[:2]
    if tw >= bw or th >= bh:
        raise ValueError(f"Tile {tw}x{th} vuot khoi anh nen {bw}x{bh}")

    tile_x_px = round((float(tile_box["x"]) - float(pic_box["x"])) * scale_x)
    tile_y_px = round((float(tile_box["y"]) - float(pic_box["y"])) * scale_y)

    has_alpha = False
    if tile.ndim == 3 and tile.shape[2] == 4:
        alpha = (tile[:, :, 3] > 64).astype(np.uint8) * 255
        opaque_ratio = float(np.count_nonzero(alpha)) / float(alpha.size)
        has_alpha = 0.05 <= opaque_ratio <= 0.98
        tile_bgr = tile[:, :, :3]
    else:
        alpha = np.full((th, tw), 255, dtype=np.uint8)
        tile_bgr = tile if tile.ndim == 3 else cv2.cvtColor(tile, cv2.COLOR_GRAY2BGR)

    ys, xs = np.where(alpha > 0)
    if len(xs) < 16:
        raise ValueError("Kenh alpha cua manh ghep rong")
    cx0, cy0 = max(0, int(xs.min()) - 1), max(0, int(ys.min()) - 1)
    cx1, cy1 = min(tw, int(xs.max()) + 2), min(th, int(ys.max()) + 2)

    sub_mask = alpha[cy0:cy1, cx0:cx1]
    sub_tile = tile_bgr[cy0:cy1, cx0:cx1]
    sh, sw = sub_mask.shape[:2]

    expected_y = tile_y_px + cy0
    band_y0 = max(0, expected_y - 12)
    band_y1 = min(bh, expected_y + sh + 12)
    if band_y1 - band_y0 < sh:
        band_y0 = max(0, min(bh - sh, expected_y))
        band_y1 = band_y0 + sh

    bg_blur = cv2.GaussianBlur(cv2.cvtColor(bg[band_y0:band_y1, :], cv2.COLOR_BGR2GRAY), (3, 3), 0)
    bg_grad = cv2.magnitude(
        cv2.Sobel(bg_blur, cv2.CV_32F, 1, 0, ksize=3),
        cv2.Sobel(bg_blur, cv2.CV_32F, 0, 1, ksize=3),
    )
    bg_canny = cv2.Canny(bg_blur, 35, 110).astype(np.float32)

    if has_alpha:
        k3 = np.ones((3, 3), np.uint8)
        # Pad 1px vien 0 truoc khi dilate/erode de giu tron vien khi manh ghep cham mep x=0/y=0
        padded = cv2.copyMakeBorder(sub_mask, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
        outline = cv2.subtract(cv2.dilate(padded, k3), cv2.erode(padded, k3))[1:-1, 1:-1]
        outline_f = (outline > 0).astype(np.float32)
        score_map = (
            0.65 * cv2.matchTemplate(bg_grad, outline_f, cv2.TM_CCOEFF_NORMED)
            + 0.35 * cv2.matchTemplate(bg_canny, outline_f, cv2.TM_CCOEFF_NORMED)
        )
        method = "dom-alpha-silhouette"
    else:
        t_blur = cv2.GaussianBlur(cv2.cvtColor(sub_tile, cv2.COLOR_BGR2GRAY), (3, 3), 0)
        t_grad = cv2.magnitude(
            cv2.Sobel(t_blur, cv2.CV_32F, 1, 0, ksize=3),
            cv2.Sobel(t_blur, cv2.CV_32F, 0, 1, ksize=3),
        )
        t_canny = cv2.Canny(t_blur, 35, 110).astype(np.float32)
        score_map = (
            0.65 * cv2.matchTemplate(bg_grad, t_grad, cv2.TM_CCOEFF_NORMED)
            + 0.35 * cv2.matchTemplate(bg_canny, t_canny, cv2.TM_CCOEFF_NORMED)
        )
        method = "dom-tile-gradient"

    min_x = max(0, tile_x_px + cx0 + 4)
    if min_x < score_map.shape[1]:
        score_map[:, :min_x] = -2.0

    _, max_val, _, max_loc = cv2.minMaxLoc(score_map)
    gap_x = int(max_loc[0]) - cx0
    gap_y = (band_y0 + int(max_loc[1])) - cy0
    dx_px = int(gap_x - tile_x_px)
    return {
        "piece_x": int(tile_x_px), "piece_y": int(tile_y_px),
        "piece_w": int(tw), "piece_h": int(th),
        "gap_x": int(gap_x), "gap_y": int(gap_y),
        "dx": dx_px, "dy": int(gap_y - tile_y_px),
        "dx_css": float(dx_px) / scale_x,
        "target_tile_x_vp": float(pic_box["x"]) + float(gap_x) / scale_x,
        "score": float(max_val), "second_score": None,
        "image_w": int(bw), "image_h": int(bh),
        "edge_density": 1.0, "method": method,
    }


def _match_edge_template(edges, piece_box, pad: int):
    import cv2
    import numpy as np

    px, py, pw, ph = [int(v) for v in piece_box]
    h, w = edges.shape[:2]
    ex, ey = max(0, px - pad), max(0, py - pad)
    ex2, ey2 = min(w, px + pw + pad), min(h, py + ph + pad)
    templ = edges[ey:ey2, ex:ex2]
    if templ.size == 0:
        return None
    density = float(templ.mean()) / 255.0
    if density == 0:
        return None
    res2 = cv2.matchTemplate(edges, templ, cv2.TM_CCOEFF_NORMED).copy()
    res2[max(0, ey - 20):min(res2.shape[0], ey2 + 20), max(0, ex - 20):min(res2.shape[1], ex2 + 20)] = -1.0
    best = second = None
    for idx in np.argsort(res2.ravel())[::-1][:200]:
        y, x = np.unravel_index(idx, res2.shape)
        if abs(y - ey) <= 15:
            gx, gy, sc = int(x) + (px - ex), int(y) + (py - ey), float(res2[y, x])
            if best is None:
                best = (gx, gy, sc)
            elif second is None and abs(gx - best[0]) > 10:
                second = (gx, gy, sc)
                break
    if best is None:
        return None
    gx, gy, sc = best
    return {
        "piece_x": px, "piece_y": py, "piece_w": pw, "piece_h": ph,
        "gap_x": gx, "gap_y": gy, "dx": int(gx - px), "dy": int(gy - py),
        "score": sc, "second_score": second[2] if second else None,
        "image_w": int(w), "image_h": int(h), "edge_density": density,
    }


def _find_hole_contour(edges, piece_box):
    import cv2

    px, py, pw, ph = [int(v) for v in piece_box]
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for cnt in contours:
        x, y, w, h = cv2.boundingRect(cnt)
        if x < px + pw // 2 or abs((y + h / 2) - (py + ph / 2)) > 20:
            continue
        if not (0.55 <= w / pw <= 1.45 and 0.55 <= h / ph <= 1.45):
            continue
        area = cv2.contourArea(cnt)
        if not (0.4 * pw * ph <= area <= 1.6 * pw * ph) or w * h == 0 or area / (w * h) < 0.4:
            continue
        size_match = 1.0 - min(1.0, (abs(w - pw) / pw + abs(h - ph) / ph) / 2)
        y_match = 1.0 - abs((y + h / 2) - (py + ph / 2)) / 20.0
        candidates.append((0.6 * size_match + 0.4 * y_match, x, y, w, h))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    score, x, y, w, h = candidates[0]
    return {
        "piece_x": px, "piece_y": py, "piece_w": pw, "piece_h": ph,
        "gap_x": int(x), "gap_y": int(y), "dx": int(x - px), "dy": int(y - py),
        "score": float(score), "second_score": None,
        "image_w": int(edges.shape[1]), "image_h": int(edges.shape[0]),
        "edge_density": 0.0, "hole_candidates": len(candidates),
    }


def _find_gap_from_png(png_bytes: bytes, piece_box: tuple[int, int, int, int]) -> dict:
    """Fallback tim gap tren screenshot (chi chay khi khong doc duoc anh DOM)."""
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(png_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Khong giai ma duoc anh captcha")
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    px, py, pw, ph = [int(v) for v in piece_box]
    if px < 0 or py < 0 or px + pw > img.shape[1] or py + ph > img.shape[0]:
        raise ValueError(f"piece_box {piece_box} vuot khoi anh {img.shape[::-1]}")
    best, best_density = None, 0.0
    for low, high, pad in ((50, 150, 0), (30, 90, 0), (30, 90, 3), (20, 60, 3)):
        edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), low, high)
        cand = _match_edge_template(edges, piece_box, pad)
        if cand is not None:
            best_density = max(best_density, cand["edge_density"])
            if cand["dx"] > 0 and (best is None or cand["score"] > best["score"]):
                best = {**cand, "method": f"edge-canny{low}-{high}-pad{pad}"}
        if best is not None and best["score"] >= 0.45:
            return best
    if best is not None and best["score"] >= 0.20:
        return best
    hole = _find_hole_contour(cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 30, 90), piece_box)
    if hole is not None and hole["dx"] > 0 and hole["score"] >= 0.20:
        return {**hole, "method": "hole-contour", "edge_density": best_density}
    raise ValueError(
        f"Khong tim thay gap: density={best_density:.4f} best={best['score'] if best else None}"
    )


def _write_slider_debug_file(debug_dir, filename, payload):
    folder = Path(debug_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_bytes(payload)


def _slider_image_scale(png, body_width):
    import cv2
    import numpy as np

    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None or body_width <= 0:
        raise RuntimeError("Could not decode LLWIN slider image")
    return image.shape[1] / body_width


def _save_slider_debug(debug_dir, attempt, png, det):
    import cv2
    import numpy as np

    _write_slider_debug_file(debug_dir, f"gocap_live_{attempt}.png", png)
    image = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return
    cv2.rectangle(image, (det["piece_x"], det["piece_y"]),
                  (det["piece_x"] + det["piece_w"], det["piece_y"] + det["piece_h"]), (0, 0, 255), 2)
    cv2.rectangle(image, (det["gap_x"], det["gap_y"]),
                  (det["gap_x"] + det["piece_w"], det["gap_y"] + det["piece_h"]), (0, 255, 0), 2)
    cv2.imwrite(str(Path(debug_dir) / f"gocap_live_{attempt}_debug.png"), image)


async def _capture_body_png(page, body_loc, body_box: dict | None = None, *, timeout_ms: int = 2500) -> bytes:
    """Fallback chup vung anh khong cho animation on dinh."""
    if body_box is None:
        try:
            body_box = await body_loc.bounding_box(timeout=min(1500, timeout_ms))
        except Exception:
            body_box = None
    if isinstance(body_box, dict) and body_box.get("x", -1) >= 0 and body_box.get("y", -1) >= 0 and body_box.get("width", 0) > 10 and body_box.get("height", 0) > 10:
        clip = {k: float(body_box[k]) for k in ("x", "y", "width", "height")}
        try:
            return await page.screenshot(clip=clip, animations="disabled", timeout=timeout_ms)
        except TypeError:
            try:
                return await page.screenshot(clip=clip, timeout=timeout_ms)
            except Exception:
                pass
        except Exception:
            pass
    try:
        return await body_loc.screenshot(animations="disabled", timeout=timeout_ms)
    except TypeError:
        return await body_loc.screenshot(timeout=timeout_ms)


async def _read_dom_slider_state(page, timeout_s: float = 1.5) -> dict:
    try:
        state = await asyncio.wait_for(page.evaluate(_READ_DOM_SLIDER_JS, GOCAPTCHA), timeout=timeout_s)
        return state if isinstance(state, dict) else {"visible": False}
    except Exception:
        return {"visible": False}


async def _read_live_tile_x_after_paint(page, timeout_s: float = 0.8) -> float | None:
    """Cho dung 1 frame paint (requestAnimationFrame) roi moi doc toa do x cua manh ghep."""
    try:
        val = await asyncio.wait_for(page.evaluate(_READ_TILE_X_RAF_JS, GOCAPTCHA), timeout=timeout_s)
        return float(val) if isinstance(val, (int, float)) else None
    except Exception:
        return None


async def _detect_gap_fast(page, *, debug_dir=None, max_frames: int = 4, interval_s: float = 0.05):
    """Phat hien lo khuyet KHONG chup screenshot; chay OpenCV tren _CV_EXECUTOR rieng."""
    loop = asyncio.get_running_loop()
    last_exc, best = None, None
    for frame in range(max_frames):
        state = await _read_dom_slider_state(page)
        if not state.get("visible"):
            last_exc = RuntimeError("Hop GoCaptcha chua hien thi")
            if frame + 1 < max_frames:
                await asyncio.sleep(interval_s)
            continue

        body_box = state.get("bodyBox")
        pic_box = state.get("picBox") or body_box
        tile_box, drag_box, bar_box = state.get("tileBox"), state.get("dragBox"), state.get("barBox")
        if not (pic_box and tile_box and drag_box):
            last_exc = RuntimeError("Thieu bounding_box GoCaptcha trong DOM")
            if frame + 1 < max_frames:
                await asyncio.sleep(interval_s)
            continue

        bg_url = state.get("bgDataUrl") or ""
        bg_fp = _bg_fingerprint(bg_url)
        bg_png = _decode_data_url(bg_url)
        tile_png = _decode_data_url(state.get("tileDataUrl") or "")
        if bg_png and tile_png:
            try:
                det = await loop.run_in_executor(
                    _CV_EXECUTOR, _find_gap_from_dual_png, bg_png, tile_png, pic_box, tile_box
                )
            except Exception as exc:
                last_exc, det = exc, None
            if det is not None and det["dx"] > 0 and det["score"] >= 0.16:
                logger.info(
                    "LLWIN slider gap: method=%s score=%.2f dx_css=%.1f frame=%s/%s (no-screenshot)",
                    det.get("method"), det["score"], det["dx_css"], frame + 1, max_frames,
                )
                return det, bg_png, pic_box, tile_box, drag_box, bar_box, frame, bg_fp
            if det is not None and (best is None or det["score"] > best[0]["score"]):
                best = (det, bg_png, pic_box, tile_box, drag_box, bar_box, frame, bg_fp)
        else:
            try:
                body_loc = page.locator(GOCAPTCHA["body"] + ":visible").first
                png = await _capture_body_png(page, body_loc, body_box, timeout_ms=2500)
                scale = await loop.run_in_executor(_CV_EXECUTOR, _slider_image_scale, png, float(body_box["width"]))
                piece = (
                    round((float(tile_box["x"]) - float(body_box["x"])) * scale),
                    round((float(tile_box["y"]) - float(body_box["y"])) * scale),
                    round(float(tile_box["width"]) * scale),
                    round(float(tile_box["height"]) * scale),
                )
                det = await loop.run_in_executor(_CV_EXECUTOR, _find_gap_from_png, png, piece)
                det["dx_css"] = float(det["dx"]) / scale
                det["target_tile_x_vp"] = float(body_box["x"]) + float(det["gap_x"]) / scale
            except Exception as exc:
                last_exc, det, png = exc, None, b""
            if det is not None and det["dx"] > 0 and det["score"] >= 0.20:
                logger.info(
                    "LLWIN slider gap: method=%s score=%.2f dx_css=%.1f frame=%s/%s (clip-fallback)",
                    det.get("method"), det["score"], det["dx_css"], frame + 1, max_frames,
                )
                return det, png, pic_box, tile_box, drag_box, bar_box, frame, bg_fp
            if det is not None and (best is None or det["score"] > best[0]["score"]):
                best = (det, png, pic_box, tile_box, drag_box, bar_box, frame, bg_fp)

        if frame + 1 < max_frames:
            await asyncio.sleep(interval_s)

    if best is not None and best[0]["dx"] > 0 and best[0]["score"] >= 0.12:
        logger.warning(
            "LLWIN slider gap (best-effort): method=%s score=%.2f dx_css=%.1f",
            best[0].get("method"), best[0]["score"], best[0]["dx_css"],
        )
        return best
    if best is not None:
        raise RuntimeError(
            f"LLWIN slider gap khong tin cay: score={best[0]['score']:.2f} dx={best[0]['dx']}"
        )
    raise RuntimeError(f"LLWIN slider gap khong tim duoc: {last_exc}")


def _resolve_verify_grace_s() -> float:
    """So giay cho them khi outcome=timeout (0 = tat, quay lai hanh vi cu)."""
    raw = str(os.getenv("LLWIN_SLIDER_VERIFY_GRACE_S", "") or "").strip()
    if raw:
        try:
            return max(0.0, min(8.0, float(raw)))
        except ValueError:
            pass
    return _LLWIN_VERIFY_GRACE_DEFAULT_S


def _resolve_drag_steps() -> int:
    env_raw = str(os.getenv("LLWIN_SLIDER_DRAG_STEPS", "") or "").strip()
    if env_raw:
        try:
            return max(4, min(24, int(env_raw)))
        except ValueError:
            pass
    cfg_val = getattr(_slider_config(), "LLWIN_SLIDER_DRAG_STEPS", None)
    try:
        if cfg_val is not None and int(cfg_val) >= 4:
            return min(24, int(cfg_val))
    except (TypeError, ValueError):
        pass
    return _LLWIN_DRAG_STEPS


async def _dispatch_mouse_cdp(
    session, event_type: str, x: float, y: float,
    *, button: str = "none", buttons: int = 0, click_count: int = 0,
) -> None:
    await asyncio.wait_for(
        session.send(
            "Input.dispatchMouseEvent",
            {
                "type": event_type,
                "x": round(float(x), 2),
                "y": round(float(y), 2),
                "button": button,
                "buttons": int(buttons),
                "clickCount": int(click_count),
                "pointerType": "mouse",
            },
        ),
        timeout=1.5,
    )


async def _perform_one_shot_drag(
    page, session, *, pic_box: dict, drag_box: dict, bar_box: dict | None, tile_box: dict,
    dx_css: float, target_tile_x_vp: float, steps: int,
) -> tuple[float, float]:
    """Keo 1 luot muot ma khop 60Hz qua CDP + bu ty le bar/pic + vi-hieu-chinh sau rAF."""
    cx = float(drag_box["x"]) + float(drag_box["width"]) / 2.0
    cy = float(drag_box["y"]) + float(drag_box["height"]) / 2.0
    start_tile_x = float(tile_box["x"])

    pic_travel = max(1.0, float(pic_box["width"]) - float(tile_box["width"]))
    has_bar = isinstance(bar_box, dict) and float(bar_box.get("width", 0)) > float(drag_box["width"]) + 10.0
    bar_travel = (float(bar_box["width"]) - float(drag_box["width"])) if has_bar else pic_travel
    geom_ratio = max(0.65, min(1.55, bar_travel / pic_travel))

    min_x = cx
    max_x = (
        float(bar_box["x"]) + float(bar_box["width"]) - float(drag_box["width"]) / 2.0
        if has_bar
        else cx + max(dx_css * geom_ratio + 60.0, 260.0)
    )
    clamp_x = lambda x: max(min_x, min(max_x, float(x)))
    initial_dx = clamp_x(cx + dx_css * geom_ratio) - cx
    use_cdp = session is not None

    drag_started = time.perf_counter()
    final_err, pressed, cur_x = 0.0, False, cx

    async def _move(x: float, y: float, held: bool) -> None:
        nonlocal cur_x
        cur_x = x
        if use_cdp:
            await _dispatch_mouse_cdp(session, "mouseMoved", x, y, button="left" if held else "none", buttons=1 if held else 0)
        else:
            await page.mouse.move(x, y, steps=1)

    async def _down(x: float, y: float) -> None:
        if use_cdp:
            await _dispatch_mouse_cdp(session, "mousePressed", x, y, button="left", buttons=1, click_count=1)
        else:
            await page.mouse.down()

    async def _up(x: float, y: float) -> None:
        if use_cdp:
            await _dispatch_mouse_cdp(session, "mouseReleased", x, y, button="left", buttons=0, click_count=1)
        else:
            await page.mouse.up()

    await _move(cx, cy, held=False)
    await asyncio.sleep(0.004)

    try:
        pressed = True
        await _down(cx, cy)
        await asyncio.sleep(0.008)

        n = max(4, int(steps))
        for i in range(1, n + 1):
            t = i / n
            eased = 1.0 - ((1.0 - t) ** 3)
            y_off = 0.0 if i in (1, n) else (0.7 if i % 2 == 0 else -0.7)
            await _move(cx + initial_dx * eased, cy + y_off, held=True)
            if i < n:
                await asyncio.sleep(0.008)

        # Cho dung 1 frame render (requestAnimationFrame) de doc toa do manh ghep CHINH XAC
        actual_tile_x = await _read_live_tile_x_after_paint(page)
        moved_tile = (actual_tile_x - start_tile_x) if actual_tile_x is not None else initial_dx
        if actual_tile_x is not None:
            err_px = target_tile_x_vp - actual_tile_x
            final_err = err_px
            if abs(moved_tile) >= 5.0 and 0.8 <= abs(err_px) <= 40.0:
                ratio = max(0.6, min(1.8, initial_dx / moved_tile))
                corrected_x = clamp_x(cur_x + err_px * ratio)
                if abs(corrected_x - cur_x) >= 0.5:
                    await _move(corrected_x, cy, held=True)
                    # Bo qua luot cho rAF thu 2 (~20ms) chi de log -> tha chuot ngay sau 6ms
                    await asyncio.sleep(0.006)
                    final_err = 0.0
    finally:
        if pressed:
            try:
                await _up(cur_x, cy)
            except Exception:
                try:
                    await page.mouse.up()
                except Exception:
                    pass

    # Fallback chong loi err_px==dx_css (CDP mousePressed truot khong bam nut keo):
    # Neu manh ghep khong nhuc nhich (<3px), keo lai ngay bang page.mouse truoc khi cho 1.6s!
    if use_cdp and abs(moved_tile) < 3.0 and abs(initial_dx) >= 12.0:
        logger.warning("LLWIN CDP drag khong bam nut keo (moved=%.1fpx) — thu lai ngay bang page.mouse", moved_tile)
        try:
            await page.evaluate(
                "(sel) => { const el = document.querySelector(sel); if (el) el.scrollIntoView({block:'center', inline:'center'}); }",
                GOCAPTCHA["drag_block"],
            )
        except Exception:
            pass
        st_retry = await _read_dom_slider_state(page, timeout_s=0.8)
        dbox2 = st_retry.get("dragBox") or drag_box
        tbox2 = st_retry.get("tileBox") or tile_box
        cx2 = float(dbox2["x"]) + float(dbox2["width"]) / 2.0
        cy2 = float(dbox2["y"]) + float(dbox2["height"]) / 2.0
        start_tile_x2 = float(tbox2["x"])
        await page.mouse.move(cx2, cy2)
        await asyncio.sleep(0.01)
        await page.mouse.down()
        try:
            for i in range(1, max(4, int(steps)) + 1):
                t = i / max(4, int(steps))
                eased = 1.0 - ((1.0 - t) ** 3)
                await page.mouse.move(cx2 + initial_dx * eased, cy2)
                await asyncio.sleep(0.009)
            ax2 = await _read_live_tile_x_after_paint(page)
            if ax2 is not None:
                m2 = ax2 - start_tile_x2
                e2 = target_tile_x_vp - ax2
                final_err = e2
                if abs(m2) >= 5.0 and 0.8 <= abs(e2) <= 40.0:
                    r2 = max(0.6, min(1.8, initial_dx / m2))
                    await page.mouse.move(clamp_x(cx2 + initial_dx + e2 * r2), cy2)
                    await asyncio.sleep(0.006)
                    final_err = 0.0
        finally:
            try:
                await page.mouse.up()
            except Exception:
                pass

    return (time.perf_counter() - drag_started) * 1000.0, final_err


async def _wait_drag_outcome_fast(
    page, *, prev_bg_fp: str, start_tile_x: float, expected_dx: float, timeout_s: float = 1.6
) -> str:
    """Cho ket qua sau khi tha chuot; thoat som ngay khi thanh cong hoac that bai (khong treo 1.5s)."""
    deadline = time.monotonic() + max(0.6, float(timeout_s))
    verifying_extended = False
    started = time.monotonic()
    while time.monotonic() < deadline:
        try:
            st = await asyncio.wait_for(page.evaluate(_POST_DRAG_PROBE_JS, GOCAPTCHA), timeout=0.8)
        except Exception:
            st = None
        if isinstance(st, dict):
            if not st.get("visible"):
                return "solved"
            if st.get("verifying"):
                if not verifying_extended:
                    verifying_extended = True
                    deadline = max(deadline, time.monotonic() + 1.5)
                await asyncio.sleep(0.04)
                continue
            bg_now = str(st.get("bgHead") or "")
            if prev_bg_fp and bg_now and bg_now != prev_bg_fp:
                return "refreshed"
            tile_x = st.get("tileX")
            if (
                (time.monotonic() - started) >= 0.15
                and isinstance(tile_x, (int, float))
                and expected_dx >= 15.0
                and abs(float(tile_x) - start_tile_x) <= 2.5
            ):
                return "reset"
        await asyncio.sleep(0.035)
    return "timeout"


async def is_llwin_slider_visible(page) -> bool:
    try:
        return bool(await asyncio.wait_for(
            page.evaluate(
                """(sel) => {
                    for (const el of document.querySelectorAll(sel)) {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        if (r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0') return true;
                    }
                    return false;
                }""",
                GOCAPTCHA["wrapper"],
            ),
            timeout=1.0,
        ))
    except Exception:
        return False


async def _slider_verification_in_progress(wrapper) -> bool:
    try:
        text = str(await wrapper.inner_text(timeout=500) or "").upper()
        return any(marker in text for marker in ("ĐANG XÁC THỰC", "DANG XAC THUC", "VERIFYING"))
    except Exception:
        return False


async def is_llwin_slider_waiting_for_drag(page) -> bool:
    try:
        st = await asyncio.wait_for(page.evaluate(_POST_DRAG_PROBE_JS, GOCAPTCHA), timeout=0.8)
        return bool(isinstance(st, dict) and st.get("visible") and not st.get("verifying"))
    except Exception:
        return False


# PATCH_MARKER_2026-12-15-llwin-refresh-fast-click
# Log 14-15/12: [LLWIN-REFRESH] 41/41 lần lỗi "Locator.click: Timeout 1500ms" (0 lần thành công),
# mỗi lần đứng đúng 1,5 s ngay trong đường gửi mã. Nguyên nhân khả dĩ: Playwright chờ kiểm tra
# actionability của <svg> (ổn định/nhận chuột) mà không bao giờ thỏa. Nay: bấm bỏ qua actionability
# với timeout ngắn, rồi dự phòng bằng JS click; tối đa ~0,5-0,6 s thay vì 1,5 s.
# Tắt (về hành vi cũ) bằng biến môi trường LLWIN_REFRESH_FAST_CLICK=0.
_REFRESH_CLICK_TIMEOUT_MS = 350
_REFRESH_JS_CLICK = """(el) => {
    const fire = (n, type) => n.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true, view: window}));
    const host = el.closest('button,[role="button"],a,div') || el;
    for (const n of (host === el ? [el] : [el, host])) {
        fire(n, 'mousedown'); fire(n, 'mouseup'); fire(n, 'click');
    }
    return true;
}"""


def _refresh_fast_click_enabled() -> bool:
    return str(os.getenv("LLWIN_REFRESH_FAST_CLICK", "1") or "1").strip().lower() not in ("0", "false", "off", "no")


async def _click_refresh_icon(icon) -> bool:
    """Bấm biểu tượng làm mới ảnh captcha, không để Playwright chờ actionability quá lâu."""
    if not _refresh_fast_click_enabled():
        await icon.click(timeout=1500)  # hành vi cũ; lỗi sẽ được bắt ở hàm gọi
        return True
    try:
        await icon.click(timeout=_REFRESH_CLICK_TIMEOUT_MS, force=True)
        return True
    except Exception:
        pass
    try:
        return bool(await asyncio.wait_for(icon.evaluate(_REFRESH_JS_CLICK), timeout=0.5))
    except Exception:
        return False


async def _refresh_llwin_captcha(page, *, debug_dir=None, wait_s: float = 2.0) -> bool:
    try:
        icons = page.locator(f'{GOCAPTCHA["wrapper"]} [class*="gocaptcha-module_iconBlock"] > *')
        if await icons.count() != 2:
            return False
        st0 = await _read_dom_slider_state(page)
        before = hashlib.md5((st0.get("bgDataUrl") or "").encode("utf-8", "ignore")).hexdigest()
        if not await _click_refresh_icon(icons.nth(1)):
            logger.warning("[LLWIN-REFRESH] khong bam duoc nut lam moi — bo qua, khong cho them")
            return False
        started = time.monotonic()
        while time.monotonic() - started < wait_s:
            await asyncio.sleep(0.10)
            st1 = await _read_dom_slider_state(page)
            now = hashlib.md5((st1.get("bgDataUrl") or "").encode("utf-8", "ignore")).hexdigest()
            if now and now != before:
                logger.info("[LLWIN-REFRESH] anh captcha moi sau %.0fms", (time.monotonic() - started) * 1000)
                return True
        return False
    except Exception as exc:
        logger.warning("[LLWIN-REFRESH] loi: %s: %s", type(exc).__name__, exc)
        return False


def _request_window_foreground(user32, hwnd, timeout: float = 0.30) -> bool:
    if user32.GetForegroundWindow() == hwnd:
        return True
    if not user32.SetForegroundWindow(hwnd):
        return user32.GetForegroundWindow() == hwnd
    deadline = time.monotonic() + timeout
    while user32.GetForegroundWindow() != hwnd:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))
    return True


async def _solve_llwin_slider_locked(
    page, session, *, max_attempts: int = 2,
    debug_dir: str | Path | None = None, on_manual_required=None,
) -> bool:
    Config = _slider_config()
    if bool(getattr(Config, "LLWIN_MANUAL_SLIDER_MODE", False)):
        if bool(getattr(Config, "BROWSER_FOREGROUND_ON_SUBMIT", True)):
            await page.bring_to_front()
        if on_manual_required is not None:
            await on_manual_required()
        deadline = asyncio.get_running_loop().time() + 60.0
        while asyncio.get_running_loop().time() < deadline:
            if not await is_llwin_slider_visible(page):
                return True
            await asyncio.sleep(0.5)
        return False
    return await _solve_llwin_slider_playwright(page, session, max_attempts=max_attempts, debug_dir=debug_dir)


async def solve_llwin_slider(
    page, *, max_attempts: int = 2,
    debug_dir: str | Path | None = None, on_manual_required=None,
) -> bool:
    """Giai GoCaptcha slider song song 2 tab o nen, giu ben CDP session, khong gay do man."""
    global _PATCH_LOGGED
    if not _PATCH_LOGGED:
        _PATCH_LOGGED = True
        logger.info(
            "[LLWIN-SLIDER] PATCH verify-grace dang chay | grace=%.1fs (PATCH_MARKER_2026-12-15-llwin-verify-grace)",
            _resolve_verify_grace_s(),
        )
    Config = _slider_config()
    manual_mode = bool(getattr(Config, "LLWIN_MANUAL_SLIDER_MODE", False))
    queued_at = time.perf_counter()
    lock = _LLWIN_SOLVE_LOCKS.get(page)
    if lock is None:
        lock = asyncio.Lock()
        _LLWIN_SOLVE_LOCKS[page] = lock

    async with lock:
        logger.info("[LLWIN-SLIDER-TIMING] phase=lock_wait elapsed_ms=%.1f", (time.perf_counter() - queued_at) * 1000)
        if bool(getattr(Config, "LLWIN_CAPTCHA_FOREGROUND", False)) and not manual_mode:
            front_started = time.perf_counter()
            async with _OS_MOUSE_LOCK:
                raised = await _activate_exact_tab_window(page, "llwincode.com", mouse_locked=True)
            logger.info("[LLWIN-SLIDER-TIMING] phase=foreground active=%s elapsed_ms=%.1f", raised, (time.perf_counter() - front_started) * 1000)
            if not raised and not bool(getattr(Config, "LLWIN_DRAG_WITHOUT_FOREGROUND", True)):
                if on_manual_required is not None:
                    await on_manual_required()
                return False

        session = None if manual_mode else await _get_persistent_cdp_session(page)
        try:
            return await _solve_llwin_slider_locked(
                page, session, max_attempts=max_attempts,
                debug_dir=debug_dir, on_manual_required=on_manual_required,
            )
        except Exception as exc:
            # Neu CDP session cu bi stale sau reload trang -> huy cache de lan sau tao lai
            if session is not None and any(k in type(exc).__name__.lower() or k in str(exc).lower() for k in ("target", "session", "closed", "detached")):
                await _drop_cached_cdp_session(page)
            raise


async def _solve_llwin_slider_playwright(
    page, session, *, max_attempts: int = 2, debug_dir: str | Path | None = None,
) -> bool:
    dbg = Path(debug_dir) if debug_dir else None
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    drag_steps = _resolve_drag_steps()
    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            if not await is_llwin_slider_visible(page):
                return True

        prepare_started = time.perf_counter()
        if not await is_llwin_slider_visible(page):
            try:
                await page.wait_for_selector(GOCAPTCHA["wrapper"], timeout=1500)
            except PlaywrightTimeoutError:
                if attempt > 1:
                    return True
                raise

        try:
            det, png_bytes, pic_box, tile_box, drag_box, bar_box, _frame, bg_fp = await _detect_gap_fast(
                page, debug_dir=debug_dir, max_frames=4, interval_s=0.05
            )
        except RuntimeError as exc:
            if not str(exc).startswith("LLWIN slider gap "):
                raise
            logger.warning("LLWIN gap detection failed attempt=%s/%s: %s", attempt, max_attempts, exc)
            if attempt < max_attempts:
                await _refresh_llwin_captcha(page, debug_dir=debug_dir)
            continue

        logger.info(
            "[LLWIN-SLIDER-TIMING] phase=prepare attempt=%s elapsed_ms=%.1f frames=%s mode=%s",
            attempt, (time.perf_counter() - prepare_started) * 1000, _frame + 1,
            "cdp" if session is not None else "playwright",
        )
        if dbg is not None and png_bytes:
            await asyncio.get_running_loop().run_in_executor(_CV_EXECUTOR, _save_slider_debug, dbg, attempt, png_bytes, det)

        dx_css = float(det.get("dx_css") or 0.0)
        target_tile_x_vp = float(det.get("target_tile_x_vp") or (float(tile_box["x"]) + dx_css))
        if dx_css <= 0:
            logger.warning("LLWIN slider gap dx<=0; thu lai attempt ke tiep")
            continue

        try:
            drag_ms, final_err = await _perform_one_shot_drag(
                page, session,
                pic_box=pic_box, drag_box=drag_box, bar_box=bar_box, tile_box=tile_box,
                dx_css=dx_css, target_tile_x_vp=target_tile_x_vp, steps=drag_steps,
            )
        except Exception as drag_exc:
            if session is not None:
                logger.debug("LLWIN CDP drag loi (%s) — lam moi session CDP", type(drag_exc).__name__)
                await _drop_cached_cdp_session(page)
                session = await _get_persistent_cdp_session(page)
                drag_ms, final_err = await _perform_one_shot_drag(
                    page, session,
                    pic_box=pic_box, drag_box=drag_box, bar_box=bar_box, tile_box=tile_box,
                    dx_css=dx_css, target_tile_x_vp=target_tile_x_vp, steps=drag_steps,
                )
            else:
                raise

        logger.info(
            "[LLWIN-SLIDER-TIMING] phase=drag attempt=%s elapsed_ms=%.1f steps=%s err_px=%.1f",
            attempt, drag_ms, drag_steps, final_err,
        )

        result_started = time.perf_counter()
        outcome = await _wait_drag_outcome_fast(
            page,
            prev_bg_fp=bg_fp,
            start_tile_x=float(tile_box["x"]),
            expected_dx=dx_css,
            timeout_s=1.6,
        )
        ver_ms = (time.perf_counter() - result_started) * 1000.0
        logger.info(
            "[LLWIN-SLIDER-TIMING] phase=verification attempt=%s elapsed_ms=%.1f outcome=%s",
            attempt, ver_ms, outcome,
        )
        if outcome == "timeout":
            grace_s = _resolve_verify_grace_s()
            if grace_s > 0.0 and abs(final_err) <= _LLWIN_VERIFY_GRACE_MAX_ERR_PX:
                grace_started = time.perf_counter()
                outcome = await _wait_drag_outcome_fast(
                    page,
                    prev_bg_fp=bg_fp,
                    start_tile_x=float(tile_box["x"]),
                    expected_dx=dx_css,
                    timeout_s=grace_s,
                )
                logger.info(
                    "[LLWIN-SLIDER-TIMING] phase=verification_grace attempt=%s elapsed_ms=%.1f outcome=%s",
                    attempt, (time.perf_counter() - grace_started) * 1000.0, outcome,
                )
        if outcome == "solved":
            return True
        if outcome in ("refreshed", "reset"):
            if attempt < max_attempts:
                await asyncio.sleep(0.08)
            continue
        if attempt < max_attempts:
            await _refresh_llwin_captcha(page, debug_dir=debug_dir, wait_s=1.2)

    return False