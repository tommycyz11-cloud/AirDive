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


# ── 状态色板 ───────────────────────────────────────────────────────────────

HUD_STATE_COLORS: Dict[str, Optional[QColor]] = {
    "idle": None,
    "thinking": QColor(124, 92, 255),   # 蓝紫
    "acting": QColor(16, 185, 129),     # 翠绿
    "paused": QColor(148, 163, 184),    # 柔和灰
    "confirm": QColor(245, 158, 11),    # 琥珀黄
    "stopped": QColor(239, 68, 68),     # 警示红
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
        self._subtitle: str = ""
        self._show_subtitle_here: bool = monitor.is_primary

        # v3.2 专属放大发光 AI 虚拟光标 + 彗星光尾 + 点击水波纹 + 输入指示徽章
        self._ai_cursor_pos: Optional[QPointF] = None
        self._ai_cursor_label: str = ""
        self._ai_cursor_kind: str = "move"  # "move" | "click" | "double_click" | "right_click" | "typing"
        self._ai_trail: Deque[QPointF] = deque(maxlen=9)
        self._ripple_pos: Optional[QPointF] = None
        self._ripple_start_t: float = 0.0
        self._ripple_color: QColor = QColor(34, 211, 238)
        self._fx_timer = QTimer(self)
        self._fx_timer.setInterval(20)  # 50fps 仅在波纹播放期间开启，平时零 CPU
        self._fx_timer.timeout.connect(self._tick_fx)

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

    def set_state(self, state: str) -> None:
        normalized = state if state in HUD_STATE_COLORS else "idle"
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

    def set_subtitle(self, text: str) -> None:
        self._subtitle = text.strip()
        if self._show_subtitle_here:
            self.update()

    def update_ai_cursor_virtual(self, vx: int, vy: int, label: str = "", kind: str = "move") -> None:
        """更新专属大号发光 AI 光标位置、拖尾、点击波纹或输入态徽章（100% 穿透且抓屏隐身）。"""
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
        self._ai_cursor_pos = pt
        if label:
            self._ai_cursor_label = label[:24]
        self._ai_cursor_kind = kind
        if kind == "move":
            self._ai_trail.append(pt)
        elif kind in ("click", "double_click", "right_click"):
            if self._ai_trail:
                self._ai_trail.append(pt)
            self._ripple_pos = pt
            self._ripple_start_t = time.monotonic()
            self._ripple_color = (
                QColor(245, 158, 11) if kind == "right_click" else QColor(16, 185, 129)
            )
            if not self._fx_timer.isActive():
                self._fx_timer.start()
        elif kind == "typing":
            self._ai_trail.clear()
        self.update()

    def hide_ai_cursor(self) -> None:
        self._ai_cursor_pos = None
        self._ai_cursor_label = ""
        self._ai_trail.clear()
        self._ripple_pos = None
        self._fx_timer.stop()
        self.update()

    def _tick_fx(self) -> None:
        if self._ripple_pos is None or (time.monotonic() - self._ripple_start_t) > 0.34:
            self._ripple_pos = None
            self._fx_timer.stop()
        self.update()

    def clear_visuals(self) -> None:
        self._state = "idle"
        self._highlight_local = None
        self._highlight_label = ""
        self._subtitle = ""
        self.hide_ai_cursor()
        self.update()

    # ── 轻量级绘制 ─────────────────────────────────────────────────────────

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        self._draw_glow_border(painter)
        if self._highlight_local is not None:
            self._draw_target_highlight(painter)
        if self._ai_cursor_pos is not None or self._ripple_pos is not None:
            self._draw_ai_cursor_and_fx(painter)
        if self._show_subtitle_here and self._subtitle:
            self._draw_subtitle_bar(painter)

        painter.end()

    def _draw_ai_cursor_and_fx(self, painter: QPainter) -> None:
        """绘制比系统光标大一号（38px）的专属极光 AI 鼠标指针、柔和彗星光尾、点击水波纹与输入徽章。"""
        # 1. 点击扩散波纹
        if self._ripple_pos is not None:
            elapsed = time.monotonic() - self._ripple_start_t
            prog = max(0.0, min(1.0, elapsed / 0.34))
            r1 = 6.0 + prog * 30.0
            a1 = int(225 * (1.0 - prog))
            c1 = QColor(self._ripple_color)
            c1.setAlpha(a1)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(c1, 2.8 * (1.0 - prog * 0.4)))
            painter.drawEllipse(self._ripple_pos, r1, r1)

            r2 = 4.0 + prog * 18.0
            c2 = QColor(255, 255, 255, int(190 * (1.0 - prog)))
            painter.setPen(QPen(c2, 1.5))
            painter.drawEllipse(self._ripple_pos, r2, r2)

        # 2. 快速平滑移动的彗星光尾
        if len(self._ai_trail) >= 2:
            pts = list(self._ai_trail)
            n = len(pts) - 1
            for i in range(n):
                ratio = (i + 1) / float(n)
                c = QColor(56, 189, 248, int(15 + 115 * ratio))
                pen = QPen(c, 1.5 + 4.5 * ratio, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawLine(pts[i], pts[i + 1])

        if self._ai_cursor_pos is None:
            return

        pt = self._ai_cursor_pos
        # 3. 光标外层柔光晕
        halo = QRadialGradient(QPointF(pt.x() + 10.0, pt.y() + 14.0), 30.0)
        halo_c = QColor(16, 185, 129, 95) if self._ai_cursor_kind == "typing" else QColor(124, 92, 255, 105)
        halo.setColorAt(0.0, halo_c)
        halo.setColorAt(1.0, QColor(124, 92, 255, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(QPointF(pt.x() + 10.0, pt.y() + 14.0), 30.0, 30.0)

        # 4. 大号 38px 科幻流光指针（尖端精确对齐目标点击点 pt）
        poly = QPolygonF(
            [
                QPointF(pt.x(), pt.y()),
                QPointF(pt.x() + 2.5, pt.y() + 33.5),
                QPointF(pt.x() + 11.2, pt.y() + 25.2),
                QPointF(pt.x() + 17.5, pt.y() + 36.5),
                QPointF(pt.x() + 22.8, pt.y() + 33.8),
                QPointF(pt.x() + 16.5, pt.y() + 22.6),
                QPointF(pt.x() + 27.0, pt.y() + 21.5),
            ]
        )
        grad = QLinearGradient(pt, QPointF(pt.x() + 24.0, pt.y() + 34.0))
        if self._ai_cursor_kind == "typing":
            grad.setColorAt(0.0, QColor(52, 211, 153))
            grad.setColorAt(1.0, QColor(14, 165, 233))
        else:
            grad.setColorAt(0.0, QColor(124, 92, 255))
            grad.setColorAt(0.6, QColor(56, 189, 248))
            grad.setColorAt(1.0, QColor(16, 185, 129))

        # 外阴影轮廓保证浅色背景同样极高辨识度
        painter.setPen(
            QPen(
                QColor(15, 23, 42, 185),
                4.0,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPolygon(poly)

        painter.setBrush(grad)
        painter.setPen(
            QPen(
                QColor(255, 255, 255, 248),
                1.9,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        painter.drawPolygon(poly)

        # 5. 跟随指针的极简状态小胶囊（输入时醒目展示「⌨ 输入中…」，操作时显示当前动作）
        tag_text = self._ai_cursor_label
        if self._ai_cursor_kind == "typing":
            tag_text = f"⌨ {tag_text}" if tag_text else "⌨ 正在输入…"
        elif tag_text:
            tag_text = f"AI · {tag_text}"
        if tag_text:
            font = QFont("Microsoft YaHei UI", 9, QFont.Weight.DemiBold)
            painter.setFont(font)
            fm = QFontMetrics(font)
            elided = fm.elidedText(tag_text, Qt.TextElideMode.ElideRight, 185)
            tw = fm.horizontalAdvance(elided)
            th = fm.height()
            pw = tw + 16.0
            ph = th + 8.0
            px = min(float(self.width()) - pw - 8.0, pt.x() + 24.0)
            py = min(float(self.height()) - ph - 8.0, pt.y() + 26.0)
            pill = QRectF(max(8.0, px), max(8.0, py), pw, ph)
            bg = QColor(6, 78, 59, 232) if self._ai_cursor_kind == "typing" else QColor(15, 23, 42, 228)
            bd = QColor(52, 211, 153, 220) if self._ai_cursor_kind == "typing" else QColor(124, 92, 255, 210)
            painter.setBrush(bg)
            painter.setPen(QPen(bd, 1.3))
            painter.drawRoundedRect(pill, ph / 2.0, ph / 2.0)
            painter.setPen(QColor(248, 250, 252))
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, elided)

    def _draw_glow_border(self, painter: QPainter) -> None:
        base_color = HUD_STATE_COLORS.get(self._state)
        if base_color is None:
            return

        w = float(self.width())
        h = float(self.height())

        # 外层柔和泛光（多层低透明度矩形，CPU 零负担）
        layers = [
            (9.0, 22),
            (5.5, 58),
            (3.0, 215),
        ]
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for stroke_w, alpha in layers:
            c = QColor(base_color)
            c.setAlpha(alpha)
            pen = QPen(c, stroke_w)
            pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
            painter.setPen(pen)
            inset = stroke_w / 2.0
            painter.drawRect(QRectF(inset, inset, max(1.0, w - stroke_w), max(1.0, h - stroke_w)))

    def _draw_target_highlight(self, painter: QPainter) -> None:
        assert self._highlight_local is not None
        box = QRectF(self._highlight_local)

        if self._state == "confirm":
            accent = QColor(245, 158, 11)
        elif self._highlight_mode == "guide":
            accent = QColor(56, 189, 248)  # 天青蓝高亮 + 白色方向箭头
        else:
            accent = QColor(16, 185, 129)  # 翠绿代操作高亮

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

        # 胶囊背景
        painter.setBrush(QColor(15, 23, 42, 228))
        border_c = QColor(accent)
        border_c.setAlpha(210)
        painter.setPen(QPen(border_c, 1.5))
        painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

        # 胶囊文字
        painter.setPen(QColor(248, 250, 252))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, elided)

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

        # 半透明深色胶囊底板
        path = QPainterPath()
        path.addRoundedRect(bar_rect, bar_h / 2.0, bar_h / 2.0)
        painter.fillPath(path, QColor(15, 23, 42, 206))
        painter.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
        painter.drawPath(path)

        # 左侧状态圆点
        dot_color = HUD_STATE_COLORS.get(self._state) or QColor(148, 163, 184)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_color)
        dot_r = 4.5
        painter.drawEllipse(QPointF(bar_x + 18.0, bar_y + bar_h / 2.0), dot_r, dot_r)

        # 单行实时字幕文本
        text_rect = QRectF(bar_x + 30.0, bar_y, bar_w - 42.0, bar_h)
        painter.setPen(QColor(241, 245, 249, 245))
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            elided,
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
