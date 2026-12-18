/**
 * main.ts ——挂载入口（createAssistantApp().app.mount('#app')）。
 * 挂载目标存在性守卫：测试套件经 import.meta.glob 会装载本模块（无 #app DOM），
 * 守卫使其成为零副作用 no-op，保证 app.ts 首选缝之外的候选装载不炸。
 */
import { createAssistantApp } from './app'

const container = document.querySelector('#app')
if (container) {
  createAssistantApp().app.mount(container)
}
