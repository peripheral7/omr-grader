"""PDF 일괄 판독 → output/<이름>/scan.json + overlays/p###.jpg"""
from __future__ import annotations

import json
import os
import shutil
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import cv2

from .pdf import MU_LOCK, iter_pages, page_count, parse_page_spec
from .read import Params, Reader
from .store import lock_for, read_json, write_json
from .template import SheetTemplate

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHEET = ROOT / "config" / "sheet_cis.json"
OUTPUT = ROOT / "output"
BACKUP = ROOT / "backup"            # 덮어쓰기·불러오기 전에 옮겨 두는 이전 판독 결과 (output 목록에는 안 보임)


class ScanCancelled(Exception):
    """사용자가 판독을 취소함."""


RETRY_DARK = (None, 140, 80, 170)   # 기본으로 기준점을 못 찾으면: 명암 대비를 편 영상에서 '검정' 기준을 바꿔 가며
RETRY_DPI = 300                     # 그래도 안 되면 더 높은 해상도로 같은 시도를 반복한다
WORKERS = min(4, os.cpu_count() or 1)   # 한꺼번에 읽는 장 수
SOURCE = "source.pdf"         # 판독한 원본 PDF (실패한 쪽 다시 판독용)


def _stretch(img):
    """명암 대비 보정: 가장 어두운 0.5% → 검정, 가장 밝은 1% → 흰색."""
    import numpy as np
    v = img.max(axis=2)
    lo, hi = np.percentile(v, 0.5), np.percentile(v, 99)
    if hi - lo < 20:
        return img
    out = (img.astype(np.float32) - lo) * (255.0 / (hi - lo))
    return np.clip(out, 0, 255).astype(np.uint8)


def read_robust(reader: Reader, source, n: int, img=None, src_page: int | None = None):
    """한 쪽 판독. 실패하면 기준값·해상도를 바꿔 자동으로 다시 시도한다.
    source/src_page = 원본 PDF와 그 안의 쪽 번호(고해상도 재시도용). 결과의 page 는 n.
    Returns (res, overlay, clean, img200)  — img200 은 실패 시 원본 쪽 그림 저장용."""
    sp = src_page or n
    if img is None:
        img = next(iter_pages(source, [sp]))[1]
    res, ov, clean = reader.read_page(img, n)
    if res["ok"]:
        return res, ov, clean, img
    first_err = res["error"]
    # 재시도는 모두 명암 보정본으로 읽는다. 흐린 영상을 기준값만 바꿔 읽으면 기준점은 찾아도
    # 마킹이 빈칸으로 읽혀 조용히 틀릴 수 있기 때문 (보정하면 흐림·진함 모두 정상 범위로 펴진다)
    tries = [(None, d) for d in RETRY_DARK] + [(RETRY_DPI, d) for d in RETRY_DARK]
    fixed = {None: _stretch(img)}
    for dpi, dark in tries:
        if dpi not in fixed:
            fixed[dpi] = _stretch(next(iter_pages(source, [sp], dpi=dpi))[1])
        r2, ov2, cl2 = reader.read_page(fixed[dpi], n, dark)
        if r2["ok"]:
            r2["retry"] = " · ".join(x for x in ("대비 보정", f"{dpi}dpi" if dpi else "", f"기준 {dark}" if dark else "",
                                                 r2.get("retry") or "") if x)
            return r2, ov2, cl2, img
    res["error"] = first_err
    return res, None, None, img


