# 初始形象「日和」首次启动后台下载（服务端）

状态：服务端实现完成并已启用官方样例数据下载。
代码：`src/companion/default_avatar.py`、`src/companion/avatar_import.py`、`src/adapters/web/routers/companion.py`。
测试：`tests/companion/test_default_avatar.py`、`tests/companion/test_default_avatar_official_package.py`、`tests/integration/test_companion_default_avatar_http.py`。

## 1. 目标与边界

- 应用第一次启动时在服务端后台下载初始形象，不阻塞对话与界面。
- 模型文件与压缩包**不进仓库**；运行时从 Live2D 官方样例数据地址下载，按配置的大小与 SHA-256 校验。
- 下载、结构校验、原子发布复用 `avatar_import.import_avatar_zip`：
  - 先解压到 `avatars/` 根下的隐藏临时目录（`.default-avatar-*`，扫描天然忽略）；
  - 官方样例包有多个顶层目录且没有 `avatar.json`，因此**只对内置默认形象**使用
    `AvatarManifestPreset`：选定单一顶层目录、按已知元数据生成 `avatar.json`；
  - 用户手动上传（`preset=None`）仍走原有单根/自带 manifest/VTS 严格规则，未放宽；
  - 校验通过后 `os.replace` 原子发布为 `avatars/<id>`，永不覆盖既有目录。
- 本服务不接收客户端传入的下载地址；客户端只能选择“确保开始 / 跳过 / 手动重试”。
- 用户已有自定义形象或已设置 `active_skin` 时，仍下载并注册内置形象作为可选项；
  用户选择只影响“是否自动切换”，不阻止下载。

## 2. 条款事实（仅陈述，不构成法律意见）

