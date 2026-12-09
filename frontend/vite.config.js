import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The backend serves the production build at /app (see docs/FRONTEND.md).
// In development, Vite proxies the API to the local backend on 127.0.0.1:8001.
// The proxy rewrites Host (changeOrigin) so the backend's Host allowlist accepts it,
// and sends Origin: http://127.0.0.1:8001 so the OriginGuard sees a same-origin request.
const BACKEND = "http://127.0.0.1:8001";
const proxied = ["/chat", "/sessions", "/conversations", "/memories", "/health", "/voice"];

export default defineConfig({
  base: "/app/",
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    proxy: Object.fromEntries(
      proxied.map((path) => [
        path,
        { target: BACKEND, changeOrigin: true, headers: { Origin: BACKEND } },
      ]),
    ),
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    // No inline scripts or styles: the backend's CSP is script-src 'self'; style-src 'self'.
    assetsInlineLimit: 0,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.js"],
    restoreMocks: true,
  },
});
