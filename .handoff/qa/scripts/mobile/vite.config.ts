/**
 * QA 起包用 Vite 配置（安卓界面，仓库外临时文件）。
 *
 * 仓库 mobile/vite.config.ts 没有 dev 代理（正式形态是 Capacitor WebView 直连后端）；
 * 本文件补一份与电脑端一致的 API/WS 同源代理，并预置服务器地址与临时令牌
 * （Capacitor Preferences 的浏览器回落存储）。
 *
 * 依赖解析：本文件在 <qa>/scripts/mobile/ 下，裸包导入按同目录的 node_modules 解析。
 * start-mobile.sh 会自动把 $QA_REPO/mobile/node_modules 软链过来。
 *
 * 环境变量：QA_REPO（补丁落地后的仓库根）、QA_BACKEND、QA_TOKEN、QA_MOBILE_PORT。
 */
import { readFileSync } from 'node:fs'
import path from 'node:path'

import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

const REPO = process.env.QA_REPO || process.cwd()
const ROOT = path.resolve(REPO, 'mobile')
const BACKEND = process.env.QA_BACKEND || 'http://127.0.0.1:8800'
const TOKEN = process.env.QA_TOKEN || ''
const PORT = Number(process.env.QA_MOBILE_PORT || 5180)
const VERSION = JSON.parse(readFileSync(path.join(ROOT, 'package.json'), 'utf-8')).version as string

const seed = `(function () {
  try {
    var origin = location.origin && location.origin.indexOf('http') === 0
      ? location.origin
      : 'http://localhost:${PORT}';
    var prefix = 'CapacitorStorage.';
    if (!localStorage.getItem(prefix + 'mobile.serverBase')) {
      localStorage.setItem(prefix + 'mobile.serverBase', origin);
    }
    localStorage.setItem(prefix + 'mobile.apiToken', ${JSON.stringify(TOKEN)});
  } catch (error) { /* 存储不可用时保持原样 */ }
})();`

const seedPlugin = {
  name: 'qa-seed-connection',
  transformIndexHtml() {
    return [{ tag: 'script', children: seed, injectTo: 'head-prepend' as const }]
  },
}

export default defineConfig({
  root: ROOT,
  base: './',
  // 与仓库 mobile/vite.config.ts 的构建期常量保持一致
  define: {
    __APP_VERSION__: JSON.stringify(VERSION),
  },
  plugins: [vue(), seedPlugin],
  server: {
    host: '0.0.0.0',
    port: PORT,
    strictPort: true,
    allowedHosts: true,
    proxy: {
      '/stream': { target: BACKEND, ws: true },
      '/chat': BACKEND,
      '/history': BACKEND,
      '/session': BACKEND,
      '/sessions': BACKEND,
      '/tasks': BACKEND,
      '/config': BACKEND,
      '/identity': BACKEND,
      '/files': BACKEND,
      '/knowledge': BACKEND,
      '/assets': BACKEND,
      '/audio': BACKEND,
      '/images': BACKEND,
      '/mcp': BACKEND,
      '/companion': BACKEND,
      '/memory': BACKEND,
      '/diary': BACKEND,
      '/soul': BACKEND,
      '/monitor': BACKEND,
      '/accounting': BACKEND,
      '/version': BACKEND,
      '/recall': BACKEND,
    },
  },
})
