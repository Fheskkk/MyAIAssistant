import { describe, expect, it } from 'vitest'
import {
  hasAvatarAttribution,
  isSafeExternalUrl,
  readAvatarAttribution,
} from '../src/companion/attribution'

describe('形象作者与许可归一化', () => {
  it('读取顶层可选键', () => {
    const value = readAvatarAttribution({
      author: 'Live2D Inc.',
      license: 'Live2D Sample Model License',
      license_url: 'https://example.com/license',
      source_url: 'https://example.com/hiyori',
      display_name: '日和',
    })
    expect(value.author).toBe('Live2D Inc.')
    expect(value.license).toBe('Live2D Sample Model License')
    expect(value.licenseUrl).toBe('https://example.com/license')
    expect(value.sourceUrl).toBe('https://example.com/hiyori')
    expect(hasAvatarAttribution(value)).toBe(true)
  })

  it('读取 attribution 对象与 source 对象，source 字符串作为来源说明', () => {
    const fromAttribution = readAvatarAttribution({
      attribution: {
        creator: '画师 A',
        license_name: 'CC BY 4.0',
        licenseUrl: 'https://creativecommons.org/licenses/by/4.0/',
        url: 'https://example.com/a',
      },
    })
    expect(fromAttribution.author).toBe('画师 A')
    expect(fromAttribution.license).toBe('CC BY 4.0')
    expect(fromAttribution.licenseUrl).toContain('creativecommons.org')
    expect(fromAttribution.sourceUrl).toBe('https://example.com/a')

    const withSourceText = readAvatarAttribution({ source: '官方示例模型' })
    expect(withSourceText.sourceLabel).toBe('官方示例模型')
  })

  it('缺少信息时为空，界面可展示「未提供」', () => {
    const value = readAvatarAttribution({ id: 'hiyori', display_name: '日和' })
    expect(hasAvatarAttribution(value)).toBe(false)
    expect(value).toEqual({
      author: '',
      license: '',
      licenseUrl: '',
      sourceUrl: '',
      sourceLabel: '',
    })
  })

  it('只放行 http(s) 链接，拒绝 javascript: 与 data:', () => {
    expect(isSafeExternalUrl('https://example.com')).toBe(true)
    expect(isSafeExternalUrl('http://example.com/a')).toBe(true)
    expect(isSafeExternalUrl('javascript:alert(1)')).toBe(false)
    expect(isSafeExternalUrl('data:text/html,<script>alert(1)</script>')).toBe(false)
    const value = readAvatarAttribution({
      author: 'A',
      source_url: 'javascript:alert(1)',
      license_url: 'data:text/html,x',
    })
    expect(value.sourceUrl).toBe('')
    expect(value.licenseUrl).toBe('')
  })
})
