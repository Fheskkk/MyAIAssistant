"""kernel/context.py ——ContextBuilder：上下文组装（四段注入的最小版）。

 我是：认知循环里的一个管道
阶段（位置在 kernel 内部，与 guardrails 同级）——编排权在本模块
（顺序/预算/注入位置），内容生产权在器官（灵魂/知识/工具各自渲染），翻译权
在 llm/translate（本模块产出 SemanticContext，不懂任何 provider 格式）。

 ：辐条②接入——injected 位于 history 与
current 之间（lost-in-the-middle 尾部），渲染为"参考资料"标记
（不冒充对话历史，翻译在 llm/translate）。注入源只有两路：pending_source
给出的待注入上传资料（每轮直接注入），以及显式选中知识库的轮由
knowledge_retriever 按该库定向检索的命中；没有每轮 query 检索。
检索失败降级：捕获一切异常 → 只剩 pending 注入 +
app 日志，对话不中断。两路源都缺席 = injected 恒空（渐进装配的退路）。

 ：辐条①换真灵魂——构造注入
SoulRenderer（或等价鸭子面：有可调用 render_full 属性即每轮 build 时实时
渲染，夜间修订次日对话即生效；纯字符串按字面注入）。
编排权在 kernel，内容生产权在器官（灵魂自渲染，kernel 不 import soul/——
渲染器实例由装配根 main 注入）；注入只读（build 前后 soul/*.md 字节不变）。
渲染失败降级：捕获一切异常 → 空灵魂 + app 日志，对话不中断（与辐条②降级同口径）。

 ：构造注入 tools_source（工具执行
边界 ToolExecutor 或等价鸭子面：有可调用 render_schemas 属性）。：
ctx.tools 由 builder 填充（辐条③器官自持 schema，编排权归 builder——与
soul/retrieve 同款注入模式），kernel 不碰 schema 渲染失败面。渲染失败降级：
空工具面 + app 日志，对话不中断。

 ：构造注入 today_source（鸭子面：
today_view(day, budget_tokens) 可调用——IntentionView 的今日视图渲染面）；
build 时今日视图渲染进 system 段（位置：灵魂 + 系统指令之后、history 之前——
「主循环天然知道用户今天的安排」，-3 注入分层：预装的小而强相关，
查询的大而全——完整目标树与历史不预装，intention_list 按需查询）。预算分账：
今日视图 500 token 硬预算与 history 8_000 互不侵占（各自独立预算，今日视图不
进 history 窗口、历史不受今日视图挤压——组装层分账即天然满足：两者是 ctx 的
不同字段）。「当日」口径 = 固定北京时区日历日（与 clock/events 同源，不依赖
系统 TZ）。today_source 缺席 = 不注入（渐进装配退路，与 tools 同款）。
渲染失败降级：捕获一切异常 → 空今日视图（零注入）+ app 日志，对话不中断
（辐条降级同口径）。空视图（源返回空白）同样零注入——空视图不占预算。

 ：构造注入 asset_store + native_image_probe
（零参，chat 绑定此刻是否有视觉能力——含运行时降级标记）。首发轮 current 为
asset_kind="image" 的 message 且探针 True → asset_store.load 读首张图（storage 唯一读面）
+ base64 编码 → ctx.current_parts=[{kind: "image", data_b64, media_type}]；translate
只做形态映射。历史轮永不挂图（只出转写文本）；体积守卫 NATIVE_IMAGE_MAX_BYTES；
任一缺席/故障 = 空 parts（当轮纯文本，不炸轮）。

SYSTEM_DIRECTIVES：工具使用规范（DIRECTIVES 内容未冻结，
只校验灵魂文本出现在 system 段）。回忆过去的对话由主对话
直接用 conversation_search / conversation_read 阅读原文；已授权的知识
资料也由主对话用 knowledge_search / knowledge_read 直接检索与续读；A8 起意图与
只读文件同样直调（month/year 创建与任何取消在工具内部走确认流），写入文件、联网
搜索、MCP、claude_code 与批量任务仍经 dispatch_task 派发。知识库目录
（knowledge_libraries）按需调用：目录不进 system 段、不预注入，模型不确定资料
在哪个库时自己先列目录再检索。

当前日期：SYSTEM_DIRECTIVES 之后紧跟一行
「当前日期（北京时间）：YYYY-MM-DD 星期X」，位于今日视图与逐库提示词之前。回忆
工具的 since/until 与账本的业务日期都要模型按北京时间填写，而今日视图在空日渲染为
空，不能当日期来源。只带日期不带时刻：同一天内 system 前缀不变。时钟可注入
（构造参数 now），日期行与今日视图共用同一次读数。

history 纯委托折叠态 history_budget(8_000)——组装不另起炉灶、不过滤、
不重排：调用方传入什么折叠态，预算窗口就是什么（与直接调用
逐条相等）。历史窗口是否含"当前消息"由调用方持有折叠态的时点决定
（工具轮经影子会话组装，真折叠态的收尾落账见 kernel.py）。唯一的附加：回传轮
（with_current=False）传 pin_event_id=本事件 id——影子会话里正在回答的用户消息
钉住不占预算（首轮它由 ctx.current 渲染，同样不占历史预算），连续几次大体量的
回忆或知识库结果不会把它挤出窗口；该事件不在折叠态里（如交付轮的合成触发事件）= 与不传一致。

with_current：工具轮回传轮的开关面——影子
会话在 build 前已把本 user 事件折叠进历史（result 回传通道 = 影子历史），
此时 ctx.current 必须为 None（translate 跳过尾部渲染），否则当前消息在
工具往返**之后**重现一次，模型视为新请求而在同一轮里重复执行同一个工具调用。
首调用（折叠态不含当前事件）走缺省 with_current=True（ctx.current =
事件本体，由测试锁定）。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime

from loguru import logger

from src.common.library import DEFAULT_LIBRARY_ID
from src.common.timeutil import SHANGHAI, as_aware
from src.events import Event
from src.storage import assets as assets_unit

# 历史预算（token 预算从最新往回装；K=1000 口径与 TOOL_RESULT_MAX_CHARS 同源）
HISTORY_BUDGET_TOKENS = 8_000

# 今日视图预算（接口契约冻结：≤500 token 硬上限；与 history
# 8_000 分账——两段各自独立预算，今日视图不侵占历史窗口）
TODAY_VIEW_BUDGET_TOKENS = 500

# 辐条②检索深度（注入布局："RAG 5×~300字"）
RAG_K = 5

# 原生 content-part 单图上限（体积守卫）：按 base64 编码后
# 长度计——5MB 约合原图 3.75MB；超限该图当轮降级文本形态 + 日志（不发巨消息）
NATIVE_IMAGE_MAX_BYTES = 5_242_880 # 5 MiB（模块常量只用字面量）

# message.asset_kind 图片值（事件契约，值域 {"image"}）
_IMAGE_ASSET_KIND = "image"

# kernel 自有的系统指令段（主对话直接用 knowledge_search/knowledge_read
# 读取已授权知识资料，知识检索不经 dispatch_task 派发）
SYSTEM_DIRECTIVES = (
    "【系统指令】用与用户相同的语言回答。无需外部操作的问题直接回答；回忆过去与用户的"
    "对话（用户说过什么、当时怎么约定、某件事的来龙去脉）时，直接用 conversation_search "
    "检索、conversation_read 阅读原文；需要引用你已获授权访问的知识资料时，直接用"
    "knowledge_search 检索、knowledge_read 续读原文；不确定资料在哪个库时，先用 "
    "knowledge_libraries 看知识库目录，再按库检索；不指定库时在所有已授权库中查找。"
    "需要查看已授权知识库目录里的文件时，"
    "直接用 list_files 列目录、read_file 读文件。以上工具都不必派发后台任务，只陈述读到"
    "的内容，证据不足就说明不确定，不要猜测补全。待办、日程与目标：直接使用 intention_list "
    "查看、intention_create 创建（today/week 直接生效；month/year 会先生成待用户确认的提案）、"
    "intention_update/intention_complete 修改或完成；取消意图（intention_cancel）也会先"
    "生成待确认提案，必须转告用户去确认。查询或记录收支账目时，直接使用 accounting_* 工具，"
    "不必派发后台任务；先确认业务日期、金额单位和分类，只根据工具结果陈述账目，新增成功前"
    "不得声称已保存。写入文件、联网搜索、MCP 工具、claude_code 与批量任务等其他实际操作，"
    "仍必须调用 dispatch_task 派发完整任务卡，并把用户原话逐字放入 user_original，不得"
    "空口声称已执行。被要求修改你或用户的名字时，说明名字只能由用户在设置里修改，不要假装"
    "已经改名。派活后说什么或是否暂时沉默由你决定，不使用固定受理话术。待交付结果出现时，"
    "由你结合最新对话决定呈现或丢弃，并用 resolve_delivery 明确收口。"
    "你自己有一块笔记区（用户只能看、不能改），可用 notes_list / notes_read / notes_search / "
    "notes_write / notes_mkdir / notes_move / notes_delete / notes_restore 管理"
    "（另可用 notes_trash_list 查看回收站、notes_trash_empty 清空回收站），只写 Markdown。"
)

# 星期名（datetime.weekday()：周一 = 0）
_WEEKDAY_NAMES = ("一", "二", "三", "四", "五", "六", "日")


def _beijing_now() -> datetime:
    """当前北京时间（固定时区口径，不依赖系统 TZ）。"""
    return datetime.now(SHANGHAI)


def _date_line(now: datetime) -> str:
    """system 段的当前日期行：只有日期和星期，没有时刻（同一天内 system 前缀不变）。"""
    return f"当前日期（北京时间）：{now:%Y-%m-%d} 星期{_WEEKDAY_NAMES[now.weekday()]}"


@dataclass
class SemanticContext:
    """组装产物（四段注入 + 当前事件）。

    history 元素类型按契约记为 FoldedMessage（projections/folded.py）——
    字符串注解不跨单元 import（跨模块数据结构只来自 events/common；
    kernel 依赖的是折叠态的行为面 history_budget/…，以鸭子类型协作）。
    injected 元素 = Chunk（起，鸭子面：content + metadata）、
    tools 元素 = ToolSchema，本实现恒空。

    current（修订）：Event | None——工具轮回传轮为 None（当前事件已
    随影子历史渲染，见 with_current）；translate 对 None 跳过尾部渲染。
    """

    system: str # 真灵魂 render_full + SYSTEM_DIRECTIVES（起）
    history: list["FoldedMessage"]    # session.history_budget(HISTORY_BUDGET_TOKENS)
    injected: list["Chunk"] # 辐条②：pending 资料 + 选库知识命中（无注入源恒空）
    tools: list["ToolSchema"] # 辐条③： 接入（无 tools_source 恒空）
    current: Event | None
    # 当轮原生图片段：[{kind: "image", data_b64, media_type}]——只挂在
    # 首发轮的 current 上，历史轮恒无（体积约定）；空 = 纯文本，不带图片段
    current_parts: list[dict] = field(default_factory=list)
    # 注入检测点③的视图层标记：vision 转写当轮 user message 被
    # guard 判 flag → True，translate 渲染警告行（只检测不阻断，落盘事件逐字
    # 不受影响）。缺省 False = 不渲染警告行（鸭子 ctx 无此面同语义）。
    current_vision_guard_flag: bool = False
    # 当轮截屏的原生注入面（builder 级路由）：{call_id: [{kind:
    # "image", data_b64, media_type}]}——只挂在工具轮回传轮（with_current=False，
    # 首发轮恒空 dict）；translate 据此给**对应 call_id** 的
    # tool 消息挂图像 content-part（条目级配对，不误挂后继工具消息）。
    tool_image_parts: dict[str, list[dict]] = field(default_factory=dict)


class ContextBuilder:
    """上下文组装器（编排权在 kernel，本类是它在组装段的落点）。"""

    def __init__(self, soul_text, tools=None, today_source=None, *,
                 asset_store=None, native_image_probe=None,
                 pending_source=None,
                 generation_plan_source=None, knowledge_retriever=None,
                 access_gate=None, now=None,
                 proactive_source=None, auto_recall: bool = False,
                 auto_recall_k: int = 3) -> None:
        # 辐条①的注入源（形态）：SoulRenderer 实例（鸭子面：可调用
        # render_full 属性 → 每轮 build 实时渲染）或纯字符串（按字面注入）。
        self._soul_source = soul_text
        # 辐条③的注入源：render_schemas → list[ToolSchema]
        # 的鸭子面（ToolExecutor）。None = 无工具形态（恒空）。
        self._tools_source = tools
        # 第四固定注入源（接口契约）：today_view(day, budget_tokens)
        # 可调用的鸭子面（IntentionView 今日视图渲染面）。None = 无今日视图形态
        # （渐进装配退路——与 tools 同款，不注入）。
        self._today_source = today_source
        # 原生图片通道：asset_store = 资产存储（唯一读面）；
        # native_image_probe = 零参探针 → chat 绑定此刻是否
        # 有视觉能力（装配根注入，含 runtime_marks ① 层）。任一缺席 = 零原生。
        self._asset_store = asset_store
        self._native_image_probe = native_image_probe
        # pending 资料直接注入源（callable(event) → list[Chunk]）——
        # pending 上传资料不依赖模型是否检索，每轮都可见。
        self._pending_source = pending_source
        # 逐库生成方案（library_id → GenerationPlan 鸭子面）：追加提示词并限制
        # 知识注入预算；None = 不追加提示词、不限制预算。
        self._generation_plan_source = generation_plan_source
        # 选中知识库时的定向检索源：只有显式选库的轮才检索并带入该库资料（不做
        # 每轮 query 检索）；None = 退化为纯 pending 注入。
        self._knowledge_retriever = knowledge_retriever
        # 库级 AI 访问授权门禁（LibraryAccess 鸭子面：
        # is_authorised(library_id) -> bool）；None = 不做授权检查（恒放行）。
        # 未授权的选库轮不检索、不追加
        # 该库 system_prompt。待注入态（pending）里本会话自己的附件不经门禁；
        # 其余条目（不带会话作用域的永久上传）属于 default 库，default 库未授权
        # 时同样不注入（见 _gate_pending）。
        self._access_gate = access_gate
        # 时钟缝：零参可调用，返回 datetime；None = 真实北京时间（每次组装时才解析，
        # 模块级 _beijing_now 也可被测试替换）。
        self._now_fn = now
        # A8 主动消息回流源：session_id -> 只读提示文本（轮外/缺席 = 空串）。
        # 只追加到 system 段，不进 history、不落事件、不改会话结构。
        self._proactive_source = proactive_source
        # A8 知识零点击召回：默认关闭；开启时只在未显式选库的轮、对已授权库做小 k
        # 检索（未授权库永不检索）。关闭时行为与今天完全一致。
        self._auto_recall = bool(auto_recall)
        self._auto_recall_k = max(1, int(auto_recall_k))

    def _now(self) -> datetime:
        """本次组装的时间读数（北京时区 aware；naive 按北京时区解释）。"""
        return as_aware((self._now_fn or _beijing_now)()).astimezone(SHANGHAI)

    def build(self, session, event: Event, *, with_current: bool = True) -> SemanticContext:
        """折叠态 + 当前事件 → SemanticContext。

        session 为折叠态（duck-typed：需要 history_budget(budget) 方法），
        组装纯委托——预算制的装箱口径（摘要钉前/stop 无空洞/token 粗估）
        全部归折叠态（已冻结），组装层零重复实现。

        with_current=False（keyword-only 缺省 True——既有调用面零
        改动）：当前事件已折叠进 session 的形态（工具轮回传轮的影子会话），
        ctx.current 置 None——选库轮的定向检索仍以事件原文为 query（注入段不丢），
        只是 translate 不再重复渲染尾部当前消息；历史窗口同时钉住该事件
        （history_budget 的 pin_event_id：它是回传轮里「正在回答的问题」，不占预算、必留）。

        system 段 = 灵魂 + SYSTEM_DIRECTIVES + 当前日期行 + 今日视图 + 逐库提示词。
        """
        now = self._now()  # 日期行与今日视图共用同一次读数
        soul = self._render_soul()
        system = soul + "\n\n" + SYSTEM_DIRECTIVES if soul else SYSTEM_DIRECTIVES
        system = f"{system}\n\n{_date_line(now)}"
        today = self._render_today(now.date())
        if today:  # 空视图（空日/缺席/降级）零注入——不追加任何分隔与占位文案
            system = f"{system}\n\n{today}"
        proactive = self._render_proactive(event)
        if proactive:  # A8 主动消息回流：只读参考，不是用户发言
            system = f"{system}\n\n{proactive}"
        library_id = str((event.payload or {}).get("library_id") or "").strip() or None
        library_authorised = self._library_authorised(library_id)
        plan = self._generation_plan(library_id) if library_authorised else None
        prompt = str(getattr(plan, "system_prompt", "") or "").strip() if plan else ""
        if prompt:
            system = f"{system}\n\n{prompt}"
        if with_current:
            history = session.history_budget(HISTORY_BUDGET_TOKENS)
        else:
            history = session.history_budget(
                HISTORY_BUDGET_TOKENS, pin_event_id=getattr(event, "event_id", None))
        return SemanticContext(
            system=system,
            history=history,
            injected=self._limit_knowledge(
                self._injected(event, library_authorised=library_authorised), plan),
            tools=self._render_tools(),
            current=event if with_current else None,
            # 首发轮位才可能挂图（with_current=False 的工具回传轮 = 已随历史文本渲染）
            current_parts=self._native_image_parts(event) if with_current else [],
            # 当轮截屏的原生注入：只扫描回传轮的历史窗口（首发轮恒空）
            tool_image_parts={} if with_current else self._tool_image_parts(history),
        )

    def _native_image_parts(self, event: Event) -> list[dict]:
        """当轮原生图片段（三合取）：message ∧ asset_kind=
        "image" ∧ chat 视觉能力探针 True → asset_store.load 读字节 + base64 编码（读与
        编码同层；translate 只做形态映射）。

        单图语义：只注入 assets[0]（其余走文本）。能力探针先于读盘（非视觉
        绑定零读盘）；资产缺失 / 非图片扩展 / 超 NATIVE_IMAGE_MAX_BYTES / 任何
        异常 → 空（当轮降级纯文本 + 日志，不炸轮）。"""
        payload = event.payload if event.type == "message" else {}
        if payload.get("asset_kind") != _IMAGE_ASSET_KIND:
            return []
        assets = payload.get("assets")
        if not isinstance(assets, list) or not assets:
            return []
        if self._asset_store is None or self._native_image_probe is None:
            return []
        log = logger.bind(event_id=event.event_id, session_id=event.session_id)
        try:
            if self._native_image_probe() is not True:
                return []
            ast_id = str(assets[0])
            loaded = self._asset_store.load(ast_id)
            if loaded is None:
                log.warning("原生图片段降级文本：资产缺失 {}", ast_id)
                return []
            data, ext = loaded
            media_type = assets_unit.image_media_type(ext)
            if media_type is None:
                log.warning("原生图片段降级文本：非图片扩展 {}（{}）", ext, ast_id)
                return []
            encoded_len = 4 * ((len(data) + 2) // 3)
            if encoded_len > NATIVE_IMAGE_MAX_BYTES:
                log.warning(
                    "原生图片段降级文本：base64 后 {} 字节超上限 {}（{}）",
                    encoded_len, NATIVE_IMAGE_MAX_BYTES, ast_id,
                )
                return []
            data_b64 = base64.b64encode(data).decode("ascii")
        except Exception as exc:  # noqa: BLE001 — 原生通道故障面不设限（降级文本）
            log.warning("原生图片段降级文本（对话不中断）：{!r}", exc)
            return []
        if len(assets) > 1:
            log.info("多图消息只原生注入首张，其余 {} 张走文本形态", len(assets) - 1)
        return [{"kind": "image", "data_b64": data_b64, "media_type": media_type}]

    def _tool_image_parts(self, history: list) -> dict[str, list[dict]]:
        """当轮截屏的原生 content-part（builder 级路由）。

        扫描历史窗口里**最后一条 user 消息之后**的 tool 条目（当轮往返；
        历史轮截屏经折叠面折叠，即便折叠缺席也不越界注入）——tool_result
        payload 带 assets + asset_meta.source="screen_capture" 且未折叠
        （folded_screen 旗标）的条目 → 探针先于读盘（非视觉绑定零读盘）→
        asset_store.load（优先 scaled_asset 缩放件）+ base64 编码 → {call_id: parts}
        （translate 按条目级配对挂图）。资产缺失/非图片/超 NATIVE_IMAGE_MAX_BYTES/
        任何异常 → 该条目降级空（当轮纯文本，不炸轮）。"""
        if self._asset_store is None or self._native_image_probe is None:
            return {}
        try:
            if self._native_image_probe() is not True:
                return {}
        except Exception as exc:  # noqa: BLE001 — 探针故障 = 按无原生视觉处理
            logger.warning("截屏原生注入探针失败（按无原生视觉处理）：{!r}", exc)
            return {}
        boundary = 0
        for index, entry in enumerate(history):
            if entry.kind == "message":
                boundary = index + 1
        parts_map: dict[str, list[dict]] = {}
        for entry in history[boundary:]:
            if entry.kind != "tool":
                continue
            payload = getattr(entry, "tool_result", None)
            if not isinstance(payload, dict) or payload.get("folded_screen"):
                continue
            meta = payload.get("asset_meta")
            assets = payload.get("assets")
            if (not payload.get("ok", True) or not isinstance(assets, list)
                    or not assets or not isinstance(meta, dict)
                    or str(meta.get("source") or "") != "screen_capture"):
                continue
            ast_id = str(meta.get("scaled_asset") or assets[0] or "")
            try:
                loaded = self._asset_store.load(ast_id) if ast_id else None
                if loaded is None:
                    logger.warning("截屏原生注入降级文本：资产缺失 {}", ast_id)
                    continue
                data, ext = loaded
                media_type = assets_unit.image_media_type(ext)
                if media_type is None:
                    logger.warning("截屏原生注入降级文本：非图片扩展 {}（{}）", ext, ast_id)
                    continue
                encoded_len = 4 * ((len(data) + 2) // 3)
                if encoded_len > NATIVE_IMAGE_MAX_BYTES:
                    logger.warning(
                        "截屏原生注入降级文本：base64 后 {} 字节超上限 {}（{}）",
                        encoded_len, NATIVE_IMAGE_MAX_BYTES, ast_id,
                    )
                    continue
                data_b64 = base64.b64encode(data).decode("ascii")
            except Exception as exc:  # noqa: BLE001 — 原生通道故障面不设限（降级文本）
                logger.warning("截屏原生注入降级文本（对话不中断）：{!r}", exc)
                continue
            call_id = str(getattr(entry, "call_id", "") or "")
            if call_id:
                parts_map[call_id] = [
                    {"kind": "image", "data_b64": data_b64, "media_type": media_type}
                ]
        return parts_map

    def _render_today(self, day) -> str:
        """第四固定注入源：今日视图渲染（每轮实时，「主循环天然知道
        今天」）。预算 = TODAY_VIEW_BUDGET_TOKENS（与 history 8_000 分账）；
        「当日」= day，由 build 按固定北京时区日历日传入（与 clock/events 同源，
        不依赖系统 TZ，且与 system 段的当前日期行同一次时间读数）。

        鸭子判定只认可调用 today_view 属性（IntentionView 渲染面）；缺席 = 不
        注入（渐进装配退路）。渲染失败降级（捕获一切异常 → 空今日视图
        + app 日志，对话不中断——辐条降级同口径）；源返回空白同样零注入（空视图
        不占预算）。源若同时暴露 schedule_view 日程面（IntentionView 形态），
        build 时一并咨询并记入注入观测日志（当日日程条数；咨询留痕面——与
        today_view 渲染面分账，失败不降级主渲染）。"""
        source = self._today_source
        if source is None:
            return ""
        render = getattr(source, "today_view", None)
        if not callable(render):
            return ""
        self._log_today_schedule_count(source, day)
        try:
            return str(render(day, TODAY_VIEW_BUDGET_TOKENS) or "")
        except Exception as exc:  # noqa: BLE001 — 渲染失败面不设限（降级不停机）
            logger.warning("今日视图渲染失败，降级为空今日视图（对话不中断）：{}", exc)
            return ""

    @staticmethod
    def _log_today_schedule_count(source, day) -> None:
        """注入观测日志：源暴露 schedule_view 时记当日日程条数（debug
        面；与渲染面分账——观测失败只少一行日志，不影响注入与降级语义）。"""
        schedule_face = getattr(source, "schedule_view", None)
        if not callable(schedule_face):
            return
        try:
            count = len(schedule_face(day) or [])
        except Exception as exc:  # noqa: BLE001 — 观测失败面不设限
            logger.debug("今日视图日程面咨询失败（观测缺省）：{}", exc)
            return
        logger.debug("今日视图当日日程：{} 条（day={}）", count, day)

    def _render_proactive(self, event: Event) -> str:
        """A8 主动消息回流：session_id → 只读提示文本。

        注入源缺席/返回空/异常 = 零注入（与未接线行为完全一致）；异常只落 warning，
        不中断本轮。文本由来源方负责措辞（明确「不是用户发言」）。
        """
        source = self._proactive_source
        if source is None:
            return ""
        try:
            return str(source(getattr(event, "session_id", None)) or "").strip()
        except Exception as exc:  # noqa: BLE001 — 回流注入失败不拦对话
            logger.warning("主动消息回流注入失败（本轮不注入）：{}", exc)
            return ""

    def _render_soul(self) -> str:
        """辐条①：器官自渲染（每轮实时，夜间修订即生效）；失败降级对话不中断。

        鸭子判定只认可调用 render_full 属性——字符串（含恰好叫 render_full 的
        文本形态不存在歧义：str 无该方法）走字面注入。
        """
        render = getattr(self._soul_source, "render_full", None)
        if callable(render):
            try:
                return str(render()) or ""
            except Exception as exc:  # noqa: BLE001 — 渲染失败面不设限（降级不停机）
                logger.warning("灵魂渲染失败，降级为空灵魂（对话不中断）：{}", exc)
                return ""
        return str(self._soul_source)

    def _library_authorised(self, library_id: str | None) -> bool:
        """选库轮的授权判定：无门禁（access_gate=None）恒放行；未选库恒放行。

        门禁判定失败（异常）按未授权处理（失败关闭，不把故障当通过）。
        """
        if not library_id or self._access_gate is None:
            return True
        try:
            return bool(self._access_gate.is_authorised(library_id))
        except Exception as exc:  # noqa: BLE001 — 门禁故障 = 按未授权处理（失败关闭）
            logger.warning("知识库授权门禁判定失败（按未授权处理）：{}", exc)
            return False

    def _gate_pending(self, event: Event, pending: list) -> list:
        """待注入态的库授权。

        pending 不只是会话附件：不带会话作用域的上传（scope='permanent'）的小档
        全文与中/大档摘要同样在待注入态里，并注入每个会话；中/大档全文存放在
        default 库里，所以这些条目是 default 库的内容。只有 metadata.scope 恰为
        本会话（``session:<sid>``）的条目是用户自己的会话附件，不经门禁；其余
        条目（长期、别的会话、空值或缺 scope——来源不明不当作会话附件）要求
        default 库已授权，门禁判定失败按未授权处理（失败关闭）。没有这类条目
        时不询问门禁；无门禁（access_gate=None）全部放行。
        """
        if self._access_gate is None or not pending:
            return pending
        session_id = str(getattr(event, "session_id", "") or "").strip()
        own_scope = f"session:{session_id}" if session_id else None
        owned = [chunk for chunk in pending
                 if own_scope is not None and self._pending_scope(chunk) == own_scope]
        if len(owned) == len(pending):
            return pending
        if self._library_authorised(DEFAULT_LIBRARY_ID):
            return pending
        logger.debug("pending 注入：default 库未授权，跳过 {} 条非本会话附件的待注入资料",
                     len(pending) - len(owned))
        return owned

    @staticmethod
    def _pending_scope(chunk) -> str:
        """待注入 Chunk 的 metadata.scope（缺失/空 = 空串）。"""
        metadata = getattr(chunk, "metadata", None) or {}
        return str(metadata.get("scope") or "").strip()

    def _injected(self, event: Event, *, library_authorised: bool = True) -> list:
        """注入段：pending 资料直接注入恒在（不依赖模型是否检索）；显式
        选中知识库的轮再带入该库的定向检索命中（排在 pending 之前）。不做每轮 query
        检索——回忆过去的对话由主对话经 conversation_search / conversation_read 按需
        发起（对话原文库未接入时工具返回降级文案，基础对话与 pending 注入继续工作）；
        知识库资料由主对话经 knowledge_search / knowledge_read 按需检索与续读。

        `library_authorised` 为 False 时：选中的库未授权 AI
        访问，不调用检索器，只保留 pending 注入（本会话附件，以及 default 库已
        授权时的永久上传，见 _gate_pending）。
        """
        pending: list = []
        if self._pending_source is not None:
            try:
                pending = self._gate_pending(
                    event, list(self._pending_source(event) or []))
            except Exception as exc:  # noqa: BLE001 — 注入失败降级（不中断对话）
                logger.warning("pending 资料注入失败，降级为空（对话不中断）：{}", exc)
                pending = []
        library_id = str((event.payload or {}).get("library_id") or "").strip()
        if library_id and library_authorised and self._knowledge_retriever is not None:
            try:
                query = str((event.payload or {}).get("content") or "")
                hits = self._knowledge_retriever.retrieve(
                    query, k=RAG_K, library_ids=[library_id])
                return list(hits or []) + pending
            except Exception as exc:  # noqa: BLE001 — 定向检索失败降级 pending
                logger.warning("选中知识库定向检索失败（降级 pending 注入）：{}", exc)
        if not library_id:
            return self._auto_recall_chunks(event) + pending
        return pending

    def _auto_recall_chunks(self, event: Event) -> list:
        """A8 知识零点击召回（默认关闭）。

        只在未显式选库的轮生效；召回范围 = 已授权库（`access_gate.authorised_ids`），
        未授权库永不检索；授权记录缺席/损坏/异常 = 空集合（失败关闭）。检索失败
        降级为空（只保留 pending），不中断本轮。关闭时零行为差。
        """
        if not self._auto_recall or self._knowledge_retriever is None:
            return []
        ids = self._authorised_library_ids()
        if not ids:
            return []
        query = str((event.payload or {}).get("content") or "").strip()
        if not query:
            return []
        try:
            hits = self._knowledge_retriever.retrieve(
                query, k=self._auto_recall_k, library_ids=list(ids))
            out = list(hits or [])
            logger.debug("知识零点击召回：库={} 命中={} 条", sorted(ids), len(out))
            return out
        except Exception as exc:  # noqa: BLE001 — 召回失败降级（对话不中断）
            logger.warning("知识零点击召回失败（降级为不注入）：{}", exc)
            return []

    def _authorised_library_ids(self) -> tuple[str, ...]:
        """已授权库 id 集合（门禁缺席 = 空集合——零点击召回必须显式授权）。"""
        gate = self._access_gate
        if gate is None:
            return ()
        reader = getattr(gate, "authorised_ids", None)
        if not callable(reader):
            return ()
        try:
            return tuple(sorted(str(item) for item in reader() or ()))
        except Exception as exc:  # noqa: BLE001 — 门禁故障 = 不召回（失败关闭）
            logger.warning("知识零点击召回读取授权集合失败（按无授权处理）：{}", exc)
            return ()

    def _generation_plan(self, library_id: str | None):
        """逐库生成方案查询（失败 = None，按无方案处理，不中断本轮）。"""
        source = self._generation_plan_source
        if source is None:
            return None
        try:
            return source(library_id)
        except Exception as exc:  # noqa: BLE001 — 方案查询失败按无方案
            logger.warning("知识库生成方案查询失败（按全局默认）：{}", exc)
            return None

    @staticmethod
    def _limit_knowledge(chunks: list, plan) -> list:
        """知识 chunk 按 `max_context_chars` 限流（非知识条目不受限）。"""
        limit = int(getattr(plan, "max_context_chars", 0) or 0) if plan else 0
        if limit <= 0:
            return chunks
        used = 0
        out: list = []
        for chunk in chunks:
            metadata = getattr(chunk, "metadata", {}) or {}
            if str(metadata.get("source") or "") == "knowledge":
                length = len(str(getattr(chunk, "content", "") or ""))
                if used + length > limit:
                    continue
                used += length
            out.append(chunk)
        return out

    def _render_tools(self) -> list:
        """辐条③：白名单工具 schema（builder 填充 ctx.tools）。

        与辐条①②同款降级口径：渲染失败 → 空工具面 + app 日志，对话不中断。
        无 tools_source 恒空。
        """
        source = self._tools_source
        if source is None:
            return []
        try:
            return list(source.render_schemas() or [])
        except Exception as exc:  # noqa: BLE001 — 渲染失败面不设限（降级不停机）
            logger.warning("工具 schema 渲染失败，降级为空工具面（对话不中断）：{}", exc)
            return []
