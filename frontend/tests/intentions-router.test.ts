import { describe, expect, it } from 'vitest'

import { createAppRouter } from '../src/router'

describe('桌面端路由表：安排与对话', () => {
  it('/intentions 路由名为 intentions，/ 归对话路由且旧 /chat 别名已移除', () => {
    const router = createAppRouter()
    const intentions = router.resolve('/intentions')
    expect(intentions.name).toBe('intentions')
    expect(intentions.matched).toHaveLength(1)
    expect(router.resolve('/chat').name).not.toBe('chat')
    expect(router.resolve('/').name).toBe('chat')
  })
})
