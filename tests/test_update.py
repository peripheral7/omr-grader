"""업데이트 시험. 인터넷 없이, 임시 폴더의 사본과 이 PC 안의 가짜 릴리스로 본다."""
import functools
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from omr import update as U  # noqa: E402

PROGRAM = ["serve.py", "requirements.txt", "README.md", "OMR채점기 실행.bat", "omr", "web", "config/sheet_cis.json"]
DATA = {"output/시험/scan.json": "판독", "output/시험/manual.json": "수동", "rosters/roster_a.json": "명단",
        "config/exam_a.json": '{"title":"a"}', "backup/x/scan.json": "이전", "답안지.pdf": "%PDF"}


def copy_program(to: Path):
    for p in PROGRAM:
        (to / p).parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / p).is_dir():
            shutil.copytree(ROOT / p, to / p, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(ROOT / p, to / p)
    for n, t in DATA.items():
        (to / n).parent.mkdir(parents=True, exist_ok=True)
        (to / n).write_text(t, encoding="utf-8")


def release(to: Path, version="9.9.9", change=None, **manifest):
    files = {p.relative_to(ROOT).as_posix(): p.read_bytes() for x in PROGRAM
             for p in ([ROOT / x] if (ROOT / x).is_file() else (ROOT / x).rglob("*")) if p.is_file() and "__pycache__" not in p.parts}
    files["omr/__init__.py"] = f'__version__ = "{version}"\n'.encode()
    files["omr/added.py"] = b"x = 1\n"
    files.update(change or {})
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in files.items():
            z.writestr(n, d)
    to.mkdir(exist_ok=True)
    (to / "r.zip").write_bytes(b.getvalue())
    m = {"version": version, "zip": "r.zip", "size": len(b.getvalue()),
         "sha256": hashlib.sha256(b.getvalue()).hexdigest(), "note": "시험", **manifest}
    (to / "update.json").write_text(json.dumps(m), encoding="utf-8")
    return b.getvalue()


def serve_dir(d: Path):
    class H(SimpleHTTPRequestHandler):
        def log_message(self, *a): pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(d)))
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, f"http://127.0.0.1:{s.server_address[1]}"


