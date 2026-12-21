/**
 * 只读 Markdown 渲染器：安全子集 + XSS 向量 + 链接白名单。
 *
 * 断言口径（设计文档 §10.3）：输出里不含 `<script` / `onerror=` /
 * `javascript:` / `<img`，且原文以文字形式可见；链接仅 http(s)。
 */
import { describe, expect, it } from 'vitest'

import { escapeNotesHtml, renderNotesMarkdown } from '../src/core/notesMarkdown'

describe('renderNotesMarkdown 安全子集', () => {
  it('标题、列表、围栏代码与粗体按结构输出', () => {
    expect(renderNotesMarkdown('# 标题')).toBe('<h1>标题</h1>')
    expect(renderNotesMarkdown('## 二级')).toBe('<h2>二级</h2>')
    expect(renderNotesMarkdown('- a\n- b')).toBe('<ul><li>a</li><li>b</li></ul>')
    expect(renderNotesMarkdown('1. a\n2. b')).toBe('<ol><li>a</li><li>b</li></ol>')
    expect(renderNotesMarkdown('**b**')).toBe('<p><strong>b</strong></p>')
    expect(renderNotesMarkdown('`x`')).toBe('<p><code>x</code></p>')
  })

  it('围栏代码内容不做 Markdown 解析', () => {
    const html = renderNotesMarkdown('```\n# 不是标题\n**不是粗体**\n```')
    expect(html).toContain('<pre><code>')
    expect(html).toContain('# 不是标题')
    expect(html).not.toContain('<h1>')
    expect(html).not.toContain('<strong>')
  })

  it('引用与分隔线', () => {
    expect(renderNotesMarkdown('> 引用')).toBe('<blockquote>引用</blockquote>')
    expect(renderNotesMarkdown('---')).toBe('<hr>')
  })

  it('连续正文行合并为段落并用换行分隔', () => {
    expect(renderNotesMarkdown('第一行\n第二行')).toBe('<p>第一行<br>第二行</p>')
  })

  it('空输入返回空串，不产生空标签', () => {
    expect(renderNotesMarkdown('')).toBe('')
    expect(renderNotesMarkdown(null)).toBe('')
    expect(renderNotesMarkdown(undefined)).toBe('')
  })
})

describe('renderNotesMarkdown 链接白名单', () => {
  it('http(s) 链接放行并带 rel/target', () => {
    expect(renderNotesMarkdown('[a](https://x)'))
      .toBe('<p><a href="https://x" rel="noopener noreferrer" target="_blank">a</a></p>')
    expect(renderNotesMarkdown('[a](http://x/y)')).toContain('href="http://x/y"')
  })

  it('其它协议不生成 href，只留文字', () => {
    const html = renderNotesMarkdown('[x](javascript:alert(1))')
    expect(html).toContain('x')
    expect(html).not.toContain('href=')
    expect(html).not.toContain('javascript:')
  })

  it('图片语法不生成 img：按纯文本显示', () => {
    const html = renderNotesMarkdown('![](http://evil/x.png)')
    expect(html).not.toContain('<img')
    expect(html).toContain('图片')
    const withAlt = renderNotesMarkdown('![示意图](http://evil/x.png)')
    expect(withAlt).not.toContain('<img')
    expect(withAlt).toContain('示意图')
  })
})

describe('renderNotesMarkdown XSS 向量', () => {
  const VECTORS = [
    '<script>alert(1)</script>',
    '<img src=x onerror=alert(1)>',
    '[x](javascript:alert(1))',
    '[x](data:text/html,<svg onload=alert(1)>)',
    '<iframe src="http://evil"></iframe>',
    '![](http://evil/x.png)',
    '**<script>**',
    '<div onclick="alert(1)">点我</div>',
  ]

  /**
   * 断言「可执行上下文」不存在：标签名被转义成文字，属性型片段只可能出现在文本里。
   * 注意 `onerror=` 会作为转义后的**文字**保留（「文本可见」要求），它没有标签可挂，
   * 因此这里断言的是它不能以属性形式出现（`<… on…=`），而不是裸子串不存在。
   */
  it('所有向量都退化为文字，输出不含可执行标记', () => {
    for (const vector of VECTORS) {
      const html = renderNotesMarkdown(vector)
      expect(html).not.toContain('<script')
      expect(html).not.toContain('<img')
      expect(html).not.toContain('<iframe')
      expect(html).not.toContain('<svg')
      expect(html).not.toMatch(/<\w[^>]*\son\w+\s*=/)
      expect(html).not.toMatch(/href="\s*(javascript|data|vbscript):/i)
    }
  })

  it('原文以文字形式保留，可见但不执行', () => {
    expect(renderNotesMarkdown('<script>alert(1)</script>'))
      .toContain('&lt;script&gt;alert(1)&lt;/script&gt;')
    expect(renderNotesMarkdown('<img src=x onerror=alert(1)>'))
      .toContain('&lt;img src=x onerror=alert(1)&gt;')
  })

  it('转义只做一次：已转义实体不会被二次转义', () => {
    expect(escapeNotesHtml('a & b < c')).toBe('a &amp; b &lt; c')
    expect(renderNotesMarkdown('a & b')).toBe('<p>a &amp; b</p>')
  })
})
