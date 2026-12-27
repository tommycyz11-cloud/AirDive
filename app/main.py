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

if getattr(sys, "frozen", False):
    _PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    _PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# 铁律：必须在创建 QApplication 之前初始化 Per-Monitor DPI Awareness V2
from app.core.dpi import enable_per_monitor_dpi_v2, enum_monitors  # noqa: E402

enable_per_monitor_dpi_v2()

from PySide6.QtCore import QObject, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap, QRadialGradient  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon  # noqa: E402

from app.agent.model_client import ModelConfig, strip_model_display  # noqa: E402
from app.agent.orchestrator import AgentOrchestrator  # noqa: E402
from app.execution.safety_hook_worker import SafetyGuardClient  # noqa: E402
from app.execution.win32_input import (  # noqa: E402
    activate_window,
    get_foreground_hwnd,
    get_window_pid,
    has_open_popup_menu,
    is_normal_app_window,
)
from app.perception.capture import enum_visible_windows  # noqa: E402
from app.ui.confirm_popup import ConfirmPopup  # noqa: E402
from app.ui.hud_overlay import MultiScreenHudManager  # noqa: E402
from app.ui.icons import get_icon  # noqa: E402
from app.ui.ink_mist_orb import InkMistOrbEngine  # noqa: E402
from app.ui.orb_widget import APP_DISPLAY_NAME, CloseConfirmDialog, OrbAssistantWindow  # noqa: E402
from app.ui.onboarding import OnboardingWizardWindow  # noqa: E402
from app.ui.region_selector import RegionSelectorOverlay  # noqa: E402
from app.ui.settings_dialog import ModelSettingsDialog  # noqa: E402
from app.ui.theme import build_theme_palette, resolve_ui_lang, tr  # noqa: E402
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

        # 4. 多屏 HUD + 类 ChatGPT 悬浮光体球 + 高风险确认弹窗 + 系统托盘常驻入口（绝不丢球/成僵尸进程）
        self._hud = MultiScreenHudManager()
        self._region_selector = RegionSelectorOverlay()
        self._focus_region: Optional[Tuple[Tuple[int, int, int, int], object]] = None
        self._bar = OrbAssistantWindow(speaker_enabled=self._model_config.voice_speaker_enabled)
        self._apply_appearance_from_config(self._model_config)
        self._confirm = ConfirmPopup()
        self._settings_dlg: Optional[ModelSettingsDialog] = None
        self._onboarding_dlg: Optional[OnboardingWizardWindow] = None
        self._tray: Optional[QSystemTrayIcon] = self._build_tray_icon()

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
            has_focus_region=lambda: self._focus_region is not None,
            get_task_context=lambda: (
                self._orchestrator.is_running,
                self._orchestrator.is_paused,
                self._orchestrator.current_goal,
                self._orchestrator.last_step_narration,
                self._orchestrator.is_physically_acting,
            ),
            get_screen_context=self._get_voice_screen_context,
        )

        self._wire_signals()

    def _build_tray_icon(self) -> Optional[QSystemTrayIcon]:
        """在 Windows 右下角系统托盘创建单色墨雾球图标与 Lucide 矢量菜单（零 Emoji，绝不成僵尸后台）。"""
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return None
            img, _ = InkMistOrbEngine(resolution=64).step(0.033, "idle", 0.0)
            pix = QPixmap.fromImage(img)

            tray = QSystemTrayIcon(QIcon(pix), self._app)
            tray.setToolTip(f"{APP_DISPLAY_NAME}（点击唤回墨雾球 · 右键菜单）")
            menu = QMenu()
            menu.setStyleSheet(
                """
                QMenu {
                    background-color: #FFFFFF;
                    color: #111111;
                    border: 1px solid rgba(0, 0, 0, 0.10);
                    border-radius: 10px;
                    padding: 4px;
                    font-family: 'Microsoft YaHei UI', 'Segoe UI';
                    font-size: 12px;
                }
                QMenu::item { padding: 6px 14px; border-radius: 7px; }
                QMenu::item:selected { background-color: #F4F4F5; color: #111111; }
                """
            )
            act_show = QAction(get_icon("crosshair", "#111111", 14), "唤回墨雾球到屏幕居中", menu)
            act_show.triggered.connect(self._bar.recenter_on_primary_screen)
            menu.addAction(act_show)

            act_stop = QAction(get_icon("square", "#111111", 14), "紧急停止当前任务", menu)
            act_stop.triggered.connect(self._on_manual_emergency_stop)
            menu.addAction(act_stop)

            act_cfg = QAction(get_icon("settings", "#111111", 14), "模型与语音设置", menu)
            act_cfg.triggered.connect(self.open_settings_dialog)
            menu.addAction(act_cfg)

            menu.addSeparator()
            act_quit = QAction(get_icon("x", "#111111", 14), f"彻底退出 {APP_DISPLAY_NAME}", menu)
            act_quit.triggered.connect(self.shutdown)
            menu.addAction(act_quit)

            tray.setContextMenu(menu)
            tray.activated.connect(
                lambda reason: self._bar.recenter_on_primary_screen()
                if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick)
                else None
            )
            tray.show()
            return tray
        except Exception:
            return None

    def _wire_signals(self) -> None:
        self._bar.command_submitted.connect(self._on_command_submitted)
        self._bar.mic_toggled.connect(self._on_mic_toggled)
        self._bar.speaker_toggled.connect(self._on_speaker_toggled)
        self._bar.pause_toggled.connect(self._on_pause_toggled)
        self._bar.resume_requested.connect(self._on_resume_requested)
        self._bar.select_region_requested.connect(self._on_select_region_requested)
        self._bar.clear_region_requested.connect(self._clear_focus_region)
        self._bar.emergency_stop_clicked.connect(self._on_manual_emergency_stop)
        self._region_selector.region_selected.connect(self._on_region_selected)
        self._region_selector.selection_cancelled.connect(self._on_region_cancelled)
        self._bar.settings_requested.connect(self.open_settings_dialog)
        self._bar.open_last_report_requested.connect(self._open_latest_report)
        self._bar.close_requested.connect(self._on_close_requested)

        self._confirm.approved.connect(self._on_confirm_approved)
        self._confirm.cancelled.connect(self._on_confirm_cancelled)
        self._confirm.manual_done.connect(self._on_confirm_manual_done)

        self._app.aboutToQuit.connect(self._cleanup)

    def launch(self, *, skip_first_run_onboarding: bool = False) -> None:
        self._hud.show_all()
        self._fg_tracker.start()

        has_key = bool(self._model_config.api_key.strip())
        # 客户端启动即静默预加载本地 SenseVoice-Small int8 + 预热视觉连接池（首次开麦零等待）
        self._voice.preload_local_asr()
        if has_key:
            threading.Thread(target=self._orchestrator.prewarm_client, daemon=True, name="startup_prewarm").start()

        # 首次启动（面向打包 exe 分发）：进入 3 屏交互式动画引导，完成后小球出现在上方并跳转完整设置页面
        if (not skip_first_run_onboarding) and (not self._model_config.onboarding_completed):
            self.open_onboarding_wizard()
            # 趁用户看第 1 屏动画引导时后台静默预建设置中心，引导结束点「下一步」即可 0ms 秒弹 macOS 动画！
            QTimer.singleShot(700, self._prewarm_settings_window)
            return

        # 每次启动统一默认定位在屏幕正上方中间（紧贴摄像头下方）
        self._bar.position_top_center()
        ui_lang = resolve_ui_lang(self._model_config.ui_language)
        model_disp = strip_model_display(self._model_config.model)
        is_local_ep = self._model_config.base_url.strip().startswith(("http://127.0.0.1", "http://localhost"))
        if (has_key or is_local_ep) and model_disp:
            tip = f"Ready ({model_disp})" if ui_lang == "en" else f"已就绪（{model_disp}）"
        else:
            tip = "Ready (No Model)" if ui_lang == "en" else "已就绪（未配置模型）"
        self._bar.show_action_status("ready", tip, auto_hide_ms=4500)
        # 空闲 500ms 后后台静默预热常驻控制中心与统计数据，点齿轮时 <15ms 秒弹 macOS 弹性打开动画！
        QTimer.singleShot(500, self._prewarm_settings_window)

    def open_onboarding_wizard(self) -> None:
        if self._onboarding_dlg is not None and self._onboarding_dlg.isVisible():
            self._onboarding_dlg.raise_()
            self._onboarding_dlg.activateWindow()
            return
        wiz = OnboardingWizardWindow(self._model_config, parent=None)
        wiz.onboarding_completed.connect(self._on_onboarding_completed)
        wiz.finished.connect(self._on_onboarding_closed)
        self._onboarding_dlg = wiz
        wiz.show()
        wiz.raise_()
        wiz.activateWindow()

    def _on_onboarding_completed(self, cfg: ModelConfig) -> None:
        self._model_config = cfg
        cfg.onboarding_completed = True
        cfg.save(self._config_path)
        self._orchestrator.update_model_config(cfg)
        self._voice.update_model_config(cfg)
        self._apply_appearance_from_config(cfg)
        # 引导结束：墨雾小球出现在屏幕上方待命，同时丝滑打开完整控制中心设置页面
        self._bar.position_top_center()
        QTimer.singleShot(140, self.open_settings_dialog)

    def _on_onboarding_closed(self, _res: int = 0) -> None:
        self._onboarding_dlg = None
        if not self._bar.isVisible():
            self._bar.position_top_center()

    def _on_replay_onboarding(self) -> None:
        if self._settings_dlg is not None:
            try:
                self._settings_dlg.close()
            except Exception:
                pass
        self.open_onboarding_wizard()

    def _get_voice_screen_context(self) -> Tuple[str, str, str]:
        """供语音引擎做 0ms 上下文同音纠错：返回 (当前外部前台进程, 前台标题, 跨任务记忆简摘)。"""
        from app.agent.verifier import _read_foreground_info

        try:
            _hwnd, title, proc, _rect = _read_foreground_info()
            if proc.lower() in ("python.exe", "pythonw.exe") and self._last_external_hwnd:
                import ctypes

                ln = ctypes.windll.user32.GetWindowTextLengthW(self._last_external_hwnd)
                if ln > 0:
                    buf = ctypes.create_unicode_buffer(ln + 1)
                    ctypes.windll.user32.GetWindowTextW(self._last_external_hwnd, buf, ln + 1)
                    title = buf.value
            mem_hint = self._orchestrator.memory.to_compact_index_block(max_facts=3, max_pages=2)
            return proc, title, mem_hint
        except Exception:
            return "", "", ""

    def _poll_external_foreground(self) -> None:
        """每 250ms 轻量记录最近一次活跃的外部常规应用窗口，方便提交指令或点确认后秒还焦点。"""
        fg = get_foreground_hwnd()
        if not fg or get_window_pid(fg) == self._self_pid:
            return
        if is_normal_app_window(fg):
            self._last_external_hwnd = fg

    def _restore_external_focus(self) -> bool:
        """若当前前台仍停留在悬浮条/确认窗（pythonw），自动把焦点还给用户刚在操作的外部窗口。

        v3.17 增强：若长时间空闲或刚关闭设置导致 `_last_external_hwnd` 失效/为空，
        自动按真实 Z-Order 查找最顶层可见的常规外部应用窗口（如画图/Chrome）并归还焦点，
        彻底根治语音启动时前台停在 SkydiveDesktopFloatingBar 导致快捷键打空、画图模式未激活与桌面红框叠加！
        """
        fg = get_foreground_hwnd()
        if fg and get_window_pid(fg) != self._self_pid:
            return False
        if has_open_popup_menu(exclude_pid=self._self_pid):
            return False
        target = self._last_external_hwnd
        if target and is_normal_app_window(target):
            return activate_window(target, wait_ms=45)
        try:
            for win in enum_visible_windows(exclude_own_pid=True, include_untitled=False):
                if (win.title or "").strip().lower() == "program manager":
                    continue
                if (win.rect[2] - win.rect[0]) < 240 or (win.rect[3] - win.rect[1]) < 160:
                    continue
                if is_normal_app_window(win.hwnd):
                    self._last_external_hwnd = win.hwnd
                    return activate_window(win.hwnd, wait_ms=45)
        except Exception:
            pass
        return False

    def _clear_startup_subtitle(self) -> None:
        if self._active_state == "idle":
            self._hud.show_subtitle("")

    def _set_ui_state(self, state: str, subtitle: Optional[str] = None) -> None:
        self._active_state = state
        is_op = self._orchestrator.is_running and state in ("thinking", "acting", "paused", "confirm", "reconnecting")
        # 全屏光晕严格遵循：仅执行桌面任务时柔和浅蓝光晕，急停时红色光晕，无任务/暂停/纯聊天时屏幕彻底干净！
        if state == "stopped":
            hud_st = "stopped"
        elif self._orchestrator.is_running and state in ("thinking", "acting", "confirm", "reconnecting"):
            hud_st = "acting"
        else:
            hud_st = "idle"
        self._hud.set_state(hud_st)
        orb_st = "thinking" if state == "reconnecting" else ("stopped" if state == "error" else state)
        self._bar.set_state(orb_st, ai_operating=is_op)
        if subtitle is not None:
            auto_ms = 5500 if state in ("idle", "stopped", "error", "reconnecting") else 0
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

    # ── 完整客户端控制中心页面（非模态正常桌面窗口） ────────────────────────

    def _apply_appearance_from_config(self, cfg: ModelConfig) -> None:
        pal = build_theme_palette(
            theme_bg=cfg.theme_bg,
            theme_fg=cfg.theme_fg,
            theme_accent=cfg.theme_accent,
            theme_contrast=cfg.theme_contrast,
            ui_font_family=cfg.ui_font_family,
            ui_font_size=cfg.ui_font_size,
        )
        self._bar.apply_appearance(pal, cfg.ui_language)

    def _prewarm_settings_window(self) -> None:
        """后台静默预建并缓存控制中心实例（常驻隐藏，关闭不销毁），彻底消除打开设置等待数秒的卡顿。"""
        if self._settings_dlg is not None:
            return
        dlg = ModelSettingsDialog(
            self._model_config,
            parent=None,
            project_root=str(_PROJECT_ROOT),
            on_preview_voice=self._voice.preview_tts_voice,
            on_stop_preview_voice=self._voice.stop_preview_tts,
        )
        dlg._keep_cached_on_close = True
        dlg.config_saved.connect(self._on_model_config_saved)
        dlg.appearance_changed.connect(self._apply_appearance_from_config)
        dlg.replay_onboarding_requested.connect(self._on_replay_onboarding)
        dlg.ensurePolished()
        dlg.prewarm_background_data()
        self._settings_dlg = dlg

    def open_settings_dialog(self) -> None:
        self._safety.disarm()
        anchor = self._bar.get_settings_anchor_global() if self._bar.isVisible() else None
        if self._settings_dlg is None:
            self._prewarm_settings_window()
        dlg = self._settings_dlg
        assert dlg is not None
        if dlg.isVisible():
            dlg.showNormal()
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg.sync_from_config(self._model_config)
        dlg.show_with_macos_animation(origin_global=anchor)

    def _on_model_config_saved(self, cfg: ModelConfig) -> None:
        self._model_config = cfg
        cfg.save(self._config_path)
        self._orchestrator.update_model_config(cfg)
        self._voice.update_model_config(cfg)
        self._bar.set_speaker_enabled(bool(cfg.voice_speaker_enabled))
        self._apply_appearance_from_config(cfg)
        self._bar.show_action_status(
            "idle", f"配置已更新：{cfg.provider}/{cfg.model}", auto_hide_ms=3200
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
        # 桌面任务执行中时不让语音 idle/listening 覆盖光球执行态；纯对话不浮现“暂停/急停”条
        orb_st = "thinking" if state == "reconnecting" else ("stopped" if state == "error" else state)
        if not self._orchestrator.is_running:
            self._bar.set_state(orb_st, ai_operating=False)
        elif state == "speaking":
            self._bar.set_state("speaking", ai_operating=True)
        if msg:
            auto_ms = (
                5000
                if state in ("reconnecting", "error")
                else (3200 if state in ("idle", "listening") else 0)
            )
            self._bar.show_action_status(state, msg, auto_hide_ms=auto_ms)
        elif state in ("idle", "listening") and not self._orchestrator.is_running:
            self._bar.show_action_status(state, "", auto_hide_ms=0)

    def _on_voice_intent(
        self,
        intent: str,
        transcript: str,
        reply: str,
        task_text: str,
        show_card: bool,
        answer_text: str,
    ) -> None:
        """Skydive 总指挥路由：支持自退出、真问答接回、三分类中途纠偏（REFINE/UNDO/REPLACE_GOAL）与按需文字框。"""
        if intent == "quit_app":
            self._cancel_demo_timers()
            self._confirm.hide()
            self._orchestrator.stop()
            self._hud.clear()
            QTimer.singleShot(120, self.shutdown)
            return

        if intent == "stop":
            self._on_manual_emergency_stop()
            return

        # 优先拦截：若后台正挂起在 ask_user 真问答态，用户任何开口回复都直接作为答案接回原任务！
        if self._orchestrator.is_running and self._orchestrator.is_waiting_for_answer:
            ans_txt = (transcript or task_text).strip()
            if ans_txt:
                self._bar.hide_answer_card()
                self._restore_external_focus()
                res = self._orchestrator.inject_correction(ans_txt, source="voice", grace_ms=self.GRACE_PERIOD_MS)
                if res == "stopped":
                    self._on_manual_emergency_stop()
                else:
                    self._set_ui_state("thinking", "Thinking...")
                return

        if intent == "chat":
            if show_card and answer_text:
                self._bar.show_answer_card("", answer_text)
            if transcript:
                self._bar.show_action_status("listening", transcript[:30], auto_hide_ms=2600)
            return
        if intent == "steer":
            if self._orchestrator.is_running:
                self._restore_external_focus()
                res = self._orchestrator.inject_correction(
                    task_text or transcript,
                    source="voice",
                    grace_ms=self.GRACE_PERIOD_MS,
                    hint_steer_type=self._voice.last_steer_type,
                )
                if res == "stopped":
                    self._on_manual_emergency_stop()
                else:
                    self._set_ui_state("thinking", "Thinking...")
                return
            intent = "run_task"

        if intent == "run_task" and task_text.strip():
            if self._orchestrator.is_running:
                self._restore_external_focus()
                self._orchestrator.inject_correction(
                    task_text,
                    source="voice",
                    grace_ms=self.GRACE_PERIOD_MS,
                    hint_steer_type=self._voice.last_steer_type,
                )
                self._set_ui_state("thinking", "Thinking...")
                return
            self._cancel_demo_timers()
            self._confirm.hide()
            self._bar.set_resume_available(False)
            focus_payload = self._consume_focus_region_for_task()
            self._restore_external_focus()
            self._safety.arm(grace_ms=self.GRACE_PERIOD_MS)
            self._set_ui_state("thinking", "Thinking...")
            self._orchestrator.start_task(task_text.strip(), max_steps=30, focus_region=focus_payload)

    # ── 右键圆球「框选屏幕区域」视觉聚焦交互 ──────────────────────────────

    def _on_select_region_requested(self) -> None:
        self._safety.disarm()
        lang = resolve_ui_lang(self._model_config.ui_language)
        self._region_selector.begin_selection(lang=lang)

    def _on_region_selected(self, rect_xywh, crop_img) -> None:
        self._focus_region = (rect_xywh, crop_img)
        lang = resolve_ui_lang(self._model_config.ui_language)
        self._hud.set_focus_region(rect_xywh, label=("Focus" if lang == "en" else "重点框选"))
        self._bar.set_focus_region_active(True)
        self._bar.show_action_status("focus", tr("pill_region_ready", lang), auto_hide_ms=0)

    def _on_region_cancelled(self) -> None:
        pass

    def _clear_focus_region(self) -> None:
        self._focus_region = None
        self._hud.clear_focus_region()
        self._bar.set_focus_region_active(False)
        if not self._orchestrator.is_running:
            self._bar.show_action_status("idle", "", auto_hide_ms=0)

    def _consume_focus_region_for_task(self):
        payload = self._focus_region
        self._focus_region = None
        self._bar.set_focus_region_active(False)
        return payload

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
                self._bar.set_resume_available(self._orchestrator.has_resumable_task)
                self._set_ui_state("stopped", "已中止（点右下角继续）")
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
        self._bar.set_resume_available(False)
        focus_payload = self._consume_focus_region_for_task()
        self._restore_external_focus()
        self._safety.arm(grace_ms=self.GRACE_PERIOD_MS)
        self._orchestrator.start_task(cmd, max_steps=30, focus_region=focus_payload)

    def _on_pause_toggled(self, paused: bool) -> None:
        if paused:
            self._cancel_demo_timers()
            self._orchestrator.pause()
            self._bar.set_resume_available(True)
            self._set_ui_state("paused", "已暂停（点右下角继续）")
        else:
            self._on_resume_requested()

    def _on_resume_requested(self) -> None:
        """点击圆球右下角「继续」按钮：若处于暂停态则直接恢复，若已终止则无缝续跑刚才中止的任务！"""
        self._bar.set_resume_available(False)
        if self._orchestrator.is_running and self._orchestrator.is_paused:
            self._restore_external_focus()
            self._orchestrator.resume(grace_ms=self.GRACE_PERIOD_MS, extend_steps=True)
            self._set_ui_state("acting", "继续执行")
            return
        if self._orchestrator.has_stopped_task:
            self._cancel_demo_timers()
            self._confirm.hide()
            self._restore_external_focus()
            self._safety.arm(grace_ms=self.GRACE_PERIOD_MS)
            self._set_ui_state("thinking", "Thinking...")
            self._orchestrator.resume_stopped_task(max_steps=30)

    def _on_manual_emergency_stop(self) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._voice.stop_speaking()
        self._orchestrator.stop()
        self._hud.clear()
        self._bar.set_resume_available(self._orchestrator.has_resumable_task)
        self._set_ui_state("stopped", "已触发急停")

    # ── 安全守卫与编排器桥接回调（主线程） ─────────────────────────────────

    def _on_safety_emergency_stop(self, msg: dict) -> None:
        self._cancel_demo_timers()
        self._confirm.hide()
        self._voice.stop_speaking()
        self._orchestrator.stop()
        self._hud.clear()
        self._bar.set_resume_available(self._orchestrator.has_resumable_task)
        self._set_ui_state("stopped", "已触发急停")

    def _on_safety_yield(self, msg: dict) -> None:
        self._cancel_demo_timers()
        self._orchestrator.pause()
        self._hud.hide_ai_cursor()
        self._bar.set_resume_available(True)
        ev = str(msg.get("event", "YIELD"))
        kind = "鼠标移动" if ev == "YIELD_MOUSE" else "键盘输入"
        self._set_ui_state("paused", f"检测到真人{kind}，已自动暂停")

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
        self._hud.clear_focus_region()
        if ok:
            self._bar.set_resume_available(False)
            self._orchestrator.clear_stopped_task()
            clean_msg = (msg or "").strip()
            # 三层信息严格分层：
            # 1) 球下小胶囊：只展示极简状态（<=14字），绝不塞大段解释
            # 2) 大文字框：凡稍长或需解释/查资料（is_answer 或 >=22字或换行）一律弹可自由拖动大框
            # 3) 语音播报：比小胶囊多、比大文字框少（自然精炼口语 <=44字按标点收口）
            show_big = bool(clean_msg) and (is_answer or len(clean_msg) >= 22 or ("\n" in clean_msg))
            pill_txt = "已完成" if (show_big or len(clean_msg) > 16) else (clean_msg or "已完成")
            self._set_ui_state("idle", pill_txt)
            if show_big:
                self._bar.show_answer_card("", clean_msg)
            if self._voice.is_speaker_enabled and clean_msg:
                from app.voice.voice_session import _summarize_spoken_reply

                spoken = _summarize_spoken_reply(clean_msg, max_chars=44)
                self._voice.speak(spoken)
        elif self._active_state not in ("stopped", "error"):
            self._set_ui_state("error", msg[:42] if msg else "任务未完成")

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

        self._set_ui_state("thinking", "Thinking...")

        def _step2() -> None:
            self._set_ui_state("acting", "点击示例目标")
            for k in range(1, 9):
                t = k / 8.0
                self._hud.update_ai_cursor(int(cx - 140 * (1 - t)), int(cy + 60 * (1 - t)), kind="move")
            self._hud.update_ai_cursor(cx, cy, kind="click")

        def _step3() -> None:
            self._set_ui_state("acting", "展示查询结果文字框")
            self._bar.show_answer_card("", "仅当查资料需要反馈或回答较长文字时，才会弹出这个浅灰白文字框，点击右上角即可关闭。")

        def _step4() -> None:
            self._bar.hide_answer_card()
            self._set_ui_state("idle", "视觉演示完成")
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
        if self._onboarding_dlg is not None:
            try:
                self._onboarding_dlg.close()
            except Exception:
                pass
            self._onboarding_dlg = None
        if self._settings_dlg is not None:
            try:
                self._settings_dlg._force_real_close = True
                self._settings_dlg.close()
            except Exception:
                pass
            self._settings_dlg = None
        self._hud.close_all()
        self._region_selector.hide()
        self._region_selector.close()
        self._bar._allow_real_close = True
        self._bar.close()
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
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
    # PyInstaller 打包为 AirDive.exe 后，独立安全钩子与 UIA 扫描子进程通过本入口直接分派，不触发单实例锁与 Qt 初始化
    if "--safety-hook-worker" in sys.argv:
        from app.execution.safety_hook_worker import _run_worker_main as _run_safety_worker

        idx = sys.argv.index("--safety-hook-worker")
        px = float(sys.argv[idx + 1]) if idx + 1 < len(sys.argv) else 6.0
        return _run_safety_worker(yield_px=px)
    if "--uia-worker" in sys.argv:
        from app.perception.uia_worker import _run_worker_main as _run_uia_worker

        return _run_uia_worker()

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
