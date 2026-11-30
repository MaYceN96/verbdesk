"""入口：stdio MCP 服务，对云 agent 只暴露两个工具。

    dv(verb, args)     唯一执行入口，返回回执（与 tools/dv.py 同一个 App）
    dv_verbs(query)    动词目录，替调用方记名字

为什么只有两个：71 个动词平铺成 71 个工具，加上终端/浏览器/会话那 21 个，
模型光挑工具就要花掉一半判断力。收成一个「执行 + 一本目录」，名字交给目录查。

三条入口侧才做得到的事（`dv/` 里不该有）：

* **ref 归属**：会话名带调用者前缀。ad 的 ``--session`` 是上游强制的 ref 作用域，
  A 的快照 ref 拿到 B 的会话里用，上游直接拒
* **写锁**：ad daemon 是单例，读可并行、写必须串行
* **超时**：上游最长 120s，这里兜一层总超时，避免把整条 MCP 会话挂死

stdout 只走 JSON-RPC，日志一律 stderr。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import traceback
import uuid
from typing import Any, Callable, IO

from ..app import App

SERVER_NAME = "desktop-verbs"
SERVER_VERSION = "0.10.1"
PROTOCOL_FALLBACK = "2024-11-05"
DEFAULT_TIMEOUT_S = float(os.environ.get("DV_TIMEOUT", "180"))

# 中文说法 → 动词里的英文 token。目录要能用"点一下""输入框"这种话查得到。
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "点": ("click",),
    "点击": ("click", "mouse_click"),
    "双击": ("double_click",),
    "右键": ("right_click",),
    "悬停": ("hover",),
    "输入": ("type", "set_value"),
    "填": ("set_value",),
    "清空": ("clear",),
    "读": ("get", "is", "snapshot", "query"),
    "快照": ("snapshot",),
    "查找": ("find",),
    "窗口": ("window", "list_windows"),
    "最小化": ("minimize",),
    "最大化": ("maximize",),
    "还原": ("restore",),
    "滚动": ("scroll",),
    "按键": ("press",),
    "拖": ("drag",),
    "页面": ("page",),
    "网页": ("page", "browser"),
    "截图": ("screenshot", "zoom"),
    "复制": ("clipboard_set",),
    "粘贴": ("clipboard_get",),
    "启动": ("launch",),
    "关闭": ("close",),
    "勾": ("check", "toggle"),
    "选": ("select", "toggle"),
    "通知": ("notification",),
}

DV_TOOL = {
    "name": "dv",
    "description": (
        "Run one Windows desktop verb (click, type, read windows, web pages, window geometry; 73 verbs). "
        "Returns a receipt {ok, verified, verb, provider, observed, error}; ok=true with verified=false "
        "means the action was sent but not confirmed. Look up names and args with dv_verbs. "
        "执行一个桌面动词（点击/输入/读窗口/页面操作/窗口几何…共 73 个）。"
        "返回回执 JSON：{ok, verified, verb, provider, observed, error}。"
        "ok=true 且 verified=false 表示动作发出但没验到结果，需要自己复核。"
        "名字和参数用 dv_verbs 查，别猜。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "verb": {"type": "string", "description": "动词名，如 snapshot / click / set_value / page_state"},
            "args": {
                "type": "object",
                "description": "动词参数。ref 必须来自本会话最近的 snapshot/find/page_state",
                "additionalProperties": True,
            },
        },
        "required": ["verb"],
    },
}

VERBS_TOOL = {
    "name": "dv_verbs",
    "description": (
        "Verb catalog. No args = every verb with a one-line summary; query filters by keyword "
        "(English or Chinese); verbose=true adds params and routing. "
        "动词目录。不传参数=全部名字+一句话；query=按关键词过滤（中英文都行，"
        "如 '点' 'scroll' '窗口' 'page'）；verbose=true 带上参数表和路由。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "关键词，空=全部"},
            "group": {"type": "string", "description": "按组过滤：read/act/write/window/page/..."},
            "verbose": {"type": "boolean", "description": "带参数与返回说明"},
        },
    },
}


def _sid(raw: str, limit: int = 30) -> str:
    """ad 的 --session 只认 letters/numbers/-/_（实测：带 / 直接 INVALID_ARGS）。"""
    clean = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw)).strip("_")
    return (clean or "main")[:limit]


def _err(message: str, code: str = "unsupported_action") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "error": {"code": -32601, "message": message},
    }


class Entry:
    """MCP 语义与 App 之间的一层薄胶水。不碰 provider。"""

    def __init__(self, app: Any, caller: str | None = None) -> None:
        self.app = app
        self.caller = _sid(caller or os.environ.get("DV_CALLER") or f"dv-{os.getpid()}")
        self.timeout_s = DEFAULT_TIMEOUT_S
        self._request_state = threading.local()

    # ---------------------------------------------------------------- 会话名
    def session_for(self, args: dict[str, Any]) -> str:
        """ref 作用域 = 调用者 + 它自己的子会话语义。

        不给调用方「随便传个 session 就跨出去」的机会：前缀锁死在 caller 上。
        """
        return f"{self.caller}__{_sid(args.get('session') or 'main')}"

    # ---------------------------------------------------------------- 工具实现
    def call_dv(self, params: dict[str, Any]) -> dict[str, Any]:
        from ..gateway_keys import GATEWAY_VERBS, MANAGEMENT_VERBS, MANAGEMENT_WRITE_VERBS

        verb = str(params.get("verb") or "").strip()
        if not verb:
            return self._bad("dv 需要 verb（dv_verbs 查目录）")
        if verb not in self.app.registry and verb not in GATEWAY_VERBS:
            return self._bad(f"未知动词 {verb!r}（dv_verbs 查目录）", extra={"verbs": "dv_verbs"})
        raw = params.get("args")
        if raw is None:
            raw = {k: v for k, v in params.items() if k not in ("verb", "args")}
        if not isinstance(raw, dict):
            return self._bad("args 必须是对象")
        if verb in MANAGEMENT_VERBS:
            args = dict(raw)
        else:
            args = {k: v for k, v in raw.items() if k != 'caller'}
        if verb in GATEWAY_VERBS:
            if verb in MANAGEMENT_WRITE_VERBS and "caller_timeout_s" not in args:
                app_timeout = getattr(self.app, "timeout", self.timeout_s)
                args["caller_timeout_s"] = int(min(self.timeout_s, float(app_timeout)))
            return self.app.call(verb, **args)
        args["session"] = self.session_for(args)
        for k in ("ref", "from_ref", "to_ref"):
            if args.get(k) is not None:
                args[k] = str(args[k])
        cancel = getattr(self._request_state, 'cancel', None)
        if cancel is not None:
            args['_cancel'] = cancel
        return self.app.call(verb, caller=self.caller, **args)

    def call_verbs(self, params: dict[str, Any]) -> dict[str, Any]:
        query = str(params.get("query") or "").strip()
        group = str(params.get("group") or "").strip()
        verbose = bool(params.get("verbose"))
        rows: list[dict[str, Any]] = []
        for spec in self.app.registry.all():
            if group and spec.group != group:
                continue
            haystack = " ".join([spec.id, spec.summary, spec.group, *spec.params])
            if query and not self._match(query, haystack, self._expand(query)):
                continue
            row: dict[str, Any] = {"verb": spec.id, "group": spec.group, "summary": spec.summary}
            if verbose:
                row["params"] = list(spec.params)
                row["returns"] = spec.returns
                row["providers"] = dict(spec.map)
            rows.append(row)
        return {
            "ok": True,
            "verified": True,
            "verb": "dv_verbs",
            "count": len(rows),
            "verbs": rows,
            "hint": "用法：dv(verb=\"<名字>\", args={...})",
        }

    @staticmethod
    def _expand(query: str) -> str:
        """中文说法翻成动词里的英文 token（"输入" → type set_value）。"""
        extra: list[str] = []
        for word, tokens in _SYNONYMS.items():
            if word in query:
                extra.extend(tokens)
        return " ".join(extra)

    @staticmethod
    def _match(query: str, haystack: str, expanded: str = "") -> bool:
        hay = haystack.lower()
        q = query.lower()
        if q in hay:
            return True
        # 中文说法翻译出来的 token 命中就算（"输入" → type/set_value）
        if expanded and any(tok in hay for tok in expanded.split()):
            return True
        # 空格分词任一命中即可（"点 按钮" 这种自然说法）
        parts = [p for p in q.replace("，", " ").replace(",", " ").split() if p]
        return any(p in hay for p in parts)

    def _bad(self, message: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        err: dict[str, Any] = {"code": "unsupported_action", "message": message}
        if extra:
            err["details"] = extra
        return {"ok": False, "verified": False, "verb": None, "provider": None,
                "observed": {}, "error": err}

    # ---------------------------------------------------------------- JSON-RPC
    def handle(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method") or ""
        rid = req.get("id")
        is_notification = "id" not in req
        try:
            if method == "initialize":
                pv = str((req.get("params") or {}).get("protocolVersion") or PROTOCOL_FALLBACK)
                result = {
                    "protocolVersion": pv,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "Windows desktop verbs. Look up a name with dv_verbs, then run it with dv. "
                        "Only use refs from your own latest snapshot/find/page_state. "
                        "桌面动词服务。先用 dv_verbs 查名字，再用 dv 执行。"
                        "ref 只能用你本会话最近一次 snapshot/find/page_state 给出的那些。"
                    ),
                }
            elif method in ("notifications/initialized", "initialized", "notifications/cancelled"):
                return None
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [DV_TOOL, VERBS_TOOL]}
            elif method == "tools/call":
                params = req.get("params") or {}
                name = params.get("name")
                args = params.get("arguments") or {}
                if name == "dv":
                    verb_name = str(args.get("verb") or "") if isinstance(args, dict) else ""
                    payload = self._run_with_timeout(lambda: self.call_dv(args), verb=verb_name)
                elif name == "dv_verbs":
                    payload = self.call_verbs(args)
                else:
                    raise ValueError(f"unknown tool: {name}")
                result = {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
                    "isError": not bool(payload.get("ok", False)),
                }
            else:
                if is_notification:
                    return None
                return {"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32601, "message": f"method not found: {method}"}}
        except Exception as exc:  # noqa: BLE001 - 任何异常都回 JSON-RPC 错误，不许崩
            sys.stderr.write(f"[dv-entry] {method} failed: {exc}\n{traceback.format_exc()}")
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(exc)}}
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _run_with_timeout(self, fn: Callable[[], dict[str, Any]], *, verb: str = "") -> dict[str, Any]:
        box: dict[str, Any] = {}
        cancel = threading.Event()

        def target() -> None:
            self._request_state.cancel = cancel
            try:
                box["value"] = fn()
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc

        th = threading.Thread(target=target, daemon=True)
        th.start()
        th.join(self.timeout_s)
        if th.is_alive():
            cancel.set()
            from ..gateway_keys import MANAGEMENT_WRITE_VERBS, synthesize_client_timeout_receipt
            if verb in MANAGEMENT_WRITE_VERBS:
                return synthesize_client_timeout_receipt(verb, self.timeout_s)
            return self._bad(
                f"调用超时：{self.timeout_s:g}s 内没返回（DV_TIMEOUT 可调）；"
                "上游可能卡住，换条路或先 dv_verbs 看看",
                extra={"timeout_s": self.timeout_s},
            )
        if "error" in box:
            raise box["error"]
        return box.get("value") or self._bad("空回执")

    # ---------------------------------------------------------------- 主循环
    def serve(self, instream: IO[bytes], outstream: IO[bytes]) -> None:
        lock = threading.Lock()

        def write(obj: dict[str, Any]) -> None:
            line = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            with lock:
                outstream.write(line + b"\n")
                outstream.flush()

        def worker(req: dict[str, Any]) -> None:
            resp = self.handle(req)
            if resp is not None:
                write(resp)

        for raw in iter(instream.readline, b""):
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                write({"jsonrpc": "2.0", "id": None,
                       "error": {"code": -32700, "message": "parse error"}})
                continue
            if isinstance(req, list):  # 批量
                for one in req:
                    if isinstance(one, dict):
                        threading.Thread(target=worker, args=(one,), daemon=True).start()
                continue
            threading.Thread(target=worker, args=(req,), daemon=True).start()


class UnconfiguredApp:
    """No gateway configured: the catalog still answers, every call reports not_configured.

    Lets the server start anywhere (CI, Docker, MCP directories) so initialize,
    tools/list and dv_verbs work before the user points it at a verbdesk gateway.
    """

    def __init__(self, reason: str) -> None:
        from ..registry import load_registry
        self.reason = reason
        self.timeout = DEFAULT_TIMEOUT_S
        self.registry = load_registry()

    def call(self, verb: str, **_args: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "verified": False,
            "verb": verb,
            "error": {
                "code": "not_configured",
                "message": (
                    "No verbdesk gateway configured. Run `python tools/agent_access.py configure` "
                    "or set DV_GATEWAY_URL and DV_API_KEY. (" + self.reason + ")"
                ),
            },
        }


def build(config: str | None = None) -> Entry:
    from .remote import RemoteApp
    from pathlib import Path
    from ..client import ClientError, load_config, default_config_path
    if os.environ.get('DV_RELAY_AUTH') == '1':
        cfg = json.loads(sys.stdin.buffer.readline())
    elif os.environ.get('DV_GATEWAY_URL') and os.environ.get('DV_API_KEY'):
        cfg = {'url': os.environ['DV_GATEWAY_URL'], 'api_key': os.environ['DV_API_KEY'],
               'allow_http': os.environ.get('DV_ALLOW_HTTP') == '1'}
    else:
        path = Path(config or os.environ.get('DV_AGENT_CONFIG') or default_config_path())
        try:
            cfg = load_config(path)
        except ClientError as exc:
            sys.stderr.write(f"[dv-entry] no gateway config, catalog-only mode: {exc}\n")
            return Entry(UnconfiguredApp(str(exc)))
    app = RemoteApp(
        cfg['url'],
        cfg.get('api_key') or cfg.get('key'),
        allow_http=bool(cfg.get('allow_http', False)),
        timeout=DEFAULT_TIMEOUT_S,
    )
    return Entry(app)


def main() -> int:
    caller = os.environ.get("DV_CALLER") or f"{SERVER_NAME}-{uuid.uuid4().hex[:6]}"
    os.environ["DV_CALLER"] = caller
    entry = build()
    sys.stderr.write(f"[dv-entry] caller={caller} verbs={len(entry.app.registry)} timeout={entry.timeout_s:.0f}s\n")
    sys.stderr.flush()
    entry.serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
