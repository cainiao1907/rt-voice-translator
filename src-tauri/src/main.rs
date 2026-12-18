// 实时语音翻译 —— Tauri 2 壳
//
// 职责：
//   1. 启动/监控 Python sidecar（stdio JSONL），崩溃自动重启（最多 3 次，1/2/4s 退避）；
//   2. 把前端的 engine_call 命令转成 JSON 行发给 sidecar，并把响应（按 id）返回；
//   3. 把 sidecar 事件（subtitle/log/status/...）转发为 Tauri 事件 engine-event；
//   4. 退出时先 shutdown，再 taskkill /T /F 杀整棵进程树（连带 llama-server / Ollama 自启进程）。

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::Duration;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager};

/// 显示并聚焦主窗口（托盘左键 / 单实例二次启动）。
fn show_main(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("main") {
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
    }
}

struct EngineState {
    stdin: Mutex<Option<ChildStdin>>,
    pending: Mutex<HashMap<u64, mpsc::Sender<Value>>>,
    next_id: AtomicU64,
    pid: AtomicU32,
    shutting_down: AtomicBool,
}

#[allow(dead_code)]
struct EngineLaunch {
    program: PathBuf,
    args: Vec<String>,
    app_dir: PathBuf,
    data_dir: PathBuf,
}

/// 去掉 Windows `\\?\` 逐字前缀（CTranslate2/PyInstaller 对 verbatim 路径不友好）。
fn clean_path(p: PathBuf) -> PathBuf {
    let s = p.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{}", rest))
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        PathBuf::from(rest)
    } else {
        p
    }
}

fn project_root_candidates() -> Vec<PathBuf> {
    let mut v: Vec<PathBuf> = Vec::new();
    if let Ok(p) = std::env::var("RT_PROJECT_ROOT") {
        v.push(PathBuf::from(p));
    }
    if let Ok(cwd) = std::env::current_dir() {
        v.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = clean_path(exe).parent().map(|p| p.to_path_buf());
        for _ in 0..6 {
            if let Some(p) = cur {
                v.push(p.clone());
                cur = p.parent().map(|q| q.to_path_buf());
            } else {
                break;
            }
        }
    }
    v.into_iter().map(clean_path).collect()
}

fn env_path(name: &str) -> Option<PathBuf> {
    std::env::var(name).ok().map(|v| clean_path(PathBuf::from(v)))
}

/// 轻量安装器场景：壳与组件分离，用户首次引导选择的「组件目录」持久化在
/// %APPDATA%\com.rtvoicetranslator.desktop\components.json
fn components_file() -> Option<PathBuf> {
    let appdata = std::env::var("APPDATA").ok()?;
    Some(
        PathBuf::from(appdata)
            .join("com.rtvoicetranslator.desktop")
            .join("components.json"),
    )
}

fn load_components_dir() -> Option<PathBuf> {
    let p = components_file()?;
    let txt = std::fs::read_to_string(p).ok()?;
    let v: Value = serde_json::from_str(&txt).ok()?;
    let dir = v.get("app_dir").and_then(|x| x.as_str())?.trim().to_string();
    if dir.is_empty() {
        None
    } else {
        Some(clean_path(PathBuf::from(dir)))
    }
}

fn save_components_dir(dir: &Path) -> Result<(), String> {
    let p = components_file().ok_or_else(|| "无法定位 APPDATA 目录".to_string())?;
    if let Some(parent) = p.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("创建配置目录失败：{e}"))?;
    }
    let data = json!({ "app_dir": dir.to_string_lossy().to_string() });
    std::fs::write(&p, serde_json::to_string_pretty(&data).unwrap_or_default())
        .map_err(|e| format!("保存组件目录失败：{e}"))
}

/// 检查组件完整度（engine 必须存在；runtime/llama、models/llm 缺失仅作提示）
fn inspect_components(app_dir: &Path) -> Vec<String> {
    let mut miss: Vec<String> = Vec::new();
    if !app_dir.join("engine").join("rt_engine.exe").is_file() {
        miss.push("engine\\rt_engine.exe".to_string());
    }
    if !app_dir.join("runtime").join("llama").join("llama-server.exe").is_file() {
        miss.push("runtime\\llama\\llama-server.exe".to_string());
    }
    let models_dir = app_dir.join("models").join("llm");
    let has_gguf = std::fs::read_dir(&models_dir)
        .map(|rd| {
            rd.flatten()
                .any(|e| e.path().extension().map(|x| x == "gguf").unwrap_or(false))
        })
        .unwrap_or(false);
    if !has_gguf {
        miss.push("models\\llm\\*.gguf".to_string());
    }
    miss
}

// ===================== 组件清单 / 在线安装 =====================
const REMOTE_MANIFEST_URL: &str =
    "https://raw.githubusercontent.com/cainiao1907/rt-voice-translator/main/components/manifest.json";
const EMBEDDED_MANIFEST: &str = include_str!("../../components/manifest.json");
static COMPONENT_INSTALLING: AtomicBool = AtomicBool::new(false);
static COMPONENT_PROGRESS: Mutex<Option<Value>> = Mutex::new(None);

#[derive(Deserialize, Serialize, Clone)]
struct ComponentManifest {
    #[serde(default)]
    version: String,
    #[serde(default)]
    components: Vec<ComponentDef>,
}

#[derive(Deserialize, Serialize, Clone)]
struct ComponentDef {
    id: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    size: u64,
    #[serde(default)]
    files: Vec<String>,
    #[serde(default)]
    entries: Vec<EntryDef>,
    #[serde(default)]
    note: String,
}

#[derive(Deserialize, Serialize, Clone)]
#[serde(tag = "type", rename_all = "lowercase")]
enum EntryDef {
    Zip {
        #[serde(default)]
        url: String,
        #[serde(default)]
        urls: Vec<String>,
        size: u64,
        #[serde(default)]
        sha256: String,
        #[serde(default)]
        name: String,
        /// 解压目标子目录（相对组件根目录）；空 = 根目录
        #[serde(default)]
        target: String,
    },
    /// 单文件直下（HuggingFace / 开源镜像等），支持多 URL 回退与断点续传
    File {
        target: String,
        #[serde(default)]
        urls: Vec<String>,
        size: u64,
        #[serde(default)]
        sha256: String,
        #[serde(default)]
        source: String,
    },
    Split {
        target: String,
        files: Vec<PartDef>,
        #[serde(default)]
        size: u64,
        #[serde(default)]
        sha256: String,
    },
}

