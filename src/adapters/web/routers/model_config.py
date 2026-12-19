"""adapters/web/routers/model_config.py ——web 感官的模型渠道与语音渠道管理路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

provider/speech 管理桥均以鸭子面注入（adapters 不 import llm/speech）；桥缺席 = 端点族 503 声明式缺席。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册模型渠道/用途配置与语音渠道管理。"""
    # ------------------------------------------------- /config/providers|roles 模型渠道管理

    @app.get("/config/providers")
    async def providers_list() -> JSONResponse:
        """GET /config/providers（端点族）：合并视图台账（local >
        tracked，影删吞同名）——行形态 {name, base_url, api_key_set, env_var,
        source}，零密钥值（api_key_set 是布尔不是值）。顶层另附只读
        `registry_vendors`（服务商注册表厂商行 {id, display, protocol,
        base_url_shape, dialect, notes_measured}，加法字段）。桥缺席 = 503
        声明式缺席（与 /mcp 同型）。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        return JSONResponse({
            "providers": pa.view_providers(),
            #  加法字段：服务商注册表只读厂商清单（零既有键语义改动）
            "registry_vendors": pa.view_registry_vendors(),
        })

    @app.post("/config/providers")
    async def providers_add(payload: dict | None = None) -> JSONResponse:
        """POST /config/providers（端点族）：添加 OpenAI 协议渠道
        {name, base_url, api_key}——校验/落盘（secrets.local.yaml + overlay
        runtime 引用）与尾随热载回调全在桥内（状态码/报文直译：201 成功、
        400/409 拒绝、500 重载失败）。响应体零密钥值。载荷可选形参：桥缺席
        的 503 声明式缺席先于报体校验可达（FastAPI 缺报体 422 会遮蔽 503）。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = pa.add_provider(dict(payload or {}))
        return JSONResponse(body, status_code=status)

    @app.put("/config/providers/{name}")
    async def providers_update(name: str, payload: dict | None = None) -> JSONResponse:
        """PUT /config/providers/{name}（端点族）：改配
        {base_url?, api_key?}（缺席 = 保留旧值）——tracked 声明以 local 同名
        覆盖条目表达（tracked 逐字不动）。状态码/报文桥直译。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = pa.update_provider(name, dict(payload or {}))
        return JSONResponse(body, status_code=status)

    @app.delete("/config/providers/{name}")
    async def providers_delete(name: str) -> JSONResponse:
        """DELETE /config/providers/{name}（端点族）：删除——被守卫
        角色绑定引用 409 + 引用角色清单；通过则 overlay 摘除（tracked 声明
        影删条目）+ 该渠道运行时密钥摘除（桥内；环境变量里的 Key 不触碰）。状态码/报文桥直译。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = pa.delete_provider(name)
        return JSONResponse(body, status_code=status)

    @app.get("/config/providers/{name}/models")
    async def providers_models(name: str) -> JSONResponse:
        """GET /config/providers/{name}/models（端点族）：模型清单
        活拉取——GET {base_url}/models 经桥 http_get 注入缝（装配根真实
        transport；测试 fake 零网络）。200 {models:[...]}（空清单 = 正常面）；
        上游失败/超时 502；未知 provider 404。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = await pa.list_models(name)
        return JSONResponse(body, status_code=status)

    @app.get("/config/providers/{name}/balance")
    async def providers_balance(name: str) -> JSONResponse:
        """GET /config/providers/{name}/balance（端点族）：通用余额探测
        （尽力而为）——按常见端点序尝试，命中即 200 {available: true,
        balance, currency, ...}；全部未命中 = 200 {available: false}（能力
        缺席不是错误）。未知 provider 404；桥缺席 503。报文零密钥。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = await pa.fetch_balance(name)
        return JSONResponse(body, status_code=status)

    # ------------------------------------- /config/models 模型库（标签/价格）

    @app.get("/config/models")
    async def models_list() -> JSONResponse:
        """GET /config/models（端点族）：模型库视图 [{ref, provider, model,
        category, input_modalities, output_modalities, price}]——用户主动
        入库的模型与标签/价格（模型名即调用参数名）。桥缺席 503。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        return JSONResponse({"models": pa.view_models()})

    @app.put("/config/models")
    async def models_upsert(payload: dict | None = None) -> JSONResponse:
        """PUT /config/models（端点族）：模型库新增/更新
        {provider, model, category, input_modalities, output_modalities,
        price:{input, output, cache_write, cache_hit_5m, cache_hit_1h}}——
        落覆盖层 model_library 段（不触发模型重载）。201 新增 / 200 更新；
        400 校验拒绝；桥缺席 503。载荷可选形参：503 先于报体校验可达。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = pa.upsert_model(dict(payload or {}))
        return JSONResponse(body, status_code=status)

    @app.delete("/config/models")
    async def models_delete(ref: str = "") -> JSONResponse:
        """DELETE /config/models?ref=provider/model（端点族）：仅摘模型库
        元数据（不触碰角色绑定）。404 不存在；桥缺席 503。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        status, body = pa.delete_model(ref)
        return JSONResponse(body, status_code=status)

    @app.get("/config/roles")
    async def roles_view() -> JSONResponse:
        """GET /config/roles（端点族）：全角色绑定合并视图
        {role: "provider/model"}（local > tracked）。顶层另附只读 `availability`
        （加法字段：当前重排用途的可用性 {state, model, protocol, reason, error,
        retry_at}——state ∈ enabled / cooldown / failed_last / unconfigured / off；
        装配根未注入该数据源时不出此键）。桥缺席 = 503。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        body: dict = {"roles": pa.view_roles()}
        availability = getattr(web, "role_availability_source", None)
        if callable(availability):
            try:
                body["availability"] = availability()
            except Exception:  # noqa: BLE001 — 状态读失败不拖垮绑定视图
                body["availability"] = None
        return JSONResponse(body)

    @app.put("/config/roles/{role}")
    async def role_set(role: str, payload: dict | None = None) -> JSONResponse:
        """PUT /config/roles/{role}（端点族）：角色持久化改绑
            {model: "provider/model"}——落覆盖层 roles 段（重启后仍在，收口
）+ 尾随热载回调（桥内）。裸模型名/未知
            provider/未知 role/不在模型库的模型 400（写面比装载面更严）。
            内存覆盖（PUT /config）
            与本持久化写面分野：前者重启即失效、零落盘。载荷可选形参同 POST
            （503 声明式缺席先于报体校验可达）。"""
        pa = web._provider_admin
        if pa is None:
            return JSONResponse(
                {"error": "provider_admin_disabled"}, status_code=503
            )
        model = str((payload or {}).get("model") or "").strip()
        if not model:
            return JSONResponse(
                {"error": "请求体缺 model（应为 \"provider/model\"）"},
                status_code=400,
            )
        status, body = pa.set_role(role, model)
        return JSONResponse(body, status_code=status)

    # ------------------------------------- /config/speech 语音渠道管理

    @app.get("/config/speech/providers")
    async def speech_providers_list() -> JSONResponse:
        """GET /config/speech/providers（端点族）：语音 provider
        合并视图台账（local > tracked，影删吞同名）——行形态 {name,
        vendor_ok, base_url, api_key_set, env_var, source}，零密钥值
        （api_key_set 是布尔不是值；vendor_ok=false = 注册表外只读异常态
        如实呈现）。顶层另附只读 `available_vendors` 厂商注册表键清单
        （授权的加法字段——前端厂商下拉数据源，零既有
        键语义改动）。桥缺席 = 503 声明式缺席（与 /config/providers 503
        同型）。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        return JSONResponse(
            {
                "providers": sa.view_providers(),
                "available_vendors": sa.view_registry_vendors(),
            }
        )

    @app.post("/config/speech/providers")
    async def speech_providers_add(payload: dict | None = None) -> JSONResponse:
        """POST /config/speech/providers（端点族）：添加语音渠道
        {name, base_url, api_key}——name 限厂商注册表内键（400 带可用厂商
        清单）；校验/落盘（secrets.local.yaml + overlay runtime 引用）
        与尾随热载回调全在桥内（状态码/报文直译）。响应体零密钥值。载荷
        可选形参：桥缺席的 503 声明式缺席先于报体校验可达。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        status, body = sa.add_provider(dict(payload or {}))
        return JSONResponse(body, status_code=status)

    @app.put("/config/speech/providers/{name}")
    async def speech_providers_update(
        name: str, payload: dict | None = None
    ) -> JSONResponse:
        """PUT /config/speech/providers/{name}（端点族）：改配
        {base_url?, api_key?}（缺席 = 保留旧值）——tracked 声明以 local
        同名覆盖条目表达（tracked speech.yaml 逐字不动）。状态码/报文桥
        直译。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        status, body = sa.update_provider(name, dict(payload or {}))
        return JSONResponse(body, status_code=status)

    @app.delete("/config/speech/providers/{name}")
    async def speech_providers_delete(name: str) -> JSONResponse:
        """DELETE /config/speech/providers/{name}（端点族）：删除
        ——被 roles.tts/asr 引用 409 + 引用角色清单；通过则 overlay 摘除
        （tracked 声明影删条目）+ 该语音渠道运行时密钥摘除（桥内；环境变量里的 Key 不触碰）。
        状态码/报文桥直译。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        status, body = sa.delete_provider(name)
        return JSONResponse(body, status_code=status)

    @app.get("/config/speech/roles")
    async def speech_roles_view() -> JSONResponse:
        """GET /config/speech/roles（端点族）：tts/asr 绑定合并
        视图（local > tracked；缺席合法）。桥缺席 = 503。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        return JSONResponse({"roles": sa.view_roles()})

    @app.put("/config/speech/roles/{role}")
    async def speech_role_set(role: str, payload: dict | None = None) -> JSONResponse:
        """PUT /config/speech/roles/{role}（端点族）：角色持久化
        改绑 {model: "provider/model"}——role ∈ {tts, asr}（固定双角色）；
        落覆盖层 roles 段（重启后仍在）+ 尾随热载回调（桥内，tts/asr 客户
        端重建换入活适配器）。未知 role/裸模型名/缺席 provider/单栖厂商
        拒设 400 指名（写面比装载面更严）。载荷可选形参同 POST。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        model = str((payload or {}).get("model") or "").strip()
        if not model:
            return JSONResponse(
                {"error": "请求体缺 model（应为 \"provider/model\"）"},
                status_code=400,
            )
        status, body = sa.set_role(role, model)
        return JSONResponse(body, status_code=status)

    @app.get("/config/speech/params")
    async def speech_params_view() -> JSONResponse:
        """GET /config/speech/params（端点族）：params.tts 合并
        视图（出厂默认 ⊕ tracked ⊕ overlay）——白名单默认键恒在场（缺席
        回出厂默认）。桥缺席 = 503。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        return JSONResponse({"params": {"tts": sa.view_params()}})

    @app.put("/config/speech/params")
    async def speech_params_set(payload: dict | None = None) -> JSONResponse:
        """PUT /config/speech/params（端点族）：改参（扁平键值，
）——键白名单 = 已注册默认键（未知键 400 指名零落盘）；
            落覆盖层 params.tts 段 + 尾随热载回调（桥内）。载荷可选形参同
            POST。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        status, body = sa.set_params(dict(payload or {}))
        return JSONResponse(body, status_code=status)

    @app.post("/config/speech/tts/test")
    async def speech_tts_test(payload: dict | None = None) -> Response:
        """POST /config/speech/tts/test（端点族）：TTS 试听
            {text}——绑定就绪 → 200 裸音频字节流（audio/* media_type，零信封，
）；绑定缺席 409 / 合成失败与密钥缺席 502 / 空 text 400
            （报文均带说明，502 点名缺席变量——值永不进报文）。状态码/报文桥
            直译，本包零语音语义。"""
        sa = web._speech_admin
        if sa is None:
            return JSONResponse(
                {"error": "speech_admin_disabled"}, status_code=503
            )
        text = str((payload or {}).get("text") or "")
        status, body = await sa.test_tts(text)
        if 200 <= int(status) < 300 and isinstance(body, (bytes, bytearray)):
            return Response(content=bytes(body), media_type="audio/mpeg")
        return JSONResponse(body, status_code=status)
