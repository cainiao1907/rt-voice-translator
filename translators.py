# -*- coding: utf-8 -*-
"""translators.py —— 云翻译后端（OpenAI 兼容 / DeepL）

与 pipeline_worker.OllamaTranslator 实现同一套接口（鸭子类型），由
pipeline_worker.create_translator() 按配置路由，PipelineWorker 无需感知具体后端。

支持协议：
  openai —— OpenAI 兼容的 /chat/completions（通义 qwen / DeepSeek / OpenAI / Moonshot / 智谱 等）
  deepl  —— DeepL 专用翻译 API /v2/translate（质量口碑好，需 API Key）

云 API 没有本地 Ollama 的 StreamRevise 同传小模型，因此 stream_enabled=False，
同传增量会自动退化为「整句翻译 + 调用方前缀差分」，行为正确只是延迟略高。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from glossary import Glossary

# 语言名（OpenAI 兼容 prompt 用）与 DeepL 语言码
LANG_INFO: Dict[str, Dict[str, str]] = {
    "zh": {"name": "中文", "deepl": "ZH"},
    "en": {"name": "英语", "deepl": "EN"},
    "ja": {"name": "日语", "deepl": "JA"},
    "ko": {"name": "韩语", "deepl": "KO"},
    "ru": {"name": "俄语", "deepl": "RU"},
    "fr": {"name": "法语", "deepl": "FR"},
    "de": {"name": "德语", "deepl": "DE"},
    "es": {"name": "西班牙语", "deepl": "ES"},
}


class CloudTranslator:
    name = "cloud"

    def __init__(self, cfg: Dict[str, Any], protocol: str = "openai") -> None:
        self.protocol = protocol
        self.base_url = str(cfg.get("cloud_base_url", "")).rstrip("/")
        self.api_key = str(cfg.get("cloud_api_key", ""))
        self.model = str(cfg.get("cloud_model", "")) or str(cfg.get("model", ""))
        self.timeout = float(cfg.get("timeout", 40))
        self.connect_timeout = float(cfg.get("connect_timeout", 5.0))
        self.temperature = float(cfg.get("cloud_temperature", 0.2))
        self.max_tokens = int(cfg.get("num_predict", 320))
        # 云 API 无 StreamRevise 小模型：同传增量退化为整句翻译 + 前缀差分
        self.stream_enabled = False
        self.stream_model = self.model

        # 术语表：与本地后端一致（注入 + 错译修正）
        self.glossary: Optional[Glossary] = None
        gpath = cfg.get("glossary")
        if gpath:
            try:
                g = Glossary(Path(str(gpath)))
                if g.load(create_if_missing=True):
                    self.glossary = g
            except Exception:
                self.glossary = None

        self._session = None
        self._last_error = ""

    # -- 会话 -----------------------------------------------------------
    @property
    def session(self):
        import requests

        if self._session is None:
            s = requests.Session()
            # 云 API 是远程服务，允许走系统代理（与本地 Ollama 的 trust_env=False 相反）
            s.headers.update({"Content-Type": "application/json"})
            if self.protocol == "openai":
                s.headers.update({"Authorization": f"Bearer {self.api_key}"})
            self._session = s
        return self._session

    # -- 基础设施（对齐 OllamaTranslator 接口）---------------------------
    def ping(self) -> Tuple[bool, str]:
        if not self.api_key:
            return False, "未配置云 API Key（请在配置里填写 cloud_api_key）"
        if not self.base_url:
            return False, "未配置云 API 地址（请在配置里填写 cloud_base_url）"
        try:
            if self.protocol == "deepl":
                r = self.session.post(
                    f"{self.base_url}/usage",
                    headers={"Authorization": f"DeepL-Auth-Key {self.api_key}"},
                    timeout=(self.connect_timeout, 8.0),
                )
            else:
                r = self.session.get(f"{self.base_url}/models", timeout=(self.connect_timeout, 8.0))
            if r.status_code == 200:
                return True, f"云翻译在线（{self.model}）"
            return False, f"云翻译返回 HTTP {r.status_code}: {r.text[:120]}"
        except Exception as exc:
            self._last_error = str(exc)
            return False, f"云翻译未连接（{type(exc).__name__}）"

    def ensure_running(self, wait: float = 30.0, log=None) -> Tuple[bool, str]:
        return self.ping()  # 云 API 无需启动，直接探测

    def list_models(self, timeout: float = 5.0) -> List[str]:
        return [self.model] if self.model else []

    def warmup(self, warm_stream: bool = True) -> Tuple[bool, str]:
        return self.ping()  # 无本地模型加载，无需预热

    def unload(self, timeout: float = 6.0) -> bool:
        return True  # 无本地显存占用

    @staticmethod
    def is_recoverable(exc: BaseException) -> bool:
        msg = str(exc)
        low = msg.lower()
        # 认证失败 / 无权限 / 模型不存在 → 重试无用，其余（网络/5xx/限流）可重试
        if "401" in low or "403" in low or "404" in low:
            return False
        return True

    # -- 翻译 -----------------------------------------------------------
    def translate(self, text: str, src: str, tgt: str, context: str = "") -> str:
        text = (text or "").strip()
        if not text:
            return ""
        if src != "auto" and src == tgt:
            return text
        if self.glossary is not None:
            text = self.glossary.inject(text)

        if self.protocol == "deepl":
            out = self._deepl_translate(text, src, tgt)
        else:
            out = self._openai_translate(text, tgt, context)

        if self.glossary is not None:
            out = self.glossary.fix(out)
        return out

    def translate_stream(
        self, src: str, tgt: str, prev_tgt: str = "", context: str = "", final: bool = False
    ) -> str:
        # 云 API 无 StreamRevise：整句翻译，前缀差分由调用方（_simul_commit）完成
        return self.translate(src, "auto", tgt, context)

    # -- OpenAI 兼容 ----------------------------------------------------
    def _openai_translate(self, text: str, tgt: str, context: str) -> str:
        tgt_name = LANG_INFO.get(tgt.split("-")[0], {}).get("name", tgt)
        if context and context.strip():
            prompt = (
                f"你是翻译引擎。结合背景把文本翻译成{tgt_name}，只输出译文，不要解释、不要原文。\n\n"
                f"【背景】\n{context.strip()}\n\n【待翻译】\n{text}"
            )
        else:
            prompt = f"把以下文本翻译成{tgt_name}，只输出译文，不要解释、不要原文：\n\n{text}"

        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        r = self.session.post(
            f"{self.base_url}/chat/completions",
            json=payload,
            timeout=(self.connect_timeout, self.timeout),
        )
        if r.status_code != 200:
            raise RuntimeError(f"云翻译 HTTP {r.status_code}: {r.text[:160]}")
        data = r.json()
        try:
            return (data["choices"][0]["message"]["content"] or "").strip()
        except Exception:
            return ""

    # -- DeepL ----------------------------------------------------------
    def _deepl_translate(self, text: str, src: str, tgt: str) -> str:
        target = LANG_INFO.get(tgt.split("-")[0], {}).get("deepl")
        if not target:
            raise RuntimeError(f"DeepL 不支持目标语言 {tgt}")
        payload: Dict[str, Any] = {"text": [text], "target_lang": target}
        if src and src != "auto":
            s = LANG_INFO.get(src.split("-")[0], {}).get("deepl")
            if s:
                payload["source_lang"] = s
        r = self.session.post(
            f"{self.base_url}/translate",
            headers={"Authorization": f"DeepL-Auth-Key {self.api_key}"},
            json=payload,
            timeout=(self.connect_timeout, self.timeout),
        )
        if r.status_code != 200:
            raise RuntimeError(f"DeepL HTTP {r.status_code}: {r.text[:160]}")
        data = r.json()
        try:
            return (data["translations"][0]["text"] or "").strip()
        except Exception:
            return ""
