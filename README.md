<div align="center">

# AirDive

**Voice-First Visual Desktop Agent for Windows**  
*Monochrome Ink-Mist Orb · iOS 26 Liquid Glass UI · 20ms Local CPU Voice · 8 Vision Models (BYOK) · 100% Open Source*

[English](README.md) | [简体中文](README_CN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-111111.svg)](LICENSE)
[![Platform: Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-111111.svg)](https://github.com/tommycyz11-cloud/AirDive/releases)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-111111.svg)](requirements.txt)
[![Build Windows EXE](https://github.com/tommycyz11-cloud/AirDive/actions/workflows/release-windows.yml/badge.svg)](https://github.com/tommycyz11-cloud/AirDive/actions/workflows/release-windows.yml)

<br/>

<img src="app/assets/airdive_demo.webp" alt="AirDive — Live Interactive Preview (Voice Control, Region Spotlight, 8 Vision Providers, Flowchart Logs)" width="840" />

<sub><i>Live preview: Voice-first desktop execution · Right-click 1:1 Screen Region Spotlight · 8 Vision Providers (BYOK) · Visual Flowchart Logs</i></sub>

</div>

---

**AirDive** is an open-source, pure-foreground Windows GUI desktop agent inspired by OpenAI Skydive. It floats as a minimalist monochrome ink-mist orb right below your webcam, sees your screen through DPI-accurate visual perception + Windows UIA + WinRT OCR, hears you locally in ~20ms on CPU, and operates any desktop application with a decoupled AI cursor and instant human-takeover safety guardrails.

---

## Highlights

- **Minimalist Floating Ink-Mist Orb**
  - Floats cleanly top-center below your laptop webcam; single-click toggles microphone, long-press expands a Dynamic-Island typing drawer, right-click opens quick actions, and a bottom-right **Continue (`▶`)** button appears whenever a task is stopped or paused.
  - Real-time physical loudness & speaking animation, minimal centered status pill (`Thinking...`, animated flipping hourglass, `Ready (model)`), and a draggable Apple-grabber answer card.
- **Right-Click Screen Region Spotlight**
  - Right-click the orb → **Select Screen Region** to drag a crisp spotlight cutout anywhere on screen.
  - Sends a 1:1 native-DPI lossless crop alongside full-screen context directly to your vision model (0ms bypass of text-only voice routing), automatically inferring whether to explain/translate/debug in an answer card or click/act inside the boxed region.
- **20ms Local CPU Voice & True Barge-In**
  - Powered by local `SenseVoice-Small int8` (`sherpa-onnx`): zero audio token cost while idle, live caption preview under the orb, 50ms local hard-stop (`"stop"` / `"停"`), non-echo TTS interruption, and speech-start pre-capture perception.
- **8 Flagship Vision Providers (BYOK — Bring Your Own Key)**
  - Native protocol support for **Google Gemini** (`generateContent`), **Anthropic Claude** (`/v1/messages`), **OpenAI**, **Tencent Hunyuan**, **Alibaba Qwen-VL**, **Moonshot Kimi** (including K3 `reasoning_effort="low"`), **DeepSeek**, and **Custom OpenAI-Compatible** endpoints (Ollama / vLLM / OpenRouter).
  - Auto-fetches live model lists from each endpoint, isolates per-provider prompts & temperatures, and tracks per-provider token consumption locally.
- **Apple-Grade 5-Page Control Center (ZH / EN Bilingual)**
  - iOS 26 Liquid Glass sliding navigation & segmented controls, fully custom background/foreground/accent theme colors, neural voice timbre live preview, token ledger, and **Visual Flowchart Logs** with clickable step thumbnails and high-res screenshot lightbox.
  - First-launch 3-screen interactive Win11 onboarding wizard.
- **Pure Foreground Safety & Precision**
  - Decoupled AI cursor with per-point fading trail & optical click ring — your physical mouse stays where you left it.
  - Isolated Win32 hook subprocess: moving your mouse `>= 6px` or typing immediately yields control; double-tap `Esc` or `Ctrl+Alt+Esc` triggers instant emergency stop.
  - Sensitive window guard (blocks capture if password managers/banking windows are visible), media pause 230ms frozen-frame verification (no double-click unpause), and 1:1 aspect-corrected drawing primitives (`circles`, `rects`, Catmull-Rom `draw_strokes` + 50-unit fine grid).

---

## Quick Start

### Option 1: Windows `.exe` Installer or Portable ZIP (Recommended, No Python Required)

Go to [**Releases**](https://github.com/tommycyz11-cloud/AirDive/releases) and pick either:

- **One-Click Installer (Recommended)**: Download **`AirDive-vX.Y.Z-Windows-x64-Setup.exe`**, run it (no admin prompt required), and launch **AirDive** straight into the 3-step Win11 interactive onboarding wizard.
- **Portable ZIP (No Install)**: Download **`AirDive-vX.Y.Z-Windows-x64-portable.zip`**, extract anywhere, and double-click **`AirDive.exe`**.

Then pick your language and enter an API key for any supported provider.

> **Note on Windows SmartScreen**: Official releases are built transparently by GitHub Actions without a commercial EV code-signing certificate. Verify `SHA256SUMS.txt` and click **More info → Run anyway**, or run directly from source below.

### Option 2: Run from Python Source (Windows 10 / 11, Python 3.10+)

```powershell
git clone https://github.com/tommycyz11-cloud/AirDive.git
cd AirDive
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Launch AirDive (console-free .pyw or standard python)
python app/main.py
```

Run automated checks:

```powershell
python -W error::SyntaxWarning -m compileall -q app tests
python tests/test_day3_perception.py
python tests/test_day6_7_agent.py
```

---

## Supported Vision Models (BYOK)

| Provider | Protocol | Recommended Best | Recommended Value | Notes |
| :--- | :--- | :--- | :--- | :--- |
| **Google Gemini** | Native REST (`/v1beta`) | `gemini-3.6-flash` | `gemini-3.6-flash` | Fastest GUI grounding (~1.3s/step), supports SOCKS5/HTTP proxy |
| **Anthropic Claude** | Native REST (`/v1/messages`) | `claude-sonnet-5-6` | `claude-haiku-5-5` | Top spatial & Computer Use accuracy |
| **OpenAI** | Official `/v1/chat/completions` | `gpt-6.1-terra` | `gpt-6-luna` | Auto-adapts `max_completion_tokens` |
| **Tencent Hunyuan** | OpenAI-Compatible | `hy4.1-flash` | `hy4.1-flash` | Computer-Use tuned, direct CN access |
| **Alibaba Qwen-VL** | OpenAI-Compatible | `qwen3-vl-plus` | `qwen3-vl-flash` | Strong Chinese UI & dense text grounding |
| **Moonshot Kimi** | OpenAI-Compatible | `kimi-k3.1-pro-highspeed` | `kimi-k3` | Native K3 `reasoning_effort="low"` + empty-content auto-rescue |
| **DeepSeek** | OpenAI-Compatible | `deepseek-flash` | `deepseek-flash` | Isolated concise prompt (`temperature=0.0`), ultra-low cost |
| **Custom / Local** | OpenAI-Compatible | Any vision model | Ollama / vLLM / OpenRouter | Auto-fetches `/models` |

---

## Architecture Overview

```text
app/
├── main.py                       # App controller, tray, DPI V2 init & frozen worker dispatch
├── core/dpi.py                   # Per-Monitor DPI Awareness V2 & virtual desktop math
├── perception/
│   ├── capture.py                # DXGI / Win32 GDI capture + multi-monitor sensitive window guard
│   ├── uia_worker.py             # Isolated UIA subprocess with hard-timeout kill & circuit breaker
│   ├── ocr_winrt.py              # Native Windows WinRT OCR with CJK space normalization
│   ├── fusion.py                 # UIA+OCR IoU fusion, 0..1000 SoM grid & 50-unit drawing subgrid
│   └── settle.py                 # Adaptive UI settle & video motion detection
├── agent/
│   ├── model_client.py           # Unified zero-SDK client (Gemini/Claude/OpenAI + SOCKS5 Keep-Alive)
│   ├── orchestrator.py           # Observe → Think → Gate → Act → Settle → Verify → Trace loop
│   ├── verifier.py               # OS semantic verifier, media freeze probe & canvas ink check
│   ├── evidence_gate.py          # Pre-action evidence checks & dead-zone ban protection
│   ├── risk_gate.py              # Dual-layer high-risk action evaluation
│   ├── state_machine.py          # Single-use high-risk lock & ping-pong cycle breaker
│   ├── visual_critic.py          # On-stall visual critic (DONE / TRY_ALT / ZOOM / ASK_USER)
│   └── computer_memory.py        # Cross-task fact ledger & on-demand step/image recall
├── execution/
│   ├── win32_input.py            # Pure SendInput primitives, decoupled AI cursor & Catmull-Rom drawing
│   ├── typing_engine.py          # Atomic UTF-16 & clipboard typing
│   └── safety_hook_worker.py     # Isolated low-level hook process (6px human yield & double-Esc stop)
├── voice/
│   ├── sensevoice_asr.py         # Local CPU SenseVoice-Small int8 (~20ms) & context homophone repair
│   ├── voice_session.py          # VAD, non-echo barge-in, focus-region bypass & Edge-TTS neural voice
│   └── gemini_live.py            # Optional Gemini Live WebSocket duplex audio
├── trace/
│   ├── logger.py                 # JSONL step tracing & HTML report export
│   └── usage_tracker.py          # Per-provider token ledger & visual flowchart parser
└── ui/
    ├── orb_widget.py             # Monochrome Ink-Mist Orb, status pill & draggable answer card
    ├── region_selector.py        # Full-screen spotlight region selector & 1:1 DPI crop
    ├── hud_overlay.py            # Multi-monitor click-through HUD, fading cursor trail & screen halo
    ├── settings_dialog.py        # 5-page iOS 26 Liquid Glass Control Center
    ├── animated_icons.py         # Liquid Glass sliding tracks & 60 FPS animated vector buttons
    └── onboarding.py             # 3-screen interactive Win11 onboarding wizard
```

---

## Security & Privacy

- API keys are stored **only locally** in `config/model_config.json` (git-ignored).
- Moving your mouse `>= 6px` pauses AirDive immediately; double-tapping `Esc` or pressing `Ctrl+Alt+Esc` stops everything immediately.
- See [SECURITY.md](SECURITY.md) for full details.

## License

Released under the [MIT License](LICENSE).
