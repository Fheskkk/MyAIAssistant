# 部署与备份

## 生产运行目录

生产部署建议使用专用克隆，把数据、日志、覆盖层与 `.env` 放在代码仓库之外。支持两种配置方式：

1. **简单统一目录（推荐）**：在服务进程环境中设置 `ASSISTANT_PROFILE=prod` 和 `ASSISTANT_RUNTIME_DIR=/path/to/assistant-runtime`。程序使用其中的 `.env`、`configs/`、`data/`、`logs/`，无需逐项配置四个路径。该变量决定 `.env` 的位置，应写在 systemd `Environment=` 或容器环境等进程级配置中，不能只写在它所定位的 `.env` 内。
2. **高级分离目录**：分别显式设置 `ASSISTANT_DATA_DIR`、`ASSISTANT_LOG_DIR`、`ASSISTANT_LOCAL_CONFIG_DIR`、`ASSISTANT_ENV_FILE`，并保持各组件互不嵌套。

无论哪种方式，都应以**实际运行后端的用户**初始化并授权整个运行目录，例如：

```bash
sudo mkdir -p /path/to/assistant-runtime
sudo chown -R assistant:assistant /path/to/assistant-runtime
sudo -u assistant python -m src.common.config_lifecycle init --all --dry-run
sudo -u assistant python -m src.common.config_lifecycle init --all
sudo -u assistant python -m src.common.config_lifecycle check
```

`init --all` 只补缺、永不覆盖：缺席的 `.env`（0600）、有模板的覆盖层（含
`models.local.yaml`）、soul 模板与数据根身份标记一次生成；重复执行幂等。密钥可
先留空——服务允许空配置启动，`GET /config/setup-status` 会说明缺哪些模型。

### 旧部署不迁移

升级到 0.11.0 不会改变已有部署的路径：

- 仓库里已有 `data/`、`logs/` 或根 `.env` 时，继续使用原有的仓库内位置；不会自动
  建立平台运行根，也不要求迁移数据。`configs/*.local.yaml` 不再单独作为旧部署判据：
  应用自身会写覆盖层（如形象激活），只有统一运行根尚不存在时才把它当预置旧配置的
  兜底；运行根一旦存在，应用写盘不会让路径翻转。
- 只有在**全新安装**（上述痕迹都不存在）且 `ASSISTANT_PROFILE=dev` 时，才默认使用
  代码目录外的统一运行根；生产（`prod`）仍必须显式提供
  `ASSISTANT_RUNTIME_DIR` 或四项路径。
- 想把旧部署切换到统一运行根，属于人工迁移：停服 → 移动 `data/`、`logs/`、
  `.env`、`configs/*.local.yaml` → 设置 `ASSISTANT_RUNTIME_DIR` → 启动。未做迁移
  不影响升级。

## Docker 下的 `.env`

容器有两种等效写法，按需选一种：

1. **仓库根 `.env`（最省事）**：compose 自动读取并用于变量替换，`compose.yaml`
   再把模型密钥变量传给容器；容器内运行目录固定为 `/runtime`。
2. **运行卷内 `.env`**：把 `.env` 放到宿主机 `$ASSISTANT_RUNTIME_HOST_DIR/.env`
   （容器内 `/runtime/.env`），镜像启动时自举读取，配置随运行卷持久化。

两者同时存在时**进程环境变量优先**（compose 传入的仓库根值覆盖运行卷内同名值）。
不要把真实密钥写进 `models.local.yaml`；模型配置放
`$ASSISTANT_RUNTIME_HOST_DIR/configs/models.local.yaml`。仓库根 `.env` 只用于本机
compose 变量替换，不会被打进镜像（`.dockerignore` 已排除）。

`check` 会真实探测 `secrets.local.yaml`、`models.local.yaml` 和 `speech.local.yaml` 的原子写入能力，不要求 `.env` 可写。不要使用 `chmod 777`；如果日志提示 `PermissionError`、`EROFS` 或 `EBUSY`，请检查服务用户、配置目录权限、只读文件系统和挂载方式。容器部署应挂载**整个运行目录**或它的 `configs/` 父目录；`.env` 可单独只读挂载，但 secrets 与覆盖层所在目录必须允许“临时文件 + rename”原子替换。

