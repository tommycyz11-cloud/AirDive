"""Day 6-7 / v3.5 Phase 2 双层校验器（ActionVerifier 动作生效证据 + GoalVerifier 可信事实更新）。

核心原则（吸收 5 轮交叉评审核心修正）：
  画面变化 != 点击正确；点击正确 != 任务完成！
1. ActionVerifier (`verify_action`) 只提供客观的动作生效证据：
   - DEFINITE_FAIL：执行器明确未送达（SendInput=0、遮挡、UIPI 拦截）；
   - CONFIRMED：OS 语义确认（窗口切换、标题改变、窗口几何位移 `fg_rect_changed>=8px`、新弹窗、焦点变化），
     或**静态界面**下的自绘控件剧变（`!is_dynamic_screen` 且 `local_diff>=0.12`，如 QQ 自绘弹窗）；
   - UNKNOWN：动作已送达但无 OS 语义变化（若检测到 `is_dynamic_screen=True` 如视频播放中，明确提醒模型勿把背景视频帧差当点击结果，并核对是否已达成播放目标！）。
2. GoalVerifier (`update_verified_task_state`) 仅把客观 OS/窗口/文件夹/动态基线实证写入 `TaskState.verified_facts`，
   绝不因单次像素帧差或普通 click 就固化“里程碑已完成”。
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
from app.perception.settle import compute_image_diff, compute_local_patch_diff


def _compute_region_diff_and_changed_px(
    img_before: Image.Image,
    img_after: Image.Image,
    origin_x: int,
    origin_y: int,
    rect_ltrb: Tuple[int, int, int, int],
    *,
    max_edge: int = 480,
    pixel_delta_thresh: int = 18,
) -> Tuple[float, int]:
    """快速计算指定虚拟桌面矩形内的平均亮度差与显著变化像素数（<3ms，用于检测色板切换/工具高亮/极细落墨）。"""
    w = min(img_before.width, img_after.width)
    h = min(img_before.height, img_after.height)
    l = max(0, rect_ltrb[0] - origin_x)
    t = max(0, rect_ltrb[1] - origin_y)
    r = min(w, rect_ltrb[2] - origin_x)
    b = min(h, rect_ltrb[3] - origin_y)
    if r - l < 8 or b - t < 8:
        return 0.0, 0
    ca = img_before.crop((l, t, r, b)).convert("L")
    cb = img_after.crop((l, t, r, b)).convert("L")
    cw, ch = ca.size
    if max(cw, ch) > max_edge:
        scale = max_edge / float(max(cw, ch))
        nsz = (max(8, int(cw * scale)), max(8, int(ch * scale)))
        ca = ca.resize(nsz, Image.Resampling.BILINEAR)
        cb = cb.resize(nsz, Image.Resampling.BILINEAR)
    from PIL import ImageChops

    diff = ImageChops.difference(ca, cb)
    hist = diff.histogram()
    total = max(1, ca.size[0] * ca.size[1])
    mean_diff = sum(v * c for v, c in enumerate(hist)) / (255.0 * total)
    changed_px = sum(hist[pixel_delta_thresh:])
    return mean_diff, changed_px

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
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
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
    fg_rect: Tuple[int, int, int, int] = (0, 0, 0, 0)
    visible_hwnds: FrozenSet[int] = field(default_factory=frozenset)
    focus_summary: str = ""


@dataclass
class VerificationResult:
    status: str                  # "CONFIRMED" | "DEFINITE_FAIL" | "UNKNOWN"
    evidence: List[str] = field(default_factory=list)
    local_frame_diff: float = 0.0
    summary_for_model: str = ""


def _read_foreground_info() -> Tuple[int, str, str, Tuple[int, int, int, int]]:
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return 0, "", "", (0, 0, 0, 0)
    length = user32.GetWindowTextLengthW(hwnd)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
    rect_t = (0, 0, 0, 0)
    rc = wintypes.RECT()
    if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
        rect_t = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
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
    return hwnd, title, proc, rect_t


def capture_semantic_snapshot(focus_summary: str = "") -> SemanticSnapshot:
    hwnd, title, proc, rect_t = _read_foreground_info()
    # 包含无标题可见顶层窗（如 PPT OfficePLUS / WinForms 弹窗）并始终纳入 fg_hwnd，杜绝遮挡白名单漏判！
    vis_set = {w.hwnd for w in enum_visible_windows(include_untitled=True)}
    if hwnd:
        vis_set.add(hwnd)
    return SemanticSnapshot(
        fg_hwnd=hwnd,
        fg_title=title,
        fg_process=proc,
        fg_rect=rect_t,
        visible_hwnds=frozenset(vis_set),
        focus_summary=focus_summary,
    )


def _rect_max_delta(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> int:
    if a == (0, 0, 0, 0) or b == (0, 0, 0, 0):
        return 0
    if (a[2] - a[0]) <= 0 or (b[2] - b[0]) <= 0:
        return 0
    return max(abs(x - y) for x, y in zip(a, b))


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
    stroke_bbox_virtual: Optional[Tuple[int, int, int, int]] = None,
    stroke_count: int = 0,
    baseline_motion_ratio: float = 0.0,
    post_settle_diff: float = 0.0,
    is_dynamic_screen: bool = False,
    media_toggle_mode: str = "",
) -> VerificationResult:
    """Layer 1 ActionVerifier：结合执行结果、OS 语义差异、窗口几何位移、媒体静帧探针与动态基线输出动作生效校验。"""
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

    # v3.5 窗口几何位移/缩放证据（彻底解决 [02] 拖 Chrome 标题栏 5 次真实位移却全判 UNKNOWN）
    if after_snap.fg_hwnd == before_snap.fg_hwnd and _rect_max_delta(before_snap.fg_rect, after_snap.fg_rect) >= 8:
        evidence.append(f"fg_rect_changed:{before_snap.fg_rect}->{after_snap.fg_rect}")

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

    # 媒体播/停开关（Toggle）专属物理静帧校验：根治“空格已暂停却判 UNKNOWN -> 再点一次恢复播放”的经典双点 Bug！
    if media_toggle_mode in ("pause", "play") and after_snap.fg_hwnd == before_snap.fg_hwnd:
        win_diff_m, win_px_m = (0.0, 0)
        if before_image is not None and after_image is not None:
            w_rect_m = after_snap.fg_rect
            if not (w_rect_m[2] - w_rect_m[0] >= 120 and w_rect_m[3] - w_rect_m[1] >= 80):
                w_rect_m = (origin_x, origin_y, origin_x + before_image.width, origin_y + before_image.height)
            win_diff_m, win_px_m = _compute_region_diff_and_changed_px(
                before_image, after_image, origin_x, origin_y, w_rect_m, max_edge=480, pixel_delta_thresh=18
            )
        eff_diff_m = round(max(local_diff, win_diff_m), 5)
        is_moving_now = bool(is_dynamic_screen) or (baseline_motion_ratio >= 0.0035)
        if media_toggle_mode == "pause":
            if not is_moving_now:
                return VerificationResult(
                    status="CONFIRMED",
                    evidence=[
                        f"media_paused_frozen:post_motion={baseline_motion_ratio:.5f}",
                        f"post_settle_diff={post_settle_diff:.5f}",
                        f"win_px={win_px_m}",
                    ],
                    local_frame_diff=eff_diff_m,
                    summary_for_model=(
                        f"【客观物理实证：视频内容区已完全静止冻结（post_motion={baseline_motion_ratio:.4f}），暂停已成功生效！】"
                        "请直接返回 done 结束任务，严禁再按空格键或再次点击视频画面，否则会把刚暂停的视频重新恢复播放！"
                    ),
                )
            return VerificationResult(
                status="UNKNOWN",
                evidence=[
                    f"media_still_playing:post_motion={baseline_motion_ratio:.5f}",
                    f"post_settle_diff={post_settle_diff:.5f}",
                ],
                local_frame_diff=eff_diff_m,
                summary_for_model=(
                    f"【客观物理实证：视频内容区仍在持续动态播放（post_motion={baseline_motion_ratio:.4f}），上一步未能暂停视频！】"
                    "请点击视频画面中央或左下角暂停图标（||）来暂停，不要提前报 done。"
                ),
            )
        if media_toggle_mode == "play":
            if is_moving_now:
                return VerificationResult(
                    status="CONFIRMED",
                    evidence=[f"media_playing_active:post_motion={baseline_motion_ratio:.5f}"],
                    local_frame_diff=eff_diff_m,
                    summary_for_model=(
                        f"【客观物理实证：视频内容区已恢复持续动态播放（post_motion={baseline_motion_ratio:.4f}）！】"
                        "请直接返回 done 结束任务，严禁再次按空格或点击视频画面以免误暂停！"
                    ),
                )
            return VerificationResult(
                status="UNKNOWN",
                evidence=[f"media_still_frozen:post_motion={baseline_motion_ratio:.5f}"],
                local_frame_diff=eff_diff_m,
                summary_for_model=(
                    f"【客观物理实证：视频内容区仍处于静止暂停态（post_motion={baseline_motion_ratio:.4f}），尚未恢复播放！】"
                    "请点击视频画面中央或左下角播放按钮（▶）。"
                ),
            )

    if evidence:
        return VerificationResult(
            status="CONFIRMED",
            evidence=evidence,
            local_frame_diff=round(local_diff, 5),
            summary_for_model=f"已确认界面状态变化（{', '.join(evidence)}，局部帧差={local_diff:.4f}）。",
        )

    # 动态画面基线保护：若内容区本身就在持续自动变化（如 B 站视频正在播放），绝不把背景视频帧差当点击生效！
    if is_dynamic_screen or baseline_motion_ratio >= 0.012:
        return VerificationResult(
            status="UNKNOWN",
            evidence=[f"dynamic_screen_active:motion={baseline_motion_ratio:.4f}", f"local_diff={local_diff:.4f}"],
            local_frame_diff=round(local_diff, 5),
            summary_for_model=(
                f"【动态画面信号】前台内容区本身正持续自动变化（motion={baseline_motion_ratio:.3f}，疑似视频已在播放或动画运行中）。"
                "请核对进度条时间与画面是否已达成目标，切勿把正在播放的视频误判为暂停而反复点击！"
            ),
        )

    # v3.8 / v3.16 绘画画布落墨确认：单笔点睛放宽到 6px，多笔画大图形要求真实落墨（避免「选择」工具拖出虚线框 11px 被误判已落墨！）
    proc_low = (after_snap.fg_process or before_snap.fg_process or "").lower()
    is_canvas_draw = action_type == "draw_strokes" or (
        action_type == "drag" and any(k in proc_low for k in ("mspaint", "photoshop", "krita", "sai", "gimp", "sketch"))
    )
    if is_canvas_draw and before_image is not None and after_image is not None:
        canvas_diff = compute_image_diff(before_image, after_image)
        bbox_diff, bbox_px = (0.0, 0)
        if stroke_bbox_virtual is not None:
            sl, st, sr, sb = stroke_bbox_virtual
            pad_rect = (sl - 24, st - 24, sr + 24, sb + 24)
            bbox_diff, bbox_px = _compute_region_diff_and_changed_px(
                before_image, after_image, origin_x, origin_y, pad_rect, max_edge=640, pixel_delta_thresh=14
            )
        min_bbox_px = 40 if stroke_count >= 2 else 6
        if canvas_diff >= 0.00020 or local_diff >= 0.002 or bbox_diff >= 0.0015 or bbox_px >= min_bbox_px:
            eff_diff = max(local_diff, canvas_diff, bbox_diff)
            return VerificationResult(
                status="CONFIRMED",
                evidence=[f"canvas_ink_drawn:diff={canvas_diff:.5f}:bbox_px={bbox_px}"],
                local_frame_diff=round(eff_diff, 5),
                summary_for_model=(
                    f"笔画已在画布成功落墨（画布变化={canvas_diff:.4f}，落笔区变化像素={bbox_px}）。"
                    "请仔细审视当前画面整体构图与完成度，继续绘制下一层结构/细节或按需收尾交卷。"
                ),
            )
        if action_type == "draw_strokes":
            return VerificationResult(
                status="UNKNOWN",
                evidence=[f"canvas_no_ink:diff={canvas_diff:.5f}:bbox_px={bbox_px}"],
                local_frame_diff=round(max(local_diff, canvas_diff, bbox_diff), 5),
                summary_for_model=(
                    f"【画布未检测到有效落墨（diff={canvas_diff:.5f}, bbox_px={bbox_px}）】"
                    "当前工具极可能误停留在「选择 / 橡皮擦」（例如 Ctrl+A 后按 Delete 会停留在选择框）或颜色为白色！"
                    "请先点击顶部工具栏「画笔」或「铅笔」并确认颜色1为深色，再重新绘制！"
                ),
            )

    # 静态界面下的自绘控件剧变或远端指示器翻转（如点击红/蓝色块触发远端「颜色1」圆圈变色、工具栏按钮切换高亮）：
    if action_type in ("click", "double_click", "right_click") and local_diff >= 0.12:
        return VerificationResult(
            status="CONFIRMED",
            evidence=[f"self_drawn_ui_changed:local_diff={local_diff:.4f}"],
            local_frame_diff=round(local_diff, 5),
            summary_for_model=(
                f"已确认点击在自绘界面触发显著局部变化（local_diff={local_diff:.4f}；"
                "注意：仅表示点击有视觉反馈，请观察最新完整画面确认是否进入预期状态）。"
            ),
        )

    if action_type in ("click", "double_click", "right_click", "hotkey") and before_image is not None and after_image is not None:
        win_rect = after_snap.fg_rect
        if not (win_rect[2] - win_rect[0] >= 120 and win_rect[3] - win_rect[1] >= 80):
            win_rect = (origin_x, origin_y, origin_x + before_image.width, origin_y + before_image.height)
        win_diff, win_px = _compute_region_diff_and_changed_px(
            before_image, after_image, origin_x, origin_y, win_rect, max_edge=480, pixel_delta_thresh=18
        )
        # 静态窗口内至少 40 个缩放像素且平均亮度差 >= 0.00008（过滤掉 22px 悬停阴影噪声，稳准捕获色板/工具栏/快捷键真实生效！）
        if win_px >= 40 and win_diff >= 0.00008:
            if action_type == "hotkey":
                return VerificationResult(
                    status="CONFIRMED",
                    evidence=[f"hotkey_ui_changed:win_px={win_px}:win_diff={win_diff:.5f}"],
                    local_frame_diff=round(max(local_diff, win_diff), 5),
                    summary_for_model=(
                        f"已确认快捷键在当前窗口触发真实画面变化（变化像素={win_px}）。"
                        "请结合最新截图直接执行下一步或完成，无需重复按同一快捷键！"
                    ),
                )
            return VerificationResult(
                status="CONFIRMED",
                evidence=[f"ui_state_changed:win_px={win_px}:win_diff={win_diff:.5f}"],
                local_frame_diff=round(max(local_diff, win_diff), 5),
                summary_for_model=(
                    f"已确认窗口内控件状态发生变化（如色板/工具高亮/选项已切换，变化像素={win_px}）。"
                    "请结合最新截图直接执行下一步，无需重复点击！"
                ),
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


def _extract_explorer_folder_name(title: str) -> str:
    t = (title or "").strip()
    for suffix in (" - 文件资源管理器", " - File Explorer"):
        if t.endswith(suffix):
            return t[: -len(suffix)].strip()
    return ""


def update_verified_task_state(
    task_state,
    *,
    action_type: str,
    before_snap: SemanticSnapshot,
    after_snap: SemanticSnapshot,
    ver: VerificationResult,
    is_dynamic_screen: bool = False,
    center_motion_ratio: float = 0.0,
) -> None:
    """Layer 2 GoalVerifier：仅把确定性 OS 观测实证写入 TaskState.verified_facts（绝不轻信单帧像素差）。"""
    task_state.set_dynamic_motion(is_dynamic_screen, center_motion_ratio)
    if is_dynamic_screen:
        task_state.add_verified_fact(
            f"检测到前景窗口中心内容正持续自动变化(motion={center_motion_ratio:.3f}，疑似视频正在播放)"
        )

    if ver.status == "DEFINITE_FAIL":
        return

    # 1. 前台窗口发生真实 OS 切换（过滤空白壳窗口）
    if after_snap.fg_hwnd != before_snap.fg_hwnd and after_snap.fg_title.strip():
        af_title = after_snap.fg_title.strip()
        if af_title.lower() not in ("program manager", "skydivedesktopfloatingbar"):
            task_state.add_verified_fact(f"前台已切换至 [{after_snap.fg_process}]「{af_title[:32]}」")
            folder = _extract_explorer_folder_name(af_title)
            if folder:
                task_state.record_opened_folder(folder)

    # 2. 同窗标题变化（如记事本保存成 111.html - Notepad、浏览器打开目标网页标题）
    elif after_snap.fg_title != before_snap.fg_title and after_snap.fg_title.strip():
        task_state.add_verified_fact(f"当前窗口标题变为「{after_snap.fg_title.strip()[:36]}」")

    # 3. 窗口几何位置/尺寸真实变化
    if any(ev.startswith("fg_rect_changed:") for ev in ver.evidence):
        l, t, r, b = after_snap.fg_rect
        task_state.add_verified_fact(f"窗口几何已调整至 rect=({l}..{r},{t}..{b})")
