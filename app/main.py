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
import os
import sys
import threading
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
from app.execution.win32_input import (  # noqa: E402
    activate_window,
    get_foreground_hwnd,
    get_window_pid,
    has_open_popup_menu,
    is_normal_app_window,
)
from app.ui.confirm_popup import ConfirmPopup  # noqa: E402
from app.ui.hud_overlay import MultiScreenHudManager  # noqa: E402
from app.ui.orb_widget import APP_DISPLAY_NAME, CloseConfirmDialog, OrbAssistantWindow  # noqa: E402
from app.ui.settings_dialog import ModelSettingsDialog  # noqa: E402
from app.voice.voice_session import VoiceSessionManager  # noqa: E402


class UiBridge(QObject):
    """将后台编排器、语音引擎与安全守卫子进程事件安全投递到 Qt 主线程。"""

    emergency_stopped = Signal(dict)
    yielded = Signal(dict)
    agent_state = Signal(str, str)
    agent_highlight = Signal(object, str, str)
    agent_clear_hud = Signal()
    agent_request_confirm = Signal(object, str)
    agent_ask_user = Signal(str)
    agent_dodge_point = Signal(int, int, object)
    agent_cursor_event = Signal(str, int, int, str)
    agent_finished = Signal(bool, str, bool)
    voice_state = Signal(str, str)
    voice_level = Signal(float)
    voice_intent = Signal(str, str, str, str, bool, str)
    voice_mic_changed = Signal(bool)