页面：
- [Live2D Cubism Sample Data Terms of Use](https://www.live2d.com/eula/live2d-sample-model-terms_en.html)（Version 1.7，2026-01-29）
- [Free Material License Agreement](https://www.live2d.com/eula/live2d-free-material-license-agreement_en.html)
- [Hiyori Momose 样例数据页](https://www.live2d.com/en/learn/sample/momose-hiyori/)

与本次下载直接相关的事实：

1. **同意方式**：Free Material License Agreement 写明
   “By checking the box with links to this Agreement, clicking ‘accept’ or by
   downloading, installing or using the Material …, you are agreeing …”。
   样例数据页同时写明使用需同意 Free Material License Agreement 与
   Sample Data Terms of Use。
2. **使用与改动**：2.1.3 对 Live2D Original Character 授权
   “use, alter and Distribute … for Purpose of Use only”。
3. **商用范围**：2.1.3.1 对 General User / Small-Scale Enterprise
   （最近财年或过去一年销售额低于 1000 万日元）的 Purpose of Use 为
   “irrespective of commercial or Non-commercial purposes”；2.1.3.2 对
   其他主体仅限 Internal or Supervision Purpose（特定推广需 Live2D 书面批准）。
4. **禁止再分发**：4.1.1 “Except as expressly permitted in this Agreement,
   the Customer may not Redistribute all or part of the Material to third party.”
   即禁止把模型本体复制分发给第三方；本项目不在仓库/安装包中托管模型。
5. **日和角色限制**：Sample Data Terms of Use 对 Miara、Hiyori Momose 等写明
   “No changes of any kind to the design of this character are permitted.”
   本流程不改模型/角色设计，只生成 `avatar.json` 元数据。
6. **署名要求**：使用 Live2D Original Character 的作品需展示指定版权声明。
   长文本版本原文：
   “This content uses sample data owned and copyrighted by Live2D Inc. The
   sample data are utilized in accordance with terms and conditions set by
   Live2D Inc. This content itself is created at the author’s sole discretion.”
   简短版本：“This content uses sample data owned and copyrighted by Live2D Inc.”
   服务端把长文本写入形象目录的 `LICENSE.txt`；界面展示/首次启动条款提示属于
   桌面/安卓 UI 范围，本次未实现。

对本实现的含义（事实层面）：代码只请求 Live2D 官方地址，模型落在该用户自己的
数据目录并只服务该用户自己的客户端；仓库和发布包不分发模型本体，因此不属于
条款 4.1.1 所指的“向第三方再分发”。条款没有单独写“自动化下载”四个字；是否
还需要在首次启动前增加显式同意界面，属于产品/法务确认项，本文不代为判断。

## 3. 官方直链与校验值（2026-12-19 实测）

- 地址：`https://cubism.live2d.com/sample-data/bin/hiyori/hiyori_zh-Hans.zip`
- 获取方式：样例页 `Download` 按钮由官方 `download.js` 拼出上述静态地址；
  无需登录、无需点击确认、无 query 签名/过期参数。
- 实测响应：HTTP 200，**无重定向**；`Content-Type: application/zip`；
  `Content-Length: 46203600`；`Cache-Control: no-cache, no-store`；Cloudflare。
- SHA-256：`598ca2e9aeae2ec3d40fd7fdc7a1a66989aa621c34ffabbc4f6dfee14577a7bf`
- 大小：`46,203,600` 字节；连续下载两次逐字节一致。
- 官方可能更新同一 URL 的包内容；因此校验值写死，内容变化会安全失败，
  不会覆盖已有形象，由产品确认新包后再更新配置。

### 包结构（实测）

ZIP 有两个顶层目录，均**没有** `avatar.json`：

```
hiyori_pro/...
hiyori_free/
  ReadMe.txt
  hiyori_free_t03.can3
  hiyori_free_t08.cmo3
  runtime/
    hiyori_free_t08.model3.json      ← 实际模型入口
    hiyori_free_t08.moc3
    hiyori_free_t08.physics3.json
    hiyori_free_t08.cdi3.json
    hiyori_free_t08.2048/texture_00.png
    motion/hiyori_m01..m08.motion3.json
```

内置默认形象选择 `hiyori_free`（Free Plan 运行时，1 张贴图、8 个动作，资源更轻）；
`hiyori_pro` 整根忽略。发布后目录只保留所选根的内容：

```
avatars/hiyori/
  avatar.json                        ← 程序按已知元数据生成
  runtime/hiyori_free_t08.model3.json
  runtime/hiyori_free_t08.moc3
  runtime/...（贴图、动作、物理等）
  LICENSE.txt / SOURCE.txt
```

生成的最小 `avatar.json`：

```json
{
  "id": "hiyori",
  "display_name": "日和",
  "model_dir": "hiyori",
  "model_entry": "runtime/hiyori_free_t08.model3.json",
  "canvas": {"scale": 1.0, "x": 0, "y": 0},
  "params": {
    "angle_x": "ParamAngleX",
    "angle_y": "ParamAngleY",
    "mouth_open": "ParamMouthOpenY"
  },
  "states": {"idle": {"group": "Idle", "index": 0}},
  "emotions": {},
  "hit_areas": ["Body"],
  "license": "Live2D Cubism Sample Data Terms of Use / Free Material License Agreement",
  "author": "插画：Kani Biimu；模型：Live2D Inc.",
  "source_url": "https://www.live2d.com/en/learn/sample/momose-hiyori/",
  "source": {
    "type": "live2d_sample",
    "archive_root": "hiyori_free",
    "version": "hiyori_free_t08"
  }
}
```

## 4. 配置（`configs/companion.yaml`）

```yaml
default_avatar:
  enabled: true
  id: hiyori
  display_name: "日和"
  version: "hiyori_free_t08"
  download_url: "https://cubism.live2d.com/sample-data/bin/hiyori/hiyori_zh-Hans.zip"
  size_bytes: 46203600
  sha256: "598ca2e9aeae2ec3d40fd7fdc7a1a66989aa621c34ffabbc4f6dfee14577a7bf"
  archive_root: "hiyori_free"
  model_entry: "runtime/hiyori_free_t08.model3.json"
  license: "Live2D Cubism Sample Data Terms of Use / Free Material License Agreement"
  license_url: "https://www.live2d.com/eula/live2d-sample-model-terms_en.html"
  author: "插画：Kani Biimu；模型：Live2D Inc."
  source_url: "https://www.live2d.com/en/learn/sample/momose-hiyori/"
```

| 键 | 语义 |
| --- | --- |
| `enabled` | 总开关。`false` = 不自动下载，接口返回 `idle` + `reason=disabled` |
| `id` | 目录名/形象 id，必须是安全目录名 |
| `display_name` | 展示名 |
| `download_url` | 只接受 `https://`；回环地址额外允许 `http://`（本地假源测试/内网自建） |
| `size_bytes` | 下载包字节数；下载中超过即中止，完成后必须完全相等 |
| `sha256` | 下载包 SHA-256（64 位小写十六进制） |
| `version` | 包版本标识，写入 `SOURCE.txt` 与生成 manifest 的 `source.version` |
| `archive_root` | 官方多根包中要导入的单一顶层目录（仅内置默认形象；与 `model_entry` 成对） |
| `model_entry` | 相对 `archive_root` 的 `model3.json` 路径（仅内置默认形象） |
| `license` | 许可名称，写入 `LICENSE.txt` 与 `avatar.json` 可选键 `license` |
| `license_url` | 许可原文链接（可选） |
| `author` | 作者/权利方，写入来源信息与 `avatar.json` 可选键 `author` |
| `source_url` | 来源页面（启用时必须是 https） |

本机差异只写 `configs/companion.local.yaml`（子块逐键合并，不丢出厂许可/来源信息）。
配置更新后运行 `python -m src.common.config_lifecycle check`。

## 5. HTTP 契约

所有端点沿用 web 感官的 Bearer Token 认证；`default_avatar_service` 缺席时统一
`503 {"error":"default_avatar_unavailable"}`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/companion/default-avatar/status` | 查询状态（只读，不触发下载） |
| POST | `/companion/default-avatar/ensure` | 确保开始（幂等，重复调用不重复下载） |
| POST | `/companion/default-avatar/skip` | 跳过并持久生效（幂等） |
| POST | `/companion/default-avatar/retry` | 手动重试/清除跳过（幂等；配置不完整 → 409） |

### 5.1 状态模型

```json
{
  "status": "idle",
  "avatar_id": "hiyori",
  "display_name": "日和",
  "configured": true,
  "enabled": true,
  "source_version": "hiyori_free_t08",
  "progress": {"downloaded_bytes": 0, "total_bytes": 46203600, "percent": 0.0},
  "attempts": 0,
  "max_attempts": 6,
  "next_retry_at": null,
  "retry_exhausted": false,
  "error": null,
  "reason": null,
  "skipped": false,
  "auto_activated": false,
  "removed_by_user": false,
  "manual_restore": false,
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
- `error = {code, message}`，稳定短码：
  `http_status`、`network_error`、`size_mismatch`、`checksum_mismatch`、
  `invalid_avatar_archive`、`storage_error`、`interrupted`、`download_failed`；
- `reason`：`avatar_present`、`user_skipped`、`deleted_by_user`、`disabled`、
  `not_configured`、配置问题码、`downloaded_activated`、`downloaded_active_exists`、
  `downloaded_other_avatar_present`、`downloaded_not_activated_manual_restore` 等；
- `next_retry_at`：下一次自动重试时间（UTC ISO8601）；`null` = 不计划重试；
- `retry_exhausted`：连续失败达到 6 次后为 `true`，此后只能 `POST retry` 或 `POST skip`；
- `removed_by_user`：用户主动删除内置形象的持久墓碑；只有 `retry` 清除；
- `manual_restore`：本次下载来自用户显式恢复，成功后不自动切换。

### 5.2 相关形象接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/companion/avatars` | 列表含 `default_avatar_id`；日和下载后无论是否激活都出现 |
| DELETE | `/companion/avatars/{id}` | 活动形象 → 409 `avatar_in_use`（不自动切换/不改状态/不删文件） |
| POST | `/companion/avatars/deactivate` | 关闭虚拟形象：清空 `active_skin`，不删目录 |

### 5.3 错误码

| 场景 | 状态码 | body |
| --- | --- | --- |
| 服务未装配（无形象注册表/装配失败） | 503 | `{"error":"default_avatar_unavailable"}` |
| `retry` 时下载源未启用或字段不完整 | 409 | `{"error":"default_avatar_unconfigured","detail":"..."}` |
| 配置关闭/未配置时的 `ensure` | 200 | 当前状态（`enabled=false`/`configured=false` + `reason`） |
| `skip` 已就绪 | 200 | 当前 `ready` 状态（不改写） |
| `retry` 已就绪/下载中 | 200 | 当前状态（幂等） |
| 路径/方法错误 | 405/404 | FastAPI 标准响应 |

## 6. 状态机与重试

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

## 7. 持久化与重启恢复

- 状态文件：`<data_root>/state/default_avatar.json`（同目录 tmp + `os.replace`
  原子替换；随备份的 `state/` 目录一起走）；
- 持久字段：`status`、`attempts`、`next_retry_at`、`error`、`reason`、`skipped`、
  `auto_activated`、进度与时间戳；
- 重启时：
  - `downloading` 残留 → `failed` + `error.code=interrupted`（可 ensure/retry 续跑）；
  - `ready` 但 `avatars/<id>` 已不存在 → 回到 `idle`；
  - `skipped` 与 `failed` 原样恢复；
- 隐藏临时目录 `.default-avatar-*` 启动时清理；扫描/列表天然忽略。

## 8. 已有形象 / 用户选择 / 删除

### 8.1 已有形象不阻止下载

1. `avatars/<id>` 已存在（含坏目录）→ `ready` + `reason=avatar_present`，不重下、不覆盖；
2. `avatars/` 有其它形象或 `active_skin` 非空 → **仍下载并注册** `avatars/hiyori`，
   作为列表中的可选项出现；
3. 是否自动切换只看“全新安装”条件：
   - 开始下载时 `avatars/` 为空、`active_skin` 为空；
   - 发布后仍只有该形象、`active_skin` 仍为空；
   - 状态里此前从未 `auto_activated`，且本次不是「恢复默认形象」。
   否则只发布、不激活，`reason` 区分：
   - `downloaded_active_exists`：用户已有当前形象；
   - `downloaded_other_avatar_present`：已有其它形象但未选中；
   - `downloaded_not_activated_manual_restore`：用户点「恢复默认形象」后下载完成，
     不替用户切过去；
   - `downloaded_activated`：全新安装自动激活；
   - `downloaded_already_activated_once` / `downloaded_activation_failed`：边界情况。
4. 下载期间用户导入/启用别的形象 → 允许本次下载完成，但发布后不自动切换。

### 8.2 显式跳过与删除

- `POST /companion/default-avatar/skip`：持久 `skipped`，之后 `ensure` 不自动开始；
  手动 `retry` 可恢复。
- `DELETE /companion/avatars/{id}`：
  - 目标等于当前 `active_skin` → `409 avatar_in_use`，中文提示“这个形象正在使用，
    请先切换到其他形象或关闭虚拟形象后再删除”，**不自动切换、不改状态、不删文件**；
  - 删除内置默认形象成功 → 状态写 `removed_by_user=true`、`status=skipped`、
    `reason=deleted_by_user`；列表/资源清单立即消失；
  - 重启、`ensure` 都不会复活；只有用户显式 `POST retry`（恢复默认形象）才清除
    墓碑并重新下载，下载完成后不自动切换；
  - 全新数据根没有状态文件 → 按全新安装处理，可以自动下载；已有数据根的状态文件
    随备份保留，升级不复活已删除形象。
- `POST /companion/avatars/deactivate`：关闭虚拟形象（清空 `active_skin`），不删目录；
  关闭后聊天、语音不受影响，原活动形象变为可删除。

### 8.3 客户端同步

- `GET /companion/avatars` 返回 `default_avatar_id`；日和下载完成后无论是否激活都会
  出现在 `avatars` 列表中，设置页可预览/切换；
- `GET /companion/resources/manifest` 按目录扫描，包含日和模型入口与引用文件；
- 删除内置形象后，客户端应清空该服务端的资源缓存（桌面设置页删除成功后会调用
  `clearResourceCache`），并刷新列表/状态卡，避免“服务端已删、客户端还缓存”。

## 9. 数据与许可

- 下载包只在隐藏临时目录存在；校验失败/取消/崩溃都不发布，列表不可见；
- 发布后写：
  - `LICENSE.txt`：形象、版本、作者、许可名称、许可链接、来源页面、下载校验说明，
    以及 Live2D 要求的英文版权声明长文本；
  - `SOURCE.txt`：来源页面、作者、下载版本、`sha256:<hash>`；
  - `avatar.json`：内置默认形象由 `AvatarManifestPreset` 生成，含 `license` /
    `author` / `source_url` 与 `source` 元数据；用户自带值不经过该路径。
- 本流程不把模型文件或压缩包提交进 git。

## 10. 兼容性

- 新增端点与配置子块，均为增量；旧客户端不看新端点不受影响；
- 新客户端连旧服务端：四个端点 404，客户端按“服务端不支持”降级；
- 数据库无迁移；`avatars/` 目录结构与既有注册权威不变；
- 首次启动会在后台下载约 46 MB；离线/失败按 30s→24h 退避重试 6 次，之后停在
  `failed`，客户端可展示重试/跳过；用户已有形象时照常下载并出现在列表，但不自动切换；
- 删除内置形象后写墓碑，重启不复活；恢复需用户显式点「恢复默认形象」。

## 11. 仍未验证/需产品确认

- 首次启动自动下载前是否还需显式展示并让用户接受条款（条款写明“下载/使用即
  视为同意”，但 UI 同意流程属于客户端范围）；
- 界面署名位置与文案（服务端已写入 `LICENSE.txt`，客户端需展示）；
- 商用范围按用户主体规模判断（<1000 万日元年销售额可商用/非商用；更大主体仅
  内部/监督用途），产品是否需要在界面上提示该限制。
