"""속성 시험: 코드가 말없이 기대는 약속을 무작위 입력으로 깨 본다.

실행:  pip install pytest hypothesis  →  python -m pytest tests
실제 답안지 없이 돈다. 판독은 tests/synth.py 가 그린 합성 답안지로 본다.
"""
import io
import json
import random
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from xml.dom.minidom import parseString

import numpy as np
import pytest
from hypothesis import example, given, settings, strategies as st

settings.register_profile("omr", deadline=None)     # 값만 본다: 컴퓨터가 바쁠 때 시간 제한으로 실패하지 않게
settings.load_profile("omr")

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import synth  # noqa: E402
from omr import grade as G, scan as sc, server, store  # noqa: E402
from omr.align import dropout, percentile_u8  # noqa: E402
from omr.grade import ExamConfig, grade, parse_key  # noqa: E402
from omr.pdf import parse_page_spec  # noqa: E402
from omr.read import Reader  # noqa: E402
from omr.regions import cyan_mask  # noqa: E402
from omr.template import SheetTemplate  # noqa: E402
from omr.xlsx import build_xlsx  # noqa: E402

TPL = SheetTemplate.load(sc.DEFAULT_SHEET)
READER = Reader(TPL)
images = st.builds(lambda seed, h, w: np.random.default_rng(seed).integers(0, 256, (h, w, 3), dtype=np.uint8),
                   st.integers(0, 2**32), st.integers(1, 40), st.integers(1, 40))

# ---------------- 정답 문자열 ----------------
keys = st.lists(st.one_of(st.none(), st.just("ALL"),
                          st.sets(st.integers(1, 5), min_size=1).map(sorted)), max_size=60)


def key_text(k, comma):
    one = lambda x: "?" if x is None else "*" if x == "ALL" else \
        ("/".join(map(str, x)) if comma else str(x[0]) if len(x) == 1 else f"({''.join(map(str, x))})")
    return (", " if comma else "").join(map(one, k))


@given(keys)
def test_key_round_trip(k):
    assert parse_key(key_text(k, False)) == k
    if len(k) > 1:
        assert parse_key(key_text(k, True)) == k


@given(st.text("12345(24)*?., \n67890가/", max_size=30))
@example("33334, 13222")
@example("33634")
def test_key_never_shifts(text):
    """읽었다면 모든 값이 1~5 이고, 쓴 숫자가 하나도 빠지지 않는다. 아니면 ValueError."""
    try:
        got = parse_key(text)
    except ValueError:
        return
    nums = [x for k in got if isinstance(k, list) for x in k]
    assert all(1 <= x <= 5 for x in nums)
    assert not set(text) & set("67890가")
    assert set(map(str, nums)) == {c for c in text if c in "12345"}


# ---------------- 채점 ----------------
def ans(c, status=None):
    return {"choice": c, "status": status or ("BLANK" if c is None else "OK"), "marked": [] if c is None else [c], "scores": []}


def page(n, sid, choices):
    return {"page": n, "ok": True, "student_id": sid, "id_status": "OK",
            "answers": {str(q): a if isinstance(a, dict) else ans(a) for q, a in enumerate(choices, 1)}}


marks = st.one_of(st.none(), st.integers(1, 5), st.just({"choice": None, "status": "MULTI", "marked": [1, 2], "scores": []}))
cents = st.integers(0, 1000).map(lambda x: x / 100)


@given(st.data(), st.integers(1, 60), st.lists(cents, min_size=1, max_size=4), cents)
def test_score_is_exact(data, n, pts, essay_full):
    """점수 = 맞힌 문항 배점의 합(1/100 점 단위로 정확). 0 ≤ 점수 ≤ 만점, 다 맞히면 꼭 만점."""
    key = data.draw(st.lists(st.one_of(st.none(), st.just("ALL"), st.integers(1, 5).map(lambda x: [x])), min_size=n, max_size=n))
    got = data.draw(st.lists(marks, min_size=n, max_size=n))
    segs = [{"from": 1 + i * 7, "pts": p} for i, p in enumerate(pts)]
    cfg = ExamConfig(n_questions=n, key=key, points={"segments": segs}, essay=essay_full)
    best = [1 if k in (None, "ALL") else k[0] for k in key]
    g = grade([page(1, "1", got), page(2, "2", best)], cfg, essay={"1": 0, "2": essay_full})
    a, b = g["rows"]
    want = sum(round(p * 100) for p, r in zip(g["points"], a["answers"]) if r["correct"]) / 100
    assert a["score"] == want and 0 <= a["score"] <= g["full"]
    assert b["score"] == g["full"] and b["total"] == g["full_total"]
    assert all(r["correct"] is not True for r, k in zip(a["answers"], key) if r["status"] == "MULTI" and k != "ALL")


