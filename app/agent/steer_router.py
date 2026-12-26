"""v3.5 Phase 2 统一三通道中途插话路由器（语音 VAD / 键盘输入 / Gemini Live 统一走此入口）。

彻底解决 [14] 103040 中途“改为打开 Bilibili”却仍被旧目标“打开桌面工作周报”绑架打架的问题：
  1. `STOP`：立即中止任务；
  2. `ANSWER`：当任务正挂起在 `ask_user` 问答态时，直接把用户回答绑定进 `TaskState.user_answers` 并唤醒原任务续跑；
  3. `REPLACE_GOAL`：用户明确换目标（如“停止总结，改为打开 Bilibili”），**真正覆写 user_goal** 并清空旧状态/历史/dead_ends；
  4. `UNDO`：用户指出刚才点错/关掉刚打开的无关窗口（如“关闭当前打开的文件夹”），把当前打开的无关文件夹记入 `ruled_out` 防重开，并引导回退重看；
  5. `REFINE`：在原目标上的局部微调/补充约束（如“顺便查下分辨率”“别点全屏”）。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Optional


@dataclass
class SteerDecision:
    steer_type: str  # "STOP" | "ANSWER" | "REPLACE_GOAL" | "UNDO" | "REFINE"
    raw_text: str
    effective_text: str  # 若为 REPLACE_GOAL，尽量提炼干净的新目标文本
    source: str = "keyboard"


_STOP_EXACT = {
    "停", "停止", "停下", "别动", "取消", "取消任务", "算了", "不用了",
    "stop", "cancel", "abort", "quit",
}

_REPLACE_PATTERNS = (
    re.compile(r"(?:停止[^，,。]*[，,。]?\s*)?(?:改为|改成|换成|改做|改去|换去)\s*(.+)$"),
    re.compile(r"(?:不要|别|不用)[^，,。]{1,18}了[，,。\s]+(?:直接|帮我|去|打开|改)?\s*(.+)$"),
    re.compile(r"(?:算了|先不管[^，,。]*)[，,。\s]+(?:帮我|去|直接)?\s*(.+)$"),
    re.compile(r"停止当前[^，,。]*[，,。\s]+(?:直接|帮我)?\s*(.+)$"),
)

_UNDO_MARKERS = (
    "点错了", "打开错了", "开错了", "退回去", "退回", "撤销", "撤回",
    "关掉当前", "关闭当前", "关掉这个", "关闭这个", "关闭文件管理器", "关掉文件夹",
    "关闭文件夹", "停止错误操作", "undo",
)

_REFINE_ONLY_HINTS = ("继续", "再", "顺便", "同时", "并且", "别点全屏", "不要全屏")


def classify_mid_task_input(
    text: str,
    *,
    source: str = "keyboard",
    waiting_for_answer: bool = False,
    hint_steer_type: str = "",
) -> SteerDecision:
    """统一分类运行中/挂起中的用户输入（键盘、本地 VAD 语音、Gemini Live 全共用）。"""
    cleaned = (text or "").strip()
    low = cleaned.lower()

    if not cleaned:
        return SteerDecision("REFINE", "", "", source=source)

    # 1. 最高优先级：明确急停口令
    if low in _STOP_EXACT:
        return SteerDecision("STOP", cleaned, cleaned, source=source)

    # 2. 若当前正处于 ask_user 真问答等待态，用户回复即为答案（直接接回原任务继续跑！）
    if waiting_for_answer:
        return SteerDecision("ANSWER", cleaned, cleaned, source=source)

    # 3. 显式目标替换检测（如“停止当前总结任务，改为打开 Bilibili” / “停止总结，直接将工作周报发给老板”）
    hint = (hint_steer_type or "").strip().upper()
    for pat in _REPLACE_PATTERNS:
        m = pat.search(cleaned)
        if m:
            candidate = m.group(1).strip(" ，,。！？!?")
            # 如果后半句其实是“继续完成原任务”（如“关闭当前文件夹，继续总结工作周报”），不算换目标
            if candidate and not candidate.startswith("继续"):
                return SteerDecision("REPLACE_GOAL", cleaned, candidate, source=source)
    if hint == "REPLACE_GOAL":
        return SteerDecision("REPLACE_GOAL", cleaned, cleaned, source=source)

    # 4. 回退 / 关闭错误窗口检测（不替换主目标，但触发将当前误开窗口/文件夹加入 ruled_out！）
    if hint == "UNDO" or any(mk in low for mk in _UNDO_MARKERS):
        return SteerDecision("UNDO", cleaned, cleaned, source=source)

    # 5. 默认：原目标上的局部微调/补充要求
    return SteerDecision("REFINE", cleaned, cleaned, source=source)
