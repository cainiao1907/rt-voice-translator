# 实时语音翻译 · RT Voice Translator

面向 Windows 的**本地实时语音翻译（同声传译）桌面客户端**：采集声卡 / 系统声音 → VAD 断句 → Whisper 识别 → 本地大模型翻译 → 语音合成播报，同时提供实时字幕、录制与双语字幕导出、会议纪要生成。数据全程留在本机，不需要上传云端。

界面采用 Apple 极简风格，使用 **Tauri 2（Rust 壳 + WebView2 前端）+ Python 引擎（PyInstaller 侧车）** 架构；翻译与会议纪要默认由本地 **llama.cpp** 推理（不再依赖 Ollama）。

![设置界面](docs/images/preview-settings.png)

## 特性

- **实时同声传译**：流式 VAD 断句 + faster-whisper `large-v3-turbo`（CUDA 或自动降级 CPU）；按句显示原文/译文/耗时卡片。
- **本地翻译（llama.cpp）**：主翻译模型 `Hy-MT3-7B`（Q4_K_M）+ 同传增量小模型 `StreamRevise-1.8B`；支持普通翻译与同声传译、术语表保护、上下文提示；也可切换云 API（OpenAI 兼容协议 / DeepL）或 Ollama。
- **语音播报**：Kokoro-82M（英）/ Windows OneCore（中文多音色）/ SAPI 兜底；支持同时朗读译文、按说话人分音色、积压提速、跟随原声语速。
- **说话人分离**：CAM++ 声纹嵌入（CPU），标注说话人并分音色播报。
- **录制与导出**：录制字幕为 TXT + SRT；按住 / 点击停止录制后自动生成会议纪要。
- **会议纪要**：本地 llama.cpp + `Qwen2.5-7B` 生成四小节 Markdown 纪要（会议主题 / 核心要点 / 待办事项 / 结论与决定），可下载 `.md`；也可切换 Ollama / 云 API。
- **现代桌面体验**：Tauri 原生窗口、设置抽屉、系统托盘（显示主窗口、暂停/继续翻译、打开录制目录、退出）、关闭最小化到托盘、单实例、窗口位置记忆、退出时清理引擎进程。
- **轻量安装 + 首次运行向导**：安装包仅约 2 MB；首次启动自动引导下载并校验缺失的引擎 / 运行库 / 模型（分卷下载、SHA256 校验、断点续传），也支持直接选择已有的完整组件目录。
- **纯本地 & 安全**：不监听网络端口，前端与引擎通过 stdio JSONL 通信；配置中的云 API Key 不向前端明文回显；文件访问限制在应用目录内。

## 下载与安装

前往 [Releases](../../releases/latest) 下载：

| 文件 | 说明 |
|---|---|
| `RT Voice Translator_0.1.0_x64-setup.exe` | 轻量安装器（约 2 MB），仅包含程序壳 |
| `engine-*.zip`、`runtime-*.zip`、`asr-*.zip`、`tts-*.zip`、`llm-*.zip`、`llm-*-p*.bin` | 首次运行向导自动下载的组件分卷（无需手动下载） |

**安装步骤**

1. 双击 `RT Voice Translator_0.1.0_x64-setup.exe` 安装（默认装到 `%LOCALAPPDATA%\RT Voice Translator`，无需管理员权限）。
2. 启动后会出现「安装必需组件」向导，列出缺失组件及大小（合计约 15 GB）：

   ![首次安装向导](docs/images/preview-install-wizard.png)

3. 点击 **一键下载并安装**：程序会从本仓库 Release 资产分卷下载引擎、llama.cpp 运行库与模型，自动校验 SHA256、断点续传并解压到应用目录；全部完成后引擎自动启动。
4. 如果你已经拥有完整组件目录（绿色版），可点击 **选择已有组件目录…** 直接指向它，无需重新下载。
5. 之后每次启动都会记住组件位置，直接进入主界面。

**系统要求**

- Windows 10 / 11 x64；WebView2 Runtime（Win11 自带，Win10 安装器会自动引导安装）
- 首次安装需联网（约 15 GB 流量）
- 推荐 NVIDIA 显卡（8 GB 显存，如 RTX 4060 Ti）；无独显时识别自动降级 CPU（速度较慢）

## 使用说明

1. 打开「设置 → 音频路由」选择输入/输出设备。使用 VoiceMeeter 时：原声输入选虚拟输出线，译文输出选另一条虚拟输入线；**不要**选择「立体声混音」等回环设备，否则会回声死循环。
2. 选择源语言 / 目标语言、翻译引擎（默认本地 llama.cpp）与 TTS。
3. 点击 **开始翻译** 即开始实时字幕与播报。
4. 点击 **录制** 保存字幕；停止录制后自动生成 **会议纪要**（也可随时手动点击「会议纪要」）。
5. 关闭窗口默认最小化到系统托盘继续运行；托盘右键可「暂停 / 继续翻译」「打开录制目录」「退出」。

