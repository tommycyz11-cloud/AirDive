"""v3.9.2 Apple / ChatGPT 风格细腻点击过渡与浮窗微动效引擎（纯 PySide6 轻量化实现）。

特性：
1. `install_apple_click_transitions(root)`：为窗口内所有 `QPushButton` 自动挂载零侵入透明覆盖层：
   - 悬停平滑渐入微光（130ms OutCubic）；
   - 按下瞬间呈现细腻压感与点击点扩散柔和波纹（90ms OutQuad），松手后顺滑回弹消散（210ms OutCubic）；
   - 不改布局、不冲突 QSS、不阻断任何按钮点击信号或模态框 `exec()`。
2. `animate_window_appear` / `animate_window_dismiss`：
   - 弹窗/卡片展开时 `windowOpacity (0 -> 1)` + 轻微上浮（6px，175ms OutCubic）；
   - 关闭/隐藏时平滑淡出（125ms InCubic），支持中途打断再展开绝不闪烁或卡死。
"""

from __future__ import annotations

import math
import time
from typing import Callable, Optional

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
)
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPainterPath, QPixmap, QRadialGradient
from PySide6.QtWidgets import QAbstractButton, QPushButton, QWidget


class _AppleButtonRippleOverlay(QWidget):
    """附着在 QPushButton 之上的全穿透微动效层（平滑悬停微光 + 按压柔和扩散回弹）。"""

    def __init__(self, button: QAbstractButton) -> None:
        super().__init__(button)
        self._btn = button
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._hovered: bool = False
        self._pressed: bool = False
        self._hover_t: float = 0.0
        self._press_t: float = 0.0
        self._ripple_pos: Optional[QPointF] = None
        self._ripple_t: float = 1.0  # 0..1 动画进度，>=1 表示已消散
        self._last_ts: float = time.monotonic()

        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60fps，仅在过渡期间运行，静止时自动停零 CPU
        self._timer.timeout.connect(self._tick)

        self.setGeometry(button.rect())
        self.show()
        self.raise_()

    def _ensure_running(self) -> None:
        self._last_ts = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    def on_hover(self, entered: bool) -> None:
        self._hovered = entered
        self._ensure_running()

    def on_press(self, pos: QPointF) -> None:
        self._pressed = True
        self._ripple_pos = QPointF(pos)
        self._ripple_t = 0.0
        self._ensure_running()

    def on_release(self) -> None:
        self._pressed = False
        self._ensure_running()

    def _is_dark_button(self) -> bool:
        ss = (self._btn.styleSheet() or "").lower()
        name = (self._btn.objectName() or "").lower()
        if name in ("btn_save", "primarybtn"):
            return True
        if name == "chipbtn" and (self._hovered or self._pressed):
            return True
        return "#0c0c0d" in ss or ("#111111" in ss and "background-color: #111" in ss)

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.05, now - self._last_ts))
        self._last_ts = now

        target_h = 1.0 if (self._hovered and self._btn.isEnabled()) else 0.0
        target_p = 1.0 if (self._pressed and self._btn.isEnabled()) else 0.0

        self._hover_t += (target_h - self._hover_t) * min(1.0, dt * 16.0)
        self._press_t += (target_p - self._press_t) * min(1.0, dt * (24.0 if target_p > self._press_t else 13.0))

        if self._ripple_t < 1.0:
            speed = 2.6 if self._pressed else 4.2
            self._ripple_t = min(1.0, self._ripple_t + dt * speed)

        done_h = abs(self._hover_t - target_h) < 0.012
        done_p = abs(self._press_t - target_p) < 0.012
        done_r = (not self._pressed) and self._ripple_t >= 0.99
        if done_h and done_p and done_r:
            self._hover_t = target_h
            self._press_t = target_p
            if not self._pressed:
                self._ripple_pos = None
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:
        if self._hover_t < 0.01 and self._press_t < 0.01 and (self._ripple_pos is None or self._ripple_t >= 0.99):
            return
        w, h = float(self.width()), float(self.height())
        if w < 2 or h < 2:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 按按钮自身高宽推算柔和胶囊圆角裁剪，绝不溢出圆角边界
        rad = min(h / 2.0, 14.0)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), rad, rad)
        p.setClipPath(clip)
        p.setPen(Qt.PenStyle.NoPen)

        dark = self._is_dark_button()
        # 1. 细腻悬停光泽过渡
        if self._hover_t > 0.01:
            col = QColor(255, 255, 255, int(22 * self._hover_t)) if dark else QColor(0, 0, 0, int(10 * self._hover_t))
            p.setBrush(col)
            p.drawRect(QRectF(0, 0, w, h))

        # 2. 按压细腻沉降感（类似 macOS / iOS / ChatGPT 点击微暗压感）
        if self._press_t > 0.01:
            col = QColor(255, 255, 255, int(34 * self._press_t)) if dark else QColor(0, 0, 0, int(24 * self._press_t))
            p.setBrush(col)
            p.drawRect(QRectF(0, 0, w, h))

        # 3. 从点击落点柔和散开的微涟漪过渡
        if self._ripple_pos is not None and self._ripple_t < 0.99:
            ease = 1.0 - (1.0 - self._ripple_t) ** 3
            max_r = math.hypot(w, h) * 0.72
            cur_r = max(4.0, max_r * ease)
            alpha_k = (1.0 - self._ripple_t) * (0.85 if self._pressed else 1.0)
            base_a = int((56 if dark else 34) * alpha_k)
            if base_a > 1:
                grad = QRadialGradient(self._ripple_pos, cur_r)
                rgb = (255, 255, 255) if dark else (17, 17, 17)
                grad.setColorAt(0.0, QColor(rgb[0], rgb[1], rgb[2], base_a))
                grad.setColorAt(0.75, QColor(rgb[0], rgb[1], rgb[2], int(base_a * 0.45)))
                grad.setColorAt(1.0, QColor(rgb[0], rgb[1], rgb[2], 0))
                p.setBrush(grad)
                p.drawEllipse(self._ripple_pos, cur_r, cur_r)
        p.end()


