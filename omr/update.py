"""새 버전 확인과 바꾸기 (표준 라이브러리만 사용).

GitHub 릴리스의 update.json(버전·바뀐 점·크기·sha256)을 보고, 사용자가 누르면 프로그램 파일만 바꾼다.
  stage()     zip을 받아 검사한 뒤 .update/new 에 둔다. 쓰던 파일은 아직 그대로다.
  apply()     서버가 꺼진 사이 바꾼다. 이전 파일은 .update/prev 에 남긴다.
  rollback()  새 버전이 켜지지 않으면 이전 파일로 되돌린다.
apply·rollback 은 serve.py 가 부른다. 명단·판독 결과·정답(output, rosters, backup, config/exam_*)은
_ALLOWED 에 없어 어떤 경우에도 쓰거나 지우지 않는다.
git으로 받은 폴더는 파일을 직접 바꾸지 않고 릴리스 태그로 fast-forward 한다.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

from . import __version__

ROOT = Path(__file__).resolve().parent.parent
REPO = "peripheral7/omr-grader"
RELEASES = f"https://github.com/{REPO}/releases"
RESTART = 75                 # 서버가 이 코드로 끝나면 serve.py 가 바꾸고 다시 켠다
MAX_ZIP, MAX_TOTAL = 20 << 20, 60 << 20
EVERY_S = 6 * 3600
_ALLOWED = re.compile(r"\.gitignore|\.gitattributes|README\.md|CHANGELOG\.md|requirements\.txt|serve\.py|"
                      r"OMR채점기 실행\.bat|omr/\w+\.py|web/[\w\-]+(\.[\w\-]+)*\.(html|js|css)|"
                      r"tests/\w+\.py|tools/\w+\.(py|cs)|docs/[\w\-]+\.png|config/sheet_\w+\.json")
_VER = re.compile(r"\d{1,4}\.\d{1,4}\.\d{1,4}")
_cache: dict = {"at": 0.0, "manifest": None}


class UpdateError(Exception):
    """화면에 그대로 보여 주는 안내"""


def _dir() -> Path:
    return ROOT / ".update"


def _read(name: str) -> dict | None:
    try:
        return json.loads((_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(name: str, obj: dict) -> None:
    _dir().mkdir(exist_ok=True)
    tmp = _dir() / (name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _dir() / name)


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def newer(a: str, b: str) -> bool:
    return _ver(a) > _ver(b)


# ---------- 확인 ----------
def _test_feed() -> str | None:
    f = os.environ.get("OMR_UPDATE_FEED", "")
    return f if re.fullmatch(r"http://127\.0\.0\.1:\d+", f) else None      # 시험용


def _get(url: str, limit: int, timeout: float) -> bytes:
    rq = urllib.request.Request(url, headers={"User-Agent": "OMRGrader", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("너무 큼")
    return data


def read_manifest(raw: bytes) -> dict:
    m = json.loads(raw.decode("utf-8"))
    ok = (isinstance(m, dict) and _VER.fullmatch(str(m.get("version"))) and re.fullmatch(r"[\w.\-]+\.zip", str(m.get("zip")))
          and re.fullmatch(r"[0-9a-f]{64}", str(m.get("sha256"))) and isinstance(m.get("size"), int))
    if not ok or not 0 < m["size"] <= MAX_ZIP:
        raise ValueError("목록이 이상함")
    return m


def check(force: bool = False) -> dict:
    """{current, state: latest|available|offline, version, note, failed}"""
    out = {"current": __version__, "can": os.environ.get("OMR_SUPERVISED") == "1"}
    if force or _cache["manifest"] is None or time.time() - _cache["at"] > EVERY_S:
        try:
            base = _test_feed()
            url = f"{base}/update.json" if base else f"{RELEASES}/latest/download/update.json"
            _cache.update(at=time.time(), manifest=read_manifest(_get(url, 1 << 16, 6)))
        except Exception:  # noqa: BLE001  인터넷이 없거나 릴리스가 없으면 쓰던 버전으로 계속
            return {**out, "state": "offline"}
    m = _cache["manifest"]
    if not newer(m["version"], __version__):
        return {**out, "state": "latest"}
    bad = (_read("failed.json") or {}).get("version") == m["version"]
    return {**out, "state": "available", "version": m["version"], "note": str(m.get("note") or "")[:200], "failed": bad}


# ---------- 받기 ----------
def open_zip(data: bytes, version: str) -> dict[str, bytes]:
    """zip 안의 프로그램 파일. 허용한 이름이 아니거나 이 PC의 Python으로 열리지 않으면 거절한다"""
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if sum(i.file_size for i in infos) > MAX_TOTAL:
            raise UpdateError("받은 파일이 너무 큽니다")
        for i in infos:
            if not _ALLOWED.fullmatch(i.filename):
                raise UpdateError(f"받은 파일에 모르는 이름이 있습니다: {i.filename}")
            files[i.filename] = z.read(i)
    if not {"serve.py", "omr/__init__.py", "omr/server.py", "web/index.html"} <= files.keys():
        raise UpdateError("받은 파일에 빠진 것이 있습니다")
    if f'__version__ = "{version}"'.encode() not in files["omr/__init__.py"]:
        raise UpdateError("받은 파일의 버전이 다릅니다")
    for n, b in files.items():
        if n.endswith(".py"):
            try:
                compile(b, n, "exec")
            except SyntaxError as e:
                raise UpdateError(f"이 PC의 Python {sys.version.split()[0]}에서는 새 버전을 쓸 수 없습니다") from e
    return files


def _git(*args: str, timeout: float = 60) -> str:
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError("git을 실행하지 못했습니다. 폴더에서 git pull을 직접 실행하세요") from e
    if r.returncode:
        raise UpdateError("git으로 업데이트하지 못했습니다. 폴더에서 git pull을 직접 실행하세요")
    return r.stdout.strip()


def _stage_git(version: str) -> None:
    if REPO.lower() not in _git("remote", "get-url", "origin").lower():
        raise UpdateError("이 폴더의 git 주소가 OMR 채점기 저장소가 아닙니다")
    if _git("status", "--porcelain", "--untracked-files=no"):
        raise UpdateError("프로그램 파일을 직접 고친 것이 있어 업데이트하지 않았습니다. git status로 확인하세요")
    _git("fetch", "--quiet", "origin", "tag", f"v{version}")
    _git("merge-base", "--is-ancestor", "HEAD", f"v{version}")
    _write("new.json", {"version": version, "git": True})


def stage(version: str) -> None:
    check()                                  # 켠 지 얼마 안 돼 아직 확인하지 않았으면 여기서
    m = _cache["manifest"]
    if not m or m["version"] != version or not newer(version, __version__):
        raise UpdateError("새 버전 정보가 바뀌었습니다. 새로고침한 뒤 다시 누르세요")
    shutil.rmtree(_dir() / "new", ignore_errors=True)
    if (ROOT / ".git").exists():
        return _stage_git(version)
    base = _test_feed() or f"{RELEASES}/download/v{version}"
    try:
        data = _get(f"{base}/{m['zip']}", m["size"], 30)
    except Exception as e:  # noqa: BLE001
        raise UpdateError("새 버전을 받지 못했습니다. 인터넷 연결을 확인한 뒤 다시 누르세요") from e
    if len(data) != m["size"] or hashlib.sha256(data).hexdigest() != m["sha256"]:
        raise UpdateError("받은 파일이 깨졌습니다. 다시 누르세요")
    files = open_zip(data, version)
    for n, b in files.items():
        f = _dir() / "new" / n
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b)
    _write("new.json", {"version": version, "files": sorted(files)})


# ---------- 바꾸기 (서버가 꺼져 있을 때 serve.py 가 부른다) ----------
def _replace(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".new")
    shutil.copyfile(src, tmp)
    for i in range(8):                   # 백신·탐색기가 잠깐 열고 있으면 다시 시도
        try:
            os.replace(tmp, dst)
            return
        except PermissionError:
            time.sleep(0.1 * (i + 1))
    tmp.unlink(missing_ok=True)
    raise OSError(f"바꾸지 못함: {dst.name}")


def apply() -> bool:
    """받아 둔 새 버전으로 바꾼다. 실패하면 이전 그대로 두고 False"""
    n = _read("new.json")
    if not n:
        return False
    (_dir() / "new.json").unlink(missing_ok=True)
    trial = {"version": n["version"], "from": __version__, "tries": 0}
    try:
        if n.get("git"):
            _write("trial.json", {**trial, "git": _git("rev-parse", "HEAD")})
            _git("merge", "--quiet", "--ff-only", f"v{n['version']}")
            return True
        prev = _dir() / "prev"
        shutil.rmtree(prev, ignore_errors=True)
        files = [f for f in n["files"] if _ALLOWED.fullmatch(f)]
        old = [f for f in files if (ROOT / f).is_file()]
        for f in old:
            (prev / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / f, prev / f)
        _write("trial.json", {**trial, "old": old, "added": [f for f in files if f not in old]})   # 바꾸다 꺼져도 되돌릴 수 있게 먼저 적는다
        for f in files:
            _replace(_dir() / "new" / f, ROOT / f)
        return True
    except (OSError, UpdateError):
        rollback()
        return False


def rollback() -> None:
    t = _read("trial.json")
    if not t:
        return
    if t.get("git"):
        _git("reset", "--quiet", "--keep", t["git"])
    for f in t.get("old", []):
        if _ALLOWED.fullmatch(f):
            _replace(_dir() / "prev" / f, ROOT / f)
    for f in t.get("added", []):
        if _ALLOWED.fullmatch(f):
            (ROOT / f).unlink(missing_ok=True)
    _write("failed.json", {"version": t["version"]})
    (_dir() / "trial.json").unlink(missing_ok=True)


def before_start() -> None:
    """켜기 직전. 새 버전이 두 번 켜지지 못했으면(바꾸다 꺼진 경우 포함) 이전 버전으로"""
    t = _read("trial.json")
    if t and t["tries"] >= 2:
        rollback()
    elif t:
        _write("trial.json", {**t, "tries": t["tries"] + 1})


def started() -> None:
    """서버가 요청을 받기 시작했다 = 새 버전이 켜졌다"""
    if (_dir() / "trial.json").exists():
        (_dir() / "trial.json").unlink(missing_ok=True)
        (_dir() / "failed.json").unlink(missing_ok=True)
        shutil.rmtree(_dir() / "new", ignore_errors=True)


def on_trial() -> bool:
    return (_dir() / "trial.json").exists()
