<p align="center">
  <img src="frontend/src-tauri/icons/icon.png" width="120" alt="MyAIAssistant 图标">
</p>

<h1 align="center">MyAIAssistant</h1>

<p align="center">一个会记住你、慢慢了解你，也会主动找你的个人 AI 助手。</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Platform-Windows%20%7C%20Android-4C6EF5" alt="Platform: Windows / Android">
  <img src="https://img.shields.io/badge/Backend-Python%203.11-3776AB" alt="Backend: Python 3.11">
</p>

## 这是什么

MyAIAssistant 是一款由你自己部署的个人 AI 助手，由 **后端服务**、**Windows 桌面端**和**安卓端**组成。它不是聊完就忘的聊天窗口：会把对话、日记和资料记成长期记忆，在夜间反思里慢慢形成自己的“灵魂”，也会在合适的时候主动找你。

后端、数据库与文件都由你自己掌控；模型密钥只保存在本机，聊天与记忆保存在你自己部署的数据库和本地文件里（只有调用模型时，相关请求内容才会发送给你配置的模型服务商）。

```text
Windows 桌面端 ─┐
               ├── 你的后端 ── 数据库与本地文件
安卓端 ────────┘
```

> [!NOTE]
> 桌面端是完整主力，包含 Live2D 形象、知识库、图库、日记、AI 的笔记、只读「安排」、灵魂与全部设置；安卓端提供对话、语音通话、记账、图库、记忆与知识、只读知识库列表、只读 AI 笔记、只读「安排」、形象展示和基础设置。普通浏览器页面不在官方支持范围内。

## 功能特性

- **记得住**：长期记忆、对话原文回查与知识库检索。AI 需要确认过去说过什么时可以翻回原话；知识库和日记按库授权，只有你允许的库才能被 AI 读取。
- **会成长的灵魂**：AI 有自己的名字、价值观和对你们关系的理解，会在夜间自省中慢慢变化；每次修改的依据与历史都能在只读的「灵魂」页查看。
- **像伙伴一样交流**：支持主动发消息（默认关闭，可设置安静时段与每日上限）、逐句语音朗读、实时语音输入与打断、图片理解与生图，以及桌面 Live2D 形象和表情动作。
- **能办事**：文件、待办、意图与外部工具可以交给后台任务执行，运行中可停止，重启后可恢复；同时支持定时任务与外部工具（MCP）；AI 排好的待办与日程可在桌面端与安卓端的只读「安排」页查看。
- **AI 的笔记**：AI 可以在自己的文档区里建目录、写 Markdown、改名移动与删除（删除进入 30 天回收站，可恢复）；桌面端与安卓端都能只读查看。
- **日记与账本**：按日 Markdown 日记、月历与即时编辑、批量导入；内置账本由桌面端与安卓端共用，桌面端支持按月查看明细与统计、分类管理和 CSV 导入导出，安卓端另有按年/月/日筛选、四则运算金额键盘、CSV/Excel 导入导出与模板分享、应用锁和桌面小部件。AI 也可按明确指令查账、记账。
- **多端可用**：Windows 桌面端（托盘、透明形象窗口、自动更新）、安卓端（对话、语音通话、账本、图库、记忆、笔记、安排与基础设置）；所有客户端连接你自己的后端。
- **数据自己掌握**：聊天、记忆、日记、AI 的笔记、头像和账本都存放在你的后端；密钥与运行数据不会进入 Git。内置联合备份与干净环境恢复工具，换机器或迁移时不必从头开始。
- **可选能力按需开启**：语音、形象、生图、MCP 等缺少配置时自动降级缺席，不影响基础文字对话。

## 快速开始

使用方式很简单：**先启动一个后端，再安装客户端并连接它**。

### 1. 启动后端

需要 Python 3.11 与数据库（PostgreSQL/pgvector）。从源码运行：

```bash
conda create -n myaiassistant python=3.11 -y
conda activate myaiassistant
python -m pip install -r requirements.txt
docker compose up -d postgres
python -m src.common.config_lifecycle init --env --dry-run
python -m src.common.config_lifecycle init --env
# 用编辑器填写 .env，并在 configs/models.local.yaml 绑定模型与 embedding
python -m src.common.config_lifecycle check
ASSISTANT_HEADLESS=1 ASSISTANT_ENABLE_WEB=1 python -m src.main
```

