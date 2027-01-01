"""로컬 웹 UI 서버 (표준 라이브러리만 사용).

  python -m omr serve            → http://127.0.0.1:8765

API
  GET  /                         web/index.html
  GET  /api/scans                저장된 판독 결과 목록
  GET  /api/scan/<name>          판독 결과(JSON)
  POST /api/scan?name=&pages=    본문=PDF 바이트 → 판독 실행
  POST /api/scan-cancel          진행 중인 판독 취소
  POST /api/rescan/<name>?pages=3,7   그 쪽만 다시 판독(자동 재시도). 본문=원본 PDF(없으면 저장된 것)
                                      저장된 원본이 없으면 409 {need_pdf:true}
  POST /api/replace/<name>?page=7[&src=1]  본문=새로 스캔한 PDF → 그 쪽을 교체 판독
                                      (여러 쪽 PDF인데 src 가 없으면 409 {need_src:true, pages})
  GET  /api/progress             진행률
  GET  /api/update[?force=1]     새 버전이 있는지,  POST /api/update {version} → 받아서 바꾸고 다시 켠다
  POST /api/manual/<name>        사람이 확정한 답/학번 저장 (output/<name>/manual.json)
  GET  /out/<name>/overlays/..   오버레이 이미지
  GET  /api/exams                시험 설정 목록 [{file, title, n_questions}],  GET /api/exam/<file>
  POST /api/exam/<file>          시험 설정 저장,  DELETE /api/exam/<file> 삭제
  DELETE /api/scan/<name>        판독 결과 폴더 삭제
  GET  /api/rosters              저장한 명단 목록 [{file, title, count, time}],  GET /api/roster/<file>
  POST /api/roster/<file>        명단 저장 {title, roster},  DELETE /api/roster/<file> 삭제
  GET  /api/layout               용지 배치(확인 화면의 OMR 그리기용)
  POST /api/grade                {exam, groups:[{scan, manual, id_manual, roster}, …]} → 채점 결과
                                 (PDF 최대 2개: 그룹별 결과 + 통합 통계)
                                 예전 형식 {scan, exam, manual, id_manual, roster} 도 받는다
  POST /api/export               같은 본문 → .xlsx (그룹별 성적만)
                                 groups[].essay = {"<쪽>": 서술형 점수}, exam.essay = 서술형 배점
  POST /api/data/export          {scans, rosters, exams} → 선택한 데이터 .zip
  POST /api/data/import?mode=check|overwrite|skip   본문=.zip → 겹치는 항목 확인 / 덮어쓰기 / 건너뛰기
  POST /api/data/reset           {confirm:"초기화"} → 판독 결과·명단·답안 설정 모두 삭제
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from dataclasses import replace
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import __version__, update
from .grade import ExamConfig, grade, item_stats, parse_key, stats_table, summary
from .scan import (BACKUP, DEFAULT_SHEET, OUTPUT, ROOT, NeedSource, NeedSrcPage, ScanCancelled, list_scans,
                   load_scan, regen_images, replace_page, rescan_pages, scan_pdf)
from .store import lock_for, read_json, stamp, write_json
from .template import SheetTemplate
from .xlsx import build_xlsx

WEB = ROOT / "web"
CONFIG = ROOT / "config"
ROSTERS = ROOT / "rosters"          # 저장한 명단 (개인정보 — 이 PC 안에만 둔다)
_SAFE = re.compile(r"^[\w\-. 가-힣]+$")
_IMG_RE = re.compile(r"([^/]+)/(?:sheets|overlays)/p(\d{3})\.jpg")   # /out/<이름>/sheets/p007.jpg
_progress = {"done": 0, "total": 0, "running": False}
_lock = threading.Lock()
_cancel = threading.Event()


def _safe(name: str) -> str:
    name = unquote(name).strip()
    if not _SAFE.match(name) or ".." in name or name == ".":      # "." 은 폴더 전체를 가리킨다
        raise ValueError(f"잘못된 이름: {name!r}")
    return name


def _roster_file(name: str) -> str:
    fname = _safe(name)
    if not (fname.startswith("roster_") and fname.endswith(".json")):
        raise ValueError("명단 파일명은 roster_*.json 형식이어야 합니다")
    return fname


def _layout() -> dict:
    tpl = SheetTemplate.load(DEFAULT_SHEET)
    return {"view": tpl.view, "n_options": tpl.n_options, "max_questions": tpl.max_questions,
            "regions": [r.__dict__ for r in tpl.regions]}


_BAD_SHEET = re.compile(r"[\[\]:*?/\\]")


def _sheet(name: str, used: set) -> str:
    base = _BAD_SHEET.sub("_", name)[:31] or "Sheet"
    out, k = base, 2
    while out.casefold() in used:        # Excel 은 시트 이름의 대소문자를 가리지 않는다
        out = f"{base[:28]}~{k}"
        k += 1
    used.add(out.casefold())
    return out


def _grade_groups(d: dict) -> tuple[ExamConfig, list[dict], dict | None]:
    cfg = _exam_from(d["exam"])
    groups = d.get("groups") or [{"scan": d["scan"], "manual": d.get("manual"),
                                  "id_manual": d.get("id_manual"), "roster": d.get("roster")}]
    out, counted, keys = [], [], []
    for gd in groups[:2]:
        scan = load_scan(_safe(gd["scan"]))
        if scan is None:
            raise ValueError(f"판독 결과가 없습니다: {gd['scan']}")
        # PDF별 정답: groups[].key 가 있으면 그 PDF는 그 정답으로 채점한다 (문항 수·배점·서술형은 공통)
        gcfg = cfg
        if gd.get("key") is not None:
            k = gd["key"]
            gcfg = replace(cfg, key=parse_key(k) if isinstance(k, str) else list(k))
        keys.append(gcfg.key)
        g = grade(scan["results"], gcfg, gd.get("manual"), gd.get("id_manual"), gd.get("roster"), gd.get("essay"))
        g["scan"], g["slot"] = gd["scan"], gd.get("slot")
        out.append(g)
        counted += [r for r in g["rows"] if not r.get("excluded")]
    combined = None
    if len(out) > 1:
        ccfg = cfg
        if any(k != keys[0] for k in keys[1:]):   # 정답이 PDF마다 다르면 통합 문항분석의 정답 칸은 'PDF별'
            col = lambda k, q: k[q] if q < len(k) else None
            mixed = [col(keys[0], q) if all(col(k, q) == col(keys[0], q) for k in keys) else "MIX"
                     for q in range(cfg.n_questions)]
            ccfg = replace(cfg, key=mixed)
        combined = {"summary": summary(counted), "stats": item_stats(counted, ccfg),
                    "full": out[0]["full"], "essay_full": out[0]["essay_full"], "full_total": out[0]["full_total"]}
    return cfg, out, combined


def _exam_from(d: dict) -> ExamConfig:
    key = d.get("key", [])
    if isinstance(key, str):
        key = parse_key(key)
    try:
        essay = max(0.0, float(d.get("essay") or 0))
    except (TypeError, ValueError):
        essay = 0.0
    return ExamConfig(title=d.get("title", ""), n_questions=int(d["n_questions"]),
                      key=key, points=d["points"], essay=essay, essay_auto=d.get("essay_auto") is not False)


# ---------- 데이터 내보내기 / 불러오기 / 초기화 ----------
EXPORT_MARK = "omr_grader_export.json"


def _data_lists() -> dict:
    return {"scans": [s["name"] for s in list_scans()],
            "rosters": sorted(f.name for f in ROSTERS.glob("roster_*.json")) if ROSTERS.exists() else [],
            "exams": sorted(f.name for f in CONFIG.glob("exam_*.json"))}


def export_data(scans: list[str], rosters: list[str], exams: list[str]) -> bytes:
    """선택한 판독 결과(폴더 통째로: 결과·이미지·원본 PDF·수동 확정·명단)·명단·답안 설정 → zip."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(EXPORT_MARK, json.dumps({"app": "OMR 채점기", "saved": time.strftime("%Y-%m-%d %H:%M"),
                                            "scans": scans, "rosters": rosters, "exams": exams}, ensure_ascii=False))
        for n in scans:
            d = OUTPUT / _safe(n)
            if not (d / "scan.json").is_file():
                raise ValueError(f"없는 판독 결과입니다: {n}")
            with lock_for(n):                    # 저장 도중의 반쯤 쓴 파일이 들어가지 않게
                for f in sorted(d.rglob("*")):
                    if f.is_file() and ".tmp" not in f.name:
                        z.write(f, "output/" + f.relative_to(OUTPUT).as_posix())
        for n in rosters:
            f = ROSTERS / _roster_file(n)
            if f.is_file():
                z.write(f, "rosters/" + f.name)
        for n in exams:
            fn = _safe(n)
            f = CONFIG / fn
            if fn.startswith("exam_") and fn.endswith(".json") and f.is_file():
                z.write(f, "config/" + fn)
    return buf.getvalue()


