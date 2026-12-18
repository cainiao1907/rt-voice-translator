# -*- coding: utf-8 -*-
"""web_server.py —— 本地 Web 界面服务

用标准库 http.server 起一个本地 HTTP 服务，桥接 Web UI 与翻译核心：

  REST API（控制 / 配置 / 设备）
  SSE      （实时字幕 / 日志 / 状态事件流）

零额外依赖（http.server + threading）。翻译核心（pipeline_worker /
audio_devices / recorder / llm_client / summarizer）全部复用，仅 UI 换成 Web 渲染。

启动：python web_server.py [--port 8765] [--open]
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, quote, urlparse

if getattr(sys, "frozen", False):
    # 冻结后：应用根目录 = RT_APP_DIR 或 exe 目录（外部 cache/models 都在那里）
    ROOT = Path(os.environ.get("RT_APP_DIR") or Path(sys.executable).resolve().parent).resolve()
else:
    ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import audio_devices as ad  # noqa: E402
import llm_client  # noqa: E402
import pipeline_worker as pw  # noqa: E402
import recorder as rec  # noqa: E402
import summarizer  # noqa: E402
from config_util import deep_merge, load_config, save_config  # noqa: E402

WEBUI_DIR = ROOT / "webui"
CACHE_ROOT = (ROOT / "cache").resolve()
MASK = "********"
SECRET_PATHS = (("mt", "cloud_api_key"), ("summary", "api_key"))
MAX_JSON_BYTES = 1 << 20  # 单次请求体上限 1 MiB
MAX_DRAIN_BYTES = 8 << 20  # 拒绝请求时最多排空 8 MiB，避免客户端写入中断
ALLOWED_HOSTS: Set[str] = set()
ALLOWED_ORIGINS: Set[str] = set()
ENFORCE_HOST_CHECK = True  # 回环绑定时强制 Host 白名单；显式绑非回环地址时关闭

# SSE 事件码
SSE_STATUS = "status"
SSE_LOG = "log"
SSE_SUBTITLE = "subtitle"


class AppState:
    """持有运行状态：worker、bus、配置、SSE 客户端、录制、纪要。"""

    def __init__(self) -> None:
        self.cfg: Dict[str, Any] = load_config()
        self.worker: Optional[pw.PipelineWorker] = None
        self.bus: Optional[pw.EventBus] = None
        self.worker_thread: Optional[threading.Thread] = None
        self.running = False
        self.paused = False
        self.status = "空闲"
        self.clients: List["queue.Queue[Dict[str, Any]]"] = []
        self._lock = threading.Lock()      # 保护 SSE 客户端列表
        self._state_lock = threading.RLock()  # 保护控制面状态迁移（start/stop/record/summary）
        self.token = secrets.token_urlsafe(24)  # 写入页面，修改类接口必须携带
        # 录制与纪要
        self.recorder: Optional[rec.SessionRecorder] = None
        self.history: List[Dict[str, Any]] = []
        self.history_max = 500
        self.record_path: Optional[Path] = None
        self.summary_running = False

    # -- SSE 广播 ------------------------------------------------------
    def add_client(self) -> "queue.Queue[Dict[str, Any]]":
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=500)
        with self._lock:
            self.clients.append(q)
        return q

    def remove_client(self, q: "queue.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            try:
                self.clients.remove(q)
            except ValueError:
                pass

    def broadcast(self, ev: Dict[str, Any]) -> None:
        with self._lock:
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait(ev)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(ev)
                except Exception:
                    pass

    def push_log(self, msg: str, level: str = "info") -> None:
        pw.write_log_file(msg, level)
        self.broadcast({"type": SSE_LOG, "level": level, "msg": msg, "ts": time.time()})


STATE = AppState()


def _is_in_cache(path: Path) -> bool:
    try:
        path.resolve().relative_to(CACHE_ROOT)
        return True
    except Exception:
        return False


def _record_dir() -> Path:
    """录制/纪要输出目录：必须位于项目 cache 下，否则回退默认目录。"""
    raw = STATE.cfg.get("record", {}).get("dir") or ""
    default = CACHE_ROOT / "records"
    if not raw:
        return default
    p = Path(str(raw)).expanduser()
    return p.resolve() if _is_in_cache(p) else default


def _mask_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """返回脱敏后的配置副本（密钥不回显给前端）。"""
    out = json.loads(json.dumps(cfg))
    for section, key in SECRET_PATHS:
        sec = out.get(section)
        if isinstance(sec, dict) and sec.get(key):
            sec[key] = MASK
    return out


def _validate_cfg_update(body: Dict[str, Any]) -> Optional[str]:
    """校验更新配置里的关键字段类型与可被利用读写文件的路径。"""
    for section in ("mt", "record", "summary", "queue", "asr", "audio", "tts", "speaker"):
        if section in body and not isinstance(body[section], dict):
            return f"{section} 必须是对象"
    checks = []
    if "glossary" in body.get("mt", {}):
        checks.append(("mt.glossary", body["mt"]["glossary"]))
    if "dir" in body.get("record", {}):
        checks.append(("record.dir", body["record"]["dir"]))
    if "cache_dir" in body:
        checks.append(("cache_dir", body["cache_dir"]))
    for name, val in checks:
        if not isinstance(val, str) or not val.strip():
            return f"{name} 必须是非空字符串"
        if not _is_in_cache(Path(val).expanduser()):
            return f"{name} 只能位于项目 cache 目录内"
    return None


def _record_line(ev: Dict[str, Any]) -> None:
    """字幕落盘 + 历史缓冲（与 Tkinter 版 _record_line 行为一致）。"""
    src = (ev.get("src") or "").strip()
    tgt = (ev.get("tgt") or "").strip()
    if not src and not tgt:
        return
    spk = int(ev.get("speaker") or 0)
    ts = time.time()
    STATE.history.append({"src": src, "tgt": tgt, "speaker": spk, "ts": ts})
    if len(STATE.history) > STATE.history_max:
        del STATE.history[: len(STATE.history) - STATE.history_max]

    err: Optional[Exception] = None
    added = False
    count = 0
    with STATE._state_lock:
        r = STATE.recorder
        if r is not None and getattr(r, "active", False):
            try:
                r.add({"src": src, "tgt": tgt, "speaker": spk}, ts=ts)
                added = True
                count = r.count
            except Exception as exc:
                err = exc
    if err is not None:
        STATE.push_log(f"录制写入失败：{err}", "error")
        stop_record(silent=True)
    elif added:
        STATE.broadcast({"type": "record_state", "recording": True, "count": count})


def _event_pump() -> None:
    """后台轮询 EventBus：字幕写录制/历史，事件广播给所有 SSE 客户端。"""
    while True:
        try:
            if STATE.bus is not None:
                for ev in STATE.bus.drain():
                    if ev.get("type") == "subtitle" and not ev.get("partial"):
                        _record_line(ev)
                    STATE.broadcast(ev)
        except Exception:
            pass
        time.sleep(0.08)


# ---------------------------------------------------------------------------
# 翻译控制
# ---------------------------------------------------------------------------
def _build_options(cfg: Dict[str, Any]) -> pw.PipelineOptions:
    dev_in = ad.resolve_device(
        cfg.get("audio", {}).get("input_device_index"),
        cfg.get("audio", {}).get("input_device_name", ""),
        want_input=True,
    )
    dev_out = ad.resolve_device(
        cfg.get("audio", {}).get("output_device_index"),
        cfg.get("audio", {}).get("output_device_name", ""),
        want_input=False,
    )
    mt = cfg.get("mt", {})
    return pw.PipelineOptions(
        input_device=dev_in.index if dev_in else 0,
        output_device=dev_out.index if dev_out else 0,
        input_name=dev_in.name if dev_in else "",
        output_name=dev_out.name if dev_out else "",
        speak=bool(cfg.get("tts", {}).get("enabled", True)),
        source_lang=mt.get("source_lang", "auto"),
        target_lang=mt.get("target_lang", "zh"),
        asr_model=cfg.get("asr", {}).get("model", "large-v3-turbo"),
        asr_device=cfg.get("asr", {}).get("device", "cuda"),
        asr_compute=cfg.get("asr", {}).get("compute_type", "int8_float16"),
        ollama_model=mt.get("model", "hy-mt3:7b"),
        tts_speed=float(cfg.get("tts", {}).get("speed", 1.2)),
        max_pending=int(cfg.get("queue", {}).get("max_pending", 12)),
    )


def start_pipeline() -> Dict[str, Any]:
    with STATE._state_lock:
        if STATE.running:
            return {"ok": False, "error": "已经在运行"}
        cfg = STATE.cfg
        dev_in = ad.resolve_device(
            cfg.get("audio", {}).get("input_device_index"),
            cfg.get("audio", {}).get("input_device_name", ""),
            want_input=True,
        )
        dev_out = ad.resolve_device(
            cfg.get("audio", {}).get("output_device_index"),
            cfg.get("audio", {}).get("output_device_name", ""),
            want_input=False,
        )
        if dev_in is None or dev_out is None:
            return {"ok": False, "error": "请先选择输入与输出设备"}
        if dev_in.index == dev_out.index:
            return {"ok": False, "error": "输入与输出不能是同一设备"}

        options = _build_options(cfg)
        bus = pw.EventBus()
        worker = pw.PipelineWorker(cfg, options, bus)
        STATE.bus = bus
        STATE.worker = worker
        STATE.running = True
        STATE.paused = False
        STATE.status = "监听中"

        def run() -> None:
            try:
                worker.start()
            except Exception as exc:
                bus.put(pw.ev_log(f"启动失败：{exc}", "error"))
                bus.put(pw.ev_status("错误"))
            finally:
                with STATE._state_lock:
                    if STATE.worker is worker:
                        STATE.running = False
                        STATE.status = "空闲"

        STATE.worker_thread = threading.Thread(target=run, name="pipeline", daemon=True)
        STATE.worker_thread.start()
        return {"ok": True}


def stop_pipeline() -> Dict[str, Any]:
    with STATE._state_lock:
        if not STATE.running or STATE.worker is None:
            return {"ok": True}
        worker = STATE.worker
        # 停止翻译时若仍在录制，先保存录制（静默，不自动生成纪要）
        if STATE.recorder is not None and getattr(STATE.recorder, "active", False):
            stop_record(silent=True)
    worker.stop()
    return {"ok": True}


def pause_pipeline() -> Dict[str, Any]:
    with STATE._state_lock:
        if not STATE.running or STATE.worker is None:
            return {"ok": False, "error": "未在运行"}
        if STATE.paused:
            STATE.worker.resume()
            STATE.paused = False
            STATE.status = "监听中"
        else:
            STATE.worker.pause()
            STATE.paused = True
            STATE.status = "已暂停"
        return {"ok": True, "paused": STATE.paused}


# ---------------------------------------------------------------------------
# 录制
# ---------------------------------------------------------------------------
def start_record(from_index: Optional[int] = None, from_ts: Optional[float] = None) -> Dict[str, Any]:
    """开始录制；from_ts（或旧的 from_index）指定从历史某句开始（补录）。

    from_ts：只补录该时刻之后的字幕句；音源用「提前缓冲」回填
    （record.prebuffer_sec，默认 60s，超出部分音频为静音、文字齐全）。
    """
    with STATE._state_lock:
        if STATE.recorder is not None and getattr(STATE.recorder, "active", False):
            return {"ok": False, "error": "已经在录制"}
        cfg = STATE.cfg
        rcfg = cfg.get("record", {}) or {}
        out_dir = _record_dir()
        mt = cfg.get("mt", {})
        src = str(mt.get("source_lang", "auto"))
        tgt = str(mt.get("target_lang", "zh"))
        r = rec.SessionRecorder(out_dir, src, tgt, want_srt=bool(rcfg.get("srt", True)))
        hist: List[Dict[str, Any]] = []
        if from_ts is not None:
            try:
                ft = float(from_ts)
                hist = [h for h in STATE.history if float(h.get("ts") or 0) >= ft]
            except Exception:
                hist = []
        elif from_index is not None:
            try:
                hist = list(STATE.history[: int(from_index) + 1])
            except Exception:
                hist = []
        try:
            path = r.start(hist, keep_max=int(rcfg.get("keep_max", 20)))
        except Exception as exc:
            return {"ok": False, "error": f"无法创建录制文件：{exc}"}
        STATE.recorder = r
        STATE.record_path = Path(path)
        # 音源录制：与字幕同一条时间轴（零点 = SessionRecorder._t0）
        wav_path = ""
        if bool(rcfg.get("wav_enabled", True)) and STATE.worker is not None:
            try:
                backfill_ts = 0.0
                if from_ts is not None:
                    backfill_ts = float(from_ts)
                elif hist:
                    backfill_ts = float(hist[0].get("ts") or 0.0)
                wav_path = STATE.worker.start_audio_capture(
                    Path(path).with_suffix(".wav"), float(r.t0), backfill_ts
                )
            except Exception as exc:
                wav_path = ""
                STATE.push_log(f"音源录制启动失败（本次只有文字）：{exc}", "warn")
        extra = ""
        if hist:
            extra = f"（含前 {len(hist)} 句）"
        if wav_path:
            extra += " · 含音源"
    STATE.push_log(f"开始录制 → {Path(path).name}{extra}")
    STATE.broadcast({"type": "record_state", "recording": True, "count": 0})
    return {"ok": True, "path": str(path), "wav": wav_path}


def stop_record(silent: bool = False) -> Dict[str, Any]:
    with STATE._state_lock:
        r = STATE.recorder
        STATE.recorder = None
        if r is None:
            return {"ok": True}
        # 先停音源（与文字同一时间轴），再收尾字幕文件
        wav = ""
        if STATE.worker is not None:
            try:
                wav = STATE.worker.stop_audio_capture() or ""
            except Exception:
                wav = ""
        try:
            path = r.stop()
        except Exception as exc:
            return {"ok": False, "error": f"保存失败：{exc}"}
        if path is None:
            return {"ok": True}
        STATE.record_path = Path(path)
    wav_note = " · 含音源" if wav else ""
    STATE.push_log(f"录制已保存（{r.count} 句{wav_note}）→ {path}")
    STATE.broadcast({"type": "record_state", "recording": False, "count": r.count})
    if not silent and STATE.cfg.get("summary", {}).get("enabled", True):
        generate_summary(record_path=STATE.record_path, count=r.count)
    return {"ok": True, "path": str(path), "wav": wav, "count": r.count}


# ---------------------------------------------------------------------------
# 会议纪要
# ---------------------------------------------------------------------------
def _summary_input(record_path: Optional[Path], count: int):
    """纪要输入：优先录制 TXT，否则本会话字幕缓冲（与 Tkinter 版一致）。"""
    meta: Dict[str, Any] = {"count": count}
    if record_path is not None and Path(record_path).exists():
        try:
            txt = Path(record_path).read_text(encoding="utf-8-sig", errors="replace")
            meta["file"] = Path(record_path).name
            return txt, meta
        except Exception:
            pass
    hist = list(STATE.history)
    if not hist:
        return "", meta
    lines: List[str] = []
    for h in hist:
        spk = f"说话人{int(h['speaker'])} " if h.get("speaker") else ""
        if h.get("src"):
            lines.append(f"{spk}原文：{h['src']}")
        if h.get("tgt"):
            lines.append(f"译文：{h['tgt']}")
        lines.append("")
    meta["count"] = len(hist)
    meta["file"] = "（本会话缓冲）"
    return "\n".join(lines), meta


def generate_summary(record_path: Optional[Path] = None, count: int = 0) -> Dict[str, Any]:
    """后台生成会议纪要，完成后通过 SSE 推送结果。"""
    with STATE._state_lock:
        if STATE.summary_running:
            return {"ok": False, "error": "已有纪要生成任务在进行中"}
        STATE.summary_running = True
    try:
        transcript, meta = _summary_input(record_path, count)
        if not (transcript or "").strip():
            raise ValueError("没有可生成纪要的内容（先录制一段，或本会话已有字幕）")
    except Exception as exc:
        with STATE._state_lock:
            STATE.summary_running = False
        msg = str(exc)
        if isinstance(exc, ValueError):
            return {"ok": False, "error": msg}
        return {"ok": False, "error": f"准备纪要输入失败：{msg}"}

    STATE.push_log("正在生成会议纪要 …（后台进行，完成后自动推送）")

    def work() -> None:
        client = None
        try:
            scfg = dict(STATE.cfg.get("summary", {}) or {})
            translator = STATE.worker.translator if STATE.worker is not None else None
            client = llm_client.LLMClient(scfg, translator=translator)
            ok, msg = client.ping()
            if not ok:
                raise RuntimeError(msg)
            md = summarizer.generate_summary(
                client, transcript, meta=meta,
                lang=str(scfg.get("lang", "zh")),
                max_input_chars=int(scfg.get("max_input_chars", 16000)),
            )
            out_dir = _record_dir()
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            md_path = out_dir / f"{stamp}_纪要.md"
            summarizer.write_markdown(md, str(md_path))
            STATE.push_log(f"会议纪要已生成 → {md_path}", "ok")
            STATE.broadcast({"type": "summary_done", "markdown": md, "path": str(md_path)})
        except Exception as exc:
            STATE.push_log(f"生成会议纪要失败：{exc}", "error")
            STATE.broadcast({"type": "summary_error", "error": str(exc)})
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            with STATE._state_lock:
                STATE.summary_running = False

    threading.Thread(target=work, name="summary", daemon=True).start()
    return {"ok": True}


# ---------------------------------------------------------------------------
# 辅助：设备测试 / 录制文件 / 术语表
# ---------------------------------------------------------------------------
def test_output_device(index: int) -> Dict[str, Any]:
    try:
        ad.play_test_tone(int(index), freq=880.0, duration=0.7)
        STATE.push_log(f"已向设备 #{index} 播放测试音")
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": f"播放失败：{exc}"}


def record_files() -> List[Dict[str, Any]]:
    """列出录制目录里的 .txt 及同名 .srt/.wav（按时间倒序，最多 50 份）。"""
    d = _record_dir()
    if not d.exists():
        return []
    out: List[Dict[str, Any]] = []
    try:
        items = sorted(d.glob("*.txt"), key=lambda x: x.stat().st_mtime, reverse=True)[:50]
    except Exception:
        return []
    for p in items:
        srt = p.with_suffix(".srt")
        wav = p.with_suffix(".wav")
        st = p.stat()
        out.append({
            "name": p.name,
            "has_srt": srt.exists(),
            "has_wav": wav.exists(),
            "wav_size": wav.stat().st_size if wav.exists() else 0,
            "size": st.st_size,
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
        })
    return out


def record_prebuffer() -> Dict[str, Any]:
    """「从某句开始录制」的数据源：提前缓冲范围 + 可选的历史句列表。

    只有缓冲窗口内的句子才能保证音源完整；更早的句子仍可从那里开始
    （音频从缓冲起点开始、文字齐全，之前是静音）。
    """
    w = STATE.worker
    if w is None:
        return {"available": False, "sentences": []}
    start, end = w.prebuffer_range()
    if not start:
        return {"available": False, "sentences": []}
    sentences = [
        {"ts": float(h.get("ts") or 0), "src": h.get("src") or "", "tgt": h.get("tgt") or ""}
        for h in STATE.history
        if float(h.get("ts") or 0) >= start
    ][-50:]
    return {
        "available": True,
        "start": start,
        "end": end,
        "window_sec": round(end - start, 1),
        "sentences": sentences,
    }


def _glossary_path() -> Path:
    raw = STATE.cfg.get("mt", {}).get("glossary") or ""
    default = CACHE_ROOT / "glossary.json"
    if not raw:
        return default
    p = Path(str(raw)).expanduser()
    return p.resolve() if _is_in_cache(p) else default


def glossary_read() -> Dict[str, Any]:
    p = _glossary_path()
    try:
        from glossary import Glossary

        # load() 会顺带把旧版示例模板迁移为空模板；用户自定义术语原样保留
        Glossary(p).load(create_if_missing=True)
        data = json.loads(p.read_text(encoding="utf-8"))
        return {"ok": True, "path": str(p), "data": data}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "data": {}}


def glossary_write(data: Dict[str, Any]) -> Dict[str, Any]:
    p = _glossary_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "path": str(p)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def list_models() -> Dict[str, Any]:
    """列当前翻译后端可用的模型（供前端刷新模型按钮）。"""
    try:
        tr = pw.create_translator(STATE.cfg.get("mt", {}))
        if getattr(tr, "name", "") == "llamacpp":
            # llama.cpp 不需要为「列模型」而启动 server：返回已配置的 GGUF 别名
            models = tr.list_models()
            if models:
                return {"ok": True, "models": models}
            return {"ok": False, "error": "未找到 llama-server.exe 或 GGUF 模型文件", "models": []}
        ok, msg = tr.ping()
        if not ok:
            return {"ok": False, "error": msg, "models": []}
        return {"ok": True, "models": tr.list_models()}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "models": []}


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "RTVoiceTranslator/1.0"

    # -- 工具 ---------------------------------------------------------
    def _json(self, obj: Any, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _allowed_hosts(self) -> Set[str]:
        if ALLOWED_HOSTS:
            return ALLOWED_HOSTS
        host, port = self.server.server_address[:2]
        return {
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
            f"{host}:{port}",
        }

    def _drain_request_body(self, max_bytes: int = 1 << 20) -> None:
        """有上限地排空未读请求体，避免提前回包导致客户端写入被重置。"""
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self.close_connection = True
            return
        if length <= 0:
            return
        remaining = min(length, max_bytes)
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        if length > max_bytes or remaining > 0:
            self.close_connection = True

    def _guard_api(self, *, mutating: bool) -> bool:
        """Host 白名单 + (POST) Content-Type/Origin/页面令牌校验，挡 CSRF 与 DNS rebinding。"""
        def deny(msg: str, code: int) -> bool:
            if mutating:
                self._drain_request_body()
            self._json({"ok": False, "error": msg}, code)
            return False

        if ENFORCE_HOST_CHECK:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in self._allowed_hosts():
                return deny("forbidden host", 403)
        if not mutating:
            return True
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return deny("Content-Type 必须是 application/json", 415)
        if ENFORCE_HOST_CHECK:
            origin = (self.headers.get("Origin") or "").strip().lower()
            origins = ALLOWED_ORIGINS or {"http://" + h for h in self._allowed_hosts()}
            if origin and origin not in origins:
                return deny("forbidden origin", 403)
        token = self.headers.get("X-RT-Token") or ""
        if not secrets.compare_digest(token, STATE.token):
            return deny("invalid token", 403)
        return True

    def _read_json(self) -> Tuple[Optional[Dict[str, Any]], int]:
        """读取 JSON 请求体：返回 (data, err_status)，err_status=0 表示成功。"""
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            return None, 400
        if length <= 0:
            return {}, 0
        if length > MAX_JSON_BYTES:
            self._drain_request_body(MAX_DRAIN_BYTES)
            return None, 413
        try:
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return None, 400
        if not isinstance(data, dict):
            return None, 400
        return data, 0

    def _read_json_body(self) -> Optional[Dict[str, Any]]:
        data, status = self._read_json()
        if status:
            msg = "请求体过大" if status == 413 else "请求体必须是合法的 JSON 对象"
            self._json({"ok": False, "error": msg}, status)
            return None
        return data

    def _serve_index(self) -> None:
        path = WEBUI_DIR / "index.html"
        if not path.exists():
            self.send_error(404, "not found")
            return
        html = path.read_text(encoding="utf-8").replace("__RT_TOKEN__", STATE.token)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, path: Path, ctype: str) -> None:
        if not path.exists():
            self.send_error(404, "not found")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _download(self, query: Dict[str, List[str]]) -> None:
        """下载录制文件（限制在录制目录内，防目录穿越）。"""
        name = (query.get("name") or [""])[0]
        if not name:
            self.send_error(400, "missing name")
            return
        d = _record_dir()
        p = (d / name).resolve()
        try:
            p.relative_to(d)
        except Exception:
            self.send_error(403, "forbidden")
            return
        if not p.exists() or not p.is_file():
            self.send_error(404, "not found")
            return
        body = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename*=UTF-8''{quote(p.name)}",
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- 日志 ---------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # 静默访问日志，避免刷屏

    # -- 路由 ---------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if not self._guard_api(mutating=False):
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/state":
            self._state()
        elif path == "/api/devices":
            self._devices()
        elif path == "/api/config":
            self._json(_mask_cfg(STATE.cfg))
        elif path == "/api/events":
            self._events()
        elif path == "/api/record/files":
            self._json({"files": record_files()})
        elif path == "/api/download":
            self._download(parse_qs(parsed.query))
        elif path == "/api/glossary":
            self._json(glossary_read())
        elif path == "/api/models":
            self._json(list_models())
        elif path in ("/", "/index.html"):
            self._serve_index()
        elif path == "/style.css":
            self._serve_file(WEBUI_DIR / "style.css", "text/css; charset=utf-8")
        elif path == "/app.js":
            self._serve_file(WEBUI_DIR / "app.js", "application/javascript; charset=utf-8")
        else:
            self.send_error(404, "not found")

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard_api(mutating=True):
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/start":
            self._json(start_pipeline())
        elif path == "/api/stop":
            self._json(stop_pipeline())
        elif path == "/api/pause":
            self._json(pause_pipeline())
        elif path == "/api/record/start":
            body = self._read_json_body()
            if body is None:
                return
            from_index = body.get("from_index")
            from_ts = body.get("from_ts")
            try:
                fi = int(from_index) if from_index is not None else None
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "from_index 无效"}, 400)
                return
            try:
                ft = float(from_ts) if from_ts is not None else None
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "from_ts 无效"}, 400)
                return
            self._json(start_record(fi, ft))
        elif path == "/api/record/stop":
            self._json(stop_record())
        elif path == "/api/summary":
            self._json(generate_summary())
        elif path == "/api/devices/test":
            body = self._read_json_body()
            if body is None:
                return
            try:
                idx = int(body.get("index", 0))
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "设备索引无效"}, 400)
                return
            self._json(test_output_device(idx))
        elif path == "/api/glossary":
            body = self._read_json_body()
            if body is None:
                return
            self._json(glossary_write(body))
        elif path == "/api/config":
            body = self._read_json_body()
            if body is None:
                return
            if body:
                # 前端回传的脱敏占位符不覆盖真实密钥
                for section, key in SECRET_PATHS:
                    sec = body.get(section)
                    if isinstance(sec, dict) and sec.get(key) == MASK:
                        sec.pop(key, None)
                err = _validate_cfg_update(body)
                if err:
                    self._json({"ok": False, "error": err}, 400)
                    return
                with STATE._state_lock:
                    STATE.cfg = deep_merge(STATE.cfg, body)
                    save_config(STATE.cfg)
            self._json({"ok": True})
        else:
            self.send_error(404, "not found")

    # -- 端点实现 -----------------------------------------------------
    def _state(self) -> None:
        r = STATE.recorder
        active = bool(r is not None and getattr(r, "active", False))
        self._json(
            {
                "running": STATE.running,
                "paused": STATE.paused,
                "status": STATE.status,
                "recording": active,
                "record_count": int(r.count) if active else 0,
                "summary_running": STATE.summary_running,
            }
        )

    def _devices(self) -> None:
        refresh = not STATE.running  # 运行中不重初始化 PortAudio，避免打断采集流
        ins = [
            {"index": d.index, "name": d.name, "label": d.label}
            for d in ad.input_devices(refresh=refresh)
        ]
        outs = [
            {"index": d.index, "name": d.name, "label": d.label}
            for d in ad.output_devices()
        ]
        self._json({"inputs": ins, "outputs": outs, "refresh": refresh})

    def _events(self) -> None:
        """SSE 事件流。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = STATE.add_client()
        try:
            # 先推一条当前状态
            self.wfile.write(
                f"data: {json.dumps({'type': SSE_STATUS, 'state': STATE.status}, ensure_ascii=False)}\n\n".encode()
            )
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                data = json.dumps(ev, ensure_ascii=False)
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except Exception:
            pass
        finally:
            STATE.remove_client(q)


