"""Day 6-7 双层高危安全闸门（模型自报 + 本地硬规则兜底）。

核心设计（对齐 v2.1）：
1. 层 1：大模型自报 is_high_risk=True，或目标文案/意图命中高危词（发送/删除/支付/提交/覆盖保存/卸载/格式化等）。
2. 层 2（本地硬规则防模型漏报）：
   - 当前台进程属于聊天/邮箱/电商客户端（微信/企业微信/钉钉/飞书/QQ/Outlook/Foxmail/Telegram 等）时：
     * 任何 Enter / Ctrl+Enter / Alt+S 快捷键强制拦截确认；
     * 点击无文本的未知纯图标（如纸飞机发送/垃圾桶删除）强制拦截确认。
   - 任何涉及 Win+R、Shift+Delete、Alt+F4 或打开终端/PowerShell 的动作强制拦截确认。
   - 目标控件为密码框（is_password=True）时，直接判定为 BLOCKED_PASSWORD（禁止自动打字，交还人工）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

# 绝对不可逆/破坏性/财务类高危词（任何软件中都拦截）
ALWAYS_HIGH_RISK_KEYWORDS = (
    "删除",
    "移除",
    "清空",
    "彻底删除",
    "格式化",
    "支付",
    "付款",
    "转账",
    "立即购买",
    "确认下单",
    "覆盖",
    "覆盖保存",
    "另存为文本文件",
    "替换",
    "卸载",
    "注销",
    "退出登录",
    "允许访问",
    "delete",
    "remove",
    "erase",
    "format",
    "pay",
    "checkout",
    "purchase",
    "overwrite",
    "save as plain text",
    "uninstall",
    "authorize",
)

# 仅在聊天/邮箱/电商等对外通讯或交易上下文中才拦截的发送/提交类词（不误拦 Gemini/ChatGPT/搜索框提问）
COMM_ONLY_HIGH_RISK_KEYWORDS = (
    "发送",
    "发表",
    "发布",
    "提交",
    "确认提交",
    "send",
    "submit",
)

# 前台命中这些进程时，对 Enter/Ctrl+Enter、发送/提交词 和无文字纯图标启用本地硬闸门
SENSITIVE_COMM_PROCESSES = (
    "wechat",
    "weixin",
    "wxwork",
    "dingtalk",
    "feishu",
    "lark",
    "qq",
    "tim",
    "telegram",
    "discord",
    "slack",
    "teams",
    "outlook",
    "foxmail",
    "thunderbird",
    "mailmaster",
)

SENSITIVE_COMM_TITLE_KEYWORDS = (
    "微信",
    "企业微信",
    "钉钉",
    "飞书",
    "邮箱",
    "邮件",
    "淘宝",
    "天猫",
    "京东",
    "拼多多",
    "支付宝",
    "收银台",
    "结算",
    "gmail",
    "outlook",
    "mail",
    "whatsapp",
    "telegram",
)


@dataclass(frozen=True)
class RiskDecision:
    level: str            # "GREEN" | "YELLOW" | "RED" | "BLOCKED_PASSWORD"
    requires_confirm: bool
    reasons: tuple[str, ...]
    summary: str


def _is_comm_or_commerce_context(process_name: str, window_title: str) -> bool:
    p = (process_name or "").lower()
    t = (window_title or "").lower()
    if any(k in p for k in SENSITIVE_COMM_PROCESSES):
        return True
    if any(k in t for k in SENSITIVE_COMM_TITLE_KEYWORDS):
        return True
    return False


def _normalize_hotkey(keys: Optional[Iterable[str]]) -> tuple[str, ...]:
    if not keys:
        return ()
    return tuple(sorted(k.strip().lower() for k in keys if k and k.strip()))


def evaluate_risk(
    action_type: str,
    *,
    model_high_risk: bool = False,
    intent_label: str = "",
    target_text: str = "",
    target_control_type: str = "",
    target_is_password: bool = False,
    keys: Optional[Iterable[str]] = None,
    text_to_type: str = "",
    fg_process: str = "",
    fg_title: str = "",
) -> RiskDecision:
    """对单步待执行动作进行双层高危评估（独立于规划模型，防漏报且不误拦普通 AI 问答）。"""
    reasons: list[str] = []
    act = action_type.strip().lower()
    in_comm = _is_comm_or_commerce_context(fg_process, fg_title)

    # 绝对红线：密码框禁止自动输入
    if target_is_password and act in ("type_text", "click", "hotkey"):
        return RiskDecision(
            level="BLOCKED_PASSWORD",
            requires_confirm=True,
            reasons=("target_is_password_field",),
            summary="目标为密码输入框，已暂停并交由您亲自输入",
        )

    # 层 1：模型自报高危
    if model_high_risk:
        reasons.append("model_flagged_high_risk")

    # 层 1：不可逆/财务破坏词（全局拦截）+ 发送/提交词（仅对外通讯/交易拦截）
    combined = f"{target_text} {intent_label}".lower()
    for kw in ALWAYS_HIGH_RISK_KEYWORDS:
        if kw in combined:
            reasons.append(f"keyword:{kw}")
            break
    if in_comm:
        for kw in COMM_ONLY_HIGH_RISK_KEYWORDS:
            if kw in combined:
                reasons.append(f"comm_keyword:{kw}")
                break

    # 层 2：危险组合键硬规则
    norm_keys = _normalize_hotkey(keys)
    if act == "hotkey" and norm_keys:
        if set(norm_keys) in (
            {"delete", "shift"},
            {"alt", "f4"},
        ):
            reasons.append(f"dangerous_hotkey:{'+'.join(norm_keys)}")

        # 聊天/邮箱/电商客户端内的 Enter / Ctrl+Enter / Alt+S 极易误发送消息或提交订单
        if in_comm and set(norm_keys) in (
            {"enter"},
            {"return"},
            {"ctrl", "enter"},
            {"ctrl", "return"},
            {"alt", "s"},
        ):
            reasons.append(f"comm_send_hotkey:{'+'.join(norm_keys)}")

    # 层 2：聊天/邮箱/电商客户端内点击无文本纯图标（如纸飞机发送/垃圾桶）强制确认
    if act in ("click", "double_click") and in_comm:
        if not (target_text or "").strip():
            reasons.append("comm_unknown_textless_icon")

    # 层 2：禁止无确认输入疑似系统破坏/Shell 启动文本
    if act == "type_text" and text_to_type:
        low = text_to_type.lower()
        for danger in ("powershell", "cmd.exe", "format ", "rm -rf", "del /f", "reg delete"):
            if danger in low:
                reasons.append(f"dangerous_text:{danger.strip()}")
                break

    if reasons:
        desc = intent_label or target_text or act
        return RiskDecision(
            level="RED",
            requires_confirm=True,
            reasons=tuple(reasons),
            summary=f"高危操作拦截：{desc}（触发：{', '.join(reasons)}）",
        )

    # 黄灯：保存/Win+R 提示（不弹阻塞确认）
    if act == "hotkey" and set(norm_keys) in ({"ctrl", "s"}, {"r", "win"}):
        return RiskDecision(level="YELLOW", requires_confirm=False, reasons=("yellow_hotkey",), summary="中风险快捷键")

    return RiskDecision(level="GREEN", requires_confirm=False, reasons=(), summary="常规安全动作")
