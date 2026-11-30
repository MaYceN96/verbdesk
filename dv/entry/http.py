"""HTTP Gateway：dv 的通用入口，任何能发 HTTP 的客户端都能用。

端点：
    POST /call    {"verb": "...", "args": {...}}   → 回执
    POST /chain   {"steps": [...], "cleanup": [...]}  → 整链持写锁执行 + 失败收尾
    GET  /verbs   动词目录（含 shell 组）
    GET  /health  提供者健康、认证模式、shell/事件统计
    GET  /events  SSE 事件流（Last-Event-ID 续传）

启动：
    python -m dv.entry.http --port 56202 [--host 127.0.0.1] [--keys .state/api-keys.json]

设计（ADR-001 + ADR-002）：
    - 单进程常驻，ThreadingHTTPServer（stdlib），一个 App 实例共享
    - 写动词靠 App 内部写锁串行，读可并行
    - caller 由 API key 推导（ADR-002 §3）；无 key 文件时 gui 兼容旧行为，
      但 shell 一律拒绝 —— shell 不允许先于认证可用
    - shell 动词由本进程的 ShellService 执行（Job Object），elevated=true 的转发给
      提权 helper（named pipe），gateway 自己永不提权（ADR-002 §4）
    - 事件流是 SSE，不是 WebSocket（ADR-002 §5）
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import select
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from .. import auth as dvauth
from .. import chain as dvchain
from .. import events as dvevents
from .. import gateway_keys as dvgw
from .. import owner_console as dvconsole
from .. import shell as dvshell
from ..app import App, WRITE_VERBS
from ..elevation import ElevatedClient, PipeError, audit_writer
from ..receipt import CONTRACT_VERSION, error_receipt as _dv_error_receipt
from ..broker_client import InheritedBrokerClient, BrokerError
from ..errors import VerbError
from ..requests import RequestStore, RequestCapacityError

_REQUESTS = RequestStore()

LOG = logging.getLogger("dv.http")


class _Disconnected:
    """Cancellation predicate for queued work, without consuming request bytes."""
    def __init__(self, connection):
        self.connection = connection

    def is_set(self):
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b''
        except OSError:
            return True
ROOT = Path(__file__).resolve().parent.parent.parent


# ── 运行指标（S1-3）──────────────────────────────────────────────────────

class _Metrics:
    """线程安全的运行统计。只增不减，无锁读、CAS 写。"""
    __slots__ = ("_lock", "_start", "_requests", "_latency_sum", "_errors", "_idempotency_hits",
                 "_auth_denied", "_shell_calls")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start = time.monotonic()
        self._requests = 0
        self._latency_sum = 0.0
        self._errors = 0
        self._idempotency_hits = 0
        self._auth_denied = 0
        self._shell_calls = 0

    def record(self, elapsed_ms: float, error: bool = False) -> None:
        with self._lock:
            self._requests += 1
            self._latency_sum += elapsed_ms
            if error:
                self._errors += 1

    def idempotency_hit(self) -> None:
        with self._lock:
            self._idempotency_hits += 1

    def auth_denied(self) -> None:
        with self._lock:
            self._auth_denied += 1

    def shell_call(self) -> None:
        with self._lock:
            self._shell_calls += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            n = self._requests
            avg = round(self._latency_sum / n, 1) if n else 0.0
            return {
                "uptime_s": round(time.monotonic() - self._start, 1),
                "total_requests": n,
                "avg_latency_ms": avg,
                "errors": self._errors,
                "idempotency_hits": self._idempotency_hits,
                "auth_denied": self._auth_denied,
                "shell_calls": self._shell_calls,
            }


# ── 幂等键缓存（S1-2）─────────────────────────────────────────────────────

class _IdempotencyStore:
    """线程安全的 (caller, key) → response 缓存，TTL 60s。"""

    _TTL = 60  # 秒

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[tuple[str, str], tuple[dict[str, Any], float]] = {}
        self._fingerprints: dict[tuple[str, str], tuple[str, float]] = {}

    def bind(self, caller: str, key: str, fingerprint: str) -> str:
        with self._lock:
            now = time.monotonic()
            self._fingerprints = {k: v for k, v in self._fingerprints.items() if now-v[1] < self._TTL}
            old = self._fingerprints.get((caller, key))
            if old and old[0] != fingerprint:
                return 'conflict'
            if old:
                return 'existing'
            self._fingerprints[(caller, key)] = (fingerprint, now)
            return 'new'

    def get(self, caller: str, key: str) -> dict[str, Any] | None:
        entry = self._store.get((caller, key))
        if entry is None:
            return None
        body, ts = entry
        if time.monotonic() - ts > self._TTL:
            with self._lock:
                self._store.pop((caller, key), None)
            return None
        return dict(body)

    def put(self, caller: str, key: str, body: dict[str, Any]) -> None:
        with self._lock:
            self._store[(caller, key)] = (dict(body), time.monotonic())
        # 懒 GC：顺便扫一遍过期项
        cutoff = time.monotonic() - self._TTL
        stale = [(k, v) for k, v in self._store.items() if v[1] < cutoff]
        for k, _ in stale:
            self._store.pop(k, None)


# 进程级全局（不跨进程）
_METRICS = _Metrics()
_IDEM_STORE = _IdempotencyStore()
_SHUTTING_DOWN = threading.Event()


# ── 请求去重（S2-4）───────────────────────────────────────────────────────

@dataclass
class _DedupEntry:
    """A completed receipt or an in-flight read request."""

    body: dict[str, Any] | None
    created: float
    done: threading.Event


class _DedupStore:
    """Short-window deduplication for read requests only.

    A duplicate arriving while the first read is running waits for its complete
    receipt.  Failed owners discard the entry so a later retry can execute.
    """

    _WINDOW = 0.5  # seconds
    _WAIT = 180.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._store: dict[tuple[str, str, str], _DedupEntry] = {}

    def _key(self, caller: str, verb: str, args: dict[str, Any]) -> tuple[str, str, str]:
        return (caller, verb, _args_hash(args))

    def hit(self, caller: str, verb: str, args: dict[str, Any]) -> dict[str, Any] | None:
        key = self._key(caller, verb, args)
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._store[key] = _DedupEntry(None, time.monotonic(), threading.Event())
                return None  # this request owns execution
            age = time.monotonic() - entry.created
            if entry.body is not None and age > self._WINDOW:
                self._store.pop(key, None)
                self._store[key] = _DedupEntry(None, time.monotonic(), threading.Event())
                return None
            done = entry.done
        # Never return an incomplete placeholder. The owner may be in provider I/O.
        if entry.body is None and not done.wait(self._WAIT):
            return {"ok": False, "error": "dedup_wait_timeout", "verified": False}
        with self._lock:
            current = self._store.get(key)
            body = current.body if current is not None else entry.body
        if body is None:
            return {"ok": False, "error": "dedup_owner_failed", "verified": False}
        _METRICS.idempotency_hit()
        dup = dict(body)
        dup["_dedup"] = True
        dup["elapsed_ms"] = 0
        return dup

    def store(self, caller: str, verb: str, args: dict[str, Any], body: dict[str, Any]) -> None:
        key = self._key(caller, verb, args)
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                entry = _DedupEntry(None, time.monotonic(), threading.Event())
                self._store[key] = entry
            entry.body = dict(body)
            entry.created = time.monotonic()
            entry.done.set()
            self._gc_locked(entry.created)

    def discard(self, caller: str, verb: str, args: dict[str, Any]) -> None:
        key = self._key(caller, verb, args)
        with self._lock:
            entry = self._store.pop(key, None)
            if entry is not None:
                entry.done.set()
            self._gc_locked(time.monotonic())

    def _gc_locked(self, now: float) -> None:
        stale = [
            key for key, entry in self._store.items()
            if entry.body is not None and now - entry.created > self._WINDOW
        ]
        for key in stale:
            self._store.pop(key, None)


def _args_hash(args: dict[str, Any]) -> str:
    """args 的稳定 hash（排序后 JSON），忽略 caller 字段。"""
    import hashlib
    filtered = {k: v for k, v in sorted(args.items()) if k != "caller"}
    raw = json.dumps(filtered, ensure_ascii=False, default=str, sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


# 全局
_DEDUP_STORE = _DedupStore()


# ── 事件总线 / 认证 / shell（ADR-002 §2~§5）───────────────────────────────

_EVENTS = dvevents.EventBus()
_AUTH = dvauth.KeyStore()
_GUARD = dvauth.Guard(_AUTH)
_SHELL = dvshell.ShellService(
    events=_EVENTS,
    audit=dvshell.audit_writer(
        (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "desktop-verbs" / "gateway-state"
         if "Program Files" in str(ROOT) else ROOT / ".state") / "audit-shell.jsonl"
    ),
    default_cwd=str(Path.home()),
)
_GATEWAY_AUDIT = dvgw.GatewayAuditWriter(
    (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "desktop-verbs" / "gateway-state"
     if "Program Files" in str(ROOT) else ROOT / ".state") / "audit-gateway.jsonl"
)
_CONSOLE_SESSIONS = dvconsole.ConsoleSessionStore()
_CONSOLE_THROTTLE = dvconsole.ConsoleLoginThrottle()
def _inherited_broker() -> InheritedBrokerClient | None:
    """Use the ADR-003 channel only when the protected launcher injects both handles."""
    try:
        read_raw = os.environ.pop("DV_BROKER_READ_HANDLE", None)
        write_raw = os.environ.pop("DV_BROKER_WRITE_HANDLE", None)
        if not read_raw or not write_raw:
            return None
        from ..broker_transport import _k32, HANDLE_FLAG_INHERIT
        handles = (int(read_raw), int(write_raw))
        for handle in handles:
            if not _k32.SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0):
                raise OSError("cannot clear broker handle inheritance")
        return InheritedBrokerClient(*handles)
    except (TypeError, ValueError):
        LOG.error("invalid inherited broker handles; refusing broker channel")
        return None


_INHERITED_ELEV = _inherited_broker()
_ELEV = _INHERITED_ELEV or InheritedBrokerClient()

# 提权 helper 健康状态缓存（避免每次 /health 都去 ping 管道）
_ELEV_HEALTH: dict[str, Any] = {"ok": False, "status": "unknown", "checked": 0.0}
_ELEV_HEALTH_LOCK = threading.Lock()
_ELEV_HEALTH_TTL = 5.0


def elevation_health(force: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    with _ELEV_HEALTH_LOCK:
        stale = now - float(_ELEV_HEALTH.get("checked") or 0.0) > _ELEV_HEALTH_TTL
        if not force and not stale:
            return dict(_ELEV_HEALTH)
    health = _ELEV.health()
    health["checked"] = time.monotonic()
    with _ELEV_HEALTH_LOCK:
        _ELEV_HEALTH.clear()
        _ELEV_HEALTH.update(health)
    return dict(health)


# ── App 单例 ────────────────────────────────────────────────────────

_app: App | None = None
_app_lock = threading.Lock()


def get_app(config_path: str) -> App:
    global _app
    if _app is None:
        with _app_lock:
            if _app is None:
                _app = App.from_config(Path(config_path))
                # 链式排队要「整链持写锁」，App.call 内部又会再拿同一把锁，
                # 所以换成 RLock：锁语义不变（同线程可重入），跨线程仍互斥。
                # App owns a reentrant cross-process desktop queue.
                LOG.info("App 初始化完成 provider=%s", list(_app.providers.keys()))
    return _app


_chain_runner: dvchain.ChainRunner | None = None
_chain_lock = threading.Lock()


def get_chain_runner(config_path: str) -> dvchain.ChainRunner:
    global _chain_runner
    if _chain_runner is None:
        with _chain_lock:
            if _chain_runner is None:
                _chain_runner = dvchain.ChainRunner(get_app(config_path), events=_EVENTS)
    return _chain_runner


# ── shell 分发（普通 / 提权两档）─────────────────────────────────────────

_TRUE = {"1", "true", "yes", "on"}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE


def _error_receipt(verb: str, code: str, message: str, **extra: Any) -> dict[str, Any]:
    return _dv_error_receipt(verb, "shell", {"code": code, "message": message}, **extra)


def _map_pipe_error(exc: PipeError | BrokerError) -> str:
    """helper/broker transport errors → dv error code."""
    if exc.reason in {"unavailable", "pipe_closed", "pipe_read_failed", "pipe_write_failed"}:
        return "provider_unavailable"
    if exc.reason == "timeout":
        return "timeout"
    if exc.reason == "denied":
        return "denied"
    return "provider_unavailable"


def dispatch_shell(verb: str, args: dict[str, Any], agent: dvauth.Agent) -> dict[str, Any]:
    """执行 gateway 级 shell 动词。``elevated=true`` 转发给提权 helper。

    返回 dv 回执结构；绝不抛异常（错误也走回执）。
    """
    caller = agent.caller
    elevated = _as_bool(args.get("elevated", False))
    args = {k: v for k, v in args.items() if k != "elevated"}
    verb_label = f"{verb} (elevated)" if elevated else verb
    _METRICS.shell_call()

    # 先声明，避免分支里赋值后静态检查报「可能未绑定」
    command: Any = None
    cwd: Any = None
    stdin: Any = None
    env: dict[str, Any] = {}
    timeout_s: float | None = None
    wait_s: float | None = None
    max_chars: int = dvshell.DEFAULT_MAX_CHARS
    expected_exit_code: int | None = None
    label: str = ""
    job_id: str = ""

    if elevated:
        # 提权是单独的范围：拿到 shell 不等于拿到 shell:elevated
        try:
            _GUARD.require(agent, dvauth.SCOPE_ELEVATED)
        except dvauth.AuthError as exc:
            _METRICS.auth_denied()
            return _error_receipt(verb_label, "denied", exc.message, elevated=True)

    # ---- 参数校验 ----
    if verb in ("shell_run", "shell_start"):
        command = args.get("command")
        if not command or not isinstance(command, (str, list)):
            return _error_receipt(verb_label, "invalid_args", "缺少 command（字符串或 argv 数组）")
        try:
            timeout_s = float(args["timeout_s"]) if args.get("timeout_s") is not None else None
            wait_s = float(args["wait_s"]) if args.get("wait_s") is not None else None
        except (TypeError, ValueError):
            return _error_receipt(verb_label, "invalid_args", "timeout_s / wait_s 必须是数字")
        cwd = args.get("cwd")
        stdin = args.get("stdin")
        env = args.get("env") or {}
        if not isinstance(env, dict):
            return _error_receipt(verb_label, "invalid_args", "env 必须是对象")
        max_chars = int(args.get("max_chars") or dvshell.DEFAULT_MAX_CHARS)
        if args.get("expected_exit_code") is not None:
            try:
                expected_exit_code = int(args["expected_exit_code"])
            except (TypeError, ValueError):
                return _error_receipt(verb_label, "invalid_args", "expected_exit_code 必须是整数")
        label = str(args.get("label") or "")
    elif verb in ("shell_status", "shell_kill"):
        job_id = args.get("job_id")
        if not job_id or not isinstance(job_id, str):
            return _error_receipt(verb_label, "invalid_args", "缺少 job_id")
    elif verb != "shell_jobs":
        return _error_receipt(verb_label, "invalid_args", f"未知 shell 动词 {verb}")

    # ---- 提权：转给 helper ----
    if elevated:
        try:
            if verb == "shell_run":
                return _ELEV.run(caller=caller, command=command, cwd=cwd, timeout_s=timeout_s,
                                 wait_s=wait_s, stdin=stdin, env=env, max_chars=max_chars, label=label,
                                 expected_exit_code=expected_exit_code)
            if verb == "shell_start":
                return _ELEV.start(caller=caller, command=command, cwd=cwd, timeout_s=timeout_s,
                                   stdin=stdin, env=env, label=label)
            if verb == "shell_status":
                return _ELEV.status(caller=caller, job_id=job_id, max_chars=int(args.get("max_chars") or 20000))
            if verb == "shell_kill":
                return _ELEV.kill(caller=caller, job_id=job_id)
            return _ELEV.jobs(caller=caller)
        except (PipeError, BrokerError) as exc:
            return _error_receipt(verb_label, _map_pipe_error(exc), exc.message, elevated=True)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("提权转发失败")
            return _error_receipt(verb_label, "provider_unavailable", str(exc), elevated=True)

    # ---- 普通 shell：本进程执行（gateway 自身权限）----
    try:
        if verb == "shell_run":
            return _SHELL.run(command, cwd=cwd, timeout_s=timeout_s, wait_s=wait_s, stdin=stdin,
                              env=env, caller=caller, label=label, max_chars=max_chars,
                              expected_exit_code=expected_exit_code)
        if verb == "shell_start":
            job = _SHELL.start(command, cwd=cwd, timeout_s=timeout_s, stdin=stdin, env=env,
                               caller=caller, label=label)
            return {
                "ok": True,
                "verb": "shell_start",
                "provider": "shell",
                "verified": True,
                "checks": [
                    {
                        "kind": "presence",
                        "expected": "job running",
                        "actual": {"job_id": job.id, "pid": job.meta.pid},
                        "pass": True,
                    }
                ],
                "observed": {"status": "running", "job_id": job.id, "pid": job.meta.pid},
                "result": {"job_id": job.id, "pid": job.meta.pid, "status": "running"},
                "contract_version": CONTRACT_VERSION,
                "status": "running",
                "job_id": job.id,
                "pid": job.meta.pid,
                "command": job.meta.command,
                "cwd": job.meta.cwd,
                "elapsed_ms": job.elapsed_ms,
                "elevated": False,
                "events": "/events",
            }
        if verb == "shell_status":
            snap = _SHELL.status(job_id, int(args.get("max_chars") or dvshell.DEFAULT_MAX_CHARS), caller=caller, admin=agent.is_admin)
            if snap is None:
                return _error_receipt(verb_label, "invalid_args", f"未知 job_id {job_id}")
            return snap
        if verb == "shell_kill":
            snap = _SHELL.kill(job_id, caller=caller, admin=agent.is_admin)
            if snap is None:
                return _error_receipt(verb_label, "invalid_args", f"未知 job_id {job_id}")
            return snap
        jobs_list = _SHELL.jobs(caller=caller, admin=agent.is_admin)
        return {
            "ok": True,
            "verb": "shell_jobs",
            "provider": "shell",
            "verified": True,
            "checks": [{"kind": "presence", "expected": "jobs_listed", "actual": len(jobs_list), "pass": True}],
            "observed": {"count": len(jobs_list)},
            "result": {"jobs": jobs_list},
            "contract_version": CONTRACT_VERSION,
            "elevated": False,
            "jobs": jobs_list,
        }
    except ValueError as exc:
        return _error_receipt(verb_label, "invalid_args", str(exc))
    except OSError as exc:
        return _error_receipt(verb_label, "provider_unavailable", str(exc))
    except Exception as exc:  # noqa: BLE001
        LOG.exception("shell 执行失败")
        return _error_receipt(verb_label, "internal_error", str(exc))


# ── 请求处理 ────────────────────────────────────────────────────────


class DVHTTPHandler(BaseHTTPRequestHandler):
    """每个请求一个线程，共享同一个 App 实例。"""

    server_version = "desktop-verbs/1.1"
    timeout = 180  # 上游最长 120s，这里留余量

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - " + fmt, self.address_string(), *args)

    def _send_json(self, code: int, body: dict, *, extra_headers: dict[str, str] | None = None) -> None:
        payload = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(payload)

    # ---- 统一鉴权 ----
    def _identify(self) -> dvauth.Agent | None:
        """认证失败时已经写好回执并返回 None。"""
        try:
            return _GUARD.identify(self.headers.get("X-API-Key"), self.headers.get("X-Caller"))
        except dvauth.AuthError as exc:
            _METRICS.auth_denied()
            _METRICS.record(0, error=True)
            self._send_json(exc.status, exc.to_dict())
            return None

    # ── POST /call ──────────────────────────────────────────────────

    def _handle_call(self) -> None:
        if _SHUTTING_DOWN.is_set():
            return self._send_json(503, {"ok": False, "error": "server draining"})

        agent = self._identify()
        if agent is None:
            return
        caller = agent.caller
        idem_key = self.headers.get("Idempotency-Key")
        t0 = time.perf_counter()

        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            return self._send_json(400, {"ok": False, "error": f"bad json: {exc}"})

        if not isinstance(body, dict):
            return self._send_json(400, {"ok": False, "error": "'body' must be an object"})

        verb = body.get("verb")
        args = body.get("args", {})

        if not verb or not isinstance(verb, str):
            return self._send_json(400, {"ok": False, "error": "missing 'verb' (string)"})
        if not isinstance(args, dict):
            return self._send_json(400, {"ok": False, "error": "'args' must be an object"})
        if "caller" in args and verb not in dvgw.MANAGEMENT_VERBS:
            # ADR-002 §3：caller 由 key 推导，arg 里的 caller 一律忽略（管理动词的 args.caller 是 target_caller）
            LOG.warning("忽略 args.caller=%r（caller 由 key 推导）", args.get("caller"))
            args = {k: v for k, v in args.items() if k != "caller"}

        # 范围校验：shell 动词要 shell；elevated 另要 shell:elevated（在 dispatch 里再查）
        scope = dvauth.scope_for_verb(verb)
        try:
            _GUARD.require(agent, scope)
            if verb in dvshell.VERB_NAMES and args.get('elevated'):
                _GUARD.require(agent, dvauth.SCOPE_ELEVATED)
        except dvauth.AuthError as exc:
            _METRICS.auth_denied()
            _METRICS.record(0, error=True)
            return self._send_json(exc.status, exc.to_dict())

        # S1-2: 幂等键命中 → 直接返回缓存回执
        if idem_key:
            bound = _IDEM_STORE.bind(caller, idem_key, _args_hash({'verb':verb,'args':args}))
            if bound == 'conflict':
                return self._send_json(409, {'ok':False,'error':'idempotency key reused for different request'})
            cached = _IDEM_STORE.get(caller, idem_key)
            if cached is not None:
                _METRICS.idempotency_hit()
                cached["_idempotency"] = True
                cached["elapsed_ms"] = 0
                return self._send_json(200, cached)
            if bound == 'existing':
                return self._send_json(409, {'ok': False, 'error': 'idempotent request still pending', 'retry_after_ms': 500})

        # ---- gateway 级 shell 动词：不走 provider 路由 ----
        if verb in dvshell.VERB_NAMES:
            try:
                tracked = _REQUESTS.create(caller,verb)
            except RequestCapacityError:
                return self._send_json(429,{'ok':False,'error':'request capacity reached'})
            _REQUESTS.mark_running(tracked['id'])
            receipt = dispatch_shell(verb, dict(args), agent)
            receipt['request_id'] = tracked['id']
            _REQUESTS.finish(tracked['id'],receipt)
            elapsed = int((time.perf_counter() - t0) * 1000)
            receipt.setdefault("elapsed_ms", elapsed)
            receipt.setdefault("caller", caller)
            receipt.setdefault("duration_ms", elapsed)
            _METRICS.record(elapsed)
            if idem_key:
                _IDEM_STORE.put(caller, idem_key, receipt)
            LOG.info("shell %s caller=%s ok=%s elevated=%s %dms",
                     verb, caller, receipt.get("ok"), receipt.get("elevated"), elapsed)
            return self._send_json(200, receipt)

        # ---- gateway 域动词（whoami / gateway_status / keys_*）----
        if verb in dvgw.GATEWAY_VERBS:
            try:
                tracked = _REQUESTS.create(caller, verb)
            except RequestCapacityError:
                return self._send_json(429, {"ok": False, "error": "request capacity reached"})
            _REQUESTS.mark_running(tracked["id"])
            receipt = dvgw.dispatch_gateway_verb(
                verb,
                dict(args),
                agent,
                store=_AUTH,
                broker=_ELEV,
                audit=_GATEWAY_AUDIT,
                elevation_health_fn=elevation_health,
                request_id=tracked["id"],
            )
            _REQUESTS.finish(tracked["id"], receipt)
            elapsed = int((time.perf_counter() - t0) * 1000)
            receipt.setdefault("elapsed_ms", elapsed)
            receipt.setdefault("caller", caller)
            receipt.setdefault("duration_ms", elapsed)
            _METRICS.record(elapsed, error=not receipt.get("ok"))
            if idem_key:
                _IDEM_STORE.put(caller, idem_key, receipt)
            return self._send_json(200, receipt)

        app = get_app(self.server.config_path)  # type: ignore[attr-defined]
        registry = app.registry

        if verb not in registry:
            return self._send_json(404, {
                "ok": False,
                "error": f"unknown verb: {verb}",
                "hint": "GET /verbs 查看可用动词",
            })

        dedup_args = {k: v for k, v in args.items() if not k.startswith('_')}
        # S2-4: 请求去重（只对读动词；写动词连按两次是有意的，F-18）
        if not idem_key and verb not in WRITE_VERBS:
            dup = _DEDUP_STORE.hit(caller, verb, dedup_args)
            if dup is not None:
                return self._send_json(200, dup)

        dedup_args = {k: v for k, v in args.items() if not k.startswith('_')}
        # S2-1 + S2-2: 通过线程池 dispatch，超出返回 429
        if not self.server._active.acquire(blocking=False):  # type: ignore[attr-defined]
            _DEDUP_STORE.discard(caller, verb, dedup_args)
            _METRICS.record(0, error=True)
            return self._send_json(429, {
                "ok": False,
                "error": "too many concurrent requests (max 20)",
                "retry_after_ms": 500,
            })

        try:
            args = {k: v for k, v in args.items() if not k.startswith('_')}
            tracked = _REQUESTS.create(caller,verb)
            token = _REQUESTS.cancellation(tracked['id'], external=_Disconnected(self.connection).is_set)
            receipt = app.call(verb, caller=caller, _cancel=token, _on_running=token.mark_running, **args)
            receipt['request_id'] = tracked['id']
            _REQUESTS.finish(tracked['id'],receipt)
        except RequestCapacityError:
            _DEDUP_STORE.discard(caller, verb, dedup_args)
            return self._send_json(429,{'ok':False,'error':'request capacity reached'})
        except Exception as exc:
            _DEDUP_STORE.discard(caller, verb, dedup_args)
            LOG.exception("call %s failed", verb)
            if 'tracked' in locals():
                _REQUESTS.finish(tracked['id'],{'ok':False,'error':'execution_failed'})
            elapsed = int((time.perf_counter() - t0) * 1000)
            _METRICS.record(elapsed, error=True)
            _EVENTS.publish("verb.error", {"verb": verb, "error": str(exc)}, caller=caller)
            return self._send_json(500, _dv_error_receipt(
                verb,
                None,
                {"code": "internal_error", "message": str(exc)},
                duration_ms=elapsed,
                caller=caller,
            ))
        finally:
            try:
                self.server._active.release()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass

        elapsed = int((time.perf_counter() - t0) * 1000)
        receipt.setdefault("elapsed_ms", elapsed)
        receipt.setdefault("caller", caller)
        _METRICS.record(elapsed)

        # S1-2: 写入幂等缓存
        if idem_key:
            _IDEM_STORE.put(caller, idem_key, receipt)
            receipt["_idempotency"] = False

        # S2-4: 写入去重缓存（只读动词，见 F-18）
        if not idem_key and verb not in WRITE_VERBS:
            _DEDUP_STORE.store(caller, verb, args, receipt)

        LOG.info("call %s caller=%s ok=%s verified=%s %dms",
                 verb, caller, receipt.get("ok"), receipt.get("verified"), elapsed)
        self._send_json(200, receipt)

    # ── POST /chain（S3 链式排队）────────────────────────────────────

    def _handle_chain(self) -> None:
        if _SHUTTING_DOWN.is_set():
            return self._send_json(503, {"ok": False, "error": "server draining"})
        agent = self._identify()
        if agent is None:
            return
        try:
            _GUARD.require(agent, dvauth.SCOPE_GUI)
        except dvauth.AuthError as exc:
            _METRICS.auth_denied()
            return self._send_json(exc.status, exc.to_dict())

        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            return self._send_json(400, {"ok": False, "error": f"bad json: {exc}"})
        if not isinstance(body, dict):
            return self._send_json(400, {"ok": False, "error": "'body' must be an object"})

        steps = body.get("steps")
        cleanup = body.get("cleanup")
        if not isinstance(steps, list) or not steps:
            return self._send_json(400, {"ok": False, "error": "'steps' 必须是非空数组"})
        if cleanup is not None and not isinstance(cleanup, list):
            return self._send_json(400, {"ok": False, "error": "'cleanup' 必须是数组"})
        if not self.server._active.acquire(blocking=False):  # type: ignore[attr-defined]
            _METRICS.record(0, error=True)
            return self._send_json(429, {"ok": False, "error": "too many concurrent requests (max 20)",
                                         "retry_after_ms": 500})
        try:
            runner = get_chain_runner(self.server.config_path)  # type: ignore[attr-defined]
            tracked = _REQUESTS.create(agent.caller,'chain')
            token = _REQUESTS.cancellation(tracked['id'],external=_Disconnected(self.connection).is_set)
            receipt = runner.run(
                steps,
                caller=agent.caller,
                cleanup=cleanup,
                stop_on_error=bool(body.get("stop_on_error", True)),
                cancel=token,
                on_running=token.mark_running,
            )
            receipt['request_id'] = tracked['id']
            _REQUESTS.finish(tracked['id'],receipt)
        except RequestCapacityError:
            return self._send_json(429,{'ok':False,'error':'request capacity reached'})
        except (dvchain.ChainError, VerbError) as exc:
            if 'tracked' in locals():
                _REQUESTS.finish(tracked['id'],{'ok':False,'error':exc.code})
            _METRICS.record(0, error=True)
            return self._send_json(400, {"ok": False, "verb": "chain", "error": {"code": exc.code, "message": exc.message}})
        except Exception as exc:  # noqa: BLE001
            LOG.exception("chain 执行失败")
            if 'tracked' in locals():
                _REQUESTS.finish(tracked['id'],{'ok':False,'error':'execution_failed'})
            _METRICS.record(0, error=True)
            return self._send_json(500, _dv_error_receipt(
                "chain",
                None,
                {"code": "internal_error", "message": str(exc)},
            ))
        finally:
            try:
                self.server._active.release()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass

        _METRICS.record(float(receipt.get("elapsed_ms") or 0))
        receipt.setdefault("caller", agent.caller)
        LOG.info("chain caller=%s ok=%s steps=%s/%s %sms", agent.caller, receipt.get("ok"),
                 receipt.get("steps_run"), receipt.get("steps_total"), receipt.get("elapsed_ms"))
        self._send_json(200, receipt)

    # ── GET /verbs ──────────────────────────────────────────────────

    def _handle_requests(self):
        if _SHUTTING_DOWN.is_set():
            return self._send_json(503,{'ok':False,'error':'server draining'})
        agent = self._identify()
        if agent is None:
            return
        path = urlparse(self.path).path
        parts = path.strip('/').split('/')
        if self.command == 'GET':
            try:
                body = ({'ok':True, 'requests':_REQUESTS.list(agent.caller)} if len(parts)==1
                        else {'ok':True,'request':_REQUESTS.get(parts[1],agent.caller)})
                return self._send_json(200,body)
            except KeyError:
                return self._send_json(404,{'ok':False,'error':'unknown request'})
        if len(parts)==3 and parts[2]=='cancel':
            try:
                return self._send_json(200,{'ok':True,'request':_REQUESTS.cancel(parts[1],agent.caller)})
            except KeyError:
                return self._send_json(404,{'ok':False,'error':'unknown request'})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length',0))))
            verb = body.get('verb')
            args = body.get('args',{})
            if not isinstance(verb,str) or not isinstance(args,dict):
                raise ValueError('verb and args required')
            _GUARD.require(agent,dvauth.scope_for_verb(verb))
            if args.get('elevated'):
                _GUARD.require(agent,dvauth.SCOPE_ELEVATED)
            if verb != 'chain' and verb not in dvshell.VERB_NAMES and verb not in get_app(self.server.config_path).registry:
                raise ValueError('unknown verb')
            if not self.server._active.acquire(blocking=False):
                return self._send_json(429,{'ok':False,'error':'execution capacity reached'})
            try:
                record = _REQUESTS.create(agent.caller,verb)
            except Exception:
                self.server._active.release()
                raise
        except dvauth.AuthError as exc:
            return self._send_json(exc.status,exc.to_dict())
        except RequestCapacityError:
            return self._send_json(429,{'ok':False,'error':'request capacity reached'})
        except (ValueError,AttributeError,TypeError):
            return self._send_json(400,{'ok':False,'error':'invalid request'})
        token = _REQUESTS.cancellation(record['id'])
        def execute():
            try:
                clean = {k:v for k,v in args.items() if k!='caller' and not k.startswith('_')}
                if verb in dvshell.VERB_NAMES:
                    result = (dispatch_shell(verb,clean,agent) if token.mark_running()
                              else {'ok':False,'error':{'code':'cancelled'}})
                elif verb == 'chain':
                    result = get_chain_runner(self.server.config_path).run(
                        clean.get('steps',[]),caller=agent.caller,cleanup=clean.get('cleanup'),
                        stop_on_error=bool(clean.get('stop_on_error',True)),cancel=token,on_running=token.mark_running)
                else:
                    result = get_app(self.server.config_path).call(verb,caller=agent.caller,
                        _cancel=token,_on_running=token.mark_running,**clean)
            except Exception:
                result = {'ok':False,'error':{'code':'execution_failed','message':'request execution failed'}}
            finally:
                self.server._active.release()
            try:
                final = _REQUESTS.finish(record['id'],result)
                _EVENTS.publish('request.completed',{'id':record['id'],'state':final['state']},caller=agent.caller)
            except KeyError:
                pass  # cancelled terminal history may have expired
        threading.Thread(target=execute,daemon=True).start()
        self._send_json(202,{'ok':True,'request':record,'status_url':'/requests/'+record['id']})

    def _handle_verbs(self) -> None:
        agent = self._identify()
        if agent is None:
            return
        shell_verbs = []
        for spec in dvshell.VERB_SPECS:
            entry = dict(spec)
            entry["available"] = agent.has(str(entry.get("scope") or dvauth.SCOPE_GUI))
            shell_verbs.append(entry)

        try:
            app = get_app(self.server.config_path)  # type: ignore[attr-defined]
            reg = app.registry
            verbs_list = []
            for v in reg.all():
                verbs_list.append({
                    "verb": v.id,
                    "group": v.group,
                    "summary": v.summary or "",
                    "params": list(v.params),
                    "scope": dvauth.SCOPE_GUI,
                })
            groups = reg.groups()
            coverage = reg.coverage()
        except Exception as exc:  # noqa: BLE001 - provider 挂了也要能看到 shell 动词
            LOG.exception("读取动词目录失败")
            return self._send_json(503, {
                "ok": False,
                "error": f"registry unavailable: {exc}",
            })

        verbs_list.extend(shell_verbs)
        groups["shell"] = len(shell_verbs)
        gw_verbs = [dict(s, available=True) for s in dvgw.IDENTITY_VERB_SPECS]
        if _AUTH.is_manager(agent.caller):
            gw_verbs.extend(dict(s, available=True) for s in dvgw.MANAGEMENT_VERB_SPECS)
        verbs_list.extend(gw_verbs)
        groups["gateway"] = len(gw_verbs)
        self._send_json(200, {
            "ok": True,
            "count": len(verbs_list),
            "groups": groups,
            "coverage": coverage,
            "auth": {
                "enabled": _AUTH.enabled,
                "caller": agent.caller,
                "scopes": sorted(agent.scopes),
                "full_access": agent.full_access,
                "is_manager": _AUTH.is_manager(agent.caller),
            },
            "verbs": verbs_list,
        })

    # ── GET /health ─────────────────────────────────────────────────

    def _handle_health(self) -> None:
        agent = self._identify()
        if agent is None:
            return
        try:
            app = get_app(self.server.config_path)  # type: ignore[attr-defined]
            provider_health = app.health()
            degraded = any(not p.get("ok") for p in provider_health.values())
            code = 503 if degraded else 200
            resp: dict[str, Any] = {
                "ok": not degraded,
                "providers": provider_health,
                "metrics": _METRICS.snapshot(),
                "auth": _AUTH.stats(),
                "events": _EVENTS.stats(),
                "shell": _SHELL.stats(),
                "elevation": elevation_health(),
                "chain": {"max_steps": dvchain.MAX_STEPS, "max_seconds": dvchain.MAX_SECONDS},
            }
            if _SHUTTING_DOWN.is_set():
                resp["status"] = "draining"
                resp["ok"] = False
                code = 503
            self._send_json(code, resp)
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})

    # ── GET /events（SSE）────────────────────────────────────────────

    def _handle_events(self) -> None:
        agent = self._identify()
        if agent is None:
            return
        try:
            _GUARD.require(agent, dvauth.SCOPE_GUI)
        except dvauth.AuthError as exc:
            _METRICS.auth_denied()
            return self._send_json(exc.status, exc.to_dict())

        query = parse_qs(urlparse(self.path).query)
        last_id = dvevents.parse_last_event_id(
            self.headers.get("Last-Event-ID"),
            (query.get("last_event_id") or [None])[0],
        )
        sub = _EVENTS.subscribe(caller=agent.caller, admin=agent.is_admin, last_event_id=last_id)

        self.send_response(200)
        for key, value in dvevents.SSE_HEADERS:
            self.send_header(key, value)
        self.end_headers()

        LOG.info("SSE 订阅 caller=%s admin=%s last_id=%s", agent.caller, agent.is_admin, last_id)
        try:
            # 首帧给客户端一点上下文（SSE 注释，不占事件 id）
            self.wfile.write(dvevents.sse_comment(f"subscribed caller={agent.caller} admin={int(agent.is_admin)}"))
            self.wfile.flush()
            for chunk in dvevents.sse_stream(sub, stop=_SHUTTING_DOWN):
                try:
                    current = _GUARD.identify(self.headers.get('X-API-Key'), None)
                    if current != agent:
                        break
                except dvauth.AuthError:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            LOG.info("SSE 客户端断开 caller=%s", agent.caller)
        finally:
            _EVENTS.unsubscribe(sub)
            self.close_connection = True

    # ── 路由 ────────────────────────────────────────────────────────

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == '/identity':
            agent = self._identify()
            if agent is not None:
                self._send_json(200, {'ok':True,'caller':agent.caller,'scopes':sorted(agent.scopes),
                                     'authenticated':bool(agent.key_id)})
        elif path == '/requests' or path.startswith('/requests/'):
            self._handle_requests()
        elif path == '/runtime':
            agent = self._identify()
            if agent is not None:
                app = get_app(self.server.config_path)
                body = {'ok':True,'desktop':app._write_lock.describe()}
                body['requests'] = _REQUESTS.stats(agent.caller)
                if agent.is_admin:
                    body['callers'] = app.caller_stats()
                self._send_json(200, body)
        elif path == "/verbs":
            self._handle_verbs()
        elif path == "/health":
            self._handle_health()
        elif path == "/events":
            self._handle_events()
        elif path == "/console" or path == "/console/state":
            if not dvconsole.is_local_client(self.client_address):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Owner console is localhost-only"})
            if not dvconsole.is_allowed_console_host(self.headers.get("Host")):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Forbidden console Host header"})
            token = (
                self.headers.get(dvconsole.SESSION_HEADER_NAME)
                or dvconsole.extract_session_cookie(self.headers.get("Cookie"))
            )
            current_salt = _AUTH.console_password_salt()
            has_session = _CONSOLE_SESSIONS.verify(token, current_salt=current_salt)
            if not has_session:
                if self.headers.get("X-API-Key"):
                    agent = self._identify()
                    if agent is None:
                        return
                    if not _AUTH.is_manager(agent.caller):
                        return self._send_json(403, {"ok": False, "error": "denied", "message": "Owner console requires manager key"})
                else:
                    if path == "/console/state":
                        return self._send_json(401, {"ok": False, "error": "denied", "message": "Owner console login required"})
                    # 未登录且无 X-API-Key：/console 只返回登录框，不返回任何数据
                    body = dvconsole.render_login_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            broker_audit = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "desktop-verbs" / "audit-elevated.jsonl"
            st = dvconsole.console_state(
                store=_AUTH,
                gateway_audit_path=_GATEWAY_AUDIT.path,
                broker_audit_path=broker_audit,
                elevation_health=elevation_health(),
            )
            if path == "/console/state":
                self._send_json(200, st)
            else:
                body = dvconsole.render_console_html(st).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        else:
            self._send_json(404, {"ok": False, "error": f"not found: {path}"})

    def do_POST(self) -> None:
        if self.path == '/requests' or self.path.startswith('/requests/'):
            self._handle_requests()
        elif self.path == "/call":
            self._handle_call()
        elif self.path == "/chain":
            self._handle_chain()
        elif self.path == "/console/login":
            if not dvconsole.is_local_client(self.client_address):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Owner console is localhost-only"})
            if not dvconsole.is_allowed_console_host(self.headers.get("Host")):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Forbidden console Host header"})
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            ctype = (self.headers.get("Content-Type") or "").lower()
            password = ""
            is_form = "application/x-www-form-urlencoded" in ctype
            if is_form:
                form = parse_qs(raw.decode("utf-8", errors="replace"))
                password = (form.get("password") or [""])[0]
            else:
                try:
                    data = json.loads(raw or b"{}")
                    password = str((data or {}).get("password") or "")
                except (json.JSONDecodeError, ValueError):
                    return self._send_json(400, {"ok": False, "error": "invalid_args", "message": "bad json"})

            # C4：锁定期内不跑 scrypt、不计入失败次数，直接回 401 + retry_after_s
            locked_retry = _CONSOLE_THROTTLE.check_locked()
            if locked_retry is not None:
                if is_form:
                    body = dvconsole.render_login_html(f"登录失败次数过多，请在 {locked_retry} 秒后重试").encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                return self._send_json(
                    401,
                    {"ok": False, "error": "denied", "message": "登录失败次数过多，请稍后再试", "retry_after_s": locked_retry},
                )

            if not _AUTH.verify_console_password(password):
                triggered, lock_s, total_failures = _CONSOLE_THROTTLE.record_failure()
                if triggered and lock_s is not None:
                    try:
                        _GATEWAY_AUDIT.write({
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "event": "console_login_locked",
                            "caller": "console",
                            "failures": total_failures,
                            "lock_duration_s": lock_s,
                        })
                    except Exception:  # noqa: BLE001
                        pass
                if is_form:
                    body = dvconsole.render_login_html("密码错误或未设置控制台密码").encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                err_payload: dict[str, Any] = {"ok": False, "error": "denied", "message": "密码错误或未设置控制台密码"}
                if triggered and lock_s is not None:
                    err_payload["retry_after_s"] = lock_s
                return self._send_json(401, err_payload)

            _CONSOLE_THROTTLE.record_success()
            salt = _AUTH.console_password_salt()
            token, expires_at = _CONSOLE_SESSIONS.create(salt=salt)
            cookie_val = (
                f"{dvconsole.SESSION_COOKIE_NAME}={token}; HttpOnly; SameSite=Strict; "
                f"Path=/console; Max-Age={int(_CONSOLE_SESSIONS.ttl_s)}"
            )
            if is_form:
                self.send_response(303)
                self.send_header("Location", "/console")
                self.send_header("Set-Cookie", cookie_val)
                self.end_headers()
                return
            # C1：JSON 登录只在响应体回 session + expires_at，不 Set-Cookie
            payload = json.dumps({"ok": True, "session": token, "expires_at": expires_at}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/console/logout":
            if not dvconsole.is_local_client(self.client_address):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Owner console is localhost-only"})
            if not dvconsole.is_allowed_console_host(self.headers.get("Host")):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Forbidden console Host header"})
            token = (
                self.headers.get(dvconsole.SESSION_HEADER_NAME)
                or dvconsole.extract_session_cookie(self.headers.get("Cookie"))
            )
            _CONSOLE_SESSIONS.revoke(token)
            payload = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", f"{dvconsole.SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/console; Max-Age=0")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif self.path == "/console/action":
            if not dvconsole.is_local_client(self.client_address):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Owner console is localhost-only"})
            if not dvconsole.is_allowed_console_host(self.headers.get("Host")):
                return self._send_json(403, {"ok": False, "error": "denied", "message": "Forbidden console Host header"})
            # C9：管理写发起入口只认 X-Console-Session 头（不认 cookie），或显式 X-API-Key
            sess_token = self.headers.get(dvconsole.SESSION_HEADER_NAME)
            allow_console_session = False
            if sess_token:
                current_salt = _AUTH.console_password_salt()
                if not _CONSOLE_SESSIONS.verify(sess_token, current_salt=current_salt):
                    return self._send_json(401, {"ok": False, "error": "denied", "message": "Console session invalid or expired"})
                agent = dvauth.Agent(caller=dvauth.RESERVED_CALLER_EXACT, key_id=dvauth.RESERVED_CALLER_EXACT, scopes=frozenset(), full_access=False)
                allow_console_session = True
            elif self.headers.get("X-API-Key"):
                agent = self._identify()
                if agent is None:
                    return
            else:
                return self._send_json(401, {"ok": False, "error": "denied", "message": "X-Console-Session header required"})
            try:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.loads(raw)
            except (json.JSONDecodeError, ValueError) as exc:
                return self._send_json(400, {"ok": False, "error": f"bad json: {exc}"})
            verb = str((body or {}).get("verb") or "")
            args = (body or {}).get("args") or {}
            if verb not in dvgw.MANAGEMENT_WRITE_VERBS or not isinstance(args, dict):
                return self._send_json(400, {"ok": False, "error": "invalid_args", "message": "仅支持 keys_create/keys_revoke/keys_rotate/keys_set_scopes"})
            receipt, plaintext = dvgw.dispatch_gateway_verb_with_plaintext(
                verb,
                dict(args),
                agent,
                store=_AUTH,
                broker=_ELEV,
                audit=_GATEWAY_AUDIT,
                elevation_health_fn=elevation_health,
                allow_console_session=allow_console_session,
            )
            resp_body = dict(receipt)
            if allow_console_session and plaintext:
                resp_result = dict(resp_body.get("result") or {})
                resp_result["plaintext"] = plaintext
                resp_body["result"] = resp_result
            self._send_json(200, resp_body, extra_headers={"Cache-Control": "no-store"})
        else:
            self._send_json(404, {"ok": False, "error": f"not found: {self.path}"})

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.end_headers()


# ── 服务启动 ────────────────────────────────────────────────────────


def serve(
    port: int = 56202,
    host: str = "127.0.0.1",
    config_path: str = "config.json",
    keys_path: str | None = None,
    shell_cwd: str | None = None,
) -> None:
    """启动 HTTP Gateway 常驻进程。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )

    # ADR-002 §3：认证与 shell 同时上线
    global _AUTH, _GUARD, _SHELL
    _AUTH = dvauth.KeyStore(keys_path)
    _GUARD = dvauth.Guard(_AUTH, allow_anonymous_gui=keys_path is None)
    if shell_cwd:
        _SHELL.default_cwd = shell_cwd
    auth_stats = _AUTH.stats()
    if auth_stats["enabled"]:
        LOG.info("认证已启用：%d 把 key，callers=%s", auth_stats["keys"], auth_stats["callers"])
    else:
        LOG.warning("认证未配置（%s 不存在）：gui 动词兼容放行，shell 动词一律拒绝", auth_stats["path"])
        LOG.warning("  创建 key：python bin/dv-keys.py create --caller <name> --scopes gui,shell")

    # 预热 App
    app = get_app(config_path)
    LOG.info("provider 健康: %s", app.health())

    # S2-1: 线程池上限（semaphore 门控），超出返回 429
    class _ThreadedHTTPServer(socketserver.ThreadingTCPServer):
        # ThreadingMixIn：每个请求一个线程。SSE 是长连接，必须靠它；
        # TCPServer 是串行的，一条 /events 就能把整个 gateway 卡死。
        allow_reuse_address = True
        daemon_threads = True
        block_on_close = False

        def __init__(self, *args, max_workers: int = 20, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._active = threading.Semaphore(max_workers)

    socketserver.TCPServer.allow_reuse_address = True
    httpd = _ThreadedHTTPServer((host, port), DVHTTPHandler, max_workers=20)
    httpd.config_path = config_path  # type: ignore[attr-defined]

    # S1-4: SIGTERM 优雅关闭
    def _handle_sigterm(signum: int, frame: Any) -> None:  # noqa: ARG001
        LOG.info("收到停止信号，开始 drain（拒绝新请求，等待 in-flight 完成）")
        _SHUTTING_DOWN.set()
        _EVENTS.publish("gateway.draining", {"reason": f"signal {signum}"}, audience="all")
        httpd.shutdown()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    # Windows 上也处理 Ctrl+Break（测试友好）
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_sigterm)

    LOG.info("desktop-verbs HTTP Gateway 启动: http://%s:%d", host, port)
    LOG.info("  端点: POST /call  POST /chain  GET /verbs  GET /health  GET /events(SSE)")
    LOG.info("  ADR-002: key→caller、shell 动词（Job Object）、提权 helper 转发、SSE 事件流")
    LOG.info("  按 Ctrl+C 停止")

    _EVENTS.publish("gateway.ready", {"port": port, "host": host, "auth": auth_stats["enabled"]}, audience="all")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        LOG.info("收到 Ctrl+C，开始 drain")
        _SHUTTING_DOWN.set()
    finally:
        httpd.shutdown()
        LOG.info("已停止")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="desktop-verbs HTTP Gateway")
    ap.add_argument("--port", type=int, default=56202, help="监听端口（默认 56202）")
    ap.add_argument(
        "--host",
        default="127.0.0.1",
        help="监听地址（默认 127.0.0.1；需要 Session 0 直连时显式给 0.0.0.0，见 ADR-002 §6）",
    )
    ap.add_argument(
        "--config",
        default="config.json",
        help="provider 配置文件路径（默认仓库根 config.json）",
    )
    ap.add_argument(
        "--keys",
        default=str(dvauth.DEFAULT_KEYS_PATH),
        help="API key 文件路径（默认 .state/api-keys.json）",
    )
    ap.add_argument(
        "--shell-cwd",
        default=None,
        help="普通 shell 的默认工作目录（默认当前用户 home）",
    )
    args = ap.parse_args(argv)

    serve(port=args.port, host=args.host, config_path=args.config,
          keys_path=args.keys, shell_cwd=args.shell_cwd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
