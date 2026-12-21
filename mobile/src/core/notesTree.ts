/**
 * core/notesTree ——AI 笔记目录树的展示分组（纯函数，无副作用）。
 *
 * 服务端已保证「同层目录在前、文件在后，各自按 name 升序」，这里只保持原顺序，
 * 把嵌套树摊平为「按目录分组」的列表：目录组在前，直接挂在根上的文件收在最后
 * 一个无标题组里。空目录（只有目录、没有文件）不单独占一行，避免空组噪声。
 */

export interface NoteTreeFile {
  type: 'file'
  name: string
  /** 相对笔记区的 POSIX 路径，无前导 `/`；同时是唯一身份。 */
  path: string
  size: number | null
  mtime: string | null
}

export interface NoteTreeDir {
  type: 'dir'
  name: string
  path: string
  children: NoteTreeEntry[]
}

export type NoteTreeEntry = NoteTreeFile | NoteTreeDir

export interface NoteGroup {
  /** 目录相对路径；根目录为空串（该组不显示组标题）。 */
  path: string
  files: NoteTreeFile[]
}

/** 摊平为按目录分组的文件列表（组顺序 = 树的前序遍历顺序）。 */
export function groupNotesByDir(entries: NoteTreeEntry[]): NoteGroup[] {
  const dirGroups: NoteGroup[] = []
  const rootFiles: NoteTreeFile[] = []

  const walk = (list: NoteTreeEntry[], group: NoteGroup | null): void => {
    for (const entry of list) {
      if (entry.type === 'file') {
        if (group) group.files.push(entry)
        else rootFiles.push(entry)
        continue
      }
      const next: NoteGroup = { path: entry.path, files: [] }
      dirGroups.push(next)
      walk(entry.children, next)
    }
  }

  walk(entries, null)
  const groups = dirGroups.filter((group) => group.files.length > 0)
  if (rootFiles.length) groups.push({ path: '', files: rootFiles })
  return groups
}

/** 分组内文件总数（服务端 counts 缺失时的降级口径）。 */
export function countNotesFiles(groups: NoteGroup[]): number {
  return groups.reduce((total, group) => total + group.files.length, 0)
}

/** 分组内文件字节合计（服务端 counts 缺失时的降级口径）。 */
export function sumNotesBytes(groups: NoteGroup[]): number {
  return groups.reduce(
    (total, group) => total
      + group.files.reduce((sum, file) => sum + (file.size ?? 0), 0),
    0,
  )
}
