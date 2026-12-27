"""v3.13 Apple iOS 26 液态玻璃滑动指示器 & 全量 60 FPS 矢量动效图标按钮引擎。

核心组件：
1. `draw_liquid_glass_pill`：高还原 iOS 26 Liquid Glass 光学液态玻璃胶囊渲染（运动速度拉伸、半透明玻璃折射、顶部高光棱线、柔和悬浮阴影，静止时平滑回落为精致实心磨砂胶囊）；
2. `LiquidGlassSegmentControl`：水平胶囊分段选择器（兼容 `_PillSegmentControl`，覆盖主题基调、对比度、Token 时间筛选、日志分类与视图切换，支持点击弹簧滑行与按住拖拽跟手）；
3. `LiquidGlassNavRail`：垂直侧边栏导航轨道（设置中心左侧 5 页导航，同款 iOS 26 液态玻璃上下弹性滑行）；
4. `LiquidGlassGridContainer`：通用 2D 液态玻璃选中滑块容器（覆盖 API 6 家服务商 3×2 卡片网格、新手引导第 1 屏双语卡片与第 2 屏 4 步进度胶囊）；
5. `LiquidGlassPillSwitch`：iOS 26 弹簧拉伸胶囊开关（替代生硬跳变的 `_PillSwitch`）；
6. `AnimatedIconButton`：全应用统一 60 FPS 矢量动效图标按钮：
   - 自动按正常 / 悬停 / 选中 / 灰显忙碌状态平滑切换高对比图标色（根治黑底悬停图标消失问题）；
   - `set_busy(True/False)` 耗时操作自动变灰锁点击，同时图标动画在灰态期间持续流畅播放；
   - 专属三段式垃圾桶动效（`trash_2`）：悬停自然掀盖、移开自然合盖、点击纸团抛物线投入桶内并伴随桶身微压回弹再合盖；
   - 覆盖全应用所有图标的专属细腻微动效（刷新旋转、插头脉冲、外链斜箭飞出、下载箭头入托盘、文件夹掀页、眼睛眨眼、叉号旋转、钥匙拧动、柱状图律动、太阳自转、月亮轻摇、勾选弹出等），静止时定时器全自动停止零 CPU 占用。
"""

from __future__ import annotations

import math
import time
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from app.ui.icons import paint_svg_icon
from app.ui.theme import ThemePalette


# ── 工具函数 ──────────────────────────────────────────────────────────────────


def _mix_color(c1: QColor, c2: QColor, t: float) -> QColor:
    k = max(0.0, min(1.0, float(t)))
    return QColor(
        int(round(c1.red() + (c2.red() - c1.red()) * k)),
        int(round(c1.green() + (c2.green() - c1.green()) * k)),
        int(round(c1.blue() + (c2.blue() - c1.blue()) * k)),
        int(round(c1.alpha() + (c2.alpha() - c1.alpha()) * k)),
    )


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, float(t)))
    return 1.0 - (1.0 - t) ** 3


def _ease_out_back(t: float, s: float = 1.65) -> float:
    t = max(0.0, min(1.0, float(t)))
    u = t - 1.0
    return 1.0 + (s + 1.0) * (u ** 3) + s * (u ** 2)


_TRANSPARENT_ICON_CACHE: Dict[int, QIcon] = {}


def _get_transparent_icon(size: int) -> QIcon:
    sz = max(8, int(size))
    cached = _TRANSPARENT_ICON_CACHE.get(sz)
    if cached is not None:
        return cached
    pm = QPixmap(sz, sz)
    pm.fill(Qt.GlobalColor.transparent)
    ico = QIcon(pm)
    _TRANSPARENT_ICON_CACHE[sz] = ico
    return ico


# ── iOS 26 Liquid Glass 核心光学液态玻璃渲染器 ───────────────────────────────


