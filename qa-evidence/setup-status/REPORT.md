# 验收报告：空配置启动 + 三端缺模型提示

- 待验版本：干净 main `ce43eb5840fb961fc20b97045506bf79911af6cd`
- 补丁：`setup-status.patch`，sha256 `cb0abe014d7a937bcadaae1e0f8629ee0068340e1fca14d0f92103a423edfaec`（本地复核一致）
- 应用方式：干净副本 `git am`（3 提交）→ 最终树 `effd586…` == `e2abf88^{tree}`（`git diff e2abf88 HEAD` 为空）
- 环境：PostgreSQL 17.12 + pgvector 0.8.0（新库 assistant_setup）、Python 3.13 venv、Node 22.23.4、Chrome 157（CDP），无 JDK/Android SDK
- 验收结论：**不通过（1 项 P1 阻塞）**；产品代码未修改、未提交、未推送

## 自动化结果

| 项 | 命令 | 结果 |
|---|---|---|
| 后端编译 | `python -m compileall -q src` | 通过 |
| 后端单测 | `pytest -q` | 1733 passed / 1 failed / 139 skipped（唯一失败 `test_tools_registry_access_gate::test_a_symlink_loop_is_denied…[authorised-area]` 在基线 `ce43eb5` 上同样失败 → 既存环境问题，与本补丁无关） |
| 本批新增后端用例 | 5 个文件 | 23 passed |
| 电脑端 | `typecheck` / `vitest` / `build` | 全通过；65 文件 / 474 用例；构建成功 |
| 电脑端新增用例 | `tests/model-setup-status.test.ts` | 11 passed |
| 安卓端 | `typecheck` / `vitest` / `build` / `cap sync android` | 全通过；38 文件 / 238 用例；3 个插件同步 |
| 安卓新增用例 | setup-status / chat-view-setup / chat-model-503 | 16 passed |
| Gradle / 真机 | — | **未验证**（无 java / Android SDK） |
| Tauri 壳 | — | **未验证**（浏览器 + 假 Tauri 桥，仅验 Web 层） |

## P1 阻塞

**P1-1 新装默认运行根与覆盖层定位口径不一致：路径中途翻转 → 补配置热重载失败、重启后配置丢失、数据根搬家**

- 现象链（全新安装、未设 `ASSISTANT_RUNTIME_DIR`/显式路径、代码目录干净）：
  1. 启动正确落到平台运行根 `/tmp/qa/xdg/MyAIAssistant`（data/logs/configs/.env 均在外）；
  2. 首启默认形象（hiyori）自动下载并 `set_active`，把 `companion.local.yaml` **写进代码目录** `configs/`；
  3. 该文件让 `legacy_layout_present()` 由 False 变 True，`runtime_dir()` 运行期变为 None，后续解析全部翻到代码目录；
  4. 管理接口（桌面设置页同源）写模型配置成功（201/201），但 `PUT /config/roles/chat|embedding` 返回 **500**「热重载失败…api_key_ref runtime:providers/qamock 未设置」，`setup-status` 仍 `ready=false`；
  5. 重启后 `ready=false`、`POST /chat` 再次 503（运行根里写好的配置不再被装载），且代码目录新增 data/logs（与运行根数据分裂）。
- 对照：显式 `ASSISTANT_RUNTIME_DIR=/tmp/qa/xdg/MyAIAssistant` 时同一套流程全部正常（空配置 503 → 补配置热生效 ready=true → 重启仍 ready=true）。
- 同根因旁证：`init --all` 把 models/speech/image 覆盖层写到运行根，随后 `config_lifecycle check` 仍报 `models local absent`、生效来源=tracked（装载器/体检看代码目录）。
- 定位（只读，未改）：`src/common/paths.py`（`local_config_explicit`/`legacy_layout_present`/`default_runtime_root`）、`src/common/config_sources.py`（`_paths.local_overlay_path`）、`src/llm/providers.py`（`_sources`/`_local_config_path`）、`src/companion/skins.py`+`avatar_store.py:set_active`。
- 证据：`logs/path-drift-p1.txt`、`logs/overlay-path-probe.txt`、`logs/bind-chat-500.json`、`logs/bind-embed-500.json`、`json/setup-status-after-restart.json`。

## P2 建议（不阻塞发布，但影响理解）

- **P2-1 安卓「缺两项」提示自相矛盾**：同屏同时出现「暂时无法发送消息；在电脑端配好对话模型后会自动恢复」与「聊天仍可正常使用；记忆/知识库暂不可用」。缺 chat 时后者不成立。位置 `mobile/src/stores/setup.ts` `setupNotice` blocked 分支。证据：`shots/mobile-320-empty.png`、`json/mobile-measure-320-empty.json`。

## P3 观察

- `.env.example` 注释仍写「roles.embedding 必须绑定…否则后端启动失败」，与本版「缺席降级关键词检索」相反（`docs/getting-started.md` 已更新，`.env.example` 漏改）。
- 电脑端顶栏模型 chip 在缺对话模型时仍显示 tracked 绑定 `openai/gpt-4o`（`GET /config` 口径），与提示条「还没有配置」并存，易误解。
- 空配置期间灵魂演化每次触发都记 ERROR + 调用栈（`ModelNotConfiguredError`，日志噪声；HTTP 503 响应本身无堆栈）。
- 旧服务端口径两端不一致：PC `ready=null` 完全静默，安卓显示「模型配置状态不可用」弱提示（都不阻塞）。
- 服务端提交说明写 `/setup/status`，实际端点为 `/config/setup-status`（文档/提交口径小偏差）。
- 空配置时提示条同屏列 4 行（含 rerank/vision 可选项），首启信息量偏大（按设计如此，仅记录）。

