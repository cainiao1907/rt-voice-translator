# -*- coding: utf-8 -*-
"""
desktop_overlay.py —— 桌面字幕浮层（类桌面歌词）

两个窗口叠出来的效果
--------------------
Tk 的 `-alpha` 是整窗统一透明度，单窗口做不到「背景半透明 + 文字不透明」，
所以拆成两层：

    ┌───────────────┐
    │  文字层 fg     │  -transparentcolor 键控掉底色 + -alpha 控制文字透明度
    ├───────────────┤
    │  背景层 bg     │  纯色窗口 + -alpha 控制背景透明度（始终鼠标穿透）
    └───────────────┘

文字用 Canvas 绘制（不是 Text），因为 Tk 字体不支持描边，
只能把同一段文字按 8 邻域偏移画多遍来模拟描边 —— 白底/浅色画面上才看得清。

鼠标穿透
--------
「固定」= 置顶 + 锁定位置 + **鼠标穿透**（WS_EX_TRANSPARENT）。
穿透后窗口收不到鼠标事件，右键菜单也会失效 —— 解锁请用客户端上的「固定」勾选框。
"""

from __future__ import annotations

import ctypes
import re
import tkinter as tk
import tkinter.font as tkfont
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_BG = "#0b0d10"
DEFAULT_FG = "#ffffff"
DEFAULT_SRC = "#9aa3ae"
DEFAULT_STROKE = "#000000"
FONT_FAMILY = "Microsoft YaHei UI"

# 键控色：一个几乎不会出现在文字抗锯齿里的极暗色
CHROMA_KEY = "#010203"

MIN_OPACITY = 0.05
MAX_OPACITY = 1.0
MIN_FONT = 12
MAX_FONT = 72
MIN_WIDTH = 320
MAX_WIDTH = 2200
MAX_HEIGHT = 900

HMARGIN = 26
VMARGIN = 12

# --- Win32 ---------------------------------------------------------------
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080


def _hwnd_of(win: tk.Misc) -> int:
    """拿到 Tk 窗口对应的真实顶层 HWND（Tk 会套一层 wrapper）。"""
    try:
        hwnd = win.winfo_id()
        parent = ctypes.windll.user32.GetParent(hwnd)
        return parent or hwnd
    except Exception:
        return 0


def set_click_through(win: tk.Misc, enabled: bool) -> bool:
    """开关鼠标穿透（WS_EX_TRANSPARENT）。返回是否设置成功。"""
    hwnd = _hwnd_of(win)
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        if enabled:
            style |= _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW
        else:
            style &= ~_WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)
        # 让新的扩展样式立即生效
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0004 | 0x0010)
        return True
    except Exception:
        return False


_CJK_START = 0x2E80


def _chunks(text: str) -> List[str]:
    """切成可换行的最小单元：CJK 逐字、拉丁按词、空白单独成块。"""
    out: List[str] = []
    buf = ""
    for ch in text:
        if ch.isspace():
            if buf:
                out.append(buf)
                buf = ""
            out.append(" ")
        elif ord(ch) >= _CJK_START:
            if buf:
                out.append(buf)
                buf = ""
            out.append(ch)
        else:
            buf += ch
    if buf:
        out.append(buf)
    return out


def _wrap(text: str, font: tkfont.Font, max_width: int) -> List[str]:
    """按像素宽度贪心折行，中英文混排都能正确断。"""
    if not text:
        return []
    if font.measure(text) <= max_width:
        return [text]
    lines: List[str] = []
    cur = ""
    for piece in _chunks(text):
        trial = cur + piece
        if not cur or font.measure(trial) <= max_width:
            cur = trial
        else:
            lines.append(cur.rstrip())
            cur = "" if piece == " " else piece
    if cur.strip():
        lines.append(cur.rstrip())
    return lines or [text]


