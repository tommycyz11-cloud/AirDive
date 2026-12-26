"""v3.1 类 ChatGPT 悬浮光体球 UI（1:1 还原手绘设计草图与确认交互规格）。

状态流转（严格对齐草图）：
1. 【收起态（默认极简）】：
   - 桌面仅飘着：主光体球 + 紧贴右上角的 1 个迷你麦克风小圆点；
   - 单击主光球 或 单击右上角迷你小圆点 = 开关麦克风；
   - 拖动光球(>6px) = 自由移动位置；
   - 长按光球(≥380ms) = 光球向外膨胀出同心光环蓄力动效，随后平滑拉出对话/打字卡片。
2. 【展开态（圆角玻璃对话窗）】：
   - 光球连接在卡片左上角，且角色自动切换为「单击光球 = 收回对话窗」（不再误开关麦）；
   - 原光球右上角的迷你麦克风小圆点自动隐藏消失（disappear）；
   - 卡片内部：
     * 左侧主体：多行「输入」框（回车发送，Shift+Enter 换行，Esc 收回）；
     * 右上角：🔊「声音」（控制 AI 讲不讲话） + 🎤「麦克风」（接管开/关麦）；
     * 右下角：⚙「设置键」（在关闭键左侧，唤出客户端） + ×「关闭键」（最右下角，弹出确认关闭弹窗，支持“下次不再提示”）；
     * 底部动态区：平时完全隐藏，**仅在 AI 正在操控电脑（thinking/acting/paused/confirm）时**才优雅浮现「⏸ 暂停 / ⏹ 急停」。
"""

from __future__ import annotations

import math
import time
from typing import Optional

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.ui.hud_overlay import (
    apply_capture_exclusion,
    apply_click_through_styles,
    apply_topmost_tool_styles,
    virtual_rect_to_qt_global,
)

APP_DISPLAY_NAME = "Skydive 桌面助手"

# 各状态光球渐变色盘：(外晕色, 流动云1, 流动云2, 核心亮色)
_ORB_PALETTES = {
    "idle": (
        QColor(99, 102, 241, 95),
        QColor(79, 70, 229, 215),
        QColor(56, 189, 248, 200),
        QColor(224, 242, 254, 248),
    ),
    "listening": (
        QColor(34, 211, 238, 130),
        QColor(6, 182, 212, 235),
        QColor(99, 102, 241, 215),
        QColor(236, 254, 255, 255),
    ),
    "speaking": (
        QColor(192, 132, 252, 135),
        QColor(168, 85, 247, 235),
        QColor(236, 72, 153, 205),
        QColor(250, 245, 255, 255),
    ),
    "thinking": (
        QColor(124, 92, 255, 130),
        QColor(109, 40, 217, 235),
        QColor(56, 189, 248, 220),
        QColor(245, 243, 255, 255),
    ),
    "acting": (
        QColor(16, 185, 129, 130),
        QColor(5, 150, 105, 235),
        QColor(52, 211, 153, 225),
        QColor(236, 253, 245, 255),
    ),
    "paused": (
        QColor(245, 158, 11, 125),
        QColor(217, 119, 6, 225),
        QColor(251, 191, 36, 210),
        QColor(255, 251, 235, 245),
    ),
    "stopped": (
        QColor(239, 68, 68, 125),
        QColor(220, 38, 38, 225),
        QColor(248, 113, 113, 205),
        QColor(254, 242, 242, 245),
    ),
}


