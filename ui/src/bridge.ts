// bridge.ts —— 前端与 Tauri 壳 / Python sidecar 的通信桥
//
// 旧 Web 版走 fetch("/api/...") + EventSource("/api/events")；
// Tauri 版走 Rust 命令 engine_call（stdio JSONL 到 Python sidecar）+ 事件 engine-event。
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";

export interface EngineEvent {
  type: string;
  [key: string]: any;
}

/** 调用 sidecar 命令；成功返回 data，失败抛出 Error(message)。 */
export async function call<T = any>(cmd: string, params: Record<string, any> = {}): Promise<T> {
  return (await invoke<T>("engine_call", { cmd, params })) as T;
}

/** 订阅 sidecar 事件（subtitle/log/status/record_state/summary_done/...）。 */
export async function onEngineEvent(cb: (ev: EngineEvent) => void): Promise<() => void> {
  return await listen<EngineEvent>("engine-event", (e) => cb(e.payload));
}

/** 订阅 sidecar 生命周期状态（ready/exited/restarting/failed）。 */
export async function onEngineStatus(cb: (st: any) => void): Promise<() => void> {
  return await listen<any>("engine-status", (e) => cb(e.payload));
}
