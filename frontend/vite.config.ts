import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'node:path'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: { '@': path.resolve(__dirname, './src') },
  },
  build: {
    // Cache shared dependencies independently of changes to the workspace.
    rollupOptions: {
      output: {
        manualChunks: {
          react: ['react', 'react-dom'],
          markdown: ['react-markdown', 'remark-gfm'],
        },
      },
    },
  },
  server: {
    port: 5173,
    proxy: {
      // 前端统一请求 /api/*，dev 阶段由 Vite 转发到本地 FastAPI。
      // 默认 8080 与 backend/.env.example 的 API_PORT 一致；8000 是同机 ai-sql-agent 的端口。
      '/api': {
        target: process.env.VITE_API_URL || 'http://localhost:8080',
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api/, ''),
      },
      // 侧栏「API 文档」指向 /api/docs。FastAPI 那张 Swagger 页里写死的是
      // 绝对路径 `url: '/openapi.json'`（不带 /api 前缀），落在前端源上会被
      // SPA 兜底成 index.html —— 200 + text/html，Swagger 拿到 HTML 当 JSON 解，
      // 报 "Failed to load API definition"。所以规格文件本身也要转发。
      // 生产侧的同一处修复在 docker/templates/default.conf.template。
      '/openapi.json': {
        target: process.env.VITE_API_URL || 'http://localhost:8080',
        changeOrigin: true,
      },
      // 数据页面（SQL Agent）。本机直跑的 SQL Agent 默认关着鉴权，这里不带 Key；
      // 生产上由控制台的 nginx 在服务端加（docker/templates/default.conf.template）。
      // 8000 是 SQL Agent 本机直跑的端口；生产的那个只在 Docker 的 sql-net 上，宿主机连不到。
      '/sql-api': {
        target: process.env.VITE_API_URL || 'http://localhost:8080',
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
  },
})
