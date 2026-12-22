# 联合备份与干净环境恢复

联合备份把一个实例的用户数据整体存成一个目录（备份包）：PostgreSQL（事件、知识库、向量、任务等）、本地资产文件、日记、形象、聊天头像与品牌名、记账库、服务端身份、非密钥配置、AI 笔记正文与回收站，以及灵魂与各类状态目录。恢复程序在干净环境里还原这些内容并逐项对账，全部通过才写 `restore-complete.json`。

下方 1–10 节说明旧的联合备份包（v4，`manifest.json` 的 `format_version` 为 4）；旧 `scripts/restore.py` 只接受 v4 包。内置 Git 备份使用 v5 包，由第 0 节与 `src/backup/restore.py` 处理，v4 完整包仍兼容。

## 0. 服务端内置 Git 备份（v5，推荐）

后端自带受管理的 Git 备份，在桌面端「设置 → 备份」配置，不再需要外部 cron/systemd。

- 备份目录（Linux 绝对路径）初始化为**裸 Git 仓库**：每次成功备份是一个独立根提交 + 标签 `backup-YYYYMMDD-HHMMSS`，`latest` 指向最新成功快照；恢复前自动保存用 `before-restore-YYYYMMDD-HHMMSS`，不参与自动清理。默认保留最近 30 份普通备份（可改，0=不自动清理）。
- 类别：`account`（名称、聊天头像）、`avatar`（虚拟形象模型/当前选择）、`conversation`（事件流、任务/安排、对话附件与对话检索记忆）、`knowledge`（用户知识库：日记、图库、上传资料/自建库/最近删除及知识域向量）、`notes`（AI 的笔记，不进向量/RAG）、`soul`（灵魂）、`accounting`（账本）。默认全选；未选类别不进入备份，恢复时保持当前数据不变。系统基础（服务端身份、删除控制记录、包元数据）始终包含。
- 备份包格式 v5：`manifest.json`（类别、表清单/行数/列、文件计数）、`checksums.json`、`tree.json`（空目录/权限/mtime）、`data/`（按数据根相对路径）、`postgres/tables/`（按类别/向量域导出）、`accounting/`、`identity/`、`protected/deletion_control.json`、`configs/`（tracked 非密钥配置参考）、`meta/avatar_config.json`。备份只读正式数据（身份只读、SQLite 只读在线快照、PostgreSQL 单只读事务）；到点快照允许半篇正在写的文档，不记警告；缺资产、事件链坏、表未登记、SQLite 完整性失败或读取/磁盘错误则本次失败、不推进最新。
- 客户端历史列表可对任意版本发起恢复，确认框列出替换/保留类别；服务端先创建 `before-restore-*` 安全备份，写持久待恢复状态并优雅重启（`python -m src.main` 进程内重新执行自身）；新进程启动业务前导出快照、`restore_package` 恢复所选类别（整目录/状态文件替换、资产按引用合并、知识域表整域恢复、删除派生缓存、清理账本 sidecar）、硬校验文件/表行数/账本；保留当前 `deletion_control.json`（不随旧备份回退）；失败自动尝试退回安全备份，仍失败则写 blocked 标记拒绝启动。
- 命令行校验/恢复（容器内可用）：

  ```bash
  python -m src.backup restore --repo /srv/backups/assistant --list
  python -m src.backup restore --repo /srv/backups/assistant --snapshot backup-YYYYMMDD-HHMMSS \
    --dsn "$ASSISTANT_POSTGRES_DSN" --schema public --data-root /path/to/data-restored \
    --configs /path/to/configs --apply                 # 干净环境（默认）
  # 原位恢复需加 --in-place；目标缺失删除控制记录且备份有历史时再加 --allow-restore-deletion-control
  ```

  `--package DIR` 可直接恢复已导出的包；旧 v4 完整包仍可用原 `scripts/restore.py` 或本工具干净环境恢复。
