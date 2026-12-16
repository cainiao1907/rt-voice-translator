# -*- coding: utf-8 -*-
"""summarizer.py —— 会议纪要生成器

把一场会话的字幕转写（原文/译文/说话人/时间）交给 LLM，产出结构化 Markdown 纪要。

输入用「原始转写文本」而不是解析后的结构：录制 TXT 里「原文：… / 译文：…」的
排版对 LLM 足够友好，且能天然带上补录的历史句，省去解析与拼接的出错面。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from llm_client import LLMClient

# 单次请求喂给 LLM 的转写字符上限。超长先截尾再在 prompt 里声明，避免撑爆上下文。
# （v1 用截断策略；后续可升级为分段总结再合并的 map-reduce。）
DEFAULT_MAX_INPUT_CHARS = 16000
DEFAULT_MAX_TOKENS = 2048


def _summary_prompt(transcript: str, meta: Dict[str, Any], lang: str) -> str:
    """构造纪要 prompt。lang 决定纪要语言（zh/en）。"""
    lang_name = {"zh": "中文", "en": "英语", "ja": "日语"}.get(lang.split("-")[0], "中文")
    lines = [
        "你是一名专业的会议记录员。下面是一场会议/对话的实时转写记录"
        "（按时间顺序，含原文、译文和说话人标注）。",
        "",
        f"请用{lang_name}生成一份简洁、准确的会议纪要，用 Markdown 输出，"
        "严格包含以下四个小节（不要增减小节）：",
        "",
        "## 会议主题",
        "用一句话概括这场会议/对话的主题。",
        "",
        "## 核心要点",
        "- 要点（每条一句话，忠实于转写，不编造、不臆测）",
        "",
        "## 待办事项",
        "- 若有明确的任务分配或后续行动则逐条列出；没有就写「无」。",
        "",
        "## 结论与决定",
        "- 若有明确结论或决定则逐条列出；没有就写「无」。",
        "",
        "要求：",
        "1. 只依据转写内容，不要补充转写中没有的信息；",
        "2. 语言精炼，每条要点控制在 25 字以内；",
        "3. 若转写内容过少或无实质内容，如实说明，不要硬凑。",
        "",
        "转写记录如下：",
        "---",
        transcript,
    ]
    return "\n".join(lines)


def build_meta(path_name: str, count: int, src_lang: str, tgt_lang: str,
               started_at: str = "") -> Dict[str, Any]:
    return {
        "file": path_name,
        "count": count,
        "src_lang": src_lang,
        "tgt_lang": tgt_lang,
        "started_at": started_at,
    }


def generate_summary(
    client: LLMClient,
    transcript: str,
    meta: Optional[Dict[str, Any]] = None,
    lang: str = "zh",
    max_input_chars: int = DEFAULT_MAX_INPUT_CHARS,
) -> str:
    """调用 LLM 生成 Markdown 纪要。

    返回清洗后的 Markdown 文本；异常向上抛，由调用方决定如何提示用户。
    """
    meta = meta or {}
    transcript = (transcript or "").strip()
    if not transcript:
        raise ValueError("转写内容为空，无法生成纪要")

    truncated = False
    if len(transcript) > max_input_chars:
        transcript = transcript[-max_input_chars:]  # 保留尾部（最新内容更重要）
        truncated = True

    prompt = _summary_prompt(transcript, meta, lang)
    out = client.chat([{"role": "user", "content": prompt}], max_tokens=DEFAULT_MAX_TOKENS)
    return _postprocess(out, truncated)


def _postprocess(text: str, truncated: bool) -> str:
    """去掉模型可能带上的多余前缀，并补一段头部元信息。"""
    t = (text or "").strip()
    if not t:
        return t
    # 模型偶发在开头重复「会议纪要：」或包裹代码块
    t = re.sub(r"^```(?:markdown|md)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    t = t.strip()
    if truncated:
        note = "> 注：转写内容过长，纪要基于最后一段内容生成。\n\n"
    else:
        note = ""
    return note + t


def write_markdown(md_text: str, path: str) -> str:
    """把纪要写到指定 .md 文件，返回路径。"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(md_text)
    return path
