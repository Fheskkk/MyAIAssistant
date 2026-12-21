/**
 * core/notesTitle ——「<助手名> 的笔记」动态标题（与桌面端 lib/notesTitle.ts 同款规则）。
 *
 * 唯一数据源是品牌 store 的 `brand.ai_name`；名字为空/纯空白/未加载时整串替换为
 * 「助手笔记」，绝不出现「undefined 的笔记」或空标题。纯函数，两端共用测试向量。
 */
export function notesTitle(aiName?: string | null): string {
  const name = (aiName ?? '').trim()
  return name ? `${name} 的笔记` : '助手笔记'
}