## 逐条验收

### ① 空配置启动（通过）
- 全新运行根、无 `.env`/密钥：后端启动并完成迁移（public 26 张表，events/session 正常），`GET /config/setup-status` → 200、`ready=false`、`required_missing=["chat","embedding"]`，`missing` 仅给渠道/变量名（`缺少环境变量 OPENAI_API_KEY`），无任何密钥值（扫描无 `local-noop`/`sk-`/`Bearer`）。
- `POST /chat` → 503 `model_not_configured`，body 无堆栈；`message` 事件数 24→24（不落用户消息，仅落 session_started）。
- 证据：`json/setup-status-empty.json`、`json/setup-status-empty-final.json`、`logs/chat-503-empty.txt`。

### ② 补配置后热生效（显式运行根下通过；默认运行根下被 P1 阻塞）
- 显式运行根：管理接口补 provider/模型/角色 → 200，`ready=true`，`POST /chat` 202，mock 回复入历史，全程未重启；PC 提示 28s 内自动收起；安卓模拟切回前台 0.5s 收起。
- 证据：`json/setup-status-hot-ready.json`、`json/history-hot.json`、`json/pc-collapse-1440-empty.json`、`json/mobile-resume-360-empty.json`。

### ③ 电脑端 1440/1280/940（通过）
- 缺两项：阻断样式（role=alert）、标题「还没有配置对话模型、向量模型」、发送禁用、输入禁用=false、草稿保留（`kept=true`、消息未插入）、无横向溢出（scrollWidth==innerWidth）、不压输入框（banner.bottom 350.5 / input.top 849）。
- 仅缺向量：非阻断（warn 样式，`role=status`），聊天可发可回。
- 齐全：无提示条、发送正常。
- 旧服务端：404 → 「配置状态不可用，聊天不受影响。」且聊天正常；`ready=null` → 无提示且聊天正常。
- 点提示按钮 → `#/settings/model?panel=purposes&role=chat`，chat 用途卡 `is-focus` + outline solid。
- 503：仅 1 次 POST、1 条用户气泡、重试按钮在、无重复插入。
- 不显示 `config.roles` 线索：提示条文案无 OPENAI_API_KEY / provider / 模型名 / 密钥值。
- 证据：`json/pc-measure-*-empty|embed|ready.json`、`pc-draft-*`、`pc-jump-*`、`pc-once503-*`、`pc-old-*`、`pc-chat-*`、`shots/pc-*.png`。

### ④ 安卓端 360/320（功能通过，文案见 P2-1）
- 缺两项：block 提示、发送禁用、占位「暂时无法发送」、草稿保留、无横向溢出、不遮挡四页签/输入框（banner.bottom < composer.top < tabbar.top）。
- 仅缺向量：warn 提示、聊天可发可回。
- 齐全：无提示。
- 旧服务端 404 / ready=null：弱提示「模型配置状态不可用」，聊天正常。
- 配置好后切回前台（visibilitychange 模拟）提示 0.5s 消失；轮询兜底 26s 内也消失。
- 503：1 次请求、1 条 `.failed` 气泡、无重复（另以唯一文案探针复核：1 请求 / 1 气泡）。
- 证据：`json/mobile-measure-*`、`mobile-draft-*`、`mobile-collapse-*`、`mobile-resume-*`、`mobile-once503*`、`shots/mobile-*.png`。

### ⑤ 初始化与路径（部分通过，默认运行根被 P1 阻塞）
- `init --all` 幂等：二次执行全部「跳过…永不覆盖」；`.env` 0600；已有内容不被改写（sha256 不变、标记行保留）；soul 模板不被覆盖。
- 新装默认运行根在代码目录外（平台运行根），仓库保持干净。
- 旧部署（已有 data/ logs/ .env configs/*.local.yaml）保持原路径、不迁移。
- `configs/models.local.yaml.example` 可读、无真实密钥（仅 `${OPENAI_API_KEY}` 与注释哨兵）。
- 证据：`logs/init-all-first.txt`、`logs/init-all-second.txt`、`logs/overlay-path-probe.txt`、`logs/path-drift-p1.txt`。

### ⑥ 回归（通过）
- 电脑端 12 个路由全部渲染（对话/记忆/日记/图库/账本/灵魂/设置六页签），无新增错误横幅；搜索「QA mock」12 条结果，点结果写 anchor、面板关闭并定位到消息（截图）；侧栏「共 24 条消息」。
- 安卓四页签切换正常、提示条不残留、跨页签草稿保持、消息区可滚动。
- 已知预期噪声：`/companion/config` 503（mock 环境形象面关闭）、GitHub 更新检查 404、空配置时灵魂演化 ERROR。
- 证据：`json/regression.json`、`json/regression-supplement.json`、`shots/pc-regression-*.png`、`shots/mobile-regression-*.png`。

## 未验证项（不能算通过）
- Tauri 壳：托盘、系统钥匙串、自动更新、透明窗口、Windows 构建（本轮仅浏览器 + 假 Tauri 桥）。
- 安卓原生：相机/相册、分享、应用锁、小部件、安装包更新、真机前后台切换（Capacitor App resume 未在真机验证）、Gradle `assembleDebug`（无 JDK/SDK）。
- 真实模型服务（本轮为 QA mock LLM：OpenAI 兼容 chat/embeddings，仅验证流程，不评价回答质量）。

## QA 环境说明
- 仅在 QA 副本 `/tmp/qa/setup/frontend/vite.config.ts` 补了 `/accounting` dev 代理（浏览器验收用，产品代码未改）。
- 电脑端以假 `window.__TAURI__` 桥替代系统钥匙串（令牌只存页面内存）；安卓以 Capacitor Web 回落 + localStorage 设置。
