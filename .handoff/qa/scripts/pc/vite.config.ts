/**
 * QA 起包用 Vite 配置（电脑端，仓库外临时文件）。
 *
 * 仓库 frontend/vite.config.ts 只服务 Tauri 开发；本文件复制它的代理面并追加：
 * - 监听 0.0.0.0（测试可在自己机器的浏览器里打开）；
 * - 同源代理到后端，避免浏览器里的 localhost 指向测试自己的电脑；
 * - 预置一条连接档案 + 临时令牌（走前端已实现的测试存储缝，仓库代码零改动）。
 *
 * 依赖解析：本文件在 <qa>/scripts/pc/ 下，裸包导入按同目录的 node_modules 解析。
 * start-pc.sh 会自动把 $QA_REPO/frontend/node_modules 软链过来。
 *
 * 环境变量：QA_REPO（补丁落地后的仓库根）、QA_BACKEND、QA_TOKEN、QA_PC_PORT。
 */
import path from 'node:path'

import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { defineConfig } from 'vite'

const REPO = process.env.QA_REPO || process.cwd()
const BACKEND = process.env.QA_BACKEND || 'http://127.0.0.1:8800'
const TOKEN = process.env.QA_TOKEN || ''
const PORT = Number(process.env.QA_PC_PORT || 5173)
const PROFILE_ID = 'prf_qa'

const seed = `(function () {
  try {
    var origin = location.origin && location.origin.indexOf('http') === 0
      ? location.origin
      : 'http://localhost:${PORT}';
    var key = 'assistant.connectionProfiles';
    var existing = localStorage.getItem(key);
    if (!existing || existing === '[]') {
      localStorage.setItem(key, JSON.stringify([{
        id: '${PROFILE_ID}',
        name: 'QA 后端',
        base_url: origin,
        server_id: '',
        last_used: new Date().toISOString(),
        credential_ref: 'keyring://my-ai-assistant.connection/${PROFILE_ID}'
      }]));
      localStorage.setItem('assistant.activeProfileId', '${PROFILE_ID}');
    }
    localStorage.setItem('assistant.test.secureToken.${PROFILE_ID}', ${JSON.stringify(TOKEN)});
  } catch (error) { /* 存储不可用时保持原样 */ }
})();`

const seedPlugin = {
  name: 'qa-seed-connection',
  transformIndexHtml() {
    return [{ tag: 'script', children: seed, injectTo: 'head-prepend' as const }]
  },
}

export default defineConfig({
  root: path.resolve(REPO, 'frontend'),
  base: './',
  plugins: [vue(), tailwindcss(), seedPlugin],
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
      // 后端品牌文件（改名/换头像后由后端静态根提供）；不代理会被 SPA 回退成
      // HTML，前端按缺失处理，导致改名/头像被误判为未生效。
      '/brand.json': BACKEND,
    },
  },
})
