"""Day 6-7 语义后置校验器（废除 200ms 帧差盲重试，局部帧差仅作辅助信号）。

核心设计（对齐 v2.1）：
1. 采集动作前后的语义状态快照（前台 HWND、前台标题、进程名、顶层可见窗口集合、焦点控件摘要）。
2. 判定三态：
   - DEFINITE_FAIL：仅在执行器明确未送达（SendInput=0、遮挡、UIPI 拦截）时返回；
   - CONFIRMED：语义层面出现明确状态变化（前台窗口切换、标题改变、新弹窗出现、焦点元素变化）；
   - UNKNOWN：动作已送达但语义无明显变化（附带 240x240 局部帧差作为给下一轮大模型的辅助提示，
     绝不直接触发重点击！）。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from dataclasses import dataclass, field
from typing import FrozenSet, List, Optional, Tuple

from PIL import Image

from app.execution.win32_input import ActionResult
from app.perception.capture import enum_visible_windows
from app.perception.settle import compute_local_patch_diff

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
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


@dataclass
class SemanticSnapshot:
    fg_hwnd: int = 0
    fg_title: str = ""
    fg_process: str = ""
    visible_hwnds: FrozenSet[int] = field(default_factory=frozenset)
    focus_summary: str = ""


@dataclass
class VerificationResult:
    status: str                  # "CONFIRMED" | "DEFINITE_FAIL" | "UNKNOWN"
    evidence: List[str] = field(default_factory=list)
    local_frame_diff: float = 0.0
    summary_for_model: str = ""


def _read_foreground_info() -> Tuple[int, str, str]:
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return 0, "", ""
    length = user32.GetWindowTextLengthW(hwnd)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc = ""
    if pid.value:
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if h:
            try:
                pbuf = ctypes.create_unicode_buffer(512)
                psize = wintypes.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(h, 0, pbuf, ctypes.byref(psize)):
                    proc = os.path.basename(pbuf.value)
            finally:
                kernel32.CloseHandle(h)
    return hwnd, title, proc


def capture_semantic_snapshot(focus_summary: str = "") -> SemanticSnapshot:
    hwnd, title, proc = _read_foreground_info()
    vis = frozenset(w.hwnd for w in enum_visible_windows())
    return SemanticSnapshot(
        fg_hwnd=hwnd,
        fg_title=title,
        fg_process=proc,
        visible_hwnds=vis,
        focus_summary=focus_summary,
    )


def verify_action(
    *,
    action_type: str,
    exec_result: ActionResult,
    before_snap: SemanticSnapshot,
    after_snap: SemanticSnapshot,
    before_image: Optional[Image.Image] = None,
    after_image: Optional[Image.Image] = None,
    origin_x: int = 0,
    origin_y: int = 0,
    target_pos: Optional[Tuple[int, int]] = None,
) -> VerificationResult:
    """结合执行结果、前后语义差异与局部帧差输出校验结果（绝不因帧差小而盲重试）。"""
    if not exec_result.ok:
        return VerificationResult(
            status="DEFINITE_FAIL",
            evidence=[f"exec_failed:{exec_result.status}:{exec_result.reason}"],
            summary_for_model=f"动作未成功送达（{exec_result.status}: {exec_result.reason}），请检查或调整方式。",
        )

    evidence: List[str] = []
    if after_snap.fg_hwnd != before_snap.fg_hwnd:
        evidence.append(f"fg_hwnd_changed:{before_snap.fg_hwnd}->{after_snap.fg_hwnd}")
    if after_snap.fg_title != before_snap.fg_title:
        evidence.append(f"fg_title_changed:'{before_snap.fg_title[:24]}'->'{after_snap.fg_title[:24]}'")

    new_wins = after_snap.visible_hwnds - before_snap.visible_hwnds
    if new_wins:
        evidence.append(f"new_popup_windows:{len(new_wins)}")

    if before_snap.focus_summary and after_snap.focus_summary and after_snap.focus_summary != before_snap.focus_summary:
        evidence.append("focus_element_changed")

    local_diff = 0.0
    if before_image is not None and after_image is not None and target_pos is not None:
        local_diff = compute_local_patch_diff(
            before_image,
            after_image,
            origin_x,
            origin_y,
            target_pos[0],
            target_pos[1],
            patch_size=240,
        )

    if evidence:
        return VerificationResult(
            status="CONFIRMED",
            evidence=evidence,
            local_frame_diff=round(local_diff, 5),
            summary_for_model=f"已确认界面状态变化（{', '.join(evidence)}，局部帧差={local_diff:.4f}）。",
        )

    # 局部帧差仅作辅助信号，归入 UNKNOWN 交给下一轮大模型看最新完整画面判定
    cue = (
        f"局部画面有像素变化（diff={local_diff:.4f}），"
        if local_diff >= 0.008
        else f"未检测到窗口/焦点或明显局部变化（diff={local_diff:.4f}），"
    )
    return VerificationResult(
        status="UNKNOWN",
        evidence=[f"local_diff={local_diff:.4f}"],
        local_frame_diff=round(local_diff, 5),
        summary_for_model=f"动作 {action_type} 已送达，但{cue}请根据最新画面自行判断是否生效（禁止对高危动作盲目重放）。",
    )