def _plan_import(z) -> dict:
    """zip 안의 항목을 검사해 {('scan', 이름)|('roster', 파일)|('exam', 파일): [멤버…]} 로 묶는다."""
    names = z.namelist()
    if EXPORT_MARK not in names:
        raise ValueError("OMR 채점기에서 내보낸 파일이 아닙니다")
    if sum(i.file_size for i in z.infolist()) > 4 << 30:
        raise ValueError("파일이 너무 큽니다")
    plan: dict = {}
    for m in names:
        if m == EXPORT_MARK or m.endswith("/"):
            continue
        parts = m.split("/")
        if any(p in ("", ".", "..") or not _SAFE.match(p) for p in parts):
            raise ValueError(f"잘못된 경로가 들어 있습니다: {m}")
        if parts[0] == "output" and len(parts) >= 3:
            plan.setdefault(("scan", parts[1]), []).append(m)
        elif parts[0] == "rosters" and len(parts) == 2 and parts[1].startswith("roster_") and parts[1].endswith(".json"):
            plan[("roster", parts[1])] = [m]
        elif parts[0] == "config" and len(parts) == 2 and parts[1].startswith("exam_") and parts[1].endswith(".json"):
            plan[("exam", parts[1])] = [m]
        else:
            raise ValueError(f"알 수 없는 항목이 들어 있습니다: {m}")
    for (kind, n), ms in plan.items():
        if kind == "scan" and f"output/{n}/scan.json" not in ms:
            raise ValueError(f"판독 결과가 완전하지 않습니다: {n}")
    return plan