fn entry_urls(url: &str, urls: &[String]) -> Vec<String> {
    let mut v: Vec<String> = urls
        .iter()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    if v.is_empty() && !url.trim().is_empty() {
        v.push(url.trim().to_string());
    }
    v
}

#[derive(Deserialize, Serialize, Clone)]
struct PartDef {
    url: String,
    size: u64,
    #[serde(default)]
    sha256: String,
}

fn load_component_manifest(allow_remote: bool) -> ComponentManifest {
    if allow_remote {
        if let Ok(cli) = reqwest::blocking::Client::builder()
            .connect_timeout(Duration::from_secs(8))
            .timeout(Duration::from_secs(15))
            .user_agent("rt-voice-translator-installer/0.1.0")
            .build()
        {
            let url = std::env::var("RT_COMPONENTS_MANIFEST_URL")
                .ok()
                .filter(|s| !s.trim().is_empty())
                .unwrap_or_else(|| REMOTE_MANIFEST_URL.to_string());
            if let Ok(resp) = cli.get(&url).send() {
                if resp.status().is_success() {
                    if let Ok(text) = resp.text() {
                        if let Ok(m) = serde_json::from_str::<ComponentManifest>(&text) {
                            if !m.components.is_empty() {
                                return m;
                            }
                        }
                    }
                }
            }
        }
    }
    serde_json::from_str::<ComponentManifest>(EMBEDDED_MANIFEST).unwrap_or(ComponentManifest {
        version: "0".into(),
        components: Vec::new(),
    })
}

fn exe_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .map(clean_path)
        .and_then(|p| p.parent().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."))
}

/// 组件安装落点：显式覆盖 > exe 同级已有 engine > 持久化选择的组件目录 > exe 同级。
fn components_root() -> PathBuf {
    if let Some(v) = env_path("RT_COMPONENTS_DIR") {
        return v;
    }
    let dir = exe_dir();
    if dir.join("engine").join("rt_engine.exe").is_file() {
        return dir;
    }
    if let Some(d) = load_components_dir() {
        return d;
    }
    dir
}

fn required_file_sizes(c: &ComponentDef) -> HashMap<String, u64> {
    let mut m: HashMap<String, u64> = HashMap::new();
    for e in &c.entries {
        if let EntryDef::File { target, size, .. } = e {
            m.insert(target.clone(), *size);
        }
    }
    m
}

fn component_missing_files(root: &Path, c: &ComponentDef) -> Vec<String> {
    let sizes = required_file_sizes(c);
    c.files
        .iter()
        .filter(|f| match std::fs::metadata(root.join(f)) {
            Ok(meta) if meta.is_file() => match sizes.get(*f) {
                // HF 大文件按清单大小校验，避免把中断的半截文件当成已安装
                Some(expected) => meta.len() != *expected,
                None => false,
            },
            _ => true,
        })
        .cloned()
        .collect()
}

fn component_installed(root: &Path, c: &ComponentDef) -> bool {
    !c.files.is_empty() && component_missing_files(root, c).is_empty()
}

fn build_components_payload(root: &Path, m: &ComponentManifest) -> Vec<Value> {
    m.components
        .iter()
        .map(|c| {
            let miss = component_missing_files(root, c);
            json!({
                "id": c.id,
                "title": c.title,
                "size": c.size,
                "note": c.note,
                "missing_files": miss,
                "installed": !c.files.is_empty() && miss.is_empty(),
            })
        })
        .collect()
}

fn hex_digest(data: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(data.len() * 2);
    for b in data {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

fn sha256_file(path: &Path) -> Result<String, String> {
    let mut f = File::open(path).map_err(|e| format!("打开文件失败 {}：{e}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    loop {
        let n = f.read(&mut buf).map_err(|e| format!("读取文件失败：{e}"))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex_digest(&hasher.finalize()))
}

#[derive(Clone)]
struct ProgressCtx {
    app: AppHandle,
    component: String,
    title: String,
    total: u64,
}

impl ProgressCtx {
    fn emit(&self, phase: &str, file: &str, done: u64, file_done: u64, file_total: u64) {
        let payload = json!({
            "component": self.component,
            "title": self.title,
            "phase": phase,
            "file": file,
            "done": done,
            "total": self.total,
            "file_done": file_done,
            "file_total": file_total,
        });
        if let Ok(mut g) = COMPONENT_PROGRESS.lock() {
            *g = Some(payload.clone());
        }
        let _ = self.app.emit("components-progress", payload);
    }
}

fn download_asset(
    client: &reqwest::blocking::Client,
    dest: &Path,
    urls: &[String],
    size: u64,
    sha256: &str,
    ctx: &ProgressCtx,
    base_done: u64,
    label: &str,
) -> Result<(), String> {
    if urls.is_empty() {
        return Err(format!("没有可用的下载地址：{label}"));
    }
    if let Some(parent) = dest.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("创建下载目录失败：{e}"))?;
    }
    // 已存在且完整：校验通过则直接复用（断点续传/重试场景）
    if let Ok(meta) = std::fs::metadata(dest) {
        let len = meta.len();
        if len == size {
            if sha256.is_empty()
                || sha256_file(dest)
                    .map(|h| h.eq_ignore_ascii_case(sha256))
                    .unwrap_or(false)
            {
                ctx.emit("download", label, base_done + size, size, size);
                return Ok(());
            }
            let _ = std::fs::remove_file(dest);
        } else if len > size {
            let _ = std::fs::remove_file(dest);
        }
    }
    let mut last_err = String::new();
    let attempts = urls.len() * 3;
    for attempt in 0..attempts {
        let url = &urls[attempt % urls.len()];
        let existing = std::fs::metadata(dest).map(|m| m.len()).unwrap_or(0);
        if existing > size {
            let _ = std::fs::remove_file(dest);
        }
        let existing = std::fs::metadata(dest).map(|m| m.len()).unwrap_or(0);
        let mut req = client.get(url);
        if existing > 0 {
            req = req.header("Range", format!("bytes={}-", existing));
        }
        let resp = match req.send() {
            Ok(r) => r,
            Err(e) => {
                last_err = format!("连接下载源失败：{e}");
                std::thread::sleep(Duration::from_millis(900));
                continue;
            }
        };
        let status = resp.status();
        if !status.is_success() {
            last_err = format!("下载失败 HTTP {}：{label}", status.as_u16());
            std::thread::sleep(Duration::from_millis(600));
            continue;
        }
        let resumed = existing > 0 && status.as_u16() == 206;
        let mut file = if resumed {
            std::fs::OpenOptions::new()
                .append(true)
                .open(dest)
                .map_err(|e| format!("打开下载文件失败：{e}"))?
        } else {
            File::create(dest).map_err(|e| format!("创建下载文件失败：{e}"))?
        };
        let mut downloaded = if resumed { existing } else { 0 };
        let mut reader = resp;
        let mut buf = vec![0u8; 1024 * 1024];
        let mut last_emit = std::time::Instant::now();
        let mut read_err: Option<String> = None;
        loop {
            match reader.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    if let Err(e) = file.write_all(&buf[..n]) {
                        read_err = Some(format!("写入下载文件失败：{e}"));
                        break;
                    }
                    downloaded += n as u64;
                    if downloaded > size {
                        read_err = Some("下载数据超出预期大小".to_string());
                        break;
                    }
                    if last_emit.elapsed() >= Duration::from_millis(350) {
                        ctx.emit(
                            "download",
                            label,
                            base_done + downloaded,
                            downloaded,
                            size,
                        );
                        last_emit = std::time::Instant::now();
                    }
                }
                Err(e) => {
                    read_err = Some(format!("读取下载流失败：{e}"));
                    break;
                }
            }
        }
        drop(file);
        if let Some(e) = read_err {
            last_err = e;
            if downloaded > size || (existing > 0 && !resumed) {
                let _ = std::fs::remove_file(dest);
            }
            std::thread::sleep(Duration::from_millis(800));
            continue;
        }
        let final_len = std::fs::metadata(dest).map(|m| m.len()).unwrap_or(0);
        if final_len < size {
            last_err = format!("下载不完整（{final_len}/{size}）：{label}");
            std::thread::sleep(Duration::from_millis(800));
            continue;
        }
        if final_len > size {
            last_err = "下载大小超出预期".to_string();
            let _ = std::fs::remove_file(dest);
            continue;
        }
        ctx.emit("verify", label, base_done + size, size, size);
        if !sha256.is_empty() {
            match sha256_file(dest) {
                Ok(h) if h.eq_ignore_ascii_case(sha256) => {}
                Ok(_) => {
                    last_err = format!("校验失败（SHA256 不匹配）：{label}");
                    let _ = std::fs::remove_file(dest);
                    continue;
                }
                Err(e) => {
                    last_err = e;
                    continue;
                }
            }
        }
        ctx.emit("download", label, base_done + size, size, size);
        return Ok(());
    }
    Err(if last_err.is_empty() {
        format!("下载失败：{label}")
    } else {
        last_err
    })
}

