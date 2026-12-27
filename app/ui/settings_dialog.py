"""v3.10 Skydive 完整桌面客户端控制中心（通用与自定义主题颜色 · 语音与音色 · API 管理 · Token 消耗统计 · 日志查看与管理）。

设计准则：
1. 正常独立桌面应用页面（可缩放/最小化/最大化，左侧极简导航栏 + 右侧分组圆角卡片），告别窄小调试弹窗；
2. 通用与外观页仿 Apple / 图 1 分组圆角卡片：支持界面语言、外观基调、对比度、字体/字号，以及**完全自由拾色的自定义背景/前景/强调色（无任何预设模板）**，所改即所得并实时同步到悬浮球；
3. 语音与音色页：语音引擎、本地识别语种热切、12 款神经人声音色选择 + 一键试听 + 语速调节；
4. API 与模型页：6 家服务商档案总览卡片 + 独立 Key 隔离 + 实时拉取全量模型 + 最好/性价比双推荐 + 一键视觉测速；
5. Token 消耗页：自动聚合历史 trace 与实时调用账本，按服务商与模型展示输入/输出/总消耗、占比条、时间筛选与 CSV 导出；
6. 日志管理页：任务日志 / 语音日志 / 启动错误分类检索、结构化步骤视图与原始 JSONL 切换、打开 report.html / 目录 / 导出 / 删除 / 清理旧日志。
"""

from __future__ import annotations

import copy
import datetime
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QKeyEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.agent.model_client import (
    PROVIDER_PRESETS,
    ModelConfig,
    MultimodalModelClient,
    format_model_display,
    get_provider_runtime_profile,
    strip_model_display,
)
from app.trace.usage_tracker import (
    FlowchartNode,
    LogEntrySummary,
    aggregate_token_usage,
    cleanup_old_task_logs,
    delete_log_entry,
    export_usage_csv,
    format_bytes,
    format_compact_int,
    format_log_entry_detail,
    get_log_entry_images,
    list_log_entries,
    parse_log_flowchart,
    provider_display_name,
    reset_token_usage,
)
from app.ui.animated_icons import (
    AnimatedIconButton,
    LiquidGlassGridContainer,
    LiquidGlassNavRail,
    LiquidGlassPillSwitch as _PillSwitch,
    LiquidGlassSegmentControl as _PillSegmentControl,
)
from app.ui.icons import get_icon, get_pixmap, get_qss_icon_url
from app.ui.ink_mist_orb import InkMistOrbEngine
from app.ui.motion import (
    animate_macos_window_close,
    animate_macos_window_open,
    animate_window_appear,
    install_apple_click_transitions,
)
from app.ui.theme import (
    DEFAULT_DARK_COLORS,
    DEFAULT_LIGHT_COLORS,
    UI_FONT_CHOICES,
    UI_FONT_SIZE_CHOICES,
    ThemePalette,
    build_theme_palette,
    detect_windows_dark_mode,
    normalize_hex,
    resolve_ui_lang,
    tr,
)
from app.voice.sensevoice_asr import VOICE_LANGUAGE_PRESETS, VOICE_LANGUAGE_PRESETS_EN
from app.voice.tts_engine import (
    TTS_RATE_PRESETS,
    TTS_RATE_PRESETS_EN,
    TTS_VOICE_PRESETS,
    TTS_VOICE_PRESETS_EN,
)
from app.voice.voice_session import VOICE_ENGINE_PRESETS, VOICE_ENGINE_PRESETS_EN


# ── 图 1 风格极简复刻控件（开关与分段胶囊已升级至 app.ui.animated_icons 液态玻璃版本） ──


