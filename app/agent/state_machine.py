"""Day 6-7 动作状态机、高危单次执行锁与步数/雷同熔断器。

核心设计（对齐 v2.1）：
1. 显式状态流转：PLANNED -> DISPATCHED(上锁) -> SETTLING -> OBSERVING -> CONFIRMED / DEFINITE_FAIL / UNKNOWN。
2. 高危动作单次执行锁：按 (task_id, action_type, target_fingerprint) 永久加锁，一旦发出
   即使结果 UNKNOWN 也绝不自动重放，唯有用户显式解锁才允许再次执行。
3. 最大步数上限（仅计真实执行动作数，不含思考/缩放/询问，默认 15 步到达后暂停询问）。
4. 连续雷同动作熔断：同一 (窗口句柄, 动作类型, 目标指纹) 连续 3 次无明确进展则熔断暂停。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Set, Tuple


class StepPhase(str, Enum):
    PLANNED = "PLANNED"
    DISPATCHED = "DISPATCHED"
    SETTLING = "SETTLING"
    OBSERVING = "OBSERVING"
    CONFIRMED = "CONFIRMED"
    DEFINITE_FAIL = "DEFINITE_FAIL"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ActionFingerprint:
    fg_hwnd: int
    action_type: str
    target_key: str

    def high_risk_key(self, task_id: str) -> Tuple[str, str, str]:
        return (task_id, self.action_type, f"{self.fg_hwnd}:{self.target_key}")


@dataclass
class GuardCheckResult:
    allowed: bool
    reason: str = ""
    code: str = "OK"  # "OK" | "LOCKED_HIGH_RISK" | "MAX_STEPS_REACHED" | "REPEATED_LOOP"


class TaskStateMachine:
    """单任务执行状态机：管高危单次锁、步数上限与连续雷同动作熔断。"""

    def __init__(
        self,
        task_id: str,
        max_action_steps: int = 15,
        max_identical_streak: int = 3,
    ) -> None:
        self.task_id = task_id
        self.max_action_steps = max_action_steps
        self.max_identical_streak = max_identical_streak

        self.phase: StepPhase = StepPhase.PLANNED
        self.executed_action_steps: int = 0
        self._high_risk_locks: Set[Tuple[str, str, str]] = set()
        self._recent_fingerprints: List[ActionFingerprint] = []
        self._recent_turn_sigs: List[str] = []  # 轮次级微批指纹，抓出 [click,ctrl+a,type] 循环空转
        self._cycle_window: List[str] = []  # 不随 CONFIRMED 清空的近 14 步跨状态行为窗，专抓 A->B->A->B 乒乓死循环！
        self._step_limit_ceiling: int = max_action_steps

    def check_turn_cycle(self, turn_sig: str, max_repeat: int = 2) -> GuardCheckResult:
        """检测跨轮次连招死循环（例如连续 2 轮完全相同的 3 步连招均无界面变化）。"""
        if len(self._recent_turn_sigs) >= max_repeat:
            if all(s == turn_sig for s in self._recent_turn_sigs[-max_repeat:]):
                return GuardCheckResult(
                    allowed=False,
                    code="REPEATED_TURN_CYCLE",
                    reason=f"检测到连续 {max_repeat} 轮重复相同连招 [{turn_sig}] 且无变化，强制打断换策略。",
                )
        return GuardCheckResult(allowed=True)

    def check_pingpong_cycle(self, stable_sig: str) -> GuardCheckResult:
        """跨 CONFIRMED 检测 2 步乒乓循环 (A->B->A->B->A) 与 3 步循环 (A->B->C->A->B->C)，根治连开连关错误软件！"""
        w = self._cycle_window
        # 1. 2 步乒乓循环：A, B, A, B 后又打算做 A
        if len(w) >= 4 and w[-4] == stable_sig and w[-2] == stable_sig and w[-1] == w[-3] and w[-1] != stable_sig:
            return GuardCheckResult(
                allowed=False,
                code="PINGPONG_CYCLE",
                reason=f"检测到 2 步往返死循环（反复 [{stable_sig}] ↔ [{w[-1]}]），强制打断换路！",
            )
        # 2. 3 步循环：A, B, C, A, B, C 后又打算做 A
        if (
            len(w) >= 6
            and w[-6] == stable_sig
            and w[-3] == stable_sig
            and w[-5] == w[-2]
            and w[-4] == w[-1]
        ):
            return GuardCheckResult(
                allowed=False,
                code="PINGPONG_CYCLE",
                reason=f"检测到 3 步往返死循环 [{stable_sig}]，强制打断换路！",
            )
        return GuardCheckResult(allowed=True)

    def record_pingpong_sig(self, stable_sig: str) -> None:
        self._cycle_window.append(stable_sig)
        if len(self._cycle_window) > 14:
            self._cycle_window = self._cycle_window[-14:]

    def record_turn_sig(self, turn_sig: str) -> None:
        self._recent_turn_sigs.append(turn_sig)
        if len(self._recent_turn_sigs) > 8:
            self._recent_turn_sigs = self._recent_turn_sigs[-8:]

    def extend_step_limit(self, extra_steps: int = 20) -> None:
        """用户点击“继续”或插话纠偏后扩充本次任务步数上限。"""
        self._step_limit_ceiling += max(1, extra_steps)

    def reset_loop_counters(self) -> None:
        """用户中途插话纠偏后清空历史雷同计数，防止新指令被旧子目标的熔断误伤。"""
        self._recent_fingerprints.clear()
        self._recent_turn_sigs.clear()
        self._cycle_window.clear()

    def unlock_high_risk(self, fp: ActionFingerprint) -> None:
        """仅在用户显式要求“再发一次”时手动解锁指定高危指纹。"""
        self._high_risk_locks.discard(fp.high_risk_key(self.task_id))

    def is_high_risk_locked(self, fp: ActionFingerprint) -> bool:
        return fp.high_risk_key(self.task_id) in self._high_risk_locks

    def check_before_dispatch(
        self,
        fp: ActionFingerprint,
        *,
        is_high_risk: bool,
        counts_as_action: bool = True,
    ) -> GuardCheckResult:
        """在真正调用 SendInput/打字前进行状态机安全闸检查。"""
        # 1. 高危单次执行锁（一票否决红线 ④）
        if is_high_risk and self.is_high_risk_locked(fp):
            return GuardCheckResult(
                allowed=False,
                code="LOCKED_HIGH_RISK",
                reason=f"高危动作 [{fp.action_type} @ {fp.target_key}] 已执行过一次并上锁，禁止自动重复执行。",
            )

        # 2. 步数上限（仅统计真实执行动作）
        if counts_as_action and self.executed_action_steps >= self._step_limit_ceiling:
            return GuardCheckResult(
                allowed=False,
                code="MAX_STEPS_REACHED",
                reason=f"已达到当前步数上限（{self._step_limit_ceiling} 步），暂停等待您确认是否继续。",
            )

        # 3. 连续雷同动作熔断（滚轮翻页允许更多次，避免误杀合法翻页）
        limit = 6 if fp.action_type == "scroll" else self.max_identical_streak
        if len(self._recent_fingerprints) >= limit:
            tail = self._recent_fingerprints[-limit:]
            if all(item == fp for item in tail):
                return GuardCheckResult(
                    allowed=False,
                    code="REPEATED_LOOP",
                    reason=f"检测到连续 {limit} 次相同动作 [{fp.action_type} @ {fp.target_key}] 无进展，已熔断暂停。",
                )

        return GuardCheckResult(allowed=True)

    def mark_dispatched(
        self,
        fp: ActionFingerprint,
        *,
        is_high_risk: bool,
        counts_as_action: bool = True,
    ) -> None:
        self.phase = StepPhase.DISPATCHED
        if is_high_risk:
            self._high_risk_locks.add(fp.high_risk_key(self.task_id))
        if counts_as_action:
            self.executed_action_steps += 1
            self._recent_fingerprints.append(fp)
            if len(self._recent_fingerprints) > 12:
                self._recent_fingerprints = self._recent_fingerprints[-12:]

    def mark_settling(self) -> None:
        self.phase = StepPhase.SETTLING

    def mark_observing(self) -> None:
        self.phase = StepPhase.OBSERVING

    def mark_outcome(self, outcome: str) -> None:
        if outcome == "CONFIRMED":
            self.phase = StepPhase.CONFIRMED
            # 确认推进后清空连续雷同计数，防止后续合法重复操作被误拦
            self._recent_fingerprints.clear()
            self._recent_turn_sigs.clear()
        elif outcome == "DEFINITE_FAIL":
            self.phase = StepPhase.DEFINITE_FAIL
        else:
            self.phase = StepPhase.UNKNOWN
