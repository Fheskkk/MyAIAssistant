/**
 * api/maintenance —— 夜间整理时刻（configs/maintenance.yaml 的 maintenance.nightly_time）。
 *
 * 服务端契约：GET /config/maintenance → { maintenance: { nightly_time: "HH:MM" } }；
 * PUT /config/maintenance（body { nightly_time }）→ { nightly_time, status: "ok" }，
 * 只写覆盖层并立即热载（无需重启；当日已跑过则不重跑）。桥缺席 503 unavailable。
 */
import { apiRequest } from './client'

export interface MaintenanceView {
  nightly_time: string
}

export interface MaintenanceSetResult {
  nightly_time: string
  status: string
}

export function getMaintenance(): Promise<{ maintenance: MaintenanceView }> {
  return apiRequest('GET', 'config/maintenance')
}

export function setNightlyTime(nightlyTime: string): Promise<MaintenanceSetResult> {
  return apiRequest('PUT', 'config/maintenance', { nightly_time: nightlyTime })
}