## 服务端暴露面

- **只提供 API**：服务端不托管任何网页，也没有浏览器网页版——`web` 适配器只是桌面端与安卓端调用的 HTTP/WS 接口层，`frontend/dist` 是桌面安装包的一部分、不是部署前置条件；`ASSISTANT_WEB_DOCS` 默认关闭，`/docs`、`/redoc`、`/openapi.json` 三条路由不注册（开发排查时才临时设为 `1`，且仍要求令牌）。
- **存活探针**：`GET /healthz` 只返回 `{"status":"ok"}`，不查 PostgreSQL、不调模型、不读配置，也不需要令牌——给容器 `healthcheck`、systemd/负载均衡探针使用；它只允许本机回环访问（其它来源一律 404），不要把它当公网健康页。不要再用带鉴权的 `/monitor/storage` 当探针（存储抖动或令牌变更会把健康容器判成不健康）。
- **反向代理全量透传**：`scripts/web_proxy.py` 不区分静态与 API，任何路径原样转发到后端（请求/响应头、流式响应、WebSocket 升级都保留，CORS 与 OPTIONS 预检交给后端；客户端自带的 `X-Forwarded-*` 不透传，代理也不臆造来源）。自行换用 nginx/Caddy 时按同一口径配置：一条 `location /` 转发到 `127.0.0.1:8800`，TLS 在反代终止，不在反代里按路径白名单挑资源。
- **监听地址**：后端与反代缺省都只监听 `127.0.0.1`；需要局域网直连（安卓）时才显式改监听地址，并务必设置 `ASSISTANT_API_TOKEN`。

## 运维命令面

生产部署准备（升级到批准提交、部署前快照与回滚）使用只读的运维命令面 `scripts/delivery.py`：它只体检、打印步骤和做快照，不会自动部署，也不会启动或停止服务。子命令逐条独立，占位值经带守卫的 shell 变量传入（未设置即报错退出，不会拼出半截命令）：

```bash
python scripts/delivery.py doctor --frontend
```

```bash
: "${TARGET_SHA:?设置为批准的提交号（十六进制）}"
python scripts/delivery.py plan --target "$TARGET_SHA"
```

```bash
: "${SNAPSHOT_PARENT:?设置为已存在的快照父目录绝对路径（仓库外）}"
python scripts/delivery.py snapshot --service-stopped --dest "$SNAPSHOT_PARENT"
```

```bash
: "${SNAPSHOT_DIR:?设置为 snapshot 输出的快照目录}"
python scripts/delivery.py verify-snapshot "$SNAPSHOT_DIR"
```

`plan` / `snapshot` 面向生产身份。部署前快照的 `local-config` 组件会包含 `secrets.local.yaml`，供回滚使用；恢复旧代码前请确认密钥引用与快照配套。

## 备份与恢复

### 服务端内置 Git 备份（推荐）

后端自带受管理的数据备份，在桌面端「设置 → 备份」配置：

