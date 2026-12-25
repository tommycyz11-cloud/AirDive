"""Day 6-7 完整桌面 GUI 客户端入口（零黑框 .py / .pyw 兼容）。

完整闭环：
1. 在创建 QApplication 之前第一时间启用 Per-Monitor DPI Awareness V2。
2. 启动独立纯钩子子进程 SafetyGuardClient（6px 让权 + 双击 Esc + RegisterHotKey 双保险急停）。
3. 接入 AgentOrchestrator（全屏敏感门禁 + 独立 UIA + WinRT OCR + 融合编号/放大精瞄 +
   双层高危闸门 + 高危单次锁 + UI Settle + 语义校验 + JSONL Trace）。
4. 悬浮条自带 ⚙ 模型配置弹窗（一键切换 Kimi / Gemini / DeepSeek / 通义千问 / 自定义），
   输入 demo 仍可 5 秒安全体验视觉演示。
"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import List, Optional, Tuple

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 铁律：必须在创建 QApplication 之前初始化 Per-Monitor DPI Awareness V2
from app.core.dpi import enable_per_monitor_dpi_v2, enum_monitors  # noqa: E402

enable_per_monitor_dpi_v2()

from PySide6.QtCore import QObject, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.agent.model_client import ModelConfig  # noqa: E402
from app.agent.orchestrator import AgentOrchestrator  # noqa: E402
from app.execution.safety_hook_worker import SafetyGuardClient  # noqa: E402
from app.ui.confirm_popup import ConfirmPopup  # noqa: E402
from app.ui.floating_bar import FloatingBar  # noqa: E402
from app.ui.hud_overlay import MultiScreenHudManager  # noqa: E402
from app.ui.settings_dialog import ModelSettingsDialog  # noqa: E402


class UiBridge(QObject):
    """将后台编排器与安全守卫子进程事件安全投递到 Qt 主线程。"""

    emergency_stopped = Signal(dict)
    yielded = Signal(dict)
    agent_state = Signal(str, str)
    agent_highlight = Signal(object, str, str)
    agent_clear_hud = Signal()
    agent_request_confirm = Signal(object, str)
    agent_finished = Signal(bool, str)


class SkydiveDesktopApp(QObject):
    """桌面端完整控制器：串联 UI / HUD / 安全守卫 / 后台 Agent 编排器。"""

    GRACE_PERIOD_MS = 700

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self._app = app
        self._mode: str = "act"
        self._active_state: str = "idle"
        self._in_demo: bool = False
        self._demo_timers: List[QTimer] = []

        self._config_path = str(_PROJECT_ROOT / "config" / "model_config.json")
        self._model_config = ModelConfig.load(self._config_path)

        # 1. 跨线程事件桥
        self._bridge = UiBridge()
        self._bridge.emergency_stopped.connect(self._on_safety_emergency_stop)
        self._bridge.yielded.connect(self._on_safety_yield)
        self._bridge.agent_state.connect(self._on_agent_state)
        self._bridge.agent_highlight.connect(self._on_agent_highlight)
        self._bridge.agent_clear_hud.connect(self._on_agent_clear_hud)
        self._bridge.agent_request_confirm.connect(self._on_agent_request_confirm)
        self._bridge.agent_finished.connect(self._on_agent_finished)

        # 2. 独立纯钩子子进程 + RegisterHotKey
        self._safety = SafetyGuardClient(
            yield_px=6.0,
            on_emergency_stop=lambda msg: self._bridge.emergency_stopped.emit(msg),
            on_yield=lambda msg: self._bridge.yielded.emit(msg),
        )
        self._safety_status = self._safety.start(timeout=3.0)

        # 3. 后台任务编排器
        self._orchestrator = AgentOrchestrator(
            project_root=str(_PROJECT_ROOT),
            model_config=self._model_config,
            safety_guard=self._safety,
            on_state=lambda s, sub: self._bridge.agent_state.emit(s, sub),
            on_highlight=lambda rect, lbl, m: self._bridge.agent_highlight.emit(rect, lbl, m),
            on_clear_hud=lambda: self._bridge.agent_clear_hud.emit(),
            on_request_confirm=lambda rect, desc: self._bridge.agent_request_confirm.emit(rect, desc),
            on_finished=lambda ok, msg: self._bridge.agent_finished.emit(ok, msg),
        )

        # 4. 多屏 HUD + 悬浮胶囊 + 高风险确认弹窗
        self._hud = MultiScreenHudManager()
        self._bar = FloatingBar()
        self._confirm = ConfirmPopup()
        self._settings_dlg: Optional[ModelSettingsDialog] = None

        self._wire_signals()

    def _wire_signals(self) -> None:
        self._bar.command_submitted.connect(self._on_command_submitted)
        self._bar.mode_changed.connect(self._on_mode_changed)
        self._bar.pause_toggled.connect(self._on_pause_toggled)
        self._bar.emergency_stop_clicked.connect(self._on_manual_emergency_stop)
        self._bar.settings_requested.connect(self.open_settings_dialog)
        self._bar.demo_requested.connect(self.start_visual_demo)
        self._bar.exit_requested.connect(self.shutdown)

        self._confirm.approved.connect(self._on_confirm_approved)
        self._confirm.cancelled.connect(self._on_confirm_cancelled)
        self._confirm.manual_done.connect(self._on_confirm_manual_done)

        self._app.aboutToQuit.connect(self._cleanup)

    def launch(self) -> None:
        self._hud.show_all()
        self._bar.show()
        self._bar.raise_()

        hk = self._safety_status.hotkey or "双击 Esc"
        has_key = bool(self._model_config.api_key.strip())
        if has_key:
            tip = f"已就绪（模型：{self._model_config.model} | 急停：{hk} / 双击 Esc）"
        else:
            tip = f"已就绪（急停：{hk} / 双击 Esc）— 点悬浮条 ⚙ 填入 API Key 即可实操，或输入 demo 体验视觉效果"
        self._hud.show_subtitle(tip)
        QTimer.singleShot(5000, self._clear_startup_subtitle)

    def _clear_startup_subtitle(self) -> None:
        if self._active_state == "idle":
            self._hud.show_subtitle("")

    def _set_ui_state(self, state: str, subtitle: Optional[str] = None) -> None:
        self._active_state = state
        self._hud.set_state(state)
        self._bar.set_state(state)
        if subtitle is not None:
            self._hud.show_subtitle(subtitle)

    def _cancel_demo_timers(self) -> None:
        self._in_demo = False
        for t in self._demo_timers:
            t.stop()
            t.deleteLater()
        self._demo_timers.clear()

    def _schedule_demo(self, delay_ms: int, callback) -> None:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        timer.start(delay_ms)
        self._demo_timers.append(timer)

    # ── 模型设置弹窗 ───────────────────────────────────────────────────────

    def open_settings_dialog(self) -> None:
        self._safety.disarm()
        dlg = ModelSettingsDialog(self._model_config, parent=self._bar)
        dlg.config_saved.connect(self._on_model_config_saved)
        self._settings_dlg = dlg
        dlg.exec()
        self._settings_dlg = None

    def _on_model_config_saved(self, cfg: ModelConfig) -> None:
        self._model_config = cfg
        cfg.save(self._config_path)
        self._orchestrator.update_model_config(cfg)
        self._hud.show_subtitle(f"✅ 模型配置已保存：{cfg.provider} / {cfg.model}")

    # ── 悬浮条交互回调 ─────────────────────────────────────────────────────

    def _on_command_submitted(self, text: str) -> None:
        cmd = text.strip()
        if cmd.lower() in ("demo", "演示", "视觉演示"):
            self.start_visual_demo()
            return

        # 若正在运行，直接注入为“中途插话纠偏”
        if self._orchestrator.is_running:
            self._orchestrator.inject_correction(cmd)
            self._hud.show_subtitle(f"💬 已收到插话纠偏：{cmd}")
            return

        # 首次未填 API Key 时，直接弹出图形化配置窗
        if not self._model_config.api_key.strip():
            self._hud.show_subtitle("⚙️ 请先在弹窗中配置 API Key（支持 Kimi / Gemini / DeepSeek）")
            self.open_settings_dialog()
            if not self._model_config.api_key.strip():
                return

        self._cancel_demo_timers()
        self._confirm.hide()
        self._safety.arm(grace_ms=self.GRACE_PERIOD_MS)
        self._orchestrator.start_task(cmd, mode=self._mode, max_steps=15)

    def _on_mode_changed(self, mode: str) -> None:
        self._mode = mode
        self._orchestrator.set_mode(mode)
        label = "🤖 已切换至【代操作】模式" if mode == "act" else "👆 已切换至【仅指引】模式"
        self._hud.show_subtitle(label)

    def _on_pause_toggled(self, paused: bool) -> None:
        if paused:
            self._cancel_demo_timers()
            self._orchestrator.pause()
            self._set_ui_state("paused", "⏸ 已暂停（随时可点击继续或输入纠偏指令）")
        else:
            self._orchestrator.resume(grace_ms=self.GRACE_PERIOD_MS, extend_steps=True)
            self._set_ui_state(
                "acting",
                f"▶ 已恢复执行（已开启 {self.GRACE_PERIOD_MS}ms 手部离开宽限期）",
            )

    def _on_manual_emergency_stop(self) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._orchestrator.stop()
        self._hud.clear()
        self._set_ui_state("stopped", "⏹ 已手动触发急停，所有动作已立即中止并释放键鼠")

    # ── 安全守卫与编排器桥接回调（主线程） ─────────────────────────────────

    def _on_safety_emergency_stop(self, msg: dict) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._orchestrator.stop()
        self._hud.clear()
        src = str(msg.get("source", "hotkey"))
        self._set_ui_state("stopped", f"⏹ 触发系统级急停（来源：{src}），已释放所有修饰键")

    def _on_safety_yield(self, msg: dict) -> None:
        self._cancel_demo_timers()
        self._orchestrator.pause()
        ev = str(msg.get("event", "YIELD"))
        kind = "鼠标移动" if ev == "YIELD_MOUSE" else "键盘输入"
        self._set_ui_state("paused", f"🖐 检测到真人{kind}，已自动让权暂停")

    def _on_agent_state(self, state: str, subtitle: str) -> None:
        self._set_ui_state(state, subtitle)

    def _on_agent_highlight(self, rect_xywh, label: str, mode: str) -> None:
        self._hud.show_highlight(rect_xywh, label, mode=mode)

    def _on_agent_clear_hud(self) -> None:
        self._hud.clear()

    def _on_agent_request_confirm(self, rect_xywh, desc: str) -> None:
        self._confirm.show_for_target(rect_xywh, action_desc=desc)

    def _on_agent_finished(self, ok: bool, msg: str) -> None:
        self._confirm.hide()
        if ok:
            self._set_ui_state("idle", f"✅ {msg}")
        elif self._active_state != "stopped":
            self._set_ui_state("idle", f"ℹ️ {msg}")

    # ── 高风险确认弹窗回调 ─────────────────────────────────────────────────

    def _on_confirm_approved(self) -> None:
        self._safety.grant_grace_period(self.GRACE_PERIOD_MS)
        if self._in_demo:
            self._set_ui_state("acting", f"✅ 已允许本次操作（已触发 {self.GRACE_PERIOD_MS}ms 宽限期，演示即将结束）")
            self._schedule_demo(2000, self._finish_demo)
        else:
            self._orchestrator.resolve_confirm("approve")

    def _on_confirm_manual_done(self) -> None:
        self._safety.grant_grace_period(self.GRACE_PERIOD_MS)
        if self._in_demo:
            self._set_ui_state("acting", f"👍 人工点选完成，继续后续流程（已触发 {self.GRACE_PERIOD_MS}ms 宽限期）")
            self._schedule_demo(2000, self._finish_demo)
        else:
            self._orchestrator.resolve_confirm("manual")

    def _on_confirm_cancelled(self) -> None:
        self._safety.disarm()
        if self._in_demo:
            self._set_ui_state("paused", "↩ 已取消本次高风险操作，可在输入框纠偏")
            self._schedule_demo(2200, self._finish_demo)
        else:
            self._orchestrator.resolve_confirm("cancel")

    # ── 内置 5 秒无点击视觉自演示 ──────────────────────────────────────────

    def _demo_target_rect_virtual(self) -> Tuple[int, int, int, int]:
        mons = enum_monitors()
        primary = next((m for m in mons if m.is_primary), mons[0] if mons else None)
        if primary is None:
            return (640, 320, 260, 76)
        box_w = max(220, int(primary.width * 0.16))
        box_h = max(64, int(primary.height * 0.07))
        vx = primary.left + (primary.width - box_w) // 2
        vy = primary.top + int(primary.height * 0.34)
        return (vx, vy, box_w, box_h)

    def start_visual_demo(self) -> None:
        self._cancel_demo_timers()
        self._in_demo = True
        self._confirm.hide()
        self._bar.hide_demo_hint()

        target_rect = self._demo_target_rect_virtual()
        excluded_ok = all(ov.capture_excluded for ov in self._hud.overlays)
        wda_tag = "WDA_EXCLUDEFROMCAPTURE 已生效" if excluded_ok else "WDA 状态待确认"

        self._set_ui_state("thinking", f"✨ [视觉演示 1/4] 感知多屏物理坐标中…（{wda_tag}，全程不执行真实点击）")

        def _step2() -> None:
            self._set_ui_state("acting", "🤖 [视觉演示 2/4] 代操作模式：翠绿发光边框 + 目标高亮框 + 意图标签")
            self._hud.show_highlight(target_rect, "将点击：示例目标按钮（代操作）", mode="act")

        def _step3() -> None:
            self._set_ui_state("acting", "👆 [视觉演示 3/4] 仅指引模式：白色方向箭头指向目标区域，不接管鼠标")
            self._hud.show_highlight(target_rect, "请点击此处：视觉指引示例", mode="guide")

        def _step4() -> None:
            self._set_ui_state("confirm", "⚠️ [视觉演示 4/4] 高风险动作拦截：请点击弹窗按钮验证 700ms 宽限期闭环")
            self._hud.show_highlight(target_rect, "高风险动作：确认提交 / 发送", mode="act")
            self._confirm.show_for_target(
                target_rect,
                action_desc="演示拦截：即将点击【确认提交】按钮。\n点击“允许本次 (Enter)”将触发 700ms 手部离开宽限期。",
            )

        self._schedule_demo(1300, _step2)
        self._schedule_demo(2700, _step3)
        self._schedule_demo(4100, _step4)

    def _finish_demo(self) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._hud.clear()
        self._set_ui_state("idle", "")

    def shutdown(self) -> None:
        self._cleanup()
        self._app.quit()

    def _cleanup(self) -> None:
        self._cancel_demo_timers()
        self._orchestrator.stop()
        self._confirm.hide()
        self._hud.close_all()
        self._bar.close()
        self._safety.stop()


def main() -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    controller = SkydiveDesktopApp(app)
    controller.launch()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