class SkydiveDesktopApp(QObject):
    """桌面端完整控制器：串联 UI / HUD / 安全守卫 / 后台 Agent 编排器。"""

    GRACE_PERIOD_MS = 700

    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self._app = app
        self._active_state: str = "idle"
        self._in_demo: bool = False
        self._demo_timers: List[QTimer] = []
        self._self_pid: int = os.getpid()
        self._last_external_hwnd: int = 0
        self._fg_tracker = QTimer(self)
        self._fg_tracker.setInterval(250)
        self._fg_tracker.timeout.connect(self._poll_external_foreground)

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
        self._bridge.agent_ask_user.connect(self._on_agent_ask_user)
        self._bridge.agent_dodge_point.connect(self._on_agent_dodge_point)
        self._bridge.agent_cursor_event.connect(self._on_agent_cursor_event)
        self._bridge.agent_finished.connect(self._on_agent_finished)
        self._bridge.voice_state.connect(self._on_voice_state)
        self._bridge.voice_level.connect(self._on_voice_level)
        self._bridge.voice_intent.connect(self._on_voice_intent)
        self._bridge.voice_mic_changed.connect(self._on_voice_mic_changed)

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
            on_ask_user=lambda q: self._bridge.agent_ask_user.emit(q),
            on_dodge_point=self._dodge_point_sync,
            on_cursor_event=lambda k, x, y, lbl: self._bridge.agent_cursor_event.emit(k, x, y, lbl),
            on_finished=lambda ok, msg, is_ans: self._bridge.agent_finished.emit(ok, msg, is_ans),
        )

        # 4. 多屏 HUD + 类 ChatGPT 悬浮光体球 + 高风险确认弹窗
        self._hud = MultiScreenHudManager()
        self._bar = OrbAssistantWindow(speaker_enabled=self._model_config.voice_speaker_enabled)
        self._confirm = ConfirmPopup()
        self._settings_dlg: Optional[ModelSettingsDialog] = None

        # 5. 双引擎实时语音对话控制器（v3.6 本地 CPU SenseVoice-Small 20ms + 随时插话 + 开口预抓屏）
        self._voice = VoiceSessionManager(
            self._model_config,
            on_state=lambda s, m: self._bridge.voice_state.emit(s, m),
            on_level=lambda lv: self._bridge.voice_level.emit(lv),
            on_intent=lambda it, tr, rp, tk, sc, ans: self._bridge.voice_intent.emit(it, tr, rp, tk, sc, ans),
            on_mic_changed=lambda on: self._bridge.voice_mic_changed.emit(on),
            on_prewarm_visual=self._orchestrator.prewarm_client,
            on_speech_start=self._orchestrator.trigger_pre_capture,
            is_keyboard_typing=self._bar.is_keyboard_typing,
            is_waiting_for_answer=lambda: self._orchestrator.is_waiting_for_answer,
            get_task_context=lambda: (
                self._orchestrator.is_running,
                self._orchestrator.is_paused,
                self._orchestrator.current_goal,
                self._orchestrator.last_step_narration,
            ),
        )

        self._wire_signals()

    def _wire_signals(self) -> None:
        self._bar.command_submitted.connect(self._on_command_submitted)
        self._bar.mic_toggled.connect(self._on_mic_toggled)
        self._bar.speaker_toggled.connect(self._on_speaker_toggled)
        self._bar.pause_toggled.connect(self._on_pause_toggled)
        self._bar.emergency_stop_clicked.connect(self._on_manual_emergency_stop)
        self._bar.settings_requested.connect(self.open_settings_dialog)
        self._bar.open_last_report_requested.connect(self._open_latest_report)
        self._bar.close_requested.connect(self._on_close_requested)

        self._confirm.approved.connect(self._on_confirm_approved)
        self._confirm.cancelled.connect(self._on_confirm_cancelled)
        self._confirm.manual_done.connect(self._on_confirm_manual_done)

        self._app.aboutToQuit.connect(self._cleanup)

    def launch(self) -> None:
        self._hud.show_all()
        self._bar.show()
        self._bar.raise_()
        self._fg_tracker.start()

        hk = self._safety_status.hotkey or "双击 Esc"
        has_key = bool(self._model_config.api_key.strip())
        if has_key:
            p_tag = (
                f" · 思考:{self._model_config.planner_provider}"
                if self._model_config.planner_enabled and self._model_config.planner_provider not in ("", "same")
                else ""
            )
            asr_tag = " · 本地20ms语音" if self._voice.has_local_asr else ""
            tip = f"v3.6 全双工就绪{asr_tag}{p_tag} · 单击开麦 · 长按打字（急停：{hk}）"
        else:
            tip = "v3.6 已就绪 · 长按光球点右下 ⚙ 配 Key"
        self._bar.show_action_status("idle", tip, auto_hide_ms=5500)
        # 客户端启动即静默预加载本地 SenseVoice-Small int8 + 预热视觉连接池（首次开麦零等待）
        self._voice.preload_local_asr()
        if has_key:
            threading.Thread(target=self._orchestrator.prewarm_client, daemon=True, name="startup_prewarm").start()

    def _poll_external_foreground(self) -> None:
        """每 250ms 轻量记录最近一次活跃的外部常规应用窗口，方便提交指令或点确认后秒还焦点。"""
        fg = get_foreground_hwnd()
        if not fg or get_window_pid(fg) == self._self_pid:
            return
        if is_normal_app_window(fg):
            self._last_external_hwnd = fg

    def _restore_external_focus(self) -> bool:
        """若当前前台仍停留在悬浮条/确认窗（pythonw），自动把焦点还给用户刚在操作的外部窗口。

        注意：若桌面正开着右键菜单/级联子菜单，绝不抢夺焦点以免把右键菜单误关！
        """
        fg = get_foreground_hwnd()
        if fg and get_window_pid(fg) != self._self_pid:
            return False
        if has_open_popup_menu(exclude_pid=self._self_pid):
            return False
        target = self._last_external_hwnd
        if target and is_normal_app_window(target):
            return activate_window(target, wait_ms=40)
        return False

    def _clear_startup_subtitle(self) -> None:
        if self._active_state == "idle":
            self._hud.show_subtitle("")

    def _set_ui_state(self, state: str, subtitle: Optional[str] = None) -> None:
        self._active_state = state
        self._hud.set_state(state)
        is_op = self._orchestrator.is_running and state in ("thinking", "acting", "paused", "confirm")
        self._bar.set_state(state, ai_operating=is_op)
        if subtitle is not None:
            # 实时进度直接呈现在光体球正下方（清晰告知正在做什么，不堆在底部遥远角落）
            auto_ms = 5500 if state in ("idle", "stopped") else 0
            self._bar.show_action_status(state, subtitle, auto_hide_ms=auto_ms)
            self._hud.show_subtitle("")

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
        self._voice.update_model_config(cfg)
        self._bar.show_action_status(
            "idle", f"✅ 配置已保存：{cfg.provider}/{cfg.model}", auto_hide_ms=4000
        )

    # ── 光体球语音 / 声音 / 报告交互回调 ───────────────────────────────────

    def _on_mic_toggled(self) -> None:
        self._voice.toggle_mic()

    def _on_speaker_toggled(self, enabled: bool) -> None:
        self._voice.set_speaker_enabled(enabled)
        self._model_config.voice_speaker_enabled = bool(enabled)
        self._model_config.save(self._config_path)
        self._bar.show_action_status("idle", "🔊 AI 语音播报已开启" if enabled else "🔇 AI 已静音（仅文字）", auto_hide_ms=2600)

    def _on_voice_mic_changed(self, active: bool) -> None:
        self._bar.set_mic_active(active)
        if not active and not self._orchestrator.is_running:
            self._bar.show_action_status("idle", "🎙 麦克风已关闭", auto_hide_ms=2400)

    def _on_voice_level(self, level: float) -> None:
        self._bar.set_audio_level(level)

    def _on_voice_state(self, state: str, msg: str) -> None:
        # 桌面任务执行中时不让语音 idle/listening 覆盖光球的绿色执行态；纯对话绝不浮现“暂停/急停”条
        if not self._orchestrator.is_running:
            self._bar.set_state(state, ai_operating=False)
        elif state == "speaking":
            self._bar.set_state("speaking", ai_operating=True)
        if msg:
            auto_ms = 4000 if state in ("idle", "listening") else 0
            self._bar.show_action_status(state, msg, auto_hide_ms=auto_ms)

    def _on_voice_intent(
        self,
        intent: str,
        transcript: str,
        reply: str,
        task_text: str,
        show_card: bool,
        answer_text: str,
    ) -> None:
        """Skydive 总指挥路由：支持真问答接回、三分类中途纠偏（REFINE/UNDO/REPLACE_GOAL）与问答卡片。"""
        if intent == "stop":
            self._on_manual_emergency_stop()
            return

        # 优先拦截：若后台正挂起在 ask_user 真问答态，用户任何开口回复都直接作为答案接回原任务！
        if self._orchestrator.is_running and self._orchestrator.is_waiting_for_answer:
            ans_txt = (transcript or task_text).strip()
            if ans_txt:
                self._bar.hide_answer_card()
                res = self._orchestrator.inject_correction(ans_txt, source="voice", grace_ms=self.GRACE_PERIOD_MS)
                if res == "stopped":
                    self._on_manual_emergency_stop()
                else:
                    self._set_ui_state("thinking", f"💬 收到回答「{ans_txt[:20]}」→ 继续执行")
                return

        if intent == "chat":
            if show_card and answer_text:
                self._bar.show_answer_card("💬 回答", answer_text)
            if reply:
                self._bar.show_action_status("speaking", f"💬 {reply[:34]}", auto_hide_ms=5000)
            return
        if intent == "steer":
            if self._orchestrator.is_running:
                res = self._orchestrator.inject_correction(
                    task_text or transcript,
                    source="voice",
                    grace_ms=self.GRACE_PERIOD_MS,
                    hint_steer_type=self._voice.last_steer_type,
                )
                if res == "stopped":
                    self._on_manual_emergency_stop()
                elif res == "replace_goal":
                    self._set_ui_state("thinking", f"🔄 已切换新目标：{(task_text or transcript)[:22]}")
                elif res == "undo":
                    self._set_ui_state("thinking", f"↩ 正在回退修正：{(transcript or task_text)[:20]}")
                else:
                    heard = (transcript or task_text)[:20]
                    self._set_ui_state("thinking", f"🎙 听到「{heard}」→ 正在调整")
                return
            intent = "run_task"

        if intent == "run_task" and task_text.strip():
            if self._orchestrator.is_running:
                res = self._orchestrator.inject_correction(
                    task_text,
                    source="voice",
                    grace_ms=self.GRACE_PERIOD_MS,
                    hint_steer_type=self._voice.last_steer_type,
                )
                if res == "replace_goal":
                    self._set_ui_state("thinking", f"🔄 已切换新目标：{task_text[:22]}")
                else:
                    heard = (transcript or task_text)[:20]
                    self._set_ui_state("thinking", f"🎙 听到「{heard}」→ 已追加")
                return
            self._cancel_demo_timers()
            self._confirm.hide()
            self._safety.arm(grace_ms=self.GRACE_PERIOD_MS)
            heard = (transcript or task_text)[:22]
            self._set_ui_state("thinking", f"🎙 听到「{heard}」→ 开始执行")
            self._orchestrator.start_task(task_text.strip(), max_steps=30)

    def _open_latest_report(self) -> None:
        trace_dir = _PROJECT_ROOT / "trace"
        if not trace_dir.exists():
            self._bar.show_action_status("idle", "暂无诊断报告记录", auto_hide_ms=3000)
            return
        reports = sorted(trace_dir.glob("*/report.html"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not reports:
            self._bar.show_action_status("idle", "暂无可视化诊断报告", auto_hide_ms=3000)
            return
        try:
            os.startfile(str(reports[0]))
        except Exception as e:
            self._bar.show_action_status("stopped", f"打开报告失败：{e}", auto_hide_ms=4000)

    # ── 悬浮条交互回调 ─────────────────────────────────────────────────────

    def _on_command_submitted(self, text: str) -> None:
        cmd = text.strip()
        if cmd.lower() in ("demo", "演示", "视觉演示"):
            self.start_visual_demo()
            return

        # 若正在运行、暂停或等待 ask_user 回答，统一走三分类路由器并归还焦点
        if self._orchestrator.is_running:
            self._restore_external_focus()
            res = self._orchestrator.inject_correction(cmd, source="keyboard", grace_ms=self.GRACE_PERIOD_MS)
            if res == "stopped":
                self._hud.clear()
                self._set_ui_state("stopped", "⏹ 已收到语音/文字停止指令，任务立即中止")
            elif res == "answered":
                self._bar.hide_answer_card()
                self._set_ui_state("thinking", f"💬 已收到您的回答，继续执行：{cmd[:22]}")
            elif res == "replace_goal":
                self._set_ui_state("thinking", f"🔄 已切换全新目标：{cmd[:24]}")
            elif res == "undo":
                self._set_ui_state("thinking", f"↩ 已收到回退修正：{cmd[:24]}")
            else:
                self._set_ui_state("thinking", f"💬 已收到插话纠偏，正在调整：{cmd[:24]}")
            return

        # 首次未填 API Key 时，直接弹出图形化配置窗
        if not self._model_config.api_key.strip():
            self._bar.show_action_status("idle", "⚙️ 请先在弹窗中配置 API Key", auto_hide_ms=4000)
            self.open_settings_dialog()
            if not self._model_config.api_key.strip():
                return

        self._cancel_demo_timers()
        self._confirm.hide()
        self._restore_external_focus()
        self._safety.arm(grace_ms=self.GRACE_PERIOD_MS)
        self._orchestrator.start_task(cmd, max_steps=30)

    def _on_pause_toggled(self, paused: bool) -> None:
        if paused:
            self._cancel_demo_timers()
            self._orchestrator.pause()
            self._set_ui_state("paused", "⏸ 已暂停（随时可点击继续或输入纠偏指令）")
        else:
            self._restore_external_focus()
            self._orchestrator.resume(grace_ms=self.GRACE_PERIOD_MS, extend_steps=True)
            self._set_ui_state(
                "acting",
                f"▶ 已恢复执行（已开启 {self.GRACE_PERIOD_MS}ms 手部离开宽限期）",
            )

    def _on_manual_emergency_stop(self) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._voice.stop_speaking()
        self._orchestrator.stop()
        self._hud.clear()
        self._set_ui_state("stopped", "⏹ 已手动触发急停，所有动作已立即中止并释放键鼠")

    # ── 安全守卫与编排器桥接回调（主线程） ─────────────────────────────────

    def _on_safety_emergency_stop(self, msg: dict) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._voice.stop_speaking()
        self._orchestrator.stop()
        self._hud.clear()
        src = str(msg.get("source", "hotkey"))
        self._set_ui_state("stopped", f"⏹ 触发系统级急停（来源：{src}），已释放所有修饰键")

    def _on_safety_yield(self, msg: dict) -> None:
        self._cancel_demo_timers()
        self._orchestrator.pause()
        self._hud.hide_ai_cursor()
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

    def _on_agent_ask_user(self, question: str) -> None:
        self._bar.show_answer_card("🙋 需要您确认（可直接开口或打字回答）", question)
        if self._voice.is_speaker_enabled and question:
            self._voice.speak(question[:70])

    def _dodge_point_sync(self, vx: int, vy: int) -> None:
        evt = threading.Event()
        self._bridge.agent_dodge_point.emit(vx, vy, evt)
        evt.wait(timeout=0.12)

    def _on_agent_dodge_point(self, vx: int, vy: int, evt) -> None:
        try:
            self._bar.dodge_point_virtual(vx, vy)
        finally:
            if evt is not None:
                evt.set()

    def _on_agent_cursor_event(self, kind: str, vx: int, vy: int, label: str) -> None:
        if kind == "hide":
            self._hud.hide_ai_cursor()
        else:
            self._hud.update_ai_cursor(vx, vy, label=label, kind=kind)

    def _on_agent_finished(self, ok: bool, msg: str, is_answer: bool) -> None:
        self._confirm.hide()
        self._hud.hide_ai_cursor()
        if ok:
            self._set_ui_state("idle", f"✅ {msg[:36]}")
            if is_answer and msg:
                self._bar.show_answer_card("📋 查询结果", msg)
            if self._voice.is_speaker_enabled and msg:
                # 播报保持精炼（<=42字），减少冗长占麦并支持随时插话打断
                self._voice.speak(msg[:42])
        elif self._active_state != "stopped":
            self._set_ui_state("idle", f"ℹ️ {msg[:36]}")

    # ── 高风险确认弹窗回调 ─────────────────────────────────────────────────

    def _on_confirm_approved(self) -> None:
        self._restore_external_focus()
        self._safety.grant_grace_period(self.GRACE_PERIOD_MS)
        if self._in_demo:
            self._set_ui_state("acting", f"✅ 已允许本次操作（已触发 {self.GRACE_PERIOD_MS}ms 宽限期，演示即将结束）")
            self._schedule_demo(2000, self._finish_demo)
        else:
            self._orchestrator.resolve_confirm("approve")

    def _on_confirm_manual_done(self) -> None:
        self._restore_external_focus()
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

        target_rect = self._demo_target_rect_virtual()
        cx = target_rect[0] + target_rect[2] // 2
        cy = target_rect[1] + target_rect[3] // 2
        excluded_ok = all(ov.capture_excluded for ov in self._hud.overlays)
        wda_tag = "防自拍生效" if excluded_ok else "WDA 待确认"

        self._set_ui_state("thinking", f"✨ [演示 1/3] 感知画面中（{wda_tag}）")

        def _step2() -> None:
            self._set_ui_state("acting", "🖱 [演示 2/3] 大号发光 AI 光标滑行并点击")
            self._hud.show_highlight(target_rect, "示例目标按钮", mode="act")
            self._hud.update_ai_cursor(cx - 120, cy + 50, label="滑向目标", kind="move")
            self._hud.update_ai_cursor(cx - 50, cy + 18, label="滑向目标", kind="move")
            self._hud.update_ai_cursor(cx, cy, label="点击示例目标", kind="click")

        def _step3() -> None:
            self._set_ui_state("acting", "⌨ [演示 3/3] 正在输入文字并展示独立问答框")
            self._hud.update_ai_cursor(cx, cy, label="输入：你好 Skydive", kind="typing")
            self._bar.show_answer_card("💬 独立问答演示", "所有提问与查询结果都会在这里以独立可复制文字框清晰呈现。")

        def _step4() -> None:
            self._bar.hide_answer_card()
            self._set_ui_state("idle", "✅ 视觉演示完成")
            self._finish_demo()

        self._schedule_demo(1100, _step2)
        self._schedule_demo(2400, _step3)
        self._schedule_demo(4400, _step4)

    def _finish_demo(self) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._hud.clear()
        self._set_ui_state("idle", "")

    def _on_close_requested(self) -> None:
        """点右下角关闭键：未勾选“下次不再提示”时弹出确认关闭窗，勾选则记忆并直接关闭。"""
        if self._model_config.skip_close_confirm:
            self.shutdown()
            return
        dlg = CloseConfirmDialog(app_name=APP_DISPLAY_NAME, parent=self._bar)
        if dlg.exec() == CloseConfirmDialog.DialogCode.Accepted:
            if dlg.skip_next_time:
                self._model_config.skip_close_confirm = True
                self._model_config.save(self._config_path)
            self.shutdown()

    def shutdown(self) -> None:
        self._cleanup()
        self._app.quit()

    def _cleanup(self) -> None:
        self._fg_tracker.stop()
        self._cancel_demo_timers()
        self._voice.shutdown()
        self._orchestrator.stop(wait=True, timeout=2.5)
        self._orchestrator.shutdown_pool()
        self._confirm.hide()
        self._hud.close_all()
        self._bar.close()
        self._safety.stop()


_SINGLE_INSTANCE_MUTEX_HANDLE = None
_MUTEX_NAME = "Local\\SkydiveDesktopAgent_SingleInstance_v1"


def acquire_single_instance_lock() -> bool:
    """Windows 单实例互斥锁：防止误双击两次开出重复悬浮条与热键冲突。

    若已有实例运行，自动唤醒原悬浮条到前台并返回 False。
    """
    global _SINGLE_INSTANCE_MUTEX_HANDLE
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    err = ctypes.get_last_error()
    if err == 183:  # ERROR_ALREADY_EXISTS
        if handle:
            kernel32.CloseHandle(handle)
        existing_hwnd = user32.FindWindowW(None, "SkydiveDesktopFloatingBar")
        if existing_hwnd:
            user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(existing_hwnd)
        return False
    _SINGLE_INSTANCE_MUTEX_HANDLE = handle
    return True


def main() -> int:
    try:
        if not acquire_single_instance_lock():
            return 0

        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
        app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)

        controller = SkydiveDesktopApp(app)
        controller.launch()
        return app.exec()
    except Exception:
        import ctypes
        import traceback

        err = traceback.format_exc()
        try:
            log_path = _PROJECT_ROOT / "startup_error.log"
            log_path.write_text(err, encoding="utf-8")
        except Exception:
            pass
        ctypes.windll.user32.MessageBoxW(
            None,
            f"启动失败，错误已保存到 startup_error.log：\n\n{err[-1200:]}",
            "Skydive 客户端启动错误",
            0x10,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
