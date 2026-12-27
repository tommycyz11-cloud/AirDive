"""v3.10 自定义主题色板与中英双语 i18n 引擎（无内置模板 · 完全由用户自定义背景/前景/强调色）。"""

from __future__ import annotations

from dataclasses import dataclass
import locale
import re
from typing import Dict

from PySide6.QtGui import QColor


_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

DEFAULT_LIGHT_COLORS = ("#F7F7F8", "#111111", "#111111")
DEFAULT_DARK_COLORS = ("#141416", "#F4F4F5", "#F4F4F5")

UI_FONT_CHOICES = [
    ("Microsoft YaHei UI", "微软雅黑 (系统默认)"),
    ("Segoe UI", "Segoe UI"),
    ("PingFang SC", "PingFang SC"),
    ("HarmonyOS Sans SC", "HarmonyOS Sans"),
    ("Consolas", "Consolas (等宽)"),
]

UI_FONT_SIZE_CHOICES = [12, 13, 14, 15]


def normalize_hex(value: str, fallback: str) -> str:
    m = _HEX_RE.match((value or "").strip())
    if not m:
        return fallback.upper()
    return f"#{m.group(1).upper()}"


def _luminance(hex_color: str) -> float:
    c = QColor(hex_color)
    r, g, b = c.redF(), c.greenF(), c.blueF()
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _blend(hex_a: str, hex_b: str, t: float) -> str:
    ca, cb = QColor(hex_a), QColor(hex_b)
    t = max(0.0, min(1.0, float(t)))
    r = int(round(ca.red() * (1.0 - t) + cb.red() * t))
    g = int(round(ca.green() * (1.0 - t) + cb.green() * t))
    b = int(round(ca.blue() * (1.0 - t) + cb.blue() * t))
    return f"#{r:02X}{g:02X}{b:02X}"


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {max(0.0, min(1.0, alpha)):.3f})"


def detect_windows_dark_mode() -> bool:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except Exception:
        return False


def resolve_ui_lang(ui_language: str) -> str:
    raw = (ui_language or "system").strip().lower()
    if raw in ("zh", "zh-cn", "zh_cn"):
        return "zh"
    if raw in ("en", "en-us", "en_us"):
        return "en"
    try:
        loc = (locale.getdefaultlocale()[0] or "").lower()
    except Exception:
        loc = ""
    return "en" if loc.startswith("en") else "zh"


@dataclass(frozen=True)
class ThemePalette:
    bg: str
    fg: str
    accent: str
    is_dark: bool
    contrast: str
    font_family: str
    font_size: int
    # 自动派生的和谐层级表面色
    sidebar_bg: str
    card_bg: str
    control_bg: str
    control_hover: str
    row_divider: str
    border: str
    border_strong: str
    text_secondary: str
    text_muted: str
    accent_fg: str
    accent_hover: str
    pill_selected_bg: str
    orb_card_rgba: str
    answer_card_rgba: str


