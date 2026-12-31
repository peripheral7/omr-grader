"""2단계 정밀 정합: 각 OMR 영역(표)의 실제 테두리·구분선을 검출한다.

이 용지의 표 선은 청록 잉크다. 청록 = R 흡수, G/B 반사 → (G - R)이 크다.
흑연/검정 펜(G≈R), 빨간 펜(R>G), 수정테이프(흰색)는 이 마스크에 나타나지 않으므로
마킹이 선 위에 겹쳐도 선 검출에 영향을 거의 주지 않는다.

영역마다 4개의 선(left/right/top/bottom)을 찾되, 각 선을 두 구간(상/하 또는 좌/우)으로
나눠 따로 재서 '기울어진 직선'으로 모델링한다. 네 직선의 교점이 격자 사각형(Quad)이며
버블 좌표는 이 사각형 안의 비율(fx, fy)을 쌍선형 보간해서 얻는다.
→ 전역 정합에 잔여 오차(회전·축척·용지 늘어남)가 있어도 영역별로 흡수된다.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

LINE_WIN = 0.6        # 선 검색 반경 (단위)
MIN_STRENGTH = 0.35   # 선 길이 대비 청록 픽셀 비율 최소값


def cyan_mask(canvas_bgr: np.ndarray) -> np.ndarray:
    """청록 화소 = 1, 나머지 = 0 (uint8). 빼기는 0 에서 멈추므로 G < R 인 화소도 0 이다."""
    return (cv2.subtract(cv2.extractChannel(canvas_bgr, 1), cv2.extractChannel(canvas_bgr, 2)) > 40).view(np.uint8)


@dataclass
class Line:
    """수직선: x = a + b*y,  수평선: y = a + b*x  (canvas px)."""
    vertical: bool
    a: float
    b: float
    strength: float
    found: bool

    def at(self, t: float) -> float:
        return self.a + self.b * t


@dataclass
class Quad:
    tl: np.ndarray
    tr: np.ndarray
    bl: np.ndarray
    br: np.ndarray
    lines: dict = field(default_factory=dict)
    ok: bool = True
    notes: list[str] = field(default_factory=list)

    def point(self, fx: float, fy: float) -> tuple[float, float]:
        top = self.tl + (self.tr - self.tl) * fx
        bot = self.bl + (self.br - self.bl) * fx
        p = top + (bot - top) * fy
        return float(p[0]), float(p[1])


def _peak(profile: np.ndarray, center: int, win: int) -> tuple[float, float]:
    lo, hi = max(center - win, 0), min(center + win + 1, len(profile))
    seg = profile[lo:hi]
    if seg.size == 0:
        return float(center), 0.0
    i = int(np.argmax(seg))
    # 무게중심으로 서브픽셀 위치
    j0, j1 = max(i - 2, 0), min(i + 3, len(seg))
    w = seg[j0:j1]
    pos = lo + (j0 + (np.arange(len(w)) * w).sum() / w.sum() if w.sum() > 0 else i)
    return float(pos), float(seg[i])


def _measure_line(mask: np.ndarray, vertical: bool, expected: float,
                  span: tuple[float, float], win: int) -> Line:
    """span(px) 구간을 반으로 나눠 두 지점에서 선 위치를 재고 직선으로 맞춘다."""
    s0, s1 = int(span[0]), int(span[1])
    mid = (s0 + s1) // 2
    pts, strengths = [], []
    n = mask.shape[1 if vertical else 0]
    c = int(round(expected))
    w = slice(max(c - win, 0), max(min(c + win + 1, n), 0))      # _peak 이 보는 곳만 더한다
    for a, b in ((s0, mid), (mid, s1)):
        sub = mask[a:b, w] if vertical else mask[w, a:b]
        prof = np.zeros(n, np.float32)
        prof[w] = sub.sum(axis=0 if vertical else 1, dtype=np.int64)
        pos, val = _peak(prof, int(round(expected)), win)
        pts.append(((a + b) / 2.0, pos))
        strengths.append(val / max(b - a, 1))
    st = float(min(strengths))
    (t0, p0), (t1, p1) = pts
    if st < MIN_STRENGTH or abs(p1 - p0) > win:   # 신뢰 불가 → 예상 위치 사용
        return Line(vertical, float(expected), 0.0, st, False)
    slope = (p1 - p0) / (t1 - t0)
    return Line(vertical, p0 - slope * t0, slope, st, True)


def _intersect(v: Line, h: Line) -> np.ndarray:
    # x = va + vb*y, y = ha + hb*x  → 고정점 반복 (기울기 작음)
    x = v.a
    for _ in range(4):
        y = h.at(x)
        x = v.at(y)
    return np.array([x, h.at(x)])


def detect_quad(mask: np.ndarray, region: dict, to_px, scale: float) -> Quad:
    """region['lines'] = {left,right,top,bottom} 예상 위치(단위)."""
    L = region["lines"]
    win = int(LINE_WIN * scale)
    x_l, y_t = to_px((L["left"], L["top"]), scale)
    x_r, y_b = to_px((L["right"], L["bottom"]), scale)
    inset = 0.4 * scale
    lines = {
        "left":   _measure_line(mask, True,  x_l, (y_t + inset, y_b - inset), win),
        "right":  _measure_line(mask, True,  x_r, (y_t + inset, y_b - inset), win),
        "top":    _measure_line(mask, False, y_t, (x_l + inset, x_r - inset), win),
        "bottom": _measure_line(mask, False, y_b, (x_l + inset, x_r - inset), win),
    }
    q = Quad(_intersect(lines["left"], lines["top"]), _intersect(lines["right"], lines["top"]),
             _intersect(lines["left"], lines["bottom"]), _intersect(lines["right"], lines["bottom"]),
             lines)
    missing = [k for k, ln in lines.items() if not ln.found]
    if missing:
        q.notes.append("선 미검출(예상 위치 사용): " + ",".join(missing))
    # 크기 검증: 예상 대비 ±4% 벗어나면 신뢰하지 않음
    ew, eh = x_r - x_l, y_b - y_t
    w = np.linalg.norm(q.tr - q.tl)
    h = np.linalg.norm(q.bl - q.tl)
    if abs(w / ew - 1) > 0.04 or abs(h / eh - 1) > 0.04:
        q.notes.append(f"영역 크기 이상 (w {w/ew:.3f}, h {h/eh:.3f}) → 예상 좌표로 대체")
        q.tl, q.tr = np.array([x_l, y_t]), np.array([x_r, y_t])
        q.bl, q.br = np.array([x_l, y_b]), np.array([x_r, y_b])
        q.ok = False
    elif len(missing) >= 2:
        q.ok = False
    return q
