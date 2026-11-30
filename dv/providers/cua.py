"""provider: cua-driver（UIA 动作 + browser_* DOM 通道，MIT AND MPL-2.0）。

传输：``cua-driver call <tool> '<json>'``（经我们自己的 daemon 命名管道）。

三个实测出来的硬约束，写在代码里别改坏：
1. **``session`` 必须显式传，且整条链路一致** —— CLI 每次 ``call`` 是独立客户端，
   不传 session 时上一次读到的 ``element_token`` 立刻被判 ``stale_element_token``。
2. **``window_id`` 是这台 driver 自己的整数**（ad 的 ``w-657364`` ↔ 本机 ``657364``）。
3. 元素寻址是 ``element_token`` = ``<snapshot_id>:N``，必须先读一次窗口状态。

强项（ad 做不到、这里能做）：
- 单选按钮只有 ``select`` 动作；ad 的 click/toggle/select 在 RadioButton 上全部 5s 超时，这里能成。
- ``tree_format: elements`` 直接给结构化数组（role/label/frame/actions/depth）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Iterator

from ..errors import VerbError
from ..provider import ProviderResult
from ..ref import ElementRecord
from ..registry import Registry, load_registry
from .base import CliError, CliProvider

# 我们动词 → (cua tool, action 参数)
VERB_PLAN: dict[str, tuple[str, str | None]] = {
    "snapshot": ("get_window_state", None),
    "find": ("get_window_state", None),
    "query": ("get_window_state", None),
    "click": ("click", None),
    "double_click": ("double_click", None),
    "right_click": ("right_click", None),
    "set_value": ("set_value", None),
    "type": ("type_text", None),
    "press": ("press_key", None),
    "scroll": ("scroll", None),
    "toggle": ("click", "toggle"),
    "expand": ("click", "expand"),

    "select": ("click", "select"),
    "batch": ("run_steps", None),
    "batch_script": ("run_script", None),
    "launch_app": ("launch_app", None),
    "list_windows": ("list_windows", None),
    "list_apps": ("list_apps", None),
    "verify_state": ("verify_state", None),
    "clipboard_get": ("clipboard_read", None),
    "clipboard_set": ("clipboard_write", None),
    "drag": ("drag", None),
    "zoom": ("zoom", None),
    "move_window": ("set_window_frame", None),
    "resize_window": ("set_window_frame", None),
    "provider.health": ("health_report", None),
    "provider.session": ("get_session", None),
}

READ_VERBS = frozenset({"get", "is"})


_MODIFIERS = ("ctrl", "shift", "alt", "win", "meta")
_KEY_ALIASES = {
    "enter": "return", "return": "return", "esc": "escape", "escape": "escape",
    "del": "delete", "delete": "delete", "backspace": "backspace", "bs": "backspace",
    "space": "space", "tab": "tab", "up": "up", "down": "down", "left": "left", "right": "right",
    "pageup": "pageup", "pagedown": "pagedown", "home": "home", "end": "end",
}


class _Missing(Exception):
    """参数不全（转成 invalid_args 回执，不冒泡）。"""


def _rect(rect: Any) -> tuple[float, float, float, float]:
    """rect 支持 "x,y,w,h" 或 [x,y,w,h] 或 {x,y,w,h} → (x1,y1,x2,y2)。"""
    if isinstance(rect, str):
        vals = [float(v) for v in rect.replace("，", ",").split(",") if v.strip()]
    elif isinstance(rect, dict):
        vals = [float(rect.get(k, 0)) for k in ("x", "y", "w", "h")]
    elif isinstance(rect, (list, tuple)):
        vals = [float(v) for v in rect]
    else:
        raise _Missing("zoom 需要 rect（'x,y,w,h' 或 [x,y,w,h]）")
    if len(vals) != 4:
        raise _Missing("zoom 的 rect 需要 4 个数（x,y,w,h）")
    x, y, w, h = vals
    return x, y, x + w, y + h

# 页面动词 → cua browser 工具 + 允许透传的参数（别的键一律不传，避免 schema 报错）
PAGE_MAP: dict[str, tuple[str, tuple[str, ...]]] = {
    "page_prepare": ("browser_prepare", ("allow_launch", "profile", "strategy", "pid", "window_id", "delivery_mode")),
    "page_state": ("get_browser_state", ("pid", "window_id", "target_id", "tab_id", "query", "snapshot_format", "scope_ref", "include_screenshot")),
    "page_navigate": ("browser_navigate", ("target_id", "tab_id", "url")),
    "page_click_at": ("browser_click", ("target_id", "tab_id", "x", "y", "delivery_mode", "input_route")),
    "page_click": ("browser_click", ("target_id", "tab_id", "ref", "x", "y", "delivery_mode", "input_route")),
    "page_type": ("browser_type", ("target_id", "tab_id", "ref", "text", "mode", "replace")),
    "page_select": ("browser_select", ("target_id", "tab_id", "ref", "value", "label")),
    "page_upload": ("browser_set_input_files", ("target_id", "tab_id", "ref", "files")),
    "page_pointer": ("browser_pointer", ("target_id", "tab_id", "action", "x", "y", "to_x", "to_y", "ref", "destination_ref", "delta_x", "delta_y")),
    "page_dialog": ("browser_dialog", ("target_id", "tab_id", "action", "dialog_id", "prompt_text")),
    "page_download": ("browser_download", ("target_id", "tab_id", "ref", "destination_root")),
}



    # 上游 browser_prepare 认的三个 strategy.kind（从驱动二进制里核出来的，不是猜的）
STRATEGY_KINDS: frozenset[str] = frozenset({"existing_profile", "isolated_new", "isolated_named"})


def _strategy(args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """把 strategy 归一成上游要的对象；不合法就返回 (None, 错误原文)。

    上游只吃对象 `{"kind": ...}`（字符串会被 schema 拒，报成 cua 退出码 1 ——
    报错信息里那句 `strategy.kind=existing_profile` 才是唯一线索，
    当初就是这么卡住的）。这里当场归一/拒绝，别让它流到上游。
    """
    raw = args.get("strategy")
    if raw is None:
        return None, None
    if isinstance(raw, dict):
        kind = raw.get("kind")
        if kind is not None and kind not in STRATEGY_KINDS:
            return None, (
                f"strategy.kind={kind!r} 不存在；合法值：{sorted(STRATEGY_KINDS)}"
            )
        return raw, None
    if isinstance(raw, str):
        value = raw.strip()
        if value in STRATEGY_KINDS:
            return {"kind": value}, None      # 字符串就是 kind 的简写，同一个概念，不是第二套叫法
        return None, (
            f"strategy={value!r} 不是合法的 strategy.kind；"
            f"合法值：{sorted(STRATEGY_KINDS)}，也可以直接给对象 {{\"kind\": \"existing_profile\"}}"
        )
    return None, f"strategy 必须是对象或 kind 字符串，收到 {type(raw).__name__}"



class CuaDriverProvider(CliProvider):
    name = "cua"
    # binding 不在其中：它从来不是锚点。历史上文档把它写成 page_* 的必需参数，
    # 结果每次都被当 ref 去 AnchorStore 里解析 → stale_ref。
    ref_fields_ = ("ref", "target", "from", "to")

    def __init__(
        self,
        exe: str,
        registry: Registry | None = None,
        socket: str | None = None,
        timeout_s: float = 90.0,
        session: str = "desktop-verbs",
    ) -> None:
        super().__init__(exe, timeout_s)
        self._registry = registry or load_registry()
        self.socket = socket
        # 默认标签按进程隔离；恢复必须使用请求中实际的session，不能只轮换此默认值。
        self._session_base = session
        self.session = f"{session}-{os.getpid()}"
        self._session_seq = 0
        self._pids: dict[str, int] = {}
        self._window_pids: dict[int, int] = {}
        self._frames: dict[int, dict[str, float]] = {}
        self._session_ready = False
        self._invalid_tokens: set[str] = set()
        self._tokens_by_session: dict[str, set[str]] = {}
        self.recovery_version_sessions: set[str] = set()
        self.session_generations: dict[str, int] = {}

    # ---------- 能力 ----------
    def capabilities(self) -> set[str]:
        return set(VERB_PLAN) | set(PAGE_MAP) | READ_VERBS

    def health(self) -> dict[str, Any]:
        try:
            payload = self.run_json(self._argv("health_report", {}), timeout_s=25)
        except CliError as exc:
            raise VerbError("provider_unavailable", f"cua-driver health_report 失败：{exc}", provider=self.name) from exc
        return payload.get("data", payload)

    # ---------- 主入口 ----------
    def _rotate_session(self) -> None:
        self._session_seq += 1
        self.session = f"{self._session_base}-{os.getpid()}-s{self._session_seq}"
        self._session_ready = False
        self._pids.clear()
        self._window_pids.clear()
        self._frames.clear()

    def _prime_screenshot(self, args: dict[str, Any]) -> None:
        """zoom 从「最近一次读过窗口的截图」里裁剪；没读过会报 screenshot_context_missing。"""
        w = args.get("window_id") or args.get("window")
        if w is None:
            return
        cwid = _int_window(w)
        pid = args.get("pid") or self.pid_for_window(cwid)
        payload = {"window_id": cwid, "session": str(args.get("session") or self.session),
                   "include_screenshot": True, "tree_format": "elements"}
        if pid:
            payload["pid"] = int(pid)
        try:
            self.run_json(self._argv("get_window_state", payload), timeout_s=90)
        except CliError:
            pass

    def _ensure_session(self) -> None:
        """Confirm default lifecycle startup; exact per-call sessions recover separately."""
        if self._session_ready:
            return
        for _ in range(3):
            try:
                env = self.run_json(self._argv("start_session", {"session": self.session}), timeout_s=25)
            except CliError as exc:
                raise VerbError("provider_unavailable", "CUA会话启动失败，未执行动作", auto_retry=False, upstream=str(exc)) from exc
            if env.get("active") is True or env.get("state") == "active":
                self._session_ready = True
                return
            if env.get("code") == "session_unavailable":
                self._rotate_session()
                continue
            raise VerbError("provider_unavailable", "CUA会话启动未得到active确认，未执行动作", auto_retry=False)
        raise VerbError("provider_unavailable", "CUA会话启动重试耗尽，未执行动作", auto_retry=False)

    @staticmethod
    def _session_lost(env: dict[str, Any]) -> bool:
        error = env.get("error")
        code = env.get("code") or (error.get("code") if isinstance(error, dict) else "")
        return code in {"session_not_started", "session_unavailable", "session_ended"}

    def _invalidate_session_tokens(self, session: str) -> None:
        self.session_generations[session] = self.session_generations.get(session, 0) + 1
        self._invalid_tokens.update(self._tokens_by_session.pop(session, set()))
        self.recovery_version_sessions.add(session)
        self._pids.clear()
        self._window_pids.clear()
        self._frames.clear()

    def _start_exact_session(self, session: str) -> None:
        env = self.run_json(self._argv("start_session", {"session": session}), timeout_s=25)
        if not (env.get("active") is True or env.get("state") == "active"):
            raise CliError("provider_unavailable: lifecycle session could not be started")

    def _invoke_session(self, tool: str, payload: dict[str, Any], *, safe_read: bool, timeout_s: float | None = None) -> dict[str, Any]:
        """Recover reads only; never replay a dispatched action after reply loss."""
        session = str(payload.get("session") or self.session)
        token = payload.get("element_token") or payload.get("ref")
        if token and str(token) in self._invalid_tokens:
            raise VerbError("stale_ref", "provider会话已重建；旧ref不可复用，请重新snapshot", auto_retry=False)
        if token or session in self._tokens_by_session:
            status: dict[str, Any] = {}
            try:
                status = self.run_json(self._argv("get_session", {"session": session}), timeout_s=25)
                lost = self._session_lost(status)
            except CliError as exc:
                if "session has ended" not in str(exc):
                    raise
                lost = True
            if lost:
                self._invalidate_session_tokens(session)
                self._start_exact_session(session)
                if token:
                    raise VerbError("stale_ref", "provider会话已结束或重启；旧ref拒绝执行，请重新snapshot", auto_retry=False)
            elif status.get("state") != "active" and status.get("active") is not True:
                raise VerbError("provider_unavailable", "CUA会话状态无法确认，未执行动作", auto_retry=False)
        try:
            env = self.run_json(self._argv(tool, payload), timeout_s=timeout_s)
        except CliError as exc:
            if "session has ended" not in str(exc):
                if not safe_read:
                    raise VerbError("provider_unavailable", "动作回执未确认；可能已执行，禁止自动重试。请先独立读回。", auto_retry=False, retry="unsafe", upstream=str(exc)) from exc
                raise
            self._invalidate_session_tokens(session)
            self._start_exact_session(session)
            if not safe_read:
                raise VerbError("provider_unavailable", "动作期间会话失效；未重发动作，请独立读回后决定。", auto_retry=False, retry="unsafe") from exc
            env = self.run_json(self._argv(tool, payload), timeout_s=timeout_s)
        if self._session_lost(env):
            self._invalidate_session_tokens(session)
            self._start_exact_session(session)
            if not safe_read:
                raise VerbError("provider_unavailable", "会话失效，动作未重发；请重新snapshot并确认状态", auto_retry=False, retry="unsafe")
            env = self.run_json(self._argv(tool, payload), timeout_s=timeout_s)
        tokens = {str(e.get("element_token")) for e in env.get("elements", []) if isinstance(e, dict) and e.get("element_token")}
        if tokens:
            self._tokens_by_session.setdefault(session, set()).update(tokens)
            self._invalid_tokens.difference_update(tokens)
        if tool == "get_browser_state":
            page_tokens = {str(e.handle) for e in _page_elements(env)}
            self._tokens_by_session.setdefault(session, set()).update(page_tokens)
            self._invalid_tokens.difference_update(page_tokens)
        return env

    def call(self, verb: str, args: dict[str, Any]) -> ProviderResult:
        if verb not in READ_VERBS:
            self._ensure_session()
        if verb in READ_VERBS:
            return self._read(verb, args)
        if verb in PAGE_MAP:
            return self._page(verb, args)
        plan = VERB_PLAN.get(verb)
        if plan is None:
            return ProviderResult.fail(f"ACTION_NOT_SUPPORTED: {verb} 在 cua-driver 无对应实现")
        tool, action = plan
        if verb in ("zoom", "drag"):
            self._prime_screenshot(args)
        try:
            payload = self._translate(verb, tool, action, args)
        except _Missing as exc:
            return ProviderResult.fail(f"invalid_args: {exc}")
        try:
            env = self._invoke_session(tool, payload, safe_read=verb in {"snapshot", "find", "query", "list_windows", "list_apps", "provider.health", "provider.session"})
        except CliError as exc:
            return ProviderResult.fail(str(exc))
        if env.get("refusal"):
            refusal = env["refusal"]
            code = str(refusal.get("code") or "")
            return ProviderResult.fail(
                f"{code}: {refusal.get('message', '')}", retryable="stale" in code
            )
        result = self._envelope(env)
        if result.ok and isinstance(result.data, dict) and result.data.get("code"):
            return ProviderResult.fail(f"{result.data['code']}: {result.data.get('reason') or result.data.get('hint') or ''}")
        if result.ok and verb in ("snapshot", "find", "query"):
            result.elements = _elements(env, verb, args)
            result.data = {
                **(result.data or {}),
                **{key: env[key] for key in (
                    "total_element_count", "returned_element_count", "elements_complete",
                    "truncated", "truncation_reason", "nodes_visited", "nodes_pending",
                    "snapshot_id",
                ) if key in env},
            }
        if result.ok and verb == "zoom":
            result.data = _save_zoom(result.data)
        if result.ok and verb in ("click", "toggle", "expand", "collapse", "select"):
            # cua 自己会说 effect 是否可验证，如实带出去
            if env.get("effect"):
                result.data = {**(result.data or {}), "effect": env.get("effect"), "route": env.get("route")}
        if result.ok and isinstance(result.data, dict) and env.get("effect"):
            result.data = {**result.data, "effect": env.get("effect"), "route": env.get("route"), "delivery": env.get("delivery")}
        return result

    # ---------- 页面动词 ----------
    def _page(self, verb: str, args: dict[str, Any]) -> ProviderResult:
        tool, allowed = PAGE_MAP[verb]
        if verb == "page_prepare":
            strategy, why_bad = _strategy(args)
            if why_bad:
                return ProviderResult.fail(f"invalid_args: {why_bad}")
            if strategy is not None:
                args = {**args, "strategy": strategy}
                # 上游：strategy=existing_profile 要求精确的 window_id 审批锚点
                if strategy.get("kind") == "existing_profile" and args.get("window_id") is None:
                    return ProviderResult.fail(
                        "invalid_args: strategy=existing_profile 必须带精确的 window_id"
                        "（上游要一个审批锚点，光给 pid 附着不上）"
                    )
        payload: dict[str, Any] = {"session": str(args.get("session") or self.session)}
        for k in allowed:
            v = args.get(k)
            if v is None:
                continue
            if k == "window_id":
                v = _int_window(v)     # ad 的 w-68728 ↔ driver 的 68728
            elif k == "pid":
                v = int(v)
            payload[k] = v
        if verb == "page_upload" and args.get("paths") is not None:
            payload["files"] = list(args["paths"])
        handle = (args.get("_handles") or {}).get("ref")
        if handle and verb in ("page_click", "page_type", "page_select", "page_upload", "page_download", "page_pointer"):
            payload["ref"] = str(handle)
            payload.pop("paths", None)
        try:
            env = self._invoke_session(tool, payload, safe_read=verb == "page_state", timeout_s=120)
        except CliError as exc:
            return ProviderResult.fail(str(exc))
        if env.get("refusal"):
            r = env["refusal"]
            return ProviderResult.fail(f"{r.get('code')}: {r.get('message','')}", retryable="stale" in str(r.get("code")))
        result = self._envelope(env)
        if verb == "page_state" and result.ok:
            result.elements = _page_elements(env)
            result.data = {**(result.data or {}), "url": env.get("url"), "snapshot_id": env.get("snapshot_id")}
        return result

    # ---------- get / is：读一次窗口，按 token 取属性 ----------
    def _read(self, verb: str, args: dict[str, Any]) -> ProviderResult:
        handle = (args.get("_handles") or {}).get("ref")
        if not handle:
            return ProviderResult.fail("invalid_args: get/is 需要 ref（没有 ref 就没有要读的元素）")
        if str(handle) in self._invalid_tokens:
            raise VerbError("stale_ref", "provider会话已重建；旧ref不可复用", auto_retry=False)
        scope = {k: args[k] for k in ("pid", "window_id", "app", "session") if args.get(k)}
        try:
            payload = self._translate("snapshot", "get_window_state", None, scope)
            session = str(payload["session"])
            try:
                status = self.run_json(self._argv("get_session", {"session": session}), timeout_s=25)
                lost = self._session_lost(status)
            except CliError as exc:
                if "session has ended" not in str(exc):
                    raise
                lost = True
            if lost:
                self._invalidate_session_tokens(session)
                self._start_exact_session(session)
                raise VerbError("stale_ref", "provider会话已结束或重启，请重新snapshot", auto_retry=False)
            env = self._invoke_session("get_window_state", payload, safe_read=True)
            if str(handle) in self._invalid_tokens:
                raise VerbError("stale_ref", "读取期间provider会话重建，请重新snapshot", auto_retry=False)
        except CliError as exc:
            return ProviderResult.fail(str(exc))
        prop = str(args.get("property") or args.get("state") or "value")
        for e in env.get("elements") or []:
            if str(e.get("element_token")) == str(handle):
                val = e.get(prop, e.get("value"))
                return ProviderResult(ok=True, data={"property": prop, "ref": str(handle), "value": val, "result": val})
        return ProviderResult.fail(f"stale_ref: 该 token 不在本次读取里（{handle}）", retryable=True)

    # ---------- 参数翻译 ----------
    def _translate(self, verb: str, tool: str, action: str | None, args: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        w = args.get("window_id") or args.get("window")
        if w is not None:
            out["window_id"] = _int_window(w)
            # cua 的 get_window_state 同时要 pid 和它自己的整数 window_id
            if not args.get("pid") and not args.get("app"):
                pid = self.pid_for_window(out["window_id"])
                if pid:
                    out["pid"] = pid
        if args.get("pid"):
            out["pid"] = int(args["pid"])
        elif args.get("app"):
            pid = self.pid_for(str(args["app"]))
            if pid:
                out["pid"] = pid
        out["session"] = str(args.get("session") or self.session)

        handle = (args.get("_handles") or {}).get("ref") or args.get("_handle")
        if handle and verb not in (
            "snapshot", "find", "query", "batch", "batch_script", "launch_app", "list_windows", "list_apps",
        ):
            out["element_token"] = str(handle)
            if args.get("capture_id"):
                out["capture_id"] = str(args["capture_id"])
        if tool == "get_window_state":
            out["tree_format"] = "elements"
            out["include_screenshot"] = False
            if verb == "query" and args.get("query"):
                out["query"] = str(args["query"])
            for key in ("max_elements", "max_depth"):
                if args.get(key) is not None:
                    out[key] = int(args[key])
        if action:
            out["action"] = action
        if verb == "set_value":
            out["value"] = str(args.get("value", ""))
        if verb == "type":
            out["text"] = str(args.get("text", ""))
            # 调用方显式要前台时才升（cua 的 delivery_mode 是「显式升级」，不许预判）
            if args.get("foreground"):
                out["delivery_mode"] = "foreground"
        if verb == "scroll":
            if (args.get("x") is None) != (args.get("y") is None):
                raise _Missing("scroll 的 x/y 必须成对提供，坐标使用目标窗口截图像素")
            if args.get("x") is not None:
                out["x"] = float(args["x"])
                out["y"] = float(args["y"])
            if args.get("by") is not None:
                out["by"] = str(args["by"])
            if args.get("foreground"):
                out["delivery_mode"] = "foreground"
            if args.get("direction") is not None:
                out["direction"] = str(args["direction"])
            if args.get("amount") is not None:
                out["amount"] = int(args["amount"])
        if verb == "press":
            # cua 的 press_key 只吃「一个键 + 修饰键数组」，不吃 "ctrl+v" 这种字符串
            # （原样传会回 invalid_arguments: unknown argument keys）
            combo = str(args.get("combo") or args.get("keys") or "")
            parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
            mods = [p for p in parts if p in _MODIFIERS]
            keys = [p for p in parts if p not in _MODIFIERS]
            if len(keys) != 1:
                raise _Missing(f"press 的 combo 只能是「修饰键 + 一个键」，收到 {combo!r}")
            out["key"] = _KEY_ALIASES.get(keys[0], keys[0])
            if mods:
                out["modifiers"] = mods
            if args.get("pid") is not None:
                out["pid"] = int(args["pid"])
            if args.get("window_id") is not None:
                out["window_id"] = _int_window(args["window_id"])
            if args.get("foreground"):
                out["delivery_mode"] = "foreground"
        if verb == "batch":
            out["steps"] = args.get("steps") or []
            if args.get("observe") is not None:
                out["observe"] = args.get("observe")
        if verb == "batch_script":
            out["script"] = str(args.get("script") or "")
        if verb == "verify_state":
            for key in ("expect", "timeout_ms", "stable_samples", "include_screenshot"):
                if args.get(key) is not None:
                    out[key] = args[key]
        if verb == "drag":
            for k in ("from_x", "from_y", "to_x", "to_y"):
                if args.get(k) is None:
                    raise _Missing(f"drag 需要 {k}（cua 的 drag 只吃窗口内像素坐标）")
                out[k] = float(args[k])
            if args.get("duration"):
                out["duration_ms"] = int(args["duration"])
            if args.get("button"):
                out["button"] = str(args["button"])
        if verb == "zoom":
            x1, y1, x2, y2 = _rect(args.get("rect"))
            out.update({"x1": x1, "y1": y1, "x2": x2, "y2": y2})
        if verb in ("move_window", "resize_window"):
            frame = self._window_frame(out.get("window_id"))
            for k in ("x", "y", "width", "height"):
                out[k] = float(frame.get(k, 0))
            if verb == "move_window":
                if args.get("x") is not None:
                    out["x"] = float(args["x"])
                if args.get("y") is not None:
                    out["y"] = float(args["y"])
            else:
                w = args.get("w", args.get("width"))
                h = args.get("h", args.get("height"))
                if w is not None:
                    out["width"] = float(w)
                if h is not None:
                    out["height"] = float(h)
        if verb == "clipboard_set":
            kind = str(args.get("type") or "text").lower()
            val = str(args.get("value") or "")
            if kind == "image":
                out["image_path"] = val
            elif kind in ("file", "file_url", "file-url"):
                out["file_path"] = val
            else:
                out["text"] = val
        if verb == "clipboard_get" and str(args.get("type") or "") == "text":
            out["include_text"] = True
        if verb == "launch_app":
            out["name"] = str(args.get("app") or args.get("name") or "")
            if args.get("args"):
                out["args"] = list(args["args"])
        return {k: v for k, v in out.items() if v is not None}

    def _window_frame(self, cwid: Any) -> dict[str, float]:
        """set_window_frame 要一次给全 x/y/width/height：缺的那半从 list_windows 读。"""
        if cwid is None:
            return {}
        key = int(cwid)
        if key not in self._frames:
            try:
                env = self.run_json(self._argv("list_windows", {"session": self.session}), timeout_s=25)
            except CliError:
                return {}
            for lst in _iter_lists(env):
                for item in lst:
                    if isinstance(item, dict) and int(item.get("window_id", -1)) == key:
                        # cua 的 list_windows 是**扁平**字段（x/y/width/height），不像 ad 套 bounds
                        b = item.get("bounds") or item
                        self._frames[key] = {
                            "x": float(b.get("x", 0)), "y": float(b.get("y", 0)),
                            "width": float(b.get("width", 0)), "height": float(b.get("height", 0)),
                        }
            self._frames.setdefault(key, {})
        return self._frames[key]

    def pid_for_window(self, cwid: int) -> int | None:
        """按 driver 的整数 window_id 反查 pid（list_windows 里两者都有）。"""
        if cwid in self._window_pids:
            return self._window_pids[cwid]
        try:
            env = self.run_json(self._argv("list_windows", {"session": self.session}), timeout_s=25)
        except CliError:
            return None
        for item in _first_dict_list(env, ("windows", "apps")):
            if int(item.get("window_id", -1)) == int(cwid) and item.get("pid"):
                self._window_pids[cwid] = int(item["pid"])
                return int(item["pid"])
        for lst in _iter_lists(env):
            for item in lst:
                if isinstance(item, dict) and int(item.get("window_id", -1)) == int(cwid) and item.get("pid"):
                    self._window_pids[cwid] = int(item["pid"])
                    return int(item["pid"])
        return None

    def pid_for(self, app: str) -> int | None:
        key = app.lower()
        if key in self._pids:
            return self._pids[key]
        try:
            env = self.run_json(self._argv("list_apps", {"session": self.session}), timeout_s=25)
        except CliError:
            return None
        for a in _first_dict_list(env, ("apps", "windows")):
            name = str(a.get("name") or a.get("app_name") or "").lower()
            if name == key or name.split(".")[0] == key.split(".")[0]:
                pid = a.get("pid")
                if pid:
                    self._pids[key] = int(pid)
                    return int(pid)
        return None

    # ---------- argv ----------
    def _argv(self, tool: str, args: dict[str, Any]) -> list[str]:
        argv = ["call", tool]
        if args:
            argv.append(json.dumps(args, ensure_ascii=False))
        if self.socket:
            argv += ["--socket", self.socket]
        return argv


def _save_zoom(data: dict[str, Any] | None) -> dict[str, Any]:
    """zoom 回的是 base64 图：落盘，回执只留路径和尺寸（别把几 MB 塞进回执）。"""
    import base64
    import pathlib
    import time

    data = data or {}
    b64 = data.get("screenshot_png_b64") or data.get("image_b64") or ""
    meta = {k: v for k, v in data.items() if k not in ("screenshot_png_b64", "image_b64")}
    if not b64:
        return meta
    fmt = str(data.get("format") or "png").lower()
    out_dir = pathlib.Path(__file__).resolve().parent.parent.parent / ".state" / "zooms"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"zoom-{int(time.time() * 1000)}.{fmt}"
    try:
        path.write_bytes(base64.b64decode(b64))
    except Exception:  # noqa: BLE001
        return meta
    meta.update({"path": str(path), "bytes": path.stat().st_size})
    return meta


def _page_elements(env: dict[str, Any]) -> list[ElementRecord]:
    """Normalize browser refs, adding a stable ordinal for same-name siblings."""
    out: list[ElementRecord] = []
    raw_refs = env.get("refs") or env.get("content_refs") or []
    if not isinstance(raw_refs, list):
        return out
    totals: dict[tuple[str, str, tuple[str, ...]], int] = {}
    for r in raw_refs:
        if not isinstance(r, dict):
            continue
        role = str(r.get("node") or r.get("role") or r.get("type") or "node")
        name = r.get("label")
        if name is None:
            name = r.get("name")
        if name is None:
            name = r.get("text") or r.get("value") or ""
        frame = r.get("frame")
        if isinstance(frame, dict):
            parent_path = tuple(str(frame.get(k)) for k in ("id", "name") if frame.get(k))
        elif frame:
            parent_path = (f"frame:{frame}",)
        else:
            parent_path = ()
        key = (role, str(name), parent_path)
        totals[key] = totals.get(key, 0) + 1
    seen: dict[tuple[str, str, tuple[str, ...]], int] = {}
    for r in raw_refs:
        if not isinstance(r, dict):
            continue
        ref = r.get("ref") or r.get("element_token") or r.get("token")
        if not ref:
            continue
        role = str(r.get("node") or r.get("role") or r.get("type") or "node")
        name = r.get("label")
        if name is None:
            name = r.get("name")
        if name is None:
            name = r.get("text") or r.get("value") or ""
        frame = r.get("frame")
        if isinstance(frame, dict):
            parent_path = tuple(str(frame.get(k)) for k in ("id", "name") if frame.get(k))
        elif frame:
            parent_path = (f"frame:{frame}",)
        else:
            parent_path = ()
        key = (role, str(name), parent_path)
        if totals.get(key, 0) > 1:
            ordinal = seen.get(key, 0)
            seen[key] = ordinal + 1
            parent_path = (*parent_path, f"sibling:{ordinal}")
        out.append(ElementRecord(handle=str(ref), role=role, name=str(name), parent_path=parent_path))
    return out


def _int_window(w: Any) -> int:
    """ad 的 ``w-657364`` 与本 driver 的 ``657364`` 是同一个窗口。"""
    s = str(w)
    if s.startswith("w-"):
        s = s[2:]
    return int(s)


def _iter_lists(o: Any) -> Iterator[list]:
    if isinstance(o, list):
        yield o
        for v in o:
            yield from _iter_lists(v)
    elif isinstance(o, dict):
        for v in o.values():
            yield from _iter_lists(v)


def _first_dict_list(env: dict[str, Any], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    for k in keys:
        val = env.get(k)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return val
    for lst in _iter_lists(env):
        if lst and isinstance(lst[0], dict) and ("pid" in lst[0] or "element_token" in lst[0]):
            return lst
    return []


ROLE_MAP = {
    "CheckBox": "checkbox",
    "RadioButton": "radiobutton",
    "ComboBox": "combobox",
    "TreeItem": "treeitem",
    "Tree": "tree",
    "Edit": "textfield",
    "Button": "button",
    "Text": "text",
    "MenuItem": "menuitem",
    "List": "list",
    "ListItem": "listitem",
    "Window": "window",
    "Document": "document",
}


def _elements(env: dict[str, Any], verb: str, args: dict[str, Any]) -> list[ElementRecord]:
    """get_window_state 的 elements → ElementRecord（handle = element_token）。"""
    out: list[ElementRecord] = []
    sibling_counts: dict[tuple[str, str, int], int] = {}
    sibling_totals: dict[tuple[str, str, int], int] = {}
    for item in env.get("elements") or []:
        item_role = str(item.get("role") or "unknown")
        item_name = str(item.get("label") or item.get("name") or "")
        key = (ROLE_MAP.get(item_role, item_role.lower()), item_name.casefold(), int(item.get("depth") or 0))
        sibling_totals[key] = sibling_totals.get(key, 0) + 1
    role_wanted = str(args.get("role") or "").lower()
    name_wanted = str(args.get("name") or "").lower()
    text_wanted = str(args.get("text") or (args.get("query") if verb != "query" else "") or "").lower()
    for e in env.get("elements") or []:
        token = e.get("element_token")
        if not token:
            continue
        role = str(e.get("role") or "unknown")
        label = str(e.get("label") or e.get("name") or "")
        if verb in ("find", "query"):
            if role_wanted and role.lower() != role_wanted:
                continue
            if name_wanted and name_wanted not in label.lower():
                continue
            if text_wanted and text_wanted not in label.lower():
                continue
        frame = e.get("frame") or {}
        bounds = None
        if frame:
            bounds = (int(frame.get("x", 0)), int(frame.get("y", 0)), int(frame.get("w", 0)), int(frame.get("h", 0)))
        depth = int(e.get("depth") or 0)
        sibling_key = (ROLE_MAP.get(role, role.lower()), label.casefold(), depth)
        sibling_index = sibling_counts.get(sibling_key, 0)
        sibling_counts[sibling_key] = sibling_index + 1
        parent_path = (("depth%d" % depth,) if depth else ())
        if sibling_totals[sibling_key] > 1:
            parent_path += (f"sibling:{sibling_index}",)
        out.append(
            ElementRecord(
                handle=str(token),
                role=ROLE_MAP.get(role, role.lower()),
                name=label,
                value=str(e.get("value") or ""),
                bounds=bounds,
                parent_path=parent_path,
                states={str(a): True for a in (e.get("actions") or [])},
            )
        )
    return out
