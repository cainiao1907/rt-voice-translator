"""对话录制：把字幕流落盘成带时间戳的 TXT（可选同时生成 SRT）。

设计要点：
* 时间轴以「录制起点」为零，格式 `[HH:MM:SS.mm]`，方便对着视频对轴；
* 支持从历史句开始录（补录），此时零点回退到第一句历史的发生时刻，时间轴依然连续；
* 每句立即 flush，程序异常退出也不会丢掉已录内容；
* SRT 需要「结束时间」，所以延迟一句落盘：下一句到来时才确定上一句的结束点。
"""

from __future__ import annotations

import re
import time
import wave
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import numpy as np


def _fmt_clock(sec: float) -> str:
    """00:01:23.45"""
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:05.2f}"


def _fmt_srt(sec: float) -> str:
    """00:01:23,450"""
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    s = int(sec % 60)
    ms = int(round((sec - int(sec)) * 1000))
    if ms >= 1000:  # 四舍五入进位
        s += 1
        ms -= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _safe_name(text: str) -> str:
    return re.sub(r"[^\w\-.]+", "_", text).strip("_") or "record"


def cleanup_old_records(out_dir: Path, keep: int = 20) -> int:
    """只保留最近 N 次录制（连同同名 .srt/.wav），返回删除的会话数。

    录制文件按会话成组生成（.txt + .srt + .wav），且从不覆盖，
    长期使用会在 records 目录里越堆越多。按修改时间保留最近的即可。
    """
    out_dir = Path(out_dir)
    if not out_dir.exists() or keep < 1:
        return 0
    try:
        txts = sorted(out_dir.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        return 0
    removed = 0
    for p in txts[keep:]:
        try:
            for suffix in (".srt", ".wav"):
                side = p.with_suffix(suffix)
                if side.exists():
                    side.unlink()
            p.unlink()
            removed += 1
        except Exception:
            pass
    return removed


class AudioRecorder:
    """连续录制 16kHz 单声道 WAV 音源，与字幕共用同一条时间轴。

    对齐原理：feed() 以「音频块的墙上时钟时刻」为准定位写入位置；
    两次块之间出现断流空洞（暂停/设备卡顿）时自动补零，
    保证任意时刻 t 的音频永远落在 (t - t0) * 16000 处 ——
    SRT/TXT 里的字幕时间戳（同一时钟）因此天然对齐。
    """

    RATE = 16000

    def __init__(self, path: Path, t0: float) -> None:
        self.path = Path(path)
        self.t0 = float(t0)
        self._written = 0  # 已写入的样本数
        self._wf = wave.open(str(self.path), "wb")
        self._wf.setnchannels(1)
        self._wf.setsampwidth(2)
        self._wf.setframerate(self.RATE)
        self.active = True

    def feed(self, pcm: np.ndarray, ts: float) -> None:
        """写入一块 16kHz float32 音频；ts 是这块的墙上时钟时刻（秒）。"""
        if not self.active:
            return
        expected = int(round((float(ts) - self.t0) * self.RATE))
        if expected < self._written:
            return  # 时间倒流（重开流后可能出现少量重叠），丢弃保护时间轴
        gap = expected - self._written
        if gap > 0:
            # 断流空洞（暂停 / 设备卡顿）补静音，时间轴保持连续
            self._wf.writeframes(b"\x00\x00" * gap)
            self._written += gap
        x = np.clip(np.asarray(pcm, dtype=np.float32), -1.0, 1.0)
        self._wf.writeframes((x * 32767.0).astype("<i2").tobytes())
        self._written += int(x.size)

    def stop(self) -> Optional[Path]:
        if not self.active:
            return self.path
        self.active = False
        try:
            self._wf.close()
        except Exception:
            pass
        return self.path


class SessionRecorder:
    """一次录制会话。用完必须 stop()，否则文件句柄不释放。"""

    def __init__(self, out_dir: Path, src_lang: str, tgt_lang: str, want_srt: bool = True) -> None:
        self.out_dir = Path(out_dir)
        self.src_lang = src_lang
        self.tgt_lang = tgt_lang
        self.want_srt = want_srt

        self.path: Optional[Path] = None
        self.srt_path: Optional[Path] = None
        self._txt = None
        self._srt = None
        self._t0 = 0.0
        self._count = 0
        self._srt_index = 0
        self._pending: Optional[Dict[str, Any]] = None
        self.active = False

    # -- 生命周期 ------------------------------------------------------
    def start(
        self,
        history: Optional[Iterable[Dict[str, Any]]] = None,
        keep_max: int = 20,
    ) -> Path:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # 新建录制前先按数量清理旧会话，避免只增不减
        cleanup_old_records(self.out_dir, keep_max)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = f"{stamp}_{_safe_name(self.src_lang)}-{_safe_name(self.tgt_lang)}"
        self.path = self.out_dir / f"{base}.txt"

        # 同名文件已存在时追加序号，绝不覆盖
        n = 1
        while self.path.exists():
            n += 1
            self.path = self.out_dir / f"{base}_{n}.txt"

        if self.want_srt:
            self.srt_path = self.path.with_suffix(".srt")

        hist = [h for h in (history or []) if (h.get("src") or h.get("tgt"))]
        now = time.time()
        # 含历史时，零点回退到第一句历史时刻，时间轴保持连续
        self._t0 = float(hist[0].get("ts") or now) if hist else now

        self._txt = open(self.path, "w", encoding="utf-8-sig", newline="\n")
        self._txt.write("实时语音翻译录制\n")
        self._txt.write(f"开始时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self._t0))}\n")
        self._txt.write(f"语言：{self.src_lang} → {self.tgt_lang}\n")
        if hist:
            self._txt.write(f"补录：已包含此前 {len(hist)} 句\n")
        self._txt.write("=" * 60 + "\n\n")
        self._txt.flush()

        if self.srt_path is not None:
            self._srt = open(self.srt_path, "w", encoding="utf-8", newline="\n")

        self.active = True
        self._count = 0
        for h in hist:
            self._write_one(h, ts=float(h.get("ts") or self._t0))
        return self.path

    def stop(self) -> Optional[Path]:
        if not self.active:
            return self.path
        # 收尾：SRT 最后一条用「末句 + 3.5s」作结束时间
        if self._pending is not None:
            self._emit_srt(self._pending, end=self._pending["rel"] + 3.5)
            self._pending = None
        try:
            if self._txt:
                self._txt.write(f"（录制结束，共 {self._count} 句）\n")
                self._txt.flush()
                self._txt.close()
        finally:
            self._txt = None
        if self._srt:
            try:
                self._srt.close()
            finally:
                self._srt = None
        self.active = False
        return self.path

    # -- 写入 ----------------------------------------------------------
    def add(self, ev: Dict[str, Any], ts: Optional[float] = None) -> None:
        if not self.active:
            return
        self._write_one(ev, ts=float(ts if ts is not None else time.time()))

    @property
    def t0(self) -> float:
        """录制零点（墙上时钟）：补录时回退到第一句历史的发生时刻。"""
        return self._t0

    @property
    def count(self) -> int:
        return self._count

    def _write_one(self, ev: Dict[str, Any], ts: float) -> None:
        src = (ev.get("src") or "").strip()
        tgt = (ev.get("tgt") or "").strip()
        if not src and not tgt:
            return

        rel = max(0.0, ts - self._t0)
        spk = ev.get("speaker")
        head = f"[{_fmt_clock(rel)}]"
        if spk:
            head += f" 说话人{int(spk)}"

        if self._txt is not None:
            self._txt.write(head + "\n")
            if src:
                self._txt.write(f"原文：{src}\n")
            if tgt:
                self._txt.write(f"译文：{tgt}\n")
            self._txt.write("\n")
            self._txt.flush()

        if self._srt is not None:
            if self._pending is not None:
                self._emit_srt(self._pending, end=rel)
            self._pending = {"rel": rel, "src": src, "tgt": tgt, "speaker": spk}

        self._count += 1

    def _emit_srt(self, item: Dict[str, Any], end: float) -> None:
        if self._srt is None:
            return
        start = item["rel"]
        if end <= start:
            end = start + 1.0
        self._srt_index += 1
        lines: List[str] = []
        spk = item.get("speaker")
        if item.get("tgt"):
            if spk:
                lines.append(f"说话人{int(spk)}：{item['tgt']}")
            else:
                lines.append(item["tgt"])
        elif item.get("src"):
            lines.append(item["src"])
        self._srt.write(f"{self._srt_index}\n")
        self._srt.write(f"{_fmt_srt(start)} --> {_fmt_srt(end)}\n")
        self._srt.write("\n".join(lines) + "\n\n")
        self._srt.flush()
