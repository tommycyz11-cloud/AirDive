"""v3.15 Apple 极简风全屏框选聚焦覆盖层（支持多屏高 DPI 0px 精准坐标换算 + 1:1 高清局部截取）。

交互流程：
1. 右键悬浮墨雾球 → 点击「框选屏幕区域」唤起本覆盖层；
2. 全屏轻柔暗化，顶部浮现极简磨砂提示胶囊；拖动鼠标时框内完全透亮、边缘呈苹果风白黑双细线与 L 形角标 + 实时像素尺寸胶囊；
3. 松手后立即隐藏遮罩并 1:1 原分辨率截取选定区域 `PIL.Image`，回传 `(vx, vy, vw, vh)` 虚拟物理坐标与高清裁剪图；
4. 按 `Esc` 或右键随时取消。
"""

from __future__ import annotations

from typing import Optional, Tuple

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import QApplication, QWidget

from app.core.dpi import enum_monitors
from app.ui.hud_overlay import apply_capture_exclusion


def qt_global_rect_to_virtual_xywh(global_rect: QRect) -> Tuple[int, int, int, int]:
    """将 Qt 逻辑全局矩形精确换算为 Windows 物理虚拟桌面坐标 `(vx, vy, vw, vh)`。"""
    center = global_rect.center()
    scr = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
    if scr is None:
        return (global_rect.x(), global_rect.y(), max(1, global_rect.width()), max(1, global_rect.height()))

    sg = scr.geometry()
    dpr = float(scr.devicePixelRatio() or 1.0)
    monitors = enum_monitors()

    matched_mon = None
    best_score = 1e18
    for mon in monitors:
        exp_w = int(round(sg.width() * dpr))
        exp_h = int(round(sg.height() * dpr))
        size_err = abs(mon.width - exp_w) + abs(mon.height - exp_h)
        pos_err = abs(mon.left - int(round(sg.left() * dpr))) + abs(mon.top - int(round(sg.top() * dpr)))
        score = size_err * 3 + pos_err
        if score < best_score:
            best_score = score
            matched_mon = mon

    if matched_mon is not None:
        sx = matched_mon.width / max(1.0, float(sg.width()))
        sy = matched_mon.height / max(1.0, float(sg.height()))
        vx = int(round(matched_mon.left + (global_rect.left() - sg.left()) * sx))
        vy = int(round(matched_mon.top + (global_rect.top() - sg.top()) * sy))
        vw = max(1, int(round(global_rect.width() * sx)))
        vh = max(1, int(round(global_rect.height() * sy)))
        return (vx, vy, vw, vh)

    return (
        int(round(global_rect.left() * dpr)),
        int(round(global_rect.top() * dpr)),
        max(1, int(round(global_rect.width() * dpr))),
        max(1, int(round(global_rect.height() * dpr))),
    )


def grab_virtual_region_pil(rect_xywh: Tuple[int, int, int, int]) -> Optional[Image.Image]:
    """按物理虚拟桌面坐标 1:1 无损抓取局部区域截图（~12ms）。"""
    vx, vy, vw, vh = rect_xywh
    if vw < 4 or vh < 4:
        return None
    try:
        import mss  # type: ignore

        with mss.mss() as sct:
            raw = sct.grab({"left": int(vx), "top": int(vy), "width": int(vw), "height": int(vh)})
            return Image.frombytes("RGB", raw.size, raw.rgb)
    except Exception:
        return None


