"""Day 4-5 极简暗色半透明悬浮胶囊控制条（支持折叠悬浮球与全屏拖拽）。

严格对齐 v2.1 PoC 5 个核心控件：
1. 状态呼吸灯（灰/蓝紫/绿/琥珀/红）
2. 指令输入框（Enter 提交，Shift+Enter 换行；运行中占位符切换为“随时插话纠偏…”）
3. 模式切换按钮（🤖 代操作 / 👆 仅指引）
4. 暂停 / 继续按钮（继续时由调用方触发 700ms 宽限期）
5. 红色急停按钮（⏹ 急停）
另附极简折叠（—）与关闭退出（×）按钮，以及首次启动时的轻提示“✨ 视觉演示”快捷入口。
"""

from __future__ import annotations

import math
from typing import Optional

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.ui.hud_overlay import (
    apply_capture_exclusion,
    apply_topmost_tool_styles,
)

_DOT_COLORS = {
    "idle": QColor(148, 163, 184),      # 灰
    "thinking": QColor(124, 92, 255),   # 蓝紫
    "acting": QColor(16, 185, 129),     # 翠绿
    "paused": QColor(148, 163, 184),    # 灰
    "confirm": QColor(245, 158, 11),    # 琥珀
    "stopped": QColor(239, 68, 68),     # 红
}


