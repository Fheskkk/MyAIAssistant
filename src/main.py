"""assistant 入口 ——装配各模块并启动事件循环。

辐条②接线——ContextBuilder 注入 pending 资料源与知识检索器（只在显式选库的轮检索）；
手动触发入口 `main --refine-now` 只跑灵魂演化并写会话快照。
辐条③接线 + 工具执行边界装配——ToolExecutor
注入 Kernel（工具环）与 ContextBuilder（schema 注入面）；`import src.tools.builtin`
即完成内置工具注册（@tool 描述与实现同文件）。IntentionView 启动重放重建
并注入 Kernel，工具往返落账后 rebuild 刷新视图。
双常驻循环装配——Clock（时钟感官：五个独立驱动循环）
与 Kernel 共用信箱，03:33 旁路直调灵魂演化管道（soul_refiner 只注入 Clock）；
停机哨兵——核心位异常退出时原地重建，感官任务退场或异常即全员收尾；
事件/对话原文/知识运行时统一使用 PostgreSQL。
日记感官接线——DiaryAdapter 监视
data/diary/（Syncthing 目标）mtime 变化（只登记不解析不产事件），回调只把
变更日记登记到检索索引队列（灵魂演化由时钟按 diary_versions 账本的 soul
消费者每小时幂等消费）；第四常驻任务进停机哨兵。
web 接口层接线——
感官构造与渲染注册时机在装配期（kernel.renderer_registry 渠道 → 消费者，
构造后立即注册，先于任何感官启动）；生命周期进停机哨兵（serve 任务异常/退场
全员收尾）。默认关闭、环境变量显式开启（ASSISTANT_ENABLE_WEB=1 → web 感官
FastAPI+WS，端口 ASSISTANT_WEB_PORT，监听 host ASSISTANT_WEB_HOST，缺省
127.0.0.1，局域网真机验证显式设 0.0.0.0；凭证只经环境变量注入，密钥永不入库）。
依赖缺失/未启用 = 零装配零导入，基础对话环不受影响（HTTP/WS 面仅在启用时
导入 fastapi/uvicorn）。
知识面接线——
KnowledgeBase(PG 集合面) 与事件/对话原文共用 PostgreSQL 结构化权威；
辐条②检索器直接用 PgKnowledgeRetriever（待注入资料由 ContextBuilder 的
pending_source 另路注入）；web
感官构造注入 kb（/knowledge/files 资料面与临时件转长期的知识面）；file_search 按需注册随大文件
入库经 storage/extension 装配槽触发（tools 导入时冲账挂起请求）。
会话快照接线——
03:33 旁路与 --refine-now 手动档同为唯一合法物化点，灵魂演化完成后顺带
write_snapshot（共享 ReplayScanner 收集恢复态，写失败不连坐管道）；
kernel.recover 升格"快照水合 + since 增量重放"（无快照时回退全量重放）。
单时间线接线——
kernel 只维护一份折叠上下文与一把回合锁，web 侧所有输入（含语音、图片、
主动消息与确认流）都写同一条全局时间线；知识库不再有会话临时作用域或清理钩子。
摄取层三层防线落地——
①监督分级：常驻任务改工厂形态进 _supervise，kernel/clock/diary 位死亡原地
重建（同一信箱对象重传工厂、recover 随 run() 重跑、重建计数 ≤3 超限全员
停机），感官（web serve）死亡全员收尾（现状语义）；
②启动回灌：spool 非空 → 先于任何常驻任务经事件写入口正常 append 回灌
（重复事件被 events 表对 event_id 与 content_hash 的唯一约束拒绝，append 抛
DuplicateEventError，回灌记日志后跳过），回灌成功留操作日志
（条数），spool 源文件不自动删（append-only 纪律延伸，运维确认后手动清理）；
③降级 ack：adapters 入站降级分支（归 adapters），本实现只负责把 spool
交回主日志。
轮内护栏接线——injection_guard
检测器（build_injection_guard；角色缺席/配置坏 = 降级缺席 + 日志，护栏不破
对话主路）与确认流模板（ConfirmFlow()——config_change 占位、dangerous_op 接通
高危操作执行器）注入 Kernel（guard/confirm_flow
双缝，轮内护栏必经的装配面）。
统一意图模型接线：IntentionView 只重放 intention_* 事件，启动重建后注入
Kernel（工具往返后刷新，fired 只按 intention_ref 消费）与 Clock（心跳扫描，
reminder 只声明 intention_ref）。intention 工具族经 tool-append 模式落账，
year/month create 与任何 cancel 经确认流 dangerous_op 场景，未确认零落账。
定时 LLM 任务与"安排"（intention）彻底分离（006-scheduled-task-decouple）：
ScheduledTaskView 只重放 scheduled_task_* 事件，与 IntentionView 并列独立
的第二份投影，同样注入 Kernel/Clock，物化缓存各自互不混写；创建/取消走
scheduled_task_create/cancel 工具，不再经 intention_create 的 exec_mode=llm。
speech.local.yaml 首启播种接线——
_seed_speech_local（_seed_soul_defaults 约定同型：只补缺永不覆盖、copy2 零
插值、OSError 降级日志照常启动）在语音装配前执行；speech 装载（tts/asr 客户端
构造）同步提前到装配期无条件执行（播种先行于装载，首启即播种即装载的是生成
物），经直通参传入 _wire_multichannel_sensory——web 未开启时客户端闲置无害。
形象模块装配——_load_companion_config
（companion.yaml 叠 local 覆盖层，装载优先级约定；enabled:false/缺席/配置坏 →
None = 全部跳过零接线）装配期装载，enabled 才向 web 适配器注入（companion_config
属性 setter——落流钩子接线复判幂等 + descriptor/帧数据面）。kernel 零 import
companion（装配根 main → companion 的导入方向；落流钩子经 kernel 通用后
处理注册面挂渠道无关回复落账路径，闭包由适配器持有）。
provider 管理桥装配——ProviderAdminBridge
（llm/provider_admin；真实路径 = 覆盖层根下的 models.local.yaml，tracked 取代码
目录 configs/models.yaml；真实 http_get transport = httpx 同步封装 (status, body)
元组形态、传输异常直抛）构造**先于 LLM 栈**：角色客户端装载经 _pa_role_config
兜底（loader 优先 → 桥 merged_document 合并视图重试，ASSISTANT_MODELS_YAML
指名文件除外——启动绿）；桥经 _wire_multichannel_sensory 注入 web 适配器
（provider_admin= 鸭子面 → /config/providers|roles 端点族 + GET /config
providers 键）；热载双缝（client_factory/reload_hook）经 pa_cells 槽位闭包
在装配完成后解引用——角色客户端原子换入（kernel 私有 llm 位 / 公开
task_llm·guard 缝 / soul_refiner 私有位）+ PUT /config 内存覆盖重放（覆盖面优先
于 overlay，用户临时覆盖不随面板改绑静默丢失）；known_roles = main 实际装配
角色集（_PA_ASSEMBLED_ROLES）；桥构造异常降级 None
（管理端点族 503 声明式缺席，启动绿——MCP 桥同型装配缺席容忍）。
对话原文库接线——_build_recall_runtime 在 embedding 与存储
配置就绪后装配 store → indexer → retriever → service，并把服务绑给 conversation_search /
conversation_read 工具；两个工具名随 _dialogue_tool_whitelist 进入主对话执行器白名单。
索引追平由 clock 的原文索引同步驱动调用 indexer.sync（clock.recall_sync 注入，独立
循环、工作线程执行、非阻塞不重入），
embedding 热载经 pa_cells["recall_indexer"] 同步换入；/recall/status 经 web 适配器的
conversation_index_source 出可选键。装配失败只降级（工具返回未接入文案、状态键缺席），
不阻断启动与对话主链路。`main --reindex-conversations` 手动全量重建索引。
红线：import 本模块不得有副作用、不得启动任何循环。

装配（调用铁律：main 是唯一认识全部模块的装配根）：
    日志双 sink → .env 自举（存在才装载，setdefault 不覆盖真环境）→ soul
      首启播种（configs/soul.example → data/soul，只补缺永不覆盖）
    → models.yaml 装载（接缝，见 llm/providers.py 模块 docstring）
    → PgEventStore(data/)（唯一事件权威）→ PG 知识存储 + KnowledgeBase
      + PgKnowledgeRetriever（PG 知识域）
    → SoulRenderer(data/soul)（辐条①真灵魂；soul/*.md 缺失 = 渲染空降级）
    → ToolExecutor(writer)（工具边界：白名单/8K 截断/tool_result 落盘）
    → IntentionView(data/intention.json) + ScheduledTaskView(data/scheduled_tasks.json)
      （启动重放重建两份独立投影）
    → 信箱 asyncio.Queue → ContextBuilder(渲染器, executor, 知识检索器)
    → Kernel(信箱消费者, tools=executor, intention_view=…, scheduled_task_view=…) +
      Clock(信箱声明者, intention_view=…, scheduled_task_view=…, soul_refiner=…)
      常驻任务 + 停机哨兵（_supervise）；ASSISTANT_ENABLE_WEB=1 时另起 web 感官。

装配面按单元模块导入后取属性（main → 任意单元是允许的导入方向）。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import shutil
import threading
import sys
from pathlib import Path

from loguru import logger

from src.adapters import clock as clock_unit
from src.adapters import diary as diary_unit
from src.common import config_io, config_lifecycle, config_sources, config_version, paths, runtime_lock
from src.common import runtime_secrets as _runtime_secrets
from src.common.logging import setup_logging
from src.kernel import compressor as compressor_unit # 第六角色（装配根按单元模块导入）
from src.kernel import context as context_unit
from src.kernel import guardrails as kernel_guardrails_unit
from src.kernel import kernel as kernel_unit
from src.kernel import proactive_ring as proactive_ring_unit # A8 主动消息回流源
from src.kernel import replay as replay_unit
from src.llm import embedding_status as embedding_status_unit # embedding 状态声明（模型标签）
from src.llm import health as llm_health
from src.llm import providers as llm_providers
from src import knowledge as knowledge_unit
from src.proactive import config as proactive_config_unit # 主动性编排（出厂关闭）
from src.proactive import orchestrator as proactive_orchestrator_unit
from src.projections import intention_view as intention_view_unit
from src.projections import scheduled_task_view as scheduled_task_view_unit
from src.llm import rerank as llm_rerank_unit # 标准 Rerank 端点客户端（专用重排模型）
from src.retrieval import config as retrieval_config_unit # 共享检索配置（重排/embedding 键）
from src.retrieval import rerank as retrieval_rerank_unit # 重排器（协议精排）
from src.soul import render as soul_render_unit
from src.storage import spool as spool_unit
from src.storage.errors import DuplicateEventError
from src.storage import state_store as state_store_unit
from src.storage import extension as extension_unit
from src.tools import builtin as tools_builtin # noqa: F401 — import 即注册内置工具
from src.tools import gallery_tools as tools_gallery # 图库备注工具（import 即注册；仅主对话直调）
from src.tools import mcp_bridge as tools_mcp_bridge # MCP 通用桥
from src.tools import notes_tools as tools_notes # AI 文档区（笔记）工具（import 即注册）
from src.tools import registry as tools_registry

# 运行时路径经 src/common/paths 单点解析（显式环境变量 > 缺省位置；dev 身份缺省
# 为 data/、仓库根 .env、configs/）。导入期只做
# 纯路径算术（零写盘）；测试身份（ASSISTANT_PROFILE=test）下解析落到仓库真实运行时位置
# 即 RuntimePathError。tests/conftest.py 目前不设测试身份，导入本模块仍按 dev 缺省解析到
# 仓库真实位置：测试里用到 _DATA_ROOT、_ENV_FILE、_LOCAL_CONFIG_DIR 这三个常量（测试缝）
# 时，必须自己 monkeypatch 到 tmp_path。
_DATA_ROOT = paths.data_root()  # 事件根（缺省 data/）
# LLM 渠道健康状态落 <数据根>/state/llm_channel_health.json；装配根显式配置，
# 测试/独立脚本未配置 = 纯进程内（不写真实 data/）。
llm_health.configure(_DATA_ROOT)
_REPO_ROOT = paths.REPO_ROOT  # 仓库根
_ENV_FILE = paths.env_file()  # .env 自举唯一路径源（缺省 仓库根 .env）
_LOCAL_CONFIG_DIR = paths.local_config_dir()  # 管理桥覆盖层写面根（缺省 configs/）
_SOUL_TEMPLATE_DIR = paths.TRACKED_CONFIG_DIR / "soul.example"  # 灵魂首启播种模板（随代码发布）

# 核心位原地重建上限：重建计数 ≤3，超限全员停机；初始实例不计入重建数
# （初始 + 3 次重建 = 4 实例，第 4 个实例再崩即全员停机）。
_CORE_REBUILD_LIMIT = 3

# 语音客户端参数哨兵：装配根直通 vs _wire_multichannel_sensory 内部
# 自建的判别面——None 是合法的降级产物（配置缺席），不能当「未传递」用
_SPEECH_UNSET = object()

# provider 管理桥角色域：known_roles = main 实际装配角色集；vision（第七角色，
# 图片转写）缺席/悬空降级 None 不炸启动——task_runner 同款
_PA_ASSEMBLED_ROLES = frozenset(
    {"chat", "soul_refine", "soul_review", "task_runner", "injection_guard",
     "compress", "vision",
     # 用途配置面板角色：embedding/rerank 可写绑定（热载经
     # _sync_retrieval_enhancers 换入向量库/重排客户端）
     "embedding", "rerank"})
# 热载重扫角色序（chat 首位——PUT /config 内存覆盖重放的主绑定）
_PA_RELOAD_ROLES = (
    "chat", "soul_refine", "soul_review", "task_runner", "injection_guard",
    "compress", "vision")
# 缺席即换入 None 的角色（声明语义：缺席 = 降级缺席，热载不保留旧端——live≠restart 防线）
_PA_NONE_SWAP_ROLES = ("injection_guard", "vision")
# 角色缺省回退（显式回退表唯一面 = llm.providers.ROLE_FALLBACKS，
# 此处为同一对象的别名——灵魂/任务环/压缩缺省回退 chat；chat 与
# injection_guard 无回退——guard 角色缺席 = None 降级放行）
_PA_ROLE_FALLBACKS = llm_providers.ROLE_FALLBACKS


def _load_dotenv() -> None:
    """.env 自举（开源快速开始口径）：仓库根 .env 存在则逐行注入 os.environ，
    setdefault 语义——真环境变量优先，.env 只是便利层不是必需层（全新克隆
    没有 .env 也能跑，密钥经 shell export 注入同样合法）。

    最小解析（KEY=VALUE，# 注释与空行跳过，值两侧成对引号剥除）——不引
    python-dotenv 依赖；.env 永不入库（gitignore + pre-commit 门禁双防）。
    """
    for name, value in _read_dotenv().items():
        os.environ.setdefault(name, value)


def _read_dotenv() -> dict[str, str]:
    """.env 只读解析（_load_dotenv 与启动期版本预检共用；零写、不改 os.environ）。"""
    env_path = _ENV_FILE
    out: dict[str, str] = {}
    if not env_path.is_file():
        return out
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if name and name not in out:
            out[name] = value
    return out


def _preflight_config_versions(environ=None) -> list[Path]:
    """启动期配置版本预检（先于锁文件/日志 sink/.env 注入/任何 init 写盘）：
    按各装载器**实际选择**（src/common/config_sources：ASSISTANT_*_YAML 指名文件、
    家族目录变量、覆盖层根）+ 两个管理桥的读面（<覆盖层根>/models|speech.local.yaml
    与代码目录 tracked），逐个现存文件校验 config_version——未来版本/非法版本即
    ConfigVersionError 拒绝启动（不静默降级到 tracked 渠道）。environ 缺省 =
    进程环境 ⊕ .env（setdefault 语义，与 _load_dotenv 注入后的选择一致）。
    缺席文件/YAML 损坏不在此拦截（交给装载器按各自契约降级或报错）。"""
    if environ is None:
        environ = {**_read_dotenv(), **os.environ}
    files: list[Path] = []
    for src in config_sources.resolve_all(environ).values():
        files.extend(p for _layer, p in src.consumed())
    for name in ("models", "speech"):
        files.extend(p for p in (Path(_LOCAL_CONFIG_DIR) / f"{name}.local.yaml",
                                 paths.TRACKED_CONFIG_DIR / f"{name}.yaml") if p.is_file())
    import yaml  # 装配期依赖（pyproject 声明）

    checked: list[Path] = []
    for path in dict.fromkeys(files):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue  # 坏档交给装载器（按各自契约降级或报错）
        config_version.ensure_supported(raw, path)
        checked.append(path)
    return checked


def _seed_soul_defaults() -> None:
    """灵魂首启播种：从 configs/soul.example 为 data/soul/ 逐文件补缺（identity.md/
    values.md/relationship.md 三个 .md：身份/价值观/关于用户——文件本身即填写引导）。

    只补缺、永不覆盖（soul 文件是用户撰写 + AI 夜间提炼的演化体）：
    - 逐文件判定：目标已存在（含空文件、目录、符号链接）一律不碰；只创建缺席项
      ——部分初始化/升级新增模板文件时补齐缺席项，已有文件逐字节不动；
    - 独占创建（O_EXCL 语义）：与并发启动/用户同时写入竞态时不覆盖对方；
    - soul 路径被普通文件占据、目录不可写等 OSError → 降级日志照常启动
      （灵魂缺失 = 渲染空降级，与 SoulRenderer 口径一致）。
    """
    soul_dir = _DATA_ROOT / "soul"
    try:
        created = config_lifecycle.seed_soul(soul_dir, _SOUL_TEMPLATE_DIR)
    except OSError as exc:  # 含 soul 路径被普通文件占据（NotADirectoryError）
        logger.warning("soul 首启播种跳过（照常启动）：{!r}", exc)
        return
    if created:
        logger.info(
            "soul 首启播种：{} → {}（补缺 {} 个占位模板，按需改写）",
            _SOUL_TEMPLATE_DIR, soul_dir, len(created),
        )


def _ensure_names_at_startup() -> None:
    """首次启动只创建默认名称记录；已有记录（包括损坏记录）不被改写。"""
    from src.brand.names import ensure_names_record

    try:
        names, created = ensure_names_record(_DATA_ROOT)
        if created:
            logger.info("名称记录已创建：ai_name={!r} user_name={!r}", names.ai_name, names.user_name)
    except Exception:
        logger.exception("名称记录初始化失败，按现有读取降级继续启动")


_RUNTIME_LOCK_FD: int | None = None  # 生产身份常驻进程持有的数据根锁（进程退出自动释放）


def _acquire_runtime_lock(environ=None) -> int | None:
    """生产身份：取数据根咨询锁（src/common/runtime_lock），被占 → 拒绝启动
    （另一实例在跑或不可变快照进行中）。dev/test 身份不取锁、不建锁文件。"""
    global _RUNTIME_LOCK_FD
    if paths.profile(environ) != "prod" or _RUNTIME_LOCK_FD is not None:
        return _RUNTIME_LOCK_FD
    _RUNTIME_LOCK_FD = runtime_lock.acquire(_DATA_ROOT)
    return _RUNTIME_LOCK_FD


def _check_runtime_profile() -> None:
    """启动期身份/路径校验（prod 四路径显式绝对、数据根身份标记相符）。
    以装配根实际使用的数据根/.env 为准（测试缝 monkeypatch 后同样生效）。"""
    resolved = paths.resolve()
    actual = paths.RuntimePaths(
        profile=resolved.profile,
        data_root=Path(_DATA_ROOT),
        log_dir=resolved.log_dir,
        local_config_dir=Path(_LOCAL_CONFIG_DIR),
        env_file=Path(_ENV_FILE),
        explicit=resolved.explicit,
        runtime_dir=resolved.runtime_dir,
    )
    paths.assert_valid(actual)


def _warn_config_not_writable() -> None:
    """启动时明确提示管理面写盘故障；不阻断只读查询与既有聊天能力。"""
    try:
        from src.common import config_lifecycle as cl
        rp = paths.RuntimePaths(
            profile=paths.profile(),
            data_root=Path(_DATA_ROOT),
            log_dir=paths.log_dir(),
            local_config_dir=Path(_LOCAL_CONFIG_DIR),
            env_file=Path(_ENV_FILE),
        )
        problems = cl.check_writable_paths(rp)
    except Exception as exc:  # noqa: BLE001 — 体检本身不得阻止启动
        logger.warning("配置写入健康检查跳过：{}", exc.__class__.__name__)
        return
    for label, reason in problems:
        logger.warning(
            "管理面配置不可持久化：{}：{}。请以实际服务用户检查 secrets/覆盖层目录"
            "所有权、只读文件系统和原子替换挂载；.env 可保持只读", label, reason)


def _seed_speech_local(configs_dir: str | Path | None = None) -> None:
    """speech.local.yaml 首启播种（只补缺、永不覆盖、一次性便利）。

    目标 = 实际配置覆盖层根下的 speech.local.yaml；缺席时从随代码发布的
    tracked configs/speech.local.yaml.example 逐字节拷贝生成（copy2 零模板
    插值——模板即最终形态），用户设 DASHSCOPE_API_KEY 环境变量或解开注释即
    启用语音。只读发布树因此只提供模板，不承担写入。

    - ① 目标已存在（含目标是目录的病态）→ 整轮跳过（不做类型纠正，用户改动神圣）；
    - ② example 模板缺席 → 静默跳过（CI 干净环境/异常部署不炸不产）；
    - ③ 逐字节拷贝（保留模板权限位与时间戳，零模板插值——不注入本机信息；
       落盘经 config_io 原子独占创建，copy2 语义保持）；
    - ④ 任一 OSError（目录不可写等）→ 捕获 + 降级日志 + 照常启动（语音本就是
      降级哲学：播种失败不炸装配，与「配置缺席 = 降级」同向）；
    - ⑤ 播种成功 → 日志（源 → 目标 + 启用提示）。

    configs_dir 为注入缝（路径经可注入参数，不硬编码绝对路径，
    装配级测试经此注入）；缺省回落与 load_speech_config 同源的根解析——环境变量
    ASSISTANT_CONFIG_DIR → cwd 相对 configs/。包锚定默认根不播种：写面只认显式
    落点（环境变量/cwd 相对），测试进程 cwd 游走时对真实仓库 configs/ 零写面
    （生产入口 `python -m src.main` 在仓库根运行，其 cwd 相对根即真实 configs 根，
    首启播种照常生效）。
    """
    target_name = "speech.local.yaml"
    example_name = "speech.local.yaml.example"
    # 模板始终从随代码发布的 tracked configs 读取；configs_dir 仅决定写入目标。
    example = paths.TRACKED_CONFIG_DIR / example_name
    if configs_dir is not None:
        root: Path | None = Path(configs_dir)
    else:
        root = None
        value = os.environ.get(config_sources.CONFIG_DIR_VAR)
        if value and Path(value).is_dir():
            root = Path(value)
        if root is None:
            cwd_configs = Path("configs")
            if cwd_configs.is_dir():
                root = cwd_configs
        if root is None:
            return  # 包锚定默认根不播种（写面只认显式落点，见 docstring）
    target = root / target_name
    if target.exists():
        logger.debug(
            "speech.local.yaml 已存在，首启播种跳过（只补缺、永不覆盖）：{}", target
        )
        return
    if not example.is_file():
        return
    try:
        # 落盘经 config_io 原子面（独占创建——竞态下对方先建同样不覆盖；
        # 模板权限位/时间戳随拷，copy2 约定语义保持）
        if not config_io.atomic_write_bytes(
            target, example.read_bytes(), example.stat().st_mode & 0o7777,
            exclusive=True,
        ):
            return
        shutil.copystat(example, target)
    except OSError as exc:
        logger.warning(
            "speech.local.yaml 首启播种失败（跳过，照常启动——语音本就是降级哲学）：{!r}",
            exc,
        )
        return
    logger.info(
        "speech.local.yaml 首启播种：{} → {}（全注释模板，git 永不触碰；"
        "设 DASHSCOPE_API_KEY 环境变量并解开注释即启用语音）", example, target,
    )


def _reconcile_embedding_space(service, client) -> dict:
    """启动对账的后台线程体：对账失败不炸线程（只告警，下次启动重试）。"""
    try:
        return service.reconcile_configured(client)
    except Exception as exc:  # noqa: BLE001 — 对账失败 = 本次不对账（下次启动重试）
        logger.warning("向量空间启动对账失败（下次启动重试）：{!r}", exc)
        return {"action": "skipped", "error": exc.__class__.__name__}


def _build_knowledge_retriever(*, reranker=None, embedding_client=None,
                               embedder_factory=None, events=None,
                               embedder_enabled=None):
    """PG 知识域检索器装配：启动期唯一的检索器，工具与管理面共用同一实例。

    `knowledge_chunks` + `knowledge_chunk_vectors`（单逻辑 collection，`library_id`
    过滤，逐库检索方案）；向量空间管理（`embedding_admin`）与精排开关随它挂载。
    `embedder_enabled`（可选 (provider, model) → bool）是热载启停闸：停用时向量
    store / embedder 解析与缓存命中前都拒绝（不发请求）。装配失败 = 启动失败关闭。
    """
    try:
        from src.knowledge.config import load_global_plan, load_library_plans
        from src.knowledge.documents import PGKnowledgeStore
        from src.knowledge.retrieve_pg import PgKnowledgeRetriever
        from src.storage import config as storage_config
        from src.storage.pg_embedding_spaces import (
            EmbeddingSpaceService,
            read_rerank_enabled,
        )
        from src.storage.pg_vector_store import PgVectorStore, VectorSpace

        resolved = storage_config.resolve_storage_config()
        dsn, schema = resolved.dsn, resolved.schema
        store = PGKnowledgeStore(dsn, schema=schema, events=events)
        service = EmbeddingSpaceService(
            dsn, schema=schema, knowledge_store=store,
            embedder=embedding_client, embedder_factory=embedder_factory,
            embedder_enabled=embedder_enabled,
        )
        if embedding_client is not None:
            # 启动对账（后台线程）：embedding 模型是配置托管（改绑 = 改配置 + 重启），
            # 默认向量空间身份与配置模型不符 → 清空旧向量、登记切换作业全量重嵌。
            # 放线程里：维度探测是一次真实请求，不拖慢启动；期间向量腿降级 BM25。
            threading.Thread(
                target=_reconcile_embedding_space, args=(service, embedding_client),
                daemon=True, name="embedding-space-reconcile").start()
        vector_store = None
        can_embed = embedding_client is not None or embedder_factory is not None
        if can_embed:
            active = service.active_space()
            if active is not None:
                try:
                    vector_store = service.vector_store(active["space_id"])
                except Exception as exc:  # noqa: BLE001 — 模型不可用降级 BM25
                    logger.warning(
                        "active 向量空间 {} 的 embedder 不可用，向量腿降级：{!r}",
                        active["space_id"], exc,
                    )
            elif embedding_client is not None:
                try:
                    probe = embedding_client.embed(["dim_probe"])
                    dimensions = len(probe[0]) if probe else 0
                    if dimensions <= 0:
                        raise ValueError("embedding 探针返回空向量")
                    space = VectorSpace(
                        provider=str(getattr(embedding_client, "provider", "") or "unknown"),
                        model=str(getattr(embedding_client, "model", "") or "unknown"),
                        dimensions=dimensions,
                    )
                    vector_store = PgVectorStore(
                        dsn, schema=schema, space=space, embedder=embedding_client)
                except Exception as exc:  # noqa: BLE001 — 向量面缺席降级
                    logger.warning("pgvector 空间装配失败，PG 检索降级 BM25：{!r}", exc)
        knowledge = PgKnowledgeRetriever(
            store, vector_store, embedding_client, reranker=reranker,
            plans=load_library_plans(), plan_provider=load_library_plans,
            global_plan_provider=load_global_plan,
            vector_store_provider=service.recall_store if can_embed else None,
            # 向量空间暂停闸：已暂停时启动补嵌 / 上传钩子 / 逐库重建都不发请求
            embedding_pause_gate=service.active_pause,
            # 启停闸：补嵌批次间复查，在途停用即停手不再发请求
            embedder_enabled=embedder_enabled,
            # 逐库 embedding：检索/补嵌按库的有效向量空间分组；暂停按空间判断
            space_resolver=(getattr(service, "effective_space", None)
                            if can_embed else None),
            vector_store_for_space=(getattr(service, "store_for_space", None)
                                    if can_embed else None),
            space_pause_gate=(getattr(service, "pause", None)
                              if can_embed else None),
            rerank_enabled=(
                (lambda: read_rerank_enabled(dsn, schema)) if can_embed or reranker else None
            ),
        )
        service.rerank_status_fn = knowledge.retrieval_status
        knowledge.embedding_admin = service
        try:
            report = knowledge.reindex()
            logger.info("PG 知识向量索引就绪：{}", report)
        except Exception as exc:  # noqa: BLE001 — 补嵌失败不阻断 BM25 检索
            logger.warning("PG 知识向量增量补嵌失败（BM25 继续可用）：{!r}", exc)
        return knowledge
    except Exception as exc:  # noqa: BLE001 — PG 不可用 = 启动失败关闭
        from src.storage import config as storage_config

        detail = storage_config.redact_dsn(str(exc))[:300]
        logger.error("PG 检索装配失败（启动失败关闭）：{}", detail)
        raise RuntimeError(f"PG 检索装配失败（启动失败关闭）：{detail}") from exc


_UNAUTHORISED_LIBRARY_TEXT = "（该知识库未授权 AI 访问；需要时请用户在「知识库」页打开授权。）"
_NO_KNOWLEDGE_HIT_TEXT = "（没有检索到相关知识。）"
_NO_SUCH_DOCUMENT_TEXT = "（没有找到这份资料。）"

# knowledge_libraries 工具的输出预算（接口契约：目录总长 ≤800 字符）。
# 超出按「文档数多 → 更新时间新」截断，并注明剩余库数；说明为空显示「（未填写）」。
LIBRARY_CATALOG_BUDGET_CHARS = 800
_UNFILLED_DESCRIPTION = "（未填写）"
_LIBRARY_TYPE_LABELS = {"text": "文本", "image": "图片", "mixed": "混合"}
_EMPTY_LIBRARY_CATALOG_TEXT = (
    "（没有开启 AI 访问的知识库；需要时请用户在「知识库」页打开 AI 访问。）")


def _build_ingest_library_registry(data_root, cfg=None):
    """摄取库登记表：调度器、授权目录与读取闸共用的唯一 `LibraryRegistry` 实例。

    definitions 取自 `knowledge.ingest` 白名单与 `knowledge.libraries` 名称，并按目录
    事实裁剪：摄取根已配置时，目录还不存在的白名单条目（"配置了但尚未创建"）不进登记
    表；没有配置摄取根时不裁剪。

    首次启动的授权播种（`LibraryAccess.ensure()`）把库目录整体写成已授权，库目录是
    配置方案 ∪ 登记表 ∪ `diary` ∪ PG 永久库。精确规则：目录还不存在的白名单库不被播种
    （PG 里已有永久文档的库照常播种）——它既不进登记表，
    `_build_library_access` 的 plans 来源也丢掉它的
    `knowledge.libraries` 方案（id 属于某个白名单目录定义、而登记表不认识它）；目录之后
    出现时由 `LibraryReconciler.sync()` 定义该库，库目录随之列出它，按新库处理：默认
    未授权，用户在「知识库」页显式打开后才可读。只有方案、不对应任何白名单目录的逻辑库
    照常列出并播种。

    `_amain` 只构造这一份，同一个实例交给 `_build_ingest_scheduler(registry=...)`（对账
    器与索引器共用）、授权目录 `LibraryCatalog` 与读取闸 `LibraryReadGate`：对账后的
    新库（嵌套子库、同级库）、改名与退役，授权列表和读取闸立刻看得见，不会各持一份
    启动时的快照。派生状态文件是 `<data_root>/knowledge/library_registry_state.json`。
    `cfg` 缺省现读 `knowledge.ingest` 配置。
    """
    cfg = knowledge_unit.load_ingest_config() if cfg is None else cfg
    definitions = knowledge_unit.build_library_definitions(cfg.whitelist, cfg.libraries)
    ingest_root = _resolve_ingest_root(cfg)
    if ingest_root:
        definitions = {
            library_id: row
            for library_id, row in definitions.items()
            if (Path(ingest_root) / row["path"]).is_dir()
        }
    return knowledge_unit.LibraryRegistry(data_root, definitions=definitions)


async def _warm_library_registry(registry) -> None:
    """启动期在工作线程里读一遍登记表。

    首次 `libraries()` 会按 T0 全量重放事件流（线性于事件数，大库数秒）。读取闸在每次
    read_file/list_files 调用里读登记表，而这两个同步工具由 ToolExecutor 直接在事件
    循环里执行：不预热的话，每次启动后的第一次调用要在循环里重放整个事件流，期间所有
    会话的流式输出与 WebSocket 心跳都停住。预热失败只告警：登记表仍是未加载态，首次真实
    读取时再试，读取闸读不到登记表时失败关闭（零摄取库子树）。
    """
    try:
        await asyncio.to_thread(registry.libraries)
    except Exception as exc:  # noqa: BLE001 — 预热是优化，失败不阻断启动
        logger.warning("库登记表预热失败（首次读取时再试；读取闸失败关闭）：{!r}", exc)


def _build_library_access(data_root, library_registry, knowledge_store):
    """库级 AI 访问授权装配：目录并集 + 授权记录读写面。

    `library_registry`：摄取库登记表（见 `_build_ingest_library_registry`；与摄取调度器、
    读取闸共用同一个实例）。`knowledge_store`：知识检索器持有
    的 PGKnowledgeStore（`knowledge_retriever.knowledge_store`），用于取
    `permanent_library_ids()`。三个来源都按 LibraryCatalog 的鸭子面装配。

    plans 来源是 `load_library_plans()` 去掉一类条目：id 属于某个白名单目录定义
    （`knowledge.ingest` 白名单 + `knowledge.libraries` 名称）、而登记表不认识它——即目录
    还不存在、被 `_build_ingest_library_registry` 裁掉的库。它自己的
    `knowledge.libraries` 方案不能让它溜进库目录而被首次启动播种成已授权；目录之后出现、
    对账登记后，它经登记表列出，默认未授权。其余方案照常处理：目录在的库（登记表
    认识它，方案仍给展示名）、只有方案而不对应任何白名单目录的逻辑库。每次调用现读配置
    与登记表（配置热改、对账结果即时生效）。
    """
    from src.knowledge.access import LibraryAccess, LibraryCatalog
    from src.knowledge.config import load_library_plans

    def plans():
        cfg = knowledge_unit.load_ingest_config()
        directory_ids = knowledge_unit.build_library_definitions(cfg.whitelist, cfg.libraries)
        known = library_registry.libraries()
        return {
            library_id: plan for library_id, plan in load_library_plans().items()
            if library_id not in directory_ids or library_id in known
        }

    catalog = LibraryCatalog(
        plans=plans,
        registry=library_registry.libraries,
        pg_library_ids=knowledge_store.permanent_library_ids,
    )
    return LibraryAccess(data_root, catalog)


# 授权初始化（ensure）暂时失败后的进程内重试退避：前三次 30/60/120 秒，之后每 300 秒一次。
_LIBRARY_ACCESS_RETRY_DELAYS_S = (30.0, 60.0, 120.0)
_LIBRARY_ACCESS_RETRY_STEADY_S = 300.0


def _library_access_ensure_should_retry(status) -> bool:
    """启动期 `ensure()` 的结果是否值得进程内重试。

    暂时失败（库目录来源读取失败、域锁争用，或 `ensure()` 本身抛了异常——`status` 为
    None）要重试：不重试的话实例会一直停在"尚未初始化"，授权为空，知识检索无结果、夜间
    灵魂演化跳过日记，直到下次重启。记录不可读或形状不合法（`unavailable`）要用户处理
    文件，重试没有意义；`created`/`exists` 已完成。
    """
    from src.knowledge.access import ENSURE_RETRYABLE

    if status is None:
        return True
    return status.get("status") in ENSURE_RETRYABLE


async def _retry_library_access_ensure(access, *, delays=_LIBRARY_ACCESS_RETRY_DELAYS_S,
                                       steady=_LIBRARY_ACCESS_RETRY_STEADY_S,
                                       sleep=asyncio.sleep) -> dict | None:
    """启动期授权初始化暂时失败后的进程内重试，直到完成或记录需要人工处理。

    `ensure()` 幂等（域锁内复查，记录已存在时一字不改），重试只是再调一次。每次都放进
    工作线程：它要读库目录来源（PG 查询、登记表重放），域锁争用时还会 `time.sleep` 退避，
    不能占着事件循环。结果：
    - `created`/`exists`：完成，返回状态；
    - `unavailable`（记录损坏或形状不合法）：要用户处理文件，`ensure()` 已记过错误，
      停止重试并返回状态；
    - 其余暂时失败：`ensure()` 自己已记一条日志，按退避继续；`ensure()` 抛了异常则由
      这里补一条警告，同样继续。
    任务随停机被取消：`CancelledError` 在 `sleep`/`to_thread` 的等待点上抛出，原样传播。
    `sleep` 是测试缝。
    """
    attempt = 0
    while True:
        delay = delays[attempt] if attempt < len(delays) else steady
        attempt += 1
        await sleep(delay)
        try:
            status = await asyncio.to_thread(access.ensure)
        except Exception as exc:  # noqa: BLE001 — 单次异常不终止重试
            logger.warning("知识库授权初始化重试：ensure() 抛出异常（稍后再试）：{!r}", exc)
            continue
        if status.get("status") in ("created", "exists"):
            logger.info("知识库授权初始化重试完成（第 {} 次）：{}", attempt, status)
            return status
        if not _library_access_ensure_should_retry(status):
            return status


@contextlib.asynccontextmanager
async def _library_access_retry(access, init_status):
    """启动期授权初始化重试任务的生命周期：需要重试时起任务，退出（含停机取消/异常）时
    取消并等它收尾，不留遗留任务。`init_status` 是启动期 `ensure()` 的返回值
    （抛了异常则为 None）；用 `async with` 包住监督循环，任务与服务同生命周期。
    """
    task = None
    if _library_access_ensure_should_retry(init_status):
        task = asyncio.create_task(
            _retry_library_access_ensure(access), name="library_access_ensure")
    try:
        yield task
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _knowledge_search_backend(retriever, access):
    """`knowledge_search` 工具后端：只在已授权库内检索，命中带库/文档定位文本。

    `access`（LibraryAccess 鸭子面，必填）：
    - 显式 ``library_id`` 未授权 → 直接返回说明文案，不调用检索器；
    - 未指定 ``library_id`` → 只在已授权库集合内检索；已授权集合为空 → 直接
      返回无结果文案，不调用检索器（绝不退化为全库检索）。
    命中头行使用真实 doc_id/seq（取自 metadata，可直接交给 knowledge_read 续读）。
    """

    def _run(query: str, k: int = 5, library_id: str | None = None) -> str:
        if library_id:
            if not access.is_authorised(library_id):
                return _UNAUTHORISED_LIBRARY_TEXT
            library_ids = [library_id]
        else:
            library_ids = sorted(access.authorised_ids())
            if not library_ids:
                return _NO_KNOWLEDGE_HIT_TEXT

        hits = list(retriever.retrieve(query, k=k, library_ids=library_ids) or [])
        if not hits:
            return _NO_KNOWLEDGE_HIT_TEXT
        blocks = []
        for index, chunk in enumerate(hits, start=1):
            metadata = getattr(chunk, "metadata", {}) or {}
            library = str(metadata.get("library_id") or "").strip() or "未分库"
            filename = str(metadata.get("filename") or metadata.get("doc_id") or "未命名资料")
            doc_id = str(metadata.get("doc_id") or "")
            seq = metadata.get("seq", metadata.get("chunk_index"))
            location = f"{doc_id}#{seq}" if doc_id and seq is not None else (doc_id or "")
            blocks.append(
                f"[{index}] 库={library} · 文件={filename} · 位置={location}\n"
                f"{getattr(chunk, 'content', '')}")
        return "\n\n".join(blocks)

    return _run


def _knowledge_read_backend(store, access):
    """`knowledge_read` 工具后端：按 doc_id/seq 续读已授权库当前版本的相邻切块。

    `store`（PGKnowledgeStore 鸭子面：``get``/``read_window``）缺席或失败时
    返回可解释降级文案；只读 ``scope='permanent'``、ready、已授权库的文档。
    """

    def _run(doc_id: str, seq, direction: str = "around", count: int = 3) -> str:
        if store is None:
            return "（知识续读未接入：当前无法查询知识库；请基于已知信息回答，不要编造。）"
        if direction not in ("before", "after", "around"):
            return "（参数错误：direction 必须是 before/after/around 之一。）"
        try:
            seq_int = int(seq)
            count_int = int(count)
        except (TypeError, ValueError):
            return "（参数错误：seq 和 count 必须是整数。）"
        if not (1 <= count_int <= 8):
            return "（参数错误：count 必须在 1 到 8 之间。）"
        try:
            # read_window 本身只认 scope='permanent' 且 status='ready' 的文档
            # （SQL 层过滤，比 get() 更严格）；这里先取一次只为拿 library_id
            # 做授权判定。
            detail = store.get(str(doc_id))
        except Exception as exc:  # noqa: BLE001 — 查询失败 = 可解释降级
            logger.warning("knowledge_read 文档定位失败（降级说明）：{!r}", exc)
            return f"（知识续读失败：{exc.__class__.__name__}；请勿编造检索结果。）"
        if detail is None or detail.get("status") != "ready":
            return _NO_SUCH_DOCUMENT_TEXT
        library_id = str(detail.get("library_id") or "").strip()
        if not access.is_authorised(library_id):
            return _UNAUTHORISED_LIBRARY_TEXT
        try:
            window = store.read_window(str(doc_id), seq_int, direction=direction, count=count_int)
        except Exception as exc:  # noqa: BLE001 — 查询失败 = 可解释降级
            logger.warning("knowledge_read 窗口读取失败（降级说明）：{!r}", exc)
            return f"（知识续读失败：{exc.__class__.__name__}；请勿编造检索结果。）"
        if window is None:
            # get() 认得这份文档但 read_window 拒绝（非 permanent/非当前版本范围）：
            # 同样按"没有找到这份资料"说明，不编造窗口。
            return _NO_SUCH_DOCUMENT_TEXT
        return _render_knowledge_window(window)

    return _run


def _knowledge_status_backend(diary_service, access):
    """`knowledge_status` 工具后端：日记阅读进度，日记库已授权 AI 访问时才可见。

    进度文本里的日期与已读/未读计数本身就是日记库的内容面，所以与 knowledge_search/
    knowledge_read 同一口径：``access.is_authorised("diary")`` 为
    False、抛异常、或根本没有 ``access`` 对象，一律返回同一句未授权说明，不去读日记
    列表，也不给日期与计数（失败关闭）。授权每次调用时现查，重新授权或撤销立即生效，
    不在装配时快照。
    """
    from src.knowledge.reading_status import build_diary_status, render_status

    def _run() -> str:
        try:
            authorised = access is not None and bool(access.is_authorised("diary"))
        except Exception as exc:  # noqa: BLE001 — 授权查询异常按未授权处理（失败关闭）
            logger.warning("knowledge_status 授权查询异常（按未授权处理）：{!r}", exc)
            authorised = False
        if not authorised:
            return _UNAUTHORISED_LIBRARY_TEXT
        return render_status(build_diary_status(diary_service))

    return _run


def _knowledge_libraries_backend(library_service):
    """`knowledge_libraries` 工具后端：只读列出 AI 访问已开启的库。

    `library_service`（``LibraryService`` 鸭子面：``list_libraries``）缺席时返回可解释
    降级文案。授权口径不在这里重写：``list_libraries`` 的 ``ai_access`` 来自
    ``LibraryAccess``（唯一权威），本后端只做「只留 true」的过滤与排版；读取失败不
    编造库名与说明。目录本身不进 system 段，只在模型调用本工具时返回。
    """

    def _run() -> str:
        if library_service is None:
            return (
                "（知识库目录未接入：当前无法列出知识库；请基于已知信息回答，"
                "不要编造库名与说明。）")
        try:
            body = library_service.list_libraries(include_index=True)
        except Exception as exc:  # noqa: BLE001 — 目录读取失败 = 可解释降级
            logger.warning("knowledge_libraries 目录读取失败（降级说明）：{!r}", exc)
            return f"（知识库目录读取失败：{exc.__class__.__name__}；请勿编造库名与说明。）"
        rows = [
            _library_catalog_row(row)
            for row in (body.get("libraries") or [])
            if row.get("ai_access") is True
        ]
        return _render_library_catalog(rows)

    return _run


def _library_catalog_row(row: dict) -> dict:
    """库行 → 目录工具字段（doc_count 取索引聚合的 ready 文档数）。"""
    index = row.get("index") if isinstance(row.get("index"), dict) else {}
    try:
        doc_count = int(index.get("documents") or 0)
    except (TypeError, ValueError):
        doc_count = 0
    return {
        "library_id": str(row.get("library_id") or ""),
        "name": str(row.get("name") or row.get("library_id") or ""),
        "description": str(row.get("description") or ""),
        "type": str(row.get("type") or "text"),
        "doc_count": doc_count,
        "updated_at": row.get("updated_at"),
    }


def _render_library_catalog(rows, *, budget: int = LIBRARY_CATALOG_BUDGET_CHARS) -> str:
    """知识库目录输出（≤budget 字符；超出按文档数/更新时间截断并注明剩余数量）。

    排序（接口契约）：文档数多的在前；文档数相同按最近更新在前；两者都相同保持
    服务层原有顺序（稳定排序）。没有已授权库时只回一句空结果——不列未授权库的名字、
    数量或存在性。
    """
    items = sorted(
        rows, key=lambda row: str(row.get("updated_at") or ""), reverse=True)
    items = sorted(items, key=lambda row: -int(row.get("doc_count") or 0))
    total = len(items)
    if not total:
        return _EMPTY_LIBRARY_CATALOG_TEXT
    header = f"知识库目录（仅 AI 访问已开启的库，共 {total} 个）："
    lines = [header]
    used = len(header)
    shown = 0
    for row in items:
        remaining = total - shown - 1
        reserve = len(f"\n（还有 {remaining} 个未显示）") if remaining else 0
        block = _library_catalog_block(row)
        if used + 1 + len(block) + reserve > budget:
            break
        lines.append(block)
        used += 1 + len(block)
        shown += 1
    if shown < total:
        note = f"（还有 {total - shown} 个未显示）"
        if shown == 0:
            # 单条就超出预算（说明极长）：裁到还能放下提示；仍保留库标识与名称开头。
            # 拼接后总长 = used + 1 + (room + 1) + 1 + len(note)（"…" 占 1 字）。
            room = budget - used - len(note) - 3
            if room >= 16:
                lines.append(_library_catalog_block(items[0])[:room] + "…")
        lines.append(note)
    return "\n".join(lines)


def _library_catalog_block(row: dict) -> str:
    """一个库的两行输出：定位行（标识/名称/类型/文档数/更新）+ 说明行。"""
    library_id = str(row.get("library_id") or "")
    name = str(row.get("name") or library_id)
    type_label = _LIBRARY_TYPE_LABELS.get(str(row.get("type") or "text"), "文本")
    doc_count = int(row.get("doc_count") or 0)
    updated = _library_updated_text(row.get("updated_at"))
    description = str(row.get("description") or "").strip() or _UNFILLED_DESCRIPTION
    return (
        f"- 库={library_id} · 名称={name} · 类型={type_label} · 文档={doc_count} · "
        f"更新={updated}\n  说明：{description}"
    )


def _library_updated_text(value) -> str:
    """更新时间只给日期（ISO 串取前 10 位）；没有记录时写「未知」。"""
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 else (text or "未知")


def _render_knowledge_window(window: dict) -> str:
    """knowledge_read 的输出格式：头行 + 续读提示 + 逐段正文（≤6000 字裁切）。"""
    chunks = window.get("chunks") or []
    total = int(window.get("chunk_count") or 0)
    if chunks:
        first_seq, last_seq = chunks[0]["seq"], chunks[-1]["seq"]
        head = (
            f"库={window.get('library_id')} · 文件={window.get('filename')} · "
            f"第 {first_seq + 1}–{last_seq + 1} 段，共 {total} 段"
        )
    else:
        head = f"库={window.get('library_id')} · 文件={window.get('filename')} · 共 {total} 段（窗口内无相邻段）"
    lines = [head]
    if window.get("has_more_before"):
        lines.append("前面还有内容。")
    if window.get("has_more_after"):
        lines.append("后面还有内容。")
    body_limit = 6000
    used = 0
    shown_last = None
    for chunk in chunks:
        piece = f"[{window.get('doc_id')}#{chunk['seq']}]\n{chunk['text']}"
        if used + len(piece) > body_limit and shown_last is not None:
            lines.append(f"（已达单次字数上限，只显示到第 {shown_last + 1} 段）")
            break
        lines.append(piece)
        used += len(piece)
        shown_last = chunk["seq"]
    return "\n\n".join(lines)


def _capability_status_source(embedding_client, retriever, embedding_source=None):
    """声明面：embedding 当前绑定的模型与检索链（声明与探测结果分离；
    本面不触发网络探测）。embedding_source（可选零参可调用）在场时每次读活
    客户端槽位（热载停用后立即报 unconfigured，不读启动期旧对象）。向量空间
    与重嵌状态走 /knowledge/embeddings/* 管理面。"""
    def _status() -> dict:
        client = embedding_source() if callable(embedding_source) else embedding_client
        label = embedding_status_unit.embedding_model_label(client)
        out = {"embedding": {"model": label}}
        status = getattr(retriever, "retrieval_status", None)
        out["retrieval"] = status() if callable(status) else None
        return out
    return _status


def _rerank_availability(retriever) -> dict:
    """重排用途的可用性视图（GET /config/roles 的加法字段数据源）——与
    /config/rerank、/config/capabilities 同源（检索器状态），不另做探测。"""
    status_fn = getattr(retriever, "retrieval_status", None)
    try:
        status = status_fn() if callable(status_fn) else {}
    except Exception:  # noqa: BLE001 — 状态读失败 = 未知（不炸查询面）
        status = {}
    status = status if isinstance(status, dict) else {}
    return {
        "state": status.get("rerank"),
        "model": status.get("rerank_model"),
        "protocol": status.get("rerank_protocol"),
        "reason": status.get("rerank_reason"),
        "error": status.get("rerank_error"),
        "retry_at": status.get("rerank_retry_at"),
    }


def _roles_availability(pa) -> dict:
    """各绑定角色的启停可用性摘要（GET /config/roles availability.roles 数据源）。

    只报绑定解析结果与停用原因（state ∈ enabled / disabled，reason 点名停用的
    渠道或模型）；不探测网络、不展开密钥（只看合并视图的 provider/model 与
    enabled 字段）。桥缺席/读取失败 = 空表（不炸查询面）。"""
    if pa is None:
        return {}
    try:
        doc = pa.merged_document()
    except Exception as exc:  # noqa: BLE001 — 状态读失败不炸查询面
        logger.debug("角色可用性读取失败（降级空表）：{!r}", exc)
        return {}
    raw_roles = doc.get("roles") if isinstance(doc.get("roles"), dict) else {}
    providers = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    default_provider = doc.get("default_provider")
    try:
        llm_providers.validate_enabled_document(doc)
        config_error = None
    except Exception as exc:  # noqa: BLE001 — 与 setup-status 同口径：非法 enabled 标不可用
        config_error = str(exc) or exc.__class__.__name__
    out: dict = {}
    for role, ref in raw_roles.items():
        # 与 view_roles 同口径：只认字符串键值（非标量坏条目跳过）
        if not isinstance(role, str) or not isinstance(ref, str):
            continue
        text = ref.strip()
        if not text:
            continue
        head, sep, rest = text.partition("/")
        if sep:
            if not rest:
                continue
            provider, model = head, rest
        elif default_provider is not None:
            provider, model = str(default_provider), text
        elif len(providers) == 1:
            provider, model = next(iter(providers)), text
        else:
            continue
        reason = llm_providers.disabled_binding_reason(doc, provider, model)
        if provider not in providers:
            reason = f"绑定的渠道 {provider} 不存在（或已影删）"
        elif not isinstance(providers.get(provider), dict):
            reason = f"渠道 {provider} 配置非法（必须是映射）"
        elif config_error is not None:
            reason = f"模型配置非法：{config_error}"
        entry = {
            "state": "disabled" if reason else "enabled",
            "provider": provider,
            "model": model,
        }
        if reason:
            entry["reason"] = reason
        out[str(role)] = entry
    return out


def _role_availability(retriever, pa=None) -> dict:
    """GET /config/roles 的 availability 加法字段：rerank 实时状态 + 各角色启停摘要。"""
    return {
        "rerank": _rerank_availability(retriever),
        "roles": _roles_availability(pa),
    }


def _setup_status_source(pa=None):
    """配置就绪状态零参数据源（GET /config/setup-status 与 /chat 前置判定）。

    优先读 provider 管理桥的合并视图（与热载/设置页写入同源）；桥缺席或读失败
    时回落运行时装载口径。任何异常都收敛为「缺配置」状态，绝不让读取状态本身
    把只读端点打挂。"""
    from src.llm import setup as llm_setup_unit

    def _source() -> dict:
        doc = None
        if pa is not None:
            try:
                doc = pa.merged_document()
            except Exception as exc:  # noqa: BLE001 — 桥视图失败 = 回落装载口径
                logger.warning("配置状态读取桥视图失败（回落配置文件）：{!r}", exc)
                doc = None
        try:
            return llm_setup_unit.build_setup_status(doc=doc)
        except Exception as exc:  # noqa: BLE001 — 状态面故障不伪装成就绪
            logger.warning("配置状态计算失败（按未就绪返回）：{!r}", exc)
            return {
                "schema_version": llm_setup_unit.SCHEMA_VERSION,
                "ready": False,
                "summary": "暂时无法读取配置状态",
                "missing": [],
                "required_missing": [],
                "items": [],
                "config": {"source": "unavailable", "providers": [], "roles": {}},
            }

    return _source


def _quality_sources(retriever, embedding_client, pa=None, embedding_source=None):
    """管理面数据源集合（能力声明、向量空间与重排），装配根一次构造；
    retriever 即知识检索器，向量空间与重排端点取它挂载的 embedding_admin；
    pa（provider 管理桥，可选）用于角色启停可用性摘要；embedding_source（可选）
    读活 embedding 客户端槽位。"""
    sources = {
        "capability_status_source": _capability_status_source(
            embedding_client, retriever, embedding_source),
        # 用途配置的可用性（rerank 实时状态：off/unconfigured/cooldown…；roles 启停摘要）
        "role_availability_source": lambda: _role_availability(retriever, pa),
    }
    # 知识检索器挂载的向量空间生命周期/构建作业/精排设置数据源；
    # 检索器缺 embedding_admin → 端点 503 声明式缺席。
    admin = getattr(retriever, "embedding_admin", None)
    if admin is not None:
        # 向量模型配置托管后只剩状态/作业/重试/检测：构建与切换由启动对账
        # （reconcile_configured）驱动，归档随之失去手动面。
        sources.update({
            "embedding_spaces_source": admin.list_spaces,
            "embedding_job_source": admin.job,
            "embedding_retry_source": admin.retry,
            "embedding_probe_source": admin.probe,
            "rerank_status_source": admin.get_rerank,
            "rerank_update_source": admin.set_rerank,
        })
    return sources


def _soul_paragraph_source(soul_operations):
    """敏感治理要的灵魂段落视图：只给文件、坐标（start/end/text_hash）、血缘与来源引用，
    不含段落正文。soul_operations 缺席 = None（治理按「灵魂不可查」记为不确定）。"""
    if soul_operations is None:
        return None

    def _paragraphs():
        from src.soul import operations as soul_operations_unit

        for file in soul_operations_unit.committed_view(soul_operations.root)["files"]:
            for paragraph in file["paragraphs"]:
                yield {
                    "file": file["file"], "target": paragraph["target"],
                    "lineage": paragraph["lineage"], "added_refs": paragraph["added_refs"],
                    "inherited_refs": paragraph["inherited_refs"],
                }
    return _paragraphs


def _sensitive_sources(storage_settings, refinement_runtime):
    """敏感来源治理控制面 + 受管理资产盘点（装配根一次构造）。

    控制面只定位与登记，不执行任何破坏性动作。PG 定位器构造失败只降级：服务照常在场，
    PG 侧的定位记为不确定（locator_unavailable），不阻断启动。"""
    from src.storage import pg_source_locator, sensitive_sources

    try:
        locator = pg_source_locator.PgSourceLocator(
            storage_settings.dsn, schema=storage_settings.schema)
    except Exception as exc:  # noqa: BLE001 — 降级：路由仍可用，PG 侧定位记为不确定
        logger.warning("敏感治理 PG 定位器装配失败（PG 侧定位记为不确定）：{}", type(exc).__name__)
        locator = None
    service = sensitive_sources.SensitiveGovernance(
        _DATA_ROOT, locator=locator,
        soul_paragraphs=_soul_paragraph_source(
            getattr(refinement_runtime, "soul_operations", None)))
    return service, (lambda: sensitive_sources.managed_assets(_DATA_ROOT))


# -------------------------------------------------  检索增强装配（embedding + 精排）

def _build_embedding_client(pa=None):
    """embedding 角色客户端装配：roles.embedding 绑定 →
    EmbeddingClient（单一工厂）。首次安装允许缺席：未绑定/悬空/密钥缺失 =
    降级 None（知识库与记忆检索退回关键词腿并在状态里标注），服务照常启动。
    不回落 chat（ROLE_FALLBACKS["embedding"] = None）。"""
    try:
        config = _pa_role_config("embedding", fallback_role=None, pa=pa)
    except config_version.ConfigVersionError:
        raise  # 版本拒绝不是可降级的配置故障
    except llm_providers.UnknownRoleError:
        logger.warning(
            "embedding 角色未配置（知识库/记忆检索降级为关键词检索）："
            "models.yaml roles.embedding 未绑定")
        return None
    except Exception as exc:  # noqa: BLE001 — 配置故障 = 降级 None（首次安装合法状态）
        logger.warning(
            "embedding 角色装配失败（知识库/记忆检索降级为关键词检索）：{}",
            str(exc)[:300])
        return None
    try:
        client = llm_providers.make_client(config, "embedding")  # 单一工厂（→ EmbeddingClient）
    except config_version.ConfigVersionError:
        raise
    except Exception as exc:  # noqa: BLE001 — 客户端构造故障同样降级（不拦启动）
        logger.warning("embedding 客户端构造失败（向量检索降级）：{}", str(exc)[:300])
        return None
    client.batch_size = retrieval_config_unit.load_retrieval_config().embedding_batch_size
    logger.info("embedding 角色已装配（model={}）", config.model)
    return client


def _build_chat_client(pa=None):
    """对话模型客户端装配（首次安装允许空配置）。

    缺 roles.chat / 渠道悬空 / 密钥未填 = 返回未配置占位客户端并记日志：
    服务与状态接口照常启动，`POST /chat` 在入站前返回 503
    `model_not_configured`；用户在设置里补好配置后经热载换入真实客户端。
    ConfigVersionError（未来/非法配置版本）仍拒绝启动——那不是「还没配」。
    """
    try:
        client = _pa_build_role_client("chat", pa=pa)
    except config_version.ConfigVersionError:
        raise
    except Exception as exc:  # noqa: BLE001 — 缺模型 = 声明式降级（不是配置损坏）
        reason = str(exc)[:300]
        logger.warning(
            "对话模型未配置（服务照常启动，聊天接口返回 503 model_not_configured）：{}",
            reason)
        return llm_providers.unconfigured_client("chat", reason)
    logger.info("对话模型已装配（model={}）", getattr(client, "model", ""))
    return client


def _build_role_client_or_placeholder(role: str, *, pa=None):
    """可缺角色客户端：配置缺失/密钥未填 = 未配置占位（热载后换入真实客户端）。

    ConfigVersionError 仍上抛（未来/非法配置版本不是「还没配」）。"""
    try:
        return _pa_build_role_client(role, pa=pa)
    except config_version.ConfigVersionError:
        raise
    except Exception as exc:  # noqa: BLE001 — 缺模型 = 声明式降级
        reason = str(exc)[:300]
        logger.warning("{} 角色未配置（降级为占位客户端）：{}", role, reason)
        return llm_providers.unconfigured_client(role, reason)


def _build_library_generation_client(role: str, *, pa=None, cache: dict | None = None):
    """知识库逐库生成角色客户端：role 为空/chat、角色缺席或装配失败 → None（回落
    chat）；绑定渠道/模型被停用 → 未配置占位（调用报错），不回落 chat。cache 在场按
    role 缓存（热载统一清空，启用/停用/改绑即时生效）。"""
    role = str(role or "").strip()
    if role in ("", "chat"):
        return None
    if cache is not None and cache.get(role) is not None:
        return cache[role]
    try:
        built = _pa_build_role_client(role, pa=pa)
    except llm_providers.ModelDisabledError as exc:
        logger.warning("知识库生成角色 {} 绑定已停用（不回退 chat）：{}", role, exc)
        built = llm_providers.unconfigured_client(role, str(exc))
    except Exception as exc:  # noqa: BLE001 — 角色缺席/装配失败 = 回落 chat
        logger.warning("知识库生成角色 {} 装配失败，回落 chat：{!r}", role, exc)
        built = None
    if cache is not None:
        cache[role] = built
    return built


def _build_soul_client_for_service(pa=None):
    """服务常驻路径的灵魂提炼客户端：缺对话模型时用占位客户端降级。

    夜间演化由时钟统一捕获异常（位点/账本下轮补齐），所以这里不需要让整台
    服务因「还没配模型」而起不来；手动 `--refine-now` 仍走 `_build_soul_client`
    的严格面（维护动作失败要人看见）。
    """
    return _build_role_client_or_placeholder("soul_refine", pa=pa)


def _build_embedder_factory(pa=None):
    """向量空间构建的按渠道/模型 embedder 工厂：ref = provider/model 经合并配置
    视图解析（与用途配置同源绑定语义）。桥缺席/解析失败 = None（该模型按
    embedder_unavailable 拒绝构建，不炸请求）。维度由模型自身探测（见
    EmbeddingSpaceService.start_build）。"""
    if pa is None:
        return None
    warned: set[tuple[str, str]] = set()
    warned_guard = threading.Lock()

    def _factory(provider: str, model: str, dimensions=None):
        del dimensions  # 维度随模型固定：客户端自身观测，不接受外部剪裁
        try:
            config = _pa_config_from_ref(
                pa.merged_document(), f"{provider}/{model}", role="embedding")
            return llm_providers.make_client(config, "embedding")
        except Exception as exc:  # noqa: BLE001 — 构建面按模型不可用降级
            key = (str(provider), str(model))
            with warned_guard:
                first = key not in warned
                warned.add(key)
            if first:
                logger.warning("向量空间 embedder 解析失败（{}/{}）：{!r}", provider, model, exc)
            else:
                logger.debug("向量空间 embedder 解析失败（{}/{}）：{!r}", provider, model, exc)
            return None

    return _factory


def _embedding_allowed_probe(pa=None):
    """向量空间/知识检索调用 embedding 的启停闸：按当前合并视图判断 provider/model
    是否允许调用（enabled 非法或绑定停用 → False，失败关闭；不展开密钥、不发请求）。
    pa 缺席 = None（不设闸，沿用构造注入，测试/无管理桥场景）。"""
    if pa is None:
        return None

    def _allowed(provider: str, model: str) -> bool:
        try:
            doc = pa.merged_document()
            llm_providers.validate_enabled_document(doc)
        except Exception as exc:  # noqa: BLE001 — 配置读失败/非法值 = 拒绝调用
            logger.debug("embedding 启停闸判定失败（按不可用）：{!r}", exc)
            return False
        return llm_providers.disabled_binding_reason(doc, provider, model) is None

    return _allowed


def _rerank_model_category(pa, ref: str) -> str | None:
    """模型库分类（模型库是用户数据，桥缺席 = None 不校验）。

    「重排」分类是设置页用途绑定的唯一事实源（写面同样据此拒绝聊天/向量模型）；
    直编 YAML 时装配面据此判定，不符 = 不做重排（不回退聊天模型）。"""
    if pa is None or not ref:
        return None
    try:
        for row in pa.view_models():
            if str(row.get("ref") or "") == ref:
                return str(row.get("category") or "")
    except Exception as exc:  # noqa: BLE001 — 模型库读失败 = 不校验（装配不因此失败）
        logger.warning("重排模型分类读取失败（跳过类别校验）：{!r}", exc)
    return None


def _rerank_binding(pa=None, doc: dict | None = None):
    """重排客户端装配 → (client | None, reason, model, protocol)。

    reason（状态面透出，不回退任何别的模型）：
      None                    已装配
      "disabled"              memory.yaml retrieval.rerank=false（用户关闭）
      "unbound"               roles.rerank 未绑定 / 配置坏
      "wrong_category"        绑定模型在模型库不是「重排」类
      "protocol_unconfigured" 协议既没配置、注册表也没登记该模型
      "client_invalid"        协议/路径/鉴权配置非法（构造拒绝）
    数据来源：memory.yaml（开关/协议/路径/鉴权/超时）+ models.yaml（roles.rerank）。
    doc（热载面）在场 = 按合并视图解析绑定。"""
    cfg = retrieval_config_unit.load_retrieval_config()
    if not cfg.rerank:
        logger.info("重排在 memory.yaml 关闭（retrieval.rerank: false）——融合序直出")
        return None, "disabled", None, None
    try:
        if doc is not None:
            config = _pa_config_from_doc(doc, "rerank", None)
        else:
            config = _pa_role_config("rerank", fallback_role=None, pa=pa)
    except llm_providers.ModelDisabledError as exc:
        logger.info("重排绑定已停用（不做重排，不回退其他模型）：{}", exc)
        return None, "model_disabled", exc.model, None
    except config_version.ConfigVersionError:
        raise
    except Exception as exc:  # noqa: BLE001 — 角色缺席/配置坏 = 重排未配置（不回退）
        logger.info("重排未配置（roles.rerank 未绑定或配置坏）——不做重排：{!r}", exc)
        return None, "unbound", None, None
    ref = f"{config.provider}/{config.model}"
    category = _rerank_model_category(pa, ref)
    if category is not None and category != "重排":
        logger.warning(
            "重排绑定模型 {} 在模型库分类为「{}」而非「重排」——不做重排"
            "（聊天/向量模型永远不是重排模型，不回退）", ref, category or "未分类")
        return None, "wrong_category", config.model, None
    protocol, origin = llm_rerank_unit.resolve_protocol(cfg.rerank_protocol, config.model)
    if not protocol:
        logger.info(
            "重排协议未配置（memory.yaml retrieval.rerank_protocol 为空，注册表也未登记模型 "
            "{} 的重排协议）——不做重排", config.model)
        return None, "protocol_unconfigured", config.model, None
    try:
        client = llm_rerank_unit.RerankClient(
            config, protocol=protocol, path=cfg.rerank_path or None,
            auth=cfg.rerank_auth, auth_header=cfg.rerank_auth_header or None,
            timeout=cfg.rerank_timeout)
    except Exception as exc:  # noqa: BLE001 — 协议/路径/鉴权非法 = 未配置（不猜）
        logger.warning("重排客户端构造失败（按未配置处理）：{!r}", exc)
        return None, "client_invalid", config.model, protocol
    logger.info("重排已装配：{}（协议 {}，来源 {}，路径 {}）",
                ref, protocol, origin, client.path)
    return client, None, config.model, protocol


def _build_reranker(pa=None):
    """重排器装配：Reranker 恒构造（客户端可热换入），参数取 memory.yaml。"""
    cfg = retrieval_config_unit.load_retrieval_config()
    client, reason, model, _protocol = _rerank_binding(pa)
    return retrieval_rerank_unit.Reranker(
        client, candidates=cfg.rerank_candidates,
        oversample=cfg.rerank_oversample, timeout=cfg.rerank_timeout,
        reason=reason, bound_model=model)


def _sync_retrieval_enhancers(cells: dict) -> None:
    """provider 热载的检索增强换入换出（speech 热载先例同构）：
    重排客户端按合并视图重建换入（None = 换出 → 状态报未配置原因）；embedding 客户端
    重建后换入对话原文索引器、知识向量空间管理面、知识检索器与日记索引器（停用 = None：
    不再向上游发请求，状态面读活状态报告不可用）。每次热载清空逐库生成角色客户端缓存。
    任何故障 = 保留旧端 + warning（重启自愈）。"""
    pa = cells.get("bridge")
    if pa is None:
        return
    doc = pa.merged_document()
    generation_cache = cells.get("library_generation_cache")
    if isinstance(generation_cache, dict):
        generation_cache.clear()  # 逐库 generation.role 停用/启用/改绑即时生效
    reranker = cells.get("reranker")
    if reranker is not None:
        try:
            client, reason, model, _protocol = _rerank_binding(pa, doc=doc)
            reranker.client = client
            reranker.reason = reason
            reranker.bound_model = model
            reranker.reset_cooldown()  # 改对配置即可立刻恢复（不用等冷却到点）
        except Exception as exc:  # noqa: BLE001 — 热载失败保留旧端
            logger.warning("重排热载失败，保留旧客户端：{!r}", exc)
    try:
        client = _build_embedding_client(pa)
        old = cells.get("embedding")
        if getattr(client, "model", None) != getattr(old, "model", None) or (client is None) != (old is None):
            cells["embedding"] = client
            _swap_recall_embedder(cells, client) # 对话原文索引随同换入（自带降级，换入失败只告警）
            _sync_knowledge_embedding(cells, client)
    except Exception as exc:  # noqa: BLE001 — 热载失败保留旧端
        logger.warning("embedding 热载失败，保留旧客户端：{!r}", exc)


def _sync_knowledge_embedding(cells: dict, client) -> None:
    """embedding 热载同步（停用/启用/换模型）：清向量空间管理面的按空间 store 缓存
    （停用后旧 embedder 不复用）、更新知识检索器与日记索引器引用；None = 停用。
    任一失败只告警（保留旧端，重启自愈）。"""
    retriever = cells.get("knowledge_retriever")
    admin = getattr(retriever, "embedding_admin", None)
    if admin is not None and callable(getattr(admin, "set_embedder", None)):
        try:
            admin.set_embedder(client)
        except Exception as exc:  # noqa: BLE001 — 热载失败保留旧端
            logger.warning("向量空间管理面 embedding 热载同步失败：{!r}", exc)
    if retriever is not None and callable(getattr(retriever, "set_embedder", None)):
        try:
            retriever.set_embedder(client)
        except Exception as exc:  # noqa: BLE001 — 热载失败保留旧端
            logger.warning("知识检索器 embedding 热载同步失败：{!r}", exc)
    diary_indexer = cells.get("diary_indexer")
    if diary_indexer is not None and callable(getattr(diary_indexer, "set_embedder", None)):
        try:
            diary_indexer.set_embedder(client)
        except Exception as exc:  # noqa: BLE001 — 热载失败保留旧端
            logger.warning("日记索引器 embedding 热载同步失败：{!r}", exc)


def _swap_recall_embedder(cells: dict, client) -> None:
    """embedding 热载时把新客户端同步给对话原文索引器。

    cells["recall_indexer"] 缺席（装配降级 / 手动档）= 无事；换入失败只告警并保留旧端。
    向量空间随模型变化：新空间由索引器后续同步补齐，补齐完成后才清理旧空间的向量。
    """
    indexer = cells.get("recall_indexer")
    if indexer is None:
        return
    try:
        indexer.set_embedder(client)
    except Exception as exc:  # noqa: BLE001 — 热载失败保留旧端
        logger.warning("对话原文索引 embedding 热载失败，保留旧客户端：{!r}", exc)


# -------------------------------------------------  对话原文库装配

def _dialogue_tool_whitelist() -> frozenset[str]:
    """主对话执行器白名单：接力控制动作 + 账本 + 回忆 + 知识 + 意图 + 只读文件 + 预算延期
    + 看图/看屏 + 形象表情/动作 + 生图。

    账本、conversation_search/read、knowledge_search/knowledge_read 是既有直调工具；
    A8 起意图五件（month/year create 与 cancel 在工具内部仍走确认流）、只读文件
    两件（授权闸不变）与预算延期（每轮最多一次 +4）也进主对话；看图（回看对话
    里出现过的图片）与看屏（请求桌面端截当前屏幕）在能力注册后可直接调用（条件
    注册：视觉能力或截屏链缺席时模型看不见）。形象表情/动作工具同理：当前激活
    形象带对应能力时才注册。生图工具在配置了生图渠道后注册；主对话模型自带生图
    （模型库输出含「图片」）时由执行器的动态隐藏缝对主对话隐藏，不调用工具。
    其余实际工具（写文件、联网搜索、MCP、claude_code、批量任务）仍由模型经
    dispatch_task 派发。工具名取自各工具模块的常量，装配根不重复书写；抽成函数
    是为了让「白名单含哪些工具」可被测试直接断言。
    """
    from src.tools import (
        accounting_tools,
        avatar_tools,
        imagegen,
        imagelook,
        notes_tools,
        recall_tools,
        screencap,
    )

    return frozenset({
        "dispatch_task", "resolve_delivery",
        *accounting_tools.ACCOUNTING_TOOL_NAMES,
        *recall_tools.RECALL_TOOL_NAMES,
        *tools_builtin.KNOWLEDGE_TOOL_NAMES,
        *tools_builtin.INTENTION_TOOL_NAMES,
        *tools_builtin.SCHEDULED_TASK_TOOL_NAMES,
        *tools_builtin.FILE_READ_TOOL_NAMES,
        *tools_builtin.BUDGET_TOOL_NAMES,
        # AI 文档区（笔记）：主对话可读可写（写是它自己的领域，用户只读）
        *notes_tools.NOTES_TOOL_NAMES,
        # 图库备注：主对话直调（列图只读 + 写备注；任务体白名单不含、任务执行器 blocked）
        *tools_gallery.GALLERY_TOOL_NAMES,
        # 看图/看屏：能力在场时注册进 REGISTRY，模型可直接调用
        imagelook.TOOL_NAME, screencap.TOOL_NAME,
        # 形象表情/动作：当前激活形象带对应能力时才注册，模型可直接调用
        *avatar_tools.TOOL_NAMES,
        # 生图：配置了生图渠道且主对话模型本身不带生图能力时可用（主模型自带
        # 生图时由 hidden_provider 隐藏，不调用工具）
        imagegen.TOOL_NAME,
    })


def _recall_heartbeat_sync(indexer):
    """时钟心跳用的索引同步：只尝试一次锁，被占用（例如另一进程正在 --reindex-conversations
    重建）就跳过本滴答，下个滴答再来。

    阻塞等锁会让工作线程一直挂在 PG advisory lock 上：后续滴答因不重入而全部跳过，服务停机时
    asyncio.run 还要等这个线程退出。
    """
    def sync() -> dict:
        return indexer.sync(blocking=False)

    return sync


# 知识回收站维护（到期清理 + 轻量对账）在时钟心跳里的节流间隔（滴答数；约 15 分钟 @45s）
TRASH_MAINTENANCE_EVERY_TICKS = 20


def _trash_maintenance_sync(trash_service, recall_indexer=None):
    """时钟心跳用的维护：对话原文索引追平 + 知识最近删除到期清理/对账（节流）。

    复用 clock 的既有周期驱动（工作线程执行、不重入）：首个滴答与之后每
    ``TRASH_MAINTENANCE_EVERY_TICKS`` 个滴答清理到期条目并跑一次只读对账；
    失败只告警，不影响原文索引同步与启动。`trash_service` 缺席时只做原文索引同步。
    """
    recall = _recall_heartbeat_sync(recall_indexer) if recall_indexer is not None else None
    state = {"ticks": 0}

    def sync() -> dict:
        result = recall() if recall is not None else {}
        if trash_service is not None:
            state["ticks"] += 1
            if (state["ticks"] == 1
                    or state["ticks"] % max(1, TRASH_MAINTENANCE_EVERY_TICKS) == 0):
                try:
                    purged = trash_service.purge_expired()
                    report = trash_service.reconcile()
                    if (purged or report.get("missing_files")
                            or report.get("orphan_files")
                            or report.get("unsafe_paths")):
                        logger.warning(
                            "知识回收站维护：清理到期 {} 条，缺失原件 {} 个，"
                            "孤儿文件 {} 个，非法路径 {} 个",
                            purged, len(report.get("missing_files") or []),
                            len(report.get("orphan_files") or []),
                            len(report.get("unsafe_paths") or []))
                except Exception as exc:  # noqa: BLE001 — 维护失败只告警，下轮重试
                    logger.warning("知识回收站维护失败（下轮重试）：{!r}", exc)
        return result

    return sync


def _build_recall_runtime(settings, embedding_client):
    """装配对话原文库：store → indexer(embedder) → retriever → service，并绑定回忆工具。

    返回 (service, indexer)。store 构造会幂等应用迁移 014；任何一步失败 = (None, None)
    + warning：回忆工具保持「未接入」降级文案，/recall/status 不出 conversation_index，
    时钟不挂后台同步，启动与对话主链路不受影响。bind 放在最后一步——服务完整可用才
    对工具开放。
    """
    try:
        from src.recall import indexer as recall_indexer_unit
        from src.recall import search as recall_search_unit
        from src.recall import service as recall_service_unit
        from src.recall import store as recall_store_unit
        from src.tools import recall_tools

        store = recall_store_unit.PgConversationStore(settings.dsn, schema=settings.schema)
        indexer = recall_indexer_unit.ConversationIndexer(store, embedder=embedding_client)
        retriever = recall_search_unit.ConversationRetriever(store, indexer)
        service = recall_service_unit.RecallService(store, indexer, retriever)
        recall_tools.bind(service=service)
    except Exception as exc:  # noqa: BLE001 — 原文库缺席只降级，不阻断启动
        from src.storage import config as storage_config

        logger.warning(
            "对话原文库装配失败（回忆工具降级为未接入，对话照常）：{}",
            storage_config.redact_dsn(str(exc))[:300])
        return None, None
    logger.info("对话原文库已装配（schema={}）", settings.schema)
    return service, indexer


def _build_intention_view(data_root: Path):
    """构造并重建唯一意图投影 data/intention.json，供 kernel 与 clock 共用。"""
    view = intention_view_unit.IntentionView(data_root / "intention.json")
    view.rebuild(data_root)
    return view


def _build_scheduled_task_view(data_root: Path):
    """构造并重建唯一定时任务投影 data/scheduled_tasks.json，供 kernel 与
    clock 共用（006-scheduled-task-decouple；与 IntentionView 并列独立，
    互不借用缓存文件）。"""
    view = scheduled_task_view_unit.ScheduledTaskView(data_root / "scheduled_tasks.json")
    view.rebuild(data_root)
    return view


def _build_soul_client(pa=None):
    """灵魂提炼客户端装配（soul_refine 角色，缺省回退 chat 角色）。
    pa（provider 管理桥）在场 = 合并兜底装载面（覆盖层部分档自洽化）；
    缺席（_refine_once 手动档/桥降级）= 只走装载器的分层配置。"""
    return _pa_build_role_client("soul_refine", pa=pa)


def _build_soul_review_client(pa=None):
    """灵魂高影响修改内部复核客户端（soul_review 角色，缺省回退 soul_refine）。"""
    return _pa_build_role_client("soul_review", pa=pa)


def _soul_review_client_or_none(pa=None):
    try:
        return _build_soul_review_client(pa)
    except llm_providers.ModelDisabledError as exc:
        # 绑定停用 = 显式配置：换入占位（复核调用失败），不回退 soul_refine 模型。
        logger.warning("灵魂复核角色绑定已停用（不回退 soul_refine 模型）：{}", exc)
        return llm_providers.unconfigured_client("soul_review", str(exc))
    except Exception as exc:  # noqa: BLE001 — 复核角色缺失降级 None（回退 soul_refine 客户端）
        logger.warning("灵魂复核角色装配失败（复核回退 soul_refine 客户端）：{!r}", exc)
        return None


def _build_task_runner_client(pa=None):
    """任务执行环客户端装配（task_runner 角色出厂默认便宜模型，
    缺席回退 chat 角色——resolve_role 同款口径）。绑定悬空/密钥缺失等配置
    故障不拦启动：降级 None → kernel 回落对话客户端（启动绿）。pa 在场
    时经桥合并视图兜底重试一次（部分档覆盖层自洽化），兜底亦败仍降级。"""
    try:
        config = llm_providers.resolve_role("task_runner")
    except config_version.ConfigVersionError:
        raise  # 版本拒绝不是可降级的配置故障
    except llm_providers.ModelDisabledError as exc:
        # 绑定被停用 = 显式配置：换入未配置占位（调用报错），不回退 chat 客户端。
        logger.warning("task_runner 绑定已停用（不回退对话模型）：{}", exc)
        return llm_providers.unconfigured_client("task_runner", str(exc))
    except Exception as first_error:  # noqa: BLE001 — 配置故障面不拦启动（降级回落 chat）
        config = None
        if pa is not None and not _explicit_models_selected():
            try:
                config = _pa_config_from_doc(
                    pa.merged_document(), "task_runner", "chat")
            except llm_providers.ModelDisabledError as exc:
                logger.warning("task_runner 绑定已停用（不回退对话模型）：{}", exc)
                return llm_providers.unconfigured_client("task_runner", str(exc))
            except Exception:  # noqa: BLE001 — 兜底亦败 = 真配置错误，降级
                config = None
        if config is None:
            logger.warning(
                "task_runner 角色装配失败（kernel 回落对话客户端，启动绿）：{!r}",
                first_error,
            )
            return None
    return llm_providers.make_client(config, "task_runner") #  单一工厂


def _load_provider_registry():
    """服务商注册表装配期读表（-6）：首次读包锚定
    configs/provider_registry.yaml 并进程内冻结（channel_capabilities 同款口径——
    此后工厂/能力判定恒用内存表，不做运行时热更新）。缺失/损坏/schema 非法 =
    error 日志 + RegistryError 上抛（装配期拒绝——不静默以空表运行：空表会让
    视觉判定全假、方言全丢而无人察觉）。"""
    from src.llm import registry as llm_registry

    try:
        reg = llm_registry.get_registry()
    except llm_registry.RegistryError as exc:
        logger.error("服务商注册表装载失败，拒绝装配 LLM 栈：{}", exc)
        raise
    logger.info("服务商注册表已装载并冻结：{} 家条目（{}）", len(reg.providers), reg.source)
    return reg


def _build_vision_client(pa=None):
    """vision 角色客户端装配：roles.vision 绑定 →
    VisionClient；缺席/悬空/密钥缺失等配置故障 = 降级 None 不炸启动（task_runner
    先例——vision 是可选感官；None 时 POST /images 按 chat 能力判定走半面或
    503）。缺席不回退 chat（ROLE_FALLBACKS["vision"] = None：chat 未必有视觉）。"""
    try:
        config = _pa_role_config("vision", fallback_role=None, pa=pa)
    except config_version.ConfigVersionError:
        raise  # 版本拒绝不是可降级的配置故障
    except Exception as exc:  # noqa: BLE001 — 缺席/悬空 = 降级 None（启动绿）
        logger.info("vision 角色未装配（/images 按 chat 能力判定走半面或 503）：{!r}", exc)
        return None
    return llm_providers.make_client(config, "vision") #  单一工厂（→ VisionClient）


def _chat_vision_capable(client, doc: dict) -> bool:
    """chat 客户端视觉能力判定（503 双缺面探针）：llm/capabilities 三层
    判定（运行时标记 → provider vision 覆盖键 → 内置注册表）。客户端缺席 /
    覆盖键非法 / 任何异常 = False（保守：宁可 503 指路绑定 vision）。"""
    from src.llm import capabilities as capabilities_unit

    if client is None:
        return False
    try:
        model = str(getattr(client, "model", "") or "")
        provider = str(getattr(getattr(client, "_config", None), "provider", "") or "")
        override = capabilities_unit.provider_vision_override(doc or {}, provider)
        return capabilities_unit.is_vision_capable(
            model, provider_vision=override, provider=provider or None,
            runtime_marks=capabilities_unit.runtime_marks())
    except Exception as exc:  # noqa: BLE001 — 判定故障 = 按非视觉处理
        logger.warning("chat 视觉能力判定失败（按非视觉处理）：{!r}", exc)
        return False


def _chat_vision_probe(pa_cells: dict, pa=None):
    """web 适配器注入的零参探针：每次调用读活 kernel 的当前 chat 客户端
    （热载/PUT /config 内存覆盖换入后即时生效）+ 当前生效 models 文档（桥合并
    视图优先，缺席读运行时装载器生效文档）。"""
    def _probe() -> bool:
        kernel = pa_cells.get("kernel")
        client = getattr(kernel, "_llm", None) if kernel is not None else None
        doc = pa.merged_document() if pa is not None else llm_providers._load_effective(None)
        return _chat_vision_capable(client, doc)

    return _probe


def _chat_native_image(pa_cells: dict) -> bool:
    """当前主对话模型是否自带生图（模型库输出形态含「图片」）。判定故障 = False
    （按普通文本模型处理，生图工具照常可见）。"""
    kernel = pa_cells.get("kernel")
    client = getattr(kernel, "_llm", None) if kernel is not None else None
    config = getattr(client, "_config", None)
    outputs = getattr(config, "output_modalities", ()) or ()
    try:
        return "图片" in outputs
    except Exception:  # noqa: BLE001 — 判定故障按非原生生图处理
        return False


def _hidden_dialogue_tools(pa_cells: dict):
    """主对话动态隐藏工具：主对话模型自带生图 → 隐藏 image_gen（模型看不到也
    调不了工具，改由主模型回复直接出图）。"""
    from src.tools import imagegen

    def _hidden():
        if _chat_native_image(pa_cells):
            return frozenset({imagegen.TOOL_NAME})
        return frozenset()

    return _hidden


def _native_image_saver(asset_store):
    """原生图片输出落盘缝（装配根注入 Kernel）：images → 资产 id 列表。

    data URL 的 base64 → 字节 → 魔数嗅探扩展名（只收 png/jpg/webp/gif）→
    asset_store.save(source="image_gen")；单张失败只记日志并跳过（不连坐回复）。
    """
    def _save(images) -> list[str]:
        import base64
        import binascii

        from src.storage.assets import sniff_image_ext

        ids: list[str] = []
        for item in images or []:
            if not isinstance(item, dict):
                continue
            raw_b64 = str(item.get("data_b64") or "")
            try:
                data = base64.b64decode(raw_b64, validate=True)
            except (binascii.Error, ValueError):
                logger.warning("原生图片输出 base64 解码失败（跳过）")
                continue
            ext = sniff_image_ext(data)
            if not ext:
                logger.warning("原生图片输出无法识别图片格式（跳过，仅收 png/jpg/webp/gif）")
                continue
            try:
                ids.append(asset_store.save(data, ext, source="image_gen"))
            except Exception as exc:  # noqa: BLE001 — 落盘失败不连坐回复
                logger.warning("原生图片输出落盘失败（跳过）：{!r}", exc)
        return ids

    return _save


def _vision_reject_hook(marks, pa_cells: dict):
    """kernel 原生图片 400 拒收钩子（①）：以当轮 chat 客户端
    的 provider/model 写进程内降级标记（RuntimeMarkStore，零落盘——重启即重新
    判定），随后重算 look_image 装配（chat 原生视觉若是唯一视觉面，标记后注销）。"""
    def _hook(client) -> None:
        model = str(getattr(client, "model", "") or "")
        provider = str(getattr(getattr(client, "_config", None), "provider", "") or "")
        key = marks.mark(provider or None, model)
        logger.warning("chat 绑定原生视觉运行时降级（进程内标记 {}，后续轮零原生尝试）", key)
        _sync_look_image(pa_cells)
        _sync_look_at_screen(pa_cells) # 运行时降级随动（探针转 False → 转写路由或注销）

    return _hook


def _sync_look_image(pa_cells: dict) -> None:
    """look_image 条件装配：vision 角色客户端在场 → 以它
    注册；否则 chat 绑定有视觉能力（含运行时标记）→ 以 chat 配置构造同形视觉
    客户端注册；两者皆无 → 注销。任何装配故障 = 注销（声明式缺席，不炸主路）。"""
    from src.tools import imagelook as tools_imagelook

    try:
        client = pa_cells.get("vision")
        if client is None:
            kernel = pa_cells.get("kernel")
            chat = getattr(kernel, "_llm", None) if kernel is not None else None
            pa = pa_cells.get("bridge")
            doc = pa.merged_document() if pa is not None else llm_providers._load_effective(None)
            config = getattr(chat, "_config", None)
            if config is not None and _chat_vision_capable(chat, doc):
                client = llm_providers.make_client(config, "vision") #  单一工厂
        if client is None:
            tools_imagelook.deactivate_look_image()
        else:
            tools_imagelook.activate_look_image(client)
    except Exception as exc:  # noqa: BLE001 — 装配故障 = 工具缺席（启动/热载不炸）
        logger.warning("look_image 装配失败（工具不注册）：{!r}", exc)
        tools_imagelook.deactivate_look_image()


def _sync_look_at_screen(pa_cells: dict) -> None:
    """look_at_screen 条件装配：壳下发面（web 适配器 request_capture
    鸭子面）+ 视觉客户端双在场 → 注册（原生视觉探针与 ContextBuilder
    native_image_probe 同素材——探针 True 走图像附件路由，否则 vision 转写
    路由）；任一缺席 → 注销（声明式缺席，模型不可见）。任何装配故障 = 注销
    （不炸启动/热载主路）。web 未装配 = 壳下发面缺席。"""
    from src.tools import screencap as tools_screencap

    try:
        web = pa_cells.get("web")
        dispatcher = getattr(web, "request_capture", None) if web is not None else None
        vision = pa_cells.get("vision")
        if vision is None:
            kernel = pa_cells.get("kernel")
            chat = getattr(kernel, "_llm", None) if kernel is not None else None
            pa = pa_cells.get("bridge")
            doc = pa.merged_document() if pa is not None else llm_providers._load_effective(None)
            config = getattr(chat, "_config", None)
            if config is not None and _chat_vision_capable(chat, doc):
                vision = llm_providers.make_client(config, "vision") #  单一工厂
        if dispatcher is None or vision is None:
            tools_screencap.deactivate_look_at_screen()
            return
        tools_screencap.activate_look_at_screen(
            dispatcher, vision,
            vision_probe=_chat_vision_probe(pa_cells, pa_cells.get("bridge")))
    except Exception as exc:  # noqa: BLE001 — 装配故障 = 工具缺席（启动/热载不炸）
        logger.warning("look_at_screen 装配失败（工具不注册）：{!r}", exc)
        tools_screencap.deactivate_look_at_screen()


def _avatar_capabilities(store) -> tuple[str, list[dict]]:
    """读活：当前激活形象 id + 能力清单（未激活/坏目录 = 空清单，不抛）。"""
    active = store.active_id()
    if not isinstance(active, str) or not active:
        return "", []
    entry = store.get(active)
    if entry is None:
        return active, []
    return entry.id, list(entry.profile.capabilities)


def _sync_avatar_tools(pa_cells: dict) -> None:
    """形象工具条件装配：当前激活形象有表情/动作能力 → 注册三个 avatar_* 工具，
    否则注销（模型看不见 = 不提供的准确含义）。能力清单每次调用重读（形象切换
    后由 web 适配器 _notify_avatar_changed 回调本函数重注册）。任何装配故障 =
    注销，不炸启动/热载主路（与 look_at_screen 同型）。"""
    from src.tools import avatar_tools as tools_avatar

    try:
        web = pa_cells.get("web")
        store = getattr(web, "_avatar_store", None) if web is not None else None
        dispatcher = getattr(web, "publish_avatar_action", None) if web is not None else None
        if store is None or dispatcher is None:
            tools_avatar.deactivate_avatar_tools()
            return
        _avatar_id, capabilities = _avatar_capabilities(store)
        if not capabilities:
            tools_avatar.deactivate_avatar_tools()
            return
        tools_avatar.activate_avatar_tools(
            lambda: _avatar_capabilities(store), dispatcher
        )
    except Exception as exc:  # noqa: BLE001 — 装配故障 = 工具缺席（启动/热载不炸）
        logger.warning("avatar 形象工具装配失败（工具不注册）：{!r}", exc)
        tools_avatar.deactivate_avatar_tools()


def _build_guard(pa=None):
    """轮内护栏装配（含合并兜底）：injection_guard 配置 → 检测客户端。
    build_injection_guard 在角色缺席时返回 None（降级放行）；其降级源于部分档
    覆盖层（admin 写面产物）时经桥合并视图重试一次——护栏不因覆盖层部分档
    静默消失；兜底亦败 = None（护栏不破对话主路）。pa 缺席 = 只走装载器。"""
    guard = llm_providers.build_injection_guard()
    if guard is not None or pa is None or _explicit_models_selected():
        return guard
    try:
        config = _pa_config_from_doc(
            pa.merged_document(), "injection_guard", None)
    except Exception as exc:  # noqa: BLE001 — 兜底亦败 = 降级放行
        logger.info("injection_guard 合并兜底装配亦败，轮内注入检测降级缺席：{!r}", exc)
        return None
    logger.info("injection_guard 经合并兜底装配（model={}）", config.model)
    return llm_providers.make_client(config, "injection_guard") #  单一工厂


# -------------------------------------------------------  合并兜底装载与热载缝

def _pa_binding_domain(doc: dict):
    """合并装载视图 → 绑定域 (providers_map, default_provider)：providers 逐条
    解析为 (base_url, api_key 原文)（影删条目不进绑定域）；密钥**懒展开**语义
    与装载器同源（_bind_role 内 _expand_api_key——只展开被绑定 provider）。"""
    providers_map: dict[str, tuple[str, str]] = {}
    for name, body in (doc.get("providers") or {}).items():
        if not isinstance(body, dict) or body.get("deleted"):
            continue  # 影删条目不进绑定域
        try:
            _runtime_secrets.api_key_ref(body)
        except _runtime_secrets.SecretReferenceError as exc:
            raise RuntimeError(f"providers.{name}：{exc}") from None
        base_url = str(body.get("base_url") or "").rstrip("/")
        if base_url:
            # 与 llm.providers._parse_provider 同形：runtime 引用走 api_key_ref。
            key_ref = (_runtime_secrets.display_api_key_ref(body)
                       or str(body.get("api_key") or ""))
            providers_map[str(name)] = (base_url, key_ref)
    default_provider = doc.get("default_provider")
    if default_provider is not None:
        default_provider = str(default_provider)
    return providers_map, default_provider


def _pa_config_from_doc(doc: dict, role: str, fallback_role: str | None = None):
    """合并装载视图 → 角色配置（兜底装载面）：绑定/展开/能力声明语义复用
    llm.providers 的原语（防漂移——不另造第二套绑定规则）。角色缺席按
    fallback_role 递归（None = 无回退）；绑定悬空/密钥缺失照 RuntimeError 上抛
    （调用方定降级方向）。enabled 字段先按共享口径校验（非法值拒绝），渠道/模型
    停用先于密钥展开判定（缺环境变量不遮蔽 ModelDisabledError）。"""
    llm_providers.validate_enabled_document(doc)
    roles = doc.get("roles")
    ref = roles.get(role) if isinstance(roles, dict) else None
    if ref is None and fallback_role is not None and fallback_role != role:
        #  显式回退表回退落日志（与 load_role_config 同口径，不静默）
        logger.info("合并配置角色 {} 未绑定——按显式回退表改用 {} 角色绑定",
                    role, fallback_role)
        return llm_providers._apply_requested_budget(
            doc, role, _pa_config_from_doc(doc, fallback_role, None))
    if ref is None:
        raise RuntimeError(f"合并配置缺角色 {role!r} 绑定（无法兜底装载）")
    providers_map, default_provider = _pa_binding_domain(doc)
    provider_key, model_name, base_url, raw_key = llm_providers._resolve_role_binding(
        ref, role, providers_map, default_provider)
    disabled_reason = llm_providers.disabled_binding_reason(
        doc, provider_key, model_name)
    if disabled_reason is not None:
        raise llm_providers.ModelDisabledError(
            role, provider_key, model_name, disabled_reason)
    api_key = llm_providers._expand_api_key(raw_key, provider_key)
    caps = llm_providers._lookup_caps(doc, provider_key, model_name)
    max_tokens, timeout = llm_providers._lookup_budget(doc, role) #  （装载器同源）
    return llm_providers.ChatModelConfig(
        provider=provider_key,
        base_url=base_url,
        api_key=api_key,
        model=model_name,
        caps=caps,
        max_tokens=max_tokens,
        timeout=timeout,
        output_modalities=llm_providers.lookup_output_modalities(
            doc, provider_key, model_name),
    )


def _pa_config_from_ref(doc: dict, ref: str, role: str = "chat"):
    """显式 ref（PUT /config 内存覆盖 / 向量空间 embedder）→ 配置：装载器绑定语义
    （裸名经 default_provider/唯一 provider 兜底——与 PUT /config 接受形态同源）。
    enabled 非法值按共享口径拒绝；解析到已停用的渠道或模型 → ModelDisabledError
    （失败关闭，不回退其他模型；停用先于密钥展开判定）。"""
    llm_providers.validate_enabled_document(doc)
    providers_map, default_provider = _pa_binding_domain(doc)
    provider_key, model_name, base_url, raw_key = llm_providers._resolve_role_binding(
        str(ref), role, providers_map, default_provider)
    disabled_reason = llm_providers.disabled_binding_reason(
        doc, provider_key, model_name)
    if disabled_reason is not None:
        raise llm_providers.ModelDisabledError(
            role, provider_key, model_name, disabled_reason)
    api_key = llm_providers._expand_api_key(raw_key, provider_key)
    caps = llm_providers._lookup_caps(doc, provider_key, model_name)
    max_tokens, timeout = llm_providers._lookup_budget(doc, role)
    return llm_providers.ChatModelConfig(
        provider=provider_key,
        base_url=base_url,
        api_key=api_key,
        model=model_name,
        caps=caps,
        max_tokens=max_tokens,
        timeout=timeout,
        output_modalities=llm_providers.lookup_output_modalities(
            doc, provider_key, model_name),
    )


def _pa_role_config(role: str, *, fallback_role: str | None = "chat", pa=None):
    """角色配置装载（覆盖层兜底面）：装载器优先——命中即原样返回；装载失败时
    经桥合并视图兜底重试。pa 缺席（桥未装配/手动档）= 纯装载器面；兜底亦败 =
    真配置错误，按装载器原错误暴露（不静默吞）。"""
    try:
        return llm_providers.load_role_config(role=role, fallback_role=fallback_role)
    except config_version.ConfigVersionError:
        raise  # 未来/非法版本 = 拒绝，绝不经合并视图静默回落 tracked 渠道
    except Exception as first_error:  # noqa: BLE001 — 兜底失败按原错误暴露
        if pa is None or _explicit_models_selected():
            raise  # 指名文件（ASSISTANT_MODELS_YAML）= 完整文件契约，不经桥视图改用别的文件
        try:
            return _pa_config_from_doc(pa.merged_document(), role, fallback_role)
        except Exception:
            raise first_error from None


def _explicit_models_selected() -> bool:
    """ASSISTANT_MODELS_YAML 指名文件生效中（与装载器同一选择口径）。"""
    return config_sources.models().explicit is not None


def _pa_build_role_client(role: str, *, pa=None):
    """角色客户端装配（兜底装载统一形态）：_pa_role_config 装载 +
    OpenAICompatClient 构造（chat/soul_refine/task_runner/compress
    共用，compress 为第六角色；task_runner 的降级 None 语义另有专函）。
    构造经单一工厂 make_client（注册表对表选协议/方言，绑定契约不动）。"""
    return llm_providers.make_client(
        _pa_role_config(role, fallback_role=_PA_ROLE_FALLBACKS.get(role), pa=pa), role)


def _pa_disabled_client(role: str, exc):
    """绑定的渠道/模型被停用时换入的客户端（失败关闭，不回退其他渠道或模型）：
    可选感官角色（guard/vision）以 None 表示声明式缺席；其余角色换入未配置占位
    （调用抛 ModelNotConfiguredError，reason 带停用原因；热载直接换入，不等重启）。"""
    if role in _PA_NONE_SWAP_ROLES:
        return None
    return llm_providers.unconfigured_client(role, str(exc))


def _pa_build_client(role: str, doc: dict):
    """合并装载视图 → 角色客户端（热载重建面）：injection_guard 角色缺席 =
    None（降级放行——缺席是声明语义不是故障语义）；绑定渠道/模型已停用 =
    _pa_disabled_client（guard/vision 缺席置 None，其余换入未配置占位，绝不回退
    其他渠道/模型）；其余角色缺席/悬空照 RuntimeError 上抛（调用方定降级方向）。"""
    if role == "injection_guard":
        try:
            config = _pa_config_from_doc(doc, role, None)
        except llm_providers.ModelDisabledError as exc:
            logger.info("injection_guard 热载重建：绑定已停用，护栏降级放行：{}", exc)
            return None
        except Exception as exc:  # noqa: BLE001 — 角色缺席 = 护栏降级放行
            logger.info("injection_guard 热载重建：角色缺席/配置坏，护栏降级放行：{!r}", exc)
            return None
        return llm_providers.make_client(config, role) #  单一工厂
    if role == "vision":
        # vision 缺席/悬空 = None（降级缺席，热载换入 None——与重启同语义）
        try:
            config = _pa_config_from_doc(doc, role, None)
        except llm_providers.ModelDisabledError as exc:
            logger.info("vision 热载重建：绑定已停用，降级缺席：{}", exc)
            return None
        except Exception as exc:  # noqa: BLE001 — 角色缺席 = /images 半面或 503
            logger.info("vision 热载重建：角色缺席/配置坏，降级缺席：{!r}", exc)
            return None
        return llm_providers.make_client(config, role) #  单一工厂（→ VisionClient）
    try:
        config = _pa_config_from_doc(doc, role, _PA_ROLE_FALLBACKS.get(role))
    except llm_providers.ModelDisabledError as exc:
        logger.warning("角色 {} 热载重建：绑定渠道或模型已停用，换入未配置占位：{}", role, exc)
        return _pa_disabled_client(role, exc)
    return llm_providers.make_client(config, role)


def _pa_swap_client(cells: dict, role: str, client) -> bool:
    """角色客户端原子换入（热载装配根语义）：属性赋值即原子——在途轮
    持旧引用自然收敛（轮内不切换，下一轮生效）。kernel 无公开 llm 换入缝，
    chat 位经装配根私有属性换入（main 是唯一认识全部模块的装配根，与 kernel
    工厂重建同效）；task_llm/guard 走公开 setter 缝；compress 走 compressor
    共享实例的公开属性 llm 换入（kernel.compressor 缺席 = False）。
    换入后同步工具运行时的
    chat 模型自述面（bind 幂等）。返回 False = 换入目标缺席（装配未达该位）。
     换入成功后旧客户端延迟 best-effort 关闭（_pa_retire_client）。"""
    old = _pa_current_client(cells, role)
    swapped = _pa_swap_client_inner(cells, role, client)
    if swapped:
        _pa_retire_client(old, client, role)
    return swapped


_PA_RETIRE_DELAY_S = 120.0  # 旧客户端延迟关闭：给在途轮收敛的余量（至少 2× 其 timeout）


def _pa_current_client(cells: dict, role: str):
    """换入前读取该角色位上的旧客户端（读失败/缺席 = None）。"""
    kernel = cells.get("kernel")
    soul_refiner = cells.get("soul_refiner")
    try:
        if role == "chat":
            return getattr(kernel, "_llm", None)
        if role == "task_runner":
            return getattr(kernel, "_task_llm", None)
        if role == "injection_guard":
            return getattr(kernel, "_guard", None)
        if role == "compress":
            return getattr(getattr(kernel, "compressor", None), "llm", None)
        if role == "soul_refine" and soul_refiner is not None:
            return getattr(soul_refiner, "_llm", None)
        if role == "soul_review" and soul_refiner is not None:
            return getattr(soul_refiner, "_llm_review", None)
        if role == "vision":
            return cells.get("vision")
    except Exception:  # noqa: BLE001 — 读旧位失败 = 不关闭（退回 GC 回收）
        return None
    return None


def _pa_retire_client(old, new, role: str) -> None:
    """旧客户端 best-effort 关闭：在途轮可能仍持旧引用，故延迟
    max(_PA_RETIRE_DELAY_S, 2×timeout) 后经 _close_http_clients 关闭（关闭后再被
    使用的持有者会懒重建连接池——关闭非破坏性）。无运行中 loop：同步 close()
    可用即调，否则交 GC。失败只落日志。"""
    if old is None or old is new:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop is None:
            closer = getattr(old, "close", None)
            if callable(closer) and not inspect.iscoroutinefunction(closer):
                closer()
            return
        timeout = getattr(old, "timeout", None) or getattr(old, "_timeout", None)
        delay = _PA_RETIRE_DELAY_S
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            delay = max(delay, 2.0 * float(timeout))
        loop.call_later(delay, lambda: loop.create_task(_close_http_clients(old)))
        logger.bind(role=role).debug("热载换入：旧客户端将在 {}s 后关闭", delay)
    except Exception as exc:  # noqa: BLE001 — best-effort，不连坐热载
        logger.bind(role=role).warning("热载换入：旧客户端关闭调度失败（忽略）：{!r}", exc)


def _pa_swap_client_inner(cells: dict, role: str, client) -> bool:
    kernel = cells.get("kernel")
    soul_refiner = cells.get("soul_refiner")
    if role == "chat":
        if kernel is None:
            return False
        kernel._llm = client  # noqa: SLF001 — 装配根换入缝（kernel 工厂重建同效）
        tools_builtin.bind(model=str(getattr(client, "model", "") or ""))
        _sync_look_image(cells) # chat 视觉能力随绑定变化
        _sync_look_at_screen(cells) # 截屏链视觉面随绑定变化
        return True
    if role == "task_runner":
        # 槽位同步：kernel 重建/主动性编排按槽位读活客户端，不复活启动期旧端
        cells["task_llm"] = client
        if kernel is None:
            return False
        kernel.task_llm = client  # 公开 setter（None = 回落对话客户端）
        return True
    if role == "injection_guard":
        # 槽位 + web 图片 caption 护栏同步（停用 = None 清掉旧护栏，不再调用旧客户端）
        cells["guard"] = client
        web = cells.get("web")
        if web is not None:
            web.guard = client
        if kernel is None:
            return False
        kernel.guard = client  # 公开 setter（None = 降级放行）
        return True
    if role == "compress":
        #：热载换入 = compressor 公开属性上的 llm 换入（compressor
        # 为装配根共有共享实例）。kernel/compressor 缺席 = False（换入目标缺席）。
        compressor = getattr(kernel, "compressor", None) if kernel is not None else None
        if compressor is None:
            return False
        compressor.llm = client
        # 中档资料摘要精炼器持有同一 compress 客户端：随热载一起换入，避免停用后
        # 后台摘要仍调用旧客户端。
        summary_refiner = cells.get("summary_refiner")
        if summary_refiner is not None and hasattr(summary_refiner, "_llm"):
            summary_refiner._llm = client  # noqa: SLF001 — 与 compressor 同一个 compress 客户端
        return True
    if role == "soul_refine":
        if soul_refiner is None:
            return False
        soul_refiner._llm = client  # noqa: SLF001 — 装配根换入缝（灵魂管道私有位）
        return True
    if role == "soul_review":
        if soul_refiner is None:
            return False
        soul_refiner._llm_review = client  # noqa: SLF001 — 灵魂复核私有位（停用占位/新绑定）
        return True
    if role == "vision":
        # 换入目标 = 活 web 适配器（None = 降级缺席；web 未装配 = False）
        # look_image 随 vision 角色换入换出（web 未装配也同步工具面）
        cells["vision"] = client
        _sync_look_image(cells)
        _sync_look_at_screen(cells) # 截屏链视觉面随换入换出
        web = cells.get("web")
        if web is None:
            return False
        web._vision_client = client  # noqa: SLF001 — 装配根换入缝（/images 读位）
        return True
    return False


def _pa_client_factory(cells: dict):
    """client_factory 热载缝（前半）：按受影响角色新绑定
    重建客户端并原子换入（参数含 role/provider/model 痕迹）。重建失败上抛
    （→ 桥折 500 带说明——改绑未生效要人看见；盘面已落，重启自愈）；guard
    角色缺席 = None 不换入（保留旧端）。"""
    def _factory(*, role=None, provider=None, model=None, **_):
        pa = cells.get("bridge")
        if pa is None or not role:
            return None
        role_name = str(role)
        if role_name not in _PA_RELOAD_ROLES:
            # embedding/rerank 及用途绑定角色不在此直接构造：reload_hook 的
            # _sync_retrieval_enhancers 按合并视图统一换入换出（ver 不再抛错中断写面）。
            return None
        client = _pa_build_client(role_name, pa.merged_document())
        if client is None:
            return None
        _pa_swap_client(cells, str(role), client)
        logger.bind(role=str(role)).info(
            "provider 管理热载：角色客户端已按新绑定重建换入（provider={}，model={}）",
            provider, model,
        )
        return client

    return _factory


def _pa_reload_hook(cells: dict):
    """reload_hook 热载缝（后半）：全角色重扫重建（受影响面
    的超集兜底——add/update/delete 的跨角色效果一网收口）+ **内存覆盖重放**：
    chat 重建按 web 适配器当前内存覆盖 ref 绑定（覆盖面优先于 overlay——用户
    临时覆盖不随面板改绑静默丢失；热载零清空 adapter 内存覆盖状态）。单角色
    失败降级保留旧客户端 + warning（启动绿哲学的运行期延伸——盘面事实已落，
    重启自愈；不抛异常，500 面由 factory 上抛/桥回调异常路径承担）。"""
    def _reload():
        pa = cells.get("bridge")
        if pa is None:
            return
        doc = pa.merged_document()
        web = cells.get("web")
        override = getattr(web, "model_override", None) if web is not None else None
        for role in _PA_RELOAD_ROLES:
            try:
                if role == "chat" and override:
                    try:
                        client = llm_providers.make_client(
                            _pa_config_from_ref(doc, str(override)), "chat")
                    except llm_providers.ModelDisabledError as exc:
                        logger.warning(
                            "provider 管理热载：chat 内存覆盖绑定已停用，换入未配置占位：{}", exc)
                        client = llm_providers.unconfigured_client("chat", str(exc))
                else:
                    client = _pa_build_client(role, doc)
            except Exception as exc:  # noqa: BLE001 — 单角色失败降级（保留旧端）
                logger.bind(role=role).warning(
                    "provider 管理热载：{} 客户端重建失败，保留旧客户端"
                    "（盘面已落，重启自愈）：{!r}", role, exc,
                )
                continue
            if client is not None or role in _PA_NONE_SWAP_ROLES:
                # guard/vision 缺席/配置坏 = None 换入（与重启语义一致——build_injection_
                # guard 对缺席/错误恒降级 None，热载不保留旧端避免 live≠restart）
                _pa_swap_client(cells, role, client)
        _sync_retrieval_enhancers(cells) # 重排/embedding 随绑定换入换出
        logger.info(
            "provider 管理热载：全角色客户端重扫完成（内存覆盖重放={}）",
            bool(override),
        )

    return _reload


def _build_provider_admin_bridge(cells: dict):
    """provider 管理桥装配（装配契约；MCP 桥同型的缺席容忍）：
    构造零网络零外呼；任一异常 = 降级 None（/config 管理端点族 503 声明式
    缺席，启动绿）。真实路径：覆盖层根下的 models.local.yaml（tracked 取代码
    目录 configs/models.yaml）；真实 http_get transport = httpx 同步封装、
    (status, body) 元组形态、传输异常直抛（桥归 502）；热载双缝闭包经 cells
    槽位解引用（kernel/soul_refiner/web 装配完成后回填——桥构造先于 LLM 栈，
    兜底装载需要合并视图）。"""
    try:
        from src.llm import provider_admin as pa_unit # 模块名导入（装配根口径）

        def _http_get(url, *, headers=None, timeout=10.0):
            import httpx  # 装配期第三方依赖（pyproject 声明）；仅活拉取触达

            with httpx.Client(timeout=timeout) as client:
                response = client.get(url, headers=headers or {})
            try:
                body = response.json()
            except ValueError:
                body = {"raw": response.text}
            return response.status_code, body  # (status, body) 元组形态

        bridge = pa_unit.ProviderAdminBridge(
            _LOCAL_CONFIG_DIR / "models.local.yaml",
            tracked_path=paths.TRACKED_CONFIG_DIR / "models.yaml",  # 覆盖层根外置时 tracked 仍取代码目录
            http_get=_http_get,
            reload_hook=_pa_reload_hook(cells),
            client_factory=_pa_client_factory(cells),
            environ=os.environ,
            known_roles=_PA_ASSEMBLED_ROLES,
            secrets_path=_LOCAL_CONFIG_DIR / "secrets.local.yaml",
        )
        return bridge
    except Exception as exc:  # noqa: BLE001 — 桥构造异常 = 管理面降级缺席（启动绿）
        logger.warning(
            "provider 管理桥装配失败（/config 管理面降级缺席，照常启动）：{!r}", exc,
        )
        return None


# -------------------------------------------------  语音渠道自助管理桥（装配根）

def _sa_build_role_client(role: str, doc: dict, registry: dict):
    """语音角色客户端重建（热载缝， 构造期展开）：合并视图
    绑定解析 → ${} 引用经 speech.providers._require_env_key 展开（展开后值达
    构造面——假端判据同源；复用既有原语防漂移）→ 注册表取类构造（tts 带
    params.tts 键，asr 带 params.asr 的 vad/vad_silence_ms 构造参数，与启动
    build_asr_client 同口径）。roles.{role} 缺席 / provider 悬空或影删 /
    注册表缺类 = None（降级语义，重启同态）；SpeechConfigError（密钥引用变量
    缺席或参数非法）原样上抛由 reload 钩子收敛（降级 None + 点名变量，不折 500）。"""
    from src.speech import providers as speech_providers

    roles = doc.get("roles")
    ref = roles.get(role) if isinstance(roles, dict) else None
    if not ref:
        return None
    provider_name, _, model = str(ref).partition("/")
    if not model:
        return None
    providers = doc.get("providers")
    entry = providers.get(provider_name) if isinstance(providers, dict) else None
    if not isinstance(entry, dict) or entry.get("deleted"):
        return None
    cls = (registry.get(provider_name) or {}).get(role)
    if cls is None:
        return None
    api_key = _runtime_secrets.resolve_api_key(
        entry, provider=f"{provider_name}/{model}", environ=os.environ,
        store=_runtime_secrets.RuntimeSecretStore(
            _LOCAL_CONFIG_DIR / "secrets.local.yaml"),
        error_type=speech_providers.SpeechConfigError)
    base_url = str(entry.get("base_url") or "").rstrip("/")
    if role == "tts":
        params = doc.get("params")
        tts = params.get("tts") if isinstance(params, dict) else {}
        tts = tts if isinstance(tts, dict) else {}
        # voices 映射随热载同参——merged_document
        # 为 raw 合流（无装载校验），非映射/非 str 值 = SpeechConfigError 点名，
        # 经 reload 钩子既有 SpeechConfigError 支收敛降级 None（与重启装载语义
        # 同态：loader 拒绝 → build None；热载拒绝 → 换入 None）。
        voices_raw = tts.get("voices")
        if voices_raw is not None and not (
            isinstance(voices_raw, dict)
            and all(isinstance(v, str) for v in voices_raw.values())
        ):
            raise speech_providers.SpeechConfigError(
                f"params.tts.voices 必须是映射（model → 音色全名 str 值），"
                f"实得 {voices_raw.__class__.__name__}"
            )
        kwargs = dict(
            base_url=base_url,
            api_key=api_key,
            model=model,
            voice=str(tts.get("voice") or speech_providers.TtsParams.voice),
            format=str(tts.get("format") or speech_providers.TtsParams.format),
            sample_rate=int(
                tts.get("sample_rate") or speech_providers.TtsParams.sample_rate),
            voices=voices_raw if isinstance(voices_raw, dict) else None,
        )
        # 流式两键随热载同参（经装载面同源校验；注册表类不收该 kw 时不传——
        # 鸭子替身零连坐）
        streaming = speech_providers.parse_streaming_params(tts)
        accepted = _ctor_params(cls)
        for key in ("stream", "stream_sample_rate"):
            if key in streaming and (accepted is None or key in accepted):
                kwargs[key] = streaming[key]
        return cls(**kwargs)
    if role == "asr":
        params = doc.get("params")
        asr = params.get("asr") if isinstance(params, dict) else None
        asr_params = speech_providers._parse_asr_params(asr)  # noqa: SLF001 — 装载面同源校验
        kwargs = dict(
            base_url=base_url,
            api_key=api_key,
            model=model,
            vad=asr_params.vad,
            vad_silence_ms=asr_params.vad_silence_ms,
        )
        accepted = _ctor_params(cls)
        return cls(**{
            k: v for k, v in kwargs.items()
            if accepted is None or k in accepted
        })
    return cls(base_url=base_url, api_key=api_key, model=model)


def _speech_unavailable_cause(role: str, doc: dict) -> tuple[str | None, str]:
    """角色客户端为 None 时的细分原因：(code, 中文说明)。

    未绑定返回 (None, "")（ASR 上行由适配器兜底为 asr_not_configured；TTS 未绑定保持静默）。
    供启动装配与 _sa_reload_hook 共用，保证首次启动和热改配置后提示一致。
    """
    from src.speech import admin as speech_admin_unit
    from src.speech import providers as speech_providers

    is_asr = role == "asr"
    roles = doc.get("roles") if isinstance(doc, dict) and isinstance(doc.get("roles"), dict) else {}
    ref = roles.get(role)
    if not ref:
        return None, ""
    provider_name, _, model = str(ref).partition("/")
    label = "语音识别" if is_asr else "语音合成"
    suffix = "" if is_asr else "（文字回复不受影响）"
    config_code = "asr_config_invalid" if is_asr else "tts_not_ready"
    key_code = "asr_key_missing" if is_asr else "tts_not_ready"
    providers = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    raw_entry = providers.get(provider_name)
    if raw_entry is None:
        entry = None
    elif isinstance(raw_entry, dict):
        entry = raw_entry if not raw_entry.get("deleted") else None
    else:
        entry = {
            "api_key": getattr(raw_entry, "api_key", None),
            "base_url": getattr(raw_entry, "base_url", ""),
        }
    registry = speech_admin_unit.default_registry()
    vendor_cls = (registry.get(provider_name) or {}).get(role)
    if not model or entry is None or vendor_cls is None:
        return config_code, (
            f"{label}绑定的渠道「{provider_name or '（空）'}」不存在、已删除或型号写法有误，"
            f"请在「语音服务」里重新绑定{suffix}"
        )
    try:
        _runtime_secrets.resolve_api_key(
            entry, provider=f"{provider_name}/{model}", environ=os.environ,
            store=_runtime_secrets.RuntimeSecretStore(_LOCAL_CONFIG_DIR / "secrets.local.yaml"),
            error_type=speech_providers.SpeechConfigError)
    except Exception as exc:  # noqa: BLE001 — 密钥引用缺席/损坏统一归为密钥未设置
        detail = str(exc).replace("\n", " ")[:100]
        return key_code, (
            f"{label}已绑定「{provider_name}」，但 API Key 未设置或引用无效"
            f"{f'（{detail}）' if detail else ''}，请在「语音服务」里填写密钥{suffix}"
        )
    return config_code, (
        f"{label}已绑定「{provider_name}」，但客户端未能启动（请检查渠道地址、模型名或音色参数）{suffix}"
    )


def _speech_merged_doc_for_diag(speech_admin=None) -> dict:
    """读取当前生效的语音配置合并文档（桥可用走合并视图，否则读装载原始层）。"""
    if speech_admin is not None:
        merged_fn = getattr(speech_admin, "merged_document", None)
        if callable(merged_fn):
            try:
                doc = merged_fn()
                if isinstance(doc, dict):
                    return doc
            except Exception:  # noqa: BLE001 — 诊断读取失败退装载面
                pass
    try:
        from src.speech.providers import load_speech_config

        cfg = load_speech_config()
        return {"roles": dict(cfg.roles or {}), "providers": dict(cfg.providers or {})}
    except Exception:  # noqa: BLE001 — 诊断面永不拖垮启动
        return {}


def _apply_speech_unavailable_diag(web, role: str, client, doc: dict) -> None:
    if role not in ("asr", "tts"):
        return
    code, detail = (None, "") if client is not None else _speech_unavailable_cause(role, doc)
    try:
        setattr(web, f"_{role}_unavailable_code", code)
        setattr(web, f"_{role}_unavailable_detail", detail)
    except Exception:  # noqa: BLE001 — 提示原因是增强面，绝不因桩/受限对象连坐装配主干
        logger.debug("语音未装配原因记录跳过（目标对象不支持属性写入）：role={}", role)


def _ctor_params(cls) -> set[str] | None:
    """构造形参名集合；含 **kwargs 或签名不可取 → None（视为全收）。"""
    import inspect

    try:
        params = inspect.signature(cls).parameters
    except (TypeError, ValueError):
        return None
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return None
    return set(params)


def _sa_swap_client(web, role: str, client) -> bool:
    """tts/asr 客户端原子换入（换入目标 = sa_cells["web"]
    槽位所指活 web 适配器实例——属性赋值即原子，在途轮持旧引用自然收敛
    （轮内不切换，下一轮生效）；适配器实例不随内核原地重建，槽位引用恒为
    活体——内核重建时 tts/asr 客户端不回退）。返回 False = 换入目标缺席。"""
    if role == "tts":
        web._tts_client = client  # noqa: SLF001 — 装配根换入缝（kernel._llm 约定同型）
        return True
    if role == "asr":
        web._asr_client = client  # noqa: SLF001 — 装配根换入缝（公开 setter 面的等价私有位）
        return True
    return False


def _sa_swap_speech_params(web, doc: dict) -> None:
    """语音运行参数随热载换入：合并视图 params.tts 经装载面同源校验
    （parse_streaming_params）→ TtsParams 换入 web._speech_params（下一句生效）；
    params.asr 经 _parse_asr_params 校验 → AsrParams 换入 web._asr_params
    （下次上行生效）；坏值 = 保留对应旧参数 + 日志（盘面已落，重启时装载面同样拒绝）。"""
    from src.speech import providers as speech_providers # 模块名导入（装配根口径）

    params = doc.get("params")
    tts = params.get("tts") if isinstance(params, dict) else None
    tts = tts if isinstance(tts, dict) else {}
    try:
        web._speech_params = speech_providers.TtsParams(  # noqa: SLF001 — 装配根换入缝
            **speech_providers.parse_streaming_params(tts))
    except speech_providers.SpeechConfigError as exc:
        logger.warning("语音管理热载：句级流式参数非法，保留旧参数：{}", exc)
    asr = params.get("asr") if isinstance(params, dict) else None
    try:
        web._asr_params = speech_providers._parse_asr_params(asr)  # noqa: SLF001 — 装配根换入缝（装载面同源校验）
    except speech_providers.SpeechConfigError as exc:
        logger.warning("语音管理热载：ASR 上行参数非法，保留旧参数：{}", exc)


def _sa_reload_hook(sa_cells: dict):
    """reload_hook 热载缝：写面（add/update/
    delete/set_role/set_params）成功后 tts/asr 全角色重扫重建——注册表取类 →
    构造期密钥展开 → 换入 sa_cells["web"] 槽位所指活 web 适配器。
    SpeechConfigError（密钥展开缺席）= 降级 None 换入 + 点名日志（
    不折 500，重启同态）；其余单角色重建失败保留旧客户端（旧客户端保留
    口径——500 面由桥回调异常路径承担：本钩子自身不抛）。"""
    def _reload():
        from src.speech import admin as speech_admin_unit # 模块名导入（装配根口径）
        from src.speech import providers as speech_providers  # 模块名导入（同上；异常类经属性访问）

        sa = sa_cells.get("bridge")
        web = sa_cells.get("web")
        if sa is None or web is None:
            return  # 桥或活适配器缺席 = 热载静默跳过（端点族 503 缺席面同源）
        doc = sa.merged_document()
        registry = speech_admin_unit.default_registry()
        for role in ("tts", "asr"):
            try:
                client = _sa_build_role_client(role, doc, registry)
            except speech_providers.SpeechConfigError as exc:
                logger.bind(role=role).warning(
                    "语音管理热载：{} 客户端密钥展开缺席，降级 None（重启同态）：{}",
                    role, exc,
                )
                client = None
            except Exception as exc: # noqa: BLE001 — 单角色失败保留旧端
                logger.bind(role=role).warning(
                    "语音管理热载：{} 客户端重建失败，保留旧客户端"
                    "（盘面已落，重启自愈）：{!r}", role, exc,
                )
                continue
            _sa_swap_client(web, role, client)
            _apply_speech_unavailable_diag(web, role, client, doc)
        _sa_swap_speech_params(web, doc)
        logger.info("语音管理热载：tts/asr 客户端重扫完成（换入活 web 适配器）")

    return _reload


def _build_speech_admin_bridge(sa_cells: dict):
    """语音管理桥装配（装配契约；与 provider 管理桥同型的缺席容忍）：
    构造零网络零外呼；任一异常 = 降级 None（/config/speech 端点族九路
    503 声明式缺席，启动绿）。真实路径：覆盖层根下的 speech.local.yaml
    （tracked 取代码目录 configs/speech.yaml）；registry 缺省 =
    speech.admin.default_registry()（dashscope、deepseek）；environ = os.environ
    （真实装配，.env 自举先行——_load_dotenv 已灌入）；reload_hook 闭包经
    sa_cells 槽位解引用（web 适配器装配完成后回填）。"""
    try:
        from src.speech import admin as speech_admin_unit # 模块名导入（装配根口径）

        return speech_admin_unit.SpeechAdminBridge(
            _LOCAL_CONFIG_DIR / "speech.local.yaml",
            tracked_path=paths.TRACKED_CONFIG_DIR / "speech.yaml",  # 覆盖层根外置时 tracked 仍取代码目录
            reload_hook=_sa_reload_hook(sa_cells),
            environ=os.environ,
            secrets_path=_LOCAL_CONFIG_DIR / "secrets.local.yaml",
        )
    except Exception as exc:  # noqa: BLE001 — 桥构造异常 = 管理面降级缺席（启动绿）
        logger.warning(
            "语音管理桥装配失败（/config/speech 管理面降级缺席，照常启动）：{!r}", exc,
        )
        return None


def _enabled(name: str) -> bool:
    """感官启用开关（环境变量显式开启，缺省关闭——基础对话环零依赖）。"""
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _str_env(name: str, default: str) -> str:
    """字符串环境变量读取（host 透传面）——空白/缺席回落缺省。"""
    return (os.environ.get(name) or "").strip() or default


def _build_speech_tts():
    """speech 配置装载 + TTS 客户端构造（装配契约）。

    配置坏/缺席 → tts_client=None 照常启动（降级绿——可选组件默认关闭同款
    降级哲学；缺席是声明语义不是故障语义）。：装配根 main → speech 是
    唯一导入方向（web 适配器经构造注入鸭子面不 import speech，kernel 永不
    import speech——TTS 消费点全在 web 适配器渲染面）。"""
    try:
        from src.speech.providers import build_tts_client, load_speech_config

        return build_tts_client(load_speech_config())
    except config_version.ConfigVersionError:
        raise  # 版本拒绝不是可降级的配置缺席
    except Exception as exc:  # noqa: BLE001 — 配置坏 = 降级缺席（不炸装配）
        logger.warning("speech 配置装载失败（TTS 降级缺席，照常启动）：{!r}", exc)
        return None


def _build_proactive_factory(writer, intention_view, llm, deliver, policy=None, *,
                             llm_provider=None):
    """主动性编排位工厂：proactive.enabled=false（出厂）
    → None = 任务不调度（零判定零落账零 LLM 调用）；true → 核心位工厂（死亡原地
    重建，ThrottleView 从 T0 重建续节流）。policy 装载一次（装配期冻结——改
    proactive.yaml 需重启生效，热载不在本实现范围）。llm = task_runner 角色客户端
    （装配根经 make_client 构造，budget/timeout 随配置）；llm_provider 入场时每次
    造句现取活客户端（热载停用/改绑即时生效，不用启动期旧端）；deliver =
    kernel 投递面（活实例经调用期解引用）。"""
    policy = policy if policy is not None else proactive_config_unit.load_proactive_policy()
    if not policy.enabled:
        logger.info("主动性编排关闭（proactive.enabled=false，出厂默认）：巡检任务不调度")
        return None

    def proactive_factory(*_mailbox) -> asyncio.Task:
        orchestrator = proactive_orchestrator_unit.ProactiveOrchestrator(
            writer, intention_view, llm, deliver, policy=policy,
            llm_provider=llm_provider)
        return asyncio.create_task(orchestrator.run(), name="proactive")

    logger.info("主动性编排开启：巡检间隔 {} 分钟", policy.interval_minutes)
    return proactive_factory



def _proactive_status_source():
    """/monitor/proactive 的零参状态源：装配期策略快照（编排位同源装载——
    改 proactive.yaml 需重启生效，与编排一致）。装载失败 = None（端点 enabled 出 null）。"""
    try:
        policy = proactive_config_unit.load_proactive_policy()
    except Exception as exc:  # noqa: BLE001 — 监测面不得拖垮装配
        logger.warning("主动性状态源装载失败（/monitor/proactive enabled 出 null）：{!r}", exc)
        return None
    status = {"enabled": bool(policy.enabled), "interval_minutes": float(policy.interval_minutes)}
    return lambda: dict(status)

def _build_image_watcher():
    """生图第三族装配（装配面——_build_speech_* 约定同型）。

    ImageConfigWatcher 首次 reload：image 配置装载 + 客户端构造（零网络）→
    tools/imagegen.swap_image_client 换入（在场 → image_gen 注册；None → 不注册）。
    配置缺席/坏/vendor 未知/密钥缺席 = None 照常启动（声明式缺席）。装配异常 =
    None（无热更器，image_gen 不注册）。：main → image / tools 导入方向；
    tools/imagegen 只吃鸭子面，不 import image。"""
    try:
        from src.image import admin as image_admin_unit # 模块名导入（装配根口径）
        from src.tools import imagegen as tools_imagegen

        watcher = image_admin_unit.ImageConfigWatcher(tools_imagegen.swap_image_client)
        watcher.reload()
        return watcher
    except Exception as exc:  # noqa: BLE001 — 生图是增强面：装配失败 = 降级缺席
        logger.warning("生图装配失败（image_gen 不注册，照常启动）：{!r}", exc)
        return None


def _build_image_admin_bridge(watcher):
    """生图管理桥装配（/config/image 端点族）：构造零网络零外呼；任一异常 =
    降级 None（端点族 503 声明式缺席，启动绿）。reload_hook 直接调
    ImageConfigWatcher.reload——写盘后立即重建客户端并换入/换出 image_gen。"""
    try:
        from src.image import admin as image_admin_unit # 模块名导入（装配根口径）

        return image_admin_unit.ImageAdminBridge(
            _LOCAL_CONFIG_DIR / "image.local.yaml",
            tracked_path=paths.TRACKED_CONFIG_DIR / "image.yaml",
            reload_hook=(watcher.reload if watcher is not None else None),
            environ=os.environ,
            secrets_path=_LOCAL_CONFIG_DIR / "secrets.local.yaml",
        )
    except Exception as exc:  # noqa: BLE001 — 管理桥构造异常 = 管理面降级缺席（启动绿）
        logger.warning(
            "生图管理桥装配失败（/config/image 管理面降级缺席，照常启动）：{!r}", exc,
        )
        return None


async def _image_watch_loop(watcher, interval: float | None = None) -> None:
    """生图配置热更轮询：覆盖层改写/摘除数秒内换入换出 image_gen。
    单次 poll 异常只记日志（热更是增强面，永不连坐核心组）。"""
    from src.image import admin as image_admin_unit

    period = image_admin_unit.POLL_INTERVAL_S if interval is None else interval
    while True:
        await asyncio.sleep(period)
        try:
            watcher.poll()
        except Exception as exc:  # noqa: BLE001
            logger.warning("生图配置热更轮询失败（保持当前状态）：{!r}", exc)


def _load_web_params() -> dict:
    """首连前有界缓冲两键（load_speech_config().params["web"] → WebAdapter
    render_buffer_s / render_buffer_frames kw）。装载失败 / 段缺席 = {}（适配器出厂默认）。"""
    try:
        from src.speech.providers import load_speech_config

        web = load_speech_config().params.get("web")
    except Exception as exc:  # noqa: BLE001 — 配置坏 = 出厂默认（降级绿）
        logger.warning("speech params.web 装载失败，首连缓冲取出厂默认：{!r}", exc)
        return {}
    if web is None:
        return {}
    return {"render_buffer_s": web.render_buffer_s,
            "render_buffer_frames": web.render_buffer_frames}


def _load_asr_params():
    """实时 ASR 上行三键（load_speech_config().params["asr"] → WebAdapter
    asr_params=）。装载失败 = None（适配器回落出厂默认，降级绿）。"""
    try:
        from src.speech.providers import load_speech_config

        return load_speech_config().params.get("asr")
    except Exception as exc:  # noqa: BLE001 — 配置坏 = 出厂默认（不炸装配）
        logger.warning("speech params.asr 装载失败，上行识别取出厂默认：{!r}", exc)
        return None


def _load_speech_params():
    """句级流式 TTS 参数（load_speech_config().params["tts"] → web 适配器
    speech_params=）。任何装载失败 = None（适配器回落出厂默认，降级绿——TTS 客户端
    的版本拒绝/降级语义仍由 _build_speech_tts 承担，本函数不重复抛）。"""
    try:
        from src.speech.providers import load_speech_config

        return load_speech_config().params.get("tts")
    except Exception as exc:  # noqa: BLE001 — 参数缺席 = 出厂默认（不炸装配）
        logger.warning("speech 句级流式参数装载失败（回落出厂默认）：{!r}", exc)
        return None


def _build_speech_asr():
    """speech 配置装载 + ASR 客户端构造（装配契约——_build_
    speech_tts 约定同型）。

    配置坏/roles.asr 缺席 → asr_client=None 照常启动（降级绿；/audio 端点
    503 声明式缺席，/chat 与 TTS 零连坐）。：装配根 main → speech 是
    唯一导入方向（web 适配器经构造注入鸭子面不 import speech）。"""
    try:
        from src.speech.providers import build_asr_client, load_speech_config

        return build_asr_client(load_speech_config())
    except config_version.ConfigVersionError:
        raise  # 版本拒绝不是可降级的配置缺席
    except Exception as exc:  # noqa: BLE001 — 配置坏 = 降级缺席（不炸装配）
        logger.warning("speech 配置装载失败（ASR 降级缺席，照常启动）：{!r}", exc)
        return None


def _build_ingest_knowledge_store(data_root):
    """`--ingest-now` 的知识集合面装配：与服务器同一 PostgreSQL 存储。"""
    from src.knowledge.pg_collections import build_knowledge_collections

    return build_knowledge_collections(data_root)


def _ingest_root_overlaps_data_root(data_root, ingest_root) -> bool:
    """摄取根与数据根是否重叠（相等或任一为另一的父目录）。

    重叠时摄取会读到/写穿数据根（T0 事件、资产、派生 state 都在数据根），
    必须拒绝而非继续跑（规格要求「拒绝或明确阻止启动」）。
    """
    try:
        data = Path(data_root).resolve()
        root = Path(ingest_root).resolve()
    except OSError:  # 路径不可解析：交给后续正常可达性检查
        return False
    return data == root or root in data.parents or data in root.parents


def _resolve_ingest_root(cfg) -> Path | str:
    """`knowledge.ingest.root` → 绝对路径：授权只读白名单与
    `_build_ingest_scheduler` 共用同一归一口径，避免两处分别算出不同的摄取根。

    空配置 = 声明式未配置，返回空串；相对路径以仓库根为 base 归一（装配归一，避免随进程 cwd 漂移）。
    """
    root_text = str(getattr(cfg, "root", "") or "").strip()
    if not root_text:
        return ""
    root_path = Path(root_text).expanduser()
    if not root_path.is_absolute():
        root_path = Path(_REPO_ROOT) / root_path
    return root_path


def _build_ingest_scheduler(data_root, *, collections=None, asr_client=None, writer=None,
                            after_sync=None, registry=None):
    """摄取调度装配（装配根唯一认识 knowledge.schedule 的点）。

    `knowledge.ingest.root` 为空 = 声明式未配置（调度器零摄取）；相对路径
    以仓库根为 base 归一为绝对路径（Ingestor 构造约定：装配归一，
    避免随进程 cwd 漂移）。

    生产链：白名单子目录 + `knowledge.libraries` 名称/策略构造
    `LibraryRegistry` 并注入 `IngestIndexer`；`LibraryReconciler` 在每轮摄取
    后按目录事实落库事件；`IngestIndexer` 消费删除与库退役事件，摘除索引投影。
    `collections` 是知识集合面（PG），`indexer` 仅在它在场时构造；`--ingest-now`
    也传入同一知识集合面（手动链同样投影/删除摘除）。

    `registry`：调用方已构造的摄取库登记表（`_build_ingest_library_registry`）。
    服务进程传入与授权目录、读取闸共用的那一个实例，对账器每轮 `sync()` 的新库、改名与
    退役因此对三方同时可见；缺省（`--ingest-now` 手动命令，没有授权装配）自己按同一口径
    构造一份。
    """
    cfg = knowledge_unit.load_ingest_config()
    ingest_root = _resolve_ingest_root(cfg)
    if ingest_root and _ingest_root_overlaps_data_root(data_root, ingest_root):
        # 摄取根与数据根重叠（含父子目录）→ 拒绝启动/摄取。
        raise RuntimeError(
            "knowledge.ingest.root 与数据根重叠（含父子目录）：拒绝启动/摄取"
            "（请把摄取根移到与数据根无关的目录）"
        )
    if registry is None:
        registry = _build_ingest_library_registry(data_root, cfg)
    reconciler = knowledge_unit.LibraryReconciler(
        data_root,
        ingest_root,
        whitelist=cfg.whitelist,
        policies=cfg.libraries,
        registry=registry,
        config_provider=knowledge_unit.load_ingest_config,
        storage=writer,
    )
    indexer = (
        knowledge_unit.IngestIndexer(
            data_root, collections, library_registry=registry,
            policies=cfg.libraries, after_sync=after_sync,
        )
        if collections is not None else None
    )
    return knowledge_unit.IngestScheduler(
        data_root,
        ingest_root,
        asr_client=asr_client,
        backfill_limit=cfg.backfill_limit,
        whitelist=cfg.whitelist,
        blacklist=cfg.blacklist,
        indexer=indexer,
        library_registry=registry,
        reconciler=reconciler,
        writer=writer,
    )


def _merge_ingest_reports(first, second):
    """合并手动命令内「稳定窗基线 + 确认」两轮报告。

    动作计数求和（基线轮只可能产生删除；新文件摄取在确认轮）；跳过分型
    取确认轮（基线轮的 stable_window 是命令内实现细节，不向用户混报）；
    维护错误/逐文件明细保留两轮（投影失败在任一轮都要可见）。
    """
    if first is None:
        return second
    if second is None:
        return first
    for name in ("ingested", "updated", "deleted", "failed", "extracted"):
        try:
            setattr(
                second, name,
                int(getattr(first, name, 0) or 0)
                + int(getattr(second, name, 0) or 0),
            )
        except (AttributeError, TypeError, ValueError):
            continue
    errors = getattr(second, "errors", None)
    if isinstance(errors, list):
        errors[:0] = list(getattr(first, "errors", []) or [])
    details = getattr(second, "details", None)
    if isinstance(details, list):
        details[:0] = list(getattr(first, "details", []) or [])
    return second


def _ingest_now() -> None:
    """手动触发摄取（`main --ingest-now`；`--refine-now` 先例同型）。

    - 互斥由 IngestScheduler 提供：进程内锁 + data_root 跨进程 OS 锁；
      另一进程持锁 → 返回 in_progress，不重入不扫描；
    - 单次命令闭环：同一调用内跑「稳定窗基线 + 确认」两扫，新 md/
      音频一次命令内产 INGESTED + 指纹 + 向量条目（夜间/自动摄取仍保留
      稳定窗语义）；
    - 生产装配：同一 PG 知识集合面/IngestIndexer 注入组合根；
      手动链驱动库对账、索引投影与删除摘除，不执行夜间灵魂演化（向量补嵌在
      下一次服务启动的增量 reindex 完成，期间 BM25 检索可用）；
    - 维护段失败不抛错，报告 errors 可读（含 `indexer_sync`）；输出本轮
      计数 + 进度视图 + 维护错误。
    """
    _check_runtime_profile()
    _preflight_config_versions()
    setup_logging()
    _load_dotenv()
    from src.projections.conversations import message_view
    from src.storage.config import apply_storage_defaults, build_event_store

    apply_storage_defaults()
    writer = build_event_store(_DATA_ROOT, message_view=message_view)
    asr_client = _build_speech_asr()
    knowledge_collections = _build_ingest_knowledge_store(_DATA_ROOT)
    scheduler = _build_ingest_scheduler(
        _DATA_ROOT, collections=knowledge_collections, asr_client=asr_client,
        writer=writer,
    )
    report = None
    for _round in range(2):
        result = scheduler.trigger_manual()
        if result.get("status") != "done":
            if report is None:
                print("摄取轮进行中（另一进程持锁）：请稍后重试")
                return
            print("第二轮确认遇忙（另一进程持锁）：已报告首轮结果")
            break
        report = _merge_ingest_reports(report, result.get("report"))
    if report is not None:
        print(
            "摄取轮完成：成功 {ingested} / 更新 {updated} / 删除 {deleted} / "
            "失败 {failed} / 跳过 {skipped}".format(
                ingested=getattr(report, "ingested", 0),
                updated=getattr(report, "updated", 0),
                deleted=getattr(report, "deleted", 0),
                failed=getattr(report, "failed", 0),
                skipped=getattr(report, "skipped", 0),
            )
        )
        reasons = getattr(report, "skipped_reasons", {}) or {}
        detail = ", ".join(
            f"{key}={value}" for key, value in sorted(reasons.items()) if value
        )
        if detail:
            print(f"跳过原因：{detail}")
        errors = getattr(report, "errors", []) or []
        if errors:
            print("维护错误：" + "; ".join(str(item) for item in errors))
    view = scheduler.status()
    progress = view.get("backfill") or {}
    print(
        "摄取模式={mode} 进度={consumed}/{total} 暂停={paused} 批次={batch}".format(
            mode=view.get("mode"),
            consumed=progress.get("consumed", 0),
            total=progress.get("total", 0),
            paused=progress.get("paused", False),
            batch=progress.get("batch_id") or "-",
        )
    )
    if view.get("mode") == "backfill":
        print("backfill 未完成：再次执行 --ingest-now 继续下一批")


def _load_companion_config():
    """companion 配置装配期装载（装配契约）。

    enabled:false / 配置缺席 / 配置坏 → None = 全部跳过（零接线零开销——出厂
    关闭）。装配根 main → companion 是允许的导入方向：注入走 web 适配器的
    companion_config 属性 setter；适配器缺省自装载同根同源的配置，是本缝的
    回退面。"""
    try:
        from src.companion import load_companion

        cfg = load_companion()
    except Exception as exc:  # noqa: BLE001 — 配置坏 = 形象面降级缺席（不炸装配）
        logger.warning("companion 配置装载失败（形象面降级缺席，照常启动）：{!r}", exc)
        return None
    if not cfg.get("enabled"):
        logger.info("companion 出厂关闭（enabled=false）——形象面零接线零开销")
        return None
    logger.info(
        "companion 已装配（enabled=true，active_skin={!r}）——落流钩子"
        "经 kernel 通用后处理注册面接线", cfg.get("active_skin"),
    )
    return cfg


def _wire_multichannel_sensory(writer, queue, brain, mcp_bridge=None,
                               tts_client=_SPEECH_UNSET, asr_client=_SPEECH_UNSET,
                               provider_admin=None, speech_admin=None, image_admin=None,
                               vision_client=None, chat_vision_probe=None,
                               guard=None,
                               ingest_scheduler=None,
                               confirm_flow=None, refinement_runtime=None,
                               quality_sources=None, sensitive_governance=None, sensitive_assets=None,
                               accounting_service=None, asset_store=None,
                               conversation_index_status=None, library_access=None,
                               summary_refiner=None,
                               setup_status_source=None,
                               library_service=None, gallery_service=None,
                               trash_service=None,
                               notes_service=None, intention_view=None,
                               knowledge_events=None,
                               backup_service=None):
    """web 感官装配（生命周期为工厂形态）。

    tts_client/asr_client：语音客户端直通参——装配根（_amain）已把
    speech 装载提前到装配期无条件执行（播种先行 + 装载衔接），
    经此传入避免 web 分支二次装载；哨兵缺省 = 本函数内部自建。

    返回 (renderer_pairs, sensory_factories)：
    - renderer_pairs：[(channel, 消费者)]——渲染注册表素材。注册权在装配根，
      初始注册由 _amain 在任何感官启动前完成（时机不变）；
      kernel 原地重建时由 kernel 工厂对重建实例重新挂载（注册表是实例属性）。
    - sensory_factories：serve 任务工厂（零参，进停机哨兵感官组）——构造在
      装配期、起任务在哨兵内（感官死亡全员收尾，无重建）。
    未启用/依赖缺失 = 零装配（HTTP/WS 面不导入 fastapi/uvicorn）。
    监听 host 透传：ASSISTANT_WEB_HOST，缺省
    "127.0.0.1" 保持安全缺省——真机局域网验证显式设 0.0.0.0。

    mcp_bridge：MCP 通用桥注入（mcp 管理端点族；缺席 = /mcp 端点族
    503 声明式缺席——web 不再探测进程活动桥）。
    provider_admin：provider 管理桥注入（config/providers|roles 管理
    端点族 + GET /config providers 键；缺省 None = 端点族 503 声明式缺席、
    providers 键回落配置视图名清单——启动绿）。
    speech_admin：语音管理桥注入（config/speech 管理端点族九路；
    缺省 None = 端点族 503 声明式缺席——启动绿）。
    vision_client / chat_vision_probe：/images 图片入站的 vision 角色
    客户端与 chat 视觉能力零参探针（缺省 None = vision 缺席 ∧ 判定非视觉 →
    /images 503 声明式缺席——启动绿）。
    guard：轮内注入护栏检测器（/knowledge/files 图片资料 caption 入库前的
    注入核验同素材——web 适配器实例属性注入；缺省 None = 核验降级放行 +
    日志，资料主路零影响——启动绿）。
    conversation_index_status：对话原文索引状态的零参数据源（RecallService.status）——
    注入 web 适配器 conversation_index_source，/recall/status 据此出可选键
    conversation_index；缺省 None（原文库装配降级）= 不出该键，端点零破坏。
    library_access：库级 AI 访问授权（src.knowledge.access.LibraryAccess）；
    注入 web 适配器 _library_access，/knowledge/access 与
    GET /knowledge/libraries 的 ai_access 据此工作；缺省 None = 授权面
    unavailable，ai_access 一律 false。
    summary_refiner：A8 中档资料摘要模型（鸭子面 async refine(title, text)）；
    缺省 None = 只用规则摘要（默认关闭，上传行为不变）。
    intention_view：kernel 与 clock 共用的唯一意图投影实例（/intentions/overview
    只读总览的数据源；缺省 None = 端点 503 state_unreadable）。
    """
    renderer_pairs: list[tuple[str, object]] = []
    factories: list = []
    if _enabled("ASSISTANT_ENABLE_WEB"):
        from src.adapters import web as web_unit
        from src.speech.sentence import flush_remainder, split_sentences

        web_host = _str_env("ASSISTANT_WEB_HOST", "127.0.0.1")
        web_sensory = web_unit.WebAdapter(
            writer, queue, brain, mcp=mcp_bridge, #  MCP 面
            tts_client=(
                _build_speech_tts() if tts_client is _SPEECH_UNSET else tts_client
            ), #  语音出站（None = 降级缺席； 装配根直通优先）
            assets_root=_DATA_ROOT,  # brand/、avatars/ 目录所在的数据根；资产字节只经 asset_store 读写
            asset_store=asset_store,
            asr_client=(
                _build_speech_asr() if asr_client is _SPEECH_UNSET else asr_client
            ), #  语音入站（None = /audio 503 声明式缺席；同上）
            speech_params=_load_speech_params(), #  句级流式四键（None = 出厂默认）
            **_load_web_params(), #  首连前缓冲两键（params.web；缺席 = 出厂默认）
            asr_params=_load_asr_params(), #  实时 ASR 上行三键（params.asr；None = 出厂默认）
            sentence_splitter=split_sentences, #  切句器鸭子注入（adapters 零 import speech）
            sentence_remainder=flush_remainder,
            provider_admin=provider_admin, #  模型渠道管理面（None = 503 缺席）
            speech_admin=speech_admin, #  语音渠道管理面（None = 503 缺席）
            image_admin=image_admin, #  生图渠道管理面（None = 503 缺席）
            vision_client=vision_client, #  图片转写（None = vision 角色缺席）
            chat_vision_probe=chat_vision_probe, #  chat 视觉能力探针（503 双缺面）
            ingest_scheduler=ingest_scheduler, # `/ingest-status` 只读快照源
            confirm_flow=confirm_flow, # interactive_action 配对确认消费面
            accounting_service=accounting_service,
            summary_refiner=summary_refiner, # A8 中档资料摘要模型（None = 规则版）
            setup_status_source=setup_status_source, # 首次安装配置状态（None = 不探测）
            library_service=library_service, # A9a 库实体面（None = 端点 503）
            gallery_service=gallery_service, # A9a 图库面（None = 端点 503）
            trash_service=trash_service, # 统一最近删除回收站（None = 端点 503）
            notes_service=notes_service, # AI 文档区只读面（None = /notes 不注册）
            intention_view=intention_view, # 待办/日程只读总览（None = 503 缺席）
            knowledge_events=knowledge_events, # 生命周期事件（资料上传/删除落账）
        )
        _speech_diag_doc = _speech_merged_doc_for_diag(speech_admin)
        _apply_speech_unavailable_diag(
            web_sensory, "asr", getattr(web_sensory, "_asr_client", None), _speech_diag_doc)
        _apply_speech_unavailable_diag(
            web_sensory, "tts", getattr(web_sensory, "_tts_client", None), _speech_diag_doc)
        if refinement_runtime is not None:
            web_sensory.soul_operations = refinement_runtime.soul_operations
        companion_cfg = _load_companion_config() #  装配期装载（enabled:false → None = 零注入）
        if guard is not None:
            #  图片资料 caption 注入护栏：与 kernel 轮内检测同素材
            # （guard 缺席 = None → 不设置，web 侧核验降级放行——启动绿）
            web_sensory.guard = guard
        if conversation_index_status is not None:
            web_sensory.conversation_index_source = conversation_index_status # /recall/status 键 conversation_index
        if library_access is not None:
            web_sensory._library_access = library_access # /knowledge/access 与 /knowledge/libraries 的 ai_access
        for _name, _runner in (quality_sources or {}).items():
            setattr(web_sensory, _name, _runner) # 能力声明/向量空间/精排注入缝
        if sensitive_governance is not None:
            web_sensory.sensitive_governance = sensitive_governance # 敏感治理控制面
        if sensitive_assets is not None:
            web_sensory.sensitive_assets_source = sensitive_assets # 受管理资产盘点
        web_sensory.proactive_status_source = _proactive_status_source() #  /monitor/proactive
        web_sensory.backup_admin = backup_service  # 服务端备份管理面（None = /backup* 503）
        #  认证面装配：ASSISTANT_API_TOKEN 透传——缺席/空串 = 未配置
        # （loopback 豁免 + 非本机声明式拒绝，功能降级哲学）；远程接入必填
        web_sensory.api_token = _str_env("ASSISTANT_API_TOKEN", "") or None
        #  CORS 白名单装配：逗号分隔 → strip → 空段过滤；出厂空 =
        # 不挂 CORSMiddleware（零跨源头）——客户端独立 origin 的进阶场景才配置
        web_sensory.cors_origins = [
            seg.strip()
            for seg in _str_env("ASSISTANT_WEB_CORS_ORIGINS", "").split(",")
            if seg.strip() and seg.strip() != "*"
        ]
        if companion_cfg is not None:
            web_sensory.companion_config = companion_cfg  # 形象面注入（落流钩子接线复判幂等 + descriptor/帧数据面）
        # 意图变更通知卡片：添加/取消安排落账后经工具运行时面推 WS 帧到在线连接
        #（web 未启用/适配器无该能力时没有可推的连接，不绑也不影响落账）
        notice_publisher = getattr(web_sensory, "publish_intention_notice", None)
        if callable(notice_publisher):
            tools_builtin.bind(notice_publisher=notice_publisher)
        renderer_pairs.append(("web", web_sensory))

        def web_factory() -> asyncio.Task:
            return asyncio.create_task(
                web_sensory.serve(host=web_host, port=_int_env("ASSISTANT_WEB_PORT", 8800)),
                name="web-sensory",
            )

        factories.append(web_factory)
        logger.info(
            "web 感官已装配（host {}，端口 {}）",
            web_host, _int_env("ASSISTANT_WEB_PORT", 8800),
        )
    return renderer_pairs, factories


async def _supervise(core_factories, sensory_factories, mailbox) -> None:
    """停机哨兵（监督分级）：core/sensory 是零参工厂列表（核心位工厂接收
    mailbox 位置参）、mailbox 是共享信箱。监督分组语义：
    - 核心位（kernel/clock/diary）死亡（异常或退出）→ 原地重建：同槽位工厂
      再调、同一信箱对象重传（重建实例 recover 随 run() 重跑，折叠态/在途轮
      由 T0 完成度补齐——kernel 故障 ≠ 摄取停摆）；重建计数 ≤3（初始实例不计），
      超限全员停机（数据神圣方向：无限重启会掩盖系统性故障）；
    - 感官位（web serve）死亡（退场或异常）→ 全员收尾（退场即停机信号）。

    Ctrl-C 走同一出口：SIGINT → 主协程在 await 点收 CancelledError → finally
    全取消 → asyncio.run 抛 KeyboardInterrupt → main 捕获退出。异常退场的任务
    先留痕（停机原因可见），收尾一律 return_exceptions（停机路径不二次抛）。
    """
    sensory_tasks: list[asyncio.Task] = []
    slots: list[dict] = []
    try:
        # 感官位一次创建（不重建）；核心位逐槽位持有（重建只发生在同槽位内）
        sensory_tasks = [factory() for factory in sensory_factories]
        slots = [
            {"factory": factory, "task": factory(mailbox), "rebuilds": 0}
            for factory in core_factories
        ]
        while True:
            every = [slot["task"] for slot in slots] + sensory_tasks
            if not every:
                return
            done, _ = await asyncio.wait(every, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                slot = next((s for s in slots if s["task"] is task), None)
                if slot is None:
                    # 感官位退场（异常死亡或退出）→ 全员收尾（现状语义）
                    if not task.cancelled() and task.exception() is not None:
                        logger.error(
                            "感官任务异常终止（触发全员停机）：{!r}", task.exception()
                        )
                    else:
                        logger.info("感官任务退场（收尾），触发全员停机")
                    return
                # 核心位死亡 → 原地重建（同一信箱对象重传工厂，recover 随 run 重跑）
                if not task.cancelled() and task.exception() is not None:
                    logger.error(
                        "核心位任务异常终止，原地重建（第 {}/{} 次重建）：{!r}",
                        slot["rebuilds"] + 1, _CORE_REBUILD_LIMIT, task.exception(),
                    )
                else:
                    logger.warning(
                        "核心位任务退出，原地重建（第 {}/{} 次重建）",
                        slot["rebuilds"] + 1, _CORE_REBUILD_LIMIT,
                    )
                if slot["rebuilds"] >= _CORE_REBUILD_LIMIT:
                    logger.error(
                        "核心位重建计数超限（{} 次），全员停机（数据神圣方向）",
                        _CORE_REBUILD_LIMIT,
                    )
                    return
                slot["rebuilds"] += 1
                slot["task"] = slot["factory"](mailbox)
    finally:
        tasks = [slot["task"] for slot in slots] + sensory_tasks
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _build_event_runtime():
    """创建当前 PG 事件存储与可销账信箱；配置或连接失败时启动失败。"""
    from src.projections.conversations import message_view
    from src.storage.config import build_event_store
    from src.storage.pg_event_store import OutboxQueue

    writer = build_event_store(_DATA_ROOT, message_view=message_view)
    return writer, OutboxQueue(writer)


async def _backfill_spool(writer) -> int:
    """启动回灌（防线②补偿半）：spool 非空 → 逐条经
    事件写入口（writer）正常 append 回灌（归属日 = 事件 ts 日历日，链随写续接）。

    - 重复回灌（恢复后二次启动/渠道重发）由 events 表对 event_id 与
      content_hash 的唯一约束拒绝（append 抛 DuplicateEventError），记日志后
      跳过该条、不计入回灌条数——不炸不停机，零重复落盘；
    - 主日志仍不可写（OSError）→ 留日志、剩余事件保留 spool 待下次启动重试
      （事件本身无损——spool 源文件不自动删）；
    - 回灌发生在启动编排、先于任何常驻任务启动——与 recover"扫描只属于启动
      时刻"同纪律，无并发窗口；
    - 回灌成功留操作日志（条数）；返回成功回灌条数。
    """
    if spool_unit.spool_is_empty(_DATA_ROOT):
        return 0
    backfilled = 0
    for event in spool_unit.iter_spool(_DATA_ROOT):
        try:
            await writer.append(event)
        except DuplicateEventError:
            logger.bind(event_id=event.event_id).info(
                "spool 回灌：事件库已有相同 event_id 或 content_hash，跳过重复事件（event_id={}）",
                event.event_id,
            )
        except OSError as exc:
            logger.warning(
                "spool 回灌：主日志仍不可写，剩余事件保留 spool 待下次启动重试"
                "（event_id={}）：{!r}", event.event_id, exc,
            )
            break
        else:
            backfilled += 1
    logger.info(
        "spool 回灌完成：{} 条事件经主日志 append 落账（重复事件被唯一约束拒绝并跳过，"
        "源文件不自动删）", backfilled,
    )
    return backfilled


async def _amain() -> None:
    _check_runtime_profile()  # 身份/路径校验先于任何写盘（含日志 sink）
    _preflight_config_versions()  # 配置版本预检：未来版本拒绝启动（同样先于任何写盘）
    _acquire_runtime_lock()  # 生产身份：单写者（与 delivery.py snapshot 互斥）
    setup_logging()
    _load_dotenv()  # .env 自举：先于一切环境变量消费（provider 密钥/感官开关）
    # 存储配置：校验显式开关（只接受 PostgreSQL）并写回缺省值。
    from src.storage import config as storage_config
    from src.storage.config import apply_storage_defaults

    apply_storage_defaults()
    storage_settings = storage_config.resolve_storage_config()
    # 服务端内置备份：在启动任何业务/DB 服务之前先执行待恢复任务（若存在）。
    from src.storage.server_identity import get_or_create_server_id

    get_or_create_server_id(_DATA_ROOT)
    from src.backup.service import BackupService

    restart_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    backup_service = BackupService(
        data_root=_DATA_ROOT,
        dsn=storage_settings.dsn,
        schema=storage_settings.schema,
        local_configs_dir=_LOCAL_CONFIG_DIR,
        tracked_configs_dir=paths.TRACKED_CONFIG_DIR,
        log_dir=paths.log_dir(),
        now_fn=clock_unit._default_now,
        restart_callback=lambda: loop.call_soon_threadsafe(restart_event.set),
    )
    startup_restore_result = backup_service.startup_restore()
    if startup_restore_result.get("performed"):
        logger.info("启动前备份恢复已执行：{}", startup_restore_result)
    _warn_config_not_writable()  # 只告警：提前暴露只读 .env / 配置目录，不等保存时 500
    _seed_soul_defaults()  # soul 首启播种：soul.example → data/soul（只补缺不覆盖）
    # 提炼运行状态镜像：上次进程遗留的 running 视为中断（重启不会继续上一轮）。
    from src.common import refine_status as refine_status_unit

    refine_status_unit.clear_stale(_DATA_ROOT)
    writer, queue = _build_event_runtime()
    _ensure_names_at_startup()
    # 本地目录资产存储只装配一次，Web、主模型上下文与工具共享。
    from src.storage import select_asset_store

    asset_store = select_asset_store(data_root=_DATA_ROOT)
    tools_builtin.bind(root=_DATA_ROOT, asset_store=asset_store)
    # AI 文档区（AI 的笔记）：存储根 data/notes/，构造零副作用（不建目录）。
    # 装配失败不拦启动：工具返回「笔记区未接入」、/notes 端点不注册。
    notes_store = None
    try:
        from src.notes import NotesStore

        notes_store = NotesStore(_DATA_ROOT)
        tools_notes.bind(store=notes_store)
    except Exception as exc:  # noqa: BLE001 — 笔记面缺席降级，不拦启动
        logger.warning("AI 文档区装配失败（notes_* 工具与 /notes 端点缺席）：{!r}", exc)
    soul_renderer = soul_render_unit.SoulRenderer(_DATA_ROOT / "soul") # 辐条①真灵魂
    # 内置账本由 HTTP 与 AI 工具共享同一 SQLite 文件；失败只降级账本功能。
    accounting_service = None
    try:
        from src.accounting import AccountingService
        from src.tools import accounting_tools

        accounting_service = AccountingService(_DATA_ROOT)
        accounting_tools.bind(service=accounting_service)
    except Exception as exc:  # noqa: BLE001 — 不影响对话主链路启动
        logger.warning("账本服务装配失败（账本 HTTP/工具降级）：{!r}", exc)

    # executor/dialogue_executor 的构造移到 library_access 就绪之后（见下方
    # "read_file/list_files 的实际工具执行边界"注释）：主执行器需要带上
    # LibraryReadGate 访问闸，而它依赖 library_access 与只读 LibraryRegistry。
    intention_view = _build_intention_view(_DATA_ROOT) # 唯一意图投影（kernel 与 clock 共用）
    scheduled_task_view = _build_scheduled_task_view(_DATA_ROOT) # 唯一定时任务投影（006-scheduled-task-decouple）
    # 启动回灌（防线②补偿半）：spool 非空 → 先于任何常驻任务启动、也先于
    # LLM 栈装配（回灌只依赖 writer——配置面故障不拦数据归位，下次启动重复回灌的
    # 事件被唯一约束拒绝并跳过）经主日志 append 交还档案——回灌完成后才开始消费
    # （无并发窗口）
    await _backfill_spool(writer)
    # provider 管理桥装配：先于 LLM 栈——角色客户端兜底装载需要
    # 合并视图；构造零网络零外呼，异常降级 None（/config 管理端点族 503 声明式
    # 缺席，启动绿）。cells 槽位闭包：kernel/soul_refiner/web 装配完成后回填解引用。
    pa_cells: dict = {"bridge": None, "kernel": None, "soul_refiner": None, "web": None,
                      "vision": None, "embedding": None, "reranker": None,
                      "recall_indexer": None, "knowledge_retriever": None,
                      "task_llm": None, "guard": None,
                      "library_generation_cache": None}
    provider_admin = _build_provider_admin_bridge(pa_cells)
    pa_cells["bridge"] = provider_admin
    # 语音管理桥装配（姊妹卡）：构造零网络零外呼，异常降级 None
    # （/config/speech 端点族九路 503 声明式缺席，启动绿）。cells 槽位闭包：
    # web 适配器装配完成后回填——热载换入目标 = 槽位所指活适配器。
    sa_cells: dict = {"bridge": None, "web": None}
    speech_admin = _build_speech_admin_bridge(sa_cells)
    sa_cells["bridge"] = speech_admin
    # LLM 栈装配（回灌之后）：真实 provider 客户端（chat、灵魂演化、任务环等角色）
    # 启动期守卫：routing.enabled=true 而路由消费者未实现 → 进程拒绝启动
    # （防误开——开关有守卫不是摆设；段缺席默认关闭）
    llm_providers.load_routing_config()
    _load_provider_registry() # 服务商注册表装配期读表冻结（缺失/损坏 = 拒绝启动 + 日志）
    # 对话原文、知识文档/chunk 与向量都走 PostgreSQL；装配失败向上抛，由启动失败关闭。
    embedding_client = _build_embedding_client(provider_admin)
    # 对话原文库：与知识库同一 PG 与 embedding 客户端；装配失败只降级
    # （回忆工具返回未接入文案、/recall/status 不出 conversation_index），不阻断启动。
    recall_service, recall_indexer = _build_recall_runtime(storage_settings, embedding_client)
    # 知识面：/knowledge/files 资料、大文件域与 ingest 投影共用同一 PG 集合面。
    from src.knowledge.pg_collections import PgKnowledgeCollections

    knowledge_collections = PgKnowledgeCollections(
        storage_settings.dsn, schema=storage_settings.schema)
    kb = knowledge_unit.KnowledgeBase(knowledge_collections)
    reranker = _build_reranker(provider_admin) #  精排缝（客户端缺席 = 融合序直出）
    embedder_factory = _build_embedder_factory(provider_admin) # 向量空间按渠道/模型装配
    # 知识库/图库生命周期事件发射器（T0 审计；事件失败不反转业务操作）。
    from src.knowledge.lifecycle_events import LifecycleEvents

    lifecycle_events = LifecycleEvents(writer=writer)
    # 辐条②：启动期唯一检索器 = PG 知识域（向量空间管理与精排开关随它挂载）。
    # 主对话回忆对话原文走 conversation_search/conversation_read（上方对话原文库）。
    knowledge_retriever = _build_knowledge_retriever(
        reranker=reranker, embedding_client=embedding_client,
        embedder_factory=embedder_factory, events=lifecycle_events,
        embedder_enabled=_embedding_allowed_probe(provider_admin))
    pa_cells["knowledge_retriever"] = knowledge_retriever
    # 上传等写入后增量补嵌（ingest 投影除外，由夜间/手动索引链统一处理）。
    knowledge_collections.set_reindex_hook(knowledge_retriever.reindex)
    # 库级 AI 访问授权：目录 = 配置方案 ∪ 摄取登记表 ∪ diary ∪
    # PG 永久库；在 ContextBuilder 构造之前就绪（选库注入门禁需要它），随即跑一次
    # 首次初始化（记录已存在则不改动；暂时失败只记日志，由监督循环外的
    # _library_access_retry 在进程内退避重试）并重绑带授权过滤的工具后端。
    # 摄取库登记表只构造这一份（按目录事实裁剪，见 _build_ingest_library_registry）：
    # 授权目录、read_file/list_files 的 allow-list 与摄取调度器共用同一个实例，调度器
    # 每轮对账出的新库（嵌套子库、同级库）立刻对授权列表与读取闸可见，默认未授权。
    ingest_cfg = knowledge_unit.load_ingest_config()
    library_registry = _build_ingest_library_registry(_DATA_ROOT, ingest_cfg)
    library_access = _build_library_access(
        _DATA_ROOT, library_registry, knowledge_retriever.knowledge_store)
    init_status = None  # ensure() 抛了异常时保持 None：按暂时失败处理（见重试 scope）
    try:
        init_status = library_access.ensure()
        logger.info("知识库授权初始化：{}", init_status)
    except Exception as exc:  # noqa: BLE001 — 授权初始化异常不阻断启动
        logger.exception("知识库授权初始化异常，跳过本次，稍后在进程内重试：{!r}", exc)
    # 登记表首次读取要全量重放事件流：在线程里预热，免得每次启动后第一个
    # read_file/list_files 调用在事件循环里同步重放。
    await _warm_library_registry(library_registry)
    # file_search 授权槽位：KnowledgeBase 构造早于 library_access
    # 就绪，运行期经本槽位现查，不依赖构造期快照；长期大文件按 library_id 过滤，
    # 会话附件不受影响（见 KnowledgeBase._file_search_text 文档）。
    extension_unit.set_library_access(library_access)
    extension_unit.set_knowledge_search_backend(
        _knowledge_search_backend(knowledge_retriever, library_access))
    extension_unit.set_knowledge_read_backend(
        _knowledge_read_backend(knowledge_retriever.knowledge_store, library_access))
    # read_file/list_files 的实际工具执行边界：在 library_access 就绪之后构造，
    # 以便带上 allow-list 访问闸（LibraryReadGate）；白名单根只有数据根与已配置的
    # 摄取根（日记在 _DATA_ROOT/"diary" 之内，不需要第二个根；diary 子树本身的
    # 可读性由访问闸决定，不由"在不在白名单根内"决定）。
    ingest_root_for_access = _resolve_ingest_root(ingest_cfg)
    executor_allowed_roots = (
        (_DATA_ROOT, ingest_root_for_access) if ingest_root_for_access else (_DATA_ROOT,)
    )
    read_gate = tools_registry.LibraryReadGate(
        is_authorised=library_access.is_authorised,
        library_rows=library_registry.libraries,
        diary_dir=_DATA_ROOT / "diary",
        ingest_root=ingest_root_for_access or None,
    )
    executor = tools_registry.ToolExecutor(
        writer, base=_DATA_ROOT.parent, # 白名单基点 = 数据根父目录（缺省 仓库根）
        allowed_roots=executor_allowed_roots,
        blocked={
            "dispatch_task", "resolve_delivery",
            # 任务体只读笔记：写/建/移/删/恢复与清空回收站一律不给派发任务
            # （无人盯着用户可见区域，清空回收站不可逆）
            *(tools_notes.NOTES_TOOL_NAMES - tools_notes.NOTES_READ_TOOL_NAMES),
            # 图库工具只给主对话：任务体既不暴露也不执行
            *tools_gallery.GALLERY_TOOL_NAMES,
        },
        access_policy=read_gate,
    ) # 实际任务工具执行边界（对话控制动作硬隔离）
    dialogue_executor = tools_registry.ToolExecutor(
        writer,
        # A8：只读文件两件需要与任务执行体一致的物理根与库授权闸；意图五件
        # 由工具内部自行走确认流。白名单仍是主对话唯一暴露面。
        allowed_roots=executor_allowed_roots,
        base=_DATA_ROOT.parent,
        whitelist=_dialogue_tool_whitelist(),
        access_policy=read_gate,
        hidden_provider=_hidden_dialogue_tools(pa_cells),
    ) # 主对话只暴露接力控制动作 + 账本 + 回忆 + 知识 + 意图 + 只读文件 + 预算延期
    pa_cells.update(embedding=embedding_client, reranker=reranker,
                    recall_indexer=recall_indexer) # embedding 热载换入槽位（对话原文索引同步换入）
    client = _build_chat_client(provider_admin)  # models.yaml → OpenAI 兼容（缺模型 = 显式降级占位）
    # 当轮 chat 模型自述补绑给工具运行时面（补偿事件 model 键真值源，
    #  工具 append 领域事件的"谁在修正"审计面；bind 幂等，None 不覆盖）
    tools_builtin.bind(model=str(getattr(client, "model", "") or ""))

    def _library_plan(library_id: str | None):
        """当前生效知识库方案（配置每次读取；失败 = None，按无方案处理）。"""
        from src.knowledge.config import load_global_plan, load_library_plans

        try:
            plans = load_library_plans()
        except Exception as exc:  # noqa: BLE001 — 配置坏 = 无方案（不中断）
            logger.warning("知识库方案装载失败（按无方案）：{!r}", exc)
            return None
        key = str(library_id or "").strip()
        if key and key != "default" and key in plans:
            return plans[key]
        try:
            return load_global_plan()
        except Exception as exc:  # noqa: BLE001 — 全局方案坏 = 无方案（不中断）
            logger.warning("知识库全局方案装载失败（按无方案）：{!r}", exc)
            return None

    def _library_generation_client(library_id: str | None):
        """逐库生成角色客户端（role=chat/缺席/装配失败 → None=回落 chat；绑定停用
        → 未配置占位，不回落 chat）。"""
        plan = _library_plan(library_id)
        role = str(getattr(getattr(plan, "generation", None), "role", "") or "chat").strip()
        return _build_library_generation_client(
            role, pa=provider_admin, cache=_library_client_cache)

    _library_client_cache: dict[str, object] = {}
    pa_cells["library_generation_cache"] = _library_client_cache
    # 灵魂演化回看：对话原文库在场时才给灵魂演化开放只读回看
    # 工具；原文库缺席（recall_service is None）时不装配，refine.py 据此退回无
    # 回看单发并在材料里注明。
    soul_lookback = None
    if recall_service is not None:
        from src.soul.lookback import SoulLookback
        from src.tools.recall_tools import bound_service, soul_lookback_schemas

        soul_lookback = SoulLookback(bound_service, soul_lookback_schemas())
    # 灵魂演化管道：时钟每小时消费日记、03:33 旁路直调；soul_refiner 只注入时钟。
    from src.kernel import assembly as refinement_assembly
    refinement_runtime = refinement_assembly.build_refinement_runtime(
        writer=writer, soul_llm=_build_soul_client_for_service(provider_admin),
        diary_dir=_DATA_ROOT / 'diary',
        soul_review_llm=_soul_review_client_or_none(provider_admin),
        now_fn=clock_unit._default_now, queue=queue, intention_view=intention_view,
        lookback=soul_lookback,
        # 'diary' 未授权时灵魂演化不读日记正文（见 SoulRefiner 文档）；
        # library_access 已在上方就绪。
        diary_access_check=lambda: library_access.is_authorised("diary"),
        scheduled_task_view=scheduled_task_view)  # 到期扫描覆盖定时任务半边（006-scheduled-task-decouple）
    pa_cells["soul_refiner"] = refinement_runtime.soul_refiner #  热载换入槽位回填（灵魂管道私有位）
    #  运行时视觉降级标记（进程内，零落盘）：挂入能力判定 ① 层来源钩子
    from src.llm import capabilities as capabilities_unit

    vision_marks = capabilities_unit.RuntimeMarkStore()
    capabilities_unit.set_runtime_marks_source(vision_marks.snapshot)
    # A8 主动消息回流：最近一条 proactive 的只读注入源（全局每条一次）；
    # Kernel 的 ProactivePublisher 发布后 note，ContextBuilder 在下一轮 system 段读取。
    proactive_inbox = proactive_ring_unit.ProactiveInbox(writer)
    retrieval_defaults = retrieval_config_unit.load_retrieval_config()
    context_builder = context_unit.ContextBuilder(
        soul_renderer, tools=dialogue_executor,  # 主对话控制工具
        today_source=intention_view, # 第四固定注入源（今日视图 ≤500 token，与 history 8K 分账）
        asset_store=asset_store,
        native_image_probe=_chat_vision_probe(pa_cells, provider_admin),  # 读活 chat 绑定 + 运行时标记
        # pending 上传资料直接注入（不依赖模型是否检索）；已授权的知识库由主对话
        # 直调 knowledge_search/knowledge_read 按需检索；A8 零点击召回默认关闭，
        # 开启后只在未选库的轮对已授权库做小 k 检索（未授权库永不检索）。
        pending_source=lambda event: kb.pending_injections(),
        generation_plan_source=_library_plan,
        knowledge_retriever=knowledge_retriever,
        access_gate=library_access, # 选库未授权时不检索、不追加提示词
        proactive_source=proactive_inbox.active_note, # A8 主动消息只读回流
        auto_recall=retrieval_defaults.auto_recall,
        auto_recall_k=retrieval_defaults.auto_recall_k,
    )
    vision_reject_hook = _vision_reject_hook(vision_marks, pa_cells)
    # 轮内护栏：injection_guard 检测器（角色缺席/
    # 配置坏 = 降级缺席 + 日志）+ 确认流模板（dangerous_op 由 kernel 注册执行器；
    # config_change 占位）。
    guard = _build_guard(provider_admin) # 轮内注入检测（合并兜底；None = 降级放行）
    pa_cells["guard"] = guard # 热载/重建活槽位（停用换入 None 后 kernel_factory 读它）
    confirm_flow = kernel_guardrails_unit.ConfirmFlow()
    task_client = _build_task_runner_client(provider_admin) # 任务执行环客户端（缺席回落 chat）
    pa_cells["task_llm"] = task_client # 热载/重建/主动性编排活槽位（停用 = 占位）
    # 上下文压缩器：compress 角色客户端（未绑定经
    # _PA_ROLE_FALLBACKS 回退 chat）→ ContextCompressor 装配根构造一次（共享
    # 实例约定）——初始实例与 kernel_factory 重建实例共用同一压缩器。
    compress_client = _build_role_client_or_placeholder("compress", pa=provider_admin)
    compressor = compressor_unit.ContextCompressor(compress_client)
    # A8 中档资料摘要用模型（默认关闭）：仅在 knowledge.summary_model=true 且
    # compress 角色客户端在场时装配；规则摘要始终先生成，模型摘要后台替换。
    summary_refiner = None
    if (getattr(kb, "config", None) is not None
            and getattr(kb.config, "summary_model", False)
            and compress_client is not None):
        from src.knowledge.summary import ModelSummaryRefiner

        summary_refiner = ModelSummaryRefiner(compress_client)
    pa_cells["summary_refiner"] = summary_refiner # 热载换入槽位（与 compressor 同一 compress 客户端）
    # MCP 通用桥装配：配置驱动声明（tracked + 覆盖层合并）+
    # executor/confirm_flow 注入（confirm 闸在桥分发层挂接；自主环白名单零触碰
    # ——构造性隔离）。启动发现见 _amain 尾部（失败降级绿，不阻塞常驻任务）。
    mcp_bridge = tools_mcp_bridge.McpBridge(
        tools_mcp_bridge.load_server_configs(),
        executor=executor,
        confirm_flow=confirm_flow,
    )
    brain = kernel_unit.Kernel(
        writer,
        queue,
        client,
        context_builder,
        None, # 无缺省渲染器：渠道消费者缺席时静默丢弃（未启用 web 时仅核心位运行）
        tools=executor, # 接力执行模型的实际工具
        dialogue_tools=dialogue_executor, # 主对话工具：接力控制动作 + 账本 + 对话原文回忆 + 知识检索
        intention_view=intention_view, # 唯一意图视图（工具往返后刷新 + fired 消费）
        scheduled_task_view=scheduled_task_view, # 唯一定时任务视图（006-scheduled-task-decouple）
        guard=guard, # 轮内注入检测（None = 降级放行）
        confirm_flow=confirm_flow, # 高危动作确认流（web /chat interactive_action 经此确认；dangerous_op 由 kernel 注册 intention 执行器接通）
        task_llm=task_client, # 受限任务执行环 LLM（None = 回落对话客户端）
        compressor=compressor, # 上下文压缩器（装配根共享实例）
        vision_reject_hook=vision_reject_hook, #  原生图片 400 自降级标记
        generation_router=_library_generation_client, # 逐库生成角色
        proactive_inbox=proactive_inbox, # A8 主动消息回流（下一轮用户会话只读可见）
        save_images=_native_image_saver(asset_store), # 主模型自带生图：原生图片落资产
    )
    pa_cells["kernel"] = brain #  热载槽位预填（接线面原型；活实例由 kernel_factory 在创建点回填覆盖）
    # web 感官（工厂形态）：环境变量显式开启；
    # 渲染注册表装配期注册（先于任何感官启动——初始实例 + 重建实例同素材），
    # serve 任务工厂进停机哨兵感官组
    # 语音装配（speech.local.yaml 首启播种先行 + speech 装载提前到
    # 装配期无条件执行——首启即播种即装载的是生成物（装载衔接）；
    # client 构造是零 IO 面，配置缺席/坏 = 降级 None，web 未开启时客户端闲置
    # 无害，基础对话环零影响）
    # 出厂模板在只读发布树；首启覆盖层必须写入可写的本机配置目录。
    _seed_speech_local(_LOCAL_CONFIG_DIR)
    image_watcher = _build_image_watcher() #  生图第三族（None 客户端 = image_gen 不注册）
    image_admin = _build_image_admin_bridge(image_watcher)
    vision_client = _build_vision_client(provider_admin) #  第七角色（缺席 = None）
    pa_cells["vision"] = vision_client
    _sync_look_image(pa_cells) # 视觉能力在场 → look_image 注册（缺席不注册）
    tts_client = _build_speech_tts() #  语音出站（None = 降级缺席）
    asr_client = _build_speech_asr() #  语音入站（None = /audio 503 声明式缺席）
    # 摄取调度装配（knowledge.ingest 配置；空 root = 声明式未配置）。
    # 与 clock 的 03:33 旁路经鸭子可调用接线：先摄取 → indexer.sync → 灵魂演化。
    ingest_scheduler = _build_ingest_scheduler(
        _DATA_ROOT, collections=knowledge_collections, asr_client=asr_client,
        writer=writer, after_sync=knowledge_retriever.reindex,
        registry=library_registry) # 与授权目录、读取闸同一个登记表（对账结果即时可见）
    # 敏感来源治理控制面（只定位与登记，不执行任何破坏性动作；写面只经认证 HTTP 入口）。
    sensitive_service, sensitive_assets = _sensitive_sources(
        storage_settings, refinement_runtime)
    # A9a 知识库实体面与图库面：库表（PG）+ 只读并集（配置方案 / 摄取登记表 /
    # PG 里出现过的库）+ 逐库索引状态与重建（复用检索器 reindex，只重建指定库）。
    # 逐库 embedding：库实体面直接拿向量空间服务解析有效空间（绑定/继承/重建）。
    # 装配失败 = 新端点族 503 声明式缺席，既有资料面与对话零影响（降级绿）。
    embedding_admin = getattr(knowledge_retriever, "embedding_admin", None)
    library_service = None
    gallery_service = None
    trash_service = None
    try:
        from src.knowledge.catalog import LibraryService, LibraryStore
        from src.knowledge.gallery import GalleryService, GalleryStore
        from src.knowledge.trash import TrashService, TrashStore

        knowledge_store = knowledge_retriever.knowledge_store
        library_store = LibraryStore(knowledge_store.dsn, schema=knowledge_store.schema)
        # 统一最近删除回收站：资料/图库/自建库删除进 data/knowledge_trash/<library_id>/，
        # 保留天数读 knowledge.trash.retention_days；恢复后按库补索引。
        trash_service = TrashService(
            TrashStore(knowledge_store.dsn, schema=knowledge_store.schema),
            asset_store=asset_store,
            data_root=_DATA_ROOT,
            retention_days=knowledge_unit.load_trash_config().retention_days,
            library_access=library_access,
            reindex=lambda library_id: knowledge_retriever.reindex(
                library_ids=[library_id]),
            events=lifecycle_events,  # 回收站生命周期事件落账
        )
        library_service = LibraryService(
            library_store,
            library_access=library_access,  # ai_access 仍由授权面唯一裁定
            plans_provider=knowledge_unit.load_library_plans,
            registry_provider=library_registry.libraries,
            pg_library_ids=knowledge_store.permanent_library_ids,
            embedding_spaces=embedding_admin,  # 逐库 embedding（有效空间/绑定校验）
            reindex=knowledge_retriever.reindex,
            trash_service=trash_service,  # 删自建库 = 整库移入最近删除（可恢复）
            events=lifecycle_events,  # 库生命周期事件落账
        )
        logger.info("知识库实体初始化：{}", library_service.ensure_ready())
        chunk_cfg = knowledge_unit.load_knowledge_config()
        gallery_store = GalleryStore(knowledge_store.dsn, schema=knowledge_store.schema)
        gallery_service = GalleryService(
            gallery_store,
            library_service,
            asset_store=asset_store,  # 原件只存 asset_id 引用，不复制字节
            reindex=lambda library_id: knowledge_retriever.reindex(
                library_ids=[library_id]),
            asset_referenced=knowledge_store.asset_referenced,
            trash_service=trash_service,  # 图库最近删除走统一回收站
            events=lifecycle_events,  # 图库条目生命周期事件落账
            chunk_target_chars=chunk_cfg.chunk_target_chars,
            chunk_hard_max_chars=chunk_cfg.chunk_hard_max_chars,
        )
        # 启动时清理已到期的最近删除条目并跑一次只读对账；失败只告警，不影响启动。
        try:
            startup_purged = trash_service.purge_expired()
            startup_report = trash_service.reconcile()
            if (startup_purged or startup_report.get("missing_files")
                    or startup_report.get("orphan_files")
                    or startup_report.get("unsafe_paths")):
                logger.info(
                    "启动时知识回收站维护：清理到期 {} 条，缺失原件 {} 个，"
                    "孤儿文件 {} 个，非法路径 {} 个",
                    startup_purged, len(startup_report.get("missing_files") or []),
                    len(startup_report.get("orphan_files") or []),
                    len(startup_report.get("unsafe_paths") or []))
        except Exception as exc:  # noqa: BLE001 — 维护失败不影响启动
            logger.warning("启动时知识回收站维护失败（不影响启动）：{!r}", exc)
        # 备注唯一正文对齐（幂等）：把旧版本正文/caption 与 note 不一致的条目重建为备注
        # 索引并清旧向量后补嵌；失败只告警，不阻断启动（下次启动会重试未对齐项）。
        try:
            gallery_service.reconcile_note_index()
        except Exception as exc:  # noqa: BLE001 — 对齐失败不影响启动
            logger.warning("图库备注索引启动对齐失败（不影响启动）：{!r}", exc)
        _gallery_store_for_tools = gallery_store
    except Exception as exc:  # noqa: BLE001 — 实体面缺席不拦启动
        logger.warning("知识库实体面装配失败（A9a 端点按 503 缺席）：{!r}", exc)
        library_service = None
        gallery_service = None
        trash_service = None
        _gallery_store_for_tools = None
    # 图库备注 AI 工具与 look_image 图库授权守卫：只在库已开启 AI 访问时生效（未开启一律拒绝）。
    tools_gallery.bind(service=gallery_service, access=library_access)
    try:
        from src.tools import imagelook as tools_imagelook

        tools_imagelook.bind_gallery_ref_checker(
            tools_imagelook.gallery_asset_ref_checker(
                _gallery_store_for_tools, library_access))
    except Exception as exc:  # noqa: BLE001 — 守卫注入失败则仅对话引用图片可看
        logger.warning("look_image 图库守卫绑定失败（图库资产暂不可经 look_image 查看）：{!r}", exc)
        tools_imagelook.bind_gallery_ref_checker(None)
    # knowledge_libraries 工具后端：库实体面缺席时也让槽位有明确降级文案
    # （只列 ai_access=true 的库，授权口径仍在 LibraryAccess）。
    extension_unit.set_knowledge_libraries_backend(
        _knowledge_libraries_backend(library_service))
    renderer_pairs, multichannel_factories = _wire_multichannel_sensory(
        writer, queue, brain, mcp_bridge=mcp_bridge,
        tts_client=tts_client, asr_client=asr_client, #  直通（避免 web 分支二次装载）
        provider_admin=provider_admin, # /config 管理端点族鸭子面注入（None = 503 缺席）
        speech_admin=speech_admin, # /config/speech 管理端点族鸭子面注入（None = 503 缺席）
        image_admin=image_admin, # /config/image 生图管理端点族鸭子面注入（None = 503 缺席）
        vision_client=vision_client, #  第七角色（缺席 = None）
        chat_vision_probe=_chat_vision_probe(pa_cells, provider_admin), #  503 双缺面探针
        quality_sources=_quality_sources(
            knowledge_retriever, embedding_client, provider_admin,
            embedding_source=lambda: pa_cells.get("embedding")), # 管理面（读活 embedding 状态）
        guard=guard, #  图片资料 caption 注入护栏（None = 核验降级放行）
        ingest_scheduler=ingest_scheduler, # 指令面（只读状态 + 提案面）
        confirm_flow=confirm_flow, # 配对确认（同一 ConfirmFlow）
        refinement_runtime=refinement_runtime,
        sensitive_governance=sensitive_service, # 敏感治理控制面
        sensitive_assets=sensitive_assets, # 受管理资产盘点
        accounting_service=accounting_service,
        asset_store=asset_store,
        conversation_index_status=getattr(recall_service, "status", None), # 对话原文索引状态（None = 降级缺席）
        library_access=library_access, # /knowledge/access 与 ai_access
        summary_refiner=summary_refiner, # A8 中档资料摘要模型（None = 规则版）
        setup_status_source=_setup_status_source(provider_admin), # 首次安装配置状态（/config/setup-status）
        library_service=library_service, # A9a 库实体面（None = 端点 503）
        gallery_service=gallery_service, # A9a 图库面（None = 端点 503）
        trash_service=trash_service, # 统一最近删除回收站（None = 端点 503）
        notes_service=notes_store, # AI 文档区只读面（None = 两个 GET 不注册）
        intention_view=intention_view, # 待办/日程只读总览（复用唯一活投影）
        knowledge_events=lifecycle_events, # 资料上传/删除生命周期事件
        backup_service=backup_service, # 服务端备份设置/运行/恢复
    )
    diary_index_worker = None
    for channel, consumer in renderer_pairs:
        brain.renderer_registry[channel] = consumer # 初始注册（先于任何感官启动）
        if channel == "web":
            pa_cells["web"] = consumer #  热载内存覆盖重放读取槽位回填
            sa_cells["web"] = consumer # 热载换入槽位回填（活 web 适配器实例）
            # 内置日记索引（PG 单后端）：保存只入队，后台整篇重切并原子替换向量。
            # 装配失败不阻断日记原文读写——索引待启动扫描或夜间对账（降级绿）。
            diary_service = getattr(consumer, "diary_service", None)
            if diary_service is not None and embedding_client is not None:
                try:
                    from src.diary.index import DiaryIndexer
                    from src.diary.index_worker import DiaryIndexWorker

                    diary_indexer = DiaryIndexer(
                        storage_settings.dsn,
                        schema=storage_settings.schema,
                        embedder=embedding_client,
                        spaces=embedding_admin,  # 每次按 effective_space('diary') 解析
                        events=lifecycle_events,  # 日记资料生命周期事件
                    )
                    diary_service.set_indexer(diary_indexer.index)
                    diary_index_worker = DiaryIndexWorker(
                        diary_service, indexer=diary_indexer)
                    diary_service.set_index_queue(diary_index_worker.submit)
                    pa_cells["diary_indexer"] = diary_indexer
                    pa_cells["diary_index_worker"] = diary_index_worker
                except Exception as exc:  # noqa: BLE001 — 索引缺席不拦日记原文面
                    logger.warning("日记索引器装配失败（原文读写照常，索引待夜间对账）：{!r}", exc)
            # 阅读进度只读投影：knowledge_status 工具可见已读/未读/待重读。
            # 日期与计数属于日记库内容，'diary' 未授权时只给未授权说明
            # （授权调用时现查，见 _knowledge_status_backend）。
            if diary_service is not None:
                from src.storage import extension as _ext_unit

                _ext_unit.set_knowledge_status_backend(
                    _knowledge_status_backend(diary_service, library_access))
    _sync_look_at_screen(pa_cells) # 壳下发面 + 视觉双在场 → look_at_screen 注册（缺席不注册）
    _web_for_avatar = pa_cells.get("web")
    if _web_for_avatar is not None:
        # 形象切换/关闭后重注册形象工具（能力清单变化 → 模型可见面随动）
        _web_for_avatar.avatar_changed_hook = lambda: _sync_avatar_tools(pa_cells)
    _sync_avatar_tools(pa_cells) # 当前形象有表情/动作 → avatar_* 注册（无能力不注册）

    # 后台任务装配——持久读模型 + 有界监督器 + 主对话统一交付。
    # 事件 background_task 是权威事实；已配置 PG 时写 background_tasks 投影，
    # 否则用内存读模型（启动时由事件重建）。任务执行不占全局回合锁。
    from src.kernel.background_tasks import (  # noqa: PLC0415 — 装配根局部导入
        BackgroundTaskService,
        InMemoryTaskStore,
        task_store_from_env,
    )
    from src.kernel.run_dispatcher import TaskResultDispatcher  # noqa: PLC0415
    from src.kernel.task_supervisor import (  # noqa: PLC0415
        TaskSupervisor,
        build_agent_runner_factory,
    )
    from src.storage.reader import iter_events  # noqa: PLC0415

    task_store = task_store_from_env() or InMemoryTaskStore()
    task_service = BackgroundTaskService(task_store, writer)
    brain.task_service = task_service
    task_dispatcher = TaskResultDispatcher(task_service, brain)
    task_supervisor = TaskSupervisor(
        task_service,
        build_agent_runner_factory(brain),
        deliver=task_dispatcher.schedule,
    )
    tools_builtin.bind(task_service=task_service, task_supervisor=task_supervisor)
    pa_cells["background_tasks"] = task_service
    task_web = pa_cells.get("web")
    if task_web is not None:
        task_web.task_service = task_service
        task_web.task_supervisor = task_supervisor
    try:
        startup_events = list(iter_events(_DATA_ROOT))
        await task_supervisor.recover(startup_events)
    except Exception as exc:  # noqa: BLE001 — 恢复失败不阻塞启动（任务面板仍可查询）
        logger.warning("后台任务启动恢复失败（降级为不自动续跑）：{!r}", exc)


    # MCP 启动发现（装配契约：ToolExecutor 装配后 discover 一次；
    # 失败不阻塞启动——降级绿，可选组件默认关闭同款降级哲学；单 server 失败
    # 已在桥内隔离记账，此处只兜整桥异常面）
    try:
        registered = await mcp_bridge.discover()
        logger.info("MCP 桥启动发现完成：注册 {} 只 mcp__ 前缀工具", len(registered))
    except Exception as exc:  # noqa: BLE001 — 整桥失败 = 降级绿（零 MCP 工具注册）
        logger.warning("MCP 桥启动发现失败（降级绿，零 MCP 工具注册）：{!r}", exc)

    async def _on_diary_change(changed_path) -> None:
        # 白天修改只登记检索索引；灵魂演化由时钟按账本每小时消费（不即时触发）。
        # worker 按 sha 去重并退避重试；启动扫描与夜间对账补齐重启/失败缺口。
        from src.diary.service import date_from_filename

        service = getattr(pa_cells.get("web"), "diary_service", None)
        worker = pa_cells.get("diary_index_worker")
        day = date_from_filename(str(changed_path))
        if worker is None or service is None or day is None:
            return
        try:
            entry = await asyncio.to_thread(service.read, day)
            if entry["exists"]:
                worker.enqueue(day, entry["version"])
        except Exception as exc:  # noqa: BLE001 — 入队失败不连坐，夜间对账补
            logger.warning("日记变更索引入队失败（{}，夜间对账补）：{}", day, exc.__class__.__name__)

    # ------------------------------------------------ 常驻任务工厂（监督分级）
    # 核心位（kernel/clock/diary）死亡 → 原地重建：工厂重新实例化（折叠态/在途
    # 轮随实例消亡，recover 在 run() 开头重跑自 T0/快照补齐），同一信箱对象由
    # _supervise 重传；感官位（web serve）死亡 → 全员收尾。

    def kernel_factory(*_mailbox) -> asyncio.Task:
        """kernel 位工厂：认知内核重建点。渲染注册表是实例属性——重建实例按
        装配期素材重新挂载（chunk 在首个事件前已有路由表可查）。
        热载缝对齐：①chat 客户端按「当前合并
        视图」重建而非装配期捕获值——内核原地重建即 mini-restart，admin 写面/
        overlay 改绑不因重建回退到启动时绑定；②pa_cells["kernel"] 槽位在实例
        创建点回填——热载换入必须命中真正 run() 的活实例（装配期 brain 原型
        只承担接线面：web 适配器引用/初始渲染注册，跑环的 instance 与它是
        两个对象，换入原型 = 静默无效）。"""
        instance = kernel_unit.Kernel(
            writer, queue,
            _build_chat_client(pa_cells.get("bridge")),  # 缺模型同启动口径（占位 + 状态说明）
            context_builder, None, # 无缺省渲染器（同启动口径：渠道消费者缺席静默丢弃）
            tools=executor, dialogue_tools=dialogue_executor,
            intention_view=intention_view, # 统一意图视图同素材（注入缝）
            scheduled_task_view=scheduled_task_view, # 统一定时任务视图同素材（注入缝）
            # 护栏/任务执行客户端从活槽位读（热载换入/停用占位后重建不得复活启动期旧端）
            guard=pa_cells.get("guard"), confirm_flow=confirm_flow, # 轮内护栏同素材（注入缝）
            task_llm=pa_cells.get("task_llm"), # 任务执行环客户端同素材（注入缝）
            compressor=compressor, # 压缩器同素材（共享实例）
            vision_reject_hook=vision_reject_hook, # 自降级标记同素材（标记集进程内共享）
            generation_router=_library_generation_client, # 逐库生成角色同素材
            proactive_inbox=proactive_inbox, # A8 主动消息回流同素材（注入缝）
            save_images=_native_image_saver(asset_store), # 原生图片落盘同素材
        )
        for channel, consumer in renderer_pairs:
            instance.renderer_registry[channel] = consumer
        instance.task_service = task_service
        # web 停止面 / run_state 必须命中活内核（原型只承担接线面）
        web_adapter = pa_cells.get("web")
        attach = getattr(web_adapter, "attach_kernel", None)
        if callable(attach):
            attach(instance)
        pa_cells["kernel"] = instance # 活实例槽位回填（先于 run 任务）
        task_dispatcher._kernel = instance # 交付命中真正 run() 的活内核
        _sync_look_image(pa_cells) # 重建实例的 chat 绑定可能变化
        _sync_look_at_screen(pa_cells) # 重建实例的 chat 绑定可能变化（截屏链）
        return asyncio.create_task(instance.run(), name="kernel")

    def clock_factory(*_mailbox) -> asyncio.Task:
        """clock 位工厂：共享唯一 IntentionView 与 ScheduledTaskView，提醒
        载荷字段名延续沿用 intention_ref（006-scheduled-task-decouple：
        定时任务场景下存 task_id）。

        时钟由四个独立驱动组成（提醒 / 03:33 夜间摄取 / 灵魂演化 /
        原文索引同步），`Clock.run()` 为每个驱动起一个命名任务；本工厂只负责注入
        夜间摄取与原文索引同步两个鸭子面并交出组合任务。"""
        clock = refinement_runtime.clock

        async def _nightly_ingest_and_diary():
            # 先摄取，再对账日记索引：保存时 PG 故障/缺席的文档在此重试。
            await asyncio.to_thread(ingest_scheduler.run_nightly)
            indexer = pa_cells.get("diary_indexer")
            service = getattr(pa_cells.get("web"), "diary_service", None)
            if indexer is not None and service is not None:
                worker = pa_cells.get("diary_index_worker")
                try:
                    if worker is not None:
                        # 与实时保存共用同一队列，避免夜间对账和 worker 并发写同一文档版本。
                        missing = await asyncio.to_thread(worker.find_missing)
                        for day, version in missing:
                            worker.enqueue_if_absent(day, version)
                    else:
                        entries = await asyncio.to_thread(service.list_all)
                        await asyncio.to_thread(
                            indexer.reconcile, entries, lambda d: service.read(d)["markdown"])
                except Exception as exc:  # noqa: BLE001 — 对账失败不连坐夜间灵魂演化
                    logger.warning("夜间日记索引对账失败（下轮重试）：{!r}", exc)

        clock.ingest_runner = _nightly_ingest_and_diary
        if trash_service is not None or recall_indexer is not None:
            # 对话原文索引后台追平 + 知识最近删除到期清理/对账（节流）：
            # 每个滴答一次（Clock 内部丢线程池、上一轮未完则跳过、失败只记日志），
            # 绝不占用心跳。
            clock.recall_sync = _trash_maintenance_sync(
                trash_service, recall_indexer)
        return asyncio.create_task(clock.run(), name="clock")

    def diary_factory(*_mailbox) -> asyncio.Task:
        """diary 位工厂：日记感官重建点（监视目录 mtime 从头扫，位点幂等兜底）。"""
        diary_sensory = diary_unit.DiaryAdapter(_DATA_ROOT / "diary")
        return asyncio.create_task(diary_sensory.run(_on_diary_change), name="diary")

    def image_watch_factory(*_mailbox) -> asyncio.Task:
        """生图配置热更位：轮询文件指纹，死亡原地重建（指纹从当前态续）。"""
        return asyncio.create_task(_image_watch_loop(image_watcher), name="image_watch")

    sensory_factories = list(multichannel_factories)
    if not sensory_factories:
        # 未启用 web 感官：仅核心位运行（时钟/日记/灵魂演化/proactive），经 SIGINT/SIGTERM 停机
        logger.warning("未启用任何感官：仅核心位运行（时钟/日记/灵魂演化），经信号停机")
    diary_index_worker = pa_cells.get("diary_index_worker")
    if diary_index_worker is not None:
        diary_index_worker.start()
        diary_index_worker.start_scan()

    core_factories = [kernel_factory, clock_factory, diary_factory]
    if image_watcher is not None:
        core_factories.append(image_watch_factory) #  热更位（装配失败则不起）

    def backup_factory(*_mailbox):
        """服务端备份调度循环（每 ≤30s 检查到期；单轮异常自消化）。"""
        return asyncio.create_task(backup_service.scheduler_loop(), name="backup-scheduler")

    core_factories.append(backup_factory)

    def _live_task_runner_client():
        """主动性编排造句用的活客户端：task_runner 槽位（热载换入/停用占位）优先；
        槽位为 None（角色缺席回退 chat）= 现取活内核 chat 客户端，不用启动期旧端。"""
        task_llm = pa_cells.get("task_llm")
        if task_llm is not None:
            return task_llm
        live_kernel = pa_cells.get("kernel")
        live_chat = getattr(live_kernel, "_llm", None) if live_kernel is not None else None
        return live_chat if live_chat is not None else client

    async def _deliver_proactive(content, *, model, decision_ref):
        live = pa_cells.get("kernel") or brain  # 活 kernel 实例（重建后槽位回填）
        return await live.deliver_proactive(content, model=model, decision_ref=decision_ref)

    proactive_factory = _build_proactive_factory(
        writer, intention_view, task_client if task_client is not None else client,
        _deliver_proactive, llm_provider=_live_task_runner_client)
    if proactive_factory is not None:
        core_factories.append(proactive_factory) #  巡检位（enabled=false 不调度）
    try:
        # 启动期授权初始化暂时失败（库目录来源/域锁）时，重试任务与监督循环同生命周期：
        # 停机退出这个 scope 时取消并收尾，不留遗留任务。
        async with _library_access_retry(library_access, init_status):
            supervise_task = asyncio.create_task(_supervise(
                core_factories,                              # 核心组（死亡 → 原地重建）
                sensory_factories,                           # 感官组（死亡 → 全员收尾）
                queue,                                       # 同一信箱（重建重传）
            ))
            restart_wait = asyncio.create_task(restart_event.wait())
            done, _pending = await asyncio.wait(
                {supervise_task, restart_wait},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if restart_event.is_set():
                if not supervise_task.done():
                    supervise_task.cancel()
                await asyncio.gather(supervise_task, return_exceptions=True)
                restart_wait.cancel()
                await asyncio.gather(restart_wait, return_exceptions=True)
                raise _RestartRequested()
            restart_wait.cancel()
            await asyncio.gather(restart_wait, return_exceptions=True)
            await supervise_task
    finally:
        if diary_index_worker is not None:
            await diary_index_worker.stop()
        #  关闭钩子：持久 HTTP 客户端（LLM AsyncClient / 语音与 vision httpx.Client）收尾
        live = pa_cells.get("kernel") or brain
        web_live = sa_cells.get("web")
        await _close_http_clients(
            client, task_client, guard, vision_client, tts_client, asr_client,
            getattr(live, "_llm", None), getattr(live, "_task_llm", None),
            getattr(live, "_guard", None), pa_cells.get("vision"),
            getattr(web_live, "_tts_client", None), getattr(web_live, "_asr_client", None),
            getattr(web_live, "_vision_client", None),
            # 灵魂/压缩位客户端同纳入收尾（去重——共享实例只关一次）
            getattr(pa_cells.get("soul_refiner"), "_llm", None),
            getattr(getattr(live, "compressor", None), "llm", None))


async def _close_http_clients(*clients) -> None:
    """持久连接收尾：逐个调 aclose()（协程）或 close()；去重、幂等、失败只落日志。"""
    seen: set[int] = set()
    for obj in clients:
        if obj is None or id(obj) in seen:
            continue
        seen.add(id(obj))
        try:
            closer = getattr(obj, "aclose", None)
            if callable(closer):
                result = closer()
                if inspect.isawaitable(result):
                    await result
                continue
            closer = getattr(obj, "close", None)
            if callable(closer):
                result = closer()
                if inspect.isawaitable(result):
                    await result
        except Exception as exc:  # noqa: BLE001 — 停机收尾不得抛出
            logger.debug("持久 HTTP 客户端关闭失败（忽略）：{!r}", exc)


def _manual_diary_access_check():
    """`--refine-now` 的日记授权门禁：轻量装配一次
    LibraryAccess（不建完整的 knowledge_retriever/EmbeddingSpaceService，手动档
    不需要检索能力，只需要 is_authorised('diary')）。装配失败（PG 不可用、
    配置坏等）→ 返回一律 False 的门禁（失败关闭：拿不到授权记录就等于
    未授权，不是"没有模块就放行"）。
    """
    try:
        from src.knowledge.documents import PGKnowledgeStore
        from src.storage import config as storage_config

        resolved = storage_config.resolve_storage_config()
        store = PGKnowledgeStore(resolved.dsn, schema=resolved.schema)
        registry = _build_ingest_library_registry(_DATA_ROOT)
        # 与服务路径同一套目录规则（含 plans 来源去掉被裁掉的目录库），不另拼一份。
        access = _build_library_access(_DATA_ROOT, registry, store)
        access.ensure()
    except Exception as exc:  # noqa: BLE001 — 装配失败 = 门禁恒拒（失败关闭）
        logger.warning("手动演化：日记授权门禁装配失败（本次按未授权处理）：{!r}", exc)
        return lambda: False
    return lambda: access.is_authorised("diary")


async def _refine_once() -> None:
    """手动触发一轮灵魂演化并写会话快照（`main --refine-now`）。

    与对话环无关的维护旁路（clock 直调 soul refine() 的手动形态——对应「03:33
    路径」中的灵魂演化与快照两步，自动编排归 clock）。本命令只装配灵魂演化
    需要的依赖（事件写入、灵魂客户端、日记授权门禁），不装配 embedding 客户端
    与检索器。
    灵魂演化失败原样上抛——维护动作失败要人看见。
    同款收尾（手动档与 03:33 旁路同为唯一合法物化点）：
    演化完成后顺带 write_snapshot（共享 ReplayScanner 收集恢复态；写失败捕获
    + 日志，不连坐演化管道——快照是顺带产物，与 `NightlyDriver._write_snapshot` 同口径）。
    """
    _check_runtime_profile()
    _preflight_config_versions()
    setup_logging()
    # 手动演化与手动摄取同一 .env 自举——缺此步时
    # api_key 引用的 `${环境变量}` 未注入，灵魂客户端构造即失败（真实调用路径）。
    _load_dotenv()
    from src.storage.config import apply_storage_defaults

    apply_storage_defaults()
    writer, _queue = _build_event_runtime()
    _ensure_names_at_startup()
    from src.kernel import assembly as refinement_assembly
    # 日记授权门禁：手动档没有常驻的 knowledge_retriever，
    # 这里只为取 is_authorised 轻量装配一个 PGKnowledgeStore；装配失败按未授权
    # 处理（失败关闭——不是"反正本来就没授权模块就放行"）。
    diary_access_check = _manual_diary_access_check()
    runtime = refinement_assembly.build_refinement_runtime(
        writer=writer, soul_llm=_build_soul_client(), diary_dir=_DATA_ROOT / 'diary',
        now_fn=clock_unit._default_now, soul_review_llm=_soul_review_client_or_none(),
        diary_access_check=diary_access_check)
    soul_applied = await runtime.soul_refiner.refine()
    print(f"灵魂提炼完成：执行 {soul_applied} 条改写（root={_DATA_ROOT}）")
    _write_snapshot_manual()


def _write_snapshot_manual() -> None:
    """手动档快照收尾（与 clock._write_snapshot 同一口径的顺带产物）。"""
    try:
        snapshot = replay_unit.build_snapshot(replay_unit.scan_replay(_DATA_ROOT))
        if snapshot is None:
            print("T0 为空，跳过快照物化（无可锚定位点）")
            return
        state_store_unit.write_snapshot(_DATA_ROOT, snapshot)
        la = snapshot["last_applied"]
        print(f"会话快照已落盘（位点 {la['date']}/{la['line']}，"
              f"时间线折叠态 {len(snapshot['folded']['messages'])} 条消息）")
    except Exception as exc:  # noqa: BLE001 — 顺带产物失败面不设限（不连坐演化管道）
        logger.warning("手动档快照写失败（顺带产物，不影响灵魂演化结果）：{!r}", exc)


def _reindex_conversations_once() -> None:
    """手动全量重建对话原文索引（`main --reindex-conversations`；`--refine-now` 先例同型）。

    用于首次补建历史对话索引、更换 embedding 模型后重算向量，或索引损坏后重来。与服务
    进程同一 PG 存储与 embedding 绑定：持跨进程锁清空 chunk/向量/位点，再从事件流头部
    追平到最新（消息事件原文不动），不受后台同步的单轮时间预算限制。服务正在运行也可
    执行（后台同步会等锁），但重建期间检索只能命中已重建的部分。
    失败原样上抛——维护动作失败要人看见；embedding 中途失败时 chunk 已全部写入，缺的
    向量由服务进程的后台同步继续补齐。
    """
    _check_runtime_profile()
    _preflight_config_versions()
    setup_logging()
    _load_dotenv()
    from src.recall import indexer as recall_indexer_unit
    from src.recall import store as recall_store_unit
    from src.storage import config as storage_config

    storage_config.apply_storage_defaults()
    settings = storage_config.resolve_storage_config()
    store = recall_store_unit.PgConversationStore(settings.dsn, schema=settings.schema)
    indexer = recall_indexer_unit.ConversationIndexer(
        store, embedder=_build_embedding_client())
    report = indexer.rebuild()
    print(
        "对话原文索引重建完成：处理消息 {processed} 条 / 写入 {chunks} 段 / "
        "向量 {embedded} 条 / 位点 {cursor}".format(
            processed=report.get("processed_messages", 0),
            chunks=report.get("written_chunks", 0),
            embedded=report.get("embedded", 0),
            cursor=report.get("cursor", 0),
        )
    )
    status = indexer.status()
    print(
        "索引状态：消息 {messages} 条 / 段 {chunks} / 向量 {vectors} / 缺向量 {missing}"
        " / 拒收 {rejected} / embedding={model}".format(
            messages=status.get("messages", 0),
            chunks=status.get("chunks", 0),
            vectors=status.get("vectors", 0),
            missing=status.get("missing_vectors", 0),
            rejected=status.get("rejected_vectors", 0),
            model=status.get("embedding_model") or "-",
        )
    )
    if status.get("missing_vectors"):
        print("仍有部分段缺少向量（embedding 服务不可用或被限流）：服务运行期间后台同步会继续补齐")
    if status.get("rejected_vectors"):
        print("部分段被 embedding 服务确定性拒收（如内容审核），只参与关键词检索；换用 embedding 模型或重建索引后会再尝试")


class _RestartRequested(Exception):
    """桌面端确认恢复后请求优雅重启并重新执行自身（新进程启动前执行恢复）。"""


def main(argv: list[str] | None = None) -> None:
    """装配 10 个顶级单元并启动 kernel 事件循环（服务入口）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--ingest-now" in args:
        _ingest_now()  # 手动摄取：锁内两扫 + 生产投影/删除摘除，不跑灵魂演化
        return
    if "--refine-now" in args:
        asyncio.run(_refine_once())  # 灵魂演化 + 会话快照
        return
    if "--reindex-conversations" in args:
        _reindex_conversations_once()  # 手动全量重建对话原文索引（chunk/向量/位点）
        return
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        return  # 停机哨兵已全员收尾；档案已有的事实重启捞回
    except _RestartRequested:
        if os.name == "posix":
            logger.info("备份恢复准备完成，重新执行服务进程")
            os.execv(sys.executable, [sys.executable, "-m", "src.main", *sys.argv[1:]])
        raise SystemExit(0)
    except Exception as exc:  # noqa: BLE001 — 启动恢复阻塞等需明确退出
        try:
            from src.backup.errors import BackupStartupBlocked
            if isinstance(exc, BackupStartupBlocked):
                logger.error("启动被阻止：{}", exc.detail)
                raise SystemExit(1)
        except ImportError:
            pass
        raise


if __name__ == "__main__":
    main()
