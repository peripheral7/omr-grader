"""템플릿 캘리브레이션: 검출된 표 안에서 '인쇄된 버블 원'의 중심을 재서 비율(cols_f)을 추정.

사용: python -m omr calibrate <pdf> --pages 1,3,9,16,26
결과를 확인한 뒤 config/sheet_*.json 의 cols_f 에 반영한다.
"""
from __future__ import annotations

import cv2
import numpy as np

from .align import locate, warp
from .pdf import iter_pages
from .read import SCALE
from .regions import cyan_mask, detect_quad
from .template import SheetTemplate


def _inv_bilinear(q, p, iters=6):
    fx, fy = 0.5, 0.5
    for _ in range(iters):  # 선형 근사 반복
        x, y = q.point(fx, fy)
        J = np.array([np.subtract(q.point(fx + 1e-3, fy), (x, y)),
                      np.subtract(q.point(fx, fy + 1e-3), (x, y))]).T / 1e-3
        d = np.linalg.solve(J, np.subtract(p, (x, y)))
        fx, fy = fx + d[0], fy + d[1]
    return fx, fy


def calibrate(pdf: str, pages: list[int], tpl: SheetTemplate) -> dict:
    acc: dict[str, dict[str, list]] = {r.name: {"fx": [], "fy": []} for r in tpl.regions}
    for _, img in iter_pages(pdf, pages):
        rot, fr = locate(img, tpl)
        canvas = warp(rot, fr, tpl, SCALE)
        mask = cyan_mask(canvas)
        circ = (mask * 255).astype(np.uint8)
        cnts, _ = cv2.findContours(circ, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
        centers = []
        for c in cnts:
            x, y, w, h = cv2.boundingRect(c)
            if 0.45 * SCALE < w < 0.8 * SCALE and 0.45 * SCALE < h < 0.8 * SCALE and abs(w - h) < 0.15 * SCALE:
                centers.append((x + w / 2, y + h / 2))
        for r in tpl.regions:
            q = detect_quad(mask, r.__dict__, tpl.to_px, SCALE)
            for p in centers:
                fx, fy = _inv_bilinear(q, p)
                if -0.02 < fx < 1.02 and -0.02 < fy < 1.02:
                    acc[r.name]["fx"].append(fx)
                    acc[r.name]["fy"].append(fy)
    out = {}
    for r in tpl.regions:
        fx = np.array(acc[r.name]["fx"])
        fy = np.array(acc[r.name]["fy"])
        cols = []
        for f0 in r.cols_f:  # 현재 값 주변의 원들로 재추정
            sel = fx[np.abs(fx - f0) < 0.5 / len(r.cols_f)]
            cols.append(round(float(np.median(sel)), 4) if sel.size else f0)
        rows = [(i + 0.5) / r.rows for i in range(r.rows)]
        row_err = [float(np.median(fy[np.abs(fy - f) < 0.4 / r.rows]) - f)
                   for f in rows if np.any(np.abs(fy - f) < 0.4 / r.rows)]
        out[r.name] = {"cols_f": cols, "n_circles": int(fx.size),
                       "row_offset_max": round(float(np.max(np.abs(row_err))), 4) if row_err else None}
    return out