- Docker 部署：镜像含 `git`，以 UID 10001 运行；备份路径是容器内路径，必须把宿主机目录挂载进容器并授权 UID 10001（如 `chown 10001:10001`、权限 700）；容器 overlay 可写层会被拒绝。建议独立磁盘/挂载卷，并另做异地副本。
- 备份不含 `.env`、`*.local.yaml`、模型/语音/MCP 设置与密钥；恢复后需重新配置。旧脚本 `scripts/backup.py` / `scheduled_joint_backup.py` 保留，启用内置定时后不要同时运行外部联合备份定时。

以下 1–10 节说明旧的联合备份包（v4）与脚本工具：

| 脚本 | 用途 |
|---|---|
| `scripts/scheduled_joint_backup.py` | 每日在线联合备份：生成并校验备份包，清理过期备份 |
| `scripts/backup.py --joint` | 手动联合备份（切换或回滚前停写后使用） |
| `scripts/restore.py` | 校验备份包；加 `--apply` 恢复并对账 |

## 1. 备份包里有什么

| 包内路径 | 内容 |
|---|---|
| `manifest.json` | 格式与版本、schema 版本、各表行数与摘要、各目录文件数、对账基线 |
| `checksums.json` | 除 `manifest.json` 和它自己以外，每个文件的 SHA-256 |
| `postgres/tables/<表名>.csv` | 每张业务表的逻辑导出（`COPY` CSV） |
| `filesystem/assets/` | 本地资产目录（含 `trash/`；不含 `incoming/`、`quarantine/`） |
| `diary/` | 日记原文 |
| `avatars/` | 形象目录 |
| `brand/` | 聊天头像与品牌名（`brand.json`、`<名字>-头像.png`） |
| `accounting/accounting.db` | 记账库（SQLite 在线备份；没有建过账本时没有这一项） |
| `identity/server_identity.json` | 服务端身份 |
| `configs/` | 非密钥配置（扩展名 `.yaml`、`.yml`、`.json`、`.md`、`.txt`） |
| `data_dirs/` | 数据根下的 `soul/`、`state/`、`soul_versions/`、`diary_versions/`、`notes/`、`notes_trash/`、`knowledge_trash/`（`manifest.json` 里对应 `data_dirs` 键） |

AI 笔记回收站 `notes_trash/` 随包备份。知识「最近删除」原件目录 `knowledge_trash/` 也必须随包备份：删除资料/图库照片/自建知识库时原件已从 `assets/` 挪进去，不备份它会导致恢复后数据库里仍有待恢复记录但原件缺失（`knowledge_trash_items` / `knowledge_trash_files` 两张表也随 PostgreSQL 一起导出）。

不进包的内容：`.env`、`*.local.yaml`（含 `secrets.local.yaml`）、文件名含 `secret`、`credential`、`api_key`、`apikey` 的配置、`logs/`；AI 笔记临时区 `notes_tmp/`；数据目录里的符号链接和以 `.` 开头的文件、目录也不收。

## 2. 动手前须知

- 恢复目标应是干净安装：空的 PostgreSQL 数据库（或空 schema）、空的数据根和配置目录。恢复程序会应用 `migrations/*.sql` 建表；目标 PostgreSQL 要装有 pgvector（项目 `compose.yaml` 里的 `postgres` 服务用的是 pgvector 镜像）。
- 恢复会清空目标 schema 里的全部业务表再导入，会整目录替换数据根里的 `assets/`、`diary/`、`avatars/`、`brand/`、`soul/`、`state/`、`soul_versions/`、`diary_versions/`、`notes/`、`notes_trash/`、`knowledge_trash/`（备份包里有的才替换），并覆盖 `accounting.db`、`server_identity.json` 和配置目录里的同名文件。执行前停掉后端，并确认目标里没有需要保留的数据。
- 数据库连接取自环境变量 `ASSISTANT_POSTGRES_DSN`，schema 取自 `--schema` 或 `ASSISTANT_POSTGRES_SCHEMA`（缺省 `public`）。**没有设置 DSN 时，备份和恢复脚本会连接本机默认库 `127.0.0.1:55432`**，所以每次都显式设置，并确认它指向目标库。DSN 含密码，不要写在命令行里。
- 备份包不含 `.env`、`*.local.yaml` 和任何模型运行密钥。恢复后按 `.env.example` 与各 `*.local.yaml.example` 自行重建，包括模型、embedding 与语音配置。
- 恢复出的实例沿用备份里的服务端身份（`server_id`）；原实例还在运行时，不要让两个实例同时对外服务。
- 备份包含用户数据，按用户数据保管，不提交、不外传。
- 旧版恢复脚本不认识包内的 `data_dirs/notes_trash/`、`data_dirs/knowledge_trash/`，恢复时会忽略这些目录（不报错）；要恢复笔记回收站或知识最近删除请使用同一版本或更新版本的恢复脚本。

