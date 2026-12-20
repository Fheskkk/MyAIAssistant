# 首次安装配置状态（setup-status）契约

状态：已实现（服务端 0.11.0）。对应待办「首次安装允许空模型/空密钥」。
实现：`src/llm/setup.py`（数据面）、`src/main.py::_setup_status_source`（装配根
注入）、`src/adapters/web/routers/config.py`（HTTP 面）、
`src/adapters/web/routers/chat.py`（缺对话模型的 503）。

## 1. 目的与边界

- 首次安装允许 `.env` 为空、`models` 无渠道/无角色、没有 `models.local.yaml`；
  服务照常启动并完成数据库迁移。
- 运行所需模型缺失不再是启动错误：状态接口告诉客户端缺什么，聊天接口明确
  返回 503；用户补好配置后提示消失。
- 本接口只读、零网络、零密钥输出；它判断的是「配置是否齐全」，**不**探测上游
  模型是否真的可用（可用性探测仍走既有 `/config/capabilities/probe`、
  `/knowledge/embeddings/spaces/{id}/probe` 等）。

## 2. HTTP 契约

`GET /config/setup-status`

- 鉴权：与其它 `/config` 读端点相同（Bearer token；未配置 token 时仅 loopback）。
- 完全空配置也返回 200；不返回任何密钥值，只出现渠道名、模型名与环境变量名。
- 数据源本身不可用（装配根未注入）时返回 200 且 `ready=null`（未知），客户端
  不得把未知当成缺失。

### 2.1 顶层字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `schema_version` | int | 契约版本，当前 `1` |
| `ready` | bool \| null | 所有 required 项就绪 = `true`；否则 `false`；未知 = `null` |
| `summary` | string | 一句话摘要，可直接显示 |
| `missing` | array | 未就绪项（含 optional，逐项带 `optional: true`） |
| `required_missing` | string[] | 未就绪 required 项的 role 列表（当前 `chat`/`embedding`） |
| `items` | array | 固定用途全集，顺序 = `chat, embedding, rerank, vision` |
| `config` | object | `{source, providers[], roles{}}`；只含名称与角色引用，无密钥 |
| `checked_at` | string | UTC ISO 时间（仅供观测，客户端不必展示） |

`config.source`：`tracked`（出厂默认）/ `local`（本机覆盖层）/ `explicit`
（`ASSISTANT_MODELS_YAML` 指名文件）/ `merged`（管理桥合并视图）/ `missing` /
`invalid` / `unavailable`。

### 2.2 每一项（items / missing 元素）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `role` | string | `chat` / `embedding` / `rerank` / `vision` |
| `label` | string | 中文展示名（对话模型 / 向量模型 / 重排模型 / 图片理解模型） |
| `required` | bool | `chat`、`embedding` 为 `true`；`rerank`、`vision` 为 `false` |
| `optional` | bool | `required` 的反面（便于客户端直接判断） |
| `state` | string | `ready` / `missing` |
| `code` | string | 机器可读原因码，见下表 |
| `reason` | string | 面向用户的短说明（只含角色/渠道/变量名） |
| `provider` | string \| null | 解析到的渠道名（未解析到为 null） |
| `model` | string \| null | 解析到的模型名 |
| `fix` | string | 修复建议；`ready` 时为空串 |

`code` 取值：

| code | 含义 |
| --- | --- |
| `ok` | 已就绪 |
| `role_not_configured` | `roles.<role>` 未绑定 |
| `provider_not_found` | 绑定渠道不存在（已删除/悬空） |
| `provider_ambiguous` | 裸模型名且多渠道无 `default_provider` |
| `provider_incomplete` | 渠道缺 `base_url` 或条目不是映射 |
| `api_key_missing` | 渠道未配置 Key，或 `${VAR}` 对应环境变量为空 |
| `api_key_invalid` | `api_key`/`api_key_ref` 形态非法（互斥、命名空间等） |
| `role_invalid` | 角色值不是字符串（渠道维度绑定不受支持） |
| `config_unavailable` | 还没有任何可用渠道（`providers` 为空） |
| `config_invalid` | 配置文件缺失/格式错误/版本不受支持 |

### 2.3 空配置示例（字段已按实现裁剪）