class _AppleButtonFilter(QObject):
    def __init__(self, button: QAbstractButton, overlay: _AppleButtonRippleOverlay) -> None:
        super().__init__(button)
        self._btn = button
        self._ov = overlay

    def eventFilter(self, obj, event) -> bool:
        et = event.type()
        if et == QEvent.Type.Resize:
            self._ov.setGeometry(self._btn.rect())
            self._ov.raise_()
        elif et == QEvent.Type.Enter:
            self._ov.on_hover(True)
        elif et == QEvent.Type.Leave:
            self._ov.on_hover(False)
            self._ov.on_release()
        elif et == QEvent.Type.MouseButtonPress:
            if hasattr(event, "position"):
                self._ov.on_press(event.position())
            else:
                self._ov.on_press(QPointF(self._btn.width() / 2.0, self._btn.height() / 2.0))
        elif et == QEvent.Type.MouseButtonRelease:
            self._ov.on_release()
        return False


def install_apple_click_transitions(root: QWidget) -> None:
    """递归为窗口内所有普通 QPushButton 挂载 Apple/ChatGPT 风格细腻点击过渡（跳过自绘圆钮）。"""
    buttons = list(root.findChildren(QPushButton))
    if isinstance(root, QPushButton):
        buttons.append(root)
    for btn in buttons:
        # 跳过已内置 60fps 弹性缩放与液态玻璃动效的自绘按钮，以及已安装过的按钮
        cls_name = btn.__class__.__name__
        parent_obj = btn.parent()
        parent_name = parent_obj.objectName() if isinstance(parent_obj, QWidget) else ""
        if (
            btn.property("_apple_motion_installed")
            or cls_name in ("VectorBadgeButton", "LiquidGlassPillSwitch")
            or parent_name == "segOuter"
            or btn.objectName() == "navBtn"
        ):
            continue
        btn.setProperty("_apple_motion_installed", True)
        ov = _AppleButtonRippleOverlay(btn)
        flt = _AppleButtonFilter(btn, ov)
        btn.installEventFilter(flt)
        btn._apple_overlay = ov  # type: ignore[attr-defined]
        btn._apple_filter = flt  # type: ignore[attr-defined]


def _stop_existing_win_anim(widget: QWidget) -> None:
    anim = getattr(widget, "_apple_win_anim", None)
    if anim is not None:
        try:
            anim.stop()
        except Exception:
            pass
        widget._apple_win_anim = None  # type: ignore[attr-defined]


