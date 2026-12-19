# 桌面客户端

Tauri 桌面客户端是唯一正式 PC 前端，安装包从 [GitHub Releases](https://github.com/Fheskkk/MyAIAssistant/releases) 获取。后端只提供 HTTP/WS 接口（默认 `127.0.0.1:8800`），默认不托管网页、不暴露接口文档页；普通浏览器 URL、同源反代页面和构建期 API base 不在支持范围内（`ASSISTANT_WEB_STATIC_DIR` 只是给确实需要同源分发前端目录的部署留的可选开关）。浏览器没有操作系统安全存储，访问令牌只应在 Tauri 客户端中保存。

## 主要能力

- **对话**：流式对话、图片理解与生图、语音输入与朗读、实时语音通话、运行中停止与任务面板。
- **记忆**：查看对话原文库与知识库状态、逐库管理「AI 访问」授权、管理知识资料与向量空间。
- **日记**：月历浏览、Markdown 即时渲染编辑与批量导入。
- **账本**：按月查看明细与统计、按收支类型与备注搜索筛选、两级分类管理、记一笔/编辑/删除，以及 CSV 导入与 CSV 导出。
- **灵魂**：只读查看 AI 的身份、价值观与关系文本，以及修改依据和历史。
- **形象**：桌面 Live2D 形象（默认关闭，需配置）、透明置顶形象窗口、表情与动作面板、ZIP 导入导出。
- **观测**：统一入口在「设置 → 监测」，查看任务运行、语音与系统状态（侧栏不再单独提供观测看板页）。
- **设置**：常规、外观、模型设置、MCP、监测、连接。

## 连接与后端档案

- 在「设置 → 连接」填写后端地址（例如 `http://127.0.0.1:8800`）和访问令牌（`.env` 中的 `ASSISTANT_API_TOKEN`）。
- 可保存多个后端档案：`id`、`base_url`、`server_id`、`credential_ref`；连接页只使用保存的档案。
- 访问令牌按档案写入操作系统安全存储（macOS Keychain / Windows Credential Manager / Linux keyutils）；localStorage 只保存不含令牌的档案元数据。安全存储不可用时显式报错，不回退明文。
- 切换档案会中止在途 HTTP、关闭旧 WebSocket、停止语音与上传，并按连接代次丢弃旧后端迟到的 HTTP/WS/音频/后台任务/形象回调；主窗口与 overlay 窗口通过本机 storage 事件同步取消。
- 草稿按 `profile_id:server_id` 隔离；会话、历史、知识与形象由各自后端持有，不跨档案自动同步。
- 后端提供持久随机身份：`GET /identity` 返回数据根 `server_identity.json` 中的 `server_id`（首次启动生成 uuid4，重启复用；响应不含凭证或路径）。

## 设置页面

| 页面 | 内容 |
|---|---|
| 常规 | 基础应用设置、语音自动播放等本机偏好、可选的 GitHub 更新访问令牌与「关于与更新」 |
| 外观 | 聊天头像上传（AI 与用户，PNG ≤ 8 MB）、名称设置、APP 图标与主题外观 |
| 模型设置 | 模型渠道、模型库、用途绑定、向量空间管理、rerank 开关、语音服务配置 |
| MCP | 添加、启停、删除 MCP 服务（写入 `mcp.local.yaml`，热重扫） |
| 监测 | 存储健康（PostgreSQL、pgvector、投影、本地资产目录、当前权威后端）、任务与语音指标 |
| 连接 | 后端地址、访问令牌与多后端档案管理 |

模型与密钥的配置格式见[配置说明](configuration.md#模型与密钥)；监测接口 `GET /monitor/storage` 返回存储状态。

## 形象窗口与外观

- 桌面端包含主窗口、透明置顶形象窗口（overlay）与形象控制面板；形象以 `<数据根>/avatars/<id>/avatar.json` 为注册权威，在设置页扫描、预览并切换。
- 更换 AI 头像后，PC 端会自动更新主窗口、任务栏和托盘图标（无需重启）；也可在「外观 → APP 图标」手动重新应用并重启。安装包与既有快捷方式仍使用打包时的默认图标。
- Live2D Cubism Core（形象运行库）因许可约束不入库，使用 `python scripts/fetch_live2d_assets.py` 下载；形象模型在设置页导入 ZIP。详见[配置说明](configuration.md#live2d-形象)。

## 自动更新

- 客户端内置自动更新：启动时静默检查，托盘菜单提供「检查更新」，发现新版并经确认后下载、校验签名、覆盖安装并重启。
- 公开仓库可直接检查并下载更新，无需填写 GitHub 令牌；如需提高 GitHub API 限额，可在「设置 → 常规 → 关于与更新」填写只读令牌（Contents: Read），令牌保存在应用配置目录的 `updater-token` 文件，与连接令牌的系统安全存储分开。
- 正式版安装包与更新清单通过 GitHub Releases 发布：PC 更新清单为仓库 `updates/latest.json`，包含版本、发布说明与 `windows-x86_64` 平台的签名和下载地址。
- 开发版预发布固定使用 `dev` 标签，每次主分支 CI 通过后自动覆盖构建；它不会成为最新正式版，也不改变正式版更新通道。
- 安装包、签名文件与运行产物不提交到 Git，正式安装包只通过 GitHub Releases 分发。

## 从源码构建（可选）

源码位于 `frontend/`，需要 Node.js ≥ 20.19 与 Rust 工具链。常用命令：

```bash
cd frontend
npm ci
npm run typecheck
npm test -- --run
npm run build
```

使用 Tauri 构建 Windows 安装包需要 Tauri CLI 与对应 Rust 目标。