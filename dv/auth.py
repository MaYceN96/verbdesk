"""gateway 认证：key → caller，key 带权限范围（ADR-002 §3）。

为什么 caller 必须由 key 推导
-----------------------------
``X-Caller`` 是自报的，谁都能填别人的名字，于是 ref 归属和写锁隔离形同虚设
（冒充他人 ref、绕开对方的锁）。这里只认 key：key 里绑了 caller 和 scopes。

范围
----
| scope            | 能做什么                         |
|------------------|----------------------------------|
| ``gui``          | 界面动词（click/snapshot/...）    |
| ``shell``        | 普通 shell（gateway 自身权限）    |
| ``shell:elevated`` | 提权 shell（转给提权 helper）    |
| ``admin``        | 全部权限含 shell:elevated（主人 2026-11-26 裁定） |

不是每个 agent 都拿 shell：``shell`` 与 ``shell:elevated`` 必须显式授予，
``shell:elevated`` 隐含 ``shell``。

无 key 文件时
--------------
兼容旧行为：gui 动词放行（caller 退回 ``X-Caller``），但**shell 动词一律拒绝**
（错误码 ``denied``，原因 ``auth_not_configured``）。shell 不允许先于认证可用。

存储
----
``.state/api-keys.json``（gitignore 已覆盖）。只存 key 的 sha256，不存明文；
明文只在创建时打印一次。轮换 = 建新 key + 撤销旧 key，见 ``bin/dv-keys.py``。
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

ROOT = Path(__file__).resolve().parent.parent

# 权限范围。按类别区分：执行类（可进 full_access 与 keys_create/rotate）vs 管理类。
EXECUTION_SCOPES: tuple[str, ...] = ("gui", "shell", "shell:elevated")
MANAGEMENT_SCOPES: tuple[str, ...] = ("admin",)
SCOPES: tuple[str, ...] = EXECUTION_SCOPES + MANAGEMENT_SCOPES

SCOPE_CATEGORIES: dict[str, str] = {
    **{s: "execution" for s in EXECUTION_SCOPES},
    **{s: "management" for s in MANAGEMENT_SCOPES},
}

SCOPE_GUI = "gui"
SCOPE_SHELL = "shell"
SCOPE_ELEVATED = "shell:elevated"
SCOPE_ADMIN = "admin"

RESERVED_CALLER_EXACT = "console"
RESERVED_CALLER_PREFIX = "console:"
MIN_CONSOLE_PASSWORD_LEN = 8


def is_reserved_caller(caller: str) -> bool:
    """保留名规则（网关表 v0.10 §4.9）：console 与 console: 前缀不允许作 key 的 caller。"""
    c = (caller or "").strip()
    return c == RESERVED_CALLER_EXACT or c.startswith(RESERVED_CALLER_PREFIX)

# gateway 级（不走 provider 路由）的 shell 动词 → 需要的范围
SHELL_VERBS: dict[str, str] = {
    "shell_run": SCOPE_SHELL,
    "shell_start": SCOPE_SHELL,
    "shell_status": SCOPE_SHELL,
    "shell_kill": SCOPE_SHELL,
    "shell_jobs": SCOPE_SHELL,
}

DEFAULT_KEYS_PATH = ROOT / ".state" / "api-keys.json"
LOCK_TIMEOUT_S = 2.0
REPLACE_RETRIES = 5
REPLACE_RETRY_INTERVAL_S = 0.1
REPLACE_MAX_DURATION_S = 1.0


class AuthError(Exception):
    """认证/授权失败。``status`` 是建议的 HTTP 状态码。"""

    def __init__(self, reason: str, message: str = "", status: int = 401) -> None:
        self.reason = reason
        self.message = message or reason
        self.status = status
        super().__init__(f"{reason}: {self.message}" if message else reason)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.reason, "message": self.message}


class KeyStoreError(Exception):
    """key 库写操作或状态不变量错误，带契约错误码与 status。"""

    def __init__(self, code: str, message: str, status: str = "not-executed") -> None:
        self.code = code
        self.message = message
        self.status = status
        super().__init__(f"{code}: {message}")


class KeyStoreBusyError(KeyStoreError):
    def __init__(self, message: str = "key 库正忙，请稍后重试") -> None:
        super().__init__("busy", message, status="not-executed")


class KeyStoreVerifyError(KeyStoreError):
    def __init__(self, message: str = "写库后回读校验失败") -> None:
        super().__init__("verify_failed", message, status="unknown")


class KeyStoreInvariantError(KeyStoreError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status="not-executed")


@dataclass(frozen=True)
class Agent:
    """认证通过后的调用方身份。caller 唯一，不可自报。"""

    caller: str
    scopes: frozenset[str] = field(default_factory=frozenset)
    key_id: str = ""
    full_access: bool = False

    def has(self, scope: str) -> bool:
        if self.full_access and SCOPE_CATEGORIES.get(scope) == "execution":
            return True
        if scope == SCOPE_SHELL and self.has(SCOPE_ELEVATED):
            return True
        return scope in self.scopes or SCOPE_ADMIN in self.scopes

    @property
    def is_admin(self) -> bool:
        return SCOPE_ADMIN in self.scopes

    def effective_scopes(self) -> list[str]:
        eff = set(self.scopes)
        if self.full_access:
            eff.update(EXECUTION_SCOPES)
        return sorted(eff)

    def to_dict(self) -> dict[str, Any]:
        return {
            "caller": self.caller,
            "scopes": sorted(self.scopes),
            "key_id": self.key_id,
            "full_access": self.full_access,
        }


def normalize_scopes(raw: Iterable[str]) -> frozenset[str]:
    out = {s.strip() for s in raw if s and str(s).strip()}
    unknown = out - set(SCOPES)
    if unknown:
        raise ValueError(f"未知权限范围 {sorted(unknown)}，可用：{list(SCOPES)}")
    if SCOPE_ELEVATED in out:
        out.add(SCOPE_SHELL)
    return frozenset(out)


def normalize_execution_scopes(raw: Iterable[str]) -> frozenset[str]:
    """仅允许已标注为执行类的权限词（keys_create / keys_rotate 使用）。"""
    out = {s.strip() for s in raw if s and str(s).strip()}
    if not out:
        raise ValueError("scopes 不能为空")
    bad = [s for s in sorted(out) if SCOPE_CATEGORIES.get(s) != "execution"]
    if bad:
        raise ValueError(
            f"不允许的权限范围 {bad}（仅允许执行类：{list(EXECUTION_SCOPES)}）"
        )
    if SCOPE_ELEVATED in out:
        out.add(SCOPE_SHELL)
    return frozenset(out)


def sort_execution_scopes(scopes: Iterable[str]) -> list[str]:
    """按 EXECUTION_SCOPES 注册表顺序排序；可写集合以外的词排在固定顺序之后、保留原顺序（B1 / S-j）。"""
    items = [str(s).strip() for s in scopes if str(s).strip()]
    order = {s: idx for idx, s in enumerate(EXECUTION_SCOPES)}
    in_order = [s for s in EXECUTION_SCOPES if s in items]
    extra = [s for s in items if s not in order]
    return in_order + extra


def parse_execution_scopes_strict(raw: Any) -> list[str]:
    """严格校验执行类 scopes 列表（用于 keys_set_scopes）：非空、无重复词（S-m）、仅 EXECUTION_SCOPES（R1）。"""
    if not isinstance(raw, list):
        raise ValueError("scopes 必须是字符串数组")
    items = [str(s).strip() for s in raw]
    if not items or any(not s for s in items):
        raise ValueError("scopes 不能为空（停用 key 请走 keys_revoke）")
    if len(items) != len(set(items)):
        raise ValueError("scopes 不能包含重复词（S-m）")
    bad = [s for s in items if SCOPE_CATEGORIES.get(s) != "execution"]
    if bad:
        raise ValueError(f"不允许的权限范围 {bad}（仅允许执行类：{list(EXECUTION_SCOPES)}）")
    return sort_execution_scopes(items)


def scope_for_verb(verb: str) -> str:
    """动词 → 所需范围。shell 动词按表；其余都是 gui。"""
    return SHELL_VERBS.get(verb, SCOPE_GUI)


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_key() -> str:
    """新 key 明文形如 ``dv_<40 字符>``。只在创建时出现一次。"""
    return "dv_" + secrets.token_urlsafe(30)


# ── 共享写库独占锁（H4，2 秒超时）──────────────────────────────────────


_LOCK_LOCAL = threading.local()


@contextlib.contextmanager
def acquire_key_lock(
    keys_path: Path,
    timeout_s: float = LOCK_TIMEOUT_S,
) -> Iterator[None]:
    """在 key 库同目录对 ``api-keys.lock`` 取 OS 独占锁，最多等 2 秒（同线程可重入）。"""
    lock_path = keys_path.with_name("api-keys.lock")
    key = str(lock_path.resolve())
    depths: dict[str, int] = getattr(_LOCK_LOCAL, "depths", None)  # type: ignore[assignment]
    if depths is None:
        depths = {}
        _LOCK_LOCAL.depths = depths
    if depths.get(key, 0) > 0:
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout_s
    acquired = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise KeyStoreBusyError(
                        f"key 库写锁（{lock_path.name}）等待满 {timeout_s:g}s 仍被占用"
                    )
                time.sleep(0.025)
        depths[key] = 1
        try:
            yield
        finally:
            depths.pop(key, None)
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


# ── key 存储 ────────────────────────────────────────────────────────────


class KeyStore:
    """``api-keys.json`` 的读写与校验。

    - 校验走 dict 查 hash，O(1)；不做逐条明文比较。
    - ``reload()`` 支持运行中轮换（每分钟或收到 SIGHUP 时重读，见 entry/http.py）。
    - 写操作在 ``api-keys.lock`` 独占锁内整包读改写（保留未知顶层字段），
      写满临时文件 + fsync + 原子替换（最多 5 次×100ms 重试）+ 回读校验。
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_KEYS_PATH
        # RLock：同进程内 create/revoke 持锁时会调 reload，同一线程重入
        self._lock = threading.RLock()
        self._by_hash: dict[str, Agent] = {}
        self._entries: list[dict[str, Any]] = []
        self._managers: list[str] = []
        self._payload: dict[str, Any] = {"version": 1, "updated": "", "keys": [], "managers": []}
        self._mtime = 0.0
        self.enabled = False
        self.enforced = path is not None or self.path.exists()
        self.load_error: str | None = None
        # 测试注入钩子：默认用真实 os.replace
        self._replace_fn: Callable[[Path, Path], None] = lambda src, dst: os.replace(src, dst)
        self.reload()

    # ---- 磁盘 ----
    def _read_payload(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "updated": "", "keys": [], "managers": []}
        with self.path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):  # 容忍裸数组
            return {"version": 1, "updated": "", "keys": data, "managers": []}
        if not isinstance(data, dict):
            raise ValueError("api-keys.json 顶层必须是对象或数组")
        out = dict(data)
        out.setdefault("version", 1)
        out["keys"] = list(out.get("keys") or [])
        if "managers" in out and isinstance(out["managers"], list):
            out["managers"] = [str(m).strip() for m in out["managers"] if str(m).strip()]
        else:
            out.setdefault("managers", [])
        return out

    def _read_file(self) -> list[dict[str, Any]]:
        return list(self._read_payload().get("keys", []))

    def reload(self) -> bool:
        """重读文件（按 mtime 跳过）。文件缺失 = 认证未配置。"""
        try:
            mtime = self.path.stat().st_mtime if self.path.exists() else 0.0
        except OSError:
            mtime = 0.0
        with self._lock:
            if mtime == self._mtime and self._entries:
                return False
            self.enforced = self.enforced or self.path.exists()
            try:
                payload = self._read_payload()
                entries = list(payload.get("keys", []))
                managers = [str(m).strip() for m in payload.get("managers", []) if str(m).strip()]
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                self.load_error = str(exc)
                self._by_hash = {}
                self.enabled = self.enforced
                return False
            by_hash: dict[str, Agent] = {}
            for entry in entries:
                if entry.get("revoked"):
                    continue
                digest = entry.get("hash") or ""
                caller = entry.get("caller") or ""
                if not digest or not caller:
                    continue
                try:
                    scopes = normalize_scopes(entry.get("scopes", [SCOPE_GUI]))
                except ValueError:
                    scopes = frozenset({SCOPE_GUI})
                by_hash[digest] = Agent(
                    caller=caller,
                    scopes=scopes,
                    key_id=entry.get("id", ""),
                    full_access=bool(entry.get("full_access", False)),
                )
            self._payload = payload
            self._entries = entries
            self._managers = managers
            self._by_hash = by_hash
            self._mtime = mtime
            self.enabled = self.enforced or bool(by_hash)
            self.load_error = None
            return True

    def maybe_reload(self, every_s: float = 60.0) -> None:
        """运维便利：不用重启 gateway 就能生效新 key。"""
        try:
            mtime = self.path.stat().st_mtime if self.path.exists() else 0.0
        except OSError:
            mtime = 0.0
        if mtime != self._mtime:
            self.reload()

    # ---- 校验与查询 ----
    def authenticate(self, api_key: str | None) -> Agent | None:
        if not api_key:
            return None
        digest = _hash_key(api_key.strip())
        with self._lock:
            return self._by_hash.get(digest)

    def managers(self) -> list[str]:
        with self._lock:
            return list(self._managers)

    def is_manager(self, caller: str) -> bool:
        c = (caller or "").strip()
        if not c:
            return False
        with self._lock:
            return c in self._managers

    @staticmethod
    def active_keys_for(caller: str, entries: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """返回指定 caller 名下所有未吊销（revoked=False）的 key，按 (created, 数组下标) 升序（E1）。"""
        if entries is None:
            return []
        matched = [
            (idx, e)
            for idx, e in enumerate(entries)
            if e.get("caller") == caller and not e.get("revoked")
        ]
        matched.sort(key=lambda pair: (str(pair[1].get("created") or ""), pair[0]))
        return [pair[1] for pair in matched]

    def get_active_keys(self, caller: str) -> list[dict[str, Any]]:
        with self._lock:
            return self.active_keys_for(caller, self._entries)

    @staticmethod
    def find_by_id(key_id: str, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        for e in entries:
            if e.get("id") == key_id:
                return e
        return None

    def key_by_id(self, key_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self.find_by_id(key_id, self._entries)
            return dict(found) if found else None

    @classmethod
    def check_caller_invariant(
        cls,
        caller: str,
        *,
        op: str,
        entries: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """检查一人一钥与 pending 推导前提（S-n / F3 / S9）。"""
        active = cls.active_keys_for(caller, entries)
        if len(active) >= 3:
            raise KeyStoreInvariantError(
                "internal_error",
                f"caller {caller!r} 存在 {len(active)} 把活 key，状态与一人一钥不变量矛盾",
            )
        if op == "create":
            if len(active) == 1:
                raise KeyStoreInvariantError(
                    "invalid_args",
                    f"caller {caller!r} 已有活 key ({active[0].get('id')})，请改用 keys_rotate 或先 keys_revoke",
                )
            if len(active) == 2:
                raise KeyStoreInvariantError(
                    "invalid_args",
                    f"caller {caller!r} 存在未撤净的旧 key ({active[0].get('id')})，请先用 keys_revoke 指定 key_id 补撤",
                )
        elif op == "rotate":
            if len(active) == 0:
                raise KeyStoreInvariantError(
                    "invalid_args",
                    f"caller {caller!r} 没有活 key，请改用 keys_create",
                )
            if len(active) == 2:
                raise KeyStoreInvariantError(
                    "invalid_args",
                    f"caller {caller!r} 存在未撤净的旧 key ({active[0].get('id')})，请先用 keys_revoke 指定 key_id 补撤",
                )
        return active

    def agents(self) -> list[dict[str, Any]]:
        """脱敏视图：不含 hash，带推导状态与 full_access。"""
        with self._lock:
            active_by_caller: dict[str, list[dict[str, Any]]] = {}
            for idx, e in enumerate(self._entries):
                if not e.get("revoked") and e.get("caller"):
                    active_by_caller.setdefault(str(e["caller"]), []).append((idx, e))  # type: ignore[arg-type]
            pending_ids: set[str] = set()
            for c_items in active_by_caller.values():
                if len(c_items) == 2:
                    c_items.sort(key=lambda pair: (str(pair[1].get("created") or ""), pair[0]))  # type: ignore[index]
                    pending_ids.add(str(c_items[0][1].get("id") or ""))  # type: ignore[index]

            out: list[dict[str, Any]] = []
            for e in self._entries:
                kid = str(e.get("id") or "")
                revoked = bool(e.get("revoked"))
                derived_status = "revoked" if revoked else ("pending_revoke" if kid in pending_ids else "active")
                out.append(
                    {
                        "id": kid,
                        "caller": e.get("caller", ""),
                        "scopes": sorted(e.get("scopes", [])),
                        "created": e.get("created", ""),
                        "note": e.get("note", ""),
                        "revoked": revoked,
                        "full_access": bool(e.get("full_access", False)),
                        "derived_status": derived_status,
                    }
                )
            return out

    def stats(self) -> dict[str, Any]:
        with self._lock:
            active = [e for e in self._entries if not e.get("revoked")]
            return {
                "enabled": self.enabled,
                "path": str(self.path),
                "keys": len(active),
                "callers": sorted({e.get("caller", "") for e in active if e.get("caller")}),
                "managers": list(self._managers),
                "load_error": self.load_error,
            }

    # ---- 写（全部在独占锁内整包读改写 + 写满 + fsync + B4 重试 + 回读校验）----
    def _write_payload_locked(
        self,
        payload: dict[str, Any],
        verify_fn: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out = dict(payload)
        out["version"] = out.get("version", 1)
        out["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        data_bytes = json.dumps(out, ensure_ascii=False, indent=2).encode("utf-8")

        tmp = self.path.with_suffix(".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            view = memoryview(data_bytes)
            written = 0
            while written < len(data_bytes):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to temp key store")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)

        # B4：Windows 上目标文件被读方开着时 os.replace 可能报拒绝访问，最多重试 5 次、间隔 100ms、总时长 <= 1s
        t_start = time.monotonic()
        replaced = False
        last_exc: OSError | None = None
        for attempt in range(REPLACE_RETRIES + 1):
            try:
                self._replace_fn(tmp, self.path)
                replaced = True
                break
            except OSError as exc:
                last_exc = exc
                if attempt >= REPLACE_RETRIES or (time.monotonic() - t_start + REPLACE_RETRY_INTERVAL_S) > REPLACE_MAX_DURATION_S:
                    break
                time.sleep(REPLACE_RETRY_INTERVAL_S)

        if not replaced:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise KeyStoreBusyError(
                f"key 库文件正被读方占用，原子替换重试 {REPLACE_RETRIES} 次仍失败: {last_exc}"
            )

        try:  # Windows 上尽力收紧 ACL（失败不致命，目录本身在受保护路径下）
            os.chmod(self.path, 0o600)
        except OSError:
            pass

        # 写后回读校验
        try:
            disk_payload = self._read_payload()
        except Exception as exc:  # noqa: BLE001
            raise KeyStoreVerifyError(f"写库后回读解析失败: {exc}") from exc
        if verify_fn is not None and not verify_fn(disk_payload):
            raise KeyStoreVerifyError("写库后回读内容与预期不一致")

        self._mtime = 0.0
        self.reload()

    def _flush(self, entries: list[dict[str, Any]]) -> None:
        payload = dict(self._payload)
        payload["keys"] = entries
        self._write_payload_locked(payload)

    def create(
        self,
        caller: str,
        scopes: Iterable[str] = (SCOPE_GUI,),
        note: str = "",
        *,
        full_access: bool = False,
        execution_only: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        """创建 key，返回 (明文 key, 脱敏条目视图)。明文不落盘。"""
        caller = (caller or "").strip()
        if not caller:
            raise ValueError("caller 不能为空")
        if is_reserved_caller(caller):
            raise ValueError(f"caller {caller!r} 为保留名（console / console:* 不允许用作 key 的 caller）")
        scope_set = normalize_execution_scopes(scopes) if execution_only else normalize_scopes(scopes)
        key = generate_key()
        entry = {
            "id": "k_" + secrets.token_hex(4),
            "caller": caller,
            "scopes": sorted(scope_set),
            "hash": _hash_key(key),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "note": note,
            "revoked": False,
            "full_access": bool(full_access),
        }
        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                entries = list(payload.get("keys", []))
                self.check_caller_invariant(caller, op="create", entries=entries)
                entries.append(entry)
                payload["keys"] = entries

                def _verify(disk: dict[str, Any]) -> bool:
                    rec = self.find_by_id(entry["id"], list(disk.get("keys", [])))
                    return bool(
                        rec
                        and rec.get("caller") == caller
                        and rec.get("hash") == entry["hash"]
                        and not rec.get("revoked")
                        and bool(rec.get("full_access", False)) == bool(full_access)
                    )

                self._write_payload_locked(payload, verify_fn=_verify)
        return key, {
            "id": entry["id"],
            "caller": entry["caller"],
            "scopes": entry["scopes"],
            "created": entry["created"],
            "note": entry["note"],
            "full_access": entry["full_access"],
        }

    def revoke(self, key_id: str = "", caller: str = "") -> int:
        """按 id 或 caller 撤销。返回撤销条数。"""
        key_id = (key_id or "").strip()
        caller = (caller or "").strip()
        if not key_id and not caller:
            raise ValueError("必须给 key_id 或 caller")
        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                entries = list(payload.get("keys", []))
                # G1 一致性检查
                if key_id and caller:
                    rec = self.find_by_id(key_id, entries)
                    if rec is not None and rec.get("caller") != caller:
                        raise KeyStoreInvariantError(
                            "invalid_args",
                            f"key_id={key_id} 的主人是 {rec.get('caller')!r}，与 target_caller={caller!r} 不一致",
                        )
                # S-n 护栏：涉及的 caller 若有 3 把及以上 active，拒绝写操作
                target_callers: set[str] = set()
                if caller:
                    target_callers.add(caller)
                if key_id:
                    rec = self.find_by_id(key_id, entries)
                    if rec and rec.get("caller"):
                        target_callers.add(str(rec["caller"]))
                for tc in target_callers:
                    self.check_caller_invariant(tc, op="revoke", entries=entries)

                revoked_ids: list[str] = []
                for e in entries:
                    if e.get("revoked"):
                        continue
                    if key_id and caller:
                        match = e.get("id") == key_id and e.get("caller") == caller
                    elif key_id:
                        match = e.get("id") == key_id
                    else:
                        match = e.get("caller") == caller
                    if match:
                        e["revoked"] = True
                        revoked_ids.append(str(e.get("id") or ""))
                if revoked_ids:
                    payload["keys"] = entries

                    def _verify(disk: dict[str, Any]) -> bool:
                        d_entries = list(disk.get("keys", []))
                        return all(
                            bool((self.find_by_id(rid, d_entries) or {}).get("revoked"))
                            for rid in revoked_ids
                        )

                    self._write_payload_locked(payload, verify_fn=_verify)
                return len(revoked_ids)

    def rotate(
        self,
        caller: str,
        scopes: Iterable[str] = (SCOPE_GUI,),
        note: str = "rotated",
        *,
        execution_only: bool = False,
        inject_revoke_fail: bool = False,
    ) -> dict[str, Any]:
        """轮换：先建新 key（继承满权标记），再撤旧 key；撤旧失败不回滚（R-016）。"""
        caller = (caller or "").strip()
        if not caller:
            raise ValueError("caller 不能为空")
        if is_reserved_caller(caller):
            raise ValueError(f"caller {caller!r} 为保留名（console / console:* 不允许用作 key 的 caller）")
        scope_set = normalize_execution_scopes(scopes) if execution_only else normalize_scopes(scopes)
        new_key = generate_key()
        new_entry_base = {
            "id": "k_" + secrets.token_hex(4),
            "caller": caller,
            "scopes": sorted(scope_set),
            "hash": _hash_key(new_key),
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "note": note,
            "revoked": False,
        }
        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                entries = list(payload.get("keys", []))
                active = self.check_caller_invariant(caller, op="rotate", entries=entries)
                old_entry = active[0]
                old_id = str(old_entry.get("id") or "")
                carried = bool(old_entry.get("full_access", False))
                new_entry = {**new_entry_base, "full_access": carried}
                entries.append(new_entry)
                payload["keys"] = entries

                def _verify_new(disk: dict[str, Any]) -> bool:
                    rec = self.find_by_id(new_entry["id"], list(disk.get("keys", [])))
                    return bool(
                        rec
                        and rec.get("caller") == caller
                        and rec.get("hash") == new_entry["hash"]
                        and not rec.get("revoked")
                        and bool(rec.get("full_access", False)) == carried
                    )

                self._write_payload_locked(payload, verify_fn=_verify_new)

                # 第二步：撤旧（若失败不回滚新 key，按 R-016 返回半完成）
                revoked_old = 0
                revoked_ids: list[str] = []
                pending_ids: list[str] = [old_id]
                revoke_error: str | None = None
                try:
                    if inject_revoke_fail:
                        raise KeyStoreBusyError("injected revoke failure")
                    payload2 = self._read_payload()
                    entries2 = list(payload2.get("keys", []))
                    for e in entries2:
                        if e.get("id") == old_id and not e.get("revoked"):
                            e["revoked"] = True
                            revoked_old += 1
                            revoked_ids.append(old_id)
                    payload2["keys"] = entries2

                    def _verify_rev(disk: dict[str, Any]) -> bool:
                        rec = self.find_by_id(old_id, list(disk.get("keys", [])))
                        return bool(rec and rec.get("revoked"))

                    self._write_payload_locked(payload2, verify_fn=_verify_rev)
                    pending_ids = []
                except KeyStoreError as exc:
                    revoke_error = exc.message

                return {
                    "key": new_key,
                    "entry": {
                        "id": new_entry["id"],
                        "caller": new_entry["caller"],
                        "scopes": new_entry["scopes"],
                        "created": new_entry["created"],
                        "note": new_entry["note"],
                        "full_access": carried,
                    },
                    "revoked_old": revoked_old,
                    "revoked_key_ids": revoked_ids,
                    "pending_key_ids": pending_ids,
                    "full_access_carried": carried,
                    "revoke_error": revoke_error,
                }

    def set_manager(self, caller: str, enabled: bool) -> list[str]:
        """受保护上下文（CLI/UI+broker）维护顶层 managers 名册。"""
        caller = (caller or "").strip()
        if not caller:
            raise ValueError("caller 不能为空")
        if is_reserved_caller(caller):
            raise ValueError(f"caller {caller!r} 为保留名（console / console:* 不允许用作 key 的 caller）")
        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                mgrs = [str(m).strip() for m in payload.get("managers", []) if str(m).strip()]
                if enabled and caller not in mgrs:
                    mgrs.append(caller)
                elif not enabled and caller in mgrs:
                    mgrs = [m for m in mgrs if m != caller]
                payload["managers"] = mgrs

                def _verify(disk: dict[str, Any]) -> bool:
                    return list(disk.get("managers", [])) == mgrs

                self._write_payload_locked(payload, verify_fn=_verify)
                return list(mgrs)

    def set_full_access(self, key_id: str, enabled: bool) -> dict[str, Any]:
        """受保护上下文（CLI/UI+broker）设置/撤销某把活 key 的 full_access 标记。"""
        key_id = (key_id or "").strip()
        if not key_id:
            raise ValueError("key_id 不能为空")
        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                entries = list(payload.get("keys", []))
                rec = self.find_by_id(key_id, entries)
                if rec is None or rec.get("revoked"):
                    raise KeyStoreInvariantError("invalid_args", f"活 key {key_id!r} 不存在或已撤销")
                rec["full_access"] = bool(enabled)
                payload["keys"] = entries

                def _verify(disk: dict[str, Any]) -> bool:
                    d_rec = self.find_by_id(key_id, list(disk.get("keys", [])))
                    return bool(d_rec and bool(d_rec.get("full_access", False)) == bool(enabled))

                self._write_payload_locked(payload, verify_fn=_verify)
                return dict(rec)

    def set_scopes(
        self,
        key_id: str,
        scopes: Iterable[str],
        *,
        expected_scopes: Iterable[str] | None = None,
    ) -> tuple[list[str], list[str], dict[str, Any]]:
        """在位修改一把活 key 的 scopes（R1~R5 / S-i / S-j / B1）。返回 (scopes_before, scopes_after, updated_record)。"""
        key_id = (key_id or "").strip()
        if not key_id:
            raise ValueError("key_id 不能为空")
        new_scopes = parse_execution_scopes_strict(list(scopes))
        exp_set = None if expected_scopes is None else {str(s).strip() for s in expected_scopes}

        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                entries = list(payload.get("keys", []))
                rec = self.find_by_id(key_id, entries)
                if rec is None:
                    raise KeyStoreInvariantError("invalid_args", f"未找到 key_id={key_id!r}")
                if rec.get("revoked"):
                    raise KeyStoreInvariantError("invalid_args", f"key_id={key_id!r} 已吊销，不可修改 scopes")
                caller = str(rec.get("caller") or "")
                if len(self.active_keys_for(caller, entries)) >= 3:
                    raise KeyStoreInvariantError(
                        "internal_error",
                        f"caller {caller!r} 存在多于两把活 key，状态与一人一钥不变量矛盾",
                    )
                raw_before = [str(s).strip() for s in (rec.get("scopes") or []) if str(s).strip()]
                if exp_set is not None and set(raw_before) != exp_set:
                    raise KeyStoreInvariantError(
                        "stale_ref",
                        f"key_id={key_id!r} 的 scopes 已变化，请重新读取后再发起",
                    )
                if set(raw_before) == set(new_scopes):
                    raise KeyStoreInvariantError("invalid_args", "新旧 scopes 相同，无需修改")

                scopes_before = sort_execution_scopes(raw_before)
                rec["scopes"] = list(new_scopes)
                payload["keys"] = entries

                def _verify(disk: dict[str, Any]) -> bool:
                    d_rec = self.find_by_id(key_id, list(disk.get("keys", [])))
                    return bool(
                        d_rec
                        and not d_rec.get("revoked")
                        and set(d_rec.get("scopes") or []) == set(new_scopes)
                    )

                self._write_payload_locked(payload, verify_fn=_verify)
                return scopes_before, list(new_scopes), dict(rec)

    # ---- 主人控制台密码（S8：仅存加盐 scrypt 哈希于受保护的 api-keys.json 顶层字段 console_password）----

    @staticmethod
    def _hash_console_password(password: str, salt: bytes | None = None) -> dict[str, Any]:
        # scrypt 参数：n=16384, r=8, p=1, dklen=32（受保护库内单用户口令哈希，兼顾抗暴力与登录响应速度）
        salt_b = salt if salt is not None else secrets.token_bytes(16)
        n, r, p, dklen = 16384, 8, 1, 32
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt_b, n=n, r=r, p=p, dklen=dklen)
        return {
            "algo": "scrypt",
            "n": n,
            "r": r,
            "p": p,
            "salt": salt_b.hex(),
            "hash": digest.hex(),
        }

    def set_console_password(self, password: str) -> None:
        """受保护上下文设置/修改主人控制台登录密码；明文不落盘、不进日志。"""
        if not password or len(password) < MIN_CONSOLE_PASSWORD_LEN:
            raise ValueError(f"控制台密码长度至少 {MIN_CONSOLE_PASSWORD_LEN} 位")
        record = self._hash_console_password(password)
        with acquire_key_lock(self.path):
            with self._lock:
                payload = self._read_payload()
                payload["console_password"] = record

                def _verify(disk: dict[str, Any]) -> bool:
                    cp = disk.get("console_password")
                    return isinstance(cp, dict) and cp.get("hash") == record["hash"] and cp.get("salt") == record["salt"]

                self._write_payload_locked(payload, verify_fn=_verify)

    def console_password_salt(self) -> str | None:
        """返回当前控制台密码的 salt（先 maybe_reload）；未设置时返回 None。"""
        self.maybe_reload()
        with self._lock:
            cp = self._payload.get("console_password")
            if not isinstance(cp, dict):
                return None
            salt = cp.get("salt")
            return str(salt) if salt else None

    def has_console_password(self) -> bool:
        self.maybe_reload()
        with self._lock:
            cp = self._payload.get("console_password")
            return isinstance(cp, dict) and bool(cp.get("hash")) and bool(cp.get("salt"))

    def verify_console_password(self, password: str) -> bool:
        """校验控制台密码（常量时间比较）；未设置密码时一律返回 False。"""
        if not password:
            return False
        self.maybe_reload()
        with self._lock:
            cp = self._payload.get("console_password")
            if not isinstance(cp, dict) or cp.get("algo") != "scrypt":
                return False
            try:
                salt_b = bytes.fromhex(str(cp.get("salt") or ""))
                expected = bytes.fromhex(str(cp.get("hash") or ""))
                n = int(cp.get("n") or 16384)
                r = int(cp.get("r") or 8)
                p = int(cp.get("p") or 1)
                dklen = len(expected) or 32
            except (TypeError, ValueError):
                return False
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt_b, n=n, r=r, p=p, dklen=dklen)
        return hmac.compare_digest(actual, expected)


# ── 请求级鉴权 ──────────────────────────────────────────────────────────


class Guard:
    """把一个 HTTP 请求变成 ``(Agent, caller)`` 或抛出 ``AuthError``。"""

    def __init__(self, store: KeyStore, allow_anonymous_gui: bool = True) -> None:
        self.store = store
        self.allow_anonymous_gui = allow_anonymous_gui

    def identify(self, api_key: str | None, claimed_caller: str | None) -> Agent:
        """认证。key 文件为空时退化为匿名 gui 身份（shell 仍会被 require 拒掉）。"""
        self.store.maybe_reload()
        if not self.store.enabled:
            if not api_key and self.allow_anonymous_gui:
                caller = (claimed_caller or "anonymous").strip() or "anonymous"
                return Agent(caller=caller, scopes=frozenset({SCOPE_GUI}), key_id="")
            if api_key:
                raise AuthError("invalid_key", "key 未配置/不匹配", 401)
            raise AuthError("auth_not_configured", "gateway 未配置 key（bin/dv-keys.py create）", 401)
        if not api_key:
            raise AuthError("missing_key", "缺少 X-API-Key", 401)
        agent = self.store.authenticate(api_key)
        if agent is None:
            raise AuthError("invalid_key", "key 无效或已撤销", 401)
        return agent

    def require(self, agent: Agent, scope: str) -> None:
        if self.store.enabled or scope != SCOPE_GUI:
            if not agent.has(scope):
                raise AuthError(
                    "scope_denied",
                    f"key 缺少范围 {scope}（当前 {sorted(agent.scopes)}）",
                    403,
                )
