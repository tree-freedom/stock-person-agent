import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 部署到子路径（例如 /stock-agent/）时用 VITE_BASE 指定前缀。
declare const process: { env: Record<string, string | undefined> }
const base = process.env.VITE_BASE || '/'

// 本地开发时 /api 代理到本地后端（默认 http://127.0.0.1:8766，先运行 python app.py）。
const apiTarget = process.env.VITE_API_TARGET || 'http://127.0.0.1:8766'
const apiPrefix = process.env.VITE_API_PREFIX ?? ''
const apiProxy = {
  target: apiTarget,
  changeOrigin: true,
  secure: true,
  rewrite: (path: string) => `${apiPrefix}${path}`,
}

export default defineConfig({
  base,
  plugins: [react()],
  // 保留第三方依赖源码里的版权 / 许可注释（/*! ... */、@license），默认压缩会把它们去掉。
  esbuild: {
    legalComments: 'inline',
  },
  server: {
    port: 5173,
    proxy: {
      '/api': apiProxy,
      '/health': apiProxy,
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.indexOf('/node_modules/echarts/') >= 0 || id.indexOf('/node_modules/zrender/') >= 0) {
            return 'echarts'
          }
        },
      },
    },
  },
})
