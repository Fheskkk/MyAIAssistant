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
- **投递路径**：构建时进入 `frontend/dist/`，随桌面安装包一起打包、由客户端本地加载（服务端不托管任何静态目录，也没有 `/live2d/*` 同源路由）。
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

### 方案 A：给“示例形象”一个显式入口（推荐，优先级最高；详细设计见第 8 节）

- 最小形态可以是运维脚本：`python scripts/fetch_live2d_assets.py --sample hiyori`，从 Live2D 官方样例地址下载到临时目录，校验 SHA-256 后写入 `<数据根>/avatars/hiyori/`，并生成 `avatar.json`。
- 更推荐产品化形态：由服务端提供“示例形象状态/确保下载”能力，电脑端在形象页显示“获取示例形象/使用示例形象/跳过”，下载在服务端后台执行，复用现有 `import_avatar_zip` 做安全校验与原子发布。
- 首次启动**不静默下载**；如果发行版要“装完即用”，用配置显式打开后台预取，且下载后仍不覆盖用户已选形象。
- 无论哪种形态，都需要固定允许的 URL、SHA-256、大小和失败回滚；不能接受客户端传入任意下载地址。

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
3. **最小、最稳的补法是“可配置的后台下载 + 用户显式启用 + 列表缩略图 + 授权信息”，而不是把模型塞进仓库，也不是覆盖用户已经选好的形象。**

---

## 7. 追问一：现在还必须每个形象都有 `avatar.json` 吗？VTS 支持到什么程度？

### 7.1 直接回答

- **注册时必须有 `avatar.json`**：`<数据根>/avatars/<id>/avatar.json` 是唯一注册权威，没有它，目录不会被扫描进形象列表。
- **用户上传 ZIP 时不一定必须自己带**：
  - 如果 ZIP 里**没有 `avatar.json`，但有唯一的 `.vtube.json`**（VTube Studio 导出的模型配置），应用会自动生成 `avatar.json`；
  - 如果既没有 `avatar.json` 也没有 `.vtube.json`，导入会被拒绝；
  - 如果 ZIP 里已经带了 `avatar.json`，应用就直接用它，**不会**再根据 `.vtube.json` 合并或补字段；这个 `avatar.json` 缺必填字段会直接失败。
- **这是“VTS 导出文件导入兼容”，不是“VTS 软件协议兼容”**：支持导入模型、表情、动作、待机；不支持 VTS 的实时面捕、道具加载和完整热键生态。

### 7.2 代码里的实际路径

ZIP 导入入口是 [import_avatar_zip](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L288-L347)：

1. 先校验 ZIP 结构、路径、文件数、总大小、压缩比（[限额](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L48-L53)）。
2. 判断 ZIP 是“扁平根”还是“单层包裹目录”，并确定唯一根（[`_determine_prefix`](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L137-L175)）。
3. 解压到 `avatars/` 根下的隐藏临时目录，保证失败不留半成品。
4. **关键分支**（[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L316-L329)）：
   - 临时目录里**有** `avatar.json`：读取它，走既有 manifest 校验；
   - **没有** `avatar.json`：查找唯一的 `.vtube.json`；找到就调用 `build_vts_manifest` 生成 `avatar.json` 和 `runtime/model3.json`；找不到就报错“ZIP 中缺少 avatar.json 或 .vtube.json”。
5. 用 [AvatarStore 的原有规则](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L149-L192) 复检 manifest、`model_entry`、模型引用和路径安全。
6. 原子发布为 `avatars/<id>`；失败清理临时目录。

### 7.3 三种 ZIP 的具体结果

| ZIP 内容 | 结果 | 用户是否需要自己写 `avatar.json` |
|---|---|---|
| 标准 Live2D 项目：有 `avatar.json` + 模型文件 | 正常导入 | 需要，包内必须带 |
| 原始 VTS 导出：有唯一 `.vtube.json`，没有 `avatar.json` | 自动生成 `avatar.json` + `runtime/model3.json` 后注册 | 不需要 |
| 只有模型文件，既没有 `avatar.json` 也没有 `.vtube.json` | 400 拒绝，提示缺少形象配置 | 需要 |

