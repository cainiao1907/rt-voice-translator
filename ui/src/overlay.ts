// @ts-nocheck
// overlay.ts —— 桌面悬浮翻译窗（像桌面歌词一样置顶显示原文/译文）
// 复用 engine-event 字幕流；样式由 overlay.* 配置驱动（主界面设置抽屉可调）。
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { call } from "./bridge";

(function () {
  "use strict";

  var MAX_CARDS = 8;
  var stage = document.getElementById("stage");
  var elStatus = document.getElementById("ov-status");
  var cfg = null;
  var partialEl = null;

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

  function applyConfig(c) {
    if (!c) return;
    cfg = c;
    var root = document.documentElement.style;
    root.setProperty("--ov-font", (c.font_size || 22) + "px");
    root.setProperty("--ov-bg", hexToRgba(c.bg || "#0b0d10", c.opacity != null ? c.opacity : 0.86));
    root.setProperty("--ov-fg", c.fg || "#ffffff");
    root.setProperty("--ov-fg-src", c.fg_src || "#9aa3ae");
    document.querySelectorAll(".ov-src").forEach(function (el) {
      el.style.display = c.show_source === false ? "none" : "";
    });
  }

  function trimCards() {
    var cards = stage.querySelectorAll(".ov-card");
    while (cards.length > MAX_CARDS) stage.removeChild(cards[0]);
  }

  function clearPartial() { if (partialEl) { partialEl.remove(); partialEl = null; } }

  function makeCard(cls) {
    var card = document.createElement("div");
    card.className = "ov-card" + (cls ? " " + cls : "");
    return card;
  }

  function addSubtitle(ev) {
    if (ev.partial) {
      if (!partialEl) {
        partialEl = makeCard("ov-partial");
        var s0 = document.createElement("div"); s0.className = "ov-src";
        var t0 = document.createElement("div"); t0.className = "ov-tgt"; t0.textContent = "…";
        partialEl.appendChild(s0); partialEl.appendChild(t0);
        stage.appendChild(partialEl);
      }
      partialEl.querySelector(".ov-src").textContent = ev.src || "";
      partialEl.querySelector(".ov-src").style.display = cfg && cfg.show_source === false ? "none" : "";
      trimCards();
      return;
    }
    clearPartial();
    var card = makeCard();
    if (ev.src) {
      var s = document.createElement("div"); s.className = "ov-src";
      s.textContent = (ev.lang ? "[" + ev.lang + "] " : "") + ev.src;
      s.style.display = cfg && cfg.show_source === false ? "none" : "";
      card.appendChild(s);
    }
    var t = document.createElement("div"); t.className = "ov-tgt";
    t.textContent = ev.tgt || "";
    card.appendChild(t);
    stage.appendChild(card);
    trimCards();
  }

  function handleEvent(ev) {
    if (!ev || !ev.type) return;
    if (ev.type === "subtitle") addSubtitle(ev);
    else if (ev.type === "partial_clear") clearPartial();
    else if (ev.type === "status") elStatus.textContent = ev.state || "";
    else if (ev.type === "log" && ev.level === "error") elStatus.textContent = "错误";
  }

  listen("engine-event", function (e) { handleEvent(e.payload); }).catch(function () {});
  listen("overlay-config", function (e) { applyConfig(e.payload); }).catch(function () {});

  document.getElementById("ov-close").addEventListener("click", function () {
    // 关闭悬浮窗 = 配置置为关闭，再让壳回收窗口；引擎未就绪时直接关窗口兜底
    call("update_config", { config: { overlay: { enabled: false } } })
      .then(function () { return invoke("sync_overlay"); })
      .catch(function () { getCurrentWindow().close(); });
  });
  document.getElementById("ov-lock").addEventListener("click", function () {
    call("update_config", { config: { overlay: { locked: true } } })
      .then(function () { return invoke("sync_overlay"); })
      .catch(function () {});
  });

  call("get_config").then(function (cfgAll) {
    applyConfig((cfgAll && cfgAll.overlay) || {});
    // 让壳按配置显示/隐藏（预创建的隐藏窗口在恢复窗口状态后可能被显示）
    invoke("sync_overlay").catch(function () {});
  }).catch(function () {});
})();
