"""파일 저장 도우미.

- atomic_write: 임시 파일에 다 쓴 뒤 한 번에 바꿔치기한다. 쓰는 도중 꺼져도 원래 파일은 그대로다.
- backup=True: 바꾸기 직전 본을 `<파일>.bak` 으로 남긴다. 읽다가 깨져 있으면 read_json 이 .bak 으로 대신 연다.
- lock_for(이름): 판독 결과마다 잠금 하나. 같은 결과의 manual.json 을 두 요청이 동시에 쓰지 못하게 한다.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path

_locks: dict[str, threading.RLock] = {}
_glock = threading.Lock()


def lock_for(name: str) -> threading.RLock:
    with _glock:
        return _locks.setdefault(name, threading.RLock())


def atomic_write(path, data, backup: bool = False) -> None:
    path = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}_{threading.get_ident()}")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if backup and _readable(path):       # 깨진 본으로 멀쩡한 .bak 을 덮지 않는다
        try:
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        except OSError:
            pass
    for i in range(6):            # Windows: 백신·탐색기가 잠깐 열고 있으면 바꿔치기가 실패할 수 있어 다시 시도
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    try:
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _readable(path: Path) -> bool:
    try:
        json.loads(path.read_text(encoding="utf-8"))
        return True
    except (ValueError, OSError):
        return False


def write_json(path, obj, backup: bool = False, indent: int | None = None) -> None:
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=indent), backup)


def read_json(path, default=None):
    """없으면 default. 깨져 있으면 .bak 으로 대신 읽는다(둘 다 깨졌으면 오류)."""
    path = Path(path)
    if not path.exists():
        bak = path.with_name(path.name + ".bak")
        if not bak.exists():
            return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        bak = path.with_name(path.name + ".bak")
        if bak.exists():
            return json.loads(bak.read_text(encoding="utf-8"))
        raise


def stamp() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
