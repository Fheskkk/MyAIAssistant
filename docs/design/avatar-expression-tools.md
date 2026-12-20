# 形象的表情与动作：导入即扫描、按名字给 AI 调用（只读设计调研）

> 状态：**已落地**（2026-12-20 随合并提交 `ada0451` 合入 main；本文保留设计过程与取舍，行号指下列基线）。
> 落地差异：扫描器 → `src/companion/capabilities.py`；导入期补写 / 加载期内存补扫 → `avatar_import.py`、`avatar_store.py`；
> 工具 → `src/tools/avatar_tools.py`（按当前激活形象能力条件注册）；下行帧 → `src/adapters/web/__init__.py`
> `publish_avatar_action`（契约见 `docs/design/ws-protocol.md` §2.8）；桌面端消费 → `frontend/src/ws/stream.ts`、
> `frontend/src/stores/companion.ts`（40s TTL、打断只清 AI 表情）。本期**未**实现 §6 里的 `client_hello` 特性声明（安卓 v1 忽略未知帧）。
> 基线：`8daf121`（工作区干净）。文中行号均指该基线。
> 记号：**【事实】**= 读代码/文档/官方来源可直接核对；**【推断】**= 基于事实的判断，未经验证。

## 0. 给产品的三句话

1. **现在的"表情"不是模型选的，是文本关键词选的。** 回复落账后一个六族词典分类器给出 `joy/tender/calm/surprise/sad/neutral`，服务端存一条 `companion_emotion` 事件并发一帧 `emotion`；这六个词能不能变成画面，还要看 `avatar.json` 里有没有人手工写过 `emotion_map`/`emotions`。**这两个映射目前没有任何生产方**——VTS 导入写的是空，内置日和生成的是空。**【事实】**
2. **模型文件里本来就写着有哪些表情和动作**（名字、文件名、参数、时长、是否循环），只是我们现在没读。导入时扫一遍就能列出清单，做成工具让 AI 按名字调用；模型里没有的就不注册工具，不需要用户手工映射。**【事实+推断】**
3. **内置日和很可能一个表情都没有。** 官方同族样例 `Hiyori.model3.json` 没有 `Expressions` 字段，只有 `Motions`（Idle 9 条 + TapBody 1 条）。所以对内置形象，"六种情绪"即使发帧也不会改变画面；真正能用的是动作。内置包（`hiyori_free_t08`，8 个 motion 文件）的确切分组需扫描实测。**【事实+推断】**

---

## 1. 现状核对

### 1.1 谁写 `avatar.json`、写了什么

| 入口 | 代码位置 | 实际产出 | 手工/写死成分 |
| --- | --- | --- | --- |
| manifest 校验（唯一结构权威） | `src/companion/skins.py:44-55`、`:90-121`、`:124-166` | 只校验不生成：必填键 `id/display_name/model_dir/model_entry/canvas/params/states/emotions/hit_areas`；可选 `hidden_drawables/source/capabilities/emotion_map/action_map` | `emotions` 是**必填但可为空**；`capabilities` 的 `kind` 只允许 `expression_toggle/action/clear_expressions/idle`；未知键被原样保留（`dict(item)`） |
| 用户上传 ZIP（自带 `avatar.json`） | `src/companion/avatar_import.py:374-456` | 解压 → 复用 `AvatarStore` 规则复检 → 原子发布；**完全不补任何键** | 用户/第三方作者手工写 |
| 用户上传 ZIP（只有 `.vtube.json`） | `src/companion/vts_import.py:202-437` | 生成 `avatar.json` + `runtime/model3.json` | `states` 由 VTS 待机推导（`:334-383`）；`emotions: {}`、`action_map: {}`、`hit_areas: []` **写死为空**（`:425-427`） |
| 内置日和（预设路径） | `src/companion/avatar_import.py:83-137`、`src/companion/default_avatar.py:945-959` | 用 `AvatarManifestPreset` 生成最小 manifest：`states.idle={"group":"Idle","index":0}`（`:106-108`）、`emotions={}`（`:109`）、`hit_areas=["Body"]`（`:110`） | 全部写死：模型入口、画布、三个参数名、待机组、热区名 |
| 内置日和（下载后追加元数据） | `src/companion/default_avatar.py:1012-1035` | 只追加 `license/author/source_url`（缺席才写） | 与表情/动作无关 |

**结论**：`avatar.json` 里"有哪些表情、哪些动作"这件事，目前没有任何代码从模型文件推导。唯一的自动化是 VTS 热键 → `capabilities`（`vts_import.py:228-312`），而它同时又写死 `emotions={}`。

### 1.2 三个映射键的实际命运

| 键 | 生产方 | 消费方 | 现状 |
| --- | --- | --- | --- |
| `capabilities[]` | 仅 VTS 导入（`vts_import.py:228-312`）；预设/用户 ZIP 不带 | 服务端透传（`avatar_store.py:79-83` 的 `asdict`）→ 桌面端 `frontend/src/companion/runtime.ts:723-726` 与设置页摘要（`frontend/src/views/settings/SettingsAppearancePage.vue:480-488`） | 只有 VTS 模型有；日和没有 |
| `emotion_map`（label→能力 id） | **无** | `runtime.ts:685-704`（`setEmotion` 优先走它） | 永远为空 → 分支永不命中 |
| `action_map` | **无** | **无**：全仓库只有 `skins.py:84` 的字段声明与 `runtime.ts:73` 的类型声明，零读取 | 死键 |
| `emotions`（label→表情名） | 预设写 `{}`；VTS 写 `{}` | `runtime.ts:706-720`（`setEmotion` 回落） | 永远为空 → 六族情绪对内置/VTS 形象**零视觉影响** |

`emotion_map`/`action_map` 是上一轮 VTS 能力改造留下的"只留了消费口"的半成品：字段、类型、客户端分支都在，生产方没写。这一点与团队知识里"运行时 emotion_map 只有消费方没有生产方"一致，本次核对确认成立。

### 1.3 情绪链路：关键词，不是模型选择

