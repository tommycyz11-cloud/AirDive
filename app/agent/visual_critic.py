"""v3.5 Phase 2 看图视觉卡壳裁决器（Visual Stall Critic，彻底取代盲人纯文本 planner_reflect）。

核心设计（吸收 5 轮交叉评审修正）：
1. 顺风操作 0ms 零调用；仅在连续卡壳 / 触发循环熔断时介入；
2. **必须把当前最新截屏（1024px 压缩图）+ TaskState + 最近失败动作 + 动态画面信号一起发给视觉模型**，
   彻底终结纯文本思考脑看不见图却胡乱指挥“双击列表第二个项目”的智障行为；
3. 支持 4 路明确裁决（特别补齐 DONE 出口，直接解决 [16] B 站视频其实早已在播放却狂点 6 步的问题）：
   - `DONE`：肉眼核实目标其实已达成（如视频已在播放、页面已打开），立刻优雅结束任务；
   - `TRY_ALT`：给出 1 句基于当前真实画面的具体换路策略（如改用 Win+方向键 / Win+S 搜索）；
   - `ZOOM`：目标图标太小或难以辨认（如 14px 播放/暂停按钮），要求局部放大 3× 核实；
   - `ASK_USER`：确认目标文件不存在或需要用户澄清，触发真正可互动的问答！
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

from PIL import Image

from app.agent.model_client import (
    ModelConfig,
    MultimodalModelClient,
    _extract_best_json_dict,
    encode_image_data_url,
)


_CRITIC_SYSTEM_PROMPT = """你是 Windows 桌面操控的【视觉卡壳裁决专家】。
执行手在当前画面连续卡壳、触发循环熔断或需要阶段验收。请**仔细肉眼观察附带的最新截图**与用户最新纠偏约束，只从以下 4 种裁决中选 1 个，严格输出 1 个极简 JSON：
1. verdict="DONE"：目标其实在当前画面已经达成了（例如视频时间轴在推进/动态画面已激活、窗口已居中、页面已就绪；或画画任务已经把主体、轮廓与关键细节如虾身/虾须/虾腿/虾眼或车身/车窗/双轮/车灯完整画好），无需再继续叠画！填 message。**红线：画画任务若画布仅有一两笔或明显缺核心部位，严禁返回 DONE，必须返回 TRY_ALT 指导继续用 draw_strokes 画完！**
2. verdict="TRY_ALT"：当前路径不通，基于你亲眼看到的截图给 1 句明确换路指令（<=45字，**必须严格服从【用户最新纠偏约束】，例如用户要求用水彩/毛笔就绝不能建议换铅笔！** 严禁建议 Alt+N,P,D 这种多字母顺序按键序列），填 advice。
3. verdict="ZOOM"：目标纯图标太小看不清状态（如 14px 播放/暂停图标），给出 0~1000 整数坐标 zoom_x, zoom_y 放大 3 倍核实。
4. verdict="ASK_USER"：确认桌面上/当前目录确实不存在用户要找的文件，或确实需要用户回答补充信息，填 message（如实说明你看到了哪些相近文件）。

严格只输出 JSON：
{"verdict":"DONE|TRY_ALT|ZOOM|ASK_USER","advice":"换路指令","message":"给用户的清晰汇报或提问","zoom_x":500,"zoom_y":500}"""


@dataclass
class VisualCriticVerdict:
    verdict: str = "TRY_ALT"  # "DONE" | "TRY_ALT" | "ZOOM" | "ASK_USER"
    advice: str = ""
    message: str = ""
    zoom_x: Optional[int] = None
    zoom_y: Optional[int] = None
    latency_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0


def parse_critic_verdict(raw_text: str) -> Optional[VisualCriticVerdict]:
    obj = _extract_best_json_dict(raw_text or "")
    if not obj:
        return None
    v = str(obj.get("verdict", "")).strip().upper()
    if v not in ("DONE", "TRY_ALT", "ZOOM", "ASK_USER"):
        return None

    def _opt_1000(val) -> Optional[int]:
        if val is None or val == "":
            return None
        try:
            iv = int(round(float(val)))
            if 0 <= iv <= 1000:
                return iv
        except Exception:
            pass
        return None

    return VisualCriticVerdict(
        verdict=v,
        advice=str(obj.get("advice", "")).strip()[:120],
        message=str(obj.get("message", "")).strip()[:220],
        zoom_x=_opt_1000(obj.get("zoom_x")),
        zoom_y=_opt_1000(obj.get("zoom_y")),
    )


def run_visual_critic(
    client: MultimodalModelClient,
    *,
    user_goal: str,
    image: Image.Image,
    window_context: str,
    task_state_block: str,
    recent_actions: List[str],
    stall_reason: str,
    active_corrections: Optional[List[str]] = None,
) -> Optional[VisualCriticVerdict]:
    """用当前视觉客户端看图裁决卡壳（共用进程级 Keep-Alive 连接池，0 额外建连开销）。"""
    try:
        data_url, _ = encode_image_data_url(image, max_edge=1024, lossless=False)
        hist_text = "\n".join(f"- {a}" for a in recent_actions[-6:])
        corr_block = ""
        if active_corrections:
            corr_block = "\n【用户最新纠偏约束（最高优先级，严禁违背！）】\n" + "\n".join(
                f"- {c}" for c in active_corrections[-3:]
            )
        user_text = (
            f"【用户目标】{user_goal}{corr_block}\n"
            f"【卡壳/验收原因】{stall_reason}\n"
            f"【前台窗口】{window_context}\n"
            f"【当前已验证工作记忆】{task_state_block}\n"
            f"【最近操作记录】\n{hist_text}"
        )
        messages = [
            {"role": "system", "content": _CRITIC_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ]
        raw, pt, ct, ms = client._post_chat(
            messages,
            max_tokens=240,
            json_mode=True,
            media_resolution="MEDIA_RESOLUTION_MEDIUM",
        )
        verdict = parse_critic_verdict(raw)
        if verdict is not None:
            verdict.latency_ms = ms
            verdict.prompt_tokens = pt
            verdict.completion_tokens = ct
        return verdict
    except Exception:
        return None
