#!/usr/bin/env python3
"""探针：page_prepare 的 strategy 归一。

跑法：`python tools/probe_page_strategy.py`

验四件事，全部真机：
  1. strategy 给 kind 简写字符串 `"existing_profile"` → 归一成对象后上游接受
  2. strategy 给未知值 → dv 层 `invalid_args`，报错里列出合法 kind（不流到上游）
  3. existing_profile 缺 window_id → dv 层当场拒（上游要精确窗口审批锚点）
  4. 归一后的 payload 里 strategy 确实是 `{"kind": "existing_profile"}`（拦一次真实 argv 看）
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402


def windows(app: App) -> list[dict]:
    return ((app.call("list_windows").get("observed") or {}).get("data") or {}).get("value") or []


def window_for_pid(app: App, pid: int) -> dict | None:
    for _ in range(25):
        for w in windows(app):
            if int(w.get("pid") or -1) == int(pid):
                return w
        time.sleep(0.4)
    return None


def err(res: dict) -> str:
    return str((res.get("error") or {}).get("code") or "") + " / " + str((res.get("error") or {}).get("message") or "")


def main() -> int:
    app = App.from_config(ROOT / "config.json")
    ok = True

    # 驱动自己拉一个隔离 Chromium（不碰用户正在用的浏览器）
    prep = app.call("page_prepare", allow_launch=True, profile={"mode": "isolated_new"})
    pid = ((prep.get("observed") or {}).get("data") or {}).get("prepared_pid")
    if not (prep.get("ok") and pid):
        print(f"[准备] 拉隔离浏览器失败：{err(prep)[:200]}")
        return 1
    win = window_for_pid(app, int(pid))
    if not win:
        print(f"[准备] 没等到 pid={pid} 的窗口")
        return 1
    wid = int(str(win["id"]).replace("w-", ""))
    print(f"[准备] 隔离浏览器 pid={pid} window_id={wid}")

    # 1) 字符串简写 → 归一
    t0 = time.perf_counter()
    res = app.call("page_prepare", pid=int(pid), window_id=wid, strategy="existing_profile")
    dt = time.perf_counter() - t0
    data = (res.get("observed") or {}).get("data") or {}
    print(f"[1] strategy=\"existing_profile\" → ok={res.get('ok')} ({dt:.2f}s) "
          f"ownership={data.get('endpoint_ownership')} provider={res.get('provider')}")
    if not res.get("ok"):
        print(f"    报错：{err(res)[:240]}")
        ok = False

    # 2) 未知值 → 本地拒
    res = app.call("page_prepare", pid=int(pid), window_id=wid, strategy="reuse")
    code = (res.get("error") or {}).get("code")
    msg = (res.get("error") or {}).get("message") or ""
    good = code == "invalid_args" and "isolated_new" in msg and "existing_profile" in msg
    print(f"[2] strategy=\"reuse\" → code={code} 列出合法值={'isolated_new' in msg}")
    ok = ok and good

    # 3) existing_profile 缺 window_id → 本地拒
    res = app.call("page_prepare", pid=int(pid), strategy="existing_profile")
    code = (res.get("error") or {}).get("code")
    good = code == "invalid_args" and "window_id" in ((res.get("error") or {}).get("message") or "")
    print(f"[3] existing_profile 缺 window_id → code={code}")
    ok = ok and good

    # 4) 看一眼真实 argv（归一后的对象）
    prov = app.providers.get("cua")
    seen: dict = {}
    real = prov.run_json

    def spy(argv, timeout_s=None):  # noqa: ANN001
        payload = next((a for a in argv if a.startswith("{")), "{}")
        seen.update(json.loads(payload))
        return real(argv, timeout_s)

    prov.run_json = spy  # type: ignore[assignment]
    try:
        app.call("page_prepare", pid=int(pid), window_id=wid, strategy="isolated_new")
    finally:
        prov.run_json = real  # type: ignore[assignment]
    got = seen.get("strategy")
    print(f"[4] 上游收到的 strategy = {json.dumps(got, ensure_ascii=False)}")
    ok = ok and got == {"kind": "isolated_new"}

    print("结论:", "通过" if ok else "未通过")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
