"""proactive ——主动性决策层（编排接线归 ）。

三文件分离：contracts（reason code 枚举 / 候选 / 策略 /
判定结果 / proactive_decision 事件构造面）、decisions（判定纯函数——零 IO
零真实时钟，now 注入）、state（节流状态 = T0 事件流投影 ThrottleView）；
config 为配置装载面（I/O 隔离在此，decisions 不碰）。

本单元只被 main 装配根消费（编排落在本单元内）；本单元 →
retrieval 一条边（话题防重复复用 retrieval.bm25.tokenize 切词函数）。
"""
