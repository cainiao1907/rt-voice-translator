/* app.js —— 本地 Web 界面：全部功能接入 */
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
  var SUMMARY_PROVIDERS = [["ollama", "本地 Ollama"], ["openai", "云 API"], ["translator", "复用翻译模型"]];
  var SPEAKERS = ["", "说话人1 ", "说话人2 ", "说话人3 ", "说话人4 ", "说话人5 ", "说话人6 "];

  var $ = function (id) { return document.getElementById(id); };
  var RT_TOKEN = (function () {
    var m = document.querySelector('meta[name="rt-token"]');
    return m ? m.content : "";
  })();

  var elSubtitles = $("subtitles"), elEmpty = $("empty"), elLog = $("log");
  var elStatus = $("status"), elStatusDot = elStatus.querySelector(".status-dot"), elStatusText = $("status-text");
  var btnStart = $("btn-start"), btnStop = $("btn-stop"), btnPause = $("btn-pause");
  var btnRecord = $("btn-record"), btnSummary = $("btn-summary");
  var drawer = $("drawer"), scrim = $("scrim");

  var summaryModal = $("summary-modal"), summaryBody = $("summary-body"), summaryPath = $("summary-path");
  var exportModal = $("export-modal"), exportList = $("export-list");
  var glossaryModal = $("glossary-modal"), glossaryText = $("glossary-text"), glossaryPath = $("glossary-path");

  var partialEl = null, recording = false;
  var lastSummaryMd = "", lastSummaryPath = "";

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

  function post(url, body, cb) {
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-RT-Token": RT_TOKEN },
      body: JSON.stringify(body || {}),
    })
      .then(function (r) { return r.json(); })
      .then(cb || function () {})
      .catch(function (err) { addLog("请求失败：" + err, "error"); });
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

  function scrollBottom() { window.scrollTo({ top: document.body.scrollHeight, behavior: "smooth" }); }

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
    var blob = new Blob([lastSummaryMd], { type: "text/markdown;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url; a.download = lastSummaryPath ? lastSummaryPath.split(/[\\/]/).pop() : "会议纪要.md";
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  // ---- 事件流 ----
  function connect() {
    var es = new EventSource("/api/events");
    es.onmessage = function (e) { var ev; try { ev = JSON.parse(e.data); } catch (x) { return; } handleEvent(ev); };
    es.onerror = function () {};
  }

  function handleEvent(ev) {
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

  // ---- 载入设备 ----
  function loadDevices() {
    fetch("/api/devices").then(function (r) { return r.json(); }).then(function (d) {
      var selIn = $("sel-input"), selOut = $("sel-output");
      var curIn = selIn.value, curOut = selOut.value;
      selIn.innerHTML = ""; selOut.innerHTML = "";
      d.inputs.forEach(function (dev) {
        var o = document.createElement("option");
        o.value = dev.index; o.textContent = "#" + dev.index + " " + dev.name; selIn.appendChild(o);
      });
      d.outputs.forEach(function (dev) {
        var o = document.createElement("option");
        o.value = dev.index; o.textContent = "#" + dev.index + " " + dev.name; selOut.appendChild(o);
      });
      if (curIn) selIn.value = curIn;
      if (curOut) selOut.value = curOut;
    }).catch(function () {});
  }

  // ---- 载入配置 ----
  function loadConfig() {
    fetch("/api/config").then(function (r) { return r.json(); }).then(function (cfg) {
      var mt = cfg.mt || {}, asr = cfg.asr || {}, tts = cfg.tts || {}, sp = cfg.speaker || {}, q = cfg.queue || {}, sm = cfg.summary || {};
      fillSelect($("sel-src"), LANG_CHOICES, mt.source_lang || "auto");
      fillSelect($("sel-tgt"), LANG_CHOICES.filter(function (c) { return c[0] !== "auto"; }), mt.target_lang || "zh");
      fillSelect($("sel-asr"), ASR_CHOICES.map(function (v) { return [v, v]; }), asr.model || "large-v3-turbo");
      fillSelect($("sel-provider"), MT_PROVIDERS, mt.provider || "ollama");
      fillSelect($("sel-tts"), TTS_ENGINES, tts.engine || "auto");
      fillSelect($("sel-sum-provider"), SUMMARY_PROVIDERS, sm.provider || "ollama");

      $("inp-model").value = (mt.provider === "ollama") ? (mt.model || "") : (mt.provider === "llamacpp" ? (mt.llamacpp_model || "") : (mt.cloud_model || ""));
      $("inp-maxseg").value = asr.max_segment_sec != null ? asr.max_segment_sec : 8;
      $("chk-partial").checked = asr.partial_enabled !== false;
      $("chk-guard").checked = asr.hallucination_guard !== false;
      $("chk-speaker").checked = sp.enabled !== false;
      $("chk-simul").checked = !!asr.simul_mode;
      $("chk-speak").checked = tts.enabled !== false;
      $("inp-speed").value = (tts.speed != null ? tts.speed : 1.2) + "x";
      $("chk-auto-speed").checked = !!tts.auto_speed;
      $("chk-backlog-speed").checked = tts.backlog_speed_enabled !== false;
      $("inp-backlog").value = tts.backlog_threshold != null ? tts.backlog_threshold : 2;
      $("inp-sum-model").value = sm.model || "qwen2.5:7b";
      $("chk-sum-auto").checked = sm.enabled !== false;
      $("inp-pending").value = q.max_pending != null ? q.max_pending : 6;

      if (cfg.audio) {
        if (cfg.audio.input_device_index != null) $("sel-input").value = String(cfg.audio.input_device_index);
        if (cfg.audio.output_device_index != null) $("sel-output").value = String(cfg.audio.output_device_index);
      }
    }).catch(function () {});
  }

  // ---- 收集配置 ----
  function collectConfig() {
    var provider = $("sel-provider").value;
    var modelVal = $("inp-model").value.trim();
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
      },
      tts: {
        enabled: $("chk-speak").checked,
        engine: $("sel-tts").value,
        speed: parseFloat($("inp-speed").value) || 1.2,
        auto_speed: $("chk-auto-speed").checked,
        backlog_speed_enabled: $("chk-backlog-speed").checked,
        backlog_threshold: parseInt($("inp-backlog").value, 10) || 2,
      },
      summary: {
        provider: $("sel-sum-provider").value,
        model: $("inp-sum-model").value.trim() || "qwen2.5:7b",
        enabled: $("chk-sum-auto").checked,
      },
      queue: { max_pending: parseInt($("inp-pending").value, 10) || 6 },
    };
    if (provider === "ollama") cfg.mt.model = modelVal || "hy-mt3:7b";
    else if (provider === "llamacpp") cfg.mt.llamacpp_model = modelVal;
    else cfg.mt.cloud_model = modelVal;
    return cfg;
  }

  // ---- 状态同步 ----
  function refreshState() {
    fetch("/api/state").then(function (r) { return r.json(); }).then(function (s) {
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
    fetch("/api/record/files").then(function (r) { return r.json(); }).then(function (d) {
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
        var a1 = document.createElement("a");
        a1.className = "btn btn-secondary btn-sm"; a1.textContent = "TXT"; a1.href = "/api/download?name=" + encodeURIComponent(f.name);
        btns.appendChild(a1);
        if (f.has_srt) {
          var a2 = document.createElement("a");
          a2.className = "btn btn-secondary btn-sm"; a2.textContent = "SRT";
          a2.href = "/api/download?name=" + encodeURIComponent(f.name.replace(/\.txt$/, ".srt"));
          btns.appendChild(a2);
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
    fetch("/api/glossary").then(function (r) { return r.json(); }).then(function (d) {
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
  $("btn-settings").addEventListener("click", openDrawer);
  $("btn-drawer-close").addEventListener("click", closeDrawer);
  scrim.addEventListener("click", closeDrawer);

  btnStart.addEventListener("click", function () {
    post("/api/config", collectConfig(), function () {
      post("/api/start", {}, function (r) {
        if (r.ok) addLog("已开始翻译", "ok"); else addLog(r.error || "启动失败", "error");
        refreshState();
      });
    });
  });
  btnStop.addEventListener("click", function () { post("/api/stop", {}, function () { addLog("已停止"); refreshState(); }); });
  btnPause.addEventListener("click", function () { post("/api/pause", {}, function (r) { addLog(r.paused ? "已暂停" : "已继续"); refreshState(); }); });

  btnRecord.addEventListener("click", function () {
    if (recording) {
      post("/api/record/stop", {}, function (r) {
        if (!r.ok) addLog(r.error || "停止录制失败", "error");
        else addLog("录制已保存（" + (r.count || 0) + " 句）", "ok");
        refreshState();
      });
    } else {
      post("/api/record/start", {}, function (r) {
        if (r.ok) { setRecordState(true, 0); addLog("开始录制", "ok"); }
        else addLog(r.error || "开始录制失败", "error");
      });
    }
  });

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
  $("btn-refresh-model").addEventListener("click", function () {
    fetch("/api/models").then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { addLog("刷新模型失败：" + d.error, "error"); return; }
      var dl = document.getElementById("model-datalist");
      if (!dl) { dl = document.createElement("datalist"); dl.id = "model-datalist"; document.body.appendChild(dl); $("inp-model").setAttribute("list", "model-datalist"); }
      dl.innerHTML = "";
      (d.models || []).forEach(function (m) { var o = document.createElement("option"); o.value = m; dl.appendChild(o); });
      addLog("已刷新模型：" + (d.models || []).join(", "), "ok");
    });
  });
  $("btn-save").addEventListener("click", function () {
    post("/api/config", collectConfig(), function () { addLog("配置已保存", "ok"); });
  });
  $("btn-export").addEventListener("click", openExport);
  $("btn-glossary").addEventListener("click", openGlossary);
  $("btn-glossary-save").addEventListener("click", saveGlossary);

  $("btn-summary-close").addEventListener("click", function () { summaryModal.classList.add("hidden"); });
  $("btn-summary-download").addEventListener("click", downloadSummary);
  $("btn-export-close").addEventListener("click", function () { exportModal.classList.add("hidden"); });
  $("btn-glossary-close").addEventListener("click", function () { glossaryModal.classList.add("hidden"); });

  [summaryModal, exportModal, glossaryModal].forEach(function (m) {
    m.addEventListener("click", function (e) { if (e.target === m) m.classList.add("hidden"); });
  });

  // ---- 启动 ----
  loadDevices();
  loadConfig();
  refreshState();
  connect();
  setInterval(refreshState, 3000);
})();
