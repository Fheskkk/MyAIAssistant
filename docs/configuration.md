# 配置说明

## 配置分层

| 层 | 文件 | 入库 | 用途 |
|---|---|---|---|
| 默认层 | `configs/*.yaml`（models / speech / image / backup / mcp / memory / proactive / companion / knowledge / maintenance 等） | 是 | 出厂通用形态，克隆即用 |
| 本机覆盖层 | `configs/*.local.yaml`（或 `ASSISTANT_LOCAL_CONFIG_DIR` 指定目录） | 否（gitignored） | 你的 provider 绑定、备份路径等差异键；只保存密钥引用 |
| 启动密钥层 | `.env`（或 `ASSISTANT_ENV_FILE`）/ 进程环境变量 | 否（gitignored） | 管理员维护的静态 Provider Key、API Token 与部署参数；应用只读 |
| 运行时密钥层 | `ASSISTANT_LOCAL_CONFIG_DIR/secrets.local.yaml` | 否（gitignored，`0600`） | 客户端新增/更换的 LLM、语音 Provider Key；不进入 `os.environ` |

装载优先级：显式参数 > 环境变量 > `.local` 覆盖 > 入库默认。覆盖语义按家族不同：models / speech / image 的 `config_version: 1` 覆盖层逐层继承出厂默认（只写差异键），backup / memory / proactive / knowledge / maintenance 逐键覆盖，companion 逐键叠加，mcp 按服务名合并。

覆盖层不入库，所以 `git pull` 不会改写你的覆盖层文件；每次更新后运行：

```bash
python -m src.common.config_lifecycle check
```

确认各配置版本与格式有效。

## 服务端备份设置

内置 Git 备份的设置由桌面端「设置 → 备份」写入本机覆盖层 `configs/backup.local.yaml`（`ASSISTANT_LOCAL_CONFIG_DIR` 下；只保留差异键，不改写 tracked `configs/backup.yaml`，并保留旧的 `local_dir` / `remote_dir` 与未知键）：

```yaml
config_version: 1
backup:
  repository_dir: /srv/backups/assistant   # Linux 绝对路径；空 = 未配置；保存时初始化为裸 Git 仓库
  schedule_enabled: false                  # 自动备份开关；默认关闭
  schedule_frequency: daily                # daily | weekly
  schedule_time: "03:17"                   # 北京时间 HH:MM（默认避开 03:33 夜间整理）
  schedule_weekday: 1                      # weekly 时使用，1=周一 … 7=周日
  retention_keep: 30                       # 普通备份保留最近 N 份；0 = 不自动清理
  categories: [account, avatar, conversation, knowledge, notes, soul, accounting]
```

- 类别含义：`account` 账号与资料（名称、聊天头像）；`avatar` 虚拟形象（Live2D 模型、默认/当前形象）；`conversation` 对话与记忆（聊天、任务/安排、对话附件与对话检索）；`knowledge` 用户知识库（日记、图库、上传资料/自建库与最近删除）；`notes` AI 的笔记（不进向量库/RAG）；`soul` 灵魂；`accounting` 账本。至少选一项，缺省全部；未选类别不进备份且恢复时保持当前数据不变。
- 备份只读正式数据；不包含 `.env`、`secrets.local.yaml`、其他 `*.local.yaml`、模型/语音/MCP 设置与密钥；恢复后需重新配置。虚拟形象只提取 `enabled`、`active_skin` 与本机 `default_avatar` 白名单键。
- `ASSISTANT_BACKUP_YAML` 显式指定配置文件时，设置由该文件管理，客户端界面只读；`config_lifecycle check` 会校验新键并探测 `backup.local.yaml` 的原子写盘能力。
- 备份目录权限按后端进程运行身份判断（Docker 为 UID 10001）。客户端点「检查目录」或「保存设置」时会做短暂写入试写（立即删除临时文件），无写入/访问权限或磁盘只读时直接给出中文权限提示；后台刷新状态与历史不试写。
- 旧 `local_dir` / `remote_dir` 仍供 `scripts/backup.py` 使用；内置备份使用独立 `repository_dir`，两者不要指向同一目录。