@given(st.randoms(use_true_random=False), st.integers(1, 25))
@settings(max_examples=60)
def test_matching(rnd, n):
    """명단 매칭: 누구에게 붙는지는 답안지 차례와 상관없고, 한 학생에 둘이 붙으면 모두 '중복'이며, 명단의 모두가 표에 있다."""
    ids = rnd.sample([f"20260{a}{b}{c}" for a in range(3) for b in range(3) for c in range(3)], n)
    roster = [{"sid": s, "name": f"학생{i}"} for i, s in enumerate(ids)]
    rows = []
    for i in range(1, rnd.randint(1, n + 3) + 1):
        s = list(rnd.choice(ids))
        if rnd.random() < .4:
            s[rnd.randrange(8)] = rnd.choice("?0123456789")
        rows.append(page(i, "".join(s), [1]) if rnd.random() < .85 else {"page": i, "ok": False, "error": "x"})
    typed = {str(r["page"]): rnd.choice(ids) for r in rows if not r["ok"] and rnd.random() < .7}
    cfg = ExamConfig(n_questions=1, key=[[1]])
    g = grade(rows, cfg, id_manual=typed, roster=roster)
    who = {r["page"]: (r["roster_sid"], r["match"]) for r in g["rows"]}
    mixed = rnd.sample(rows, len(rows))
    assert who == {r["page"]: (r["roster_sid"], r["match"]) for r in grade(mixed, cfg, id_manual=typed, roster=roster)["rows"]}
    linked = [s for s, _ in who.values() if s]
    assert all((m == "dup") == (linked.count(s) > 1) for s, m in who.values() if s)
    sure = {r["student_id"] for r in rows if r["ok"]} | set(typed.values())
    for r in g["rows"]:     # 임자가 정해진 학생은 추정 후보가 아니다
        if r["ok"] and r["student_id"] not in ids and r["roster_sid"]:
            assert r["roster_sid"] not in sure
    assert {r[0] for r in g["table"]["rows"]} >= set(ids)
    assert {s["sid"] for s in g["absent"]} == set(ids) - set(linked)


# ---------------- 쪽 범위 · 이름 · 파일 ----------------
@given(st.text("0123456789-~, a", max_size=12), st.integers(1, 30))
@example("1,1,2", 5)
@example("5-3", 5)
def test_page_spec(text, total):
    try:
        got = parse_page_spec(text, total)
    except ValueError:
        return
    assert got and len(set(got)) == len(got) and all(1 <= p <= total for p in got)


@given(st.text(max_size=12))
@example(".")
@example("..")
def test_safe_name_stays_inside(name):
    try:
        n = server._safe(name)
    except ValueError:
        return
    base = Path("/base").resolve()
    assert (base / n).resolve().parent == base


@given(st.lists(st.text(max_size=40), min_size=1, max_size=8))
@example(["성적 A", "성적 a"])
def test_sheet_names(names):
    used: set = set()
    out = [server._sheet(n, used) for n in names]
    assert len({x.casefold() for x in out}) == len(out) and all(0 < len(x) <= 31 for x in out)


cells = st.one_of(st.none(), st.text(max_size=20), st.integers(), st.floats(), st.booleans())


@given(st.text(min_size=1, max_size=10), st.lists(st.lists(cells, max_size=5), max_size=5))
@example("성적", [["홍\x0b길동"]])
def test_xlsx_is_valid_xml(name, rows):
    z = zipfile.ZipFile(io.BytesIO(build_xlsx([(name, ["머리"], rows, None)])))
    for n in z.namelist():
        parseString(z.read(n))


