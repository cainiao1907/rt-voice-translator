"""术语表：专有名词直译注入 + 常见错译修正。

两种机制，解决的问题不一样：

1. **专有名词注入**（terms）——翻译前把源文里的术语直接换成目标语言译名，
   比如 `Jensen Huang` → `黄仁勋`，变成中英混排再送去翻译。

   为什么不用占位符：实测 `【1】 said ...` 会被译成「**有人**表示…」，
   模型不知道占位符是人，主语直接丢了；而 `黄仁勋 said ...` 能稳定译成
   「黄仁勋表示…」。中英/中日混排对翻译模型不是问题，反而保住了语义角色。

   附带好处：不加术语时模型常译成「黄仁勋（Jensen Huang）」，字幕里很啰嗦；
   预替换后输出更干净。

   注意：terms 只放名词（人名、产品名、游戏名、地名）。
   把动词短语放进来会破坏语法，那类内容用 post_replace。

2. **错译修正**（post_replace）——译文出来后做字符串替换，
   比如「注册频道」→「订阅频道」。不动原文、不破坏语法，
   适合「模型时对时错」的固定搭配。

文件默认 `cache/glossary.json`，不存在时自动生成模板。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

DEFAULT_TEMPLATE: Dict[str, Any] = {
    "_说明": "terms 放专有名词（人名/产品名/游戏名/地名），译名会强制生效，并作为 ASR 热词注入帮助识别；"
             "post_replace 放常见错译的修正。示例：\"Jensen Huang\": \"黄仁勋\"。"
             "改完保存即可，下次开始翻译生效。",
    "terms": {},
    "post_replace": {},
}

# 0.1.0 及更早版本自动生成的示例模板。示例词若一直留在术语表里会被注入 Whisper
# 的 hotwords 前缀，在静音/音乐/含糊语音上被模型复读成「Jensen Huang」。升级时
# 若内容仍与示例模板完全一致（用户没改过），自动迁移为空模板。
LEGACY_TEMPLATE_TERMS = {"Jensen Huang": "黄仁勋", "RTX": "RTX", "チャンネル登録": ""}
LEGACY_TEMPLATE_POST = {
    "注册频道": "订阅频道",
    "注册该频道": "订阅该频道",
    "频道注册": "频道订阅",
    "点赞和订阅": "点赞订阅",
}


class Glossary:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.terms: Dict[str, str] = {}
        self.post_replace: Dict[str, str] = {}
        self._ordered: List[Tuple[str, str]] = []
        self.error = ""

    # -- 加载 ----------------------------------------------------------
    def load(self, create_if_missing: bool = True) -> bool:
        if not self.path.exists():
            if not create_if_missing:
                return False
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(
                    json.dumps(DEFAULT_TEMPLATE, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as exc:
                self.error = f"创建术语表失败：{exc}"
                return False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            self.error = f"术语表格式错误：{exc}"
            return False

        raw = data.get("terms") or {}
        raw_post = data.get("post_replace") or {}
        # 旧版自动生成的示例模板 → 迁移为空模板（用户改过任何一条都不动）
        if raw == LEGACY_TEMPLATE_TERMS and raw_post == LEGACY_TEMPLATE_POST:
            raw, raw_post = {}, {}
            try:
                self.path.write_text(
                    json.dumps(DEFAULT_TEMPLATE, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                data = DEFAULT_TEMPLATE
            except Exception:
                pass
        # 译名为空的条目跳过（模板里留的示例占位）
        self.terms = {
            str(k): str(v) for k, v in raw.items()
            if str(v).strip() and not str(k).startswith("_")
        }
        # 长词优先，避免 "RTX" 抢在 "RTX 5090" 前面把长词切碎
        self._ordered = sorted(self.terms.items(), key=lambda kv: -len(kv[0]))
        self.post_replace = {
            str(k): str(v) for k, v in raw_post.items()
            if str(k).strip() and str(v).strip() and not str(k).startswith("_")
        }
        self.error = ""
        return True

    # -- 术语注入 ------------------------------------------------------
    def inject(self, text: str) -> str:
        """把源文里的术语直接换成目标语言译名。"""
        if not self._ordered or not text:
            return text
        for src, dst in self._ordered:
            if src and src in text:
                text = text.replace(src, dst)
        return text

    # -- 错译修正 ------------------------------------------------------
    def fix(self, text: str) -> str:
        if not self.post_replace or not text:
            return text
        for wrong, right in self.post_replace.items():
            if wrong in text:
                text = text.replace(wrong, right)
        return text

    def hotwords(self, max_words: int = 60, min_len: int = 4) -> str:
        """导出 ASR 热词：直接取 terms 的源文 key，即识别层需要钉住的写法。

        faster-whisper 把热词作为 sot_prev 前缀注入，贪心解码（beam_size=1）
        下同样生效；数量过多会稀释注意力，默认封顶 60 个词。
        长词优先（_ordered 已按长度降序），与术语注入的匹配顺序一致。

        min_len：过滤超短词。`RTX`、`AMD` 这类 3 字符缩写在含糊音频里极易被
        模型"掰"出来，是热词复读的主要来源；真要保留就写全 `RTX 5090`。
        """
        seen = set()
        uniq: List[str] = []
        for src, _dst in self._ordered:
            w = src.strip()
            if not w or len(w) < min_len or w.lower() in seen:
                continue
            seen.add(w.lower())
            uniq.append(w)
            if len(uniq) >= max_words:
                break
        return ", ".join(uniq)

    def summary(self) -> str:
        if self.error:
            return f"术语表异常：{self.error}"
        return f"术语 {len(self.terms)} 条 · 错译修正 {len(self.post_replace)} 条"
