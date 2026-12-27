"""自然中文语音播报引擎（微软晓晓神经语音 edge-tts + miniaudio + sounddevice，支持毫秒级打断与音频电平回调）。

设计要点：
1. 首选 edge-tts（zh-CN-XiaoxiaoNeural / zh-CN-YunxiNeural 等自然神经音色），内存解码后由 sounddevice 流畅播放；
2. 无网或异常时自动无感回退 Windows 原生 SAPI 语音，绝不崩溃；
3. 支持随时静音（对应光体球右上角声音按钮）与 <40ms 打断（barge-in）；
4. 播报期间维护 is_speaking 状态（含 260ms 尾音冷却）并回调实时音频振幅，供光体球随声波律动 & 麦克风防回声自触发；
5. 同时提供 24kHz PCM 流式播放接口，供 Gemini Live API 原生音频复用同一套静音与防回声逻辑。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import re
import threading
import time
from typing import Callable, Optional, Tuple

TTS_VOICE_PRESETS = {
    "zh-CN-XiaoxiaoNeural": "晓晓 · 自然亲切女声（普通话 · 推荐）",
    "zh-CN-XiaoyiNeural": "晓伊 · 活泼柔和女声（普通话）",
    "zh-CN-YunxiNeural": "云希 · 清朗自然男声（普通话）",
    "zh-CN-YunjianNeural": "云健 · 沉稳播音男声（普通话）",
    "zh-CN-YunyangNeural": "云扬 · 专业新闻男声（普通话）",
    "zh-CN-liaoning-XiaobeiNeural": "晓北 · 亲和东北女声（普通话）",
    "zh-TW-HsiaoChenNeural": "晓臻 · 温柔台湾女声（国语）",
    "zh-HK-HiuMaanNeural": "晓曼 · 自然粤语女声（粤语）",
    "en-US-AriaNeural": "Aria · Natural Female (English US)",
    "en-US-JennyNeural": "Jenny · Warm Female (English US)",
    "en-US-GuyNeural": "Guy · Clear Male (English US)",
    "ja-JP-NanamiNeural": "Nanami · 自然女声（日本語）",
}

TTS_VOICE_PRESETS_EN = {
    "zh-CN-XiaoxiaoNeural": "Xiaoxiao · Natural Female (Mandarin · Recommended)",
    "zh-CN-XiaoyiNeural": "Xiaoyi · Gentle Female (Mandarin)",
    "zh-CN-YunxiNeural": "Yunxi · Clear Male (Mandarin)",
    "zh-CN-YunjianNeural": "Yunjian · Deep Male (Mandarin)",
    "zh-CN-YunyangNeural": "Yunyang · News Anchor Male (Mandarin)",
    "zh-CN-liaoning-XiaobeiNeural": "Xiaobei · Friendly Female (Northeastern CN)",
    "zh-TW-HsiaoChenNeural": "HsiaoChen · Soft Female (Taiwanese Mandarin)",
    "zh-HK-HiuMaanNeural": "HiuMaan · Natural Female (Cantonese)",
    "en-US-AriaNeural": "Aria · Natural Female (English US)",
    "en-US-JennyNeural": "Jenny · Warm Female (English US)",
    "en-US-GuyNeural": "Guy · Clear Male (English US)",
    "ja-JP-NanamiNeural": "Nanami · Natural Female (Japanese)",
}

TTS_RATE_PRESETS = {
    "-12%": "稍慢 (-12%)",
    "+0%": "标准 (1.0×)",
    "+6%": "自然偏快 (+6% · 推荐)",
    "+15%": "较快 (+15%)",
    "+25%": "极速 (+25%)",
}

TTS_RATE_PRESETS_EN = {
    "-12%": "Slower (-12%)",
    "+0%": "Normal (1.0x)",
    "+6%": "Natural Crisp (+6% · Recommended)",
    "+15%": "Faster (+15%)",
    "+25%": "Fastest (+25%)",
}


class NaturalTTSEngine:
    """线程安全、可打断、带回声保护与光球声波律动回调的语音播报引擎。"""

    def __init__(
        self,
        voice: str = "zh-CN-XiaoxiaoNeural",
        rate: str = "+6%",
        proxy_url: str = "",
        on_level: Optional[Callable[[float], None]] = None,
        on_speaking_changed: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.voice = voice or "zh-CN-XiaoxiaoNeural"
        self.rate = rate
        self.proxy_url = proxy_url
        self.on_level = on_level
        self.on_speaking_changed = on_speaking_changed

        self._muted: bool = False
        self._stop_evt = threading.Event()
        self._speak_lock = threading.Lock()
        self._speaking: bool = False
        self._last_spoke_at: float = 0.0
        self._last_spoken_text: str = ""
        self._echo_tail_sec: float = 0.42
        self._worker: Optional[threading.Thread] = None
        self._live_stream = None
        self._live_lock = threading.Lock()
        # 常用短语 24kHz PCM 内存缓存（按 voice+rate+text 三元组缓存，切语速/音色绝不串音）
        self._pcm_cache: "OrderedDict[Tuple[str, str, str], bytes]" = OrderedDict()
        self._pcm_cache_lock = threading.Lock()
        self._preview_seq: int = 0
        self._preview_active: bool = False

    @property
    def is_muted(self) -> bool:
        return self._muted

    @property
    def is_actively_playing(self) -> bool:
        """当前这一毫秒扬声器是否正在实际播放 TTS（不含尾音冷却期，供随时插话 Barge-In 判定）。"""
        return self._speaking

    @property
    def is_speaking(self) -> bool:
        """播报中或刚播报结束尾音保护期内返回 True，阻断扬声器回声与 WASAPI 缓冲尾音。"""
        if self._speaking:
            return True
        if self._last_spoke_at <= 0.0:
            return False
        return (time.monotonic() - self._last_spoke_at) < self._echo_tail_sec

    @property
    def last_spoke_ended_at(self) -> float:
        return self._last_spoke_at

    @property
    def last_spoken_text(self) -> str:
        return self._last_spoken_text

    def time_since_spoke_ms(self) -> float:
        if self._speaking:
            return 0.0
        if self._last_spoke_at <= 0.0:
            return 1e9
        return max(0.0, (time.monotonic() - self._last_spoke_at) * 1000.0)

    def update_config(
        self,
        voice: Optional[str] = None,
        rate: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ) -> None:
        if voice and voice != self.voice:
            self.voice = voice
        if rate and rate != self.rate:
            self.rate = rate
            with self._pcm_cache_lock:
                self._pcm_cache.clear()
        if proxy_url is not None:
            self.proxy_url = proxy_url

    @staticmethod
    def sample_text_for_voice(voice: str) -> str:
        v = (voice or "").lower()
        if v.startswith("en-"):
            return "Hello, I am Skydive, your desktop assistant."
        if v.startswith("ja-"):
            return "こんにちは、デスクトップアシスタントです。"
        if v.startswith("zh-hk"):
            return "你好，我係你嘅桌面語音助手。"
        return "你好，我是你的桌面语音助手。"

    @property
    def is_previewing(self) -> bool:
        return self._preview_active

    def preview_voice_async(
        self,
        voice: str,
        rate: str = "+6%",
        on_status: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        """线程安全试听指定音色与语速（零共享状态竞态，绝不篡改主静音/主音色，全程上报 loading/playing/done/error）。"""
        target_voice = (voice or self.voice or "zh-CN-XiaoxiaoNeural").strip()
        target_rate = (rate or self.rate or "+6%").strip()
        sample = self.sample_text_for_voice(target_voice)

        self._preview_seq += 1
        my_seq = self._preview_seq
        self._preview_active = True
        self._stop_evt.set()

        def _notify(st: str, msg: str = "") -> None:
            if on_status is not None and my_seq == self._preview_seq:
                try:
                    on_status(st, msg)
                except Exception:
                    pass

        prev = self._worker
        if prev is not None and prev.is_alive() and prev is not threading.current_thread():
            prev.join(timeout=0.35)
        self._stop_evt.clear()

        def _run() -> None:
            try:
                _notify("loading", "正在合成试听语音…")
                self._speak_worker(
                    sample,
                    voice_override=target_voice,
                    rate_override=target_rate,
                    ignore_mute=True,
                    on_status=_notify,
                )
            finally:
                if my_seq == self._preview_seq:
                    self._preview_active = False
                    _notify("done", "")

        self._worker = threading.Thread(target=_run, daemon=True, name="tts_preview")
        self._worker.start()

    def stop_preview(self) -> None:
        self._preview_seq += 1
        self._preview_active = False
        self.stop()

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._muted:
            self.stop()

    def _set_speaking(self, active: bool) -> None:
        changed = self._speaking != active
        self._speaking = active
        if not active:
            if changed:
                self._last_spoke_at = time.monotonic()
            if self.on_level:
                try:
                    self.on_level(0.0)
                except Exception:
                    pass
        if changed and self.on_speaking_changed:
            try:
                self.on_speaking_changed(active)
            except Exception:
                pass

    def stop(self, *, clear_echo_tail: bool = False) -> None:
        """毫秒级打断当前语音播报（clear_echo_tail=True 供用户 Barge-In 抢话时立刻放行麦克风继续收音）。"""
        self._stop_evt.set()
        self.close_live_stream()
        self._set_speaking(False)
        if clear_echo_tail:
            self._last_spoke_at = 0.0

    def speak_async(self, text: str) -> None:
        """异步播报文本（自动打断上一句未说完的话；静音时直接跳过）。"""
        cleaned = (text or "").strip()
        if not cleaned or self._muted:
            return
        self._last_spoken_text = cleaned
        self._stop_evt.set()
        prev = self._worker
        if prev is not None and prev.is_alive() and prev is not threading.current_thread():
            prev.join(timeout=0.25)
        self._stop_evt.clear()
        self._worker = threading.Thread(target=self._speak_worker, args=(cleaned,), daemon=True)
        self._worker.start()

    @staticmethod
    def _split_first_clause(text: str) -> Tuple[str, str]:
        """长句按首个自然标点切分，首段先合成先发声，降低首字语音反馈延迟。"""
        s = text.strip()
        if len(s) <= 22:
            return s, ""
        m = re.search(r"[，。！？；,.!?;]", s[8:34])
        if m:
            cut = 8 + m.end()
            head = s[:cut].strip()
            tail = s[cut:].strip()
            if head and len(tail) >= 4:
                return head, tail
        return s, ""

    def _get_cached_pcm(self, text: str, *, voice: Optional[str] = None, rate: Optional[str] = None) -> Optional[bytes]:
        if len(text) > 36:
            return None
        key = (voice or self.voice, rate or self.rate, text)
        with self._pcm_cache_lock:
            val = self._pcm_cache.get(key)
            if val is not None:
                self._pcm_cache.move_to_end(key)
            return val

    def _put_cached_pcm(
        self,
        text: str,
        pcm_bytes: bytes,
        *,
        voice: Optional[str] = None,
        rate: Optional[str] = None,
    ) -> None:
        if len(text) > 36 or not pcm_bytes:
            return
        key = (voice or self.voice, rate or self.rate, text)
        with self._pcm_cache_lock:
            self._pcm_cache[key] = pcm_bytes
            self._pcm_cache.move_to_end(key)
            while len(self._pcm_cache) > 48:
                self._pcm_cache.popitem(last=False)

    def _speak_worker(
        self,
        text: str,
        *,
        voice_override: Optional[str] = None,
        rate_override: Optional[str] = None,
        ignore_mute: bool = False,
        on_status: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        eff_voice = (voice_override or self.voice or "zh-CN-XiaoxiaoNeural").strip()
        eff_rate = (rate_override or self.rate or "+6%").strip()

        def _blocked() -> bool:
            return self._stop_evt.is_set() or (self._muted and not ignore_mute)

        with self._speak_lock:
            if _blocked():
                return
            try:
                cached = self._get_cached_pcm(text, voice=eff_voice, rate=eff_rate)
                if cached is not None:
                    if on_status:
                        on_status("playing", "")
                    self._play_pcm24k_bytes(cached, ignore_mute=ignore_mute)
                    return

                head, tail = self._split_first_clause(text)
                if tail:
                    tail_box: list[Optional[bytes]] = [None]
                    tail_evt = threading.Event()

                    def _bg_tail() -> None:
                        try:
                            if not _blocked():
                                tail_box[0] = self._synthesize_edge_tts_with_retry(
                                    tail, voice=eff_voice, rate=eff_rate, ignore_mute=ignore_mute, timeout_sec=7.5
                                )
                        except Exception:
                            tail_box[0] = None
                        finally:
                            tail_evt.set()

                    threading.Thread(target=_bg_tail, daemon=True).start()
                    mp3_head = self._synthesize_edge_tts_with_retry(
                        head, voice=eff_voice, rate=eff_rate, ignore_mute=ignore_mute, timeout_sec=6.5
                    )
                    if _blocked() or not mp3_head:
                        return
                    if on_status:
                        on_status("playing", "")
                    self._play_mp3_bytes(mp3_head, cache_text=head, voice=eff_voice, rate=eff_rate, ignore_mute=ignore_mute)
                    if not _blocked():
                        tail_evt.wait(timeout=7.0)
                        if tail_box[0] and not _blocked():
                            self._play_mp3_bytes(tail_box[0], voice=eff_voice, rate=eff_rate, ignore_mute=ignore_mute)
                    return

                mp3_bytes = self._synthesize_edge_tts_with_retry(
                    text, voice=eff_voice, rate=eff_rate, ignore_mute=ignore_mute, timeout_sec=7.0
                )
                if _blocked() or not mp3_bytes:
                    return
                if on_status:
                    on_status("playing", "")
                self._play_mp3_bytes(mp3_bytes, cache_text=text, voice=eff_voice, rate=eff_rate, ignore_mute=ignore_mute)
            except Exception as exc:
                if on_status:
                    on_status("fallback", f"在线神经语音暂不可达（{str(exc)[:60]}），已切本机语音试听")
                if not _blocked():
                    self._fallback_sapi_speak(text, ignore_mute=ignore_mute)
            finally:
                self._set_speaking(False)

    def _synthesize_edge_tts_with_retry(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        rate: Optional[str] = None,
        ignore_mute: bool = False,
        timeout_sec: float = 7.0,
    ) -> bytes:
        """带 1 次瞬断重试的神经语音合成（杜绝 3s 抖动误跌入机械 SAPI）。"""
        last_err: Optional[Exception] = None
        for attempt in range(2):
            if self._stop_evt.is_set() or (self._muted and not ignore_mute):
                return b""
            try:
                data = self._synthesize_edge_tts(
                    text,
                    voice=voice,
                    rate=rate,
                    ignore_mute=ignore_mute,
                    timeout_sec=timeout_sec if attempt == 0 else timeout_sec + 2.0,
                )
                if data:
                    return data
            except Exception as e:
                last_err = e
                if attempt == 0 and not self._stop_evt.is_set() and (ignore_mute or not self._muted):
                    time.sleep(0.18)
        if last_err is not None:
            raise last_err
        return b""

    def _synthesize_edge_tts(
        self,
        text: str,
        *,
        voice: Optional[str] = None,
        rate: Optional[str] = None,
        ignore_mute: bool = False,
        timeout_sec: float = 7.0,
    ) -> bytes:
        import edge_tts  # type: ignore

        eff_voice = (voice or self.voice or "zh-CN-XiaoxiaoNeural").strip()
        eff_rate = (rate or self.rate or "+6%").strip()

        async def _gen() -> bytes:
            kwargs = {"text": text, "voice": eff_voice, "rate": eff_rate}
            if self.proxy_url.strip().lower().startswith(("http://", "https://")):
                kwargs["proxy"] = self.proxy_url.strip()
            comm = edge_tts.Communicate(**kwargs)
            chunks: list[bytes] = []
            async for chunk in comm.stream():
                if self._stop_evt.is_set() or (self._muted and not ignore_mute):
                    return b""
                if chunk.get("type") == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        async def _run_bounded() -> bytes:
            return await asyncio.wait_for(_gen(), timeout=max(4.0, float(timeout_sec)))

        return asyncio.run(_run_bounded())

    def _play_mp3_bytes(
        self,
        mp3_bytes: bytes,
        *,
        cache_text: str = "",
        voice: Optional[str] = None,
        rate: Optional[str] = None,
        ignore_mute: bool = False,
    ) -> None:
        import miniaudio  # type: ignore

        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=24000,
        )
        raw_pcm = bytes(decoded.samples)
        if not raw_pcm:
            return
        if cache_text:
            self._put_cached_pcm(cache_text, raw_pcm, voice=voice, rate=rate)
        self._play_pcm24k_bytes(raw_pcm, ignore_mute=ignore_mute)

    def _play_pcm24k_bytes(self, raw_pcm: bytes, *, ignore_mute: bool = False) -> None:
        import numpy as np  # type: ignore
        import sounddevice as sd  # type: ignore

        pcm = np.frombuffer(raw_pcm, dtype=np.int16)
        if pcm.size == 0:
            return

        self._set_speaking(True)
        chunk_samples = 720  # 30ms @ 24kHz（更细腻实时驱动墨雾球随声音响度变大变小）
        with sd.OutputStream(samplerate=24000, channels=1, dtype="int16") as stream:
            for pos in range(0, pcm.size, chunk_samples):
                if self._stop_evt.is_set() or (self._muted and not ignore_mute):
                    break
                seg = pcm[pos : pos + chunk_samples]
                if self.on_level and seg.size > 0:
                    rms = float(np.sqrt(np.mean(seg.astype(np.float32) ** 2))) / 32768.0
                    level = min(1.0, (rms * 5.6) ** 0.78) if rms > 0.004 else 0.0
                    try:
                        self.on_level(level)
                    except Exception:
                        pass
                stream.write(seg.reshape(-1, 1))

    def _fallback_sapi_speak(self, text: str, *, ignore_mute: bool = False) -> None:
        try:
            import comtypes  # type: ignore
            import comtypes.client  # type: ignore

            comtypes.CoInitialize()
            try:
                sp = comtypes.client.CreateObject("SAPI.SpVoice")
                self._set_speaking(True)
                sp.Speak(text, 1)  # SVSFlagsAsync
                while not sp.WaitUntilDone(50):
                    if self._stop_evt.is_set() or (self._muted and not ignore_mute):
                        sp.Speak("", 2)  # SVSFPurgeBeforeSpeak
                        break
            finally:
                comtypes.CoUninitialize()
        except Exception:
            pass

    # ── Gemini Live API 原生 24kHz PCM16 流式播报接口 ─────────────────────

    def play_pcm24k_chunk(self, pcm_bytes: bytes) -> None:
        """供 Gemini Live WebSocket 直接推送 24kHz 单声道 int16 音频帧。"""
        if self._muted or not pcm_bytes:
            return
        import numpy as np  # type: ignore
        import sounddevice as sd  # type: ignore

        arr = np.frombuffer(pcm_bytes, dtype=np.int16)
        if arr.size == 0:
            return
        with self._live_lock:
            if self._muted:
                return
            if self._live_stream is None:
                self._live_stream = sd.OutputStream(samplerate=24000, channels=1, dtype="int16")
                self._live_stream.start()
            self._set_speaking(True)
            if self.on_level:
                rms = float(np.sqrt(np.mean(arr.astype(np.float32) ** 2))) / 32768.0
                level = min(1.0, (rms * 5.6) ** 0.78) if rms > 0.004 else 0.0
                try:
                    self.on_level(level)
                except Exception:
                    pass
            try:
                self._live_stream.write(arr.reshape(-1, 1))
                self._last_spoke_at = time.monotonic()
            except Exception:
                self.close_live_stream()

    def mark_live_turn_done(self) -> None:
        self._set_speaking(False)

    def close_live_stream(self) -> None:
        with self._live_lock:
            if self._live_stream is not None:
                try:
                    self._live_stream.abort()
                    self._live_stream.close()
                except Exception:
                    pass
                self._live_stream = None
