# 验收报告（复测）：空配置启动 + 三端缺模型提示（r2）

- 基线：干净 main `ce43eb5840fb961fc20b97045506bf79911af6cd`
- 补丁：`setup-status-r2.patch`，sha256 `08e6f225bcc03ad6cddc3fee70de166e0dc7d819871393c4269700ff4062c597`（本地复核一致）
- 应用：干净副本 `git am` 5 提交；HEAD 树 `8b6980a8…` == `348e7ac^{tree}`（`git diff 348e7ac HEAD` 为空）
- 环境：PostgreSQL 17.12 + pgvector 0.8.0（新库 assistant_r2）、Python 3.13、Node 22、Chrome 157；无 JDK/Android SDK
- **结论：通过**（上次 P1 已修复并复现验证；P2 文案已修复；仅剩 P3 观察项）
- 产品代码未修改、未提交、未推送

## 上次 P1 复测（关键）

场景完全按验收要求执行：全新运行根、无 `.env`、无模型/密钥启动 → 默认形象自动下载并激活 → 绑定对话与向量模型 → 重启。

| 步骤 | 结果 |
|---|---|
| 启动（XDG 平台运行根，未设 `ASSISTANT_RUNTIME_DIR`） | `GET /config/setup-status` → 200、`ready=false`、`required_missing=[chat,embedding]` |
| 默认形象 hiyori 自动下载 + 激活 | 模型落 `运行根/data/avatars/hiyori`；`set_active` 写 **运行根** `configs/companion.local.yaml`（`active_skin: hiyori`） |
| 代码目录是否新增 `configs/*.local.yaml` | **没有**（代码目录 `configs/` 全程无 `*.local.yaml`） |
| 代码目录是否新增 `data/`、`logs/`、`.env` | **没有**（全程干净，`git status` 无新增） |
| 管理接口绑定 chat/embedding（与设置页同源） | provider 201、模型 201/201、`PUT /config/roles/chat|embedding` **200**（上次为 500 热重载失败），`setup-status` 立即 `ready=true`，无需重启 |
| 重启后 | `ready=true`、`required_missing=[]`、`providers=[dashscope,openai,qamock]`；`POST /chat` 202 并收到 mock 回复 → **配置未丢失** |
| 重启后代码目录 | 仍无 `data/`（数据只在运行根），`configs/*.local.yaml` 仍为零 |

`init --all` + 体检一致性（全新副本、默认运行根）：
- `init --all` 产物：`运行根/configs/{models,speech,image}.local.yaml`（0600）、`运行根/.env`（0600）、soul 模板、身份标记；重复执行全部「跳过（永不覆盖）」，代码目录保持干净。
- `config_lifecycle check`：`models local ok`、`speech/image local ok`（指向运行根），生效来源 `tracked⊕local（逐层继承）`。
- 旧部署判定：仓库出现 `data/`（或 `logs/`、根 `.env`）时仍按原路径解析、不迁移。

## 上次 P2 复测

- 安卓缺两项（360/320）：提示条只有「暂时无法发送消息；在电脑端配好对话模型后会自动恢复，不需要重启 App。」，标题「服务端还缺对话模型和向量模型，请在电脑端配置」；**不再出现「聊天仍可正常使用」**（`containsChatStillWorks=false`），发送禁用、草稿保留、无溢出/遮挡。
- 仅缺向量（360/320）：仍显示「聊天仍可正常使用；记忆/知识库暂不可用。」，聊天可发可回（口径正确）。

## 自动化结果（r2）

| 项 | 结果 |
|---|---|
| 后端 compileall | 通过 |
| 后端 pytest | **1739 passed / 1 failed / 139 skipped**（唯一失败 `test_tools_registry_access_gate::…[authorised-area]` 在基线 `ce43eb5` 上同样失败，属既存环境问题） |
| 修复相关后端用例 | 25 passed（runtime-root-consistency/defaults、setup-status、web-setup-status、init-all） |
| 电脑端 typecheck / test / build | 全通过；65 文件 / **474 用例**；构建成功 |
| 安卓 typecheck / test / build / cap sync | 全通过；38 文件 / **240 用例**（较上版 +2）；3 个插件同步 |
| 安卓 setup 相关用例 | 18 passed |
| Gradle / 真机 | **未验证**（无 JDK/Android SDK） |
| Tauri 壳 | **未验证**（浏览器 + 假 Tauri 桥） |

## 回归结果

- 空配置 503：`POST /chat` → 503 `model_not_configured`，无堆栈；用户消息不落账；`ready=false`。
- 补配置热生效：PC 提示 28.1s 自动收起；安卓切回前台 0.5s 收起（均无重启）。
- 电脑端 1440/1280/940 × 四场景：缺两项（阻断、禁发、草稿保留 `kept=true`）、仅缺向量（非阻断、可发可回）、齐全（无提示）、旧服务端 404（「配置状态不可用」且聊天正常）/ `ready=null`（静默且聊天正常）；跳设置高亮 chat 卡；无横向溢出；不压输入框；提示文案无密钥/渠道/模型线索。
- 503 不重复：PC 1 次请求、1 条气泡、重试按钮在；安卓 1 次请求、1 条失败气泡（唯一文案探针）。
- 安卓 360/320：提示条不遮挡输入框与四页签；齐全态无提示；旧服务端 404/null 弱提示且可聊。
- 页面回归：PC 12 条路由全部渲染，账本页无错误（补 QA dev 代理后）、搜索 8 条结果并 anchor 跳转；安卓四页签切换正常、跨页签草稿保持、消息区可滚动。

## P3 观察（不阻塞）

- `.env.example` 第 53 行注释仍写「roles.embedding 必须绑定…否则后端启动失败」，与 0.11.0 空配置降级语义相反（`docs/configuration.md` 已更新）。
- `docs/changelogs/server.md` 中「新装默认统一运行根」条目仍写旧部署判据含 `configs/*.local.yaml`，与后续修复条目（不再作为判据）表述冲突。
- 空配置期间灵魂演化周期性记 ERROR + 调用栈（`ModelNotConfiguredError`），仅日志噪声，不影响 HTTP。
- 旧服务端口径两端不一致：PC `ready=null` 完全静默，安卓显示弱提示「模型配置状态不可用」。
- 首页首装提示条同屏 4 行（含 rerank/vision 可选项），信息量偏大（按设计）。

## 未验证项

Tauri 壳（托盘/钥匙串/自动更新/透明窗口、Windows 构建）；安卓真机（相机/分享/应用锁/小部件/安装包更新/真机前后台）与 Gradle `assembleDebug`；真实模型服务（mock LLM，仅验流程）。

## QA 环境说明

- 仅在 QA 副本 `/tmp/qa/setup-r2/frontend/vite.config.ts` 增加 `/accounting` dev 代理（浏览器取证用）。
- 电脑端用假 `window.__TAURI__` 桥替代系统钥匙串；安卓用 Capacitor Web 回落 + localStorage 设置。
