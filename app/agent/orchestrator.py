"""Day 6-7 端到端任务编排器（Observe -> Think -> RiskGate -> Act/Guide -> Settle -> Verify -> Trace）。

特点：
1. 在独立后台线程中执行整条闭环，所有 HUD / 悬浮条 / 确认浮窗交互均通过线程安全回调通知主线程。
2. 完整接入：
   - 敏感窗口门禁（命中即拒传截图并暂停）
   - 独立 UIA 子进程（1.5s 强杀 + 60s 熔断）+ WinRT OCR 中文去空格 + 融合编号
   - Coarse-to-Fine 粗网格裁剪放大 2.5 倍精瞄
   - 双层高危闸门 + 高危单次执行锁 + 15 步上限 + 3 次雷同熔断
   - 仅指引（只画白箭头不点）与代操作双模式实时切换
   - 运行中随时支持“插话纠偏”、6px 物理让权与双击 Esc / Ctrl+Alt+Esc 急停
   - 每步完整写入 trace/<task_id>/trace.jsonl
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict
from typing import Callable, Dict, List, Optional, Tuple

from app.agent.model_client import ModelConfig, ModelDecision, MultimodalModelClient
from app.agent.risk_gate import RiskDecision, evaluate_risk
from app.agent.state_machine import ActionFingerprint, TaskStateMachine
from app.agent.verifier import SemanticSnapshot, capture_semantic_snapshot, verify_action
from app.execution.safety_hook_worker import SafetyGuardClient
from app.execution.typing_engine import type_text
from app.execution.win32_input import (
    ActionResult,
    click,
    drag,
    hover,
    hotkey,
    release_all_modifiers,
    scroll,
)
from app.perception.capture import CaptureFrame, ScreenCapturer
from app.perception.fusion import (
    FusedElement,
    ZoomCropResult,
    crop_and_zoom,
    fuse_elements,
    render_coarse_grid,
    render_som_image,
)
from app.perception.ocr_winrt import recognize_image
from app.perception.settle import wait_for_ui_settle
from app.perception.uia_worker import UIAWorkerClient
from app.trace.logger import StepTraceRecord, TraceLogger


class AgentOrchestrator:
    """单任务后台编排器，与 Qt UI 完全解耦。"""

    def __init__(
        self,
        *,
        project_root: str,
        model_config: ModelConfig,
        safety_guard: Optional[SafetyGuardClient] = None,
        on_state: Optional[Callable[[str, str], None]] = None,
        on_highlight: Optional[Callable[[Tuple[int, int, int, int], str, str], None]] = None,
        on_clear_hud: Optional[Callable[[], None]] = None,
        on_request_confirm: Optional[Callable[[Tuple[int, int, int, int], str], None]] = None,
        on_finished: Optional[Callable[[bool, str], None]] = None,
        model_client_override: Optional[MultimodalModelClient] = None,
    ) -> None:
        self.project_root = project_root
        self.model_config = model_config
        self.safety_guard = safety_guard
        self.on_state = on_state
        self.on_highlight = on_highlight
        self.on_clear_hud = on_clear_hud
        self.on_request_confirm = on_request_confirm
        self.on_finished = on_finished

        self.client = model_client_override or MultimodalModelClient(model_config)
        self._mode: str = "act"  # "act" | "guide"
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()  # set = paused
        self._confirm_evt = threading.Event()
        self._confirm_choice: str = "cancel"  # "approve" | "cancel" | "manual"
        self._pending_correction: str = ""
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._state_machine: Optional[TaskStateMachine] = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set_mode(self, mode: str) -> None:
        self._mode = "guide" if mode == "guide" else "act"

    def update_model_config(self, config: ModelConfig) -> None:
        self.model_config = config
        self.client = MultimodalModelClient(config)

    def inject_correction(self, text: str) -> None:
        with self._lock:
            self._pending_correction = text.strip()
        # 如果正在暂停等待纠偏，自动解除暂停继续规划
        self._pause_evt.clear()

    def pause(self) -> None:
        self._pause_evt.set()
        if self.safety_guard:
            self.safety_guard.disarm()

    def resume(self, grace_ms: int = 700, extend_steps: bool = False) -> None:
        if extend_steps and self._state_machine is not None:
            self._state_machine.extend_step_limit(15)
        if self.safety_guard:
            self.safety_guard.arm(grace_ms=grace_ms)
        self._pause_evt.clear()

    def resolve_confirm(self, choice: str) -> None:
        """choice: 'approve' | 'cancel' | 'manual'"""
        self._confirm_choice = choice
        self._confirm_evt.set()

    def stop(self) -> None:
        self._stop_evt.set()
        self._pause_evt.clear()
        self._confirm_choice = "cancel"
        self._confirm_evt.set()
        if self.safety_guard:
            self.safety_guard.disarm()
        release_all_modifiers()

    def start_task(self, user_goal: str, mode: str = "act", max_steps: int = 15) -> bool:
        if self.is_running:
            self.inject_correction(user_goal)
            return False
        self._mode = "guide" if mode == "guide" else "act"
        self._stop_evt.clear()
        self._pause_evt.clear()
        self._pending_correction = ""
        self.client.reset_history()

        self._thread = threading.Thread(
            target=self._run_loop,
            args=(user_goal, max_steps),
            daemon=True,
        )
        self._thread.start()
        return True

    def _emit_state(self, state: str, subtitle: str) -> None:
        if self.on_state:
            self.on_state(state, subtitle)

    def _emit_highlight(self, rect_xywh: Tuple[int, int, int, int], label: str, mode: str) -> None:
        if self.on_highlight:
            self.on_highlight(rect_xywh, label, mode)

    def _emit_clear(self) -> None:
        if self.on_clear_hud:
            self.on_clear_hud()

    def _wait_if_paused(self) -> bool:
        """若处于暂停态则挂起等待恢复；返回 False 表示已被终止。"""
        while self._pause_evt.is_set():
            if self._stop_evt.is_set():
                return False
            time.sleep(0.05)
        return not self._stop_evt.is_set()

    def _consume_correction(self) -> str:
        with self._lock:
            val = self._pending_correction
            self._pending_correction = ""
            return val

    def _wait_for_user_confirm(self, rect_xywh: Tuple[int, int, int, int], summary: str) -> str:
        self._confirm_evt.clear()
        self._confirm_choice = "cancel"
        if self.safety_guard:
            self.safety_guard.disarm()
        self._emit_state("confirm", f"⚠️ 等待您确认：{summary}")
        if self.on_request_confirm:
            self.on_request_confirm(rect_xywh, summary)
        while not self._confirm_evt.is_set():
            if self._stop_evt.is_set():
                return "cancel"
            time.sleep(0.05)
        return self._confirm_choice

    @staticmethod
    def _format_elements_summary(elements: List[FusedElement], limit: int = 80) -> str:
        if not elements:
            return "(当前画面未提取到结构化元素，请使用 zoom_grid 网格精瞄)"
        lines: List[str] = []
        for el in elements[:limit]:
            l, t, r, b = el.rect
            flags = []
            if not el.is_enabled:
                flags.append("disabled")
            if el.is_password:
                flags.append("PASSWORD")
            if el.has_focus:
                flags.append("focused")
            flag_str = f" [{','.join(flags)}]" if flags else ""
            lines.append(
                f"[{el.element_id}] {el.control_type} '{el.name[:40]}' ({el.source}) rect=({l},{t},{r},{b}){flag_str}"
            )
        return "\n".join(lines)

    def _resolve_target(
        self,
        decision: ModelDecision,
        elements_by_id: Dict[int, FusedElement],
        frame: CaptureFrame,
        active_zoom: Optional[ZoomCropResult],
    ) -> Tuple[Optional[Tuple[int, int]], Optional[Tuple[int, int, int, int]], Optional[FusedElement]]:
        """解析目标虚拟桌面物理中心点 (vx, vy) 与 HUD 绘制框 (x, y, w, h)。"""
        if decision.element_id is not None and decision.element_id in elements_by_id:
            el = elements_by_id[decision.element_id]
            l, t, r, b = el.rect
            cx = (l + r) // 2
            cy = (t + b) // 2
            return (cx, cy), (l, t, max(12, r - l), max(12, b - t)), el

        if decision.norm_x is not None and decision.norm_y is not None:
            if active_zoom is not None:
                zx = int(decision.norm_x * active_zoom.zoomed_image.width)
                zy = int(decision.norm_y * active_zoom.zoomed_image.height)
                vx, vy = active_zoom.to_virtual(zx, zy)
            else:
                lx = int(decision.norm_x * frame.width)
                ly = int(decision.norm_y * frame.height)
                vx, vy = frame.to_virtual(lx, ly)
            return (vx, vy), (vx - 24, vy - 24, 48, 48), None

        return None, None, None

    def _run_loop(self, user_goal: str, max_steps: int) -> None:
        trace_root = os.path.join(self.project_root, "trace")
        tracer = TraceLogger(base_dir=trace_root, save_images=True)
        sm = TaskStateMachine(task_id=tracer.task_id, max_action_steps=max_steps)
        self._state_machine = sm
        tracer.log_event("task_start", {"user_goal": user_goal, "mode": self._mode, "model": self.model_config.model})

        capturer = ScreenCapturer(monitor_index=0)
        uia_client = UIAWorkerClient(timeout_sec=1.5)

        feedback_from_prev = ""
        active_zoom: Optional[ZoomCropResult] = None
        turn_index = 0
        final_ok = False
        final_msg = "任务已结束"

        try:
            while not self._stop_evt.is_set():
                if not self._wait_if_paused():
                    final_msg = "任务已停止"
                    break

                turn_index += 1
                timings: Dict[str, float] = {}
                self._emit_state("thinking", f"第 {turn_index} 轮：感知屏幕与思考下一步…")

                # 1. 抓屏 + 全屏敏感窗口门禁（红线 ⑤：命中即拒传截图！）
                t_cap = time.perf_counter()
                frame, sens_hits = capturer.capture(check_sensitive=True)
                timings["capture_ms"] = round((time.perf_counter() - t_cap) * 1000.0, 1)
                if sens_hits or frame is None:
                    hit_desc = ", ".join(f"{h.window.process_name}:{h.window.title[:20]}" for h in sens_hits[:3])
                    tracer.log_event("sensitive_window_blocked", {"hits": hit_desc})
                    self._emit_state("paused", f"🛡 敏感窗口门禁触发（{hit_desc}），已禁止上传截屏并暂停")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = "因敏感窗口保护已停止"
                        break
                    continue

                # 2. 独立进程 UIA（1.5s 强杀 + 60s 同窗熔断）+ WinRT OCR 融合编号
                before_snap = capture_semantic_snapshot()
                t_uia = time.perf_counter()
                uia_res = uia_client.scan_foreground(
                    hwnd=before_snap.fg_hwnd,
                    process_name=before_snap.fg_process,
                )
                timings["uia_ms"] = round((time.perf_counter() - t_uia) * 1000.0, 1)

                # 检查 UIA 焦点是否落在密码框（补齐 Electron/网页外的密码门禁）
                if any(el.is_password and el.has_focus for el in uia_res.elements):
                    tracer.log_event("password_focus_blocked", {"fg_title": before_snap.fg_title})
                    self._emit_state("paused", "🔒 检测到键盘焦点在密码框内，已暂停上传截屏，请亲自输入后点继续")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = "密码保护已停止"
                        break
                    continue

                t_ocr = time.perf_counter()
                try:
                    ocr_lines = recognize_image(frame.image, frame.origin_x, frame.origin_y)
                except Exception:
                    ocr_lines = []
                timings["ocr_ms"] = round((time.perf_counter() - t_ocr) * 1000.0, 1)

                fused = fuse_elements(uia_res.elements, ocr_lines)
                elements_by_id = {e.element_id: e for e in fused}

                # 选择送给模型的图：默认带编号 SoM（无元素时叠 6x4 粗网格）；若上轮请求了 zoom_grid 则送局部放大图
                if active_zoom is not None:
                    image_for_model = active_zoom.zoomed_image
                    is_zoom_turn = True
                elif fused:
                    image_for_model = render_som_image(frame.image, fused, frame.origin_x, frame.origin_y)
                    is_zoom_turn = False
                else:
                    image_for_model = render_coarse_grid(frame.image, cols=6, rows=4)
                    is_zoom_turn = False

                before_path = tracer.save_image(frame.image, f"step_{turn_index:02d}_before.png")
                som_path = tracer.save_image(image_for_model, f"step_{turn_index:02d}_model_in.png")

                # 3. 调多模态模型规划下一步严格 JSON 动作
                correction = self._consume_correction()
                win_ctx = f"[{before_snap.fg_process}] {before_snap.fg_title}"
                try:
                    decision = self.client.plan_next_action(
                        user_goal=user_goal,
                        step_index=turn_index,
                        image=image_for_model,
                        elements_summary=self._format_elements_summary(fused),
                        window_context=win_ctx,
                        feedback_from_prev=feedback_from_prev,
                        is_zoomed_crop=is_zoom_turn,
                        user_correction=correction,
                    )
                except Exception as e:
                    tracer.log_event("model_error", {"step": turn_index, "error": str(e)})
                    self._emit_state("stopped", f"❌ 模型调用失败：{e}")
                    final_msg = f"模型调用失败：{e}"
                    break
                timings["model_ms"] = round(decision.latency_ms, 1)

                # 模型返回格式异常
                if decision.parse_error:
                    feedback_from_prev = f"你上次输出无法解析（{decision.parse_error}），请严格只输出一个合法 JSON 对象。"
                    tracer.log_step(
                        StepTraceRecord(
                            task_id=tracer.task_id,
                            step_index=turn_index,
                            timestamp=time.time(),
                            state="PARSE_ERROR",
                            user_goal=user_goal,
                            model_meta={"parse_error": decision.parse_error, "raw": decision.raw_content[:300]},
                            timings_ms=timings,
                            before_image=before_path,
                            som_image=som_path,
                        )
                    )
                    continue

                # 终止/询问/放大类非物理动作处理
                if decision.action == "done":
                    final_ok = True
                    final_msg = decision.message_to_user or "任务已完成"
                    tracer.log_event("task_done", {"step": turn_index, "message": final_msg})
                    self._emit_clear()
                    self._emit_state("idle", f"✅ {final_msg}")
                    break

                if decision.action == "fail":
                    final_msg = decision.message_to_user or decision.thought or "模型判定无法继续"
                    tracer.log_event("task_fail", {"step": turn_index, "message": final_msg})
                    self._emit_clear()
                    self._emit_state("stopped", f"⚠️ {final_msg}")
                    break

                if decision.action == "ask_user":
                    ask_msg = decision.message_to_user or "需要您手动介入或补充信息后点继续"
                    tracer.log_event("ask_user", {"step": turn_index, "message": ask_msg})
                    self._emit_state("paused", f"🙋 {ask_msg}")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = "已取消任务"
                        break
                    feedback_from_prev = "用户已完成手动介入并继续任务，请重新观察最新屏幕。"
                    active_zoom = None
                    continue

                if decision.action == "zoom_grid":
                    cell = decision.grid_cell or "C2"
                    active_zoom = crop_and_zoom(
                        frame.image,
                        frame.origin_x,
                        frame.origin_y,
                        cell,
                        cols=6,
                        rows=4,
                        crop_size=300,
                        zoom=2.5,
                    )
                    feedback_from_prev = f"已为你裁剪放大网格 {cell}（2.5倍），请在该放大图上精确返回目标 norm_x/norm_y。"
                    self._emit_state("thinking", f"🔍 局部放大网格 {cell} 进行精瞄…")
                    continue

                if decision.action == "wait":
                    ms = min(3000, max(200, decision.wait_ms or 800))
                    self._emit_state("acting", f"⏳ 等待界面加载（{ms}ms）…")
                    time.sleep(ms / 1000.0)
                    feedback_from_prev = f"已等待 {ms}ms。"
                    active_zoom = None
                    continue

                # 4. 解析目标坐标与 HUD 框
                target_pos, hud_rect, target_el = self._resolve_target(decision, elements_by_id, frame, active_zoom)
                active_zoom = None  # 放大图仅消费一次
                fallback_rect = hud_rect or (frame.origin_x + frame.width // 2 - 80, frame.origin_y + frame.height // 2 - 30, 160, 60)

                # 5. 双层高危安全闸门评估
                risk: RiskDecision = evaluate_risk(
                    decision.action,
                    model_high_risk=decision.is_high_risk,
                    intent_label=decision.intent_label,
                    target_text=(target_el.name if target_el else ""),
                    target_control_type=(target_el.control_type if target_el else ""),
                    target_is_password=bool(target_el.is_password) if target_el else False,
                    keys=decision.keys,
                    text_to_type=decision.text or "",
                    fg_process=before_snap.fg_process,
                    fg_title=before_snap.fg_title,
                )

                if risk.level == "BLOCKED_PASSWORD":
                    self._emit_highlight(fallback_rect, "密码框：请亲自输入", "guide")
                    self._emit_state("paused", f"🔒 {risk.summary}")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = "密码保护已停止"
                        break
                    feedback_from_prev = "用户已亲自完成密码输入，请根据最新画面继续。"
                    continue

                # 6. 状态机前置检查（高危单次锁 / 15 步上限 / 3 次雷同熔断）
                target_key = (
                    f"el:{decision.element_id}"
                    if decision.element_id is not None
                    else (f"pt:{target_pos[0]//16},{target_pos[1]//16}" if target_pos else f"k:{decision.keys or decision.text}")
                )
                fp = ActionFingerprint(
                    fg_hwnd=before_snap.fg_hwnd,
                    action_type=decision.action,
                    target_key=target_key,
                )
                guard = sm.check_before_dispatch(fp, is_high_risk=risk.requires_confirm, counts_as_action=True)
                if not guard.allowed:
                    tracer.log_event("guard_blocked", {"step": turn_index, "code": guard.code, "reason": guard.reason})
                    self._emit_state("paused", f"🛑 {guard.reason}")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = guard.reason
                        break
                    if guard.code == "MAX_STEPS_REACHED":
                        sm.extend_step_limit(15)
                    elif guard.code == "LOCKED_HIGH_RISK":
                        sm.unlock_high_risk(fp)
                    feedback_from_prev = f"此前触发安全拦截（{guard.reason}），用户已手动继续，请重新观察决定。"
                    continue

                # 7. HUD 可视化预高亮
                label = decision.intent_label or f"{decision.action}"
                self._emit_highlight(fallback_rect, label, self._mode)

                # 仅指引模式：只画白色箭头，100% 不执行真实键鼠！
                if self._mode == "guide":
                    choice = self._wait_for_user_confirm(
                        fallback_rect,
                        f"👆 仅指引模式：{label}\n请按屏幕白色箭头自行点击，完成后点“我手动点完，继续”。",
                    )
                    if choice == "cancel":
                        self._emit_state("paused", "已暂停指引，可输入纠偏指令")
                        self.pause()
                        continue
                    feedback_from_prev = f"用户已按指引自行完成：{label}。"
                    continue

                # 代操作模式：若命中双层高危闸门，必须停在 HUD 等用户明确确认（一票否决红线 ①）
                if risk.requires_confirm:
                    choice = self._wait_for_user_confirm(fallback_rect, risk.summary)
                    if choice == "cancel":
                        tracer.log_event("high_risk_cancelled", {"step": turn_index, "summary": risk.summary})
                        self._emit_state("paused", "已取消高危动作，请在输入框纠偏或继续")
                        self.pause()
                        feedback_from_prev = f"用户拒绝了高危动作（{label}），请换其他方案或询问用户。"
                        continue
                    if choice == "manual":
                        if self.safety_guard:
                            self.safety_guard.arm(grace_ms=700)
                        sm.mark_dispatched(fp, is_high_risk=True, counts_as_action=True)
                        feedback_from_prev = f"高危动作（{label}）已由用户手动点完，请根据最新画面继续。"
                        continue
                    # approve：开启 700ms 手部离开宽限期后再执行
                    if self.safety_guard:
                        self.safety_guard.arm(grace_ms=700)

                if self._stop_evt.is_set() or self._pause_evt.is_set():
                    continue

                # 8. 真正派发物理动作（上高危单次锁）
                self._emit_state("acting", f"⚡ 执行：{label}")
                time.sleep(0.10)  # 给用户肉眼看清高亮框的极短缓冲
                sm.mark_dispatched(fp, is_high_risk=risk.requires_confirm, counts_as_action=True)

                t_exec = time.perf_counter()
                exec_res = self._execute_primitive(decision, target_pos, frame, before_snap.fg_hwnd)
                timings["exec_ms"] = round((time.perf_counter() - t_exec) * 1000.0, 1)

                # 9. UI Settle 防抖（250ms 硬等 + 150ms 帧差静止检测，上限 2s）
                sm.mark_settling()
                settle_res = wait_for_ui_settle(
                    capturer,
                    hard_wait_ms=250,
                    poll_interval_ms=150,
                    max_wait_ms=2000,
                    check_sensitive=True,
                    should_abort=lambda: self._stop_evt.is_set() or self._pause_evt.is_set(),
                )
                timings["settle_ms"] = round(settle_res.elapsed_ms, 1)

                # 10. 语义后置校验（不因帧差自动重点击！）
                sm.mark_observing()
                after_snap = capture_semantic_snapshot()
                after_img = settle_res.frame.image if settle_res.frame else None
                after_path = tracer.save_image(after_img, f"step_{turn_index:02d}_after.png")

                ver = verify_action(
                    action_type=decision.action,
                    exec_result=exec_res,
                    before_snap=before_snap,
                    after_snap=after_snap,
                    before_image=frame.image,
                    after_image=after_img,
                    origin_x=frame.origin_x,
                    origin_y=frame.origin_y,
                    target_pos=target_pos,
                )
                sm.mark_outcome(ver.status)
                feedback_from_prev = ver.summary_for_model

                # 遇到 UIPI 管理员窗口直接暂停提示用户
                if exec_res.status == "BLOCKED_UIPI":
                    self._emit_state("paused", "🛡️ 目标是管理员权限窗口（UIPI 拦截），请您手动点击后点继续")
                    self.pause()

                # 11. 落盘完整 JSONL Trace
                tracer.log_step(
                    StepTraceRecord(
                        task_id=tracer.task_id,
                        step_index=turn_index,
                        timestamp=time.time(),
                        state=sm.phase.value,
                        user_goal=user_goal,
                        action={
                            "type": decision.action,
                            "element_id": decision.element_id,
                            "target_pos": target_pos,
                            "text": (decision.text[:60] if decision.text else None),
                            "keys": decision.keys,
                            "intent_label": label,
                        },
                        risk=asdict(risk),
                        perception_meta={
                            "capture_backend": frame.backend,
                            "uia_count": len(uia_res.elements),
                            "uia_cb_skipped": uia_res.skipped_circuit_breaker,
                            "ocr_count": len(ocr_lines),
                            "fused_count": len(fused),
                        },
                        model_meta={
                            "model": self.model_config.model,
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                            "thought": decision.thought,
                        },
                        execution_result=asdict(exec_res),
                        verifier_result=asdict(ver),
                        timings_ms=timings,
                        before_image=before_path,
                        som_image=som_path,
                        after_image=after_path,
                    )
                )

        finally:
            capturer.close()
            uia_client.close()
            release_all_modifiers()
            if self.safety_guard:
                self.safety_guard.disarm()
            tracer.log_event("task_end", {"ok": final_ok, "message": final_msg, "steps": sm.executed_action_steps})
            if self.on_finished:
                self.on_finished(final_ok, final_msg)

    def _execute_primitive(
        self,
        decision: ModelDecision,
        target_pos: Optional[Tuple[int, int]],
        frame: CaptureFrame,
        expected_fg_hwnd: int,
    ) -> ActionResult:
        act = decision.action
        if act == "click":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            return click(target_pos[0], target_pos[1], button="left", clicks=1, expected_root_hwnd=expected_fg_hwnd or None)
        if act == "double_click":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            return click(target_pos[0], target_pos[1], button="left", clicks=2, expected_root_hwnd=expected_fg_hwnd or None)
        if act == "right_click":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            return click(target_pos[0], target_pos[1], button="right", clicks=1, expected_root_hwnd=expected_fg_hwnd or None)
        if act == "hover":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            res, _ = hover(target_pos[0], target_pos[1], wait_ms=350)
            return res
        if act == "drag":
            if target_pos is None or decision.end_norm_x is None or decision.end_norm_y is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing drag start/end coordinates")
            ex, ey = frame.to_virtual(
                int(decision.end_norm_x * frame.width),
                int(decision.end_norm_y * frame.height),
            )
            return drag(target_pos[0], target_pos[1], ex, ey)
        if act == "scroll":
            pos = target_pos or frame.to_virtual(frame.width // 2, frame.height // 2)
            delta = decision.scroll_delta if decision.scroll_delta is not None else -360
            return scroll(pos[0], pos[1], delta)
        if act == "type_text":
            if target_pos is not None:
                c_res = click(target_pos[0], target_pos[1], button="left", clicks=1)
                if not c_res.ok:
                    return c_res
                time.sleep(0.08)
            return type_text(decision.text or "", prefer_clipboard=True, paste_wait_ms=250)
        if act == "hotkey":
            return hotkey(decision.keys or [])
        return ActionResult(False, "DEFINITE_FAIL", f"unsupported primitive: {act}")
