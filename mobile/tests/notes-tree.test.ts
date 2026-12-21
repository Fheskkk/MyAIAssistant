/**
 * 目录树展示分组：保持服务端顺序、目录组在前、根文件收在无标题组、空目录不占行。
 */
import { describe, expect, it } from 'vitest'

import {
  countNotesFiles,
  groupNotesByDir,
  sumNotesBytes,
  type NoteTreeEntry,
} from '../src/core/notesTree'

const TREE: NoteTreeEntry[] = [
  {
    type: 'dir',
    name: '周报',
    path: '周报',
    children: [
      {
        type: 'dir',
        name: '2026',
        path: '周报/2026',
        children: [
          { type: 'file', name: '12.md', path: '周报/2026/12.md', size: 100, mtime: null },
        ],
      },
      { type: 'file', name: '总览.md', path: '周报/总览.md', size: 50, mtime: null },
    ],
  },
  { type: 'dir', name: '空目录', path: '空目录', children: [] },
  { type: 'file', name: '根文件.md', path: '根文件.md', size: 25, mtime: null },
]

describe('groupNotesByDir', () => {
  it('目录组按树的前序展开，根目录文件收在最后一个无标题组', () => {
    const groups = groupNotesByDir(TREE)
    expect(groups.map((group) => group.path)).toEqual(['周报', '周报/2026', ''])
    expect(groups[0]?.files.map((file) => file.name)).toEqual(['总览.md'])
    expect(groups[1]?.files.map((file) => file.name)).toEqual(['12.md'])
    expect(groups[2]?.files.map((file) => file.name)).toEqual(['根文件.md'])
  })

  it('空目录不单独占一行（避免只有标题的空组）', () => {
    const groups = groupNotesByDir(TREE)
    expect(groups.some((group) => group.path === '空目录')).toBe(false)
  })

  it('全空树返回空分组，不抛错', () => {
    expect(groupNotesByDir([])).toEqual([])
    expect(groupNotesByDir([{ type: 'dir', name: 'd', path: 'd', children: [] }])).toEqual([])
  })

  it('计数与字节合计覆盖所有分组（服务端 counts 缺失时的降级口径）', () => {
    const groups = groupNotesByDir(TREE)
    expect(countNotesFiles(groups)).toBe(3)
    expect(sumNotesBytes(groups)).toBe(175)
  })
})
