"""shell 动词：Job Object 包裹子进程，终止按 job，不按进程名（ADR-002 §2）。

为什么必须用 Job Object
-----------------------
``taskkill /IM pythonw.exe`` 这种按名杀法会把同名的无关进程一起带走
（F-08 探针的教训：误杀 relay）。Job Object 是内核级的进程组：
``TerminateJobObject`` 精确杀掉本 job 里的整棵树（cmd.exe + 它拉起的子进程），
别人的进程一根汗毛都不动。``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` 还保证
gateway 崩溃时 job 句柄关闭 → 子进程随之下线，不留孤儿。

启动顺序保证「先入 job，再放跑」
--------------------------------
子进程以 ``CREATE_SUSPENDED`` 起来 → 立刻 ``AssignProcessToJobObject`` →
再 ``ResumeThread``。这样 cmd.exe 一个子进程都还没拉起就已经在 job 里，
不存在「跑起来了才发现有漏网进程」的窗口。

同步 / 异步
-----------
- ``shell_run``：``timeout_s`` ≤ ``SYNC_MAX`` 时同步等结果（超时由 job 终止，
  回执带回已收到的输出）。``timeout_s`` 超过阈值 → 立刻返回 ``job_id``，
  输出走事件流，用 ``shell_status`` 取。
- ``shell_start``：总是异步，返回 ``job_id``。
- ``shell_kill``：``TerminateJobObject``，整棵树一起停。
- 每个 job 有 ``timeout_s`` 兜底，watchdog 线程按 job 终止。
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .receipt import CONTRACT_VERSION

ROOT = Path(__file__).resolve().parent.parent
IS_WIN = os.name == "nt"

# ── 常量 ─────────────────────────────────────────────────────────────────

DEFAULT_TIMEOUT = 20.0        # 单条命令默认执行上限（秒），与同步阈值对齐：默认走同步
MAX_TIMEOUT = 600.0           # 硬上限
SYNC_MAX = 20.0               # 超过这个执行上限就不同步等，直接给 job_id
DEFAULT_MAX_CHARS = 20_000    # 单流回执默认字数上限
MAX_JOBS = 64                 # 同时保留的 job 数（超出回收最老的已结束 job）
JOB_TTL = 1800.0              # 已结束 job 在内存里留多久（秒），供 shell_status 取

CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000

# Job Object
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_INFORMATION = 0x0400
TH32CS_SNAPTHREAD = 0x00000004
THREAD_SUSPEND_RESUME = 0x0002


# ── Win32 绑定（只在 Windows 上加载；import 本模块在别的平台上不该炸） ──

if IS_WIN:  # pragma: no branch
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _HANDLE = wintypes.HANDLE
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", ctypes.c_long),
            ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
        ]

    _k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _k32.CreateJobObjectW.restype = _HANDLE
    _k32.SetInformationJobObject.argtypes = (_HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = (_HANDLE, _HANDLE)
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = (_HANDLE, wintypes.UINT)
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.OpenProcess.restype = _HANDLE
    _k32.CloseHandle.argtypes = (_HANDLE,)
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    _k32.CreateToolhelp32Snapshot.restype = _HANDLE
    _k32.Thread32First.argtypes = (_HANDLE, ctypes.POINTER(_THREADENTRY32))
    _k32.Thread32First.restype = wintypes.BOOL
    _k32.Thread32Next.argtypes = (_HANDLE, ctypes.POINTER(_THREADENTRY32))
    _k32.Thread32Next.restype = wintypes.BOOL
    _k32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _k32.OpenThread.restype = _HANDLE
    _k32.ResumeThread.argtypes = (_HANDLE,)
    _k32.ResumeThread.restype = wintypes.DWORD


class JobObject:
    """一个 Job Object 句柄。``KILL_ON_JOB_CLOSE``：句柄关掉 = 整棵树下线。"""

    def __init__(self, name: str | None = None) -> None:
        if not IS_WIN:
            raise RuntimeError("Job Object 只在 Windows 上可用")
        handle = _k32.CreateJobObjectW(None, name)
        if not handle or handle == _INVALID_HANDLE:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW 失败")
        self.handle = handle
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _k32.SetInformationJobObject(
            handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            err = ctypes.get_last_error()
            _k32.CloseHandle(handle)
            raise OSError(err, "SetInformationJobObject 失败")

    def assign(self, pid: int) -> None:
        """把进程放进 job。必须在它开始拉子进程之前做（见模块头）。"""
        hp = _k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_QUERY_INFORMATION, False, pid)
        if not hp or hp == _INVALID_HANDLE:
            raise OSError(ctypes.get_last_error(), f"OpenProcess({pid}) 失败")
        try:
            if not _k32.AssignProcessToJobObject(self.handle, hp):
                raise OSError(ctypes.get_last_error(), f"AssignProcessToJobObject({pid}) 失败")
        finally:
            _k32.CloseHandle(hp)

    def terminate(self, exit_code: int = 1) -> None:
        _k32.TerminateJobObject(self.handle, exit_code)

    def close(self) -> None:
        if getattr(self, "handle", None):
            _k32.CloseHandle(self.handle)
            self.handle = None  # type: ignore[assignment]

    def __del__(self) -> None:  # pragma: no cover - 尽力而为
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


def _resume_process_threads(pid: int) -> int:
    """把挂起的进程恢复运行，返回恢复的线程数。"""
    snap = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snap or snap == _INVALID_HANDLE:
        raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot 失败")
    resumed = 0
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(_THREADENTRY32)
        ok = _k32.Thread32First(snap, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                th = _k32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if th and th != _INVALID_HANDLE:
                    _k32.ResumeThread(th)
                    _k32.CloseHandle(th)
                    resumed += 1
            entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            ok = _k32.Thread32Next(snap, ctypes.byref(entry))
    finally:
        _k32.CloseHandle(snap)
    return resumed


# ── 输出缓冲 ────────────────────────────────────────────────────────────


def _decode(data: bytes) -> str:
    """Windows 控制台输出编码不定：优先 utf-8，再试 gbk/系统 ANSI，最后替换。"""
    for enc in ("utf-8", "gbk", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def truncate_text(text: str, limit_chars: int) -> tuple[str, int]:
    """头 60% + 尾 40%，中间标明被截掉的字符数。返回 (文本, 省略字符数)。"""
    if limit_chars <= 0 or len(text) <= limit_chars:
        return text, 0
    head = limit_chars * 3 // 5
    tail = limit_chars - head
    omitted = len(text) - head - tail
    return f"{text[:head]}\n...[截断 {omitted} 字符]...\n{text[-tail:]}", omitted


class _StreamBuffer:
    """收集一路输出，头尾都留（中间溢出丢弃），并记录真实总字节数。"""

    def __init__(self, cap_bytes: int = 4 * 1024 * 1024, head_keep: int = 512 * 1024) -> None:
        self._buf = bytearray()
        self._total = 0
        self._cap = cap_bytes
        self._head_keep = head_keep
        self.overflow = False

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._total += len(chunk)
        if len(self._buf) + len(chunk) <= self._cap:
            self._buf += chunk
            return
        self.overflow = True
        head = bytes(self._buf[: self._head_keep])
        tail_cap = self._cap - self._head_keep
        tail = bytes(self._buf[self._head_keep:]) + chunk
        self._buf = bytearray(head + tail[-tail_cap:])

    def render(self, limit_chars: int = DEFAULT_MAX_CHARS) -> tuple[str, dict[str, Any]]:
        data = bytes(self._buf)
        text = _decode(data)
        text, omitted_chars = truncate_text(text, limit_chars)
        return text, {
            "bytes": self._total,
            "kept_bytes": len(data),
            "omitted_chars": omitted_chars,
            "stream_overflow": self.overflow,
        }


# ── Job ─────────────────────────────────────────────────────────────────


@dataclass
class _Meta:
    job_id: str
    command: str
    cwd: str
    caller: str
    label: str
    elevated: bool
    timeout_s: float
    started_at: float
    started_iso: str
    pid: int | None = None


class Job:
    """一个被 Job Object 包住的子进程（可能是一整棵树）。"""

    def __init__(
        self,
        meta: _Meta,
        popen: subprocess.Popen,
        job_obj: JobObject,
        events: Any | None,
        audit: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        self.meta = meta
        self._popen = popen
        self._job = job_obj
        self._events = events
        self._audit = audit
        self._lock = threading.Lock()
        self._done = threading.Event()
        self.status = "running"           # running | exited | killed | timeout
        self.exit_code: int | None = None
        self.reason = ""
        self.out = _StreamBuffer()
        self.err = _StreamBuffer()
        self._pumps: list[threading.Thread] = []
        self._finished_at: float | None = None
        self._finisher: threading.Thread | None = None

    # ---- 生命周期 ----
    def start_pumps(self) -> None:
        for stream, buf, name in ((self._popen.stdout, self.out, "stdout"), (self._popen.stderr, self.err, "stderr")):
            if stream is None:
                continue
            t = threading.Thread(target=self._pump, args=(stream, buf, name), name=f"shell-{self.meta.job_id}-{name}", daemon=True)
            t.start()
            self._pumps.append(t)
        self._finisher = threading.Thread(target=self._finish, name=f"shell-{self.meta.job_id}-fin", daemon=True)
        self._finisher.start()

    def _pump(self, stream: Any, buf: _StreamBuffer, name: str) -> None:
        try:
            while True:
                chunk = stream.read1(8192) if hasattr(stream, "read1") else stream.read(8192)
                if not chunk:
                    return
                buf.feed(chunk)
                if self._events is not None:
                    self._events.publish(
                        "shell.output",
                        {
                            "job_id": self.meta.job_id,
                            "stream": name,
                            "text": _decode(chunk),
                        },
                        caller=self.meta.caller,
                    )
        except (ValueError, OSError):  # 管道被关闭（进程被 job 终止）
            return
        except Exception:  # noqa: BLE001 - 读失败不能拖死 job
            return

    def _finish(self) -> None:
        try:
            code = self._popen.wait()
        except Exception:  # noqa: BLE001
            code = None
        for t in self._pumps:
            t.join(timeout=2.0)
        with self._lock:
            if self.status == "running":
                self.status = "exited"
            self.exit_code = code
            self._finished_at = time.monotonic()
        self._done.set()
        if self._events is not None:
            self._events.publish(
                "shell.exit",
                {
                    "job_id": self.meta.job_id,
                    "status": self.status,
                    "exit_code": code,
                    "reason": self.reason,
                    "elapsed_ms": self.elapsed_ms,
                    "pid": self.meta.pid,
                },
                caller=self.meta.caller,
            )
        if self._audit is not None:
            try:
                self._audit({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "caller": self.meta.caller,
                    "command": self.meta.command,
                    "cwd": self.meta.cwd,
                    "job_id": self.meta.job_id,
                    "pid": self.meta.pid,
                    "elevated": self.meta.elevated,
                    "status": self.status,
                    "exit_code": code,
                    "elapsed_ms": self.elapsed_ms,
                })
            except Exception:  # noqa: BLE001 - 审计失败不影响结果
                pass
        try:  # job 句柄的 KILL_ON_JOB_CLOSE 是兜底，正常结束也主动收
            self._job.close()
        except Exception:  # noqa: BLE001
            pass

    # ---- 查询 ----
    @property
    def id(self) -> str:
        return self.meta.job_id

    @property
    def running(self) -> bool:
        return not self._done.is_set()

    @property
    def elapsed_ms(self) -> int:
        end = self._finished_at if self._finished_at is not None else time.monotonic()
        return int((end - self.meta.started_at) * 1000)

    def wait(self, timeout: float) -> bool:
        return self._done.wait(max(0.0, timeout))

    def terminate(self, reason: str = "killed") -> bool:
        """按 job 终止整棵树。已在结束的 job 直接返回 False。"""
        with self._lock:
            if self.status != "running":
                return False
            self.status = "timeout" if reason == "timeout" else "killed"
            self.reason = reason
        try:
            self._job.terminate(1)
        except Exception:  # noqa: BLE001
            try:
                self._popen.kill()
            except Exception:  # noqa: BLE001
                pass
        self._done.wait(5.0)
        return True

    def snapshot(self, limit_chars: int = DEFAULT_MAX_CHARS, tail_only: bool = False) -> dict[str, Any]:
        if tail_only:
            out_text, out_info = self._render_tail(self.out, limit_chars)
            err_text, err_info = self._render_tail(self.err, limit_chars)
        else:
            out_text, out_info = self.out.render(limit_chars)
            err_text, err_info = self.err.render(limit_chars)
        return {
            "job_id": self.meta.job_id,
            "status": self.status,
            "running": self.running,
            "exit_code": self.exit_code,
            "command": self.meta.command,
            "cwd": self.meta.cwd,
            "pid": self.meta.pid,
            "label": self.meta.label,
            "elevated": self.meta.elevated,
            "started": self.meta.started_iso,
            "elapsed_ms": self.elapsed_ms,
            "timeout_s": self.meta.timeout_s,
            "stdout": out_text,
            "stderr": err_text,
            "truncated": {"stdout": out_info, "stderr": err_info},
        }

    @staticmethod
    def _render_tail(buf: _StreamBuffer, limit_chars: int) -> tuple[str, dict[str, Any]]:
        text, info = buf.render(limit_chars)
        if len(text) > limit_chars:
            text = text[-limit_chars:]
            info["tail_only"] = True
        return text, info


# ── 服务 ────────────────────────────────────────────────────────────────


def _receipt(
    job: Job,
    verb: str,
    max_chars: int,
    elevated: bool,
    *,
    expected_exit_code: int | None = None,
) -> dict[str, Any]:
    snap = job.snapshot(max_chars)
    status = snap["status"]
    exit_code = snap["exit_code"]
    checks: list[dict[str, Any]] = []
    if status == "exited":
        ok = True
        if expected_exit_code is not None:
            checks.append({
                "kind": "exit_code",
                "expected": expected_exit_code,
                "actual": exit_code,
                "pass": exit_code == expected_exit_code,
            })
    else:
        ok = False
    verified = bool(checks) and all(bool(c.get("pass")) for c in checks)
    receipt: dict[str, Any] = {
        "ok": ok,
        "verb": verb,
        "provider": "shell-elevated" if elevated else "shell",
        "verified": verified,
        "checks": checks,
        "observed": {
            "status": status,
            "stdout": snap["stdout"],
            "stderr": snap["stderr"],
            "truncated": snap["truncated"],
        },
        "result": {"exit_code": exit_code},
        "contract_version": CONTRACT_VERSION,
        "exit_code": exit_code,
        "status": status,
        "stdout": snap["stdout"],
        "stderr": snap["stderr"],
        "cwd": snap["cwd"],
        "elapsed_ms": snap["elapsed_ms"],
        "duration_ms": snap["elapsed_ms"],
        "job_id": snap["job_id"],
        "pid": snap["pid"],
        "truncated": snap["truncated"],
        "elevated": elevated,
    }
    if status == "timeout":
        receipt["ok"] = False
        receipt["retry"] = "unsafe"
        receipt["error"] = {
            "code": "timeout",
            "message": f"超过 {snap['timeout_s']}s，job 已终止",
            "detail": {"retry": "unsafe"},
            "details": {"retry": "unsafe"},
        }
    elif status == "killed":
        receipt["ok"] = False
        receipt["error"] = {"code": "cancelled", "message": "job 被调用方终止"}
    return receipt


class ShellService:
    """shell 执行器。普通 gateway 和提权 helper 各持有一个实例。"""

    def __init__(
        self,
        *,
        events: Any | None = None,
        audit: Callable[[dict[str, Any]], None] | None = None,
        default_cwd: str | Path | None = None,
        elevated: bool = False,
        default_timeout: float = DEFAULT_TIMEOUT,
        max_timeout: float = MAX_TIMEOUT,
        sync_max: float = SYNC_MAX,
        max_jobs: int = MAX_JOBS,
        job_ttl: float = JOB_TTL,
    ) -> None:
        self.events = events
        self.audit = audit
        self.elevated = elevated
        self.default_cwd = str(default_cwd or ROOT)
        self.default_timeout = float(default_timeout)
        self.max_timeout = float(max_timeout)
        self.sync_max = float(sync_max)
        self.max_jobs = max_jobs
        self.job_ttl = job_ttl
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._watchdog: threading.Thread | None = None

    def close(self) -> None:
        """Revoke all jobs owned by this service using their Job Objects."""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.running:
                job.terminate("killed")

    # ---- 启动 ----
    def _ensure_watchdog(self) -> None:
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._watchdog = threading.Thread(target=self._watch_loop, name="shell-watchdog", daemon=True)
        self._watchdog.start()

    def _watch_loop(self) -> None:
        while True:
            time.sleep(0.5)
            now = time.monotonic()
            with self._lock:
                jobs = list(self._jobs.values())
            for job in jobs:
                if job.running and job.meta.timeout_s > 0 and job.elapsed_ms / 1000.0 > job.meta.timeout_s:
                    job.terminate("timeout")
                elif not job.running and job._finished_at is not None and now - job._finished_at > self.job_ttl:
                    with self._lock:
                        self._jobs.pop(job.id, None)

    def _evict_if_needed(self) -> None:
        with self._lock:
            if len(self._jobs) < self.max_jobs:
                return
            finished = sorted(
                (j for j in self._jobs.values() if not j.running and j._finished_at is not None),
                key=lambda j: j._finished_at or 0.0,
            )
            for job in finished[: max(1, len(finished) // 2)]:
                self._jobs.pop(job.id, None)

    # ---- 启动 job ----
    def start(
        self,
        command: str | list[str],
        *,
        cwd: str | None = None,
        timeout_s: float | None = None,
        stdin: str | None = None,
        env: dict[str, str] | None = None,
        caller: str = "unknown",
        label: str = "",
        wait_for_exit: bool = False,
    ) -> Job:
        if not command:
            raise ValueError("command 不能为空")
        workdir = str(cwd or self.default_cwd)
        if not Path(workdir).is_dir():
            raise ValueError(f"cwd 不存在或不是目录：{workdir}")
        tmo = float(timeout_s if timeout_s is not None else self.default_timeout)
        tmo = max(1.0, min(tmo, self.max_timeout))

        cmd_text = command if isinstance(command, str) else " ".join(command)
        # Elevated broker supplies the complete environment, not an overlay.
        run_env = {} if self.elevated else dict(os.environ)
        run_env.setdefault("PYTHONIOENCODING", "utf-8")
        if env:
            run_env.update({str(k): str(v) for k, v in env.items()})

        self._evict_if_needed()
        job_obj = JobObject()
        flags = CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        kwargs: dict[str, Any] = {
            "cwd": workdir,
            "env": run_env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "stdin": subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            "creationflags": flags,
        }
        try:
            if isinstance(command, str):
                popen = subprocess.Popen(command, shell=True, **kwargs)
            else:
                popen = subprocess.Popen(command, shell=False, **kwargs)
        except Exception as exc:
            job_obj.close()
            raise ValueError(f"启动失败：{exc}") from exc

        try:
            job_obj.assign(popen.pid)
        except OSError:
            # 极端情况（进程已被别的 job 占用）：退化为立即入 job，不挂起等待
            try:
                popen.kill()
            finally:
                job_obj.close()
            raise
        if _resume_process_threads(popen.pid) == 0:  # pragma: no cover - 竞态兜底
            try:
                popen.kill()
            finally:
                job_obj.close()
            raise OSError("无法恢复挂起的进程线程")

        if stdin is not None and popen.stdin is not None:
            try:
                popen.stdin.write(stdin.encode("utf-8"))
                popen.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        meta = _Meta(
            job_id="job_" + uuid.uuid4().hex[:12],
            command=cmd_text,
            cwd=workdir,
            caller=caller,
            label=label or cmd_text[:80],
            elevated=self.elevated,
            timeout_s=tmo,
            started_at=time.monotonic(),
            started_iso=time.strftime("%Y-%m-%dT%H:%M:%S"),
            pid=popen.pid,
        )
        job = Job(meta, popen, job_obj, self.events, self.audit)
        with self._lock:
            self._jobs[job.id] = job
        job.start_pumps()
        self._ensure_watchdog()

        if self.events is not None:
            self.events.publish(
                "shell.start",
                {
                    "job_id": job.id,
                    "command": meta.command,
                    "cwd": meta.cwd,
                    "pid": meta.pid,
                    "timeout_s": tmo,
                    "elevated": self.elevated,
                },
                caller=caller,
            )
        if wait_for_exit:
            job.wait(tmo + 5.0)
        return job

    # ---- 同步执行 ----
    def run(
        self,
        command: str | list[str],
        *,
        cwd: str | None = None,
        timeout_s: float | None = None,
        wait_s: float | None = None,
        stdin: str | None = None,
        env: dict[str, str] | None = None,
        caller: str = "unknown",
        label: str = "",
        max_chars: int = DEFAULT_MAX_CHARS,
        verb: str = "shell_run",
        expected_exit_code: int | None = None,
    ) -> dict[str, Any]:
        tmo = float(timeout_s if timeout_s is not None else self.default_timeout)
        tmo = max(1.0, min(tmo, self.max_timeout))

        # 执行上限超过同步阈值 → 不硬等，直接给 job_id（ADR-002 §2）
        if wait_s is None and tmo > self.sync_max:
            job = self.start(command, cwd=cwd, timeout_s=tmo, stdin=stdin, env=env, caller=caller, label=label)
            return self._running_receipt(job, verb, hint=f"命令执行上限 {tmo:.0f}s 超过同步阈值 {self.sync_max:.0f}s，输出走 /events，或用 shell_status(job_id) 取")
        if wait_s is None:
            wait_s = tmo

        job = self.start(command, cwd=cwd, timeout_s=tmo, stdin=stdin, env=env, caller=caller, label=label)
        finished = job.wait(float(wait_s))
        if not finished:
            if wait_s >= tmo:
                job.terminate("timeout")
                job.wait(2.0)
                return _receipt(job, verb, max_chars, self.elevated, expected_exit_code=expected_exit_code)
            return self._running_receipt(job, verb, hint="wait_s 到点，命令仍在跑；用 shell_status(job_id) 或 /events 取后续输出")
        return _receipt(job, verb, max_chars, self.elevated, expected_exit_code=expected_exit_code)

    def _running_receipt(self, job: Job, verb: str, hint: str = "") -> dict[str, Any]:
        snap = job.snapshot(DEFAULT_MAX_CHARS)
        checks = [
            {
                "kind": "presence",
                "expected": "job running",
                "actual": {"job_id": snap["job_id"], "pid": snap["pid"]},
                "pass": True,
            }
        ]
        receipt: dict[str, Any] = {
            "ok": True,
            "verb": verb,
            "provider": "shell-elevated" if self.elevated else "shell",
            "verified": True,
            "checks": checks,
            "observed": {
                "status": "running",
                "job_id": snap["job_id"],
                "pid": snap["pid"],
            },
            "result": {
                "job_id": snap["job_id"],
                "pid": snap["pid"],
                "status": "running",
            },
            "contract_version": CONTRACT_VERSION,
            "status": "running",
            "job_id": snap["job_id"],
            "pid": snap["pid"],
            "command": snap["command"],
            "cwd": snap["cwd"],
            "elapsed_ms": snap["elapsed_ms"],
            "stdout": snap["stdout"],
            "stderr": snap["stderr"],
            "truncated": snap["truncated"],
            "elevated": self.elevated,
            "events": "/events?last_event_id=0",
        }
        if hint:
            receipt["hint"] = hint
        return receipt

    # ---- 查询 / 控制 ----
    def status(self, job_id: str, max_chars: int = DEFAULT_MAX_CHARS, *, caller: str = "", admin: bool = False) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        if not admin and job.meta.caller != caller:
            return {
                "ok": False,
                "verb": "shell_status",
                "provider": "shell-elevated" if self.elevated else "shell",
                "verified": False,
                "checks": [],
                "observed": {},
                "result": {},
                "contract_version": CONTRACT_VERSION,
                "error": {"code": "denied", "message": "job 属于其他 caller"},
                "job_id": job_id,
            }
        out = job.snapshot(max_chars)
        checks = [{"kind": "presence", "expected": "job_status_read", "actual": out["status"], "pass": True}]
        out.update({
            "ok": True,
            "verb": "shell_status",
            "provider": "shell-elevated" if self.elevated else "shell",
            "verified": True,
            "checks": checks,
            "observed": {"status": out["status"], "stdout": out["stdout"], "stderr": out["stderr"]},
            "result": {"status": out["status"], "exit_code": out["exit_code"], "running": out["running"]},
            "contract_version": CONTRACT_VERSION,
            "elevated": self.elevated,
        })
        return out

    def kill(self, job_id: str, *, caller: str = "", admin: bool = False) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        if not admin and job.meta.caller != caller:
            return {
                "ok": False,
                "verb": "shell_kill",
                "provider": "shell-elevated" if self.elevated else "shell",
                "verified": False,
                "checks": [],
                "observed": {},
                "result": {},
                "contract_version": CONTRACT_VERSION,
                "error": {"code": "denied", "message": "job 属于其他 caller"},
                "job_id": job_id,
            }
        killed = job.terminate("killed")
        st = job.status
        checks = [{"kind": "presence", "expected": "killed", "actual": st, "pass": st == "killed"}]
        return {
            "ok": True,
            "verb": "shell_kill",
            "provider": "shell-elevated" if self.elevated else "shell",
            "verified": st == "killed",
            "checks": checks,
            "observed": {"status": st, "killed": killed},
            "result": {"job_id": job_id, "killed": killed, "status": st, "exit_code": job.exit_code},
            "contract_version": CONTRACT_VERSION,
            "job_id": job_id,
            "killed": killed,
            "status": st,
            "exit_code": job.exit_code,
            "elevated": self.elevated,
        }

    def jobs(self, *, caller: str = "", admin: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [
            {
                "job_id": j.id,
                "status": j.status,
                "running": j.running,
                "exit_code": j.exit_code,
                "command": j.meta.command,
                "cwd": j.meta.cwd,
                "pid": j.meta.pid,
                "caller": j.meta.caller,
                "elapsed_ms": j.elapsed_ms,
                "started": j.meta.started_iso,
            }
            for j in jobs if admin or j.meta.caller == caller
        ]

    def stats(self) -> dict[str, Any]:
        with self._lock:
            jobs = list(self._jobs.values())
        return {
            "jobs": len(jobs),
            "running": sum(1 for j in jobs if j.running),
            "elevated": self.elevated,
            "default_cwd": self.default_cwd,
            "sync_max_s": self.sync_max,
        }


# ── 动词表（给 /verbs 与文档用） ──────────────────────────────────────────

VERB_SPECS: tuple[dict[str, Any], ...] = (
    {
        "verb": "shell_run",
        "group": "shell",
        "scope": "shell",
        "summary": "跑一条命令并等结果；执行上限超过同步阈值时返回 job_id，输出走事件流",
        "params": ["command", "cwd", "timeout_s", "wait_s", "stdin", "env", "max_chars", "expected_exit_code", "elevated"],
    },
    {
        "verb": "shell_start",
        "group": "shell",
        "scope": "shell",
        "summary": "异步起一条命令，立即返回 job_id",
        "params": ["command", "cwd", "timeout_s", "stdin", "env", "label", "elevated"],
    },
    {
        "verb": "shell_status",
        "group": "shell",
        "scope": "shell",
        "summary": "取一个 job 的状态与输出（头尾保留，截断处标明长度）",
        "params": ["job_id", "max_chars"],
    },
    {
        "verb": "shell_kill",
        "group": "shell",
        "scope": "shell",
        "summary": "按 job 终止整棵进程树（TerminateJobObject，绝不按进程名杀）",
        "params": ["job_id"],
    },
    {
        "verb": "shell_jobs",
        "group": "shell",
        "scope": "shell",
        "summary": "列出本进程内的 job",
        "params": [],
    },
)

VERB_NAMES: frozenset[str] = frozenset(spec["verb"] for spec in VERB_SPECS)


def audit_writer(path: str | Path) -> Callable[[dict[str, Any]], None]:
    """JSONL 审计日志写入器（带锁，逐行追加）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()

    def _write(record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        with lock, p.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    return _write
