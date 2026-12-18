# 实时语音翻译 · RT Voice Translator

面向 Windows 的**本地实时语音翻译（同声传译）桌面客户端**：采集声卡 / 系统声音 → VAD 断句 → Whisper 识别 → 本地大模型翻译 → 语音合成播报，同时提供实时字幕、录制与双语字幕导出、会议纪要生成。数据全程留在本机，不需要上传云端。

界面采用 Apple 极简风格，使用 **Tauri 2（Rust 壳 + WebView2 前端）+ Python 引擎（PyInstaller 侧车）** 架构；翻译与会议纪要默认由本地 **llama.cpp** 推理（不再依赖 Ollama）。

![设置界面](docs/images/preview-settings.png)

## 特性

- **实时同声传译**：流式 VAD 断句 + faster-whisper `large-v3-turbo`（CUDA 或自动降级 CPU）；按句显示原文/译文/耗时卡片。
- **本地翻译（llama.cpp）**：主翻译模型 `Hy-MT3-7B`（Q4_K_M）+ 同传增量小模型 `StreamRevise-1.8B`；支持普通翻译与同声传译、术语表保护、上下文提示；也可切换云 API（OpenAI 兼容协议 / DeepL）或 Ollama。
- **语音播报**：Kokoro-82M（英）/ Windows OneCore（中文多音色）/ SAPI 兜底；语速下拉可选（0.75x–4.0x），支持同时朗读译文、按说话人分音色、跟随原声语速、**智能积压提速**（按排队句数与滞后时长自动提速，积压越多越快，尽量不跳过任何一句）。**解释性括注 / 「注：」「更正：」等内容只显示在字幕中，TTS 不朗读**（`tts.strip_annotations`，默认开启）。
- **模型下拉选择**：翻译模型、会议纪要模型都从下拉列表选择（自动扫描 `models/llm/*.gguf` / Ollama 模型 / 云 API 预设模型），支持一键刷新；切换引擎自动切换对应模型列表。
- **说话人分离**：CAM++ 声纹嵌入（CPU），标注说话人并分音色播报。
- **桌面悬浮翻译**：置顶无边框悬浮窗实时显示原文/译文（像桌面歌词），可调字号/宽高/背景与文字透明度、开关原文、锁定为点击穿透；位置自动记忆。
- **录制与导出**：录制字幕为 TXT + SRT，可同时录制音源 WAV（与字幕同一条时间轴，暂停/断流自动补静音，严格对齐）并一键导出；支持**从任意历史句开始录制**（默认提前缓冲 60 秒音源，可开关/调节）；停止录制后自动生成会议纪要。
- **会议纪要**：本地 llama.cpp + `Qwen2.5-7B` 生成四小节 Markdown 纪要（会议主题 / 核心要点 / 待办事项 / 结论与决定），可下载 `.md`；也可切换 Ollama / 云 API。
- **现代桌面体验**：Tauri 原生窗口、设置抽屉、系统托盘（显示主窗口、暂停/继续翻译、打开录制目录、退出）、关闭最小化到托盘、单实例、窗口位置记忆、退出时清理引擎进程。
- **轻量安装 + 首次运行向导**：安装包仅约 2 MB；首次启动自动列出缺失组件并一键下载安装（SHA256 校验、断点续传、显示进度/阶段），也支持选择已有组件目录。公开模型（Whisper / Hy-MT3 / Qwen2.5）直接从 HuggingFace 上游获取（优先 hf-mirror 国内镜像），GitHub Release 仅保留自研引擎/运行库/TTS 分卷。
- **组件完整性检测**：`设置 → 组件完整性` 可随时查看 7 个组件的安装状态、重新检测、继续安装缺失项；下载中的进度在关闭弹窗/重开界面后仍可恢复显示。
- **热词回声治理**：术语表默认不预置示例词；短时连续出现「热词前缀回声」（Whisper 在静音/音乐段复读 hotwords 前缀）时会去除热词复检、必要时暂停热词注入 60 秒，避免误丢真实语音与日志刷屏。
- **纯本地 & 安全**：不监听网络端口，前端与引擎通过 stdio JSONL 通信；配置中的云 API Key 不向前端明文回显；文件访问限制在应用目录内。

## 下载与安装

前往 [Releases](../../releases/latest) 下载：

