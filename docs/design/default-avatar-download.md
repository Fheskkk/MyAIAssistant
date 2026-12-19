# 初始形象「日和」首次启动后台下载（服务端）

状态：服务端实现完成；出厂配置**未启用**，等待产品/法务补齐可自动下载的固定包与校验值。
代码：`src/companion/default_avatar.py`、`src/adapters/web/routers/companion.py`。
测试：`tests/companion/test_default_avatar.py`、`tests/integration/test_companion_default_avatar_http.py`。

## 1. 目标与边界

- 应用第一次启动时在服务端后台下载初始形象，不阻塞对话与界面。
- 模型文件与压缩包**不进仓库**；运行时下载，按配置的大小与 SHA-256 校验。
- 下载、结构校验、原子发布完全复用现有 `avatar_import.import_avatar_zip`：
  - 先解压到 `avatars/` 根下的隐藏临时目录（`.default-avatar-*`，扫描天然忽略）；
  - ZIP 路径/条目类型/文件数/总量/压缩比与 `avatar.json`/`model_entry`/
    `FileReferences` 规则复用现有实现；
  - 校验通过后 `os.replace` 原子发布为 `avatars/<id>`，永不覆盖既有目录。
- 本服务不接收客户端传入的下载地址；客户端只能选择“确保开始 / 跳过 / 手动重试”。

## 2. 配置（`configs/companion.yaml`）

```yaml
default_avatar:
  enabled: false
  id: hiyori
  display_name: "日和"
  version: ""
  download_url: ""
  size_bytes: 0
  sha256: ""
  license: "Live2D Cubism Sample Data Terms of Use"
  license_url: "https://www.live2d.com/eula/live2d-sample-model-terms_en.html"
  author: "Live2D Inc."
  source_url: "https://www.live2d.com/en/learn/sample/momose-hiyori/"
```

| 键 | 语义 |
| --- | --- |
| `enabled` | 总开关。`false` = 不自动下载，接口返回 `idle` + `reason=disabled` |
| `id` | 目录名/形象 id，必须是安全目录名，且与包内 `avatar.json` 的 `id` 一致 |
| `display_name` | 展示名 |
| `download_url` | 只接受 `https://`；`127.0.0.1`/`localhost` 回环地址额外允许 `http://`（本地假源测试/内网自建） |
| `size_bytes` | 下载包字节数；下载中超过即中止，完成后必须完全相等 |
| `sha256` | 下载包 SHA-256（64 位小写十六进制）；不符即删除临时文件并计为失败 |
| `version` | 包版本标识，写入 `SOURCE.txt` 便于对账 |
| `license` | 许可名称，写入 `LICENSE.txt` 与 `avatar.json` 可选键 `license` |
| `license_url` | 许可原文链接（可选，写入来源信息） |
| `author` | 作者/权利方，写入来源信息与 `avatar.json` 可选键 `author` |
| `source_url` | 来源页面（启用时必须是 https） |

本机差异只写 `configs/companion.local.yaml`（子块逐键合并，不丢出厂许可/来源信息）；
tracked 面保持出厂默认。配置更新后运行
`python -m src.common.config_lifecycle check`：启用但缺 URL/大小/哈希/许可/来源会
报告待处理项。

### 当前阻塞项（未编造值）

出厂 `enabled: false`，因为以下事实无法在本仓库内确认：

1. 官方样例数据页面（`https://www.live2d.com/en/learn/sample/momose-hiyori/`）要求
   接受使用条款后由用户下载，没有可自动直连的稳定文件 URL；
2. 官方没有发布该样例包的 SHA-256，`size_bytes`/`sha256` 无法凭空填写；
3. 官方样例包**不含**本服务要求的 `avatar.json`（目录注册权威），需要产品/法务
   确认后发布一个可导入的固定 ZIP（或提供受控转换产物）；
4. 自动下载属于分发行为，需要确认已满足 Live2D 样例数据的使用条款与署名要求。

在上述 1–4 确认前，`download_url`/`size_bytes`/`sha256` 保持为空，避免把未经验证
的地址或哈希写进产品。

## 3. HTTP 契约

