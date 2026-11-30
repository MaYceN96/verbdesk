"""App：对外唯一入口。把动词翻译成 provider 调用，并保证契约。

一次 ``call`` 的完整流程（顺序即契约，别改）：

    registry 查动词
      → 中间件 before（redact / approve）
        → 路由选 provider
          → 解析 ref（anchor → provider 句柄）
            → provider.call
              → 失败则映射错误码；可重试的码刷新快照后重试一次
                → 成功则注册本次快照的 anchor
                  → 动作类动词做一次校验，写 verified
                    → 组装回执
                      → 中间件 after（record）
"""
from __future__ import annotations

import json
import copy
import hashlib
import time
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .errors import ERROR_CODES, RETRYABLE, VerbError, map_upstream
from .middleware import CallContext, Middleware, RecordMiddleware, RetryPolicy, build_default_chain
from .provider import Provider, ProviderResult
from .receipt import ReceiptBuilder, error_receipt
from .ref import AnchorStore, ResolvedRef
from .registry import Registry, load_registry
from .router import Router
from .scheduler import DESKTOP_QUEUE, INDEPENDENT_VERBS

ROOT = Path(__file__).resolve().parent.parent

# 需要在动作后做一次校验的动词（校验不成立就 verified=false）
ACT_VERBS: frozenset[str] = frozenset(
    {
        "click", "click_at", "double_click", "right_click", "hover", "set_value", "type",
        "press", "key_down", "key_up", "clear", "toggle", "check", "uncheck", "expand",
        "collapse", "select", "scroll", "scroll_to", "drag", "focus_window", "move_window",
        "resize_window", "minimize", "maximize", "restore", "clipboard_set", "clipboard_clear",
        "page_click", "page_click_at", "page_type", "page_select", "page_upload", "page_pointer",
        "page_navigate", "page_dialog", "batch",
    }
)

# ── 本批（v0.5）44 个动词的 checks 分类 ──────────────────────────────────
READBACK_VERBS: frozenset[str] = frozenset(
    {
        "set_value", "type", "clear", "toggle", "check", "uncheck", "select",
        "focus_window", "clipboard_set", "clipboard_clear",
        "minimize", "maximize", "restore", "move_window", "resize_window",
        "expand", "collapse",
        "page_type", "page_select", "page_upload", "page_navigate",
    }
)
SNAPSHOT_DIFF_VERBS: frozenset[str] = frozenset({"drag"})
PRESENCE_VERBS: frozenset[str] = frozenset(
    {
        "close_app", "dismiss_notification", "dismiss_all_notifications",
        "page_prepare", "launch_app", "open_system_surface", "scroll", "scroll_to",
    }
)
NO_CHECK_VERBS: frozenset[str] = frozenset(
    {
        "click", "click_at", "double_click", "page_click", "page_click_at",
        "press", "key_down", "key_up", "hover",
    }
)
ACTION_SPLIT_VERBS: frozenset[str] = frozenset({"right_click", "notification_action", "page_pointer"})

# 不走 provider 路由、由适配层自己在本地实现的动词（read_text = 截图 + OCR）
LOCAL_VERBS: frozenset[str] = frozenset({"read_text", "paste_text"})

# 文档曾经写过、实现从来没接受的参数：一律当场拒，附正确写法。
# 从前它们悄悄流进 ref 解析，报成不相干的 stale_ref。
DEAD_PARAMS: dict[str, str] = {
    "binding": (
        "没有 binding 这个概念。页面链是：page_prepare(pid, window_id, strategy)"
        " → page_state(pid, window_id) 拿 tabs[].tab_id/target_id"
        " → 之后每个 page_* 传 target_id + tab_id"
    ),
    "focus": (
        "page_type 没有 focus 模式，必须给 ref；要用焦点输入就走 read 层："
        "click_at 落焦 + paste_text（剪贴板 + 物理 ctrl+v）"
    ),
    "gesture": "page_pointer 用 action（hover/right_click/double_click/wheel/drag）+ x/y/to_x/to_y/delta_x/delta_y",
    "option": "page_select 用 value 或 label，没有 option",
}

# 会产生新元素的动词（需要注册 anchor）
ELEMENT_VERBS: frozenset[str] = frozenset({"snapshot", "find", "query"})

# 只回**部分**元素的动词：注册时必须追加（merge），不能覆盖 snapshot 注册的锚。
# 否则「snapshot → set_value 成功 → find 查一下 → 原 ref」会报 stale_ref。
PARTIAL_ELEMENT_VERBS: frozenset[str] = ELEMENT_VERBS - {"snapshot"}

# 无 ref 时改走别的 provider：ad 的 type 上游强制 `<REF>`（`type <REF> [TEXT]`），
# 没给 ref 根本拼不出 argv。cua 的 type_text 有 pid/desktop 级路径（向目标进程的焦点控件
# PostMessage，不抢焦点），所以无 ref 的 type 点名 cua。
# 注意：ref 还分 provider（句柄不同），有 ref 时仍留在 ad，别跨 provider 乱用锚。
REF_OPTIONAL_PREFER: dict[str, tuple[str, ...]] = {"type": ("cua",)}

# 会改桌面状态的动词：入口侧必须串行（ad daemon 是单例，两个 agent 同时点会互踩）
WRITE_VERBS: frozenset[str] = ACT_VERBS | frozenset(
    {"launch_app", "close_app", "session_start", "session_end"}
)

# 窗口几何类：动作回执自己就能判定真假（读 list_windows 比对），不依赖 verify_state
FRAME_VERBS: frozenset[str] = frozenset(
    {"move_window", "resize_window", "minimize", "maximize", "restore"}
)


