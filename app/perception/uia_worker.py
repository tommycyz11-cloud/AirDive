"""Day 3 独立轻量 UIA 扫描子进程 + 1.5s 硬超时强杀重启 + 按窗口/进程熔断器。

核心设计：
1. 本文件既可作为独立轻量子进程运行（`python app/perception/uia_worker.py --worker`），
   也向主进程暴露 `UIAWorkerClient`。
2. 仅扫描当前前台窗口（优先 `uiautomation`，未安装时无缝回退原生 Win32 COM `IUIAutomation`），
   严格限制 max_depth <= 12、max_nodes <= 300，跳过 IsOffscreen 元素，提取：
   `(name, control_type, rect[l, t, r, b], is_enabled, is_password, has_focus)`，
   坐标全链路统一为虚拟桌面物理像素坐标系（子进程启动即开启 Per-Monitor DPI V2）。
3. 1.5s 硬超时：若子进程在 1.5s 内无响应，立刻 `kill()` 强杀并自动拉起全新子进程。
4. 按窗口/进程熔断器：同一 `(root_hwnd 或 process_name)` 连续超时 2 次后触发 60 秒熔断，
   后续扫描在 <1ms 内直接返回 `skipped_circuit_breaker=True`，避免反复阻塞 1.5s。
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
from ctypes import wintypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_MAX_DEPTH = 8
DEFAULT_MAX_NODES = 150
DEFAULT_TIMEOUT_S = 1.5
DEFAULT_BREAKER_THRESHOLD = 2
DEFAULT_BREAKER_DURATION_S = 60.0

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
COINIT_MULTITHREADED = 0x0
CLSCTX_INPROC_SERVER = 0x1
GA_ROOT = 2

# 标准 UIA ControlTypeId -> 名称映射
UIA_CONTROL_TYPE_MAP: Dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}


@dataclass
class UIAElement:
    name: str
    control_type: str
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom) 虚拟桌面物理像素
    is_enabled: bool
    is_password: bool
    has_focus: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "control_type": self.control_type,
            "rect": list(self.rect),
            "is_enabled": self.is_enabled,
            "is_password": self.is_password,
            "has_focus": self.has_focus,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UIAElement":
        raw_rect = data.get("rect", [0, 0, 0, 0])
        rect = (int(raw_rect[0]), int(raw_rect[1]), int(raw_rect[2]), int(raw_rect[3]))
        return cls(
            name=str(data.get("name", "")),
            control_type=str(data.get("control_type", "Unknown")),
            rect=rect,
            is_enabled=bool(data.get("is_enabled", True)),
            is_password=bool(data.get("is_password", False)),
            has_focus=bool(data.get("has_focus", False)),
        )


@dataclass
class UIAScanResult:
    elements: List[UIAElement] = field(default_factory=list)
    hwnd: int = 0
    process_name: str = ""
    elapsed_ms: float = 0.0
    timed_out: bool = False
    skipped_circuit_breaker: bool = False
    backend: str = ""
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "elements": [e.to_dict() for e in self.elements],
            "hwnd": self.hwnd,
            "process_name": self.process_name,
            "elapsed_ms": self.elapsed_ms,
            "timed_out": self.timed_out,
            "skipped_circuit_breaker": self.skipped_circuit_breaker,
            "backend": self.backend,
            "error": self.error,
        }


def _enable_dpi_v2_lightweight() -> None:
    """在独立子进程内极简开启 Per-Monitor DPI Awareness V2（不引入额外依赖）。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


def _get_hwnd_class_name(hwnd: int) -> str:
    if not hwnd:
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(wintypes.HWND(hwnd), buf, 128)
        return buf.value.strip().lower()
    except Exception:
        return ""