| 文件 | 说明 |
|---|---|
| `RT.Voice.Translator_0.3.3_x64-setup.exe` | 轻量安装器（约 2 MB），仅包含程序壳 |
| `engine-01.zip`、`engine-02.zip`、`runtime-01.zip`、`tts-01.zip` | 自托管组件分卷（引擎+运行库+TTS，共约 3.2 GB，向导自动下载）；其余模型由向导直连 HuggingFace 上游获取 |

**安装步骤**

1. 双击 `RT.Voice.Translator_0.3.3_x64-setup.exe` 安装（默认装到 `%LOCALAPPDATA%\RT Voice Translator`，无需管理员权限）。
2. 启动后会出现「安装必需组件」向导，列出缺失组件及大小（合计约 15 GB）：

   ![首次安装向导](docs/images/preview-install-wizard.png)

3. 点击 **一键下载并安装**：程序会从本仓库 Release 资产分卷下载引擎、llama.cpp 运行库与模型，自动校验 SHA256、断点续传并解压到应用目录；全部完成后引擎自动启动。
4. 如果你已经拥有完整组件目录（绿色版），可点击 **选择已有组件目录…** 直接指向它，无需重新下载。
5. 之后每次启动都会记住组件位置，直接进入主界面。
6. 下载过程中关闭向导不会中断下载；可随时在 **设置 → 组件完整性** 重新打开查看实时进度与各组件安装状态。组件安装完成后需点击关闭/开始使用。

**组件来源（全部做 SHA256 校验）**

| 组件 | 下载来源 | 约大小 |
|---|---|---|
| engine · 识别/翻译引擎 + CUDA 运行库 | 本仓库 Release 分卷 | 2.27 GB |
| runtime · llama.cpp 运行库 | 本仓库 Release 分卷 | 0.79 GB |
| tts · Kokoro 音色 + CAM++ | 本仓库 Release 分卷 | 0.12 GB |
| asr · Whisper large-v3-turbo | HuggingFace `deepdml/faster-whisper-large-v3-turbo-ct2` | 1.51 GB |
| llm-hy7b · Hy-MT3 7B | HuggingFace `tencent/Hy-MT3-7B-GGUF` (Apache-2.0) | 4.79 GB |
| llm-streamrevise · Hy-MT3 1.8B StreamRevise | HuggingFace `febilly/Hy-MT3-1.8B-StreamRevise-GGUF` | 1.06 GB |
| llm-qwen · Qwen2.5 7B Instruct | HuggingFace `bartowski/Qwen2.5-7B-Instruct-GGUF` | 4.36 GB |

**系统要求**

- Windows 10 / 11 x64；WebView2 Runtime（Win11 自带，Win10 安装器会自动引导安装）
- 首次安装需联网（约 15 GB 流量）
- 推荐 NVIDIA 显卡（8 GB 显存，如 RTX 4060 Ti）；无独显时识别自动降级 CPU（速度较慢）

## 使用说明

1. 打开「设置 → 音频路由」选择输入/输出设备（强烈推荐使用 **VoiceMeeter** 做虚拟声卡，见下一节）。
2. 选择源语言 / 目标语言、翻译引擎与翻译模型（下拉列表）、TTS 引擎与语速（下拉列表）。
3. 点击 **开始翻译** 即开始实时字幕与播报。
4. 点击 **录制** 保存字幕；停止录制后自动生成 **会议纪要**（也可随时手动点击「会议纪要」，纪要模型同样可下拉选择）。
5. 关闭窗口默认最小化到系统托盘继续运行；托盘右键可「暂停 / 继续翻译」「打开录制目录」「退出」。

### VoiceMeeter 虚拟声卡设置（推荐）

