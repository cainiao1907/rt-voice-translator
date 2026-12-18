# -*- coding: utf-8 -*-
"""config_util.py —— 配置默认值 / 读写 / 深合并（无 tkinter 依赖，GUI 与 sidecar 共用）。

* 源码运行：配置与缓存默认在项目根目录（config.json / cache/）。
* PyInstaller 冻结：应用根目录为 exe 所在目录；可用环境变量 RT_DATA_DIR 指定可写数据目录。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

if getattr(sys, "frozen", False):
    _BASE_ROOT = Path(sys.executable).resolve().parent
else:
    _BASE_ROOT = Path(__file__).resolve().parent

# 应用根目录（models/ runtime/ 所在）：Tauri 绿色包由 RT_APP_DIR 指定
ROOT = Path(os.environ.get("RT_APP_DIR") or _BASE_ROOT).resolve()

# 可写数据目录（config.json / cache）；Tauri 侧车由 Rust 通过 RT_DATA_DIR 指定
DATA_DIR = Path(os.environ.get("RT_DATA_DIR") or ROOT).resolve()
CONFIG_PATH = DATA_DIR / "config.json"


DEFAULT_CONFIG: Dict[str, Any] = {
    "audio": {
        "input_device_index": None,
        "input_device_name": "",
        "output_device_index": None,
        "output_device_name": "",
        "capture_samplerate": 16000,
        "blocksize": 1024,
        "channels": 1,
        "stall_timeout_sec": 6.0,
    },
    "asr": {
        "model": "large-v3-turbo",
        "device": "cuda",
        "compute_type": "int8_float16",
        "cpu_compute_type": "int8",
        "beam_size": 1,
        "vad_filter": True,
        "vad_min_silence_ms": 300,
        "vad_threshold": 0.5,
        "min_segment_sec": 0.45,
        "preroll_ms": 240,
        "no_speech_threshold": 0.6,
        "condition_on_previous_text": False,
        "vad_soft_silence_ms": 350,
        "vad_hard_silence_ms": 600,
        "soft_cut_min_sec": 3.0,
        "max_segment_sec": 8.0,
        "best_cut_lookback_sec": 1.8,
        "silero_vad": True,
        "hotwords_enabled": True,
        "hotwords_max": 60,
        "hotwords_min_sec": 1.2,
        "silero_threshold": 0.5,
        "silero_neg_threshold": 0.35,
        "partial_enabled": True,
        "partial_interval_ms": 900,
        "partial_min_sec": 1.2,
        "partial_window_sec": 6.0,
        "simul_mode": False,
        "simul_interval_ms": 700,
        "simul_min_sec": 0.8,
        "simul_min_chars": 10,
        "simul_min_cjk_chars": 4,
        "hallucination_guard": True,
        "hallucination_retry": True,
        "hallucination_no_speech": 0.90,
        "hallucination_compression": 2.8,
        "hallucination_logprob": -1.5,
    },
    "mt": {
        "provider": "llamacpp",  # ollama | llamacpp | openai | deepl
        "base_url": "http://127.0.0.1:11434",
        "model": "hy-mt3:7b",
        "stream_model": "streamrevise:1.8b",
        "stream_enabled": True,
        "glossary": str(ROOT / "cache" / "glossary.json"),
        "source_lang": "auto",
        "target_lang": "zh",
        "timeout": 40,
        "connect_timeout": 2.0,
        "temperature": 0.7,
        "top_p": 0.6,
        "top_k": 20,
        "repeat_penalty": 1.05,
        "num_predict": 320,
        "num_ctx": 2048,
        "keep_alive": "15m",
        "unload_on_stop": True,
        "max_sentence_chars": 120,
        "context_max_chars": 400,
        "context_max_pairs": 4,
        "cloud_base_url": "",      # 云 API 地址（provider=openai/deepl 时生效）
        "cloud_api_key": "",       # 云 API Key
        "cloud_model": "",         # 云模型名，如 qwen-plus / gpt-4o-mini / deepseek-chat
        "cloud_temperature": 0.2,
        # 本地 llama.cpp 后端（provider=llamacpp 时生效）
        "llamacpp_dir": "",        # llama-server.exe 所在目录；留空自动找 runtime/llama、vendor/llama、PATH
        "llamacpp_model": "models/llm/hy-mt3-7b-Q4_K_M.gguf",
        "llamacpp_stream_model": "models/llm/hy-mt3-1.8b-streamrevise-Q4_K_M.gguf",
        "llamacpp_ngl": 99,        # 放到 GPU 的层数（99=全部；0=纯 CPU；24=混跑省显存）
        "llamacpp_flash_attn": True,
        "llamacpp_kv_type": "q8_0",  # KV cache 量化：q8_0 / f16
        "llamacpp_parallel": 1,
    },
    "tts": {
        "enabled": True,
        "engine": "auto",
        "voice_en": "af_bella",
        "voice_zh": "zf_xiaoxiao",
        "sapi_voice_zh": "Microsoft Huihui Desktop",
        "sapi_voice_en": "Microsoft Zira Desktop",
        "speed": 1.2,
        "auto_speed": False,
        "auto_speed_min": 0.8,
        "auto_speed_max": 3.0,
        "auto_speed_tolerance": 0.12,
        "auto_speed_pad_sec": 0.25,
        "volume": 0.95,
        "max_chars": 300,
        "max_age_sec": 30,
        "strip_annotations": True,  # 解释性括注/纠错只进字幕，不朗读
        "backlog_speed_enabled": True,
        "backlog_threshold": 1,
        "backlog_speed_boost": 1.35,
    },
    "record": {
        "dir": str(ROOT / "cache" / "records"),
        "srt": True,
        "keep_max": 20,
        "wav_enabled": True,      # 录制音源 WAV（与字幕同时间轴对齐）
        "prebuffer_sec": 60,      # 提前音源缓冲秒数（0=关闭）；「从某句开始录制」用
    },
    "summary": {
        "enabled": True,       # 录制停止后自动生成纪要
        "provider": "llamacpp",  # llamacpp | ollama | openai | translator（复用翻译模型）
        "model": "qwen2.5-7b-Q4_K_M.gguf",
        "base_url": "http://127.0.0.1:11434",
        "api_key": "",         # 云 API 用；本地 Ollama 留空
        "lang": "zh",
        "max_input_chars": 16000,
    },
    "log_keep_days": 7,
    "queue": {"max_pending": 12, "drop_policy": "drop_oldest", "asr_backlog": 8},
    "speaker": {
        "enabled": True,
        "model_path": str(ROOT / "cache" / "speaker" / "campplus_zh_en.onnx"),
        "threshold": 0.55,
        "max_speakers": 6,
    },
    "overlay": {
        "enabled": False,
        "x": None,
        "y": None,
        "width": 1000,
        "height": 200,
        "opacity": 0.86,
        "text_opacity": 1.0,
        "font_size": 24,
        "stroke_width": 2,
        "stroke_color": "#000000",
        "max_lines": 2,
        "show_source": True,
        "locked": True,
        "bg": "#0b0d10",
        "fg": "#ffffff",
        "fg_src": "#9aa3ae",
    },
    "cache_dir": str(ROOT / "cache"),
    "ui": {"show_partial": True, "font_size": 11, "close_to_tray": True},
}


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> Dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return deep_merge(DEFAULT_CONFIG, json.load(f))
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_CONFIG))


def save_config(cfg: Dict[str, Any]) -> None:
    """原子写配置：先写临时文件再替换。

    直接覆盖写在断电 / 进程被杀时会留下空文件或半截 JSON，
    下次启动用户的全部设置（设备、阈值、热词路径）都会丢。
    os.replace 在同一分区上是原子的，要么旧配置完好，要么新配置完整。
    """
    tmp = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass
