# 架构与 AI 自主性改造 Backlog

> 本文是只读评审（模块解耦检查 + 自主性评估）的落地清单，**不含实现代码**。
> 契约以 `docs/design/` 与代码/OpenAPI 为准；团队知识只放入口与原则。
> 顺序即执行顺序，但每项都独立成卡：可以做、可以验收、可以回滚，不依赖“按顺序读完整篇”。

## 0. 怎么读这份文档

每项固定 12 个字段：

| 字段 | 含义 |
| --- | --- |
| 编号 | A0–A10，与执行顺序一致 |
| 名称 | 一句话说明本项交付什么 |
| 当前状态 | 已完成 / 进行中 / 未开始（判定依据写在该项里） |
| 优先级 | P0 阻塞后续 / P1 结构风险 / P2 体验与产品化 |
| 开始前依赖 | 必须先满足的事实条件，不是“先做某一项”的同义词 |
| 上游产物 | 开始前要拿到的文档、契约、基线报告 |
| 涉及文件与模块 | 改动会落到的目录 |
| 完成后对后续任务的影响 | 本项做完会改变哪些后续任务的做法 |
| 可以和哪些并行 | 文件与测试集不冲突的项 |
| 必须等哪些完成 | 硬阻塞关系 |
| 验收要点 | 可执行的检查口径 |
| 主要风险 | 最可能翻车的点 |

两条跨项约定：

1. **契约只追加**：`event_registry` 只追加行不改列，`channel_capabilities` 追加行不改键集，`provider_registry` 追加条目。任何“统一接口”的改造都必须保留旧形状一个发布周期，并在 `docs/changelogs/*.md` 写明是否不兼容。
2. **先文档后实现**：涉及接口/数据流的项（2、3、9），先在 `docs/design/` 定稿契约，再改代码。

---

## 1. 总览

| 编号 | 名称 | 状态 | 优先级 | 硬前置 | 可并行 |
| --- | --- | --- | --- | --- | --- |
| 0 | 三端修复分支合并与基线 | 进行中 | P0 | — | 无（其余项都在等它） |
| 1 | 知识域单一负责人 | 已完成 | P0 | 0 | 3、7 |
| 2 | 合并知识入口 | 已完成 | P0 | 1 | 7 |
| 3 | 会话生命周期收口 | 未开始 | P0 | 0 | 1、7 |
| 4 | 拆 web 适配器 | 未开始 | P1 | 2、3 | 7 |
| 5 | 拆 kernel | 已完成 | P1 | 4 | 7 |
| 6 | 时钟拆分与工具家族统一 | 已完成 | P1 | 1、5 | 7、8（部分） |
| 7 | 观测与 `/memory/*` 收口 | 已完成 | P2 | 4 | 1、3、5、6、8 |
| 8 | AI 自主性改进 | 已完成 | P1 | 3、5、6 | 9、7 |
| 9 | 知识库/图库产品化 | 已完成（A9a 服务端 + A9b 电脑端 + A9c 安卓端；A9c 只做图库，遗留项见状态说明） | P2 | 2、8 | 10 |
| 10 | 四页签/形象页/模型管理 | 已完成（A10a 安卓 + A10b 桌面；Gradle/真机未跑） | P2 | 9、7 | 9（部分） |

依赖主干：`0 → {1,3} → 2 → 4 → 5 → 6 → 8 → 9 → 10`，`7` 与 `4` 同步收尾。

---

## 2. 任务卡

### A0 三端修复分支合并与基线

- **编号**：A0
- **名称**：合并三端修复分支，解决后端入口文件冲突，补安卓 Gradle 编译，形成可发布基线
- **当前状态**：进行中（三端修复已各自完成：电脑端 13 项、安卓端 8 项、服务端 5 项；合并与基线验收未完成）
- **优先级**：P0（唯一阻塞全部后续项的入口）
- **开始前依赖**：
  - 三个修复分支的来源 commit 明确（当前工作区快照只看到 `main` 与当前 agent 工作分支，合并前需确认分支名与基点）
  - 三端各自的“修复项清单”可追溯到 changelog 草稿（`docs/changelogs/pc.md`、`android.md`、`server.md`）
- **上游产物**：
  - 三份修复项清单（13 / 8 / 5）与对应文件列表
  - 合并顺序提案（建议：服务端 → 电脑端 → 安卓端，后端先定契约）
  - 冲突文件清单（已知：`src/adapters/web/__init__.py`）
- **涉及文件与模块**：
  - 后端入口：`src/adapters/web/__init__.py`（5698 行单文件，服务端与安卓两侧都改这里，**必须人工逐块对**，不能整文件取一边）
  - 后端装配：`src/main.py`、`src/kernel/assembly.py`
  - 安卓工程：`mobile/android/`（`AndroidManifest.xml`、`app/build.gradle`）、`mobile/capacitor.config.ts`
  - 桌面外壳：`frontend/src-tauri/`
  - CI：`.github/workflows/ci.yml`（已有 `npx cap sync android` 与 `./gradlew :app:compileDebugJavaWithJavac --no-daemon`，L96-L102；基线要求是**合并后这三步仍绿**）
- **完成后对后续任务的影响**：
  - 决定 A1/A2/A3 从哪一份 `web/__init__.py` 出发。**A4 拆 web 的行号与函数边界全部以合并后的文件为准**，本项不完成，A4 的拆分清单会整体作废。
  - 安卓 Gradle 编译通过后，A10 的四页签才有可验证的构建基线；否则 A10 无法区分“我们改坏了”与“基线本来就编译不过”。
  - 服务端 5 项若涉及知识/历史接口，会直接改变 A2/A3 的端点现状，因此合并后要重跑一次接口盘点（`docs/design/api-inventory.md` 由 A4 产出）。
- **可以和哪些并行**：无。
- **必须等哪些完成**：无。
- **验收要点**：
  1. 三端必过检查全绿：后端 `python -m compileall -q src scripts` + `pytest tests -q`；桌面 `npm run typecheck` / `npm test -- --run` / `npm run build`、`cargo fmt --check`、`cargo clippy --locked --all-targets -- -D warnings`、`cargo test --locked`；安卓 `typecheck` / `test` / `build`、`npx cap sync android`、`./gradlew :app:compileDebugJavaWithJavac --no-daemon`。
  2. `web/__init__.py` 的路由集合与合并前两侧的并集一致：导出“方法 + 路径 + 处理函数名”快照，逐条比对，不能有静默丢失。
  3. 三端版本号按规范各自递增，`docs/changelogs/{server,pc,android}.md` 各自记录变更内容/是否不兼容/用户操作。
  4. 合并提交在 `main` 上形成可回滚的单点（不要求发布 tag）。
- **主要风险**：
  - `web/__init__.py` 是 5698 行单文件，git 三方合并会给出看似合法但语义错误的“合并成功”，必须按路由逐条人工复核。
  - 安卓修复与服务端修复可能改了同一段 `post_chat` / `history` 逻辑，取任意一边都会丢功能。
  - 安卓 Gradle 编译依赖 JDK 21 + SDK 36，环境不齐会把“环境问题”误判成“代码问题”。

