import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";

export default defineConfig({
  plugins: [react()],
  build: {
    outDir: path.resolve(__dirname, "../src/overtone/web_dist"),
    emptyOutDir: true,
    sourcemap: false,
    // Keep native ES2021+ logical assignment (`||=`): esbuild's ES2020 lowering drops the `let`
    // binding in @xterm/xterm's `requestMode` (DECRQM), throwing ReferenceError on vim and codex.
    target: "es2022",
  },
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8798",
      "/ws": { target: "ws://127.0.0.1:8798", ws: true },
    },
  },
});
