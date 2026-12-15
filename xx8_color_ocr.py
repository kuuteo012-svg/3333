"""OCR lưới ô mã XX8 / XX88 KHÔNG phụ thuộc màu chữ và màu khung. Chỉ cần ~15 giây đầu video.

Nguyên lý (mọi bước đều không dùng ngưỡng màu/sắc độ):
  1. GIẢI MÃ TUẦN TỰ: cap.grab() liên tục, chỉ retrieve() mỗi ~0.33s. (Seek từng khung chậm gấp ~3 lần
     vì phải nhảy keyframe; grab tuần tự ~160 fps.)
  2. TÌM LƯỚI: ruột ô trống = vùng PHẲNG (gradient Lab chuẩn hoá theo bách phân vị 99) có hình chữ nhật
     tỉ lệ 2..6.5. Hợp nhất quan sát qua vài khung (hàng đang gõ chữ lộ ra ở khung khác).
  3. TÁCH MỰC: nền "ô trống" = TRUNG VỊ KHÔNG GIAN của tất cả ô trong cùng khung (đa số ô đang trống)
     -> ΔE(Lab) so với nền đó = bản đồ mực, bất biến với màu chữ / màu khung / nền.
  4. CHỜ ỔN ĐỊNH: ô chỉ được đọc khi diện tích mực đủ lớn và ngừng thay đổi (hết hiệu ứng gõ chữ).
  5. ĐỌC 3 GÓC NHÌN (mực xám, crop gốc, nhị phân) -> bỏ phiếu THEO TỪNG VỊ TRÍ KÝ TỰ, rồi bỏ phiếu liên khung.
  6. CHUẨN HOÁ: XX8 -> 8 ký tự [A-Za-z0-9], không có số 0 (0 -> O).
     XX88 -> chỉ nhận chuỗi có ký tự đặc biệt, xoá sạch dấu rồi mới trả.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

import cv2
import numpy as np

Recognizer = Callable[[list], list]  # list[BGR image] -> list[(text, conf)]

_NON_ALNUM = re.compile(r"[^A-Za-z0-9]+")


# ----------------------------------------------------------------------------------------- profiles
@dataclass(frozen=True)
class Profile:
    name: str
    max_sec: float = 15.0
    code_len: tuple[int, int] = (8, 8)
    expect_cells: int = 20
    require_special: bool = False
    zero_to_O: bool = False
    sample_step_sec: float = 1 / 3
    min_conf: float = 0.72
    cell_hw: tuple[int, int] = (72, 256)     # (h, w) chuẩn hoá của một ô


XX8 = Profile("xx8", code_len=(8, 8), expect_cells=20, zero_to_O=True)
XX88 = Profile("xx88", code_len=(6, 10), expect_cells=10, require_special=True)
_SPECIAL = set("#$%&*@=?!+~^.,;:/_-|\\")


def normalize(text: str, p: Profile) -> str:
    text = (text or "").strip()
    if p.require_special and not any(ch in _SPECIAL for ch in text):
        return ""
    s = _NON_ALNUM.sub("", text)
    if p.zero_to_O:
        s = s.replace("0", "O")
    lo, hi = p.code_len
    return s if lo <= len(s) <= hi else ""


# ----------------------------------------------------------------------------------------- recognizer
def build_default_recognizer() -> Recognizer:
    """Bọc RapidOCR (rec-only) cho cả rapidocr>=3 lẫn rapidocr_onnxruntime 1.x."""
    try:
        from rapidocr_onnxruntime import RapidOCR  # 1.x
        eng = RapidOCR()

        def rec(images):
            rows = []
            for im in images:
                try:
                    out, _ = eng(im, use_det=False, use_cls=False, use_rec=True)
                    rows.append((str(out[0][0]).strip(), float(out[0][1])) if out else ("", 0.0))
                except Exception:
                    rows.append(("", 0.0))
            return rows
        return rec
    except ImportError:
        from rapidocr import RapidOCR  # 3.x
        eng = RapidOCR()

        def rec(images):
            rows = []
            for im in images:
                try:
                    o = eng(im, use_det=False, use_cls=False, use_rec=True)
                    t, s = list(getattr(o, "txts", []) or []), list(getattr(o, "scores", []) or [])
                    rows.append((str(t[0]).strip(), float(s[0])) if t else ("", 0.0))
                except Exception:
                    rows.append(("", 0.0))
            return rows
        return rec


# ----------------------------------------------------------------------------------------- lattice
def _grad_norm(small):
    lab = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32), (0, 0), 0.8)
    g = np.maximum.reduce([np.hypot(cv2.Sobel(lab[..., k], cv2.CV_32F, 1, 0, ksize=3),
                                    cv2.Sobel(lab[..., k], cv2.CV_32F, 0, 1, ksize=3)) for k in range(3)])
    return g / (np.percentile(g, 99) + 1e-6)


def _blobs(g, thr, W, H):
    flat = (g < thr).astype(np.uint8) * 255
    flat = cv2.morphologyEx(flat, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    n, _, st, _ = cv2.connectedComponentsWithStats(flat, 8)
    out = []
    for i in range(1, n):
        x, y, bw, bh, a = (int(v) for v in st[i])
        if 0.07 <= bw / W <= 0.24 and 0.03 <= bh / H <= 0.12 and 2.0 <= bw / bh <= 6.5 and a / (bw * bh) >= 0.70:
            out.append((x, y, bw, bh))
    return out


def _best_cluster(blobs):
    best = []
    for b in blobs:
        cl = [c for c in blobs if abs(c[2] - b[2]) <= max(4, b[2] * .12) and abs(c[3] - b[3]) <= max(3, b[3] * .12)]
        if len(cl) > len(best):
            best = cl
    return best


def detect_empty_pills(frame, width=480):
    fh, fw = frame.shape[:2]
    s = width / float(fw)
    small = cv2.resize(frame, (width, int(round(fh * s))), interpolation=cv2.INTER_AREA)
    g = _grad_norm(small)
    H, W = g.shape
    cands = [_best_cluster(_blobs(g, t, W, H)) for t in (0.05, 0.08, 0.12, 0.18, 0.26, 0.38)]
    top = max(len(c) for c in cands)
    if top < 2:
        return []
    ok = [c for c in cands if len(c) >= max(2, .9 * top)]
    best = max(ok, key=lambda c: float(np.median([b[2] * b[3] for b in c])))
    inv = 1.0 / s
    return [((x + w / 2) * inv, (y + h / 2) * inv, w * inv, h * inv) for x, y, w, h in best]


def _cluster_1d(vals, tol, min_support=0.10):
    """Gom 1-D; bỏ cụm có số lần quan sát < min_support * cụm mạnh nhất (loại ô nhiễu lẻ)."""
    groups: list[list[float]] = []
    for v in sorted(vals):
        if groups and abs(v - groups[-1][-1]) <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    top = max(len(g) for g in groups)
    return [float(np.median(g)) for g in groups if len(g) >= min_support * top]


class LatticeTracker:
    def __init__(self):
        self.obs: list = []
        self.boxes: list[tuple[int, int, int, int]] = []
        self.shape = (0, 0)

    def update(self, frame):
        self.obs += detect_empty_pills(frame)
        if not self.obs:
            return self.boxes
        w = float(np.median([o[2] for o in self.obs]))
        h = float(np.median([o[3] for o in self.obs]))
        xs = _cluster_1d([o[0] for o in self.obs], w * .30)
        ys = _cluster_1d([o[1] for o in self.obs], h * .30)
        self.boxes = [(int(round(x - w / 2)), int(round(y - h / 2)), int(round(x + w / 2)), int(round(y + h / 2)))
                      for y in ys for x in xs]
        self.shape = (len(ys), len(xs))
        return self.boxes


# ----------------------------------------------------------------------------------------- reader
@dataclass
class CellState:
    prev_ink: float = 0.0
    stable: int = 0
    frame_reads: list = field(default_factory=list)   # [(string, per_pos_conf list, agree)]
    code: str = ""
    conf: float = 0.0


def _to48(im):
    if im.ndim == 2:
        im = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR)
    h, w = im.shape[:2]
    s = 48.0 / h
    return cv2.resize(im, (max(16, int(round(w * s))), 48), interpolation=cv2.INTER_CUBIC if s > 1 else cv2.INTER_AREA)


def _tight(img, mask, px=8, py=6):
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return None
    x0, x1 = max(0, xs.min() - px), min(img.shape[1], xs.max() + 1 + px)
    y0, y1 = max(0, ys.min() - py), min(img.shape[0], ys.max() + 1 + py)
    return img[y0:y1, x0:x1]


def _fuse(cands: list[tuple[str, float]], length: int | None):
    """Bỏ phiếu theo từng vị trí ký tự giữa các ứng viên cùng độ dài; trả (chuỗi, conf_từng_vị_trí, độ_đồng_thuận)."""
    if not cands:
        return "", [], 0.0
    if length is None:
        length = max(set(len(c[0]) for c in cands), key=lambda L: sum(cf for t, cf in cands if len(t) == L))
    same = [(t, cf) for t, cf in cands if len(t) == length]
    if not same:
        return "", [], 0.0
    out, confs, agree = [], [], 0
    for i in range(length):
        score: dict[str, float] = {}
        for t, cf in same:
            score[t[i]] = score.get(t[i], 0.0) + cf
        ch = max(score, key=score.get)
        votes = sum(1 for t, _ in same if t[i] == ch)
        out.append(ch)
        confs.append(score[ch] / len(same))
        agree += votes >= max(2, (len(same) + 1) // 2) if len(same) > 1 else 1
    return "".join(out), confs, agree / length


class ColorAgnosticGridReader:
    def __init__(self, recognize: Recognizer, profile: Profile = XX8):
        self.rec = recognize
        self.p = profile
        self.tracker = LatticeTracker()
        self.cells: dict[int, CellState] = {}
        self.frames_seen = 0

    # -- mực ---------------------------------------------------------------------------------------
    def _crops(self, frame):
        h, w = self.p.cell_hw
        fh, fw = frame.shape[:2]
        out = []
        for x0, y0, x1, y1 in self.tracker.boxes:
            x0, y0, x1, y1 = max(0, x0), max(0, y0), min(fw, x1), min(fh, y1)
            if x1 - x0 < 16 or y1 - y0 < 8:
                out.append(np.zeros((h, w, 3), np.uint8)); continue
            out.append(cv2.resize(frame[y0:y1, x0:x1], (w, h), interpolation=cv2.INTER_AREA))
        return out

    @staticmethod
    def _ink(crops):
        lab = np.stack([cv2.cvtColor(c, cv2.COLOR_BGR2LAB) for c in crops]).astype(np.float32)
        tmpl = np.median(lab, axis=0)                       # nền ô trống (trung vị không gian)
        return np.sqrt(((lab - tmpl) ** 2).sum(-1))         # ΔE76

    # -- xử lý một khung ---------------------------------------------------------------------------
    def feed(self, frame) -> list[tuple[int, str, float]]:
        """Trả về các ô vừa được xác nhận ở khung này: [(idx, code, conf)]."""
        self.frames_seen += 1
        if self.frames_seen <= 6 or len(self.tracker.boxes) < self.p.expect_cells:
            self.tracker.update(frame)
        if len(self.tracker.boxes) < 2:
            return []
        crops = self._crops(frame)
        d = self._ink(crops)
        H, W = d.shape[1:]
        inner = d[:, 6:-6, 14:-14]
        frac = (inner > 25).mean(axis=(1, 2))
        ready, imgs, owner = [], [], []
        for i in range(len(crops)):
            st = self.cells.setdefault(i, CellState())
            stable = abs(frac[i] - st.prev_ink) < 0.015 and frac[i] > 0.08
            st.stable = st.stable + 1 if stable else 0
            st.prev_ink = float(frac[i])
            if st.code or st.stable < 1:
                continue
            dk = d[i]
            otsu = cv2.threshold(np.clip(dk * 4, 0, 255).astype(np.uint8), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[0]
            m = dk > max(14, otsu / 4)
            m[:3] = m[-3:] = False
            m[:, :6] = m[:, -6:] = False
            if m.sum() < 60:
                continue
            A = 255 - np.clip(dk / (np.percentile(dk[m], 90) + 1e-6) * 255, 0, 255).astype(np.uint8)
            views = (_tight(A, m), _tight(crops[i], m), _tight(np.where(m, 0, 255).astype(np.uint8), m))
            if any(v is None for v in views):
                continue
            for v in views:
                imgs.append(_to48(v)); owner.append(i)
        if not imgs:
            return []
        rows = self.rec(imgs)
        if isinstance(rows, tuple):          # adapter của bot trả (rows, elapsed)
            rows = rows[0]
        per_cell: dict[int, list[tuple[str, float]]] = {}
        for i, (txt, cf) in zip(owner, rows):
            s = normalize(txt, self.p)
            if s and cf >= self.p.min_conf:
                per_cell.setdefault(i, []).append((s, cf))
        newly = []
        for i, cands in per_cell.items():
            st = self.cells[i]
            s, confs, agree = _fuse(cands, None)
            if not s:
                continue
            st.frame_reads.append((s, confs, agree))
            done = self._maybe_confirm(st)
            if done:
                newly.append((i, st.code, st.conf))
        return newly

    def _maybe_confirm(self, st: CellState) -> bool:
        last = st.frame_reads[-1]
        # Cả 3 góc nhìn trùng hoàn toàn và conf cao -> chốt ngay (một khung là đủ)
        if last[2] >= 0.999 and min(last[1]) >= 0.90 and len(last[0]) >= self.p.code_len[0]:
            st.code, st.conf = last[0], min(last[1]); return True
        # Hai khung khác thời điểm cho cùng chuỗi -> chốt
        strs = [r[0] for r in st.frame_reads]
        if strs.count(last[0]) >= 2:
            st.code, st.conf = last[0], float(np.mean([r[1] for r in st.frame_reads if r[0] == last[0]][0]))
            return True
        return False

    def finalize(self) -> dict[int, tuple[str, float]]:
        """Ô chưa chốt: gộp phiếu từng vị trí qua mọi khung đã đọc (best effort)."""
        out = {}
        for i, st in self.cells.items():
            if st.code:
                out[i] = (st.code, st.conf)
            elif st.frame_reads:
                cands = [(s, float(np.mean(c))) for s, c, _ in st.frame_reads]
                s, confs, agree = _fuse(cands, None)
                if s:
                    out[i] = (s, float(np.mean(confs)) * (0.5 + 0.5 * agree))
        return out

    @property
    def done(self) -> bool:
        return sum(1 for s in self.cells.values() if s.code) >= self.p.expect_cells


# ----------------------------------------------------------------------------------------- video
def scan_video(path: str, profile: Profile = XX8, recognize: Recognizer | None = None, verbose=False):
    """Quét ≤ profile.max_sec giây đầu. Trả (codes_theo_ô, codes_duy_nhất_giữ_thứ_tự, thống_kê)."""
    recognize = recognize or build_default_recognizer()
    reader = ColorAgnosticGridReader(recognize, profile)
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    hop = max(1, int(round(fps * profile.sample_step_sec)))
    limit = int(profile.max_sec * fps)
    t0, i = time.time(), 0
    while i < limit and cap.grab():
        if i % hop == 0:
            ok, fr = cap.retrieve()
            if ok:
                for idx, code, cf in reader.feed(fr):
                    if verbose:
                        print(f"  t={i / fps:5.2f}s  ô {idx:2d} -> {code}  ({cf:.2f})")
                if reader.done:
                    break
        i += 1
    cap.release()
    per_cell = reader.finalize()
    seen, uniq = set(), []
    for idx in sorted(per_cell):
        c = per_cell[idx][0]
        if c not in seen:
            seen.add(c); uniq.append(c)
    return per_cell, uniq, {"sec_video": round(i / fps, 2), "sec_cpu": round(time.time() - t0, 2),
                            "cells": len(reader.tracker.boxes), "confirmed": sum(1 for s in reader.cells.values() if s.code)}


if __name__ == "__main__":
    import sys
    pf = XX88 if (len(sys.argv) > 2 and sys.argv[2].lower() == "xx88") else XX8
    cells, uniq, info = scan_video(sys.argv[1], pf, verbose=True)
    print(info)
    for k, v in sorted(cells.items()):
        print(k, v[0], round(v[1], 2))
    print("UNIQUE:", uniq)