def draw_liquid_glass_pill(
    painter: QPainter,
    rect: QRectF,
    radius: float,
    *,
    is_dark: bool,
    base_bg: QColor,
    border_color: QColor,
    glass_k: float = 0.0,
    stretch_x: float = 0.0,
    stretch_y: float = 0.0,
    accent_ring: Optional[QColor] = None,
) -> None:
    """绘制 Apple iOS 26 Liquid Glass 滑动光学胶囊。

    - `glass_k` ∈ [0, 1]：0 为静止精致实心卡片/胶囊，越大越呈现运动中的液态玻璃透镜膨润、半透折射与锐利镜面高光边；
    - `stretch_x / stretch_y`：沿运动方向的流体形变微拉伸像素量。
    """
    gk = max(0.0, min(1.0, float(glass_k)))
    if rect.width() < 4.0 or rect.height() < 4.0:
        return

    # 流体形变：沿速度轴微拉伸 + 垂直轴轻微液滴光学膨润（对齐 iOS 26 视频液态玻璃气泡观感）
    rx_expand = abs(stretch_x) * 0.58 + gk * 2.2
    ry_expand = abs(stretch_y) * 0.55 + gk * 1.8
    draw_r = rect.adjusted(-rx_expand, -ry_expand, rx_expand, ry_expand)
    rad = min(radius + gk * 2.0, min(draw_r.width(), draw_r.height()) / 2.0)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    # 1. 悬浮环境柔影（移动中液滴轻抬，阴影随之柔和扩张下移）
    sh_lift = 1.2 + 2.2 * gk
    sh_alpha = int((26 if is_dark else 16) + (22 if is_dark else 18) * gk)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(0, 0, 0, sh_alpha))
    painter.drawRoundedRect(draw_r.adjusted(-0.8, sh_lift, 0.8, sh_lift + 1.2 + gk * 1.8), rad + 1.0, rad + 1.0)
    if gk > 0.08:
        painter.setBrush(QColor(0, 0, 0, int(13 * gk)))
        painter.drawRoundedRect(draw_r.adjusted(-2.6, sh_lift + 1.6, 2.6, sh_lift + 3.6), rad + 2.5, rad + 2.5)

    # 2. 光学液态玻璃主体填充（静止时实润，滑动时透出下层微光形成晶莹半透明液态玻璃）
    body_alpha = int(round((242 - 118 * gk) if is_dark else (252 - 110 * gk)))
    fill_col = QColor(base_bg.red(), base_bg.green(), base_bg.blue(), max(92, min(255, body_alpha)))
    painter.setBrush(fill_col)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(draw_r, rad, rad)

    # 3. 液态玻璃内部镜面折射渐变（顶部流光带 + 中央晶透空腔 + 底部焦散回光）
    clip = QPainterPath()
    clip.addRoundedRect(draw_r, rad, rad)
    painter.save()
    painter.setClipPath(clip)

    sheen = QLinearGradient(draw_r.topLeft(), draw_r.bottomLeft())
    if is_dark:
        sheen.setColorAt(0.0, QColor(255, 255, 255, int(24 + 58 * gk)))
        sheen.setColorAt(0.32, QColor(255, 255, 255, int(6 + 14 * gk)))
        sheen.setColorAt(0.68, QColor(255, 255, 255, 0))
        sheen.setColorAt(1.0, QColor(255, 255, 255, int(10 + 36 * gk)))
    else:
        sheen.setColorAt(0.0, QColor(255, 255, 255, int(110 + 135 * gk)))
        sheen.setColorAt(0.36, QColor(255, 255, 255, int(28 + 46 * gk)))
        sheen.setColorAt(0.72, QColor(240, 243, 248, int(10 + 26 * gk)))
        sheen.setColorAt(1.0, QColor(255, 255, 255, int(55 + 115 * gk)))
    painter.setBrush(sheen)
    painter.drawRect(draw_r)

    # 运动态玻璃透镜中心极光折射斑（随滑动方向轻微偏移，呈现真正液体流动的光学折射）
    if gk > 0.04:
        shift_x = max(-10.0, min(10.0, stretch_x * 1.4))
        shift_y = max(-8.0, min(8.0, stretch_y * 1.4))
        spec_center = QPointF(draw_r.center().x() - shift_x * 0.35, draw_r.top() + draw_r.height() * 0.26 - shift_y * 0.25)
        spec_r = max(draw_r.width(), draw_r.height()) * 0.65
        rg = QRadialGradient(spec_center, spec_r)
        peak_a = int((64 if is_dark else 128) * gk)
        rg.setColorAt(0.0, QColor(255, 255, 255, peak_a))
        rg.setColorAt(0.55, QColor(255, 255, 255, int(peak_a * 0.25)))
        rg.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(rg)
        painter.drawRect(draw_r)

    # 顶部 1px 极细镜面内高光弧线
    inner_r = draw_r.adjusted(1.0, 1.0, -1.0, -1.0)
    rim_grad = QLinearGradient(inner_r.topLeft(), inner_r.bottomRight())
    hi_top = int((42 if is_dark else 160) + (120 if is_dark else 90) * gk)
    hi_mid = int((12 if is_dark else 40) + (38 if is_dark else 70) * gk)
    hi_bot = int((26 if is_dark else 95) + (90 if is_dark else 115) * gk)
    rim_grad.setColorAt(0.0, QColor(255, 255, 255, min(255, hi_top)))
    rim_grad.setColorAt(0.45, QColor(255, 255, 255, min(255, hi_mid)))
    rim_grad.setColorAt(1.0, QColor(255, 255, 255, min(255, hi_bot)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(rim_grad, 1.15 + 0.55 * gk))
    painter.drawRoundedRect(inner_r, max(1.0, rad - 1.0), max(1.0, rad - 1.0))
    painter.restore()

    # 4. 外描边收口（静止时主题发丝边 / 可选强调边；滑行时增强光学外廓对比确保浅底上也清晰晶莹）
    outer_r = draw_r.adjusted(0.5, 0.5, -0.5, -0.5)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    if accent_ring is not None:
        ring_col = _mix_color(accent_ring, QColor(255, 255, 255, 210) if is_dark else accent_ring, gk * 0.25)
        painter.setPen(QPen(ring_col, 1.55 + 0.25 * gk))
    else:
        edge_boost = QColor(255, 255, 255, int(65 + 75 * gk)) if is_dark else QColor(0, 0, 0, int(24 + 26 * gk))
        edge_col = _mix_color(border_color, edge_boost, gk)
        painter.setPen(QPen(edge_col, 1.0 + 0.2 * gk))
    painter.drawRoundedRect(outer_r, rad, rad)
    painter.restore()


# ── 60 FPS 全量矢量动效图标按钮 ──────────────────────────────────────────────


class AnimatedIconButton(QPushButton):
    """全应用统一 60 FPS 动效图标按钮。

    - 支持所有 Lucide 图标专属微动效 + 专属三段式垃圾桶动效（悬停开盖 / 移开合盖 / 点击扔垃圾）；
    - 自动平滑过渡正常 / 悬停 / 选中 / 灰态图标颜色，彻底解决深色悬停时图标隐身问题；
    - `set_busy(True)` 进入耗时操作变灰态，同时图标动效持续流畅播放直至 `set_busy(False)`。
    """

    def __init__(
        self,
        text: str = "",
        icon_name: str = "",
        *,
        icon_size: int = 14,
        stroke_width: float = 1.85,
        icon_gap: int = 6,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(text, parent)
        self._icon_name: str = icon_name
        self._icon_size: int = int(icon_size)
        self._stroke_width: float = float(stroke_width)
        self._icon_gap: int = int(icon_gap)

        self._color_normal = QColor("#111111")
        self._color_hover = QColor("#111111")
        self._color_checked = QColor("#111111")
        self._color_disabled = QColor("#8E8E93")

        self._hovered: bool = False
        self._pressed: bool = False
        self._busy: bool = False
        self._hover_t: float = 0.0
        self._click_t: float = 1.0  # 0..1，>=1 表示已结束
        self._busy_phase: float = 0.0
        self._spin_angle: float = 0.0  # 持续旋转角（供 refresh_cw / rotate_ccw 平滑归位）

        # 专属垃圾桶三段动效状态
        self._trash_lid_open: float = 0.0  # 0.0 闭合 .. 1.0 悬停掀开 (点击期间可到 1.25)
        self._trash_lid_vel: float = 0.0
        self._trash_throw_t: float = 1.0  # 0..1 扔垃圾动画进度，>=1 表示未进行
        self._qa_forced_trash: bool = False

        self._last_ts: float = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60fps，静止自动停零 CPU
        self._timer.timeout.connect(self._tick)

        self._sync_placeholder_icon()

    @property
    def icon_name(self) -> str:
        return self._icon_name

    @property
    def is_busy(self) -> bool:
        return self._busy

    def _sync_placeholder_icon(self) -> None:
        if self._icon_name:
            super().setIcon(_get_transparent_icon(self._icon_size))
            super().setIconSize(QSize(self._icon_size, self._icon_size))
        else:
            super().setIcon(QIcon())

    def set_icon_name(self, icon_name: str, *, trigger_anim: bool = False) -> None:
        changed = icon_name != self._icon_name
        self._icon_name = icon_name
        self._sync_placeholder_icon()
        if trigger_anim or changed:
            self.trigger_click_anim()
        else:
            self.update()

    def set_icon_colors(
        self,
        *,
        normal: str,
        hover: Optional[str] = None,
        checked: Optional[str] = None,
        disabled: Optional[str] = None,
    ) -> None:
        self._color_normal = QColor(normal)
        self._color_hover = QColor(hover or normal)
        self._color_checked = QColor(checked or normal)
        self._color_disabled = QColor(disabled or "#9A9AA0")
        self.update()

    def set_busy(self, busy: bool) -> None:
        """进入或退出耗时操作忙碌态：按钮变灰并禁用连点，但图标动效持续 60 FPS 播放！"""
        busy = bool(busy)
        if busy == self._busy:
            return
        self._busy = busy
        self.setProperty("busy", "true" if busy else "false")
        st = self.style()
        if st is not None:
            st.unpolish(self)
            st.polish(self)
        self.setEnabled(not busy)
        if busy:
            self._hovered = False
            self._pressed = False
            self._wake()
        else:
            self._wake()
        self.update()

    def trigger_click_anim(self) -> None:
        self._qa_forced_trash = False
        self._click_t = 0.0
        if self._icon_name == "trash_2":
            self._trash_throw_t = 0.0
            self._trash_lid_open = max(self._trash_lid_open, 0.72)
        self._wake()

    def set_trash_preview_state(self, *, lid_open: float = 0.0, throw_t: float = 1.0, hovered: bool = False) -> None:
        """供离屏视觉 QA 确定性捕捉垃圾桶任意阶段帧。"""
        self._qa_forced_trash = True
        self._hovered = hovered
        self._hover_t = 1.0 if hovered else 0.0
        self._trash_lid_open = float(lid_open)
        self._trash_throw_t = float(throw_t)
        self._timer.stop()
        self.update()

    def set_hover_preview_for_qa(self, hovered: bool) -> None:
        """供离屏 QA 验证悬停高对比图标色与悬停微动效。"""
        self._hovered = bool(hovered)
        self._hover_t = 1.0 if hovered else 0.0
        self.update()

    def _wake(self) -> None:
        self._last_ts = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    def enterEvent(self, event) -> None:
        self._qa_forced_trash = False
        self._hovered = True
        self._wake()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._qa_forced_trash = False
        self._hovered = False
        self._pressed = False
        self._wake()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._pressed = True
            self.trigger_click_anim()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._pressed:
            self._pressed = False
            self._wake()
        super().mouseReleaseEvent(event)

    def _active_icon_color(self) -> QColor:
        if self._busy or not self.isEnabled():
            return QColor(self._color_disabled)
        base = self._color_checked if self.isChecked() else self._color_normal
        return _mix_color(base, self._color_hover, self._hover_t)

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.05, now - self._last_ts))
        self._last_ts = now

        target_h = 1.0 if (self._hovered and self.isEnabled() and not self._busy) else 0.0
        self._hover_t += (target_h - self._hover_t) * min(1.0, dt * 18.0)

        if self._click_t < 1.0:
            dur = 0.46 if self._icon_name in ("refresh_cw", "rotate_ccw", "check", "key") else 0.36
            self._click_t = min(1.0, self._click_t + dt / dur)

        keep_alive = False
        if self._busy:
            self._busy_phase += dt
            if self._icon_name == "refresh_cw":
                self._spin_angle = (self._spin_angle + dt * 360.0) % 360.0
            elif self._icon_name == "rotate_ccw":
                self._spin_angle = (self._spin_angle - dt * 360.0) % 360.0
            keep_alive = True
        else:
            # 退出忙碌后若是旋转类图标，顺滑转完余角归零，不生硬跳回
            if self._icon_name in ("refresh_cw", "rotate_ccw") and self._spin_angle > 1.5 and self._spin_angle < 358.5:
                step_deg = dt * 420.0
                if self._icon_name == "refresh_cw":
                    rem = 360.0 - self._spin_angle
                    self._spin_angle = 0.0 if rem <= step_deg else (self._spin_angle + step_deg)
                else:
                    rem = self._spin_angle
                    self._spin_angle = 0.0 if rem <= step_deg else (self._spin_angle - step_deg)
                keep_alive = True
            else:
                self._spin_angle = 0.0

        # 播报中停止按钮持续轻柔律动
        if self._icon_name == "square" and self.property("livePlaying") == "true":
            self._busy_phase += dt
            keep_alive = True

        # 专属垃圾桶弹簧掀盖 + 抛物线投掷状态机
        if self._icon_name == "trash_2" and not self._qa_forced_trash:
            if self._trash_throw_t < 1.0:
                self._trash_throw_t = min(1.0, self._trash_throw_t + dt / 0.72)
                keep_alive = True
            # 盖子目标角系数：投掷前段 0..0.60 大开 (1.22)，后段 0.60..1.0 合拢；平时跟随悬停 0 <-> 1.0
            if self._trash_throw_t < 0.60:
                lid_target = 1.24
            elif self._trash_throw_t < 0.99:
                u_close = (self._trash_throw_t - 0.60) / 0.39
                lid_target = 1.24 * (1.0 - _ease_out_cubic(u_close))
            else:
                lid_target = 1.0 if (self._hovered and self.isEnabled()) else 0.0
            stiff = 260.0 if lid_target > self._trash_lid_open else 220.0
            damp = 19.5
            self._trash_lid_vel += ((lid_target - self._trash_lid_open) * stiff - self._trash_lid_vel * damp) * dt
            self._trash_lid_open = max(-0.04, min(1.38, self._trash_lid_open + self._trash_lid_vel * dt))
            if abs(self._trash_lid_open - lid_target) > 0.008 or abs(self._trash_lid_vel) > 0.03:
                keep_alive = True
            else:
                self._trash_lid_open = max(0.0, lid_target)
                self._trash_lid_vel = 0.0

        done_h = abs(self._hover_t - target_h) < 0.01
        done_c = self._click_t >= 0.995
        if done_h and done_c and not keep_alive:
            self._hover_t = target_h
            self._click_t = 1.0
            self._timer.stop()
        self.update()

    def _compute_icon_rect(self) -> QRectF:
        """与 Qt QPushButton 透明占位图标严丝合缝对齐的图标绘制矩形。"""
        sz = float(self._icon_size)
        w, h = float(self.width()), float(self.height())
        txt = self.text()
        if not txt:
            return QRectF((w - sz) / 2.0, (h - sz) / 2.0, sz, sz)

        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        cr = self.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, opt, self)
        cy = cr.top() + (cr.height() - sz) / 2.0

        # 左对齐导航按钮（QPushButton#navBtn 有 text-align: left）
        if self.objectName() == "navBtn":
            return QRectF(float(cr.left()), cy, sz, sz)

        # 默认居中排布：精确对齐 Windows Qt StyleSheetStyle 图标与文字间距（留出清爽 5px Apple 呼吸空隙）
        fm = self.fontMetrics()
        tw = float(fm.horizontalAdvance(txt))
        gap = 7.5
        total_w = sz + gap + tw
        ix = float(cr.left()) + max(0.0, (float(cr.width()) - total_w) / 2.0) - 1.0
        return QRectF(ix, cy, sz, sz)

    # ── 专属矢量绘制器（全部 24×24 坐标系精确缩放，任意 DPI 锐利抗锯齿） ────

    def _draw_trash_can(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        """专属三段式垃圾桶动效：
        1. 悬停进入：桶盖绕左侧铰链自然向上掀开（带 Apple 弹簧柔和回弹）；
        2. 移开鼠标：桶盖自然合上；
        3. 点击执行：纸团从右上方沿抛物线飞入敞开的桶口并落入桶身，触发桶身微压回弹，随后桶盖优雅合拢！
        """
        sx = rect.width() / 24.0
        sy = rect.height() / 24.0
        p.save()
        p.translate(rect.left(), rect.top())
        p.scale(sx, sy)

        pen = QPen(col, self._stroke_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)

        # 投掷阶段桶身接住垃圾的微压回弹（t ∈ [0.46, 0.72]）
        bin_sx, bin_sy = 1.0, 1.0
        t_th = self._trash_throw_t
        if 0.44 <= t_th <= 0.74:
            u = (t_th - 0.44) / 0.30
            squash = math.sin(u * math.pi) * (1.0 - 0.35 * u)
            bin_sx = 1.0 + 0.13 * squash
            bin_sy = 1.0 - 0.12 * squash

        # 1. 垃圾/纸团抛物线投入动画（在桶身之前/内层绘制，低于桶口 y=9.0 后被桶身前壁自然遮挡！）
        if 0.05 <= t_th <= 0.55:
            u_arc = (t_th - 0.05) / 0.50
            # 抛物线起点 (21.0, 0.8) -> 顶点 (16.2, -3.6) -> 落入桶内 (12.1, 13.8)
            p0 = QPointF(21.0, 0.8)
            p1 = QPointF(16.2, -3.6)
            p2 = QPointF(12.1, 13.8)

            def _eval_arc(u_val: float) -> Tuple[float, float]:
                om = 1.0 - u_val
                return (
                    om * om * p0.x() + 2 * om * u_val * p1.x() + u_val * u_val * p2.x(),
                    om * om * p0.y() + 2 * om * u_val * p1.y() + u_val * u_val * p2.y(),
                )

            bx, by = _eval_arc(u_arc)

            # 进入桶口后逐渐淡入桶内，绝不穿出桶壁外侧
            alpha_k = min(1.0, u_arc / 0.14) * (1.0 if by < 9.2 else max(0.0, 1.0 - (by - 9.2) / 3.8))
            if alpha_k > 0.02:
                p.save()
                # 仅在桶口上方与桶腔内部可见
                clip_above = QPainterPath()
                clip_above.addRect(QRectF(-6.0, -9.0, 36.0, 18.0))
                clip_in = QPainterPath()
                clip_in.moveTo(6.4, 8.8)
                clip_in.lineTo(17.6, 8.8)
                clip_in.lineTo(16.4, 20.6)
                clip_in.lineTo(7.6, 20.6)
                clip_in.closeSubpath()
                p.setClipPath(clip_above.united(clip_in))

                # 精致轻盈抛物拖尾微点（13px 小按钮上也能一眼看出投掷弧线！）
                if 0.14 <= u_arc <= 0.68:
                    tx_t, ty_t = _eval_arc(max(0.0, u_arc - 0.14))
                    p.setPen(Qt.PenStyle.NoPen)
                    p.setBrush(QColor(col.red(), col.green(), col.blue(), int(col.alpha() * alpha_k * 0.42)))
                    p.drawEllipse(QPointF(tx_t, ty_t), 1.15, 1.15)

                p.translate(bx, by)
                p.rotate(u_arc * 240.0)
                trash_col = QColor(col.red(), col.green(), col.blue(), int(col.alpha() * alpha_k))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(trash_col)
                # 精致揉皱纸团微团（饱满清晰，小尺寸依然一眼可读）
                pellet = QPainterPath()
                pts = [
                    QPointF(-2.45, -0.8),
                    QPointF(-0.55, -2.45),
                    QPointF(2.25, -1.35),
                    QPointF(2.45, 1.25),
                    QPointF(0.15, 2.35),
                    QPointF(-2.1, 1.5),
                ]
                pellet.moveTo(pts[0])
                for pt in pts[1:]:
                    pellet.lineTo(pt)
                pellet.closeSubpath()
                p.drawPath(pellet)
                p.restore()

        # 2. 桶身与两条竖棱（以底边中心 (12, 21) 为基准弹性微压）
        p.save()
        p.translate(12.0, 21.2)
        p.scale(bin_sx, bin_sy)
        p.translate(-12.0, -21.2)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        body = QPainterPath()
        body.moveTo(5.8, 8.4)
        body.lineTo(7.0, 19.6)
        body.quadTo(7.2, 21.2, 8.9, 21.2)
        body.lineTo(15.1, 21.2)
        body.quadTo(16.8, 21.2, 17.0, 19.6)
        body.lineTo(18.2, 8.4)
        p.drawPath(body)

        # 两条优雅内肋
        p.drawLine(QPointF(10.1, 11.8), QPointF(10.5, 17.9))
        p.drawLine(QPointF(13.9, 11.8), QPointF(13.5, 17.9))
        p.restore()

        # 3. 独立铰链桶盖（绕左侧铰点 (4.4, 7.6) 顺滑向上掀开，最高约 -45°）
        lid_deg = max(0.0, self._trash_lid_open) * 37.0
        lid_lift_y = -min(1.5, max(0.0, self._trash_lid_open) * 1.15)
        p.save()
        p.translate(4.4, 7.6 + lid_lift_y)
        p.rotate(-lid_deg)
        p.translate(-4.4, -7.6)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # 盖板横梁
        p.drawLine(QPointF(3.6, 7.6), QPointF(20.4, 7.6))
        # 盖顶小提手
        handle = QPainterPath()
        handle.moveTo(9.2, 7.6)
        handle.lineTo(9.2, 5.2)
        handle.quadTo(9.2, 4.1, 10.3, 4.1)
        handle.lineTo(13.7, 4.1)
        handle.quadTo(14.8, 4.1, 14.8, 5.2)
        handle.lineTo(14.8, 7.6)
        p.drawPath(handle)
        p.restore()

        p.restore()

    def _draw_external_link(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        """外链图标：静止方框 + 独立斜向箭头（悬停顺滑向右上方探出，点击轻盈弹出）。"""
        sx, sy = rect.width() / 24.0, rect.height() / 24.0
        p.save()
        p.translate(rect.left(), rect.top())
        p.scale(sx, sy)
        pen = QPen(col, self._stroke_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        # 左下角缺口方框
        box = QPainterPath()
        box.moveTo(18.0, 13.0)
        box.lineTo(18.0, 19.0)
        box.quadTo(18.0, 21.0, 16.0, 21.0)
        box.lineTo(5.0, 21.0)
        box.quadTo(3.0, 21.0, 3.0, 19.0)
        box.lineTo(3.0, 8.0)
        box.quadTo(3.0, 6.0, 5.0, 6.0)
        box.lineTo(11.0, 6.0)
        p.drawPath(box)

        # 斜箭滑移位移
        click_bump = math.sin(self._click_t * math.pi) * 2.2 if self._click_t < 1.0 else 0.0
        shift = self._hover_t * 2.0 + click_bump
        p.translate(shift, -shift)
        p.drawLine(QPointF(10.0, 14.0), QPointF(20.6, 3.4))
        arr = QPainterPath()
        arr.moveTo(15.0, 3.4)
        arr.lineTo(20.6, 3.4)
        arr.lineTo(20.6, 9.0)
        p.drawPath(arr)
        p.restore()

    def _draw_download(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        """下载/导出图标：底座托盘稳固不动，向下箭头随悬停/点击自然滑落入槽回弹。"""
        sx, sy = rect.width() / 24.0, rect.height() / 24.0
        p.save()
        p.translate(rect.left(), rect.top())
        p.scale(sx, sy)
        pen = QPen(col, self._stroke_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        tray = QPainterPath()
        tray.moveTo(21.0, 15.0)
        tray.lineTo(21.0, 19.0)
        tray.quadTo(21.0, 21.0, 19.0, 21.0)
        tray.lineTo(5.0, 21.0)
        tray.quadTo(3.0, 21.0, 3.0, 19.0)
        tray.lineTo(3.0, 15.0)
        p.drawPath(tray)

        dy = self._hover_t * 1.9
        if self._click_t < 1.0:
            dy += math.sin(self._click_t * math.pi) * 2.6
        if self._busy:
            dy = math.sin(self._busy_phase * 5.2) * 2.2 + 0.8
        p.translate(0.0, dy)
        p.drawLine(QPointF(12.0, 3.0), QPointF(12.0, 14.6))
        head = QPainterPath()
        head.moveTo(7.0, 9.8)
        head.lineTo(12.0, 14.8)
        head.lineTo(17.0, 9.8)
        p.drawPath(head)
        p.restore()

    def _draw_folder_open(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        """文件夹图标：悬停/点击时前盖自然微微掀开弹出。"""
        sx, sy = rect.width() / 24.0, rect.height() / 24.0
        p.save()
        p.translate(rect.left(), rect.top())
        p.scale(sx, sy)
        pen = QPen(col, self._stroke_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        open_k = self._hover_t * 0.75 + (math.sin(self._click_t * math.pi) * 0.65 if self._click_t < 1.0 else 0.0)
        # 背面文件夹标签
        back = QPainterPath()
        back.moveTo(2.4, 9.4)
        back.lineTo(2.4, 6.0)
        back.quadTo(2.4, 4.2, 4.2, 4.2)
        back.lineTo(9.0, 4.2)
        back.lineTo(11.0, 6.4)
        back.lineTo(19.6, 6.4)
        back.quadTo(21.4, 6.4, 21.4, 8.2)
        back.lineTo(21.4, 9.4)
        p.drawPath(back)

        # 前页随 open_k 轻轻向上掀倾
        p.save()
        p.translate(12.0, 19.2)
        p.scale(1.0 + 0.04 * open_k, 1.0 - 0.14 * open_k)
        p.translate(-12.0, -19.2)
        front = QPainterPath()
        front.moveTo(2.2 - open_k * 0.9, 9.4 + open_k * 0.6)
        front.lineTo(21.8 + open_k * 0.9, 9.4 + open_k * 0.6)
        front.lineTo(20.2, 18.4)
        front.quadTo(20.0, 20.0, 18.4, 20.0)
        front.lineTo(5.6, 20.0)
        front.quadTo(4.0, 20.0, 3.8, 18.4)
        front.closeSubpath()
        p.drawPath(front)
        p.restore()
        p.restore()

    def _draw_bar_chart(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        """柱状图图标：悬停/选中时三根柱子像呼吸波形一样优雅起伏。"""
        sx, sy = rect.width() / 24.0, rect.height() / 24.0
        p.save()
        p.translate(rect.left(), rect.top())
        p.scale(sx, sy)
        pen = QPen(col, self._stroke_width + 0.25, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)

        wave = self._hover_t * 0.8 + (math.sin(self._click_t * math.pi) * 1.1 if self._click_t < 1.0 else 0.0)
        t_c = self._click_t if self._click_t < 1.0 else (0.5 if self._hovered else 0.0)
        h_l = 14.0 - wave * 3.0 * abs(math.sin(t_c * math.pi * 1.5 + 0.2))
        h_m = 4.2 + wave * 2.2 * abs(math.sin(t_c * math.pi * 1.5 + 1.1))
        h_r = 10.0 - wave * 3.4 * abs(math.sin(t_c * math.pi * 1.5 + 2.0))
        p.drawLine(QPointF(6.0, 20.0), QPointF(6.0, max(4.0, h_l)))
        p.drawLine(QPointF(12.0, 20.0), QPointF(12.0, max(3.5, h_m)))
        p.drawLine(QPointF(18.0, 20.0), QPointF(18.0, max(4.0, h_r)))
        p.restore()

    def _draw_busy_audio_bars(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        """试听合成中（变灰忙碌态）：3 根精致极简单色音律条持续轻快律动。"""
        sx, sy = rect.width() / 24.0, rect.height() / 24.0
        p.save()
        p.translate(rect.left(), rect.top())
        p.scale(sx, sy)
        pen = QPen(col, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        ph = self._busy_phase * 7.2
        for idx, x in enumerate((6.2, 12.0, 17.8)):
            amp = 2.8 + 5.8 * (0.5 + 0.5 * math.sin(ph + idx * 1.35))
            p.drawLine(QPointF(x, 12.0 - amp), QPointF(x, 12.0 + amp))
        p.restore()

    def _draw_plug_icon(self, p: QPainter, rect: QRectF, col: QColor, col_hex: str) -> None:
        """插头连接图标：悬停/点击推进插入感；忙碌测速期间在灰态下持续呼吸推拉 + 顶端点亮连接脉冲波。"""
        cx, cy = rect.center().x(), rect.center().y()
        p.save()
        if self._busy:
            # 持续连接推拉 + 上方脉冲弧
            osc = math.sin(self._busy_phase * 5.6)
            dy = osc * 1.5
            p.translate(0.0, dy)
            paint_svg_icon(p, "plug", rect, color=col_hex, stroke_width=self._stroke_width)
            # 连接脉冲涟漪点
            pulse_u = (self._busy_phase * 1.6) % 1.0
            rad = rect.width() * (0.18 + 0.34 * pulse_u)
            pa = int(col.alpha() * (1.0 - pulse_u) * 0.85)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), pa), 1.3))
            p.drawArc(
                QRectF(cx - rad, rect.top() - rad * 0.35, rad * 2.0, rad * 2.0),
                35 * 16,
                110 * 16,
            )
        else:
            dy = -self._hover_t * 1.2
            if self._click_t < 1.0:
                dy -= math.sin(self._click_t * math.pi) * 2.4
            p.translate(0.0, dy)
            paint_svg_icon(p, "plug", rect, color=col_hex, stroke_width=self._stroke_width)
        p.restore()

    def _draw_generic_animated_svg(self, p: QPainter, rect: QRectF, col: QColor) -> None:
        col_hex = col.name()
        name = self._icon_name
        cx, cy = rect.center().x(), rect.center().y()
        ht = self._hover_t
        ct = self._click_t
        click_wave = math.sin(ct * math.pi) if ct < 1.0 else 0.0

        # 专属程序化图标分支
        if name == "trash_2":
            self._draw_trash_can(p, rect, col)
            return
        if name == "external_link":
            self._draw_external_link(p, rect, col)
            return
        if name == "download":
            self._draw_download(p, rect, col)
            return
        if name == "folder_open":
            self._draw_folder_open(p, rect, col)
            return
        if name == "bar_chart_2":
            self._draw_bar_chart(p, rect, col)
            return
        if name == "plug":
            self._draw_plug_icon(p, rect, col, col_hex)
            return
        if self._busy and name in ("play", "loader", "volume_2"):
            self._draw_busy_audio_bars(p, rect, col)
            return

        # 通用 SVG 图标 + 针对每个图标语义定制的细腻几何变换
        rot = 0.0
        sx, sy = 1.0, 1.0
        tx, ty = 0.0, 0.0

        if name == "refresh_cw":
            if self._busy or self._spin_angle > 0.5:
                rot = self._spin_angle
            else:
                rot = ht * 42.0 + (_ease_out_cubic(ct) * 360.0 if ct < 1.0 else 0.0)
        elif name == "rotate_ccw":
            if self._busy or self._spin_angle > 0.5:
                rot = self._spin_angle
            else:
                rot = -ht * 38.0 - (_ease_out_cubic(ct) * 360.0 if ct < 1.0 else 0.0)
        elif name == "x":
            rot = ht * 90.0 + (_ease_out_cubic(ct) * 90.0 if ct < 1.0 else 0.0)
            sc = 1.0 + 0.06 * ht - 0.10 * click_wave
            sx = sy = sc
        elif name in ("eye", "eye_off"):
            # 真实眨眼：点击瞬间纵向闭合到 0.12× 再弹回
            blink = (1.0 - 0.88 * math.sin(ct * math.pi)) if ct < 1.0 else 1.0
            sx = 1.0 + 0.06 * ht
            sy = (1.0 + 0.06 * ht) * blink
        elif name == "sparkles":
            rot = ht * 18.0 + (_ease_out_cubic(ct) * 90.0 if ct < 1.0 else 0.0)
            sc = 1.0 + 0.10 * ht + 0.16 * click_wave
            sx = sy = sc
        elif name == "zap":
            rot = -ht * 10.0 + (math.sin(ct * math.pi * 3.0) * 14.0 * (1.0 - ct) if ct < 1.0 else 0.0)
            sc = 1.0 + 0.09 * ht + 0.14 * click_wave
            sx = sy = sc
        elif name == "check":
            sc = 1.0 + 0.08 * ht + 0.22 * click_wave
            sx = sy = sc
        elif name == "play":
            tx = ht * 1.4 + click_wave * 2.0
            sc = 1.0 + 0.08 * ht + 0.12 * click_wave
            sx = sy = sc
        elif name == "square":
            if self.property("livePlaying") == "true":
                pulse = 0.08 * math.sin(self._busy_phase * 6.4)
                sx = sy = 1.0 + pulse
            else:
                sc = 1.0 + 0.06 * ht - 0.12 * click_wave
                sx = sy = sc
        elif name == "pause":
            sx = 1.0 + 0.10 * ht + 0.12 * click_wave
            sy = 1.0 - 0.05 * click_wave
        elif name == "sun":
            rot = ht * 45.0 + (_ease_out_cubic(ct) * 90.0 if ct < 1.0 else 0.0)
            sc = 1.0 + 0.08 * ht + 0.10 * click_wave
            sx = sy = sc
        elif name == "moon":
            rot = -ht * 18.0 + (math.sin(ct * math.pi * 2.0) * -20.0 * (1.0 - ct) if ct < 1.0 else 0.0)
            sc = 1.0 + 0.06 * ht
            sx = sy = sc
        elif name == "monitor":
            ty = -ht * 1.1 - click_wave * 2.0
            sc = 1.0 + 0.06 * ht
            sx = sy = sc
        elif name == "key":
            rot = -ht * 16.0 + (math.sin(ct * math.pi * 2.0) * -24.0 * (1.0 - ct) if ct < 1.0 else 0.0)
            sc = 1.0 + 0.06 * ht
            sx = sy = sc
        elif name == "palette":
            rot = -ht * 12.0 + (math.sin(ct * math.pi * 2.0) * 14.0 * (1.0 - ct) if ct < 1.0 else 0.0)
            ty = -ht * 0.9
            sc = 1.0 + 0.06 * ht
            sx = sy = sc
        elif name == "mic":
            ty = -ht * 1.2 - click_wave * 2.2
            sc = 1.0 + 0.07 * ht + 0.08 * click_wave
            sx = sy = sc
        elif name == "file_text":
            ty = -ht * 1.1 - click_wave * 1.8
            rot = ht * 4.0
        elif name == "settings":
            rot = ht * 45.0 + (_ease_out_cubic(ct) * 120.0 if ct < 1.0 else 0.0)
        else:
            sc = 1.0 + 0.08 * ht + 0.14 * click_wave
            sx = sy = sc

        p.save()
        p.translate(cx + tx, cy + ty)
        if abs(rot) > 0.05:
            p.rotate(rot)
        if abs(sx - 1.0) > 0.002 or abs(sy - 1.0) > 0.002:
            p.scale(sx, sy)
        p.translate(-cx, -cy)
        paint_svg_icon(p, name, rect, color=col_hex, stroke_width=self._stroke_width)
        p.restore()

    def paintEvent(self, event) -> None:
        # 1. 原生绘制背景、边框与完美居中/左对齐文本（图标区由透明占位图标留出精确空位）
        super().paintEvent(event)
        if not self._icon_name:
            return
        # 2. 在精确图标区域上实时 60 FPS 叠加高对比度矢量动效图标
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        col = self._active_icon_color()
        rect = self._compute_icon_rect()
        self._draw_generic_animated_svg(p, rect, col)
        p.end()


# ── iOS 26 液态玻璃弹簧水平分段选择器（图 1 及全部同类分段控件） ──────────────


class LiquidGlassSegmentControl(QFrame):
    """图 1 同款胶囊分段选择器 + Apple iOS 26 Liquid Glass 弹性液态玻璃滑动指示器。

    - 支持点击丝滑弹跳滑行 + 按住左右拖动实时跟手变形；
    - 图标项自动使用 `AnimatedIconButton`（如太阳旋转、月亮轻摇、显示器轻跃）；
    - 与原 `_PillSegmentControl` 保持 100% API 兼容（`.value` / `.set_value` / `.set_labels` / `.apply_palette` / `value_changed`）。
    """

    value_changed = Signal(str)

    def __init__(
        self,
        items: List[Tuple[str, str, Optional[str]]],
        initial: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("segOuter")
        self._items = list(items)
        self._buttons: Dict[str, QPushButton] = {}
        self._order: List[str] = []
        self._value: str = initial or (items[0][0] if items else "")

        # 液态玻璃弹簧状态
        self._cur_x: float = 0.0
        self._cur_w: float = 0.0
        self._vx: float = 0.0
        self._vw: float = 0.0
        self._initialized: bool = False
        self._press_boost: float = 0.0
        self._pressing: bool = False
        self._scrubbing: bool = False
        self._drag_origin_x: float = 0.0
        self._qa_glass_override: Optional[float] = None
        self._last_ts: float = time.monotonic()

        self._is_dark: bool = False
        self._pill_bg = QColor("#FFFFFF")
        self._pill_border = QColor(0, 0, 0, 26)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(2)
        for key, text, icon_name in self._items:
            if icon_name:
                btn: QPushButton = AnimatedIconButton(text, icon_name, icon_size=14, stroke_width=1.85, parent=self)
            else:
                btn = QPushButton(text, self)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setCheckable(True)
            btn.setProperty("segKey", key)
            btn.setProperty("segIcon", icon_name or "")
            if icon_name and not text:
                btn.setFixedSize(36, 28)
            else:
                btn.setFixedHeight(28)
            btn.clicked.connect(lambda _chk=False, k=key: self.set_value(k, emit_signal=True))
            btn.installEventFilter(self)
            lay.addWidget(btn)
            self._buttons[key] = btn
            self._order.append(key)
        self._sync_checked()

    @property
    def value(self) -> str:
        return self._value

    def set_labels(self, label_map: Dict[str, str]) -> None:
        for k, txt in label_map.items():
            if k in self._buttons:
                self._buttons[k].setText(txt)
        QTimer.singleShot(0, self._snap_to_current)

    def set_value(self, key: str, *, emit_signal: bool = False, animate: bool = True) -> None:
        if key not in self._buttons:
            return
        changed = key != self._value
        self._value = key
        self._sync_checked()
        btn = self._buttons[key]
        if isinstance(btn, AnimatedIconButton) and animate:
            btn.trigger_click_anim()
        if not animate or not self._initialized or not self.isVisible():
            self._snap_to_current()
        else:
            self._qa_glass_override = None
            self._wake()
        if emit_signal and changed:
            self.value_changed.emit(key)

    def set_glide_preview_for_qa(self, from_key: str, to_key: str, progress: float = 0.45) -> None:
        """供离屏视觉 QA 确定性捕捉水平液态玻璃滑行中段拉伸与折射帧。"""
        if from_key not in self._buttons or to_key not in self._buttons:
            return
        self.ensurePolished()
        if self.layout() is not None:
            self.layout().activate()
        g1 = self._buttons[from_key].geometry()
        g2 = self._buttons[to_key].geometry()
        u = max(0.0, min(1.0, float(progress)))
        self._cur_x = g1.x() + (g2.x() - g1.x()) * u
        self._cur_w = g1.width() + (g2.width() - g1.width()) * u
        self._vx = (g2.x() - g1.x()) * 4.8 * math.sin(u * math.pi)
        self._initialized = True
        self._qa_glass_override = max(0.15, math.sin(u * math.pi) * 0.95)
        self._timer.stop()
        self.update()

    def _sync_checked(self) -> None:
        for k, btn in self._buttons.items():
            btn.setChecked(k == self._value)

    def _target_geom(self) -> Optional[QRectF]:
        btn = self._buttons.get(self._value)
        if btn is None or btn.width() < 2:
            return None
        return QRectF(btn.geometry())

    def _snap_to_current(self) -> None:
        g = self._target_geom()
        if g is None:
            return
        self._cur_x = g.x()
        self._cur_w = g.width()
        self._vx = 0.0
        self._vw = 0.0
        self._initialized = True
        self._qa_glass_override = None
        self.update()

    def _wake(self) -> None:
        self._last_ts = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    def _key_at_x(self, local_x: float) -> Optional[str]:
        best_k: Optional[str] = None
        best_dist = 1e9
        for k in self._order:
            g = self._buttons[k].geometry()
            if g.left() <= local_x <= g.right():
                return k
            d = abs(local_x - g.center().x())
            if d < best_dist:
                best_dist = d
                best_k = k
        return best_k

    def eventFilter(self, obj, event) -> bool:
        et = event.type()
        if et == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
            if event.button() == Qt.MouseButton.LeftButton:
                self._pressing = True
                self._scrubbing = False
                self._qa_glass_override = None
                self._drag_origin_x = obj.mapTo(self, event.position().toPoint()).x()
                self._wake()
        elif et == QEvent.Type.MouseMove and isinstance(event, QMouseEvent):
            if self._pressing and (event.buttons() & Qt.MouseButton.LeftButton):
                lx = float(obj.mapTo(self, event.position().toPoint()).x())
                if abs(lx - self._drag_origin_x) > 8.0:
                    self._scrubbing = True
                if self._scrubbing:
                    k_hit = self._key_at_x(lx)
                    if k_hit and k_hit != self._value:
                        self.set_value(k_hit, emit_signal=True, animate=True)
                    return True
        elif et == QEvent.Type.MouseButtonRelease and isinstance(event, QMouseEvent):
            was_scrub = self._scrubbing
            self._pressing = False
            self._scrubbing = False
            self._wake()
            if was_scrub:
                return True
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._snap_to_current)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self._timer.isActive() and self._qa_glass_override is None:
            self._snap_to_current()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.04, now - self._last_ts))
        self._last_ts = now

        g = self._target_geom()
        if g is None:
            self._timer.stop()
            return
        if not self._initialized:
            self._snap_to_current()
            self._timer.stop()
            return

        # 欠阻尼二阶弹簧（Apple iOS 26 丝滑快速滑行 + 末段极轻弹性收束）
        stiff = 320.0
        damp = 22.5
        self._vx += ((g.x() - self._cur_x) * stiff - self._vx * damp) * dt
        self._vw += ((g.width() - self._cur_w) * stiff - self._vw * damp) * dt
        self._cur_x += self._vx * dt
        self._cur_w = max(16.0, self._cur_w + self._vw * dt)

        pb_target = 0.72 if self._pressing else 0.0
        self._press_boost += (pb_target - self._press_boost) * min(1.0, dt * 18.0)

        done_x = abs(self._cur_x - g.x()) < 0.25 and abs(self._vx) < 1.2
        done_w = abs(self._cur_w - g.width()) < 0.25 and abs(self._vw) < 1.2
        done_p = abs(self._press_boost - pb_target) < 0.015
        if done_x and done_w and done_p:
            self._cur_x = g.x()
            self._cur_w = g.width()
            self._vx = 0.0
            self._vw = 0.0
            self._press_boost = pb_target
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        g = self._target_geom()
        if g is None:
            return
        if not self._initialized:
            self._cur_x = g.x()
            self._cur_w = g.width()
            self._initialized = True

        vel_norm = min(1.0, abs(self._vx) / 360.0)
        glass_k = self._qa_glass_override if self._qa_glass_override is not None else max(vel_norm, self._press_boost)
        stretch_x = max(-6.5, min(6.5, self._vx / 70.0))

        # 限制液态玻璃滑块在胶囊轨道圆角内侧，确保任何高速滑行都不溢出或硬切边
        max_x = max(2.0, float(self.width()) - self._cur_w - 2.0)
        safe_x = max(2.0, min(max_x, self._cur_x))
        pill_r = QRectF(safe_x, g.y(), self._cur_w, g.height())
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        track_clip = QPainterPath()
        track_r = QRectF(1.0, 1.0, max(2.0, float(self.width()) - 2.0), max(2.0, float(self.height()) - 2.0))
        track_clip.addRoundedRect(track_r, track_r.height() / 2.0, track_r.height() / 2.0)
        p.setClipPath(track_clip)
        draw_liquid_glass_pill(
            p,
            pill_r,
            g.height() / 2.0,
            is_dark=self._is_dark,
            base_bg=self._pill_bg,
            border_color=self._pill_border,
            glass_k=glass_k,
            stretch_x=stretch_x,
            stretch_y=0.0,
        )
        p.end()

    def apply_palette(self, pal: ThemePalette) -> None:
        self._is_dark = pal.is_dark
        self._pill_bg = QColor(pal.pill_selected_bg)
        self._pill_border = QColor(255, 255, 255, 34) if pal.is_dark else QColor(0, 0, 0, 24)

        self.setStyleSheet(
            f"""
            QFrame#segOuter {{
                background-color: {pal.control_bg};
                border: 1px solid {pal.row_divider};
                border-radius: 17px;
            }}
            QFrame#segOuter QPushButton {{
                background-color: transparent;
                color: {pal.text_secondary};
                border: none;
                border-radius: 14px;
                padding: 0px 11px;
                font-weight: 500;
            }}
            QFrame#segOuter QPushButton:hover {{
                color: {pal.fg};
            }}
            QFrame#segOuter QPushButton:checked {{
                background-color: transparent;
                color: {pal.fg};
                border: none;
                font-weight: 600;
            }}
            """
        )
        for btn in self._buttons.values():
            if isinstance(btn, AnimatedIconButton):
                btn.set_icon_colors(
                    normal=pal.text_secondary,
                    hover=pal.fg,
                    checked=pal.fg,
                    disabled=pal.text_muted,
                )
        self.update()


# ── iOS 26 液态玻璃垂直侧边栏导航轨道（图 2） ────────────────────────────────


class LiquidGlassNavRail(QWidget):
    """图 2 同款左侧导航栏容器：选中态背景由单颗 60 FPS iOS 26 液态玻璃胶囊垂直弹性滑行渲染。"""

    index_changed = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(4, 4, 4, 4)
        self._lay.setSpacing(4)
        self._buttons: List[AnimatedIconButton] = []
        self._active_index: int = 0

        self._cur_y: float = 0.0
        self._cur_h: float = 40.0
        self._vy: float = 0.0
        self._vh: float = 0.0
        self._initialized: bool = False
        self._pressing: bool = False
        self._press_boost: float = 0.0
        self._qa_glass_override: Optional[float] = None
        self._last_ts: float = time.monotonic()

        self._is_dark: bool = False
        self._pill_bg = QColor("#FFFFFF")
        self._pill_border = QColor(0, 0, 0, 24)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def add_nav_button(self, icon_name: str, on_click) -> AnimatedIconButton:
        idx = len(self._buttons)
        btn = AnimatedIconButton("", icon_name, icon_size=15, stroke_width=1.85, parent=self)
        btn.setObjectName("navBtn")
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(40)
        btn.clicked.connect(lambda _c=False, i=idx: on_click(i))
        btn.installEventFilter(self)
        self._lay.addWidget(btn)
        self._buttons.append(btn)
        return btn

    def set_active_index(self, index: int, *, animate: bool = True) -> None:
        if index < 0 or index >= len(self._buttons):
            return
        self._active_index = index
        for i, b in enumerate(self._buttons):
            b.setChecked(i == index)
        if animate:
            self._buttons[index].trigger_click_anim()
        if not animate or not self._initialized or not self.isVisible():
            self._snap_to_current()
        else:
            self._qa_glass_override = None
            self._wake()

    def set_glide_preview_for_qa(self, from_idx: int, to_idx: int, progress: float = 0.48) -> None:
        """供离屏视觉 QA 确定性捕捉侧边栏垂直液态玻璃滑行帧。"""
        if not (0 <= from_idx < len(self._buttons) and 0 <= to_idx < len(self._buttons)):
            return
        self.ensurePolished()
        if self.layout() is not None:
            self.layout().activate()
        g1 = self._buttons[from_idx].geometry()
        g2 = self._buttons[to_idx].geometry()
        u = max(0.0, min(1.0, float(progress)))
        self._cur_y = g1.y() + (g2.y() - g1.y()) * u
        self._cur_h = g1.height() + (g2.height() - g1.height()) * u
        self._vy = (g2.y() - g1.y()) * 5.2 * math.sin(u * math.pi)
        self._initialized = True
        self._qa_glass_override = max(0.2, math.sin(u * math.pi) * 0.96)
        self._timer.stop()
        self.update()

    def _target_geom(self) -> Optional[QRectF]:
        if not (0 <= self._active_index < len(self._buttons)):
            return None
        b = self._buttons[self._active_index]
        if b.height() < 2 or b.width() < 2:
            return None
        return QRectF(b.geometry())

    def _snap_to_current(self) -> None:
        g = self._target_geom()
        if g is None:
            return
        self._cur_y = g.y()
        self._cur_h = g.height()
        self._vy = 0.0
        self._vh = 0.0
        self._initialized = True
        self._qa_glass_override = None
        self.update()

    def _wake(self) -> None:
        self._last_ts = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    def eventFilter(self, obj, event) -> bool:
        et = event.type()
        if et == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
            if event.button() == Qt.MouseButton.LeftButton:
                self._pressing = True
                self._qa_glass_override = None
                self._wake()
        elif et == QEvent.Type.MouseButtonRelease:
            self._pressing = False
            self._wake()
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._snap_to_current)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self._timer.isActive() and self._qa_glass_override is None:
            self._snap_to_current()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.04, now - self._last_ts))
        self._last_ts = now

        g = self._target_geom()
        if g is None:
            self._timer.stop()
            return
        if not self._initialized:
            self._snap_to_current()
            self._timer.stop()
            return

        stiff = 300.0
        damp = 22.0
        self._vy += ((g.y() - self._cur_y) * stiff - self._vy * damp) * dt
        self._vh += ((g.height() - self._cur_h) * stiff - self._vh * damp) * dt
        self._cur_y += self._vy * dt
        self._cur_h = max(20.0, self._cur_h + self._vh * dt)

        pb_target = 0.65 if self._pressing else 0.0
        self._press_boost += (pb_target - self._press_boost) * min(1.0, dt * 18.0)

        done_y = abs(self._cur_y - g.y()) < 0.25 and abs(self._vy) < 1.2
        done_h = abs(self._cur_h - g.height()) < 0.25 and abs(self._vh) < 1.2
        done_p = abs(self._press_boost - pb_target) < 0.015
        if done_y and done_h and done_p:
            self._cur_y = g.y()
            self._cur_h = g.height()
            self._vy = 0.0
            self._vh = 0.0
            self._press_boost = pb_target
            self._timer.stop()
        self.update()

    def apply_palette(self, pal: ThemePalette) -> None:
        self._is_dark = pal.is_dark
        self._pill_bg = QColor(pal.card_bg)
        self._pill_border = QColor(255, 255, 255, 36) if pal.is_dark else QColor(0, 0, 0, 24)
        for btn in self._buttons:
            btn.set_icon_colors(
                normal=pal.text_secondary,
                hover=pal.fg,
                checked=pal.fg,
                disabled=pal.text_muted,
            )
        self.update()

    def paintEvent(self, event) -> None:
        g = self._target_geom()
        if g is None:
            return
        if not self._initialized:
            self._cur_y = g.y()
            self._cur_h = g.height()
            self._initialized = True

        vel_norm = min(1.0, abs(self._vy) / 420.0)
        glass_k = self._qa_glass_override if self._qa_glass_override is not None else max(vel_norm, self._press_boost)
        stretch_y = max(-8.0, min(8.0, self._vy / 72.0))

        pill_r = QRectF(g.x(), self._cur_y, g.width(), self._cur_h)
        p = QPainter(self)
        draw_liquid_glass_pill(
            p,
            pill_r,
            11.0,
            is_dark=self._is_dark,
            base_bg=self._pill_bg,
            border_color=self._pill_border,
            glass_k=glass_k,
            stretch_x=0.0,
            stretch_y=stretch_y,
        )
        p.end()


# ── 通用 2D 液态玻璃选中滑块容器（API 6 家服务商网格 / 引导双语卡片） ─────────


class LiquidGlassGridContainer(QWidget):
    """通用 2D iOS 26 液态玻璃选中滑块容器：选中项背景沿 (x, y) 平面流畅弹性滑行并随速度微拉伸。"""

    def __init__(self, *, radius: float = 12.0, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._radius = float(radius)
        self._target_widget: Optional[QWidget] = None
        self._slot_widgets: List[QWidget] = []

        self._cur = QRectF()
        self._vx: float = 0.0
        self._vy: float = 0.0
        self._vw: float = 0.0
        self._vh: float = 0.0
        self._initialized: bool = False
        self._last_ts: float = time.monotonic()

        self._is_dark: bool = False
        self._slot_bg = QColor("#FFFFFF")
        self._slot_border = QColor(0, 0, 0, 22)
        self._pill_bg = QColor("#FFFFFF")
        self._pill_border = QColor(0, 0, 0, 26)
        self._accent_ring = QColor("#111111")

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def register_slot_widget(self, widget: QWidget) -> None:
        if widget not in self._slot_widgets:
            self._slot_widgets.append(widget)

    def set_active_widget(self, widget: Optional[QWidget], *, animate: bool = True) -> None:
        self._target_widget = widget
        if widget is None:
            return
        if not animate or not self._initialized or not self.isVisible():
            self._snap()
        else:
            self._last_ts = time.monotonic()
            if not self._timer.isActive():
                self._timer.start()

    def apply_palette(self, pal: ThemePalette) -> None:
        self._is_dark = pal.is_dark
        self._slot_bg = QColor(pal.card_bg)
        self._slot_border = QColor(255, 255, 255, 26) if pal.is_dark else QColor(0, 0, 0, 22)
        self._pill_bg = QColor(pal.card_bg)
        self._pill_border = QColor(255, 255, 255, 42) if pal.is_dark else QColor(0, 0, 0, 28)
        self._accent_ring = QColor(pal.accent)
        self.update()

    def _target_rect(self) -> Optional[QRectF]:
        w = self._target_widget
        if w is None or w.width() < 2 or w.height() < 2:
            return None
        return QRectF(w.geometry())

    def _snap(self) -> None:
        r = self._target_rect()
        if r is None:
            return
        self._cur = QRectF(r)
        self._vx = self._vy = self._vw = self._vh = 0.0
        self._initialized = True
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._snap)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if not self._timer.isActive():
            self._snap()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.04, now - self._last_ts))
        self._last_ts = now
        tr = self._target_rect()
        if tr is None:
            self._timer.stop()
            return
        if not self._initialized:
            self._snap()
            self._timer.stop()
            return

        stiff = 285.0
        damp = 22.0
        self._vx += ((tr.x() - self._cur.x()) * stiff - self._vx * damp) * dt
        self._vy += ((tr.y() - self._cur.y()) * stiff - self._vy * damp) * dt
        self._vw += ((tr.width() - self._cur.width()) * stiff - self._vw * damp) * dt
        self._vh += ((tr.height() - self._cur.height()) * stiff - self._vh * damp) * dt
        self._cur = QRectF(
            self._cur.x() + self._vx * dt,
            self._cur.y() + self._vy * dt,
            max(16.0, self._cur.width() + self._vw * dt),
            max(16.0, self._cur.height() + self._vh * dt),
        )
        speed = math.hypot(self._vx, self._vy) + math.hypot(self._vw, self._vh)
        dist = math.hypot(self._cur.x() - tr.x(), self._cur.y() - tr.y()) + abs(self._cur.width() - tr.width())
        if dist < 0.35 and speed < 1.5:
            self._cur = QRectF(tr)
            self._vx = self._vy = self._vw = self._vh = 0.0
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        # 1. 先绘制所有卡片槽位底卡（确保滑行中的液态玻璃浮在未选中槽位之上、文字之下，绝不穿模遮挡！）
        for sw in self._slot_widgets:
            if sw.isVisible() and sw.width() > 2 and sw.height() > 2:
                sr = QRectF(sw.geometry()).adjusted(0.5, 0.5, -0.5, -0.5)
                p.setBrush(self._slot_bg)
                p.setPen(QPen(self._slot_border, 1.0))
                p.drawRoundedRect(sr, self._radius, self._radius)

        # 2. 再绘制 2D 弹性滑行的 iOS 26 液态玻璃选中卡
        tr = self._target_rect()
        if tr is not None:
            if not self._initialized:
                self._cur = QRectF(tr)
                self._initialized = True
            speed = math.hypot(self._vx, self._vy)
            glass_k = min(1.0, speed / 480.0)
            sx = max(-9.0, min(9.0, self._vx / 92.0))
            sy = max(-7.0, min(7.0, self._vy / 92.0))
            draw_liquid_glass_pill(
                p,
                self._cur,
                self._radius,
                is_dark=self._is_dark,
                base_bg=self._pill_bg,
                border_color=self._pill_border,
                glass_k=glass_k,
                stretch_x=sx,
                stretch_y=sy,
                accent_ring=self._accent_ring,
            )
        p.end()


