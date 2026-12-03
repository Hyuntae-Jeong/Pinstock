"""Smoke test — 단일 인스턴스 잠금 (core/single_instance.py).

2026-12-03 맥 로그인 때 Pinstock 이 두 벌 뜬 사고의 회귀 방지용. 자동 실행이
LaunchAgent 와 '로그인 시 열기' 두 군데 등록돼 있었고, 앱에 잠금이 없어 둘 다 떴다.

잠금을 쥐는 쪽은 매번 별도 프로세스로 띄운다 — 같은 프로세스 안에서는 잠금이
모듈 전역에 남아 '다른 프로세스가 막히는가' 를 확인할 수 없기 때문이다.
POSIX(flock) 경로를 검사한다. Windows(뮤텍스)에서도 돌지만 PID 확인은 건너뛴다.
"""

import os
import sys
import time
import shutil
import signal
import tempfile
import textwrap
import threading
import traceback
import subprocess
from pathlib import Path

# 한국어 Windows 기본 콘솔은 cp949 라 로그를 그대로 print 하면 깨진다.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from pinstock.core import single_instance  # noqa: E402
from pinstock.core.restart import wait_for_exit  # noqa: E402

_LOG_PATH = _REPO_ROOT / "smoke_single_instance.log"
_IS_WIN = sys.platform == "win32"

# 잠금을 잡고 결과를 한 줄 찍은 뒤, stdin 이 닫힐 때까지 쥐고 있는 자식.
# argv: lock_dir [spawn_grandchild]
_HOLDER = textwrap.dedent("""
    import sys, subprocess
    sys.path.insert(0, {root!r})
    from pinstock.core import single_instance
    ok = single_instance.acquire(sys.argv[1])
    if ok and len(sys.argv) > 2:
        # 재시작/업데이트처럼 자식을 분리 실행한다 — 잠금을 물려주면 안 된다
        gc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            start_new_session=(sys.platform != "win32"),
        )
        print("GRANDCHILD", gc.pid, flush=True)
    print("ACQUIRED" if ok else "BLOCKED", flush=True)
    sys.stdin.read()
""").format(root=str(_REPO_ROOT))


def _spawn_holder(lock_dir: Path, grandchild: bool = False) -> tuple[subprocess.Popen, str, int]:
    """자식을 띄우고 (프로세스, ACQUIRED|BLOCKED, 손주 pid|0) 를 돌려준다."""
    args = [sys.executable, "-c", _HOLDER, str(lock_dir)]
    if grandchild:
        args.append("1")
    p = subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    gc_pid = 0
    line = p.stdout.readline().strip()
    if line.startswith("GRANDCHILD"):
        gc_pid = int(line.split()[1])
        line = p.stdout.readline().strip()
    assert line in ("ACQUIRED", "BLOCKED"), f"자식 출력 이상: {line!r}"
    return p, line, gc_pid


def _release(p: subprocess.Popen) -> None:
    """stdin 을 닫아 자식을 정상 종료시킨다."""
    p.stdin.close()
    p.wait(timeout=10)