- 分类器：`src/companion/emotion.py:39-54`，纯词表子串匹配，词表在 `configs/companion.yaml:65-71`（五族 + `neutral` 兜底）。
- 触发点：web 适配器注册一个回复落账后置钩子（`src/adapters/web/__init__.py:1665-1706`），**只拿最终回复文本**分类，存 `companion_emotion` 事件并把 label 放进待发位（`:1273`、`:1682`）。
- 下发：轮末 flush 发一帧 `{"type":"emotion","label":...}`（`:3125`、`:3291`），契约见 `src/adapters/web/ws_contract.py:26`、`:40-56`，文档见 `docs/design/ws-protocol.md:77`。
- 客户端：`frontend/src/ws/stream.ts:429-435` 认帧 → `frontend/src/stores/companion.ts:666-678` → `runtime.ts:680-721`；30 秒无新帧自动回中性（`stores/companion.ts:911-970`）。

**【事实】** 也就是说：**模型没有"选择表情"的表达能力**，它只输出文本；画面变化是"文本 → 词表 → 六族 → （可能为空的）人工映射"三级衰减，最后一级现在是空的。
**【推断】** 因此当前六族情绪对默认形象是纯开销：一条事件 + 一帧 WS，画面不变。

### 1.4 内置日和：8 个动作、0 个表情

- 下载包与包结构（实测记录）：`docs/design/default-avatar-download.md:61-102`，`hiyori_free/runtime/motion/hiyori_m01..m08.motion3.json`，**1 张贴图、8 个动作**；`hiyori_pro` 整根忽略。
- 生成的 manifest：`states.idle = {"group":"Idle","index":0}`、`emotions={}`、`hit_areas=["Body"]`（`avatar_import.py:106-110`）。
- 官方同族样例（CubismWebSamples 的 `Hiyori.model3.json`，与 `hiyori_free_t08` 不是同一版本，**仅作结构参考**）：`Motions.Idle` 9 条 + `Motions.TapBody` 1 条；`Groups` 只有 `LipSync`/`EyeBlink`；`HitAreas` 只有 `Body`；**没有 `Expressions` 字段**。
- 运行时实际能播到的动作：状态机只会播 `states[state]`，而 manifest 里只有 `idle`（`runtime.ts:661-678`）；点按只播 `Idle` 组 index 0 或 +1（`runtime.ts:987-990`、`:1048-1055`）。**其余 6 个动作文件在界面上没有任何入口。**

**【事实】** 8 个动作文件里，被代码引用到的只有 Idle 组的前两个索引；manifest 里没有"挥手/点头"这类可读名字。
**【推断】** 即使把 8 个动作都列出来，`hiyori_m02.motion3.json` 这种文件名对模型也没有语义——这正是下面"名字从哪来"要解决的问题（VTS 热键有名字，裸 model3 通常没有）。

---

## 2. 模型文件能自动读到什么

### 2.1 Live2D `*.model3.json`

```
FileReferences: { Moc, Textures[], Physics, Pose, DisplayInfo(cdi3), UserData,
                  Motions: { <组名>: [ {File, FadeInTime, FadeOutTime, Sound?}, ... ] },
                  Expressions: [ {Name, File}, ... ] }
Groups:   [ {Target:"Parameter", Name:"LipSync"|"EyeBlink", Ids:[参数名]} ]
HitAreas: [ {Id:"HitArea", Name:"Body"} ]
```

官方样例可直接核对：`Live2D/CubismWebSamples` 的 `Haru.model3.json`（8 个 `F01..F08` 表情、`Idle` 2 条 + `TapBody` 4 条、两条 motion 带 `Sound`、两个热区）与 `Hiyori.model3.json`（无 `Expressions`）。

**可自动枚举**：
- 动作组名、每组条数、每条的文件、淡入/淡出秒数、是否带音效；
- 表情的 `Name` + `File`（`Name` 是作者起的，**唯一可能的可读标签**）；
- `Groups` 里的 LipSync / EyeBlink 参数（决定口型与眨眼由谁驱动）；
- 热区名（点击面）；
- `DisplayInfo`(cdi3) 里的参数/部件显示名（可给 `hidden_drawables` 和诊断用，不含表情语义）。

**读不到**：表情"是什么情绪"、动作"是什么动作"（除作者在 `Name` 里写了）、表情之间是否互斥、哪些动作适合对话中插播。

### 2.2 `*.motion3.json` / `*.exp3.json`

- `motion3.json`：`Meta.Duration`（秒）、`Meta.Fps`、`Meta.Loop`（布尔）、`Curves[]`（`Target: Parameter|Model` + `Id` + `Segments`）。→ **可自动得到时长、是否循环、驱动了哪些参数**（官方样例 `Hiyori_m01.motion3.json`：`Duration=4.7`、`Loop=true`、31 条曲线）。淡入淡出在 model3 或 SDK 侧配置（Cubism SDK Manual "About Motion" 说明按文件设置 fade in/out）。
- `exp3.json`：`Type`、可选 `FadeInTime/FadeOutTime`、`Parameters[{Id, Value, Blend}]`，`Blend ∈ Add|Multiply|Overwrite`（另有 `Subtract` 等，本项目前端不支持，见 `src/companion/vts_import.py:30-31`）。官方 `Haru/expressions/F01.exp3.json` 只有一个 `ParamMouthForm +0.27 Add`。→ **可自动得到它动了哪些参数、怎么混；得不到可读语义**。

### 2.3 VTube Studio 的 `.vtube.json`（我们已在读）

`Hotkeys[{Name, Action, File, HotkeyID}]`、`FileReferences.Model/IdleAnimation/IdleAnimationWhenTrackedLost`、`SavedActiveExpressions`、`ParameterSettings[{Input, OutputLive2D}]`。→ **热键的 `Name` 是人写的可读名字**，这是目前唯一"名字天然可给 AI 看"的来源；`src/companion/vts_import.py:228-312` 已经在用。

### 2.4 VRM / VRMA（暂未支持，供后续对齐）

