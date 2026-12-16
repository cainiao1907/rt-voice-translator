# -*- coding: utf-8 -*-
"""llm_client.py —— 通用 LLM 客户端（会议纪要等长文本生成任务）

为「会议纪要 / 摘要」这类"喂一段长文本、要一份结构化产出"的任务提供统一接口。
翻译本身仍走 pipeline_worker 的翻译后端（含同传增量、术语表等专用逻辑），
二者互不冲突 —— 这里只负责通用生成，不做翻译。

支持四种 provider（配置 / 界面上可切换）：
  llamacpp    本地 llama.cpp（llama-server + 通用 GGUF，如 qwen2.5-7b-Q4_K_M.gguf）
              不依赖 Ollama；纪要生成期间独占显存，结束后立即释放
  ollama      本地 Ollama 通用模型（/api/chat，如 qwen2.5:7b）
  openai      OpenAI 兼容云 API（/v1/chat/completions，覆盖通义/DeepSeek/OpenAI/Moonshot 等）
  translator  复用当前翻译模型（Hy-MT3，零额外依赖，但总结/纪要能力弱，仅作兜底）

llamacpp 的显存策略：8GB 卡上翻译 7B + ASR 已占约 7.5GB，无法再并存一个纪要 7B。
因此纪要开始前先卸载翻译用的 llama-server（若存在），纪要完成（close()）后
释放纪要 server；下一次翻译请求会由 LlamaCppTranslator 自动重新拉起。
"""

from __future__ import annotations

import atexit
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from llamacpp_translator import (
    _find_free_port,
    _log_dir,
    _resolve_model_path,
    _tail,
    find_llamacpp_server,
)

SUMMARY_MODELS = [
    "qwen2.5-7b-Q4_K_M.gguf",
    "qwen2.5-3b-Q4_K_M.gguf",
]


