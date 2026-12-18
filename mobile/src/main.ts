import { createApp } from 'vue'

import App from './App.vue'
import './style.css'
import { bootChat } from './stores/chat'
import { loadSettings } from './stores/settings'

async function bootstrap(): Promise<void> {
  // 先水合本地设置再挂载（避免首屏闪现"未配置"态）
  await loadSettings()
  createApp(App).mount('#app')
  void bootChat()
}

void bootstrap()
