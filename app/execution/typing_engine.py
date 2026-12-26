"""Day 1-2 中文免疫打字与原子剪贴板事务引擎。

核心设计（对齐 v2.1 + 备忘 5）：
1. 剪贴板 OpenClipboard 带指数退避短重试（防止被截图工具/输入法瞬时锁死）。
2. 同时写入微软隐藏格式：
   - CanIncludeInClipboardHistory = 0（不污染 Win+V 历史）
   - ExcludeClipboardContentFromMonitorProcessing = 0（防云剪贴板/Ditto/Snipaste 抓取）
3. 仅备份/还原纯文本格式；若原剪贴板包含文件(CF_HDROP)或复杂对象，跳过复杂还原防崩溃。
4. 粘贴后等待 250ms（200~300ms）再还原，适配微信/Office/Electron 异步读取剪贴板。
5. 自动识别终端窗口类名（ConsoleWindowClass / CASCADIA_HOSTING_WINDOW_CLASS / mintty），
   自动改用 Ctrl+Shift+V 粘贴；剪贴板失败时无缝降级为 SendInput(KEYEVENTF_UNICODE)。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from dataclasses import dataclass
from typing import Optional

from app.execution.win32_input import ActionResult, has_open_popup_menu, hotkey, send_unicode_text

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CF_UNICODETEXT = 13
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002

TERMINAL_CLASS_NAMES = {
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "mintty",
    "putty",
    "virtualconsoleclass",
}

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL

_FMT_NO_HISTORY = user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
_FMT_NO_MONITOR = user32.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")


@dataclass
class ClipboardSnapshot:
    has_plain_text: bool
    text: Optional[str] = None
    skipped_complex: bool = False


def _open_clipboard_with_retry(max_retries: int = 8) -> bool:
    delay = 0.015
    for _ in range(max_retries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(delay)
        delay = min(delay * 1.5, 0.08)
    return False


def _alloc_bytes_to_hglobal(data: bytes) -> int:
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not hmem:
        raise MemoryError("GlobalAlloc failed")
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        raise MemoryError("GlobalLock failed")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        kernel32.GlobalUnlock(hmem)
    return int(hmem)


def _read_clipboard_snapshot() -> Optional[ClipboardSnapshot]:
    if not _open_clipboard_with_retry():
        return None
    try:
        # 文件列表等复杂非文本格式不强行序列化还原，防崩溃
        if user32.IsClipboardFormatAvailable(CF_HDROP):
            return ClipboardSnapshot(has_plain_text=False, skipped_complex=True)
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ClipboardSnapshot(has_plain_text=False, skipped_complex=False)
        hdata = user32.GetClipboardData(CF_UNICODETEXT)
        if not hdata:
            return ClipboardSnapshot(has_plain_text=False)
        ptr = kernel32.GlobalLock(hdata)
        if not ptr:
            return ClipboardSnapshot(has_plain_text=False)
        try:
            text = ctypes.wstring_at(ptr)
            return ClipboardSnapshot(has_plain_text=True, text=text)
        finally:
            kernel32.GlobalUnlock(hdata)
    finally:
        user32.CloseClipboard()


def _write_clipboard_text(text: str, mark_private: bool = True) -> bool:
    if not _open_clipboard_with_retry():
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        raw_utf16 = (text + "\x00").encode("utf-16-le")
        h_text = _alloc_bytes_to_hglobal(raw_utf16)
        if not user32.SetClipboardData(CF_UNICODETEXT, h_text):
            kernel32.GlobalFree(h_text)
            return False

        if mark_private:
            zero_dword = (0).to_bytes(4, "little")
            for fmt in (_FMT_NO_HISTORY, _FMT_NO_MONITOR):
                if fmt:
                    h_flag = _alloc_bytes_to_hglobal(zero_dword)
                    if not user32.SetClipboardData(fmt, h_flag):
                        kernel32.GlobalFree(h_flag)
        return True
    finally:
        user32.CloseClipboard()


def _is_foreground_terminal() -> bool:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value.strip().lower() in TERMINAL_CLASS_NAMES


def type_text(
    text: str,
    prefer_clipboard: bool = True,
    paste_wait_ms: int = 250,
    clear_before: bool = False,
) -> ActionResult:
    """高可靠中文/多语言文本输入：原子剪贴板粘贴优先，失败自动降级 Unicode SendInput。"""
    if clear_before:
        hotkey(["ctrl", "a"])
        time.sleep(0.03)
        hotkey(["backspace"])
        time.sleep(0.04)

    if not text:
        return ActionResult(True, "DISPATCHED", "empty text")

    # 代码硬兜底：右键菜单弹出期间输入 1~2 个纯字母加速键（如 w / t）绝不走 Ctrl+V 粘贴，改发真实 VK 物理键！
    if len(text) <= 2 and text.isascii() and text.isalnum() and has_open_popup_menu():
        last_res = ActionResult(True, "DISPATCHED")
        for idx, ch in enumerate(text.lower()):
            last_res = hotkey([ch])
            if not last_res.ok:
                return last_res
            if idx < len(text) - 1:
                time.sleep(0.12)
        return last_res

    if prefer_clipboard:
        snapshot = _read_clipboard_snapshot()
        if _write_clipboard_text(text, mark_private=True):
            try:
                paste_keys = ["ctrl", "shift", "v"] if _is_foreground_terminal() else ["ctrl", "v"]
                res = hotkey(paste_keys)
                if not res.ok:
                    return res
                # 放宽到 250ms（长文本按每 5000 字 +100ms），兼容微信/Office/Electron 异步读剪贴板
                extra_ms = (len(text) // 5000) * 100
                time.sleep((paste_wait_ms + extra_ms) / 1000.0)
                return ActionResult(True, "DISPATCHED", f"clipboard_paste({ '+'.join(paste_keys) })")
            finally:
                if snapshot is not None and snapshot.has_plain_text and snapshot.text is not None:
                    _write_clipboard_text(snapshot.text, mark_private=False)

    # 降级：SendInput(KEYEVENTF_UNICODE) 直接注入 UTF-16，绕过中文 IME
    return send_unicode_text(text, char_delay_ms=8)
