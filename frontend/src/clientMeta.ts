/**
 * 客户端身份（请求头与版本兼容检查共用）。
 *
 * 版本号唯一来源 = package.json；发布流程要求它与 tauri.conf.json / Cargo 同步，
 * 因此这里不另行维护常量。
 */
import { version } from '../package.json'

export const CLIENT_VERSION: string = version
export const CLIENT_PLATFORM = 'pc'
