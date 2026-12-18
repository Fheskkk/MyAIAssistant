/** 聊天头像管理：读取品牌配置 + 上传/移除 AI 与用户头像。 */
import { apiRequest } from './client'

export type BrandAvatarRole = 'ai' | 'user'

export interface BrandConfigDto {
  ai_name: string
  user_name: string
  app_title: string
  ai_avatar_url: string | null
  user_avatar_url: string | null
  ai_avatar_version: string
  user_avatar_version: string
  names_revision: number
  names_state: string
}

export function uploadBrandAvatar(
  role: BrandAvatarRole,
  file: File,
): Promise<BrandConfigDto> {
  const form = new FormData()
  form.append('file', file, file.name || `${role}-avatar.png`)
  return apiRequest<BrandConfigDto>('POST', `config/brand/avatar/${role}`, form)
}

export function deleteBrandAvatar(role: BrandAvatarRole): Promise<BrandConfigDto> {
  return apiRequest<BrandConfigDto>('DELETE', `config/brand/avatar/${role}`)
}

export interface PutBrandNamesBody {
  ai_name?: string
  user_name?: string
  expected_revision?: number
}

/** PUT /config/brand/names：改 AI 名/用户名；成功返回与 GET /config/brand 同形态。 */
export function putBrandNames(body: PutBrandNamesBody): Promise<BrandConfigDto> {
  return apiRequest<BrandConfigDto>('PUT', 'config/brand/names', body)
}
