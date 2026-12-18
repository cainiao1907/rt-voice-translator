# -*- coding: utf-8 -*-
"""
pipeline_worker.py —— 实时翻译流水线

链路：采集 -> VAD 断句 -> faster-whisper ASR -> Ollama 翻译 -> 本地 TTS -> 指定声卡播报

设计要点
--------
* 三级流水线各自独立线程，任一级变慢都不会阻塞采集，避免"越听越延迟"。
* 待播报队列有硬上限（默认 3 句），超限丢最旧，直播语速快时保证贴近实时。
* 译文播报强制绑定 output_device_index，绝不回落到系统默认设备；
  同时在启动前校验"输入设备 != 输出设备"，并拦截回环/混音类设备做原声输入。
* 所有耗时（ASR / MT / TTS / 端到端）按句记录，通过事件队列推给 UI。
"""

from __future__ import annotations

import collections
import difflib
import json
import os
import queue
import re
import site
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

import audio_devices as ad
from glossary import Glossary
from translators import CloudTranslator

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------
if getattr(sys, "frozen", False):
    # 冻结后：应用根目录为 exe 所在目录（或 --app-dir 传入的 RT_APP_DIR），
    # 外部大模型/缓存都放在那里，不能在只读的 _internal 里
    ROOT = Path(os.environ.get("RT_APP_DIR") or Path(sys.executable).resolve().parent).resolve()
else:
    ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "cache"
WHISPER_DIR = CACHE_DIR / "whisper"
TTS_DIR = CACHE_DIR / "tts"
LOG_DIR = CACHE_DIR / "logs"

TARGET_SR = 16000  # ASR 采样率

# 国内网络下 GitHub / HuggingFace 直连常被阻断，默认走镜像；可用环境变量覆盖
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


def register_cuda_dlls() -> List[str]:
    """把 pip 安装的 nvidia-*-cu12 运行库加入 Windows DLL 搜索路径。

    faster-whisper 的 ctranslate2 走 CUDA 时需要 cublas64_12.dll / cudnn_ops64_9.dll。
    机器上没装 CUDA Toolkit 时，用 pip 的 nvidia-cublas-cu12 / nvidia-cudnn-cu12 补齐，
    但必须显式注册目录，否则 Windows 加载器找不到。
    """
    if os.name != "nt":
        return []
    added: List[str] = []
    roots: List[Path] = []
    if getattr(sys, "frozen", False):
        # PyInstaller onedir：随包收集的 nvidia 运行库位于 _internal/nvidia/...
        try:
            roots.append(Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent)))
        except Exception:
            pass
        try:
            roots.append(Path(sys.executable).resolve().parent)
        except Exception:
            pass
    try:
        roots.extend(Path(p) for p in site.getsitepackages())
    except Exception:
        pass
    roots.append(Path(sys.prefix) / "Lib" / "site-packages")

    seen = set()
    for root in roots:
        base = root / "nvidia"
        if not base.is_dir():
            continue
        for sub in ("cublas", "cudnn", "cuda_nvrtc", "cuda_runtime"):
            for cand in (base / sub / "bin", base / sub / "lib"):
                if not cand.is_dir() or str(cand) in seen:
                    continue
                seen.add(str(cand))
                try:
                    os.add_dll_directory(str(cand))
                    added.append(str(cand))
                except Exception:
                    pass
                os.environ["PATH"] = str(cand) + os.pathsep + os.environ.get("PATH", "")
    return added


CUDA_DLL_DIRS = register_cuda_dlls()

ASR_PRESETS: Dict[str, Tuple[str, str]] = {
    # 显示名 -> (HuggingFace 仓库, 本地目录名)
    "large-v3-turbo": ("deepdml/faster-whisper-large-v3-turbo-ct2", "large-v3-turbo"),
    "large-v3": ("Systran/faster-whisper-large-v3", "large-v3"),
    "kotoba-v2.0": ("kotoba-tech/kotoba-whisper-v2.0-faster", "kotoba-v2.0"),
    "medium": ("Systran/faster-whisper-medium", "medium"),
    "small": ("Systran/faster-whisper-small", "small"),
    "base": ("Systran/faster-whisper-base", "base"),
}

LANG_NAMES = {
    "auto": "自动检测",
    "zh": "中文",
    "en": "英语",
    "ja": "日语",
    "ko": "韩语",
    "ru": "俄语",
    "fr": "法语",
    "de": "德语",
    "es": "西班牙语",
}

# 目标语言 -> (Kokoro 语言码, SAPI 语音名关键字, 兜底语速基准)
KOKORO_LANG = {"zh": "cmn", "en": "en-us", "ja": "ja", "ko": "ko"}

# 每种语言可用的音色池，按说话人轮流分配，让不同的人听起来是不同嗓子。
# 只列本地已经下载过的音色，缺的会自动退回单音色。
KOKORO_VOICE_POOL = {
    "zh": ["zf_xiaoxiao", "zm_yunjian", "zf_xiaobei", "zm_yunxi"],
    "en": ["af_bella", "am_michael"],
    "ja": ["jf_alpha", "jm_kumo"],
}
SAPI_LANG_KEYWORD = {"zh": ("chinese", "zh-cn", "huihui"), "en": ("english", "en-us", "zira")}


# ---------------------------------------------------------------------------
# 落盘日志（进程关闭后仍可回溯）
# ---------------------------------------------------------------------------
_LOG_LOCK = threading.Lock()
_LOG_MAX_BYTES = 8 * 1024 * 1024


def log_file_path() -> Path:
    return LOG_DIR / f"client_{time.strftime('%Y%m%d')}.log"


def write_log_file(msg: str, level: str = "info") -> None:
    """把一行日志追加到 cache/logs/client_YYYYMMDD.log，超过 8MB 自动轮转。"""
    if not msg:
        return
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = log_file_path()
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level.upper():5s}] {msg}\n"
        with _LOG_LOCK:
            try:
                if path.exists() and path.stat().st_size > _LOG_MAX_BYTES:
                    backup = path.with_suffix(".1.log")
                    if backup.exists():
                        backup.unlink()
                    path.rename(backup)
            except Exception:
                pass
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass  # 日志写失败绝不能影响主流程


# ---------------------------------------------------------------------------
# 事件
# ---------------------------------------------------------------------------
def ev_status(state: str) -> Dict[str, Any]:
    return {"type": "status", "state": state}


def ev_log(msg: str, level: str = "info") -> Dict[str, Any]:
    return {"type": "log", "level": level, "msg": msg, "ts": time.time()}


def ev_subtitle(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "subtitle", **payload}


class EventBus:
    """线程安全的事件出口，UI 侧轮询。"""

    def __init__(self, maxsize: int = 2000) -> None:
        self._q: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=maxsize)

    def put(self, event: Dict[str, Any]) -> None:
        try:
            self._q.put_nowait(event)
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(event)
            except queue.Full:
                pass

    def drain(self, limit: int = 200) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for _ in range(limit):
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                break
        return out


# ---------------------------------------------------------------------------
# 队列：满了丢最旧
# ---------------------------------------------------------------------------
class DropOldestQueue(queue.Queue):
    def __init__(self, maxsize: int = 3) -> None:
        super().__init__(maxsize=max(1, maxsize))
        self.dropped = 0

    def put_drop(self, item: Any) -> bool:
        """入队；满则丢弃最旧的一条。返回是否发生了丢弃。"""
        dropped = False
        while True:
            try:
                self.put_nowait(item)
                return dropped
            except queue.Full:
                try:
                    self.get_nowait()
                    self.dropped += 1
                    dropped = True
                except queue.Empty:
                    return dropped

    def clear(self) -> None:
        while True:
            try:
                self.get_nowait()
            except queue.Empty:
                return


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class StreamResampler:
    """流式重采样：带相位累加，避免逐块取整造成的时间基漂移与接缝。"""

    def __init__(self, sr_in: int, sr_out: int) -> None:
        self.sr_in = int(sr_in)
        self.sr_out = int(sr_out)
        self.ratio = self.sr_in / float(self.sr_out)
        self._pos = 0.0
        self._tail = np.zeros(0, dtype=np.float32)

    def process(self, block: np.ndarray) -> np.ndarray:
        if self.sr_in == self.sr_out:
            return block.astype(np.float32, copy=False)
        x = np.concatenate((self._tail, block.astype(np.float32, copy=False))) if self._tail.size else block.astype(np.float32, copy=False)
        if x.size < 2:
            self._tail = x[-1:] if x.size else self._tail
            return np.zeros(0, dtype=np.float32)

        # 降采样前做轻度低通，抑制混叠
        if self.ratio >= 1.5:
            k = np.array([0.1, 0.2, 0.4, 0.2, 0.1], dtype=np.float32)
            x = np.convolve(x, k, mode="same").astype(np.float32)

        n_out = int(np.floor((x.size - 1 - self._pos) / self.ratio)) + 1
        if n_out <= 0:
            self._tail = x[-1:]
            return np.zeros(0, dtype=np.float32)

        idx = self._pos + np.arange(n_out, dtype=np.float64) * self.ratio
        out = np.interp(idx, np.arange(x.size, dtype=np.float64), x).astype(np.float32)
        self._pos = float(idx[-1] + self.ratio - (x.size - 1))
        self._tail = x[-1:]
        return out


def resample_audio(data: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    """线性插值重采样（降采样前先做滑动平均抗混叠），足够语音场景使用。"""
    if sr_in == sr_out or data.size == 0:
        return data.astype(np.float32, copy=False)
    x = data.astype(np.float32, copy=False)
    if sr_out < sr_in:
        factor = max(1, int(round(sr_in / sr_out)))
        if factor > 1 and x.size > factor:
            kernel = np.ones(factor, dtype=np.float32) / factor
            x = np.convolve(x, kernel, mode="same").astype(np.float32)
    n_out = int(round(x.size * sr_out / sr_in))
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, num=x.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, x).astype(np.float32)


