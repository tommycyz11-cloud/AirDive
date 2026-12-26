"""v3.5 Phase 2 代码级操作前证据门禁（Pre-Action Evidence Gate）。

设计铁律（吸收 5 轮交叉评审核心共识）：
- 绝不依赖大模型在 Prompt 里“自己证明自己正确”（如自报 fg_match=true）；
- 所有阻断均基于确定性的操作系统/UIA/OCR/TaskState 证据，且严格避免全局应用名正则误杀！

包含 4 道低误杀硬门禁：
  1. WRONG_APP_FOR_TYPING：目标要求写本地代码/记事本/.txt，前台却是 Antigravity/VSCode/微信等无关聊天窗口时，
     代码级拦截直接 type_text/粘贴（根治 [10] 102126 往 Antigravity 聊天框敲贪吃蛇提示词并回车）；
  2. NON_EDITABLE_FOCUS：无目标点击的纯 type_text，若 UIA 明确报告当前焦点在 Button/Tab/ListItem 等不可编辑控件上，
     拦截一次提醒先点击输入框；
  3. LABEL_EVIDENCE_MISMATCH：逐元素字面证据核验——当在桌面/资源管理器双击某文件，且意图/observed_label 明确点名
     另一文件名，而落点命中的真实元素是完全无关的已知文档（如把 par4听力.docx 幻觉成工作周报.docx），直接拦下；
     （绝不误拦搜索框「在 文档资料 中搜索」、运行框「打开(O):」或「确定」按钮！）
  4. RULED_OUT_TARGET：目标落在 TaskState.ruled_out 活跃死胡同里（如刚关掉且确认无目标的「文档资料」），直接拦下！
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Dict, List, Optional, Sequence, Tuple

from app.agent.model_client import ModelDecision
from app.agent.task_state import TaskState, normalize_target_key
from app.perception.fusion import UnifiedElement
from app.perception.uia_worker import UIAElement


@dataclass
class EvidenceGateResult:
    allowed: bool
    code: str = "OK"
    reason: str = ""
    actual_element_name: str = ""


_LOCAL_TEXT_FILE_GOAL_KWS = ("记事本", "notepad", "文本文档", "写代码")
_LOCAL_TEXT_FILE_GOAL_RE = re.compile(r"(?<![a-z])(txt|html)(?![a-z])|编写.{0,12}代码", re.IGNORECASE)
_CHAT_OR_ASSISTANT_PROCESSES = (
    "antigravity",
    "cursor",
    "trae",
    "windsurf",
    "code",
    "wechat",
    "weixin",
    "qq",
    "dingtalk",
    "feishu",
    "lark",
    "pythonw",
    "skydive",
)
_EXPLICIT_CHAT_IDE_GOAL_KWS = (
    "antigravity",
    "vscode",
    "vs code",
    "cursor",
    "微信",
    "wechat",
    "qq",
    "发给",
    "发送给",
    "聊天",
    "消息",
    "群",
    "chatgpt",
    "gemini",
    "deepseek",
)
_DIALOG_EXACT_TITLES = {"运行", "run", "另存为", "save as", "打开", "open", "重命名", "rename", "搜索", "search"}
_DIALOG_SUBSTR_KWS = ("另存为", "save as", "重命名", "rename", "打开文件", "open file")
_NON_EDITABLE_FOCUS_TYPES = {"Button", "CheckBox", "RadioButton", "MenuItem", "TabItem", "Slider", "HeaderItem"}
_DOC_FILE_EXT_RE = re.compile(r"\.(docx?|txt|pdf|xlsx?|pptx?|md|html?|py|json|mp4|mkv|avi)$", re.IGNORECASE)
_QUOTED_NAME_RE = re.compile(r"[「『“\"]([^」』”\"]{2,24})[」』”\"]")
_SEARCH_BOX_PLACEHOLDER_KWS = ("搜索", "search", "打开(o)", "文件名", "地址")


def _find_element_at_point(
    elements_by_id: Dict[int, UnifiedElement],
    point: Optional[Tuple[int, int]],
    pad: int = 8,
) -> Optional[UnifiedElement]:
    """根据点击物理坐标 (vx, vy) 反查命中的最小覆盖元素（即使模型绕过 element_id 直接输坐标也能核验！）。"""
    if point is None or not elements_by_id:
        return None
    vx, vy = point
    best: Optional[UnifiedElement] = None
    best_area = 10**12
    for el in elements_by_id.values():
        l, t, r, b = el.rect
        if (l - pad) <= vx <= (r + pad) and (t - pad) <= vy <= (b + pad):
            area = max(1, (r - l) * (b - t))
            if area < best_area:
                best_area = area
                best = el
    return best


def _has_text_overlap(a: str, b: str) -> bool:
    na = normalize_target_key(a)
    nb = normalize_target_key(b)
    if not na or not nb:
        return True
    if na in nb or nb in na:
        return True
    # 常见 OCR 形近容错（如 QQ 读成 00）
    if (na == "qq" and nb in ("00", "oo", "qg")) or (nb == "qq" and na in ("00", "oo", "qg")):
        return True
    # 只要共享 >=1 个汉字，或共享 >=2 个有效字母数字，即视为存在字面关联（宁可放行绝不误杀）
    cjk_a = {ch for ch in na if "\u4e00" <= ch <= "\u9fff"}
    cjk_b = {ch for ch in nb if "\u4e00" <= ch <= "\u9fff"}
    if cjk_a and cjk_b and (cjk_a & cjk_b):
        return True
    alnum_a = {ch for ch in na if ch.isascii() and ch.isalnum()}
    alnum_b = {ch for ch in nb if ch.isascii() and ch.isalnum()}
    if len(alnum_a & alnum_b) >= 2:
        return True
    return False


def check_pre_action_evidence(
    *,
    sub_actions: Sequence[ModelDecision],
    resolved_positions: Sequence[Optional[Tuple[int, int]]],
    elements_by_id: Dict[int, UnifiedElement],
    uia_elements: Sequence[UIAElement],
    fg_process: str,
    fg_title: str,
    task_state: TaskState,
    current_turn: int,
    prior_soft_blocks: Optional[set[Tuple[int, str]]] = None,
    fg_hwnd: int = 0,
) -> EvidenceGateResult:
    """对即将执行的动作（或微批）执行 4 项确定性代码证据核验。"""
    if not sub_actions:
        return EvidenceGateResult(True)

    proc_low = (fg_process or "").strip().lower()
    title_low = (fg_title or "").strip().lower()
    goal_low = (task_state.goal or "").strip().lower()
    is_os_dialog = title_low in _DIALOG_EXACT_TITLES or any(k in title_low for k in _DIALOG_SUBSTR_KWS)
    is_desktop_or_explorer = (
        "explorer" in proc_low
        or title_low in ("program manager", "")
        or "文件资源管理器" in title_low
    )

    # ── Gate 1: 前台应用身份门禁（防写本地 .txt/代码时往 Antigravity / 聊天框误敲字）──
    wants_local_text_editor = (
        any(k in goal_low for k in _LOCAL_TEXT_FILE_GOAL_KWS)
        or bool(_LOCAL_TEXT_FILE_GOAL_RE.search(goal_low))
    ) and not any(k in goal_low for k in _EXPLICIT_CHAT_IDE_GOAL_KWS)
    fg_is_unrelated_chat_or_ide = (
        any(p in proc_low for p in _CHAT_OR_ASSISTANT_PROCESSES)
        and not is_os_dialog
        and not any(ok_t in title_low for ok_t in (".txt", ".html", "notepad", "记事本"))
    )
    if wants_local_text_editor and fg_is_unrelated_chat_or_ide:
        for sd in sub_actions:
            is_paste = sd.action == "hotkey" and {k.lower() for k in (sd.keys or [])} == {"ctrl", "v"}
            if sd.action == "type_text" or is_paste:
                return EvidenceGateResult(
                    allowed=False,
                    code="WRONG_APP_FOR_TYPING",
                    reason=(
                        f"【代码证据门禁拦截】当前前台窗口是 [{fg_process}]「{fg_title[:36]}」，不是记事本或本地文本编辑器！"
                        "严禁直接向当前聊天框/IDE 输入代码或文本！请先用 Win+R 输入 notepad 或双击桌面记事本/文本文档打开编辑器后再输入。"
                    ),
                )

    # ── Gate 2: 无前置点击的纯 type_text 焦点可编辑性核验 ──
    first = sub_actions[0]
    if (
        first.action == "type_text"
        and first.element_id is None
        and (not resolved_positions or resolved_positions[0] is None)
        and not is_os_dialog
        and len(uia_elements) >= 5
    ):
        focused = next((u for u in uia_elements if u.has_focus), None)
        if focused is not None and focused.control_type in _NON_EDITABLE_FOCUS_TYPES:
            soft_key = (fg_hwnd, f"focus:{focused.control_type}:{focused.name[:20]}")
            if prior_soft_blocks is None or soft_key not in prior_soft_blocks:
                if prior_soft_blocks is not None:
                    prior_soft_blocks.add(soft_key)
                return EvidenceGateResult(
                    allowed=False,
                    code="NON_EDITABLE_FOCUS",
                    reason=(
                        f"【代码证据门禁拦截】当前键盘焦点位于不可编辑控件 [{focused.control_type}:{focused.name[:24]}]，"
                        "直接 type_text 无法输入文字！请先 click 目标输入框后再输入。"
                    ),
                )

    # ── Gate 3 & 4: 逐动作目标命中核验（ruled_out 死胡同 + 指鹿为马文档替换拦截）──
    for idx, sd in enumerate(sub_actions):
        if sd.action not in ("click", "double_click"):
            continue
        pos = resolved_positions[idx] if idx < len(resolved_positions) else None
        actual_el: Optional[UnifiedElement] = None
        if sd.element_id is not None and sd.element_id in elements_by_id:
            actual_el = elements_by_id[sd.element_id]
        elif is_desktop_or_explorer and pos is not None:
            actual_el = _find_element_at_point(elements_by_id, pos, pad=10)

        actual_name = (actual_el.name or "").strip() if actual_el is not None else ""
        if not actual_name:
            continue

        # Gate 4: 命中 TaskState.ruled_out 已排除死胡同（如刚关闭且确认无目标的「文档资料」）
        if sd.action == "double_click" or is_desktop_or_explorer:
            ro = task_state.find_ruled_out(actual_name, current_turn, scope="open_target")
            if ro is not None:
                return EvidenceGateResult(
                    allowed=False,
                    code="RULED_OUT_TARGET",
                    actual_element_name=actual_name,
                    reason=(
                        f"【已排除死胡同拦截】「{actual_name}」已在工作记忆中标记为排除项（原因：{ro.reason}），"
                        "严禁反复重新打开！请改用搜索（Win+S / 资源管理器搜索框），若已确认不存在请直接返回 target_not_found 或 ask_user。"
                    ),
                )

        # Gate 3a: 模型显式提交了 observed_label，与真实控件字面完全矛盾（跳过搜索框占位符，单元素最多拦 1 次）
        actual_low = actual_name.lower()
        is_placeholder = any(k in actual_low for k in _SEARCH_BOX_PLACEHOLDER_KWS)
        if sd.observed_label and len(sd.observed_label.strip()) >= 2 and not is_placeholder and len(actual_name) >= 2:
            if not _has_text_overlap(sd.observed_label, actual_name):
                soft_key = (fg_hwnd, f"obs:{actual_name[:24]}")
                if prior_soft_blocks is None or soft_key not in prior_soft_blocks:
                    if prior_soft_blocks is not None:
                        prior_soft_blocks.add(soft_key)
                    return EvidenceGateResult(
                        allowed=False,
                        code="LABEL_EVIDENCE_MISMATCH",
                        actual_element_name=actual_name,
                        reason=(
                            f"【字面证据不符拦截】你声称看到的是「{sd.observed_label}」，"
                            f"但落点位置的真实文字是「{actual_name}」！严禁指鹿为马；"
                            "请核对真实名称，若目标确实不存在请返回 action:\"target_not_found\" 或 \"ask_user\"！"
                        ),
                    )

        # Gate 3b: 桌面/资源管理器双击某带后缀真实文档（如 par4听力.docx / 改进方案.txt），但意图引号明确要打开另一文件名！
        if sd.action == "double_click" and is_desktop_or_explorer and _DOC_FILE_EXT_RE.search(actual_name):
            m = _QUOTED_NAME_RE.search(sd.intent_label or "")
            if m:
                wanted_doc = m.group(1).strip()
                if len(wanted_doc) >= 2 and not _has_text_overlap(wanted_doc, actual_name):
                    return EvidenceGateResult(
                        allowed=False,
                        code="WRONG_DOCUMENT_HALLUCINATION",
                        actual_element_name=actual_name,
                        reason=(
                            f"【防指鹿为马硬拦截】你想双击打开「{wanted_doc}」，但该坐标实际文件是「{actual_name}」，"
                            "两者完全不是同一个文件！严禁打开无关文档！若桌面上确实没有「"
                            f"{wanted_doc}」，请返回 action:\"target_not_found\" 或直接 \"ask_user\" 告知用户仅看到了「{actual_name}」。"
                        ),
                    )

    return EvidenceGateResult(True)