- VRM 1.0 把 BlendShape 改名 Expression，**预设**为 `happy/angry/sad/relaxed/surprised` + 口型 `aa/ih/ou/ee/oh` + `blink/lookAt`，并允许**自定义命名表情**（Custom Clips），另有 `overrideBlink/overrideLipSync/overrideMouse` 三个覆盖开关（vrm.dev `vrm1/expression`）。
- VRM 0.x 预设是 `joy/angry/sorrow/fun/...`；1.0 用 `happy/relaxed/surprised` 替换，语义更明确（vrm.dev；three-vrm 迁移指南 `VRM.expressionManager.setValue('happy', 1.0)`）。
- `.vrma`（VRM Animation）是独立动画文件，不在 `.vrm` 内；Unity 侧通常以 Animator/Clip 注册。

**可自动枚举**：预设名 + 自定义表情名 + 每个表情绑定的 BlendShape 权重。**读不到**：自定义名的语义、动画与表情的互斥关系。

### 2.5 汇总：哪些能自动、哪些不能

| 维度 | 能否自动 | 说明 |
| --- | --- | --- |
| 有哪些表情 / 动作 | 能 | model3 的 `Expressions`、`Motions`；VTS `Hotkeys`；VRM expression 列表 |
| 稳定标识 | 能 | 文件相对路径 + 组名 + 索引；VTS 用 `HotkeyID` |
| 可读名字 | 部分 | VTS 热签 `Name`、model3 `Expressions[].Name`；裸 motion 只有文件名/组名；`F01..F08`、`hiyori_m02` 对手模型无意义 |
| 参数 | 能 | exp3 的 `Parameters[{Id,Value,Blend}]`；motion3 的 `Curves[].Id` |
| 时长 / 循环 | 能 | motion3 `Meta.Duration`、`Meta.Loop`；表情只有 fade，没有"时长" |
| 互斥 / 优先级 | 不能 | 需要人工规则；VTS 的"同时激活多个表情"靠 Blend 叠加，不是互斥 |
| 情绪语义 | 不能 | 只有"分类器 + 映射"这一条路（且不必是六族） |

---

## 3. 同类产品怎么做

> 本节只引用能打开的来源；抓取失败或页面只返回导航的，明确标为"未逐字核对"，不写成事实。

| 产品 | 自动发现 | 谁来触发 | 是否固定情绪映射 | 来源 |
| --- | --- | --- | --- | --- |
| **VTube Studio**（插件 API） | 能：`ExpressionState` 返回模型全部表情（`name/file/active/parameters/usedInHotkeys`）；`HotkeysInCurrentModel` 返回 `availableHotkeys[{name,type,file,hotkeyID}]` | 外部按名字/ID 触发：`ExpressionActivation{expressionFile,active,fadeTime}`；动作靠 `HotkeyTrigger{hotkeyID}`（`TriggerAnimation` 类型的**热键**），`ModelAnimation` 只是**事件**（只读通知），没有"TriggerAnimation"这种端点 | 否。VTS 本身不做情绪分类，映射是插件的事 | 官方 wiki：<https://github.com/DenchiSoft/VTubeStudio/wiki/API>；端点字段经社区 SDK 生成类型核对（<https://cdn.jsdelivr.net/npm/vtubestudio@3.11.0/src/endpoints.ts>）、pyvts 参考（<https://genteki.github.io/pyvts/toctree3_reference.html>）。**注**：官方 wiki 页面本次抓取只拿到导航，端点名字段以社区 SDK/文档为准 |
| **Live2D Cubism SDK** | 能（模型自带 `Motions`/`Expressions` 声明） | 代码按组名+索引、或按表情名播放；无 AI、无情绪语义 | 否 | `docs.live2d.com/en/cubism-sdk-manual/motion/`；官方样例仓库 `Live2D/CubismWebSamples` |
| **Open-LLM-VTuber** | 部分：模型表情靠人配置 | LLM 输出 `[joy]` 这类标签，正则抽取后推给前端（二手来源描述） | **是**：`emotionMap` 固定 8 个键（`neutral/anger/disgust/fear/joy/smirk/sadness/surprise`）→ 表情名或索引；另有 `defaultEmotion` | 官方文档 <https://open-llm-vtuber.github.io/en/docs/user-guide/live2d/>；标签抽取细节来自第三方评测（<https://andrew.ooo/posts/open-llm-vtuber-offline-ai-companion-review/>），标为**二手** |
| **SillyTavern Live2D 扩展** | 能：从模型设置文件列出表情与动作；文档明说"列表空白 = 模型没定义表情/动作" | 人在设置里逐个指派；表情由 classify 扩展（默认 28 标签、另有 6 标签模型）驱动 | **是（手工）**：`Classified Expressions Mapping` 逐情绪指派表情/动作 | <https://docs.sillytavern.app/extensions/live2d/> |
| **Warudo** | 能：onboarding 自动导入全部 VRM 表情，并可生成按键绑定蓝图 | 蓝图节点 `Toggle Character Expression`；支持 transient（到点自动关）；也可用触发条件自动触发 | 否（不强制情绪词表） | <https://docs.warudo.app/docs/assets/character> |
| **VSeeFace** | 手册有 `Expressions`（表情检测）章节 | 表情检测/热键面板 | 未核对 | <https://www.vseeface.icu/>（本次只确认页面目录存在该章节，正文未核） |
| **ChatdollKit** | 部分：动画在 Unity Animator 注册，表情归 `FaceController` | 语音指令/意图驱动；**Socket 外部控制**可直接下发"说某句、做表情、做手势" | 否（不强制六族） | <https://github.com/uezo/ChatdollKit>（README：`FaceController`、animation registration、external control via Socket、function calling） |
| **VRM / three-vrm** | 能：`expressionManager` 按名字设值 | 调用方按名字 | 预设自带 5 情绪，但允许自定义名 | <https://vrm.dev/en/vrm1/expression/>；<https://pixiv.github.io/three-vrm/docs/documents/migration-guide-1.0.html> |

**归纳（【推断】）**：生态里有两派做法——
- **A 派：固定情绪词表 + 人工映射**（Open-LLM-VTuber、SillyTavern 默认、我们现在的六族）。优点是"想象空间小、模型不用学名单"；缺点是换一个模型就得重新映射，模型里有的表情用不上，模型里没有的映射成空。
- **B 派：枚举模型自带的名字，让调用方按名字选**（VTS 插件 API、Warudo、ChatdollKit Socket、three-vrm）。这批产品的共同前提是**先把清单读出来**，且都**不要求**情绪语义。
- 用户的要求属于 B 派；B 派在 Live2D 上完全可行，因为清单本来就写在 `model3.json` 里。

