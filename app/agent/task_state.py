"""v3.5 Phase 2 结构化工作记忆（区分 claimed vs verified + 带作用域/TTL 的负向事实表 + 止损计数）。

核心设计原则（吸收 5 轮外部 AI 交叉评审修正）：
1. 严格区分「模型声称 (claimed_stage)」与「代码实证 (verified_facts)」：
   - `verified_facts` 只允许由代码观测（OS 窗口句柄/标题/坐标、GoalVerifier、用户真实回答、动态画面基线）写入，
     绝不把 VLM 自报猜测或单次普通 `window_diff` 当作已完成里程碑固化！
2. `ruled_out`（已排除死胡同）必须带作用域 (scope) 与有效期 (TTL) + 明确逃生口：
   - 防止刚关掉的无效文件夹下一秒被原地重开 3 次（根治 [14] 103040 反复重开「文档资料」）；
   - 若用户在新纠偏里主动点名该目标，立即自动移出 `ruled_out`；
   - `REPLACE_GOAL` 时整体清空，绝不污染新任务。
3. 显式管理 `search_attempts`、`not_found_count` 与真问答 `user_answers`，支撑“查无此物即止损询问”闭环。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Dict, List, Optional


_NORM_STRIP_RE = re.compile(r"[\s\"'“”‘’「」『』()（）\[\]【】:：]+")


def normalize_target_key(name: str) -> str:
    return _NORM_STRIP_RE.sub("", (name or "").strip().lower())


@dataclass
class RuledOutEntry:
    target: str
    reason: str
    added_turn: int
    scope: str = "open_target"  # "open_target" | "click_target" | "search_query"
    ttl_turns: int = 12

    def is_active(self, current_turn: int) -> bool:
        return (current_turn - self.added_turn) <= self.ttl_turns


@dataclass
class TaskState:
    goal: str
    claimed_stage: str = ""
    verified_facts: List[str] = field(default_factory=list)
    ruled_out: List[RuledOutEntry] = field(default_factory=list)
    opened_folders: List[str] = field(default_factory=list)
    search_attempts: int = 0
    not_found_count: int = 0
    user_answers: List[str] = field(default_factory=list)
    dynamic_screen_active: bool = False
    dynamic_motion_ratio: float = 0.0

    def add_verified_fact(self, fact: str, max_items: int = 8) -> None:
        cleaned = (fact or "").strip()[:110]
        if not cleaned:
            return
        if cleaned in self.verified_facts:
            return
        self.verified_facts.append(cleaned)
        if len(self.verified_facts) > max_items:
            self.verified_facts = self.verified_facts[-max_items:]

    def record_opened_folder(self, folder_name: str) -> None:
        cleaned = (folder_name or "").strip()
        if not cleaned or cleaned in ("文件资源管理器", "此电脑", "快速访问", "主页"):
            return
        if cleaned not in self.opened_folders:
            self.opened_folders.append(cleaned)
            if len(self.opened_folders) > 6:
                self.opened_folders = self.opened_folders[-6:]

    def add_ruled_out(
        self,
        target: str,
        reason: str,
        turn_index: int,
        *,
        scope: str = "open_target",
        ttl_turns: int = 12,
    ) -> None:
        t_clean = (target or "").strip()
        t_norm = normalize_target_key(t_clean)
        if len(t_norm) < 2:
            return
        # 更新已有同类条目，避免重复堆积
        for item in self.ruled_out:
            if normalize_target_key(item.target) == t_norm and item.scope == scope:
                item.reason = reason[:90]
                item.added_turn = turn_index
                item.ttl_turns = ttl_turns
                return
        self.ruled_out.append(
            RuledOutEntry(
                target=t_clean[:40],
                reason=reason[:90],
                added_turn=turn_index,
                scope=scope,
                ttl_turns=ttl_turns,
            )
        )
        if len(self.ruled_out) > 8:
            self.ruled_out = self.ruled_out[-8:]

    def unblock_if_mentioned(self, user_text: str) -> List[str]:
        """逃生口：若用户最新指令主动提到某个曾被排除的目标，立即解除拦截。"""
        u_norm = normalize_target_key(user_text)
        if not u_norm:
            return []
        removed: List[str] = []
        kept: List[RuledOutEntry] = []
        for entry in self.ruled_out:
            t_norm = normalize_target_key(entry.target)
            if t_norm and t_norm in u_norm and not any(w in user_text for w in ("关掉", "关闭", "不要", "别开", "别进")):
                removed.append(entry.target)
            else:
                kept.append(entry)
        self.ruled_out = kept
        return removed

    def find_ruled_out(self, candidate_name: str, current_turn: int, scope: str = "open_target") -> Optional[RuledOutEntry]:
        c_norm = normalize_target_key(candidate_name)
        if len(c_norm) < 2:
            return None
        for entry in self.ruled_out:
            if not entry.is_active(current_turn):
                continue
            if scope and entry.scope != scope:
                continue
            e_norm = normalize_target_key(entry.target)
            if not e_norm:
                continue
            if c_norm == e_norm or (len(e_norm) >= 2 and e_norm in c_norm) or (len(c_norm) >= 2 and c_norm in e_norm):
                return entry
        return None

    def add_user_answer(self, answer: str) -> None:
        cleaned = (answer or "").strip()[:180]
        if not cleaned:
            return
        self.user_answers.append(cleaned)
        if len(self.user_answers) > 4:
            self.user_answers = self.user_answers[-4:]
        self.not_found_count = 0
        self.add_verified_fact(f"用户补充回答：{cleaned[:80]}")

    def set_dynamic_motion(self, active: bool, motion_ratio: float) -> None:
        self.dynamic_screen_active = bool(active)
        self.dynamic_motion_ratio = round(float(motion_ratio), 4)

    def reset_for_new_goal(self, new_goal: str) -> None:
        """REPLACE_GOAL 彻底切换目标时调用：清空旧目标历史状态、死胡同与计数，防止新旧指令互殴！"""
        self.goal = (new_goal or "").strip()
        self.claimed_stage = ""
        self.verified_facts.clear()
        self.ruled_out.clear()
        self.opened_folders.clear()
        self.search_attempts = 0
        self.not_found_count = 0
        self.user_answers.clear()
        self.dynamic_screen_active = False
        self.dynamic_motion_ratio = 0.0

    def to_prompt_block(self, current_turn: int) -> str:
        """输出固定 ~120~180 Token 的结构化状态摘要供视觉模型参考（严格区分已验证与声称）。"""
        active_ruled = [
            {"target": e.target, "reason": e.reason}
            for e in self.ruled_out
            if e.is_active(current_turn)
        ]
        payload: Dict[str, object] = {
            "verified_facts": self.verified_facts[-6:],
            "ruled_out_dead_ends": active_ruled,
            "search_attempts": self.search_attempts,
        }
        if self.claimed_stage:
            payload["claimed_stage"] = self.claimed_stage[:48]
        if self.user_answers:
            payload["user_answers"] = self.user_answers[-3:]
        if self.dynamic_screen_active:
            payload["dynamic_screen"] = f"ACTIVE(motion={self.dynamic_motion_ratio:.3f}, 画面内容正持续自动变化/播放中)"
        return json.dumps(payload, ensure_ascii=False)