def clean_for_tts(text: str) -> str:
    """去掉 Markdown / 引号 / 括号注释等 TTS 不该念的内容。"""
    if not text:
        return ""
    t = text.strip()
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"[*_#`>]+", " ", t)
    t = re.sub(r"[\(（][^)）]{0,30}[\)）]", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip(" \"'“”‘’「」【】")


def truncate_for_tts(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for sep in ("。", "！", "？", ".", "!", "?", "；", ";", "，", ","):
        idx = cut.rfind(sep)
        if idx >= max_chars * 0.5:
            return cut[: idx + 1]
    return cut


def script_matches(text: str, lang: str) -> bool:
    """粗判识别结果的文字是否与设定的源语言一致。

    Whisper 在切得很碎的音频上偶发"串台"（英文片段输出成日文），
    这种结果翻译出来全是错的，不如直接丢掉。
    """
    if not text or not lang or lang == "auto":
        return True
    han = kana = hangul = latin = other = 0
    for ch in text:
        if not ch.isalpha():
            continue
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF:      # 平假名 / 片假名
            kana += 1
        elif 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF:  # 汉字
            han += 1
        elif 0xAC00 <= o <= 0xD7AF:    # 谚文
            hangul += 1
        elif o < 0x0250:               # 拉丁字母
            latin += 1
        else:
            other += 1
    total = han + kana + hangul + latin + other
    if total == 0:
        return True
    base = lang.split("-")[0]
    if base == "en":
        return latin / total >= 0.7
    if base == "zh":
        return (han + latin) / total >= 0.7 and kana / total < 0.3
    if base == "ja":
        return (han + kana) / total >= 0.5
    if base == "ko":
        return hangul / total >= 0.4
    return True


_STRONG_SPLIT = re.compile(r"(?<=[。！？；;])\s*|(?<=[.!?])(?=\s)")
_WEAK_SEPS = "，,、：:；; "

# ---------------------------------------------------------------------------
# 非语音 / 幻听过滤
#
# 直播里的音乐、掌声、噪声喂给 Whisper，它不会返回空，而是"编"出一段话，
# 而且编来编去就那几句。这里用 Whisper 自己的三个置信度指标 + 短语黑名单来识别：
#   no_speech_prob    这一段像不像非语音（越大越不像人说话）
#   avg_logprob       识别置信度（越负越不可信）
#   compression_ratio 文本重复度（越大越像在复读，正常文本约 1.5~2.0）
# ---------------------------------------------------------------------------
HALLUCINATION_PHRASES = (
    # 中文
    "请不吝点赞", "点赞订阅转发", "订阅转发打赏", "打赏支持明镜", "明镜与点点",
    "字幕由", "字幕志愿者", "amara.org", "amara",
    # 英文
    "thank you for watching", "thanks for watching", "thank you for join",
    "please subscribe", "subscribe to my channel", "like and subscribe",
    # 日语（动画/直播里最常见的静音幻觉，实测日志里反复出现）
    "ご視聴ありがとうございました",
    "ご視聴いただきありがとうございました",
    "最後までご視聴いただきありがとうございました",
    "字幕は自動生成されています",
    "ご不明な点はお問い合わせください",
    "チャンネル登録よろしくお願いします",
)

_NORM_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _norm_text(s: str) -> str:
    return _NORM_RE.sub("", (s or "").lower())


def is_hallucination_phrase(text: str) -> bool:
    """命中常见的 Whisper 幻听短语。"""
    t = _norm_text(text)
    if not t:
        return True
    for p in HALLUCINATION_PHRASES:
        pn = _norm_text(p)
        if pn and (t == pn or (len(t) <= 26 and pn in t)):
            return True
    return False


def judge_transcript(text: str, stats: Dict[str, Any], cfg: Dict[str, Any]) -> Tuple[bool, str]:
    """判断这段识别结果值不值得用。返回 (是否可用, 不可用原因)。"""
    text = (text or "").strip()
    if not text:
        return False, "空结果"
    if is_hallucination_phrase(text):
        return False, "已知幻听短语"

    ns = float(stats.get("no_speech", 0.0))
    lp = float(stats.get("avg_logprob", 0.0))
    cr = float(stats.get("compression", 1.0))
    ns_th = float(cfg.get("hallucination_no_speech", 0.90))
    cr_th = float(cfg.get("hallucination_compression", 2.8))
    lp_th = float(cfg.get("hallucination_logprob", -1.5))

    if ns >= ns_th:
        return False, f"判定非语音 no_speech={ns:.2f}"
    if cr >= cr_th:
        return False, f"重复幻觉 compression={cr:.2f}"
    if lp <= lp_th and ns >= 0.5:
        return False, f"低置信 logprob={lp:.2f} no_speech={ns:.2f}"
    return True, ""


_RE_MT_LABEL = re.compile(r"^\s*(?:译文|翻译|中文|中文译文)\s*[:：]\s*")
# 解释性括注：混元爱写「（即…）」「（也就是…）」，字幕里很碍眼；正常括注保留
_RE_MT_SEMI = re.compile(r"[；;]")
# 解释性括注 / 注释段：只进字幕，不进 TTS（见 speak_text_of）
_RE_PAREN_ANY = re.compile(r"[（(][^（）()]*[）)]")
_RE_NOTE_LINE = re.compile(r"^\s*(?:注|说明|解释|备注|更正|译注)\s*[:：]")


def cleanup_old_logs(days: int = 7) -> int:
    """删除 N 天前的日志文件，返回删除个数。

    按大小轮转只处理"单个文件太大"，不管"旧日期文件越积越多"；
    长跑几个月后 cache/logs 会堆出上百个文件。
    """
    if not LOG_DIR.exists():
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for p in LOG_DIR.glob("*.log*"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except Exception:
            pass
    return removed


def rotate_big_file(path: Path, max_bytes: int) -> bool:
    """单个文件超过阈值就改名留一份，返回是否发生了轮转。

    专治 ollama_serve.log：Ollama 自己的 INFO 日志非常啰嗦，且不受我们的
    写日志逻辑控制，不主动截断会一直涨（实测两天 19MB）。
    """
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            backup = path.with_suffix(".1" + path.suffix)
            if backup.exists():
                backup.unlink()
            path.rename(backup)
            return True
    except Exception:
        pass
    return False


def humanize_error(exc: BaseException) -> str:
    """把技术异常翻成人话，字幕和日志里都不该直接甩 CUDA/HTTP 术语。

    原文仍写进日志文件（便于排查），这里只负责给用户看的那一层。
    """
    msg = str(exc) or type(exc).__name__
    low = msg.lower()
    if isinstance(exc, ConnectionError) or "未连接" in msg:
        return "翻译服务未响应，正在自动恢复"
    if "out of memory" in low or "cuda" in low and "memory" in low:
        return "显存不足，已切换轻量模式"
    if "not found" in low and "model" in low:
        return "模型不存在，请检查模型设置"
    if "timeout" in low or "timed out" in low:
        return "翻译超时，已跳过本句"
    if "http 5" in low or "500" in low or "503" in low:
        return "翻译服务暂时不可用"
    if "http 4" in low:
        return "翻译请求被拒绝，请检查设置"
    return "翻译出错，已跳过本句"


def clean_translation(text: str) -> str:
    """清洗译文里的模型赘余，**保留解释性括注**（只显示不朗读，见 speak_text_of）。

    实测混元会输出：`修理；修复；解决；安排`（多译法罗列）、
    `推出一款速度更快的产品……`（结尾省略号）。
    清洗要保守：只处理明确的赘余形态，括注和正常分号不动——
    括注里的解释/上下文纠错对用户理解有价值，字幕保留、播报时再剥掉。
    """
    t = (text or "").strip()
    if not t:
        return t
    t = _RE_MT_LABEL.sub("", t)
    # 多译法罗列：整句由 2 个以上短词用分号堆成，且没有其他标点 → 只留第一个
    parts = [p.strip() for p in _RE_MT_SEMI.split(t) if p.strip()]
    if (
        len(parts) >= 2
        and all(len(p) <= 6 for p in parts)
        and not re.search(r"[，。！？、,.!?]", t)
    ):
        t = parts[0]
    t = t.rstrip("…").rstrip(".").strip()
    return t


def speak_text_of(text: str, strip_annotations: bool = True) -> str:
    """生成「只用于 TTS 朗读」的译文：解释性内容只显示不朗读。

    规则（strip_annotations=True 时）：
    1. 任何括注 `（…）` / `(…)` 整体剥掉 —— 模型的解释、术语对照、
       上下文纠错几乎都在括号里，念出来又长又打断语义；
    2. `注：…` / `说明：…` / `更正：…` 等独立解释分句整段剥掉；
    3. 剥完只剩标点/空白视为"整句都是解释"，返回空串 —— 字幕照常显示，
       但不入 TTS 队列（不朗读）。
    """
    t = (text or "").strip()
    if not t:
        return ""
    if strip_annotations:
        t = _RE_PAREN_ANY.sub("", t)
        # 按换行/分号拆分并保留分隔符，丢掉解释段及其前面的分隔符
        parts = re.split(r"([\n;；])", t)
        kept: List[str] = []
        drop_sep = False
        for i, seg in enumerate(parts):
            if i % 2 == 1:  # 分隔符
                if not drop_sep:
                    kept.append(seg)
                continue
            if seg.strip() and _RE_NOTE_LINE.match(seg.strip()):
                if kept and kept[-1] in ("\n", ";", "；"):
                    kept.pop()
                drop_sep = True
            else:
                drop_sep = False
                kept.append(seg)
        t = "".join(kept)
    # 清理剥括号留下的空壳与孤立标点
    t = re.sub(r"[ \t]+", " ", t).strip()
    t = t.strip("，、；;,.。！？!?…— ").strip()
    return t


def is_hotword_echo(text: str, hotwords: str, audio_sec: float, no_speech: float = 0.0) -> bool:
    """判断识别结果是否只是热词前缀的复读（而非真的听到）。

    机制：热词以 sot_prev 上文前缀注入，音频含糊时模型会顺着前缀念出来。
    日志实测 6.9s 的片段只吐出 `Jensen Huang, RTX` 三个词，物理上不可能。

    判据（两条同时成立）：
    1. 结果**完全**由热词构成 —— 真实句子总会带别的词，这条能挡掉绝大多数误杀；
    2. 时长撑不起这句话，或模型自己判定非语音：
       按 4 字符/秒的保守语速下限估（正常英文 10+ 字符/秒），
       低于这个密度说明大段音频里其实没人说话。
    短碎片（<hotwords_min_sec）本就不注入热词，由调用方那层负责。
    """
    t = _norm_text(text)
    if not t or not hotwords:
        return False
    hw = _norm_text(hotwords)
    if not hw:
        return False
    # 结果必须完全落在热词集合内（拆词逐个核对，允许顺序不同）
    tokens = [w for w in re.split(r"[\s,，、;；]+", text) if w.strip()]
    if not tokens:
        return False
    if any(not _norm_text(w) or _norm_text(w) not in hw for w in tokens):
        return False
    # 全部由热词构成：再看时长/置信度是否支持"真有人在说"
    if no_speech >= 0.6:
        return True
    return len(t) / max(0.2, audio_sec) < 4.0


def estimate_speak_sec(text: str, lang: str = "") -> float:
    """估算 1.0x 语速下的朗读时长（秒）——积压提速按「时长债务」加权用。

    实测 OneCore 中文约 4.2 字/s、拉丁文约 14 字符/s；长句欠的时间远比句数多，
    只按句数提速会让 8s 的长句堆出十几秒延迟。
    """
    t = (text or "").strip()
    if not t:
        return 0.0
    cjk = sum(1 for ch in t if _is_cjk(ch))
    other = len(t) - cjk
    sec = cjk / 4.2 + other / 14.0
    return max(0.3, min(60.0, sec))


def compute_backlog_boost(backlog: int, threshold: int = 1, boost: float = 1.35,
                          lag_sec: float = 0.0, pending_sec: float = 0.0) -> float:
    """积压提速倍率：排队句数 + 预计朗读时长 + 已滞后时间，三路加权。

    backlog 是队列里还排着的句数（不含正在合成/播报的这一句）；
    pending_sec 是这些句在 1.0x 语速下的预计朗读总时长 —— 长句债。
    目标：尽量把积压压回两句以内，保持最短延迟。返回「语速倍率的倍率」，
    最终语速 = base_speed * 返回值，再截到 4.0x。
    """
    th = max(1, int(threshold))
    pending = max(0, int(backlog))
    if pending < th:
        return 1.0
    over = pending - th
    factor = max(1.0, float(boost)) + 0.18 * over
    if pending_sec > 0:
        # 长句债务：欠的朗读秒数越多提得越快（上限 +1.6）
        factor += min(1.6, float(pending_sec) * 0.10)
    if lag_sec > 2.0:
        # 已滞后本身也说明追不上：每多滞后 1s 再加一点，最多加 0.9
        factor += min(0.9, (lag_sec - 2.0) * 0.07)
    return min(4.0, factor)


def is_suspect(text: str, stats: Dict[str, Any]) -> bool:
    """可疑但还不至于直接丢 —— 值得换参数重试一次。"""
    if not (text or "").strip():
        return True
    if is_hallucination_phrase(text):
        return True
    return (
        float(stats.get("no_speech", 0.0)) >= 0.55
        or float(stats.get("avg_logprob", 0.0)) <= -1.0
        or float(stats.get("compression", 1.0)) >= 2.3
    )


_WORD_END = " \t\n，。、！？；：,.!?;:…—"
_CJK_RANGE = ("\u4e00", "\u9fff")


def _is_cjk(ch: str) -> bool:
    return _CJK_RANGE[0] <= ch <= _CJK_RANGE[1]


def _is_align_char(ch: str) -> bool:
    """参与对齐的字符：字母、数字、汉字、假名。标点和空格不参与。"""
    return ch.isalnum()


def _align_key(s: str) -> Tuple[str, List[int]]:
    """把文本压成"只含实义字符"的序列，并记录每个字符在原文中的下标。

    为什么不能直接用原文求公共前缀：Whisper 在短音频上标点抖动很厉害，
    `Hello every-` 和 `Hello, everyone.` 的字符级公共前缀只有 5，
    对齐会被一个逗号卡死，永远提交不出去。
    """
    key: List[str] = []
    idx: List[int] = []
    for i, ch in enumerate(s):
        if _is_align_char(ch):
            key.append(ch.lower())
            idx.append(i)
    return "".join(key), idx


def common_prefix_len(a: str, b: str) -> int:
    """两段文本的最长公共前缀长度（逐字符，够用且快）。"""
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def strip_committed(full: str, committed: str) -> str:
    """从终稿里剥掉同传阶段已经提交过的前缀，返回剩余部分。

    ASR 两次跑同一段音频结果可能有细微差异（标点、助词），所以不能只做
    startswith 判断；对不上时用模糊对齐找 committed 的结尾位置。
    覆盖率太低说明这段终稿和增量结果差太多，保守起见整段重翻。
    """
    if not committed:
        return full
    if full.startswith(committed):
        return full[len(committed):]
    sm = difflib.SequenceMatcher(None, committed, full, autojunk=False)
    blocks = [b for b in sm.get_matching_blocks() if b.size >= 2]
    if not blocks:
        return full
    covered = sum(b.size for b in blocks) / max(1, len(committed))
    if covered < 0.6:
        return full
    end = blocks[-1].b + blocks[-1].size
    return full[end:]


def split_sentences(text: str, max_len: int = 80) -> List[str]:
    """把一段 ASR 文本切成句子。

    先按句末标点切；过长的句子再按逗号/空格就近切，最后才硬切。
    这样每句都能独立送翻译和 TTS，第一句不必等整段说完就能出译文。
    """
    text = (text or "").strip()
    if not text:
        return []

    out: List[str] = []
    for part in _STRONG_SPLIT.split(text):
        part = (part or "").strip()
        if not part:
            continue
        while len(part) > max_len:
            window = part[:max_len]
            cut = -1
            for ch in _WEAK_SEPS:
                idx = window.rfind(ch)
                if idx > cut:
                    cut = idx
            if cut < max_len * 0.4:
                cut = max_len - 1
            piece = part[: cut + 1].strip()
            if piece:
                out.append(piece)
            part = part[cut + 1 :].strip()
        if part:
            out.append(part)
    return out


# ---------------------------------------------------------------------------
# 翻译：本地 Ollama
# ---------------------------------------------------------------------------
def find_ollama_exe() -> Optional[str]:
    """定位 ollama.exe：先查常见安装位置，再查 PATH。"""
    candidates: List[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Programs" / "Ollama" / "ollama.exe")
    for env in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "Ollama" / "ollama.exe")
    for c in candidates:
        if c.is_file():
            return str(c)
    from shutil import which

    return which("ollama")


class OllamaTranslator:
    """本地 Ollama 客户端。

    * 只走 127.0.0.1，`trust_env=False` 避免被系统代理劫持（代理会让本地请求 502/超时）。
    * 连接超时 2s，读超时走配置；服务没起来时快速失败，不会把流水线拖成 4 秒一句。
    * 连续失败进入 5s 熔断，期间直接抛错，避免每句都白等。
    * `ensure_running()` 可在服务未启动时自动拉起 ollama serve。
    """

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.base_url = str(cfg.get("base_url", "http://127.0.0.1:11434")).rstrip("/")
        self.model = str(cfg.get("model", "qwen2.5:7b"))
        self.timeout = float(cfg.get("timeout", 40))
        # 同传专用小模型：Hy-MT3-1.8B-StreamRevise，专为实时字幕微调
        # （保留正确前缀、增量扩展、进行中不加句号）。终稿仍走 7B 重译覆盖。
        self.stream_model = str(cfg.get("stream_model", "streamrevise:1.8b"))
        self.stream_enabled = bool(cfg.get("stream_enabled", True))

        self.temperature = float(cfg.get("temperature", 0.7))
        self.top_p = float(cfg.get("top_p", 0.6))
        self.top_k = int(cfg.get("top_k", 20))
        self.repeat_penalty = float(cfg.get("repeat_penalty", 1.05))
        self.num_predict = int(cfg.get("num_predict", 320))
        self.num_ctx = int(cfg.get("num_ctx", 2048))
        # 限制放到 GPU 的层数：8GB 卡上 ASR(1.2G)+MT(5G)+系统(0.5G) 会把显存吃干，
        # 直播视频硬解一进来就触发 WDDM 分页，ASR/MT 从毫秒级劣化到数秒级。
        # 24 层约留 2.1GB 给视频；0 表示不限制（全量上卡）。
        self.num_gpu = int(cfg.get("num_gpu", 0))
        self.keep_alive = str(cfg.get("keep_alive", "15m"))
        self.connect_timeout = float(cfg.get("connect_timeout", 2.0))

        self._session = None
        self._lock = threading.Lock()
        self._down_until = 0.0
        self._last_error = ""
        self._start_proc: Optional[subprocess.Popen] = None

        # 术语表：专有名词保护 + 常见错译修正
        self.glossary: Optional[Glossary] = None
        gpath = cfg.get("glossary")
        if gpath:
            try:
                g = Glossary(Path(str(gpath)))
                if g.load(create_if_missing=True):
                    self.glossary = g
            except Exception:
                self.glossary = None

    # -- 基础设施 -----------------------------------------------------------
    @property
    def session(self):
        import requests

        if self._session is None:
            s = requests.Session()
            s.trust_env = False          # 本地回环绝不走代理
            s.headers.update({"Content-Type": "application/json"})
            self._session = s
        return self._session

    def _mark_down(self, err: str) -> None:
        self._down_until = time.time() + 5.0
        self._last_error = err

    def ping(self, timeout: float = 2.5) -> Tuple[bool, str]:
        try:
            r = self.session.get(f"{self.base_url}/api/tags", timeout=(self.connect_timeout, timeout))
            r.raise_for_status()
            models = [m.get("name", "") for m in r.json().get("models", [])]
            self._down_until = 0.0
            self._last_error = ""
            return True, f"Ollama 在线，已装模型 {len(models)} 个"
        except Exception as exc:
            self._mark_down(str(exc))
            return False, f"Ollama 未连接（{type(exc).__name__}）"

    def list_models(self, timeout: float = 5.0) -> List[str]:
        try:
            r = self.session.get(f"{self.base_url}/api/tags", timeout=(self.connect_timeout, timeout))
            r.raise_for_status()
            return sorted(m.get("name", "") for m in r.json().get("models", []) if m.get("name"))
        except Exception:
            return []

    # -- 自动拉起 -----------------------------------------------------------
    def ensure_running(self, wait: float = 30.0, log=None) -> Tuple[bool, str]:
        """服务没起来时自动执行 `ollama serve`，并轮询等待就绪。"""
        ok, msg = self.ping()
        if ok:
            return True, msg

        exe = find_ollama_exe()
        if not exe:
            return False, "未找到 ollama.exe，请手动启动 Ollama 后重试"

        if self._start_proc is not None and self._start_proc.poll() is None:
            pass  # 已在启动中，继续等
        else:
            if log:
                log(f"Ollama 未运行，正在自动启动：{exe}")
            env = dict(os.environ)
            # 同传/终稿分工需要 SR(1.8B) 与 7B 同时驻留，默认只保留 1 个模型会把
            # 另一个挤掉，每次切换重载 3~5 秒，分工就失去意义。
            env.setdefault("OLLAMA_MAX_LOADED_MODELS", "2")
            # Flash Attention 本身省约 10~20% 显存，且是 KV cache 量化的前置条件。
            env.setdefault("OLLAMA_FLASH_ATTENTION", "1")
            # KV cache 量化 q8_0：KV 显存约减半，翻译质量几乎无损。
            env.setdefault("OLLAMA_KV_CACHE_TYPE", "q8_0")
            # num_gpu 是模型加载期参数，通过 /api/chat 的 options 传会被静默忽略
            # （社区 2026-04 实测验证），必须在 serve 启动时用环境变量注入才生效。
            if self.num_gpu > 0:
                env.setdefault("OLLAMA_NUM_GPU", str(self.num_gpu))
            try:
                # 把 ollama 自己的输出也留下来，出问题时能对照看
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                # Ollama 的 INFO 日志极啰嗦（两天 19MB），启动前先轮转一次
                rotate_big_file(LOG_DIR / "ollama_serve.log", 8 * 1024 * 1024)
                out = open(LOG_DIR / "ollama_serve.log", "ab", buffering=0)
                self._start_proc = subprocess.Popen(
                    [exe, "serve"],
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | NEW_PROCESS_GROUP
                    close_fds=True,
                )
            except Exception as exc:
                return False, f"启动 Ollama 失败：{exc}"

        t0 = time.time()
        while time.time() - t0 < wait:
            time.sleep(0.6)
            ok, msg = self.ping(timeout=2.0)
            if ok:
                return True, f"Ollama 已自动启动（{time.time() - t0:.1f}s）"
        return False, f"Ollama 启动超时（{wait:.0f}s），请手动确认服务是否正常"

    # -- 卸载 / 故障判定 -----------------------------------------------------
    def unload(self, timeout: float = 6.0) -> bool:
        """让 Ollama 立刻卸载模型，释放显存（停止翻译时调用）。

        同传/终稿分工时有两个模型驻留，必须都卸掉，否则 8GB 卡上会一直占着 5GB。
        """
        models = [self.model]
        if self.stream_enabled and self.stream_model != self.model:
            models.append(self.stream_model)
        ok = True
        for m in models:
            try:
                r = self.session.post(
                    f"{self.base_url}/api/generate",
                    json={"model": m, "keep_alive": 0},
                    timeout=(self.connect_timeout, timeout),
                )
                ok = ok and r.status_code == 200
            except Exception:
                ok = False
        return ok

    @staticmethod
    def is_recoverable(exc: BaseException) -> bool:
        """判断这个失败值不值得重启后端。

        连接类错误、5xx、模型加载失败 → 值得重启；
        模型不存在（404 / not found）→ 重启也没用，只会死循环。
        """
        if isinstance(exc, ConnectionError):
            return True
        msg = str(exc)
        low = msg.lower()
        if "not found" in low and "model" in low:
            return False
        if "未连接" in msg:
            return True
        for token in ("HTTP 5", "HTTP 4", "500", "503", "模型加载", "loading model"):
            if token in msg:
                return True
        return False

    # -- 翻译 ---------------------------------------------------------------
    def _build_prompt(self, text: str, tgt: str, context: str = "") -> str:
        """按 Hy-MT3 官方格式构造 user prompt。

        关键：该模型没有默认 system prompt，指令必须放在 user 里。
        官方两种结构（实测官方格式的指代处理明显优于自定义 system prompt）：
          无上文 → 「将以下文本翻译为{lang}，注意只需要输出翻译后的结果，不要额外解释：」
          有上文 → 「【背景信息】… 请结合背景信息将以下文本翻译为{lang}。【待翻译文本】…」
        目标语言必须用全称（中文/英语/日语），与训练时的指令形式一致。
        """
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

    def _options(self, num_predict: Optional[int] = None) -> Dict[str, Any]:
        """统一构造推理参数。

        注意：warmup 与正式翻译必须传完全一致的 options（尤其是 num_ctx），
        否则 Ollama 会认为配置变了，把模型卸载重载一次，首句又要多等 4 秒。
        Hy-MT3 官方推荐 7B：temperature 0.7 / top_p 0.6 / top_k 20 / repeat 1.05。
        """
        opts = {
            "temperature": self.temperature,
            "num_predict": self.num_predict if num_predict is None else num_predict,
            "num_ctx": self.num_ctx,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "repeat_penalty": self.repeat_penalty,
        }
        # 注意：num_gpu 是模型加载期参数，放在 /api/chat 的 options 里会被 Ollama
        # 静默忽略（社区 2026-04 实测验证）。正确做法是启动 serve 时注入
        # OLLAMA_NUM_GPU 环境变量（见 ensure_running），或写进 Modelfile。
        # 这里不再把它塞进 options，避免「以为生效其实没生效」的假象。
        return opts

    def warmup(self, warm_stream: bool = True) -> Tuple[bool, str]:
        """预加载模型并跑一次真实长度的生成。

        只发 num_predict=1 不够：Ollama 的 CUDA graph 会按实际解码长度重新捕获，
        导致第一句真实语音仍然要等 3~4 秒。这里用真实 prompt 结构 + 短句生成 24 token，
        把 prompt 缓存和 graph 都预热掉。

        warm_stream=False 时跳过 1.8B 同传小模型的预热：非同传模式用不到它，
        在 8GB 卡上能省约 1.1GB 显存（按需驻留）。
        """
        t0 = time.time()
        try:
            payload = {
                "model": self.model,
                "messages": [
                    {"role": "user", "content": self._build_prompt("Hello, this is a warm up.", "zh")},
                ],
                "stream": False,
                "keep_alive": self.keep_alive,
                "options": self._options(num_predict=24),
            }
            r = self.session.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=(self.connect_timeout, max(self.timeout, 180)),
            )
            if r.status_code != 200:
                return False, f"预热失败 HTTP {r.status_code}: {r.text[:120]}"
            self._down_until = 0.0
            # 同传小模型也预热一次，否则第一句同传要等它加载 3~5 秒。
            # 非同传模式（warm_stream=False）不加载它，省下 8GB 卡上约 1.1GB 显存。
            if warm_stream and self.stream_enabled and self.stream_model != self.model:
                try:
                    self.translate_stream("Hello, this is a warm up.", "zh", final=False)
                except Exception:
                    pass
            return True, f"翻译模型已预热（{time.time() - t0:.1f}s）"
        except Exception as exc:
            self._mark_down(str(exc))
            return False, f"预热失败：{type(exc).__name__}: {exc}"

    def translate(self, text: str, src: str, tgt: str, context: str = "") -> str:
        text = (text or "").strip()
        if not text:
            return ""
        if src != "auto" and src == tgt:
            return text

        # 术语表：源文里的专有名词先换成目标语译名（Hy-MT3 对中英混排接受度很好），
        # 译文出来后再做一次错译修正。
        if self.glossary is not None:
            text = self.glossary.inject(text)
        prompt = self._build_prompt(text, tgt, context)
        out = self._chat(prompt)
        if self.glossary is not None:
            out = self.glossary.fix(out)
        return out

    # -- 同传专用：StreamRevise ---------------------------------------------
    def _build_stream_prompt(
        self, src: str, tgt: str, prev_tgt: str = "", context: str = "", final: bool = False
    ) -> str:
        """StreamRevise 的定制 prompt：必须带「上一版译文」和「状态」才能触发前缀保留。

        与官方 7B 格式的差别：多两段——前文上下文（纯原文）和上一版译文，
        并用「进行中 / 本句结束」告诉模型这次要不要补全句尾。
        """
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

    def translate_stream(
        self, src: str, tgt: str, prev_tgt: str = "", context: str = "", final: bool = False
    ) -> str:
        """同传增量翻译。返回**完整**译文（不是增量），由调用方做差分。"""
        if not self.stream_enabled or not (src or "").strip():
            return ""
        prompt = self._build_stream_prompt(src, tgt, prev_tgt, context, final)
        # 官方要求贪心解码：采样会让几乎相同的 ASR 更新产生不同措辞，字幕会抖
        opts = {
            "temperature": 0.0,
            "top_k": 1,
            "repeat_penalty": 1.0,
            "num_predict": 160,
            "num_ctx": 2048,
        }
        return self._chat(prompt, model=self.stream_model, options=opts)

    def _chat(self, prompt: str, model: Optional[str] = None, options: Optional[Dict[str, Any]] = None) -> str:
        # 熔断：刚失败过就直接抛，别让每句都白等 2 秒
        if time.time() < self._down_until:
            raise ConnectionError(f"Ollama 未连接：{self._last_error[:120]}")

        payload = {
            "model": model or self.model,
            "messages": [
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": options or self._options(),
        }
        try:
            r = self.session.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=(self.connect_timeout, self.timeout),
            )
        except Exception as exc:
            self._mark_down(str(exc))
            raise ConnectionError(f"Ollama 未连接：{type(exc).__name__}: {str(exc)[:120]}") from exc

        if r.status_code != 200:
            self._mark_down(f"HTTP {r.status_code}")
            raise RuntimeError(f"Ollama HTTP {r.status_code}: {r.text[:160]}")

        self._down_until = 0.0
        data = r.json()
        out = (data.get("message") or {}).get("content", "") or data.get("response", "")
        return self._postprocess(out)

    @staticmethod
    def _postprocess(out: str) -> str:
        t = (out or "").strip()
        if not t:
            return ""
        t = re.sub(r"^\s*(译文|翻译|Translation)\s*[:：]\s*", "", t, flags=re.I)
        t = t.strip().strip('"').strip("“”").strip("'").strip()
        t = re.sub(r"\s*\n+\s*", " ", t)
        return t.strip()


def create_translator(mt_cfg: Dict[str, Any]):
    """按 provider 创建翻译后端：ollama（本地）/ llamacpp（本地自带 llama-server）/
    openai（OpenAI 兼容云）/ deepl。

    各后端实现同一套接口（translate / translate_stream / ping / warmup /
    ensure_running / list_models / unload / is_recoverable / glossary 等），
    PipelineWorker 通过此工厂拿到实例，无需关心具体是本地还是云。
    """
    provider = str((mt_cfg or {}).get("provider", "ollama")).lower()
    if provider == "openai":
        return CloudTranslator(mt_cfg, protocol="openai")
    if provider == "deepl":
        return CloudTranslator(mt_cfg, protocol="deepl")
    if provider in ("llamacpp", "llama.cpp", "llama_cpp", "llama-server"):
        from llamacpp_translator import LlamaCppTranslator

        return LlamaCppTranslator(mt_cfg)
    return OllamaTranslator(mt_cfg)


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------
class BaseTTS:
    name = "base"

    def available(self) -> bool:
        return False

    def supports(self, lang: str) -> bool:
        return True

    def synth(self, text: str, lang: str, speed: float,
              speaker: int = 0) -> Optional[Tuple[np.ndarray, int]]:
        return None


class KokoroTTS(BaseTTS):
    """Kokoro-82M ONNX，跑在 CPU，不占 4060 Ti 显存。"""

    name = "kokoro"

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.model_path = TTS_DIR / "kokoro-v1.0.onnx"
        self.voices_path = TTS_DIR / "voices-v1.0.npz"
        self.voice_en = str(cfg.get("voice_en", "af_bella"))
        self.voice_zh = str(cfg.get("voice_zh", "zf_xiaoxiao"))
        self._kokoro = None
        self._err: Optional[str] = None

    def available(self) -> bool:
        return self.model_path.exists() and self.voices_path.exists()

    def _load(self):
        if self._kokoro is not None:
            return self._kokoro
        from kokoro_onnx import Kokoro

        class _PatchedKokoro(Kokoro):
            """onnx-community 导出的 style 输入是 [1,256]，原版实现按 1 维传入会报错。"""

            def _infer(self, tokens, style, speed):  # type: ignore[override]
                st = np.asarray(style, dtype=np.float32)
                if st.ndim == 1:
                    st = st.reshape(1, -1)
                inputs = {
                    self._tokens_input: np.array(
                        [[0, *tokens, 0]], dtype=self._input_dtypes[self._tokens_input]
                    ),
                    "style": st,
                    "speed": np.array([self._speed_value(speed)], dtype=self._input_dtypes["speed"]),
                }
                out = self.sess.run(None, inputs)
                return np.asarray(out[0]).ravel(), None

        self._kokoro = _PatchedKokoro(str(self.model_path), str(self.voices_path))
        return self._kokoro

    def supports(self, lang: str) -> bool:
        return lang.split("-")[0] in KOKORO_LANG

    def voice_for(self, lang: str, speaker: int = 0) -> str:
        """按说话人挑音色：不同人用不同嗓音，听感上能分出是谁在说。"""
        base = lang.split("-")[0]
        pool = KOKORO_VOICE_POOL.get(base)
        if pool and len(pool) > 1:
            return pool[speaker % len(pool)]
        return self.voice_zh if base == "zh" else self.voice_en

    def synth(self, text: str, lang: str, speed: float, speaker: int = 0):
        if not self.available():
            return None
        # Kokoro 的 speed 硬上限是 2.0，超过会抛 ValueError。
        # 高语速场景立即让位给 SAPI/OneCore（它们能到 3~4x），别在这里白等 3 秒合成。
        if float(speed) > 2.0:
            return None
        try:
            k = self._load()
            lang_code = KOKORO_LANG.get(lang.split("-")[0], "en-us")
            audio, sr = k.create(
                text, voice=self.voice_for(lang, speaker), speed=float(speed), lang=lang_code
            )
            audio = np.asarray(audio, dtype=np.float32).ravel()
            if audio.size < 400:
                return None
            return audio, int(sr)
        except Exception as exc:
            self._err = str(exc)
            raise


# SAPI5 的 Rate(-10..10) 与真实语速倍率不是线性关系，实测曲线如下。
# 原来的 (speed-1)*10 映射是错的：设 1.6x 实际会跑成 1.93x。
# 用查表取最近点，3.0x 正好落在 Rate 10（实测 2.99x）。
_SAPI_SPEED_RATE = (
    (0.33, -10), (0.37, -9), (0.41, -8), (0.46, -7), (0.51, -6), (0.58, -5),
    (0.64, -4), (0.72, -3), (0.80, -2), (0.89, -1), (1.00, 0), (1.11, 1),
    (1.24, 2), (1.39, 3), (1.55, 4), (1.73, 5), (1.93, 6), (2.15, 7),
    (2.40, 8), (2.68, 9), (2.99, 10),
)


def speed_to_sapi_rate(speed: float) -> int:
    """把目标倍速换算成 SAPI Rate（-10~10）。"""
    best_rate = 0
    best_diff = None
    for mul, rate in _SAPI_SPEED_RATE:
        d = abs(mul - float(speed))
        if best_diff is None or d < best_diff:
            best_diff, best_rate = d, rate
    return best_rate


class SpeakerTracker:
    """在线说话人分离：CAM++ 音色嵌入 + 余弦相似度聚类。

    为什么用 CAM++：说话人音色与内容、语言无关，纯靠声学特征就能区分。
    实测同一人两句话余弦相似度 0.81，不同人 0.27 —— 分离度极大，阈值很好定。

    模型是 ONNX（27MB），跑 CPU，单段约 40ms，不占显存。
    """

    def __init__(self, model_path: Path, threshold: float = 0.55, max_speakers: int = 6) -> None:
        self.model_path = Path(model_path)
        self.threshold = float(threshold)
        self.max_speakers = max(1, int(max_speakers))
        self._ext = None
        self._ok = False
        self._centroids: List[np.ndarray] = []
        self._counts: List[int] = []

    def load(self) -> bool:
        if not self.model_path.exists():
            return False
        try:
            import sherpa_onnx

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(self.model_path), num_threads=1
            )
            self._ext = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            self._ok = True
        except Exception:
            self._ext = None
            self._ok = False
        return self._ok

    @property
    def available(self) -> bool:
        return self._ok

    @property
    def count(self) -> int:
        return len(self._centroids)

    def reset(self) -> None:
        self._centroids = []
        self._counts = []

    def embed(self, audio: np.ndarray) -> Optional[np.ndarray]:
        if not self._ok or audio is None or audio.size < int(TARGET_SR * 0.4):
            return None
        try:
            stream = self._ext.create_stream()
            stream.accept_waveform(TARGET_SR, audio.astype(np.float32, copy=False))
            stream.input_finished()
            e = np.asarray(self._ext.compute(stream), dtype=np.float32)
            n = float(np.linalg.norm(e))
            if n <= 1e-6:
                return None
            return e / n
        except Exception:
            return None

    def identify(self, audio: np.ndarray) -> Tuple[int, float]:
        """返回 (说话人编号 0 起, 与所属中心的相似度)。识别失败返回 (0, 0.0)。"""
        emb = self.embed(audio)
        if emb is None:
            return 0, 0.0
        if not self._centroids:
            self._centroids.append(emb)
            self._counts.append(1)
            return 0, 1.0

        sims = [float(np.dot(emb, c)) for c in self._centroids]
        best = int(np.argmax(sims))
        best_sim = sims[best]

        if best_sim >= self.threshold:
            # 归入已有说话人，中心做指数平均，越用越准
            self._counts[best] += 1
            w = min(0.35, 1.0 / (self._counts[best] + 1))
            c = (1.0 - w) * self._centroids[best] + w * emb
            n = float(np.linalg.norm(c))
            self._centroids[best] = c / n if n > 1e-6 else emb
            return best, best_sim

        if len(self._centroids) < self.max_speakers:
            self._centroids.append(emb)
            self._counts.append(1)
            return len(self._centroids) - 1, 1.0

        # 名额满了，归到最像的那个
        return best, best_sim


class OneCoreTTS(BaseTTS):
    """Windows OneCore（WinRT）语音。

    比 SAPI5 多出好几个音色：本机有 Huihui(女) / Kangkang(男) / Yaoyao(女)，
    SAPI5 只能看到 Huihui 一个。这是唯一能发出**真正中文男声**的本地途径。

    实测三个音色回听相似度都是 100%，质量与 SAPI 相当（输出 16kHz，SAPI 是 22.05kHz）。

    参数语义（实测标定，和 SAPI 完全不同）：
      speaking_rate: 0.5 = 1 倍速，1.5 = 3 倍速
      audio_pitch:   1.0 = 原音高，0.5~2.0 可调
    """

    name = "onecore"

    ZH_VOICES = ("Microsoft Huihui", "Microsoft Kangkang", "Microsoft Yaoyao")

    # OneCore 的 speaking_rate=0.5 只是它自己的"标称 1 倍"，实际比 SAPI 慢一倍：
    # 同一句话 SAPI 1.0x 是 7.45s，OneCore rate=0.5 要 14.88s。
    # 0.88 是实测对齐 SAPI 正常语速的基准点（约 7.6s），这样界面上的 1.0x 才是真的 1 倍速。
    BASE_RATE = 0.88

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self._mod = None
        self._streams = None
        self._voices = None
        self._synths: Dict[str, Any] = {}
        self._err: Optional[str] = None

    # -- 可用性 -------------------------------------------------------------
    def _load(self) -> bool:
        if self._mod is not None:
            return True
        try:
            import winsdk.windows.media.speechsynthesis as sp
            from winsdk.windows.storage.streams import Buffer, DataReader, InputStreamOptions

            self._mod = sp
            self._streams = (Buffer, DataReader, InputStreamOptions)
            self._voices = list(sp.SpeechSynthesizer.all_voices)
            return True
        except Exception as exc:
            self._err = str(exc)
            self._mod = None
            return False

    def available(self) -> bool:
        return self._load()

    def supports(self, lang: str) -> bool:
        """本机 OneCore 只有中文音色，英文不走这里。"""
        return lang.split("-")[0] == "zh"

    def describe_voices(self) -> List[str]:
        if not self._load():
            return []
        return [v.display_name for v in self._voices if (v.language or "").lower().startswith("zh")]

    # -- 音色分配 -----------------------------------------------------------
    def voice_for(self, speaker: int) -> str:
        return self.ZH_VOICES[int(speaker) % len(self.ZH_VOICES)]

    def pitch_for(self, speaker: int) -> float:
        # 第二轮循环同一批音色时用音高再拉开一点
        cycle = int(speaker) // len(self.ZH_VOICES)
        return 1.0 + 0.15 * cycle

    def _synth_obj(self, voice_name: str):
        s = self._synths.get(voice_name)
        if s is not None:
            return s
        target = None
        for v in self._voices:
            if voice_name.lower() in (v.display_name or "").lower():
                target = v
                break
        if target is None:
            return None
        s = self._mod.SpeechSynthesizer()
        s.voice = target
        self._synths[voice_name] = s
        return s

    # -- 合成 ---------------------------------------------------------------
    async def _synth_async(self, text: str, voice_name: str, rate: float, pitch: float):
        synth = self._synth_obj(voice_name)
        if synth is None:
            return None
        opts = synth.options
        try:
            opts.speaking_rate = max(0.0, min(3.0, rate))
            opts.audio_pitch = max(0.5, min(2.0, pitch))
        except Exception:
            pass
        stream = await synth.synthesize_text_to_stream_async(text)
        size = int(stream.size)
        if size <= 0:
            return None
        Buffer, DataReader, InputStreamOptions = self._streams
        buf = Buffer(size)
        await stream.read_async(buf, size, InputStreamOptions.NONE)
        reader = DataReader.from_buffer(buf)
        data = bytearray(size)
        reader.read_bytes(data)
        return bytes(data)

    def synth(self, text: str, lang: str, speed: float, speaker: int = 0):
        import asyncio
        import io

        import soundfile as sf

        if not self.available() or not self.supports(lang):
            return None
        voice_name = self.voice_for(speaker)
        rate = self.BASE_RATE * float(speed)   # 以 SAPI 的正常语速为 1.0x 基准
        pitch = self.pitch_for(speaker)
        try:
            raw = asyncio.run(self._synth_async(text, voice_name, rate, pitch))
        except Exception:
            return None
        if not raw:
            return None
        try:
            data, sr = sf.read(io.BytesIO(raw), dtype="float32", always_2d=False)
        except Exception:
            return None
        if data.ndim > 1:
            data = data.mean(axis=1)
        if data.size < 400:
            return None
        return np.asarray(data, dtype=np.float32), int(sr)


# SAPI 的音高偏移表：靠 SSML prosody 让同一个音色听起来是不同的人。
# 实测 Huihui 在 -30%~+30% 下中位基频 176→240Hz 单调变化，时长不变。
SAPI_PITCH_STEPS = (0, 18, -18, 32, -28, 10)


def _xml_escape(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SapiTTS(BaseTTS):
    """Windows SAPI5，系统自带、零下载，作为兜底引擎。"""
    name = "sapi"

    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.voice_zh = str(cfg.get("sapi_voice_zh", "Microsoft Huihui Desktop"))
        self.voice_en = str(cfg.get("sapi_voice_en", "Microsoft Zira Desktop"))
        self._voice = None
        self._com_ready = False

    def available(self) -> bool:
        try:
            import win32com.client  # noqa: F401

            return True
        except Exception:
            return False

    def _ensure(self):
        if self._voice is not None:
            return self._voice
        import pythoncom
        import win32com.client

        if not self._com_ready:
            try:
                pythoncom.CoInitialize()
            except Exception:
                pass
            self._com_ready = True
        self._voice = win32com.client.Dispatch("SAPI.SpVoice")
        return self._voice

    def _pick_voice(self, voice, lang: str) -> None:
        tokens = voice.GetVoices()
        want = self.voice_zh if lang.startswith("zh") else self.voice_en
        keywords = [want.lower()] + list(SAPI_LANG_KEYWORD.get(lang.split("-")[0], ()))
        chosen = None
        for i in range(tokens.Count):
            tok = tokens.Item(i)
            desc = (tok.GetDescription() or "").lower()
            if any(k and k in desc for k in keywords):
                chosen = tok
                break
        if chosen is None and tokens.Count:
            chosen = tokens.Item(0)
        if chosen is not None:
            try:
                voice.Voice = chosen
            except Exception:
                pass

    def synth(self, text: str, lang: str, speed: float, speaker: int = 0):
        import soundfile as sf

        voice = self._ensure()
        self._pick_voice(voice, lang)

        # SAPI Rate: -10..10，实测是近似指数曲线（不是线性），用查表最准
        voice.Rate = speed_to_sapi_rate(float(speed))

        TTS_DIR.mkdir(parents=True, exist_ok=True)
        wav_path = TTS_DIR / f"_sapi_{os.getpid()}_{int(time.time() * 1000)}.wav"
        stream = None
        try:
            import win32com.client

            stream = win32com.client.Dispatch("SAPI.SpFileStream")
            stream.Open(str(wav_path), 3, False)  # 3 = SSFMCreateForWrite
            old_out = voice.AudioOutputStream
            voice.AudioOutputStream = stream
            # 不同说话人用 SSML prosody 拉开音高，同一个音色也能听出是不同的人
            pitch = SAPI_PITCH_STEPS[speaker % len(SAPI_PITCH_STEPS)]
            if pitch:
                ssml = (
                    '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
                    f'xml:lang="zh-CN"><prosody pitch="{pitch:+d}%">'
                    f"{_xml_escape(text)}</prosody></speak>"
                )
                voice.Speak(ssml, 8)   # 8 = SVSFIsXML
            else:
                voice.Speak(text)
            stream.Close()
            stream = None
            try:
                voice.AudioOutputStream = old_out
            except Exception:
                pass

            data, sr = sf.read(str(wav_path), dtype="float32", always_2d=False)
            if data.ndim > 1:
                data = data.mean(axis=1)
            if data.size < 400:
                return None
            return np.asarray(data, dtype=np.float32), int(sr)
        finally:
            if stream is not None:
                try:
                    stream.Close()
                except Exception:
                    pass
            try:
                wav_path.unlink(missing_ok=True)
            except Exception:
                pass


class TTSManager:
    """引擎选择与调度：auto 模式下按语言挑质量最好的可用引擎。"""

    def __init__(self, cfg: Dict[str, Any], log=None) -> None:
        self.cfg = dict(cfg)
        self.engine_pref = str(cfg.get("engine", "auto")).lower()
        self.speed = float(cfg.get("speed", 1.15))
        self.volume = float(cfg.get("volume", 0.95))
        self.max_chars = int(cfg.get("max_chars", 300))
        self._log = log or (lambda *a, **k: None)
        self.kokoro = KokoroTTS(cfg)
        self.sapi = SapiTTS(cfg)
        self.onecore = OneCoreTTS(cfg)
        self._active_name: Optional[str] = None
        self._warned = False
        self._speed_warned = False

    # -- 选择 ---------------------------------------------------------------
    def _choose(self, lang: str) -> BaseTTS:
        pref = self.engine_pref
        if pref == "onecore":
            return self.onecore
        if pref == "kokoro":
            return self.kokoro
        if pref == "sapi":
            return self.sapi
        # auto：中文优先 OneCore（有男声，多音色），英文优先 Kokoro
        if lang.split("-")[0] == "zh":
            order: List[BaseTTS] = [self.onecore, self.sapi, self.kokoro]
        else:
            order = [self.kokoro, self.onecore, self.sapi]
        for eng in order:
            if eng.available() and eng.supports(lang):
                return eng
        return self.sapi

    def describe(self) -> str:
        parts = []
        parts.append(f"Kokoro={'可用' if self.kokoro.available() else '缺失'}")
        parts.append(f"OneCore={'可用' if self.onecore.available() else '缺失'}")
        parts.append(f"SAPI={'可用' if self.sapi.available() else '缺失'}")
        return " / ".join(parts)

    # -- 合成 ---------------------------------------------------------------
    def synthesize(self, text: str, lang: str, speed: Optional[float] = None,
                   speaker: int = 0) -> Optional[Tuple[np.ndarray, int, str]]:
        text = truncate_for_tts(clean_for_tts(text), self.max_chars)
        if not text:
            return None
        sp = float(self.speed if speed is None else speed)

        primary = self._choose(lang)
        candidates = [primary] + [
            e for e in (self.onecore, self.kokoro, self.sapi)
            if e is not primary and e.supports(lang)
        ]
        last_err = None
        for eng in candidates:
            if not eng.available():
                continue
            try:
                res = eng.synth(text, lang, sp, speaker=speaker)
                if res is None:
                    continue
                audio, sr = res
                if audio.size == 0:
                    continue
                if self._active_name != eng.name:
                    self._log(f"TTS 引擎：{eng.name}")
                    self._active_name = eng.name
                # Kokoro 的时长预测器在 2.3x 左右饱和，再高不会更快（实测 2.5x 与 3.0x 时长相同）
                if eng.name == "kokoro" and sp >= 2.4 and not self._speed_warned:
                    self._speed_warned = True
                    self._log("Kokoro 语速在约 2.3x 饱和，超过后不会更快；要更快可切到 Windows SAPI", "warn")
                peak = float(np.max(np.abs(audio))) or 1.0
                if peak > 0:
                    audio = audio / peak * min(1.0, 0.92) * self.volume
                # 5ms 淡入淡出，避免爆音
                fade = min(int(sr * 0.005), max(1, audio.size // 8))
                if fade > 1:
                    audio[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
                    audio[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
                return audio.astype(np.float32), sr, eng.name
            except Exception as exc:
                last_err = f"{eng.name}: {exc}"
                continue
        if last_err and not self._warned:
            self._log(f"TTS 合成失败，已跳过播报（{last_err}）", "warn")
            self._warned = True
        return None


# ---------------------------------------------------------------------------
# 采集 + VAD 断句
# ---------------------------------------------------------------------------
class SileroGate:
    """流式语音检测（Silero VAD，ONNX 跑 CPU）。

    为什么不用能量阈值：能量 VAD 依赖音量，小声说话会被当成静音。
    实测 4.89s 的语音降到峰值 0.05 时，能量 VAD 只切出 1.47s —— 丢了 70%。
    Silero 是神经网络判断"像不像人声"，与音量无关：
    同一段语音在峰值 0.84 / 0.13 / 0.04 下，语音帧占比都是 89%~90%。

    模型每次调用会重置内部状态，所以这里自带 1 秒上下文窗口，
    只取最后几帧的概率，既稳定又便宜（单次约 1.4ms，每秒约 2% 单核）。
    """

    FRAME = 512          # Silero 固定 32ms 一帧
    CTX = 15360          # 1 秒上下文（30 帧）

    def __init__(self, threshold: float = 0.5, neg_threshold: float = 0.35) -> None:
        self.threshold = float(threshold)
        self.neg_threshold = float(neg_threshold)
        self._model = None
        self._ok = False
        self._ctx = np.zeros(self.CTX, dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)

    def available(self) -> bool:
        return self._ok

    def load(self) -> bool:
        try:
            from faster_whisper.vad import get_vad_model

            self._model = get_vad_model()
            self._ok = True
        except Exception:
            self._model = None
            self._ok = False
        return self._ok

    def reset(self) -> None:
        self._ctx = np.zeros(self.CTX, dtype=np.float32)
        self._pending = np.zeros(0, dtype=np.float32)

    def prob(self, block: np.ndarray, speaking: bool) -> float:
        """返回这一段属于人声的概率（0~1）。失败时返回 1.0 放行，绝不因 VAD 丢音频。"""
        if not self._ok or self._model is None:
            return 1.0
        buf = np.concatenate((self._pending, block.astype(np.float32, copy=False))) if self._pending.size else block.astype(np.float32, copy=False)
        n = (buf.size // self.FRAME) * self.FRAME
        if n <= 0:
            self._pending = buf
            return 1.0 if speaking else 0.0
        chunk = buf[:n]
        self._pending = buf[n:]
        try:
            audio = np.concatenate((self._ctx, chunk))
            out = np.asarray(self._model(audio)).reshape(-1)
        except Exception:
            self._ctx = chunk[-self.CTX:] if chunk.size >= self.CTX else np.concatenate((self._ctx, chunk))[-self.CTX:]
            return 1.0
        if out.size == 0:
            return 1.0 if speaking else 0.0
        k = min(3, out.size)
        val = float(out[-k:].max())
        self._ctx = audio[-self.CTX:]
        return val

    def is_speech(self, block: np.ndarray, speaking: bool) -> bool:
        p = self.prob(block, speaking)
        return p >= (self.neg_threshold if speaking else self.threshold)


class Segmenter:
    """语音断句：Silero VAD 判有无语音 + 双阈值静音切分 + 最佳切点。

    * 语音判定用 Silero（神经网路），不用能量阈值 —— 能量法依赖音量，
      小声说话会被当成静音，实测会丢掉 70% 的语音。
    * 硬静音 —— 一定是换人/换句，直接收句。
    * 软静音 —— 只在句子已超过 soft_cut_min_sec 时才收句，
      这样短句不会因为一个换气就碎成两半。
    * 超过 max_segment_sec —— 不硬切，而是回看最近 1.8 秒里能量最低的位置下刀，
      切出来的尾巴留作下一句的开头，避免把单词劈开导致识别漏字。
    """

    def __init__(self, cfg: Dict[str, Any], block_ms: float) -> None:
        self.block_ms = max(1.0, float(block_ms))
        self.min_segment_sec = float(cfg.get("min_segment_sec", 0.45))
        self.max_segment_sec = float(cfg.get("max_segment_sec", 8.0))
        self.preroll_blocks = max(0, int(float(cfg.get("preroll_ms", 240)) / self.block_ms))
        self.threshold_bias = float(cfg.get("vad_threshold", 0.5))

        self.soft_silence_ms = float(cfg.get("vad_soft_silence_ms", 300))
        self.hard_silence_ms = float(cfg.get("vad_hard_silence_ms", 520))
        self.soft_cut_min_sec = float(cfg.get("soft_cut_min_sec", 3.5))
        self.lookback_blocks = max(2, int(float(cfg.get("best_cut_lookback_sec", 1.8)) * 1000 / self.block_ms))

        self._preroll: List[np.ndarray] = []
        self._seg: List[np.ndarray] = []
        self._seg_len = 0.0
        self._silence_ms = 0.0
        self._speaking = False
        self._noise = 0.0035
        self._lock = threading.Lock()

        # 语音判定：优先 Silero，加载失败退回能量阈值
        self._gate = SileroGate(
            threshold=float(cfg.get("silero_threshold", 0.5)),
            neg_threshold=float(cfg.get("silero_neg_threshold", 0.35)),
        )
        self._vad_ok = self._gate.load() if bool(cfg.get("silero_vad", True)) else False

    @property
    def vad_mode(self) -> str:
        return "silero" if self._vad_ok else "energy"

    def _threshold(self) -> float:
        # bias 0.5 -> 约 2.8 倍噪声底；bias 越大越灵敏
        mult = 3.6 - 1.6 * max(0.0, min(1.0, self.threshold_bias))
        return max(self._noise * mult, 0.0030)

    def reset(self) -> None:
        with self._lock:
            self._preroll.clear()
            self._seg.clear()
            self._seg_len = 0.0
            self._silence_ms = 0.0
            self._speaking = False
        try:
            self._gate.reset()
        except Exception:
            pass

    # -- 实时预览用 ---------------------------------------------------------
    def snapshot(self, max_sec: float = 6.0) -> Optional[np.ndarray]:
        """返回当前正在说话段落的快照（只取末尾 max_sec 秒）。"""
        with self._lock:
            if not self._speaking or not self._seg:
                return None
            blocks = list(self._seg)
        audio = np.concatenate(blocks) if blocks else np.zeros(0, dtype=np.float32)
        if audio.size < int(TARGET_SR * 0.4):
            return None
        cap = int(max_sec * TARGET_SR)
        return audio[-cap:] if audio.size > cap else audio

    def current_duration(self) -> float:
        with self._lock:
            return self._seg_len if self._speaking else 0.0

    # -- 内部 ---------------------------------------------------------------
    def _split_at_best_point(self) -> Tuple[np.ndarray, List[np.ndarray]]:
        """在尾部回看窗口内找能量最低的块下刀，返回 (前半段, 尾部剩余块)。"""
        blocks = self._seg
        if not blocks:
            return np.zeros(0, dtype=np.float32), []
        start = max(1, len(blocks) - self.lookback_blocks)
        best_i, best_e = len(blocks) - 1, None
        for i in range(start, len(blocks)):
            e = float(np.mean(np.square(blocks[i], dtype=np.float64)))
            if best_e is None or e < best_e:
                best_e, best_i = e, i
        head = blocks[: best_i + 1]
        tail = blocks[best_i + 1 :]
        return (np.concatenate(head) if head else np.zeros(0, dtype=np.float32)), tail

    def push(self, block: np.ndarray) -> List[np.ndarray]:
        """喂入一个音频块，返回本次闭合的语音段（可能为空）。"""
        out: List[np.ndarray] = []
        if self._vad_ok:
            # 神经 VAD：只看"像不像人声"，与音量无关
            voiced = self._gate.is_speech(block, self._speaking)
            rms = 0.0
            thr = 0.0
        else:
            rms = float(np.sqrt(np.mean(np.square(block, dtype=np.float64)) + 1e-12))
            thr = self._threshold()
            voiced = rms > thr

        with self._lock:
            if not self._speaking:
                self._preroll.append(block)
                if len(self._preroll) > self.preroll_blocks:
                    self._preroll.pop(0)
                if not self._vad_ok:
                    # 静音期缓慢跟踪噪声底（仅能量模式需要）
                    self._noise = 0.97 * self._noise + 0.03 * rms
                start = voiced if self._vad_ok else (voiced and rms > thr * 1.25)
                if start:
                    self._speaking = True
                    self._seg = list(self._preroll)
                    self._seg_len = len(self._seg) * self.block_ms / 1000.0
                    self._silence_ms = 0.0
                    self._preroll.clear()
                return out

            # ---- 说话中 ----
            self._seg.append(block)
            self._seg_len += self.block_ms / 1000.0
            if voiced:
                self._silence_ms = 0.0
            else:
                self._silence_ms += self.block_ms

            hard = self._silence_ms >= self.hard_silence_ms
            # 软切：句子够长时，220ms 停顿就收；句子还短时，等到约 300ms 再收，
            # 既不让长句一直拖，也能把快速对话里的一问一答分开。
            soft = (
                self._silence_ms >= self.soft_silence_ms
                and self._seg_len >= self.soft_cut_min_sec
            ) or self._silence_ms >= self.soft_silence_ms * 1.4
            too_long = self._seg_len >= self.max_segment_sec

            if hard or soft:
                audio = np.concatenate(self._seg) if self._seg else np.zeros(0, dtype=np.float32)
                self._seg = []
                self._seg_len = 0.0
                self._silence_ms = 0.0
                self._speaking = False
                if audio.size and audio.size / TARGET_SR >= self.min_segment_sec:
                    out.append(audio)
            elif too_long:
                audio, tail = self._split_at_best_point()
                # 尾巴继续当作"说话中"，不丢音频
                self._seg = tail
                self._seg_len = len(tail) * self.block_ms / 1000.0
                self._silence_ms = 0.0
                if audio.size and audio.size / TARGET_SR >= self.min_segment_sec:
                    out.append(audio)
        return out


# ---------------------------------------------------------------------------
# 采集线程
# ---------------------------------------------------------------------------
class AudioCapture:
    def __init__(self, device_index: int, samplerate: int, blocksize: int, log) -> None:
        self.device_index = device_index
        self.requested_sr = int(samplerate)
        self.blocksize = int(blocksize)
        self.sr = self.requested_sr
        self._log = log
        self._stream = None
        self._resampler: Optional[StreamResampler] = None
        self.q: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=400)
        self.overflows = 0
        self.blocks = 0
        self.last_block_at = time.time()

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001
        if status:
            # status 非空通常是 input overflow，记录但不打断
            self.overflows += 1
        try:
            mono = indata[:, 0].copy() if indata.ndim > 1 else indata.copy()
        except Exception:
            return
        self.blocks += 1
        self.last_block_at = time.time()
        try:
            self.q.put_nowait(mono.astype(np.float32, copy=False))
        except queue.Full:
            try:
                self.q.get_nowait()
                self.q.put_nowait(mono.astype(np.float32, copy=False))
            except Exception:
                pass

    def start(self) -> None:
        import sounddevice as sd

        dev = ad.find_device(self.device_index)
        if dev is None:
            raise RuntimeError(f"找不到输入设备 #{self.device_index}")

        # 以 64ms 为一块；若设备不支持 16k，则按原生采样率折算块长，保证时间基一致
        target_block_sec = self.blocksize / float(self.requested_sr)
        attempts = [(self.requested_sr, self.blocksize)]
        native = int(dev.default_samplerate or 48000)
        if native != self.requested_sr:
            attempts.append((native, max(256, int(native * target_block_sec))))

        last_err = None
        for sr, bs in attempts:
            try:
                self._stream = sd.InputStream(
                    device=self.device_index,
                    channels=1,
                    samplerate=sr,
                    blocksize=bs,
                    dtype="float32",
                    callback=self._callback,
                )
                self._stream.start()
                self.sr = sr
                self.blocksize = bs
                if sr != self.requested_sr:
                    self._resampler = StreamResampler(sr, TARGET_SR)
                    self._log(
                        f"输入设备不支持 {self.requested_sr}Hz，已按 {sr}Hz 采集（block {bs}）并在内部重采样"
                    )
                return
            except Exception as exc:
                last_err = exc
                self._stream = None
        raise RuntimeError(f"打开输入设备失败：{last_err}")

    def read(self, timeout: float = 0.2) -> Optional[np.ndarray]:
        try:
            block = self.q.get(timeout=timeout)
        except queue.Empty:
            return None
        if self._resampler is not None:
            out = self._resampler.process(block)
            return out if out.size else None
        return block

    @property
    def block_ms(self) -> float:
        """单个音频块的真实时长（毫秒），供 VAD 计时使用。"""
        return self.blocksize / float(self.sr) * 1000.0

    def is_alive(self) -> bool:
        """流对象存在、处于活动状态、且最近 3 秒内还有数据块进来。"""
        st = self._stream
        if st is None:
            return False
        try:
            if not st.active:
                return False
        except Exception:
            return False
        return (time.time() - self.last_block_at) < 3.0

    def reopen(self) -> None:
        """重开采集流。

        Voicemeeter 重载音频引擎、设备被独占、USB 声卡休眠之后，
        PortAudio 的流会静默失效 —— 回调不再触发，但也不报错。
        必须显式关掉重开才能恢复。
        """
        self.stop()
        time.sleep(0.25)
        self._resampler = None
        self.last_block_at = time.time()
        self.start()

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


# ---------------------------------------------------------------------------
# 播报
# ---------------------------------------------------------------------------
class Player:
    """始终绑定指定输出设备播放，不回落系统默认设备。"""

    def __init__(self, device_index: int, volume: float = 1.0) -> None:
        self.device_index = device_index
        self.volume = float(volume)
        self._dev = ad.find_device(device_index)

    def set_device(self, device_index: int) -> None:
        self.device_index = int(device_index)
        self._dev = ad.find_device(device_index)

    def play(self, audio: np.ndarray, sr: int) -> None:
        import sounddevice as sd

        dev = self._dev or ad.find_device(self.device_index)
        if dev is None:
            raise RuntimeError(f"输出设备 #{self.device_index} 已不可用")

        channels = 2 if dev.max_output_channels >= 2 else 1
        data = audio.astype(np.float32)
        if channels == 2:
            data = np.repeat(data.reshape(-1, 1), 2, axis=1)

        candidates = [int(sr)]
        native = int(dev.default_samplerate or 48000)
        if native != int(sr):
            candidates.append(native)
        if 48000 not in candidates:
            candidates.append(48000)
        if 44100 not in candidates:
            candidates.append(44100)

        last_err = None
        for out_sr in candidates:
            try:
                buf = data if out_sr == int(sr) else np.repeat(
                    resample_audio(audio, int(sr), out_sr).reshape(-1, 1), channels, axis=1
                )
                sd.play(buf, out_sr, device=self.device_index, blocking=True)
                return
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"播报失败：{last_err}")


# ---------------------------------------------------------------------------
# 主流水线
# ---------------------------------------------------------------------------
@dataclass
class PipelineOptions:
    input_device: int
    output_device: int
    input_name: str = ""
    output_name: str = ""
    speak: bool = True
    source_lang: str = "auto"
    target_lang: str = "zh"
    asr_model: str = "large-v3-turbo"
    asr_device: str = "cuda"
    asr_compute: str = "int8_float16"
    ollama_model: str = "qwen2.5:7b"
    tts_speed: float = 1.15
    max_pending: int = 6
    extra: Dict[str, Any] = field(default_factory=dict)


class PipelineWorker:
    """把采集/识别/翻译/播报串起来，全部跑在后台线程，UI 只读事件队列。"""

    def __init__(
        self,
        cfg: Dict[str, Any],
        options: PipelineOptions,
        bus: EventBus,
    ) -> None:
        self.cfg = cfg
        self.opt = options
        self.bus = bus
        self._stop = threading.Event()
        # 暂停只停「送入识别」，模型与线程全部保留：恢复时无需重载（省 5~10 秒）
        self._paused = threading.Event()
        self._threads: List[threading.Thread] = []

        self.capture: Optional[AudioCapture] = None
        self.translator = create_translator(cfg.get("mt", {}))
        # ASR 热词：复用术语表的源文词，识别层就钉住专有名词写法（与翻译层一次维护、两处生效）
        asr_cfg = cfg.get("asr", {})
        self._hotwords = ""
        if bool(asr_cfg.get("hotwords_enabled", True)) and self.translator.glossary is not None:
            self._hotwords = self.translator.glossary.hotwords(
                max_words=int(asr_cfg.get("hotwords_max", 60))
            )
        self.player = Player(options.output_device, volume=float(cfg.get("tts", {}).get("volume", 0.95)))
        self.tts = TTSManager(cfg.get("tts", {}), log=self.log)

        self.asr_q: DropOldestQueue = DropOldestQueue(maxsize=int(cfg.get("queue", {}).get("asr_backlog", 3)))
        # 积压提速开启时靠提速追赶，不靠丢句：至少保留 8 句缓冲，避免瞬时峰值丢内容
        tts_cap = max(1, options.max_pending)
        if bool(cfg.get("tts", {}).get("backlog_speed_enabled", True)):
            tts_cap = max(tts_cap, 8)
        self.tts_q: DropOldestQueue = DropOldestQueue(maxsize=tts_cap)
        # 连续跳过计数：积压到一定程度会逐句丢，逐句丢不如一次性清空（见 _tts_loop）
        self._tts_skip_run = 0

        # 提前音源缓冲（会议纪要「从某句开始录制」用）：
        # 环形保存最近 N 秒 16k 音频（record.prebuffer_sec，0=关闭），
        # 点击录制并选择历史句时回填，音源与字幕共用同一时间轴。
        self._prebuf_sec = max(0.0, float(cfg.get("record", {}).get("prebuffer_sec", 60) or 0))
        self._prebuf: "collections.deque" = collections.deque()  # [(ts, float32 16k)]
        self._prebuf_samples = 0
        self._audio_rec: Optional[Any] = None  # AudioRecorder（录制音源 WAV）

        self._asr_model = None
        self._speaking = threading.Event()
        # 说话人分离
        spk_cfg = cfg.get("speaker", {})
        self._speaker_on = bool(spk_cfg.get("enabled", True))
        self._speaker = SpeakerTracker(
            Path(spk_cfg.get("model_path") or (CACHE_DIR / "speaker" / "campplus_zh_en.onnx")),
            threshold=float(spk_cfg.get("threshold", 0.55)),
            max_speakers=int(spk_cfg.get("max_speakers", 6)),
        )
        self._recover_lock = threading.Lock()
        self._recovering = False
        self._recover_attempts = 0
        self._recover_next_at = 0.0
        self._asr_rebuilds: List[float] = []

        # 实时预览
        self._partial_lock = threading.Lock()
        self._partial_snap: Optional[Tuple[int, np.ndarray]] = None
        self._partial_seq = 0
        self._partial_last_text = ""
        self._partial_tick = 0.0
        # 热词前缀回声治理：短时间反复回声时暂停注入热词一段时间，
        # 避免每个 8s 片段都花一次复检；同时合并日志避免刷屏。
        self._hotwords_mute_until = 0.0
        self._echo_drop_n = 0
        self._echo_drop_sec = 0.0
        self._echo_last_log = 0.0
        self._recent_norm: List[str] = []
        self._repeat_run = 0

        # 同传（增量提交）：LocalAgreement-2，只在连续两次识别一致的前缀上提交
        self._simul_on = bool(self.cfg.get("asr", {}).get("simul_mode", False))
        self._simul_min_chars = max(2, int(self.cfg.get("asr", {}).get("simul_min_chars", 10)))
        self._simul_min_cjk = max(2, int(self.cfg.get("asr", {}).get("simul_min_cjk_chars", 4)))
        self._simul_committed = ""      # 本段已提交的原文片段（仅用于日志）
        self._simul_committed_norm = 0  # 已提交的"实义字符"个数，用于对齐
        self._simul_prev_hyp = ""       # 上一轮 ASR 假设
        self._simul_tgt_prev = ""       # 上一轮的完整译文，用于做前缀差分
        self._simul_last_t = 0.0        # 上次提交时刻（用于估算片段时长）
        self._simul_spk = 0
        self._simul_seg_done = False
        self._last_spk = 0              # 上一段识别出的说话人，同传阶段沿用

        # 翻译上下文：最近几句的「原文 → 译文」，让模型接住指代和语气。
        # 只存已定稿的句子，同传增量阶段只读不写，避免同一句反复污染。
        self._ctx_pairs: List[Tuple[str, str]] = []
        self._ctx_max_chars = int(self.cfg.get("mt", {}).get("context_max_chars", 400))
        self._ctx_max_pairs = int(self.cfg.get("mt", {}).get("context_max_pairs", 4))

    # -- 翻译上下文 ---------------------------------------------------------
    def _ctx_text(self) -> str:
        """把最近的定稿句拼成「原文 → 译文」上文，供 translate(context=...)。"""
        if not self._ctx_pairs:
            return ""
        lines: List[str] = []
        used = 0
        # 从最近一句往回取，超预算就停
        for src, tgt in reversed(self._ctx_pairs):
            line = f"{src} → {tgt}"
            if used + len(line) > self._ctx_max_chars:
                break
            lines.append(line)
            used += len(line)
        return "\n".join(reversed(lines))

    def _ctx_src(self) -> str:
        """最近几句的纯原文，供 StreamRevise 的「前文上下文」段。

        该段官方要求只放原文（不放译文），与 _ctx_text() 的「原文 → 译文」不同。
        """
        if not self._ctx_pairs:
            return ""
        lines: List[str] = []
        used = 0
        for src, _tgt in reversed(self._ctx_pairs):
            if used + len(src) > self._ctx_max_chars:
                break
            lines.append(src)
            used += len(src)
        return "\n".join(reversed(lines))

    def _ctx_push(self, src: str, tgt: str) -> None:
        """定稿一句后记入上下文。空内容不入，避免污染。"""
        src = (src or "").strip()
        tgt = (tgt or "").strip()
        if not src or not tgt:
            return
        self._ctx_pairs.append((src, tgt))
        while len(self._ctx_pairs) > self._ctx_max_pairs:
            self._ctx_pairs.pop(0)

    # -- 日志 ---------------------------------------------------------------
    def log(self, msg: str, level: str = "info") -> None:
        write_log_file(msg, level)
        self.bus.put(ev_log(msg, level))

    def _try_recover_ollama(self) -> None:
        """后台尝试把 Ollama 拉起来。

        以前这里有个 3 次硬上限，一场直播里挂满 3 次之后就再也不恢复了，
        只能重启客户端。现在改成指数退避、永不放弃：5s→10s→20s→40s→60s 封顶。
        """
        now = time.time()
        with self._recover_lock:
            if self._recovering or now < self._recover_next_at:
                return
            self._recovering = True
            self._recover_attempts += 1
            backoff = min(60.0, 5.0 * (2 ** min(self._recover_attempts - 1, 4)))
            self._recover_next_at = now + backoff
            attempt = self._recover_attempts

        def work() -> None:
            try:
                self.log(f"检测到翻译后端异常，第 {attempt} 次自动恢复 …", "warn")
                ok, msg = self.translator.ensure_running(
                    wait=25.0, log=lambda m: self.log(m, "warn")
                )
                self.log(msg, "ok" if ok else "warn")
                if ok:
                    wok, wmsg = self.translator.warmup(warm_stream=self._simul_on)
                    if not wok:
                        # 服务在线但模型加载不出来，多半是显存不足或模型进程崩了。
                        # 先把模型彻底卸载，再重新加载一次。
                        self.log(f"{wmsg}，尝试卸载模型后重载 …", "warn")
                        self.translator.unload()
                        time.sleep(1.5)
                        wok, wmsg = self.translator.warmup(warm_stream=self._simul_on)
                    self.log(wmsg, "ok" if wok else "error")
                    if wok:
                        with self._recover_lock:
                            self._recover_attempts = 0
                            self._recover_next_at = 0.0
                        self.log("翻译后端已恢复", "ok")
            except Exception as exc:
                self.log(f"自动恢复 Ollama 失败：{exc}", "error")
            finally:
                with self._recover_lock:
                    self._recovering = False

        threading.Thread(target=work, name="ollama-recover", daemon=True).start()

    # -- 启动前校验 ---------------------------------------------------------
    def _resolve_devices(self) -> Tuple[Optional[ad.AudioDevice], Optional[ad.AudioDevice]]:
        """按名称优先还原设备，避免设备索引漂移后抓到错误声卡。"""
        audio = self.cfg.get("audio", {})
        in_name = self.opt.input_name or str(audio.get("input_device_name", ""))
        out_name = self.opt.output_name or str(audio.get("output_device_name", ""))

        dev_in = ad.resolve_device(self.opt.input_device, in_name, want_input=True)
        dev_out = ad.resolve_device(self.opt.output_device, out_name, want_input=False)

        if dev_in is not None and dev_in.index != self.opt.input_device:
            self.log(
                f"输入设备索引已漂移：{self.opt.input_device} → #{dev_in.index}"
                f"「{dev_in.name}」，已按名称重新定位",
                "warn",
            )
            self.opt.input_device = dev_in.index
        if dev_out is not None and dev_out.index != self.opt.output_device:
            self.log(
                f"输出设备索引已漂移：{self.opt.output_device} → #{dev_out.index}"
                f"「{dev_out.name}」，已按名称重新定位",
                "warn",
            )
            self.opt.output_device = dev_out.index
            self.player.set_device(dev_out.index)
        return dev_in, dev_out

    def preflight(self) -> List[str]:
        dev_in, dev_out = self._resolve_devices()
        problems: List[str] = []

        if dev_in is None:
            problems.append(f"原声输入设备 #{self.opt.input_device} 不存在")
        elif dev_in.max_input_channels < 1:
            problems.append(f"设备「{dev_in.name}」不是输入设备")
        elif dev_in.is_loopback:
            problems.append(
                f"输入设备「{dev_in.name}」是回环/混音设备，会抓到自身播报形成回声死循环，请改选 Voicemeeter 的虚拟输出线"
            )

        if dev_out is None:
            problems.append(f"译文输出设备 #{self.opt.output_device} 不存在")
        elif dev_out.max_output_channels < 1:
            problems.append(f"设备「{dev_out.name}」不是输出设备")

        if dev_in is not None and dev_out is not None:
            if dev_in.index == dev_out.index:
                problems.append("输入与输出选中了同一设备，必然回声，请分别选择")
            elif dev_in.name == dev_out.name and dev_in.hostapi == dev_out.hostapi:
                problems.append("输入与输出名称相同（同一物理设备），请确认 Voicemeeter 路由后再试")

        return problems

    # -- 模型准备 -----------------------------------------------------------
    def _check_multi_model(self) -> None:
        """检查 Ollama 是否允许多模型共存。

        同传/终稿分工需要 SR(1.8B) 与 7B 同时驻留。若 Ollama 只保留 1 个模型，
        每次 partial/final 切换都要重载 3~5 秒，分工反而更慢。
        本程序自己拉起 Ollama 时会注入该变量，只需检查外部启动的情况。
        """
        tr = self.translator
        if not (tr.stream_enabled and tr.stream_model != tr.model):
            return
        # 非同传模式不会同时驻留两个模型，无需提示多模型共存
        if not self._simul_on:
            return
        proc = getattr(tr, "_start_proc", None)
        if proc is not None and proc.poll() is None:
            return  # 自己拉起的，ensure_running 已注入
        raw = (os.environ.get("OLLAMA_MAX_LOADED_MODELS") or "").strip()
        try:
            n = int(raw)
        except ValueError:
            n = 0
        if n < 2:
            self.log(
                "提示：Ollama 可能只保留 1 个模型。同传/终稿分工需要 2 个同时驻留，"
                "否则每次切换要重载 3~5 秒。"
                "可设系统环境变量 OLLAMA_MAX_LOADED_MODELS=2 后重启 Ollama。",
                "warn",
            )

    def _ensure_asr_model(self) -> str:
        preset = self.opt.asr_model
        repo, dirname = ASR_PRESETS.get(preset, ASR_PRESETS["large-v3-turbo"])
        target = WHISPER_DIR / dirname
        target.mkdir(parents=True, exist_ok=True)
        if not (target / "model.bin").exists():
            self.log(f"本地缺少 ASR 模型「{preset}」，开始从镜像下载（{repo}）…", "warn")
            from huggingface_hub import snapshot_download

            snapshot_download(
                repo_id=repo,
                local_dir=str(target),
                allow_patterns=["*.json", "*.bin", "*.txt"],
            )
            self.log(f"ASR 模型下载完成：{target}")
        return str(target)

    def _load_asr(self):
        from faster_whisper import WhisperModel

        path = self._ensure_asr_model()
        asr_cfg = self.cfg.get("asr", {})
        device = self.opt.asr_device
        compute = self.opt.asr_compute
        try:
            self.log(f"加载 ASR 模型：{self.opt.asr_model}（{device}/{compute}）…")
            model = WhisperModel(path, device=device, compute_type=compute, download_root=str(WHISPER_DIR))
            self.log("ASR 模型加载完成（GPU）")
        except Exception as exc:
            self.log(f"GPU 加载失败（{exc}），回退到 CPU int8", "warn")
            cpu_compute = asr_cfg.get("cpu_compute_type", "int8")
            model = WhisperModel(path, device="cpu", compute_type=cpu_compute, download_root=str(WHISPER_DIR))
            self.log("ASR 模型加载完成（CPU）")

        # 预热：让 CUDA kernel / cuDNN 算法完成 autotune，避免第一句真实语音被拖慢
        try:
            t0 = time.time()
            silence = np.zeros(int(TARGET_SR * 0.6), dtype=np.float32)
            list(model.transcribe(silence, beam_size=1, vad_filter=False)[0])
            self.log(f"ASR 预热完成（{time.time() - t0:.2f}s）")
        except Exception as exc:
            self.log(f"ASR 预热跳过：{exc}", "warn")
        return model

    # -- 生命周期 -----------------------------------------------------------
    def start(self) -> None:
        problems = self.preflight()
        if problems:
            for p in problems:
                self.log(p, "error")
            raise RuntimeError("；".join(problems))

        self.bus.put(ev_status("模型加载中"))
        # 启动时清一次过期日志：按大小轮转只管单文件太大，不管旧文件越积越多
        removed = cleanup_old_logs(int(self.cfg.get("log_keep_days", 7)))
        if removed:
            self.log(f"已清理 {removed} 个过期日志文件")
        self.log(
            f"输入：{ad.find_device(self.opt.input_device).label if ad.find_device(self.opt.input_device) else self.opt.input_device}"
        )
        self.log(
            f"输出：{ad.find_device(self.opt.output_device).label if ad.find_device(self.opt.output_device) else self.opt.output_device}"
        )
        self.log(f"TTS 状态：{self.tts.describe()}")

        tr_name = getattr(self.translator, "name", "")
        ok, msg = self.translator.ping()
        if not ok:
            hint = "Ollama 未运行，正在尝试自动启动 …" if tr_name == "ollama" else "翻译后端未就绪，正在尝试启动 …"
            self.log(hint, "warn")
            ok, msg = self.translator.ensure_running(wait=30.0, log=lambda m: self.log(m, "warn"))
        self.log(msg, "info" if ok else "error")
        if not ok:
            self.log(
                "翻译暂不可用：字幕仍会显示原文，语音播报会跳过。启动翻译后端后点 ⟳ 即可恢复。",
                "error",
            )
        if ok:
            models = self.translator.list_models()
            if tr_name == "ollama" and models and self.opt.ollama_model not in models:
                self.log(
                    f"Ollama 中没有模型「{self.opt.ollama_model}」，可用：{', '.join(models[:6])}",
                    "warn",
                )
            self._check_multi_model()
            self.bus.put(ev_status("模型加载中"))
            wok, wmsg = self.translator.warmup(warm_stream=self._simul_on)
            self.log(wmsg, "info" if wok else "warn")

        self._asr_model = self._load_asr()

        if self._speaker_on:
            self._speaker.reset()
            if self._speaker.load():
                self.log("说话人分离已启用（CAM++ 音色嵌入，CPU）")
            else:
                self.log("说话人模型加载失败，本次不区分说话人", "warn")

        self.capture = AudioCapture(
            self.opt.input_device,
            int(self.cfg.get("audio", {}).get("capture_samplerate", 16000)),
            int(self.cfg.get("audio", {}).get("blocksize", 1024)),
            log=self.log,
        )
        self.capture.start()
        self.log(f"采集已启动：{self.capture.sr}Hz / block {self.capture.blocksize}")
        self.bus.put(ev_status("监听中"))

        self._threads = [
            threading.Thread(target=self._asr_mt_loop, name="asr-mt", daemon=True),
            threading.Thread(target=self._tts_loop, name="tts", daemon=True),
        ]
        for t in self._threads:
            t.start()

        # 采集循环放主线程（stop 后立即退出）
        self._capture_loop()

    def stop(self) -> None:
        self._stop.set()

    def pause(self) -> None:
        """暂停识别与播报，但保留模型驻留 —— 恢复时无需重载。"""
        if self._paused.is_set():
            return
        self._paused.set()
        # 丢掉暂停瞬间的积压，避免恢复后突然播报一堆旧内容
        try:
            self.tts_q.clear()
            self.asr_q.clear()
        except Exception:
            pass
        self.log("已暂停（模型保持驻留，恢复无需重载）")
        self.bus.put(ev_status("已暂停"))

    def resume(self) -> None:
        if not self._paused.is_set():
            return
        self._paused.clear()
        self.log("已恢复监听")
        self.bus.put(ev_status("监听中"))

    # -- 录制音源（WAV）+ 提前缓冲 ------------------------------------------
    def _prebuf_push(self, chunk: np.ndarray, ts: float) -> None:
        self._prebuf.append((ts, chunk))
        self._prebuf_samples += int(chunk.size)
        max_samples = int(self._prebuf_sec * TARGET_SR)
        while self._prebuf_samples > max_samples and self._prebuf:
            _t, old = self._prebuf.popleft()
            self._prebuf_samples -= int(old.size)

    def prebuffer_range(self) -> Tuple[float, float]:
        """提前缓冲当前覆盖的时间范围 [最早, 最晚]；无缓冲返回 (0, 0)。"""
        if not self._prebuf:
            return 0.0, 0.0
        return self._prebuf[0][0], self._prebuf[-1][0]

    def start_audio_capture(self, path: Path, t0: float, from_ts: float = 0.0) -> str:
        """开始连续录制音源 WAV；from_ts 早于当前时用提前缓冲回填。

        AudioRecorder 的零点 t0 与 SessionRecorder 一致，
        回填块按各自墙上时钟写入 → 音源与字幕时间戳严格对齐。
        """
        from recorder import AudioRecorder

        rec_a = AudioRecorder(Path(path), float(t0))
        self._audio_rec = rec_a
        if from_ts and from_ts < time.time() - 0.5:
            for ts, chunk in list(self._prebuf):
                if ts >= from_ts:
                    rec_a.feed(chunk, ts)
        return str(rec_a.path)

    def stop_audio_capture(self) -> Optional[str]:
        rec_a = self._audio_rec
        self._audio_rec = None
        if rec_a is None:
            return None
        try:
            p = rec_a.stop()
            return str(p) if p else None
        except Exception:
            return None

    def _capture_loop(self) -> None:
        asr_cfg = self.cfg.get("asr", {})
        block_ms = self.capture.block_ms
        seg = Segmenter(asr_cfg, block_ms)

        simul_on = bool(asr_cfg.get("simul_mode", False))
        # 同传靠"边说边提交"，必须有预览快照，间隔也要更密
        partial_on = bool(asr_cfg.get("partial_enabled", True)) or simul_on
        if simul_on:
            partial_interval = float(asr_cfg.get("simul_interval_ms", 700)) / 1000.0
            partial_min = float(asr_cfg.get("simul_min_sec", 0.8))
        else:
            partial_interval = float(asr_cfg.get("partial_interval_ms", 1100)) / 1000.0
            partial_min = float(asr_cfg.get("partial_min_sec", 1.2))
        partial_window = float(asr_cfg.get("partial_window_sec", 6.0))

        self.log(
            f"VAD {seg.vad_mode} · {block_ms:.0f}ms/块"
            f" · 软切 {asr_cfg.get('vad_soft_silence_ms', 300)}ms"
            f" · 硬切 {asr_cfg.get('vad_hard_silence_ms', 520)}ms"
            f" · 最长 {asr_cfg.get('max_segment_sec', 8.0)}s"
            f" · 实时预览 {'开' if partial_on else '关'}"
            f" · 同传 {'开（%.1fs 提交一次）' % partial_interval if simul_on else '关'}"
        )
        if seg.vad_mode != "silero":
            self.log("Silero VAD 不可用，已退回能量阈值（小声说话可能漏识别）", "warn")
        if self._hotwords:
            n_words = len(self._hotwords.split(", "))
            self.log(f"ASR 热词已启用：{n_words} 个词（来自术语表，识别层钉住专有名词）")
        else:
            self.log("ASR 热词未启用（术语表无有效词条或已关闭）")

        # 看门狗：PortAudio 回调即使全是静音也会持续来块，
        # 所以「连续 N 秒没有块」就等于流死了（设备被抢占 / Voicemeeter 重载 / 声卡休眠）
        stall_sec = float(self.cfg.get("audio", {}).get("stall_timeout_sec", 6.0))
        beat_sec = 15.0
        last_ok = time.time()
        last_beat = time.time()
        rms_sum = 0.0
        rms_n = 0
        next_reopen = 0.0
        backoff = 2.0
        reopen_count = 0

        was_paused = False
        while not self._stop.is_set():
            block = self.capture.read(timeout=0.2)
            now = time.time()

            # 暂停：丢掉音频并清空断句缓冲，避免恢复后把暂停期间的内容拼进来。
            # 仍更新 last_ok，否则看门狗会把「暂停没数据」误判成音频流死掉并重开设备。
            if self._paused.is_set():
                last_ok = now
                if not was_paused:
                    seg.reset()
                    was_paused = True
                continue
            if was_paused:
                was_paused = False
                seg.reset()

            if block is not None:
                last_ok = now
                # 提前音源缓冲 + 录制音源：16k 连续时间轴，与字幕时钟对齐
                if self._prebuf_sec > 0:
                    try:
                        self._prebuf_push(block, now)
                    except Exception:
                        pass
                rec_a = self._audio_rec
                if rec_a is not None:
                    try:
                        rec_a.feed(block, now)
                    except Exception as exc:
                        self.log(f"音源录制写入失败，已停止录音：{exc}", "warn")
                        try:
                            rec_a.stop()
                        except Exception:
                            pass
                        self._audio_rec = None
                rms_sum += float(np.sqrt(np.mean(np.square(block, dtype=np.float64)) + 1e-12))
                rms_n += 1
                for audio in seg.push(block):
                    if self._stop.is_set():
                        break
                    dropped = self.asr_q.put_drop({"audio": audio, "t_end": time.time()})
                    if dropped:
                        self.log("识别队列积压，已丢弃最旧的一段音频", "warn")

                # 实时预览：按间隔把"当前正在说的这一段"快照给识别线程
                if partial_on and now - self._partial_tick >= partial_interval:
                    self._partial_tick = now
                    if seg.current_duration() >= partial_min:
                        snap = seg.snapshot(partial_window)
                        if snap is not None:
                            self._publish_partial_snapshot(snap)

            # 心跳只落盘不进界面，避免刷屏；用来区分「没人说话」和「流死了」
            if now - last_beat >= beat_sec:
                avg = rms_sum / rms_n if rms_n else 0.0
                write_log_file(
                    f"音频心跳 blocks={self.capture.blocks} rms={avg:.4f} "
                    f"alive={self.capture.is_alive()} overflows={self.capture.overflows} "
                    f"重开={reopen_count}",
                    "DEBUG",
                )
                last_beat = now
                rms_sum = 0.0
                rms_n = 0

            # 看门狗：流死了就重开
            if now - last_ok > stall_sec and now >= next_reopen:
                reopen_count += 1
                self.log(
                    f"音频流已 {now - last_ok:.0f}s 收不到数据，疑似设备被抢占或驱动重载，正在重开 …",
                    "warn",
                )
                try:
                    self.capture.reopen()
                    seg.reset()
                    last_ok = time.time()
                    backoff = 2.0
                    self.log(
                        f"音频流已重开（{self.capture.sr}Hz / block {self.capture.blocksize}）", "ok"
                    )
                except Exception as exc:
                    next_reopen = now + backoff
                    self.log(f"重开音频流失败：{exc}（{backoff:.0f}s 后重试）", "error")
                    backoff = min(60.0, backoff * 2)
        self._shutdown()

    def _shutdown(self) -> None:
        if self.capture is not None:
            self.capture.stop()
        self.asr_q.clear()
        self.tts_q.clear()
        for t in self._threads:
            t.join(timeout=2.0)
        # 停止后卸载翻译模型，把 4~5G 显存还给系统
        if self.cfg.get("mt", {}).get("unload_on_stop", True):
            try:
                if self.translator.unload():
                    self.log("已卸载翻译模型，显存已释放")
                else:
                    self.log("卸载翻译模型失败（不影响本次停止）", "warn")
            except Exception as exc:
                self.log(f"卸载翻译模型异常：{exc}", "warn")
        self.bus.put(ev_status("空闲"))
        self.log("流水线已停止")

    # -- ASR + MT -----------------------------------------------------------
    def _asr_mt_loop(self) -> None:
        asr_cfg = self.cfg.get("asr", {})
        while not self._stop.is_set():
            # 终稿优先：队列里有整段就先处理整段
            item = None
            try:
                item = self.asr_q.get_nowait()
            except queue.Empty:
                item = None

            if item is None:
                # 没有整段时才做一次实时预览，避免拖慢终稿
                if self._do_partial(asr_cfg):
                    continue
                try:
                    item = self.asr_q.get(timeout=0.12)
                except queue.Empty:
                    continue

            if self._stop.is_set():
                break
            try:
                self._handle_segment(item, asr_cfg)
            except Exception as exc:
                self.log(f"处理语音段出错：{exc}", "error")
                self.bus.put(ev_status("错误"))

    # -- 识别（终稿 / 预览共用）--------------------------------------------
    @staticmethod
    def _is_cuda_oom(exc: BaseException) -> bool:
        low = str(exc).lower()
        return any(
            t in low
            for t in ("out of memory", "cuda", "cublas", "cudnn", "allocate failed", "no available memory")
        )

    def _rebuild_asr(self) -> None:
        """ASR 显存不足后重建模型实例。

        CUDA 上下文一旦 OOM 基本就废了，后面每次推理都会失败，
        所以必须丢掉旧实例重新加载，而不是继续用。
        两分钟内重建 3 次仍不行就降级到 CPU。
        """
        now = time.time()
        self._asr_rebuilds = [t for t in self._asr_rebuilds if now - t < 120]
        self._asr_rebuilds.append(now)
        if len(self._asr_rebuilds) >= 3 and self.opt.asr_device != "cpu":
            self.log("ASR 连续显存不足，本次改用 CPU 推理（识别会变慢）", "warn")
            self.opt.asr_device = "cpu"
        # 先显式断开引用并强制回收：CTranslate2 的 CUDA 显存靠对象析构释放，
        # 某些情况下引用计数滞后，直接重载会让新实例也分不到显存（连续 OOM 三次就降级 CPU）。
        old = self._asr_model
        self._asr_model = None
        del old
        import gc

        gc.collect()
        self._asr_model = self._load_asr()

    def _note_hotword_echo_drop(self, dur: float) -> None:
        """记录一段被过滤的热词回声；短时间连续出现时限时停用热词注入。"""
        now = time.time()
        self._echo_drop_n += 1
        self._echo_drop_sec += max(0.0, dur)
        if self._echo_drop_n >= 3 and now >= self._hotwords_mute_until:
            self._hotwords_mute_until = now + 60.0
            self.log("热词前缀连续回声，暂停热词注入 60s（识别改用自由解码）", "info")
        if self._echo_last_log <= 0.0:
            self._echo_last_log = now
            self.log(
                f"已跳过无语音片段（热词前缀回声 {dur:.1f}s；同类提示将合并显示）", "info"
            )
        elif now - self._echo_last_log >= 30.0:
            self.log(
                f"近 {now - self._echo_last_log:.0f}s 过滤热词回声 {self._echo_drop_n} 段"
                f"（共 {self._echo_drop_sec:.0f}s）",
                "info",
            )
            self._echo_last_log = now
            self._echo_drop_n = 0
            self._echo_drop_sec = 0.0

    def _transcribe(self, audio: np.ndarray, asr_cfg: Dict[str, Any],
                    partial: bool = False, retry: bool = False,
                    no_hotwords: bool = False):
        """识别一段音频，返回 (文本, 语言, 置信度统计)。

        retry=True 时换一套参数：不剪静音、加宽搜索、放宽 no_speech 门槛，
        用于把「被 VAD 误剪掉的真语音」捞回来。
        no_hotwords=True：不注入热词前缀，用于复核「热词回声」片段里是否真有语音。
        """
        src_lang = None if self.opt.source_lang == "auto" else self.opt.source_lang
        kwargs: Dict[str, Any] = dict(
            language=src_lang,
            beam_size=1 if partial else int(asr_cfg.get("beam_size", 1)),
            vad_filter=False if (partial or retry) else bool(asr_cfg.get("vad_filter", True)),
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        # 热词作为 sot_prev 前缀注入，贪心解码也生效。
        # 只在音频够长时加：实测 0.6~1.0s 的碎片上，模型会直接复读热词前缀
        # （日志里反复出现 "Jensen Huang, RTX" 就是这么来的）。
        if (
            not no_hotwords
            and self._hotwords
            and time.time() >= self._hotwords_mute_until
            and audio.size >= int(TARGET_SR * float(asr_cfg.get("hotwords_min_sec", 1.2)))
        ):
            kwargs["hotwords"] = self._hotwords
        if retry:
            kwargs["beam_size"] = max(3, int(asr_cfg.get("beam_size", 1)))
            kwargs["no_speech_threshold"] = 0.95
            kwargs["log_prob_threshold"] = -2.5
            kwargs["temperature"] = 0.0
        else:
            kwargs["no_speech_threshold"] = float(asr_cfg.get("no_speech_threshold", 0.6))
            if not partial:
                kwargs["vad_parameters"] = dict(
                    min_silence_duration_ms=int(asr_cfg.get("vad_min_silence_ms", 300)),
                    threshold=float(asr_cfg.get("vad_threshold", 0.5)),
                )
        segments, info = self._asr_model.transcribe(audio, **kwargs)
        segs = list(segments)
        text = " ".join(s.text.strip() for s in segs if s.text and s.text.strip()).strip()
        lang = getattr(info, "language", None) or (src_lang or "auto")
        stats = {
            "no_speech": max((float(getattr(s, "no_speech_prob", 0.0) or 0.0) for s in segs), default=0.0),
            "avg_logprob": min((float(getattr(s, "avg_logprob", 0.0) or 0.0) for s in segs), default=0.0),
            "compression": max((float(getattr(s, "compression_ratio", 1.0) or 1.0) for s in segs), default=1.0),
            "n": len(segs),
        }
        return text, lang, stats

    # -- 实时预览 -----------------------------------------------------------
    def _publish_partial_snapshot(self, audio: np.ndarray) -> None:
        with self._partial_lock:
            self._partial_seq += 1
            self._partial_snap = (self._partial_seq, audio)

    def _do_partial(self, asr_cfg: Dict[str, Any]) -> bool:
        """有预览快照就识别一次，返回 True 表示这一轮做了事。"""
        with self._partial_lock:
            snap = self._partial_snap
            self._partial_snap = None
        if snap is None:
            return False
        t_snap, audio = snap
        if audio is None or audio.size < int(TARGET_SR * 0.6):
            return True
        try:
            text, lang, _pstats = self._transcribe(audio, asr_cfg, partial=True)
        except Exception:
            return True
        text = (text or "").strip()
        if len(text) < 3:
            return True
        # 预览也挡一下已知幻听短语，别让它在界面上闪一下
        if is_hallucination_phrase(text):
            return True
        # 预览同样挡热词复读，否则同传会把它当成稳定前缀提交
        if is_hotword_echo(text, self._hotwords, len(audio) / TARGET_SR):
            return True

        # 同传模式：不再只显示原文，而是把稳定前缀翻出来并播报
        if self._simul_on:
            return self._simul_commit(text, lang, t_snap)

        if text == self._partial_last_text:
            return True
        self._partial_last_text = text
        self.bus.put(
            ev_subtitle(
                {
                    "src": text,
                    "tgt": "",
                    "lang": lang,
                    "partial": True,
                    "asr_ms": 0.0,
                    "mt_ms": 0.0,
                    "tts_ms": 0.0,
                    "total_ms": 0.0,
                }
            )
        )
        return True

    def _simul_commit(self, hyp: str, lang: str, t_snap: float) -> bool:
        """同传核心：LocalAgreement-2 + 整句重译 + 译文前缀差分。

        为什么要「整句重译」而不是只翻新增的片段：
        专用翻译模型（混元）拿到半截短语会翻出错误意思（`new graphics` →
        "新的图形界面"、`card` → "卡片"），而且它不理解「完整句 + 只翻片段」
        这种指令，会把 prompt 标签一起译出来。实测「翻整句 + 译文做前缀差分」
        效果最好：每次拿到的都是完整语义的译文，只把比上次多出来的部分播报。

        稳定性：同一句反复重译时，中文前缀基本一致（实测 8→12→16 字递增）。
        若某次措辞大变（公共前缀不足上次一半），本次就不播报，只记录。
        """
        prev = self._simul_prev_hyp
        self._simul_prev_hyp = hyp

        key, idx = _align_key(hyp)
        prev_key, _ = _align_key(prev)
        if prev_key and key.startswith(prev_key):
            # 本轮假设完整包含上一轮 → 上一轮的内容已确定，整段都可以提交。
            # 比严格的 LocalAgreement-2 快一个识别周期，尾部靠词边界回退兜底。
            n = len(key)
        else:
            n = common_prefix_len(key, prev_key)
        if n > len(idx):
            n = len(idx)
        if n <= self._simul_committed_norm:
            return True

        end_char = idx[n - 1] + 1
        # 回退到词边界：拉丁语不能把单词从中间切开
        while (
            end_char > 1
            and not _is_cjk(hyp[end_char - 1])
            and hyp[end_char - 1] not in _WORD_END
        ):
            end_char -= 1
        stable = hyp[:end_char].strip()
        stable_norm = sum(1 for c in stable if _is_align_char(c))
        if stable_norm <= self._simul_committed_norm:
            return True

        # 首次要攒够一句话的开头，之后每有一点新内容就可以重译
        need = self._simul_min_chars if not self._simul_committed_norm else 3
        if stable_norm < need:
            return True

        t0 = time.time()
        prev_tgt = self._simul_tgt_prev
        try:
            if self.translator.stream_enabled:
                # 同传增量走 StreamRevise：~100ms、原生保留正确前缀、不猜后文。
                # 它返回的是完整译文，下面仍做差分（前缀保留率约 0.93，留兜底）。
                full_tgt = self.translator.translate_stream(
                    stable,
                    self.opt.target_lang,
                    prev_tgt=prev_tgt,
                    context=self._ctx_src(),
                    final=False,
                )
            else:
                full_tgt = self.translator.translate(
                    stable,
                    self.opt.source_lang,
                    self.opt.target_lang,
                    context=self._ctx_text(),
                )
        except Exception as exc:
            self.log(f"同传翻译失败：{str(exc)[:80]}", "warn")
            return True
        full_tgt = clean_translation(full_tgt)
        if not full_tgt:
            return True
        mt_ms = (time.time() - t0) * 1000.0

        # 译文前缀差分：只把新增部分拿去播报
        delta_tgt = full_tgt
        if prev_tgt:
            m = common_prefix_len(full_tgt, prev_tgt)
            if m < len(prev_tgt) * 0.5:
                self.log("同传译文措辞波动较大，本次跳过播报", "warn")
                delta_tgt = ""
            else:
                delta_tgt = full_tgt[m:].strip()
        # 未说完时模型爱加省略号，TTS 读到会莫名停顿，去掉结尾的
        delta_tgt = delta_tgt.rstrip("…").rstrip(".").strip()
        # 解释/纠错括注只进字幕，不进播报
        speak_tgt = speak_text_of(
            delta_tgt, bool(self.cfg.get("tts", {}).get("strip_annotations", True))
        )
        self._simul_tgt_prev = full_tgt
        self._simul_committed = stable
        self._simul_committed_norm = stable_norm

        now = time.time()
        dur = max(0.4, now - (self._simul_last_t or t_snap))
        self._simul_last_t = now

        if not delta_tgt:
            return True

        self.bus.put(
            ev_subtitle(
                {
                    "src": stable,
                    "tgt": delta_tgt,
                    "lang": lang,
                    "simul": True,
                    "asr_ms": 0.0,
                    "mt_ms": mt_ms,
                    "tts_ms": 0.0,
                    "total_ms": 0.0,
                    "seg_index": 1,
                    "seg_total": 1,
                    "speaker": self._last_spk + 1,
                }
            )
        )
        self.log(
            f"同传 {stable_norm} 字 · 翻译 {mt_ms:.0f}ms"
            f" | 新增译文：{delta_tgt[:30]}"
        )

        if self.opt.speak and speak_tgt:
            self.tts_q.put_drop(
                {
                    "text": speak_tgt,
                    "lang": self.opt.target_lang,
                    "t_end": now,
                    "speaker": self._last_spk,
                    "src_dur": dur,
                    "est_speak": estimate_speak_sec(speak_tgt, self.opt.target_lang),
                }
            )
        return True

    def _handle_segment(self, item: Dict[str, Any], asr_cfg: Dict[str, Any]) -> None:
        audio: np.ndarray = item["audio"]
        t_end: float = item["t_end"]

        # ---- ASR ----
        t0 = time.time()
        try:
            text, detected, stats = self._transcribe(audio, asr_cfg, partial=False)
        except Exception as exc:
            if self._is_cuda_oom(exc):
                self.log(f"ASR 显存不足（{str(exc)[:70]}），重建模型实例后重试", "warn")
                self._rebuild_asr()
                text, detected, stats = self._transcribe(audio, asr_cfg, partial=False)
            else:
                raise
        asr_ms = (time.time() - t0) * 1000.0

        # 终稿出来了，清掉预览态
        with self._partial_lock:
            self._partial_snap = None
        self._partial_last_text = ""
        self.bus.put({"type": "partial_clear"})

        if not text:
            if bool(asr_cfg.get("hallucination_guard", True)):
                self.log(
                    f"本段未识别出内容（{len(audio) / TARGET_SR:.1f}s，"
                    f"no_speech={float(stats.get('no_speech', 0.0)):.2f}）",
                    "warn",
                )
            return

        # ---- 热词复读：结果只是把注入的前缀念出来 ----
        # 很可能这段其实没人说话（音乐/噪音），Whisper 顺着 sot_prev 前缀吐词。
        # 先去掉热词复核一次：真有语音就能救回来；仍为空/幻听才跳过并合并日志。
        if is_hotword_echo(text, self._hotwords, len(audio) / TARGET_SR):
            try:
                t2, l2, s2 = self._transcribe(audio, asr_cfg, no_hotwords=True)
                t2 = (t2 or "").strip()
                ok2 = False
                if t2 and not is_hotword_echo(t2, "", len(audio) / TARGET_SR):
                    if bool(asr_cfg.get("hallucination_guard", True)):
                        ok2, _r2 = judge_transcript(t2, s2, asr_cfg)
                    else:
                        ok2 = True
                if ok2:
                    text, detected, stats = t2, l2, s2
                else:
                    self._note_hotword_echo_drop(len(audio) / TARGET_SR)
                    return
            except Exception as exc:
                self.log(f"热词回声复检失败：{str(exc)[:60]}", "warn")
                self._note_hotword_echo_drop(len(audio) / TARGET_SR)
                return

        # ---- 非语音 / 幻听过滤：先判定，可疑就换参数重试，救不回来才丢 ----
        if bool(asr_cfg.get("hallucination_guard", True)):
            ok, reason = judge_transcript(text, stats, asr_cfg)
            if not ok and bool(asr_cfg.get("hallucination_retry", True)) and is_suspect(text, stats):
                self.log(f"识别结果可疑（{reason}），换参数重试一次 …", "warn")
                try:
                    t2, l2, s2 = self._transcribe(audio, asr_cfg, retry=True)
                except Exception as exc:
                    t2, l2, s2 = "", detected, stats
                    self.log(f"重试识别出错：{exc}", "warn")
                ok2, reason2 = judge_transcript(t2, s2, asr_cfg)
                if ok2:
                    self.log(f"重试后恢复识别：{t2[:32]}", "ok")
                    text, detected, stats, ok, reason = t2, l2, s2, True, ""
                else:
                    reason = f"{reason}；重试仍不达标（{reason2}）"
            if not ok:
                self.log(
                    f"已丢弃 {len(audio) / TARGET_SR:.1f}s 疑似非语音片段"
                    f"（{reason}）：{text[:30]}",
                    "warn",
                )
                return

        # ---- 识别卡带抑制：连续 3 次一模一样的长句，基本是模型陷入循环 ----
        norm = _norm_text(text)
        if norm and self._recent_norm and norm == self._recent_norm[-1]:
            self._repeat_run += 1
        else:
            self._repeat_run = 1
        self._recent_norm = (self._recent_norm + [norm])[-5:]
        if self._repeat_run >= 3 and len(norm) >= 8:
            self.log(
                f"连续第 {self._repeat_run} 次相同内容，判定为识别卡带，已丢弃：{text[:28]}",
                "warn",
            )
            return

        # 语种串台防护：锁定了源语言却识别出别的文字，多半是幻觉，直接丢
        if not script_matches(text, self.opt.source_lang):
            self.log(
                f"识别结果与源语言不符，已丢弃（{self.opt.source_lang}）：{text[:36]}", "warn"
            )
            return

        # ---- 说话人识别：一段语音一个身份，同段内的句子共用 ----
        spk = 0
        spk_sim = 0.0
        if self._speaker.available:
            spk, spk_sim = self._speaker.identify(audio)
        self._last_spk = spk

        # ---- 同传收尾：整句重译，只播报比已播内容多出来的部分 ----
        simul_ratio = 1.0
        if self._simul_on:
            committed_norm = self._simul_committed_norm
            prev_tgt = self._simul_tgt_prev
            self._simul_committed = ""
            self._simul_committed_norm = 0
            self._simul_prev_hyp = ""
            self._simul_tgt_prev = ""
            if committed_norm:
                # 注意不能把「已播前缀」从原文里剥掉再单独翻：
                # "the stream." 脱离上下文会被译成「这条小溪」。
                # 整句重译再对译文做前缀差分，才是安全的做法。
                t1 = time.time()
                try:
                    full_tgt = self.translator.translate(
                        text,
                        self.opt.source_lang,
                        self.opt.target_lang,
                        context=self._ctx_text(),
                    )
                except Exception as exc:
                    self.log(f"同传收尾翻译失败：{str(exc)[:80]}", "error")
                    return
                mt_ms = (time.time() - t1) * 1000.0
                full_tgt = clean_translation(full_tgt)
                m = common_prefix_len(full_tgt, prev_tgt) if prev_tgt else 0
                delta_tgt = full_tgt[m:].strip().rstrip("…").rstrip(".").strip()
                # 解释/纠错括注只进字幕，不进播报
                speak_tgt = speak_text_of(
                    delta_tgt, bool(self.cfg.get("tts", {}).get("strip_annotations", True))
                )
                # 整段定稿，记入上下文供后续句子接续
                self._ctx_push(text, full_tgt)
                if not delta_tgt:
                    self.log(f"同传已覆盖整段（{committed_norm} 个实义字符），无新增内容")
                    return

                _, ia = _align_key(text)
                rest_src = text[ia[committed_norm]:].strip() if committed_norm < len(ia) else text
                ratio = min(1.0, len(rest_src) / max(1, len(text)))
                self.bus.put(
                    ev_subtitle(
                        {
                            "src": rest_src,
                            "tgt": delta_tgt,
                            "lang": detected,
                            "simul": True,
                            "asr_ms": 0.0,
                            "mt_ms": mt_ms,
                            "tts_ms": 0.0,
                            "total_ms": (time.time() - t_end) * 1000.0,
                            "seg_index": 1,
                            "seg_total": 1,
                            "speaker": spk + 1,
                            "speaker_sim": spk_sim,
                        }
                    )
                )
                self.log(
                    f"同传收尾 · 翻译 {mt_ms:.0f}ms"
                    f" | 补播：{delta_tgt[:30]}"
                )
                if self.opt.speak and speak_tgt:
                    self.tts_q.put_drop(
                        {
                            "text": speak_tgt,
                            "lang": self.opt.target_lang,
                            "t_end": t_end,
                            "speaker": spk,
                            "src_dur": max(0.4, len(audio) / TARGET_SR * ratio),
                            "est_speak": estimate_speak_sec(speak_tgt, self.opt.target_lang),
                        }
                    )
                return

        # ---- 切句：每句独立翻译 + 独立播报 ----
        max_len = int(self.cfg.get("mt", {}).get("max_sentence_chars", 80))
        sentences = split_sentences(text, max_len) or [text]
        # 语音段总时长按字数比例分给各句，供「跟随原声语速」使用
        seg_total_sec = len(audio) / TARGET_SR * simul_ratio
        chars_total = sum(max(1, len(s)) for s in sentences) or 1
        # 解释/纠错括注只进字幕，不进播报（tts.strip_annotations 控制，默认开）
        strip_ann = bool(self.cfg.get("tts", {}).get("strip_annotations", True))

        for idx, sent in enumerate(sentences):
            t1 = time.time()
            try:
                translated = self.translator.translate(
                    sent,
                    self.opt.source_lang,
                    self.opt.target_lang,
                    context=self._ctx_text(),
                )
            except Exception as exc:
                mt_ms = (time.time() - t1) * 1000.0
                reason = str(exc).strip() or type(exc).__name__
                # 日志留原始异常便于排查，字幕只给用户看得懂的一句
                self.log(f"翻译失败（{mt_ms:.0f}ms）：{reason}", "error")
                if self.translator.is_recoverable(exc):
                    self._try_recover_ollama()
                self.bus.put(
                    ev_subtitle(
                        {
                            "src": sent,
                            "tgt": f"⚠ {humanize_error(exc)}",
                            "lang": detected,
                            "asr_ms": asr_ms if idx == 0 else 0.0,
                            "mt_ms": mt_ms,
                            "tts_ms": 0.0,
                            "total_ms": (time.time() - t_end) * 1000.0,
                            "failed": True,
                        }
                    )
                )
                break
            mt_ms = (time.time() - t1) * 1000.0
            translated = clean_translation(translated)
            speak_tgt = speak_text_of(translated, strip_ann)
            # 本句定稿 → 记入上下文，供同段后续句子接续指代
            self._ctx_push(sent, translated)

            self.bus.put(
                ev_subtitle(
                    {
                        "src": sent,
                        "tgt": translated,
                        "lang": detected,
                        "asr_ms": asr_ms if idx == 0 else 0.0,
                        "mt_ms": mt_ms,
                        "tts_ms": 0.0,
                        "total_ms": (time.time() - t_end) * 1000.0,
                        "queued": bool(self.opt.speak and speak_tgt),
                        "seg_index": idx + 1,
                        "seg_total": len(sentences),
                        "speaker": spk + 1,
                        "speaker_sim": spk_sim,
                    }
                )
            )
            self.log(
                f"ASR {asr_ms:.0f}ms · MT {mt_ms:.0f}ms · 句长 {len(audio) / TARGET_SR:.1f}s"
                f" · 说话人{spk + 1} · 端到端 {(time.time() - t_end) * 1000.0:.0f}ms"
                f" | {sent[:40]} → {translated[:40]}"
            )

            if self.opt.speak and speak_tgt:
                sent_sec = seg_total_sec * max(1, len(sent)) / chars_total
                dropped = self.tts_q.put_drop(
                    {"text": speak_tgt, "lang": self.opt.target_lang,
                     "t_end": t_end, "speaker": spk, "src_dur": sent_sec,
                     "est_speak": estimate_speak_sec(speak_tgt, self.opt.target_lang)}
                )
                if dropped:
                    self.log(
                        f"播报队列已满（上限 {self.tts_q.maxsize} 句），丢弃最旧句子以保证实时",
                        "warn",
                    )

    # -- TTS + 播放 ---------------------------------------------------------
    def _tts_loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self.tts_q.get(timeout=0.3)
            except queue.Empty:
                continue
            if self._stop.is_set():
                break
            try:
                tts_cfg = self.cfg.get("tts", {})
                backlog_on = bool(tts_cfg.get("backlog_speed_enabled", True))
                max_age = float(tts_cfg.get("max_age_sec", 30))
                # 开启积压提速后不轻易跳过：给足追赶窗口，靠提速把内容念完而不是丢掉。
                # 关闭时沿用旧行为（超时即跳过，连续 3 次清空积压）。
                skip_age = max(max_age, 45.0) if backlog_on else max_age
                age = time.time() - item.get("t_end", time.time())
                if age > skip_age:
                    self._tts_skip_run += 1
                    self.log(f"跳过过期播报（已滞后 {age:.1f}s）：{item['text'][:24]}…", "warn")
                    if not backlog_on and self._tts_skip_run >= 3:
                        backlog = self.tts_q.qsize()
                        try:
                            self.tts_q.clear()
                        except Exception:
                            pass
                        self.log(
                            f"播报已严重滞后，清空积压的 {backlog} 句，从当前内容继续", "warn"
                        )
                        self._tts_skip_run = 0
                    continue
                self._tts_skip_run = 0

                t0 = time.time()
                lag = max(0.0, age)
                base_speed = max(0.5, min(4.0, float(tts_cfg.get("speed", 1.2))))
                spk = int(item.get("speaker", 0))
                auto = bool(tts_cfg.get("auto_speed", False))
                src_dur = float(item.get("src_dur") or 0.0)
                hi = float(tts_cfg.get("auto_speed_max", 3.0))
                lo = float(tts_cfg.get("auto_speed_min", 0.8))

                # 智能积压调速：句数 + 长句时长债 + 滞后秒数三路加权，
                # 目标把积压压回两句以内；同传与非同传共用这条消费路径。
                backlog_th = max(1, int(tts_cfg.get("backlog_threshold", 1)))
                backlog_boost = float(tts_cfg.get("backlog_speed_boost", 1.35))
                backlog = self.tts_q.qsize()
                try:
                    pending_sec = sum(
                        float(it.get("est_speak") or 0.0) for it in list(self.tts_q.queue)
                    )
                except Exception:
                    pending_sec = 0.0
                boost = (
                    compute_backlog_boost(backlog, backlog_th, backlog_boost, lag, pending_sec)
                    if backlog_on
                    else 1.0
                )
                floor_speed = min(4.0, base_speed * boost)

                speed = base_speed
                note = ""
                if auto and src_dur >= 0.6:
                    # 跟随原声：先按基准语速合成，量出真实播报时长，再按原句时长反推目标语速。
                    probe = self.tts.synthesize(
                        item["text"], item["lang"], speed=base_speed, speaker=spk
                    )
                    if probe is None:
                        continue
                    spoken = max(0.3, len(probe[0]) / probe[1])
                    pad = float(tts_cfg.get("auto_speed_pad_sec", 0.25))
                    # 时长与语速成反比：播报偏长就要加速，偏短才可以放慢
                    want = max(0.5, src_dur - pad)
                    target = base_speed * (spoken / want)
                    target = max(lo, min(hi, target))
                    # 积压时抬高下界：跟随原声也不能慢到越拖越远
                    target = min(4.0, max(target, floor_speed))
                    tol = float(tts_cfg.get("auto_speed_tolerance", 0.12))
                    if abs(target - base_speed) / base_speed > tol or target > base_speed + 0.01:
                        second = self.tts.synthesize(
                            item["text"], item["lang"], speed=target, speaker=spk
                        )
                        if second is not None:
                            res, speed = second, target
                            note = (
                                f" · 跟速 {target:.2f}x"
                                f"（原句 {src_dur:.1f}s → 播报 {len(second[0]) / second[1]:.1f}s）"
                            )
                        else:
                            res = probe
                            speed = base_speed
                    else:
                        res = probe
                else:
                    # 单句滞后先兜底提一点，积压倍率优先（两者取大）
                    if lag > 6.0:
                        speed = base_speed * 1.4
                    elif lag > 3.0:
                        speed = base_speed * 1.2
                    speed = min(4.0, max(speed, floor_speed))
                    res = self.tts.synthesize(
                        item["text"], item["lang"], speed=speed, speaker=spk
                    )
                if res is None:
                    continue
                audio, sr, engine = res
                tts_ms = (time.time() - t0) * 1000.0
                lag_ms = (time.time() - item["t_end"]) * 1000.0
                self._speaking.set()
                self.bus.put(ev_status("翻译播报中"))
                try:
                    self.player.play(audio, sr)
                finally:
                    self._speaking.clear()
                    if not self._stop.is_set():
                        self.bus.put(ev_status("监听中"))
                speed_note = note
                if not speed_note and abs(speed - base_speed) >= 0.02:
                    speed_note = f" · 语速 {speed:.2f}x"
                if backlog_on and backlog >= backlog_th:
                    ratio = speed / base_speed if base_speed > 0 else 1.0
                    speed_note += (
                        f"（积压 {backlog} 句/{pending_sec:.0f}s，提速 {ratio:.2f} 倍）"
                    )
                self.log(
                    f"播报 {len(audio) / sr:.1f}s · 合成 {tts_ms:.0f}ms · 出声滞后 {lag_ms:.0f}ms"
                    f" · 引擎 {engine}{speed_note}"
                )
            except Exception as exc:
                self.log(f"播报失败：{exc}", "error")


# ---------------------------------------------------------------------------
# 自检入口：无 UI 跑一次链路
# ---------------------------------------------------------------------------
def _selftest() -> int:
    print("== 环境自检 ==")
    ok = True

    print("[1] 声卡枚举 …")
    ins, outs = ad.input_devices(refresh=True), ad.output_devices()
    print(f"    输入 {len(ins)} 个 / 输出 {len(outs)} 个")
    ok = ok and bool(ins) and bool(outs)

    print("[2] Ollama 连通 …")
    tr = OllamaTranslator({"base_url": "http://127.0.0.1:11434", "model": "qwen2.5:7b"})
    good, msg = tr.ping()
    print(f"    {msg}")
    if good:
        models = tr.list_models()
        print(f"    模型：{models}")

    print("[3] TTS …")
    tts = TTSManager({"engine": "auto", "speed": 1.1})
    print(f"    {tts.describe()}")
    for text, lang in (("测试中文语音合成。", "zh"), ("This is an English test.", "en")):
        r = tts.synthesize(text, lang)
        if r:
            a, sr, eng = r
            print(f"    {lang}: {eng} {len(a)/sr:.2f}s @{sr}Hz")
        else:
            print(f"    {lang}: 合成失败")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("该模块由 app_gui.py 调用。单独自检：python pipeline_worker.py --selftest")
