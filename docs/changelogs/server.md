# 服务器后端发布说明

## 未发布（0.10.0 之后）

* 变更内容（清理：移除终端对话模式、删除废弃旧接口、清理静态托管残留）：
  * 移除本机终端对话模式：删除 `src/adapters/terminal/`，`src/main.py` 不再装配终端感官与缺省终端渲染器；不再读取 `ASSISTANT_HEADLESS` / `ASSISTANT_TERMINAL` 环境变量。未启用 `ASSISTANT_ENABLE_WEB=1` 时仅运行后台核心任务（定时提醒、夜间摄取、灵魂演化等；日记索引依赖 web 适配器不会运行），不提供客户端连接接口；无匹配渠道消费者的输出静默丢弃，不崩溃。`configs/channel_capabilities.yaml` 删除 `terminal` 渠道行（只保留 `web`）；`configs/event_registry.yaml` 写者注释改为单一 `web` 口径（表结构与事件形状不变）；新写入的主动消息等事件缺省渠道改为 `web`；历史事件里的 `channel="terminal"` 仍可读取、重放与索引。
  * 删除已废弃但仍可访问的旧接口（不再返回 410，访问按未知路径 404 `not_found`、且不在 OpenAPI 中）：旧 `/files` 四条（`POST /files`、`GET/DELETE /files/{kb_id}`、`POST /files/{kb_id}/promote`）、旧按库资料 `/knowledge/libraries/{library_id}/files*` 四条、旧 `POST /knowledge/libraries/{library_id}/restore`、旧 `GET /memory/status` 别名、旧 `/memory/embedding/*` 六条别名。规范路径保持现状：`/knowledge/files*`、`GET /recall/status`、`/knowledge/embeddings/*`。
  * 静态托管／浏览器网页版残留清理：`scripts/delivery.py plan` 的后端与反代健康检查统一改走 `GET /healthz`（回环无需令牌，不再检查 SPA 根路径与受鉴权保护的旧状态路径）；更新 `docs/getting-started.md`、`docs/configuration.md`、`docs/deployment.md`、`README.md` 与代码注释，启动命令统一为 `ASSISTANT_ENABLE_WEB=1 python -m src.main`。
  * `docs/api/openapi.json` 与 `docs/api/server-api.md` 已按当前路由重新生成。
* 是否不兼容：是（仅对仍依赖终端模式或旧接口的部署）——① `python -m src.main` 不再提供终端键盘对话，启动后端需设置 `ASSISTANT_ENABLE_WEB=1`；② 上述旧接口不再返回 410 `endpoint_gone`，而是 404 `not_found`（`endpoint_gone` 保留在错误码登记表中防止复用，但不再产出）；③ `ASSISTANT_HEADLESS` / `ASSISTANT_TERMINAL` 不再被读取，留在配置中也不生效。现行 `/knowledge/files*`、`GET /recall/status`、`/knowledge/embeddings/*` 路径与请求/响应字段、数据库结构、事件形状与鉴权语义不变；桌面端与安卓端不调用旧接口，不受影响。
* 用户操作：升级后重启后端即可；启动命令改为 `ASSISTANT_ENABLE_WEB=1 python -m src.main`。若 `.env` 或服务配置里还有 `ASSISTANT_HEADLESS` / `ASSISTANT_TERMINAL`，可删除。历史事件中的 `channel="terminal"` 原样保留，无需迁移。
* 测试：`tests/unit/test_kernel_layers.py`（无缺省渲染器与历史 `terminal` 渠道静默处理）、`tests/unit/test_web_route_snapshot.py`、`tests/unit/test_retrieval_wiring.py`、`tests/unit/test_recall_wiring.py`、`tests/unit/test_knowledge_entry_merge.py`、`tests/unit/test_knowledge_libraries_a9.py`、`tests/unit/test_web_error_contract.py`、`tests/integration/test_brand_assets_fallback.py`、`tests/integration/test_embedding_spaces.py`、`tests/integration/test_web_version_confirm_assets.py`、`tests/unit/test_legacy_terminal_channel.py`；`tests/unit/test_memory_endpoint_aliases.py` 随别名路由删除，规范 `/knowledge/embeddings/*` 的 job/switch/retry 单元测试补回 `tests/unit/test_retrieval_wiring.py`。
* 未验证项：未启动真实服务做手工终端／HTTP 联调；后端测试在 WSL 副本运行。

* 变更内容（AI 文档区「AI 的笔记」加固与补充，服务端）：
  * 路径/类型边界：`notes_move` 先安全 lstat 源条目判断真实类型，只允许文件与文件互移（合规 `.md`）或目录与目录互移（目录名不能以 `.md` 结尾），源目录里含不合规条目（非 `.md`/不合规名字/符号链接/特殊文件等）时整单拒绝；拒绝无扩展名/非 `.md` 源、目录改成 `.md`、目标为 `.md` 的目录路径、把目录移进自己的子目录、符号链接/设备/FIFO 等特殊文件；移动目录按目标位置的层级（≤ 6 层）与整路径长度（≤ 300 字符）重新校验整棵源子树，超限拒绝且源位置不动（历史上超深目录可移到浅层恢复）。`notes_delete` 只接受合规 `.md` 文件或只含合规条目的目录，目录里混有非 `.md`/不合规名字/符号链接/特殊文件时整单拒绝并给固定文案（不动运维手工文件）；空目录或非空目录未传 `recursive=true` 统一提示「目标是目录，删除目录需要 recursive=true」。`notes_restore` 校验回收站记录实际类型与路径期望一致（文件记录不能恢复成目录、目录记录不能恢复成文件、`prewrite` 只针对文件），损坏/不合规记录拒绝，恢复前检查目标不存在、撞名、配额、目标位置的目录层级（≤ 6 层）与整路径长度（≤ 300 字符）及子树合规；错误文案仍不含绝对路径、errno 与异常类型。
  * 新增只读工具 `notes_search(query, path="", max_results=50)`：纯文件系统扫描（不建索引），只扫合规 `.md` 文件与目录、跳过符号链接与不合规条目，按文件名与正文不区分大小写子串匹配，返回 `路径:行号: 内容片段`（文件名匹配行号为 0）+ 总数/截断提示，按路径与行号排序，单次最多 200 条且输出 < 8000 字符。
  * 新增工具 `notes_trash_list`（只读，列出回收站记录的原路径、类型 delete/prewrite、删除时间、剩余天数/到期时间与大小，从新到旧，有长度上限与截断提示）与 `notes_trash_empty(confirm)`（仅主对话可用，必须显式传布尔 `confirm=true`，缺省、`false` 或其他值一律拒绝且不删除任何内容；加写锁，永久删除回收站全部条目并顺带清理 `notes_tmp/` 过期残留，不跟随符号链接，部分失败如实返回失败条数，空回收站时返回「回收站已经是空的」）。清空后 `notes_restore` 返回不存在。
  * 回收站容错：`meta.json` 的 `bytes`/`files` 为 `Infinity`、超长数字串或非法类型时按 0 计（不抛 `OverflowError`/`ValueError`），单条坏记录不阻断清理，机会式清理失败只记日志不阻塞写入；`notes_trash` 根是符号链接或非目录时，`notes_trash_list`/`notes_restore`/`notes_trash_empty` 统一返回固定「回收站目录异常，无法使用」，不存在仍按空回收站处理。删除进回收站前先做跨文件系统检查（不同文件系统给明确 `Unavailable` 提示），转移失败清理刚建的记录目录；覆盖前快照失败或覆盖写入失败会回滚多余快照。
  * 权限：`notes_search` 与 `notes_trash_list` 加入 `NOTES_READ_TOOL_NAMES`（主对话、派发任务体、接力任务只读面、定时/自主执行环均可用）；`notes_trash_empty` 只进主对话，派发任务体 blocked 与接力任务 blocked 均剔除；系统提示一句同步列出搜索与回收站工具。
  * 备份：`scripts/backup.py` 的 `DIR_SOURCES` 与 `src/storage/joint_backup.py` 的 `_DATA_DIRS` 追加 `notes_trash`（不升备份格式版本，`FORMAT_VERSION` 仍为 4）；`notes_tmp/` 仍不备份；恢复时 `notes_trash/` 随包整棵替换；日常镜像的纯 Python 回退对符号链接一律跳过（不跟随、不复制）。