## 密钥管理

- 密钥只写在 gitignored 的 `.env`（编辑器直接编辑，权限 `0600`），或由管理员通过进程环境变量注入；YAML 配置里只写 `${ENV_VAR}` 引用。
- `.env` 可对服务进程只读。桌面端设置新增渠道或更换 Key 时，应用只原子更新 `secrets.local.yaml`，并在 `models.local.yaml` / `speech.local.yaml` 写 `api_key_ref: runtime:providers/<name>` 或 `runtime:speech/<name>`；`api_key` 与 `api_key_ref` 互斥。
- 管理员预置的 `api_key: ${OPENAI_API_KEY}` 等环境引用继续有效，不会被批量复制或删除；只有客户端主动修改该渠道 Key 时才改为 `runtime:` 引用。普通 URL、模型、角色和参数修改不读取或改写运行时密钥。
- `check` 与 `scripts/delivery.py doctor` 会真实探测 `secrets.local.yaml`、`models.local.yaml` 和 `speech.local.yaml` 的原子写入能力，不要求 `.env` 可写。不要使用 `chmod 777`；如果日志提示 `PermissionError`、`EROFS` 或 `EBUSY`，请检查服务用户、配置目录权限、只读文件系统和挂载方式。
- 联合备份默认排除 `secrets.local.yaml`；部署前快照的 `local-config` 组件会完整纳入该文件，用于回滚。

## 模型与密钥

默认配置 `configs/models.yaml` 提供出厂模型绑定：

