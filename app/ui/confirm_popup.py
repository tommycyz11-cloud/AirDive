"""Day 4-5 高风险动作就近确认弹窗模块。

核心特性：
1. 独立可点击无边框置顶弹窗，show() 后（及 showEvent / nativeEvent HWND 变化时）
   应用 WDA_EXCLUDEFROMCAPTURE，确保不会污染截屏引擎视觉输入。
2. 基于虚拟桌面物理坐标智能贴近目标按钮显示，并自动钳位在对应显示器可用区域内，
   绝不溢出屏幕边缘。
3. 提供 3 个明确操作出口：
   - 允许本次 (Enter) -> approved（调用方触发 700ms 手部离开宽限期）
   - 取消并修正 (Esc) -> cancelled
   - 我手动点完，继续 -> manual_done（调用方同样触发 700ms 宽限期）
"""

from __future__ import annotations

from typing import Optional, Tuple

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.ui.hud_overlay import (
    apply_capture_exclusion,
    apply_topmost_tool_styles,
    virtual_rect_to_qt_global,
)


class ConfirmPopup(QWidget):
    """高风险操作就近确认弹窗。"""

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
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # 警告标题栏
        self._title_label = QLabel("⚠️  高风险操作确认")
        self._title_label.setStyleSheet(
            "color: #FBBF24; font-family: 'Microsoft YaHei UI'; "
            "font-size: 13px; font-weight: 700; background: transparent;"
        )
        root.addWidget(self._title_label)

        # 动作描述文本
        self._desc_label = QLabel("即将执行关键操作，请确认是否继续。")
        self._desc_label.setWordWrap(True)
        self._desc_label.setStyleSheet(
            "color: #F1F5F9; font-family: 'Microsoft YaHei UI'; "
            "font-size: 12px; line-height: 1.45; background: transparent;"
        )
        root.addWidget(self._desc_label)

        # 按钮区（第一行：主操作允许 + 取消；第二行：手动完成后继续）
        row1 = QHBoxLayout()
        row1.setSpacing(8)

        self._btn_approve = QPushButton("允许本次 (Enter)")
        self._btn_approve.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_approve.setStyleSheet(
            """
            QPushButton {
                background-color: #10B981;
                color: #06281E;
                border: none;
                border-radius: 8px;
                padding: 7px 12px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton:hover { background-color: #34D399; }
            QPushButton:pressed { background-color: #059669; }
            """
        )
        self._btn_approve.clicked.connect(self._on_approve)

        self._btn_cancel = QPushButton("取消并修正 (Esc)")
        self._btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_cancel.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(239, 68, 68, 0.18);
                color: #FCA5A5;
                border: 1px solid rgba(239, 68, 68, 0.45);
                border-radius: 8px;
                padding: 7px 12px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: rgba(239, 68, 68, 0.30); }
            QPushButton:pressed { background-color: rgba(239, 68, 68, 0.42); }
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
                background-color: rgba(148, 163, 184, 0.16);
                color: #E2E8F0;
                border: 1px solid rgba(148, 163, 184, 0.32);
                border-radius: 8px;
                padding: 6px 12px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                font-weight: 500;
            }
            QPushButton:hover { background-color: rgba(148, 163, 184, 0.28); }
            QPushButton:pressed { background-color: rgba(148, 163, 184, 0.38); }
            """
        )
        self._btn_manual.clicked.connect(self._on_manual_done)
        root.addWidget(self._btn_manual)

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

    # ── 绘制深色毛玻璃质感圆角底板 ─────────────────────────────────────────

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(QColor(17, 24, 39, 242))
        painter.setPen(QPen(QColor(245, 158, 11, 210), 1.5))
        painter.drawRoundedRect(rect, 14, 14)
        painter.end()

    # ── 智能贴近定位 + 防溢屏钳位 ──────────────────────────────────────────

    def show_for_target(
        self,
        target_rect_virtual: Tuple[int, int, int, int],
        action_desc: str,
        warning_title: str = "⚠️  高风险操作确认",
    ) -> None:
        """在目标按钮附近弹出确认窗，自动翻转并钳位在屏幕可用区内。"""
        self._title_label.setText(warning_title)
        self._desc_label.setText(action_desc)
        self.adjustSize()

        target_qt, screen = virtual_rect_to_qt_global(target_rect_virtual)
        avail = screen.availableGeometry() if screen is not None else self.screen().availableGeometry()

        popup_w = self.width()
        popup_h = self.height()
        gap = 12
        margin = 12

        # 优先放在目标下方；下方空间不足则翻转到目标上方
        x = target_qt.left()
        if target_qt.bottom() + gap + popup_h <= avail.bottom() - margin:
            y = target_qt.bottom() + gap
        elif target_qt.top() - gap - popup_h >= avail.top() + margin:
            y = target_qt.top() - gap - popup_h
        else:
            # 上下均紧凑时尝试左右两侧
            if target_qt.right() + gap + popup_w <= avail.right() - margin:
                x = target_qt.right() + gap
            else:
                x = target_qt.left() - gap - popup_w
            y = target_qt.top()

        # 最终严格钳位在屏幕可用区内，绝不溢屏
        clamped_x = max(avail.left() + margin, min(x, avail.right() - popup_w - margin))
        clamped_y = max(avail.top() + margin, min(y, avail.bottom() - popup_h - margin))

        self.move(QPoint(clamped_x, clamped_y))
        self.show()
        self.raise_()
        self.activateWindow()
        self._btn_approve.setFocus()
        self._ensure_native_styles(force=True)

    # ── 快捷键与信号出口 ───────────────────────────────────────────────────

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_approve()
            return
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)

    def _on_approve(self) -> None:
        self.hide()
        self.approved.emit()

    def _on_cancel(self) -> None:
        self.hide()
        self.cancelled.emit()

    def _on_manual_done(self) -> None:
        self.hide()
        self.manual_done.emit()
