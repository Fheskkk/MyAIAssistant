"""adapters/web/routers/ ——web 适配器的按域路由注册面。

每个模块暴露 `register(app, web)`（middleware 为 `register_middleware` /
`register_brand_assets`），由 `WebAdapter._register_routes()` 按固定顺序调用。
handler 的路径、方法、函数名与注册顺序与拆分前逐条一致（快照测试守护）；
依赖由装配根 main 注入，本层不自装。模块图与清单见
`.agent/docs/notes/design/web-adapters.md`、`.agent/docs/notes/design/api-inventory.md`。
"""
