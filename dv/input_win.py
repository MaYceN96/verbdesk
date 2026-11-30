"""本地物理输入（ctypes，无第三方依赖）。

只做一件事：**在绝对屏幕坐标上点一下**。存在的理由：
- ad 的 `mouse-click --xy` 必须要 `--headed`（启动 flag），而我们默认跑 headless；
- cua 没有 `click_at` 这个工具（`ACTION_NOT_SUPPORTED`），它只能按 element_token 点；
- Qt 类目标（微信）又没有 element_token 可用。

所以「点进输入框」这一步只能自己做。副作用：**会移动用户的鼠标**，所以只在调用方显式给了
坐标时才做（`paste_text(click_at=…)`），不做任何隐式点击。
"""
from __future__ import annotations

import ctypes
import sys
import time
from typing import Any

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010

_BUTTONS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
}


class PhysicalInputUnavailable(RuntimeError):
    """非 Windows 或调用失败。"""


def click_at(x: int, y: int, *, button: str = "left", settle_ms: int = 30) -> dict[str, Any]:
    """把鼠标移到 (x, y) 并按一下。坐标是**绝对屏幕像素**。"""
    if sys.platform != "win32":
        raise PhysicalInputUnavailable("物理点击目前只实现了 Windows（ctypes user32）")
    down, up = _BUTTONS.get(button.lower(), _BUTTONS["left"])
    user32 = ctypes.windll.user32
    if not user32.SetCursorPos(int(x), int(y)):
        raise PhysicalInputUnavailable(f"SetCursorPos({x},{y}) 失败（权限或坐标越界）")
    time.sleep(max(0, settle_ms) / 1000.0)
    user32.mouse_event(down, 0, 0, 0, 0)
    user32.mouse_event(up, 0, 0, 0, 0)
    return {"x": int(x), "y": int(y), "button": button.lower()}
