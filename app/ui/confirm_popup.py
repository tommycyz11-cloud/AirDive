"""v3.9 ChatGPT 极简风高风险动作就近确认弹窗（纯白表面 · Lucide 矢量图标 · 零 Emoji）。"""

from __future__ import annotations

from typing import Optional, Tuple

from PySide6.QtCore import QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.ui.animated_icons import AnimatedIconButton
from app.ui.hud_overlay import (
    apply_capture_exclusion,
    apply_topmost_tool_styles,
    virtual_rect_to_qt_global,
)
from app.ui.icons import get_icon, get_pixmap, strip_ui_emoji
from app.ui.motion import (
    animate_window_appear,
    animate_window_dismiss,
    install_apple_click_transitions,
)


class ConfirmPopup(QWidget):
    """高风险操作就近确认弹窗（ChatGPT Light 风格）。"""

    approved = Signal()
    cancelled = Signal()
    manual_done = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self._capture_excluded: bool = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(368)

        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(7)
        self._ico_warn = QLabel()
        self._ico_warn.setPixmap(get_pixmap("alert_triangle", color="#111111", size=17))
        self._title_label = QLabel("高风险操作确认")
        self._title_label.setStyleSheet(
            "color: #111111; font-family: 'Microsoft YaHei UI', 'Segoe UI'; "
            "font-size: 13.5px; font-weight: 700; background: transparent;"
        )
        hdr.addWidget(self._ico_warn)
        hdr.addWidget(self._title_label, 1)
        root.addLayout(hdr)

        self._desc_label = QLabel("即将执行关键操作，请确认是否继续。")
        self._desc_label.setWordWrap(True)
        self._desc_label.setStyleSheet(
            "color: #52525B; font-family: 'Microsoft YaHei UI', 'Segoe UI'; "
            "font-size: 12px; line-height: 1.5; background: transparent;"
        )
        root.addWidget(self._desc_label)

        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self._btn_approve = AnimatedIconButton("允许本次 (Enter)", "check", icon_size=13)
        self._btn_approve.set_icon_colors(normal="#FFFFFF", hover="#FFFFFF", disabled="#A1A1AA")
        self._btn_approve.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_approve.setStyleSheet(
            """
            QPushButton {
                background-color: #0C0C0D;
                color: #FFFFFF;
                border: 1px solid #0C0C0D;
                border-radius: 14px;
                padding: 6px 14px;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #27272A; }
            QPushButton:pressed { background-color: #000000; }
            """
        )
        self._btn_approve.clicked.connect(self._on_approve)

        self._btn_cancel = AnimatedIconButton("取消并修正 (Esc)", "x", icon_size=13)
        self._btn_cancel.set_icon_colors(normal="#111111", hover="#111111", disabled="#8E8E93")
        self._btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cancel.setStyleSheet(
            """
            QPushButton {
                background-color: #F4F4F5;
                color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.10);
                border-radius: 14px;
                padding: 6px 14px;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #E4E4E7; }
            """
        )
        self._btn_cancel.clicked.connect(self._on_cancel)

        row1.addWidget(self._btn_approve, 1)
        row1.addWidget(self._btn_cancel, 1)
        root.addLayout(row1)

        self._btn_manual = QPushButton("我手动点完，继续")
        self._btn_manual.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_manual.setStyleSheet(
            """
            QPushButton {
                background-color: #F4F4F5;
                color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.08);
                border-radius: 14px;
                padding: 6px 12px;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 12px;
                font-weight: 500;
            }
            QPushButton:hover { background-color: #E4E4E7; }
            """
        )
        self._btn_manual.clicked.connect(self._on_manual_done)
        root.addWidget(self._btn_manual)
        install_apple_click_transitions(self)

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

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(2, 2, -2, -2)
        painter.setBrush(QColor(255, 255, 255, 250))
        painter.setPen(QPen(QColor(0, 0, 0, 34), 1.2))
        painter.drawRoundedRect(rect, 16, 16)
        painter.end()

    def show_for_target(
        self,
        target_rect_virtual: Tuple[int, int, int, int],
        action_desc: str,
        warning_title: str = "高风险操作确认",
    ) -> None:
        self._title_label.setText(strip_ui_emoji(warning_title) or "高风险操作确认")
        self._desc_label.setText(action_desc)
        self.adjustSize()

        target_qt, screen = virtual_rect_to_qt_global(target_rect_virtual)
        avail = screen.availableGeometry() if screen is not None else self.screen().availableGeometry()

        popup_w = self.width()
        popup_h = self.height()
        gap = 12
        margin = 12

        x = target_qt.left()
        if target_qt.bottom() + gap + popup_h <= avail.bottom() - margin:
            y = target_qt.bottom() + gap
        elif target_qt.top() - gap - popup_h >= avail.top() + margin:
            y = target_qt.top() - gap - popup_h
        else:
            if target_qt.right() + gap + popup_w <= avail.right() - margin:
                x = target_qt.right() + gap
            else:
                x = target_qt.left() - gap - popup_w
            y = target_qt.top()

        clamped_x = max(avail.left() + margin, min(x, avail.right() - popup_w - margin))
        clamped_y = max(avail.top() + margin, min(y, avail.bottom() - popup_h - margin))

        self.move(QPoint(clamped_x, clamped_y))
        self.show()
        self.raise_()
        self.activateWindow()
        self._btn_approve.setFocus()
        self._ensure_native_styles(force=True)
        animate_window_appear(self, duration_ms=170, slide_dy=6)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_approve()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)

    def _on_approve(self) -> None:
        animate_window_dismiss(self, duration_ms=110)
        self.approved.emit()

    def _on_cancel(self) -> None:
        animate_window_dismiss(self, duration_ms=110)
        self.cancelled.emit()

    def _on_manual_done(self) -> None:
        animate_window_dismiss(self, duration_ms=110)
        self.manual_done.emit()