def build_theme_palette(
    *,
    theme_bg: str = "#F7F7F8",
    theme_fg: str = "#111111",
    theme_accent: str = "#111111",
    theme_contrast: str = "normal",
    ui_font_family: str = "Microsoft YaHei UI",
    ui_font_size: int = 13,
) -> ThemePalette:
    bg = normalize_hex(theme_bg, "#F7F7F8")
    fg = normalize_hex(theme_fg, "#111111")
    accent = normalize_hex(theme_accent, "#111111")
    is_dark = _luminance(bg) < 0.45
    high_c = (theme_contrast or "normal").strip().lower() == "high"
    font_fam = (ui_font_family or "Microsoft YaHei UI").strip() or "Microsoft YaHei UI"
    font_sz = max(11, min(16, int(ui_font_size or 13)))

    if is_dark:
        sidebar_bg = _blend(bg, "#000000", 0.22)
        card_bg = _blend(bg, "#FFFFFF", 0.055)
        control_bg = _blend(bg, "#FFFFFF", 0.10)
        control_hover = _blend(bg, "#FFFFFF", 0.16)
        pill_sel = _blend(bg, "#FFFFFF", 0.18)
        border = _rgba(fg, 0.22 if high_c else 0.11)
        border_strong = _rgba(fg, 0.36 if high_c else 0.20)
        row_div = _rgba(fg, 0.16 if high_c else 0.08)
        text_sec = _blend(fg, bg, 0.18 if high_c else 0.28)
        text_mut = _blend(fg, bg, 0.32 if high_c else 0.46)
    else:
        sidebar_bg = _blend(bg, fg, 0.025)
        card_bg = _blend(bg, "#FFFFFF", 0.78)
        control_bg = _blend(bg, fg, 0.045)
        control_hover = _blend(bg, fg, 0.095)
        pill_sel = _blend(card_bg, "#FFFFFF", 0.85)
        border = _rgba(fg, 0.22 if high_c else 0.09)
        border_strong = _rgba(fg, 0.36 if high_c else 0.18)
        row_div = _rgba(fg, 0.15 if high_c else 0.07)
        text_sec = _blend(fg, bg, 0.16 if high_c else 0.28)
        text_mut = _blend(fg, bg, 0.32 if high_c else 0.48)

    accent_fg = "#111111" if _luminance(accent) > 0.58 else "#FFFFFF"
    accent_hover = _blend(accent, "#000000" if _luminance(accent) > 0.5 else "#FFFFFF", 0.16)

    c_card = QColor(card_bg)
    c_ans = QColor(_blend(card_bg, bg, 0.38))
    orb_card_rgba = f"rgba({c_card.red()}, {c_card.green()}, {c_card.blue()}, 248)"
    answer_card_rgba = f"rgba({c_ans.red()}, {c_ans.green()}, {c_ans.blue()}, 250)"

    return ThemePalette(
        bg=bg,
        fg=fg,
        accent=accent,
        is_dark=is_dark,
        contrast="high" if high_c else "normal",
        font_family=font_fam,
        font_size=font_sz,
        sidebar_bg=sidebar_bg,
        card_bg=card_bg,
        control_bg=control_bg,
        control_hover=control_hover,
        row_divider=row_div,
        border=border,
        border_strong=border_strong,
        text_secondary=text_sec,
        text_muted=text_mut,
        accent_fg=accent_fg,
        accent_hover=accent_hover,
        pill_selected_bg=pill_sel,
        orb_card_rgba=orb_card_rgba,
        answer_card_rgba=answer_card_rgba,
    )