更多设置项（ASR 模型、最长断句、同传模式、TTS 语速/积压策略、纪要引擎、术语表、导出字幕等）见设置抽屉。

## 架构

```
┌───────────────────────────── rt-translator.exe ─────────────────────────────┐
│  Tauri 2 壳（Rust）：窗口 / 托盘 / 单实例 / 窗口状态 / 组件下载安装器         │
│  WebView2 前端（TypeScript + Vite，Apple 极简 UI）                           │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │ stdio JSONL（命令 + 事件）
┌───────────────────────────────▼─────────────────────────────────────────────┐
│  engine/rt_engine.exe（PyInstaller 冻结的 Python 引擎）                      │
│  采集 → Silero VAD → faster-whisper ASR → llama.cpp 翻译（7B + 1.8B）        │
│       → Kokoro / OneCore / SAPI TTS → 录制 / 会议纪要（Qwen2.5-7B）          │
└─────────────────────────────────────────────────────────────────────────────┘
        │                                │                        │
  runtime/llama/                    models/llm/*.gguf       cache/、models/
  llama-server.exe                  Hy-MT3、Qwen2.5         Whisper、Kokoro、CAM++
```

- **无本地 HTTP 端口**：壳通过子进程 stdin/stdout 与引擎通信，壳退出/崩溃时引擎读取 stdin EOF 自动退出并清理 llama-server 子进程。
- **组件分离**：壳与引擎/运行库/模型分开分发；组件清单在 [`components/manifest.json`](components/manifest.json)，首次运行向导据此下载、校验与安装。
- **显存策略**：8 GB 显存下翻译 7B + ASR 常驻；生成会议纪要前会临时卸载翻译 llama-server，纪要完成立即释放，下一次翻译按需重新加载。

## 从源码构建

**依赖**：Windows 10/11 x64、Python 3.11、Node.js 20+、Rust stable（MSVC 工具链）、NVIDIA 驱动（如需 GPU）。

```powershell
# 1) Python 环境与依赖
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip install pyinstaller

# 2) 冻结 Python 引擎（dist/engine/rt_engine/）
.venv\Scripts\pyinstaller.exe engine/rt_engine.spec --noconfirm --distpath dist/engine --workpath build/engine

# 3) 准备 llama.cpp 运行库
#    下载官方 Windows CUDA 构建（b13358 已验证）解压到 vendor/llama/：
#    llama-b13358-bin-win-cuda-13.5-x64.zip + cudart-llama-bin-win-cuda-13.5-x64.zip

# 4) 安装前端依赖并构建 Tauri 壳 + NSIS 轻量安装器
cd ui && npm install && cd ..
cd src-tauri
..\ui\node_modules\.bin\tauri build --bundles nsis
# 产物：src-tauri/target/release/bundle/nsis/RT Voice Translator_0.1.0_x64-setup.exe
```

**构建组件分卷与清单**（需要先把大模型放到 `models/llm/`、`cache/whisper/`、`cache/tts/`、`cache/speaker/`，并把 `runtime/llama` 放到绿色包目录）：

```powershell
.venv\Scripts\python.exe scripts\build_components_release.py --repo <owner>/<repo> --tag v0.1.0 --clean
# 输出 dist/release_assets/*（每个 < 2 GB）并更新 components/manifest.json
# 重新执行第 4 步，将新 manifest 嵌入安装器，然后上传资产到 GitHub Release
.venv\Scripts\python.exe scripts\upload_release_assets.py --repo <owner>/<repo> --tag v0.1.0 --workers 5
```

## 目录结构

```
engine/               Python 引擎入口与 PyInstaller spec（stdio JSONL 服务）
ui/                   Tauri 前端（TypeScript + Vite，Apple 极简样式）
src-tauri/            Rust 桌面壳（窗口/托盘/单实例/组件下载安装器）
components/           组件清单 manifest.json（安装器首次运行向导数据源）
scripts/              构建脚本（组件分卷打包、绿色包组装、模型冒烟测试）
*.py                  识别 / 翻译 / TTS / 录制 / 纪要等核心模块
webui/ + web_server.py  旧版浏览器界面（开发/调试用，保留）
```

## 说明

- 仓库不包含模型文件与 CUDA 运行库，它们通过 Releases 的组件分卷分发。第三方模型（Whisper、Kokoro、CAM++、Qwen2.5、Hy-MT3 等）版权归各自发布方所有，使用与再分发请遵循对应上游许可；CUDA 运行库遵循 NVIDIA 许可。
- 语音数据仅在本机处理，不会上传到任何服务器；若在设置中配置云翻译/纪要 API，对应文本会发送给你配置的服务商。