- 在服务器上指定一个**持久、独立**的 Linux 绝对路径作为备份目录；程序会把该目录初始化为裸 Git 仓库，每次成功备份是一个带标签的版本（`backup-YYYYMMDD-HHMMSS`），最新成功版本在 `latest`。空目录/新目录需在客户端确认后才初始化；非空外来目录、已有 Git 仓库、与数据/日志/配置/代码目录重叠、容器临时可写层或空间不足都会被拒绝。
- 目录权限按**服务器上后端进程的运行身份**判断（Docker 部署为 UID 10001），与电脑登录账号无关；需要 `sudo` 才能写的目录，后端通常也没有直接写入权限。点「检查目录」或「保存设置」时会在目标目录（尚未创建时为上级目录）短暂试写一个临时文件并立即删除，提前确认确实能写：没有写入权限、目录打不开/进不去或磁盘只读时直接显示中文权限提示，不再等到初始化才报「初始化 Git 仓库失败」。仅刷新页面状态和历史不会往目录里写探测文件。
- 可勾选备份类别：账号与资料、虚拟形象、对话与记忆、用户知识库（日记/图库/其他知识库）、AI 的笔记、灵魂、账本；默认全选。未勾选的类别不进入备份，恢复该版本时保持当前数据不变。服务端身份、删除控制记录和包元数据始终包含。
- 自动备份支持每天/每周 + 北京时间（默认关闭，默认 03:17，避开默认 03:33 的夜间整理；夜间整理时刻见 `configs/maintenance.yaml`）；状态、历史与恢复都在客户端。备份为到点快照：数据库在只读单快照事务导出，文件逐个完整读取；当时正在写入的半篇文档按当时内容保存，不记警告。读取失败、事件链损坏、账本快照完整性失败、数据表未登记、磁盘/权限/挂载异常时会失败且不推进最新版本。
- 恢复在客户端需要明确确认（列出将替换与保持不变的数据类别）：服务端先把当前数据保存为 `before-restore-*` 安全备份，优雅重启（`python -m src.main` 进程内重新执行自身；容器/服务管理器也会在退出后重启），新进程在启动业务前恢复并硬校验。恢复只替换快照包含的类别；删除控制记录保留当前值不随旧备份回退；失败自动尝试退回安全备份，退回也失败则拒绝启动，需使用命令行恢复工具处理。恢复后需重新配置 `.env`、`*.local.yaml` 中的密钥/模型等设置。
- 备份包格式 v5（按类别选择导出），与旧脚本的 v4 完整包并存；命令行恢复/校验工具在 `src/backup`（`python -m src.backup restore --repo ... --snapshot ... --dsn ... --schema ... --data-root ... --configs ... --in-place --apply`，详细参数见 `deploy/backup-restore.md`）。
- **Docker**：镜像已安装 `git`，后端以 UID 10001 运行。客户端填写的路径是**容器内路径**；必须把宿主机备份目录 bind mount 到容器（例如 `- /srv/backups/assistant:/backups/assistant`）并让 UID 10001 可读写（如 `chown 10001:10001`）。不要把备份放在容器 overlay 可写层（会被拒绝），也不要放在 `/runtime/data` 等正式数据卷内；建议使用独立磁盘/挂载卷，并另做异地副本。
- 旧脚本 `scripts/backup.py`、`scripts/scheduled_joint_backup.py` 保留不动；启用内置定时后不要再让外部 cron/systemd 同时跑旧的联合备份，避免重复备份；新仓库路径不要与旧 `backup.local_dir` / `backup/joint` 重叠。内置备份不自动推送到远端 Git 或对象存储。

### 旧联合备份与恢复脚本（v4）

- `scripts/backup.py` 普通模式只是文件镜像，不含 PostgreSQL；日常定时备份使用 `scripts/scheduled_joint_backup.py`（包含 PostgreSQL 逻辑备份、包校验与保留期），需要部署者自行用 cron、systemd 定时器或其他调度工具定时运行，参数与运行规则见[联合备份与干净环境恢复](../deploy/backup-restore.md)。
- 切换或回滚前使用停写联合备份（PostgreSQL/pgvector、本地资产目录、日记原文、`avatars/`、服务端身份、非密钥配置、`soul/` / `state/` / 历史版本目录、AI 笔记正文 `notes/` 与笔记回收站 `notes_trash/`、知识「最近删除」原件目录 `knowledge_trash/` 与账本 SQLite；笔记临时区 `notes_tmp/` 不进备份）：

  ```bash
  python scripts/backup.py --joint --root data --configs configs --out /path/to/joint-backup
  python scripts/restore.py --backup /path/to/joint-backup --root data-restored   # 只校验
  python scripts/restore.py --backup /path/to/joint-backup --root data-restored --apply
  ```

- 只有事件链、投影滞后、被引用资产、RAG golden query、向量空间、任务读模型、当前形象、账本、配置、头像与身份等对账项全部通过，才会写 `restore-complete.json`；失败不写成功标记。
- 备份包不包含 `.env`、`*.local.yaml` 与任何模型运行密钥，恢复后需按 `.env.example` 重新配置密钥与本机差异。每日在线备份不停服务，本地文件与数据库之间可能存在秒级跨介质偏差；严格一致的备份请使用停写流程。
- 完整备份格式、恢复步骤、失败停止条件与逐项对账说明见[deploy/backup-restore.md](../deploy/backup-restore.md)。

## 存储与监测