---

## 4. 推荐设计

### 4.1 总体结构（新增一条"能力清单"链路）

```
导入/加载时扫描模型 ──► avatar.json.capabilities[]（唯一注册面，只追加键）
                              │
装配根 main 读激活形象 ──► 条件注册工具（无能力不注册）
                              │
                       模型调用 avatar_set_expression("微笑")
                              │
                    服务端白名单校验（名字 ∈ 当前形象清单）
                              │
                        WS 帧 avatar_action（已有 hub + frame_lock）
                              │
                桌面端按 capability id 播放（当前已有 playAction/toggleExpression）
                              │
                 安卓 v1：无 Live2D，忽略帧（契约允许）
```

不改的三条底线：`avatar.json` 仍是唯一注册面；WS 是唯一实时通道；客户端不信任帧里的文件路径（只认 id，自己查 descriptor）。

### 4.2 导入即扫描：清单结构与稳定 id

新增 `src/companion/capabilities.py`（纯函数，零网络、零渲染依赖，可单测）：

```python
scan_live2d(model_entry: Path, avatar_root: Path) -> ScanResult
scan_vts(directory: Path, vts_path: Path) -> ScanResult   # 复用 vts_import 现有逻辑
# ScanResult = {capabilities: list[dict], motions: list[dict],
#               expressions: list[dict], groups: dict, hit_areas: list[str],
#               warnings: list[dict]}
```

**能力项（在现有 `capabilities` 上只追加键，旧文件照常读）**

| 键 | 必填 | 说明 |
| --- | --- | --- |
| `id` | 是 | 稳定 id，见下 |
| `kind` | 是 | `expression_toggle` / `action` / `clear_expressions` / `idle`（沿用现有白名单，不改值域） |
| `name` | 是 | **给模型看的名字**（唯一化，见下） |
| `source` | 新 | `model3` / `vts` / `manual` |
| `group` / `index` | 动作必填 | 运行时按 `(group,index)` 播放（现有字段） |
| `file` | 表情/动作 | 形象目录内相对路径（现有字段，用于资源清单与诊断） |
| `params` | 新，可选 | 表情的参数列表 `[{id,value,blend}]`（截断到 16 项） |
| `duration_s` | 新，可选 | 动作时长（读 `motion3.Meta.Duration`） |
| `loop` | 新，可选 | `motion3.Meta.Loop` |
| `supported` | 现有 | 混不了的表情（`Subtract` 等）照旧 `false` |
| `default_active` | 现有 | VTS `SavedActiveExpressions` 照旧 |

> 兼容性依据：`skins.py:90-121` 的校验只检查 `id/kind/name/file/group/index`，其余键原样保留并随 descriptor 下发。**新增键不需要改校验器，也不会让旧形象失败**。

**稳定 id 规则（必须稳定，否则日志/节流/白名单对不上）**

- 表情：`exp:<model3 里的 Name>`；重名/空名 → `exp:<相对路径去扩展名>`；再冲突加 `-2`。
- 动作：`motion:<组名>:<索引>`（组名与索引都来自 model3，重导入不变）。
- VTS：**沿用现有 id**（`vts:<HotkeyID>`、`vts:clear-expressions`、`vts:idle*`），保证老数据与测试不变（`vts_import.py:236-312`）。

**给模型看的名字（唯一化）**

1. VTS 热键 `Name` 优先（人写的，可读）；
2. model3 `Expressions[].Name` 次之（可能是 `F01`，也可能是"微笑"）；
3. 裸动作：`<组名> <序号>`（如 `Idle 2`），**不臆造语义**；组内只有 1 条时直接用组名；
4. 重名追加 `（2）`；最终名字长度 ≤ 24 字符，去控制字符；
5. 自动名字一律不落 `emotion` 语义——只陈述"模型里叫什么"。

**硬上限**：能力总数 ≤ 200；单形象 `capabilities` JSON ≤ 256 KB；超过则截断并写 `warnings`（进 `source.warnings`，设置页已有展示位 `SettingsAppearancePage.vue:489-497`）。

### 4.3 存在哪、什么时候刷新

- **权威位置**：`avatars/<id>/avatar.json` 的 `capabilities`（不新建注册表、不新建数据库表）。
- **扫描标记**：`source.scan = {generator:"live2d-scan/1", model_entry_sha256, scanned_at}`。有该标记 = 清单可信；没有 = 需要补扫。
- **导入时**：三条路径都扫一遍——预设（内置日和）、VTS、用户 ZIP（自带 `avatar.json` 时**只在 `capabilities` 缺席时补**，不覆盖作者手写）。
- **加载时（升级老数据）**：`AvatarStore` 扫描目录时若发现 `capabilities` 缺席，**在内存里补一份给 descriptor**（不写盘）。理由：GET 不产生写副作用；用户没要求刷新就不动他的文件。
- **显式刷新**：新增 `POST /companion/avatars/{id}/rescan`（`force=false` 默认只补缺席键，`force=true` 覆盖自动生成的项，保留 `source=manual` 的项）。设置页在形象卡加一个"重新识别表情/动作"按钮。
- **不做的**：不在每次 GET 都重扫（大模型 JSON 读盘成本）；用 `model_entry` 的 `(size, mtime, sha256)` 做缓存键，与 `resource_manifest.py:26-43` 的缓存口径一致。

### 4.4 给模型看什么：工具 schema 优先，系统信息只做兜底

- **首选工具 schema**：`name` 用 enum 列出全部可用名字。理由：enum 是"模型里没有的就不提供"的最强表达，模型无法编造；且不需要在系统提示里堆一长段清单。
- **系统段**：不加固定清单。只在有形象且能力数 > 0 时追加**一行**事实（可选，P2）：`当前形象有 N 个表情、M 个动作，需要时用 avatar_* 工具`。位置在 `src/kernel/context.py:243-267` 的系统段末尾（灵魂 + 指令 + 日期 + 今日视图 + 逐库提示词之后）。**不放名字列表**——避免前缀膨胀与"提示词漂移"。
- **数量闸**：名字 ≤ 32 个时全量进 enum；32–64 进 enum 但描述里只写分组统计；> 64 不进 enum（改为字符串 + 描述里列前 40 个），并提示模型"不确定时先问用户"。三种形态都零新工具。

