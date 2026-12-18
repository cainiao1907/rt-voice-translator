// @ts-nocheck
// main.ts —— Tauri 前端主逻辑（由 webui/app.js 迁移：HTTP/SSE → Tauri IPC）
import "./style.css";
import { call, onEngineEvent, onEngineStatus } from "./bridge";
import { save, open } from "@tauri-apps/plugin-dialog";
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";

(function () {
  "use strict";

  var MAX_CARDS = 200;
  var MAX_LOGS = 300;

  var LANG_CHOICES = [
    ["auto", "自动检测"], ["zh", "中文"], ["en", "英语"], ["ja", "日语"],
    ["ko", "韩语"], ["ru", "俄语"], ["fr", "法语"], ["de", "德语"], ["es", "西班牙语"],
  ];
  var ASR_CHOICES = ["large-v3-turbo", "kotoba-v2.0", "large-v3", "medium", "small", "base"];
  var MT_PROVIDERS = [["ollama", "本地 Ollama"], ["llamacpp", "本地 llama.cpp"], ["openai", "云 API"], ["deepl", "DeepL"]];
  var TTS_ENGINES = [["auto", "自动 · 中One/英Kokoro"], ["onecore", "OneCore"], ["kokoro", "Kokoro-82M"], ["sapi", "SAPI"]];
  var SUMMARY_PROVIDERS = [["llamacpp", "本地 llama.cpp"], ["ollama", "本地 Ollama"], ["openai", "云 API"], ["translator", "复用翻译模型"]];
  var SPEED_CHOICES = [0.75, 1, 1.15, 1.2, 1.25, 1.5, 1.75, 2, 2.5, 3, 3.5, 4];
  var BACKLOG_CHOICES = [1, 2, 3, 4, 5, 6];
  var MODEL_LABELS = {
    "hy-mt3-7b-Q4_K_M.gguf": "Hy-MT3 7B · 翻译主模型",
    "Hy-MT3-7B-Q4_K_M.gguf": "Hy-MT3 7B · 翻译主模型",
    "hy-mt3-1.8b-streamrevise-Q4_K_M.gguf": "Hy-MT3 1.8B StreamRevise · 同传小模型",
    "Hy-MT3-1.8B-StreamRevise-Q4_K_M.gguf": "Hy-MT3 1.8B StreamRevise · 同传小模型",
    "qwen2.5-7b-Q4_K_M.gguf": "Qwen2.5 7B Instruct · 会议纪要",
  };
  // 模型列表缓存：key = role|provider（summary 复用翻译后端时 key = summary|mt:<provider>）
  var modelCache = {};
  var SPEAKERS = ["", "说话人1 ", "说话人2 ", "说话人3 ", "说话人4 ", "说话人5 ", "说话人6 "];

  var $ = function (id) { return document.getElementById(id) as HTMLElement; };

  var elSubtitles = $("subtitles"), elEmpty = $("empty"), elLog = $("log");
  var elStatus = $("status"), elStatusDot = elStatus.querySelector(".status-dot"), elStatusText = $("status-text");
  var btnStart = $("btn-start"), btnStop = $("btn-stop"), btnPause = $("btn-pause");
  var btnRecord = $("btn-record"), btnSummary = $("btn-summary");
  var drawer = $("drawer"), scrim = $("scrim");

  var summaryModal = $("summary-modal"), summaryBody = $("summary-body"), summaryPath = $("summary-path");
  var exportModal = $("export-modal"), exportList = $("export-list");
  var glossaryModal = $("glossary-modal"), glossaryText = $("glossary-text") as HTMLTextAreaElement, glossaryPath = $("glossary-path");
  var recordModal = $("record-modal"), recordList = $("record-sentences"), prebufHint = $("prebuf-hint");
  var MASK = "********";

  var partialEl = null, recording = false;
  var lastSummaryMd = "", lastSummaryPath = "";
  var missingModal = $("missing-modal"), missingDetail = $("missing-detail");
  var missingLogged = false, guideDismissed = false;
  var btnInstallComponents = $("btn-install-components");
  var guideTitle = $("guide-title"), btnGuideClose = $("btn-guide-close"), btnGuideRefresh = $("btn-guide-refresh");
  var componentsList = $("components-list"), guideProgress = $("guide-progress");
  var progressFill = $("progress-fill"), progressText = $("progress-text");
  var componentsState = null, installingComponents = false, guideAllInstalled = false, lastProgress = null;
  var cfgAudio = null;

  function applyAudioSelection() {
    if (!cfgAudio) return;
    var selIn = $("sel-input") as HTMLSelectElement, selOut = $("sel-output") as HTMLSelectElement;
    if (cfgAudio.input_device_index != null) {
      var vi = String(cfgAudio.input_device_index);
      if (Array.prototype.some.call(selIn.options, function (o) { return o.value === vi; })) selIn.value = vi;
    }
    if (cfgAudio.output_device_index != null) {
      var vo = String(cfgAudio.output_device_index);
      if (Array.prototype.some.call(selOut.options, function (o) { return o.value === vo; })) selOut.value = vo;
    }
  }

  // ---- 基础 ----
  function setStatus(state, cls) {
    elStatusText.textContent = state;
    elStatusDot.className = "status-dot " + (cls || "idle");
  }

  function addLog(msg, level) {
    var line = document.createElement("div");
    line.className = "log-line" + (level && level !== "info" ? " " + level : "");
    var t = new Date();
    var ts = ("0" + t.getHours()).slice(-2) + ":" + ("0" + t.getMinutes()).slice(-2) + ":" + ("0" + t.getSeconds()).slice(-2);
    line.textContent = "[" + ts + "] " + msg;
    elLog.appendChild(line);
    while (elLog.children.length > MAX_LOGS) elLog.removeChild(elLog.firstChild);
    elLog.scrollTop = elLog.scrollHeight;
  }

  // ---- 旧 HTTP 路由 → sidecar 命令映射（保持既有调用点不变） ----
  var ROUTES = {
    "/api/config": ["update_config", function (b) { return { config: b || {} }; }],
    "/api/start": ["start_pipeline", function () { return {}; }],
    "/api/stop": ["stop_pipeline", function () { return {}; }],
    "/api/pause": ["pause_toggle", function () { return {}; }],
    "/api/record/start": ["start_record", function (b) { return b || {}; }],
    "/api/record/stop": ["stop_record", function () { return {}; }],
    "/api/summary": ["generate_summary", function () { return {}; }],
    "/api/devices/test": ["test_device", function (b) { return b || {}; }],
    "/api/glossary": ["save_glossary", function (b) { return { data: b || {} }; }],
  };

  function post(url, body, cb) {
    var r = ROUTES[url];
    if (!r) {
      if (cb) cb({ ok: false, error: "未知接口：" + url });
      return;
    }
    call(r[0], r[1](body))
      .then(function (data) {
        if (cb) cb(Object.assign({ ok: true }, data || {}));
      })
      .catch(function (err) {
        var msg = err && err.message ? err.message : String(err);
        if (cb) cb({ ok: false, error: msg });
        else addLog("请求失败：" + msg, "error");
      });
  }

  // ---- 文件保存（对话框 + Rust 写文件） ----
  function saveTextFile(name, content) {
    var ext = (name.split(".").pop() || "txt").toLowerCase();
    return save({
      defaultPath: name,
      filters: [{ name: ext.toUpperCase(), extensions: [ext] }],
    }).then(function (path) {
      if (!path) return null;
      return invoke("write_text_file", { path: path, content: content }).then(function () { return path; });
    });
  }

  function downloadRecord(name) {
    call("read_record_file", { name: name })
      .then(function (d) { return saveTextFile(d.name, d.content); })
      .then(function (p) { if (p) addLog("已导出 → " + p, "ok"); })
      .catch(function (e) { addLog("导出失败：" + (e && e.message ? e.message : e), "error"); });
  }

  // WAV 音源较大且是二进制：走 Rust 复制命令导出（源限制在录制目录内）
  function exportWav(name) {
    var wavName = name.replace(/\.txt$/, ".wav");
    save({ defaultPath: wavName, filters: [{ name: "WAV", extensions: ["wav"] }] })
      .then(function (p) {
        if (!p) return null;
        return invoke("export_record_file", { name: wavName, dest: p }).then(function () { return p; });
      })
      .then(function (p) { if (p) addLog("音源已导出 → " + p, "ok"); })
      .catch(function (e) { addLog("导出音源失败：" + (e && e.message ? e.message : e), "error"); });
  }

  // ---- 字幕 ----
  function clearPartial() { if (partialEl) { partialEl.remove(); partialEl = null; } }

  function addSubtitle(ev) {
    if (ev.partial) {
      if (!partialEl) {
        partialEl = document.createElement("div");
        partialEl.className = "sub-card partial";
        elSubtitles.appendChild(partialEl);
      }
      partialEl.innerHTML = "";
      var s = document.createElement("div"); s.className = "sub-src"; s.textContent = ev.src || "";
      var t = document.createElement("div"); t.className = "sub-tgt"; t.textContent = "…";
      partialEl.appendChild(s); partialEl.appendChild(t);
      scrollBottom();
      return;
    }
    clearPartial();
    if (elEmpty) { elEmpty.remove(); elEmpty = null; }

    var card = document.createElement("div");
    card.className = "sub-card" + (ev.failed ? " failed" : "");
    if (ev.src) {
      var src = document.createElement("div");
      src.className = "sub-src";
      src.textContent = (SPEAKERS[ev.speaker] || "") + (ev.lang ? "[" + ev.lang + "] " : "") + ev.src;
      card.appendChild(src);
    }
    var tgt = document.createElement("div");
    tgt.className = "sub-tgt";
    tgt.textContent = ev.tgt || "";
    card.appendChild(tgt);

    var meta = document.createElement("div");
    meta.className = "sub-meta";
    var parts = [];
    if (ev.asr_ms) parts.push("识别 " + Math.round(ev.asr_ms) + "ms");
    if (ev.mt_ms) parts.push("翻译 " + Math.round(ev.mt_ms) + "ms");
    if (ev.total_ms) parts.push("端到端 " + Math.round(ev.total_ms) + "ms");
    meta.textContent = parts.join(" · ");
    card.appendChild(meta);

    elSubtitles.appendChild(card);
    while (elSubtitles.children.length > MAX_CARDS) elSubtitles.removeChild(elSubtitles.firstChild);
    scrollBottom();
  }

  function scrollBottom() { if (elSubtitles) elSubtitles.scrollTop = elSubtitles.scrollHeight; }

  // ---- 录制状态 ----
  function setRecordState(on, count) {
    recording = !!on;
    if (on) {
      btnRecord.textContent = "停止录制 · " + (count || 0) + " 句";
      btnRecord.classList.remove("btn-secondary");
      btnRecord.classList.add("btn-recording");
    } else {
      btnRecord.textContent = "录制";
      btnRecord.classList.remove("btn-recording");
      btnRecord.classList.add("btn-secondary");
    }
  }

  // ---- 抽屉 ----
  function openDrawer() { drawer.classList.add("open"); scrim.classList.add("show"); }
  function closeDrawer() { drawer.classList.remove("open"); scrim.classList.remove("show"); }

  // ---- Markdown ----
  function renderMarkdown(md) {
    var lines = (md || "").split(/\r?\n/), html = "", inList = false;
    function esc(s) { return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
    function inline(s) { return esc(s).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>"); }
    function closeList() { if (inList) { html += "</ul>"; inList = false; } }
    lines.forEach(function (ln) {
      if (/^\s*$/.test(ln)) { closeList(); return; }
      var m;
      if ((m = ln.match(/^###\s+(.*)$/))) { closeList(); html += "<h3>" + inline(m[1]) + "</h3>"; }
      else if ((m = ln.match(/^##\s+(.*)$/))) { closeList(); html += "<h2>" + inline(m[1]) + "</h2>"; }
      else if ((m = ln.match(/^#\s+(.*)$/))) { closeList(); html += "<h1>" + inline(m[1]) + "</h1>"; }
      else if ((m = ln.match(/^\s*[-*]\s+(.*)$/))) { if (!inList) { html += "<ul>"; inList = true; } html += "<li>" + inline(m[1]) + "</li>"; }
      else if ((m = ln.match(/^>\s?(.*)$/))) { closeList(); html += "<blockquote>" + inline(m[1]) + "</blockquote>"; }
      else { closeList(); html += "<p>" + inline(ln) + "</p>"; }
    });
    closeList();
    return html || "<p>（空）</p>";
  }

  function showSummary(md, path) {
    lastSummaryMd = md || ""; lastSummaryPath = path || "";
    summaryBody.innerHTML = renderMarkdown(md);
    summaryPath.textContent = path || "";
    summaryModal.classList.remove("hidden");
    btnSummary.disabled = false; btnSummary.textContent = "会议纪要";
    addLog("会议纪要已生成 → " + (path || ""), "ok");
  }

  function downloadSummary() {
    if (!lastSummaryMd) return;
    var name = lastSummaryPath ? lastSummaryPath.split(/[\\/]/).pop() : "会议纪要.md";
    saveTextFile(name, lastSummaryMd)
      .then(function (p) { if (p) addLog("纪要已保存 → " + p, "ok"); })
      .catch(function (e) { addLog("保存纪要失败：" + (e && e.message ? e.message : e), "error"); });
  }

  // ---- 首次安装 / 组件完整性与安装引导 ----
  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n >= 1073741824) return (n / 1073741824).toFixed(2) + " GB";
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  function applyProgress(p) {
    if (!p) return;
    lastProgress = p;
    guideProgress.classList.remove("hidden");
    var done = Number(p.done) || 0, total = Number(p.total) || 0;
    var pct = total > 0 ? Math.min(100, done * 100 / total) : 0;
    progressFill.style.width = pct.toFixed(1) + "%";
    var phaseMap = { start: "准备下载", download: "下载中", verify: "校验中", extract: "解压中", done: "安装完成", error: "安装失败" };
    var ph = phaseMap[p.phase] || p.phase || "";
    var text = ph + (p.title ? " · " + p.title : "") + (p.file ? " · " + p.file : "");
    if (!p.title && p.component) text += " · " + p.component;
    if (total > 0) {
      text += "（" + fmtBytes(done) + " / " + fmtBytes(total) + "，" + pct.toFixed(1) + "%）";
    }
    if (p.error) text += "：" + p.error;
    progressText.textContent = text;
  }

  function renderComponents(status) {
    if (!status || !Array.isArray(status.components)) return;
    componentsState = status;
    if (status.installing) installingComponents = true;
    componentsList.innerHTML = "";
    var totalMissing = 0;
    status.components.forEach(function (c) {
      var row = document.createElement("div");
      row.className = "guide-item";
      var main = document.createElement("div");
      main.className = "gi-main";
      var title = document.createElement("div");
      title.className = "gi-title";
      title.textContent = c.title || c.id;
      main.appendChild(title);
      if (c.note) {
        var sub = document.createElement("div");
        sub.className = "gi-sub";
        sub.textContent = c.note;
        main.appendChild(sub);
      }
      var st = document.createElement("span");
      st.className = "gi-state " + (c.installed ? "ok" : "wait");
      st.textContent = c.installed ? "已安装" : ("待安装 · " + fmtBytes(c.size));
      row.appendChild(main);
      row.appendChild(st);
      componentsList.appendChild(row);
      if (!c.installed) totalMissing += (c.size || 0);
    });
    guideAllInstalled = totalMissing <= 0 && status.components.length > 0;
    if (guideAllInstalled) missingLogged = false;
    btnInstallComponents.disabled = installingComponents || totalMissing <= 0;
    if (installingComponents) btnInstallComponents.textContent = "正在安装 …";
    else if (totalMissing > 0) btnInstallComponents.textContent = "一键下载并安装（约 " + fmtBytes(totalMissing) + "）";
    else btnInstallComponents.textContent = "全部组件已安装";
    btnGuideClose.textContent = guideAllInstalled ? "开始使用" : "稍后";
  }

  function refreshComponentsInfo() {
    return invoke("components_status").then(function (r: any) {
      if (!r) return null;
      renderComponents(r);
      if (r.root) missingDetail.textContent = "组件目录：" + r.root;
      if (r.installing) {
        installingComponents = true;
        if (r.progress) applyProgress(r.progress);
      } else if (r.progress && r.progress.phase && r.progress.phase !== "error") {
        lastProgress = r.progress;
        if (r.progress.phase === "done" && guideAllInstalled) applyProgress(r.progress);
      }
      return r;
    }).catch(function () { return null; });
  }

  function openGuide(mode) {
    guideDismissed = false;
    guideTitle.textContent = mode === "manage" ? "组件完整性与安装" : "安装必需组件";
    missingModal.classList.remove("hidden");
    refreshComponentsInfo().then(function () {
      if (lastProgress && (installingComponents || guideAllInstalled) && lastProgress.phase !== "error") {
        applyProgress(lastProgress);
      } else if (!installingComponents && !guideAllInstalled) {
        guideProgress.classList.add("hidden");
      }
      setTimeout(function () {
        try { guideProgress.scrollIntoView({ block: "nearest" }); } catch (e) {}
      }, 80);
    });
  }

  function showMissingComponents(msg) {
    setStatus("缺少组件", "error");
    if (msg) missingDetail.textContent = msg;
    if (missingModal.classList.contains("hidden")) {
      missingModal.classList.remove("hidden");
      guideTitle.textContent = "安装必需组件";
    }
    refreshComponentsInfo();
    if (!missingLogged) {
      missingLogged = true;
      addLog("组件未完整：可一键下载安装，或选择已有的完整组件目录", "warn");
    }
  }

  function onComponentsProgress(p) {
    if (!p) return;
    lastProgress = p;
    applyProgress(p);
  }

  function installComponents() {
    if (installingComponents) return;
    installingComponents = true;
    lastProgress = null;
    btnInstallComponents.disabled = true;
    btnInstallComponents.textContent = "正在安装 …";
    guideProgress.classList.remove("hidden");
    progressFill.style.width = "0%";
    progressText.textContent = "正在获取组件清单 …";
    addLog("开始下载并安装缺失组件 …", "info");
    invoke("install_components").then(function (r: any) {
      if (r && r.started === false) {
        installingComponents = false;
        btnInstallComponents.disabled = false;
        refreshComponentsInfo();
      }
    }).catch(function (e) {
      installingComponents = false;
      btnInstallComponents.disabled = false;
      var msg = e && e.message ? e.message : String(e);
      addLog("启动组件安装失败：" + msg, "error");
      progressText.textContent = msg;
      refreshComponentsInfo();
    });
  }

  function chooseComponentsDir() {
    open({ directory: true, multiple: false, title: "选择组件目录（绿色包根目录）" })
      .then(function (p) {
        if (!p || typeof p !== "string") return;
        return invoke("set_components_dir", { path: p }).then(function (r: any) {
          if (r && r.ok) {
            addLog("已选择组件目录：" + r.app_dir + "（等待引擎启动…）", "ok");
            missingDetail.textContent = "已选择：" + r.app_dir;
            if (r.missing && r.missing.length) {
              addLog("组件提示：缺少 " + r.missing.join("、"), "warn");
            }
            refreshComponentsInfo();
          }
        });
      })
      .catch(function (e) {
        var msg = e && e.message ? e.message : (typeof e === "string" ? e : JSON.stringify(e));
        addLog("选择组件目录失败：" + msg, "error");
        missingDetail.textContent = msg;
      });
  }

  // ---- 事件流 ----
  function connect() {
    onEngineEvent(function (ev) { handleEvent(ev); });
    listen("components-progress", function (e: any) { onComponentsProgress(e.payload); }).catch(function () {});
    // 悬浮窗关闭 → 主界面取消勾选
    listen("overlay-closed", function () {
      var cb = $("chk-overlay") as HTMLInputElement;
      if (cb.checked) {
        cb.checked = false;
        addLog("桌面悬浮字幕已关闭", "info");
      }
    }).catch(function () {});
    listen("components-done", function (e: any) {
      var p = e.payload || {};
      installingComponents = false;
      if (p.ok) {
        addLog("全部组件下载安装完成", "ok");
        progressFill.style.width = "100%";
        progressText.textContent = "全部组件已安装完成，正在确认引擎状态 …";
        lastProgress = { phase: "done", title: "全部完成", done: 1, total: 1 };
      } else {
        var msg = p.error || "未知错误";
        addLog("组件安装失败：" + msg, "error");
        if (lastProgress) {
          lastProgress = Object.assign({}, lastProgress, { phase: "error", error: msg });
          applyProgress(lastProgress);
        } else {
          guideProgress.classList.remove("hidden");
          progressText.textContent = "安装失败：" + msg;
        }
      }
      refreshComponentsInfo();
    }).catch(function () {});
    onEngineStatus(function (st) {
      if (!st || !st.status) return;
      if (st.status === "ready") {
        missingLogged = false;
        guideDismissed = false;
        addLog("引擎已就绪", "ok");
        // 启动竞态兜底：页面可能比侧车先加载完，就绪后补拉一次配置与设备
        loadDevices();
        loadConfig();
        refreshState();
        // 悬浮字幕若在上次会话中开启，配置就绪后恢复显示
        syncOverlay();
        // 注意：不要在 ready 时关闭组件向导——引擎可能在其余组件仍在下载/解压时先就绪，
        // 向导只有全部组件安装完成（components-done）或用户手动关闭后才隐藏。
        if (!installingComponents) refreshComponentsInfo();
      }
      else if (st.status === "missing_components") {
        // supervisor 在缺少组件时会每 1.2s 重试并上报一次；只在首次/未手动关闭时展示向导，
        // 避免反复重绘组件列表与刷日志
        setStatus("缺少组件", "error");
        if (missingModal.classList.contains("hidden") && !guideDismissed) {
          showMissingComponents(st.error || "未找到引擎组件");
        } else if (!installingComponents && st.error && missingDetail.textContent.indexOf("组件目录") !== 0) {
          missingDetail.textContent = st.error;
        }
      }
      else if (st.status === "exited") { addLog("引擎进程已退出，正在尝试恢复 …", "warn"); setStatus("引擎重启中", "idle"); }
      else if (st.status === "restarting") addLog("引擎重启中（第 " + (st.retry || 1) + " 次）…", "warn");
      else if (st.status === "failed") { addLog("引擎多次重启失败，请重新打开程序", "error"); setStatus("引擎离线", "error"); }
    });
  }

  function handleEvent(ev) {
    if (!ev || !ev.type) return;
    if (ev.type === "status") {
      var map = { "监听中": ["listening", "监听中"], "翻译播报中": ["speaking", "翻译播报中"], "错误": ["error", "错误"], "已暂停": ["idle", "已暂停"], "空闲": ["idle", "空闲"] };
      var s = map[ev.state] || ["idle", ev.state];
      setStatus(s[1], s[0]);
    } else if (ev.type === "log") {
      addLog(ev.msg, ev.level);
    } else if (ev.type === "subtitle") {
      addSubtitle(ev);
    } else if (ev.type === "partial_clear") {
      clearPartial();
    } else if (ev.type === "record_state") {
      setRecordState(ev.recording, ev.count);
    } else if (ev.type === "summary_done") {
      showSummary(ev.markdown, ev.path);
    } else if (ev.type === "summary_error") {
      addLog("生成纪要失败：" + ev.error, "error");
      btnSummary.disabled = false; btnSummary.textContent = "会议纪要";
    }
  }

  // ---- 下拉框 ----
  function fillSelect(sel, choices, val) {
    sel.innerHTML = "";
    choices.forEach(function (c) {
      var o = document.createElement("option");
      o.value = c[0]; o.textContent = c[1]; sel.appendChild(o);
    });
    if (val != null) sel.value = val;
  }

  function fillNumberSelect(sel, choices, current, fmt) {
    sel.innerHTML = "";
    var list = choices.slice();
    var v = Number(current);
    if (isFinite(v) && v > 0 && list.indexOf(v) < 0) list.push(v);
    list.sort(function (a, b) { return a - b; });
    list.forEach(function (n) {
      var o = document.createElement("option");
      o.value = String(n); o.textContent = fmt(n); sel.appendChild(o);
    });
    if (isFinite(v) && v > 0) sel.value = String(v);
  }

  function clampNum(input, min, max, def) {
    var v = parseFloat(input.value);
    if (!isFinite(v)) v = def;
    return Math.max(min, Math.min(max, v));
  }

  function pad2(n) { return ("0" + n).slice(-2); }

  // 配置保存成功后同步桌面悬浮窗（创建/更新/关闭）
  function syncOverlay() {
    invoke("sync_overlay").catch(function () {});
  }

  // ---- 自动保存：设置抽屉里的改动直接生效，无需手动点保存 ----
  var cfgLoaded = false;
  var autoSaveTimer = null, autoSaving = false, autoSavePending = false;

  function applyConfigNow(logIt) {
    if (!cfgLoaded) return;
    if (autoSaving) { autoSavePending = true; return; }
    autoSaving = true;
    post("/api/config", collectConfig(), function (r) {
      autoSaving = false;
      if (r && r.ok) {
        syncOverlay();
        if (logIt) addLog("配置已自动生效并保存", "ok");
      } else if (logIt) {
        addLog("自动保存失败：" + ((r && r.error) || "未知错误"), "warn");
      }
      if (autoSavePending) { autoSavePending = false; applyConfigNow(false); }
    });
  }

  function scheduleAutoSave() {
    if (!cfgLoaded) return;
    if (autoSaveTimer) clearTimeout(autoSaveTimer);
    autoSaveTimer = setTimeout(function () { applyConfigNow(true); }, 320);
  }

  function bindAutoSave() {
    var drawerEl = $("drawer");
    function onEdit(e) {
      if (!cfgLoaded) return;
      var t = e.target;
      if (!t || !t.matches || !t.matches("input, select")) return;
      // 引擎切换由各自 handler 等模型列表刷新后再保存；按钮/动作不触发
      if (t.id === "sel-provider" || t.id === "sel-sum-provider") return;
      scheduleAutoSave();
    }
    drawerEl.addEventListener("change", onEdit);
    drawerEl.addEventListener("input", function (e) {
      var t = e.target;
      if (t && t.matches && t.matches('input[type="number"]')) onEdit(e);
    });
  }

  function modelLabel(v) {
    var base = String(v || "").split(/[\\/]/).pop();
    return MODEL_LABELS[base] ? MODEL_LABELS[base] + "（" + base + "）" : base;
  }

  function setModelSelect(sel, models, current) {
    sel.innerHTML = "";
    var list = (models || []).slice();
    if (current != null && current !== "" && list.indexOf(current) < 0) list.unshift(current);
    if (!list.length) list = [""];
    list.forEach(function (m) {
      var o = document.createElement("option");
      o.value = m;
      o.textContent = m === "" ? "（暂无可选模型）" : modelLabel(m);
      sel.appendChild(o);
    });
    if (current != null && list.indexOf(current) >= 0) sel.value = current;
  }

  function refreshModelOptions(role, provider, current, force) {
    var sel = role === "summary" ? ($("sel-sum-model") as HTMLSelectElement) : ($("sel-model") as HTMLSelectElement);
    var reqProvider = provider;
    var cacheKey = role + "|" + provider;
    if (role === "summary" && provider === "translator") {
      reqProvider = $("sel-provider").value || "llamacpp";
      cacheKey = "summary|mt:" + reqProvider;
    }
    if (!force && modelCache[cacheKey]) {
      setModelSelect(sel, modelCache[cacheKey], current != null ? current : sel.value);
      return Promise.resolve();
    }
    setModelSelect(sel, current ? [current] : [], current);
    return call("list_models", { role: role, provider: reqProvider }).then(function (d) {
      var models = (d && d.models) || [];
      modelCache[cacheKey] = models;
      modelCache[role + "|" + provider] = models;
      var cur = sel.value || current || "";
      if (models.length) {
        var baseCur = String(cur).split(/[\\/]/).pop();
        var hit = null;
        for (var i = 0; i < models.length; i++) {
          if (models[i] === cur || String(models[i]).split(/[\\/]/).pop() === baseCur) { hit = models[i]; break; }
        }
        if (hit) cur = hit;
        else if (provider === "openai" || provider === "deepl") cur = cur || models[0];
        else cur = models[0];
      }
      setModelSelect(sel, models, cur);
    }).catch(function (e) {
      var msg = e && e.message ? e.message : String(e);
      addLog((role === "summary" ? "获取纪要模型列表失败：" : "获取模型列表失败：") + msg, "warn");
    });
  }

  function updateSummaryModelState() {
    var p = $("sel-sum-provider").value;
    ($("sel-sum-model") as HTMLSelectElement).disabled = (p === "translator");
  }

  // ---- 载入设备 ----
  function loadDevices() {
    call("list_devices").then(function (d) {
      var selIn = $("sel-input") as HTMLSelectElement, selOut = $("sel-output") as HTMLSelectElement;
      selIn.innerHTML = ""; selOut.innerHTML = "";
      d.inputs.forEach(function (dev) {
        var o = document.createElement("option");
        o.value = dev.index; o.textContent = "#" + dev.index + " " + dev.name; selIn.appendChild(o);
      });
      d.outputs.forEach(function (dev) {
        var o = document.createElement("option");
        o.value = dev.index; o.textContent = "#" + dev.index + " " + dev.name; selOut.appendChild(o);
      });
      applyAudioSelection();
    }).catch(function () {});
  }

  // ---- 载入配置 ----
  function loadConfig() {
    call("get_config").then(function (cfg) {
      var mt = cfg.mt || {}, asr = cfg.asr || {}, tts = cfg.tts || {}, sp = cfg.speaker || {}, q = cfg.queue || {}, sm = cfg.summary || {};
      fillSelect($("sel-src"), LANG_CHOICES, mt.source_lang || "auto");
      fillSelect($("sel-tgt"), LANG_CHOICES.filter(function (c) { return c[0] !== "auto"; }), mt.target_lang || "zh");
      fillSelect($("sel-asr"), ASR_CHOICES.map(function (v) { return [v, v]; }), asr.model || "large-v3-turbo");
      fillSelect($("sel-provider"), MT_PROVIDERS, mt.provider || "ollama");
      fillSelect($("sel-tts"), TTS_ENGINES, tts.engine || "auto");
      fillSelect($("sel-sum-provider"), SUMMARY_PROVIDERS, sm.provider || "llamacpp");

      fillNumberSelect($("sel-speed"), SPEED_CHOICES, (tts.speed != null ? tts.speed : 1.2), function (n) {
        return (Math.round(n * 100) / 100) + "x" + (n === 1.2 ? "（默认）" : "");
      });
      fillNumberSelect($("sel-backlog"), BACKLOG_CHOICES, (tts.backlog_threshold != null ? tts.backlog_threshold : 1), function (n) {
        return n + " 句" + (n === 1 ? "（推荐）" : "");
      });
      var mtProvider = mt.provider || "llamacpp";
      var mtModel = mtProvider === "ollama" ? (mt.model || "") : (mtProvider === "llamacpp" ? (mt.llamacpp_model || "") : (mt.cloud_model || ""));
      refreshModelOptions("mt", mtProvider, mtModel);
      var sumProvider = sm.provider || "llamacpp";
      refreshModelOptions("summary", sumProvider, sm.model || "qwen2.5-7b-Q4_K_M.gguf");
      updateSummaryModelState();

      $("inp-maxseg").value = asr.max_segment_sec != null ? asr.max_segment_sec : 8;
      $("chk-partial").checked = asr.partial_enabled !== false;
      $("chk-guard").checked = asr.hallucination_guard !== false;
      $("chk-speaker").checked = sp.enabled !== false;
      $("chk-simul").checked = !!asr.simul_mode;
      $("chk-speak").checked = tts.enabled !== false;
      $("chk-auto-speed").checked = !!tts.auto_speed;
      $("chk-backlog-speed").checked = tts.backlog_speed_enabled !== false;
      $("chk-sum-auto").checked = sm.enabled !== false;
      $("inp-pending").value = q.max_pending != null ? q.max_pending : 12;

      // 云 API（保存后界面只回显 ********；留着不动即不修改 Key）
      $("inp-cloud-url").value = mt.cloud_base_url || "";
      $("inp-cloud-key").value = mt.cloud_api_key || "";
      $("inp-sum-url").value = sm.base_url || "";
      $("inp-sum-key").value = sm.api_key || "";

      // 桌面悬浮翻译
      var ov = cfg.overlay || {};
      $("chk-overlay").checked = !!ov.enabled;
      $("chk-overlay-src").checked = ov.show_source !== false;
      $("chk-overlay-lock").checked = !!ov.locked;
      $("inp-ov-font").value = ov.font_size != null ? ov.font_size : 22;
      $("inp-ov-width").value = ov.width != null ? ov.width : 1000;
      $("inp-ov-height").value = ov.height != null ? ov.height : 220;
      $("inp-ov-bg").value = ov.opacity != null ? Math.round(ov.opacity * 100) : 86;
      $("inp-ov-text").value = ov.text_opacity != null ? Math.round(ov.text_opacity * 100) : 100;
      $("inp-ov-stroke").value = ov.stroke_width != null ? ov.stroke_width : 2;

      // 录制
      var rc = cfg.record || {};
      $("chk-wav").checked = rc.wav_enabled !== false;
      $("inp-prebuf").value = rc.prebuffer_sec != null ? rc.prebuffer_sec : 60;

      if (cfg.audio) {
        cfgAudio = cfg.audio;
        applyAudioSelection();
      }
      cfgLoaded = true;
    }).catch(function () {});
  }

  // ---- 收集配置 ----
  function collectConfig() {
    var provider = $("sel-provider").value;
    var modelVal = $("sel-model").value.trim();
    var sumModelVal = $("sel-sum-model").value.trim();
    var speedVal = parseFloat($("sel-speed").value);
    if (!isFinite(speedVal) || speedVal <= 0) speedVal = 1.2;
    var backlogVal = parseInt($("sel-backlog").value, 10);
    if (!isFinite(backlogVal) || backlogVal < 1) backlogVal = 1;
    var cfg = {
      audio: {
        input_device_index: $("sel-input").value === "" ? null : parseInt($("sel-input").value, 10),
        output_device_index: $("sel-output").value === "" ? null : parseInt($("sel-output").value, 10),
      },
      asr: {
        model: $("sel-asr").value,
        asr_model: $("sel-asr").value,
        max_segment_sec: parseFloat($("inp-maxseg").value) || 8,
        partial_enabled: $("chk-partial").checked,
        hallucination_guard: $("chk-guard").checked,
        simul_mode: $("chk-simul").checked,
      },
      speaker: { enabled: $("chk-speaker").checked },
      mt: {
        source_lang: $("sel-src").value,
        target_lang: $("sel-tgt").value,
        provider: provider,
        cloud_base_url: $("inp-cloud-url").value.trim(),
      },
      tts: {
        enabled: $("chk-speak").checked,
        engine: $("sel-tts").value,
        speed: speedVal,
        auto_speed: $("chk-auto-speed").checked,
        backlog_speed_enabled: $("chk-backlog-speed").checked,
        backlog_threshold: backlogVal,
      },
      summary: {
        provider: $("sel-sum-provider").value,
        model: sumModelVal || "qwen2.5-7b-Q4_K_M.gguf",
        enabled: $("chk-sum-auto").checked,
        base_url: $("inp-sum-url").value.trim(),
      },
      record: {
        wav_enabled: $("chk-wav").checked,
        prebuffer_sec: clampNum($("inp-prebuf"), 0, 120, 60),
      },
      overlay: {
        enabled: $("chk-overlay").checked,
        show_source: $("chk-overlay-src").checked,
        locked: $("chk-overlay-lock").checked,
        font_size: clampNum($("inp-ov-font"), 12, 48, 22),
        width: clampNum($("inp-ov-width"), 360, 1400, 1000),
        height: clampNum($("inp-ov-height"), 140, 900, 220),
        opacity: clampNum($("inp-ov-bg"), 0, 100, 86) / 100,
        text_opacity: clampNum($("inp-ov-text"), 10, 100, 100) / 100,
        stroke_width: clampNum($("inp-ov-stroke"), 0, 8, 2),
      },
      queue: { max_pending: parseInt($("inp-pending").value, 10) || 12 },
    };
    // 脱敏占位符不回传，避免把真实 Key 覆盖成 ********
    if ($("inp-cloud-key").value && $("inp-cloud-key").value !== MASK) {
      cfg.mt.cloud_api_key = $("inp-cloud-key").value;
    }
    if ($("inp-sum-key").value && $("inp-sum-key").value !== MASK) {
      cfg.summary.api_key = $("inp-sum-key").value;
    }
    if (provider === "ollama") cfg.mt.model = modelVal || "hy-mt3:7b";
    else if (provider === "llamacpp") cfg.mt.llamacpp_model = modelVal || "models/llm/hy-mt3-7b-Q4_K_M.gguf";
    else cfg.mt.cloud_model = modelVal;
    return cfg;
  }

  // ---- 状态同步 ----
  function refreshState() {
    call("get_state").then(function (s) {
      setRecordState(s.recording, s.record_count);
      if (s.running) {
        btnStart.disabled = true; btnStop.disabled = false; btnPause.disabled = false;
        btnPause.textContent = s.paused ? "继续" : "暂停";
        setStatus(s.status, s.paused ? "idle" : "listening");
      } else {
        btnStart.disabled = false; btnStop.disabled = true; btnPause.disabled = true;
        btnPause.textContent = "暂停"; setStatus("空闲", "idle");
      }
    }).catch(function () {});
  }

  // ---- 导出字幕 ----
  function openExport() {
    exportModal.classList.remove("hidden");
    exportList.innerHTML = "<p class='hint'>加载中 …</p>";
    call("list_record_files").then(function (d) {
      if (!d.files || !d.files.length) { exportList.innerHTML = "<p class='hint'>还没有录制文件。先点「录制」录一段。</p>"; return; }
      exportList.innerHTML = "";
      d.files.forEach(function (f) {
        var row = document.createElement("div");
        row.className = "file-row";
        var info = document.createElement("div");
        info.className = "file-info";
        var nameEl = document.createElement("div");
        nameEl.className = "file-name";
        nameEl.textContent = f.name;
        var metaEl = document.createElement("div");
        metaEl.className = "file-meta";
        metaEl.textContent = f.mtime + " · " + Math.round(f.size / 1024) + " KB";
        info.appendChild(nameEl);
        info.appendChild(metaEl);
        var btns = document.createElement("div");
        btns.className = "file-btns";
        var b1 = document.createElement("button");
        b1.className = "btn btn-secondary btn-sm"; b1.textContent = "TXT";
        b1.addEventListener("click", function () { downloadRecord(f.name); });
        btns.appendChild(b1);
        if (f.has_srt) {
          var srtName = f.name.replace(/\.txt$/, ".srt");
          var b2 = document.createElement("button");
          b2.className = "btn btn-secondary btn-sm"; b2.textContent = "SRT";
          b2.addEventListener("click", function () { downloadRecord(srtName); });
          btns.appendChild(b2);
        }
        if (f.has_wav) {
          var b3 = document.createElement("button");
          b3.className = "btn btn-secondary btn-sm"; b3.textContent = "WAV";
          b3.title = "导出音源（与字幕同时间轴）";
          b3.addEventListener("click", function () { exportWav(f.name); });
          btns.appendChild(b3);
        }
        row.appendChild(info); row.appendChild(btns);
        exportList.appendChild(row);
      });
    }).catch(function () { exportList.innerHTML = "<p class='hint'>加载失败。</p>"; });
  }

  // ---- 术语表 ----
  function openGlossary() {
    glossaryModal.classList.remove("hidden");
    glossaryText.value = "加载中 …";
    call("get_glossary").then(function (d) {
      glossaryText.value = JSON.stringify(d.data || {}, null, 2);
      glossaryPath.textContent = d.path || "";
    }).catch(function () { glossaryText.value = "{}"; });
  }

  function saveGlossary() {
    var data;
    try { data = JSON.parse(glossaryText.value); }
    catch (e) { addLog("术语表 JSON 格式错误：" + e.message, "error"); return; }
    post("/api/glossary", data, function (r) {
      if (r.ok) { addLog("术语表已保存 → " + r.path, "ok"); glossaryModal.classList.add("hidden"); }
      else addLog("保存失败：" + r.error, "error");
    });
  }

  // ---- 绑定 ----
  $("btn-settings").addEventListener("click", function () {
    openDrawer();
    // 悬浮窗内面板也能改样式：每次打开抽屉从引擎重读一次，避免旧值覆盖新设置
    loadConfig();
  });
  bindAutoSave();
  $("btn-drawer-close").addEventListener("click", closeDrawer);
  scrim.addEventListener("click", closeDrawer);

  btnStart.addEventListener("click", function () {
    if (!$("sel-provider").value || !$("sel-asr").value) {
      addLog("界面配置尚未加载完成，请稍候再试", "warn");
      return;
    }
    post("/api/config", collectConfig(), function (r) {
      if (!r.ok) { addLog("保存配置失败：" + r.error, "error"); return; }
      syncOverlay();
      post("/api/start", {}, function (r) {
        if (r.ok) addLog("已开始翻译", "ok"); else addLog(r.error || "启动失败", "error");
        refreshState();
      });
    });
  });
  btnStop.addEventListener("click", function () { post("/api/stop", {}, function () { addLog("已停止"); refreshState(); }); });
  btnPause.addEventListener("click", function () { post("/api/pause", {}, function (r) { addLog(r.paused ? "已暂停" : "已继续"); refreshState(); }); });

  // ---- 录制：选择起始句 ----
  function doStartRecord(params) {
    post("/api/record/start", params || {}, function (r) {
      recordModal.classList.add("hidden");
      if (r.ok) {
        setRecordState(true, 0);
        addLog("开始录制" + (params && params.from_ts ? "（从所选句回溯音源与文字）" : ""), "ok");
      } else addLog(r.error || "开始录制失败", "error");
    });
  }

  function openRecordModal() {
    recordModal.classList.remove("hidden");
    recordList.innerHTML = "<p class='hint'>加载中 …</p>";
    prebufHint.textContent = "";
    call("record_prebuffer").then(function (d) {
      recordList.innerHTML = "";
      if (d && d.available) {
        prebufHint.textContent =
          "提前音源缓冲已就绪（最近 " + (d.window_sec || 0) + " 秒）。点击任意一句：音源与文字从该句同步回填；选择更早的句子时音频从缓冲起点开始（文字齐全）。";
        (d.sentences || []).slice().reverse().forEach(function (s) {
          var row = document.createElement("div");
          row.className = "sent-item";
          var tsEl = document.createElement("div");
          tsEl.className = "sent-ts";
          var dt = new Date((s.ts || 0) * 1000);
          tsEl.textContent = pad2(dt.getHours()) + ":" + pad2(dt.getMinutes()) + ":" + pad2(dt.getSeconds());
          var tx = document.createElement("div");
          tx.className = "sent-text";
          tx.textContent = (s.tgt || s.src || "").slice(0, 60) || "（空）";
          row.appendChild(tsEl);
          row.appendChild(tx);
          row.addEventListener("click", function () { doStartRecord({ from_ts: s.ts }); });
          recordList.appendChild(row);
        });
        if (!recordList.children.length) {
          recordList.innerHTML = "<p class='hint'>缓冲窗口内还没有字幕句，可从现在开始录制。</p>";
        }
      } else {
        prebufHint.textContent =
          "提前音源缓冲未启用或翻译未运行：仍可从现在开始录制。可在「设置 → 录制」开启缓冲（改后需重开翻译生效）。";
      }
    }).catch(function () {
      recordList.innerHTML = "";
      prebufHint.textContent = "无法读取提前缓冲状态，可从现在开始录制。";
    });
  }

  btnRecord.addEventListener("click", function () {
    if (recording) {
      post("/api/record/stop", {}, function (r) {
        if (!r.ok) addLog(r.error || "停止录制失败", "error");
        else addLog("录制已保存（" + (r.count || 0) + " 句" + (r.wav ? " · 含音源" : "") + "）", "ok");
        refreshState();
      });
    } else {
      openRecordModal();
    }
  });
  $("btn-record-now").addEventListener("click", function () { doStartRecord({}); });
  $("btn-record-cancel").addEventListener("click", function () { recordModal.classList.add("hidden"); });

  btnSummary.addEventListener("click", function () {
    btnSummary.disabled = true; btnSummary.textContent = "生成中 …";
    post("/api/summary", {}, function (r) {
      if (!r.ok) { addLog(r.error || "生成失败", "error"); btnSummary.disabled = false; btnSummary.textContent = "会议纪要"; }
    });
  });

  $("btn-refresh-dev").addEventListener("click", function () { loadDevices(); addLog("已刷新设备列表"); });
  $("btn-test-out").addEventListener("click", function () {
    var idx = $("sel-output").value;
    if (idx === "") return;
    post("/api/devices/test", { index: parseInt(idx, 10) }, function (r) {
      addLog(r.ok ? "已播放测试音" : r.error, r.ok ? "ok" : "error");
    });
  });
  $("sel-provider").addEventListener("change", function () {
    var p = $("sel-provider").value;
    refreshModelOptions("mt", p, "", true).then(function () { scheduleAutoSave(); });
  });
  $("sel-sum-provider").addEventListener("change", function () {
    var p = $("sel-sum-provider").value;
    updateSummaryModelState();
    var cur = p === "translator" ? "models/llm/hy-mt3-7b-Q4_K_M.gguf" : "";
    refreshModelOptions("summary", p, cur, p !== "translator").then(function () { scheduleAutoSave(); });
  });
  $("btn-refresh-model").addEventListener("click", function () {
    var p = $("sel-provider").value;
    refreshModelOptions("mt", p, $("sel-model").value, true).then(function () {
      addLog("已刷新翻译模型列表", "ok");
    });
  });
  $("btn-refresh-sum-model").addEventListener("click", function () {
    var p = $("sel-sum-provider").value;
    refreshModelOptions("summary", p, $("sel-sum-model").value, true).then(function () {
      addLog("已刷新纪要模型列表", "ok");
    });
  });
  $("btn-save").addEventListener("click", function () {
    post("/api/config", collectConfig(), function (r) {
      if (r.ok) { addLog("配置已保存", "ok"); syncOverlay(); }
      else addLog("保存失败：" + r.error, "error");
    });
  });
  $("btn-export").addEventListener("click", openExport);
  $("btn-glossary").addEventListener("click", openGlossary);
  $("btn-glossary-save").addEventListener("click", saveGlossary);
  $("btn-quit").addEventListener("click", function () {
    invoke("app_quit").catch(function () {});
  });
  $("btn-open-records").addEventListener("click", function () {
    invoke("open_records_dir").catch(function (e) {
      addLog("打开录制目录失败：" + (e && e.message ? e.message : e), "error");
    });
  });
  $("btn-choose-components").addEventListener("click", chooseComponentsDir);
  btnInstallComponents.addEventListener("click", installComponents);
  btnGuideRefresh.addEventListener("click", function () {
    refreshComponentsInfo().then(function () { addLog("已重新检测组件完整性", "info"); });
  });
  btnGuideClose.addEventListener("click", function () {
    guideDismissed = true;
    missingModal.classList.add("hidden");
    if (!guideAllInstalled) {
      addLog("已暂缓安装组件：可随时在「设置 → 组件完整性」重新打开", "warn");
    }
  });
  $("btn-components").addEventListener("click", function () {
    closeDrawer();
    openGuide("manage");
  });

  $("btn-summary-close").addEventListener("click", function () { summaryModal.classList.add("hidden"); });
  $("btn-summary-download").addEventListener("click", downloadSummary);
  $("btn-export-close").addEventListener("click", function () { exportModal.classList.add("hidden"); });
  $("btn-glossary-close").addEventListener("click", function () { glossaryModal.classList.add("hidden"); });

  [summaryModal, exportModal, glossaryModal, recordModal].forEach(function (m) {
    m.addEventListener("click", function (e) { if (e.target === m) m.classList.add("hidden"); });
  });

  // ---- 启动 ----
  connect();
  invoke("components_status").then(function (r: any) {
    if (!r) return;
    renderComponents(r);
    if (r.installing) {
      installingComponents = true;
      if (r.progress) applyProgress(r.progress);
    }
    var missingAny = Array.isArray(r.components) && r.components.some(function (c) { return !c.installed; });
    if (!r.ok || missingAny) {
      showMissingComponents(r.error || "部分组件尚未安装");
    } else if (r.missing && r.missing.length) {
      addLog("组件提示：缺少 " + r.missing.join("、") + "（不影响启动，但翻译/纪要可能不可用）", "warn");
    }
  }).catch(function () {});
  loadDevices();
  loadConfig();
  refreshState();
  // 兜底：若引擎 ready 事件在页面订阅前就已发出，页面会错过它导致下拉全空；
  // 这里轮询重试，直到配置加载成功（下拉有选项）为止。
  var bootTries = 0;
  var bootTimer = setInterval(function () {
    bootTries += 1;
    var ok = ($("sel-provider") as HTMLSelectElement).options.length > 0 &&
             ($("sel-asr") as HTMLSelectElement).options.length > 0;
    if (ok || bootTries > 40) { clearInterval(bootTimer); return; }
    loadDevices();
    loadConfig();
    refreshState();
    syncOverlay();
  }, 1500);
  setInterval(refreshState, 3000);
})();
