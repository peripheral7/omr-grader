"""회귀 테스트: 육안 확인한 샘플 5장의 학번/답안이 그대로 판독되는지.

실행:  python tests/test_samples.py      (pytest 가 있으면 pytest 로도 가능)
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from omr.grade import ExamConfig, grade, parse_key  # noqa: E402
from omr.pdf import iter_pages  # noqa: E402
from omr.read import Reader  # noqa: E402
from omr.template import SheetTemplate  # noqa: E402

N = 23
# 실제 답안지 샘플(학번·답)은 학생 개인정보라 저장소에 넣지 않는다.
# 이 PC에만 있는 tests/samples_local.json (git 제외) 형식:
#   {"pdf": "답안지 PDF 경로(이 폴더 기준 또는 절대 경로)",
#    "expected": {"쪽": ["손글씨와 대조한 학번", "1~23번 답 23글자"], ...}}
# 파일이나 PDF가 없으면 이 테스트는 건너뛴다.
LOCAL = ROOT / "tests" / "samples_local.json"


def _local_samples():
    import json
    if not LOCAL.is_file():
        return None, {}
    d = json.loads(LOCAL.read_text(encoding="utf-8"))
    pdf = Path(d["pdf"]) if Path(d["pdf"]).is_absolute() else ROOT / d["pdf"]
    return (pdf if pdf.is_file() else None), {int(k): tuple(v) for k, v in d["expected"].items()}


def test_samples():
    pdf, expected = _local_samples()
    if not pdf or not expected:
        print("샘플 판독: tests/samples_local.json 또는 그 PDF가 없어 건너뜀")
        return
    tpl = SheetTemplate.load(ROOT / "config" / "sheet_cis.json")
    reader = Reader(tpl)
    for page, img in iter_pages(str(pdf), list(expected)):
        res, _, clean = reader.read_page(img, page)
        assert clean is not None and clean.shape[1] > clean.shape[0]   # 가로형 정방향
        sid, ans = expected[page]
        assert res["ok"], res["error"]
        assert res["regions_ok"], res["region_notes"]
        assert res["student_id"] == sid, (page, res["student_id"])
        got = "".join(str(res["answers"][str(q)]["choice"] or ".") for q in range(1, N + 1))
        assert got == ans, (page, got)
        assert all(res["answers"][str(q)]["status"] == "OK" for q in range(1, N + 1))
        assert all(res["answers"][str(q)]["status"] == "BLANK" for q in range(N + 1, 61))


def test_grade_rules():
    a = lambda c, st="OK": {"choice": c, "status": st, "marked": [] if c is None else [c], "scores": []}
    answers = {str(q): a(3) for q in range(1, 61)}
    answers["2"] = {"choice": None, "status": "MULTI", "marked": [2, 3], "scores": []}
    answers["4"] = a(None, "BLANK")
    res = [{"page": 1, "ok": True, "student_id": "1", "id_status": "OK", "answers": answers}]
    cfg = ExamConfig(n_questions=5, key=parse_key("3,3,3,3,*"),
                     points={"low": 3, "high": 4, "split_at": 4, "overrides": {"5": 10}})
    g = grade(res, cfg)
    r = g["rows"][0]
    assert cfg.point_list() == [3, 3, 3, 4, 10]
    assert g["full"] == 23
    assert r["multi"] == [2] and r["blank"] == [4]
    assert r["score"] == 3 + 3 + 10          # Q2 중복=오답, Q4 빈칸=오답, Q5 전원정답
    assert parse_key("3,1,2/4,*,?") == [[3], [1], [2, 4], "ALL", None]
    assert parse_key("33 1(42)*?") == [[3], [3], [1], [2, 4], "ALL", None]
    # 기록: 중복 → '중복', 빈칸 → 공백
    t = g["table"]["rows"][0]
    assert t[8:13] == ["3", "중복", "3", "", "3"]


def test_roster_and_xlsx():
    import io
    import zipfile
    from xml.dom.minidom import parseString
    from omr.xlsx import build_xlsx
    a = {"choice": 1, "status": "OK", "marked": [1], "scores": []}
    mk = lambda p, sid: {"page": p, "ok": True, "student_id": sid, "id_status": "OK",
                         "answers": {str(q): dict(a) for q in range(1, 61)}}
    res = [mk(1, "2026000001"), mk(2, "20260000?2"), mk(3, "2026999999")]
    roster = [{"sid": "2026000002", "name": "나"}, {"sid": "2026000001", "name": "가"},
              {"sid": "2026000003", "name": "결시"}]
    g = grade(res, ExamConfig(n_questions=3, key=parse_key("111"),
                              points={"low": 1, "high": 1, "split_at": 99}), roster=roster)
    m = {r["page"]: r["match"] for r in g["rows"]}
    assert m == {1: "exact", 2: "guess", 3: "none"}
    order = [(row[0], row[1], row[6]) for row in g["table"]["rows"]]
    assert order == [("2026000002", "나", "학번 추정"), ("2026000001", "가", ""),
                     ("2026000003", "결시", "미응시"), ("2026999999", "", "명단 없음")]
    # 구간 배점(3구간) + 학적상태 제외
    cfg3 = ExamConfig(n_questions=6, key=parse_key("111111"),
                      points={"segments": [{"from": 1, "pts": 2}, {"from": 3, "pts": 3}, {"from": 5, "pts": 5}]})
    assert cfg3.point_list() == [2, 2, 3, 3, 5, 5]
    roster2 = roster + [{"sid": "2026999999", "name": "휴", "status": "휴학"}]
    roster2[0] = dict(roster2[0], status="재학")
    g2 = grade(res, cfg3, roster=roster2)
    ex = {r["page"]: r["excluded"] for r in g2["rows"]}
    assert ex == {1: False, 2: False, 3: True}
    assert g2["summary"]["n"] == 2
    last = g2["table"]["rows"][-1]
    assert last[:3] == ["2026999999", "휴", ""] and last[6] == "채점 제외(휴학)"
    data = build_xlsx([("성적", g["table"]["header"], g["table"]["rows"], None)])
    z = zipfile.ZipFile(io.BytesIO(data))
    for name in z.namelist():           # 모든 XML 이 올바른 형식인지
        parseString(z.read(name))


if __name__ == "__main__":
    test_grade_rules()
    print("채점 규칙 OK")
    test_roster_and_xlsx()
    print("명단 매칭·엑셀 OK")
    test_samples()
    print("샘플 판독 끝")
