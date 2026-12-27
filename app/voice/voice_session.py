"""v3.0 双引擎实时语音对话控制器（高准本地 VAD + Gemini 原生音频理解 / Gemini Live 全双工可选）。

核心防冲突设计（保证与键盘输入、长链路、短链路零卡死/零互殴）：
1. 两种模式随时可在 ⚙ 设置中切换：
   - `vad_gemini`（默认推荐）：本地自适应噪声门限 VAD（带 300ms 预录防吞首字）+ Gemini 原生 WAV 音频理解
     + 4 路意图路由（chat / run_task / steer / stop）+ 微软晓晓自然女声。不说话 = 0 Token，中英混说准确率极高。
   - `gemini_live`：Gemini Multimodal Live WebSocket（`BidiGenerateContent`）原生全双工语音 + Function Calling，
     支持 SOCKS5 代理隧道 + 45 秒静音自动休眠控预算。
2. 键盘输入优先门控：当用户正在展开的打字框中输入文字时，VAD 暂停提交语音意图，绝不与键盘重复触发。
3. 回声自保护：AI 播报语音期间（含 260ms 尾音）自动抑制麦克风自录回声。
4. 纯对话与桌面操作解耦：纯问答（`chat`）只走语音/字幕回复，绝不抢占 `AgentOrchestrator` 键鼠，
   即使后台正在跑 20 步长链路任务，你也可以边看边聊天或随时插话纠偏/喊停。
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import datetime
import http.client
import io
import json
import os
from pathlib import Path
import re
import ssl
import sys
import threading
import time
import urllib.parse
import wave
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from app.agent.model_client import (
    ModelConfig,
    MultimodalModelClient,
    _Socks5HTTPSConnection,
    _extract_best_json_dict,
    _open_socks5_socket,
    is_socket_alive,
    strip_model_display,
)
from app.voice.sensevoice_asr import (
    SenseVoiceLocalASR,
    classify_local_fast_intent,
    correct_asr_with_context,
    has_barge_in_cue,
    is_hard_stop_utterance,
)
from app.voice.tts_engine import NaturalTTSEngine


VOICE_ENGINE_PRESETS = {
    "vad_gemini": "本地 CPU SenseVoice-Small (20ms) + 随时插话 + 晓晓语音（最快省钱 · 推荐）",
    "gemini_live": "Gemini Live 全双工原生实时语音（WebSocket · 极速流式对话）",
}

VOICE_ENGINE_PRESETS_EN = {
    "vad_gemini": "Local CPU SenseVoice-Small (20ms) + Barge-In + Neural TTS (Fastest · Recommended)",
    "gemini_live": "Gemini Live Full-Duplex Native Audio (WebSocket Streaming)",
}


VOICE_ROUTER_PROMPT = """你是 Windows 桌面语音总指挥。只转写本次音频里清晰的人声！
规则：
1. 若音频仅为杂音/键盘/点击/呼吸/空白，或属于电脑外放的视频台词、AI 播报回声、非对助手发出的自言自语（如“接下来看一下”），必须返回 intent:"ignore", transcript:""，严禁编造或复述旧指令！
2. chat（三层信息严格分层——极其重要！）：
   - 球下小框只放极简状态；你嘴里说的 `reply` 要**比小框多、比大框少**（自然精炼中文口语，约 15~42 字，概括核心结论，绝不照念长文/列点/代码）；
   - 大文字框 `answer_text` 放**完整清晰的文字反馈**（不必与口语 `reply` 逐字相同！可更详尽、有条理或含具体数据）；
   - `show_answer_card`：只有极简单的一句寒暄/确认（如“你好”“好的”）才设 `false`；**但凡回答稍微长一点、需要解释、科普、查资料、对比、列步骤或给建议，一律设 `show_answer_card:true` 并认真写好 `answer_text`！**
3. run_task：桌面空闲时整理用户要做的清晰指令放 task_text，reply 给 1 句简短回应。
   - 重要中文语义对齐：用户说“放大页面 / 把页面放大 / 窗口放大 / 将这个页面全屏 / 全屏”（非视频播放场景）时，意指**最大化当前窗口（不要用 F11 无边框全屏，也不要改网页字体缩放）**，请明确整理为“最大化当前窗口”；仅当用户明确说“放大字体/网页缩放/放大显示比例”时才整理为缩放。
4. steer：任务运行中用户明确对助手开口插话时，把新要求放 task_text，并同时标出 steer_type：
   - REFINE（原目标上的局部微调/补充，如“别点全屏”“顺便查分辨率”）
   - UNDO（关掉刚才点错的窗口/文件夹/退回重来）
   - REPLACE_GOAL（明确放弃旧目标改做全新任务，如“是长沙的天气不是上海的”“改成打开B站”，此时 task_text 只写干净新目标！）
   - **否定纠错铁律**：只要听到用户说“不是XX / 我说错了 / 搞错了 / 别查XX”，绝对禁止把旧目标 XX 再填回 task_text！若听清了新目标 Y 必须用 REPLACE_GOAL 并填 Y；若没听清 Y 是什么但确定用户否定了当前目标，必须返回 intent:"stop" 立刻叫停并简短反问用户要改成什么！
