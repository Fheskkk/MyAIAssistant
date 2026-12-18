/**
 * stores/diaryImport ——日记批量导入跨页面运行态。
 *
 * 逐篇上传循环放在模块级单例而非组件内：切换路由卸载 DiaryView 后导入继续，
 * 返回页面时从同一份状态恢复进度；完成结果保留至被页面消费一次。
 *
 * 服务重启/短暂断网会让导入请求连续失败（网关 502）。对网络错误与 5xx 采用
 * 指数退避自动重试；仍失败的文件保留在内存队列中，页面可一键重试失败项。
 * 4xx（日期/文件不合法）不重试。
 */
import { reactive } from 'vue'
import {
  DIARY_FILENAME_RULE,
  DiaryImportError,
  diaryDateFromFilename,
  importDiaryFile,
  isRetryableDiaryImportError,
} from '../api/diary'

export interface DiaryImportState {
  running: boolean
  total: number
  completed: number
  succeeded: number
  unchanged: number
  failed: number
  /** 可重试失败并已保留 File 的篇数；0 = 无待重试项。 */
  retryPending: number
  currentFile: string
  failures: string[]
  lastImportedDate: string | null
  /** 完成时间戳；0 = 无待消费结果（页面展示后清空）。 */
  finishedAt: number
}

/** 单文件失败后的重试策略（测试可注入零等待）。 */
export interface DiaryImportRetryPolicy {
  /** 最大自动重试次数（不含首次尝试）。 */
  maxRetries: number
  /** 第 attempt 次重试前的等待（attempt 从 0 起）。 */
  wait: (attempt: number) => Promise<void>
}

export const DEFAULT_DIARY_IMPORT_RETRY: DiaryImportRetryPolicy = {
  maxRetries: 5,
  wait: (attempt) => new Promise((resolve) => {
    // 1s/2s/4s/8s/16s：覆盖服务重启通常几十秒的不可用窗口。
    setTimeout(resolve, Math.min(16_000, 1000 * 2 ** attempt))
  }),
}

export const diaryImport = reactive<DiaryImportState>({
  running: false,
  total: 0,
  completed: 0,
  succeeded: 0,
  unchanged: 0,
  failed: 0,
  retryPending: 0,
  currentFile: '',
  failures: [],
  lastImportedDate: null,
  finishedAt: 0,
})

/** 失败且可重试的文件（File 不进 reactive，避免 Proxy 干扰 multipart 上传）。 */
let retryFiles: File[] = []

/** 逐篇顺序导入（保持文件选择顺序与同日期覆盖次序）；重复调用在运行期直接忽略。 */
export async function startDiaryImport(
  files: File[],
  policy: DiaryImportRetryPolicy = DEFAULT_DIARY_IMPORT_RETRY,
): Promise<void> {
  if (diaryImport.running || files.length === 0) return
  retryFiles = []
  await runImport(files, policy, { resetRetry: true })
}

/** 重新导入上一轮可重试失败的文件；无可重试项或正在导入时忽略。 */
export async function retryFailedDiaryImport(
  policy: DiaryImportRetryPolicy = DEFAULT_DIARY_IMPORT_RETRY,
): Promise<void> {
  if (diaryImport.running || retryFiles.length === 0) return
  const files = retryFiles
  retryFiles = []
  await runImport(files, policy, { resetRetry: false })
}

async function runImport(
  files: File[],
  policy: DiaryImportRetryPolicy,
  options: { resetRetry: boolean },
): Promise<void> {
  diaryImport.running = true
  diaryImport.total = files.length
  diaryImport.completed = 0
  diaryImport.succeeded = 0
  diaryImport.unchanged = 0
  diaryImport.failed = 0
  if (options.resetRetry) diaryImport.retryPending = 0
  diaryImport.currentFile = ''
  diaryImport.failures = []
  diaryImport.lastImportedDate = null
  diaryImport.finishedAt = 0
  const retryable: File[] = []
  try {
    for (const file of files) {
      diaryImport.currentFile = file.name
      try {
        const result = await importWithRetry(file, policy)
        if (result.changed === false) {
          diaryImport.unchanged += 1
        } else {
          diaryImport.succeeded += 1
        }
        diaryImport.lastImportedDate = result.date
      } catch (e) {
        diaryImport.failed += 1
        diaryImport.failures.push(
          `${file.name}：${e instanceof Error ? e.message : String(e)}`)
        if (isRetryableDiaryImportError(e)) retryable.push(file)
      }
      diaryImport.completed += 1
    }
  } finally {
    retryFiles = retryable
    diaryImport.retryPending = retryable.length
    diaryImport.currentFile = ''
    diaryImport.running = false
    diaryImport.finishedAt = Date.now()
  }
}

async function importWithRetry(file: File, policy: DiaryImportRetryPolicy) {
  // 文件名门禁在上传前执行：400 属于不可重试错误，失败文件也不进入重试队列。
  if (!diaryDateFromFilename(file.name)) {
    throw new DiaryImportError(DIARY_FILENAME_RULE, 400)
  }
  let attempt = 0
  for (;;) {
    try {
      return await importDiaryFile(file)
    } catch (error) {
      if (!isRetryableDiaryImportError(error) || attempt >= policy.maxRetries) throw error
      await policy.wait(attempt)
      attempt += 1
    }
  }
}

/** 页面已展示本次结果：清空待消费标记（失败文件队列保留，供重试按钮使用）。 */
export function acknowledgeDiaryImport(): void {
  diaryImport.finishedAt = 0
  diaryImport.failures = []
}

/** 测试专用：复位模块内存态（状态与失败文件队列）。 */
export function __resetDiaryImportForTests(): void {
  retryFiles = []
  Object.assign(diaryImport, {
    running: false, total: 0, completed: 0, succeeded: 0, unchanged: 0,
    failed: 0, retryPending: 0, currentFile: '', failures: [],
    lastImportedDate: null, finishedAt: 0,
  })
}
