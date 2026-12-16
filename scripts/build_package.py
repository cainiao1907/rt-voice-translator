# -*- coding: utf-8 -*-
"""scripts/build_package.py —— 组装 Tauri 绿色版目录（exe + engine + runtime/llama）

前置产物（由 build 流程生成）：
  * src-tauri/target/release/rt-translator.exe      Tauri release 壳（内嵌前端）
  * dist/engine/rt_engine/rt_engine.exe + _internal  PyInstaller 冻结的 Python 侧车
  * vendor/llama/                                   llama.cpp CUDA 运行库

用法：
  .venv/Scripts/python.exe scripts/build_package.py [--out dist/green/RT-Voice-Translator] [--skip-llama]

外置大模型（不进包，由用户/安装器放到绿色包目录）：
  cache/whisper/、cache/tts/、cache/speaker/        Whisper / Kokoro / CAM++ 模型
  models/llm/hy-mt3-7b-Q4_K_M.gguf 等 GGUF          翻译模型
  Ollama（可选，仅会议纪要用 qwen2.5:7b 时需要）
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def copy_tree(src: Path, dst: Path, ignore_zip: bool = False) -> None:
    if not src.is_dir():
        print(f"[skip] 源目录不存在：{src}")
        return

    def ignore(dirpath, names):  # noqa: ANN001
        skip = set()
        if ignore_zip:
            skip |= {n for n in names if n.lower().endswith(".zip")}
        if "__pycache__" in names:
            skip.add("__pycache__")
        return skip

    if dst.exists():
        # 已存在则逐文件覆盖（避免整目录删除）
        for item in src.rglob("*"):
            if item.is_dir():
                (dst / item.relative_to(src)).mkdir(parents=True, exist_ok=True)
                continue
            if ignore_zip and item.suffix.lower() == ".zip":
                continue
            target = dst / item.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
    else:
        shutil.copytree(src, dst, ignore=ignore)
    print(f"[copy] {src} -> {dst}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "dist" / "green" / "RT-Voice-Translator"))
    ap.add_argument("--skip-llama", action="store_true", help="不复制 runtime/llama（自备 llama.cpp 时用）")
    args = ap.parse_args()

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    shell = ROOT / "src-tauri" / "target" / "release" / "rt-translator.exe"
    if not shell.is_file():
        print(f"缺少 Tauri release 程序：{shell}（先执行 cargo build --release）")
        return 1
    shutil.copy2(shell, out / "rt-translator.exe")
    print(f"[copy] {shell} -> {out / 'rt-translator.exe'}")

    engine_src = ROOT / "dist" / "engine" / "rt_engine"
    if not (engine_src / "rt_engine.exe").is_file():
        print(f"缺少冻结侧车：{engine_src / 'rt_engine.exe'}（先执行 pyinstaller engine/rt_engine.spec）")
        return 1
    engine_dst = out / "engine"
    engine_dst.mkdir(parents=True, exist_ok=True)
    # rt_engine.exe 放到 <out>/engine/rt_engine.exe，内部依赖 _internal 放在其旁边
    shutil.copy2(engine_src / "rt_engine.exe", engine_dst / "rt_engine.exe")
    copy_tree(engine_src / "_internal", engine_dst / "_internal")
    print(f"[copy] engine -> {engine_dst}")

    if not args.skip_llama:
        llama_src = ROOT / "vendor" / "llama"
        if (llama_src / "llama-server.exe").is_file():
            copy_tree(llama_src, out / "runtime" / "llama", ignore_zip=True)
        else:
            print(f"[skip] 未找到 llama.cpp 运行库：{llama_src}")

    # 外置模型占位目录 + 说明
    (out / "models" / "llm").mkdir(parents=True, exist_ok=True)
    (out / "cache").mkdir(parents=True, exist_ok=True)
    readme = out / "使用说明.txt"
    readme.write_text(
        "实时语音翻译（绿色版）\n"
        "================================\n"
        "1. 双击 rt-translator.exe 启动。\n"
        "2. 外置模型目录（不进安装包，需自行放置）：\n"
        "   - models\\llm\\hy-mt3-7b-Q4_K_M.gguf\n"
        "   - models\\llm\\hy-mt3-1.8b-streamrevise-Q4_K_M.gguf\n"
        "   - cache\\whisper\\large-v3-turbo\\  （faster-whisper 模型）\n"
        "   - cache\\tts\\、cache\\speaker\\campplus_zh_en.onnx\n"
        "3. 首次运行会在 data\\ 下生成 config.json（默认翻译引擎为本地 llama.cpp）。\n"
        "4. 会议纪要默认走本地 Ollama（qwen2.5:7b），需要纪要功能时请安装 Ollama 并拉取该模型，\n"
        "   或在设置里把「纪要引擎」切换为复用翻译模型 / 云 API。\n"
        "5. 目录说明：engine\\ = Python 侧车；runtime\\llama\\ = llama.cpp 运行库；data\\ = 配置与日志。\n",
        encoding="utf-8",
    )

    # 体积统计
    total = 0
    for p in out.rglob("*"):
        if p.is_file():
            total += p.stat().st_size
    print(f"\n绿色包已生成：{out}")
    print(f"合计体积：{total / 1048576:.0f} MB（不含外置模型）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