class CloseConfirmDialog(QDialog):
    """点击卡片右下角关闭键时的确认弹窗（支持“下次不再提示”）。"""

    def __init__(self, app_name: str = APP_DISPLAY_NAME, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self.setWindowTitle(f"关闭 {app_name}")
        self.setFixedWidth(330)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        card = QWidget(self)
        card.setObjectName("closeCard")
        card.setStyleSheet(
            """
            QWidget#closeCard {
                background-color: rgba(15, 23, 42, 246);
                border: 1px solid rgba(148, 163, 184, 0.32);
                border-radius: 16px;
            }
            QLabel {
                color: #F8FAFC;
                font-family: 'Microsoft YaHei UI';
                background: transparent;
            }
            QCheckBox {
                color: #CBD5E1;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                spacing: 8px;
            }
            QCheckBox::indicator {
                width: 15px;
                height: 15px;
                border-radius: 4px;
                border: 1.4px solid rgba(148, 163, 184, 0.70);
                background-color: rgba(30, 41, 59, 0.85);
            }
            QCheckBox::indicator:checked {
                border: 1.4px solid #818CF8;
                background-color: #6366F1;
            }
            QPushButton {
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                font-weight: 600;
                border-radius: 9px;
                padding: 7px 16px;
            }
            """
        )
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(20, 18, 20, 16)
        vbox.setSpacing(12)

        lbl_title = QLabel(f"即将关闭【{app_name}】")
        lbl_title.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC;")
        vbox.addWidget(lbl_title)

        lbl_sub = QLabel("关闭后将停止语音监听与桌面协助，可随时通过桌面图标重新打开。")
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet("font-size: 12px; color: #CBD5E1; line-height: 1.45;")
        vbox.addWidget(lbl_sub)

        self._chk_skip = QCheckBox("下次不再提示")
        vbox.addWidget(self._chk_skip)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch(1)

        btn_cancel = QPushButton("取消")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(148, 163, 184, 0.16);
                color: #E2E8F0;
                border: 1px solid rgba(148, 163, 184, 0.32);
            }
            QPushButton:hover { background-color: rgba(148, 163, 184, 0.28); }
            """
        )
        btn_cancel.clicked.connect(self.reject)

        btn_ok = QPushButton("确定")
        btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_ok.setStyleSheet(
            """
            QPushButton {
                background-color: #EF4444;
                color: #FFFFFF;
                border: none;
            }
            QPushButton:hover { background-color: #F87171; }
            """
        )
        btn_ok.clicked.connect(self.accept)

        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)
        vbox.addLayout(btn_row)
        outer.addWidget(card)

    @property
    def skip_next_time(self) -> bool:
        return self._chk_skip.isChecked()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        hwnd = int(self.winId())
        if hwnd and hwnd != self._applied_hwnd:
            apply_topmost_tool_styles(hwnd)
            apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd
        QTimer.singleShot(0, lambda: apply_capture_exclusion(int(self.winId())))


class OrbCommandInput(QPlainTextEdit):
    """圆角对话卡片内的极简多行输入框（回车发送，Shift+Enter 换行，Esc 收回光球）。"""

    submitted = Signal(str)
    escape_pressed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("输入指令，回车发送…")
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(64)
        self.setStyleSheet(
            """
            QPlainTextEdit {
                background-color: rgba(30, 41, 59, 0.72);
                color: #F8FAFC;
                border: 1px solid rgba(148, 163, 184, 0.24);
                border-radius: 12px;
                padding: 8px 10px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12.5px;
                selection-background-color: #6366F1;
            }
            QPlainTextEdit:focus {
                border: 1px solid rgba(124, 92, 255, 0.78);
                background-color: rgba(30, 41, 59, 0.90);
            }
            """
        )

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.clearFocus()
            self.escape_pressed.emit()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            text = self.toPlainText().strip()
            if text:
                self.clear()
                self.submitted.emit(text)
            return
        super().keyPressEvent(event)


class VectorBadgeButton(QPushButton):
    """极简精致手绘矢量圆钮：支持 speaker / mic / mini_mic / settings / close。"""

    def __init__(self, kind: str, size: int = 28, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._kind = kind
        self._active = True
        self._hovered = False
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0

        # 圆形磨砂底盘配色
        if self._kind in ("mic", "mini_mic") and self._active:
            bg = QColor(8, 145, 178, 238) if not self._hovered else QColor(6, 182, 212, 248)
            border = QColor(165, 243, 252, 230)
            fg = QColor(255, 255, 255)
        elif self._kind == "speaker" and self._active:
            bg = QColor(30, 41, 59, 215) if not self._hovered else QColor(51, 65, 85, 238)
            border = QColor(56, 189, 248, 165)
            fg = QColor(224, 242, 254)
        elif self._kind == "speaker" and not self._active:
            bg = QColor(30, 41, 59, 195) if not self._hovered else QColor(51, 65, 85, 225)
            border = QColor(239, 68, 68, 150)
            fg = QColor(148, 163, 184)
        elif self._kind == "close":
            bg = QColor(30, 41, 59, 195) if not self._hovered else QColor(220, 38, 38, 225)
            border = QColor(148, 163, 184, 110) if not self._hovered else QColor(248, 113, 113, 220)
            fg = QColor(203, 213, 225) if not self._hovered else QColor(255, 255, 255)
        else:
            bg = QColor(30, 41, 59, 205) if not self._hovered else QColor(51, 65, 85, 235)
            border = QColor(148, 163, 184, 125)
            fg = QColor(203, 213, 225) if not self._hovered else QColor(248, 250, 252)

        p.setBrush(bg)
        p.setPen(QPen(border, 1.1))
        p.drawEllipse(QRectF(1.1, 1.1, w - 2.2, h - 2.2))

        scale = w / 28.0
        pen = QPen(fg, 1.5 * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        if self._kind == "speaker":
            poly = QPainterPath()
            poly.moveTo(cx - 5.2 * scale, cy - 2.2 * scale)
            poly.lineTo(cx - 2.5 * scale, cy - 2.2 * scale)
            poly.lineTo(cx + 0.6 * scale, cy - 5.0 * scale)
            poly.lineTo(cx + 0.6 * scale, cy + 5.0 * scale)
            poly.lineTo(cx - 2.5 * scale, cy + 2.2 * scale)
            poly.lineTo(cx - 5.2 * scale, cy + 2.2 * scale)
            poly.closeSubpath()
            p.setBrush(fg)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawPath(poly)
            p.setBrush(Qt.BrushStyle.NoBrush)
            if self._active:
                p.setPen(QPen(QColor(56, 189, 248), 1.45 * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(QRectF(cx - 0.8 * scale, cy - 3.6 * scale, 5.2 * scale, 7.2 * scale), -45 * 16, 90 * 16)
                p.drawArc(QRectF(cx - 1.2 * scale, cy - 5.4 * scale, 8.2 * scale, 10.8 * scale), -45 * 16, 90 * 16)
            else:
                p.setPen(QPen(QColor(248, 113, 113), 1.5 * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx + 2.2 * scale, cy - 2.6 * scale), QPointF(cx + 6.0 * scale, cy + 2.6 * scale))
                p.drawLine(QPointF(cx + 6.0 * scale, cy - 2.6 * scale), QPointF(cx + 2.2 * scale, cy + 2.6 * scale))

        elif self._kind in ("mic", "mini_mic"):
            p.setBrush(fg if self._active else Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(QRectF(cx - 2.3 * scale, cy - 5.6 * scale, 4.6 * scale, 7.2 * scale), 2.3 * scale, 2.3 * scale)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(cx - 4.6 * scale, cy - 3.7 * scale, 9.2 * scale, 8.0 * scale), 190 * 16, 160 * 16)
            p.drawLine(QPointF(cx, cy + 4.3 * scale), QPointF(cx, cy + 6.2 * scale))
            p.drawLine(QPointF(cx - 2.5 * scale, cy + 6.2 * scale), QPointF(cx + 2.5 * scale, cy + 6.2 * scale))
            if not self._active:
                p.setPen(QPen(QColor(148, 163, 184, 195), 1.35 * scale, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(cx - 5.0 * scale, cy - 5.0 * scale), QPointF(cx + 5.0 * scale, cy + 5.0 * scale))

        elif self._kind == "settings":
            p.drawEllipse(QPointF(cx, cy), 2.1 * scale, 2.1 * scale)
            p.drawEllipse(QPointF(cx, cy), 4.6 * scale, 4.6 * scale)
            for i in range(6):
                a = i * math.pi / 3.0
                p.drawLine(
                    QPointF(cx + math.cos(a) * 4.5 * scale, cy + math.sin(a) * 4.5 * scale),
                    QPointF(cx + math.cos(a) * 6.4 * scale, cy + math.sin(a) * 6.4 * scale),
                )

        elif self._kind == "close":
            r = 4.2 * scale
            p.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            p.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))

        p.end()


class GlowingOrbWidget(QWidget):
    """类 ChatGPT 流动光体球：支持长按外扩同心光环动效（对齐草图）、单击区分收起/展开角色、拖拽与声波律动。"""

    clicked = Signal()
    long_pressed = Signal()
    drag_delta = Signal(QPoint)
    context_menu_requested = Signal(QPoint)

    LONG_PRESS_MS = 380

    def __init__(self, diameter: int = 104, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(diameter, diameter)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._state: str = "idle"
        self._mic_active: bool = False
        self._expanded_mode: bool = False
        self._phase: float = 0.0
        self._audio_level: float = 0.0
        self._smooth_level: float = 0.0
        self._hovered: bool = False

        self._pressing: bool = False
        self._press_global: Optional[QPoint] = None
        self._last_drag_global: Optional[QPoint] = None
        self._press_started_at: float = 0.0
        self._dragged: bool = False
        self._long_fired: bool = False

        self._long_timer = QTimer(self)
        self._long_timer.setSingleShot(True)
        self._long_timer.setInterval(self.LONG_PRESS_MS)
        self._long_timer.timeout.connect(self._on_long_press_timeout)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)
        self._anim_timer.timeout.connect(self._tick)
        self._anim_timer.start()
        self._update_tooltip()

    def set_expanded_mode(self, expanded: bool) -> None:
        self._expanded_mode = bool(expanded)
        self._update_tooltip()
        self.update()

    def _update_tooltip(self) -> None:
        if self._expanded_mode:
            self.setToolTip("单击光球：收回对话窗 | 拖动：移动位置")
        else:
            self.setToolTip("单击：开关麦克风 | 长按：展开对话打字窗 | 拖动：移动位置")

    def set_state(self, state: str) -> None:
        self._state = state if state in _ORB_PALETTES else "idle"
        self.update()

    def set_mic_active(self, active: bool) -> None:
        self._mic_active = bool(active)
        if active and self._state == "idle":
            self._state = "listening"
        elif not active and self._state == "listening":
            self._state = "idle"
        self.update()

    def set_audio_level(self, level: float) -> None:
        self._audio_level = max(0.0, min(1.0, float(level)))

    def _tick(self) -> None:
        self._smooth_level = self._smooth_level * 0.72 + self._audio_level * 0.28
        speed = 0.045 if self._state == "idle" else (0.11 + self._smooth_level * 0.16)
        self._phase = (self._phase + speed) % (2.0 * math.pi * 100.0)
        self.update()

    def _on_long_press_timeout(self) -> None:
        if self._pressing and not self._dragged and not self._expanded_mode:
            self._long_fired = True
            self.long_pressed.emit()
            self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.context_menu_requested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            cx, cy = self.width() / 2.0, self.height() / 2.0
            if math.hypot(event.position().x() - cx, event.position().y() - cy) <= self.width() * 0.42:
                self._pressing = True
                self._dragged = False
                self._long_fired = False
                self._press_global = event.globalPosition().toPoint()
                self._last_drag_global = self._press_global
                self._press_started_at = time.monotonic()
                if not self._expanded_mode:
                    self._long_timer.start()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._pressing and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            if not self._dragged and self._press_global is not None:
                if (cur - self._press_global).manhattanLength() > 6:
                    self._dragged = True
                    self._long_timer.stop()
            if self._dragged and self._last_drag_global is not None:
                delta = cur - self._last_drag_global
                self._last_drag_global = cur
                self.drag_delta.emit(delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._pressing:
            self._long_timer.stop()
            was_dragged = self._dragged
            was_long = self._long_fired
            self._pressing = False
            self._dragged = False
            self._long_fired = False
            self._press_global = None
            self._last_drag_global = None
            if not was_dragged and not was_long:
                self.clicked.emit()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        pal = _ORB_PALETTES.get(self._state, _ORB_PALETTES["idle"])
        c_aura, c_blob1, c_blob2, c_core = pal

        breath = 0.5 + 0.5 * math.sin(self._phase * 0.85)
        level_boost = self._smooth_level * 6.5
        press_shrink = -1.8 if (self._pressing and not self._dragged) else 0.0
        # 展开时锚在卡片左上角的光球略微收巧，收起态更饱满
        norm_r = 24.5 if self._expanded_mode else 28.5
        base_r = norm_r + breath * 1.8 + level_boost * 0.48 + press_shrink

        # 1. 柔和外层光晕
        aura_r = base_r + 14.0 + breath * 3.5 + level_boost * 0.9
        aura_grad = QRadialGradient(QPointF(cx, cy), aura_r)
        aura_col = QColor(c_aura)
        aura_col.setAlpha(min(220, int(c_aura.alpha() + self._smooth_level * 80 + (22 if self._hovered else 0))))
        aura_grad.setColorAt(0.0, aura_col)
        aura_mid = QColor(c_aura)
        aura_mid.setAlpha(int(aura_col.alpha() * 0.38))
        aura_grad.setColorAt(0.55, aura_mid)
        aura_grad.setColorAt(1.0, QColor(c_aura.red(), c_aura.green(), c_aura.blue(), 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(aura_grad)
        painter.drawEllipse(QPointF(cx, cy), aura_r, aura_r)

        # 2. 球体内部流动极光云
        painter.save()
        clip_path = QPainterPath()
        clip_path.addEllipse(QPointF(cx, cy), base_r, base_r)
        painter.setClipPath(clip_path)

        bg_grad = QRadialGradient(QPointF(cx - base_r * 0.2, cy - base_r * 0.25), base_r * 1.3)
        bg_grad.setColorAt(0.0, c_blob1)
        bg_grad.setColorAt(0.75, QColor(15, 23, 42, 238))
        bg_grad.setColorAt(1.0, QColor(9, 13, 28, 250))
        painter.setBrush(bg_grad)
        painter.drawEllipse(QPointF(cx, cy), base_r, base_r)

        orbit = base_r * (0.34 + self._smooth_level * 0.14)
        for col, speed_mul, angle_off, r_mul in (
            (c_blob1, 1.0, 0.0, 0.85),
            (c_blob2, -1.35, 2.1, 0.82),
            (c_core, 0.72, 4.2, 0.62),
        ):
            ang = self._phase * speed_mul + angle_off
            bx = cx + math.cos(ang) * orbit
            by = cy + math.sin(ang * 1.15) * orbit * 0.85
            br = base_r * (r_mul + self._smooth_level * 0.16)
            g = QRadialGradient(QPointF(bx, by), br)
            g.setColorAt(0.0, col)
            c_fade = QColor(col)
            c_fade.setAlpha(0)
            g.setColorAt(1.0, c_fade)
            painter.setBrush(g)
            painter.drawEllipse(QPointF(bx, by), br, br)

        spec = QRadialGradient(QPointF(cx - base_r * 0.30, cy - base_r * 0.36), base_r * 0.65)
        spec.setColorAt(0.0, QColor(255, 255, 255, 145))
        spec.setColorAt(0.5, QColor(255, 255, 255, 30))
        spec.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(spec)
        painter.drawEllipse(QPointF(cx - base_r * 0.25, cy - base_r * 0.30), base_r * 0.60, base_r * 0.48)
        painter.restore()

        # 3. 极柔和通透微光边缘
        ring_col = QColor(125, 211, 252, 115) if self._mic_active else QColor(255, 255, 255, 48)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(ring_col, 1.15 if self._mic_active else 0.9))
        painter.drawEllipse(QPointF(cx, cy), base_r, base_r)

        # 4. 草图左下方「长按 ──→」外扩同心光环动效（蓄力时从球体平滑涨出同心外环）
        if self._pressing and not self._dragged and not self._long_fired and not self._expanded_mode:
            held_ms = (time.monotonic() - self._press_started_at) * 1000.0
            if held_ms > 55:
                prog = min(1.0, (held_ms - 55.0) / float(self.LONG_PRESS_MS - 55.0))
                # 同心外扩光环
                expand_r = base_r + 3.0 + prog * 11.5
                outer_col = QColor(165, 243, 252, int(90 + 145 * prog))
                painter.setPen(QPen(outer_col, 1.8 + prog * 0.9))
                painter.drawEllipse(QPointF(cx, cy), expand_r, expand_r)
                # 细进度弧
                arc_rect = QRectF(cx - expand_r, cy - expand_r, expand_r * 2, expand_r * 2)
                painter.setPen(QPen(QColor(255, 255, 255, 235), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawArc(arc_rect, 90 * 16, -int(prog * 360 * 16))

        painter.end()


class OrbStatusPill(QWidget):
    """常驻在光体球正下方的极简实时动作胶囊（随时说清正在做什么，穿透鼠标且抓屏隐身）。"""

    _DOT_COLORS = {
        "idle": "#94A3B8",
        "listening": "#22D3EE",
        "speaking": "#C084FC",
        "thinking": "#818CF8",
        "acting": "#10B981",
        "paused": "#F59E0B",
        "stopped": "#EF4444",
    }

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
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

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._box = QWidget(self)
        self._box.setObjectName("statusPillBox")
        self._box.setStyleSheet(
            """
            QWidget#statusPillBox {
                background-color: rgba(15, 23, 42, 224);
                border: 1px solid rgba(148, 163, 184, 0.28);
                border-radius: 13px;
            }
            """
        )
        row = QHBoxLayout(self._box)
        row.setContentsMargins(10, 5, 11, 5)
        row.setSpacing(6)

        self._dot = QLabel("●")
        self._dot.setStyleSheet("color: #22D3EE; font-size: 9px; background: transparent;")
        self._lbl = QLabel("")
        self._lbl.setWordWrap(True)
        self._lbl.setMaximumWidth(235)
        self._lbl.setStyleSheet(
            "color: #F1F5F9; font-family: 'Microsoft YaHei UI'; font-size: 11.5px; font-weight: 500; background: transparent;"
        )
        row.addWidget(self._dot, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self._lbl, 1)
        outer.addWidget(self._box)

        self._auto_hide = QTimer(self)
        self._auto_hide.setSingleShot(True)
        self._auto_hide.timeout.connect(self.hide)

    def _ensure_native(self, force: bool = False) -> None:
        hwnd = int(self.winId())
        if hwnd and (force or hwnd != self._applied_hwnd):
            apply_click_through_styles(hwnd)
            apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_native(force=True)
        QTimer.singleShot(0, lambda: self._ensure_native(force=True))

    def set_status(self, state: str, text: str, anchor_center_x: int, anchor_bottom_y: int, auto_hide_ms: int = 0) -> None:
        clean = (text or "").strip()
        if not clean:
            self._auto_hide.stop()
            self.hide()
            return
        col = self._DOT_COLORS.get(state, "#94A3B8")
        self._dot.setStyleSheet(f"color: {col}; font-size: 9px; background: transparent;")
        self._lbl.setText(clean[:64])
        self._box.adjustSize()
        self.adjustSize()
        self.reposition_under(anchor_center_x, anchor_bottom_y)
        self.show()
        self._ensure_native(force=True)
        if auto_hide_ms > 0:
            self._auto_hide.start(auto_hide_ms)
        else:
            self._auto_hide.stop()

    def reposition_under(self, anchor_center_x: int, anchor_bottom_y: int) -> None:
        scr = QGuiApplication.screenAt(QPoint(anchor_center_x, anchor_bottom_y)) or QGuiApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else QRectF(0, 0, 1920, 1080).toRect()
        x = anchor_center_x - self.width() // 2
        y = anchor_bottom_y + 4
        if y + self.height() > avail.bottom() - 6:
            y = max(avail.top() + 6, anchor_bottom_y - 108 - self.height())
        x = max(avail.left() + 8, min(x, avail.right() - self.width() - 8))
        self.move(x, y)


class AnswerPopupCard(QWidget):
    """独立问答文字结果浮窗（用户提问或让 AI 查信息时单独展示清晰可读、可复制的完整回答）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(356)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        card = QWidget(self)
        card.setObjectName("answerCard")
        card.setStyleSheet(
            """
            QWidget#answerCard {
                background-color: rgba(15, 23, 42, 242);
                border: 1px solid rgba(124, 92, 255, 0.45);
                border-radius: 16px;
            }
            """
        )
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(14, 11, 12, 12)
        vbox.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)
        self._lbl_title = QLabel("💬 回答")
        self._lbl_title.setStyleSheet(
            "color: #A5B4FC; font-family: 'Microsoft YaHei UI'; font-size: 12.5px; font-weight: 700; background: transparent;"
        )
        hdr.addWidget(self._lbl_title)
        hdr.addStretch(1)

        btn_qss = """
            QPushButton {
                background-color: rgba(51, 65, 85, 0.72);
                color: #E2E8F0;
                border: 1px solid rgba(148, 163, 184, 0.25);
                border-radius: 7px;
                padding: 3px 9px;
                font-family: 'Microsoft YaHei UI';
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: rgba(71, 85, 105, 0.92); color: #FFFFFF; }
        """
        self._btn_copy = QPushButton("复制")
        self._btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_copy.setStyleSheet(btn_qss)
        self._btn_copy.clicked.connect(self._copy_text)
        hdr.addWidget(self._btn_copy)

        self._btn_close = QPushButton("×")
        self._btn_close.setFixedSize(24, 24)
        self._btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_close.setStyleSheet(btn_qss.replace("padding: 3px 9px;", "padding: 0px;"))
        self._btn_close.clicked.connect(self.hide)
        hdr.addWidget(self._btn_close)
        vbox.addLayout(hdr)

        self._body = QTextEdit()
        self._body.setReadOnly(True)
        self._body.setMinimumHeight(54)
        self._body.setMaximumHeight(220)
        self._body.setStyleSheet(
            """
            QTextEdit {
                background-color: rgba(30, 41, 59, 0.58);
                color: #F8FAFC;
                border: none;
                border-radius: 10px;
                padding: 8px 10px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12.5px;
                selection-background-color: #6366F1;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 4px 2px 4px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(148, 163, 184, 0.45);
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
            """
        )
        vbox.addWidget(self._body)
        outer.addWidget(card)

    def _ensure_native(self, force: bool = False) -> None:
        hwnd = int(self.winId())
        if hwnd and (force or hwnd != self._applied_hwnd):
            apply_topmost_tool_styles(hwnd)
            apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_native(force=True)
        QTimer.singleShot(0, lambda: self._ensure_native(force=True))

    def _copy_text(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._body.toPlainText())
        self._btn_copy.setText("已复制 ✓")
        QTimer.singleShot(1500, lambda: self._btn_copy.setText("复制"))

    def show_answer(self, title: str, text: str, anchor_top_left: QPoint) -> None:
        self._lbl_title.setText(title or "💬 回答")
        self._body.setPlainText((text or "").strip())
        # 显式按内容区宽度排版后再测高度，彻底避免首次弹窗文字被截断
        self._body.document().setTextWidth(306)
        doc_h = int(self._body.document().size().height()) + 34
        self._body.setFixedHeight(max(72, min(260, doc_h)))
        self.adjustSize()

        scr = QGuiApplication.screenAt(anchor_top_left) or QGuiApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else QRectF(0, 0, 1920, 1080).toRect()
        x = anchor_top_left.x() - self.width() + 90
        y = anchor_top_left.y() - self.height() - 14
        if y < avail.top() + 10:
            y = anchor_top_left.y() + 124
        x = max(avail.left() + 12, min(x, avail.right() - self.width() - 12))
        y = max(avail.top() + 12, min(y, avail.bottom() - self.height() - 12))
        self.move(x, y)
        self.show()
        self.raise_()
        self._ensure_native(force=True)