def find_desktop_listview_hwnd() -> int:
    """定位 Windows 桌面图标控件 SysListView32 (FolderView)，让桌面所有图标 100% 拿到真实 UIA 名称与像素框。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowExW.restype = wintypes.HWND

        progman = user32.FindWindowW("Progman", None)
        if progman:
            defview = user32.FindWindowExW(progman, None, "SHELLDLL_DefView", None)
            if defview:
                lv = user32.FindWindowExW(defview, None, "SysListView32", None)
                if lv:
                    return int(lv)

        worker = None
        for _ in range(32):
            worker = user32.FindWindowExW(None, worker, "WorkerW", None)
            if not worker:
                break
            defview = user32.FindWindowExW(worker, None, "SHELLDLL_DefView", None)
            if defview:
                lv = user32.FindWindowExW(defview, None, "SysListView32", None)
                if lv:
                    return int(lv)
    except Exception:
        pass
    return 0


def _find_topmost_large_external_window() -> Tuple[int, str]:
    """按 Z-Order 查找最顶层可见且覆盖屏幕主体（>=480x320）的外部常规窗口，防止 pythonw 前台时误叠桌面红框！"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = wintypes.LONG
        dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        found: List[Tuple[int, str]] = []

        def _cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            cloaked = wintypes.DWORD(0)
            if dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                return True
            ex = int(user32.GetWindowLongW(hwnd, -20)) & 0xFFFFFFFF
            if ex & 0x00000080:  # WS_EX_TOOLWINDOW
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            cls = _get_hwnd_class_name(int(hwnd))
            if cls in ("progman", "workerw", "shell_traywnd", "shell_secondarytraywnd"):
                return True
            rc = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            if (rc.right - rc.left) < 480 or (rc.bottom - rc.top) < 320:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pname = ""
            if pid.value:
                h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
                if h:
                    try:
                        buf = ctypes.create_unicode_buffer(512)
                        sz = wintypes.DWORD(512)
                        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                            pname = os.path.basename(buf.value)
                    finally:
                        kernel32.CloseHandle(h)
            if pname.lower().startswith("python"):
                return True
            found.append((int(hwnd), pname))
            return False

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if found:
            return found[0]
    except Exception:
        pass
    return 0, ""