def main() -> int:
    parser = argparse.ArgumentParser(description="实时语音翻译客户端 - 本地 Web 界面")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    if not WEBUI_DIR.exists():
        print(f"缺少前端目录：{WEBUI_DIR}")
        return 1

    threading.Thread(target=_event_pump, name="event-pump", daemon=True).start()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    global ENFORCE_HOST_CHECK
    if args.host in ("127.0.0.1", "localhost", "::1"):
        allowed = {
            f"127.0.0.1:{args.port}",
            f"localhost:{args.port}",
            f"[::1]:{args.port}",
        }
        ALLOWED_HOSTS.update(allowed)
        ALLOWED_ORIGINS.update("http://" + h for h in allowed)
    else:
        # 非回环绑定由用户显式选择：Host 头不可预知，跳过 Host/Origin 白名单，仍强制令牌
        ENFORCE_HOST_CHECK = False
        print(f"⚠ 绑定非回环地址 {args.host}：局域网可访问，修改类接口仍要求页面令牌。")
    url = f"http://{args.host}:{args.port}"
    print(f"本地 Web 界面已启动：{url}")
    print("按 Ctrl+C 停止服务。")

    if args.open:
        threading.Timer(1.0, lambda: __import__("webbrowser").open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if STATE.running and STATE.worker is not None:
            STATE.worker.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
