# -*- coding: utf-8 -*-
"""ipc_server.py —— Python sidecar 的 stdio JSONL 控制面

协议（每行一条 JSON，UTF-8）：
  请求   {"id": 12, "cmd": "start_pipeline", "params": {...}}
  响应   {"id": 12, "ok": true, "data": {...}}
         {"id": 12, "ok": false, "error": "..."}
  事件   {"event": "subtitle", "data": {"type": "subtitle", ...}}

复用 web_server.py 的全部业务函数（start_pipeline / 录制 / 纪要 / 术语表 / 配置校验），
不监听任何端口；事件由 web_server 的 EventBus 泵出后写到 stdout。
"""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import audio_devices as ad
import config_util
import web_server as ws

STATE = ws.STATE


class CmdError(Exception):
    """命令级错误（会转成 {"ok": false, "error": ...} 响应）。"""


# ---------------------------------------------------------------------------
# 输出（线程安全）
# ---------------------------------------------------------------------------
_out_lock = threading.Lock()
_out_stream = sys.stdout


def emit(obj: Dict[str, Any]) -> None:
    """线程安全写一行 JSON。若输出流编码不是 UTF-8（如 GBK 控制台），退回 ASCII 转义保证响应发出。"""
    with _out_lock:
        for ascii_only in (False, True):
            try:
                line = json.dumps(obj, ensure_ascii=ascii_only) + "\n"
            except Exception:
                continue
            try:
                _out_stream.write(line)
                _out_stream.flush()
                return
            except UnicodeEncodeError:
                continue
            except Exception:
                return


def emit_event(ev: Dict[str, Any]) -> None:
    """STATE.broadcast 的替代：把事件直接写到 stdout 给 Tauri 侧。"""
    etype = str(ev.get("type") or "message")
    emit({"event": etype, "data": ev})


# ---------------------------------------------------------------------------
# 业务处理
# ---------------------------------------------------------------------------
def _state_payload() -> Dict[str, Any]:
    r = STATE.recorder
    active = bool(r is not None and getattr(r, "active", False))
    return {
        "running": bool(STATE.running),
        "paused": bool(STATE.paused),
        "status": str(STATE.status or "空闲"),
        "recording": active,
        "record_count": int(r.count) if active else 0,
        "summary_running": bool(STATE.summary_running),
    }


def _devices_payload() -> Dict[str, Any]:
    refresh = not STATE.running  # 运行中不重初始化 PortAudio，避免打断采集流
    ins = [
        {"index": d.index, "name": d.name, "label": d.label}
        for d in ad.input_devices(refresh=refresh)
    ]
    outs = [
        {"index": d.index, "name": d.name, "label": d.label}
        for d in ad.output_devices()
    ]
    return {"inputs": ins, "outputs": outs, "refresh": refresh}


def _h_ping(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "pong": True,
        "pid": os.getpid(),
        "app_root": str(config_util.ROOT),
        "data_dir": str(config_util.DATA_DIR),
        "time": time.time(),
    }


def _h_get_state(p: Dict[str, Any]) -> Dict[str, Any]:
    return _state_payload()


def _h_get_config(p: Dict[str, Any]) -> Dict[str, Any]:
    return ws._mask_cfg(STATE.cfg)


def _h_update_config(p: Dict[str, Any]) -> Dict[str, Any]:
    body = p.get("config") if isinstance(p.get("config"), dict) else p
    if not isinstance(body, dict) or not body:
        return {"ok": True}
    body = copy.deepcopy(body)
    # 回传的脱敏占位符不覆盖真实密钥
    for section, key in ws.SECRET_PATHS:
        sec = body.get(section)
        if isinstance(sec, dict) and sec.get(key) == ws.MASK:
            sec.pop(key, None)
    err = ws._validate_cfg_update(body)
    if err:
        raise CmdError(err)
    with STATE._state_lock:
        STATE.cfg = ws.deep_merge(STATE.cfg, body)
        ws.save_config(STATE.cfg)
        # 运行中的流水线共享最新配置：TTS 语速/积压阈值等在此后立即生效，
        # 无需重启翻译（换引擎/模型/ASR 等仍需重开翻译）。
        w = STATE.worker
        if w is not None:
            try:
                w.cfg = STATE.cfg
            except Exception:
                pass
    return {"ok": True}


def _h_list_devices(p: Dict[str, Any]) -> Dict[str, Any]:
    return _devices_payload()


def _h_test_device(p: Dict[str, Any]) -> Dict[str, Any]:
    try:
        idx = int(p.get("index", 0))
    except (TypeError, ValueError):
        raise CmdError("index 必须是整数")
    r = ws.test_output_device(idx)
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "播放失败"))
    return {"ok": True}


_CLOUD_MODEL_PRESETS: Dict[str, list] = {
    "openai": [
        "gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "deepseek-chat",
        "qwen-plus", "qwen-turbo", "glm-4-flash", "moonshot-v1-8k",
    ],
    "deepl": ["default"],
}