---

### A1 知识域单一负责人

- **编号**：A1
- **名称**：切断 storage → knowledge、storage → projections 反向依赖；diary 走统一写入 API；建立单一写入管线
- **当前状态**：已完成（A0 合并基线上实施：四表写入统一到 `knowledge/writes.py`，`storage` 反向依赖清零，日记改走统一写入 API；`A1.patch` 与分层单测为证）
- **优先级**：P0
- **开始前依赖**：
  - A0 基线绿（否则无法判断重构是否引入回归）
  - `knowledge_documents / _versions / _chunks / _chunk_vectors` 四张表的三条写入路径已逐一列出（上传、目录摄取、日记）
- **上游产物**：
  - 《知识写入端口》契约草案（`docs/design/knowledge-write-port.md`）：一个 `KnowledgeWritePort`（upsert / delete / indexed_version），三个调用方都只依赖它
  - 反向依赖清单与拆解顺序（先 `pg_event_store`，再 `joint_backup`，最后 `pg_knowledge`）
  - characterization 基线：现有三写入路径产出的文档/chunk/向量行快照（合成数据 + `tmp_path`，不读真实 `data`）
- **涉及文件与模块**：
  - `src/storage/pg_knowledge.py`（写入原语迁出，保留读/查）
  - `src/storage/pg_event_store.py`（`message_view` 依赖改为投影端注入或本地纯函数）
  - `src/storage/joint_backup.py`（golden 查询改为调用只读检索端口，不 import 具体实现）
  - `src/knowledge/base.py`、`pg_collections.py`、`ingest.py`、`index.py`、`chunking.py`、`ports.py`
  - `src/diary/index.py`（改为调用统一写入 API，不再自己 `INSERT`）
  - `src/kernel/assembly.py`、`src/main.py`（端口注入接线）
- **完成后对后续任务的影响**：
  - **A2 能否真正“合并入口”，取决于这里是否只剩一条写入路径**；否则 `/files` 与 `/knowledge/files` 只是两套 UI 适配到两条仍在分叉的写入逻辑，合并会变成假合并。
  - **A9 图库直接复用本项的 `KnowledgeWritePort`**，不需要再写第三套索引器；图库的“图片资产 + 向量”是否同库，也由本项定义。
  - **日记“删了又回来”的根因在本项收口**：日记有自己的索引器和补偿扫描，只有把它纳入统一管线，删除语义才能和 A2 一致。
  - 备份校验从“依赖检索引擎”变为“依赖只读检索端口”，使检索实现可替换（A2/A6 的检索合并才有腾挪空间）。
- **可以和哪些并行**：A3（会话生命周期，主要在 web/前端）、A7（观测与命名，服务端管理面）——文件基本不重叠。
- **必须等哪些完成**：A0。
- **验收要点**：
  1. 静态约束：`src/storage/**` 不再 import `src.knowledge.*`、`src.projections.*`；`src/diary/**` 不再出现 `INSERT INTO knowledge_*`；`src/storage/joint_backup.py` 不再 import 具体检索类。建议落成 `tests/unit/test_import_boundaries.py` 断言。
  2. 三条写入路径产出等价：同一份合成文档经“上传 / 目录摄取 / 日记”三种入口，落库后的文档行、chunk 数、向量维度与元数据键一致（仅允许库标识不同）。
  3. 删除语义唯一：任一入口删除同一 `doc_id`，三种视图（列表、检索、日记）同时消失。
  4. 备份校验通过，且 golden 查询不再随检索实现变化而改动。
- **主要风险**：
  - “反向依赖”里有两处是纯函数（`message_view`、`chunking`），很容易被当成“无所谓”而留下，导致边界形同虚设。
  - 历史数据的 `scope / library_id / mode` 组合不统一，统一管线要写一次性回填，回填失败会表现为“部分老资料搜不到”。
  - 备份校验改动会让“历史 golden 结果”失效，需要重新基线化并说明原因。

---

### A2 合并知识入口

- **编号**：A2
- **名称**：`/files` 与 `/knowledge/files` 统一，保留 `library_id/doc_id`；`file_search` 合并；记忆页资料列表按库过滤、隐藏日记；修“删了又回来”
- **当前状态**：已完成（2026-12-20 收口：`/knowledge/files*` 为唯一入口；旧 `/files*` 只保留 410 `endpoint_gone` 声明，不进 OpenAPI、不读知识面；`promote` 迁到 `/knowledge/files/{doc_id}/promote`；列表查询层默认排除日记/图库、显式 `library_id` 才按库返回；`file_search` 工具名下线，统一 `knowledge_search(scope="files")`；删资料/库写墓碑并硬删，重建/同步/备份恢复对账不得复活。图库条目、逐库 embedding 仍属 A9）
- **优先级**：P0
- **开始前依赖**：
  - A1 完成（单一写入管线）
  - OpenAPI/契约盘点完成：`/files` 系列在两端客户端的实际调用点已列全（桌面 `KnowledgeFilesCard` / 移动端为空）
- **上游产物**：
  - `docs/design/knowledge-api.md`：目标路由表（唯一入口、`library_id/doc_id` 身份、错误码、兼容/下线路径、删除墓碑语义）
  - 旧路由调用点清单（含“无调用方”的确认结论）
  - 记忆页信息架构草案：资料列表按库分组、内置库（default/日记/图库）显隐规则
- **涉及文件与模块**：
  - `src/adapters/web/routers/knowledge.py`（唯一资料入口；旧 `/files*` 410 声明）
  - `src/knowledge/documents.py`、`writes.py`、`catalog/service.py`、`catalog/store.py`（墓碑、硬删除、原件清理）
  - `src/tools/builtin.py`、`families.py`、`storage/extension.py`（`file_search` 下线）
  - `src/storage/joint_backup.py`、`src/knowledge/backup_check.py`（墓碑备份与恢复对账）
  - `frontend/src/views/MemoryView.vue`、`views/settings/KnowledgeFilesCard.vue`、`KnowledgeLibraryAccessCard.vue`、`api/client.ts`（下一轮按客户端清单改）
- **完成后对后续任务的影响**：
  - **A6 的工具家族统一有一半在这一项完成**：合并后只剩一套知识检索工具，A6 只处理“主对话与任务执行体的白名单差异”。
  - **A9 图库可以直接作为内置库接入**，不需要再新增路由族；图库“不混进普通知识资料列表”与日记的显隐规则同一套机制。
  - **A3 的临时资料语义依赖这一项的 `scope` 定义**：会话临时件是“scope=session 的库”，还是“independent collection”，必须在 A2 定下来，否则 A3 无法给出确定的清理契约。
  - 记忆页的删除行为与日记补偿扫描的冲突在本项关闭，后续不再出现“删了又回来”的重复工单。