def _target(kind: str, n: str) -> Path:
    return {"scan": OUTPUT, "roster": ROSTERS, "exam": CONFIG}[kind] / n


def import_data(data: bytes, mode: str) -> dict:
    """mode: check(겹치는 항목만 알려줌) | overwrite(겹치면 덮어씀) | skip(겹치면 건너뜀)"""
    import io
    import zipfile
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("zip 파일이 아닙니다") from None
    with z:
        plan = _plan_import(z)
        exists = lambda k, n: (_target(k, n) / "scan.json").is_file() if k == "scan" else _target(k, n).is_file()
        conflicts = [{"kind": k, "name": n} for (k, n) in plan if exists(k, n)]
        if mode == "check":
            return {"conflicts": conflicts, "count": len(plan)}
        # 1) 먼저 전부 검사한다: zip 손상, 모든 .json 이 읽히는지. 하나라도 문제면 아무것도 바꾸지 않는다
        bad = z.testzip()
        if bad:
            raise ValueError(f"zip 파일이 손상되었습니다: {bad}")
        todo = [(k, n, ms) for (k, n), ms in plan.items() if not (exists(k, n) and mode != "overwrite")]
        for k, n, ms in todo:
            for m in ms:
                if m.endswith(".json"):
                    try:
                        json.loads(z.read(m).decode("utf-8"))
                    except ValueError:
                        raise ValueError(f"깨진 파일이 들어 있어 불러오지 않았습니다: {m}") from None
        # 2) 임시 폴더에 모두 푼다
        st = stamp()
        tmp = ROOT / f"_import_{st}"
        bak = BACKUP / f"import_{st}"
        moved: list[tuple[Path, Path]] = []     # (원래 자리, 옮겨 둔 자리) — 실패하면 되돌린다
        placed: list[Path] = []
        try:
            for k, n, ms in todo:
                for m in ms:
                    dst = tmp / Path(*m.split("/"))
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(z.read(m))
            # 3) 기존 것은 backup/ 으로 옮기고, 새 것을 제자리로 옮긴다 (이름 바꾸기만 하므로 빠르다)
            for k, n, ms in todo:
                target = _target(k, n)
                src = tmp / {"scan": "output", "roster": "rosters", "exam": "config"}[k] / n
                if target.exists():
                    keep = bak / {"scan": "output", "roster": "rosters", "exam": "config"}[k] / n
                    keep.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(target), str(keep))
                    moved.append((target, keep))
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(target))
                placed.append(target)
        except Exception:
            for p in placed:                     # 되돌리기: 새로 넣은 것을 빼고, 옮겨 둔 것을 제자리로
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
            for orig, keep in reversed(moved):
                if keep.exists():
                    shutil.move(str(keep), str(orig))
            raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        done = {"scans": [], "rosters": [], "exams": [], "skipped": [], "backup": str(bak) if moved else ""}
        for (k, n) in plan:
            if any(k == a and n == b for a, b, _ in todo):
                done[k + "s"].append(n)
            else:
                done["skipped"].append(n)
        return done


