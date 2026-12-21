# 快速开始

MyAIAssistant 由后端和客户端组成：后端保存数据、调用模型并提供 HTTP/WebSocket 接口，Windows 桌面端和安卓端连接同一个后端使用。

## 准备什么

- **后端环境**：Python 3.11（推荐使用独立的 conda 环境 `myaiassistant`）与 PostgreSQL/pgvector；也可以使用仓库提供的 Docker Compose 配置启动后端与数据库（见下文注意事项）。
- **客户端**：Windows 安装包或安卓 APK，均从 [GitHub Releases](https://github.com/Fheskkk/MyAIAssistant/releases) 下载。
- **模型服务**：至少一个 OpenAI 兼容接口的模型服务及密钥（对话模型与 embedding 模型）。

只在需要从源码构建桌面前端时，才另外需要 Node.js ≥ 20.19。

## 下载客户端

- **正式版（Latest）**：同时提供 Windows 桌面安装包与安卓 APK。
- **开发版预发布（`dev` Pre-release）**：主分支每次推送通过 CI 后自动覆盖更新，供提前体验测试，不影响正式版的自动更新通道。
- 更新日志分端记录在 [服务器](changelogs/server.md)、[PC](changelogs/pc.md)、[安卓](changelogs/android.md)。升级前请先阅读对应端的更新日志，了解兼容性与需要手动执行的步骤。

客户端安装后需要连接一个正在运行的后端，下一步先启动后端。

## 从源码启动后端

以下命令都在仓库根执行（如果 `conda` 不在 PATH，先执行 `conda init bash` 并重开终端）：

```bash
conda create -n myaiassistant python=3.11 -y
conda activate myaiassistant
python -m pip install -r requirements.txt
```

先准备 PostgreSQL/pgvector。仓库自带 compose 服务，只启动数据库时执行；如果已有 PostgreSQL/pgvector，也可以直接使用并在 `.env` 设置 `ASSISTANT_POSTGRES_DSN`：

```bash
docker compose up -d postgres
```

默认数据库监听 `127.0.0.1:55432`，后端默认 DSN 已指向它，无需额外配置。

初始化本机密钥与配置：

```bash
python -m src.common.config_lifecycle init --all --dry-run
python -m src.common.config_lifecycle init --all
python -m src.common.config_lifecycle check
```

- `init --all` 一次生成缺席的 `.env`（0600，来自 `.env.example`）、有模板的本机
  覆盖层（含 `models.local.yaml`）、soul 模板与数据根身份标记；全部只补缺、永不
  覆盖，可重复执行。`--dry-run` 只报告计划、不写盘。
- 生成 `.env` 后请**用编辑器**填写密钥，不要用 `export KEY=…` 或 `echo KEY=… >> .env`，避免密钥进入 shell 历史。
- `check` 只报告键名与状态、不回显值；退出码 `0` 表示就绪，`1` 表示有待处理项，`2` 表示配置错误或被拒绝。

### 空配置也能先启动

首次安装**不要求**先填好模型或密钥：`.env` 全空、`models` 没有渠道/角色时，后端
照常启动并完成数据库迁移。此时：

- `GET /config/setup-status` 返回 `ready=false`，`missing` 逐项说明缺「对话模型」
  「向量模型」（重排、图片理解为可选能力，单独标 `optional`）；
- `POST /chat` 返回 503 `model_not_configured`，不落用户消息、不吐堆栈；
- 缺向量模型时对话仍可用，知识库与记忆检索降级为关键词检索并在状态里标注。

在桌面端「设置 → 模型设置」补齐渠道、用途绑定与密钥后，无需重启服务，
提示会自动消失；安卓端没有模型设置入口，缺少模型时会提示到电脑端完成配置。
字段说明见[服务端接口说明](api/server-api.md)。

出厂默认对话模型是 `openai/gpt-4o`；如果你使用其它服务商，在
`configs/models.local.yaml`（或运行根的 `configs/models.local.yaml`）写差异键，
例如：

```yaml
config_version: 1
roles:
  chat: openai/gpt-4o
  embedding: openai/text-embedding-3-small
```

并在 `.env` 中填写 `OPENAI_API_KEY`。最小模板见
`configs/models.local.yaml.example`（只保留需要填值的层，不要求全量复制）。
详细说明见[配置说明](configuration.md#模型与密钥)。

运行方式：

```bash
# 终端模式：在终端里直接对话；HTTP/WS 接口层默认关闭
python -m src.main

# Web/桌面客户端模式：启用 HTTP/WebSocket（默认 127.0.0.1:8800）
ASSISTANT_HEADLESS=1 ASSISTANT_ENABLE_WEB=1 python -m src.main
```

终端模式会从 stdin 读取输入，stdin EOF 会触发整个进程收尾。systemd、容器或后台无标准输入运行（包括只需要 Web/桌面客户端时）必须设置 `ASSISTANT_HEADLESS=1` 或 `ASSISTANT_TERMINAL=0`，否则可能启动后立即退出。

## 使用 Docker Compose 启动后端

仓库提供 `compose.yaml`，默认启动后端与 PostgreSQL/pgvector。后端监听本机 `8800`，PostgreSQL 仅绑定 `127.0.0.1:55432`；运行数据保存在 `assistant-runtime` 卷，数据库数据保存在 `assistant-pg-data` 卷。后端容器以 UID/GID `10001` 运行，容器内使用 `/runtime/data`、`/runtime/configs`、`/runtime/logs`。

首次启动前建议先生成 `.env`（可先用 `python -m src.common.config_lifecycle init --all`
生成后编辑）。容器通过环境变量读取 `.env` 中的值：`compose.yaml` 已把
`OPENAI_API_KEY` / `DASHSCOPE_API_KEY` / `ARKBJ_API_KEY` 从宿主机环境（含 compose
自动读取的仓库根 `.env`）传入容器；`ASSISTANT_RUNTIME_DIR=/runtime` 由镜像与
compose 固定，容器内运行时文件在 `/runtime`（`data/`、`logs/`、`configs/`、`.env`）。

注意两种 `.env` 的位置：

- 仓库根 `.env`：供 compose 做变量替换并传给容器环境，最省事；
- 运行卷内 `.env`（`<运行目录>/.env`，容器内 `/runtime/.env`）：镜像启动时自举读取，
  适合把配置随运行卷持久化。两者同时存在时进程环境变量优先。

模型配置可以暂时为空：容器同样允许空配置启动，客户端通过
`GET /config/setup-status` 显示待配置项。需要完整检索时，把 `models.local.yaml`
放到运行卷的 `configs/`（容器内 `/runtime/configs`；宿主机即
`$ASSISTANT_RUNTIME_HOST_DIR/configs`），绑定 `chat` 与 `embedding` 并填写对应密钥。
详见[配置说明](configuration.md#模型与密钥)。

> [!IMPORTANT]
> 当前 `compose.yaml` 没有默认传入无头模式与 CORS 白名单。用于桌面端或安卓端时，请用本地 compose 覆盖文件补充：
>
> ```yaml
> services:
>   backend:
>     environment:
>       ASSISTANT_HEADLESS: "1"
>       ASSISTANT_WEB_CORS_ORIGINS: "http://tauri.localhost,http://localhost"
> ```
>
> 然后运行 `docker compose -f compose.yaml -f compose.local.yaml up -d --build`。不设置无头模式时，detached 容器可能因 stdin EOF 自动退出；不设置 CORS 时桌面端直连可能被同源策略拦截。

需要把运行目录放到宿主机持久路径时，设置 `ASSISTANT_RUNTIME_HOST_DIR=/srv/myaiassistant/runtime` 并确保 UID/GID `10001` 可写，此时把 `models.local.yaml` 放到宿主机的 `<运行目录>/configs/`；生产环境还应设置 `ASSISTANT_CONTAINER_PROFILE=prod`，并按[部署与备份](deployment.md#生产运行目录)的要求提供显式路径与只读 `.env`。容器首次启动同样允许空配置，不再强制先绑定 embedding。

## 连接客户端

### 桌面客户端

在桌面客户端打开「设置 → 连接」，填写后端地址（例如 `http://127.0.0.1:8800`）和 `.env` 中的 `ASSISTANT_API_TOKEN`。浏览器没有操作系统安全存储，访问令牌只应在 Tauri 桌面客户端中保存；普通浏览器页面不在支持范围内。

> [!WARNING]
> 本程序没有用户账号登录，远程访问依靠共享访问令牌。后端默认只监听 `127.0.0.1`，不要把监听地址设为 `0.0.0.0` 暴露到公网；远程访问与令牌说明请见[安全与隐私](security.md)。

### 安卓客户端（局域网直连）

安卓设备不在 loopback 上，必须配置访问令牌，并把 Capacitor 页面来源加入 CORS 白名单。在 `.env` 中设置：

```bash
ASSISTANT_ENABLE_WEB=1
ASSISTANT_WEB_HOST=0.0.0.0
ASSISTANT_API_TOKEN=<强随机字符串>
ASSISTANT_WEB_CORS_ORIGINS=http://tauri.localhost,http://localhost
```

手机与电脑处于同一局域网时，在安卓端设置页填写 `http://<电脑 IP>:8800` 和上面的 `ASSISTANT_API_TOKEN`。局域网明文 HTTP 仅建议在可信网络使用；公网访问请走带 TLS 的反向代理或 VPN。

安卓端首次打开填写连接信息后即可对话；「应用更新」区块匿名读取公开仓库的安卓更新清单并拉起系统安装器，不需要填写任何 GitHub 令牌（检查与下载均不发送 GitHub 鉴权头），私有 fork 的 Release 不再支持。

## 开箱即用与模板

`configs/` 下各家族默认形态（`models.yaml`、`backup.yaml`、`speech.yaml` 等）已经入库，无需复制 tracked 默认，**不要**用 `*.example` 覆盖它们；`*.local.yaml.example` 只是本机覆盖层的最小模板（`init` 会自动补建，仅在你需要写本机差异时使用）。soul 三文件首次启动时自动从 `configs/soul.example` 播种到 `<数据根>/soul/`（只补缺，永不覆盖）。

配置模板只保留有明确用途的四项：

| 模板 | 用途 | 使用方 |
|---|---|---|
| `configs/speech.local.yaml.example` | 语音本机覆盖层初始化 + 首启播种 | `config_lifecycle init`、`src/main.py` 首启 |
| `configs/image.local.yaml.example` | 生图本机覆盖层初始化 | `config_lifecycle init` |
| `configs/models.local.yaml.example` | 模型本机覆盖层最小模板（渠道 + chat/embedding 用途） | `config_lifecycle init --all` / `init` |
| `configs/soul.example/` | soul 三文件首启播种 | `src/main.py`、`config_lifecycle init --soul` |
| `.env.example` | 密钥占位模板 | `config_lifecycle init --all` / `--env` |

## 更新后端

本机克隆的简单更新（逐条执行，任一步失败即停）：

```bash
git pull --ff-only
conda activate myaiassistant
python -m pip install -r requirements.txt
(cd frontend && npm ci && npm run build)
python -m src.common.config_lifecycle check
```

生产部署、备份恢复与客户端发布通道见[部署与备份](deployment.md)。