- **可以和哪些并行**：A7（命名与观测收口，端点前缀调整需与 A2 协商顺序，建议 A2 先定最终路径）。
- **必须等哪些完成**：A0、A1。
- **验收要点**：
  1. 路由唯一性：同一能力只有一条主路径；旧 `/files*` 不提供业务实现，请求 410 且不在 OpenAPI。
  2. 记忆页资料列表**不出现**日记文档；日记只能从日记页操作；图库同理（A9 落地后复用同一规则）。
  3. 删除一致性：从任一列表删除 `doc_id` 后，检索、日记视图、索引状态一致；不存在“被补偿扫描重建”的路径（有单测覆盖）。
  4. 检索工具：`knowledge_search` 覆盖原 `file_search` 场景（同一份资料不再被两个工具重复命中），引用格式统一。
  5. 两端 UI 对同一 `doc_id` 的展示字段一致（名称、库、索引状态、分块数）。
- **主要风险**：
  - 旧版客户端仍在调 `/files`：兼容窗口必须给到“两端都升级”为止，期间双写/双读的语义最容易出错。
  - 日记隐显规则如果只在前端过滤，服务端仍会返回，属于“看起来修好了”；必须在查询层过滤。
  - `mode` 列已被当作“是否出现在列表”的隐式开关，改动会影响老数据。

---

### A3 会话生命周期收口

- **编号**：A3
- **名称**：统一 `GET /history` 游标；删除或明确旧会话接口；明确临时资料清理语义；清死代码
- **当前状态**：已完成（A2 基线上实施：`GET /history` 新增 `session_id` 作用域与 `before`/`next_before` 不透明游标，成为两端唯一历史主路径；`GET /history/{sid}`、`GET /sessions`、`DELETE /sessions/{sid}` 标记 deprecated 并保留一个发布周期（后两者为内部/运维面，第一方客户端零调用）；桌面删除无入口 `/history/:sessionId` 路由与 `HistoryView.vue`，会话窗改走 `?session_id=`；两端翻页改用 `next_before`（旧服务端回落 `oldest_ts|oldest_id`）；临时资料生命周期写入 `docs/design/conversation-history.md`：显式结束会话 → `kb_drop`，重启保留 PG 会话集合、进程内存待注入态丢失，切服务器不清理旧服务器数据；消息查找仅冻结契约，A8 实现）
- **优先级**：P0
- **开始前依赖**：
  - A0 基线绿（历史接口在合并分支里被改过，先合并再动）
  - 明确“临时资料”的产品定义：重启后是否仍属于该会话、切设备是否可见、是否可被检索
- **上游产物**：
  - `docs/design/conversation-history.md`：游标契约（`before_event_id` / `limit` / `has_more`）、分页边界、与“未完成回复”合并规则、消息查找接口预留（关键词 + 前后文 + 跳转锚点）
  - 旧接口退场表（保留 / 标记 deprecated / 删除），含两端调用点
  - 临时资料清理语义（触发点、幂等键、失败补偿）
- **涉及文件与模块**：
  - `src/adapters/web/__init__.py`（`/history`、`/history/{sid}`、`/sessions`、`DELETE /sessions/{sid}`、`/history/voice`）
  - `src/kernel/kernel.py`（`session_ended` → `kb_drop` 路径）
  - `src/knowledge/base.py`（待注入态内存化、`drop_session`）
  - `src/storage/pg_event_store.py`（会话摘要/游标查询）
  - `frontend/src/api/normalize.ts`、`src/chat/historyMerge.ts`、`src/views/HistoryView.vue`、`src/router/index.ts`
  - `mobile/src/api/*`、`mobile/src/core/merge.ts`
- **完成后对后续任务的影响**：
  - **A8 的“主动消息回流会话”以本项的时间线模型为前提**：主动消息现在是 `session_id=None` 的系统级会话，若不先定“一条全局时间线 + 锚点”，回流会变成第二套并行结构。
  - **消息查找（关键词、前后文、跳转高亮）在本项预留接口**；A8 只做体验，不再改数据形状。
  - 桌面 `historyMerge.ts`（315 行）与两端各自的归一/客户端实现可以显著瘦身，后续改对话渲染时不用双份回归。
  - 临时资料有了确定触发点后，A1/A2 的 `scope=session` 语义才有归宿，否则会遗留“永远不清理”的数据。
- **可以和哪些并行**：A1（服务端写入侧）、A7（管理面命名）。
- **必须等哪些完成**：A0。
- **验收要点**：
  1. 单一历史契约：一次请求返回 `{messages, has_more, next_before}` 形状；两端不再需要“裸数组 vs 信封”的分支归一。
  2. 旧接口处置有明确结论：删除的项在两端无调用（有 grep 证据 + 构建通过），保留的项在 OpenAPI 标记 deprecated 并给退场版本。
  3. 临时资料清理可验证：模拟会话结束 → 临时库/待注入态消失；重启后行为与文档一致。
  4. 桌面无入口路由、未使用的归一函数、移动端对应死代码全部清掉；`tsc --noUnusedLocals` 不报错。
  5. 消息查找接口返回带前后文的结果与跳转锚点（可先只给后端契约 + 一个调试入口）。
- **主要风险**：
  - 删除 `/sessions` 会打断未升级客户端；需要与版本握手（A7 的 `/version`）配套，否则表现为“旧客户端突然白屏”。
  - 游标与“被中断回复保留并标记未完成”的合并顺序耦合，改错会重复/丢消息。
  - 清理语义一旦改成“会话结束即删”，用户会感知到资料消失；需要产品确认后写入 `features.md`。

---

### A4 拆 web 适配器

- **编号**：A4
- **名称**：按对话/历史/知识/日记/账本/语音/系统拆 router；main 是唯一装配根，取消 web 临时自装
- **当前状态**：已完成（A4：路由注册面按域拆到 `src/adapters/web/routers/*`（chat/history/config/knowledge/diary/accounting/media/mcp/model_config/system/monitor/companion/middleware），`WebAdapter._register_routes()` 按原顺序委托；`__init__.py` 从 6035 行降到约 3800 行，只留适配器本体与流分发。web 经 `kernel/assembly` 的运行时自装路径清零（`_build_default_kb`、`_resolve_mcp`、`__getattr__` 懒构造 `soul_operations`），知识面/MCP 桥/灵魂管理服务由 `main` 显式注入，缺席仍声明式 503。路由快照测试 `tests/unit/test_web_route_snapshot.py`：拆分前后 124 条（方法/路径/handler/顺序）逐条一致；`docs/design/web-adapters.md` 与 `api-inventory.md` 记录模块图与逐条清单。遗留：`asset_store`/`knowledge_store`/`diary_service`/`accounting_service`/`brand_store`/`avatar_store`/companion 配置等构造期本地缺省仍按数据根构建（单实例、失败降级，非跨单元自装），随 A5/A6 再收口）
- **优先级**：P1
- **开始前依赖**：
  - A2、A3 完成：知识与会话的端点形状定稿，否则拆完还要再搬一次
  - A0 完成：行号与函数边界以合并后文件为准
