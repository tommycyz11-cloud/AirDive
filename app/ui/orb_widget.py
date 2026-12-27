"""v3.9 ChatGPT UI 极简风格单色墨雾语音球与悬浮对话窗（零 Emoji · Lucide 矢量图标库 · 1:1 保留草图交互）。

状态流转（严格对齐草图）：
1. 【收起态（默认极简）】：
   - 桌面仅飘着：ChatGPT 同款单色墨雾球 + 紧贴右上角的 1 个圆形 Lucide 麦克风小钮；
   - 单击主墨雾球 或 单击右上角迷你小钮 = 开关麦克风；
   - 拖动光球(>6px) = 自由移动位置；
   - 长按光球(≥380ms) = 外扩同心单色光环蓄力，平滑展开 ChatGPT 风格白色毛玻璃对话窗。
2. 【展开态（ChatGPT 极简圆角白卡）】：
   - 墨雾球连接在卡片左上角，单击变为「收回对话窗」；原右上迷你麦克风自动隐藏；
   - 卡片内部：
     * 左侧主体：ChatGPT 极简灰底多行「输入」框 + 右下角经典黑色圆底白上箭头发送钮；
     * 右上角：Lucide 矢量声音钮 + 麦克风钮；
     * 右下角：Lucide 矢量设置钮 + ChatGPT 黑圆白叉关闭钮；
     * 底部动态区：平时隐藏，仅 AI 正在操控电脑时浮现 Lucide 矢量「暂停 / 急停」。
"""

from __future__ import annotations

import math
import time
from typing import Optional

