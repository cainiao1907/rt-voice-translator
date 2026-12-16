# -*- coding: utf-8 -*-
"""e2e_models_smoke.py —— 用绿色包里的真实模型跑一次 ASR → MT → TTS 端到端冒烟

不依赖声卡注入：直接把 .e2e/test_en1.wav / test_en2.wav 喂给 faster-whisper，
再用 LlamaCppTranslator（绿色包 runtime/llama + models/llm 的 GGUF）翻译，
最后用 Kokoro 合成中文语音并落盘，校验时长/音量。

用法（在项目根目录）：
  .venv/Scripts/python.exe scripts/e2e_models_smoke.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
GREEN = ROOT / "dist" / "green" / "RT-Voice-Translator"
sys.path.insert(0, str(ROOT))


def main() -> int:
    import os

    cfg = json.loads((GREEN / "data" / "config.json").read_text(encoding="utf-8"))
    # 让 llamacpp 解析到绿色包内的 runtime/llama 与 models/llm
    os.environ["RT_APP_DIR"] = str(GREEN)
    sys.path.insert(0, str(ROOT))
    # 导入 pipeline_worker 会执行 register_cuda_dlls()，把 nvidia CUDA12 运行库目录加入 DLL 搜索路径
    import pipeline_worker  # noqa: F401

    # ---------- 1) ASR（faster-whisper large-v3-turbo, CUDA int8_float16） ----------
    from faster_whisper import WhisperModel

    whisper_dir = GREEN / "cache" / "whisper" / "large-v3-turbo"
    t0 = time.time()
    asr = WhisperModel(str(whisper_dir), device="cuda", compute_type="int8_float16")
    load_asr = time.time() - t0
    print(f"[ASR] 模型加载 {load_asr:.2f}s | {whisper_dir}", flush=True)

    asr_out = []
    for wav in ("test_en1.wav", "test_en2.wav"):
        p = ROOT / ".e2e" / wav
        d, sr = sf.read(str(p), dtype="float32")
        t0 = time.time()
        segs, info = asr.transcribe(d, language="en", beam_size=1, vad_filter=False)
        text = "".join(s.text for s in segs).strip()
        dt = time.time() - t0
        asr_out.append({"wav": wav, "text": text, "sec": round(dt, 3), "lang": info.language})
        print(f"[ASR] {wav} ({len(d)/sr:.2f}s audio) -> {dt:.2f}s | {text}", flush=True)

    # ---------- 2) MT（LlamaCppTranslator，绿色包内 llama-server + Hunyuan GGUF） ----------
    from llamacpp_translator import LlamaCppTranslator

    mt_cfg = dict(cfg.get("mt", {}))
    mt_cfg["timeout"] = 60
    tr = LlamaCppTranslator(mt_cfg)
    t0 = time.time()
    ok, msg = tr.ensure_running(wait=120.0, log=lambda m: print("   [mt]", m, flush=True))
    ensure_sec = time.time() - t0
    if not ok:
        print("[MT] ensure_running 失败:", msg)
        return 1
    t0 = time.time()
    wok, wmsg = tr.warmup(warm_stream=False)
    warm_sec = time.time() - t0
    print(f"[MT] ensure {ensure_sec:.2f}s | warmup {warm_sec:.2f}s | {wmsg}", flush=True)

    mt_out = []
    for item in asr_out:
        t0 = time.time()
        zh = tr.translate(item["text"], "en", "zh")
        dt = time.time() - t0
        mt_out.append({"src": item["text"], "tgt": zh, "sec": round(dt, 3)})
        print(f"[MT] {dt:.2f}s | {zh}", flush=True)

    # ---------- 3) TTS（项目内 KokoroTTS：已适配 [1,256] style 形状） ----------
    tts_out = []
    tts_engine = pipeline_worker.KokoroTTS(cfg.get("tts", {}))
    for i, item in enumerate(mt_out, 1):
        t0 = time.time()
        res = tts_engine.synth(item["tgt"], "zh", 1.05)
        dt = time.time() - t0
        if res is None:
            raise RuntimeError("Kokoro 合成返回空")
        samples, sr = res
        wav_path = ROOT / ".e2e" / f"out_zh_{i}.wav"
        arr = np.asarray(samples, dtype="float32")
        sf.write(str(wav_path), arr, sr)
        rms = float(np.sqrt(np.mean(arr.astype("float64") ** 2)))
        tts_out.append(
            {
                "file": str(wav_path),
                "sec": round(dt, 3),
                "audio_dur": round(len(arr) / sr, 2),
                "rms": round(rms, 4),
            }
        )
        print(
            f"[TTS] {dt:.2f}s | {wav_path.name} dur={len(arr)/sr:.2f}s sr={sr} rms={rms:.4f}",
            flush=True,
        )

    # ---------- 卸载 / 汇总 ----------
    tr.unload()
    del asr
    report = {
        "asr_model": str(whisper_dir),
        "asr_load_sec": round(load_asr, 2),
        "asr": asr_out,
        "mt": {
            "ensure_sec": round(ensure_sec, 2),
            "warmup_sec": round(warm_sec, 2),
            "items": mt_out,
        },
        "tts": tts_out,
    }
    out_json = ROOT / "reports" / "e2e_models_smoke.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已写入：{out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
