## 实时语音翻译 v0.1.0（首个公开版本）

### 下载
- **轻量安装器**：`RT.Voice.Translator_0.1.0_x64-setup.exe`（约 2 MB，仅程序壳）
- 首次启动会出现「安装必需组件」向导，自动下载引擎 / llama.cpp 运行库 / TTS 分卷（本 Release）与公开模型（HuggingFace 上游，优先 hf-mirror 镜像），约 15 GB，逐个 SHA256 校验、支持断点续传；也支持直接选择已有的完整组件目录。

### 主要功能
- 本地实时同声传译：Silero VAD + faster-whisper large-v3-turbo（CUDA / 自动降级 CPU）
- 本地 llama.cpp 翻译（Hy-MT3 7B + StreamRevise 1.8B 同传），支持术语表 / 上下文 / 云 API / Ollama 切换
- TTS 播报：Kokoro-82M + Windows OneCore 多音色 + SAPI 兜底，支持按说话人分音色
- CAM++ 说话人分离、TXT/SRT 录制导出
- 会议纪要：本地 llama.cpp + Qwen2.5-7B 生成四小节 Markdown（录制停止后自动生成）
- Tauri 2 原生窗口：系统托盘（显示、暂停/继续翻译、打开录制目录、退出）、单实例、窗口记忆
- 首次安装向导：一键下载安装缺失组件

### 组件资产（首次运行向导自动使用）
本 Release 只保留自托管分卷（约 3.2 GB）：
- `engine-01.zip` / `engine-02.zip` — Python 引擎 + CUDA 运行库
- `runtime-01.zip` — llama.cpp（CUDA 13.5）
- `tts-01.zip` — Kokoro 音色 + CAM++ 说话人模型

公开模型由向导直接从 HuggingFace 下载（优先 hf-mirror.com 镜像，官方源回退）：
- Whisper large-v3-turbo — `deepdml/faster-whisper-large-v3-turbo-ct2`
- Hy-MT3 7B — `tencent/Hy-MT3-7B-GGUF`
- Hy-MT3 1.8B StreamRevise — `febilly/Hy-MT3-1.8B-StreamRevise-GGUF`
- Qwen2.5 7B Instruct — `bartowski/Qwen2.5-7B-Instruct-GGUF`

### 本版修复
- 修复组件尚未下载完向导就自动关闭的问题（引擎先就绪不再关闭向导）；进度在重开界面/关闭弹窗后保持显示
- 新增「设置 → 组件完整性」：随时查看 7 个组件安装状态、重新检测、继续安装缺失项、手动选择已有组件目录

### 系统要求
- Windows 10 / 11 x64，WebView2 Runtime
- 首次安装需要联网（约 15 GB 下载）
- 推荐 NVIDIA 显卡 8 GB 显存（RTX 4060 Ti 实测）；无独显自动降级 CPU

### 说明
- 第三方模型与 CUDA 运行库版权归各自发布方所有，使用请遵循上游许可。
- 仓库源码：https://github.com/cainiao1907/rt-voice-translator