补充：ZIP 结构仍然只接受“扁平根”或“单层包裹目录”；`.vtube.json` 通常放在模型根目录。多层嵌套、多个 `.vtube.json`、多个 `avatar.json` 或多根目录都会被拒绝，避免猜错（见 [avatar_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L137-L175)、[vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L46-L55)）。

对应测试：

- 缺失 `avatar.json` 且没有 `.vtube.json` 被拒绝：[test_avatar_import.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_avatar_import.py#L222-L230)。
- 原始 VTS ZIP 自动生成清单和运行时模型：[test_vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L106-L142)。
- 生成后原始文件不被改写，且目录内确实多出 `avatar.json`：[同文件](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L217-L228)。

### 7.4 缺文件、缺字段、字段非法分别怎么处理

| 情况 | 处理 | 证据 |
|---|---|---|
| 缺 `avatar.json` 且没有 `.vtube.json` | 400，拒绝导入 | [avatar_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L316-L329) |
| 有 `avatar.json`，但缺必填键（`id`、`display_name`、`model_entry`、`canvas`、`params`、`states`、`emotions`、`hit_areas`） | 400，拒绝导入 | [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L44-L55)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L124-L140) |
| `model_dir` 缺失 | 允许；目录形态默认等于目录名 | [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L157-L166) |
| `id` 缺失、不是字符串、与目录名不一致，或不符合安全字符规则 | 400，拒绝 | [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L40-L48)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L149-L166) |
| `model_entry` 缺失、文件不存在、绝对路径、`..` 逃逸、远程 URL | 400，拒绝 | [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L99-L129)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L164-L191) |
| `model3.json` 的 `FileReferences` 指向的文件不存在 | 400，拒绝；不会发布半成品 | [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L178-L191)、[test_avatar_import.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_avatar_import.py#L233-L251) |
| `canvas` / `params` / `states` / `emotions` / `hit_areas` 类型不对（例如不是字典/列表） | 不报错，按空字典/空列表降级 | [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L146-L155) |
| `capabilities` 结构非法（缺 id/kind/name、kind 不支持、重复 id） | 400，拒绝导入 | [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L90-L121) |
| 多余的未知字段（例如以后加的 `license`） | 忽略，不影响导入 | [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L124-L166) |
| 同名形象已存在 | 409，不覆盖旧目录 | [avatar_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L278-L282) |

HTTP 状态映射见 [routers/companion.py](file:///workspace/MyAIAssistant-tibfgmjh/src/adapters/web/routers/companion.py#L90-L146)：`AvatarArchiveError` / `AvatarManifestError` → 400，重复/使用中 → 409，未知 → 404。

### 7.5 目录名与 id 的强制关系

- **扫描时**：目录名就是形象 id，`avatar.json.id` 必须与目录名完全一致；不一致的目录会被判坏并忽略（见 [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L149-L166)）。
- **导入时**：ZIP 外层的包裹目录名**不决定** id；真正决定的是 `avatar.json.id`（或自动生成出来的 id），发布目录固定为 `avatars/<id>`。所以导入后一定满足“目录名 = id”。
- **重复 id**：同一 id 多个目录（含符号链接别名）会被拒绝，避免歧义（见 [avatar_store.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_store.py#L244-L253)）。

### 7.6 自动生成 `avatar.json` 时，默认值从哪里来

生成逻辑在 [build_vts_manifest](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L202-L437)，写入在 [write_generated_manifest](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L440-L447)。

| 字段 | 默认来源 |
|---|---|
| `id` | 优先用 VTS 的 `ModelID`，转成 `vts-<小写 ModelID>`；如果 ModelID 缺失或不符合安全 id 规则，就用“VTS 配置相对路径 + 模型相对路径”的 SHA-256 前 16 位，生成 `vts-<16位哈希>`（见 [vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L58-L67)） |
| `display_name` | 优先用 VTS 的 `Name`；为空、空白或不是字符串时，用模型文件名去掉最后一个 `.json` 后缀的结果（例如 `Hiyori.model3.json` → `Hiyori.model3`，见 [同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L215-L218)） |
| `model_dir` | 等于生成的 `id` |
| `model_entry` | 固定为 `runtime/model3.json` |
| `canvas` | 固定默认 `{scale: 1.0, x: 0, y: 0, fit: true}` |
| `params.mouth_open` / `mouth_params` | 从 VTS `ParameterSettings` 中 `Input` 为 `MouthOpen` / `MouthOpenY` / `VoiceMouthOpen` 的 `OutputLive2D` 取；再补模型 `Groups` 里 `LipSync` 的参数（见 [vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L166-L188)） |
| `params.angle_x` / `angle_y` | 从 VTS `ParameterSettings` 的 `FaceAngleX` / `FaceAngleY` 映射到 `OutputLive2D`（见 [同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L191-L199)） |
| `states.idle` | 优先普通待机 `IdleAnimation`；没有时才回退 `IdleAnimationWhenTrackingLost`；都没有则为空（见 [同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L334-L384)） |
| `emotions` / `action_map` / `hit_areas` / `hidden_drawables` | 空对象/空列表（表情和动作放在 `capabilities` 与 `runtime/model3.json` 里） |
| `capabilities` | 从 VTS `Hotkeys` 生成：`ToggleExpression`、`TriggerAnimation`、`RemoveAllExpressions`、待机；不支持的动作用 `warnings` 记录（见 [vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L228-L384)） |
| `source` | `type: "vts"`，并记录 VTS 配置路径、模型路径、警告列表（见 [同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L417-L436)） |

> 小问题（可作为后续优化）：`display_name` 的兜底用的是 `Path.stem`，所以 `Hiyori.model3.json` 会得到 `Hiyori.model3`，而不是 `Hiyori`。这不影响导入和运行，但如果产品要求默认显示名干净，生成逻辑应额外去掉 `.model3`。

生成结果里，原始模型、贴图、动作文件**保持原样不动**；只新增 `avatar.json` 和 `runtime/model3.json`，后者的引用用 `../` 指回原文件（见 [test_vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L144-L154)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L217-L228)）。

### 7.7 VTS 兼容到底支持到什么程度

**支持：**

- 唯一 `.vtube.json` 的模型配置发现；多个配置会拒绝，避免猜错（见 [vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L46-L55)）。
- 模型文件、贴图、物理、显示信息等 `FileReferences` 的路径校验与运行时重写。
- 表情热键：`ToggleExpression`；表情合成支持 `Add`、`Multiply`、`Overwrite`。
- 动作热键：`TriggerAnimation`。
- 清除表情：`RemoveAllExpressions`。
- 待机：普通待机优先，无面捕待机作为回退。
- 记住 VTS 中已激活的表情（`SavedActiveExpressions`）。
- 口型/视线参数从 VTS `ParameterSettings` 和模型 `LipSync` 组映射。
- 原始 VTS 文件保留，导出后可以再次导入，生成文件不会被重复改写（见 [test_vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L245-L258)）。

**不支持或只做降级：**

- 不连接 VTS 软件、不做实时面捕；只做“文件导入 + 内置运行时播放”。
- 不支持的热键动作（例如 `LoadItem`）不会变成可用能力，只在 `source.warnings` 里记录（见 [test_vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L136-L142)）。
- 不支持的表达式混合方式（如 `Subtract`）会标记 `supported: false` 并写警告，不会假装能用（见 [同文件](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L275-L285)）。
- 热键引用的文件缺失、显式目录找不到、同名文件有歧义，都会让导入失败，不会猜路径（见 [同文件](file:///workspace/MyAIAssistant-tibfgmjh/tests/companion/test_vts_import.py#L288-L318)）。
- 没有 `.vtube.json` 的普通 Live2D ZIP 仍必须自带 `avatar.json`，不会自动从 `model3.json` 推导完整 manifest。

结构非法也会直接失败，例如 `.vtube.json` / `model3.json` 不是 JSON 映射、缺 `FileReferences`、缺 `Model`、`Hotkeys` 不是列表、引用文件缺失或有歧义；失败会清理临时目录，不会留下半成品（见 [vts_import.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L34-L55)、[同文件](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/vts_import.py#L202-L232)）。

**一句话**：VTS 兼容是“把 VTS 导出包安全地变成项目形象”，不是“运行 VTS 本身”。用户上传原始 VTS ZIP 时可以不带 `avatar.json`；上传普通 Live2D ZIP 时仍必须带。

---

## 8. 追问二：「日和首次启动默认下载」的最小设计建议

> 这一节只给设计，不写实现；以下“建议/推荐”都不是现状。现状见第 1–7 节。目标：让新用户少走“自己去哪找模型”的弯路，同时不覆盖用户选择、不阻塞启动、不反复打扰。

### 8.1 推荐触发时机：首次进入形象页，服务端后台下载

**推荐：首次进入“形象”页（或设置 → 外观 → 形象卡）时触发；服务端后台下载；不阻塞页面。**

理由：

- 服务端是唯一数据权威，下载一次，PC/安卓/AI 都共用；不会每个客户端各下一份。
- 用户已经在“形象”上下文里，能自然看到许可说明、进度和“跳过/手动导入”，不会在启动时被网络或失败卡住。
- 首次启动只做“轻量检查”，**不在启动关键路径下载**；避免无网络、服务器无外网、用户没同意许可时产生黑盒失败。
- 如果产品明确要“装完即用”，可以增加一个 `auto_download_on_first_start` 配置（默认关闭），由发行版或高级用户显式打开；仍然后台执行、失败不影响启动。

**不推荐：首次启动同步下载并阻塞。** 这会把“服务器能不能连外网”变成“App 能不能启动”的前置条件，和现有“增强能力失败不连坐聊天”的原则冲突。

| 决策 | 推荐值 |
|---|---|
| 触发时机 | 首次进入形象页（或设置 → 形象卡） |
| 执行位置 | 服务端后台任务 |
| 是否阻塞启动/页面 | 否 |
| 首次启动 | 只做轻量检查，不下载 |
| 可选加速 | `auto_download_on_first_start`，默认关闭，发行版可显式打开 |
| 失败影响 | 只影响示例形象，不影响聊天和其他功能 |

### 8.2 下载源与可配置性

- **由服务端下载，不能让客户端传任意 URL**：避免 SSRF、避免把访问令牌发给外域。
- 默认只允许 **Live2D 官方样例地址**，按版本固定；建议放在独立的 `configs/sample_avatar.yaml`（或 `companion.yaml` 的只追加 `sample_avatar` 块），字段至少包括：
  - `enabled`：是否允许该发行版提供示例下载；
  - `id`：固定 `hiyori`（也用于防止重复导入）；
  - `display_name`：`日和`；
  - `url`：官方 ZIP 地址；
  - `size` / `sha256` / `version`：完整性与版本；
  - `license_url` / `license_name`：许可说明；
  - `auto_download`：是否允许后台自动预取（默认建议 `false`，由首次进入形象页的显式动作触发）。
- 本机覆盖层可关闭或改镜像；但“客户端不能直接指定 URL”这条不要放开。

### 8.3 完整性校验

建议按“下载前、下载后、导入前”三层校验：

1. **下载前**：只接受 HTTPS；检查配置里的 `size`、`sha256`、`version` 是否存在且格式合法。
2. **下载后**：先写临时文件，校验实际大小和 SHA-256；不一致立即删除临时文件并记失败原因。
3. **导入前**：把 ZIP 交给现有 [import_avatar_zip](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/avatar_import.py#L288-L347) 走同一套结构校验（路径逃逸、文件数、总大小、压缩比、模型引用、原子发布）。不要为示例形象另写一套解压逻辑。

发布成功后，把 `sha256`、`version`、`source_url`、`downloaded_at` 记进该形象的元数据；以后判断“是否已安装/是否过期”都以这份记录为准，不再只靠文件名。

### 8.4 失败重试、退避与界面表现

建议状态机：

```
absent → checking → downloading → verifying → registered → active
                                   ↘ failed（可重试/可跳过）
                                   ↘ skipped（用户选择不要）
                                   ↘ offline（等网络恢复）
```

- **退避**：例如 30 秒、2 分钟、10 分钟、1 小时、6 小时、24 小时，带随机抖动；连续失败 6 次后**停止自动重试**，只保留手动“重试”。
- **长期失败**：形象页显示一张内联卡片：“示例形象下载失败（原因）｜重试｜跳过｜手动导入”，不弹全屏弹窗，不在每次启动/每次进页面重复弹。
- **离线**：状态显示“当前离线，稍后会自动重试”，不报错、不阻塞；用户仍可手动导入 ZIP。
- **日志**：记录状态和原因码（HTTP 状态、哈希不匹配、解压失败），不记录许可文本里的敏感内容，不刷屏。

### 8.5 离线、用户已导入并启用其他模型时怎么办

这是设计里最重要的“不打扰、不覆盖”规则：

- **触发前先检查**：如果 `avatars/` 已经非空，或 `active_skin` 非空，直接**跳过示例下载**，不提示、不下载、不激活；在状态里记 `skipped: user_has_avatar`。
- **下载中用户导入了新模型并启用**：示例下载可以继续完成，但**绝不自动激活**；如果 `avatars/hiyori` 已存在，保留用户现有目录，不覆盖；状态记 `skipped: user_chose_other`。
- **用户点“跳过”**：记住 `skipped`，以后不再自动提示；设置页永远保留一个手动“获取示例形象”入口。
- **用户删除了示例形象**：记住 `deleted_by_user`，**不要自动重新下载**；否则会变成“删了又回来”。只有用户手动点“重新下载”才恢复。
- **不能反复打扰**：每个安装只主动提示一次；失败后只在内联卡片显示，不每次启动弹窗。

### 8.6 下载完成后的注册与是否自动激活

- **注册**：走现有 `AvatarStore` + `import_avatar_zip` 的原子发布；成功后 `avatars/hiyori/` 就是普通形象，和用户导入的形象没有区别。
- **默认不自动激活**：下载完成只增加一张“使用示例形象”的卡片；用户点击后才调用 `POST /companion/avatars/hiyori/activate`（内部走 `set_active`，会写 `active_skin` 并把 `enabled` 置为 true）。这样不会改变“形象出厂关闭”的现有语义。
- **唯一例外（可选）**：如果产品明确要“全新安装开箱即用”，只允许在以下条件同时成立时自动激活一次：
  1. 形象目录为空；
  2. `active_skin` 为空；
  3. 用户从未做过形象选择（有持久标记）；
  4. 用户已同意示例许可（或该发行版已统一处理许可）。
  之后永不覆盖用户选择。
- **许可未同意时**：如果许可条款要求“下载前同意”，就先展示许可再下载；如果只要求“使用前同意”，可以先下载，但“使用示例形象”按钮在用户确认前不可用。确认后记录 `license_accepted_at`。

### 8.7 许可证与来源信息怎么保存

建议把“来源”和“许可”作为形象元数据的一部分，而不是只写日志：

- 在 `avatar.json` 增加**可选** `license` 对象：
  - `name`、`url`、`version`、`source_url`、`sha256`、`downloaded_at`、`license_accepted_at`；
- 在形象目录放一份 `LICENSE.txt` / `NOTICE`（如果官方许可要求随附）；
- 设置页预览显示“作者/许可/来源/版本”，不把许可藏进日志；
- 现有 manifest 校验只读取已知键，**新增键会被忽略，不会破坏旧形象**（见 [skins.py](file:///workspace/MyAIAssistant-tibfgmjh/src/companion/skins.py#L124-L166)），所以这是 append-only 的安全扩展。

注意：Live2D Cubism Core 的许可和示例模型的许可要分开记录；Core 仍然由现有 `fetch_live2d_assets.py` 负责，不混进示例模型的许可文件。

### 8.8 存储位置、清理与重新下载

- **服务端存储**：`<数据根>/avatars/hiyori/`；下载临时文件放 `<数据根>/avatars/.download-*` 或独立临时目录，成功/失败都清理，扫描面不可见。
- **桌面端缓存**：启用后由现有资源缓存自动同步到 `应用数据目录/resources/<server_id>/...`；清理走“设置 → 连接 → 清理当前后端缓存”，不影响服务端原件。
- **安卓端**：当前不保存模型，只显示状态/头像；将来上 Live2D 时复用服务端资产，不在 APK 内置。
- **清理**：用户删除示例形象走现有 `DELETE /companion/avatars/{id}`（活动形象不可删，需先切换）；删除后写 `deleted_by_user`，不自动复活。
- **重新下载**：设置页提供手动“重新下载示例形象”；需要二次确认，先下载到临时目录、校验通过后再替换；如果示例正在使用，先提示“会停止当前形象并替换”，不要静默覆盖。注意现有普通导入对同名形象是 409，重新下载不能直接复用这条路径，需要显式的“替换”语义（先备份/改名，失败可回滚）。
- **版本更新**：默认不自动升级；如果配置里的 `version` 变了，只在设置页提示“有新版本”，用户确认后再替换。用户改过的形象不自动覆盖。

### 8.9 哪些逻辑必须在服务端、哪些在电脑端、哪些在安卓端

| 逻辑 | 服务端 | 电脑端 | 安卓端 |
|---|---|---|---|
| 下载示例 ZIP | **必须**（唯一出口，避免 SSRF/重复下载） | 不直接下 | 不直接下 |
| 完整性校验、解压、注册 | **必须**（复用 `import_avatar_zip`） | 只展示结果 | 只展示结果 |
| 许可/来源元数据 | **必须**（写 `avatar.json` / `LICENSE.txt`） | 展示 | 展示 |
| `active_skin` 与启用 | **必须**（原子写本机覆盖层） | 触发/确认 | 触发/确认（若需要） |
| 下载状态、进度、重试、跳过 | 提供状态 API/任务 | **主要 UI** | 只读状态/简单提示 |
| 模型文件缓存 | 原件在数据根 | 现有资源缓存 | 当前不缓存模型 |
| Live2D 渲染 | 不参与 | 现有运行时 | 当前不支持 |

这样分工的好处：**只下载一次、只注册一次、许可只记录一次**；PC 和安卓不会各自维护一套资产和状态机。安卓即使先打开，也只是触发服务端状态，不需要自己下载模型。

### 8.10 最小落地顺序（建议）

1. **P0**：`sample_avatar` 配置 + 服务端“状态/确保下载”能力（复用 `import_avatar_zip`）+ 电脑端形象页的下载/启用/跳过卡片。
2. **P1**：SHA-256/大小/版本校验、退避重试、失败内联提示、`deleted_by_user` / `skipped` 持久标记。
3. **P1**：`license` / `source` 元数据与 `LICENSE.txt`，设置页预览展示。
4. **P2**：安卓端只读状态与大立绘；真正的 Live2D 仍按原计划放第二期。

**一句话总结**：示例形象应该“服务端下载一次、校验后注册、用户显式启用”；下载可以后台，但启用不能偷偷替用户做；用户已有形象或明确跳过时，系统必须安静地尊重。
