"""PDF → 페이지 이미지(BGR ndarray) 변환."""
from __future__ import annotations

from typing import Iterable, Iterator

import numpy as np
import pymupdf

DEFAULT_DPI = 200


def page_count(source: str | bytes) -> int:
    with _open(source) as doc:
        return doc.page_count


def iter_pages(source: str | bytes, pages: Iterable[int] | None = None,
               dpi: int = DEFAULT_DPI) -> Iterator[tuple[int, np.ndarray]]:
    """(1-based 페이지 번호, BGR 이미지)를 순서대로 돌려준다."""
    with _open(source) as doc:
        idx = range(1, doc.page_count + 1) if pages is None else pages
        for n in idx:
            if not 1 <= n <= doc.page_count:
                raise ValueError(f"page {n} out of range 1..{doc.page_count}")
            pix = doc[n - 1].get_pixmap(dpi=dpi, colorspace=pymupdf.csRGB, alpha=False)
            rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
            yield n, rgb[:, :, ::-1].copy()  # RGB → BGR (OpenCV)


def parse_page_spec(spec: str | None, total: int) -> list[int]:
    """'1,3,9-12' 형식 → [1,3,9,10,11,12]. None/'all' → 전체."""
    if not spec or spec.strip().lower() == "all":
        return list(range(1, total + 1))
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def _open(source: str | bytes):
    if isinstance(source, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(source), filetype="pdf")
    return pymupdf.open(source)