### 4.5 三个工具 + 条件注册

| 工具 | 参数 | 何时注册 | 返回 |
| --- | --- | --- | --- |
| `avatar_set_expression` | `name`（enum，必填） | 激活形象存在 `kind=expression_toggle` 且 `supported!=false` 的项 | 成功：`已换成「微笑」`；未知：`这个形象没有叫「X」的表情（可用：…）` |
| `avatar_clear_expression` | 无 | 存在 `kind=clear_expressions`，**或**存在任意表情项（客户端 `clearExpressions` 恒可用） | `表情已清除` |
| `avatar_play_motion` | `name`（enum，必填） | 存在 `kind=action` 且 `supported!=false` 的项（**不含 `idle`**） | 成功：`做了一个动作：「挥手」`；未知同型 |

注册机制**照抄截屏链的成熟形态**（这是本仓库已验证的"条件能力 → 条件工具"模式）：
- 工具模块持 `_SLOT`，`activate_avatar_tools(dispatcher, capabilities)` / `deactivate_avatar_tools()`（`src/tools/screencap.py:376-401`）；
- 装配根在 companion 装配处调用（`src/main.py:1390-1418` 同型），任何异常 → 注销，不炸启动；
- 无能力 = `REGISTRY.pop`，模型**看不见**工具（这是"不提供"的准确含义，比"提供但报错"更干净）。
- 形象切换到另一个模型时**重注册**（沿用 `pa_cells` 热更新路径 `src/main.py:1644`、`:1674`、`:3143` 的同型调用点）。

### 4.6 服务端白名单校验 + WS 帧

**校验（工具执行体内，唯一判据 = 当前激活形象的清单）**
1. 名字精确匹配 `name`（大小写敏感；不做模糊匹配、不做拼音）；
2. `kind` 必须与工具匹配（`avatar_play_motion` 不接受表情名）；
3. `supported == false` 直接拒绝（并告诉模型"该表情混不了，别用"）；
4. 形象可能在调用瞬间被切换 → 每次调用重读 activation（`AvatarStore.active_id()` + manifest），不缓存旧清单；
5. 校验只读，不改任何文件。

**下发帧（新增下行帧类型，追加式）**

```json
{"type":"avatar_action","session_id":"s_...","request_id":"ava_<hex>",
 "avatar_id":"hiyori","action":"expression_on|expression_off|clear_expressions|motion",
 "capability_id":"motion:Idle:0","fade_ms":300}
```

- 契约改动是**追加**：`ws_contract.py` 的 `FRAME_*` + `DOWNLINK_FRAME_TYPES` + `FRAME_REQUIRED_FIELDS`；`docs/design/ws-protocol.md` 增行；`tests/unit/test_ws_contract_frames.py` 加黄金帧。旧客户端按"忽略未知帧"契约不受影响（`docs/design/ws-protocol.md:27`）。
- **不下发文件路径**：帧里只有 `capability_id`，客户端在自己已加载的 descriptor 里查；查不到就忽略（模型/形象刚切换的竞态自然消解）。
- 用 `hub.conns_for(session_id)` + `self._frame_lock()`（`src/adapters/web/__init__.py` 已有；截屏的 `CaptureDispatcher` 是同一把锁，见 `_capture.py:77-125`）。
- **不新增 T0 事件**：`tool_call`/`tool_result` 已经完整记录"模型调了什么、结果如何"，足够审计。若产品要"表情使用统计"，再加 `companion_action` 事件（event_registry 只追加行）。

### 4.7 客户端播放与降级

- 帧处理：`frontend/src/ws/stream.ts` 认帧（与 `emotion` 同型）→ `stores/companion.ts` 转发 → `runtime.ts` 现有 `toggleExpression(id,on)` / `playAction(id)` / `clearExpressions()`（`runtime.ts:732-780`）。**客户端几乎零新增逻辑**：这三个方法今天已经被控制面板调用（`frontend/src/views/CompanionPartsPanelView.vue:70`、`:153`）。
- 失败降级：能力找不到 / `supported:false` / 表达加载失败 / 运行库缺席 → 静默（不弹错、不影响对话），日志一条 debug。与现有"形象是增强面"哲学一致。
- 客户端回执：**v1 不做**。工具结果只承诺"已下发"。理由：`emotion` 帧今天也没有回执；加回执等于给增强面引入超时与失败态，收益不足。若后续要"说到做到"，再照 `CaptureDispatcher` 加 `avatar_action_ack`（上行可选帧，800ms 超时，超时按已下发处理）。
- 形象窗口不在前台 / 用户关了悬浮窗：帧照发，客户端无渲染实例时静默（现状已如此）。

### 4.8 节流、打断、并发

| 问题 | 做法 |
| --- | --- |
| 模型一轮里连调 5 次 | 服务端按会话令牌桶：表情 ≥ 1000ms、动作 ≥ 400ms 间隔；超频**不排队**，返回 `刚刚已经换过表情了，等一下再换`（让模型学会，而不是让用户看到抖动） |
| 动作还在播又来新动作 | 客户端已是"单槽替换"（`runtime.ts:758-780`：`stopAllMotions()` 后播新）；服务端不额外协调 |
| 用户打断（语音插话） | 沿用现有 `user_activity` 打断（`docs/design/ws-protocol.md:117-125`、`:147`）；客户端在打断时清掉**AI 设的**表情（保留用户手点的），服务端不介入 |
| 表情停留多久 | 建议 TTL：AI 设的表情在下一轮回复开始或 40s 后自动清（客户端定时器，与现有 30s 情绪衰减同型 `stores/companion.ts:911-970`）。**需产品拍板**（见第 8 节） |
| 并发多端 | 帧发给该会话全部连接；桌面双窗口（主窗 + overlay）各自渲染，天然一致；`request_id` 只用于日志 |
| 状态机抢占 | `setState` 会 `stopAllMotions()` 并播状态动作（`runtime.ts:661-678`）→ 说话时触发动作可能被吞。设计上**动作只在 `idle` 态真正可见**，描述里让模型"想比划时先说话/或在句末调用"，不额外加锁 |

