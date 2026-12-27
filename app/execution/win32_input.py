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
import math
import time
from dataclasses import dataclass
from typing import AbstractSet, Callable, Iterable, Optional, Sequence, Tuple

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
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenIntegrityLevel = 25
SECURITY_MANDATORY_HIGH_RID = 0x00003000

# 常用虚拟键码（覆盖修饰键、导航键、功能键、全量 OEM 符号/缩放键、数字小键盘、媒体与浏览器热键及常见 LLM 别名）
VK_MAP = {
    "ctrl": 0x11,
    "control": 0x11,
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
    "windows": 0x5B,
    "cmd": 0x5B,
    "meta": 0x5B,
    "super": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "spacebar": 0x20,
    " ": 0x20,
    "backspace": 0x08,
    "bs": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "ins": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "page_up": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "page_down": 0x22,
    "pgdn": 0x22,
    "up": 0x26,
    "arrow_up": 0x26,
    "arrowup": 0x26,
    "down": 0x28,
    "arrow_down": 0x28,
    "arrowdown": 0x28,
    "left": 0x25,
    "arrow_left": 0x25,
    "arrowleft": 0x25,
    "right": 0x27,
    "arrow_right": 0x27,
    "arrowright": 0x27,
    "prtsc": 0x2C,
    "printscreen": 0x2C,
    "print_screen": 0x2C,
    "snapshot": 0x2C,
    "capslock": 0x14,
    "caps_lock": 0x14,
    "numlock": 0x90,
    "num_lock": 0x90,
    "scrolllock": 0x91,
    "scroll_lock": 0x91,
    "pause": 0x13,
    "apps": 0x5D,
    "menu": 0x5D,
    "context_menu": 0x5D,
    # OEM 符号与缩放键（Chrome/Edge/Office/VSCode 通用：Ctrl+0xBB 放大、Ctrl+0xBD 缩小、Ctrl+0 重置）
    "+": 0xBB,
    "=": 0xBB,
    "plus": 0xBB,
    "equal": 0xBB,
    "equals": 0xBB,
    "oem_plus": 0xBB,
    "-": 0xBD,
    "_": 0xBD,
    "minus": 0xBD,
    "dash": 0xBD,
    "hyphen": 0xBD,
    "oem_minus": 0xBD,
    ",": 0xBC,
    "<": 0xBC,
    "comma": 0xBC,
    ".": 0xBE,
    ">": 0xBE,
    "period": 0xBE,
    "dot": 0xBE,
    "/": 0xBF,
    "?": 0xBF,
    "slash": 0xBF,
    ";": 0xBA,
    ":": 0xBA,
    "semicolon": 0xBA,
    "'": 0xDE,
    '"': 0xDE,
    "quote": 0xDE,
    "apostrophe": 0xDE,
    "[": 0xDB,
    "{": 0xDB,
    "lbracket": 0xDB,
    "bracketleft": 0xDB,
    "]": 0xDD,
    "}": 0xDD,
    "rbracket": 0xDD,
    "bracketright": 0xDD,
    "\\": 0xDC,
    "|": 0xDC,
    "backslash": 0xDC,
    "`": 0xC0,
    "~": 0xC0,
    "grave": 0xC0,
    "backtick": 0xC0,
    "tilde": 0xC0,
    # 小键盘运算与数字键
    "add": 0x6B,
    "numpad_add": 0x6B,
    "numpad+": 0x6B,
    "kp_add": 0x6B,
    "subtract": 0x6D,
    "numpad_sub": 0x6D,
    "numpad-": 0x6D,
    "kp_subtract": 0x6D,
    "multiply": 0x6A,
    "*": 0x6A,
    "numpad*": 0x6A,
    "divide": 0x6F,
    "numpad/": 0x6F,
    "decimal": 0x6E,
    # 系统媒体与浏览器快捷功能键
    "volume_mute": 0xAD,
    "mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "next_track": 0xB0,
    "media_prev": 0xB1,
    "prev_track": 0xB1,
    "media_stop": 0xB2,
    "media_play_pause": 0xB3,
    "play_pause": 0xB3,
    "browser_back": 0xA6,
    "browser_forward": 0xA7,
    "browser_refresh": 0xA8,
}
for _i in range(1, 25):
    VK_MAP[f"f{_i}"] = 0x6F + _i
for _d in range(10):
    VK_MAP[f"numpad{_d}"] = 0x60 + _d
    VK_MAP[f"numpad_{_d}"] = 0x60 + _d