## 3. 每日在线联合备份

`scripts/scheduled_joint_backup.py` 每次在输出目录下生成一个独立的 `joint-YYYYMMDD-HHMMSS` 目录，生成后立即校验，通过才在 `.verified/` 下写一个标记文件 `<目录名>.json`。备份不停服务：PostgreSQL 在同一个 `REPEATABLE READ` 事务里导出，所有表来自同一快照；资产等文件在事务之外复制，所以文件和数据库之间可能差几秒。要严格一致，用第 4 节的停写备份。

| 参数 | 缺省值 |
|---|---|
| `--root` | 数据根。不给时与后端解析方式相同：`ASSISTANT_DATA_DIR`，没设则 `ASSISTANT_RUNTIME_DIR` 下的 `data/`，再没设则仓库下的 `data/` |
| `--configs` | 配置目录。不给时用数据根下的 `configs/`，没有则用仓库的 `configs/` |
| `--out-root` | 备份输出目录。缺省取环境变量 `ASSISTANT_JOINT_BACKUP_DIR`，没设则仓库下的 `backup/joint/`（新建时权限为 0700） |
| `--retention-days` | 保留天数。缺省取 `ASSISTANT_BACKUP_RETENTION_DAYS`，没设则 7；`0` 表示不清理 |
| `--schema` | 缺省取 `ASSISTANT_POSTGRES_SCHEMA`，没设则 `public` |
| `--dsn` | 缺省取 `ASSISTANT_POSTGRES_DSN`，没设则本机默认库（见第 2 节） |
| `--dry-run` | 只打印计划，不备份 |

运行规则：

- 同一时间只允许一个备份进程（文件锁 `.scheduled-joint-backup.lock`，Linux 上生效）；另一个还在运行时，本次以退出码 1 结束。
- 任何失败都以退出码 1 结束，并把本次目录改名为 `joint-YYYYMMDD-HHMMSS-failed` 留作现场；可以用 systemd 的 `OnFailure=` 或外部监控告警。
- 清理只删除已校验（`.verified/` 里有标记）且超过保留天数的目录，本次新生成的不删；失败或未校验的目录不会被自动删除。
- 把已校验的目录再用 `rsync` 复制到另一台机器或对象存储，并在那边设独立的保留期，才算异地备份。

定时备份由部署者自行安排：用 cron、systemd 定时器或其他调度工具定时运行 `scripts/scheduled_joint_backup.py`，并自行接入监控或告警。运行环境要能读到 `.env` 中的 `ASSISTANT_POSTGRES_DSN`（例如由 systemd 的 `EnvironmentFile` 或 cron 的环境变量提供）。建议安排在深夜（例如 03:17），避开后端每晚 03:33 的夜间摄取与灵魂演化。

## 4. 停写联合备份（切换或回滚前）

1. 后端还在运行时，查看 `GET /monitor/storage`（需要访问令牌）：`postgres`、`projection`、`assets` 的 `status` 都应是 `ok`。有投影滞后、重复资产 ID 或异常路径时先处理，不要带着问题备份。
2. 停止客户端和后端，确认没有新的事件或任务写入；PostgreSQL 保持运行。
3. 设置数据库连接并备份：

```bash
export ASSISTANT_POSTGRES_DSN='postgresql://用户:密码@主机:端口/库名'
export ASSISTANT_POSTGRES_SCHEMA=public

python scripts/backup.py --joint \
  --root data \
  --configs configs \
  --out /path/to/joint-backup-YYYYMMDD
```

