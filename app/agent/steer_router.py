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
    # (?<![修更]) 严防误命中“将标题修改为XX / 更改为XX”里的“改为”！
    re.compile(r"(?:停止[^，,。]*[，,。]?\s*)?(?<![修更])(?:改为|改成|换成|改做|改去|换去)\s*(.+)$"),
    re.compile(r"(?:不要|别|不用)[^，,。]{1,18}了[，,。\s]+(?:直接|帮我|去|打开|改)?\s*(.+)$"),
    re.compile(r"(?:算了|先不管[^，,。]*)[，,。\s]+(?:帮我|去|直接)?\s*(.+)$"),
    re.compile(r"停止当前[^，,。]*[，,。\s]+(?:直接|帮我)?\s*(.+)$"),
)

# 局部属性/工具/笔刷/画布方向修改（改标题/改字体/改成毛笔/将画图页面改为横向画布）绝不能被当成 REPLACE_GOAL 砍掉主目标！
_LOCAL_PROP_EDIT_RE = re.compile(
    r"(?:把|将|把当前|将当前)?\s*(?:PPT|幻灯片|画图)?\s*(?:第?[一二三四五六七八九十\d]+页的?)?\s*"
    r"(?:大?标题|副标题|正文|文本|文字|内容|字体|字号|颜色|文件名|名称|名字|样式|背景|大小|页面|方向|画笔|毛笔|水彩笔?|油画笔|铅笔|笔刷|工具|形状|粗细|尺寸|比例|风格|模式|画布)\s*"
    r"(?:修改为|更改为|修改成|更改成|改为|改成|换成|换为|设为|设置成|设置为|调整为)"
)
_LOCAL_TOOL_STYLE_SWITCH_RE = re.compile(
    r"(?:改成|改为|换成|换为|改用|换用|调成|设为)\s*(?:那个|这个|一种|一个)?\s*"
    r"(?:毛笔|水彩笔?|水彩画笔|油画笔|铅笔|画笔|笔刷|喷枪|马克笔|蜡笔|自然铅笔|书法笔|橡皮擦?|手绘|水墨|粗笔|细笔|"
    r"黑体|宋体|楷体|微软雅黑|仿宋|红色|蓝色|黑色|灰色|浅灰|深灰|白色|绿色|黄色|橙色|紫色|全屏|最大化|竖屏|横屏|横向画布?|纵向画布?|横着|竖着|A4纸?)"
)

# 工具/操作诊断类纠偏（如“你选的不是画笔而是形状 / 你画的不是这个”）：绝不能砍掉主目标！
_DIAGNOSTIC_CORRECTION_RE = re.compile(
    r"(?:你选的|你点的|你画的|你按的|选的|点的|画的)\s*不是|而不是(?:画笔|铅笔|毛笔|水彩|形状|工具)"
)

_UNDO_MARKERS = (
    "点错了", "打错了", "选错了", "画错了", "打开错了", "开错了", "退回去", "退回", "撤销", "撤回",
    "关掉当前", "关闭当前", "关掉这个", "关闭这个", "关闭文件管理器", "关掉文件夹",
    "关闭文件夹", "停止错误操作", "重新来", "重来", "清空", "undo",
)

_INVALID_REPLACE_FRAGMENTS = {
    "一个", "这个", "那个", "选的一个", "点的一个", "画的一个", "形状", "五边形", "多边形", "毛笔", "画笔", "铅笔", "水彩笔", "横向画布", "纵向画布",
}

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

    # 3. 显式目标替换检测（严防把“将画图页面改为横向画布 / 你要改成毛笔 / 你选的不是画笔是形状”误拆为 REPLACE_GOAL！）
    hint = (hint_steer_type or "").strip().upper()
    if _LOCAL_PROP_EDIT_RE.search(cleaned) or _LOCAL_TOOL_STYLE_SWITCH_RE.search(cleaned):
        return SteerDecision("REFINE", cleaned, cleaned, source=source)
    if _DIAGNOSTIC_CORRECTION_RE.search(cleaned):
        st = "UNDO" if any(mk in low for mk in _UNDO_MARKERS) else "REFINE"
        return SteerDecision(st, cleaned, cleaned, source=source)

    for pat in _REPLACE_PATTERNS:
        m = pat.search(cleaned)
        if m:
            candidate = m.group(1).strip(" ，,。！？!?")
            # 严防碎片短语（如“选的一个 / 横向画布”）或“继续完成原任务”把主目标冲掉
            if (
                candidate
                and len(candidate) >= 2
                and candidate not in _INVALID_REPLACE_FRAGMENTS
                and not candidate.startswith(("继续", "选的", "点的", "画的"))
            ):
                return SteerDecision("REPLACE_GOAL", cleaned, candidate, source=source)
    if hint == "REPLACE_GOAL" and cleaned not in _INVALID_REPLACE_FRAGMENTS:
        return SteerDecision("REPLACE_GOAL", cleaned, cleaned, source=source)

    # 4. 回退 / 关闭错误窗口检测（不替换主目标，但触发将当前误开窗口/文件夹加入 ruled_out！）
    if hint == "UNDO" or any(mk in low for mk in _UNDO_MARKERS):
        return SteerDecision("UNDO", cleaned, cleaned, source=source)

    # 5. 默认：原目标上的局部微调/补充要求
    return SteerDecision("REFINE", cleaned, cleaned, source=source)