- **上游产物**：
  - `docs/design/api-inventory.md`：现有全部路由 × 处理函数 × 依赖对象 × 归属 router 的映射表
  - 拆分后目录结构（`adapters/web/routers/{chat,history,knowledge,diary,accounting,speech,system}.py`）与依赖注入接口（`WebDeps`）
  - 路由快照基线（方法 + 路径 + 函数名），用于拆分前后逐条比对
- **涉及文件与模块**：
  - `src/adapters/web/__init__.py`（拆出）、新增 `routers/*.py`
  - `src/adapters/web/monitor.py`、`_quality_admin.py`、`_sensitive_admin.py`、`_brand_admin.py`、`_soul_admin.py`、`_capture.py`、`_speech_queue.py`
  - `src/main.py`（唯一装配根：构造 `WebDeps` 并注入）
  - `tests/integration/*http*`、各端 `api/client.ts`
- **完成后对后续任务的影响**：
  - **A5 拆 kernel 与 A4 共用同一批路由与集成测试**：A4 先把“协议层”和“业务调用点”分开，A5 才能只搬实现不动 URL；两项若倒序，会出现“路由已迁移、内核还在原地”的双改窗口，测试集无法二分定位。
  - **A7 的观测端点合并、A6 的语音/时钟端点调整都在新 router 结构上完成**，否则要在 5698 行文件里再做一次手术。
  - 取消 web 自装后，“有时可用有时 503”的路径消失，A8 的自主性功能（直调工具、零点击召回）不再受装配竞态影响。
- **可以和哪些并行**：A7（管理面命名与页面合并）。A5 只能在本项 `WebDeps` 接口定稿后交替推进，且两项不得同时改同一 router 文件。
- **必须等哪些完成**：A0、A2、A3。
- **验收要点**：
  1. 路由快照逐条一致（方法/路径/处理函数语义），无新增、无丢失、无路径拼写漂移。
  2. 鉴权、CORS 白名单（`http://tauri.localhost`、`http://localhost`）、错误码映射集中在一处，各 router 不重复实现。
  3. web 层不再 import kernel/storage 的具体实现类，只依赖注入的端口/facade；`main` 中没有为 web 保留的“兜底装配”分支。
  4. 集成测试全绿，且能按 router 分组运行（便于 A5 的回归定位）。
- **主要风险**：
  - 大文件搬迁期间产生“半拆”状态，历史分支合并冲突会集中在同一文件（与 A0 同型风险）。
  - 依赖注入改造成“万能 deps 对象”，只是把耦合从 import 换成属性访问，边界并未改善。
  - 中间件顺序（鉴权 → CORS → 错误处理）在拆分后容易错位，表现为跨域或 401 行为变化。

---

### A5 拆 kernel

- **编号**：A5
- **名称**：任务执行、交付、提醒/周报消费拆出；kernel 只留对话轮和工具环；统一主动开口出口
- **当前状态**：已完成（`kernel.py` 从 2660 行降到 1635 行，只留对话轮与工具环；任务执行环 → `task_ring.py`、结果交付 → `delivery.py`、提醒/周报消费 → `proactive_ring.py`（`ProactiveConsumer`）、渠道交付面 → `channel_sink.py`（渲染注册表/锚点账/集中回执）。主动消息只剩 `ProactivePublisher.publish()` 一个出口（直通提醒、任务环、编排三条生产者都经它），`kernel.py` 不再出现 `"proactive": True` 写入。事件顺序、幂等键、回执锚点、折叠时点由 `tests/characterization/test_kernel_event_sequence.py` 先冻结后回归；三层独立单测见 `tests/unit/test_kernel_layers.py`；分层与装配图见 `docs/design/kernel-layers.md`。时钟拆分与工具家族统一留 A6，主动消息回流留 A8）
- **优先级**：P1
- **开始前依赖**：
  - A4 完成（协议层与业务调用点分离，便于按模块迁出且不动 URL）
  - 事件序列基线：现有对话轮、任务环、主动消息的事件顺序快照（characterization 重放）
- **上游产物**：
  - `docs/design/kernel-layers.md`：目标分层（`dialog` 对话轮 + 工具环 / `task_ring` 任务执行 / `delivery` 交付 / `proactive` 提醒与周报消费）与各自入口签名
  - 主动开口唯一出口设计：`clock` 只声明事实，消费与“是否发、发什么”在一处判定
  - 事件顺序与幂等键清单（`(intention_ref, fire_at)`、回执锚点 `_round_anchors`）
- **涉及文件与模块**：
  - `src/kernel/kernel.py`（瘦身）、`task_runner.py`、`task_supervisor.py`、`background_tasks.py`、`executions.py`、`run_dispatcher.py`、`compressor.py`、`guardrails.py`、`context.py`
  - `src/adapters/clock/__init__.py`（提醒/周报声明侧）
  - `src/proactive/{orchestrator,decide,state}.py`
  - `src/main.py`（装配与监督）
- **完成后对后续任务的影响**：
  - **A6 的“时钟拆分”直接构建在本项产出的独立消费器上**；若 A5 未完成，拆时钟会同时改时钟与内核，无法二分定位故障。
  - **A8 的五项自主性改进全部落在对话轮与工具环边界上**：只有 kernel 收窄到“对话轮 + 工具环”，直调工具、预算自适应、主动消息回流才有清晰插入点。
  - 主动开口唯一出口后，A8 的“主动消息回流会话”不用再改两个生产者。
- **可以和哪些并行**：A7。A4 的 `WebDeps` 定稿后可与 A4 交替推进（不共享 router 文件）。
- **必须等哪些完成**：A0、A4（`WebDeps` 定稿）、A2/A3 的契约定稿。
- **验收要点**：
  1. `kernel.py` 只剩对话轮与工具环（行数显著下降，且方法表可按职责归类），任务执行/交付/提醒周报各自独立模块 + 独立单测。
  2. 事件序列与拆分前一致：同一组输入重放，`message`/`tool_call`/`tool_result`/`task_*`/`proactive` 的顺序与幂等键完全相同。
  3. 主动开口只有一个出口：`clock` 不再直接触发渲染/广播，两个生产者互斥规则变成结构约束而非注释。
  4. 任务执行环的预算与超时语义不变（工具轮预算、`persist_reply=False` 行为）。
- **主要风险**：
  - 事件顺序与回执锚点极其敏感，拆分后“看起来都对”，但重连/中断场景下丢回执或重复发消息。
  - 拆出模块共享同一信箱/队列，容易引入并发写入顺序问题。
  - 回归面最大，必须依赖 characterization 重放，不能只靠新增单测。

---

### A6 时钟拆分与工具家族统一