class _ColorPickerPill(QFrame):
    """图 1 同款自由拾色胶囊 `[■ #F7F7F8]`：点击色块弹拾色器，也可直接输入 6 位 Hex，无任何模板限制。"""

    color_changed = Signal(str)

    def __init__(self, initial_hex: str = "#FFFFFF", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("colorPill")
        self.setFixedHeight(34)
        self._hex = normalize_hex(initial_hex, "#FFFFFF")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(7, 4, 9, 4)
        lay.setSpacing(7)

        self._swatch = QPushButton("")
        self._swatch.setFixedSize(20, 20)
        self._swatch.setCursor(Qt.CursorShape.PointingHandCursor)
        self._swatch.clicked.connect(self._open_picker)
        lay.addWidget(self._swatch)

        self._edit = QLineEdit(self._hex)
        self._edit.setMaxLength(7)
        self._edit.setFixedWidth(74)
        self._edit.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._edit.editingFinished.connect(self._on_text_edited)
        lay.addWidget(self._edit)

        self._refresh_swatch()

    @property
    def hex_color(self) -> str:
        return self._hex

    def set_hex(self, hex_color: str, *, emit_signal: bool = False) -> None:
        norm = normalize_hex(hex_color, self._hex)
        changed = norm != self._hex
        self._hex = norm
        self._edit.blockSignals(True)
        self._edit.setText(self._hex)
        self._edit.blockSignals(False)
        self._refresh_swatch()
        if emit_signal and changed:
            self.color_changed.emit(self._hex)

    def _refresh_swatch(self) -> None:
        self._swatch.setStyleSheet(
            f"""
            QPushButton {{
                background-color: {self._hex};
                border: 1px solid rgba(128, 128, 128, 0.35);
                border-radius: 6px;
                padding: 0px;
            }}
            QPushButton:hover {{
                border: 1.4px solid rgba(128, 128, 128, 0.72);
            }}
            """
        )

    def _open_picker(self) -> None:
        picked = QColorDialog.getColor(QColor(self._hex), self, "选择颜色 / Pick Color")
        if picked.isValid():
            self.set_hex(picked.name().upper(), emit_signal=True)

    def _on_text_edited(self) -> None:
        self.set_hex(self._edit.text(), emit_signal=True)

    def apply_palette(self, pal: ThemePalette) -> None:
        self.setStyleSheet(
            f"""
            QFrame#colorPill {{
                background-color: {pal.control_bg};
                border: 1px solid {pal.border};
                border-radius: 17px;
            }}
            QFrame#colorPill QLineEdit {{
                background: transparent;
                border: none;
                color: {pal.fg};
                font-family: 'Consolas', 'Cascadia Mono', 'Segoe UI';
                font-size: 12px;
                font-weight: 600;
                padding: 0px;
                min-height: 0px;
            }}
            """
        )
        self._refresh_swatch()


class _SettingsGroupCard(QFrame):
    """图 1 同款分组圆角白卡：自动在每行之间插入 1px 精致发丝分割线。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("settingsGroupCard")
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)
        self._row_count = 0

    def add_row(self, widget: QWidget) -> None:
        if self._row_count > 0:
            div = QFrame(self)
            div.setObjectName("cardDivider")
            div.setFixedHeight(1)
            self._lay.addWidget(div)
        self._lay.addWidget(widget)
        self._row_count += 1


def _make_setting_row(
    title: str,
    subtitle: str,
    control: QWidget,
    *,
    control_stretch: int = 0,
    has_subtitle: bool = False,
) -> Tuple[QWidget, QLabel, Optional[QLabel]]:
    row = QWidget()
    row.setObjectName("settingRow")
    lay = QHBoxLayout(row)
    lay.setContentsMargins(18, 12, 18, 12)
    lay.setSpacing(14)

    txt_col = QVBoxLayout()
    txt_col.setContentsMargins(0, 0, 0, 0)
    txt_col.setSpacing(2)
    lbl_t = QLabel(title)
    lbl_t.setObjectName("rowTitle")
    txt_col.addWidget(lbl_t)
    lbl_s: Optional[QLabel] = None
    if subtitle or has_subtitle:
        lbl_s = QLabel(subtitle)
        lbl_s.setObjectName("rowSub")
        lbl_s.setWordWrap(True)
        txt_col.addWidget(lbl_s)

    lay.addLayout(txt_col, 1 if control_stretch == 0 else 0)
    if control_stretch > 0:
        lay.addWidget(control, control_stretch)
    else:
        lay.addWidget(control, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return row, lbl_t, lbl_s


class _FlowConnectorArrow(QWidget):
    """极简苹果风流程图竖向连线与下指箭头。"""

    def __init__(self, line_color: str = "rgba(0,0,0,0.22)", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(22)
        self._color = QColor(line_color) if line_color.startswith("#") else QColor(120, 120, 128, 125)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = self.width() / 2.0
        pen = QPen(self._color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.drawLine(QPointF(cx, 1.0), QPointF(cx, 18.0))
        p.drawLine(QPointF(cx - 4.2, 13.8), QPointF(cx, 18.4))
        p.drawLine(QPointF(cx + 4.2, 13.8), QPointF(cx, 18.4))
        p.end()


class _LogFlowchartView(QScrollArea):
    """可视化日志执行流程图视图：开始节点 ↓ 步骤节点（含内嵌可点击落点/结果截图） ↓ 分支/纠偏节点 ↓ 结束节点。"""

    image_clicked = Signal(int)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("flowScroll")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._host = QWidget()
        self._host.setObjectName("flowHost")
        self._lay = QVBoxLayout(self._host)
        self._lay.setContentsMargins(10, 10, 10, 14)
        self._lay.setSpacing(0)
        self._lay.addStretch(1)
        self.setWidget(self._host)
        self._nodes_count: int = 0

    @property
    def nodes_count(self) -> int:
        return self._nodes_count

    def _clear(self) -> None:
        while self._lay.count():
            it = self._lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()
        self._nodes_count = 0

    def render_nodes(
        self,
        nodes: List[FlowchartNode],
        pal: ThemePalette,
        *,
        lang: str = "zh",
    ) -> List[Tuple[str, str]]:
        """将流程图节点渲染为完整带箭头连线的卡片流，返回全部可点击截图列表（按节点顺序排列）。"""
        self._clear()
        all_images: List[Tuple[str, str]] = []
        self._nodes_count = len(nodes)

        if not nodes:
            empty = QLabel("暂无可展示的流程节点" if lang == "zh" else "No flowchart nodes to display.")
            empty.setObjectName("rowSub")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setContentsMargins(12, 28, 12, 28)
            self._lay.addWidget(empty)
            self._lay.addStretch(1)
            return all_images

        arrow_col = "#71717A" if pal.is_dark else "#A1A1AA"

        for idx, node in enumerate(nodes):
            if idx > 0:
                self._lay.addWidget(_FlowConnectorArrow(arrow_col, self._host))

            card = QFrame(self._host)
            is_terminal = node.kind in ("start", "end")
            is_branch = node.kind == "event"
            border_style = (
                f"1.6px solid {pal.accent}"
                if (is_terminal and node.status != "fail")
                else (
                    f"1.4px dashed {pal.border_strong}"
                    if (is_branch or node.status == "fail")
                    else f"1px solid {pal.border}"
                )
            )
            bg_col = pal.control_bg if is_terminal else pal.card_bg
            rad = 15 if is_terminal else 12
            card.setStyleSheet(
                f"QFrame {{ background-color: {bg_col}; border: {border_style}; border-radius: {rad}px; }}"
            )

            cl = QVBoxLayout(card)
            cl.setContentsMargins(13, 10, 13, 10)
            cl.setSpacing(6)

            # 顶行：节点徽标胶囊 + 标题 + 时间
            top_r = QHBoxLayout()
            top_r.setContentsMargins(0, 0, 0, 0)
            top_r.setSpacing(8)

            badge = QLabel(node.badge)
            filled_badge = node.kind in ("start", "end") or (node.kind == "step" and node.status == "ok")
            if filled_badge:
                badge.setStyleSheet(
                    f"background-color: {pal.accent}; color: {pal.accent_fg}; border: none; "
                    f"border-radius: 9px; padding: 2px 8px; font-size: 10.5px; font-weight: 700;"
                )
            else:
                badge.setStyleSheet(
                    f"background-color: {pal.control_bg}; color: {pal.fg}; border: 1px solid {pal.border_strong}; "
                    f"border-radius: 9px; padding: 1px 8px; font-size: 10.5px; font-weight: 700;"
                )
            top_r.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)

            title_lbl = QLabel(node.title)
            title_lbl.setWordWrap(True)
            title_lbl.setStyleSheet(
                f"color: {pal.fg}; background: transparent; border: none; "
                f"font-size: {pal.font_size}px; font-weight: 600;"
            )
            top_r.addWidget(title_lbl, 1)

            if node.time_str:
                tm_lbl = QLabel(node.time_str)
                tm_lbl.setStyleSheet(
                    f"color: {pal.text_muted}; background: transparent; border: none; "
                    f"font-family: 'Consolas', 'Segoe UI'; font-size: 10.5px;"
                )
                top_r.addWidget(tm_lbl, 0, Qt.AlignmentFlag.AlignTop)
            cl.addLayout(top_r)

            # 状态 / 耗时 / Token 元信息胶囊行
            if node.chips:
                chip_r = QHBoxLayout()
                chip_r.setContentsMargins(0, 0, 0, 0)
                chip_r.setSpacing(5)
                for ch in node.chips[:5]:
                    c_lbl = QLabel(ch)
                    c_lbl.setStyleSheet(
                        f"background-color: {pal.bg}; color: {pal.text_secondary}; "
                        f"border: 1px solid {pal.row_divider}; border-radius: 8px; "
                        f"padding: 1px 7px; font-size: 10.5px; font-weight: 500;"
                    )
                    chip_r.addWidget(c_lbl)
                chip_r.addStretch(1)
                cl.addLayout(chip_r)

            # 简短思考摘要
            if node.thought:
                th_lbl = QLabel(("Thought: " if lang == "en" else "思考：") + node.thought)
                th_lbl.setWordWrap(True)
                th_lbl.setStyleSheet(
                    f"color: {pal.text_secondary}; background: transparent; border: none; font-size: 11.5px;"
                )
                cl.addWidget(th_lbl)

            # 详细动作 / 校验依据 / 堆栈
            if node.detail_lines:
                det_txt = "\n".join(node.detail_lines[:10])
                det_lbl = QLabel(det_txt)
                det_lbl.setWordWrap(True)
                det_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                det_lbl.setStyleSheet(
                    f"color: {pal.text_muted}; background-color: {pal.bg}; border: 1px solid {pal.row_divider}; "
                    f"border-radius: 8px; padding: 6px 9px; font-family: 'Consolas', 'Microsoft YaHei UI'; font-size: 11px;"
                )
                cl.addWidget(det_lbl)

            # 该步骤专属内嵌截图缩略图（点击直接弹出高清灯箱大图！）
            if node.images:
                img_row = QHBoxLayout()
                img_row.setContentsMargins(0, 2, 0, 0)
                img_row.setSpacing(8)
                for img_lbl, fpath in node.images:
                    g_idx = len(all_images)
                    all_images.append((img_lbl, fpath))
                    btn = QPushButton("")
                    btn.setObjectName("thumbBtn")
                    btn.setCursor(Qt.CursorShape.PointingHandCursor)
                    btn.setFixedSize(134, 88)
                    btn.setToolTip(f"{img_lbl} — {'Click to zoom' if lang == 'en' else '点击放大预览'}")
                    bl = QVBoxLayout(btn)
                    bl.setContentsMargins(4, 4, 4, 3)
                    bl.setSpacing(2)
                    pic = QLabel()
                    pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    pic.setFixedSize(124, 62)
                    pic.setStyleSheet("background: transparent; border: none;")
                    pm = QPixmap(fpath)
                    if not pm.isNull():
                        pic.setPixmap(
                            pm.scaled(
                                124,
                                62,
                                Qt.AspectRatioMode.KeepAspectRatio,
                                Qt.TransformationMode.SmoothTransformation,
                            )
                        )
                    cap = QLabel(img_lbl)
                    cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    cap.setStyleSheet(
                        f"color: {pal.text_secondary}; font-size: 10px; background: transparent; border: none;"
                    )
                    bl.addWidget(pic)
                    bl.addWidget(cap)
                    btn.clicked.connect(lambda _c=False, i=g_idx: self.image_clicked.emit(i))
                    img_row.addWidget(btn)
                img_row.addStretch(1)
                cl.addLayout(img_row)

            self._lay.addWidget(card)

        self._lay.addStretch(1)
        return all_images


class _ImageLightboxDialog(QDialog):
    """日志步骤截图高清放大预览灯箱（支持上一张/下一张、放大/缩小/适应窗口与 Esc 关闭）。"""

    def __init__(
        self,
        images: List[Tuple[str, str]],
        start_index: int = 0,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._images = list(images)
        self._idx = max(0, min(len(self._images) - 1, int(start_index)))
        self._zoom: float = 1.0
        self._cur_pm = QPixmap()

        self.setWindowTitle("步骤截图预览")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.resize(980, 680)
        self.setMinimumSize(640, 440)
        self.setStyleSheet(
            """
            QDialog {
                background-color: #111113;
                color: #F4F4F5;
                font-family: 'Microsoft YaHei UI', 'Segoe UI';
                font-size: 13px;
            }
            QLabel#lbCaption {
                color: #F4F4F5;
                font-size: 13px;
                font-weight: 600;
            }
            QPushButton {
                background-color: rgba(255, 255, 255, 0.11);
                color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 17px;
                padding: 0px 15px;
                min-height: 34px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: rgba(255, 255, 255, 0.20); }
            QPushButton:disabled { color: rgba(255, 255, 255, 0.35); }
            QScrollArea { background-color: #0B0B0D; border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 12px; }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._lbl_cap = QLabel("")
        self._lbl_cap.setObjectName("lbCaption")
        bar.addWidget(self._lbl_cap, 1)

        self._btn_prev = QPushButton("上一张")
        self._btn_prev.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_prev.clicked.connect(lambda: self._step(-1))
        self._btn_next = QPushButton("下一张")
        self._btn_next.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_next.clicked.connect(lambda: self._step(1))
        self._btn_zout = QPushButton("缩小")
        self._btn_zout.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zout.clicked.connect(lambda: self._set_zoom(self._zoom / 1.25))
        self._btn_zfit = QPushButton("适应窗口")
        self._btn_zfit.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zfit.clicked.connect(lambda: self._set_zoom(0.0))
        self._btn_zin = QPushButton("放大")
        self._btn_zin.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zin.clicked.connect(lambda: self._set_zoom((self._zoom if self._zoom > 0 else 1.0) * 1.25))
        self._btn_close = QPushButton("关闭")
        self._btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_close.clicked.connect(self.accept)

        for b in (self._btn_prev, self._btn_next, self._btn_zout, self._btn_zfit, self._btn_zin, self._btn_close):
            bar.addWidget(b)
        root.addLayout(bar)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(False)
        self._scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img_lbl = QLabel()
        self._img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._scroll.setWidget(self._img_lbl)
        root.addWidget(self._scroll, 1)

        install_apple_click_transitions(self)
        self._load_current()

    def _step(self, delta: int) -> None:
        if not self._images:
            return
        self._idx = (self._idx + delta) % len(self._images)
        self._zoom = 0.0
        self._load_current()

    def _set_zoom(self, z: float) -> None:
        self._zoom = 0.0 if z <= 0 else max(0.35, min(3.5, z))
        self._render_pixmap()

    def _load_current(self) -> None:
        if not self._images:
            return
        label, fpath = self._images[self._idx]
        self._cur_pm = QPixmap(fpath)
        self._zoom = 0.0
        self._lbl_cap.setText(f"{label}  ({self._idx + 1} / {len(self._images)})  ·  {Path(fpath).name}")
        self._btn_prev.setEnabled(len(self._images) > 1)
        self._btn_next.setEnabled(len(self._images) > 1)
        self._render_pixmap()

    def _render_pixmap(self) -> None:
        if self._cur_pm.isNull():
            self._img_lbl.setText("无法加载图片")
            self._img_lbl.adjustSize()
            return
        if self._zoom <= 0.0:
            vp = self._scroll.viewport().size()
            tw = max(320, vp.width() - 16)
            th = max(220, vp.height() - 16)
            scaled = self._cur_pm.scaled(tw, th, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        else:
            nw = max(80, int(round(self._cur_pm.width() * self._zoom)))
            nh = max(60, int(round(self._cur_pm.height() * self._zoom)))
            scaled = self._cur_pm.scaled(nw, nh, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self._img_lbl.setPixmap(scaled)
        self._img_lbl.resize(scaled.size())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._zoom <= 0.0:
            self._render_pixmap()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Left:
            self._step(-1)
            return
        if event.key() == Qt.Key.Key_Right:
            self._step(1)
            return
        if event.key() == Qt.Key.Key_Escape:
            self.accept()
            return
        super().keyPressEvent(event)


# ── 主桌面客户端控制中心 ────────────────────────────────────────────────────


class ModelSettingsDialog(QDialog):
    """v3.11 完整桌面端控制中心（向后兼容旧类名 ModelSettingsDialog，另提供别名 SkydiveClientWindow）。"""

    config_saved = Signal(object)  # ModelConfig
    appearance_changed = Signal(object)  # ModelConfig（实时同步主题色与界面语言）
    replay_onboarding_requested = Signal()
    _test_done = Signal(bool, str)
    _models_fetched = Signal(int, str, bool, list, list, str)
    _preview_status = Signal(str, str)
    _usage_loaded = Signal(int, object)
    _logs_loaded = Signal(int, list)

    def __init__(
        self,
        current_config: ModelConfig,
        parent: Optional[QWidget] = None,
        *,
        project_root: Optional[str] = None,
        on_preview_voice: Optional[Callable[..., None]] = None,
        on_stop_preview_voice: Optional[Callable[[], None]] = None,
        open_origin_global: Optional[QPoint] = None,
    ) -> None:
        super().__init__(parent)
        default_root = (
            str(Path(sys.executable).resolve().parent)
            if getattr(sys, "frozen", False)
            else str(Path(__file__).resolve().parents[2])
        )
        self._project_root = project_root or default_root
        self._on_preview_voice = on_preview_voice
        self._on_stop_preview_voice = on_stop_preview_voice
        self._open_origin_global: Optional[QPoint] = QPoint(open_origin_global) if open_origin_global is not None else None
        self._local_preview_tts = None
        self._voice_previewing: bool = False
        self._closing_with_anim: bool = False
        self._keep_cached_on_close: bool = False
        self._force_real_close: bool = False
        self._usage_seq: int = 0
        self._logs_seq: int = 0
        self._usage_busy_started: float = 0.0
        self._logs_busy_started: float = 0.0
        self._config = copy.deepcopy(current_config)
        self._config.sync_current_to_profiles()
        self._profiles: Dict[str, Dict[str, str]] = copy.deepcopy(self._config.provider_profiles)
        self._active_provider: str = self._config.provider
        self._editing_provider: str = self._config.provider
        self._shown_once: bool = False
        self._fetch_seq: int = 0
        self._key_visible: bool = False
        self._models_cache: Dict[Tuple[str, str], Tuple[List[str], List[str]]] = {}
        self._usage_range_days: Optional[int] = None
        self._log_filter_kind: str = "all"
        self._log_raw_mode: bool = False
        self._log_entries: List[LogEntrySummary] = []
        self._selected_log: Optional[LogEntrySummary] = None
        self._selected_log_images: List[Tuple[str, str]] = []
        self._provider_cards: Dict[str, QPushButton] = {}
        self._nav_buttons: List[Tuple[str, str, QPushButton]] = []
        self._ui_lang: str = resolve_ui_lang(self._config.ui_language)
        self._palette: ThemePalette = self._build_palette_from_config()

        # 正常独立桌面应用窗口（可自由缩放、最小化、最大化，非窄小调试置顶工具框）
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowMinMaxButtonsHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.resize(1040, 700)
        self.setMinimumSize(860, 580)

        self._test_done.connect(self._on_test_finished)
        self._models_fetched.connect(self._on_models_fetched)
        self._preview_status.connect(self._on_voice_preview_status)
        self._usage_loaded.connect(self._apply_usage_summary)
        self._logs_loaded.connect(self._apply_logs_entries)

        self._build_ui()
        self._load_into_fields()
        self._apply_window_theme()
        self._retranslate_ui()
        # 绝不在 __init__ 同步扫盘 130+ trace 目录！改由后台线程异步预热，确保点击设置 <20ms 秒弹 macOS 动画

    def prewarm_background_data(self) -> None:
        """后台静默预热 Token 消耗账本与日志目录，零阻塞主线程。"""
        self._refresh_usage_page(sync=False)
        self._refresh_logs_page(sync=False)

    def sync_from_config(self, current_config: ModelConfig) -> None:
        """复用常驻预热设置窗前同步最新配置（样式未变时跳过全量 QSS 重算，点设置 <25ms 瞬时弹 macOS 动画！）。"""
        prev_style_key = (
            self._config.ui_language,
            self._config.theme_bg,
            self._config.theme_fg,
            self._config.theme_accent,
            self._config.theme_contrast,
            self._config.ui_font_family,
            int(self._config.ui_font_size),
        )
        new_style_key = (
            current_config.ui_language,
            current_config.theme_bg,
            current_config.theme_fg,
            current_config.theme_accent,
            current_config.theme_contrast,
            current_config.ui_font_family,
            int(current_config.ui_font_size),
        )
        self._config = copy.deepcopy(current_config)
        self._config.sync_current_to_profiles()
        self._profiles = copy.deepcopy(self._config.provider_profiles)
        old_shown = self._shown_once
        self._shown_once = False
        self._load_into_fields()
        if new_style_key != prev_style_key:
            self._ui_lang = resolve_ui_lang(self._config.ui_language)
            self._palette = self._build_palette_from_config()
            self._apply_window_theme()
            self._retranslate_ui()
        self._shown_once = old_shown

    def _build_palette_from_config(self) -> ThemePalette:
        return build_theme_palette(
            theme_bg=self._config.theme_bg,
            theme_fg=self._config.theme_fg,
            theme_accent=self._config.theme_accent,
            theme_contrast=self._config.theme_contrast,
            ui_font_family=self._config.ui_font_family,
            ui_font_size=self._config.ui_font_size,
        )

    # ── 整体两栏客户端骨架 ──────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 左侧导航栏
        self._sidebar = QFrame(self)
        self._sidebar.setObjectName("clientSidebar")
        self._sidebar.setFixedWidth(218)
        sb_lay = QVBoxLayout(self._sidebar)
        sb_lay.setContentsMargins(10, 18, 10, 16)
        sb_lay.setSpacing(4)

        # 品牌头（单色墨雾徽标 + Skydive + 版本角标）
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 2, 6, 14)
        brand.setSpacing(9)
        logo_lbl = QLabel()
        try:
            orb_img, _ = InkMistOrbEngine(resolution=48).step(0.033, "idle", 0.0)
            pm = QPixmap.fromImage(orb_img).scaled(
                24, 24, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
            logo_lbl.setPixmap(pm)
        except Exception:
            logo_lbl.setPixmap(get_pixmap("cpu", color=self._palette.fg, size=20))
        self._lbl_brand = QLabel("Skydive")
        self._lbl_brand.setObjectName("brandTitle")
        self._lbl_ver = QLabel("v3.17")
        self._lbl_ver.setObjectName("brandVer")
        brand.addWidget(logo_lbl)
        brand.addWidget(self._lbl_brand)
        brand.addWidget(self._lbl_ver)
        brand.addStretch(1)
        sb_lay.addLayout(brand)

        self._nav_rail = LiquidGlassNavRail(self._sidebar)
        nav_specs = [
            ("nav_general", "palette"),
            ("nav_voice", "mic"),
            ("nav_api", "key"),
            ("nav_usage", "bar_chart_2"),
            ("nav_logs", "file_text"),
        ]
        for idx, (tkey, ico) in enumerate(nav_specs):
            btn = self._nav_rail.add_nav_button(ico, self.switch_page)
            self._nav_buttons.append((tkey, ico, btn))
        sb_lay.addWidget(self._nav_rail)

        sb_lay.addStretch(1)

        # 侧边栏底部：当前激活模型速览胶囊
        self._sb_footer = QFrame(self._sidebar)
        self._sb_footer.setObjectName("sbFooter")
        sf_lay = QVBoxLayout(self._sb_footer)
        sf_lay.setContentsMargins(11, 9, 11, 9)
        sf_lay.setSpacing(2)
        self._lbl_sb_active_k = QLabel("Active")
        self._lbl_sb_active_k.setObjectName("rowSub")
        self._lbl_sb_active_v = QLabel("")
        self._lbl_sb_active_v.setObjectName("rowTitle")
        self._lbl_sb_active_v.setWordWrap(True)
        sf_lay.addWidget(self._lbl_sb_active_k)
        sf_lay.addWidget(self._lbl_sb_active_v)
        sb_lay.addWidget(self._sb_footer)

        root.addWidget(self._sidebar)

        # 右侧主内容区
        self._stack = QStackedWidget(self)
        self._stack.setObjectName("clientContentStack")
        self._stack.addWidget(self._build_page_general())
        self._stack.addWidget(self._build_page_voice())
        self._stack.addWidget(self._build_page_api())
        self._stack.addWidget(self._build_page_usage())
        self._stack.addWidget(self._build_page_logs())
        root.addWidget(self._stack, 1)

        self.switch_page(0)
        install_apple_click_transitions(self)

    def switch_page(self, index: int) -> None:
        self._stack.setCurrentIndex(index)
        self._nav_rail.set_active_index(index, animate=self._shown_once)
        if index == 3:
            self._refresh_usage_page()
        elif index == 4:
            self._refresh_logs_page()
        elif index == 2 and self._shown_once:
            self._fetch_models_async(force=False)

    @staticmethod
    def _wrap_scroll(inner: QWidget) -> QScrollArea:
        sc = QScrollArea()
        sc.setObjectName("pageScroll")
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.Shape.NoFrame)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sc.setWidget(inner)
        return sc

    # ── Page 0：通用与外观（图 1 同款分组卡片 · 纯自定义颜色无模板） ──────────

    def _build_page_general(self) -> QWidget:
        inner = QWidget()
        inner.setObjectName("pageInner")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 28)
        lay.setSpacing(10)

        self._sec_app_lbl = QLabel("")
        self._sec_app_lbl.setObjectName("sectionTitle")
        lay.addWidget(self._sec_app_lbl)

        card_app = _SettingsGroupCard()

        # 1. 界面语言
        self._combo_ui_lang = QComboBox()
        self._combo_ui_lang.setObjectName("pillCombo")
        self._combo_ui_lang.setMinimumWidth(168)
        self._combo_ui_lang.addItem("系统默认设置", "system")
        self._combo_ui_lang.addItem("简体中文", "zh")
        self._combo_ui_lang.addItem("English", "en")
        self._combo_ui_lang.currentIndexChanged.connect(self._on_appearance_control_changed)
        r_lang, self._t_ui_lang, self._s_ui_lang = _make_setting_row("", "", self._combo_ui_lang, has_subtitle=True)
        card_app.add_row(r_lang)

        # 2. 外观基调（系统 / 浅色 / 深色三图标分段胶囊）
        self._seg_mode = _PillSegmentControl(
            [("system", "", "monitor"), ("light", "", "sun"), ("dark", "", "moon")],
            initial="light",
        )
        self._seg_mode.value_changed.connect(self._on_theme_mode_changed)
        r_mode, self._t_mode, self._s_mode = _make_setting_row("", "", self._seg_mode, has_subtitle=True)
        card_app.add_row(r_mode)

        # 3. 对比度（默认 / 增强）
        self._seg_contrast = _PillSegmentControl(
            [("normal", "默认", None), ("high", "增强", None)],
            initial="normal",
        )
        self._seg_contrast.value_changed.connect(lambda _v: self._on_appearance_control_changed())
        r_con, self._t_contrast, self._s_contrast = _make_setting_row("", "", self._seg_contrast, has_subtitle=True)
        card_app.add_row(r_con)

        # 4. 字体
        self._combo_font = QComboBox()
        self._combo_font.setObjectName("pillCombo")
        self._combo_font.setMinimumWidth(168)
        for fam, disp in UI_FONT_CHOICES:
            self._combo_font.addItem(disp, fam)
        self._combo_font.currentIndexChanged.connect(self._on_appearance_control_changed)
        r_font, self._t_font, self._s_font = _make_setting_row("", "", self._combo_font, has_subtitle=True)
        card_app.add_row(r_font)

        # 5. 字体大小
        self._combo_font_sz = QComboBox()
        self._combo_font_sz.setObjectName("pillCombo")
        self._combo_font_sz.setMinimumWidth(112)
        for sz in UI_FONT_SIZE_CHOICES:
            self._combo_font_sz.addItem(f"{sz}px", sz)
        self._combo_font_sz.currentIndexChanged.connect(self._on_appearance_control_changed)
        r_fsz, self._t_font_sz, self._s_font_sz = _make_setting_row("", "", self._combo_font_sz, has_subtitle=True)
        card_app.add_row(r_fsz)

        lay.addWidget(card_app)
        lay.addSpacing(12)

        # Section 2：自定义主题颜色（纯自由拾色，严格无预设模板！）
        self._sec_col_lbl = QLabel("")
        self._sec_col_lbl.setObjectName("sectionTitle")
        lay.addWidget(self._sec_col_lbl)

        card_col = _SettingsGroupCard()

        self._pick_bg = _ColorPickerPill(self._config.theme_bg)
        self._pick_bg.color_changed.connect(lambda _h: self._on_custom_color_changed())
        r_bg, self._t_c_bg, self._s_c_bg = _make_setting_row("", "", self._pick_bg, has_subtitle=True)
        card_col.add_row(r_bg)

        self._pick_fg = _ColorPickerPill(self._config.theme_fg)
        self._pick_fg.color_changed.connect(lambda _h: self._on_custom_color_changed())
        r_fg, self._t_c_fg, self._s_c_fg = _make_setting_row("", "", self._pick_fg, has_subtitle=True)
        card_col.add_row(r_fg)

        self._pick_accent = _ColorPickerPill(self._config.theme_accent)
        self._pick_accent.color_changed.connect(lambda _h: self._on_custom_color_changed())
        r_acc, self._t_c_acc, self._s_c_acc = _make_setting_row("", "", self._pick_accent, has_subtitle=True)
        card_col.add_row(r_acc)

        # 底部极简恢复单色链接行（非模板，仅一键复位默认单色）
        reset_row = QWidget()
        rr_lay = QHBoxLayout(reset_row)
        rr_lay.setContentsMargins(18, 9, 18, 9)
        self._btn_reset_colors = QPushButton("")
        self._btn_reset_colors.setObjectName("linkBtn")
        self._btn_reset_colors.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_reset_colors.clicked.connect(self._on_reset_default_colors)
        rr_lay.addWidget(self._btn_reset_colors)
        rr_lay.addStretch(1)
        card_col.add_row(reset_row)

        lay.addWidget(card_col)
        lay.addSpacing(12)

        # 新手引导重播卡片（方便随时再次查看 3 屏新手教学）
        card_tour = _SettingsGroupCard()
        self._btn_replay_tour = AnimatedIconButton("", "play", icon_size=12)
        self._btn_replay_tour.setObjectName("pillBtn")
        self._btn_replay_tour.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_replay_tour.setFixedHeight(36)
        self._btn_replay_tour.clicked.connect(self.replay_onboarding_requested.emit)
        r_tour, self._t_tour, self._s_tour = _make_setting_row("", "", self._btn_replay_tour, has_subtitle=True)
        card_tour.add_row(r_tour)
        lay.addWidget(card_tour)

        lay.addStretch(1)
        return self._wrap_scroll(inner)

    # ── Page 1：语音与音色 ───────────────────────────────────────────────────

    def _build_page_voice(self) -> QWidget:
        inner = QWidget()
        inner.setObjectName("pageInner")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 28)
        lay.setSpacing(10)

        self._sec_voice_in = QLabel("")
        self._sec_voice_in.setObjectName("sectionTitle")
        lay.addWidget(self._sec_voice_in)

        card_in = _SettingsGroupCard()

        self._combo_voice_engine = QComboBox()
        self._combo_voice_engine.setObjectName("pillCombo")
        self._combo_voice_engine.setMinimumWidth(290)
        for vkey, vlabel in VOICE_ENGINE_PRESETS.items():
            self._combo_voice_engine.addItem(vlabel, vkey)
        self._combo_voice_engine.currentIndexChanged.connect(self._on_voice_control_changed)
        r_ve, self._t_v_eng, self._s_v_eng = _make_setting_row("", "", self._combo_voice_engine, has_subtitle=True)
        card_in.add_row(r_ve)

        self._combo_voice_lang = QComboBox()
        self._combo_voice_lang.setObjectName("pillCombo")
        self._combo_voice_lang.setMinimumWidth(250)
        for lkey, llabel in VOICE_LANGUAGE_PRESETS.items():
            self._combo_voice_lang.addItem(llabel, lkey)
        self._combo_voice_lang.currentIndexChanged.connect(self._on_voice_control_changed)
        r_vl, self._t_v_lang, self._s_v_lang = _make_setting_row("", "", self._combo_voice_lang, has_subtitle=True)
        card_in.add_row(r_vl)

        self._combo_live_model = QComboBox()
        self._combo_live_model.setObjectName("pillCombo")
        self._combo_live_model.setEditable(True)
        self._combo_live_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._combo_live_model.setMinimumWidth(270)
        if self._combo_live_model.lineEdit() is not None:
            self._combo_live_model.lineEdit().editingFinished.connect(self._on_voice_control_changed)
        self._combo_live_model.currentIndexChanged.connect(self._on_voice_control_changed)
        r_lm, self._t_v_live, self._s_v_live = _make_setting_row("", "", self._combo_live_model, has_subtitle=True)
        card_in.add_row(r_lm)

        lay.addWidget(card_in)
        lay.addSpacing(12)

        self._sec_voice_tts = QLabel("")
        self._sec_voice_tts.setObjectName("sectionTitle")
        lay.addWidget(self._sec_voice_tts)

        card_tts = _SettingsGroupCard()

        self._sw_speaker = _PillSwitch(self._config.voice_speaker_enabled)
        self._sw_speaker.clicked.connect(self._on_voice_control_changed)
        r_sp, self._t_v_spk, self._s_v_spk = _make_setting_row("", "", self._sw_speaker, has_subtitle=True)
        card_tts.add_row(r_sp)

        voice_ctl = QWidget()
        vc_lay = QHBoxLayout(voice_ctl)
        vc_lay.setContentsMargins(0, 0, 0, 0)
        vc_lay.setSpacing(8)
        self._combo_tts_voice = QComboBox()
        self._combo_tts_voice.setObjectName("pillCombo")
        self._combo_tts_voice.setMinimumWidth(240)
        for tkey, tlabel in TTS_VOICE_PRESETS.items():
            self._combo_tts_voice.addItem(tlabel, tkey)
        self._combo_tts_voice.currentIndexChanged.connect(self._on_voice_control_changed)
        self._btn_preview_voice = AnimatedIconButton("", "play", icon_size=12)
        self._btn_preview_voice.setObjectName("pillBtn")
        self._btn_preview_voice.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_preview_voice.setFixedHeight(36)
        self._btn_preview_voice.setMinimumWidth(112)
        self._btn_preview_voice.clicked.connect(self._on_preview_voice_clicked)
        vc_lay.addWidget(self._combo_tts_voice)
        vc_lay.addWidget(self._btn_preview_voice)
        r_tv, self._t_v_tts, self._s_v_tts = _make_setting_row("", "", voice_ctl, has_subtitle=True)
        card_tts.add_row(r_tv)

        self._combo_tts_rate = QComboBox()
        self._combo_tts_rate.setObjectName("pillCombo")
        self._combo_tts_rate.setMinimumWidth(180)
        for rkey, rlabel in TTS_RATE_PRESETS.items():
            self._combo_tts_rate.addItem(rlabel, rkey)
        self._combo_tts_rate.currentIndexChanged.connect(self._on_voice_control_changed)
        r_tr, self._t_v_rate, self._s_v_rate = _make_setting_row("", "", self._combo_tts_rate, has_subtitle=True)
        card_tts.add_row(r_tr)

        lay.addWidget(card_tts)
        self._lbl_voice_preview_status = QLabel("")
        self._lbl_voice_preview_status.setObjectName("statusBanner")
        self._lbl_voice_preview_status.setWordWrap(True)
        self._lbl_voice_preview_status.hide()
        lay.addWidget(self._lbl_voice_preview_status)
        lay.addStretch(1)
        return self._wrap_scroll(inner)

    # ── Page 2：API 与模型管理 ──────────────────────────────────────────────

    def _build_page_api(self) -> QWidget:
        inner = QWidget()
        inner.setObjectName("pageInner")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 28)
        lay.setSpacing(10)

        self._sec_api_prov = QLabel("")
        self._sec_api_prov.setObjectName("sectionTitle")
        lay.addWidget(self._sec_api_prov)

        # 8 家服务商状态卡片 4×2 对称网格（内置 2D iOS 26 液态玻璃选中滑块）
        self._provider_grid_box = LiquidGlassGridContainer(radius=12.0)
        pgrid = QGridLayout(self._provider_grid_box)
        pgrid.setContentsMargins(0, 0, 0, 0)
        pgrid.setSpacing(8)
        for idx, prov_key in enumerate(PROVIDER_PRESETS.keys()):
            btn = QPushButton("", self._provider_grid_box)
            btn.setObjectName("providerTile")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(62)
            btn.clicked.connect(lambda _c=False, pk=prov_key: self._select_provider_tile(pk))
            pgrid.addWidget(btn, idx // 4, idx % 4)
            self._provider_grid_box.register_slot_widget(btn)
            self._provider_cards[prov_key] = btn
        lay.addWidget(self._provider_grid_box)
        lay.addSpacing(8)

        # 兼容旧测试与快捷切换的隐藏/同步服务商下拉（也展示在详情卡第一行）
        self._sec_api_det = QLabel("")
        self._sec_api_det.setObjectName("sectionTitle")
        lay.addWidget(self._sec_api_det)

        card_api = _SettingsGroupCard()

        # 服务商选择行
        prov_ctl = QWidget()
        pc_lay = QHBoxLayout(prov_ctl)
        pc_lay.setContentsMargins(0, 0, 0, 0)
        pc_lay.setSpacing(8)
        self._combo = QComboBox()
        self._combo.setObjectName("pillCombo")
        self._combo.setMinimumWidth(260)
        for key, meta in PROVIDER_PRESETS.items():
            self._combo.addItem(str(meta["label"]), key)
        self._combo.currentIndexChanged.connect(self._on_provider_changed)
        pc_lay.addWidget(self._combo, 1)
        r_pr, self._t_a_prov, _ = _make_setting_row("", "", prov_ctl, control_stretch=1)
        card_api.add_row(r_pr)

        # API 地址
        self._ed_url = QLineEdit()
        self._ed_url.setObjectName("pillInput")
        self._ed_url.editingFinished.connect(self._on_endpoint_or_key_edited)
        r_url, self._t_a_url, _ = _make_setting_row("", "", self._ed_url, control_stretch=1)
        card_api.add_row(r_url)

        # 模型名称 + 拉取 + 最好/性价比
        mod_wrap = QWidget()
        mw_lay = QVBoxLayout(mod_wrap)
        mw_lay.setContentsMargins(0, 0, 0, 0)
        mw_lay.setSpacing(6)
        m_top = QHBoxLayout()
        m_top.setContentsMargins(0, 0, 0, 0)
        m_top.setSpacing(6)
        self._combo_model = QComboBox()
        self._combo_model.setObjectName("pillCombo")
        self._combo_model.setEditable(True)
        self._combo_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._combo_model.setMaxVisibleItems(16)
        self._btn_fetch_models = AnimatedIconButton("", "refresh_cw", icon_size=13)
        self._btn_fetch_models.setObjectName("pillBtn")
        self._btn_fetch_models.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_fetch_models.setFixedHeight(36)
        self._btn_fetch_models.clicked.connect(lambda: self._fetch_models_async(force=True))
        m_top.addWidget(self._combo_model, 1)
        m_top.addWidget(self._btn_fetch_models)
        mw_lay.addLayout(m_top)

        rec_row = QHBoxLayout()
        rec_row.setContentsMargins(0, 0, 0, 0)
        rec_row.setSpacing(6)
        self._btn_pick_best = AnimatedIconButton("", "sparkles", icon_size=12)
        self._btn_pick_best.setObjectName("chipBtn")
        self._btn_pick_best.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pick_best.clicked.connect(self._on_pick_best_model)
        self._btn_pick_value = AnimatedIconButton("", "zap", icon_size=12)
        self._btn_pick_value.setObjectName("chipBtn")
        self._btn_pick_value.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_pick_value.clicked.connect(self._on_pick_value_model)
        self._lbl_prov_profile = QLabel("")
        self._lbl_prov_profile.setObjectName("rowSub")
        rec_row.addWidget(self._btn_pick_best)
        rec_row.addWidget(self._btn_pick_value)
        rec_row.addWidget(self._lbl_prov_profile, 1)
        mw_lay.addLayout(rec_row)

        self._hint = QLabel("")
        self._hint.setObjectName("rowSub")
        self._hint.setWordWrap(True)
        mw_lay.addWidget(self._hint)
        r_mod, self._t_a_mod, _ = _make_setting_row("", "", mod_wrap, control_stretch=1)
        card_api.add_row(r_mod)

        # API Key + 显示/隐藏 + 清空
        key_wrap = QWidget()
        kw_lay = QHBoxLayout(key_wrap)
        kw_lay.setContentsMargins(0, 0, 0, 0)
        kw_lay.setSpacing(6)
        self._ed_key = QLineEdit()
        self._ed_key.setObjectName("pillInput")
        self._ed_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._ed_key.setPlaceholderText("粘贴该服务商专属 API Key（失焦自动拉取模型列表）")
        self._ed_key.editingFinished.connect(self._on_endpoint_or_key_edited)
        self._btn_eye = AnimatedIconButton("", "eye", icon_size=14)
        self._btn_eye.setObjectName("iconBtn")
        self._btn_eye.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_eye.setFixedSize(36, 36)
        self._btn_eye.clicked.connect(self._toggle_key_visibility)
        self._btn_clear_key = AnimatedIconButton("", "x", icon_size=14)
        self._btn_clear_key.setObjectName("iconBtn")
        self._btn_clear_key.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_key.setFixedSize(36, 36)
        self._btn_clear_key.clicked.connect(self._ed_key.clear)
        kw_lay.addWidget(self._ed_key, 1)
        kw_lay.addWidget(self._btn_eye)
        kw_lay.addWidget(self._btn_clear_key)
        r_key, self._t_a_key, _ = _make_setting_row("", "", key_wrap, control_stretch=1)
        card_api.add_row(r_key)

        # 代理地址
        self._ed_proxy = QLineEdit()
        self._ed_proxy.setObjectName("pillInput")
        self._ed_proxy.setPlaceholderText("http://127.0.0.1:7890 或 socks5://127.0.0.1:2801（直连留空）")
        self._ed_proxy.editingFinished.connect(self._on_endpoint_or_key_edited)
        r_px, self._t_a_proxy, _ = _make_setting_row("", "", self._ed_proxy, control_stretch=1)
        card_api.add_row(r_px)

        lay.addWidget(card_api)
        lay.addSpacing(10)

        # 安全与执行策略卡片
        self._sec_api_guard = QLabel("")
        self._sec_api_guard.setObjectName("sectionTitle")
        lay.addWidget(self._sec_api_guard)

        card_guard = _SettingsGroupCard()
        self._chk_low_think = _PillSwitch(self._config.low_thinking)
        r_lt, self._t_g_lt, self._s_g_lt = _make_setting_row("", "", self._chk_low_think, has_subtitle=True)
        card_guard.add_row(r_lt)

        self._chk_high_risk = _PillSwitch(self._config.enable_high_risk_confirm)
        r_hr, self._t_g_hr, self._s_g_hr = _make_setting_row("", "", self._chk_high_risk, has_subtitle=True)
        card_guard.add_row(r_hr)

        self._chk_sensitive = _PillSwitch(self._config.enable_sensitive_guard)
        r_sn, self._t_g_sn, self._s_g_sn = _make_setting_row("", "", self._chk_sensitive, has_subtitle=True)
        card_guard.add_row(r_sn)
        lay.addWidget(card_guard)

        # 状态提示条与操作按钮
        self._lbl_status = QLabel("提示：切换服务商或填好 Key 后将自动拉取该接口全部可用模型。")
        self._lbl_status.setObjectName("statusBanner")
        self._lbl_status.setWordWrap(True)
        lay.addWidget(self._lbl_status)

        act_bar = QHBoxLayout()
        act_bar.setSpacing(8)
        self._btn_test = AnimatedIconButton("", "plug", icon_size=13)
        self._btn_test.setObjectName("pillBtn")
        self._btn_test.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_test.setFixedHeight(36)
        self._btn_test.clicked.connect(self._on_test_clicked)

        self._btn_save = AnimatedIconButton("", "check", icon_size=13)
        self._btn_save.setObjectName("primaryBtn")
        self._btn_save.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_save.setFixedHeight(38)
        self._btn_save.clicked.connect(self._on_save_clicked)

        act_bar.addWidget(self._btn_test)
        act_bar.addStretch(1)
        act_bar.addWidget(self._btn_save)
        lay.addLayout(act_bar)
        lay.addStretch(1)
        return self._wrap_scroll(inner)

    # ── Page 3：Token 消耗统计 ──────────────────────────────────────────────

    def _build_page_usage(self) -> QWidget:
        inner = QWidget()
        inner.setObjectName("pageInner")
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 28)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self._sec_usage_ov = QLabel("")
        self._sec_usage_ov.setObjectName("sectionTitle")
        hdr.addWidget(self._sec_usage_ov)
        hdr.addStretch(1)

        self._seg_usage_rng = _PillSegmentControl(
            [("all", "全部", None), ("1", "今日", None), ("7", "近 7 天", None), ("30", "近 30 天", None)],
            initial="all",
        )
        self._seg_usage_rng.value_changed.connect(self._on_usage_range_changed)
        hdr.addWidget(self._seg_usage_rng)

        self._btn_usage_refresh = AnimatedIconButton("", "refresh_cw", icon_size=12)
        self._btn_usage_refresh.setObjectName("pillBtn")
        self._btn_usage_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_usage_refresh.setFixedHeight(36)
        self._btn_usage_refresh.clicked.connect(self._on_usage_refresh_clicked)
        hdr.addWidget(self._btn_usage_refresh)

        self._btn_usage_export = AnimatedIconButton("", "download", icon_size=12)
        self._btn_usage_export.setObjectName("pillBtn")
        self._btn_usage_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_usage_export.setFixedHeight(36)
        self._btn_usage_export.clicked.connect(self._on_export_usage_csv)
        hdr.addWidget(self._btn_usage_export)

        self._btn_usage_clear = AnimatedIconButton("", "trash_2", icon_size=13)
        self._btn_usage_clear.setObjectName("pillBtn")
        self._btn_usage_clear.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_usage_clear.setFixedHeight(36)
        self._btn_usage_clear.clicked.connect(self._on_clear_usage_clicked)
        hdr.addWidget(self._btn_usage_clear)
        lay.addLayout(hdr)

        # 4 张顶栏 KPI 卡片
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)
        self._kpi_vals: Dict[str, QLabel] = {}
        self._kpi_titles: Dict[str, QLabel] = {}
        for k in ("total", "input", "output", "calls"):
            box = QFrame()
            box.setObjectName("kpiCard")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(16, 13, 16, 13)
            bl.setSpacing(4)
            lt = QLabel("")
            lt.setObjectName("rowSub")
            lv = QLabel("0")
            lv.setObjectName("kpiValue")
            bl.addWidget(lt)
            bl.addWidget(lv)
            kpi_row.addWidget(box, 1)
            self._kpi_titles[k] = lt
            self._kpi_vals[k] = lv
        lay.addLayout(kpi_row)

        self._sec_usage_prov = QLabel("")
        self._sec_usage_prov.setObjectName("sectionTitle")
        lay.addWidget(self._sec_usage_prov)

        self._usage_prov_container = QVBoxLayout()
        self._usage_prov_container.setSpacing(10)
        lay.addLayout(self._usage_prov_container)
        lay.addStretch(1)
        return self._wrap_scroll(inner)

    # ── Page 4：日志查看与管理 ──────────────────────────────────────────────

    def _build_page_logs(self) -> QWidget:
        page = QWidget()
        page.setObjectName("pageInner")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)

        # 顶栏工具条
        top = QHBoxLayout()
        top.setSpacing(8)
        self._sec_logs = QLabel("")
        self._sec_logs.setObjectName("sectionTitle")
        top.addWidget(self._sec_logs)
        top.addStretch(1)

        self._seg_log_filter = _PillSegmentControl(
            [("all", "全部", None), ("task", "任务日志", None), ("voice", "语音日志", None), ("error", "启动错误", None)],
            initial="all",
        )
        self._seg_log_filter.value_changed.connect(self._on_log_filter_changed)
        top.addWidget(self._seg_log_filter)
        lay.addLayout(top)

        bar2 = QHBoxLayout()
        bar2.setSpacing(8)
        self._ed_log_search = QLineEdit()
        self._ed_log_search.setObjectName("pillInput")
        self._ed_log_search.textChanged.connect(self._populate_log_list)
        bar2.addWidget(self._ed_log_search, 1)

        self._btn_log_refresh = AnimatedIconButton("", "refresh_cw", icon_size=12)
        self._btn_log_refresh.setObjectName("pillBtn")
        self._btn_log_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_log_refresh.setFixedHeight(36)
        self._btn_log_refresh.clicked.connect(self._on_log_refresh_clicked)
        bar2.addWidget(self._btn_log_refresh)

        self._btn_log_open_root = AnimatedIconButton("", "folder_open", icon_size=12)
        self._btn_log_open_root.setObjectName("pillBtn")
        self._btn_log_open_root.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_log_open_root.setFixedHeight(36)
        self._btn_log_open_root.clicked.connect(self._on_open_trace_dir)
        bar2.addWidget(self._btn_log_open_root)

        self._btn_log_clean = AnimatedIconButton("", "trash_2", icon_size=13)
        self._btn_log_clean.setObjectName("pillBtn")
        self._btn_log_clean.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_log_clean.setFixedHeight(36)
        self._btn_log_clean.clicked.connect(self._on_cleanup_old_logs)
        bar2.addWidget(self._btn_log_clean)
        lay.addLayout(bar2)

        # 左右分栏：左列表 + 右详情
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setHandleWidth(8)

        self._log_list = QListWidget()
        self._log_list.setObjectName("logList")
        self._log_list.setMinimumWidth(260)
        self._log_list.currentRowChanged.connect(self._on_log_row_selected)
        split.addWidget(self._log_list)

        detail_card = QFrame()
        detail_card.setObjectName("settingsGroupCard")
        dl = QVBoxLayout(detail_card)
        dl.setContentsMargins(14, 12, 14, 12)
        dl.setSpacing(8)

        dhdr = QHBoxLayout()
        dhdr.setSpacing(6)
        self._lbl_log_title = QLabel("请选择左侧日志条目")
        self._lbl_log_title.setObjectName("rowTitle")
        self._lbl_log_title.setWordWrap(True)
        dhdr.addWidget(self._lbl_log_title, 1)
        dl.addLayout(dhdr)

        dacts = QHBoxLayout()
        dacts.setSpacing(6)
        self._seg_log_view = _PillSegmentControl(
            [("readable", "结构化视图", None), ("raw", "原始日志", None)],
            initial="readable",
        )
        self._seg_log_view.value_changed.connect(self._on_log_view_mode_changed)
        dacts.addWidget(self._seg_log_view)
        dacts.addStretch(1)

        self._btn_log_report = AnimatedIconButton("", "external_link", icon_size=12)
        self._btn_log_report.setObjectName("chipBtn")
        self._btn_log_report.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_log_report.clicked.connect(self._on_open_selected_report)
        dacts.addWidget(self._btn_log_report)

        self._btn_log_export = AnimatedIconButton("", "download", icon_size=12)
        self._btn_log_export.setObjectName("chipBtn")
        self._btn_log_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_log_export.clicked.connect(self._on_export_selected_log)
        dacts.addWidget(self._btn_log_export)

        self._btn_log_delete = AnimatedIconButton("", "trash_2", icon_size=13)
        self._btn_log_delete.setObjectName("chipBtn")
        self._btn_log_delete.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_log_delete.clicked.connect(self._on_delete_selected_log)
        dacts.addWidget(self._btn_log_delete)
        dl.addLayout(dacts)

        # 详情双视图栈：0 = 可视化流程图视图（内嵌每步可点击截图），1 = 原始 JSONL 日志文本
        self._log_detail_stack = QStackedWidget()
        self._log_flowchart_view = _LogFlowchartView()
        self._log_flowchart_view.image_clicked.connect(self._open_lightbox)
        self._log_detail_stack.addWidget(self._log_flowchart_view)

        self._txt_log_detail = QPlainTextEdit()
        self._txt_log_detail.setObjectName("logDetail")
        self._txt_log_detail.setReadOnly(True)
        self._log_detail_stack.addWidget(self._txt_log_detail)
        dl.addWidget(self._log_detail_stack, 1)

        split.addWidget(detail_card)
        split.setSizes([285, 515])
        lay.addWidget(split, 1)
        return page

    # ── 主题应用与中英双语切换 ───────────────────────────────────────────────

    def _apply_window_theme(self) -> None:
        pal = self._palette
        chev_url = get_qss_icon_url("chevron_down", color=pal.text_muted, size=13, stroke_width=1.9)
        ff = pal.font_family
        fs = pal.font_size

        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: {pal.bg};
                color: {pal.fg};
                font-family: '{ff}', 'Microsoft YaHei UI', 'Segoe UI';
                font-size: {fs}px;
            }}
            QFrame#clientSidebar {{
                background-color: {pal.sidebar_bg};
                border-right: 1px solid {pal.row_divider};
            }}
            QLabel#brandTitle {{
                color: {pal.fg};
                font-size: {fs + 2}px;
                font-weight: 700;
            }}
            QLabel#brandVer {{
                color: {pal.text_muted};
                background-color: {pal.control_bg};
                border: 1px solid {pal.row_divider};
                border-radius: 7px;
                padding: 1px 6px;
                font-size: {max(10, fs - 2)}px;
                font-weight: 600;
            }}
            QFrame#sbFooter {{
                background-color: {pal.card_bg};
                border: 1px solid {pal.border};
                border-radius: 12px;
            }}
            QPushButton#navBtn {{
                background-color: transparent;
                color: {pal.text_secondary};
                border: 1px solid transparent;
                border-radius: 11px;
                padding: 0px 12px;
                text-align: left;
                font-size: {fs}px;
                font-weight: 500;
            }}
            QPushButton#navBtn:!checked:hover {{
                background-color: {pal.control_hover};
                color: {pal.fg};
            }}
            QPushButton#navBtn:checked {{
                background-color: transparent;
                color: {pal.fg};
                border: 1px solid transparent;
                font-weight: 600;
            }}
            QScrollArea#pageScroll, QWidget#pageInner, QStackedWidget#clientContentStack {{
                background-color: {pal.bg};
            }}
            QLabel#sectionTitle {{
                color: {pal.fg};
                font-size: {fs + 1}px;
                font-weight: 700;
                padding: 4px 2px 2px 2px;
            }}
            QFrame#settingsGroupCard, QFrame#kpiCard {{
                background-color: {pal.card_bg};
                border: 1px solid {pal.border};
                border-radius: 14px;
            }}
            QFrame#cardDivider {{
                background-color: {pal.row_divider};
                border: none;
            }}
            QLabel#rowTitle {{
                color: {pal.fg};
                font-size: {fs}px;
                font-weight: 600;
                background: transparent;
            }}
            QLabel#rowSub {{
                color: {pal.text_muted};
                font-size: {max(11, fs - 1)}px;
                background: transparent;
            }}
            QLabel#kpiValue {{
                color: {pal.fg};
                font-size: {fs + 9}px;
                font-weight: 700;
                background: transparent;
            }}
            QComboBox#pillCombo, QLineEdit#pillInput {{
                background-color: {pal.control_bg};
                color: {pal.fg};
                border: 1px solid {pal.border};
                border-radius: 17px;
                padding: 5px 14px;
                min-height: 24px;
                font-size: {fs}px;
                selection-background-color: {pal.accent};
                selection-color: {pal.accent_fg};
            }}
            QComboBox#pillCombo {{
                padding-right: 32px;
            }}
            QComboBox#pillCombo:focus, QLineEdit#pillInput:focus {{
                background-color: {pal.card_bg};
                border: 1.4px solid {pal.accent};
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
                background-color: {pal.card_bg};
                color: {pal.fg};
                selection-background-color: {pal.control_hover};
                selection-color: {pal.fg};
                border: 1px solid {pal.border_strong};
                outline: 0;
            }}
            QPushButton#pillBtn {{
                background-color: {pal.control_bg};
                color: {pal.fg};
                border: 1px solid {pal.border};
                border-radius: 18px;
                padding: 0px 16px;
                min-height: 36px;
                font-size: {fs}px;
                font-weight: 600;
            }}
            QPushButton#pillBtn:hover {{
                background-color: {pal.control_hover};
                border-color: {pal.border_strong};
            }}
            QPushButton#pillBtn:disabled, QPushButton#pillBtn[busy="true"] {{
                background-color: {pal.row_divider};
                color: {pal.text_muted};
                border-color: {pal.row_divider};
            }}
            QPushButton#chipBtn {{
                background-color: {pal.control_bg};
                color: {pal.fg};
                border: 1px solid {pal.border};
                border-radius: 15px;
                padding: 0px 13px;
                min-height: 30px;
                font-size: {max(11, fs - 1)}px;
                font-weight: 600;
            }}
            QPushButton#chipBtn:hover {{
                background-color: {pal.accent};
                color: {pal.accent_fg};
                border-color: {pal.accent};
            }}
            QPushButton#chipBtn:disabled, QPushButton#chipBtn[busy="true"] {{
                background-color: {pal.row_divider};
                color: {pal.text_muted};
                border-color: {pal.row_divider};
            }}
            QPushButton#iconBtn {{
                background-color: {pal.control_bg};
                border: 1px solid {pal.border};
                border-radius: 11px;
                min-width: 36px;
                min-height: 36px;
                padding: 0px;
            }}
            QPushButton#iconBtn:hover {{
                background-color: {pal.control_hover};
            }}
            QPushButton#primaryBtn {{
                background-color: {pal.accent};
                color: {pal.accent_fg};
                border: 1px solid {pal.accent};
                border-radius: 19px;
                padding: 0px 22px;
                min-height: 38px;
                font-size: {fs}px;
                font-weight: 600;
            }}
            QPushButton#primaryBtn:hover {{
                background-color: {pal.accent_hover};
                border-color: {pal.accent_hover};
            }}
            QPushButton#primaryBtn:disabled, QPushButton#primaryBtn[busy="true"] {{
                background-color: {pal.control_hover};
                color: {pal.text_muted};
                border-color: {pal.border};
            }}
            QScrollArea#thumbScroll, QWidget#thumbHost, QScrollArea#flowScroll, QWidget#flowHost {{
                background: {pal.bg};
                border: none;
                border-radius: 10px;
            }}
            QPushButton#thumbBtn {{
                background-color: {pal.bg};
                color: {pal.text_secondary};
                border: 1px solid {pal.border};
                border-radius: 10px;
                padding: 3px;
                font-size: 11px;
                font-weight: 500;
            }}
            QPushButton#thumbBtn:hover {{
                border: 1.5px solid {pal.accent};
                background-color: {pal.control_bg};
                color: {pal.fg};
            }}
            QPushButton#linkBtn {{
                background: transparent;
                color: {pal.text_secondary};
                border: none;
                padding: 4px 2px;
                text-align: left;
                font-size: {max(11, fs - 1)}px;
                font-weight: 500;
            }}
            QPushButton#linkBtn:hover {{
                color: {pal.fg};
            }}
            QPushButton#providerTile {{
                background-color: transparent;
                color: {pal.fg};
                border: 1px solid transparent;
                border-radius: 12px;
                padding: 8px 12px;
                text-align: left;
                font-size: {max(11, fs - 1)}px;
                font-weight: 600;
            }}
            QPushButton#providerTile:!checked:hover {{
                border-color: {pal.border_strong};
                background-color: rgba(128, 128, 128, 0.06);
            }}
            QPushButton#providerTile:checked {{
                border: 1.8px solid transparent;
                background-color: transparent;
            }}
            QLabel#statusBanner {{
                color: {pal.text_secondary};
                background-color: {pal.card_bg};
                border: 1px solid {pal.border};
                border-radius: 12px;
                padding: 9px 14px;
                font-size: {max(11, fs - 1)}px;
            }}
            QListWidget#logList {{
                background-color: {pal.card_bg};
                color: {pal.fg};
                border: 1px solid {pal.border};
                border-radius: 14px;
                padding: 6px;
                outline: 0;
            }}
            QListWidget#logList::item {{
                padding: 9px 10px;
                border-radius: 9px;
                margin-bottom: 2px;
            }}
            QListWidget#logList::item:hover {{
                background-color: {pal.control_bg};
            }}
            QListWidget#logList::item:selected {{
                background-color: {pal.accent};
                color: {pal.accent_fg};
            }}
            QPlainTextEdit#logDetail {{
                background-color: {pal.bg};
                color: {pal.fg};
                border: 1px solid {pal.row_divider};
                border-radius: 10px;
                padding: 10px;
                font-family: 'Consolas', 'Microsoft YaHei UI';
                font-size: {max(11, fs - 1)}px;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 7px;
                margin: 2px;
            }}
            QScrollBar::handle:vertical {{
                background: {pal.border_strong};
                border-radius: 3px;
                min-height: 28px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
            """
        )

        # 更新各液态玻璃复合控件与动效图标按钮高对比配色
        self._nav_rail.apply_palette(pal)
        self._provider_grid_box.apply_palette(pal)
        for seg in (
            self._seg_mode,
            self._seg_contrast,
            self._seg_usage_rng,
            self._seg_log_filter,
            self._seg_log_view,
        ):
            seg.apply_palette(pal)
        for pk in (self._pick_bg, self._pick_fg, self._pick_accent):
            pk.apply_palette(pal)
        for sw in (self._sw_speaker, self._chk_low_think, self._chk_high_risk, self._chk_sensitive):
            sw.set_palette_colors(pal.accent, pal.control_hover, pal.accent_fg)

        # 普通胶囊钮 & 图标钮：正常前景色 + 忙碌/禁用柔和灰
        for b in (
            self._btn_replay_tour,
            self._btn_preview_voice,
            self._btn_fetch_models,
            self._btn_eye,
            self._btn_test,
            self._btn_usage_refresh,
            self._btn_usage_export,
            self._btn_usage_clear,
            self._btn_log_refresh,
            self._btn_log_open_root,
            self._btn_log_clean,
        ):
            b.set_icon_colors(normal=pal.fg, hover=pal.fg, checked=pal.fg, disabled=pal.text_muted)

        self._btn_clear_key.set_icon_colors(normal=pal.text_muted, hover=pal.fg, disabled=pal.text_muted)
        self._btn_save.set_icon_colors(normal=pal.accent_fg, hover=pal.accent_fg, disabled=pal.text_muted)

        # 所有黑底悬停 #chipBtn（可视化报告 / 导出 / 删除 / 最好 / 性价比）：悬停时图标自动切为高对比纯白 accent_fg！
        for cb in (
            self._btn_pick_best,
            self._btn_pick_value,
            self._btn_log_report,
            self._btn_log_export,
            self._btn_log_delete,
        ):
            cb.set_icon_colors(normal=pal.fg, hover=pal.accent_fg, checked=pal.accent_fg, disabled=pal.text_muted)

    def _retranslate_ui(self) -> None:
        lg = self._ui_lang
        self.setWindowTitle(tr("win_title", lg))
        for tkey, _ico, btn in self._nav_buttons:
            btn.setText("  " + tr(tkey, lg).replace("&", "&&"))

        self._sec_app_lbl.setText(tr("sec_appearance", lg))
        self._sec_col_lbl.setText(tr("sec_custom_colors", lg))
        self._t_ui_lang.setText(tr("lbl_ui_lang", lg))
        if self._s_ui_lang:
            self._s_ui_lang.setText(tr("sub_ui_lang", lg))
        self._combo_ui_lang.setItemText(0, tr("opt_sys_default", lg))
        self._t_mode.setText(tr("lbl_mode", lg))
        if self._s_mode:
            self._s_mode.setText(tr("sub_mode", lg))
        self._t_contrast.setText(tr("lbl_contrast", lg))
        if self._s_contrast:
            self._s_contrast.setText(tr("sub_contrast", lg))
        self._seg_contrast.set_labels({"normal": tr("opt_contrast_normal", lg), "high": tr("opt_contrast_high", lg)})
        self._t_font.setText(tr("lbl_font", lg))
        if self._s_font:
            self._s_font.setText(tr("sub_font", lg))
        self._t_font_sz.setText(tr("lbl_font_size", lg))
        if self._s_font_sz:
            self._s_font_sz.setText(tr("sub_font_size", lg))
        self._t_c_bg.setText(tr("lbl_color_bg", lg))
        if self._s_c_bg:
            self._s_c_bg.setText(tr("sub_color_bg", lg))
        self._t_c_fg.setText(tr("lbl_color_fg", lg))
        if self._s_c_fg:
            self._s_c_fg.setText(tr("sub_color_fg", lg))
        self._t_c_acc.setText(tr("lbl_color_accent", lg))
        if self._s_c_acc:
            self._s_c_acc.setText(tr("sub_color_accent", lg))
        self._btn_reset_colors.setText(tr("btn_reset_colors", lg) + "  >")
        self._t_tour.setText(tr("lbl_onboarding", lg))
        if self._s_tour:
            self._s_tour.setText(tr("sub_onboarding", lg))
        self._btn_replay_tour.setText(tr("btn_replay_onboarding", lg))

        # Voice page
        self._sec_voice_in.setText(tr("sec_voice_input", lg))
        self._sec_voice_tts.setText(tr("sec_voice_tts", lg))
        self._t_v_eng.setText(tr("lbl_voice_engine", lg))
        if self._s_v_eng:
            self._s_v_eng.setText(tr("sub_voice_engine", lg))
        self._t_v_lang.setText(tr("lbl_voice_lang", lg))
        if self._s_v_lang:
            self._s_v_lang.setText(tr("sub_voice_lang", lg))
        self._t_v_live.setText(tr("lbl_live_model", lg))
        if self._s_v_live:
            self._s_v_live.setText(tr("sub_live_model", lg))
        self._t_v_spk.setText(tr("lbl_tts_enable", lg))
        if self._s_v_spk:
            self._s_v_spk.setText(tr("sub_tts_enable", lg))
        self._t_v_tts.setText(tr("lbl_tts_voice", lg))
        if self._s_v_tts:
            self._s_v_tts.setText(tr("sub_tts_voice", lg))
        self._t_v_rate.setText(tr("lbl_tts_rate", lg))
        if self._s_v_rate:
            self._s_v_rate.setText(tr("sub_tts_rate", lg))
        self._btn_preview_voice.setText(tr("btn_preview_voice", lg))

        # API page
        self._sec_api_prov.setText(tr("sec_api_providers", lg))
        self._sec_api_det.setText(tr("sec_api_detail", lg))
        self._sec_api_guard.setText(tr("sec_api_guard", lg))
        self._t_a_prov.setText(tr("lbl_provider", lg))
        self._t_a_url.setText(tr("lbl_base_url", lg))
        self._t_a_mod.setText(tr("lbl_model", lg))
        self._t_a_key.setText(tr("lbl_api_key", lg))
        self._t_a_proxy.setText(tr("lbl_proxy", lg))
        self._t_g_lt.setText(tr("lbl_low_think", lg))
        if self._s_g_lt:
            self._s_g_lt.setText(tr("sub_low_think", lg))
        self._t_g_hr.setText(tr("lbl_high_risk", lg))
        if self._s_g_hr:
            self._s_g_hr.setText(tr("sub_high_risk", lg))
        self._t_g_sn.setText(tr("lbl_sensitive", lg))
        if self._s_g_sn:
            self._s_g_sn.setText(tr("sub_sensitive", lg))
        self._btn_fetch_models.setText(tr("btn_fetch_models", lg))
        self._btn_test.setText(tr("btn_test_conn", lg))
        self._btn_save.setText(tr("btn_save_apply", lg).replace("&", "&&"))

        # Usage page
        self._sec_usage_ov.setText(tr("sec_usage_overview", lg))
        self._sec_usage_prov.setText(tr("sec_usage_providers", lg))
        self._kpi_titles["total"].setText(tr("kpi_total", lg))
        self._kpi_titles["input"].setText(tr("kpi_input", lg))
        self._kpi_titles["output"].setText(tr("kpi_output", lg))
        self._kpi_titles["calls"].setText(tr("kpi_calls", lg))
        self._seg_usage_rng.set_labels(
            {"all": tr("rng_all", lg), "1": tr("rng_1d", lg), "7": tr("rng_7d", lg), "30": tr("rng_30d", lg)}
        )
        self._btn_usage_refresh.setText(tr("btn_refresh", lg))
        self._btn_usage_export.setText(tr("btn_export_csv", lg))
        self._btn_usage_clear.setText(tr("btn_clear_usage", lg))

        # Logs page
        self._sec_logs.setText(tr("sec_logs_title", lg))
        self._seg_log_filter.set_labels(
            {
                "all": tr("log_filter_all", lg),
                "task": tr("log_filter_task", lg),
                "voice": tr("log_filter_voice", lg),
                "error": tr("log_filter_err", lg),
            }
        )
        self._ed_log_search.setPlaceholderText(tr("log_search_ph", lg))
        self._btn_log_refresh.setText(tr("btn_refresh", lg))
        self._btn_log_open_root.setText(tr("btn_open_dir", lg))
        self._btn_log_clean.setText(tr("btn_clean_old", lg))
        self._seg_log_view.set_labels({"readable": tr("view_readable", lg), "raw": tr("view_raw", lg)})
        self._btn_log_report.setText(tr("btn_open_report", lg))
        self._btn_log_export.setText(tr("btn_export_log", lg))
        self._btn_log_delete.setText(tr("btn_delete_log", lg))

        # 通用页字体选项双语同步
        for i in range(self._combo_font.count()):
            fam = str(self._combo_font.itemData(i) or "")
            if fam == "Microsoft YaHei UI":
                self._combo_font.setItemText(i, "Microsoft YaHei UI (System Default)" if lg == "en" else "微软雅黑 (系统默认)")
            elif fam == "Consolas":
                self._combo_font.setItemText(i, "Consolas (Monospace)" if lg == "en" else "Consolas (等宽)")

        # 语音页下拉项双语同步
        ve_map = VOICE_ENGINE_PRESETS_EN if lg == "en" else VOICE_ENGINE_PRESETS
        for i in range(self._combo_voice_engine.count()):
            k = str(self._combo_voice_engine.itemData(i) or "")
            if k in ve_map:
                self._combo_voice_engine.setItemText(i, ve_map[k])
        vl_map = VOICE_LANGUAGE_PRESETS_EN if lg == "en" else VOICE_LANGUAGE_PRESETS
        for i in range(self._combo_voice_lang.count()):
            k = str(self._combo_voice_lang.itemData(i) or "")
            if k in vl_map:
                self._combo_voice_lang.setItemText(i, vl_map[k])
        tv_map = TTS_VOICE_PRESETS_EN if lg == "en" else TTS_VOICE_PRESETS
        for i in range(self._combo_tts_voice.count()):
            k = str(self._combo_tts_voice.itemData(i) or "")
            if k in tv_map:
                self._combo_tts_voice.setItemText(i, tv_map[k])
        tr_map = TTS_RATE_PRESETS_EN if lg == "en" else TTS_RATE_PRESETS
        for i in range(self._combo_tts_rate.count()):
            k = str(self._combo_tts_rate.itemData(i) or "")
            if k in tr_map:
                self._combo_tts_rate.setItemText(i, tr_map[k])

        # API 页服务商下拉、模型推荐角标、占位符与状态条双语同步
        self._combo.blockSignals(True)
        for i in range(self._combo.count()):
            pk = str(self._combo.itemData(i) or "")
            if pk in PROVIDER_PRESETS:
                self._combo.setItemText(i, get_provider_runtime_profile(pk, lang=lg)["label"])
        self._combo.blockSignals(False)

        self._combo_model.blockSignals(True)
        for i in range(self._combo_model.count()):
            mid = str(self._combo_model.itemData(i) or "")
            if mid:
                self._combo_model.setItemText(i, format_model_display(self._editing_provider, mid, lang=lg))
        self._combo_model.blockSignals(False)

        self._ed_key.setPlaceholderText(
            "Paste API Key for this provider (auto-fetches models on blur)"
            if lg == "en"
            else "粘贴该服务商专属 API Key（失焦自动拉取模型列表）"
        )
        self._ed_proxy.setPlaceholderText(
            "http://127.0.0.1:7890 or socks5://127.0.0.1:2801 (leave blank for direct)"
            if lg == "en"
            else "http://127.0.0.1:7890 或 socks5://127.0.0.1:2801（直连留空）"
        )
        if not self._shown_once or "提示：" in self._lbl_status.text() or self._lbl_status.text().startswith("Tip:"):
            self._lbl_status.setText(
                "Tip: Switch providers or enter an API key to automatically fetch all available models."
                if lg == "en"
                else "提示：切换服务商或填好 Key 后将自动拉取该接口全部可用模型。"
            )
        if self._selected_log is None:
            self._lbl_log_title.setText("Select a log entry on the left" if lg == "en" else "请选择左侧日志条目")

        self._update_provider_rec_ui(self._editing_provider)
        self._refresh_provider_tiles()
        if self._selected_log is not None:
            self._render_selected_log()

    # ── 通用/外观/语音实时生效回调 ───────────────────────────────────────────

    def _on_theme_mode_changed(self, mode: str) -> None:
        self._config.theme_mode = mode
        use_dark = detect_windows_dark_mode() if mode == "system" else (mode == "dark")
        bg, fg, acc = DEFAULT_DARK_COLORS if use_dark else DEFAULT_LIGHT_COLORS
        self._pick_bg.set_hex(bg, emit_signal=False)
        self._pick_fg.set_hex(fg, emit_signal=False)
        # 若用户设了自定义强调色，保留；若原本是默认黑白则跟随翻转
        if self._pick_accent.hex_color in ("#111111", "#F4F4F5", "#FFFFFF", "#0C0C0D"):
            self._pick_accent.set_hex(acc, emit_signal=False)
        self._on_appearance_control_changed()

    def _on_custom_color_changed(self) -> None:
        self._on_appearance_control_changed()

    def _on_reset_default_colors(self) -> None:
        self._seg_mode.set_value("light", emit_signal=False)
        self._seg_contrast.set_value("normal", emit_signal=False)
        self._pick_bg.set_hex(DEFAULT_LIGHT_COLORS[0], emit_signal=False)
        self._pick_fg.set_hex(DEFAULT_LIGHT_COLORS[1], emit_signal=False)
        self._pick_accent.set_hex(DEFAULT_LIGHT_COLORS[2], emit_signal=False)
        self._on_appearance_control_changed()

    def _on_appearance_control_changed(self) -> None:
        self._config.ui_language = str(self._combo_ui_lang.currentData() or "system")
        self._config.theme_mode = self._seg_mode.value
        self._config.theme_contrast = self._seg_contrast.value
        self._config.ui_font_family = str(self._combo_font.currentData() or "Microsoft YaHei UI")
        self._config.ui_font_size = int(self._combo_font_sz.currentData() or 13)
        self._config.theme_bg = self._pick_bg.hex_color
        self._config.theme_fg = self._pick_fg.hex_color
        self._config.theme_accent = self._pick_accent.hex_color

        self._ui_lang = resolve_ui_lang(self._config.ui_language)
        self._palette = self._build_palette_from_config()
        self._apply_window_theme()
        self._retranslate_ui()
        if self._shown_once:
            cfg = self._collect_config()
            self.appearance_changed.emit(cfg)
            self.config_saved.emit(cfg)

    def _on_voice_control_changed(self) -> None:
        self._on_voice_engine_changed()
        if self._shown_once:
            cfg = self._collect_config()
            self.config_saved.emit(cfg)

    def _stop_any_preview(self) -> None:
        self._voice_previewing = False
        if self._on_stop_preview_voice is not None:
            try:
                self._on_stop_preview_voice()
            except Exception:
                pass
        if self._local_preview_tts is not None:
            try:
                self._local_preview_tts.stop_preview()
            except Exception:
                pass
        self._btn_preview_voice.setProperty("livePlaying", "false")
        self._btn_preview_voice.set_busy(False)
        self._btn_preview_voice.setText(tr("btn_preview_voice", self._ui_lang))
        self._btn_preview_voice.set_icon_name("play")

    def _on_preview_voice_clicked(self) -> None:
        if self._voice_previewing:
            self._stop_any_preview()
            self._lbl_voice_preview_status.hide()
            return

        voice = str(self._combo_tts_voice.currentData() or "zh-CN-XiaoxiaoNeural")
        rate = str(self._combo_tts_rate.currentData() or "+6%")
        self._voice_previewing = True
        self._btn_preview_voice.setProperty("livePlaying", "false")
        self._btn_preview_voice.setText(tr("btn_loading_preview", self._ui_lang))
        self._btn_preview_voice.set_icon_name("loader")
        self._btn_preview_voice.set_busy(True)
        self._lbl_voice_preview_status.setText(f"正在合成试听：{self._combo_tts_voice.currentText()}（{rate}）…")
        self._lbl_voice_preview_status.show()

        def _cb(st: str, msg: str) -> None:
            self._preview_status.emit(st, msg)

        if self._on_preview_voice is not None:
            try:
                self._on_preview_voice(voice, rate, _cb)
            except TypeError:
                self._on_preview_voice(voice, rate)
        else:
            from app.voice.tts_engine import NaturalTTSEngine

            if self._local_preview_tts is None:
                self._local_preview_tts = NaturalTTSEngine(
                    voice=voice, rate=rate, proxy_url=self._ed_proxy.text().strip()
                )
            else:
                self._local_preview_tts.update_config(
                    voice=voice, rate=rate, proxy_url=self._ed_proxy.text().strip()
                )
            self._local_preview_tts.preview_voice_async(voice=voice, rate=rate, on_status=_cb)

    def _on_voice_preview_status(self, state: str, msg: str) -> None:
        if state == "loading":
            self._voice_previewing = True
            self._btn_preview_voice.setProperty("livePlaying", "false")
            self._btn_preview_voice.setText(tr("btn_loading_preview", self._ui_lang))
            self._btn_preview_voice.set_icon_name("loader")
            self._btn_preview_voice.set_busy(True)
            if msg:
                self._lbl_voice_preview_status.setText(msg)
                self._lbl_voice_preview_status.show()
        elif state == "playing":
            self._voice_previewing = True
            self._btn_preview_voice.set_busy(False)
            self._btn_preview_voice.setProperty("livePlaying", "true")
            self._btn_preview_voice.setText(tr("btn_stop_preview", self._ui_lang))
            self._btn_preview_voice.set_icon_name("square", trigger_anim=True)
            self._lbl_voice_preview_status.setText(f"正在播放试听：{self._combo_tts_voice.currentText()}")
            self._lbl_voice_preview_status.show()
        elif state == "fallback":
            self._lbl_voice_preview_status.setText(msg or "在线神经语音暂不可达，已切换 Windows 本地语音试听")
            self._lbl_voice_preview_status.show()
        elif state == "done":
            self._voice_previewing = False
            self._btn_preview_voice.setProperty("livePlaying", "false")
            self._btn_preview_voice.set_busy(False)
            self._btn_preview_voice.setText(tr("btn_preview_voice", self._ui_lang))
            self._btn_preview_voice.set_icon_name("play")
            if "暂不可达" not in self._lbl_voice_preview_status.text():
                self._lbl_voice_preview_status.hide()

    # ── API 与模型逻辑（完整保留隔离档案与自动拉取模型） ─────────────────────

    def _refresh_provider_tiles(self) -> None:
        lg = self._ui_lang
        for pk, btn in self._provider_cards.items():
            saved = self._profiles.get(pk) or {}
            has_key = bool((saved.get("api_key") or "").strip())
            preset = PROVIDER_PRESETS[pk]
            model_short = strip_model_display(saved.get("model") or str(preset["model"]))[:24]
            if pk == self._active_provider:
                badge = tr("badge_active", lg)
            elif has_key:
                badge = tr("badge_ready", lg)
            else:
                badge = tr("badge_empty", lg)
            pname = provider_display_name(pk, lg)
            btn.setText(f"{pname}\n{badge} · {model_short}")
            btn.setChecked(pk == self._editing_provider)
        self._provider_grid_box.set_active_widget(
            self._provider_cards.get(self._editing_provider),
            animate=self._shown_once,
        )
        self._lbl_sb_active_k.setText(tr("badge_active", lg))
        self._lbl_sb_active_v.setText(f"{provider_display_name(self._active_provider, lg)}\n{self._config.model}")

    def _select_provider_tile(self, prov: str) -> None:
        idx = self._combo.findData(prov)
        if idx >= 0:
            self._combo.setCurrentIndex(idx)

    @staticmethod
    def _get_combo_model_id(combo: QComboBox) -> str:
        txt = combo.currentText().strip()
        if not txt:
            return ""
        idx = combo.currentIndex()
        if idx >= 0 and combo.itemText(idx) == txt:
            data = combo.itemData(idx)
            if isinstance(data, str) and data.strip():
                return strip_model_display(data)
        return strip_model_display(txt)

    def _populate_model_combo(
        self,
        combo: QComboBox,
        prov: str,
        models: List[str],
        selected_model: str,
    ) -> None:
        clean_sel = strip_model_display(selected_model)
        combo.blockSignals(True)
        combo.clear()
        added = set()
        for mid in models:
            cm = strip_model_display(mid)
            if cm and cm not in added:
                added.add(cm)
                combo.addItem(format_model_display(prov, cm, lang=self._ui_lang), cm)
        if clean_sel and clean_sel not in added:
            combo.insertItem(0, format_model_display(prov, clean_sel, lang=self._ui_lang), clean_sel)
        if clean_sel:
            idx = combo.findData(clean_sel)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            else:
                combo.setEditText(clean_sel)
        combo.blockSignals(False)

    def _update_provider_rec_ui(self, prov: str) -> None:
        lg = self._ui_lang
        en = lg == "en"
        prof = get_provider_runtime_profile(prov, lang=lg)
        best = prof["best_model"]
        val = prof["value_model"]
        temp = prof["temperature"]
        plbl = prof["prompt_label"]
        hint_txt = prof["hint"]

        if best == val:
            self._btn_pick_best.setText(f"Recommended: {best}" if en else f"推荐：{best}")
            self._btn_pick_value.setVisible(False)
            rec_line = (
                f"Best & Best Value: {best} ({prof['best_reason']})"
                if en
                else f"最好 & 性价比：{best}（{prof['best_reason']}）"
            )
        else:
            self._btn_pick_best.setText(f"Best: {best}" if en else f"最好：{best}")
            self._btn_pick_value.setText(f"Best Value: {val}" if en else f"性价比：{val}")
            self._btn_pick_value.setVisible(True)
            rec_line = (
                f"Best: {best}  |  Best Value: {val}"
                if en
                else f"最好：{best}  |  性价比：{val}"
            )
        self._lbl_prov_profile.setText(f"T={temp:.1f} · {plbl}")
        self._hint.setText(f"{hint_txt}\n{rec_line}")

    def _on_pick_best_model(self) -> None:
        best = get_provider_runtime_profile(self._editing_provider)["best_model"]
        idx = self._combo_model.findData(best)
        if idx >= 0:
            self._combo_model.setCurrentIndex(idx)
        else:
            self._combo_model.setEditText(best)

    def _on_pick_value_model(self) -> None:
        val = get_provider_runtime_profile(self._editing_provider)["value_model"]
        idx = self._combo_model.findData(val)
        if idx >= 0:
            self._combo_model.setCurrentIndex(idx)
        else:
            self._combo_model.setEditText(val)

    def _save_active_to_profiles(self) -> None:
        self._profiles[self._editing_provider] = {
            "base_url": self._ed_url.text().strip(),
            "model": self._get_combo_model_id(self._combo_model),
            "api_key": self._ed_key.text().strip(),
            "proxy_url": self._ed_proxy.text().strip(),
        }

    def _load_provider_fields(self, prov: str) -> None:
        preset = PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"])
        prof = get_provider_runtime_profile(prov)
        saved = self._profiles.get(prov)
        self._update_provider_rec_ui(prov)

        if saved is not None:
            url = saved.get("base_url") or str(preset["base_url"])
            sel_model = strip_model_display(saved.get("model") or str(preset["model"]))
            key = saved.get("api_key", "")
            proxy = saved.get("proxy_url", "")
        else:
            url = str(preset["base_url"])
            sel_model = str(preset["model"])
            key = ""
            proxy = ""

        self._ed_url.setText(url)
        self._ed_key.setText(key)
        self._ed_proxy.setText(proxy)

        cached = self._models_cache.get((prov, url.rstrip("/")))
        base_items = (
            list(cached[0])
            if cached
            else list(dict.fromkeys([prof["best_model"], prof["value_model"], sel_model]))
        )
        self._populate_model_combo(self._combo_model, prov, base_items, sel_model)
        if cached and cached[1]:
            cur_live = self._get_combo_model_id(self._combo_live_model) or self._config.voice_live_model
            self._populate_model_combo(self._combo_live_model, prov, cached[1], cur_live)

    def _load_into_fields(self) -> None:
        # 通用与外观
        for combo, val in (
            (self._combo_ui_lang, self._config.ui_language),
            (self._combo_font, self._config.ui_font_family),
            (self._combo_font_sz, int(self._config.ui_font_size)),
        ):
            combo.blockSignals(True)
            idx = combo.findData(val)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.blockSignals(False)
        self._seg_mode.set_value(self._config.theme_mode or "light", emit_signal=False)
        self._seg_contrast.set_value(self._config.theme_contrast or "normal", emit_signal=False)
        self._pick_bg.set_hex(self._config.theme_bg, emit_signal=False)
        self._pick_fg.set_hex(self._config.theme_fg, emit_signal=False)
        self._pick_accent.set_hex(self._config.theme_accent, emit_signal=False)

        # 语音
        for combo, val in (
            (self._combo_voice_engine, self._config.voice_engine),
            (self._combo_voice_lang, self._config.voice_language),
            (self._combo_tts_voice, self._config.voice_tts_voice),
            (self._combo_tts_rate, self._config.voice_tts_rate),
        ):
            combo.blockSignals(True)
            idx = combo.findData(val)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.blockSignals(False)
        self._sw_speaker.setChecked(bool(self._config.voice_speaker_enabled))
        live_cur = self._config.voice_live_model or "gemini-2.5-flash-native-audio-latest"
        live_defaults = [
            "gemini-2.5-flash-native-audio-latest",
            "gemini-2.5-flash-native-audio-preview-12-2025",
            "gemini-3.8-live",
            "gemini-3.1-flash-live-preview",
        ]
        self._populate_model_combo(self._combo_live_model, "gemini", live_defaults, live_cur)
        self._on_voice_engine_changed()

        # API 与模型
        idx = self._combo.findData(self._config.provider)
        if idx >= 0:
            self._combo.blockSignals(True)
            self._combo.setCurrentIndex(idx)
            self._combo.blockSignals(False)
        self._active_provider = self._config.provider
        self._editing_provider = self._config.provider
        self._load_provider_fields(self._editing_provider)
        self._chk_low_think.setChecked(bool(self._config.low_thinking))
        self._chk_high_risk.setChecked(bool(self._config.enable_high_risk_confirm))
        self._chk_sensitive.setChecked(bool(self._config.enable_sensitive_guard))
        self._refresh_provider_tiles()

    def _set_status(self, text: str, tone: str = "neutral") -> None:
        self._lbl_status.setText(text)
        _ = tone

    def _fetch_models_async(self, force: bool = False) -> None:
        prov = self._editing_provider
        url = self._ed_url.text().strip()
        key = self._ed_key.text().strip()
        proxy = self._ed_proxy.text().strip()

        is_local = url.startswith(("http://127.0.0.1", "http://localhost"))
        en = self._ui_lang == "en"
        if not url or (not key and not is_local):
            if force:
                self._set_status(
                    "Please enter an API Key for this provider (except local endpoints) before fetching models."
                    if en
                    else "请先填写该服务商的 API Key（本地接口除外）再拉取模型列表。",
                    "warn",
                )
            return

        cache_key = (prov, url.rstrip("/"))
        if not force and cache_key in self._models_cache:
            models, live_models = self._models_cache[cache_key]
            cur = self._get_combo_model_id(self._combo_model)
            self._populate_model_combo(self._combo_model, prov, models, cur)
            if live_models:
                cur_live = self._get_combo_model_id(self._combo_live_model)
                self._populate_model_combo(self._combo_live_model, prov, live_models, cur_live)
            return

        self._fetch_seq += 1
        req_id = self._fetch_seq
        self._btn_fetch_models.set_busy(True)
        self._set_status(
            f"Fetching available models from {prov}..." if en else f"正在自动请求 {prov} 接口的全部可用模型…",
            "neutral",
        )

        cfg = ModelConfig(provider=prov, base_url=url, model="", api_key=key, proxy_url=proxy)

        def _worker() -> None:
            ok, models, live_models, msg = MultimodalModelClient(cfg).list_available_models(timeout_sec=8.0)
            self._models_fetched.emit(req_id, prov, ok, models, live_models, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_models_fetched(
        self,
        req_id: int,
        prov: str,
        ok: bool,
        models: list,
        live_models: list,
        msg: str,
    ) -> None:
        self._btn_fetch_models.set_busy(False)
        if req_id != self._fetch_seq or prov != self._editing_provider:
            return
        if ok and models:
            url_key = (prov, self._ed_url.text().strip().rstrip("/"))
            self._models_cache[url_key] = (list(models), list(live_models))
            cur = self._get_combo_model_id(self._combo_model)
            self._populate_model_combo(self._combo_model, prov, models, cur)
            if live_models:
                cur_live = self._get_combo_model_id(self._combo_live_model)
                self._populate_model_combo(self._combo_live_model, prov, live_models, cur_live)
            en = self._ui_lang == "en"
            self._set_status(
                f"{msg} (Recommended models are pinned at the top)"
                if en
                else f"{msg}（下拉可直接选择，已置顶标出推荐模型）",
                "ok",
            )
        else:
            en = self._ui_lang == "en"
            self._set_status(
                f"{msg} (You can still type a model ID manually)"
                if en
                else f"{msg}（仍可手动输入模型名）",
                "warn",
            )

    def _on_endpoint_or_key_edited(self) -> None:
        self._save_active_to_profiles()
        self._refresh_provider_tiles()
        if self._shown_once:
            self._fetch_models_async(force=False)

    def _on_voice_engine_changed(self) -> None:
        is_live = str(self._combo_voice_engine.currentData()) == "gemini_live"
        self._combo_live_model.setEnabled(is_live)
        self._combo_tts_voice.setEnabled(not is_live)
        self._combo_tts_rate.setEnabled(not is_live)

    def _on_provider_changed(self) -> None:
        self._save_active_to_profiles()
        new_prov = str(self._combo.currentData())
        self._editing_provider = new_prov
        self._load_provider_fields(new_prov)
        self._refresh_provider_tiles()
        has_key = bool(self._ed_key.text().strip())
        en = self._ui_lang == "en"
        if has_key:
            self._set_status(
                "Loaded saved provider config; fetching latest models..."
                if en
                else "已加载该服务商保存的配置，正在自动拉取最新模型列表…",
                "neutral",
            )
            if self._shown_once:
                self._fetch_models_async(force=False)
        else:
            self._set_status(
                "Provider switched. Paste your API Key to auto-fetch available models."
                if en
                else "已切换服务商，粘贴专属 API Key 后将自动拉取全部可用模型。",
                "neutral",
            )

    def _toggle_key_visibility(self) -> None:
        self._key_visible = not self._key_visible
        self._ed_key.setEchoMode(QLineEdit.EchoMode.Normal if self._key_visible else QLineEdit.EchoMode.Password)
        self._btn_eye.set_icon_name("eye_off" if self._key_visible else "eye", trigger_anim=True)

    def _collect_config(self) -> ModelConfig:
        self._save_active_to_profiles()
        self._active_provider = self._editing_provider
        prof = get_provider_runtime_profile(self._active_provider)
        cfg = ModelConfig(
            provider=self._active_provider,
            base_url=self._ed_url.text().strip(),
            model=self._get_combo_model_id(self._combo_model),
            api_key=self._ed_key.text().strip(),
            proxy_url=self._ed_proxy.text().strip(),
            timeout_sec=self._config.timeout_sec,
            max_tokens=max(self._config.max_tokens, int(prof["max_tokens_floor"])),
            temperature=float(prof["temperature"]),
            max_image_edge=self._config.max_image_edge,
            keep_recent_images=self._config.keep_recent_images,
            low_thinking=self._chk_low_think.isChecked(),
            enable_high_risk_confirm=self._chk_high_risk.isChecked(),
            enable_sensitive_guard=self._chk_sensitive.isChecked(),
            voice_engine=str(self._combo_voice_engine.currentData() or "vad_gemini"),
            voice_language=str(self._combo_voice_lang.currentData() or "zh"),
            voice_tts_voice=str(self._combo_tts_voice.currentData() or "zh-CN-XiaoxiaoNeural"),
            voice_tts_rate=str(self._combo_tts_rate.currentData() or "+6%"),
            voice_live_model=self._get_combo_model_id(self._combo_live_model) or "gemini-2.5-flash-native-audio-latest",
            voice_speaker_enabled=self._sw_speaker.isChecked(),
            skip_close_confirm=self._config.skip_close_confirm,
            onboarding_completed=self._config.onboarding_completed,
            ui_language=str(self._combo_ui_lang.currentData() or "system"),
            theme_mode=self._seg_mode.value,
            theme_bg=self._pick_bg.hex_color,
            theme_fg=self._pick_fg.hex_color,
            theme_accent=self._pick_accent.hex_color,
            theme_contrast=self._seg_contrast.value,
            ui_font_family=str(self._combo_font.currentData() or "Microsoft YaHei UI"),
            ui_font_size=int(self._combo_font_sz.currentData() or 13),
            provider_profiles=copy.deepcopy(self._profiles),
        )
        cfg.sync_current_to_profiles()
        self._config = copy.deepcopy(cfg)
        self._refresh_provider_tiles()
        return cfg

    def _on_test_clicked(self) -> None:
        cfg = self._collect_config()
        en = self._ui_lang == "en"
        if not cfg.api_key and not cfg.base_url.startswith(("http://127.0.0.1", "http://localhost")):
            self._set_status("Please enter an API Key first." if en else "请先填写 API Key。", "warn")
            return
        self._btn_test.set_busy(True)
        self._set_status(
            "Sending a 32x32 test image to verify vision connectivity..."
            if en
            else "正在发送 32×32 测试图验证视觉接口连通性…",
            "neutral",
        )

        def _worker() -> None:
            ok, msg, _ms = MultimodalModelClient(cfg).test_connection()
            self._test_done.emit(ok, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_test_finished(self, ok: bool, msg: str) -> None:
        self._btn_test.set_busy(False)
        self._set_status(msg, "ok" if ok else "err")
        self._refresh_usage_page()

    def _on_save_clicked(self) -> None:
        cfg = self._collect_config()
        en = self._ui_lang == "en"
        if not cfg.base_url or not cfg.model:
            self._set_status("Base URL and Model cannot be empty." if en else "API 地址和模型名称不能为空。", "warn")
            return
        self.config_saved.emit(cfg)
        self.appearance_changed.emit(cfg)
        self._set_status(
            f"Saved & Active: {provider_display_name(cfg.provider, self._ui_lang)} / {cfg.model}"
            if en
            else f"已保存并启用：{provider_display_name(cfg.provider, self._ui_lang)} / {cfg.model}",
            "ok",
        )
        # 若以模态 exec() 打开则正常关闭；若以正常非模态窗口打开则保持页面停留在桌面不强关
        if self.isModal():
            self.accept()

    # ── Page 3：Token 消耗刷新 / 导出 / 清空 ─────────────────────────────────

    def _on_usage_range_changed(self, key: str) -> None:
        self._usage_range_days = None if key == "all" else int(key)
        self._refresh_usage_page()

    def _on_usage_refresh_clicked(self) -> None:
        self._usage_busy_started = time.monotonic()
        self._btn_usage_refresh.set_busy(True)
        self._refresh_usage_page(sync=False)

    def _refresh_usage_page(self, *, sync: bool = False) -> None:
        self._usage_seq += 1
        seq = self._usage_seq
        rng = self._usage_range_days
        root = self._project_root
        if sync:
            self._apply_usage_summary(seq, aggregate_token_usage(root, range_days=rng))
            return

        def _work() -> None:
            try:
                summary = aggregate_token_usage(root, range_days=rng)
            except Exception:
                summary = None
            try:
                self._usage_loaded.emit(seq, summary)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True, name="settings_usage_scan").start()

    def _release_usage_refresh_busy(self) -> None:
        if not self._btn_usage_refresh.is_busy:
            return
        elapsed_ms = (time.monotonic() - self._usage_busy_started) * 1000.0
        rem_ms = int(round(max(0.0, 380.0 - elapsed_ms)))
        if rem_ms <= 12 or not self.isVisible():
            self._btn_usage_refresh.set_busy(False)
        else:
            QTimer.singleShot(rem_ms, lambda: self._btn_usage_refresh.set_busy(False))

    def _apply_usage_summary(self, seq: int, summary) -> None:
        if seq != self._usage_seq:
            return
        self._release_usage_refresh_busy()
        if summary is None:
            return
        self._kpi_vals["total"].setText(format_compact_int(summary.total_tokens))
        self._kpi_vals["input"].setText(format_compact_int(summary.total_prompt))
        self._kpi_vals["output"].setText(format_compact_int(summary.total_completion))
        self._kpi_vals["calls"].setText(f"{summary.total_calls:,}")

        while self._usage_prov_container.count():
            item = self._usage_prov_container.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        pal = self._palette
        lg = self._ui_lang
        if not summary.providers:
            empty = _SettingsGroupCard()
            lbl = QLabel("当前时间范围内暂无 Token 消耗记录。" if lg == "zh" else "No token usage recorded in this range.")
            lbl.setObjectName("rowSub")
            lbl.setContentsMargins(18, 22, 18, 22)
            empty.add_row(lbl)
            self._usage_prov_container.addWidget(empty)
            return

        total_all = max(1, summary.total_tokens)
        for ps in summary.providers:
            card = _SettingsGroupCard()
            pct = ps.total_tokens / float(total_all) * 100.0
            ts_str = (
                datetime.datetime.fromtimestamp(ps.last_ts).strftime("%Y-%m-%d %H:%M")
                if ps.last_ts > 0
                else "-"
            )

            # 服务商头行 + 比例条
            head_w = QWidget()
            hl = QVBoxLayout(head_w)
            hl.setContentsMargins(18, 14, 18, 12)
            hl.setSpacing(6)

            top_r = QHBoxLayout()
            lbl_p = QLabel(provider_display_name(ps.provider, lg))
            lbl_p.setObjectName("rowTitle")
            lbl_tot = QLabel(f"{format_compact_int(ps.total_tokens)} tokens  ({pct:.1f}%)")
            lbl_tot.setObjectName("rowTitle")
            top_r.addWidget(lbl_p)
            top_r.addStretch(1)
            top_r.addWidget(lbl_tot)
            hl.addLayout(top_r)

            # 极简比例条
            bar_bg = QFrame()
            bar_bg.setFixedHeight(6)
            bar_bg.setStyleSheet(f"background-color: {pal.control_bg}; border-radius: 3px;")
            bar_lay = QHBoxLayout(bar_bg)
            bar_lay.setContentsMargins(0, 0, 0, 0)
            bar_fill = QFrame()
            bar_fill.setFixedHeight(6)
            bar_fill.setStyleSheet(f"background-color: {pal.accent}; border-radius: 3px;")
            fill_stretch = max(1, int(round(pct * 10)))
            bar_lay.addWidget(bar_fill, fill_stretch)
            bar_lay.addStretch(max(0, 1000 - fill_stretch))
            hl.addWidget(bar_bg)

            sub_r = QLabel(
                f"输入 {format_compact_int(ps.prompt_tokens)}  ·  输出 {format_compact_int(ps.completion_tokens)}  ·  "
                f"{ps.calls:,} 次调用  ·  最近使用 {ts_str}"
                if lg == "zh"
                else f"In {format_compact_int(ps.prompt_tokens)}  ·  Out {format_compact_int(ps.completion_tokens)}  ·  "
                f"{ps.calls:,} calls  ·  Last {ts_str}"
            )
            sub_r.setObjectName("rowSub")
            hl.addWidget(sub_r)
            card.add_row(head_w)

            # 该服务商下各模型细目
            for ms in sorted(ps.models.values(), key=lambda x: x.total_tokens, reverse=True):
                mrow = QWidget()
                ml = QHBoxLayout(mrow)
                ml.setContentsMargins(18, 9, 18, 9)
                ml.setSpacing(10)
                lm = QLabel(ms.model)
                lm.setObjectName("rowSub")
                lm.setStyleSheet(f"color: {pal.fg}; font-family: 'Consolas', 'Segoe UI'; font-size: 12px;")
                ls = QLabel(
                    f"In {format_compact_int(ms.prompt_tokens)}  /  Out {format_compact_int(ms.completion_tokens)}  ·  "
                    f"Total {format_compact_int(ms.total_tokens)}  ({ms.calls}×)"
                )
                ls.setObjectName("rowSub")
                ml.addWidget(lm, 1)
                ml.addWidget(ls)
                card.add_row(mrow)

            self._usage_prov_container.addWidget(card)

    def _on_export_usage_csv(self) -> None:
        default_name = f"skydive_token_usage_{datetime.datetime.now().strftime('%Y%m%d_%H%M')}.csv"
        out_path, _ = QFileDialog.getSaveFileName(self, "导出 Token 消耗 CSV", default_name, "CSV Files (*.csv)")
        if not out_path:
            return
        try:
            cnt = export_usage_csv(out_path, self._project_root, range_days=self._usage_range_days)
            QMessageBox.information(self, "导出成功", f"已导出 {cnt} 条模型消耗明细到：\n{out_path}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def _on_clear_usage_clicked(self) -> None:
        def _ask() -> None:
            ans = QMessageBox.question(
                self,
                "清空 Token 统计",
                "确认重置累计 Token 统计账本吗？（不会删除您的任务日志文件，仅从现在起重新统计）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                reset_token_usage(self._project_root)
                self._refresh_usage_page()

        # 先让用户看清纸团沿抛物线扔进垃圾桶并轻压回弹，再自然弹出确认框
        if self.isVisible():
            QTimer.singleShot(300, _ask)
        else:
            _ask()

    # ── Page 4：日志查看与管理 ──────────────────────────────────────────────

    def _on_log_filter_changed(self, kind: str) -> None:
        self._log_filter_kind = kind
        self._populate_log_list()

    def _on_log_view_mode_changed(self, mode: str) -> None:
        self._log_raw_mode = mode == "raw"
        self._log_detail_stack.setCurrentIndex(1 if self._log_raw_mode else 0)

    def _on_log_refresh_clicked(self) -> None:
        self._logs_busy_started = time.monotonic()
        self._btn_log_refresh.set_busy(True)
        self._refresh_logs_page(sync=False)

    def _refresh_logs_page(self, *, sync: bool = False) -> None:
        self._logs_seq += 1
        seq = self._logs_seq
        root = self._project_root
        if sync:
            self._apply_logs_entries(seq, list_log_entries(root, limit=180))
            return

        def _work() -> None:
            try:
                entries = list_log_entries(root, limit=180)
            except Exception:
                entries = []
            try:
                self._logs_loaded.emit(seq, entries)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True, name="settings_logs_scan").start()

    def _release_logs_refresh_busy(self) -> None:
        if not self._btn_log_refresh.is_busy:
            return
        elapsed_ms = (time.monotonic() - self._logs_busy_started) * 1000.0
        rem_ms = int(round(max(0.0, 380.0 - elapsed_ms)))
        if rem_ms <= 12 or not self.isVisible():
            self._btn_log_refresh.set_busy(False)
        else:
            QTimer.singleShot(rem_ms, lambda: self._btn_log_refresh.set_busy(False))

    def _apply_logs_entries(self, seq: int, entries: list) -> None:
        if seq != self._logs_seq:
            return
        self._release_logs_refresh_busy()
        self._log_entries = list(entries)
        self._populate_log_list()

    def _populate_log_list(self) -> None:
        kw = self._ed_log_search.text().strip().lower()
        prev_id = self._selected_log.entry_id if self._selected_log else ""
        self._log_list.blockSignals(True)
        self._log_list.clear()
        filtered: List[LogEntrySummary] = []
        for e in self._log_entries:
            if self._log_filter_kind != "all" and e.kind != self._log_filter_kind:
                continue
            if kw and (kw not in e.title.lower() and kw not in e.model.lower() and kw not in e.entry_id.lower()):
                continue
            filtered.append(e)
            dt_s = datetime.datetime.fromtimestamp(e.timestamp).strftime("%m-%d %H:%M") if e.timestamp > 0 else ""
            tag = {"task": "TASK", "voice": "VOICE", "error": "ERR"}.get(e.kind, "")
            title_cut = e.title[:30] + ("…" if len(e.title) > 30 else "")
            item = QListWidgetItem(f"[{tag}] {title_cut}\n{dt_s}  ·  {e.subtitle}")
            item.setData(Qt.ItemDataRole.UserRole, e)
            self._log_list.addItem(item)
        self._log_list.blockSignals(False)

        if filtered:
            sel_idx = 0
            for i, e in enumerate(filtered):
                if e.entry_id == prev_id:
                    sel_idx = i
                    break
            self._log_list.setCurrentRow(sel_idx)
            self._on_log_row_selected(sel_idx)
        else:
            self._selected_log = None
            self._lbl_log_title.setText("No matching log records" if self._ui_lang == "en" else "暂无匹配的日志记录")
            self._log_flowchart_view.render_nodes([], self._palette, lang=self._ui_lang)
            self._txt_log_detail.setPlainText("")
            self._btn_log_report.setEnabled(False)
            self._btn_log_export.setEnabled(False)
            self._btn_log_delete.setEnabled(False)

    def _on_log_row_selected(self, row: int) -> None:
        item = self._log_list.item(row)
        if item is None:
            return
        entry = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, LogEntrySummary):
            return
        self._selected_log = entry
        self._render_selected_log()

    def _render_selected_log(self) -> None:
        entry = self._selected_log
        if entry is None:
            return
        dt_s = datetime.datetime.fromtimestamp(entry.timestamp).strftime("%Y-%m-%d %H:%M:%S") if entry.timestamp > 0 else ""
        self._lbl_log_title.setText(f"{entry.title}\n{dt_s}  ·  {entry.subtitle}")
        self._btn_log_report.setVisible(bool(entry.report_path))
        self._btn_log_report.setEnabled(bool(entry.report_path))
        self._btn_log_export.setEnabled(True)
        self._btn_log_delete.setEnabled(True)

        nodes = parse_log_flowchart(entry, lang=self._ui_lang)
        self._selected_log_images = self._log_flowchart_view.render_nodes(nodes, self._palette, lang=self._ui_lang)
        self._txt_log_detail.setPlainText(format_log_entry_detail(entry, raw_mode=True))
        self._log_detail_stack.setCurrentIndex(1 if self._log_raw_mode else 0)

    def _open_lightbox(self, index: int) -> None:
        if not self._selected_log_images:
            return
        dlg = _ImageLightboxDialog(self._selected_log_images, start_index=index, parent=self)
        dlg.exec()

    def _on_open_trace_dir(self) -> None:
        tdir = Path(self._project_root) / "trace"
        tdir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(tdir))
        except Exception:
            pass

    def _on_open_selected_report(self) -> None:
        if self._selected_log and self._selected_log.report_path and os.path.isfile(self._selected_log.report_path):
            try:
                os.startfile(self._selected_log.report_path)
            except Exception:
                pass

    def _on_export_selected_log(self) -> None:
        if not self._selected_log:
            return
        src = Path(self._selected_log.jsonl_path)
        if not src.is_file():
            return
        default_name = f"{self._selected_log.entry_id}.jsonl" if src.suffix == ".jsonl" else src.name
        dst, _ = QFileDialog.getSaveFileName(self, "导出日志文件", default_name, "Log Files (*.jsonl *.log *.txt)")
        if not dst:
            return
        try:
            shutil.copy2(str(src), dst)
            QMessageBox.information(self, "导出成功", f"已导出到：\n{dst}")
        except Exception as e:
            QMessageBox.warning(self, "导出失败", str(e))

    def _on_delete_selected_log(self) -> None:
        entry = self._selected_log
        if not entry:
            return

        def _ask() -> None:
            ans = QMessageBox.question(
                self,
                "删除日志",
                f"确认永久删除该条日志记录吗？\n{entry.entry_id}（{format_bytes(entry.size_bytes)}）",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                delete_log_entry(entry)
                self._selected_log = None
                self._refresh_logs_page()

        if self.isVisible():
            QTimer.singleShot(300, _ask)
        else:
            _ask()

    def _on_cleanup_old_logs(self) -> None:
        def _ask() -> None:
            ans = QMessageBox.question(
                self,
                "清理 7 天前任务日志",
                "确认清理 7 天之前的所有历史任务日志与截图目录吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                cnt, freed = cleanup_old_task_logs(self._project_root, older_than_days=7)
                QMessageBox.information(self, "清理完成", f"已清理 {cnt} 个历史任务目录，释放 {format_bytes(freed)} 空间。")
                self._refresh_logs_page()

        if self.isVisible():
            QTimer.singleShot(300, _ask)
        else:
            _ask()

    # ── 窗口展现生命周期 ─────────────────────────────────────────────────────

    def show_with_macos_animation(self, origin_global: Optional[QPoint] = None) -> None:
        if origin_global is not None:
            self._open_origin_global = QPoint(origin_global)
        self._closing_with_anim = False
        scr = QApplication.primaryScreen()
        if scr is not None:
            ag = scr.availableGeometry()
            self.move(
                ag.left() + max(0, (ag.width() - self.width()) // 2),
                ag.top() + max(0, (ag.height() - self.height()) // 2),
            )
        self._shown_once = True
        animate_macos_window_open(self, origin_global=self._open_origin_global, duration_ms=340)
        # 动画开完后再异步刷新最新统计/日志/模型列表，绝不抢占 60 FPS 动画帧！
        QTimer.singleShot(380, lambda: (self.prewarm_background_data(), self._fetch_models_async(force=False)))

    def closeEvent(self, event) -> None:
        self._stop_any_preview()
        if self._force_real_close or self.isModal():
            super().closeEvent(event)
            return
        # 常驻缓存模式：关闭时丝滑执行 macOS 反向缩回动画后仅隐藏，不销毁对象，下次点击 <15ms 秒开！
        if self._keep_cached_on_close and self.isVisible():
            event.ignore()
            if self._closing_with_anim:
                return
            self._closing_with_anim = True

            def _after_hide() -> None:
                self._closing_with_anim = False
                self.hide()

            animate_macos_window_close(
                self,
                origin_global=self._open_origin_global,
                duration_ms=235,
                on_done=_after_hide,
            )
            return
        if not self._closing_with_anim and self.isVisible() and self._open_origin_global is not None:
            self._closing_with_anim = True
            event.ignore()

            def _finish_close() -> None:
                self._force_real_close = True
                self.close()

            animate_macos_window_close(
                self,
                origin_global=self._open_origin_global,
                duration_ms=235,
                on_done=_finish_close,
            )
            return
        super().closeEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._shown_once:
            self._shown_once = True
            scr = QApplication.primaryScreen()
            if scr is not None:
                ag = scr.availableGeometry()
                self.move(
                    ag.left() + max(0, (ag.width() - self.width()) // 2),
                    ag.top() + max(0, (ag.height() - self.height()) // 2),
                )
            animate_window_appear(self, duration_ms=170, slide_dy=6)
            QTimer.singleShot(140, lambda: self._fetch_models_async(force=False))


SkydiveClientWindow = ModelSettingsDialog
