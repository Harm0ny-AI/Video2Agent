"""Coordinate ingest workers without keeping file handles open during work."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .util import Video2AgentError, pid_alive, try_file_lock


@contextmanager
def try_claim(path: Path) -> Iterator[bool]:
    """Publish ownership under a short OS lock. A dead owner can be replaced."""
    owner = path.with_suffix(".owner")
    acquired = False
    with try_file_lock(path) as guarded:
        if guarded:
            try:
                pid = int(owner.read_text(encoding="ascii"))
            except (FileNotFoundError, ValueError):
                pid = 0
            if not pid or not pid_alive(pid):
                owner.write_text(str(os.getpid()), encoding="ascii")
                acquired = True
    try:
        yield acquired
    finally:
        if acquired:
            while True:
                with try_file_lock(path) as guarded:
                    if guarded:
                        owner.unlink(missing_ok=True)
                        break
                time.sleep(0.05)


def check_canceled(home: Path, job_id: str | None) -> None:
    if job_id and (home / "jobs" / f"{job_id}.cancel").exists():
        raise Video2AgentError("E_CANCELED", "任务已取消", "可以重新开始。")


@contextmanager
def wait_for_claim(
    path: Path, *, check: Callable[[], None], waiting: Callable[[], None],
    timeout: float = 7200,
) -> Iterator[None]:
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        check()
        with try_claim(path) as acquired:
            if acquired:
                check()
                yield
                return
        if not announced:
            waiting()
            announced = True
        if time.monotonic() >= deadline:
            raise Video2AgentError("E_BUSY", "等待视频处理超时。", "请稍后重试。")
        time.sleep(0.1)
