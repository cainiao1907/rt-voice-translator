// @ts-nocheck
// overlay.ts —— 桌面悬浮翻译窗（网易云桌面歌词风格）
// 设计：
//  * 当前句高亮加粗，上一句次亮，更早的淡出；只显示终稿（忽略 partial），不闪烁；
//  * 新句到来时整条歌词轨道用 transform 平滑上移（CSS 过渡），旧句被顺滑顶上去，
//    不再增删卡片导致跳行；超出保留数的旧句从顶部裁剪（补偿位移避免视觉跳动）；
//  * 悬浮窗内 ⚙ 面板实时调节字号 / 宽高 / 背景浓度 / 文字浓度 / 原文开关，改动即保存；
//  * 按住任意非控件区域即可拖动（startDragging），🔒 锁定点击穿透，✕ 关闭。
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { call } from "./bridge";

(function () {
  "use strict";

  var MAX_ENTRIES = 8;   // DOM 中保留的最大句数（多出的从顶部裁掉）
  var BOTTOM_PAD = 10;   // 底部留白（px）

  var stage = document.getElementById("stage");
  var track = document.getElementById("track");
  var panel = document.getElementById("panel");

  var cfg = {};
  var entries = [];      // [{ el, h }]
  var lastKey = "";
  var pendingPatch = {};
  var persistTimer = null;
  var resizeTimer = null;

  // ---------- 样式 ----------
  function hexToRgba(hex, alpha) {
    var m = /^#?([0-9a-fA-F]{6})$/.exec(hex || "");
    var r = 11, g = 17, b = 16;
    if (m) {
      r = parseInt(m[1].slice(0, 2), 16);
      g = parseInt(m[1].slice(2, 4), 16);
      b = parseInt(m[1].slice(4, 6), 16);
    }
    return "rgba(" + r + "," + g + "," + b + "," + alpha + ")";
  }

  function outlineShadow(color, w) {
    var parts = [];
    if (w > 0) {
      var n = 16;
      for (var i = 0; i < n; i++) {
        var a = Math.PI * 2 * i / n;
        var dx = Math.cos(a) * w;
        var dy = Math.sin(a) * w;
        parts.push(dx.toFixed(2) + "px " + dy.toFixed(2) + "px 0 " + color);
      }
    }
    parts.push("0 2px 5px rgba(0, 0, 0, 0.55)");
    return parts.join(", ");
  }

  function applyVars() {
    var root = document.documentElement.style;
    var font = Number(cfg.font_size) || 25;
    var opacity = cfg.opacity != null ? Number(cfg.opacity) : 0.86;
    var textOpacity = cfg.text_opacity != null ? Number(cfg.text_opacity) : 1;
    var strokeW = Math.max(0, Math.min(8, Number(cfg.stroke_width != null ? cfg.stroke_width : 2)));
    var strokeC = cfg.stroke_color || "#000000";
    root.setProperty("--ov-font", font + "px");
    root.setProperty("--ov-bg", hexToRgba(cfg.bg || "#0b0d10", opacity));
    root.setProperty("--ov-fg", cfg.fg || "#ffffff");
    root.setProperty("--ov-fg-src", cfg.fg_src || "#9aa3ae");
    root.setProperty("--ov-text-opacity", String(textOpacity));
    root.setProperty("--ov-outline", outlineShadow(strokeC, strokeW));
    root.setProperty("--ov-outline-src", outlineShadow(strokeC, strokeW * 0.55));
    document.body.classList.toggle("hide-src", cfg.show_source === false);
    document.body.classList.toggle("locked", !!cfg.locked);
  }

  function syncPanel() {
    function setRange(id, vid, val, fmt) {
      var el = document.getElementById(id);
      var v = document.getElementById(vid);
      if (!el) return;
      el.value = String(val);
      if (v) v.textContent = fmt(val);
    }
    setRange("p-font", "v-font", Number(cfg.font_size) || 25, function (v) { return v + "px"; });
    setRange("p-width", "v-width", Number(cfg.width) || 1000, function (v) { return v + "px"; });
    setRange("p-height", "v-height", Number(cfg.height) || 220, function (v) { return v + "px"; });
    setRange("p-bg", "v-bg", Math.round((cfg.opacity != null ? Number(cfg.opacity) : 0.86) * 100), function (v) { return v + "%"; });
    setRange("p-text", "v-text", Math.round((cfg.text_opacity != null ? Number(cfg.text_opacity) : 1) * 100), function (v) { return v + "%"; });
    setRange("p-stroke", "v-stroke", Number(cfg.stroke_width != null ? cfg.stroke_width : 2), function (v) { return v + "px"; });
    var chk = document.getElementById("p-src");
    if (chk) chk.checked = cfg.show_source !== false;
  }

  function applyConfig(c) {
    if (!c) return;
    var oldFont = Number(cfg.font_size) || 25;
    var oldSrc = cfg.show_source !== false;
    cfg = Object.assign({}, cfg, c);
    applyVars();
    syncPanel();
    if ((Number(cfg.font_size) || 25) !== oldFont || (cfg.show_source !== false) !== oldSrc) {
      relayout(false);
    }
  }

  // ---------- 丝滑滚动布局 ----------
  function currentTY() {
    try {
      var tr = getComputedStyle(track).transform;
      if (!tr || tr === "none") return 0;
      return new DOMMatrixReadOnly(tr).m42;
    } catch (e) {
      return 0;
    }
  }

  function targetTY() {
    var total = 0;
    for (var i = 0; i < entries.length; i++) total += entries[i].h;
    return stage.clientHeight - BOTTOM_PAD - total;
  }

  /* 重新测量并滚动到目标位置；animate=true 时平滑过渡 */
  function relayout(animate) {
    if (!entries.length) {
      track.style.transition = "none";
      track.style.transform = "translateY(0px)";
      return;
    }
    var hold = currentTY();
    for (var i = 0; i < entries.length; i++) entries[i].h = entries[i].el.offsetHeight;
    var goal = targetTY();
    track.style.transition = "none";
    track.style.transform = "translateY(" + hold + "px)";
    void track.offsetHeight;
    if (!animate) {
      track.style.transform = "translateY(" + goal + "px)";
      return;
    }
    requestAnimationFrame(function () {
      track.style.transition = "transform 0.42s cubic-bezier(0.22, 0.9, 0.3, 1)";
      track.style.transform = "translateY(" + goal + "px)";
    });
  }

  function pushMessage(ev) {
    var src = String(ev.src || "").trim();
    var tgt = String(ev.tgt || "").trim();
    if (!tgt && !src) return;
    var key = src + "\u0001" + tgt;
    if (key === lastKey) return;
    lastKey = key;

    var item = document.createElement("div");
    item.className = "ly-item enter";
    if (tgt) {
      var t = document.createElement("div"); t.className = "ly-tgt"; t.textContent = tgt;
      item.appendChild(t);
    }
    if (src) {
      var s = document.createElement("div"); s.className = "ly-src";
      s.textContent = (ev.lang ? "[" + ev.lang + "] " : "") + src;
      item.appendChild(s);
    }

    var hold = currentTY();
    // 顶部裁剪超出保留数的旧句：被裁掉的高度补进占位位移，保证可见内容不跳
    var removedH = 0;
    while (entries.length >= MAX_ENTRIES) {
      var old = entries.shift();
      removedH += old.h;
      old.el.remove();
    }
    track.appendChild(item);
    entries.push({ el: item, h: item.offsetHeight });
    hold += removedH;

    // 状态类：最新高亮，上一句次亮
    for (var i = 0; i < entries.length; i++) {
      var back = entries.length - 1 - i;
      entries[i].el.classList.remove("current", "prev");
      if (back === 0) entries[i].el.classList.add("current");
      else if (back === 1) entries[i].el.classList.add("prev");
    }

    // 先无动画停住旧内容位置（新句在下方裁剪区），再平滑滚动到新目标
    track.style.transition = "none";
    track.style.transform = "translateY(" + hold + "px)";
    void track.offsetHeight;
    var goal = targetTY();
    requestAnimationFrame(function () {
      track.style.transition = "transform 0.42s cubic-bezier(0.22, 0.9, 0.3, 1)";
      track.style.transform = "translateY(" + goal + "px)";
    });
    // 新句淡入上移
    requestAnimationFrame(function () {
      requestAnimationFrame(function () { item.classList.remove("enter"); });
    });
  }

  // ---------- 事件流 ----------
  listen("engine-event", function (e) {
    var ev = e.payload || {};
    if (!ev.type) return;
    if (ev.type === "subtitle" && !ev.partial) pushMessage(ev);
  }).catch(function () {});

  listen("overlay-config", function (e) { applyConfig(e.payload || {}); }).catch(function () {});

  // ---------- 面板与交互 ----------
  function queueSave(patch) {
    Object.assign(pendingPatch, patch);
    if (persistTimer) clearTimeout(persistTimer);
    persistTimer = setTimeout(function () {
      var p = pendingPatch;
      pendingPatch = {};
      call("update_config", { config: { overlay: p } })
        .then(function () {
          // 只有窗口几何/锁定状态变化才需要让壳重新同步窗口；
          // 样式类（字号/描边/透明度）本地已即时生效，免去每次重设高度造成闪烁
          var needSync = Object.keys(p).some(function (k) {
            return k === "width" || k === "height" || k === "locked" || k === "enabled";
          });
          return needSync ? invoke("sync_overlay") : null;
        })
        .then(function () {
          // 面板打开时保证窗口至少能容纳面板，避免改高度后设置项被裁掉
          if (panelOpen) ensurePanelVisible();
        })
        .catch(function () {});
    }, 200);
  }

  var panelOpen = false;
  function panelNeedHeight() {
    // 顶部工具条 40px + 面板高度 + 底部留白
    return Math.max(140, Math.ceil(panel.scrollHeight) + 46);
  }

  function ensurePanelVisible() {
    if (!panelOpen) return;
    var cur = Number(cfg.height) || 220;
    var need = panelNeedHeight();
    invoke("set_overlay_height", { height: Math.max(cur, need) }).catch(function () {});
  }

  function setPanel(open) {
    panelOpen = !!open;
    panel.classList.toggle("hidden", !panelOpen);
    if (panelOpen) {
      syncPanel();
      ensurePanelVisible();
    } else {
      invoke("set_overlay_height", { height: Number(cfg.height) || 220 }).catch(function () {});
    }
  }

  function bindRange(id, vid, fmt, onInput) {
    var el = document.getElementById(id);
    var v = document.getElementById(vid);
    el.addEventListener("input", function () {
      var n = Number(el.value);
      if (v) v.textContent = fmt(n);
      onInput(n);
    });
  }

  bindRange("p-font", "v-font", function (v) { return v + "px"; }, function (n) {
    cfg.font_size = n; applyVars(); relayout(true); queueSave({ font_size: n });
  });
  bindRange("p-width", "v-width", function (v) { return v + "px"; }, function (n) {
    cfg.width = n; queueSave({ width: n });
  });
  bindRange("p-height", "v-height", function (v) { return v + "px"; }, function (n) {
    cfg.height = n; queueSave({ height: n });
  });
  bindRange("p-bg", "v-bg", function (v) { return v + "%"; }, function (n) {
    cfg.opacity = n / 100; applyVars(); queueSave({ opacity: n / 100 });
  });
  bindRange("p-text", "v-text", function (v) { return v + "%"; }, function (n) {
    cfg.text_opacity = n / 100; applyVars(); queueSave({ text_opacity: n / 100 });
  });
  bindRange("p-stroke", "v-stroke", function (v) { return v + "px"; }, function (n) {
    cfg.stroke_width = n; applyVars(); queueSave({ stroke_width: n });
  });
  document.getElementById("p-src").addEventListener("change", function (e) {
    cfg.show_source = !!e.target.checked;
    applyVars(); relayout(false);
    queueSave({ show_source: !!e.target.checked });
  });

  document.getElementById("btn-settings").addEventListener("click", function (e) {
    e.stopPropagation();
    setPanel(!panelOpen);
  });
  document.getElementById("btn-lock").addEventListener("click", function () {
    cfg.locked = true;
    applyVars();
    call("update_config", { config: { overlay: { locked: true } } })
      .then(function () { return invoke("sync_overlay"); })
      .catch(function () {});
  });
  document.getElementById("btn-close").addEventListener("click", function () {
    call("update_config", { config: { overlay: { enabled: false } } })
      .then(function () { return invoke("sync_overlay"); })
      .catch(function () {});
  });

  // 按住任意非控件区域拖动窗口（网易云歌词：整块可拖）
  document.addEventListener("mousedown", function (e) {
    if (e.button !== 0) return;
    var t = e.target;
    if (t && t.closest && t.closest("button, input, label, #panel")) return;
    if (cfg.locked) return;
    if (panelOpen) setPanel(false);
    getCurrentWindow().startDragging().catch(function () {});
  });

  // 尺寸变化（滑块改宽高 / 用户拖动系统边缘等）后重新对齐底部
  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(function () {
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(function () { relayout(false); }, 50);
    }).observe(stage);
  }

  // ---------- 初始化 ----------
  call("get_config").then(function (all) {
    applyConfig((all && all.overlay) || {});
    invoke("sync_overlay").catch(function () {});
  }).catch(function () {});
})();
