"""Day 1-2 高可靠抓屏与全屏敏感窗口门禁模块。

核心设计（对齐 v2.1 + 备忘 4 & 5）：
1. 优先尝试 bettercam (DXGI Desktop Duplication)，内置最近一帧缓存应对静止帧返回 None；
   不可用或异常（休眠/锁屏/分辨率切换）时无缝回退到原生 Win32 GDI BitBlt。
2. 抓屏出口统一附带虚拟桌面物理坐标原点 (origin_x, origin_y)，全链路零坐标错位。
3. 上传前执行【敏感窗口门禁】：用 EnumWindows 扫描当前显示器上所有可见顶层窗口
   （防止分屏/副屏/后台露出半截的密码管理器或网银泄露），命中即阻断上传。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from PIL import Image

from app.core.dpi import MonitorInfo, enable_per_monitor_dpi_v2, enum_monitors, get_virtual_screen

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

DEFAULT_SENSITIVE_TITLE_KEYWORDS = (
    "登录",
    "登陆",
    "支付",
    "网银",
    "付款",
    "安全验证",
    "密码",
    "验证码",
    "password",
    "sign in",
    "log in",
    "login",
    "keychain",
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "alipay",
)

DEFAULT_SENSITIVE_PROCESS_KEYWORDS = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "enpass",
    "credentialuibroker",
)


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

dwmapi.DwmGetWindowAttribute.argtypes = [
    wintypes.HWND,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
]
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

user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [
    wintypes.HDC,
    wintypes.HBITMAP,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    ctypes.POINTER(BITMAPINFO),
    wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL


@dataclass
class VisibleWindow:
    hwnd: int
    pid: int
    process_name: str
    title: str
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom) 虚拟桌面物理坐标


@dataclass
class SensitiveHit:
    window: VisibleWindow
    reason: str


@dataclass
class CaptureFrame:
    image: Image.Image
    origin_x: int  # 虚拟桌面物理像素 X 原点
    origin_y: int  # 虚拟桌面物理像素 Y 原点
    width: int
    height: int
    backend: str   # "bettercam" | "gdi" | "bettercam_cached"
    timestamp: float
    elapsed_ms: float

    def to_virtual(self, local_x: int, local_y: int) -> Tuple[int, int]:
        return self.origin_x + local_x, self.origin_y + local_y


def _get_process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _is_window_cloaked(hwnd: int) -> bool:
    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def _rects_intersect(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> bool:
    return not (a[2] <= b[0] or a[0] >= b[2] or a[3] <= b[1] or a[1] >= b[3])


def enum_visible_windows(
    region: Optional[Tuple[int, int, int, int]] = None,
    exclude_own_pid: bool = True,
    include_untitled: bool = False,
) -> List[VisibleWindow]:
    """枚举当前屏幕区域内所有真实可见（非最小化、非 UWP 幽灵）的顶层窗口。

    当 include_untitled=True（供遮挡校验白名单使用）时，一并保留无标题真实可见窗
    （如 PowerPoint OfficePLUS WinForms 面板、Ribbon 浮层、Electron 无标题弹窗），
    彻底杜绝将其误判为“突发遮挡弹窗”导致连续 BLOCKED_OCCLUDED 拒动鼠标！
    """
    enable_per_monitor_dpi_v2()
    own_pid = os.getpid()
    results: List[VisibleWindow] = []

    def _cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        if _is_window_cloaked(hwnd):
            return True
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w_rect = (rect.left, rect.top, rect.right, rect.bottom)
        if (w_rect[2] - w_rect[0]) <= 1 or (w_rect[3] - w_rect[1]) <= 1:
            return True
        if region is not None and not _rects_intersect(w_rect, region):
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if exclude_own_pid and pid.value == own_pid:
            return True

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value

        if not title and not include_untitled:
            return True

        results.append(
            VisibleWindow(
                hwnd=int(hwnd),
                pid=int(pid.value),
                process_name=_get_process_name(int(pid.value)),
                title=title,
                rect=w_rect,
            )
        )
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return results


def check_sensitive_windows(
    region: Optional[Tuple[int, int, int, int]] = None,
    title_keywords: Sequence[str] = DEFAULT_SENSITIVE_TITLE_KEYWORDS,
    process_keywords: Sequence[str] = DEFAULT_SENSITIVE_PROCESS_KEYWORDS,
) -> List[SensitiveHit]:
    """上传截屏前的敏感窗口门禁：扫描目标区域内所有可见顶层窗口（含分屏/后台露出）。"""
    hits: List[SensitiveHit] = []
    for win in enum_visible_windows(region=region):
        t_low = win.title.lower()
        p_low = win.process_name.lower()
        for kw in process_keywords:
            if kw in p_low:
                hits.append(SensitiveHit(window=win, reason=f"sensitive_process:{kw}"))
                break
        else:
            for kw in title_keywords:
                if kw in t_low:
                    hits.append(SensitiveHit(window=win, reason=f"sensitive_title:{kw}"))
                    break
    return hits


class ScreenCapturer:
    """DXGI (bettercam) 优先 + 最近帧缓存 + 原生 Win32 GDI BitBlt 无缝回退。"""

    def __init__(self, monitor_index: Optional[int] = None) -> None:
        enable_per_monitor_dpi_v2()
        self.monitor_index = monitor_index
        self._cam = None
        self._last_image: Optional[Image.Image] = None
        self._try_init_bettercam()

    def _try_init_bettercam(self) -> None:
        try:
            import bettercam  # type: ignore

            idx = 0 if self.monitor_index is None else self.monitor_index
            self._cam = bettercam.create(output_idx=idx, output_color="RGB")
        except Exception:
            self._cam = None

    def _capture_gdi(self, left: int, top: int, width: int, height: int) -> Image.Image:
        hdc_screen = user32.GetDC(None)
        if not hdc_screen:
            raise RuntimeError("GetDC(NULL) failed")
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        hbitmap = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        old_obj = gdi32.SelectObject(hdc_mem, hbitmap)
        try:
            ok = gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, left, top, SRCCOPY | CAPTUREBLT)
            if not ok:
                raise RuntimeError(f"BitBlt failed, err={ctypes.get_last_error()}")

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB

            buf_size = width * height * 4
            raw = ctypes.create_string_buffer(buf_size)
            lines = gdi32.GetDIBits(hdc_mem, hbitmap, 0, height, raw, ctypes.byref(bmi), DIB_RGB_COLORS)
            if lines != height:
                raise RuntimeError(f"GetDIBits returned {lines}/{height}")

            return Image.frombuffer("RGB", (width, height), raw.raw, "raw", "BGRX", 0, 1).copy()
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbitmap)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)

    def _resolve_target_region(self) -> Tuple[int, int, int, int, Optional[MonitorInfo]]:
        monitors = enum_monitors()
        if self.monitor_index is not None and 0 <= self.monitor_index < len(monitors):
            m = monitors[self.monitor_index]
            return m.left, m.top, m.width, m.height, m
        vs = get_virtual_screen()
        return vs.left, vs.top, vs.width, vs.height, None

    def capture(self, check_sensitive: bool = True) -> Tuple[Optional[CaptureFrame], List[SensitiveHit]]:
        """抓屏并附带敏感窗口门禁检查。若命中敏感窗口且 check_sensitive=True，返回 (None, hits)。"""
        t0 = time.perf_counter()
        left, top, width, height, mon = self._resolve_target_region()
        region = (left, top, left + width, top + height)

        if check_sensitive:
            hits = check_sensitive_windows(region=region)
            if hits:
                return None, hits
        else:
            hits = []

        # 单屏且 bettercam 可用时优先 DXGI
        if self._cam is not None and mon is not None:
            try:
                arr = self._cam.grab()
                if arr is not None:
                    img = Image.fromarray(arr)
                    self._last_image = img
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    return (
                        CaptureFrame(
                            image=img,
                            origin_x=left,
                            origin_y=top,
                            width=img.width,
                            height=img.height,
                            backend="bettercam",
                            timestamp=time.time(),
                            elapsed_ms=elapsed,
                        ),
                        hits,
                    )
                if self._last_image is not None:
                    elapsed = (time.perf_counter() - t0) * 1000.0
                    return (
                        CaptureFrame(
                            image=self._last_image.copy(),
                            origin_x=left,
                            origin_y=top,
                            width=self._last_image.width,
                            height=self._last_image.height,
                            backend="bettercam_cached",
                            timestamp=time.time(),
                            elapsed_ms=elapsed,
                        ),
                        hits,
                    )
            except Exception:
                self._cam = None  # 异常时降级到 GDI

        img = self._capture_gdi(left, top, width, height)
        self._last_image = img
        elapsed = (time.perf_counter() - t0) * 1000.0
        return (
            CaptureFrame(
                image=img,
                origin_x=left,
                origin_y=top,
                width=img.width,
                height=img.height,
                backend="gdi",
                timestamp=time.time(),
                elapsed_ms=elapsed,
            ),
            hits,
        )

    def close(self) -> None:
        if self._cam is not None:
            try:
                self._cam.release()
            except Exception:
                pass
            self._cam = None
