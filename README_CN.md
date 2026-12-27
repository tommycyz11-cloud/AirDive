<div align="center">

# AirDive

**语音优先的 Windows 桌面视觉操控助手**  
*单色墨雾悬浮球 · iOS 26 液态玻璃界面 · 20ms 本地 CPU 语音 · 8 大视觉模型自带 Key · 100% 开源*

[English](README.md) | [简体中文](README_CN.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-111111.svg)](LICENSE)
[![Platform: Windows 10/11](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-111111.svg)](https://github.com/tommycyz11-cloud/AirDive/releases)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-111111.svg)](requirements.txt)
[![Build Windows EXE](https://github.com/tommycyz11-cloud/AirDive/actions/workflows/release-windows.yml/badge.svg)](https://github.com/tommycyz11-cloud/AirDive/actions/workflows/release-windows.yml)

<br/>

<img src="app/assets/airdive_demo.webp" alt="AirDive — 实时功能预览（语音桌面操控、右键框选细读、8 大视觉模型、流程图日志）" width="840" />

<sub><i>实时预览：语音优先桌面操控 · 右键 1:1 框选重点细读 · 8 大视觉模型自带 Key · 可视化任务流程图日志</i></sub>

</div>

---

**AirDive** 是一款受 OpenAI Skydive 启发、100% 纯前台视觉操控的开源 Windows 桌面智能体。它像一团极简单色墨雾球静静悬浮在笔记本摄像头正下方，通过 DPI V2 全屏视觉感知 + 独立 UIA 子进程 + WinRT OCR 读懂任意软件界面，用本地 20ms CPU 语音随时听懂你的指令与中途打断，并以解耦 AI 光标和安全护栏替你精准完成桌面操作。

---

## 核心特性

- **极简悬浮单色墨雾球**
  - 默认停靠屏幕正上方居中（紧贴摄像头下方）；单击开关麦克风、长按滑出灵动岛打字窗、右键打开快捷菜单；任务中止或暂停时，圆球右下角自动浮现极简 **`▶` 继续**圆钮一键无缝续跑。
  - 支持音量响度物理缩放与躁动反馈、底部精确贴字胶囊（思考闪烁 / 翻转沙漏 / 极简 `已就绪（模型名）`），以及仅顶部横条可拖动的苹果风文字回答大框。
- **右键圆球「框选屏幕区域」重点细读**
  - 右键墨雾球 → **框选屏幕区域**，全屏柔暗挖空框出任意文字、报错、图表或按钮。
  - 自动截取 **1:1 物理 DPI 无损高清特写** 与全屏上下文同步送给视觉模型（语音 0ms 跳过盲文本路由直通多模态），自动猜准你是想让它解读/翻译/排错，还是直接操作框内控件。
- **20ms 本地 CPU 语音 + 随时插话打断**
  - 集成离线 `SenseVoice-Small int8`（`sherpa-onnx`）：平时静默 0 音频 Token，边说边显实时字幕、50ms 本地硬急停、非回声 TTS 抢话打断，以及开口瞬间后台预抓屏感知。
- **原生接入 8 大国内外视觉模型（BYOK 自带 Key）**
  - 完整支持 **Google Gemini**（原生 REST）、**Anthropic Claude**（原生 `/v1/messages`）、**OpenAI**、**腾讯混元**、**通义千问 Qwen-VL**、**Kimi（月之暗面，原生适配 K3 `reasoning_effort="low"` 与空回自动抢救）**、**DeepSeek**，以及任意 **自定义 OpenAI 兼容接口**（Ollama / vLLM / OpenRouter）。
  - 自动拉取接口全部实时模型列表、按服务商隔离专属提示词与温度，并按服务商记录本地 Token 消耗账本。
- **iOS 26 液态玻璃 5 页控制中心（中英双语实时切换）**
  - 60 FPS 液态玻璃平滑指示器、全界面自由自定义背景/前景/强调色、多音色在线试听、Token 消耗统计，以及**可视化任务流程图日志**（每步内嵌可点击缩略图直通高清灯箱）。
  - 内置 3 屏交互式 Win11 首次启动新手动画引导。
- **纯前台安全护栏与极致操作精度**
  - **解耦 AI 光标**：带逐点渐隐拖尾与光学点击圆环，AI 滑行与点击时你的真实鼠标原地不动。
  - **独立钩子安全守卫**：真人移动鼠标 `>= 6px` 或敲键盘立即让权暂停；双击 `Esc` 或 `Ctrl+Alt+Esc` 毫秒级急停并释放所有修饰键。
  - **全屏敏感窗口门禁**（防密码管理器/网银截屏泄露）、**视频播/停 230ms 物理静帧探针**（杜绝空格暂停后再点一次误恢复播放）、**画图 50 格细网 + 1:1 绝对正圆绘制与坐标锚点记忆**。

---

## 快速开始

### 方式一：直接下载 Windows `.exe` 安装包或免安装便携版（推荐普通用户，免装 Python）

前往右侧 [**Releases 发布页**](https://github.com/tommycyz11-cloud/AirDive/releases) 任选其一：

- **一键安装版（推荐）**：下载 **`AirDive-vX.Y.Z-Windows-x64-Setup.exe`**，双击一键安装（无需管理员权限，自动创建桌面快捷方式与开始菜单图标），安装后直接进入 3 屏交互式 Win11 新手引导。
- **免安装便携版**：下载 **`AirDive-vX.Y.Z-Windows-x64-portable.zip`**，解压到任意文件夹后双击 **`AirDive.exe`** 即可运行。

随后选择界面语言并填入任意一家支持模型的 API Key 即可开始使用。

> **关于 Windows SmartScreen 提示**：本项目的 `.exe` 由 GitHub Actions 从公开源码全透明自动构建，因个人开源项目未购买商业 EV 代码签名证书，首次运行可能弹出“未知发布者”提示；可核对 `SHA256SUMS.txt` 后点击 **更多信息 → 仍要运行**，或直接使用下方方式二从 Python 源码运行。

### 方式二：从 Python 源码运行（Windows 10 / 11，Python 3.10+）

```powershell
git clone https://github.com/tommycyz11-cloud/AirDive.git
cd AirDive
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 启动客户端（无黑框可用 pythonw 启动客户端.pyw）
python app/main.py
```

运行全量回归测试：

```powershell
python -W error::SyntaxWarning -m compileall -q app tests
python tests/test_day3_perception.py
python tests/test_day6_7_agent.py
```

---

## 支持的视觉模型一览

| 服务商 | 接口协议 | 推荐最强 | 推荐高性价比 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **Google Gemini** | Google 原生 REST | `gemini-3.6-flash` | `gemini-3.6-flash` | 实测响应最快（~1.3s/步），支持 SOCKS5/HTTP 代理 |
| **Anthropic Claude** | 原生 `/v1/messages` | `claude-sonnet-5-6` | `claude-haiku-5-5` | 空间视觉理解与 Computer Use 精准度顶尖 |
| **OpenAI** | 官方接口 | `gpt-6.1-terra` | `gpt-6-luna` | 自动适配 `max_completion_tokens` |
| **腾讯混元** | OpenAI 兼容 | `hy4.1-flash` | `hy4.1-flash` | 国内直连，Computer Use 专训 |
| **通义千问 Qwen-VL** | OpenAI 兼容 | `qwen3-vl-plus` | `qwen3-vl-flash` | 国内直连，中文界面与密集文字坐标极准 |
| **Kimi（月之暗面）** | OpenAI 兼容 | `kimi-k3.1-pro-highspeed` | `kimi-k3` | 国内直连，原生适配 K3 低思考与空回抢救 |
| **DeepSeek** | OpenAI 兼容 | `deepseek-flash` | `deepseek-flash` | 国内直连，隔离短思考提示词（`temperature=0.0`），成本极低 |
| **自定义 / 本地模型** | OpenAI 兼容 | 任意视觉模型 | Ollama / vLLM / OpenRouter | 自动拉取 `/models` 列表 |

---

## 安全与隐私承诺

- 所有 API Key 仅保存在本机 `config/model_config.json`（已被 `.gitignore` 屏蔽），绝不上传任何第三方服务器；
- 真人随时接管鼠标（`>= 6px`）即自动暂停，双击 `Esc` 或 `Ctrl+Alt+Esc` 立即急停；
- 详见 [SECURITY.md](SECURITY.md)。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
