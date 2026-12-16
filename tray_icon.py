# -*- coding: utf-8 -*-
"""
tray_icon.py —— 任务栏托盘图标

让客户端可以「关闭窗口但不退出」，在后台继续翻译。

线程模型
--------
pystray 的 `icon.run()` 会独占一个线程跑 Win32 消息循环，菜单回调也在那个线程里执行。
Tk 不是线程安全的，所以这里**不在回调里碰任何 Tk 对象**：
只往一个 queue 里塞命令字符串，由 Tk 主线程的轮询循环取出来执行。
"""

from __future__ import annotations

import queue
import threading
from typing import Optional

try:
    import pystray
    from PIL import Image, ImageDraw
    _AVAILABLE = True
except Exception:  # 依赖缺失时静默降级，不影响主程序
    pystray = None  # type: ignore
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore
    _AVAILABLE = False

APP_TITLE = "实时语音翻译客户端"


def available() -> bool:
    return _AVAILABLE


def _make_image(size: int = 64):
    """画一个深底 + 三条声波柱的图标，不依赖字体文件。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, size - 3, size - 3], radius=14, fill=(28, 34, 46, 255))
    bars = [(0.34, 0.42), (0.46, 0.72), (0.58, 0.52)]
    for i, (cy, h) in enumerate(bars):
        x = 16 + i * 11
        top = int(size * (cy - h / 2))
        bot = int(size * (cy + h / 2))
        d.rounded_rectangle([x, top, x + 6, bot], radius=3, fill=(76, 154, 255, 255))
    return img


class TrayIcon:
    """托盘图标。命令通过 cmd_queue 交给 Tk 主线程执行。"""

    def __init__(self, cmd_queue: "queue.Queue[str]") -> None:
        self.cmd_queue = cmd_queue
        self._icon: Optional["pystray.Icon"] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()

    # -- 命令投递（在 pystray 线程里调用，绝不能碰 Tk）------------------
    def _send(self, cmd: str) -> None:
        try:
            self.cmd_queue.put_nowait(cmd)
        except Exception:
            pass

    def _build_menu(self):
        return pystray.Menu(
            pystray.MenuItem("显示主窗口", lambda: self._send("show"), default=True),
            pystray.MenuItem("隐藏到托盘", lambda: self._send("hide")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("开始 / 停止翻译", lambda: self._send("toggle_run")),
            pystray.MenuItem("桌面字幕 显示 / 隐藏", lambda: self._send("toggle_overlay")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出程序", lambda: self._send("quit")),
        )

    # -- 生命周期 -------------------------------------------------------
    def start(self) -> bool:
        if not _AVAILABLE:
            return False
        try:
            self._icon = pystray.Icon(
                "rt_voice_translator",
                icon=_make_image(),
                title=APP_TITLE,
                menu=self._build_menu(),
            )
            self._thread = threading.Thread(target=self._run, name="tray", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=3.0)
            return True
        except Exception:
            self._icon = None
            return False

    def _run(self) -> None:
        try:
            self._ready.set()
            self._icon.run()
        except Exception:
            pass

    def notify(self, message: str, title: str = APP_TITLE) -> None:
        """弹一条气泡提示（隐藏到托盘时告诉用户程序还在跑）。"""
        if self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:
            pass

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