def _run(log_fp):
    def log(msg: str):
        log_fp.write(msg + "\n")
        log_fp.flush()

    tmpdir = Path(tempfile.mkdtemp(prefix="pinstock_single_"))
    log(f"lock dir: {tmpdir}")
    stray: list[int] = []
    try:
        # 1) 첫 프로세스는 잡고, 두 번째는 막힌다
        a, ra, _ = _spawn_holder(tmpdir)
        assert ra == "ACQUIRED", f"첫 프로세스가 잠금을 못 잡음: {ra}"
        b, rb, _ = _spawn_holder(tmpdir)
        assert rb == "BLOCKED", f"두 번째 프로세스가 막히지 않음: {rb}"
        _release(b)
        if not _IS_WIN:
            got = single_instance.holder_pid(tmpdir)
            assert got == a.pid, f"holder_pid={got}, 기대값={a.pid}"
        log("[OK] 1. 두 번째 실행은 막히고, 잠금 파일에 쥔 쪽 PID 가 적힌다")

        # 2) 정상 종료하면 잠금이 풀린다
        _release(a)
        c, rc, _ = _spawn_holder(tmpdir)
        assert rc == "ACQUIRED", f"정상 종료 뒤에도 잠금이 남음: {rc}"
        log("[OK] 2. 쥔 쪽이 정상 종료하면 다음 실행이 잡는다")

        # 3) 강제 종료(크래시·전원 차단 대용)해도 남는 잠금이 없다
        c.kill()
        c.wait(timeout=10)
        d, rd, _ = _spawn_holder(tmpdir)
        assert rd == "ACQUIRED", f"강제 종료 뒤 잠금이 남음: {rd}"
        _release(d)
        log("[OK] 3. 쥔 쪽이 강제 종료돼도 잠금이 남지 않는다")

        # 4) 분리 실행한 자식(재시작·업데이트 헬퍼)은 잠금을 물려받지 않는다
        e, re_, gc_pid = _spawn_holder(tmpdir, grandchild=True)
        assert re_ == "ACQUIRED" and gc_pid, f"손주 테스트 준비 실패: {re_}, {gc_pid}"
        stray.append(gc_pid)
        _release(e)
        f, rf, _ = _spawn_holder(tmpdir)
        assert rf == "ACQUIRED", "부모가 끝났는데 손주가 잠금을 붙잡고 있음"
        log("[OK] 4. 분리 실행한 자식 프로세스는 잠금을 물려받지 않는다")

        # 5) 재시작 순서: 옛 프로세스 종료를 기다린 뒤라면 잡힌다
        def _quit_soon():
            time.sleep(0.5)
            _release(f)
        threading.Thread(target=_quit_soon, daemon=True).start()
        assert wait_for_exit(f.pid, timeout=10), "옛 프로세스 종료 대기 실패"
        g, rg, _ = _spawn_holder(tmpdir)
        assert rg == "ACQUIRED", f"재시작 순서로도 잠금을 못 잡음: {rg}"
        _release(g)
        log("[OK] 5. 옛 프로세스 종료를 기다린 새 프로세스는 잠금을 잡는다 (재시작 흐름)")

        # 6) 같은 프로세스에서 다시 부르면 그대로 True, 이후 다른 프로세스는 막힌다
        assert single_instance.acquire(tmpdir), "이 프로세스가 잠금을 못 잡음"
        assert single_instance.acquire(tmpdir), "두 번째 acquire 가 False"
        h, rh, _ = _spawn_holder(tmpdir)
        assert rh == "BLOCKED", f"이 프로세스가 쥐었는데 다른 프로세스가 잡음: {rh}"
        _release(h)
        log("[OK] 6. 같은 프로세스의 재호출은 True, 다른 프로세스는 막힌다")

        # 7) 잠금 시도 자체가 실패하면 막지 않고 실행한다 (없는 폴더)
        if not _IS_WIN:
            missing = tmpdir / "no-such-dir"
            probe = subprocess.run(
                [sys.executable, "-c", textwrap.dedent(f"""
                    import sys
                    sys.path.insert(0, {str(_REPO_ROOT)!r})
                    from pinstock.core import single_instance
                    print(single_instance.acquire({str(missing)!r}))
                """)],
                capture_output=True, text=True, timeout=20,
            )
            assert probe.stdout.strip().splitlines()[-1] == "True", probe.stdout + probe.stderr
            log("[OK] 7. 잠금 파일을 못 만들면 확인 없이 실행한다")
    finally:
        for pid in stray:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)

    log("\n[PASS] 전부 통과")


def main() -> int:
    with open(_LOG_PATH, "w", encoding="utf-8") as log_fp:
        try:
            _run(log_fp)
        except Exception:
            log_fp.write("\n[FAIL]\n" + traceback.format_exc())
            log_fp.flush()
            print(_LOG_PATH.read_text(encoding="utf-8"))
            return 1
    print(_LOG_PATH.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
