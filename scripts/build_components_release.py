#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包 GitHub Release 组件资产 + 生成 components/manifest.json

把绿色包所需的引擎 / 运行库 / 模型拆成 < 1.8GB 的资产文件（绕开 GitHub Release
单文件 2GiB 上限），供轻量安装器的首次运行向导在线下载安装：

  * 普通文件打进若干 ZIP 分卷（ZIP_STORED，解压即落到应用根目录，保持相对路径）；
  * 单个超过 1.8GB 的大文件（7B GGUF）切成 raw 分块，清单里用 type=split 描述，
    安装器下载后按序拼接并做整体 SHA256 校验。

用法：
    python scripts/build_components_release.py \
        --repo cainiao1907/rt-voice-translator --tag v0.1.0
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
GREEN = ROOT / "dist" / "green" / "RT-Voice-Translator"
ENGINE_OUT = ROOT / "dist" / "engine" / "rt_engine"
OUT = ROOT / "dist" / "release_assets"

MAX_PART = 1_800_000_000  # 每个 zip / 分块上限，低于 GitHub 的 2 GiB 单资产限制
CHUNK = 1_650_000_000
BUF = 4 * 1024 * 1024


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
        arc = f"{arc_prefix}/{rel.as_posix()}"
        out.append((arc, p, p.stat().st_size))
    return out


def build_components() -> List[Dict[str, Any]]:
    """返回 [(component 元信息, [(arc, src, size)])]。"""
    comps: List[Tuple[Dict[str, Any], List[Tuple[str, Path, int]]]] = []

    engine_files = walk_files(ENGINE_OUT, "engine")
    comps.append(
        (
            {
                "id": "engine",
                "title": "识别 / 翻译引擎与 CUDA 运行库",
                "note": "Python 引擎（ASR / 翻译 / TTS 调度）+ CUDA 运行库",
                "files": ["engine/rt_engine.exe"],
            },
            engine_files,
        )
    )

    rt_base = GREEN / "runtime" / "llama"
    comps.append(
        (
            {
                "id": "runtime",
                "title": "llama.cpp 运行库",
                "note": "llama-server 推理服务（含 CUDA 13.5 / cuBLAS）",
                "files": ["runtime/llama/llama-server.exe"],
            },
            walk_files(rt_base, "runtime/llama"),
        )
    )

    asr_base = ROOT / "cache" / "whisper" / "large-v3-turbo"
    asr_files = walk_files(asr_base, "cache/whisper/large-v3-turbo", skip_hidden=True)
    comps.append(
        (
            {
                "id": "asr",
                "title": "语音识别模型 · Whisper large-v3-turbo",
                "note": "faster-whisper large-v3-turbo（约 1.6 GB）",
                "files": ["cache/whisper/large-v3-turbo/model.bin"],
            },
            asr_files,
        )
    )

    tts_files = walk_files(ROOT / "cache" / "tts", "cache/tts")
    spk = ROOT / "cache" / "speaker" / "campplus_zh_en.onnx"
    tts_files.append(("cache/speaker/campplus_zh_en.onnx", spk, spk.stat().st_size))
    comps.append(
        (
            {
                "id": "tts",
                "title": "语音合成与说话人模型 · Kokoro / CAM++",
                "note": "Kokoro-82M 音色与 CAM++ 说话人分离模型",
                "files": [
                    "cache/tts/kokoro-v1.0.onnx",
                    "cache/tts/voices-v1.0.npz",
                    "cache/speaker/campplus_zh_en.onnx",
                ],
            },
            tts_files,
        )
    )

    llm_files: List[Tuple[str, Path, int]] = []
    for name in (
        "hy-mt3-7b-Q4_K_M.gguf",
        "hy-mt3-1.8b-streamrevise-Q4_K_M.gguf",
        "qwen2.5-7b-Q4_K_M.gguf",
    ):
        p = ROOT / "models" / "llm" / name
        if not p.is_file():
            raise FileNotFoundError(f"缺少模型：{p}")
        llm_files.append((f"models/llm/{name}", p, p.stat().st_size))
    comps.append(
        (
            {
                "id": "llm",
                "title": "翻译与纪要模型 · Hy-MT3 + Qwen2.5",
                "note": "翻译主模型 7B + 同传增量 1.8B + 会议纪要 Qwen2.5 7B（约 11 GB）",
                "files": [arc for arc, _p, _s in llm_files],
            },
            llm_files,
        )
    )
    return comps


def split_large_file(arc: str, src: Path, total: int, cid: str, out_dir: Path, url_base: str) -> Dict[str, Any]:
    """把大文件切成 raw 分块，边切边算块哈希与整文件哈希。"""
    stem = src.stem
    whole = hashlib.sha256()
    parts: List[Dict[str, Any]] = []
    idx = 0
    with open(src, "rb") as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            idx += 1
            name = f"{cid}-{stem}-p{idx:02d}.bin"
            out_p = out_dir / name
            with open(out_p, "wb") as w:
                w.write(chunk)
            whole.update(chunk)
            parts.append(
                {
                    "url": url_base + name,
                    "size": len(chunk),
                    "sha256": hashlib.sha256(chunk).hexdigest(),
                    "name": name,
                }
            )
            print(f"    split {arc} -> {name} ({len(chunk)/1048576:.0f} MB)", flush=True)
    return {
        "type": "split",
        "target": arc,
        "size": total,
        "sha256": whole.hexdigest(),
        "files": parts,
    }


def build_zip_volumes(
    cid: str,
    files: List[Tuple[str, Path, int]],
    out_dir: Path,
    url_base: str,
) -> List[Dict[str, Any]]:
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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="cainiao1907/rt-voice-translator")
    ap.add_argument("--tag", default="v0.1.0")
    ap.add_argument("--clean", action="store_true", help="清空 dist/release_assets 后重建")
    args = ap.parse_args()

    if args.clean and OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True, exist_ok=True)
    comps = build_components()
    url_base = f"https://github.com/{args.repo}/releases/download/{args.tag}/"

    manifest: Dict[str, Any] = {
        "version": args.tag.lstrip("v"),
        "repo": args.repo,
        "tag": args.tag,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "components": [],
    }
    total_size = 0
    for meta, files in comps:
        cid = meta["id"]
        size = sum(s for _a, _p, s in files)
        total_size += size
        print(f"[{cid}] {len(files)} files, {size/1073741824:.2f} GB", flush=True)
        small = [x for x in files if x[2] <= MAX_PART]
        large = [x for x in files if x[2] > MAX_PART]
        entries: List[Dict[str, Any]] = []
        if small:
            entries.extend(build_zip_volumes(cid, small, OUT, url_base))
        for arc, src, sz in large:
            entries.append(split_large_file(arc, src, sz, cid, OUT, url_base))
        comp = dict(meta)
        comp["size"] = size
        comp["entries"] = entries
        manifest["components"].append(comp)

    manifest_path = ROOT / "components" / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    assets = sorted(p for p in OUT.iterdir() if p.is_file())
    (OUT / "ASSETS.txt").write_text("\n".join(p.name for p in assets) + "\n", encoding="utf-8")
    print(f"\nmanifest -> {manifest_path}")
    print(f"assets: {len(assets)} files, total source {total_size/1073741824:.2f} GB")
    for p in assets:
        print(f"  {p.name:52s} {p.stat().st_size/1048576:8.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