- **事件存储**：PostgreSQL 是唯一运行时权威。对话消息、工具事件、事务 outbox 和内部读模型写入 PostgreSQL；全局历史走事件表的时间线索引（`migrations/019_event_timeline_index.sql`），`/monitor/eventstream` 从 PostgreSQL 聚合。迁移 `021_knowledge_session_scope_merge.sql` 会把历史 `scope='session'` 知识资料并入普通资料（不删行、不动已晋升永久件）。
- **资产目录**：统一保存在 `data/assets/`，按类型与资产 ID 分片，目录即权威：

  ```text
  data/assets/
  ├── image/<id前2位>/<id第3-4位>/ast_<id>.<ext>
  ├── audio/<id前2位>/<id第3-4位>/ast_<id>.<ext>
  ├── document/<id前2位>/<id第3-4位>/ast_<id>.<ext>
  ├── other/<id前2位>/<id第3-4位>/ast_<id>.<ext>
  ├── incoming/    # 未完成写入，不对外读取
  └── trash/       # 删除后移入，不直接物理销毁
  ```

  `ast_` ID、事件引用和 `/assets/{ast_id}` 保持不变；原始文件名只作为知识文档元数据。只读盘点分类数量、重复 ID、非法路径、incoming 与 trash（不自动删除文件）：

  ```bash
  python scripts/reconcile_assets.py --root data
  ```

- **音频资产**：STT 原始录音、实时语音 WAV 与 TTS 单句音频走同一资产落盘步骤；资产落盘失败只丢音频，文本回答与消息主路保留，不生成伪造资产引用。
- **知识资料**：原件保存在本地资产目录，PostgreSQL 保存文档、版本、提取文本、chunk 与向量；资料统一是普通长期资料（不再有会话临时资料作用域）。
- **最近删除**：知识资料、图库照片与自建知识库删除时，原件从 `data/assets/` 挪进 `data/knowledge_trash/<library_id>/`（保留原文件名，重名自动加序号；共享原件只复制），保留天数见 `knowledge.trash.retention_days`；到期或清空后永久删除并释放空间。该目录随日常文件镜像与联合备份一起保存，清空/到期后自动腾空。
- **AI 的笔记**：正文保存在 `data/notes/`，回收站 `data/notes_trash/` 与临时区 `data/notes_tmp/` 位于文档根之外；正文与回收站随日常镜像备份与联合备份保存，临时区不进备份。
- **图库缩略图**：`GET /knowledge/libraries/{id}/items/{doc_id}/thumbnail` 用 Pillow 在服务端切图并直接返回图片字节（最长边 480px、不放大；不透明图 JPEG、透明图 PNG；按 EXIF 校正方向；单张超过 5000 万像素、损坏/不支持格式/SVG 回退原图字节，SVG 按 `application/octet-stream` 返回，响应带 `X-Content-Type-Options: nosniff`），JPEG 直读时先由 Pillow draft 降采样解码以控制内存，切图并发上限 2。缓存写入数据根 `data/thumbnails/`；它是派生缓存，删除后按需重建，不进日常镜像（`scripts/backup.py`）、联合备份与部署前快照（`scripts/delivery.py snapshot` 整棵跳过该目录），也不随资产删除联动清理；默认总量上限 256 MiB、保留 30 天（命中缓存刷新最近使用时间），写入时惰性清理过期条目与残留临时文件，超限时按最旧使用时间淘汰。依赖已锁定在 `requirements.txt`（`pillow`）。
- **监测**：设置页「监测」通过 `GET /monitor/storage` 显示 PostgreSQL、pgvector、投影状态、本地资产目录和当前权威后端；`GET /monitor/tasks` 显示任务运行摘要；语音块显示持久化成功/失败计数与 `persist_ms` p50/p90 分位；`GET /monitor/eventstream` 提供事件流聚合。

## 发布通道与版本号

桌面客户端（Windows）与安卓客户端（APK）均从 GitHub Releases 下载安装包：

