# -*- coding: utf-8 -*-
"""engine/main.py —— Python sidecar 入口（stdio JSONL）

用法（源码运行）：
    python engine/main.py --data-dir .

冻结（PyInstaller）后由 Tauri 壳以 CREATE_NO_WINDOW 启动，仅通过 stdin/stdout 通信。
stdout 只承载 JSONL 协议；sys.stdout 在此重定向到 stderr，避免任何杂散 print 破坏协议。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _clean_win_path(p: str) -> str:
    """去掉 Windows `\\\\?\\` 逐字前缀（UNC 保留共享前缀）。"""
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def main() -> int:
    ap = argparse.ArgumentParser(description="实时语音翻译 Python sidecar（stdio JSONL）")
    ap.add_argument("--data-dir", default="", help="可写数据目录（config.json / cache）")
    ap.add_argument("--app-dir", default="", help="应用根目录（models/ runtime/ 所在），默认自动")
    args, _unknown = ap.parse_known_args()

    frozen = bool(getattr(sys, "frozen", False))
    here = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parent
    project_root = here if frozen else here.parent

    # 让业务模块可见（源码运行：项目根目录；冻结后模块已在包里）
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    data_dir = (
        Path(_clean_win_path(args.data_dir)).expanduser().resolve()
        if args.data_dir
        else project_root
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["RT_DATA_DIR"] = str(data_dir)
    if args.app_dir:
        os.environ["RT_APP_DIR"] = str(
            Path(_clean_win_path(args.app_dir)).expanduser().resolve()
        )
        os.environ["RT_LLAMACPP_DIR"] = os.path.join(
            os.environ["RT_APP_DIR"], "runtime", "llama"
        )

    # 协议输出流必须是原始 stdout；其余输出全部去 stderr。
    # 关键：必须显式 UTF-8 —— 冻结后在管道下默认是 GBK，设备名里的「⚠」会编码失败。
    proto_out = sys.stdout
    try:
        proto_out.reconfigure(encoding="utf-8", errors="strict", newline="\n")  # type: ignore[attr-defined]
    except Exception:
        pass
    if sys.stderr is not None:
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    sys.stdout = sys.stderr

    import ipc_server  # noqa: E402

    return ipc_server.serve(proto_out)


if __name__ == "__main__":
    raise SystemExit(main())
