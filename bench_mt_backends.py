# -*- coding: utf-8 -*-
"""bench_mt_backends.py —— Ollama vs llama.cpp 翻译后端 A/B 实测

用法：
    .venv/Scripts/python.exe bench_mt_backends.py            # 依次跑两个后端
    .venv/Scripts/python.exe bench_mt_backends.py --only llamacpp

测量项：
  * 冷启动加载耗时（ensure_running 拉起 + warmup 预热双模型）
  * 双模型驻留后的显存占用（nvidia-smi memory.used；Ollama 额外记录 /api/ps 自报显存）
  * 普通翻译延迟（短/中/长句、中→英、英→中、带上下文），各跑 repeats 次取中位数
  * 同传增量延迟（StreamRevise，进行中/本句结束）
  * 两个后端的译文原文（供人工对比质量）

结果写到 reports/bench_mt_backends.json 与 reports/mt_outputs_compare.md。
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List

import pipeline_worker as pw

ROOT = Path(__file__).resolve().parent
REPORT_DIR = ROOT / "reports"

# 翻译测试用例（贴近实时字幕场景）
TRANSLATE_CASES: List[Dict[str, Any]] = [
    {
        "id": "en-zh-short",
        "text": "Good morning everyone, thanks for joining today's call.",
        "src": "en",
        "tgt": "zh",
        "context": "",
    },
    {
        "id": "en-zh-medium",
        "text": "The quarterly revenue grew by twelve percent compared to last year, driven mainly by the enterprise subscription business.",
        "src": "en",
        "tgt": "zh",
        "context": "",
    },
    {
        "id": "en-zh-long",
        "text": "Before we wrap up, I'd like to walk through the revised launch plan: the beta will start on the tenth of next month, and the general availability is tentatively scheduled for the end of the quarter.",
        "src": "en",
        "tgt": "zh",
        "context": "",
    },
    {
        "id": "zh-en-short",
        "text": "今天下午三点我们有一个产品评审会，请准时参加。",
        "src": "zh",
        "tgt": "en",
        "context": "",
    },
    {
        "id": "zh-en-medium",
        "text": "这个方案的成本比预期高了百分之二十，我们需要重新评估一下供应链的选择。",
        "src": "zh",
        "tgt": "en",
        "context": "",
    },
    {
        "id": "en-zh-context",
        "text": "Yes, that makes sense. Let's move forward with the second option.",
        "src": "en",
        "tgt": "zh",
        "context": "We are discussing the Q3 marketing budget and the upcoming product launch.",
    },
    {
        "id": "zh-en-context",
        "text": "对，所以研发团队这周要先把核心模块定下来。",
        "src": "zh",
        "tgt": "en",
        "context": "上一句：我们的目标是下个月完成第一版原型。",
    },
]

# 同传测试用例：每个用例一次「进行中」+ 一次「本句结束」
STREAM_CASES: List[Dict[str, Any]] = [
    {
        "id": "zh-en-cancel",
        "src": "我们计划在下个月发布新版本，并且会同步更新文档。",
        "tgt": "en",
        "prev_tgt": "We plan to release the new version next month",
        "context": "",
    },
    {
        "id": "en-zh-revenue",
        "src": "The quarterly revenue grew by twelve percent compared to last year.",
        "tgt": "zh",
        "prev_tgt": "The quarterly revenue grew by twelve percent",
        "context": "",
    },
    {
        "id": "zh-en-cost",
        "src": "这个方案的成本比预期高了百分之二十，我们需要重新评估。",
        "tgt": "en",
        "prev_tgt": "The cost of this plan is twenty percent higher than expected",
        "context": "",
    },
    {
        "id": "en-zh-beta",
        "src": "The beta will start on the tenth of next month, and we expect a smooth rollout.",
        "tgt": "zh",
        "prev_tgt": "测试版将于下个月十号",
        "context": "",
    },
    {
        "id": "zh-en-context",
        "src": "对，所以研发团队这周要先把核心模块定下来。",
        "tgt": "en",
        "prev_tgt": "Right,",
        "context": "上一句：我们的目标是下个月完成第一版原型。",
    },
]


def gpu_mem() -> Dict[str, Any]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=8,
        ).strip()
        line = out.splitlines()[0]
        used, total = [int(x.strip()) for x in line.split(",")[:2]]
        return {"used_mib": used, "total_mib": total}
    except Exception as exc:
        return {"error": str(exc)}


def ollama_ps() -> List[Dict[str, Any]]:
    try:
        import requests

        s = requests.Session()
        s.trust_env = False
        r = s.get("http://127.0.0.1:11434/api/ps", timeout=3)
        data = r.json()
        return [
            {
                "name": m.get("name"),
                "size_mib": round((m.get("size") or 0) / 1048576),
                "size_vram_mib": round((m.get("size_vram") or 0) / 1048576),
                "context": m.get("context_length"),
            }
            for m in data.get("models", [])
        ]
    except Exception as exc:
        return [{"error": str(exc)}]


def wait_vram_idle(baseline_mib: int = 1024, timeout: float = 25.0) -> Dict[str, Any]:
    """等显存回落到空闲基线（Ollama 卸载模型是异步的，需要等它真正 munmap）。"""
    t0 = time.time()
    last = gpu_mem()
    while time.time() - t0 < timeout:
        last = gpu_mem()
        if last.get("used_mib", 0) <= baseline_mib + 120:
            return last
        time.sleep(0.4)
    return last


def run_backend(
    provider: str,
    base_cfg: Dict[str, Any],
    repeats: int,
    label: str = "",
    extra_cfg: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    label = label or provider
    cfg = dict(base_cfg)
    cfg["provider"] = provider
    if extra_cfg:
        cfg.update(extra_cfg)
    print(f"\n========== 后端：{label} ==========", flush=True)

    idle_before = wait_vram_idle()
    print("显存（启动前空闲）:", idle_before, flush=True)

    tr = pw.create_translator(cfg)
    print("实现类:", type(tr).__name__, flush=True)

    t0 = time.perf_counter()
    ok, msg = tr.ensure_running(wait=120.0, log=lambda m: print("  [log]", m, flush=True))
    ensure_sec = time.perf_counter() - t0
    print(f"ensure_running: ok={ok} {ensure_sec:.2f}s | {msg}", flush=True)
    if not ok:
        return {"provider": provider, "ok": False, "error": msg}

    t0 = time.perf_counter()
    wok, wmsg = tr.warmup(warm_stream=True)
    warmup_sec = time.perf_counter() - t0
    print(f"warmup: ok={wok} {warmup_sec:.2f}s | {wmsg}", flush=True)
    if not wok:
        return {"provider": provider, "ok": False, "error": wmsg}

    loaded = gpu_mem()
    ps = ollama_ps() if provider == "ollama" else None
    print("显存（双模型驻留）:", loaded, flush=True)
    if ps is not None:
        print("ollama ps:", ps, flush=True)

    # ---- 普通翻译 ----
    trans_results: List[Dict[str, Any]] = []
    all_times: List[float] = []
    for case in TRANSLATE_CASES:
        runs: List[float] = []
        out = ""
        for i in range(repeats):
            t0 = time.perf_counter()
            out = tr.translate(case["text"], case["src"], case["tgt"], case.get("context", ""))
            runs.append(time.perf_counter() - t0)
        med = statistics.median(runs)
        all_times.extend(runs)
        trans_results.append(
            {
                "id": case["id"],
                "src": case["src"],
                "tgt": case["tgt"],
                "text": case["text"],
                "context": case.get("context", ""),
                "runs_sec": [round(x, 3) for x in runs],
                "median_sec": round(med, 3),
                "output": out,
            }
        )
        print(f"[translate] {case['id']:<14} median={med:.3f}s  out={out}", flush=True)

    # ---- 同传增量 ----
    stream_results: List[Dict[str, Any]] = []
    stream_times: List[float] = []
    for case in STREAM_CASES:
        partial_runs: List[float] = []
        final_runs: List[float] = []
        partial_out = ""
        final_out = ""
        for i in range(repeats):
            t0 = time.perf_counter()
            partial_out = tr.translate_stream(
                case["src"], case["tgt"], case["prev_tgt"], case.get("context", ""), final=False
            )
            partial_runs.append(time.perf_counter() - t0)
            t0 = time.perf_counter()
            final_out = tr.translate_stream(
                case["src"], case["tgt"], case["prev_tgt"], case.get("context", ""), final=True
            )
            final_runs.append(time.perf_counter() - t0)
        pm, fm = statistics.median(partial_runs), statistics.median(final_runs)
        stream_times.extend(partial_runs + final_runs)
        stream_results.append(
            {
                "id": case["id"],
                "src": case["src"],
                "tgt": case["tgt"],
                "prev_tgt": case["prev_tgt"],
                "context": case.get("context", ""),
                "partial_median_sec": round(pm, 3),
                "final_median_sec": round(fm, 3),
                "partial_runs_sec": [round(x, 3) for x in partial_runs],
                "final_runs_sec": [round(x, 3) for x in final_runs],
                "partial_output": partial_out,
                "final_output": final_out,
            }
        )
        print(
            f"[stream]    {case['id']:<14} partial={pm:.3f}s final={fm:.3f}s | "
            f"P={partial_out!r} F={final_out!r}",
            flush=True,
        )

    # ---- 卸载并确认显存释放 ----
    tr.unload()
    time.sleep(1.0)
    idle_after = wait_vram_idle(timeout=25.0)

    delta_used = loaded.get("used_mib", 0) - idle_before.get("used_mib", 0)

    result: Dict[str, Any] = {
        "provider": label,
        "ok": True,
        "impl": type(tr).__name__,
        "idle_before": idle_before,
        "loaded_gpu_mem": loaded,
        "idle_after_unload": idle_after,
        "vram_delta_mib": delta_used,
        "ollama_ps": ps,
        "load": {
            "ensure_running_sec": round(ensure_sec, 2),
            "warmup_sec": round(warmup_sec, 2),
            "total_sec": round(ensure_sec + warmup_sec, 2),
        },
        "translate": trans_results,
        "stream": stream_results,
        "summary": {
            "translate_median_sec": round(statistics.median(all_times), 3),
            "translate_mean_sec": round(statistics.mean(all_times), 3),
            "translate_max_sec": round(max(all_times), 3),
            "stream_median_sec": round(statistics.median(stream_times), 3),
            "stream_mean_sec": round(statistics.mean(stream_times), 3),
            "stream_max_sec": round(max(stream_times), 3),
            "repeats": repeats,
        },
    }
    print("卸载后显存:", idle_after, flush=True)
    return result


def _write_compare_md(results: List[Dict[str, Any]], path: Path) -> None:
    lines: List[str] = ["# Ollama vs llama.cpp 译文对照", ""]
    by = {r["provider"]: r for r in results if r.get("ok")}
    # 翻译对照
    lines.append("## 普通翻译")
    lines.append("")
    if all(k in by for k in ("ollama", "llamacpp")):
        o = {x["id"]: x for x in by["ollama"]["translate"]}
        l = {x["id"]: x for x in by["llamacpp"]["translate"]}
        for cid in [x["id"] for x in TRANSLATE_CASES]:
            if cid not in o or cid not in l:
                continue
            lines.append(f"### {cid}")
            lines.append(f"- 原文：{o[cid]['text']}")
            if o[cid].get("context"):
                lines.append(f"- 上下文：{o[cid]['context']}")
            lines.append(f"- Ollama（{o[cid]['median_sec']}s）：{o[cid]['output']}")
            lines.append(f"- llama.cpp（{l[cid]['median_sec']}s）：{l[cid]['output']}")
            lines.append("")
    else:
        lines.append("（缺少某个后端的结果）")
    lines.append("## 同传增量")
    lines.append("")
    if all(k in by for k in ("ollama", "llamacpp")):
        o = {x["id"]: x for x in by["ollama"]["stream"]}
        l = {x["id"]: x for x in by["llamacpp"]["stream"]}
        for cid in [x["id"] for x in STREAM_CASES]:
            if cid not in o or cid not in l:
                continue
            lines.append(f"### {cid}")
            lines.append(f"- 原文：{o[cid]['src']}（prev：{o[cid]['prev_tgt']}）")
            lines.append(
                f"- Ollama：partial（{o[cid]['partial_median_sec']}s）{o[cid]['partial_output']} ｜ "
                f"final（{o[cid]['final_median_sec']}s）{o[cid]['final_output']}"
            )
            lines.append(
                f"- llama.cpp：partial（{l[cid]['partial_median_sec']}s）{l[cid]['partial_output']} ｜ "
                f"final（{l[cid]['final_median_sec']}s）{l[cid]['final_output']}"
            )
            lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["ollama", "llamacpp"], default=None)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--tag", default="")
    ap.add_argument("--with-ngl24", action="store_true", help="额外测 llama.cpp 仅 24 层上卡（省显存档）")
    args = ap.parse_args()

    mt_cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))["mt"]

    providers = [args.only] if args.only else ["ollama", "llamacpp"]
    results: List[Dict[str, Any]] = []
    for p in providers:
        try:
            res = run_backend(p, mt_cfg, max(1, args.repeats))
        except Exception as exc:
            import traceback

            traceback.print_exc()
            res = {"provider": p, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        results.append(res)
        time.sleep(1.5)
    if args.with_ngl24 and not args.only:
        try:
            res = run_backend(
                "llamacpp", mt_cfg, max(1, args.repeats), label="llamacpp-ngl24", extra_cfg={"llamacpp_ngl": 24}
            )
        except Exception as exc:
            import traceback

            traceback.print_exc()
            res = {"provider": "llamacpp-ngl24", "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        results.append(res)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out_json = REPORT_DIR / "bench_mt_backends.json"
    out_json.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    compare_md = REPORT_DIR / "mt_outputs_compare.md"
    _write_compare_md(results, compare_md)
    print(f"\n结果已写入：{out_json}")
    print(f"译文对照：{compare_md}")


if __name__ == "__main__":
    main()
