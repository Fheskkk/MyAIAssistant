"""adapters/web/routers/config.py ——web 感官的配置与品牌路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

GET/PUT /config 只报绑定与切内存覆盖；品牌名/头像走 BrandStore 注入面。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse

from src.adapters.web.errors import bridge_response, error_response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册GET/PUT /config 与品牌配置/头像。"""
    @app.get("/config")
    async def get_config() -> JSONResponse:
        """GET /config：当前 chat 模型绑定（人格全局统一的查询面）。
        响应含 providers 名清单键（有桥 = 桥合并视图名清单，无桥 = 配置
        视图名清单，键恒在场）。"""
        return JSONResponse(web._config_view())

    @app.put("/config")
    async def put_config(payload: dict) -> JSONResponse:
        """PUT /config：切换 chat 模型（用户本人在 web 侧操作 = 确认语义，
        用户控制权）。请求体只认 {"roles": {"chat": "<模型引用>"}}，其余形态
        一律 400；切后 GET 即见新值（内存覆盖，重启语义归装配面）。"""
        ref = web._extract_model_ref(payload or {})
        if not ref:
            return error_response(
                "invalid_parameter", "请求体需要 roles.chat（非空字符串）")
        web._model_override = ref
        logger.info("web 侧切换 chat 模型（用户确认语义）：{}", ref)
        return JSONResponse({"roles": {"chat": ref}, "status": "ok"})

    @app.get("/config/setup-status")
    async def setup_status() -> JSONResponse:
        """GET /config/setup-status：首次安装的配置就绪状态（只读、需鉴权）。

        返回 `ready`、`missing`（未就绪项，含 optional）、`items`（固定用途全集）、
        `required_missing` 与 `config`（来源/渠道名/角色引用）。每项含 role /
        label / required / optional / state / code / reason / provider / model /
        fix；只出现渠道名、模型名与环境变量名，绝不返回值。`state` ∈ ready /
        missing / disabled：绑定渠道或模型已停用（enabled=false）时为 disabled
        （计入 missing 与 required_missing），code 为 provider_disabled /
        model_disabled 并在 reason 点名停用对象；任一 providers / model_library
        条目的 enabled 非布尔（含未绑定条目）时全部用途报 config_invalid。完全
        空配置也照常 200（无渠道即逐项报「未配置」）。数据源缺席时 `ready=null`
        表示未知。"""
        return JSONResponse(web._setup_status())

    # ------------------------------------------- /config/maintenance 夜间整理
    @app.get("/config/maintenance")
    async def maintenance_view() -> JSONResponse:
        """GET /config/maintenance：夜间整理时刻（maintenance.nightly_time，HH:MM，
        北京时间）——tracked ⊕ local 覆盖层的当前生效值。桥缺席 = 503 unavailable
        （夜间整理照常按出厂 03:33 跑，只是设置面不可用）。"""
        bridge = getattr(web, "_maintenance_admin", None)
        if bridge is None:
            return error_response("unavailable", "夜间整理管理未装配")
        try:
            return JSONResponse({"maintenance": bridge.view()})
        except Exception as exc:  # noqa: BLE001 — 读失败明确降级，不伪造值
            logger.warning("夜间整理配置读取失败：{}", exc.__class__.__name__)
            return error_response("pg_failed", "夜间整理配置读取失败")

    @app.put("/config/maintenance")
    async def maintenance_set(payload: dict | None) -> JSONResponse:
        """PUT /config/maintenance：改夜间整理时刻。请求体 {"nightly_time": "HH:MM"}；
        400 非法值（零落盘）；只写覆盖层 maintenance.local.yaml 的该键（其余键保留）；
        成功即热载（无需重启：下一次判定窗按新时刻，当日已跑过则不重跑）。"""
        bridge = getattr(web, "_maintenance_admin", None)
        if bridge is None:
            return error_response("unavailable", "夜间整理管理未装配")
        body = dict(payload or {})
        if "nightly_time" not in body:
            return error_response("invalid_parameter", "请求体需要 nightly_time（HH:MM）")
        try:
            status, result = bridge.set_nightly_time(body.get("nightly_time"))
        except Exception as exc:  # noqa: BLE001 — 落盘异常不伪装成功
            logger.warning("夜间整理时间落盘失败：{}", exc.__class__.__name__)
            return error_response("storage_failed", "夜间整理时间保存失败，请检查配置目录权限")
        if status < 400:
            logger.info("夜间整理时间改为 {}（热载生效）", result.get("nightly_time"))
        return bridge_response(status, result, fallback="invalid_parameter")

    # ------------------------------------------- /config/brand 聊天头像
    @app.get("/config/brand")
    async def get_brand_config() -> JSONResponse:
        """GET /config/brand：当前 AI/用户显示名（独立名称记录）与聊天头像
        公开 URL，附 names_revision/names_state（见 _brand_payload）。
        改名走 PUT /config/brand/names（_brand_admin.py）。"""
        try:
            config = await asyncio.to_thread(web._brand_config)
        except Exception as exc:  # noqa: BLE001 — 品牌存储故障 = 503 声明式缺席
            logger.warning("品牌配置读取失败：{!r}", exc)
            return error_response("unavailable", "品牌配置暂时不可用")
        if config is None:
            return error_response("unavailable", "品牌头像存储未装配")
        return JSONResponse(web._brand_payload(config))

    @app.post("/config/brand/avatar/{role}")
    async def upload_brand_avatar(
        role: str,
        file: UploadFile | None = File(default=None),
    ) -> JSONResponse:
        """POST /config/brand/avatar/{ai|user}：PNG 头像原子写盘（≤8MB）。"""
        from src.brand.store import AVATAR_ROLES, MAX_AVATAR_BYTES, BrandValidationError

        store = web._brand_store
        if store is None:
            return error_response("unavailable", "品牌头像存储未装配")
        if role not in AVATAR_ROLES:
            return error_response("invalid_parameter", f"未知头像角色：{role}")
        if file is None:
            return error_response("missing_file", "multipart 缺 file 字段")
        content = await file.read(MAX_AVATAR_BYTES + 1)
        if len(content) > MAX_AVATAR_BYTES:
            return error_response(
                "file_too_large",
                f"头像文件不能超过 {MAX_AVATAR_BYTES // (1024 * 1024)} MB",
            )
        try:
            config = await asyncio.to_thread(
                store.save_avatar, role, content, web._brand_defaults(),
            )
        except BrandValidationError as exc:
            return error_response("invalid_parameter", str(exc))
        except Exception as exc:  # noqa: BLE001 — 写盘故障不泄露路径
            logger.warning("品牌头像写入失败：{!r}", exc)
            return error_response("unavailable", "头像保存失败")
        logger.info("品牌头像已更新：role={} bytes={}", role, len(content))
        return JSONResponse(web._brand_payload(config))

    @app.delete("/config/brand/avatar/{role}")
    async def delete_brand_avatar(role: str) -> JSONResponse:
        """DELETE /config/brand/avatar/{ai|user}：移除自定义头像（幂等）。"""
        from src.brand.store import AVATAR_ROLES, BrandValidationError

        store = web._brand_store
        if store is None:
            return error_response("unavailable", "品牌头像存储未装配")
        if role not in AVATAR_ROLES:
            return error_response("invalid_parameter", f"未知头像角色：{role}")
        try:
            config = await asyncio.to_thread(
                store.delete_avatar, role, web._brand_defaults(),
            )
        except BrandValidationError as exc:
            return error_response("invalid_parameter", str(exc))
        except Exception as exc:  # noqa: BLE001 — 删除故障不泄露路径
            logger.warning("品牌头像删除失败：{!r}", exc)
            return error_response("unavailable", "头像移除失败")
        logger.info("品牌头像已移除：role={}", role)
        return JSONResponse(web._brand_payload(config))
