/** 分类树与最近使用：排序以后端为准，最近使用只存本机偏好。 */
import { Preferences } from '@capacitor/preferences'
import type { AccountingCategory, AccountingType } from '../api/accounting'

export interface CategoryGroup {
  parent: AccountingCategory
  children: AccountingCategory[]
}

export function activeCategories(
  categories: AccountingCategory[],
  type?: AccountingType,
): AccountingCategory[] {
  return categories.filter((item) => !item.is_deleted && (!type || item.type === type))
}

export function categoryGroups(
  categories: AccountingCategory[],
  type: AccountingType,
  includeEmpty = false,
): CategoryGroup[] {
  const active = activeCategories(categories, type)
  const parents = active
    .filter((item) => !item.parent_id)
    .sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name))
  const children = active.filter((item) => item.parent_id)
  return parents.map((parent) => ({
    parent,
    children: children
      .filter((item) => item.parent_id === parent.id)
      .sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name)),
  })).filter((group) => includeEmpty || group.children.length > 0)
}

export function orphanLeaves(
  categories: AccountingCategory[],
  type: AccountingType,
): AccountingCategory[] {
  const active = activeCategories(categories, type)
  const parentIds = new Set(active.filter((item) => !item.parent_id).map((item) => item.id))
  return active.filter((item) => item.parent_id && !parentIds.has(item.parent_id))
}

export function leafCategories(
  categories: AccountingCategory[],
  type: AccountingType,
): AccountingCategory[] {
  return categoryGroups(categories, type).flatMap((group) => group.children)
}

const RECENT_PREFIX = 'mobile.accounting.recent.'

export async function readRecentCategoryIds(type: AccountingType): Promise<string[]> {
  try {
    const result = await Preferences.get({ key: RECENT_PREFIX + type.toLowerCase() })
    return (result.value || '').split(',').filter(Boolean).slice(0, 8)
  } catch {
    return []
  }
}

export async function recordRecentCategory(
  type: AccountingType,
  categoryId: string,
): Promise<void> {
  const current = await readRecentCategoryIds(type)
  const next = [categoryId, ...current.filter((id) => id !== categoryId)].slice(0, 8)
  try {
    await Preferences.set({ key: RECENT_PREFIX + type.toLowerCase(), value: next.join(',') })
  } catch {
    /* 偏好不可用不影响记账 */
  }
}

export function resolveDefaultCategory(
  categories: AccountingCategory[],
  type: AccountingType,
  recentIds: string[],
  selectedId?: string | null,
): string {
  const leaves = leafCategories(categories, type)
  if (selectedId && leaves.some((item) => item.id === selectedId)) return selectedId
  const recent = recentIds.find((id) => leaves.some((item) => item.id === id))
  return recent || leaves[0]?.id || ''
}
