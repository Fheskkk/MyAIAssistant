/**
 * router ——hash 路由（createWebHashHistory——Tauri file:// 兼容
 * + 相对 base 语义稳定：导航只改 hash，页面路径不变，'./' 相对解析全程成立）。
 *  路由表：各设计视图 + 默认重定向 /。
 * 单时间线：对话视图只在 /（没有会话窗别名 /chat?session=，也没有 /history/:sid）。
 * 设置中枢五页子路由——/settings 嵌套 children 形态
 * （实现面裁量）：壳组件 SettingsView（页签导航
 * + RouterView）承装 general/appearance/model/speech/mcp 五子页；根路径经空路径
 * 子路由重定向 /settings/general；settings 族 catch 子路由把未知子路径（/settings/zzz）
 * 送回 /settings/general（防全局 catch-all 把它送去）。
 * 设置族第六子页 monitor（后台监测，catch 面同族承接）。
 */
import { createRouter, createWebHashHistory } from 'vue-router'
import { reportAppError } from '../stores/app-error'
import { shouldRedirectCompanion } from './companion-guard'
import ChatView from '../views/ChatView.vue'
import CompanionView from '../views/CompanionView.vue'
import CompanionPartsPanelView from '../views/CompanionPartsPanelView.vue'
import DiaryView from '../views/DiaryView.vue'
import IntentionsView from '../views/IntentionsView.vue'
import GalleryView from '../views/GalleryView.vue'
import KnowledgeView from '../views/KnowledgeView.vue'
import AccountingView from '../views/AccountingView.vue'
import MemoryView from '../views/MemoryView.vue'
import NotesView from '../views/NotesView.vue'
import SettingsView from '../views/SettingsView.vue'
import SoulView from '../views/SoulView.vue'
import SettingsAppearancePage from '../views/settings/SettingsAppearancePage.vue'
import SettingsConnectionPage from '../views/settings/SettingsConnectionPage.vue'
import SettingsGeneralPage from '../views/settings/SettingsGeneralPage.vue'
import SettingsMcpPage from '../views/settings/SettingsMcpPage.vue'
import SettingsModelPage from '../views/settings/SettingsModelPage.vue'
import SettingsMonitorPage from '../views/settings/SettingsMonitorPage.vue'
import SettingsBackupPage from '../views/settings/SettingsBackupPage.vue'

export function createAppRouter() {
  const router = createRouter({
    history: createWebHashHistory(),
    routes: [
      { path: '/', name: 'chat', component: ChatView },
      // 只读：AI 排好的待办与日程（GET /intentions/overview），无写入口
      { path: '/intentions', name: 'intentions', component: IntentionsView },
      { path: '/memory', name: 'memory', component: MemoryView },
      { path: '/diary', name: 'diary', component: DiaryView },
      // A9b：图库（内置知识库「图库」的主界面；聊天图片需显式「存入图库」才进来）
      { path: '/gallery', name: 'gallery', component: GalleryView },
      // 知识库：一级入口（左栏库清单 + 右栏选中库详情；记忆页只留运行时状态）
      { path: '/knowledge', name: 'knowledge', component: KnowledgeView },
      { path: '/accounting', name: 'accounting', component: AccountingView },
      // 只读：AI 自己维护的 Markdown 笔记（GET /notes/tree、GET /notes/file）
      { path: '/notes', name: 'notes', component: NotesView },
      { path: '/soul', name: 'soul', component: SoulView },
      // A7：观测只有一个入口（设置 → 监测）。旧 /observability 深链接重定向过去。
      { path: '/observability', redirect: '/settings/monitor' },
      // 设置中枢：嵌套 children；子路由名 = settings- 前缀族
      // （App.vue SECTION_BY_ROUTE 名前缀归并的解析面——页签 active 态必须随
      // 路由名解析）。hash 路由冻结面不动。
      {
        path: '/settings',
        component: SettingsView,
        children: [
          // /settings → /settings/general
          { path: '', redirect: '/settings/general' },
          { path: 'general', name: 'settings-general', component: SettingsGeneralPage },
          { path: 'appearance', name: 'settings-appearance', component: SettingsAppearancePage },
          // 模型页 = 渠道管理 + 用途配置两分区（A10b：模型并入渠道详情，独立模型库页退场）
          { path: 'model', name: 'settings-model', component: SettingsModelPage },
          { path: 'mcp', name: 'settings-mcp', component: SettingsMcpPage },
          // 第六页：后台监测（monitor/* 只读族消费面——子路由加法）
          { path: 'monitor', name: 'settings-monitor', component: SettingsMonitorPage },
          // 备份：服务端 Git 备份设置、历史与确认恢复（子路由加法）
          { path: 'backup', name: 'settings-backup', component: SettingsBackupPage },
          // 第七页：连接（运行时服务器地址 + 访问令牌设置面，子路由加法）
          { path: 'connection', name: 'settings-connection', component: SettingsConnectionPage },
          // settings 族 catch 面：未知子路径（/settings/zzz）→ 重定向 /settings/general
          // （路由表 catch 面落 settings 族，不落全局 catch-all）
          { path: ':pathMatch(.*)*', redirect: '/settings/general' },
        ],
      },
      // 第七路：陪伴视图（dock 单例全屏模式容器；静态 import 同既有六路形态）
      { path: '/companion', name: 'companion', component: CompanionView },
      //  独立部件面板窗口（overlay 右侧紧贴；不加载模型，仅经跨窗事件控制显隐）
      {
        path: '/companion-parts',
        name: 'companion-parts',
        component: CompanionPartsPanelView,
      },
      { path: '/:pathMatch(.*)*', redirect: '/' },
    ],
  })
  // 桌面主窗没有陪伴页入口——直接输入 hash 也回对话面；
  // overlay 窗口（?mode=overlay）保持原路由。
  router.beforeEach((to) => {
    const redirect = shouldRedirectCompanion({ name: to.name, query: to.query })
    return redirect ? { path: '/' } : true
  })
  router.onError((error) => {
    reportAppError(`路由装载失败：${error.message}`)
  })
  return router
}
