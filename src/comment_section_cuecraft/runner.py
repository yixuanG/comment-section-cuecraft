"""跨平台进程控制、优雅停止、统一子进程启动与浏览器资料目录互斥锁。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .errors import LockBusy

_IS_WINDOWS = sys.platform == "win32"
_POLL_SECONDS = 0.2

_stop = False
_live: set[subprocess.Popen] = set()
_live_lock = threading.Lock()


def request_stop() -> None:
    """可在信号处理函数里安全调用，可重复调用。"""
    global _stop
    _stop = True
    for proc in list(_live):
        _kill_group(proc)


def stop_requested() -> bool:
    return _stop


def check_stop() -> None:
    if _stop:
        raise KeyboardInterrupt


def reset_stop() -> None:
    global _stop
    _stop = False


def sleep(seconds: float) -> None:
    """可被停止请求及时打断的等待。"""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        check_stop()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_POLL_SECONDS, remaining))


@contextmanager
def install_signal_handlers() -> Iterator[None]:
    """在主线程里把 SIGINT/SIGTERM 转成优雅停止标志，退出时还原。"""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    reset_stop()
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)

    def _handler(_signum: int, _frame: object) -> None:
        request_stop()

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)


@contextmanager
def exclusive_lock(lock_path: Path, *, timeout: float = 0.0, label: str = "任务") -> Iterator[None]:
    """按平台浏览器资料目录加跨进程互斥锁，冲突抛出 LockBusy。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(lock_path))
    try:
        lock.acquire(timeout=timeout)
    except Timeout as e:
        raise LockBusy(
            f"另一个{label}正在占用同一个浏览器资料目录（锁文件：{lock_path}）。请等待它结束后再试。"
        ) from e
    try:
        yield
    finally:
        lock.release()


def spawn(args: Sequence[str], **kwargs: Any) -> subprocess.Popen:
    """统一启动外部子进程：自动建独立进程组/Job Object 并登记到停止清理清单。"""
    check_stop()
    popen_kwargs = dict(kwargs)
    if _IS_WINDOWS:
        flags = int(popen_kwargs.get("creationflags", 0))
        popen_kwargs["creationflags"] = flags | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(list(args), **popen_kwargs)  # noqa: S603
    _attach_group(proc)
    register_live(proc)
    return proc


def cleanup_proc(proc: subprocess.Popen) -> None:
    """终止进程树并从登记表中移除。"""
    try:
        _kill_group(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    finally:
        unregister_live(proc)
        _release_group(proc)


def register_live(proc: subprocess.Popen) -> None:
    with _live_lock:
        _live.add(proc)
    if _stop:
        _kill_group(proc)


def unregister_live(proc: subprocess.Popen) -> None:
    with _live_lock:
        _live.discard(proc)


if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

    class _JobBasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JobExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _jobs: dict[subprocess.Popen, int] = {}

    def _attach_group(proc: subprocess.Popen) -> None:
        handle = getattr(proc, "_handle", None)
        if not handle:
            return
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        info = _JobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok or not _kernel32.AssignProcessToJobObject(job, int(handle)):
            _kernel32.CloseHandle(job)
            return
        _jobs[proc] = int(job)

    def _kill_group(proc: subprocess.Popen) -> None:
        job = _jobs.get(proc)
        if job:
            _kernel32.TerminateJobObject(job, 1)
        try:
            proc.kill()
        except OSError:
            pass

    def _release_group(proc: subprocess.Popen) -> None:
        job = _jobs.pop(proc, None)
        if job:
            _kernel32.CloseHandle(job)

else:

    def _attach_group(proc: subprocess.Popen) -> None:
        pass

    def _kill_group(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _release_group(proc: subprocess.Popen) -> None:
        pass