fn extract_zip(
    ctx: &ProgressCtx,
    zip_path: &Path,
    root: &Path,
    base_done: u64,
) -> Result<(), String> {
    let file = File::open(zip_path).map_err(|e| format!("打开压缩包失败：{e}"))?;
    let mut archive =
        zip::ZipArchive::new(file).map_err(|e| format!("读取压缩包失败：{e}"))?;
    let total = archive.len();
    for i in 0..total {
        let mut entry = archive
            .by_index(i)
            .map_err(|e| format!("读取压缩项失败：{e}"))?;
        let rel = match entry.enclosed_name() {
            Some(p) => p.to_path_buf(),
            None => continue,
        };
        let out_path = root.join(&rel);
        if entry.is_dir() {
            std::fs::create_dir_all(&out_path).map_err(|e| format!("创建目录失败：{e}"))?;
        } else {
            if let Some(parent) = out_path.parent() {
                std::fs::create_dir_all(parent).map_err(|e| format!("创建目录失败：{e}"))?;
            }
            let mut out = File::create(&out_path)
                .map_err(|e| format!("写入文件失败 {}：{e}", out_path.display()))?;
            std::io::copy(&mut entry, &mut out).map_err(|e| format!("解压写入失败：{e}"))?;
        }
        if i % 20 == 0 || i + 1 == total {
            let label = rel.to_string_lossy().to_string();
            ctx.emit(
                "extract",
                &label,
                base_done,
                (i as u64) + 1,
                total as u64,
            );
        }
    }
    Ok(())
}

fn combine_parts(parts: &[PathBuf], out: &Path, expected_sha: &str) -> Result<(), String> {
    let mut out_f = File::create(out).map_err(|e| format!("创建合并文件失败：{e}"))?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    for p in parts {
        let mut f = File::open(p).map_err(|e| format!("打开分卷失败 {}：{e}", p.display()))?;
        loop {
            let n = f.read(&mut buf).map_err(|e| format!("读取分卷失败：{e}"))?;
            if n == 0 {
                break;
            }
            hasher.update(&buf[..n]);
            out_f
                .write_all(&buf[..n])
                .map_err(|e| format!("写入合并文件失败：{e}"))?;
        }
    }
    out_f.flush().map_err(|e| format!("写入合并文件失败：{e}"))?;
    drop(out_f);
    if !expected_sha.is_empty() {
        let got = hex_digest(&hasher.finalize());
        if !got.eq_ignore_ascii_case(expected_sha) {
            let _ = std::fs::remove_file(out);
            return Err("合并后 SHA256 校验失败".to_string());
        }
    }
    Ok(())
}

fn entry_total_size(e: &EntryDef) -> u64 {
    match e {
        EntryDef::Zip { size, .. } => *size,
        EntryDef::File { size, .. } => *size,
        EntryDef::Split { files, size, .. } => {
            if *size > 0 {
                *size
            } else {
                files.iter().map(|f| f.size).sum()
            }
        }
    }
}

