<script setup lang="ts">
/**
 * AI 名 / 用户名设置：独立名称记录，改名只走这里（灵魂文本不承载名字，
 * 主对话模型也没有改名工具）。保存经 PUT /config/brand/names 带
 * expected_revision 做乐观并发（读到版本号时：品牌 store 里的；它还没读回来时用上一次
 * 保存应答里的，见 knownRevision）；成功后刷新品牌 store（头像随新名字搬运，见
 * src/adapters/web/_brand_admin.py），最多等 5 秒，超时也照常提示已保存（保存已经成功，
 * 刷新在后台继续；等待期间连接档案被切换则不提示，应答属于旧后端）；版本冲突（409）时先
 * 重新读取品牌信息（同样最多等 5 秒）再提示（刷新读不到版本号时，用 409 应答体里的
 * current_revision；等待期间连接档案被切换则不补，应答体属于旧后端），之后再次保存带的
 * 就是当前版本号。保存期间（含等待刷新）输入框锁住，也不跟随品牌 store。后端的名称错误是
 * 扁平体 {error, field, reason}，经 ApiError.body 读取。
 */
import { nextTick, ref, watch } from 'vue'
import { ApiError, currentApiBase } from '../../api/client'
import { putBrandNames } from '../../api/brand'
import { brand, loadBrand } from '../../stores/brand'
import { currentConnectionEpoch } from '../../stores/connectionEpoch'

const aiName = ref(brand.value.ai_name)
const userName = ref(brand.value.user_name)
const busy = ref(false)
const notice = ref('')
const error = ref('')

// 品牌 store 异步刷新（切换连接档案等）晚于本卡挂载时，输入框跟随最新值；
// 用户已编辑后不再被外部刷新覆盖，避免丢失未保存的输入。保存期间 save() 也把它置为 true
// （见 save）。
const touched = ref(false)
watch(brand, (next) => {
  if (touched.value) return
  aiName.value = next.ai_name
  userName.value = next.user_name
}, { deep: true })

function onInput(): void {
  touched.value = true
  notice.value = ''
  error.value = ''
}

/**
 * 400 invalid_name 的提示。后端错误体是扁平的 {error, field, reason}（经 ApiError.body
 * 读取）；reason 取自 src/brand/names.py：not_string / empty / too_long /
 * forbidden_character / reserved / same_as_ai_name（字段 user_name）/ empty_request
 * （字段 null）。不认识的原因码（后端以后新增）退回通用提示。
 */
function invalidNameMessage(field: unknown, reason: unknown): string {
  const fieldLabel = field === 'ai_name' ? 'AI 名' : field === 'user_name' ? '用户名' : '名称'
  switch (reason) {
    case 'not_string': return `${fieldLabel}必须是文本。`
    case 'empty': return `${fieldLabel}不能为空。`
    case 'too_long': return `${fieldLabel}长度超过 32 个字符。`
    case 'forbidden_character': return `${fieldLabel}含有不允许的字符（换行、控制字符、花括号、/ 或 \\）。`
    case 'reserved': return `${fieldLabel}不能是“.”或“..”。`
    case 'same_as_ai_name': return 'AI 名与用户名不能相同。'
    case 'empty_request': return '请至少填写一个名称。'
    default: return `${fieldLabel}格式不符合要求。`
  }
}

/** 400 的提示：只有 invalid_name 才是名称问题；其余（invalid_content、读不出应答体）
 *  是请求本身有误。 */
function badRequestMessage(body: Record<string, unknown> | undefined): string {
  if (body?.error === 'invalid_name') return invalidNameMessage(body.field, body.reason)
  return '请求格式有误，请刷新后重试。'
}

/** 保存之后重新读取品牌信息最长等多久（毫秒）。loadBrand 前面几步（brand.json、形象配置、
 *  头像探测）都是没有超时的裸 fetch，任何一步挂死都会让保存键一直忙着；超时就不再等：
 *  保存成功的分支照常提示「已保存」，409 分支按「没读到版本号」处理（见 save）。 */
const REFRESH_DEADLINE_MS = 5000

/** 执行 load（重新读取品牌信息），最多等 REFRESH_DEADLINE_MS。保存成功后传 () => loadBrand()：
 *  不等补拉 names_revision，品牌主链路不被 GET /config/brand 拖慢；409 之后传
 *  () => loadBrand({ awaitNamesRevision: true })：连同服务端当前的 names_revision 一起读完。
 *  超时后读取仍在后台继续，不取消：它的结果带代次，被之后的 loadBrand 取代的不会落地。 */
async function refreshBrandWithinDeadline(load: () => Promise<unknown>): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined
  try {
    const deadline = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, REFRESH_DEADLINE_MS)
    })
    const refresh = Promise.resolve(load()).then(() => {}, () => {})
    await Promise.race([refresh, deadline])
  } finally {
    clearTimeout(timer)
  }
}

/** 本卡最近一次保存时服务端给出的版本号（成功应答里的 names_revision；409 且重新读取没读到版本号
 *  时，应答体里的 current_revision），连同当时的连接。 */
let confirmedRevision: { value: number; epoch: number; base: string } | null = null

/**
 * 保存时带的 expected_revision：品牌 store 里读到的优先（刷新读完后它最新，以它为准）。store 里
 * 没有时——loadBrand 一开始就把 store 整体重置，版本号要等补拉请求（GET /config/brand）读完才
 * 回来，读取超时的话更晚，迟到的读取落地时 store 又会被整体换一次——用上一次保存时服务端给出的版本号：
 * 什么都不带就是不做并发检查，会悄悄覆盖别处的改名。应答属于当时的后端，连接档案切换过就不用。
 * 两处都没有才不带，也不编造数值：0 是有效版本号。
 */
function knownRevision(): number | undefined {
  const fromStore = brand.value.names_revision
  if (typeof fromStore === 'number') return fromStore
  const saved = confirmedRevision
  if (saved && saved.epoch === currentConnectionEpoch() && saved.base === currentApiBase()) return saved.value
  return undefined
}

async function save(): Promise<void> {
  if (busy.value) return
  busy.value = true
  notice.value = ''
  error.value = ''
  // 保存期间（含保存之后等品牌 store 重新读完的那段）输入框锁住（:disabled="busy"），也不跟随品牌
  // store：loadBrand 一开始就把 store 整体重置成回退名字，touched 为 false 时监听会把它抄进输入框。
  // 结束时：成功 → 输入框写成服务端落账的名称；失败 → 回到保存之前的状态（编辑过的继续保留文字，
  // 没编辑过的继续跟随 store）。
  const wasTouched = touched.value
  touched.value = true
  let saved = false
  let conflicted = false
  // 保存期间连接档案可能被切换：应答（成功时的名称与版本号、409 的 current_revision）属于发出请求
  // 时的后端，不能写到新后端的输入框和品牌信息上
  const epoch = currentConnectionEpoch()
  const base = currentApiBase()
  const sameConnection = (): boolean => epoch === currentConnectionEpoch() && base === currentApiBase()
  try {
    // expected_revision 在后端是可选字段（缺省 = 不做冲突检查）。没读到版本号
    // （GET /config/brand 失败）时不带它，也不编造数值：0 是有效版本号。
    const revision = knownRevision()
    const result = await putBrandNames({
      ai_name: aiName.value,
      user_name: userName.value,
      ...(typeof revision === 'number' ? { expected_revision: revision } : {}),
    })
    // 应答里的新版本号记下来：下面的刷新读完之前（超时之后更是如此）再次保存，带的就是它
    confirmedRevision = typeof result.names_revision === 'number'
      ? { value: result.names_revision, epoch, base }
      : null
    // 保存已经成功：品牌 store 读完（最多等 5 秒，超时不影响这个事实）再提示。输入框要等到这之后
    // 才放开：loadBrand 一开始就把 brand 整体重置成回退值，放开得早，输入框会先被它覆盖。
    await refreshBrandWithinDeadline(() => loadBrand())
    saved = true
    touched.value = false
    if (sameConnection()) {
      aiName.value = result.ai_name
      userName.value = result.user_name
      notice.value = '已保存。'
    } else {
      // 等待期间连接档案被切换：result 属于旧后端，不写进输入框也不提示；输入框改为跟随新连接的
      // 品牌 store（此后 touched 为 false，store 再变时监听接着跟）
      aiName.value = brand.value.ai_name
      userName.value = brand.value.user_name
    }
  } catch (failure) {
    if (failure instanceof ApiError && failure.status === 400) {
      error.value = badRequestMessage(failure.body)
    } else if (failure instanceof ApiError && failure.status === 409) {
      conflicted = true
      // 服务端说带去的版本号已过期：记着的上一次应答里的版本号同样过期，不能再用
      confirmedRevision = null
      // 版本号已过期（名称在别处被改过）：先重新读取品牌信息，连同服务端当前的
      // names_revision，读完（最多等 5 秒）再提示；输入框里用户已改的内容保持不动。
      await refreshBrandWithinDeadline(() => loadBrand({ awaitNamesRevision: true }))
      // 版本号读到了 = 读取在期限内读完，store 里的名称也是刚从服务端读到的
      const refreshed = typeof brand.value.names_revision === 'number'
      // 刷新没读到版本号（失败、超时）时，用 409 应答体里服务端当前的
      // current_revision 补上，再次保存才不会丢掉并发保护。必须在 await 之后设：
      // loadBrand 会整体替换 brand.value。刷新读到的版本号更新，不覆盖；两处都没有时
      // 不带 expected_revision，而不是重发已过期的值。等待期间连接档案被切换过则不补：
      // 这个版本号是旧后端的，写到新后端的品牌信息上会让下一次保存带着错的版本号。
      // 卡片里也记一份：读取超时的话，迟到的读取落地时会把 brand.value 整体换掉，store 里补上的这个
      // 值随之丢掉（knownRevision 仍以 store 里读到的真实版本号为准）
      const current = failure.body?.current_revision
      if (sameConnection() && !refreshed && typeof current === 'number') {
        brand.value.names_revision = current
        confirmedRevision = { value: current, epoch, base }
      }
      // 上面的写入会让对 store 的监听排一次队，它读 touched：趁输入框还锁着让它先跑完。否则读取
      // 超时、store 还是回退名字时，放开之后它会把回退名字抄进没编辑过的输入框
      await nextTick()
      // 没编辑过的输入框照旧跟随 store：读完整的就显示读到的最新名称；没读完的不抄回退值，迟到的
      // 读取落地时监听会接上
      if (!wasTouched && refreshed) {
        aiName.value = brand.value.ai_name
        userName.value = brand.value.user_name
      }
      error.value = '名称已被其他地方修改，请确认后重试。'
    } else if (failure instanceof ApiError && failure.status === 503) {
      error.value = '名称记录暂不可写，请稍后重试。'
    } else {
      error.value = failure instanceof Error ? failure.message : String(failure)
    }
  } finally {
    // 没保存成功：回到保存之前的状态（见上）。没编辑过的输入框保存期间锁着、没跟随 store，这期间
    // store 若变过（例如同一连接上头像卡刷新了品牌信息），现在补上；这类失败发生在发出的请求上，
    // 本次保存没有重置 store。409 分支自己处理（重新读取可能超时，store 还是回退名字）。
    if (!saved) {
      touched.value = wasTouched
      if (!wasTouched && !conflicted) {
        aiName.value = brand.value.ai_name
        userName.value = brand.value.user_name
      }
    }
    busy.value = false
  }
}
</script>