- **编号**：A6
- **名称**：提醒、夜间摄取、灵魂演化、原文索引同步各自独立；主对话与任务执行体共用一套知识工具
- **当前状态**：已完成（A5 基线上实施：原心跳承担的提醒、周日复盘、03:33 夜间摄取、灵魂演化、原文索引同步拆成 `src/adapters/clock/{reminders,review,nightly,soul,recall}.py` 五个独立驱动，`Clock` 只做组合与生命周期；触发时刻、幂等键、补偿与重试不变，单个驱动失败/变慢不影响其他。知识工具名收口到 `src/tools/families.py`，主对话与定时任务执行体共用 `knowledge_search`/`knowledge_read`，`file_search` 保留为兼容别名且注册时机不变；任务执行体因此新增两个只读知识工具，已在 `docs/changelogs/server.md` 写明。日记索引 worker 与主动性编排沿用各自既有循环。对照表与循环清单见 `docs/design/schedulers.md`）
- **优先级**：P1
- **开始前依赖**：
  - A1（统一写入管线，夜间摄取与日记索引同源）
  - A5（主动开口唯一出口）
- **上游产物**：
  - `docs/design/schedulers.md`：每个循环的职责、周期、幂等键、失败补偿、可观测字段（逐个列出，不允许“杂项”）
  - 工具家族对照表：能力 × 主对话 / 任务执行体 × 工具名 × 是否直调 × 是否需确认
- **涉及文件与模块**：
  - `src/adapters/clock/__init__.py`（拆成提醒、夜间摄取、灵魂演化、原文索引同步四个独立驱动）
  - `src/diary/index_worker.py`、`src/knowledge/schedule.py`、`src/proactive/orchestrator.py`
  - `src/tools/builtin.py`、`recall_tools.py`、`registry.py`、`src/main.py`（白名单）
  - `src/kernel/context.py`（检索注入点）
- **完成后对后续任务的影响**：
  - **A8 的“零点击召回”要求检索不依赖人工触发**，需要独立的、可开关的检索调度与预算；本项把循环拆开后，零点击召回才不会挤占提醒。
  - 工具家族统一后，A8 的“主对话补轻量直调”只需调整白名单与确认流，不需要再造工具。
  - 夜间摄取与日记索引同源后，A2 的删除语义与 A1 的补偿扫描合并为一套，减少一类“删了又回来”。
- **可以和哪些并行**：A7（观测）、A8（自主性中不依赖工具合并的部分，如主动消息回流）。
- **必须等哪些完成**：A1、A5。
- **验收要点**：
  1. 每个循环独立启停、独立日志字段、独立降级；单个循环失败不影响其他（有故障注入测试）。
  2. “今日提醒 / 夜间摄取 / 灵魂演化 / 原文索引同步”四类任务在同一进程内互不阻塞（可用“某类任务人为变慢”验证其他类仍按时执行）。
  3. 工具对照表落地：同一能力在主对话与任务执行体使用同一工具名；差异只有“是否直调/是否需要确认”，并有表说明。
  4. 引用与结果格式统一（同一段资料在两个执行体下产出同形状引用）。
- **主要风险**：
  - 拆循环后补偿策略缺失，夜间任务错过窗口不会再补。
  - 工具合并改变 `tool_result` 形状，影响上下文截断（8K）与引用渲染。
  - 多个循环同时写同一张索引表，需要明确串行化点。

---

### A7 观测与 `/memory/*` 收口

- **编号**：A7
- **名称**：合并观测页面；拆分 `/memory/*` 命名；半成品端点接界面或下线
- **当前状态**：已完成（观测合并为单一入口「设置 → 监测」：原侧栏「观测看板」与 `ObservabilityView.vue` 退场，`/observability` 重定向到 `/settings/monitor`，「定时任务最近运行」并入；区块只保留真实数据，空状态改为用户语言。`/memory/*` 三类能力拆分命名：`GET /recall/status`（对话原文索引）与 `/knowledge/embeddings/*`（知识向量空间）为规范路径，旧 `/memory/status`、`/memory/embedding/*` 在 OpenAPI 标 `deprecated` 并保留一个发布周期；`/memory/sensitive/*` 与 `/config/capabilities*` 标记为内部诊断/运维面，不新增用户入口、不发明删除行为。反代与 SPA 回壳前缀清单同步加入 `/recall`。版本握手已由桌面端消费 `/version`（低于门槛时给出可操作提示）。契约见 `docs/design/observability.md`，路由清单见 `docs/design/api-inventory.md`）
- **优先级**：P2
- **开始前依赖**：
  - A4（端点迁移到新 router 后再改名，避免二次搬迁）
  - 产品确认：`/memory/sensitive/*` 与 `/version` 是“接界面”还是“下线”
- **上游产物**：
  - `docs/design/observability.md`：单一观测入口的信息架构（对话/检索/任务/知识索引/主动性）
  - 端点改名映射表：`/memory/status → /recall/status`、`/memory/embedding/* → /knowledge/embeddings/*`、`/memory/sensitive/* → /privacy/sources/*`（或下线）
  - 版本握手方案（客户端读 `/version`，不兼容时明确提示）
- **涉及文件与模块**：
  - `frontend/src/views/ObservabilityView.vue`、`views/settings/SettingsMonitorPage.vue`、`src/components/AppSidebar.vue`
  - `src/adapters/web/monitor.py`、`_quality_admin.py`、`_sensitive_admin.py`、`__init__.py`（`/memory/status`、`/version`）
  - `frontend/src/stores/connection.ts`、`mobile/src/api/*`
  - `configs/memory.yaml`（更名或加注说明）
- **完成后对后续任务的影响**：
  - **A8 的“工具预算自适应”需要观测数据**（每轮工具调用数、命中率、耗时分布）；本项把指标口径统一，否则自适应没有依据。
  - 版本握手落地后，A2/A3 的旧接口退场才有安全的兼容判断，不至于“旧客户端静默失败”。
  - 命名收口后，A9 的图库/知识库端点可以按同一命名规则扩展，不再制造第四个前缀。
- **可以和哪些并行**：A1、A3、A5、A6。
- **必须等哪些完成**：A0；A4（端点迁移先行，避免二次搬迁）。
- **验收要点**：
  1. 观测只有一个入口，页面内区块与方法名一致，不再出现“占位但看起来可用”的图表。
  2. `/memory/*` 下不再混装三个领域；旧路径保留一个发布周期并标记 deprecated。
  3. 半成品端点有明确去向：接界面（有入口、有权限、有文档）或下线（代码、测试、文档同步删除）。
  4. 版本不兼容时客户端给出可操作提示（而不是白屏或静默 401/404）。
- **主要风险**：
  - 下线端点可能被脚本或第三方调用（无追踪），需要至少一个版本的 410/兼容返回。
  - 合并观测页面容易“顺手删功能”，必须用覆盖表逐项核对。
  - 改名与 CORS/反向代理配置耦合，局域网自部署用户可能直接写死旧路径。

---

### A8 AI 自主性改进

