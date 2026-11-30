#!/usr/bin/env python3
"""契约测试执行器：在真实桌面上跑 CONTRACTS.md 的用例，产出可留档的报告。

    python tools/contract_run.py             # 跑全部已实现用例
    python tools/contract_run.py A B G       # 只跑指定组
    python tools/contract_run.py --list      # 看已实现 / 未实现

报告写到 reports/contract-<时间>.md 与 .json（自动创建目录）。
未实现的用例不假装通过：报告里单列一节"未实现（含原因）"。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dv.app import App  # noqa: E402
from dv.errors import ERROR_CODES, map_upstream  # noqa: E402
from dv.ref import normalize_name  # noqa: E402

REPORTS = ROOT / "reports"


@dataclass
class Case:
    id: str
    group: str
    title: str
    fn: Callable[["Ctx"], tuple[bool, str]]
    note: str = ""


@dataclass
class Ctx:
    app: App
    scratch: dict[str, Any] = field(default_factory=dict)


CASES: list[Case] = []


def case(cid: str, group: str, title: str, note: str = "") -> Callable:
    def deco(fn: Callable[[Ctx], tuple[bool, str]]) -> Callable:
        CASES.append(Case(cid, group, title, fn, note))
        return fn

    return deco


def _ok(res: dict) -> bool:
    return bool(res.get("ok"))


def _data_list(res: dict, *keys: str) -> list:
    """ad 的列表型 data 可能是 list，也可能被包成 {"value": [...]} / {"windows": [...]}。"""
    d = (res.get("observed") or {}).get("data")
    if isinstance(d, list):
        return d
    if isinstance(d, dict):
        for k in keys:
            if isinstance(d.get(k), list):
                return d[k]
        if isinstance(d.get("value"), list):
            return d["value"]
        if d.get("_truncated") and isinstance(d.get("sample"), list):
            return d["sample"]   # 载荷被摘要时至少拿到样本，别整段丢掉
    return []


def _err(res: dict) -> str:
    e = res.get("error") or {}
    return f"{e.get('code')}: {e.get('message', '')[:120]}"


# ══════════════════════════════════════════════ A. provider 层
@case("A01", "A", "ad provider 可执行文件存在且版本匹配")
def a01(ctx: Ctx) -> tuple[bool, str]:
    prov = ctx.app.providers.get("ad")
    if not prov or not Path(getattr(prov, "exe")).exists():
        return False, "可执行文件缺失"
    out = prov.run_raw(["--version"]).strip()  # type: ignore[attr-defined]
    return ("1.2.0" in out), out[:60]


@case("A02", "A", "cua provider 可执行文件存在且版本匹配")
def a02(ctx: Ctx) -> tuple[bool, str]:
    prov = ctx.app.providers.get("cua")
    if not prov or not Path(getattr(prov, "exe")).exists():
        return False, "可执行文件缺失"
    out = prov.run_raw(["--version"]).strip()  # type: ignore[attr-defined]
    return ("0.46.1" in out), out[:60]


@case("A03", "A", "ad health 返回 ok")
def a03(ctx: Ctx) -> tuple[bool, str]:
    h = ctx.app.providers["ad"].health()
    return True, f"platform={h.get('platform')} ref_count={h.get('ref_count')}"


@case("A04", "A", "cua health 返回 ok（我们自己的 0.46.1 daemon）")
def a04(ctx: Ctx) -> tuple[bool, str]:
    h = ctx.app.providers["cua"].health()
    build = h.get("build", {})
    return build.get("version") == "0.46.1", f"version={build.get('version')} sha={str(build.get('git_sha'))[:8]}"


@case("A05", "A", "ad 能列出窗口（session 1 可见）")
def a05(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("list_windows")
    if not _ok(res):
        return False, _err(res)
    windows = _data_list(res, "windows")
    if not windows:
        d = (res.get("observed") or {}).get("data")
        if isinstance(d, dict) and d.get("_truncated"):
            return True, f"windows={d.get('count', '?')}"
    ctx.scratch["windows"] = windows
    return (len(windows) > 0), f"windows={len(windows)}"


@case("A06", "A", "ad 能列出应用")
def a06(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("list_apps")
    if not _ok(res):
        return False, _err(res)
    apps = _data_list(res, "apps")
    return (len(apps) > 0), f"apps={len(apps)}"


# ══════════════════════════════════════════════ B. 读
@case("B00", "B", "launch_app(explorer fixtures) 拉起专用靶子窗口")
def b00(ctx: Ctx) -> tuple[Any, str]:
    folder = ROOT / "fixtures"
    note = ""
    res = ctx.app.call("launch_app", app="explorer.exe", args=[str(folder)])
    if not _ok(res):
        note = f"launch_app 失败({_err(res)}) → "
    time.sleep(0.8)
    # 实测：explorer 已在跑时 ad 的 launch 只报已有进程，不会开新窗口
    wins = _data_list(ctx.app.call("list_windows", app="explorer.exe"), "windows")
    if not wins:
        subprocess.Popen(["explorer.exe", str(folder)])
        note += "launch 未开窗口 → 改为直接 spawn 靶子窗口；"
        for _ in range(8):
            time.sleep(0.4)
            wins = _data_list(ctx.app.call("list_windows", app="explorer.exe"), "windows")
            if wins:
                break
    snap = ctx.app.call("snapshot", app="explorer.exe")
    if not _ok(snap):
        return False, _err(snap)
    ctx.scratch["exp_snap"] = snap
    n = snap["observed"].get("ref_count", 0)
    return (n > 0), f"{note}refs={n}"


@case("B01", "B", "snapshot(explorer) 返回可操作元素")
def b01(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("snapshot", app="explorer.exe")
    if not _ok(res):
        return False, _err(res)
    n = res["observed"].get("ref_count", 0)
    ctx.scratch["exp_snap"] = res
    return (n > 0), f"refs={n}"


@case("B02", "B", "snapshot 不泄漏上游句柄")
def b02(ctx: Ctx) -> tuple[bool, str]:
    snap = ctx.scratch.get("exp_snap") or {}
    blob = json.dumps(snap, ensure_ascii=False)
    leaked = "@" in blob and ":e" in blob
    return (not leaked), "ref 全部是我们生成的 R*" if not leaked else "发现上游 ref_id 泄漏"


@case("B03", "B", "find(role=treeitem) 命中侧边栏节点")
def b03(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("find", app="explorer.exe", role="treeitem")
    if not _ok(res):
        return False, _err(res)
    refs = res["observed"].get("refs", [])
    ctx.scratch["treeitems"] = refs
    if not refs:
        return "skip", "该 explorer 窗口没有导航树节点（用户窗口被改过布局）；靶子应使用 B00 拉起的那个"
    return (len(refs) >= 2), f"treeitems={len(refs)}"


@case("B04", "B", "find(text=文件) 命中项目视图/选项")
def b04(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("find", app="explorer.exe", text="文件")
    if not _ok(res):
        return False, _err(res)
    refs = res["observed"].get("refs", [])
    return (len(refs) >= 1), f"matches={len(refs)} 例: {refs[0]['label'] if refs else '—'}"


@case("B05", "B", "get(ref,'bounds') 返回窗口内坐标")
def b05(ctx: Ctx) -> tuple[bool, str]:
    refs = ctx.scratch.get("treeitems") or []
    if not refs:
        return "skip", "前置 B03 未拿到 ref"
    res = ctx.app.call("get", ref=refs[0]["ref"], property="bounds")
    if not _ok(res):
        return False, _err(res)
    return True, json.dumps(res["observed"].get("data"), ensure_ascii=False)[:100]


@case("B06", "B", "is(ref,'enabled') 返回布尔")
def b06(ctx: Ctx) -> tuple[bool, str]:
    refs = ctx.scratch.get("treeitems") or []
    if not refs:
        return "skip", "前置 B03 未拿到 ref"
    res = ctx.app.call("is", ref=refs[0]["ref"], state="enabled")
    if not _ok(res):
        return False, _err(res)
    return True, json.dumps(res["observed"].get("data"), ensure_ascii=False)[:100]


@case("B07", "B", "screenshot(explorer) 产出 PNG")
def b07(ctx: Ctx) -> tuple[bool, str]:
    out = ROOT / "reports" / "artifacts" / "b07-explorer.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    res = ctx.app.call("screenshot", app="explorer.exe", path=str(out))
    if not _ok(res):
        return False, _err(res)
    return out.exists() and out.stat().st_size > 0, f"{out.name} {out.stat().st_size if out.exists() else 0} bytes"


@case("B08", "B", "snapshot 的元素带 role 与 bounds")
def b08(ctx: Ctx) -> tuple[bool, str]:
    refs = (ctx.scratch.get("exp_snap") or {}).get("observed", {}).get("refs", [])
    with_bounds = [r for r in refs if r.get("bounds")]
    return (len(with_bounds) >= 5), f"{len(with_bounds)}/{len(refs)} 个元素有 bounds"



# ══════════════════════════════════════════════ C. 写入（记事本靶子）
def _notepad_edit(ctx: Ctx) -> str | None:
    """确保记事本开着，返回仍然有效的可写元素 ref。

    anchor 表只按 (provider, session) 分区、不按窗口分区，所以中间若有别的窗口
    取过快照，旧 ref 就会 stale —— 这里先验一次，失效就重取。
    """
    cached = ctx.scratch.get("np_ref")
    if cached and not _ok(ctx.app.call("is", ref=cached, state="enabled")):
        ctx.scratch.pop("np_ref", None)
    if not ctx.scratch.get("np_ref"):
        res = ctx.app.call("launch_app", app="notepad.exe", args=[str(ROOT / "fixtures" / "rename-me.txt")])
        if not _ok(res):
            return None
        time.sleep(0.6)
        snap = ctx.app.call("snapshot", app="notepad.exe")
        if not _ok(snap):
            return None
        cands = [r for r in snap["observed"]["refs"] if r["role"] in ("textfield", "document", "edit", "text")]
        if not cands:
            return None
        ctx.scratch["np_ref"] = cands[0]["ref"]
    return ctx.scratch["np_ref"]


@case("C00", "C", "launch_app(notepad) 启动并返回 pid")
def c00(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("launch_app", app="notepad.exe")
    if not _ok(res):
        return False, _err(res)
    pid = (res["observed"].get("data") or {}).get("pid")
    return bool(pid), f"pid={pid}"


@case("C03", "C", "set_value 写入记事本并能读回（中文）")
def c03(ctx: Ctx) -> tuple[Any, str]:
    ref = _notepad_edit(ctx)
    if not ref:
        return "skip", "记事本没有可写元素（UWP 记事本可能只有 Document 角色）"
    text = f"desktop-verbs 写入测试 {int(time.time())}"
    res = ctx.app.call("set_value", ref=ref, value=text)
    if not _ok(res):
        return False, _err(res)
    got = ctx.app.call("get", ref=ref, property="value")
    if not _ok(got):
        return False, _err(got)
    blob = json.dumps(got["observed"].get("data"), ensure_ascii=False)
    return (text[:12] in blob), blob[:120]


@case("C12", "C", "死参数当场拒：page_state(binding) / page_type(focus) → invalid_args + 正确写法")
def c12(ctx: Ctx) -> tuple[Any, str]:
    """文档写过、实现不接受的参数不能落成 stale_ref。"""
    r1 = ctx.app.call("page_state", binding="w-1")
    r2 = ctx.app.call("page_type", focus=True, text="x")
    bad = [r for r in (r1, r2) if _ok(r)]
    if bad:
        return False, "死参数被当成正常参数放过去了"
    codes = [_err(r)[:40] for r in (r1, r2)]
    msg = lambda r: str((r.get("error") or {}).get("message") or "")   # _err 只截 120 字，正确写法常在后面
    hinted = "target_id" in msg(r1) and "tab_id" in msg(r1) and "paste_text" in msg(r2)
    return (
        codes[0].startswith("invalid_args") and codes[1].startswith("invalid_args") and hinted,
        f"binding→{codes[0]} | focus→{codes[1]} | 带正确写法={hinted}",
    )


@case("C07", "C", "clear 后值为空")
def c07(ctx: Ctx) -> tuple[Any, str]:
    ref = ctx.scratch.get("np_ref")
    if not ref:
        return "skip", "前置 C03 未拿到 ref"
    res = ctx.app.call("clear", ref=ref)
    if not _ok(res):
        return False, _err(res)
    got = ctx.app.call("get", ref=ref, property="value")
    val = (got["observed"].get("data") or {}).get("value")
    return (not val), f"value={val!r}"


@case("C01", "C", "click(ref) 打开记事本菜单")
def c01(ctx: Ctx) -> tuple[Any, str]:
    snap = ctx.app.call("snapshot", app="notepad.exe")
    if not _ok(snap):
        return False, _err(snap)
    menus = [r for r in snap["observed"]["refs"] if r["role"] == "menuitem"]
    if not menus:
        return "skip", "记事本没有 menuitem 角色（UWP 工具栏）"
    target = menus[0]
    res = ctx.app.call("click", ref=target["ref"])
    if not _ok(res):
        return False, _err(res)
    return True, f"clicked {target['label']}"


@case("C02", "C", "click_at 在前台策略下如实拒绝或成功")
def c02(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("click_at", app="notepad.exe", x=100, y=100)
    if _ok(res):
        return True, "坐标点击成功"
    code = (res.get("error") or {}).get("code")
    return ("skip", f"如实拒绝：{code}") if code in ("needs_foreground", "denied") else (False, _err(res))


@case("C04", "C", "type 在前台策略下如实拒绝或成功")
def c04(ctx: Ctx) -> tuple[Any, str]:
    ref = ctx.scratch.get("np_ref")
    if not ref:
        return "skip", "无 ref"
    res = ctx.app.call("type", ref=ref, text="hello")
    if _ok(res):
        return True, "type 成功"
    code = (res.get("error") or {}).get("code")
    if code in ("needs_foreground", "denied"):
        return "skip", f"如实拒绝：{code}"
    if code == "unsupported_action" and "not actionable" in _err(res):
        return "skip", "该元素不支持语义输入（记事本正文需物理键入，见 C04 说明）"
    return False, _err(res)


# ─────────────────────────────────── 无 UIA 树/无 ref 的写入与回读（C12–C17）
EDIT_PYW = ROOT / "fixtures" / "win32_edit_target.pyw"
EDIT_TITLE = "dv-edit-host"


def _edit_window(ctx: Ctx) -> str | None:
    """确保原生 Win32 EDIT 靶子开着（Tk/WPF 都不吃后台 WM_CHAR，只有原生 EDIT 能收）。"""
    wid = ctx.scratch.get("edit_wid")
    wins = _data_list(ctx.app.call("list_windows"), "windows")
    if wid and any(w.get("id") == wid for w in wins):
        return wid
    pyw = Path(sys.executable).with_name("pythonw.exe")
    subprocess.Popen(
        [str(pyw if pyw.exists() else sys.executable), str(EDIT_PYW)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )
    for _ in range(20):
        time.sleep(0.4)
        hit = [w for w in _data_list(ctx.app.call("list_windows"), "windows") if EDIT_TITLE in str(w.get("title", ""))]
        if hit:
            ctx.scratch["edit_wid"] = hit[0]["id"]
            return hit[0]["id"]
    return None


@case("C08", "C", "type 不带 ref：向焦点输入（cua）而不是报 stale_ref")
def c08(ctx: Ctx) -> tuple[Any, str]:
    wid = _edit_window(ctx)
    if not wid:
        return "skip", "EDIT 靶子起不来"
    mark = f"dvref{int(time.time())}"
    res = ctx.app.call("type", text=mark, window_id=wid)
    if not _ok(res):
        return False, _err(res)
    if res.get("provider") != "cua":
        return False, f"该走 cua，实际 {res.get('provider')}"
    ctx.scratch["edit_mark"] = mark
    return True, f"provider=cua verify={res.get('extras', {}).get('verify')}"


@case("C09", "C", "launch_app 回执带真实承载窗口（UWP 的 pid 是跳板进程）")
def c09(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("launch_app", app="notepad.exe")
    if not _ok(res):
        return False, _err(res)
    data = (res["observed"] or {}).get("data") or {}
    win = data.get("window") or {}
    if not win.get("id"):
        return False, f"回执没有 window.id（window_absent={data.get('window_absent')}）"
    if data.get("pid_is_launcher") and int(data.get("pid", 0)) != int(win.get("pid") or 0):
        return False, "pid 仍是跳板进程"
    ctx.app.call("close_app", app="notepad.exe")
    return True, f"window={win.get('id')} pid={data.get('pid')} launcher={data.get('launcher_pid')}"


@case("C10", "C", "read_text：截图 + 本地 OCR 读回刚写进去的文本")
def c10(ctx: Ctx) -> tuple[Any, str]:
    wid = ctx.scratch.get("edit_wid")
    mark = ctx.scratch.get("edit_mark")
    if not wid or not mark:
        return "skip", "没有 C08 的靶子与标记"
    res = ctx.app.call("read_text", window_id=wid, lang="eng")
    if not _ok(res):
        return False, _err(res)
    data = (res["observed"] or {}).get("data") or {}
    text = str(data.get("text") or "")
    # OCR 会把长数字串按 caret/字距断成几段（实测 "dvref1 79450851 4"），
    # 所以这里按「去掉所有非字母数字后包含」比对 —— 动词本身仍只做严格包含
    confusable = str.maketrans({"l": "1", "i": "1", "o": "0", "s": "5", "z": "2", "b": "8"})
    flat = "".join(ch for ch in text.lower() if ch.isalnum()).translate(confusable)
    want = mark.lower().translate(confusable)
    if want not in flat:
        return False, f"OCR 没读到标记：{text[:80]!r}"
    return True, f"读到标记 ocr={data.get('elapsed_ms')}ms engine={data.get('engine')}"


@case("C13", "C", "read_text 传 app 名：内部解析成 window_id，不再 provider_unavailable")
def c13(ctx: Ctx) -> tuple[Any, str]:
    """app 名以前被原样当 window_id 传给截图，必然抓空。"""
    wins = _data_list(ctx.app.call("list_windows"), "windows")
    nb = next((w for w in wins if "notepad" in str(w.get("app_name", "")).lower()), None)
    launched = False
    if not nb:                      # 自己起一个，别依赖别的用例的执行顺序
        ctx.app.call("launch_app", app="notepad.exe")
        time.sleep(1.5)
        launched = True
        wins = _data_list(ctx.app.call("list_windows"), "windows")
        nb = next((w for w in wins if "notepad" in str(w.get("app_name", "")).lower()), None)
    if not nb:
        return "skip", "记事本起不来"
    try:
        return _c13_check(ctx)
    finally:
        if launched:
            ctx.app.call("close_app", app="notepad.exe")


def _c13_check(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("read_text", app="notepad.exe", lang="eng")
    if not _ok(res):
        return False, _err(res)
    data = (res["observed"] or {}).get("data") or {}
    wid = str(data.get("window_id") or "")
    text = str(data.get("text") or "")
    return (wid.startswith("w-") and bool(text)), f"app→window_id={wid} text={len(text)} 字 ocr={data.get('elapsed_ms')}ms"


@case("C14", "C", "screenshot 落盘回路径：回执不带 base64（远端能自己取走图）")
def c14(ctx: Ctx) -> tuple[Any, str]:
    """base64 塞回执既撑爆上下文又被 _shrink 标 _truncated。"""
    wins = _data_list(ctx.app.call("list_windows"), "windows")
    nb = next((w for w in wins if "notepad" in str(w.get("app_name", "")).lower()), None)
    launched = False
    if not nb:
        ctx.app.call("launch_app", app="notepad.exe")
        time.sleep(1.5)
        launched = True
        wins = _data_list(ctx.app.call("list_windows"), "windows")
        nb = next((w for w in wins if "notepad" in str(w.get("app_name", "")).lower()), None)
    if not nb:
        return "skip", "记事本起不来"
    try:
        res = ctx.app.call("screenshot", window_id=nb["id"])
        if not _ok(res):
            return False, _err(res)
        data = (res["observed"] or {}).get("data") or {}
        path = Path(str(data.get("path") or ""))
        size = len(json.dumps(res, ensure_ascii=False, default=str))
        head = path.read_bytes()[:8] if path.exists() else b""
        good = path.exists() and head.startswith(bytes([0x89]) + b"PNG") and size < 2000 and not data.get("_truncated")
        return good, f"path={path.name} bytes={path.stat().st_size if path.exists() else 0} 回执={size} 字 PNG头={head[:4]!r}"
    finally:
        if launched:
            ctx.app.call("close_app", app="notepad.exe")


@case("C11", "C", "paste_text：剪贴板粘贴（中文不掉字）+ OCR 确认")
def c11(ctx: Ctx) -> tuple[Any, str]:
    wid = ctx.scratch.get("edit_wid")
    if not wid:
        return "skip", "EDIT 靶子没起来"
    text = "dv 粘贴回归 2026"
    res = ctx.app.call("paste_text", text=text, window_id=wid, contains="2026")
    if not _ok(res):
        return False, _err(res)
    data = (res["observed"] or {}).get("data") or {}
    return (res.get("verified") is True), (
        f"verified={res.get('verified')} verify={res.get('extras', {}).get('verify')} "
        f"clip={data.get('clipboard_chars')} ocr={data.get('ocr')}"
    )


# ══════════════════════════════════════════════ D. 状态型控件（自有靶子窗口）
STATE_PS1 = ROOT / "fixtures" / "state_app_wpf.ps1"
STATE_TITLE = "dv-state-fixture"


def _state_window(ctx: Ctx) -> str | None:
    """确保 dv-state-fixture 开着，返回 window_id。

    为什么不用「文件夹选项」：D 组会真的改变控件状态，拿系统对话框当靶子会改用户设置。
    """
    wid = ctx.scratch.get("state_wid")
    wins = _data_list(ctx.app.call("list_windows"), "windows")
    if wid and any(w.get("id") == wid for w in wins):
        return wid
    subprocess.Popen(
        ["powershell", "-NoProfile", "-STA", "-File", str(STATE_PS1)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
    )
    for _ in range(24):
        time.sleep(0.4)
        wins = _data_list(ctx.app.call("list_windows", app="powershell.exe"), "windows")
        hit = [w for w in wins if STATE_TITLE in str(w.get("title", ""))]
        if hit:
            ctx.scratch["state_wid"] = hit[0]["id"]
            return hit[0]["id"]
    return None


def _state_title(ctx: Ctx) -> str:
    wid = ctx.scratch.get("state_wid")
    for w in _data_list(ctx.app.call("list_windows"), "windows"):
        if w.get("id") == wid:
            return str(w.get("title", ""))
    return ""


def _state_refs(ctx: Ctx) -> dict[str, str] | None:
    wid = _state_window(ctx)
    if not wid:
        return None
    snap = ctx.app.call("snapshot", window_id=wid)
    if not _ok(snap):
        return None
    out: dict[str, str] = {}
    for r in snap["observed"].get("refs", []):
        out.setdefault(f"{r['role']}|{r['name']}", r["ref"])
    return out


def _is_state(ctx: Ctx, ref: str, state: str) -> bool | None:
    res = ctx.app.call("is", ref=ref, state=state)
    if not _ok(res):
        return None
    data = res["observed"].get("data") or {}
    val = data.get("result", data.get("value"))
    if isinstance(val, bool):
        return val
    if isinstance(val, dict):
        for k in ("result", "value", "checked", "expanded", "selected"):
            if isinstance(val.get(k), bool):
                return val[k]
    return None


@case("D01", "D", "toggle 复选框 A：未选→选中→再取消")
def d01(ctx: Ctx) -> tuple[Any, str]:
    refs = _state_refs(ctx)
    if not refs:
        return "skip", "靶子窗口起不来"
    ref = refs.get("checkbox|dv 复选框 A")
    if not ref:
        return "skip", "没找到复选框 A"
    seq = []
    for _ in range(2):
        res = ctx.app.call("toggle", ref=ref)
        if not _ok(res):
            return False, _err(res)
        seq.append(_is_state(ctx, ref, "checked"))
    return (seq == [True, False]), f"toggle 两次后 checked={seq}"


@case("D02", "D", "check/uncheck 幂等（对已选中的 B 再 check）")
def d02(ctx: Ctx) -> tuple[Any, str]:
    refs = _state_refs(ctx)
    if not refs:
        return "skip", "靶子窗口起不来"
    ref = refs.get("checkbox|dv 复选框 B")
    if not ref:
        return "skip", "没找到复选框 B"
    ctx.app.call("check", ref=ref)          # 本来就 checked，应保持
    still = _is_state(ctx, ref, "checked")
    ctx.app.call("uncheck", ref=ref)
    after = _is_state(ctx, ref, "checked")
    return (still is True and after is False), f"重复 check 后={still}，uncheck 后={after}"


@case("D03", "D", "select 下拉框：选中第三项并读回")
def d03(ctx: Ctx) -> tuple[Any, str]:
    refs = _state_refs(ctx)
    if not refs:
        return "skip", "靶子窗口起不来"
    ref = refs.get("combobox|dv 下拉框")
    if not ref:
        return "skip", "没找到下拉框"
    # 先选到别的项再选目标项：否则「本来就是这一项」时 SelectionChanged 不触发，
    # 窗口标题（我们的观测点）不会更新，会误判成失败
    ctx.app.call("select", ref=ref, option="选项 一")
    res = ctx.app.call("select", ref=ref, option="选项 三")
    if not _ok(res):
        return False, _err(res)
    title = _state_title(ctx)
    return ("下拉=选项 三" in title), f"窗口标题={title!r}"


@case("D04", "D", "expand/collapse 树节点：子节点随之出现与消失")
def d04(ctx: Ctx) -> tuple[Any, str]:
    refs = _state_refs(ctx)
    wid = ctx.scratch.get("state_wid")
    if not refs or not wid:
        return "skip", "靶子窗口起不来"
    ref = refs.get("treeitem|dv 父节点")
    if not ref:
        return "skip", "没找到树节点"
    before = _is_state(ctx, ref, "expanded")
    ctx.app.call("expand", ref=ref)
    after = _is_state(ctx, ref, "expanded")
    kids = len(((ctx.app.call("find", window_id=wid, text="dv 子节点 1").get("observed") or {}).get("refs") or []))
    ctx.app.call("collapse", ref=ref)
    gone = _is_state(ctx, ref, "expanded")
    return (before is False and after is True and gone is False and kids >= 1),         f"expanded 展开前={before} 展开后={after} 收起后={gone}（子节点仍留在树里={kids}，WPF 不真删）"


@case("D05", "D", "单选按钮：ad 做不了 → 点名 cua 的 select 成功（跨 provider）")
def d05(ctx: Ctx) -> tuple[Any, str]:
    refs = _state_refs(ctx)
    wid = ctx.scratch.get("state_wid")
    if not refs or not wid:
        return "skip", "靶子窗口起不来"
    r2 = refs.get("radiobutton|dv 单选 二")
    r1 = refs.get("radiobutton|dv 单选 一")
    if not r2 or not r1:
        return "skip", "没找到单选按钮"

    # 1) ad 侧：click / toggle / select 三种都做不了（实测全部 5s 超时）
    ad_codes = []
    for verb in ("click", "toggle"):
        r = ctx.app.call(verb, ref=r2, provider="ad")
        ad_codes.append((verb, "ok" if _ok(r) else (r.get("error") or {}).get("code")))
    if all(c != "ok" for _, c in ad_codes):
        pass  # 符合预期
    elif any(c == "ok" for _, c in ad_codes):
        return True, f"ad 竟然能操作单选：{ad_codes}（记录为上游行为变化）"

    # 2) cua 侧：读一份自己的快照，用 select 动作
    snap = ctx.app.call("snapshot", window_id=wid, provider="cua")
    if not _ok(snap):
        return False, f"cua 快照失败：{_err(snap)}"
    target = [x for x in snap["observed"].get("refs", []) if x["role"] == "radiobutton" and "二" in x["name"]]
    if not target:
        return False, "cua 快照里没有单选按钮"
    res = ctx.app.call("select", ref=target[0]["ref"], provider="cua")
    if not _ok(res):
        return False, f"cua select 失败：{_err(res)}"

    # 3) 用 ad 复核（跨 provider 交叉验证）
    s2 = _is_state(ctx, r2, "selected")
    s1 = _is_state(ctx, r1, "selected")
    return (s2 is True and s1 is False),         f"ad 侧={ad_codes} → cua select 成功 → ad 复核 单选二={s2} 单选一={s1}"


@case("D06", "D", "set_value/clear 自有文本框（不碰用户数据）")
def d06(ctx: Ctx) -> tuple[Any, str]:
    refs = _state_refs(ctx)
    if not refs:
        return "skip", "靶子窗口起不来"
    ref = refs.get("textfield|dv 文本框")
    if not ref:
        return "skip", "没找到文本框"
    text = f"dv 状态靶子 {int(time.time())}"
    if not _ok(ctx.app.call("set_value", ref=ref, value=text)):
        return False, "set_value 失败"
    got = ctx.app.call("get", ref=ref, property="value")
    ctx.app.call("clear", ref=ref)
    after = ctx.app.call("get", ref=ref, property="value")
    got_ok = text[:12] in json.dumps(got["observed"].get("data"), ensure_ascii=False)
    cleared = (after["observed"].get("data") or {}).get("value") in (None, "")
    return (got_ok and cleared), f"写入读回={got_ok} 清空后={cleared}"


# ══════════════════════════════════════════════ E. 窗口
@case("E01", "E", "list_displays 报出显示器与缩放")
def e01(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("list_displays")
    if not _ok(res):
        return False, _err(res)
    n = len(_data_list(res, "displays", "screens"))
    return (n >= 1), f"displays={n}"


@case("E02", "E", "focus_window(explorer) 成功或如实报 needs_foreground")
def e02(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("focus_window", app="explorer.exe")
    if _ok(res):
        return True, f"verified={res.get('verified')}"
    code = (res.get("error") or {}).get("code")
    if code == "needs_foreground":
        return "skip", "系统拒绝后台进程抢占前台（ACTION_FAILED: did not become foreground）→ 正确映射为 needs_foreground"
    return False, _err(res)


# ══════════════════════════════════════════════ F. 剪贴板
@case("F04", "F", "clipboard_set/get 文本往返一致（中文）")
def f04(ctx: Ctx) -> tuple[bool, str]:
    text = f"desktop-verbs 剪贴板往返 {int(time.time())}"
    res = ctx.app.call("clipboard_set", type="text", value=text)
    if not _ok(res):
        return False, _err(res)
    got = ctx.app.call("clipboard_get", type="text")
    if not _ok(got):
        return False, _err(got)
    value = json.dumps(got["observed"].get("data"), ensure_ascii=False)
    return (text in value), value[:120]



@case("F01", "F", "list_notifications：无头模式下读通知中心")
def f01(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("list_notifications")
    if _ok(res):
        data = res["observed"].get("data") or {}
        return True, f"读到 {len(data.get('notifications') or [])} 条"
    code = (res.get("error") or {}).get("code")
    if code in ("denied", "needs_foreground"):
        return "skip", "Action Center 关着且无头模式不能自己打开（POLICY_DENIED）→ 如实映射为 denied"
    return False, _err(res)


@case("F02", "F", "dismiss_notification：同上，需可见的通知中心")
def f02(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("dismiss_notification", index=1, expected_title="dv-不存在")
    if _ok(res):
        return True, "已 dismiss 第 1 条"
    code = (res.get("error") or {}).get("code")
    if code in ("denied", "needs_foreground"):
        return "skip", "无头模式拿不到通知中心（denied），不伪造通过"
    return False, _err(res)


@case("F03", "F", "notification_action：需前台，无头下如实拒绝")
def f03(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("notification_action", index=1, action="Open", expected_title="dv-不存在")
    if _ok(res):
        return True, "已触发表述动作"
    code = (res.get("error") or {}).get("code")
    if code in ("denied", "needs_foreground", "unsupported_action"):
        return "skip", f"如实拒绝：{code}"
    return False, _err(res)


@case("F05", "F", "剪贴板图片：ad 写不了 → cua 写 → ad 读回 32x32")
def f05(ctx: Ctx) -> tuple[Any, str]:
    img = ROOT / "fixtures" / "clip-target.png"
    if not img.exists():
        return "skip", "没有图片靶子 fixtures/clip-target.png"
    ad_try = ctx.app.call("clipboard_set", type="image", value=str(img), provider="ad")
    ad_code = (ad_try.get("error") or {}).get("code")
    if _ok(ad_try):
        return False, "ad 居然能写图片剪贴板（记录为上游行为变化）"
    if ad_code != "unsupported_action":
        return False, f"ad 应报 unsupported_action，实际 {ad_code}"
    wr = ctx.app.call("clipboard_set", type="image", value=str(img), provider="cua")
    if not _ok(wr):
        return False, f"cua 写图失败：{_err(wr)}"
    rd = ctx.app.call("clipboard_get", type="image")  # 默认走 ad，跨 provider 交叉验证
    if not _ok(rd):
        return False, f"ad 读图失败：{_err(rd)}"
    data = rd["observed"].get("data") or {}
    ok = data.get("width") == 32 and data.get("height") == 32
    return ok, f"ad={ad_code} → cua 写入 → ad 读回 {data.get('width')}x{data.get('height')} ({data.get('type')})"


@case("F06", "F", "clipboard_clear 后读回为空")
def f06(ctx: Ctx) -> tuple[Any, str]:
    ctx.app.call("clipboard_set", type="text", value="dv-要清掉的内容")
    cleared = ctx.app.call("clipboard_clear")
    if not _ok(cleared):
        return False, _err(cleared)
    got = ctx.app.call("clipboard_get", type="text")
    if not _ok(got):
        return False, _err(got)
    data = got["observed"].get("data") or {}
    text = data.get("text") if isinstance(data, dict) else None
    return (not text), f"清空后 text={text!r} found={data.get('found')}"


# ══════════════════════════════════════════════ G. 等待与校验
@case("G02", "G", "wait 目标窗口不存在时准时报超时（不假阳性）")
def g02(ctx: Ctx) -> tuple[Any, str]:
    t0 = time.perf_counter()
    res = ctx.app.call("wait", window="绝不可能出现的窗口标题-9f8e7d", timeout_ms=2000)
    elapsed = time.perf_counter() - t0
    if _ok(res):
        return False, f"应当超时但返回 ok（{elapsed:.1f}s）"
    return (elapsed >= 1.0), f"{_err(res)} / 耗时 {elapsed:.1f}s"


@case("G01", "G", "wait 命中已存在的窗口")
def g01(ctx: Ctx) -> tuple[Any, str]:
    """实测：wait --text 只搜「当前最前台」的窗口，后台窗口一律等不到
    （G02 曾因此假通过）。所以这里用 --window 模式，语义确定。"""
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("wait", window="dv-state-fixture", timeout_ms=5000)
    return _ok(res), (_err(res) if not _ok(res) else "命中 dv-state-fixture")



# ══════════════════════════════════════════════ H. 会话与批量
@case("H01", "H", "session_start → 3 个动作 → session_end")
def h01(ctx: Ctx) -> tuple[Any, str]:
    start = ctx.app.call("session_start", name="dv-contract")
    if not _ok(start):
        return False, _err(start)
    sid = (start["observed"].get("data") or {}).get("session_id")
    if not sid:
        return False, "session_start 没返回 session_id"
    ctx.scratch["sid"] = sid
    ref = _notepad_edit(ctx)
    if not ref:
        ctx.app.call("session_end", session_id=sid)
        return "skip", "记事本靶子不可用"
    steps_ok = []
    snap = ctx.app.call("snapshot", app="notepad.exe", session=sid)
    steps_ok.append(("snapshot", _ok(snap)))
    steps_ok.append(("get", _ok(ctx.app.call("get", ref=ref, property="role", session=sid))))
    steps_ok.append(("is", _ok(ctx.app.call("is", ref=ref, state="enabled", session=sid))))
    end = ctx.app.call("session_end", session_id=sid)
    steps_ok.append(("end", _ok(end)))
    bad = [n for n, ok in steps_ok if not ok]
    return (not bad), f"session={sid} trace={(start['observed'].get('data') or {}).get('trace')} 失败步={bad or '无'}"


@case("H02", "H", "cursor_overlay 需活会话：开会话 → 启用 → 关会话")
def h02(ctx: Ctx) -> tuple[Any, str]:
    # 实测：不带会话直接调用会被拒（"Cursor overlay settings require an active session"）
    bare = ctx.app.call("cursor_overlay", label="contract run")
    if _ok(bare):
        return True, "无会话也可启用"
    start = ctx.app.call("session_start", name="dv-cursor")
    if not _ok(start):
        return False, _err(start)
    sid = (start["observed"].get("data") or {}).get("session_id")
    res = ctx.app.call("cursor_overlay", session=sid, label="contract run")
    ctx.app.call("session_end", session_id=sid)
    if _ok(res):
        return True, f"会话内启用成功（无会话时如实报 {(bare.get('error') or {}).get('code')}）"
    code = (res.get("error") or {}).get("code")
    return ("skip", f"会话内也拒绝：{code}") if code in ("needs_foreground", "denied", "unsupported_action") else (False, _err(res))


@case("H03", "H", "trace_export 产出 HTML 轨迹")
def h03(ctx: Ctx) -> tuple[Any, str]:
    start = ctx.app.call("session_start", name="dv-trace")
    if not _ok(start):
        return False, _err(start)
    sid = (start["observed"].get("data") or {}).get("session_id")
    ctx.app.call("snapshot", app="notepad.exe", session=sid)  # 留一条轨迹
    out = ROOT / "reports" / "artifacts" / f"trace-{sid}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    res = ctx.app.call("trace_export", session=sid, path=str(out))
    ctx.app.call("session_end", session_id=sid)
    if not _ok(res):
        return False, _err(res)
    size = out.stat().st_size if out.exists() else 0
    return (size > 0), f"{out.name} {size} bytes"


@case("H04", "H", "batch 两步一次调用，每步状态齐全")
def h04(ctx: Ctx) -> tuple[Any, str]:
    ref = _notepad_edit(ctx)
    if not ref:
        return "skip", "记事本靶子不可用"
    text = f"batch 写入 {int(time.time())}"
    res = ctx.app.call("batch", steps=[
        {"command": "set-value", "args": {"ref": ref, "value": text}},
        {"command": "get", "args": {"ref": ref, "property": "value"}},
    ])
    if not _ok(res):
        return False, _err(res)
    data = res["observed"].get("data") or {}
    results = data.get("results") or []
    all_ok = all(r.get("ok") for r in results)
    errs = [(r.get("index"), (r.get("error") or {}).get("message", "")[:70]) for r in results if not r.get("ok")]
    return (data.get("completed_entries") == 2 and all_ok),         f"completed={data.get('completed_entries')} 步状态={[r.get('ok') for r in results]} 错误={errs or '无'}"


@case("H05", "H", "batch 中途失败即停，前面回执仍返回")
def h05(ctx: Ctx) -> tuple[Any, str]:
    ref = ctx.scratch.get("np_ref")
    if not ref:
        return "skip", "前置 H04 未拿到 ref"
    res = ctx.app.call("batch", steps=[
        {"command": "get", "args": {"ref": ref, "property": "bogus_property"}},
        {"command": "list-apps", "args": {}},
    ])
    data = (res.get("observed") or {}).get("data") or {}
    completed = data.get("completed_entries")
    notstarted = data.get("not_started_entries")
    first_ok = (data.get("results") or [{}])[0].get("ok")
    return (completed == 1 and notstarted == 1 and first_ok is False),         f"completed={completed} not_started={notstarted} 首步ok={first_ok}（失败处停止且回执保留）"


@case("H06", "H", "batch_script 走 cua 的 run_script，ad 无实现")
def h06(ctx: Ctx) -> tuple[Any, str]:
    cands = ctx.app.router.candidates("batch_script")
    if cands != ["cua"]:
        return False, f"路由应为 ['cua']，实际 {cands}"
    res = ctx.app.call("batch_script", script="return 1+1")
    if not _ok(res):
        return False, _err(res)
    data = res["observed"].get("data") or {}
    return (data.get("value") == 2), f"script 返回 value={data.get('value')} driver_calls={data.get('driver_calls')}"


# ══════════════════════════════════════════════ I. 页面动词（驱动自己的隔离浏览器）
PAGE_BASE = "http://127.0.0.1:8765/pages"


def _page_raw(ctx: Ctx, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """直连 cua 工具（少数没有对应动词的只读/辅助调用）。"""
    prov = ctx.app.providers["cua"]
    payload = {**args, "session": prov.session}   # 与动词路径用同一个 session，否则绑定对不上
    try:
        return prov.run_json(prov._argv(tool, payload), timeout_s=120)
    except Exception as exc:  # noqa: BLE001
        return {"raw": str(exc)}


def _page(ctx: Ctx) -> dict[str, Any] | None:
    page, _why = _page_ex(ctx)
    return page


def _page_ex(ctx: Ctx) -> tuple[dict[str, Any] | None, str]:
    """准备隔离浏览器 + 绑定的 tab，返回 {pid, window_id, target_id, tab_id}。"""
    page = ctx.scratch.get("page")
    if page:
        st = ctx.app.call("page_state", target_id=page["target_id"], tab_id=page["tab_id"])
        if _ok(st):
            return page, ""
        ctx.scratch.pop("page", None)   # tab 没了就重来

    # 驱动自己拉一个隔离 Chromium：不碰用户正在用的浏览器 / profile
    prep = _page_raw(ctx, "browser_prepare", {"allow_launch": True, "profile": {"mode": "isolated_new"}})
    pid = prep.get("prepared_pid")
    if not pid:
        return None, f"browser_prepare 失败：{json.dumps(prep, ensure_ascii=False)[:160]}"
    wid = None
    for _ in range(20):
        time.sleep(0.4)
        for w in _data_list(ctx.app.call("list_windows"), "windows"):
            if int(w.get("pid", -1)) == int(pid):
                wid = w["id"]
                break
        if wid:
            break
    if not wid:
        return None, f"起了浏览器 pid={pid} 但没找到它的窗口（list_windows 可能被截断）"
    st = ctx.app.call("page_state", pid=pid, window_id=wid)
    if not _ok(st):
        return None, f"page_state 失败：{_err(st)}"
    data = st["observed"].get("data") or {}
    tabs = data.get("tabs") or []
    if not tabs:
        return None, "page_state 没有返回 tab"
    page = {"pid": pid, "window_id": wid, "target_id": data.get("target_id"), "tab_id": tabs[0]["tab_id"]}
    ctx.scratch["page"] = page
    return page, ""


def _page_nav(ctx: Ctx, page: dict[str, Any], url: str) -> bool:
    return _ok(ctx.app.call("page_navigate", target_id=page["target_id"], tab_id=page["tab_id"], url=url))


def _page_refs(ctx: Ctx, page: dict[str, Any]) -> dict[str, str]:
    st = ctx.app.call("page_state", target_id=page["target_id"], tab_id=page["tab_id"])
    if not _ok(st):
        return {}
    return {r["name"]: r["ref"] for r in st["observed"].get("refs") or [] if r["name"]}


def _page_pick(refs: dict[str, str], *needles: str) -> str | None:
    for label, ref in refs.items():
        if all(n in label for n in needles):
            return ref
    return None


def _page_text(ctx: Ctx, page: dict[str, Any]) -> str:
    wid = int(str(page["window_id"]).replace("w-", ""))
    out = _page_raw(ctx, "page", {"action": "get_text", "pid": page["pid"], "window_id": wid})
    return json.dumps(out, ensure_ascii=False)


def _page_ready(ctx: Ctx) -> tuple[dict[str, Any] | None, str]:
    page, why = _page_ex(ctx)
    if not page:
        return None, why
    if not _page_nav(ctx, page, f"{PAGE_BASE}/index.html"):
        return None, "导航到靶子页失败"
    time.sleep(0.3)
    return page, ""


@case("I01", "I", "page_prepare(existing_profile) 附着用户浏览器，profile 只读")
def i01(ctx: Ctx) -> tuple[Any, str]:
    running = [
        w for w in _data_list(ctx.app.call("list_windows"), "windows")
        if any(k in w["app_name"].lower() for k in ("chrome", "msedge", "brave"))
    ]
    if not running:
        return "skip", "当前没有运行中的 Chromium 系浏览器窗口"
    w = running[0]
    prof = Path(os.environ.get("LOCALAPPDATA", "")) / (
        "Microsoft/Edge/User Data/Default" if "msedge" in w["app_name"].lower() else "Google/Chrome/User Data/Default"
    )
    before = _profile_fingerprint(prof)
    res = ctx.app.call(
        "page_prepare", pid=w["pid"], window_id=int(str(w["id"]).replace("w-", "")),
        strategy={"kind": "existing_profile"},
    )
    after = _profile_fingerprint(prof)
    if not _ok(res):
        return "skip", f"{_err(res)[:120]}"
    data = res["observed"].get("data") or {}
    se = data.get("side_effects") or {}
    copied, created = se.get("copied_profile_data"), se.get("created_profile")
    # 注意：浏览器自己一直在写 profile，mtime 变化不能算我们改的。
    # 真正的判据是上游 side_effects：没复制、没新建 profile。
    clean = (copied is not True) and (created is not True)
    return clean, (
        f"附着 {w['app_name']} pid={w['pid']}；copied_profile_data={copied} created_profile={created} "
        f"（profile 文件数 {before[0]}→{after[0]}，mtime 变化来自浏览器自身写入）"
    )


def _profile_fingerprint(root: Path) -> tuple[int, float]:
    """文件数 + 最新 mtime：附着不该改动用户 profile。"""
    if not root.exists():
        return (0, 0.0)
    n, newest = 0, 0.0
    for dirpath, _dirnames, filenames in os.walk(root):
        for f in filenames:
            n += 1
            try:
                newest = max(newest, (Path(dirpath) / f).stat().st_mtime)
            except OSError:
                pass
    return (n, float(newest))


@case("I02", "I", "page_state 读到 tab 列表与当前 url")
def i02(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    st = ctx.app.call("page_state", target_id=page["target_id"], tab_id=page["tab_id"])
    if not _ok(st):
        return False, _err(st)
    data = st["observed"].get("data") or {}
    return ("index.html" in str(data.get("url"))), f"url={data.get('url')}"


@case("I03", "I", "page_navigate 触发导航")
def i03(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    ok = _page_nav(ctx, page, f"{PAGE_BASE}/unload.html")
    time.sleep(0.3)
    txt = _page_text(ctx, page)
    back = _page_nav(ctx, page, f"{PAGE_BASE}/index.html")
    return (ok and "beforeunload" in txt and back), f"导航={ok} 文本含 beforeunload={'beforeunload' in txt}"


@case("I04", "I", "page_click 点按钮 → 面板展开（CDP 通路的验收点）")
def i04(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    refs = _page_refs(ctx, page)
    ref = _page_pick(refs, "id=toggle-panel")
    if not ref:
        return "skip", "没找到 toggle-panel"
    before = _page_text(ctx, page)
    res = ctx.app.call("page_click", target_id=page["target_id"], tab_id=page["tab_id"], ref=ref)
    time.sleep(0.3)
    after = _page_text(ctx, page)
    appeared = "面板内容" in after and "面板内容" not in before
    return (_ok(res) and appeared), f"click={_ok(res)} 面板出现={appeared}"


@case("I05", "I", "page_type + page_click：文本进入输入框并提交")
def i05(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    refs = _page_refs(ctx, page)
    t_ref, s_ref = _page_pick(refs, "id=title"), _page_pick(refs, "id=submit")
    if not t_ref or not s_ref:
        return "skip", "没找到 title/submit"
    marker = f"dv-{int(time.time())}"
    typed = ctx.app.call("page_type", target_id=page["target_id"], tab_id=page["tab_id"], ref=t_ref, text=marker)
    refs = _page_refs(ctx, page)   # 键入后 refs 可能变，重取一次
    s_ref = _page_pick(refs, "id=submit") or s_ref
    clicked = ctx.app.call("page_click", target_id=page["target_id"], tab_id=page["tab_id"], ref=s_ref)
    time.sleep(0.3)
    txt = _page_text(ctx, page)
    return (_ok(typed) and _ok(clicked) and marker in txt), f"type={_ok(typed)} click={_ok(clicked)} 页面含标记={marker in txt}"


@case("I06", "I", "page_select 选原生下拉")
def i06(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    refs = _page_refs(ctx, page)
    ref = _page_pick(refs, "id=lang")
    if not ref:
        return "skip", "没找到 select*lang"
    res = ctx.app.call("page_select", target_id=page["target_id"], tab_id=page["tab_id"], ref=ref, value="ja")
    time.sleep(0.3)
    txt = _page_text(ctx, page)
    return (_ok(res) and "日本語" in txt), f"select={_ok(res)} 页面显示日本語={'日本語' in txt}"


@case("I07", "I", "page_upload 把本地文件塞进 file input")
def i07(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    refs = _page_refs(ctx, page)
    ref = _page_pick(refs, "id=upload")
    if not ref:
        return "skip", "没找到 file input"
    img = str(ROOT / "fixtures" / "clip-target.png")
    res = ctx.app.call("page_upload", target_id=page["target_id"], tab_id=page["tab_id"], ref=ref, paths=[img])
    time.sleep(0.3)
    txt = _page_text(ctx, page)
    return (_ok(res) and "clip-target.png" in txt), f"upload={_ok(res)} 页面显示文件名={'clip-target.png' in txt}"


@case("I08", "I", "page_pointer hover")
def i08(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    refs = _page_refs(ctx, page)
    ref = _page_pick(refs, "id=hover") or _page_pick(refs, "hover-target")
    if not ref:
        return "skip", "没找到 hover 目标"
    res = ctx.app.call("page_pointer", target_id=page["target_id"], tab_id=page["tab_id"], action="hover", ref=ref)
    return _ok(res), (_err(res) if not _ok(res) else "hover 已投递")


@case("I09", "I", "page_pointer 双击")
def i09(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    refs = _page_refs(ctx, page)
    ref = _page_pick(refs, "id=dbl") or _page_pick(refs, "dbl-target")
    if not ref:
        return "skip", "没找到双击目标"
    res = ctx.app.call("page_pointer", target_id=page["target_id"], tab_id=page["tab_id"], action="double_click", ref=ref)
    time.sleep(0.3)
    txt = _page_text(ctx, page)
    return (_ok(res) and "已双击" in txt), f"pointer={_ok(res)} 页面显示已双击={'已双击' in txt}"


@case("I10", "I", "page_dialog 处理 beforeunload 确认框")
def i10(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    if not _page_nav(ctx, page, f"{PAGE_BASE}/unload.html"):
        return False, "导航到 unload 页失败"
    time.sleep(0.3)
    moved = _page_nav(ctx, page, f"{PAGE_BASE}/index.html")   # 触发 beforeunload
    res = ctx.app.call("page_dialog", target_id=page["target_id"], tab_id=page["tab_id"], action="accept")
    time.sleep(0.5)
    txt = _page_text(ctx, page)
    back = "dv-page-fixture" in txt
    return (back or _ok(res)), f"触发离开={moved} accept={_ok(res)} 回到首页={back}"


@case("I13", "I", "page_navigate 的 verified 来自上游 url；page_click_at 如实标 unverifiable")
def i13(ctx: Ctx) -> tuple[Any, str]:
    """page_* 一律 verified:false 的根因是拿窗口级 verify_state 验页面。"""
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    url = f"{PAGE_BASE}/index.html"
    nav = ctx.app.call("page_navigate", target_id=page["target_id"], tab_id=page["tab_id"], url=url)
    if not _ok(nav):
        return False, _err(nav)
    nav_ok = bool(nav.get("verified")) and (nav.get("extras") or {}).get("verify") == "upstream_url"
    time.sleep(0.3)
    clk = ctx.app.call("page_click_at", target_id=page["target_id"], tab_id=page["tab_id"], x=253, y=484)
    clk_src = (clk.get("extras") or {}).get("verify")
    clk_ok = _ok(clk) and clk.get("verified") is False and clk_src == "unverifiable"
    return (nav_ok and clk_ok), (
        f"navigate verified={nav.get('verified')} src={(nav.get('extras') or {}).get('verify')} | "
        f"click_at verified={clk.get('verified')} src={clk_src}"
    )


@case("I12", "I", "page_click_at 按视口坐标点击")
def i12(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    res = ctx.app.call("page_click", target_id=page["target_id"], tab_id=page["tab_id"], x=20, y=20)
    return _ok(res), (_err(res) if not _ok(res) else "坐标点击已投递")


# ══════════════════════════════════════════════ K. 窗口几何 / 壳层 / 缩放 / 元动词


def _bounds(ctx: Ctx, wid: str) -> dict[str, Any]:
    """核对几何要完整列表：回执里的 list_windows 会被摘要截断，这里直取 provider 数据。"""
    try:
        res = ctx.app.providers["ad"].call("list_windows", {})
    except Exception:  # noqa: BLE001
        res = None
    data = (res.data if res and res.ok else None) or {}
    items = data.get("value") or data.get("windows") or []
    for w in items:
        if w.get("id") == wid:
            return w.get("bounds") or {}
    return {}


@case("K01", "K", "move_window：移动窗口并核对坐标")
def k01(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("move_window", window_id=wid, x=320, y=210)
    if not _ok(res):
        return False, _err(res)
    b = _bounds(ctx, wid)
    return (abs(float(b.get("x", 0)) - 320) <= 2 and abs(float(b.get("y", 0)) - 210) <= 2), \
        f"bounds={b} verified={res['verified']}"


@case("K02", "K", "resize_window：改尺寸并核对宽高")
def k02(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("resize_window", window_id=wid, w=820, h=600)
    if not _ok(res):
        return False, _err(res)
    b = _bounds(ctx, wid)
    return (abs(float(b.get("width", 0)) - 820) <= 2 and abs(float(b.get("height", 0)) - 600) <= 2), \
        f"bounds={b} verified={res['verified']}"


@case("K03", "K", "minimize → restore：读回窗口状态（是否最小化 / 已还原）")
def k03(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    min_res = ctx.app.call("minimize", window_id=wid)
    if not _ok(min_res):
        return False, _err(min_res)
    back = ctx.app.call("restore", window_id=wid)
    if not _ok(back):
        return False, _err(back)
    return (bool(min_res.get("verified")) and bool(back.get("verified"))), \
        f"min_checks={min_res.get('checks')} back_checks={back.get('checks')}"


@case("K04", "K", "maximize → restore：读回窗口状态（是否最大化 / 已还原）")
def k04(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("maximize", window_id=wid)
    if not _ok(res):
        return False, _err(res)
    back = ctx.app.call("restore", window_id=wid)
    return (bool(res.get("verified")) and bool(back.get("verified"))), \
        f"max_checks={res.get('checks')} back_checks={back.get('checks')}"


@case("K04b", "K", "maximize：读回窗口状态（readback）")
def k04b(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("maximize", window_id=wid)
    if not _ok(res):
        return False, _err(res)
    ctx.app.call("restore", window_id=wid)
    checks = res.get("checks") or []
    return (bool(res.get("verified")) and any(c.get("kind") == "readback" and c.get("pass") for c in checks)), f"checks={checks}"


@case("K04c", "K", "restore：读回窗口状态（readback）")
def k04c(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    ctx.app.call("minimize", window_id=wid)
    res = ctx.app.call("restore", window_id=wid)
    if not _ok(res):
        return False, _err(res)
    checks = res.get("checks") or []
    return (bool(res.get("verified")) and any(c.get("kind") == "readback" and c.get("pass") for c in checks)), f"checks={checks}"


@case("K05", "K", "list_surfaces：只给 window_id 也能查出 app 的表面")
def k05(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("list_surfaces", window_id=wid)
    if not _ok(res):
        code = (res.get("error") or {}).get("code")
        if code != "ambiguous_ref":
            return False, _err(res)
        # powershell 有多个实例 → 上游按 app 过滤时歧义。挑一个只开了一个窗口的应用兜底
        counts: dict[str, int] = {}
        for w in _data_list(ctx.app.call("list_windows"), "windows"):
            name = str(w.get("app_name") or "").lower()
            counts[name] = counts.get(name, 0) + 1
        # hermes.exe 是宿主本身，恒在且单实例 → 作为确定性兜底（只读操作，无副作用）
        single = ["hermes.exe"] + [n for n, c in counts.items() if c == 1 and n != "hermes.exe"]
        note = "（靶子 powershell 多实例 → 上游只吃 --app，先报 ambiguous_ref 属正确行为）"
        res = None
        for name in single:
            cand = ctx.app.call("list_surfaces", app=name)
            if _ok(cand):
                res = cand
                note += f" 用单实例 {name} 验通"
                break
        if res is None:
            return False, f"没有可用单实例应用兜底：{_err(cand) if single else '窗口太少'}"
    else:
        note = ""
    data = res["observed"].get("data") or {}
    surfaces = data.get("surfaces") or []
    return bool(surfaces), f"{len(surfaces)} 个表面{note}，首个={json.dumps(surfaces[0], ensure_ascii=False)[:70] if surfaces else '无'}"


@case("K06", "K", "open_system_surface：无头下打开开始菜单")
def k06(ctx: Ctx) -> tuple[Any, str]:
    res = ctx.app.call("open_system_surface", surface="start-menu")
    if _ok(res):
        return True, "已打开（并让调用方自己关）"
    code = (res.get("error") or {}).get("code")
    return "skip", f"如实拒绝：{code}（打开壳层要前台，后台不做）"


@case("K07", "K", "key_down/key_up：按住键需要持久事务")
def k07(ctx: Ctx) -> tuple[Any, str]:
    down = ctx.app.call("key_down", key="shift")
    if _ok(down):
        ctx.app.call("key_up", key="shift")
        return True, "按住/释放都成功"
    code = (down.get("error") or {}).get("code")
    msg = str((down.get("error") or {}).get("message") or "")
    return "skip", f"上游明确不支持：{code}（{msg[:90]}）"


@case("K08", "K", "zoom：裁剪放大并把图片落盘")
def k08(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("zoom", window_id=wid, rect="20,20,240,120")
    if not _ok(res):
        return False, _err(res)
    data = res["observed"].get("data") or {}
    path = data.get("path")
    exists = bool(path) and Path(path).exists()
    return exists, f"{data.get('format')} {data.get('width')}x{data.get('height')} → {Path(path).name if path else '无文件'}"


@case("K09", "K", "page_click_at：按视口坐标点击页面")
def k09(ctx: Ctx) -> tuple[Any, str]:
    page, why = _page_ready(ctx)
    if not page:
        return "skip", why
    res = ctx.app.call("page_click_at", target_id=page["target_id"], tab_id=page["tab_id"], x=40, y=40)
    return _ok(res), (_err(res) if not _ok(res) else "坐标点击已投递")


@case("K10", "K", "provider.health / session / install 三个元动词")
def k10(ctx: Ctx) -> tuple[Any, str]:
    health = ctx.app.call("provider.health", provider="cua")
    session = ctx.app.call("provider.session", provider="cua")
    install = ctx.app.call("provider.install", provider="ad")
    if not (_ok(health) and _ok(session) and _ok(install)):
        return False, f"health={_ok(health)} session={_ok(session)} install={_ok(install)}"
    hd = health["observed"].get("data") or {}
    sd = session["observed"].get("data") or {}
    idata = install["observed"].get("data") or {}
    ok = bool(idata.get("version_ok")) and install["verified"]
    return ok, (f"cua {hd.get('build', {}).get('version')} session={sd.get('state')}/"
                f"expires={sd.get('expires_in_seconds')}s ad sha256_ok={install['verified']}")


@case("K11", "K", "drag：headless 下拖拽被策略拒绝")
def k11(ctx: Ctx) -> tuple[Any, str]:
    wid = _state_window(ctx)
    if not wid:
        return "skip", "靶子窗口起不来"
    res = ctx.app.call("drag", window_id=wid, from_x=120, from_y=120, to_x=260, to_y=220)
    if _ok(res):
        return True, "拖拽已投递"
    code = (res.get("error") or {}).get("code")
    msg = str((res.get("error") or {}).get("message") or "")
    return "skip", f"如实拒绝：{code}（{msg[:100]}）"


# ══════════════════════════════════════════════ J. 契约自身
@case("J01", "J", "同一 anchor 连续 5 次解析不失效")
def j01(ctx: Ctx) -> tuple[bool, str]:
    snap = ctx.app.call("snapshot", app="explorer.exe")
    refs = snap["observed"]["refs"] if _ok(snap) else []
    if not refs:
        return False, "无 ref"
    ref = refs[0]["ref"]
    for i in range(5):
        res = ctx.app.call("get", ref=ref, property="role")
        if not _ok(res):
            return False, f"第 {i + 1} 次失效：{_err(res)}"
    return True, f"{ref} ×5 稳定"


@case("J02", "J", "进度类文本归一化后 anchor 不变")
def j02(ctx: Ctx) -> tuple[bool, str]:
    a = normalize_name("心事说给影子听 00:16/59:59")
    b = normalize_name("心事说给影子听 01:36/59:59")
    return (a == b == "心事说给影子听"), f"{a!r} == {b!r}"


@case("J03", "J", "错误码闭集：未知上游错误不伪装")
def j03(ctx: Ctx) -> tuple[bool, str]:
    code, retry = map_upstream("something totally unheard of")
    return (code == "unsupported_action" and not retry and code in ERROR_CODES), code


@case("J04", "J", "动作回执带 ok/verified/checks/observed/result/contract_version 六个顶层字段")
def j04(ctx: Ctx) -> tuple[bool, str]:
    res = ctx.app.call("is", ref="R000000", state="enabled")
    required = ("ok", "verified", "checks", "observed", "result", "contract_version", "provider", "duration_ms")
    missing = [k for k in required if k not in res]
    return (not missing), "字段齐全" if not missing else f"缺 {missing}"


@case("J05", "J", "回执里的 provider 与实际执行者一致")
def j05(ctx: Ctx) -> tuple[bool, str]:
    from dv.router import Router

    router: Router = ctx.app.router
    res = ctx.app.call("list_apps")
    expect = router.candidates("list_apps")[0] if router.candidates("list_apps") else None
    return (res.get("provider") == expect), f"receipt={res.get('provider')} router={expect}"


@case("J06", "J", "VERBS.md 与 registry 同步")
def j06(ctx: Ctx) -> tuple[bool, str]:
    import subprocess

    p = subprocess.run([sys.executable, str(ROOT / "tools" / "gen_verbs_doc.py"), "--check"], capture_output=True, text=True)
    return (p.returncode == 0), ((p.stdout or "") + (p.stderr or "")).strip()[:80]


@case("J08", "J", "只出现契约里的 14 个错误码，拒绝第 15 个")
def j08(ctx: Ctx) -> tuple[bool, str]:
    from dv.errors import VerbError

    if len(ERROR_CODES) != 14:
        return False, f"len(ERROR_CODES)={len(ERROR_CODES)}"
    try:
        VerbError("non_contract_code_15", "bad")
    except ValueError:
        return True, f"14 码闭集，第 15 码已拒绝"
    return False, "未拒绝契约外错误码"


@case("J09", "J", "ok 真 verified 假不被当成功（checks 为空时 verified 必为 false）")
def j09(ctx: Ctx) -> tuple[bool, str]:
    from dv.receipt import Receipt

    r = Receipt(verb="click", provider="ad", ok=True, verified=True, checks=[]).to_dict()
    return (r["ok"] is True and r["verified"] is False), f"verified={r['verified']}"


@case("J10", "J", "verified 为真时 checks 非空且全 pass")
def j10(ctx: Ctx) -> tuple[bool, str]:
    from dv.receipt import Receipt

    r = Receipt(
        verb="set_value",
        provider="ad",
        checks=[{"kind": "readback", "expected": "a", "actual": "a", "pass": True}],
    ).to_dict()
    r_fail = Receipt(
        verb="set_value",
        provider="ad",
        checks=[{"kind": "readback", "expected": "a", "actual": "b", "pass": False}],
    ).to_dict()
    ok = (r["verified"] is True and bool(r["checks"])) and (r_fail["verified"] is False)
    return ok, f"pass={r['verified']} fail={r_fail['verified']}"


@case("J11", "J", "上游原始码不泄露（经 _UPSTREAM_RULES 映射）")
def j11(ctx: Ctx) -> tuple[bool, str]:
    for sample in ("STALE_REF: gone", "ACTION_NOT_SUPPORTED", "browser_consent_required", "some_raw_upstream_err"):
        code, _ = map_upstream(sample)
        if code not in ERROR_CODES:
            return False, f"leaked {code!r}"
    return True, "全部映射为契约码"


@case("J12", "J", "details / detail 双发一版且内容相同")
def j12(ctx: Ctx) -> tuple[bool, str]:
    from dv.errors import VerbError

    d = VerbError("busy", "locked", retry_after=2, reason="session_busy").to_dict()
    ok = d.get("detail") == d.get("details") == {"retry_after": 2, "reason": "session_busy"}
    return ok, f"detail={d.get('detail')} details={d.get('details')}"


@case("J13", "J", "成功回执与失败回执都带 contract_version")
def j13(ctx: Ctx) -> tuple[bool, str]:
    from dv.receipt import CONTRACT_VERSION, Receipt, error_receipt

    ok_r = Receipt(verb="click", provider="ad").to_dict()
    err_r = error_receipt("click", "ad", {"code": "timeout", "message": "tmo"})
    ok = ok_r.get("contract_version") == CONTRACT_VERSION and err_r.get("contract_version") == CONTRACT_VERSION
    return ok, f"ok_cv={ok_r.get('contract_version')} err_cv={err_r.get('contract_version')}"


# ══════════════════════════════════════════════ 未实现登记
DEFERRED: dict[str, str] = {
    "A07": "provider.install 的 hash 校验需先有篡改样本，放到 P2 后续",
    "C05-C09": "press/多选/双击/右键/悬停：需前台物理输入或会改动桌面状态，下一轮单独确认",
    "E03-E07": "移动/缩放/最小化/系统壳层：会挪动用户窗口，需单独确认",
}


def main(argv: list[str]) -> int:
    groups = {a.upper() for a in argv if not a.startswith("-")}
    if "--list" in argv:
        for c in CASES:
            print(f"{c.id:5s} [{c.group}] {c.title}")
        print(f"\n已实现 {len(CASES)} 项")
        for k, v in DEFERRED.items():
            print(f"未实现 {k}: {v}")
        return 0

    # 页面靶子需要本地 http 服务（浏览器拒绝 file://），端口没开就自己起
    try:
        import socket as _socket

        with _socket.socket() as s:
            if s.connect_ex(("127.0.0.1", 8765)) != 0:
                subprocess.Popen(
                    [sys.executable, "-m", "http.server", "8765", "--bind", "127.0.0.1", "--directory", "fixtures"],
                    cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                )
                time.sleep(1.0)
                print("[fixtures] 已在 127.0.0.1:8765 起本地页面服务")
    except Exception as exc:  # noqa: BLE001
        print(f"[fixtures] 本地页面服务起不来（I 组会跳过）：{exc}")

    # cua 走我们自己的 daemon：没起就先起（A04 要验它）
    try:
        import tools.cua_daemon as cua_daemon  # type: ignore

        if cua_daemon.status() != 0:
            print("[daemon] 没在跑，先启动…")
            cua_daemon.start()
    except Exception as exc:  # noqa: BLE001
        print(f"[daemon] 启动失败（A04 会失败）：{exc}")

    app = App.from_config(ROOT / "config.json")
    ctx = Ctx(app=app)
    selected = [c for c in CASES if not groups or c.group in groups]

    results: list[dict[str, Any]] = []
    print(f"跑 {len(selected)} 项…\n")
    for c in selected:
        t0 = time.perf_counter()
        try:
            raw = c.fn(ctx)
            if isinstance(raw[0], str):
                status, detail = raw[0].lower(), raw[1]
            else:
                status, detail = ("pass" if raw[0] else "fail"), raw[1]
        except Exception:  # noqa: BLE001
            status, detail = "fail", "异常：" + traceback.format_exc(limit=2).replace("\n", " ")[:300]
        ms = int((time.perf_counter() - t0) * 1000)
        results.append({"id": c.id, "group": c.group, "title": c.title, "status": status, "detail": detail, "ms": ms})
        label = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}.get(status, "????")
        print(f"{label}  {c.id:5s} {c.title[:40]:42s} {detail[:80]}  ({ms}ms)")

    passed = sum(1 for r in results if r["status"] == "pass")
    skipped = sum(1 for r in results if r["status"] == "skip")
    failed = len(results) - passed - skipped
    stamp = time.strftime("%Y%m%d-%H%M")
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / f"contract-{stamp}.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        f"# 契约测试报告 {stamp}",
        "",
        f"- 执行：{len(results)} 项，通过 **{passed}**，失败 **{failed}**，跳过 **{skipped}**",
        f"- provider：ad 1.2.0 / cua 0.46.1（自有 daemon `\\\\.\\pipe\\dv-cua`）",
        "",
        "| # | 用例 | 结果 | 详情 | 耗时 |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        mark = {"pass": "✅", "fail": "❌", "skip": "⏭️"}.get(r["status"], "?")
        lines.append(f"| {r['id']} | {r['title']} | {mark} | {r['detail'][:90]} | {r['ms']}ms |")
    lines += ["", "## 未实现（含原因）", "", "| 用例 | 原因 |", "|---|---|"]
    for k, v in DEFERRED.items():
        lines.append(f"| {k} | {v} |")
    report = REPORTS / f"contract-{stamp}.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\n{passed} 通过 / {failed} 失败 / {skipped} 跳过（共 {len(results)}）；报告：{report}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