### 4.9 空闲、眨眼、口型仍归运行时

不通过工具、也不让模型控制：
- 空闲动作：`states.idle` → 运行时循环；
- 眨眼：`Groups.EyeBlink` → 渲染库自动；
- 口型：`Groups.LipSync` / `params.mouth_open` → 语音流驱动（`runtime.ts:34`、`:711-718` 有"表情剔除口型参数"的保护）；
- 呼吸/物理：`physics3.json` 自动。

理由：这些是"每帧连续量"，模型只能给离散指令；让模型管会让画面抖。**能力清单里也不暴露它们**（只暴露 `kind=action|expression_toggle`）。

### 4.10 明确不做

- 不做"六族 → 表情"的必填映射；
- 不自动给表情编情绪名（`F01` 就叫 `F01`，除非作者写了名字；宁可让模型按名字+描述猜，也不写假语义）；
- 不做"模型自己上传 ZIP 后立即切换"；
- 不在服务端解析 `.moc3` 二进制（只读 JSON 面）；
- 不支持音视频与 VRM 渲染（VRM 只留扫描接口位，渲染不在本期）。

---

## 5. 与"六种情绪"的关系

**定位：六族从"唯一入口"降级为"可选语义提示 + 兜底"。**

| 场景 | 行为 |
| --- | --- |
| 模型主动调用 `avatar_set_expression` | 以工具为准；本轮的 `emotion` 帧**跳过**（避免分类器覆盖模型选择）。实现上：工具执行时置会话级 `explicit_avatar_turn` 标记，flush 时若置位则不发 `emotion` 帧 |
| 模型没调用 | 保持现状：分类器 → `emotion` 帧 → `emotion_map`/`emotions` 查表；两个映射都空 = 画面不变（对日内置形象就是这种情况） |
| 用户手工写了 `emotion_map` | 继续生效（老行为不回退），只是不再是唯一路径 |
| 模型里没有任何表情 | 不注册 `avatar_set_expression`；`emotion` 帧照发但无消费方（可观测性上会看到"发了没用"，建议后续在 descriptor 里标 `emotion_effective:false` 以便诊断，属 P2） |

**红线**：不要求用户手工映射任何一个表情；映射表存在与否都不影响 AI 按名字调用。

---

## 6. 分端

| 端 | 现状 | 本期设计 |
| --- | --- | --- |
| 桌面（Tauri + Vue） | 完整渲染：表情合成、动作播放、控制面板手动触发（`CompanionPartsPanelView.vue`） | **完整支持**：`avatar_action` 帧 → 现有三个方法；工作量为"接一帧 + 加定时器" |
| 安卓 v1（Capacitor，无 Live2D） | 形象页只是圆形头像 + 呼吸/缩放（`docs/design/android-tabs-avatar.md:54-68`），WS 只解析 `emotion` 等帧（`mobile/src/ws/stream.ts:268-270`），无表情/动作 | **工具不可用**：不发帧也不谎报。实现"客户端能力声明"：桌面连接建立后发一次上行 `client_hello {client:"desktop", features:["avatar_actions"]}`（上行未知帧服务端本就忽略，`docs/design/ws-protocol.md:27`）；分发器只认带该特性的连接，没有就返回 `当前设备不显示 Live2D 形象，动作没有执行`。**兜底（若不想加 hello）**：有连接就发、工具返回"已下发"，手机端静默——**需产品选**（见第 8 节） |
| 安卓 v2（Live2D 由后端提供运行库与模型） | 规划中 | 开放同一套帧；只需实现 `avatar_action` 处理器 + 复用 `capability_id` 查表；服务端零改动 |
| 老版本桌面（未实现该帧） | 忽略未知帧 | 工具仍注册（服务端不知道客户端版本）；结果"已下发"但画面不变。若加了 `client_hello`，老桌面不会声明特性 → 得到诚实的"设备不支持" |

---

## 7. 迁移与兼容

| 情况 | 处理 | 依据 |
| --- | --- | --- |
| 老 `avatar.json` 没有 `capabilities` | 加载时内存补扫（不写盘）；descriptor 带出清单；工具可用 | 只追加键，不改必填 |
| 老 `avatar.json` 有 `capabilities`（VTS 导入） | 原样信任；`source=manual`（未标）视为人工，重扫不覆盖 | 作者意图优先 |
| 手工覆盖 | 支持：`capabilities` 里 `source:"manual"` 的项重扫时保留；`force=true` 才清 | 避免"删了又回来"式的覆盖 |
| VTS 重导入 | 现有 id 不变（`vts:<HotkeyID>`），自动补 `duration_s/loop/source` | 测试 `tests/companion/test_vts_import.py:120-155` 断言 id 与结构，必须保持绿 |
| 导入/导出 ZIP | 新键随 `avatar.json` 原样往返（导出是整目录打包 `avatar_import.py:462-495`） | 无需改动 |
| `emotion_map` / `action_map` / `emotions` | **保留不删**（老配置仍读）；文档标注为"可选/兼容键" | 不破坏现网配置 |
| 服务端 ↔ 客户端版本 | 服务端新增帧；老客户端忽略 → 只丢"新能力"，不丢对话；新客户端对老服务端 = 收不到帧 | 团队"版本兼容"原则 |
| 事件/配置版本 | 不新增事件类型、不改 `config_version`；若后续加 `companion_action` 事件才需要 event_registry 追加行 | 契约只追加 |

---

## 8. 测试点、工作量、风险、待拍板

### 8.1 测试点（按层）

