## 实时语音翻译 v0.3.2（修复：桌面悬浮窗不显示字幕）

### 修复内容

- **修复桌面悬浮窗只显示半透明底板、没有字幕内容**：
  - 根因：Tauri 2 的窗口权限配置 `capabilities/default.json` 只授权了 `main` 窗口，`overlay` 窗口没有 `core:event:allow-listen` 等核心权限，导致悬浮窗页面的 `listen("engine-event")` 被拒绝、收不到任何字幕事件；
  - 修复：权限窗口列表加入 `overlay`（核心 API 全部生效：事件监听、窗口拖动等）。
- **悬浮窗细节优化**：
  - 顶栏（拖动/锁定/关闭）默认半透明可见，悬停变清晰，方便找到；
  - 「显示原文」开关对后到的字幕卡片也生效。
- 引擎与 v0.3.0/v0.3.1 相同，无需重新下载引擎分卷；只替换 `rt-translator.exe` 或重跑安装器即可。

### 升级方式

- 下载并运行 `RT.Voice.Translator_0.3.2_x64-setup.exe` 覆盖安装；
- 或直接替换已有安装目录里的 `rt-translator.exe`。

### 系统要求

- Windows 10 / 11 x64，WebView2 Runtime
- 推荐 NVIDIA 显卡 8 GB 显存；无独显自动降级 CPU
- 仓库源码：https://github.com/cainiao1907/rt-voice-translator