<template>
  <section class="settings-card settings-section" data-testid="brand-names-settings">
    <div class="sec-head">
      <div class="sec-title">
        AI 与用户名称<span class="sec-sub">独立名称记录 · 改名只在此处生效</span>
      </div>
    </div>

    <label class="brand-name-row">
      <span class="tg-label">AI 助手名称</span>
      <input
        v-model="aiName"
        type="text"
        maxlength="32"
        :disabled="busy"
        data-testid="brand-name-ai-input"
        @input="onInput"
      />
    </label>
    <label class="brand-name-row">
      <span class="tg-label">用户名称</span>
      <input
        v-model="userName"
        type="text"
        maxlength="32"
        :disabled="busy"
        data-testid="brand-name-user-input"
        @input="onInput"
      />
    </label>

    <button
      type="button"
      class="settings-primary send-btn"
      data-testid="brand-name-save"
      :disabled="busy"
      @click="save"
    >{{ busy ? '保存中…' : '保存' }}</button>

    <div v-if="notice" class="form-note" data-testid="brand-name-notice">{{ notice }}</div>
    <div v-if="error" class="form-note err" data-testid="brand-name-error">{{ error }}</div>
  </section>
</template>

<style scoped>
.brand-name-row {
  display: block;
  margin: 12px 0;
}
.brand-name-row input {
  display: block;
  width: 100%;
  box-sizing: border-box;
  margin-top: 4px;
  padding: 8px;
  border: 1px solid var(--select-border, var(--border-soft));
  border-radius: 6px;
  background: var(--input-bg, transparent);
  color: var(--text-body, var(--text-main));
}
.brand-name-row input:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
</style>