class DesktopOverlay:
    """对外接口：show / hide / visible / push_* / set_* / snapshot_cfg / destroy。"""

    def __init__(
        self,
        master: tk.Misc,
        cfg: Dict[str, Any],
        on_change: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.master = master
        self.cfg: Dict[str, Any] = dict(cfg or {})
        self.on_change = on_change

        self._entries: List[Dict[str, Any]] = []
        self._locked = bool(self.cfg.get("locked", True))
        self._shown = False
        self._drag_origin: Optional[tuple] = None
        self._win_origin: Optional[tuple] = None
        self._font_cache: Dict[Tuple[int, str], tkfont.Font] = {}

        self.bg = tk.Toplevel(master)
        self.fg = tk.Toplevel(master)
        self._build_windows()
        self._apply_style()
        self._apply_geometry()
        self._render()

    # ------------------------------------------------------------------
    # 窗口搭建
    # ------------------------------------------------------------------
    def _build_windows(self) -> None:
        for w in (self.bg, self.fg):
            w.overrideredirect(True)
            w.withdraw()

        # --- 背景层 ---
        self.bg.configure(bg=self.cfg.get("bg", DEFAULT_BG))
        self.bg.attributes("-topmost", True)
        try:
            self.bg.attributes("-alpha", float(self.cfg.get("opacity", 0.86)))
        except Exception:
            pass

        # --- 文字层 ---
        self.fg.configure(bg=CHROMA_KEY)
        self.fg.attributes("-topmost", True)
        try:
            self.fg.attributes("-transparentcolor", CHROMA_KEY)
        except Exception:
            pass
        try:
            self.fg.attributes("-alpha", float(self.cfg.get("text_opacity", 1.0)))
        except Exception:
            pass

        self.canvas = tk.Canvas(
            self.fg, bg=CHROMA_KEY, highlightthickness=0, bd=0, takefocus=0
        )
        self.canvas.pack(fill="both", expand=True)

        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_menu)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Double-Button-1>", lambda e: self.clear())

        self._build_menu()

    # ------------------------------------------------------------------
    # 字体
    # ------------------------------------------------------------------
    def _font(self, size: int, weight: str = "normal", slant: str = "roman") -> tkfont.Font:
        key = (size, f"{weight}-{slant}")
        f = self._font_cache.get(key)
        if f is None:
            f = tkfont.Font(family=FONT_FAMILY, size=size, weight=weight, slant=slant)
            self._font_cache[key] = f
        return f

    def _font_size(self) -> int:
        return int(self.cfg.get("font_size", 24))

    def _apply_style(self) -> None:
        try:
            self.bg.configure(bg=self.cfg.get("bg", DEFAULT_BG))
        except Exception:
            pass
        try:
            self.bg.attributes("-alpha", float(self.cfg.get("opacity", 0.86)))
        except Exception:
            pass
        try:
            self.fg.attributes("-alpha", float(self.cfg.get("text_opacity", 1.0)))
        except Exception:
            pass
        self._apply_geometry()
        self._render()

    def _apply_geometry(self) -> None:
        w = max(MIN_WIDTH, min(MAX_WIDTH, int(self.cfg.get("width", 1000))))
        h = max(70, int(self.cfg.get("height", 200)))
        x = self.cfg.get("x")
        y = self.cfg.get("y")
        if x is None:  # 首次显示：水平居中、贴近屏幕下方（避开任务栏），像桌面歌词
            x = max(0, (self.bg.winfo_screenwidth() - w) // 2)
            self.cfg["x"] = x
        if y is None:
            y = max(60, self.bg.winfo_screenheight() - h - 140)
            self.cfg["y"] = y
        geo = f"{w}x{h}+{int(x)}+{int(y)}"
        for win in (self.bg, self.fg):
            try:
                win.geometry(geo)
            except Exception:
                pass

    def _apply_topmost(self) -> None:
        top = bool(self.cfg.get("locked", True))
        for win in (self.bg, self.fg):
            try:
                win.attributes("-topmost", top)
            except Exception:
                pass
        try:
            self.fg.lift(self.bg)   # 文字层永远压在背景层之上
        except Exception:
            pass

    def _apply_click_through(self) -> None:
        """固定时两层都穿透；解锁时文字层可接收鼠标（用于拖动/右键）。"""
        locked = bool(self.cfg.get("locked", True))
        set_click_through(self.bg, True)      # 背景层永远穿透，它只是块颜色
        set_click_through(self.fg, locked)

    # ------------------------------------------------------------------
    # 内容
    # ------------------------------------------------------------------
    def push_partial(self, src: str) -> None:
        src = (src or "").strip()
        if not src:
            return
        if self._entries and self._entries[-1].get("partial"):
            self._entries[-1]["src"] = src
        else:
            self._entries.append({"src": src, "tgt": "", "partial": True})
        self._trim()
        self._render()

    def push_final(self, src: str, tgt: str, speaker: int = 0) -> None:
        src = (src or "").strip()
        tgt = (tgt or "").strip()
        if not src and not tgt:
            return
        entry = {"src": src, "tgt": tgt, "partial": False, "speaker": int(speaker)}
        if self._entries and self._entries[-1].get("partial"):
            self._entries[-1] = entry
        else:
            self._entries.append(entry)
        self._trim()
        self._render()

    def clear(self) -> None:
        self._entries.clear()
        self._render()

    def _trim(self) -> None:
        keep = max(1, int(self.cfg.get("max_lines", 2)))
        if len(self._entries) > keep:
            self._entries = self._entries[-keep:]

    # ------------------------------------------------------------------
    # 排版与绘制
    # ------------------------------------------------------------------
    def _win_w(self) -> int:
        return max(MIN_WIDTH, min(MAX_WIDTH, int(self.cfg.get("width", 1000))))

    def _layout(self) -> Tuple[List[Tuple[str, tkfont.Font, str]], int]:
        """返回 (行列表, 内容总高度)。行 = (文本, 字体, 颜色)。"""
        show_src = bool(self.cfg.get("show_source", True))
        size = self._font_size()
        f_src = self._font(max(9, int(size * 0.55)))
        f_tgt = self._font(size, weight="bold")
        f_par = self._font(max(9, int(size * 0.55)), slant="italic")

        max_w = max(80, self._win_w() - 2 * HMARGIN)
        col_src = self.cfg.get("fg_src", DEFAULT_SRC)
        col_tgt = self.cfg.get("fg", DEFAULT_FG)

        lines: List[Tuple[str, tkfont.Font, str]] = []
        for e in self._entries:
            if show_src and e.get("src"):
                tag = f"[说话人{int(e.get('speaker') or 0)}] " if e.get("speaker") else ""
                for ln in _wrap(tag + e["src"], f_src, max_w):
                    lines.append((ln, f_src, col_src))
            if e.get("tgt"):
                for ln in _wrap(e["tgt"], f_tgt, max_w):
                    lines.append((ln, f_tgt, col_tgt))
            elif e.get("partial"):
                lines.append(("…", f_par, col_src))

        # 超过最大高度时从头丢行，保证最新的内容一定完整可见
        def total(ls):
            return sum(int(f.metrics("linespace")) for _, f, _ in ls) + 2 * VMARGIN

        while len(lines) > 1 and total(lines) > MAX_HEIGHT:
            lines.pop(0)
        return lines, total(lines)

    def _draw_line(self, cx: int, y: int, text: str, font: tkfont.Font, fill: str) -> None:
        sw = int(self.cfg.get("stroke_width", 2))
        col = self.cfg.get("stroke_color", DEFAULT_STROKE)
        if sw > 0 and col and col.lower() != fill.lower():
            # 用邻域偏移模拟描边；圆形采样避免方角
            for dx in range(-sw, sw + 1):
                for dy in range(-sw, sw + 1):
                    if dx == 0 and dy == 0:
                        continue
                    if dx * dx + dy * dy > sw * sw + sw:
                        continue
                    self.canvas.create_text(
                        cx + dx, y + dy, text=text, font=font, fill=col, anchor="n"
                    )
        self.canvas.create_text(cx, y, text=text, font=font, fill=fill, anchor="n")

    def _render(self) -> None:
        try:
            self.canvas.delete("all")
        except Exception:
            return
        lines, need_h = self._layout()

        if self.cfg.get("auto_height", True) and self._shown:
            new_h = max(70, min(MAX_HEIGHT, need_h))
            if abs(new_h - int(self.cfg.get("height", 0))) > 3:
                self.cfg["height"] = new_h
                self._apply_geometry()

        cx = self._win_w() // 2
        y = VMARGIN
        for text, font, fill in lines:
            self._draw_line(cx, y, text, font, fill)
            y += int(font.metrics("linespace"))

    # ------------------------------------------------------------------
    # 交互
    # ------------------------------------------------------------------
    def _on_press(self, event: "tk.Event") -> None:
        if self._locked:
            return
        self._drag_origin = (event.x_root, event.y_root)
        self._win_origin = (self.fg.winfo_x(), self.fg.winfo_y())

    def _on_drag(self, event: "tk.Event") -> None:
        if self._locked or not self._drag_origin or not self._win_origin:
            return
        dx = event.x_root - self._drag_origin[0]
        dy = event.y_root - self._drag_origin[1]
        geo = f"+{self._win_origin[0] + dx}+{self._win_origin[1] + dy}"
        for win in (self.bg, self.fg):
            try:
                win.geometry(geo)
            except Exception:
                pass

    def _on_release(self, event: "tk.Event") -> None:
        if self._locked or not self._drag_origin:
            return
        self.cfg["x"] = self.fg.winfo_x()
        self.cfg["y"] = self.fg.winfo_y()
        self._drag_origin = None
        self._win_origin = None
        self._notify()

    def _on_wheel(self, event: "tk.Event") -> str:
        self.adjust_font(2 if event.delta > 0 else -2)
        return "break"

    # ------------------------------------------------------------------
    # 设置项
    # ------------------------------------------------------------------
    def set_opacity(self, value: float) -> None:
        """背景透明度。"""
        self.cfg["opacity"] = max(MIN_OPACITY, min(MAX_OPACITY, float(value)))
        try:
            self.bg.attributes("-alpha", self.cfg["opacity"])
        except Exception:
            pass
        self._notify()

    def set_text_opacity(self, value: float) -> None:
        """文字透明度。"""
        self.cfg["text_opacity"] = max(MIN_OPACITY, min(MAX_OPACITY, float(value)))
        try:
            self.fg.attributes("-alpha", self.cfg["text_opacity"])
        except Exception:
            pass
        self._notify()

    def set_font_size(self, size: int) -> None:
        self.cfg["font_size"] = max(MIN_FONT, min(MAX_FONT, int(size)))
        self._apply_style()
        self._notify()

    def adjust_font(self, delta: int) -> None:
        self.set_font_size(self._font_size() + delta)

    def set_stroke(self, width: int) -> None:
        """描边宽度，0 = 关闭。"""
        self.cfg["stroke_width"] = max(0, min(6, int(width)))
        self._render()
        self._notify()

    def set_locked(self, locked: bool) -> None:
        self.cfg["locked"] = bool(locked)
        self._locked = bool(locked)
        self.canvas.configure(cursor="arrow" if self._locked else "fleur")
        self._apply_topmost()
        self._apply_click_through()
        self._notify()

    def set_show_source(self, show: bool) -> None:
        self.cfg["show_source"] = bool(show)
        self._render()
        self._notify()

    def set_width(self, width: int) -> None:
        self.cfg["width"] = max(MIN_WIDTH, min(MAX_WIDTH, int(width)))
        self._apply_geometry()
        self._render()
        self._notify()

    def set_height(self, height: int) -> None:
        # 手动改高之后就不再自动贴合，避免下次来字幕又被改回去
        self.cfg["auto_height"] = False
        self.cfg["height"] = max(70, min(MAX_HEIGHT, int(height)))
        self._apply_geometry()
        self._notify()

    def _notify(self) -> None:
        if self.on_change:
            try:
                self.on_change(dict(self.cfg))
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 右键菜单
    # ------------------------------------------------------------------
    def _build_menu(self) -> None:
        self.var_src = tk.BooleanVar(value=bool(self.cfg.get("show_source", True)))
        self.var_lock = tk.BooleanVar(value=bool(self.cfg.get("locked", True)))

        m = tk.Menu(self.fg, tearoff=0, bg="#23262c", fg="#e6e8ec",
                    activebackground="#4c9aff", activeforeground="#ffffff",
                    bd=0, font=(FONT_FAMILY, 9))
        m.add_checkbutton(label="显示原文", variable=self.var_src, command=self._menu_src)
        m.add_checkbutton(label="固定（置顶 + 锁定 + 鼠标穿透）", variable=self.var_lock,
                          command=self._menu_lock)
        m.add_separator()
        m.add_command(label="字号 +", command=lambda: self.adjust_font(2))
        m.add_command(label="字号 −", command=lambda: self.adjust_font(-2))
        m.add_command(label="描边 +", command=lambda: self.set_stroke(int(self.cfg.get("stroke_width", 2)) + 1))
        m.add_command(label="描边 −", command=lambda: self.set_stroke(int(self.cfg.get("stroke_width", 2)) - 1))
        m.add_command(label="变宽 +", command=lambda: self.set_width(self._win_w() + 120))
        m.add_command(label="变宽 −", command=lambda: self.set_width(self._win_w() - 120))
        m.add_command(label="变高 +", command=lambda: self.set_height(int(self.cfg.get("height", 200)) + 60))
        m.add_command(label="变高 −", command=lambda: self.set_height(int(self.cfg.get("height", 200)) - 60))
        m.add_separator()
        m.add_command(label="背景更透", command=lambda: self.set_opacity(float(self.cfg.get("opacity", 0.86)) - 0.08))
        m.add_command(label="背景更实", command=lambda: self.set_opacity(float(self.cfg.get("opacity", 0.86)) + 0.08))
        m.add_command(label="文字更淡", command=lambda: self.set_text_opacity(float(self.cfg.get("text_opacity", 1.0)) - 0.1))
        m.add_command(label="文字更亮", command=lambda: self.set_text_opacity(float(self.cfg.get("text_opacity", 1.0)) + 0.1))
        m.add_separator()
        m.add_command(label="清空字幕", command=self.clear)
        m.add_command(label="隐藏浮层", command=self.hide)
        self._menu = m

    def _menu_src(self) -> None:
        self.set_show_source(self.var_src.get())

    def _menu_lock(self) -> None:
        self.set_locked(self.var_lock.get())

    def _on_menu(self, event: "tk.Event") -> None:
        self.var_src.set(bool(self.cfg.get("show_source", True)))
        self.var_lock.set(bool(self.cfg.get("locked", True)))
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()

    # ------------------------------------------------------------------
    # 显隐
    # ------------------------------------------------------------------
    def show(self) -> None:
        self._shown = True
        self._apply_geometry()
        try:
            self.bg.deiconify()
            self.fg.deiconify()
        except Exception:
            pass
        self._apply_topmost()
        self._apply_click_through()
        self._render()

    def hide(self) -> None:
        self._shown = False
        for win in (self.fg, self.bg):
            try:
                win.withdraw()
            except Exception:
                pass
        if self.on_change:
            try:
                self.on_change(dict(self.cfg))
            except Exception:
                pass

    @property
    def visible(self) -> bool:
        try:
            return self._shown and bool(self.fg.winfo_exists())
        except Exception:
            return False

    def snapshot_cfg(self) -> Dict[str, Any]:
        if self._shown:
            try:
                self.cfg["x"] = self.fg.winfo_x()
                self.cfg["y"] = self.fg.winfo_y()
            except Exception:
                pass
        return dict(self.cfg)

    def destroy(self) -> None:
        for win in (self.fg, self.bg):
            try:
                win.destroy()
            except Exception:
                pass
