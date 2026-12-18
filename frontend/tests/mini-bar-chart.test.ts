import { createApp } from 'vue'
import { describe, expect, it } from 'vitest'

import MiniBarChart from '../src/components/MiniBarChart.vue'

function mount(props: Record<string, unknown>): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(MiniBarChart, props)
  app.mount(host)
  return host
}

describe('MiniBarChart', () => {
  it('按数据项渲染等宽柱与 aria-label', () => {
    const host = mount({
      items: [
        { label: '一月', value: 3 },
        { label: '二月', value: 5 },
      ],
      label: '月度统计',
    })

    expect(host.querySelectorAll('rect.mini-bar')).toHaveLength(2)
    expect(host.querySelector('svg')?.getAttribute('aria-label')).toBe('月度统计')
    expect(host.textContent).toContain('二月')
  })

  it('空数据不渲染图表', () => {
    const host = mount({ items: [], label: '空态' })

    expect(host.querySelector('svg')).toBeNull()
  })
})
