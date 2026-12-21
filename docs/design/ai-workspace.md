# AI 文档区（客户端名「<助手名> 的笔记」）设计

> 基线：`trae/agent-1dd5053c2f5bb260` = `164537d`（merge: 飞书端下线 + 浏览器网页版残留清理），工作树干净。
> 性质：**只读调研 + 设计文档**。本文件不修改 `src/`、`frontend/`、`mobile/`，不提交、不推送。
> 本文所有"现有实现"结论都来自仓库代码（链接到具体文件）；"需要新写"的部分按 §9 拆分，
> 不假装仓库里已经有写入能力。

---

## 0. 一句话结论

给 AI 一块**只有它能写、用户只能看**的 Markdown 文档树：落在数据根下的
`data/notes/`，**文件系统即唯一权威**（不建索引、不写 PG、不发事件）；AI 通过 7 个
`notes_*` 工具自行管理（目录/读写/移动/删除），删除进 30 天回收站；服务端只暴露两个
`GET` 接口给客户端；客户端标题一律取当前助手名拼成「`<助手名> 的笔记`」，取不到时
兜底「助手笔记」，不硬编码任何名字。

三条硬边界：

1. **只有 `.md`，且只在 `data/notes/` 内**——路径按目录 fd 逐段打开（`O_NOFOLLOW`），
   `..`、绝对路径、盘符、UNC、符号链接、跨设备挂载点全部拒绝。
2. **不允许执行**——notes 工具不派生子进程、不作为模块 import、不进入知识摄取；
   客户端渲染只接受"先转义、再放行少量 Markdown 语法"的安全子集。
3. **用户端零写接口**——服务端只有两个 `GET`，客户端没有编辑控件；"写"只发生在
   AI 的工具调用里（主对话可写，后台执行体只读）。

---

## 1. 现状事实（代码依据）

### 1.1 数据根与现有目录

