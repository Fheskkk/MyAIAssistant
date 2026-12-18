/**
 * core/markdown ——极简安全渲染（与桌面端 renderMarkdown 同款口径）。
 * 先整体 HTML 转义，再放行粗体/行内代码/换行三个安全子集；
 * 永不透传原始 HTML（助理文本不可信面）。
 */

export function renderMarkdown(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\n/g, '<br>')
}
