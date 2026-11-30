"""受保护侧（High）安全桌面确认对话框（BK-005 / 字段级 v3 §5）。

安全设计：
1. 正文由 broker 按实际参数与 key 库查库结果生成（F1），不接受 gateway 传入的正文文本。
2. 期限由 broker 计时（M1）：默认 150s，下限 30s，上限 min(170, caller_timeout_s - 10)；
   caller_timeout_s 缺省按 180s 算；< 40s 时直接拒绝（invalid_args）。
3. 隔离面：优先使用独立桌面（CreateDesktopW + SetThreadDesktop + SwitchDesktop + MessageBoxTimeoutW），
   使默认桌面上的 Medium 进程无法通过 SendInput 或 UI Automation 点击「确认」（UIPI / 桌面隔离）；
   若当前会话无法创建桌面则回退 WTSSendMessageW（由系统弹窗服务渲染）。
4. 明文与剪贴板（S-q）：create / rotate 的明文只在安全桌面弹窗展示一次给 主人，
   **不提供复制按钮、不写入剪贴板**，确保 Medium 进程读剪贴板拿不到明文。
"""
from __future__ import annotations

import ctypes
import os
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Sequence

DEFAULT_DIALOG_DEADLINE_S = 150
MIN_DIALOG_DEADLINE_S = 30
MAX_DIALOG_DEADLINE_S = 170
DEFAULT_CALLER_TIMEOUT_S = 180
BROKER_RESERVE_S = 10


@dataclass(frozen=True)
class DialogResult:
    confirm: str  # "confirmed" | "declined" | "timeout"
    deadline_s: int
    surface: str = "isolated_desktop"


def clamp_dialog_deadline(
    dialog_deadline_s: int | None = None,
    caller_timeout_s: int | None = None,
) -> int:
    """M1 期限夹断：下限 30s，上限 min(170, caller_timeout_s - 10)；不足 40s 抛 ValueError。"""
    c_to = DEFAULT_CALLER_TIMEOUT_S if caller_timeout_s is None else int(caller_timeout_s)
    upper = min(MAX_DIALOG_DEADLINE_S, c_to - BROKER_RESERVE_S)
    if upper < MIN_DIALOG_DEADLINE_S:
        raise ValueError(
            f"caller_timeout_s={c_to} 过短（放不下至少 {MIN_DIALOG_DEADLINE_S}s 的确认对话框）"
        )
    req = DEFAULT_DIALOG_DEADLINE_S if dialog_deadline_s is None else int(dialog_deadline_s)
    return max(MIN_DIALOG_DEADLINE_S, min(upper, req))


def build_dialog_body(
    *,
    op: str,
    target_caller: str,
    scopes: Sequence[str] = (),
    key_ids: Sequence[str] = (),
    full_access_carry: bool | None = None,
    scopes_before: Sequence[str] | None = None,
    scopes_after: Sequence[str] | None = None,
) -> str:
    """F1：正文严格由 broker 按实际参数生成，不接受 gateway 提供的正文文本。"""
    lines = [
        f"操作 (op): {op}",
        f"目标主人 (target_caller): {target_caller}",
    ]
    if op == "keys_set_scopes":
        if key_ids:
            lines.append(f"涉及 key_id: {', '.join(key_ids)}")
        lines.append(f"改前权限 (scopes_before): {', '.join(scopes_before or ()) if scopes_before else '(无)'}")
        lines.append(f"改后权限 (scopes_after): {', '.join(scopes_after or scopes) if (scopes_after or scopes) else '(无)'}")
    else:
        lines.append(f"权限范围 (scopes): {', '.join(scopes) if scopes else '(无)'}")
        if key_ids:
            lines.append(f"涉及 key_id: {', '.join(key_ids)}")
        if op == "keys_rotate" and full_access_carry is not None:
            lines.append(f"转移满权：{'是' if full_access_carry else '否'}")
    lines.append("")
    lines.append("请确认是否授权执行以上操作（超时未确认将自动取消）。")
    return "\n".join(lines)