class RegionSelectorOverlay(QWidget):
    """全屏半透框选聚焦层（Apple 极简黑白灰风格 · 防自拍排除 · Esc/右键随时取消）。"""

    region_selected = Signal(object, object)  # ((vx, vy, vw, vh), PIL.Image)
    selection_cancelled = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._lang: str = "zh"
        self._dragging: bool = False
        self._start_local: Optional[QPoint] = None
        self._cur_local: Optional[QPoint] = None
        self._applied_hwnd: int = 0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def begin_selection(self, *, lang: str = "zh") -> None:
        self._lang = "en" if lang == "en" else "zh"
        self._dragging = False
        self._start_local = None
        self._cur_local = None

        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            self.setGeometry(scr.virtualGeometry())
        else:
            self.setGeometry(0, 0, 1920, 1080)

        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        hwnd = int(self.winId())
        if hwnd:
            apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd
        self.update()

    def _current_rect(self) -> Optional[QRect]:
        if self._start_local is None or self._cur_local is None:
            return None
        return QRect(self._start_local, self._cur_local).normalized()

    def set_preview_selection_for_qa(self, rect_local: QRect, *, lang: str = "zh") -> None:
        """供离屏视觉 QA 渲染框选进行中的高保真画面。"""
        self._lang = "en" if lang == "en" else "zh"
        self._dragging = True
        self._start_local = rect_local.topLeft()
        self._cur_local = rect_local.bottomRight()
        self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self._cancel()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self._cancel()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            pt = event.position().toPoint()
            self._dragging = True
            self._start_local = pt
            self._cur_local = pt
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging:
            self._cur_local = event.position().toPoint()
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._cur_local = event.position().toPoint()
            self._dragging = False
            sel = self._current_rect()
            if sel is None or sel.width() < 16 or sel.height() < 16:
                self._cancel()
                event.accept()
                return

            global_tl = self.mapToGlobal(sel.topLeft())
            global_rect = QRect(global_tl, sel.size())
            virt_xywh = qt_global_rect_to_virtual_xywh(global_rect)
            self.hide()
            QApplication.processEvents()
            # 等待 DWM 完全撤掉半透明遮罩层（25ms）再抓原图，确保 100% 纯净无灰雾！
            QTimer.singleShot(25, lambda r=virt_xywh: self._finalize_capture(r))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _finalize_capture(self, virt_xywh: Tuple[int, int, int, int]) -> None:
        crop = grab_virtual_region_pil(virt_xywh)
        if crop is None:
            self.selection_cancelled.emit()
            return
        self.region_selected.emit(virt_xywh, crop)

    def _cancel(self) -> None:
        self._dragging = False
        self._start_local = None
        self._cur_local = None
        self.hide()
        self.selection_cancelled.emit()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        sel = self._current_rect()

        # 1. 全屏轻暗遮罩（选区内完全镂空透亮，保持原画面 100% 锐利）
        scrim = QPainterPath()
        scrim.addRect(QRectF(0.0, 0.0, w, h))
        if sel is not None and sel.width() >= 4 and sel.height() >= 4:
            hole = QPainterPath()
            hole.addRoundedRect(QRectF(sel), 6.0, 6.0)
            scrim = scrim.subtracted(hole)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(12, 12, 14, 78))
        p.drawPath(scrim)

        # 2. 选区白黑双层极细边 + 苹果风 L 形四角标 + 像素尺寸胶囊
        if sel is not None and sel.width() >= 4 and sel.height() >= 4:
            sr = QRectF(sel)
            # 外炭墨对比细边（确保浅色白底网页上也清晰）
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(17, 17, 17, 190), 2.4))
            p.drawRoundedRect(sr, 6.0, 6.0)
            # 内纯白锐利主线
            p.setPen(QPen(QColor(255, 255, 255, 245), 1.4))
            p.drawRoundedRect(sr, 6.0, 6.0)

            # 四角精致 L 形高亮角标
            arm = min(14.0, sr.width() * 0.25, sr.height() * 0.25)
            p.setPen(QPen(QColor(255, 255, 255, 255), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            l, t, r, b = sr.left(), sr.top(), sr.right(), sr.bottom()
            for (x1, y1, xm, ym, x2, y2) in (
                (l, t + arm, l, t, l + arm, t),
                (r - arm, t, r, t, r, t + arm),
                (l, b - arm, l, b, l + arm, b),
                (r - arm, b, r, b, r, b - arm),
            ):
                p.drawLine(QPointF(x1, y1), QPointF(xm, ym))
                p.drawLine(QPointF(xm, ym), QPointF(x2, y2))

            # 右下角紧凑尺寸胶囊
            sz_txt = f"{sel.width()} × {sel.height()}"
            f_sz = QFont("Segoe UI", 8.5, QFont.Weight.DemiBold)
            p.setFont(f_sz)
            fm_s = QFontMetrics(f_sz)
            sw = fm_s.horizontalAdvance(sz_txt) + 16.0
            sh = 22.0
            sx = min(w - sw - 12.0, max(12.0, sr.right() - sw))
            sy = sr.bottom() + 8.0 if (sr.bottom() + sh + 12.0 <= h) else max(12.0, sr.top() - sh - 8.0)
            s_rect = QRectF(sx, sy, sw, sh)
            p.setPen(QPen(QColor(255, 255, 255, 65), 0.9))
            p.setBrush(QColor(17, 17, 17, 215))
            p.drawRoundedRect(s_rect, 11.0, 11.0)
            p.setPen(QColor("#FFFFFF"))
            p.drawText(s_rect, Qt.AlignmentFlag.AlignCenter, sz_txt)

        # 3. 顶部居中极简苹果风提示胶囊
        hint_txt = (
            "拖动鼠标框选重点区域 · 右键或 Esc 取消"
            if self._lang == "zh"
            else "Drag to select focus area · Right-click or Esc to cancel"
        )
        f_h = QFont("Microsoft YaHei UI", 9.5, QFont.Weight.DemiBold)
        p.setFont(f_h)
        fm_h = QFontMetrics(f_h)
        hw = fm_h.horizontalAdvance(hint_txt) + 28.0
        hh = 32.0
        hr = QRectF((w - hw) / 2.0, 22.0, hw, hh)
        p.setPen(QPen(QColor(0, 0, 0, 28), 1.0))
        p.setBrush(QColor(255, 255, 255, 245))
        p.drawRoundedRect(hr, hh / 2.0, hh / 2.0)
        p.setPen(QColor("#111111"))
        p.drawText(hr, Qt.AlignmentFlag.AlignCenter, hint_txt)
        p.end()
