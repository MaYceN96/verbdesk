"""Read-only cua session lifecycle probe for F-09.

Uses an isolated browser profile and never performs page writes.  Every attempt
keeps a compact timeline so one failure can be replayed without guessing.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dv.app import App  # noqa: E402

ATTEMPTS = int(os.environ.get("DV_F09_ATTEMPTS", "30"))

def ok(r: dict) -> bool:
    return bool(r.get("ok"))

def err(r: dict) -> str:
    e = r.get("error") or {}
    return str(e.get("code") or e.get("message") or e) if isinstance(e, dict) else str(e)

def _kill_pid_tree(pid: int) -> None:
    """Fallback cleanup for a browser whose window id was never observed."""
    if sys.platform != "win32" or not pid:
        return
    script = r'''
$rootId = [int]$env:DV_F09_ROOT_PID
$all=@(Get-CimInstance Win32_Process)
$ids=[System.Collections.Generic.HashSet[int]]::new()
function Add-Tree([int]$Node){
  if($ids.Add($Node)){foreach($p in $all | Where-Object {$_.ParentProcessId -eq $Node}){Add-Tree ([int]$p.ProcessId)}}
}
Add-Tree $rootId
foreach($id in @($ids)){Stop-Process -Id $id -Force -ErrorAction SilentlyContinue}
'''
    env = dict(os.environ)
    env["DV_F09_ROOT_PID"] = str(pid)
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        env=env, capture_output=True, timeout=10, check=False,
    )


def main() -> int:
    app = App.from_config(str(ROOT / "config.json"))
    prov = app.providers["cua"]
    rows = []
    for attempt in range(1, ATTEMPTS + 1):
        started = time.perf_counter()
        row = {"attempt": attempt, "session_before": prov.session}
        prepared_pid = 0
        window_id = None
        try:
            prep = prov.run_json(prov._argv("browser_prepare", {
                "allow_launch": True,
                "profile": {"mode": "isolated_new"},
                "session": prov.session,
            }), timeout_s=120)
            prepared_pid = int(prep.get("prepared_pid") or 0)
            row["prepared_pid"] = prepared_pid
            if not prepared_pid:
                row.update(ok=False, phase="browser_prepare", error=err(prep))
            else:
                windows = app.call("list_windows")
                values = (windows.get("observed", {}).get("data", {}) or {}).get("value", []) or []
                matches = [w for w in values if int(w.get("pid", -1)) == prepared_pid]
                if not matches:
                    row.update(ok=False, phase="list_windows", error="prepared window not found")
                else:
                    window_id = matches[0]["id"]
                    wid = str(window_id).removeprefix("w-")
                    state = app.call("page_state", pid=prepared_pid, window_id=wid)
                    row.update(ok=ok(state), phase="page_state", error=None if ok(state) else err(state),
                               state_keys=sorted((state.get("observed", {}).get("data", {}) or {}).keys()))
        except Exception as exc:  # noqa: BLE001
            row.update(ok=False, phase="exception", error=f"{type(exc).__name__}: {exc}")
        finally:
            if window_id:
                try:
                    app.call("close_app", window_id=window_id)
                except Exception:
                    pass
            if prepared_pid:
                _kill_pid_tree(prepared_pid)
        row["session_after"] = prov.session
        row["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    failures = [r for r in rows if not r["ok"]]
    report = {
        "complete": True,
        "attempts": len(rows),
        "passed": len(rows) - len(failures),
        "failed": len(failures),
        "failures": failures,
        "rows": rows,
    }
    out = Path(os.environ.get("DV_OUT_DIR", "reports")) / "f09-session-probe.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if not failures else 1

if __name__ == "__main__":
    raise SystemExit(main())
