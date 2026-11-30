"""provider: agent-desktop（UIA 语义，Apache-2.0）。

只做「动词 → argv」的翻译与 JSON 解析；ref 的解析不在这里（adapter 负责，
provider 拿到的是它自己的句柄 @<snapshot>:eN）。

参数核对状态（本文件顶部的两个集合是唯一说明）：
- ``_VERIFIED``：CLI flag 已在本机核对过（help/实跑）
- ``_ASSUMED``：命令存在且按位置参数工作，flag 细节待 P2 核对
- 其余动词一律返回 unsupported_action，避免"猜参数"跑出错误结果
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable, Sequence

from ..errors import VerbError
from ..provider import ProviderResult
from ..ref import ElementRecord
from ..registry import Registry, load_registry
from .base import CliError, CliProvider

# 已核对 flag 的动词
def _data_list(env: dict[str, Any]) -> list[dict[str, Any]]:
    data = env.get("data", env)
    if isinstance(data, dict):
        for key in ("value", "windows", "apps"):
            if isinstance(data.get(key), list):
                return data[key]
        if data.get("_truncated") and isinstance(data.get("sample"), list):
            return data["sample"]
    if isinstance(data, list):
        return data
    return []


_VERIFIED = frozenset(
    {
        "snapshot", "find", "query", "screenshot", "click", "set_value", "type",
        "press", "click_at", "list_apps", "list_windows", "list_displays", "wait",
        "status", "permissions", "skills", "get", "is", "clear", "select",
        "clipboard_get", "clipboard_set", "clipboard_clear", "focus_window", "launch_app",
        "close_app",
        "session_start", "session_end", "trace_export", "batch", "cursor_overlay",
        "list_notifications", "dismiss_notification", "dismiss_all_notifications", "notification_action",
        "move_window", "resize_window", "minimize", "maximize", "restore", "list_surfaces",
        "open_system_surface", "drag", "provider.health", "provider.session",
        "key_down", "key_up",
    }
)

# 命令存在、按 <REF> 位置参数工作，附加 flag 待核对
_ASSUMED = frozenset(
    {"double_click", "right_click", "hover", "toggle", "check", "uncheck", "expand", "collapse", "scroll_to"}
)

# 物理按键动词：不带 scope 时上游走**全局按键**（回执 data.action = "press"），按键落到
# 当前前台窗口；给了 --app/--window-id 才是定向投递（data.action = "press_key"）。
# 实测：目标窗口 is_focused=false、前台是别的窗口时，press --window-id 照样把键送进去，
# 所以定向路径不依赖焦点，只有无 scope 的那条会打到别人身上（实测）。
_PHYSICAL_VERBS = frozenset({"press"})
_NOTIFICATION_VERBS = frozenset({
    "list_notifications", "dismiss_notification", "dismiss_all_notifications", "notification_action",
})

AD_COMMAND = {
    "snapshot": "snapshot",
    "find": "find",
    "query": "find",
    "screenshot": "screenshot",
    "click": "click",
    "click_at": "mouse-click",
    "double_click": "double-click",
    "right_click": "right-click",
    "hover": "hover",
    "set_value": "set-value",
    "type": "type",
    "press": "press",
    "clear": "set-value",
    "select": "select",
    "toggle": "toggle",
    "check": "check",
    "uncheck": "uncheck",
    "expand": "expand",
    "collapse": "collapse",
    "scroll_to": "scroll-to",
    "get": "get",
    "is": "is",
    "list_apps": "list-apps",
    "list_windows": "list-windows",
    "list_displays": "list-displays",
    "wait": "wait",
    "status": "status",
    "permissions": "permissions",
    "skills": "skills",
}


def _bounds(node: dict[str, Any]) -> tuple[int, int, int, int] | None:
    b = node.get("bounds") or {}
    try:
        return (int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"]))
    except (KeyError, TypeError, ValueError):
        return None


def _path_roles(path: Sequence[str] | None) -> tuple[str, ...]:
    """``["window:Hermes","group:Hermes",…]`` → ``("window","group",…)``。"""
    if not path:
        return ()
    return tuple(item.split(":", 1)[0] for item in path)


def _walk_tree(node: dict[str, Any], parent: tuple[str, ...] = (), depth: int = 0) -> list[ElementRecord]:
    """深度优先收集带 ref_id 的节点；parent_path 只取祖先的 role 序列（稳定）。"""
    out: list[ElementRecord] = []
    ref_id = node.get("ref_id")
    if ref_id:
        out.append(
            ElementRecord(
                handle=ref_id,
                role=str(node.get("role") or node.get("subrole") or "unknown"),
                name=str(node.get("name") or ""),
                value=str(node.get("value") or ""),
                bounds=_bounds(node),
                parent_path=parent,
                states={s: True for s in (node.get("states") or [])},
            )
        )
    child_parent = parent + (str(node.get("role") or "node"),) if ref_id else parent
    for child in node.get("children") or []:
        if isinstance(child, dict):
            out.extend(_walk_tree(child, child_parent, depth + 1))
    return out


def _from_matches(matches: Sequence[dict[str, Any]]) -> list[ElementRecord]:
    out: list[ElementRecord] = []
    for m in matches:
        if not isinstance(m, dict) or not m.get("ref_id"):
            continue
        out.append(
            ElementRecord(
                handle=str(m["ref_id"]),
                role=str(m.get("role") or "unknown"),
                name=str(m.get("name") or ""),
                value=str(m.get("value") or ""),
                bounds=_bounds(m),
                parent_path=_path_roles(m.get("path")),
                states={s: True for s in (m.get("states") or [])},
            )
        )
    return out


class AgentDesktopProvider(CliProvider):
    name = "ad"
    ref_fields_ = ("ref", "target", "from", "to")

    def __init__(self, exe: str, registry: Registry | None = None, timeout_s: float = 60.0, headed: bool = False) -> None:
        super().__init__(exe, timeout_s)
        self._registry = registry or load_registry()
        self.headed = headed

    # ---------- 能力 ----------
    def capabilities(self) -> set[str]:
        declared = {v.id for v in self._registry.implemented_by("ad")}
        return declared & (_VERIFIED | _ASSUMED)

    def health(self) -> dict[str, Any]:
        try:
            payload = self.run_json(["status"], timeout_s=20)
        except CliError as exc:
            raise VerbError("provider_unavailable", f"agent-desktop status 失败：{exc}", provider=self.name) from exc
        if payload.get("ok") is False:
            raise VerbError("provider_unavailable", "agent-desktop status 报错", provider=self.name, raw=payload)
        data = payload.get("data", payload)
        return data if isinstance(data, dict) else {"raw": data}

    # ---------- 主入口 ----------
    def _app_for_window(self, window_id: str) -> str | None:
        try:
            env = self.run_json(["list-windows"], timeout_s=25)
        except CliError:
            return None
        for w in _data_list(env):
            if w.get("id") == window_id:
                return str(w.get("app_name") or "") or None
        return None

    def _focused_window(self) -> dict[str, Any] | None:
        try:
            env = self.run_json(["list-windows"], timeout_s=25)
        except CliError:
            return None
        for w in _data_list(env):
            if w.get("is_focused"):
                return w
        return None

    def _foreground_guard(self, verb: str, args: dict[str, Any]) -> ProviderResult | None:
        """物理按键前的落点校验。

        判据只看「上游会不会把键交给当前前台窗口」，不看 headed：
        - 无 scope → 全局按键，落点是当前前台窗口。没有目标可比对，因此**不给**它猜：
          要当前前台就显式 ``foreground=true``，否则报 needs_foreground 并说清该给哪个参数。
        - 有 scope → 定向投递（--app/--window-id），不依赖焦点（实测目标 is_focused=false 也能送进去）。
        - 有 scope 且 headed → 上游会先把目标窗口抬到前台再物理按键；抬不动就落到别处，
          所以先把前台比一遍，不一致直接回 needs_foreground，一次键都不发。
        """
        if verb not in _PHYSICAL_VERBS:
            return None
        app, wid = args.get("app"), args.get("window_id")
        if not app and not wid:
            if args.get("foreground") is True:
                return None
            return ProviderResult.fail(
                "needs_foreground: press 不带 app/window_id 时是全局按键，落点是当前前台窗口，"
                "不是你以为的那个（实测打进了刚弹出的终端）；请给 app 或 window_id 定向，"
                "确实要打当前前台则显式 foreground=true",
                foreground=None,
                hint="pass app/window_id, or foreground=true to target whatever is focused",
            )
        if not self.headed:
            return None
        foc = self._focused_window()
        if foc is None:
            return ProviderResult.fail(
                "needs_foreground: 读不到当前前台窗口，无法确认物理按键的落点",
                target=str(wid or app),
            )
        if wid:
            hit = str(foc.get("id") or "") == str(wid)
        else:
            hit = str(foc.get("app_name") or "").lower() == str(app).lower()
        if not hit:
            return ProviderResult.fail(
                f"needs_foreground: 前台是 {foc.get('app_name')}({foc.get('id')})，"
                f"目标是 {wid or app}；物理按键会打到前台窗口，拒绝发送",
                foreground={"app_name": foc.get("app_name"), "id": foc.get("id"),
                            "title": foc.get("title")},
                target=str(wid or app),
            )
        return None

    def call(self, verb: str, args: dict[str, Any]) -> ProviderResult:
        if verb not in _VERIFIED and verb not in _ASSUMED:
            return ProviderResult.fail(
                f"ACTION_NOT_SUPPORTED: {verb} 在 agent-desktop provider 上未接线（CLI 参数待核对，见 P2）"
            )
        guard = self._foreground_guard(verb, args)
        if guard is not None:
            return guard
        if verb == "list_surfaces" and not args.get("app") and args.get("window_id"):
            resolved = self._app_for_window(str(args["window_id"]))
            if resolved:
                args = {**args, "_resolved_app": resolved}
        builder = _BUILDERS.get(verb)
        if builder is None:
            return ProviderResult.fail(f"ACTION_NOT_SUPPORTED: 缺少 {verb} 的 argv 构造器")
        argv = builder(self, args)
        if args.get("session") and verb not in ("session_start", "session_end"):
            argv = [*argv, "--session", str(args["session"])]
        if argv is None:  # 需要前台但不允许
            return ProviderResult.fail("POLICY_DENIED: 该动作需要前台物理输入（headed），当前配置不允许")
        headed = self.headed or (verb in _NOTIFICATION_VERBS and args.get("foreground") is True)
        if headed:
            argv = [*argv, "--headed"]
        try:
            if verb == "dismiss_all_notifications" and args.get("app") and headed:
                return self._dismiss_all_scoped(args, argv)
            payload = self.run_json(argv)
        except CliError as exc:
            return ProviderResult.fail(str(exc), retryable=None)
        result = self._envelope(payload)
        if result.ok:
            data = result.data
            if verb == "snapshot" and isinstance(data.get("tree"), dict):
                result.elements = _walk_tree(data["tree"])
            elif verb in ("find", "query"):
                result.elements = _from_matches(data.get("matches") or [])
        return result

    def _dismiss_all_scoped(self, args: dict[str, Any], argv: list[str]) -> ProviderResult:
        """Drain an app's virtualized group, never an unfiltered clear-all.

        AD 1.2 captures only currently presented rows. Removing one can reveal
        older collapsed rows. Fresh reads delimit each completed round; an
        error/unknown outcome is never retried and a bounded no-progress check
        prevents looping on a shell that accepted but ignored the operation.
        """
        read_argv = ["list-notifications", "--app", str(args["app"]), "--headed"]
        if args.get("session"):
            read_argv += ["--session", str(args["session"])]
        deadline = time.monotonic() + min(self.timeout_s, 60.0)
        total = 0
        previous = None
        for round_index in range(32):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            listed = self._envelope(self.run_json(read_argv, timeout_s=remaining))
            if not listed.ok:
                return ProviderResult.fail(
                    f"ACTION_FAILED: scoped notification read failed after {total} dismissals; refresh before retry",
                    retryable=False, dismissed_count=total, cause=listed.upstream_error,
                )
            before = listed.data.get("notifications")
            if not isinstance(before, list):
                return ProviderResult.fail("ACTION_FAILED: malformed notification list; no further action", retryable=False)
            if not before:
                return ProviderResult(data={"dismissed_count": total, "remaining_count": 0,
                                            "rounds": round_index, "complete": True})
            identity_set = sorted(json.dumps({k: v for k, v in row.items() if k != "index"},
                                             sort_keys=True, ensure_ascii=False) for row in before)
            if identity_set == previous:
                return ProviderResult.fail(
                    f"ACTION_FAILED: scoped notification group did not progress after {total} reported removals",
                    retryable=False, dismissed_count=total,
                )
            previous = identity_set
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            removed = self._envelope(self.run_json(argv, timeout_s=remaining))
            if not removed.ok:
                # Delivery may be unknown: do not resend this mutation.
                return ProviderResult.fail(
                    f"ACTION_FAILED: scoped notification dismissal stopped after {total} confirmed removals; refresh before retry",
                    retryable=False, dismissed_count=total, cause=removed.upstream_error,
                )
            count = removed.data.get("dismissed_count")
            if not isinstance(count, int) or isinstance(count, bool) or count <= 0 or removed.data.get("failures"):
                return ProviderResult.fail(
                    f"ACTION_FAILED: scoped notification clear incomplete after {total} removals; no automatic retry",
                    retryable=False, dismissed_count=total, partial=removed.data,
                )
            total += count
        return ProviderResult.fail(
            f"ACTION_FAILED: scoped notification clear reached its bound after {total} removals; refresh before retry",
            retryable=False, dismissed_count=total,
        )


# ---------------------------- argv 构造 ----------------------------

def _scope(a: dict[str, Any]) -> list[str]:
    if a.get("window_id"):
        return ["--window-id", str(a["window_id"])]
    if a.get("app"):
        return ["--app", str(a["app"])]
    return []


def _handle(a: dict[str, Any]) -> str:
    handles = a.get("_handles") or {}
    h = handles.get("ref") or a.get("_handle")
    if not h:
        raise VerbError("invalid_args", "ad 的动作都按 UIA 元素寻址，这个动词需要 ref；不带 ref 的焦点输入走 type（需要 cua）")
    return str(h)


def _b_snapshot(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["snapshot", *_scope(a), "--include-bounds"]
    if a.get("interactive_only", True):
        argv.append("--interactive-only")
    if a.get("compact", True):
        argv.append("--compact")
    if a.get("skeleton"):
        argv.append("--skeleton")
    if a.get("max_depth"):
        argv += ["--max-depth", str(a["max_depth"])]
    if a.get("max_elements") is not None:
        raise VerbError("unsupported_parameter", "agent-desktop snapshot 不支持 max_elements")
    return argv


def _b_find(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["find", *_scope(a)]
    for key, flag in (("role", "--role"), ("name", "--name"), ("value", "--value"), ("text", "--text")):
        if a.get(key):
            argv += [flag, str(a[key])]
    return argv


def _b_query(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["find", *_scope(a), "--text", str(a.get("query") or a.get("text") or "")]


def _b_screenshot(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["screenshot"]
    if a.get("path"):
        argv.append(str(a["path"]))
    argv += _scope(a)
    if a.get("screen") is not None:
        argv += ["--screen", str(a["screen"])]
    return argv


def _b_ref_cmd(cmd: str) -> Callable[[AgentDesktopProvider, dict[str, Any]], list[str]]:
    def build(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
        argv = [cmd, _handle(a)]
        if cmd in ("hover", "double-click", "right-click") and not p.headed:
            raise VerbError("needs_foreground", f"{cmd} 需要 --headed（前台物理输入）")
        return argv

    return build


def _b_set_value(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["set-value", _handle(a), str(a.get("value", ""))]


def _b_clear(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["set-value", _handle(a), ""]


def _b_type(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["type", _handle(a), str(a.get("text", ""))]
    return argv


def _b_press(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    combo = a.get("combo") or a.get("keys")
    if not combo:
        raise VerbError("invalid_args", "press 需要 combo")
    # 定向：--app/--window-id 让上游把键投递给那个进程（不依赖焦点）；
    # 不带 scope 就是全局按键，落到当前前台窗口（guard 已拦，除 foreground=true）。
    return ["press", *_scope(a), str(combo)]


def _b_select(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["select", _handle(a), str(a.get("option") or a.get("value") or "")]


def _b_get(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["get", _handle(a), "--property", str(a.get("property") or "text")]


def _b_is(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["is", _handle(a), "--property", str(a.get("state") or "visible")]


def _b_click_at(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str] | None:
    if not p.headed:
        raise VerbError("needs_foreground", "坐标点击需要 --headed（前台物理输入）")
    x, y = a.get("x"), a.get("y")
    if x is None or y is None:
        raise VerbError("invalid_args", "click_at 需要 x 与 y")
    argv = ["mouse-click", "--xy", f"{int(x)},{int(y)}"]
    if a.get("button"):
        argv += ["--button", str(a["button"])]
    if a.get("count"):
        argv += ["--count", str(a["count"])]
    return argv


def _b_wait(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    """wait 只接受一种模式（实测：ms 与 --text 同时给会 INVALID_ARGS）。"""
    if "target" in a:
        raise VerbError(
            "invalid_args",
            "wait 的 target 没有定义目标类型；请使用 window=窗口标题、text=文本或 element=上游元素句柄，纯延时仅传 timeout_ms",
        )
    modes = [key for key in ("text", "window", "element") if a.get(key)]
    if len(modes) > 1:
        raise VerbError("invalid_args", "wait 的 window、text、element 只能指定一种，不能静默忽略其余目标")
    ms = int(a.get("timeout_ms") or 0)
    # 实测：文字/元素/窗口等待用 --timeout（--wait-timeout 只配 --wait-for）
    timeout = ["--timeout", str(ms)] if ms else []
    if a.get("text"):
        return ["wait", "--text", str(a["text"]), *timeout]
    if a.get("window"):
        return ["wait", "--window", str(a["window"]), *timeout]
    if a.get("element"):
        return ["wait", "--element", str(a["element"]), *timeout]
    return ["wait", str(ms or 500)]


def _b_list_apps(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["list-apps"]


def _b_list_windows(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["list-windows"]
    if a.get("app"):
        argv += ["--app", str(a["app"])]
    return argv


def _b_launch(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    app = a.get("app") or a.get("name")
    if not app:
        raise VerbError("invalid_args", "launch_app 需要 app")
    # 实测：launch 会阻塞满 --timeout 才返回（cmd.exe 也给 4.09s/4s），与冷启动无关。
    # 所以要窗口的调用者用 timeout_ms 显式要，默认取小值，别让每次 launch 白等 10 秒。
    default_to = 5000 if a.get("activate") else 1200
    argv = ["launch", str(app), "--timeout", str(int(a.get("timeout_ms") or default_to))]
    for extra in a.get("args") or []:
        argv += ["--arg", str(extra)]
    if a.get("activate"):
        argv.append("--activate")
    return argv


def _b_focus_window(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["focus-window", *_scope(a)]


def _b_clipboard_get(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["clipboard-get", "--format", str(a.get("type") or "text")]


def _b_clipboard_set(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    kind = str(a.get("type") or "text").lower()
    if kind != "text":
        raise VerbError(
            "unsupported_action",
            f"ad 只能写文本剪贴板（请求 type={kind}）；图片/文件请点名 cua（clipboard_write）",
            provider="ad",
        )
    return ["clipboard-set", str(a.get("value") or "")]


def _b_clipboard_clear(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["clipboard-set", ""]


def _b_session_start(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["session", "start"]
    if a.get("name"):
        argv += ["--name", str(a["name"])]
    if a.get("no_trace"):
        argv.append("--no-trace")
    return argv


def _b_session_end(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    sid = a.get("session_id") or a.get("session")
    return ["session", "end", *([str(sid)] if sid else [])]


def _b_cursor_overlay(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    action = "disable" if a.get("enable") is False or a.get("disable") else "enable"
    argv = ["cursor-overlay", action]
    if a.get("label"):
        argv += ["--label", str(a["label"])]
    if a.get("fill"):
        argv += ["--fill", str(a["fill"])]
    return argv


def _b_trace_export(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["trace", "export"]
    if a.get("path"):
        argv += ["--out", str(a["path"])]
    if a.get("limit"):
        argv += ["--limit", str(int(a["limit"]))]
    return argv


# batch 里 ad 的字段名和我们不同：我们叫 ref，它要 ref_id
_BATCH_ALIAS = {"ref": "ref_id"}


def _b_batch(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    steps = a.get("steps") or []
    if not isinstance(steps, list) or not steps:
        raise VerbError("invalid_args", "batch 需要 steps 数组")
    entries: list[dict[str, Any]] = []
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            raise VerbError("invalid_args", f"batch 第 {i} 步不是对象")
        cmd = step.get("command") or step.get("cmd")
        if not cmd:
            raise VerbError("invalid_args", f"batch 第 {i} 步缺 command")
        sargs = dict(step.get("args") or {})
        for src, dst in _BATCH_ALIAS.items():
            if src in sargs and dst not in sargs:
                sargs[dst] = sargs.pop(src)
        entries.append({"command": str(cmd), "args": sargs})
    argv = ["batch", json.dumps(entries, ensure_ascii=False)]
    if a.get("stop_on_error", True):
        argv.append("--stop-on-error")
    if a.get("timeout_ms"):
        argv += ["--timeout-ms", str(int(a["timeout_ms"]))]
    return argv


def _expected(a: dict[str, Any]) -> list[str]:
    """dismiss/notification-action 都要求带一个「预期身份」防错点。"""
    argv: list[str] = []
    if a.get("expected_title"):
        argv += ["--expected-title", str(a["expected_title"])]
    app = a.get("expected_app") or a.get("app")
    if app:
        argv += ["--expected-app", str(app)]
    if not argv:
        raise VerbError("invalid_args", "通知操作需要 expected_title 或 expected_app，不能只凭索引操作")
    return argv


def _notification_index(a: dict[str, Any]) -> str:
    index = a.get("index")
    if isinstance(index, bool) or not isinstance(index, (int, str)) or not str(index).isascii() or not str(index).isdigit() or int(index) < 1:
        raise VerbError("invalid_args", "通知 index 必须是从 1 开始的整数，请使用新列表返回的 index")
    return str(int(index))


def _b_list_notifications(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["list-notifications"]
    if a.get("app"):
        argv += ["--app", str(a["app"])]
    if a.get("text"):
        argv += ["--text", str(a["text"])]
    if a.get("limit"):
        argv += ["--limit", str(int(a["limit"]))]
    return argv


def _b_dismiss_notification(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["dismiss-notification", _notification_index(a), *_expected(a)]


def _b_dismiss_all(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    argv = ["dismiss-all-notifications"]
    if a.get("app"):
        argv += ["--app", str(a["app"])]
    return argv


def _b_notification_action(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    action = a.get("action") or a.get("button")
    if not isinstance(action, str) or not action.strip():
        raise VerbError("invalid_args", "notification_action 需要 index + action")
    return ["notification-action", _notification_index(a), action, *_expected(a)]


def _b_status(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["status"]


def _b_permissions(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["permissions"]


def _b_skills(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    topic = a.get("topic")
    return ["skills", "get", str(topic)] if topic else ["skills", "list"]


# ---------- 窗口几何 / 壳层 / 按住键 / 拖拽 ----------
def _need(a: dict[str, Any], *keys: str) -> list[Any]:
    out = []
    for k in keys:
        v = a.get(k)
        if v is None:
            raise VerbError("invalid_args", f"缺少参数 {k}")
        out.append(v)
    return out


def _b_move_window(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    x, y = _need(a, "x", "y")
    return ["move-window", "--x", str(int(x)), "--y", str(int(y)), *_scope(a)]


def _b_resize_window(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    w = a.get("w", a.get("width"))
    h = a.get("h", a.get("height"))
    if w is None or h is None:
        raise VerbError("invalid_args", "resize_window 需要 w 和 h")
    return ["resize-window", "--width", str(int(w)), "--height", str(int(h)), *_scope(a)]


def _b_minimize(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["minimize", *_scope(a)]


def _b_maximize(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["maximize", *_scope(a)]


def _b_restore(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["restore", *_scope(a)]


def _b_list_surfaces(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    """上游 list-surfaces 只接受 --app（实测传 --window-id 报 unexpected argument）。"""
    app = a.get("_resolved_app") or a.get("app")
    if not app:
        raise VerbError("invalid_args", "list_surfaces 需要 app（上游不接受 --window-id）")
    return ["list-surfaces", "--app", str(app)]


def _b_open_system_surface(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    (surface,) = _need(a, "surface")
    return ["open-system-surface", "--surface", str(surface)]


def _b_key_down(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    """上游实测：stateless 模式下恒报 ACTION_NOT_SUPPORTED（原文见 PROVIDERS 实测账）。"""
    (combo,) = _need(a, "combo" if a.get("combo") else "key")
    return ["key-down", str(combo)]


def _b_key_up(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    (combo,) = _need(a, "combo" if a.get("combo") else "key")
    return ["key-up", str(combo)]


def _b_drag(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    """元素→元素 或 坐标→坐标；上游两条路都要求 --headed（前台）。"""
    handles = a.get("_handles") or {}
    src = handles.get("from") or a.get("from_ref")
    dst = handles.get("to") or a.get("to_ref")
    argv = ["drag"]
    if src and dst:
        argv += ["--from", str(src), "--to", str(dst)]
    elif all(a.get(k) is not None for k in ("from_x", "from_y", "to_x", "to_y")):
        argv += [
            "--from-xy", f"{int(a['from_x'])},{int(a['from_y'])}",
            "--to-xy", f"{int(a['to_x'])},{int(a['to_y'])}",
        ]
    else:
        raise VerbError("invalid_args", "drag 需要 from/to 元素 ref，或 from_x/from_y/to_x/to_y 坐标")
    if a.get("duration"):
        argv += ["--duration", str(int(a["duration"]))]
    if a.get("drop_delay"):
        argv += ["--drop-delay", str(int(a["drop_delay"]))]
    return argv


def _b_provider_health(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["status"]


def _b_provider_session(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    return ["status"]


def _b_close_app(p: AgentDesktopProvider, a: dict[str, Any]) -> list[str]:
    """close-app 吃**位置参数** <APP>（实测：--app / --window-id 都报 unexpected argument）。"""
    app = a.get("app")
    if not app:
        raise VerbError("invalid_args", "close_app 需要 app（如 notepad.exe）")
    argv = ["close-app", str(app)]
    if a.get("force"):
        argv.append("--force")
    return argv


_BUILDERS: dict[str, Callable[[AgentDesktopProvider, dict[str, Any]], list[str] | None]] = {
    "snapshot": _b_snapshot,
    "find": _b_find,
    "query": _b_query,
    "screenshot": _b_screenshot,
    "click": _b_ref_cmd("click"),
    "double_click": _b_ref_cmd("double-click"),
    "right_click": _b_ref_cmd("right-click"),
    "hover": _b_ref_cmd("hover"),
    "toggle": _b_ref_cmd("toggle"),
    "check": _b_ref_cmd("check"),
    "uncheck": _b_ref_cmd("uncheck"),
    "expand": _b_ref_cmd("expand"),
    "collapse": _b_ref_cmd("collapse"),
    "scroll_to": _b_ref_cmd("scroll-to"),
    "set_value": _b_set_value,
    "clear": _b_clear,
    "type": _b_type,
    "press": _b_press,
    "select": _b_select,
    "get": _b_get,
    "is": _b_is,
    "click_at": _b_click_at,
    "wait": _b_wait,
    "list_apps": _b_list_apps,
    "list_windows": _b_list_windows,
    "list_displays": lambda p, a: ["list-displays"],
    "launch_app": _b_launch,
    "close_app": _b_close_app,
    "focus_window": _b_focus_window,
    "clipboard_get": _b_clipboard_get,
    "clipboard_set": _b_clipboard_set,
    "clipboard_clear": _b_clipboard_clear,
    "session_start": _b_session_start,
    "session_end": _b_session_end,
    "cursor_overlay": _b_cursor_overlay,
    "trace_export": _b_trace_export,
    "batch": _b_batch,
    "list_notifications": _b_list_notifications,
    "dismiss_notification": _b_dismiss_notification,
    "dismiss_all_notifications": _b_dismiss_all,
    "notification_action": _b_notification_action,
    "move_window": _b_move_window,
    "resize_window": _b_resize_window,
    "minimize": _b_minimize,
    "maximize": _b_maximize,
    "restore": _b_restore,
    "list_surfaces": _b_list_surfaces,
    "open_system_surface": _b_open_system_surface,
    "key_down": _b_key_down,
    "key_up": _b_key_up,
    "drag": _b_drag,
    "provider.health": _b_provider_health,
    "provider.session": _b_provider_session,
    "status": _b_status,
    "permissions": _b_permissions,
    "skills": _b_skills,
}
