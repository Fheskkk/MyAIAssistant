/** 通话页面与真实后端/音频设备的装配。 */

import { wsUrlFor } from '../api/client'
import { settings } from '../stores/settings'
import { chat, refreshVoiceCallConversation } from '../stores/chat'
import { StreamConnection } from '../ws/stream'
import { createCallMachine } from './machine'
import { PcmPlayer } from './player'
import { useCallSession } from './session'

const player = new PcmPlayer()

export const call = createCallMachine({
  createSession: (options) => useCallSession({
    onPartial: options.onPartial,
    onFinal: options.onFinal,
    onIgnored: options.onIgnored,
    onFailure: options.onFailure,
    onNotice: options.onNotice,
    discardOnAsrFailure: true,
    continuous: true,
  }),
  createDownlink: (handlers) => {
    const url = wsUrlFor(settings.serverBase, settings.apiToken)
    return new StreamConnection(url, handlers)
  },
  player,
  onError: (message) => {
    chat.banner = message
  },
  refreshConversation: refreshVoiceCallConversation,
})
