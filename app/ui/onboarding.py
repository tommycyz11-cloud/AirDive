"""v3.11 首次启动 3 屏苹果风动画新手引导（面向 .exe 独立发布 · 60 FPS 实时渲染 · 零视频编解码依赖）。

完整 3 屏流转：
- Screen 1（语言选择过场页）：实时单色墨雾球 + 简体中文 / English 双语切换卡 → 点「下一步」整页平滑右划切入 Screen 2；
- Screen 2（同一个全新 Win11 桌面 + Google Chrome 连续教学舞台，点「下一步」仅推进动画不换页）：
    * Step 2.1：普通白色演示鼠标单击小球（仅缩小→回弹，绝无点击圈），演示开关麦克风；
    * Step 2.2：普通白色演示鼠标长按小球（同心蓄力环），灵动岛聊天框向右丝滑弹出；
    * Step 2.3：普通白色演示鼠标再次单击小球（缩小→回弹），聊天框平滑收回；
    * Step 2.4：模拟语音输入（「打开 Google Chrome 查询加利福尼亚州今日天气」）→ Thinking + 浅蓝边缘光晕
      → AI 专属光标（逐点消散拖尾 + 新高质感点击圈）双击桌面 Chrome 打开天气页 → 模拟语音播报 + 浅灰白回答大框；
- Screen 3（独立引导配置第一个模型，由 Screen 2 末步右划切入，支持「跳过」或保存首个 Key）
  → 点「下一步」后平滑关闭引导，弹出完整控制中心设置页面，同时真实悬浮小球出现在屏幕上方待命。
"""

from __future__ import annotations

from collections import deque
import copy
import math
from pathlib import Path
import sys
import threading
import time
from typing import Deque, Dict, List, Optional, Tuple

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
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.agent.model_client import (
    PROVIDER_PRESETS,
    ModelConfig,
    MultimodalModelClient,
    get_provider_runtime_profile,
)
from app.trace.usage_tracker import provider_display_name
from app.ui.animated_icons import (
    AnimatedIconButton,
    LiquidGlassGridContainer,
    LiquidGlassStepIndicator,
)
from app.ui.hud_overlay import (
    ai_cursor_click_scale,
    draw_ai_click_ring,
    draw_ai_cursor_shape,
    draw_ai_trail,
    draw_normal_demo_cursor,
)
from app.ui.icons import get_icon, get_qss_icon_url, paint_svg_icon
from app.ui.ink_mist_orb import InkMistOrbEngine
from app.ui.motion import animate_window_appear, install_apple_click_transitions


def _resolve_assets_dir() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            cand = Path(meipass) / "app" / "assets"
            if cand.exists():
                return cand
        cand2 = Path(sys.executable).resolve().parent / "app" / "assets"
        if cand2.exists():
            return cand2
    return Path(__file__).resolve().parent.parent / "assets"


_ASSETS_DIR = _resolve_assets_dir()
_WALLPAPER_PATH = _ASSETS_DIR / "tutorial_wallpaper.jpg"
_WIN11_DIR = _ASSETS_DIR / "win11"


# ── 丝滑横向右划切屏容器（1→2 / 2→3 专用） ─────────────────────────────────