5. stop：清晰听到“停/别动/取消/算了/stop/我说错了（未说清替代目标）”。
6. **上下文智能纠错（核心）**：用户输入来自实时语音转写，常有中文同音别字（如把“结业报告”听成“检页/结页/结约/结验报告”、把“另存为”听成“另存回去”、把“工作周报”听成“工作州报”、把“第一页的标题”听成“第一的标题”）。请结合【当前窗口】【当前目标】【近期记忆】先主动猜出并修正为最符合语境的准确中文词，再填入 task_text！
7. 常见热词纠音：TXT、HTML、DOCX、PDF、PPT、Excel、Word、QQ、微信、Chrome、Edge、Bilibili、记事本、另存为、桌面、工作周报、结业报告、长沙、上海、北京、广州、深圳、杭州、南京、成都、武汉。
严格只输出 1 个 JSON：
{"transcript":"纠错后原话","intent":"chat|run_task|steer|stop|ignore","steer_type":"REFINE|UNDO|REPLACE_GOAL","reply":"1句简短口语","task_text":"清晰执行指令","show_answer_card":false,"answer_text":"独立问答完整文字"}"""


_NORM_ECHO_RE = re.compile(r"[^\w\u4e00-\u9fff]+")
_NEGATION_REJECT_KWS = ("不是", "说错了", "我说错", "搞错了", "弄错了", "不对", "不要查", "不要搜", "别查", "别搜", "别打开")


def _summarize_spoken_reply(text: str, max_chars: int = 44) -> str:
    """将偏长的回答压缩为自然口语播报稿（比球下小框丰富、比大框详细文字精炼，按自然标点收口不硬截半个词）。"""
    s = re.sub(r"\s+", " ", (text or "").replace("\n", " ")).strip()
    if len(s) <= max_chars:
        return s
    head = s[:max_chars]
    for sep in ("。", "！", "？", "；", "，", ".", "!", "?"):
        pos = head.rfind(sep)
        if pos >= 14:
            return head[: pos + 1]
    return head.rstrip("，,、 ") + "。"


def is_rejected_old_goal_loop(
    transcript: str,
    task_text: str,
    current_goal: str,
    *,
    task_running: bool,
    intent: str,
) -> bool:
    """代码级防听错反着干安全网：
    运行中用户明确说“不是XX/我说错了”，但音频模型没听清替代词却仍把旧目标填回 task_text 时，
    立刻拦截并升级为 stop，绝不放任旧错误任务继续跑完！
    """
    if not task_running or intent not in ("steer", "run_task"):
        return False
    tr = (transcript or "").strip()
    if not any(k in tr for k in _NEGATION_REJECT_KWS):
        return False
    cur_norm = _norm_echo_text(current_goal)
    new_norm = _norm_echo_text(task_text)
    if len(cur_norm) < 3 or len(new_norm) < 3:
        return False
    if cur_norm == new_norm or cur_norm in new_norm or new_norm in cur_norm:
        return True
    cur_bi = {cur_norm[i : i + 2] for i in range(len(cur_norm) - 1)}
    new_bi = {new_norm[i : i + 2] for i in range(len(new_norm) - 1)}
    if cur_bi and new_bi and (len(cur_bi & new_bi) / float(max(len(cur_bi), len(new_bi)))) >= 0.70:
        return True
    return False


def _norm_echo_text(text: str) -> str:
    return _NORM_ECHO_RE.sub("", (text or "").strip().lower())


def is_tts_self_echo(
    transcript: str,
    task_text: str,
    last_tts_text: str,
    since_tts_ms: float,
    *,
    intent: str = "",
    window_ms: float = 3500.0,
) -> bool:
    """判定刚刚识别出的语音是否为 AI 自身 TTS 播报后的扬声器尾音回声（绝不误拦 stop 急停与含新信息的真人指令）。

    关键修正（v3.6.2）：
    1. 仅比对原始转写 `transcript`（绝不比对 LLM 扩写后的 `task_text`，避免扩写词撞上旧 TTS 误杀真人新指令！）；
    2. 新字抢救：若用户原话里有 >=3 个未出现在 TTS 里的全新字符且新字占比 >=35%（如“一页的标题更改一个字体”含“更/个/字/体”），
       判定为真实真人新指令，绝不误判为回声！
    """
    if intent == "stop":
        return False
    if since_tts_ms < 0.0 or since_tts_ms > window_ms:
        return False
    tts_norm = _norm_echo_text(last_tts_text)
    if len(tts_norm) < 4:
        return False
    cand = _norm_echo_text(transcript)
    if len(cand) < 3:
        return False
    if cand in tts_norm:
        return True
    novel_chars = [ch for ch in cand if ch not in tts_norm]
    if len(novel_chars) >= 3 and (len(novel_chars) / float(len(cand))) >= 0.35:
        return False
    cand_bi = {cand[i : i + 2] for i in range(len(cand) - 1)}
    tts_bi = {tts_norm[i : i + 2] for i in range(len(tts_norm) - 1)}
    if cand_bi and (len(cand_bi & tts_bi) / float(len(cand_bi))) >= 0.50:
        return True
    char_overlap = sum(1 for ch in cand if ch in tts_norm) / float(len(cand))
    if len(cand) >= 4 and char_overlap >= 0.72:
        return True
    return False


def _pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, downsample_to_8k: bool = False) -> bytes:
    """保留原生 16kHz 16-bit mono WAV（完整保住 4~8kHz 清辅音，彻底杜绝 TXT 被听成 TS）。"""
    out_rate = sample_rate
    out_pcm = pcm_bytes
    if downsample_to_8k and sample_rate == 16000 and len(pcm_bytes) >= 4:
        try:
            import numpy as np  # type: ignore

            arr = np.frombuffer(pcm_bytes, dtype=np.int16)
            n2 = (arr.size // 2) * 2
            if n2 >= 2:
                arr8 = ((arr[:n2:2].astype(np.int32) + arr[1:n2:2].astype(np.int32)) // 2).astype(np.int16)
                out_pcm = arr8.tobytes()
                out_rate = 8000
        except Exception:
            pass
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(out_rate)
        wf.writeframes(out_pcm)
    return buf.getvalue()


class VoiceSessionManager:
    """统一语音对话管理器：管理麦克风监听、VAD / Gemini Live 双引擎、TTS 与主线程回调。"""

    SAMPLE_RATE = 16000
    FRAME_MS = 30
    FRAME_SAMPLES = 480  # 30ms @ 16kHz

    def __init__(
        self,
        model_config: ModelConfig,
        *,
        on_state: Optional[Callable[[str, str], None]] = None,
        on_level: Optional[Callable[[float], None]] = None,
        on_intent: Optional[Callable[[str, str, str, str, bool, str], None]] = None,
        on_mic_changed: Optional[Callable[[bool], None]] = None,
        on_prewarm_visual: Optional[Callable[[], None]] = None,
        on_speech_start: Optional[Callable[[], None]] = None,
        is_keyboard_typing: Optional[Callable[[], bool]] = None,
        is_waiting_for_answer: Optional[Callable[[], bool]] = None,
        has_focus_region: Optional[Callable[[], bool]] = None,
        get_task_context: Optional[Callable[[], Tuple[bool, bool, str, str]]] = None,
        get_screen_context: Optional[Callable[[], Tuple[str, str, str]]] = None,
        voice_log_path: Optional[str] = None,
        local_asr: Optional[SenseVoiceLocalASR] = None,
    ) -> None:
        self.model_config = model_config
        self.on_state = on_state
        self.on_level = on_level
        self.on_intent = on_intent
        self.on_mic_changed = on_mic_changed
        self.on_prewarm_visual = on_prewarm_visual
        self.on_speech_start = on_speech_start
        self.is_keyboard_typing = is_keyboard_typing
        self.is_waiting_for_answer = is_waiting_for_answer
        self.has_focus_region = has_focus_region
        self.get_task_context = get_task_context
        self.get_screen_context = get_screen_context
        repo_root = (
            str(Path(sys.executable).resolve().parent)
            if getattr(sys, "frozen", False)
            else str(Path(__file__).resolve().parents[2])
        )
        default_log = str(Path(repo_root) / "trace" / "voice.jsonl")
        self._voice_log_path = voice_log_path or default_log
        self._voice_log_lock = threading.Lock()
        self._local_asr = (
            local_asr
            if local_asr is not None
            else SenseVoiceLocalASR(project_root=repo_root, language=model_config.voice_language)
        )

        self.tts = NaturalTTSEngine(
            voice=model_config.voice_tts_voice,
            rate=model_config.voice_tts_rate,
            proxy_url=model_config.proxy_url,
            on_level=self._on_tts_level,
            on_speaking_changed=self._on_tts_speaking_changed,
        )
        self.tts.set_muted(not bool(model_config.voice_speaker_enabled))

        self._mic_active: bool = False
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # 仅保存纯 chat 问答历史（绝不塞入 steer/run_task，彻底根除杂音复读旧纠偏的大坑！）
        self._chat_history: Deque[Tuple[str, str]] = deque(maxlen=6)
        self._last_dispatched_sig: Tuple[str, float] = ("", 0.0)
        self._recent_steers: Deque[Tuple[str, float]] = deque(maxlen=8)
        self.last_steer_type: str = ""
        self._ssl_ctx = ssl.create_default_context()
        # 持久 Keep-Alive 音频连接（避免每说一句都重做 600ms 的 SOCKS5+TLS 握手！）
        self._audio_conn: Optional[http.client.HTTPSConnection] = None
        self._audio_conn_key: Optional[Tuple[str, int, str]] = None
        self._audio_conn_last_used: float = 0.0
        self._audio_conn_lock = threading.Lock()
        self._fast_audio_model_ok: bool = True
        self._text_router_client: Optional[MultimodalModelClient] = None
        self._text_router_client_key: Tuple[str, str, str, str] = ("", "", "", "")

    @property
    def is_mic_active(self) -> bool:
        return self._mic_active

    @property
    def is_speaker_enabled(self) -> bool:
        return not self.tts.is_muted

    def update_model_config(self, config: ModelConfig) -> None:
        was_active = self._mic_active
        engine_changed = (
            config.voice_engine != self.model_config.voice_engine
            or config.proxy_url != self.model_config.proxy_url
        )
        self.model_config = config
        self._text_router_client = None
        self._text_router_client_key = ("", "", "", "")
        self._close_audio_conn()
        self._local_asr.set_language(config.voice_language)
        self.tts.update_config(
            voice=config.voice_tts_voice,
            rate=config.voice_tts_rate,
            proxy_url=config.proxy_url,
        )
        self.tts.set_muted(not bool(config.voice_speaker_enabled))
        if was_active and engine_changed:
            self.stop_mic()
            self.start_mic()

    def preview_tts_voice(
        self,
        voice: str,
        rate: str = "+6%",
        on_status: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.tts.preview_voice_async(voice=voice, rate=rate, on_status=on_status)

    def stop_preview_tts(self) -> None:
        self.tts.stop_preview()

    def set_speaker_enabled(self, enabled: bool) -> None:
        self.tts.set_muted(not bool(enabled))

    def speak(self, text: str) -> None:
        if not self.tts.is_muted:
            self.tts.speak_async(text)

    def stop_speaking(self) -> None:
        self.tts.stop()

    def toggle_mic(self) -> bool:
        if self._mic_active:
            self.stop_mic()
        else:
            self.start_mic()
        return self._mic_active

    def start_mic(self) -> bool:
        if self._mic_active:
            return True
        engine = (self.model_config.voice_engine or "vad_gemini").strip().lower()
        api_key, _ = self._resolve_gemini_credentials()
        if not api_key and (engine == "gemini_live" or not self._local_asr.is_available):
            self._emit_state("idle", "⚠️ 语音对话需要 Gemini API Key 或本地 SenseVoice 模型，请点右下角 ⚙ 配置")
            return False

        self._stop_evt.clear()
        self._mic_active = True
        if self.on_mic_changed:
            self.on_mic_changed(True)

        engine = (self.model_config.voice_engine or "vad_gemini").strip().lower()
        if engine != "gemini_live":
            # 开麦瞬间同时后台预加载本地 CPU SenseVoice-Small int8 + 预热音频/视觉 SOCKS5 长连接
            self._local_asr.preload_async()
            threading.Thread(target=self._prewarm_audio_conn, daemon=True, name="voice_prewarm").start()
        if self.on_prewarm_visual is not None:
            threading.Thread(target=self._safe_prewarm_visual, daemon=True, name="visual_prewarm").start()
        target = self._run_gemini_live_thread if engine == "gemini_live" else self._run_vad_gemini_loop
        self._thread = threading.Thread(target=target, daemon=True, name=f"voice_{engine}")
        self._thread.start()
        return True

    def stop_mic(self) -> None:
        self._stop_evt.set()
        was = self._mic_active
        self._mic_active = False
        self.tts.stop()
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.2)
        self._thread = None
        if self.on_level:
            try:
                self.on_level(0.0)
            except Exception:
                pass
        if was and self.on_mic_changed:
            self.on_mic_changed(False)

    def shutdown(self) -> None:
        self.stop_mic()
        self._close_audio_conn()

    def _close_audio_conn(self) -> None:
        with self._audio_conn_lock:
            if self._audio_conn is not None:
                try:
                    self._audio_conn.close()
                except Exception:
                    pass
                self._audio_conn = None
                self._audio_conn_key = None
                self._audio_conn_last_used = 0.0

    def _get_audio_conn(
        self,
        host: str,
        port: int,
        proxy_url: str,
        *,
        timeout: float = 6.5,
    ) -> http.client.HTTPSConnection:
        key = (host, port, proxy_url)
        idle_s = time.monotonic() - self._audio_conn_last_used if self._audio_conn_last_used > 0 else 999.0
        # 复用前经 is_socket_alive 零耗时检测半开连接；代理下缩短复用窗至 5.0s 防 Netch 静默断链
        max_idle = 5.0 if proxy_url else 20.0
        if (
            self._audio_conn is not None
            and self._audio_conn_key == key
            and idle_s <= max_idle
            and is_socket_alive(self._audio_conn.sock)
        ):
            try:
                if self._audio_conn.sock is not None:
                    self._audio_conn.sock.settimeout(timeout)
            except Exception:
                pass
            return self._audio_conn
        if self._audio_conn is not None:
            try:
                self._audio_conn.close()
            except Exception:
                pass
            self._audio_conn = None
        if proxy_url.lower().startswith(("socks5://", "socks5h://")):
            pp = urllib.parse.urlparse(proxy_url)
            conn: http.client.HTTPSConnection = _Socks5HTTPSConnection(
                host, port, pp.hostname or "127.0.0.1", pp.port or 1080, timeout, self._ssl_ctx
            )
        else:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        conn.connect()
        self._audio_conn = conn
        self._audio_conn_key = key
        self._audio_conn_last_used = time.monotonic()
        return conn

    def _prewarm_audio_conn(self) -> None:
        try:
            api_key, proxy_url = self._resolve_gemini_credentials()
            if not api_key:
                return
            with self._audio_conn_lock:
                self._get_audio_conn("generativelanguage.googleapis.com", 443, proxy_url)
        except Exception:
            pass

    def _safe_prewarm_visual(self) -> None:
        try:
            if self.on_prewarm_visual is not None:
                self.on_prewarm_visual()
        except Exception:
            pass

    def _safe_trigger_speech_start(self) -> None:
        """VAD 检测到用户开始说话瞬间触发后台预抓屏（不阻塞麦克风循环）。"""
        if self.on_speech_start is None:
            return
        try:
            self.on_speech_start()
        except Exception:
            pass

    def preload_local_asr(self) -> None:
        """供客户端启动时后台静默预热 SenseVoice-Small int8，首次开麦 0 等待。"""
        self._local_asr.preload_async()

    @property
    def has_local_asr(self) -> bool:
        return self._local_asr.is_available

    # ── 内部辅助 ───────────────────────────────────────────────────────────

    def _log_voice_event(self, payload: Dict[str, Any]) -> None:
        """持久化落盘每条语音切段、耗时、路由与拦截原因到 trace/voice.jsonl，便于事后全量复盘。"""
        rec = {
            "timestamp": round(time.time(), 3),
            "iso_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        }
        rec.update(payload)
        try:
            os.makedirs(os.path.dirname(self._voice_log_path), exist_ok=True)
            line = json.dumps(rec, ensure_ascii=False)
            with self._voice_log_lock:
                with open(self._voice_log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass

    def _emit_state(self, state: str, msg: str) -> None:
        if self.on_state:
            try:
                self.on_state(state, msg)
            except Exception:
                pass

    def _emit_level(self, val: float) -> None:
        if self.on_level:
            try:
                self.on_level(max(0.0, min(1.0, float(val))))
            except Exception:
                pass

    def _on_tts_level(self, val: float) -> None:
        self._emit_level(val)

    def _on_tts_speaking_changed(self, speaking: bool) -> None:
        if speaking:
            self._emit_state("speaking", "")
        elif self._mic_active:
            self._emit_state("listening", "")

    def _resolve_gemini_credentials(self) -> Tuple[str, str]:
        """优先取当前 Gemini 配置，即使主视觉切换到其他厂家也自动复用已保存的 Gemini Key 与代理。"""
        cfg = self.model_config
        if cfg.provider == "gemini" and cfg.api_key.strip():
            return cfg.api_key.strip(), cfg.proxy_url.strip()
        prof = (cfg.provider_profiles or {}).get("gemini") or {}
        key = str(prof.get("api_key", "")).strip()
        proxy = str(prof.get("proxy_url", "") or cfg.proxy_url).strip()
        return key, proxy

    def _resolve_audio_model(self) -> str:
        """开源适配：优先复用当前 Gemini 配置模型（若本身已是轻量 flash 模型则直接用，否则仅在未失败过时尝试 flash-lite 并在 404 时永久回退主模型）。"""
        cfg = self.model_config
        cfg_model = strip_model_display(cfg.model) if cfg.provider == "gemini" else ""
        if not cfg_model:
            prof = (cfg.provider_profiles or {}).get("gemini") or {}
            cfg_model = strip_model_display(str(prof.get("model", "")))
        if cfg_model and "lite" in cfg_model.lower():
            return cfg_model
        if self._fast_audio_model_ok and cfg_model and "gemini-3" in cfg_model.lower():
            return "gemini-3.5-flash-lite"
        return cfg_model or "gemini-2.5-flash"

    # ── 引擎 1：本地自适应高准 VAD + Gemini 原生音频理解 + 晓晓自然语音 ────

    def _run_vad_gemini_loop(self) -> None:
        try:
            import numpy as np  # type: ignore
            import sounddevice as sd  # type: ignore
        except Exception as e:
            self._emit_state("idle", f"❌ 缺少音频组件（{e}），请重新安装 sounddevice/numpy")
            self._finish_mic_exit()
            return

        audio_q: Deque[Tuple[float, bytes]] = deque(maxlen=400)
        q_lock = threading.Lock()

        def _audio_cb(indata, frames, time_info, status):
            if self._stop_evt.is_set():
                return
            raw = bytes(indata)
            ts_now = time.monotonic()
            with q_lock:
                audio_q.append((ts_now, raw))

        def _flush_stale_audio(min_ts: float) -> None:
            with q_lock:
                while audio_q and audio_q[0][0] <= min_ts:
                    audio_q.popleft()

        try:
            stream = sd.RawInputStream(
                samplerate=self.SAMPLE_RATE,
                blocksize=self.FRAME_SAMPLES,
                channels=1,
                dtype="int16",
                callback=_audio_cb,
            )
            stream.start()
        except Exception as e:
            self._emit_state("idle", f"❌ 无法打开麦克风：{e}")
            self._finish_mic_exit()
            return

        self._emit_state("listening", "")
        pre_roll: Deque[bytes] = deque(maxlen=10)  # ~300ms 预录防吞首字
        barge_buf: Deque[bytes] = deque(maxlen=38)  # ~1.14s 播报中抢话监测缓冲
        barge_frames_since_chk = 0
        barge_rms_max = 0.0
        speech_buf: List[bytes] = []
        in_speech = False
        speech_frames = 0
        silence_frames = 0
        mid_stop_frames = 0
        live_preview_frames = 0
        last_preview_text = ""
        peak_rms = 0.0
        ambient_rms = 0.008
        start_streak = 0
        last_level_emit = 0.0
        was_suppressed = False

        try:
            while not self._stop_evt.is_set():
                item: Optional[Tuple[float, bytes]] = None
                with q_lock:
                    if audio_q:
                        item = audio_q.popleft()
                if item is None:
                    time.sleep(0.012)
                    continue
                chunk_ts, chunk = item

                arr = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
                rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0

                keyboard_busy = bool(self.is_keyboard_typing and self.is_keyboard_typing())
                tts_playing = self.tts.is_actively_playing
                tts_guard_until = (
                    self.tts.last_spoke_ended_at + self.tts._echo_tail_sec
                    if self.tts.last_spoke_ended_at > 0.0
                    else 0.0
                )
                in_tts_tail = (not tts_playing) and (
                    self.tts.is_speaking or (tts_guard_until > 0.0 and chunk_ts <= tts_guard_until)
                )

                # 1. 真正支持“AI 讲话时随时插话（Barge-In）”：
                #    扬声器播报期间用 30ms 本地 SenseVoice 识别：若只是 AI 自己的回声则忽略，
                #    一旦识别到用户说出的非回声新词或“停/不是/等等”，立刻切断 TTS 并无缝接力收音！
                if tts_playing and not keyboard_busy:
                    if in_speech:
                        in_speech = False
                        speech_buf.clear()
                        speech_frames = 0
                        silence_frames = 0
                        mid_stop_frames = 0
                        peak_rms = 0.0
                    start_streak = 0
                    pre_roll.clear()
                    was_suppressed = True
                    if self._local_asr.is_loaded:
                        barge_buf.append(chunk)
                        barge_frames_since_chk += 1
                        if rms > barge_rms_max:
                            barge_rms_max = rms
                        if (
                            barge_frames_since_chk >= 13
                            and len(barge_buf) >= 14
                            and barge_rms_max > max(0.025, ambient_rms * 2.5)
                        ):
                            barge_frames_since_chk = 0
                            barge_rms_max = 0.0
                            try:
                                b_text, b_ms = self._local_asr.transcribe_pcm16(b"".join(barge_buf), self.SAMPLE_RATE)
                            except Exception:
                                b_text, b_ms = "", 0.0
                            last_tts = self.tts.last_spoken_text
                            cue = has_barge_in_cue(b_text, last_tts)
                            non_echo_novel = (len(b_text) >= 3) and (
                                not is_tts_self_echo(b_text, b_text, last_tts, 0.0)
                            )
                            if cue or non_echo_novel:
                                self.tts.stop(clear_echo_tail=True)
                                self._log_voice_event(
                                    {
                                        "engine": "sensevoice_barge_in",
                                        "asr_ms": b_ms,
                                        "transcript": b_text[:120],
                                        "cue": cue or "novel_speech",
                                        "last_tts": last_tts[:80],
                                        "status": "barge_in_triggered",
                                    }
                                )
                                if is_hard_stop_utterance(b_text):
                                    barge_buf.clear()
                                    was_suppressed = False
                                    _flush_stale_audio(time.monotonic() - 0.03)
                                    self._dispatch_local_stop(b_text, asr_ms=b_ms, reason="barge_in_50ms_stop")
                                    continue
                                # 无缝接力：保留最近 ~450ms 音频作为用户抢话开头，绝不吞首字！
                                carry = list(barge_buf)[-15:]
                                barge_buf.clear()
                                was_suppressed = False
                                in_speech = True
                                speech_buf = carry
                                speech_frames = len(speech_buf)
                                silence_frames = 0
                                mid_stop_frames = 0
                                live_preview_frames = 0
                                last_preview_text = ""
                                peak_rms = max(rms, 0.06)
                                self._emit_state("listening", b_text[:28] if b_text else "")
                                self._safe_trigger_speech_start()
                                continue
                    continue

                if in_tts_tail or keyboard_busy:
                    if in_speech:
                        in_speech = False
                        speech_buf.clear()
                        speech_frames = 0
                        silence_frames = 0
                        mid_stop_frames = 0
                        peak_rms = 0.0
                    barge_buf.clear()
                    barge_frames_since_chk = 0
                    barge_rms_max = 0.0
                    start_streak = 0
                    pre_roll.clear()
                    was_suppressed = True
                    continue
                if was_suppressed:
                    # 刚离开 TTS/键盘保护期：清掉所有残留旧块并重新平稳积累 pre_roll
                    was_suppressed = False
                    barge_buf.clear()
                    barge_frames_since_chk = 0
                    barge_rms_max = 0.0
                    pre_roll.clear()
                    _flush_stale_audio(max(tts_guard_until, time.monotonic() - 0.06))
                    continue

                now = time.monotonic()
                if now - last_level_emit >= 0.045:
                    self._emit_level(min(1.0, rms * 8.0))
                    last_level_emit = now

                task_running = False
                is_acting_now = False
                if self.get_task_context:
                    try:
                        tctx = self.get_task_context()
                        task_running = bool(tctx[0])
                        is_acting_now = bool(tctx[4]) if len(tctx) >= 5 else False
                    except Exception:
                        task_running = False
                        is_acting_now = False

                base_thresh = max(0.013, min(0.065, ambient_rms * 2.5 + 0.0055))
                # v3.8.2 仅在键鼠物理动作瞬间轻抬 1.15x 防点击杂音；AI 思考等待云端期间保持 100% 全灵敏度，开口 60ms 即刻收音！
                threshold = base_thresh * 1.15 if is_acting_now else base_thresh
                req_start_frames = 2
                min_utt_ms = 260 if self._local_asr.is_loaded else (520 if is_acting_now else 420)
                # 自适应句尾静音：短口令（<720ms 如“停/清空/全屏”）270ms 秒出；多字长句 450ms 兼顾连贯与极低延迟！
                end_silence_frames = (15 if speech_frames >= 24 else 9) if self._local_asr.is_loaded else 13

                if not in_speech:
                    pre_roll.append(chunk)
                    if rms > threshold:
                        start_streak += 1
                        if start_streak >= req_start_frames:
                            in_speech = True
                            speech_buf = list(pre_roll)
                            speech_frames = len(speech_buf)
                            silence_frames = 0
                            mid_stop_frames = 0
                            live_preview_frames = 0
                            last_preview_text = ""
                            peak_rms = rms
                            start_streak = 0
                            # MiniSkydive 同款全双工预感知：你刚开口瞬间，后台立即并行抓屏 + UIA + OCR！
                            if not task_running:
                                self._safe_trigger_speech_start()
                    else:
                        start_streak = 0
                        # 平滑自适应环境底噪
                        ambient_rms = ambient_rms * 0.96 + rms * 0.04
                else:
                    speech_buf.append(chunk)
                    speech_frames += 1
                    mid_stop_frames += 1
                    live_preview_frames += 1
                    if rms > peak_rms:
                        peak_rms = rms
                    if rms > threshold * 0.72:
                        silence_frames = 0
                    else:
                        silence_frames += 1

                    # 2. 边说边显实时转写 + 50ms 说话中途流式急停（每 ~330ms 本地 25ms CPU 轻量刷新圆球下方小胶囊！）
                    if (
                        self._local_asr.is_loaded
                        and speech_frames >= 12
                        and live_preview_frames >= 11
                    ):
                        live_preview_frames = 0
                        mid_stop_frames = 0
                        try:
                            p_slice = speech_buf[-60:] if len(speech_buf) > 60 else speech_buf
                            p_text, p_ms = self._local_asr.transcribe_pcm16(
                                b"".join(p_slice), self.SAMPLE_RATE
                            )
                        except Exception:
                            p_text, p_ms = "", 0.0
                        if p_text:
                            if task_running and is_hard_stop_utterance(p_text):
                                in_speech = False
                                speech_buf.clear()
                                speech_frames = 0
                                silence_frames = 0
                                peak_rms = 0.0
                                pre_roll.clear()
                                self._emit_level(0.0)
                                self._dispatch_local_stop(p_text, asr_ms=p_ms, reason="mid_speech_50ms_stop")
                                _flush_stale_audio(time.monotonic() - 0.05)
                                continue
                            if p_text != last_preview_text and not is_tts_self_echo(
                                p_text, p_text, self.tts.last_spoken_text, self.tts.time_since_spoke_ms()
                            ):
                                last_preview_text = p_text
                                self._emit_state("listening", p_text[:28])

                    # 静音满 360ms（本地 SenseVoice 12 帧）或单句达 14 秒自动截断识别
                    if silence_frames >= end_silence_frames or speech_frames >= 460:
                        trim = max(0, silence_frames - 3)
                        if trim > 0 and len(speech_buf) > trim + 4:
                            raw_pcm = b"".join(speech_buf[:-trim])
                        else:
                            raw_pcm = b"".join(speech_buf)
                        in_speech = False
                        speech_buf.clear()
                        total_ms = speech_frames * self.FRAME_MS
                        utt_peak = peak_rms
                        speech_frames = 0
                        silence_frames = 0
                        mid_stop_frames = 0
                        peak_rms = 0.0
                        pre_roll.clear()
                        self._emit_level(0.0)

                        if total_ms >= min_utt_ms and not self._stop_evt.is_set():
                            self._process_utterance_wav(
                                raw_pcm,
                                audio_ms=total_ms,
                                peak_rms=utt_peak,
                                ambient_rms=ambient_rms,
                            )
                            _flush_stale_audio(time.monotonic() - 0.10)
                        elif total_ms >= 240:
                            self._log_voice_event(
                                {
                                    "engine": "sensevoice_local" if self._local_asr.is_loaded else "vad_gemini",
                                    "audio_ms": total_ms,
                                    "peak_rms": round(utt_peak, 4),
                                    "ambient_rms": round(ambient_rms, 4),
                                    "task_running": task_running,
                                    "status": "dropped:too_short",
                                }
                            )
        finally:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            self._finish_mic_exit()

    def _dispatch_local_stop(self, transcript: str, *, asr_ms: float, reason: str) -> None:
        """50ms 本地急停直通（0 网络等待，立刻切断任务与 TTS）。"""
        self.last_steer_type = "STOP"
        self._log_voice_event(
            {
                "engine": "sensevoice_local_fast",
                "model": self._local_asr.loaded_model_name or "sensevoice-int8",
                "asr_ms": asr_ms,
                "router_ms": 0.0,
                "transcript": transcript[:120],
                "intent": "stop",
                "steer_type": "STOP",
                "fast_reason": reason,
                "status": "dispatched",
            }
        )
        if self.on_intent:
            try:
                self.on_intent("stop", transcript, "好的，已停止。", "", False, "")
            except Exception:
                pass
        if not self.tts.is_muted:
            self.tts.speak_async("好的，已停止。")
        if self._mic_active:
            self._emit_state("listening", "已停止")

    def _process_utterance_wav(
        self,
        pcm_bytes: bytes,
        *,
        audio_ms: int = 0,
        peak_rms: float = 0.0,
        ambient_rms: float = 0.0,
    ) -> None:
        tts_since_ms = round(self.tts.time_since_spoke_ms(), 1)
        last_tts_text = self.tts.last_spoken_text
        task_running, _paused, cur_goal = (False, False, "")
        if self.get_task_context:
            try:
                ctx_t = self.get_task_context()
                task_running, _paused, cur_goal = bool(ctx_t[0]), bool(ctx_t[1]), str(ctx_t[2])
            except Exception:
                pass
        waiting_ans = bool(self.is_waiting_for_answer and self.is_waiting_for_answer())
        focus_active = bool(self.has_focus_region and self.has_focus_region())
        fg_proc, fg_title, mem_hint = ("", "", "")
        if self.get_screen_context:
            try:
                fg_proc, fg_title, mem_hint = self.get_screen_context()
            except Exception:
                pass

        # ── 优先路径 A：本地 CPU SenseVoice-Small int8（20~50ms，0 音频 Token！） ──
        if self._local_asr.is_available and self._local_asr.ensure_loaded():
            try:
                raw_local_text, asr_ms = self._local_asr.transcribe_pcm16(pcm_bytes, self.SAMPLE_RATE)
            except Exception as e:
                self._log_voice_event(
                    {
                        "engine": "sensevoice_local",
                        "audio_ms": audio_ms,
                        "status": f"error:local_asr:{str(e)[:100]}",
                    }
                )
                raw_local_text, asr_ms = "", 0.0

            if not raw_local_text or len(raw_local_text.strip()) < 1:
                self._log_voice_event(
                    {
                        "engine": "sensevoice_local",
                        "model": self._local_asr.loaded_model_name or "sensevoice-int8",
                        "audio_ms": audio_ms,
                        "peak_rms": round(peak_rms, 4),
                        "ambient_rms": round(ambient_rms, 4),
                        "asr_ms": asr_ms,
                        "status": "dropped:local_empty",
                    }
                )
                if self._mic_active:
                    self._emit_state("listening", "")
                return

            # 0ms 上下文同音纠错（结合当前窗口标题/任务目标/跨任务记忆自动修“检页/结约/结验报告->结业报告”等）
            local_text, asr_fixes = correct_asr_with_context(
                raw_local_text,
                fg_title=fg_title,
                fg_process=fg_proc,
                current_goal=cur_goal,
                memory_hint=mem_hint,
            )

            # 50ms 听完立刻把你说的原话显示在圆球下方小胶囊里（不加多余前缀）
            if local_text and (not is_tts_self_echo(local_text, local_text, last_tts_text, tts_since_ms)):
                self._emit_state("listening", local_text[:30])

            # 本地 0ms 回声自检（绝不拦截硬急停）
            if (not is_hard_stop_utterance(local_text)) and is_tts_self_echo(
                local_text, local_text, last_tts_text, tts_since_ms
            ):
                self._log_voice_event(
                    {
                        "engine": "sensevoice_local",
                        "model": self._local_asr.loaded_model_name or "sensevoice-int8",
                        "audio_ms": audio_ms,
                        "asr_ms": asr_ms,
                        "tts_since_ms": tts_since_ms if tts_since_ms < 1e8 else -1,
                        "transcript": local_text[:160],
                        "last_tts": last_tts_text[:80],
                        "status": "dropped:tts_self_echo",
                    }
                )
                if self._mic_active:
                    self._emit_state("listening", "")
                return

            # 0ms 框选聚焦直通：用户已框选重点区域时，任何有效语音提示词（哪怕“这是啥/翻译一下/点这里”）
            # 都直接跳过无图的纯文本路由，0ms 携框选高清特写交给视觉主模型精读并猜测意图！
            if focus_active and (not task_running) and (not waiting_ans) and (not is_hard_stop_utterance(local_text)):
                clean_f = re.sub(r"[\s，。！？,.!?]+", "", local_text)
                if len(clean_f) >= 2:
                    self._dispatch_routed_result(
                        intent="run_task",
                        steer_type="",
                        transcript=local_text,
                        reply="",
                        task_text=local_text,
                        show_card=False,
                        answer_text="",
                        base_log={
                            "engine": "sensevoice_focus_region_direct",
                            "model": self._local_asr.loaded_model_name or "sensevoice-int8",
                            "audio_ms": audio_ms,
                            "asr_ms": asr_ms,
                            "router_ms": 0.0,
                            "transcript": local_text[:160],
                            "intent": "run_task",
                            "task_text": local_text[:160],
                        },
                        task_running=False,
                        cur_goal="",
                        tts_since_ms=tts_since_ms,
                        last_tts_text=last_tts_text,
                    )
                    return

            # 0ms 本地快路径分类（急停 / 问答回复 / 局部改属性 / 明确换目标 / 明确桌面操作 -> 零云端等待！）
            fast = classify_local_fast_intent(
                local_text,
                task_running=task_running,
                waiting_for_answer=waiting_ans,
                current_goal=cur_goal,
            )
            if fast is not None:
                fast_log: Dict[str, Any] = {
                    "engine": "sensevoice_local_fast",
                    "model": self._local_asr.loaded_model_name or "sensevoice-int8",
                    "audio_ms": audio_ms,
                    "peak_rms": round(peak_rms, 4),
                    "ambient_rms": round(ambient_rms, 4),
                    "task_running": task_running,
                    "task_goal": cur_goal[:80],
                    "tts_since_ms": tts_since_ms if tts_since_ms < 1e8 else -1,
                    "asr_ms": asr_ms,
                    "router_ms": 0.0,
                    "fast_reason": fast.reason,
                    "transcript": local_text[:160],
                    "intent": fast.intent,
                    "steer_type": fast.steer_type,
                    "reply": fast.reply[:120],
                    "task_text": fast.task_text[:160],
                }
                if asr_fixes:
                    fast_log["asr_raw"] = raw_local_text[:120]
                    fast_log["asr_fixes"] = asr_fixes
                self._dispatch_routed_result(
                    intent=fast.intent,
                    steer_type=fast.steer_type,
                    transcript=local_text,
                    reply=fast.reply,
                    task_text=fast.task_text,
                    show_card=False,
                    answer_text=fast.reply,
                    base_log=fast_log,
                    task_running=task_running,
                    cur_goal=cur_goal,
                    tts_since_ms=tts_since_ms,
                    last_tts_text=last_tts_text,
                )
                return

            # 模糊/闲聊/知识问答 -> 圆球下方简洁显示 Thinking...，并按当前服务商自适应直连纯文本路由！
            self._emit_state("thinking", "Thinking...")
            model_used = (
                strip_model_display(self.model_config.model)
                if self.model_config.provider != "gemini"
                else self._resolve_audio_model()
            )
            t0 = time.perf_counter()
            try:
                res = self._call_gemini_text_router(
                    local_text,
                    fg_process=fg_proc,
                    fg_title=fg_title,
                    memory_hint=mem_hint,
                )
            except Exception as e:
                router_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                self._log_voice_event(
                    {
                        "engine": "sensevoice_plus_text_router",
                        "model": model_used,
                        "audio_ms": audio_ms,
                        "asr_ms": asr_ms,
                        "router_ms": router_ms,
                        "transcript": local_text[:160],
                        "status": f"error:{str(e)[:120]}",
                    }
                )
                err_l = str(e).lower()
                fb_msg = "模型响应超时，请稍后再试" if ("timeout" in err_l or "timed out" in err_l) else f"模型断连：{str(e)[:36]}"
                self._emit_state("reconnecting", fb_msg)
                return
            router_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if not res or self._stop_evt.is_set():
                clean_utt = re.sub(r"[\s，。！？,.!?]+", "", local_text)
                # 路由返回空/非 JSON 兜底：若用户明显说出了具体桌面操作指令（非单字语气词），绝不静默丢弃！
                action_cues = ("打开", "关闭", "关掉", "画", "加", "补", "改", "删", "点", "搜", "查", "暂停", "播放", "放大", "全屏", "保存", "帮我", "给我", "把")
                if (
                    not self._stop_evt.is_set()
                    and len(clean_utt) >= 4
                    and any(c in clean_utt for c in action_cues)
                ):
                    fb_intent = "steer" if task_running else "run_task"
                    self._dispatch_routed_result(
                        intent=fb_intent,
                        steer_type="REFINE" if task_running else "",
                        transcript=local_text,
                        reply="",
                        task_text=local_text,
                        show_card=False,
                        answer_text="",
                        base_log={
                            "engine": "sensevoice_router_empty_fallback",
                            "model": model_used,
                            "audio_ms": audio_ms,
                            "asr_ms": asr_ms,
                            "router_ms": router_ms,
                            "transcript": local_text[:160],
                            "intent": fb_intent,
                            "task_text": local_text[:160],
                        },
                        task_running=task_running,
                        cur_goal=cur_goal,
                        tts_since_ms=tts_since_ms,
                        last_tts_text=last_tts_text,
                    )
                    return
                self._log_voice_event(
                    {
                        "engine": "sensevoice_plus_text_router",
                        "model": model_used,
                        "asr_ms": asr_ms,
                        "router_ms": router_ms,
                        "transcript": local_text[:160],
                        "status": "dropped:empty_response",
                    }
                )
                if self._mic_active:
                    self._emit_state("listening", "")
                return
            intent = str(res.get("intent", "ignore")).strip().lower()
            steer_type = str(res.get("steer_type", "")).strip().upper()
            transcript = local_text
            reply = str(res.get("reply", "")).strip()
            task_text = str(res.get("task_text", "")).strip()
            answer_text = str(res.get("answer_text", "")).strip() or reply
            # 三层信息分层：但凡稍微长一点或需要解释的回答一律弹可拖动大框；口语 reply 始终保持精炼（比小框多、比大框少）
            show_card = bool(res.get("show_answer_card", False)) or (
                intent == "chat" and (len(answer_text) >= 20 or "\n" in answer_text)
            )
            if show_card and len(reply) > 48:
                reply = _summarize_spoken_reply(reply)
            self._dispatch_routed_result(
                intent=intent,
                steer_type=steer_type,
                transcript=transcript,
                reply=reply,
                task_text=task_text,
                show_card=show_card,
                answer_text=answer_text,
                base_log={
                    "engine": "sensevoice_plus_text_router",
                    "model": model_used,
                    "audio_ms": audio_ms,
                    "peak_rms": round(peak_rms, 4),
                    "ambient_rms": round(ambient_rms, 4),
                    "task_running": task_running,
                    "task_goal": cur_goal[:80],
                    "tts_since_ms": tts_since_ms if tts_since_ms < 1e8 else -1,
                    "asr_ms": asr_ms,
                    "router_ms": router_ms,
                    "transcript": transcript[:160],
                    "intent": intent,
                    "steer_type": steer_type,
                    "reply": reply[:120],
                    "task_text": task_text[:160],
                },
                task_running=task_running,
                cur_goal=cur_goal,
                tts_since_ms=tts_since_ms,
                last_tts_text=last_tts_text,
            )
            return

        # ── 回退路径 B：本地模型缺失时自动回退云端 Gemini WAV 音频理解 ──
        self._emit_state("thinking", "Thinking...")
        wav_bytes = _pcm16_to_wav_bytes(pcm_bytes, self.SAMPLE_RATE)
        model_used = self._resolve_audio_model()
        t0 = time.perf_counter()
        try:
            res = self._call_gemini_audio_router(wav_bytes)
        except Exception as e:
            router_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            self._log_voice_event(
                {
                    "engine": "vad_gemini",
                    "model": model_used,
                    "audio_ms": audio_ms,
                    "peak_rms": round(peak_rms, 4),
                    "ambient_rms": round(ambient_rms, 4),
                    "task_running": task_running,
                    "task_goal": cur_goal[:80],
                    "tts_since_ms": tts_since_ms if tts_since_ms < 1e8 else -1,
                    "router_ms": router_ms,
                    "status": f"error:{str(e)[:120]}",
                }
            )
            err_l = str(e).lower()
            fb_msg = "模型响应超时，请稍后再试" if ("timeout" in err_l or "timed out" in err_l) else f"模型断连：{str(e)[:36]}"
            self._emit_state("reconnecting", fb_msg)
            return
        router_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        if not res or self._stop_evt.is_set():
            self._log_voice_event(
                {
                    "engine": "vad_gemini",
                    "model": model_used,
                    "audio_ms": audio_ms,
                    "peak_rms": round(peak_rms, 4),
                    "ambient_rms": round(ambient_rms, 4),
                    "task_running": task_running,
                    "task_goal": cur_goal[:80],
                    "tts_since_ms": tts_since_ms if tts_since_ms < 1e8 else -1,
                    "router_ms": router_ms,
                    "status": "dropped:empty_response",
                }
            )
            if self._mic_active:
                self._emit_state("listening", "")
            return

        intent = str(res.get("intent", "ignore")).strip().lower()
        steer_type = str(res.get("steer_type", "")).strip().upper()
        transcript = str(res.get("transcript", "")).strip()
        reply = str(res.get("reply", "")).strip()
        task_text = str(res.get("task_text", "")).strip()
        answer_text = str(res.get("answer_text", "")).strip() or reply
        # 若用户已框选重点区域，音频路由没有看图能力，凡识别到有效话语均升级为带框选图的多模态视觉精读！
        if focus_active and (not task_running) and intent == "chat" and len(transcript) >= 2:
            intent = "run_task"
            task_text = transcript
            reply = ""
            answer_text = ""
        show_card = bool(res.get("show_answer_card", False)) or (
            intent == "chat" and (len(answer_text) >= 20 or "\n" in answer_text)
        )
        if show_card and len(reply) > 48:
            reply = _summarize_spoken_reply(reply)

        self._dispatch_routed_result(
            intent=intent,
            steer_type=steer_type,
            transcript=transcript,
            reply=reply,
            task_text=task_text,
            show_card=show_card,
            answer_text=answer_text,
            base_log={
                "engine": "vad_gemini",
                "model": model_used,
                "audio_ms": audio_ms,
                "peak_rms": round(peak_rms, 4),
                "ambient_rms": round(ambient_rms, 4),
                "task_running": task_running,
                "task_goal": cur_goal[:80],
                "tts_since_ms": tts_since_ms if tts_since_ms < 1e8 else -1,
                "router_ms": router_ms,
                "transcript": transcript[:160],
                "intent": intent,
                "steer_type": steer_type,
                "reply": reply[:120],
                "task_text": task_text[:160],
            },
            task_running=task_running,
            cur_goal=cur_goal,
            tts_since_ms=tts_since_ms,
            last_tts_text=last_tts_text,
        )

    def _dispatch_routed_result(
        self,
        *,
        intent: str,
        steer_type: str,
        transcript: str,
        reply: str,
        task_text: str,
        show_card: bool,
        answer_text: str,
        base_log: Dict[str, Any],
        task_running: bool,
        cur_goal: str,
        tts_since_ms: float,
        last_tts_text: str,
    ) -> None:
        self.last_steer_type = steer_type

        if intent == "ignore" or not transcript or len(transcript) < 1:
            self._log_voice_event({**base_log, "status": "dropped:ignore_noise"})
            if self._mic_active:
                self._emit_state("listening", "")
            return

        # 回声语义自检：TTS 播报结束 5 秒内若识别文本与 AI 刚说的话高度重合，一律判为扬声器自回声丢弃！
        if is_tts_self_echo(transcript, task_text, last_tts_text, tts_since_ms, intent=intent):
            self._log_voice_event({**base_log, "last_tts": last_tts_text[:80], "status": "dropped:tts_self_echo"})
            if self._mic_active:
                self._emit_state("listening", "")
            return

        # 否定防反着干安全网：用户说了“不是XX/我说错了”，但路由仍把旧目标填回 task_text -> 立刻硬叫停！
        if is_rejected_old_goal_loop(
            transcript, task_text, cur_goal, task_running=task_running, intent=intent
        ):
            intent = "stop"
            self.last_steer_type = "STOP"
            reply = "好的，已立刻停下，请再说一遍您要改成什么？"
            task_text = ""
            base_log["intent"] = "stop"
            base_log["steer_type"] = "STOP"
            base_log["reply"] = reply
            base_log["override_reason"] = "negation_rejected_old_goal"

        # 1) 4 秒内任意同指令去重；2) 25 秒内同核心 steer 强去重（彻底防止杂音重复触发旧纠偏！）
        sig = f"{intent}:{(task_text or transcript)[:32]}"
        now_t = time.monotonic()
        if intent != "stop" and sig == self._last_dispatched_sig[0] and (now_t - self._last_dispatched_sig[1]) < 4.0:
            self._log_voice_event({**base_log, "status": "dropped:duplicate_sig"})
            return
        if intent == "steer":
            core = (task_text or transcript)[:18]
            for old_core, old_ts in list(self._recent_steers):
                if (now_t - old_ts) < 25.0 and (core == old_core or core in old_core or old_core in core):
                    self._log_voice_event({**base_log, "status": "dropped:duplicate_steer"})
                    return
            self._recent_steers.append((core, now_t))
        self._last_dispatched_sig = (sig, now_t)

        # 仅把纯 chat 问答记进对话历史，绝不把 steer/run_task 塞进历史污染下次音频识别！
        if intent == "chat" and transcript:
            self._chat_history.append((transcript, answer_text[:100]))

        self._log_voice_event({**base_log, "status": "dispatched"})

        if reply and not self.tts.is_muted:
            self.tts.speak_async(reply)

        if self.on_intent:
            try:
                self.on_intent(intent, transcript, reply, task_text or transcript, show_card, answer_text)
            except Exception:
                pass

        if self._mic_active and not self.tts.is_speaking:
            self._emit_state("listening", transcript[:30] if transcript else "")

    def _call_gemini_text_router(
        self,
        transcript: str,
        *,
        fg_process: str = "",
        fg_title: str = "",
        memory_hint: str = "",
    ) -> Optional[Dict[str, Any]]:
        """开源适配语音纯文本意图路由：
        - 优先直走用户当前激活服务商（Kimi / DeepSeek / 通义 / 腾讯 / Ollama / 自定义 OpenAI 兼容接口均直接复用主连接池，零跨代理延迟与断连！）；
        - 仅当主服务商就是 Gemini（或未配当前服务商 Key 但有 Gemini Key）时走 Google 原生 REST。
        """
        is_running, is_paused, cur_goal, cur_step = (False, False, "", "")
        if self.get_task_context:
            try:
                ctx_t = self.get_task_context()
                if len(ctx_t) >= 4:
                    is_running, is_paused, cur_goal, cur_step = ctx_t[:4]
                else:
                    is_running, is_paused, cur_goal = ctx_t[:3]
            except Exception:
                pass

        ctx_lines = [f"状态:{'运行中' if is_running else ('已暂停' if is_paused else '空闲')}"]
        if fg_process or fg_title:
            ctx_lines.append(f"当前窗口:[{fg_process}] {fg_title[:50]}")
        if cur_goal:
            ctx_lines.append(f"当前目标:{cur_goal[:90]}")
        if cur_step:
            ctx_lines.append(f"刚做完:{cur_step[:32]}")
        if memory_hint:
            ctx_lines.append(f"近期记忆:{memory_hint[:180]}")
        if not is_running and self._chat_history:
            hist = "; ".join(f"U:{u[:24]}/A:{a[:32]}" for u, a in list(self._chat_history)[-3:])
            ctx_lines.append(f"近聊:{hist}")
        ctx_lines.append(f"用户刚说（本地ASR转写，可能有同音错字，请结合上下文猜准原意）：{transcript}")

        # 路径 1（开源适配核心）：若用户当前选的是非 Gemini 服务商且已配置 Key（或本地自建网关），复用持久客户端直连当前服务商！
        active_is_local = (self.model_config.base_url or "").strip().lower().startswith(
            ("http://127.0.0.1", "http://localhost")
        )
        if self.model_config.provider != "gemini" and (self.model_config.api_key.strip() or active_is_local):
            ck = (
                self.model_config.provider,
                self.model_config.base_url,
                self.model_config.model,
                self.model_config.proxy_url,
            )
            if self._text_router_client is None or self._text_router_client_key != ck:
                self._text_router_client = MultimodalModelClient(self.model_config)
                self._text_router_client_key = ck
            txt_out, _ = self._text_router_client.chat_text(
                VOICE_ROUTER_PROMPT, "\n".join(ctx_lines), max_tokens=512, json_mode=True
            )
            parsed_active = _extract_best_json_dict(txt_out)
            if parsed_active:
                parsed_active.setdefault("transcript", transcript)
                return parsed_active
            return None

        api_key, proxy_url = self._resolve_gemini_credentials()
        if not api_key:
            return {"transcript": transcript, "intent": "run_task", "task_text": transcript, "reply": ""}
        model_name = self._resolve_audio_model()

        def _make_req(m_name: str) -> Tuple[str, bytes]:
            gen_cfg: Dict[str, Any] = {
                "temperature": 0.1,
                "maxOutputTokens": 260,
                "responseMimeType": "application/json",
            }
            if "gemini-3" in m_name.lower():
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
            elif "gemini-2.5" in m_name.lower():
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
            payload: Dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": VOICE_ROUTER_PROMPT}]},
                "contents": [{"role": "user", "parts": [{"text": "\n".join(ctx_lines)}]}],
                "generationConfig": gen_cfg,
            }
            req_path = f"/v1beta/models/{urllib.parse.quote(m_name, safe='')}:generateContent"
            return req_path, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        host, port = "generativelanguage.googleapis.com", 443
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "Connection": "keep-alive",
        }
        req_path, body = _make_req(model_name)

        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                t_out = 6.5 if attempt == 0 else 8.5
                with self._audio_conn_lock:
                    conn = self._get_audio_conn(host, port, proxy_url, timeout=t_out)
                    conn.request("POST", req_path, body=body, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    self._audio_conn_last_used = time.monotonic()
                if resp.status == 404 and self._fast_audio_model_ok:
                    self._fast_audio_model_ok = False
                    model_name = self._resolve_audio_model()
                    req_path, body = _make_req(model_name)
                    continue
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}: {raw[:220]}")
                data = json.loads(raw)
                usage = data.get("usageMetadata") or {}
                try:
                    from app.trace.usage_tracker import record_token_usage

                    record_token_usage(
                        provider="gemini",
                        model=model_name,
                        prompt_tokens=int(usage.get("promptTokenCount", 0) or 0),
                        completion_tokens=int(usage.get("candidatesTokenCount", 0) or 0),
                        source="voice",
                    )
                except Exception:
                    pass
                cands = data.get("candidates") or []
                if not cands:
                    return None
                parts = (cands[0].get("content") or {}).get("parts") or []
                text_out = "".join(
                    str(p.get("text", ""))
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought") and p.get("text")
                )
                return _extract_best_json_dict(text_out)
            except Exception as e:
                last_err = e
                self._close_audio_conn()
                if attempt < 2:
                    time.sleep(0.16)
        if last_err:
            raise last_err
        return None

    def _call_gemini_audio_router(self, wav_bytes: bytes) -> Optional[Dict[str, Any]]:
        api_key, proxy_url = self._resolve_gemini_credentials()
        model_name = self._resolve_audio_model()

        is_running, is_paused, cur_goal, cur_step = (False, False, "", "")
        if self.get_task_context:
            try:
                ctx_t = self.get_task_context()
                if len(ctx_t) >= 4:
                    is_running, is_paused, cur_goal, cur_step = ctx_t[:4]
                else:
                    is_running, is_paused, cur_goal = ctx_t[:3]
            except Exception:
                pass

        ctx_lines = [
            f"状态:{'运行中' if is_running else ('已暂停' if is_paused else '空闲')}",
        ]
        if cur_goal:
            ctx_lines.append(f"当前目标:{cur_goal[:90]}")
        if cur_step:
            ctx_lines.append(f"刚做完:{cur_step[:32]}")
        # 任务执行期间严禁传入历史聊天文本，杜绝背景杂音触发音频模型复读旧纠偏！
        if not is_running and self._chat_history:
            hist = "; ".join(f"U:{u[:24]}/A:{a[:32]}" for u, a in list(self._chat_history)[-3:])
            ctx_lines.append(f"近聊:{hist}")

        def _make_req(m_name: str) -> Tuple[str, bytes]:
            gen_cfg: Dict[str, Any] = {
                "temperature": 0.1,
                "maxOutputTokens": 260,
                "responseMimeType": "application/json",
            }
            if "gemini-3" in m_name.lower():
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
            elif "gemini-2.5" in m_name.lower():
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
            payload: Dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": VOICE_ROUTER_PROMPT}]},
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"text": "\n".join(ctx_lines)},
                            {
                                "inlineData": {
                                    "mimeType": "audio/wav",
                                    "data": base64.b64encode(wav_bytes).decode("ascii"),
                                }
                            },
                        ],
                    }
                ],
                "generationConfig": gen_cfg,
            }
            req_path = f"/v1beta/models/{urllib.parse.quote(m_name, safe='')}:generateContent"
            return req_path, json.dumps(payload, ensure_ascii=False).encode("utf-8")

        host, port = "generativelanguage.googleapis.com", 443
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "Connection": "keep-alive",
        }
        req_path, body = _make_req(model_name)

        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                with self._audio_conn_lock:
                    conn = self._get_audio_conn(host, port, proxy_url)
                    conn.request("POST", req_path, body=body, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read().decode("utf-8", errors="replace")
                    self._audio_conn_last_used = time.monotonic()
                if resp.status == 404 and self._fast_audio_model_ok:
                    self._fast_audio_model_ok = False
                    model_name = self._resolve_audio_model()
                    req_path, body = _make_req(model_name)
                    continue
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}: {raw[:220]}")
                data = json.loads(raw)
                usage = data.get("usageMetadata") or {}
                try:
                    from app.trace.usage_tracker import record_token_usage

                    record_token_usage(
                        provider="gemini",
                        model=model_name,
                        prompt_tokens=int(usage.get("promptTokenCount", 0) or 0),
                        completion_tokens=int(usage.get("candidatesTokenCount", 0) or 0),
                        source="voice",
                    )
                except Exception:
                    pass
                cands = data.get("candidates") or []
                if not cands:
                    return None
                parts = (cands[0].get("content") or {}).get("parts") or []
                text_out = "".join(
                    str(p.get("text", ""))
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought") and p.get("text")
                )
                return _extract_best_json_dict(text_out)
            except Exception as e:
                last_err = e
                self._close_audio_conn()
                if attempt == 0:
                    time.sleep(0.25)
        if last_err:
            raise last_err
        return None

    # ── 引擎 2：Gemini Live API 全双工原生实时语音（WebSocket） ────────────

    def _run_gemini_live_thread(self) -> None:
        try:
            asyncio.run(self._run_gemini_live_async())
        except Exception as e:
            self._emit_state("reconnecting", f"Live 语音断连（可在设置切本地语音）：{str(e)[:40]}")
        finally:
            self.tts.close_live_stream()
            self._finish_mic_exit()

    async def _run_gemini_live_async(self) -> None:
        import numpy as np  # type: ignore
        import sounddevice as sd  # type: ignore
        import websockets  # type: ignore

        api_key, proxy_url = self._resolve_gemini_credentials()
        live_model = (self.model_config.voice_live_model or "gemini-2.5-flash-native-audio-preview-12-2025").strip()
        host = "generativelanguage.googleapis.com"
        ws_uri = (
            f"wss://{host}/ws/google.ai.generativelanguage.v1beta."
            f"GenerativeService.BidiGenerateContent?key={urllib.parse.quote(api_key, safe='')}"
        )

        self._emit_state("thinking", f"🔌 正在连接 Gemini Live（{live_model}）…")
        connect_kwargs: Dict[str, Any] = {"open_timeout": 15, "ping_interval": 20, "ping_timeout": 15}
        if proxy_url.lower().startswith(("socks5://", "socks5h://")):
            pp = urllib.parse.urlparse(proxy_url)
            raw_sock = _open_socks5_socket(pp.hostname or "127.0.0.1", pp.port or 1080, host, 443, timeout=15.0)
            raw_sock.setblocking(False)
            connect_kwargs["sock"] = raw_sock
            connect_kwargs["ssl"] = self._ssl_ctx
            connect_kwargs["server_hostname"] = host

        setup_msg = {
            "setup": {
                "model": f"models/{live_model}",
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                },
                "systemInstruction": {
                    "parts": [
                        {
                            "text": (
                                "你是中文 Windows 桌面实时语音助手。纯聊天直接用自然简短中文语音回复；"
                                "只有当用户要求操作电脑软件/网页/文件时才调用 run_desktop_task；"
                                "任务运行中用户想改前面某一步或微调时调用 steer_desktop_task；"
                                "用户喊停/别动时立刻调用 stop_desktop_task。"
                            )
                        }
                    ]
                },
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": "run_desktop_task",
                                "description": "在 Windows 桌面上执行一个新的可视化操作任务",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {"instruction": {"type": "STRING"}},
                                    "required": ["instruction"],
                                },
                            },
                            {
                                "name": "steer_desktop_task",
                                "description": "向当前正在运行的桌面任务注入中途纠偏或局部修改指令",
                                "parameters": {
                                    "type": "OBJECT",
                                    "properties": {"correction": {"type": "STRING"}},
                                    "required": ["correction"],
                                },
                            },
                            {
                                "name": "stop_desktop_task",
                                "description": "立即停止当前正在执行的桌面任务",
                                "parameters": {"type": "OBJECT", "properties": {}},
                            },
                        ]
                    }
                ],
            }
        }

        pcm_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=80)
        loop = asyncio.get_running_loop()
        last_speech_at = time.monotonic()

        def _mic_cb(indata, frames, time_info, status):
            nonlocal last_speech_at
            if self._stop_evt.is_set():
                return
            if self.tts.is_speaking or (self.is_keyboard_typing and self.is_keyboard_typing()):
                return
            raw = bytes(indata)
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
            if rms > 0.015:
                last_speech_at = time.monotonic()
            self._emit_level(min(1.0, rms * 8.0))
            try:
                loop.call_soon_threadsafe(pcm_queue.put_nowait, raw)
            except Exception:
                pass

        async with websockets.connect(ws_uri, **connect_kwargs) as ws:
            await ws.send(json.dumps(setup_msg))
            await ws.recv()  # setupComplete
            self._emit_state("listening", f"🟢 Gemini Live 实时通话已接通（静音 45s 自动休眠省预算）")

            stream = sd.RawInputStream(
                samplerate=self.SAMPLE_RATE,
                blocksize=1600,  # 100ms 块低开销推流
                channels=1,
                dtype="int16",
                callback=_mic_cb,
            )
            stream.start()
            try:
                async def _sender():
                    while not self._stop_evt.is_set():
                        # 45 秒完全静音自动休眠，防持续开麦烧 \$5 预算
                        if time.monotonic() - last_speech_at > 45.0:
                            self._emit_state("idle", "💤 Live 语音已静音休眠（单击光球随时秒唤醒）")
                            self._stop_evt.set()
                            break
                        try:
                            chunk = await asyncio.wait_for(pcm_queue.get(), timeout=0.2)
                        except asyncio.TimeoutError:
                            continue
                        msg = {
                            "realtimeInput": {
                                "mediaChunks": [
                                    {
                                        "mimeType": "audio/pcm;rate=16000",
                                        "data": base64.b64encode(chunk).decode("ascii"),
                                    }
                                ]
                            }
                        }
                        await ws.send(json.dumps(msg))

                async def _receiver():
                    nonlocal last_speech_at
                    while not self._stop_evt.is_set():
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=0.3)
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw_msg, bytes):
                            raw_msg = raw_msg.decode("utf-8", errors="replace")
                        data = json.loads(raw_msg)
                        last_speech_at = time.monotonic()

                        sc = data.get("serverContent") or {}
                        if sc.get("interrupted"):
                            self.tts.close_live_stream()
                        mt = sc.get("modelTurn") or {}
                        for part in mt.get("parts") or []:
                            inl = part.get("inlineData") or {}
                            if inl.get("data") and "audio" in str(inl.get("mimeType", "")):
                                self.tts.play_pcm24k_chunk(base64.b64decode(inl["data"]))
                            elif part.get("text"):
                                self._emit_state("speaking", f"💬 {str(part['text'])[:90]}")
                        if sc.get("turnComplete"):
                            self.tts.mark_live_turn_done()

                        tc = data.get("toolCall") or {}
                        fcalls = tc.get("functionCalls") or []
                        if fcalls:
                            responses = []
                            for fc in fcalls:
                                fname = str(fc.get("name", ""))
                                fargs = fc.get("args") or {}
                                fid = fc.get("id", "")
                                if fname == "run_desktop_task" and self.on_intent:
                                    instr = str(fargs.get("instruction", ""))
                                    self._log_voice_event({"engine": "gemini_live", "intent": "run_task", "task_text": instr[:160], "status": "dispatched"})
                                    self.on_intent("run_task", "", "", instr, False, "")
                                elif fname == "steer_desktop_task" and self.on_intent:
                                    corr = str(fargs.get("correction", ""))
                                    self._log_voice_event({"engine": "gemini_live", "intent": "steer", "task_text": corr[:160], "status": "dispatched"})
                                    self.on_intent("steer", "", "", corr, False, "")
                                elif fname == "stop_desktop_task" and self.on_intent:
                                    self._log_voice_event({"engine": "gemini_live", "intent": "stop", "status": "dispatched"})
                                    self.on_intent("stop", "", "", "", False, "")
                                responses.append(
                                    {"id": fid, "name": fname, "response": {"status": "dispatched"}}
                                )
                            await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

                await asyncio.gather(_sender(), _receiver())
            finally:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

    def _finish_mic_exit(self) -> None:
        was = self._mic_active
        self._mic_active = False
        self._emit_level(0.0)
        if was and self.on_mic_changed:
            try:
                self.on_mic_changed(False)
            except Exception:
                pass
