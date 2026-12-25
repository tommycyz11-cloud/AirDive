"""Day 1-2 纯 Win32 SendInput 执行器（零 PowerShell、零 SetCursorPos 混用）。

核心设计（对齐 v2.1 + 备忘 1、2、5）：
1. 所有鼠标移动、点击、拖拽、滚轮、快捷键全部走 SendInput，并在 dwExtraInfo 写入
   程序专属魔数 SKYDIVE_EXTRA_MAGIC，方便独立钩子子进程 100% 识别自身注入事件。
2. 遮挡校验严格使用 GetAncestor(WindowFromPoint(x, y), GA_ROOT) 取顶层窗口比对，
   彻底避免 Chromium/Electron 子控件 HWND 误报“被遮挡”。
3. 点击前预判目标窗口完整性级别（UIPI 管理员窗口检测）与前台激活状态（防首击吞噬）。
4. 提供 release_all_modifiers()，急停/异常/退出时强制释放所有修饰键与鼠标键，绝不卡键。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from dataclasses import dataclass
from typing import Iterable, Optional, Tuple

from app.core.dpi import enable_per_monitor_dpi_v2, physical_to_normalized_virtual

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

# 程序专属注入魔数（钩子子进程用它识别自身 SendInput 事件）
SKYDIVE_EXTRA_MAGIC = 0x534B5944  # ASCII "SKYD"

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

GA_ROOT = 2
SW_RESTORE = 9

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenIntegrityLevel = 25
SECURITY_MANDATORY_HIGH_RID = 0x00003000

# 常用虚拟键码
VK_MAP = {
    "ctrl": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "shift": 0x10,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "alt": 0x12,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
}
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i


ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", wintypes.DWORD),
    ]


class TOKEN_MANDATORY_LABEL(ctypes.Structure):
    _fields_ = [("Label", SID_AND_ATTRIBUTES)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetCursorInfo.restype = wintypes.BOOL
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)


@dataclass
class ActionResult:
    ok: bool
    status: str  # "DISPATCHED" | "DEFINITE_FAIL" | "BLOCKED_UIPI" | "BLOCKED_OCCLUDED"
    reason: str = ""
    actual_pos: Optional[Tuple[int, int]] = None


def _send_inputs(inputs: list[INPUT]) -> int:
    arr = (INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))


def get_cursor_pos() -> Tuple[int, int]:
    enable_per_monitor_dpi_v2()
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def get_cursor_handle() -> int:
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if user32.GetCursorInfo(ctypes.byref(ci)):
        return int(ci.hCursor or 0)
    return 0


def get_root_window_at(x: int, y: int) -> int:
    """获取坐标点下最顶层窗口的根 HWND（先经 GetAncestor(GA_ROOT) 消除子控件句柄误判）。"""
    enable_per_monitor_dpi_v2()
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    if not hwnd:
        return 0
    root = user32.GetAncestor(hwnd, GA_ROOT)
    return int(root or hwnd)


def is_window_elevated(hwnd: int) -> Optional[bool]:
    """预判目标窗口所属进程是否为高完整性级别（管理员窗口，会触发 UIPI 拦截）。
    返回 True=管理员/受保护，False=普通权限，None=无法判定。
    """
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not hproc:
        # 普通进程打不开高权限/受保护进程时通常返回 ERROR_ACCESS_DENIED (5)
        return ctypes.get_last_error() == 5
    try:
        htoken = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
            return ctypes.get_last_error() == 5
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(htoken, TokenIntegrityLevel, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                return None
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(htoken, TokenIntegrityLevel, buf, needed.value, ctypes.byref(needed)):
                return None
            tml = ctypes.cast(buf, ctypes.POINTER(TOKEN_MANDATORY_LABEL)).contents
            sid = tml.Label.Sid
            count_ptr = advapi32.GetSidSubAuthorityCount(sid)
            if not count_ptr:
                return None
            sub_idx = count_ptr.contents.value - 1
            rid_ptr = advapi32.GetSidSubAuthority(sid, sub_idx)
            if not rid_ptr:
                return None
            return bool(rid_ptr.contents.value >= SECURITY_MANDATORY_HIGH_RID)
        finally:
            kernel32.CloseHandle(htoken)
    finally:
        kernel32.CloseHandle(hproc)


def is_current_process_elevated() -> bool:
    return bool(is_window_elevated(int(user32.GetForegroundWindow() or 0))) if False else _self_elevated()


def _self_elevated() -> bool:
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, ctypes.windll.kernel32.GetCurrentProcessId())
    if not hproc:
        return False
    try:
        htoken = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
            return False
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(htoken, TokenIntegrityLevel, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                return False
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(htoken, TokenIntegrityLevel, buf, needed.value, ctypes.byref(needed)):
                return False
            tml = ctypes.cast(buf, ctypes.POINTER(TOKEN_MANDATORY_LABEL)).contents
            sid = tml.Label.Sid
            count = advapi32.GetSidSubAuthorityCount(sid).contents.value
            rid = advapi32.GetSidSubAuthority(sid, count - 1).contents.value
            return bool(rid >= SECURITY_MANDATORY_HIGH_RID)
        finally:
            kernel32.CloseHandle(htoken)
    finally:
        kernel32.CloseHandle(hproc)


def activate_window(hwnd: int, wait_ms: int = 80) -> bool:
    """安全将目标窗口提到前台（先还原最小化，再置顶并校验）。"""
    if not hwnd:
        return False
    if int(user32.GetForegroundWindow()) == hwnd:
        return True
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    time.sleep(wait_ms / 1000.0)
    return int(user32.GetForegroundWindow()) == hwnd


def move_mouse(x: int, y: int) -> ActionResult:
    """纯 SendInput 绝对坐标移动（统一带 SKYDIVE_EXTRA_MAGIC，不混用 SetCursorPos）。"""
    enable_per_monitor_dpi_v2()
    nx, ny = physical_to_normalized_virtual(x, y)
    inp = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=SKYDIVE_EXTRA_MAGIC,
            )
        ),
    )
    sent = _send_inputs([inp])
    actual = get_cursor_pos()
    if sent != 1:
        return ActionResult(False, "DEFINITE_FAIL", f"SendInput(move) returned {sent}", actual)
    return ActionResult(True, "DISPATCHED", actual_pos=actual)


def click(
    x: int,
    y: int,
    button: str = "left",
    clicks: int = 1,
    expected_root_hwnd: Optional[int] = None,
    ensure_foreground: bool = True,
) -> ActionResult:
    """带遮挡校验、UIPI 预判与前台激活校验的精准点击。"""
    enable_per_monitor_dpi_v2()
    root_at_point = get_root_window_at(x, y)

    if expected_root_hwnd is not None and root_at_point != expected_root_hwnd:
        return ActionResult(
            False,
            "BLOCKED_OCCLUDED",
            f"Point ({x},{y}) occluded: expected root={expected_root_hwnd}, got={root_at_point}",
        )

    if root_at_point and not _self_elevated() and is_window_elevated(root_at_point) is True:
        return ActionResult(
            False,
            "BLOCKED_UIPI",
            f"Target window {root_at_point} is elevated (Admin); UIPI will drop input.",
        )

    if ensure_foreground and root_at_point and int(user32.GetForegroundWindow()) != root_at_point:
        activate_window(root_at_point, wait_ms=80)

    mv = move_mouse(x, y)
    if not mv.ok:
        return mv
    time.sleep(0.03)

    if button == "right":
        down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif button == "middle":
        down_flag, up_flag = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    for idx in range(max(1, clicks)):
        down = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_flag, 0, SKYDIVE_EXTRA_MAGIC)),
        )
        up = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_flag, 0, SKYDIVE_EXTRA_MAGIC)),
        )
        if _send_inputs([down]) != 1:
            release_all_modifiers()
            return ActionResult(False, "DEFINITE_FAIL", "SendInput(down) failed")
        time.sleep(0.025)
        if _send_inputs([up]) != 1:
            release_all_modifiers()
            return ActionResult(False, "DEFINITE_FAIL", "SendInput(up) failed")
        if idx < clicks - 1:
            time.sleep(0.05)

    return ActionResult(True, "DISPATCHED", actual_pos=get_cursor_pos())


def drag(x1: int, y1: int, x2: int, y2: int, steps: int = 20, step_delay_ms: int = 12) -> ActionResult:
    """平滑缓动插值拖拽（防半路脱手）。"""
    mv = move_mouse(x1, y1)
    if not mv.ok:
        return mv
    time.sleep(0.05)

    down = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, SKYDIVE_EXTRA_MAGIC)),
    )
    if _send_inputs([down]) != 1:
        release_all_modifiers()
        return ActionResult(False, "DEFINITE_FAIL", "drag down failed")

    try:
        time.sleep(0.08)
        for i in range(1, max(1, steps) + 1):
            t = i / max(1, steps)
            # Cubic ease-in-out
            ease = 3 * t * t - 2 * t * t * t
            cx = round(x1 + (x2 - x1) * ease)
            cy = round(y1 + (y2 - y1) * ease)
            move_mouse(cx, cy)
            time.sleep(step_delay_ms / 1000.0)
        time.sleep(0.10)
    finally:
        up = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, SKYDIVE_EXTRA_MAGIC)),
        )
        _send_inputs([up])
    return ActionResult(True, "DISPATCHED", actual_pos=get_cursor_pos())


def scroll(x: int, y: int, delta: int) -> ActionResult:
    """在目标坐标处发送鼠标滚轮事件（正数向上，负数向下，120 为一格）。"""
    mv = move_mouse(x, y)
    if not mv.ok:
        return mv
    time.sleep(0.02)
    inp = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(0, 0, ctypes.c_uint32(delta).value, MOUSEEVENTF_WHEEL, 0, SKYDIVE_EXTRA_MAGIC)
        ),
    )
    if _send_inputs([inp]) != 1:
        return ActionResult(False, "DEFINITE_FAIL", "scroll failed")
    return ActionResult(True, "DISPATCHED", actual_pos=get_cursor_pos())


def hover(x: int, y: int, wait_ms: int = 350) -> Tuple[ActionResult, int]:
    """悬停并读取光标句柄，作为辅助命中线索。"""
    mv = move_mouse(x, y)
    if not mv.ok:
        return mv, 0
    time.sleep(wait_ms / 1000.0)
    return mv, get_cursor_handle()


def _resolve_vk(key: str) -> int:
    k = key.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        ch = k.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
    raise ValueError(f"Unsupported key: {key}")


def hotkey(keys: Iterable[str]) -> ActionResult:
    """严格成对按放组合键（finally 保证绝不卡住修饰键）。"""
    vks = [_resolve_vk(k) for k in keys]
    if not vks:
        return ActionResult(False, "DEFINITE_FAIL", "empty hotkey")
    pressed: list[int] = []
    try:
        for vk in vks:
            inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, 0, 0, SKYDIVE_EXTRA_MAGIC)))
            if _send_inputs([inp]) != 1:
                return ActionResult(False, "DEFINITE_FAIL", f"key down failed: {vk}")
            pressed.append(vk)
            time.sleep(0.015)
        time.sleep(0.025)
    finally:
        for vk in reversed(pressed):
            inp = INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, SKYDIVE_EXTRA_MAGIC)),
            )
            _send_inputs([inp])
            time.sleep(0.01)
    return ActionResult(True, "DISPATCHED")


def send_unicode_text(text: str, char_delay_ms: int = 8) -> ActionResult:
    """通过 SendInput(KEYEVENTF_UNICODE) 直接注入 UTF-16 字符（绕过中文 IME，支持 Emoji 代理对）。"""
    utf16 = text.encode("utf-16-le")
    code_units = [int.from_bytes(utf16[i : i + 2], "little") for i in range(0, len(utf16), 2)]
    for cu in code_units:
        down = INPUT(
            type=INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=KEYBDINPUT(0, cu, KEYEVENTF_UNICODE, 0, SKYDIVE_EXTRA_MAGIC)),
        )
        up = INPUT(
            type=INPUT_KEYBOARD,
            union=_INPUT_UNION(
                ki=KEYBDINPUT(0, cu, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, SKYDIVE_EXTRA_MAGIC)
            ),
        )
        if _send_inputs([down, up]) != 2:
            return ActionResult(False, "DEFINITE_FAIL", "unicode SendInput failed")
        if char_delay_ms > 0:
            time.sleep(char_delay_ms / 1000.0)
    return ActionResult(True, "DISPATCHED")


def release_all_modifiers() -> None:
    """急停/崩溃/退出兜底：强制复位所有修饰键与鼠标左右中键，彻底杜绝卡键。"""
    mod_vks = [0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C]
    inputs = [
        INPUT(
            type=INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP, 0, SKYDIVE_EXTRA_MAGIC)),
        )
        for vk in mod_vks
    ]
    for flag in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_MIDDLEUP):
        inputs.append(
            INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, SKYDIVE_EXTRA_MAGIC)))
        )
    _send_inputs(inputs)