想让程序**只翻译系统里某个播放器的声音**（浏览器、会议软件、微信等），同时把**译文朗读回耳机**且不产生回声，推荐用 [VoiceMeeter](https://vb-audio.com/Voicemeeter/) 做音频路由。核心思路：**系统原声走一条虚拟输出线给程序采集，程序朗读的译文走另一条虚拟输入线回放，两条线互不回流。**

以 VoiceMeeter Banana（3 条虚拟输入轨道 VAIO / AUX / VAIO3）为例：

| 步骤 | 在 VoiceMeeter 里的设置 | 在本程序「设置 → 音频路由」里的设置 |
|---|---|---|
| 1. 系统原声送入程序 | 把浏览器 / 会议 / 微信等播放器输出设为 **VoiceMeeter Input (VAIO)**；在 **VoiceMeeter VAIO** 这条轨道的路由里**只点亮 `B3`**（送进 VAIO3 虚拟输出） | 「原声输入设备」选 **VoiceMeeter VAIO3 Output** |
| 2. 程序译文回放 | 把本程序（`rt_engine.exe`）在 VoiceMeeter 里归到 **VAIO3** 轨道；**VoiceMeeter VAIO3** 轨道只点亮 **`A1`（或 `A2`，对应你的耳机/扬声器）**，**不要点亮 `B3`** | 「译文输出设备」选 **VoiceMeeter VAIO3 Input** |
| 3. 原声也给自己听 | 在 **VoiceMeeter VAIO** 轨道同时点亮 **`A1`**（可选，监听原声） | — |

![VoiceMeeter 路由示意](docs/images/voicemeeter-routing.png)

截图中左侧 **VoiceMeeter VAIO** 轨道下挂着 WeChatAppEx / Chrome / Weixin，且只点亮了 `B3`（原声被送入 VAIO3 Output 给程序采集）；右侧 **VAIO3** 轨道下是本程序 `rt_engine.exe`，只点亮了 `A2`（译文直接输出到耳机，不再回流给采集，因此不会回声死循环）。

注意事项：

- **不要**在「原声输入设备」里选「立体声混音 / Stereo Mix」或与实际输出相同的监听设备，否则程序会听到自己朗读的译文形成回声循环。
- 本程序默认通过系统默认播放设备输出 TTS；若听不到译文，请确认 `rt_engine.exe` 在 VoiceMeeter 中已归入 VAIO3 轨道，且 VAIO3 的 `A1/A2` 已点亮、`B3` 未点亮。
- 如果只想翻译麦克风语音而不是系统声音，直接把「原声输入设备」选成麦克风即可（此时译文输出可选耳机，无需虚拟声卡）。
- VoiceMeeter 界面右侧的磁带录音机是它自带的录音功能，本程序不使用它；若显示 `Error: Cannot open File` 可忽略，不影响路由。

> 提示：TTS 播报若偶尔落后，开启「积压提速」后程序会根据队列里等待的句数和滞后时间自动提高语速（最高 4.0x），优先把每一句都念完而不是跳过。

更多设置项（ASR 模型、最长断句、同传模式、TTS 语速/积压策略、翻译模型/纪要模型下拉、术语表、导出字幕、**组件完整性** 等）见设置抽屉。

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
- **组件分离**：壳与引擎/运行库/模型分开分发；组件清单在 [`components/manifest.json`](components/manifest.json)，支持 zip 解压、单文件直下（HuggingFace 多 URL 回退：hf-mirror → 官方）、断点续传、SHA256 校验；进度由壳持久化，可在「组件完整性」随时查看。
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
# 产物：src-tauri/target/release/bundle/nsis/RT Voice Translator_0.2.1_x64-setup.exe
```

**构建组件分卷与清单**（需要先把大模型放到 `models/llm/`、`cache/whisper/`、`cache/tts/`、`cache/speaker/`，并把 `runtime/llama` 放到绿色包目录）：

```powershell
.venv\Scripts\python.exe scripts\build_components_release.py --repo <owner>/<repo> --tag v0.2.1
# 生成 components/manifest.json（模型指向 HuggingFace 上游，仅 engine/runtime/tts 重新打包为 Release 分卷）
# 重新执行第 4 步，将新 manifest 嵌入安装器，然后上传资产到 GitHub Release
.venv\Scripts\python.exe scripts\upload_release_assets.py --repo <owner>/<repo> --tag v0.2.1 --workers 5
```

> 若本次只更新了引擎（runtime / tts 未变），Release 只需上传 `RT.Voice.Translator_<ver>_x64-setup.exe`、`engine-01.zip`、`engine-02.zip`；manifest 中 runtime / tts 的 URL 指向上一个版本的资产即可（v0.2.0 已按此处理）。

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

- 仓库不包含模型文件与 CUDA 运行库：自研引擎/运行库/TTS 分卷放在 Releases，公开模型（Whisper、Hy-MT3、StreamRevise、Qwen2.5）由安装器直接从 HuggingFace 上游下载，不经过本仓库。第三方模型与 CUDA 运行库版权归各自发布方所有，使用请遵循对应上游许可。
- 语音数据仅在本机处理，不会上传到任何服务器；若在设置中配置云翻译/纪要 API，对应文本会发送给你配置的服务商。
