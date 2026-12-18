import { defineConfig } from "vite";
import { resolve } from "path";

// Tauri 期望固定端口；前端产物输出到 dist/ 供 tauri.conf.json 的 frontendDist 引用
export default defineConfig({
  clearScreen: false,
  server: {
    port: 5173,
    strictPort: true,
    host: "127.0.0.1",
  },
  build: {
    target: "es2021",
    outDir: "dist",
    emptyOutDir: true,
    rollupOptions: {
      input: {
        main: resolve(__dirname, "index.html"),
        overlay: resolve(__dirname, "overlay.html"),
      },
    },
  },
});