class OrbAssistantWindow(QWidget):
    """桌面悬浮光体球主窗口（v3.1 严格还原草图收起态与展开态）。"""

    command_submitted = Signal(str)
    mic_toggled = Signal()
    speaker_toggled = Signal(bool)
    pause_toggled = Signal(bool)
    emergency_stop_clicked = Signal()
    settings_requested = Signal()
    open_last_report_requested = Signal()
    close_requested = Signal()

    # 尺寸常量（确保收起与展开时左上角光球中心锚点丝滑衔接）
    ORB_CANVAS = 104
    CARD_W = 340
    CARD_H_IDLE = 108
    CARD_H_ACTING = 148

    def __init__(self, speaker_enabled: bool = True, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self._capture_excluded: bool = False

        self._state: str = "idle"
        self._mic_active: bool = False
        self._speaker_enabled: bool = bool(speaker_enabled)
        self._paused: bool = False
        self._drawer_open: bool = False
        self._ai_operating: bool = False
        self._card_drag_last: Optional[QPoint] = None

        self.setWindowTitle("SkydiveDesktopFloatingBar")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._build_ui()
        self._status_pill = OrbStatusPill()
        self._answer_card = AnswerPopupCard()
        self._apply_layout_geometry(keep_orb_anchor=False)
        self._position_default()

    def _build_ui(self) -> None:
        # ── 1. 展开态圆角玻璃对话卡片（位于光球右下方并与其融合衔接） ─────
        self._card = QWidget(self)
        self._card.setObjectName("dialogCard")
        self._card.setStyleSheet(
            """
            QWidget#dialogCard {
                background-color: rgba(15, 23, 42, 234);
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 20px;
            }
            """
        )
        card_vbox = QVBoxLayout(self._card)
        card_vbox.setContentsMargins(24, 12, 12, 12)
        card_vbox.setSpacing(8)

        # 上半主行：左侧「输入」框 + 右侧上下两组圆钮（右上：声音+麦克风；右下：设置+关闭）
        main_row = QHBoxLayout()
        main_row.setContentsMargins(0, 0, 0, 0)
        main_row.setSpacing(10)

        self._input = OrbCommandInput(self._card)
        self._input.submitted.connect(self._on_command_submitted)
        self._input.escape_pressed.connect(lambda: self.set_drawer_open(False))
        main_row.addWidget(self._input, 1)

        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(0)

        # 卡片右上角：声音 + 麦克风
        top_icons = QHBoxLayout()
        top_icons.setContentsMargins(0, 0, 0, 0)
        top_icons.setSpacing(7)
        self._btn_speaker = VectorBadgeButton("speaker", size=28, parent=self._card)
        self._btn_speaker.clicked.connect(self._toggle_speaker)
        self._btn_card_mic = VectorBadgeButton("mic", size=28, parent=self._card)
        self._btn_card_mic.clicked.connect(self.mic_toggled.emit)
        top_icons.addWidget(self._btn_speaker)
        top_icons.addWidget(self._btn_card_mic)
        right_col.addLayout(top_icons)

        right_col.addStretch(1)

        # 卡片右下角：设置键（左） + 关闭键（右）
        bot_icons = QHBoxLayout()
        bot_icons.setContentsMargins(0, 0, 0, 0)
        bot_icons.setSpacing(7)
        self._btn_settings = VectorBadgeButton("settings", size=28, parent=self._card)
        self._btn_settings.setToolTip("进入客户端与设置")
        self._btn_settings.clicked.connect(self.settings_requested.emit)
        self._btn_close = VectorBadgeButton("close", size=28, parent=self._card)
        self._btn_close.setToolTip(f"关闭 {APP_DISPLAY_NAME}")
        self._btn_close.clicked.connect(self.close_requested.emit)
        bot_icons.addWidget(self._btn_settings)
        bot_icons.addWidget(self._btn_close)
        right_col.addLayout(bot_icons)

        main_row.addLayout(right_col)
        card_vbox.addLayout(main_row)

        # 卡片底部动态条：平时隐藏，仅在 AI 正在操控电脑时浮现「暂停 / 急停」
        self._act_strip = QWidget(self._card)
        act_row = QHBoxLayout(self._act_strip)
        act_row.setContentsMargins(0, 2, 0, 0)
        act_row.setSpacing(8)

        self._lbl_act_hint = QLabel("⚡ 正在操控电脑")
        self._lbl_act_hint.setStyleSheet(
            "color: #6EE7B7; font-family: 'Microsoft YaHei UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
        )
        act_row.addWidget(self._lbl_act_hint)
        act_row.addStretch(1)

        self._btn_pause = QPushButton("⏸ 暂停")
        self._btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pause.setFixedHeight(26)
        self._btn_pause.clicked.connect(self._toggle_pause)
        self._refresh_pause_style()
        act_row.addWidget(self._btn_pause)

        self._btn_stop = QPushButton("⏹ 急停")
        self._btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_stop.setFixedHeight(26)
        self._btn_stop.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(239, 68, 68, 0.90);
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 0 11px;
                font-family: 'Microsoft YaHei UI';
                font-size: 11.5px;
                font-weight: 700;
            }
            QPushButton:hover { background-color: #F87171; }
            QPushButton:pressed { background-color: #DC2626; }
            """
        )
        self._btn_stop.clicked.connect(self.emergency_stop_clicked.emit)
        act_row.addWidget(self._btn_stop)

        self._act_strip.hide()
        card_vbox.addWidget(self._act_strip)
        self._card.hide()

        # ── 2. 主光体球（叠放在卡片左上角，始终在最顶层） ──────────────────
        self._orb = GlowingOrbWidget(diameter=self.ORB_CANVAS, parent=self)
        self._orb.clicked.connect(self._on_orb_clicked)
        self._orb.long_pressed.connect(self._on_orb_long_pressed)
        self._orb.drag_delta.connect(self._on_dragged)
        self._orb.context_menu_requested.connect(self._show_orb_context_menu)

        # ── 3. 收起态专属：紧贴光球右上角的 1 个迷你麦克风圆点（展开后 disappear）
        self._btn_mini_mic = VectorBadgeButton("mini_mic", size=22, parent=self)
        self._btn_mini_mic.clicked.connect(self.mic_toggled.emit)

        self._orb.raise_()
        self._btn_mini_mic.raise_()
        self._refresh_badges()

    def _apply_layout_geometry(self, keep_orb_anchor: bool = True) -> None:
        """精确排布收起态（纯净光球+右上小圆点）与展开态（光球衔接到圆角卡片左上角）。"""
        orb_global_before = self._orb.mapToGlobal(QPoint(0, 0)) if keep_orb_anchor else None

        if not self._drawer_open:
            # 收起态：只有光球 + 右上角小圆点
            self._card.hide()
            self._btn_mini_mic.show()
            self._orb.move(0, 6)
            self._btn_mini_mic.move(78, 8)
            self.setFixedSize(self.ORB_CANVAS + 4, self.ORB_CANVAS + 8)
        else:
            # 展开态：光球位于卡片左上角并轻度叠合，原右上小圆点彻底消失
            self._btn_mini_mic.hide()
            card_h = self.CARD_H_ACTING if self._ai_operating else self.CARD_H_IDLE
            self._act_strip.setVisible(self._ai_operating)
            card_x = 64
            card_y = 26
            self._orb.move(0, 0)
            self._card.setGeometry(card_x, card_y, self.CARD_W, card_h)
            self._card.show()
            self._orb.raise_()
            self.setFixedSize(card_x + self.CARD_W + 6, max(self.ORB_CANVAS, card_y + card_h + 6))

        if orb_global_before is not None:
            scr = self.screen() or QGuiApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else QGuiApplication.primaryScreen().availableGeometry()
            target_x = orb_global_before.x() - self._orb.x()
            target_y = orb_global_before.y() - self._orb.y()
            clamped_x = max(avail.left() + 8, min(target_x, avail.right() - self.width() - 8))
            clamped_y = max(avail.top() + 8, min(target_y, avail.bottom() - self.height() - 8))
            self.move(clamped_x, clamped_y)
        self._ensure_native_styles(force=True)

    def _position_default(self) -> None:
        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        x = avail.right() - self.width() - 32
        y = avail.bottom() - self.height() - 48
        self.move(max(avail.left() + 12, x), max(avail.top() + 12, y))

    # ── Win32 防自拍与置顶保障 ─────────────────────────────────────────────

    def _ensure_native_styles(self, force: bool = False) -> None:
        hwnd = int(self.winId())
        if hwnd and (force or hwnd != self._applied_hwnd):
            apply_topmost_tool_styles(hwnd)
            self._capture_excluded = apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_native_styles(force=True)
        QTimer.singleShot(0, lambda: self._ensure_native_styles(force=True))

    def nativeEvent(self, eventType, message):
        hwnd = int(self.internalWinId())
        if hwnd and hwnd != self._applied_hwnd:
            self._ensure_native_styles(force=True)
        return False, 0

    # ── 支持按住卡片空白区拖动整个窗口 ─────────────────────────────────────

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._drawer_open and event.button() == Qt.MouseButton.LeftButton:
            self._card_drag_last = event.globalPosition().toPoint()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._card_drag_last is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            self.move(self.pos() + (cur - self._card_drag_last))
            self._card_drag_last = cur
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._card_drag_last is not None:
            self._card_drag_last = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ── 公共状态与声波联动接口 ─────────────────────────────────────────────

    def is_keyboard_typing(self) -> bool:
        """用户正在卡片里打字时返回 True，语音引擎自动让位防冲突。"""
        if not self._drawer_open:
            return False
        return self._input.hasFocus() or bool(self._input.toPlainText().strip())

    def set_state(self, state: str, *, ai_operating: Optional[bool] = None) -> None:
        self._state = state
        orb_state = "listening" if (state == "idle" and self._mic_active) else state
        self._orb.set_state(orb_state)

        # 仅在 AI 正在操控电脑（thinking / acting / paused / confirm）时才在卡片底部显示 暂停/急停
        new_operating = (
            bool(ai_operating)
            if ai_operating is not None
            else (state in ("thinking", "acting", "paused", "confirm"))
        )
        operating_changed = new_operating != self._ai_operating
        self._ai_operating = new_operating

        if state == "paused":
            self._paused = True
            self._lbl_act_hint.setText("⏸ 已暂停（可输入纠偏或继续）")
            self._lbl_act_hint.setStyleSheet(
                "color: #FCD34D; font-family: 'Microsoft YaHei UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
            )
            self._input.setPlaceholderText("已暂停：输入纠偏指令回车续跑，或点下方继续…")
        elif state in ("thinking", "acting", "confirm"):
            self._paused = False
            self._lbl_act_hint.setText("⚡ 正在操控电脑")
            self._lbl_act_hint.setStyleSheet(
                "color: #6EE7B7; font-family: 'Microsoft YaHei UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
            )
            self._input.setPlaceholderText("随时插话纠偏…回车直接调整（输“停”中止）")
        else:
            self._paused = False
            self._input.setPlaceholderText("输入指令，回车发送…")

        self._refresh_pause_style()
        if operating_changed and self._drawer_open:
            self._apply_layout_geometry(keep_orb_anchor=True)

    def set_mic_active(self, active: bool) -> None:
        self._mic_active = bool(active)
        self._orb.set_mic_active(self._mic_active)
        self._refresh_badges()

    def set_speaker_enabled(self, enabled: bool) -> None:
        self._speaker_enabled = bool(enabled)
        self._refresh_badges()

    def set_audio_level(self, level: float) -> None:
        self._orb.set_audio_level(level)

    def set_drawer_open(self, open_now: bool) -> None:
        open_now = bool(open_now)
        if self._drawer_open == open_now:
            if open_now:
                self.activateWindow()
                self._input.setFocus()
            return
        self._drawer_open = open_now
        self._orb.set_expanded_mode(open_now)
        if not open_now:
            self._input.clearFocus()
        self._apply_layout_geometry(keep_orb_anchor=True)
        if open_now:
            self.raise_()
            self.activateWindow()
            self._input.setFocus()

    def dodge_point_virtual(self, vx: int, vy: int) -> bool:
        """若 AI 即将点击的物理坐标正好落在光球或卡片上，自动闪避到屏幕对侧。"""
        if not self.isVisible():
            return False
        target_qt, screen = virtual_rect_to_qt_global((vx - 16, vy - 16, 32, 32))
        if not self.frameGeometry().adjusted(-8, -8, 8, 8).intersects(target_qt):
            return False
        avail = screen.availableGeometry() if screen is not None else QGuiApplication.primaryScreen().availableGeometry()
        cur_cy = self.frameGeometry().center().y()
        x = max(avail.left() + 12, min(self.x(), avail.right() - self.width() - 12))
        new_y = (avail.top() + 18) if cur_cy >= avail.center().y() else (avail.bottom() - self.height() - 28)
        self.move(x, max(avail.top() + 12, new_y))
        return True

    # ── 核心角色切换交互（严格还原草图逻辑） ───────────────────────────────

    def _on_orb_clicked(self) -> None:
        if self._drawer_open:
            # 展开态：光球不再开关麦克风，单击直接收回对话窗！
            self.set_drawer_open(False)
        else:
            # 收起态：单击光球开关麦克风！
            self.mic_toggled.emit()

    def _on_orb_long_pressed(self) -> None:
        if not self._drawer_open:
            self.set_drawer_open(True)

    def _orb_anchor_bottom_center(self) -> tuple[int, int]:
        pt = self._orb.mapToGlobal(QPoint(self._orb.width() // 2, self._orb.height()))
        return pt.x(), pt.y() - 8

    def show_action_status(self, state: str, text: str, auto_hide_ms: int = 0) -> None:
        """在圆球正下方展示当前正在执行的具体动作（不再笼统写“执行”）。"""
        cx, by = self._orb_anchor_bottom_center()
        self._status_pill.set_status(state, text, cx, by, auto_hide_ms=auto_hide_ms)

    def show_answer_card(self, title: str, text: str) -> None:
        """遇到问答/信息查询时，在光球旁弹出独立清晰的可复制文字框。"""
        top_left = self._orb.mapToGlobal(QPoint(0, 0))
        self._answer_card.show_answer(title, text, top_left)

    def hide_answer_card(self) -> None:
        self._answer_card.hide()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if hasattr(self, "_status_pill") and self._status_pill.isVisible():
            cx, by = self._orb_anchor_bottom_center()
            self._status_pill.reposition_under(cx, by)

    def closeEvent(self, event) -> None:
        if hasattr(self, "_status_pill"):
            self._status_pill.close()
        if hasattr(self, "_answer_card"):
            self._answer_card.close()
        super().closeEvent(event)

    def _on_dragged(self, delta: QPoint) -> None:
        self.move(self.pos() + delta)

    def _toggle_speaker(self) -> None:
        self._speaker_enabled = not self._speaker_enabled
        self._refresh_badges()
        self.speaker_toggled.emit(self._speaker_enabled)

    def _on_command_submitted(self, text: str) -> None:
        self._input.clearFocus()
        self.command_submitted.emit(text)

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self._refresh_pause_style()
        self.pause_toggled.emit(self._paused)

    def _show_orb_context_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #0F172A;
                color: #F8FAFC;
                border: 1px solid rgba(148, 163, 184, 0.35);
                border-radius: 8px;
                padding: 4px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
            }
            QMenu::item { padding: 6px 14px; border-radius: 5px; }
            QMenu::item:selected { background-color: #334155; }
            """
        )
        act_type = QAction("⌨️ 收回对话窗" if self._drawer_open else "⌨️ 展开对话窗", menu)
        act_type.triggered.connect(lambda: self.set_drawer_open(not self._drawer_open))
        menu.addAction(act_type)

        act_cfg = QAction("⚙️ 进入客户端与设置", menu)
        act_cfg.triggered.connect(self.settings_requested.emit)
        menu.addAction(act_cfg)

        act_rep = QAction("📄 打开最近一次诊断报告", menu)
        act_rep.triggered.connect(self.open_last_report_requested.emit)
        menu.addAction(act_rep)

        menu.addSeparator()
        act_exit = QAction(f"✖️ 关闭 {APP_DISPLAY_NAME}", menu)
        act_exit.triggered.connect(self.close_requested.emit)
        menu.addAction(act_exit)
        menu.exec(global_pos)

    def _refresh_badges(self) -> None:
        self._btn_speaker.set_active(self._speaker_enabled)
        self._btn_speaker.setToolTip(
            "声音：AI 讲话已开启（点击静音）" if self._speaker_enabled else "声音：已静音（点击开启讲话）"
        )
        self._btn_card_mic.set_active(self._mic_active)
        self._btn_card_mic.setToolTip(
            "麦克风：已开启（点击关闭）" if self._mic_active else "麦克风：已关闭（点击开启）"
        )
        self._btn_mini_mic.set_active(self._mic_active)
        self._btn_mini_mic.setToolTip(
            "麦克风：已开启（点击关闭）" if self._mic_active else "麦克风：已关闭（点击开启）"
        )

    def _refresh_pause_style(self) -> None:
        if self._paused:
            self._btn_pause.setText("▶ 继续")
            self._btn_pause.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(245, 158, 11, 0.24);
                    color: #FCD34D;
                    border: 1px solid rgba(245, 158, 11, 0.55);
                    border-radius: 8px;
                    padding: 0 10px;
                    font-family: 'Microsoft YaHei UI';
                    font-size: 11.5px;
                    font-weight: 600;
                }
                QPushButton:hover { background-color: rgba(245, 158, 11, 0.36); }
                """
            )
        else:
            self._btn_pause.setText("⏸ 暂停")
            self._btn_pause.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(148, 163, 184, 0.16);
                    color: #E2E8F0;
                    border: 1px solid rgba(148, 163, 184, 0.32);
                    border-radius: 8px;
                    padding: 0 10px;
                    font-family: 'Microsoft YaHei UI';
                    font-size: 11.5px;
                    font-weight: 600;
                }
                QPushButton:hover { background-color: rgba(148, 163, 184, 0.28); }
                """
            )
