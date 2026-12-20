# 渠道设置改造：内部稳定 ID + 可编辑显示名 + 厂商预设

> **落地差异（2026-12-20 合入后以本节为准）**：本文 §3.5、§3.7、§4.2 描述的是设计过程稿。
> 实际契约已收敛为**扁平预设**：`GET /config/channel-presets` 只返回
> `{schema_version, presets[]}`，每条 `id`/`label`/`vendor`/`base_url`/`auth`/
> `model_list{strategy, endpoint, models, confirmed}`；**没有** `protocols`、`plans`、
> `base_url_cn`/`base_url_intl`、`curated`、`note`/`docs_url`/`warning`/`terms_url`/`level`/
> `recommended` 字段，也没有「区域切换」（预设只带一个 `base_url`，需要海外域名时用户直接改表单）。
> 是否套餐只由 `label`（「… API」/「… Code / Coding」）体现，套餐与按量 API 同等平铺、不折叠、
> 不默认选中。`POST /config/providers` 仍要求客户端传 `name/base_url/api_key`，服务端不生成 ID。
> 以 `docs/api/server-api.md`、`docs/api/openapi.json` 与 `configs/channel_presets.yaml` 为唯一事实源。

> 基线：`main` = `b7ae773`（merge: 实时消息契约三端统一与每库 embedding 设计文档）。
> 性质：**只读设计与核对**，不改 `src/` / `frontend/` / `mobile/`，不提交、不推送。
> 触发问题：渠道名创建后不能改、不支持中文；用户认为主流 Agent 应用都允许改显示名，
> 代码应以变量/ID 引用；添加渠道时应提供 Kimi、DeepSeek、Qwen、GLM 预设（自定义排第一），
> 且要区分普通 API 与 Coding Plan/套餐端点。
> 本文给出：现状引用面清单（§1）、同类产品对照（§2）、推荐方案与迁移（§3）、
> 预设厂商表与官方地址核对（§4）、影响面与测试（§5）、分阶段与风险（§6）、未确认项（§7）。

---

## 0. 结论摘要