from PySide6.QtCore import (
    QEasingCurve,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
    QTextDocument,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from app.ui.animated_icons import AnimatedIconButton
from app.ui.hud_overlay import (
    apply_capture_exclusion,
    apply_click_through_styles,
    apply_topmost_tool_styles,
    virtual_rect_to_qt_global,
)
from app.ui.icons import get_icon, get_pixmap, get_qss_icon_url, paint_svg_icon, strip_ui_emoji
from app.ui.ink_mist_orb import InkMistOrbEngine
from app.ui.motion import (
    animate_window_appear,
    animate_window_dismiss,
    install_apple_click_transitions,
)
from app.ui.theme import ThemePalette, build_theme_palette, resolve_ui_lang, tr

APP_DISPLAY_NAME = "Skydive 桌面助手"


class CloseConfirmDialog(QDialog):
    """ChatGPT 极简白色确认关闭弹窗（支持“下次不再提示”，零 Emoji）。"""

    def __init__(self, app_name: str = APP_DISPLAY_NAME, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self.setWindowTitle(f"关闭 {app_name}")
        self.setFixedWidth(340)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        card = QWidget(self)
        card.setObjectName("closeCard")
        chk_url = get_qss_icon_url("check", color="#FFFFFF", size=11, stroke_width=2.6)
        card.setStyleSheet(
            f"""
            QWidget#closeCard {{
                background-color: #FFFFFF;
                border: 1px solid rgba(0, 0, 0, 0.10);
                border-radius: 18px;
            }}
            QLabel {{
                color: #111111;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                background: transparent;
            }}
            QCheckBox {{
                color: #6E6E73;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 12px;
                spacing: 8px;
            }}
            QCheckBox::indicator {{
                width: 15px;
                height: 15px;
                border-radius: 4px;
                border: 1.4px solid rgba(0, 0, 0, 0.25);
                background-color: #FFFFFF;
            }}
            QCheckBox::indicator:checked {{
                border: 1.4px solid #111111;
                background-color: #111111;
                image: url("{chk_url}");
            }}
            QPushButton {{
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 12px;
                font-weight: 600;
                border-radius: 15px;
                padding: 7px 18px;
            }}
            """
        )
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(20, 18, 20, 18)
        vbox.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        ico_lbl = QLabel()
        ico_lbl.setPixmap(get_pixmap("alert_triangle", color="#111111", size=18))
        lbl_title = QLabel(f"即将关闭【{app_name}】")
        lbl_title.setStyleSheet("font-size: 14px; font-weight: 700; color: #111111;")
        hdr.addWidget(ico_lbl)
        hdr.addWidget(lbl_title, 1)
        vbox.addLayout(hdr)

        lbl_sub = QLabel("关闭后将停止语音监听与桌面协助，可随时通过桌面图标重新打开。")
        lbl_sub.setWordWrap(True)
        lbl_sub.setStyleSheet("font-size: 12px; color: #6E6E73; line-height: 1.5;")
        vbox.addWidget(lbl_sub)

        self._chk_skip = QCheckBox("下次不再提示")
        vbox.addWidget(self._chk_skip)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        btn_cancel = QPushButton("取消")
        btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cancel.setStyleSheet(
            """
            QPushButton {
                background-color: #F4F4F5;
                color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.08);
            }
            QPushButton:hover { background-color: #E4E4E7; }
            """
        )
        btn_cancel.clicked.connect(self.reject)

        btn_ok = QPushButton("确定关闭")
        btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_ok.setStyleSheet(
            """
            QPushButton {
                background-color: #0C0C0D;
                color: #FFFFFF;
                border: none;
            }
            QPushButton:hover { background-color: #27272A; }
            """
        )
        btn_ok.clicked.connect(self.accept)

        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)
        vbox.addLayout(btn_row)
        outer.addWidget(card)
        install_apple_click_transitions(self)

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
        animate_window_appear(self, duration_ms=165, slide_dy=6)


class OrbCommandInput(QPlainTextEdit):
    """ChatGPT 风格浅灰柔圆角输入框（回车发送，Shift+Enter 换行，Esc 收回）。"""

    submitted = Signal(str)
    escape_pressed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("给助手发消息，回车发送…")
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(60)
        self.setStyleSheet(
            """
            QPlainTextEdit {
                background-color: #F5F5F7;
                color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.06);
                border-radius: 14px;
                padding: 7px 34px 7px 11px;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 12.5px;
                selection-background-color: #111111;
                selection-color: #FFFFFF;
            }
            QPlainTextEdit:focus {
                border: 1px solid rgba(0, 0, 0, 0.22);
                background-color: #FFFFFF;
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
    """ChatGPT / Apple 风格矢量圆钮（60fps 平滑悬停色阶过渡 + 按压微缩回弹微动效）。"""

    def __init__(self, kind: str, size: int = 30, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._kind = kind
        self._active = True
        self._hovered = False
        self._pressed = False
        self._hover_t: float = 0.0
        self._click_t: float = 1.0
        self._scale: float = 1.0
        self._scale_vel: float = 0.0
        self._last_ts: float = time.monotonic()

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._tick_anim)

        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _wake_anim(self) -> None:
        self._last_ts = time.monotonic()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._scale_vel += 1.4
        self._wake_anim()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self._wake_anim()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._pressed = False
        self._wake_anim()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self._click_t = 0.0
            self._wake_anim()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._pressed:
            self._pressed = False
            self._scale_vel += 1.6
            self._wake_anim()
        super().mouseReleaseEvent(event)

    def _tick_anim(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.05, now - self._last_ts))
        self._last_ts = now

        target_h = 1.0 if self._hovered else 0.0
        self._hover_t += (target_h - self._hover_t) * min(1.0, dt * 16.0)
        if self._click_t < 1.0:
            self._click_t = min(1.0, self._click_t + dt / 0.36)

        target_sc = 0.89 if self._pressed else (1.03 if self._hovered else 1.0)
        force = (target_sc - self._scale) * 320.0
        self._scale_vel += (force - self._scale_vel * 22.0) * dt
        self._scale = max(0.84, min(1.08, self._scale + self._scale_vel * dt))

        if (
            abs(self._hover_t - target_h) < 0.01
            and self._click_t >= 0.995
            and abs(self._scale - target_sc) < 0.003
            and abs(self._scale_vel) < 0.02
        ):
            self._hover_t = target_h
            self._click_t = 1.0
            self._scale = target_sc
            self._scale_vel = 0.0
            self._anim_timer.stop()
        self.update()

    @staticmethod
    def _mix_col(c1: QColor, c2: QColor, t: float) -> QColor:
        k = max(0.0, min(1.0, float(t)))
        return QColor(
            int(round(c1.red() + (c2.red() - c1.red()) * k)),
            int(round(c1.green() + (c2.green() - c1.green()) * k)),
            int(round(c1.blue() + (c2.blue() - c1.blue()) * k)),
            int(round(c1.alpha() + (c2.alpha() - c1.alpha()) * k)),
        )

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        w, h = float(self.width()), float(self.height())
        ht = self._hover_t

        # ChatGPT 经典白/黑单色磨砂圆钮配色（平滑插值，无生硬跳色）
        if self._kind in ("mic", "mini_mic") and self._active:
            bg = self._mix_col(QColor(12, 12, 13, 246), QColor(42, 42, 46, 252), ht)
            border = QColor(0, 0, 0, 36)
            ico_name = "mic"
            ico_color = "#FFFFFF"
        elif self._kind in ("mic", "mini_mic") and not self._active:
            bg = self._mix_col(QColor(255, 255, 255, 242), QColor(242, 242, 244, 252), ht)
            border = self._mix_col(QColor(0, 0, 0, 28), QColor(0, 0, 0, 54), ht)
            ico_name = "mic_off"
            ico_color = "#111111" if ht > 0.5 else "#6E6E73"
        elif self._kind == "speaker" and self._active:
            bg = self._mix_col(QColor(255, 255, 255, 244), QColor(242, 242, 244, 252), ht)
            border = QColor(0, 0, 0, 26)
            ico_name = "volume_2"
            ico_color = "#111111"
        elif self._kind == "speaker" and not self._active:
            bg = self._mix_col(QColor(247, 247, 248, 242), QColor(236, 236, 239, 252), ht)
            border = QColor(0, 0, 0, 22)
            ico_name = "volume_x"
            ico_color = "#9A9AA0"
        elif self._kind == "close":
            bg = self._mix_col(QColor(12, 12, 13, 245), QColor(52, 52, 56, 250), ht)
            border = QColor(0, 0, 0, 20)
            ico_name = "x"
            ico_color = "#FFFFFF"
        elif self._kind == "send":
            bg = self._mix_col(QColor(12, 12, 13, 245), QColor(48, 48, 52, 252), ht)
            border = QColor(0, 0, 0, 0)
            ico_name = "arrow_up"
            ico_color = "#FFFFFF"
        elif self._kind == "resume":
            bg = self._mix_col(QColor(12, 12, 13, 248), QColor(46, 46, 50, 252), ht)
            border = QColor(255, 255, 255, 42)
            ico_name = "play"
            ico_color = "#FFFFFF"
        else:
            bg = self._mix_col(QColor(255, 255, 255, 244), QColor(242, 242, 244, 252), ht)
            border = QColor(0, 0, 0, 26)
            ico_name = "settings"
            ico_color = "#111111"

        p.save()
        p.translate(w / 2.0, h / 2.0)
        p.scale(self._scale, self._scale)
        p.translate(-w / 2.0, -h / 2.0)

        # 轻微底部柔影增强桌面浅色/深色壁纸上的清晰层次
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 22))
        p.drawEllipse(QRectF(1.5, 2.2, w - 3.0, h - 3.0))

        p.setBrush(bg)
        p.setPen(QPen(border, 1.0) if border.alpha() > 0 else Qt.PenStyle.NoPen)
        p.drawEllipse(QRectF(1.5, 1.5, w - 3.0, h - 3.0))

        ico_sz = max(11.0, w * 0.48)
        ix = (w - ico_sz) / 2.0
        iy = (h - ico_sz) / 2.0
        cw = math.sin(self._click_t * math.pi) if self._click_t < 1.0 else 0.0
        ease_c = (1.0 - (1.0 - self._click_t) ** 3) if self._click_t < 1.0 else 0.0
        p.save()
        p.translate(w / 2.0, h / 2.0)
        if self._kind == "settings":
            p.rotate(ht * 42.0 + ease_c * 120.0)
        elif self._kind == "close":
            p.rotate(ht * 90.0 + ease_c * 90.0)
        elif self._kind == "send":
            p.translate(0.0, -ht * 1.4 - cw * 2.2)
        elif self._kind == "resume":
            # 播放三角略向右偏 1px 达到真正光学居中，悬停/点击轻盈右推
            p.translate(1.0 + ht * 1.4 + cw * 1.8, 0.0)
        elif self._kind in ("mic", "mini_mic", "speaker"):
            p.translate(0.0, -ht * 0.8 - cw * 1.6)
        p.translate(-w / 2.0, -h / 2.0)
        paint_svg_icon(p, ico_name, QRectF(ix, iy, ico_sz, ico_sz), color=ico_color, stroke_width=2.0)
        p.restore()
        p.restore()
        p.end()


class GlowingOrbWidget(QWidget):
    """ChatGPT Voice Mode 同款单色墨雾语音球（结合 HTML 随机流动与参考视频 4 态真实变化）。"""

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
        self._audio_level: float = 0.0
        self._hovered: bool = False

        self._engine = InkMistOrbEngine(resolution=84)
        self._last_tick: float = time.monotonic()
        self._orb_img: Optional[QImage] = None
        self._cur_scale: float = 1.0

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

        # 首帧立即可绘
        self._orb_img, self._cur_scale = self._engine.step(0.033, "idle", 0.0)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(33)  # ~30fps，单帧 NumPy 仅 ~1.4ms，极低 CPU
        self._anim_timer.timeout.connect(self._tick)
        self._anim_timer.start()
        self._update_tooltip()

    def set_expanded_mode(self, expanded: bool) -> None:
        self._expanded_mode = bool(expanded)
        self._update_tooltip()
        self.update()

    def _update_tooltip(self) -> None:
        if self._expanded_mode:
            self.setToolTip("单击墨雾球：收回对话窗 | 拖动：移动位置")
        else:
            self.setToolTip("单击：开关麦克风 | 长按：展开对话打字窗 | 拖动：移动位置")

    def set_state(self, state: str) -> None:
        valid = ("idle", "listening", "speaking", "thinking", "acting", "paused", "stopped")
        self._state = state if state in valid else "idle"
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
        now = time.monotonic()
        dt = now - self._last_tick
        self._last_tick = now
        self._orb_img, self._cur_scale = self._engine.step(dt, self._state, self._audio_level)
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
            if math.hypot(event.position().x() - cx, event.position().y() - cy) <= self.width() * 0.44:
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
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        press_shrink = -2.0 if (self._pressing and not self._dragged) else 0.0
        # 展开态球体精准嵌在左端 60x60 同心圆托槽内（半径 23.5px 留 6.5px 均匀留白，彻底告别“硬粘角落”）
        base_r = (23.5 if self._expanded_mode else 28.5) * self._cur_scale + press_shrink
        base_r = max(16.0, min(self.width() * 0.43, base_r))

        # 1. 克制的单色柔和环境阴影（展开态内嵌在托槽时阴影更轻更服帖，确保无缝融合感）
        shadow_r = min(self.width() * 0.49, base_r + (6.5 if self._expanded_mode else 10.5) + (1.8 if self._hovered else 0.0))
        sh_grad = QRadialGradient(QPointF(cx, cy + (1.8 if self._expanded_mode else 3.0)), shadow_r)
        base_sh = 28 if self._expanded_mode else 42
        sh_alpha = int(base_sh + self._engine.level * 30 + (10 if self._hovered else 0))
        sh_grad.setColorAt(0.0, QColor(0, 0, 0, min(95, sh_alpha)))
        sh_grad.setColorAt(0.68, QColor(0, 0, 0, int(sh_alpha * 0.35)))
        sh_grad.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(sh_grad)
        painter.drawEllipse(QPointF(cx, cy + 3.0), shadow_r, shadow_r)

        # 2. 渲染真实单色墨雾着色器球面（严格圆形抗锯齿裁剪）
        if self._orb_img is not None:
            painter.save()
            clip = QPainterPath()
            clip.addEllipse(QPointF(cx, cy), base_r, base_r)
            painter.setClipPath(clip)
            dst = QRectF(cx - base_r, cy - base_r, base_r * 2.0, base_r * 2.0)
            painter.drawImage(dst, self._orb_img)
            painter.restore()

        # 3. 极细纯单色光学边线（全界面去彩色，纯粹苹果黑白灰高级感）
        if self._mic_active or self._state in ("acting", "thinking"):
            rim_col = QColor(17, 17, 17, 72)
            rim_w = 1.1
        else:
            rim_col = QColor(0, 0, 0, 30)
            rim_w = 0.9
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(rim_col, rim_w))
        painter.drawEllipse(QPointF(cx, cy), base_r, base_r)

        # 4. 长按蓄力外扩同心圆环动效（对齐手绘草图，单色炭墨极简风）
        if self._pressing and not self._dragged and not self._long_fired and not self._expanded_mode:
            held_ms = (time.monotonic() - self._press_started_at) * 1000.0
            if held_ms > 55:
                prog = min(1.0, (held_ms - 55.0) / float(self.LONG_PRESS_MS - 55.0))
                expand_r = base_r + 3.0 + prog * 11.0
                painter.setPen(QPen(QColor(17, 17, 17, int(45 + 90 * prog)), 1.4))
                painter.drawEllipse(QPointF(cx, cy), expand_r, expand_r)
                arc_rect = QRectF(cx - expand_r, cy - expand_r, expand_r * 2, expand_r * 2)
                painter.setPen(QPen(QColor(17, 17, 17, 235), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawArc(arc_rect, 90 * 16, -int(prog * 360 * 16))

        painter.end()


class _PillStatusIcon(QWidget):
    """苹果极简纯单色状态标志：
    - thinking：保持 8 瓣交替闪烁思考标志；
    - reconnecting / waiting / paused：动态「沙子漏下 → 平滑翻转 180° → 再漏下」极简黑白沙漏；
    - 其余状态：苹果细线条单色矢量图标（0 CPU 静止）。
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self._state: str = "idle"
        self._icon_name: str = "radio"
        self._color: str = "#111111"
        self._phase: float = 0.0
        self._hourglass_t: float = 0.0
        self._last_ts: float = time.monotonic()

        self._timer = QTimer(self)
        self._timer.setInterval(33)  # ~30fps 丝滑动画，静止态自动停止零 CPU
        self._timer.timeout.connect(self._tick)

    def set_mode(self, state: str, icon_name: str, color: str) -> None:
        self._state = state
        self._icon_name = icon_name
        self._color = color
        if state in ("thinking", "reconnecting", "waiting", "paused"):
            self._last_ts = time.monotonic()
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.005, min(0.06, now - self._last_ts))
        self._last_ts = now
        if self._state == "thinking":
            self._phase += dt * 4.6
        else:
            # 2.4 秒一周期：0.00~0.72 沙粒平稳漏落，0.72~1.00 优雅翻转 180° 无缝循环
            self._hourglass_t = (self._hourglass_t + dt / 2.4) % 1.0
        self.update()

    def _draw_animated_hourglass(self, p: QPainter, w: float, h: float) -> None:
        u = self._hourglass_t
        if u < 0.72:
            drain = u / 0.72  # 0.0 (满顶) -> 1.0 (漏完到底)
            angle_deg = 0.0
            dripping = True
        else:
            flip_u = (u - 0.72) / 0.28
            # InOutCubic 苹果顺滑翻转曲线
            ease = 4 * flip_u ** 3 if flip_u < 0.5 else 1.0 - ((-2 * flip_u + 2) ** 3) / 2.0
            drain = 1.0
            angle_deg = 180.0 * ease
            dripping = False

        cx, cy = w / 2.0, h / 2.0
        p.save()
        p.translate(cx, cy)
        p.rotate(angle_deg)

        # 1. 上半部剩余沙量（随 drain 0->1 平滑下沉收缩）
        top_fill = max(0.0, 1.0 - drain)
        if top_fill > 0.04:
            # 沙漏内腔近似倒三角 (y: -4.8 .. -0.6, 半宽随高度线性收敛)
            h_sand = 4.0 * math.sqrt(top_fill)
            y_top = -0.6 - h_sand
            hw = 3.2 * (h_sand / 4.0)
            sand_top = QPainterPath()
            sand_top.moveTo(-hw, y_top)
            sand_top.lineTo(hw, y_top)
            sand_top.lineTo(0.0, -0.5)
            sand_top.closeSubpath()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(24, 24, 27, 215))
            p.drawPath(sand_top)

        # 2. 下半部堆积沙堆（随 drain 0->1 平滑隆起填满）
        bot_fill = min(1.0, drain)
        if bot_fill > 0.04:
            h_pile = 4.0 * math.sqrt(bot_fill)
            y_base = 4.8
            y_peak = y_base - h_pile
            hw_b = 3.3 * min(1.0, 0.35 + 0.65 * math.sqrt(bot_fill))
            sand_bot = QPainterPath()
            sand_bot.moveTo(-hw_b, y_base)
            sand_bot.lineTo(hw_b, y_base)
            sand_bot.lineTo(0.0, y_peak)
            sand_bot.closeSubpath()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(24, 24, 27, 215))
            p.drawPath(sand_bot)

        # 3. 正在漏下的极细流沙柱（带细微闪烁颗粒感）
        if dripping and top_fill > 0.05:
            y_stream_end = 4.7 - 3.8 * math.sqrt(bot_fill)
            if y_stream_end > -0.2:
                stream_a = int(155 + 75 * (0.5 + 0.5 * math.sin(u * 38.0)))
                p.setPen(QPen(QColor(24, 24, 27, stream_a), 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(QPointF(0.0, -0.3), QPointF(0.0, y_stream_end))

        # 4. 苹果极简细线沙漏玻璃外框 + 上下短横盖（纯单色 #111111）
        outline_pen = QPen(QColor(17, 17, 17, 235), 1.25, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(outline_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # 上下帽线
        p.drawLine(QPointF(-4.3, -5.2), QPointF(4.3, -5.2))
        p.drawLine(QPointF(-4.3, 5.2), QPointF(4.3, 5.2))
        # 优雅腰身曲线
        glass = QPainterPath()
        glass.moveTo(-3.6, -5.2)
        glass.cubicTo(-3.6, -2.1, -0.7, -1.1, -0.6, 0.0)
        glass.cubicTo(-0.7, 1.1, -3.6, 2.1, -3.6, 5.2)
        glass.moveTo(3.6, -5.2)
        glass.cubicTo(3.6, -2.1, 0.7, -1.1, 0.6, 0.0)
        glass.cubicTo(0.7, 1.1, 3.6, 2.1, 3.6, 5.2)
        p.drawPath(glass)
        p.restore()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        cx, cy = w / 2.0, h / 2.0

        if self._state == "thinking":
            # 保持 8 瓣 Apple/ChatGPT 交替闪烁思考标志
            n_spokes = 8
            r_in = 2.7
            r_out = 6.1
            for i in range(n_spokes):
                ang = (i / float(n_spokes)) * (2.0 * math.pi) - math.pi / 2.0
                alt_wave = 0.5 + 0.5 * math.sin(self._phase * 1.45 + (math.pi if (i % 2 == 1) else 0.0))
                chase = 0.5 + 0.5 * math.cos(ang - self._phase * 1.15)
                bright = max(0.0, min(1.0, 0.58 * alt_wave + 0.42 * (chase ** 1.6)))
                alpha = int(38 + 212 * bright)
                pen = QPen(QColor(17, 17, 17, alpha), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawLine(
                    QPointF(cx + math.cos(ang) * r_in, cy + math.sin(ang) * r_in),
                    QPointF(cx + math.cos(ang) * r_out, cy + math.sin(ang) * r_out),
                )
        elif self._state in ("reconnecting", "waiting", "paused"):
            self._draw_animated_hourglass(p, w, h)
        else:
            paint_svg_icon(p, self._icon_name, QRectF(1.2, 1.2, w - 2.4, h - 2.4), color=self._color, stroke_width=1.75)
        p.end()


class OrbStatusPill(QWidget):
    """始终正居中于墨雾球正下方的苹果极简单色胶囊（精确贴字 · 居中 · 思考闪烁 · 等待翻转沙漏）。"""

    _STATE_META = {
        "idle": ("radio", "#6E6E73"),
        "ready": ("check", "#111111"),
        "focus": ("crop", "#111111"),
        "listening": ("mic", "#111111"),
        "speaking": ("volume_2", "#111111"),
        "thinking": ("loader", "#111111"),
        "acting": ("zap", "#111111"),
        "waiting": ("hourglass", "#111111"),
        "reconnecting": ("hourglass", "#111111"),
        "error": ("alert_triangle", "#111111"),
        "paused": ("hourglass", "#52525B"),
        "stopped": ("square", "#111111"),
    }

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self._font = QFont("Microsoft YaHei UI", 9)
        self._font.setWeight(QFont.Weight.Medium)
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
        outer.setContentsMargins(4, 4, 4, 4)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._box = QWidget(self)
        self._box.setObjectName("statusPillBox")
        self._box.setStyleSheet(
            """
            QWidget#statusPillBox {
                background-color: rgba(255, 255, 255, 244);
                border: 1px solid rgba(0, 0, 0, 0.09);
                border-radius: 13px;
            }
            """
        )
        row = QHBoxLayout(self._box)
        row.setContentsMargins(10, 5, 11, 5)
        row.setSpacing(6)
        row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._icon_widget = _PillStatusIcon(self._box)
        self._lbl = QLabel("", self._box)
        self._lbl.setFont(self._font)
        self._lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl.setStyleSheet("color: #111111; background: transparent;")
        row.addWidget(self._icon_widget, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self._lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self._box)

        self._auto_hide = QTimer(self)
        self._auto_hide.setSingleShot(True)
        self._auto_hide.timeout.connect(self.dismiss_smooth)
        self._theme: ThemePalette = build_theme_palette()

    def apply_theme(self, palette: ThemePalette) -> None:
        self._theme = palette
        self._font = QFont(palette.font_family, 9)
        self._font.setWeight(QFont.Weight.Medium)
        self._lbl.setFont(self._font)
        self._lbl.setStyleSheet(f"color: {palette.fg}; background: transparent;")
        self._box.setStyleSheet(
            f"""
            QWidget#statusPillBox {{
                background-color: {palette.orb_card_rgba};
                border: 1px solid {palette.border};
                border-radius: 13px;
            }}
            """
        )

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

    def dismiss_smooth(self) -> None:
        self._auto_hide.stop()
        self._icon_widget.set_mode("idle", "radio", "#6E6E73")
        animate_window_dismiss(self, duration_ms=130)

    def set_status(self, state: str, text: str, anchor_center_x: int, anchor_bottom_y: int, auto_hide_ms: int = 0) -> None:
        clean = strip_ui_emoji(text)
        if not clean:
            self.dismiss_smooth()
            return
        was_visible = self.isVisible() and float(self.windowOpacity()) > 0.2

        ico_name, col = self._STATE_META.get(state, ("radio", "#6E6E73"))
        self._icon_widget.set_mode(state, ico_name, col)

        shown = clean[:80]
        fm = QFontMetrics(self._font)
        max_txt_w = 232
        single_w = fm.horizontalAdvance(shown)
        if single_w <= max_txt_w:
            self._lbl.setWordWrap(False)
            txt_w = max(14, single_w + 2)
            txt_h = max(16, fm.height() + 1)
        else:
            self._lbl.setWordWrap(True)
            br = fm.boundingRect(QRect(0, 0, max_txt_w, 300), Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignCenter, shown)
            txt_w = min(max_txt_w, max(40, br.width() + 4))
            txt_h = max(18, br.height() + 2)

        self._lbl.setText(shown)
        self._lbl.setFixedSize(txt_w, txt_h)

        # 白色框框精确贴合文字长度，纯单色发丝边框，零多余空白！
        pill_w = 10 + 16 + 6 + txt_w + 11
        pill_h = max(28, txt_h + 10)
        rad = min(13, max(10, pill_h // 2 - 1))

        pal = self._theme
        border_css = pal.border_strong if state in ("reconnecting", "error", "stopped") else pal.border
        self._box.setStyleSheet(
            f"""
            QWidget#statusPillBox {{
                background-color: {pal.orb_card_rgba};
                border: 1px solid {border_css};
                border-radius: {rad}px;
            }}
            """
        )
        self._lbl.setStyleSheet(f"color: {pal.fg}; background: transparent;")
        self._box.setFixedSize(pill_w, pill_h)
        self.setFixedSize(pill_w + 8, pill_h + 8)

        self.reposition_under(anchor_center_x, anchor_bottom_y)
        self.show()
        self._ensure_native(force=True)
        if not was_visible:
            animate_window_appear(self, duration_ms=145, slide_dy=4)
        else:
            self.setWindowOpacity(1.0)
        if auto_hide_ms > 0:
            self._auto_hide.start(auto_hide_ms)
        else:
            self._auto_hide.stop()

    def reposition_under(self, anchor_center_x: int, anchor_bottom_y: int) -> None:
        scr = QGuiApplication.screenAt(QPoint(anchor_center_x, anchor_bottom_y)) or QGuiApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else QRectF(0, 0, 1920, 1080).toRect()
        x = int(round(anchor_center_x - self.width() / 2.0))
        y = anchor_bottom_y + 4
        if y + self.height() > avail.bottom() - 6:
            y = max(avail.top() + 6, anchor_bottom_y - 112 - self.height())
        x = max(avail.left() + 8, min(x, avail.right() - self.width() - 8))
        self.move(x, y)


class _AnswerDragStrip(QWidget):
    """回答大框顶部唯一可拖动区域：视觉保持极细 Apple 横条（30×3.2px），实际命中区放大到宽 136×24px 更好抓，鼠标靠近快速平滑变深。"""

    drag_delta = Signal(QPoint)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._drag_last: Optional[QPoint] = None
        self._in_hit_zone: bool = False
        self._pressed: bool = False
        self._hover_t: float = 0.0
        self._last_ts: float = time.monotonic()

        self.setFixedHeight(24)
        self.setMouseTracking(True)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._tick_hover)

    def _hit_rect(self) -> QRectF:
        # 实际命中区比 30×3.2 视觉横条大得多（136×24居中，且绝不侵入右上角 ×），轻松好点好拖
        hit_w = min(136.0, max(76.0, float(self.width()) - 86.0))
        hx = (float(self.width()) - hit_w) / 2.0
        return QRectF(hx, 0.0, hit_w, float(self.height()))

    def _wake(self) -> None:
        self._last_ts = time.monotonic()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def _tick_hover(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.05, now - self._last_ts))
        self._last_ts = now
        target = 1.0 if (self._in_hit_zone or self._pressed) else 0.0
        # 平滑但快的响应（~85ms 到位）
        self._hover_t += (target - self._hover_t) * min(1.0, dt * 26.0)
        if abs(self._hover_t - target) < 0.01:
            self._hover_t = target
            self._anim_timer.stop()
        self.update()

    def leaveEvent(self, event) -> None:
        if not self._pressed:
            self._in_hit_zone = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self._wake()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._hit_rect().contains(event.position()):
            self._drag_last = event.globalPosition().toPoint()
            self._pressed = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._wake()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_last is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            self.drag_delta.emit(cur - self._drag_last)
            self._drag_last = cur
            event.accept()
            return
        over = self._hit_rect().contains(event.position())
        if over != self._in_hit_zone:
            self._in_hit_zone = over
            self.setCursor(Qt.CursorShape.OpenHandCursor if over else Qt.CursorShape.ArrowCursor)
            self._wake()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_last is not None:
            self._drag_last = None
            self._pressed = False
            self._in_hit_zone = self._hit_rect().contains(event.position())
            self.setCursor(Qt.CursorShape.OpenHandCursor if self._in_hit_zone else Qt.CursorShape.ArrowCursor)
            self._wake()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # 视觉严格保持精巧 30×3.2px Apple 横条；悬停时快速平滑加深（38 -> 148，按住 195）
        gw, gh = 30.0, 3.2
        gx = (self.width() - gw) / 2.0
        gy = 9.5
        base_a = 38.0 + (157.0 if self._pressed else 110.0) * self._hover_t
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(17, 17, 17, int(round(base_a))))
        p.drawRoundedRect(QRectF(gx, gy, gw, gh), gh / 2.0, gh / 2.0)
        p.end()


class AnswerPopupCard(QWidget):
    """极简浅白偏灰独立文字结果框（仅顶部 Apple 横条可拖动 · 高度严格贴合文字行数 · 右上角单 × 关闭）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self._user_dragged_pos: Optional[QPoint] = None
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(346)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self._box = QWidget(self)
        self._box.setObjectName("answerSurface")
        self._box.setStyleSheet(
            """
            QWidget#answerSurface {
                background-color: rgba(246, 246, 248, 250);
                border: 1px solid rgba(0, 0, 0, 0.09);
                border-radius: 16px;
            }
            """
        )
        box_lay = QVBoxLayout(self._box)
        box_lay.setContentsMargins(0, 0, 0, 0)
        box_lay.setSpacing(0)

        self._drag_strip = _AnswerDragStrip(self._box)
        self._drag_strip.drag_delta.connect(self._on_drag_delta)
        box_lay.addWidget(self._drag_strip)

        self._body = QTextEdit(self._box)
        self._body.setReadOnly(True)
        self._body.setFrameShape(QTextEdit.Shape.NoFrame)
        self._body.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._body.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._body.setStyleSheet(
            """
            QTextEdit {
                background-color: transparent;
                color: #111111;
                border: none;
                padding: 0px 28px 10px 14px;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 13px;
                selection-background-color: #111111;
                selection-color: #FFFFFF;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 2px 3px 6px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(0, 0, 0, 0.16);
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
            """
        )
        box_lay.addWidget(self._body)

        # 右上角悬浮极简 × 关闭钮（纯单色苹果风，悬停顺滑旋转 90°）
        self._btn_close = AnimatedIconButton("", "x", icon_size=12, stroke_width=1.8, parent=self._box)
        self._btn_close.set_icon_colors(normal="#52525B", hover="#111111", disabled="#9A9AA0")
        self._btn_close.setFixedSize(22, 22)
        self._btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_close.setToolTip("关闭")
        self._btn_close.setStyleSheet(
            """
            QPushButton {
                background-color: transparent;
                border: none;
                border-radius: 11px;
                padding: 0px;
            }
            QPushButton:hover {
                background-color: rgba(0, 0, 0, 0.07);
            }
            """
        )
        self._btn_close.clicked.connect(self.dismiss_smooth)
        self._btn_close.raise_()

        outer.addWidget(self._box)
        self._theme: ThemePalette = build_theme_palette()
        install_apple_click_transitions(self)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._theme = palette
        self._box.setStyleSheet(
            f"""
            QWidget#answerSurface {{
                background-color: {palette.answer_card_rgba};
                border: 1px solid {palette.border};
                border-radius: 16px;
            }}
            """
        )
        self._body.setStyleSheet(
            f"""
            QTextEdit {{
                background-color: transparent;
                color: {palette.fg};
                border: none;
                padding: 0px 28px 10px 14px;
                font-family: '{palette.font_family}', 'Segoe UI';
                font-size: 13px;
                selection-background-color: {palette.accent};
                selection-color: {palette.accent_fg};
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 6px;
                margin: 2px 3px 6px 0;
            }}
            QScrollBar::handle:vertical {{
                background: {palette.border_strong};
                border-radius: 3px;
                min-height: 24px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
            """
        )
        self._btn_close.set_icon_colors(normal=palette.text_muted, hover=palette.fg, disabled=palette.text_muted)

    def _on_drag_delta(self, delta: QPoint) -> None:
        new_pos = self.pos() + delta
        self.move(new_pos)
        self._user_dragged_pos = QPoint(new_pos)

    def dismiss_smooth(self) -> None:
        animate_window_dismiss(self, duration_ms=125)

    def _sync_close_pos(self) -> None:
        self._btn_close.move(max(6, self._box.width() - 28), 5)
        self._btn_close.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_close_pos()

    def _ensure_native(self, force: bool = False) -> None:
        hwnd = int(self.winId())
        if hwnd and (force or hwnd != self._applied_hwnd):
            apply_topmost_tool_styles(hwnd)
            apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_close_pos()
        self._ensure_native(force=True)
        QTimer.singleShot(0, lambda: (self._sync_close_pos(), self._ensure_native(force=True)))

    def show_answer(self, title: str, text: str, anchor_top_left: QPoint) -> None:
        body_txt = strip_ui_emoji(text) or (text or "").strip()
        if not body_txt:
            return
        was_visible = self.isVisible() and float(self.windowOpacity()) > 0.2
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(13)
        self._body.setFont(font)
        self._body.document().setDefaultFont(font)
        self._body.document().setDocumentMargin(0.0)
        self._body.setPlainText(body_txt)
        # 用独立 QTextDocument 按精确视口宽（334 - 左14 - 右28 = 292px）测算真实换行高度，
        # 避免 QTextEdit 首次 show 前未布局 viewport 宽度覆写 doc.textWidth 导致底部多出空行！
        measure_doc = QTextDocument()
        measure_doc.setDefaultFont(font)
        measure_doc.setDocumentMargin(0.0)
        measure_doc.setPlainText(body_txt)
        measure_doc.setTextWidth(292.0)
        text_h = int(math.ceil(measure_doc.size().height()))
        body_h = max(28, min(260, text_h + 12))
        box_h = body_h + self._drag_strip.height()
        self._body.setFixedHeight(body_h)
        self._body.verticalScrollBar().setValue(0)
        self._box.setFixedHeight(box_h)
        self.setFixedHeight(box_h + 12)
        self._sync_close_pos()

        # 若用户此前手动拖过且窗口仍显示或记忆了位置，则尊重用户拖到的位置（仅做屏幕边界防出界）
        if self._user_dragged_pos is not None:
            scr = QGuiApplication.screenAt(self._user_dragged_pos) or QGuiApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else QRectF(0, 0, 1920, 1080).toRect()
            x = max(avail.left() + 12, min(self._user_dragged_pos.x(), avail.right() - self.width() - 12))
            y = max(avail.top() + 12, min(self._user_dragged_pos.y(), avail.bottom() - self.height() - 12))
        else:
            scr = QGuiApplication.screenAt(anchor_top_left) or QGuiApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else QRectF(0, 0, 1920, 1080).toRect()
            # 水平居中对齐墨雾球圆心（orb 中心在 anchor_top_left.x() + 54），默认在球正下方/上方展开
            x = anchor_top_left.x() + 54 - self.width() // 2
            y = anchor_top_left.y() - self.height() - 14
            if y < avail.top() + 10:
                y = anchor_top_left.y() + 114
            x = max(avail.left() + 12, min(x, avail.right() - self.width() - 12))
            y = max(avail.top() + 12, min(y, avail.bottom() - self.height() - 12))
        self.move(x, y)
        self.show()
        self.raise_()
        self._sync_close_pos()
        self._ensure_native(force=True)
        if not was_visible:
            animate_window_appear(self, duration_ms=175, slide_dy=6)
        else:
            self.setWindowOpacity(1.0)


class OrbAssistantWindow(QWidget):
    """ChatGPT 极简风悬浮墨雾球主窗口（完整保留草图收起态与展开态交互逻辑）。"""

    command_submitted = Signal(str)
    mic_toggled = Signal()
    speaker_toggled = Signal(bool)
    pause_toggled = Signal(bool)
    resume_requested = Signal()
    select_region_requested = Signal()
    clear_region_requested = Signal()
    emergency_stop_clicked = Signal()
    settings_requested = Signal()
    open_last_report_requested = Signal()
    close_requested = Signal()

    ORB_CANVAS = 108
    CARD_W = 350
    CARD_H_IDLE = 74
    CARD_H_ACTING = 108

    def __init__(self, speaker_enabled: bool = True, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self._capture_excluded: bool = False

        self._state: str = "idle"
        self._mic_active: bool = False
        self._speaker_enabled: bool = bool(speaker_enabled)
        self._paused: bool = False
        self._resume_available: bool = False
        self._has_focus_region: bool = False
        self._drawer_open: bool = False
        self._ai_operating: bool = False
        self._allow_real_close: bool = False
        self._card_drag_last: Optional[QPoint] = None
        self._theme: ThemePalette = build_theme_palette()
        self._ui_lang: str = "zh"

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
        # ── 1. 展开态一体灵动岛胶囊卡（窄白边 7px + 左端同心圆球槽 + 中间 60px 输入框 + 右侧 60×60 正方 2×2 键区）
        self._card = QWidget(self)
        self._card.setObjectName("dialogCard")
        self._card.setStyleSheet(
            """
            QWidget#dialogCard {
                background-color: rgba(255, 255, 255, 248);
                border: 1px solid rgba(0, 0, 0, 0.09);
                border-top-left-radius: 37px;
                border-bottom-left-radius: 37px;
                border-top-right-radius: 21px;
                border-bottom-right-radius: 21px;
            }
            """
        )
        card_vbox = QVBoxLayout(self._card)
        card_vbox.setContentsMargins(7, 7, 7, 7)
        card_vbox.setSpacing(6)

        main_row = QHBoxLayout()
        main_row.setContentsMargins(0, 0, 0, 0)
        main_row.setSpacing(7)

        # 左端同心圆柔光托槽（60×60px，让墨雾球自然嵌融在胶囊里，彻底告别“硬粘角落”的割裂感！）
        self._orb_cradle = QWidget(self._card)
        self._orb_cradle.setObjectName("orbCradle")
        self._orb_cradle.setFixedSize(60, 60)
        self._orb_cradle.setStyleSheet(
            """
            QWidget#orbCradle {
                background-color: #F3F3F5;
                border: 1px solid rgba(0, 0, 0, 0.05);
                border-radius: 30px;
            }
            """
        )
        main_row.addWidget(self._orb_cradle, 0, Qt.AlignmentFlag.AlignVCenter)

        # 中间输入框容器（60px 等高，内嵌 ChatGPT 黑圆白箭头发送按钮）
        input_wrap = QWidget(self._card)
        input_wrap.setStyleSheet("background: transparent;")
        input_wrap.setFixedHeight(60)
        self._input = OrbCommandInput(input_wrap)
        self._input.submitted.connect(self._on_command_submitted)
        self._input.escape_pressed.connect(lambda: self.set_drawer_open(False))

        self._btn_send = VectorBadgeButton("send", size=24, parent=input_wrap)
        self._btn_send.setToolTip("发送指令 (Enter)")
        self._btn_send.clicked.connect(self._submit_current_input)

        def _sync_input_geom() -> None:
            w_in = input_wrap.width()
            self._input.setGeometry(0, 0, w_in, 60)
            self._btn_send.move(max(4, w_in - 30), 30)

        input_wrap.resizeEvent = lambda ev: (_sync_input_geom(), QWidget.resizeEvent(input_wrap, ev))[1]
        main_row.addWidget(input_wrap, 1, Qt.AlignmentFlag.AlignVCenter)

        # 右侧紧致 60×60 正方形 2×2 四键布局（透明底无灰框，四角排布与输入框 60px 等高齐平）
        btn_square = QWidget(self._card)
        btn_square.setObjectName("btnSquareDock")
        btn_square.setFixedSize(60, 60)
        btn_square.setStyleSheet("QWidget#btnSquareDock { background-color: transparent; border: none; }")
        grid = QGridLayout(btn_square)
        grid.setContentsMargins(2, 2, 2, 2)
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(4)

        self._btn_speaker = VectorBadgeButton("speaker", size=26, parent=btn_square)
        self._btn_speaker.clicked.connect(self._toggle_speaker)
        self._btn_card_mic = VectorBadgeButton("mic", size=26, parent=btn_square)
        self._btn_card_mic.clicked.connect(self.mic_toggled.emit)
        self._btn_settings = VectorBadgeButton("settings", size=26, parent=btn_square)
        self._btn_settings.setToolTip("打开模型与语音设置")
        self._btn_settings.clicked.connect(self.settings_requested.emit)
        self._btn_close = VectorBadgeButton("close", size=26, parent=btn_square)
        self._btn_close.setToolTip(f"关闭 {APP_DISPLAY_NAME}")
        self._btn_close.clicked.connect(self.close_requested.emit)

        grid.addWidget(self._btn_speaker, 0, 0, Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self._btn_card_mic, 0, 1, Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self._btn_settings, 1, 0, Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self._btn_close, 1, 1, Qt.AlignmentFlag.AlignCenter)

        main_row.addWidget(btn_square, 0, Qt.AlignmentFlag.AlignVCenter)
        card_vbox.addLayout(main_row)

        # 卡片底部动态操控条：平时隐藏，仅 AI 正在操控电脑时浮现（Lucide 矢量图标）
        self._act_strip = QWidget(self._card)
        act_row = QHBoxLayout(self._act_strip)
        act_row.setContentsMargins(8, 2, 4, 0)
        act_row.setSpacing(6)

        self._act_ico = QLabel()
        self._act_ico.setPixmap(get_pixmap("zap", color="#111111", size=13))
        self._lbl_act_hint = QLabel("正在操控电脑")
        self._lbl_act_hint.setStyleSheet(
            "color: #111111; font-family: 'Microsoft YaHei UI', 'Segoe UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
        )
        act_row.addWidget(self._act_ico)
        act_row.addWidget(self._lbl_act_hint)
        act_row.addStretch(1)

        self._btn_pause = AnimatedIconButton("暂停", "pause", icon_size=12)
        self._btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pause.setFixedHeight(26)
        self._btn_pause.clicked.connect(self._toggle_pause)
        self._refresh_pause_style()
        act_row.addWidget(self._btn_pause)

        self._btn_stop = AnimatedIconButton("急停", "square", icon_size=11)
        self._btn_stop.set_icon_colors(normal="#FFFFFF", hover="#FFFFFF", disabled="#A1A1AA")
        self._btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_stop.setFixedHeight(26)
        self._btn_stop.setStyleSheet(
            """
            QPushButton {
                background-color: #0C0C0D;
                color: #FFFFFF;
                border: none;
                border-radius: 13px;
                padding: 0 11px;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 11.5px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #27272A; }
            QPushButton:pressed { background-color: #000000; }
            """
        )
        self._btn_stop.clicked.connect(self.emergency_stop_clicked.emit)
        act_row.addWidget(self._btn_stop)

        self._act_strip.hide()
        card_vbox.addWidget(self._act_strip)
        self._card.hide()

        # ── 2. 主单色墨雾语音球（叠放在卡片左上角，始终最顶层） ───────────
        self._orb = GlowingOrbWidget(diameter=self.ORB_CANVAS, parent=self)
        self._orb.clicked.connect(self._on_orb_clicked)
        self._orb.long_pressed.connect(self._on_orb_long_pressed)
        self._orb.drag_delta.connect(self._on_dragged)
        self._orb.context_menu_requested.connect(self._show_orb_context_menu)

        # ── 3. 收起态专属：右上角迷你麦克风 + 终止/暂停时右下角「继续」圆钮（展开后隐藏）
        self._btn_mini_mic = VectorBadgeButton("mini_mic", size=24, parent=self)
        self._btn_mini_mic.clicked.connect(self.mic_toggled.emit)

        self._btn_mini_resume = VectorBadgeButton("resume", size=24, parent=self)
        self._btn_mini_resume.setToolTip(tr("orb_tip_resume", self._ui_lang))
        self._btn_mini_resume.clicked.connect(self.resume_requested.emit)
        self._btn_mini_resume.hide()

        self._orb.raise_()
        self._btn_mini_mic.raise_()
        self._btn_mini_resume.raise_()
        self._refresh_badges()
        install_apple_click_transitions(self)

        # Apple / ChatGPT 风格展开卡片平滑淡入/滑出效果
        self._card_opacity = QGraphicsOpacityEffect(self._card)
        self._card_opacity.setOpacity(1.0)
        self._card.setGraphicsEffect(self._card_opacity)
        self._drawer_anim: Optional[QParallelAnimationGroup] = None

    def _submit_current_input(self) -> None:
        text = self._input.toPlainText().strip()
        if text:
            self._input.clear()
            self._on_command_submitted(text)

    def _apply_layout_geometry(self, keep_orb_anchor: bool = True, *, animate_drawer: bool = False) -> None:
        orb_global_before = self._orb.mapToGlobal(QPoint(self._orb.width() // 2, self._orb.height() // 2)) if keep_orb_anchor else None
        if getattr(self, "_drawer_anim", None) is not None:
            try:
                self._drawer_anim.stop()
            except Exception:
                pass
            self._drawer_anim = None

        if not self._drawer_open:
            self._card.hide()
            self._btn_mini_mic.show()
            self._orb.move(0, 6)
            self._btn_mini_mic.move(78, 8)
            self._btn_mini_resume.move(78, 78)
            self._btn_mini_resume.setVisible(self._resume_available)
            if self._resume_available:
                self._btn_mini_resume.raise_()
            self.setFixedSize(self.ORB_CANVAS + 4, self.ORB_CANVAS + 8)
        else:
            self._btn_mini_mic.hide()
            self._btn_mini_resume.hide()
            card_h = self.CARD_H_ACTING if self._ai_operating else self.CARD_H_IDLE
            self._act_strip.setVisible(self._ai_operating)
            # Apple 同心圆角铁律 (R_outer = R_inner + 7px 窄白边)：
            # 空闲态：左端 30+7=37px 贴合圆形球槽，右端 14+7=21px 贴合 60x60 正方四键坞！
            if self._ai_operating:
                rad_css = "border-radius: 22px;"
            else:
                rad_css = (
                    "border-top-left-radius: 37px; border-bottom-left-radius: 37px; "
                    "border-top-right-radius: 21px; border-bottom-right-radius: 21px;"
                )
            pal = self._theme
            self._card.setStyleSheet(
                f"""
                QWidget#dialogCard {{
                    background-color: {pal.orb_card_rgba};
                    border: 1px solid {pal.border};
                    {rad_css}
                }}
                """
            )
            # 墨雾球中心 (cx=54, cy=54) 严格对准卡片左端 60×60 同心托槽中心 (card_x + 37, card_y + 37)
            card_x = 17
            card_y = 17
            self._orb.move(0, 0)
            target_rect = QRect(card_x, card_y, self.CARD_W, card_h)
            self._card.setGeometry(target_rect)
            self._card.show()
            self._orb.raise_()
            self.setFixedSize(card_x + self.CARD_W + 8, max(self.ORB_CANVAS, card_y + card_h + 8))

            if animate_drawer:
                # Apple Dynamic Island 风格：白色胶囊从球体自身圆形轮廓顺滑向右生长展开！
                start_rect = QRect(card_x, card_y, 74, card_h)
                self._card.setGeometry(start_rect)
                self._card_opacity.setOpacity(0.0)
                grp = QParallelAnimationGroup(self)
                a_geo = QPropertyAnimation(self._card, b"geometry", grp)
                a_geo.setDuration(215)
                a_geo.setStartValue(start_rect)
                a_geo.setEndValue(target_rect)
                a_geo.setEasingCurve(QEasingCurve.Type.OutCubic)
                a_op = QPropertyAnimation(self._card_opacity, b"opacity", grp)
                a_op.setDuration(190)
                a_op.setStartValue(0.0)
                a_op.setEndValue(1.0)
                a_op.setEasingCurve(QEasingCurve.Type.OutCubic)
                grp.addAnimation(a_geo)
                grp.addAnimation(a_op)
                self._drawer_anim = grp
                grp.start()
            else:
                self._card_opacity.setOpacity(1.0)

        if orb_global_before is not None:
            scr = self.screen() or QGuiApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else QGuiApplication.primaryScreen().availableGeometry()
            orb_cx = self._orb.x() + self._orb.width() // 2
            orb_cy = self._orb.y() + self._orb.height() // 2
            target_x = orb_global_before.x() - orb_cx
            target_y = orb_global_before.y() - orb_cy
            clamped_x = max(avail.left() + 8, min(target_x, avail.right() - self.width() - 8))
            clamped_y = max(avail.top() + 2, min(target_y, avail.bottom() - self.height() - 8))
            self.move(clamped_x, clamped_y)
        self._ensure_native_styles(force=True)
        if hasattr(self, "_status_pill") and self._status_pill.isVisible():
            cx, by = self._orb_anchor_bottom_center()
            self._status_pill.reposition_under(cx, by)

    def _compute_top_center_pos(self) -> Optional[QPoint]:
        """计算屏幕正上方居中、紧贴笔记本摄像头正下方的位置（确保墨雾球圆心精准居中且不裁剪顶部阴影/迷你麦）。"""
        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return None
        avail = scr.availableGeometry()
        orb_cx_local = self._orb.x() + self._orb.width() // 2
        x = avail.left() + (avail.width() // 2) - orb_cx_local
        y = avail.top() + 2
        return QPoint(
            max(avail.left() + 8, min(x, avail.right() - self.width() - 8)),
            max(avail.top() + 2, y),
        )

    def _position_default(self) -> None:
        pos = self._compute_top_center_pos()
        if pos is not None:
            self.move(pos)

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
        if not self._drawer_open:
            return False
        return self._input.hasFocus() or bool(self._input.toPlainText().strip())

    def set_state(self, state: str, *, ai_operating: Optional[bool] = None) -> None:
        self._state = state
        orb_state = "listening" if (state == "idle" and self._mic_active) else state
        self._orb.set_state(orb_state)

        new_operating = (
            bool(ai_operating)
            if ai_operating is not None
            else (state in ("thinking", "acting", "paused", "confirm"))
        )
        operating_changed = new_operating != self._ai_operating
        self._ai_operating = new_operating

        if state == "paused":
            self._paused = True
            self._act_ico.setPixmap(get_pixmap("pause", color="#52525B", size=13))
            self._lbl_act_hint.setText("已暂停（可输入纠偏或继续）")
            self._lbl_act_hint.setStyleSheet(
                "color: #52525B; font-family: 'Microsoft YaHei UI', 'Segoe UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
            )
            self._input.setPlaceholderText("已暂停：输入纠偏回车续跑，或点继续…")
        elif state in ("thinking", "acting", "confirm"):
            self._paused = False
            self._act_ico.setPixmap(get_pixmap("zap", color=self._theme.fg, size=13))
            self._lbl_act_hint.setText(tr("orb_acting", self._ui_lang))
            self._lbl_act_hint.setStyleSheet(
                f"color: {self._theme.fg}; font-family: '{self._theme.font_family}', 'Segoe UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
            )
            self._input.setPlaceholderText(tr("orb_input_acting_ph", self._ui_lang))
        else:
            self._paused = False
            self._input.setPlaceholderText(tr("orb_input_ph", self._ui_lang))

        self._refresh_pause_style()
        if operating_changed and self._drawer_open:
            self._apply_layout_geometry(keep_orb_anchor=True)

    def set_mic_active(self, active: bool) -> None:
        self._mic_active = bool(active)
        self._orb.set_mic_active(self._mic_active)
        self._refresh_badges()

    def set_resume_available(self, available: bool) -> None:
        """任务中止或暂停时在圆球右下角弹出极简「继续」圆钮；续跑、完成或新任务启动后自动收起。"""
        avail = bool(available)
        was = self._resume_available
        self._resume_available = avail
        if not self._drawer_open:
            self._btn_mini_resume.move(78, 78)
            self._btn_mini_resume.setVisible(avail)
            if avail:
                self._btn_mini_resume.raise_()
                if not was:
                    self._btn_mini_resume._scale = 0.68
                    self._btn_mini_resume._scale_vel = 2.6
                    self._btn_mini_resume._wake_anim()
        else:
            self._btn_mini_resume.hide()

    @property
    def is_resume_available(self) -> bool:
        return self._resume_available

    def set_focus_region_active(self, active: bool) -> None:
        self._has_focus_region = bool(active)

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
        if not open_now and self._card.isVisible():
            # Apple / ChatGPT 风格平滑收起过渡（淡出微缩归入墨雾球后再收缩主窗体）
            self._drawer_open = False
            self._orb.set_expanded_mode(False)
            self._input.clearFocus()
            if getattr(self, "_drawer_anim", None) is not None:
                try:
                    self._drawer_anim.stop()
                except Exception:
                    pass
                self._drawer_anim = None
            cur_r = self._card.geometry()
            end_r = QRect(cur_r.x(), cur_r.y(), 74, cur_r.height())
            grp = QParallelAnimationGroup(self)
            a_geo = QPropertyAnimation(self._card, b"geometry", grp)
            a_geo.setDuration(155)
            a_geo.setStartValue(cur_r)
            a_geo.setEndValue(end_r)
            a_geo.setEasingCurve(QEasingCurve.Type.InCubic)
            a_op = QPropertyAnimation(self._card_opacity, b"opacity", grp)
            a_op.setDuration(140)
            a_op.setStartValue(float(self._card_opacity.opacity()))
            a_op.setEndValue(0.0)
            a_op.setEasingCurve(QEasingCurve.Type.InCubic)
            grp.addAnimation(a_geo)
            grp.addAnimation(a_op)

            def _after_close() -> None:
                if self._drawer_anim is grp:
                    self._drawer_anim = None
                if not self._drawer_open:
                    self._card_opacity.setOpacity(1.0)
                    self._apply_layout_geometry(keep_orb_anchor=True, animate_drawer=False)

            grp.finished.connect(_after_close)
            self._drawer_anim = grp
            grp.start()
            return

        self._drawer_open = open_now
        self._orb.set_expanded_mode(open_now)
        if not open_now:
            self._input.clearFocus()
        self._apply_layout_geometry(keep_orb_anchor=True, animate_drawer=open_now)
        if open_now:
            self.raise_()
            self.activateWindow()
            self._input.setFocus()

    def dodge_point_virtual(self, vx: int, vy: int) -> bool:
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

    def _on_orb_clicked(self) -> None:
        if self._drawer_open:
            self.set_drawer_open(False)
        else:
            self.mic_toggled.emit()

    def _on_orb_long_pressed(self) -> None:
        if not self._drawer_open:
            self.set_drawer_open(True)

    def _orb_anchor_bottom_center(self) -> tuple[int, int]:
        pt = self._orb.mapToGlobal(QPoint(self._orb.width() // 2, self._orb.height()))
        return pt.x(), pt.y() - 8

    def show_action_status(self, state: str, text: str, auto_hide_ms: int = 0) -> None:
        if not self.isVisible():
            return
        cx, by = self._orb_anchor_bottom_center()
        self._status_pill.set_status(state, text, cx, by, auto_hide_ms=auto_hide_ms)

    def show_answer_card(self, title: str, text: str) -> None:
        if not self.isVisible():
            self.recenter_on_primary_screen()
        top_left = self._orb.mapToGlobal(QPoint(0, 0))
        self._answer_card.show_answer(title, text, top_left)

    def recenter_on_primary_screen(self) -> None:
        self.position_top_center()

    def position_top_center(self) -> None:
        """将墨雾小球定位在主屏幕正上方居中、紧贴摄像头下方（每次启动、引导完成与托盘唤回统一默认位置）。"""
        pos = self._compute_top_center_pos()
        if pos is not None:
            self.move(pos)
        self.show()
        self.raise_()

    def get_settings_anchor_global(self) -> QPoint:
        """返回设置按钮（展开态）或墨雾球中心（收起态）的屏幕坐标，供 macOS 风格窗口弹出动画做缩放锚点。"""
        if self._drawer_open and self._btn_settings.isVisible():
            return self._btn_settings.mapToGlobal(self._btn_settings.rect().center())
        return self._orb.mapToGlobal(self._orb.rect().center())

    def hide_answer_card(self) -> None:
        self._answer_card.dismiss_smooth()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if hasattr(self, "_status_pill") and self._status_pill.isVisible():
            cx, by = self._orb_anchor_bottom_center()
            self._status_pill.reposition_under(cx, by)

    def closeEvent(self, event) -> None:
        if not self._allow_real_close:
            event.ignore()
            self.close_requested.emit()
            return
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

    def apply_appearance(self, palette: ThemePalette, ui_lang: str = "zh") -> None:
        """实时同步用户自定义背景/前景/强调色与界面语言到悬浮胶囊、状态小框与回答大框。"""
        self._theme = palette
        self._ui_lang = resolve_ui_lang(ui_lang)
        ff = palette.font_family
        self._orb_cradle.setStyleSheet(
            f"""
            QWidget#orbCradle {{
                background-color: {palette.control_bg};
                border: 1px solid {palette.row_divider};
                border-radius: 30px;
            }}
            """
        )
        self._input.setStyleSheet(
            f"""
            QPlainTextEdit {{
                background-color: {palette.control_bg};
                color: {palette.fg};
                border: 1px solid {palette.row_divider};
                border-radius: 14px;
                padding: 7px 34px 7px 11px;
                font-family: '{ff}', 'Segoe UI';
                font-size: 12.5px;
                selection-background-color: {palette.accent};
                selection-color: {palette.accent_fg};
            }}
            QPlainTextEdit:focus {{
                border: 1px solid {palette.accent};
                background-color: {palette.card_bg};
            }}
            """
        )
        self._input.setPlaceholderText(
            tr("orb_input_acting_ph", self._ui_lang) if self._ai_operating else tr("orb_input_ph", self._ui_lang)
        )
        self._act_ico.setPixmap(get_pixmap("zap", color=palette.fg, size=13))
        self._lbl_act_hint.setText(tr("orb_acting", self._ui_lang))
        self._lbl_act_hint.setStyleSheet(
            f"color: {palette.fg}; font-family: '{ff}', 'Segoe UI'; font-size: 11.5px; font-weight: 600; background: transparent;"
        )
        self._btn_stop.setText(tr("orb_stop", self._ui_lang))
        self._btn_stop.set_icon_colors(normal=palette.accent_fg, hover=palette.accent_fg, disabled=palette.text_muted)
        self._btn_stop.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {palette.accent};
                color: {palette.accent_fg};
                border: none;
                border-radius: 13px;
                padding: 0 11px;
                font-family: '{ff}', 'Segoe UI';
                font-size: 11.5px;
                font-weight: 600;
            }}
            QPushButton:hover {{ background-color: {palette.accent_hover}; }}
            """
        )
        self._btn_send.setToolTip(tr("orb_tip_send", self._ui_lang))
        self._btn_settings.setToolTip(tr("orb_tip_settings", self._ui_lang))
        self._btn_close.setToolTip(tr("orb_tip_close", self._ui_lang))
        self._btn_mini_resume.setToolTip(tr("orb_tip_resume", self._ui_lang))
        self._refresh_badges()
        self._refresh_pause_style()
        self._answer_card.apply_theme(palette)
        self._status_pill.apply_theme(palette)
        if self._drawer_open:
            self._apply_layout_geometry(keep_orb_anchor=True, animate_drawer=False)

    def _show_orb_context_menu(self, global_pos: QPoint) -> None:
        pal = self._theme
        lang = self._ui_lang
        menu = QMenu(self)
        menu.setStyleSheet(
            f"""
            QMenu {{
                background-color: {pal.card_bg};
                color: {pal.fg};
                border: 1px solid {pal.border};
                border-radius: 12px;
                padding: 5px;
                font-family: '{pal.font_family}', 'Segoe UI';
                font-size: 12px;
            }}
            QMenu::item {{ padding: 7px 14px; border-radius: 8px; }}
            QMenu::item:selected {{ background-color: {pal.control_hover}; color: {pal.fg}; }}
            QMenu::separator {{ height: 1px; background: {pal.row_divider}; margin: 4px 8px; }}
            """
        )
        act_region = QAction(get_icon("crop", pal.fg, 14), tr("menu_select_region", lang), menu)
        act_region.triggered.connect(self.select_region_requested.emit)
        menu.addAction(act_region)

        if self._has_focus_region:
            act_clear_reg = QAction(get_icon("x", pal.text_muted, 14), tr("menu_clear_region", lang), menu)
            act_clear_reg.triggered.connect(self.clear_region_requested.emit)
            menu.addAction(act_clear_reg)

        menu.addSeparator()

        act_type = QAction(
            get_icon("keyboard", pal.fg, 14),
            tr("menu_collapse", lang) if self._drawer_open else tr("menu_expand", lang),
            menu,
        )
        act_type.triggered.connect(lambda: self.set_drawer_open(not self._drawer_open))
        menu.addAction(act_type)

        act_cfg = QAction(get_icon("settings", pal.fg, 14), tr("menu_settings", lang), menu)
        act_cfg.triggered.connect(self.settings_requested.emit)
        menu.addAction(act_cfg)

        act_rep = QAction(get_icon("file_text", pal.fg, 14), tr("menu_report", lang), menu)
        act_rep.triggered.connect(self.open_last_report_requested.emit)
        menu.addAction(act_rep)

        menu.addSeparator()
        act_exit = QAction(get_icon("x", pal.fg, 14), f"{tr('menu_quit', lang)} {APP_DISPLAY_NAME}", menu)
        act_exit.triggered.connect(self.close_requested.emit)
        menu.addAction(act_exit)
        menu.exec(global_pos)

    def _refresh_badges(self) -> None:
        lang = self._ui_lang
        self._btn_speaker.set_active(self._speaker_enabled)
        self._btn_speaker.setToolTip(tr("orb_tip_spk_on", lang) if self._speaker_enabled else tr("orb_tip_spk_off", lang))
        self._btn_card_mic.set_active(self._mic_active)
        self._btn_card_mic.setToolTip(tr("orb_tip_mic_on", lang) if self._mic_active else tr("orb_tip_mic_off", lang))
        self._btn_mini_mic.set_active(self._mic_active)
        self._btn_mini_mic.setToolTip(tr("orb_tip_mic_on", lang) if self._mic_active else tr("orb_tip_mic_off", lang))

    def _refresh_pause_style(self) -> None:
        pal = self._theme
        self._btn_pause.set_icon_colors(normal=pal.fg, hover=pal.fg, disabled=pal.text_muted)
        if self._paused:
            self._btn_pause.setText(tr("orb_resume", self._ui_lang))
            self._btn_pause.set_icon_name("play")
            self._btn_pause.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {pal.control_hover};
                    color: {pal.fg};
                    border: 1px solid {pal.border_strong};
                    border-radius: 13px;
                    padding: 0 11px;
                    font-family: '{pal.font_family}', 'Segoe UI';
                    font-size: 11.5px;
                    font-weight: 600;
                }}
                QPushButton:hover {{ background-color: {pal.control_bg}; }}
                """
            )
        else:
            self._btn_pause.setText(tr("orb_pause", self._ui_lang))
            self._btn_pause.set_icon_name("pause")
            self._btn_pause.setStyleSheet(
                f"""
                QPushButton {{
                    background-color: {pal.control_bg};
                    color: {pal.fg};
                    border: 1px solid {pal.border};
                    border-radius: 13px;
                    padding: 0 11px;
                    font-family: '{pal.font_family}', 'Segoe UI';
                    font-size: 11.5px;
                    font-weight: 600;
                }}
                QPushButton:hover {{ background-color: {pal.control_hover}; }}
                """
            )
