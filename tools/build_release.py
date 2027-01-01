"""릴리스 파일 만들기 (윈도우):  python tools/build_release.py <결과 폴더> "바뀐 점 한 줄"

  omr-grader-<버전>.zip   업데이트 단추가 받는 프로그램 파일
  update.json             버전·크기·sha256
  OMR-Grader-Setup.exe    Python과 패키지까지 든 설치 파일

git 에 커밋된 파일 가운데 omr/update.py 의 허용 목록에 있는 것만 담는다. 명단·답안지·정답은 들어갈 수 없다.
세 파일을 v<버전> 릴리스에 올리면 쓰고 있는 컴퓨터에 업데이트 단추가 뜬다.
"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from omr import __version__, update  # noqa: E402

PY = "3.13.9"
PY_TAG = "313"
PY_URL = f"https://www.python.org/ftp/python/{PY}/python-{PY}-embed-amd64.zip"
CSC = Path(os.environ.get("WINDIR", "C:/Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
MANIFEST = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
<trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges>
<requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security></trustInfo>
<application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>
<dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true</dpiAware></windowsSettings></application>
</assembly>"""


def program_files():
    def git(*a):
        return subprocess.run(["git", "-C", str(ROOT), "-c", "core.quotepath=false", *a], check=True,
                              capture_output=True, encoding="utf-8").stdout
    if git("status", "--porcelain", "--untracked-files=no").strip():
        sys.exit("커밋하지 않은 변경이 있습니다. 커밋한 뒤 만드세요.")
    return sorted(f for f in git("ls-files").splitlines() if update._ALLOWED.fullmatch(f))


def icon(path: Path):
    """답안지 버블 그림: 흰 종이에 동그라미 네 개, 하나는 칠함"""
    import cv2
    import numpy as np
    s = 1024
    img = np.zeros((s, s, 4), np.uint8)
    ink = (35, 28, 24, 255)
    for (x0, y0, x1, y1, r, c) in ((40, 40, 984, 984, 190, ink), (76, 76, 948, 948, 158, (255, 255, 255, 255))):
        cv2.rectangle(img, (x0 + r, y0), (x1 - r, y1), c, -1)
        cv2.rectangle(img, (x0, y0 + r), (x1, y1 - r), c, -1)
        for cx in (x0 + r, x1 - r):
            for cy in (y0 + r, y1 - r):
                cv2.circle(img, (cx, cy), r, c, -1)
    for i, (cx, cy) in enumerate(((330, 330), (694, 330), (330, 694), (694, 694))):
        cv2.circle(img, (cx, cy), 125, ink, -1 if i == 1 else 42)
    pngs = [(n, cv2.imencode(".png", cv2.resize(img, (n, n), interpolation=cv2.INTER_AREA))[1].tobytes())
            for n in (16, 24, 32, 48, 256)]
    head, at, body = struct.pack("<HHH", 0, 1, len(pngs)), 6 + 16 * len(pngs), b""
    for n, b in pngs:
        head += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(b), at + len(body))
        body += b
    path.write_bytes(head + body)


def python_dir(work: Path) -> Path:
    """python.org 의 embeddable 배포판 + 패키지. 서명을 확인한다"""
    d = work / "python"
    shutil.rmtree(d, ignore_errors=True)
    z = work / PY_URL.rsplit("/", 1)[1]
    if not z.exists():
        urllib.request.urlretrieve(PY_URL, z)
    with zipfile.ZipFile(z) as f:
        f.extractall(d)
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "$s=Get-AuthenticodeSignature -LiteralPath $env:F; \"$($s.Status) $($s.SignerCertificate.Subject)\""],
                       capture_output=True, text=True, env={**os.environ, "F": str(d / "python.exe")}).stdout.strip()
    if not r.startswith("Valid") or "Python Software Foundation" not in r:
        sys.exit(f"Python 서명을 확인하지 못했습니다: {r}")
    (d / f"python{PY_TAG}._pth").write_text(f"python{PY_TAG}.zip\n.\nLib/site-packages\nimport site\n", encoding="ascii")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-compile",
                    "--only-binary=:all:", "--platform", "win_amd64", "--python-version", PY.rsplit(".", 1)[0],
                    "--target", str(d / "Lib/site-packages"), "-r", str(ROOT / "requirements.txt"), "pip"], check=True)
    shutil.rmtree(d / "Lib/site-packages/bin", ignore_errors=True)
    for f in (d / "Lib/site-packages/cv2").glob("opencv_videoio_ffmpeg*.dll"):      # 동영상용. 채점기는 쓰지 않는다
        f.unlink()
    return d


def csc(out: Path, ico: Path, work: Path, *extra: str):
    man = work / "setup.manifest"
    man.write_text(MANIFEST, encoding="utf-8")
    subprocess.run([str(CSC), "/nologo", "/target:winexe", "/optimize+", "/codepage:65001", f"/out:{out}", f"/win32icon:{ico}",
                    f"/win32manifest:{man}", "/r:System.IO.Compression.dll", "/r:System.Windows.Forms.dll",
                    "/r:System.Drawing.dll", "/r:Microsoft.CSharp.dll", "/r:System.Core.dll", *extra,
                    str(ROOT / "tools/setup.cs")], check=True)


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    out, note = Path(sys.argv[1]).resolve(), sys.argv[2]
    work = out / "work"
    work.mkdir(parents=True, exist_ok=True)
    files = program_files()

    name = f"omr-grader-{__version__}.zip"
    with zipfile.ZipFile(out / name, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(ROOT / f, f)
    data = (out / name).read_bytes()
    update.open_zip(data, __version__)                      # 받는 쪽과 같은 검사
    (out / "update.json").write_text(json.dumps(
        {"version": __version__, "zip": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
         "note": note}, ensure_ascii=False, indent=1), encoding="utf-8")

    ico = work / "omr.ico"
    icon(ico)
    py = python_dir(work)
    csc(work / "uninstall.exe", ico, work)
    payload = work / "payload.zip"
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(py.rglob("*")):
            if p.is_file():
                z.write(p, "python/" + p.relative_to(py).as_posix())
        for f in files:
            z.write(ROOT / f, "app/" + f)
        z.writestr("files.txt", "\n".join(files))
        z.write(work / "uninstall.exe", "uninstall.exe")
        z.write(ico, "omr.ico")
    csc(out / "OMR-Grader-Setup.exe", ico, work, f"/resource:{payload},payload.zip")
    for p in (name, "update.json", "OMR-Grader-Setup.exe"):
        print(f"{p}  {(out / p).stat().st_size / 1e6:.1f}MB")


if __name__ == "__main__":
    main()