`--out` 必须是不存在或为空的目录。成功时返回 0 并打印 `联合备份完成`；任何源读不了、目标非空、写入或摘要失败都以非零退出（缺 `--out` 返回 2，其余失败返回 1），已有的备份不会被删除。这条命令不会自动校验备份包，接着做第 5 节。

## 5. 校验备份包

```bash
python scripts/restore.py --backup /path/to/joint-backup-YYYYMMDD --root data-restored
```

不加 `--apply` 只校验，不写任何数据（`--root` 必须给，但这时不会用到）。成功返回 0，打印 `mode: verify-only`、`server_id`、schema 版本、资产文件数和备份时的当前形象。文件缺失或多余、摘要不符、路径越界、格式或版本不匹配时返回 2，并打印 `备份包不可用：…`。

## 6. 干净环境恢复

1. 停止目标环境的后端，准备空的 PostgreSQL 数据库（或 schema）、空的数据根和空的配置目录。
2. 设置好 `ASSISTANT_POSTGRES_DSN`（指向目标库），执行：

```bash
python scripts/restore.py \
  --backup /path/to/joint-backup-YYYYMMDD \
  --root data-restored \
  --configs configs-restored \
  --schema public \
  --apply
```

恢复按这个顺序进行：校验备份包 → 清除上一次留下的 `restore-complete.json` → 还原数据根里的文件、目录和配置 → PostgreSQL（应用 `migrations/*.sql`、清空业务表、导入各表 CSV、接续事件序号）→ 设置当前形象 → 逐项对账。

对账项（报告 JSON 的 `checks` 下，每项有 `status`）：

| 对账项 | 检查什么 |
|---|---|
| `schema_versions` | 备份时已应用的迁移版本，目标库里都已应用 |
| `event_chain` | `events` 的 `prev_hash` 首尾相接，事件数和最后一条事件的哈希与备份时一致 |
| `projection` | 会话投影位点没有落后于最后一条带 `session_id` 的消息事件 |
| `assets` | 知识文档和事件仍引用的每个 `ast_` 资产都能在资产目录（含 `trash/`）里找到，没有重复的资产 ID 和非法文件名；回收站里的文档（`status='deleted'`）原件在 `knowledge_trash/`，不要求在 `assets/` 里 |
| `diary` | 备份里的每个日记文件在目标里都存在且内容一致 |
| `knowledge` | 用备份时记录的 golden query（一篇知识文档的开头片段）能召回这篇文档 |
| `vector_spaces` | 当前知识向量空间的身份（空间 ID、provider、模型、维度、状态）和向量条数与备份时一致 |
| `tasks` | `background_tasks` 按状态与交付状态分组的数量与备份时一致 |
| `configs`、`avatars`、`brand` | 备份里的每个文件在目标里都存在且内容一致；`avatars` 还要求当前形象与备份时一致 |
| `accounting` | 备份里有记账库时，恢复出的记账库通过 SQLite `PRAGMA integrity_check` |
| `identity` | 服务端身份 `server_id` 与备份一致 |

`data_dirs/`（灵魂、状态、历史版本、AI 笔记正文与回收站、知识最近删除原件）随包还原，没有单独的对账项，完整性靠备份包校验保证。

成功：命令返回 0，打印 JSON 报告（`ok: true`），并写入 `<数据根>/restore-complete.json`。

失败：任何一项 `status` 不是 `ok`，报告里 `ok: false`，不写标记，命令返回 1，并在标准错误列出失败项；恢复过程抛出异常同样返回 1。这时数据根可能处于半恢复状态：查明原因、修正后重新执行整个恢复，不要手工创建 `restore-complete.json`。包校验阶段就失败（返回 2）时没有动过任何数据，上一次恢复留下的 `restore-complete.json` 原样保留；开始写入之后失败的恢复不会带着它。

## 7. 恢复后检查

