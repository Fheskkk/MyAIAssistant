/**
 * Vitest 基线配置：轻量、零浏览器依赖。
 * - 仅跑 frontend/tests/**；jsdom 提供 localStorage/DOM；
 * - Vue 单文件组件经 @vitejs/plugin-vue 编译，组件测试不引入额外测试库。
 */
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [vue()],
  test: {
    environment: 'jsdom',
    include: ['tests/**/*.test.ts'],
    restoreMocks: true,
  },
})
