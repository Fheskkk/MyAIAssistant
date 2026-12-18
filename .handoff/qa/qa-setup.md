# QA 起包说明（A0 → UI2 全量可跑）

这套包让你在**自己的机器上**从零跑起整套：PostgreSQL + 后端 + 电脑端界面 + 安卓界面，
全部指向本地 Mock 模型，不联网、不需要任何真实模型密钥。

- 补丁：`A0-UI6.patch`（从 `e297934` 到当前工作区的累计改动，261 个文件）
  已在干净 `e297934` 副本上 `git apply --check` 通过。
- 起包：`qa.env.example` + `scripts/`（Mock 模型、两个 Vite 配置与代理、启动/自检脚本）。
- 兼容：后端 Python 3.11；Node ≥ 20.19（电脑端）/ ≥ 22（安卓）；PostgreSQL 16 + pgvector。

---

## 0. 落地补丁

```bash
git clone <你的仓库> MyAIAssistant          # 或解压一份 e297934 的干净副本
cd MyAIAssistant
git checkout e297934                         # 起点必须是这个提交
git apply --check /path/to/qa/A0-UI6.patch   # 先干跑，应当无输出（只有空白警告）
git apply /path/to/qa/A0-UI6.patch
```

不提交、不推送。工作区就是最终形态。

## 1. 放好起包

```bash
mkdir -p ~/qa && cp -r /path/to/qa/* ~/qa/
cp ~/qa/qa.env.example ~/qa/qa.env
# 按自己机器改 qa.env（主要是 QA_REPO 指向第 0 步的仓库、QA_PY 指向虚拟环境）
set -a; . ~/qa/qa.env; set +a
```

## 2. Python 环境

```bash
python3.11 -m venv ~/qa/.venv
~/qa/.venv/bin/pip install -r "$QA_REPO/requirements.txt" -r "$QA_REPO/requirements-dev.txt"
```

（`requirements-dev.txt` 只为 pytest；只跑产品不需要。）

> 若公司内网 PyPI 镜像比上游慢，可能缺 `annotated-doc==0.0.7` / `annotated-types==0.8.0`
> 这类新版本号（实测镜像只有 0.0.4 / 0.7.0）。补一句官方源即可：
> `~/qa/.venv/bin/pip install --index-url https://pypi.org/simple -r ...`

## 3. PostgreSQL 16 + pgvector

两种方式任选：

```bash
# A. 用仓库自带的 compose（最省事：pgvector/pgvector:pg16，宿主端口 55432）
cd "$QA_REPO" && docker compose up -d postgres
docker compose ps postgres        # 等到 healthy

# B. 你自己的 PG：确认已装 pgvector，然后把 qa.env 里的 QA_PG_* 指过去
```

建库 + 跑迁移（`migrations/*.sql` 全部，幂等；不动仓库文件）：

```bash
bash ~/qa/scripts/bootstrap-pg.sh
# 期望输出：schema_migrations: N 条 / pgvector: 0.8.x
#           builtin libraries: ['default', 'diary', 'gallery']
```

脚本在建库、跑迁移之后还会**幂等补种三个内置库**（`default` / `diary` / `gallery`）。
图库页与 `/knowledge/libraries/gallery/items` 依赖 `gallery` 这一行，缺了会被误判成
「实体面 503」——复测时先看这行有没有 seed 上。

> 迁移包含 `005_pgvector.sql`、`014_conversation_recall.sql`、`015_knowledge_libraries.sql`；
> 用 A 方式时容器自带 pgvector，扩展会自动建上。

## 4. 起 Mock 模型（8899）

```bash
nohup bash ~/qa/scripts/start-mock.sh >/dev/null 2>&1 &
curl -s http://127.0.0.1:8899/v1/models | head -c 120
# 期望：{"object":"list","data":[{"id":"gpt-4o"...}]}
```

## 5. 起后端（0.0.0.0:8800）

```bash
nohup bash ~/qa/scripts/start-backend.sh >/dev/null 2>&1 &
sleep 8
curl -s -o /dev/null -w "%{http_code}\n" -H "Authorization: Bearer $QA_TOKEN" http://127.0.0.1:8800/version
# 期望：200（401 = 令牌不一致；连接失败 = 看 ~/qa/logs/backend.log）
```