fn run_component_install(app: &AppHandle) -> Result<(), String> {
    let manifest = load_component_manifest(true);
    if manifest.components.is_empty() {
        return Err("组件清单为空：无法获取下载清单".to_string());
    }
    let root = components_root();
    std::fs::create_dir_all(&root).map_err(|e| format!("创建组件目录失败：{e}"))?;
    let pending: Vec<&ComponentDef> = manifest
        .components
        .iter()
        .filter(|c| !component_installed(&root, c) && !c.entries.is_empty())
        .collect();
    if pending.is_empty() {
        return Ok(());
    }
    let overall_total: u64 = pending
        .iter()
        .map(|c| {
            let s: u64 = c.entries.iter().map(entry_total_size).sum();
            if s > 0 {
                s
            } else {
                c.size
            }
        })
        .sum();
    let client = reqwest::blocking::Client::builder()
        .connect_timeout(Duration::from_secs(20))
        .user_agent("rt-voice-translator-installer/0.1.0")
        .build()
        .map_err(|e| format!("初始化下载器失败：{e}"))?;
    let dl_dir = root.join(".downloads");
    std::fs::create_dir_all(&dl_dir).map_err(|e| format!("创建临时下载目录失败：{e}"))?;
    let mut base_done: u64 = 0;
    for c in pending {
        let ctx = ProgressCtx {
            app: app.clone(),
            component: c.id.clone(),
            title: c.title.clone(),
            total: overall_total,
        };
        ctx.emit("start", "", base_done, 0, 0);
        for entry in &c.entries {
            match entry {
                EntryDef::Zip {
                    url,
                    urls,
                    size,
                    sha256,
                    name,
                    target,
                } => {
                    let url_list = entry_urls(url, urls);
                    let first_url = url_list.first().cloned().unwrap_or_default();
                    let raw_name = if name.is_empty() {
                        first_url.rsplit('/').next().unwrap_or("package.zip")
                    } else {
                        name.as_str()
                    };
                    let fname: String = raw_name
                        .chars()
                        .map(|ch| {
                            if ch.is_ascii_alphanumeric() || ch == '.' || ch == '-' || ch == '_' {
                                ch
                            } else {
                                '_'
                            }
                        })
                        .collect();
                    let dest = dl_dir.join(&fname);
                    download_asset(&client, &dest, &url_list, *size, sha256, &ctx, base_done, &fname)?;
                    ctx.emit("extract", &fname, base_done + *size, 0, 0);
                    let extract_root = if target.trim().is_empty() {
                        root.clone()
                    } else {
                        let t = root.join(target.trim());
                        std::fs::create_dir_all(&t).map_err(|e| format!("创建解压目录失败：{e}"))?;
                        t
                    };
                    extract_zip(&ctx, &dest, &extract_root, base_done + *size)?;
                    let _ = std::fs::remove_file(&dest);
                    base_done += *size;
                }
                EntryDef::File {
                    target,
                    urls,
                    size,
                    sha256,
                    source: _,
                } => {
                    let url_list = entry_urls("", urls);
                    let dest = root.join(target);
                    let label = target.rsplit('/').next().unwrap_or(target.as_str());
                    let already_ok = std::fs::metadata(&dest)
                        .map(|m| m.is_file() && m.len() == *size)
                        .unwrap_or(false);
                    if already_ok {
                        ctx.emit("download", label, base_done + *size, *size, *size);
                        base_done += *size;
                    } else {
                        // 先下到临时文件，校验通过后再原子替换到目标路径，
                        // 避免中断/部分写入被完整性检测误判为“已安装”
                        let tmp_name: String = format!("file-{}.part", target.replace(['/', '\\'], "_"));
                        let tmp = dl_dir.join(&tmp_name);
                        download_asset(
                            &client,
                            &tmp,
                            &url_list,
                            *size,
                            sha256,
                            &ctx,
                            base_done,
                            label,
                        )?;
                        if let Some(parent) = dest.parent() {
                            std::fs::create_dir_all(parent)
                                .map_err(|e| format!("创建模型目录失败：{e}"))?;
                        }
                        if dest.exists() {
                            let _ = std::fs::remove_file(&dest);
                        }
                        std::fs::rename(&tmp, &dest)
                            .map_err(|e| format!("移动文件失败 {}：{e}", dest.display()))?;
                        base_done += *size;
                    }
                }
                EntryDef::Split {
                    target,
                    files,
                    size,
                    sha256,
                } => {
                    let entry_size = entry_total_size(entry).max(*size);
                    let safe: String = target
                        .chars()
                        .map(|ch| {
                            if ch.is_ascii_alphanumeric() || ch == '.' || ch == '-' || ch == '_' {
                                ch
                            } else {
                                '_'
                            }
                        })
                        .collect();
                    let mut part_paths: Vec<PathBuf> = Vec::new();
                    let mut part_base = base_done;
                    for (pi, part) in files.iter().enumerate() {
                        let pname = format!("{}.{}.part", safe, pi + 1);
                        let pdest = dl_dir.join(&pname);
                        let plabel = format!("{target} [{}/{}]", pi + 1, files.len());
                        ctx.emit("download", &plabel, part_base, 0, part.size);
                        download_asset(
                            &client,
                            &pdest,
                            &[part.url.clone()],
                            part.size,
                            &part.sha256,
                            &ctx,
                            part_base,
                            &plabel,
                        )?;
                        part_base += part.size;
                        part_paths.push(pdest);
                    }
                    let out_path = root.join(target);
                    if let Some(parent) = out_path.parent() {
                        std::fs::create_dir_all(parent)
                            .map_err(|e| format!("创建模型目录失败：{e}"))?;
                    }
                    let tmp_out = out_path.with_extension("downloading");
                    ctx.emit("verify", target, base_done + entry_size, entry_size, entry_size);
                    combine_parts(&part_paths, &tmp_out, sha256)?;
                    std::fs::rename(&tmp_out, &out_path)
                        .map_err(|e| format!("移动文件失败 {}：{e}", out_path.display()))?;
                    for p in &part_paths {
                        let _ = std::fs::remove_file(p);
                    }
                    base_done += entry_size;
                }
            }
        }
        let miss = component_missing_files(&root, c);
        if !miss.is_empty() {
            return Err(format!(
                "组件「{}」安装后仍缺少文件：{}",
                c.title,
                miss.join("、")
            ));
        }
    }
    // 清理空临时目录（若还有残留分卷会保留，便于重试续传）
    let _ = std::fs::remove_dir(&dl_dir);
    ctx_final_progress(app, overall_total);
    Ok(())
}

fn ctx_final_progress(app: &AppHandle, total: u64) {
    let payload = json!({
        "component": "",
        "title": "全部完成",
        "phase": "done",
        "file": "",
        "done": total,
        "total": total,
        "file_done": total,
        "file_total": total,
    });
    if let Ok(mut g) = COMPONENT_PROGRESS.lock() {
        *g = Some(payload.clone());
    }
    let _ = app.emit("components-progress", payload);
}