_STRINGS: Dict[str, Dict[str, str]] = {
    "zh": {
        "win_title": "Skydive 客户端控制中心",
        "nav_general": "通用与外观",
        "nav_voice": "语音与音色",
        "nav_api": "API 与模型",
        "nav_usage": "Token 消耗",
        "nav_logs": "日志管理",
        "sec_appearance": "外观",
        "sec_custom_colors": "自定义主题颜色",
        "lbl_ui_lang": "界面语言",
        "sub_ui_lang": "应用界面的显示语言",
        "lbl_mode": "外观基调",
        "sub_mode": "快速切换浅色 / 深色基础色，下方仍可自由微调每个颜色",
        "lbl_contrast": "对比度",
        "sub_contrast": "调整描边与文字层次的清晰度",
        "lbl_font": "字体",
        "sub_font": "应用界面默认显示字体",
        "lbl_font_size": "字体大小",
        "sub_font_size": "设置页面与文本显示的基准字号",
        "lbl_color_bg": "背景",
        "sub_color_bg": "窗口画布与主背景颜色（点击色块拾色或直接输入 Hex）",
        "lbl_color_fg": "前景",
        "sub_color_fg": "主要文字、标题与极简矢量图标颜色",
        "lbl_color_accent": "强调色",
        "sub_color_accent": "主要按钮、选中态与交互高亮颜色（无预设模板，完全自定义）",
        "btn_reset_colors": "恢复默认单色",
        "lbl_onboarding": "新手引导教程",
        "sub_onboarding": "随时重播首次启动的 3 屏交互式动画教学",
        "btn_replay_onboarding": "重播引导",
        "btn_loading_preview": "合成中…",
        "btn_stop_preview": "停止试听",
        "lbl_log_shots": "步骤截图（点击缩略图放大预览）",
        "opt_sys_default": "系统默认设置",
        "opt_contrast_normal": "默认",
        "opt_contrast_high": "增强",
        "sec_voice_input": "语音识别与模式",
        "sec_voice_tts": "播报音色与语速",
        "lbl_voice_engine": "语音引擎",
        "sub_voice_engine": "本地 CPU SenseVoice 20ms 极速识别或 Gemini Live 原生实时语音",
        "lbl_voice_lang": "语音语言",
        "sub_voice_lang": "决定本地语音识别优先语言与多语种混合识别策略",
        "lbl_tts_voice": "播报音色",
        "sub_tts_voice": "AI 语音回复使用的神经人声音色，支持一键试听",
        "lbl_tts_rate": "播报语速",
        "sub_tts_rate": "调节 AI 开口播报的语速节奏",
        "lbl_tts_enable": "开启语音播报",
        "sub_tts_enable": "关闭后仅保留文字反馈，不播放语音",
        "lbl_live_model": "Live 模型",
        "sub_live_model": "仅在切换为 Gemini Live 全双工模式时生效",
        "btn_preview_voice": "试听音色",
        "sec_api_providers": "已配置服务商",
        "sec_api_detail": "接口与模型参数",
        "sec_api_guard": "执行策略与安全",
        "lbl_provider": "当前编辑服务商",
        "lbl_base_url": "API 地址",
        "lbl_model": "模型名称",
        "lbl_api_key": "API Key",
        "lbl_proxy": "代理地址",
        "lbl_low_think": "省钱极速模式",
        "sub_low_think": "按服务商关闭过度思考并启用中清图控本",
        "lbl_high_risk": "高危操作弹窗确认",
        "sub_high_risk": "涉及删除/支付/系统改动时弹窗征求人工放行",
        "lbl_sensitive": "敏感窗口拒传截屏",
        "sub_sensitive": "检测到密码框或登录窗口时阻断截屏上传",
        "btn_fetch_models": "拉取模型",
        "btn_test_conn": "测试视觉连接",
        "btn_save_apply": "保存并启用",
        "btn_set_active": "设为当前激活",
        "badge_active": "当前使用",
        "badge_ready": "已填 Key",
        "badge_empty": "未配置",
        "sec_usage_overview": "Token 消耗总览",
        "sec_usage_providers": "各服务商消耗明细",
        "kpi_total": "总消耗 Tokens",
        "kpi_input": "输入 Prompt",
        "kpi_output": "输出 Completion",
        "kpi_calls": "总调用次数",
        "rng_all": "全部",
        "rng_1d": "今日",
        "rng_7d": "近 7 天",
        "rng_30d": "近 30 天",
        "btn_refresh": "刷新",
        "btn_export_csv": "导出 CSV",
        "btn_clear_usage": "清空统计",
        "sec_logs_title": "运行日志与任务回放",
        "log_filter_all": "全部",
        "log_filter_task": "任务日志",
        "log_filter_voice": "语音日志",
        "log_filter_err": "启动错误",
        "log_search_ph": "搜索任务目标、模型或语音内容…",
        "btn_open_dir": "打开目录",
        "btn_open_report": "可视化报告",
        "btn_export_log": "导出",
        "btn_delete_log": "删除",
        "btn_clean_old": "清理 7 天前",
        "view_readable": "流程图",
        "view_raw": "原始日志",
        "orb_input_ph": "给助手发消息，回车发送…",
        "orb_input_acting_ph": "随时插话纠偏…回车直接调整（输“停”中止）",
        "orb_acting": "正在操控电脑",
        "orb_pause": "暂停",
        "orb_resume": "继续",
        "orb_stop": "急停",
        "orb_tip_send": "发送指令 (Enter)",
        "orb_tip_settings": "打开 Skydive 控制中心",
        "orb_tip_close": "关闭桌面助手",
        "orb_tip_spk_on": "声音：AI 播报已开启（点击静音）",
        "orb_tip_spk_off": "声音：已静音（点击开启播报）",
        "orb_tip_mic_on": "麦克风：监听中（点击关闭）",
        "orb_tip_mic_off": "麦克风：已关闭（点击开启）",
        "orb_tip_resume": "继续执行刚才中止的任务",
        "menu_select_region": "框选屏幕区域",
        "menu_clear_region": "清除框选区域",
        "pill_region_ready": "已框选区域，说话或打字说明需求",
        "menu_collapse": "收回对话窗",
        "menu_expand": "展开对话窗",
        "menu_settings": "打开控制中心",
        "menu_report": "打开最近一次诊断报告",
        "menu_recenter": "唤回墨雾球到屏幕居中",
        "menu_stop": "紧急停止当前任务",
        "menu_quit": "彻底退出",
    },
    "en": {
        "win_title": "Skydive Desktop Control Center",
        "nav_general": "General & Theme",
        "nav_voice": "Voice & Audio",
        "nav_api": "API & Models",
        "nav_usage": "Token Usage",
        "nav_logs": "Logs Manager",
        "sec_appearance": "Appearance",
        "sec_custom_colors": "Custom Theme Colors",
        "lbl_ui_lang": "Interface Language",
        "sub_ui_lang": "Display language for the desktop client UI",
        "lbl_mode": "Base Tone",
        "sub_mode": "Quickly switch light/dark base; customize any color freely below",
        "lbl_contrast": "Contrast",
        "sub_contrast": "Adjust border and text contrast level",
        "lbl_font": "Font Family",
        "sub_font": "Default UI font family",
        "lbl_font_size": "Font Size",
        "sub_font_size": "Base font size for settings and content",
        "lbl_color_bg": "Background",
        "sub_color_bg": "Main surface background color (click swatch or type hex)",
        "lbl_color_fg": "Foreground",
        "sub_color_fg": "Primary text, headings, and minimalist vector icons",
        "lbl_color_accent": "Accent",
        "sub_color_accent": "Primary actions, active states, and highlights (no presets)",
        "btn_reset_colors": "Reset Monochrome",
        "lbl_onboarding": "Onboarding Tour",
        "sub_onboarding": "Replay the interactive 3-screen first-run tutorial anytime",
        "btn_replay_onboarding": "Replay Tour",
        "btn_loading_preview": "Synthesizing...",
        "btn_stop_preview": "Stop Preview",
        "lbl_log_shots": "Step Screenshots (click any thumbnail to zoom)",
        "opt_sys_default": "System Default",
        "opt_contrast_normal": "Default",
        "opt_contrast_high": "High",
        "sec_voice_input": "Voice Recognition & Mode",
        "sec_voice_tts": "Voice & Speaking Rate",
        "lbl_voice_engine": "Voice Engine",
        "sub_voice_engine": "Local CPU SenseVoice (20ms) or Gemini Live duplex audio",
        "lbl_voice_lang": "Voice Language",
        "sub_voice_lang": "Primary language for local speech recognition",
        "lbl_tts_voice": "Voice Timbre",
        "sub_tts_voice": "Neural voice used for spoken replies, with instant preview",
        "lbl_tts_rate": "Speaking Rate",
        "sub_tts_rate": "Adjust AI voice playback speed",
        "lbl_tts_enable": "Voice Replies",
        "sub_tts_enable": "Disable to stay text-only without audio output",
        "lbl_live_model": "Live Model",
        "sub_live_model": "Used only when Gemini Live duplex mode is active",
        "btn_preview_voice": "Preview",
        "sec_api_providers": "Providers",
        "sec_api_detail": "Endpoint & Model Configuration",
        "sec_api_guard": "Execution & Safety",
        "lbl_provider": "Provider",
        "lbl_base_url": "Base URL",
        "lbl_model": "Model",
        "lbl_api_key": "API Key",
        "lbl_proxy": "Proxy URL",
        "lbl_low_think": "Low-Thinking Fast Mode",
        "sub_low_think": "Minimize hidden reasoning tokens and keep capture lean",
        "lbl_high_risk": "Confirm High-Risk Actions",
        "sub_high_risk": "Prompt before destructive, payment, or system changes",
        "lbl_sensitive": "Block Sensitive Captures",
        "sub_sensitive": "Prevent screenshots when password/login windows appear",
        "btn_fetch_models": "Fetch Models",
        "btn_test_conn": "Test Vision",
        "btn_save_apply": "Save & Apply",
        "btn_set_active": "Set Active",
        "badge_active": "Active",
        "badge_ready": "Configured",
        "badge_empty": "Not Set",
        "sec_usage_overview": "Token Usage Overview",
        "sec_usage_providers": "Usage by Provider",
        "kpi_total": "Total Tokens",
        "kpi_input": "Input Prompt",
        "kpi_output": "Output Completion",
        "kpi_calls": "API Requests",
        "rng_all": "All Time",
        "rng_1d": "Today",
        "rng_7d": "7 Days",
        "rng_30d": "30 Days",
        "btn_refresh": "Refresh",
        "btn_export_csv": "Export CSV",
        "btn_clear_usage": "Reset Stats",
        "sec_logs_title": "Logs & Session Replay",
        "log_filter_all": "All",
        "log_filter_task": "Tasks",
        "log_filter_voice": "Voice",
        "log_filter_err": "Errors",
        "log_search_ph": "Search goals, models, or voice transcripts...",
        "btn_open_dir": "Open Folder",
        "btn_open_report": "HTML Report",
        "btn_export_log": "Export",
        "btn_delete_log": "Delete",
        "btn_clean_old": "Clean >7d",
        "view_readable": "Flowchart",
        "view_raw": "Raw JSON",
        "orb_input_ph": "Message assistant, Enter to send...",
        "orb_input_acting_ph": "Steer anytime... Enter to adjust (type 'stop')",
        "orb_acting": "Operating desktop",
        "orb_pause": "Pause",
        "orb_resume": "Resume",
        "orb_stop": "Stop",
        "orb_tip_send": "Send (Enter)",
        "orb_tip_settings": "Open Skydive Control Center",
        "orb_tip_close": "Close Assistant",
        "orb_tip_spk_on": "Voice output on (click to mute)",
        "orb_tip_spk_off": "Voice muted (click to enable)",
        "orb_tip_mic_on": "Mic listening (click to mute)",
        "orb_tip_mic_off": "Mic off (click to listen)",
        "orb_tip_resume": "Resume stopped task",
        "menu_select_region": "Select Screen Region",
        "menu_clear_region": "Clear Selected Region",
        "pill_region_ready": "Area selected — speak or type",
        "menu_collapse": "Collapse Panel",
        "menu_expand": "Expand Panel",
        "menu_settings": "Open Control Center",
        "menu_report": "Open Latest Report",
        "menu_recenter": "Recenter Orb",
        "menu_stop": "Emergency Stop",
        "menu_quit": "Quit",
    },
}


def tr(key: str, lang: str = "zh") -> str:
    bucket = _STRINGS.get(lang if lang in _STRINGS else "zh", _STRINGS["zh"])
    return bucket.get(key, _STRINGS["zh"].get(key, key))
