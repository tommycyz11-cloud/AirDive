"""v3.6.1 借鉴 MiniSkydive 的「按需原始历史回溯 + 跨任务信息备忘（Computer Memory）」。

设计目标（解决长链路失忆与跨软件任务乏力，且常态几乎 0 额外 Token）：
1. 跨任务工作备忘（CrossTaskFact）：自动沉淀最近 10 条跨任务关键结果/数据（如 Chrome 刚查完的长沙一周天气、
   用户回答的文件路径、模型顺手记下的 `memory_note`），平时仅用 2~5 行极简索引注入上下文（~60-120 tokens）；
2. 全量步骤原始索引（MemoryStep，滚动保留最近 60 步）：每步仅在本地内存保存该帧的高价值 OCR 文本摘要
   与磁盘原图路径（`step_XX_before.jpg`），平时 **0 Token 不上送**；
3. 按需回溯（`recall_memory`）：模型需要回忆前几步或上一个软件里的具体文字/数字/画面时，按 ID（如 `M03`）
   或关键词瞬间从本地内存与磁盘调取完整原始 OCR 文本（及可选历史原图），无需 Alt+Tab 切回旧软件重看，
   彻底终结长任务“做到第 3 页 PPT 就忘了第 1 步查的天气数据”的痛点！
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import datetime
import os
import re
import threading
from typing import Deque, List, Optional, Sequence

from PIL import Image


_TOKEN_SPLIT_RE = re.compile(r"[\s,，。、；;：:!?！？/|()（）\[\]【】\"']+")
_MEM_ID_RE = re.compile(r"\b([MF]\d{1,3})\b", re.IGNORECASE)


@dataclass
class MemoryStep:
    mem_id: str
    task_id: str
    step_index: int
    time_str: str
    fg_process: str
    fg_title: str
    goal_short: str
    action_summary: str
    ocr_text: str = ""
    image_path: str = ""


@dataclass
class CrossTaskFact:
    fact_id: str
    mem_id: str
    time_str: str
    source_window: str
    summary: str


@dataclass
class RecallResult:
    found: bool
    text_for_model: str
    image: Optional[Image.Image] = None
    matched_ids: List[str] = field(default_factory=list)


def _compact_ocr_lines(ocr_lines: Sequence[object], max_chars: int = 1400) -> str:
    """将 WinRT OCR 行去重并压缩为高信噪比纯文本快照（仅供本地按需回溯，不占日常 Token）。"""
    seen: set[str] = set()
    parts: List[str] = []
    total = 0
    for item in ocr_lines or ():
        txt = str(getattr(item, "text", item) or "").strip()
        if len(txt) < 2 or txt in seen:
            continue
        seen.add(txt)
        if total + len(txt) + 3 > max_chars:
            break
        parts.append(txt)
        total += len(txt) + 3
    return " | ".join(parts)


def _extract_query_terms(query: str) -> List[str]:
    raw = (query or "").strip().lower()
    if not raw:
        return []
    parts = [p for p in _TOKEN_SPLIT_RE.split(raw) if len(p) >= 2]
    terms: List[str] = []
    for p in parts:
        terms.append(p)
        # 对中文长词补 2-gram，提高“长沙本周天气”命中“长沙天气 周一 周二”的召回率
        if len(p) >= 4 and any("\u4e00" <= ch <= "\u9fff" for ch in p):
            for i in range(0, min(len(p) - 1, 10), 2):
                bg = p[i : i + 2]
                if len(bg) == 2 and bg not in terms:
                    terms.append(bg)
    return terms[:12]


class ComputerMemory:
    """线程安全的跨任务桌面记忆库（滚窗短索引 + 按需原始 OCR/截图回溯）。"""

    def __init__(self, max_steps: int = 60, max_facts: int = 10) -> None:
        self._lock = threading.Lock()
        self._steps: Deque[MemoryStep] = deque(maxlen=max_steps)
        self._facts: Deque[CrossTaskFact] = deque(maxlen=max_facts)
        self._step_seq: int = 0
        self._fact_seq: int = 0

    def record_step(
        self,
        *,
        task_id: str,
        step_index: int,
        fg_process: str,
        fg_title: str,
        goal: str,
        action_summary: str,
        ocr_lines: Sequence[object] = (),
        image_path: str = "",
    ) -> str:
        ocr_text = _compact_ocr_lines(ocr_lines, max_chars=1400)
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._step_seq += 1
            mem_id = f"M{self._step_seq:02d}"
            self._steps.append(
                MemoryStep(
                    mem_id=mem_id,
                    task_id=task_id,
                    step_index=step_index,
                    time_str=now_str,
                    fg_process=(fg_process or "")[:28],
                    fg_title=(fg_title or "")[:48],
                    goal_short=(goal or "")[:48],
                    action_summary=(action_summary or "")[:80],
                    ocr_text=ocr_text,
                    image_path=image_path or "",
                )
            )
            return mem_id

    def record_fact(
        self,
        summary: str,
        *,
        source_window: str = "",
        mem_id: str = "",
    ) -> Optional[str]:
        cleaned = " ".join((summary or "").strip().split())
        if len(cleaned) < 4:
            return None
        cleaned = cleaned[:220]
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        with self._lock:
            # 去重：若与最近一条事实完全重合则跳过
            for existing in reversed(self._facts):
                if existing.summary == cleaned or (len(cleaned) >= 12 and cleaned in existing.summary):
                    return existing.fact_id
            self._fact_seq += 1
            fid = f"F{self._fact_seq:02d}"
            self._facts.append(
                CrossTaskFact(
                    fact_id=fid,
                    mem_id=mem_id,
                    time_str=now_str,
                    source_window=(source_window or "")[:36],
                    summary=cleaned,
                )
            )
            return fid

    def to_compact_index_block(self, *, max_facts: int = 5, max_pages: int = 4) -> str:
        """生成极简跨任务记忆与可回溯页面索引（~60-120 tokens，平时几乎 0 负担）。"""
        with self._lock:
            facts = list(self._facts)[-max_facts:]
            steps = list(self._steps)

        if not facts and not steps:
            return ""

        lines: List[str] = []
        if facts:
            lines.append("已记录跨任务关键信息（可直接引用，无需重切旧窗口）：")
            for fc in facts:
                src = f" [{fc.source_window}]" if fc.source_window else ""
                ref = f"/{fc.mem_id}" if fc.mem_id else ""
                lines.append(f"  - ({fc.fact_id}{ref} {fc.time_str}{src}) {fc.summary}")

        # 按“不同窗口标题”倒序挑出最近最有信息量的页面供 recall_memory 按需查阅
        distinct_pages: List[MemoryStep] = []
        seen_keys: set[str] = set()
        for st in reversed(steps):
            if len(st.ocr_text) < 20:
                continue
            key = f"{st.fg_process.lower()}|{st.fg_title[:24]}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            distinct_pages.append(st)
            if len(distinct_pages) >= max_pages:
                break

        if distinct_pages:
            page_tags = "；".join(
                f"{p.mem_id}({p.time_str} {p.fg_process}:{p.fg_title[:20] or '无标题'})"
                for p in reversed(distinct_pages)
            )
            lines.append(f"可按需回溯的原始画面索引（用 recall_memory 读取完整文字/旧图）：{page_tags}")

        return "\n".join(lines)

    def recall(
        self,
        query: str,
        *,
        include_image: bool = False,
        max_hits: int = 2,
    ) -> RecallResult:
        """按 ID（如 M03/F01）或关键词检索原始历史 OCR 文本与可选历史原图。"""
        q = (query or "").strip()
        with self._lock:
            steps = list(self._steps)
            facts = list(self._facts)

        if not steps and not facts:
            return RecallResult(found=False, text_for_model="记忆库中暂无历史记录，请直接查看当前屏幕或切换对应窗口。")

        # 1. 优先精确命中 ID（Mxx / Fxx）
        id_matches = [m.upper() for m in _MEM_ID_RE.findall(q)]
        selected_steps: List[MemoryStep] = []
        selected_facts: List[CrossTaskFact] = []
        for mid in id_matches:
            for st in reversed(steps):
                if st.mem_id == mid and st not in selected_steps:
                    selected_steps.append(st)
                    break
            for fc in reversed(facts):
                if fc.fact_id == mid and fc not in selected_facts:
                    selected_facts.append(fc)
                    break

        # 2. 关键词打分检索（覆盖窗口标题、进程名、目标、OCR 原文与跨任务事实）
        terms = _extract_query_terms(q)
        if not selected_steps and terms:
            scored: List[tuple[int, int, MemoryStep]] = []
            for idx, st in enumerate(steps):
                hay = f"{st.fg_title} {st.fg_process} {st.goal_short} {st.action_summary} {st.ocr_text}".lower()
                score = 0
                for t in terms:
                    if t in hay:
                        score += 3 if t in (st.fg_title + " " + st.goal_short).lower() else 1
                if score > 0:
                    scored.append((score, idx, st))
            scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
            for _sc, _idx, st in scored[:max_hits]:
                if st not in selected_steps:
                    selected_steps.append(st)

        if not selected_facts and terms:
            for fc in reversed(facts):
                hay = f"{fc.source_window} {fc.summary}".lower()
                if any(t in hay for t in terms):
                    selected_facts.append(fc)
                    if len(selected_facts) >= 2:
                        break

        # 若未指定明确关键词或全未命中，返回最近 1 条有丰富 OCR 的历史画面兜底
        if not selected_steps and not selected_facts:
            for st in reversed(steps):
                if len(st.ocr_text) >= 20:
                    selected_steps.append(st)
                    break

        if not selected_steps and not selected_facts:
            return RecallResult(found=False, text_for_model=f"未检索到与「{q}」匹配的历史屏幕记录。")

        out_lines: List[str] = [f"【历史回溯结果（查询：{q or '最近记录'}）】"]
        matched_ids: List[str] = []
        for fc in selected_facts:
            matched_ids.append(fc.fact_id)
            out_lines.append(f"- 备忘 {fc.fact_id} ({fc.time_str} {fc.source_window}): {fc.summary}")
        for st in selected_steps[:max_hits]:
            matched_ids.append(st.mem_id)
            out_lines.append(
                f"- 画面 {st.mem_id} ({st.time_str} [{st.fg_process}] {st.fg_title} | 目标:{st.goal_short} | 动作:{st.action_summary})\n"
                f"  原始屏幕文字：{st.ocr_text[:950]}"
            )

        recalled_img: Optional[Image.Image] = None
        if include_image and selected_steps:
            img_p = selected_steps[0].image_path
            if img_p and os.path.isfile(img_p):
                try:
                    with Image.open(img_p) as im:
                        rgb = im.convert("RGB")
                        w, h = rgb.size
                        if max(w, h) > 1024:
                            r = 1024.0 / float(max(w, h))
                            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
                            rgb = rgb.resize((max(1, int(w * r)), max(1, int(h * r))), resample=resample)
                        recalled_img = rgb.copy()
                except Exception:
                    recalled_img = None

        return RecallResult(
            found=True,
            text_for_model="\n".join(out_lines),
            image=recalled_img,
            matched_ids=matched_ids,
        )