def _local_gguf_models() -> list:
    """列出应用目录 models/llm 下的 GGUF 模型（相对应用根目录的 POSIX 路径）。"""
    out: list = []
    seen = set()
    bases = [config_util.ROOT]
    try:
        if config_util.DATA_DIR.resolve() not in [b.resolve() for b in bases]:
            bases.append(config_util.DATA_DIR)
    except Exception:
        pass
    for base in bases:
        d = Path(base) / "models" / "llm"
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.gguf")):
            try:
                rel = p.resolve().relative_to(Path(base).resolve()).as_posix()
            except Exception:
                rel = str(p)
            key = str(p.resolve()).lower()
            if key not in seen:
                seen.add(key)
                out.append(rel)
    return out


def _h_list_models(p: Dict[str, Any]) -> Dict[str, Any]:
    """按引擎返回可选模型列表。

    params:
      role      "mt"（翻译，默认）或 "summary"（会议纪要）
      provider  可选；不传时取对应角色当前配置的 provider
    返回 {"models": [...], "provider": "..."}；本地 llama.cpp 直接扫描 models/llm，
    不会启动推理进程；Ollama 需服务可达。
    """
    role = str(p.get("role") or "mt").lower()
    mt_cfg = dict(STATE.cfg.get("mt", {}) or {})
    sm_cfg = dict(STATE.cfg.get("summary", {}) or {})
    provider = str(p.get("provider") or "").strip().lower()
    if not provider:
        provider = str((sm_cfg if role == "summary" else mt_cfg).get("provider") or "llamacpp").lower()
    if provider in ("llama.cpp", "llama_cpp", "llama-server"):
        provider = "llamacpp"
    if provider == "translator":
        # 复用翻译模型：可选列表由翻译后端决定
        provider = str(mt_cfg.get("provider") or "llamacpp").lower()
        if provider in ("llama.cpp", "llama_cpp", "llama-server"):
            provider = "llamacpp"
    if provider == "llamacpp":
        models = _local_gguf_models()
        if not models:
            raise CmdError("未找到 GGUF 模型文件（models/llm）")
        return {"provider": "llamacpp", "models": models}
    if provider == "ollama":
        cfg = dict(mt_cfg)
        cfg["provider"] = "ollama"
        if role == "summary":
            cfg["base_url"] = sm_cfg.get("base_url") or cfg.get("base_url")
            cfg["model"] = sm_cfg.get("model") or cfg.get("model")
        tr = ws.pw.create_translator(cfg)
        ok, msg = tr.ping()
        if not ok:
            ok, msg = tr.ensure_running(wait=25.0)
        if not ok:
            raise CmdError(str(msg or "Ollama 未就绪"))
        return {"provider": "ollama", "models": list(tr.list_models() or [])}
    if provider in _CLOUD_MODEL_PRESETS:
        return {"provider": provider, "models": list(_CLOUD_MODEL_PRESETS[provider])}
    raise CmdError(f"未知的模型类型：{provider}")


def _h_start_pipeline(p: Dict[str, Any]) -> Dict[str, Any]:
    return ws.start_pipeline()


def _h_stop_pipeline(p: Dict[str, Any]) -> Dict[str, Any]:
    return ws.stop_pipeline()


def _h_pause_toggle(p: Dict[str, Any]) -> Dict[str, Any]:
    r = ws.pause_pipeline()
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "未在运行"))
    return {"paused": bool(r.get("paused"))}


def _h_start_record(p: Dict[str, Any]) -> Dict[str, Any]:
    from_index: Optional[int] = None
    from_ts: Optional[float] = None
    raw = p.get("from_index")
    if raw is not None:
        try:
            from_index = int(raw)
        except (TypeError, ValueError):
            raise CmdError("from_index 必须是整数或 null")
    raw_ts = p.get("from_ts")
    if raw_ts is not None:
        try:
            from_ts = float(raw_ts)
        except (TypeError, ValueError):
            raise CmdError("from_ts 必须是数字或 null")
    r = ws.start_record(from_index, from_ts)
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "无法开始录制"))
    return r


def _h_record_prebuffer(p: Dict[str, Any]) -> Dict[str, Any]:
    return ws.record_prebuffer()


def _h_stop_record(p: Dict[str, Any]) -> Dict[str, Any]:
    r = ws.stop_record()
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "保存录制失败"))
    return r


def _h_list_record_files(p: Dict[str, Any]) -> Dict[str, Any]:
    return {"files": ws.record_files()}