**扫描器（新增 `tests/companion/test_capabilities_scan.py`，合成数据 + `tmp_path`）**
1. model3 有 `Expressions` + `Motions`（Idle 2 / TapBody 1）→ 项数、id、名字、`duration_s`、`loop` 正确；
2. 重名表情 / 空 `Name` → 稳定 id 与唯一名字；
3. `Subtract` 混法 → `supported:false` + warning；
4. 引用文件缺失 / 逃逸路径 → 拒绝（复用 `avatar_store._safe_relative` 口径）；
5. 无 `Expressions` 的模型（Hiyori 形态）→ 表情列表为空、动作列表非空；
6. 能力数超限 → 截断 + warning；
7. 同一模型两次扫描 → 逐字节相同的清单（幂等）。

**导入/加载**
8. 预设路径（内置）生成 `capabilities` 且 `emotions` 仍为 `{}`（不破坏老断言 `tests/companion/test_default_avatar_official_package.py:48-56`）；
9. VTS 导入：老 id 不变 + 新键追加（扩 `tests/companion/test_vts_import.py`）；
10. 老 manifest 无 `capabilities` → descriptor 内存补齐，磁盘文件字节不变；
11. `POST .../rescan` 幂等、`force` 语义、`manual` 项保留。

**工具层（`tests/unit/test_avatar_tools.py`）**
12. 无能力 → `REGISTRY` 里没有三个工具；
13. 有能力 → 三个工具按 kind 分别注册（只有表情就不注册 `play_motion`）；
14. 未知名字 / 错 kind / `supported:false` → `ok=false` 与可读文案；
15. 无连接 → `当前没有能显示形象的桌面端`；
16. 节流：1s 内第二次 → `ok=false` + "等一下"。

**协议层**
17. `ws_contract` 黄金帧：新帧必填字段、`frame_spec_errors` 通过；
18. 下发帧只有 `capability_id`，不含任何文件路径（防泄露/防伪造断言）。

**前端（vitest）**
19. `avatar_action` 帧 → 调 `toggleExpression`/`playAction`/`clearExpressions`；未知 id 忽略；
20. 40s TTL 清表情；打断清 AI 表情、保留手动表情。

**characterization（不联网、只合成数据）**
21. 无形象/无能力时：旧路径逐字节等价（不再新增 `emotion` 之外的帧、不新增日志级别）。

### 8.2 工作量（按规模，不排期）

| 块 | 规模 | 触及文件（估） |
| --- | --- | --- |
| 扫描器 + 稳定 id + 单测 | **M** | 新增 `src/companion/capabilities.py`（~350 行）；`avatar_store.py` 加载补扫（~40 行）；测试 ~250 行 |
| 清单写入三入口 | **S** | `avatar_import.py`（预设分支 + 用户 ZIP 补键）、`vts_import.py`（追加新键）、`default_avatar.py`（无需改） |
| 工具 + 分发器 + 条件注册 | **M** | 新增 `src/tools/avatar_tools.py`（~200 行）；`src/main.py`（~30 行）；`web/__init__.py`（分发器 ~80 行） |
| WS 契约 + 文档 + 黄金帧 | **S** | `ws_contract.py`、`docs/design/ws-protocol.md`、`tests/unit/test_ws_contract_frames.py`、`docs/api/server-api.md` |
| 桌面端 | **S** | `frontend/src/ws/stream.ts`、`stores/companion.ts`、`companion/runtime.ts`（TTL） |
| 安卓 | **XS** | 无改动（v1）；若加 `client_hello` 则 +1 帧 + hub 记录（**S**） |
| 变更记录 | **XS** | `docs/changelogs/server.md`、`pc.md` |

**总规模：M（一个可独立验收的小改造）**，可分两步走：第一步"扫描 + 清单写盘 + rescan 接口"（无 AI 工具，先把事实补上）；第二步"工具 + 帧 + 客户端"。

### 8.3 风险

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| 名字不可读（`F01`、`Idle 2`） | 模型只能瞎猜，效果随机 | enum 里给名字 + 组名；描述里明说"这些名字来自模型，不确定就先问用户"；支持手工改名（`manual` 项） |
| 模型频繁调用 | 表情抖动、token 浪费 | 节流 + 返回可读拒绝理由（让模型自我纠正） |
| schema 膨胀 | 每轮 token 上涨 | 32/64 上限 + 超出退化为字符串参数 |
| 老客户端忽略帧 | "说做了其实没做" | `client_hello` 特性声明（推荐）；或产品接受"乐观下发" |
| 语音说话时动作被状态机吞 | 动作不可见 | 描述引导在句末/待机时调用；不额外加锁（保持简单） |
| VTS id 变化 | 老数据节流/日志对不上 | 固定沿用 `vts:<HotkeyID>`；新键不参与 id |
| 大模型 JSON 扫描耗时 | 导入变慢 | 只读 JSON 文本（moc3/贴图不读）；单文件 ≤ 2MB 才解析；结果缓存 `(size,mtime)` |
| 版权/许可 | 内置模型许可限制再分发 | 只读用户本机文件；不把模型内容写进仓库/日志（`docs/design/default-avatar-download.md:31-59` 的口径不变） |

### 8.4 需要产品拍板的点

1. **AI 能不能"主动"换表情/做动作**（用户没提要求时）——影响是否要更强的节流与"被打断即停"。
2. **AI 设的表情什么时候消失**：下一轮开始 / 固定 TTL（建议 40s）/ 直到用户点按。三者体验差别很大。
3. **手机端（v1 无 Live2D）遇到 AI 调形象工具**：诚实报"当前设备不显示形象"（需加 `client_hello`）还是乐观下发、静默失败（零协议改动）。
4. **是否允许用户给表情改名**（把 `F01` 改成"微笑"）：改了就落进 `avatar.json`（`manual` 项），会影响导出与共享。
5. **带 `Sound` 的动作**要不要播声音（会和语音/TTS 抢声道）——建议默认不播，仅记录 warning。
6. **内置日和要不要补一份"友好清单"**（例如把 Idle 组 8 条标成"待机变化 1..8"）：这属于人工语义，和"不臆造"原则冲突，需明确由产品决定并标注为人工。

---

## 附录 A：`avatar.json` 能力项示例（VTS 与裸 model3 各一）