def call(port, method, path, body=None, origin=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    c.request(method, path, body, {"Origin": origin} if origin else {})
    r = c.getresponse()
    return r.status, json.loads(r.read())


def wait_version(port, want, sec=40):
    end, got = time.time() + sec, None
    while time.time() < end:
        try:
            got = call(port, "GET", "/api/version")[1]["version"]
            if got == want:
                return True
        except (OSError, ValueError, http.client.HTTPException):
            pass
        time.sleep(0.2)
    raise AssertionError(f"{want} 이 켜지지 않음 (지금 {got})")


@pytest.fixture
def app(tmp_path):
    """사본을 serve.py 로 켠다. app(릴리스 폴더) → (폴더, 포트)"""
    stops = []

    def start(rel):
        home = tmp_path / "한글 폴더"
        copy_program(home)
        s, feed = serve_dir(rel)
        with socket.socket() as k:
            k.bind(("127.0.0.1", 0))
            port = k.getsockname()[1]
        p = subprocess.Popen([sys.executable, "serve.py", "--no-browser", "--port", str(port)], cwd=home,
                             env={**os.environ, "OMR_UPDATE_FEED": feed, "PYTHONUTF8": "1"},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stops.append((p, s))
        wait_version(port, U.__version__)
        return home, port
    yield start
    for p, s in stops:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            p.terminate()
        p.wait(10)
        s.shutdown()


def assert_data(home):
    for n, t in DATA.items():
        assert (home / n).read_text(encoding="utf-8") == t


def press(port, v="9.9.9"):
    return call(port, "POST", "/api/update", json.dumps({"version": v}), f"http://127.0.0.1:{port}")


def test_update_keeps_data(app, tmp_path):
    release(tmp_path / "rel")
    home, port = app(tmp_path / "rel")
    u = call(port, "GET", "/api/update")[1]
    assert (u["state"], u["version"], u["note"]) == ("available", "9.9.9", "시험")
    assert press(port) == (200, {"restarting": True})
    wait_version(port, "9.9.9")
    assert (home / "omr/added.py").is_file()
    assert_data(home)
    assert call(port, "GET", "/api/update")[1]["state"] == "latest"


def test_broken_version_goes_back(app, tmp_path):
    release(tmp_path / "rel", change={"omr/server.py": b"raise RuntimeError('broken')\n"})
    home, port = app(tmp_path / "rel")
    before = (home / "omr/server.py").read_bytes()
    assert press(port)[0] == 200
    time.sleep(1)
    wait_version(port, U.__version__)
    assert (home / "omr/server.py").read_bytes() == before and not (home / "omr/added.py").exists()
    assert_data(home)
    assert call(port, "GET", "/api/update")[1]["failed"] is True


def test_bad_download_changes_nothing(app, tmp_path):
    release(tmp_path / "rel", sha256="0" * 64)
    home, port = app(tmp_path / "rel")
    before = {p: p.read_bytes() for p in home.rglob("*.py")}
    call(port, "GET", "/api/update")
    status, body = press(port)
    assert status == 400 and "깨졌습니다" in body["error"]
    assert before == {p: p.read_bytes() for p in home.rglob("*.py") if ".update" not in p.parts}
    assert call(port, "POST", "/api/update", '{"version":"9.9.9"}', "https://example.com")[0] == 403
    assert call(port, "POST", "/api/update", '{"version":"9.9.9"}')[0] == 403


@pytest.mark.parametrize("name", ["../x.py", "output/a/scan.json", "config/exam_a.json", "rosters/roster_a.json",
                                  "omr/../../x.py", "C:/x.py", "web/../omr/x.js", "x.pdf"])
def test_zip_names(tmp_path, name):
    with pytest.raises(U.UpdateError):
        U.open_zip(release(tmp_path / "rel", change={name: b""}), "9.9.9")


def test_zip_needs_this_python(tmp_path):
    with pytest.raises(U.UpdateError, match="Python"):
        U.open_zip(release(tmp_path / "rel", change={"omr/grade.py": b"def ("}), "9.9.9")


def test_interrupted_apply_is_undone(tmp_path, monkeypatch):
    """파일을 바꾸다 꺼진 뒤 켜기가 두 번 실패하면 이전 파일로"""
    copy_program(tmp_path)
    monkeypatch.setattr(U, "ROOT", tmp_path)
    before = (tmp_path / "serve.py").read_bytes()
    for n, d in {"serve.py": b"new", "omr/added.py": b"x"}.items():
        (tmp_path / ".update/new" / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / ".update/new" / n).write_bytes(d)
    U._write("new.json", {"version": "9.9.9", "files": ["serve.py", "omr/added.py"]})
    real, n = U._replace, []

    def off(src, dst):
        if n:
            raise KeyboardInterrupt
        n.append(1)
        real(src, dst)
    monkeypatch.setattr(U, "_replace", off)
    with pytest.raises(KeyboardInterrupt):
        U.apply()
    monkeypatch.setattr(U, "_replace", real)
    assert (tmp_path / "serve.py").read_bytes() == b"new"
    U.before_start(); U.before_start(); U.before_start()
    assert (tmp_path / "serve.py").read_bytes() == before and not U.on_trial()
    assert_data(tmp_path)


def test_git_folder_moves_to_tag(tmp_path, monkeypatch):
    def g(d, *a):
        return subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              check=True, capture_output=True, text=True).stdout.strip()
    src, dst = tmp_path / "peripheral7/omr-grader", tmp_path / "내 폴더"
    src.mkdir(parents=True)
    g(src, "init", "-q"); (src / "a.py").write_text("1"); g(src, "add", "."); g(src, "commit", "-qm", "1")
    subprocess.run(["git", "clone", "-q", src.as_posix(), str(dst)], check=True, capture_output=True)
    old = g(dst, "rev-parse", "HEAD")
    (src / "a.py").write_text("2"); g(src, "commit", "-qam", "2"); g(src, "tag", "v9.9.9")
    monkeypatch.setattr(U, "ROOT", dst)
    monkeypatch.setitem(U._cache, "manifest", {"version": "9.9.9"})
    monkeypatch.setattr(U, "check", lambda *_: {})      # 실제 공개 주소를 보지 않게
    U.stage("9.9.9")
    assert U.apply() and (dst / "a.py").read_text() == "2"
    U.rollback()
    assert g(dst, "rev-parse", "HEAD") == old and (dst / "a.py").read_text() == "1"
    (dst / "a.py").write_text("고침", encoding="utf-8")
    with pytest.raises(U.UpdateError, match="직접 고친"):
        U.stage("9.9.9")


def test_port_used_by_other_program(tmp_path):
    from omr import server
    s, _ = serve_dir(tmp_path)
    assert server._is_omr("127.0.0.1", s.server_address[1]) is False
    s.shutdown()