fn resolve_engine(app: &AppHandle) -> Result<EngineLaunch, String> {
    // 1) 显式环境变量指定 sidecar 可执行文件
    if let Ok(exe_path) = std::env::var("RT_ENGINE_EXE") {
        let exe = clean_path(PathBuf::from(&exe_path));
        if exe.is_file() {
            let app_dir = env_path("RT_APP_DIR").unwrap_or_else(|| {
                exe.parent().unwrap_or(Path::new(".")).to_path_buf()
            });
            let data_dir = env_path("RT_DATA_DIR").unwrap_or_else(|| app_dir.join("data"));
            let args = vec![
                "--data-dir".to_string(),
                data_dir.to_string_lossy().to_string(),
                "--app-dir".to_string(),
                app_dir.to_string_lossy().to_string(),
            ];
            return Ok(EngineLaunch { program: exe, args, app_dir, data_dir });
        }
    }

    // 2) 打包的 sidecar：<绿色包根>/engine/rt_engine.exe 或 <resources>/engine/rt_engine.exe
    let mut exe_candidates: Vec<PathBuf> = Vec::new();
    if let Ok(res) = app.path().resource_dir() {
        exe_candidates.push(clean_path(res).join("engine").join("rt_engine.exe"));
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = clean_path(exe).parent().map(|p| p.to_path_buf()) {
            exe_candidates.push(dir.join("engine").join("rt_engine.exe"));
            exe_candidates.push(dir.join("resources").join("engine").join("rt_engine.exe"));
        }
    }
    for cand in exe_candidates {
        if cand.is_file() {
            let mut root = cand
                .parent()
                .and_then(|p| p.parent())
                .map(|p| p.to_path_buf())
                .unwrap_or_else(|| cand.parent().unwrap_or(Path::new(".")).to_path_buf());
            if root.file_name().map(|n| n == "resources").unwrap_or(false) {
                root = root.parent().unwrap_or(&root).to_path_buf();
            }
            let app_dir = clean_path(root);
            let data_dir = env_path("RT_DATA_DIR").unwrap_or_else(|| app_dir.join("data"));
            let args = vec![
                "--data-dir".to_string(),
                data_dir.to_string_lossy().to_string(),
                "--app-dir".to_string(),
                app_dir.to_string_lossy().to_string(),
            ];
            return Ok(EngineLaunch { program: cand, args, app_dir, data_dir });
        }
    }

    // 2.5) 轻量安装器：壳单独安装，组件目录由首次引导选择并持久化
    if let Some(root) = load_components_dir() {
        let cand = root.join("engine").join("rt_engine.exe");
        if cand.is_file() {
            let app_dir = clean_path(root);
            let data_dir = env_path("RT_DATA_DIR").unwrap_or_else(|| app_dir.join("data"));
            let args = vec![
                "--data-dir".to_string(),
                data_dir.to_string_lossy().to_string(),
                "--app-dir".to_string(),
                app_dir.to_string_lossy().to_string(),
            ];
            return Ok(EngineLaunch { program: cand, args, app_dir, data_dir });
        }
    }

    // 3) 开发模式：项目根目录的 .venv + engine/main.py
    for root in project_root_candidates() {
        let script = root.join("engine").join("main.py");
        if script.is_file() {
            let py = root.join(".venv").join("Scripts").join("python.exe");
            let program = if py.is_file() { py } else { PathBuf::from("python") };
            let app_dir = root.clone();
            let data_dir = env_path("RT_DATA_DIR").unwrap_or_else(|| root.clone());
            let args = vec![
                script.to_string_lossy().to_string(),
                "--data-dir".to_string(),
                data_dir.to_string_lossy().to_string(),
                "--app-dir".to_string(),
                app_dir.to_string_lossy().to_string(),
            ];
            return Ok(EngineLaunch { program, args, app_dir, data_dir });
        }
    }
    Err("未找到引擎：缺少 engine/rt_engine.exe（打包版）或 engine/main.py（开发版）".to_string())
}

fn spawn_once(app: &AppHandle, st: &Arc<EngineState>) -> Result<Child, String> {
    let launch = resolve_engine(app)?;
    let _ = std::fs::create_dir_all(&launch.data_dir);
    let log_dir = launch.data_dir.join("logs");
    let _ = std::fs::create_dir_all(&log_dir);
    let log_path = log_dir.join("engine_stderr.log");

    let mut cmd = Command::new(&launch.program);
    cmd.args(&launch.args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x08000000); // CREATE_NO_WINDOW
    }
    let mut child = cmd.spawn().map_err(|e| format!("启动引擎失败：{e}"))?;
    let pid = child.id();
    st.pid.store(pid, Ordering::SeqCst);

    let stdin = child.stdin.take().ok_or_else(|| "无法获取引擎 stdin".to_string())?;
    *st.stdin.lock().unwrap() = Some(stdin);
    let stdout = child.stdout.take().ok_or_else(|| "无法获取引擎 stdout".to_string())?;
    let stderr = child.stderr.take().ok_or_else(|| "无法获取引擎 stderr".to_string())?;

    // stdout：协议 JSONL（响应按 id 路由；事件 emit 到前端）
    let app_out = app.clone();
    let st_out = st.clone();
    std::thread::spawn(move || {
        let reader = BufReader::new(stdout);
        for line in reader.lines() {
            let line = match line {
                Ok(l) => l,
                Err(_) => break,
            };
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            let v: Value = match serde_json::from_str(line) {
                Ok(v) => v,
                Err(_) => continue,
            };
            if let Some(id) = v.get("id").and_then(|x| x.as_u64()) {
                if let Some(tx) = st_out.pending.lock().unwrap().remove(&id) {
                    let _ = tx.send(v);
                }
            } else if let Some(ev) = v.get("event").and_then(|x| x.as_str()) {
                let data = v.get("data").cloned().unwrap_or(Value::Null);
                if ev == "engine_ready" {
                    let _ = app_out.emit("engine-status", json!({"status": "ready", "pid": pid}));
                }
                let _ = app_out.emit("engine-event", data);
            }
        }
    });

    // stderr：落日志文件（便于排查冻结/启动问题）
    std::thread::spawn(move || {
        let reader = BufReader::new(stderr);
        let mut f = std::fs::OpenOptions::new().create(true).append(true).open(&log_path).ok();
        for line in reader.lines() {
            if let Ok(l) = line {
                if let Some(file) = f.as_mut() {
                    let _ = writeln!(file, "{}", l);
                }
            }
        }
    });

    Ok(child)
}

fn fail_pending(st: &Arc<EngineState>, msg: &str) {
    let mut p = st.pending.lock().unwrap();
    for (_, tx) in p.drain() {
        let _ = tx.send(json!({"ok": false, "error": msg}));
    }
}

