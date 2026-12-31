"""합성 답안지: 정답을 아는 답안지 그림과 PDF 를 만든다. 실제 답안지는 개인정보라 시험에 쓰지 못해서 대신 쓴다."""
from __future__ import annotations

import cv2
import numpy as np

S = 40                      # px/단위 (= 200 dpi)
CYAN = (200, 190, 60)       # BGR: 청록 인쇄
INK = (45, 45, 45)


def sheet(tpl, sid: str, answers: dict[int, list[int]], skew: float = 0.0, seed: int = 0,
          fill: float = 0.85, ink=INK) -> np.ndarray:
    """sid: 숫자와 '?'(빈칸), answers: {문항: [칠한 보기…]}. 가로형 BGR 그림."""
    W, H = tpl.canvas_px(S)
    img = np.full((H, W, 3), 246, np.uint8)
    px = lambda x, y: tuple(int(round(v)) for v in tpl.to_px((x, y), S))
    for i in range(tpl.n_timing):
        cv2.rectangle(img, px(i - 0.135, -0.375), px(i + 0.135, 0.375), (20, 20, 20), -1)
    ax, ay = tpl.anchor
    cv2.rectangle(img, px(ax - 0.3, ay - 0.3), px(ax + 0.3, ay + 0.3), (20, 20, 20), -1)
    for r in tpl.regions:
        L = r.lines
        cv2.rectangle(img, px(L["left"], L["top"]), px(L["right"], L["bottom"]), CYAN, 2)
        for i in range(r.rows):
            for j, fx in enumerate(r.cols_f):
                c = px(L["left"] + (L["right"] - L["left"]) * fx, L["top"] + (L["bottom"] - L["top"]) * r.row_f(i))
                cv2.circle(img, c, int(tpl.bubble_radius * S), CYAN, 1, cv2.LINE_AA)
                on = sid[j] == str(i) if r.kind == "id" else (j + 1) in answers.get(r.first + i, [])
                if on:
                    cv2.circle(img, c, int(round(tpl.bubble_radius * S * fill ** 0.5)), ink, -1, cv2.LINE_AA)
    if skew:
        M = cv2.getRotationMatrix2D((W / 2, H / 2), skew, 1.0)
        img = cv2.warpAffine(img, M, (W, H), borderValue=(246, 246, 246))
    noise = np.random.default_rng(seed).integers(-6, 7, img.shape, dtype=np.int16)
    return np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def pdf(images: list[np.ndarray]) -> bytes:
    import pymupdf
    with pymupdf.open() as doc:
        for im in images:
            h, w = im.shape[:2]
            page = doc.new_page(width=w * 72 / 200, height=h * 72 / 200)
            page.insert_image(page.rect, stream=cv2.imencode(".jpg", im, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes())
        return doc.tobytes()
