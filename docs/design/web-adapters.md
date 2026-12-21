# web 适配器结构与装配（A4）

## 目标与边界

web 适配器是「感官 + 流分发面」：把 HTTP/WS 输入变成事件事实，把认知环路由的
`StreamChunk` 按渠道推回。它不做认知、不直读 `data/`、不装配其他单元。

A4 之后的分工：

- `src/adapters/web/__init__.py`：`WebAdapter` 本体——依赖持有、鉴权与静态托管、
  `render` / `flush` 流分发、语音出站/入站运行时（TTS 句级队列、ASR 上行）。
- `src/adapters/web/routers/*.py`：按域拆分的「路径 × handler」注册面，只做协议转换。
- `src/adapters/web/monitor.py`、`_quality_admin.py`、`_sensitive_admin.py`、
  `_brand_admin.py`、`_soul_admin.py`、`_knowledge_access_admin.py`、`_capture.py`、
  `_speech_queue.py`、`_asr_uplink.py`：沿用既有拆分，功能不变。
- `src/main.py`：唯一装配根，构造 `WebAdapter` 并显式注入全部依赖。

## 模块图

```
src/main.py（唯一装配根）
  └─ _wire_multichannel_sensory()
       └─ WebAdapter(storage, queue, kernel_ref, kb=, mcp=, asset_store=,
                     knowledge_store=, diary_service=, accounting_service=,
                     provider_admin=, speech_admin=, tts_client=, asr_client=,
                     vision_client=, chat_vision_probe=, setup_status_source=, …)
            ├─ attribute setters：api_token / cors_origins /
            │                     companion_config / soul_operations /
            │                     conversation_index_source / guard /
            │                     sensitive_governance / proactive_status_source
            ├─ _register_routes()
            │    ├─ routers/middleware.py   请求编号 + 认证 + 客户端标识（先装）、品牌公开文件 404 重写（最后装）
            │    ├─ request_id.py           X-Request-ID 生成/校验/上下文绑定
            │    ├─ routers/chat.py         /chat /chat/stop /tasks* /session /stream*
            │    ├─ routers/history.py      /history* /sessions*
            │    ├─ routers/config.py       /config /config/brand* /config/setup-status
            │    ├─ routers/knowledge.py    /files* /knowledge/*
            │    ├─ routers/diary.py        /diary*
            │    ├─ routers/accounting.py   /accounting/*
            │    ├─ routers/media.py        /assets/{id} /audio /images
            │    ├─ routers/mcp.py          /mcp/*
            │    ├─ routers/model_config.py /config/providers|models|roles|speech/*
            │    ├─ routers/system.py       /memory/* /soul* /identity /version /config/capabilities|rerank
            │    ├─ routers/monitor.py      /monitor/*
            │    └─ routers/companion.py    /companion/*
            └─ render / flush（WS 帧分发、TTS 句级流式、投递检查点）
```

路由 × handler × 依赖的逐条清单见 [`api-inventory.md`](api-inventory.md)。

## 装配与依赖注入

- 依赖方向：`main → adapters/web`。web 只消费鸭子面（`kb`、`mcp`、
  `provider_admin`、`speech_admin`、`soul_operations`、`avatar_store` 等），
  不 import `llm` / `speech` / `tools` / `proactive` 单元。
- A4 清零的自装路径（此前会让「有时可用、有时 503」取决于进程内是否恰好有活动桥）：
  - `WebAdapter.__getattr__` 懒构造 `soul_operations`（经 kernel/assembly）→ 改为
    `main` 注入 `refinement_runtime.soul_operations`；缺席 = `/soul*` 503。
  - `_build_default_kb()`（经 kernel/assembly + PG 集合面自建知识面）→ 改为
    `main` 注入 `kb`；缺席 = `/files` 503。
  - `_resolve_mcp()`（回落 kernel/assembly 进程活动桥）→ 改为 `main` 注入 `mcp`；
    缺席 = `/mcp/*` 503。
- 仍保留的构造期本地缺省（单实例、按数据根构建、失败即声明式降级，不是跨单元
  运行时自装）：`asset_store`、`knowledge_store`、`diary_service`、
  `accounting_service`、`brand_store`、`avatar_store`、`default_avatar_service`、
  `companion` 配置、`api_token`、`cors_origins`。`main` 在启动路径上
  显式注入/覆盖，库级直接构造（测试、脚本）时按数据根降级。

## 中间件与路由顺序

1. `routers/middleware.register_middleware`：`_auth_guard`、`_client_identity`、
   `_request_id_guard`（Starlette 后装者在外：请求编号最外、认证在内层）。
2. 各域路由按上表顺序注册。
3. `routers/middleware.register_brand_assets`：品牌公开文件（`brand.json` /
   `<名字>-头像.png`）404 重写（最后装 = 最外层；文件缺席原样 404 JSON，无 SPA 壳）。
4. `WebAdapter.__init__` 末尾安装 CORS（最外层，预检不经认证）。

鉴权、CORS 白名单（`ASSISTANT_WEB_CORS_ORIGINS`）、请求编号（`request_id.py`：
沿用/校验客户端 `X-Request-ID`、回写响应头、绑定日志上下文）与错误码映射都只
在这一处实现，router 不重复实现。错误体与响应头的编号由
`errors.error_response` 从同一来源写入，品牌文件重写替换响应时重新补头。

## 验证

- `tests/unit/test_web_route_snapshot.py`：冻结「方法 + 路径 + handler 名 + 顺序」，
  拆分前后零差异（A4 验收点 1）。
- `tests/unit/test_web_request_id.py`：编号沿用/替换、500 头体一致、401 头、
  日志绑定、并发不串号。
- `python -m compileall -q src scripts` + `pytest tests -q` 全绿。
