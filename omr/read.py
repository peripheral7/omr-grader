"""버블 판독 + 판정.

처리 순서
  1. 전역 정합  : 타이밍 마크 52개 + 앵커 → 방향/기울기 보정, 템플릿 좌표계로 펼침 (align.py)
  2. 영역 검출  : 학번 표, 답안 블록 4개의 실제 테두리 선을 찾아 격자 사각형 결정 (regions.py)
  3. 버블 샘플링: 격자 안 비율 좌표 → 원형 ROI → 채움 비율
  4. 판정       : 시트 단위 적응형 임계값 + 상대 비교

점수(fill): 버블 원 안에서 '용지 밝기의 62% 미만'인 픽셀 비율 (0~1).
  드롭아웃 영상(max(B,G,R)) 기준이므로 밝은 색(청록 인쇄, 밝은 빨간 펜, 수정테이프)은 사라진다.
  어두운 갈색·적갈색 펜은 max(B,G,R)로는 검정처럼 어두워서, 따로 '붉은 잉크'를 걸러낸다
  (Params.red_px · red_frac 참고). 파란·남색 펜은 스캐너가 검정 마킹도 청록 쪽으로 틀어 찍어 색만으로는
  검정과 안전하게 가를 수 없으므로 거르지 않는다(검정을 놓치는 것이 더 나쁘다).
  버블 원 밖(문항번호 칸 등)의 표시는 샘플링 영역 밖이므로 무시된다.
상태:
  OK     하나만 임계값 이상, 2등과 차이 충분
  BLANK  모두 약함 (무응답)
  MULTI  둘 이상이 임계값 이상 → 중복 (채점 시 오답 처리)
  AMBIG  최고값이 경계 구간이거나 2등과 차이가 작음(지운 흔적 등) → 사람 검토
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

import cv2
import numpy as np

from .align import AlignError, _rotate, dropout, locate, percentile_u8, warp
from .regions import Quad, cyan_mask, detect_quad  # noqa: F401
from .template import Region, SheetTemplate

SCALE = 40.0  # 펼친 영상의 px/단위 (= 200 dpi)


@dataclass
class Params:
    thr_min: float = 0.25        # 적응형 임계값 하한
    thr_max: float = 0.55        # 적응형 임계값 상한
    thr_default: float = 0.40    # 마킹이 거의 없을 때
    ambig_band: float = 0.10     # 임계값 ± band 는 경계 구간
    min_gap: float = 0.20        # 1등-2등 최소 차이
    dark_ratio: float = 0.62     # 용지 밝기 대비 '어두운 픽셀' 기준
    search: float = 0.08         # 버블 위치 미세탐색 반경(단위). 0이면 끔
    # 붉은 잉크(빨강·갈색·적갈색 펜) 거르기. 붉은 정도 = R - max(G, B) 를 그 장의 '인쇄 검정'
    # (타이밍 마크·앵커)의 붉은 정도와 비교한다 → 스캐너가 장 전체를 붉게 틀어 찍어도 검정이 붉게 보이지 않는다.
    #   실측(2026-2 ECON2 EXAM2 86장, 검정 마킹 2,808칸): 인쇄 검정 기준 -2~-1. 한 칸의 어두운 픽셀 중
    #   기준보다 25 이상 붉은 픽셀은 최대 19%. 갈색 펜 마킹은 100%(기준보다 +48).
    #   → 한 칸의 60% 이상이 붉을 때만 '붉은 잉크 칸'으로 보고 붉은 픽셀을 뺀다. 검정이 주인 칸은 그대로.
    red_px: int = 25             # 픽셀이 '붉다'고 볼, 인쇄 검정보다 더 붉은 정도
    red_frac: float = 0.60       # 칸의 어두운 픽셀 중 붉은 픽셀이 이 비율 이상이면 붉은 잉크 칸


@dataclass
class RowResult:
    status: str                  # OK | BLANK | MULTI | AMBIG
    choice: int | None           # 선택값 (q: 1~5, id: 0~9)
    marked: list[int] = field(default_factory=list)
    scores: list[float] = field(default_factory=list)


def _circle_offsets(r: float) -> tuple[np.ndarray, np.ndarray]:
    R = int(np.ceil(r))
    yy, xx = np.mgrid[-R:R + 1, -R:R + 1]
    m = xx ** 2 + yy ** 2 <= r ** 2
    return yy[m], xx[m]


class Reader:
    def __init__(self, tpl: SheetTemplate, params: Params | None = None):
        self.tpl = tpl
        self.p = params or Params()
        self._dy, self._dx = _circle_offsets(tpl.bubble_radius * SCALE)

    # ---------------- 저수준 ----------------
    def _spots(self, points: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
        """버블마다 읽을 화소 번호 (버블, 미세탐색 자리, 원 안 화소). points = 버블 중심 (x, y)."""
        s = int(round(self.p.search * SCALE))
        steps = np.array([(0, 0)] if s == 0 else [(dx, dy) for dx in (-s, 0, s) for dy in (-s, 0, s)])
        H, W = shape
        c = np.rint(points).astype(np.int64)[:, None, :] + steps[None]
        ys = np.clip(c[..., 1, None] + self._dy, 0, H - 1)
        xs = np.clip(c[..., 0, None] + self._dx, 0, W - 1)
        return ys * W + xs

    @staticmethod
    def _best_fill(on: np.ndarray) -> np.ndarray:
        """(버블, 자리, 화소) 참/거짓 → 버블마다 가장 많이 찬 자리의 비율. 개수 ÷ 화소 수를 float32 로 낸다(전과 같은 값)."""
        best = np.count_nonzero(on, axis=2).max(axis=1)
        return (best.astype(np.float32) / np.float32(on.shape[2])).astype(np.float64)

    def _scores(self, canvas: np.ndarray, dark_b: np.ndarray, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """버블마다 (채움 비율, 컬러 펜이라 마킹으로 치지 않았는지)."""
        p = self.p
        at = self._spots(points, dark_b.shape)
        dark = dark_b.ravel()[at]
        fill = self._best_fill(dark)
        some = np.flatnonzero(fill > 0)
        px = canvas.reshape(-1, 3)[at[some]].astype(np.int16)
        redness = px[..., 2] - np.maximum(px[..., 0], px[..., 1])
        red = dark[some] & (redness >= self._black_redness(canvas, dark_b) + p.red_px)
        ink = ~(self._best_fill(red) < p.red_frac * fill[some])       # 붉은 잉크 칸: 붉은 픽셀을 빼고 다시
        color = np.zeros(len(points), bool)
        color[some[ink]] = fill[some[ink]] >= p.thr_min - p.ambig_band
        fill[some[ink]] = self._best_fill(dark[some[ink]] & ~red[ink])
        return fill, color

    def _black_redness(self, canvas: np.ndarray, dark_b: np.ndarray) -> float:
        """이 장의 인쇄 검정(타이밍 마크 줄 + 앵커)의 붉은 정도 중앙값 = 스캐너가 찍은 '검정'의 색.
        기준 픽셀이 너무 적으면(가장자리가 잘린 스캔 등) 0(중립)으로 본다."""
        tpl, H, W = self.tpl, *dark_b.shape
        boxes = [((-0.5, -0.45), (tpl.n_timing - 0.5, 0.45)),
                 ((tpl.anchor[0] - 0.45, tpl.anchor[1] - 0.45), (tpl.anchor[0] + 0.45, tpl.anchor[1] + 0.45))]
        px = []
        for a, b in boxes:
            (x0, y0), (x1, y1) = tpl.to_px(a, SCALE), tpl.to_px(b, SCALE)
            ys, xs = slice(max(int(y0), 0), min(int(y1), H)), slice(max(int(x0), 0), min(int(x1), W))
            c = canvas[ys, xs].astype(np.int16)
            px.append((c[:, :, 2] - np.maximum(c[:, :, 0], c[:, :, 1]))[dark_b[ys, xs]])
        px = np.concatenate(px)
        return float(np.median(px)) if px.size >= 500 else 0.0

    def _threshold(self, all_scores: np.ndarray, n_rows: int | None = None) -> float:
        """장마다의 '칠함' 기준. n_rows = 이 장의 줄 수(학번 자리 + 문항) — 한 줄에 마킹은 보통 하나.

        예전에는 Otsu 값을 그대로 썼는데, 빈칸(0)과 칠한 칸 사이가 비어 있으면 그 간격 어디든 동점이라
        계산 오차에 따라 0(→하한 0.25)이 되기도, 가장 옅은 마킹 바로 아래가 되기도 했다. 또 Otsu 는
        원보다 작게 찍은 옅은 마킹(0.4대)을 빈칸 무리로 묶기도 한다. 그러면 같은 마킹이 장마다
        정상/애매로 달리 판정되므로, 정상적인 장은 모두 같은 기준(thr_min)으로 읽는다:
          · 빈칸 잡티가 thr_min 아래에서 경계 구간(thr_min - ambig_band)에 못 미치면 → thr_min 그대로
          · 잡티가 그보다 높으면(어두운 스캔 등) → 잡티보다 충분히 위로 올리되,
            가장 옅은 마킹과의 간격 한가운데는 넘지 않는다(옅은 마킹이 손해 보지 않도록)
          · thr_min 을 넘는 칸이 줄 수보다 많으면(잡티가 기준 위까지 올라온 아주 어두운 스캔) → 예전처럼 Otsu
        """
        v = np.clip(all_scores, 0, 1)
        if (v > 0.3).sum() < 3:
            return self.p.thr_default
        lo_band, high = v[v < self.p.thr_min], v[v >= self.p.thr_min]
        if n_rows is None or high.size <= n_rows:
            lo = float(lo_band.max()) if lo_band.size else 0.0
            if lo < self.p.thr_min - self.p.ambig_band:
                return self.p.thr_min
            hi = float(high.min()) if high.size else 1.0
            return float(np.clip(min(lo + self.p.ambig_band + 0.05, (lo + hi) / 2), self.p.thr_min, self.p.thr_max))
        b = (v * 255).astype(np.uint8).reshape(-1, 1)
        t, _ = cv2.threshold(b, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return float(np.clip(t / 255.0, self.p.thr_min, self.p.thr_max))

    def _decide(self, scores: list[float], thr: float, values: list[int]) -> RowResult:
        s = np.array(scores)
        order = np.argsort(-s)
        top, second = s[order[0]], s[order[1]]
        marked = [values[i] for i in range(len(s)) if s[i] >= thr]
        rs = [round(float(x), 3) for x in s]
        if len(marked) >= 2:
            # 2등이 확실히 약하면(지운 흔적 등) AMBIG, 아니면 MULTI
            if second < thr + self.p.ambig_band and top - second >= self.p.min_gap:
                return RowResult("AMBIG", values[order[0]], [values[order[0]]], rs)
            return RowResult("MULTI", None, marked, rs)
        if top < thr - self.p.ambig_band:
            return RowResult("BLANK", None, [], rs)
        if top < thr + self.p.ambig_band or top - second < self.p.min_gap:
            return RowResult("AMBIG", values[order[0]], [values[order[0]]], rs)
        return RowResult("OK", values[order[0]], marked, rs)

    # ---------------- 페이지 ----------------
    def read_page(self, img_bgr: np.ndarray, page: int, dark: int | None = None,
                  align_img: np.ndarray | None = None):
        """Returns (결과 dict, 판독 오버레이 | None, 정방향 원본 crop | None).
        dark = 기준점(타이밍 마크·앵커)을 찾을 때의 '검정' 기준 (None = 기본값).
        align_img = 기준점만 이 영상(예: 명암 보정본)에서 찾고, 마킹은 원래 영상에서 읽는다."""
        tpl = self.tpl
        # 1. 전역 정합
        src = img_bgr if align_img is None else align_img
        try:
            rot, frame = locate(src, tpl) if dark is None else locate(src, tpl, dark)
        except AlignError as e:
            return {"page": page, "ok": False, "error": str(e)}, None, None
        if align_img is not None:
            rot = _rotate(img_bgr, frame.rotation)
        canvas = warp(rot, frame, tpl, SCALE)

        # 2. 영역 검출
        cmask = cyan_mask(canvas)
        quads: dict[str, Quad] = {r.name: detect_quad(cmask, r.__dict__, tpl.to_px, SCALE)
                                  for r in tpl.regions}
        region_notes = {n: q.notes for n, q in quads.items() if q.notes}

        # 3. 샘플링
        v = dropout(canvas)
        paper = percentile_u8(v, 75)
        dark_b = v < paper * self.p.dark_ratio
        idr = tpl.id_region
        cells = [(r, i, j) for r in (idr, *tpl.answer_regions) for i in range(r.rows) for j in range(len(r.cols_f))]
        fill, color = self._scores(canvas, dark_b, np.array(
            [quads[r.name].point(r.cols_f[j], r.row_f(i)) for r, i, j in cells]))
        color_ink = [f"학번{j + 1}:{i}" if r is idr else f"{r.first + i}번:{j + 1}"
                     for (r, i, j), c in zip(cells, color) if c]
        id_grid: list[list[float]] = [[] for _ in range(idr.rows)]    # [digit][col]
        q_scores: dict[int, list[float]] = {}
        for (r, i, _), f in zip(cells, fill.tolist()):
            (id_grid[i] if r is idr else q_scores.setdefault(r.first + i, [])).append(f)

        # 4. 판정
        thr = self._threshold(np.array([s for row in id_grid for s in row] +
                                       [s for row in q_scores.values() for s in row]),
                              n_rows=len(idr.cols_f) + len(q_scores))
        digits = [self._decide([id_grid[d][c] for d in range(idr.rows)], thr, list(range(idr.rows)))
                  for c in range(len(idr.cols_f))]
        sid = "".join(str(r.choice) if r.status == "OK" else "?" for r in digits)
        opts = list(range(1, tpl.n_options + 1))
        answers = {q: self._decide(s, thr, opts) for q, s in q_scores.items()}

        result = {
            "page": page, "ok": True, "error": None,
            "rotation": frame.rotation, "skew_deg": round(frame.skew_deg, 3),
            "pitch_px": round(frame.pitch_px, 3), "threshold": round(thr, 3),
            "regions_ok": all(q.ok for q in quads.values()), "region_notes": region_notes,
            "student_id": sid,
            "id_status": "OK" if all(r.status == "OK" for r in digits) else "CHECK",
            "id_digits": [asdict(r) for r in digits],
            "answers": {str(q): asdict(r) for q, r in answers.items()},
        }
        if color_ink:                                   # 컬러 펜이라 마킹으로 치지 않은 칸 (예: '9번:4')
            result["color_ink"] = color_ink
        if frame.clipped:
            result["retry"] = "가장자리 잘린 기준점 보정"
        result["view_units"] = self._view_box()
        return result, self._overlay(canvas, quads, digits, answers, thr), self._crop(canvas)

    # ---------------- 부가 ----------------
    VIEW_SCALE = 0.8   # 확인용 이미지 축소 비율 (40px/단위 → 32px/단위)

    def _view_box(self) -> list[float]:
        v = self.tpl.view or {}
        x1, y1 = self.tpl.size[0] - self.tpl.margin[0], self.tpl.size[1] - self.tpl.margin[1]
        return list(v.get("crop", [-self.tpl.margin[0], -self.tpl.margin[1], x1, y1]))

    def _crop(self, canvas: np.ndarray) -> np.ndarray:
        """정방향·정렬된 원본(표시 없음)을 확인 화면 범위로 잘라 축소."""
        x0, y0, x1, y1 = self._view_box()
        (px0, py0), (px1, py1) = self.tpl.to_px((x0, y0), SCALE), self.tpl.to_px((x1, y1), SCALE)
        crop = canvas[max(int(py0), 0):int(py1), max(int(px0), 0):int(px1)]
        return cv2.resize(crop, None, fx=self.VIEW_SCALE, fy=self.VIEW_SCALE, interpolation=cv2.INTER_AREA)

    def _overlay(self, canvas, quads, digits, answers, thr) -> np.ndarray:
        img = canvas.copy()
        tpl = self.tpl
        rr = int(tpl.bubble_radius * SCALE) + 3
        col = {"OK": (0, 170, 0), "AMBIG": (0, 140, 255), "MULTI": (0, 0, 230), "BLANK": (200, 0, 200)}

        for name, q in quads.items():  # 검출된 격자 사각형
            pts = np.int32([q.tl, q.tr, q.br, q.bl])
            cv2.polylines(img, [pts], True, (255, 0, 0) if q.ok else (0, 0, 255), 2, cv2.LINE_AA)

        def mark(p, color, w=2):
            cv2.circle(img, (int(p[0]), int(p[1])), rr, color, w, cv2.LINE_AA)

        idr, qd = tpl.id_region, quads[tpl.id_region.name]
        for c, res in enumerate(digits):
            for d in res.marked:
                mark(qd.point(idr.cols_f[c], idr.row_f(d)), col[res.status])
            if res.status != "OK":
                x, y = qd.point(idr.cols_f[c], -0.03)
                cv2.putText(img, "?", (int(x) - 6, int(y)), 0, 0.8, (0, 0, 255), 2)
        for reg in tpl.answer_regions:
            q = quads[reg.name]
            for i in range(reg.rows):
                res = answers[reg.first + i]
                for o in res.marked:
                    mark(q.point(reg.cols_f[o - 1], reg.row_f(i)), col[res.status], 3)
                if res.status in ("AMBIG", "MULTI"):
                    x, y = q.point(1.02, reg.row_f(i))
                    cv2.putText(img, res.status[0], (int(x), int(y) + 7), 0, 0.7, col[res.status], 2)
        cv2.putText(img, f"thr={thr:.2f}", (10, 30), 0, 0.8, (80, 80, 80), 2)
        return img