```json
{
  "capabilities": [
    {"id":"vts:hk-wave","kind":"action","name":"挥手","source":"vts",
     "group":"VTSActions","index":0,"file":"Animation/wave.motion3.json",
     "supported":true,"default_active":false,"duration_s":2.4,"loop":false},
    {"id":"vts:hk-smile","kind":"expression_toggle","name":"微笑","source":"vts",
     "expression":"vts:hk-smile","file":"Exp3/smile.exp3.json",
     "supported":true,"default_active":false,
     "params":[{"id":"ParamMouthForm","value":0.8,"blend":"Add"}]},
    {"id":"motion:Idle:2","kind":"action","name":"Idle 2","source":"model3",
     "group":"Idle","index":2,"file":"motion/hiyori_m02.motion3.json",
     "supported":true,"default_active":false,"duration_s":4.7,"loop":true}
  ],
  "source": {"type":"vts","scan":{"generator":"live2d-scan/1","model_entry_sha256":"…","scanned_at":"…"}}
}
```

## 附录 B：工具 schema 草案

```json
{
  "name": "avatar_set_expression",
  "description": "切换当前 Live2D 形象的静态表情。只能用列表里的名字；列表来自模型文件，名字本身不保证表达情绪含义。表情会覆盖之前的表情，需要恢复时调用 avatar_clear_expression。",
  "parameters": {
    "type": "object",
    "properties": {
      "name": {"type": "string", "enum": ["微笑", "惊讶", "F03"]}
    },
    "required": ["name"]
  }
}
```

```json
{
  "name": "avatar_play_motion",
  "description": "播放一次模型自带动作（说完话、待机时可见）。不做空闲/眨眼/口型——那些由运行时自动处理。名字来自模型文件，括号里是动作组与条数。",
  "parameters": {
    "type": "object",
    "properties": {
      "name": {"type": "string", "enum": ["挥手", "点头", "Idle 2"]}
    },
    "required": ["name"]
  }
}
```

## 附录 C：WS 帧草案

下行（新增，追加到 `DOWNLINK_FRAME_TYPES`）：

```json
{"type":"avatar_action","session_id":"s_xxx","request_id":"ava_9f2c",
 "avatar_id":"hiyori","action":"motion","capability_id":"motion:Idle:2","fade_ms":300}
```

- `action ∈ expression_on | expression_off | clear_expressions | motion`；
- 必填字段与 `emotion` 同型（`session_id` 可为 null 广播，但形象帧建议恒带会话）；
- 客户端规则：`capability_id` 不在自己的 descriptor 里 → 忽略整帧；不因畸形/未知而断连（沿用 `docs/design/ws-protocol.md:27`）。

## 附录 D：证据索引

| 主题 | 位置 |
| --- | --- |
| manifest 结构与校验 | `src/companion/skins.py:44-55`、`:65-85`、`:90-121`、`:124-166` |
| 目录注册与 descriptor | `src/companion/avatar_store.py:1-23`、`:67-83`、`:99-129` |
| ZIP 导入与预设 | `src/companion/avatar_import.py:83-137`、`:374-456` |
| 内置日和下载/元数据 | `src/companion/default_avatar.py:83`、`:945-959`、`:1012-1035`；`configs/companion.yaml:56-80`；`docs/design/default-avatar-download.md:61-130` |
| VTS 导入生成能力 | `src/companion/vts_import.py:202-312`、`:334-383`、`:417-436` |
| 六族分类 | `src/companion/emotion.py:39-54`；`configs/companion.yaml:65-71`；`src/events.py:88-93` |
| 事件与帧 | `src/adapters/web/__init__.py:1265-1274`、`:1658-1706`、`:3125`、`:3291`；`src/adapters/web/ws_contract.py:22-56`；`docs/design/ws-protocol.md:77` |
| 客户端消费 | `frontend/src/ws/stream.ts:429-435`；`frontend/src/stores/companion.ts:666-678`、`:911-970`；`frontend/src/companion/runtime.ts:661-780`、`:987-990`、`:1048-1055` |
| 手动控制面板 | `frontend/src/views/CompanionPartsPanelView.vue:70`、`:153`；`frontend/src/views/CompanionView.vue:202-225` |
| 条件工具注册先例 | `src/tools/screencap.py:376-401`；`src/main.py:1390-1418`；`src/adapters/web/_capture.py:77-125` |
| 工具注册与执行边界 | `src/tools/registry.py:131-147`、`:589-652`、`:654-731` |
| 系统段组装点 | `src/kernel/context.py:243-267` |
| 安卓现状 | `docs/design/android-tabs-avatar.md:54-68`；`mobile/src/ws/stream.ts:268-270`；`mobile/src/views/AvatarView.vue:43-48`（圆形头像与降级链） |

**外部来源**（与第 3 节一致）：

- VTube Studio 插件 API：<https://github.com/DenchiSoft/VTubeStudio/wiki/API>；端点字段核对自社区 SDK <https://cdn.jsdelivr.net/npm/vtubestudio@3.11.0/src/endpoints.ts> 与 pyvts <https://genteki.github.io/pyvts/toctree3_reference.html>。
- Live2D Cubism SDK 动作手册：<https://docs.live2d.com/en/cubism-sdk-manual/motion/>；官方样例仓库 <https://github.com/Live2D/CubismWebSamples>（`Hiyori.model3.json`、`Haru.model3.json`、`Haru/expressions/F01.exp3.json`、`Hiyori/motions/Hiyori_m01.motion3.json`）。
- Open-LLM-VTuber Live2D 指南：<https://open-llm-vtuber.github.io/en/docs/user-guide/live2d/>；标签抽取细节（二手）：<https://andrew.ooo/posts/open-llm-vtuber-offline-ai-companion-review/>。
- SillyTavern Live2D 扩展：<https://docs.sillytavern.app/extensions/live2d/>。
- Warudo 角色与表情：<https://docs.warudo.app/docs/assets/character>。
- VSeeFace：<https://www.vseeface.icu/>（仅确认目录含 Expressions 章节）。
- VRM 1.0 表情：<https://vrm.dev/en/vrm1/expression/>；three-vrm 迁移指南：<https://pixiv.github.io/three-vrm/docs/documents/migration-guide-1.0.html>；VRM 表情总览：<https://vrm.dev/en/vrm/vrm_features/>。
- ChatdollKit：<https://github.com/uezo/ChatdollKit>。