def reset_data() -> dict:
    """판독 결과·명단·답안 설정을 모두 지운다 (용지 템플릿 sheet_*.json 은 남긴다)."""
    L = _data_lists()
    for n in L["scans"]:
        shutil.rmtree(OUTPUT / n, ignore_errors=True)
    for n in L["rosters"]:
        (ROSTERS / n).unlink(missing_ok=True)
    for n in L["exams"]:
        (CONFIG / n).unlink(missing_ok=True)
    return {k: len(v) for k, v in L.items()}


class Handler(BaseHTTPRequestHandler):
    server_version = f"OMRGrader/{__version__}"

    def log_message(self, fmt, *args):  # 조용히
        pass

    # ---------- 응답 도우미 ----------
    def _send(self, body: bytes, ctype: str, status=HTTPStatus.OK, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=HTTPStatus.OK):
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", status)

    def _file(self, path: Path, base: Path):
        path = path.resolve()
        if base.resolve() not in path.parents or not path.is_file():
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        ctype = {".html": "text/html; charset=utf-8", ".jpg": "image/jpeg", ".png": "image/png",
                 ".json": "application/json; charset=utf-8",
                 ".js": "text/javascript", ".css": "text/css"}.get(path.suffix, "application/octet-stream")
        self._send(path.read_bytes(), ctype)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(n) if n else b""

    def _update(self):
        # 다른 웹사이트가 이 PC의 채점기에 업데이트를 시키지 못하게, 이 화면에서 온 요청만 받는다
        host = self.headers.get("Host", "")
        if host.split(":")[0] not in ("127.0.0.1", "localhost") or self.headers.get("Origin") != f"http://{host}":
            return self._json({"error": "이 화면에서만 업데이트할 수 있습니다"}, HTTPStatus.FORBIDDEN)
        if os.environ.get("OMR_SUPERVISED") != "1":
            return self._json({"error": "'OMR채점기 실행.bat'으로 켠 뒤 업데이트하세요"}, HTTPStatus.CONFLICT)
        if not _lock.acquire(blocking=False):
            return self._json({"error": "판독이 진행 중입니다. 끝난 뒤 업데이트하세요"}, HTTPStatus.CONFLICT)
        try:
            update.stage(str(json.loads(self._body() or b"{}").get("version")))
        except BaseException:
            _lock.release()
            raise
        self._json({"restarting": True})          # 잠금은 풀지 않는다: 꺼질 때까지 새 판독을 막는다
        self.server.exit_code = update.RESTART
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    # ---------- 라우팅 ----------
    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p in ("/", "/index.html"):
                return self._file(WEB / "index.html", WEB)
            if p == "/api/scans":
                return self._json(list_scans())
            if p.startswith("/api/scan/"):
                name = _safe(p[len("/api/scan/"):])
                s = load_scan(name)
                if not s:
                    return self._json({"error": "없음"}, HTTPStatus.NOT_FOUND)
                with lock_for(name):
                    s["manual_state"] = read_json(OUTPUT / name / "manual.json", {}) or {}
                return self._json(s)
            if p == "/api/version":
                return self._json({"version": __version__})
            if p == "/api/update":
                return self._json(update.check(force="force" in parse_qs(u.query)))
            if p == "/api/progress":
                return self._json(_progress)
            if p == "/api/layout":
                return self._json(_layout())
            if p.startswith("/out/"):
                rel = unquote(p[len("/out/"):])
                f = OUTPUT / rel
                # 답안지 이미지가 없으면(폴더를 옮기다 빠졌거나 저장 실패) 원본 PDF로 그 자리에서 다시 만든다
                m = _IMG_RE.fullmatch(rel)
                if m and not f.is_file() and (OUTPUT / _safe(m[1])).is_dir():
                    regen_images(_safe(m[1]), int(m[2]))
                return self._file(f, OUTPUT)
            if p == "/api/exams":
                out = []
                for f in sorted(CONFIG.glob("exam_*.json")):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:  # noqa: BLE001
                        d = {}
                    out.append({"file": f.name, "title": d.get("title") or f.stem[5:],
                                "n_questions": d.get("n_questions")})
                return self._json(out)
            if p.startswith("/api/exam/"):
                f = CONFIG / _safe(p[len("/api/exam/"):])
                return self._file(f, CONFIG)
            if p == "/api/rosters":
                out = []
                for f in sorted(ROSTERS.glob("roster_*.json")):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:  # noqa: BLE001
                        continue
                    out.append({"file": f.name, "title": d.get("title") or f.stem[7:],
                                "count": len(d.get("roster", [])), "time": d.get("saved", "")})
                return self._json(out)
            if p.startswith("/api/roster/"):
                return self._file(ROSTERS / _roster_file(p[len("/api/roster/"):]), ROSTERS)
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)

    def do_POST(self):
        u = urlparse(self.path)
        p, qs = u.path, parse_qs(u.query)
        try:
            if p == "/api/data/export":
                d = json.loads(self._body() or b"{}")
                data = export_data(d.get("scans") or [], d.get("rosters") or [], d.get("exams") or [])
                fn = quote(f"OMR채점기_데이터_{time.strftime('%Y%m%d_%H%M')}.zip")
                return self._send(data, "application/zip",
                                  extra={"Content-Disposition": f"attachment; filename*=UTF-8''{fn}"})
            if p in ("/api/data/import", "/api/data/reset"):
                if not _lock.acquire(blocking=False):
                    return self._json({"error": "판독이 진행 중입니다. 끝난 뒤 다시 하세요"}, HTTPStatus.CONFLICT)
                try:
                    if p == "/api/data/import":
                        mode = qs.get("mode", ["check"])[0]
                        if mode not in ("check", "overwrite", "skip"):
                            raise ValueError("mode")
                        return self._json(import_data(self._body(), mode))
                    d = json.loads(self._body() or b"{}")
                    if d.get("confirm") != "초기화":
                        raise ValueError("확인 문구가 맞지 않습니다")
                    return self._json({"deleted": reset_data()})
                finally:
                    _lock.release()
            if p == "/api/update":
                return self._update()
            if p == "/api/scan-cancel":
                _cancel.set()
                return self._json({"cancelling": bool(_progress.get("running"))})
            if p == "/api/scan":
                name = _safe(qs.get("name", ["scan"])[0])
                pages = qs.get("pages", [""])[0] or None
                pdf = self._body()
                if not pdf.startswith(b"%PDF"):
                    return self._json({"error": "PDF 파일이 아닙니다"}, HTTPStatus.BAD_REQUEST)
                # 같은 이름의 판독 결과가 이미 있으면 묻는다. 그대로 덮으면 옛 수동 확정(학번·서술형)이
                # 쪽 번호만 같은 새 종이에 붙어 엉뚱한 학생으로 채점된다
                old = OUTPUT / name
                overwrite = qs.get("overwrite", [""])[0] == "1"
                if (old / "scan.json").exists() and not overwrite:
                    return self._json({"error": f"'{name}' 판독 결과가 이미 있습니다", "exists": True},
                                      HTTPStatus.CONFLICT)
                if not _lock.acquire(blocking=False):
                    return self._json({"error": "다른 판독이 진행 중입니다"}, HTTPStatus.CONFLICT)
                kept = None
                try:
                    if old.exists() and overwrite:      # 덮어쓰기: 이전 결과는 backup/ 으로 옮겨 두고 새로 시작
                        with lock_for(name):
                            kept = BACKUP / f"{name}_{stamp()}"
                            kept.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(old), str(kept))
                    _cancel.clear()
                    _progress.update(done=0, total=0, running=True)
                    scan = scan_pdf(pdf, name, pages,
                                    progress=lambda d, t: _progress.update(done=d, total=t),
                                    cancel=_cancel.is_set)
                    kept = None
                except ScanCancelled as e:
                    return self._json({"error": str(e), "cancelled": True}, HTTPStatus.CONFLICT)
                finally:
                    if kept is not None and kept.exists():   # 취소·오류: 이전 결과를 제자리로
                        shutil.rmtree(old, ignore_errors=True)
                        shutil.move(str(kept), str(old))
                    _progress["running"] = False
                    _lock.release()
                return self._json(scan)
            if p.startswith("/api/rescan/") or p.startswith("/api/replace/"):
                re_ = p.startswith("/api/rescan/")
                name = _safe(p.split("/", 3)[3])
                pdf = self._body()
                if pdf and not pdf.startswith(b"%PDF"):
                    return self._json({"error": "PDF 파일이 아닙니다"}, HTTPStatus.BAD_REQUEST)
                if not re_ and not pdf:
                    return self._json({"error": "새로 스캔한 PDF가 필요합니다"}, HTTPStatus.BAD_REQUEST)
                if not _lock.acquire(blocking=False):
                    return self._json({"error": "다른 판독이 진행 중입니다"}, HTTPStatus.CONFLICT)
                try:
                    _progress.update(done=0, total=0, running=True)
                    if re_:
                        pages = [int(x) for x in qs.get("pages", [""])[0].split(",") if x.strip()]
                        if not pages:
                            raise ValueError("다시 판독할 쪽이 없습니다")
                        scan = rescan_pages(name, pages, pdf or None,
                                            progress=lambda d, t: _progress.update(done=d, total=t))
                    else:
                        src = qs.get("src", [""])[0]
                        scan = replace_page(name, int(qs["page"][0]), pdf, int(src) if src else None)
                except NeedSource as e:
                    return self._json({"error": str(e), "need_pdf": True}, HTTPStatus.CONFLICT)
                except NeedSrcPage as e:
                    return self._json({"error": str(e), "need_src": True, "pages": e.pages}, HTTPStatus.CONFLICT)
                finally:
                    _progress["running"] = False
                    _lock.release()
                return self._json(scan)
            if p.startswith("/api/manual/"):
                name = _safe(p[len("/api/manual/"):])
                if load_scan(name) is None:
                    raise ValueError("판독 결과가 없습니다")
                d = json.loads(self._body())
                mf = OUTPUT / name / "manual.json"
                # 판독 결과마다 잠금: 동시에 두 저장이 오면 차례로 쓴다(반쯤 쓴 파일이 남지 않게 임시 파일 → 바꿔치기)
                with lock_for(name):
                    try:
                        cur = read_json(mf, {}) or {}
                    except ValueError:
                        cur = {}
                    rev = int(cur.get("rev") or 0)
                    # 다른 탭·창이 그사이 저장했으면(rev 가 다르면) 옛 화면이 새 내용을 덮지 않게 막는다
                    if d.get("rev") is not None and not d.get("force") and int(d["rev"]) != rev:
                        return self._json({"error": "다른 창에서 이 판독 결과가 바뀌었습니다", "stale": True, "rev": rev},
                                          HTTPStatus.CONFLICT)
                    state = {"rev": rev + 1, "manual": d.get("manual", {}), "id_manual": d.get("id_manual", {}),
                             "essay": d.get("essay", {}),
                             "roster": d.get("roster", []), "roster_file": d.get("roster_file"), "exam": d.get("exam"),
                             "exam_file": d.get("exam_file")}
                    write_json(mf, state, backup=True, indent=1)
                return self._json({"saved": True, "rev": rev + 1})
            if p.startswith("/api/roster/"):
                fname = _roster_file(p[len("/api/roster/"):])
                d = json.loads(self._body())
                roster = [{"sid": str(r.get("sid", "")), "name": str(r.get("name", "")),
                           "status": str(r.get("status", ""))} for r in d.get("roster", []) if r.get("sid")]
                ROSTERS.mkdir(exist_ok=True)
                write_json(ROSTERS / fname,
                           {"title": str(d.get("title", "")), "saved": time.strftime("%Y-%m-%d %H:%M"), "roster": roster},
                           indent=1)
                return self._json({"saved": fname, "count": len(roster)})
            if p.startswith("/api/exam/"):
                fname = _safe(p[len("/api/exam/"):])
                if not (fname.startswith("exam_") and fname.endswith(".json")):
                    raise ValueError("파일명은 exam_*.json 형식이어야 합니다")
                _exam_from(json.loads(self._body())).save(CONFIG / fname)
                return self._json({"saved": fname})
            if p in ("/api/grade", "/api/export"):
                d = json.loads(self._body())
                cfg, groups, combined = _grade_groups(d)
                if p == "/api/grade":
                    if "groups" not in d:          # 예전 단일 형식
                        return self._json(groups[0])
                    return self._json({"groups": groups, "combined": combined})
                W = {"학번": 12, "성명": 14, "비고": 18, "중복문항": 10, "검토문항": 10, "쪽": 5}
                KEEP = ("학번", "성명", "객관식", "서술형", "총점", "점수")   # 엑셀에는 이 열만
                def slim(t):
                    ix = [i for i, h in enumerate(t["header"]) if h in KEEP]
                    return [t["header"][i] for i in ix], [[r[i] if i < len(r) else "" for i in ix] for r in t["rows"]]
                widths = [W.get(h, 8) for h in slim(groups[0]["table"])[0]]
                used: set = set()
                two = len(groups) > 1
                sheets = []
                for g in groups:
                    hd, rows = slim(g["table"])
                    sheets.append((_sheet(f"성적 {g['scan']}" if two else "성적", used), hd, rows, widths))
                # 엑셀에는 성적만 (문항 분석은 화면·HTML 보고서에서 본다)
                data = build_xlsx(sheets)
                fn = quote("+".join(g["scan"] for g in groups) + "_성적.xlsx")
                return self._send(data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                  extra={"Content-Disposition": f"attachment; filename*=UTF-8''{fn}"})
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)


    def do_DELETE(self):
        p = urlparse(self.path).path
        try:
            if p.startswith("/api/roster/"):
                f = ROSTERS / _roster_file(p[len("/api/roster/"):])
                if not f.is_file():
                    raise ValueError("없는 명단입니다")
                f.unlink()
                return self._json({"deleted": f.name})
            if p.startswith("/api/scan/"):
                name = _safe(p[len("/api/scan/"):])
                d = (OUTPUT / name).resolve()
                if OUTPUT.resolve() not in d.parents or not (d / "scan.json").is_file():
                    raise ValueError("없는 판독 결과입니다")
                if _progress.get("running"):
                    raise ValueError("판독이 진행 중입니다. 끝난 뒤 삭제하세요")
                shutil.rmtree(d)
                return self._json({"deleted": name})
            if p.startswith("/api/exam/"):
                fname = _safe(p[len("/api/exam/"):])
                f = CONFIG / fname
                if not (fname.startswith("exam_") and fname.endswith(".json")) or not f.is_file():
                    raise ValueError("없는 설정입니다")
                f.unlink()
                return self._json({"deleted": fname})
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)