class _SlidingPageStack(QWidget):
    """Apple 风格横向右划切换容器（OutCubic 330ms，支持无动画瞬切供离屏 QA 截图）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._pages: List[QWidget] = []
        self._index: int = 0
        self._anim: Optional[QParallelAnimationGroup] = None

    def add_page(self, widget: QWidget) -> int:
        widget.setParent(self)
        idx = len(self._pages)
        self._pages.append(widget)
        if idx == 0:
            widget.setGeometry(self.rect())
            widget.show()
        else:
            widget.hide()
        return idx

    @property
    def current_index(self) -> int:
        return self._index

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._anim is None and 0 <= self._index < len(self._pages):
            self._pages[self._index].setGeometry(self.rect())

    def set_current_index(self, new_index: int, *, animate: bool = True) -> None:
        if new_index < 0 or new_index >= len(self._pages) or new_index == self._index:
            return
        if self._anim is not None:
            try:
                self._anim.stop()
            except Exception:
                pass
            self._anim = None

        old_w = self._pages[self._index]
        new_w = self._pages[new_index]
        direction = 1 if new_index > self._index else -1
        self._index = new_index

        w = max(1, self.width())
        h = max(1, self.height())
        if not animate or not self.isVisible():
            for i, pg in enumerate(self._pages):
                if i == new_index:
                    pg.setGeometry(0, 0, w, h)
                    pg.show()
                else:
                    pg.hide()
            return

        new_w.setGeometry(direction * w, 0, w, h)
        new_w.show()
        new_w.raise_()

        grp = QParallelAnimationGroup(self)
        a_old = QPropertyAnimation(old_w, b"geometry", grp)
        a_old.setDuration(330)
        a_old.setStartValue(QRect(0, 0, w, h))
        a_old.setEndValue(QRect(-direction * w, 0, w, h))
        a_old.setEasingCurve(QEasingCurve.Type.OutCubic)

        a_new = QPropertyAnimation(new_w, b"geometry", grp)
        a_new.setDuration(330)
        a_new.setStartValue(QRect(direction * w, 0, w, h))
        a_new.setEndValue(QRect(0, 0, w, h))
        a_new.setEasingCurve(QEasingCurve.Type.OutCubic)

        grp.addAnimation(a_old)
        grp.addAnimation(a_new)

        def _done() -> None:
            if self._anim is grp:
                self._anim = None
            old_w.hide()
            new_w.setGeometry(self.rect())

        grp.finished.connect(_done)
        self._anim = grp
        grp.start()


# ── Screen 1 顶部实时单色墨雾预览球 ────────────────────────────────────────


class _PreviewOrbBadge(QWidget):
    def __init__(self, size: int = 86, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._engine = InkMistOrbEngine(resolution=96)
        self._img, _ = self._engine.step(0.033, "idle", 0.0)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self) -> None:
        if self.isVisible():
            self._img, _ = self._engine.step(0.033, "idle", 0.0)
            self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        r = min(self.width(), self.height()) * 0.37

        sh = QRadialGradient(QPointF(cx, cy + 3.0), r + 11.0)
        sh.setColorAt(0.0, QColor(0, 0, 0, 44))
        sh.setColorAt(0.7, QColor(0, 0, 0, 14))
        sh.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(sh)
        p.drawEllipse(QPointF(cx, cy + 3.0), r + 11.0, r + 11.0)

        clip = QPainterPath()
        clip.addEllipse(QPointF(cx, cy), r, r)
        p.save()
        p.setClipPath(clip)
        p.drawImage(QRectF(cx - r, cy - r, r * 2.0, r * 2.0), self._img)
        p.restore()

        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(0, 0, 0, 32), 1.0))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.end()


# ── Screen 2：全新 Win11 桌面 + Google Chrome 连续 4 节实时 60 FPS 教学舞台 ─


class _Win11TutorialStage(QWidget):
    """同一个连续渲染舞台：
    - 背景：用户上传蓝青流光壁纸（已无水印）+ 全新 Win11 默认桌面图标（此电脑 / 回收站 / Edge）+ Google Chrome + Win11 居中任务栏；
    - Sub-step 0：普通白色演示鼠标单击小球（仅缩小→回弹，无点击圈），开关麦克风；
    - Sub-step 1：普通白色演示鼠标长按小球（蓄力圆环），灵动岛聊天框向右丝滑弹出；
    - Sub-step 2：普通白色演示鼠标再次单击小球（缩小→回弹），聊天框平滑收回；
    - Sub-step 3：模拟语音输入 → Thinking + 浅蓝边缘光晕 → AI 专属光标（逐点消散拖尾 + 点击圈）双击 Chrome 查加利福尼亚天气 → 模拟回答大框。
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(780, 430)
        self._lang: str = "zh"
        self._substep: int = 0
        self._stage_t: float = 0.0
        self._last_ts: float = time.monotonic()

        self._wallpaper = QPixmap(str(_WALLPAPER_PATH)) if _WALLPAPER_PATH.is_file() else QPixmap()
        # 真实 Windows 11 透明 PNG 系统图标 + 1:1 真实 Chrome 新标签页与加利福尼亚天气搜索页（脱敏清爽版）
        self._pm_recycle = QPixmap(str(_WIN11_DIR / "icon_recycle_bin.png"))
        self._pm_this_pc = QPixmap(str(_WIN11_DIR / "icon_this_pc.png"))
        self._pm_edge = QPixmap(str(_WIN11_DIR / "icon_edge.png"))
        self._pm_chrome = QPixmap(str(_WIN11_DIR / "icon_chrome.png"))
        self._pm_explorer = QPixmap(str(_WIN11_DIR / "icon_explorer.png"))
        self._pm_chrome_newtab = QPixmap(str(_WIN11_DIR / "chrome_newtab.jpg"))
        self._pm_chrome_weather = QPixmap(str(_WIN11_DIR / "chrome_california_weather.jpg"))

        self._orb_engine = InkMistOrbEngine(resolution=96)
        self._orb_img, _ = self._orb_engine.step(0.033, "idle", 0.0)
        self._ai_trail: Deque[Tuple[QPointF, float]] = deque(maxlen=160)
        self._last_ai_pt: Optional[QPointF] = None

        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60fps 丝滑动画
        self._timer.timeout.connect(self._tick)

    def set_lang(self, lang: str) -> None:
        self._lang = "en" if lang == "en" else "zh"
        self.update()

    def start_substep(self, substep: int, *, initial_t: float = 0.0) -> None:
        self._substep = max(0, min(3, int(substep)))
        self._stage_t = max(0.0, float(initial_t))
        self._last_ts = time.monotonic()
        self._ai_trail.clear()
        self._last_ai_pt = None
        if not self._timer.isActive():
            self._timer.start()
        self._step_orb_once(0.033)
        self.update()

    def stop_anim(self) -> None:
        self._timer.stop()

    def set_preview_snapshot(self, substep: int, t_sec: float) -> None:
        """供离屏 QA 确定性定位到任意子步骤的任意时间戳渲染高保真画面。"""
        self._substep = max(0, min(3, int(substep)))
        self._stage_t = float(t_sec)
        self._ai_trail.clear()
        self._last_ai_pt = None
        if self._substep == 3 and 2.35 <= t_sec <= 3.65:
            now = self._stage_t
            chrome_pt = self._chrome_icon_center()
            orb_c = self._orb_center()
            start_pt = QPointF(orb_c.x(), orb_c.y() + 42.0)
            for k in range(28):
                ts = max(2.35, now - 0.42 + k * (0.42 / 27.0))
                if ts <= now:
                    u = min(1.0, max(0.0, (ts - 2.35) / 0.72))
                    pt = self._bezier(
                        start_pt,
                        QPointF(self.width() * 0.24, self.height() * 0.14),
                        chrome_pt,
                        self._ease_in_out(u),
                    )
                    self._ai_trail.append((pt, ts))
        self._step_orb_once(0.033)
        self.update()

    @staticmethod
    def _ease_out(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return 1.0 - (1.0 - t) ** 3

    @staticmethod
    def _ease_in_out(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return 4 * t * t * t if t < 0.5 else 1.0 - ((-2 * t + 2) ** 3) / 2.0

    @staticmethod
    def _bezier(p0: QPointF, p1: QPointF, p2: QPointF, t: float) -> QPointF:
        u = 1.0 - t
        return QPointF(
            u * u * p0.x() + 2 * u * t * p1.x() + t * t * p2.x(),
            u * u * p0.y() + 2 * u * t * p1.y() + t * t * p2.y(),
        )

    @staticmethod
    def _normal_click_scale(dt_since_click: float) -> float:
        """普通演示鼠标点击缩放：0~0.08s 缩到 0.78×，0.08~0.20s 利落弹回 1.0×，绝无点击圈！"""
        if dt_since_click < 0.0 or dt_since_click > 0.22:
            return 1.0
        if dt_since_click < 0.085:
            u = dt_since_click / 0.085
            return 1.0 - 0.22 * (1.0 - (1.0 - u) ** 2)
        u = (dt_since_click - 0.085) / 0.135
        return 0.78 + 0.22 * (1.0 - (1.0 - u) ** 3)

    def _orb_center(self) -> QPointF:
        # 默认固定在屏幕正上方居中（紧贴笔记本摄像头下方，与真实客户端每次启动完全一致！）
        return QPointF(self.width() * 0.50, max(38.0, self.height() * 0.088))

    def _chrome_icon_center(self) -> QPointF:
        # 左侧第 4 个桌面图标（回收站 / 此电脑 / Edge / Google Chrome）
        return QPointF(48.0, 22.0 + 3 * 72.0 + 22.0)

    def _step_orb_once(self, dt: float) -> None:
        st, lv = "idle", 0.0
        t = self._stage_t
        if self._substep == 0:
            cyc = t % 4.0
            st = "listening" if (1.08 <= cyc < 2.65) else "idle"
            lv = 0.22 if st == "listening" else 0.0
        elif self._substep == 3:
            if 0.15 <= t < 1.85:
                st = "listening"
                lv = 0.30 + 0.35 * abs(math.sin(t * 7.5))
            elif 1.85 <= t < 6.35:
                st = "thinking"
                lv = 0.16
            elif 6.35 <= t < 9.80:
                st = "speaking"
                lv = 0.35 + 0.48 * abs(math.sin(t * 9.2)) * (0.65 + 0.35 * math.cos(t * 3.7))
        self._orb_img, _ = self._orb_engine.step(dt, st, lv)

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.005, min(0.05, now - self._last_ts))
        self._last_ts = now
        if not self.isVisible():
            return
        self._stage_t += dt
        if self._substep == 0 and self._stage_t > 4.0:
            self._stage_t %= 4.0
        elif self._substep == 1 and self._stage_t > 4.4:
            self._stage_t = 0.0
        elif self._substep == 2 and self._stage_t > 3.8:
            self._stage_t = 0.0
        elif self._substep == 3:
            cutoff = self._stage_t - 0.55
            while self._ai_trail and self._ai_trail[0][1] < cutoff:
                self._ai_trail.popleft()
            if 2.35 <= self._stage_t <= 3.15:
                u = self._ease_in_out((self._stage_t - 2.35) / 0.72)
                orb_c = self._orb_center()
                start_pt = QPointF(orb_c.x(), orb_c.y() + 42.0)
                ctrl_pt = QPointF(self.width() * 0.24, self.height() * 0.14)
                chrome_pt = self._chrome_icon_center()
                pt = self._bezier(start_pt, ctrl_pt, chrome_pt, u)
                if self._last_ai_pt is not None:
                    d = math.hypot(pt.x() - self._last_ai_pt.x(), pt.y() - self._last_ai_pt.y())
                    if d > 5.0:
                        steps = min(10, max(2, int(d / 4.5)))
                        for s_i in range(1, steps):
                            f = s_i / float(steps)
                            ip = QPointF(
                                self._last_ai_pt.x() + (pt.x() - self._last_ai_pt.x()) * f,
                                self._last_ai_pt.y() + (pt.y() - self._last_ai_pt.y()) * f,
                            )
                            self._ai_trail.append((ip, self._stage_t - dt * (1.0 - f)))
                self._ai_trail.append((pt, self._stage_t))
                self._last_ai_pt = pt
        self._step_orb_once(dt)
        self.update()

    # ── 1:1 真实 Windows 11 桌面与系统图标渲染 ──────────────────────────────

    @staticmethod
    def _draw_shortcut_badge(p: QPainter, icon_rect: QRectF) -> None:
        """真实 Win11 桌面快捷方式左下角小蓝箭白底角标。"""
        bsz = 11.0
        br = QRectF(icon_rect.left() - 1.0, icon_rect.bottom() - bsz + 1.0, bsz, bsz)
        p.save()
        p.setPen(QPen(QColor(0, 0, 0, 55), 0.7))
        p.setBrush(QColor(255, 255, 255, 245))
        p.drawRoundedRect(br, 2.2, 2.2)
        p.setPen(QPen(QColor("#0067C0"), 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        # 指向右上的小弯箭头
        p.drawLine(QPointF(br.left() + 3.0, br.bottom() - 3.0), QPointF(br.right() - 3.0, br.top() + 3.0))
        p.drawLine(QPointF(br.right() - 6.2, br.top() + 3.0), QPointF(br.right() - 3.0, br.top() + 3.0))
        p.drawLine(QPointF(br.right() - 3.0, br.top() + 6.2), QPointF(br.right() - 3.0, br.top() + 3.0))
        p.restore()

    def _draw_wallpaper_and_win11_desktop(self, p: QPainter, chrome_selected: bool, chrome_open: bool) -> None:
        w, h = float(self.width()), float(self.height())
        # 1. 壁纸（居中 cover 铺满，无任何水印）
        if not self._wallpaper.isNull():
            pw, ph = float(self._wallpaper.width()), float(self._wallpaper.height())
            scale = max(w / max(1.0, pw), h / max(1.0, ph))
            dw, dh = pw * scale, ph * scale
            p.drawPixmap(QRectF((w - dw) / 2.0, (h - dh) / 2.0, dw, dh), self._wallpaper, QRectF(0, 0, pw, ph))
        else:
            g = QLinearGradient(0, 0, w, h)
            g.setColorAt(0.0, QColor("#A5D8FF"))
            g.setColorAt(0.55, QColor("#228BE6"))
            g.setColorAt(1.0, QColor("#0B5ED7"))
            p.fillRect(self.rect(), g)

        # 2. 全新 Win11 默认桌面图标（回收站 / 此电脑 / Microsoft Edge）+ Google Chrome（全真透明系统 PNG）
        icons_meta = [
            ("trash", "回收站" if self._lang == "zh" else "Recycle Bin", self._pm_recycle, False),
            ("pc", "此电脑" if self._lang == "zh" else "This PC", self._pm_this_pc, False),
            ("edge", "Microsoft Edge", self._pm_edge, True),
            ("chrome", "Google Chrome", self._pm_chrome, True),
        ]
        font_ico = QFont("Microsoft YaHei UI", 8)
        p.setFont(font_ico)
        for idx, (kind, label, pm, is_shortcut) in enumerate(icons_meta):
            ix, iy = 18.0, 18.0 + idx * 72.0
            box = QRectF(ix, iy, 62.0, 66.0)
            if kind == "chrome" and chrome_selected:
                p.setPen(QPen(QColor(255, 255, 255, 210), 1.0))
                p.setBrush(QColor(255, 255, 255, 72))
                p.drawRoundedRect(box, 5.0, 5.0)

            icon_r = QRectF(ix + 14.0, iy + 5.0, 34.0, 34.0)
            if not pm.isNull():
                p.drawPixmap(icon_r, pm, QRectF(pm.rect()))
            if is_shortcut:
                self._draw_shortcut_badge(p, icon_r)

            txt_r = QRectF(ix - 8.0, iy + 41.0, 78.0, 26.0)
            p.setPen(QColor(0, 0, 0, 165))
            p.drawText(txt_r.translated(0.8, 1.0), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, label)
            p.setPen(QColor(255, 255, 255, 250))
            p.drawText(txt_r, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, label)

        # 3. 1:1 真实 Windows 11 浅色毛玻璃任务栏
        tb_h = 36.0
        tb_r = QRectF(0.0, h - tb_h, w, tb_h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(242, 246, 252, 232))
        p.drawRect(tb_r)
        p.setPen(QPen(QColor(255, 255, 255, 190), 1.0))
        p.drawLine(QPointF(0.0, h - tb_h), QPointF(w, h - tb_h))

        mid_x = w / 2.0
        mid_y = h - tb_h / 2.0

        # 左侧 Win11 天气小组件（仿用户实拍 Win11 截图左下角）
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#F59E0B"))
        p.drawEllipse(QPointF(20.0, mid_y), 5.5, 5.5)
        p.setPen(QColor("#1F2937"))
        p.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
        p.drawText(QRectF(30.0, h - tb_h, 48.0, tb_h), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "22°")

        # 居中 Win11 图标组：开始蓝标 + 真实搜索胶囊 + Edge + 资源管理器 + Chrome
        sx = mid_x - 114.0
        p.setPen(Qt.PenStyle.NoPen)
        win_cols = ("#32B5F6", "#169CEB", "#0C86DB", "#006CC8")
        for rr in range(2):
            for cc in range(2):
                p.setBrush(QColor(win_cols[rr * 2 + cc]))
                p.drawRoundedRect(QRectF(sx + cc * 8.2, mid_y - 7.5 + rr * 8.2, 7.2, 7.2), 1.2, 1.2)

        # Win11 真实白色圆角搜索框
        srch_r = QRectF(sx + 25.0, mid_y - 11.0, 96.0, 22.0)
        p.setBrush(QColor(255, 255, 255, 242))
        p.setPen(QPen(QColor(0, 0, 0, 26), 0.9))
        p.drawRoundedRect(srch_r, 11.0, 11.0)
        paint_svg_icon(p, "search", QRectF(srch_r.x() + 8.0, srch_r.y() + 5.5, 11.0, 11.0), color="#3F3F46", stroke_width=1.8)
        p.setPen(QColor("#52525B"))
        p.setFont(QFont("Microsoft YaHei UI", 8))
        p.drawText(srch_r.adjusted(23, 0, -6, 0), Qt.AlignmentFlag.AlignVCenter, "搜索" if self._lang == "zh" else "Search")

        # 真实 Win11 任务栏图标（Edge / Explorer / Chrome）
        tb_apps = [
            ("edge", self._pm_edge, sx + 138.0),
            ("explorer", self._pm_explorer, sx + 168.0),
            ("chrome", self._pm_chrome, sx + 198.0),
        ]
        for tk, pm, tx in tb_apps:
            if tk == "chrome" and chrome_open:
                p.setPen(QPen(QColor(0, 0, 0, 16), 0.8))
                p.setBrush(QColor(255, 255, 255, 200))
                p.drawRoundedRect(QRectF(tx - 13.5, mid_y - 13.5, 27.0, 27.0), 5.0, 5.0)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#0067C0"))
                p.drawRoundedRect(QRectF(tx - 6.0, h - 3.8, 12.0, 2.4), 1.2, 1.2)
            if not pm.isNull():
                p.drawPixmap(QRectF(tx - 9.5, mid_y - 9.5, 19.0, 19.0), pm, QRectF(pm.rect()))

        # 右下角 Win11 真实托盘区（^ · 中 · 音量 · 电量 · 时钟）
        p.setPen(QColor(32, 36, 44, 225))
        p.setFont(QFont("Microsoft YaHei UI", 7.8))
        p.drawText(QRectF(w - 132.0, h - tb_h, 30.0, tb_h), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignCenter, "中" if self._lang == "zh" else "EN")
        paint_svg_icon(p, "volume_2", QRectF(w - 102.0, mid_y - 5.5, 11.0, 11.0), color="#27272A", stroke_width=1.7)
        p.setFont(QFont("Segoe UI", 7.6))
        p.drawText(QRectF(w - 84.0, h - tb_h, 74.0, tb_h), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, "07:31\n2026/12/27")

    def _draw_real_chrome_window(
        self,
        p: QPainter,
        *,
        open_prog: float,
        typed_query: str = "",
        weather_blend: float = 0.0,
        hotkey_badge: str = "",
    ) -> None:
        """1:1 复刻真实日志 `20261227_073100_a092e2` 的真实 Chrome 窗口（Step 1 新标签页 → Step 2 地址栏输入回车 → 真实 Google 加利福尼亚天气页）。"""
        if open_prog <= 0.01:
            return
        w, h = float(self.width()), float(self.height())
        # 与真实日志 Chrome 窗口占比一致，顶部为正上方居中墨雾球预留清爽视觉层次
        target = QRectF(w * 0.16, h * 0.092, w * 0.68, h * 0.745)
        origin = self._chrome_icon_center()
        k = self._ease_out(open_prog)
        cur_w = max(48.0, target.width() * (0.16 + 0.84 * k))
        cur_h = max(36.0, target.height() * (0.16 + 0.84 * k))
        cx = origin.x() + (target.center().x() - origin.x()) * k
        cy = origin.y() + (target.center().y() - origin.y()) * k
        rect = QRectF(cx - cur_w / 2.0, cy - cur_h / 2.0, cur_w, cur_h)

        p.save()
        p.setOpacity(min(1.0, open_prog * 1.65))
        # Win11 真实立体窗口阴影
        p.setPen(Qt.PenStyle.NoPen)
        for pad, sh_a in ((12.0, 14), (6.0, 24), (2.0, 32)):
            p.setBrush(QColor(0, 0, 0, sh_a))
            p.drawRoundedRect(rect.adjusted(-pad * 0.4, pad * 0.35, pad * 0.4, pad * 0.85), 10.0, 10.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, 9.0, 9.0)
        p.setClipPath(clip)

        # 底层：1:1 真实 Chrome New Tab 画面
        if not self._pm_chrome_newtab.isNull():
            p.drawPixmap(rect, self._pm_chrome_newtab, QRectF(self._pm_chrome_newtab.rect()))
        else:
            p.fillRect(rect, QColor("#FFFFFF"))

        # Step 2 实时在真实蓝框地址栏里逐字敲入「加利福尼亚州今日天气」（模拟 Ctrl+L -> type_text -> Enter）
        if typed_query and weather_blend < 0.85:
            p.save()
            p.setOpacity(1.0 - weather_blend)
            # 精准对齐 chrome_newtab.jpg 中的蓝框地址栏区域
            bar_r = QRectF(
                rect.x() + rect.width() * 0.118,
                rect.y() + rect.height() * 0.062,
                rect.width() * 0.56,
                rect.height() * 0.036,
            )
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#FFFFFF"))
            p.drawRoundedRect(bar_r, 6.0, 6.0)
            p.setPen(QColor("#111111"))
            f_addr = QFont("Microsoft YaHei UI", max(7, int(rect.height() * 0.025)))
            p.setFont(f_addr)
            blink = "|" if int(self._stage_t * 3.0) % 2 == 0 else ""
            p.drawText(bar_r.adjusted(4, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, typed_query + blink)
            p.restore()

        # Step 2 回车后平滑淡入 1:1 真实 Google 加利福尼亚天气搜索页（22°C Sunny）
        if weather_blend > 0.01 and not self._pm_chrome_weather.isNull():
            p.save()
            p.setOpacity(weather_blend)
            p.drawPixmap(rect, self._pm_chrome_weather, QRectF(self._pm_chrome_weather.rect()))
            p.restore()

        p.setClipping(False)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(0, 0, 0, 42), 1.0))
        p.drawRoundedRect(rect, 9.0, 9.0)

        # 精致极简快捷键微提示胶囊（仅在 Ctrl+L / Enter 触发瞬间轻显，1:1 展现模型真实连招）
        if hotkey_badge:
            hk_f = QFont("Segoe UI", 8.5, QFont.Weight.DemiBold)
            p.setFont(hk_f)
            fm = QFontMetrics(hk_f)
            kw = fm.horizontalAdvance(hotkey_badge) + 18.0
            kr = QRectF(rect.center().x() - kw / 2.0, rect.y() + rect.height() * 0.125, kw, 22.0)
            p.setPen(QPen(QColor(255, 255, 255, 120), 0.9))
            p.setBrush(QColor(17, 17, 17, 212))
            p.drawRoundedRect(kr, 11.0, 11.0)
            p.setPen(QColor("#FFFFFF"))
            p.drawText(kr, Qt.AlignmentFlag.AlignCenter, hotkey_badge)

        p.restore()

    def _draw_orb_and_dock(
        self,
        p: QPainter,
        *,
        orb_c: QPointF,
        orb_scale: float = 1.0,
        mic_active: bool = False,
        hold_prog: float = 0.0,
        expand_prog: float = 0.0,
        pill_mode: str = "",
        pill_text: str = "",
        answer_prog: float = 0.0,
    ) -> None:
        # 1. 若有展开进度，绘制 v3.10 同款灵动岛白胶囊（窄白边 + 同心球槽 + 输入框 + 4 个无灰框圆钮！）
        if expand_prog > 0.02:
            k = self._ease_out(expand_prog)
            full_w = 296.0
            cur_w = 60.0 + (full_w - 60.0) * k
            card_h = 60.0
            card_r = QRectF(orb_c.x() - 30.0, orb_c.y() - 30.0, cur_w, card_h)
            p.save()
            p.setOpacity(min(1.0, expand_prog * 1.4))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 26))
            p.drawRoundedRect(card_r.translated(0, 3), 30.0, 30.0)

            p.setBrush(QColor(255, 255, 255, 248))
            p.setPen(QPen(QColor(0, 0, 0, 26), 1.0))
            p.drawRoundedRect(card_r, 24.0, 24.0)

            # 左侧同心球槽
            p.setPen(QPen(QColor(0, 0, 0, 14), 0.9))
            p.setBrush(QColor("#F3F3F5"))
            p.drawEllipse(orb_c, 24.0, 24.0)

            if k > 0.35:
                inner_a = min(1.0, (k - 0.35) / 0.65)
                p.setOpacity(inner_a)
                # 中间灰底圆角输入框
                in_r = QRectF(card_r.x() + 60.0, card_r.y() + 6.0, max(20.0, cur_w - 122.0), 48.0)
                p.setBrush(QColor("#F5F5F7"))
                p.setPen(QPen(QColor(0, 0, 0, 16), 0.9))
                p.drawRoundedRect(in_r, 12.0, 12.0)
                p.setPen(QColor("#71717A"))
                p.setFont(QFont("Microsoft YaHei UI", 8.5))
                ph = "给助手发消息…" if self._lang == "zh" else "Message assistant..."
                p.drawText(in_r.adjusted(9, 7, -26, -6), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, ph)
                # 黑圆白箭发送钮
                sb = QRectF(in_r.right() - 23, in_r.bottom() - 23, 19, 19)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#111111"))
                p.drawEllipse(sb)
                paint_svg_icon(p, "arrow_up", sb.adjusted(4, 4, -4, -4), color="#FFFFFF", stroke_width=2.0)

                # 右侧 2×2 透明底四圆钮（严格无灰框！）
                bx0 = card_r.right() - 54.0
                by0 = card_r.y() + 7.0
                specs = [
                    (0, 0, "volume_2", "#F4F4F5", "#111111"),
                    (1, 0, "mic_off", "#F4F4F5", "#71717A"),
                    (0, 1, "settings", "#F4F4F5", "#111111"),
                    (1, 1, "x", "#111111", "#FFFFFF"),
                ]
                for gc, gr, iname, bgc, fgc in specs:
                    br = QRectF(bx0 + gc * 24.0, by0 + gr * 24.0, 21.0, 21.0)
                    p.setPen(QPen(QColor(0, 0, 0, 20), 0.8))
                    p.setBrush(QColor(bgc))
                    p.drawEllipse(br)
                    paint_svg_icon(p, iname, br.adjusted(5, 5, -5, -5), color=fgc, stroke_width=1.8)
            p.restore()

        # 2. 墨雾小球本体
        base_r = (20.5 if expand_prog > 0.4 else 24.5) * orb_scale
        sh = QRadialGradient(QPointF(orb_c.x(), orb_c.y() + 2.5), base_r + 9.0)
        sh.setColorAt(0.0, QColor(0, 0, 0, 46))
        sh.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(sh)
        p.drawEllipse(QPointF(orb_c.x(), orb_c.y() + 2.5), base_r + 9.0, base_r + 9.0)

        p.save()
        clip = QPainterPath()
        clip.addEllipse(orb_c, base_r, base_r)
        p.setClipPath(clip)
        p.drawImage(QRectF(orb_c.x() - base_r, orb_c.y() - base_r, base_r * 2, base_r * 2), self._orb_img)
        p.restore()

        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(17, 17, 17, 72 if mic_active else 32), 1.1))
        p.drawEllipse(orb_c, base_r, base_r)

        # 3. 收起态右上角迷你麦克风圆钮
        if expand_prog < 0.25:
            p.save()
            p.setOpacity(1.0 - expand_prog * 4.0)
            mr = QRectF(orb_c.x() + 14.0, orb_c.y() - 27.0, 20.0, 20.0)
            p.setBrush(QColor("#111111") if mic_active else QColor("#FFFFFF"))
            p.setPen(QPen(QColor(0, 0, 0, 38), 1.0))
            p.drawEllipse(mr)
            paint_svg_icon(
                p,
                "mic" if mic_active else "mic_off",
                mr.adjusted(4.5, 4.5, -4.5, -4.5),
                color="#FFFFFF" if mic_active else "#52525B",
                stroke_width=1.8,
            )
            p.restore()

        # 4. 长按蓄力外扩同心进度环
        if hold_prog > 0.01:
            er = base_r + 3.0 + hold_prog * 9.0
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(17, 17, 17, int(45 + 90 * hold_prog)), 1.4))
            p.drawEllipse(orb_c, er, er)
            p.setPen(QPen(QColor(17, 17, 17, 235), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(QRectF(orb_c.x() - er, orb_c.y() - er, er * 2, er * 2), 90 * 16, -int(hold_prog * 360 * 16))

        # 5. 球下正居中极简贴字白色胶囊
        if pill_text:
            f_pill = QFont("Microsoft YaHei UI", 8.5, QFont.Weight.Medium)
            p.setFont(f_pill)
            fm = QFontMetrics(f_pill)
            tw = min(280, fm.horizontalAdvance(pill_text) + 4)
            pw = 10 + 14 + 6 + tw + 11
            ph = 26.0
            pr = QRectF(orb_c.x() - pw / 2.0, orb_c.y() + base_r + 9.0, pw, ph)
            p.setPen(QPen(QColor(0, 0, 0, 24), 1.0))
            p.setBrush(QColor(255, 255, 255, 246))
            p.drawRoundedRect(pr, 13.0, 13.0)
            ix = pr.x() + 10.0
            iy = pr.y() + 6.0
            if pill_mode == "thinking":
                # 8 瓣交替闪烁思考标志
                scx, scy = ix + 7.0, iy + 7.0
                phase = self._stage_t * 5.0
                for k in range(8):
                    ang = k * (math.pi / 4.0)
                    wave = 0.5 + 0.5 * math.sin(phase - k * (math.pi / 4.0) + (math.pi if k % 2 else 0.0))
                    a = int(42 + 195 * (wave ** 1.3))
                    p.setPen(QPen(QColor(17, 17, 17, a), 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                    p.drawLine(
                        QPointF(scx + math.cos(ang) * 2.4, scy + math.sin(ang) * 2.4),
                        QPointF(scx + math.cos(ang) * 5.4, scy + math.sin(ang) * 5.4),
                    )
            else:
                ico_n = "mic" if pill_mode == "listening" else ("check" if pill_mode == "done" else "radio")
                paint_svg_icon(p, ico_n, QRectF(ix, iy, 13, 13), color="#111111", stroke_width=1.8)
            p.setPen(QColor("#111111"))
            p.drawText(QRectF(ix + 19.0, pr.y(), tw, ph), Qt.AlignmentFlag.AlignCenter, pill_text)

        # 6. 浅灰白可拖动回答大框（紧贴顶部居中墨雾球下方，偏右展示避免遮挡左侧 22°C 天气主卡）
        if answer_prog > 0.02:
            ak = self._ease_out(answer_prog)
            aw, ah = 264.0, 82.0
            ax = min(float(self.width()) - aw - 18.0, max(18.0, orb_c.x() + 42.0))
            ay = orb_c.y() + base_r + 44.0 + (1.0 - ak) * 8.0
            ar = QRectF(ax, ay, aw, ah)
            p.save()
            p.setOpacity(ak)
            p.setPen(QPen(QColor(0, 0, 0, 26), 1.0))
            p.setBrush(QColor(246, 246, 248, 252))
            p.drawRoundedRect(ar, 14.0, 14.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(17, 17, 17, 45))
            p.drawRoundedRect(QRectF(ar.center().x() - 14.0, ar.y() + 7.5, 28.0, 3.0), 1.5, 1.5)
            paint_svg_icon(p, "x", QRectF(ar.right() - 19.0, ar.y() + 7.0, 10.0, 10.0), color="#6E6E73", stroke_width=1.8)
            p.setPen(QColor("#111111"))
            p.setFont(QFont("Microsoft YaHei UI", 8.6))
            ans_txt = (
                "美国加利福尼亚州今日晴朗，当前 22°C，降水概率 0%，湿度 42%，风速 8 km/h，未来几天 13°C ~ 23°C。"
                if self._lang == "zh"
                else "California is sunny today at 22°C (72°F), 0% precipitation, 42% humidity, wind 8 km/h."
            )
            p.drawText(ar.adjusted(13, 20, -18, -8), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, ans_txt)
            p.restore()

    def _draw_stage_blue_halo(self, p: QPainter, strength: float) -> None:
        if strength <= 0.01:
            return
        w, h = float(self.width()), float(self.height())
        depth = 18.0
        ea = int(145 * strength)
        ma = int(45 * strength)
        p.setPen(Qt.PenStyle.NoPen)
        for rect, s_pt, e_pt in (
            (QRectF(0, 0, w, depth), QPointF(0, 0), QPointF(0, depth)),
            (QRectF(0, h - depth, w, depth), QPointF(0, h), QPointF(0, h - depth)),
            (QRectF(0, 0, depth, h), QPointF(0, 0), QPointF(depth, 0)),
            (QRectF(w - depth, 0, depth, h), QPointF(w, 0), QPointF(w - depth, 0)),
        ):
            g = QLinearGradient(s_pt, e_pt)
            g.setColorAt(0.0, QColor(115, 195, 255, ea))
            g.setColorAt(0.38, QColor(115, 195, 255, ma))
            g.setColorAt(1.0, QColor(115, 195, 255, 0))
            p.setBrush(g)
            p.drawRect(rect)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        # 圆角裁剪整个模拟 Win11 桌面视口
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14.0, 14.0)
        p.setClipPath(clip)

        t = self._stage_t
        orb_c = self._orb_center()
        chrome_c = self._chrome_icon_center()

        # 计算各子步骤状态（Sub-step 3 严格 1:1 复刻真实 trace `20261227_073100_a092e2` 全部 3 步！）
        chrome_selected = self._substep == 3 and (3.00 <= t < 3.45)
        chrome_open_prog = max(0.0, min(1.0, (t - 3.25) / 0.42)) if self._substep == 3 else 0.0
        self._draw_wallpaper_and_win11_desktop(p, chrome_selected=chrome_selected, chrome_open=chrome_open_prog > 0.1)
        if chrome_open_prog > 0.01:
            q_full = "加利福尼亚州今日天气" if self._lang == "zh" else "California weather today"
            typed_q = ""
            hk_badge = ""
            if 4.15 <= t < 5.65:
                if t < 4.45:
                    hk_badge = "Ctrl + L"
                elif t < 5.30:
                    n_c = max(1, int(len(q_full) * min(1.0, (t - 4.42) / 0.80)))
                    typed_q = q_full[:n_c]
                else:
                    typed_q = q_full
                    hk_badge = "Enter"
            weather_blend = max(0.0, min(1.0, (t - 5.45) / 0.36))
            self._draw_real_chrome_window(
                p,
                open_prog=chrome_open_prog,
                typed_query=typed_q,
                weather_blend=weather_blend,
                hotkey_badge=hk_badge,
            )

        # AI 执行任务时的柔和浅蓝全屏光晕（严格贯穿真实 Step 1 + Step 2 + Step 3，完成后平滑淡出）
        if self._substep == 3:
            if 1.85 <= t < 6.35:
                halo_k = min(1.0, (t - 1.85) / 0.25)
            elif 6.35 <= t < 6.85:
                halo_k = max(0.0, 1.0 - (t - 6.35) / 0.50)
            else:
                halo_k = 0.0
            self._draw_stage_blue_halo(p, halo_k)

        # Sub-step 0：单击小球开关麦克风（普通白色鼠标，无点击圈，仅缩小→回弹）
        if self._substep == 0:
            cyc = t % 4.0
            start_p = QPointF(orb_c.x() + 108.0, orb_c.y() + 86.0)
            if cyc < 0.85:
                cur_p = self._bezier(start_p, QPointF(orb_c.x() + 70, orb_c.y() + 18), orb_c, self._ease_in_out(cyc / 0.85))
                c_scale = 1.0
            elif cyc < 1.15:
                cur_p = orb_c
                c_scale = self._normal_click_scale(cyc - 0.92)
            elif cyc < 2.55:
                cur_p = orb_c
                c_scale = 1.0
            elif cyc < 2.85:
                cur_p = orb_c
                c_scale = self._normal_click_scale(cyc - 2.58)
            else:
                cur_p = orb_c
                c_scale = 1.0
            mic_on = 1.05 <= cyc < 2.68
            pill_txt = (
                ("麦克风已开启" if self._lang == "zh" else "Mic On")
                if mic_on
                else (("麦克风已关闭" if self._lang == "zh" else "Mic Off") if cyc >= 2.68 else "")
            )
            self._draw_orb_and_dock(
                p,
                orb_c=orb_c,
                orb_scale=0.94 if c_scale < 0.92 else 1.0,
                mic_active=mic_on,
                pill_mode="listening" if mic_on else "idle",
                pill_text=pill_txt,
            )
            draw_normal_demo_cursor(p, cur_p, click_scale=c_scale)

        # Sub-step 1：长按小球展开聊天框（普通白色鼠标按住微缩 + 蓄力圆环 → 聊天框向右展开）
        elif self._substep == 1:
            start_p = QPointF(orb_c.x() + 110.0, orb_c.y() + 80.0)
            if t < 0.75:
                cur_p = self._bezier(start_p, QPointF(orb_c.x() + 65, orb_c.y() + 18), orb_c, self._ease_in_out(t / 0.75))
                c_scale = 1.0
                hold_p = 0.0
                exp_p = 0.0
            elif t < 1.75:
                cur_p = orb_c
                c_scale = 0.82
                hold_p = (t - 0.75) / 1.0
                exp_p = 0.0
            else:
                move_away = min(1.0, (t - 1.85) / 0.65) if t > 1.85 else 0.0
                cur_p = QPointF(orb_c.x() + 135.0 * self._ease_out(move_away), orb_c.y() + 10.0 * move_away)
                c_scale = 1.0
                hold_p = 0.0
                exp_p = min(1.0, (t - 1.75) / 0.32)
            self._draw_orb_and_dock(
                p,
                orb_c=orb_c,
                orb_scale=0.93 if hold_p > 0.0 else 1.0,
                hold_prog=hold_p,
                expand_prog=exp_p,
            )
            draw_normal_demo_cursor(p, cur_p, click_scale=c_scale)

        # Sub-step 2：再次单击小球收回聊天框（同一界面接着展开态，单击后平滑收回）
        elif self._substep == 2:
            start_p = QPointF(orb_c.x() + 135.0, orb_c.y() + 16.0)
            if t < 0.75:
                cur_p = self._bezier(start_p, QPointF(orb_c.x() + 72, orb_c.y() - 18), orb_c, self._ease_in_out(t / 0.75))
                c_scale = 1.0
                exp_p = 1.0
            elif t < 1.05:
                cur_p = orb_c
                c_scale = self._normal_click_scale(t - 0.80)
                exp_p = 1.0 if t < 0.94 else max(0.0, 1.0 - (t - 0.94) / 0.28)
            else:
                cur_p = orb_c
                c_scale = 1.0
                exp_p = max(0.0, 1.0 - (t - 0.94) / 0.28)
            self._draw_orb_and_dock(p, orb_c=orb_c, orb_scale=0.94 if c_scale < 0.92 else 1.0, expand_prog=exp_p)
            draw_normal_demo_cursor(p, cur_p, click_scale=c_scale)

        # Sub-step 3：1:1 复刻真实 trace `20261227_073100_a092e2`（语音输入 → Step1 双击 Chrome 开新标签 → Step2 Ctrl+L 输入搜索天气 → Step3 汇总回答大框）
        else:
            full_cmd = (
                "打开 Google Chrome 查询加利福尼亚州今日天气"
                if self._lang == "zh"
                else "Open Google Chrome and check California weather today"
            )
            if t < 1.85:
                n_ch = max(1, int(len(full_cmd) * min(1.0, max(0.0, (t - 0.12) / 1.38))))
                orb_sc = 0.84 + 0.03 * math.sin(t * 9.0)
                pill_m, pill_t = "listening", full_cmd[:n_ch]
                ans_p = 0.0
            elif t < 2.35:
                orb_sc = 1.0
                pill_m, pill_t = "thinking", "Thinking..."
                ans_p = 0.0
            elif t < 3.70:
                orb_sc = 1.0
                pill_m = "acting"
                pill_t = "双击打开 Google Chrome 浏览器" if self._lang == "zh" else "Double-click Google Chrome"
                ans_p = 0.0
            elif t < 4.15:
                orb_sc = 1.0
                pill_m, pill_t = "thinking", "Thinking..."
                ans_p = 0.0
            elif t < 5.90:
                orb_sc = 1.0
                pill_m = "acting"
                pill_t = "在地址栏输入搜索加利福尼亚州今日天气" if self._lang == "zh" else "Search California weather in address bar"
                ans_p = 0.0
            elif t < 6.35:
                orb_sc = 1.0
                pill_m, pill_t = "thinking", "Thinking..."
                ans_p = 0.0
            else:
                orb_sc = 1.0 + 0.11 * abs(math.sin(t * 7.5))
                pill_m = "done"
                pill_t = "已完成" if self._lang == "zh" else "Done"
                ans_p = min(1.0, (t - 6.40) / 0.35)

            self._draw_orb_and_dock(
                p,
                orb_c=orb_c,
                orb_scale=orb_sc,
                mic_active=(t < 1.85),
                pill_mode=pill_m,
                pill_text=pill_t,
                answer_prog=ans_p,
            )

            # Step 1 AI 专属光标（逐点消散拖尾 + 新高质感点击圈双击真实 Chrome 图标！）
            if 2.35 <= t <= 3.70:
                if len(self._ai_trail) >= 2:
                    draw_ai_trail(p, list(self._ai_trail), t, ttl_sec=0.55)
                start_pt = QPointF(orb_c.x(), orb_c.y() + 42.0)
                ctrl_pt = QPointF(self.width() * 0.24, self.height() * 0.14)
                u = self._ease_in_out(min(1.0, (t - 2.35) / 0.72))
                ai_pt = self._bezier(start_pt, ctrl_pt, chrome_c, u)
                ai_sc = 1.0
                if t >= 3.08:
                    el = t - 3.08
                    draw_ai_click_ring(p, chrome_c, el, is_double=True)
                    ai_sc = ai_cursor_click_scale(el)
                draw_ai_cursor_shape(p, ai_pt, scale=ai_sc)

        # 细微外描边收口
        p.setClipping(False)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(0, 0, 0, 28), 1.0))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 14.0, 14.0)
        p.end()


