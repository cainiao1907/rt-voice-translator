# -*- coding: utf-8 -*-
"""llamacpp_translator.py —— 本地 llama.cpp (llama-server) 翻译后端

与 pipeline_worker.OllamaTranslator 实现同一套接口（鸭子类型），由
pipeline_worker.create_translator() 在 mt.provider == "llamacpp" 时创建。

为什么用 llama.cpp 而不是 Ollama：
  * 不再依赖用户安装 / 常驻 Ollama 服务，进程生命周期跟软件绑定（停止即释放显存）；
  * 直接读 GGUF 文件，不需要把模型再复制进 Ollama 的 blob 仓库；
  * 关键参数（-ngl / -c / -fa / KV 量化 / -np）全部显式可控。

进程模型：
  * 主模型（如 7B）与同传小模型（1.8B StreamRevise）各起一个 llama-server 子进程，
    监听 127.0.0.1 的临时空闲端口；translate 时按需拉起，unload() / 退出时终止。
  * 请求走「/apply-template 套用 GGUF 内置 chat template + /completion 原生采样」：
    采样参数（temperature / top_p / top_k / repeat_penalty）与 Ollama Modelfile 对齐，
    并开启 cache_prompt 复用前缀 KV（同传增量、带上下文的请求都能命中）。

mt 段新增配置（均有默认值，可只写想改的）：
  llamacpp_dir            llama-server.exe 所在目录；留空自动找
                          <应用目录>/runtime/llama、<应用目录>/vendor/llama、PATH
  llamacpp_model          主模型 GGUF；默认 models/llm/hy-mt3-7b-Q4_K_M.gguf
  llamacpp_stream_model   同传小模型 GGUF；默认 models/llm/hy-mt3-1.8b-streamrevise-Q4_K_M.gguf
  llamacpp_ngl            放到 GPU 的层数（默认 99 = 全部层上卡；0 = 纯 CPU；也可填 24 混跑）
  llamacpp_flash_attn     是否开 Flash Attention（默认 true）
  llamacpp_kv_type        KV cache 量化类型（默认 "q8_0"；"f16" 为不量化）
  llamacpp_parallel       server 并行槽数（默认 1）
"""

from __future__ import annotations

import atexit
import os
import re
import socket
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LANG_NAMES: Dict[str, str] = {
    "zh": "中文",
    "en": "英语",
    "ja": "日语",
    "ko": "韩语",
    "ru": "俄语",
    "fr": "法语",
    "de": "德语",
    "es": "西班牙语",
}

ROOT = Path(__file__).resolve().parent


def _app_root() -> Path:
    """应用根目录：RT_APP_DIR 环境变量 > 冻结 exe 所在目录 > 源码项目根目录。"""
    env_dir = os.environ.get("RT_APP_DIR")
    if env_dir:
        try:
            return Path(env_dir).resolve()
        except OSError:
            pass
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return ROOT


def _log_dir() -> Path:
    d = _app_root() / "cache" / "logs"
    if not (_app_root() / "cache").exists() and (ROOT / "cache").exists():
        d = ROOT / "cache" / "logs"
    return d


def find_llamacpp_server(configured: str = "") -> Optional[Path]:
    """按配置 / 环境变量 / 常见目录 / PATH 的顺序找 llama-server.exe。"""
    candidates: List[Path] = []

    def add(p: Path) -> None:
        candidates.append(p)

    if configured:
        p = Path(configured)
        if p.is_dir():
            add(p / "llama-server.exe")
        else:
            add(p)
            add(p / "llama-server.exe")
    env_dir = os.environ.get("RT_LLAMACPP_DIR", "")
    if env_dir:
        p = Path(env_dir)
        add(p / "llama-server.exe" if p.is_dir() else p)

    roots = [_app_root(), ROOT]
    try:
        cwd = Path.cwd()
        if cwd not in roots:
            roots.append(cwd)
    except OSError:
        pass
    for base in roots:
        for sub in (
            ("runtime", "llama"),
            ("vendor", "llama"),
            ("runtime", "llamacpp"),
            ("llama.cpp",),
            ("llama",),
        ):
            add(base.joinpath(*sub, "llama-server.exe"))

    for c in candidates:
        try:
            if c.is_file():
                return c.resolve()
        except OSError:
            continue
    from shutil import which

    w = which("llama-server")
    return Path(w).resolve() if w else None


