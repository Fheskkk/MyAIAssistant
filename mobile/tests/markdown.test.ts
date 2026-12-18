import { describe, expect, it } from 'vitest'

import { renderMarkdown } from '../src/core/markdown'

describe('renderMarkdown', () => {
  it('转义 HTML 后再放行安全子集（XSS 面关闭）', () => {
    const html = renderMarkdown('<img src=x onerror=alert(1)> **加粗** `code`\n换行')
    expect(html).not.toContain('<img')
    expect(html).toContain('&lt;img')
    expect(html).toContain('<strong>加粗</strong>')
    expect(html).toContain('<code>code</code>')
    expect(html).toContain('<br>')
  })

  it('& 先行转义不破坏后续规则', () => {
    expect(renderMarkdown('a & b < c')).toBe('a &amp; b &lt; c')
  })
})
