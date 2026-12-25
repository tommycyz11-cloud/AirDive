"""Day 1 统一坐标系与 Per-Monitor DPI Awareness V2 初始化模块。

全链路铁律：
1. 进程启动首行必须以 64 位 c_void_p(-4) 调用 SetProcessDpiAwarenessContext，
   严禁直接传 Python int(-4)（64 位 Windows 上会被截断导致静默失效）。
2. 全链路统一使用“虚拟桌面物理像素坐标系”（支持多屏与副屏负坐标）。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from typing import List, Tuple

user32 = ctypes.WinDLL("user32", use_last_error=True)
shcore = ctypes.WinDLL("shcore", use_last_error=True)

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
MDT_EFFECTIVE_DPI = 0

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# 显式声明 64 位函数签名，避免 ctypes 指针截断
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int

shcore.GetDpiForMonitor.argtypes = [
    wintypes.HMONITOR,
    ctypes.c_int,
    ctypes.POINTER(wintypes.UINT),
    ctypes.POINTER(wintypes.UINT),
]
shcore.GetDpiForMonitor.restype = ctypes.c_long


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    wintypes.LPARAM,
)

user32.EnumDisplayMonitors.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(wintypes.RECT),
    MONITORENUMPROC,
    wintypes.LPARAM,
]
user32.EnumDisplayMonitors.restype = wintypes.BOOL

user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
user32.GetMonitorInfoW.restype = wintypes.BOOL


@dataclass(frozen=True)
class VirtualScreen:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


@dataclass(frozen=True)
class MonitorInfo:
    index: int
    device: str
    left: int
    top: int
    right: int
    bottom: int
    dpi_x: int
    dpi_y: int
    is_primary: bool

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def scale(self) -> float:
        return round(self.dpi_x / 96.0, 4)


_dpi_initialized = False


def enable_per_monitor_dpi_v2() -> bool:
    """开启 Per-Monitor DPI Awareness V2（幂等，进程入口必须第一时间调用）。"""
    global _dpi_initialized
    if _dpi_initialized:
        return True
    ok = bool(user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    if not ok:
        # 已在 Manifest 或更早阶段设置过时，GetLastError() == ERROR_ACCESS_DENIED (5)
        err = ctypes.get_last_error()
        if err == 5:
            ok = True
    _dpi_initialized = ok
    return ok


def get_virtual_screen() -> VirtualScreen:
    """获取跨多屏的虚拟桌面物理像素范围（副屏在左/上时 left/top 可为负）。"""
    enable_per_monitor_dpi_v2()
    return VirtualScreen(
        left=user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        top=user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        width=user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        height=user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


def enum_monitors() -> List[MonitorInfo]:
    """枚举所有物理显示器及其虚拟桌面物理边界与 DPI 缩放比。"""
    enable_per_monitor_dpi_v2()
    monitors: List[MonitorInfo] = []

    def _callback(hmon, hdc, lprect, lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            dpi_x = wintypes.UINT(96)
            dpi_y = wintypes.UINT(96)
            shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
            monitors.append(
                MonitorInfo(
                    index=len(monitors),
                    device=info.szDevice,
                    left=info.rcMonitor.left,
                    top=info.rcMonitor.top,
                    right=info.rcMonitor.right,
                    bottom=info.rcMonitor.bottom,
                    dpi_x=dpi_x.value,
                    dpi_y=dpi_y.value,
                    is_primary=bool(info.dwFlags & 1),
                )
            )
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_callback), 0)
    return monitors


def physical_to_normalized_virtual(x: int, y: int) -> Tuple[int, int]:
    """将虚拟桌面物理像素坐标转换为 SendInput(MOUSEEVENTF_VIRTUALDESK) 所需的 [0, 65535] 绝对坐标。"""
    vs = get_virtual_screen()
    clamped_x = max(vs.left, min(x, vs.right - 1))
    clamped_y = max(vs.top, min(y, vs.bottom - 1))
    nx = round((clamped_x - vs.left) * 65535 / max(1, vs.width - 1))
    ny = round((clamped_y - vs.top) * 65535 / max(1, vs.height - 1))
    return int(nx), int(ny)


def local_to_virtual(monitor: MonitorInfo, local_x: int, local_y: int) -> Tuple[int, int]:
    """将单屏抓图局部物理坐标换算为全链路统一的虚拟桌面物理坐标。"""
    return monitor.left + local_x, monitor.top + local_y