# Windows 导航/编辑扩展键：必须带 KEYEVENTF_EXTENDEDKEY，否则 Chrome/Electron 会忽略 Home/End/方向键
EXTENDED_VKS = {
    0x21,  # PageUp
    0x22,  # PageDown
    0x23,  # End
    0x24,  # Home
    0x25,  # Left
    0x26,  # Up
    0x27,  # Right
    0x28,  # Down
    0x2D,  # Insert
    0x2E,  # Delete
    0x5B,  # LWin
    0x5C,  # RWin
    0xA3,  # RCtrl
    0xA5,  # RAlt
}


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
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

SHELL_DESKTOP_CLASSES = {"progman", "workerw", "shell_traywnd", "shell_secondarytraywnd"}
POPUP_MENU_CLASSES = {
    "#32768",
    "xaml_windowedpopupclass",
    "popuphost",
    "dropdowngrid",
    "combolbox",
    "tooltips_class32",
    "net ui tool window",
    "mso_commandbar_popup",
}
CONTEXT_MENU_CLASSES = {
    "#32768",
    "xaml_windowedpopupclass",
    "popuphost",
    "mso_commandbar_popup",
}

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
    if int(user32.GetForegroundWindow() or 0) == hwnd:
        return True
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    time.sleep(wait_ms / 1000.0)
    return int(user32.GetForegroundWindow() or 0) == hwnd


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