class _SummaryLlamaServer:
    """按需拉起一个 llama-server 用于会议纪要生成，close() 后释放显存。"""

    def __init__(self, cfg: Dict[str, Any]) -> None:
        cfg = dict(cfg or {})
        configured = str(cfg.get("model") or "")
        # 兼容旧配置的 ollama 模型名：解析不到文件会回退到默认 GGUF 列表
        self.exe = find_llamacpp_server(str(cfg.get("llamacpp_dir") or ""))
        self.model_path = _resolve_model_path(configured, SUMMARY_MODELS) if configured else None
        if self.model_path is None:
            self.model_path = _resolve_model_path("", SUMMARY_MODELS)
        self.alias = self.model_path.stem if self.model_path else "summary"
        self.ngl = int(cfg.get("llamacpp_ngl", 99))
        self.ctx = int(cfg.get("llamacpp_ctx", 8192))
        self.parallel = 1
        self.temperature = float(cfg.get("temperature", 0.3))
        self.timeout = float(cfg.get("timeout", 300))
        self.connect_timeout = 2.0
        self._proc: Optional[subprocess.Popen] = None
        self._log_fp = None
        self._log_path: Optional[Path] = None
        self._port = 0
        self._base = ""
        self._session: Optional[requests.Session] = None
        self._lock = threading.Lock()
        atexit.register(self.close)

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            s = requests.Session()
            s.trust_env = False  # 本地回环不走代理
            s.headers.update({"Content-Type": "application/json"})
            self._session = s
        return self._session

    def available(self) -> Tuple[bool, str]:
        if self.exe is None or not Path(self.exe).is_file():
            return False, "未找到 llama-server.exe（请检查 runtime/llama 或 llamacpp_dir）"
        if self.model_path is None or not Path(self.model_path).is_file():
            return (
                False,
                f"未找到纪要模型 GGUF（{self.model_path or 'models/llm/qwen2.5-7b-Q4_K_M.gguf'}）",
            )
        return True, f"llama.cpp 纪要模型就绪（{self.model_path.name}）"

    def _health(self, timeout: float = 1.0) -> bool:
        if not self._base:
            return False
        try:
            r = self.session.get(
                f"{self._base}/health", timeout=(self.connect_timeout, timeout)
            )
            return r.status_code == 200 and (r.json().get("status") == "ok")
        except Exception:
            return False

    def _terminate_locked(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        self._proc = None
        self._port = 0
        self._base = ""
        try:
            if self._log_fp is not None:
                self._log_fp.close()
        except Exception:
            pass
        self._log_fp = None

    def ensure(self) -> None:
        """启动并等待纪要 server 就绪（加载中的模型文件一次载入显存）。"""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._base:
                return
            ok, msg = self.available()
            if not ok:
                raise RuntimeError(msg)
            self._terminate_locked()
            self._port = _find_free_port()
            cmd = [
                str(self.exe),
                "-m",
                str(self.model_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(self._port),
                "--alias",
                self.alias,
                "-c",
                str(self.ctx),
                "-ngl",
                str(self.ngl),
                "-np",
                str(self.parallel),
                "--no-webui",
                "-fa",
                "on",
                "-ctk",
                "q8_0",
                "-ctv",
                "q8_0",
            ]
            log_path = _log_dir() / "llamacpp_summary.log"
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                if log_path.exists() and log_path.stat().st_size > 8 * 1024 * 1024:
                    log_path.unlink()
            except OSError:
                pass
            self._log_path = log_path
            try:
                self._log_fp = open(log_path, "ab", buffering=0)
            except Exception:
                self._log_fp = None
            flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
            self._proc = subprocess.Popen(
                cmd,
                stdout=self._log_fp if self._log_fp is not None else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                cwd=str(Path(self.exe).parent),
                creationflags=flags,
                close_fds=True,
            )
            self._base = f"http://127.0.0.1:{self._port}"

        t0 = time.time()
        wait = 120.0
        while time.time() - t0 < wait:
            proc = self._proc
            if proc is None:
                raise RuntimeError("纪要 llama-server 未启动")
            rc = proc.poll()
            if rc is not None:
                tail = _tail(self._log_path) if self._log_path else ""
                self.close()
                raise RuntimeError(
                    f"纪要 llama-server 提前退出（code={rc}）{('：' + tail) if tail else ''}"
                )
            if self._health(timeout=0.8):
                return
            time.sleep(0.12)
        tail = _tail(self._log_path) if self._log_path else ""
        self.close()
        raise RuntimeError(f"纪要 llama-server 启动超时（{wait:.0f}s）{('：' + tail) if tail else ''}")

    def chat(self, messages: List[Dict[str, str]], max_tokens: int) -> str:
        self.ensure()
        base = self._base
        try:
            r = self.session.post(
                f"{base}/apply-template",
                json={"messages": messages},
                timeout=(self.connect_timeout, 15.0),
            )
            if r.status_code != 200:
                raise RuntimeError(f"apply-template HTTP {r.status_code}: {r.text[:160]}")
            prompt = r.json().get("prompt", "")
            if not prompt:
                raise RuntimeError("apply-template 返回空 prompt")
            payload: Dict[str, Any] = {
                "prompt": prompt,
                "n_predict": int(max_tokens),
                "temperature": float(self.temperature),
                "top_p": 0.9,
                "top_k": 40,
                "repeat_penalty": 1.05,
                "min_p": 0.0,
                "cache_prompt": True,
                "stream": False,
            }
            r = self.session.post(
                f"{base}/completion",
                json=payload,
                timeout=(self.connect_timeout, self.timeout),
            )
            if r.status_code != 200:
                raise RuntimeError(f"llama.cpp HTTP {r.status_code}: {r.text[:160]}")
            return r.json().get("content", "") or ""
        except requests.RequestException as exc:
            raise ConnectionError(
                f"llama.cpp 未连接：{type(exc).__name__}: {str(exc)[:140]}"
            ) from exc

    def close(self) -> None:
        try:
            with self._lock:
                self._terminate_locked()
        except Exception:
            pass


class LLMClient:
    def __init__(self, cfg: Dict[str, Any], translator=None) -> None:
        self.cfg = dict(cfg or {})
        self.provider = str(cfg.get("provider", "llamacpp")).lower()
        self.model = str(cfg.get("model", "qwen2.5-7b-Q4_K_M.gguf"))
        self.base_url = str(cfg.get("base_url", "http://127.0.0.1:11434")).rstrip("/")
        self.api_key = str(cfg.get("api_key", ""))
        self.timeout = float(cfg.get("timeout", 300 if self.provider == "llamacpp" else 180))
        self.temperature = float(cfg.get("temperature", 0.3))
        # 复用翻译模型时，借用翻译后端；llamacpp 纪要生成前会先卸载它以腾显存
        self._translator = translator
        self._session: Optional[requests.Session] = None
        self._llama: Optional[_SummaryLlamaServer] = None
        self._last_error = ""

    # ------------------------------------------------------------------
    @property
    def session(self) -> requests.Session:
        if self._session is None:
            s = requests.Session()
            s.trust_env = False  # 本地回环绝不走代理
            s.headers.update({"Content-Type": "application/json"})
            if self.provider == "openai" and self.api_key:
                s.headers.update({"Authorization": f"Bearer {self.api_key}"})
            self._session = s
        return self._session

    def describe(self) -> str:
        if self.provider == "translator":
            name = getattr(self._translator, "model", "翻译模型")
            return f"复用翻译模型 · {name}"
        if self.provider == "llamacpp":
            return f"llama.cpp · {self.model}"
        return f"{self.provider} · {self.model}"

    # -- 后端可用性 ------------------------------------------------------
    def ping(self) -> Tuple[bool, str]:
        """检测后端是否可用（不实际生成；llamacpp 不在此处拉起进程）。"""
        try:
            if self.provider == "openai":
                url = f"{self.base_url}/models"
                r = self.session.get(url, timeout=(3.0, 8.0))
                if r.status_code == 200:
                    return True, f"云 API 在线（{self.model}）"
                return False, f"云 API 返回 HTTP {r.status_code}"
            if self.provider == "translator" and self._translator is not None:
                ok, msg = self._translator.ping()
                return ok, msg
            if self.provider == "llamacpp":
                if self._llama is None:
                    self._llama = _SummaryLlamaServer(self.cfg)
                return self._llama.available()
            # ollama（默认）
            url = f"{self.base_url}/api/tags"
            r = self.session.get(url, timeout=(3.0, 8.0))
            if r.status_code == 200:
                return True, f"Ollama 在线（{self.model}）"
            return False, f"Ollama 返回 HTTP {r.status_code}"
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"后端未连接（{type(exc).__name__}）"

    # -- 统一生成入口 ----------------------------------------------------
    def chat(self, messages: List[Dict[str, str]], max_tokens: int = 2048) -> str:
        """给定 messages（OpenAI 格式），返回模型生成的纯文本。"""
        if self.provider == "llamacpp":
            return self._chat_llamacpp(messages, max_tokens)
        if self.provider == "openai":
            return self._chat_openai(messages, max_tokens)
        # ollama 与 translator 都走本地 Ollama 的 /api/chat
        if self.provider == "translator" and self._translator is not None:
            model = getattr(self._translator, "model", self.model)
            base = getattr(self._translator, "base_url", self.base_url)
        else:
            model = self.model
            base = self.base_url
        return self._chat_ollama(messages, model, base, max_tokens)

    def _chat_llamacpp(self, messages: List[Dict[str, str]], max_tokens: int) -> str:
        if self._llama is None:
            self._llama = _SummaryLlamaServer(self.cfg)
        # 8GB 显存下无法同时容纳翻译 7B 与纪要 7B：先卸载翻译 server 释放显存，
        # 翻译下一次请求会自动重新拉起（LlamaCppTranslator 懒加载）。
        tr = self._translator
        if tr is not None and getattr(tr, "name", "") == "llamacpp":
            try:
                tr.unload()
            except Exception:
                pass
        return self._llama.chat(messages, max_tokens)

    def close(self) -> None:
        """释放 llamacpp 纪要 server（生成任务结束后调用，显存立即归还）。"""
        if self._llama is not None:
            try:
                self._llama.close()
            except Exception:
                pass
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None

    def _chat_ollama(self, messages, model: str, base: str, max_tokens: int) -> str:
        payload = {
            "model": model,
            "messages": messages,
            "stream": False,
            "keep_alive": "10m",
            "options": {
                "num_ctx": 8192,
                "num_predict": max_tokens,
                "temperature": self.temperature,
            },
        }
        try:
            r = self.session.post(
                f"{base}/api/chat", json=payload, timeout=(3.0, self.timeout)
            )
        except Exception as exc:
            self._last_error = str(exc)
            raise ConnectionError(f"本地 LLM 未连接：{type(exc).__name__}: {str(exc)[:120]}") from exc
        if r.status_code != 200:
            self._last_error = f"HTTP {r.status_code}"
            raise RuntimeError(f"本地 LLM HTTP {r.status_code}: {r.text[:160]}")
        data = r.json()
        return (data.get("message") or {}).get("content", "") or data.get("response", "")

    def _chat_openai(self, messages, max_tokens: int) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        try:
            r = self.session.post(
                f"{self.base_url}/chat/completions", json=payload, timeout=(3.0, self.timeout)
            )
        except Exception as exc:
            self._last_error = str(exc)
            raise ConnectionError(f"云 API 未连接：{type(exc).__name__}: {str(exc)[:120]}") from exc
        if r.status_code != 200:
            self._last_error = f"HTTP {r.status_code}"
            raise RuntimeError(f"云 API HTTP {r.status_code}: {r.text[:160]}")
        data = r.json()
        try:
            return data["choices"][0]["message"]["content"]
        except Exception:
            return ""
