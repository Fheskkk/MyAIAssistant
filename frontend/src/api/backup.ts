/** 服务端数据备份接口封装（设置、状态、历史、校验与确认恢复）。 */
import { apiRequest } from './client'

export type BackupCategoryKey =
  | 'account' | 'avatar' | 'conversation' | 'knowledge' | 'notes' | 'soul' | 'accounting'

export interface BackupCategoryOption {
  key: BackupCategoryKey
  name: string
  description: string
}

export interface BackupSettings {
  repository_dir: string
  schedule_enabled: boolean
  schedule_frequency: 'daily' | 'weekly'
  schedule_time: string
  schedule_weekday: number
  retention_keep: number
  categories: BackupCategoryKey[]
}

export interface BackupMeta {
  editable: boolean
  source: 'tracked' | 'local' | 'explicit'
  timezone: string
  config_error: string | null
  category_options?: BackupCategoryOption[]
}

export interface BackupRepositoryView {
  state: string
  path: string | null
  initialized?: boolean
  latest_tag?: string | null
  snapshots_count?: number
  message?: string | null
  error?: string
  requires_confirm?: boolean
  requires_reinitialize?: boolean
  free_bytes?: number
  total_bytes?: number
  mount_point?: string | null
  fs_type?: string | null
  same_filesystem_as_data?: boolean
  usage?: {
    bytes?: number
    free_bytes?: number
    total_bytes?: number
  }
  latest_snapshot?: BackupSnapshot
}

export interface BackupRunView {
  state: 'idle' | 'running'
  run_id?: string
  trigger?: string
  phase?: string
  started_at?: string
  last_result?: 'ok' | 'failed'
  finished_at?: string | null
  tag?: string | null
  error?: string | null
}

export interface BackupScheduleView {
  enabled: boolean
  next_run_at: string | null
  anchor_at?: string | null
  last_success_at: string | null
  last_failure: { ts?: string; error?: string; trigger?: string } | null
  failures?: Record<string, unknown>
}

export interface BackupRestoreView {
  state: 'idle' | 'preparing' | 'restarting' | 'restoring' | 'succeeded' | 'failed'
  pending?: boolean
  restore_id?: string
  snapshot?: string
  safety_tag?: string | null
  categories?: BackupCategoryKey[]
  phase?: string
  started_at?: string
  finished_at?: string
  error?: string | null
  error_code?: string
  rolled_back?: boolean
  blocked?: boolean
}

export interface BackupView {
  settings: BackupSettings
  meta: BackupMeta
  capabilities: { git: { available: boolean; version: string | null; message?: string | null } }
  repository: BackupRepositoryView
  run: BackupRunView
  schedule: BackupScheduleView
  restore: BackupRestoreView
  last_verify?: { ok: boolean; tag?: string | null; verified_at?: string } | null
}

export interface BackupStatus {
  configured: boolean
  run: BackupRunView
  schedule: BackupScheduleView
  restore: BackupRestoreView
  last_verify?: BackupView['last_verify']
  config_error: string | null
  timezone: string
}

export interface BackupPathPreview {
  valid: boolean
  state: string
  path: string
  exists?: boolean
  empty?: boolean
  managed?: boolean
  error?: string
  message?: string | null
  requires_confirm?: boolean
  requires_reinitialize?: boolean
  free_bytes?: number
  total_bytes?: number
  mount_point?: string | null
  fs_type?: string | null
  same_filesystem_as_data?: boolean
  server_id?: string | null
  repository_uuid?: string | null
}

export interface BackupSnapshot {
  tag: string
  commit: string
  created_at: string | null
  categories: BackupCategoryKey[]
  files?: { count?: number; bytes?: number }
  bytes?: number | null
  table_count?: number
  is_safety?: boolean
  is_latest?: boolean
  manifest_error?: string | null
}

export interface BackupRunRecord {
  ts?: string
  run_id?: string
  trigger?: string
  status?: string
  duration_s?: number
  tag?: string | null
  categories?: BackupCategoryKey[]
  bytes?: number | null
  files?: { count?: number; bytes?: number } | null
  error?: string | null
}

export interface BackupHistory {
  snapshots: BackupSnapshot[]
  runs: BackupRunRecord[]
  restore: BackupRestoreView
}

export interface BackupSettingsPayload {
  repository_dir: string
  schedule_enabled: boolean
  schedule_frequency: 'daily' | 'weekly'
  schedule_time: string
  schedule_weekday: number
  retention_keep: number
  categories: BackupCategoryKey[]
  confirm_initialize?: boolean
  confirm_reinitialize?: boolean
}

export function getBackupView(): Promise<BackupView> {
  return apiRequest<BackupView>('GET', 'backup')
}

export function getBackupStatus(): Promise<BackupStatus> {
  return apiRequest<BackupStatus>('GET', 'backup/status')
}

export function checkBackupPath(repositoryDir: string): Promise<BackupPathPreview> {
  return apiRequest<BackupPathPreview>('POST', 'backup/check', { repository_dir: repositoryDir })
}

export function saveBackupSettings(payload: BackupSettingsPayload): Promise<BackupView> {
  return apiRequest<BackupView>('PUT', 'backup/settings', payload)
}

export function runBackupNow(): Promise<{ run_id: string; state: string; trigger: string }> {
  return apiRequest('POST', 'backup/run')
}

export function verifyBackup(): Promise<{ ok: boolean; tag?: string | null; verified_at?: string }> {
  return apiRequest('POST', 'backup/verify')
}

export function getBackupHistory(limit = 30): Promise<BackupHistory> {
  return apiRequest<BackupHistory>('GET', `backup/history?limit=${encodeURIComponent(String(limit))}`)
}

export function restoreBackup(snapshot: string): Promise<{ restore_id: string; state: string }> {
  return apiRequest('POST', 'backup/restore', { snapshot, confirm: true })
}

export function getRestoreStatus(): Promise<BackupRestoreView> {
  return apiRequest<BackupRestoreView>('GET', 'backup/restore/status')
}