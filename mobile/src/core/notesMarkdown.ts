/**
 * core/notesMarkdown ——AI 笔记的只读 Markdown 渲染器（安全子集，无第三方依赖）。
 *
 * 安全顺序是硬要求：先对全文做 HTML 转义，再在转义后的字符串上做结构解析。
 * 因此任何 `<script>`、`<iframe>`、`<img onerror=…>` 早在解析前就变成文字，
 * 渲染器只拼接自己生成的标签，输入里的 HTML 永远不会成为标签。
 *
 * 放行的子集：标题 / 无序与有序列表 / 引用 / 围栏代码 / 分隔线 / 段落 /
 * 粗体 / 斜体 / 行内代码 / http(s) 链接。
 * 明确不放行：HTML、图片（按纯文本显示，不生成 <img>、不预取任何资源）、
 * 表格（按段落原样显示）、内联样式与事件属性。
 */

const HTML_ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
}

/** 行内代码占位符：先摘出代码片段，避免后续强调/链接规则改动代码内容。 */
const CODE_TOKEN = '\u0000'

/** 全文 HTML 转义（`&` 必须第一个处理，否则会把生成的实体再转一次）。 */
export function escapeNotesHtml(text: string): string {
  return text.replace(/[&<>"]/g, (ch) => HTML_ESCAPES[ch] ?? ch)
}

/** 链接只放行 http(s)：其它协议（javascript:、data:、file:…）降级为纯文本。 */
function renderLink(lead: string, label: string, href: string): string {
  const url = href.replace(/&amp;/g, '&')
  if (!/^https?:\/\//i.test(url)) return `${lead}${label || url}`
  const text = label || href
  return `${lead}<a href="${href}" rel="noopener noreferrer" target="_blank">${text}</a>`
}

/** 行内子集：行内代码 → 链接 → 图片（纯文本）→ 粗体 → 斜体。 */
function renderInline(text: string): string {
  const codes: string[] = []
  let out = text.replace(/`([^`\n]+)`/g, (_match, code: string) => {
    codes.push(code)
    return `${CODE_TOKEN}${codes.length - 1}${CODE_TOKEN}`
  })
  // 前导字符排除 `!`：图片语法留给下面的图片规则，避免被当成链接。
  out = out.replace(
    /(^|[^!])\[([^\]]*)\]\(([^)\s]*)\)/g,
    (_match, lead: string, label: string, href: string) => renderLink(lead, label, href),
  )
  out = out.replace(/!\[([^\]]*)\]\(([^)\s]*)\)/g, (_match, alt: string, href: string) => {
    const url = href.replace(/&amp;/g, '&')
    const label = alt.trim()
    return `[图片：${label || url || '未命名'}]`
  })
  out = out.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
  out = out.replace(/\*([^\s*][^*\n]*?)\*/g, '<em>$1</em>')
  return out.replace(
    new RegExp(`${CODE_TOKEN}(\\d+)${CODE_TOKEN}`, 'g'),
    (_match, index: string) => `<code>${codes[Number(index)] ?? ''}</code>`,
  )
}

/** Markdown → 安全 HTML 片段（可直接进 v-html：内容只来自本渲染器）。 */
export function renderNotesMarkdown(source: string | null | undefined): string {
  const text = escapeNotesHtml(String(source ?? '').replace(/\u0000/g, ''))
  const lines = text.split('\n')
  const html: string[] = []
  const paragraph: string[] = []
  const quote: string[] = []
  let list: { tag: 'ul' | 'ol'; items: string[] } | null = null

  const flushParagraph = (): void => {
    if (!paragraph.length) return
    html.push(`<p>${paragraph.map((line) => renderInline(line)).join('<br>')}</p>`)
    paragraph.length = 0
  }
  const flushList = (): void => {
    if (!list) return
    const items = list.items.map((item) => `<li>${renderInline(item)}</li>`).join('')
    html.push(`<${list.tag}>${items}</${list.tag}>`)
    list = null
  }
  const flushQuote = (): void => {
    if (!quote.length) return
    html.push(`<blockquote>${quote.map((line) => renderInline(line)).join('<br>')}</blockquote>`)
    quote.length = 0
  }
  const flushAll = (): void => {
    flushParagraph()
    flushList()
    flushQuote()
  }

  let index = 0
  while (index < lines.length) {
    const raw = lines[index] ?? ''
    if (/^ {0,3}```/.test(raw)) {
      flushAll()
      index += 1
      const code: string[] = []
      while (index < lines.length && !/^ {0,3}```\s*$/.test(lines[index] ?? '')) {
        code.push(lines[index] ?? '')
        index += 1
      }
      index += 1 // 跳过结束围栏（未闭合时越界，循环自然结束）
      // 围栏内不再做 Markdown 解析，只保留换行；换行由 <pre> 原样呈现。
      html.push(`<pre><code>${code.join('\n')}</code></pre>`)
      continue
    }
    if (!raw.trim()) {
      flushAll()
      index += 1
      continue
    }
    if (/^ {0,3}(?:-{3,}|\*{3,}|_{3,})$/.test(raw)) {
      flushAll()
      html.push('<hr>')
      index += 1
      continue
    }
    const heading = /^ {0,3}(#{1,6})\s+(.*)$/.exec(raw)
    if (heading) {
      flushAll()
      const level = heading[1]?.length ?? 1
      html.push(`<h${level}>${renderInline(heading[2] ?? '')}</h${level}>`)
      index += 1
      continue
    }
    const quoted = /^ {0,3}&gt;\s?(.*)$/.exec(raw)
    if (quoted) {
      flushParagraph()
      flushList()
      quote.push(quoted[1] ?? '')
      index += 1
      continue
    }
    const bullet = /^ {0,6}[-*+]\s+(.*)$/.exec(raw)
    const ordered = /^ {0,6}\d{1,9}[.)]\s+(.*)$/.exec(raw)
    if (bullet || ordered) {
      flushParagraph()
      flushQuote()
      const tag = bullet ? 'ul' : 'ol'
      if (!list || list.tag !== tag) {
        flushList()
        list = { tag, items: [] }
      }
      list.items.push((bullet ?? ordered)?.[1] ?? '')
      index += 1
      continue
    }
    flushList()
    flushQuote()
    paragraph.push(raw.trim())
    index += 1
  }
  flushAll()
  return html.join('\n')
}