- **正式版（`Latest`）**：同时包含 PC 安装包与安卓 APK；桌面端通过仓库 `updates/latest.json` 自动检查更新并校验签名，安卓端通过正式发布时生成并提交到 `updates/` 的安卓更新清单检查更新并拉起系统安装器。
- **开发版预发布（`dev` Pre-release）**：主分支每次推送通过 CI 后自动构建并覆盖更新，供提前体验测试，不影响正式版 `Latest` 与自动更新通道。
- **版本号**：后端（`src/version.py`）、PC（`frontend/src-tauri/tauri.conf.json` 等）、安卓（`mobile/android/app/build.gradle` 等）各自独立维护三段式 `X.Y.Z`；后端可通过 `GET /version` 查询当前版本，响应同时给出 `min_pc_version` / `min_android_version`（空串 = 不限制，只声明不强制，可由 `ASSISTANT_MIN_PC_VERSION` / `ASSISTANT_MIN_ANDROID_VERSION` 覆盖）。客户端可在请求头携带 `X-Client-Version` / `X-Client-Platform`，服务端只记录进日志，不参与认证或版本裁决。
- 发布说明分端记录在 [服务器](changelogs/server.md)、[PC](changelogs/pc.md)、[安卓](changelogs/android.md)。
- 正式安装包和签名产物只由 GitHub Actions 生成；CI 不向服务器推送代码，也不执行服务器部署。

## 接口面说明（客户端 / 内部）

- **客户端功能接口**：桌面端与安卓端实际使用的接口（`/chat`、`/chat/stop`、`/tasks`、`/history`、`/knowledge/*`、`/accounting/*` 等）。服务端只有一条全局时间线：`GET /history` 唯一游标参数为 `before`、唯一游标字段为 `next_before`（另有 `limit`、`anchor`、`total`、`has_newer`），消息条目不含会话编号；`POST /chat`、`/tasks` 不接受 `session_id` 也不返回（`/tasks` 的 query 与 body 带旧 `session_id` 均返回 400 `deprecated_parameter`），`POST /chat/stop` 按必填的 `turn_ref` 停止；下行 WS 为 `/stream`、全局语音上行为 `/stream/audio`（同一时刻只允许一路）。接口清单见[服务端接口说明](api/server-api.md)。AI 添加或取消安排落账后，服务端经 WebSocket `intention_notice` 帧（`action` / `intention_id` / `title` / `horizon`，可选 `due_at` / `recur` / `reason` / `event_id` / `ts`）广播实时提示，并在 `GET /history` 时间线中按原落账时间返回同内容的通知卡片条目（`role="system"`、`content=""`、`intention_notice` 对象，由已落账的 `intention_created`/`intention_cancelled` 事件派生），客户端在消息流中按顺序显示；服务端仍保留高危操作确认流（`confirm_request` / `confirm_result` 帧与 `POST /chat` 的 `interactive_action` 回传），当前没有操作会触发确认请求。
- **内部 / 运维接口**：`GET /config/capabilities`、`/memory/sensitive/*`（治理与诊断面）等，保留给排查脚本与内部工具使用，不承诺长期稳定，客户端不得依赖。
- **已移除的旧入口**：旧 `/files*`、`/knowledge/libraries/{library_id}/files*`、`POST /knowledge/libraries/{library_id}/restore`、`GET /memory/status` 与 `/memory/embedding/*` 已从服务端删除（访问按未知路径返回 404 `not_found`，不在 OpenAPI 中）；资料管理统一使用 `/knowledge/files*`，删除与恢复统一走最近删除接口（`/knowledge/trash*` 与 `POST /knowledge/libraries/{library_id}/trash/restore`）。会话相关旧接口 `POST /session`、`GET /history/{session_id}`、`GET /sessions`、`DELETE /sessions/{session_id}`、旧 WS `/stream/{sid}` 与 `/stream/{sid}/audio`、以及会话临时资料转长期的 `POST /knowledge/files/{doc_id}/promote` 已全部删除；`POST /chat`、`GET /history`、`GET /history/search`、`/tasks` 传入已废弃的 `session_id`（以及 `/history*` 的 `before_ts`/`before_id`）会得到 400 `deprecated_parameter`（这些旧参数也不再出现在 OpenAPI 中）；`POST /audio`、`POST /images` 的旧 `session_id` 表单字段按兼容口径忽略，不改变上传结果。
- **资产读取**：`GET /assets/{ast_id}` 支持 `Authorization: Bearer <token>`；桌面端 `<img>` / `<a>` 等无法附加请求头的场景可用 `?token=<token>`（仅该读路径生效，其余接口仍只认请求头）。