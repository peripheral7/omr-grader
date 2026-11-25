"""용지 템플릿.

두 종류의 좌표를 담는다.
1) 전역(거친 정합)용: 타이밍 마크 수, 앵커 위치 — 단위=타이밍 피치, 원점=첫 타이밍 마크.
2) 영역(정밀 정합)용: 각 표의 선 '예상 위치'(검색 힌트일 뿐)와,
   표 내부의 버블 위치를 나타내는 '비율'(fx, fy ∈ [0,1]).
   실제 버블 좌표 = 검출된 표 사각형 안에서 비율을 보간한 값.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Region:
    name: str
    kind: str                 # "id" | "answers"
    lines: dict               # 예상 선 위치 {left,right,top,bottom} (단위)
    rows: int                 # 행 수
    cols_f: list[float]       # 열(보기/자릿수)의 x 비율
    first: int = 1            # answers: 첫 문항 번호
    draw: dict | None = None  # 확인 화면에서 표 테두리를 그릴 때 쓰는 치수(단위)

    def row_f(self, i: int) -> float:
        return (i + 0.5) / self.rows


@dataclass
class SheetTemplate:
    name: str
    n_timing: int
    anchor: tuple[float, float]
    margin: tuple[float, float]
    size: tuple[float, float]
    bubble_radius: float
    regions: list[Region]
    view: dict | None = None      # {"crop": [x0,y0,x1,y1], "name_area": [...]} 확인 화면용

    @property
    def id_region(self) -> Region:
        return next(r for r in self.regions if r.kind == "id")

    @property
    def answer_regions(self) -> list[Region]:
        return [r for r in self.regions if r.kind == "answers"]

    @property
    def max_questions(self) -> int:
        return sum(r.rows for r in self.answer_regions)

    @property
    def id_digits(self) -> int:
        return len(self.id_region.cols_f)

    @property
    def n_options(self) -> int:
        return len(self.answer_regions[0].cols_f)

    def to_px(self, p, scale: float) -> tuple[float, float]:
        return ((p[0] + self.margin[0]) * scale, (p[1] + self.margin[1]) * scale)

    def canvas_px(self, scale: float) -> tuple[int, int]:
        return (int(round(self.size[0] * scale)), int(round(self.size[1] * scale)))

    @classmethod
    def load(cls, path: str | Path) -> "SheetTemplate":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        regions = []
        for r in d["regions"]:
            regions.append(Region(**{k: v for k, v in r.items() if not k.startswith("_")}))
        return cls(name=d["name"], n_timing=d["n_timing"], anchor=tuple(d["anchor"]),
                   margin=tuple(d["margin"]), size=tuple(d["size"]),
                   bubble_radius=d["bubble_radius"], regions=regions, view=d.get("view"))
