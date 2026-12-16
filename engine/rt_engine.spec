# -*- mode: python ; coding: utf-8 -*-
"""rt_engine.spec —— 把 Python sidecar 冻结成 onedir 应用（rt_engine.exe + _internal/）。

构建：
    .venv\\Scripts\\pyinstaller engine\\rt_engine.spec --noconfirm --clean --distpath dist\\engine --workpath build\\engine

输出：dist/engine/rt_engine/rt_engine.exe 与 _internal/（含依赖、CUDA 运行库）。
不打包大模型（Whisper/Kokoro/CAM++/GGUF）与 llama.cpp 运行库，它们在应用根目录外置。
"""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT_ROOT = SPEC_DIR.parent
VENV_SP = (Path(os.environ.get("VIRTUAL_ENV") or (PROJECT_ROOT / ".venv")).resolve()
           / "Lib" / "site-packages")

datas = []
binaries = []
hiddenimports = []


def grab(pkg: str) -> None:
    try:
        d, b, h = collect_all(pkg)
        datas.extend(d)
        binaries.extend(b)
        hiddenimports.extend(h)
        print(f"[spec] collect_all {pkg}: datas={len(d)} bins={len(b)} hidden={len(h)}")
    except Exception as exc:  # noqa: BLE001
        print(f"[spec] 跳过 {pkg}: {exc}")


for pkg in [
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "sherpa_onnx",
    "kokoro_onnx",
    "espeakng_loader",
    "phonemizer",
    "sounddevice",
    "_sounddevice_data",
    "soundfile",
    "winsdk",
    "pyttsx3",
    "huggingface_hub",
    "tokenizers",
    "requests",
    "certifi",
    "charset_normalizer",
    "idna",
    "urllib3",
    "comtypes",
    "win32com",
    "pythoncom",
    "pywintypes",
]:
    grab(pkg)

# CUDA 运行库（nvidia-cublas-cu12 / nvidia-cudnn-cu12 / cuda_nvrtc ...）→ _internal/nvidia/<pkg>/bin
# 设 RT_BUNDLE_CUDA=0 可打成不含 CUDA 的瘦身包（需机器自备 CUDA DLL 或走 CPU）
bundle_cuda = os.environ.get("RT_BUNDLE_CUDA", "1") != "0"
nv_root = VENV_SP / "nvidia"
if bundle_cuda and nv_root.is_dir():
    for sub in sorted(nv_root.iterdir()):
        if not sub.is_dir():
            continue
        for subdir in ("bin", "lib"):
            src = sub / subdir
            if src.is_dir():
                files = [p for p in src.iterdir() if p.is_file()]
                if files:
                    datas.append((str(src / "*"), f"nvidia/{sub.name}/{subdir}"))
                    print(f"[spec] CUDA {sub.name}/{subdir}: {len(files)} files")

hiddenimports += [
    "glossary",
    "translators",
    "llamacpp_translator",
    "llm_client",
    "summarizer",
    "web_server",
    "config_util",
    "audio_devices",
    "pipeline_worker",
    "recorder",
]

a = Analysis(
    [str(PROJECT_ROOT / "engine" / "main.py")],
    pathex=[str(PROJECT_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "_tkinter",
        "PIL",
        "pystray",
        "desktop_overlay",
        "tray_icon",
        "app_gui",
        "matplotlib",
        "scipy",
        "pandas",
        "pytest",
        "IPython",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="rt_engine",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # 保持 console=True，Rust 用 CREATE_NO_WINDOW 隐藏窗口；stdio 管道需要它
    icon=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="rt_engine",
)