- 数据根由 [paths.py](file:///workspace/MyAIAssistant-hhkqrthy/src/common/paths.py#L141-L146)
  单点解析（`ASSISTANT_DATA_DIR` > `ASSISTANT_RUNTIME_DIR` 派生 > 缺省 `data/`）。
  生产身份要求显式路径且不得落在代码仓库内（同文件 `validate`）。
- 现有数据根子目录：`assets/`（资产权威）、`brand/`（品牌名与头像）、`avatars/`（形象）、
  `soul/` + `soul_versions/`、`state/`（各域 JSON）、`diary/` + `diary_versions/`、
  `knowledge/`（派生状态）、`intention.json`、`accounting.db`、`server_identity.json`。
- 结论：`notes/` 是**新目录**，与既有目录零重叠，不需要迁移任何旧数据。

### 1.2 工具注册与执行边界

- 工具实现与 schema 同文件注册（`@tool`），注册表与执行边界在
  [registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L519-L678)：
  未知工具 / 白名单外 / `blocked` 一律降级为 `ok=false` 的 `tool_result`，不中断对话轮。
- 工具返回统一截断到 **8000 字符**（`TOOL_RESULT_MAX_CHARS`，
  [registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L166-L175)）。
  所以 `notes_read` 必须**自己分页**，不能靠执行边界截断（截断会切在 Markdown 中间）。
- 工具失败分型：`ToolRejected`（越权，另记审计日志）/ `ToolFailed`（授权区内的预期失败）
  ——[registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L181-L190)。
- 工具函数**在事件循环里同步执行**（`fn(**args)`，见
  [registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L692-L695)），
  也允许 `async def`。notes 的磁盘 I/O 走 `async def` + `asyncio.to_thread`，
  避免长写/等锁卡住对话轮。
- **现状：仓库里没有任何"AI 写文件"的工具。** 已注册工具只有 `read_file`/`list_files`、
  `knowledge_*`、`conversation_*`、`intention_*`、`accounting_*`、`web_search`、
  `claude_code`、`dispatch_task`/`resolve_delivery`、`request_tool_extension`、`get_time`。

### 1.3 现有只读文件工具为什么不能直接当"文档区"

`read_file` / `list_files` 有两道闸：物理白名单根 + `LibraryReadGate` 的 allow-list
（[registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L239-L329)），
只放行"已授权的日记目录 + 已授权未退役的摄取库子树"，其余（含 `state/`、`soul/`、
`assets/`）一律不可读。

因此：

- 不把 `notes/` 加进 `LibraryReadGate`。否则 AI 能绕过 notes 工具的限额与命名规则，
  直接用 `read_file("notes/...")` 读任意内容，还和"知识资料"语义混在一起。
- notes 有**独立一套工具与路径解析**，只共享"执行边界/截断/失败分型"这些机制。

### 1.4 后台执行体的工具面

| 执行体 | 白名单来源 | 现状 |
| --- | --- | --- |
| 主对话（`dialogue_executor`） | `main._dialogue_tool_whitelist()`（[main.py](file:///workspace/MyAIAssistant-hhkqrthy/src/main.py#L1274-L1296)） | 直调知识/回忆/意图/只读文件/账本/预算 |
| `dispatch_task` 派发的完整任务体（`executor`） | 无 whitelist，只有 `blocked={"dispatch_task","resolve_delivery"}`（[main.py](file:///workspace/MyAIAssistant-hhkqrthy/src/main.py#L2867-L2882)） | 可调用除 blocked 外的全部工具 |
| 定时/自主执行环 | `task_runner.AUTONOMOUS_TOOL_WHITELIST`（[task_runner.py](file:///workspace/MyAIAssistant-hhkqrthy/src/kernel/task_runner.py#L28-L45)） | 基础只读 + 知识家族；契约写明"你没有写类工具" |

结论：notes 的读写权限必须按这三个执行体分别配置，不能只靠"工具本身很安全"。

### 1.5 web 适配器与契约面

- 路由按域拆在 `src/adapters/web/routers/*.py`，由
  [WebAdapter._register_routes](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/__init__.py#L1619-L1659)
  按固定顺序装配；路由快照测试
  [test_web_route_snapshot.py](file:///workspace/MyAIAssistant-hhkqrthy/tests/unit/test_web_route_snapshot.py)
  冻结"方法 + 路径 + handler 名 + 顺序"。
- 认证是**单点中间件**：除 `/healthz`（仅回环）与品牌/形象公开文件外，全部 HTTP 路由都要
  Bearer（[middleware.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/routers/middleware.py#L40-L63)）。
  notes 不需要任何豁免，自动受保护。
- 错误面统一信封 `{error, detail, request_id}`，稳定码集中在
  [errors.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/errors.py#L53-L185)
  （只追加、不复用语义）。
- OpenAPI 元信息、域标签与静态说明书由
  [openapi_contract.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/openapi_contract.py#L61-L109)
  决定；`docs/api/openapi.json`、`docs/api/server-api.md` 由
  `scripts/generate_openapi.py` 生成，CI 用 `--check` 校验
  （[test_openapi_contract.py](file:///workspace/MyAIAssistant-hhkqrthy/tests/unit/test_openapi_contract.py#L1-L8)）。
- 只读 GET + JSON 的先例：`GET /diary`、`GET /diary/{day}`
  （[diary.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/routers/diary.py#L41-L65)），
  都是 `asyncio.to_thread` 调域服务、异常映射成统一错误码。

### 1.6 客户端"助手名"的唯一来源

两端都已经有品牌 store，且名称链一致：

- 桌面 [brand.ts](file:///workspace/MyAIAssistant-hhkqrthy/frontend/src/stores/brand.ts#L1-L18)：
  AI 自设名（identity.md）> 形象 `display_name` > `brand.json` 的 `ai_name`；
  缺省 `BRAND_FALLBACK.ai_name = 'zero'`。
- 安卓 [brand.ts](file:///workspace/MyAIAssistant-hhkqrthy/mobile/src/stores/brand.ts#L170-L180)：
  `companion.ai_name > companion.display_name > brand.ai_name`，缺省 `'zero'`。
- 桌面 `document.title` 用 `brand.app_title`（品牌面），**本期不改**。

所以动态标题不新增接口：客户端拿 `brand.ai_name` 拼标题即可；`'zero'` 是真实默认名，
不是"取不到"，不要按名字字面判空。

### 1.7 客户端 Markdown 渲染现状

- 桌面 [ChatView.vue](file:///workspace/MyAIAssistant-hhkqrthy/frontend/src/views/ChatView.vue#L455-L463)
  与安卓 [markdown.ts](file:///workspace/MyAIAssistant-hhkqrthy/mobile/src/core/markdown.ts)
  各有一份"先整体转义，再只放行 `**粗体**`/`` `代码` ``/换行"的极小渲染器。
- 桌面另有 `@milkdown/kit`（[package.json](file:///workspace/MyAIAssistant-hhkqrthy/frontend/package.json)），
  但只用于**日记编辑**（[DiaryMarkdownEditor.vue](file:///workspace/MyAIAssistant-hhkqrthy/frontend/src/components/DiaryMarkdownEditor.vue#L1-L20)），
  是重编辑器、编辑态组件；安卓没有对应依赖。
- 结论：笔记预览**不能直接复用**这两个渲染器（只支持粗体/代码，AI 写的标题/列表会变成
  一坨文字），也不建议为只读预览引入 milkdown 编辑态。需要新写一份两端同款的安全子集
  渲染器（§6.5）。

### 1.8 备份与恢复面

- 日常镜像备份的源清单写死为
  `("assets","soul","soul_versions","state","diary","diary_versions")`
  （[scripts/backup.py](file:///workspace/MyAIAssistant-hhkqrthy/scripts/backup.py#L74-L76)）。
- 联合备份整棵复制的数据根子目录写死为 `("soul","state","soul_versions","diary_versions")`
  （[joint_backup.py](file:///workspace/MyAIAssistant-hhkqrthy/src/storage/joint_backup.py#L90-L95)），
  另有 `assets/`、`diary/`、`avatars/`、`brand/`、`accounting.db` 的显式分支。
- 结论：**新目录不会自动进备份**。要让笔记可备份/可恢复，必须在这两个清单各加一项（§2.5）。

---

## 2. 存储与目录

### 2.1 位置与命名

| 项 | 决定 | 理由 |
| --- | --- | --- |
| 数据根位置 | `<数据根>/notes/` | 与 `diary/`、`soul/`、`assets/` 同级；随 `ASSISTANT_DATA_DIR` / 统一运行根一起搬迁，备份口径一致 |
| 代码内名字 | `notes`（模块 `src/notes/`、工具 `notes_*`、路由 `/notes`、常量 `NOTES_*`） | 全仓库目录都是英文单数小写（`assets/soul/state/diary/brand/avatars`），保持一致 |
| 客户端名字 | `<助手名> 的笔记`，兜底「助手笔记」 | 用户原话要求；名字动态取自品牌，不硬编码 |
| AI 视角称呼 | 「你的笔记」 | 工具描述与系统提示里用第二人称，不掺品牌名 |
| 为什么不用 `ai-workspace` | 拒绝 | 客户端叫「笔记」，仓库口径应跟领域名；"workspace" 暗示可放任意产物/可执行，与"只写 Markdown"冲突 |
| 回收站 | `<数据根>/notes_trash/` | 放在文档根**之外**：AI 的树里不会出现"回收站"目录，也不占 AI 的可见命名空间 |
| 写入临时区 | `<数据根>/notes_tmp/` | 临时文件不落在 `notes/` 内，AI 树扫描不会被半截文件污染 |

权限（服务进程侧）：`notes/`、`notes_trash/`、`notes_tmp/` 均 `0700`；
临时文件 `0600`；新建文件 `0644 & ~umask`（默认 `0600` 更稳，见 §8）。

### 2.2 文件系统即唯一权威（不建索引）

| 方案 | 结论 |
| --- | --- |
| PG 表 + 文件双写 | 拒绝：出现第二权威，删文件/删表不一致，备份恢复要额外对账 |
| JSON 索引 `state/notes.json` | 拒绝：只是一份缓存，崩溃后要重建，收益不抵风险 |
| 纯目录扫描 | **采用**：文件数 ≤ 500、深度 ≤ 6，一次全量 `os.scandir` 是毫秒级；写前扫描还能顺手做配额与合规判定 |

推论（明确写进契约）：

- 服务启动**不扫描**、不建目录（首次写入时懒建）；`notes/` 不存在 = 空文档区。
- 写/删/移动前**全量扫描一次**做配额与重名判定——没有内存计数缓存，也就没有"缓存与磁盘不一致"。
- `GET /notes/tree` 每次现场扫；客户端不做增量同步（数据量小）。
- 不做全文检索、不进 `knowledge_search`、不建 pgvector 索引（§11 待产品确认是否要检索）。

### 2.3 命名规则（目录与文件）

以相对 `notes/` 的 POSIX 路径为准，逐段校验：

| 规则 | 值 | 说明 |
| --- | --- | --- |
| 字符编码 | 必须能编成 UTF-8；存储前 `unicodedata.normalize("NFC")` | 防 macOS NFD / Windows 组合字符造成"同名不同串" |
| 允许 | **除禁止字符外的可见 Unicode**：中文、日文、拉丁字母、数字、空格、`-` `_` `.` `(` `)` `（）` `[]`、`#` `%` `@` `&` `+` `,` `，` `、` `'` | 笔记标题天然含中文与空格；`#`/`%` 在 query 里由 `encodeURIComponent` 处理，不需要额外禁 |
| 禁止字符 | `/` `\` `:` `*` `?` `"` `<` `>` `|`、所有控制字符（含 `\x00` `\n` `\t`）、Unicode `Cc`/`Cf` | 跨平台（尤其 Windows 客户端展示/导出）；`Cc/Cf` 也挡住零宽字符与 emoji 连接符 |
| 禁止形态 | 空串、`.`、`..`、首尾空白、结尾 `.` 或空格 | Windows 不接受；`..` 是穿越入口 |
| 隐藏文件 | **禁止**名字以 `.` 开头 | 同时挡掉 `.git`、`.env`、编辑器临时文件 |
| Windows 保留名 | 禁止 `CON PRN AUX NUL COM1-9 LPT1-9`（忽略大小写与扩展名） | 备份/导出到 Windows 不炸 |
| 段长度 | ≤ 60 个字符（Unicode 码位） | 60 个汉字 = 180 字节，留足 255 字节上限 |
| 整路径长度 | ≤ 300 个字符 | 也受服务端 `PATH_MAX` 约束 |
| 深度 | ≤ 6 层（`notes/` 为第 0 层） | 目录 + 文件都算 |
| 文件扩展名 | 必须 `.md`（大小写不敏感；规范化为小写 `.md` 落盘） | 只允许 Markdown |
| 目录名 | 不得以 `.md` 结尾 | 避免"同名一目录一文件"的歧义 |
| 重名判定 | 同目录下 `NFC + casefold` 归一后必须唯一 | 防 Windows/macOS 大小写不敏感撞名 |

### 2.4 目录结构示例

```
<数据根>/
├── notes/                      # AI 文档区（唯一权威；用户只读可见）
│   ├── 总览.md
│   ├── 周报/
│   │   ├── 2026-12.md
│   │   └── 2026-11.md
│   └── 灵感/
│       └── 产品想法.md
├── notes_tmp/                  # 原子写临时区（0600；1 小时后自动清理）
├── notes_trash/                # 回收站（30 天；按条目一目录）
│   └── 20261221T093012Z-1a2b3c4d/
│       ├── meta.json
│       └── payload/…
└── state/
    └── notes.json              # 仅"上次清理时间"等运维位点，不是文档索引
```

### 2.5 备份与恢复

需要改两个清单（各追加一项，不改格式版本）：

1. `scripts/backup.py` 的 `DIR_SOURCES` 追加 `"notes"` → 日常镜像备份包含笔记。
2. `src/storage/joint_backup.py` 的 `_DATA_DIRS` 追加 `"notes"` → 联合备份按
   `data_dirs/notes/` 整棵复制，恢复时按同名目录回写。

明确的取舍：

- `notes_trash/` **不进联合备份**（临时可恢复窗口，不是长期数据）；日常镜像备份可含，
  由运维决定；恢复时包里没有的目录保留现场（现有语义）。
- 不新增 manifest 字段 → **不升 `FORMAT_VERSION`**（4 不变），旧包仍可恢复；
  新包在旧程序上恢复时 `data_dirs/notes` 会被忽略（多出的目录不影响校验）。
- 恢复后不需要重建索引（没有索引）；但**必须重扫一次配额**——本设计不缓存计数，
  天然满足。
- 备份并发安全：写入是"临时文件 + 同文件系统 `os.replace`"，备份只会看到旧版或新版，
  不会看到半截文件。

### 2.6 旧数据迁移 = 零

- 不移动、不改名、不读取任何既有目录；`data/notes/` 缺席即空态。
- 没有历史"AI 文档"可迁移——仓库现状没有任何 AI 写文件能力（§1.2）。
- 升级后第一次写自动建目录；不写就不会有目录，卸载/回滚不残留状态（除空目录）。
- 唯一的历史包袱：如果运维手工在 `notes/` 放过非 `.md` 或不合规名字的文件，
  服务**不列出、不可读写、不计入配额**，只记一条 warning（§12 已知限制）。

### 2.7 与日记 / 知识库 / 图库的边界

| 边界 | 规则 |
| --- | --- |
| 日记 | 日记是内置知识库、用户可编辑；笔记区是 AI 私有产出、用户只读。两者不互相引用、不同步 |
| 知识库 | 笔记**不自动入库**，AI 不能用 `knowledge_search` 搜到笔记；需要沉淀时由用户显式把内容作为资料上传 |
| 摄取目录 | `notes/` 不得成为 ingest root；现有 `_ingest_root_overlaps_data_root` 已拒绝摄取根与数据根重叠（[main.py](file:///workspace/MyAIAssistant-hhkqrthy/src/main.py#L2275-L2285)），本设计不改这条 |
| 图库 | 无关系；笔记里不放图片二进制（Markdown 里出现图片语法按纯文本展示，见 §6.5） |

---

## 3. AI 工具

### 3.1 工具清单与命名

沿用仓库 `动词_对象` 的 snake_case（`knowledge_search`、`intention_create`），
统一 `notes_` 前缀；**不另造 `workspace_*`/`doc_*` 第二套名字**。

| 工具 | 阶段 | 一句话 |
| --- | --- | --- |
| `notes_list` | P0 | 列一层目录（目录在前） |
| `notes_read` | P0 | 按行读一段正文（自己分页） |
| `notes_write` | P0 | 写文件（`create`/`replace`/`append` 三模式，合并"新建"与"覆盖"为一个 schema） |
| `notes_mkdir` | P0 | 建目录（可带父级） |
| `notes_move` | P0 | 移动/重命名文件或目录（不覆盖） |
| `notes_delete` | P0 | 删除到回收站（文件直接删；目录需 `recursive`） |
| `notes_restore` | P0 | 按路径恢复回收站里最新一份（误删补救） |
| `notes_search` | P2（暂不做） | 文本搜索；本期靠 `notes_list` 逐层看，避免过早引入检索语义 |

不新增"批量"工具：一次调用只处理一个路径，把单次影响面压到可审计、可回滚。

### 3.2 工具 schema（P0）

所有 `path` 都是**相对 `notes/` 的 POSIX 路径**（不带前导 `/`，不带 `notes/` 前缀）。
返回都是纯文本（Markdown/中文），错误用 `ToolRejected`/`ToolFailed` 固定文案。

| 工具 | 参数 | 返回（示例形态） |
| --- | --- | --- |
| `notes_list` | `path: str = ""`（空 = 根） | 每行一项：`周报/`、`周报/2026-12.md  2.1 KB  2026-12-21 09:12`；末尾 `（共 N 项）`；超过 200 项写 `另有 N 项未列出，请用 path 缩小范围` |
| `notes_read` | `path: str`、`start_line: int = 1`、`max_lines: int = 200` | 首行元信息 `文件：周报/2026-12.md（第 1-120 行 / 共 120 行，2.1 KB，更新于 2026-12-21 09:12）` + 空行 + 正文；被行数或字符上限截断时末尾提示下一次 `start_line` |
| `notes_write` | `path: str`、`content: str`、`mode: "create"\|"replace"\|"append" = "replace"` | `已写入 周报/2026-12.md（2,345 字节，共 120 行；更新于 2026-12-21 09:30）` |
| `notes_mkdir` | `path: str` | `已创建目录 周报/`；已存在 → `目录已存在：周报/`（不报错） |
| `notes_move` | `from_path: str`、`to_path: str` | `已移动 灵感/旧名.md → 灵感/新名.md` |
| `notes_delete` | `path: str`、`recursive: bool = false` | `已移入回收站：周报/2026-11.md（30 天内可用 notes_restore 恢复）` |
| `notes_restore` | `path: str` | `已恢复 周报/2026-11.md（回收于 2026-12-21 09:30）` |

语义细节：

- `notes_write` 三种模式：
  - `create`：目标已存在 → 失败（不静默覆盖）；
  - `replace`：存在则整体替换（旧内容 ≥ 8 KiB 时先做覆盖快照，§7.3），不存在则等价 `create`；
  - `append`：目标必须存在，追加到末尾（末尾无换行时自动补一个 `\n`）。
- `content` 必须是 `str`；写入前校验能编成 UTF-8（Python `str` 天然可以，但拒绝孤立代理字符）。
- `notes_delete`：文件 → 直接进回收站；目录 → 必须 `recursive=true`，且子树条目数 > 50 时拒绝
  （`目录太大（N 项），请先分批删除`），避免一次删掉整棵树。
- `notes_move`：目标存在 → 拒绝（不做"覆盖式移动"）；跨目录移动即重命名，不做拷贝。
- 所有工具对"父目录不存在"的处理：`notes_write`/`notes_mkdir` 自动建父级；`notes_move`
  不自动建目标父级（目标父目录必须已存在，失败文案说明）。

### 3.3 返回文本与 8K 截断

- `notes_read` 自己按 `max_lines` 与 **约 6000 字符** 双上限切分（给元信息与提示留余量），
  保证返回值永远 < 8000，不触发执行边界的 `[truncated]`。
- `notes_list` 最多 200 项（先过滤后截断），超限给"另有 N 项"提示，不返回半行。
- 其他工具返回单行，天然不会超限。
- 失败文案一律**不含绝对路径、不含 OS 异常类型**（与 `read_file` 同口径：
  [builtin.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/builtin.py#L578-L593)）。

### 3.4 权限矩阵

| 能力 | 主对话 AI | `dispatch_task` 任务体 | 定时/自主执行环 | 桌面客户端 | 安卓客户端 | 运维（文件系统） |
| --- | --- | --- | --- | --- | --- | --- |
| 列目录 `GET /notes/tree` | ✅ `notes_list` | ✅ | ✅ | ✅ | ✅ | ✅ |
| 读文件 `GET /notes/file` | ✅ `notes_read` | ✅ | ✅ | ✅ | ✅ | ✅ |
| 写/建/移/删/恢复 | ✅ | ❌ | ❌ | ❌（无接口） | ❌（无接口） | ✅（手工） |
| 执行任何程序 | ❌ | ❌（notes 不提供） | ❌ | ❌ | ❌ | ❌（不提供入口） |

落地方式（三处，缺一不可）：

1. `src/tools/families.py` 追加两个常量（只追加，不动 `KNOWLEDGE_TOOL_NAMES`）：
   ```python
   NOTES_TOOL_NAMES = frozenset({... 7 个 ...})
   NOTES_READ_TOOL_NAMES = frozenset({"notes_list", "notes_read"})
   ```
2. 主对话：`main._dialogue_tool_whitelist()` 加 `*tools_builtin.NOTES_TOOL_NAMES`。
3. 任务体：`main` 构造 `executor` 时把写类工具并入 `blocked`：
   `blocked={"dispatch_task","resolve_delivery", *(NOTES_TOOL_NAMES - NOTES_READ_TOOL_NAMES)}`；
   定时环：`AUTONOMOUS_TOOL_WHITELIST = AUTONOMOUS_BASE_TOOL_NAMES | KNOWLEDGE_TOOL_NAMES | NOTES_READ_TOOL_NAMES`。

为什么任务体只读：派发任务无人盯着，写的是用户可见区域，出了问题只能靠回收站兜底；
"整理完自动写成笔记"确实有价值，但那是一个明确的产品开关（§11 待确认第 4 条），
不能靠"任务体碰巧能写"默认打开。

### 3.5 让模型知道有这个文档区

- **只在 `SYSTEM_DIRECTIVES` 追加一句**（[context.py](file:///workspace/MyAIAssistant-hhkqrthy/src/kernel/context.py#L111-L129)），
  不注入目录树、不注入文件名、不注入正文：

  > 你自己有一块笔记区（用户只能看、不能改）：用 notes_list 看目录、notes_read 读取、
  > notes_write 写入、notes_mkdir 建目录、notes_move 移动、notes_delete 删除（进回收站 30 天，
  > 误删可用 notes_restore 恢复）；只写 Markdown，不要写密钥、密码或他人的隐私信息。

- 工具 schema 的 `description` 里自述"你的笔记、用户可见只读、只允许 .md"，
  模型不调工具也知道边界。
- 不做"每次把树塞进 system"：树会随写入变化，塞进去既贵又会命中前缀缓存失效；
  需要时模型自己 `notes_list`。
- 已知影响：`SYSTEM_DIRECTIVES` 是测试断言的字面（`tests/unit/test_context_date.py`、
  `test_knowledge_catalog_tool.py`），追加后要同步跑这两支测试。

### 3.6 实现落点与装配

| 文件 | 内容 |
| --- | --- |
| `src/notes/config.py` | 限额常量（§8）+ 前缀/保留名常量 |
| `src/notes/errors.py` | `NotesError` 家族（`InvalidPath` / `NotFound` / `QuotaExceeded` / `Conflict` / `Unavailable`），文案固定 |
| `src/notes/paths.py` | 路径校验 + 目录 fd 逐段打开（§4.1） |
| `src/notes/store.py` | `list/read/write/mkdir/move/delete/restore/tree` + 配额扫描 + 回收站 + 清理 |
| `src/tools/notes_tools.py` | 7 个 `@tool`（`async def` → `asyncio.to_thread(store.*)`）+ `bind(store)` |
| `src/adapters/web/routers/notes.py` | 两个只读 GET（§5） |
| `src/main.py` | 构造 `NotesStore(data_root)` → `notes_tools.bind(store)` → `WebAdapter(notes_service=store)` → 白名单/blocked || `src/tools/families.py` | `NOTES_TOOL_NAMES` / `NOTES_READ_TOOL_NAMES` |
| `src/kernel/context.py` | 系统提示一句 |
| `src/kernel/task_runner.py` | 自主白名单并入只读子集 |

工具拿 store 的方式沿用现有"装配根注入"纪律（与 `bind(model=...)` 同款）：
`notes_tools.bind(store)` 由 `main` 调一次；未绑定时工具返回 `ok=false`
（"笔记区未接入"），不隐式按 cwd 自建目录。

---

## 4. 权限与安全

### 4.1 路径解析算法（唯一入口）

所有读写都走 `src/notes/paths.py` 的同一个函数，**不做"先拼字符串再 resolve"**：

```text
open_notes_path(root_fd, rel_path, *, want: "dir" | "file" | "create_file")
1. rel_path 必须是 str；拒绝 NUL / 控制字符 / 长度 > 300
2. 拒绝绝对路径：以 "/" 或 "\" 开头、^[A-Za-z]:、UNC "\\\\"、以 "~" 开头
3. 反斜杠统一成 "/"；split("/") 后逐段：
   - 拒绝 ""（含 "//" 与结尾 "/"）、"."、".."
   - 逐段跑 §2.3 的命名规则（含保留名/点开头/长度/NFC）
4. 段数（深度）<= 6；want=file/create_file 时最后一段必须以 .md 结尾且不是目录名形态
5. 从已打开的 root_fd 开始逐段 openat：
   dir : os.open(seg, O_RDONLY|O_DIRECTORY|O_NOFOLLOW, dir_fd=parent)
   file: os.open(seg, O_RDONLY|O_NOFOLLOW, dir_fd=parent)
   create_file: 只在最后一段用 O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW
6. 每打开一级目录后 fstat：st_dev 必须等于 root 的 st_dev（拒绝挂载点逃逸）
7. 任一步 ELOOP/ENOTDIR/EXDEV/ENOENT → 统一错误（不把 OS 错误文本回给模型）
```

为什么用 fd 相对打开而不是 `Path.resolve()` 后做前缀比较：

- `O_NOFOLLOW` 让**任何一级**符号链接直接失败，不存在"校验时不是链接、打开时变成链接"
  的 TOCTOU 窗口；
- `..` 在字面阶段就被拒绝，不依赖 `resolve()` 的归一化行为；
- 绝对路径没有入口（所有段都相对 fd）；
- `st_dev` 校验挡住"note 目录里被挂了一个别的文件系统"的逃逸。

`resolve_gated_path`（[registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L388-L424)）
仍保留给 `read_file`/`list_files` 用，notes 不复用它——两套路径语义不能混（它允许绝对
路径入参，notes 明确禁止）。

### 4.2 拒绝清单（全部返回同一句固定文案 + 一条 warning 日志）

| 攻击/误用 | 处置 |
| --- | --- |
| `../../etc/passwd`、`a/../../b` | 字面拒绝 `..` 段 |
| `/etc/passwd`、`C:\Windows\...`、`\\\\host\\share` | 拒绝绝对路径/盘符/UNC |
| `~/.ssh/id_rsa`、`~root/x` | 拒绝 `~` 开头（不做 expanduser） |
| `notes/../../x` | 拒绝（`notes/` 不是合法段前缀；工具只收相对路径） |
| 符号链接（文件或目录任一层） | `O_NOFOLLOW` + `ELOOP` 拒绝 |
| 挂载点 | `st_dev` 不等 → 拒绝 |
| 隐藏文件 `.env`、`.git/config` | 点开头拒绝 |
| `CON`、`NUL.md`、`a.`、`a ` | 保留名/结尾规则拒绝 |
| 非 `.md`（`x.txt`、`x.md.exe`、`x.MD`） | 扩展名拒绝（`.MD` 允许但规范化为 `.md`） |
| 超长名字/超深路径 | 段长/深度/整路径上限拒绝 |
| NUL 字节、控制字符、非法 UTF-8 代理 | 拒绝 |
| 不存在的路径 | "笔记不存在"（`ToolFailed`，不是越权） |

### 4.3 文件与内容约束

- 只写 `.md`；不做 HTML/TXT/CSV 等"顺手支持"。
- 正文必须 UTF-8；读时 `errors="strict"`，遇到非 UTF-8（运维手工拷进来的 GBK 文件）
  → `ToolFailed("笔记不是 UTF-8 文本，无法读取")`，不返回乱码。
- 写入统一 `\n` 换行（把 `\r\n` 规范成 `\n`），避免三端 diff 抖动。
- 空文件允许（0 字节）；`content` 为空串 + `append` 视为无效（提示"内容为空"）。
- 单次写入上限与单文件上限见 §8；超限**拒绝**并说明当前用量，不做静默截断。

### 4.4 原子写与并发

写入流程（全部在 `asyncio.to_thread` 的工作线程里）：

```text
1. 在 notes_tmp/ 建临时文件（O_CREAT|O_EXCL|O_NOFOLLOW, 0600）
2. write + flush + os.fsync(fd)
3. 目标路径经 §4.1 校验并打开父目录 fd；确认目标不是符号链接/目录
4. os.rename(tmp_name, target_name, src_dir_fd=tmp_fd, dst_dir_fd=parent_fd)  ← 同文件系统原子替换
5. os.fsync(parent_fd)
6. 失败：清理临时文件（best-effort），目标保持原样
```

- **不覆盖非普通文件**（`stat` 后 `S_ISREG` 才替换），避免把 FIFO/设备节点当笔记写。
- 并发：
  - 进程内：`NotesStore` 持一把 `threading.RLock`（所有写操作串行）；
  - 跨进程：复用 `governance.domain_lock(root, "notes_write")` 的**同款思路**
    （[governance.py](file:///workspace/MyAIAssistant-hhkqrthy/src/storage/governance.py#L126-L135)），
    但用**有界重试 + 非阻塞**（`LOCK_NB`，预算 2 秒，间隔 100ms）；拿不到 →
    `ToolFailed("笔记区正在被其他操作占用，请稍后重试")`，不无限阻塞。
  - 生产单进程由数据根运行锁保证（[runtime_lock.py](file:///workspace/MyAIAssistant-hhkqrthy/src/common/runtime_lock.py#L1-L20)），
    备份是只读方，靠原子替换保证读到的不是半截文件。
- 读并发写：读到的要么旧版要么新版；`GET /notes/file` 返回的 `sha256` 与 `content` 同一次读，
  不会出现"哈希对不上正文"。

### 4.5 不允许执行任何程序

| 面 | 保证 |
| --- | --- |
| notes 工具 | 不 import 被写文件、不 `subprocess`、不 `exec`、不当作模板渲染 |
| 服务端 | `.md` 永远以 `application/json` 里的字符串返回，不以 `text/html` 直出 |
| 客户端 | 渲染器先转义全部文本，只自建安全标签（§6.5）；从不 `v-html` 原始 Markdown |
| 知识链路 | `notes/` 不进摄取根、不进 `knowledge_*` 检索 |
| 清理/备份 | 只做文件复制/删除，不解析内容 |

**必须诚实标注的既有越界面**：`claude_code`
（[builtin.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/builtin.py#L683-L735)）
会起外部 `claude -p` 子进程，MCP 工具同理。它们不是文件工具，但**外部进程用服务进程的
OS 权限可以写 `data/notes/`**。本设计只能保证"notes 工具这条链路不执行、不越界"；
要堵住子进程，需要给 `claude_code` 加工作目录/写权限收口（既有能力改造，见 §12 风险 R1）。

### 4.6 Markdown 安全渲染（两端同款规则）

- **先整体 HTML 转义**（`& < > " '`），再按行做 Markdown 结构解析；所有文本节点只来自
  转义后的字符串，标签只由渲染器自己拼。
- 允许的语法子集：标题 `#`~`######`、段落、`**粗体**`、`*斜体*`、`` `行内代码` ``、
  ``` ``` 围栏代码块 ```、无序/有序列表（缩进两级）、`>` 引用、`---` 分隔线、
  `[文字](http/https 链接)`。
- 明确**不渲染**：原始 HTML（含 `<script>`、`<iframe>`、`<img onerror>`）→ 作为纯文本显示；
  `![图片](...)` → 显示为 `图片：alt（url）` 文本，不自动加载远程图片（隐私 + 不触发任何请求）；
  `javascript:`/`data:`/`file:` 链接 → 只显示文字，不给 `href`；
  表格 → 按普通段落显示（P0 不支持，P1 再评估）。
- 链接一律 `target="_blank" rel="noopener noreferrer"`；安卓点击走 `window.open(url, "_blank")`
  交给系统浏览器，失败就不响应。
- 渲染器是纯函数，两端各一份（仓库现状就是桌面/安卓各一份，不新增跨端构建依赖），
  用**同一组测试向量**保证一致（§10.3）。

### 4.7 审计与日志

- 每次工具调用本来就落 `tool_call` + `tool_result` 事件（[registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py#L600-L655)），
  这就是"谁在什么时候写了什么"的主审计面；不新增事件类型（契约只追加，能不加就不加）。
- `notes_write/move/delete/restore` 各记一条 `info` 日志（`path`、字节数、耗时），
  `notes_*` 拒绝记 `warning`（含 call_id；不含绝对路径）。
- 客户端只读访问不写日志（与 `/diary` 一致），仅请求级 `request_id` 日志。

---

## 5. 客户端接口（只读）

### 5.1 端点表（P0 只有两条）

| 方法 | 路径 | 用途 | 认证 |
| --- | --- | --- | --- |
| `GET` | `/notes/tree` | 整棵文档树 + 统计 | Bearer（中间件自动） |
| `GET` | `/notes/file?path=` | 单文件元信息 + 正文 | Bearer |

- 路由注册：新增 `routers/notes.py`，在 `_register_routes()` **末尾（`monitor` 之后）**
  追加 `notes.register(app, self)`——快照测试只追加行，不重排既有路由。
- 依赖注入：`WebAdapter.__init__` 追加关键字 `notes_service=None`（**只追加参数**），
  缺席 = 两个端点不注册（老装配零影响）。`main` 显式注入 `NotesStore`。
- handler 只做协议转换：`await asyncio.to_thread(store.tree)` / `store.read`，
  异常按 §5.5 映射。

### 5.2 `GET /notes/tree`

无参数。响应（`200`）：

```json
{
  "root": "notes",
  "generated_at": "2026-12-21T10:00:00+08:00",
  "counts": {"files": 3, "dirs": 2, "bytes": 4521},
  "truncated": false,
  "children": [
    {"type": "dir", "name": "周报", "path": "周报", "children": [
      {"type": "file", "name": "2026-12.md", "path": "周报/2026-12.md",
       "size": 2103, "mtime": "2026-12-21T09:12:00+08:00"}
    ]},
    {"type": "file", "name": "总览.md", "path": "总览.md",
     "size": 2418, "mtime": "2026-12-20T22:03:00+08:00"}
  ]
}
```

- 排序：同层**目录在前、文件在后**，各自按 `name` 的 Unicode 码位升序（稳定、与语言无关）。
- `path` 为相对 POSIX 路径，**无前导 `/`**；`name` 是最后一段。
- `mtime` 为北京时间 ISO 8601（`+08:00`，与 `/history` 同口径）；客户端只格式化，不做时区换算。
- `counts` 是**全量真实口径**（与截断无关）；`truncated` 仅在条目数 > 1000 时为 `true`
  （正常配额下永远 `false`，是防御位）。
- 空文档区（目录不存在或没有合规条目）→ `200` + `children: []` + `counts` 全 0，
  不是 404：**空态是正常状态**，客户端渲染"还空着"。
- 不合规的遗留条目（§2.6）不出现、不计数。

### 5.3 `GET /notes/file?path=`

响应（`200`）：

```json
{
  "path": "周报/2026-12.md",
  "name": "2026-12.md",
  "size": 2103,
  "mtime": "2026-12-21T09:12:00+08:00",
  "sha256": "9f2c…",
  "encoding": "utf-8",
  "content": "# 第 51 周复盘\n\n…",
  "truncated": false
}
```

- `size` 是字节数；`content` 是 UTF-8 解码后的完整正文（单文件 ≤ 256 KiB，不截断，
  `truncated` 恒 `false`，仅作未来兼容位）。
- 非 `.md` → `415`；非法/越界路径 → `400`；不存在 → `404`。
- 文件被删/改名与读取之间的竞态 → 按 `404` 处理（客户端刷新树）。

### 5.4 路径参数怎么编码

- 用 **query 参数** `path=`，不用 `{path:path}` 路径段：斜杠、`%`、中文、空格在 query 里
  只需一次 `encodeURIComponent`，不会被网关/反代二次解码。
- 客户端：`/notes/file?path=${encodeURIComponent(relPath)}`；桌面 `apiRequest` 与安卓
  `apiRequest` 都接受完整相对路径字符串，不需要额外封装。
- 服务端：FastAPI 解码一次得到 UTF-8 字符串，再走 §4.1；**不做二次 `unquote`**。
- 拒绝：`path` 缺席/空串、长度 > 300、含 NUL、解码后出现 `..` 段或绝对路径形态。
- 不做 base64 或 ID 化：路径本身就是稳定身份（重命名即新路径），避免多一套 ID 映射。

### 5.5 错误码（追加进 `ERROR_SPECS`，不复用语义）

| 码 | HTTP | 中文 | 触发 |
| --- | --- | --- | --- |
| `notes_unavailable` | 503 | 笔记区暂时不可用 | 目录不可读/IO 失败/服务未注入 |
| `notes_not_found` | 404 | 笔记不存在 | 合法路径但文件不在（含读中删除） |
| `notes_invalid_path` | 400 | 笔记路径不合法 | 越界/`..`/绝对/隐藏/超长/超深 |
| `notes_unsupported_type` | 415 | 只支持 Markdown 文件 | 非 `.md` |
| `notes_too_large` | 413 | 笔记超过大小上限 | 单文件超限（读写两侧防御） |

只追加、不删除；错误体仍由 `error_response` 统一装配（含 `request_id`）。

### 5.6 要不要 ETag / 缓存

**P0 不做条件请求。** 理由（可执行、不拍脑袋）：

1. 数据量小：总量 ≤ 20 MiB、单文件 ≤ 256 KiB、文件数 ≤ 500；树响应典型 < 50 KB。
2. 两端 `apiRequest` 目前**没有自定义请求头参数**，且非 2xx 一律抛错
   （[client.ts](file:///workspace/MyAIAssistant-hhkqrthy/frontend/src/api/client.ts#L167-L177)、
   mobile 同款）；支持 `304` 需要改通用封装（加 headers + 304 分支），影响面远大于收益。
3. 笔记变更频率低（AI 主动写），进入页面/下拉刷新重拉一次即可。

客户端侧缓存只做**内存态**：切页签靠 `KeepAlive` 保留已加载树与当前正文（安卓已有
`KeepAlive` 页签机制），退出页面即丢弃；不做持久缓存（避免"看到旧笔记"）。

P1 可选（不进本期）：`ETag`（文件用 `sha256` 强校验、树用弱校验）+ `If-None-Match`，
实现放在 `api/notes.ts` 内部专用 fetch，不动通用 `apiRequest`。

### 5.7 明确没有客户端写接口

- `/notes` 前缀下只注册两个 `GET`；`POST/PUT/PATCH/DELETE` 一律 `405 method_not_allowed`
  （统一信封），不是"隐藏接口"。
- 不提供上传、重命名、删除、恢复、清空回收站任何客户端入口。
- 回收站清理只有两个途径：服务自动过期（30 天）与运维手工；AI 只能用 `notes_restore` 恢复。

### 5.8 契约同步（实现时必须一起改）

1. `tests/unit/test_web_route_snapshot.py` 的 `ROUTE_SNAPSHOT` 追加两行（顺序 = 注册顺序）。
2. `docs/design/api-inventory.md` 追加 `routers/notes.py` 小节。
3. `src/adapters/web/openapi_contract.py` 的 `TAG_DEFINITIONS` 与 `_TAG_PREFIXES`
   **追加** `("笔记", "AI 自有文档区（只读）")` 与 `("/notes", "笔记")`；不改既有标签。
4. 跑 `python scripts/generate_openapi.py` 重新生成 `docs/api/openapi.json`、
   `docs/api/server-api.md`（CI 用 `--check` 校验）。
5. `docs/changelogs/server.md`、`pc.md`、`android.md` 各写一条（含"是否不兼容：否"）。

---

## 6. 客户端界面

### 6.1 动态标题规范（硬要求）

| 位置 | 文案 |
| --- | --- |
| 桌面侧栏项 | `<助手名> 的笔记` |
| 桌面页面标题 | `<助手名> 的笔记` |
| 安卓「我的」入口行 | `<助手名> 的笔记` |
| 安卓页面标题 | `<助手名> 的笔记` |
| 空态标题 | 「`<助手名> 的笔记`」还空着 |
| 错误标题 | 「`<助手名> 的笔记`」暂时打不开 |
| 取不到名字 | `助手笔记`（整串替换，不出现"undefined 的笔记"或空标题） |
| AI 工具/系统提示 | 「你的笔记」（不含品牌名） |

规则：

- 唯一数据源是客户端品牌 store 的 `brand.ai_name`（链路见 §1.6）；**不新增接口、不在代码里
  写死任何名字**（`zero` 只作为品牌缺省值存在，UI 不出现字面量）。
- 实现为纯函数 `notesTitle(aiName?: string | null): string`：
  `const name = (aiName ?? '').trim(); return name ? `${name} 的笔记` : '助手笔记'`。
  两端各一份（桌面 `frontend/src/lib/notesTitle.ts`、安卓 `mobile/src/core/notesTitle.ts`），
  用同一组测试向量（空串/空白/`zero`/中文名/超长名）。
- 品牌未加载完时先显示兜底「助手笔记」，加载完自动变（Vue 响应式，不需要手动刷新）。
- **窗口标题（`document.title`）仍由 `brand.app_title` 决定**，本期不动——那是品牌面，
  被笔记页抢走会破坏"应用叫 xxx"的一致性。
- 侧栏项宽度不够时省略号截断，`title`/`aria-label` 用完整名字。

### 6.2 桌面：入口、路由与线框

入口放**侧边栏「日常」分组**（不放设置）：笔记是日常内容，和日记/图库同级；
设置是"配置"，不是"看内容"。

需要改的既有文件：

| 文件 | 改动 |
| --- | --- |
| `frontend/src/components/AppSidebar.vue` | `AppSection` 联合类型加 `'notes'`；`navItems` 加 `{ id:'notes', icon:'🗒', section:'日常' }`；label/aria-label 用 `notesTitle(brand.ai_name)` |
| `frontend/src/App.vue` | `SECTION_BY_ROUTE` / `SECTION_TO_PATH` 各加 `notes: 'notes'` / `'/notes'` |
| `frontend/src/router/index.ts` | 加 `{ path:'/notes', name:'notes', component: NotesView }`（静态 import，同既有六路） |
| `frontend/src/views/NotesView.vue` | 新页面（下） |
| `frontend/src/api/notes.ts` | `fetchNotesTree()` / `fetchNote(path)` + 类型 |
| `frontend/src/lib/notesTitle.ts`、`lib/notesMarkdown.ts` | 纯函数（§6.5） |

线框（1280 宽，侧栏既有 220px）：

```
┌──────────────┬──────────────────────────────────────────────────────────────┐
│ 日常          │  zero 的笔记                          [只读 · 由 AI 维护] [刷新] │
│ 💬 对话       │ ──────────────────────────────────────────────────────────── │
│ 🧠 记忆       │ ┌ 目录 ──────────────┬ 内容 ────────────────────────────────┐ │
│ 📔 日记       │ │ ▾ 周报              │ # 第 51 周复盘                        │ │
│ 🖼 图库       │ │    2026-12.md   ●   │                                      │ │
│ 💰 账本       │ │    2026-11.md       │ 本周把知识入口合并到 /knowledge/files，│ │
│ 🗒 zero 的笔记 │ │ ▸ 灵感              │ 资料列表按库过滤……                    │ │
│ 🌙 灵魂       │ │ 总览.md             │                                      │ │
│               │ │                     │ ──────────────────────────────────── │ │
│               │ │                     │ 更新于 12-21 09:12 · 2.1 KB · 120 行  │ │
│               │ └─────────────────────┴──────────────────────────────────────┘ │
└──────────────┴──────────────────────────────────────────────────────────────┘
```

- 左栏：树（目录可折叠，记住展开状态；当前文件高亮）；宽度可拖（240–360px），
  收起后只剩树（窄窗 < 900px 时默认收起树，点文件后进"列表 ↔ 预览"两态）。
- 右栏：Markdown 预览（只读），顶部固定文件路径面包屑；底部一行元信息
  （mtime/size/行数）；右上角"复制正文"按钮（复制不算修改，允许）。
- 只读标识：标题右侧一个静态徽标 `只读 · 由 AI 维护`，hover 提示"你在对话里让他改"。
- 无编辑控件：不放 textarea、不放"保存"、不放右键菜单、不放拖拽排序。

状态：

| 状态 | 呈现 |
| --- | --- |
| 加载中 | 左栏 3 行骨架 + 右栏 5 行文本骨架；不显示"空" |
| 空 | 居中：`「zero 的笔记」还空着` + 一句"在对话里让他写第一篇，例如：把今天的想法整理成笔记。" + 按钮"去对话"（仅导航到 `/`） |
| 错误 | `「zero 的笔记」暂时打不开` + `detail`（后端中文）+ "重试"按钮；保留上一次成功内容（如果有）并在顶部提示条说明 |
| 文件 404 | 右栏：`这篇笔记已经不存在了` + "刷新目录"；左栏自动重拉树 |
| 未连接/未配置 | 复用既有连接状态（侧栏状态点 + 全局 ErrorBanner），页面给"尚未连接后端"空态 |
| 超大文件 | 不会发生（服务端 256 KiB 上限）；万一旧服务端返回超大内容，前端只渲染前 2000 行并提示"内容过长，仅显示前 2000 行" |

### 6.3 桌面数据流

```
NotesView.onMounted → fetchNotesTree() → tree ref → 左栏
点击文件 → fetchNote(path) → note ref → 右栏（notesMarkdown.render）
切换连接档案 → connectionEpoch 变化 → 清空 tree/note → 重新拉
窗口 focus（可选）→ 重新拉 tree（不自动重拉正文，避免打断阅读）
```

- 复用既有 `apiRequest`（自动 Bearer、连接代次、401 → 全局鉴权提示）。
- 请求竞态：用局部 `generation` 计数丢弃过期响应（与 `stores/brand.ts` 同款写法）。
- 不引入新的全局 store：页面级 `ref` 足够（离开页面即丢，符合"只读展示"）。

### 6.4 安卓：入口与线框

**底部四页签不变**（对话/记账/形象/我的）。入口 = 「我的 → 内容」分组第一行。

| 文件 | 改动 |
| --- | --- |
| `mobile/src/views/MineView.vue` | "内容"卡片加一行 `notes`：标题 `notesTitle(brand.ai_name)`，副标题"AI 自己维护的 Markdown 文档，只读"；`emit('open-notes')` |
| `mobile/src/App.vue` | 新增 `notesOpen` 覆盖层；`tabbarVisible` 排除；左右滑在覆盖层打开时不生效；返回键先关覆盖层（与 `knowledgeOpen` 同款） |
| `mobile/src/views/NotesView.vue` | 覆盖层：列表 ↔ 预览两态（下） |
| `mobile/src/api/notes.ts` | 同上 |
| `mobile/src/core/notesTitle.ts`、`core/notesMarkdown.ts` | 纯函数（§6.5） |

线框（390 宽）：

```
列表态                                 预览态
┌────────────────────────────┐        ┌────────────────────────────┐
│ ←   zero 的笔记      [刷新] │        │ ←   2026-12.md             │
│ 只读 · 由 AI 维护           │        │ 周报 / 2026-12.md          │
├────────────────────────────┤        ├────────────────────────────┤
│ 周报                        │        │ # 第 51 周复盘              │
│   2026-12.md        2.1 KB │        │                            │
│   2026-11.md        1.8 KB │        │ 本周把知识入口合并到……      │
│ 灵感                        │        │                            │
│   产品想法.md       0.6 KB │        │                            │
│ 总览.md             2.4 KB │        │                            │
├────────────────────────────┤        ├────────────────────────────┤
│ 共 4 篇 · 5.9 KB            │        │ 更新于 12-21 09:12 · 120 行 │
└────────────────────────────┘        └────────────────────────────┘
```

- 列表：按目录分组（组标题 = 目录路径，缩进二级），文件行右对齐大小；点行进预览。
- 预览：顶部返回（回列表，不直接退出覆盖层）+ 面包屑；正文可选中复制；底部元信息。
- 空态：`「zero 的笔记」还空着` + "在对话里让他写点东西，这里就能看到。"
- 错误态：`「zero 的笔记」暂时打不开` + detail + 重试；网络错误按 `ApiError.kind`
  分叉（auth → 去设置；network → 提示检查服务器地址）。
- 只读：无输入框、无长按菜单（`user-select: text` 允许复制）、无 FAB。
- 冷启动首页设置不涉及本页（不是页签，不做 `launchTab` 选项）。
- 覆盖层打开时隐藏底部页签（既有 `tabbarVisible` 逻辑），返回键关闭覆盖层。

### 6.5 Markdown 渲染：复用与禁 HTML

| 项 | 决定 |
| --- | --- |
| 复用 `renderMarkdown`（两端现有极小渲染器） | ❌ 只支持粗体/行内代码/换行，标题与列表会糊成一坨 |
| 复用 milkdown（桌面已有依赖） | ❌ 编辑态组件、体积大、安卓无对应依赖，两端表现会分叉 |
| 新写安全子集渲染器 | ✅ `notesMarkdown(text): string`，两端各一份、同一组测试向量 |
| 禁 HTML/脚本 | 渲染前**整体转义**；任何 `<...>` 只作为文字输出；从不拼接原始 HTML |
| 禁自动资源 | 图片语法不生成 `<img>`；不外链、不预取 |
| 链接白名单 | 仅 `http://` / `https://`；渲染 `<a rel="noopener noreferrer" target="_blank">` |
| `v-html` 的使用 | 仅渲染器输出可以进 `v-html`，输入永远是原始 Markdown 字符串（已全量转义） |

DOM 安全要点（实现时必须照做）：

1. 先 `escapeHtml` 全文，再做结构解析（不要先解析后转义，顺序反了就是 XSS）。
2. 围栏代码块内容不再做 Markdown 解析，只 `\n` → `<br>`（已在转义后的字符串上操作）。
3. 列表/标题/引用的标签闭合由渲染器保证，输入里的 `</div>` 早已被转义成文本。
4. 链接 href 先 `decode` 再 `startsWith("http://")||startsWith("https://")` 判定，
   不通过就只输出纯文本；不做 `javascript:` 过滤式黑名单（白名单更稳）。
5. 两端各写一组 XSS 向量测试（§10.3），断言输出中不含 `<script`、`onerror=`、`javascript:`。

---

## 7. 危险操作与补救

### 7.1 推荐策略（一句话：不做用户确认，靠回收站与快照兜底）

| 操作 | 是否要用户确认 | 兜底 | 理由 |
| --- | --- | --- | --- |
| 写新文件 / 追加 | 否 | — | 无损 |
| 覆盖已有文件 | 否 | 旧内容 ≥ 8 KiB 时快照进回收站（P1） | 用户在对话里能立刻看到结果；确认会打断自管理节奏 |
| 移动/重命名 | 否 | 可再移动回来 | 无损且可逆 |
| 删除单个文件 | 否 | 回收站 30 天 | 可恢复 |
| 删除目录（`recursive`） | 否，但限制 ≤ 50 项 | 整个子树进回收站，结构完整保留 | 一次删整棵树风险大，用"条目数上限 + 可整树恢复"控制，而不是弹确认 |
| 清空回收站 | AI 没有这个工具 | — | 不可逆动作不给 AI |

为什么不用确认流：

- `dangerous_op` 场景的执行器在 kernel 里**固定绑定 intention 提案**
  （[kernel.py](file:///workspace/MyAIAssistant-hhkqrthy/src/kernel/kernel.py#L299-L311)、
  `_execute_intention_proposal`），notes 的删除提案进去会被当成意图执行——要么改 kernel
  按提案类型分派，要么新增场景（动 WS 契约）。两者都比"回收站"重。
- 产品前提是"用户只读、AI 自管理"；每次删除都弹确认，等于把管理权又交回用户。

### 7.2 回收站布局与生命周期

```
notes_trash/
└── 20261221T093012Z-1a2b3c4d/          # UTC 时间 + 随机 8 hex（唯一）
    ├── meta.json                        # {"schema_version":1,"kind":"delete|prewrite",
    │                                    #  "original_path":"周报/2026-11.md",
    │                                    #  "deleted_at":"…","files":1,"bytes":1802}
    └── payload/…                        # 原样文件或整棵子树（保留相对结构）
```

- 保留期 **30 天**；到期清理是**机会式**的：每次写操作前检查
  `state/notes.json` 的 `last_purge_at`，超过 1 小时才真正扫一遍删除过期条目
  （复用 `governance.read_state/write_state` 的原子 JSON，不新增时钟任务）。
- 回收站配额：≤ 1000 条、≤ 50 MiB；超出时先删最旧条目（并按条数截断删除操作本身：
  一次删除只产生一条记录，不会无界增长）。
- `notes_restore(path)`：找该 `original_path` 最新一条 `delete`/`prewrite` 记录；
  目标已存在 → 拒绝（`目标已存在，先移动或删除它`），不自动覆盖。
- 运维可手工从 `notes_trash/` 拷回，目录结构自解释。

### 7.3 覆盖快照（P1）

- 触发条件：`notes_write(mode="replace")` 且目标已存在、旧文件 ≥ 8 KiB、新内容与旧内容不同。
- 做法：把旧文件复制成一条 `kind:"prewrite"` 的回收站记录（`original_path` 相同）。
- 同一路径最多保留最近 3 份 `prewrite`（更旧的直接删），避免反复重写撑爆配额。
- 小于 8 KiB 的不快照——重写成本低，AI 自己就能重写，保留价值不大。

### 7.4 误删之后的补救路径（给用户看的三条）

1. 在对话里说"把刚才那篇恢复回来" → AI 用 `notes_restore` 恢复最新一份。
2. 30 天后自动过期 → 没有了；运维可从联合备份的 `data_dirs/notes/` 里找（备份周期内）。
3. 用户自己不能恢复（客户端只读）——这是刻意的：恢复也是"写"，写只归 AI 或运维。

---

## 8. 限制与默认值

### 8.1 默认值（P0 写死在 `src/notes/config.py`）

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `MAX_FILE_BYTES` | `262144`（256 KiB） | 单文件上限（读与写两侧都校验） |
| `MAX_WRITE_BYTES` | `32768`（32 KiB） | 单次 `notes_write` 的 `content` 上限（UTF-8 字节） |
| `MAX_TOTAL_BYTES` | `20971520`（20 MiB） | 文档区总容量（只统计合规条目） |
| `MAX_FILES` | `500` | `.md` 文件数上限 |
| `MAX_DIRS` | `200` | 目录数上限 |
| `MAX_DEPTH` | `6` | 相对 `notes/` 的最大层级（目录与文件都算） |
| `MAX_SEGMENT_CHARS` | `60` | 单段名字长度（Unicode 码位） |
| `MAX_PATH_CHARS` | `300` | 相对路径总长度 |
| `LIST_MAX_ENTRIES` | `200` | `notes_list` 单次最多列 200 项 |
| `READ_MAX_LINES` / `READ_MAX_CHARS` | `200` / `6000` | `notes_read` 默认与硬上限（保证 < 8000） |
| `TREE_MAX_ENTRIES` | `1000` | `GET /notes/tree` 防御性上限（正常达不到） |
| `DELETE_MAX_ENTRIES` | `50` | 删除目录时子树条目上限（超过拒绝，要求分批） |
| `TRASH_RETENTION_DAYS` | `30` | 回收站保留天数 |
| `TRASH_MAX_ENTRIES` / `TRASH_MAX_BYTES` | `1000` / `52428800`（50 MiB） | 回收站上限 |
| `PREWRITE_MAX_VERSIONS` | `3` | 同路径覆盖快照保留份数 |
| `PREWRITE_MIN_BYTES` | `8192` | 低于此不加快照 |
| `WRITE_LOCK_BUDGET_S` | `2.0` | 跨进程写锁重试预算（超时即失败，不阻塞） |
| `TMP_MAX_AGE_S` | `3600` | `notes_tmp/` 残留清理阈值 |

超限的行为一律是**拒绝 + 说明当前用量**（例如"笔记总量已满（20.0 MB / 20.0 MB），
请先删除一些笔记"），不做静默截断、不静默覆盖。

### 8.2 可配置在哪

| 阶段 | 做法 | 说明 |
| --- | --- | --- |
| P0（本期） | 只读常量，集中在 `src/notes/config.py` | 限额是**安全属性**不是部署口味；先固定，避免过早产生配置契约 |
| P1（需要时） | 新增 `configs/notes.yaml`（tracked 默认）+ `configs/notes.local.yaml`（本机覆盖） | 步骤：`src/common/config_version.py` 的 `MANAGED_FAMILIES` 追加 `notes` 家族 → 新增装载器（`config_io` + 版本校验）→ `config_lifecycle check` 增加校验（只允许在硬顶内调低）→ 文档写进 `docs/configuration.md` |
| 永不 | 环境变量逐项覆盖 | 与仓库"路径用环境变量、业务配置用 yaml"的分层纪律一致 |
| 不可调 | `MAX_DEPTH`、命名规则、`.md` 限制、路径校验 | 属于安全边界，开放配置等于开放攻击面 |

数据根位置本身已可配（`ASSISTANT_DATA_DIR` / `ASSISTANT_RUNTIME_DIR`），笔记跟着走，
不需要额外开关。

---

## 9. 实施拆分

### 9.1 可复用的现有能力（不要重写）

| 能力 | 位置 | 怎么复用 |
| --- | --- | --- |
| 数据根解析 | [paths.py](file:///workspace/MyAIAssistant-hhkqrthy/src/common/paths.py) | `paths.data_root()` 作为 notes 根的上层 |
| 原子 JSON 状态 + 域锁写法 | [governance.py](file:///workspace/MyAIAssistant-hhkqrthy/src/storage/governance.py#L40-L135) | 照抄"临时文件 + fsync + rename + dir fsync""`O_NOFOLLOW` + 目录 fd"的做法（notes 自己实现，不改 governance） |
| 工具注册/截断/失败分型/白名单 | [registry.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/registry.py) | `@tool`、`ToolRejected`/`ToolFailed`、`truncate_result`、`whitelist`/`blocked` 直接用 |
| 工具家族常量集中 | [families.py](file:///workspace/MyAIAssistant-hhkqrthy/src/tools/families.py) | 追加 `NOTES_*`，主对话与自主环共用一个来源 |
| 认证/错误信封/request_id | [middleware.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/routers/middleware.py)、[errors.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/errors.py) | 新路由零鉴权代码，错误码追加即可 |
| 只读 GET handler 形态 | [diary.py](file:///workspace/MyAIAssistant-hhkqrthy/src/adapters/web/routers/diary.py) | `asyncio.to_thread` + 异常映射，照结构写 |
| 路由快照与 OpenAPI 生成 | `tests/unit/test_web_route_snapshot.py`、`scripts/generate_openapi.py` | 追加行 + 重新生成 |
| 客户端名称链路 | 两端 `stores/brand.ts` | 直接读 `brand.ai_name`，不新增接口 |
| 客户端页面骨架 | `frontend/src/views/DiaryView.vue`/`MemoryView.vue`、`mobile/src/views/KnowledgeView.vue` | `page-header`/空态/错误/覆盖层/返回键模式照抄 |
| 品牌名与侧栏 | `AppSidebar.vue`、`MineView.vue` | 加一项，label 用 `notesTitle()` |

### 9.2 需要新写的部分（P0）

| 端 | 文件 | 要点 |
| --- | --- | --- |
| 服务端 | `src/notes/{__init__,config,errors,paths,store}.py` | §4 的路径算法、原子写、配额、回收站、机会式清理 |
| 服务端 | `src/tools/notes_tools.py` | 7 个工具 + `bind(store)` |
| 服务端 | `src/adapters/web/routers/notes.py` | 两个 GET + 错误映射 |
| 服务端 | `src/main.py` | 构造 store、bind、注入 WebAdapter、白名单/blocked、自主环只读 |
| 服务端 | `src/tools/families.py`、`src/kernel/context.py`、`src/kernel/task_runner.py` | 常量与一句提示 |
| 服务端 | `scripts/backup.py`、`src/storage/joint_backup.py` | 各加 `notes` 一项 |
| 契约 | `src/adapters/web/errors.py`、`openapi_contract.py`、`tests/unit/test_web_route_snapshot.py`、`docs/api/*` | 追加码/标签/快照/生成物 |
| 桌面 | `views/NotesView.vue`、`api/notes.ts`、`lib/notesTitle.ts`、`lib/notesMarkdown.ts`、`AppSidebar.vue`、`App.vue`、`router/index.ts` | §6 |
| 安卓 | `views/NotesView.vue`、`api/notes.ts`、`core/notesTitle.ts`、`core/notesMarkdown.ts`、`MineView.vue`、`App.vue` | §6 |
| 测试 | `tests/unit/test_notes_*.py`、两端 `*.test.ts` | §10 |

### 9.3 P1 / P2（本期不做）

- P1：`prewrite` 覆盖快照（§7.3）+ 回收站列表（工具或运维脚本）。
- P1：`notes` 配置家族（§8.2）。
- P2：`notes_search`（纯文件扫描 + 行匹配，不建索引）；表格渲染；ETag 条件请求；
  `claude_code` 工作目录收口（§12 R1）。

---

## 10. 测试与验收

### 10.1 后端单元测试（`tests/unit/`，`tmp_path`，不读真实 `data/`、不联网）

| 用例 | 断言 |
| --- | --- |
| 路径穿越 | `../x`、`a/../../b`、`/etc/passwd`、`C:\x`、`\\\\h\\s`、`~/.ssh/x`、`notes/../../x`、`a//b`、`./a` 全部 `ToolRejected`，文案固定且不含绝对路径 |
| 符号链接 | 目录内建 `link -> ../x`（文件与目录各一）：`notes_read`/`notes_list`/`notes_write`(经 link) 全部拒绝；`notes_delete` 不跟随 |
| 组件名 | `.hidden.md`、`CON.md`、`a.`、` a.md`、`x.md.exe`、`x.MD`（允许并规范化为 `.md`）、超 60 字、超 6 层、超 300 字符 |
| 扩展名 | `x.txt`/`x.md.txt` 拒绝（`notes_write` 与 `GET /notes/file` 两侧） |
| 配额 | 单文件 256 KiB+1、单次写 32 KiB+1、总量 20 MiB+1、文件数 500+1、目录数 200+1 全部拒绝且文案含当前用量 |
| 原子写 | 写一半抛异常（注入 `os.rename` 失败）→ 目标内容不变、`notes_tmp/` 无残留临时文件（或残留可被 1 小时后清理） |
| 并发 | 两个 `notes_write` 并发（线程）→ 串行成功；持锁进程模拟占用 → 第二个在 2 秒内失败并给"稍后重试" |
| 移动/删除 | 移动到已存在目标 → 拒绝；删目录不带 `recursive` → 拒绝；> 50 项 → 拒绝；删除后 `notes_restore` 还原结构一致 |
| 清理 | `last_purge_at` 超过 1 小时 → 过期条目被删；未超过 → 不动；回收站超 50 MiB 删最旧 |
| 编码 | 非 UTF-8 文件 → 读取失败文案；`\r\n` 写入后磁盘为 `\n`；NFC 归一（`é` 组合字符） |
| 配额扫描 | 手工塞一个 `foo.txt` → 不列出、不计入配额、不影响写 |
| 空态 | `notes/` 不存在 → `tree()` 返回空、`counts` 全 0、不创建目录 |

### 10.2 契约与 API 测试

| 用例 | 断言 |
| --- | --- |
| 认证 | 不带/错 token 访问 `/notes/tree`、`/notes/file` → 401 统一信封 |
| 只读 | `POST/PUT/PATCH/DELETE /notes/*` → 405 `method_not_allowed` |
| 参数 | `path` 缺席/空/超长/含 NUL → 400 `notes_invalid_path`；`x.txt` → 415；不存在 → 404 |
| 响应形状 | tree/file 字段齐全、`mtime` 带 `+08:00`、`path` 无前导 `/`、排序"目录在前" |
| 中文与空格 | `周报/第 51 周 复盘.md` 经 `encodeURIComponent` 往返成功 |
| 路由快照 | `ROUTE_SNAPSHOT` 追加两行后测试通过（顺序 = 注册顺序） |
| OpenAPI | `python scripts/generate_openapi.py --check` 通过；`/notes` 标签为"笔记" |
| 错误码注册 | `notes_*` 全部在 `ERROR_CODES` 里，无未登记码 warning |

### 10.3 客户端测试（`frontend/tests/`、`mobile` 同款）

| 用例 | 断言 |
| --- | --- |
| 标题 | `notesTitle('zero') === 'zero 的笔记'`；`notesTitle('')/null/undefined/'   '` → `'助手笔记'`；不出现 `undefined` |
| 只读 | NotesView 渲染后没有 `textarea`/`input`/`contenteditable`/保存按钮 |
| 空/错/加载 | 三个状态快照：空态含动态标题、错误态含"暂时打不开"与"重试"、加载态无"空"文案 |
| 渲染器 | `# 标题`→`<h1>`、`- a`→`<li>`、围栏代码高亮为 `<pre><code>`、`**b**`→`<strong>` |
| XSS 向量 | `<script>alert(1)</script>`、`<img src=x onerror=alert(1)>`、`[x](javascript:alert(1))`、`[x](data:text/html,<svg onload=alert(1)>)`、`<iframe>`、`![](http://evil/x.png)` → 输出不含 `<script`/`onerror=`/`javascript:`/`<img`，且文本可见 |
| 链接 | `[a](https://x)` → `href="https://x"` + `rel="noopener noreferrer"`；`http://` 保留；其它协议无 `href` |
| 竞态 | 快速切两次文件，先到的旧响应不覆盖新内容（generation 计数） |
| 安卓导航 | 「我的」行点击打开覆盖层；返回键先关覆盖层；底部页签隐藏；左右滑不误触 |

### 10.4 需要真实 Windows / 安卓验证

| 项 | 为什么必须真机/真桌面 |
| --- | --- |
| 中文 + 空格 + `（）` 文件名在树/标题/面包屑的显示与换行 | WebView/WebView2 字体与断行差异；侧栏宽度截断表现 |
| 长路径（接近 300 字符）在 Windows 客户端的展示 | 客户端只展示不落盘，但要确认不溢出/不换行成两行 |
| 大文件（200+ KiB、2000+ 行）预览滚动性能 | jsdom 测不出真实渲染帧率 |
| XSS 向量在真实 WebView 里确实不执行 | jsdom 不执行脚本，真机才能证明"没弹窗" |
| 安卓返回键 / 手势 / 冷启动 / 后台回切 | 覆盖层状态与页签 KeepAlive 的真实交互 |
| 桌面窄窗（< 900px）树折叠、拖拽宽度 | 响应式断点与鼠标交互 |
| 断网/后端不可达时的错误文案 | 真实 `ApiError.kind` 分支与超时 |

### 10.5 命令清单

```bash
# 后端
python -m compileall -q src
python -m pytest tests/unit -q            # 含新增 test_notes_*
python scripts/generate_openapi.py --check
# 桌面
cd frontend && npm run typecheck && npm test && npm run build
# 安卓
cd mobile && npm run typecheck && npm test && npm run build && npx cap sync android
# 配置（若 P1 加了 notes 家族）
python -m src.common.config_lifecycle check
```

---

## 11. 待产品确认（只列真正影响产品的）

1. **回收站 30 天 + 客户端不提供恢复入口**：用户只能"让 AI 恢复"或运维手工恢复。
   如果希望用户自己能点"恢复"，那客户端就不再是纯只读，需要新增一个 `POST` 恢复接口
   （与"用户不能修改"的产品前提冲突，需要产品拍板）。
2. **容量与文件上限**：单文件 256 KiB、总量 20 MiB、500 个文件、6 层。若预期是"长篇
   连载/大量资料整理"，这三个数都要上调（上调只改常量，但要同步回收站与树响应上限）。
3. **笔记是否要能被检索**：本期不索引、不进 `knowledge_search`、客户端没有笔记内搜索。
   若要"问他我上周写的笔记"，就得加检索（P2 的 `notes_search` 或并入知识域），
   会引入第二套检索面，需要单独设计。
4. **派发任务执行体是否只读**：本期只读。若希望"后台整理完自动写成笔记"，需要放开
   写权限并补一条"任务写入是否需要事后告知用户"的产品规则。
5. **覆盖/删除是否需要对话内确认**：本期推荐**不需要**（靠回收站 + 覆盖快照）。
   若产品要求"删目录必须用户点头"，则要改 kernel 的确认执行器分派（`dangerous_op`
   当前固定执行 intention 提案），成本明显更高。

---

## 12. 已知限制与风险

| 编号 | 限制/风险 | 影响 | 缓解 |
| --- | --- | --- | --- |
| R1 | `claude_code` / MCP 的外部进程可用服务进程权限写 `data/notes/` | notes 工具的边界不等于进程边界 | 本期在文档显式声明；建议后续给 `claude_code` 加工作目录/只读挂载收口（P2） |
| R2 | 服务端依赖 POSIX 的 `openat`/`O_NOFOLLOW`/`fcntl` | Windows 不能直接跑服务端 | 与现状一致（[runtime_lock.py](file:///workspace/MyAIAssistant-hhkqrthy/src/common/runtime_lock.py#L1-L20) 已限定 POSIX）；Windows 只做客户端 |
| R3 | 运维手工放入的非 `.md`/不合规文件不可见、不计配额 | 磁盘可能被这类文件占满而不自知 | 只记 warning；运维用 `du` 自查；不做自动删除（不碰用户文件） |
| R4 | 机会式清理依赖"有写操作" | 长期不写则过期回收站不清理 | 上限（1000 条/50 MiB）兜底；P1 可挂到既有 clock |
| R5 | 极端大量小文件使每次写前的全量扫描变慢 | 500 文件上限下 ~毫秒级，可接受 | 上限本身就是缓解；不引入缓存（避免第二权威） |
| R6 | Markdown 渲染器是新写的解析器 | 解析 bug 可能把格式弄乱（安全上仍是转义输出） | 两端同一测试向量 + 只读降级：解析失败按纯文本渲染 |
| R7 | `mtime` 精度依赖文件系统 | 同一秒内覆盖两次可能 `mtime` 相同 | 客户端不依赖 `mtime` 判新旧（每次进入都重拉；正文以响应内容为准） |

---

## 13. 服务端实现差异记录（落地时更新）

本节记录实现与上文设计的差异；未列出的条目按设计原样落地。

| 编号 | 设计原文 | 实现取舍 | 原因 |
| --- | --- | --- | --- |
| D1 | §3.5 系统提示是一段长句（逐条列 7 个工具） | 只追加**一句**：「你自己有一块笔记区（用户只能看、不能改），可用 notes_list / notes_read / notes_write / notes_mkdir / notes_move / notes_delete / notes_restore 管理，只写 Markdown。」 | 产品明确要求「只加一句，不常驻目录树」；工具 schema 的 description 已各自说明边界，系统提示不重复展开 |
| D2 | §3.4 只列了「主对话 / `dispatch_task` 任务体 / 定时自主环」三个执行体 | 额外把笔记写类工具加入 `task_supervisor.RELAY_TASK_BLOCKED_TOOL_NAMES`（接力任务只留 `notes_list` / `notes_read`） | 对话接力任务与派发任务同属「无人盯着写用户可见区域」的任务体，权限口径必须一致；`tests/agent/test_relay_tasks.py` 已同步 |
| D3 | §7.3 覆盖快照标为 P1 | 按 P0 落地：`notes_write(mode="replace")` 覆盖 ≥ 8 KiB 的旧文件前先写一条 `kind:"prewrite"` 回收站记录（同路径保留最近 3 份） | 产品要求把它提前为 P0 安全措施；阈值与份数沿用 §7.3 的默认值 |
| D4 | §7.2 只描述机会式清理 | 额外提供 `NotesStore.purge_now()`（显式一次全量清理） | 运维/测试需要可重复的清理入口；机会式清理（写操作前检查 `last_purge_at`，间隔 1 小时）仍是生产主路径 |
| D5 | §5.3 非 UTF-8 文件未给错误码 | 映射为 415 `notes_unsupported_type`（detail「笔记不是 UTF-8 文本，无法读取」），工具侧转成 ok=false | 不新增第六个错误码；非 UTF-8 的 `.md` 只可能来自运维手工放入，按「不是 Markdown 文本」处理 |
| D6 | §10.1 挂载点逃逸需要真实挂载 | 实现把设备校验抽成 `paths._device_matches()`，测试注入 False 覆盖该分支 | CI 无 root 权限，无法真挂载；分支语义（st_dev 不等即拒绝）保持原样 |

实现落点与 §3.6 一致：`src/notes/{config,errors,paths,store}.py`、`src/tools/notes_tools.py`、
`src/adapters/web/routers/notes.py`、`src/main.py`、`src/tools/families.py`、
`src/kernel/{context,task_runner,dialogue_tools}.py`、`src/kernel/task_supervisor.py`、
`scripts/backup.py`、`src/storage/joint_backup.py`。