class App:
    def __init__(
        self,
        registry: Registry | None = None,
        providers: dict[str, Provider] | None = None,
        order: list[str] | None = None,
        store: AnchorStore | None = None,
        middleware: list[Middleware] | None = None,
        retry: RetryPolicy | None = None,
    ) -> None:
        self.registry = registry or load_registry()
        self.providers: dict[str, Provider] = providers or {}
        self.router = Router(self.registry, self.providers, order)
        self.store = store or AnchorStore()
        if middleware is None:
            middleware, self.recorder = build_default_chain()
        else:
            self.recorder = next((m for m in middleware if isinstance(m, RecordMiddleware)), RecordMiddleware())
        self.middleware = middleware
        self.retry = retry or RetryPolicy()
        # (provider, app) -> window_id：launch_app 之后自动记住，避免多窗口 AMBIGUOUS
        self._write_lock = DESKTOP_QUEUE
        self._caller_lock = threading.Lock()
        self._callers: dict[str, App] = {}
        self._caller_tag = ""
        self._caller_active: dict[str, int] = {}
        self._caller_used: dict[str, float] = {}
        self.caller_idle_seconds = 1800.0
        self._window_cache: dict[tuple[str, str], str] = {}
        self._launched_windows: dict[tuple[str, str], dict[str, Any]] = {}
        self._pid_cache: dict[tuple[str, str], int] = {}
        self._provider_generations: dict[tuple[str, str], int] = {}

    # ------------------------------------------------------------------ 构造
    @classmethod
    def from_config(cls, path: str | Path) -> "App":
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        providers: dict[str, Provider] = {}
        pcfg = cfg.get("providers", {})

        if pcfg.get("ad", {}).get("enabled", True):
            from .providers.ad import AgentDesktopProvider

            ad = pcfg["ad"]
            providers["ad"] = AgentDesktopProvider(
                exe=_resolve(ad["exe"]),
                registry=load_registry(),
                timeout_s=ad.get("timeout_s", 60),
                headed=bool(ad.get("headed", False)),
            )
        if pcfg.get("cua", {}).get("enabled", True):
            from .providers.cua import CuaDriverProvider

            cu = pcfg["cua"]
            providers["cua"] = CuaDriverProvider(
                exe=_resolve(cu["exe"]),
                registry=load_registry(),
                socket=cu.get("socket"),
                timeout_s=cu.get("timeout_s", 90),
            )

        approver = None
        if cfg.get("safety", {}).get("deny_act_verbs"):
            approver = lambda verb, args: False  # noqa: E731 - 显式拒绝一切动作
        chain, _ = build_default_chain(approver=approver)

        retry_cfg = cfg.get("retry", {})
        return cls(
            providers=providers,
            order=cfg.get("routing", {}).get("order"),
            middleware=chain,
            retry=RetryPolicy(
                max_attempts=retry_cfg.get("max_attempts", 2),
                on=set(retry_cfg.get("on") or RetryPolicy().on),
            ),
        )

    # ------------------------------------------------------------------ 对外
    def call(self, verb: str, **args: Any) -> dict[str, Any]:
        """执行一个动词，永远返回回执 dict（失败也走同一结构）。"""
        caller = args.pop('caller', None)
        if caller is not None:
            caller = str(caller)
            try:
                with self._caller_lock:
                    self._caller_active[caller] = self._caller_active.get(caller, 0) + 1
                return self.for_caller(caller).call(verb, **args)
            except VerbError as exc:
                return error_receipt(verb, None, exc.to_dict(), 0)
            finally:
                with self._caller_lock:
                    self._caller_active[caller] -= 1
                    self._caller_used[caller] = time.monotonic()
        if self._caller_tag:
            session = str(args.get('session') or 'main')
            args['session'] = self._caller_tag + '-' + hashlib.sha256(session.encode()).hexdigest()[:16]
            if verb in {'session_start', 'session_end'}:
                return error_receipt(verb, None, VerbError('denied',
                    'shared service owns provider lifecycle; caller session lifecycle is not exposed').to_dict(), 0)
            if args.get('session_id'):
                return error_receipt(verb, None, VerbError('invalid_args',
                    'use caller-local session, not upstream session_id').to_dict(), 0)
        ctx = CallContext(verb=verb, args=dict(args))
        queue_timeout = ctx.args.pop('_queue_timeout_s', self._write_lock.wait_seconds)
        cancel = ctx.args.pop('_cancel', None)
        on_running = ctx.args.pop('_on_running', None)
        try:
            for mw in self.middleware:
                mw.before(ctx)
            if verb not in INDEPENDENT_VERBS:
                # 写串行、读并行：同一桌面只有一个，动作之间不能交错
                if not self._write_lock.acquire(timeout=float(queue_timeout), cancel=cancel):
                    raise VerbError('timeout', 'desktop queue wait timed out')
                try:
                    if on_running and on_running() is False:
                        raise VerbError('denied', 'request cancelled before admission')
                    receipt = self._call_with_retry(ctx)
                finally:
                    self._write_lock.release()
            else:
                if cancel is not None and cancel.is_set():
                    raise VerbError('denied', 'request cancelled')
                if on_running and on_running() is False:
                    raise VerbError('denied', 'request cancelled before admission')
                receipt = self._call_with_retry(ctx)
            ctx.receipt = receipt
            return receipt
        except VerbError as exc:
            receipt = error_receipt(verb, ctx.provider, exc.to_dict(), ctx.elapsed_ms)
            ctx.receipt = receipt
            return receipt
        finally:
            try:
                for mw in self.middleware:
                    mw.after(ctx)
            except Exception:  # noqa: BLE001 - 记录失败不能影响调用结果
                pass

    def snapshot(self, **args: Any) -> dict[str, Any]:
        """便捷入口：取一次快照并返回对外 ref 列表。"""
        return self.call("snapshot", **args)

    def for_caller(self, caller: str) -> "App":
        """Separate anchors, caches, recorders and mutable provider sessions."""
        with self._caller_lock:
            self._collect_callers_locked()
            if caller not in self._callers:
                if len(self._callers) >= 128:
                    raise VerbError('denied', 'caller state capacity reached')
                tag = 'dv-' + hashlib.sha256(caller.encode()).hexdigest()[:24]
                providers = {}
                for name, provider in self.providers.items():
                    from .providers.cua import CuaDriverProvider
                    if isinstance(provider, CuaDriverProvider):
                        providers[name] = CuaDriverProvider(str(provider.exe), registry=self.registry,
                            socket=provider.socket, timeout_s=provider.timeout_s, session=tag)
                    else:
                        providers[name] = copy.copy(provider)
                child = App(registry=self.registry, providers=providers,
                            order=self.router.order, retry=self.retry,
                            middleware=[copy.deepcopy(m) for m in self.middleware])
                child._caller_tag = tag
                self._callers[caller] = child
            self._caller_used[caller] = time.monotonic()
            return self._callers[caller]

    def _collect_callers_locked(self):
        cutoff = time.monotonic() - self.caller_idle_seconds
        stale = [c for c, used in self._caller_used.items()
                 if used < cutoff and not self._caller_active.get(c)]
        for caller in stale:
            self._callers.pop(caller, None)
            self._caller_used.pop(caller, None)
            self._caller_active.pop(caller, None)

    def caller_stats(self):
        with self._caller_lock:
            self._collect_callers_locked()
            return {'retained': len(self._callers), 'active_calls': sum(self._caller_active.values()),
                    'capacity': 128, 'idle_seconds': self.caller_idle_seconds}

    def health(self) -> dict[str, Any]:
        return self.router.health_sweep()

    def describe(self) -> dict[str, Any]:
        return {
            "verbs": len(self.registry),
            "groups": self.registry.groups(),
            "coverage": self.registry.coverage(),
            "routing": self.router.describe(),
            "errors": list(ERROR_CODES),
        }

    # ------------------------------------------------------------------ 内部
    def _call_with_retry(self, ctx: CallContext) -> dict[str, Any]:
        last_error: VerbError | None = None
        while True:
            ctx.attempts += 1
            try:
                return self._call_once(ctx)
            except VerbError as exc:
                last_error = exc
                if exc.extras.get("auto_retry") is False:
                    raise
                if self._caller_tag and exc.code == 'stale_ref':
                    # Never turn a foreign/unknown ref into a fresh action via retry.
                    raise
                if not self.retry.should_retry(exc.code, ctx.attempts):
                    raise
                # 可重试：作废 anchor 并刷新快照后重来
                app_key = str(ctx.args.get("app") or "").lower()
                if app_key:
                    self._window_cache.pop((ctx.provider or "", app_key), None)
                if ctx.provider:
                    self.store.invalidate(
                        ctx.provider, ctx.args.get("ref"), str(ctx.args.get("session") or "")
                    )
                    self._refresh(ctx.provider, ctx.args)
                continue
        raise last_error or VerbError("unsupported_action", "未知失败")

    def _provider_install(self, ctx: CallContext) -> dict[str, Any]:
        """按 vendor/manifest.json 校验一个 provider 的固定版本（sha256 + size）。

        不做下载（下载是 tools/fetch_vendor.py 的事）；这里只回答「装的是不是基线那版」。
        """
        import hashlib

        name = str(ctx.args.get("provider") or "")
        manifest = ROOT / "vendor" / "manifest.json"
        if not manifest.exists():
            raise VerbError("provider_unavailable", "vendor/manifest.json 不存在")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        entry = (data.get("providers") or {}).get(name)
        if not entry:
            raise VerbError(
                "unsupported_action",
                f"vendor/manifest.json 里没有 {name!r}",
                known=sorted((data.get("providers") or {}).keys()),
            )
        want_version = str(ctx.args.get("version") or entry.get("version") or "")
        want_sha = str(ctx.args.get("sha256") or "")
        rows, all_ok = [], True
        for f in entry.get("files") or []:
            path = ROOT / "vendor" / "bin" / name / f["name"]
            if not path.exists():
                rows.append({"file": f["name"], "present": False, "sha256_ok": False})
                all_ok = False
                continue
            raw = path.read_bytes()
            actual = hashlib.sha256(raw).hexdigest()
            ok = actual == f.get("sha256") and (not f.get("size") or len(raw) == f["size"])
            if want_sha and f["name"] == (entry.get("files") or [{}])[0].get("name"):
                ok = ok and actual == want_sha
            rows.append({"file": f["name"], "present": True, "sha256_ok": ok,
                         "actual": actual[:16], "expected": str(f.get("sha256"))[:16], "size": len(raw)})
            all_ok = all_ok and ok
        version_ok = want_version == str(entry.get("version") or "")
        passed = bool(all_ok and version_ok)
        with ReceiptBuilder(ctx.verb, "own") as receipt:
            receipt.checks = [
                {
                    "kind": "assert",
                    "expected": {"provider": name, "version": want_version, "sha256_ok": True},
                    "actual": {"version": entry.get("version"), "version_ok": version_ok, "all_ok": all_ok},
                    "pass": passed,
                }
            ]
            receipt.verified = passed
            receipt.observed["data"] = {
                "provider": name,
                "version": entry.get("version"),
                "version_ok": version_ok,
                "files": rows,
            }
        return json.loads(json.dumps(receipt.to_dict(), default=str))

    # -------------------------------------------------------------- 本地动词
    def _own_verb(self, ctx: CallContext) -> dict[str, Any]:
        if ctx.verb == "read_text":
            return self._read_text(ctx)
        if ctx.verb == "paste_text":
            return self._paste_text(ctx)
        raise VerbError("unsupported_action", f"未实现的本地动词 {ctx.verb!r}")

    def _paste_text(self, ctx: CallContext) -> dict[str, Any]:
        """`paste_text`：剪贴板 + 物理 ctrl+v。

        为什么需要：SendInput 直接打**中文会掉字**（微信实测 "微信通道实测"→"信通"），
        剪贴板粘贴不走键盘映射，中文原样进去。代价是**会覆盖剪贴板**，且粘贴本身
        无法从 UIA 回读 → 要确认就带 `contains`（走 OCR），默认如实标 `unverifiable`。
        """
        args = ctx.args
        text = args.get("text")
        if not isinstance(text, str) or not text:
            raise VerbError("invalid_args", "paste_text 需要 text")
        window_id = args.get("window_id")
        if not window_id and not args.get("app"):
            raise VerbError("invalid_args", "paste_text 需要 window_id（或 app）")

        clip = self._clip_provider()
        if clip is None:
            raise VerbError("provider_unavailable", "没有能写剪贴板的 provider（ad 的 clipboard-set / cua 的 clipboard_write）")
        wrote = clip.call("clipboard_set", {"type": "text", "value": text})
        if not wrote.ok:
            raise VerbError("provider_unavailable", f"写剪贴板失败：{wrote.upstream_error or ''}")

        data: dict[str, Any] = {"clipboard_chars": len(text), "clipboard_provider": clip.name}
        click = args.get("click_at")
        if click:
            coords = click if isinstance(click, (list, tuple)) else [click.get("x"), click.get("y")]
            if len(coords) != 2 or None in coords:
                raise VerbError("invalid_args", "click_at 要 [x, y]（**绝对屏幕坐标**）")
            # 这两个 provider 都点不了坐标：ad 的 mouse-click 要 --headed 启动参数，
            # cua 根本没有 click_at（ACTION_NOT_SUPPORTED）→ 自己做（会移动用户的鼠标）
            from .input_win import PhysicalInputUnavailable, click_at

            try:
                hit = click_at(int(coords[0]), int(coords[1]))
            except PhysicalInputUnavailable as exc:
                raise VerbError("needs_foreground", f"物理点击不可用：{exc}") from exc
            data["click_at"] = {**hit, "ok": True}

        paster = self.providers.get("cua")
        if paster is None or "press" not in paster.capabilities():
            raise VerbError("needs_foreground", "粘贴需要 cua 的物理输入通道（ad 的 press 是 PostMessage，Qt 类目标收不到）")
        paste_args: dict[str, Any] = {"combo": "ctrl+v", "foreground": True}
        if window_id:
            paste_args["window_id"] = window_id
        elif args.get("app"):
            paste_args["app"] = args["app"]
        pasted = paster.call("press", paste_args)
        data["paste"] = {
            "provider": paster.name, "ok": pasted.ok,
            "effect": (pasted.data or {}).get("effect") if isinstance(pasted.data, dict) else None,
            "error": None if pasted.ok else (pasted.upstream_error or ""),
        }
        if not pasted.ok:
            raise VerbError("needs_foreground", f"物理粘贴没送出去：{pasted.upstream_error or ''}")

        needle = args.get("contains") or (text if args.get("verify") else None)
        checks: list[dict[str, Any]] = []
        source = "unverifiable"
        if isinstance(needle, str) and needle.strip():
            scope: dict[str, Any] = {"window_id": window_id} if window_id else {"app": args.get("app")}
            clean_scope = {k: v for k, v in scope.items() if v is not None}
            lang = str(args.get("lang") or "eng")
            want = needle.strip().lower()
            info = None
            found = False
            for delay in (0.15, 0.25, 0.35):
                time.sleep(delay)
                info = self._capture_text(clean_scope, lang=lang)
                if info is None:
                    break
                found = want in str(info.get("text") or "").lower()
                if found:
                    break
            if info is not None:
                data["ocr"] = {"found": found, "elapsed_ms": info.get("elapsed_ms")}
                checks.append({
                    "kind": "assert",
                    "expected": {"contains": needle.strip()},
                    "actual": {"found": found},
                    "pass": found,
                })
                source = "ocr"
        with ReceiptBuilder(ctx.verb, "own") as receipt:
            receipt.checks = checks
            receipt.verified = bool(checks) and all(c["pass"] for c in checks)
            receipt.extras["verify"] = source
            receipt.observed["data"] = data
        return json.loads(json.dumps(receipt.to_dict(), default=str))

    def _clip_provider(self) -> Provider | None:
        for name in ("ad", "cua"):
            prov = self.providers.get(name)
            if prov is not None and "clipboard_set" in prov.capabilities():
                return prov
        return None

    def _ad_provider(self) -> Provider | None:
        prov = self.providers.get("ad")
        return prov if prov is not None and "click_at" in prov.capabilities() else None

    def _shot_provider(self) -> Provider | None:
        """谁能抓图：优先 ad（窗口级抓帧，不受遮挡影响），否则任意声明了 screenshot 的。"""
        cand = self.providers.get("ad")
        if cand is not None and "screenshot" in cand.capabilities():
            return cand
        for prov in self.providers.values():
            if "screenshot" in prov.capabilities():
                return prov
        return None

    def _capture_text(self, scope: dict[str, Any], *, lang: str = "eng", psm: int = 6,
                      region: list[int] | None = None, keep: bool = False) -> dict[str, Any] | None:
        """抓窗口/整屏一张图，跑 OCR。抓不了或没有 OCR 引擎就返回 None（调用方决定怎么报）。"""
        from .ocr import OcrUnavailable, ocr_image

        provider = self._shot_provider()
        if provider is None:
            return None
        tmp = Path(tempfile.gettempdir()) / f"dv-read-text-{os.getpid()}-{int(time.time() * 1000)}.png"
        shot_args: dict[str, Any] = {"path": str(tmp)}
        for key in ("window_id", "app", "screen"):
            if scope.get(key) is not None:
                shot_args[key] = scope[key]
        try:
            shot = provider.call("screenshot", shot_args)
        except VerbError:
            return None
        if not shot.ok:
            return None
        path = Path((shot.data or {}).get("path") or tmp)
        try:
            info = ocr_image(path, lang=lang, psm=psm, region=region)
        except (OcrUnavailable, FileNotFoundError):
            return None
        finally:
            if not keep:
                path.unlink(missing_ok=True)
        info["source"] = {k: v for k, v in shot_args.items() if k != "path"}
        return info

    # ---------------------------------------------------------- 抓图（一律落盘）
    def _screenshot_args(self, args: dict[str, Any]) -> dict[str, Any]:
        """`screenshot` 默认落盘：回执只带路径，不塞 base64。

        base64 PNG 动辄几 MB：塞进回执既撑爆调用方上下文，又会被 `_shrink` 打上
        `_truncated: true`（虽然字符串其实没被动过）—— 远端 agent 会以为图拿不全。
        传 `inline=true` 才要 base64（调用方明确要自己处理时）。
        """
        if args.get("path") or args.get("inline"):
            return args
        out_dir = Path(__file__).resolve().parent.parent / ".state" / "shots"
        return {**args, "path": str(out_dir / f"shot-{int(time.time() * 1000)}.png")}

    def _screenshot_finish(self, args: dict[str, Any], data: Any) -> Any:
        """provider 若仍回 base64（cua 系 / 没给 path），落盘后换成路径。"""
        import base64

        if not isinstance(data, dict):
            return data
        keys = ("data", "image_b64", "screenshot_png_b64")
        b64 = next((data[k] for k in keys if isinstance(data.get(k), str) and len(data[k]) > 100), None)
        if b64 is None:
            return data
        meta = {k: v for k, v in data.items() if k not in keys}
        path = Path(str(args.get("path") or meta.get("path") or ""))
        if not path.name:
            return data
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(b64))
        except Exception:  # noqa: BLE001 - 解码失败就如实把毛病传出去
            meta["_decode_failed"] = True
            return meta
        meta.update({"path": str(path), "bytes": path.stat().st_size})
        return meta

    def _scope_for_capture(self, args: dict[str, Any]) -> dict[str, Any]:
        """把 window_id / app / screen 归一成抓图作用域（window_id 或 screen）。

        以前 `app` 名被原样当成 window_id 交给 provider，
        截图必然抓空 → `provider_unavailable`（"窗口不在"），看着像权限问题。
        """
        screen = args.get("screen")
        if screen is not None:
            return {"screen": screen}
        window_id = args.get("window_id") or args.get("_window_id")
        if not window_id:
            app = args.get("app")
            if not app:
                raise VerbError("invalid_args", "需要 window_id（或 app / screen=0 抓整屏）")
            provider = self._shot_provider()
            if provider is None or "list_windows" not in provider.capabilities():
                raise VerbError("invalid_args", f"app={app!r} 解析不了：这个 provider 不会列窗口，直接给 window_id")
            scoped = self._auto_scope("read_text", {"app": app}, provider.name, provider)
            window_id = scoped.get("window_id")
            if not window_id:
                raise VerbError(
                    "invalid_args",
                    f"app={app!r} 没能唯一确定一个窗口（同名窗口太多）：用 list_windows 查到 window_id 再传",
                )
        return {"window_id": str(window_id)}

    def _read_text(self, ctx: CallContext) -> dict[str, Any]:
        """`read_text`：截图 + OCR 回文本（只读）。

        用途：目标没有无障碍树（Qt 微信、部分 Electron/自绘界面）时，`snapshot` 回 0 个元素，
        动作回执只能是 `effect:"unverifiable"` —— 唯一能确认「字进没进去」的是画面本身。
        """
        from .ocr import OcrUnavailable, find_tesseract, languages

        args = ctx.args
        try:
            find_tesseract()
        except OcrUnavailable as exc:
            raise VerbError("provider_unavailable", str(exc)) from exc
        lang = str(args.get("lang") or "eng")
        scope = self._scope_for_capture(args)      # app 名在这里解析成 window_id
        screen = scope.get("screen")
        region = args.get("region")
        if region is not None and (not isinstance(region, (list, tuple)) or len(region) != 4):
            raise VerbError("invalid_args", "region 要 [x, y, w, h]（图像坐标）")
        info = self._capture_text(
            scope, lang=lang, psm=int(args.get("psm") or 6),
            region=list(region) if region else None, keep=bool(args.get("keep")),
        )
        if info is None:
            raise VerbError("provider_unavailable", "抓图失败（provider 不可用或窗口不在）")
        data = dict(info)
        data.update(
            window_id=scope.get("window_id"), screen=screen,
            langs_available=languages(),
            path=None if not args.get("keep") else str(info.get("path") or ""),
        )
        needle = args.get("contains")
        ocr_text = str(info.get("text") or "")
        if isinstance(needle, str) and needle.strip():
            found = needle.strip().lower() in ocr_text.lower()
            data["contains"] = needle
            data["found"] = found
        else:
            found = bool(ocr_text.strip())
        with ReceiptBuilder(ctx.verb, "own") as receipt:
            # read_text 是读动词：checks 只核“读这个动作做了没有”，找没找到放 result.found
            receipt.checks = [
                {
                    "kind": "assert",
                    "expected": "ocr_read",
                    "actual": {"chars": len(ocr_text), "found": found},
                    "pass": True,
                }
            ]
            receipt.result = {"found": found, "text": ocr_text}
            receipt.verified = True
            receipt.observed["data"] = data
        return json.loads(json.dumps(receipt.to_dict(), default=str))

    def _call_once(self, ctx: CallContext) -> dict[str, Any]:
        verb = ctx.verb
        if verb not in self.registry:
            raise VerbError("unsupported_action", f"未定义的动词 {verb!r}（见 VERBS.md）")
        if verb == "provider.install":
            return self._provider_install(ctx)
        if verb in LOCAL_VERBS:
            return self._own_verb(ctx)

        self._reject_dead_params(verb, ctx.args)

        forced = ctx.args.get("provider")
        if isinstance(forced, str) and forced:
            provider_name, provider = self.router.force(forced, verb)
        else:
            prefer = REF_OPTIONAL_PREFER.get(verb) if not ctx.args.get("ref") else None
            provider_name, provider = self.router.pick(verb, prefer=prefer)
        ctx.provider = provider_name

        stripped = {k: v for k, v in ctx.args.items() if k != "provider"}
        call_args = self._auto_scope(verb, stripped, provider_name, provider)
        if verb == "screenshot":
            call_args = self._screenshot_args(call_args)
        scope = str(call_args.get("session") or "")
        self._sync_provider_generation(provider, scope)
        recovered_scope = str(call_args.get("session") or getattr(provider, "session", ""))
        if recovered_scope in getattr(provider, "recovery_version_sessions", set()) and any(call_args.get(key) for key in provider.ref_fields()) and not call_args.get("ref_version"):
            raise VerbError("stale_ref", "provider已恢复；必须重新snapshot并传回ref_version", auto_retry=False)
        handles, label = self._resolve_refs(provider, call_args, scope)
        if handles:
            call_args["_handles"] = handles
            call_args["_handle"] = handles.get("ref")
            if label:
                call_args["_ref_label"] = label

        self._resolve_batch_steps(provider, call_args, scope)

        # launch 前先记下该应用**已有**的窗口，启动后「新出现的那个」才是本次的（UWP 尤其需要）
        before_ids = self._pre_launch_window_ids(provider, verb, call_args)
        before_drag_state = self._take_drag_state(provider, call_args) if verb == "drag" else None

        try:
            result = provider.call(verb, call_args)
        finally:
            self._sync_provider_generation(provider, scope)
        if verb == "screenshot" and result.ok:
            result.data = self._screenshot_finish(call_args, result.data)
        if result.ok and verb == "launch_app":
            self._remember_launched(provider_name, call_args, result, before_ids)
            self._attach_launched_window(provider_name, call_args, result)
        if not result.ok:
            code, retryable = map_upstream(result.upstream_error, result.retryable)
            extras: dict[str, Any] = {"provider": provider_name, "upstream": result.upstream_error}
            message = result.upstream_error or "provider 报错"
            if code == "verify_failed":
                # 上游只会说「写后状态没对上」，它**不区分**「字进去了但读不到」和「压根没进去」。
                # 这两种后果天差地别（前者重试=重复输入），所以自己再查一次。
                delivered = self._self_check_delivery(provider, ctx.args)
                extras.update(delivered=delivered, retry="unsafe" if delivered is not False else "safe",
                              evidence="self_check" if delivered is not None else "unknown")
                message = (
                    "动作写后状态没对上；自查窗口文本："
                    + {True: "已出现该文本（动作生效了，重试会重复）",
                       False: "没找到该文本（可能没生效，重试前先确认）",
                       None: "读不到（无法判断，按已送达处理，别重试）"}[delivered]
                    + f" — {result.upstream_error}"
                )
            raise VerbError(code, message, **extras)

        refs: list[dict[str, Any]] = []
        ref_version: int | None = None
        if result.elements is not None:
            resolved = self.store.register_snapshot(
                provider_name, result.elements, scope, merge=verb in PARTIAL_ELEMENT_VERBS
            )
            refs = [r.to_dict() for r in resolved]
        elif ctx.args.get("ref"):
            ref_version = self.store.version_for_ref(provider_name, str(ctx.args["ref"]), scope)
        else:
            ref_version = None

        checks, result_data = self._verify_and_build(
            ctx, provider, result, before_ids=before_ids, before_drag_state=before_drag_state, call_args=call_args
        )

        with ReceiptBuilder(verb, provider_name) as receipt:
            receipt.ref = call_args.get("_ref_label") or ctx.args.get("ref")
            receipt.checks = checks
            receipt.result = result_data
            receipt.verified = bool(checks) and all(bool(c.get("pass")) for c in checks)
            # 元素类动词即使零命中也要回 refs/ref_count：否则回执是
            # {ok:true, verified:true, observed:{}}，调用方分不清「没命中」和
            # 「命中但一个都没注册上」。matched 是上游命中总数，
            # 它 != ref_count 就说明命中了但有同锚冲突（降级成 ambiguous_ref）。
            if refs or verb in ELEMENT_VERBS:
                receipt.observed["refs"] = refs
                receipt.observed["ref_count"] = len(refs)
                if refs:
                    receipt.observed["ref_version"] = max(r["ref_version"] for r in refs)
            if ctx.args.get("ref") and ref_version:
                receipt.observed["ref_version"] = ref_version
            if verb in ELEMENT_VERBS and result.data and any(key in result.data for key in (
                "total_element_count", "returned_element_count", "elements_complete", "truncated",
                "truncation_reason", "nodes_visited", "nodes_pending", "snapshot_id",
            )):
                receipt.observed["tree"] = {
                    key: result.data[key] for key in (
                        "total_element_count", "returned_element_count", "elements_complete",
                        "truncated", "truncation_reason", "nodes_visited", "nodes_pending",
                        "snapshot_id",
                    ) if key in result.data
                }
            if verb in ELEMENT_VERBS and result.elements is not None:
                receipt.observed["matched"] = len(result.elements)
            # 元素类动词只回 ref，不回原始树（原始树里含上游句柄，属实现细节）
            if result.data and verb not in ELEMENT_VERBS:
                receipt.observed["data"] = _shrink(result.data)
            receipt.extras["attempts"] = ctx.attempts
            if verb in ACT_VERBS or verb in PRESENCE_VERBS:
                # verified 的出处要给出来：调用方才能分清「没人校验」和「校验没过」
                receipt.extras["verify"] = ctx.verify_source or "not_attempted"
        return json.loads(json.dumps(receipt.to_dict(), default=str))

    def _sync_provider_generation(self, provider: Provider, scope: str) -> None:
        """Drop all pre-recovery anchors before merging even a partial snapshot."""
        session = scope or str(getattr(provider, "session", ""))
        generation = getattr(provider, "session_generations", {}).get(session, 0)
        key = (provider.name, scope)
        if generation != self._provider_generations.get(key, 0):
            self.store.invalidate(provider.name, scope=scope)
            self._provider_generations[key] = generation

    def _resolve_batch_steps(self, provider: Provider, call_args: dict[str, Any], scope: str = "") -> None:
        """batch 的每步 args 里若带 ref，换成该 provider 的句柄（整批只在一次快照内有效）。"""
        steps = call_args.get("steps")
        if not isinstance(steps, list):
            return
        for step in steps:
            if not isinstance(step, dict):
                continue
            sargs = step.get("args")
            if not isinstance(sargs, dict):
                continue
            ref = sargs.get("ref")
            if ref:
                recovered_scope = scope or str(getattr(provider, "session", ""))
                if recovered_scope in getattr(provider, "recovery_version_sessions", set()) and not sargs.get("ref_version"):
                    raise VerbError("stale_ref", "provider已恢复；batch步骤必须传回新snapshot的ref_version", auto_retry=False)
                sargs["ref"] = self.store.resolve_versioned(
                    provider.name, str(ref), scope, int(sargs.get("ref_version") or 0)
                ).handle

    def _auto_scope(
        self, verb: str, args: dict[str, Any], provider_name: str, provider: Provider
    ) -> dict[str, Any]:
        """给了 app 但没给 window_id 时，自动补一个确定的 window_id。

        顺序：本会话 launch 过的那个窗口 → 该 app 只有一个窗口 → 该 app 唯一的聚焦窗口。
        都不成立就原样返回，让 provider 报 ambiguous_ref（附候选），我们不猜。
        """
        app = args.get("app")
        if not app or args.get("window_id") or args.get("window") or verb in ("list_windows", "launch_app"):
            return args
        key = (provider_name, str(app).lower())
        if key in self._window_cache:
            return {**args, "window_id": self._window_cache[key]}
        if "list_windows" not in provider.capabilities():
            return args
        try:
            res = provider.call("list_windows", {"app": app})
        except VerbError:
            return args
        if not res.ok:
            return args
        windows = res.data if isinstance(res.data, list) else (res.data or {}).get("value") or []
        same = [w for w in windows if str(w.get("app_name", "")).lower() == str(app).lower()]
        pick = None
        if len(same) == 1:
            pick = same[0]
        else:
            focused = [w for w in same if w.get("is_focused")]
            if len(focused) == 1:
                pick = focused[0]
        if pick and pick.get("id"):
            self._window_cache[key] = str(pick["id"])
            return {**args, "window_id": str(pick["id"])}
        return args

    def _self_check_delivery(self, provider: Provider, args: dict[str, Any]) -> bool | None:
        """写完自查：窗口树里有没有出现**请求的那段文本**。

        只用于 ``verify_failed`` 这种「上游说不清」的场合；读不到就返回 None（不许猜）。
        """
        expected = args.get("value")
        if expected is None:
            expected = args.get("text")
        if not isinstance(expected, str) or not expected.strip():
            return None
        scope: dict[str, Any] = {}
        for key in ("app", "window_id", "_window_id", "session"):
            if args.get(key):
                scope[key] = args[key]
        try:
            res = provider.call("snapshot", scope)
        except VerbError:
            return None
        if not res.ok or res.elements is None:
            return None
        needle = expected.strip().lower()
        for el in res.elements:
            hay = f"{el.name or ''}{el.value or ''}".lower()
            if needle in hay:
                return True
        if not res.elements:
            # 目标根本没有无障碍树（Qt 微信/自绘界面）：UIA 判不了，只能看画面
            return self._ocr_contains(args, needle)
        ocr = self._ocr_contains(args, needle)
        return False if ocr is None else ocr

    def _ocr_contains(self, args: dict[str, Any], needle: str) -> bool | None:
        try:
            scope = self._scope_for_capture(args)
        except VerbError:
            return None
        info = self._capture_text(scope)
        if info is None:
            return None
        return needle in str(info.get("text") or "").lower()

    def _pre_launch_window_ids(self, provider: Provider, verb: str, args: dict[str, Any]) -> set[str] | None:
        app = args.get("app")
        if verb != "launch_app" or not app or "list_windows" not in provider.capabilities():
            return None
        try:
            res = provider.call("list_windows", {"app": app})
        except VerbError:
            return None
        rows = res.data if isinstance(res.data, list) else ((res.data or {}).get("value") or [])
        return {str(w.get("id")) for w in rows if w.get("id")}

    def _remember_launched(self, provider_name: str, call_args: dict[str, Any],
                           result: ProviderResult, before_ids: set[str] | None = None) -> None:
        """launch_app 成功 → 认出**真实承载窗口**，把 id/pid 写进回执。

        UWP/Win11 记事本这类应用：上游 launch 回的 pid 是**跳板进程**，窗口挂在另一个 pid 上
        （实测 17240 vs 18140），所以不能只信 pid，也不能不轮询 —— 窗口是延迟出现的。
        """
        app = call_args.get("app")
        if not app:
            return
        key = (provider_name, str(app).lower())
        pid = (result.data or {}).get("pid")
        if pid:
            self._pid_cache[key] = int(pid)
        provider = self.providers.get(provider_name)
        if provider is None or "list_windows" not in provider.capabilities():
            return
        windows: list[Any] = []
        for attempt in range(6):                      # 最多 ~2.5s：窗口晚出现是常态
            try:
                res = provider.call("list_windows", {"app": app})
            except VerbError:
                return
            windows = res.data if isinstance(res.data, list) else ((res.data or {}).get("value") or [])
            if self._match_window(provider_name, windows, pid, call_args, before_ids):
                return
            time.sleep(0.3 + 0.15 * attempt)
        self._match_window(provider_name, windows, pid, call_args, before_ids)

    def _match_window(self, provider_name: str, windows: list[Any], pid: Any,
                      call_args: dict[str, Any], before_ids: set[str] | None = None) -> bool:
        """认窗优先级：pid 命中 → 启动后**新出现**的窗口 → 标题里的文件名。"""
        app = call_args.get("app")
        key = (provider_name, str(app).lower())
        marker = ""
        for extra in call_args.get("args") or []:
            marker = Path(str(extra)).name.lower()
        if pid:
            for w in windows:
                if int(w.get("pid", -1)) == int(pid) and w.get("id"):
                    return self._remember_window(key, w)
        if before_ids is not None:
            fresh = [w for w in windows if w.get("id") and str(w["id"]) not in before_ids]
            if fresh:
                return self._remember_window(key, fresh[0])
        if marker:
            for w in windows:
                if marker in str(w.get("title", "")).lower() and w.get("id"):
                    return self._remember_window(key, w)
        return False

    def _remember_window(self, key: tuple[str, str], window: dict[str, Any]) -> bool:
        self._window_cache[key] = str(window["id"])
        self._launched_windows[key] = dict(window)
        return True

    def _attach_launched_window(self, provider_name: str, call_args: dict[str, Any],
                                result: ProviderResult) -> None:
        """把认到的窗口塞进 launch 回执：window.id + 真实 pid，跳板 pid 降级成 launcher_pid。"""
        app = call_args.get("app")
        if not app:
            return
        win = self._launched_windows.get((provider_name, str(app).lower()))
        data = dict(result.data or {})
        launcher_pid = data.get("pid")
        if win:
            data["window"] = {
                "id": win.get("id"),
                "pid": win.get("pid"),
                "title": win.get("title"),
                "app_name": win.get("app_name"),
            }
            if launcher_pid and win.get("pid") and int(win["pid"]) != int(launcher_pid):
                data["pid_is_launcher"] = True
                data["launcher_pid"] = int(launcher_pid)
                data["pid"] = int(win["pid"])
        else:
            data["window"] = None
            data["window_absent"] = True   # 上游说起来了，但没等到窗口（服务/UWP 未显现）
        result.data = data

    def _reject_dead_params(self, verb: str, args: dict[str, Any]) -> None:
        """文档写过、实现从没接受的参数：当场拒，并给出正确写法。

        从前这些键会一路流进 ref 解析，报成 `stale_ref` —— 看起来像句柄过期，
        实际是参数根本不存在（因此曾多绕了半小时）。
        """
        if verb == "wait" and "target" in args:
            raise VerbError("invalid_args", "wait 不接受含义不明的 target；请使用 window=窗口标题、text=文本或 element=上游元素句柄，纯延时仅传 timeout_ms")
        declared = set(self.registry.get(verb).params) if verb in self.registry else set()
        for dead, hint in DEAD_PARAMS.items():
            if dead in declared:      # 该动词自己声明了这个名字（如 select 的 option），放行
                continue
            if args.get(dead) in (None, "", {}, []):
                continue
            raise VerbError("invalid_args", f"{verb} 不接受参数 {dead!r}。{hint}")

    def _resolve_refs(
        self, provider: Provider, call_args: dict[str, Any], scope: str = ""
    ) -> tuple[dict[str, str], str | None]:
        handles: dict[str, str] = {}
        label: str | None = None
        for field in provider.ref_fields():
            value = call_args.get(field)
            if not value:
                continue
            rec = self.store.resolve_versioned(
                provider.name, str(value), scope, int(call_args.get("ref_version") or 0)
            )
            handles[field] = rec.handle
            if field == "ref":
                label = rec.label()
        return handles, label

    def _refresh(self, provider_name: str, args: dict[str, Any]) -> None:
        """重试前刷新一次快照，让 anchor 重新可定位。"""
        provider = self.providers.get(provider_name)
        if provider is None or "snapshot" not in provider.capabilities():
            return
        scope = {k: args[k] for k in ("app", "window_id", "session") if args.get(k)}
        try:
            result = provider.call("snapshot", {"interactive_only": True, "compact": True, **scope})
        except Exception:  # noqa: BLE001 - 刷新失败不掩盖原始错误
            return
        if result.ok and result.elements is not None:
            self.store.register_snapshot(provider_name, result.elements, str(args.get("session") or ""))

    @staticmethod
    def _window_bounds(target: dict[str, Any]) -> dict[str, Any]:
        """兼容 ad 的 bounds{} 和 cua list_windows 的扁平 x/y/width/height。"""
        b = target.get("bounds")
        if isinstance(b, dict) and b:
            return b
        return {
            "x": target.get("x", 0),
            "y": target.get("y", 0),
            "width": target.get("width", 0),
            "height": target.get("height", 0),
        }

    def _take_drag_state(self, provider: Provider, call_args: dict[str, Any]) -> Any:
        """drag 动作前后取一次状态快照用于比对差异（snapshot_diff）。"""
        if "snapshot" not in provider.capabilities():
            return None
        scope = {k: call_args[k] for k in ("app", "window_id", "session") if call_args.get(k)}
        try:
            res = provider.call("snapshot", {"compact": True, **scope})
        except VerbError:
            return None
        if not res.ok:
            return None
        if res.elements is not None:
            return [(el.role, el.name, el.bounds or el.value) for el in res.elements]
        return res.data

    def _verify_frame(self, ctx: CallContext, provider: Provider) -> list[dict[str, Any]]:
        """窗口几何的判据：move/resize 读回优先以 ad 为准，比对 bounds / 状态（±16px 容差）。"""
        read_provider = provider
        if ctx.verb in ("move_window", "resize_window") and self.providers.get(provider.name) is provider:
            ad_prov = self.providers.get("ad")
            if ad_prov is not None and "list_windows" in ad_prov.capabilities():
                read_provider = ad_prov
        try:
            res = read_provider.call("list_windows", {})
        except VerbError:
            return [{"kind": "readback", "expected": ctx.verb, "actual": "list_windows_error", "pass": False}]
        if not res.ok:
            return [{"kind": "readback", "expected": ctx.verb, "actual": "list_windows_failed", "pass": False}]
        data = res.data or {}
        items = data.get("value") or data.get("windows") or []
        wid = ctx.args.get("window_id")
        target = None
        for it in items:
            if wid and it.get("id") == wid:
                target = it
                break
            if not wid and ctx.args.get("app") and str(it.get("app_name", "")).lower() == str(ctx.args["app"]).lower():
                target = it
                break
        if target is None:
            return [{"kind": "readback", "expected": ctx.verb, "actual": "window_not_found", "pass": False}]
        b = self._window_bounds(target)
        tol = 16.0
        if ctx.verb == "minimize":
            minimized = bool(target.get("minimized"))
            return [{"kind": "readback", "expected": {"minimized": True}, "actual": {"minimized": minimized}, "pass": minimized}]
        if ctx.verb == "restore":
            minimized = bool(target.get("minimized"))
            if "maximized" in target:
                maximized = bool(target.get("maximized"))
                passed = (not minimized) and (not maximized)
                actual = {"minimized": minimized, "maximized": maximized}
                expected = {"minimized": False, "maximized": False}
            else:
                passed = not minimized
                actual = {"minimized": minimized}
                expected = {"minimized": False}
            return [{"kind": "readback", "expected": expected, "actual": actual, "pass": passed}]
        if ctx.verb == "move_window":
            exp_x = float(ctx.args.get("x", 0))
            exp_y = float(ctx.args.get("y", 0))
            got_x = float(b.get("x", 0))
            got_y = float(b.get("y", 0))
            passed = abs(got_x - exp_x) <= tol and abs(got_y - exp_y) <= tol
            return [{"kind": "readback", "expected": {"x": exp_x, "y": exp_y, "tol": tol}, "actual": {"x": got_x, "y": got_y}, "pass": passed}]
        if ctx.verb == "resize_window":
            w = float(ctx.args.get("w", ctx.args.get("width")) or 0)
            h = float(ctx.args.get("h", ctx.args.get("height")) or 0)
            got_w = float(b.get("width", 0))
            got_h = float(b.get("height", 0))
            passed = abs(got_w - w) <= tol and abs(got_h - h) <= tol
            return [{"kind": "readback", "expected": {"width": w, "height": h, "tol": tol}, "actual": {"width": got_w, "height": got_h}, "pass": passed}]
        if ctx.verb == "maximize":
            if "maximized" in target:
                maximized = bool(target.get("maximized"))
                return [{"kind": "readback", "expected": {"maximized": True}, "actual": {"maximized": maximized}, "pass": maximized}]
            if "state" in target:
                st = str(target.get("state") or "").lower()
                return [{"kind": "readback", "expected": {"state": "maximized"}, "actual": {"state": st}, "pass": st == "maximized"}]
            # 兼容仅返回 bounds 的旧 mock：不把宽度贴屏作为通用首选，仅作兜底
            screen_w = 0.0
            try:
                disp = provider.call("list_displays", {})
                for d in (disp.data or {}).get("value") or (disp.data or {}).get("displays") or []:
                    bounds = d.get("bounds") or d
                    screen_w = max(screen_w, float(bounds.get("width", 0)))
            except VerbError:
                pass
            if not screen_w:
                screen_w = 1920.0
            got_w = float(b.get("width", 0))
            return [{"kind": "readback", "expected": {"maximized": True}, "actual": {"width": got_w, "screen_w": screen_w}, "pass": got_w >= screen_w - 40}]
        return [{"kind": "readback", "expected": ctx.verb, "actual": "unknown_frame_verb", "pass": False}]

    def _verify_page(self, ctx: CallContext, result: ProviderResult) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
        """页面动词的校验：只用上游回执里真有的证据，产出 (checks, result_data)。"""
        data = result.data if isinstance(result.data, dict) else {}
        result_data: dict[str, Any] = {}
        if ctx.verb == "page_upload":
            files = ctx.args.get("paths") or ctx.args.get("files") or data.get("files") or []
            if isinstance(files, (str, Path)):
                files = [files]
            if isinstance(files, list):
                result_data["files"] = [Path(str(p)).name for p in files]
        if ctx.args.get("expect"):
            return None, result_data
        if ctx.verb == "page_navigate":
            want = str(ctx.args.get("url") or "")
            got = str(data.get("url") or "")
            if want and got:
                ctx.verify_source = "upstream_url"
                return [{"kind": "readback", "expected": want, "actual": got, "pass": _same_url(want, got)}], result_data
            return None, result_data
        if ctx.verb in NO_CHECK_VERBS:
            if data.get("effect") == "unverifiable" or (isinstance(data.get("delivery"), dict) and data["delivery"].get("mode")):
                ctx.verify_source = "unverifiable"
            else:
                ctx.verify_source = "not_attempted"
            return [], result_data
        if ctx.verb == "page_pointer":
            action = str(ctx.args.get("action") or "").lower()
            if action in ("hover", "double_click"):
                ctx.verify_source = "not_attempted"
                return [], result_data
            if action == "wheel":
                kind = "presence"
            elif action == "drag":
                kind = "snapshot_diff"
            else:
                # right_click 等缺省 checks=[]，若上游明确确认则升级为 presence
                kind = "presence"
                if data.get("effect") not in ("verified", "delivered_verified", "confirmed"):
                    ctx.verify_source = "not_attempted"
                    return [], result_data
            effect = data.get("effect")
            if effect == "unverifiable":
                ctx.verify_source = "unverifiable"
                return [], result_data
            if effect in ("verified", "delivered_verified", "confirmed"):
                ctx.verify_source = "upstream_effect"
                return [{"kind": kind, "expected": action, "actual": effect, "pass": True}], result_data
            ctx.verify_source = "not_attempted"
            return [], result_data
        effect = data.get("effect")
        if effect == "unverifiable":
            ctx.verify_source = "unverifiable"
            return [], result_data
        kind = "presence" if ctx.verb in PRESENCE_VERBS else "readback"
        if effect in ("verified", "delivered_verified", "confirmed"):
            ctx.verify_source = "upstream_effect"
            return [{"kind": kind, "expected": ctx.verb, "actual": effect, "pass": True}], result_data
        if isinstance(data.get("delivery"), dict) and data["delivery"].get("mode"):
            ctx.verify_source = "unverifiable"
            return [], result_data
        return None, result_data

    def _verify_and_build(
        self,
        ctx: CallContext,
        provider: Provider,
        result: ProviderResult,
        *,
        before_ids: set[str] | None = None,
        before_drag_state: Any = None,
        call_args: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """动作后校验，统一产出 (checks, result_data)。"""
        data = result.data if isinstance(result.data, dict) else {}
        if ctx.verb == "verify_state":
            ctx.verify_source = "upstream"
            passed = data.get("status") == "satisfied" and data.get("stable") is True
            return [{"kind": "assert", "expected": "satisfied", "actual": data.get("status"), "pass": passed}], {}

        if ctx.verb in NO_CHECK_VERBS:
            if data.get("effect") == "unverifiable" or (isinstance(data.get("delivery"), dict) and data["delivery"].get("mode")):
                ctx.verify_source = "unverifiable"
            else:
                ctx.verify_source = "not_attempted"
            return [], {}

        if ctx.verb == "launch_app":
            res_out = dict(data) if data else {}
            if data.get("window_absent"):
                ctx.verify_source = "window_absent"
                return [], res_out
            win = data.get("window") if isinstance(data.get("window"), dict) else None
            win_id = str(win.get("id")) if win and win.get("id") else ""
            is_new = bool(win_id) and (before_ids is None or win_id not in before_ids)
            if win_id and is_new:
                ctx.verify_source = "presence"
                return [{"kind": "presence", "expected": "new_window", "actual": {"window_id": win_id}, "pass": True}], res_out
            ctx.verify_source = "presence"
            return [{"kind": "presence", "expected": "new_window", "actual": {"window_id": win_id or None, "new_window": is_new}, "pass": False}], res_out

        if ctx.verb == "open_system_surface":
            res_out = dict(data) if data else {}
            if data.get("effect") == "unverifiable":
                ctx.verify_source = "unverifiable"
                return [], res_out
            evidence = _upstream_verification(ctx, result)
            if evidence is not None:
                ctx.verify_source = "upstream"
                return [{"kind": "presence", "expected": "surface_opened", "actual": evidence, "pass": bool(evidence)}], res_out
            if data.get("window") or data.get("opened") is True:
                ctx.verify_source = "presence"
                return [{"kind": "presence", "expected": "surface_opened", "actual": True, "pass": True}], res_out
            ctx.verify_source = "not_attempted"
            return [], res_out

        if ctx.verb in FRAME_VERBS:
            ctx.verify_source = "frame_reread"
            return self._verify_frame(ctx, provider), {}

        if ctx.verb.startswith("page_"):
            page_checks, page_res = self._verify_page(ctx, result)
            if page_checks is not None:
                return page_checks, page_res

        if ctx.verb in ACTION_SPLIT_VERBS and not ctx.args.get("expect"):
            # right_click / notification_action 缺省 checks=[]，若有明确上游证据再升级
            evidence = _upstream_verification(ctx, result)
            if evidence is True:
                ctx.verify_source = "upstream"
                return [{"kind": "presence", "expected": ctx.verb, "actual": True, "pass": True}], {}
            ctx.verify_source = "not_attempted"
            return [], {}

        if ctx.verb not in ACT_VERBS and ctx.verb not in PRESENCE_VERBS:
            return [], {}

        # 确定目标 check kind
        if ctx.verb in SNAPSHOT_DIFF_VERBS:
            kind = "snapshot_diff"
        elif ctx.verb in PRESENCE_VERBS:
            kind = "presence"
        else:
            kind = "readback"

        # expand / collapse：优先读回 expanded 属性
        if ctx.verb in ("expand", "collapse"):
            want_exp = ctx.verb == "expand"
            post = data.get("post_state") if isinstance(data.get("post_state"), dict) else {}
            if "expanded" in post:
                got_exp = bool(post["expanded"])
                ctx.verify_source = "readback"
                return [{"kind": "readback", "expected": want_exp, "actual": got_exp, "pass": got_exp is want_exp}], {}
            if call_args and call_args.get("_handle") and "is" in provider.capabilities():
                try:
                    is_res = provider.call("is", {"property": "expanded", "_handle": call_args["_handle"], "ref": ctx.args.get("ref")})
                    if is_res.ok and isinstance(is_res.data, dict) and "value" in is_res.data:
                        got_exp = bool(is_res.data["value"])
                        ctx.verify_source = "readback"
                        return [{"kind": "readback", "expected": want_exp, "actual": got_exp, "pass": got_exp is want_exp}], {}
                except VerbError:
                    pass

        # drag：动作前后各取一次状态快照比对差异（snapshot_diff）
        if ctx.verb == "drag" and before_drag_state is not None:
            after_drag_state = self._take_drag_state(provider, call_args or {})
            if after_drag_state is not None:
                changed = before_drag_state != after_drag_state
                ctx.verify_source = "snapshot_diff"
                return [
                    {
                        "kind": "snapshot_diff",
                        "expected": "state_changed",
                        "actual": {
                            "changed": changed,
                            "before_count": len(before_drag_state) if isinstance(before_drag_state, list) else None,
                            "after_count": len(after_drag_state) if isinstance(after_drag_state, list) else None,
                        },
                        "pass": changed,
                    }
                ], {}

        # select / page_select：先读 is --property selected；WPF ComboBox 空串视为读不回（unverifiable）
        if ctx.verb in ("select", "page_select"):
            post = data.get("post_state") if isinstance(data.get("post_state"), dict) else {}
            if "value" in post and post.get("value") == "" and (ctx.args.get("value") or ctx.args.get("label") or ctx.args.get("option")):
                ctx.verify_source = "unverifiable"
                return [], {}
            if call_args and call_args.get("_handle") and "is" in provider.capabilities():
                try:
                    is_res = provider.call("is", {"property": "selected", "_handle": call_args["_handle"], "ref": ctx.args.get("ref")})
                    if is_res.ok and isinstance(is_res.data, dict) and "value" in is_res.data:
                        val = is_res.data["value"]
                        if val == "":
                            ctx.verify_source = "unverifiable"
                            return [], {}
                        if isinstance(val, bool):
                            ctx.verify_source = "readback"
                            return [{"kind": "readback", "expected": {"selected": True}, "actual": {"selected": val}, "pass": val}], {}
                except VerbError:
                    pass

        expect = ctx.args.get("expect")
        if "verify_state" in provider.capabilities():
            payload = {"expect": expect} if expect else {}
            for key in ("app", "window_id", "session"):
                if ctx.args.get(key):
                    payload[key] = ctx.args[key]
            payload["timeout_ms"] = ctx.args.get("verify_timeout_ms", 2000)
            try:
                vres = provider.call("verify_state", payload)
            except VerbError:
                ctx.verify_source = "verify_state_failed"
                return [{"kind": kind, "expected": expect or ctx.verb, "actual": "verify_state_failed", "pass": False}], {}
            ctx.verify_source = "verify_state"
            return [{"kind": kind, "expected": expect or ctx.verb, "actual": "verified" if vres.ok else "failed", "pass": bool(vres.ok)}], {}

        if data.get("effect") == "unverifiable":
            ctx.verify_source = "unverifiable"
            return [], {}

        evidence = _upstream_verification(ctx, result)
        if evidence is not None:
            ctx.verify_source = "upstream"
            return [{"kind": kind, "expected": ctx.args.get("value", ctx.verb), "actual": data.get("post_state", evidence), "pass": bool(evidence)}], {}

        ctx.verify_source = "not_attempted"
        return [], {}


def _upstream_verification(ctx: CallContext, result: ProviderResult) -> bool | None:
    """从上游动作回执里读「它自己说成没成」。读不出来返回 None（别猜）。

    认三样东西，都在 ad 的实测回执里出现过：

    - ``disposition.delivery == "delivered_verified"``：上游自己声明投递并验证过
    - ``steps[].verified``：有步骤级证据时，全 true 才算成（任一 false/缺失 → 不算）
    - ``post_state``：写完的值要和**请求的值**一致（``set_value`` / ``clear``）
    """
    data = result.data if isinstance(result.data, dict) else {}
    if not data:
        return None

    expected = ctx.args.get("value")
    post = data.get("post_state")
    if isinstance(post, dict) and "value" in post and expected is not None:
        return str(post.get("value")) == str(expected)

    steps = data.get("steps")
    if isinstance(steps, list) and steps:
        flags = [s.get("verified") for s in steps if isinstance(s, dict)]
        if flags and all(f is True for f in flags):
            return True
        if any(f is False for f in flags):
            return False

    delivery = (data.get("disposition") or {}).get("delivery")
    if delivery == "delivered_verified":
        return True
    if delivery in ("delivered_unverified", "not_delivered"):
        return False
    return None


def _same_url(want: str, got: str) -> bool:
    """导航校验用：忽略末尾斜杠与片段，其它必须一致（不猜重定向）。"""
    def norm(u: str) -> str:
        u = u.strip().split("#", 1)[0]
        return u[:-1] if u.endswith("/") and len(u) > 1 else u

    return norm(want) == norm(got)


def _shrink(data: Any, budget: int = 4000) -> Any:
    """回执里的 data 太大时保留结构摘要（不是粗暴丢弃）。

    列表 → {count, sample[:3]}；字典 → 逐个收缩；其它原样。
    """
    if len(json.dumps(data, default=str)) <= budget:
        return data
    if isinstance(data, list):
        return {"_truncated": True, "count": len(data), "sample": data[:3]}
    if isinstance(data, dict):
        # 上游把列表包成 {"value": [...]} 的常见形态：保留 count，别丢成 "?"
        if isinstance(data.get("value"), list):
            return {"_truncated": True, "count": len(data["value"]), "sample": data["value"][:3]}
        out: dict[str, Any] = {"_truncated": True}
        for k, v in list(data.items())[:20]:
            out[k] = _shrink(v, budget // 4) if isinstance(v, (list, dict)) else v
        return out
    return data


def _resolve(p: str) -> str:
    path = Path(p)
    return str(path if path.is_absolute() else (ROOT / path))
