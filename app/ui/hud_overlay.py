"""Day 4-5 多屏高分屏透明穿透 HUD 覆盖层 + WDA_EXCLUDEFROMCAPTURE 防自拍模块。

核心工程铁律：
1. 所有 HUD 窗口必须在 show() 之后（以及 showEvent / nativeEvent 检测到 HWND 变化时）
   调用 SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE=0x00000011) 与 Win32 穿透扩展样式，
   防止 PySide6 重建原生句柄导致样式丢失或被截屏引擎“拍到自己”。
2. 多屏异构 DPI（100%/125%/150%/负坐标副屏）：
   每个物理显示器对应一个独立全屏透明窗口，严格按照 app/core/dpi.py 提供的虚拟桌面
   物理像素坐标映射到各自 QScreen 的逻辑坐标系，彻底杜绝跨屏偏移。
3. PoC 轻量化视觉：仅绘制 3px 柔和发光边框、目标高亮圆角框 + 自动翻转意图标签、
   仅指引模式白色方向箭头、底部单行半透明字幕条，不做高开销光标拖尾/水波纹动画。
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import math
import sys
import time
from typing import Deque, Dict, List, Optional, Tuple

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
    QScreen,
)
from PySide6.QtWidgets import QWidget

from app.core.dpi import MonitorInfo, enum_monitors
from app.ui.icons import paint_svg_icon, strip_ui_emoji

# ── Win32 常量与 64 位安全签名 ─────────────────────────────────────────────

WDA_EXCLUDEFROMCAPTURE = 0x00000011

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

LONG_PTR = ctypes.c_ssize_t

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wintypes.BOOL

    if hasattr(_user32, "GetWindowLongPtrW"):
        _get_window_long_ptr = _user32.GetWindowLongPtrW
        _set_window_long_ptr = _user32.SetWindowLongPtrW
    else:
        _get_window_long_ptr = _user32.GetWindowLongW
        _set_window_long_ptr = _user32.SetWindowLongW

    _get_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int]
    _get_window_long_ptr.restype = LONG_PTR

    _set_window_long_ptr.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
    _set_window_long_ptr.restype = LONG_PTR

    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
else:
    _user32 = None
    _get_window_long_ptr = None
    _set_window_long_ptr = None


def apply_capture_exclusion(hwnd: int) -> bool:
    """设置 WDA_EXCLUDEFROMCAPTURE，使窗口在 DXGI/BitBlt 截屏中完全隐身。"""
    if not hwnd or _user32 is None:
        return False
    return bool(_user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE))


def apply_click_through_styles(hwnd: int) -> bool:
    """为 HUD 窗口设置全穿透、置顶、不抢焦点、不占任务栏的 Win32 扩展样式。"""
    if not hwnd or _user32 is None:
        return False
    h = wintypes.HWND(hwnd)
    ex_style = int(_get_window_long_ptr(h, GWL_EXSTYLE))
    target_bits = (
        WS_EX_LAYERED
        | WS_EX_TRANSPARENT
        | WS_EX_TOPMOST
        | WS_EX_NOACTIVATE
        | WS_EX_TOOLWINDOW
    )
    new_style = ex_style | target_bits
    if new_style != ex_style:
        _set_window_long_ptr(h, GWL_EXSTYLE, new_style)
    return bool(
        _user32.SetWindowPos(
            h,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    )


def apply_topmost_tool_styles(hwnd: int) -> bool:
    """为可交互浮窗（胶囊条/确认弹窗）设置置顶 + 工具窗样式（保持可点击）。"""
    if not hwnd or _user32 is None:
        return False
    h = wintypes.HWND(hwnd)
    ex_style = int(_get_window_long_ptr(h, GWL_EXSTYLE))
    new_style = ex_style | WS_EX_TOPMOST | WS_EX_TOOLWINDOW
    if new_style != ex_style:
        _set_window_long_ptr(h, GWL_EXSTYLE, new_style)
    return bool(
        _user32.SetWindowPos(
            h,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    )


# ── 全屏边界环境光晕色板（无任务=啥都没有；执行任务=柔和浅蓝光晕；急停=红色光晕） ──

HUD_STATE_COLORS: Dict[str, Optional[QColor]] = {
    "idle": None,
    "listening": None,
    "speaking": None,
    "paused": None,
    "thinking": QColor(115, 195, 255),   # 执行任务：柔和浅蓝光晕
    "acting": QColor(115, 195, 255),     # 执行任务：柔和浅蓝光晕
    "confirm": QColor(115, 195, 255),    # 执行任务确认：柔和浅蓝光晕
    "stopped": QColor(239, 68, 68),      # 急停：红色光晕
}


def _match_screen_for_monitor(monitor: MonitorInfo, screens: List[QScreen]) -> Optional[QScreen]:
    """将 Win32 MonitorInfo 精准匹配到对应的 Qt QScreen（支持异构 DPI 与负坐标副屏）。"""
    if not screens:
        return None
    dev_lower = monitor.device.lower()
    for scr in screens:
        if scr.name().lower() == dev_lower:
            return scr
    if monitor.is_primary:
        primary = QGuiApplication.primaryScreen()
        if primary is not None:
            return primary
    # 回退：按物理像素近似匹配
    best_scr = screens[0]
    best_err = float("inf")
    for scr in screens:
        g = scr.geometry()
        dpr = max(0.5, float(scr.devicePixelRatio()))
        est_w = g.width() * dpr
        est_h = g.height() * dpr
        err = abs(est_w - monitor.width) + abs(est_h - monitor.height)
        if err < best_err:
            best_err = err
            best_scr = scr
    return best_scr


def virtual_rect_to_screen_local(
    monitor: MonitorInfo,
    screen_geom: QRect,
    rect_virtual: Tuple[int, int, int, int],
) -> QRectF:
    """将虚拟桌面物理像素矩形 (x, y, w, h) 转换为指定屏幕 HUD 窗口的局部 Qt 逻辑坐标。"""
    vx, vy, vw, vh = rect_virtual
    scale_x = monitor.width / max(1, screen_geom.width())
    scale_y = monitor.height / max(1, screen_geom.height())
    lx = (vx - monitor.left) / scale_x
    ly = (vy - monitor.top) / scale_y
    lw = vw / scale_x
    lh = vh / scale_y
    return QRectF(lx, ly, lw, lh)


def virtual_rect_to_qt_global(
    rect_virtual: Tuple[int, int, int, int],
    monitors: Optional[List[MonitorInfo]] = None,
) -> Tuple[QRect, Optional[QScreen]]:
    """将虚拟桌面物理像素矩形转换为 Qt 全局逻辑坐标及所属 QScreen（供 ConfirmPopup 定位用）。"""
    vx, vy, vw, vh = rect_virtual
    cx = vx + vw // 2
    cy = vy + vh // 2
    mons = monitors if monitors is not None else enum_monitors()
    screens = QGuiApplication.screens()

    target_mon: Optional[MonitorInfo] = None
    for m in mons:
        if m.left <= cx < m.right and m.top <= cy < m.bottom:
            target_mon = m
            break
    if target_mon is None and mons:
        target_mon = next((m for m in mons if m.is_primary), mons[0])

    if target_mon is None or not screens:
        return QRect(vx, vy, vw, vh), QGuiApplication.primaryScreen()

    scr = _match_screen_for_monitor(target_mon, screens)
    if scr is None:
        return QRect(vx, vy, vw, vh), QGuiApplication.primaryScreen()

    sg = scr.geometry()
    local = virtual_rect_to_screen_local(target_mon, sg, rect_virtual)
    global_rect = QRect(
        sg.left() + round(local.left()),
        sg.top() + round(local.top()),
        max(1, round(local.width())),
        max(1, round(local.height())),
    )
    return global_rect, scr


class ScreenHudOverlay(QWidget):
    """单块物理显示器的全屏透明穿透 HUD 窗口。"""

    def __init__(self, monitor: MonitorInfo, screen: QScreen, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.monitor = monitor
        self.target_screen = screen
        self._applied_hwnd: int = 0
        self._capture_excluded: bool = False

        self._state: str = "idle"
        self._highlight_local: Optional[QRectF] = None
        self._highlight_label: str = ""
        self._highlight_mode: str = "act"  # "act" | "guide"
        self._focus_local: Optional[QRectF] = None
        self._focus_label: str = ""
        self._subtitle: str = ""
        self._show_subtitle_here: bool = monitor.is_primary

        # v3.9.4 Skydive 尺寸光标 + 逐点独立定时消散拖尾（每个点自画出起固定 0.55s 顺序消失，与路径总长无关！）
        self._ai_cursor_pos: Optional[QPointF] = None
        self._ai_cursor_label: str = ""
        self._ai_cursor_kind: str = "move"
        self._ai_trail: Deque[Tuple[QPointF, float]] = deque(maxlen=420)
        self._trail_ttl_sec: float = 0.55
        self._ripple_pos: Optional[QPointF] = None
        self._ripple_start_t: float = 0.0
        self._ripple_is_double: bool = False
        self._ripple_color: QColor = QColor(17, 17, 17)
        self._fx_timer = QTimer(self)
        self._fx_timer.setInterval(16)  # ~60fps 驱动逐点独立消散与点击微漪，消散后自动停止零 CPU
        self._fx_timer.timeout.connect(self._tick_fx)
        # 急停红光晕自动消退定时器（1.8s 后恢复完全干净的屏幕）
        self._stop_halo_timer = QTimer(self)
        self._stop_halo_timer.setSingleShot(True)
        self._stop_halo_timer.setInterval(1800)
        self._stop_halo_timer.timeout.connect(self._clear_stopped_halo)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)

        self.setGeometry(screen.geometry())

    @property
    def capture_excluded(self) -> bool:
        return self._capture_excluded

    def _ensure_native_styles(self, force: bool = False) -> None:
        hwnd = int(self.winId())
        if hwnd and (force or hwnd != self._applied_hwnd):
            apply_click_through_styles(hwnd)
            self._capture_excluded = apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_native_styles(force=True)
        # 二次兜底：确保 Qt 原生窗口完全就绪后样式与防自拍均已生效
        QTimer.singleShot(0, lambda: self._ensure_native_styles(force=True))

    def nativeEvent(self, eventType, message):
        hwnd = int(self.internalWinId())
        if hwnd and hwnd != self._applied_hwnd:
            self._ensure_native_styles(force=True)
        return False, 0

    # ── 状态更新接口 ───────────────────────────────────────────────────────

    def _clear_stopped_halo(self) -> None:
        if self._state == "stopped":
            self._state = "idle"
            self.update()

    def set_state(self, state: str) -> None:
        normalized = state if state in HUD_STATE_COLORS else "idle"
        if normalized == "stopped":
            self._stop_halo_timer.start()
        else:
            self._stop_halo_timer.stop()
        if normalized != self._state:
            self._state = normalized
            self.update()

    def set_highlight_virtual(
        self,
        rect_virtual: Optional[Tuple[int, int, int, int]],
        label: str = "",
        mode: str = "act",
    ) -> None:
        if rect_virtual is None:
            self._highlight_local = None
            self._highlight_label = ""
            self.update()
            return

        vx, vy, vw, vh = rect_virtual
        intersects = (
            vx < self.monitor.right
            and (vx + vw) > self.monitor.left
            and vy < self.monitor.bottom
            and (vy + vh) > self.monitor.top
        )
        if not intersects:
            self._highlight_local = None
            self._highlight_label = ""
            self.update()
            return

        self._highlight_local = virtual_rect_to_screen_local(
            self.monitor, self.target_screen.geometry(), rect_virtual
        )
        self._highlight_label = label
        self._highlight_mode = "guide" if mode == "guide" else "act"
        self.update()

    def set_focus_region_virtual(
        self,
        rect_virtual: Optional[Tuple[int, int, int, int]],
        label: str = "",
    ) -> None:
        """在屏幕上持久化绘制极简框选聚焦框（100% 穿透且抓屏排除，不与动作高亮互相覆盖）。"""
        if rect_virtual is None:
            self._focus_local = None
            self._focus_label = ""
            self.update()
            return
        vx, vy, vw, vh = rect_virtual
        intersects = (
            vx < self.monitor.right
            and (vx + vw) > self.monitor.left
            and vy < self.monitor.bottom
            and (vy + vh) > self.monitor.top
        )
        if not intersects:
            self._focus_local = None
            self._focus_label = ""
            self.update()
            return
        self._focus_local = virtual_rect_to_screen_local(
            self.monitor, self.target_screen.geometry(), rect_virtual
        )
        self._focus_label = label
        self.update()

    def set_subtitle(self, text: str) -> None:
        self._subtitle = text.strip()
        if self._show_subtitle_here:
            self.update()

    def update_ai_cursor_virtual(self, vx: int, vy: int, label: str = "", kind: str = "move") -> None:
        """更新 Skydive 精致尺寸 AI 虚拟光标与动态消散拖尾（100% 穿透且抓屏隐身）。"""
        in_mon = (
            self.monitor.left <= vx < self.monitor.right
            and self.monitor.top <= vy < self.monitor.bottom
        )
        if not in_mon:
            if self._ai_cursor_pos is not None:
                self._ai_cursor_pos = None
                self._ai_trail.clear()
                self.update()
            return

        sg = self.target_screen.geometry()
        scale_x = self.monitor.width / max(1, sg.width())
        scale_y = self.monitor.height / max(1, sg.height())
        pt = QPointF((vx - self.monitor.left) / scale_x, (vy - self.monitor.top) / scale_y)
        now = time.monotonic()
        self._ai_cursor_pos = pt
        self._ai_cursor_kind = kind
        if kind == "move":
            # 将相邻两帧按 5px 细分为高密度带独立时间戳的点列，保证无论移动长短，每个点都在诞生后精确 0.55s 依次消散！
            if self._ai_trail:
                prev_pt, prev_t = self._ai_trail[-1]
                seg_dist = math.hypot(pt.x() - prev_pt.x(), pt.y() - prev_pt.y())
                if seg_dist > 6.0 and (now - prev_t) < 0.25:
                    n_sub = min(24, max(2, int(seg_dist / 5.0)))
                    for s_i in range(1, n_sub):
                        u = s_i / float(n_sub)
                        ip = QPointF(prev_pt.x() + (pt.x() - prev_pt.x()) * u, prev_pt.y() + (pt.y() - prev_pt.y()) * u)
                        it = prev_t + (now - prev_t) * u
                        self._ai_trail.append((ip, it))
            self._ai_trail.append((pt, now))
            if not self._fx_timer.isActive():
                self._fx_timer.start()
        elif kind in ("click", "double_click", "right_click"):
            if self._ai_trail:
                self._ai_trail.append((pt, now))
            self._ripple_pos = pt
            self._ripple_start_t = now
            self._ripple_is_double = kind == "double_click"
            self._ripple_color = QColor(17, 17, 17)
            if not self._fx_timer.isActive():
                self._fx_timer.start()
        self.update()

    def hide_ai_cursor(self) -> None:
        self._ai_cursor_pos = None
        self._ai_cursor_label = ""
        self._ai_trail.clear()
        self._ripple_pos = None
        self._fx_timer.stop()
        self.update()

    def _tick_fx(self) -> None:
        now = time.monotonic()
        # 实时淘汰超出生命周期的旧轨迹点，实现丝滑自然消散的拖尾效果
        cutoff = now - self._trail_ttl_sec
        while self._ai_trail and self._ai_trail[0][1] < cutoff:
            self._ai_trail.popleft()
        max_r_dur = 0.56 if self._ripple_is_double else 0.44
        if self._ripple_pos is not None and (now - self._ripple_start_t) > max_r_dur:
            self._ripple_pos = None
        if not self._ai_trail and self._ripple_pos is None:
            self._fx_timer.stop()
        self.update()

    def clear_visuals(self) -> None:
        self._state = "idle"
        self._highlight_local = None
        self._highlight_label = ""
        self._subtitle = ""
        self.hide_ai_cursor()
        self.update()

    def clear_focus_region(self) -> None:
        self._focus_local = None
        self._focus_label = ""
        self.update()

    # ── 轻量级绘制 ─────────────────────────────────────────────────────────

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        self._draw_glow_border(painter)
        if self._focus_local is not None:
            self._draw_focus_region(painter)
        if self._highlight_local is not None:
            self._draw_target_highlight(painter)
        if self._ai_cursor_pos is not None or self._ripple_pos is not None:
            self._draw_ai_cursor_and_fx(painter)
        if self._show_subtitle_here and self._subtitle:
            self._draw_subtitle_bar(painter)

        painter.end()

    def _draw_focus_region(self, painter: QPainter) -> None:
        assert self._focus_local is not None
        box = QRectF(self._focus_local)
        painter.save()
        dash_outer = QPen(QColor(255, 255, 255, 215), 2.4, Qt.PenStyle.DashLine)
        dash_outer.setDashPattern([6.0, 5.0])
        painter.setPen(dash_outer)
        painter.setBrush(QColor(17, 17, 17, 10))
        painter.drawRoundedRect(box, 7.0, 7.0)

        dash_inner = QPen(QColor(17, 17, 17, 215), 1.3, Qt.PenStyle.DashLine)
        dash_inner.setDashPattern([6.0, 5.0])
        painter.setPen(dash_inner)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(box, 7.0, 7.0)

        arm = min(13.0, box.width() * 0.24, box.height() * 0.24)
        l, t, r, b = box.left(), box.top(), box.right(), box.bottom()
        painter.setPen(QPen(QColor(17, 17, 17, 235), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        for (x1, y1, xm, ym, x2, y2) in (
            (l, t + arm, l, t, l + arm, t),
            (r - arm, t, r, t, r, t + arm),
            (l, b - arm, l, b, l + arm, b),
            (r - arm, b, r, b, r, b - arm),
        ):
            painter.drawLine(QPointF(x1, y1), QPointF(xm, ym))
            painter.drawLine(QPointF(xm, ym), QPointF(x2, y2))

        if self._focus_label:
            f = QFont("Microsoft YaHei UI", 8.5, QFont.Weight.DemiBold)
            painter.setFont(f)
            fm = QFontMetrics(f)
            pw = fm.horizontalAdvance(self._focus_label) + 16.0
            ph = 21.0
            py = box.top() - ph - 6.0 if box.top() - ph - 8.0 >= 8.0 else min(float(self.height()) - ph - 8.0, box.bottom() + 6.0)
            px = max(8.0, min(box.left(), float(self.width()) - pw - 8.0))
            pr = QRectF(px, py, pw, ph)
            painter.setPen(QPen(QColor(255, 255, 255, 80), 0.9))
            painter.setBrush(QColor(17, 17, 17, 224))
            painter.drawRoundedRect(pr, ph / 2.0, ph / 2.0)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(pr, Qt.AlignmentFlag.AlignCenter, self._focus_label)
        painter.restore()

    @staticmethod
    def _build_rounded_cursor_path(pt: QPointF, scale: float = 1.0) -> QPainterPath:
        return build_ai_cursor_path(pt, scale=scale)

    def _draw_ai_cursor_and_fx(self, painter: QPainter) -> None:
        """绘制 Skydive 原版精致圆润黑底白边 AI 光标 + 逐点消散彗星拖尾 + Apple/Screen Studio 质感点击圈。"""
        now = time.monotonic()

        # 1. 逐点独立定时消散丝带拖尾
        if len(self._ai_trail) >= 2:
            draw_ai_trail(painter, list(self._ai_trail), now, ttl_sec=self._trail_ttl_sec)

        # 2. 高质感单色双层光学扩散点击圈（单点一波，双击精致双波）+ 点击瞬间光标微缩弹回
        cursor_scale = 1.0
        if self._ripple_pos is not None:
            elapsed = max(0.0, now - self._ripple_start_t)
            draw_ai_click_ring(painter, self._ripple_pos, elapsed, is_double=self._ripple_is_double)
            cursor_scale = ai_cursor_click_scale(elapsed)

        if self._ai_cursor_pos is None:
            return
        draw_ai_cursor_shape(painter, self._ai_cursor_pos, scale=cursor_scale)

    def _draw_glow_border(self, painter: QPainter) -> None:
        base_color = HUD_STATE_COLORS.get(self._state)
        if base_color is None:
            return

        w = float(self.width())
        h = float(self.height())

        # Apple Intelligence 风格柔和全屏边缘光晕：由四边向内平滑羽化（无任务=无光晕，执行=浅蓝光晕，急停=红光晕）
        glow_depth = 20.0
        r, g, b = base_color.red(), base_color.green(), base_color.blue()
        edge_a = 165 if self._state == "stopped" else 135
        mid_a = 55 if self._state == "stopped" else 42

        painter.setPen(Qt.PenStyle.NoPen)

        def _paint_edge(rect: QRectF, start: QPointF, end: QPointF) -> None:
            grad = QLinearGradient(start, end)
            grad.setColorAt(0.0, QColor(r, g, b, edge_a))
            grad.setColorAt(0.35, QColor(r, g, b, mid_a))
            grad.setColorAt(1.0, QColor(r, g, b, 0))
            painter.setBrush(grad)
            painter.drawRect(rect)

        _paint_edge(QRectF(0, 0, w, glow_depth), QPointF(0, 0), QPointF(0, glow_depth))
        _paint_edge(QRectF(0, h - glow_depth, w, glow_depth), QPointF(0, h), QPointF(0, h - glow_depth))
        _paint_edge(QRectF(0, 0, glow_depth, h), QPointF(0, 0), QPointF(glow_depth, 0))
        _paint_edge(QRectF(w - glow_depth, 0, glow_depth, h), QPointF(w, 0), QPointF(w - glow_depth, 0))

        # 极细 2px 高光贴边线增强轮廓清晰度
        rim = QColor(r, g, b, 210 if self._state == "stopped" else 175)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim, 2.0))
        painter.drawRect(QRectF(1.0, 1.0, max(1.0, w - 2.0), max(1.0, h - 2.0)))

    def _draw_target_highlight(self, painter: QPainter) -> None:
        assert self._highlight_local is not None
        box = QRectF(self._highlight_local)
        accent = QColor(17, 17, 17)

        # 柔和外光晕
        halo_color = QColor(accent)
        halo_color.setAlpha(68)
        painter.setPen(QPen(halo_color, 6.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(box.adjusted(-2.0, -2.0, 2.0, 2.0), 10.0, 10.0)

        # 主高亮圆角框 + 微弱半透明填充
        fill_color = QColor(accent)
        fill_color.setAlpha(28)
        stroke_color = QColor(accent)
        stroke_color.setAlpha(238)
        painter.setPen(QPen(stroke_color, 2.5))
        painter.setBrush(fill_color)
        painter.drawRoundedRect(box, 8.0, 8.0)

        # 仅指引模式：绘制白色方向箭头指向目标框
        if self._highlight_mode == "guide":
            self._draw_guide_arrow(painter, box)

        # 意图标签胶囊（靠近屏幕顶部时自动翻转到目标框下方）
        if self._highlight_label:
            self._draw_intent_pill(painter, box, accent)

    def _draw_intent_pill(self, painter: QPainter, box: QRectF, accent: QColor) -> None:
        font = QFont("Microsoft YaHei UI", 10, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = QFontMetrics(font)

        max_text_w = max(120, min(420, self.width() - 48))
        elided = fm.elidedText(self._highlight_label, Qt.TextElideMode.ElideRight, max_text_w)
        text_w = fm.horizontalAdvance(elided)
        text_h = fm.height()

        pad_x = 12.0
        pad_y = 6.0
        pill_w = text_w + pad_x * 2
        pill_h = text_h + pad_y * 2
        gap = 8.0

        # 默认在目标框上方；若靠近屏幕顶边则自动翻转到下方
        if box.top() - pill_h - gap >= 12.0:
            pill_y = box.top() - pill_h - gap
        else:
            pill_y = min(float(self.height()) - pill_h - 12.0, box.bottom() + gap)

        pill_x = max(12.0, min(box.left(), float(self.width()) - pill_w - 12.0))
        pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)

        # ChatGPT 极简白色磨砂意图胶囊
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 26))
        painter.drawRoundedRect(pill_rect.translated(0.0, 1.5), pill_h / 2.0, pill_h / 2.0)

        painter.setBrush(QColor(255, 255, 255, 246))
        painter.setPen(QPen(QColor(0, 0, 0, 32), 1.0))
        painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

        painter.setPen(QColor(17, 17, 17))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, strip_ui_emoji(elided))

    def _draw_guide_arrow(self, painter: QPainter, box: QRectF) -> None:
        """在仅指引模式下绘制高对比度白色方向箭头指向目标框边缘。"""
        margin = 10.0
        arrow_len = 56.0
        w = float(self.width())
        h = float(self.height())

        # 智能选择空间最宽裕的指向方向，避免箭头越界
        if box.left() > arrow_len + 28.0:
            tip = QPointF(box.left() - margin, box.center().y())
            tail = QPointF(tip.x() - arrow_len, tip.y() - 18.0)
        elif (w - box.right()) > arrow_len + 28.0:
            tip = QPointF(box.right() + margin, box.center().y())
            tail = QPointF(tip.x() + arrow_len, tip.y() - 18.0)
        elif box.top() > arrow_len + 28.0:
            tip = QPointF(box.center().x(), box.top() - margin)
            tail = QPointF(tip.x(), tip.y() - arrow_len)
        else:
            tip = QPointF(box.center().x(), min(h - 16.0, box.bottom() + margin))
            tail = QPointF(tip.x(), min(h - 8.0, tip.y() + arrow_len))

        dx = tip.x() - tail.x()
        dy = tip.y() - tail.y()
        angle = math.atan2(dy, dx)
        head_len = 18.0
        head_spread = math.radians(28.0)

        p1 = QPointF(
            tip.x() - head_len * math.cos(angle - head_spread),
            tip.y() - head_len * math.sin(angle - head_spread),
        )
        p2 = QPointF(
            tip.x() - head_len * math.cos(angle + head_spread),
            tip.y() - head_len * math.sin(angle + head_spread),
        )
        shaft_end = QPointF(
            tip.x() - (head_len * 0.7) * math.cos(angle),
            tip.y() - (head_len * 0.7) * math.sin(angle),
        )

        head_poly = QPolygonF([tip, p1, p2])

        # 深色描边阴影（确保在纯白背景下同样清晰可见）
        shadow_pen = QPen(QColor(15, 23, 42, 210), 8.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(shadow_pen)
        painter.drawLine(tail, shaft_end)
        painter.setPen(
            QPen(
                QColor(15, 23, 42, 210),
                3.0,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        painter.setBrush(QColor(15, 23, 42, 210))
        painter.drawPolygon(head_poly)

        # 纯白箭身 + 箭头
        white_pen = QPen(QColor(255, 255, 255, 248), 4.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(white_pen)
        painter.drawLine(tail, shaft_end)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 252))
        painter.drawPolygon(head_poly)

    def _draw_subtitle_bar(self, painter: QPainter) -> None:
        font = QFont("Microsoft YaHei UI", 10, QFont.Weight.Medium)
        painter.setFont(font)
        fm = QFontMetrics(font)

        max_bar_w = min(760, max(240, self.width() - 80))
        elided = fm.elidedText(self._subtitle, Qt.TextElideMode.ElideRight, max_bar_w - 48)
        text_w = fm.horizontalAdvance(elided)
        text_h = fm.height()

        bar_w = text_w + 46.0
        bar_h = text_h + 16.0
        bar_x = (self.width() - bar_w) / 2.0
        bar_y = self.height() - bar_h - 44.0
        bar_rect = QRectF(bar_x, bar_y, bar_w, bar_h)

        # ChatGPT 极简白色磨砂胶囊底板
        path = QPainterPath()
        path.addRoundedRect(bar_rect, bar_h / 2.0, bar_h / 2.0)
        painter.fillPath(path, QColor(255, 255, 255, 242))
        painter.setPen(QPen(QColor(0, 0, 0, 28), 1.0))
        painter.drawPath(path)

        # 左侧状态圆点
        dot_color = HUD_STATE_COLORS.get(self._state) or QColor(17, 17, 17)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_color)
        dot_r = 4.0
        painter.drawEllipse(QPointF(bar_x + 18.0, bar_y + bar_h / 2.0), dot_r, dot_r)

        # 单行实时字幕文本
        text_rect = QRectF(bar_x + 30.0, bar_y, bar_w - 42.0, bar_h)
        painter.setPen(QColor(17, 17, 17, 245))
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            strip_ui_emoji(elided),
        )


class MultiScreenHudManager:
    """多屏 HUD 管理器：为每块物理显示器创建独立透明穿透覆盖层并统一广播视觉指令。"""

    def __init__(self) -> None:
        self._overlays: List[ScreenHudOverlay] = []
        self._monitors: List[MonitorInfo] = []
        self._state: str = "idle"
        self.rebuild_overlays()

    @property
    def overlays(self) -> List[ScreenHudOverlay]:
        return list(self._overlays)

    @property
    def monitors(self) -> List[MonitorInfo]:
        return list(self._monitors)

    def rebuild_overlays(self) -> None:
        """按当前物理显示器与 Qt QScreen 列表重建覆盖层（支持多屏热插拔）。"""
        self.close_all()
        self._monitors = enum_monitors()
        screens = QGuiApplication.screens()
        for mon in self._monitors:
            scr = _match_screen_for_monitor(mon, screens)
            if scr is None:
                continue
            ov = ScreenHudOverlay(mon, scr)
            ov.set_state(self._state)
            self._overlays.append(ov)

    def show_all(self) -> None:
        for ov in self._overlays:
            ov.show()
            ov._ensure_native_styles(force=True)

    def hide_all(self) -> None:
        for ov in self._overlays:
            ov.hide()

    def close_all(self) -> None:
        for ov in self._overlays:
            ov.close()
            ov.deleteLater()
        self._overlays.clear()

    def set_state(self, state: str) -> None:
        self._state = state
        for ov in self._overlays:
            ov.set_state(state)

    def show_highlight(
        self,
        rect_virtual: Tuple[int, int, int, int],
        label: str = "",
        mode: str = "act",
    ) -> None:
        for ov in self._overlays:
            ov.set_highlight_virtual(rect_virtual, label=label, mode=mode)

    def set_focus_region(
        self,
        rect_virtual: Optional[Tuple[int, int, int, int]],
        label: str = "",
    ) -> None:
        for ov in self._overlays:
            ov.set_focus_region_virtual(rect_virtual, label=label)

    def clear_focus_region(self) -> None:
        for ov in self._overlays:
            ov.clear_focus_region()

    def show_subtitle(self, text: str) -> None:
        for ov in self._overlays:
            ov.set_subtitle(text)

    def update_ai_cursor(self, vx: int, vy: int, label: str = "", kind: str = "move") -> None:
        for ov in self._overlays:
            ov.update_ai_cursor_virtual(vx, vy, label=label, kind=kind)

    def hide_ai_cursor(self) -> None:
        for ov in self._overlays:
            ov.hide_ai_cursor()

    def clear(self) -> None:
        self._state = "idle"
        for ov in self._overlays:
            ov.clear_visuals()


# ── 可复用高质感 AI 光标 / 点击圈 / 逐点消散拖尾 / 普通演示光标绘制库 ─────────


def build_ai_cursor_path(pt: QPointF, scale: float = 1.0) -> QPainterPath:
    """1:1 复刻 Skydive 原版精致尺寸圆润指针：~19×20px 纯黑粗三角（支持点击微缩 scale，尖端锚定 pt）。"""
    x0, y0 = pt.x(), pt.y()
    s = max(0.5, float(scale))
    pts = [
        QPointF(x0 + 0.4 * s, y0 + 0.4 * s),
        QPointF(x0 + 6.1 * s, y0 + 19.6 * s),
        QPointF(x0 + 10.6 * s, y0 + 11.8 * s),
        QPointF(x0 + 18.8 * s, y0 + 8.1 * s),
    ]

    def _lerp(a: QPointF, b: QPointF, t: float) -> QPointF:
        return QPointF(a.x() + (b.x() - a.x()) * t, a.y() + (b.y() - a.y()) * t)

    radii = (0.27, 0.27, 0.42, 0.27)
    n = len(pts)
    path = QPainterPath()
    for i in range(n):
        p_prev = pts[(i - 1) % n]
        p_cur = pts[i]
        p_next = pts[(i + 1) % n]
        rf = radii[i]
        start_pt = _lerp(p_cur, p_prev, rf)
        end_pt = _lerp(p_cur, p_next, rf)
        if i == 0:
            path.moveTo(start_pt)
        else:
            path.lineTo(start_pt)
        path.quadTo(p_cur, end_pt)
    path.closeSubpath()
    return path


def ai_cursor_click_scale(elapsed_sec: float) -> float:
    """AI 光标点击瞬间的细腻按压微缩回弹曲线（0.00~0.06s 压至 0.86×，0.06~0.16s 轻弹回 1.00×）。"""
    t = max(0.0, float(elapsed_sec))
    if t < 0.055:
        u = t / 0.055
        return 1.0 - 0.14 * (1.0 - (1.0 - u) ** 2)
    if t < 0.175:
        u = (t - 0.055) / 0.120
        # 轻微弹性过冲 1.025 后回落 1.0
        return 0.86 + 0.14 * (1.0 - (1.0 - u) ** 3) + 0.025 * math.sin(u * math.pi)
    return 1.0


def draw_ai_trail(
    painter: QPainter,
    items: List[Tuple[QPointF, float]],
    now: float,
    *,
    ttl_sec: float = 0.55,
) -> None:
    """逐点独立定时消散丝带拖尾（每个点严格按自身诞生后 ttl_sec 依次消散，与路径总长无关）。"""
    n_pts = len(items)
    if n_pts < 2:
        return
    ttl = max(0.08, float(ttl_sec))
    pts_l_o: List[QPointF] = []
    pts_r_o: List[QPointF] = []
    pts_l_i: List[QPointF] = []
    pts_r_i: List[QPointF] = []
    lives: List[float] = []
    for idx, (pt_i, ts_i) in enumerate(items):
        age = max(0.0, now - ts_i)
        life = max(0.0, min(1.0, 1.0 - age / ttl))
        lives.append(life)
        if idx == 0:
            dx = items[1][0].x() - pt_i.x()
            dy = items[1][0].y() - pt_i.y()
        elif idx == n_pts - 1:
            dx = pt_i.x() - items[idx - 1][0].x()
            dy = pt_i.y() - items[idx - 1][0].y()
        else:
            dx = items[idx + 1][0].x() - items[idx - 1][0].x()
            dy = items[idx + 1][0].y() - items[idx - 1][0].y()
        seg_len = math.hypot(dx, dy)
        nx, ny = (-dy / seg_len, dx / seg_len) if seg_len > 1e-4 else (0.0, 1.0)
        w_k = life ** 0.72
        hw_o = 2.6 * w_k
        hw_i = 1.45 * w_k
        pts_l_o.append(QPointF(pt_i.x() + nx * hw_o, pt_i.y() + ny * hw_o))
        pts_r_o.append(QPointF(pt_i.x() - nx * hw_o, pt_i.y() - ny * hw_o))
        pts_l_i.append(QPointF(pt_i.x() + nx * hw_i, pt_i.y() + ny * hw_i))
        pts_r_i.append(QPointF(pt_i.x() - nx * hw_i, pt_i.y() - ny * hw_i))

    painter.setPen(Qt.PenStyle.NoPen)
    for i in range(n_pts - 1):
        seg_life = 0.5 * (lives[i] + lives[i + 1])
        if seg_life <= 0.015:
            continue
        alpha_k = seg_life ** 1.35
        painter.setBrush(QColor(255, 255, 255, int(135 * alpha_k)))
        painter.drawPolygon(QPolygonF([pts_l_o[i], pts_l_o[i + 1], pts_r_o[i + 1], pts_r_o[i]]))
        painter.setBrush(QColor(17, 17, 17, int(155 * alpha_k)))
        painter.drawPolygon(QPolygonF([pts_l_i[i], pts_l_i[i + 1], pts_r_i[i + 1], pts_r_i[i]]))


def draw_ai_click_ring(
    painter: QPainter,
    pt: QPointF,
    elapsed_sec: float,
    *,
    is_double: bool = False,
) -> None:
    """Screen Studio / Apple 质感单色双层光学点击圈：
    - 浅色/深色背景均通透清晰（外层柔白光晕边 + 内层细腻炭墨主环 + 中心玻璃微脉冲）；
    - 双击自动叠出精致双波，真实操控与新手教程 AI 演示 100% 通用。
    """
    waves = (0.0, 0.115) if is_double else (0.0,)
    dur = 0.42
    for offset in waves:
        dt = elapsed_sec - offset
        if dt < 0.0 or dt > dur:
            continue
        u = dt / dur
        ease = 1.0 - (1.0 - u) ** 3
        fade = (1.0 - u) ** 1.45

        # 1. 中心瞬时柔和玻璃微光圆点（前 55% 快速收散）
        if u < 0.62:
            du = u / 0.62
            r_fill = 3.0 + 13.5 * (1.0 - (1.0 - du) ** 2)
            a_fill = int(52 * ((1.0 - du) ** 1.6))
            if a_fill > 1:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(17, 17, 17, a_fill))
                painter.drawEllipse(pt, r_fill, r_fill)

        # 2. 主扩散环（柔白外描边 + 细腻炭墨内环，任意深浅底色皆有高级光学质感）
        r_main = 4.5 + 22.5 * ease
        w_main = max(0.8, 2.2 * (1.0 - u * 0.45))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, int(185 * fade)), w_main + 1.8))
        painter.drawEllipse(pt, r_main, r_main)
        painter.setPen(QPen(QColor(17, 17, 17, int(205 * fade)), w_main))
        painter.drawEllipse(pt, r_main, r_main)

        # 3. 次级跟随细环（微延迟 0.04s，营造精致层次感）
        if dt > 0.04:
            u2 = min(1.0, (dt - 0.04) / (dur - 0.04))
            e2 = 1.0 - (1.0 - u2) ** 3
            f2 = (1.0 - u2) ** 1.7
            r_sub = 2.5 + 14.0 * e2
            a_sub = int(115 * f2)
            if a_sub > 2:
                painter.setPen(QPen(QColor(17, 17, 17, a_sub), 1.05))
                painter.drawEllipse(pt, r_sub, r_sub)


def draw_ai_cursor_shape(painter: QPainter, pt: QPointF, *, scale: float = 1.0) -> None:
    """绘制 Skydive 精致黑底白边圆润 AI 光标（含轻柔自然投影）。"""
    cursor_path = build_ai_cursor_path(pt, scale=scale)
    painter.save()
    painter.translate(0.9, 2.0)
    for sw, alpha in ((7.6, 16), (5.8, 30), (4.4, 42)):
        painter.setPen(
            QPen(
                QColor(0, 0, 0, alpha),
                sw,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        painter.setBrush(QColor(0, 0, 0, alpha))
        painter.drawPath(cursor_path)
    painter.restore()

    painter.setPen(
        QPen(
            QColor(255, 255, 255, 255),
            4.2,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    painter.setBrush(QColor(255, 255, 255, 255))
    painter.drawPath(cursor_path)

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(10, 10, 12, 255))
    painter.drawPath(cursor_path)


def draw_normal_demo_cursor(painter: QPainter, pt: QPointF, *, click_scale: float = 1.0) -> None:
    """新手教程普通真人演示白色鼠标箭头（无点击圈！点击时仅呈现精致缩小→回弹缩放）。"""
    s = max(0.72, min(1.08, float(click_scale)))
    x0, y0 = pt.x(), pt.y()
    poly = QPolygonF(
        [
            QPointF(x0, y0),
            QPointF(x0, y0 + 18.0 * s),
            QPointF(x0 + 4.4 * s, y0 + 14.0 * s),
            QPointF(x0 + 7.6 * s, y0 + 20.6 * s),
            QPointF(x0 + 10.2 * s, y0 + 19.3 * s),
            QPointF(x0 + 7.0 * s, y0 + 12.8 * s),
            QPointF(x0 + 12.8 * s, y0 + 12.6 * s),
        ]
    )
    # 柔和阴影
    painter.save()
    painter.translate(1.0, 1.8)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, 52))
    painter.drawPolygon(poly)
    painter.restore()

    # 标准白底细黑边系统风箭头
    painter.setPen(QPen(QColor(24, 24, 27, 235), 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(QColor(255, 255, 255, 255))
    painter.drawPolygon(poly)