首次启动前，请用编辑器打开 `.env` 填写模型密钥与 `ASSISTANT_API_TOKEN`，并在 `configs/models.local.yaml` 中绑定对话与 embedding 模型（用于记忆检索，默认配置已提供对话绑定，embedding 需要显式绑定，否则后端会拒绝启动）；完成这两项后再启动。写法见[配置说明](docs/configuration.md#模型与密钥)。供桌面端连接时使用 `ASSISTANT_HEADLESS=1 ASSISTANT_ENABLE_WEB=1`（后台运行模式，不读取终端输入）；后端启动后默认监听 `http://127.0.0.1:8800`。只想在终端里直接对话时改运行 `python -m src.main`。

仓库也提供 `compose.yaml` 用于容器化启动后端与数据库；使用容器时需要注意后台运行与桌面端跨域设置，具体见[快速开始文档](docs/getting-started.md#使用-docker-compose-启动后端)。

### 2. 下载客户端并连接

- **Windows 桌面端 / 安卓 APK**：从 [GitHub Releases](https://github.com/Fheskkk/MyAIAssistant/releases) 下载正式版安装包。
- **开发版预发布**：主分支通过 CI 后会自动构建并覆盖更新 `dev` 预发布标签，供提前体验，不影响正式版。
- **桌面端**：打开「设置 → 连接」，地址填 `http://127.0.0.1:8800`，访问令牌填 `.env` 中的 `ASSISTANT_API_TOKEN`。
- **安卓端**：手机与电脑处于同一局域网时，按[安卓客户端](docs/android.md#连接后端局域网)配置监听地址、访问令牌与跨域白名单，再填写 `http://<电脑 IP>:8800` 和令牌。

> [!WARNING]
> 后端没有用户账号登录，默认只监听本机；远程接入需要设置访问令牌，并放在带加密与访问控制的反向代理、VPN 或 SSH 隧道之后。不要把端口直接暴露到公网。

完整的首次配置、运行模式、模板与更新步骤见[快速开始文档](docs/getting-started.md)。

## 文档

完整文档入口见 [docs/](docs/README.md)。

| 文档 | 内容 |
|---|---|
| [快速开始](docs/getting-started.md) | 下载客户端、启动后端、首次配置与连接 |
| [功能说明](docs/features.md) | 回忆与知识库、AI 的笔记、图库、灵魂、日记、任务、待办日程、语音、形象、主动性、账本 |
| [配置说明](docs/configuration.md) | 配置分层、密钥、模型、检索、MCP、Live2D 与头像名称 |
| [桌面客户端](docs/desktop.md) | 连接档案、令牌安全存储、设置页面与自动更新 |
| [安卓客户端](docs/android.md) | 对话、语音通话、账本、形象、图库、记忆与知识、笔记、安排与更新 |
| [部署与备份](docs/deployment.md) | 生产运行目录、部署与升级、联合备份恢复、发布通道与监测 |
| [安全与隐私](docs/security.md) | 访问边界、鉴权、密钥与数据保护、问题反馈 |
| 更新日志 | [服务器](docs/changelogs/server.md) · [PC](docs/changelogs/pc.md) · [安卓](docs/changelogs/android.md) |

## 安全与隐私

- 聊天、记忆、日记、头像和账本保存在你自己的后端中；调用模型时，相关请求内容会发送给你配置的模型服务商。
- 后端没有用户账号登录，默认只监听 `127.0.0.1`，远程访问依靠共享访问令牌；请不要直接暴露到公网，远程访问请使用带加密的反向代理、VPN 或 SSH 隧道。
- 密钥、`data/`、`logs/` 与本机覆盖层都被 Git 忽略，不会随仓库提交外泄；桌面端连接令牌存放在操作系统安全存储中，安卓端令牌保存在应用私有设置中。
- 报告问题时请只附结构化结论与合成复现，不要粘贴真实会话、日志、路径或配置值。详细说明见[安全与隐私](docs/security.md)。

## 致谢

- [Project N.E.K.O](https://github.com/Project-N-E-K-O/N.E.K.O)：本项目的部分设计思路有所参考。
- 也感谢 Tauri、Vue、Capacitor、FastAPI、PostgreSQL/pgvector 等开源项目。

## 许可证

[MIT](LICENSE)