def _get_window_class_name(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value.strip().lower()


def get_foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def get_window_pid(hwnd: int) -> int:
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def is_shell_surface_window(hwnd: int) -> bool:
    return _get_window_class_name(hwnd) in SHELL_DESKTOP_CLASSES


def is_popup_or_menu_window(hwnd: int, cls_name: Optional[str] = None) -> bool:
    """判断窗口是否属于右键菜单、子菜单、下拉框、气泡提示或无激活浮窗。

    铁律：绝不能对菜单/子菜单调用 SetForegroundWindow，否则父菜单收到 WM_ACTIVATE(WA_INACTIVE)
    / WM_CANCELMODE 会在鼠标点击到达前瞬间自动关闭整个菜单树！
    """
    cls = (cls_name if cls_name is not None else _get_window_class_name(hwnd)).strip().lower()
    if cls in POPUP_MENU_CLASSES or any(k in cls for k in ("popup", "menu", "dropdown", "tooltip", "flyout")):
        return True
    if not hwnd:
        return False
    style = int(user32.GetWindowLongW(hwnd, GWL_STYLE)) & 0xFFFFFFFF
    exstyle = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
    if exstyle & (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW):
        return True
    if (style & WS_POPUP) and not (style & WS_CAPTION):
        return True
    return False


def is_normal_app_window(hwnd: int) -> bool:
    """是否为可安全恢复焦点的常规外部应用主窗口（非桌面/任务栏、非菜单浮窗、未最小化）。"""
    if not hwnd or not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
        return False
    if user32.IsIconic(hwnd):
        return False
    cls = _get_window_class_name(hwnd)
    if cls in SHELL_DESKTOP_CLASSES:
        return False
    if is_popup_or_menu_window(hwnd, cls):
        return False
    return True


def has_open_popup_menu(exclude_pid: int = 0) -> bool:
    """检测当前桌面是否存在打开的右键菜单/级联子菜单（避免恢复焦点时误关用户已打开的右键菜单）。"""
    found = False

    def _cb(hwnd: int, _lparam: int) -> bool:
        nonlocal found
        if not user32.IsWindowVisible(hwnd):
            return True
        if exclude_pid and get_window_pid(hwnd) == exclude_pid:
            return True
        cls = _get_window_class_name(hwnd)
        if cls in CONTEXT_MENU_CLASSES:
            found = True
            return False
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return found


_AI_VIRTUAL_POS: Optional[Tuple[int, int]] = None
_MODIFIER_VKS = {0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C}


def animate_ai_cursor_only(
    x: int,
    y: int,
    *,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    max_duration_ms: int = 185,
) -> ActionResult:
    """v3.9.1 Skydive 解耦丝滑滑行：独立虚拟起点（绝不借道用户真实鼠标）+ 密集采样帧呈现优雅消散拖尾。"""
    global _AI_VIRTUAL_POS
    if _AI_VIRTUAL_POS is not None:
        sx, sy = _AI_VIRTUAL_POS
    else:
        # 首次出现从目标附近轻盈滑入，完全独立于用户真实光标位置
        sx, sy = max(24, int(x) - 86), max(24, int(y) + 54)
    dist = math.hypot(x - sx, y - sy)
    if dist <= 10.0 or on_cursor_frame is None:
        _AI_VIRTUAL_POS = (int(x), int(y))
        if on_cursor_frame:
            try:
                on_cursor_frame(int(x), int(y))
            except Exception:
                pass
        return ActionResult(True, "DISPATCHED", actual_pos=(int(x), int(y)))

    dur_ms = min(max_duration_ms, max(105, int(75 + dist * 0.085)))
    steps = max(12, min(22, int(dur_ms / 8)))
    step_sleep = (dur_ms / 1000.0) / float(steps)

    try:
        on_cursor_frame(sx, sy)
    except Exception:
        pass

    for i in range(1, steps + 1):
        if should_abort and should_abort():
            return ActionResult(False, "ABORTED_YIELD", "human mouse takeover during AI cursor glide", get_cursor_pos())
        t = i / float(steps)
        ease = 1.0 - (1.0 - t) ** 3
        cx = round(sx + (x - sx) * ease)
        cy = round(sy + (y - sy) * ease)
        _AI_VIRTUAL_POS = (cx, cy)
        try:
            on_cursor_frame(cx, cy)
        except Exception:
            pass
        if i < steps:
            time.sleep(step_sleep)
    _AI_VIRTUAL_POS = (int(x), int(y))
    return ActionResult(True, "DISPATCHED", actual_pos=(int(x), int(y)))


def smooth_move_mouse(
    x: int,
    y: int,
    *,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
    max_duration_ms: int = 155,
) -> ActionResult:
    """快速平滑缓动移动物理光标（供 hover / 需真实指针一路划过的场景使用，全步带魔数标记）。"""
    global _AI_VIRTUAL_POS
    enable_per_monitor_dpi_v2()
    sx, sy = get_cursor_pos()
    dist = math.hypot(x - sx, y - sy)
    if dist <= 12.0:
        res = move_mouse(x, y)
        _AI_VIRTUAL_POS = (int(x), int(y))
        if on_cursor_frame:
            try:
                on_cursor_frame(x, y)
            except Exception:
                pass
        return res

    dur_ms = min(max_duration_ms, max(80, int(62 + dist * 0.075)))
    steps = max(7, min(14, int(dur_ms / 11)))
    step_sleep = (dur_ms / 1000.0) / float(steps)

    if on_cursor_frame:
        try:
            on_cursor_frame(sx, sy)
        except Exception:
            pass

    last_res = ActionResult(True, "DISPATCHED", actual_pos=(sx, sy))
    for i in range(1, steps + 1):
        if should_abort and should_abort():
            return ActionResult(False, "ABORTED_YIELD", "human mouse takeover during smooth move", get_cursor_pos())
        t = i / float(steps)
        # Cubic ease-out：起手快、落点精准柔和
        ease = 1.0 - (1.0 - t) ** 3
        cx = round(sx + (x - sx) * ease)
        cy = round(sy + (y - sy) * ease)
        last_res = move_mouse(cx, cy)
        if not last_res.ok:
            return last_res
        _AI_VIRTUAL_POS = (cx, cy)
        if on_cursor_frame:
            try:
                on_cursor_frame(cx, cy)
            except Exception:
                pass
        if i < steps:
            time.sleep(step_sleep)
    return last_res


def click(
    x: int,
    y: int,
    button: str = "left",
    clicks: int = 1,
    expected_root_hwnd: Optional[int] = None,
    allowed_visible_hwnds: Optional[AbstractSet[int]] = None,
    ensure_foreground: bool = True,
    smooth_move: bool = True,
    keep_user_cursor: bool = True,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    on_cursor_action: Optional[Callable[[str, int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> ActionResult:
    """带精准遮挡校验、UIPI 预判、Skydive 解耦虚拟光标滑行 + 20ms 瞬点归位的点击。

    v3.6.1：滑行全程仅移动 HUD 发光 AI 光标（你的真实鼠标纹丝不动），点击瞬间借用真实指针 20ms 后自动归位原坐标！
    """
    global _AI_VIRTUAL_POS
    enable_per_monitor_dpi_v2()
    root_at_point = get_root_window_at(x, y)
    cls_at_point = _get_window_class_name(root_at_point)
    is_shell_surface = cls_at_point in SHELL_DESKTOP_CLASSES
    is_popup_menu = is_popup_or_menu_window(root_at_point, cls_at_point)

    if expected_root_hwnd is not None and not is_shell_surface and root_at_point != expected_root_hwnd:
        return ActionResult(
            False,
            "BLOCKED_OCCLUDED",
            f"Point ({x},{y}) occluded: expected root={expected_root_hwnd}, got={root_at_point}",
        )

    if (
        allowed_visible_hwnds is not None
        and root_at_point
        and not is_shell_surface
        and not is_popup_menu
        and len(allowed_visible_hwnds) > 0
        and root_at_point not in allowed_visible_hwnds
    ):
        return ActionResult(
            False,
            "BLOCKED_OCCLUDED",
            f"Unexpected new popup window {root_at_point} ({cls_at_point}) appeared over ({x},{y})",
        )

    if root_at_point and not is_shell_surface and not _self_elevated() and is_window_elevated(root_at_point) is True:
        return ActionResult(
            False,
            "BLOCKED_UIPI",
            f"Target window {root_at_point} is elevated (Admin); UIPI will drop input.",
        )

    if (
        ensure_foreground
        and root_at_point
        and not is_shell_surface
        and not is_popup_menu
        and int(user32.GetForegroundWindow() or 0) != root_at_point
    ):
        activate_window(root_at_point, wait_ms=45)

    # 1. 滑行阶段：仅移动 AI 虚拟光标（无论普通窗还是弹窗菜单），用户真实鼠标全程原地不动！
    if smooth_move:
        gl = animate_ai_cursor_only(x, y, on_cursor_frame=on_cursor_frame, should_abort=should_abort)
        if not gl.ok:
            return gl
    else:
        _AI_VIRTUAL_POS = (int(x), int(y))
        if on_cursor_frame:
            try:
                on_cursor_frame(x, y)
            except Exception:
                pass

    if on_cursor_action:
        act_kind = "right_click" if button == "right" else ("double_click" if clicks >= 2 else "click")
        try:
            on_cursor_action(act_kind, x, y)
        except Exception:
            pass

    if button == "right":
        down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif button == "middle":
        down_flag, up_flag = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    # 2. v3.9.1 亚帧原子瞬点归位：单次点击真实指针借用压缩至 ~4ms（< 1/4 个 60Hz 帧，人眼几乎 0 感知），
    #    且无论普通窗口还是弹窗/菜单，点击完毕一律 100% 瞬时归位用户原始坐标，彻底根治“自己的鼠标被带着跑”！
    user_orig_x, user_orig_y = get_cursor_pos()
    tx_n, ty_n = physical_to_normalized_virtual(x, y)
    ox_n, oy_n = physical_to_normalized_virtual(user_orig_x, user_orig_y)

    def _mk_abs_move(nx: int, ny: int) -> INPUT:
        return INPUT(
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

    hold_sec = 0.012 if is_popup_menu else 0.004
    total_clicks = max(1, clicks)
    restored = False
    try:
        for idx in range(total_clicks):
            down = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, down_flag, 0, SKYDIVE_EXTRA_MAGIC)),
            )
            up = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, up_flag, 0, SKYDIVE_EXTRA_MAGIC)),
            )
            if idx == 0:
                if is_popup_menu:
                    # 菜单项需先轻触悬停 14ms 激活高亮再按下
                    if _send_inputs([_mk_abs_move(tx_n, ty_n)]) != 1:
                        return ActionResult(False, "DEFINITE_FAIL", "SendInput(move) failed")
                    time.sleep(0.014)
                    if _send_inputs([down]) != 1:
                        release_all_modifiers()
                        return ActionResult(False, "DEFINITE_FAIL", "SendInput(down) failed")
                else:
                    if _send_inputs([_mk_abs_move(tx_n, ty_n), down]) != 2:
                        release_all_modifiers()
                        return ActionResult(False, "DEFINITE_FAIL", "SendInput(move+down) failed")
            else:
                if _send_inputs([down]) != 1:
                    release_all_modifiers()
                    return ActionResult(False, "DEFINITE_FAIL", "SendInput(down) failed")

            time.sleep(hold_sec)

            is_last = idx == total_clicks - 1
            if is_last and keep_user_cursor and not (should_abort and should_abort()):
                if _send_inputs([up, _mk_abs_move(ox_n, oy_n)]) != 2:
                    release_all_modifiers()
                    return ActionResult(False, "DEFINITE_FAIL", "SendInput(up+restore) failed")
                restored = True
            else:
                if _send_inputs([up]) != 1:
                    release_all_modifiers()
                    return ActionResult(False, "DEFINITE_FAIL", "SendInput(up) failed")
            if not is_last:
                time.sleep(0.010)
    finally:
        if keep_user_cursor and not restored and not (should_abort and should_abort()):
            _send_inputs([_mk_abs_move(ox_n, oy_n)])

    return ActionResult(True, "DISPATCHED", actual_pos=(int(x), int(y)))


def drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    steps: int = 18,
    step_delay_ms: int = 10,
    keep_user_cursor: bool = True,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> ActionResult:
    """平滑缓动插值拖拽（起手 AI 光标解耦滑行，拖拽完毕自动归位用户真实鼠标）。"""
    global _AI_VIRTUAL_POS
    gl = animate_ai_cursor_only(x1, y1, on_cursor_frame=on_cursor_frame, should_abort=should_abort)
    if not gl.ok:
        return gl
    user_orig_x, user_orig_y = get_cursor_pos()
    mv = move_mouse(x1, y1)
    if not mv.ok:
        return mv
    time.sleep(0.03)

    down = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, SKYDIVE_EXTRA_MAGIC)),
    )
    if _send_inputs([down]) != 1:
        release_all_modifiers()
        if keep_user_cursor:
            move_mouse(user_orig_x, user_orig_y)
        return ActionResult(False, "DEFINITE_FAIL", "drag down failed")

    try:
        time.sleep(0.06)
        for i in range(1, max(1, steps) + 1):
            if should_abort and should_abort():
                break
            t = i / max(1, steps)
            ease = 3 * t * t - 2 * t * t * t
            cx = round(x1 + (x2 - x1) * ease)
            cy = round(y1 + (y2 - y1) * ease)
            move_mouse(cx, cy)
            _AI_VIRTUAL_POS = (cx, cy)
            if on_cursor_frame:
                try:
                    on_cursor_frame(cx, cy)
                except Exception:
                    pass
            time.sleep(step_delay_ms / 1000.0)
        time.sleep(0.08)
    finally:
        up = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, SKYDIVE_EXTRA_MAGIC)),
        )
        _send_inputs([up])
        if keep_user_cursor and not (should_abort and should_abort()):
            time.sleep(0.015)
            move_mouse(user_orig_x, user_orig_y)
    return ActionResult(True, "DISPATCHED", actual_pos=(int(x2), int(y2)))


