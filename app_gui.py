# -*- coding: utf-8 -*-
"""
app_gui.py —— 实时语音翻译客户端（桌面小程序）

界面分四区：
  顶部控制栏 | 音频路由区 | 模型与参数区 | 实时字幕 + 运行日志

所有重计算与音频循环都在 pipeline_worker 的后台线程里跑，
UI 只通过 EventBus 轮询事件，主线程永不阻塞。
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# pythonw 兼容：无控制台启动时 stdout/stderr 都是 None
# ---------------------------------------------------------------------------
class _StreamToLog:
    """把写入转进日志文件的假流。

    用 pythonw 启动（没有控制台）时 sys.stderr 是 None，
    任何直接写 stderr 的动作（未捕获异常的 traceback、warnings）都会抛
    AttributeError: 'NoneType' object has no attribute 'write'，
    结果是崩溃现场完全消失。这里统一兜到日志文件里。
    """

    def __init__(self, level: str = "error") -> None:
        self.level = level
        self._buf = ""
        self.encoding = "utf-8"
        self.errors = "replace"

    def write(self, s):  # noqa: ANN001
        try:
            text = s if isinstance(s, str) else str(s)
        except Exception:
            return 0
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                try:
                    import pipeline_worker as _pw

                    _pw.write_log_file(line, self.level)
                except Exception:
                    pass
        return len(text)

    def flush(self) -> None:
        if self._buf.strip():
            try:
                import pipeline_worker as _pw

                _pw.write_log_file(self._buf, self.level)
            except Exception:
                pass
        self._buf = ""

    def isatty(self) -> bool:
        return False

    def fileno(self):  # noqa: ANN201
        raise OSError("no fileno")


if sys.stdout is None:
    sys.stdout = _StreamToLog("info")   # type: ignore[assignment]
if sys.stderr is None:
    sys.stderr = _StreamToLog("error")  # type: ignore[assignment]

import audio_devices as ad  # noqa: E402
import desktop_overlay as od  # noqa: E402
import llm_client  # noqa: E402
import pipeline_worker as pw  # noqa: E402
import recorder as rec  # noqa: E402
import summarizer  # noqa: E402
import tray_icon  # noqa: E402

ICON_PATH = ROOT / "app.ico"

# ---------------------------------------------------------------------------
# 配色（深色）
# ---------------------------------------------------------------------------
C_BG = "#1b1d21"
C_PANEL = "#23262c"
C_PANEL2 = "#2b2f36"
C_BORDER = "#3a3f48"
C_FG = "#e6e8ec"
C_FG_DIM = "#9aa3ae"
C_ACCENT = "#4c9aff"
C_OK = "#3fb950"
C_WARN = "#d29922"
C_ERR = "#f85149"
C_SRC = "#8f9aa6"
C_TGT = "#e8f0ff"

LANG_CHOICES = [
    ("auto", "自动检测"),
    ("zh", "中文"),
    ("en", "英语"),
    ("ja", "日语"),
    ("ko", "韩语"),
    ("ru", "俄语"),
    ("fr", "法语"),
    ("de", "德语"),
    ("es", "西班牙语"),
]

ASR_CHOICES = ["large-v3-turbo", "kotoba-v2.0", "large-v3", "medium", "small", "base"]
# 0.80~2.00 用 0.05 细调，2.10~3.00 用 0.10 步进（SAPI 上限约 3.0x）
# 0.80~2.00 每 0.05 一档，2.10~3.00 每 0.10，3.20~4.00 每 0.20
# （OneCore 到 4.0 仍有 3.43x，SAPI 在 3.0 饱和，Kokoro 硬顶 2.0）
SPEED_CHOICES = [
    f"{x / 100:.2f}x"
    for x in list(range(80, 201, 5)) + list(range(210, 301, 10)) + list(range(320, 401, 20))
]
TTS_ENGINE_CHOICES = [
    ("auto", "自动 · 中One/英Kokoro"),
    ("onecore", "OneCore · 多音色"),
    ("kokoro", "Kokoro-82M"),
    ("sapi", "SAPI · 单音色"),
]
SUMMARY_PROVIDER_CHOICES = [
    ("llamacpp", "本地 llama.cpp"),
    ("ollama", "本地 Ollama"),
    ("openai", "云 API（OpenAI兼容）"),
    ("translator", "复用翻译模型"),
]
MT_PROVIDER_CHOICES = [
    ("ollama", "本地 Ollama"),
    ("llamacpp", "本地 llama.cpp"),
    ("openai", "云 API"),
    ("deepl", "DeepL"),
]


# ---------------------------------------------------------------------------
# 配置读写（实现见 config_util.py，GUI 与 sidecar 共用）
# ---------------------------------------------------------------------------
from config_util import (  # noqa: E402
    CONFIG_PATH,
    DEFAULT_CONFIG,
    deep_merge,
    load_config,
    save_config,
)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------
class TranslatorApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("实时语音翻译客户端  ·  RT Voice Translator")
        self.geometry("1240x900")
        self.minsize(1040, 720)
        self.configure(bg=C_BG)
        try:
            if ICON_PATH.exists():
                self.iconbitmap(default=str(ICON_PATH))
        except Exception:
            pass

        self.cfg = load_config()
        self.devices: List[ad.AudioDevice] = []
        self._dev_by_label: Dict[str, ad.AudioDevice] = {}
        self.worker: Optional[pw.PipelineWorker] = None
        self.bus: Optional[pw.EventBus] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._running = False
        self._paused = False
        self._status = "空闲"
        self._pulse = 0
        self.overlay: Optional[od.DesktopOverlay] = None
        self._overlay_save_job = None
        self._overlay_syncing = False
        self._opacity_touch = 0.0
        self._text_opacity_touch = 0.0
        self.tray: Optional[tray_icon.TrayIcon] = None
        self._tray_q: "queue.Queue[str]" = queue.Queue()
        self._tray_ok = False
        self._quitting = False
        # 录制：历史缓冲保存最近若干句，供「从头开始录」补录
        self.recorder: Optional[rec.SessionRecorder] = None
        self._history: List[Dict[str, Any]] = []
        self._history_max = 500
        self._rec_btn_job = None
        self._last_record_path: Optional[Path] = None
        self._summary_running = False

        self._init_style()
        self._build_ui()
        self._refresh_devices(initial=True)
        self._load_cfg_to_ui()
        self.after(120, self._poll_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._log(f"客户端启动 · 日志：{pw.log_file_path()}")
        if self.cfg.get("overlay", {}).get("enabled"):
            self.after(400, self._restore_overlay)
        self.after(200, self._start_tray)

    def _restore_overlay(self) -> None:
        """启动时恢复上次的浮层显示状态（只负责显示，不做切换）。"""
        try:
            ov = self._ensure_overlay()
            if not ov.visible:
                ov.show()
            self._sync_overlay_button()
        except Exception as exc:
            self._log(f"恢复桌面字幕失败：{exc}", "warn")

    # ------------------------------------------------------------------
    # 样式
    # ------------------------------------------------------------------
    def _init_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        base_font = ("Microsoft YaHei UI", 10)
        style.configure(".", font=base_font, background=C_BG, foreground=C_FG)
        style.configure("TFrame", background=C_BG)
        style.configure("Panel.TFrame", background=C_PANEL)
        style.configure("TLabel", background=C_BG, foreground=C_FG)
        style.configure("Panel.TLabel", background=C_PANEL, foreground=C_FG)
        style.configure("Dim.TLabel", background=C_PANEL, foreground=C_FG_DIM, font=("Microsoft YaHei UI", 9))
        style.configure("Hint.TLabel", background=C_PANEL, foreground=C_FG_DIM, font=("Microsoft YaHei UI", 9))
        style.configure("Status.TLabel", background=C_PANEL2, foreground=C_FG, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Title.TLabel", background=C_BG, foreground=C_FG, font=("Microsoft YaHei UI", 12, "bold"))

        style.configure("TLabelframe", background=C_PANEL, foreground=C_FG, bordercolor=C_BORDER,
                        relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background=C_PANEL, foreground=C_ACCENT,
                        font=("Microsoft YaHei UI", 10, "bold"))

        style.configure("TButton", background=C_PANEL2, foreground=C_FG, borderwidth=0, focusthickness=0,
                        padding=(14, 7))
        style.map("TButton",
                  background=[("active", "#39404a"), ("disabled", "#2a2d33")],
                  foreground=[("disabled", "#666c75")])
        style.configure("Accent.TButton", background=C_ACCENT, foreground="#ffffff")
        style.map("Accent.TButton", background=[("active", "#3d84e6"), ("disabled", "#33455c")])
        style.configure("Danger.TButton", background="#5a2b2b", foreground="#ffd9d9")
        style.map("Danger.TButton", background=[("active", "#743636"), ("disabled", "#3a2a2a")])

        style.configure("TCombobox", fieldbackground=C_PANEL2, background=C_PANEL2,
                        foreground=C_FG, arrowcolor=C_FG, borderwidth=1, padding=4)
        style.map("TCombobox",
                  fieldbackground=[("readonly", C_PANEL2)],
                  foreground=[("readonly", C_FG)],
                  selectbackground=[("readonly", C_PANEL2)],
                  selectforeground=[("readonly", C_FG)])
        style.configure("TSpinbox", fieldbackground=C_PANEL2, background=C_PANEL2, foreground=C_FG,
                        arrowcolor=C_FG, padding=4)
        style.configure("TCheckbutton", background=C_PANEL, foreground=C_FG)
        style.map("TCheckbutton", background=[("active", C_PANEL)])
        style.configure("TSeparator", background=C_BORDER)

        # 下拉列表（Listbox）配色需要走 option database
        self.option_add("*TCombobox*Listbox.background", C_PANEL2)
        self.option_add("*TCombobox*Listbox.foreground", C_FG)
        self.option_add("*TCombobox*Listbox.selectBackground", C_ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.option_add("*TCombobox*Listbox.font", base_font)

    # ------------------------------------------------------------------
    # 布局
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=5)
        self.rowconfigure(4, weight=2)

        self._build_control_bar()
        self._build_settings()
        self._build_overlay_bar()
        self._build_subtitles()
        self._build_logs()

    # -- 顶部控制栏 -----------------------------------------------------
    def _build_control_bar(self) -> None:
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(14, 10))
        bar.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 6))
        bar.columnconfigure(8, weight=1)

        self.btn_start = ttk.Button(bar, text="▶  开始翻译", style="Accent.TButton", command=self._on_start)
        self.btn_start.grid(row=0, column=0, padx=(0, 8))
        ctrl = ttk.Frame(bar, style="Panel.TFrame")
        ctrl.grid(row=0, column=1, padx=(0, 8))
        # 暂停：只停识别与播报，模型保持驻留，恢复不用重载（省 5~10 秒）
        self.btn_pause = ttk.Button(ctrl, text="⏸  暂停", command=self._on_pause, state="disabled")
        self.btn_pause.grid(row=0, column=0, padx=(0, 6))
        self.btn_stop = ttk.Button(ctrl, text="■  停止翻译", style="Danger.TButton", command=self._on_stop,
                                   state="disabled")
        self.btn_stop.grid(row=0, column=1)
        self.btn_refresh = ttk.Button(bar, text="⟳  刷新声卡列表", command=self._on_refresh_devices)
        self.btn_refresh.grid(row=0, column=2, padx=(0, 8))
        self.btn_test = ttk.Button(bar, text="🔊  测试输出声卡", command=self._on_test_output)
        self.btn_test.grid(row=0, column=3, padx=(0, 8))

        self.btn_overlay = ttk.Button(bar, text="🪟  桌面字幕", command=self._toggle_overlay)
        self.btn_overlay.grid(row=0, column=4, padx=(0, 8))

        self.btn_record = ttk.Button(bar, text="⏺  录制", command=self._on_toggle_record)
        self.btn_record.grid(row=0, column=5, padx=(0, 8))

        self.btn_export = ttk.Button(bar, text="📤  导出字幕", command=self._on_export_record)
        self.btn_export.grid(row=0, column=6, padx=(0, 8))

        self.btn_summary = ttk.Button(bar, text="📝  会议纪要", command=self._on_generate_summary)
        self.btn_summary.grid(row=0, column=7, padx=(0, 8))

        self.lbl_echo = ttk.Label(bar, text="", style="Hint.TLabel")
        self.lbl_echo.grid(row=0, column=8, padx=(10, 10), sticky="w")

        self.lbl_status = ttk.Label(bar, text="●  空闲", style="Status.TLabel", padding=(12, 6))
        self.lbl_status.grid(row=0, column=9, sticky="e")

    # -- 桌面字幕设置条 -------------------------------------------------
    def _build_overlay_bar(self) -> None:
        bar = ttk.Frame(self, style="Panel.TFrame", padding=(14, 7))
        bar.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 6))
        bar.columnconfigure(14, weight=1)

        ttk.Label(bar, text="桌面字幕", style="Panel.TLabel").grid(row=0, column=0, padx=(0, 12))

        # 背景透明度
        ttk.Label(bar, text="背景", style="Dim.TLabel").grid(row=0, column=1, padx=(0, 6))
        self.lbl_opacity = ttk.Label(bar, text="86%", style="Dim.TLabel", width=4)
        self.scl_opacity = ttk.Scale(bar, from_=5, to=100, orient="horizontal", length=110,
                                     command=self._on_opacity_slide)
        self.scl_opacity.grid(row=0, column=2, padx=(0, 4))
        self.lbl_opacity.grid(row=0, column=3, padx=(0, 14))

        # 字体透明度
        ttk.Label(bar, text="字体", style="Dim.TLabel").grid(row=0, column=4, padx=(0, 6))
        self.lbl_text_opacity = ttk.Label(bar, text="100%", style="Dim.TLabel", width=5)
        self.scl_text_opacity = ttk.Scale(bar, from_=10, to=100, orient="horizontal", length=110,
                                          command=self._on_text_opacity_slide)
        self.scl_text_opacity.grid(row=0, column=5, padx=(0, 4))
        self.lbl_text_opacity.grid(row=0, column=6, padx=(0, 14))

        ttk.Label(bar, text="字号", style="Dim.TLabel").grid(row=0, column=7, padx=(0, 6))
        self.spn_font = ttk.Spinbox(bar, from_=12, to=72, width=4, command=self._on_overlay_ui_changed)
        self.spn_font.set(24)
        self.spn_font.grid(row=0, column=8, sticky="w")
        self.spn_font.bind("<Return>", lambda e: self._on_overlay_ui_changed())
        self.spn_font.bind("<FocusOut>", lambda e: self._on_overlay_ui_changed())

        ttk.Label(bar, text="描边", style="Dim.TLabel").grid(row=0, column=9, padx=(14, 6))
        self.spn_stroke = ttk.Spinbox(bar, from_=0, to=6, width=3, command=self._on_overlay_ui_changed)
        self.spn_stroke.set(2)
        self.spn_stroke.grid(row=0, column=10, sticky="w")
        self.spn_stroke.bind("<Return>", lambda e: self._on_overlay_ui_changed())
        self.spn_stroke.bind("<FocusOut>", lambda e: self._on_overlay_ui_changed())

        self.var_lock = tk.BooleanVar(value=True)
        self.chk_lock = ttk.Checkbutton(bar, text="固定（置顶+锁定+鼠标穿透）", variable=self.var_lock,
                                        command=self._on_overlay_ui_changed)
        self.chk_lock.grid(row=0, column=11, padx=(14, 10))

        self.var_show_src = tk.BooleanVar(value=True)
        self.chk_show_src = ttk.Checkbutton(bar, text="显示原文", variable=self.var_show_src,
                                            command=self._on_overlay_ui_changed)
        self.chk_show_src.grid(row=0, column=12, padx=(0, 12))

        self.btn_overlay_clear = ttk.Button(bar, text="清空", width=5, command=self._on_overlay_clear)
        self.btn_overlay_clear.grid(row=0, column=13)

        self.scl_opacity.set(86)
        self.scl_text_opacity.set(100)

    # -- 音频路由 + 模型参数 -------------------------------------------
    def _build_settings(self) -> None:
        wrap = ttk.Frame(self)
        wrap.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 6))
        wrap.columnconfigure(0, weight=3)
        wrap.columnconfigure(1, weight=4)

        self._build_audio_panel(wrap)
        self._build_model_panel(wrap)

    def _build_audio_panel(self, parent: ttk.Frame) -> None:
        box = ttk.Labelframe(parent, text=" 音频路由 ", padding=(12, 10))
        box.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        box.columnconfigure(1, weight=1)

        ttk.Label(box, text="原声输入设备", style="Panel.TLabel").grid(row=0, column=0, sticky="w", pady=4)
        self.cmb_input = ttk.Combobox(box, state="readonly", height=18)
        self.cmb_input.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=4)
        self.cmb_input.bind("<<ComboboxSelected>>", lambda e: self._on_input_changed())

        ttk.Label(box, text="译文输出设备", style="Panel.TLabel").grid(row=1, column=0, sticky="w", pady=4)
        self.cmb_output = ttk.Combobox(box, state="readonly", height=18)
        self.cmb_output.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)

        self.var_speak = tk.BooleanVar(value=True)
        self.chk_speak = ttk.Checkbutton(
            box, text="同时朗读译文（取消勾选则只显示字幕，便于排障）", variable=self.var_speak
        )
        self.chk_speak.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 2))

        self.lbl_route_hint = ttk.Label(box, text="", style="Hint.TLabel", wraplength=520, justify="left")
        self.lbl_route_hint.grid(row=3, column=0, columnspan=2, sticky="w", pady=(2, 0))

        ttk.Label(
            box,
            text="提示：Voicemeeter 场景下，原声输入选「Voicemeeter Out B1/B2」，译文输出选另一条虚拟输入线；\n"
                 "切勿选择「立体声混音 / Stereo Mix」等回环设备，否则会把自身播报再抓一遍形成死循环。",
            style="Hint.TLabel",
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

    def _build_model_panel(self, parent: ttk.Frame) -> None:
        box = ttk.Labelframe(parent, text=" 模型与参数 ", padding=(12, 10))
        box.grid(row=0, column=1, sticky="nsew")
        # 左侧控件文字更长（引擎名、模型名），给它更多宽度，避免下拉框被截断
        box.columnconfigure(1, weight=3)
        box.columnconfigure(3, weight=2)

        # 行 0：语言
        ttk.Label(box, text="源语言", style="Panel.TLabel").grid(row=0, column=0, sticky="w", pady=3)
        self.cmb_src = ttk.Combobox(box, state="readonly", values=[f"{c}  ·  {n}" for c, n in LANG_CHOICES], width=14)
        self.cmb_src.grid(row=0, column=1, sticky="ew", padx=(6, 14), pady=3)

        ttk.Label(box, text="目标语言", style="Panel.TLabel").grid(row=0, column=2, sticky="w", pady=3)
        self.cmb_tgt = ttk.Combobox(box, state="readonly", width=14,
                                    values=[f"{c}  ·  {n}" for c, n in LANG_CHOICES if c != "auto"])
        self.cmb_tgt.grid(row=0, column=3, sticky="ew", padx=(6, 0), pady=3)

        # 行 1：ASR / Ollama
        ttk.Label(box, text="ASR 模型", style="Panel.TLabel").grid(row=1, column=0, sticky="w", pady=3)
        self.cmb_asr = ttk.Combobox(box, state="readonly", values=ASR_CHOICES, width=14)
        self.cmb_asr.grid(row=1, column=1, sticky="ew", padx=(6, 14), pady=3)

        ttk.Label(box, text="翻译引擎", style="Panel.TLabel").grid(row=1, column=2, sticky="w", pady=3)
        ollama_row = ttk.Frame(box, style="Panel.TFrame")
        ollama_row.grid(row=1, column=3, sticky="ew", padx=(6, 0), pady=3)
        ollama_row.columnconfigure(1, weight=1)
        self.cmb_provider = ttk.Combobox(
            ollama_row, state="readonly",
            values=[f"{c}  ·  {n}" for c, n in MT_PROVIDER_CHOICES], width=10,
        )
        self.cmb_provider.grid(row=0, column=0)
        self.cmb_provider.bind("<<ComboboxSelected>>", lambda e: self._on_provider_changed())
        self.cmb_ollama = ttk.Combobox(
            ollama_row,
            values=["hy-mt3:7b", "qwen2.5:7b", "qwen2.5:3b"],
            width=12,
        )
        self.cmb_ollama.grid(row=0, column=1, sticky="ew", padx=(6, 0))
        self.btn_ollama = ttk.Button(ollama_row, text="⟳", width=3, command=self._on_refresh_models)
        self.btn_ollama.grid(row=0, column=2, padx=(6, 0))

        # 行 2：TTS 引擎 / 语速
        ttk.Label(box, text="TTS 引擎", style="Panel.TLabel").grid(row=2, column=0, sticky="w", pady=3)
        self.cmb_tts = ttk.Combobox(box, state="readonly", values=[n for _, n in TTS_ENGINE_CHOICES], width=14)
        self.cmb_tts.grid(row=2, column=1, sticky="ew", padx=(6, 14), pady=3)

        ttk.Label(box, text="TTS 语速", style="Panel.TLabel").grid(row=2, column=2, sticky="w", pady=3)
        speed_row = ttk.Frame(box, style="Panel.TFrame")
        speed_row.grid(row=2, column=3, sticky="ew", padx=(6, 0), pady=3)
        speed_row.columnconfigure(0, weight=1)
        self.cmb_speed = ttk.Combobox(speed_row, values=SPEED_CHOICES, width=9)
        self.cmb_speed.grid(row=0, column=0, sticky="ew")
        self.cmb_speed.bind("<<ComboboxSelected>>", lambda e: self._apply_speed_live())
        self.cmb_speed.bind("<Return>", lambda e: self._apply_speed_live())

        self.var_auto_speed = tk.BooleanVar(value=False)
        self.chk_auto_speed = ttk.Checkbutton(
            speed_row, text="跟随原声", variable=self.var_auto_speed, command=self._apply_speed_live
        )
        self.chk_auto_speed.grid(row=0, column=1, padx=(6, 0))

        # 积压提速：待播队列压了 N 句以上就自动加快，追平后回落（非同传也生效）
        self.var_backlog_speed = tk.BooleanVar(value=True)
        self.chk_backlog_speed = ttk.Checkbutton(
            speed_row, text="积压提速", variable=self.var_backlog_speed, command=self._apply_speed_live
        )
        self.chk_backlog_speed.grid(row=0, column=2, padx=(6, 0))
        self.spn_backlog = ttk.Spinbox(speed_row, from_=1, to=8, width=3)
        self.spn_backlog.grid(row=0, column=3, padx=(2, 0))
        self.spn_backlog.bind("<Return>", lambda e: self._apply_speed_live())
        ttk.Label(speed_row, text="句", style="Panel.TLabel").grid(row=0, column=4, padx=(2, 0))

        # 行 3：积压上限 / 保存
        ttk.Label(box, text="最大积压句数", style="Panel.TLabel").grid(row=3, column=0, sticky="w", pady=3)
        self.spn_pending = ttk.Spinbox(box, from_=1, to=10, width=14)
        self.spn_pending.grid(row=3, column=1, sticky="ew", padx=(6, 14), pady=3)

        btn_row = ttk.Frame(box, style="Panel.TFrame")
        btn_row.grid(row=3, column=2, columnspan=2, sticky="e")
        self.btn_save = ttk.Button(btn_row, text="💾  保存配置", command=self._on_save_config)
        self.btn_save.grid(row=0, column=0, padx=(0, 6))
        self.btn_open_cache = ttk.Button(btn_row, text="📂  缓存目录", command=self._on_open_cache)
        self.btn_open_cache.grid(row=0, column=1, padx=(0, 6))
        self.btn_glossary = ttk.Button(btn_row, text="📖  术语表", command=self._on_open_glossary)
        self.btn_glossary.grid(row=0, column=2)

        # 行 4：断句上限 / 实时预览
        ttk.Label(box, text="最长断句(秒)", style="Panel.TLabel").grid(row=4, column=0, sticky="w", pady=3)
        self.spn_maxseg = ttk.Spinbox(box, from_=3.0, to=15.0, increment=0.5, width=14)
        self.spn_maxseg.grid(row=4, column=1, sticky="ew", padx=(6, 14), pady=3)

        self.var_partial = tk.BooleanVar(value=True)
        self.chk_partial = ttk.Checkbutton(
            box, text="实时预览字幕（边说边出原文，长句不必等说完）", variable=self.var_partial
        )
        self.chk_partial.grid(row=4, column=2, columnspan=2, sticky="w", pady=3)

        # 行 5：非语音过滤 / 说话人区分
        self.var_guard = tk.BooleanVar(value=True)
        self.chk_guard = ttk.Checkbutton(
            box, text="过滤非语音 / 幻听", variable=self.var_guard
        )
        self.chk_guard.grid(row=5, column=0, columnspan=2, sticky="w", pady=(3, 0))

        self.var_speaker = tk.BooleanVar(value=True)
        self.chk_speaker = ttk.Checkbutton(
            box, text="区分说话人（标注 + 分音色播报）", variable=self.var_speaker
        )
        self.chk_speaker.grid(row=5, column=2, columnspan=2, sticky="w", pady=(3, 0))

        # 行 6：同声传译
        self.var_simul = tk.BooleanVar(value=False)
        self.chk_simul = ttk.Checkbutton(
            box,
            text="同声传译（不等说完就翻译，延迟约 1.5s；译文按片段输出，改完需重开翻译）",
            variable=self.var_simul,
            command=self._on_simul_toggle,
        )
        self.chk_simul.grid(row=6, column=0, columnspan=4, sticky="w", pady=(3, 0))

        # 行 7：会议纪要引擎与模型（录制停止后自动 / 手动生成）
        ttk.Label(box, text="纪要引擎", style="Panel.TLabel").grid(row=7, column=0, sticky="w", pady=(6, 0))
        self.cmb_sum_provider = ttk.Combobox(
            box, state="readonly",
            values=[f"{c}  ·  {n}" for c, n in SUMMARY_PROVIDER_CHOICES], width=14,
        )
        self.cmb_sum_provider.grid(row=7, column=1, sticky="ew", padx=(6, 14), pady=(6, 0))

        ttk.Label(box, text="纪要模型", style="Panel.TLabel").grid(row=7, column=2, sticky="w", pady=(6, 0))
        self.cmb_sum_model = ttk.Combobox(box, width=18)
        self.cmb_sum_model.grid(row=7, column=3, sticky="ew", padx=(6, 0), pady=(6, 0))

        self.var_sum_auto = tk.BooleanVar(value=True)
        self.chk_sum_auto = ttk.Checkbutton(
            box, text="录制停止后自动生成纪要", variable=self.var_sum_auto
        )
        self.chk_sum_auto.grid(row=8, column=0, columnspan=4, sticky="w", pady=(2, 0))

    # -- 字幕区 ---------------------------------------------------------
    def _build_subtitles(self) -> None:
        box = ttk.Labelframe(self, text=" 实时字幕（原文 / 译文对照） ", padding=(8, 6))
        box.grid(row=3, column=0, sticky="nsew", padx=10, pady=(0, 6))
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)

        fs = int(self.cfg.get("ui", {}).get("font_size", 11))
        self.txt_sub = tk.Text(
            box, wrap="word", bg="#15171a", fg=C_TGT, insertbackground=C_FG,
            relief="flat", borderwidth=0, padx=12, pady=10, font=("Microsoft YaHei UI", fs),
            state="disabled", spacing1=2, spacing3=6,
        )
        self.txt_sub.grid(row=0, column=0, sticky="nsew")

        sb = ttk.Scrollbar(box, orient="vertical", command=self.txt_sub.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.txt_sub.configure(yscrollcommand=sb.set)

        self.txt_sub.tag_configure("src", foreground=C_SRC, font=("Microsoft YaHei UI", fs - 1))
        self.txt_sub.tag_configure("tgt", foreground=C_TGT, font=("Microsoft YaHei UI", fs, "bold"))
        self.txt_sub.tag_configure("meta", foreground="#5c6470", font=("Consolas", 8))
        self.txt_sub.tag_configure("warn", foreground=C_WARN, font=("Microsoft YaHei UI", fs - 1))
        self.txt_sub.tag_configure("partial", foreground="#6f7a88", font=("Microsoft YaHei UI", fs - 1, "italic"))

        self.txt_sub.configure(state="normal")
        self.txt_sub.insert("end", "字幕流将在此滚动显示，每句附带 ASR / MT / 端到端耗时。\n\n", "meta")
        self.txt_sub.insert(
            "end",
            "建议流程：\n"
            "① 原声输入选 Voicemeeter 的虚拟输出线，译文输出选另一条虚拟输入线或耳机；\n"
            "② 先取消「同时朗读译文」，播放外语直播，确认字幕与翻译正常；\n"
            "③ 再勾选朗读，确认从指定设备出声且没有回声循环。\n",
            "src",
        )
        self.txt_sub.configure(state="disabled")

    # -- 日志区 ---------------------------------------------------------
    def _build_logs(self) -> None:
        box = ttk.Labelframe(self, text=" 运行日志与单句耗时 ", padding=(8, 6))
        box.grid(row=4, column=0, sticky="nsew", padx=10, pady=(0, 10))
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)

        self.txt_log = tk.Text(
            box, wrap="word", bg="#15171a", fg=C_FG_DIM, insertbackground=C_FG,
            relief="flat", borderwidth=0, padx=10, pady=8, height=10,
            font=("Consolas", 9), state="disabled",
        )
        self.txt_log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.txt_log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.txt_log.configure(yscrollcommand=sb.set)

        self.txt_log.tag_configure("info", foreground="#9aa3ae")
        self.txt_log.tag_configure("warn", foreground=C_WARN)
        self.txt_log.tag_configure("error", foreground=C_ERR)
        self.txt_log.tag_configure("ok", foreground=C_OK)

    # ------------------------------------------------------------------
    # 设备
    # ------------------------------------------------------------------
    def _refresh_devices(self, initial: bool = False) -> None:
        prev_in = self._current_index(self.cmb_input) if hasattr(self, "cmb_input") else None
        prev_out = self._current_index(self.cmb_output) if hasattr(self, "cmb_output") else None

        devices = ad.list_devices(refresh=True)
        self.devices = devices
        self._dev_by_label = {}

        in_labels, out_labels = [], []
        for d in devices:
            if d.is_input:
                in_labels.append(d.label)
                self._dev_by_label[d.label] = d
            if d.is_output:
                out_labels.append(d.label)
                self._dev_by_label[d.label] = d

        self.cmb_input["values"] = in_labels
        self.cmb_output["values"] = out_labels

        cfg_in = self.cfg.get("audio", {}).get("input_device_index")
        cfg_out = self.cfg.get("audio", {}).get("output_device_index")
        name_in = self.cfg.get("audio", {}).get("input_device_name", "")
        name_out = self.cfg.get("audio", {}).get("output_device_name", "")
        self._select_device(self.cmb_input, prev_in if prev_in is not None else cfg_in,
                            devices, "input", name_in)
        self._select_device(self.cmb_output, prev_out if prev_out is not None else cfg_out,
                            devices, "output", name_out)

        self._log(
            f"声卡列表已刷新：输入 {len(in_labels)} 个 / 输出 {len(out_labels)} 个", "ok"
        )
        self._on_input_changed()

    def _select_device(self, combo: ttk.Combobox, index: Optional[int],
                       devices: List[ad.AudioDevice], kind: str, name: str = "") -> None:
        want_input = kind == "input"
        # 名称优先：设备索引会随插拔漂移，名称稳定
        dev = ad.resolve_device(index, name, want_input=want_input)
        if dev is not None and (dev.is_input if want_input else dev.is_output):
            combo.set(dev.label)
            return
        # 回退：虚拟声卡优先，其次默认设备，最后第一个
        pool = [d for d in devices if (d.is_input if want_input else d.is_output)]
        if not pool:
            combo.set("")
            return
        virtual = [d for d in pool if d.is_virtual and not d.is_loopback]
        defaults = [d for d in pool if (d.is_default_input if want_input else d.is_default_output)]
        chosen = (virtual or defaults or pool)[0]
        combo.set(chosen.label)

    def _current_index(self, combo: ttk.Combobox) -> Optional[int]:
        label = combo.get()
        dev = self._dev_by_label.get(label)
        return dev.index if dev else None

    def _current_device(self, combo: ttk.Combobox) -> Optional[ad.AudioDevice]:
        return self._dev_by_label.get(combo.get())

    def _on_input_changed(self) -> None:
        dev = self._current_device(self.cmb_input)
        if dev is None:
            self.lbl_echo.configure(text="")
            return
        if dev.is_loopback:
            self.lbl_echo.configure(text="⚠ 回环设备 · 会形成回声", foreground=C_ERR)
            self.lbl_route_hint.configure(text=ad.echo_risk_hint(dev), foreground=C_ERR)
        elif dev.is_virtual:
            self.lbl_echo.configure(text="● 虚拟声卡 · 适合做原声线", foreground=C_OK)
            self.lbl_route_hint.configure(text=ad.echo_risk_hint(dev), foreground=C_FG_DIM)
        else:
            self.lbl_echo.configure(text="● 物理输入设备", foreground=C_FG_DIM)
            self.lbl_route_hint.configure(text=ad.echo_risk_hint(dev), foreground=C_FG_DIM)

    def _on_refresh_devices(self) -> None:
        if self._running:
            messagebox.showinfo("提示", "请先停止翻译再刷新声卡列表。")
            return
        self._refresh_devices()

    def _on_test_output(self) -> None:
        dev = self._current_device(self.cmb_output)
        if dev is None:
            messagebox.showwarning("提示", "请先选择译文输出设备。")
            return
        self._log(f"向 #{dev.index}「{dev.name}」播放测试音 …")
        self.update_idletasks()
        try:
            ad.play_test_tone(dev.index)
            self._log("测试音播放完成，若没听到请检查该设备的音量与路由", "ok")
        except Exception as exc:
            self._log(f"测试音播放失败：{exc}", "error")
            messagebox.showerror("播放失败", str(exc))

    # ------------------------------------------------------------------
    # 配置 <-> UI
    # ------------------------------------------------------------------
    def _load_cfg_to_ui(self) -> None:
        a, m, t = self.cfg["audio"], self.cfg["mt"], self.cfg["tts"]

        self._set_lang(self.cmb_src, m.get("source_lang", "auto"))
        self._set_lang(self.cmb_tgt, m.get("target_lang", "zh"))
        self.cmb_asr.set(a.get("asr_model") or self.cfg["asr"].get("model", "large-v3-turbo"))
        self._set_provider(self.cmb_provider, m.get("provider", "ollama"))
        if m.get("provider", "ollama") == "ollama":
            self.cmb_ollama.set(m.get("model", "hy-mt3:7b"))
        else:
            self.cmb_ollama.set(str(m.get("cloud_model", "")))
        engine = t.get("engine", "auto")
        self.cmb_tts.set(dict(TTS_ENGINE_CHOICES).get(engine, TTS_ENGINE_CHOICES[0][1]))
        self.cmb_speed.set(f"{float(t.get('speed', 1.15)):.2f}x")
        self.var_auto_speed.set(bool(t.get("auto_speed", False)))
        self.var_backlog_speed.set(bool(t.get("backlog_speed_enabled", True)))
        self.spn_backlog.delete(0, "end")
        self.spn_backlog.insert(0, str(int(t.get("backlog_threshold", 2))))
        self.spn_pending.delete(0, "end")
        self.spn_pending.insert(0, str(self.cfg["queue"].get("max_pending", 6)))
        self.spn_maxseg.delete(0, "end")
        self.spn_maxseg.insert(0, f"{float(self.cfg['asr'].get('max_segment_sec', 8.0)):.1f}")
        self.var_partial.set(bool(self.cfg["asr"].get("partial_enabled", True)))
        self.var_guard.set(bool(self.cfg["asr"].get("hallucination_guard", True)))
        self.var_speaker.set(bool(self.cfg.get("speaker", {}).get("enabled", True)))
        self.var_simul.set(bool(self.cfg.get("asr", {}).get("simul_mode", False)))
        self.var_speak.set(bool(t.get("enabled", True)))

        s = self.cfg.get("summary", {})
        self._set_sum_provider(self.cmb_sum_provider, s.get("provider", "llamacpp"))
        self.cmb_sum_model.set(str(s.get("model", "qwen2.5-7b-Q4_K_M.gguf")))
        self.var_sum_auto.set(bool(s.get("enabled", True)))

        self._sync_overlay_ui(self.cfg.get("overlay", {}))
        self._on_input_changed()

    @staticmethod
    def _set_lang(combo: ttk.Combobox, code: str) -> None:
        for c, n in LANG_CHOICES:
            if c == code:
                combo.set(f"{c}  ·  {n}")
                return
        combo.set(f"{LANG_CHOICES[0][0]}  ·  {LANG_CHOICES[0][1]}")

    @staticmethod
    def _get_lang(combo: ttk.Combobox) -> str:
        return combo.get().split("·")[0].strip() or "auto"

    @staticmethod
    def _set_sum_provider(combo: ttk.Combobox, code: str) -> None:
        for c, n in SUMMARY_PROVIDER_CHOICES:
            if c == code:
                combo.set(f"{c}  ·  {n}")
                return
        combo.set(f"{SUMMARY_PROVIDER_CHOICES[0][0]}  ·  {SUMMARY_PROVIDER_CHOICES[0][1]}")

    @staticmethod
    def _get_sum_provider(combo: ttk.Combobox) -> str:
        return combo.get().split("·")[0].strip() or "llamacpp"

    @staticmethod
    def _set_provider(combo: ttk.Combobox, code: str) -> None:
        for c, n in MT_PROVIDER_CHOICES:
            if c == code:
                combo.set(f"{c}  ·  {n}")
                return
        combo.set(f"{MT_PROVIDER_CHOICES[0][0]}  ·  {MT_PROVIDER_CHOICES[0][1]}")

    @staticmethod
    def _get_provider(combo: ttk.Combobox) -> str:
        return combo.get().split("·")[0].strip() or "ollama"

    def _collect_cfg(self) -> Dict[str, Any]:
        cfg = json.loads(json.dumps(self.cfg))  # deep copy
        dev_in = self._current_device(self.cmb_input)
        dev_out = self._current_device(self.cmb_output)

        cfg["audio"]["input_device_index"] = dev_in.index if dev_in else None
        cfg["audio"]["input_device_name"] = dev_in.name if dev_in else ""
        cfg["audio"]["output_device_index"] = dev_out.index if dev_out else None
        cfg["audio"]["output_device_name"] = dev_out.name if dev_out else ""

        cfg["asr"]["model"] = self.cmb_asr.get().strip() or "large-v3-turbo"
        provider = self._get_provider(self.cmb_provider)
        cfg["mt"]["provider"] = provider
        if provider == "ollama":
            cfg["mt"]["model"] = self.cmb_ollama.get().strip() or "hy-mt3:7b"
        elif provider == "llamacpp":
            # 模型 GGUF 路径由 mt.llamacpp_model 决定；界面输入框填的是当前主模型名（只读展示），不写回
            pass
        else:
            cfg["mt"]["cloud_model"] = self.cmb_ollama.get().strip()
        cfg["mt"]["source_lang"] = self._get_lang(self.cmb_src)
        cfg["mt"]["target_lang"] = self._get_lang(self.cmb_tgt)

        cfg["tts"]["engine"] = {n: c for c, n in TTS_ENGINE_CHOICES}.get(self.cmb_tts.get(), "auto")
        speed_txt = self.cmb_speed.get().strip().rstrip("x")
        try:
            cfg["tts"]["speed"] = max(0.5, min(4.0, float(speed_txt)))
        except Exception:
            cfg["tts"]["speed"] = 1.15
        cfg["tts"]["auto_speed"] = bool(self.var_auto_speed.get())
        cfg["tts"]["backlog_speed_enabled"] = bool(self.var_backlog_speed.get())
        try:
            cfg["tts"]["backlog_threshold"] = max(1, min(8, int(self.spn_backlog.get())))
        except Exception:
            cfg["tts"]["backlog_threshold"] = 2
        cfg["tts"]["enabled"] = bool(self.var_speak.get())

        try:
            cfg["queue"]["max_pending"] = max(1, min(10, int(self.spn_pending.get())))
        except Exception:
            cfg["queue"]["max_pending"] = 6
        try:
            cfg["asr"]["max_segment_sec"] = max(3.0, min(15.0, float(self.spn_maxseg.get())))
        except Exception:
            cfg["asr"]["max_segment_sec"] = 8.0
        cfg["asr"]["partial_enabled"] = bool(self.var_partial.get())
        cfg["asr"]["simul_mode"] = bool(self.var_simul.get())
        cfg["asr"]["hallucination_guard"] = bool(self.var_guard.get())
        cfg.setdefault("speaker", {})["enabled"] = bool(self.var_speaker.get())

        cfg.setdefault("summary", {})["provider"] = self._get_sum_provider(self.cmb_sum_provider)
        cfg.setdefault("summary", {})["model"] = self.cmb_sum_model.get().strip() or "qwen2.5-7b-Q4_K_M.gguf"
        cfg.setdefault("summary", {})["enabled"] = bool(self.var_sum_auto.get())

        # 浮层设置以浮层自身为准（它可能被拖动或右键改过）
        if self.overlay is not None:
            cfg["overlay"] = self.overlay.snapshot_cfg()
        else:
            cfg.setdefault("overlay", {})["enabled"] = False
        return cfg

    def _on_save_config(self) -> None:
        try:
            self.cfg = self._collect_cfg()
            save_config(self.cfg)
            self._log(f"配置已保存到 {CONFIG_PATH}", "ok")
        except Exception as exc:
            self._log(f"保存配置失败：{exc}", "error")

    def _on_open_cache(self) -> None:
        cache = Path(self.cfg.get("cache_dir") or (ROOT / "cache"))
        cache.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(cache))  # type: ignore[attr-defined]
        except Exception as exc:
            self._log(f"打开缓存目录失败：{exc}", "error")

    # ------------------------------------------------------------------
    # 桌面字幕浮层
    # ------------------------------------------------------------------
    def _ensure_overlay(self) -> od.DesktopOverlay:
        if self.overlay is None:
            self.overlay = od.DesktopOverlay(
                self, self.cfg.get("overlay", {}), on_change=self._on_overlay_changed
            )
        return self.overlay

    def _toggle_overlay(self) -> None:
        ov = self._ensure_overlay()
        if ov.visible:
            ov.hide()
            self._log("桌面字幕已隐藏")
        else:
            ov.show()
            self._log("桌面字幕已显示：拖动移动 · 滚轮调字号 · 右键更多设置")
        self._sync_overlay_button()

    def _on_overlay_clear(self) -> None:
        if self.overlay is not None:
            self.overlay.clear()

    def _on_overlay_changed(self, cfg: Dict[str, Any]) -> None:
        self.cfg["overlay"] = cfg
        self._sync_overlay_button()
        self._sync_overlay_ui(cfg)
        # 拖动和滑块会高频触发，防抖后再落盘
        if self._overlay_save_job is not None:
            try:
                self.after_cancel(self._overlay_save_job)
            except Exception:
                pass
        self._overlay_save_job = self.after(600, self._save_overlay_cfg)

    def _save_overlay_cfg(self) -> None:
        self._overlay_save_job = None
        try:
            save_config(self.cfg)
        except Exception:
            pass

    def _sync_overlay_button(self) -> None:
        visible = self.overlay is not None and self.overlay.visible
        self.btn_overlay.configure(text="🪟  桌面字幕 ✓" if visible else "🪟  桌面字幕")
        self.cfg.setdefault("overlay", {})["enabled"] = visible

    def _sync_overlay_ui(self, cfg: Dict[str, Any]) -> None:
        if self._overlay_syncing:
            return
        self._overlay_syncing = True
        try:
            op = int(round(float(cfg.get("opacity", 0.86)) * 100))
            top = int(round(float(cfg.get("text_opacity", 1.0)) * 100))
            # 用户正在拖滑块时不要去改滑块本身，否则会打架
            if time.time() - self._opacity_touch > 1.0:
                self.scl_opacity.set(op)
            if time.time() - self._text_opacity_touch > 1.0:
                self.scl_text_opacity.set(top)
            self.lbl_opacity.configure(text=f"{op}%")
            self.lbl_text_opacity.configure(text=f"{top}%")
            self.spn_font.set(int(cfg.get("font_size", 24)))
            self.spn_stroke.set(int(cfg.get("stroke_width", 2)))
            self.var_lock.set(bool(cfg.get("locked", True)))
            self.var_show_src.set(bool(cfg.get("show_source", True)))
        finally:
            self._overlay_syncing = False

    def _on_opacity_slide(self, value) -> None:
        if self._overlay_syncing or getattr(self, "lbl_opacity", None) is None:
            return
        try:
            v = float(value)
        except Exception:
            return
        self._opacity_touch = time.time()
        self.lbl_opacity.configure(text=f"{int(round(v))}%")
        if self.overlay is not None:
            self.overlay.set_opacity(v / 100.0)

    def _on_text_opacity_slide(self, value) -> None:
        if self._overlay_syncing or getattr(self, "lbl_text_opacity", None) is None:
            return
        try:
            v = float(value)
        except Exception:
            return
        self._text_opacity_touch = time.time()
        self.lbl_text_opacity.configure(text=f"{int(round(v))}%")
        if self.overlay is not None:
            self.overlay.set_text_opacity(v / 100.0)

    def _on_overlay_ui_changed(self) -> None:
        if self._overlay_syncing or self.overlay is None:
            return
        # 先把所有值一次性读出来，再统一应用。
        # 否则 set_font_size 触发的回写会把还没读到的控件覆盖掉。
        try:
            fs = int(float(self.spn_font.get()))
        except Exception:
            fs = int(self.overlay.cfg.get("font_size", 24))
        try:
            sw = int(float(self.spn_stroke.get()))
        except Exception:
            sw = int(self.overlay.cfg.get("stroke_width", 2))
        locked = bool(self.var_lock.get())
        show_src = bool(self.var_show_src.get())

        self._overlay_syncing = True
        try:
            self.overlay.set_font_size(fs)
            self.overlay.set_stroke(sw)
            self.overlay.set_locked(locked)
            self.overlay.set_show_source(show_src)
        finally:
            self._overlay_syncing = False
        self.cfg["overlay"] = self.overlay.snapshot_cfg()

    def _apply_speed_live(self) -> None:
        """运行中改语速 / 积压提速立即生效，不用停止再开始。"""
        try:
            v = max(0.5, min(4.0, float(self.cmb_speed.get().strip().rstrip("x"))))
        except Exception:
            return
        auto = bool(self.var_auto_speed.get())
        backlog_on = bool(self.var_backlog_speed.get())
        try:
            backlog_th = max(1, min(8, int(self.spn_backlog.get())))
        except Exception:
            backlog_th = 2
        # worker 持有的是 _collect_cfg() 的深拷贝，必须同步改它自己那份
        for target in (self.cfg, getattr(self.worker, "cfg", None)):
            if not isinstance(target, dict):
                continue
            tts = target.setdefault("tts", {})
            tts["speed"] = v
            tts["auto_speed"] = auto
            tts["backlog_speed_enabled"] = backlog_on
            tts["backlog_threshold"] = backlog_th
        if self._running:
            tail = " · 跟随原声" if auto else ""
            if backlog_on:
                tail += f" · 积压≥{backlog_th}句提速"
            self._log(f"TTS 语速已切换为 {v:.2f}x{tail}（下一句生效）")

    def _on_simul_toggle(self) -> None:
        """同传开关只在启动流水线时读取，运行中改动需要重开翻译。"""
        on = bool(self.var_simul.get())
        self.cfg.setdefault("asr", {})["simul_mode"] = on
        if self.worker is not None:
            self.worker.cfg.setdefault("asr", {})["simul_mode"] = on
        if self._running:
            self._log("同声传译开关已改，需「停止翻译」再「开始翻译」才生效", "warn")
        else:
            self._log(f"同声传译 {'已开启' if on else '已关闭'}")

    def _on_provider_changed(self) -> None:
        """翻译引擎切换：模型输入框随之切换到对应模型名。"""
        provider = self._get_provider(self.cmb_provider)
        m = self.cfg.get("mt", {})
        if provider == "ollama":
            self.cmb_ollama.set(str(m.get("model", "hy-mt3:7b")))
            self._log("翻译引擎：本地 Ollama（模型名填 Ollama 模型）")
        elif provider == "llamacpp":
            self.cmb_ollama.set(str(m.get("llamacpp_model", "models/llm/hy-mt3-7b-Q4_K_M.gguf")))
            self._log("翻译引擎：本地 llama.cpp（模型为 mt.llamacpp_model 指定的 GGUF，默认 models/llm 下）")
        else:
            self.cmb_ollama.set(str(m.get("cloud_model", "")))
            self._log(
                f"翻译引擎：{provider}（cloud_base_url / cloud_api_key 请在配置里填写）",
                "warn",
            )

    # -- 录制 -----------------------------------------------------------
    def _on_toggle_record(self) -> None:
        if self.recorder is not None and self.recorder.active:
            self._stop_record()
            return
        choice = self._ask_record_start()
        if choice is None:
            return
        if choice["mode"] == "now":
            self._start_record(history=[])
        else:
            idx = int(choice["index"])
            # 选中第 i 句 → 从第 i 句（含）开始录，前面的一并补进去
            self._start_record(history=list(self._history[: idx + 1]))

    def _ask_record_start(self) -> Optional[Dict[str, Any]]:
        """录制起点选择：可直接从下一句开始，也可指定已缓存里的某一句。

        返回 {"mode": "now"} 或 {"mode": "at", "index": i}；取消返回 None。
        """
        hist = list(self._history)
        dlg = tk.Toplevel(self)
        dlg.title("开始录制")
        dlg.configure(bg=C_BG)
        dlg.transient(self)
        dlg.resizable(False, True)

        box = ttk.Frame(dlg, padding=(18, 14))
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="选择录制起点", style="Panel.TLabel").pack(anchor="w")
        ttk.Label(
            box,
            text=f"已缓存 {len(hist)} 句字幕。可从下一句开始，也可指定某一句作为起点"
                 "（选中句之前的内容会一并写入）。",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(3, 10))

        lb_frame = ttk.Frame(box)
        lb_frame.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(lb_frame, orient="vertical")
        lb = tk.Listbox(
            lb_frame, height=13, width=84, yscrollcommand=sb.set,
            bg="#15171a", fg=C_TGT, selectbackground="#2b4a7a", selectforeground="#ffffff",
            relief="flat", borderwidth=0, activestyle="none",
            font=("Microsoft YaHei UI", 9), exportselection=False,
        )
        sb.configure(command=lb.yview)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        for h in hist:
            stamp = time.strftime("%H:%M:%S", time.localtime(float(h.get("ts") or 0)))
            spk = f"说话人{int(h['speaker'])} " if h.get("speaker") else ""
            src = (h.get("src") or "").replace("\n", " ")[:36]
            tgt = (h.get("tgt") or "").replace("\n", " ")[:28]
            lb.insert("end", f"[{stamp}] {spk}{src}  →  {tgt}")
        if hist:
            lb.see("end")

        choice: Dict[str, Any] = {"v": None}

        def pick_now() -> None:
            choice["v"] = {"mode": "now"}
            dlg.destroy()

        def pick_at() -> None:
            sel = lb.curselection()
            if not sel:
                messagebox.showwarning("录制", "请先在列表里选中一句。", parent=dlg)
                return
            choice["v"] = {"mode": "at", "index": int(sel[0])}
            dlg.destroy()

        row = ttk.Frame(box)
        row.pack(fill="x", pady=(10, 0))
        ttk.Button(row, text="从下一句开始", style="Accent.TButton",
                   command=pick_now).pack(side="left")
        btn_at = ttk.Button(row, text="从选中句开始", command=pick_at)
        btn_at.pack(side="left", padx=8)
        if not hist:
            btn_at.state(["disabled"])
        ttk.Button(row, text="取消", command=dlg.destroy).pack(side="right")

        lb.bind("<Double-Button-1>", lambda e: pick_at())
        dlg.bind("<Escape>", lambda e: dlg.destroy())
        dlg.update_idletasks()
        w, h = max(520, dlg.winfo_reqwidth()), dlg.winfo_reqheight()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - w) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - h) // 3)
        dlg.geometry(f"+{x}+{y}")
        dlg.grab_set()
        dlg.focus_set()
        self.wait_window(dlg)
        return choice["v"]

    def _start_record(self, history: Optional[List[Dict[str, Any]]] = None) -> None:
        rcfg = self.cfg.get("record", {}) or {}
        out_dir = Path(rcfg.get("dir") or (ROOT / "cache" / "records"))
        # 语言优先取界面当前选择（未保存也不会写错文件名）
        try:
            src = self.cmb_src.get().split("·")[0].strip()
            tgt = self.cmb_tgt.get().split("·")[0].strip()
        except Exception:
            src = str(self.cfg.get("mt", {}).get("source_lang", "auto"))
            tgt = str(self.cfg.get("mt", {}).get("target_lang", "zh"))
        r = rec.SessionRecorder(out_dir, src, tgt, want_srt=bool(rcfg.get("srt", True)))
        hist = list(history or [])
        try:
            path = r.start(hist, keep_max=int(rcfg.get("keep_max", 20)))
        except Exception as exc:
            messagebox.showerror("录制", f"无法创建录制文件：\n{exc}")
            return
        self.recorder = r
        self._last_record_path = path
        self._update_rec_button()
        self._log(f"开始录制 → {path.name}" + (f"（含前 {len(hist)} 句）" if hist else ""))

    def _stop_record(self, silent: bool = False) -> None:
        r = self.recorder
        self.recorder = None
        self._update_rec_button()
        if r is None:
            return
        try:
            path = r.stop()
        except Exception as exc:
            if not silent:
                messagebox.showerror("录制", f"保存失败：{exc}")
            return
        if path is None:
            return
        self._last_record_path = Path(path)
        self._log(f"录制已保存（{r.count} 句）→ {path}")
        if not silent:
            extra = f"\n字幕文件：{r.srt_path.name}" if r.srt_path is not None else ""
            messagebox.showinfo("录制完成", f"已保存 {r.count} 句\n\n{path}{extra}")
            # 录制停止后自动生成纪要（退出程序时的静默停止不生成）
            if self.cfg.get("summary", {}).get("enabled", True):
                self._generate_summary_async(record_path=self._last_record_path, count=r.count)

    def _update_rec_button(self) -> None:
        r = self.recorder
        try:
            if r is not None and r.active:
                self.btn_record.configure(text=f"⏹  停止录制 · {r.count} 句", style="Danger.TButton")
            else:
                self.btn_record.configure(text="⏺  录制", style="TButton")
        except Exception:
            pass

    def _on_open_glossary(self) -> None:
        """打开术语表文件；不存在就先按模板生成一份。"""
        p = Path(self.cfg.get("mt", {}).get("glossary") or (ROOT / "cache" / "glossary.json"))
        try:
            if not p.exists():
                from glossary import Glossary
                Glossary(p).load(create_if_missing=True)
            os.startfile(str(p))  # noqa: S606  (Windows 专用，本程序就是 Windows 客户端)
            self._log(f"已打开术语表：{p.name}")
        except Exception as exc:
            messagebox.showerror("术语表", f"打开失败：{exc}\n\n路径：{p}")

    def _on_export_record(self) -> None:
        """把录制文件另存到用户指定位置（TXT + 同名 SRT 一起）。"""
        src: Optional[Path] = self._last_record_path
        if src is None or not Path(src).exists():
            # 没有本次会话的录制记录，退回录制目录里最新的一份
            d = Path(self.cfg.get("record", {}).get("dir") or (ROOT / "cache" / "records"))
            cands = sorted(d.glob("*.txt")) if d.exists() else []
            if not cands:
                messagebox.showinfo("导出字幕", "还没有可导出的录制文件。\n先点「⏺ 录制」录一段。")
                return
            src = cands[-1]
        src = Path(src)

        target = filedialog.asksaveasfilename(
            title="导出字幕",
            defaultextension=".txt",
            initialfile=src.name,
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not target:
            return
        try:
            shutil.copy2(src, target)
            extra = ""
            srt = src.with_suffix(".srt")
            if srt.exists():
                srt_target = Path(target).with_suffix(".srt")
                shutil.copy2(srt, srt_target)
                extra = f"\n字幕文件：{srt_target.name}"
        except Exception as exc:
            messagebox.showerror("导出字幕", f"导出失败：{exc}")
            return
        self._log(f"字幕已导出 → {target}")
        messagebox.showinfo("导出完成", f"已导出：\n{target}{extra}")

    # ------------------------------------------------------------------
    # 会议纪要
    # ------------------------------------------------------------------
    def _make_summary_client(self) -> llm_client.LLMClient:
        scfg = dict(self.cfg.get("summary", {}) or {})
        translator = self.worker.translator if self.worker is not None else None
        return llm_client.LLMClient(scfg, translator=translator)

    def _summary_input(self, record_path: Optional[Path], count: int) -> tuple:
        """纪要输入：优先用录制 TXT 内容，否则回退到本会话字幕缓冲。"""
        meta: Dict[str, Any] = {"count": count}
        if record_path is not None and Path(record_path).exists():
            try:
                txt = Path(record_path).read_text(encoding="utf-8-sig", errors="replace")
                meta["file"] = Path(record_path).name
                return txt, meta
            except Exception:
                pass
        hist = list(self._history)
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

    def _on_generate_summary(self) -> None:
        """手动触发：生成会议纪要。"""
        try:
            if self.btn_summary.instate(["disabled"]):
                return
        except Exception:
            pass
        self._generate_summary_async(record_path=self._last_record_path, count=0)

    def _generate_summary_async(self, record_path: Optional[Path], count: int) -> None:
        if self._summary_running:
            self._log("已有纪要生成任务在进行中，本次跳过", "warn")
            return
        try:
            transcript, meta = self._summary_input(record_path, count)
        except Exception as exc:
            self._log(f"准备纪要输入失败：{exc}", "error")
            return
        if not (transcript or "").strip():
            self._log("没有可生成纪要的内容（先录制一段，或本会话已有字幕）", "warn")
            return

        self._summary_running = True
        self._log("正在生成会议纪要 …（后台进行，完成后自动打开）")
        try:
            self.btn_summary.configure(state="disabled")
        except Exception:
            pass

        def work() -> None:
            client = None
            try:
                client = self._make_summary_client()
                ok, msg = client.ping()
                if not ok:
                    self.after(0, lambda: self._on_summary_done(None, RuntimeError(msg)))
                    return
                md = summarizer.generate_summary(
                    client, transcript, meta=meta,
                    lang=str(self.cfg.get("summary", {}).get("lang", "zh")),
                    max_input_chars=int(self.cfg.get("summary", {}).get("max_input_chars", 16000)),
                )
                out_dir = Path(self.cfg.get("record", {}).get("dir") or (ROOT / "cache" / "records"))
                out_dir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d_%H%M%S")
                md_path = out_dir / f"{stamp}_纪要.md"
                summarizer.write_markdown(md, str(md_path))
                self.after(0, lambda: self._on_summary_done(md_path, None))
            except Exception as exc:
                self.after(0, lambda: self._on_summary_done(None, exc))
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass

        threading.Thread(target=work, name="summary", daemon=True).start()

    def _on_summary_done(self, md_path: Optional[Path], exc: Optional[BaseException]) -> None:
        self._summary_running = False
        try:
            self.btn_summary.configure(state="normal")
        except Exception:
            pass
        if exc is not None:
            self._log(f"生成会议纪要失败：{exc}", "error")
            messagebox.showerror("会议纪要", f"生成失败：\n{exc}")
            return
        self._log(f"会议纪要已生成 → {md_path}", "ok")
        try:
            os.startfile(str(md_path))
        except Exception:
            pass
        messagebox.showinfo("会议纪要", f"纪要已生成：\n{md_path}")

    def _on_refresh_models(self) -> None:
        def work() -> None:
            tr = pw.create_translator(self._collect_cfg()["mt"])
            if getattr(tr, "name", "") == "llamacpp":
                # llama.cpp 不需要为「列模型」而启动 server：直接返回已配置的 GGUF 别名
                models = tr.list_models()
                msg = (
                    f"llama.cpp 已配置模型：{', '.join(models)}"
                    if models
                    else "未找到 llama-server.exe 或 GGUF 模型文件（检查 mt.llamacpp_dir / llamacpp_model）"
                )
                self.after(0, lambda: self._apply_models(models, msg, bool(models)))
                return
            ok, msg = tr.ping()
            if not ok and getattr(tr, "name", "") != "cloud":
                # 只有本地 Ollama 需要尝试自动启动；云 API 直接如实报错
                self.after(0, lambda: self._log("Ollama 未运行，正在尝试自动启动 …", "warn"))
                ok, msg = tr.ensure_running(
                    wait=30.0, log=lambda m: self.after(0, lambda: self._log(m, "warn"))
                )
            models = tr.list_models() if ok else []
            self.after(0, lambda: self._apply_models(models, msg, ok))

        threading.Thread(target=work, daemon=True).start()

    def _apply_models(self, models: List[str], msg: str, ok: bool) -> None:
        if models:
            self.cmb_ollama["values"] = models
            cur = self.cmb_ollama.get().strip()
            if cur not in models:
                preferred = next((m for m in models if "qwen" in m.lower()), models[0])
                self.cmb_ollama.set(preferred)
            self._log(f"已获取翻译模型列表：{', '.join(models)}", "ok")
        else:
            self._log(msg, "warn" if not ok else "info")

    # ------------------------------------------------------------------
    # 启停
    # ------------------------------------------------------------------
    def _on_start(self) -> None:
        if self._running:
            return
        cfg = self._collect_cfg()
        dev_in = self._current_device(self.cmb_input)
        dev_out = self._current_device(self.cmb_output)

        if dev_in is None or dev_out is None:
            messagebox.showwarning("缺少设备", "请先选择原声输入设备与译文输出设备。")
            return
        if dev_in.index == dev_out.index:
            messagebox.showerror("路由错误", "输入与输出不能是同一个设备，否则必然产生回声。")
            return
        if dev_in.is_loopback:
            if not messagebox.askyesno(
                "回声风险",
                f"「{dev_in.name}」是回环/混音设备，会把译文播报再抓一遍，形成回声死循环。\n\n仍要继续吗？",
            ):
                return

        self.cfg = cfg
        try:
            save_config(cfg)
        except Exception:
            pass

        options = pw.PipelineOptions(
            input_device=dev_in.index,
            output_device=dev_out.index,
            input_name=dev_in.name,
            output_name=dev_out.name,
            speak=bool(self.var_speak.get()),
            source_lang=cfg["mt"]["source_lang"],
            target_lang=cfg["mt"]["target_lang"],
            asr_model=cfg["asr"]["model"],
            asr_device=cfg["asr"].get("device", "cuda"),
            asr_compute=cfg["asr"].get("compute_type", "int8_float16"),
            ollama_model=cfg["mt"]["model"],
            tts_speed=cfg["tts"]["speed"],
            max_pending=cfg["queue"]["max_pending"],
        )

        self.bus = pw.EventBus()
        self.worker = pw.PipelineWorker(cfg, options, self.bus)

        self._running = True
        self._paused = False
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_pause.configure(state="normal", text="⏸  暂停")
        self.btn_refresh.configure(state="disabled")
        self._set_status("监听中")
        self._log("=" * 72)
        self._log("开始翻译 …")

        def run() -> None:
            try:
                self.worker.start()
            except Exception as exc:
                self.bus.put(pw.ev_log(f"启动失败：{exc}", "error"))
                self.bus.put(pw.ev_status("错误"))
            finally:
                self.after(0, self._on_worker_exit)

        self._worker_thread = threading.Thread(target=run, name="pipeline", daemon=True)
        self._worker_thread.start()

    def _on_pause(self) -> None:
        """暂停 / 继续。只停采集与播报，模型不卸载，恢复瞬时生效。"""
        if not self._running or self.worker is None:
            return
        if self._paused:
            self.worker.resume()
            self._paused = False
            self.btn_pause.configure(text="⏸  暂停")
            self._set_status("监听中")
        else:
            self.worker.pause()
            self._paused = True
            self.btn_pause.configure(text="▶  继续")
            self._set_status("已暂停")

    def _on_stop(self) -> None:
        if not self._running or self.worker is None:
            return
        self._log("正在停止 …")
        self.btn_stop.configure(state="disabled")
        self.btn_pause.configure(state="disabled")
        self._paused = False
        self.worker.stop()

    def _on_worker_exit(self) -> None:
        self._running = False
        self._paused = False
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_pause.configure(state="disabled", text="⏸  暂停")
        self.btn_refresh.configure(state="normal")
        self._set_status("空闲")

    # ------------------------------------------------------------------
    # 托盘图标
    # ------------------------------------------------------------------
    def _start_tray(self) -> None:
        if not tray_icon.available():
            self._log("未安装 pystray/Pillow，托盘不可用（关闭窗口将直接退出）", "warn")
            return
        self.tray = tray_icon.TrayIcon(self._tray_q)
        self._tray_ok = self.tray.start()
        if self._tray_ok:
            self._log("托盘图标已启用：关闭窗口会缩到托盘，翻译在后台继续运行", "ok")
        else:
            self._log("托盘图标启动失败，关闭窗口将直接退出", "warn")

    def _drain_tray(self) -> None:
        """把托盘线程投递的命令在主线程里执行。"""
        while True:
            try:
                cmd = self._tray_q.get_nowait()
            except queue.Empty:
                return
            try:
                self._handle_tray_cmd(cmd)
            except Exception as exc:
                pw.write_log_file(f"托盘命令异常 {cmd}: {exc}", "error")

    def _handle_tray_cmd(self, cmd: str) -> None:
        if cmd == "show":
            self._show_from_tray()
        elif cmd == "hide":
            self._hide_to_tray()
        elif cmd == "toggle_run":
            if self._running:
                self._on_stop()
            else:
                self._show_from_tray()
                self._on_start()
        elif cmd == "toggle_overlay":
            self._toggle_overlay()
        elif cmd == "quit":
            self._quit_app()

    def _hide_to_tray(self) -> None:
        self.withdraw()
        if self.tray is not None:
            self.tray.notify("已最小化到托盘，翻译在后台继续运行。双击图标恢复窗口。")
        self._log("窗口已隐藏到托盘，后台继续运行")

    def _show_from_tray(self) -> None:
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def _quit_app(self) -> None:
        """非阻塞退出：先让流水线收尾，收完再销毁窗口。

        不能在主线程里 join 工作线程 —— 那会把 Tk 事件循环卡死，
        窗口销毁后工作线程还在推事件，就会刷一堆 invalid command name。
        """
        if self._quitting:
            return
        self._quitting = True
        # 先收尾录制文件，避免句柄悬空导致内容缺失
        if self.recorder is not None and self.recorder.active:
            self._stop_record(silent=True)
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        if self._running and self.worker is not None:
            self.worker.stop()
            self._log("正在退出，等待流水线收尾 …")
            self.after(80, lambda: self._wait_quit(0))
            return
        self._finish_quit()

    def _wait_quit(self, n: int) -> None:
        alive = self._worker_thread is not None and self._worker_thread.is_alive()
        if not alive or n > 75:      # 最多等约 6 秒
            self._finish_quit()
        else:
            self.after(80, lambda: self._wait_quit(n + 1))

    def _finish_quit(self) -> None:
        self._log("客户端退出")
        try:
            self.destroy()
        except Exception:
            pass

    def _on_close(self) -> None:
        # 托盘可用时，关闭 = 缩到托盘继续跑（退出走托盘菜单）
        if self._tray_ok and self.cfg.get("ui", {}).get("close_to_tray", True):
            self._hide_to_tray()
            return
        if self._running and self.worker is not None:
            if not messagebox.askyesno("退出", "翻译仍在运行，确定退出吗？"):
                return
        self._quit_app()

    # ------------------------------------------------------------------
    # 事件轮询
    # ------------------------------------------------------------------
    def _poll_events(self) -> None:
        """把后台事件搬到界面上。

        重挂 after 必须放在 finally：以前它写在方法末尾，只要任何一个事件处理抛异常，
        整条轮询链就永久断掉 —— 界面冻住不动，但后台流水线还在正常跑，日志也照常写，
        表现出来就是「突然不翻译了」。现在单条事件失败只丢那一条。
        """
        if self._quitting:
            return
        try:
            self._drain_tray()
            if self.bus is not None:
                for ev in self.bus.drain():
                    try:
                        self._handle_event(ev)
                    except Exception as exc:
                        pw.write_log_file(
                            f"界面事件处理异常：{type(exc).__name__}: {exc}", "error"
                        )
                        try:
                            self._log(f"界面渲染异常（已跳过该条）：{exc}", "warn", to_file=False)
                        except Exception:
                            pass
            self._pulse += 1
            if self._pulse % 6 == 0 and self._status == "监听中":
                self.lbl_status.configure(text="●  监听中")
        except Exception as exc:
            pw.write_log_file(f"事件轮询异常：{type(exc).__name__}: {exc}", "error")
        finally:
            if not self._quitting:
                self.after(120, self._poll_events)

    def _handle_event(self, ev: Dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "status":
            self._set_status(ev.get("state", "空闲"))
        elif t == "log":
            self._log(ev.get("msg", ""), ev.get("level", "info"), to_file=False)
        elif t == "subtitle":
            if ev.get("partial"):
                self._append_partial(ev)
            else:
                self._append_subtitle(ev)
        elif t == "partial_clear":
            self._clear_partial()

    def _set_status(self, state: str) -> None:
        self._status = state
        # 退出过程中后台线程仍可能推状态事件，此时控件已销毁会抛 TclError
        if not self._ui_alive():
            return
        color = {
            "空闲": C_FG_DIM,
            "模型加载中": C_WARN,
            "监听中": C_OK,
            "翻译播报中": C_ACCENT,
            "错误": C_ERR,
        }.get(state, C_FG)
        self.lbl_status.configure(text=f"●  {state}", foreground=color)

    def _ui_alive(self) -> bool:
        """窗口是否还能安全操作控件。销毁后 Tk 会抛 invalid command name。"""
        try:
            return bool(self.winfo_exists())
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 文本追加
    # ------------------------------------------------------------------
    def _trim_subtitle(self, keep_lines: int = 2000) -> None:
        """字幕区只保留最近 N 行。

        Tkinter 的 Text.insert / see("end") 都是 O(行数)，长跑几小时后
        几千行会让界面明显变卡。日志区早有 1000 行裁剪，字幕区之前漏了。

        disabled 状态下 delete 会被静默拒绝，所以这里自己临时切 normal，
        不依赖调用方是否已经切过状态。
        """
        try:
            total = int(self.txt_sub.index("end-1c").split(".")[0])
            if total <= keep_lines:
                return
            was_disabled = str(self.txt_sub.cget("state")) == "disabled"
            if was_disabled:
                self.txt_sub.configure(state="normal")
            # +1 抵消 Text 末尾隐含的换行行，保证裁完正好 keep_lines 行
            self.txt_sub.delete("1.0", f"{total - keep_lines + 1}.0")
            if was_disabled:
                self.txt_sub.configure(state="disabled")
        except Exception:
            pass

    def _append_subtitle(self, ev: Dict[str, Any]) -> None:
        src = (ev.get("src") or "").strip()
        tgt = (ev.get("tgt") or "").strip()
        if not src and not tgt:
            return

        self._clear_partial()

        lang = ev.get("lang", "")
        timing = (
            f"ASR {ev.get('asr_ms', 0):.0f}ms · MT {ev.get('mt_ms', 0):.0f}ms"
            f" · 端到端 {ev.get('total_ms', 0):.0f}ms"
        )
        seg_info = ""
        if ev.get("seg_total", 1) > 1:
            seg_info = f" · {ev.get('seg_index')}/{ev.get('seg_total')}句"
        tag = "warn" if ev.get("failed") else "tgt"

        spk = ev.get("speaker")
        spk_txt = f"说话人{int(spk)}  " if spk else ""

        # 同传片段：紧凑显示，不刷耗时行，避免一句被拆成好几屏
        if ev.get("simul"):
            self.txt_sub.configure(state="normal")
            self.txt_sub.insert("end", f"[{lang}·同传] {spk_txt}", "meta")
            self.txt_sub.insert("end", f"{src}\n", "src")
            self.txt_sub.insert("end", f"{tgt}\n\n", tag)
            self._trim_subtitle()
            self.txt_sub.configure(state="disabled")
            self.txt_sub.see("end")
            if self.overlay is not None and self.overlay.visible:
                self.overlay.push_final(src, tgt, speaker=int(spk) if spk else 0)
            self._record_line(src, tgt, int(spk) if spk else 0)
            return

        self.txt_sub.configure(state="normal")
        self.txt_sub.insert("end", f"[{lang}] {spk_txt}", "meta")
        self.txt_sub.insert("end", f"{src}\n", "src")
        self.txt_sub.insert("end", f"{tgt}\n", tag)
        self.txt_sub.insert("end", f"        {timing}{seg_info}\n\n", "meta")
        self._trim_subtitle()
        self.txt_sub.configure(state="disabled")
        self.txt_sub.see("end")

        if self.overlay is not None and self.overlay.visible:
            self.overlay.push_final(src, tgt, speaker=int(spk) if spk else 0)

        self._record_line(src, tgt, int(spk) if spk else 0)

    def _record_line(self, src: str, tgt: str, spk: int) -> None:
        """历史缓冲 + 录制落盘（正常字幕与同传片段共用）。"""
        ts = time.time()
        self._history.append({"src": src, "tgt": tgt, "speaker": spk, "ts": ts})
        if len(self._history) > self._history_max:
            del self._history[: len(self._history) - self._history_max]
        if self.recorder is not None and self.recorder.active:
            try:
                self.recorder.add({"src": src, "tgt": tgt, "speaker": spk}, ts=ts)
                self._update_rec_button()
            except Exception as exc:
                self._log(f"录制写入失败：{exc}", "error")
                self._stop_record(silent=True)

    # -- 实时预览（边说边出原文）---------------------------------------
    def _append_partial(self, ev: Dict[str, Any]) -> None:
        src = (ev.get("src") or "").strip()
        if not src:
            return
        self._clear_partial()
        self.txt_sub.configure(state="normal")
        prev = self.txt_sub.get("end-2c", "end-1c")
        prefix = "" if prev == "\n" else "\n"
        start = self.txt_sub.index("end-1c")
        self.txt_sub.insert(start, f"{prefix}[{ev.get('lang', '')} · 实时] {src}\n")
        self.txt_sub.tag_add("preview", start, "end-1c")
        self.txt_sub.configure(state="disabled")
        self.txt_sub.see("end")

        if self.overlay is not None and self.overlay.visible:
            self.overlay.push_partial(src)

    def _clear_partial(self) -> None:
        ranges = self.txt_sub.tag_ranges("preview")
        if not ranges:
            return
        self.txt_sub.configure(state="normal")
        # 倒序删除，避免前面的删除让后面的索引失效
        for i in range(len(ranges) - 2, -1, -2):
            try:
                self.txt_sub.delete(ranges[i], ranges[i + 1])
            except Exception:
                pass
        self.txt_sub.tag_remove("preview", "1.0", "end")
        self.txt_sub.configure(state="disabled")

    def _log(self, msg: str, level: str = "info", to_file: bool = True) -> None:
        if not msg:
            return
        # 界面来源的消息自己落盘；流水线经事件总线过来的消息已在 worker 侧写过，避免重复
        if to_file:
            pw.write_log_file(msg, level)
        # 先落盘再判断窗口：退出路径上仍可能有事件排队，控件销毁后 configure 会抛 TclError
        if not self._ui_alive():
            return
        ts = time.strftime("%H:%M:%S")
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{ts}] {msg}\n", level)
        # 限制日志长度，避免长时间运行占用内存
        lines = int(self.txt_log.index("end-1c").split(".")[0])
        if lines > 1200:
            self.txt_log.delete("1.0", f"{lines - 1000}.0")
        self.txt_log.configure(state="disabled")
        self.txt_log.see("end")


_INSTANCE_MUTEX = None


def _install_crash_handlers() -> None:
    """把主线程 / 子线程的未捕获异常都记进日志，并弹窗告知。

    用 pythonw 启动时没有控制台，不加这个的话崩溃就是「窗口一闪没了」，
    用户完全不知道发生了什么。
    """
    def _report(exc_type, exc, tb) -> None:
        import traceback

        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            pw.write_log_file("未捕获异常：\n" + text, "error")
        except Exception:
            pass
        try:
            messagebox.showerror(
                "客户端异常",
                f"{exc_type.__name__}: {exc}\n\n完整信息已写入日志：\n{pw.log_file_path()}",
            )
        except Exception:
            pass

    sys.excepthook = _report
    try:
        threading.excepthook = lambda args: _report(  # type: ignore[assignment]
            args.exc_type, args.exc_value, args.exc_traceback
        )
    except Exception:
        pass


def _acquire_single_instance():
    """用命名互斥体做单实例保护。

    返回句柄表示拿到锁；返回 None 表示已有实例在跑；
    返回 "ok" 表示当前环境无法判断（放行，不阻塞使用）。
    """
    global _INSTANCE_MUTEX
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Global\\rt_voice_translator_mutex")
        if not handle:
            return "ok"
        if kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
            return None
        _INSTANCE_MUTEX = handle
        return handle
    except Exception:
        return "ok"


def main() -> int:
    if os.name != "nt":
        print("该客户端面向 Windows。")

    _install_crash_handlers()

    # 单实例保护：缩到托盘后用户很容易忘记它还在跑，再开一次就会出现两条流水线
    guard = _acquire_single_instance()
    if guard is None:
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo(
                "客户端已在运行",
                "实时语音翻译客户端已经在运行了。\n\n"
                "如果窗口看不到，请点任务栏右下角的「^」展开折叠图标，\n"
                "找到深底蓝色声波图标，双击即可恢复窗口。",
            )
            root.destroy()
        except Exception:
            pass
        return 0

    smoke_ms = 0
    if "--smoke" in sys.argv:
        idx = sys.argv.index("--smoke")
        smoke_ms = int(sys.argv[idx + 1]) if len(sys.argv) > idx + 1 else 3000

    try:
        app = TranslatorApp()
    except Exception as exc:
        import traceback

        traceback.print_exc()
        try:
            messagebox.showerror("启动失败", str(exc))
        except Exception:
            pass
        return 1

    if smoke_ms > 0:
        def _done() -> None:
            print("SMOKE_OK 界面构建与首帧渲染通过")
            app.destroy()

        app.after(smoke_ms, _done)

    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