def _imwrite(path: Path, img, quality: int) -> None:
    """cv2.imwrite 는 실패해도 False 만 돌려주고 넘어가므로, 확인해서 실패를 알린다.
    (그대로 두면 scan.json 에는 이미지 경로가 적히고 파일은 없는 채로 남는다)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise OSError(f"이미지를 만들지 못했습니다: {path.name}")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(buf.tobytes())
    tmp.replace(path)


def _save_page(out_dir: Path, n: int, res: dict, overlay, clean, img) -> None:
    if overlay is not None:   # 판독 위치 디버그용
        _imwrite(out_dir / "overlays" / f"p{n:03d}.jpg", overlay, 80)
        res["overlay"] = f"overlays/p{n:03d}.jpg"
    if clean is not None:     # 정방향 원본 (확인 화면)
        _imwrite(out_dir / "sheets" / f"p{n:03d}.jpg", clean, 82)
        res["image"] = f"sheets/p{n:03d}.jpg"
        res.pop("raw_image", None)
    elif img is not None:     # 판독 실패: 스캔된 쪽 그대로 (무엇이 문제인지 보이도록)
        h, w = img.shape[:2]
        k = min(1.0, 1800 / max(h, w))
        small = cv2.resize(img, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA) if k < 1 else img
        _imwrite(out_dir / "pages" / f"p{n:03d}.jpg", small, 80)
        res["raw_image"] = f"pages/p{n:03d}.jpg"


def _read_sig(r: dict):
    """판독값 비교용: 학번과 문항별 (상태, 답)."""
    return (bool(r.get("ok")), r.get("student_id"),
            tuple((k, v.get("status"), v.get("choice")) for k, v in sorted((r.get("answers") or {}).items())))


def _source_for(name: str, page: int) -> tuple[str, int] | None:
    """그 쪽을 다시 읽을 PDF와 그 안의 쪽 번호. 새 스캔으로 바꾼 쪽 > 저장된 원본 > 프로그램 폴더의 '<이름>.pdf'."""
    out_dir = OUTPUT / name
    rep = out_dir / "replace" / f"p{page:03d}.pdf"
    if rep.is_file():
        return str(rep), 1
    for f in (out_dir / SOURCE, ROOT / f"{name}.pdf"):
        if f.is_file():
            return str(f), page
    return None


def regen_images(name: str, page: int, sheet: str | Path = DEFAULT_SHEET) -> bool:
    """판독 결과에는 있는데 답안지 이미지 파일이 없는 쪽: 원본 PDF로 다시 읽어 이미지만 만든다.
    판독값(scan.json)은 바꾸지 않는다. 다시 읽은 학번·답이 저장된 것과 하나라도 다르면
    (다른 PDF이거나 판독 방식이 바뀐 경우) 채점과 맞지 않는 그림이 되므로 만들지 않는다."""
    scan = load_scan(name)
    if not scan:
        return False
    saved = next((r for r in scan["results"] if r.get("page") == page), None)
    if not saved or not saved.get("ok"):
        return False
    found = _source_for(name, page)
    if not found:
        return False
    src, sp = found
    try:
        res, ov, cl, img = read_robust(Reader(SheetTemplate.load(sheet)), src, page, src_page=sp)
    except Exception:  # noqa: BLE001  (PDF 쪽 수가 모자라는 등)
        return False
    if not res.get("ok") or _read_sig(res) != _read_sig(saved):
        return False
    with lock_for(name):
        _save_page(OUTPUT / name, page, dict(res), ov, cl, None)
    return True


def _write_source(out_dir: Path, source) -> None:
    dst = out_dir / SOURCE
    if isinstance(source, (bytes, bytearray)):
        dst.write_bytes(source)
    elif Path(source).resolve() != dst.resolve():
        shutil.copyfile(source, dst)


def scan_pdf(source: str | bytes, name: str, pages: str | None = None,
             sheet: str | Path = DEFAULT_SHEET, params: Params | None = None,
             progress: Callable[[int, int], None] | None = None,
             cancel: Callable[[], bool] | None = None) -> dict:
    """장마다 따로 읽을 수 있어 WORKERS 장씩 함께 읽는다. 결과는 page_list 차례 그대로다.
    cancel() 이 True 를 돌려주면 다음 장으로 넘어가기 전에 멈추고 ScanCancelled 를 낸다.
    새로 만든 폴더였다면 지운다(같은 이름의 이전 판독 결과는 그대로 둔다)."""
    tpl = SheetTemplate.load(sheet)
    reader = Reader(tpl, params)
    out_dir = OUTPUT / name
    total = page_count(source)
    page_list = parse_page_spec(pages, total)       # 폴더를 만들기 전에 본다: 틀리면 아무것도 남기지 않는다
    is_new = not (out_dir / "scan.json").exists()
    (out_dir / "overlays").mkdir(parents=True, exist_ok=True)
    (out_dir / "sheets").mkdir(parents=True, exist_ok=True)

    results: list[dict] = []
    t0 = time.time()

    def one(n: int, img) -> dict:
        res, overlay, clean, raw = read_robust(reader, source, n, img)
        _save_page(out_dir, n, res, overlay, clean, raw)
        return res

    def take() -> None:
        results.append(jobs.popleft().result())
        if progress:
            progress(len(results), len(page_list))

    jobs: deque = deque()
    stopped = False
    with ThreadPoolExecutor(WORKERS) as pool:       # 나갈 때 돌던 장이 끝나기를 기다린다
        for n, img in iter_pages(source, page_list):
            if cancel and cancel():
                stopped = True
                break
            jobs.append(pool.submit(one, n, img))
            if len(jobs) > WORKERS:                 # 펼친 그림이 메모리에 쌓이지 않게
                take()
        while jobs and not stopped:
            take()
    if stopped:
        if is_new:
            shutil.rmtree(out_dir, ignore_errors=True)
        raise ScanCancelled(f"판독을 취소했습니다 ({len(results)}/{len(page_list)}장에서 멈춤)")

    _write_source(out_dir, source)
    scan = {"name": name, "sheet": tpl.name, "pdf_pages": total, "pages": page_list,
            "max_questions": tpl.max_questions, "elapsed_s": round(time.time() - t0, 2),
            "results": results}
    write_json(out_dir / "scan.json", scan, backup=True)
    return scan


def _merge(name: str, scan: dict, new: list[dict]) -> dict:
    by = {r["page"]: r for r in scan["results"]}
    by.update({r["page"]: r for r in new})
    scan["results"] = [by[k] for k in sorted(by)]
    write_json(OUTPUT / name / "scan.json", scan, backup=True)
    return scan


def _check_same_pdf(reader: Reader, scan: dict, source: bytes) -> None:
    """[다시 판독]에 고른 PDF가 처음 판독한 그 PDF인지: 학번이 확실히 읽혔던 쪽 2개를 다시 읽어 비교한다.
    쪽 수만 같은 다른 반 PDF를 고르면 남의 종이를 읽고 기존 수동 확정이 그대로 붙기 때문."""
    sure = [r for r in scan["results"] if r.get("ok") and r.get("id_status") == "OK"][:2]
    checked = 0
    for r in sure:
        try:
            img = next(iter_pages(source, [r["page"]]))[1]
        except Exception:  # noqa: BLE001
            continue
        res, *_ = reader.read_page(img, r["page"])
        if not res.get("ok"):
            continue
        checked += 1
        if res["student_id"] != r["student_id"]:
            raise ValueError(f"고른 PDF가 처음 판독한 PDF와 다릅니다 ({r['page']}쪽 학번이 "
                             f"{r['student_id']} → {res['student_id']}). 처음 판독한 그 PDF를 고르세요")


class NeedSource(ValueError):
    """다시 판독하려면 원본 PDF가 필요함 (이 기능 전에 판독한 결과)."""


class NeedSrcPage(ValueError):
    """교체용 PDF가 여러 쪽이라 몇 쪽을 쓸지 정해야 함."""
    def __init__(self, pages: int):
        super().__init__(f"넣은 PDF가 {pages}쪽입니다")
        self.pages = pages


def rescan_pages(name: str, pages: list[int], source: bytes | None = None,
                 sheet: str | Path = DEFAULT_SHEET, progress=None) -> dict:
    """판독 결과 중 지정한 쪽만 (자동 재시도 포함) 다시 읽어 바꿔 넣는다.
    원본 PDF: 본문으로 받은 것 > 저장해 둔 source.pdf. 새 스캔으로 바꾼 쪽은 그 PDF를 쓴다."""
    scan = load_scan(name)
    if scan is None:
        raise ValueError("판독 결과가 없습니다")
    out_dir = OUTPUT / name
    reader = Reader(SheetTemplate.load(sheet))
    if source:
        if page_count(source) != scan["pdf_pages"]:
            raise ValueError(f"쪽 수가 다른 PDF입니다 (판독 결과 {scan['pdf_pages']}쪽, 이 PDF {page_count(source)}쪽)")
        _check_same_pdf(reader, scan, source)
        _write_source(out_dir, source)
    src = out_dir / SOURCE
    new = []
    for k, n in enumerate(pages, 1):
        rep = out_dir / "replace" / f"p{n:03d}.pdf"
        if rep.exists():
            res, ov, cl, img = read_robust(reader, str(rep), n, src_page=1)
            res["replaced"] = True
        else:
            if not src.exists():
                raise NeedSource("원본 PDF가 필요합니다")
            res, ov, cl, img = read_robust(reader, str(src), n)
        _save_page(out_dir, n, res, ov, cl, img)
        new.append(res)
        if progress:
            progress(k, len(pages))
    return _merge(name, scan, new)


def replace_page(name: str, page: int, source: bytes, src_page: int | None = None,
                 sheet: str | Path = DEFAULT_SHEET) -> dict:
    """한 쪽을 새로 스캔한 PDF(그 PDF의 src_page 쪽)로 바꿔 판독한다. 그 쪽의 수동 확정은 지운다."""
    scan = load_scan(name)
    if scan is None:
        raise ValueError("판독 결과가 없습니다")
    if not any(r["page"] == page for r in scan["results"]):
        raise ValueError(f"{page}쪽은 이 판독 결과에 없습니다")
    total = page_count(source)
    if src_page is None:
        if total > 1:
            raise NeedSrcPage(total)
        src_page = 1
    if not 1 <= src_page <= total:
        raise ValueError("새 PDF에 해당 쪽이 없습니다")
    out_dir = OUTPUT / name
    (out_dir / "replace").mkdir(exist_ok=True)
    (out_dir / "replace" / f"p{page:03d}.pdf").write_bytes(source if src_page == 1 else _one_page(source, src_page))
    res, ov, cl, img = read_robust(Reader(SheetTemplate.load(sheet)), source, page, src_page=src_page)
    res["replaced"] = True
    _save_page(out_dir, page, res, ov, cl, img)
    mf = out_dir / "manual.json"
    # 다른 종이가 되었으므로 그 쪽의 수동 확정은 무효. 단, 새 스캔도 판독에 실패하면
    # 직접 입력해 둔 OMR 답·학번을 그대로 둔다 (지우면 다시 입력해야 한다)
    if res.get("ok") and mf.exists():
        with lock_for(name):
            m = read_json(mf, {}) or {}
            for k in ("manual", "id_manual"):
                (m.get(k) or {}).pop(str(page), None)
            m["rev"] = int(m.get("rev") or 0) + 1      # 열려 있는 화면이 옛 내용으로 덮어쓰지 않게
            write_json(mf, m, backup=True, indent=1)
    return _merge(name, scan, [res])


def _one_page(source: bytes, n: int) -> bytes:
    import pymupdf
    with MU_LOCK, pymupdf.open(stream=source, filetype="pdf") as d, pymupdf.open() as out:
        out.insert_pdf(d, from_page=n - 1, to_page=n - 1)
        return out.tobytes()


def load_scan(name: str) -> dict | None:
    return read_json(OUTPUT / name / "scan.json", None)


def list_scans() -> list[dict]:
    """[{name, time}] — time = 판독한 시각(scan.json 수정 시각, 'YYYY-MM-DD HH:MM')."""
    import datetime as _dt
    if not OUTPUT.exists():
        return []
    out = [{"name": p.parent.name,
            "time": _dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")}
           for p in OUTPUT.glob("*/scan.json")]
    return sorted(out, key=lambda d: d["name"])
