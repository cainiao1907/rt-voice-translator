#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 components/manifest.json + 组装仍需自托管的组件分卷

发布策略（让 GitHub Release 资产保持精简）：
  * 仅 **自研 / 无处可取** 的组件放本仓库 Release 分卷（每个 < 1.8 GB）：
      - engine  : PyInstaller 冻结的引擎 + CUDA 运行库（需自行构建）
      - runtime : llama.cpp b13358 CUDA 运行库（预打包，方便一键安装）
      - tts     : Kokoro-82M ONNX 音色 + CAM++ 说话人模型（打包版 ONNX，非上游原始权重）
  * **上游公开模型** 直接指向 HuggingFace，由安装器下载（hf-mirror 镜像优先，官方回退）：
      - asr           : deepdml/faster-whisper-large-v3-turbo-ct2
      - llm-hy7b      : tencent/Hy-MT3-7B-GGUF
      - llm-streamrevise : febilly/Hy-MT3-1.8B-StreamRevise-GGUF
      - llm-qwen      : bartowski/Qwen2.5-7B-Instruct-GGUF

用法：
    python scripts/build_components_release.py --repo cainiao1907/rt-voice-translator --tag v0.1.0
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
GREEN = ROOT / "dist" / "green" / "RT-Voice-Translator"
ENGINE_OUT = ROOT / "dist" / "engine" / "rt_engine"
OUT = ROOT / "dist" / "release_assets"
MANIFEST_PATH = ROOT / "components" / "manifest.json"
MAX_PART = 1_800_000_000
BUF = 4 * 1024 * 1024

HFM = "https://hf-mirror.com"
HF = "https://huggingface.co"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(BUF)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def walk_files(base: Path, arc_prefix: str, skip_hidden: bool = False) -> List[Tuple[str, Path, int]]:
    out: List[Tuple[str, Path, int]] = []
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(base)
        if skip_hidden and any(part.startswith(".") for part in rel.parts):
            continue
        out.append((f"{arc_prefix}/{rel.as_posix()}", p, p.stat().st_size))
    return out


