/**
 * 前端工程配置：Tauri 桌面客户端静态产物（浏览器不是支持入口）。
 * - base './'：产物内相对引用，Tauri（file:// / 自定义协议）可直载；
 * - 无 ASSISTANT_* 构建期注入：后端地址只来自连接档案。
 * - dev server/代理仅为开发调试工具，不属于受支持产品入口。
 */
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { defineConfig } from 'vite'

export default defineConfig({
  base: './',
  plugins: [vue(), tailwindcss()],
  server: {
    // dev 代理（仅 dev server 生效，build 零影响）：开发调试时把后端路由面
    // 转发到 8800，避免浏览器跨源；正式产品入口只有 Tauri。
    // /stream 为 WS（/stream/{session_id}）。/live2d（只放共享的 Cubism Core 运行库
    // live2dcubismcore.min.js）、/brand.json、*头像.png 是 public/ 静态位，不经代理。
    proxy: {
      '/stream': { target: 'http://127.0.0.1:8800', ws: true },
      '/chat': 'http://127.0.0.1:8800',
      '/history': 'http://127.0.0.1:8800',
      '/session': 'http://127.0.0.1:8800', //  POST /session 会话分配（前缀亦覆盖 /sessions）
      '/sessions': 'http://127.0.0.1:8800',
      '/tasks': 'http://127.0.0.1:8800', // 后台任务面板（GET /tasks）
      '/config': 'http://127.0.0.1:8800',
      '/identity': 'http://127.0.0.1:8800', // 服务端持久身份（server_id）
      '/files': 'http://127.0.0.1:8800',
      '/knowledge': 'http://127.0.0.1:8800', // 知识资料 PG 权威面（/knowledge/files）
      '/assets': 'http://127.0.0.1:8800',
      '/audio': 'http://127.0.0.1:8800',
      '/images': 'http://127.0.0.1:8800', //  图片入站（POST /images）
      '/mcp': 'http://127.0.0.1:8800',
      '/companion': 'http://127.0.0.1:8800',
      // dev 设施面：只读端点族同源转发（端点缺席时 SPA 回退返回 HTML →
      // 前端 JSON 解析报错横幅）
      '/memory': 'http://127.0.0.1:8800',
      '/diary': 'http://127.0.0.1:8800', // 内置日记知识库（/diary 路由族）
      '/notes': 'http://127.0.0.1:8800', // AI 的笔记（只读 /notes/tree、/notes/file）
      '/intentions': 'http://127.0.0.1:8800', // 安排（只读 /intentions/overview）
      '/soul': 'http://127.0.0.1:8800',
      // 后台监测只读端点族（设置中枢「监测」页进页拉取）
      '/monitor': 'http://127.0.0.1:8800',
    },
  },
})