class _Server(ThreadingHTTPServer):
    # 기본값(True)이면 Windows에서 같은 포트에 두 번째 서버가 겹쳐 뜨고, 요청이 엉뚱한(예전) 쪽으로 갈 수 있다
    allow_reuse_address = False
    exit_code = 0


def _port_busy(host: str, port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _is_omr(host: str, port: int) -> bool:
    import http.client
    c = http.client.HTTPConnection(host, port, timeout=2)
    try:
        c.request("GET", "/api/version")
        return (c.getresponse().getheader("Server") or "").startswith("OMRGrader/")
    except (OSError, http.client.HTTPException):
        return False
    finally:
        c.close()


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> int:
    first = port
    while port < first + 20 and _port_busy(host, port) and not _is_omr(host, port):
        port += 1                       # 다른 프로그램이 쓰는 포트면 다음 번호로
    if _port_busy(host, port):
        raise SystemExit(
            f"\n이미 다른 OMR 채점기가 실행 중입니다 ({host}:{port}).\n"
            "다른 폴더(예: USB, 예전 복사본)에서 연 것일 수 있습니다.\n"
            "열려 있는 검은 창(OMR 채점기)을 모두 닫은 뒤 이 파일을 다시 실행하세요.")
    try:
        httpd = _Server((host, port), Handler)
    except OSError as e:
        raise SystemExit(f"\n{port}번 포트를 쓸 수 없습니다: {e}\n열려 있는 OMR 채점기 창을 닫고 다시 실행하세요.")
    update.started()
    url = f"http://{host}:{port}/"
    print(f"OMR 채점기: {url}  (종료: Ctrl+C)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()
    return httpd.exit_code
