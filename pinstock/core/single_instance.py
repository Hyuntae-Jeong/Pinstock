"""단일 인스턴스 잠금 — Pinstock 이 한 번에 하나만 뜨게 한다 (UI 의존 없음).

왜 필요한가:
  - 자동 실행이 두 경로로 등록돼 있으면(macOS: LaunchAgent + 시스템 설정의
    '로그인 시 열기', Windows: Run 레지스트리 + 시작프로그램 폴더 등) 로그인 때
    두 벌이 뜬다. 메뉴바/트레이 아이콘과 시세 요청이 두 벌이 되고, 둘 다 종료 때
    stocks.json 을 저장해 늦게 끝난 쪽이 앞의 변경을 덮어쓴다.
  - 그래서 main() 이 설정을 읽기 전에 잠금을 잡고, 못 잡으면 바로 끝난다.

방식 — 프로세스가 끝나면(강제 종료·크래시 포함) OS 가 알아서 풀어 주는 잠금만 쓴다.
그래서 '죽은 프로세스가 남긴 잠금' 을 판정하는 로직이 필요 없다.
  - POSIX: 설정 폴더의 pinstock.lock 에 fcntl.flock(LOCK_EX | LOCK_NB).
    파일에는 진단용으로 PID 를 적는다. 파일은 지우지 않는다 — 지우면 '지우는 사이
    다른 프로세스가 옛 파일을 열어 잠그는' 경합이 생긴다.
  - Windows: 이름 있는 뮤텍스(Local\\ 네임스페이스 = 로그온 세션별). 마지막 핸들이
    닫히면 사라진다.

잠금은 설치본과 개발 모드(`python -m pinstock`)가 함께 쓴다 — 둘 다 같은
stocks.json 을 읽고 쓰기 때문이다. 설치본이 떠 있으면 개발 모드는 뜨지 않는다.

재시작·업데이트와의 관계:
  - 재시작: 새 프로세스는 main() 맨 앞의 wait_for_exit() 로 옛 프로세스가 끝난 걸
    확인한 *뒤에* 잠금을 잡는다. 순서가 바뀌면 옛 프로세스의 잠금에 막혀 끝나 버린다.
  - 업데이트: 헬퍼(.sh/.cmd)가 메인 종료를 기다린 뒤 새 앱을 띄우므로 그대로 된다.
  - 자식 프로세스(재시작 대상·업데이트 헬퍼)는 잠금을 물려받지 않는다. 파이썬이 여는
    fd 는 기본이 상속 불가(PEP 446)이고, 뮤텍스는 상속 불가 핸들로 만든다. 물려받으면
    자식이 사는 동안 잠금이 풀리지 않아 새 앱이 뜨지 못한다.

잠금 시도 자체가 실패하면(폴더가 없음, flock 미지원 파일시스템 등) 그냥 실행한다 —
두 벌이 뜰 위험보다 앱이 아예 안 뜨는 쪽이 더 나쁘다.
"""

import os
import sys
from pathlib import Path
from typing import Optional, Union


LOCK_FILE_NAME = "pinstock.lock"
_WIN_MUTEX_NAME = "Local\\com.hyuntae.pinstock.single-instance"

# 잡은 잠금(POSIX fd / Windows 핸들). 프로세스가 끝날 때까지 놓지 않는다 —
# 전역에 두는 건 GC 로 닫혀 잠금이 풀리지 않게 하기 위해서다.
_held: Optional[int] = None


def acquire(lock_dir: Union[str, Path]) -> bool:
    """잠금을 잡으면 True(계속 실행), 다른 Pinstock 이 쥐고 있으면 False(끝내야 함).

    이 프로세스가 이미 잡고 있으면 다시 시도하지 않고 True. 잠금 시도 자체가
    실패하면 True(그냥 실행) — 모듈 docstring 참고.
    """
    global _held
    if _held is not None:
        return True
    try:
        if sys.platform == "win32":
            held = _acquire_windows()
        else:
            held = _acquire_posix(Path(lock_dir) / LOCK_FILE_NAME)
    except Exception as e:
        print(f"[single-instance] 잠금을 잡지 못해 확인 없이 실행합니다: {e}")
        return True
    if held is None:
        return False
    _held = held
    return True


def holder_pid(lock_dir: Union[str, Path]) -> Optional[int]:
    """잠금을 쥔 프로세스의 PID (진단 메시지용). 알 수 없으면 None.

    Windows 뮤텍스는 PID 를 담지 않아 항상 None.
    """
    if sys.platform == "win32":
        return None
    try:
        text = (Path(lock_dir) / LOCK_FILE_NAME).read_text(encoding="ascii").strip()
        pid = int(text)
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


# ─── POSIX ──────────────────────────────────────────────────────────────────
def _acquire_posix(path: Path) -> Optional[int]:
    """flock 으로 잠그고 fd 를 돌려준다. 다른 프로세스가 쥐고 있으면 None."""
    import fcntl

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass    # PID 는 진단용일 뿐 — 못 적어도 잠금은 유효하다
    return fd


# ─── Windows ────────────────────────────────────────────────────────────────
def _acquire_windows() -> Optional[int]:
    """이름 있는 뮤텍스를 만들고 핸들을 돌려준다. 이미 있으면 None."""
    import ctypes
    from ctypes import wintypes

    ERROR_ALREADY_EXISTS = 183

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.CloseHandle.restype = wintypes.BOOL

    # 보안 속성 None = 상속 불가 핸들. 새로 만들었을 때 마지막 오류를 확실히 0 으로
    # 읽도록 미리 지운다.
    ctypes.set_last_error(0)
    handle = k32.CreateMutexW(None, False, _WIN_MUTEX_NAME)
    err = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(err)
    if err == ERROR_ALREADY_EXISTS:
        k32.CloseHandle(handle)
        return None
    return handle