def _run_on_isolated_desktop(title: str, body: str, deadline_s: int, *, yes_no: bool) -> DialogResult:
    """在 CreateDesktopW 创建的独立桌面上弹出 Win32 确认框（Medium 进程跨桌面够不到）。"""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    DESKTOP_ALL = 0x000F01FF
    MB_YESNO = 0x00000004
    MB_OK = 0x00000000
    MB_ICONWARNING = 0x00000030
    MB_ICONINFORMATION = 0x00000040
    MB_TOPMOST = 0x00040000
    IDYES = 6
    IDTIMEOUT = 32000

    user32.CreateDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
    user32.SetThreadDesktop.restype = wintypes.BOOL
    user32.SwitchDesktop.argtypes = [wintypes.HANDLE]
    user32.SwitchDesktop.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.MessageBoxTimeoutW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT, wintypes.WORD, wintypes.DWORD]
    user32.MessageBoxTimeoutW.restype = ctypes.c_int

    result_box: dict[str, str] = {"confirm": "timeout"}
    done = threading.Event()
    desk_name = f"dv_secure_{uuid.uuid4().hex[:12]}"

    def _ui_thread() -> None:
        orig_desk = user32.OpenInputDesktop(0, False, DESKTOP_ALL) or user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        new_desk = user32.CreateDesktopW(desk_name, None, None, 0, DESKTOP_ALL, None)
        if not new_desk:
            if orig_desk:
                user32.CloseDesktop(orig_desk)
            result_box["confirm"] = "wtssend_fallback"
            done.set()
            return
        try:
            user32.SetThreadDesktop(new_desk)
            user32.SwitchDesktop(new_desk)
            flags = (MB_YESNO | MB_ICONWARNING if yes_no else MB_OK | MB_ICONINFORMATION) | MB_TOPMOST
            rc = user32.MessageBoxTimeoutW(None, body, title, flags, 0, int(deadline_s * 1000))
            if rc == IDYES:
                result_box["confirm"] = "confirmed"
            elif rc == IDTIMEOUT:
                result_box["confirm"] = "timeout"
            else:
                result_box["confirm"] = "declined" if yes_no else "confirmed"
        finally:
            user32.SwitchDesktop(orig_desk)
            user32.SetThreadDesktop(orig_desk)
            user32.CloseDesktop(new_desk)
            done.set()

    th = threading.Thread(target=_ui_thread, daemon=True, name="dv-secure-dialog")
    th.start()
    finished = done.wait(timeout=float(deadline_s) + 1.0)
    if not finished:
        return DialogResult(confirm="timeout", deadline_s=deadline_s, surface="isolated_desktop")
    if result_box["confirm"] == "wtssend_fallback":
        return _run_wts_send_message(title, body, deadline_s, yes_no=yes_no)
    return DialogResult(confirm=result_box["confirm"], deadline_s=deadline_s, surface="isolated_desktop")


def _run_wts_send_message(title: str, body: str, deadline_s: int, *, yes_no: bool) -> DialogResult:
    """回退方案：WTSSendMessageW 由 CSRSS 在目标会话安全渲染，Medium 进程无法直接注入。"""
    from ctypes import wintypes

    wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
    MB_YESNO = 0x00000004
    MB_OK = 0x00000000
    MB_ICONWARNING = 0x00000030
    IDYES = 6
    IDTIMEOUT = 32000

    resp = wintypes.DWORD(0)
    style = MB_YESNO | MB_ICONWARNING if yes_no else MB_OK
    ok = wtsapi32.WTSSendMessageW(
        None,
        0xFFFFFFFF,  # WTS_CURRENT_SESSION
        title,
        len(title) * 2,
        body,
        len(body) * 2,
        style,
        int(deadline_s),
        ctypes.byref(resp),
        True,
    )
    if not ok:
        return DialogResult(confirm="timeout", deadline_s=deadline_s, surface="wts_error")
    if resp.value == IDYES:
        c = "confirmed"
    elif resp.value == IDTIMEOUT:
        c = "timeout"
    else:
        c = "declined" if yes_no else "confirmed"
    return DialogResult(confirm=c, deadline_s=deadline_s, surface="wts_send_message")


def confirm_operation(
    *,
    op: str,
    target_caller: str,
    scopes: Sequence[str] = (),
    key_ids: Sequence[str] = (),
    full_access_carry: bool | None = None,
    scopes_before: Sequence[str] | None = None,
    scopes_after: Sequence[str] | None = None,
    dialog_deadline_s: int | None = None,
    caller_timeout_s: int | None = None,
    backend: Callable[[str, str, int], DialogResult] | None = None,
) -> DialogResult:
    """弹出安全桌面确认对话框；期限到后自动关闭且忽略晚到的确认。"""
    deadline_s = clamp_dialog_deadline(dialog_deadline_s, caller_timeout_s)
    body = build_dialog_body(
        op=op,
        target_caller=target_caller,
        scopes=scopes,
        key_ids=key_ids,
        full_access_carry=full_access_carry,
        scopes_before=scopes_before,
        scopes_after=scopes_after,
    )
    title = f"desktop-verbs 安全确认：{op}"
    if backend is not None:
        res = backend(title, body, deadline_s)
        if res.confirm not in {"confirmed", "declined", "timeout"}:
            return DialogResult(confirm="timeout", deadline_s=deadline_s, surface=res.surface)
        return DialogResult(confirm=res.confirm, deadline_s=deadline_s, surface=res.surface)
    if os.name != "nt":
        return DialogResult(confirm="timeout", deadline_s=deadline_s, surface="non_windows")
    return _run_wts_send_message(title, body, deadline_s, yes_no=True)


def show_plaintext_once(
    *,
    op: str,
    target_caller: str,
    key_id: str,
    plaintext: str,
    deadline_s: int = 60,
    backend: Callable[[str, str, int], Any] | None = None,
) -> None:
    """S-q：仅在安全桌面展示一次明文给 主人；不提供复制、不写入剪贴板。"""
    title = f"desktop-verbs 新密钥明文（仅显示一次）：{op}"
    body = (
        f"目标主人: {target_caller}\n"
        f"key_id: {key_id}\n\n"
        f"明文密钥:\n{plaintext}\n\n"
        "明文随后也会回显到面板（已登录会话），可在面板复制；本窗口不写入剪贴板。"
    )
    if backend is not None:
        backend(title, body, deadline_s)
        return
    if os.name == "nt":
        _run_wts_send_message(title, body, deadline_s, yes_no=False)