# ── iOS 26 液态玻璃进度胶囊指示器（新手引导第 2 屏 4 步进度） ────────────────


class LiquidGlassStepIndicator(QWidget):
    """4 步苹果风格平滑滑动液态玻璃进度胶囊指示器。"""

    def __init__(self, count: int = 4, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._count = max(2, int(count))
        self._index: int = 0
        self._cur_idx: float = 0.0
        self._vel: float = 0.0
        self._last_ts: float = time.monotonic()
        self.setFixedSize(self._count * 22 + 22, 14)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def set_step(self, index: int, *, animate: bool = True) -> None:
        idx = max(0, min(self._count - 1, int(index)))
        self._index = idx
        if not animate or not self.isVisible():
            self._cur_idx = float(idx)
            self._vel = 0.0
            self.update()
        else:
            self._last_ts = time.monotonic()
            if not self._timer.isActive():
                self._timer.start()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.04, now - self._last_ts))
        self._last_ts = now
        self._vel += ((float(self._index) - self._cur_idx) * 280.0 - self._vel * 22.0) * dt
        self._cur_idx += self._vel * dt
        if abs(self._cur_idx - float(self._index)) < 0.004 and abs(self._vel) < 0.02:
            self._cur_idx = float(self._index)
            self._vel = 0.0
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cy = self.height() / 2.0
        slot_step = 20.0
        x0 = 8.0

        # 底层静态节点轨道
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(self._count):
            cx = x0 + i * slot_step + 7.0
            passed = i < self._index
            p.setBrush(QColor(17, 17, 17, 82 if passed else 30))
            p.drawRoundedRect(QRectF(cx - 5.0, cy - 3.0, 10.0, 6.0), 3.0, 3.0)

        # 液态玻璃活动长胶囊（随滑行速度略微拉伸）
        stretch = min(9.0, abs(self._vel) * 1.4)
        ax = x0 + self._cur_idx * slot_step - 3.0 - stretch * 0.5
        aw = 24.0 + stretch
        ar = QRectF(ax, cy - 3.5, aw, 7.0)
        p.setBrush(QColor(17, 17, 17, 238))
        p.drawRoundedRect(ar, 3.5, 3.5)
        # 顶部 1px 极简玻璃光泽线
        p.setBrush(QColor(255, 255, 255, 110))
        p.drawRoundedRect(QRectF(ar.x() + 2.5, ar.y() + 1.0, max(2.0, ar.width() - 5.0), 1.4), 0.7, 0.7)
        p.end()


