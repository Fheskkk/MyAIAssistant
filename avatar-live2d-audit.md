# 虚拟形象与 Live2D 资产管理现状（只读审计）

审计对象：当前仓库快照 `/workspace/MyAIAssistant-tibfgmjh`。  
审计方式：只读代码与文档，未改代码、未提交、未推送。  
面向读者：产品负责人（结论可读）＋开发（证据可查）。

## 0. 一句话结论

- **「日和」当前不在仓库里**：没有模型文件、没有配置登记、没有首次启动自动下载逻辑；只在测试用例里保留了旧版本的样例名和旧路径。
- **多形象是支持的，但只在服务端和 Windows 桌面端**：注册权威是数据根下的 `avatars/<id>/avatar.json`，一个形象一个目录。
- **安卓端目前没有 Live2D、也没有多形象列表/切换**：形象页只是把 AI 聊天头像放大展示，不是模型立绘。
- **首次安装看不到形象是“设计结果”**：形象模块出厂关闭，且没有预置任何形象目录；这不是加载失败。
- **无法给出“哪次提交删除了日和”的提交号**：本仓库只有一个压缩后的提交，远端 `main` 与标签 `dev` 都指向同一个提交，没有可对比的历史 diff。能确认的是“旧方案确实存在过”，不能确认具体删除时间。

---

## 1. 「日和」到底还在不在

### 1.1 当前仓库的检查结果