def build_zip_volumes(cid: str, files: List[Tuple[str, Path, int]], out_dir: Path, url_base: str) -> List[Dict[str, Any]]:
    # 复用已生成的分卷（与已上传到 Release 的资产保持字节一致）
    existing = sorted(out_dir.glob(f"{cid}-[0-9][0-9].zip"))
    if existing:
        print(f"[{cid}] 复用已有分卷 {[p.name for p in existing]}", flush=True)
        return [
            {
                "type": "zip",
                "name": p.name,
                "url": url_base + p.name,
                "size": p.stat().st_size,
                "sha256": sha256_file(p),
            }
            for p in existing
        ]
    entries: List[Dict[str, Any]] = []
    volumes: List[List[Tuple[str, Path, int]]] = []
    cur: List[Tuple[str, Path, int]] = []
    cur_size = 0
    for item in files:
        _arc, _src, size = item
        if cur and cur_size + size > MAX_PART:
            volumes.append(cur)
            cur = []
            cur_size = 0
        cur.append(item)
        cur_size += size
    if cur:
        volumes.append(cur)
    for i, vol in enumerate(volumes, 1):
        name = f"{cid}-{i:02d}.zip"
        out_p = out_dir / name
        print(f"    zip {name}: {len(vol)} files, {sum(x[2] for x in vol)/1048576:.0f} MB", flush=True)
        with zipfile.ZipFile(out_p, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for arc, src, _size in vol:
                zf.write(src, arcname=arc)
        entries.append(
            {
                "type": "zip",
                "name": name,
                "url": url_base + name,
                "size": out_p.stat().st_size,
                "sha256": sha256_file(out_p),
            }
        )
    return entries


def pack_component(cid: str, items: List[Tuple[str, Path, int]], required: List[str], out_dir: Path, url_base: str) -> Dict[str, Any]:
    return {
        "id": cid,
        "size": sum(s for _a, _p, s in items),
        "files": required,
        "entries": build_zip_volumes(cid, items, out_dir, url_base),
    }


def hf_file_entry(repo: str, repo_path: str, target: str, size: int, sha256: str) -> Dict[str, Any]:
    return {
        "type": "file",
        "target": target,
        "source": f"HuggingFace · {repo}",
        "urls": [
            f"{HFM}/{repo}/resolve/main/{repo_path}",
            f"{HF}/{repo}/resolve/main/{repo_path}",
        ],
        "size": size,
        "sha256": sha256,
    }


def hf_component(cid: str, title: str, note: str, repo: str, files: List[Tuple[str, str, int, str]]) -> Dict[str, Any]:
    entries = [hf_file_entry(repo, repo_file, target, size, sha) for repo_file, target, size, sha in files]
    return {
        "id": cid,
        "title": title,
        "note": note,
        "size": sum(size for _rf, _t, size, _s in files),
        "files": [t for _rf, t, _sz, _s in files],
        "entries": entries,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="cainiao1907/rt-voice-translator")
    ap.add_argument("--tag", default="v0.1.0")
    args = ap.parse_args()
    url_base = f"https://github.com/{args.repo}/releases/download/{args.tag}/"
    OUT.mkdir(parents=True, exist_ok=True)

    components: List[Dict[str, Any]] = []

    # ---------- 自托管：引擎 ----------
    engine_items = walk_files(ENGINE_OUT, "engine")
    engine = pack_component("engine", engine_items, ["engine/rt_engine.exe"], OUT, url_base)
    engine.update(
        {
            "title": "识别 / 翻译引擎与 CUDA 运行库",
            "note": "Python 引擎（ASR / 翻译 / TTS 调度）+ CUDA 运行库（GitHub Release 分卷）",
        }
    )
    components.append(engine)

    # ---------- 自托管：llama.cpp 运行库 ----------
    runtime_items = walk_files(GREEN / "runtime" / "llama", "runtime/llama")
    runtime = pack_component("runtime", runtime_items, ["runtime/llama/llama-server.exe"], OUT, url_base)
    runtime.update(
        {
            "title": "llama.cpp 运行库（CUDA 13.5）",
            "note": "llama-server 推理服务（GitHub Release 分卷）",
        }
    )
    components.append(runtime)

    # ---------- HuggingFace：Whisper 识别模型 ----------
    asr_repo = "deepdml/faster-whisper-large-v3-turbo-ct2"
    asr_files = [
        ("model.bin", "cache/whisper/large-v3-turbo/model.bin", 1617884929, "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"),
        ("config.json", "cache/whisper/large-v3-turbo/config.json", 2263, "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
        ("preprocessor_config.json", "cache/whisper/large-v3-turbo/preprocessor_config.json", 340, "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711"),
        ("tokenizer.json", "cache/whisper/large-v3-turbo/tokenizer.json", 2710337, "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
        ("vocabulary.json", "cache/whisper/large-v3-turbo/vocabulary.json", 1068114, "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1"),
    ]
    components.append(
        hf_component(
            "asr",
            "语音识别模型 · Whisper large-v3-turbo",
            "HuggingFace: deepdml/faster-whisper-large-v3-turbo-ct2（自动优先 hf-mirror 镜像）",
            asr_repo,
            asr_files,
        )
    )

    # ---------- 自托管：Kokoro 音色 + CAM++ 说话人模型（打包 ONNX） ----------
    tts_items = walk_files(ROOT / "cache" / "tts", "cache/tts")
    spk = ROOT / "cache" / "speaker" / "campplus_zh_en.onnx"
    tts_items.append(("cache/speaker/campplus_zh_en.onnx", spk, spk.stat().st_size))
    tts = pack_component(
        "tts",
        tts_items,
        [
            "cache/tts/kokoro-v1.0.onnx",
            "cache/tts/voices-v1.0.npz",
            "cache/speaker/campplus_zh_en.onnx",
        ],
        OUT,
        url_base,
    )
    tts.update(
        {
            "title": "语音合成与说话人模型 · Kokoro-82M / CAM++",
            "note": "Kokoro-82M 音色与 CAM++ 说话人分离模型（GitHub Release 分卷）",
        }
    )
    components.append(tts)

    # ---------- HuggingFace：Hy-MT3 7B / StreamRevise 1.8B / Qwen2.5 7B ----------
    components.append(
        hf_component(
            "llm-hy7b",
            "翻译主模型 · Hy-MT3 7B (Q4_K_M)",
            "HuggingFace: tencent/Hy-MT3-7B-GGUF（Apache-2.0，约 4.79 GB）",
            "tencent/Hy-MT3-7B-GGUF",
            [(
                "Hy-MT3-7B-Q4_K_M.gguf",
                "models/llm/hy-mt3-7b-Q4_K_M.gguf",
                5145531232,
                "e08a5098918c6615e1a84fbe714637237bfdc832e17761bdde4bb65878eb17c9",
            )],
        )
    )
    components.append(
        hf_component(
            "llm-streamrevise",
            "同传增量模型 · Hy-MT3 1.8B StreamRevise",
            "HuggingFace: febilly/Hy-MT3-1.8B-StreamRevise-GGUF（约 1.06 GB）",
            "febilly/Hy-MT3-1.8B-StreamRevise-GGUF",
            [(
                "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf",
                "models/llm/hy-mt3-1.8b-streamrevise-Q4_K_M.gguf",
                1133080672,
                "857a2c94c3026d19f4e207863182ccddc8cc5a8adabaee8ecca351b1a8947597",
            )],
        )
    )
    components.append(
        hf_component(
            "llm-qwen",
            "会议纪要模型 · Qwen2.5 7B Instruct (Q4_K_M)",
            "HuggingFace: bartowski/Qwen2.5-7B-Instruct-GGUF（约 4.36 GB）",
            "bartowski/Qwen2.5-7B-Instruct-GGUF",
            [(
                "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
                "models/llm/qwen2.5-7b-Q4_K_M.gguf",
                4683074240,
                "65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423",
            )],
        )
    )

    manifest = {
        "version": args.tag.lstrip("v"),
        "repo": args.repo,
        "tag": args.tag,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "components": components,
    }
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    hosted = sorted({e["name"] for c in components for e in c["entries"] if e["type"] == "zip"})
    (OUT / "ASSETS.txt").write_text("\n".join(hosted) + "\n", encoding="utf-8")

    print("\nmanifest ->", MANIFEST_PATH)
    total = 0
    for c in components:
        total += c["size"]
        kinds = ",".join(sorted({e["type"] for e in c["entries"]}))
        print(f"  {c['id']:16s} {c['size']/1073741824:6.2f} GB  [{kinds}]  {c['title']}")
    print(f"total download: {total/1073741824:.2f} GB")
    print("GitHub Release 仍需资产（仅这些）:", ", ".join(hosted))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