class BreathingDot(QWidget):
    """极轻量状态呼吸灯（仅在运行/确认态以 20fps 平滑呼吸，空闲态零定时器开销）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self._state: str = "idle"
        self._phase: float = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    def set_state(self, state: str) -> None:
        self._state = state if state in _DOT_COLORS else "idle"
        if self._state in ("thinking", "acting", "confirm"):
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
            self._phase = 0.0
        self.update()

    def _tick(self) -> None:
        self._phase = (self._phase + 0.22) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        base = QColor(_DOT_COLORS.get(self._state, _DOT_COLORS["idle"]))

        cx = self.width() / 2.0
        cy = self.height() / 2.0

        if self._timer.isActive():
            pulse = 0.5 + 0.5 * math.sin(self._phase)
            halo = QColor(base)
            halo.setAlpha(int(45 + 95 * pulse))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            r_halo = 5.0 + 2.6 * pulse
            painter.drawEllipse(QPoint(round(cx), round(cy)), round(r_halo), round(r_halo))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(base)
        painter.drawEllipse(QPoint(round(cx), round(cy)), 4, 4)
        painter.end()


class CommandInputEdit(QPlainTextEdit):
    """支持 Enter 提交、Shift+Enter 换行的轻量化指令输入框。"""

    submitted = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText("输入指令，或输入 demo 体验视觉演示…")
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFixedHeight(32)
        self.setStyleSheet(
            """
            QPlainTextEdit {
                background-color: rgba(30, 41, 59, 0.78);
                color: #F8FAFC;
                border: 1px solid rgba(148, 163, 184, 0.25);
                border-radius: 10px;
                padding: 4px 10px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                selection-background-color: #6366F1;
            }
            QPlainTextEdit:focus {
                border: 1px solid rgba(124, 92, 255, 0.75);
            }
            """
        )
        self.textChanged.connect(self._adjust_height)

    def _adjust_height(self) -> None:
        doc_lines = max(1, min(3, self.document().blockCount()))
        target_h = 32 if doc_lines == 1 else (32 + (doc_lines - 1) * 18)
        if self.height() != target_h:
            self.setFixedHeight(target_h)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            text = self.toPlainText().strip()
            if text:
                self.clear()
                self.setFixedHeight(32)
                self.submitted.emit(text)
            return
        super().keyPressEvent(event)


class FloatingBar(QWidget):
    """暗色半透明悬浮胶囊主控制条（可拖拽、可折叠为悬浮球）。"""

    command_submitted = Signal(str)
    mode_changed = Signal(str)          # "act" | "guide"
    pause_toggled = Signal(bool)        # True = paused, False = resumed
    emergency_stop_clicked = Signal()
    settings_requested = Signal()
    demo_requested = Signal()
    exit_requested = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._applied_hwnd: int = 0
        self._capture_excluded: bool = False

        self._state: str = "idle"
        self._mode: str = "act"
        self._paused: bool = False
        self._collapsed: bool = False
        self._drag_offset: Optional[QPoint] = None
        self._drag_moved: bool = False

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._build_ui()
        self._position_default()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        # ── 展开态主胶囊容器 ───────────────────────────────────────────────
        self._capsule = QWidget(self)
        self._capsule.setObjectName("capsule")
        self._capsule.setStyleSheet(
            """
            QWidget#capsule {
                background-color: rgba(15, 23, 42, 232);
                border: 1px solid rgba(255, 255, 255, 0.14);
                border-radius: 24px;
            }
            """
        )

        row = QHBoxLayout(self._capsule)
        row.setContentsMargins(14, 8, 12, 8)
        row.setSpacing(8)

        # 1. 状态呼吸灯
        self._dot = BreathingDot(self._capsule)
        row.addWidget(self._dot)

        # 2. 指令输入框
        self._input = CommandInputEdit(self._capsule)
        self._input.setMinimumWidth(230)
        self._input.setMaximumWidth(300)
        self._input.submitted.connect(self._on_command_submitted)
        row.addWidget(self._input, 1)

        # 3. 模式切换（🤖 代操作 / 👆 仅指引）
        self._btn_mode = QPushButton("🤖 代操作")
        self._btn_mode.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_mode.setFixedHeight(32)
        self._btn_mode.clicked.connect(self._toggle_mode)
        self._refresh_mode_style()
        row.addWidget(self._btn_mode)

        # 4. 暂停 / 继续
        self._btn_pause = QPushButton("⏸ 暂停")
        self._btn_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pause.setFixedHeight(32)
        self._btn_pause.clicked.connect(self._toggle_pause)
        self._refresh_pause_style()
        row.addWidget(self._btn_pause)

        # 5. 红色急停按钮
        self._btn_stop = QPushButton("⏹ 急停")
        self._btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_stop.setFixedHeight(32)
        self._btn_stop.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(239, 68, 68, 0.90);
                color: #FFFFFF;
                border: none;
                border-radius: 10px;
                padding: 0 12px;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton:hover { background-color: #F87171; }
            QPushButton:pressed { background-color: #DC2626; }
            """
        )
        self._btn_stop.clicked.connect(self.emergency_stop_clicked.emit)
        row.addWidget(self._btn_stop)

        # 极简折叠（—）与关闭退出（×）
        tiny_btn_qss = """
            QPushButton {
                background-color: transparent;
                color: #94A3B8;
                border: none;
                border-radius: 8px;
                font-family: 'Microsoft YaHei UI';
                font-size: 13px;
                font-weight: 700;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.10);
                color: #F8FAFC;
            }
        """
        self._btn_settings = QPushButton("⚙")
        self._btn_settings.setToolTip("配置模型与 API Key（Kimi / Gemini / DeepSeek）")
        self._btn_settings.setFixedSize(26, 26)
        self._btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_settings.setStyleSheet(tiny_btn_qss)
        self._btn_settings.clicked.connect(self.settings_requested.emit)
        row.addWidget(self._btn_settings)

        self._btn_collapse = QPushButton("—")
        self._btn_collapse.setToolTip("折叠为悬浮球")
        self._btn_collapse.setFixedSize(24, 24)
        self._btn_collapse.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_collapse.setStyleSheet(tiny_btn_qss)
        self._btn_collapse.clicked.connect(lambda: self.set_collapsed(True))
        row.addWidget(self._btn_collapse)

        self._btn_close = QPushButton("×")
        self._btn_close.setToolTip("退出程序")
        self._btn_close.setFixedSize(24, 24)
        self._btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_close.setStyleSheet(
            tiny_btn_qss.replace("color: #F8FAFC;", "color: #FCA5A5;")
        )
        self._btn_close.clicked.connect(self.exit_requested.emit)
        row.addWidget(self._btn_close)

        outer.addWidget(self._capsule)

        # ── 首次启动轻提示：视觉演示快捷入口 ───────────────────────────────
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.addStretch(1)

        self._btn_demo_hint = QPushButton("✨ 视觉演示（5秒安全体验 HUD 与确认弹窗）")
        self._btn_demo_hint.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_demo_hint.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(15, 23, 42, 200);
                color: #C4B5FD;
                border: 1px solid rgba(124, 92, 255, 0.45);
                border-radius: 12px;
                padding: 4px 12px;
                font-family: 'Microsoft YaHei UI';
                font-size: 11px;
            }
            QPushButton:hover {
                background-color: rgba(124, 92, 255, 0.25);
                color: #FFFFFF;
            }
            """
        )
        self._btn_demo_hint.clicked.connect(self._on_demo_hint_clicked)
        hint_row.addWidget(self._btn_demo_hint)
        hint_row.addStretch(1)

        self._hint_container = QWidget(self)
        self._hint_container.setLayout(hint_row)
        outer.addWidget(self._hint_container)

        # ── 折叠态悬浮球 ───────────────────────────────────────────────────
        self._ball = QWidget(self)
        self._ball.setObjectName("ball")
        self._ball.setFixedSize(48, 48)
        self._ball.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ball.setToolTip("点击展开控制条 / 拖动移动位置")
        self._ball.setStyleSheet(
            """
            QWidget#ball {
                background-color: rgba(15, 23, 42, 236);
                border: 1.5px solid rgba(124, 92, 255, 0.65);
                border-radius: 24px;
            }
            """
        )
        ball_layout = QHBoxLayout(self._ball)
        ball_layout.setContentsMargins(0, 0, 0, 0)
        ball_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._ball_dot = BreathingDot(self._ball)
        ball_layout.addWidget(self._ball_dot)
        self._ball.hide()
        outer.addWidget(self._ball, 0, Qt.AlignmentFlag.AlignCenter)

        self.adjustSize()

    def _position_default(self) -> None:
        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        self.adjustSize()
        x = avail.left() + (avail.width() - self.width()) // 2
        y = avail.bottom() - self.height() - 96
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

    # ── 公共状态同步接口 ───────────────────────────────────────────────────

    def set_state(self, state: str) -> None:
        self._state = state
        self._dot.set_state(state)
        self._ball_dot.set_state(state)

        running = state in ("thinking", "acting", "confirm")
        if running:
            self._input.setPlaceholderText("随时插话纠偏…")
        else:
            self._input.setPlaceholderText("输入指令，或输入 demo 体验视觉演示…")

        if state == "paused":
            self._paused = True
        elif state in ("thinking", "acting", "idle", "stopped"):
            self._paused = False
        self._refresh_pause_style()

    def set_mode(self, mode: str) -> None:
        self._mode = "guide" if mode == "guide" else "act"
        self._refresh_mode_style()

    def set_collapsed(self, collapsed: bool) -> None:
        if self._collapsed == collapsed:
            return
        old_center = self.geometry().center()
        self._collapsed = collapsed
        self._capsule.setVisible(not collapsed)
        self._hint_container.setVisible(not collapsed and self._btn_demo_hint.isVisible())
        self._ball.setVisible(collapsed)
        self.adjustSize()
        new_pos = QPoint(old_center.x() - self.width() // 2, old_center.y() - self.height() // 2)
        self.move(new_pos)
        self._ensure_native_styles(force=True)

    def hide_demo_hint(self) -> None:
        self._btn_demo_hint.hide()
        self._hint_container.hide()
        self.adjustSize()

    # ── 内部交互逻辑 ───────────────────────────────────────────────────────

    def _on_command_submitted(self, text: str) -> None:
        self.hide_demo_hint()
        self.command_submitted.emit(text)

    def _on_demo_hint_clicked(self) -> None:
        self.hide_demo_hint()
        self.demo_requested.emit()

    def _toggle_mode(self) -> None:
        self._mode = "guide" if self._mode == "act" else "act"
        self._refresh_mode_style()
        self.mode_changed.emit(self._mode)

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        self._refresh_pause_style()
        self.pause_toggled.emit(self._paused)

    def _refresh_mode_style(self) -> None:
        if self._mode == "act":
            self._btn_mode.setText("🤖 代操作")
            self._btn_mode.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(16, 185, 129, 0.20);
                    color: #6EE7B7;
                    border: 1px solid rgba(16, 185, 129, 0.45);
                    border-radius: 10px;
                    padding: 0 10px;
                    font-family: 'Microsoft YaHei UI';
                    font-size: 12px;
                    font-weight: 600;
                }
                QPushButton:hover { background-color: rgba(16, 185, 129, 0.32); }
                """
            )
        else:
            self._btn_mode.setText("👆 仅指引")
            self._btn_mode.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(56, 189, 248, 0.20);
                    color: #7DD3FC;
                    border: 1px solid rgba(56, 189, 248, 0.45);
                    border-radius: 10px;
                    padding: 0 10px;
                    font-family: 'Microsoft YaHei UI';
                    font-size: 12px;
                    font-weight: 600;
                }
                QPushButton:hover { background-color: rgba(56, 189, 248, 0.32); }
                """
            )

    def _refresh_pause_style(self) -> None:
        if self._paused:
            self._btn_pause.setText("▶ 继续")
            self._btn_pause.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(245, 158, 11, 0.22);
                    color: #FCD34D;
                    border: 1px solid rgba(245, 158, 11, 0.50);
                    border-radius: 10px;
                    padding: 0 10px;
                    font-family: 'Microsoft YaHei UI';
                    font-size: 12px;
                    font-weight: 600;
                }
                QPushButton:hover { background-color: rgba(245, 158, 11, 0.34); }
                """
            )
        else:
            self._btn_pause.setText("⏸ 暂停")
            self._btn_pause.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(148, 163, 184, 0.16);
                    color: #E2E8F0;
                    border: 1px solid rgba(148, 163, 184, 0.30);
                    border-radius: 10px;
                    padding: 0 10px;
                    font-family: 'Microsoft YaHei UI';
                    font-size: 12px;
                    font-weight: 600;
                }
                QPushButton:hover { background-color: rgba(148, 163, 184, 0.28); }
                """
            )

    # ── 自由拖拽 + 悬浮球点击展开 ──────────────────────────────────────────

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._drag_moved = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            new_pos = event.globalPosition().toPoint() - self._drag_offset
            if (new_pos - self.pos()).manhattanLength() > 4:
                self._drag_moved = True
            self.move(new_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            was_moved = self._drag_moved
            self._drag_offset = None
            self._drag_moved = False
            if self._collapsed and not was_moved:
                self.set_collapsed(False)
            event.accept()
            return
        super().mouseReleaseEvent(event)
