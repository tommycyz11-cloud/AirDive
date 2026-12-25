"""Day 6-7 UI Settle 画面稳定防抖与局部帧差计算模块。

核心设计（对齐 v2.1）：
1. 动作执行完毕后，先硬等 250ms，再每 150ms 抓一帧缩略图对比帧差，直到连续 2 帧基本静止
   或达到 2.0s 上限，再放行给大模型，杜绝半加载/转圈动画导致误判。
2. 提供 240x240 局部区域帧差计算（仅作 Verifier 辅助信号，绝不直接触发重点击）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from PIL import Image, ImageChops

from app.perception.capture import CaptureFrame, ScreenCapturer, SensitiveHit


@dataclass
class SettleResult:
    settled: bool
    frame: Optional[CaptureFrame]
    sensitive_hits: list[SensitiveHit]
    polls: int
    last_diff: float
    elapsed_ms: float
    aborted: bool = False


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
    hard_wait_ms: int = 250,
    poll_interval_ms: int = 150,
    max_wait_ms: int = 2000,
    static_threshold: float = 0.004,
    required_static_frames: int = 2,
    check_sensitive: bool = True,
    should_abort: Optional[Callable[[], bool]] = None,
) -> SettleResult:
    """动作执行后等待界面动画/加载趋于稳定，返回最新清晰帧。"""
    t0 = time.perf_counter()

    # 1. 硬等 250ms（分段睡眠以便毫秒级响应急停/让权）
    _sleep_interruptible(hard_wait_ms / 1000.0, should_abort)
    if should_abort and should_abort():
        return SettleResult(False, None, [], 0, 1.0, (time.perf_counter() - t0) * 1000.0, aborted=True)

    prev_frame, hits = capturer.capture(check_sensitive=check_sensitive)
    if hits or prev_frame is None:
        return SettleResult(False, None, hits, 1, 1.0, (time.perf_counter() - t0) * 1000.0)

    polls = 1
    static_streak = 0
    last_diff = 1.0

    while (time.perf_counter() - t0) * 1000.0 < max_wait_ms:
        _sleep_interruptible(poll_interval_ms / 1000.0, should_abort)
        if should_abort and should_abort():
            return SettleResult(False, prev_frame, [], polls, last_diff, (time.perf_counter() - t0) * 1000.0, aborted=True)

        curr_frame, hits = capturer.capture(check_sensitive=check_sensitive)
        polls += 1
        if hits or curr_frame is None:
            return SettleResult(False, None, hits, polls, last_diff, (time.perf_counter() - t0) * 1000.0)

        last_diff = compute_image_diff(prev_frame.image, curr_frame.image)
        prev_frame = curr_frame
        if last_diff <= static_threshold:
            static_streak += 1
            if static_streak >= required_static_frames:
                return SettleResult(
                    settled=True,
                    frame=curr_frame,
                    sensitive_hits=[],
                    polls=polls,
                    last_diff=last_diff,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                )
        else:
            static_streak = 0

    return SettleResult(
        settled=False,
        frame=prev_frame,
        sensitive_hits=[],
        polls=polls,
        last_diff=last_diff,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
    )


def _sleep_interruptible(seconds: float, should_abort: Optional[Callable[[], bool]]) -> None:
    deadline = time.perf_counter() + max(0.0, seconds)
    while time.perf_counter() < deadline:
        if should_abort and should_abort():
            return
        time.sleep(min(0.03, max(0.0, deadline - time.perf_counter())))
