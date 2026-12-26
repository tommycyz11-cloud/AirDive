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
import threading
import time
from typing import Callable, Optional

TTS_VOICE_PRESETS = {
    "zh-CN-XiaoxiaoNeural": "晓晓（自然亲切女声 · 推荐）",
    "zh-CN-XiaoyiNeural": "晓伊（活泼柔和女声）",
    "zh-CN-YunxiNeural": "云希（清朗自然男声）",
    "zh-CN-YunjianNeural": "云健（沉稳播音男声）",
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
        self._echo_tail_sec: float = 0.60
        self._worker: Optional[threading.Thread] = None
        self._live_stream = None
        self._live_lock = threading.Lock()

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

    def update_config(self, voice: Optional[str] = None, proxy_url: Optional[str] = None) -> None:
        if voice:
            self.voice = voice
        if proxy_url is not None:
            self.proxy_url = proxy_url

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

    def _speak_worker(self, text: str) -> None:
        with self._speak_lock:
            if self._stop_evt.is_set() or self._muted:
                return
            try:
                mp3_bytes = self._synthesize_edge_tts(text)
                if self._stop_evt.is_set() or self._muted or not mp3_bytes:
                    return
                self._play_mp3_bytes(mp3_bytes)
            except Exception:
                if not self._stop_evt.is_set() and not self._muted:
                    self._fallback_sapi_speak(text)
            finally:
                self._set_speaking(False)

    def _synthesize_edge_tts(self, text: str) -> bytes:
        import edge_tts  # type: ignore

        async def _gen() -> bytes:
            kwargs = {"text": text, "voice": self.voice, "rate": self.rate}
            # edge-tts 底层为 aiohttp，仅传 http:// 代理（Netch TUN 直连即可）
            if self.proxy_url.strip().lower().startswith(("http://", "https://")):
                kwargs["proxy"] = self.proxy_url.strip()
            comm = edge_tts.Communicate(**kwargs)
            chunks: list[bytes] = []
            async for chunk in comm.stream():
                if self._stop_evt.is_set() or self._muted:
                    return b""
                if chunk.get("type") == "audio":
                    chunks.append(chunk["data"])
            return b"".join(chunks)

        return asyncio.run(_gen())

    def _play_mp3_bytes(self, mp3_bytes: bytes) -> None:
        import miniaudio  # type: ignore
        import numpy as np  # type: ignore
        import sounddevice as sd  # type: ignore

        decoded = miniaudio.decode(
            mp3_bytes,
            output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1,
            sample_rate=24000,
        )
        pcm = np.frombuffer(decoded.samples, dtype=np.int16)
        if pcm.size == 0:
            return

        self._set_speaking(True)
        chunk_samples = 960  # 40ms @ 24kHz
        with sd.OutputStream(samplerate=24000, channels=1, dtype="int16") as stream:
            for pos in range(0, pcm.size, chunk_samples):
                if self._stop_evt.is_set() or self._muted:
                    break
                seg = pcm[pos : pos + chunk_samples]
                if self.on_level and seg.size > 0:
                    rms = float(np.sqrt(np.mean(seg.astype(np.float32) ** 2))) / 32768.0
                    level = min(1.0, rms * 4.5)
                    try:
                        self.on_level(level)
                    except Exception:
                        pass
                stream.write(seg.reshape(-1, 1))

    def _fallback_sapi_speak(self, text: str) -> None:
        try:
            import comtypes  # type: ignore
            import comtypes.client  # type: ignore

            comtypes.CoInitialize()
            try:
                sp = comtypes.client.CreateObject("SAPI.SpVoice")
                self._set_speaking(True)
                sp.Speak(text, 1)  # SVSFlagsAsync
                while not sp.WaitUntilDone(50):
                    if self._stop_evt.is_set() or self._muted:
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
                try:
                    self.on_level(min(1.0, rms * 4.5))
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
