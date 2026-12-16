#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""并行上传组件分卷资产到 GitHub Release（gh CLI）

单连接上传大文件到 GitHub 往往被限速（~1-2MB/s），15GB 顺序上传非常慢；
本脚本并发启动多个 `gh release upload` 进程（每个资产一个连接）显著提速，
失败自动重试。

用法：
    python scripts/upload_release_assets.py --repo owner/repo --tag v0.1.0 --workers 5
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "dist" / "release_assets"


def upload_one(repo: str, tag: str, path: Path, retries: int = 3) -> tuple:
    last = ""
    for attempt in range(1, retries + 1):
        t0 = time.time()
        r = subprocess.run(
            ["gh", "release", "upload", tag, str(path), "--repo", repo, "--clobber"],
            capture_output=True,
            text=True,
        )
        dt = time.time() - t0
        if r.returncode == 0:
            return path.name, True, attempt, dt, ""
        last = (r.stderr or r.stdout or "").strip()[-200:]
        print(f"  ! {path.name} attempt {attempt} failed ({dt:.0f}s): {last}", flush=True)
        time.sleep(2)
    return path.name, False, retries, 0.0, last


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="cainiao1907/rt-voice-translator")
    ap.add_argument("--tag", default="v0.1.0")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--assets-dir", default=str(ASSETS_DIR))
    args = ap.parse_args()

    files = sorted(
        (p for p in Path(args.assets_dir).iterdir()
         if p.is_file() and p.suffix.lower() in (".zip", ".bin")),
        key=lambda p: p.stat().st_size,  # 先传小文件，尽快看到进度
    )
    if not files:
        print("没有可上传的资产（dist/release_assets/*.zip|*.bin）")
        return 1
    # 跳过 Release 中已存在且大小一致的资产（支持中断后继续上传）
    existing = {}
    try:
        r = subprocess.run(
            ["gh", "api", f"repos/{args.repo}/releases/tags/{args.tag}"],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode == 0:
            for a in json.loads(r.stdout).get("assets", []):
                existing[a.get("name", "")] = a.get("size", -1)
    except Exception as exc:
        print(f"warn: 查询已上传资产失败（将全部重传）：{exc}", flush=True)
    skipped = [p for p in files if existing.get(p.name) == p.stat().st_size]
    files = [p for p in files if p not in skipped]
    if skipped:
        print("skip already uploaded: " + ", ".join(p.name for p in skipped), flush=True)
    if not files:
        print("所有资产均已上传完成")
        return 0
    total = sum(p.stat().st_size for p in files)
    print(f"upload {len(files)} assets, {total/1073741824:.2f} GB, workers={args.workers}", flush=True)
    t_all = time.time()
    ok_count = 0
    done_bytes = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(upload_one, args.repo, args.tag, p): p for p in files}
        for fut in as_completed(futs):
            name, ok, attempts, dt, err = fut.result()
            size = futs[fut].stat().st_size
            if ok:
                ok_count += 1
                done_bytes += size
                speed = size / 1048576 / dt if dt > 0 else 0
                print(
                    f"[{ok_count}/{len(files)}] OK {name} ({size/1048576:.0f} MB, {dt:.0f}s, "
                    f"{speed:.1f} MB/s, try {attempts}) | total {done_bytes/1073741824:.2f}/{total/1073741824:.2f} GB",
                    flush=True,
                )
            else:
                print(f"[FAIL] {name}: {err}", flush=True)
    elapsed = time.time() - t_all
    print(f"done: {ok_count}/{len(files)} in {elapsed:.0f}s", flush=True)
    return 0 if ok_count == len(files) else 2


if __name__ == "__main__":
    raise SystemExit(main())