所有端点沿用 web 感官的 Bearer Token 认证；`default_avatar_service` 缺席时统一
`503 {"error":"default_avatar_unavailable"}`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/companion/default-avatar/status` | 查询状态（只读，不触发下载） |
| POST | `/companion/default-avatar/ensure` | 确保开始（幂等，重复调用不重复下载） |
| POST | `/companion/default-avatar/skip` | 跳过并持久生效（幂等） |
| POST | `/companion/default-avatar/retry` | 手动重试/清除跳过（幂等；配置不完整 → 409） |

### 3.1 状态模型

```json
{
  "status": "idle",
  "avatar_id": "hiyori",
  "display_name": "日和",
  "configured": false,
  "enabled": false,
  "source_version": "",
  "progress": {"downloaded_bytes": 0, "total_bytes": 0, "percent": 0.0},
  "attempts": 0,
  "max_attempts": 6,
  "next_retry_at": null,
  "retry_exhausted": false,
  "error": null,
  "reason": "disabled",
  "skipped": false,
  "auto_activated": false,
  "updated_at": null,
  "started_at": null,
  "completed_at": null,
  "last_attempt_at": null,
  "last_error_at": null,
  "configuration_error": null
}
```

- `status ∈ idle | downloading | ready | failed | skipped`；
- `progress.percent` 按配置的 `size_bytes` 计算（0–100）；
- `error = {code, message}`，稳定短码包括：
  `http_status`、`network_error`、`size_mismatch`、`checksum_mismatch`、
  `invalid_avatar_archive`、`storage_error`、`interrupted`、`download_failed`；
- `reason`：`avatar_present`、`avatars_present`、`active_skin_set`、`user_skipped`、
  `disabled`、`not_configured`、配置问题码、`downloaded_activated` 等；
- `next_retry_at`：下一次自动重试时间（UTC ISO8601）；`null` = 不计划重试；
- `retry_exhausted`：连续失败达到 `max_attempts`（6）后为 `true`，此后只能
  `POST retry` 或 `POST skip`。

### 3.2 错误码

| 场景 | 状态码 | body |
| --- | --- | --- |
| 服务未装配（无形象注册表/装配失败） | 503 | `{"error":"default_avatar_unavailable"}` |
| `retry` 时下载源未启用或字段不完整 | 409 | `{"error":"default_avatar_unconfigured","detail":"..."}` |
| 配置关闭/未配置时的 `ensure` | 200 | 当前状态（`enabled=false`/`configured=false` + `reason`） |
| `skip` 已就绪 | 200 | 当前 `ready` 状态（不改写） |
| `retry` 已就绪/下载中 | 200 | 当前状态（幂等） |
| 路径/方法错误 | 405/404 | FastAPI 标准响应 |

## 4. 状态机与重试

```
idle ──ensure──► downloading ──成功──► ready
                     │
                     ├─失败─► failed ──退避等待──► downloading
                     │           │
                     │           ├─连续失败 6 次──► failed（不再自动重试）
                     │           └─用户 retry──► idle ──► downloading
                     └─用户 skip──► skipped（持久）
```

- 退避：第 n 次失败后等待 `min(30 × 2^(n-1), 86400)` 秒，叠加 ±10% 抖动，
  下限 30s、上限 24h；
- 连续失败 6 次后停在 `failed`，`next_retry_at=null`，`retry_exhausted=true`；
- 手动 `retry` 清空 `attempts` 与 `skipped`，重新开始；
- `skip` 取消在飞下载并持久写入 `skipped`；之后 `ensure` 不再自动开始。

## 5. 持久化与重启恢复

- 状态文件：`<data_root>/state/default_avatar.json`（同目录 tmp + `os.replace`
  原子替换；随备份的 `state/` 目录一起走）；
- 持久字段：`status`、`attempts`、`next_retry_at`、`error`、`reason`、`skipped`、
  `auto_activated`、进度与时间戳；
- 重启时：
  - `downloading` 残留 → `failed` + `error.code=interrupted`（可 ensure/retry 续跑）；
  - `ready` 但 `avatars/<id>` 已不存在 → 回到 `idle`；
  - `skipped` 与 `failed` 原样恢复；
- 隐藏临时目录 `.default-avatar-*` 启动时清理；扫描/列表天然忽略。

## 6. 不覆盖用户选择

1. `avatars/<id>` 已存在（含坏目录）→ `ready` + `reason=avatar_present`，不重下、不覆盖；
2. `avatars/` 存在任何非隐藏目录，或 `active_skin` 非空 → `skipped` +
   `reason=avatars_present|active_skin_set`，不下载；
3. 下载期间用户导入/启用别的形象 → 本次下载允许完成，但发布后不自动切换；
4. 自动激活仅一次，且必须同时满足：
   - 开始下载时 `avatars/` 为空、`active_skin` 为空（全新安装）；
   - 发布后仍只有该形象、`active_skin` 仍为空；
   - 状态里此前从未 `auto_activated`。
   否则只发布、不激活；用户可继续用既有 `POST /companion/avatars/{id}/activate`。

## 7. 数据与许可

- 下载包只在隐藏临时目录存在；校验失败/取消/崩溃都不发布，列表不可见；
- 发布后写：
  - `LICENSE.txt`：形象、版本、作者、许可名称、许可链接、来源页面、下载校验说明；
  - `SOURCE.txt`：来源页面、作者、下载版本、`sha256:<hash>`；
  - `avatar.json` 仅在键缺席时追加 `license` / `author` / `source_url`
    （用户自带值优先；现有 manifest 校验忽略未知键，不破坏校验）。
- 本流程不写入模型文件本身到仓库，也不把压缩包提交进 git。

## 8. 兼容性

- 新增端点与配置子块，均为增量；旧客户端不看新端点不受影响；
- 新客户端连旧服务端：四个端点 404，客户端按“服务端不支持”降级；
- 数据库无迁移；`avatars/` 目录结构与既有注册权威不变；
- 出厂 `enabled:false` 时服务零下载、零写入（除启动恢复已有状态外），
  与当前“无人和形象时 `/companion/config` 503”行为一致。