def _resolve_model_path(configured: str, names: List[str]) -> Optional[Path]:
    """解析 GGUF 路径：配置值（绝对/相对应用目录）→ models/llm → 旧 cache/models。"""
    if configured:
        p = Path(configured)
        if p.is_file():
            return p.resolve()
        for base in (_app_root(), ROOT):
            try:
                q = base / configured
                if q.is_file():
                    return q.resolve()
            except OSError:
                pass
    dirs: List[Path] = []
    for base in (_app_root(), ROOT):
        dirs.append(base / "models" / "llm")
    dirs.append(ROOT / "cache" / "models")
    dirs.append(ROOT / "cache" / "llm")
    seen = set()
    uniq_dirs: List[Path] = []
    for d in dirs:
        s = str(d).lower()
        if s not in seen:
            seen.add(s)
            uniq_dirs.append(d)
    for name in names:
        for d in uniq_dirs:
            p = d / name
            try:
                if p.is_file():
                    return p.resolve()
            except OSError:
                continue
    return None


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tail(path: Path, limit: int = 240) -> str:
    try:
        data = path.read_bytes()[-4096:]
        text = data.decode("utf-8", errors="replace").strip()
        return text[-limit:].replace("\n", " | ")
    except Exception:
        return ""


class _ServerProc:
    """一个 llama-server 子进程的记录。"""

    __slots__ = ("kind", "model_path", "alias", "proc", "port", "log_path", "log_fp")

    def __init__(self, kind: str, model_path: Path, alias: str, log_path: Path) -> None:
        self.kind = kind
        self.model_path = model_path
        self.alias = alias
        self.proc: Optional[subprocess.Popen] = None
        self.port = 0
        self.log_path = log_path
        self.log_fp = None


_LIVE: "weakref.WeakSet[LlamaCppTranslator]" = weakref.WeakSet()


def _shutdown_all() -> None:
    for tr in list(_LIVE):
        try:
            tr.unload(timeout=2.0)
        except Exception:
            pass


atexit.register(_shutdown_all)