fn run_supervisor(app: AppHandle, st: Arc<EngineState>) {
    std::thread::spawn(move || {
        let mut fails: u32 = 0;
        loop {
            if st.shutting_down.load(Ordering::SeqCst) {
                break;
            }
            match spawn_once(&app, &st) {
                Ok(mut child) => {
                    let status = child.wait();
                    st.stdin.lock().unwrap().take();
                    st.pid.store(0, Ordering::SeqCst);
                    fail_pending(&st, "引擎进程已退出");
                    if st.shutting_down.load(Ordering::SeqCst) {
                        break;
                    }
                    let code = status.ok().and_then(|s| s.code()).unwrap_or(-1);
                    let _ = app.emit("engine-status", json!({"status": "exited", "code": code}));
                    fails += 1;
                }
                Err(e) => {
                    if e.starts_with("未找到引擎") {
                        // 轻量安装壳：尚未指定组件目录（或组件未就位）。
                        // 不计入失败次数，持续重试；用户通过引导选定目录后自动拉起。
                        let _ = app.emit(
                            "engine-status",
                            json!({"status": "missing_components", "error": e}),
                        );
                        std::thread::sleep(Duration::from_millis(1200));
                        continue;
                    }
                    let _ = app.emit("engine-status", json!({"status": "failed", "error": e}));
                    fails += 1;
                }
            }
            if fails > 3 {
                let _ = app.emit("engine-status", json!({"status": "failed", "error": "引擎多次启动失败，已停止重试"}));
                break;
            }
            let backoff = 1u64 << (fails.min(3) - 1); // 1s / 2s / 4s
            let _ = app.emit("engine-status", json!({"status": "restarting", "retry": fails, "delay": backoff}));
            std::thread::sleep(Duration::from_secs(backoff));
        }
    });
}

fn shutdown_engine(st: &Arc<EngineState>) {
    st.shutting_down.store(true, Ordering::SeqCst);
    // 1) 先发 shutdown，让 sidecar 正常停 worker / unload 翻译后端
    if let Some(mut stdin) = st.stdin.lock().unwrap().take() {
        let _ = stdin.write_all(b"{\"id\":0,\"cmd\":\"shutdown\",\"params\":{}}\n");
        let _ = stdin.flush();
        drop(stdin);
    }
    std::thread::sleep(Duration::from_millis(700));
    // 2) 整棵进程树强杀（连带 llama-server 子进程）
    let pid = st.pid.swap(0, Ordering::SeqCst);
    if pid != 0 {
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            let _ = Command::new("taskkill")
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .creation_flags(0x08000000)
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
        }
        #[cfg(not(windows))]
        {
            let _ = Command::new("kill").args(["-9", &pid.to_string()]).status();
        }
    }
    fail_pending(st, "引擎已关闭");
}

fn call_engine_blocking(st: &Arc<EngineState>, cmd: &str, params: Value) -> Result<Value, String> {
    let id = st.next_id.fetch_add(1, Ordering::SeqCst);
    let (tx, rx) = mpsc::channel::<Value>();
    st.pending.lock().unwrap().insert(id, tx);
    let params = if params.is_null() { json!({}) } else { params };
    let line = json!({"id": id, "cmd": cmd, "params": params}).to_string() + "\n";
    let write_res: Result<(), String> = {
        let mut guard = st.stdin.lock().unwrap();
        match guard.as_mut() {
            Some(stdin) => {
                let w = stdin
                    .write_all(line.as_bytes())
                    .and_then(|_| stdin.flush())
                    .map_err(|e| format!("写入引擎失败：{e}"));
                w
            }
            None => Err("引擎未启动（可能正在重启）".to_string()),
        }
    };
    if let Err(e) = write_res {
        st.pending.lock().unwrap().remove(&id);
        return Err(e);
    }
    let recv = rx.recv_timeout(Duration::from_secs(180));
    st.pending.lock().unwrap().remove(&id);
    match recv {
        Ok(resp) => {
            if resp.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
                Ok(resp.get("data").cloned().unwrap_or(Value::Null))
            } else {
                Err(resp
                    .get("error")
                    .and_then(|v| v.as_str())
                    .unwrap_or("引擎处理失败")
                    .to_string())
            }
        }
        Err(_) => Err("引擎响应超时".to_string()),
    }
}

#[tauri::command]
async fn engine_call(
    state: tauri::State<'_, Arc<EngineState>>,
    cmd: String,
    params: Option<Value>,
) -> Result<Value, String> {
    let st: Arc<EngineState> = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || {
        call_engine_blocking(&st, &cmd, params.unwrap_or(Value::Null))
    })
    .await
    .map_err(|e| format!("内部错误：{e}"))?
}

#[tauri::command]
fn write_text_file(path: String, content: String) -> Result<(), String> {
    std::fs::write(&path, content.as_bytes()).map_err(|e| format!("写入失败：{e}"))
}

/// 设置抽屉「退出程序」→ 优雅退出：触发 Exit 事件，保存窗口状态并停止 sidecar。
#[tauri::command]
fn app_quit(app: tauri::AppHandle) {
    app.exit(0);
}

/// 查询当前组件状态（前端启动/弹窗时调用，弥补错过早期 missing 事件的情况）。
#[tauri::command]
fn components_status(app: AppHandle) -> Value {
    let manifest = load_component_manifest(false);
    let root = components_root();
    let components = build_components_payload(&root, &manifest);
    let complete = !manifest.components.is_empty()
        && manifest
            .components
            .iter()
            .all(|c| component_installed(&root, c));
    let installing = COMPONENT_INSTALLING.load(Ordering::SeqCst);
    let progress = COMPONENT_PROGRESS
        .lock()
        .ok()
        .and_then(|g| g.clone());
    match resolve_engine(&app) {
        Ok(l) => {
            let miss = inspect_components(&l.app_dir);
            json!({
                "ok": true,
                "app_dir": l.app_dir.to_string_lossy(),
                "data_dir": l.data_dir.to_string_lossy(),
                "root": root.to_string_lossy(),
                "missing": miss,
                "complete": complete,
                "installing": installing,
                "progress": progress,
                "manifest_version": manifest.version,
                "components": components,
            })
        }
        Err(e) => json!({
            "ok": false,
            "error": e,
            "root": root.to_string_lossy(),
            "complete": complete,
            "installing": installing,
            "progress": progress,
            "manifest_version": manifest.version,
            "components": components,
        }),
    }
}

