"""채점: 시험 설정(문항 수·정답·배점) + 판독 결과 + 명단 → 점수/매칭/통계/내보내기 표.

배점: 구간 규칙 (+ 선택적 개별 예외)
    {"segments": [{"from": 1, "pts": 3}, {"from": 16, "pts": 4}], "overrides": {}}
    → 1~15번 3점, 16번~끝 4점. 구간은 몇 개든 추가할 수 있다.
    예전 형식 {"low": 3, "high": 4, "split_at": 16} 도 그대로 읽는다.

정답 (문항별 리스트):  [3] 단일 / [2, 4] 복수정답 / "ALL" 전원정답 / null 미입력(채점 제외)
일괄 입력 문자열:  "33334 12(24)12 *3?.."
    숫자 1~5 = 정답, (24) = 복수정답, * = 전원정답, ? 또는 . = 미입력, 공백은 무시
    읽지 못할 글자가 있으면 오류를 낸다: 빼고 읽으면 그 뒤 정답이 한 칸씩 밀려 모두 틀리게 채점된다
    (예전 쉼표형 "3,1,2/4,*,?" 도 읽는다)

판독 상태별 처리:
    MULTI(중복 마킹) → 오답, '중복'으로 기록 / BLANK → 오답, 공백으로 기록
    AMBIG(흐림·지운 흔적) → 가장 진한 답으로 잠정 채점 + 검토 표시
명단 매칭: 학번 일치 → 매칭 / 판독 '?' 자리 또는 한 자리만 다른 학번이 명단에 하나뿐 → 추정
학적상태: 명단의 status 가 비어 있거나 '재학' 등이 아니면(휴학·수강철회 …) 채점에서 제외하되
    명단에는 남긴다 (점수 칸 공백, 비고에 상태 기록, 통계·문항분석에서 제외).
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ExamConfig:
    title: str = ""
    n_questions: int = 20
    key: list = field(default_factory=list)
    points: dict = field(default_factory=lambda: {"segments": [{"from": 1, "pts": 1}], "overrides": {}})
    essay: float = 0          # 서술형 배점(만점). 학생별 점수는 사람이 입력한다
    essay_auto: bool = True   # True면 화면에서 서술형 배점 = 100 − 객관식 배점으로 맞춘다

    def segments(self) -> list[dict]:
        """[{from, pts}, ...] (from 오름차순, 첫 구간은 항상 1번부터)."""
        return point_segments(self.points)

    def point_of(self, q: int) -> float:
        ov = self.points.get("overrides") or {}
        if str(q) in ov:
            return float(ov[str(q)])
        pts = 0.0
        for s in self.segments():
            if s["from"] <= q:
                pts = s["pts"]
        return pts

    def point_list(self) -> list[float]:
        return [self.point_of(q) for q in range(1, self.n_questions + 1)]

    def key_of(self, q: int):
        return self.key[q - 1] if q - 1 < len(self.key) else None

    @classmethod
    def load(cls, path: str | Path) -> "ExamConfig":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        cfg = cls(**d)
        if isinstance(cfg.key, str):
            cfg.key = parse_key(cfg.key)
        return cfg

    def save(self, path: str | Path) -> None:
        from .store import write_json
        write_json(path, self.__dict__, indent=2)


def point_segments(p: dict) -> list[dict]:
    if p.get("segments"):
        segs = sorted(({"from": max(1, int(s["from"])), "pts": float(s["pts"])} for s in p["segments"]),
                      key=lambda s: s["from"])
    else:  # 예전 2구간 형식
        low, high, split = float(p.get("low", 1)), float(p.get("high", p.get("low", 1))), int(p.get("split_at", 999))
        segs = [{"from": 1, "pts": high if split <= 1 else low}]
        if split > 1:
            segs.append({"from": split, "pts": high})
    segs[0]["from"] = 1
    out: list[dict] = []
    for s in segs:                      # 같은 시작 번호는 뒤의 것이 이긴다
        if out and out[-1]["from"] == s["from"]:
            out[-1] = s
        else:
            out.append(s)
    return out


# 학적상태: 이 값들(또는 빈칸)만 채점한다. 그 밖의 값은 채점 제외·명단 유지.
NORMAL_STATUS = {"", "재학", "재학생", "재적", "정상", "-", "o", "O"}


def is_excluded(entry: dict | None) -> bool:
    return bool(entry) and str(entry.get("status") or "").strip() not in NORMAL_STATUS


_TOKEN = re.compile(r"\(\s*([1-5]+)\s*\)|([1-5])|(\*)|([?.])")


_OLD = re.compile(r"[1-5](?:/[1-5])*|[*?.]?")


def total_of(points) -> float:
    """점수 더하기. 0.1 같은 소수는 정확히 담기지 않아 그냥 더하면 만점이 98.99999999999994 가 된다.
    더하는 차례와 상관없는 합(fsum)을 소수 6자리에서 맞춘다."""
    return round(math.fsum(points), 6)


def parse_key(text: str) -> list:
    """'33334 12(24)1*' → [[3],[3],[3],[3],[4],[1],[2],[2,4],[1],'ALL']"""
    text = text.strip()
    if "," in text and all(_OLD.fullmatch(t.strip()) for t in text.split(",")):  # 예전 쉼표형: 칸마다 한 문항
        out = []
        for t in (x.strip() for x in text.split(",")):
            if t in ("", "?", "."):
                out.append(None)
            elif t == "*":
                out.append("ALL")
            else:
                out.append(sorted({int(x) for x in t.split("/")}))
        return out
    rest = re.sub(r"[\s,]", "", _TOKEN.sub("", text))
    if rest:
        raise ValueError(f"정답에 읽을 수 없는 글자가 있습니다: {rest[:10]} (1~5, (24), *, ? 만 씁니다)")
    out = []
    for multi, one, star, none in _TOKEN.findall(text):
        if multi:
            out.append(sorted({int(c) for c in multi}))
        elif one:
            out.append([int(one)])
        elif star:
            out.append("ALL")
        else:
            out.append(None)
    return out


def _is_correct(choice, key) -> bool | None:
    if key is None:
        return None
    if key == "ALL":
        return True
    return choice is not None and choice in key


# ---------------- 명단 매칭 ----------------
def _candidates(sid: str, roster_ids: list[str]) -> list[str]:
    """1순위: '?' 자리만 아무 숫자로 보고 나머지가 모두 같은 학번.
    1순위가 없을 때만 2순위: 한 자리만 다른 학번(판독 오류 1자리 가정)."""
    def diff(rid):
        return sum(1 for a, b in zip(sid, rid) if a != "?" and a != b)
    same_len = [rid for rid in roster_ids if len(rid) == len(sid)]
    exact = [rid for rid in same_len if diff(rid) == 0]
    return exact if exact else [rid for rid in same_len if diff(rid) == 1]


def match_roster(rows: list[dict], roster: list[dict], id_manual: dict) -> None:
    """rows 에 name / match / roster_sid 를 채운다.
    match: exact | manual | guess | none | dup | noroster"""
    by_id = {r["sid"]: r for r in roster}
    # 이미 정확히 매칭된 학생은 추정 후보에서 뺀다
    exact_taken = {row["student_id"] for row in rows if row.get("student_id") in by_id}
    ids = [r["sid"] for r in roster if r["sid"] not in exact_taken]
    for row in rows:
        if not row.get("ok"):
            # 판독 실패: 사람이 학번(또는 이름)을 넣었으면 그 학생으로 연결 → 미응시 목록에서 빠진다
            sid = row.get("student_id") or ""
            if sid in by_id:
                row.update(name=by_id[sid]["name"], match="manual", roster_sid=sid)
            else:
                row.update(name="", match="none" if roster else "noroster", roster_sid=None)
            continue
        sid = row["student_id"]
        if not roster:
            row.update(name="", match="noroster", roster_sid=None)
        elif sid in by_id:
            manual = str(row["page"]) in id_manual
            row.update(name=by_id[sid]["name"], match="manual" if manual else "exact", roster_sid=sid)
        elif str(row["page"]) in id_manual:
            # 사람이 넣은 학번이 명단에 없으면 추정하지 않는다(오타가 한 자리 다른 학생에게 붙는 것을 막음)
            row.update(name="", match="none", roster_sid=None)
        else:
            c = _candidates(sid, ids)
            if len(c) == 1:
                row.update(name=by_id[c[0]]["name"], match="guess", roster_sid=c[0])
            else:
                row.update(name="", match="none", roster_sid=None, candidates=c[:5])
    # 같은 학생에 답안지가 둘 이상 붙으면 표시
    seen: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("roster_sid"):
            seen.setdefault(row["roster_sid"], []).append(row)
    for sid, lst in seen.items():
        if len(lst) > 1:
            for row in lst:
                row["match"] = "dup"


# ---------------- 채점 ----------------
def _num(v):
    """숫자로 읽히는 유한한 값만 (nan·inf·'8.5점' 등은 None)."""
    try:
        x = None if v is None or str(v).strip() == "" else float(v)
    except (TypeError, ValueError):
        return None
    return x if x is not None and math.isfinite(x) else None


def _essay(raw, full: float):
    """서술형 점수 → (점수 | None, 상태). 상태: '' 정상 · 'missing' 미입력 · 'bad' 숫자 아님/범위 밖."""
    if full <= 0:
        return None, ""
    if raw is None or str(raw).strip() == "":
        return None, "missing"
    x = _num(raw)
    if x is None or x < 0 or x > full:
        return None, "bad"
    return x, ""


def grade(results: list[dict], cfg: ExamConfig, manual: dict | None = None,
          id_manual: dict | None = None, roster: list[dict] | None = None,
          essay: dict | None = None) -> dict:
    """manual = {"<page>": {"<q>": choice|None}}, id_manual = {"<page>": "학번"},
    roster = [{"sid": "2026...", "name": "홍길동"}, ...] (명단 순서 유지),
    essay = {"<page>": 서술형 점수}  (사람이 입력).
    판독 실패한 쪽도 manual 에 답이 들어 있으면(OMR 직접 입력) 그 답으로 채점한다 (typed=True)."""
    manual = manual or {}
    id_manual = id_manual or {}
    essay = essay or {}
    roster = [r for r in (roster or []) if r.get("sid")]
    nq = cfg.n_questions
    pts = cfg.point_list()
    graded_qs = [q for q in range(1, nq + 1) if cfg.key_of(q) is not None]
    full = total_of(pts[q - 1] for q in graded_qs)
    essay_full = float(cfg.essay or 0)

    rows = []
    for r in results:
        sid_override = id_manual.get(str(r["page"]))
        man = manual.get(str(r["page"]), {})
        # 서술형: 0~배점 안의 숫자만 점수로 쓴다. 비었거나 잘못된 값이면 총점을 비워 두고 비고에 적는다
        # (조용히 '총점 = 객관식'으로 나가거나 범위 밖 값이 더해지는 것을 막음)
        es, es_state = _essay(essay.get(str(r["page"])), essay_full)
        typed = not r.get("ok") and bool(man)
        if not r.get("ok") and not typed:
            rows.append({"page": r["page"], "ok": False, "error": r.get("error"),
                         "student_id": sid_override or "", "score": None, "replaced": r.get("replaced", False),
                         "essay": es, "essay_state": es_state, "total": None})
            continue
        answers, review, multi, blank = [], [], [], []
        got: list[float] = []            # 맞힌 문항의 배점
        for q in range(1, nq + 1):
            a = ({"choice": None, "status": "MANUAL", "marked": []} if typed
                 else r["answers"][str(q)])
            if typed:                              # OMR 직접 입력: 입력한 답만 (없는 문항은 무응답)
                choice, status = man.get(str(q)), "MANUAL"
            elif str(q) in man:                    # 사람이 확정한 값이 최우선
                choice, status = man[str(q)], "MANUAL"
            else:
                choice, status = a["choice"], a["status"]
            if status == "MULTI":                  # 중복 마킹 → 오답 + 기록
                choice = None
                multi.append(q)
            elif status == "AMBIG":
                review.append(q)
            elif choice is None:
                blank.append(q)
            ok = _is_correct(choice, cfg.key_of(q))
            if ok:
                got.append(pts[q - 1])
            answers.append({"q": q, "choice": choice, "status": status,
                            "read_status": a["status"], "marked": a["marked"], "correct": ok})
        score = total_of(got)
        rows.append({
            "page": r["page"], "ok": True, "typed": typed,
            "student_id": sid_override or ("" if typed else r["student_id"]),
            "read_id": "" if typed else r["student_id"],
            "id_ok": bool(sid_override) or (not typed and r["id_status"] == "OK"),
            "score": score, "full": full, "answers": answers,
            "essay": es, "essay_state": es_state,
            "total": None if es_state else total_of((score, es or 0)),
            "n_correct": len(got), "n_graded": len(graded_qs),
            "review": review, "multi": multi, "blank": blank,
            "retry": r.get("retry"), "replaced": r.get("replaced", False),
            # 컬러(붉은) 펜이라 마킹으로 치지 않은 칸: 학번 칸 + 채점하는 문항만 ('9번:4', '학번3:5')
            "color_ink": [] if typed else [x for x in r.get("color_ink", [])
                                           if x.startswith("학번") or int(x.split("번")[0]) <= cfg.n_questions],
        })

    match_roster(rows, roster, id_manual)
    by_id = {s["sid"]: s for s in roster}
    for row in rows:
        entry = by_id.get(row.get("roster_sid") or "")
        row["status"] = str((entry or {}).get("status") or "").strip()
        row["excluded"] = is_excluded(entry)
    counted = [r for r in rows if not r["excluded"]]
    return {"rows": rows, "stats": item_stats(counted, cfg), "full": full, "points": pts,
            "essay_full": essay_full, "full_total": total_of((full, essay_full)),
            "graded_questions": graded_qs, "summary": summary(counted),
            "table": export_table(rows, roster, nq, essay_full > 0), "absent": _absent(rows, roster)}


def _absent(rows, roster):
    taken = {r.get("roster_sid") for r in rows}
    return [s for s in roster if s["sid"] not in taken]


def answer_label(a: dict) -> str:
    """기록용 표기: 선택 번호 / 중복 → '중복' / 빈 칸 → '' (공백)."""
    if a["status"] == "MULTI":
        return "중복"
    return "" if a["choice"] is None else str(a["choice"])


_NOTE = {"guess": "학번 추정", "dup": "답안지 중복", "none": "명단 없음"}


def export_table(rows: list[dict], roster: list[dict], nq: int, with_essay: bool = False) -> dict:
    """내보내기 표. 명단이 있으면 명단 순서(미응시 포함) + 명단에 없는 답안지를 뒤에.
    with_essay: 점수 칸을 객관식 · 서술형 · 총점 세 칸으로 나눈다."""
    sc_head = ["객관식", "서술형", "총점"] if with_essay else ["점수"]
    header = ["학번", "성명"] + sc_head + ["정답수", "중복문항", "검토문항", "비고", "쪽"] + \
             [f"Q{q}" for q in range(1, nq + 1)]
    blank_sc = [""] * len(sc_head)

    def scores(row):
        if not with_essay:
            return [row["score"]]
        return [row["score"], "" if row.get("essay") is None else row["essay"],
                "" if row.get("total") is None else row["total"]]

    ESS = {"missing": "서술형 미입력", "bad": "서술형 값 확인"}

    def line(sid, name, row, note="", entry=None):
        if row is None:
            note = f"채점 제외({entry['status'].strip()})" if is_excluded(entry) else "미응시"
            return [sid, name] + blank_sc + ["", "", "", note, ""] + [""] * nq
        if not row.get("ok"):
            # 판독 실패: 서술형 점수는 따로 매긴 것이므로 그대로 내보낸다(객관식·총점은 빈칸)
            es = ["", "" if row.get("essay") is None else row["essay"], ""] if with_essay else blank_sc
            return [sid, name] + es + ["", "", "", "판독 실패", row["page"]] + [""] * nq
        if row.get("excluded"):
            return [sid, name] + blank_sc + ["", "", "", f"채점 제외({row['status']})", row["page"]] + \
                   [answer_label(a) for a in row["answers"]]
        notes = [n for n in (note, _NOTE.get(row["match"], ""), "" if row["id_ok"] else "학번 확인",
                             "OMR 직접 입력" if row.get("typed") else "",
                             "컬러 펜 무시 " + "·".join(row["color_ink"]) if row.get("color_ink") else "",
                             ESS.get(row.get("essay_state") or "", "")) if n]
        return [sid, name] + scores(row) + [row["n_correct"],
                " ".join(map(str, row["multi"])), " ".join(map(str, row["review"])),
                ", ".join(dict.fromkeys(notes)), row["page"]] + [answer_label(a) for a in row["answers"]]

    body = []
    if roster:
        by_sid: dict[str, list[dict]] = {}
        for r in rows:
            if r.get("roster_sid"):
                by_sid.setdefault(r["roster_sid"], []).append(r)
        for s in roster:
            lst = by_sid.get(s["sid"])
            if not lst:
                body.append(line(s["sid"], s["name"], None, entry=s))
            else:
                for r in lst:
                    body.append(line(s["sid"], s["name"], r))
        for r in rows:
            if not r.get("roster_sid"):
                body.append(line(_shown_sid(r.get("student_id")), "", r))
    else:
        for r in sorted(rows, key=lambda x: x["page"]):
            body.append(line(_shown_sid(r.get("student_id")), "", r))
    return {"header": header, "rows": body}


def _shown_sid(v) -> str:
    """학번을 한 자리도 못 읽어 전부 '?'면(학번 미기입) 빈칸으로 내보낸다."""
    v = str(v or "")
    return v if any(c.isdigit() for c in v) else ""


def item_stats(rows: list[dict], cfg: ExamConfig) -> list[dict]:
    """문항 분석: 정답률, 보기 분포, 변별도(상위27%-하위27% 정답률 차)."""
    ok_rows = [r for r in rows if r.get("ok")]
    if not ok_rows:
        return []
    ranked = sorted(ok_rows, key=lambda r: r["score"], reverse=True)
    k = max(1, round(len(ranked) * 0.27))
    upper, lower = ranked[:k], ranked[-k:]
    out = []
    for q in range(1, cfg.n_questions + 1):
        dist = {str(o): 0 for o in range(1, 6)}
        dist["중복"] = 0
        dist["무응답"] = 0
        n_ok = n_key = 0             # n_key: 이 문항에 정답이 있는 답안지 (두 PDF 중 한쪽 정답만 빈 경우를 가른다)
        for r in ok_rows:
            a = r["answers"][q - 1]
            dist[answer_label(a) or "무응답"] += 1
            n_ok += bool(a["correct"])
            n_key += a["correct"] is not None
        keyed = lambda grp: [g["answers"][q - 1]["correct"] for g in grp if g["answers"][q - 1]["correct"] is not None]
        up, low = keyed(upper), keyed(lower)
        out.append({"q": q, "points": cfg.point_of(q), "key": cfg.key_of(q), "dist": dist,
                    "p": round(n_ok / n_key, 3) if n_key else None,
                    "D": round(sum(up) / len(up) - sum(low) / len(low), 3) if up and low else None})
    return out


def summary(rows: list[dict]) -> dict:
    """총점(객관식 + 서술형) 기준 통계."""
    graded = [r for r in rows if r.get("ok") and r["score"] is not None]
    s = [r["total"] if "total" in r else r["score"] for r in graded]
    s = [x for x in s if x is not None]          # 서술형이 비었거나 잘못된 학생은 평균 등에서만 뺀다
    if not graded:
        return {}
    if not s:
        return {"n": len(graded)}
    s_sorted = sorted(s)
    k = len(s)
    mean = sum(s) / k
    sd = (sum((x - mean) ** 2 for x in s) / k) ** 0.5
    med = s_sorted[k // 2] if k % 2 else (s_sorted[k // 2 - 1] + s_sorted[k // 2]) / 2
    # n = 채점 인원(판독된 답안지 전부), n_total = 총점이 있는 인원(평균 등의 기준)
    return {"n": len(graded), "n_total": k, "mean": round(mean, 2), "sd": round(sd, 2), "median": med,
            "min": s_sorted[0], "max": s_sorted[-1]}


def stats_table(graded: dict) -> dict:
    header = ["문항", "배점", "정답", "정답률", "변별도", "①", "②", "③", "④", "⑤"]
    rows = []
    for s in graded["stats"]:
        key = "" if s["key"] is None else ("전원정답" if s["key"] == "ALL" else
                                           "PDF별" if s["key"] == "MIX" else "/".join(map(str, s["key"])))
        d = s["dist"]
        rows.append([s["q"], s["points"], key, s["p"], s["D"],
                     d["1"], d["2"], d["3"], d["4"], d["5"]])
    return {"header": header, "rows": rows}


def to_csv(graded: dict) -> str:
    """명령행용 CSV (Excel 호환 UTF-8 BOM). 답 칸: 번호 / '중복' / 공백."""
    buf = io.StringIO()
    w = csv.writer(buf)
    t = graded["table"]
    w.writerow(t["header"])
    w.writerows(t["rows"])
    w.writerow([])
    st = stats_table(graded)
    w.writerow(st["header"])
    w.writerows(st["rows"])
    return "﻿" + buf.getvalue()
