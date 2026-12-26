"""v3.3 独立思考/规划/问答大脑（支持 DeepSeek-Flash / Gemini 原生 / Kimi / Qwen 自由搭配）。

核心设计原则：
1. 与“视觉操控执行手（GUI Actor）”完全解耦，用户在 ⚙ 设置里可独立指定思考模型（如 deepseek-flash）
   与视觉操控点击模型（推荐 Gemini 3 Flash 原生 REST）。
2. 严控思考模型“疯狂自言自语停不下来”：
   - 强约束 Prompt（严禁长篇推理/自我怀疑/展开讨论，只输出精炼 JSON）；
   - 严格 max_tokens 硬顶（规划/反思 <= 280，纯问答 <= 480）；
   - 仅在 3 个低频关键节点介入，顺风操作 0 延迟开销：
     (a) 多步骤复杂任务开局拆分 3–5 步里程碑路线图；
     (b) 连续卡壳/循环时冷静给出 1 句换路建议；
     (c) 纯知识问答与查询结果总结（省 Gemini 额度）。
"""

from __future__ import annotations

from typing import List, Tuple

from app.agent.model_client import ModelConfig, MultimodalModelClient, _extract_best_json_dict


_PLAN_SYSTEM_PROMPT = """你是 Windows 桌面操控的【极简路线规划师】。
严格纪律：
- 严禁废话、严禁长篇推理、严禁自我怀疑！
- 把用户目标拆成 2~5 个顺序清晰的阶段里程碑，每条不超过 18 个汉字。
- 必须严格只输出 1 个 JSON 对象，不要任何额外解释：
{"steps":["1. ...","2. ...","3. ..."]}"""

_REFLECT_SYSTEM_PROMPT = """你是 Windows 桌面操控的【冷静卡壳诊断师】。
严格纪律：
- 严禁废话和反复猜测，只给 1 句可直接执行的换路指令（<= 35 字）。
- 例如：换右键菜单单步点新建再点文本文档 / 直接用记事本保存 / 最大化窗口看完整侧边栏 / 耐心等页面加载完。
- 严格只输出 1 个 JSON 对象：
{"advice":"1句具体换路指令"}"""

_QA_SYSTEM_PROMPT = """你是运行在 Windows 桌面上的【极简问答大脑】。
严格纪律：
- 回答清晰、准确、分点简洁（<= 220 字），严禁啰嗦和自我怀疑。
- 严格只输出 1 个 JSON 对象：
{"reply":"1~2句自然口语摘要(<=40字)","answer_text":"完整清晰的分点文字回答"}"""


def is_multi_step_goal(user_goal: str) -> bool:
    """判断任务是否属于值得先由思考脑列路线图的多步目标（简单单步指令跳过，省时 0ms）。"""
    g = (user_goal or "").strip()
    if len(g) >= 22:
        return True
    markers = ("然后", "并且", "再", "之后", "接着", "并保存", "发给", "新建", "1.", "2.", "；", ";")
    return sum(1 for m in markers if m in g) >= 1


class ThinkingBrainClient:
    """独立思考脑：负责开局路线拆解、卡壳反思与纯问答（不碰键鼠、不拖慢顺风单步点击）。"""

    def __init__(self, root_config: ModelConfig) -> None:
        self._root_config = root_config
        self._planner_cfg = root_config.resolve_planner_config()
        self._client = MultimodalModelClient(self._planner_cfg)

    @property
    def enabled(self) -> bool:
        return bool(self._root_config.planner_enabled and self._planner_cfg.api_key.strip())

    @property
    def label(self) -> str:
        return f"{self._planner_cfg.provider}/{self._planner_cfg.model}"

    def update_config(self, root_config: ModelConfig) -> None:
        self._root_config = root_config
        self._planner_cfg = root_config.resolve_planner_config()
        self._client.close()
        self._client = MultimodalModelClient(self._planner_cfg)

    def close(self) -> None:
        self._client.close()

    def test_connection(self) -> Tuple[bool, str, float]:
        if not self._planner_cfg.api_key.strip():
            return False, "所选思考模型所属厂家尚未填写 API Key。", 0.0
        try:
            text, ms = self._client.chat_text(
                "只回复 OK，不要输出任何多余字符。",
                "连通性测试",
                max_tokens=16,
                json_mode=False,
            )
            return True, f"思考脑连接成功：{self.label}（{ms:.0f}ms，回复：{text.strip()[:16]}）", ms
        except Exception as e:
            return False, f"思考脑连接失败（{self.label}）：{e}", 0.0

    def build_task_plan(self, user_goal: str) -> Tuple[List[str], float]:
        """多步任务开局一次性拆出 2~5 步里程碑（超时或异常自动跳过，绝不阻断主流程）。"""
        if not self.enabled or not is_multi_step_goal(user_goal):
            return [], 0.0
        try:
            raw, ms = self._client.chat_text(
                _PLAN_SYSTEM_PROMPT,
                f"用户目标：{user_goal[:240]}",
                max_tokens=260,
                json_mode=True,
            )
            obj = _extract_best_json_dict(raw) or {}
            steps = obj.get("steps")
            if isinstance(steps, list):
                cleaned = [str(s).strip()[:28] for s in steps if str(s).strip()][:5]
                return cleaned, ms
        except Exception:
            pass
        return [], 0.0

    def reflect_on_stall(self, user_goal: str, recent_actions: List[str], screen_hint: str) -> Tuple[str, float]:
        """仅在操控手连续卡壳/异常时介入，给出一句冷静精准的换路指令。"""
        if not self.enabled:
            return "", 0.0
        hist = "\n".join(f"- {a}" for a in recent_actions[-5:])
        prompt = f"目标：{user_goal[:180]}\n当前窗口：{screen_hint[:80]}\n最近卡壳记录：\n{hist}"
        try:
            raw, ms = self._client.chat_text(
                _REFLECT_SYSTEM_PROMPT,
                prompt,
                max_tokens=180,
                json_mode=True,
            )
            obj = _extract_best_json_dict(raw) or {}
            advice = str(obj.get("advice", "")).strip()[:60]
            return advice, ms
        except Exception:
            return "", 0.0

    def answer_question(self, question: str, context: str = "") -> Tuple[str, str, float]:
        """用独立的思考脑快速回答纯问答（返回 口语短答, 完整文字卡片内容, 耗时ms）。"""
        if not self.enabled:
            return "", "", 0.0
        user_msg = f"问题：{question[:300]}"
        if context:
            user_msg += f"\n参考上下文：{context[:240]}"
        try:
            raw, ms = self._client.chat_text(
                _QA_SYSTEM_PROMPT,
                user_msg,
                max_tokens=480,
                json_mode=True,
            )
            obj = _extract_best_json_dict(raw) or {}
            reply = str(obj.get("reply", "")).strip()
            answer = str(obj.get("answer_text", "")).strip() or reply
            if not reply and answer:
                reply = answer.splitlines()[0][:45]
            return reply, answer, ms
        except Exception:
            return "", "", 0.0