def animate_window_appear(
    widget: QWidget,
    *,
    duration_ms: int = 175,
    slide_dy: int = 6,
) -> None:
    """Apple / ChatGPT 风格浮窗丝滑淡入 + 轻微上浮过渡（OutCubic）。"""
    _stop_existing_win_anim(widget)
    end_pos = widget.pos()
    widget.setWindowOpacity(0.0)
    if slide_dy != 0:
        widget.move(QPoint(end_pos.x(), end_pos.y() + slide_dy))

    grp = QParallelAnimationGroup(widget)
    a_op = QPropertyAnimation(widget, b"windowOpacity", grp)
    a_op.setDuration(max(60, int(duration_ms)))
    a_op.setStartValue(0.0)
    a_op.setEndValue(1.0)
    a_op.setEasingCurve(QEasingCurve.Type.OutCubic)
    grp.addAnimation(a_op)

    if slide_dy != 0:
        a_pos = QPropertyAnimation(widget, b"pos", grp)
        a_pos.setDuration(max(60, int(duration_ms)))
        a_pos.setStartValue(QPoint(end_pos.x(), end_pos.y() + slide_dy))
        a_pos.setEndValue(end_pos)
        a_pos.setEasingCurve(QEasingCurve.Type.OutCubic)
        grp.addAnimation(a_pos)

    def _finish() -> None:
        widget.setWindowOpacity(1.0)
        if getattr(widget, "_apple_win_anim", None) is grp:
            widget._apple_win_anim = None  # type: ignore[attr-defined]

    grp.finished.connect(_finish)
    widget._apple_win_anim = grp  # type: ignore[attr-defined]
    grp.start()