# ── iOS 26 液态玻璃弹簧胶囊开关（升级 `_PillSwitch`） ────────────────────────


class LiquidGlassPillSwitch(QPushButton):
    """Apple iOS 26 风格弹簧拉伸液态玻璃胶囊开关（滑块移动时呈液滴拉长与镜面光泽）。"""

    def __init__(self, checked: bool = False, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(bool(checked))
        self.setFixedSize(46, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._accent = QColor("#111111")
        self._off_bg = QColor("#D4D4D8")
        self._thumb = QColor("#FFFFFF")

        self._pos: float = 1.0 if checked else 0.0
        self._vel: float = 0.0
        self._pressed: bool = False
        self._last_ts: float = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self.toggled.connect(self._on_toggled)

    def setChecked(self, checked: bool) -> None:
        super().setChecked(bool(checked))
        if not self.isVisible():
            self._pos = 1.0 if checked else 0.0
            self._vel = 0.0
            self.update()
        else:
            self._wake()

    def _on_toggled(self, _checked: bool) -> None:
        self._wake()

    def _wake(self) -> None:
        self._last_ts = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self._wake()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._pressed = False
        self._wake()
        super().mouseReleaseEvent(event)

    def set_palette_colors(self, accent: str, off_bg: str, thumb: str = "#FFFFFF") -> None:
        self._accent = QColor(accent)
        self._off_bg = QColor(off_bg)
        self._thumb = QColor(thumb)
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.004, min(0.04, now - self._last_ts))
        self._last_ts = now
        target = 1.0 if self.isChecked() else 0.0
        self._vel += ((target - self._pos) * 330.0 - self._vel * 24.0) * dt
        self._pos = max(-0.08, min(1.08, self._pos + self._vel * dt))
        if abs(self._pos - target) < 0.004 and abs(self._vel) < 0.02 and not self._pressed:
            self._pos = target
            self._vel = 0.0
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        r = h / 2.0
        t = max(0.0, min(1.0, self._pos))

        # 轨道平滑混色
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_mix_color(self._off_bg, self._accent, t))
        p.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        # iOS 26 液滴拉长滑块（按压或快速滑行时水平拉伸为镜面液态玻璃胶囊）
        knob_h = h - 4.0
        motion_k = min(1.0, abs(self._vel) / 4.2 + (0.65 if self._pressed else 0.0))
        knob_w = knob_h + 6.5 * motion_k
        travel = max(0.0, w - 4.0 - knob_w)
        kx = 2.0 + travel * t
        kr = QRectF(kx, 2.0, knob_w, knob_h)

        # 微柔影
        p.setBrush(QColor(0, 0, 0, 32))
        p.drawRoundedRect(kr.translated(0.0, 0.9), knob_h / 2.0, knob_h / 2.0)

        # 滑块主体（运动中略透玻璃感 + 顶部高光）
        tc = QColor(self._thumb)
        tc.setAlpha(int(255 - 48 * motion_k))
        p.setBrush(tc)
        p.drawRoundedRect(kr, knob_h / 2.0, knob_h / 2.0)
        if motion_k > 0.05:
            p.setPen(QPen(QColor(255, 255, 255, int(190 * motion_k)), 1.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRoundedRect(kr.adjusted(0.6, 0.6, -0.6, -0.6), knob_h / 2.0 - 0.5, knob_h / 2.0 - 0.5)
        p.end()
