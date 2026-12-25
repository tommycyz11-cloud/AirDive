"""Day 6-7 图形化模型配置弹窗（零命令行切换 Kimi / Gemini / DeepSeek / 通义千问 / 自定义）。"""

from __future__ import annotations

import threading
from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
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
from app.ui.hud_overlay import apply_capture_exclusion, apply_topmost_tool_styles


class ModelSettingsDialog(QDialog):
    """独立暗色 Fluent 风格模型设置窗，支持一键测速与加密掩码输入 API Key。"""

    config_saved = Signal(object)  # ModelConfig
    _test_done = Signal(bool, str)

    def __init__(self, current_config: ModelConfig, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = ModelConfig(**current_config.__dict__)
        self._applied_hwnd: int = 0

        self.setWindowTitle("模型与视觉引擎配置")
        self.setFixedWidth(480)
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
                border-radius: 8px;
                padding: 6px 10px;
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
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        title = QLabel("⚙️ 选择多模态视觉大脑（支持 Kimi / Gemini / DeepSeek / 通义千问）")
        title.setStyleSheet("color: #F8FAFC; font-size: 13px; font-weight: 700;")
        root.addWidget(title)

        form = QFormLayout()
        form.setSpacing(10)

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
        self._ed_key.setPlaceholderText("粘贴你的 API Key（仅存本机，不上传 Git）")
        self._btn_eye = QPushButton("👁")
        self._btn_eye.setFixedWidth(36)
        self._btn_eye.clicked.connect(self._toggle_key_visibility)
        key_row.addWidget(self._ed_key, 1)
        key_row.addWidget(self._btn_eye)
        form.addRow("API Key：", key_row)

        self._ed_proxy = QLineEdit()
        self._ed_proxy.setPlaceholderText("可选，例如 http://127.0.0.1:7890（直连国内留空）")
        form.addRow("代理地址：", self._ed_proxy)

        root.addLayout(form)

        self._lbl_status = QLabel("提示：填完 Key 后建议先点「测试视觉连接」确认接口与视觉可用。")
        self._lbl_status.setWordWrap(True)
        self._lbl_status.setStyleSheet("color: #93C5FD; font-size: 11px;")
        root.addWidget(self._lbl_status)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._btn_test = QPushButton("🔌 测试视觉连接")
        self._btn_test.clicked.connect(self._on_test_clicked)
        self._btn_cancel = QPushButton("取消")
        self._btn_cancel.clicked.connect(self.reject)
        self._btn_save = QPushButton("保存并启用")
        self._btn_save.setObjectName("btn_save")
        self._btn_save.clicked.connect(self._on_save_clicked)

        btn_row.addWidget(self._btn_test)
        btn_row.addStretch(1)
        btn_row.addWidget(self._btn_cancel)
        btn_row.addWidget(self._btn_save)
        root.addLayout(btn_row)

    def _load_into_fields(self) -> None:
        idx = self._combo.findData(self._config.provider)
        if idx >= 0:
            self._combo.blockSignals(True)
            self._combo.setCurrentIndex(idx)
            self._combo.blockSignals(False)
        preset = PROVIDER_PRESETS.get(self._config.provider, PROVIDER_PRESETS["custom"])
        self._hint.setText(preset["hint"])
        self._ed_url.setText(self._config.base_url)
        self._ed_model.setText(self._config.model)
        self._ed_key.setText(self._config.api_key)
        self._ed_proxy.setText(self._config.proxy_url)

    def _on_provider_changed(self) -> None:
        prov = str(self._combo.currentData())
        preset = PROVIDER_PRESETS.get(prov, PROVIDER_PRESETS["custom"])
        self._hint.setText(preset["hint"])
        self._ed_url.setText(preset["base_url"])
        self._ed_model.setText(preset["model"])

    def _toggle_key_visibility(self) -> None:
        if self._ed_key.echoMode() == QLineEdit.EchoMode.Password:
            self._ed_key.setEchoMode(QLineEdit.EchoMode.Normal)
        else:
            self._ed_key.setEchoMode(QLineEdit.EchoMode.Password)

    def _collect_config(self) -> ModelConfig:
        return ModelConfig(
            provider=str(self._combo.currentData()),
            base_url=self._ed_url.text().strip(),
            model=self._ed_model.text().strip(),
            api_key=self._ed_key.text().strip(),
            proxy_url=self._ed_proxy.text().strip(),
        )

    def _on_test_clicked(self) -> None:
        cfg = self._collect_config()
        self._btn_test.setEnabled(False)
        self._lbl_status.setStyleSheet("color: #FCD34D; font-size: 11px;")
        self._lbl_status.setText("⏳ 正在发送 32×32 测试图验证视觉接口连通性…")

        def _worker() -> None:
            ok, msg, _ = MultimodalModelClient(cfg).test_connection()
            self._test_done.emit(ok, msg)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_test_finished(self, ok: bool, msg: str) -> None:
        self._btn_test.setEnabled(True)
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