@given(st.lists(st.tuples(st.sampled_from(["ok", "crash", "torn"]), st.integers()), max_size=12))
@settings(max_examples=60)
def test_store_never_loses_last_good(ops):
    """바꿔치기 직전에 꺼지거나(crash) 본 파일이 밖에서 깨져도(torn) 읽히는 값은
    본 파일이 멀쩡하면 마지막으로 끝낸 저장, 깨졌으면 그 앞의 멀쩡했던 저장이다."""
    class Off(Exception):
        pass

    def boom(*_):
        raise Off
    real = store.os.replace
    with tempfile.TemporaryDirectory() as d:
        f, cur, bak = Path(d) / "manual.json", None, None         # None = 없거나 깨짐
        for op, v in ops:
            if op == "torn":
                if bak is None:
                    continue
                f.write_text('{"a":', encoding="utf-8")
                cur = None
            else:
                bak = cur if cur is not None else bak
                store.os.replace = boom if op == "crash" else real
                try:
                    store.write_json(f, [v], backup=True)
                    cur = [v]
                except Off:
                    pass
                finally:
                    store.os.replace = real
            assert store.read_json(f) == (cur if cur is not None else bak)


# ---------------- 판독: 빨라진 계산이 전과 같은 값인지 ----------------
@given(images, st.floats(0, 100))
def test_percentile_same(img, q):
    assert percentile_u8(img[:, :, 0], q) == pytest.approx(float(np.percentile(img[:, :, 0], q)), abs=1e-9)
    assert percentile_u8(img[:, :, 0], 75) == float(np.percentile(img[:, :, 0], 75))


@given(images)
def test_masks_same(img):
    assert (dropout(img) == img.max(axis=2)).all()
    assert (cyan_mask(img) == ((img[:, :, 1].astype(int) - img[:, :, 2]) > 40)).all()


def slow_scores(canvas, dark_b, points):
    """고치기 전 계산(버블마다 · 자리마다 따로)."""
    p, (H, W) = READER.p, dark_b.shape
    c = canvas.astype(np.int16)
    redness = c[:, :, 2] - np.maximum(c[:, :, 0], c[:, :, 1])
    red_b = dark_b & (redness >= READER._black_redness(canvas, dark_b) + p.red_px)
    s = int(round(p.search * 40))

    def fill(m, x, y):
        best = 0.0
        for ox in (-s, 0, s):
            for oy in (-s, 0, s):
                ys = np.clip(READER._dy + int(round(y)) + oy, 0, H - 1)
                xs = np.clip(READER._dx + int(round(x)) + ox, 0, W - 1)
                best = max(best, float(m[ys, xs].mean()))
        return best
    out, ink = [], []
    for x, y in points.tolist():
        f = fill(dark_b.astype(np.float32), x, y)
        red = f > 0 and not fill(red_b.astype(np.float32), x, y) < p.red_frac * f
        out.append(fill((dark_b & ~red_b).astype(np.float32), x, y) if red else f)
        ink.append(red and f >= p.thr_min - p.ambig_band)
    return out, ink


@given(st.integers(0, 2**32), st.floats(0, 1), st.floats(0, 1))
@settings(max_examples=40, deadline=None)
def test_scores_same(seed, share, redshare):
    r = np.random.default_rng(seed)
    canvas = r.integers(0, 256, (90, 110, 3), dtype=np.uint8)
    canvas[r.random((90, 110)) < redshare] = (20, 20, 140)
    dark_b = r.random((90, 110)) < share
    points = r.uniform(-5, 115, (12, 2))
    fill, ink = READER._scores(canvas, dark_b, points)
    assert (fill.tolist(), ink.tolist()) == slow_scores(canvas, dark_b, points)


@given(st.lists(st.floats(0, 1), min_size=5, max_size=5), st.floats(.25, .55), st.permutations(range(5)))
def test_decide(scores, thr, order):
    """OK · AMBIG 이면 고른 것이 가장 진한 칸, BLANK · MULTI 이면 고른 것이 없다. 칸 차례를 바꿔도 같은 판정."""
    r = READER._decide(scores, thr, [1, 2, 3, 4, 5])
    if r.status in ("OK", "AMBIG"):
        assert r.marked == [r.choice] and scores[r.choice - 1] == max(scores)
    else:
        assert r.choice is None and (len(r.marked) >= 2) == (r.status == "MULTI")
    p = READER._decide([scores[i] for i in order], thr, [1, 2, 3, 4, 5])
    assert p.status == r.status and p.scores == [r.scores[i] for i in order]


