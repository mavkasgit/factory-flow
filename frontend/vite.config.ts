import { createReadStream, existsSync, statSync, writeFileSync } from "node:fs"
import { extname, resolve, sep } from "node:path"
import { fileURLToPath, URL } from "node:url"
import react from "@vitejs/plugin-react"
import tailwindcss from "@tailwindcss/vite"
import { defineConfig, type Plugin, type ViteDevServer } from "vite"

const proxyTarget = process.env.VITE_PROXY_TARGET || "http://127.0.0.1:8012"

function appVersionPlugin(): Plugin {
  let buildId = "dev"
  return {
    name: "app-version",
    config(_config, { command }) {
      buildId = command === "build" ? String(Date.now()) : "dev"
      return {
        define: {
          __APP_BUILD_ID__: JSON.stringify(buildId),
        },
      }
    },
    closeBundle() {
      if (buildId === "dev") return
      const outDir = resolve(fileURLToPath(new URL(".", import.meta.url)), "dist")
      writeFileSync(resolve(outDir, "version.json"), JSON.stringify({ buildId }))
    },
  }
}

// Обзоры каталога (`npm run docs:reviews`) лежат в `data/reviews`, то есть вне
// корня Vite. Сайдбар dev-раздела ссылается на них как на `/reviews/<файл>`,
// поэтому в dev-стенде каталог отдаётся статикой: иначе Vite вернул бы SPA и
// ссылка открывала бы пустое приложение. В сборку это не попадает.
const REVIEWS_DIR = resolve(fileURLToPath(new URL(".", import.meta.url)), "../data/reviews")

// Полные файлы каталога (чертежи, фото) лежат в `data/storage-prod`. Обзоры
// ссылаются на них как на `/review-files/<путь>`: ссылку `file:///` Chrome со
// страницы, открытой по http, блокирует, и «открыть файл» не работает.
const REVIEW_FILES_DIR = process.env.KTM_STORAGE_ROOT
  ? resolve(process.env.KTM_STORAGE_ROOT)
  : resolve(fileURLToPath(new URL(".", import.meta.url)), "../data/storage-prod")

const REVIEWS_MIME: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".pdf": "application/pdf",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

function staticDir(server: ViteDevServer, prefix: string, dir: string): void {
  server.middlewares.use(prefix, (req, res, next) => {
    const pathname = decodeURIComponent((req.url ?? "/").split("?")[0])
    const file = resolve(dir, `.${pathname}`)
    // Граница — сам каталог с разделителем: `data/reviews-evil` не пройдёт.
    if (!file.startsWith(dir + sep) || !existsSync(file) || !statSync(file).isFile()) {
      return next()
    }
    res.setHeader("Content-Type", REVIEWS_MIME[extname(file).toLowerCase()] ?? "application/octet-stream")
    createReadStream(file).pipe(res)
  })
}

function catalogReviewsPlugin(): Plugin {
  return {
    name: "catalog-reviews",
    configureServer(server) {
      staticDir(server, "/reviews", REVIEWS_DIR)
      staticDir(server, "/review-files", REVIEW_FILES_DIR)
    },
  }
}

export default defineConfig({
  plugins: [react(), tailwindcss(), appVersionPlugin(), catalogReviewsPlugin()],
  resolve: {
    alias: {
      shared: fileURLToPath(new URL("./src/shared", import.meta.url)),
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    host: "0.0.0.0",
    // Порт фиксирован: LAN-ссылки (OPS_PUBLIC_IP:5172) и E2E жёстко завязаны
    // на 5172. Без strictPort Vite молча уезжает на 5173 — снаружи это выглядит
    // как «страница не найдена», хотя localhost ещё отвечает.
    port: 5172,
    strictPort: true,
    proxy: {
      "/api": {
        target: proxyTarget,
        changeOrigin: true,
      },
      "/static": {
        target: proxyTarget,
        changeOrigin: true,
      },
    },
  },
})