- **编号**：A8
- **名称**：主对话补轻量直调（`intention_*`、只读文件工具）；主动消息回流会话；知识零点击召回；工具预算自适应；中档资料摘要用模型
- **当前状态**：已完成（分两批实施，契约见 `docs/design/autonomy.md`。第一批：主对话白名单新增意图五件、只读文件两件与 `request_tool_extension`，month/year 创建与任何取消仍在工具内部走确认流；主动消息仍只落 `session_id=None`，下一轮用户会话经 `ProactiveInbox` 只读注入最近一条，不新增会话结构。第二批：知识零点击召回可配置（`retrieval.auto_recall`，默认关闭，仅授权库）、工具预算允许模型申请一次 +4 延期、中档资料摘要可用 `compress` 角色生成（`knowledge.summary_model`，默认关闭，后台替换且失败保留规则摘要）。接口契约与数据库结构不变）
- **优先级**：P1
- **开始前依赖**：
  - A3（全局时间线 + 游标，决定主动消息回流形态）
  - A5（kernel 收窄，插入点清晰）
  - A6（工具家族统一 + 循环独立）
- **上游产物**：
  - `docs/design/autonomy.md`：五项改进各自的能力边界、开关、预算、降级文案、审计字段
  - 工具权限矩阵：只读/可写/需确认 × 主对话/任务执行体
  - 预算策略草案：按任务复杂度分档（简单问答 / 检索问答 / 多步操作），上限可配、超限兜底文案
  - 零点击召回的召回范围与解释字段（出处、库名、命中原因）
- **涉及文件与模块**：
  - `src/main.py`（`_dialogue_tool_whitelist`）、`src/tools/builtin.py`、`registry.py`
  - `src/kernel/agent_runner.py`（`MAX_TOOL_CALLS_PER_TURN` 参数化）、`kernel.py`、`context.py`
  - `src/knowledge/base.py`（中档摘要生产）、`src/knowledge/retrieve_pg.py`、`src/knowledge/ports.py`
  - `src/proactive/*`（消息回流）、`src/kernel/kernel.py`（`handle_proactive`）
  - `frontend/src/views/ChatView.vue`、`mobile/src/views/ChatView.vue`（展示出处/主动消息）
- **完成后对后续任务的影响**：
  - **A9 的知识库产品化依赖零点击召回的语义**：图库“AI 能不能主动用我的图”必须有明确开关，否则图库上线即产生隐私争议。
  - 主对话直调意图/文件后，A10 的形象页与通话入口可以复用“同一轮内完成”的交互假设，不再依赖任务卡回执。
  - 预算自适应改变工具调用上限，A7 的观测指标与 A6 的工具对照表都需要同步更新口径。
  - 主动消息进入同一时间线后，A3 的游标与消息查找要覆盖“主动消息”这一类，测试集需扩。
- **可以和哪些并行**：A9（契约与服务端 P0 部分）、A7（观测指标口径）。
- **必须等哪些完成**：A3、A5、A6。
- **验收要点**：
  1. 主对话可直接调用 `intention_create/update/complete/cancel/list` 与只读文件工具（`read_file`/`list_files`），**写操作仍走确认流**，越权调用被拒并留审计事件。
  2. 主动消息与用户消息落在同一时间线（或提供“下轮可见”的显式上下文注入），用户回复时 AI 明确知道刚说过什么；不产生第二条会话结构。
  3. 未选库时对已授权库零点击召回：可开关、有出处、有“为什么命中”的解释；关闭后行为与今天完全一致。
  4. 工具预算按档位自适应，超限有兜底文案，单轮成本有上限；预算变更可观测。
  5. 中档资料摘要由模型生成，失败自动降级为现有规则摘要，不阻塞上传。
- **主要风险**：
  - 直调扩大写权限：一旦只读边界没守住，模型可在主对话直接改文件/意图，属最高危回归。
  - 零点击召回带来噪声与隐私暴露（用户没选库却被检索），必须默认克制的产品决策。
  - 预算自适应容易变成“成本失控”或“复杂任务被截断”，需要硬上限与可回滚开关。
  - 模型摘要引入不确定性与额外调用成本，且与“中档文件不全文入库”的既有取舍冲突。

---

### A9 知识库/图库产品化

- **编号**：A9
- **名称**：接口冻结后服务端 P0，再桌面和安卓并行（含图库导入/上传/标签/搜索/占用）
- **当前状态**：已完成——A9a（服务端）已完成：迁移 `015_knowledge_libraries.sql`（库实体/逐库索引作业/图库条目·相册·标签表 + `knowledge_documents.modality`）、内置库 default/diary/gallery 种子与旧 `library_id` 回填、库 CRUD 与软删除、按库文件端点、图库条目/相册/标签/最近删除（30 天）/文本检索/存储占用、逐库索引状态与重建、音视频 415 `unsupported_media` 硬拦截；契约见 `docs/design/knowledge-gallery.md` 与 `docs/design/knowledge-api.md` §9。A9b（电脑端）已完成：侧栏新增「图库」页（网格/列表、相册/标签/备注、批量、上传、搜索、最近删除、存储占用、缩略图、空/加载/失败/部分失败）、记忆页新增「知识库」管理卡（内置三库 + 自建库、类型/说明/AI 访问/索引状态、新建/改名改类型/软删除/恢复/按库重建）、聊天图片显式「存入图库」、设置入口按规范去文字；界面契约与功能覆盖表见 `docs/design/pc-knowledge-gallery-ui.md`。未做：安卓端（A9c）、库事件落账、缩略图切图、逐库 embedding 模型选择、图库相关度排序/跨库搜索契约。注：A9 卡点名的 `gallery-knowledge-design.md` 与 `knowledge-multimodal-assessment.md` 在仓库中不存在，A9a 按 `knowledge-libraries-architecture.md` §3.4/§3.5/§4.4/§4.9 与已确认的产品默认落地，两文档若后续补入需与本契约对齐）。A9c（安卓端）已完成：对话页右上角图库入口（不新增底部页签、返回保留滚动与草稿）、网格/列表、相册/标签过滤、搜索、详情（标题/备注/相册/标签）、批量加相册/加标签/删除、存储占用、最近删除（30 天、恢复、清空确认）、导入（相册多选/拍照/其他应用分享/后台逐张进度/逐张失败重试/权限引导）、聊天图片显式「存入图库」与首次「仅本轮」提示；界面契约与功能覆盖表见 `docs/design/android-gallery-ui.md`。A9c 遗留：服务端 CORS `allow_methods` 缺 `PATCH`（条目编辑保存会被预检拦下，桌面 A9b 同样受影响），「未整理」没有列表过滤参数，搜索端点不分页，缩略图不切图，图库库事件仍未落账。A9d（收尾）已修两处 P0：服务端 CORS 补 `PATCH`（新增跨域预检回归测试，桌面与安卓编辑恢复），桌面 `tagNames()` 兼容 `{tag_id,name}` 对象与字符串两种标签形状（不再显示 `[object Object]`）；安卓端未改
- **优先级**：P2
- **开始前依赖**：
  - A2（入口统一、`library_id/doc_id` 定稿）
  - A1（单一写入管线，图片资产与向量同源）
  - A8（零点击召回开关，决定图库 AI 可见性）