# ---------------- 판독: 합성 답안지 ----------------
def make(rnd):
    sid = "".join(rnd.choice("0123456789") for _ in range(10))
    return sid, {q: rnd.choice([[], [rnd.randint(1, 5)], [rnd.randint(1, 5)], rnd.sample(range(1, 6), 2)]) for q in range(1, 61)}


@given(st.randoms(use_true_random=False), st.floats(-.9, .9), st.sampled_from([0, 1, 2, 3]), st.floats(.5, 1))
@settings(max_examples=12, deadline=None)
def test_reads_what_was_marked(rnd, skew, turns, fill):
    """칠한 그대로 읽는다: 조금 기울거나 90도씩 돌아가도, 절반쯤만 칠해도."""
    sid, a = make(rnd)
    img = np.ascontiguousarray(np.rot90(synth.sheet(TPL, sid, a, skew, rnd.randrange(999), fill), turns))
    res = READER.read_page(img, 1)[0]
    assert res["ok"], res["error"]
    assert res["student_id"] == sid
    assert {q: sorted(res["answers"][str(q)]["marked"]) for q in a} == {q: sorted(v) for q, v in a.items()}


def scan_all(data, **kw):
    with tempfile.TemporaryDirectory() as d:
        old, sc.OUTPUT = sc.OUTPUT, Path(d)
        try:
            s = sc.scan_pdf(data, "x", **kw)
            return json.dumps(s["results"]), {f.name: f.read_bytes() for f in Path(d).rglob("*.jpg")}
        finally:
            sc.OUTPUT = old


def test_parallel_is_same_and_cancel_is_clean(monkeypatch):
    rnd = random.Random(3)
    want = [make(rnd) for _ in range(6)]
    pages = [synth.sheet(TPL, s, a, seed=i) for i, (s, a) in enumerate(want)]
    pages.insert(3, np.full_like(pages[0], 250))          # 판독이 안 되는 장(다시 시도하는 길)
    data = synth.pdf(pages)
    seen = []
    many = scan_all(data, progress=lambda d, t: seen.append(d))
    monkeypatch.setattr(sc, "WORKERS", 1)
    assert many == scan_all(data)
    assert seen == list(range(1, 8))
    assert [r["page"] for r in json.loads(many[0]) if not r["ok"]] == [4]
    with tempfile.TemporaryDirectory() as d:              # 취소하면 새 폴더가 남지 않고, 판독 스레드도 남지 않는다
        monkeypatch.setattr(sc, "OUTPUT", Path(d))
        monkeypatch.setattr(sc, "WORKERS", 4)
        polls = iter([False, False, False, True])
        with pytest.raises(sc.ScanCancelled):
            sc.scan_pdf(data, "x", cancel=lambda: next(polls))
        assert not list(Path(d).iterdir())
        with pytest.raises(ValueError):                   # 틀린 쪽 범위도 폴더를 남기지 않는다
            sc.scan_pdf(data, "x", pages="9-3")
        assert not list(Path(d).iterdir())
    assert not any("ThreadPool" in t.name for t in threading.enumerate())


def _item(rows_keys):
    """답·정답 쌍으로 만든 두 묶음을 통합 문항분석에 넣는다."""
    rows = []
    for choice, key in rows_keys:
        rows.append({"ok": True, "score": 0, "answers": [
            {"q": 1, "choice": choice, "status": "OK" if choice else "BLANK", "correct": G._is_correct(choice, key)}]})
    return G.item_stats(rows, G.ExamConfig(n_questions=1, key=["MIX"]))[0]


def test_item_rate_skips_pdf_without_key():
    """한쪽 PDF만 정답이 비면, 정답이 있는 쪽으로만 정답률을 낸다."""
    s = _item([(5, [5]), (5, [5]), (None, [5]), (1, [5])] + [(5, None)] * 4)
    assert s["p"] == 0.5
    assert _item([(5, None), (None, None)])["p"] is None


def test_five_and_blank():
    assert G._is_correct(5, [5]) and G._is_correct(5, [1, 5]) and G._is_correct(None, "ALL")
    assert G._is_correct(None, [5]) is False and G._is_correct(5, [1]) is False and G._is_correct(5, None) is None
