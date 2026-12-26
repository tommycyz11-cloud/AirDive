"""Day 6-7 图形化模型配置弹窗（零命令行切换 Kimi / Gemini / DeepSeek / 通义千问 / 自定义）。"""

from __future__ import annotations

import copy
import threading
from typing import Dict, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.agent.model_client import ModelConfig, MultimodalModelClient, PROVIDER_PRESETS
from app.agent.planner import ThinkingBrainClient
from app.ui.hud_overlay import apply_capture_exclusion, apply_topmost_tool_styles
from app.voice.tts_engine import TTS_VOICE_PRESETS
from app.voice.voice_session import VOICE_ENGINE_PRESETS


class ModelSettingsDialog(QDialog):
    """独立暗色 Fluent 风格模型设置窗，支持一键测速与加密掩码输入 API Key。"""

    config_saved = Signal(object)  # ModelConfig
    _test_done = Signal(bool, str)

    def __init__(self, current_config: ModelConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = copy.deepcopy(current_config)
        self._config.sync_current_to_profiles()
        self._profiles: Dict[str, Dict[str, str]] = copy.deepcopy(self._config.provider_profiles)
        self._active_provider: str = self._config.provider
        self._applied_hwnd: int = 0

        self.setWindowTitle("桌面助手客户端与双脑模型/语音配置")
        self.setFixedWidth(560)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        self.setStyleSheet(
            """
            QDialog {
                background-color: #0F172A;
                color: #F8FAFC;
                font-family: 'Microsoft YaHei UI';
                font-size: 12px;
            }
            QLabel { color: #CBD5E1; }
            QLineEdit, QComboBox {
                background-color: #1E293B;
                color: #F8FAFC;
                border: 1px solid rgba(148, 163, 184, 0.30);
                border-radius: 7px;
                padding: 4px 10px;
            }
            QLineEdit:focus, QComboBox:focus {
                border: 1px solid #7C5CFF;
            }
            QPushButton {
                background-color: #1E293B;
                color: #E2E8F0;
                border: 1px solid rgba(148, 163, 184, 0.30);
                border-radius: 8px;
                padding: 7px 14px;
                font-weight: 600;
            }
            QPushButton:hover { background-color: #334155; }
            QPushButton#btn_save {
                background-color: #10B981;
                color: #FFFFFF;
                border: none;
            }
            QPushButton#btn_save:hover { background-color: #34D399; }
            """
        )

        self._test_done.connect(self._on_test_finished)
        self._build_ui()
        self._load_into_fields()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)

        title = QLabel("👁 视觉操控执行手（看图 + 点击 — 推荐 Gemini 原生 REST 直连）")
        title.setStyleSheet("color: #F8FAFC; font-size: 13px; font-weight: 700;")
        root.addWidget(title)

        form = QFormLayout()
        form.setSpacing(6)

        self._combo = QComboBox()
        for key, meta in PROVIDER_PRESETS.items():
            self._combo.addItem(meta["label"], key)
        self._combo.currentIndexChanged.connect(self._on_provider_changed)
        form.addRow("服务商预设：", self._combo)

        self._hint = QLabel("")
        self._hint.setWordWrap(True)
        self._hint.setStyleSheet("color: #94A3B8; font-size: 11px;")
        form.addRow("", self._hint)

        self._ed_url = QLineEdit()
        form.addRow("API 地址：", self._ed_url)

        self._ed_model = QLineEdit()
        form.addRow("模型名称：", self._ed_model)

        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        self._ed_key = QLineEdit()
        self._ed_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._ed_key.setPlaceholderText("粘贴该厂家专属 API Key（切换厂家自动隔离保存）")
        self._btn_eye = QPushButton("👁")
        self._btn_eye.setToolTip("显示 / 隐藏 Key")
        self._btn_eye.setFixedWidth(34)
        self._btn_eye.clicked.connect(self._toggle_key_visibility)
        self._btn_clear_key = QPushButton("✕")
        self._btn_clear_key.setToolTip("清空当前厂家 Key")
        self._btn_clear_key.setFixedWidth(34)
        self._btn_clear_key.clicked.connect(self._ed_key.clear)
        key_row.addWidget(self._ed_key, 1)
        key_row.addWidget(self._btn_eye)
        key_row.addWidget(self._btn_clear_key)
        form.addRow("API Key：", key_row)

        self._ed_proxy = QLineEdit()
        self._ed_proxy.setPlaceholderText("支持 http://127.0.0.1:7890 或 socks5://127.0.0.1:2801（TUN/直连留空）")
        form.addRow("代理地址：", self._ed_proxy)

        self._chk_low_think = QCheckBox("省钱极速模式（Gemini 原生 MINIMAL 低思考 + 中清图防烧额度）")
        self._chk_low_think.setStyleSheet("color: #A7F3D0; font-size: 11px;")
        form.addRow("", self._chk_low_think)

        guard_row = QHBoxLayout()
        guard_row.setSpacing(12)
        self._chk_high_risk = QCheckBox("高危操作弹窗确认")
        self._chk_high_risk.setToolTip("默认关闭，避免弹窗打断微信/搜索框焦点")
        self._chk_high_risk.setStyleSheet("color: #CBD5E1; font-size: 11px;")
        self._chk_sensitive = QCheckBox("登录/敏感窗口拒传截屏")
        self._chk_sensitive.setToolTip("默认关闭")
        self._chk_sensitive.setStyleSheet("color: #CBD5E1; font-size: 11px;")
        guard_row.addWidget(self._chk_high_risk)
        guard_row.addWidget(self._chk_sensitive)
        guard_row.addStretch(1)
        form.addRow("", guard_row)

        # ── v3.3 独立思考/规划/问答脑配置区（与视觉操控模型彻底分离） ──────
        sep_brain = QLabel("🧠 独立思考 / 规划 / 问答脑（可选 DeepSeek-Flash，硬锁 Token 防疯想）")
        sep_brain.setStyleSheet("color: #C4B5FD; font-size: 12px; font-weight: 700; padding-top: 4px;")
        form.addRow(sep_brain)

        self._chk_planner_enabled = QCheckBox("启用思考脑（开局列路线图 · 卡壳换路 · 纯问答省 Gemini 额度）")
        self._chk_planner_enabled.setStyleSheet("color: #DDD6FE; font-size: 11px;")
        self._chk_planner_enabled.toggled.connect(self._on_planner_changed)
        form.addRow("", self._chk_planner_enabled)

        self._combo_planner_prov = QComboBox()
        self._combo_planner_prov.addItem("跟随上方视觉操控模型（默认）", "same")
        for pkey, pmeta in PROVIDER_PRESETS.items():
            short_lbl = pmeta["label"].split("（", 1)[0]
            self._combo_planner_prov.addItem(f"{short_lbl}（复用该厂家档案 Key）", pkey)
        self._combo_planner_prov.currentIndexChanged.connect(self._on_planner_changed)
        form.addRow("思考厂家：", self._combo_planner_prov)

        self._ed_planner_model = QLineEdit()
        self._ed_planner_model.setPlaceholderText("留空自动取该厂家模型（如 deepseek-flash / deepseek-chat）")
        form.addRow("思考模型：", self._ed_planner_model)

        self._lbl_planner_hint = QLabel("")
        self._lbl_planner_hint.setWordWrap(True)
        self._lbl_planner_hint.setStyleSheet("color: #94A3B8; font-size: 11px;")
        form.addRow("", self._lbl_planner_hint)

        # ── v3.0 实时语音对话配置区 ───────────────────────────────────────
        sep_voice = QLabel("🎙 实时语音对话引擎（单击光球开关麦 · 右上角控制声音）")
        sep_voice.setStyleSheet("color: #7DD3FC; font-size: 12px; font-weight: 700; padding-top: 4px;")
        form.addRow(sep_voice)

        self._combo_voice_engine = QComboBox()
        for vkey, vlabel in VOICE_ENGINE_PRESETS.items():
            self._combo_voice_engine.addItem(vlabel, vkey)
        self._combo_voice_engine.currentIndexChanged.connect(self._on_voice_engine_changed)
        form.addRow("语音模式：", self._combo_voice_engine)

        self._combo_tts_voice = QComboBox()
        for tkey, tlabel in TTS_VOICE_PRESETS.items():
            self._combo_tts_voice.addItem(tlabel, tkey)
        form.addRow("播报音色：", self._combo_tts_voice)

        self._ed_live_model = QLineEdit()
        self._ed_live_model.setPlaceholderText("如 gemini-2.5-flash-native-audio-preview-12-2025 或 gemini-live-1")
        form.addRow("Live 模型：", self._ed_live_model)

        root.addLayout(form)

        self._lbl_status = QLabel("提示：填完 Key 后建议点「测视觉操控」或「测思考脑」确认连通。")
        self._lbl_status.setWordWrap(True)
        self._lbl_status.setStyleSheet("color: #93C5FD; font-size: 11px;")
        root.addWidget(self._lbl_status)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._btn_test = QPushButton("🔌 测视觉操控")
        self._btn_test.clicked.connect(self._on_test_clicked)
        self._btn_test_brain = QPushButton("🧠 测思考脑")
        self._btn_test_brain.clicked.connect(self._on_test_brain_clicked)
        self._btn_cancel = QPushButton("取消")
        self._btn_cancel.clicked.connect(self.reject)
        self._btn_save = QPushButton("保存并启用")
        self._btn_save.setObjectName("btn_save")
        self._btn_save.clicked.connect(self._on_save_clicked)

        btn_row.addWidget(self._btn_test)
        btn_row.addWidget(self._btn_test_brain)
        btn_row.addStretch(1)
        btn_row.addWidget(self._btn_cancel)
        btn_row.addWidget(self._btn_save)
        root.addLayout(btn_row)

    def _save_active_to_profiles(self) -> None:
        self._profiles[self._active_provider] = {
            "base_url": self._ed_url.text().strip(),
            "model": self._ed_model.text().strip(),
            "api_key": self._ed_key.text().strip(),
            "proxy_url": self._ed_proxy.text().strip(),
        }

    def _load_provider_fields(self, prov: str) -> None:
        preset = PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"])
        saved = self._profiles.get(prov)
        self._hint.setText(preset["hint"])
        if saved is not None:
            self._ed_url.setText(saved.get("base_url") or preset["base_url"])
            self._ed_model.setText(saved.get("model") or preset["model"])
            self._ed_key.setText(saved.get("api_key", ""))
            self._ed_proxy.setText(saved.get("proxy_url", ""))
        else:
            # 切到从未配置过的新厂家时，自动清空 Key，绝不串用旧厂家的 Key！
            self._ed_url.setText(preset["base_url"])
            self._ed_model.setText(preset["model"])
            self._ed_key.setText("")
            self._ed_proxy.setText("")

    def _load_into_fields(self) -> None:
        idx = self._combo.findData(self._config.provider)
        if idx >= 0:
            self._combo.blockSignals(True)
            self._combo.setCurrentIndex(idx)
            self._combo.blockSignals(False)
        self._active_provider = self._config.provider
        self._load_provider_fields(self._active_provider)
        self._chk_low_think.setChecked(bool(self._config.low_thinking))
        self._chk_high_risk.setChecked(bool(self._config.enable_high_risk_confirm))
        self._chk_sensitive.setChecked(bool(self._config.enable_sensitive_guard))

        self._chk_planner_enabled.setChecked(bool(self._config.planner_enabled))
        pidx = self._combo_planner_prov.findData(self._config.planner_provider or "same")
        if pidx >= 0:
            self._combo_planner_prov.blockSignals(True)
            self._combo_planner_prov.setCurrentIndex(pidx)
            self._combo_planner_prov.blockSignals(False)
        self._ed_planner_model.setText(self._config.planner_model or "")
        self._on_planner_changed()

        vidx = self._combo_voice_engine.findData(self._config.voice_engine)
        if vidx >= 0:
            self._combo_voice_engine.setCurrentIndex(vidx)
        tidx = self._combo_tts_voice.findData(self._config.voice_tts_voice)
        if tidx >= 0:
            self._combo_tts_voice.setCurrentIndex(tidx)
        self._ed_live_model.setText(self._config.voice_live_model or "gemini-2.5-flash-native-audio-preview-12-2025")
        self._on_voice_engine_changed()

    def _on_planner_changed(self) -> None:
        en = self._chk_planner_enabled.isChecked()
        self._combo_planner_prov.setEnabled(en)
        self._ed_planner_model.setEnabled(en)
        self._btn_test_brain.setEnabled(en)
        if not en:
            self._lbl_planner_hint.setStyleSheet("color: #94A3B8; font-size: 11px;")
            self._lbl_planner_hint.setText("已关闭独立思考脑，仅使用上方视觉模型直接操控。")
            return
        p_prov = str(self._combo_planner_prov.currentData() or "same")
        if p_prov == "same":
            self._lbl_planner_hint.setStyleSheet("color: #A7F3D0; font-size: 11px;")
            self._lbl_planner_hint.setText("将复用上方视觉操控模型作为思考脑（无需额外配置 Key）。")
            return
        self._save_active_to_profiles()
        prof = self._profiles.get(p_prov) or {}
        preset = PROVIDER_PRESETS.get(p_prov, PROVIDER_PRESETS["custom"])
        if str(prof.get("api_key", "")).strip():
            m_name = self._ed_planner_model.text().strip() or prof.get("model") or preset["model"]
            self._lbl_planner_hint.setStyleSheet("color: #6EE7B7; font-size: 11px;")
            self._lbl_planner_hint.setText(f"✅ 已检测到「{p_prov}」独立档案 Key（默认模型：{m_name}），可直接混搭使用！")
        else:
            self._lbl_planner_hint.setStyleSheet("color: #FCD34D; font-size: 11px;")
            self._lbl_planner_hint.setText(
                f"⚠️ 尚未给「{p_prov}」填写 Key：先在上方“服务商预设”切到它填好 Key，再切回 Gemini 操控即可自动记住！"
            )

    def _on_voice_engine_changed(self) -> None:
        is_live = str(self._combo_voice_engine.currentData()) == "gemini_live"
        self._ed_live_model.setEnabled(is_live)
        self._combo_tts_voice.setEnabled(not is_live)

    def _on_provider_changed(self) -> None:
        # 先把上一个厂家刚填的内容存回对应档案，再加载新厂家档案
        self._save_active_to_profiles()
        new_prov = str(self._combo.currentData())
        self._active_provider = new_prov
        self._load_provider_fields(new_prov)
        self._on_planner_changed()
        self._lbl_status.setStyleSheet("color: #93C5FD; font-size: 11px;")
        has_key = bool(self._ed_key.text().strip())
        self._lbl_status.setText(
            "已加载该厂家保存的配置，可点击「测视觉操控」。"
            if has_key
            else "已切换厂家并清空 Key，请粘贴该厂家专属 API Key。"
        )

    def _toggle_key_visibility(self) -> None:
        if self._ed_key.echoMode() == QLineEdit.EchoMode.Password:
            self._ed_key.setEchoMode(QLineEdit.EchoMode.Normal)
        else:
            self._ed_key.setEchoMode(QLineEdit.EchoMode.Password)

    def _collect_config(self) -> ModelConfig:
        self._save_active_to_profiles()
        cfg = ModelConfig(
            provider=self._active_provider,
            base_url=self._ed_url.text().strip(),
            model=self._ed_model.text().strip(),
            api_key=self._ed_key.text().strip(),
            proxy_url=self._ed_proxy.text().strip(),
            low_thinking=self._chk_low_think.isChecked(),
            enable_high_risk_confirm=self._chk_high_risk.isChecked(),
            enable_sensitive_guard=self._chk_sensitive.isChecked(),
            planner_enabled=self._chk_planner_enabled.isChecked(),
            planner_provider=str(self._combo_planner_prov.currentData() or "same"),
            planner_model=self._ed_planner_model.text().strip(),
            voice_engine=str(self._combo_voice_engine.currentData() or "vad_gemini"),
            voice_tts_voice=str(self._combo_tts_voice.currentData() or "zh-CN-XiaoxiaoNeural"),
            voice_live_model=self._ed_live_model.text().strip() or "gemini-2.5-flash-native-audio-preview-12-2025",
            voice_speaker_enabled=bool(self._config.voice_speaker_enabled),
            skip_close_confirm=bool(self._config.skip_close_confirm),
            provider_profiles=copy.deepcopy(self._profiles),
        )
        cfg.sync_current_to_profiles()
        return cfg

    def _on_test_clicked(self) -> None:
        cfg = self._collect_config()
        self._btn_test.setEnabled(False)
        self._btn_test_brain.setEnabled(False)
        self._lbl_status.setStyleSheet("color: #FCD34D; font-size: 11px;")
        proto = "Google 原生 REST" if cfg.provider == "gemini" else "OpenAI 兼容接口"
        self._lbl_status.setText(f"⏳ 正在通过 {proto} 发送 32×32 测试图验证视觉操控连接…")

        def _worker() -> None:
            ok, msg, _ = MultimodalModelClient(cfg).test_connection()
            self._test_done.emit(ok, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_test_brain_clicked(self) -> None:
        cfg = self._collect_config()
        self._btn_test.setEnabled(False)
        self._btn_test_brain.setEnabled(False)
        self._lbl_status.setStyleSheet("color: #FCD34D; font-size: 11px;")
        self._lbl_status.setText("⏳ 正在测试独立思考/规划脑连通性…")

        def _worker() -> None:
            ok, msg, _ = ThinkingBrainClient(cfg).test_connection()
            self._test_done.emit(ok, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_test_finished(self, ok: bool, msg: str) -> None:
        self._btn_test.setEnabled(True)
        self._btn_test_brain.setEnabled(self._chk_planner_enabled.isChecked())
        if ok:
            self._lbl_status.setStyleSheet("color: #6EE7B7; font-size: 11px;")
            self._lbl_status.setText(f"✅ {msg}")
        else:
            self._lbl_status.setStyleSheet("color: #FCA5A5; font-size: 11px;")
            self._lbl_status.setText(f"❌ {msg}")

    def _on_save_clicked(self) -> None:
        cfg = self._collect_config()
        self.config_saved.emit(cfg)
        self.accept()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        hwnd = int(self.winId())
        if hwnd and hwnd != self._applied_hwnd:
            apply_topmost_tool_styles(hwnd)
            apply_capture_exclusion(hwnd)
            self._applied_hwnd = hwnd
        QTimer.singleShot(0, lambda: apply_capture_exclusion(int(self.winId())))