def _resample_linear_segment(
    p1: Tuple[int, int],
    p2: Tuple[int, int],
    px_per_step: float,
) -> list[Tuple[int, int]]:
    dist = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    n = max(2, min(64, int(round(dist / max(3.0, px_per_step)))))
    out: list[Tuple[int, int]] = []
    for i in range(1, n + 1):
        pt = (
            int(round(p1[0] + (p2[0] - p1[0]) * (i / float(n)))),
            int(round(p1[1] + (p2[1] - p1[1]) * (i / float(n)))),
        )
        if not out or pt != out[-1]:
            out.append(pt)
    return out


def _catmull_rom_smooth_chain(
    chain: Sequence[Tuple[int, int]],
    *,
    px_per_step: float = 7.0,
) -> list[Tuple[int, int]]:
    if len(chain) <= 1:
        return list(chain)
    if len(chain) == 2:
        return [chain[0]] + _resample_linear_segment(chain[0], chain[1], px_per_step)

    ext = [chain[0]] + list(chain) + [chain[-1]]
    out: list[Tuple[int, int]] = [chain[0]]
    for i in range(1, len(ext) - 2):
        p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
        seg_dist = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        steps = max(3, min(32, int(round(seg_dist / max(3.0, px_per_step)))))
        for s in range(1, steps + 1):
            t = s / float(steps)
            t2 = t * t
            t3 = t2 * t
            cx = 0.5 * (
                (2.0 * p1[0])
                + (-p0[0] + p2[0]) * t
                + (2.0 * p0[0] - 5.0 * p1[0] + 4.0 * p2[0] - p3[0]) * t2
                + (-p0[0] + 3.0 * p1[0] - 3.0 * p2[0] + p3[0]) * t3
            )
            cy = 0.5 * (
                (2.0 * p1[1])
                + (-p0[1] + p2[1]) * t
                + (2.0 * p0[1] - 5.0 * p1[1] + 4.0 * p2[1] - p3[1]) * t2
                + (-p0[1] + 3.0 * p1[1] - 3.0 * p2[1] + p3[1]) * t3
            )
            pt = (int(round(cx)), int(round(cy)))
            if pt != out[-1]:
                out.append(pt)
    if out[-1] != chain[-1]:
        out.append(chain[-1])
    return out


