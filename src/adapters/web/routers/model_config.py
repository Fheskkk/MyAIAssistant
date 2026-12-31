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

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse, Response

from src.adapters.web.errors import bridge_response, error_response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册模型渠道/用途配置与语音渠道管理。"""
    # ------------------------------------------------- /config/providers|roles 模型渠道管理

    @app.get("/config/providers")
    async def providers_list() -> JSONResponse:
        """GET /config/providers（端点族）：合并视图台账（local > tracked，影删吞同名）——每行含 enabled 启停（缺省 true）与健康，零密钥值。
        行形态 {name, id, display_name, base_url, api_key_set, env_var, api_key_ref,
        source, enabled, health}（api_key_set 是布尔不是值；enabled=false 仅表示
        已停用，渠道仍在台账，运行期拒绝调用并在状态接口与设置页给出停用原因）。
        `name`/`id` 是同一个内部标识（创建后不可改，继续决定密钥键、模型 ref、
        健康键与向量空间身份）；`display_name` 可中文可改、缺席回落 id。
        顶层另附只读 `registry_vendors`（服务商注册表厂商行 {id, display,
        protocol, base_url_shape, dialect, notes_measured}，加法字段）。桥缺席 =
        503 声明式缺席（与 /mcp 同型）。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        return JSONResponse({
            "providers": pa.view_providers(),
            #  加法字段：服务商注册表只读厂商清单（零既有键语义改动）
            "registry_vendors": pa.view_registry_vendors(),
        })

    @app.post("/config/providers")
    async def providers_add(payload: dict | None = None) -> JSONResponse:
        """POST /config/providers（端点族）：添加 OpenAI 协议渠道
        {name, base_url, api_key, display_name?, enabled?, billing?}——校验/落盘
        （secrets.local.yaml + overlay runtime 引用）与尾随热载回调全在桥内（状态码/
        报文直译：201 成功、400/409 拒绝、500 重载失败）。`display_name` 只影响展示
        （缺省 = name）；`enabled` 只接受布尔，缺省 true；`billing` 为 api（按量，
        缺省）/ plan（套餐，花费统计不计金额）。响应体零密钥值。载荷可选形参：
        桥缺席的 503 声明式缺席先于报体校验可达（FastAPI 缺报体 422 会遮蔽 503）。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = pa.add_provider(dict(payload or {}))
        return bridge_response(status, body)

    @app.put("/config/providers/{name}")
    async def providers_update(name: str, payload: dict | None = None) -> JSONResponse:
        """PUT /config/providers/{name}（端点族）：改配
        {base_url?, api_key?, display_name?, enabled?, billing?}（缺席 = 保留旧值）——
        tracked 声明以 local 同名覆盖条目表达（tracked 逐字不动）。`enabled` 只接受
        布尔（非布尔 400，不静默转换）；`billing` 为 api（按量，缺省）/ plan（套餐）；
        允许停用被角色绑定的渠道（运行期失败关闭、不回退其他渠道，状态接口与设置页
        给出原因），启停变化触发热载并清渠道健康状态。`display_name`/`billing` 只改
        展示与计费方式：不触发热载、不清健康状态、不动模型绑定与向量空间；报体若带
        `name`/`id` 且与路径不一致 → 400（渠道 ID 不可修改）。状态码/报文桥直译。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = pa.update_provider(name, dict(payload or {}))
        return bridge_response(status, body)

    @app.delete("/config/providers/{name}")
    async def providers_delete(name: str) -> JSONResponse:
        """DELETE /config/providers/{name}（端点族）：删除——被守卫
        角色绑定引用 409 + 引用角色清单；通过则 overlay 摘除（tracked 声明
        影删条目）+ 该渠道运行时密钥摘除（桥内；环境变量里的 Key 不触碰）。状态码/报文桥直译。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = pa.delete_provider(name)
        return bridge_response(status, body)

    @app.get("/config/providers/{name}/models")
    async def providers_models(name: str) -> JSONResponse:
        """GET /config/providers/{name}/models（端点族）：模型清单
        活拉取——GET {base_url}/models 经桥 http_get 注入缝（装配根真实
        transport；测试 fake 零网络）。200 {models:[...], enabled:<渠道是否启用>}
        （模型名仍是字符串数组，外层加法字段带渠道启停；空清单 = 正常面）；
        上游失败/超时 502；未知 provider 404。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = await pa.list_models(name)
        return bridge_response(status, body)

    @app.get("/config/providers/{name}/balance")
    async def providers_balance(name: str) -> JSONResponse:
        """GET /config/providers/{name}/balance（端点族）：通用余额探测
        （尽力而为）——按常见端点序尝试，命中即 200 {available: true,
        balance, currency, ...}；全部未命中 = 200 {available: false}（能力
        缺席不是错误）。未知 provider 404；桥缺席 503。报文零密钥。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = await pa.fetch_balance(name)
        return bridge_response(status, body)

    @app.get("/config/channel-presets")
    async def channel_presets() -> JSONResponse:
        """GET /config/channel-presets（端点族）：渠道预设清单（数据源
        configs/channel_presets.yaml，零密钥）——{schema_version, presets}。
        预设平铺（按量 API 与 Coding Plan 套餐同数组，数组顺序即展示顺序：
        Kimi API、Kimi Code、DeepSeek API、Qwen API、Qwen Coding、GLM API、
        GLM Coding；自定义卡由前端固定排第一，不在本接口）。每项只含事实字段
        id/label/vendor/base_url/auth/model_list{strategy, endpoint, models,
        confirmed}（label 自带 API/Code 区分，UI 只显示 label 与 base_url）；
        无说明/推荐字段，套餐也不默认选中。未核实的模型列表接口 endpoint 为
        null。预设文件缺失/坏档 → 200 空表（填表引导缺席不是错误）。桥缺席 = 503。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        return JSONResponse(pa.view_channel_presets())

    # ------------------------------------- /config/models 模型库（标签/价格）

    @app.get("/config/models")
    async def models_list() -> JSONResponse:
        """GET /config/models（端点族）：模型库视图 [{ref, provider, model,
        category, input_modalities, output_modalities, price, enabled, health}]——
        用户主动入库的模型与标签/价格（模型名即调用参数名）；price 含五档价格、
        currency（CNY/USD，缺省 CNY）与可选 off_peak（谷时价）；每行含 enabled
        （缺省 true，false = 已停用）与运行期健康。桥缺席 503。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        return JSONResponse({"models": pa.view_models()})

    @app.put("/config/models")
    async def models_upsert(payload: dict | None = None) -> JSONResponse:
        """PUT /config/models（端点族）：模型库新增/更新
        {provider, model, category, input_modalities, output_modalities,
        price:{currency?, input, output, cache_write, cache_hit_5m, cache_hit_1h,
        off_peak?}, enabled?}——落覆盖层 model_library 段。currency 取 CNY（缺省）/
        USD；off_peak 同五键（谷时价，可空）。更新旧条目时省略 currency/off_peak
        保留原值（旧客户端兼容）。`enabled` 只接受布尔（非布尔 400，不静默转换）；
        缺省时更新保留旧启停值、新建默认 true；启停变化触发热载并清该模型健康状态。
        201 新增 / 200 更新；400 校验拒绝；桥缺席 503。载荷可选形参：503 先于报体
        校验可达。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = pa.upsert_model(dict(payload or {}))
        return bridge_response(status, body)

    @app.delete("/config/models")
    async def models_delete(ref: str = "") -> JSONResponse:
        """DELETE /config/models?ref=provider/model（端点族）：仅摘模型库
        元数据（不触碰角色绑定）。404 不存在；桥缺席 503。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = pa.delete_model(ref)
        return bridge_response(status, body)

    @app.post("/config/models/lookup-prices")
    async def models_lookup_prices(payload: dict | None = None) -> JSONResponse:
        """POST /config/models/lookup-prices（端点族）：按渠道地址查询 models.dev
        公开参考价（只读、零密钥）——请求 {provider, models:[模型名]}，响应
        {source, available, matched_provider, prices:{模型名:{currency, price,
        off_peak}}, missing, note?}。参考价固定 USD（不换算）；DeepSeek 同时
        给出峰时（price）与谷时（off_peak）。上游不可用/未匹配 = 200 降级
        （available=false / matched_provider=null），不阻塞手填；未知 provider
        404；缺 provider 400；桥缺席 503。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        status, body = await pa.lookup_prices(dict(payload or {}))
        return bridge_response(status, body)

    @app.get("/config/roles")
    async def roles_view() -> JSONResponse:
        """GET /config/roles（端点族）：全角色绑定合并视图
        {role: "provider/model"}（local > tracked）。顶层另附只读 `availability`
        （加法字段：`rerank` = 当前重排用途的可用性 {state, model, protocol,
        reason, error, retry_at}——state ∈ enabled / cooldown / failed_last /
        unconfigured / off，绑定渠道或模型停用时 reason=model_disabled；
        `roles` = 各绑定角色 {state: enabled|disabled, provider, model, reason?}）；
        装配根未注入该数据源时不出此键。桥缺席 = 503。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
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
            配置托管角色 embedding / rerank 一律 400（只在 models.yaml / 覆盖层
            维护，改绑 = 改文件 + 重启；桥内 CONFIG_MANAGED_ROLES）。
            内存覆盖（PUT /config）
            与本持久化写面分野：前者重启即失效、零落盘。载荷可选形参同 POST
            （503 声明式缺席先于报体校验可达）。"""
        pa = web._provider_admin
        if pa is None:
            return error_response("provider_admin_disabled")
        model = str((payload or {}).get("model") or "").strip()
        if not model:
            return error_response(
                "invalid_parameter", "请求体缺 model（应为 \"provider/model\"）")
        status, body = pa.set_role(role, model)
        return bridge_response(status, body)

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
            return error_response("speech_admin_disabled")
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
            return error_response("speech_admin_disabled")
        status, body = sa.add_provider(dict(payload or {}))
        return bridge_response(status, body)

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
            return error_response("speech_admin_disabled")
        status, body = sa.update_provider(name, dict(payload or {}))
        return bridge_response(status, body)

    @app.delete("/config/speech/providers/{name}")
    async def speech_providers_delete(name: str) -> JSONResponse:
        """DELETE /config/speech/providers/{name}（端点族）：删除
        ——被 roles.tts/asr 引用 409 + 引用角色清单；通过则 overlay 摘除
        （tracked 声明影删条目）+ 该语音渠道运行时密钥摘除（桥内；环境变量里的 Key 不触碰）。
        状态码/报文桥直译。"""
        sa = web._speech_admin
        if sa is None:
            return error_response("speech_admin_disabled")
        status, body = sa.delete_provider(name)
        return bridge_response(status, body)

    @app.get("/config/speech/roles")
    async def speech_roles_view() -> JSONResponse:
        """GET /config/speech/roles（端点族）：tts/asr 绑定合并
        视图（local > tracked；缺席合法）。桥缺席 = 503。"""
        sa = web._speech_admin
        if sa is None:
            return error_response("speech_admin_disabled")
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
            return error_response("speech_admin_disabled")
        model = str((payload or {}).get("model") or "").strip()
        if not model:
            return error_response(
                "invalid_parameter", "请求体缺 model（应为 \"provider/model\"）")
        status, body = sa.set_role(role, model)
        return bridge_response(status, body)

    @app.get("/config/speech/params")
    async def speech_params_view() -> JSONResponse:
        """GET /config/speech/params（端点族）：params.tts 合并
        视图（出厂默认 ⊕ tracked ⊕ overlay）——白名单默认键恒在场（缺席
        回出厂默认）；加法键 params.asr 为 params.asr 合并只读视图（供客户端读取 VAD 参数）。
        桥缺席 = 503。"""
        sa = web._speech_admin
        if sa is None:
            return error_response("speech_admin_disabled")
        return JSONResponse({
            "params": {
                "tts": sa.view_params(),
                "asr": sa.view_asr_params() if callable(getattr(sa, "view_asr_params", None)) else None,
            },
        })

    @app.put("/config/speech/params")
    async def speech_params_set(payload: dict | None = None) -> JSONResponse:
        """PUT /config/speech/params（端点族）：改参（扁平键值，
）——键白名单 = 已注册默认键（未知键 400 指名零落盘）；
            落覆盖层 params.tts 段 + 尾随热载回调（桥内）。载荷可选形参同
            POST。"""
        sa = web._speech_admin
        if sa is None:
            return error_response("speech_admin_disabled")
        status, body = sa.set_params(dict(payload or {}))
        return bridge_response(status, body)

    @app.post("/config/speech/tts/test")
    async def speech_tts_test(payload: dict | None = None) -> Response:
        """POST /config/speech/tts/test（端点族）：TTS 试听
            {text}——绑定就绪 → 200 裸音频字节流（audio/* media_type，零信封，
）；绑定缺席 409 / 合成失败与密钥缺席 502 / 空 text 400
            （报文均带说明，502 点名缺席变量——值永不进报文）。状态码/报文桥
            直译，本包零语音语义。"""
        sa = web._speech_admin
        if sa is None:
            return error_response("speech_admin_disabled")
        text = str((payload or {}).get("text") or "")
        status, body = await sa.test_tts(text)
        if 200 <= int(status) < 300 and isinstance(body, (bytes, bytearray)):
            return Response(content=bytes(body), media_type="audio/mpeg")
        return bridge_response(status, body)

    @app.post("/config/speech/asr/test")
    async def speech_asr_test(file: UploadFile | None = File(default=None)) -> JSONResponse:
        """POST /config/speech/asr/test（端点族）：ASR 识别测试（multipart `file`）。
        就绪且识别出文字 → 200 {text, empty:false}；服务连通但无说话声 → 200
        {text:"", empty:true, message}；未绑定 503 asr_not_configured、密钥缺席 503
        asr_key_missing、配置无效 503 asr_config_invalid、格式/参数问题 400、上游
        失败或超时 502（统一错误信封 error=稳定码、detail=人话说明）。纯测试：
        不写事件、不落资产、不触发 AI，状态码/报文经 bridge_response 收口。"""
        sa = web._speech_admin
        if sa is None:
            return error_response("speech_admin_disabled")
        if file is None:
            return error_response("missing_file", "缺少测试音频文件（multipart 字段 file）")
        filename = str(file.filename or "")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        content = await file.read()
        status, body = await sa.test_asr(content, ext)
        return bridge_response(status, body)

    # ------------------------------------- /config/image 生图渠道管理

    @app.get("/config/image/providers")
    async def image_providers_list() -> JSONResponse:
        """GET /config/image/providers（端点族）：生图渠道合并视图
        {providers:[{name, vendor, vendor_ok, base_url, api_key_set, env_var,
        api_key_ref, source}], available_vendors:[...], binding}——零密钥值。
        桥缺席 = 503 image_admin_disabled。"""
        ia = web._image_admin
        if ia is None:
            return error_response("image_admin_disabled")
        return JSONResponse({
            "providers": ia.view_providers(),
            "available_vendors": ia.view_vendors(),
            "binding": ia.view_binding(),
        })

    @app.post("/config/image/providers")
    async def image_providers_add(payload: dict | None = None) -> JSONResponse:
        """POST /config/image/providers（端点族）：添加生图渠道
        {name, vendor, base_url, api_key}——校验/落盘（secrets.local.yaml +
        overlay runtime 引用）与尾随热载回调全在桥内。"""
        ia = web._image_admin
        if ia is None:
            return error_response("image_admin_disabled")
        status, body = ia.add_provider(dict(payload or {}))
        return bridge_response(status, body)

    @app.put("/config/image/providers/{name}")
    async def image_providers_update(
        name: str, payload: dict | None = None
    ) -> JSONResponse:
        """PUT /config/image/providers/{name}（端点族）：改配
        {base_url?, api_key?}（缺席 = 保留旧值）。"""
        ia = web._image_admin
        if ia is None:
            return error_response("image_admin_disabled")
        status, body = ia.update_provider(name, dict(payload or {}))
        return bridge_response(status, body)

    @app.delete("/config/image/providers/{name}")
    async def image_providers_delete(name: str) -> JSONResponse:
        """DELETE /config/image/providers/{name}（端点族）：删除生图渠道；
        仍被生图绑定引用 → 409。"""
        ia = web._image_admin
        if ia is None:
            return error_response("image_admin_disabled")
        status, body = ia.delete_provider(name)
        return bridge_response(status, body)

    @app.put("/config/image/binding")
    async def image_binding_set(payload: dict | None = None) -> JSONResponse:
        """PUT /config/image/binding（端点族）：生图模型绑定
        {model: "provider/model"}；model 为空 = 解除绑定。"""
        ia = web._image_admin
        if ia is None:
            return error_response("image_admin_disabled")
        status, body = ia.set_binding(dict(payload or {}))
        return bridge_response(status, body)
