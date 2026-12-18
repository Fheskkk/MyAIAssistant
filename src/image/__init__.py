"""image ——生图渠道第三族：vendor 注册表 + 配置装载 + 热更换入。

对外只暴露鸭子面（ImageClient Protocol：generate(prompt, *, size) → (bytes, ext,
revised_prompt | None)）+ build_image_client 工厂 + ImageConfigWatcher 热更面；
消费方（tools/imagegen 的 image_gen 工具）经装配根 activate 注入鸭子面，不 import
本单元——依赖边只登记给装配根 main（speech 同构），kernel/tools 永不
import image。
"""
