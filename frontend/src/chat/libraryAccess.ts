/**
 * chat/libraryAccess ——知识库选择器的授权过滤。
 *
 * ChatView 的知识库选择器只列出已授权 AI 访问的库：GET /knowledge/libraries
 * 每项带 ai_access，只有值严格为 true 的库才显示；缺席该键或值不是 true 一律
 * 按未授权处理（与后端授权判据一致）。
 */

export interface LibraryWithAccess {
  library_id: string
  name: string
  ai_access?: boolean
}

export function filterAuthorisedLibraries<T extends LibraryWithAccess>(libraries: T[]): T[] {
  return libraries.filter((lib) => lib.ai_access === true)
}
