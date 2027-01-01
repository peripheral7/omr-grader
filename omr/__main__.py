"""명령행 진입점.

  python -m omr serve                                   웹 UI 실행
  python -m omr scan  <pdf> [--pages 1,3,9] [--name X]  판독만 (output/X/scan.json)
  python -m omr grade <name> --exam config/exam_x.json  채점 → output/X/X_graded.csv
  python -m omr calibrate <pdf> --pages 1,3,9           템플릿 비율 재측정
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv=None):
    ap = argparse.ArgumentParser(prog="omr", description="OMR 답안지 판독/채점기")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")

    s = sub.add_parser("scan")
    s.add_argument("pdf")
    s.add_argument("--pages", default=None, help="예: 1,3,9-12 (생략=전체)")
    s.add_argument("--name", default=None)

    s = sub.add_parser("grade")
    s.add_argument("name")
    s.add_argument("--exam", required=True)

    s = sub.add_parser("calibrate")
    s.add_argument("pdf")
    s.add_argument("--pages", default="1")

    a = ap.parse_args(argv)
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")

    if a.cmd == "serve":
        from .server import serve
        sys.exit(serve(port=a.port, open_browser=not a.no_browser))

    elif a.cmd == "scan":
        from .scan import scan_pdf
        name = a.name or Path(a.pdf).stem
        scan = scan_pdf(a.pdf, name, a.pages,
                        progress=lambda d, t: print(f"\r판독 {d}/{t}", end="", flush=True))
        print()
        for r in scan["results"]:
            if not r["ok"]:
                print(f"p{r['page']:>3}  오류: {r['error']}")
                continue
            amb = [q for q, v in r["answers"].items() if v["status"] == "AMBIG"]
            mul = [q for q, v in r["answers"].items() if v["status"] == "MULTI"]
            print(f"p{r['page']:>3}  ID {r['student_id']} {'' if r['id_status'] == 'OK' else '(확인)'}"
                  f"  thr={r['threshold']}  중복:{mul or '-'}  검토:{amb or '-'}"
                  f"{'' if r['regions_ok'] else '  영역경고:' + str(r['region_notes'])}")
        print(f"→ output/{name}/scan.json  ({scan['elapsed_s']}s)")

    elif a.cmd == "grade":
        from .grade import ExamConfig, grade, to_csv
        from .scan import OUTPUT, load_scan
        scan = load_scan(a.name)
        if scan is None:
            sys.exit(f"output/{a.name}/scan.json 이 없습니다. 먼저 scan 하세요.")
        cfg = ExamConfig.load(a.exam)
        g = grade(scan["results"], cfg)
        out = OUTPUT / a.name / f"{a.name}_graded.csv"
        out.write_text(to_csv(g), encoding="utf-8")
        for r in g["rows"]:
            if r.get("ok"):
                print(f"p{r['page']:>3}  {r['student_id']}  {r['score']:>5}/{r['full']}"
                      f"  중복:{r['multi'] or '-'}  검토:{r['review'] or '-'}")
        print("요약:", g["summary"], "\n→", out)

    elif a.cmd == "calibrate":
        from .calibrate import calibrate
        from .pdf import page_count, parse_page_spec
        from .scan import DEFAULT_SHEET
        from .template import SheetTemplate
        tpl = SheetTemplate.load(DEFAULT_SHEET)
        res = calibrate(a.pdf, parse_page_spec(a.pages, page_count(a.pdf)), tpl)
        for k, v in res.items():
            print(k, v)


if __name__ == "__main__":
    main()