def _catmull_rom_resample(
    pts: Sequence[Tuple[int, int]],
    *,
    px_per_step: float = 7.0,
    corner_angle_deg: float = 40.0,
) -> list[Tuple[int, int]]:
    """v3.18 锐角保真 + 样条自适应重采样：
    - 凡相邻两段折角 >= corner_angle_deg（如正方形 90°、三角形 60°/120°、屋顶/五角星尖角），自动判定为硬拐角并分段；
    - 两硬拐角之间的 2 点直边采用 100% 尺规直线插值，彻底根治 Catmull-Rom 过冲把正方形/三角形画成“飘逸圆角肥皂/饭团”的缺陷；
    - 连续平缓弯曲的多点弧线（折角 < 40°，如正圆、车顶弧线、水墨虾身）仍保持丝滑 Catmull-Rom 样条曲线。
    """
    clean: list[Tuple[int, int]] = []
    for x, y in pts:
        ix, iy = int(round(x)), int(round(y))
        if not clean or math.hypot(ix - clean[-1][0], iy - clean[-1][1]) >= 1.5:
            clean.append((ix, iy))
    if len(clean) <= 1:
        return clean
    if len(clean) == 2:
        return [clean[0]] + _resample_linear_segment(clean[0], clean[1], px_per_step)

    cos_thresh = math.cos(math.radians(max(5.0, min(175.0, corner_angle_deg))))
    split_indices: list[int] = [0]
    for i in range(1, len(clean) - 1):
        v1x = clean[i][0] - clean[i - 1][0]
        v1y = clean[i][1] - clean[i - 1][1]
        v2x = clean[i + 1][0] - clean[i][0]
        v2y = clean[i + 1][1] - clean[i][1]
        n1 = math.hypot(v1x, v1y)
        n2 = math.hypot(v2x, v2y)
        if n1 < 1e-6 or n2 < 1e-6:
            continue
        cos_theta = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (n1 * n2)))
        if cos_theta <= cos_thresh:
            split_indices.append(i)
    split_indices.append(len(clean) - 1)

    out: list[Tuple[int, int]] = [clean[0]]
    for a, b in zip(split_indices[:-1], split_indices[1:]):
        sub_pts = _catmull_rom_smooth_chain(clean[a : b + 1], px_per_step=px_per_step)
        for pt in sub_pts[1:]:
            if pt != out[-1]:
                out.append(pt)
    if out[-1] != clean[-1]:
        out.append(clean[-1])
    return out