- `providers`：厂商与 OpenAI 兼容接口地址，默认预置 `openai`、`dashscope`，密钥分别引用 `.env` 中的 `OPENAI_API_KEY`、`DASHSCOPE_API_KEY`。
- `providers.<name>.display_name`（可选）：设置页展示名，支持中文、可随时修改，缺省等于 `<name>`。`<name>` 是内部 ID，创建后不可改——配置键、密钥键（`runtime:providers/<name>`）、模型 ref（`<name>/模型名`）、健康状态键与向量空间身份都用它；改显示名不会换向量空间，也不触发重载。
- `providers.<name>.enabled` 与 `model_library.<ref>.enabled`（可选布尔，缺省 `true`）：渠道与模型启停。只接受 `true`/`false`——`"false"`、`0`、`1` 等非布尔值不会被静默转换，模型装载、`config_lifecycle check` 与 `GET /config/setup-status` 会按同一口径拒绝并报告（未绑定条目的非法值也会让 `setup-status` 报 `config_invalid`），写面（`POST /config/providers`、`PUT /config/providers/{name}`、`PUT /config/models`）返回 400。停用判定先于密钥展开，缺环境变量不会盖住停用原因。停用后保留配置、标签/价格与角色绑定，不会自动改绑或回退到其他渠道/模型：运行时解析到停用渠道或模型直接失败（`ModelDisabledError`），`GET /config/setup-status` 对应项为 `state: "disabled"`（`code` 为 `provider_disabled` 或 `model_disabled`，`reason` 点名停用对象），`POST /chat` 返回 503 `model_not_configured` 并在 `reason` 里给出原因；`GET /config/providers`、`GET /config/models` 每行带 `enabled`，`GET /config/providers/{name}/models` 顶层附 `enabled`；`GET /config/roles` 的 `availability.roles` 标出 `disabled` 与原因，重排绑定被停用时 `GET /config/rerank` 状态为 `unconfigured` 且 `reason=model_disabled`。`PUT /config/roles/{role}` 拒绝绑定已停用的渠道或模型（400）。编辑模型标签/价格时省略 `enabled` 会保留原启停状态，新建缺省启用；启停变化触发热载并清除对应健康状态。个人启停偏好只持久化在覆盖层 `configs/models.local.yaml`，不改 tracked 出厂配置；重新启用后恢复。
- 预设渠道：`configs/channel_presets.yaml`（tracked 数据层，零密钥）平铺列出来源地址与候选模型：Kimi API、Kimi Code、DeepSeek API、Qwen API、Qwen Coding、GLM API、GLM Coding（按量 API 与 Coding Plan 套餐同数组，只靠 `label` 的「API / Code」区分，前端只显示 `label` 与 `base_url`；不设说明或推荐字段，套餐也不默认选中），经 `GET /config/channel-presets` 只读消费；自定义卡由前端固定排第一。
- `roles`：全局角色到模型的绑定，例如 `chat`（对话）、`soul_refine`（灵魂提炼）、`soul_review`（灵魂修改复核）、`compress`（上下文压缩）、`injection_guard`（注入检测）、`task_runner`（定时任务）、`vision`（图片理解，出厂缺席）、`embedding`（检索向量，需显式绑定；**配置托管**，设置页只能查看，更换 = 改配置 + 重启，启动对账自动清空旧向量并重新嵌入）、`rerank`（检索重排，出厂缺席；**必须是渠道模型清单里分类为「重排」的专用重排模型**，走标准 Rerank 协议，不回退聊天模型；同样配置托管，设置页只有开关）。
- `budgets`：各角色的最大输出 token 与超时，缺省使用程序内置值（重排不走 chat/completions，超时归 `memory.yaml retrieval.rerank_timeout`）。
- `providers.<name>.billing`（可选）：`api`（按量，缺省）或 `plan`（套餐）。套餐渠道不按 token 计价，用量统计只计调用次数与 token、不算花费；在设置页添加渠道或编辑渠道时可切换，写面为 `POST /config/providers`、`PUT /config/providers/{name}` 的可选 `billing`。
- 模型价格（`model_library.<ref>.price`，在设置页「模型设置 → 渠道管理」里编辑）：每百万 tokens 的价格，含输入、输出、缓存写入、缓存命中 5m、缓存命中 1h 五档；留空表示未定价（显示「—」，不视为 0）。`currency` 为 `CNY`（缺省）或 `USD`——两种币种在用量统计里分别合计，不做汇率换算。可选 `off_peak`（同五档）为谷时价：DeepSeek 按北京时间周一至周五 9:00–12:00、14:00–18:00 计峰时（中国法定节假日除外），其余时段、周末及 `configs/holidays.yaml`（或 `holidays.local.yaml`）里的法定节假日全天用谷时价，谷时未填的项沿用标准价同键。添加或拉取模型时，设置页会按渠道地址从 [models.dev](https://models.dev) 自动填入参考价（美元标价；DeepSeek 同时填峰时与谷时价），已手填的价格不会被覆盖，找不到或离线时可手动填写。监测页「模型调用」里的估算花费按当前价格与调用时间计算（人民币/美元分开），只是估算，不是供应商的真实账单；重排与语音调用不计入。
- 语音渠道（`configs/speech.yaml` 的 `providers` / `roles`）：内置百炼（`dashscope`，如 `dashscope/cosyvoice-v1`、`dashscope/paraformer-v2`）与 DeepSeek（`deepseek`，地址 `https://api.deepseek.com`，tts 绑定 `deepseek/stella` 或 `deepseek/tide`，asr 绑定 `deepseek/asr`）。DeepSeek 语音合成支持整段与流式（wav/pcm），语音识别只支持整段上传（wav 或 ogg/opus，≤120 秒、≤8 MiB），不支持边说边识别与句级时间点，因此知识库音频导入需绑定百炼识别。渠道密钥可在设置「语音服务」里填写（保存进本机 `secrets.local.yaml` 的 `speech` 命名空间），也可用 `${ENV_VAR}` 环境变量引用（如 `${DASHSCOPE_API_KEY}` / `${DEEPSEEK_API_KEY}`）。配好后在「语音服务」页用「试听」验证合成、用「识别测试」（录音或选音频文件）验证识别，测试只调用识别接口返回文字或具体失败原因，不写入聊天记录。连续语音对话（形象窗口与安卓通话）的断句 VAD 参数在 `configs/speech.local.yaml` 的 `params.asr` 段配置：`vad_threshold_db`（dBFS，默认 `-40`）、`vad_silence_ms`（静音判停毫秒，默认 `1000`）、`vad_min_speech_ms`（最短开口毫秒，默认 `200`）；客户端开始连续语音时经 `GET /config/speech/params` 的 `params.asr` 读取（旧服务端无该字段时回退默认值），纯沉默不上行不调用识别。

**重排（Rerank）配置**：默认开启但需要显式绑定才生效。绑定后还要能解析出协议——`configs/memory.yaml` 的 `retrieval.rerank_protocol`（`cohere` → `{base}/v1/rerank`，`tei` → `{base}/rerank`），或注册表按模型名登记的重排协议（`rerank-*`、`jina-reranker-*`、`bge-reranker-*`、`gte-rerank*` 走 `results` 回包）。协议/路径/鉴权可用 `retrieval.rerank_path`、`rerank_auth`、`rerank_auth_header` 覆盖。未绑定、协议未配置、模型分类不符、绑定的渠道或模型已停用都**不做重排**（`GET /config/rerank` 的 `state=unconfigured` 并给出原因，停用对应 `reason=model_disabled`），不会偷偷改用聊天模型打分，也不会发 `/chat/completions`。

**首次安装允许空配置启动**。对话模型（`roles.chat`）与向量模型
（`roles.embedding`）缺失时后端照常启动并完成数据库迁移，不会拒绝启动：
`GET /config/setup-status` 会逐项说明缺什么，`POST /chat` 返回 503
`model_not_configured`；缺向量模型时对话可用、知识库与记忆检索降级为关键词检索
并在状态里标注。若绑定指向已停用的渠道或模型，对应项为 `state=disabled`
（`code` 为 `provider_disabled` / `model_disabled`），同样会阻断对话或对应能力，
提示里带停用原因。补齐配置或重新启用后无需重启（设置页写入覆盖层后热载），提示即消失。
完整字段与客户端对接说明见[服务端接口说明](api/server-api.md)。

后端只使用 PostgreSQL/pgvector 检索，没有内置 embedding 模型，所以**要获得完整
检索能力仍需绑定 `roles.embedding`**。在本机覆盖层 `configs/models.local.yaml`
写差异键即可，例如：

```yaml
config_version: 1
roles:
  chat: openai/gpt-4o
  embedding: openai/text-embedding-3-small
```

同时在 `.env` 中填写 `OPENAI_API_KEY`。如果使用其他服务商，请把 `providers` 中
对应渠道的 `base_url` / `api_key` 与 `roles` 一并写进覆盖层，并设置相应环境变量。
可先运行 `python -m src.common.config_lifecycle check` 检查键名和缺失变量。

最小模板见 `configs/models.local.yaml.example`（只保留需要填值的层，不要求全量
复制 tracked 默认）；`python -m src.common.config_lifecycle init --all` 会在覆盖层
缺席时创建它（只补缺、永不覆盖）。

后端启动后，桌面端「设置 → 模型设置」提供可视化配置：分区为「渠道管理」（渠道与渠道内的模型）和「用途配置」（先选渠道、再选模型的用途绑定，覆盖主对话、灵魂提炼、灵魂复核、压缩、守卫、任务执行、识图；灵魂复核未绑定时沿用灵魂提炼的模型），另有「向量与重排」只读状态卡（重排开关与状态、向量模型的空间状态/重建进度/检测/重试）、语音服务配置与生图服务配置。**向量与重排模型是配置托管项**：只在 `models.yaml` / `models.local.yaml` 的 `roles.embedding` / `roles.rerank` 维护，设置页不能改绑（`PUT /config/roles/embedding|rerank` 返回 400）——更换模型 = 改配置文件 + 重启。渠道管理里每个渠道与模型都有启用/停用开关（写入持久化的 `enabled`）：停用的渠道在用途配置下拉里整组置灰不可选、停用的模型不可选，仍被用途绑定的停用项会在用途配置与对话页给出原因与启用/改绑入口，但不会自动改绑或回退到其他模型；停用向量/重排绑定的渠道或模型同样即时生效（运行期失败关闭、热载换出）。

生图渠道配置保存在本机覆盖层 `configs/image.local.yaml`（渠道条目只写 `api_key_ref: runtime:image/<渠道名>`，密钥写入 `configs/secrets.local.yaml` 的 `image` 命名空间），也可手工在 `configs/image.local.yaml` 写 `providers` 与 `generate: provider/model`，密钥仍可用 `${ENV_VAR}` 引用环境变量；绑定模型后运行中数秒内生效。主对话模型在模型库里的输出形态勾选了「图片」时视为模型自带生图，对话里不提供生图工具，由主模型直接出图。

**向量空间（单模型语义）**：知识域只有一个「默认空间」= 配置的 `roles.embedding` 模型（身份 = 渠道 + 模型 + 维度）。启动对账 `EmbeddingSpaceService.reconcile_configured` 在后台线程里比对默认空间身份与配置模型：一致则不动（增量补嵌照旧）；不一致（更换模型或维度变化）则在一个事务里**清空全部知识向量**（知识、日记、图库备注的向量都在 `knowledge_chunk_vectors`）、把所有知识库的按库绑定置 NULL、归档其他知识域空间、清掉暂停记录，目标空间落 `ready` 并登记切换作业后台全量重嵌（进度可查、渠道级失败暂停、重启中断可重试），完成后自动设为默认并激活。首次安装（没有任何知识域空间）只建不清。旧向量不保留——是否留底由用户自理（备份功能见部署文档）。维度探测失败（服务商未就绪/密钥错）时本次不清不建，向量检索降级为关键词，下次启动再对账。按库绑定向量模型（`embedding_space_id`）与手动「构建 / 切换 / 归档」已下线：建库/PATCH 带非空 `embedding_space_id` 返回 400 `embedding_binding_retired`（`null` 用于清掉遗留值），`POST /knowledge/embeddings/spaces`、`.../switch`、`.../archive` 不再注册；保留的端点只有状态、作业、重试与检测（`.../spaces/{id}/probe`，用于解除暂停）。模型渠道已移除或停用的空间会标为「模型不可用」，检索退回关键词。

## 知识库与检索

- 全局检索与生成默认值在 `configs/knowledge.yaml` 的 `knowledge.retrieval` / `knowledge.generation`；`knowledge.libraries.<library_id>` 可按知识库覆盖差异键（例如关闭 rerank、限制 top_k、绑定独立生成角色与提示词）。内置知识库只有 `diary`（日记）与 `gallery`（图库）；默认知识库已下线，配置里残留的 `knowledge.libraries.default` 会被忽略并记告警，全局默认参数仍取自 `knowledge.retrieval` / `knowledge.generation`。
- 图片上传上限在 `configs/knowledge.yaml` 的 `knowledge.image_max_bytes`（字节数，正整数，默认 `20971520` = 20 MiB）：图库上传与对话图片上传共用，超过返回 413 `file_too_large`；非法值回落默认并记告警。可写入 `knowledge.local.yaml` 做本机覆盖，改完重启后端生效。屏幕截图与对话语音各有独立上限，不受此键影响。
- 夜间整理时刻在 `configs/maintenance.yaml` 的 `maintenance.nightly_time`（北京时间 `HH:MM`，默认 `03:33`）：到点跑「日记索引对账 → 灵魂演化（读对话批次与日记）→ 会话快照」；桌面端「设置 → 运行监控 → 提炼进度」可直接改（写 `maintenance.local.yaml`，立即生效无需重启；当日已跑过则不重跑，次日按新时刻触发）。错过判定窗（停机）不补发。灵魂演化另有每小时一轮的日常消费和 `--refine-now` 手动档，不依赖这个时刻。
- 最近删除保留天数在 `configs/knowledge.yaml` 的 `knowledge.trash.retention_days`（正整数，默认 `30`；非法值回落默认并记告警）；只影响之后新删除的条目，已删除条目按删除时写入的到期时间清理。可写入 `knowledge.local.yaml` 的 `knowledge.trash.retention_days` 做本机覆盖，改完重启后端生效。
- 桌面端对话输入区的知识库范围默认「不限定（AI 自己找）」，只列出已授权 AI 访问的库；选中某个库时显示该库说明并使用该库的检索与生成方案，未选择时使用全局默认并在全部已授权库内检索。AI 访问授权与库说明在桌面端「知识库」页逐库管理，新建知识库默认不授权（新建时可勾选「让 AI 可以读这个库」）。
- 上传资料时必须指定 `library_id`（真实存在的知识库标识；不传/空白/格式非法/已下线的 `default` 返回 400 `invalid_library`，库不存在或已删进最近删除返回 404 `library_not_found`）；上传后的资料都是普通长期资料。历史遗留的会话临时资料（`scope='session'`）在升级时由迁移并入普通资料，不再有会话临时作用域或「转长期」入口。
- embedding 调用不可用时，检索降级为关键词检索；单个向量空间不可用时同样降级为同一 PostgreSQL 文本的关键词检索。
- embedding 输入上限：`configs/memory.yaml` 的 `retrieval.embedding_max_input_tokens`（正整数，默认 `512`，对应 BGE-large-zh-v1.5 的 512 tokens）。对话原文与知识切片按此上限留 10% 余量换算字符上界（默认约 460 字），避免长片段超过模型单条输入上限被拒收；换用输入上限更大的 embedding 模型时调大该值。已切好的旧切片按需重建：图库备注在启动对齐时自动按新口径重建，对话原文索引用 `python -m src.main --reindex-conversations` 重建。
- 向量模型全库共用（按库绑定已下线）：所有知识库的向量都在配置模型对应的默认空间里，跨库/全库检索只嵌一次查询文本；构建/切换空间时只把属于该空间的库正文发给对应模型（旧版本遗留的、显式绑定其他空间的库不会被外发）。
- 手动重建对话原文索引：`python -m src.main --reindex-conversations`。

## 渠道与可选组件

### 服务端接口面（桌面端 / 安卓端）

服务端只提供 PC 与安卓客户端使用的 HTTP/WebSocket 接口，不含浏览器网页版：不托管界面、没有浏览器登录页。桌面端与安卓端都在各自壳内加载界面，通过连接档案里的服务地址与令牌访问你的后端。

### MCP 服务

- 连接真实 stdio MCP server 时安装官方 SDK：`python -m pip install "mcp>=1.0,<3.0"`（仅此场景需要）。
- server 声明见 `configs/mcp.yaml` 注释示例；出厂为空表，不改变默认行为。
- 添加、启停、删除通过桌面端「设置 → MCP」面板完成，写入本机覆盖层 `mcp.local.yaml`，热重扫无需重启。
- 通过 MCP 接入的外部工具（`mcp__*`）不受知识库 AI 访问授权开关约束，它们能访问什么由各 MCP 服务自己的配置决定。

### Live2D 形象

- 形象模块出厂关闭（`configs/companion.yaml` 中 `enabled: false`）。启用时在设置页切换到一个形象，也可在本机覆盖层 `configs/companion.local.yaml` 设置 `enabled: true` 与 `active_skin`（当前形象的 id，对应 `<数据根>/avatars/<id>/` 目录）。
- 形象运行库 Live2D Cubism Core 因许可约束不入库。构建桌面客户端前可用脚本下载到 gitignored 目录：

  ```bash
  python scripts/fetch_live2d_assets.py
  ```

  构建前端时它随 `public/` 进入 `frontend/dist/`，打进桌面客户端安装包并由客户端从本机加载；后端不托管该文件，GitHub 的 PC 打包流程会自动下载。下载前请自行确认 Live2D Cubism SDK 的许可条款。脚本只下载运行库，不提供形象模型。
- 设置页可扫描 `<数据根>/avatars/<id>/` 目录并切换形象；也可在设置页导入 ZIP（会自动校验路径、条目数、大小与压缩比）。详细行为见[功能说明](features.md#桌面形象live2d)。

### 品牌、头像与名称

- 头像上传存于 `<数据根>/brand/`（`brand.json` 与 `<名字>-头像.png`），仓库自带的默认头像位于 `configs/brand.example/`。
- 名称权威记录在 `<数据根>/state/identity_names.json`；改名入口为桌面端设置「外观」页名称卡（`PUT /config/brand/names`），模型不提供改名工具。

## 运行目录与配置初始化

路径解析优先级：`ASSISTANT_RUNTIME_DIR` > 逐项显式变量
（`ASSISTANT_DATA_DIR` / `ASSISTANT_LOG_DIR` / `ASSISTANT_LOCAL_CONFIG_DIR` /
`ASSISTANT_ENV_FILE`）> 默认位置。

- **旧部署不迁移**：仓库里已有 `data/`、`logs/` 或根 `.env` 时，继续使用原有的
  仓库内位置，升级不需要搬数据。`configs/*.local.yaml` 不再单独作为旧部署判据
  （应用自身会写覆盖层）；只有在统一运行根尚不存在时，才把仓库覆盖层当作预置旧
  配置的兜底。统一运行根一旦存在，应用新建文件不会让路径在选择间来回翻转。
- **全新安装（dev）**：上述痕迹都不存在时，默认使用代码目录外的统一运行根：
  Linux `$XDG_DATA_HOME/MyAIAssistant`（缺省 `~/.local/share/MyAIAssistant`）、
  macOS `~/Library/Application Support/MyAIAssistant`、Windows
  `%LOCALAPPDATA%\MyAIAssistant`；数据、配置、日志与 `.env` 都在其中。
- **开发**：在仓库根建 `.runtime/`（已 gitignore）即自动作为统一运行根，优先级
  高于平台缺省；也可显式 `ASSISTANT_RUNTIME_DIR=.runtime`。
- **生产（`ASSISTANT_PROFILE=prod`）**：不猜位置，必须显式设置
  `ASSISTANT_RUNTIME_DIR` 或四项路径，见[部署与备份](deployment.md#生产运行目录)。

一次生成首次安装所需的全部本地文件（幂等、只补缺、永不覆盖）：

```bash
python -m src.common.config_lifecycle init --all --dry-run
python -m src.common.config_lifecycle init --all
```

`--all` = 缺席的 `.env`（0600，来自 `.env.example`）+ 有模板的覆盖层
（`models.local.yaml` / `speech.local.yaml` / `image.local.yaml`）+ soul 模板 +
数据根身份标记。启动进程不会偷偷创建 `.env` 或模型配置；缺什么由
`init --all` 补齐。

## 环境变量速查

| 变量 | 作用 |
|---|---|
| `ASSISTANT_ENABLE_WEB` | 设为 `1` 启用 HTTP/WebSocket 服务（桌面与安卓连接所需；启动后端时设置） |
| `ASSISTANT_WEB_HOST` / `ASSISTANT_WEB_PORT` | Web 监听地址与端口，默认 `127.0.0.1:8800` |
| `ASSISTANT_API_TOKEN` | Web/WS 访问令牌；未设置时只允许本机 loopback 访问 |
| `ASSISTANT_WEB_CORS_ORIGINS` | 精确 origin 白名单，逗号分隔；桌面端需 `http://tauri.localhost`，安卓端需 `http://localhost` |
| `ASSISTANT_WEB_DOCS` | 设为 `1` 才注册 `/docs`、`/redoc`、`/openapi.json`（开发排查用；默认关闭，打开后仍要令牌） |
| `ASSISTANT_PROFILE` | 运行身份：`dev`（默认）、`test`、`prod` |
| `ASSISTANT_RUNTIME_DIR` | 统一运行目录；未单独指定时派生 `.env`、`configs/`、`data/`、`logs/`（新装缺省见上一节，旧部署保持原路径） |
| `ASSISTANT_POSTGRES_DSN` | PostgreSQL 连接串，默认 `postgresql://assistant:assistant@127.0.0.1:55432/assistant` |
| `ASSISTANT_POSTGRES_SCHEMA` | PostgreSQL schema，默认 `public` |
| `OPENAI_API_KEY` / `DASHSCOPE_API_KEY` 等 | 模型厂商密钥引用对应的环境变量，具体以 `configs/models.yaml` 为准 |
| `TAVILY_API_KEY` / `BRAVE_API_KEY` | `web_search` 联网搜索工具的主/备渠道密钥（可选，未配置时工具提示未配置；可写入 `.env` 或进程环境变量） |

完整模板与注释见仓库根目录的 `.env.example`；生产目录配置见[部署与备份](deployment.md#生产运行目录)。