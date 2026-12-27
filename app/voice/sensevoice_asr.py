"""v3.6 本地 CPU 极速中英语音识别引擎（MiniSkydive 同款 SenseVoice-Small int8 + sherpa-onnx）
与 50ms 本地硬急停 / 清晰指令直通分类器。

核心价值：
1. 100% 本地 CPU 推理（int8 量化，占内存 ~280MB，20 核本单句仅 20~50ms），彻底告别 1.3~2.3s 云端音频上传等待；
2. 零音频 Token 消耗（长开麦不烧 USD 5 预算），中文地名/口语（长沙/上海/杭州/TXT/HTML）识别远稳于云端轻量音频模型；
3. 支持 50ms 本地急停（说话中途或结束即刻截断）、TTS 播报中非回声实时打断（Barge-In）、清晰桌面指令 0ms 本地直通；
4. 若本地模型尚未下载，自动优雅降级回云端 Gemini 音频路由，绝不崩溃。
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import List, Optional, Tuple

import numpy as np


_SPECIAL_TAG_RE = re.compile(r"<\|[^|>]+\|>")
_KANA_HANGUL_RE = re.compile(r"[\u3040-\u30ff\uac00-\ud7af]+")
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_PUNCT_TRIM_RE = re.compile(r"^[，。、！？,.!?\s]+|[，。、！？,.!?\s]+$")

_SELF_QUIT_PHRASES = (
    "把自己关闭",
    "关闭自己",
    "关掉自己",
    "关掉你自己",
    "关闭你自己",
    "关闭光球",
    "关掉光球",
    "退出助手",
    "退出桌面助手",
    "退出skydive",
    "关闭skydive",
)

# 本地 50ms 硬急停口令（说出口立刻截断，不走任何云端）
_HARD_STOP_EXACT = {
    "停",
    "停下",
    "停一下",
    "停止",
    "别动",
    "别点",
    "别点了",
    "别操作",
    "别操作了",
    "取消",
    "算了",
    "先停",
    "先停下",
    "先暂停",
    "暂停",
    "不用了",
    "不要了",
    "停手",
    "住手",
    "stop",
    "cancel",
    "abort",
}

_HARD_STOP_PREFIXES = (
    "停下",
    "停止",
    "别动",
    "别点了",
    "先停",
    "算了",
    "取消任务",
    "取消操作",
    "别执行",
    "不要执行",
)

# 播报中允许直接打断 AI 讲话的强口令（仅当未出现在 AI 刚说的话里才生效）
_BARGE_IN_CUES = (
    "停",
    "停下",
    "停止",
    "别说",
    "别动",
    "别点",
    "闭嘴",
    "取消",
    "算了",
    "等等",
    "等一下",
    "不是",
    "错了",
    "说错了",
    "换成",
    "改成",
    "改为",
)

# 纯否定词（仅当用户明确收回旧目标且没说新目标 -> 立刻叫停防反着干；绝不包含“点错了/你搞错了+纠正/而不是画笔”！）
_PURE_NEGATION_KWS = (
    "不是这个",
    "不是那个",
    "我说错了",
    "我讲错了",
    "说错了",
    "别查了",
    "不用查了",
    "别画了",
    "别做了",
)

# 运行中局部纠错/工具诊断词（如“你画笔类型点错了 / 你选的不是画笔是形状”）-> 必须走 UNDO/REFINE 纠偏，绝不急停杀任务也绝不覆写主目标！
_MID_TASK_MISTAKE_KWS = ("点错了", "选错了", "打错了", "画错了", "开错了", "打开错了", "你选的不是", "你点的不是", "你画的不是", "而不是画笔", "而不是形状", "不是画笔")

_INVALID_REPLACE_FRAGMENTS = {
    "一个", "这个", "那个", "选的一个", "点的一个", "画的一个", "形状", "五边形", "多边形", "毛笔", "画笔", "铅笔", "水彩笔", "横向画布", "纵向画布",
}

# 0ms 本地语气词/填充词杂音（直接忽略，省掉 800~2000ms 无效云端文本路由调用！）
_LOCAL_NOISE_FILLERS = {
    "嗯", "啊", "哦", "呃", "额", "唔", "哎", "哎呀", "哈", "哈哈", "嘿",
    "行", "好吧", "然后吧", "那个", "就是", "对吧", "嗯嗯", "啊啊", "哦哦", "请现在",
}
# 空闲态（非问答等待期）的极短纯应答词：0ms 本地忽略，杜绝“对。”白等 5.4s 云端路由！
_LOCAL_IDLE_ACK_EXACT = {
    "对", "对的", "是的", "好", "好的", "收到", "明白", "知道了", "可以", "没了", "没事", "没问题", "谢谢", "谢了", "ok", "okay",
}
# 空闲态极简打招呼：0ms 本地秒回（搭配 TTS 短语内存缓存实现瞬间反馈，省掉 1.2~2.5s 路由延迟）
_LOCAL_GREETING_EXACT = {
    "你好", "你好呀", "你好啊", "哈喽", "嗨", "在吗", "你在吗", "hello", "hi",
}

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
_REPLACE_PATTERNS = (
    re.compile(r"(?<![修更])(?:改成|改为|换成|换为|改查|改搜|改打开|重新打开|重新搜|重新查|帮我改成|帮我换成)(.+)$"),
    re.compile(r"(?:不是[^，,。！？!?\s]{1,12}[，,、\s]*(?:而是|是|要|查|搜|打开|我要的是|我需要的是))(.+)$"),
    re.compile(r"^(?:是|我要的是|我需要的是|我想查的是|我要查的是)([^，,。！？!?]{2,24})[，,、\s]*不是"),
)

# 明确桌面操控动词（空闲态直接 0ms 下发视觉执行手，无需绕一圈云端文本路由）
_CLEAR_ACTION_VERBS = (
    "打开",
    "关闭",
    "关掉",
    "退出",
    "点击",
    "点一下",
    "双击",
    "右键",
    "搜索",
    "搜一下",
    "查一下",
    "查询",
    "放大",
    "缩小",
    "最大化",
    "最小化",
    "还原窗口",
    "全屏",
    "暂停",
    "播放",
    "继续播放",
    "新建",
    "创建",
    "保存",
    "另存为",
    "输入",
    "写一个",
    "写下",
    "画一个",
    "画一只",
    "画幅",
    "画个",
    "继续画",
    "帮我画",
    "修改",
    "更改",
    "改一下",
    "改成",
    "改为",
    "换个",
    "换一下",
    "换成",
    "调整",
    "设置",
    "设为",
    "加入",
    "添加",
    "插入",
    "删除",
    "删掉",
    "清空",
    "回到",
    "返回",
    "帮我点",
    "帮我开",
    "帮我关",
    "帮我搜",
    "帮我查",
    "帮我找",
    "帮我改",
    "回到桌面",
    "显示桌面",
    "切换窗口",
    "切换到",
    "往下滑",
    "往上滑",
    "向下滚",
    "向上滚",
    "回到顶部",
    "刷新",
    "后退",
    "前进",
    "静音",
    "调大音量",
    "调小音量",
    "重命名",
    "复制",
    "粘贴",
)

# 常见中文桌面/办公高频同音误识静态纠偏（0ms 本地秒修）
_STATIC_HOMOPHONE_FIXES = (
    ("检页报告", "结业报告"),
    ("结页报告", "结业报告"),
    ("结约报告", "结业报告"),
    ("结验报告", "结业报告"),
    ("节业报告", "结业报告"),
    ("棋白石", "齐白石"),
    ("奇白石", "齐白石"),
    ("齐白师", "齐白石"),
    ("齐白石的香", "齐白石的虾"),
    ("齐白石画香", "齐白石画虾"),
    ("水墨画风格的香", "水墨画风格的虾"),
    ("水墨风格的香", "水墨风格的虾"),
    ("画一只香", "画一只虾"),
    ("画一支香", "画一支虾"),
    ("画个香", "画个虾"),
    ("墨水风格", "水墨风格"),
    ("花笔", "画笔"),
    ("打开花布", "打开画布"),
    ("花布并画", "画布并画"),
    ("冰花一辆", "并画一辆"),
    ("冰花一个", "并画一个"),
    ("滑板类型", "画笔类型"),
    ("画板类型", "画笔类型"),
    ("换布", "画图"),
    ("不用另存回去", "不用另存为"),
    ("别另存回去", "别另存为"),
    ("取消另存回去", "取消另存为"),
    ("另存回去", "另存为"),
    ("工作州报", "工作周报"),
    ("记事版", "记事本"),
    ("屁屁踢", "PPT"),
    ("皮皮提", "PPT"),
    ("第一的标题", "第一页的标题"),
    ("第二的标题", "第二页的标题"),
    ("第三的标题", "第三页的标题"),
)

_QUOTED_ENTITY_RE = re.compile(r"[「『“\"《]([^」』”\"》]{3,10})[」』”\"》]")
_TOPIC_NOUN_RE = re.compile(r"[\u4e00-\u9fff]{2,5}(?:报告|总结|周报|月报|报表|文档|表格|清单|方案|计划|简历|合同|目录|天气|PPT)")
_VERB_START_PREFIXES = ("打开", "关闭", "关掉", "查询", "搜索", "修改", "更改", "设置", "查看", "新建", "保存", "删除", "点击", "输入", "制作", "帮我", "把", "将")
_CTX_PPT_HINTS = ("powerpnt", "powerpoint", "ppt", "演示文稿", "幻灯片")


def _extract_context_entities(fg_title: str, current_goal: str, memory_hint: str) -> List[str]:
    """仅抽取高可信名词/文件名/引号/主题实体（3~8字），绝不乱抽动词短语防误替换。"""
    entities: List[str] = []
    seen: set[str] = set()

    def _add(cand: str) -> None:
        c = re.sub(r"\.[a-z0-9]{2,5}$", "", (cand or "").strip(), flags=re.IGNORECASE)
        c = _PUNCT_TRIM_RE.sub("", c).strip()
        if len(c) < 3 or len(c) > 8:
            return
        if not all("\u4e00" <= ch <= "\u9fff" for ch in c):
            return
        if any(c.startswith(vp) for vp in _VERB_START_PREFIXES):
            return
        if c not in seen:
            seen.add(c)
            entities.append(c)

    # 1. 前台窗口标题的文件名主干（如 "结业报告.pptx - PowerPoint" -> "结业报告"）
    if fg_title:
        stem = fg_title.split(" - ")[0].lstrip("*").strip()
        _add(stem)
        for m in _TOPIC_NOUN_RE.finditer(fg_title):
            _add(m.group(0))

    # 2. 目标与跨任务记忆里的引号实体与主题名词
    for src in (current_goal, memory_hint):
        if not src:
            continue
        for m in _QUOTED_ENTITY_RE.finditer(src):
            _add(m.group(1))
        for m in _TOPIC_NOUN_RE.finditer(src):
            _add(m.group(0))
    return entities


def correct_asr_with_context(
    transcript: str,
    *,
    fg_title: str = "",
    fg_process: str = "",
    current_goal: str = "",
    memory_hint: str = "",
) -> Tuple[str, List[str]]:
    """v3.6.2 基于当前窗口/目标/跨任务记忆的 0ms 上下文语音同音纠错器。

    1. 先修桌面办公高频确定性同音错字（如 检页/结页/结约/结验报告 -> 结业报告、另存回去 -> 另存为）；
    2. 在 PPT 语境下补齐漏听量词（如“一页的标题”->“第一页的标题”、“第一的标题”->“第一页的标题”）；
    3. 从当前窗口标题、当前目标与跨任务记忆中抽取高可信实体词（3~8字），若转写中存在同长度且仅差 1 字
       （首尾/过半字一致）的疑似同音错词，自动对齐到上下文真实实体，并返回修复记录供日志审计。
    """
    s = (transcript or "").strip()
    if not s:
        return "", []

    notes: List[str] = []
    for wrong, right in _STATIC_HOMOPHONE_FIXES:
        if wrong in s:
            s = s.replace(wrong, right)
            notes.append(f"{wrong}->{right}")

    ctx_all = f"{fg_process} {fg_title} {current_goal} {memory_hint}".lower()
    in_ppt = any(k in ctx_all for k in _CTX_PPT_HINTS)
    if in_ppt:
        for pat, repl, tag in (
            (r"^([一二三四五六七八九十\d])页的", r"第\1页的", "补第字"),
            (r"(第?[一二三四五六七八九十\d])的(标题|大标题|副标题|内容|正文)", r"\1页的\2", "补页字"),
        ):
            ns = re.sub(pat, repl, s)
            if ns != s:
                s = ns
                notes.append(tag)

    # 动态上下文实体对齐：仅用高可信文件名/引号/主题实体修复单字同音偏差（如 月度消售报表 -> 月度销售报表）
    ctx_entities = _extract_context_entities(fg_title, current_goal, memory_hint)
    if ctx_entities and len(s) >= 3:
        for ent in ctx_entities[:30]:
            if ent in s:
                continue
            elen = len(ent)
            for pos in range(0, len(s) - elen + 1):
                seg = s[pos : pos + elen]
                if not all("\u4e00" <= c <= "\u9fff" for c in seg):
                    continue
                if any(ch in "一二三四五六七八九十零两每" for ch in seg) and any(
                    ch in "一二三四五六七八九十零两每" for ch in ent
                ):
                    continue
                same = sum(1 for a, b in zip(seg, ent) if a == b)
                if same == elen - 1 and same >= 2 and (seg[0] == ent[0] or seg[-1] == ent[-1]):
                    s = s[:pos] + ent + s[pos + elen :]
                    notes.append(f"ctx:{seg}->{ent}")
                    break
    return s, notes

# 偏向纯知识问答/闲聊的信号词（交给文本路由决定 chat 或 run_task，避免把纯聊天当桌面任务跑！）
_CHAT_OR_QA_SIGNALS = (
    "为什么",
    "什么是",
    "介绍一下",
    "解释一下",
    "什么意思",
    "有什么区别",
    "怎么做",
    "如何学习",
    "讲个笑话",
    "你好",
    "你是谁",
    "你能干嘛",
    "做到哪",
    "哪一步",
    "进度",
    "现在在干嘛",
)

# 窗口最大化语义识别（非视频/非缩放语境下“放大页面/全屏”一律归一化为窗口最大化，防误按 Ctrl+= 或 F11）
_WINDOW_MAX_PHRASES = (
    "放大页面",
    "把页面放大",
    "把这个页面放大",
    "放大窗口",
    "把窗口放大",
    "窗口放大",
    "将这个页面全屏",
    "把这个页面全屏",
    "把页面全屏",
    "页面全屏",
    "窗口全屏",
    "全屏显示",
    "最大化窗口",
    "窗口最大化",
    "铺满屏幕",
)
_EXPLICIT_ZOOM_OR_VIDEO_KWS = ("字体", "文字", "缩放", "比例", "网页内容", "f11", "沉浸", "无边框", "视频", "播放器", "b站", "哔哩哔哩")


@dataclass
class LocalFastDecision:
    intent: str  # "stop" | "run_task" | "steer"
    steer_type: str = ""  # "STOP" | "REPLACE_GOAL" | "UNDO" | "REFINE" | "ANSWER"
    task_text: str = ""
    reply: str = ""
    reason: str = ""


def clean_sensevoice_text(raw: str) -> str:
    """清洗 SenseVoice 输出：去掉情感/语言标签、剔除杂音偶发假名/韩文幻觉、合并汉字间多余空格、保留英文词与扩展名。"""
    if not raw:
        return ""
    s = _SPECIAL_TAG_RE.sub("", raw).strip()
    # 若整句含日文假名或韩文且几乎无中文/英文实词，视作杂音幻觉直接清空
    if _KANA_HANGUL_RE.search(s):
        stripped = _KANA_HANGUL_RE.sub("", s)
        core = _PUNCT_TRIM_RE.sub("", stripped).strip()
        if len(core) < 2:
            return ""
        s = stripped
    s = _CJK_SPACE_RE.sub("", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return s


def normalize_window_command(text: str) -> str:
    """把中文口语里容易歧义的“放大页面 / 全屏 / 先全屏”明确归一化为窗口最大化（防误调网页缩放或 F11）。"""
    s = (text or "").strip()
    low = s.lower()
    if any(k in low for k in _EXPLICIT_ZOOM_OR_VIDEO_KWS):
        return s
    if (
        s in ("全屏", "放大", "放大一下", "把界面放大")
        or ("全屏" in s and len(s) <= 14)
        or any(p in s for p in _WINDOW_MAX_PHRASES)
    ):
        return f"最大化当前窗口（使用 Win+Up 或窗口最大化按钮，不要按 F11 也不要改网页缩放；原话：{s}）"
    return s


def is_hard_stop_utterance(text: str) -> bool:
    """判断是否为明确的 50ms 本地急停口令（支持说话中途流式检测与句尾检测）。"""
    s = _PUNCT_TRIM_RE.sub("", (text or "").strip()).lower()
    if not s:
        return False
    if s in _HARD_STOP_EXACT:
        return True
    if len(s) <= 8 and any(s.startswith(p) for p in _HARD_STOP_PREFIXES):
        return True
    return False


def has_barge_in_cue(transcript: str, last_tts_text: str) -> Optional[str]:
    """检测播报期间用户是否说出了未出现在 TTS 原文中的强打断词。"""
    tr = (transcript or "").strip()
    tts = (last_tts_text or "").strip()
    if not tr:
        return None
    for cue in _BARGE_IN_CUES:
        if cue in tr and cue not in tts:
            return cue
    return None


def classify_local_fast_intent(
    transcript: str,
    *,
    task_running: bool,
    waiting_for_answer: bool = False,
    current_goal: str = "",
) -> Optional[LocalFastDecision]:
    """35ms 本地零云端快路径意图分类：
    - 急停口令 -> 立刻 STOP（0ms 云端开销）
    - 等待 ask_user 回答态 -> 直接 ANSWER 唤醒任务
    - 运行中明确否定/换目标/局部修正 -> 直接 STEER / STOP（绝不听错反着干）
    - 空闲态明确桌面操控指令 -> 直接 RUN_TASK（0ms 云端开销）
    - 纯知识问答/闲聊/模糊长句 -> 返回 None 交由超短纯文本云端路由（~500ms）
    """
    raw = (transcript or "").strip()
    core = _PUNCT_TRIM_RE.sub("", raw)
    if len(core) < 1:
        return None

    # 0a. 0ms 语气填充词/叹词过滤（如“嗯。”、“然后吧。”），省掉无效云端路由调用！
    if (not waiting_for_answer) and core in _LOCAL_NOISE_FILLERS:
        return LocalFastDecision(
            intent="ignore",
            steer_type="NONE",
            reply="",
            reason="local_filler_noise",
        )
    if (not task_running) and (not waiting_for_answer) and core.lower() in _LOCAL_IDLE_ACK_EXACT:
        return LocalFastDecision(
            intent="ignore",
            steer_type="NONE",
            reply="",
            reason="local_idle_ack",
        )
    if (not task_running) and (not waiting_for_answer) and core.lower() in _LOCAL_GREETING_EXACT:
        return LocalFastDecision(
            intent="chat",
            steer_type="NONE",
            reply="你好，我在，有什么需要帮忙的？",
            reason="local_instant_greeting",
        )

    # 0b. 显式“把自己关闭 / 退出助手”本地直出安全退出，绝不让视觉 AI 拿 Alt+F4 乱关自己或 Antigravity！
    if any(p in core.lower() for p in _SELF_QUIT_PHRASES):
        return LocalFastDecision(
            intent="quit_app",
            steer_type="QUIT",
            reply="好的，正在退出。",
            reason="local_self_quit",
        )

    # 1. 最高优先级：任何状态下急停口令 0ms 立刻拦截！
    if is_hard_stop_utterance(core):
        return LocalFastDecision(
            intent="stop",
            steer_type="STOP",
            reply="好的，已停止。",
            reason="local_hard_stop",
        )

    # 2. 正在等用户回答 ask_user 提问：直接把原话作为回答接回原任务
    if waiting_for_answer:
        return LocalFastDecision(
            intent="steer",
            steer_type="ANSWER",
            task_text=raw,
            reply="",
            reason="local_ask_answer",
        )

    # 3. 任务运行中：优先区分局部属性/笔刷修改 vs 局部纠错(点错了) vs 明确换目标 vs 纯否定叫停
    if task_running:
        # 3a. 局部属性或工具/笔刷/颜色切换（如“把标题修改为结业报告 / 你要改成毛笔 / 换成水彩笔”）保留整句走 REFINE，绝不砍主目标！
        if _LOCAL_PROP_EDIT_RE.search(core) or _LOCAL_TOOL_STYLE_SWITCH_RE.search(core):
            return LocalFastDecision(
                intent="steer",
                steer_type="REFINE",
                task_text=raw,
                reply="",
                reason="local_prop_edit_refine",
            )

        # 3a-2. 指出某步点错/选错/打错（如“你画笔类型点错了”）-> 走 UNDO 纠偏而非直接急停杀任务！
        if any(k in core for k in _MID_TASK_MISTAKE_KWS):
            return LocalFastDecision(
                intent="steer",
                steer_type="UNDO",
                task_text=raw,
                reply="",
                reason="local_mistake_undo",
            )

        # 3b. 明确换目标（如“是长沙的天气，不是上海的” / “改成打开B站”；严防把“选的一个/继续画小汽车”等碎片错提为换目标！）
        for pat in _REPLACE_PATTERNS:
            m = pat.search(core)
            if m:
                new_part = _PUNCT_TRIM_RE.sub("", m.group(1).strip())
                if (
                    len(new_part) >= 2
                    and new_part not in _INVALID_REPLACE_FRAGMENTS
                    and not new_part.startswith(("选的", "点的", "画的", "继续"))
                ):
                    # 补全上下文动词（如旧目标是“查询上海的天气”，新片段是“长沙的天气” -> “查询长沙的天气”）
                    if current_goal and any(v in current_goal[:4] for v in ("查询", "搜索", "打开")) and not any(
                        new_part.startswith(v) for v in ("查询", "搜索", "打开", "关闭", "关掉", "放大", "最大")
                    ):
                        prefix = "查询" if "查" in current_goal[:4] else ("搜索" if "搜" in current_goal[:4] else "")
                        target_cmd = normalize_window_command(f"{prefix}{new_part}")
                    else:
                        target_cmd = normalize_window_command(new_part)
                    return LocalFastDecision(
                        intent="steer",
                        steer_type="REPLACE_GOAL",
                        task_text=target_cmd,
                        reply=f"好，马上换{new_part[:10]}。",
                        reason="local_replace_goal",
                    )

        # 3b-2. 仅当用户明确收回旧目标（如“我说错了 / 不是上海的 / 别查了”）才叫停；绝不再因句中含普通“不是”（如“而不是画笔”）误杀任务！
        if any(k in core for k in _PURE_NEGATION_KWS) or (
            current_goal and "不是" in core and len(core) <= 10 and any(w in core for w in ("上海", "北京", "长沙", "这个", "那个"))
        ):
            return LocalFastDecision(
                intent="stop",
                steer_type="STOP",
                reply="好，已停下，请说要改成什么。",
                reason="local_negation_stop",
            )

        # 3c. 运行中明确操控指令（如“关闭这个页面”、“放大页面”、“别点这个”）-> 0ms 直推 orchestrator
        if any(v in core for v in _CLEAR_ACTION_VERBS) or any(
            k in core for k in ("关掉", "返回", "退回", "撤销", "重来", "换一个", "不要点", "别点")
        ):
            norm_cmd = normalize_window_command(raw)
            return LocalFastDecision(
                intent="steer",
                steer_type="",  # 交给 orchestrator 统一的 steer_router 精准判 UNDO/REPLACE_GOAL/REFINE
                task_text=norm_cmd,
                reply="",
                reason="local_mid_task_steer",
            )
        return None

    # 4. 空闲态：若是纯知识问答/闲聊信号，交给云端纯文本路由回复问答卡
    if any(q in core for q in _CHAT_OR_QA_SIGNALS):
        return None

    # 5. 空闲态明确桌面操作指令 -> 0ms 本地直通，省掉 1.3~2.3s 云端路由与全部音频 Token！
    # （长度上限 38 字：超过 38 字的长段落/背景视频解说一律交给云端文本路由甄别，防止视频里一句“打开录屏”误触发！）
    if 2 <= len(core) <= 38 and (
        any(v in core for v in _CLEAR_ACTION_VERBS)
        or any(p in core for p in _WINDOW_MAX_PHRASES)
        or (core.endswith(("天气", "新闻")) and len(core) <= 12)
    ):
        norm_cmd = normalize_window_command(raw)
        return LocalFastDecision(
            intent="run_task",
            task_text=norm_cmd,
            reply="",  # 极速静默/短态反馈，不让冗长开场白阻塞用户插话！
            reason="local_direct_task",
        )

    return None


def find_sensevoice_model_dir(project_root: str) -> Optional[Path]:
    """自动在 <project_root>/models 下定位已下载的 SenseVoice-Small ONNX 目录。"""
    models_root = Path(project_root) / "models"
    if not models_root.exists():
        return None
    candidates = [models_root] + sorted(
        (p for p in models_root.iterdir() if p.is_dir()),
        key=lambda p: ("int8" not in p.name.lower(), p.name),
    )
    for d in candidates:
        tokens = d / "tokens.txt"
        m_int8 = d / "model.int8.onnx"
        m_fp32 = d / "model.onnx"
        if tokens.is_file() and (m_int8.is_file() or m_fp32.is_file()):
            return d
    return None


VOICE_LANGUAGE_PRESETS = {
    "zh": "中文主模式（兼容中英混说 · 推荐）",
    "auto": "自动检测多语种（中/英/粤/日/韩）",
    "en": "English（英语优先）",
    "yue": "粤语（Cantonese）",
    "ja": "日本語（Japanese）",
    "ko": "한국어（Korean）",
}

VOICE_LANGUAGE_PRESETS_EN = {
    "zh": "Chinese Primary (ZH + EN Mixed · Recommended)",
    "auto": "Auto-Detect Multilingual (ZH / EN / YUE / JA / KO)",
    "en": "English Primary",
    "yue": "Cantonese",
    "ja": "Japanese",
    "ko": "Korean",
}


class SenseVoiceLocalASR:
    """线程安全的本地 CPU SenseVoice-Small (int8) 语音识别器（20~50ms/句，支持后台预加载与语种热切）。"""

    def __init__(
        self,
        project_root: Optional[str] = None,
        *,
        model_dir: Optional[str] = None,
        num_threads: Optional[int] = None,
        language: str = "zh",
    ) -> None:
        default_root = (
            str(Path(sys.executable).resolve().parent)
            if getattr(sys, "frozen", False)
            else str(Path(__file__).resolve().parents[2])
        )
        self.project_root = project_root or default_root
        self._explicit_dir = Path(model_dir) if model_dir else None
        cpu_cnt = os.cpu_count() or 4
        # 4~6 线程在 Intel 混合架构 CPU 上延迟最低、且绝不抢占 UI/UIA 线程
        self.num_threads = num_threads or max(2, min(6, cpu_cnt // 3 or 4))
        self._language: str = (language or "zh").strip().lower()
        if self._language not in VOICE_LANGUAGE_PRESETS:
            self._language = "zh"

        self._recognizer = None
        self._load_lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._load_error: str = ""
        self._loaded_model_path: str = ""
        self._load_ms: float = 0.0

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> None:
        norm = (language or "zh").strip().lower()
        if norm not in VOICE_LANGUAGE_PRESETS:
            norm = "zh"
        if norm == self._language:
            return
        with self._load_lock:
            self._language = norm
            self._recognizer = None
        self.preload_async()

    def resolve_files(self) -> Optional[Tuple[Path, Path]]:
        d = self._explicit_dir if (self._explicit_dir and self._explicit_dir.is_dir()) else find_sensevoice_model_dir(self.project_root)
        if d is None:
            return None
        tokens = d / "tokens.txt"
        model = d / "model.int8.onnx"
        if not model.is_file():
            model = d / "model.onnx"
        if tokens.is_file() and model.is_file():
            return model, tokens
        return None

    @property
    def is_available(self) -> bool:
        if self._recognizer is not None:
            return True
        if self.resolve_files() is None:
            return False
        try:
            import sherpa_onnx  # noqa: F401
            return True
        except Exception:
            return False

    @property
    def is_loaded(self) -> bool:
        return self._recognizer is not None

    @property
    def load_error(self) -> str:
        return self._load_error

    @property
    def loaded_model_name(self) -> str:
        return Path(self._loaded_model_path).name if self._loaded_model_path else ""

    def ensure_loaded(self) -> bool:
        if self._recognizer is not None:
            return True
        with self._load_lock:
            if self._recognizer is not None:
                return True
            files = self.resolve_files()
            if files is None:
                self._load_error = "未找到本地 SenseVoice 模型文件"
                return False
            model_path, tokens_path = files
            t0 = time.perf_counter()
            try:
                import sherpa_onnx  # type: ignore

                self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=str(model_path),
                    tokens=str(tokens_path),
                    num_threads=self.num_threads,
                    sample_rate=16000,
                    provider="cpu",
                    language=self._language,
                    use_itn=True,
                )
                self._loaded_model_path = str(model_path)
                self._load_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                self._load_error = ""
                return True
            except Exception as e:
                self._load_error = str(e)
                return False

    def preload_async(self) -> None:
        if self._recognizer is not None or not self.is_available:
            return
        threading.Thread(target=self.ensure_loaded, daemon=True, name="sensevoice_preload").start()

    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000) -> Tuple[str, float]:
        """将 16-bit mono PCM 音频本地 CPU 极速转写为中英文文本，返回 (text, elapsed_ms)。"""
        if not pcm_bytes or len(pcm_bytes) < 320:
            return "", 0.0
        if not self.ensure_loaded():
            raise RuntimeError(self._load_error or "SenseVoice 未就绪")
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size == 0:
            return "", 0.0
        t0 = time.perf_counter()
        with self._infer_lock:
            stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, samples)
            self._recognizer.decode_stream(stream)
            raw_text = str(getattr(stream.result, "text", "") or "")
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return clean_sensevoice_text(raw_text), elapsed_ms