/// 后台下载并安装缺失组件，进度通过 components-progress 事件推送。
#[tauri::command]
fn install_components(app: AppHandle) -> Result<Value, String> {
    if COMPONENT_INSTALLING.swap(true, Ordering::SeqCst) {
        return Err("组件正在安装中，请稍候".to_string());
    }
    if let Ok(mut g) = COMPONENT_PROGRESS.lock() {
        *g = None;
    }
    let app2 = app.clone();
    std::thread::spawn(move || {
        let res = run_component_install(&app2);
        COMPONENT_INSTALLING.store(false, Ordering::SeqCst);
        match res {
            Ok(()) => {
                let _ = app2.emit("components-done", json!({ "ok": true }));
            }
            Err(e) => {
                if let Ok(mut g) = COMPONENT_PROGRESS.lock() {
                    let mut payload = g.clone().unwrap_or_else(|| json!({}));
                    if let Some(obj) = payload.as_object_mut() {
                        obj.insert("phase".into(), json!("error"));
                        obj.insert("error".into(), json!(e));
                    }
                    *g = Some(payload);
                }
                let _ = app2.emit("components-done", json!({ "ok": false, "error": e }));
            }
        }
    });
    Ok(json!({ "started": true }))
}

/// 首次引导：保存用户选择的组件目录（绿色包根目录 / 含 engine 的目录）。
#[tauri::command]
fn set_components_dir(path: String) -> Result<Value, String> {
    let raw = path.trim();
    if raw.is_empty() {
        return Err("未选择目录".to_string());
    }
    let dir = clean_path(PathBuf::from(raw));
    if !dir.is_dir() {
        return Err("所选目录不存在".to_string());
    }
    // 支持选择绿色包根目录；若选中了父目录且其下有唯一 RT-Voice-Translator 子目录也兼容
    let candidate = if dir.join("engine").join("rt_engine.exe").is_file() {
        dir.clone()
    } else {
        let sub = dir.join("RT-Voice-Translator");
        if sub.join("engine").join("rt_engine.exe").is_file() {
            sub
        } else {
            return Err(
                "该目录下未找到 engine\\rt_engine.exe。请选择完整组件包（绿色包）的根目录"
                    .to_string(),
            );
        }
    };
    save_components_dir(&candidate)?;
    let missing = inspect_components(&candidate);
    Ok(json!({
        "ok": true,
        "app_dir": candidate.to_string_lossy(),
        "missing": missing,
    }))
}

/// 打开录制目录（托盘菜单与设置按钮共用）。
fn open_records_dir_impl(app: &AppHandle) {
    let st: Arc<EngineState> = app.state::<Arc<EngineState>>().inner().clone();
    let cfg_dir = call_engine_blocking(&st, "get_config", Value::Null)
        .ok()
        .and_then(|cfg| {
            cfg.pointer("/record/dir")
                .and_then(|v| v.as_str())
                .map(|s| s.trim().to_string())
        })
        .filter(|s| !s.is_empty());
    let dir = match cfg_dir {
        Some(s) => PathBuf::from(s),
        None => match resolve_engine(app) {
            Ok(l) => l.data_dir.join("cache").join("records"),
            Err(_) => return,
        },
    };
    let _ = std::fs::create_dir_all(&dir);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("explorer")
            .arg(&dir)
            .creation_flags(0x08000000)
            .spawn();
    }
    #[cfg(not(windows))]
    {
        let _ = Command::new("xdg-open").arg(&dir).spawn();
    }
}

/// 桌面悬浮翻译窗：按引擎配置显示/隐藏/更新（悬浮窗在 tauri.conf.json 中预创建为隐藏）。
/// 注意不能在同步命令里用 WebviewWindowBuilder 创建窗口（会阻塞主线程事件循环导致全应用 IPC 卡死），
/// 因此这里只操作已存在的窗口，并且本命令是 async（引擎查询放 spawn_blocking）。
#[tauri::command]
async fn sync_overlay(app: AppHandle) -> Result<Value, String> {
    let st: Arc<EngineState> = app.state::<Arc<EngineState>>().inner().clone();
    let cfg = tauri::async_runtime::spawn_blocking(move || {
        call_engine_blocking(&st, "get_config", Value::Null)
    })
    .await
    .map_err(|e| format!("内部错误：{e}"))?
    .map_err(|e| format!("读取配置失败：{e}"))?;
    let ov = cfg.get("overlay").cloned().unwrap_or(json!({}));
    let enabled = ov.get("enabled").and_then(|v| v.as_bool()).unwrap_or(false);
    let width = ov
        .get("width")
        .and_then(|v| v.as_f64())
        .unwrap_or(1000.0)
        .clamp(320.0, 1600.0);
    let height = ov
        .get("height")
        .and_then(|v| v.as_f64())
        .unwrap_or(220.0)
        .clamp(120.0, 900.0);
    let locked = ov.get("locked").and_then(|v| v.as_bool()).unwrap_or(false);

    match app.get_webview_window("overlay") {
        Some(w) => {
            let _ = w.set_size(tauri::LogicalSize::new(width, height));
            let _ = w.set_ignore_cursor_events(locked);
            let _ = w.emit("overlay-config", ov.clone());
            if enabled {
                let _ = w.show();
            } else {
                let was_visible = w.is_visible().unwrap_or(false);
                let _ = w.hide();
                if was_visible {
                    let _ = app.emit("overlay-closed", json!({ "ok": true }));
                }
            }
            Ok(json!({ "ok": true, "visible": enabled }))
        }
        None => Ok(json!({ "ok": false, "error": "未找到悬浮窗（请检查安装包版本）" })),
    }
}

/// 临时调整悬浮窗高度（打开歌词设置面板时保证面板完整可见；不写入配置）。
#[tauri::command]
fn set_overlay_height(app: AppHandle, height: f64) -> Result<Value, String> {
    if let Some(w) = app.get_webview_window("overlay") {
        let h = height.clamp(120.0, 760.0);
        let sz = w.inner_size().map_err(|e| e.to_string())?;
        let scale = w.scale_factor().unwrap_or(1.0);
        let width = sz.width as f64 / scale;
        let _ = w.set_size(tauri::LogicalSize::new(width, h));
        return Ok(json!({ "ok": true, "height": h }));
    }
    Ok(json!({ "ok": false }))
}

