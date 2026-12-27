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

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import math
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from app.agent.computer_memory import ComputerMemory
from app.agent.evidence_gate import check_pre_action_evidence
from app.agent.model_client import ModelConfig, ModelDecision, ModelRequestAborted, MultimodalModelClient
from app.agent.risk_gate import RiskDecision, evaluate_risk
from app.agent.state_machine import ActionFingerprint, TaskStateMachine
from app.agent.steer_router import SteerDecision, classify_mid_task_input
from app.agent.task_state import TaskState
from app.agent.verifier import (
    SemanticSnapshot,
    _extract_explorer_folder_name,
    capture_semantic_snapshot,
    update_verified_task_state,
    verify_action,
)
from app.agent.visual_critic import run_visual_critic
from app.execution.safety_hook_worker import SafetyGuardClient
from app.execution.typing_engine import type_text
from app.execution.win32_input import (
    ActionResult,
    click,
    drag,
    draw_strokes,
    get_cursor_pos,
    get_root_window_at,
    hover,
    hotkey,
    is_popup_or_menu_window,
    release_all_modifiers,
    scroll,
)
from app.perception.capture import CaptureFrame, ScreenCapturer
from app.perception.fusion import (
    UnifiedElement,
    ZoomCropResult,
    crop_and_zoom,
    fuse_elements,
    render_coarse_grid,
    render_som_image,
)
from app.perception.ocr_winrt import recognize_image
from app.perception.settle import compute_image_diff, wait_for_ui_settle
from app.perception.uia_worker import UIAWorkerClient
from app.trace.logger import StepTraceRecord, TraceLogger


@dataclass
class _PreCaptureSnapshot:
    """v3.6 开口预抓屏缓存（用户刚开口说话时后台完成 抓屏+UIA+OCR，S01 命中时感知耗时直降为 0ms）。"""

    created_at: float
    check_sensitive: bool
    fg_hwnd: int
    fg_title: str
    fg_rect: Tuple[int, int, int, int]
    frame: CaptureFrame
    uia_res: Any
    ocr_lines: List[Any]


_TRANSITION_HOTKEYS = {"win", "lwin", "rwin", "alt", "f4", "enter", "return"}


def _is_window_switching_hotkey(keys: Optional[List[str]]) -> bool:
    if not keys:
        return False
    low = {k.strip().lower() for k in keys if k and k.strip()}
    if low & {"win", "lwin", "rwin", "f4"}:
        return True
    if "alt" in low and ("tab" in low or "f4" in low):
        return True
    if "ctrl" in low and (low & {"w", "t", "n"}):
        return True
    return False


def _is_dialog_trigger_hotkey(keys: Optional[List[str]]) -> bool:
    """检测会拉起系统对话框/菜单（如保存/另存为/打开/运行/搜索）的快捷键，配合事件驱动 Settle 防早拍空框。"""
    if not keys:
        return False
    low = {k.strip().lower() for k in keys if k and k.strip()}
    if "win" in low and (low & {"r", "s", "e"}):
        return True
    if "ctrl" in low and ("o" in low or "s" in low):
        return True
    return False


def _is_drawing_context(user_goal: str, fg_process: str, fg_title: str = "") -> bool:
    """仅当前台窗口已真正进入绘图/画图软件时才激活高分辨率艺术画师模式（桌面/运行框阶段保持轻快标准模式，省 1400+ tokens 与 2~4s！）。"""
    _ = user_goal
    proc_low = (fg_process or "").lower()
    if any(p in proc_low for p in ("mspaint", "photoshop", "krita", "sai", "gimp", "sketch", "blender", "excalidraw")):
        return True
    t_low = (fg_title or "").lower()
    if "画图" in (fg_title or "") or "paint" in t_low or "excalidraw" in t_low:
        return True
    return False


def _is_win_r_hotkey(keys: Optional[List[str]]) -> bool:
    if not keys:
        return False
    low = {k.strip().lower() for k in keys if k and k.strip()}
    return bool(low & {"win", "lwin", "rwin"}) and ("r" in low) and len(low) == 2


def _is_single_line_dialog_title(title: str) -> bool:
    low = (title or "").strip().lower()
    return any(k in low for k in ("运行", "run", "另存为", "save as", "打开", "open", "重命名", "rename"))


def _detect_media_toggle_mode(
    user_goal: str,
    active_corrections: List[str],
    action_obj: ModelDecision,
    fg_process: str,
    fg_title: str,
) -> str:
    """识别当前动作是否为视频/音频播停开关（Toggle），用于启用 230ms 静帧探针防止“空格已暂停又点一次恢复播放”。"""
    act = action_obj.action
    keys_low = {k.strip().lower() for k in (action_obj.keys or []) if k and k.strip()}
    is_toggle_key = act == "hotkey" and bool(keys_low & {"space", "k", "media_play_pause", "play_pause"})
    proc_low = (fg_process or "").lower()
    title_low = (fg_title or "").lower()
    is_media_win = (
        any(p in proc_low for p in ("chrome", "msedge", "firefox", "brave", "opera", "bilibili", "potplayer", "vlc", "mpv", "qqmusic", "cloudmusic", "spotify", "wmplayer"))
        or any(k in title_low for k in ("哔哩哔哩", "bilibili", "youtube", "爱奇艺", "腾讯视频", "优酷", "抖音", "视频", "music"))
    )
    if not (is_toggle_key or (act == "click" and is_media_win)):
        return ""

    # 优先依据本步意图与最新纠偏，其次用户总目标（避免总目标为“放大”而最新纠偏为“暂停视频”时漏判）
    intent_parts = [action_obj.intent_label or ""]
    if active_corrections:
        intent_parts.append(active_corrections[-1])
    intent_parts.append(user_goal or "")
    combined = " ".join(intent_parts).lower()

    resume_kws = ("继续播放", "恢复播放", "取消暂停", "重新播放", "resume")
    pause_kws = ("暂停", "停止播放", "别放了", "先停一下", "pause")
    play_kws = ("播放视频", "开始播放", "播放一下", "play")

    if any(k in combined for k in resume_kws):
        return "play"
    if any(k in combined for k in pause_kws):
        return "pause"
    if is_toggle_key and any(k in combined for k in play_kws):
        return "play"
    return ""


def _expand_draw_decision_to_phys_strokes(
    decision: ModelDecision,
    frame: CaptureFrame,
) -> List[List[Tuple[int, int]]]:
    """将 draw_strokes 中的自由曲线 strokes、等比正圆 circles 与矩形 rects 统一展开为虚拟桌面物理像素折线。

    关键设计（v3.16）：circles 的 3 元 [cx, cy, r_y] 严格按物理像素等半径 r_px = r_y * frame.height 采样，
    在 16:10 / 16:9 / 21:9 宽屏上 100% 画出数学正圆（绝不被压扁成椭圆），并自带 8° 闭合防缺口重叠。
    """
    phys_strokes: List[List[Tuple[int, int]]] = []
    min_x, max_x = frame.origin_x + 1, frame.origin_x + max(2, frame.width - 2)
    min_y, max_y = frame.origin_y + 1, frame.origin_y + max(2, frame.height - 2)

    def _clamp(px: int, py: int) -> Tuple[int, int]:
        return max(min_x, min(max_x, px)), max(min_y, min(max_y, py))

    for st in (decision.strokes or ()):
        pts = [_clamp(*frame.to_virtual(int(round(nx * frame.width)), int(round(ny * frame.height)))) for (nx, ny) in st]
        if pts:
            phys_strokes.append(pts)

    for (cx_n, cy_n, ry_n, rx_opt) in (decision.circles or ()):
        cx_px, cy_px = frame.to_virtual(int(round(cx_n * frame.width)), int(round(cy_n * frame.height)))
        ry_px = max(3.0, ry_n * frame.height)
        rx_px = max(3.0, rx_opt * frame.width) if rx_opt is not None else ry_px
        segs = max(24, min(48, int(round((rx_px + ry_px) * 0.16))))
        ring: List[Tuple[int, int]] = []
        # 完整 360° + 8° 微量收口搭接，确保 Win11 画图闭合无缺口
        total_rad = 2.0 * math.pi + 0.14
        for i in range(segs + 1):
            ang = total_rad * (i / float(segs))
            px = int(round(cx_px + rx_px * math.cos(ang)))
            py = int(round(cy_px + ry_px * math.sin(ang)))
            pt = _clamp(px, py)
            if not ring or pt != ring[-1]:
                ring.append(pt)
        if len(ring) >= 3:
            phys_strokes.append(ring)

    for (x1_n, y1_n, x2_n, y2_n) in (decision.rects or ()):
        x1, y1 = _clamp(*frame.to_virtual(int(round(x1_n * frame.width)), int(round(y1_n * frame.height))))
        x2, y2 = _clamp(*frame.to_virtual(int(round(x2_n * frame.width)), int(round(y2_n * frame.height))))
        phys_strokes.append([(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)])

    return phys_strokes


def validate_action_target(
    sub_dec: ModelDecision,
    elements_by_id: Dict[int, UnifiedElement],
    frame: CaptureFrame,
    resolved_pos: Optional[Tuple[int, int]] = None,
) -> Optional[str]:
    """v3.5 零误杀代码级硬校验（彻底废除导致 20/22 误杀的全局应用名/引号词正则拦截）。

    只做 4 条 100% 确定性硬校验：
    1. 模型坐标越界或格式非法（绝不静默钳死成右下角 [1919,1199]）；
    2. element_id 不在当前有效编号表内；
    3. 控件状态与动作硬冲突（如对禁用控件执行操作）；
    4. 坐标点击意外落入右下角 4px“显示桌面”盲区（且意图非显示桌面）。
    """
    if sub_dec.coord_error:
        return (
            f"坐标格式非法已拒收（{sub_dec.coord_error}）：请严格按画面四边 100~900 刻度与元素 @x,y 输出 0~1000 整数 x, y，"
            "绝不要输出负数或超过 1000 的坐标！"
        )

    if sub_dec.element_id is not None:
        if sub_dec.element_id not in elements_by_id:
            max_id = max(elements_by_id.keys()) if elements_by_id else 0
            return (
                f"无效编号已拒收：当前屏幕仅存在编号 [1]..[{max_id}]，不存在 [{sub_dec.element_id}]！"
                "请核对最新元素列表编号，或直接按 100~900 网线给 x, y 整数坐标。"
            )
        el = elements_by_id[sub_dec.element_id]
        if not el.is_enabled and sub_dec.action in ("click", "double_click", "type_text"):
            return f"目标控件 [{sub_dec.element_id}]「{el.name}」当前处于禁用(disabled)状态，请先完成前置输入或换其他控件。"

    if (
        sub_dec.element_id is None
        and sub_dec.action in ("click", "double_click", "right_click")
        and resolved_pos is not None
    ):
        lx = resolved_pos[0] - frame.origin_x
        ly = resolved_pos[1] - frame.origin_y
        if lx >= frame.width - 4 and ly >= frame.height - 4 and "显示桌面" not in (sub_dec.intent_label or ""):
            return (
                f"疑似越界误触右下角盲区 ({lx},{ly}) 已拦截！请重新核对目标的 0~1000 整数坐标 x, y"
                "（例如屏幕中心是 x:500, y:500，右上角右侧空白是 x:700, y:400）。"
            )
    return None