- **上游产物**：
  - `docs/design/knowledge-gallery.md`：库实体（名称/说明/类型/embedding 模型/AI 访问/索引状态）、资产与文档关系、上传与导入数据流、音视频拦截文案、删除是否物理删原件（**待产品确认，不得自行假设**）
  - OpenAPI 冻结版本（先服务端 P0：库 CRUD、文件上传、索引状态、重建、删除）
  - 移动端导入链路设计（相册多选、拍照、其他应用分享、批量、后台进度、失败重试、权限引导、批量加相册/标签、搜索、存储占用）
- **涉及文件与模块**：
  - `src/knowledge/*`（库实体与生命周期）、`src/storage/pg_knowledge.py`、`src/storage/file_parser.py`、`data/assets/`
  - `src/adapters/web/routers/knowledge.py`（A4 产物）
  - `frontend/src/views/MemoryView.vue`、`views/settings/KnowledgeFilesCard.vue`、`KnowledgeLibraryAccessCard.vue`
  - `mobile/src/views/*`、`mobile/android/`（相册、相机、分享 Intent、前台服务/进度）
- **完成后对后续任务的影响**：
  - **A10 的“我的”页与图库入口位置依赖本项的入口决策**（图库不占底部页签，从对话右上角进入）。
  - 逐库不同 embedding 模型若被允许，会影响 A1 的写入端口签名与 A7 的向量空间观测；契约冻结前必须先定。
  - 音视频拦截与“上传失败必须说明原因”的规则会成为后续所有上传入口的通用前置校验。
- **可以和哪些并行**：A8（服务端契约确定后）、A10 的设计部分（设计定稿先于实现）。
- **必须等哪些完成**：A1、A2、A8（零点击召回开关）。
- **验收要点**：
  1. 接口先冻结再实现：OpenAPI + `docs/design/knowledge-gallery.md` 评审通过，服务端 P0 端到端可用（建库、上传、索引、重建、删除）。
  2. 内置库为 `default / 日记 / 图库`；日记与图库不出现在普通知识资料列表（与 A2 同一规则）。
  3. 移动端全链路：系统相册多选、拍照、其他应用分享、批量导入、后台进度、失败重试、权限引导、批量加相册/标签、搜索、存储占用。
  4. 音视频上传被明确拦截并给出原因（不是静默失败）；其他不支持格式同理。
  5. 删除库的语义与“是否物理删原件”一致，并有用户可理解的确认文案。
- **主要风险**：
  - 移动端相册批量导入在低端机与国产 ROM 上的后台限制，进度与重试容易做成“假进度”。
  - 重复图片去重、存储占用统计口径、缩略图策略缺失会导致存储快速膨胀。
  - 图库隐私：AI 访问默认关闭的规则必须与零点击召回叠加验证。

---

### A10 四页签/形象页/模型管理

- **编号**：A10
- **名称**：安卓四页签 + 形象页；模型管理去掉独立模型库，渠道展示模型，用途配置两级下拉
- **当前状态**：已完成（A10a + A10b）。A10a（安卓四页签与形象页）：底部四页签（对话/记账/形象/我的，56dp + 安全区，KeepAlive 保活，键盘隐藏页签）、形象页（六状态从通话/对话派生，素材在降级链第二级「圆形头像」，无立绘）、我的页（图库/知识库说明/设置/关于）、入口去重、通话跨页签（前台保持、退后台挂断，待产品确认）；契约与覆盖表见 `docs/design/android-tabs-avatar.md`。A10b（电脑端）：设置 → 模型只剩「渠道管理 / 用途配置」，独立模型库页退场，模型在渠道详情列出（名 + 用途标签），被用途绑定的模型禁止直接删除并提示先改绑；八项用途改「先渠道、再模型」两级下拉；顶栏切换按渠道分组、只列对话类、不可用渠道整组置灰；消息操作行常显「HH:MM + 复制」，悬停给完整日期；桌面全局换 A 配色（浅色 `#FAF4F6` / `#7A3F63`、夜间 `#2A1F28` / `#E3A6C0`）并去掉顶栏重复设置入口；契约与覆盖表见 `docs/design/pc-model-messages-theme.md`。未跑：安卓 Gradle 编译与真机验收；A10a 未含左右滑切页签与冷启动首页；服务端无渠道/模型启停字段，启停只做展示层推导并记录为接口缺口。
- **优先级**：P2
- **开始前依赖**：
  - A9（图库入口位置与“我的”页信息架构）
  - A7（观测页面合并后的设置结构）
- **上游产物**：
  - `docs/design/mobile-navigation.md`：四页签（对话/记账/形象/我的）、左右滑、冷启动首页、后台回前台保持状态
  - 形象页设计：只放形象展示 + 通话入口，跟朗读状态联动（呼吸/眨眼/动嘴）
  - 模型管理设计：渠道详情展示模型列表、用途配置两级下拉、顶栏按渠道分组；覆盖表说明“移除独立模型库”为产品确认的合并
- **涉及文件与模块**：
  - `mobile/src/views/*`、`mobile/src/App.vue`、`mobile/src/router`、`mobile/android/`（返回键、滑动冲突）
  - `src/companion/avatar_store.py`、`avatar_import.py`、`src/adapters/web/__init__.py`（形象资产端点）
  - `frontend/src/views/settings/SettingsModelPage.vue`、`ModelChannelsPanel.vue`、`ModelPurposesPanel.vue`、`ModelEditorModal.vue`、`components/RoleModelSelect.vue`、`components/ModelSelector.vue`、`stores/modelAdmin`
- **完成后对后续任务的影响**：
  - 形象页确定后，第二版 Live2D（运行库与模型由后端提供）才有落点，且不增加 APK 体积的前提成立。
  - 模型管理合并后，A7 的“模型/渠道观测”口径要随之调整（模型不再是独立实体页）。
  - 四页签稳定后，A9 的图库入口（对话右上角）才不会被导航改造打回。
- **可以和哪些并行**：A9（设计阶段）、A8 的展示层。
- **必须等哪些完成**：A7、A9（入口与信息架构定稿）。
- **验收要点**：
  1. 底部四页签 + 左右滑；可设冷启动首页；从后台切回保持当前页、滚动位置与未发送草稿。
  2. 形象页只有形象展示与通话入口；设置、知识库、关于在“我的”；功能逐项可达。
  3. 模型管理：移除独立“模型库”面板，模型在渠道详情内展示；用途配置“先渠道后模型”两级下拉；顶栏按渠道分组。
  4. 覆盖表逐项核对：删除项仅限“重复或产品确认的合并”，形象能力（列表/展示/切换/导入/导出/删除/聊天内展示）全部保留。