def find_taskbar_hwnd() -> int:
    """定位 Windows 主屏任务栏 Shell_TrayWnd（仅当可见时返回）。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        tray = user32.FindWindowW("Shell_TrayWnd", None)
        if tray and user32.IsWindowVisible(tray):
            return int(tray)
    except Exception:
        pass
    return 0


def _is_taskbar_covered_by_fullscreen(target_hwnd: int, tray_hwnd: int) -> bool:
    """判断当前前台窗口是否真正全屏遮住了任务栏（如全屏视频/游戏）；常规最大化窗口不会遮住任务栏。"""
    if not target_hwnd or not tray_hwnd or target_hwnd == tray_hwnd:
        return False
    cls = _get_hwnd_class_name(target_hwnd)
    if cls in ("progman", "workerw", "shell_traywnd", "shell_secondarytraywnd"):
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        tr = wintypes.RECT()
        wr = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(tray_hwnd), ctypes.byref(tr)):
            return False
        if not user32.GetWindowRect(wintypes.HWND(target_hwnd), ctypes.byref(wr)):
            return False
        # 任务栏高度过小（已自动隐藏）或前台窗口底边覆盖到任务栏下半部 -> 视为被全屏遮挡
        tray_h = tr.bottom - tr.top
        if tray_h < 16:
            return True
        if wr.left <= tr.left + 8 and wr.right >= tr.right - 8 and wr.bottom >= tr.bottom - 4 and wr.top <= 4:
            return True
    except Exception:
        pass
    return False


_TASKBAR_INTERACTIVE_TYPES = {
    "Button",
    "MenuItem",
    "SplitButton",
    "ToggleButton",
    "ListItem",
}
_TASKBAR_NOISE_NAMES = {"任务栏", "taskbar", "运行中的应用程序", "running applications"}


def _filter_taskbar_elements(raw_elems: List[UIAElement], max_icons: int = 22) -> List[UIAElement]:
    """从 Shell_TrayWnd UIA 树中精选真实可点击的任务栏应用/开始/搜索图标，过滤容器与空白占位。"""
    picked: List[UIAElement] = []
    seen_rects: set[Tuple[int, int, int, int]] = set()
    for e in raw_elems:
        name = (e.name or "").strip()
        if not name or name.lower() in _TASKBAR_NOISE_NAMES:
            continue
        if e.control_type not in _TASKBAR_INTERACTIVE_TYPES:
            continue
        w = e.rect[2] - e.rect[0]
        h = e.rect[3] - e.rect[1]
        if not (16 <= w <= 260 and 16 <= h <= 84):
            continue
        if e.rect in seen_rects:
            continue
        seen_rects.add(e.rect)
        picked.append(
            UIAElement(
                name=name,
                control_type="TaskbarButton",
                rect=e.rect,
                is_enabled=e.is_enabled,
                is_password=False,
                has_focus=e.has_focus,
            )
        )
        if len(picked) >= max_icons:
            break
    return picked


def _should_supplement_desktop_icons(hwnd: int, proc_name: str) -> bool:
    """前台处于桌面或任务栏时补扫桌面图标层；若自家光球暂处前台但背后正开着全屏/大应用（如画图），绝不叠加桌面红框！"""
    cls = _get_hwnd_class_name(hwnd)
    if cls in ("progman", "workerw", "shell_traywnd", "shell_secondarytraywnd", ""):
        return True
    p_low = (proc_name or "").lower()
    if p_low.startswith("python"):
        top_hwnd, _ = _find_topmost_large_external_window()
        return top_hwnd == 0
    return False


def get_foreground_window_info() -> Tuple[int, str]:
    """极速获取当前前台顶层窗口的 (root_hwnd, process_name)，耗时 <0.2ms。"""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0, ""
    root = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    root_int = int(root)

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
    proc_name = ""
    if pid.value:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    proc_name = os.path.basename(buf.value)
            finally:
                kernel32.CloseHandle(handle)
    return root_int, proc_name


# ---------------------------------------------------------------------------
# 原生 Win32 COM IUIAutomation 扫描后端（零第三方依赖）
# ---------------------------------------------------------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, guid_str: str) -> "_GUID":
        s = guid_str.strip("{}")
        parts = s.split("-")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        d4_hex = parts[3] + parts[4]
        d4 = (ctypes.c_ubyte * 8)(*[int(d4_hex[i : i + 2], 16) for i in range(0, 16, 2)])
        return cls(d1, d2, d3, d4)


_CLSID_CUIAutomation = _GUID.from_str("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
_IID_IUIAutomation = _GUID.from_str("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")


def _vtable_fn(com_ptr: ctypes.c_void_p, slot: int, restype: Any, *argtypes: Any) -> Any:
    vtable_ptr = ctypes.cast(com_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_addr = vtable_ptr[slot]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(com_ptr: Optional[ctypes.c_void_p]) -> None:
    if com_ptr and com_ptr.value:
        try:
            release = _vtable_fn(com_ptr, 2, wintypes.ULONG)
            release(com_ptr)
        except Exception:
            pass


class _NativeCOMUIAScanner:
    """直接使用 ole32 + IUIAutomation COM vtable 扫描前台窗口。"""

    def __init__(self) -> None:
        self._ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        self._oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)

        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        self._ole32.CoInitializeEx.restype = ctypes.c_long
        self._ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._ole32.CoCreateInstance.restype = ctypes.c_long
        self._oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
        self._oleaut32.SysFreeString.restype = None

        self._ole32.CoInitializeEx(None, COINIT_MULTITHREADED)

        self._uia = ctypes.c_void_p()
        hr = self._ole32.CoCreateInstance(
            ctypes.byref(_CLSID_CUIAutomation),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(_IID_IUIAutomation),
            ctypes.byref(self._uia),
        )
        if hr != 0 or not self._uia.value:
            raise RuntimeError(f"CoCreateInstance(CUIAutomation) failed: hr=0x{hr & 0xFFFFFFFF:08X}")

        self._walker = ctypes.c_void_p()
        get_walker = _vtable_fn(self._uia, 14, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        hr = get_walker(self._uia, ctypes.byref(self._walker))
        if hr != 0 or not self._walker.value:
            _com_release(self._uia)
            raise RuntimeError(f"get_ControlViewWalker failed: hr=0x{hr & 0xFFFFFFFF:08X}")

    def _read_bstr_prop(self, elem: ctypes.c_void_p, slot: int) -> str:
        bstr = ctypes.c_void_p()
        fn = _vtable_fn(elem, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        hr = fn(elem, ctypes.byref(bstr))
        if hr != 0 or not bstr.value:
            return ""
        try:
            return ctypes.wstring_at(bstr.value) or ""
        finally:
            self._oleaut32.SysFreeString(bstr)

    def _read_bool_prop(self, elem: ctypes.c_void_p, slot: int, default: bool = False) -> bool:
        val = wintypes.BOOL(0)
        fn = _vtable_fn(elem, slot, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))
        hr = fn(elem, ctypes.byref(val))
        return bool(val.value) if hr == 0 else default

    def _read_control_type(self, elem: ctypes.c_void_p) -> str:
        ct_id = ctypes.c_int(0)
        fn = _vtable_fn(elem, 21, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
        hr = fn(elem, ctypes.byref(ct_id))
        if hr != 0:
            return "Unknown"
        return UIA_CONTROL_TYPE_MAP.get(ct_id.value, f"ControlType_{ct_id.value}")

    def _read_rect(self, elem: ctypes.c_void_p) -> Tuple[int, int, int, int]:
        rc = wintypes.RECT()
        fn = _vtable_fn(elem, 43, ctypes.c_long, ctypes.POINTER(wintypes.RECT))
        hr = fn(elem, ctypes.byref(rc))
        if hr != 0:
            return (0, 0, 0, 0)
        return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))

    def _first_child(self, elem: ctypes.c_void_p) -> Optional[ctypes.c_void_p]:
        child = ctypes.c_void_p()
        fn = _vtable_fn(
            self._walker,
            4,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = fn(self._walker, elem, ctypes.byref(child))
        if hr == 0 and child.value:
            return child
        return None

    def _next_sibling(self, elem: ctypes.c_void_p) -> Optional[ctypes.c_void_p]:
        nxt = ctypes.c_void_p()
        fn = _vtable_fn(
            self._walker,
            6,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = fn(self._walker, elem, ctypes.byref(nxt))
        if hr == 0 and nxt.value:
            return nxt
        return None

    def scan_hwnd(
        self,
        hwnd: int,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> List[UIAElement]:
        if not hwnd:
            return []
        root = ctypes.c_void_p()
        elem_from_hwnd = _vtable_fn(
            self._uia,
            6,
            ctypes.c_long,
            wintypes.HWND,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = elem_from_hwnd(self._uia, wintypes.HWND(hwnd), ctypes.byref(root))
        if hr != 0 or not root.value:
            return []

        results: List[UIAElement] = []
        visited = 0
        # 显式栈做 BFS/DFS，确保严格受 max_depth 与 max_nodes 约束
        stack: List[Tuple[ctypes.c_void_p, int]] = [(root, 0)]
        try:
            while stack and visited < max_nodes:
                elem, depth = stack.pop()
                try:
                    visited += 1
                    is_offscreen = self._read_bool_prop(elem, 38, default=False)
                    if is_offscreen:
                        continue

                    rect = self._read_rect(elem)
                    w = rect[2] - rect[0]
                    h = rect[3] - rect[1]
                    if w > 0 and h > 0:
                        name = self._read_bstr_prop(elem, 23).strip()
                        ctrl_type = self._read_control_type(elem)
                        is_enabled = self._read_bool_prop(elem, 28, default=True)
                        is_password = self._read_bool_prop(elem, 35, default=False)
                        has_focus = self._read_bool_prop(elem, 26, default=False)
                        results.append(
                            UIAElement(
                                name=name,
                                control_type=ctrl_type,
                                rect=rect,
                                is_enabled=is_enabled,
                                is_password=is_password,
                                has_focus=has_focus,
                            )
                        )

                    if depth < max_depth and visited < max_nodes:
                        children: List[ctypes.c_void_p] = []
                        child = self._first_child(elem)
                        while child is not None and (visited + len(children)) < max_nodes:
                            children.append(child)
                            child = self._next_sibling(child)
                        # 逆序入栈以保持自然前序遍历顺序
                        for ch in reversed(children):
                            stack.append((ch, depth + 1))
                finally:
                    _com_release(elem)
        finally:
            while stack:
                rem, _ = stack.pop()
                _com_release(rem)
        return results

    def close(self) -> None:
        _com_release(self._walker)
        self._walker = ctypes.c_void_p()
        _com_release(self._uia)
        self._uia = ctypes.c_void_p()


# ---------------------------------------------------------------------------
# 可选 uiautomation 库后端（若环境已安装则优先使用）
# ---------------------------------------------------------------------------


class _UIAutomationPkgScanner:
    """基于第三方 `uiautomation` 包的前台窗口扫描器（启动即预热 COM，单属性容错不中断子树遍历）。"""

    def __init__(self) -> None:
        import uiautomation as auto  # type: ignore

        self._auto = auto
        # 启动即预热 comtypes UIAutomationClient，避免首次 scan 耗时 800ms 触发超时被杀
        try:
            _ = auto.GetRootControl()
        except Exception:
            pass

    def scan_hwnd(
        self,
        hwnd: int,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> List[UIAElement]:
        if not hwnd:
            return []
        root = self._auto.ControlFromHandle(hwnd)
        if root is None:
            return []

        results: List[UIAElement] = []
        visited = 0
        stack: List[Tuple[Any, int]] = [(root, 0)]
        while stack and visited < max_nodes:
            ctrl, depth = stack.pop()
            visited += 1
            # 单节点属性容错：绝不因根/容器控件某个属性抛 COMError 而跳过 GetChildren()！
            try:
                is_offscreen = bool(ctrl.IsOffscreen)
            except Exception:
                is_offscreen = False
            if is_offscreen and depth > 0:
                continue

            try:
                br = ctrl.BoundingRectangle
                rect = (int(br.left), int(br.top), int(br.right), int(br.bottom))
            except Exception:
                rect = (0, 0, 0, 0)

            if (rect[2] - rect[0]) > 1 and (rect[3] - rect[1]) > 1:
                try:
                    ct_name = str(ctrl.ControlTypeName or "Unknown")
                except Exception:
                    ct_name = "Unknown"
                if ct_name.endswith("Control") and len(ct_name) > 7:
                    ct_name = ct_name[:-7]
                try:
                    name = str(ctrl.Name or "").strip()
                except Exception:
                    name = ""
                try:
                    is_enabled = bool(ctrl.IsEnabled)
                except Exception:
                    is_enabled = True
                try:
                    is_password = bool(ctrl.IsPassword)
                except Exception:
                    is_password = False
                try:
                    has_focus = bool(ctrl.HasKeyboardFocus)
                except Exception:
                    has_focus = False

                results.append(
                    UIAElement(
                        name=name,
                        control_type=ct_name,
                        rect=rect,
                        is_enabled=is_enabled,
                        is_password=is_password,
                        has_focus=has_focus,
                    )
                )

            if depth < max_depth and visited < max_nodes:
                try:
                    children = ctrl.GetChildren() or []
                except Exception:
                    children = []
                for ch in reversed(children[: max(0, max_nodes - visited)]):
                    stack.append((ch, depth + 1))
        return results

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# 独立子进程入口
# ---------------------------------------------------------------------------


def _run_worker_main() -> int:
    _enable_dpi_v2_lightweight()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    def emit(payload: Dict[str, Any]) -> None:
        # 必须 ensure_ascii=True：Windows pythonw 子进程默认 stdout 可能是 GBK，
        # 一旦窗口标题含 \u200e / \u203a 等字符，ensure_ascii=False 会直接抛 UnicodeEncodeError 丢光全部 UIA 元素！
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()

    scanner: Any = None
    fallback_scanner: Any = None
    backend = "none"
    try:
        try:
            scanner = _NativeCOMUIAScanner()
            backend = "win32_com"
        except Exception:
            scanner = _UIAutomationPkgScanner()
            backend = "uiautomation"
    except Exception as exc:
        emit({"event": "ready", "ok": False, "backend": "none", "error": str(exc)})
        return 1

    emit({"event": "ready", "ok": True, "backend": backend})

    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue

            cmd = msg.get("cmd")
            req_id = int(msg.get("req_id", 0))

            if cmd == "quit":
                break

            if cmd == "scan":
                t0 = time.perf_counter()
                # 测试辅助参数：模拟 UIA 卡死以验证 1.5s 强杀与熔断器
                simulate_hang_s = float(msg.get("simulate_hang_s", 0.0) or 0.0)
                if simulate_hang_s > 0.0:
                    time.sleep(simulate_hang_s)

                req_hwnd = int(msg.get("hwnd", 0) or 0)
                max_depth = min(DEFAULT_MAX_DEPTH, max(1, int(msg.get("max_depth", DEFAULT_MAX_DEPTH))))
                max_nodes = min(DEFAULT_MAX_NODES, max(1, int(msg.get("max_nodes", DEFAULT_MAX_NODES))))

                fg_hwnd, fg_proc = get_foreground_window_info()
                target_hwnd = req_hwnd if req_hwnd else fg_hwnd
                proc_name = str(msg.get("process_name") or fg_proc)

                # 若当前前台暂为自家光球（pythonw）且背后正覆盖着大应用窗口（如画图/Chrome），直接转扫该真实应用窗口！
                if proc_name.lower().startswith("python"):
                    under_hwnd, under_proc = _find_topmost_large_external_window()
                    if under_hwnd:
                        target_hwnd = under_hwnd
                        proc_name = under_proc or proc_name

                try:
                    elems = scanner.scan_hwnd(target_hwnd, max_depth=max_depth, max_nodes=max_nodes)
                    if not elems and backend == "win32_com":
                        if fallback_scanner is None:
                            try:
                                fallback_scanner = _UIAutomationPkgScanner()
                            except Exception:
                                fallback_scanner = False
                        if fallback_scanner:
                            elems = fallback_scanner.scan_hwnd(target_hwnd, max_depth=max_depth, max_nodes=max_nodes)

                    # 当处在桌面 / 任务栏 / 自家光球前台时，顺手毫秒级补扫桌面图标层 SysListView32，
                    # 确保 QQ / 微信 / Chrome / 桌面文档全部获得精准真实红框编号！
                    if _should_supplement_desktop_icons(target_hwnd, proc_name):
                        desk_lv = find_desktop_listview_hwnd()
                        if desk_lv and desk_lv != target_hwnd:
                            try:
                                desk_elems = scanner.scan_hwnd(desk_lv, max_depth=3, max_nodes=85)
                                if desk_elems:
                                    seen_rects = {e.rect for e in elems}
                                    extra = [e for e in desk_elems if e.rect not in seen_rects]
                                    elems = extra + elems
                            except Exception:
                                pass

                    # v3.18.1 顺手毫秒级补扫 Windows 任务栏图标（Shell_TrayWnd），
                    # 让微信 / Chrome / Edge / 资源管理器等任务栏按钮永远带真实 [编号]Taskbar:名称，彻底杜绝盲猜坐标点错旁边图标！
                    tray_hwnd = find_taskbar_hwnd()
                    if tray_hwnd and not _is_taskbar_covered_by_fullscreen(target_hwnd, tray_hwnd):
                        try:
                            raw_tb = (
                                elems
                                if tray_hwnd == target_hwnd
                                else scanner.scan_hwnd(tray_hwnd, max_depth=9, max_nodes=120)
                            )
                            tb_icons = _filter_taskbar_elements(raw_tb, max_icons=22)
                            if tb_icons:
                                seen_rects = {e.rect for e in elems}
                                extra_tb = [e for e in tb_icons if e.rect not in seen_rects]
                                elems = elems + extra_tb
                        except Exception:
                            pass

                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    emit(
                        {
                            "event": "scan_result",
                            "req_id": req_id,
                            "hwnd": target_hwnd,
                            "process_name": proc_name,
                            "elements": [e.to_dict() for e in elems],
                            "elapsed_ms": elapsed_ms,
                            "backend": backend,
                            "error": None,
                        }
                    )
                except Exception as exc:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    emit(
                        {
                            "event": "scan_result",
                            "req_id": req_id,
                            "hwnd": target_hwnd,
                            "process_name": proc_name,
                            "elements": [],
                            "elapsed_ms": elapsed_ms,
                            "backend": backend,
                            "error": str(exc),
                        }
                    )
    finally:
        if scanner is not None:
            try:
                scanner.close()
            except Exception:
                pass
    return 0


# ---------------------------------------------------------------------------
# 主进程客户端（含 1.5s 硬超时强杀重启 + 按窗口/进程 60s 熔断器）
# ---------------------------------------------------------------------------


class UIAWorkerClient:
    """管理独立 UIA 子进程的生命周期、1.5s 硬超时强杀重启与按窗口/进程熔断器。"""

    def __init__(
        self,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        breaker_threshold: int = DEFAULT_BREAKER_THRESHOLD,
        breaker_duration_s: float = DEFAULT_BREAKER_DURATION_S,
        auto_start: bool = True,
    ) -> None:
        self.timeout_s = float(timeout_s)
        self.breaker_threshold = int(breaker_threshold)
        self.breaker_duration_s = float(breaker_duration_s)

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._resp_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._ready_event = threading.Event()
        self._backend: str = ""
        self._req_seq: int = 0

        # 熔断器状态：key -> 连续超时次数 / 熔断截止 monotonic 时间戳
        self._consecutive_timeouts: Dict[str, int] = {}
        self._breaker_until: Dict[str, float] = {}
        self.respawn_count: int = 0

        atexit.register(self.stop)
        if auto_start:
            self.start()

    @property
    def worker_pid(self) -> Optional[int]:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return proc.pid
        return None

    @property
    def backend(self) -> str:
        return self._backend

    def _breaker_keys(self, hwnd: int, process_name: str) -> List[str]:
        keys: List[str] = []
        if process_name:
            keys.append(f"proc:{process_name.lower()}")
        if hwnd:
            keys.append(f"hwnd:{hwnd}")
        return keys

    def is_circuit_broken(self, hwnd: int = 0, process_name: str = "") -> bool:
        now = time.monotonic()
        for key in self._breaker_keys(hwnd, process_name):
            until = self._breaker_until.get(key, 0.0)
            if until > now:
                return True
        return False

    def _record_timeout(self, hwnd: int, process_name: str) -> None:
        now = time.monotonic()
        for key in self._breaker_keys(hwnd, process_name):
            cnt = self._consecutive_timeouts.get(key, 0) + 1
            if cnt >= self.breaker_threshold:
                self._breaker_until[key] = now + self.breaker_duration_s
                self._consecutive_timeouts[key] = 0
            else:
                self._consecutive_timeouts[key] = cnt

    def _record_success(self, hwnd: int, process_name: str) -> None:
        for key in self._breaker_keys(hwnd, process_name):
            self._consecutive_timeouts[key] = 0

    def reset_circuit_breaker(self) -> None:
        self._consecutive_timeouts.clear()
        self._breaker_until.clear()

    def _drain_queue(self) -> None:
        while True:
            try:
                self._resp_queue.get_nowait()
            except queue.Empty:
                break

    def _start_locked(self, ready_timeout: float = 3.0) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True

        self._drain_queue()
        self._ready_event.clear()

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--uia-worker"]
        else:
            cmd = [sys.executable, os.path.abspath(__file__), "--worker"]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=creationflags,
        )

        proc = self._proc

        def _reader() -> None:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if msg.get("event") == "ready":
                    self._backend = str(msg.get("backend", ""))
                    self._ready_event.set()
                else:
                    self._resp_queue.put(msg)

        self._reader_thread = threading.Thread(target=_reader, daemon=True)
        self._reader_thread.start()
        return self._ready_event.wait(timeout=ready_timeout)

    def start(self, ready_timeout: float = 3.0) -> bool:
        with self._lock:
            return self._start_locked(ready_timeout=ready_timeout)

    def _kill_and_respawn_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        self._drain_queue()
        self.respawn_count += 1
        self._start_locked(ready_timeout=3.0)

    def scan_foreground(
        self,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
        timeout_s: Optional[float] = None,
        target_hwnd: Optional[int] = None,
        target_process_name: Optional[str] = None,
        simulate_hang_s: float = 0.0,
    ) -> UIAScanResult:
        """扫描当前前台窗口；超时强杀并自动重启；命中熔断器时 <1ms 直接跳过。"""
        t0 = time.perf_counter()

        if target_hwnd is None or target_process_name is None:
            fg_hwnd, fg_proc = get_foreground_window_info()
            hwnd = fg_hwnd if target_hwnd is None else int(target_hwnd)
            proc_name = fg_proc if target_process_name is None else str(target_process_name)
        else:
            hwnd = int(target_hwnd)
            proc_name = str(target_process_name)

        # 1. 熔断器前置快速路径（<1ms）
        if self.is_circuit_broken(hwnd=hwnd, process_name=proc_name):
            return UIAScanResult(
                elements=[],
                hwnd=hwnd,
                process_name=proc_name,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                timed_out=False,
                skipped_circuit_breaker=True,
                backend=self._backend,
            )

        eff_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        eff_depth = min(DEFAULT_MAX_DEPTH, max(1, int(max_depth)))
        eff_nodes = min(DEFAULT_MAX_NODES, max(1, int(max_nodes)))

        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                if not self._start_locked(ready_timeout=3.0):
                    return UIAScanResult(
                        elements=[],
                        hwnd=hwnd,
                        process_name=proc_name,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        error="worker_start_failed",
                    )

            self._req_seq += 1
            req_id = self._req_seq
            self._drain_queue()

            payload = {
                "cmd": "scan",
                "req_id": req_id,
                "hwnd": hwnd,
                "process_name": proc_name,
                "max_depth": eff_depth,
                "max_nodes": eff_nodes,
                "simulate_hang_s": float(simulate_hang_s),
            }
            try:
                assert self._proc is not None and self._proc.stdin is not None
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except Exception as exc:
                self._kill_and_respawn_locked()
                return UIAScanResult(
                    elements=[],
                    hwnd=hwnd,
                    process_name=proc_name,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    error=f"worker_write_failed:{exc}",
                )

            deadline = time.monotonic() + eff_timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # 硬超时：立刻强杀子进程并自动重启 + 记录熔断计数
                    self._record_timeout(hwnd=hwnd, process_name=proc_name)
                    self._kill_and_respawn_locked()
                    return UIAScanResult(
                        elements=[],
                        hwnd=hwnd,
                        process_name=proc_name,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        timed_out=True,
                        skipped_circuit_breaker=False,
                        backend=self._backend,
                        error=f"uia_timeout>{eff_timeout:.2f}s",
                    )
                try:
                    msg = self._resp_queue.get(timeout=remaining)
                except queue.Empty:
                    self._record_timeout(hwnd=hwnd, process_name=proc_name)
                    self._kill_and_respawn_locked()
                    return UIAScanResult(
                        elements=[],
                        hwnd=hwnd,
                        process_name=proc_name,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        timed_out=True,
                        skipped_circuit_breaker=False,
                        backend=self._backend,
                        error=f"uia_timeout>{eff_timeout:.2f}s",
                    )

                if msg.get("event") == "scan_result" and int(msg.get("req_id", -1)) == req_id:
                    self._record_success(hwnd=hwnd, process_name=proc_name)
                    elems = [UIAElement.from_dict(d) for d in msg.get("elements", [])]
                    return UIAScanResult(
                        elements=elems,
                        hwnd=int(msg.get("hwnd", hwnd)),
                        process_name=str(msg.get("process_name", proc_name)),
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        timed_out=False,
                        skipped_circuit_breaker=False,
                        backend=str(msg.get("backend", self._backend)),
                        error=msg.get("error"),
                    )

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=1.0)
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Skydive lightweight UIA worker")
    parser.add_argument("--worker", action="store_true", help="Run as stdin/stdout JSON worker subprocess")
    args = parser.parse_args()
    if args.worker:
        return _run_worker_main()

    # 非 --worker 模式时做一次快速自检
    client = UIAWorkerClient(auto_start=True)
    try:
        res = client.scan_foreground()
        print(
            json.dumps(
                {
                    "hwnd": res.hwnd,
                    "process_name": res.process_name,
                    "backend": res.backend,
                    "count": len(res.elements),
                    "elapsed_ms": round(res.elapsed_ms, 2),
                    "timed_out": res.timed_out,
                    "skipped_circuit_breaker": res.skipped_circuit_breaker,
                },
                ensure_ascii=False,
            )
        )
    finally:
        client.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