1. 重建 `.env`（数据库连接 `ASSISTANT_POSTGRES_DSN`；远程接入还需要访问令牌 `ASSISTANT_API_TOKEN`）和 `configs/*.local.yaml`（模型、embedding、语音与密钥），然后运行 `python -m src.common.config_lifecycle check` 体检配置。
2. 用恢复后的配置启动后端，客户端连接它，抽查会话历史、图片、语音、知识库引用和当前形象。
3. 打开后台任务面板，确认已完成的任务没有重复交付。
4. 查看 `GET /monitor/storage`：`postgres`、`projection`、`assets` 的 `status` 都是 `ok`。
5. 保留 `restore-complete.json` 和恢复报告，作为这次恢复的记录。

## 8. 一致性边界与限制

- 联合备份是逻辑导出（`COPY` CSV），不是 `pg_dump` 文件。恢复依赖代码里的 `migrations/*.sql`，目标 PostgreSQL 的主版本要能运行它们，并装有 pgvector。
- 备份不含 embedding 模型、LLM 密钥、TTS 音色和 `.env`，恢复后需要重新配置。
- 在线备份的数据库是单快照，资产等文件在事务之外复制，可能与数据库差几秒；切换或回滚用停写备份。停写备份的恢复点就是停写那一刻，在线备份最多丢失一个备份周期（缺省每天一次）内的新数据。
- 对话原文索引表（`conversation_chunks`、`conversation_chunk_vectors`、`conversation_vector_rejects`、`conversation_index_state`）由 `events` 派生，随包导出和导入，但不参与对账。需要重建时，后端的后台同步会从事件流追平；也可以运行 `python -m src.main --reindex-conversations` 一次性重建（需要已配置 embedding 模型，服务运行中也可以执行）。重建会清空并重算这些索引，之前被 embedding 服务拒收的片段会再尝试一次。重建用事务内的 `DELETE` 而不是 `TRUNCATE`，所以与在线备份并发时，备份读到的仍是一致快照。
- 恢复耗时取决于数据量和机器。恢复后系统开始写入新数据，之后不要再用更早的备份覆盖它。

## 9. 知识库 AI 访问授权记录

`state/library_access.json` 记录每个知识库是否允许主对话读取（由 `src/knowledge/access.py` 维护）。它在备份包的 `data_dirs/state/` 里，也在每日文件镜像的 `state/` 里。

- 记录文件不存在时（例如第一次启动），后端用当时已有的知识库（含内置的 `diary`）建立记录，全部标为已授权。之后新建的库默认不授权，需要在记忆页手动打开。
- 记录文件存在但读不了，或结构不合法（没有 `libraries` 对象，`revision` 不是非负整数，多见于手改）时，后端不会覆盖它，授权页显示不可用；修好文件或从备份恢复后立即生效。
- 不要用删除记录文件来“修复”：记录不存在时，下次启动会把当时全部知识库重新标为已授权。
- 知识库目录暂时读不到（数据库暂时不可用）或锁被占用时，后端会在进程内按 30、60、120 秒、之后每 300 秒自动重试。

## 10. 每日文件镜像

不带 `--joint` 的 `python scripts/backup.py` 只把数据根下的 `assets/`、`soul/`、`soul_versions/`、`state/`、`diary/`、`diary_versions/`、`notes/`、`notes_trash/`、`knowledge_trash/` 和 `configs/`（数据根下没有时取仓库的 `configs/`）镜像到目标目录；AI 笔记临时区 `notes_tmp/` 不镜像。`notes_trash/` 是 AI 笔记回收站，`knowledge_trash/` 是知识最近删除的原件目录（原件已从 `assets/` 挪出），必须一起镜像，否则镜像恢复后数据库有待恢复记录但文件缺失。目标由 `configs/backup.yaml` 的 `backup.local_dir` 指定（本机差异写在 `configs/backup.local.yaml`），可选的 `backup.remote_dir`（`user@host:/path`）用 rsync over ssh 同步到异地；日志写在数据根下的 `logs/backup.jsonl`。它不含 PostgreSQL、形象、聊天头像和记账库，也不能用 `restore.py` 恢复；完整恢复用联合备份。
