import { describe, expect, it } from 'vitest'

import { compareVersions, parseAndroidManifest } from '../src/core/releases'

describe('parseAndroidManifest', () => {
  it('解析合法的安卓更新清单', () => {
    const parsed = parseAndroidManifest({
      tag: 'release-2026.12.16',
      version: '0.10.1',
      version_code: 1001,
      notes: '修复语音重连',
      pub_date: '2026-12-16T00:00:00Z',
      apk_name: 'Assistant-Android-0.10.1.apk',
      apk_url: 'https://api.github.com/repos/Fheskkk/MyAIAssistant/releases/assets/42',
      apk_size: 4096,
    })
    expect(parsed).toEqual({
      tag: 'release-2026.12.16',
      version: '0.10.1',
      notes: '修复语音重连',
      publishedAt: '2026-12-16T00:00:00Z',
      apkName: 'Assistant-Android-0.10.1.apk',
      apkUrl: 'https://api.github.com/repos/Fheskkk/MyAIAssistant/releases/assets/42',
      apkSize: 4096,
    })
  })

  it('拒绝缺少 APK、URL 或非三段式版本号的清单', () => {
    expect(parseAndroidManifest(null)).toBeNull()
    expect(parseAndroidManifest({
      version: '0.10',
      apk_name: 'Assistant-Android-0.10.apk',
      apk_url: 'https://api.github.com/assets/1',
    })).toBeNull()
    expect(parseAndroidManifest({
      version: '0.10.1',
      apk_name: 'Assistant-PC-0.10.1.exe',
      apk_url: 'https://api.github.com/assets/1',
    })).toBeNull()
    expect(parseAndroidManifest({
      version: '0.10.1',
      apk_name: 'Assistant-Android-0.10.1.apk',
      apk_url: '',
    })).toBeNull()
  })
})

describe('compareVersions', () => {
  it('按三段式数值比较，并忽略 dev 构建标识', () => {
    expect(compareVersions('0.10.1', '0.10.0')).toBeGreaterThan(0)
    expect(compareVersions('0.10.0', '0.9.9')).toBeGreaterThan(0)
    expect(compareVersions('1.0.0', '0.10.9')).toBeGreaterThan(0)
    expect(compareVersions('0.10.0', '0.10.0+dev.20261216.3')).toBe(0)
    expect(compareVersions('0.10.1', '0.10.0+dev.20261216.3')).toBeGreaterThan(0)
  })
})
