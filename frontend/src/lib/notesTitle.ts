/**
 * lib/notesTitle ——「AI 的笔记」动态标题（唯一来源：品牌 store 的 ai_name）。
 *
 * 名字为空/全空白时整串替换为「助手笔记」，绝不出现「undefined 的笔记」或空标题。
 * 'zero' 是品牌缺省的真实名字，按真实名字使用，不按字面判空。
 */
export function notesTitle(aiName?: string | null): string {
  const name = (aiName ?? '').trim()
  return name ? `${name} 的笔记` : '助手笔记'
}
