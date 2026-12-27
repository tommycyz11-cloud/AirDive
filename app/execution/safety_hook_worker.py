"""Day 1-2 独立纯钩子子进程 + 内核级 RegisterHotKey 双保险急停模块。

核心设计（对齐 v2.1 + 备忘 1 & 6）：
1. 本文件可直接作为极简独立子进程运行（不导入 PySide6/PIL/任何重库），只跑原生 Win32
   消息循环，钩子回调耗时 <1ms，彻底杜绝 Python GC 引发的 Windows 钩子超时静默卸载。
2. 自身注入过滤：优先比对 dwExtraInfo == SKYDIVE_EXTRA_MAGIC，再结合 LLMHF_INJECTED /
   LLKHF_INJECTED 判定真人硬件输入，免疫触控板驱动等杂讯误判。
3. 双保险急停：
   - 保险 1：低级键盘钩子监听 400ms 内双击 Esc；
   - 保险 2：在同一消息循环线程中调用内核级 RegisterHotKey（默认 Ctrl+Alt+Esc，
     被占用时自动回退 Ctrl+Alt+Shift+E，并把实际绑定结果通过 stdout JSON 上报主进程）。
4. 支持 600~800ms 手部离开宽限期（主进程通过 stdin 发 {"cmd":"grace","ms":700}）。
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import math
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

SKYDIVE_EXTRA_MAGIC = 0x534B5944

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

WM_MOUSEMOVE = 0x0200
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

VK_ESCAPE = 0x1B
VK_E = 0x45

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000

LLMHF_INJECTED = 0x00000001
LLKHF_INJECTED = 0x00000010

HOTKEY_ID_STOP = 1

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32
LRESULT = ctypes.c_int64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_int32


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


def _run_worker_main(yield_px: float = 6.0) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = LRESULT
    user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL
    user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    main_tid = int(kernel32.GetCurrentThreadId())

    state = {
        "armed": False,          # 仅在 Agent 运行时启用 6px 物理让权；急停始终生效
        "grace_until": 0.0,      # 手部离开宽限期截止时间戳
        "anchor_pt": None,
        "anchor_ts": 0.0,
        "last_esc_ts": 0.0,
    }

    def emit(event: str, **kwargs) -> None:
        payload = {"event": event, "ts": time.time(), **kwargs}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def stdin_reader() -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except Exception:
                continue
            action = cmd.get("cmd")
            if action == "arm":
                state["armed"] = True
                state["anchor_pt"] = None
                grace_ms = float(cmd.get("grace_ms", 0))
                if grace_ms > 0:
                    state["grace_until"] = time.perf_counter() + grace_ms / 1000.0
            elif action == "disarm":
                state["armed"] = False
                state["anchor_pt"] = None
            elif action == "grace":
                grace_ms = float(cmd.get("ms", 700))
                state["grace_until"] = time.perf_counter() + grace_ms / 1000.0
                state["anchor_pt"] = None
            elif action == "quit":
                user32.PostThreadMessageW(main_tid, WM_QUIT, 0, 0)
                break

    threading.Thread(target=stdin_reader, daemon=True).start()

    # 注册内核级 RegisterHotKey（备忘 6：在消息循环线程注册，冲突则回退备用热键）
    bound_hotkey = "Ctrl+Alt+Esc"
    if not user32.RegisterHotKey(None, HOTKEY_ID_STOP, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_ESCAPE):
        if user32.RegisterHotKey(
            None, HOTKEY_ID_STOP, MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_E
        ):
            bound_hotkey = "Ctrl+Alt+Shift+E"
        else:
            bound_hotkey = "NONE_CONFLICT"

    def mouse_proc(nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and wParam == WM_MOUSEMOVE and state["armed"]:
            info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            # 备忘 1：优先魔数识别自身事件，再结合 LLMHF_INJECTED 过滤非硬件注入
            if info.dwExtraInfo != SKYDIVE_EXTRA_MAGIC and not (info.flags & LLMHF_INJECTED):
                now = time.perf_counter()
                if now >= state["grace_until"]:
                    pt = (info.pt.x, info.pt.y)
                    if state["anchor_pt"] is None or (now - state["anchor_ts"]) > 0.25:
                        state["anchor_pt"] = pt
                        state["anchor_ts"] = now
                    else:
                        dx = pt[0] - state["anchor_pt"][0]
                        dy = pt[1] - state["anchor_pt"][1]
                        dist = math.hypot(dx, dy)
                        if dist > yield_px:
                            state["armed"] = False
                            state["anchor_pt"] = None
                            emit("YIELD_MOUSE", dist=round(dist, 1), pt=pt)
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    def kb_proc(nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            if info.dwExtraInfo != SKYDIVE_EXTRA_MAGIC and not (info.flags & LLKHF_INJECTED):
                now = time.perf_counter()
                if info.vkCode == VK_ESCAPE:
                    if (now - state["last_esc_ts"]) <= 0.45:
                        state["armed"] = False
                        state["last_esc_ts"] = 0.0
                        emit("EMERGENCY_STOP", source="double_esc")
                    else:
                        state["last_esc_ts"] = now
                elif state["armed"] and now >= state["grace_until"]:
                    state["armed"] = False
                    emit("YIELD_KEY", vk=int(info.vkCode))
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    c_mouse = HOOKPROC(mouse_proc)
    c_kb = HOOKPROC(kb_proc)

    h_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, c_mouse, None, 0)
    h_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, c_kb, None, 0)

    emit(
        "READY",
        mouse_hook=bool(h_mouse),
        kb_hook=bool(h_kb),
        hotkey=bound_hotkey,
    )

    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID_STOP:
                state["armed"] = False
                emit("EMERGENCY_STOP", source=f"hotkey:{bound_hotkey}")
    finally:
        if h_mouse:
            user32.UnhookWindowsHookEx(h_mouse)
        if h_kb:
            user32.UnhookWindowsHookEx(h_kb)
        user32.UnregisterHotKey(None, HOTKEY_ID_STOP)
    return 0


@dataclass
class SafetyStatus:
    ready: bool = False
    mouse_hook: bool = False
    kb_hook: bool = False
    hotkey: str = ""
    stopped: bool = False
    yielded: bool = False
    last_event: str = ""


class SafetyGuardClient:
    """主进程侧安全守卫客户端：管理独立纯钩子子进程，并在急停/退出时自动复位修饰键。"""

    def __init__(
        self,
        yield_px: float = 6.0,
        on_emergency_stop: Optional[Callable[[dict], None]] = None,
        on_yield: Optional[Callable[[dict], None]] = None,
    ) -> None:
        self.yield_px = yield_px
        self.on_emergency_stop = on_emergency_stop
        self.on_yield = on_yield
        self.status = SafetyStatus()
        self._proc: Optional[subprocess.Popen] = None
        self._ready_evt = threading.Event()
        atexit.register(self.stop)

    def start(self, timeout: float = 3.0) -> SafetyStatus:
        if self._proc is not None and self._proc.poll() is None:
            return self.status
        self._ready_evt.clear()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--safety-hook-worker", str(self.yield_px)]
        else:
            cmd = [sys.executable, __file__, "--worker", str(self.yield_px)]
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
        threading.Thread(target=self._read_loop, daemon=True).start()
        self._ready_evt.wait(timeout=timeout)
        return self.status

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            ev = msg.get("event", "")
            self.status.last_event = ev
            if ev == "READY":
                self.status.ready = True
                self.status.mouse_hook = bool(msg.get("mouse_hook"))
                self.status.kb_hook = bool(msg.get("kb_hook"))
                self.status.hotkey = str(msg.get("hotkey", ""))
                self._ready_evt.set()
            elif ev == "EMERGENCY_STOP":
                self.status.stopped = True
                self._safe_release_modifiers()
                if self.on_emergency_stop:
                    self.on_emergency_stop(msg)
            elif ev in ("YIELD_MOUSE", "YIELD_KEY"):
                self.status.yielded = True
                if self.on_yield:
                    self.on_yield(msg)

    @staticmethod
    def _safe_release_modifiers() -> None:
        try:
            from app.execution.win32_input import release_all_modifiers

            release_all_modifiers()
        except Exception:
            pass

    def _send_cmd(self, payload: dict) -> None:
        if self._proc and self._proc.stdin and self._proc.poll() is None:
            self._proc.stdin.write(json.dumps(payload) + "\n")
            self._proc.stdin.flush()

    def arm(self, grace_ms: int = 700) -> None:
        """进入执行态并给予 600~800ms 手部离开宽限期。"""
        self.status.yielded = False
        self.status.stopped = False
        self._send_cmd({"cmd": "arm", "grace_ms": grace_ms})

    def disarm(self) -> None:
        self._send_cmd({"cmd": "disarm"})

    def grant_grace_period(self, ms: int = 700) -> None:
        self._send_cmd({"cmd": "grace", "ms": ms})

    def stop(self) -> None:
        self._safe_release_modifiers()
        if self._proc is not None:
            try:
                self._send_cmd({"cmd": "quit"})
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--worker":
        px = float(sys.argv[2]) if len(sys.argv) >= 3 else 6.0
        raise SystemExit(_run_worker_main(yield_px=px))
