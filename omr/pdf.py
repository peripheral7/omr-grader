"""PDF → 페이지 이미지(BGR ndarray) 변환."""
from __future__ import annotations

import re
import threading
from typing import Iterable, Iterator

import cv2
import numpy as np
import pymupdf

DEFAULT_DPI = 200
MU_LOCK = threading.RLock()   # pymupdf 는 여러 스레드에서 한꺼번에 부르면 안 된다. 부르는 곳마다 이 잠금을 잡는다


def page_count(source: str | bytes) -> int:
    with MU_LOCK, _open(source) as doc:
        return doc.page_count


def iter_pages(source: str | bytes, pages: Iterable[int] | None = None,
               dpi: int = DEFAULT_DPI) -> Iterator[tuple[int, np.ndarray]]:
    """(1-based 페이지 번호, BGR 이미지)를 순서대로 돌려준다."""
    with MU_LOCK:
        doc = _open(source)
    try:
        idx = range(1, doc.page_count + 1) if pages is None else pages
        for n in idx:
            if not 1 <= n <= doc.page_count:
                raise ValueError(f"page {n} out of range 1..{doc.page_count}")
            with MU_LOCK:
                pix = doc[n - 1].get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
                rgb = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, 3)
                img = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)     # 새 배열
                del rgb, pix
            yield n, img
    finally:
        with MU_LOCK:
            doc.close()


def parse_page_spec(spec: str | None, total: int) -> list[int]:
    """'1,3,9-12' 형식 → [1,3,9,10,11,12]. None/'all' → 전체.
    결과는 1..total 안의 서로 다른 쪽이고 비지 않는다. 그렇게 읽을 수 없으면 ValueError."""
    if not spec or spec.strip().lower() == "all":
        return list(range(1, total + 1))
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:\s*[-~]\s*(\d+))?", part)
        a, b = (int(m[1]), int(m[2] or m[1])) if m else (0, 0)
        if not 1 <= a <= b <= total:
            raise ValueError(f"쪽 범위를 확인하세요: {part} (1~{total}쪽, 예: 1,3,9-12)")
        out.extend(range(a, b + 1))
    if not out:
        raise ValueError(f"쪽 범위를 확인하세요 (1~{total}쪽, 예: 1,3,9-12)")
    return list(dict.fromkeys(out))      # 같은 쪽을 두 번 적어도 한 장


def _open(source: str | bytes):
    if isinstance(source, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(source), filetype="pdf")
    return pymupdf.open(source)
