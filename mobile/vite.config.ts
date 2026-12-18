/**
 * 移动端构建配置：Capacitor WebView 静态产物。
 * - base './'：产物内相对引用（WebView 本地服务直载）。
 * - dev 端口独立（5180），避免与桌面前端 5173 冲突。
 */
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

import pkg from './package.json'

export default defineConfig({
  base: './',
  plugins: [vue()],
  define: {
    __APP_VERSION__: JSON.stringify(pkg.version),
  },
  server: { port: 5180 },
  test: {
    environment: 'node',
    include: ['tests/**/*.test.ts'],
  },
})
