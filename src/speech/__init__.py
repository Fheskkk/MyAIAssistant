"""speech ——语音基座：供应商抽象 + 两段式配置装载。

对外只暴露鸭子面（AsrClient/TtsClient Protocol + SpeechConfig + build_* 工厂），
消费方（web 适配器渲染面）经构造注入鸭子面，不 import 本单元的实现名——
 同 LLMClient 模式；本单元的依赖边只登记给装配根 main（白名单），
kernel 永不 import speech（TTS 消费点全在 web 适配器渲染面）。
"""
