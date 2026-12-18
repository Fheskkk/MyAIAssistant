import { describe, expect, it } from 'vitest'

import { deriveAvatarMotion, type AvatarSignals } from '../src/avatar/status'

const base: AvatarSignals = {
  callState: 'idle',
  callError: '',
  callInterrupted: false,
  chatRunning: false,
  chatStreaming: false,
  pendingIncomplete: false,
}

describe('avatar motion derivation', () => {
  it('is idle when nothing is happening', () => {
    expect(deriveAvatarMotion(base)).toBe('idle')
  })

  it('maps call states to listening / thinking / speaking', () => {
    expect(deriveAvatarMotion({ ...base, callState: 'connecting' })).toBe('listening')
    expect(deriveAvatarMotion({ ...base, callState: 'listening' })).toBe('listening')
    expect(deriveAvatarMotion({ ...base, callState: 'thinking' })).toBe('thinking')
    expect(deriveAvatarMotion({ ...base, callState: 'speaking' })).toBe('speaking')
  })

  it('shows interrupted after a barge-in until the next reply speaks', () => {
    expect(deriveAvatarMotion({
      ...base, callState: 'listening', callInterrupted: true,
    })).toBe('interrupted')
    expect(deriveAvatarMotion({ ...base, callState: 'speaking', callInterrupted: true }))
      .toBe('speaking')
  })

  it('shows failed only after the call machine stopped with an error', () => {
    expect(deriveAvatarMotion({ ...base, callError: '麦克风没权限' })).toBe('failed')
    // 通话中出错仍按通话状态显示，错误文案另外给出
    expect(deriveAvatarMotion({
      ...base, callState: 'listening', callError: '旧错误',
    })).toBe('listening')
  })

  it('derives thinking from a running text turn', () => {
    expect(deriveAvatarMotion({ ...base, chatRunning: true })).toBe('thinking')
    expect(deriveAvatarMotion({ ...base, chatStreaming: true })).toBe('thinking')
  })

  it('shows interrupted while the last reply stays incomplete', () => {
    expect(deriveAvatarMotion({ ...base, pendingIncomplete: true })).toBe('interrupted')
  })
})