```jsonc
{
  "schema_version": 1,
  "ready": false,
  "summary": "还缺：对话模型、向量模型",
  "missing": [
    {
      "role": "chat",
      "label": "对话模型",
      "required": true,
      "optional": false,
      "state": "missing",
      "code": "config_unavailable",
      "reason": "还没有可用渠道（providers 为空），请先添加模型渠道",
      "provider": null,
      "model": null,
      "fix": "在设置页绑定对话模型（渠道 + 模型名），并填写该渠道的 API Key"
    }
    // embedding / rerank / vision 同构；required_missing = ["chat","embedding"]
  ],
  "required_missing": ["chat", "embedding"],
  "items": [
    /* 固定四项，顺序 chat / embedding / rerank / vision；
       missing 是 items 中 state != ready 的子集 */
  ],
  "config": {"source": "tracked", "providers": [], "roles": {}},
  "checked_at": "2026-12-20T02:33:17+00:00"
}
```

典型 `reason` 文案：

- 缺角色：`未绑定对话模型（roles.chat 缺席）`
- 缺环境变量：`缺少环境变量 OPENAI_API_KEY`
- 缺运行时密钥：`缺少运行时密钥 runtime:providers/openai`
- 渠道悬空：`绑定的渠道 deleted 不在渠道列表中（可能已被删除）`

## 3. 启动与运行行为

| 场景 | 启动 | `GET /config/setup-status` | `POST /chat` | 检索 |
| --- | --- | --- | --- | --- |
| 空 `.env` + 空模型配置 | 正常（完成迁移） | `ready=false`，`chat`/`embedding` missing | 503 `model_not_configured` | 关键词可用，向量标注不可用 |
| 只缺对话模型 | 正常 | `ready=false`，`chat` missing | 503 | 关键词可用 |
| 只缺向量模型 | 正常 | `ready=false`，`embedding` missing | 正常 202 | 关键词可用，向量标注不可用 |
| 必需模型齐备 | 正常 | `ready=true`（optional 可仍 missing） | 正常 202 | 混合检索 |

- 不伪造模型客户端：缺对话模型时装配根使用 `UnconfiguredChatClient` 占位，
  真正调用会抛 `ModelNotConfiguredError`；HTTP 层在消息落账前就转成 503，正常
  途径不会走到占位调用。
- 配置修好后由既有热载（设置页写覆盖层 → provider 管理桥热载）换入真实客户端，
  无需重启；状态接口随即 `ready=true`，客户端可据此收起提示。

### 3.1 聊天 503 报文

```json
{
  "error": "model_not_configured",
  "code": "model_not_configured",
  "reason": "未绑定对话模型（roles.chat 缺席）",
  "setup_status": "/config/setup-status"
}
```

HTTP 503。缺对话模型时**不落用户消息**（避免产生无法回答的历史）；斜杠命令与
`interactive_action` 确认不依赖模型，仍按原语义处理。

### 3.2 检索降级标注

- `GET /recall/status` 的 `conversation_index` 增量键：
  `embedding_configured`（bool）、`vector_search`（`ready` / `initializing` /
  `unavailable`）、缺向量模型时 `embedding_reason`。
- `GET /config/capabilities` 的 `retrieval` 段（以及
  `GET /config/rerank` 同源状态）增量键：`embedding_configured`、
  `vector_search`、缺向量模型时 `embedding_reason`。
- 关键词腿（BM25）始终可用；向量腿不可用不等于检索不可用。

## 4. 客户端对接建议

- 启动/重连后先调 `GET /config/setup-status`：`ready === false` 时在聊天页顶部
  显示醒目提示，按 `required_missing` 渲染「对话模型 / 向量模型」缺失；`optional`
  项以次级样式展示（可折叠）。
- 提示按钮可直达设置页对应用途；`fix` 可直接作为按钮说明。
- `POST /chat` 收到 503 `model_not_configured` 时展示同一提示（不要当网络错误
  重试）；用户保存配置后重新拉一次 status，`ready=true` 即收起提示。
- `ready === null` 视为未知：不显示阻塞提示，也不隐藏聊天入口（旧服务端兼容）。
- 不要展示 `config.roles` 的原始值作为密钥线索——其中只有模型引用，不含密钥。
