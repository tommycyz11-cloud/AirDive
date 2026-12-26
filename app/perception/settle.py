"""Day 6-7 UI Settle 画面稳定防抖与局部帧差计算模块。

核心设计（对齐 v2.1）：
1. 动作执行完毕后，先硬等 250ms，再每 150ms 抓一帧缩略图对比帧差，直到连续 2 帧基本静止
   或达到 2.0s 上限，再放行给大模型，杜绝半加载/转圈动画导致误判。
2. 提供 240x240 局部区域帧差计算（仅作 Verifier 辅助信号，绝不直接触发重点击）。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from PIL import Image, ImageChops

from app.perception.capture import CaptureFrame, ScreenCapturer, SensitiveHit

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int

_LOADING_TITLE_MARKERS = (
    "untitled - google chrome",
    "untitled - microsoft edge",
    "loading...",
    "正在加载",
    "about:blank",
)


def is_foreground_page_loading() -> bool:
    """毫秒级检测前台浏览器是否正处于新标签页/空白页加载中（防急躁把白屏送给大模型导致慌乱重点击）。"""
    hwnd = int(_user32.GetForegroundWindow() or 0)
    if not hwnd:
        return False
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(hwnd, buf, 256)
    title = buf.value.strip().lower()
    if not title:
        return False
    return any(m in title for m in _LOADING_TITLE_MARKERS)


@dataclass
class SettleResult:
    settled: bool
    frame: Optional[CaptureFrame]
    sensitive_hits: list[SensitiveHit]
    polls: int
    last_diff: float
    elapsed_ms: float
    aborted: bool = False
    center_motion_ratio: float = 0.0
    is_dynamic_screen: bool = False


def compute_image_diff(
    img_a: Image.Image,
    img_b: Image.Image,
    thumb_size: Tuple[int, int] = (160, 100),
) -> float:
    """计算两张图在缩略图尺度下的归一化像素平均差异 [0.0, 1.0]。"""
    a = img_a.convert("L").resize(thumb_size, Image.Resampling.BILINEAR)
    b = img_b.convert("L").resize(thumb_size, Image.Resampling.BILINEAR)
    diff = ImageChops.difference(a, b)
    hist = diff.histogram()
    total_pixels = thumb_size[0] * thumb_size[1]
    weighted_sum = sum(val * count for val, count in enumerate(hist))
    return weighted_sum / (255.0 * max(1, total_pixels))


def compute_center_content_diff(
    img_a: Image.Image,
    img_b: Image.Image,
    origin_x: int = 0,
    origin_y: int = 0,
    fg_rect: Optional[Tuple[int, int, int, int]] = None,
) -> float:
    """零额外延迟计算前景窗口中心 60% 内容区像素变化率（避开顶栏/滚动条/闪烁光标，用于识别播放中视频或加载动画）。"""
    w = min(img_a.width, img_b.width)
    h = min(img_a.height, img_b.height)
    if w < 40 or h < 40:
        return 0.0
    if fg_rect is not None and (fg_rect[2] - fg_rect[0]) >= 160 and (fg_rect[3] - fg_rect[1]) >= 120:
        rl = max(0, fg_rect[0] - origin_x)
        rt = max(0, fg_rect[1] - origin_y)
        rr = min(w, fg_rect[2] - origin_x)
        rb = min(h, fg_rect[3] - origin_y)
    else:
        rl, rt, rr, rb = 0, 0, w, h
    rw, rh = rr - rl, rb - rt
    if rw < 60 or rh < 60:
        return 0.0
    # 取中心 60% 内容区域（上下左右各缩 20%），避开标签栏、滚动条和任务栏时间
    cl = rl + int(rw * 0.20)
    ct = rt + int(rh * 0.20)
    cr = rr - int(rw * 0.20)
    cb = rb - int(rh * 0.20)
    if cr - cl < 24 or cb - ct < 24:
        return 0.0
    ca = img_a.crop((cl, ct, cr, cb)).convert("L").resize((96, 64), Image.Resampling.BILINEAR)
    cb_img = img_b.crop((cl, ct, cr, cb)).convert("L").resize((96, 64), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(ca, cb_img)
    hist = diff.histogram()
    total = 96 * 64
    return sum(v * c for v, c in enumerate(hist)) / (255.0 * total)


def compute_local_patch_diff(
    img_before: Image.Image,
    img_after: Image.Image,
    origin_x: int,
    origin_y: int,
    target_vx: int,
    target_vy: int,
    patch_size: int = 240,
) -> float:
    """计算点击落点周围 240x240 局部区域的像素变化率（仅作 Verifier 辅助信号）。"""
    lx = target_vx - origin_x
    ly = target_vy - origin_y
    half = patch_size // 2
    left = max(0, lx - half)
    top = max(0, ly - half)
    right = min(img_before.width, img_after.width, lx + half)
    bottom = min(img_before.height, img_after.height, ly + half)
    if right - left < 8 or bottom - top < 8:
        return 0.0
    crop_a = img_before.crop((left, top, right, bottom)).convert("L")
    crop_b = img_after.crop((left, top, right, bottom)).convert("L")
    diff = ImageChops.difference(crop_a, crop_b)
    hist = diff.histogram()
    total = (right - left) * (bottom - top)
    return sum(v * c for v, c in enumerate(hist)) / (255.0 * max(1, total))


def wait_for_ui_settle(
    capturer: ScreenCapturer,
    hard_wait_ms: int = 120,
    poll_interval_ms: int = 100,
    max_wait_ms: int = 1200,
    static_threshold: float = 0.005,
    required_static_frames: int = 1,
    check_sensitive: bool = True,
    wait_for_page_load: bool = False,
    page_load_max_ms: int = 2000,
    wait_for_window_event: bool = False,
    before_fg_hwnd: int = 0,
    before_visible_count: int = 0,
    event_max_wait_ms: int = 900,
    fg_rect: Optional[Tuple[int, int, int, int]] = None,
    should_abort: Optional[Callable[[], bool]] = None,
) -> SettleResult:
    """动作执行后等待界面动画、慢弹窗事件与网页空白加载趋于就绪，返回最新清晰帧。"""
    t0 = time.perf_counter()

    # 1. 事件驱动弹窗等待（如 Ctrl+Shift+S 另存为 / Win+R / 菜单项点击）：
    #    每 70ms 检测前台句柄或可见窗口数变化；变化后额外给 110ms 首屏绘制再进静帧校验，避免拍到半白空框！
    if wait_for_window_event and (before_fg_hwnd or before_visible_count > 0):
        from app.perception.capture import enum_visible_windows

        ev_deadline = t0 + (max(hard_wait_ms, event_max_wait_ms) / 1000.0)
        _sleep_interruptible(min(0.09, hard_wait_ms / 1000.0), should_abort)
        event_hit = False
        while time.perf_counter() < ev_deadline:
            if should_abort and should_abort():
                return SettleResult(False, None, [], 0, 1.0, (time.perf_counter() - t0) * 1000.0, aborted=True)
            cur_fg = int(_user32.GetForegroundWindow() or 0)
            if before_fg_hwnd and cur_fg and cur_fg != before_fg_hwnd:
                event_hit = True
                break
            if before_visible_count > 0:
                try:
                    if len(enum_visible_windows()) > before_visible_count:
                        event_hit = True
                        break
                except Exception:
                    pass
            _sleep_interruptible(0.07, should_abort)
        if event_hit:
            # 窗口句柄刚变化时给 Windows/COMDLG32 110ms 完成首帧绘制
            _sleep_interruptible(0.11, should_abort)
    else:
        # 常规硬等（分段睡眠以便毫秒级响应急停/让权）
        _sleep_interruptible(hard_wait_ms / 1000.0, should_abort)
    if should_abort and should_abort():
        return SettleResult(False, None, [], 0, 1.0, (time.perf_counter() - t0) * 1000.0, aborted=True)

    # 1.5 代码级网页加载门控：若浏览器正卡在 Untitled / Loading / about:blank 白屏，耐心等到页面标题就绪！
    if wait_for_page_load and is_foreground_page_loading():
        load_deadline = t0 + (max(hard_wait_ms, page_load_max_ms) / 1000.0)
        while time.perf_counter() < load_deadline:
            if should_abort and should_abort():
                return SettleResult(False, None, [], 0, 1.0, (time.perf_counter() - t0) * 1000.0, aborted=True)
            if not is_foreground_page_loading():
                # 标题刚就绪，给首屏绘制留 180ms 稳定时间
                _sleep_interruptible(0.18, should_abort)
                break
            _sleep_interruptible(0.12, should_abort)

    # 轮询中间帧跳过重复 EnumWindows 扫描，仅在返回最终帧前做一次敏感门禁，提速显著
    prev_frame, _ = capturer.capture(check_sensitive=False)
    if prev_frame is None:
        return SettleResult(False, None, [], 1, 1.0, (time.perf_counter() - t0) * 1000.0)

    polls = 1
    static_streak = 0
    dynamic_streak = 0
    last_diff = 1.0
    last_center_diff = 0.0
    settled = False

    effective_max_ms = max(max_wait_ms, (time.perf_counter() - t0) * 1000.0 + poll_interval_ms * 2)
    while (time.perf_counter() - t0) * 1000.0 < effective_max_ms:
        _sleep_interruptible(poll_interval_ms / 1000.0, should_abort)
        if should_abort and should_abort():
            return SettleResult(False, prev_frame, [], polls, last_diff, (time.perf_counter() - t0) * 1000.0, aborted=True)

        curr_frame, _ = capturer.capture(check_sensitive=False)
        polls += 1
        if curr_frame is None:
            break

        last_diff = compute_image_diff(prev_frame.image, curr_frame.image)
        last_center_diff = compute_center_content_diff(
            prev_frame.image,
            curr_frame.image,
            prev_frame.origin_x,
            prev_frame.origin_y,
            fg_rect=fg_rect,
        )
        prev_frame = curr_frame
        if last_center_diff >= 0.012:
            dynamic_streak += 1
        else:
            dynamic_streak = 0
        if last_diff <= static_threshold:
            static_streak += 1
            if static_streak >= required_static_frames:
                settled = True
                break
        else:
            static_streak = 0

    is_dynamic = (not settled) and (dynamic_streak >= 2) and (last_center_diff >= 0.012)

    hits: list[SensitiveHit] = []
    if check_sensitive and prev_frame is not None:
        from app.perception.capture import check_sensitive_windows

        region = (
            prev_frame.origin_x,
            prev_frame.origin_y,
            prev_frame.origin_x + prev_frame.width,
            prev_frame.origin_y + prev_frame.height,
        )
        hits = check_sensitive_windows(region=region)
        if hits:
            return SettleResult(False, None, hits, polls, last_diff, (time.perf_counter() - t0) * 1000.0)

    return SettleResult(
        settled=settled,
        frame=prev_frame,
        sensitive_hits=hits,
        polls=polls,
        last_diff=last_diff,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        center_motion_ratio=round(last_center_diff, 5),
        is_dynamic_screen=is_dynamic,
    )


def _sleep_interruptible(seconds: float, should_abort: Optional[Callable[[], bool]]) -> None:
    deadline = time.perf_counter() + max(0.0, seconds)
    while time.perf_counter() < deadline:
        if should_abort and should_abort():
            return
        time.sleep(min(0.03, max(0.0, deadline - time.perf_counter())))
