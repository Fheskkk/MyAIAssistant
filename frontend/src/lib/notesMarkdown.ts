/**
 * lib/notesMarkdown ——「AI 的笔记」只读预览的安全子集渲染器。
 *
 * 安全顺序（不可调换）：先对整段正文做 HTML 转义，再按行解析结构；输出里所有标签
 * 都由本模块自己拼接，文本节点只来自转义后的字符串。
 * - 不渲染原始 HTML（`<script>` 等只作为文字显示）；
 * - 不生成 `<img>`、不发起任何请求，图片语法降级为「图片：alt（url）」文字；
 * - 链接白名单只有 http(s)，其余协议只留文字、不给 href；
 * - 围栏代码块内容不再做 Markdown 解析。
 */
const ESCAPE_MAP: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

const ENTITY_MAP: Record<string, string> = {
  '&amp;': '&',
  '&lt;': '<',
  '&gt;': '>',
  '&quot;': '"',
  '&#39;': "'",
}

/** 整体转义（渲染第一步，先于一切结构解析）。 */
export function escapeNotesHtml(value: string): string {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ESCAPE_MAP[char] ?? char)
}

/** 仅供内部判定用：把已转义的片段还原为原始字符（不参与输出）。 */
function unescapeNotesHtml(value: string): string {
  return value.replace(/&(?:amp|lt|gt|quot|#39);/g, (entity) => ENTITY_MAP[entity] ?? entity)
}

/** 行内占位符：先占位、最后统一还原，保证代码/链接内容不被二次解析。 */
const HOLDER = '\u0000'

function restoreSlots(html: string, slots: string[]): string {
  let current = html
  for (let round = 0; round < 8 && current.includes(HOLDER); round += 1) {
    current = current.replace(/\u0000(\d+)\u0000/g, (_match, index: string) => slots[Number(index)] ?? '')
  }
  return current
}

/** 行内子集：图片降级、行内代码、链接白名单、粗体、斜体。 */
function renderInline(escaped: string): string {
  const slots: string[] = []
  const hold = (html: string): string => {
    slots.push(html)
    return `${HOLDER}${slots.length - 1}${HOLDER}`
  }
  let text = escaped
  // 图片：只输出文字，不生成 <img>，不触发任何网络请求。
  text = text.replace(/!\[([^\]]*)\]\(([^)]*)\)/g, (_match, alt: string, url: string) =>
    hold(`图片：${unescapeNotesHtml(alt) || '未命名'}（${unescapeNotesHtml(url).trim()}）`))
  // 行内代码：内容原样（已转义），不再参与后续解析。
  text = text.replace(/`([^`\n]+)`/g, (_match, code: string) => hold(`<code>${code}</code>`))
  // 链接：仅 http(s)；其他协议（javascript:、data:、file:）只留文字，不给 href。
  text = text.replace(/\[([^\]]*)\]\(([^)]*)\)/g, (_match, label: string, url: string) => {
    const raw = unescapeNotesHtml(url).trim()
    if (!/^https?:\/\//i.test(raw)) return hold(label)
    // 属性注入防御：含引号/尖括号/控制字符的地址只留文字，不拼进 href。
    if (/["'<>\u0000-\u001f\u007f]/.test(raw)) return hold(label)
    return hold(`<a href="${escapeNotesHtml(raw)}" target="_blank" rel="noopener noreferrer">${label}</a>`)
  })
  text = text.replace(/\*\*([^*]+)\*\*/g, (_match, inner: string) => hold(`<strong>${inner}</strong>`))
  text = text.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, (_match, lead: string, inner: string) =>
    `${lead}${hold(`<em>${inner}</em>`)}`)
  return restoreSlots(text, slots)
}

const FENCE_RE = /^\s{0,3}```/
const HEADING_RE = /^(#{1,6})\s+(.*)$/
const HR_RE = /^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/
const QUOTE_RE = /^\s{0,3}&gt;/
const LIST_RE = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/
const FENCE_END_RE = /^\s{0,3}```\s*$/

function startsBlock(line: string): boolean {
  return FENCE_RE.test(line)
    || HEADING_RE.test(line)
    || HR_RE.test(line)
    || QUOTE_RE.test(line)
    || LIST_RE.test(line)
}

interface ListItem {
  text: string
  ordered: boolean
  children: ListItem[]
}

function renderList(items: ListItem[]): string {
  let html = ''
  let index = 0
  while (index < items.length) {
    const ordered = items[index].ordered
    const tag = ordered ? 'ol' : 'ul'
    html += `<${tag}>`
    while (index < items.length && items[index].ordered === ordered) {
      const item = items[index]
      html += `<li>${item.text}${renderList(item.children)}</li>`
      index += 1
    }
    html += `</${tag}>`
  }
  return html
}

/** Markdown → 安全 HTML（纯函数，可进 v-html）。 */
export function renderNotesMarkdown(markdown: string): string {
  const escaped = escapeNotesHtml(String(markdown ?? '').replace(/\r\n?/g, '\n'))
  const lines = escaped.split('\n')
  const out: string[] = []
  let index = 0
  while (index < lines.length) {
    const line = lines[index]
    if (!line.trim()) {
      index += 1
      continue
    }
    // 围栏代码块：内容不解析，只保留换行。
    if (FENCE_RE.test(line)) {
      index += 1
      const body: string[] = []
      while (index < lines.length && !FENCE_END_RE.test(lines[index])) {
        body.push(lines[index])
        index += 1
      }
      if (index < lines.length) index += 1
      out.push(`<pre class="notes-code"><code>${body.join('<br>')}</code></pre>`)
      continue
    }
    const heading = HEADING_RE.exec(line)
    if (heading) {
      const level = heading[1].length
      out.push(`<h${level}>${renderInline(heading[2].trim())}</h${level}>`)
      index += 1
      continue
    }
    // 分隔线必须在列表之前判定（--- 不是列表项）。
    if (HR_RE.test(line)) {
      out.push('<hr>')
      index += 1
      continue
    }
    if (QUOTE_RE.test(line)) {
      const quote: string[] = []
      while (index < lines.length && QUOTE_RE.test(lines[index])) {
        quote.push(renderInline(lines[index].replace(/^\s{0,3}&gt;\s?/, '')))
        index += 1
      }
      out.push(`<blockquote><p>${quote.join('<br>')}</p></blockquote>`)
      continue
    }
    if (LIST_RE.test(line)) {
      const items: ListItem[] = []
      let last: ListItem | null = null
      while (index < lines.length) {
        const match = LIST_RE.exec(lines[index])
        if (!match) break
        const indent = match[1].replace(/\t/g, '  ').length
        const item: ListItem = {
          ordered: /^\d/.test(match[2]),
          text: renderInline(match[3].trim()),
          children: [],
        }
        if (indent >= 2 && last) last.children.push(item)
        else {
          items.push(item)
          last = item
        }
        index += 1
      }
      out.push(renderList(items))
      continue
    }
    const paragraph: string[] = []
    while (index < lines.length) {
      const current = lines[index]
      if (!current.trim() || startsBlock(current)) break
      paragraph.push(renderInline(current))
      index += 1
    }
    if (!paragraph.length) {
      // 兜底：结构判定没覆盖到的行也不能卡住循环。
      paragraph.push(renderInline(line))
      index += 1
    }
    out.push(`<p>${paragraph.join('<br>')}</p>`)
  }
  return out.join('\n')
}