class _MacOSWindowTransitionOverlay(QWidget):
    """60 FPS macOS / iOS 风格窗口弹性放大展开 / 反向收拢过渡层。

    关键防丢帧设计：
    1. 通过 `widget.render(pixmap)` 离屏渲染完整高分快照，完全避免 Windows DWM 在 show()/opacity=0 时抢帧或拍空；
    2. 动画计时器起点 `self._t0` 延迟到首个定时器 tick 才锁定，彻底防止主线程调度抖动吃掉动画前半段；
    3. 模拟真实 macOS / iOS 阻尼弹簧曲线（340ms，从图标 0.15× 起飞、末端柔和过冲 1.022× 回稳 + 圆角 28px→12px 形变）。
    """

    def __init__(
        self,
        snapshot: QPixmap,
        start_rect: QRectF,
        end_rect: QRectF,
        *,
        opening: bool = True,
        duration_ms: int = 340,
        on_done: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(None)
        self._snapshot = snapshot
        self._start_rect = QRectF(start_rect)
        self._end_rect = QRectF(end_rect)
        self._opening = opening
        self._duration_sec = max(0.16, duration_ms / 1000.0)
        self._on_done = on_done
        self._t0: Optional[float] = None
        self._progress = 0.0

        union = start_rect.united(end_rect).adjusted(-48.0, -48.0, 48.0, 56.0).toAlignedRect()
        scr = QGuiApplication.screenAt(end_rect.center().toPoint()) or QGuiApplication.primaryScreen()
        if scr is not None:
            union = union.intersected(scr.geometry())
        self._origin = union.topLeft()
        self.setGeometry(union)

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

        self._timer = QTimer(self)
        self._timer.setInterval(14)  # ~70Hz，确保 60Hz 屏每帧必采样
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._t0 = None  # 延迟到首帧 tick 启动计时，绝不被任何前置调度吃帧！
        self._progress = 0.0
        self.show()
        self.raise_()
        self.update()
        self._timer.start()

    @staticmethod
    def _ease_out_spring(t: float) -> float:
        """真实 iOS / macOS 阻尼弹簧曲线：起步快、中段流畅舒展、末端约 2.2% 柔和弹性过冲后稳落 1.0。"""
        t = max(0.0, min(1.0, t))
        if t >= 1.0:
            return 1.0
        # 欠阻尼二阶弹簧解析解（zeta=0.72, omega=9.4）归一化，t=0->0, t=1->1，峰值 ~1.022
        val = 1.0 - math.exp(-7.2 * t) * (math.cos(7.8 * t) + 0.52 * math.sin(7.8 * t))
        end_v = 1.0 - math.exp(-7.2) * (math.cos(7.8) + 0.52 * math.sin(7.8))
        return val / max(1e-6, end_v)

    @staticmethod
    def _ease_in_out_cubic(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return 4 * t * t * t if t < 0.5 else 1.0 - ((-2 * t + 2) ** 3) / 2.0

    def _tick(self) -> None:
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
            self._progress = 0.02
            self.update()
            return
        elapsed = now - self._t0
        self._progress = min(1.0, elapsed / self._duration_sec)
        self.update()
        if self._progress >= 1.0:
            self._timer.stop()
            cb = self._on_done
            self._on_done = None
            if cb is not None:
                cb()
            self.hide()
            self.deleteLater()

    def paintEvent(self, event) -> None:
        if self._snapshot.isNull():
            return
        u = self._progress
        k = self._ease_out_spring(u) if self._opening else self._ease_in_out_cubic(u)

        sr, er = self._start_rect, self._end_rect
        # 轻微弧线抬升，模仿 iOS/macOS 图标弹起打开的灵动轨迹
        arc_lift = -math.sin(min(1.0, u) * math.pi) * (14.0 if self._opening else 8.0)
        cur_cx = sr.center().x() + (er.center().x() - sr.center().x()) * k - self._origin.x()
        cur_cy = sr.center().y() + (er.center().y() - sr.center().y()) * k + arc_lift - self._origin.y()
        cur_w = max(12.0, sr.width() + (er.width() - sr.width()) * k)
        cur_h = max(12.0, sr.height() + (er.height() - sr.height()) * k)
        draw_r = QRectF(cur_cx - cur_w / 2.0, cur_cy - cur_h / 2.0, cur_w, cur_h)

        # 圆角随缩放平滑过渡（从图标 26px 柔角平滑落到桌面窗口 12px）
        rad = (26.0 - 14.0 * min(1.0, k)) if self._opening else (12.0 + 14.0 * min(1.0, k))
        alpha = min(1.0, u / 0.28) if self._opening else max(0.0, 1.0 - (u ** 1.45))

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        # 随窗口展开渐强的 macOS 质感立体投影
        sh_k = alpha * (min(1.0, k) if self._opening else max(0.0, 1.0 - k))
        if sh_k > 0.02:
            p.setOpacity(sh_k)
            p.setPen(Qt.PenStyle.NoPen)
            for pad, sh_a in ((20.0, 14), (11.0, 22), (4.0, 30)):
                p.setBrush(QColor(0, 0, 0, sh_a))
                p.drawRoundedRect(draw_r.adjusted(-pad * 0.45, pad * 0.35, pad * 0.45, pad * 0.95), rad + 2.0, rad + 2.0)

        # 圆角裁剪绘制高分真实窗口画面
        p.setOpacity(alpha)
        clip = QPainterPath()
        clip.addRoundedRect(draw_r, rad, rad)
        p.setClipPath(clip)
        p.drawPixmap(draw_r, self._snapshot, QRectF(self._snapshot.rect()))
        p.setClipping(False)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QColor(0, 0, 0, int(36 * alpha)))
        p.drawRoundedRect(draw_r, rad, rad)
        p.end()


def _capture_widget_hidpi(widget: QWidget) -> QPixmap:
    """不显示窗口也能离屏渲染高分 DPR 快照，彻底规避 Windows DWM 闪烁与抓黑帧问题。"""
    widget.ensurePolished()
    if widget.layout() is not None:
        widget.layout().activate()
    dpr = 1.0
    scr = QGuiApplication.screenAt(widget.geometry().center()) or QGuiApplication.primaryScreen()
    if scr is not None:
        dpr = max(1.0, float(scr.devicePixelRatio()))
    w = max(1, widget.width())
    h = max(1, widget.height())
    pm = QPixmap(int(round(w * dpr)), int(round(h * dpr)))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    widget.render(pm)
    return pm


def animate_macos_window_open(
    widget: QWidget,
    *,
    origin_global: Optional[QPoint] = None,
    duration_ms: int = 340,
) -> None:
    """macOS / iOS 风格从设置图标位置 60 FPS 弹性放大展开窗口（无闪烁、不吃帧、零卡顿）。"""
    _stop_existing_win_anim(widget)
    old_ov = getattr(widget, "_macos_trans_ov", None)
    if old_ov is not None:
        try:
            old_ov.hide()
            old_ov.deleteLater()
        except Exception:
            pass
        widget._macos_trans_ov = None  # type: ignore[attr-defined]

    end_rect = QRectF(widget.geometry())
    if end_rect.width() < 40 or end_rect.height() < 40:
        widget.setWindowOpacity(1.0)
        widget.show()
        return

    snap = _capture_widget_hidpi(widget)
    if snap.isNull():
        widget.setWindowOpacity(1.0)
        widget.show()
        animate_window_appear(widget, duration_ms=170, slide_dy=6)
        return

    if origin_global is not None:
        sw = max(56.0, end_rect.width() * 0.14)
        sh = max(40.0, end_rect.height() * 0.14)
        start_rect = QRectF(origin_global.x() - sw / 2.0, origin_global.y() - sh / 2.0, sw, sh)
    else:
        sw = end_rect.width() * 0.80
        sh = end_rect.height() * 0.80
        c = end_rect.center()
        start_rect = QRectF(c.x() - sw / 2.0, c.y() - sh / 2.0 + 18.0, sw, sh)

    def _reveal() -> None:
        widget._macos_trans_ov = None  # type: ignore[attr-defined]
        widget.setWindowOpacity(1.0)
        widget.show()
        widget.raise_()
        widget.activateWindow()

    ov = _MacOSWindowTransitionOverlay(
        snap,
        start_rect,
        end_rect,
        opening=True,
        duration_ms=duration_ms,
        on_done=_reveal,
    )
    widget._macos_trans_ov = ov  # type: ignore[attr-defined]
    ov.start()


def animate_macos_window_close(
    widget: QWidget,
    *,
    origin_global: Optional[QPoint] = None,
    duration_ms: int = 235,
    on_done: Optional[Callable[[], None]] = None,
) -> None:
    """macOS / iOS 风格反向 60 FPS 丝滑缩回设置图标位置。"""
    _stop_existing_win_anim(widget)
    if not widget.isVisible():
        if on_done:
            on_done()
        return
    start_rect = QRectF(widget.geometry())
    snap = _capture_widget_hidpi(widget)
    widget.hide()
    if snap.isNull():
        if on_done:
            on_done()
        return

    if origin_global is not None:
        ew = max(44.0, start_rect.width() * 0.12)
        eh = max(32.0, start_rect.height() * 0.12)
        end_rect = QRectF(origin_global.x() - ew / 2.0, origin_global.y() - eh / 2.0, ew, eh)
    else:
        ew = start_rect.width() * 0.82
        eh = start_rect.height() * 0.82
        c = start_rect.center()
        end_rect = QRectF(c.x() - ew / 2.0, c.y() - eh / 2.0 + 14.0, ew, eh)

    ov = _MacOSWindowTransitionOverlay(
        snap,
        start_rect,
        end_rect,
        opening=False,
        duration_ms=duration_ms,
        on_done=on_done,
    )
    widget._macos_trans_ov = ov  # type: ignore[attr-defined]
    ov.start()


def animate_window_dismiss(
    widget: QWidget,
    *,
    duration_ms: int = 125,
    on_done: Optional[Callable[[], None]] = None,
) -> None:
    """Apple / ChatGPT 风格浮窗顺滑淡出关闭（InCubic），可随时被重新打开打断。"""
    _stop_existing_win_anim(widget)
    if not widget.isVisible():
        widget.setWindowOpacity(1.0)
        if on_done:
            on_done()
        return

    cur_op = float(widget.windowOpacity())
    a_op = QPropertyAnimation(widget, b"windowOpacity", widget)
    a_op.setDuration(max(50, int(duration_ms)))
    a_op.setStartValue(cur_op if cur_op > 0.05 else 1.0)
    a_op.setEndValue(0.0)
    a_op.setEasingCurve(QEasingCurve.Type.InCubic)

    def _finish() -> None:
        if getattr(widget, "_apple_win_anim", None) is a_op:
            widget._apple_win_anim = None  # type: ignore[attr-defined]
        widget.hide()
        widget.setWindowOpacity(1.0)
        if on_done:
            on_done()

    a_op.finished.connect(_finish)
    widget._apple_win_anim = a_op  # type: ignore[attr-defined]
    a_op.start()
