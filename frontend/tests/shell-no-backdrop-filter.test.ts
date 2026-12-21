/**
 * 防回归：对话页外壳（顶栏 / 侧栏 / 输入区 / 上下文面板 / 标签栏）只做
 * 「半透明底色 + 阴影」，不再挂 backdrop-filter——外壳常驻重绘，磨砂模糊会周期性闪烁。
 * 静态读 CSS，不依赖浏览器布局。
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const SHELL_SELECTORS = ['.topbar', '.sidebar', '.chat-input-area', '.context-panel', '.tab-bar']

interface CssRule {
  selectors: string[]
  body: string
}

function parseRules(css: string): CssRule[] {
  const source = css.replace(/\/\*[\s\S]*?\*\//g, '')
  return [...source.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map((match) => ({
    selectors: match[1].split(',').map((part) => part.trim()),
    body: match[2],
  }))
}

describe('对话页外壳不再磨砂', () => {
  const css = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
  const shell = parseRules(css).find((rule) =>
    SHELL_SELECTORS.every((selector) => rule.selectors.includes(selector)),
  )

  it('外壳选择器组保留半透明底色与阴影', () => {
    expect(shell, '未找到外壳选择器组').toBeDefined()
    expect(shell?.body).toContain('background-color: var(--glass-bg)')
    expect(shell?.body).toContain('box-shadow: var(--glass-shadow)')
  })

  it('外壳选择器组不再包含 backdrop-filter', () => {
    // -webkit-backdrop-filter 含同一子串，一并覆盖
    expect(shell?.body).not.toContain('backdrop-filter')
  })
})
