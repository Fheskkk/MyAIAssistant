import { describe, expect, it } from 'vitest'

import { renderNotesMarkdown } from '../src/lib/notesMarkdown'

describe('笔记 Markdown 安全子集渲染', () => {
  it('标题、列表、围栏代码、粗体按结构渲染', () => {
    expect(renderNotesMarkdown('# 第 51 周复盘')).toBe('<h1>第 51 周复盘</h1>')
    expect(renderNotesMarkdown('### 三级')).toBe('<h3>三级</h3>')
    expect(renderNotesMarkdown('- a\n- b')).toBe('<ul><li>a</li><li>b</li></ul>')
    expect(renderNotesMarkdown('1. 一\n2. 二')).toBe('<ol><li>一</li><li>二</li></ol>')
    expect(renderNotesMarkdown('**重点**')).toBe('<p><strong>重点</strong></p>')
    expect(renderNotesMarkdown('*斜体*')).toBe('<p><em>斜体</em></p>')
    expect(renderNotesMarkdown('`code`')).toBe('<p><code>code</code></p>')
    expect(renderNotesMarkdown('> 引用')).toBe('<blockquote><p>引用</p></blockquote>')
    expect(renderNotesMarkdown('---')).toBe('<hr>')
  })

  it('两级缩进列表嵌套，深层也只是列表', () => {
    const html = renderNotesMarkdown('- 一级\n  - 二级\n  - 二级二\n- 另一个一级')
    expect(html).toBe(
      '<ul><li>一级<ul><li>二级</li><li>二级二</li></ul></li><li>另一个一级</li></ul>',
    )
  })

  it('围栏代码块内容不做 Markdown 解析、不再生成标签', () => {
    const html = renderNotesMarkdown('```\n# 不是标题\n**不是粗体** <script>\n```')
    expect(html).toContain('<pre class="notes-code"><code>')
    expect(html).not.toContain('<h1>')
    expect(html).not.toContain('<strong>')
    expect(html).toContain('&lt;script&gt;')
    expect(html).not.toContain('<script')
  })

  it('只放行 http(s) 链接，其余协议只留文字且不给 href', () => {
    const https = renderNotesMarkdown('[文档](https://example.com/a?b=1&c=2)')
    expect(https).toContain('href="https://example.com/a?b=1&amp;c=2"')
    expect(https).toContain('target="_blank"')
    expect(https).toContain('rel="noopener noreferrer"')
    expect(renderNotesMarkdown('[文档](http://example.com)')).toContain('href="http://example.com"')

    for (const url of ['javascript:alert(1)', 'data:text/html,<svg onload=alert(1)>', 'file:///etc/passwd']) {
      const html = renderNotesMarkdown(`[危险](${url})`)
      expect(html).toContain('危险')
      expect(html).not.toContain('href')
      expect(html).not.toContain('javascript:')
      expect(html).not.toContain('data:text/html')
      expect(html).not.toContain('file://')
    }
  })

  it('图片语法降级为文字，不生成 img、不触发请求', () => {
    const html = renderNotesMarkdown('![封面](http://evil.example/x.png)')
    expect(html).not.toContain('<img')
    expect(html).not.toContain('<a')
    expect(html).toContain('图片：封面（http://evil.example/x.png）')
    expect(renderNotesMarkdown('![](http://evil.example/x.png)')).toContain('图片：未命名')
  })

  it('XSS 向量只作为文字显示，不产生可执行标记', () => {
    const vectors = [
      '<script>alert(1)</script>',
      '<img src=x onerror=alert(1)>',
      '<iframe src="https://evil"></iframe>',
      '<a href="#" onclick="alert(1)">x</a>',
      '[x](javascript:alert(1))',
      '![](http://evil.example/x.png)',
    ]
    for (const vector of vectors) {
      const html = renderNotesMarkdown(vector)
      // 转义后的文本仍可能包含 onerror= 这类字面量，这里断言的是「没有生成标签/属性」。
      expect(html).not.toMatch(/<script/i)
      expect(html).not.toMatch(/<img\b/i)
      expect(html).not.toMatch(/<iframe/i)
      expect(html).not.toMatch(/<[^>]*\sonerror\s*=/i)
      expect(html).not.toMatch(/href="javascript:/i)
      expect(html).not.toContain('javascript:')
      expect(html.length).toBeGreaterThan(0)
    }
  })

  it('表格按普通段落显示，CRLF 归一为单换行', () => {
    const table = renderNotesMarkdown('| a | b |\n| --- | --- |')
    expect(table).toBe('<p>| a | b |<br>| --- | --- |</p>')
    expect(renderNotesMarkdown('# 标题\r\n正文')).toBe('<h1>标题</h1>\n<p>正文</p>')
  })

  it('空正文与纯空白不产生内容', () => {
    expect(renderNotesMarkdown('')).toBe('')
    expect(renderNotesMarkdown('   \n\n')).toBe('')
  })
})