# ── 完整 3 屏首次启动引导主窗体 ─────────────────────────────────────────────


class OnboardingWizardWindow(QDialog):
    """首次启动 3 屏引导向导（语言选择 → 右划进入连续 Win11 动画教学 → 右划进入首个模型引导配置）。"""

    onboarding_completed = Signal(object)  # ModelConfig
    _test_done = Signal(bool, str)

    def __init__(self, current_config: ModelConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = copy.deepcopy(current_config)
        self._config.sync_current_to_profiles()
        self._lang: str = "en" if self._config.ui_language == "en" else "zh"
        self._tut_substep: int = 0
        self._key_visible: bool = False

        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.resize(940, 660)
        self.setMinimumSize(860, 600)

        self._test_done.connect(self._on_test_done)
        self._apply_styles()
        self._build_ui()
        self._retranslate()
        install_apple_click_transitions(self)

    def _apply_styles(self) -> None:
        chev_url = get_qss_icon_url("chevron_down", color="#6E6E73", size=13, stroke_width=1.9)
        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: #F7F7F8;
                color: #111111;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 13px;
            }}
            QLabel#heroTitle {{
                color: #111111;
                font-size: 24px;
                font-weight: 700;
            }}
            QLabel#heroSub {{
                color: #6E6E73;
                font-size: 13.5px;
            }}
            QLabel#stepTitle {{
                color: #111111;
                font-size: 17px;
                font-weight: 700;
            }}
            QLabel#stepSub {{
                color: #6E6E73;
                font-size: 12.5px;
            }}
            QPushButton#langCard {{
                background-color: transparent;
                color: #111111;
                border: 1.5px solid transparent;
                border-radius: 16px;
                padding: 18px 22px;
                text-align: left;
                font-size: 15px;
                font-weight: 600;
            }}
            QPushButton#langCard:!checked:hover {{
                border-color: rgba(0, 0, 0, 0.24);
                background-color: rgba(0, 0, 0, 0.02);
            }}
            QPushButton#langCard:checked {{
                border: 2px solid transparent;
                background-color: transparent;
            }}
            QFrame#setupCard {{
                background-color: #FFFFFF;
                border: 1px solid rgba(0, 0, 0, 0.09);
                border-radius: 16px;
            }}
            QComboBox#pillCombo, QLineEdit#pillInput {{
                background-color: #F5F5F7;
                color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.10);
                border-radius: 17px;
                padding: 5px 14px;
                min-height: 26px;
                font-size: 13px;
            }}
            QComboBox#pillCombo {{ padding-right: 32px; }}
            QComboBox#pillCombo:focus, QLineEdit#pillInput:focus {{
                background-color: #FFFFFF;
                border: 1.4px solid #111111;
            }}
            QComboBox#pillCombo::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                border: none;
                width: 28px;
            }}
            QComboBox#pillCombo::down-arrow {{
                image: url("{chev_url}");
                width: 13px;
                height: 13px;
            }}
            QComboBox#pillCombo QAbstractItemView {{
                background-color: #FFFFFF;
                color: #111111;
                selection-background-color: #F4F4F5;
                selection-color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.14);
                outline: 0;
            }}
            QPushButton#primaryBtn {{
                background-color: #111111;
                color: #FFFFFF;
                border: 1px solid #111111;
                border-radius: 20px;
                padding: 0px 26px;
                min-height: 40px;
                font-size: 13.5px;
                font-weight: 600;
            }}
            QPushButton#primaryBtn:hover {{ background-color: #27272A; }}
            QPushButton#pillBtn {{
                background-color: #ECECEF;
                color: #111111;
                border: 1px solid rgba(0, 0, 0, 0.08);
                border-radius: 19px;
                padding: 0px 18px;
                min-height: 38px;
                font-size: 13px;
                font-weight: 600;
            }}
            QPushButton#pillBtn:hover {{ background-color: #E2E2E7; }}
            QPushButton#pillBtn:disabled, QPushButton#pillBtn[busy="true"] {{
                background-color: #E5E5EA;
                color: #8E8E93;
                border-color: rgba(0, 0, 0, 0.05);
            }}
            QPushButton#iconBtn {{
                background-color: #F4F4F5;
                border: 1px solid rgba(0, 0, 0, 0.09);
                border-radius: 11px;
                min-width: 36px;
                min-height: 36px;
            }}
            QPushButton#iconBtn:hover {{ background-color: #E4E4E7; }}
            """
        )

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._stack = _SlidingPageStack(self)
        self._stack.add_page(self._build_screen_1_language())
        self._stack.add_page(self._build_screen_2_tutorial())
        self._stack.add_page(self._build_screen_3_model_setup())
        root.addWidget(self._stack, 1)

    # ── Screen 1：选择语言过场页 ────────────────────────────────────────────

    def _build_screen_1_language(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(56, 48, 56, 40)
        lay.setSpacing(14)

        lay.addStretch(1)
        orb_row = QHBoxLayout()
        orb_row.addStretch(1)
        self._orb_badge = _PreviewOrbBadge(92)
        orb_row.addWidget(self._orb_badge)
        orb_row.addStretch(1)
        lay.addLayout(orb_row)

        self._lbl_s1_title = QLabel("")
        self._lbl_s1_title.setObjectName("heroTitle")
        self._lbl_s1_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._lbl_s1_title)

        self._lbl_s1_sub = QLabel("")
        self._lbl_s1_sub.setObjectName("heroSub")
        self._lbl_s1_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._lbl_s1_sub)
        lay.addSpacing(18)

        cards_wrap = QHBoxLayout()
        cards_wrap.addStretch(1)
        self._lang_grid_box = LiquidGlassGridContainer(radius=16.0)
        cards = QHBoxLayout(self._lang_grid_box)
        cards.setContentsMargins(0, 0, 0, 0)
        cards.setSpacing(16)
        self._btn_lang_zh = QPushButton("简体中文\n中文界面与中文交互引导", self._lang_grid_box)
        self._btn_lang_zh.setObjectName("langCard")
        self._btn_lang_zh.setCheckable(True)
        self._btn_lang_zh.setFixedSize(252, 86)
        self._btn_lang_zh.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_lang_zh.clicked.connect(lambda: self._pick_language("zh"))

        self._btn_lang_en = QPushButton("English\nEnglish UI & Interactive Tour", self._lang_grid_box)
        self._btn_lang_en.setObjectName("langCard")
        self._btn_lang_en.setCheckable(True)
        self._btn_lang_en.setFixedSize(252, 86)
        self._btn_lang_en.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_lang_en.clicked.connect(lambda: self._pick_language("en"))

        cards.addWidget(self._btn_lang_zh)
        cards.addWidget(self._btn_lang_en)
        self._lang_grid_box.register_slot_widget(self._btn_lang_zh)
        self._lang_grid_box.register_slot_widget(self._btn_lang_en)
        cards_wrap.addWidget(self._lang_grid_box)
        cards_wrap.addStretch(1)
        lay.addLayout(cards_wrap)
        lay.addStretch(2)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self._btn_s1_next = QPushButton("")
        self._btn_s1_next.setObjectName("primaryBtn")
        self._btn_s1_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s1_next.clicked.connect(self._go_screen_2)
        foot.addWidget(self._btn_s1_next)
        foot.addStretch(1)
        lay.addLayout(foot)
        return page

    # ── Screen 2：同一个连续 Win11 桌面演示舞台 ─────────────────────────────

    def _build_screen_2_tutorial(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(32, 22, 32, 24)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        tcol = QVBoxLayout()
        tcol.setSpacing(2)
        self._lbl_s2_title = QLabel("")
        self._lbl_s2_title.setObjectName("stepTitle")
        self._lbl_s2_sub = QLabel("")
        self._lbl_s2_sub.setObjectName("stepSub")
        tcol.addWidget(self._lbl_s2_title)
        tcol.addWidget(self._lbl_s2_sub)
        hdr.addLayout(tcol, 1)

        # iOS 26 液态玻璃 4 步进度滑动胶囊
        self._step_indicator = LiquidGlassStepIndicator(count=4)
        hdr.addWidget(self._step_indicator, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(hdr)

        self._stage = _Win11TutorialStage()
        lay.addWidget(self._stage, 1)

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self._btn_s2_prev = QPushButton("")
        self._btn_s2_prev.setObjectName("pillBtn")
        self._btn_s2_prev.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s2_prev.clicked.connect(self._on_s2_prev)

        self._btn_s2_replay = AnimatedIconButton("", "rotate_ccw", icon_size=13)
        self._btn_s2_replay.setObjectName("pillBtn")
        self._btn_s2_replay.set_icon_colors(normal="#111111", hover="#111111", disabled="#8E8E93")
        self._btn_s2_replay.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s2_replay.clicked.connect(lambda: self._stage.start_substep(self._tut_substep))

        self._btn_s2_next = QPushButton("")
        self._btn_s2_next.setObjectName("primaryBtn")
        self._btn_s2_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s2_next.clicked.connect(self._on_s2_next)

        foot.addWidget(self._btn_s2_prev)
        foot.addWidget(self._btn_s2_replay)
        foot.addStretch(1)
        foot.addWidget(self._btn_s2_next)
        lay.addLayout(foot)
        return page

    # ── Screen 3：独立引导配置第一个模型（可跳过） ──────────────────────────

    def _build_screen_3_model_setup(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(64, 38, 64, 34)
        lay.setSpacing(14)

        self._lbl_s3_title = QLabel("")
        self._lbl_s3_title.setObjectName("heroTitle")
        self._lbl_s3_sub = QLabel("")
        self._lbl_s3_sub.setObjectName("heroSub")
        self._lbl_s3_sub.setWordWrap(True)
        lay.addWidget(self._lbl_s3_title)
        lay.addWidget(self._lbl_s3_sub)
        lay.addSpacing(8)

        card = QFrame()
        card.setObjectName("setupCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(24, 22, 24, 22)
        cl.setSpacing(14)

        self._lbl_s3_prov = QLabel("")
        self._lbl_s3_prov.setStyleSheet("font-weight: 600; color: #111111;")
        self._combo_s3_prov = QComboBox()
        self._combo_s3_prov.setObjectName("pillCombo")
        for key, meta in PROVIDER_PRESETS.items():
            self._combo_s3_prov.addItem(str(meta["label"]), key)
        idx = self._combo_s3_prov.findData(self._config.provider)
        if idx >= 0:
            self._combo_s3_prov.setCurrentIndex(idx)
        self._combo_s3_prov.currentIndexChanged.connect(self._on_s3_provider_changed)
        cl.addWidget(self._lbl_s3_prov)
        cl.addWidget(self._combo_s3_prov)

        self._lbl_s3_hint = QLabel("")
        self._lbl_s3_hint.setStyleSheet("color: #6E6E73; font-size: 12px;")
        self._lbl_s3_hint.setWordWrap(True)
        cl.addWidget(self._lbl_s3_hint)

        self._lbl_s3_key = QLabel("API Key")
        self._lbl_s3_key.setStyleSheet("font-weight: 600; color: #111111;")
        krow = QHBoxLayout()
        krow.setSpacing(8)
        self._ed_s3_key = QLineEdit(self._config.api_key)
        self._ed_s3_key.setObjectName("pillInput")
        self._ed_s3_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._btn_s3_eye = AnimatedIconButton("", "eye", icon_size=14)
        self._btn_s3_eye.setObjectName("iconBtn")
        self._btn_s3_eye.set_icon_colors(normal="#111111", hover="#111111", disabled="#8E8E93")
        self._btn_s3_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s3_eye.clicked.connect(self._toggle_s3_eye)
        krow.addWidget(self._ed_s3_key, 1)
        krow.addWidget(self._btn_s3_eye)
        cl.addWidget(self._lbl_s3_key)
        cl.addLayout(krow)

        self._lbl_s3_proxy = QLabel("")
        self._lbl_s3_proxy.setStyleSheet("font-weight: 600; color: #111111;")
        self._ed_s3_proxy = QLineEdit(self._config.proxy_url)
        self._ed_s3_proxy.setObjectName("pillInput")
        cl.addWidget(self._lbl_s3_proxy)
        cl.addWidget(self._ed_s3_proxy)

        trow = QHBoxLayout()
        self._btn_s3_test = AnimatedIconButton("", "plug", icon_size=13)
        self._btn_s3_test.setObjectName("pillBtn")
        self._btn_s3_test.set_icon_colors(normal="#111111", hover="#111111", disabled="#8E8E93")
        self._btn_s3_test.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s3_test.clicked.connect(self._on_s3_test)
        self._lbl_s3_status = QLabel("")
        self._lbl_s3_status.setStyleSheet("color: #6E6E73; font-size: 12px;")
        self._lbl_s3_status.setWordWrap(True)
        trow.addWidget(self._btn_s3_test)
        trow.addWidget(self._lbl_s3_status, 1)
        cl.addLayout(trow)

        lay.addWidget(card)
        lay.addStretch(1)

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self._btn_s3_back = QPushButton("")
        self._btn_s3_back.setObjectName("pillBtn")
        self._btn_s3_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s3_back.clicked.connect(lambda: self._stack.set_current_index(1, animate=True))

        self._btn_s3_skip = QPushButton("")
        self._btn_s3_skip.setObjectName("pillBtn")
        self._btn_s3_skip.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s3_skip.clicked.connect(lambda: self._finish_onboarding(save_key=False))

        self._btn_s3_done = QPushButton("")
        self._btn_s3_done.setObjectName("primaryBtn")
        self._btn_s3_done.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_s3_done.clicked.connect(lambda: self._finish_onboarding(save_key=True))

        foot.addWidget(self._btn_s3_back)
        foot.addStretch(1)
        foot.addWidget(self._btn_s3_skip)
        foot.addWidget(self._btn_s3_done)
        lay.addLayout(foot)

        self._on_s3_provider_changed()
        return page

    # ── 状态与交互逻辑 ──────────────────────────────────────────────────────

    def _pick_language(self, lang: str) -> None:
        self._lang = "en" if lang == "en" else "zh"
        self._config.ui_language = self._lang
        self._stage.set_lang(self._lang)
        self._retranslate()

    def _retranslate(self) -> None:
        zh = self._lang == "zh"
        self.setWindowTitle("欢迎使用 Skydive" if zh else "Welcome to Skydive")
        self._btn_lang_zh.setChecked(zh)
        self._btn_lang_en.setChecked(not zh)
        self._lang_grid_box.set_active_widget(
            self._btn_lang_zh if zh else self._btn_lang_en,
            animate=self.isVisible(),
        )
        self._lbl_s1_title.setText("欢迎使用 Skydive" if zh else "Welcome to Skydive")
        self._lbl_s1_sub.setText(
            "选择你的显示语言，接下来用 30 秒交互动画带你熟悉全部核心用法"
            if zh
            else "Choose your display language, then take a 30-second interactive tour"
        )
        self._btn_s1_next.setText("下一步  →" if zh else "Continue  →")

        self._stage.set_lang(self._lang)
        self._btn_s2_prev.setText("上一步" if zh else "Back")
        self._btn_s2_replay.setText("重播本段" if zh else "Replay")
        self._update_s2_header()

        self._lbl_s3_title.setText("配置你的第一个 AI 模型" if zh else "Connect Your First AI Model")
        self._lbl_s3_sub.setText(
            "只需填好一个 API Key 即可立即开始语音或文字操控桌面；现在也可以先跳过，稍后在控制中心随时补充。"
            if zh
            else "Add an API key to start controlling your desktop right away, or skip and configure it later in Settings."
        )
        self._lbl_s3_prov.setText("选择服务商" if zh else "Provider")
        self._ed_s3_key.setPlaceholderText(
            "粘贴 API Key（也可先留空并点击右下角「跳过」）" if zh else "Paste your API Key (or click Skip)"
        )
        self._lbl_s3_proxy.setText("代理地址（可选，国内直连模型留空）" if zh else "Proxy URL (optional)")
        self._ed_s3_proxy.setPlaceholderText(
            "socks5://127.0.0.1:2801 或 http://127.0.0.1:7890"
            if zh
            else "socks5://127.0.0.1:2801 or http://127.0.0.1:7890"
        )
        self._btn_s3_test.setText("测试连通性" if zh else "Test Connection")
        self._btn_s3_back.setText("返回教程" if zh else "Back to Tour")
        self._btn_s3_skip.setText("跳过" if zh else "Skip")
        self._btn_s3_done.setText("下一步 · 进入设置" if zh else "Next · Open Settings")

        # 同步刷新第 3 屏服务商下拉标签与模型推荐说明语言
        self._combo_s3_prov.blockSignals(True)
        for i in range(self._combo_s3_prov.count()):
            pk = str(self._combo_s3_prov.itemData(i) or "")
            if pk in PROVIDER_PRESETS:
                self._combo_s3_prov.setItemText(i, get_provider_runtime_profile(pk, lang=self._lang)["label"])
        self._combo_s3_prov.blockSignals(False)
        self._update_s3_provider_hint()

    def _update_s2_header(self) -> None:
        zh = self._lang == "zh"
        steps_zh = [
            ("1 / 4  ·  单击墨雾球，随时开关麦克风", "普通单击一下小球即可开启或关闭实时语音监听，右上角迷你图标同步切换。"),
            ("2 / 4  ·  长按墨雾球，展开聊天输入框", "按住小球约 0.4 秒，灵动岛聊天框向右顺滑展开，可直接打字下达指令。"),
            ("3 / 4  ·  再次单击墨雾球，收回聊天框", "展开状态下轻点一下小球，即可优雅收回为极简悬浮墨雾球，绝不挡屏。"),
            ("4 / 4  ·  开口即执行，AI 替你操控并总结回答", "说出「打开 Google Chrome 查询加利福尼亚州今日天气」，AI 光标自动完成并给出清晰文字结果。"),
        ]
        steps_en = [
            ("1 / 4  ·  Single-click the Orb to toggle Mic", "Click once to turn live voice listening on or off anytime."),
            ("2 / 4  ·  Long-press to expand the Chat Bar", "Hold the orb briefly and the Dynamic-Island input bar glides out."),
            ("3 / 4  ·  Click the Orb again to collapse", "Tap the orb while expanded to tuck the panel cleanly away."),
            ("4 / 4  ·  Speak naturally — AI acts & answers", "Say 'Open Google Chrome and check California weather today' and watch the AI cursor work."),
        ]
        t, s = (steps_zh if zh else steps_en)[self._tut_substep]
        self._lbl_s2_title.setText(t)
        self._lbl_s2_sub.setText(s)
        self._btn_s2_next.setText(
            ("下一步 · 配置模型  →" if zh else "Next · Model Setup  →")
            if self._tut_substep == 3
            else ("下一步  →" if zh else "Next  →")
        )
        self._step_indicator.set_step(self._tut_substep, animate=self.isVisible())

    def _go_screen_2(self) -> None:
        self._tut_substep = 0
        self._stage.set_lang(self._lang)
        self._update_s2_header()
        self._stack.set_current_index(1, animate=True)
        self._stage.start_substep(0)

    def _on_s2_prev(self) -> None:
        if self._tut_substep > 0:
            self._tut_substep -= 1
            self._update_s2_header()
            self._stage.start_substep(self._tut_substep)
        else:
            self._stage.stop_anim()
            self._stack.set_current_index(0, animate=True)

    def _on_s2_next(self) -> None:
        if self._tut_substep < 3:
            # 同一个演示界面内推进步骤，不换页！
            self._tut_substep += 1
            self._update_s2_header()
            self._stage.start_substep(self._tut_substep)
        else:
            # 第 2 屏演完，右划切换进入第 3 屏（独立引导配置第一个模型）
            self._stage.stop_anim()
            self._stack.set_current_index(2, animate=True)

    def _update_s3_provider_hint(self) -> None:
        prov = str(self._combo_s3_prov.currentData() or "gemini")
        prof = get_provider_runtime_profile(prov, lang=self._lang)
        if self._lang == "en":
            self._lbl_s3_hint.setText(f"{prof['hint']}  (Recommended: {prof['best_model']})")
        else:
            self._lbl_s3_hint.setText(f"{prof['hint']}  （默认推荐：{prof['best_model']}）")

    def _on_s3_provider_changed(self) -> None:
        prov = str(self._combo_s3_prov.currentData() or "gemini")
        saved = self._config.provider_profiles.get(prov) or {}
        self._ed_s3_key.setText(saved.get("api_key", ""))
        self._ed_s3_proxy.setText(saved.get("proxy_url", ""))
        self._update_s3_provider_hint()

    def _toggle_s3_eye(self) -> None:
        self._key_visible = not self._key_visible
        self._ed_s3_key.setEchoMode(QLineEdit.EchoMode.Normal if self._key_visible else QLineEdit.EchoMode.Password)
        self._btn_s3_eye.set_icon_name("eye_off" if self._key_visible else "eye", trigger_anim=True)

    def _build_s3_temp_cfg(self) -> ModelConfig:
        prov = str(self._combo_s3_prov.currentData() or "gemini")
        preset = PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"])
        saved = self._config.provider_profiles.get(prov) or {}
        return ModelConfig(
            provider=prov,
            base_url=saved.get("base_url") or str(preset["base_url"]),
            model=saved.get("model") or str(preset["model"]),
            api_key=self._ed_s3_key.text().strip(),
            proxy_url=self._ed_s3_proxy.text().strip(),
        )

    def _on_s3_test(self) -> None:
        cfg = self._build_s3_temp_cfg()
        if not cfg.api_key and not cfg.base_url.startswith(("http://127.0.0.1", "http://localhost")):
            self._lbl_s3_status.setText(
                "Please paste your API Key first, or click Skip."
                if self._lang == "en"
                else "请先粘贴 API Key 再测试，或直接点击跳过。"
            )
            return
        self._btn_s3_test.set_busy(True)
        self._lbl_s3_status.setText("Testing connection..." if self._lang == "en" else "正在验证连接…")

        def _work() -> None:
            ok, msg, _ = MultimodalModelClient(cfg).test_connection()
            self._test_done.emit(ok, msg)

        threading.Thread(target=_work, daemon=True).start()

    def _on_test_done(self, ok: bool, msg: str) -> None:
        self._btn_s3_test.set_busy(False)
        self._lbl_s3_status.setText(msg)

    def _finish_onboarding(self, *, save_key: bool) -> None:
        self._stage.stop_anim()
        cfg = copy.deepcopy(self._config)
        cfg.ui_language = self._lang
        cfg.onboarding_completed = True
        if save_key:
            key = self._ed_s3_key.text().strip()
            prov = str(self._combo_s3_prov.currentData() or cfg.provider)
            preset = PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"])
            saved = cfg.provider_profiles.get(prov) or {}
            if key:
                cfg.provider = prov
                cfg.base_url = saved.get("base_url") or str(preset["base_url"])
                cfg.model = saved.get("model") or str(preset["model"])
                cfg.api_key = key
                cfg.proxy_url = self._ed_s3_proxy.text().strip()
                cfg.sync_current_to_profiles()
        self.onboarding_completed.emit(cfg)
        self.accept()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        scr = QApplication.primaryScreen()
        if scr is not None:
            ag = scr.availableGeometry()
            self.move(
                ag.left() + max(0, (ag.width() - self.width()) // 2),
                ag.top() + max(0, (ag.height() - self.height()) // 2),
            )
        animate_window_appear(self, duration_ms=190, slide_dy=8)
