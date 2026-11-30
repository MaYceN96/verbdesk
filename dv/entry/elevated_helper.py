r"""提权 helper 进程（ADR-002 §4）：用户一次授权，之后永久免弹窗。

运行方式
--------
由**计划任务**在登录时以「最高权限」拉起，管理员只在安装任务时点一次 UAC：

    bin\\dv-elevated-install.ps1      # 装任务（一次 UAC）
    bin\\dv-elevated-uninstall.ps1    # 删任务 = 撤销提权

手动前台跑（调试用，会开一个管理员控制台）：

    python -m dv.entry.elevated_helper --verbose

职责边界
--------
- 只监听 ``\\.\pipe\dv-elevated``（本地 named pipe + ACL + 中完整性标签），不开 TCP。
- 只接受本机同一用户（SID 相同）的进程，可用 ``--allow-caller`` 再收窄。
- 每个请求都过 Job Object，``shell_kill`` 按 job 终止整棵树。
- 所有提权命令写 ``.state/audit-elevated.jsonl``（caller / 命令 / 时间 / exit code）。
- gateway 自己不提权：这里挂掉，gateway 仍以普通权限活着。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import os
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

from ..elevation import (
    PROTOCOL_VERSION,
    PIPE_NAME,
    PIPE_ACCESS_DUPLEX,
    PIPE_READMODE_BYTE,
    PIPE_TYPE_BYTE,
    PIPE_UNLIMITED_INSTANCES,
    PIPE_WAIT,
    ERROR_PIPE_CONNECTED,
    PipeError,
    audit_writer,
    current_user_sid,
    is_elevated,
    make_security_attributes,
    process_image,
    process_sid,
    read_frame,
    write_frame,
    _k32,
    _HANDLE,
    _INVALID_HANDLE,
)
from ..shell import ShellService

LOG = logging.getLogger("dv.elevated")
ROOT = Path(__file__).resolve().parent.parent.parent


def _session_id() -> int:
    try:
        sid = wintypes.DWORD(0)
        if _k32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:  # noqa: BLE001
        pass
    return -1


class HelperServer:
    """named pipe 服务端：一次请求一条连接，一条连接一个线程。"""

    def __init__(
        self,
        *,
        pipe_name: str = PIPE_NAME,
        default_cwd: str | None = None,
        allow_callers: tuple[str, ...] = ("*",),
        audit_path: str | Path | None = None,
        max_workers: int = 8,
    ) -> None:
        self.pipe_name = pipe_name
        self.default_cwd = default_cwd or os.path.expanduser("~")
        self.allow_callers = tuple(allow_callers) or ("*",)
        self.audit = audit_writer(audit_path) if isinstance(audit_path, (str, Path)) else None
        self.shell = ShellService(
            events=None,
            audit=self.audit,
            default_cwd=self.default_cwd,
            elevated=True,
        )
        self.max_workers = max(1, int(max_workers))
        self.started = time.time()
        self._stop = threading.Event()
        self.accepted = 0
        self.denied = 0

    # ---- 调用方校验 ----
    def _check_client(self, pid: int) -> tuple[bool, str]:
        try:
            sid = process_sid(pid)
        except OSError as exc:
            return False, f"取不到客户端 SID：{exc}"
        if sid != current_user_sid():
            return False, f"客户端 SID 不符：{sid}"
        return True, process_image(pid)

    def _caller_allowed(self, caller: str) -> bool:
        return "*" in self.allow_callers or caller in self.allow_callers

    # ---- 协议 ----
    def dispatch(self, req: dict[str, Any], client_pid: int, client_image: str) -> dict[str, Any]:
        op = str(req.get("op") or "")
        caller = str(req.get("caller") or "unknown")
        if req.get("protocol") not in (PROTOCOL_VERSION, None):
            return {"ok": False, "error": {"code": "protocol_mismatch", "message": f"helper 支持 {PROTOCOL_VERSION}"}}
        if not self._caller_allowed(caller):
            self.denied += 1
            LOG.warning("拒绝 caller=%s（不在允许名单）", caller)
            return {"ok": False, "error": {"code": "denied", "message": f"caller {caller} 不在允许名单"}}

        if op == "ping":
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "elevated": is_elevated(),
                "pid": os.getpid(),
                "session_id": _session_id(),
                "user": os.environ.get("USERNAME", ""),
                "sid": current_user_sid(),
                "uptime_s": round(time.time() - self.started, 1),
                "accepted": self.accepted,
                "denied": self.denied,
                "jobs": self.shell.stats(),
                "client_pid": client_pid,
                "client_image": client_image,
            }

        if op == "run":
            command = req.get("command")
            if not command or not isinstance(command, str):
                return {"ok": False, "error": {"code": "invalid_args", "message": "缺少 command"}}
            try:
                receipt = self.shell.run(
                    command,
                    cwd=req.get("cwd"),
                    timeout_s=req.get("timeout_s"),
                    wait_s=req.get("wait_s"),
                    stdin=req.get("stdin"),
                    env=req.get("env") or None,
                    caller=caller,
                    label=req.get("label") or "",
                    max_chars=int(req.get("max_chars") or 20000),
                    expected_exit_code=req.get("expected_exit_code"),
                )
            except ValueError as exc:
                return {"ok": False, "error": {"code": "invalid_args", "message": str(exc)}}
            receipt["client_pid"] = client_pid
            return receipt

        if op == "start":
            command = req.get("command")
            if not command or not isinstance(command, str):
                return {"ok": False, "error": {"code": "invalid_args", "message": "缺少 command"}}
            try:
                job = self.shell.start(
                    command,
                    cwd=req.get("cwd"),
                    timeout_s=req.get("timeout_s"),
                    stdin=req.get("stdin"),
                    env=req.get("env") or None,
                    caller=caller,
                    label=req.get("label") or "",
                )
            except ValueError as exc:
                return {"ok": False, "error": {"code": "invalid_args", "message": str(exc)}}
            return {
                "ok": True,
                "verb": "shell_start",
                "provider": "shell-elevated",
                "verified": True,
                "checks": [{"kind": "presence", "expected": "job running", "actual": {"job_id": job.id, "pid": job.meta.pid}, "pass": True}],
                "observed": {"status": "running", "job_id": job.id, "pid": job.meta.pid},
                "result": {"job_id": job.id, "pid": job.meta.pid, "status": "running"},
                "contract_version": dvshell.CONTRACT_VERSION,
                "status": "running",
                "job_id": job.id,
                "pid": job.meta.pid,
                "cwd": job.meta.cwd,
                "elapsed_ms": job.elapsed_ms,
                "elevated": True,
                "events": "/events",
            }

        if op == "status":
            job_id = str(req.get("job_id") or "")
            snap = self.shell.status(job_id, int(req.get("max_chars") or 20000), caller=str(req.get("caller") or ""))
            if snap is None:
                return {"ok": False, "error": {"code": "invalid_args", "message": f"未知 job_id {job_id}"}}
            return snap

        if op == "kill":
            job_id = str(req.get("job_id") or "")
            snap = self.shell.kill(job_id, caller=str(req.get("caller") or ""))
            if snap is None:
                return {"ok": False, "error": {"code": "invalid_args", "message": f"未知 job_id {job_id}"}}
            return snap

        if op == "jobs":
            jobs_list = self.shell.jobs(caller=str(req.get("caller") or ""))
            return {
                "ok": True,
                "verb": "shell_jobs",
                "provider": "shell-elevated",
                "verified": True,
                "checks": [{"kind": "presence", "expected": "jobs_listed", "actual": len(jobs_list), "pass": True}],
                "observed": {"count": len(jobs_list)},
                "result": {"jobs": jobs_list},
                "contract_version": dvshell.CONTRACT_VERSION,
                "elevated": True,
                "jobs": jobs_list,
            }

        return {"ok": False, "error": {"code": "invalid_args", "message": f"未知 op {op!r}"}}

    # ---- 单条连接 ----
    def _handle_connection(self, handle: Any) -> None:
        """读一条请求、写一条回执。不关句柄：实例会被复用（见 _worker_loop）。"""
        client_pid = 0
        client_image = ""
        try:
            pid = wintypes.ULONG(0)
            if _k32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid)):
                client_pid = int(pid.value)
            ok, detail = self._check_client(client_pid) if client_pid else (False, "取不到客户端 PID")
            if not ok:
                self.denied += 1
                LOG.warning("拒绝连接：%s", detail)
                try:
                    write_frame(handle, {"ok": False, "error": {"code": "denied", "message": detail}})
                    _k32.FlushFileBuffers(handle)
                except PipeError:
                    pass
                return
            client_image = detail
            req = read_frame(handle)
            self.accepted += 1
            LOG.info("op=%s caller=%s client=%s(%d)", req.get("op"), req.get("caller"), client_image, client_pid)
            try:
                resp = self.dispatch(req, client_pid, client_image)
            except Exception as exc:  # noqa: BLE001 - 不能把异常泄漏成断开连接
                LOG.exception("dispatch 失败")
                resp = {"ok": False, "error": {"code": "internal_error", "message": str(exc)}}
            write_frame(handle, resp)
            # DisconnectNamedPipe 会丢弃客户端还没读走的数据；先等对端读空。
            _k32.FlushFileBuffers(handle)
        except PipeError as exc:
            LOG.debug("pipe 断开/错误：%s", exc.message)
        except Exception:  # noqa: BLE001
            LOG.exception("处理连接失败")

    def _worker_loop(self) -> None:
        """一个工作线程持有一个 pipe 实例，循环 connect → 服务 → disconnect。"""
        while not self._stop.is_set():
            sa, sd = make_security_attributes()
            handle = _k32.CreateNamedPipeW(
                self.pipe_name,
                PIPE_ACCESS_DUPLEX,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                PIPE_UNLIMITED_INSTANCES,
                65536,
                65536,
                0,
                ctypes.byref(sa),
            )
            if not handle or handle == _INVALID_HANDLE:
                LOG.error("CreateNamedPipeW 失败 err=%d", ctypes.get_last_error())
                time.sleep(1.0)
                continue
            try:
                while not self._stop.is_set():
                    connected = _k32.ConnectNamedPipe(handle, None)
                    if not connected and ctypes.get_last_error() != ERROR_PIPE_CONNECTED:
                        LOG.error("ConnectNamedPipe 失败 err=%d", ctypes.get_last_error())
                        break
                    self._handle_connection(handle)
                    _k32.DisconnectNamedPipe(handle)
            finally:
                _k32.CloseHandle(handle)

    # ---- 主循环 ----
    def serve_forever(self) -> None:
        if not is_elevated():
            LOG.warning("helper 未提权运行（当前 token 非提权）：请用计划任务以最高权限启动")
        LOG.info("提权 helper 启动 pipe=%s cwd=%s elevated=%s workers=%d",
                 self.pipe_name, self.default_cwd, is_elevated(), self.max_workers)
        for i in range(self.max_workers):
            threading.Thread(target=self._worker_loop, name=f"elev-worker-{i}", daemon=True).start()
        try:
            while not self._stop.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            self.stop()

    def stop(self) -> None:
        self._stop.set()


def _setup_logging(verbose: bool, log_path: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
        except OSError:
            pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def self_test(pipe_name: str) -> int:
    """在进程内起服务端 + 客户端，验证 pipe/ACL/协议/Job Object 全链路。"""
    from ..elevation import ElevatedClient

    server = HelperServer(pipe_name=pipe_name, audit_path=ROOT / ".state" / "audit-elevated-selftest.jsonl")
    t = threading.Thread(target=server.serve_forever, name="selftest-server", daemon=True)
    t.start()
    client = ElevatedClient(pipe_name=pipe_name)
    deadline = time.time() + 5
    while time.time() < deadline and not client.available():
        time.sleep(0.05)
    print("ping:", json.dumps(client.ping(), ensure_ascii=False))
    print("run:", json.dumps(client.run(caller="selftest", command="echo selftest-ok", cwd=str(ROOT)), ensure_ascii=False))
    server.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="desktop-verbs 提权 helper（named pipe，仅本机同用户）")
    ap.add_argument("--pipe", default=PIPE_NAME, help="named pipe 名（默认 \\\\.\\pipe\\dv-elevated）")
    ap.add_argument("--cwd", default=None, help="默认工作目录（默认当前用户 home）")
    ap.add_argument("--allow-caller", action="append", default=[], help="允许的 caller，可多次；默认 *")
    ap.add_argument("--audit", default=str(ROOT / ".state" / "audit-elevated.jsonl"), help="审计日志路径")
    ap.add_argument("--log", default=str(ROOT / ".state" / "elevated-helper.log"), help="进程日志路径")
    ap.add_argument("--max-workers", type=int, default=8, help="并发连接上限")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--self-test", nargs="?", const="\\\\.\\pipe\\dv-elevated-selftest", help="自测：起服务端+客户端跑一条命令")
    args = ap.parse_args(argv)

    if args.self_test:
        _setup_logging(False, None)
        return self_test(args.self_test)

    _setup_logging(args.verbose, Path(args.log))
    server = HelperServer(
        pipe_name=args.pipe,
        default_cwd=args.cwd,
        allow_callers=tuple(args.allow_caller) or ("*",),
        audit_path=args.audit,
        max_workers=args.max_workers,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
