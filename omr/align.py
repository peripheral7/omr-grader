"""방향 보정 + 정합(registration).

용지 특징 (CIS Answer Sheet):
  * 상단 가장자리의 타이밍 마크 52개 (0.2 inch 피치, 세로로 긴 검은 막대)
  * 우하단의 검은 정사각형 앵커 1개
  * 본문은 청록색(cyan) 드롭아웃 잉크로 인쇄

드롭아웃: 픽셀별 max(B,G,R)을 쓰면 청록 인쇄, 빨간 펜, 노란 용지는 모두 밝아지고
흑연, 검정 펜만 어둡게 남는다. 정합과 판독은 모두 이 '드롭아웃 영상'에서 한다.

정합: 첫 타이밍 마크, 마지막 타이밍 마크, 앵커의 3점으로 아핀 변환을 구해
템플릿 좌표계(단위 = 타이밍 피치, 원점 = 첫 타이밍 마크 중심)로 펼친다.
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from .template import SheetTemplate


class AlignError(RuntimeError):
    pass


@dataclass
class Frame:
    """원본(회전 보정 후) 영상에서 찾은 기준점들."""
    rotation: int                 # 적용한 회전 (0/90/180/270, 시계방향)
    timing: np.ndarray            # (N,2) 타이밍 마크 중심 (x,y)
    anchor: np.ndarray            # (2,) 앵커 중심
    pitch_px: float               # 타이밍 마크 평균 간격(px)
    skew_deg: float               # 타이밍 라인 기울기
    clipped: bool = False         # 위가 잘린 타이밍 마크로 정합함 (2차 시도)


def dropout(img_bgr: np.ndarray) -> np.ndarray:
    """청록/빨강 잉크를 제거한 회색조 영상 (어두울수록 마킹). 화소마다 max(B, G, R)."""
    b, g, r = cv2.split(img_bgr)
    return cv2.max(cv2.max(b, g), r)


def percentile_u8(v: np.ndarray, q: float) -> float:
    """np.percentile(v, q) 과 같은 값. 8비트 영상은 값이 256가지뿐이라 줄 세우지 않고 개수만 센다."""
    n = np.cumsum(cv2.calcHist([v], [0], None, [256], [0, 256]).ravel().astype(np.int64))
    pos = (v.size - 1) * (q / 100)
    i = int(pos)
    a, b = (int(np.searchsorted(n, k, side="right")) for k in (i, min(i + 1, v.size - 1)))
    t = pos - i
    return a + (b - a) * t if t < 0.5 else b - (b - a) * (1 - t)


_ROTATIONS = {
    0: None,
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


def _rotate(img: np.ndarray, deg: int) -> np.ndarray:
    code = _ROTATIONS[deg]
    return img if code is None else cv2.rotate(img, code)


DARK = 110   # 기본 '검정' 기준. 판독 실패 시 다른 값으로 재시도한다 (scan.read_robust)


def _dark_mask(v: np.ndarray, thr: int = DARK) -> np.ndarray:
    # 인쇄 기준점은 매우 진한 검정이므로 고정 임계값이 안정적이다.
    return (v < thr).astype(np.uint8)


def _find_timing(v: np.ndarray, tpl: SheetTemplate, thr: int = DARK,
                 clipped: bool = False) -> tuple[np.ndarray, float] | None:
    """clipped=True: 용지가 기울어 스캔 가장자리에 타이밍 마크 윗부분이 잘린 경우.
    잘린 막대(위끝이 띠의 가장 위에 붙은 것)는 짧아도 받아들이고, 중심은 잘리지 않은
    아래끝에서 막대 높이의 절반만큼 올린 위치로 잡는다. 기본 판독이 실패했을 때만 쓴다."""
    h, w = v.shape
    band = _dark_mask(v[: int(h * 0.12)], thr)
    n, _, stats, cents = cv2.connectedComponentsWithStats(band, connectivity=8)
    # 예상 크기: 폭 ~0.27 피치, 높이 ~0.75 피치. 피치 ≈ 용지폭/58
    est_pitch = w / 58.0
    min_h = 0.12 if clipped else 0.45
    cand = []
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if not (0.12 * est_pitch < bw < 0.6 * est_pitch):
            continue
        if not (min_h * est_pitch < bh < 1.2 * est_pitch):
            continue
        if area < 0.6 * bw * bh:      # 막대는 꽉 차 있어야 함
            continue
        cand.append((cents[i][0], cents[i][1], y, bh))
    if len(cand) < tpl.n_timing * 0.8:
        return None
    if clipped:
        c = np.array(cand, float)
        top = c[:, 2].min()
        if top > 1.5 * est_pitch:          # 스캔 가장자리(맨 위) 가까이가 아니면 잘린 경우가 아님
            return None
        cut = c[:, 2] <= top + 1            # 잘린 막대는 위끝이 한 줄(가장자리)에 가지런하다
        full = c[~cut, 3] if (~cut).any() else c[:, 3]
        bar_h = float(full.max())
        # 짧은 막대는 가장자리에 잘린 것만 허용
        keep = cut | (c[:, 3] > 0.45 * est_pitch)
        c = c[keep]
        c[:, 1] = c[:, 2] + c[:, 3] - bar_h / 2   # 아래끝 기준 중심
        cand = [row[:2] for row in c]
    else:
        cand = [row[:2] for row in cand]
    pts = np.array(sorted(cand, key=lambda c: c[0]))
    # 같은 높이 띠에 있는 것만 남김 (중앙값 기준)
    ymed = np.median(pts[:, 1])
    pts = pts[np.abs(pts[:, 1] - ymed) < 0.8 * est_pitch]
    if len(pts) != tpl.n_timing:
        return None
    d = np.diff(pts[:, 0])
    pitch = float(d.mean())
    if d.std() > 0.08 * pitch:        # 간격이 고르지 않으면 실패로 간주
        return None
    return pts, pitch


def _find_anchor(v: np.ndarray, timing: np.ndarray, pitch: float, thr: int = DARK) -> np.ndarray | None:
    mask = _dark_mask(v, thr)
    n, _, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
    best, best_score = None, -1e9
    x_last = timing[-1, 0]
    for i in range(1, n):
        x, y, bw, bh, area = stats[i]
        if not (0.4 * pitch < bw < 0.9 * pitch and 0.4 * pitch < bh < 0.9 * pitch):
            continue
        if abs(bw - bh) > 0.2 * pitch:
            continue
        if area < 0.88 * bw * bh:      # 정사각형은 꽉 참 (원형 마킹은 ~0.78)
            continue
        cx, cy = cents[i]
        if cx < x_last - 3 * pitch:    # 오른쪽 끝 부근만
            continue
        score = cy                      # 가장 아래쪽
        if score > best_score:
            best, best_score = np.array([cx, cy]), score
    return best


def locate(img_bgr: np.ndarray, tpl: SheetTemplate, dark: int = DARK) -> tuple[np.ndarray, Frame]:
    """4방향 회전을 시도해 타이밍 마크와 앵커가 모두 맞는 방향을 찾는다.

    Returns: (회전 보정된 BGR 영상, Frame)
    """
    h, w = img_bgr.shape[:2]
    # 가로형 용지이므로 세로 페이지면 90/270 먼저 시도
    order = (90, 270, 0, 180) if h > w else (0, 180, 90, 270)
    # 1차: 기존 기준 그대로. 모든 방향이 실패했을 때만 2차(위가 잘린 타이밍 마크 허용).
    for clipped, deg in [(False, d) for d in order] + [(True, d) for d in order]:
        img = _rotate(img_bgr, deg)
        if img.shape[1] < img.shape[0]:
            continue
        v = dropout(img)
        found = _find_timing(v, tpl, dark, clipped)
        if found is None:
            continue
        timing, pitch = found
        anchor = _find_anchor(v, timing, pitch, dark)
        if anchor is None:
            continue
        # 앵커는 타이밍 라인보다 충분히 아래에 있어야 한다
        if anchor[1] - timing[:, 1].mean() < 20 * pitch:
            continue
        dx, dy = timing[-1] - timing[0]
        return img, Frame(deg, timing, anchor, pitch, float(np.degrees(np.arctan2(dy, dx))), clipped)
    raise AlignError("타이밍 마크 52개 또는 우하단 앵커를 찾지 못했습니다 (용지 종류/스캔 상태 확인)")


def warp(img_bgr: np.ndarray, frame: Frame, tpl: SheetTemplate, scale: float) -> np.ndarray:
    """템플릿 좌표계로 펼친 영상. 픽셀 = tpl.origin_px + 단위좌표 * scale."""
    src = np.float32([frame.timing[0], frame.timing[-1], frame.anchor])
    dst = np.float32([tpl.to_px(p, scale) for p in
                      ((0.0, 0.0), (tpl.n_timing - 1.0, 0.0), tpl.anchor)])
    M = cv2.getAffineTransform(src, dst)
    W, H = tpl.canvas_px(scale)
    return cv2.warpAffine(img_bgr, M, (W, H), flags=cv2.INTER_LINEAR,
                          borderValue=(255, 255, 255))


def frame_units(frame: Frame) -> dict:
    """캘리브레이션용: 유사변환 기준으로 앵커의 단위좌표를 계산."""
    t0, t1 = frame.timing[0], frame.timing[-1]
    ex = (t1 - t0) / np.linalg.norm(t1 - t0)
    ey = np.array([-ex[1], ex[0]])
    unit = np.linalg.norm(t1 - t0) / (len(frame.timing) - 1)
    a = frame.anchor - t0
    return {"anchor": (float(a @ ex / unit), float(a @ ey / unit)), "unit_px": float(unit)}