1. **问题不在"名字写死"，而在"同一个字符串同时充当主键、密钥键、模型 ref 前缀、健康键、向量空间身份"**。
   现在 `providers.<name>` 的 `name` 是**唯一主键**，且被 `^[a-z0-9_]+$` 硬性约束
   （[provider_admin.py:77](../../src/llm/provider_admin.py#L77)、[runtime_secrets.py:25](../../src/common/runtime_secrets.py#L25)），
   所以它既是"内部 ID"又是"显示名"，用户看到的英文/下划线名就是主键本身。
2. **推荐：内部 ID 不可变 + `display_name` 可编辑（支持中文）**。ID 继续承担配置键、密钥键、
   模型 ref 前缀、角色绑定、健康键、向量空间身份与 URL 路径；改名只改 `display_name`。
   这样**不需要迁移任何引用**，也不会触发向量空间换身份（§3.4 是最关键的一条）。
3. **预设厂商（自定义第一）走"数据层"新增**：新增 tracked 数据文件
   `configs/channel_presets.yaml`，不改 `provider_registry.yaml` 的冻结 schema；前端预设卡
   只预填 `display_name / id / base_url / 鉴权`，用户只填 Key 并勾选模型。
4. **套餐端点必须与普通 API 分开对待**：Kimi Code、智谱 GLM Coding Plan、阿里云百炼 Coding Plan
   都使用**独立 base URL 与独立 Key**，且三者条款均限制"仅限编程工具内使用"；百炼与智谱
   明确禁止用于自建应用后端（§4.3）。因此预设**默认只给按量 API**，套餐端点作为"高级选项"
   并附条款风险提示，不做成一键默认。

---

## 1. 现状与问题

### 1.1 用户看到的现象

- 添加渠道时必须填"渠道名称"，占位文案与提示都写着"渠道名创建后锁定"
  （[ChannelPullDialog.vue:343-347](../../frontend/src/views/settings/ChannelPullDialog.vue#L343-L347)），
  且前端强校验 `^[a-z0-9_]+$`（[ChannelPullDialog.vue:67-83](../../frontend/src/views/settings/ChannelPullDialog.vue#L67-L83)）。
- 编辑弹窗只能改 Base URL 与 Key，并再次提示"渠道名创建后锁定"
  （[ModelChannelsPanel.vue:441-478](../../frontend/src/views/settings/ModelChannelsPanel.vue#L441-L478)）。
- 渠道名直接以英文 ID 展示（`row.name`），头像取首字母
  （[ModelChannelsPanel.vue:308-320](../../frontend/src/views/settings/ModelChannelsPanel.vue#L308-L320)）。
- 预设按钮（"常用服务商"）点一下会把**渠道名设成注册表 id**、Base URL 设成 `base_url_shape`
  （[ChannelPullDialog.vue:56-61](../../frontend/src/views/settings/ChannelPullDialog.vue#L56-L61)），
  所以想用"Kimi"就得接受渠道名 `moonshot` 或手打一个英文名。

### 1.2 为什么现在锁死：渠道名当前承担的 8 类键

| # | 引用面 | 代码位置 | 改名后果 |
|---|---|---|---|
| 1 | 配置键 `providers.<name>`（tracked 与覆盖层） | [models.yaml:18-24](../../configs/models.yaml#L18-L24)、[provider_admin.py:329-344](../../src/llm/provider_admin.py#L329-L344) | 旧条目变孤儿；角色绑定全部悬空 |
| 2 | 密钥键 `runtime:providers/<name>`（secrets.local.yaml） | [runtime_secrets.py:45-62](../../src/common/runtime_secrets.py#L45-L62)、[provider_admin.py:582-590](../../src/llm/provider_admin.py#L582-L590) | Key 读不到 → 401/启动装配失败 |
| 3 | 模型 ref 前缀 `provider/model`（`model_library` 段键） | [provider_admin.py:905-914](../../src/llm/provider_admin.py#L905-L914)、[modelAdmin.ts:74-83](../../frontend/src/stores/modelAdmin.ts#L74-L83) | 模型库条目前缀失配，用途配置无法选择 |
| 4 | 角色绑定 `roles.<role> = "provider/model"` 与 `default_provider` | [providers.py:348-406](../../src/llm/providers.py#L348-L406) | 显式绑定与裸名绑定同时悬空（装载期 `RuntimeError`） |
| 5 | 能力声明键 `model_caps["provider/模型名"]` | [providers.py:409-429](../../src/llm/providers.py#L409-L429) | 能力声明失效 → 视觉/工具可用性悄悄退化 |
| 6 | 渠道级视觉覆盖键 `providers.<name>.vision` | [models.yaml:25-27](../../configs/models.yaml#L25-L27) | 覆盖丢失 |
| 7 | 健康状态键 `{provider}/{model}` 与 `{provider}/*`（持久化 JSON） | [health.py:518-521](../../src/llm/health.py#L518-L521)、[health.py:580-620](../../src/llm/health.py#L580-L620) | 冷却/错误记录失联，旧记录变垃圾 |
| 8 | 向量空间身份：`space_id = sha256(provider\|model\|dimensions\|metric\|normalization\|preprocess_version)` | [pg_vector_store.py:64-95](../../src/storage/pg_vector_store.py#L64-L95)、[recall/store.py:229-261](../../src/recall/store.py#L229-L261) | **改 provider 名 = 换一个向量空间**：旧向量全部孤立，必须重嵌（成本最高的一条） |

补充：URL 路径 `/config/providers/{name}`、`/{name}/models`、`/{name}/balance`
（[model_config.py:56-100](../../src/adapters/web/routers/model_config.py#L56-L100)）同样以名字为路径参数；
前端还用名字做 `expanded`/`balances` 映射键与 `data-testid`
（[ModelChannelsPanel.vue:40-41](../../frontend/src/views/settings/ModelChannelsPanel.vue#L40-L41)）。

**结论**：改名不是"改一个字段"，而是同时改主键、密钥键、ref 前缀、绑定、健康键与向量空间身份。
这解释了为什么当时选择"锁死"——代价最小；但代价转嫁给了用户（不可读、不可改、不能用中文）。

### 1.3 现有"名字"相关约束的准确边界

- 后端 `name` 校验：`^[a-z0-9_]+$`（[provider_admin.py:77](../../src/llm/provider_admin.py#L77)、[provider_admin.py:547-557](../../src/llm/provider_admin.py#L547-L557)）。
- 密钥存储层独立再校验一次同样的正则（[runtime_secrets.py:25](../../src/common/runtime_secrets.py#L25)、[runtime_secrets.py:52-56](../../src/common/runtime_secrets.py#L52-L56)）——
  即便想把中文塞进密钥键也过不去，这条是"必须保持 ASCII ID"的硬约束来源。
- 配置加载层对 provider 条目**只读 `base_url` 与 `api_key/api_key_ref`**，其余键忽略
  （[providers.py:331-345](../../src/llm/providers.py#L331-L345)）——这意味着**给条目追加
  `display_name`/`vendor` 不会破坏装载**，是本次改造能"只加不改"的关键前提。

---

## 2. 同类产品对照

对照口径：①内部标识与显示名是否分离；②显示名能否改/能否中文；③预设与自定义入口怎么排；
④Key 与模型选择怎么做。

| 产品 | 内部标识 | 显示名可改 / 中文 | 预设 vs 自定义入口 | Key 与模型选择 | 来源 |
|---|---|---|---|---|---|
| **Cherry Studio** | 提供商对象有"名称"+独立"提供商类型"（OpenAI/Gemini/Anthropic/Azure，文档明确"表示连接格式，不是模型名"） | 名称自由填写（示例 `MyCustomOpenAI`、`vLLM`），未限制字符集 | 预置服务商列表 + 列表下方「+ 添加」进入自定义 | 填 Base URL + API Key，点"检查"验活；模型**手动添加模型 ID**（文档路径），是否自动拉取未在该页说明 | [自定义服务商](https://docs.cherry-ai.com/pre-basic/providers/zi-ding-yi-fu-wu-shang)、[服务商与模型（移动端）](https://cherryai.com.cn/docs/zh-cn/mobile/providers-and-models/) |
| **Chatbox** | "API 提供方名称" + "API 模式"（OpenAI API 兼容 / Gemini 兼容…） | 名称自由填写（vLLM 示例直接写 `vllm`；第三方教程写中文名亦可） | 设置 → 模型提供方 → 底部「添加」 | API Key + API 主机（默认路径 `/v1/chat/completions`）；**至少手动添加一个模型**并勾选能力，文档未提供自动拉取 | [模型配置](https://docs.chatboxai.app/guides/providers.md) |
| **Open WebUI** | 连接以 **URL(+Key)** 标识，连接本身**没有显示名**；同名模型靠 `Prefix ID`（如 `groq.qwen3.6`）区分；`Advanced → Model IDs` 可覆盖上游清单 | 渠道名不可命名；模型可加前缀/覆盖 ID | Settings → Connections → 「+」→ 选 OpenAI-Compatible | URL + API Key；**默认自动检测模型**，也可手填 Model IDs；`Provider` 下拉决定 Azure/OpenRouter/vLLM 等语义 | [OpenAI 连接（含 Prefix ID、Model IDs）](https://docs.openwebui.com/getting-started/quick-start/connect-a-provider/starting-with-openai/) |
| **LobeChat** | 服务商是**内置 provider id**，显示名来自本地化文案 | provider 显示名不可改；但**模型显示名可自定义**：`model_name=display_name` | 设置 → AI 服务商 → 开关 + 凭证/代理地址 | 每个 provider 独立 API Key / Proxy URL；模型清单由内置 + `*_MODEL_LIST` 环境变量增删改显示名 | [Model List 自定义语法](https://lobehub.com/docs/self-hosting/advanced/model-list)、[多服务商使用](https://lobehub.com/ja/docs/usage/providers) |
| **NextChat** | 服务商是内置类型（OpenAI/自定义接口…），**渠道无显示名** | 无渠道名；模型名可自定义，支持 `+模型`、`@Provider` 指定来源 | 设置 → 自定义接口（每类一个端点） | 接口地址 + API Key + 自定义模型名清单（逗号分隔） | [环境变量](https://docs.nextchat.dev/quickstart/selfhost/env)、[第三方接入示例（自定义模型名）](https://ofox.io/docs/integrations/nextchat) |
| **New API**（One API 后继） | 渠道有**数字 id**（卡片显示类型编号如「#1」）+ 可编辑「渠道名称」+「服务商类型」 | 渠道名称可编辑；中文名称在中文控制台是常态用法 | 「添加渠道」先选服务商类型；渠道列表统一管理，自定义端点靠高级项 Base URL | 名称 + API Key；**模型列表勾选**（可"填入默认模型"）；Base URL/模型映射/参数覆盖在"高级配置" | [渠道管理](https://www.newapi.ai/zh/docs/guide/feature-guide/admin/channel)、[One API 使用方式（渠道页配 Key）](https://pkg.go.dev/github.com/songquanpeng/one-api) |

### 2.1 归纳出的四条共同规律

1. **ID 与显示名分离是主流**：Cherry Studio / Chatbox / New API 都允许"随便起名"，但内部
   仍用类型或数字 id 标识；Open WebUI、LobeChat、NextChat 走另一个极端——干脆不给渠道命名，
   用 URL 或 provider 类型当标识。**没有一家把用户输入的名字当作配置主键。**
2. **显示名普遍不限字符集**：中文、空格、括号都能用；真正受限的是"类型"（协议）字段。
3. **自定义入口位置两种流派**：Cherry Studio / Chatbox 把「+ 添加」放在预设列表底部；
   New API 先选类型再进表单。用户要求"自定义固定第一"，属于第三种（更直白）的做法，可行且不冲突。
4. **Key 只需要一个输入框，模型选择分两种**：能拉取的自动拉（Open WebUI），拉不到的手填 ID
   （Chatbox/Cherry Studio）。**两种都必须支持**，因为四家国产厂商的 `/models` 支持度不一致（§4）。

---

## 3. 推荐方案

### 3.1 数据模型：`id`（不可变）+ `display_name`（可编辑）

`configs/models.yaml` / `models.local.yaml` 的 `providers` 条目追加两个可选键：

```yaml
providers:
  kimi:                          # id：创建时生成，之后不可改（仍在 ^[a-z0-9_]+$ 内）
    display_name: Kimi 主力        # 显示名：可改、可中文、可空（空 = 回落 id）
    vendor: moonshot             # 预设厂商键（自定义渠道为 custom）；仅用于展示/预设来源
    base_url: https://api.moonshot.cn/v1
    api_key_ref: runtime:providers/kimi
```

- **`display_name` / `vendor` 都是纯附加键**：装载器只读 `base_url` 与 `api_key/api_key_ref`
  （[providers.py:331-345](../../src/llm/providers.py#L331-L345)），因此不改装载行为、
  不改 `config_version`、不影响 `model_caps`/`budgets`/`routing`。
- **`id` 永远 ASCII 小写**：不是为了好看，而是密钥存储层的名称正则
  （[runtime_secrets.py:25](../../src/common/runtime_secrets.py#L25)）与 URL 路径都需要它。
  中文只出现在 `display_name`。
- **`display_name` 不要求唯一**：重名时前端在标题旁显示 `id` 作为消歧后缀（如「Kimi · kimi_2」），
  避免为了唯一性反复改 ID（那会引爆 §1.2 的全部引用面）。

### 3.2 引用面统一指向 ID（本次改造"不加新引用面"）

| 引用面 | 改造后指向 | 是否变化 |
|---|---|---|
| 配置键 | `providers.<id>` | 不变（旧 name 就是 id） |
| 密钥键 | `runtime:providers/<id>` | 不变 |
| 模型 ref | `<id>/<模型名>`（`model_library`、`roles`、`model_caps`） | 不变 |
| `default_provider` / 裸名绑定解析 | `<id>` | 不变 |
| 渠道视觉覆盖 | `providers.<id>.vision` | 不变 |
| 健康状态键 | `{id}/{model}` | 不变 |
| 向量空间身份 | `VectorSpace.provider = id` | 不变（**id 稳定 ⇒ space_id 稳定**） |
| URL 路径 | `/config/providers/{id}` | 不变 |
| 新增：显示名 | `display_name` | 只进视图与 UI，不进任何键 |

**唯一新增的规则是一句纪律：`id` 创建后不可修改，重命名只允许改 `display_name`。**
后端 `PUT /config/providers/{id}` 收到 `name`/`id` 变更意图时直接 400 说明（见 §3.5）。

### 3.3 改名只改显示名：一次操作的完整链路

`PUT /config/providers/kimi {"display_name": "Kimi 主力"}`：

1. 读覆盖层 → 命中 `providers.kimi`（tracked 条目则以 local 同名覆盖条目表达，
   tracked 逐字不动，[provider_admin.py:1075-1086](../../src/llm/provider_admin.py#L1075-L1086)）。
2. 只写 `display_name` 字段 → 原子写盘。
3. **不触发** `client_factory` / `reload_hook`（模型绑定、Key、地址都没变；
   对比 `update_provider` 现有实现里只有 base_url/api_key 才影响客户端，
   [provider_admin.py:601-663](../../src/llm/provider_admin.py#L601-L663)）。
4. **不清空健康状态**（`_health.clear` 只在地址/Key 变化时调用，现状即如此）。
5. **不碰** 向量空间（§3.4）。

### 3.4 迁移方案：旧 name 作为 ID，`display_name` 默认旧 name

**零数据迁移**是首选，也符合用户给的口径：

- 读取侧：`view_providers()` 行里 `display_name = entry.get("display_name") or name`
  （[provider_admin.py:373-397](../../src/llm/provider_admin.py#L373-L397) 加一个字段）。
  旧配置、出厂 tracked 配置、手工写的 `models.local.yaml` 全部自动获得"显示名 = 旧 id"。
- 写入侧：用户第一次改名或编辑该渠道时，才把 `display_name` 落盘（惰性补写）。
- 出厂 tracked：给 `openai` / `dashscope` 补 `display_name`（如 `OpenAI`、`阿里云百炼（通义）`），
  这是**追加键**，不改任何既有键语义；是否同时补 `vendor: openai|dashscope` 见 §6 阶段划分。
- **可选的一次性迁移**（不推荐默认执行）：把 `display_name` 批量写进 `models.local.yaml`。
  好处是"落盘可见"，坏处是会给每个用户生成一份覆盖层 diff，且备份不覆盖该文件（§5.3）。
  **结论：不做批量迁移，只做读取侧默认值。**
- 中文显示名不会进入 `secrets.local.yaml`（密钥键仍是 id），所以密钥文件的 ASCII 约束不受影响。

### 3.5 后端 API 变更（全部为加法，旧客户端不破）

| 端点 | 现状 | 改造后 |
|---|---|---|
| `GET /config/providers` | 行 = `{name, base_url, api_key_set, env_var, api_key_ref, source, health}` | 追加 `id`（= name）与 `display_name`；`name` 保留为兼容别名。顶层新增可选 `presets`（也可单独端点，见下） |
| `POST /config/providers` | 必填 `{name, base_url, api_key}` | 改为 `{vendor, display_name?, name?, base_url?, api_key}`：`name` 缺省由服务端按 vendor 生成（`kimi`、`kimi_2`…，冲突自动加序号）；`base_url` 缺省由服务端按预设补齐；旧客户端继续传 `name/base_url` 仍可用（校验同现状） |
| `PUT /config/providers/{id}` | `{base_url?, api_key?}` | 追加 `display_name?`；若报体含 `name`/`id` 且与路径不一致 → 400「渠道 ID 不可修改，请改 display_name」 |
| `DELETE /config/providers/{id}` | 守卫 + 影删 + 摘密钥 | 不变 |
| `GET /config/providers/{id}/models`、`/balance` | 以 id 为路径 | 不变 |
| **新增** `GET /config/channel-presets` | — | 预设清单 `[{key, display, auth, protocols:[{name, base_url_cn, base_url_intl, note, terms_risk}], model_list:{strategy, endpoint, curated}}]`（数据源 `configs/channel_presets.yaml`，零密钥） |

关于 `provider_registry.yaml`：**不动它的 schema**（顶层键集冻结、演进只追加条目，
[registry.py:54-58](../../src/llm/registry.py#L54-L58)）。预设另开 `configs/channel_presets.yaml`，
理由：注册表的 `providers` 条目是"能力/方言知识"，而预设是"首次接入的填表引导"，
两者生命周期不同（注册表进程内冻结、随版本走；预设要能频繁随厂商地址调整）。

### 3.6 前端界面变更

| 位置 | 变更 |
|---|---|
| 添加渠道弹窗（[ChannelPullDialog.vue](../../frontend/src/views/settings/ChannelPullDialog.vue)） | 步骤 1 顶部改为预设卡网格：**第 1 张=自定义**，随后 Kimi / DeepSeek / Qwen / GLM。点卡片后：隐藏「渠道名称」必填，改为可选的「显示名称」（默认预填中文厂商名，可改）；Base URL 自动填且可展开修改；鉴权固定 Bearer。用户只剩「API Key」一个必填项 → 直接「保存并拉取模型」 |
| 渠道列表（[ModelChannelsPanel.vue](../../frontend/src/views/settings/ModelChannelsPanel.vue)） | 标题显示 `display_name`；`id` 作为副标题/悬浮提示与 `data-testid` 仍用 id（测试稳定）；编辑弹窗加「显示名称」输入，去掉"渠道名创建后锁定"文案，改为"内部 ID（kimi）不可修改，它决定密钥与模型引用；显示名随时可改" |
| 模型编辑器（[ModelEditorModal.vue:128-133](../../frontend/src/views/settings/ModelEditorModal.vue#L128-L133)） | 渠道下拉显示 `display_name`，选中值仍是 id |
| 顶栏模型切换（[ModelSelector.vue](../../frontend/src/components/ModelSelector.vue)） | 分组标题用 `display_name`，分组键仍是 id |
| 数据层（[modelAdmin.ts:37-45](../../frontend/src/stores/modelAdmin.ts#L37-L45)） | `ModelProviderRow` 追加 `display_name: string`、`vendor?: string`；normalize 时 `display_name = 服务端值 \|\| name` |

### 3.7 添加渠道的预设方案（自定义第一）

交互目标（用户原话）："自定义固定第一，然后是 Kimi、DeepSeek、Qwen、GLM，自带 URL，用户只填 Key、选模型。"

流程：

1. 打开「添加渠道」→ 五张卡：**自定义 / Kimi / DeepSeek / Qwen / GLM**（卡片标注"按量 API"，
   套餐入口折叠在"高级"里，§4.3）。
2. 选厂商 → 自动生成 `id`（`kimi` / `kimi_2`）、`display_name`（`Kimi` / `Kimi 2`）、
   `base_url`（国内默认）、`vendor`。
3. 用户只填 API Key → 「保存并拉取模型」。
4. 拉取：`GET {base_url}/models`（沿用现有活拉取，
   [provider_admin.py:951-997](../../src/llm/provider_admin.py#L951-L997)）。失败/不支持时：
   展示预设内置候选模型清单（`channel_presets.yaml` 的 `curated`，标注"候选，可能过期"），
   并保留现有"手动添加模型名"入口（[ChannelPullDialog.vue:189-203](../../frontend/src/views/settings/ChannelPullDialog.vue#L189-L203)）。
5. 勾选模型 → 补标签/价格（现状不变）→ 完成。
6. 海外用户：卡片内有「区域：国内 / 海外」切换，只切换 `base_url`（§4.2 的国内/海外差异）。

---

## 4. 厂商官方地址核对

核对日期：2026-12-20（以当时官方文档为准；厂商模型 ID 与域名变动频繁，**预设不得把模型清单当唯一来源**）。

### 4.1 预设总表（默认：按量 API）

| 预设 | 默认 base URL（国内） | 海外 | 鉴权 | 模型列表接口 | 预设候选模型（示例，仅兜底） | 官方来源 |
|---|---|---|---|---|---|---|
| **自定义** | 空，用户填 | — | Bearer | 试 `{base}/models`，失败则手填 | — | — |
| **Kimi（开放平台）** | `https://api.moonshot.cn/v1` | `https://api.moonshot.ai/v1` | `Authorization: Bearer` | **`GET /v1/models`（官方）**，返回 `id/context_length/supports_image_in/supports_reasoning` | `kimi-k3.1-pro` 等 | [开放平台对比表](https://www.kimi.com/help/kimi-code/membership-guide)、[列出模型](https://platform.kimi.com/docs/api/list-models) |
| **DeepSeek** | `https://api.deepseek.com`（官方当前只给不带 `/v1` 的形式） | 同（无独立海外域） | Bearer | **`GET /models`（官方）** | `deepseek-flash`、`deepseek-v4-pro`（官方文档当前示例名） | [首次调用 API](https://api-docs.deepseek.com/zh-cn/index.html)、[获取模型列表](https://api-docs.deepseek.com/zh-cn/api/list-models/) |
| **Qwen（阿里云百炼）** | `https://dashscope.aliyuncs.com/compatible-mode/v1`（旧域，仍可用）；推荐新域 `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1` | `https://dashscope-intl.aliyuncs.com/compatible-mode/v1`（新加坡同理有 workspace 新域） | Bearer | 官方"查询模型列表"是 **`GET /api/v1/models`**（原生路径，带分页）；`compatible-mode/v1/models` 接口存在（匿名请求返回 401 而非 404，属社区验证） | `qwen3.7-plus`、`qwen3.6-plus`、`qwen3-vl-plus` 等 | [OpenAI 兼容（含新/旧域名与地域 Key 绑定）](https://www.alibabacloud.com/help/zh/model-studio/compatibility-of-openai-with-dashscope)、[查询模型列表](https://help.aliyun.com/zh/model-studio/list-models) |
| **GLM（智谱）** | `https://open.bigmodel.cn/api/paas/v4` | `https://api.z.ai/api/paas/v4` | Bearer | `GET /api/paas/v4/models`（**社区验证，官方文档未单列**） | `glm-5.4`、`glm-5.3-flash` 等 | [智谱快速开始](https://docs.bigmodel.cn/cn/guide/start/quick-start)、[Z.AI HTTP API](https://docs.z.ai/guides/develop/http/introduction) |

### 4.2 同一厂商的国内/海外差异（必须做进预设）

- **Kimi**：开放平台国内 `api.moonshot.cn`、海外 `api.moonshot.ai`；**两平台 Key 不可混用**
  （文档明确"`platform.kimi.com` 与 `platform.kimi.ai` 的 Key 不可混用"）。
- **Qwen**：国内 `dashscope.aliyuncs.com`、海外 `dashscope-intl.aliyuncs.com`；
  北京/新加坡/香港/东京/法兰克福/弗吉尼亚各有 workspace 专属域；**API Key 按地域绑定，
  跨地域调用返回 401 `invalid_api_key`**（很易被误判为 Key 失效）。
- **GLM**：国内 `open.bigmodel.cn`、海外 `api.z.ai`；且有 **个人套餐 / 团队套餐 / 标准 API
  三类 Key 互不通用**（文档明确）。
- **DeepSeek**：官方只给单一域名 `api.deepseek.com`（另有 Anthropic 协议端点 `/anthropic`）。

### 4.3 普通 API 与 Coding Plan / 套餐：地址与鉴权不同，且条款限制使用场景

| 厂商 | 套餐名 | 套餐 OpenAI 兼容 base URL | 套餐 Anthropic 兼容 | Key | 条款风险 |
|---|---|---|---|---|---|
| Kimi | Kimi Code（会员权益） | 国内 `https://api.kimi.com/coding/v1`；海外 `https://api.kimi.ai/coding/v1` | 国内 `https://api.kimi.com/coding/` | Kimi Code 控制台单独创建（最多 5 个） | 定位为编程/开发工具接入；"接入第三方开发工具与平台"是允许口径，**用自建助手长期调用是否属于允许范围未见明文，需产品/法务确认** |
| 智谱 | GLM Coding Plan | 国内 `https://open.bigmodel.cn/api/coding/paas/v4`；海外 `https://api.z.ai/api/coding/paas/v4` | 国内 `https://open.bigmodel.cn/api/anthropic` | 套餐 Key 与标准 Key 分开管理 | **明确禁止**：额度仅限官方支持工具；不得用于自建应用/机器人/网站/SaaS 直接调用，除非另签协议 |
| 阿里云百炼 | Coding Plan（Pro） | 国内 `https://coding.dashscope.aliyuncs.com/v1`；海外 `https://coding-intl.dashscope.aliyuncs.com/v1` | `https://coding.dashscope.aliyuncs.com/apps/anthropic` | `sk-sp-` 前缀，与按量 `sk-` 不互通 | **明确禁止**：仅限编程工具内使用，禁止以 API 形式用于自动化脚本、自建应用后端或非交互式批量调用；违规可能暂停订阅/封 Key |
| DeepSeek | 无 | — | — | — | 官方仅按量计费；有第三方资料称 2026 年仍无 Coding Plan/订阅套餐（非官方来源） |

**产品含义（要点）**：

1. 预设的"Kimi / DeepSeek / Qwen / GLM"四张卡**只对应按量 API**，这是本项目（自部署个人助手）
   在条款上唯一稳妥的用法。
2. 套餐端点**不能做成默认，也不该被静默预填**：一旦用户把百炼/智谱套餐 Key 填进来，违规风险
   由用户承担且可能被封号。建议实现为"高级 → 使用套餐端点（不推荐）"，展开后显示条款原文摘要
   与链接，并要求用户勾选"我了解该套餐仅供编程工具使用"。
3. 技术上它们确实是"同厂商、不同 base URL、不同 Key"，所以数据模型必须允许**同一厂商出现多条渠道**
   （如 `kimi` 与 `kimi_coding`），而 id 唯一性天然支持这一点。

---

## 5. 影响面

### 5.1 后端

- `src/llm/provider_admin.py`：`view_providers` 增 `id`/`display_name`/`vendor`；
  `add_provider` 支持 `display_name`/`vendor` 与服务端生成 id；`update_provider` 支持 `display_name`
  且拒绝 id 变更；新增 `view_presets()`（读 `configs/channel_presets.yaml`，坏档降级空表）。
- `src/llm/providers.py`：**零改动**（附加键天然被忽略）。
- `src/common/runtime_secrets.py`：**零改动**（密钥键仍是 ASCII id）。
- `src/llm/health.py` / `src/storage/pg_vector_store.py` / `src/recall/store.py`：**零改动**
  （id 稳定 ⇒ 健康键与 space_id 稳定，这是本方案最重要的收益）。
- `src/adapters/web/routers/model_config.py`：`POST/PUT` 报体加字段；新增
  `GET /config/channel-presets`（需同步 `tests/unit/test_web_route_snapshot.py` 的路由快照）。
- `configs/models.yaml`：给 `openai`/`dashscope` 追加 `display_name`（可选 `vendor`）。
  这是 tracked 变更，需要 `docs/changelogs/server.md` 记录"追加键、不兼容=否、用户无需操作"。
- 新增 `configs/channel_presets.yaml`（数据层，零密钥，schema 自成一体，不动注册表）。

### 5.2 前端（桌面）

- `stores/modelAdmin.ts`：类型与 normalize 增 `display_name`/`vendor`；新增预设加载
  （可复用 `GET /config/channel-presets`，失败时退回现有 `registry_vendors`）。
- `ChannelPullDialog.vue`：预设卡（自定义第一）+ 区域切换 + 显示名可选。
- `ModelChannelsPanel.vue`：标题用显示名、编辑弹窗加显示名、文案改写。
- `ModelEditorModal.vue` / `ModelSelector.vue`：渠道标签用显示名。
- 安卓端：无渠道设置界面（`mobile/src/views/SettingsView.vue` 只有服务器地址与令牌），
  **不受影响**；若以后要在手机端展示渠道名，读同一个 `display_name` 即可。

### 5.3 配置与密钥、备份恢复

- 密钥文件结构不变（`providers.<id>`），`api_key` 与 `api_key_ref` 互斥纪律不变。
- `display_name` 只落在 `models.local.yaml`（覆盖层）或 tracked `models.yaml`；
  **联合备份默认排除 `*.local.yaml` 与 `secrets.local.yaml`**
  （[joint_backup.py:146-158](../../src/storage/joint_backup.py#L146-L158)、`docs/configuration.md`）。
  含义：从联合备份恢复后，用户自建的渠道显示名会回落到 id（功能无损，只是显示变回英文）。
  这正好说明"显示名是装饰性字段"的设计是安全的；如需连显示名一起恢复，走部署快照的
  `local-config` 组件（已包含 `*.local.yaml`）。
- 不新增任何密钥面：预设只带 URL，Key 仍由用户输入并落 `secrets.local.yaml`。

### 5.4 测试

必跑（按团队三端检查）：

- 后端：`python -m compileall src`、`pytest`
  - 新增/回归 `tests/unit/test_provider_admin.py`：显示名默认回落 id、改名不触发 reload、
    改 id 被拒 400、重名 id 409、旧客户端只传 `name/base_url/api_key` 仍可创建。
  - `tests/unit/test_web_route_snapshot.py`：新增 `GET /config/channel-presets` 的快照行。
- 桌面：`npm run typecheck`、`npm run test`、`npm run build`
  - `frontend/tests/channel-pull-dialog.test.ts` **需要更新**：它现在断言点预设后
    渠道名输入框变成 `openai`（[channel-pull-dialog.test.ts:69-76](../../frontend/tests/channel-pull-dialog.test.ts#L69-L76)），
    改造后应断言"预设卡顺序=自定义在首、渠道名不再必填、Base URL 自动填、只填 Key 即可提交"。
  - 新增：显示名中文输入与列表展示、`data-testid` 仍以 id 生成。
- Rust / 安卓：本改造不涉及，`cargo`/`gradle` 可不跑，但发布前仍按 CI 全量。

---

## 6. 分阶段实施建议

| 阶段 | 内容 | 依赖 | 回归范围 | 风险 |
|---|---|---|---|---|
| **P1（最小可用）** | 后端：`display_name` 读取默认 + `PUT` 支持改名 + `view` 返回 `id/display_name`；前端：列表/编辑弹窗显示名与改名；**不做预设** | 无 | `test_provider_admin.py`、桌面 typecheck/test/build | 极低（纯加法，零迁移） |
| **P2（预设）** | 新增 `configs/channel_presets.yaml` + `GET /config/channel-presets` + 前端预设卡（自定义第一、区域切换、只填 Key） | P1（需要显示名承载中文厂商名） | 路由快照、`channel-pull-dialog.test.ts` 重写 | 中：预设地址会随厂商迁移（如百炼 workspace 域），需"地址可编辑 + 拉取失败可手填"兜底 |
| **P3（套餐端点，可选）** | 高级折叠区提供 Coding Plan 端点 + 条款提示 + 勾选确认 | P2 | 同上 + 文案审查 | 中高：条款风险属产品决策，建议默认关闭、只对高级用户开放 |
| **P4（可选增强）** | 模型显示名（`display_name` 用于模型，不改 ref）；渠道排序/分组；预设候选模型定期同步机制 | P2 | 模型库相关测试 | 低，但需守住"模型名=调用参数名"的既有纪律（[modelAdmin.ts:1-10](../../frontend/src/stores/modelAdmin.ts#L1-L10)） |

**不建议做的事**：让 `id` 可改（哪怕带迁移向导）。它会同时触发密钥键、模型 ref、角色绑定、
健康键与向量空间身份五处变更；其中向量空间身份变化会强制重嵌所有知识库与对话原文，
对一个"个人自部署"产品是灾难性成本。用户要的是"能改显示名"，不是"能改主键"。

---

## 7. 风险清单

1. **有人后续把 `display_name` 当主键用**（例如写进 `roles` 或 `model_caps`）→ 引用面再次分裂。
   防线：`view_providers` 显式说明、`set_role` 只接受 id（现状已只接受 ref 首段命中合并视图的 id）、
   文档与 changelog 写明纪律。
2. **健康/事件/监控按 provider 聚合**（`monitor.py` 的 `by_provider`）——继续用 id，不改统计口径；
   中文只在 UI 层映射，避免日志与历史记录出现"同一渠道两种名字"。
3. **重名显示名**导致用户误删：删除守卫已按 id + 引用解析（[provider_admin.py:718-752](../../src/llm/provider_admin.py#L718-L752)），
   UI 必须在删除确认里同时显示 id 与显示名。
4. **删除后重建**（`kimi` → 删除 → 新建 `kimi_2`）会改变向量空间身份 → 需重嵌。
   建议在删除确认里对"绑定 embedding 角色的渠道"追加一句提示。
5. **预设地址过时**：百炼正从 `dashscope.aliyuncs.com` 迁到 workspace 专属域（旧域仍可用），
   智谱/月之暗面的套餐域名也可能调整。预设必须"可编辑 + 可拉取失败重试"，不能只靠硬编码。
6. **套餐条款**：见 §4.3。若产品决定提供套餐预设，需要明确的产品文案与免责声明，不能默认选中。
7. **tracked 默认追加 `display_name`** 会让"出厂配置"带中文；这是可接受的（仅展示），
   但要确认三端对外文档与截图同步更新。

---

## 8. 未确认项（需产品/后续核对）

1. **Kimi Code 用于自建助手是否合规**：官方只写了"接入第三方开发工具与平台"，未逐字说明非编程类
   应用是否可以；需产品确认后再决定是否开放套餐预设。
2. **Kimi Code 端点是否支持 `GET /models`**：官方页面只给了 chat/responses/messages 示例，
   未列模型列表接口 → 预设应走"内置 6 个模型 ID 候选 + 手填"。
3. **智谱标准端点 `/api/paas/v4/models`**：仅社区资料验证，官方文档未单列；预设需保留手填兜底。
4. **百炼 `compatible-mode/v1/models` 的正式支持度**：匿名请求返回 401（说明路由存在），
   但官方"查询模型列表"主推 `GET /api/v1/models`（原生路径、带分页）；两条路径的返回结构不同，
   现有 `list_models` 只解析 `data[].id`，需要在实现阶段实测一次。
5. **百炼"北京"行在官方文档中的 workspace 域**存在排版疑似笔误（同一示例里出现
   `ap-southeast-1`），实际应以控制台"业务空间详情"为准 → 预设文案提示用户从控制台复制。
6. **DeepSeek 是否仍无 Coding Plan**：结论来自二手资料（2026-10 前后）；官方价格页只列按量模型，
   但未找到官方"我们不提供订阅"的表述。
7. **DeepSeek `/v1` 后缀**：历史文档曾写"也可用 `https://api.deepseek.com/v1`"，
   当前官方首次调用页只给不带 `/v1` 的形式；旧写法是否仍兼容未在当前文档声明，
   预设一律用官方当前写法。
8. **Kimi 开放平台的两个 Key 池**：官方"列出模型"页写明 `platform.kimi.com` 与 `platform.kimi.ai`
   的 Key 不可混用，但"开放平台 Key"与"Kimi Code 套餐 Key"是否也完全隔离，未见逐字表述。
7. **Cherry Studio 是否支持在自定义服务商中自动拉取模型**：抓到的文档只描述"手动添加模型 ID"，
   自动拉取能力未确认（不影响本方案结论）。

---

## 9. 参考来源

**同类产品**

- Cherry Studio：[自定义服务商](https://docs.cherry-ai.com/pre-basic/providers/zi-ding-yi-fu-wu-shang)、
  [服务商与模型（移动端文档）](https://cherryai.com.cn/docs/zh-cn/mobile/providers-and-models/)
- Chatbox：[模型配置](https://docs.chatboxai.app/guides/providers.md)
- Open WebUI：[OpenAI 连接（Prefix ID / Model IDs / Provider）](https://docs.openwebui.com/getting-started/quick-start/connect-a-provider/starting-with-openai/)
- LobeChat：[Model List 自定义显示名](https://lobehub.com/docs/self-hosting/advanced/model-list)、
  [多服务商使用](https://lobehub.com/ja/docs/usage/providers)
- NextChat：[环境变量](https://docs.nextchat.dev/quickstart/selfhost/env)、
  [第三方接入（自定义模型名）](https://ofox.io/docs/integrations/nextchat)
- New API：[渠道管理](https://www.newapi.ai/zh/docs/guide/feature-guide/admin/channel)；
  One API：[使用说明](https://pkg.go.dev/github.com/songquanpeng/one-api)

**厂商官方**

- Kimi：[Kimi Code 概览（含开放平台对比表、套餐端点）](https://www.kimi.com/help/kimi-code/membership-guide)、
  [列出模型（GET /v1/models）](https://platform.kimi.com/docs/api/list-models)、
  [开放平台快速开始](https://platform.kimi.ai/docs/overview)
- DeepSeek：[首次调用 API（OpenAI/Anthropic base URL）](https://api-docs.deepseek.com/zh-cn/index.html)、
  [获取模型列表](https://api-docs.deepseek.com/zh-cn/api/list-models/)、
  [查询余额](https://api-docs.deepseek.com/zh-cn/api/get-user-balance/)
- Qwen / 阿里云百炼：[OpenAI 兼容 Chat（新/旧域名、地域 Key 绑定）](https://www.alibabacloud.com/help/zh/model-studio/compatibility-of-openai-with-dashscope)、
  [查询模型列表](https://help.aliyun.com/zh/model-studio/list-models)、
  [Coding Plan 概述（端点与条款）](https://help.aliyun.com/zh/model-studio/coding-plan)、
  [Qwen Code 认证配置（coding 端点）](https://qwenlm.github.io/qwen-code-docs/en/users/configuration/auth/)
- 智谱 GLM：[快速开始（标准端点）](https://docs.bigmodel.cn/cn/guide/start/quick-start)、
  [Coding Plan 快速开始（套餐端点）](https://docs.bigmodel.cn/cn/coding-plan/quick-start)、
  [API Key 分类管理](https://docs.bigmodel.cn/cn/coding-plan/notice/api-key-management)、
  [订阅及自动续费协议（使用场景限制）](https://docs.bigmodel.cn/cn/terms/subscription-agreement)、
  [Z.AI HTTP API（海外端点）](https://docs.z.ai/guides/develop/http/introduction)、
  [Z.AI DevPack 快速开始](https://docs.z.ai/devpack/quick-start)