- **主要风险**：
  - 安卓返回键、手势滑动与页签滑动冲突，容易做出“滑一半弹回”。
  - 形象渲染引入包体与性能问题（第一版要求安装包增量小）。
  - “离开对话页即挂断并释放麦克风”与桌面常驻说话的冲突未解决，通话跨页签方案仍待产品确认（**不要自行假设**）。

---

## 3. 跨项影响链（重点）

### 3.1 三端修复合并 → web 入口基线

- A0 合并后，`src/adapters/web/__init__.py` 的行号、函数边界、路由集合就是**唯一基线**。A4 的 `api-inventory.md` 必须基于合并后的文件生成；任何在合并前生成的拆分清单都应作废。
- 服务端 5 项若改了知识/历史接口，会同时改变 A2 与 A3 的“现状”，因此 A0 之后必须重跑一次接口盘点，而不是沿用评审时的快照。
- 安卓 Gradle 编译是“基线绿”的组成部分。它不通过，A10 的四页签改动无法归因，A4/A5 的回归也无法排除环境噪声。

### 3.2 知识域改造 → 知识入口 / 图库 / 日记 / 备份

- A1 是“因”，A2 是“果”：只要仍存在两条写入路径，合并入口就是给两套逻辑各包一层皮，删除语义依旧分叉。
- 日记的“删了又回来”由三件事共同造成：日记自建索引器、独立补偿扫描、列表查询不按库过滤。A1 收口写入、A2 收口查询与删除，缺一不可。
- 图库（A9）必须复用 A1 的写入端口与 A2 的库实体；否则会出现第三套索引器和第四套删除语义，与“知识域单一负责人”原则直接冲突。
- 备份（`joint_backup`）当前依赖检索实现，A1 改成依赖只读检索端口后，A2/A6 才能自由替换检索策略而不用改备份校验。

### 3.3 会话生命周期 → 历史游标 / 消息查找 / 主动消息

- A3 定义“一条全局时间线 + 游标 + 锚点”。消息查找（关键词、前后文、跳转高亮）在此基础上加一层查询，不需要新数据形状。
- A8 的“主动消息回流会话”必须在 A3 之后做：今天的主动消息落在 `session_id=None` 的系统级会话，直接回流等于新增第二个会话结构，违反“不引入多会话”的共识。
- 临时资料清理语义与 A1/A2 的 `scope=session` 绑定；A3 不定，A2 只能给“永远不清理”的临时资料，A1 的补偿扫描也会留下孤儿数据。

### 3.4 拆 web → 拆 kernel

- 两项动的是同一批路由与集成测试：A4 负责“URL 与协议层不动”，A5 负责“实现搬家”。倒序会导致一个提交里同时改协议与实现，出问题无法二分。
- A4 产出的 `WebDeps` 是 A5 的输入：kernel 拆出的模块由 `main` 装配、经 `WebDeps` 暴露，web 不再直接认识 kernel 内部类。
- 两项都要保证“路由快照一致”与“事件序列一致”两个不变量，建议共用一个测试基类，避免各写一套。
- A7 的观测端点、A6 的语音/时钟相关端点都在这两个结构完成后迁移，避免第三次搬迁。

---

## 4. 执行泳道建议

- 泳道 A（服务端结构）：A0 → A1 → A2 → A4 → A5 → A6 → A8 → A9（服务端 P0）
- 泳道 B（会话与前端）：A0 → A3 →（等 A4）桌面历史/查找改造 →（等 A9）图库入口
- 泳道 C（管理面与产品化）：A0 → A7 → A9（客户端）→ A10

并行窗口：

- A1 与 A3 可同周并行（服务端写入 vs 会话/前端）。
- A4 与 A5 在 `WebDeps` 定稿后必须交替推进，但不要同时改同一 router 文件。
- A7 全程可插空做，只要不在 A4 搬迁同一文件。
- A8 的五项互相独立，可在 A5/A6 完成后按“主动消息回流 → 直调 → 零点击召回 → 预算 → 摘要”顺序逐项上线，每项独立开关。

---

## 5. 跨项风险登记

| 风险 | 触发项 | 影响 | 缓解 |
| --- | --- | --- | --- |
| 大文件合并/搬迁产生“语义正确的错误合并” | A0、A4、A5 | 路由丢失、行为静默变化 | 路由快照 + 事件序列重放双基线 |
| 旧客户端调用被删除的接口 | A2、A3、A7 | 旧版白屏/静默失败 | 一个发布周期的 deprecated + A7 版本握手 |
| 历史数据 `scope/library_id/mode` 不一致 | A1、A2 | 老资料搜不到或列表异常 | 一次性回填 + characterization 快照 |
| 只读边界被突破（主对话直调） | A8 | 模型可直改文件/意图 | 权限矩阵 + 审计事件 + 确认流强约束 |
| 零点击召回的隐私与噪声 | A8、A9 | 用户没选库却被检索 | 默认克制、逐库开关、出处可解释 |
| 循环拆分后补偿缺失 | A6 | 夜间任务错过不补 | 每循环独立幂等键与补偿策略 |
| 观测合并顺手删功能 | A7 | 监测能力退化 | 覆盖表逐项核对 |
| 安卓导航与返回键/手势冲突 | A10 | 交互不可用 | 真机验收（滑动、返回、冷启动、后台回切） |
| 产品未定项被自行假设 | A9、A10 | 返工 | 明确标注“待产品确认”：图库入口位置、逐库 embedding、删库是否物理删原件、通话跨页签 |

---

## 6. 每项的通用收尾要求

- 变更记录写分端 changelog（`docs/changelogs/server.md`、`pc.md`、`android.md`），含变更内容、是否不兼容、用户操作。
- 涉及接口的项先更新 `docs/design/` 与 OpenAPI，再改实现。
- 补充测试：结构约束类（import 边界、路由快照、事件重放）放 `tests/unit` 与 `tests/characterization`；端到端放 `tests/integration`；characterization 只用合成数据与 `tmp_path`，不读真实 `data`、不联网。
- 配置更新后跑 `python -m src.common.config_lifecycle check`。
- 不提交、不推送，除非用户明确要求。

---

## 7. 待确认事项（阻塞对应项，不要自行假设）

1. 图库入口的最终位置（当前共识：对话右上角，不占底部页签）——阻塞 A9 客户端、影响 A10。
2. 是否允许逐库不同 embedding 模型——阻塞 A1 端口签名、A7 观测口径、A9 契约冻结。
3. 删除知识库是否物理删除原件——阻塞 A9 删除语义与确认文案。
4. 通话跨页签是否按“前台保持、退后台挂断”，以及它与“离开对话页即挂断并释放麦克风”的冲突如何取舍——阻塞 A10 形象页通话入口。
5. `/memory/sensitive/*` 与 `/version` 是接界面还是下线——阻塞 A7 收尾范围。