def draw_strokes(
    strokes: Sequence[Sequence[Tuple[int, int]]],
    *,
    step_delay_ms: float = 3.5,
    inter_stroke_ms: float = 28.0,
    keep_user_cursor: bool = True,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> ActionResult:
    """v3.7 Skydive 同款纯前台多笔画样条手绘原语：
    单次调用连续流畅画出整组自然曲线笔画（Catmull-Rom 样条插值 + 单点点睛支持），
    全程通过真实鼠标物理作画、实时更新发光 AI 光标、每步响应 6px/喊停秒断，画完自动归位用户鼠标！
    """
    global _AI_VIRTUAL_POS
    valid_strokes = [list(st) for st in (strokes or ()) if st]
    if not valid_strokes:
        return ActionResult(False, "DEFINITE_FAIL", "empty strokes")

    enable_per_monitor_dpi_v2()
    first_x, first_y = int(valid_strokes[0][0][0]), int(valid_strokes[0][0][1])
    gl = animate_ai_cursor_only(first_x, first_y, on_cursor_frame=on_cursor_frame, should_abort=should_abort, max_duration_ms=110)
    if not gl.ok:
        return gl

    user_orig_x, user_orig_y = get_cursor_pos()
    drawn_count = 0
    last_pt = (first_x, first_y)
    mouse_down_now = False

    try:
        for s_idx, raw_pts in enumerate(valid_strokes):
            if should_abort and should_abort():
                return ActionResult(False, "ABORTED_YIELD", f"aborted after {drawn_count} strokes", last_pt)
            pts = _catmull_rom_resample(raw_pts, px_per_step=7.0)
            if not pts:
                continue

            sx, sy = pts[0]
            mv = move_mouse(sx, sy)
            if not mv.ok:
                return mv
            _AI_VIRTUAL_POS = (sx, sy)
            if on_cursor_frame:
                try:
                    on_cursor_frame(sx, sy)
                except Exception:
                    pass
            time.sleep(0.014)

            down = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTDOWN, 0, SKYDIVE_EXTRA_MAGIC)),
            )
            if _send_inputs([down]) != 1:
                release_all_modifiers()
                return ActionResult(False, "DEFINITE_FAIL", "draw_strokes down failed")
            mouse_down_now = True

            if len(pts) == 1:
                # 单点点睛（虾眼、车灯、高光点）微晃 1px 确保画图软件落墨清晰
                time.sleep(0.025)
                move_mouse(sx + 1, sy)
                time.sleep(0.012)
                last_pt = (sx, sy)
            else:
                time.sleep(0.012)
                for p_i, (cx, cy) in enumerate(pts[1:], start=1):
                    if should_abort and should_abort():
                        break
                    move_mouse(cx, cy)
                    _AI_VIRTUAL_POS = (cx, cy)
                    last_pt = (cx, cy)
                    if on_cursor_frame and (p_i % 3 == 0 or p_i == len(pts) - 1):
                        try:
                            on_cursor_frame(cx, cy)
                        except Exception:
                            pass
                    if step_delay_ms > 0:
                        time.sleep(step_delay_ms / 1000.0)
                time.sleep(0.016)

            up = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, SKYDIVE_EXTRA_MAGIC)),
            )
            _send_inputs([up])
            mouse_down_now = False
            drawn_count += 1

            if s_idx < len(valid_strokes) - 1 and inter_stroke_ms > 0:
                time.sleep(inter_stroke_ms / 1000.0)
    finally:
        if mouse_down_now:
            up = INPUT(
                type=INPUT_MOUSE,
                union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, MOUSEEVENTF_LEFTUP, 0, SKYDIVE_EXTRA_MAGIC)),
            )
            _send_inputs([up])
        if keep_user_cursor and not (should_abort and should_abort()):
            time.sleep(0.015)
            move_mouse(user_orig_x, user_orig_y)

    return ActionResult(True, "DISPATCHED", f"drawn_{drawn_count}_strokes", actual_pos=last_pt)


def scroll(
    x: int,
    y: int,
    delta: int,
    keep_user_cursor: bool = True,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> ActionResult:
    """AI 虚拟光标平滑到位并单次原子滚轮滚动（<0.5ms 借用并归位用户真实鼠标，零可见跳动）。"""
    gl = animate_ai_cursor_only(x, y, on_cursor_frame=on_cursor_frame, should_abort=should_abort)
    if not gl.ok:
        return gl
    raw = int(delta)
    if raw == 0:
        return ActionResult(True, "DISPATCHED", actual_pos=(int(x), int(y)))
    user_orig_x, user_orig_y = get_cursor_pos()
    tx_n, ty_n = physical_to_normalized_virtual(x, y)
    ox_n, oy_n = physical_to_normalized_virtual(user_orig_x, user_orig_y)
    # 兼容模型传小格数（如 -5 / +3）自动折算为 Win32 WHEEL_DELTA (120) 单位
    if abs(raw) <= 20:
        raw *= 120
    sign = 1 if raw > 0 else -1
    remaining = abs(raw)
    chunk_size = 240
    mv_to = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(tx_n, ty_n, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, SKYDIVE_EXTRA_MAGIC)
        ),
    )
    mv_back = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(ox_n, oy_n, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, SKYDIVE_EXTRA_MAGIC)
        ),
    )
    while remaining > 0:
        step = min(chunk_size, remaining) * sign
        wheel_inp = INPUT(
            type=INPUT_MOUSE,
            union=_INPUT_UNION(
                mi=MOUSEINPUT(0, 0, ctypes.c_uint32(step).value, MOUSEEVENTF_WHEEL, 0, SKYDIVE_EXTRA_MAGIC)
            ),
        )
        batch = [mv_to, wheel_inp, mv_back] if (keep_user_cursor and not (should_abort and should_abort())) else [mv_to, wheel_inp]
        if _send_inputs(batch) != len(batch):
            return ActionResult(False, "DEFINITE_FAIL", "scroll failed")
        remaining -= abs(step)
        if remaining > 0:
            time.sleep(0.025)
    return ActionResult(True, "DISPATCHED", actual_pos=(int(x), int(y)))