后端运行时目录在 `~/qa/runtime`（`configs/` 放模型/语音覆盖层，`data/`、`logs/` 都在这里），
仓库内 `configs/*.yaml` 一个字节都不改。

## 6. 起电脑端界面（0.0.0.0:5173）

```bash
cd "$QA_REPO/frontend" && npm install
nohup bash ~/qa/scripts/start-pc.sh >/dev/null 2>&1 &
sleep 5
```

（`start-pc.sh` 会把 `$QA_REPO/frontend/node_modules` 软链到 `~/qa/scripts/pc/node_modules`，
Vite 配置就在同目录；软链不入包、不复制。）

浏览器打开 `http://localhost:5173/`。连接档案与令牌由起包预置（前端已实现的测试存储缝），
应当直接进对话页，不用手填地址。

## 7. 起安卓界面（0.0.0.0:5180）

```bash
cd "$QA_REPO/mobile" && npm install
nohup bash ~/qa/scripts/start-mobile.sh >/dev/null 2>&1 &
sleep 5
```

浏览器打开 `http://localhost:5180/`（这是把安卓界面放进浏览器看，不是真机 APK）。

## 8. 自检（一条命令跑完整链路）

```bash
bash ~/qa/scripts/healthcheck.sh
```

它会：查 `/version` → 两个界面是否在 → 新建会话发一条「QA 自测：你好」→ 等助手回复落库 →
读 `/history`（含 `total`）→ 搜 `/history/search?q=你好` → 用命中 `event_id` 取 `anchor` 页
→ 再打 `/knowledge/libraries` 与 `/knowledge/libraries/gallery/items`（两者都不能 503，
且库清单里必须有 gallery）。最后打印两个界面地址和令牌。

期望尾部输出：

```
user  message: QA 自测：你好
assistant : 我收到了你的消息：「QA 自测：你好」
total     : <非 0>
search total: >=1 items: >=1
anchor page: ['evt_...'] has_newer: True/False
OK
```

## 9. 建议用手点的验收路径

电脑端 `http://localhost:5173/`：

1. 发一条消息 → 助手流式回复 → 侧栏「共 N 条消息」加 2。
2. 侧栏「查找消息」→ 输入关键词 → 回车 → 命中带高亮与前后文。
3. 点一条结果 → 跳到该消息并短暂高亮 → 浮钮「回到最新」→ 回到最底部。
4. 在跳转后的旧页直接发消息 → 应当先回最新再发（时间线不留缺口）。

安卓界面 `http://localhost:5180/`：

1. 底部四个页签（对话 / 记账 / 形象 / 我的）。
2. 右上角 🔍 → 全屏查找 → 输入关键词 → 结果 → 点击跳转高亮 → 「回到最新」。
3. 把窗口缩到 360 或 320 宽：查找浮层必须盖住底部页签（点页签区域不应切页）。

## 10. 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 后端 401 | `QA_TOKEN` 与前端注入的不一致：重新 `source qa.env` 后重起前端与后端 |
| 页面一直「未配置 / 待连接」 | 前端没起来或代理目标不对：确认 `QA_BACKEND`、`logs/pc-vite.log` 有 `Local:` |
| 发消息 500 / 无回复 | Mock 没起：`curl http://127.0.0.1:8899/v1/models`；再看 `logs/backend.log` |
| `/history/search` 404 | 打的是旧后端进程：确认后端是从打过补丁的仓库起的，重启一次 |
| 迁移报 pgvector 不存在 | 用方式 B 的 PG 没装扩展：换 compose 方式 A |
| 端口被占 | 只改 `qa.env` 的 `QA_*_PORT`（产品代码不用动）；前端代理会跟着走 |

## 11. 边界（这套包**不做**什么）

- 不是 Tauri 桌面壳：托盘、系统钥匙串、自动更新在浏览器预览里没有。
- 不是真机 APK：相机、系统分享、安全存储（Capacitor 插件）在浏览器里是降级/不可用。
- Mock 模型只会复读式回复，不评估回答质量；它只保证「链路通」。
- 不包含 `node_modules`、`.git`、任何运行时数据；全部在你机器上现装现生成。
