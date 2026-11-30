"""Live acceptance for browser_dialog and batch_script on an isolated browser.

Uses a dedicated CUA daemon, a throwaway Chromium profile, and loopback-only
pages. Never attaches to the user's Edge profile. Reports contain no page URLs,
titles, dialog text, or fixture payloads beyond pass/fail values.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time
import traceback
import uuid
from urllib.parse import urlsplit

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))
from verify_cua_recovery import Daemon
from dv.app import App
from dv.providers.cua import CuaDriverProvider

U = C.windll.user32

DIALOGS_HTML = b'''<!doctype html><meta charset="utf-8"><title>dv isolated dialog fixture</title>
<button id="alert" aria-label="trigger-alert" onclick="alert('fixture-alert');document.querySelector('#out').textContent='alert:closed'">Alert</button>
<button id="confirm-yes" aria-label="trigger-confirm-accept" onclick="document.querySelector('#out').textContent='confirm:'+confirm('fixture-confirm')">Confirm accept</button>
<button id="confirm-no" aria-label="trigger-confirm-dismiss" onclick="document.querySelector('#out').textContent='confirm:'+confirm('fixture-confirm')">Confirm dismiss</button>
<button id="prompt-yes" aria-label="trigger-prompt-accept" onclick="const v=prompt('fixture-prompt','');document.querySelector('#out').textContent=v===null?'prompt:null':'prompt:'+v">Prompt accept</button>
<button id="prompt-no" aria-label="trigger-prompt-dismiss" onclick="const v=prompt('fixture-prompt','');document.querySelector('#out').textContent=v===null?'prompt:null':'prompt:'+v">Prompt dismiss</button>
<output id="out">ready</output>'''

UNLOAD_HTML = b'''<!doctype html><meta charset="utf-8"><title>dv isolated beforeunload fixture</title>
<p>beforeunload fixture</p><a id="leave" aria-label="leave-page" href="/done">leave</a>
<script>addEventListener('beforeunload',e=>{e.preventDefault();e.returnValue='fixture';});</script>'''
DONE_HTML = b'''<!doctype html><meta charset="utf-8"><title>dv isolated destination</title><p>destination-ok</p>'''


def data(receipt: dict) -> dict:
    return receipt.get("observed", {}).get("data", {}) or {}


def locate_ref(receipt: dict, needle: str) -> dict:
    refs = receipt.get("observed", {}).get("refs", []) or []
    matches = [r for r in refs if needle in str(r.get("name", "")) or needle in str(r.get("label", ""))]
    if len(matches) != 1:
        raise AssertionError(f"expected one fixture ref {needle!r}; got {len(matches)}")
    return matches[0]


def find_dialog_id(value) -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "dialog_id" and isinstance(item, str) and item:
                return item
        for item in value.values():
            found = find_dialog_id(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_dialog_id(item)
            if found:
                return found
    return None


def page_text_has(receipt: dict, token: str) -> bool:
    blob = json.dumps(receipt.get("observed", {}).get("data", {}), ensure_ascii=False)
    return token in blob


def data_url_path(receipt: dict) -> str:
    candidates = []
    payload = data(receipt)
    page = payload.get("page") if isinstance(payload.get("page"), dict) else {}
    for value in (payload.get("url"), page.get("url")):
        if isinstance(value, str) and value:
            candidates.append(urlsplit(value).path)
    return next((value for value in candidates if value), "")


def main() -> int:
    tag = uuid.uuid4().hex[:8]
    out = ROOT / "reports" / f"browser-dialog-batch-{datetime.now():%Y%m%d-%H%M%S}-{tag}"
    out.mkdir(parents=True, exist_ok=False)
    report_path = out / "result.json"
    report = {
        "schema": "desktop-verbs.browser-dialog-batch.v1",
        "completed": False,
        "ok": False,
        "scope": "dedicated CUA daemon; isolated Chromium profile; loopback fixtures only",
        "cases": [],
        "driver_trace": [],
        "cleanup": {},
    }
    server: ThreadingHTTPServer | None = None
    daemon = Daemon(out, tag)
    browser_pid: int | None = None
    app = None
    trace: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            body = {"/dialogs": DIALOGS_HTML, "/unload": UNLOAD_HTML, "/done": DONE_HTML}.get(path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def save():
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def record(name: str, checks: dict[str, bool], evidence: dict | None = None):
        row = {"name": name, "assertions": checks, "passed": bool(checks) and all(checks.values())}
        if evidence:
            row["evidence"] = evidence
        report["cases"].append(row)
        save()
        return row["passed"]

    def call(verb: str, **args):
        return app.call(verb, provider="cua", session=tag, **args)

    def require(receipt: dict, label: str):
        if receipt.get("ok") is not True:
            raise RuntimeError(f"{label} failed: {receipt.get('error')}")
        return receipt

    def state(ids: dict) -> dict:
        return require(call("page_state", **ids, snapshot_format="semantic_v2"), "page state")

    def click_button(ids: dict, label: str) -> dict:
        snap = state(ids)
        ref = locate_ref(snap, label)
        return call("page_click", **ids, ref=ref["ref"], ref_version=ref.get("ref_version"))

    def resolve_dialog(ids: dict, action: str, prompt_text: str | None = None) -> tuple[dict, dict]:
        inspected = call("page_dialog", **ids, action="inspect")
        require(inspected, "dialog inspect")
        dialog_id = find_dialog_id(inspected)
        if not dialog_id:
            raise AssertionError("inspect did not return a current dialog_id")
        args = {**ids, "action": action, "dialog_id": dialog_id}
        if prompt_text is not None:
            args["prompt_text"] = prompt_text
        resolved = require(call("page_dialog", **args), f"dialog {action}")
        return inspected, resolved

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        report["fixture_server"] = {"loopback": True, "ready": True}
        health = daemon.start()
        if health.get("exit_code") != 0:
            raise RuntimeError("isolated daemon health failed")
        provider = CuaDriverProvider(str(daemon.exe), socket=daemon.socket, timeout_s=35, session=f"dialog-batch-{tag}")
        app = App(providers={"cua": provider}, order=["cua"])
        app.retry.max_attempts = 1
        original_run_json = provider.run_json

        def traced(argv, timeout_s=None):
            row = {"tool": argv[1] if len(argv) > 1 else "", "payload_keys": []}
            if len(argv) > 2 and argv[2].startswith("{"):
                try:
                    row["payload_keys"] = sorted(json.loads(argv[2]).keys())
                except Exception:
                    pass
            trace.append(row)
            return original_run_json(argv, timeout_s)

        provider.run_json = traced

        prepared = require(call("page_prepare", allow_launch=True, profile={"mode": "isolated_new"}), "isolated browser prepare")
        browser_pid = int(data(prepared)["prepared_pid"])
        windows = []
        for _ in range(40):
            @C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
            def collect(hwnd, _):
                owner = W.DWORD()
                U.GetWindowThreadProcessId(hwnd, C.byref(owner))
                if owner.value == browser_pid and U.IsWindowVisible(hwnd):
                    windows.append(int(hwnd))
                return True
            U.EnumWindows(collect, 0)
            if len(windows) == 1:
                break
            windows.clear()
            time.sleep(0.25)
        if len(windows) != 1:
            raise RuntimeError(f"isolated browser window count unexpected: {len(windows)}")
        binding = require(call("page_state", pid=browser_pid, window_id=windows[0]), "isolated browser bind")
        tabs = data(binding).get("tabs", [])
        if not tabs:
            raise RuntimeError("isolated browser returned no tab")
        ids = {"target_id": data(binding)["target_id"], "tab_id": tabs[0]["tab_id"]}
        base = f"http://127.0.0.1:{server.server_port}"

        nav = require(call("page_navigate", **ids, url=base + "/dialogs"), "navigate dialogs fixture")
        snap = state(ids)
        record("isolated_dialog_fixture_ready", {
            "page_state_ok": snap.get("ok") is True,
            "isolated_browser": True,
            "exact_target_bound": bool(ids["target_id"] and ids["tab_id"]),
        })

        dialog_cases = [
            ("alert_accept", "trigger-alert", "accept", None, "alert:closed"),
            ("confirm_accept", "trigger-confirm-accept", "accept", None, "confirm:true"),
            ("confirm_dismiss", "trigger-confirm-dismiss", "dismiss", None, "confirm:false"),
            ("prompt_accept", "trigger-prompt-accept", "accept", "dv-prompt-ok", "prompt:dv-prompt-ok"),
            ("prompt_dismiss", "trigger-prompt-dismiss", "dismiss", None, "prompt:null"),
        ]
        for name, button, action, prompt_text, expected in dialog_cases:
            snap = state(ids)
            ref = locate_ref(snap, button)
            clicked = call("page_click", **ids, ref=ref["ref"], ref_version=ref.get("ref_version"))
            inspected, resolved = resolve_dialog(ids, action, prompt_text)
            after = state(ids)
            observed = page_text_has(after, expected)
            passed = record(name, {
                "fresh_target_ref": bool(ref.get("ref")),
                "click_ok_or_dialog_blocked": clicked.get("ok") is True or bool(find_dialog_id(clicked)),
                "inspect_returned_id": bool(find_dialog_id(inspected)),
                "resolution_ok": resolved.get("ok") is True,
                "page_readback_ok": after.get("ok") is True,
                "expected_fixture_state": observed,
            })
            if not passed:
                raise RuntimeError(f"dialog case failed: {name}")

        require(call("page_navigate", **ids, url=base + "/unload"), "navigate beforeunload fixture")
        snap = state(ids)
        leave = locate_ref(snap, "leave-page")
        click = call("page_click", **ids, ref=leave["ref"], ref_version=leave.get("ref_version"))
        inspected = call("page_dialog", **ids, action="inspect")
        dialog_id = find_dialog_id(inspected)
        if dialog_id:
            dismissed = call("page_dialog", **ids, action="dismiss", dialog_id=dialog_id)
        else:
            dismissed = {"ok": False}
        stayed = state(ids)
        stayed_path = data_url_path(stayed).endswith("/unload")
        click_data = data(click)
        inspect_data = data(inspected)
        record("beforeunload_dismiss", {
            "fresh_leave_ref": bool(leave.get("ref")),
            "click_ok": click.get("ok") is True,
            "inspect_ok": inspected.get("ok") is True,
            "inspect_returned_dialog_id": bool(dialog_id),
            "dismiss_ok": dismissed.get("ok") is True,
            "readback_ok": stayed.get("ok") is True,
            "navigation_cancelled": stayed_path,
        }, {
            "click_error_code": (click.get("error") or {}).get("code") if isinstance(click.get("error"), dict) else None,
            "click_observed_keys": sorted(click_data.keys()) if isinstance(click_data, dict) else [],
            "inspect_observed_keys": sorted(inspect_data.keys()) if isinstance(inspect_data, dict) else [],
            "observed_page_path": data_url_path(stayed),
        })

        if not stayed_path:
            raise RuntimeError("dismiss failed to preserve the source page")
        snap = state(ids)
        leave = locate_ref(snap, "leave-page")
        click2 = call("page_click", **ids, ref=leave["ref"], ref_version=leave.get("ref_version"))
        inspected2 = call("page_dialog", **ids, action="inspect")
        dialog_id2 = find_dialog_id(inspected2)
        accepted = call("page_dialog", **ids, action="accept", dialog_id=dialog_id2) if dialog_id2 else {"ok": False}
        landed = state(ids)
        landed_path = data_url_path(landed).endswith("/done")
        record("beforeunload_accept", {
            "fresh_leave_ref": bool(leave.get("ref")),
            "click_ok": click2.get("ok") is True,
            "inspect_ok": inspected2.get("ok") is True,
            "inspect_returned_dialog_id": bool(dialog_id2),
            "accept_ok": accepted.get("ok") is True,
            "readback_ok": landed.get("ok") is True,
            "navigation_allowed": landed_path,
            "destination_content": page_text_has(landed, "destination-ok"),
        }, {
            "click_observed_keys": sorted(data(click2).keys()) if isinstance(data(click2), dict) else [],
            "inspect_observed_keys": sorted(data(inspected2).keys()) if isinstance(data(inspected2), dict) else [],
            "observed_page_path": data_url_path(landed),
        })

        script = "const windows = await cua.listWindows(); return {kind:'listWindows', isArray:Array.isArray(windows), count:Array.isArray(windows) ? windows.length : null};"
        scripted = call("batch_script", script=script)
        script_data = data(scripted)
        value = script_data.get("value")
        run_script_count = sum(1 for row in trace if row.get("tool") == "run_script")
        driver_calls = script_data.get("driver_calls")
        nested_tools = script_data.get("calls") or script_data.get("call_log") or []
        report["batch_script"] = {
            "receipt_ok": scripted.get("ok") is True,
            "run_script_tool_invocations": run_script_count,
            "returned_value_kind": value.get("kind") if isinstance(value, dict) else None,
            "returned_list_shape": value.get("isArray") if isinstance(value, dict) else None,
            "returned_count_is_integer": isinstance(value.get("count"), int) if isinstance(value, dict) else False,
            "driver_calls": driver_calls,
            "nested_call_entries": len(nested_tools) if isinstance(nested_tools, list) else None,
        }
        record("batch_script_executes_driver_work", {
            "receipt_ok": scripted.get("ok") is True,
            "actual_run_script_tool_invoked_once": run_script_count == 1,
            "script_returned_expected_shape": isinstance(value, dict) and value.get("kind") == "listWindows" and value.get("isArray") is True and isinstance(value.get("count"), int),
            "driver_call_count_positive": isinstance(driver_calls, int) and driver_calls >= 1,
        }, {"returned_count": value.get("count") if isinstance(value, dict) else None, "driver_calls": driver_calls, "nested_call_entries": len(nested_tools) if isinstance(nested_tools, list) else None})

        report["driver_trace"] = [{"tool": row["tool"], "payload_keys": row["payload_keys"]} for row in trace]
        report["completed"] = True
    except Exception:
        report["error"] = traceback.format_exc(limit=8)
    finally:
        if app is not None:
            try:
                provider = app.providers.get("cua")
                if provider is not None:
                    end = provider.run_json(provider._argv("end_session", {"session": tag}), timeout_s=20)
                    report["cleanup"]["browser_session_ended"] = end.get("active") is False or end.get("state") in ("ended", "inactive") or end.get("ok") is True
            except Exception as exc:
                report["cleanup"]["browser_session_end_error"] = type(exc).__name__
        if server is not None:
            server.shutdown()
            server.server_close()
            report["cleanup"]["fixture_server_closed"] = True
        tracked = []
        if browser_pid:
            try:
                root = psutil.Process(browser_pid)
                tracked = [root, *root.children(recursive=True)]
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(tracked, timeout=5)
        for proc in alive:
            try:
                proc.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=5)
        for proc in alive:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=5)
        report["cleanup"]["owned_browser_processes_gone"] = not alive
        report["cleanup"]["remaining_owned_pids"] = [p.pid for p in alive]
        try:
            report["cleanup"]["isolated_daemon_closed"] = daemon.close()
        except Exception:
            report["cleanup"]["isolated_daemon_closed"] = False
        report["completed"] = True
        report["ok"] = bool(report["cases"]) and all(c["passed"] for c in report["cases"]) and all(v is True for k, v in report["cleanup"].items() if k in ("fixture_server_closed", "owned_browser_processes_gone", "isolated_daemon_closed")) and "error" not in report
        save()
        print(json.dumps({"report": str(report_path), "ok": report["ok"], "cases": len(report["cases"]), "failed": [c["name"] for c in report["cases"] if not c["passed"]], "cleanup": report["cleanup"], "batch_script": report.get("batch_script")}, ensure_ascii=False), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())