def _h_read_record_file(p: Dict[str, Any]) -> Dict[str, Any]:
    name = str(p.get("name") or "").strip()
    if not name:
        raise CmdError("缺少文件名")
    d = ws._record_dir().resolve()
    target = (d / name).resolve()
    try:
        target.relative_to(d)
    except Exception:
        raise CmdError("文件不在录制目录内")
    if not target.is_file():
        raise CmdError("文件不存在")
    try:
        if target.stat().st_size > 8 * 1024 * 1024:
            raise CmdError("文件过大（>8MB）")
        content = target.read_text(encoding="utf-8-sig", errors="replace")
    except CmdError:
        raise
    except Exception as exc:
        raise CmdError(f"读取失败：{exc}")
    return {"name": target.name, "content": content}


def _h_generate_summary(p: Dict[str, Any]) -> Dict[str, Any]:
    r = ws.generate_summary()
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "无法生成纪要"))
    return {"ok": True}


def _h_get_glossary(p: Dict[str, Any]) -> Dict[str, Any]:
    r = ws.glossary_read()
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "读取术语表失败"))
    return {"path": r.get("path"), "data": r.get("data") or {}}


def _h_save_glossary(p: Dict[str, Any]) -> Dict[str, Any]:
    data = p.get("data")
    if not isinstance(data, dict):
        raise CmdError("术语表必须是 JSON 对象")
    r = ws.glossary_write(data)
    if not r.get("ok"):
        raise CmdError(str(r.get("error") or "保存术语表失败"))
    return {"path": r.get("path")}


COMMANDS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "ping": _h_ping,
    "get_state": _h_get_state,
    "get_config": _h_get_config,
    "update_config": _h_update_config,
    "list_devices": _h_list_devices,
    "test_device": _h_test_device,
    "list_models": _h_list_models,
    "start_pipeline": _h_start_pipeline,
    "stop_pipeline": _h_stop_pipeline,
    "pause_toggle": _h_pause_toggle,
    "start_record": _h_start_record,
    "stop_record": _h_stop_record,
    "record_prebuffer": _h_record_prebuffer,
    "list_record_files": _h_list_record_files,
    "read_record_file": _h_read_record_file,
    "generate_summary": _h_generate_summary,
    "get_glossary": _h_get_glossary,
    "save_glossary": _h_save_glossary,
}


# 可能阻塞几秒的命令放后台线程执行，主循环继续读后续请求/及时响应 shutdown
ASYNC_COMMANDS = {"list_models"}


def _exec(rid: Any, fn: Callable[[Dict[str, Any]], Dict[str, Any]], params: Dict[str, Any]) -> None:
    try:
        res = fn(params)
        if isinstance(res, dict) and res.get("ok") is False:
            emit({"id": rid, "ok": False, "error": str(res.get("error") or "操作失败"), "data": res})
        else:
            emit({"id": rid, "ok": True, "data": res})
    except CmdError as exc:
        emit({"id": rid, "ok": False, "error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        emit({"id": rid, "ok": False, "error": f"{type(exc).__name__}: {exc}"})


def _handle_line(line: str) -> bool:
    """处理一行请求；返回 False 表示需要退出（shutdown）。"""
    try:
        req = json.loads(line)
    except Exception:
        emit({"id": None, "ok": False, "error": "invalid json"})
        return True
    if not isinstance(req, dict):
        emit({"id": None, "ok": False, "error": "request must be object"})
        return True
    rid = req.get("id")
    cmd = str(req.get("cmd") or "").strip()
    params = req.get("params")
    if not isinstance(params, dict):
        params = {}

    if cmd == "shutdown":
        if rid is not None:
            emit({"id": rid, "ok": True, "data": {"ok": True}})
        return False

    fn = COMMANDS.get(cmd)
    if fn is None:
        emit({"id": rid, "ok": False, "error": f"unknown command: {cmd}"})
        return True
    if cmd in ASYNC_COMMANDS:
        threading.Thread(target=_exec, args=(rid, fn, params), name=f"cmd-{cmd}", daemon=True).start()
    else:
        _exec(rid, fn, params)
    return True


def serve(out_stream=None) -> int:
    global _out_stream
    if out_stream is not None:
        _out_stream = out_stream

    # 事件出口：拦截 web_server 的 broadcast，改写到 stdout 协议流
    STATE.broadcast = emit_event  # type: ignore[method-assign]

    # 启动 EventBus 泵（字幕落盘/录制/历史/广播都在这条线程里）
    threading.Thread(target=ws._event_pump, name="event-pump", daemon=True).start()

    emit({"event": "engine_ready", "data": {"pid": os.getpid(), "data_dir": str(config_util.DATA_DIR)}})

    stdin = sys.stdin
    try:
        stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass
    for raw in stdin:
        line = (raw or "").strip()
        if not line:
            continue
        if not _handle_line(line):
            break

    # stdin EOF 或 shutdown：停掉流水线，释放资源
    try:
        if STATE.running and STATE.worker is not None:
            STATE.worker.stop()
    except Exception:
        pass
    try:
        if STATE.worker is not None:
            tr = getattr(STATE.worker, "translator", None)
            if tr is not None and hasattr(tr, "unload"):
                tr.unload()
    except Exception:
        pass
    return 0
