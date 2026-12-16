# -*- coding: utf-8 -*-
"""
audio_devices.py —— 声卡枚举 / 提示音测试工具

用途：
  1. 列出系统所有可用输入（Input）与输出（Output）设备，含主机 API、通道数、默认标记。
  2. 标记"回环 / 混音"类设备（立体声混音、Stereo Mix、Wave Out Mix 等），
     这类设备会把系统播放的声音也抓进来，用作"原声输入"会造成回声死循环。
  3. 向指定输出设备播放一段短提示音，验证音频通路（不依赖系统默认设备）。

命令行用法：
  python audio_devices.py --list            列出全部设备
  python audio_devices.py --list --out      只列输出设备
  python audio_devices.py --test 8          向 8 号输出设备播放测试音
  python audio_devices.py --test 8 --freq 660 --duration 0.8

被 app_gui.py / pipeline_worker.py 以模块方式导入。
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional

import numpy as np
import sounddevice as sd

# ---------------------------------------------------------------------------
# 回环 / 混音设备的名称特征。命中即提示"不要用作原声输入"。
# ---------------------------------------------------------------------------
LOOPBACK_KEYWORDS = (
    "立体声混音",
    "混音",
    "stereo mix",
    "what u hear",
    "wave out mix",
    "waveout mix",
    "monitor of",
    "loopback",
    "回环",
    "输出混音",
    "virtual audio cable output",
    "cable output",
)

# 虚拟声卡常见名称（Voicemeeter / VB-Audio / Virtual Audio Cable 等）
VIRTUAL_KEYWORDS = (
    "voicemeeter",
    "vb-audio",
    "vb audio",
    "cable input",
    "cable output",
    "virtual",
    "虚拟",
    "audiocable",
    "voice meeter",
)

# 主机 API 展示顺序（越靠前越优先推荐：WASAPI 延迟低、共享模式自动重采样）
HOSTAPI_PRIORITY = {
    "Windows WASAPI": 0,
    "Windows DirectSound": 1,
    "MME": 2,
    "Windows WDM-KS": 3,
}


@dataclass
class AudioDevice:
    index: int
    name: str
    hostapi: str
    hostapi_index: int
    max_input_channels: int
    max_output_channels: int
    default_samplerate: float
    is_default_input: bool = False
    is_default_output: bool = False

    # --- 语义标记 -----------------------------------------------------------
    @property
    def is_input(self) -> bool:
        return self.max_input_channels > 0

    @property
    def is_output(self) -> bool:
        return self.max_output_channels > 0

    @property
    def is_loopback(self) -> bool:
        low = self.name.lower()
        return any(k in low for k in LOOPBACK_KEYWORDS)

    @property
    def is_virtual(self) -> bool:
        low = self.name.lower()
        return any(k in low for k in VIRTUAL_KEYWORDS)

    @property
    def label(self) -> str:
        """下拉框展示文本：序号 + 名称 + 主机API + 通道 + 标记。"""
        tags = []
        if self.is_default_input and self.is_input:
            tags.append("默认输入")
        if self.is_default_output and self.is_output:
            tags.append("默认输出")
        if self.is_loopback:
            tags.append("⚠回环")
        elif self.is_virtual:
            tags.append("虚拟")
        tag = ("  [" + "/".join(tags) + "]") if tags else ""
        ch = self.max_input_channels if self.is_input else self.max_output_channels
        return f"#{self.index}  {self.name}  ·  {self.hostapi}  ·  {ch}ch{tag}"

    def __str__(self) -> str:
        return self.label


def _safe_query() -> List[dict]:
    try:
        return list(sd.query_devices())
    except Exception as exc:  # 驱动异常时不至于让整个程序崩掉
        print(f"[audio_devices] 枚举设备失败: {exc}", file=sys.stderr)
        return []


def list_devices(refresh: bool = False) -> List[AudioDevice]:
    """枚举全部音频设备。

    refresh=True 时先 terminate/initialize PortAudio，让新增/拔插的设备立即出现。
    """
    if refresh:
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass

    try:
        hostapis = list(sd.query_hostapis())
        default_in, default_out = sd.default.device[0], sd.default.device[1]
    except Exception:
        hostapis, default_in, default_out = [], -1, -1

    devices: List[AudioDevice] = []
    for idx, raw in enumerate(_safe_query()):
        ha_idx = int(raw.get("hostapi", -1))
        ha_name = hostapis[ha_idx]["name"] if 0 <= ha_idx < len(hostapis) else "Unknown"
        devices.append(
            AudioDevice(
                index=idx,
                name=str(raw.get("name", "")).strip(),
                hostapi=ha_name,
                hostapi_index=ha_idx,
                max_input_channels=int(raw.get("max_input_channels", 0)),
                max_output_channels=int(raw.get("max_output_channels", 0)),
                default_samplerate=float(raw.get("default_samplerate", 48000) or 48000),
                is_default_input=(idx == default_in),
                is_default_output=(idx == default_out),
            )
        )

    devices.sort(key=lambda d: (HOSTAPI_PRIORITY.get(d.hostapi, 9), d.index))
    return devices


def input_devices(refresh: bool = False) -> List[AudioDevice]:
    return [d for d in list_devices(refresh) if d.is_input]


def output_devices(refresh: bool = False) -> List[AudioDevice]:
    return [d for d in list_devices(refresh) if d.is_output]


def find_device(index: Optional[int]) -> Optional[AudioDevice]:
    if index is None:
        return None
    for d in list_devices():
        if d.index == index:
            return d
    return None


def resolve_device(
    index: Optional[int] = None,
    name: str = "",
    want_input: bool = True,
) -> Optional[AudioDevice]:
    """按「名称优先、索引兜底」还原设备。

    Windows 的设备索引会随插拔/安装虚拟声卡整体漂移，只存索引极易指向完全不相干的设备
    （例如装了 Voicemeeter 之后，原来的 1 号扬声器变成了麦克风）。
    名称是稳定的，所以先用名称匹配，匹配不上再用索引。
    """
    pool = [d for d in list_devices() if (d.is_input if want_input else d.is_output)]
    if not pool:
        return None

    raw = (name or "").strip()
    if raw:
        key = raw.lower()
        exact = [d for d in pool if d.name.strip().lower() == key]
        if exact:
            for d in exact:
                if d.index == index:
                    return d
            return exact[0]

        # MME 会把名字截断到 32 字符，用前缀互相匹配
        prefix = key[:20]
        loose = [
            d
            for d in pool
            if d.name.strip().lower().startswith(prefix) or key.startswith(d.name.strip().lower()[:20])
        ]
        if loose:
            for d in loose:
                if d.index == index:
                    return d
            # 同名前缀下优先 WASAPI（延迟低、共享模式自动重采样）
            loose.sort(key=lambda d: HOSTAPI_PRIORITY.get(d.hostapi, 9))
            return loose[0]

    if index is not None:
        for d in pool:
            if d.index == index:
                return d
    return None


def echo_risk_hint(device: Optional[AudioDevice]) -> str:
    """给出该设备作为"原声输入"时的回声风险提示。"""
    if device is None:
        return "未选择设备"
    if device.is_loopback:
        return "⚠ 该设备是回环/混音设备，会把系统播放的声音一并抓取，极易形成回声死循环，请勿用作原声输入"
    if device.is_virtual:
        return "虚拟声卡：适合作为 Voicemeeter 的原声采集线，注意不要在 Voicemeeter 里把它再路由回译文输出"
    return "物理设备：适合直接采集麦克风/线路输入"


# ---------------------------------------------------------------------------
# 提示音
# ---------------------------------------------------------------------------
def make_test_tone(freq: float = 880.0, duration: float = 0.7, samplerate: int = 48000) -> np.ndarray:
    """生成一段带淡入淡出的双音提示音，避免爆音。"""
    n = int(samplerate * duration)
    t = np.arange(n, dtype=np.float64) / samplerate
    wave = 0.45 * np.sin(2 * np.pi * freq * t) + 0.25 * np.sin(2 * np.pi * freq * 1.5 * t)
    # 20ms 淡入淡出
    fade = max(1, int(samplerate * 0.02))
    env = np.ones(n, dtype=np.float64)
    env[:fade] = np.linspace(0.0, 1.0, fade)
    env[-fade:] = np.linspace(1.0, 0.0, fade)
    wave *= env
    peak = float(np.max(np.abs(wave))) or 1.0
    return (wave / peak * 0.55).astype(np.float32)


def _as_playable(data: np.ndarray, channels: int) -> np.ndarray:
    """把单声道数据铺成目标设备支持的声道数。"""
    if channels <= 1:
        return data.reshape(-1, 1)
    return np.repeat(data.reshape(-1, 1), channels, axis=1)


def play_test_tone(
    device_index: int,
    freq: float = 880.0,
    duration: float = 0.7,
    volume: float = 0.8,
    samplerate: Optional[int] = None,
) -> float:
    """向指定输出设备播放提示音，返回实际时长（秒）。

    优先使用设备原生采样率，避免 PortAudio 因不支持 16k/24k 而报错。
    """
    dev = find_device(device_index)
    if dev is None:
        raise RuntimeError(f"找不到设备索引 {device_index}")
    if dev.max_output_channels < 1:
        raise RuntimeError(f"设备 {dev.name} 不是输出设备")

    sr = int(samplerate or dev.default_samplerate or 48000)
    tone = make_test_tone(freq=freq, duration=duration, samplerate=sr) * float(volume)
    channels = 2 if dev.max_output_channels >= 2 else 1

    last_err: Optional[Exception] = None
    for attempt_sr in (sr, 48000, 44100):
        try:
            tone_i = tone if attempt_sr == sr else _linear_resample(tone, sr, attempt_sr)
            sd.play(_as_playable(tone_i, channels), attempt_sr, device=device_index, blocking=True)
            return duration
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"播放失败: {last_err}")


def _linear_resample(data: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out or data.size == 0:
        return data
    n_out = int(round(len(data) * sr_out / sr_in))
    x_old = np.linspace(0.0, 1.0, num=len(data), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=n_out, endpoint=False)
    return np.interp(x_new, x_old, data).astype(np.float32)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_table(devices: Iterable[AudioDevice]) -> None:
    rows = list(devices)
    if not rows:
        print("（没有匹配的设备）")
        return
    print(f"{'IDX':>4}  {'类型':<4} {'通道':>4}  {'主机API':<20} 名称")
    print("-" * 96)
    for d in rows:
        kind = "IN" if d.is_input else "OUT"
        ch = d.max_input_channels if d.is_input else d.max_output_channels
        flag = ""
        if d.is_default_input and d.is_input:
            flag += " [默认输入]"
        if d.is_default_output and d.is_output:
            flag += " [默认输出]"
        if d.is_loopback:
            flag += " [⚠回环]"
        elif d.is_virtual:
            flag += " [虚拟]"
        print(f"{d.index:>4}  {kind:<4} {ch:>4}  {d.hostapi:<20} {d.name}{flag}")
    print("-" * 96)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="声卡枚举与提示音测试")
    parser.add_argument("--list", action="store_true", help="列出设备")
    parser.add_argument("--in", dest="only_in", action="store_true", help="只列输入设备")
    parser.add_argument("--out", dest="only_out", action="store_true", help="只列输出设备")
    parser.add_argument("--test", type=int, metavar="IDX", help="向指定输出设备播放提示音")
    parser.add_argument("--freq", type=float, default=880.0, help="提示音频率 Hz")
    parser.add_argument("--duration", type=float, default=0.7, help="提示音时长 秒")
    args = parser.parse_args(argv)

    if args.test is not None:
        print(f"正在向设备 #{args.test} 播放提示音 …")
        t0 = time.time()
        play_test_tone(args.test, freq=args.freq, duration=args.duration)
        print(f"完成，用时 {time.time() - t0:.2f}s")
        return 0

    if args.only_in:
        _print_table(input_devices(refresh=True))
    elif args.only_out:
        _print_table(output_devices(refresh=True))
    else:
        print("=" * 96)
        print("输入设备（Input）")
        print("=" * 96)
        _print_table(input_devices(refresh=True))
        print()
        print("=" * 96)
        print("输出设备（Output）")
        print("=" * 96)
        _print_table(output_devices())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