/// 导出录制文件（WAV 是二进制且可能很大，不走文本通道；源限制在录制目录内）。
#[tauri::command]
async fn export_record_file(app: AppHandle, name: String, dest: String) -> Result<Value, String> {
    let name = name.trim().to_string();
    if name.is_empty() || name.contains('\\') || name.contains('/') || name.contains("..") {
        return Err("非法文件名".to_string());
    }
    let st: Arc<EngineState> = app.state::<Arc<EngineState>>().inner().clone();
    let app2 = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        let dir: PathBuf = call_engine_blocking(&st, "get_config", Value::Null)
            .ok()
            .and_then(|cfg| {
                cfg.pointer("/record/dir")
                    .and_then(|v| v.as_str())
                    .map(|s| PathBuf::from(s))
            })
            .or_else(|| {
                resolve_engine(&app2)
                    .ok()
                    .map(|l| l.data_dir.join("cache").join("records"))
            })
            .ok_or_else(|| "无法定位录制目录".to_string())?;
        let dir_canon = dir
            .canonicalize()
            .map_err(|_| "录制目录不存在".to_string())?;
        let src = dir.join(&name);
        let src_canon = src.canonicalize().map_err(|_| "文件不存在".to_string())?;
        if !src_canon.starts_with(&dir_canon) {
            return Err("文件不在录制目录内".to_string());
        }
        let dest = clean_path(PathBuf::from(dest.trim()));
        if dest.as_os_str().is_empty() {
            return Err("目标路径无效".to_string());
        }
        std::fs::copy(&src_canon, &dest)
            .map(|n| json!({ "ok": true, "bytes": n }))
            .map_err(|e| format!("复制失败：{e}"))
    })
    .await
    .map_err(|e| format!("内部错误：{e}"))?
}

#[tauri::command]
fn open_records_dir(app: AppHandle) {
    std::thread::spawn(move || open_records_dir_impl(&app));
}

fn main() {
    // 更新绿色包时旧进程仍锁定 rt-translator.old.exe；新进程启动时顺手清理残留
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let old = dir.join("rt-translator.old.exe");
            if old.is_file() {
                let _ = std::fs::remove_file(&old);
            }
        }
    }
    let engine = Arc::new(EngineState {
        stdin: Mutex::new(None),
        pending: Mutex::new(HashMap::new()),
        next_id: AtomicU64::new(1),
        pid: AtomicU32::new(0),
        shutting_down: AtomicBool::new(false),
    });
    let engine_setup = engine.clone();
    let engine_exit = engine.clone();

    let app = tauri::Builder::default()
        // single-instance 必须最先注册：重复启动时聚焦已有窗口，第二实例直接退出
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main(app);
        }))
        .plugin(tauri_plugin_dialog::init())
        // 窗口位置/大小记忆（关闭按钮隐藏到托盘时也会在退出阶段保存）
        .plugin(tauri_plugin_window_state::Builder::default().build())
        .manage(engine.clone())
        .invoke_handler(tauri::generate_handler![
            engine_call,
            write_text_file,
            app_quit,
            components_status,
            set_components_dir,
            open_records_dir,
            install_components,
            sync_overlay,
            set_overlay_height,
            export_record_file
        ])
        .on_window_event(|window, event| {
            // 主窗口关闭按钮 → 隐藏到系统托盘继续运行；真正退出走托盘菜单「退出」
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" {
                    let _ = window.hide();
                    api.prevent_close();
                } else if window.label() == "overlay" {
                    // 悬浮窗关闭请求 → 只隐藏，并把配置同步为关闭、通知主界面取消勾选
                    let _ = window.hide();
                    api.prevent_close();
                    let app = window.app_handle().clone();
                    let _ = app.emit("overlay-closed", json!({ "ok": true }));
                    std::thread::spawn(move || {
                        if let Some(st) = app.try_state::<Arc<EngineState>>() {
                            let st = st.inner().clone();
                            let _ = call_engine_blocking(
                                &st,
                                "update_config",
                                json!({"config": {"overlay": {"enabled": false}}}),
                            );
                        }
                    });
                }
            }
        })
        .setup(move |app| {
            let handle = app.handle().clone();
            run_supervisor(handle, engine_setup.clone());

            // 系统托盘：左键显示主窗口；右键菜单「显示主窗口 / 暂停·继续 / 打开录制目录 / 退出」
            let show_item = MenuItem::with_id(app, "show", "显示主窗口", true, None::<&str>)?;
            let pause_item =
                MenuItem::with_id(app, "pause", "暂停 / 继续翻译", true, None::<&str>)?;
            let records_item =
                MenuItem::with_id(app, "records", "打开录制目录", true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
            let sep1 = PredefinedMenuItem::separator(app)?;
            let sep2 = PredefinedMenuItem::separator(app)?;
            let menu = Menu::new(app)?;
            menu.append(&show_item)?;
            menu.append(&sep1)?;
            menu.append(&pause_item)?;
            menu.append(&records_item)?;
            menu.append(&sep2)?;
            menu.append(&quit_item)?;

            let mut tray = TrayIconBuilder::with_id("main-tray")
                .tooltip("实时语音翻译")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "show" => show_main(app),
                    "pause" => {
                        let app2 = app.clone();
                        std::thread::spawn(move || {
                            let st: Arc<EngineState> =
                                app2.state::<Arc<EngineState>>().inner().clone();
                            match call_engine_blocking(&st, "pause_toggle", Value::Null) {
                                Ok(v) => {
                                    let paused = v
                                        .get("paused")
                                        .and_then(|x| x.as_bool())
                                        .unwrap_or(false);
                                    let _ = app2.emit("tray-action", json!({
                                        "action": "pause",
                                        "paused": paused,
                                    }));
                                    let msg = if paused {
                                        "已暂停翻译（托盘）"
                                    } else {
                                        "已继续翻译（托盘）"
                                    };
                                    let _ = app2.emit("engine-event", json!({
                                        "type": "log",
                                        "msg": msg,
                                        "level": "info",
                                    }));
                                }
                                Err(e) => {
                                    let _ = app2.emit("engine-event", json!({
                                        "type": "log",
                                        "msg": format!("托盘切换暂停失败：{e}"),
                                        "level": "warn",
                                    }));
                                }
                            }
                        });
                    }
                    "records" => {
                        let app2 = app.clone();
                        std::thread::spawn(move || open_records_dir_impl(&app2));
                    }
                    "quit" => app.exit(0),
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_main(tray.app_handle());
                    }
                });
            if let Some(icon) = app.default_window_icon().cloned() {
                tray = tray.icon(icon);
            } else {
                tray = tray.icon(tauri::image::Image::from_bytes(include_bytes!(
                    "../icons/32x32.png"
                ))?);
            }
            tray.build(app)?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application");

    app.run(move |_app_handle, event| {
        if let tauri::RunEvent::Exit = event {
            shutdown_engine(&engine_exit);
        }
    });
}
