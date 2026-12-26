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
import threading
import time
from typing import Optional, Tuple

import numpy as np


_SPECIAL_TAG_RE = re.compile(r"<\|[^|>]+\|>")
_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_PUNCT_TRIM_RE = re.compile(r"^[，。、！？,.!?\s]+|[，。、！？,.!?\s]+$")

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

# 纯否定词（运行中听见这些但没说新目标 -> 立刻叫停防反着干！）
_PURE_NEGATION_KWS = (
    "不是这个",
    "不是那个",
    "我说错了",
    "说错了",
    "搞错了",
    "弄错了",
    "点错了",
    "错了",
    "不对",
)

# 明确“不是A，是B” / “是B，不是A” / “改成B” 口头换目标提取正则
_REPLACE_PATTERNS = (
    re.compile(r"(?:改成|改为|换成|换为|改查|改搜|改打开|重新打开|重新搜|重新查|帮我改成|帮我换成)(.+)$"),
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
    "帮我点",
    "帮我开",
    "帮我关",
    "帮我搜",
    "帮我查",
    "帮我找",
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
    """清洗 SenseVoice 输出：去掉情感/语言标签、合并汉字间多余空格、保留英文词与扩展名。"""
    if not raw:
        return ""
    s = _SPECIAL_TAG_RE.sub("", raw).strip()
    s = _CJK_SPACE_RE.sub("", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return s


def normalize_window_command(text: str) -> str:
    """把中文口语里容易歧义的“放大页面 / 将这个页面全屏”明确归一化为窗口最大化（防误调网页缩放或 F11）。"""
    s = (text or "").strip()
    low = s.lower()
    if any(k in low for k in _EXPLICIT_ZOOM_OR_VIDEO_KWS):
        return s
    if s in ("全屏", "放大", "放大一下", "把界面放大") or any(p in s for p in _WINDOW_MAX_PHRASES):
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

    # 3. 任务运行中：优先提取“不是A是B / 改成B / 撤销 / 否定叫停”
    if task_running:
        # 3a. 明确换目标（如“是长沙的天气，不是上海的” / “改成打开B站”）
        for pat in _REPLACE_PATTERNS:
            m = pat.search(core)
            if m:
                new_part = _PUNCT_TRIM_RE.sub("", m.group(1).strip())
                if len(new_part) >= 2:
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

        # 3b. 用户明确否定了当前目标但未给出清晰替代词（如“不是上海的，我说错了”）-> 立刻叫停防反着干！
        if any(k in core for k in _PURE_NEGATION_KWS) or ("不是" in core and len(core) <= 14):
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
    if len(core) >= 2 and (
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


class SenseVoiceLocalASR:
    """线程安全的本地 CPU SenseVoice-Small (int8) 语音识别器（20~50ms/句，支持后台预加载）。"""

    def __init__(
        self,
        project_root: Optional[str] = None,
        *,
        model_dir: Optional[str] = None,
        num_threads: Optional[int] = None,
    ) -> None:
        self.project_root = project_root or str(Path(__file__).resolve().parents[2])
        self._explicit_dir = Path(model_dir) if model_dir else None
        cpu_cnt = os.cpu_count() or 4
        # 4~6 线程在 Intel 混合架构 CPU 上延迟最低、且绝不抢占 UI/UIA 线程
        self.num_threads = num_threads or max(2, min(6, cpu_cnt // 3 or 4))

        self._recognizer = None
        self._load_lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._load_error: str = ""
        self._loaded_model_path: str = ""
        self._load_ms: float = 0.0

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
                    language="auto",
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
