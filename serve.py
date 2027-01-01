"""어느 폴더에서 실행해도 동작하는 웹 UI 진입점:  python omr_grader/serve.py

처음 실행하는 PC에서 필요한 패키지(PyMuPDF, OpenCV, numpy)가 없으면 자동으로 설치한 뒤 실행한다.
이 파일은 표준 라이브러리만 쓴다(패키지 확인보다 먼저 실행되어야 하므로).
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NEEDED = {"pymupdf": "pymupdf>=1.24,<2", "cv2": "opencv-python-headless>=4.8", "numpy": "numpy>=1.26"}


def missing():
    return [pkg for mod, pkg in NEEDED.items() if importlib.util.find_spec(mod) is None]


def pip(args):
    return subprocess.call([sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
                            "--retries", "10", "--timeout", "60", *args])


def ensure_packages():
    need = missing()
    if not need:
        return
    print("처음 실행이라 필요한 프로그램을 설치합니다 (1~3분, 인터넷 필요):", ", ".join(need), flush=True)
    if importlib.util.find_spec("pip") is None:
        subprocess.call([sys.executable, "-m", "ensurepip", "--upgrade"])
    in_venv = sys.prefix != sys.base_prefix
    for attempt in range(3):                 # 내려받다 연결이 끊기면 다시 (이미 받은 파일은 pip가 재사용)
        if attempt:
            print(f"\n연결이 끊겨 다시 시도합니다 ({attempt + 1}/3)…", flush=True)
        if pip(need) == 0:
            break
        if not in_venv and pip(["--user", *need]) == 0:   # 권한 문제면 사용자 폴더에 설치
            import site                      # 사용자 폴더가 이번에 처음 생겼으면 경로에 없다
            user = site.getusersitepackages()
            if user not in sys.path:
                sys.path.append(user)
            break
    importlib.invalidate_caches()
    still = missing()
    if still:
        sys.exit("\n설치하지 못했습니다: " + ", ".join(still) +
                 "\n인터넷 연결을 확인한 뒤 다시 실행하거나, 명령 프롬프트에서 아래를 직접 실행하세요.\n"
                 f'  "{sys.executable}" -m pip install ' + " ".join(still))
    print("설치 완료.\n", flush=True)


def supervise(args):
    """서버를 따로 켜 두고, 업데이트를 누르면 그 사이에 파일을 바꿔 다시 켠다."""
    try:
        from omr import update
    except Exception:  # noqa: BLE001  업데이트 쪽이 깨져도 채점은 할 수 있게
        update = None
    env = {**os.environ, "OMR_SUPERVISED": "1" if update else "0"}
    again = []
    while True:
        if update:
            update.before_start()
        code = subprocess.call([sys.executable, str(HERE / "serve.py"), "--child", *args, *again], env=env)
        if not update:
            return code
        if code == update.RESTART:
            print("새 버전으로 바꾸는 중입니다…", flush=True)
            if not update.apply():
                print("바꾸지 못해 쓰던 버전으로 다시 켭니다.", flush=True)
        elif code and update.on_trial():
            print("새 버전이 켜지지 않아 이전 버전으로 되돌립니다.", flush=True)
            update.rollback()
        else:
            return code
        again = [] if "--no-browser" in args else ["--no-browser"]     # 열려 있는 화면이 스스로 새로고침한다


if __name__ == "__main__":
    if sys.version_info < (3, 9):
        sys.exit(f"Python 3.9 이상이 필요합니다 (현재 {sys.version.split()[0]}).")
    sys.path.insert(0, str(HERE))
    if "--child" not in sys.argv:
        try:
            sys.exit(supervise(sys.argv[1:]))
        except KeyboardInterrupt:
            sys.exit(0)
    sys.argv.remove("--child")
    ensure_packages()
    from omr.__main__ import main
    main(["serve", *sys.argv[1:]])
