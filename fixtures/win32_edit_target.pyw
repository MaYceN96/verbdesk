"""靶子：标题稳定的 Win32 host 窗口，内含获得焦点的原生 EDIT 控件。

为什么需要它：Tk 自绘控件和 WPF/XAML 控件都不接受后台 PostMessage(WM_CHAR)，
所以「无 ref 的 type」（向焦点输入）只有原生 EDIT 能当靶子。实测：
  type(text="hello", window_id=本窗口)  → provider=cua、ok=true、EDIT 读回 "hello"
  而同一调用打 WPF 文本框 → cua 回 background_unavailable → needs_foreground

跑：pythonw fixtures/win32_edit_target.pyw
"""
import ctypes
import ctypes.wintypes as wt


u = ctypes.windll.user32
k = ctypes.windll.kernel32

u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u.DefWindowProcW.restype = ctypes.c_ssize_t
u.CreateWindowExW.restype = wt.HWND
u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                             ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
k.GetModuleHandleW.restype = wt.HINSTANCE
k.GetModuleHandleW.argtypes = [wt.LPCWSTR]

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
CS_HREDRAW, CS_VREDRAW = 0x2, 0x1
WS_OVERLAPPEDWINDOW, WS_VISIBLE, WS_CHILD, WS_TABSTOP = 0x00CF0000, 0x10000000, 0x40000000, 0x10000
WM_CLOSE, IDC_ARROW = 0x0010, 32512


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
    ]


def proc(hwnd, msg, wparam, lparam):
    if msg == WM_CLOSE:
        u.PostQuitMessage(0)
        return 0
    return u.DefWindowProcW(hwnd, msg, wparam, lparam)


def main() -> None:
    hinst = k.GetModuleHandleW(None)
    host = u.CreateWindowExW(0, "STATIC", "dv-edit-host", WS_OVERLAPPEDWINDOW | WS_VISIBLE | 0x0080,
                             100, 100, 420, 200, None, None, hinst, None)
    edit = u.CreateWindowExW(0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_TABSTOP | 0x0004,
                             12, 12, 380, 28, host, None, hinst, None)
    buttons = []
    for index in range(360):
        label = "重复目标" if index in (358, 359) else f"项目 {index:03d}"
        style = WS_CHILD | WS_VISIBLE | WS_TABSTOP | (0x00000003 if index in (358, 359) else 0)
        button = u.CreateWindowExW(0, "BUTTON", label, style,
                                   12, 48 + index * 32, 220, 28, host, None, hinst, None)
        buttons.append(button)

    u.SetFocus(edit)
    msg = wt.MSG()
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        u.TranslateMessage(ctypes.byref(msg))
        u.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    main()
