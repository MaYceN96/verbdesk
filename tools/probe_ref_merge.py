#!/usr/bin/env python3
"""探针：find 之后原 snapshot 的 ref 还能用（契约 C10）。

靶子 = `fixtures/state_app_wpf.ps1`。
步骤：snapshot 拿文本框 ref → set_value 成功 → find 查别的元素 → 再用**原 ref** set_value
判定：原 ref 仍可用（修复前报 stale_ref，且上游动作其实已经送达 → 调用方重试会重复写）。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402

NO_WINDOW = 0x08000000
FIXTURE = ROOT / "fixtures" / "state_app_wpf.ps1"


def launch() -> None:
    subprocess.Popen(["powershell", "-NoProfile", "-STA", "-File", str(FIXTURE)],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def cleanup() -> None:
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-Process powershell | Where-Object { $_.MainWindowTitle -like '*dv-state-fixture*' } | Stop-Process -Force"],
                   creationflags=NO_WINDOW, capture_output=True)


def data_of(receipt) -> dict:
    return (receipt.get("observed") or {}).get("data") or {}


def main() -> int:
    cleanup()
    time.sleep(0.5)
    launch()
    time.sleep(4.0)
    app = App.from_config(ROOT / "config.json")

    rows = data_of(app.call("list_windows")).get("value") or []
    target = next((w for w in rows if "dv-state-fixture" in str(w.get("title") or "")), None)
    if not target:
        print("靶子没起来")
        cleanup()
        return 1
    wid = target["id"]

    refs = (app.call("snapshot", window_id=wid).get("observed") or {}).get("refs") or []
    tb = next((r for r in refs if r.get("name") == "dv 文本框"), None)
    if not tb:
        print("没找到文本框")
        cleanup()
        return 1
    ref = tb["ref"]
    print(f"[1] snapshot: 文本框 ref={ref}（共 {len(refs)} 个 ref）")

    r = app.call("set_value", ref=ref, value="AAA")
    print(f"[2] set_value(ref={ref}, AAA): ok={r.get('ok')} attempts={(r.get('extras') or {}).get('attempts')}")

    f = app.call("find", window_id=wid, name="dv 复选框 A")
    print(f"[3] find(名字=另一个元素): ok={f.get('ok')} ref_count={(f.get('observed') or {}).get('ref_count')}")

    r2 = app.call("set_value", ref=ref, value="BBB")
    code = (r2.get("error") or {}).get("code")
    print(f"[4] 再用原 ref set_value(BBB): ok={r2.get('ok')} error={code} attempts={(r2.get('extras') or {}).get('attempts')}")

    got = data_of(app.call("get", ref=ref, property="value")).get("value")
    print(f"[5] get(ref) value={got!r}（期望 'BBB'）")

    attempts = (r2.get("extras") or {}).get("attempts")
    # attempts 必须为 1：修复前是 2（stale_ref → 内部刷新快照再来一次），
    # 那种「靠重试兜住」正是调用方收到 stale_ref 后重复写入的来源。
    ok = bool(r.get("ok")) and bool(r2.get("ok")) and got == "BBB" and attempts == 1
    cleanup()
    print("结论:", "通过（find 没清掉原 ref，且没用重试兜）" if ok else "失败")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