def sanitize_action_batch(sub_actions: List[ModelDecision]) -> Tuple[List[ModelDecision], str]:
    """v3.5 按 UI 拓扑边界切分的安全微批闸门（最多 4 步，完整放行同弹窗编辑流，严禁跨窗口/跨菜单盲打）。

    放行示例（同一静态弹窗内 100% 确定性操作）：
      - click(输入框) -> type_text [-> hotkey(enter) | click(已有按钮)]
      - click(输入框) -> hotkey(ctrl+a / backspace) -> type_text [-> hotkey(enter) | click(已有按钮)]
      - hotkey(alt+n / ctrl+a / backspace) -> type_text [-> hotkey(enter) | click(已有按钮)]
      - type_text -> hotkey(enter / tab) 或 type_text -> click(已有 element_id 按钮)
      - click(正文) -> hotkey(ctrl+a) -> hotkey(ctrl+c / backspace)
    严格截断（改变窗口/菜单拓扑，必须重看新截图）：
      - double_click / right_click / drag / scroll / hover / wait / zoom_grid 后的一切后续动作
      - 切窗快捷键（Win+R / Win+S / Alt+Tab / Alt+F4 / Ctrl+W / Ctrl+T / Ctrl+N）后的一切后续动作
      - click -> click（防盲点尚未展开的二级菜单）
      - 任何 enter 提交键或 type_text 后的提交 click 之后必须立即结束本批
    """
    if len(sub_actions) <= 1:
        return list(sub_actions), ""

    first = sub_actions[0]
    a0 = first.action

    if a0 in ("double_click", "right_click", "drag", "draw_strokes", "scroll", "hover", "wait", "zoom_grid"):
        return [first], f"truncated_after_{a0}"

    def _is_enter(d: ModelDecision) -> bool:
        return d.action == "hotkey" and {k.strip().lower() for k in (d.keys or [])} in ({"enter"}, {"return"})

    # v3.8 实证门控特例：允许 Win+R -> type_text [-> Enter] 一步启动应用（执行期代码会实时轮询确认「运行」窗获得焦点后再打字，零盲打风险！）
    if a0 == "hotkey" and _is_win_r_hotkey(first.keys):
        if len(sub_actions) >= 2 and sub_actions[1].action == "type_text":
            run_kept = [first, sub_actions[1]]
            if len(sub_actions) >= 3 and _is_enter(sub_actions[2]):
                run_kept.append(sub_actions[2])
            return run_kept, ("" if len(run_kept) == len(sub_actions) else "truncated_after_win_r_launch")
        return [first], f"truncated_after_switch_hotkey:{'+'.join(first.keys or [])}"

    if a0 == "hotkey" and _is_window_switching_hotkey(first.keys):
        return [first], f"truncated_after_switch_hotkey:{'+'.join(first.keys or [])}"

    def _is_safe_edit_hotkey(d: ModelDecision) -> bool:
        if d.action != "hotkey" or _is_window_switching_hotkey(d.keys):
            return False
        return True

    kept: List[ModelDecision] = [first]
    reason = ""
    if _is_enter(first):
        return kept, "truncated_after_enter"

    for nxt in sub_actions[1:4]:
        prev = kept[-1]
        pa, na = prev.action, nxt.action

        # 上一步已是提交回车，禁止后续盲打
        if _is_enter(prev):
            reason = f"truncated_after_enter:{na}"
            break
        # 绝不允许连招内出现会切窗的动作或快捷键（特例：click 后允许单步 drag，如选色+拖粗细滑块）
        if na in ("double_click", "right_click", "scroll", "hover", "wait", "zoom_grid"):
            reason = f"blocked_topology_step:{pa}->{na}"
            break
        if na == "drag" and pa != "click":
            reason = f"blocked_topology_step:{pa}->{na}"
            break
        if na == "hotkey" and _is_window_switching_hotkey(nxt.keys):
            reason = f"blocked_switch_hotkey:{'+'.join(nxt.keys or [])}"
            break

        if pa == "click":
            # click 后严禁直接再 click（防新建->文本文档跨菜单盲点），允许输入、编辑快捷键，或画图选色/笔触后立刻 draw_strokes / drag（如拖粗细滑块）！
            if na == "type_text" or _is_safe_edit_hotkey(nxt):
                kept.append(nxt)
            elif na in ("draw_strokes", "drag"):
                kept.append(nxt)
                break  # 拖完或画完一整层后必须重看画面确认效果
            else:
                reason = f"blocked_blind_chain:click->{na}"
                break
        elif pa == "hotkey":
            # 同弹窗编辑快捷键（ctrl+a / alt+n / backspace）后允许接 type_text 或安全快捷键（如 ctrl+a -> ctrl+c）
            if na == "type_text" or _is_safe_edit_hotkey(nxt):
                kept.append(nxt)
            else:
                reason = f"blocked_blind_chain:hotkey->{na}"
                break
        elif pa == "type_text":
            # 输入文本后允许接 enter/tab、保存快捷键（ctrl+s / ctrl+shift+s），或点击当前弹窗已带编号的提交按钮（如 [32]确定 / [37]保存），且触发提交/保存后立即结束本批
            nxt_keys = {k.strip().lower() for k in (nxt.keys or [])} if na == "hotkey" else set()
            if na == "hotkey" and nxt_keys in ({"enter"}, {"return"}, {"tab"}):
                kept.append(nxt)
                if _is_enter(nxt):
                    break
            elif na == "hotkey" and "ctrl" in nxt_keys and "s" in nxt_keys:
                kept.append(nxt)
                break  # 触发保存/另存为弹窗，必须立即结束本批等待弹窗！
            elif na == "click" and nxt.element_id is not None:
                kept.append(nxt)
                break  # 点击提交按钮会触发弹窗关闭/切换，必须立即结束本批！
            else:
                reason = f"blocked_blind_chain:type_text->{na}"
                break
        else:
            reason = f"blocked_blind_chain:{pa}->{na}"
            break

    return kept, reason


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
        on_ask_user: Optional[Callable[[str], None]] = None,
        on_dodge_point: Optional[Callable[[int, int], None]] = None,
        on_cursor_event: Optional[Callable[[str, int, int, str], None]] = None,
        on_finished: Optional[Callable[[bool, str, bool], None]] = None,
        model_client_override: Optional[MultimodalModelClient] = None,
    ) -> None:
        self.project_root = project_root
        self.model_config = model_config
        self.safety_guard = safety_guard
        self.on_state = on_state
        self.on_highlight = on_highlight
        self.on_clear_hud = on_clear_hud
        self.on_request_confirm = on_request_confirm
        self.on_ask_user = on_ask_user
        self.on_dodge_point = on_dodge_point
        self.on_cursor_event = on_cursor_event
        self.on_finished = on_finished

        self.client = model_client_override or MultimodalModelClient(model_config)
        self._stop_evt = threading.Event()
        self._pause_evt = threading.Event()  # set = paused
        self._confirm_evt = threading.Event()
        self._confirm_choice: str = "cancel"  # "approve" | "cancel" | "manual"
        # v3.5 Phase 2 真问答 ask_user 同步事件
        self._waiting_answer_evt = threading.Event()
        self._answer_ready_evt = threading.Event()
        self._pending_user_answer: str = ""
        self._interrupt_batch_evt = threading.Event()
        self._invalidate_cache_evt = threading.Event()
        # 统一线程安全三通道插话队列（键盘 / 本地 VAD 语音 / Gemini Live 全共用 SteerDecision）
        self._correction_queue: Deque[SteerDecision] = deque()
        self._manual_resumed_evt = threading.Event()
        self._last_task_summary: str = ""
        self._last_task_ended_at: float = 0.0
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._state_machine: Optional[TaskStateMachine] = None
        self._current_goal: str = ""
        self._stopped_goal: str = ""
        self._stopped_note: str = ""
        self._pending_focus_region: Optional[Tuple[Tuple[int, int, int, int], Any]] = None
        self._last_step_narration: str = ""
        self._physically_acting: bool = False
        # v3.6.1 跨任务桌面记忆库（滚窗短索引 + 按需原始 OCR/截图回溯）
        self.memory = ComputerMemory(max_steps=60, max_facts=10)
        # v3.6 MiniSkydive 同款开口预感知缓存（线程安全，单槽防并发堆积）
        self._precap_lock = threading.Lock()
        self._precap_cache: Optional[_PreCaptureSnapshot] = None
        self._precap_running: bool = False
        self._precap_last_ts: float = 0.0
        self._precap_done_evt = threading.Event()
        self._precap_done_evt.set()
        self._precap_uia: Optional[UIAWorkerClient] = None
        self._precap_capturer: Optional[ScreenCapturer] = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_paused(self) -> bool:
        return self._pause_evt.is_set()

    @property
    def is_waiting_for_answer(self) -> bool:
        return self._waiting_answer_evt.is_set()

    @property
    def current_goal(self) -> str:
        return self._current_goal

    @property
    def stopped_goal(self) -> str:
        return self._stopped_goal

    @property
    def has_stopped_task(self) -> bool:
        return bool((self._stopped_goal or "").strip())

    @property
    def has_resumable_task(self) -> bool:
        return bool((self.is_running and self.is_paused) or (self._stopped_goal or "").strip())

    @property
    def last_step_narration(self) -> str:
        return self._last_step_narration

    @property
    def is_physically_acting(self) -> bool:
        return self._physically_acting

    def update_model_config(self, config: ModelConfig) -> None:
        self.model_config = config
        self.client = MultimodalModelClient(config)

    def prewarm_client(self) -> bool:
        """提前预热视觉主模型跨任务 SOCKS5+TLS 连接池（供启动与开麦瞬间后台调用）。"""
        return self.client.prewarm()

    def shutdown_pool(self) -> None:
        """仅在客户端整体退出时释放全局连接池与预感知子进程。"""
        self.client.close(close_pool=True)
        with self._precap_lock:
            u = self._precap_uia
            c = self._precap_capturer
            self._precap_uia = None
            self._precap_capturer = None
            self._precap_cache = None
        if u is not None:
            try:
                u.close()
            except Exception:
                pass
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def trigger_pre_capture(self) -> bool:
        """v3.6 全双工开口预抓屏：用户刚开口说话时在后台提前跑完 抓屏+UIA+OCR，消除 S01 ~260ms 等待。"""
        if self.is_running:
            return False
        now = time.monotonic()
        with self._precap_lock:
            if self._precap_running or (now - self._precap_last_ts) < 0.9:
                return False
            self._precap_running = True
            self._precap_last_ts = now
            self._precap_done_evt.clear()
        threading.Thread(target=self._run_pre_capture_worker, daemon=True, name="speech_precapture").start()
        return True

    def _run_pre_capture_worker(self) -> None:
        try:
            check_sens = bool(self.model_config.enable_sensitive_guard)
            with self._precap_lock:
                if self._precap_capturer is None:
                    self._precap_capturer = ScreenCapturer(monitor_index=0)
                if self._precap_uia is None:
                    self._precap_uia = UIAWorkerClient(timeout_s=0.22, breaker_threshold=2, breaker_duration_s=90.0)
                capturer = self._precap_capturer
                uia_client = self._precap_uia
            frame, sens_hits = capturer.capture(check_sensitive=check_sens)
            if frame is None or (check_sens and sens_hits):
                return
            snap = capture_semantic_snapshot()
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="precap") as pool:
                fut_u = pool.submit(
                    uia_client.scan_foreground,
                    target_hwnd=snap.fg_hwnd,
                    target_process_name=snap.fg_process,
                )
                fut_o = pool.submit(recognize_image, frame.image, frame.origin_x, frame.origin_y)
                uia_res = fut_u.result()
                try:
                    ocr_lines = fut_o.result()
                except Exception:
                    ocr_lines = []
            entry = _PreCaptureSnapshot(
                created_at=time.monotonic(),
                check_sensitive=check_sens,
                fg_hwnd=snap.fg_hwnd,
                fg_title=snap.fg_title,
                fg_rect=snap.fg_rect,
                frame=frame,
                uia_res=uia_res,
                ocr_lines=ocr_lines,
            )
            with self._precap_lock:
                self._precap_cache = entry
        except Exception:
            pass
        finally:
            with self._precap_lock:
                self._precap_running = False
            self._precap_done_evt.set()

    def _consume_precapture(
        self,
        before_snap: SemanticSnapshot,
        fresh_frame: CaptureFrame,
        check_sens: bool,
        *,
        max_age_s: float = 4.5,
    ) -> Optional[_PreCaptureSnapshot]:
        """校验开口预抓屏缓存是否仍与当前屏幕一致（同窗口 + 帧差 <1.5%），命中则 S01 零感知等待。"""
        with self._precap_lock:
            entry = self._precap_cache
            self._precap_cache = None
        if entry is None:
            return None
        if (time.monotonic() - entry.created_at) > max_age_s:
            return None
        if entry.check_sensitive != check_sens:
            return None
        if (
            entry.fg_hwnd != before_snap.fg_hwnd
            or entry.fg_title != before_snap.fg_title
            or entry.fg_rect != before_snap.fg_rect
        ):
            return None
        try:
            diff = compute_image_diff(fresh_frame.image, entry.frame.image)
            if diff >= 0.015:
                return None
        except Exception:
            return None
        return entry

    def answer_ask_user(self, answer: str, grace_ms: int = 700) -> bool:
        """v3.5 Phase 2 真问答接回入口：将用户对 ask_user 的语音/文字回复直接绑定回正在运行的任务！"""
        cleaned = (answer or "").strip()
        if not cleaned or not self._waiting_answer_evt.is_set():
            return False
        with self._lock:
            self._pending_user_answer = cleaned
        self._waiting_answer_evt.clear()
        self._answer_ready_evt.set()
        self._invalidate_cache_evt.set()
        if self._state_machine is not None:
            self._state_machine.reset_loop_counters()
        if self.safety_guard:
            self.safety_guard.arm(grace_ms=grace_ms)
        self._pause_evt.clear()
        return True

    def inject_correction(
        self,
        text: str,
        source: str = "keyboard",
        grace_ms: int = 700,
        hint_steer_type: str = "",
    ) -> str:
        """v3.5 Phase 2 统一三通道插话入口（键盘 / 本地 VAD 语音 / Gemini Live 全共用）。

        自动分流：
          - "stopped"：明确急停口令；
          - "answered"：正等待 ask_user 问答时，直接将回复接回原任务；
          - "replace_goal"：明确更换目标，覆写 user_goal 并清空旧历史与状态；
          - "undo"：回退/关闭误开窗口，同时将该误开目录记入 ruled_out 防重开；
          - "refine"：原目标上的局部微调。
        """
        cleaned = (text or "").strip()
        if not cleaned:
            return "ignored"

        dec = classify_mid_task_input(
            cleaned,
            source=source,
            waiting_for_answer=self.is_waiting_for_answer,
            hint_steer_type=hint_steer_type,
        )
        if dec.steer_type == "STOP":
            self.stop()
            return "stopped"
        if dec.steer_type == "ANSWER":
            self.answer_ask_user(dec.effective_text, grace_ms=grace_ms)
            return "answered"

        # 若新纠偏文本与当前正在执行的目标完全一致，不打断当前连招也不清空历史（防复述目标切掉最后一下 Enter！）
        cur_g = (self._current_goal or "").strip()
        new_g = (dec.effective_text or dec.raw_text or "").strip()
        if cur_g and new_g and cur_g == new_g and dec.steer_type in ("REPLACE_GOAL", "REFINE"):
            return "ignored"

        with self._lock:
            self._correction_queue.append(dec)
        self._interrupt_batch_evt.set()
        self._invalidate_cache_evt.set()
        # v3.8.2 思考期说话立即切断正在等待的云端 HTTP 请求（<20ms 唤醒重规划，绝不再等 5~10s 执行旧计划！）
        try:
            self.client.abort_inflight()
        except Exception:
            pass
        if self._state_machine is not None:
            self._state_machine.reset_loop_counters()
            if self._state_machine.executed_action_steps >= self._state_machine._step_limit_ceiling - 5:
                self._state_machine.extend_step_limit(20)
        if self._pause_evt.is_set():
            if self.safety_guard:
                self.safety_guard.arm(grace_ms=grace_ms)
            self._pause_evt.clear()
        return dec.steer_type.lower()

    def pause(self) -> None:
        self._pause_evt.set()
        self._invalidate_cache_evt.set()
        if self.safety_guard:
            self.safety_guard.disarm()
        self._emit_cursor("hide", 0, 0, "")

    def resume(self, grace_ms: int = 700, extend_steps: bool = False) -> None:
        if extend_steps and self._state_machine is not None:
            self._state_machine.extend_step_limit(20)
        self._invalidate_cache_evt.set()
        self._manual_resumed_evt.set()
        if self._state_machine is not None:
            self._state_machine.reset_loop_counters()
        if self.safety_guard:
            self.safety_guard.arm(grace_ms=grace_ms)
        self._pause_evt.clear()

    def resolve_confirm(self, choice: str) -> None:
        """choice: 'approve' | 'cancel' | 'manual'"""
        self._confirm_choice = choice
        self._confirm_evt.set()

    def stop(self, wait: bool = False, timeout: float = 2.5) -> None:
        # 仅当确有正在运行中的任务被中止时，记忆其目标与最近一步播报，供圆球右下角「继续」按钮一键续跑
        if self.is_running and self._current_goal.strip() and not self._stop_evt.is_set():
            self._stopped_goal = self._current_goal.strip()
            self._stopped_note = (self._last_step_narration or "").strip()
        self._stop_evt.set()
        self._pause_evt.clear()
        self._waiting_answer_evt.clear()
        self._answer_ready_evt.set()
        self._confirm_choice = "cancel"
        self._confirm_evt.set()
        try:
            self.client.abort_inflight()
        except Exception:
            pass
        if self.safety_guard:
            self.safety_guard.disarm()
        release_all_modifiers()
        self._emit_cursor("hide", 0, 0, "")
        if (
            wait
            and self._thread is not None
            and self._thread.is_alive()
            and threading.current_thread() is not self._thread
        ):
            self._thread.join(timeout=timeout)

    def clear_stopped_task(self) -> None:
        self._stopped_goal = ""
        self._stopped_note = ""

    def resume_stopped_task(self, max_steps: int = 30) -> bool:
        """一键续跑最近一次被用户中止的任务（保留跨任务记忆与已做步骤摘要，不从头盲目重来）。"""
        goal = (self._stopped_goal or "").strip()
        if not goal:
            return False
        if self.is_running:
            if self._stop_evt.is_set() and self._thread is not None:
                self._thread.join(timeout=2.0)
            if self.is_running:
                return False
        note = (self._stopped_note or "").strip()
        hint = (
            f"刚才因用户中止停在「{note}」，用户已点继续，请基于当前真实屏幕现状直接接着完成剩余步骤。"
            if note
            else "刚才任务被用户临时中止，用户已点继续，请基于当前真实屏幕现状直接接着完成剩余步骤。"
        )
        self._last_task_summary = f"【中止后续跑】原目标：{goal}；{hint}"
        self._last_task_ended_at = time.time()
        self._stopped_goal = ""
        self._stopped_note = ""
        return self.start_task(goal, max_steps=max_steps)

    def start_task(
        self,
        user_goal: str,
        max_steps: int = 30,
        *,
        focus_region: Optional[Tuple[Tuple[int, int, int, int], Any]] = None,
    ) -> bool:
        if self.is_running:
            self.inject_correction(user_goal)
            return False
        self._stopped_goal = ""
        self._stopped_note = ""
        self._pending_focus_region = focus_region
        self._stop_evt.clear()
        self._pause_evt.clear()
        self._waiting_answer_evt.clear()
        self._answer_ready_evt.clear()
        self._pending_user_answer = ""
        self._interrupt_batch_evt.clear()
        self._invalidate_cache_evt.clear()
        self._manual_resumed_evt.clear()
        with self._lock:
            self._correction_queue.clear()
        self._current_goal = user_goal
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

    def _emit_cursor(self, kind: str, vx: int, vy: int, label: str = "") -> None:
        if self.on_cursor_event:
            try:
                self.on_cursor_event(kind, int(vx), int(vy), label)
            except Exception:
                pass

    def _wait_if_paused(self) -> bool:
        """若处于暂停态则挂起等待恢复；返回 False 表示已被终止。"""
        while self._pause_evt.is_set():
            if self._stop_evt.is_set():
                return False
            time.sleep(0.05)
        return not self._stop_evt.is_set()

    def _has_pending_corrections(self) -> bool:
        with self._lock:
            return bool(self._correction_queue)

    def _consume_corrections(self) -> List[SteerDecision]:
        with self._lock:
            if not self._correction_queue:
                return []
            items = list(self._correction_queue)
            self._correction_queue.clear()
        return items

    def _consume_correction(self) -> str:
        """向后兼容辅助方法：将队列中的插话拼为文本（测试与轻量调用兼容）。"""
        items = self._consume_corrections()
        if not items:
            return ""
        if len(items) == 1:
            return items[0].raw_text
        return "；".join(f"[{it.source}] {it.raw_text}" for it in items)

    def _ask_user_and_wait(self, question: str, tracer: TraceLogger, turn_index: int) -> Optional[str]:
        """v3.5 Phase 2 真互动问答：挂起并等待用户语音/打字回复或手动介入继续。

        返回：
          - 非空字符串：用户的真实文本回答（绑定回 TaskState.user_answers）；
          - 空字符串 ""：用户未打字而是手动处理后点了“继续”；
          - None：任务被停止。
        """
        ask_msg = (question or "需要您确认或补充信息后继续").strip()
        tracer.log_event("ask_user", {"step": turn_index, "message": ask_msg})
        with self._lock:
            self._pending_user_answer = ""
        self._answer_ready_evt.clear()
        self._waiting_answer_evt.set()
        self._pause_evt.set()
        self._invalidate_cache_evt.set()
        if self.safety_guard:
            self.safety_guard.disarm()
        self._emit_cursor("hide", 0, 0, "")
        self._emit_state("paused", f"🙋 {ask_msg[:36]}")
        if self.on_ask_user:
            try:
                self.on_ask_user(ask_msg)
            except Exception:
                pass

        try:
            while self._pause_evt.is_set() and not self._answer_ready_evt.is_set():
                if self._stop_evt.is_set():
                    return None
                time.sleep(0.05)
            if self._stop_evt.is_set():
                return None
            with self._lock:
                ans = self._pending_user_answer
                self._pending_user_answer = ""
            return ans
        finally:
            self._waiting_answer_evt.clear()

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
    def _format_elements_summary(
        elements: List[UnifiedElement],
        frame: Optional[CaptureFrame] = None,
        limit: int = 45,
    ) -> str:
        if not elements:
            return "(无结构化元素，请按 100~900 网格给整数 x, y 或 zoom_grid)"
        srect = (frame.origin_x, frame.origin_y, frame.width, frame.height) if frame is not None else None
        return " ".join(el.to_prompt_line(screen_rect=srect) for el in elements[:limit])

    def _resolve_target(
        self,
        decision: ModelDecision,
        elements_by_id: Dict[int, UnifiedElement],
        frame: CaptureFrame,
        active_zoom: Optional[ZoomCropResult],
    ) -> Tuple[Optional[Tuple[int, int]], Optional[Tuple[int, int, int, int]], Optional[UnifiedElement]]:
        """解析目标虚拟桌面物理中心点 (vx, vy) 与 HUD 绘制框 (x, y, w, h)。"""
        if decision.element_id is not None and decision.element_id in elements_by_id:
            el = elements_by_id[decision.element_id]
            l, t, r, b = el.rect
            cx = (l + r) // 2
            cy = (t + b) // 2
            return (cx, cy), (l, t, max(12, r - l), max(12, b - t)), el

        if decision.norm_x is not None and decision.norm_y is not None:
            if active_zoom is not None:
                zx = int(decision.norm_x * active_zoom.image.width)
                zy = int(decision.norm_y * active_zoom.image.height)
                vx, vy = active_zoom.to_virtual(zx, zy)
            else:
                lx = int(decision.norm_x * frame.width)
                ly = int(decision.norm_y * frame.height)
                vx, vy = frame.to_virtual(lx, ly)
            return (vx, vy), (vx - 24, vy - 24, 48, 48), None

        if decision.action == "draw_strokes" and (decision.strokes or decision.circles or decision.rects):
            phys_all = _expand_draw_decision_to_phys_strokes(decision, frame)
            all_v = [pt for st in phys_all for pt in st]
            if all_v:
                xs = [p[0] for p in all_v]
                ys = [p[1] for p in all_v]
                l, t, r, b = min(xs), min(ys), max(xs), max(ys)
                return ((l + r) // 2, (t + b) // 2), (l, t, max(24, r - l), max(24, b - t)), None

        return None, None, None

    def _run_loop(self, user_goal: str, max_steps: int) -> None:
        task_t0 = time.perf_counter()
        trace_root = os.path.join(self.project_root, "trace")
        tracer = TraceLogger(base_dir=trace_root, save_images=True)
        sm = TaskStateMachine(task_id=tracer.task_id, max_action_steps=max_steps)
        self._state_machine = sm
        active_focus = self._pending_focus_region
        self._pending_focus_region = None
        focus_virt_rect: Optional[Tuple[int, int, int, int]] = None
        focus_crop_img = None
        if active_focus is not None:
            focus_virt_rect, focus_crop_img = active_focus
            if focus_crop_img is not None:
                try:
                    tracer.save_image(focus_crop_img, "focus_crop.jpg", sync=False)
                except Exception:
                    pass
        start_meta: Dict[str, Any] = {"user_goal": user_goal, "mode": "act", "model": self.model_config.model}
        if focus_virt_rect is not None:
            start_meta["focus_region"] = list(focus_virt_rect)
        tracer.log_event("task_start", start_meta)

        capturer = ScreenCapturer(monitor_index=0)
        # 并行感知窗口：Win11 XAML 画图/Chrome UIA 常在 220~380ms 完成，放宽至 0.45s 避免连续超时触发熔断致工具栏失明！
        uia_client = UIAWorkerClient(timeout_s=0.45, breaker_threshold=3, breaker_duration_s=30.0)
        perc_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="perc")
        uia_empty_skip_until: Dict[int, float] = {}

        # v3.5 Phase 2 结构化可信工作记忆（claimed vs verified + ruled_out 死胡同 + 真问答绑定）
        task_state = TaskState(goal=user_goal)
        prior_soft_blocks: set[Tuple[int, str]] = set()
        unknown_streak = 0
        parse_error_streak = 0
        draw_strokes_turns = 0
        draw_convergence_checked = False
        stall_advice = ""
        recent_action_notes: List[str] = []
        last_missed_pos: Optional[Tuple[int, int]] = None  # 上一步点空坐标，在下一张图上画空心准星视觉闭环自纠
        # v3.8.2 错误坐标死区黑名单：防止在错误位置反复点击却死不改正（同窗切标题/切窗自动清空）
        recent_clicks: List[Tuple[int, int, int, str, bool]] = []  # (hwnd, vx, vy, intent_label, changed_win_or_popup)
        banned_click_zones: List[Tuple[int, int, int, str]] = []  # (hwnd, vx, vy, desc)
        last_seen_win_key: Tuple[int, str] = (0, "")

        feedback_from_prev = ""
        active_corrections: List[str] = []  # 去重且带步号，避免旧纠偏倒退重做
        prev_task_ctx = ""
        if self._last_task_summary and (time.time() - self._last_task_ended_at) <= 300.0:
            prev_task_ctx = self._last_task_summary
        active_zoom: Optional[ZoomCropResult] = None
        pending_recalled_image = None
        consecutive_recalls = 0
        cached_next_frame: Optional[CaptureFrame] = None
        turn_index = 0
        final_ok = False
        final_msg = "任务已结束"
        final_is_answer = False

        try:
            while not self._stop_evt.is_set():
                if not self._wait_if_paused():
                    final_msg = "任务已停止"
                    break

                turn_index += 1
                timings: Dict[str, float] = {}
                self._emit_state("thinking", "Thinking...")

                # 1. 优先复用上一轮 Settle 刚抓好的终帧（暂停恢复或收到插话后强制丢弃旧帧重新抓屏）
                if self._invalidate_cache_evt.is_set():
                    cached_next_frame = None
                    active_zoom = None
                    self._invalidate_cache_evt.clear()
                self._interrupt_batch_evt.clear()
                check_sens = bool(self.model_config.enable_sensitive_guard)
                t_cap = time.perf_counter()
                if cached_next_frame is not None:
                    frame = cached_next_frame
                    cached_next_frame = None
                    sens_hits = []
                    timings["capture_ms"] = 0.0
                else:
                    frame, sens_hits = capturer.capture(check_sensitive=check_sens)
                    timings["capture_ms"] = round((time.perf_counter() - t_cap) * 1000.0, 1)
                if check_sens and (sens_hits or frame is None):
                    hit_desc = ", ".join(f"{h.window.process_name}:{h.window.title[:20]}" for h in sens_hits[:3])
                    tracer.log_event("sensitive_window_blocked", {"hits": hit_desc})
                    self._emit_state("paused", f"🛡 敏感窗口门禁触发（{hit_desc}），已禁止上传截屏并暂停")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = "因敏感窗口保护已停止"
                        break
                    continue
                if frame is None:
                    final_msg = "抓屏失败"
                    break

                # 2. UIA 与 WinRT OCR 并行执行（S01 优先核验复用开口预抓屏缓存 -> 0ms 感知等待！）
                before_snap = capture_semantic_snapshot()
                t_perc = time.perf_counter()
                precapture_hit = False
                if turn_index == 1:
                    if not self._precap_done_evt.is_set():
                        self._precap_done_evt.wait(timeout=0.14)
                    precap = self._consume_precapture(before_snap, frame, check_sens)
                else:
                    precap = None

                if precap is not None:
                    precapture_hit = True
                    uia_res = precap.uia_res
                    ocr_lines = precap.ocr_lines
                    timings["uia_ms"] = 0.0
                    timings["ocr_ms"] = 0.0
                    timings["perc_parallel_ms"] = 0.0
                else:
                    skip_uia_empty = (
                        before_snap.fg_hwnd in uia_empty_skip_until
                        and time.monotonic() < uia_empty_skip_until[before_snap.fg_hwnd]
                    )

                    def _run_uia():
                        if skip_uia_empty:
                            from app.perception.uia_worker import UIAScanResult

                            return (
                                UIAScanResult(
                                    elements=[],
                                    hwnd=before_snap.fg_hwnd,
                                    process_name=before_snap.fg_process,
                                    elapsed_ms=0.0,
                                    skipped_circuit_breaker=True,
                                ),
                                0.0,
                            )
                        t0 = time.perf_counter()
                        r = uia_client.scan_foreground(
                            target_hwnd=before_snap.fg_hwnd,
                            target_process_name=before_snap.fg_process,
                        )
                        if not r.elements and not r.timed_out and before_snap.fg_hwnd:
                            uia_empty_skip_until[before_snap.fg_hwnd] = time.monotonic() + 45.0
                        return r, round((time.perf_counter() - t0) * 1000.0, 1)

                    def _run_ocr():
                        t0 = time.perf_counter()
                        try:
                            lines = recognize_image(frame.image, frame.origin_x, frame.origin_y)
                        except Exception:
                            lines = []
                        return lines, round((time.perf_counter() - t0) * 1000.0, 1)

                    fut_uia = perc_pool.submit(_run_uia)
                    fut_ocr = perc_pool.submit(_run_ocr)
                    uia_res, timings["uia_ms"] = fut_uia.result()
                    ocr_lines, timings["ocr_ms"] = fut_ocr.result()
                    timings["perc_parallel_ms"] = round((time.perf_counter() - t_perc) * 1000.0, 1)

                # 仅在用户主动开启敏感门禁时拦截密码框
                if check_sens and any(el.is_password and el.has_focus for el in uia_res.elements):
                    tracer.log_event("password_focus_blocked", {"fg_title": before_snap.fg_title})
                    self._emit_state("paused", "🔒 检测到键盘焦点在密码框内，已暂停上传截屏，请亲自输入后点继续")
                    self.pause()
                    if not self._wait_if_paused():
                        final_msg = "密码保护已停止"
                        break
                    continue

                # 先判断画图模式：画图工具栏含工具+画笔+形状+双排色板，放宽至 Top 75 确保橡皮擦/画笔/全部色块均有精准红色 UIA 编号！
                in_drawing_mode = _is_drawing_context(user_goal, before_snap.fg_process, before_snap.fg_title)
                fg_is_desktop = (before_snap.fg_title or "").strip().lower() in ("program manager", "")
                fuse_max_el = 75 if in_drawing_mode else 45
                fused = fuse_elements(
                    uia_res.elements,
                    ocr_lines,
                    max_elements=fuse_max_el,
                    priority_rect=(None if fg_is_desktop else before_snap.fg_rect),
                )
                elements_by_id = {e.id: e for e in fused}

                # 动态分辨率：常规步用 1152px + MEDIUM（快 ~500ms 且 Token 减半）；
                # 仅在自绘无编号窗（UIA<5）、点空洋红叉纠偏、桌面首步、画图创作或局部放大时升档 1280px + HIGH！
                high_detail = bool(
                    in_drawing_mode
                    or active_zoom is not None
                    or last_missed_pos is not None
                    or len(uia_res.elements) < 5
                    or (turn_index == 1 and fg_is_desktop)
                )
                som_target_edge = 1280 if high_detail else min(1152, self.model_config.max_image_edge)

                # 先缩图到模型实际尺寸再 1:1 锐利绘制角标、100~900（画图模式叠加 50 细格）网线与错误禁点红叉，杜绝二次缩放变糊！
                cur_win_key = (before_snap.fg_hwnd, before_snap.fg_title)
                if last_seen_win_key[0] and cur_win_key != last_seen_win_key:
                    banned_click_zones = [b for b in banned_click_zones if b[0] == before_snap.fg_hwnd]
                    recent_clicks = [r for r in recent_clicks if r[0] == before_snap.fg_hwnd]
                last_seen_win_key = cur_win_key
                active_ban_pts = [(bx, by) for bh, bx, by, _ in banned_click_zones if bh == before_snap.fg_hwnd]

                if active_zoom is not None:
                    image_for_model = active_zoom.image
                    is_zoom_turn = True
                elif fused:
                    image_for_model = render_som_image(
                        frame.image,
                        fused,
                        frame.origin_x,
                        frame.origin_y,
                        draw_ruler=True,
                        drawing_mode=in_drawing_mode,
                        missed_click_virtual=last_missed_pos,
                        banned_clicks_virtual=active_ban_pts,
                        target_max_edge=som_target_edge,
                    )
                    is_zoom_turn = False
                else:
                    image_for_model = render_coarse_grid(frame.image, cols=6, rows=4)
                    is_zoom_turn = False

                before_path = tracer.save_image(frame.image, f"step_{turn_index:02d}_before.png")
                som_path = tracer.save_image(image_for_model, f"step_{turn_index:02d}_model_in.png")

                # 3. 统一单脑规划下一步严格 JSON 动作（无冗余思考脑调用，零幻觉路线干扰）
                new_correction = ""
                steers = self._consume_corrections()
                for st in steers:
                    if st.steer_type == "REPLACE_GOAL":
                        # 真正覆写 user_goal，彻底清空旧历史、旧死胡同，绝不新旧目标互殴！
                        old_goal = user_goal
                        user_goal = st.effective_text or st.raw_text
                        self._current_goal = user_goal
                        task_state.reset_for_new_goal(user_goal)
                        self.client.reset_history()
                        active_corrections.clear()
                        prior_soft_blocks.clear()
                        sm.reset_loop_counters()
                        last_missed_pos = None
                        unknown_streak = 0
                        draw_strokes_turns = 0
                        draw_convergence_checked = False
                        banned_click_zones.clear()
                        recent_clicks.clear()
                        stall_advice = ""
                        feedback_from_prev = f"【已切换全新目标】请完全忘掉之前任务，立刻开始执行新目标：{user_goal}"
                        tracer.log_event(
                            "goal_replaced",
                            {"step": turn_index, "old_goal": old_goal[:80], "new_goal": user_goal[:100], "source": st.source},
                        )
                    elif st.steer_type == "UNDO":
                        # 若前台是误开的资源管理器文件夹（或刚打开过的文件夹），自动写入 ruled_out 严禁原地重开！
                        cur_folder = _extract_explorer_folder_name(before_snap.fg_title)
                        if cur_folder:
                            task_state.add_ruled_out(
                                cur_folder,
                                "用户要求关闭/回退此文件夹，确认无目标，禁止重复打开",
                                turn_index,
                                scope="open_target",
                            )
                        elif task_state.opened_folders:
                            last_f = task_state.opened_folders[-1]
                            task_state.add_ruled_out(
                                last_f,
                                "已打开检查且用户要求回退关闭，禁止重复打开",
                                turn_index,
                                scope="open_target",
                            )
                        new_correction = st.raw_text
                        norm_new = st.raw_text[:24]
                        if not any(norm_new in old for old in active_corrections):
                            active_corrections.append(f"[第{turn_index}步·回退] {st.raw_text}")
                        tracer.log_event("user_correction", {"step": turn_index, "steer_type": "UNDO", "text": st.raw_text})
                    else:
                        # REFINE：保留原目标，同时提供逃生口（若用户显式点名某死胡同则解除封锁）
                        task_state.unblock_if_mentioned(st.raw_text)
                        new_correction = st.raw_text
                        norm_new = st.raw_text[:24]
                        if not any(norm_new in old for old in active_corrections):
                            active_corrections.append(f"[第{turn_index}步] {st.raw_text}")
                        tracer.log_event("user_correction", {"step": turn_index, "steer_type": "REFINE", "text": st.raw_text})
                if self._manual_resumed_evt.is_set():
                    self._manual_resumed_evt.clear()
                    resume_note = "用户刚才手动暂停并可能亲自修正了画面，请以当前最新截图为准，不要覆盖用户刚改好的内容，直接继续完成剩余目标。"
                    feedback_from_prev = f"{resume_note} {feedback_from_prev}".strip()
                l_w, t_w, r_w, b_w = before_snap.fg_rect
                rect_hint = (
                    f" rect=({l_w}..{r_w},{t_w}..{b_w}) / screen={frame.width}x{frame.height}"
                    if (r_w > l_w and b_w > t_w and (before_snap.fg_title or "").lower() != "program manager")
                    else ""
                )
                win_ctx = f"[{before_snap.fg_process}] {before_snap.fg_title}{rect_hint}"
                el_limit = 75 if in_drawing_mode else 45
                ban_prompt_suffix = ""
                if active_ban_pts:
                    ban_coords_str = ", ".join(
                        f"({int(round(((bx - frame.origin_x) / float(max(1, frame.width))) * 1000))},"
                        f"{int(round(((by - frame.origin_y) / float(max(1, frame.height))) * 1000))})"
                        for bx, by in active_ban_pts[-4:]
                    )
                    ban_prompt_suffix = (
                        f" 【本窗红叉 BAN 禁点区（已证实点歪/无效，代码将强制拒收，严禁再点这些坐标周围 40px！）】: {ban_coords_str}"
                    )

                def _on_model_retry(cur: int, tot: int, reason_tag: str) -> None:
                    r = str(reason_tag or "").lower()
                    if "timeout" in r:
                        msg_r = f"模型响应超时，正在重试 ({cur}/{tot})..."
                    elif "http_429" in r:
                        msg_r = f"模型请求限流，正在重试 ({cur}/{tot})..."
                    else:
                        msg_r = f"模型连接中断，正在重连 ({cur}/{tot})..."
                    self._emit_state("reconnecting", msg_r)

                focus_norm_box: Optional[Tuple[int, int, int, int]] = None
                if focus_virt_rect is not None and frame.width > 0 and frame.height > 0:
                    fx, fy, fw, fh = focus_virt_rect
                    nx1 = max(0, min(1000, int(round((fx - frame.origin_x) * 1000.0 / frame.width))))
                    ny1 = max(0, min(1000, int(round((fy - frame.origin_y) * 1000.0 / frame.height))))
                    nx2 = max(nx1 + 1, min(1000, int(round((fx + fw - frame.origin_x) * 1000.0 / frame.width))))
                    ny2 = max(ny1 + 1, min(1000, int(round((fy + fh - frame.origin_y) * 1000.0 / frame.height))))
                    focus_norm_box = (nx1, ny1, nx2, ny2)

                def _call_plan() -> ModelDecision:
                    return self.client.plan_next_action(
                        user_goal=user_goal,
                        step_index=turn_index,
                        image=image_for_model,
                        elements_summary=self._format_elements_summary(fused, frame, limit=el_limit),
                        window_context=win_ctx,
                        feedback_from_prev=(feedback_from_prev + ban_prompt_suffix).strip(),
                        is_zoomed_crop=is_zoom_turn,
                        high_detail=high_detail,
                        user_correction=new_correction,
                        active_corrections=active_corrections,
                        previous_task_context=prev_task_ctx if turn_index == 1 else "",
                        task_state_block=task_state.to_prompt_block(turn_index),
                        memory_index_block=self.memory.to_compact_index_block(),
                        recalled_image=pending_recalled_image,
                        focus_region_norm=focus_norm_box,
                        focus_crop_image=focus_crop_img if turn_index == 1 else None,
                        stall_advice=stall_advice,
                        drawing_mode=in_drawing_mode,
                        on_retry=_on_model_retry,
                    )

                self.client.clear_abort()
                if self._has_pending_corrections():
                    self._emit_state("thinking", "Thinking...")
                    continue
                try:
                    decision = _call_plan()
                except ModelRequestAborted:
                    if self._stop_evt.is_set():
                        final_msg = "任务已停止"
                        break
                    tracer.log_event("think_aborted_for_steer", {"step": turn_index})
                    self._emit_state("thinking", "Thinking...")
                    continue
                except Exception as e:
                    err_low = str(e).lower()
                    is_transient = any(
                        k in err_low
                        for k in ("timed out", "timeout", "eof", "reset", "broken pipe", "remotely closed", "connection", "502", "503", "504", "429")
                    )
                    if is_transient and not self._stop_evt.is_set() and not self._has_pending_corrections():
                        tracer.log_event("model_retry_recovery", {"step": turn_index, "error": str(e)[:180]})
                        retry_msg = "模型响应超时，正在重连..." if ("timeout" in err_low or "timed out" in err_low) else "模型连接中断，正在重连..."
                        self._emit_state("reconnecting", retry_msg)
                        self.client.flush_connection_pool()
                        time.sleep(0.35)
                        self.client.clear_abort()
                        try:
                            decision = _call_plan()
                        except ModelRequestAborted:
                            if self._stop_evt.is_set():
                                final_msg = "任务已停止"
                                break
                            tracer.log_event("think_aborted_for_steer", {"step": turn_index})
                            self._emit_state("thinking", "Thinking...")
                            continue
                        except Exception as e2:
                            tracer.log_event("model_error", {"step": turn_index, "error": str(e2)})
                            short_e2 = "请求超时" if ("timeout" in str(e2).lower() or "timed out" in str(e2).lower()) else str(e2)[:40]
                            self._emit_state("error", f"模型已断连：{short_e2}")
                            final_msg = f"模型已断连：{short_e2}"
                            break
                    else:
                        if self._stop_evt.is_set():
                            final_msg = "任务已停止"
                            break
                        if self._has_pending_corrections():
                            tracer.log_event("think_aborted_for_steer", {"step": turn_index})
                            self._emit_state("thinking", "Thinking...")
                            continue
                        tracer.log_event("model_error", {"step": turn_index, "error": str(e)})
                        short_e = "请求超时" if ("timeout" in err_low or "timed out" in err_low) else str(e)[:40]
                        self._emit_state("error", f"模型已断连：{short_e}")
                        final_msg = f"模型已断连：{short_e}"
                        break

                # v3.8.2 思后过期决策守卫：若思考刚结束瞬间用户已经插话，立刻丢弃过期的旧动作，绝不执行错点击！
                if self._stop_evt.is_set():
                    final_msg = "任务已停止"
                    break
                if self._has_pending_corrections():
                    tracer.log_event("stale_decision_discarded_for_steer", {"step": turn_index, "discarded_action": decision.action})
                    self._emit_state("thinking", "Thinking...")
                    continue
                stall_advice = ""
                pending_recalled_image = None
                if decision.claimed_stage:
                    task_state.claimed_stage = decision.claimed_stage
                if decision.memory_note:
                    self.memory.record_fact(
                        decision.memory_note,
                        source_window=f"{before_snap.fg_process}:{before_snap.fg_title[:20]}",
                    )
                timings["model_ms"] = round(decision.latency_ms, 1)

                # 模型返回格式异常（连续 4 次解析失败则优雅退出并清晰提示，避免死循环或静默卡死）
                if decision.parse_error:
                    parse_error_streak += 1
                    feedback_from_prev = (
                        f"你上次输出无法解析（{decision.parse_error}），请立刻停止长思考，严格只输出 1 个含 action 键的单行合法 JSON 对象。"
                    )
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
                    if parse_error_streak >= 4:
                        final_msg = "模型连续未输出合法动作指令，请重试或在设置中切换模型"
                        tracer.log_event("task_fail", {"step": turn_index, "message": final_msg, "reason": "consecutive_parse_errors"})
                        self._emit_clear()
                        self._emit_state("error", final_msg)
                        break
                    continue
                parse_error_streak = 0

                # 终止/询问/放大类非物理动作处理（全部落盘模型耗时与 Token，彻底消除“步外耗时黑洞”）
                if decision.action == "done":
                    final_ok = True
                    final_msg = decision.message_to_user or "任务已完成"
                    q_kws = (
                        "查看", "查一下", "告诉我", "多少", "什么", "哪些", "推荐", "新闻",
                        "总结", "分辨率", "缩放", "尺寸", "介绍", "解释", "为什么", "怎么",
                        "翻译", "意思", "区别", "?", "？",
                    )
                    # 三层分层：只有极简短操作回执（如“已打开微信”<=18字）不弹大框；但凡稍长或需要解释/查资料一律弹可拖动大框！
                    is_trivial_receipt = (
                        final_msg.startswith(("已打开", "已成功打开", "已完成", "已关闭", "已切换", "已保存", "已搜索", "任务已完成"))
                        and len(final_msg) <= 18
                        and ("\n" not in final_msg)
                    )
                    final_is_answer = (not is_trivial_receipt) and (
                        bool(decision.is_answer_card)
                        or (focus_virt_rect is not None and len(final_msg) >= 6)
                        or len(final_msg) >= 22
                        or ("\n" in final_msg)
                        or any(k in user_goal for k in q_kws)
                    )
                    self._last_step_narration = final_msg[:36]
                    done_mem_id = self.memory.record_step(
                        task_id=tracer.task_id,
                        step_index=turn_index,
                        fg_process=before_snap.fg_process,
                        fg_title=before_snap.fg_title,
                        goal=user_goal,
                        action_summary=f"done:{final_msg[:40]}",
                        ocr_lines=ocr_lines,
                        image_path=before_path or "",
                    )
                    if len(final_msg) >= 8:
                        self.memory.record_fact(
                            f"[{user_goal[:24]}] {final_msg}",
                            source_window=f"{before_snap.fg_process}:{before_snap.fg_title[:20]}",
                            mem_id=done_mem_id,
                        )
                    tracer.log_event(
                        "task_done",
                        {
                            "step": turn_index,
                            "message": final_msg,
                            "is_answer": final_is_answer,
                            "model_ms": round(decision.latency_ms, 1),
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                            "media_resolution": decision.media_resolution,
                        },
                    )
                    self._emit_cursor("hide", 0, 0, "")
                    self._emit_clear()
                    self._emit_state("idle", f"✅ {final_msg}")
                    break

                if decision.action == "fail":
                    final_msg = decision.message_to_user or decision.thought or "模型判定无法继续"
                    tracer.log_event("task_fail", {"step": turn_index, "message": final_msg})
                    self._emit_clear()
                    self._emit_state("stopped", f"⚠️ {final_msg}")
                    break

                if decision.action == "target_not_found":
                    task_state.not_found_count += 1
                    nf_msg = decision.message_to_user or decision.thought or "当前界面未找到目标文件或控件"
                    tracer.log_event(
                        "target_not_found",
                        {
                            "step": turn_index,
                            "count": task_state.not_found_count,
                            "search_attempts": task_state.search_attempts,
                            "message": nf_msg[:180],
                            "model_ms": round(decision.latency_ms, 1),
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                        },
                    )
                    # 允许最多扩大搜索 1 次；若已搜过或连续 2 次未找到，强制触发真互动 ask_user 止损（杜绝指鹿为马！）
                    if task_state.search_attempts == 0 and task_state.not_found_count == 1:
                        feedback_from_prev = (
                            f"已记录当前位置未找到目标（{nf_msg[:60]}）。允许你扩大范围搜索 1 次"
                            "（如按 Win+S 搜索文件名或使用资源管理器搜索框）；若仍找不到请再次返回 target_not_found 或 ask_user，严禁打开无关文件！"
                        )
                        active_zoom = None
                        continue
                    ans = self._ask_user_and_wait(
                        f"{nf_msg}——请直接开口或打字告诉我准确文件名/存放位置（或说取消）",
                        tracer,
                        turn_index,
                    )
                    if ans is None:
                        final_msg = "已取消任务"
                        break
                    if ans:
                        task_state.add_user_answer(ans)
                        feedback_from_prev = f"用户已回答补充信息：「{ans}」。请严格按用户最新回答继续执行！"
                    else:
                        feedback_from_prev = "用户已手动处理并继续，请观察最新屏幕。"
                    active_zoom = None
                    continue

                if decision.action == "ask_user":
                    ask_msg = decision.message_to_user or "需要您补充信息或手动介入后继续"
                    ans = self._ask_user_and_wait(ask_msg, tracer, turn_index)
                    if ans is None:
                        final_msg = "已取消任务"
                        break
                    if ans:
                        task_state.add_user_answer(ans)
                        feedback_from_prev = f"用户已回答您刚才的提问：「{ans}」。请严格根据用户回答继续执行！"
                    else:
                        feedback_from_prev = "用户已完成手动介入并继续任务，请重新观察最新屏幕。"
                    active_zoom = None
                    continue

                if decision.action == "recall_memory":
                    consecutive_recalls += 1
                    if consecutive_recalls > 2:
                        feedback_from_prev = "已连续回溯 2 次记忆，请直接使用已有信息在当前界面执行下一步物理操作！"
                    else:
                        rec = self.memory.recall(
                            decision.memory_query or user_goal,
                            include_image=decision.memory_include_image,
                        )
                        tracer.log_event(
                            "memory_recalled",
                            {
                                "step": turn_index,
                                "query": (decision.memory_query or user_goal)[:80],
                                "include_image": decision.memory_include_image,
                                "found": rec.found,
                                "matched_ids": rec.matched_ids,
                                "has_image": rec.image is not None,
                                "model_ms": round(decision.latency_ms, 1),
                                "prompt_tokens": decision.prompt_tokens,
                                "completion_tokens": decision.completion_tokens,
                            },
                        )
                        feedback_from_prev = rec.text_for_model
                        pending_recalled_image = rec.image
                        self._emit_state("thinking", f"🧠 已调取历史记忆：{','.join(rec.matched_ids) or '摘要'}…")
                    active_zoom = None
                    continue

                consecutive_recalls = 0

                if decision.action == "zoom_grid":
                    if decision.norm_x is not None and decision.norm_y is not None:
                        center_v = frame.to_virtual(
                            int(decision.norm_x * frame.width),
                            int(decision.norm_y * frame.height),
                        )
                        zoom_target = center_v
                        zoom_desc = f"({int(round(decision.norm_x * 1000))},{int(round(decision.norm_y * 1000))})"
                    else:
                        zoom_target = decision.grid_cell or "B3"
                        zoom_desc = str(zoom_target)
                    active_zoom = crop_and_zoom(
                        frame.image,
                        frame.origin_x,
                        frame.origin_y,
                        zoom_target,
                        cols=6,
                        rows=4,
                        crop_size=360,
                        zoom=2.5,
                    )
                    feedback_from_prev = f"已为你裁剪放大区域 {zoom_desc}（2.5倍），请在该放大图内直接返回精确的 0~1000 整数坐标 x, y。"
                    self._emit_state("thinking", f"🔍 局部放大 {zoom_desc} 进行精瞄…")
                    continue

                if decision.action == "wait":
                    ms = min(3000, max(200, decision.wait_ms or 800))
                    self._emit_state("acting", f"⏳ 等待界面加载（{ms}ms）…")
                    time.sleep(ms / 1000.0)
                    feedback_from_prev = f"已等待 {ms}ms。"
                    active_zoom = None
                    continue

                # 4–8. 代码级防跨状态盲打截断 + 物理坐标级死循环熔断 + 逐步执行
                raw_sub_actions = decision.batch_actions if decision.batch_actions else [decision]
                sub_actions, sanitize_reason = sanitize_action_batch(raw_sub_actions)
                if sanitize_reason:
                    tracer.log_event(
                        "batch_sanitized",
                        {
                            "step": turn_index,
                            "reason": sanitize_reason,
                            "orig_len": len(raw_sub_actions),
                            "kept_len": len(sub_actions),
                        },
                    )

                def _sub_sig(sd: ModelDecision) -> str:
                    if sd.action == "draw_strokes" and (sd.strokes or sd.circles or sd.rects):
                        n_tot = len(sd.strokes or []) + len(sd.circles or []) + len(sd.rects or [])
                        if sd.strokes:
                            s0 = sd.strokes[0][0]
                            se = sd.strokes[-1][-1]
                            return f"draw_strokes:n{n_tot}:{int(s0[0]*100)},{int(s0[1]*100)}->{int(se[0]*100)},{int(se[1]*100)}"
                        if sd.circles:
                            c0 = sd.circles[0]
                            return f"draw_strokes:c{n_tot}:{int(c0[0]*100)},{int(c0[1]*100)},r{int(c0[2]*100)}"
                        r0 = (sd.rects or [(0.0, 0.0, 0.0, 0.0)])[0]
                        return f"draw_strokes:r{n_tot}:{int(r0[0]*100)},{int(r0[1]*100)}"
                    pos, _, _ = self._resolve_target(sd, elements_by_id, frame, active_zoom)
                    if pos is not None:
                        # 统一按真实物理坐标量化签名，彻底堵住 OCR 编号 23/24 来回跳动绕过熔断！
                        return f"{sd.action}:pt{pos[0] // 24},{pos[1] // 24}"
                    if sd.keys:
                        return f"{sd.action}:k{'+'.join(sd.keys)}"
                    return f"{sd.action}:{(sd.text or '')[:12]}"

                turn_sig = f"{before_snap.fg_hwnd}:" + "+".join(_sub_sig(sd) for sd in sub_actions)
                stable_sig = f"{(before_snap.fg_process or 'desk').lower()}:" + "+".join(_sub_sig(sd) for sd in sub_actions)

                # v3.5 零误杀代码级硬校验 + Phase 2 代码级操作前证据门禁（彻底杜绝敲错聊天框 / 指鹿为马 / 重开死胡同）
                resolved_positions_chk: List[Optional[Tuple[int, int]]] = []
                target_err = None
                for sd_chk in sub_actions:
                    sd_pos_chk, _, _ = self._resolve_target(sd_chk, elements_by_id, frame, active_zoom)
                    resolved_positions_chk.append(sd_pos_chk)
                    if target_err is None:
                        target_err = validate_action_target(sd_chk, elements_by_id, frame, resolved_pos=sd_pos_chk)
                first_pos_chk = resolved_positions_chk[0] if resolved_positions_chk else None
                if target_err:
                    tracer.log_event(
                        "target_validation_blocked",
                        {
                            "step": turn_index,
                            "element_id": sub_actions[0].element_id,
                            "raw_coord": sub_actions[0].raw_coord,
                            "reason": target_err[:160],
                            "model_ms": round(decision.latency_ms, 1),
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                        },
                    )
                    feedback_from_prev = target_err
                    self._emit_state("thinking", "🛡 拦下非法坐标/越界编号，重新精瞄…")
                    continue

                ev_gate = check_pre_action_evidence(
                    sub_actions=sub_actions,
                    resolved_positions=resolved_positions_chk,
                    elements_by_id=elements_by_id,
                    uia_elements=uia_res.elements,
                    fg_process=before_snap.fg_process,
                    fg_title=before_snap.fg_title,
                    task_state=task_state,
                    current_turn=turn_index,
                    prior_soft_blocks=prior_soft_blocks,
                    fg_hwnd=before_snap.fg_hwnd,
                )
                if not ev_gate.allowed:
                    tracer.log_event(
                        "evidence_gate_blocked",
                        {
                            "step": turn_index,
                            "code": ev_gate.code,
                            "actual_name": ev_gate.actual_element_name,
                            "reason": ev_gate.reason[:180],
                            "model_ms": round(decision.latency_ms, 1),
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                        },
                    )
                    feedback_from_prev = ev_gate.reason
                    self._emit_state("thinking", f"🛡 证据门禁拦截（{ev_gate.code}），重新决策…")
                    continue

                # 内部辅助：卡壳/循环时唤起看图 Visual Critic（支持 DONE / TRY_ALT / ZOOM / ASK_USER 四路裁决）
                def _invoke_visual_critic(stall_reason_str: str) -> str:
                    nonlocal final_ok, final_msg, final_is_answer, active_zoom, stall_advice, feedback_from_prev, last_missed_pos
                    self._emit_state("thinking", "🔎 检测到循环卡壳，正在看图冷静裁决…")
                    cv = run_visual_critic(
                        self.client,
                        user_goal=user_goal,
                        image=image_for_model,
                        window_context=win_ctx,
                        task_state_block=task_state.to_prompt_block(turn_index),
                        recent_actions=recent_action_notes,
                        stall_reason=stall_reason_str,
                        active_corrections=active_corrections,
                    )
                    if cv is None:
                        return "CONTINUE"
                    tracer.log_event(
                        "visual_critic",
                        {
                            "step": turn_index,
                            "verdict": cv.verdict,
                            "advice": cv.advice[:120],
                            "message": cv.message[:160],
                            "model_ms": round(cv.latency_ms, 1),
                            "prompt_tokens": cv.prompt_tokens,
                            "completion_tokens": cv.completion_tokens,
                        },
                    )
                    if cv.verdict == "DONE":
                        final_ok = True
                        final_msg = cv.message or "视觉复核确认目标已达成"
                        self._last_step_narration = final_msg[:36]
                        tracer.log_event("task_done", {"step": turn_index, "message": final_msg, "source": "visual_critic"})
                        self._emit_cursor("hide", 0, 0, "")
                        self._emit_clear()
                        self._emit_state("idle", f"✅ {final_msg}")
                        return "BREAK_DONE"
                    if cv.verdict == "ZOOM":
                        zx = cv.zoom_x if cv.zoom_x is not None else (
                            int(round(((first_pos_chk[0] - frame.origin_x) / float(max(1, frame.width))) * 1000))
                            if first_pos_chk is not None else 500
                        )
                        zy = cv.zoom_y if cv.zoom_y is not None else (
                            int(round(((first_pos_chk[1] - frame.origin_y) / float(max(1, frame.height))) * 1000))
                            if first_pos_chk is not None else 500
                        )
                        center_v = frame.to_virtual(int(zx * frame.width / 1000.0), int(zy * frame.height / 1000.0))
                        active_zoom = crop_and_zoom(
                            frame.image, frame.origin_x, frame.origin_y, center_v, crop_size=240, zoom=3.0
                        )
                        feedback_from_prev = f"视觉复核已为你局部 3× 放大 ({zx},{zy}) 区域，请仔细核实图标状态并精确点击或 done。"
                        return "CONTINUE"
                    if cv.verdict == "ASK_USER":
                        ans = self._ask_user_and_wait(
                            cv.message or "当前步骤多次未推进，请您确认目标位置或补充指令",
                            tracer,
                            turn_index,
                        )
                        if ans is None:
                            final_msg = "已取消任务"
                            return "BREAK_STOP"
                        if ans:
                            task_state.add_user_answer(ans)
                            feedback_from_prev = f"用户已回答补充信息：「{ans}」。请按此继续！"
                        else:
                            feedback_from_prev = "用户已手动处理并继续，请观察最新屏幕。"
                        return "CONTINUE"
                    if cv.advice:
                        stall_advice = cv.advice
                        last_missed_pos = None
                        feedback_from_prev = f"视觉裁判裁定旧动作无效，强制换路：{cv.advice}"
                    return "CONTINUE"

                # v3.8.2 错误坐标死区硬拦截（彻底根治“经常重复点同一错位置却死不改正”！）
                first_sub = sub_actions[0]
                if (
                    first_sub.action in ("click", "double_click", "right_click")
                    and first_pos_chk is not None
                    and not new_correction
                ):
                    vx_c, vy_c = first_pos_chk
                    already_banned = any(
                        bh == before_snap.fg_hwnd and ((vx_c - bx) ** 2 + (vy_c - by) ** 2) <= (38 ** 2)
                        for bh, bx, by, _ in banned_click_zones
                    )
                    near_recent_no_nav = any(
                        rh == before_snap.fg_hwnd
                        and (not r_changed_win)
                        and ((vx_c - rx) ** 2 + (vy_c - ry) ** 2) <= (38 ** 2)
                        for rh, rx, ry, _rlbl, r_changed_win in recent_clicks[-3:]
                    )
                    if already_banned or near_recent_no_nav:
                        nx_b = int(round(((vx_c - frame.origin_x) / float(max(1, frame.width))) * 1000))
                        ny_b = int(round(((vy_c - frame.origin_y) / float(max(1, frame.height))) * 1000))
                        if not already_banned:
                            banned_click_zones.append((before_snap.fg_hwnd, vx_c, vy_c, f"({nx_b},{ny_b})"))
                            if len(banned_click_zones) > 6:
                                banned_click_zones = banned_click_zones[-6:]
                        # 自动从真实 UIA/OCR 元素列表里检索与模型意图相符、且远离错误点的真实候选控件！
                        intent_text = f"{first_sub.intent_label or ''} {decision.thought or ''}"
                        cand_hints: List[str] = []
                        for el_c in fused:
                            if not el_c.name or len(el_c.name.strip()) < 2:
                                continue
                            ex_c, ey_c = el_c.center
                            if ((ex_c - vx_c) ** 2 + (ey_c - vy_c) ** 2) <= (45 ** 2):
                                continue
                            nm = el_c.name.strip()
                            if (nm in intent_text) or any(
                                kw in nm and kw in intent_text
                                for kw in ("画笔", "铅笔", "水彩", "形状", "颜色", "大小", "旋转", "文件", "属性", "确定", "保存", "最大化", "关闭", "搜索", "新建")
                            ):
                                ex1000 = int(round(((ex_c - frame.origin_x) / float(max(1, frame.width))) * 1000))
                                ey1000 = int(round(((ey_c - frame.origin_y) / float(max(1, frame.height))) * 1000))
                                cand_hints.append(f"[{el_c.id}]「{nm}」@{ex1000},{ey1000}")
                                if len(cand_hints) >= 3:
                                    break
                        tracer.log_event(
                            "dead_zone_click_blocked",
                            {
                                "step": turn_index,
                                "pos": [vx_c, vy_c],
                                "norm_1000": [nx_b, ny_b],
                                "already_banned": already_banned,
                                "candidates": cand_hints,
                                "model_ms": round(decision.latency_ms, 1),
                            },
                        )
                        cand_str = f" 请立刻核对并改点真实候选元素：{' / '.join(cand_hints)}！" if cand_hints else " 请大幅移开坐标或核对元素列表真实编号/改用快捷键！"
                        feedback_from_prev = (
                            f"⛔ 代码硬拦截：你刚已经点过 ({nx_b},{ny_b}) 却没有达到预期效果（极可能点歪到旁边无关图标，例如误点了「形状/五边形」而非「画笔」！）"
                            f"已将 ({nx_b},{ny_b}) 周围 40px 划为【红叉 BAN 禁点区】，绝不允许再点此处！{cand_str}"
                        )
                        self._emit_state("thinking", f"🛡 拦下重复误点 ({nx_b},{ny_b})，强制纠偏换目标…")
                        if already_banned or len([b for b in banned_click_zones if b[0] == before_snap.fg_hwnd]) >= 2:
                            c_res = _invoke_visual_critic(
                                f"执行手反复点击错误禁点坐标 ({nx_b},{ny_b}) 未改正，请肉眼指出真正目标的 0~1000 准确坐标或元素编号，严禁指回 ({nx_b},{ny_b})！"
                            )
                            if c_res in ("BREAK_DONE", "BREAK_STOP"):
                                break
                        continue

                # 跨 CONFIRMED 的 2/3 步乒乓循环硬熔断 + 看图 Visual Critic 裁决
                pp_guard = sm.check_pingpong_cycle(stable_sig)
                if not pp_guard.allowed:
                    tracer.log_event(
                        "pingpong_cycle_broken",
                        {
                            "step": turn_index,
                            "sig": stable_sig,
                            "model_ms": round(decision.latency_ms, 1),
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                        },
                    )
                    pos_hint = f"（屏幕坐标 {first_pos_chk}）" if first_pos_chk else ""
                    feedback_from_prev = (
                        f"严重警告：{pp_guard.reason} 你刚才已经反复点击位置{pos_hint}并反复触发了错误窗口/无用操作！"
                        "绝对禁止再点此坐标！请立刻换完全不同的方式，若目标不存在直接返回 target_not_found 或 ask_user！"
                    )
                    sm.record_pingpong_sig(f"forced_break_{turn_index}")
                    c_res = _invoke_visual_critic(pp_guard.reason)
                    if c_res in ("BREAK_DONE", "BREAK_STOP"):
                        break
                    continue

                cycle_guard = sm.check_turn_cycle(turn_sig, max_repeat=2)
                if not cycle_guard.allowed:
                    tracer.log_event(
                        "turn_cycle_broken",
                        {
                            "step": turn_index,
                            "sig": turn_sig,
                            "model_ms": round(decision.latency_ms, 1),
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                        },
                    )
                    pos_hint = f"（屏幕坐标 {first_pos_chk}）" if first_pos_chk else ""
                    feedback_from_prev = (
                        f"严重警告：你已连续 2 次对同一位置{pos_hint}执行 [{turn_sig}] 均无界面变化！"
                        "该目标很可能已处于目标状态（如已选中的标签或正在播放的视频）或坐标偏离！绝对禁止再点此处！"
                    )
                    sm.record_turn_sig(f"forced_replan_{turn_index}")
                    c_res = _invoke_visual_critic(cycle_guard.reason)
                    if c_res in ("BREAK_DONE", "BREAK_STOP"):
                        break
                    continue
                sm.record_turn_sig(turn_sig)
                sm.record_pingpong_sig(stable_sig)

                # 统计代码级搜索尝试次数（用于 target_not_found 1 次扩大搜索后强制止损）
                if any(
                    (sd.action == "hotkey" and {k.lower() for k in (sd.keys or [])} == {"win", "s"})
                    or (sd.action == "type_text" and any(kw in (before_snap.fg_title or "").lower() for kw in ("搜索", "search", "文件资源管理器")))
                    for sd in sub_actions
                ):
                    task_state.search_attempts += 1

                batch_notes: List[str] = []
                last_exec_res: ActionResult = ActionResult(True, "DISPATCHED")
                last_target_pos: Optional[Tuple[int, int]] = None
                last_stroke_bbox: Optional[Tuple[int, int, int, int]] = None
                last_stroke_count: int = 0
                last_target_el: Optional[UnifiedElement] = None
                last_clicked_popup: bool = False
                last_risk: RiskDecision = RiskDecision("GREEN", False, (), "")
                last_action_obj: ModelDecision = sub_actions[0]
                executed_any = False
                cur_batch_fg_title = before_snap.fg_title

                t_exec_all = time.perf_counter()
                for sub_idx, sub_dec in enumerate(sub_actions):
                    if self._stop_evt.is_set() or self._pause_evt.is_set() or self._interrupt_batch_evt.is_set():
                        break
                    if sub_dec.action in ("done", "fail", "ask_user", "zoom_grid"):
                        break

                    if sub_dec.action == "wait":
                        ms = min(2000, max(100, sub_dec.wait_ms or 300))
                        time.sleep(ms / 1000.0)
                        continue

                    target_pos, hud_rect, target_el = self._resolve_target(sub_dec, elements_by_id, frame, active_zoom)
                    active_zoom = None  # 放大图仅消费一次
                    fallback_rect = hud_rect or (
                        frame.origin_x + frame.width // 2 - 80,
                        frame.origin_y + frame.height // 2 - 30,
                        160,
                        60,
                    )

                    confirm_enabled = bool(self.model_config.enable_high_risk_confirm)
                    if confirm_enabled:
                        risk: RiskDecision = evaluate_risk(
                            sub_dec.action,
                            model_high_risk=sub_dec.is_high_risk,
                            intent_label=sub_dec.intent_label,
                            target_text=(target_el.name if target_el else ""),
                            target_control_type=(target_el.control_type if target_el else ""),
                            target_is_password=(bool(target_el.is_password) if (target_el and check_sens) else False),
                            keys=sub_dec.keys,
                            text_to_type=sub_dec.text or "",
                            fg_process=before_snap.fg_process,
                            fg_title=before_snap.fg_title,
                        )
                    else:
                        risk = RiskDecision("GREEN", False, (), "免打断直通模式")
                    last_risk = risk
                    last_action_obj = sub_dec
                    last_target_pos = target_pos
                    if sub_dec.action == "draw_strokes" and hud_rect is not None:
                        hx, hy, hw, hh = hud_rect
                        last_stroke_bbox = (hx, hy, hx + hw, hy + hh)
                        last_stroke_count = len(sub_dec.strokes or []) + len(sub_dec.circles or []) + len(sub_dec.rects or [])
                    if target_el is not None:
                        last_target_el = target_el
                    if sub_dec.action == "click" and target_pos is not None:
                        try:
                            last_clicked_popup = is_popup_or_menu_window(get_root_window_at(target_pos[0], target_pos[1]))
                        except Exception:
                            last_clicked_popup = False

                    if check_sens and risk.level == "BLOCKED_PASSWORD":
                        self._emit_highlight(fallback_rect, "密码框：请亲自输入", "act")
                        self._emit_state("paused", f"🔒 {risk.summary}")
                        self.pause()
                        feedback_from_prev = "遇到密码框已暂停，等待您亲自输入。"
                        break

                    target_key = (
                        f"el:{sub_dec.element_id}"
                        if sub_dec.element_id is not None
                        else (f"pt:{target_pos[0]//16},{target_pos[1]//16}" if target_pos else f"k:{sub_dec.keys or sub_dec.text}")
                    )
                    fp = ActionFingerprint(
                        fg_hwnd=before_snap.fg_hwnd,
                        action_type=sub_dec.action,
                        target_key=target_key,
                    )
                    need_confirm = confirm_enabled and risk.requires_confirm
                    guard = sm.check_before_dispatch(fp, is_high_risk=need_confirm, counts_as_action=True)
                    reconfirm_already_approved = False
                    if not guard.allowed:
                        tracer.log_event("guard_blocked", {"step": turn_index, "code": guard.code, "reason": guard.reason})
                        if guard.code == "LOCKED_HIGH_RISK" and confirm_enabled:
                            self._emit_highlight(fallback_rect, f"再次确认：{sub_dec.intent_label or sub_dec.action}", "act")
                            choice = self._wait_for_user_confirm(
                                fallback_rect,
                                f"⚠️ 高危动作重复执行复核：{sub_dec.intent_label or sub_dec.action}\n"
                                "该高危操作此前已尝试过一次（可能未点中）。点击「允许本次」立即重试，点「取消」暂停纠偏。",
                            )
                            if choice == "approve":
                                sm.unlock_high_risk(fp)
                                reconfirm_already_approved = True
                                if self.safety_guard:
                                    self.safety_guard.arm(grace_ms=700)
                            elif choice == "manual":
                                if self.safety_guard:
                                    self.safety_guard.arm(grace_ms=700)
                                feedback_from_prev = "该重复高危操作已由用户手动点完，请根据最新画面继续。"
                                break
                            else:
                                self._emit_state("paused", "已取消重复高危操作，请在输入框纠偏")
                                self.pause()
                                feedback_from_prev = "用户拒绝了重复高危操作，请检查界面或换方案。"
                                break
                        else:
                            self._emit_state("paused", f"🛑 {guard.reason}")
                            self.pause()
                            if guard.code == "MAX_STEPS_REACHED":
                                sm.extend_step_limit(15)
                            feedback_from_prev = f"触发安全拦截（{guard.reason}），等待用户继续。"
                            break

                    label = (sub_dec.intent_label or f"{sub_dec.action}").strip()
                    # 普通点击不再画屏幕方框；仅在需要高危弹窗确认时高亮目标框！
                    if need_confirm and not reconfirm_already_approved:
                        self._emit_highlight(fallback_rect, label, "act")
                        choice = self._wait_for_user_confirm(fallback_rect, risk.summary)
                        if choice == "cancel":
                            tracer.log_event("high_risk_cancelled", {"step": turn_index, "summary": risk.summary})
                            self._emit_state("paused", "已取消高危动作")
                            self.pause()
                            feedback_from_prev = f"用户拒绝了高危动作（{label}），请换其他方案或询问用户。"
                            break
                        if choice == "manual":
                            if self.safety_guard:
                                self.safety_guard.arm(grace_ms=700)
                            sm.mark_dispatched(fp, is_high_risk=True, counts_as_action=True)
                            feedback_from_prev = f"高危动作（{label}）已由用户手动点完，请根据最新画面继续。"
                            break
                        if self.safety_guard:
                            self.safety_guard.arm(grace_ms=700)
                        self._emit_clear()

                    if self._stop_evt.is_set() or self._pause_evt.is_set():
                        break

                    short_step = label[:20]
                    self._last_step_narration = short_step
                    self._emit_state("acting", short_step)
                    sm.mark_dispatched(fp, is_high_risk=need_confirm, counts_as_action=True)

                    self._physically_acting = True
                    try:
                        exec_res = self._execute_primitive(
                            sub_dec,
                            target_pos,
                            frame,
                            before_snap.visible_hwnds,
                            label=label,
                            target_el=(target_el or last_target_el),
                            fg_title=cur_batch_fg_title,
                        )
                    finally:
                        self._physically_acting = False
                    last_exec_res = exec_res
                    executed_any = True
                    batch_notes.append(f"{sub_dec.action}({label})={exec_res.status}")

                    if not exec_res.ok:
                        break
                    # 连招之间安全门控：
                    # 1) 若刚按了 Win+R 且后面要输入命令：实时轮询确认「运行 / Run」窗真正拿到焦点才继续打字，绝不盲打！
                    # 2) type_text 后接 enter 给 185ms 确保地址栏/输入框完成粘贴同步，其余 65ms
                    if sub_idx < len(sub_actions) - 1:
                        next_act = sub_actions[sub_idx + 1]
                        if sub_dec.action == "hotkey" and _is_win_r_hotkey(sub_dec.keys):
                            run_ready = False
                            run_deadline = time.monotonic() + 1.2
                            while time.monotonic() < run_deadline and not self._stop_evt.is_set():
                                time.sleep(0.06)
                                cur_sn = capture_semantic_snapshot()
                                t_low = (cur_sn.fg_title or "").strip().lower()
                                if cur_sn.fg_hwnd != before_snap.fg_hwnd and ("运行" in t_low or t_low == "run" or t_low.startswith("run ")):
                                    cur_batch_fg_title = cur_sn.fg_title
                                    time.sleep(0.09)
                                    run_ready = True
                                    break
                            if not run_ready:
                                batch_notes.append("aborted_run_dialog_not_focused")
                                break
                        elif sub_dec.action == "type_text" and next_act.action == "hotkey":
                            time.sleep(0.185)
                        else:
                            time.sleep(0.065)

                if not executed_any:
                    continue

                timings["exec_ms"] = round((time.perf_counter() - t_exec_all) * 1000.0, 1)

                # 9. 稳准自适应 UI Settle + 代码级浏览器白屏加载门控（杜绝看到 Untitled/Loading 急躁重点击）
                sm.mark_settling()
                last_act_type = last_action_obj.action
                proc_low = (before_snap.fg_process or "").lower()
                is_browser = any(b in proc_low for b in ("chrome", "msedge", "firefox", "brave", "opera"))
                is_enter_key = (
                    last_act_type == "hotkey"
                    and bool(last_action_obj.keys)
                    and any(k.lower() in ("enter", "return") for k in (last_action_obj.keys or []))
                )
                is_app_launch_enter = is_enter_key and any(
                    w in (cur_batch_fg_title or "").lower() for w in ("搜索", "search", "开始", "start", "运行", "run")
                )
                is_run_dialog_ok_click = (
                    last_act_type == "click"
                    and any(w in (cur_batch_fg_title or "").lower() for w in ("运行", "run"))
                    and any(w in (last_target_el.name if last_target_el else "") for w in ("确定", "OK", "ok"))
                )
                media_toggle_mode = _detect_media_toggle_mode(
                    user_goal=user_goal,
                    active_corrections=active_corrections,
                    action_obj=last_action_obj,
                    fg_process=before_snap.fg_process,
                    fg_title=before_snap.fg_title,
                )
                wait_page = is_browser and (last_act_type == "click" or is_enter_key) and (not media_toggle_mode)
                wait_win_event = (
                    (last_act_type == "hotkey" and _is_dialog_trigger_hotkey(last_action_obj.keys))
                    or (last_act_type == "click" and last_clicked_popup)
                )
                if media_toggle_mode in ("pause", "play"):
                    # 媒体播/停开关：先等 170ms 生效，再隔 230ms 对比两帧画面动态率，100% 物理实证视频已冻结或仍在播放！
                    hw_ms, poll_ms, mw_ms = 170, 230, 860
                elif last_act_type == "double_click" or is_app_launch_enter or is_run_dialog_ok_click:
                    # 启动全新 Win11 UWP/桌面应用（如画图/记事本/Chrome）多给 620ms 首屏渲染，避免拍到半白壳窗！
                    hw_ms, poll_ms, mw_ms = 620, 80, 1500
                elif last_act_type == "draw_strokes":
                    # 画布落墨与鼠标同步渲染，70ms 极速稳定即可进入下一轮
                    hw_ms, poll_ms, mw_ms = 70, 50, 320
                elif last_act_type == "right_click":
                    hw_ms, poll_ms, mw_ms = 340, 70, 900
                elif wait_win_event:
                    hw_ms, poll_ms, mw_ms = 120, 70, 950
                elif is_browser and is_enter_key:
                    hw_ms, poll_ms, mw_ms = 360, 80, 1200
                else:
                    hw_ms, poll_ms, mw_ms = 110, 65, 620

                settle_res = wait_for_ui_settle(
                    capturer,
                    hard_wait_ms=hw_ms,
                    poll_interval_ms=poll_ms,
                    max_wait_ms=mw_ms,
                    required_static_frames=1,
                    check_sensitive=check_sens,
                    wait_for_page_load=wait_page,
                    page_load_max_ms=2000,
                    wait_for_window_event=wait_win_event,
                    before_fg_hwnd=before_snap.fg_hwnd,
                    before_visible_count=len(before_snap.visible_hwnds),
                    event_max_wait_ms=900,
                    fg_rect=before_snap.fg_rect,
                    should_abort=lambda: self._stop_evt.is_set() or self._pause_evt.is_set(),
                )
                timings["settle_ms"] = round(settle_res.elapsed_ms, 1)
                if settle_res.frame is not None and not settle_res.sensitive_hits and not settle_res.aborted:
                    cached_next_frame = settle_res.frame

                # 10. 双层语义后置校验（Layer 1 ActionVerifier + Layer 2 GoalVerifier 更新可信 TaskState）
                sm.mark_observing()
                after_snap = capture_semantic_snapshot()
                after_img = settle_res.frame.image if settle_res.frame else None
                after_path = tracer.save_image(after_img, f"step_{turn_index:02d}_after.png")

                ver = verify_action(
                    action_type=last_action_obj.action,
                    exec_result=last_exec_res,
                    before_snap=before_snap,
                    after_snap=after_snap,
                    before_image=frame.image,
                    after_image=after_img,
                    origin_x=frame.origin_x,
                    origin_y=frame.origin_y,
                    target_pos=last_target_pos,
                    stroke_bbox_virtual=last_stroke_bbox,
                    stroke_count=last_stroke_count,
                    baseline_motion_ratio=settle_res.center_motion_ratio,
                    post_settle_diff=settle_res.last_diff,
                    is_dynamic_screen=settle_res.is_dynamic_screen,
                    media_toggle_mode=media_toggle_mode,
                )
                if last_action_obj.action == "draw_strokes" and ver.status == "CONFIRMED":
                    draw_strokes_turns += 1
                if last_action_obj.action in ("click", "double_click", "right_click") and last_target_pos is not None:
                    changed_win_or_popup = (
                        after_snap.fg_hwnd != before_snap.fg_hwnd
                        or after_snap.fg_title != before_snap.fg_title
                        or bool(after_snap.visible_hwnds - before_snap.visible_hwnds)
                    )
                    recent_clicks.append(
                        (
                            before_snap.fg_hwnd,
                            last_target_pos[0],
                            last_target_pos[1],
                            last_action_obj.intent_label or last_action_obj.action,
                            changed_win_or_popup,
                        )
                    )
                    if len(recent_clicks) > 6:
                        recent_clicks = recent_clicks[-6:]
                    if ver.status == "UNKNOWN" and ver.local_frame_diff < 0.003:
                        nx_u = int(round(((last_target_pos[0] - frame.origin_x) / float(max(1, frame.width))) * 1000))
                        ny_u = int(round(((last_target_pos[1] - frame.origin_y) / float(max(1, frame.height))) * 1000))
                        banned_click_zones.append((before_snap.fg_hwnd, last_target_pos[0], last_target_pos[1], f"({nx_u},{ny_u})"))
                        if len(banned_click_zones) > 6:
                            banned_click_zones = banned_click_zones[-6:]
                update_verified_task_state(
                    task_state,
                    action_type=last_action_obj.action,
                    before_snap=before_snap,
                    after_snap=after_snap,
                    ver=ver,
                    is_dynamic_screen=settle_res.is_dynamic_screen,
                    center_motion_ratio=settle_res.center_motion_ratio,
                )
                sm.mark_outcome(ver.status)
                recent_action_notes.append(f"S{turn_index}: {'; '.join(batch_notes)} -> {ver.status}")
                if len(recent_action_notes) > 8:
                    recent_action_notes = recent_action_notes[-8:]
                micro_change_note = ""
                if ver.status == "UNKNOWN":
                    unknown_streak += 1
                    # 若点击处已有细微像素变化（如 14px 单选框/勾选框变色 diff>=0.003），绝不画圈也不谎报“点空”，防止把已选中按钮误点成死循环！
                    if last_action_obj.action in ("click", "double_click", "drag") and last_target_pos is not None:
                        if ver.local_frame_diff >= 0.003:
                            last_missed_pos = None
                            micro_change_note = (
                                f" 【微变核实：点击处局部像素出现细微变化（diff={ver.local_frame_diff:.4f}），"
                                "单选框/勾选框或焦点可能已切换生效！请直接看最新截图确认：若目标已选中，立刻点下一步确认按钮，严禁重复点击！】"
                            )
                        else:
                            last_missed_pos = last_target_pos
                    else:
                        last_missed_pos = None
                else:
                    unknown_streak = 0
                    last_missed_pos = None
                batch_prefix = f"连招执行[{'; '.join(batch_notes)}]；" if len(batch_notes) > 1 else ""
                san_note = "（已截断跨状态后续连招，请观察新界面继续）" if sanitize_reason else ""
                miss_note = ""
                if last_missed_pos is not None:
                    mx_1000 = int(round(((last_missed_pos[0] - frame.origin_x) / float(max(1, frame.width))) * 1000))
                    my_1000 = int(round(((last_missed_pos[1] - frame.origin_y) / float(max(1, frame.height))) * 1000))
                    miss_note = (
                        f" 【视觉复核：下张图里的洋红空心准星环 ({mx_1000},{my_1000}) 标出了上次点击位置（圆心完全留空），"
                        "请先看清圆心内控件是否已生效；若确未点中再按 0~1000 调整坐标或直接改用快捷键！】"
                    )
                draw_conv_note = ""
                if in_drawing_mode and draw_strokes_turns >= 4:
                    draw_conv_note = (
                        f" 【绘画收敛提醒】已完成 {draw_strokes_turns} 轮画布落墨，请认真审视画布："
                        "若主体、轮廓与关键细节已完整呈现，请本步直接返回 done 交卷，切勿再反复叠画细节！"
                    )
                feedback_from_prev = batch_prefix + ver.summary_for_model + san_note + micro_change_note + miss_note + draw_conv_note

                # 连续 2 步 UNKNOWN，或绘画超过 7 轮落墨尚未收尾时，唤起看图 Visual Critic 裁决（支持自动验收交卷 DONE！）
                critic_broke = False
                should_draw_check = in_drawing_mode and draw_strokes_turns >= 7 and not draw_convergence_checked
                if (unknown_streak >= 2 or should_draw_check) and after_img is not None:
                    stall_why = (
                        f"已完成 {draw_strokes_turns} 轮画布落墨，请核实画作是否已达完工标准可直接 DONE 交卷"
                        if should_draw_check
                        else "连续 2 步操作返回 UNKNOWN（无明显 OS 状态变化）"
                    )
                    if should_draw_check:
                        draw_convergence_checked = True
                    else:
                        unknown_streak = 0
                    c_img = after_img
                    cv = run_visual_critic(
                        self.client,
                        user_goal=user_goal,
                        image=c_img,
                        window_context=f"[{after_snap.fg_process}] {after_snap.fg_title}",
                        task_state_block=task_state.to_prompt_block(turn_index),
                        recent_actions=recent_action_notes,
                        stall_reason=stall_why,
                        active_corrections=active_corrections,
                    )
                    if cv is not None:
                        tracer.log_event(
                            "visual_critic",
                            {
                                "step": turn_index,
                                "verdict": cv.verdict,
                                "advice": cv.advice[:120],
                                "message": cv.message[:160],
                                "model_ms": round(cv.latency_ms, 1),
                                "prompt_tokens": cv.prompt_tokens,
                                "completion_tokens": cv.completion_tokens,
                            },
                        )
                        if cv.verdict == "DONE":
                            final_ok = True
                            final_msg = cv.message or "视觉复核确认目标已达成"
                            self._last_step_narration = final_msg[:36]
                            self.memory.record_fact(
                                f"[{user_goal[:24]}] {final_msg}",
                                source_window=f"{after_snap.fg_process}:{after_snap.fg_title[:20]}",
                            )
                            tracer.log_event("task_done", {"step": turn_index, "message": final_msg, "source": "visual_critic"})
                            self._emit_cursor("hide", 0, 0, "")
                            self._emit_clear()
                            self._emit_state("idle", f"✅ {final_msg}")
                            critic_broke = True
                        elif cv.verdict == "ZOOM":
                            zx = cv.zoom_x if cv.zoom_x is not None else 500
                            zy = cv.zoom_y if cv.zoom_y is not None else 500
                            center_v = frame.to_virtual(int(zx * frame.width / 1000.0), int(zy * frame.height / 1000.0))
                            active_zoom = crop_and_zoom(c_img, frame.origin_x, frame.origin_y, center_v, crop_size=240, zoom=3.0)
                        elif cv.verdict == "ASK_USER":
                            ans = self._ask_user_and_wait(
                                cv.message or "连续操作未见预期变化，请您确认目标位置或补充指令",
                                tracer,
                                turn_index,
                            )
                            if ans is None:
                                final_msg = "已取消任务"
                                critic_broke = True
                            elif ans:
                                task_state.add_user_answer(ans)
                                feedback_from_prev = f"用户已回答补充信息：「{ans}」。请严格按此继续！"
                        elif cv.advice:
                            stall_advice = cv.advice
                            last_missed_pos = None
                            feedback_from_prev = f"视觉裁判裁定旧动作无效，强制换路：{cv.advice}"

                if last_exec_res.status == "BLOCKED_UIPI":
                    self._emit_state("paused", "🛡️ 目标是管理员权限窗口（UIPI 拦截），请您手动点击后点继续")
                    self.pause()

                # 11. 同步沉淀步骤原始 OCR/原图到跨任务 ComputerMemory，并落盘完整 JSONL Trace
                self.memory.record_step(
                    task_id=tracer.task_id,
                    step_index=turn_index,
                    fg_process=before_snap.fg_process,
                    fg_title=before_snap.fg_title,
                    goal=user_goal,
                    action_summary="; ".join(batch_notes),
                    ocr_lines=ocr_lines,
                    image_path=before_path or "",
                )
                tracer.log_step(
                    StepTraceRecord(
                        task_id=tracer.task_id,
                        step_index=turn_index,
                        timestamp=time.time(),
                        state=sm.phase.value,
                        user_goal=user_goal,
                        action={
                            "type": last_action_obj.action,
                            "batch_size": len(batch_notes),
                            "batch_summary": batch_notes,
                            "element_id": last_action_obj.element_id,
                            "raw_coord": last_action_obj.raw_coord,
                            "target_pos": last_target_pos,
                            "text": (last_action_obj.text[:60] if last_action_obj.text else None),
                            "keys": last_action_obj.keys,
                            "clear_first": last_action_obj.clear_first,
                            "intent_label": last_action_obj.intent_label or last_action_obj.action,
                        },
                        risk=asdict(last_risk),
                        perception_meta={
                            "capture_backend": frame.backend,
                            "uia_count": len(uia_res.elements),
                            "uia_backend": uia_res.backend,
                            "uia_timed_out": uia_res.timed_out,
                            "uia_error": (uia_res.error[:80] if uia_res.error else ""),
                            "uia_cb_skipped": uia_res.skipped_circuit_breaker,
                            "ocr_count": len(ocr_lines),
                            "fused_count": len(fused),
                            "precapture_hit": precapture_hit,
                            "fg_process": before_snap.fg_process,
                            "fg_title": before_snap.fg_title[:40],
                        },
                        model_meta={
                            "model": self.model_config.model,
                            "prompt_tokens": decision.prompt_tokens,
                            "completion_tokens": decision.completion_tokens,
                            "media_resolution": decision.media_resolution,
                            "sent_image_size": decision.sent_image_size,
                            "thought": decision.thought,
                        },
                        execution_result=asdict(last_exec_res),
                        verifier_result=asdict(ver),
                        timings_ms=timings,
                        before_image=before_path,
                        som_image=som_path,
                        after_image=after_path,
                    )
                )
                if critic_broke:
                    break

        except Exception as exc:
            import traceback

            err_trace = traceback.format_exc()
            tracer.log_event("unhandled_error", {"error": str(exc), "traceback": err_trace[-1000:]})
            final_msg = f"执行异常：{exc}"
            self._emit_state("stopped", f"❌ {final_msg}")
        finally:
            capturer.close()
            uia_client.stop()
            perc_pool.shutdown(wait=False)
            # v3.5 保留跨任务 Keep-Alive 连接池（绝不在任务结束后 close，消除下个任务 S01 重复建连！）
            release_all_modifiers()
            self._emit_cursor("hide", 0, 0, "")
            if self.safety_guard:
                self.safety_guard.disarm()
            wall_clock_ms = round((time.perf_counter() - task_t0) * 1000.0, 1)
            tracer.log_event(
                "task_end",
                {
                    "ok": final_ok,
                    "message": final_msg,
                    "steps": sm.executed_action_steps,
                    "turns": turn_index,
                    "wall_clock_ms": wall_clock_ms,
                },
            )
            tracer.close()
            self._last_task_summary = f"上一轮刚结束的任务：「{user_goal[:80]}」→ 结果：{final_msg[:100]}"
            self._last_task_ended_at = time.time()
            self._current_goal = ""
            if final_ok:
                self._stopped_goal = ""
                self._stopped_note = ""
            if self.on_finished:
                self.on_finished(final_ok, final_msg, final_is_answer)

    def _execute_primitive(
        self,
        decision: ModelDecision,
        target_pos: Optional[Tuple[int, int]],
        frame: CaptureFrame,
        allowed_visible_hwnds,
        label: str = "",
        target_el: Optional[UnifiedElement] = None,
        fg_title: str = "",
    ) -> ActionResult:
        act = decision.action
        abort_fn = lambda: self._stop_evt.is_set() or self._pause_evt.is_set()
        on_frame = lambda cx, cy: self._emit_cursor("move", cx, cy, label)
        on_act = lambda k, cx, cy: self._emit_cursor(k, cx, cy, label)

        if target_pos is not None and self.on_dodge_point is not None and act in (
            "click",
            "double_click",
            "right_click",
            "drag",
            "type_text",
        ):
            try:
                self.on_dodge_point(target_pos[0], target_pos[1])
            except Exception:
                pass
        if act == "click":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            return click(
                target_pos[0],
                target_pos[1],
                button="left",
                clicks=1,
                allowed_visible_hwnds=allowed_visible_hwnds,
                on_cursor_frame=on_frame,
                on_cursor_action=on_act,
                should_abort=abort_fn,
            )
        if act == "double_click":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            return click(
                target_pos[0],
                target_pos[1],
                button="left",
                clicks=2,
                allowed_visible_hwnds=allowed_visible_hwnds,
                on_cursor_frame=on_frame,
                on_cursor_action=on_act,
                should_abort=abort_fn,
            )
        if act == "right_click":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            return click(
                target_pos[0],
                target_pos[1],
                button="right",
                clicks=1,
                allowed_visible_hwnds=allowed_visible_hwnds,
                on_cursor_frame=on_frame,
                on_cursor_action=on_act,
                should_abort=abort_fn,
            )
        if act == "hover":
            if target_pos is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing target coordinates")
            res, _ = hover(target_pos[0], target_pos[1], wait_ms=260, on_cursor_frame=on_frame, should_abort=abort_fn)
            return res
        if act == "drag":
            if target_pos is None or decision.end_norm_x is None or decision.end_norm_y is None:
                return ActionResult(False, "DEFINITE_FAIL", "missing drag start/end coordinates")
            ex, ey = frame.to_virtual(
                int(decision.end_norm_x * frame.width),
                int(decision.end_norm_y * frame.height),
            )
            return drag(target_pos[0], target_pos[1], ex, ey, on_cursor_frame=on_frame, should_abort=abort_fn)
        if act == "draw_strokes":
            phys_strokes = _expand_draw_decision_to_phys_strokes(decision, frame)
            if not phys_strokes:
                return ActionResult(False, "DEFINITE_FAIL", "missing draw_strokes points or shapes")
            return draw_strokes(phys_strokes, on_cursor_frame=on_frame, should_abort=abort_fn)
        if act == "scroll":
            pos = target_pos or frame.to_virtual(frame.width // 2, frame.height // 2)
            delta = decision.scroll_delta if decision.scroll_delta is not None else -600
            return scroll(pos[0], pos[1], delta, on_cursor_frame=on_frame, should_abort=abort_fn)
        if act == "type_text":
            if target_pos is not None:
                c_res = click(
                    target_pos[0],
                    target_pos[1],
                    button="left",
                    clicks=1,
                    on_cursor_frame=on_frame,
                    on_cursor_action=on_act,
                    should_abort=abort_fn,
                )
                if not c_res.ok:
                    return c_res
                time.sleep(0.06)
            # 不再把 AI 光标挪到用户真实鼠标位置，也不在光标旁弹文字胶囊
            # clear_first 安全护栏：仅在已确认的单行输入框/运行框/另存为框才允许先 Ctrl+A+Backspace，防止误清空正文！
            safe_clear = False
            if decision.clear_first:
                if _is_single_line_dialog_title(fg_title):
                    safe_clear = True
                elif target_el is not None and target_el.control_type in ("Edit", "ComboBox") and target_el.height <= 68:
                    safe_clear = True
            res = type_text(decision.text or "", prefer_clipboard=True, paste_wait_ms=220, clear_before=safe_clear)
            return res
        if act == "hotkey":
            return hotkey(decision.keys or [])
        return ActionResult(False, "DEFINITE_FAIL", f"unsupported primitive: {act}")