def hover(
    x: int,
    y: int,
    wait_ms: int = 350,
    on_cursor_frame: Optional[Callable[[int, int], None]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> Tuple[ActionResult, int]:
    """AI 光标滑行后把真实指针放到悬停目标（保持右键级联子菜单展开），并读取光标句柄。"""
    gl = animate_ai_cursor_only(x, y, on_cursor_frame=on_cursor_frame, should_abort=should_abort)
    if not gl.ok:
        return gl, 0
    mv = move_mouse(x, y)
    if not mv.ok:
        return mv, 0
    time.sleep(wait_ms / 1000.0)
    return mv, get_cursor_handle()


def _expand_hotkey_tokens(keys: Iterable[str]) -> list[str]:
    """容错拆分模型偶尔写在一起的组合键字符串（如 ['ctrl++'] / ['Ctrl+Shift+S'] / ['Win + Up']），同时保护 '+'/'numpad+' 原字面量。"""
    tokens: list[str] = []
    for raw in keys:
        if raw is None:
            continue
        s = str(raw).strip()
        if not s:
            continue
        low = s.lower()
        if low in VK_MAP or len(s) == 1:
            tokens.append(s)
            continue
        if "+" in s:
            # 处理类似 "ctrl++" / "ctrl + +" 的尾随加号
            trailing_plus = s.endswith("++") or s.rstrip().endswith("+ +")
            work = s[:-1] if trailing_plus else s
            parts = [p.strip() for p in work.split("+") if p.strip()]
            if trailing_plus:
                parts.append("+")
            if parts:
                tokens.extend(parts)
                continue
        tokens.append(s)
    return tokens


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
    """严格成对按放组合键（含 KEYEVENTF_EXTENDEDKEY 导航扩展键支持，拦截多主键误同时按如 Alt+N+P+D，finally 绝不卡修饰键）。"""
    tokens = _expand_hotkey_tokens(keys)
    if not tokens:
        return ActionResult(False, "DEFINITE_FAIL", "empty hotkey")
    try:
        vks = [_resolve_vk(k) for k in tokens]
    except ValueError as e:
        return ActionResult(False, "DEFINITE_FAIL", f"INVALID_KEY: {e}")
    # 拦截 Office 顺序按键误写为同时按（如 ["alt","n","p","d"] 含 3 个非修饰键 -> Windows 完全不认！）
    non_mods = [t for t, vk in zip(tokens, vks) if vk not in _MODIFIER_VKS]
    if len(non_mods) >= 2:
        return ActionResult(
            False,
            "DEFINITE_FAIL",
            f"INVALID_HOTKEY_CHORD: 不能把多个非修饰主键同时按死（{'+'.join(tokens)}），请改点按钮或改用单步标准组合键",
        )
    pressed: list[int] = []
    try:
        for vk in vks:
            flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0
            inp = INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, flags, 0, SKYDIVE_EXTRA_MAGIC)))
            if _send_inputs([inp]) != 1:
                return ActionResult(False, "DEFINITE_FAIL", f"key down failed: {vk}")
            pressed.append(vk)
            time.sleep(0.015)
        time.sleep(0.025)
    finally:
        for vk in reversed(pressed):
            flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
            inp = INPUT(
                type=INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, flags, 0, SKYDIVE_EXTRA_MAGIC)),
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
    """急停/崩溃/退出兜底：仅复位当前确实处于按下状态的修饰键与鼠标键。

    关键修复：绝不对未按下的鼠标右键凭空发送 MOUSEEVENTF_RIGHTUP，
    否则 Windows 会在任务结束时于光标处触发 WM_CONTEXTMENU 凭空弹出右键菜单！
    """
    mod_vks = [0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C]
    inputs: list[INPUT] = []
    for vk in mod_vks:
        if user32.GetAsyncKeyState(vk) & 0x8000:
            flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
            inputs.append(
                INPUT(
                    type=INPUT_KEYBOARD,
                    union=_INPUT_UNION(ki=KEYBDINPUT(vk, 0, flags, 0, SKYDIVE_EXTRA_MAGIC)),
                )
            )
    for vk, flag in (
        (0x01, MOUSEEVENTF_LEFTUP),
        (0x02, MOUSEEVENTF_RIGHTUP),
        (0x04, MOUSEEVENTF_MIDDLEUP),
    ):
        if user32.GetAsyncKeyState(vk) & 0x8000:
            inputs.append(
                INPUT(type=INPUT_MOUSE, union=_INPUT_UNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, SKYDIVE_EXTRA_MAGIC)))
            )
    if inputs:
        _send_inputs(inputs)
