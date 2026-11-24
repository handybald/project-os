from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from projectos.daemon.process_manager import run_process, scrubbed_env


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def test_success_captures_streams_separately(tmp_path: Path) -> None:
    r = await run_process(
        [
            sys.executable,
            "-c",
            "import sys; print('out');print('err', file=sys.stderr); print(sys.stdin.read())",
        ],
        cwd=tmp_path,
        stdin_text="hello",
        stdout_path=tmp_path / "o",
        stderr_path=tmp_path / "e",
    )
    assert r.exit_code == 0 and "out" in r.stdout and "hello" in r.stdout
    assert "err" in r.stderr and "err" not in r.stdout
    assert (tmp_path / "o").read_text().startswith("out")


async def test_timeout_kills_process_group(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    script = (
        f"import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c',"
        f"'import time; time.sleep(60)']); open({str(pidfile)!r},'w').write(str(p.pid));"
        f"time.sleep(60)"
    )
    start = time.monotonic()
    r = await run_process([sys.executable, "-c", script], cwd=tmp_path, timeout=1, grace_seconds=1)
    assert r.timed_out and time.monotonic() - start < 15
    child = int(pidfile.read_text())
    for _ in range(50):
        if not alive(child):
            break
        await asyncio.sleep(0.1)
    assert not alive(child), "grandchild survived: orphaned process"


async def test_cancel_event(tmp_path: Path) -> None:
    ev = asyncio.Event()
    asyncio.get_running_loop().call_later(0.3, ev.set)
    r = await run_process(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        cancel_event=ev,
        grace_seconds=1,
    )
    assert r.cancelled and not r.timed_out


async def test_bounded_output(tmp_path: Path) -> None:
    r = await run_process(
        [sys.executable, "-c", "print('x'*200000)"], cwd=tmp_path, max_output_bytes=10_000
    )
    assert r.truncated and len(r.stdout) == 10_000


async def test_missing_executable(tmp_path: Path) -> None:
    r = await run_process(["definitely-not-a-real-binary-xyz"], cwd=tmp_path)
    assert not r.started and r.error


async def test_shell_metacharacters_are_literal(tmp_path: Path) -> None:
    r = await run_process(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", "$(touch pwned); `id`"],
        cwd=tmp_path,
    )
    assert "$(touch pwned)" in r.stdout and not (tmp_path / "pwned").exists()


def test_env_scrubbing(monkeypatch: object) -> None:
    os.environ["POS_TELEGRAM_TOKEN"] = "123456:abcdefghijklmnopqrstuvwxyzABCDEFGH"
    try:
        assert "POS_TELEGRAM_TOKEN" not in scrubbed_env()
    finally:
        del os.environ["POS_TELEGRAM_TOKEN"]