| 检查项 | 结果 | 证据 |
|---|---|---|
| 有没有 Hiyori 模型文件（`.moc3` / `.model3.json`） | 没有 | 全仓库检索无任何模型文件；`find` 结果为空 |
| 有没有 Hiyori 配置登记 | 没有 | [configs/companion.yaml](file:///workspace/MyAIAssistant-tibfgmjh/configs/companion.yaml#L17-L18) 只有 `enabled`、`active_skin`、`lexicon`，没有 `skins` 表 |
| 生产代码有没有引用 Hiyori | 没有 | `hiyori` 只出现在 7 个测试文件；`src/`、`frontend/src/`、`mobile/src/`、`configs/` 均为零命中 |
| 首次启动有没有默认下载/播种形象 | 没有 | 启动流程只播种灵魂与语音；品牌头像是按需 `ensure`；形象目录没有 `ensure` 或 `seed` 逻辑 |
| 有没有下载形象模型的脚本 | 没有 | [scripts/fetch_live2d_assets.py](file:///workspace/MyAIAssistant-tibfgmjh/scripts/fetch_live2d_assets.py#L5-L10) 明确写“只下载运行库，形象模型不走本脚本” |
| Git 历史里有没有删除记录 | 无法提供 | 本地 `git rev-list --all --count` = 1；`origin/main`、`origin/dev` 与本地同一提交 `4b99bfe`；浅克隆，无更早对象 |

复核命令（技术同事可直接跑）：

```bash
grep -ril hiyori --exclude-dir=.git --exclude-dir=node_modules .
find . -path ./.git -prune -o \( -iname "*.moc3" -o -iname "*.model3.json" \) -print
git rev-list --all --count
git ls-remote origin
```

### 1.2 旧方案的残留证据：确实存在过，但不是现在的实现

当前实现已经改成“目录注册”，但测试里保留了旧方案的形状：

- [tests/integration/test_companion_avatars_http.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/integration/test_companion_avatars_http.py#L243-L265) 明确写到“本机覆盖层里选中的形象 id（如 hiyori，还带着残留的 `skins` 表）”，并给出旧配置：`active_skin: hiyori`、`skins.hiyori.display_name: 日和`、`model_entry: Hiyori.model3.json`。
- [tests/characterization/test_companion_skins.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/characterization/test_companion_skins.py#L54-L72) 专门验证“残留 `skins` 表 + 未注册 `active_skin` 不影响装载”，说明旧配置里确实用过 `skins` + `hiyori`。
- [tests/integration/test_web_static_fallback.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/integration/test_web_static_fallback.py#L28-L33) 用 `/live2d/hiyori/Hiyori.model3.json` 作为“缺失模型应返回 404”的样例，说明旧实现曾按 `frontend/public/live2d/<id>/` 组织模型。
- 现在的装载器已经**不再读取 `skins` 键**：[src/companion/skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L224-L237) 只解析 `enabled`、`active_skin`、`lexicon`，其他键一律忽略。

**结论**：旧版本确实存在“在 `companion.local.yaml` 里用 `skins` 登记 Hiyori、模型放在静态 `live2d/hiyori/`”的形态；现在被“`data/avatars/<id>/avatar.json` 目录注册”替换了。  
**但不能确认“首次启动自动下载”曾经存在**：当前仓库、文档、脚本、CI 里都没有模型下载 URL、下载清单或首启播种代码；唯一能下载的是 Cubism 运行库。若产品记忆中有“首次启动自动下载日和”，那更可能来自仓库之外的内部版本，而不是这份代码。

### 1.3 现在实际从哪里获取、缓存在哪里、失败怎么处理

#### 形象模型

- **获取方式**：没有默认获取。只有两条路：
  1. 桌面端“设置 → 外观 → 形象 → 导入 ZIP”（支持带 `avatar.json` 的完整目录，或原始 VTube Studio 模型 ZIP）；
  2. 运维/用户手工把完整目录放到 `<数据根>/avatars/<id>/`。
- **缓存位置**：模型文件只在后端数据目录，以及桌面端本机资源缓存；仓库里没有模型。
- **失败处理**：没有形象目录时，`GET /companion/config` 返回 503 `{"error":"companion_disabled"}`；桌面端把形象标记为 `disabled`，不弹错、不影响聊天。导入失败返回 400/409，当前形象保持不变。

#### Live2D 运行库（Cubism Core）

- **获取方式**：运维命令 `python scripts/fetch_live2d_assets.py`，从 Live2D 官方地址下载 `live2dcubismcore.min.js` 到 `frontend/public/live2d/`（该目录被 `.gitignore` 排除，见 [.gitignore](file:///workspace/MyAIAssistant-tibfgmjh/.gitignore#L14-L18)）。
- **投递路径**：构建时进入 `frontend/dist/`，由后端静态路由同源提供 `/live2d/live2dcubismcore.min.js`，并列入资源清单。
- **缓存位置**：桌面端缓存在系统应用数据目录的 `resources/<server_id>/...` 下（见 [resource_cache.rs](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src-tauri/src/resource_cache.rs#L142-L147)）。
- **失败处理**：运行库缺席时，运行时注入脚本会在 8 秒后超时或报 `companion_core_missing`，形象降级为 `unavailable` 并显示原因；文字聊天不受影响（见 [runtime.ts](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/companion/runtime.ts#L1691-L1719)）。

### 1.4 为什么用户会觉得“日和没了”

有两个容易混淆的“默认形象”：

1. **Live2D 模型“日和”**：现在没有，且没有默认下载。新装环境打开设置只会看到“未发现形象目录”的空态（见 [SettingsAppearancePage.vue](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/views/settings/SettingsAppearancePage.vue#L384-L386)）。
2. **聊天头像 `zero-头像.png`**：这个是品牌默认头像，仍然存在，并且首次启动会从 `configs/brand.example/` 复制到数据目录（见 [docs/features.md](file:///workspace/MyAIAssistant-tibfgmjh/docs/features.md#L102-L106) 和 [src/brand/store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/brand/store.py#L114-L126)）。它是 2D PNG，不是 Live2D 模型。

所以“头像还在、聊天还能用”与“Live2D 日和没了”可以同时成立，并不矛盾。

---

## 2. 当前 Live2D 资产管理现状

### 2.1 是否支持多个形象并区分

**服务端与桌面端：支持。**  
- 每个形象是一个目录，目录名就是形象 id；列表会返回 `id`、`display_name`、`model_entry`、`model_url`、`active`。
- 同一 id 重复出现会被拒绝；坏目录会被忽略并记日志；当前活动形象不能删除。
- 导入 ZIP 不会自动切换当前形象，必须再点“使用此形象”。

**安卓端：不支持。**  
- 没有形象目录扫描、没有列表、没有切换、没有导入导出。
- 形象页固定展示 `avatars.ai` 这一张聊天头像（见 [AvatarView.vue](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/views/AvatarView.vue#L1-L10)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/views/AvatarView.vue#L82-L90)）。

### 2.2 目录约定：是统一的，统一在“形象”这一层

数据根默认是仓库下的 `data/`，可用 `ASSISTANT_DATA_DIR` 改；Docker 内是 `/runtime/data`（见 [paths.py](file:///workspace/MyAIAssistant-tibfgmjh/src/common/paths.py#L37-L45)、[main.py](file:///workspace/MyAIAssistant-tibfgmjh/src/main.py#L161)）。

```
<数据根>/avatars/
  hiyori/
    avatar.json                 # 必需，形象清单
    Hiyori.model3.json          # 示例：手工形象可直接指向原模型
    textures/ ...
    motions/ ...
  vts-xxxx/
    avatar.json
    runtime/model3.json         # VTS 导入时生成
    ...原始模型、贴图、动作
```

规则（见 [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L1-L23)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L149-L192)）：

- 目录名 = `avatar.json` 的 `id`，必须完全一致；id 只允许字母数字、下划线、连字符，最长 64。
- `model_entry` 必须是目录内真实存在的文件；它引用的模型文件（moc3、贴图、动作、物理、表情等）必须都在目录内。
- 绝对路径、`..` 逃逸、远程 URL、符号链接一律拒绝。
- 同一 id 出现多个目录（含符号链接别名）会拒绝，避免歧义。
- 隐藏目录、临时目录（以 `.` 开头）不会被扫描，导入失败不会留下半成品。

**结论**：`avatars/` 下“一个形象一个目录”是统一的；但**形象目录内部不强制** `models/`、`textures/`、`motions/` 这种固定子目录，模型入口和引用由 `model_entry` 与 `model3.json` 的 `FileReferences` 决定。

### 2.3 清单与元数据放在哪

没有中心化的“形象清单数据库”；清单是**扫描目录实时算出来的**，每个形象的元数据在各自 `avatar.json`。

| 元数据 | 位置/字段 | 现在是否被使用 | 缺口 |
|---|---|---|---|
| 名称 | `avatar.json.display_name` | 桌面列表、预览显示 | 无 |
| 当前形象 | `configs/companion.local.yaml` 的 `active_skin` | 服务端和桌面读取 | 无 |
| 缩略图/立绘 | 可选 `avatar` 键（PNG）；VTS 导入还会找同名 PNG | descriptor 里变成 `avatar_url` | **列表摘要不返回缩略图**；设置页形象卡只显示名字和 id |
| 授权/版权信息 | 无 | 无 | **没有 license/author 字段**，导入时不提示授权 |
| 画布/参数/状态/情绪/热区 | `canvas`、`params`、`states`、`emotions`、`hit_areas` | 运行时使用 | 无 |
| 需要屏蔽的网格 | `hidden_drawables` | 运行时使用 | 无 |
| 表情/动作能力 | `capabilities`、`emotion_map`、`action_map` | 控制面板使用 | 无 |
| 来源 | `source`（VTS 的配置、模型、警告） | 预览显示警告 | 没有作者、主页、授权说明 |

字段定义见 [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L65-L86)；立绘解析见 [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L291-L327)。

### 2.4 模型、贴图、动作如何组织

- **手工形象**：`avatar.json` 放根目录，`model_entry` 指向任意相对路径的 `*.model3.json`；贴图、动作、物理、表情由该 `model3.json` 的 `FileReferences` 引用，全部必须落在形象目录内。
- **VTS 导入**：保留用户原始模型与配置不动，另生成 `runtime/model3.json`，把引用改写成相对 `runtime/` 的路径，并把 VTS 的表情、动作、待机动画追加进去；`avatar.json` 的 `model_entry` 固定为 `runtime/model3.json`（见 [vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L394-L437)）。

因此，资产组织是“**模型自带结构 + 一层项目清单**”，不是项目强制的一套固定贴图/动作目录规范。

### 2.5 后端参与程度：提供资产，但不做“从互联网下载模型”

后端提供的形象相关接口（见 [routers/companion.py](file:///workspace/MyAIAssistant-tibfgmjh/src/adapters/web/routers/companion.py#L30-L340)）：

| 接口 | 作用 |
|---|---|
| `GET /companion/config` | 当前形象 descriptor；未启用/未选/目录不存在 → 503 |
| `GET /companion/resources/manifest` | 所有形象文件 + 品牌 + 运行库的清单，含 `size`、`sha256`、`content_type`、`kind`、`avatar_id` |
| `GET /companion/avatars` | 形象列表（只读） |
| `GET /companion/avatars/{id}` | 单个形象预览 descriptor（不切换） |
| `POST /companion/avatars/{id}/activate` | 校验后写 `active_skin`，失败保留旧形象 |
| `POST /companion/avatars/import` | 上传 ZIP，安全校验后原子发布，不自动切换 |
| `GET /companion/avatars/{id}/export` | 导出完整目录为 ZIP |
| `DELETE /companion/avatars/{id}` | 删除非活动形象 |
| `GET /companion/avatars/{id}/files/{path}` | 受控投递模型文件 |

关键事实：

- **清单带 SHA-256**：服务端按 `(size, mtime)` 缓存哈希，避免每次请求重读大模型（见 [resource_manifest.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/resource_manifest.py#L26-L43)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/resource_manifest.py#L166-L197)）。
- **桌面端有下载/校验/缓存**：Rust 壳按 `server_id` 分区下载，校验文件大小与 SHA-256，单文件上限 256 MB、总缓存上限 2 GB，按访问时间做保守 LRU；设置 → 连接页可查看占用并清理当前后端缓存（见 [resource_cache.rs](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src-tauri/src/resource_cache.rs#L19-L20)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src-tauri/src/resource_cache.rs#L200-L214)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src-tauri/src/resource_cache.rs#L321-L380)）。
- **安卓端有通用缓存能力，但没有用于 Live2D**：`mobile/src/resourceCache.ts` 能按清单校验并缓存任意条目，但目前只被品牌头像/`brand.json` 使用；安卓没有 Live2D 运行时，也没有模型加载链。
- **后端不做远程拉取**：没有“从官方地址下载模型”的接口；导入是客户端上传 ZIP，模型仍需用户自备或手工放入。

### 2.6 电脑端：发现、加载、切换

1. 应用启动时 `initCompanion()` 请求 `GET /companion/config`（见 [stores/companion.ts](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/stores/companion.ts#L552-L603)）。
2. 返回 200 时动态导入渲染运行时，按 `model_url + model_entry` 加载；优先用本地缓存，缓存损坏时回退网络一次（见 [runtime.ts](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/companion/runtime.ts#L458-L539)）。
3. 形象挂在 `CompanionDock`，在对话页和形象页显示；桌面端另有透明置顶形象窗口（overlay），两个窗口通过 `localStorage` 事件同步切换（见 [CompanionDock.vue](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/components/CompanionDock.vue#L65-L72)、[stores/companion.ts](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/stores/companion.ts#L605-L613)）。
4. 设置 → 外观 → 形象：`GET /companion/avatars` 列目录，`GET /companion/avatars/{id}` 预览，`POST .../activate` 切换；切换成功后原地重载，不需要重启（见 [SettingsAppearancePage.vue](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/views/settings/SettingsAppearancePage.vue#L178-L220)、[stores/companion.ts](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/stores/companion.ts#L419-L465)）。
5. 503 的 `companion_disabled` 被视为“永久关闭”，不重试；网络/401 等其他错误按指数退避静默重试。

### 2.7 安卓端：目前只是“头像页”

- 形象页展示 `avatars.ai`，即聊天用的 AI 头像；没有模型画布、没有表情/动作、没有列表和切换（见 [AvatarView.vue](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/views/AvatarView.vue#L43-L48)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/views/AvatarView.vue#L82-L97)）。
- 安卓只把 `/companion/config` 当作名称/头像的**兜底来源**：`brand.json` 的头像优先，只有品牌头像完全缺席时才用形象的 `avatar_url`（见 [mobile/src/stores/brand.ts](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/stores/brand.ts#L175-L191)）。
- 与设计计划不一致：计划里第一版是“分层立绘 + 呼吸/眨眼/口型，素材随包内置”，第二期才接后端 `avatar.json`（见 [docs/android-avatar-v1-plan.md](file:///workspace/MyAIAssistant-tibfgmjh/docs/android-avatar-v1-plan.md#L36-L40)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/docs/android-avatar-v1-plan.md#L115-L117)）；当前实现连第一版的分层立绘也没有，只有一张头像。

---

## 3. 缺口清单（按影响排序）

| 优先级 | 缺口 | 业务影响 | 技术位置 |
|---|---|---|---|
| P0 | 没有默认形象，也没有“获取示例形象”的入口 | 新用户打开设置只看到空态，容易认为功能坏了；产品“开箱即用”承诺不成立 | [companion.yaml](file:///workspace/MyAIAssistant-tibfgmjh/configs/companion.yaml#L17-L18)、[SettingsAppearancePage.vue](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/views/settings/SettingsAppearancePage.vue#L384-L386) |
| P0 | 安卓端没有 Live2D、没有多形象 | 与“形象”页签的产品定位不符；PC/安卓体验割裂 | [AvatarView.vue](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/views/AvatarView.vue#L1-L10) |
| P1 | 形象列表没有缩略图 | 用户只能看名字和 id，无法快速认出形象；多形象时体验差 | [routers/companion.py](file:///workspace/MyAIAssistant-tibfgmjh/src/adapters/web/routers/companion.py#L148-L155)、[SettingsAppearancePage.vue](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/views/settings/SettingsAppearancePage.vue#L367-L382) |
| P1 | 没有授权/作者/来源信息 | 导入第三方模型时无法提示许可风险；不合规风险由用户承担 | [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L65-L86) |
| P2 | 模型文件路由对 GET/HEAD 免鉴权 | 知道 id 和路径即可读取模型文件；内网/公网暴露时有轻度资产泄露风险 | [adapters/web/__init__.py](file:///workspace/MyAIAssistant-tibfgmjh/src/adapters/web/__init__.py#L1512-L1526) |
| P2 | 每次列表都重新扫描并校验全部 manifest | 形象多、文件多时列表变慢；目前靠“形象数量少”兜底 | [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L221-L272) |

---

## 4. 最小改动建议（只给方案，不写实现）

原则：**不破坏现有目录契约，不把模型塞进仓库，不做静默联网下载**。

### 方案 A：给“示例形象”一个显式入口（推荐，优先级最高）

- 扩展现有运维脚本：`python scripts/fetch_live2d_assets.py --sample hiyori`，从 Live2D 官方样例地址下载到临时目录，校验 SHA-256 后写入 `<数据根>/avatars/hiyori/`，并生成 `avatar.json`。
- 首次启动**不自动执行**，避免无网络/未同意许可时的失败与合规争议；由设置页空态提供一句“可运行命令获取官方示例形象”的说明，或由用户主动点“获取示例形象”。
- 若产品坚持“一键”，再加一个后端 `POST /companion/avatars/install-sample`，但需要固定允许的 URL、校验和、失败回滚；这是新增网络依赖，成本高于脚本方案。

### 方案 B：列表补缩略图（小改动，收益直接）

- `GET /companion/avatars` 的每个条目追加 `avatar_url`（只追加键，不改旧键），复用 descriptor 已有的立绘解析逻辑。
- 设置页形象卡优先显示该图片，没有立绘时显示占位图/首字；不改 `avatar.json` 结构。

### 方案 C：元数据补授权信息（建议做，成本低）

- 在 `avatar.json` 增加可选 `license`、`author`、`source_url` 字段（只追加，旧形象不受影响）。
- 设置页预览显示“作者/许可/来源”；导入时若缺失不阻断，只提示“未声明授权”。

### 方案 D：安卓端先做“大立绘”，不急着上 Live2D

- 复用后端 `avatar_url` 或 `brand.json` 头像，在形象页做大图展示；不做模型运行库、不增加 APK 体积。
- 这与现有“第一版小增量”的目标一致；真正的 Live2D 仍放第二期，等后端资产接口稳定后再接。

### 不建议的做法

- 不要把 Hiyori 模型直接提交进 Git：既违反现有“模型不入库”约定，也可能触碰 Live2D 样例素材的再分发许可。
- 不要在首次启动静默联网下载：失败会变成“装完就没有形象”的黑盒体验，也无法确认用户是否同意许可。

---

## 5. 关键证据索引

| 主题 | 文件与位置 |
|---|---|
| 出厂关闭、无形象登记 | [configs/companion.yaml](file:///workspace/MyAIAssistant-tibfgmjh/configs/companion.yaml#L1-L18) |
| 只下载运行库，不下载模型 | [scripts/fetch_live2d_assets.py](file:///workspace/MyAIAssistant-tibfgmjh/scripts/fetch_live2d_assets.py#L5-L10) |
| `skins` 键已不再解析 | [src/companion/skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L224-L237) |
| 目录注册、校验、切换 | [src/companion/avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L1-L23)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L149-L192) |
| ZIP 导入/导出/删除 | [src/companion/avatar_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L288-L409) |
| VTS 导入生成 `runtime/model3.json` | [src/companion/vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L394-L447) |
| 资源清单与 SHA-256 | [src/companion/resource_manifest.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/resource_manifest.py#L26-L43)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/resource_manifest.py#L166-L197) |
| 形象 HTTP 接口 | [src/adapters/web/routers/companion.py](file:///workspace/MyAIAssistant-tibfgmjh/src/adapters/web/routers/companion.py#L30-L340) |
| 装配根与数据根 | [src/main.py](file:///workspace/MyAIAssistant-tibfgmjh/src/main.py#L161)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/main.py#L2174-L2186) |
| 桌面端启动装载与切换 | [frontend/src/stores/companion.ts](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/stores/companion.ts#L419-L465)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src/stores/companion.ts#L552-L603) |
| 桌面端资源缓存 | [frontend/src-tauri/src/resource_cache.rs](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src-tauri/src/resource_cache.rs#L19-L20)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/frontend/src-tauri/src/resource_cache.rs#L200-L214) |
| 安卓形象页现状 | [mobile/src/views/AvatarView.vue](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/views/AvatarView.vue#L1-L10) |
| 安卓头像兜底 | [mobile/src/stores/brand.ts](file:///workspace/MyAIAssistant-tibfgmjh/mobile/src/stores/brand.ts#L175-L191) |
| 旧 Hiyori 残留证据 | [tests/integration/test_companion_avatars_http.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/integration/test_companion_avatars_http.py#L243-L265)、[tests/characterization/test_companion_skins.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/characterization/test_companion_skins.py#L54-L72)、[tests/integration/test_web_static_fallback.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/integration/test_web_static_fallback.py#L28-L33) |
| 文档口径 | [docs/features.md](file:///workspace/MyAIAssistant-tibfgmjh/docs/features.md#L80-L88)、[docs/configuration.md](file:///workspace/MyAIAssistant-tibfgmjh/docs/configuration.md#L79-L89) |

---

## 6. 给产品的三句话

1. **现在没有“日和”，也没有默认下载**；新装用户必须自己导入模型，看到空态是正常的。
2. **多形象和目录规范已经具备，主要在 PC 端**；安卓端目前只是头像页，不是 Live2D。
3. **最小、最稳的补法是“显式获取示例形象 + 列表缩略图 + 授权信息”，而不是把模型塞进仓库或静默首启下载。**
