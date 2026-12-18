import { describe, expect, it } from 'vitest'

import { filterAuthorisedLibraries } from '../src/chat/libraryAccess'

describe('filterAuthorisedLibraries', () => {
  it('剔除 ai_access 为 false 的库', () => {
    const libraries = [
      { library_id: 'default', name: '默认知识库', ai_access: true },
      { library_id: 'notes', name: '笔记', ai_access: false },
    ]
    expect(filterAuthorisedLibraries(libraries)).toEqual([
      { library_id: 'default', name: '默认知识库', ai_access: true },
    ])
  })

  it('缺席 ai_access 键的库按未授权处理，不进选择器', () => {
    const libraries = [{ library_id: 'default', name: '默认知识库' }]
    expect(filterAuthorisedLibraries(libraries)).toEqual([])
  })
})