class LlamaCppTranslator:
    """llama.cpp 本地翻译后端（接口对齐 OllamaTranslator）。"""

    name = "llamacpp"

    def __init__(self, cfg: Dict[str, Any]) -> None:
        cfg = dict(cfg or {})
        self._cfg = cfg
        self.timeout = float(cfg.get("timeout", 40))
        self.connect_timeout = float(cfg.get("connect_timeout", 2.0))
        self.temperature = float(cfg.get("temperature", 0.7))
        self.top_p = float(cfg.get("top_p", 0.6))
        self.top_k = int(cfg.get("top_k", 20))
        self.repeat_penalty = float(cfg.get("repeat_penalty", 1.05))
        self.num_predict = int(cfg.get("num_predict", 320))
        self.num_ctx = int(cfg.get("num_ctx", 2048))
        self._ollama_num_gpu = int(cfg.get("num_gpu", 0))
        # llama.cpp 的 -ngl：99 表示全部层上卡。未显式配 llamacpp_ngl 时，
        # 若旧配置里 num_gpu>0（Ollama 的留显存策略）则沿用，否则全量上卡。
        self.ngl = int(
            cfg.get("llamacpp_ngl", 99 if self._ollama_num_gpu <= 0 else self._ollama_num_gpu)
        )
        self.flash_attn = bool(cfg.get("llamacpp_flash_attn", True))
        kv = str(cfg.get("llamacpp_kv_type", "q8_0") or "f16").strip().lower()
        self.kv_type = "" if kv in ("f16", "fp16", "none", "off") else kv
        self.parallel = max(1, int(cfg.get("llamacpp_parallel", 1)))

        self._exe = find_llamacpp_server(str(cfg.get("llamacpp_dir", "") or ""))
        self.model_path = _resolve_model_path(
            str(cfg.get("llamacpp_model", "") or ""),
            ["hy-mt3-7b-Q4_K_M.gguf", "Hy-MT3-7B-Q4_K_M.gguf"],
        )
        self.stream_model_path = _resolve_model_path(
            str(cfg.get("llamacpp_stream_model", "") or ""),
            [
                "hy-mt3-1.8b-streamrevise-Q4_K_M.gguf",
                "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf",
            ],
        )
        self.model = self.model_path.stem if self.model_path else "llama.cpp-7B"
        self.stream_model = (
            self.stream_model_path.stem if self.stream_model_path else "llama.cpp-1.8B"
        )
        self.stream_enabled = bool(cfg.get("stream_enabled", True))
        # 同传模型与主模型是同一个文件时，直接复用主 server
        self._stream_is_main = bool(
            self.model_path
            and self.stream_model_path
            and self.model_path.resolve() == self.stream_model_path.resolve()
        )

        self._session = None
        self._lock = threading.Lock()
        self._down_until = 0.0
        self._last_error = ""
        self._servers: Dict[str, _ServerProc] = {}
        self._base_urls: Dict[str, str] = {}

        # 术语表：专有名词保护 + 常见错译修正（与 Ollama 后端一致）
        self.glossary = None
        gpath = cfg.get("glossary")
        if gpath:
            try:
                from glossary import Glossary

                g = Glossary(Path(str(gpath)))
                if g.load(create_if_missing=True):
                    self.glossary = g
            except Exception:
                self.glossary = None

        _LIVE.add(self)

    # -- HTTP 会话 -----------------------------------------------------------
    @property
    def session(self):
        import requests

        if self._session is None:
            s = requests.Session()
            s.trust_env = False  # 本地回环不走代理
            s.headers.update({"Content-Type": "application/json"})
            self._session = s
        return self._session

    def _mark_down(self, err: str) -> None:
        self._down_until = time.time() + 5.0
        self._last_error = err

    # -- 子进程管理 -----------------------------------------------------------
    def _server_spec(self, kind: str) -> Tuple[Path, str]:
        if kind == "stream":
            mp = self.stream_model_path or self.model_path
            return mp, self.stream_model
        return self.model_path, self.model

    def _server_for(self, kind: str) -> _ServerProc:
        if kind == "stream" and self._stream_is_main:
            kind = "main"
        srv = self._servers.get(kind)
        if srv is None:
            mp, alias = self._server_spec(kind)
            log_path = _log_dir() / f"llamacpp_{kind}.log"
            srv = _ServerProc(kind, mp, alias, log_path)
            self._servers[kind] = srv
        return srv

    def _build_cmd(self, srv: _ServerProc) -> List[str]:
        cmd: List[str] = [
            str(self._exe),
            "-m",
            str(srv.model_path),
            "--host",
            "127.0.0.1",
            "--port",
            str(srv.port),
            "--alias",
            srv.alias,
            "-c",
            str(self.num_ctx),
            "-ngl",
            str(self.ngl),
            "-np",
            str(self.parallel),
            "--no-webui",
        ]
        cmd += ["-fa", "on" if self.flash_attn else "off"]
        if self.kv_type:
            cmd += ["-ctk", self.kv_type, "-ctv", self.kv_type]
        return cmd

    def _start_server(self, kind: str, log=None) -> None:
        """启动（或确认已启动）某个 server；需持有 self._lock。"""
        srv = self._server_for(kind)
        if srv.proc is not None and srv.proc.poll() is None and srv.port > 0:
            return
        if self._exe is None or not Path(self._exe).is_file():
            raise RuntimeError(
                "未找到 llama-server.exe（请设置 mt.llamacpp_dir 或环境变量 RT_LLAMACPP_DIR）"
            )
        if srv.model_path is None or not Path(srv.model_path).is_file():
            raise RuntimeError(f"模型文件不存在：{srv.model_path or '(未配置)'}")
        srv.port = _find_free_port()
        cmd = self._build_cmd(srv)
        try:
            srv.log_path.parent.mkdir(parents=True, exist_ok=True)
            # 日志太大就轮转一次
            try:
                if srv.log_path.exists() and srv.log_path.stat().st_size > 8 * 1024 * 1024:
                    srv.log_path.unlink()
            except OSError:
                pass
            srv.log_fp = open(srv.log_path, "ab", buffering=0)
        except Exception:
            srv.log_fp = None
        flags = 0
        if os.name == "nt":
            flags = 0x08000000  # CREATE_NO_WINDOW：不弹黑色控制台
        if log:
            log(f"启动 llama-server（{srv.kind}）：{' '.join(cmd)}")
        srv.proc = subprocess.Popen(
            cmd,
            stdout=srv.log_fp if srv.log_fp is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=str(Path(self._exe).parent),
            creationflags=flags,
            close_fds=True,
        )
        self._base_urls[kind] = f"http://127.0.0.1:{srv.port}"

    def _health(self, kind: str, timeout: float = 1.0) -> bool:
        base = self._base_urls.get(kind)
        if not base:
            return False
        try:
            r = self.session.get(f"{base}/health", timeout=(self.connect_timeout, timeout))
            return r.status_code == 200 and (r.json().get("status") == "ok")
        except Exception:
            return False

    def _wait_ready(self, kind: str, wait: float) -> Tuple[bool, str]:
        srv = self._server_for(kind)
        t0 = time.time()
        while time.time() - t0 < wait:
            proc = srv.proc
            if proc is None:
                return False, "未启动"
            rc = proc.poll()
            if rc is not None:
                tail = _tail(srv.log_path)
                return False, f"llama-server 提前退出（code={rc}）{('：' + tail) if tail else ''}"
            if self._health(kind, timeout=0.8):
                return True, f"就绪（{time.time() - t0:.1f}s）"
            time.sleep(0.12)
        tail = _tail(srv.log_path)
        return False, f"启动超时（{wait:.0f}s）{('：' + tail) if tail else ''}"

    def _ensure_ready(self, kind: str, wait: float = 180.0, log=None) -> None:
        for _ in range(2):
            with self._lock:
                srv = self._server_for(kind)
                if srv.proc is not None and srv.proc.poll() is not None:
                    # 之前启动过但进程挂了：清掉重来
                    self._release_server(srv)
                if srv.proc is None:
                    self._start_server(kind, log=log)
            ok, msg = self._wait_ready(kind, wait)
            if ok:
                return
            with self._lock:
                self._release_server(self._server_for(kind))
            raise RuntimeError(f"llama.cpp 启动失败（{kind}）：{msg}")
        raise RuntimeError(f"llama.cpp 启动失败（{kind}）")

    def _release_server(self, srv: _ServerProc) -> None:
        proc = srv.proc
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
        srv.proc = None
        kind = srv.kind if not (srv.kind == "stream" and self._stream_is_main) else "main"
        srv.port = 0
        self._base_urls.pop(kind, None)
        try:
            if srv.log_fp is not None:
                srv.log_fp.close()
        except Exception:
            pass
        srv.log_fp = None

    # -- 基础设施（对齐 OllamaTranslator 接口）---------------------------------
    def ping(self, timeout: float = 2.5) -> Tuple[bool, str]:
        if self._exe is None:
            return False, "未找到 llama-server.exe（请设置 mt.llamacpp_dir）"
        srv = self._servers.get("main")
        if srv is None or srv.proc is None or srv.proc.poll() is not None:
            return False, "llama.cpp 未启动"
        if self._health("main", timeout=timeout):
            self._down_until = 0.0
            return True, f"llama.cpp 在线（{srv.alias}，端口 {srv.port}）"
        return False, "llama.cpp 健康检查失败"

    def list_models(self, timeout: float = 5.0) -> List[str]:
        names: List[str] = []
        if self.model_path is not None:
            names.append(self.model)
        if (
            self.stream_enabled
            and self.stream_model_path is not None
            and not self._stream_is_main
        ):
            names.append(self.stream_model)
        return names

    def ensure_running(self, wait: float = 30.0, log=None) -> Tuple[bool, str]:
        """启动主模型 server 并等待它完成加载（模型加载在启动时完成）。"""
        if self._exe is None:
            return False, "未找到 llama-server.exe（请设置 mt.llamacpp_dir 或 RT_LLAMACPP_DIR）"
        if self.model_path is None or not self.model_path.is_file():
            return (
                False,
                "未找到主翻译模型 GGUF（请检查 mt.llamacpp_model / models/llm/hy-mt3-7b-Q4_K_M.gguf）",
            )
        t0 = time.time()
        try:
            self._ensure_ready("main", wait=max(wait, 180.0) if wait >= 30.0 else wait, log=log)
        except Exception as exc:
            self._mark_down(str(exc))
            return False, str(exc)
        self._down_until = 0.0
        self._last_error = ""
        return True, f"llama.cpp 已就绪（{time.time() - t0:.1f}s）"

    def unload(self, timeout: float = 6.0) -> bool:
        """终止全部 llama-server 子进程，释放显存/内存（停止翻译时调用）。"""
        ok = True
        with self._lock:
            for srv in list(self._servers.values()):
                proc = srv.proc
                if proc is None:
                    continue
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=timeout)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        except Exception:
                            ok = False
                proc_ref = srv.proc
                srv.proc = None
                srv.port = 0
                try:
                    if srv.log_fp is not None:
                        srv.log_fp.close()
                except Exception:
                    pass
                srv.log_fp = None
                del proc_ref
            self._base_urls.clear()
        return ok

    @staticmethod
    def is_recoverable(exc: BaseException) -> bool:
        if isinstance(exc, ConnectionError):
            return True
        msg = str(exc)
        low = msg.lower()
        if "not found" in low and "model" in low:
            return False
        if "未连接" in msg:
            return True
        for token in ("HTTP 5", "HTTP 4", "500", "503", "模型加载", "loading model", "启动失败"):
            if token in msg:
                return True
        return False

    # -- prompt 构造（与 OllamaTranslator 完全一致）----------------------------
    def _build_prompt(self, text: str, tgt: str, context: str = "") -> str:
        tgt_name = LANG_NAMES.get(tgt, tgt)
        ctx = (context or "").strip()
        if ctx:
            return (
                "【背景信息】\n"
                f"{ctx}\n\n"
                f"请结合背景信息将以下文本翻译为{tgt_name}。\n\n"
                "【待翻译文本】\n"
                f"{text}"
            )
        return (
            f"将以下文本翻译为{tgt_name}，注意只需要输出翻译后的结果，不要额外解释：\n\n"
            f"{text}"
        )

    def _build_stream_prompt(
        self, src: str, tgt: str, prev_tgt: str = "", context: str = "", final: bool = False
    ) -> str:
        tgt_name = LANG_NAMES.get(tgt, tgt)
        parts = [
            "【背景信息】",
            "这是实时语音字幕翻译：结合上下文与上一版译文，尽量沿用仍然正确的前缀；"
            "进行中可输出半句且不猜后文，本句结束时补全结尾。",
        ]
        ctx = (context or "").strip()
        if ctx:
            parts += ["", "前文上下文：", ctx]
        prev = (prev_tgt or "").strip()
        if prev:
            parts += ["", "上一版译文：", prev]
        parts += [
            "",
            f"状态：{'本句结束' if final else '进行中'}",
            "",
            f"请结合背景信息将以下文本翻译为{tgt_name}，注意只需要输出翻译后的结果，不要额外解释。",
            "",
            "【待翻译文本】",
            src,
        ]
        return "\n".join(parts)

    @staticmethod
    def _postprocess(out: str) -> str:
        t = (out or "").strip()
        if not t:
            return ""
        t = re.sub(r"^\s*(译文|翻译|Translation)\s*[:：]\s*", "", t, flags=re.I)
        t = t.strip().strip('"').strip("“”").strip("'").strip()
        t = re.sub(r"\s*\n+\s*", " ", t)
        return t.strip()

    # -- 推理 -----------------------------------------------------------------
    def _generate(
        self,
        kind: str,
        prompt: str,
        *,
        n_predict: Optional[int] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        top_k: Optional[int] = None,
        repeat_penalty: Optional[float] = None,
    ) -> str:
        if time.time() < self._down_until:
            raise ConnectionError(f"llama.cpp 未连接：{self._last_error[:120]}")

        try:
            self._ensure_ready(kind, wait=120.0)
        except Exception as exc:
            self._mark_down(str(exc))
            raise ConnectionError(f"llama.cpp 未连接：{str(exc)[:160]}") from exc

        base = self._base_urls.get("main" if (kind == "stream" and self._stream_is_main) else kind)
        if not base:
            raise ConnectionError("llama.cpp 未连接：server 未就绪")

        # 1) 套用模型 GGUF 内置 chat template（与 Ollama /api/chat 的消息模板一致）
        try:
            r = self.session.post(
                f"{base}/apply-template",
                json={"messages": [{"role": "user", "content": prompt}]},
                timeout=(self.connect_timeout, 10.0),
            )
            if r.status_code != 200:
                raise RuntimeError(f"apply-template HTTP {r.status_code}: {r.text[:120]}")
            full_prompt = r.json().get("prompt", "")
            if not full_prompt:
                raise RuntimeError("apply-template 返回空 prompt")
        except Exception as exc:
            self._mark_down(str(exc))
            raise ConnectionError(f"llama.cpp 未连接：{type(exc).__name__}: {str(exc)[:120]}") from exc

        # 2) 原生 /completion：采样参数与 Ollama Modelfile 对齐（min_p=0 避免默认 0.05 的偏差）
        payload: Dict[str, Any] = {
            "prompt": full_prompt,
            "n_predict": int(n_predict if n_predict is not None else self.num_predict),
            "temperature": float(self.temperature if temperature is None else temperature),
            "top_p": float(self.top_p if top_p is None else top_p),
            "top_k": int(self.top_k if top_k is None else top_k),
            "repeat_penalty": float(
                self.repeat_penalty if repeat_penalty is None else repeat_penalty
            ),
            "min_p": 0.0,
            "cache_prompt": True,
            "stream": False,
        }
        try:
            r = self.session.post(
                f"{base}/completion",
                json=payload,
                timeout=(self.connect_timeout, self.timeout),
            )
        except Exception as exc:
            self._mark_down(str(exc))
            raise ConnectionError(f"llama.cpp 未连接：{type(exc).__name__}: {str(exc)[:120]}") from exc

        if r.status_code != 200:
            self._mark_down(f"HTTP {r.status_code}")
            raise RuntimeError(f"llama.cpp HTTP {r.status_code}: {r.text[:160]}")

        self._down_until = 0.0
        data = r.json()
        return self._postprocess(data.get("content", ""))

    def warmup(self, warm_stream: bool = True) -> Tuple[bool, str]:
        """预加载主模型并跑一次真实长度的生成；warm_stream=True 时一并预热同传小模型。"""
        t0 = time.time()
        ok, msg = self.ensure_running(wait=180.0)
        if not ok:
            return False, msg
        try:
            prompt = self._build_prompt("Hello, this is a warm up.", "zh")
            self._generate("main", prompt, n_predict=24)
            if warm_stream and self.stream_enabled and self.stream_model_path is not None:
                try:
                    self.translate_stream("Hello, this is a warm up.", "zh", final=False)
                except Exception:
                    pass
            return True, f"翻译模型已预热（{time.time() - t0:.1f}s）"
        except Exception as exc:
            self._mark_down(str(exc))
            return False, f"预热失败：{type(exc).__name__}: {str(exc)[:160]}"

    def translate(self, text: str, src: str, tgt: str, context: str = "") -> str:
        text = (text or "").strip()
        if not text:
            return ""
        if src != "auto" and src == tgt:
            return text
        if self.glossary is not None:
            text = self.glossary.inject(text)
        prompt = self._build_prompt(text, tgt, context)
        out = self._generate("main", prompt, n_predict=self.num_predict)
        if self.glossary is not None:
            out = self.glossary.fix(out)
        return out

    def translate_stream(
        self, src: str, tgt: str, prev_tgt: str = "", context: str = "", final: bool = False
    ) -> str:
        """同传增量翻译，返回完整译文（由调用方做差分）。"""
        if not self.stream_enabled or not (src or "").strip():
            return ""
        prompt = self._build_stream_prompt(src, tgt, prev_tgt, context, final)
        kind = "main" if self._stream_is_main else "stream"
        return self._generate(
            kind,
            prompt,
            n_predict=160,
            temperature=0.0,
            top_p=1.0,
            top_k=1,
            repeat_penalty=1.0,
        )