* 是否不兼容：否。只新增 3 个工具并收紧笔记工具的路径/类型校验；HTTP 接口、事件形状、数据库结构、配置键与备份格式版本均不变。任务体与自主环可见工具集新增两个只读笔记工具，属能力增量。
* 用户操作：升级后重启后端即可，无需改配置或迁移数据；原有笔记与回收站记录直接可用（旧记录若含不合规条目，恢复会被拒绝并提示，不自动删除）。
* 测试：`tests/unit/test_notes_store.py`（move/delete/restore 类型与扩展名边界、混合不合规目录、特殊文件、记录类型不匹配、搜索匹配/排序/上限/跳过不合规、回收站查看/清空/确认/部分失败/符号链接与损坏记录/长度上限）、`tests/unit/test_notes_tools.py`（新工具注册与权限：主对话可清空、任务体与自主环只读、清空被 block）、`tests/unit/test_tool_families.py`、`tests/agent/test_relay_tasks.py`（白名单/blocked 字面同步）、`tests/unit/test_daily_backup_secrets.py` 与 `tests/unit/test_joint_backup.py`（日常镜像与联合备份/恢复包含 `notes_trash`）。
* 未验证项：未跑 Docker 集成测试（`tests/integration/test_backup_restore.py` 等）；未改桌面端、安卓端与 HTTP 路由，前端测试未重跑。
* 变更内容（图库收尾：未整理筛选、搜索分页与相关度、服务端缩略图）：
  * `GET /knowledge/libraries/{id}/items` 新增 `unfiled` 布尔筛选（`unfiled=1` / `true`）：只返回不属于任何相册的条目，`next_cursor` 分页照常；与 `album_id` 同时传返回 400 `invalid_filter`（新增错误码）。`GET .../search` 同步接受 `unfiled`。
  * `GET /knowledge/libraries/{id}/search` 新增 `cursor` 请求与 `next_cursor`、`total` 响应（保留 `query/items/count`）；非法游标（含 base64 可解码但时间戳非法、相关度超出 1..5 或超长数字）按第一页降级（与列表同一口径），列表、最近删除与资料分页共用的游标也校验时间戳并归一化为 PostgreSQL 可接受的 ISO 形态（Python 接受的周日期、紧凑格式、逗号小数秒不会原样进 SQL）；`limit` 默认 20、上限 100 不变。列表/最近删除上限 200、搜索上限 100 时不再因哨兵被截回而丢失 `next_cursor`（`limit=200`/`100` 可继续翻页）。
  * 列表 `q=` 与搜索统一转义 LIKE 通配符：`%`、`_`、`\`、`!` 按字面匹配（`ESCAPE '!'`），搜索 `%` 不再命中全部、`IMG_2024` 的下划线不再通配。
  * 搜索结果按相关度排序：标题 > 标签 > 备注 > 画面描述 > 文件名，同分按 `created_at DESC, doc_id DESC`；`match` 与实际命中字段一致（仅文件名命中返回 `file`）。游标包含相关度、时间与条目 ID，翻页不重不漏。
  * `GET .../items/{doc_id}/thumbnail` 改为直接返回服务端切图后的图片字节（200，`Cache-Control: private, max-age=3600`，`X-Content-Type-Options: nosniff`），不再 302 到 `/assets/{ast_id}`；鉴权沿用全局 Bearer 中间件。最长边 480px、不放大、按 EXIF 方向校正（in_place 不复制整图）、JPEG 可 draft 降采样解码；不透明图输出 JPEG、透明图（含 RGBA/LA/调色板透明）输出 PNG，GIF/WebP 取首帧。单张超过 5000 万像素或触发 Pillow 解压炸弹警告/错误、损坏、不支持格式、SVG 或 Pillow 不可用时回退原图字节，不返回 5xx；SVG 回退与 `/assets` 一致按 `application/octet-stream` 返回（不内联 `image/svg+xml`）。切图并发上限 2。缓存位于数据根 `data/thumbnails/`（派生缓存，不进日常镜像、联合备份与部署前快照，`scripts/delivery.py snapshot` 整棵跳过），命中缓存刷新最近使用时间，默认总量上限 256 MiB、保留 30 天，写入时惰性清理过期条目与残留临时文件，超限时按最旧使用时间淘汰。
  * 依赖：`requirements.in` 新增 `Pillow>=10,<14`，`requirements.txt` 由 pip-compile 重新生成为 `pillow==13.0.0`。
  * 文档：`docs/api/openapi.json`、`docs/api/server-api.md` 已重新生成；`docs/features.md`、`docs/deployment.md` 已同步。
* 是否不兼容：否（行为有两点对旧客户端可见的差异）。均为图库端点的新增参数/响应键与行为升级；旧客户端不传新参数也不依赖 302 跳转，缩略图端点仍返回图片字节且需要同一访问令牌。差异：① 旧版桌面端详情预览走 thumbnail 端点，升级服务端后会拿到 480px 缩略图而非原图（新桌面端详情改取 `/assets/{ast_id}` 原图，建议同步升级桌面端）；旧版安卓端缩略图与详情都直接取 `/assets` 原图，不受影响。② 旧服务端遇到新客户端的 `unfiled` / `cursor` 等未知查询参数会按 FastAPI 默认忽略：未整理会退化为显示全部照片，搜索只返回首批且没有 `total`/`next_cursor`，不会报错，但需两端与服务端同步升级才能用到新行为。
* 用户操作：升级依赖（`pip install -r requirements.txt` 会安装 Pillow）并重启后端即可；`data/thumbnails/` 在首次请求缩略图时自动创建，可随时手动删除重建，无需迁移数据。桌面端与安卓端见对应端发布说明，建议同批升级。
* 测试：`tests/unit/test_knowledge_gallery_a9.py`（未整理筛选与互斥冲突、相关度排序、同分稳定、分页边界含 limit=200/搜索 100、空结果与命中字段、长 caption/无命中、非法时间戳与越界 rank 游标、LIKE 转义、匹配规格）、`tests/unit/test_knowledge_gallery_thumbnails.py`（缩放/不放大/透明 RGBA/调色板/LA/EXIF/无 EXIF 不复制/GIF 与 WebP 首帧颜色/超大像素/解压炸弹警告与错误/损坏/SVG octet-stream/缺 Pillow 回退、并发上限与同键原子写、缓存命中续期与淘汰、路径安全、asset_store_missing 503、鉴权/404/nosniff）、`tests/unit/test_knowledge_libraries_a9.py`（路由参数透传、invalid_filter 400、缩略图字节直出与鉴权/404/503）、`tests/unit/test_knowledge_files_pagination.py`（非法时间戳游标降级）、`tests/unit/test_delivery_secret_snapshot.py`（部署前快照排除 data/thumbnails）、`tests/integration/test_knowledge_libraries_pg.py`（真实 PostgreSQL 同分游标分页、LIKE 特殊字符、200/100 上限翻页、未整理与非法游标，Docker 集成）。

* 变更内容（AI 文档区「AI 的笔记」，服务端）：
  * 新增 AI 私有 Markdown 文档树：落盘 `data/notes/`，**文件系统即唯一权威**（不建索引、不写 PostgreSQL、不发事件）；回收站 `data/notes_trash/`（30 天）与原子写临时区 `data/notes_tmp/` 都在文档根之外。
  * AI 工具新增 7 个 `notes_*`：`notes_list` / `notes_read` / `notes_write`（`create|replace|append`）/ `notes_mkdir` / `notes_move` / `notes_delete`（目录需 `recursive`，子树 > 50 项要求分批）/ `notes_restore`。主对话可读可写；派发任务体与定时/自主执行环**只读**（`notes_list`/`notes_read`），接力任务同样只读。
  * 只允许 `.md`；允许中文与空格；拒绝点开头、Windows 保留名、`..`、绝对路径、盘符、UNC、符号链接与跨设备挂载点。路径一律按目录 fd 逐段 `openat + O_NOFOLLOW` 打开并校验 `st_dev`。
  * 上限（安全属性，写死不可配）：单次写入 32 KiB、单文件 256 KiB、总量 20 MiB、500 个文件、200 个目录、6 层、单段 60 字符、整路径 300 字符；UTF-8；原子写（`notes_tmp` + fsync + rename + 目录 fsync）；覆盖前把旧内容（≥ 8 KiB）快照进回收站；跨进程写锁有界非阻塞（预算 2 秒）。
  * 客户端只读接口新增两条：`GET /notes/tree`（整棵树 + 统计，空态 200 空树）、`GET /notes/file?path=`（元信息 + 正文，含 `sha256`）。**没有任何客户端写接口**（`POST/PUT/PATCH/DELETE` → 405）。
  * 新增错误码：`notes_unavailable`(503) / `notes_not_found`(404) / `notes_invalid_path`(400) / `notes_unsupported_type`(415) / `notes_too_large`(413)；OpenAPI 新增「笔记」域标签；`docs/api/openapi.json` 与 `docs/api/server-api.md` 已重新生成。
  * 备份：`scripts/backup.py` 的日常镜像源与 `src/storage/joint_backup.py` 的 `data_dirs/` 各追加 `notes`（不升备份格式版本；`notes_trash/` 的纳入见上方本轮条目）。
  * 系统提示只追加一句「你有自己的笔记区…用 notes_* 管理，只写 Markdown」，不注入目录树。
* 是否不兼容：否。全部是新增工具与新增只读端点；既有路由、事件形状、数据库结构零变化（无迁移）。任务体可见工具集新增两个只读笔记工具，属能力增量。`GET /notes/*` 在未装配笔记存储时返回 404（不注册），老部署不受影响。
* 用户操作：升级后重启后端即可；`data/notes/` 在 AI 第一次写笔记时自动创建，不写就一直是空态。客户端（桌面/安卓）的只读页面见对应端更新日志，本服务端改动不需要用户做任何配置。

* 变更内容（清理：飞书端下线 + 浏览器网页版残留移除）：
  * 飞书端整体下线：删除 `src/adapters/feishu/`（webhook 验签、消息转译、卡片渲染、`/new` 会话轮换、`FeishuAPI` 薄客户端），`src/main.py` 不再装配/启动飞书感官（`ASSISTANT_ENABLE_FEISHU`、`ASSISTANT_FEISHU_*` 全部失效并移除）；`configs/channel_capabilities.yaml` 删除 `feishu` 渠道行；`configs/event_registry.yaml` 中 `delivery` / `session_started` / `message` / `interactive_action` 的写者注释改为单一 web/terminal 口径（表结构与事件形状不变）。
  * kernel 删除只服务飞书的 `/continue` 摘要卡消费面（`_handle_command` / `_latest_summary_text`）；`command` 事件类型保留——`POST /chat` 的 `/ingest-status` 斜杠指令仍写该类型并经 WS `command` 帧回帧，未受影响的既有行为逐条不变。
  * 浏览器网页版残留移除：删除可选静态托管开关 `ASSISTANT_WEB_STATIC_DIR` 与 SPA 深链回退（`index.html` 兜底）、`/assets/{id}` 的 `dist/assets` 撞名回退、资源清单里的静态根项。服务端只保留 PC/安卓使用的 HTTP/WS 接口层、`/docs` `/redoc` `/openapi.json`（`ASSISTANT_WEB_DOCS=1` 开发态）与 `/healthz`。根路径唯一读面仍是持久品牌目录（`brand.json` 与 `<名字>-头像.png`，客户端头像/名称需要，缺口径不变），其余未命中路径一律 404 JSON，不回任何 HTML。
  * 桌面端：删除历史渠道徽章里的飞书分支，徽章样式变量改名（`--ch-feishu-*` → `--ch-voice-*`，语音标记观感不变）。
* 是否不兼容：是（仅对已下线能力的部署）——① `ASSISTANT_ENABLE_FEISHU=1`/`ASSISTANT_FEISHU_*` 不再被读取，飞书消息不再收发；② `ASSISTANT_WEB_STATIC_DIR` 不再被读取，原先靠后端同源分发前端目录的浏览器访问方式失效（本就不在支持范围）。API 路径、请求/响应字段、事件形状、数据库结构与鉴权语义零变化；桌面端与安卓端不受影响。`configs/channel_capabilities.yaml` 删除 `feishu` 行（渠道下线，不是键集变更：五键 schema 与值域不变）。
* 用户操作：升级后重启后端即可。若 `.env` 里还有 `ASSISTANT_ENABLE_FEISHU` / `ASSISTANT_FEISHU_*` / `ASSISTANT_WEB_STATIC_DIR`，可删除（留着也不会生效）；此前从飞书收到的旧消息仍按历史事件保留，不回填、不迁移。
* 测试：`tests/integration/test_brand_assets_fallback.py`（品牌公开文件投递、浏览器导航式请求一律 404 JSON、`ASSISTANT_WEB_STATIC_DIR` 设置后仍不托管页面）、`tests/unit/test_web_healthz.py`、`tests/unit/test_web_api_docs_toggle.py`、`tests/unit/test_companion_resource_manifest.py`、`tests/integration/test_brand_http.py`、`tests/integration/test_accounting_http.py`；`tests/unit/test_web_static_default_off.py` 与 `tests/integration/test_web_static_fallback.py` 随静态托管一并删除。
* 未验证项：桌面端未安装依赖（`npm ci` 未执行），本轮前端改动（删飞书徽章分支、CSS 变量改名）未跑 `typecheck`/`test`；真机飞书 webhook 已无处可验。

* 变更内容（知识库说明给 AI 看，服务端部分）：
  * 新增只读工具 `knowledge_libraries`（无参数）：只列 `ai_access=true` 的库，每库给出 `library_id`、名称、说明、类型、文档数与更新时间；说明为空显示「（未填写）」；整段输出 ≤800 字符，超出按「文档数多 → 更新时间新」截断并注明「（还有 N 个未显示）」；没有可读库时只回一句空结果，不透露未授权库的名称、数量或存在性。目录不进 system 段，只在模型调用本工具时返回。
  * `knowledge_search` 工具描述与 `src/kernel/context.py::SYSTEM_DIRECTIVES` 各补一句：不确定资料在哪个库时先用 `knowledge_libraries` 看目录、再用返回的库标识作为 `library_id` 检索；不指定库时在全部已授权库中查找。
  * 工具家族：`knowledge_libraries` 进 `src/tools/families.py::KNOWLEDGE_TOOL_NAMES`，主对话白名单与定时任务执行体白名单同时可见（仍只读；未授权库既不可列也不可搜）。
  * 权限默认值零改动：日记默认可读、图库默认关闭、新建库默认关闭，均为既有行为；目录只是同一授权面（`LibraryAccess`）的只读投影，未新增开关，也未改变任何既有 `ai_access` 判定。
  * `GET /knowledge/libraries` 复核：库实体面在时本来就返回 `description` 与 `ai_access`（桌面/安卓可直接读）；库实体面缺席（未装配 PG）的配置回退路径补 `description: ""`（只增键），客户端读说明不再拿到 `undefined`。
* 是否不兼容：否。新增一个只读工具（模型可见工具面扩大），HTTP 接口、事件形状、数据库结构与配置键均不变；`GET /knowledge/libraries` 只增一个键。
* 用户操作：升级后重启后端即可，无需改配置或迁移数据。AI 只能看到已开启 AI 访问的库及其填写的说明；想调整说明在「记忆 → 知识库」里改。
* 测试：`tests/unit/test_knowledge_catalog_tool.py`（工具注册、权限过滤、空说明、800 字符截断与剩余提示、无库空结果、后端缺席/异常降级、排序、检索结果仍带库名）、`tests/unit/test_tool_families.py`、`tests/agent/test_relay_tasks.py`（两个执行体白名单钉住新工具）。
* 未验证项：目录工具未加真实 PG 用例（单测全部用内存替身；`GET /knowledge/libraries` 的库实体面路径已有 PG 集成用例覆盖）；未改 `frontend/`、`mobile/`，两端按 `description` / `ai_access` 展示说明与 AI 状态的界面不在本轮范围。

* 变更内容（知识入口合并 + 删除不复活，A2）：
  * 唯一资料入口：`/knowledge/files*`（上传/列表/详情/删除）+ `POST /knowledge/files/{doc_id}/promote`（临时资料转长期，仍走确认流）。旧 `/files*` 四个路由只保留 410 `endpoint_gone` 声明；旧按库资料 `/knowledge/libraries/{id}/files*` 四个路由同样只保留 410（改用 `library_id` 查询参数）。两类旧路由都不读知识面、不写数据、不进 OpenAPI；下一个发布周期可删除声明变 404。
  * 身份统一：资料响应只用 `doc_id` + `library_id`；旧 `kb_id` 不再由资料入口返回（值相同）。列表保留 `limit/cursor/total/total_bytes/q/status`，游标键集分页与全量口径不变。
  * 内置库：`default`/`diary`/`gallery` 都是知识库。普通资料列表默认排除日记与图库；显式 `?library_id=` 才按库查；日记在资料面仍只读（上传/删除 403）。
  * 删除语义：删资料写 `knowledge_document_tombstones` 后硬删文档/切片/向量，并按引用计数物理清理原件；删库写库/文档墓碑后硬删文档、向量、库行与不再被引用的原件，返回 `mode:"hard"`、`restorable:false`。`POST /knowledge/libraries/{id}/restore` 固定 410 `endpoint_gone` 且不进 OpenAPI（恢复入口不存在）。
  * 不复活：自动集合写入（目录同步/重建）先查墓碑并跳过；列表/详情/检索/续读排除墓碑身份；备份包新增两张墓碑表，`verify_knowledge` 校验墓碑数量与“墓碑 + ready 文档”的复活嫌疑（必须为 0），否则恢复判失败。
  * 检索工具合并：`file_search` 工具名与按需激活槽下线，统一为 `knowledge_search(scope="files")`（可 `doc_id` 限定单文件）；`knowledge_search(scope="libraries")` 不变。
  * 迁移：`migrations/017_knowledge_tombstones.sql` 只新增两张表（文档墓碑、库墓碑），不改既有列，零回填。回退代码可保留两张表。
* 不兼容：
  * 旧 `/files*` 直接 410（不再有业务实现）；
  * 工具名 `file_search` 移除（旧提示词/旧白名单调用会走未知工具拒绝面）；
  * 删库由“软删可恢复”改为“硬删不可恢复”，restore 410。
* 用户操作：桌面端下一轮删除“恢复知识库”按钮并把删库确认文案改为不可恢复；桌面/安卓资料列表改用 `library_id` + 游标分页；无需手工迁移数据。历史遗留 `status='archived'` 库行不在本期自动清理。
* 测试：`tests/unit/test_knowledge_entry_merge.py`（唯一入口/410/promote 迁移/列表按库/隐藏日记/墓碑/自动写入跳过/备份对账）、`tests/unit/test_knowledge_libraries_a9.py`（硬删 + 原件清理 + restore 410）、`tests/unit/test_tool_families.py`（file_search 下线）、`tests/unit/test_web_route_snapshot.py`、`tests/integration/test_knowledge_libraries_pg.py`（PG 硬删与墓碑，设置 DSN 时运行）。

* 变更内容（形象导入自动识别 + AI 按名字调用，服务端部分）：
  * 新增 `src/companion/capabilities.py`：只读 JSON 面扫描 `*.model3.json` 的 `Motions`/`Expressions`/`Groups`/`HitAreas`，并读 motion3 的 `Meta.Duration`/`Meta.Loop`、exp3 的 `Parameters[{Id,Value,Blend}]`。稳定 id：表情 `exp:<Name>`（重名/空名回落 `exp:<文件名>`，再冲突 `-2`）、动作 `motion:<组名>:<索引>`（索引 = model3 数组下标）；VTS 导入继续用它自己的 `vts:<HotkeyID>`。给模型看的名字唯一化（作者 `Name` 优先 > 组名 + 1 起序号；重名追加「（2）」；≤24 字符；去控制字符；不编情绪语义）。路径复用 `avatar_store._safe_relative` 口径（绝对/`..` 逃逸/协议/反斜杠/空字节拒绝），引用缺失或逃逸只跳过该项并写 warning；单文件 ≤2MB 才解析（不读 `.moc3` 与贴图）；能力总数 ≤200、清单 JSON ≤256KB，超限从尾部截断并写 warning；同一目录两次扫描逐字节相同（幂等）。`Add`/`Multiply`/`Overwrite` 之外的表情混法（如 `Subtract`）`supported:false` 并写 warning。
  * 写入：`avatar_import.py` 的预设路径（内置日和）生成 manifest 后立即扫描并写入 `capabilities`（同时写 `source.scan = {generator:"live2d-scan/1", model_entry_sha256, scanned_at}`）；用户 ZIP 自带 `avatar.json` 时**只在 `capabilities` 缺席时补写**，作者手写清单原样保留、不覆盖。`vts_import.py` 保留现有 `vts:*` id，只追加 `source`/`duration_s`/`loop`/`params` 等新键，并对同名热键做唯一化（`兔牙（2）`）。
  * 加载：`avatar_store.py` 发现 manifest 没有 `capabilities` 时**在内存里补扫给 descriptor（不写盘）**；扫描失败只记 warning，不阻塞形象加载。旧 `avatar.json`（无能力清单）照常加载。
  * 工具：新增 `src/tools/avatar_tools.py` — `avatar_set_expression(name)`、`avatar_play_motion(name)`、`avatar_clear_expression()`。条件注册照截屏链形态（装配根 `main.py` 的 `_sync_avatar_tools`，形象切换/关闭/默认形象自动激活后经 `_notify_avatar_changed` 重注册）：当前激活形象没有对应 kind 且 `supported != false` 的能力 → 工具不注册（模型看不见）。执行时每次重读当前形象；名字精确匹配、kind 校验、`supported` 校验；服务端节流表情 ≥1000ms、动作 ≥400ms（超频返回可读拒绝）；无连接返回「当前没有能显示形象的桌面端」；未知名字返回可用列表；成功文案只说「已下发」，不承诺已渲染。
  * WS：新增下行帧 `avatar_action`（`ws_contract.py` 的 `FRAME_AVATAR_ACTION` + `AVATAR_ACTIONS` + 必填字段与 `frame_spec_errors` 校验）。字段 `type/session_id/request_id/avatar_id/action(expression_on|expression_off|clear_expressions|motion)/capability_id/fade_ms`；`expression*/motion` 必须带 `capability_id`、`clear_expressions` 不得带；帧里**不含任何文件路径**（客户端按 id 查自己的 descriptor）。发到该会话全部连接，`request_id` 只用于日志。模型本轮显式调用过形象工具 → flush 跳过关键词 `emotion` 帧（避免分类器覆盖模型选择），`done` 照发。
* 契约文档：`docs/design/ws-protocol.md`（新增 §2.8 `avatar_action`、§4.1 插叙帧、§7 去重键、§9.1 桌面端消费清单、§10 v2 变更行）、`docs/features.md`（形象能力说明）。
* 测试：`tests/companion/test_capabilities_scan.py`（表情/动作/重名/空名/Subtract/路径逃逸与缺失/无 Expressions/超限/超大文件/幂等/名字清洗）、`tests/companion/test_vts_import.py`（新键追加、老 id 不变、同名唯一化）、`tests/companion/test_avatar_import.py`（用户 ZIP 补写、作者清单不覆盖）、`tests/companion/test_avatar_store.py`（内存补扫不写盘、扫描失败不阻塞、作者清单信任）、`tests/unit/test_avatar_tools.py`（注册/白名单/kind/supported/节流/无连接/重读）、`tests/unit/test_ws_contract_frames.py`（黄金帧/必填/无文件路径）、`tests/integration/test_ws_frame_protocol.py`（广播/无连接/跳 emotion/不跨轮）、`tests/integration/test_companion_avatars_http.py`（切换通知与坏钩子不炸端点）、`tests/characterization/test_companion_no_avatar_tools.py`（无形象无能力旧路径等价）。
* 是否不兼容：**否（全部为加法）**。① `avatar.json` 只追加 `capabilities` 与 `source.scan` 键，必填键与校验不变，旧形象照常加载；② WS 新增 `avatar_action` 帧，旧客户端按未知帧忽略；③ 不新增 T0 事件、不改 `event_registry`、不改 `channel_capabilities`/`provider_registry`；④ `emotions`/`emotion_map`/`action_map` 旧键保留，用户手写映射继续生效；⑤ 数据库零迁移。唯一行为变化是「模型显式调用形象工具的那一轮不再发 `emotion` 帧」。
* 用户操作：无需操作。升级后打开设置页切换到一个有表情/动作的形象即可让 AI 按名字使用；不想让 AI 动形象就关闭虚拟形象（工具随能力一起注销）。桌面端需按 `docs/design/ws-protocol.md` §9.1 接 `avatar_action` 帧与 40 秒表情 TTL 才能看到画面变化（本轮未改 `frontend/`、`mobile/`）。
* 未验证项：桌面端/安卓端帧消费与 40 秒 TTL 未实现（本轮范围外）；未连接真实 Live2D 模型包实测扫描结果（只用合成数据与官方样例结构）；`rescan` 端点、`client_hello`、VRM 渲染、手工改名、动作音效、六族情绪映射按范围明确不做。

* 变更内容（渠道显示名 + 厂商预设）：渠道内部标识仍是 `providers.<name>` 的 `name`（创建后不可改，继续承担配置键、密钥键 `runtime:providers/<name>`、模型 ref、`roles`/`default_provider`、健康状态键、向量空间身份与 URL 路径）；新增可选 `display_name`（支持中文、可改、可空=回落 `name`、**可重名**——重名由前端标题旁用 id 消歧）。`GET /config/providers` 行追加 `id`/`display_name`（`name` 保留为兼容别名）；`PUT /config/providers/{name}` 接受 `display_name` 且只写该键——不触发热载、不清健康状态、不动模型绑定与向量空间；报体带不同的 `name`/`id` → 400「渠道 ID 不可修改」。`POST /config/providers` 接受可选 `display_name`，旧客户端只传 `name/base_url/api_key` 仍可用。出厂 `configs/models.yaml` 为 `openai`/`dashscope` 追加 `display_name`（纯附加键）。
* 新增 `GET /config/channel-presets` 与 tracked 数据层 `configs/channel_presets.yaml`：七条预设**平铺**在同一 `presets` 数组，顺序即展示顺序——Kimi API、Kimi Code、DeepSeek API、Qwen API、Qwen Coding、GLM API、GLM Coding（**自定义卡由前端固定排第一**，不在接口内）。每条只保留事实字段 `id`/`label`/`vendor`/`base_url`/`auth`/`model_list{strategy, endpoint, models, confirmed}`：是否套餐只凭 `label`（「… API」= 按量，「… Code / Coding」= 套餐）区分，UI 只显示 `label` 与 `base_url`；**不设** `plans` 子数组与 `note`/`docs_url`/`level`/`recommended`/`warning`/`terms_url` 等说明或推荐式字段，套餐与按量 API 同等展示、不默认选中。模型列表接口只在官方文档明确时给 `endpoint`（Kimi `/v1/models`、DeepSeek `/models`）；Qwen、GLM 及三条套餐为 `endpoint: null` + `confirmed: false`——不猜接口。预设零密钥。
* 契约文档：`docs/api/openapi.json`、`docs/api/server-api.md`（新增端点与行形态说明）、`docs/design/api-inventory.md`（路由清单）、`docs/configuration.md`（`display_name` 与预设数据层）。
* 是否不兼容：**否**。全部为加法字段/端点；`name` 语义不变，密钥键、模型 ref、角色绑定、健康键与向量空间身份零变化，数据库零迁移。旧配置（无 `display_name`）读取时显示名自动回落 id。
* 用户操作：无需操作。想改渠道显示名可在设置页编辑；现有英文名渠道继续显示原 id，直到用户主动改名（桌面端改造清单见本轮交付报告）。
* 未验证项：四家厂商真实端点未联网复验（离线实现，地址按 2026-12-20 官方文档）；PostgreSQL/向量空间未实测（本变更不碰该路径）。桌面端已同步消费本契约（显示名、扁平预设卡、候选模型）；安卓端未改（本轮无需改动）。

* 变更内容（可追踪请求编号 + 500 统一 JSON + 401 标准头）：
  * 新增 `src/adapters/web/request_id.py` 与 `routers/middleware.py` 的 `_request_id_guard`（挂在认证外层）：每个 HTTP 接口响应带 `X-Request-ID`（CORS 预检由中间件短路，不带业务编号）。客户端传入合法编号（8–64 字符，仅 `[A-Za-z0-9._-]`）即沿用，否则服务端生成 `req_<32 位小写十六进制>`；非法值被替换且不写日志（防换行/控制字符/超长注入）。编号写入 scope state、ContextVar 与 loguru 上下文，并发请求各持一份。
  * 错误体新增 `request_id`，与响应头 `X-Request-ID` 恒同值；未捕获异常仍由全局 handler 统一为 JSON 500 `internal_error`（堆栈日志绑定同一编号），不再有非 JSON 或无编号的内部错误。SPA 404 重写替换响应时重新补头与体内编号。
  * 401 统一补 `WWW-Authenticate: Bearer`（RFC 6750），错误体保持统一信封；WS 4401 不变。
  * CORS 的 `allow_headers` 增加 `X-Request-ID`，并 `expose_headers` 暴露该头，浏览器/WebView 可读；预检由 CORS 中间件短路，自身不带业务编号。
  * 契约：`openapi_contract.py` 的 `ErrorResponse` 增加 `request_id` 属性，接口说明补充请求编号与 401 头；`docs/api/openapi.json`、`docs/api/server-api.md` 已重新生成。
  * 测试：新增 `tests/unit/test_web_request_id.py`（500 头体一致且日志绑定、合法编号沿用、非法编号替换、401 带头、并发不串号、生成编号唯一）；`tests/unit/test_web_error_contract.py` 统一断言错误体编号与响应头一致；CORS 预检测试补 `x-request-id`。
* 契约文档：`docs/design/api-contract-audit.md`（§0.2 落地状态、P1-5/P1-6 关闭）、`docs/design/web-adapters.md`（中间件顺序与模块图）、`docs/api/openapi.json`、`docs/api/server-api.md`。
* 是否不兼容：**否（加法变更）**。① 成功响应只多一个 `X-Request-ID` 头；② 错误体多一个 `request_id` 键，`error`/`detail` 语义不变；③ 401 多一个标准响应头。数据库零迁移，事件流、路径与成功响应体不变。
* 用户操作：无需操作。排障时用响应头/错误体的 `request_id` 在 `logs/app.jsonl` 里检索同号日志（`grep '"request_id": "<编号>"' logs/app.jsonl`）。
* 两端展示请求编号的改造清单（本轮未改 frontend/mobile）：
  * 桌面端：`frontend/src/api/client.ts` 的成功/失败分支读取 `response.headers.get('x-request-id')`，失败时优先用 `body.request_id`；`ApiError` 增加 `requestId` 字段；错误提示条/设置页连接诊断展示「请求编号」并提供复制；`frontend/src/api/client.ts` 每次请求可生成并带 `X-Request-ID`（可选，便于跨端关联）。
  * 安卓端：`mobile/src/api/client.ts` 同步读取响应头与 `body.request_id`，`ApiError` 增加 `requestId`；错误 Toast/诊断页展示并支持长按复制；连接设置页显示最近一次请求编号；可选在请求前生成编号并带 `X-Request-ID`。两端都应在日志上报（若有）中携带该编号。

* 变更内容（WS 实时消息契约统一）：新增 `docs/design/ws-protocol.md` 作为两条 WS（`/stream/{sid}`、`/stream/{sid}/audio`）的唯一帧契约——16 个下行数据帧 + 壳控制帧 `capture_request`、上行控制帧、字段/必填/示例、发射顺序（`chunk* → audio* → [tool_result] → [citations] → [emotion] → done → run_state`）、去重键、断线重连（首连前有界缓冲、曾连过不重放）、错误与关闭码、未知帧处理。新增 `src/adapters/web/ws_contract.py`：帧类型/必填字段/确认终态/关闭码常量与 `frame_spec_errors` 出站帧校验，适配器与 `_asr_uplink` 全部改为从它引用。
  * 确认回执修完整：`confirm_result` 增加 `status=unknown`（提案不存在/服务重启后提交）与「无跃迁提交补发回执」（重复确认返回原终态）；`POST /chat` 的 `interactive_action` 响应体新增 `confirm: {proposal_id,status,message}`（与 WS 帧同源），WS 恰好断线时点确认也能看到结果；执行器抛错不再返回 500，改回 202 + `confirm.status=failed`。
  * 失效确认不再折进对话环：显式 `proposal_id` 配对不上时按「已消费、未执行」处理（此前 `consumed=false` 会入信箱让模型当作普通交互回答）；普通按钮 value 不受影响。
  * `tool_call` 明确不是契约帧（服务端从不发）；下行收到二进制帧由「未捕获异常断连」改为 `close(1003)`；未知/畸形下行文本帧继续忽略且保持连接。
  * 测试：`tests/unit/test_ws_contract_frames.py`（黄金帧列表/必填字段/非法状态/`tool_call` 判违规）与 `tests/integration/test_ws_frame_protocol.py`（流式、工具资产、引用+表情顺序、确认成功/拒绝/超时/失败/重复/未知、首连回放与重连不回放、未知与畸形帧、上行 1003）。
* 契约文档：`docs/design/ws-protocol.md`（新增，含两端改造清单）、`docs/design/api-inventory.md`（WS 行指向契约）、`docs/design/api-contract-audit.md`（P1-4 落地状态）。
* 是否不兼容：**客户端可感知但无需迁移**。① `POST /chat` 的 `interactive_action` 响应新增 `confirm` 键（增量）；② 失效提案提交从「入对话环」改为「消费并回 unknown」，依赖旧行为（期望 AI 对失效确认作答）的客户端会看到行为变化；③ `confirm_result.status` 新增取值 `unknown`，客户端未知帧规则须忽略而非收尾；④ 下行二进制帧由异常断连改为 1003。数据库零迁移，事件流与既有成功响应不变。
* 用户操作：无需操作。三端同版本升级即可：桌面端与安卓端已按 `ws-protocol.md` §9 完成改造（删 `tool_call` 死解析、接 `confirm_result` 五终态、确认卡按 HTTP 响应 `confirm` 收口），确认结果由服务端回执决定，不再乐观置「已确认」。
* 未验证项：`cargo`、Gradle（`assembleDebug`）、真机与真实 PG 未跑；`tests/unit/test_tools_registry_access_gate.py::test_a_symlink_loop…` 在基线与本轮均因本机文件系统 symlink-loop 行为失败（与本变更无关）。

* 变更内容（统一 HTTP 错误契约，第一批）：新增 `src/adapters/web/errors.py` 作为服务端错误码与错误响应的唯一装配点。全部 HTTP 错误（参数校验、鉴权失败、业务错误、未捕获异常、SPA/健康探针 404）统一为 `{"error": "<稳定错误码>", "detail": "<给用户看的中文提示>"}`：`error` 恒为可枚举 ASCII 码（`ERROR_SPECS`，当前 121 个），`detail` 恒为一句中文；个别端点保留附加键（`field`/`reason`/`current_revision`/`roles`/`error_kind` 等）。旧端点原先放在 `error` 里的中文自由文本全部迁到 `detail`，`error` 改为稳定码；客户端已认识的码（`unauthorized`/`token_not_configured`/`model_not_configured`/`provider_admin_disabled`/`speech_admin_disabled` 等）原样保留。FastAPI 默认体不再外泄：422 变为 `validation_error` + 中文字段提示，404/405 变为 `not_found`/`method_not_allowed`，未捕获异常由全局 handler 记堆栈后回 500 `internal_error`（不再 text/plain）；`scripts/web_proxy.py` 的上游不可达 502 也补 `detail`。`POST /chat` 的 `model_not_configured` 保留 `code` 兼容别名与 `reason`/`setup_status`；结构化入库失败保留 `error_kind` 一个周期。
* 变更内容（静态接口说明书）：新增 `src/adapters/web/openapi_contract.py` 补全 OpenAPI 元信息——标题、版本、说明、中文域标签、`bearerAuth`（HTTP Bearer）安全方案，并给每个 operation 声明 401/500（有请求体补 422、有路径参数补 404）统一 `ErrorResponse` 引用；`ErrorResponse.error` 的 enum 即错误码注册表。新增 `scripts/generate_openapi.py` 生成受版本控制的 `docs/api/openapi.json` 与中文 `docs/api/server-api.md`（按域接口表 + 错误码表），`--check` 做「代码 ↔ 文档」一致性闸；CI backend job 已加入该步。运行时 `/docs`、`/redoc`、`/openapi.json` 仍出厂关闭（`ASSISTANT_WEB_DOCS=1` 才打开）。
* 契约文档：`docs/design/api-contract-audit.md`（P1-1/P1-2 落地状态、证据与未做项）、`docs/api/openapi.json`、`docs/api/server-api.md`。
* 是否不兼容：**是（仅错误响应体；路径、成功响应、事件流与数据库零变化，无迁移）**。① `error` 语义从「可能是一句中文」变为「稳定错误码」，中文进 `detail`；桌面端 `frontend/src/api/client.ts` 的 `readErrorBody` 已优先读 `detail`，用户看到的提示不变，但 `frontend/src/stores/companion.ts` 用 `error.message.includes('companion_disabled')` 判断永久关闭，升级后会失效，需改读 `error.body?.error`（下一轮客户端改造）；安卓端 `mobile/src/api/client.ts` 的 `readErrorDetail` 优先读 `error`，会把码当正文显示，需改为优先 `detail`、`code` 单独取 `error`。② 422 的 body 从 `{"detail":[...]}` 变为统一信封；未捕获异常从 text/plain 变为 JSON。③ 依赖「错误体里 `detail` 不存在」或「`error` 是中文」的脚本需要调整。
* 用户操作：无需操作，升级后错误提示更明确。开发者改接口后运行 `python scripts/generate_openapi.py` 并提交 `docs/api/` 两份产物；CI 用 `python scripts/generate_openapi.py --check` 拦截文档漂移。
* 变更内容（内置形象「日和」可见性修正）：已有自定义形象或 `active_skin` 已设置时，不再跳过默认形象下载；服务端仍下载并注册 `avatars/hiyori`，`GET /companion/avatars` 会列出（新增 `default_avatar_id`），设置页可预览/切换。用户当前选择只阻止“自动切换”，不阻止下载。下载成功原因区分 `downloaded_active_exists`（用户已有当前形象）、`downloaded_other_avatar_present`（已有其它形象未选中）、`downloaded_not_activated_manual_restore`（用户恢复后不替其切换）、`downloaded_activated`（全新安装自动激活）。修复用户删除内置形象后静默复活：删除成功写 `removed_by_user` 持久墓碑，重启/`ensure` 不再下载，列表与资源清单立即消失；只有显式 `retry`（恢复默认形象）才清除墓碑并重新下载，成功后不自动切换。删除当前使用中的形象仍返回 `409 avatar_in_use` 并附带中文说明，不自动切换、不改状态、不删文件；新增 `POST /companion/avatars/deactivate` 关闭虚拟形象（清空 `active_skin`，不删目录），关闭后该形象可删除，聊天/语音不受影响。默认形象下载失败不影响当前形象与聊天，状态卡显示失败/重试。
* 契约文档：`docs/design/default-avatar-download.md` 增补“已有形象仍下载、删除墓碑、关闭后删除、客户端列表/资源同步”；路由清单同步 `docs/design/api-inventory.md`。
* 是否不兼容：否。`GET /companion/avatars` 只新增 `default_avatar_id` 键；新增 `deactivate` 端点；删除活动形象的 409 行为保持并补充 `detail`。数据库零迁移。
* 用户操作：已有形象用户首次启动也会后台下载日和作为可选项；不想下载可点跳过。删除日和需先切换或关闭虚拟形象；删除后不会自动复活，可在状态卡点「恢复默认形象」重新下载。

* 变更内容（首次安装允许空模型/空密钥，0.11.0）：
  * 删除「缺对话模型/缺向量模型就拒绝启动」的硬失败：空 `.env`、空 `models` 配置下服务照常启动并完成数据库迁移。缺对话模型时装配根使用显式未配置占位（`UnconfiguredChatClient`，调用即抛 `ModelNotConfiguredError`，不伪造模型能力）；缺向量模型时装配根返回 `None`，知识库与记忆检索自动只走关键词腿。
  * 新增只读 `GET /config/setup-status`（需鉴权，空配置也可调用）：返回 `ready`、`missing`、`items`、`required_missing`、`config`、`checked_at`；每项含 `role/label/required/optional/state/code/reason/provider/model/fix`，只出现渠道名、模型名与环境变量名，不返回密钥值。必需项为对话模型与向量模型，重排与图片理解为 `optional`。数据源不可用时 `ready=null`（未知），不冒充缺失。字段与错误码见 `docs/design/setup-status.md`，路由已登记进 `docs/design/api-inventory.md`。
  * `POST /chat` 在对话模型缺失时返回 503 `{"error":"model_not_configured","code":"model_not_configured","reason":…,"setup_status":"/config/setup-status"}`，在消息落账前拒绝，不吐堆栈；斜杠命令与 `interactive_action` 不受影响。配置补齐后经既有热载换入真实客户端，无需重启。
  * 检索状态显式标注降级：`GET /recall/status` 的 `conversation_index` 增加 `embedding_configured` / `vector_search` / `embedding_reason`；知识检索状态同样增加 `embedding_configured` / `vector_search` / `embedding_reason`。关键词腿始终可用。
  * `python -m src.common.config_lifecycle init --all`：一次生成缺席的 `.env`（0600）、有模板的覆盖层、soul 模板与数据根身份标记；只补缺、永不覆盖、幂等，`--dry-run` 不写盘。新增 `configs/models.local.yaml.example`（只保留需要用户填值的渠道与用途层，不要求复制全量 tracked 默认）。
  * 新装默认统一运行根（数据/配置/日志/密钥同一目录）位于代码目录外：dev 新装用平台目录（`$XDG_DATA_HOME/MyAIAssistant`、`~/Library/Application Support/MyAIAssistant`、`%LOCALAPPDATA%\MyAIAssistant`），仓库根存在 `.runtime/`（已 gitignore）时优先使用；旧部署检测到既有 `data/`、`logs/`、根 `.env` 时保持原路径、不迁移（`configs/*.local.yaml` 不再单独作为判据，仅在统一运行根尚不存在时作为预置旧配置兜底）；prod 仍要求显式路径。启动进程不会创建 `.env` 或模型配置。
  * 修复首次安装运行根翻转（独立验收 P1）：缺省统一运行根此前只影响 `paths.local_config_dir()`，各配置家族仍按「覆盖层是否显式指定」回落到代码目录 `configs/`，导致默认形象激活把 `companion.local.yaml` 写进代码目录；该文件又触发旧部署判定，运行中 `runtime_dir()` 变为 `None`，模型绑定写运行根、装载器读仓库根，`PUT /config/roles/*` 报热重载失败、重启后配置像丢失。现在：①`local_config_explicit()` 把已解析的统一运行根（含缺省平台目录/仓库 `.runtime`）视为外置覆盖层根，所有覆盖层读写统一落运行根；②`legacy_layout_present()` 只认 `data/`、`logs/`、根 `.env`，不再被应用新建的 `configs/*.local.yaml` 触发；③已存在的统一运行根优先于仓库覆盖层，旧版本误写也不会再抢走路径。`init --all` 后 `config_lifecycle check` 现在能看到运行根覆盖层并显示 `local` 层。
  * 测试隔离：`tests/conftest.py` 固定 `ASSISTANT_PROFILE=test` 与临时四项路径，占位覆盖层与本机 `*.local.yaml` 不再影响测试。
* 契约文档：`docs/design/setup-status.md`（新增）、`docs/design/api-inventory.md`（`/config/setup-status`）、`docs/design/web-adapters.md`（装配注入）、`docs/configuration.md`、`docs/getting-started.md`、`docs/deployment.md`。
* 是否不兼容：**不兼容点仅限依赖「缺模型时进程拒绝启动」的运维脚本/探针**——现在进程会正常起来但聊天返回 503，请改查 `/config/setup-status` 或 `/healthz`。旧部署路径、数据库结构、既有接口字段、鉴权语义与事件流均无破坏性变化；`init --all` 只在文件缺席时创建。
* 用户操作：老部署直接升级，无需迁移数据；新装先运行 `python -m src.common.config_lifecycle init --all`，再在设置页或 `configs/models.local.yaml` 绑定对话/向量模型并填写密钥。Docker 可继续用仓库根 `.env`（compose 传入容器），或把 `.env` 放进运行卷 `/runtime/.env`。
* 变更内容（灵魂演化失败日志补全，`src/soul/refine.py`）：`extraction_failed` 不再只有短码——失败警告行带可独立定位的字段：单元标识（`unit=diary` + 日记文件名/版本/过渡 id/`unit_attempt`，或 `unit=event` + 批内消息数/首条事件 id）、阶段（`stage=call` / `call_timeout` / `parse` / `review_call` / `review_parse` / `plan_map` / `preview` / `submit` / `precheck`）、异常类型、渠道错误码（`error_code`）、`http_status`、上游错误码（`provider_code`）、上游请求 id（`upstream_request_id`）、`provider`/`model`、`elapsed_ms`、`calls`、返回长度 `chars` 与 JSON 解析错误位置；异常链经 `logger.opt(exception=…)` 落堆栈（此前 `extraction_failed` 只记录异常类名或 `unparsable`，且没有 `exc_info`）。日记领取失败、回看失败同样补上异常堆栈与错误码。
* 脱敏：日志不写日记/对话正文与模型原文（解析失败只记长度与解析器错误位置），上游 message 过密钥形串脱敏（`sk-…`、`Bearer …` → `***`）；结构性错误的 detail 剥离 `text`/`rewrite`/`paragraph`/`reason` 等内容键。
* 未覆盖（仍是日志缺口）：`finish_reason` 不在 `LLMClient.chat` 流式契约里（`StreamChunk` 只带 `delta`/`call`），提炼层拿不到，无法区分「max_tokens 截断」与「模型输出散文」；失败仍不写 `llm_calls.jsonl` 遥测（该 sink 只有 kernel 与主动性编排写入），`/monitor/llm` 的 `by_role` 看不到 `soul_refine`。
* 契约文档：无变更（日志字段不是接口契约）。
* 是否不兼容：否。只改日志内容，`soul_consumption` 账本、`refine_runtime.json` 与所有接口不变。
* 用户操作：无需操作。排查时看 `logs/app.jsonl`（`rotation="7 day"`、`retention="30 day"`，日志根由 `ASSISTANT_LOG_DIR` 决定，缺省为进程 CWD 下 `logs/`）。

* 变更内容（部署暴露面收口，只保留 API）：
  * 默认不托管网页：`ASSISTANT_WEB_STATIC_DIR` 未设置时静态目录为空（此前缺省自动挂载 `<仓库>/frontend/dist`）；需要后端同源分发已构建前端目录时必须显式配置。未挂载时不再有任何 SPA 回退，未知路径统一回 404 JSON。
  * 接口文档面默认关闭：`/docs`、`/redoc`、`/openapi.json` 三条路由出厂不注册（新增开发开关 `ASSISTANT_WEB_DOCS=1` 才追加；打开后仍要求 Bearer token，不再享受静态面免鉴权）。`docs_url`/`redoc_url`/`openapi_url` 均为 `None` 时 FastAPI 不会生成对应路由。
  * 新增 `GET /healthz`：只回 `{"status":"ok"}`，不查 PostgreSQL、不调模型、不读配置、不要求 token，但仅回环客户端可达（非回环一律 404，不宣告存在）。`compose.yaml` 的 healthcheck 从 `GET /monitor/storage` 换成 `/healthz`，容器健康不再依赖令牌与存储可用性。
  * 自部署反代 `scripts/web_proxy.py` 改为全量透传：删除 `API_PREFIXES` 仅转发清单与「静态优先」分支，任何路径原样转发后端；请求/响应头（含 `Authorization`、`X-Client-Version`、`Content-Disposition`、`Cache-Control`、`Range` 等）除逐跳头外一律保留；客户端自带的 `Forwarded` / `X-Forwarded-*` / `X-Real-IP` 不透传（后端信任本机来源的转发头，透传等于允许伪造「我来自本机」），代理也不臆造；响应体流式转发（无 `Content-Length` 时按 chunked 重新编码）；WebSocket 任意路径按原始字节隧道。代理不再实现 CORS、也不再终止 OPTIONS 预检（交给后端 CORSMiddleware），避免两套白名单漂移；此前漏登记的 `/diary`、`/accounting`、`/version` 由此自动恢复。新增 `ASSISTANT_PROXY_TIMEOUT`（缺省 120s，语义为流式响应下相邻数据块的最大间隔）；上游不可达回 `502 {"error":"bad_gateway"}`（此前是直接断连）。
  * `scripts/delivery.py doctor --frontend` 不再把「`frontend/dist` 未构建」当告警：服务端不托管静态面，产物只与客户端打包有关。
* 契约文档：`docs/design/api-inventory.md`（文档面与 `/healthz` 说明）、`docs/design/observability.md`（前缀清单同步条款作废）。
* 是否不兼容：对**直接依赖「后端会发网页」的部署**是不兼容变更——升级后访问 `http://<后端>/` 会得到 404 JSON；如果此前用浏览器打开后端地址当作临时网页版，需要改用桌面端/安卓端，或显式设置 `ASSISTANT_WEB_STATIC_DIR`。自动化脚本若抓取 `/openapi.json` 需临时设 `ASSISTANT_WEB_DOCS=1`。API 路径、请求/响应字段、鉴权语义与事件流零变化；第一方客户端不受影响。
* 用户操作：常规升级无需操作。若确实需要后端托管前端产物，在 `.env` 写 `ASSISTANT_WEB_STATIC_DIR=/path/to/dist`；若需要接口文档排查，临时写 `ASSISTANT_WEB_DOCS=1` 并在排查后移除。容器部署执行 `docker compose up -d --build` 后健康检查会自动改用 `/healthz`。
* 变更内容（重排改为标准 Rerank 协议，**不兼容**）：检索重排不再用聊天模型打分，改为专用重排模型 + 标准 Rerank 协议。
  * 新增 `src/llm/rerank.py`（`RerankClient`）：`POST {base_url}{path}`，请求体 `{model, query, documents[], top_n}`；路径按协议缺省（`cohere` → `/v1/rerank`，`tei` → `/rerank`）可经 `retrieval.rerank_path` 覆盖；鉴权 `bearer`（缺省）/ 自定义头（`rerank_auth: header` + `rerank_auth_header`）/ `none`。回包解析 `{"results":[{"index","relevance_score"}]}` 并兼容 TEI 裸数组 `[{"index","score"}]`；`index` 为上游 **0-based**，归一后映射到内部候选（避免整体错位一位），按分数降序、上游未返回的候选按融合序垫后。
  * `role=rerank` 只接受模型库里分类为「重排」的模型；未绑定 / 协议未配置 / 分类不符 = **不做重排**（`GET /config/rerank` 的 `state=unconfigured` 并给出 `reason`），**不再回退 task_runner/chat**，也不再发 `/chat/completions`（`make_client(config, "rerank")` 直接拒绝）。`ROLE_FALLBACKS["rerank"]` 由 `task_runner` 改为 `None`。
  * `configs/memory.yaml retrieval:` 新增 `rerank_protocol`（`""` 未配置 / `cohere` / `tei`）、`rerank_path`、`rerank_auth`、`rerank_auth_header`；保留 `rerank` 开关（用户可关闭 → `state=off`）、`rerank_candidates`（同时是请求体 `top_n` 的来源）、`rerank_oversample`、`rerank_timeout`。全部新键缺省 = 未配置（向后兼容，不会偷偷启用聊天模型）。
  * `configs/provider_registry.yaml` 追加两条重排协议条目（`rerank_cohere_family`：`rerank-*` / `jina-reranker-*` / `bge-reranker-*` / `gte-rerank*`；`rerank_tei_family`），协议值域追加 `rerank_cohere` / `rerank_tei`，并把 `rerank` 从 `tiers.chat` 拆到新的 `tiers.rerank`；重排条目的 `base_url_shape` 必须为 `null`（不参与端点对表，避免把聊天请求误判为协议未覆盖）。`channel_capabilities` 未改键集。
  * 错误与状态外显：非 2xx、鉴权失败、回包不合协议（`invalid_upstream_response` / `rerank_empty_result` / `rerank_index_invalid` / `rerank_score_invalid`）、超时（`rerank_timeout`）都进 `GET /config/rerank`（`state` / `reason` / `error` / `retry_at` / `cooldown_seconds` / `available`）与 `GET /config/capabilities` 的 `retrieval` 段；失败后进入 60 秒短冷却（到点自动重试，`PUT /config/roles/rerank` 或 provider 热载后立即清冷却），**不再**按 `model_not_found` 等到次日零点，用户不会「无感」锁死。
  * 设置接口：`PUT /config/roles/rerank` 拒绝分类不是「重排」的模型（400，报文点名当前分类并说明怎么改）；`GET /config/roles` 增加加法字段 `availability`（`{rerank: {state, model, protocol, reason, error, retry_at}}`）。
  * `configs/models.yaml`：`roles.rerank` 缺省缺席（不回退），注释改为「必须是重排类模型」；`budgets.roles.rerank` 移除（重排不走 chat/completions，没有 `max_tokens`；超时归 `retrieval.rerank_timeout`，旧文件里残留该键不读不报错）。
  * 契约文档：`docs/design/knowledge-libraries-architecture.md` 新增「重排契约（标准 Rerank 协议）」小节；`docs/configuration.md` 补重排配置说明。
* 是否不兼容：**是（配置语义）**。此前把 `roles.rerank` 绑成聊天模型、依赖回退 `task_runner`/`chat` 的环境，升级后**不会**再有任何 LLM 打分精排：检索直接走融合序，`GET /config/rerank` 显示 `state=unconfigured`、`reason=wrong_category`（或 `unbound` / `protocol_unconfigured`）。HTTP 路径、方法、既有响应键（`enabled` / `model` / `state`）不变，只增键；`/config/roles` 也只增 `availability`。`knowledge.yaml` / 逐库 `retrieval.rerank` 开关语义不变。
* 用户操作：① 在「设置 → 模型设置 → 模型库」把要用的重排模型分类改为「重排」（拉取清单里含 `rerank/reranker` 的名字会自动预填该分类）；② 在「用途配置 → 重排」绑定该模型；③ 若渠道是自建 TEI 或非标准路径，在 `configs/memory.yaml` 写 `retrieval.rerank_protocol: tei`（或 `rerank_path` / `rerank_auth`），然后 `python -m src.common.config_lifecycle check`；④ 打开 `GET /config/rerank` 确认 `state=enabled`、`protocol` 符合预期。不想用重排的用户把 `retrieval.rerank` 设为 `false`（或设置页关掉开关）即可，状态显示 `off`。
* 变更内容（向量空间构建，迁移 `016_embedding_space_pause.sql`）：embedding 单批请求改为**有限重试**——每批最多 3 次尝试（1 次首发 + 2 次重试），超时/网络/限流/5xx 短退避（0.25s 起、封顶 2s），用尽即失败，不再有任何无界重试；回包校验失败（条数/维度/空向量）一次都不重试。参考 OpenAI SDK 默认 2 次重试、LangChain `max_retries=2`。
* 变更内容（向量空间构建）：渠道级失败（超时/鉴权/限流/5xx/额度/模型不存在）用尽重试后，构建作业落 `failed` 且 `error` 写成分类原因（如 `upstream_timeout（上游超时）`），新增 `error_code` 列存分类码；同时把该空间+模型写入新表 `vector_space_pauses`（**持久化，重启不丢**）标记为「已暂停」，之后 `POST /knowledge/embeddings/spaces`、`.../jobs/{job_id}/retry`、`.../spaces/{space_id}/switch` 一律 400 `embedding_paused`，构建线程每批前复查、立即停手；启动补嵌、上传钩子、逐库重建经检索器暂停闸跳过——暂停期间**不会在后台继续请求上游**。
* 变更内容（新增端点）：`POST /knowledge/embeddings/spaces/{space_id}/probe`（旧路径 `POST /memory/embedding/spaces/{space_id}/probe` 为 deprecated 别名）——手动「检测」：对模型发一条最小 embedding 请求，成功解除暂停（响应 `resumed=true`）、失败保持暂停并更新原因与 `last_probe_at`/`last_probe_ok`。检测失败是结果（200 + `ok=false` + `reason`），不是服务端故障。
* 变更内容（构建并发语义）：同一空间同一时刻只有一个构建作业。同参数重复点击「开始构建」= 幂等返回既有作业（不再 400 `job_running`）；批大小等参数变了 = 旧作业落新状态 `canceled`（`error_code=canceled_by_new_build`），新作业用新批大小从已完成进度继续（按 chunk 差集，已入库片段不重复嵌入）。被取代的旧线程只跑完当前这一批（HTTP 请求不可中断），不再发下一批、也不再改写空间状态。
* 变更内容（默认值）：embedding 批大小出厂默认 **64 → 1**（`src/llm/embedding.py`、`src/retrieval/config.py`、`configs/memory.yaml`、`src/recall/indexer.py`、`src/knowledge/retrieve_pg.py` 兜底、迁移 016 的列默认值）。空间身份不含批大小，已有空间与向量不受影响。
* 契约文档：`docs/design/knowledge-libraries-architecture.md` §1.5 记录三个构建字段含义、暂停/检测/并发语义与新错误码；`docs/design/api-inventory.md` 增加 probe 路由。界面文案与「检测」按钮由前端另排，本次服务端能力已可用。
* 是否不兼容：**是（对客户端可感知，但不需要数据迁移）**。① 默认批大小 64 → 1：构建请求数变多、单次等待变短，结果不变；② 构建并发从「一律 400 `job_running`」改为「同参数幂等 / 改参数取代」，依赖旧错误码做分支的客户端需要改读返回的作业状态；③ `vector_space_jobs.status` 新增 `canceled`，作业响应新增 `error_code`、`pause` 键，空间清单每项新增 `pause` 键（均为增量键，旧客户端可忽略）；④ 新增 400 `embedding_paused`。升级时自动执行 016 迁移（只加一列、放宽一条 CHECK、把列默认值改 1、建一张暂停表），既有作业/空间/向量数据不变，暂停表初始为空。
* 用户操作：无需操作。若确实想沿用旧吞吐，可在 `configs/memory.local.yaml` 写 `retrieval.embedding_batch_size: 64`（需自行承担大包卡死时单次等待更久）；被暂停的向量空间在设置页点「检测」通过后即可继续构建。
* 变更内容（初始形象后台下载，服务端部分）：新增 `configs/companion.yaml` 的 `default_avatar` 子块（`enabled`/`id`/`display_name`/`version`/`download_url`/`size_bytes`/`sha256`/`archive_root`/`model_entry`/`license`/`license_url`/`author`/`source_url`）与四个幂等端点：`GET /companion/default-avatar/status`、`POST /companion/default-avatar/ensure`、`POST /companion/default-avatar/skip`、`POST /companion/default-avatar/retry`。服务端在后台把 Live2D 官方样例 ZIP 流式下载到 `avatars/` 下的隐藏临时目录，校验 HTTPS、声明大小与 SHA-256 后**复用既有 `import_avatar_zip`** 做结构校验并原子发布 `avatars/<id>`；下载中/失败/取消都不出现半成品形象。官方包有两个顶层目录且没有 `avatar.json`，仅内置默认形象通过 `archive_root=hiyori_free` + `model_entry=runtime/hiyori_free_t08.model3.json` 选定单一根并生成 `avatar.json`；用户手动上传的严格校验规则不变。状态模型含 `status(idle|downloading|ready|failed|skipped)`、进度、`attempts`、`next_retry_at`、`error{code,message}`、`reason`、`skipped`、`auto_activated`。失败按 30s 起、24h 上限、带抖动的指数退避自动重试，连续失败 6 次后停止自动重试（只能手动 retry 或 skip）；状态与跳过标记持久化在 `<data_root>/state/default_avatar.json`，服务重启后恢复（`downloading` 残留按 `interrupted` 失败恢复）。`avatars/` 非空或 `active_skin` 非空时跳过并记录原因；同 id 目录已存在视为 `ready` 且永不覆盖；下载期间用户启用别的形象时允许下载完成但绝不自动切换；只有全新安装（零形象、未选择过、从未自动激活）才自动激活一次。发布后向形象目录写 `LICENSE.txt`/`SOURCE.txt`（含 Live2D 要求版权声明），并为内置默认形象生成含 `license`/`author`/`source_url` 的 `avatar.json`。模型文件/压缩包不进入仓库。
* 默认下载源：`https://cubism.live2d.com/sample-data/bin/hiyori/hiyori_zh-Hans.zip`（官方静态直链，实测 HTTP 200、无重定向、`application/zip`、46,203,600 字节、SHA-256 `598ca2e9aeae2ec3d40fd7fdc7a1a66989aa621c34ffabbc4f6dfee14577a7bf`）。官方更新同一 URL 内容时校验会安全失败并停在 `failed`，不会覆盖已有形象。
* 契约文档：`docs/design/default-avatar-download.md`（条款事实、直链与包结构、配置、状态模型、错误码、退避、持久化、不覆盖与许可）；路由清单同步 `docs/design/api-inventory.md`。
* 是否不兼容：否。只新增配置子块与端点；不改既有 `/companion/avatars`、`/companion/config` 与数据库结构，零迁移。出厂 `default_avatar.enabled=true`，首次启动会后台下载约 46 MB。
* 用户操作：无需操作。首次启动后台下载，不阻塞使用；离线/失败自动退避重试，客户端可展示进度、手动重试或跳过；已有任意形象/已选形象时直接跳过，不下载不覆盖。使用日和样例数据需遵守 Live2D 条款（含署名与禁止再分发模型本体）；界面署名/首次同意提示属于客户端范围，本次未实现。

* 变更内容（UI3）：`GET /knowledge/files` 与 `GET /knowledge/libraries/{id}/files` 的 `Document` 增量返回 `updated_at`（最近一次入库版本的时间；没有版本行时回退 `created_at`，都没有 = `null`）。只增键，既有键字面值不变；不新增端点、不改表结构、零迁移。桌面记忆页的「更新时间」列据此显示，连旧服务端时降级为「—」。
* 契约文档：`docs/design/knowledge-api.md` §2.1 记录该增量键与语义。
* 是否不兼容：否。
* 用户操作：无需操作。

* 变更内容（修复）：`src/knowledge/__init__.py` 补导出 `load_library_plans`（实现仍在 `src/knowledge/config.py`，包面只转出、保持单一来源）。此前 `src/main.py` 用包面引用 `knowledge_unit.load_library_plans`，启动时知识库实体面装配抛 AttributeError，A9a 端点整体按 503 缺席——表现是电脑端图库/知识库页面打不开、安卓图库页 unavailable。补导出后 `GET /knowledge/libraries/gallery/items` 等实体面端点恢复正常；没有用 try/except 吞掉装配错误。
* 是否不兼容：否。只加一个包级导出。
* 用户操作：无需操作；升级后图库/知识库页面直接恢复。

* 变更内容（UI2）：新增 `GET /history/search?q=&limit=&session_id=` —— 全局历史关键词查找。数据源与 `GET /history` 同一条内存时间线（`_global_timeline_messages()`），**不新增数据库表、不新增索引、零写入**；大小写不敏感的内容子串匹配，覆盖全部历史。响应 `{items, total}`，每条命中带 `event_id`（跳转锚点）、`ts`、`session_id`、`role`、`excerpt`（命中处前 40 / 后 120 字符窗口）与前后各至多 2 条 `message_view`（`before` 更旧、`after` 更新，均按时间升序）。`q` 缺席/仅空白/超 200 字符 → 400；`limit` 非数字 → 400、缺省 20、上限 50 钳制；`session_id` 空串 → 400；无命中 → 200 + 空 `items`。
* 变更内容（UI2）：`GET /history` 增加三个纯增量字段——请求参数 `anchor`（以该 `event_id` 为页最新端返回 `limit` 条，供「搜索 → 跳到对应消息」定位；锚点不在作用域内 → 404）、响应 `total`（作用域内 message 总数，供侧栏「总消息数」）、响应 `has_newer`（本页之上是否还有更新消息）。`messages` 条目字段集与既有语义不变，旧客户端忽略即可。
* 契约文档：`docs/design/conversation-history.md` 第 6 节由「预留」改为已实现契约（请求/响应/错误码/客户端约定），第 2.5 节记录 `anchor`/`total`/`has_newer`。
* 是否不兼容：否。新增端点与增量字段；不新增事件类型、不写库、不改既有字段含义。旧客户端不受影响；新客户端连旧服务端时搜索入口会收到 404 并提示「服务端不支持」，历史与聊天照常。
* 用户操作：无需操作。

* 变更内容：
  * 内部重构（无接口变化）：知识域单一写入管线——`knowledge_documents` / `knowledge_document_versions` / `knowledge_chunks` / `knowledge_chunk_vectors` 四张表的 DML 收口到 `src/knowledge/writes.py`（`KnowledgeWrites`），上传（`/knowledge/files`）、会话/摄取集合投影与日记索引共用同一条写入路径，日记不再直接持有知识表 SQL。
  * 内部重构（无接口变化）：知识文档权威面从 `src/storage/pg_knowledge.py` 迁到 `src/knowledge/documents.py`（类名 `PGKnowledgeStore` 与行为不变），知识资料存储归知识域负责人。
  * 内部重构（无接口变化）：切断 `src/storage` 对上层领域的反向依赖——会话读模型映射改为 `PgEventStore(..., message_view=...)` 端口注入（装配根注入 `projections.conversations.message_view`）；备份恢复的知识域对账改为 `verify_restored(..., knowledge_check=...)` 端口注入（`scripts/restore.py` 注入 `knowledge.backup_check.verify_knowledge`）。storage 不再 import `knowledge` / `projections` / `diary`（含函数内局部导入），并由单测分层守卫防回归。
  * 知识资料入口合并（契约见 `docs/design/knowledge-api.md`）：`/knowledge/files` 为主路径；`GET /knowledge/files` 新增 `?library_id=` 过滤，且**不再返回内置日记库**（`library_id='diary'`）的资料——日记只在日记页查看与操作；非法库标识返回 400。
  * 日记库在资料面只读：`POST /knowledge/files` 指定 `library_id=diary`、`DELETE /knowledge/files/{doc_id}` 命中日记文档时返回 403 `library_readonly`。此前可从「知识资料」列表删掉日记索引，随后被夜间对账重建（“删了又回来”）。
  * `/files` 旧入口保留为 deprecated 薄适配层：`POST /files`、`GET /files/{kb_id}` 响应**增量**返回 `doc_id` 与 `library_id`（`kb_id` 与 `doc_id` 同值），旧键 `kb_id`/`mode` 不变；`POST /files/{kb_id}/promote` 语义不变。
  * 检索工具合并：`knowledge_search` 新增 `scope`（`libraries` 默认，行为不变；`files` 检索已入库大文件）与 `doc_id`（限定单个大文件）参数；`file_search` 保留同名工具与按需注册时机，收敛为其兼容别名，输出文案不变。
  * 桌面端「记忆 → 知识资料」新增按库过滤下拉（`knowledge/files?library_id=`），列表不再出现日记条目；展示字段（名称、库、状态、chunk 数）不变。
  * `GET /version` 增加 `min_pc_version` / `min_android_version`（空串 = 不限制）；缺省值在 `src/version.py` 声明，可用 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 覆盖。门槛只声明不强制，服务端不拒绝低版本客户端。
  * 服务端接收并记录请求头 `X-Client-Version` / `X-Client-Platform`（只进日志上下文，不参与认证或版本裁决）。
  * 高危操作确认闭环：确认流登记提案后向发起会话推送 WebSocket `confirm_request` 帧（`id` / `question` / `options`，与桌面端确认卡既有解析面一致），客户端经 `POST /chat` 的 `interactive_action` 回传确认或拒绝；确认后执行、拒绝/超时零执行，重复确认幂等无效。确认终态另推增量帧 `confirm_result`。`POST /chat` 的交互响应体新增 `consumed` 键。
  * `GET /assets/{ast_id}` 在保留 `Authorization: Bearer` 的同时，允许该读路径用 `?token=` 查询参数认证（桌面端 `<img>` / `<a>` 无法附加请求头）；其余端点仍只认请求头。
  * 接口盘点：`GET /sessions`、`DELETE /sessions/{sid}` 在单窗口产品下保留为内部/运维接口（客户端不使用，不承诺稳定）；`POST /files`、`GET /files/{kb_id}`、`DELETE /files/{kb_id}` 在 OpenAPI 标记 `deprecated`（客户端改走 `/knowledge/*`），`POST /files/{kb_id}/promote` 仍是会话临时件转长期的唯一入口，未废弃；`/config/capabilities`、`/memory/sensitive/*` 为内部管理/诊断面（客户端不调用），`/accounting/meta` 为安卓端账本在用的客户端接口。
  * 会话历史收口（契约见 `docs/design/conversation-history.md`）：`GET /history` 成为唯一历史主路径，新增可选 `session_id`（会话作用域过滤，取代客户端对 `GET /history/{sid}` 的调用）与 `before`（不透明游标，取上页 `next_before`）；响应新增 `next_before`（仅 `has_more=true` 时给出）。`before_ts`/`before_id`/`oldest_ts`/`oldest_id` 保留为兼容窗口字段，行为不变。
  * 旧会话接口退场标记：`GET /history/{session_id}`、`GET /sessions`、`DELETE /sessions/{session_id}` 在 OpenAPI 标记 `deprecated`，保留至少一个发布周期；`GET /sessions`、`DELETE /sessions/{sid}` 仍是内部/运维面（第一方客户端无调用）。桌面端删除无入口的 `/history/:sessionId` 路由与 `HistoryView.vue`；两端会话快照改走 `GET /history?session_id=`。
  * 临时资料生命周期明确（无接口变化）：显式结束会话（内部 `DELETE /sessions/{sid}`）→ `session_ended` → `kb_drop` 删除会话知识集合与待注入态；服务重启保留 PG 会话集合，进程内存待注入态丢失且不重建；客户端切换服务器不清理旧服务器数据。未新增用户可见的删除行为。
  * 内部重构（无接口变化）：web 适配器按域拆分——`src/adapters/web/__init__.py` 的路由注册面搬到 `src/adapters/web/routers/*`（chat / history / config / knowledge / diary / accounting / media / mcp / model_config / system / monitor / companion / middleware），`WebAdapter._register_routes()` 按固定顺序委托；路径、方法、handler 名、鉴权、CORS 白名单与 OpenAPI 契约逐条不变。模块图与装配说明见 `docs/design/web-adapters.md`，逐条路由清单见 `docs/design/api-inventory.md`。
  * 内部重构（无接口变化）：装配根收口——删除 web 适配器里经 `kernel/assembly` 的运行时自装路径（缺省知识面 `_build_default_kb`、MCP 活动桥 `_resolve_mcp`、`__getattr__` 懒构造 `soul_operations`），改由 `main` 显式注入；依赖缺席时对应端点族仍按原样声明式 503（`/files`、`/mcp/*`、`/soul*`）。新增路由快照测试 `tests/unit/test_web_route_snapshot.py` 守护拆分前后的方法/路径/handler/顺序一致。
  * 内部重构（无接口变化）：kernel 分层——`src/kernel/kernel.py` 只保留对话轮与工具环；任务执行环拆到 `src/kernel/task_ring.py`、后台任务结果交付拆到 `src/kernel/delivery.py`、提醒/周报消费拆到 `src/kernel/proactive_ring.py`、渠道渲染/锚点/回执拆到 `src/kernel/channel_sink.py`。主动消息只剩一个出口 `ProactivePublisher.publish()`（直通提醒、任务执行环、主动性编排共用），不再由 kernel 直接落账。事件顺序、工具配对、幂等键（`(intention_ref, fire_at)`）、回执锚点与“未完成”标记行为不变，由 `tests/characterization/test_kernel_event_sequence.py` 冻结、`tests/unit/test_kernel_layers.py` 分层单测守护；分层与装配图见 `docs/design/kernel-layers.md`。
  * 内部重构（无接口变化）：时钟拆分——原先同一个心跳承担的「到期提醒声明 / 周日 20:00 复盘声明 / 03:33 夜间摄取 / 灵魂演化 / 对话原文索引同步」拆成五个独立驱动（`src/adapters/clock/reminders.py`、`review.py`、`nightly.py`、`soul.py`、`recall.py`），`Clock` 只做组合与生命周期（每个驱动一个命名任务、独立日志字段 `clock.reminders` / `clock.review` / `clock.nightly` / `clock.soul` / `clock.recall`）。触发时刻（30–60s 心跳判定窗、周日 20:00、03:33、每小时、每轮一次）、幂等键、补偿与失败重试行为与拆分前一致；一个驱动失败或变慢不再影响其他（夜间摄取不再拖住提醒扫描）。日记索引 worker 与主动性编排继续用各自既有循环，没有新增第二套。循环职责/幂等/补偿对照表见 `docs/design/schedulers.md`。
  * 工具家族统一（接口无变化，模型可见工具范围变化）：知识工具名收口到单一来源 `src/tools/families.py`（`knowledge_search` / `knowledge_read`），主对话白名单与定时任务执行体白名单都从它取，删除按执行体各写一份的知识工具名。定时任务执行体（`exec_mode=llm`）的白名单改为「基础只读 + 知识家族」，因此定时任务里的模型现在也能调用 `knowledge_search` / `knowledge_read`——**仍为只读**，后端按库授权过滤（未授权库检索不到），没有新增写权限或确认流。`file_search` 保留为 `knowledge_search(scope="files")` 的兼容别名，工具名与按需注册时机（大文件入库触发）不变，继续只在任务执行体保留；主对话仍只用 `knowledge_search(scope=files)`，不提供该别名。工具 × 执行体对照表见 `docs/design/schedulers.md`。
  * 观测入口合并（接口只增不减）：桌面端「观测看板」与「设置 → 后台监测」合并为单一入口「设置 → 监测」，页面只保留后端真实提供的数据区块，「定时任务最近运行」并入；原 `/observability` 路由重定向到 `/settings/monitor`，侧栏「观测看板」退场。服务端 `monitor/*` 只读端点与响应形状不变。信息架构与覆盖表见 `docs/design/observability.md`。
  * `/memory/*` 命名收口（旧路径保留一个发布周期）：对话原文索引改用规范路径 `GET /recall/status`（响应形状不变，仍只报 `conversation_index`，数据源缺席 = 键缺席）；知识向量空间改用 `GET/POST /knowledge/embeddings/spaces`、`GET /knowledge/embeddings/jobs/{job_id}`、`POST /knowledge/embeddings/spaces/{space_id}/switch`、`POST /knowledge/embeddings/jobs/{job_id}/retry`。旧路径 `GET /memory/status`、`/memory/embedding/*` 保留为同一实现的薄适配，并在 OpenAPI 标记 `deprecated`；鉴权、错误码与 503 声明式缺席行为不变。
  * 半成品端点处置（无接口变化）：`/memory/sensitive/*` 保留为**内部诊断/运维面**（产品未决定是否给用户入口，本轮不新增入口、不发明删除行为，`POST /memory/sensitive/erase` 继续始终 409 `hard_delete_unavailable`）；`/config/capabilities`、`/config/capabilities/probe` 同样标记为内部诊断。清单与原因见 `docs/design/observability.md` §4。
  * 自部署反代前缀同步：`scripts/web_proxy.py` 的 `API_PREFIXES` 与 `src/adapters/web/__init__.py` 的 `_API_FIRST_SEGMENTS` 加入 `/recall`，避免 `/recall/status` 被当成静态页面回 `index.html`。
  * AI 自主性改进（A8，接口契约与数据库结构不变，模型可见工具范围变化）：主对话白名单新增意图五件（`intention_create/update/complete/cancel/list`）、只读文件两件（`read_file`/`list_files`）与预算延期（`request_tool_extension`）。today/week 意图创建、更新与完成直接落账；month/year 创建与任何取消仍在工具内部走既有确认流（未确认零落账）。只读文件继续受物理白名单根 + 库授权 allow-list 约束（失败关闭），未新增写文件能力；写入、联网搜索、MCP、`claude_code` 与批量任务仍必须 `dispatch_task`。契约见 `docs/design/autonomy.md`。
  * 主动消息回流（A8，无接口变化）：主动消息仍只落 `session_id=None` 的系统级会话；新增 `ProactiveInbox` 让下一轮用户会话在 system 段只读看到最近一条主动消息（每个会话对同一条只注入一次，进程内记忆；重启后首次用户轮懒扫描一次事件流）。不新增会话结构、不复制消息事件、不改历史与回执。
  * 知识零点击召回（A8，可配置、默认关闭）：`configs/memory.yaml` 新增 `retrieval.auto_recall`（默认 `false`）与 `retrieval.auto_recall_k`（默认 `3`）。开启后，用户未显式选库的轮会用当前消息对**已授权库**做小 k 检索；未授权库永不检索，授权记录缺席/损坏按空集合处理；检索失败降级为不注入。关闭时行为与今天完全一致。
  * 工具预算自适应（A8，模型可见行为变化）：主对话基础预算仍为 8 次；新增 `request_tool_extension`，模型在理由充分时每轮最多申请一次，本轮预算 +4。固定工具上限兜底文案只作为延期后仍超限的最后兜底。定时任务执行环不提供该工具，预算单位与上限不变。
  * 中档资料摘要用模型（A8，可配置、默认关闭）：`configs/knowledge.yaml` 新增 `knowledge.summary_model`（默认 `false`）。开启后，中档资料上传仍按规则摘要立即返回，随后由 `compress` 角色（缺席按既有回退链）后台生成摘要替换待注入态；失败/超时/空结果自动保留规则摘要，不阻塞上传、不改入库数据。
  * 知识库实体化（A9a，迁移 `015_knowledge_libraries.sql`，契约见 `docs/design/knowledge-gallery.md`）：新增 `knowledge_libraries`（库元信息唯一权威）、`knowledge_index_jobs`（逐库索引作业）、`knowledge_gallery_items` / `_albums` / `_tags` / `_item_tags`（图库条目侧表、相册、标签），并给 `knowledge_documents` 加 `modality`（默认 `text`）。内置库 `default` / `diary` / `gallery` 种子化；既有文档里出现过的 `library_id` 自动回填库行（名称暂取库标识，可改名）。只增不改：既有列语义、既有索引与既有端点行为不动；`storage/joint_backup.py` 的备份表清单同步覆盖五张新表。
  * 库 CRUD 与逐库索引（接口新增）：`POST/GET/PATCH/DELETE /knowledge/libraries[/{id}]`、`POST /knowledge/libraries/{id}/restore`、`GET .../index`、`POST .../index/rebuild`、`GET .../index/jobs/{job_id}`。内置库不可删除（403 `library_builtin_protected`），类型不可改；`diary` 只读；改类型要求库内为空（409 `library_type_change_requires_rebuild`）；`expected_revision` 乐观锁冲突返回 409 带 `current_revision`。删库先**软删除**（`status='archived'`，文档、切片、向量与原件全部保留，可恢复；不物理删原件），恢复不自动打开 AI 访问。契约与待确认点见 `docs/design/knowledge-gallery.md` §4.1/§8。
  * 按库文件与图库条目（接口新增）：`GET/POST /knowledge/libraries/{id}/files`、`GET/DELETE .../files/{doc_id}`（分页游标 `limit/cursor`、`status`/`q` 过滤，仅作用于该库）；`GET/POST .../items`、`POST .../images`、`GET/PATCH/DELETE .../items/{doc_id}`、`POST .../items/batch`、`GET .../items/{doc_id}/thumbnail`、`GET .../search`、`GET .../storage`、相册与标签 CRUD、`GET .../trash`、`POST .../trash/{doc_id}/restore`、`DELETE .../trash`。图片入库复用既有资产目录与「画面描述 + 文本索引」链路：原件只存 `asset_id` 引用（不复制字节），条目额外保留宽高、备注、相册、标签与来源；一张图只属于一个相册（删相册只把图放回「未整理」），标签多对多。删除照片进「最近删除」保留 30 天，可恢复；到期（`GET .../trash` 惰性清理）或清空才真删文档/切片/向量，原件按引用计数移交资产 trash。图库文本检索覆盖备注、标签、画面描述与标题/文件名，不做以图搜图。
  * 图库 AI 访问默认关闭：内置 `gallery` 进入授权目录（`GET /knowledge/access` 多一行，`PUT /knowledge/access/gallery` 可开），但首次初始化也不授权，用户显式打开前模型检索不到图库。上传/管理不受 `ai_access` 限制。
  * 逐库索引状态与重建：`GET .../index` 一次聚合给出 `state ∈ empty|ready|partial|indexing|error`、documents/chunks/vectors/missing_vectors 与最近作业；`POST .../index/rebuild` 支持 `missing`（补嵌）与 `full`（先清该库向量再重嵌），**只作用于该库**，其他库向量计数不变（有集成用例守护）。
  * 音视频上传硬拦截（新增错误码，行为变化）：新库端点与旧 `/files`、`/knowledge/files` 在解析前判定音视频，统一返回 415 `unsupported_media` 与文案「暂不支持音视频，请先转成文字或图片」。此前 `.mp4`/`.mp3` 之类会被解析器降级成乱码文本静默入库（错误数据），现在零入库。
  * 图库拒收文本、文本库拒收图片：`POST /knowledge/libraries/gallery/files` → 400 `library_type_mismatch`；`POST /knowledge/files?library_id=gallery` → 400 `library_type_mismatch`。图库条目也不出现在 `GET /knowledge/files` 普通资料列表（服务端查询层过滤，与日记同一规则）。
  * `GET /knowledge/libraries` 响应只增键：新增 `name`/`description`/`type`/`type_label`/`builtin`/`source_kind`/`status`/`created_at`/`updated_at`/`revision`/`embedding`（恒「跟随全局」，`inherited: true`），原有 `retrieval`/`generation`/`ai_access`/`default_library_id`/`count` 逐字不变；新增 `?include=index`（默认不附带索引聚合，避免每次列表做逐库统计）与 `?include_archived=1`。
  * 本阶段未做（明确留到 A9b）：库 CRUD 的事件落账（`knowledge_library_created` 等 6 行）需要装配根的异步 writer 与哈希链，本轮不改 `event_registry.yaml`，避免留下没有生产者的死契约；缩略图只给预览地址（302 → `/assets/{ast_id}`），不做服务端切图（依赖清单里没有图像库）。
* 是否不兼容：否。A9a 的库/图库端点全部是新增；`GET /knowledge/libraries` 只增键；`GET /knowledge/access` 目录多出内置 `gallery`（`ai_access=false`）属增量，旧客户端不识别也不会误开。新增的 415 `unsupported_media`（音视频）与 400 `library_type_mismatch`（图库拒收文本 / 资料库拒收图片）只作用于此前会产生错误数据或乱码的请求，属修正。旧客户端不传 `X-Client-*` 头、不解析新帧时行为不变；旧客户端继续使用 `GET /history/{sid}` / `before_ts` / `oldest_ts`、`GET /memory/status`、`/memory/embedding/*` 也照常工作。知识资料列表不再包含日记条目、日记库在资料面改为 403 属修正（此前会产生“删了又回来”的错误数据），日记原文与索引不受影响。注意：新客户端 + 旧服务端时 `session_id` / `before` 会被旧服务端忽略、`/recall/status` 与 `/knowledge/embeddings/*` 会 404（记忆页降级为“状态不可用”、向量空间卡报不可用），跨大版本升级请先升级服务端再升级客户端。定时任务执行体的模型可见工具新增两个只读知识工具（见上），接口形状不变；A8 主对话新增直调工具与预算延期只改变模型可调用的工具范围，不改变任何 HTTP 接口或事件形状。
* 用户操作：升级后重启后端即可，迁移 015 自动执行（只增表/列，旧数据无损）。图库 AI 访问默认关闭：需要 AI 检索图库时在「记忆 → 知识库」显式开启，或调用 `PUT /knowledge/access/gallery`。库删除为软删除（可恢复），恢复后 AI 访问仍保持关闭，需要时再次开启。如需声明客户端最低版本，在 `.env` 中设置 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 后重启后端。

* 变更内容：CORS 预检补齐 `PATCH`（`allow_methods` 增加 `PATCH`，其余动词、来源白名单与自定义头不变）。A9a 的库/图库条目编辑与相册/标签改名走 `PATCH`，此前桌面端与安卓端的保存会在浏览器/WebView 预检阶段被拦下；新增 `tests/unit/test_web_cors_preflight.py` 锁定客户端实际使用的动词（含 `PATCH`）与 `X-Client-*` 头，来源白名单之外的预检仍被拒。
* 是否不兼容：否。只放宽预检允许动词，未新增/修改端点，未放宽来源白名单与鉴权。
* 用户操作：无需操作。更新服务端后，桌面「图库条目编辑」与安卓「保存备注/相册/标签」直接恢复。

* 变更内容（知识资料列表分页，第二批）：`GET /knowledge/files` 改为**键集游标分页**，取消「一次返回全库」的旧形态（不留两套）。
  * 新增查询参数：`limit`（缺省 50，收口 1..200；`0`/负数按 1，超上限按 200；非整数 → 422 `validation_error`）、`cursor`（上一页 `next_cursor` 原样回传，不透明；空/无法解码 → 按第一页降级，不报 5xx）、`q`（文件名/失败原因模糊搜索）、`status`（状态精确过滤）；既有 `library_id` 精确过滤不变，缺省仍为「全部可展示库」并在查询层排除日记与图库。
  * 响应只增键：保留 `documents`（当前页）与 `count`（当前页条数），新增 `total`（过滤后**全库**条数，与 `limit`/`cursor` 无关）、`total_bytes`（过滤后**全库原件字节合计**，与 `total` 同一条聚合查询、同一组过滤；空库 0）、`limit`（实际生效页大小）、`next_cursor`（`null` = 最后一页）。
  * 「知识资料占用」改由服务端汇总：`total_bytes` 就是两端原先「对全量列表累加 `size`」的数字（`size` 列为 NOT NULL，逐条求和口径一致），按库/搜索/状态筛选时即筛选后的合计；客户端只需 `GET /knowledge/files?limit=1`（或复用列表响应）读该字段，不再为算占用而拉全库，也不会因分页变成「不可用」或偏小。按库筛选时该值自动是该库总字节（桌面资料表按库筛选可直接用）。
  * 实现：`src/knowledge/documents.py` 的 `page_documents` 成为列表读面唯一实现（`_filters` 让列表、计数与字节合计共用同一组 WHERE；`_aggregate_rows` 一条 SQL 同时出 `count(*)` 与 `SUM(size)`），`/knowledge/libraries/{id}/files` 同步获得 `total`/`total_bytes`/`limit` 增量键；`src/adapters/web/routers/knowledge.py` 的列表路由改调分页，不再调用 `list_documents` 全量读。
  * 键集翻页（`(created_at, doc_id) < 上一页末尾`）在新增/删除后不重复、不跳项；翻页期间新入库的条目不出现在本次后续页，刷新即可见。
* 契约文档：`docs/design/knowledge-api.md` §2.1/§2.1.1/§3/§6/§7 更新分页与字节合计契约；`docs/api/openapi.json`、`docs/api/server-api.md` 由 `scripts/generate_openapi.py` 重新生成（新增四个查询参数）。
* 是否不兼容：**是（仅列表返回量语义）**。不传 `limit` 时也只返回前 50 条，必须按 `next_cursor` 翻页；只读 `documents`/`count` 的旧客户端不会报错但只看到第一页，且本地对已加载数据的搜索/统计不再覆盖全库。桌面端 `frontend/src/views/settings/KnowledgeFilesTable.vue`（全量拉取 + 本地筛选/截断/失败计数）、`frontend/src/views/MemoryView.vue`（用全量列表累加原件字节）、安卓端 `mobile/src/views/MemoryView.vue`（同样的全量拉取与字节累加）需在下一轮按 `limit`/`cursor`/`total`/`q` 改造；其中「知识资料占用」改为读 `total_bytes` 即可，不需要服务端再补统计接口。`total`/`total_bytes`/`limit`/`next_cursor` 都是增量键，响应键只增不改；上传、详情、删除、事件流与数据库结构零变化，无迁移。
* 用户操作：升级后端后，资料很多（>50 份）的用户在未升级的客户端里只能看到前 50 条、占用数字也只按第一页显示；升级客户端后恢复正常翻页，占用数字与服务端全库合计一致。无需迁移数据或改配置。

## 0.10.0

* 变更内容：首次发布。后端采用 PostgreSQL/pgvector 存储与本地分类资产目录，提供 HTTP/WebSocket 接口、对话原文回忆、知识库、日记与灵魂演化等能力；提供只读版本查询接口 `GET /version`。
* 是否不兼容：否（首个版本）。
* 用户操作：按[快速开始](../getting-started.md)初始化 `.env` 与模型配置后启动即可。
