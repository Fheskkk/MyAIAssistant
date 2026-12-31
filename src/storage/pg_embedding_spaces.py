"""storage/pg_embedding_spaces.py ——PG 向量空间生命周期、启动对账、构建作业与检索设置。

单模型语义（embedding 模型配置托管后）：知识域只有一个「当前默认空间」= 配置的
roles.embedding 模型；`reconcile_configured()` 在启动期对账——默认空间身份与配置
不符（更换模型/维度）即清空全部知识向量（知识/日记/图库备注）、按库绑定置 NULL、
归档旧空间，并登记切换作业后台全量重嵌（旧向量不保留，备份自理）。按库绑定
（knowledge_libraries.embedding_space_id）与手动「构建 → 切换 → 归档」已下线，
保留的 HTTP 面只有状态/作业/重试/检测。

生命周期：``building`` → ``ready`` → ``active`` → ``archived``；构建失败落
``failed``。只有 ready/archived 且校验通过的快照才能被切换为 active；失败或
不完整的空间永远不会激活。切回同身份空间时只补缺失/变更 chunk（文本不一致 =
变更），复用既有向量。

构建作业持久化在 vector_space_jobs（queued/running/ready/failed/canceled），
同一空间同一时刻只有一个构建在跑：

- 同参数（同一空间 + 同一批大小）重复点击「开始构建」= 幂等，返回既有的
  queued/running 作业，不重复启动；
- 批大小变了 = 取代：旧作业落 ``canceled``（原因 ``superseded``），新作业带新
  批大小排队；旧线程在下一批开始前看到取消即退出，已完成批的向量原样保留，
  新作业按差集继续（不重复嵌入已入库片段）；
- 有作业在跑时不会再启动第二个（进程内启动闸 + 每批复查作业状态）。

embedding 文本只经注入的 embedder 外发；作业错误进 vector_space_jobs.error
（``<code>（<中文标签>）``）与 error_code，不记录正文/密钥/URL。

暂停（vector_space_pauses）：单批请求在客户端内有限重试（2 次、短退避）后仍
失败，且失败属于渠道级（超时/鉴权/限流/5xx/额度/模型不存在）时，本服务把该
空间连同其模型记为「已暂停」并落库：作业落 failed 并带分类原因，之后
start_build / retry / switch / 构建线程一律不再向上游发请求（重启不丢，因为
状态在 PG 里）。只有手动 ``probe()``（对模型发一条最小 embedding 请求）成功
才解除暂停；失败则保持暂停并更新原因。

本模块不 import knowledge 单元（避免环）：知识 chunk 读面由装配根注入
（``knowledge_store.iter_chunks()``），embedding 协议为 ``embed(texts)`` +
``model``/``dim`` 鸭子面；失败分类只读异常上的 ``error_code``/``pause``/
``http_status``/``info`` 属性（llm.health 归一化面），不 import llm。
"""

from __future__ import annotations

import json
import re
import threading
import uuid

from loguru import logger
from psycopg.types.json import Jsonb

from src.storage.pg_event_store import apply_migrations
from src.storage.pg_vector_store import (
    PgVectorStore,
    VectorSpace,
    chunk_key,
    ensure_default_knowledge_space,
    load_active_space,
    load_space,
)

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPACE_KEYS = (
    "space_id", "provider", "model", "dimensions", "metric", "normalization",
    "preprocess_version", "status", "created_at", "archived_at", "is_default",
)
_JOB_KEYS = (
    "job_id", "space_id", "status", "processed", "total", "batch_size", "error",
    "created_at", "updated_at", "error_code", "kind",
)
JOB_KIND_BUILD = "build"
JOB_KIND_SWITCH = "switch"
INTERRUPTED_ERROR_CODE = "interrupted_by_restart"
INTERRUPTED_ERROR_TEXT = "服务重启，任务已中断，请重试"
_PAUSE_KEYS = (
    "space_id", "provider", "model", "reason_code", "reason_label", "http_status",
    "detail", "paused_at", "last_probe_at", "last_probe_ok",
)
REMOTE_EGRESS_NOTICE = (
    "构建或切换向量空间时，知识片段正文会发送到所绑定的远程向量模型服务商；"
    "请确认文本外发符合你的隐私要求。"
)
_RERANK_KEY = "rerank"
# 检测用的最小请求文本（一条、短、中性）：只验证「这个模型现在能不能出向量」，
# 不掺业务内容。与 recall 索引器的探针同性质，但用途独立（手动检测）。
PROBE_TEXT = "这是一条用于确认 embedding 模型可用的检测文本。"


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _space_dict(row) -> dict:
    item = dict(zip(_SPACE_KEYS, row))
    item["dimensions"] = int(item["dimensions"])
    item["created_at"] = _iso(item.get("created_at"))
    item["archived_at"] = _iso(item.get("archived_at"))
    item["is_default"] = bool(item.get("is_default"))
    return item


def _job_dict(row) -> dict:
    item = dict(zip(_JOB_KEYS, row))
    for key in ("processed", "total", "batch_size"):
        item[key] = int(item.get(key) or 0)
    item["kind"] = str(item.get("kind") or JOB_KIND_BUILD)
    item["created_at"] = _iso(item.get("created_at"))
    item["updated_at"] = _iso(item.get("updated_at"))
    return item


def _pause_dict(row) -> dict:
    """暂停行 → 客户端视图（原因码 + 中文标签 + 时间；不含正文/密钥/URL）。"""
    item = dict(zip(_PAUSE_KEYS, row))
    item["http_status"] = int(item["http_status"]) if item.get("http_status") else None
    item["paused_at"] = _iso(item.get("paused_at"))
    item["last_probe_at"] = _iso(item.get("last_probe_at"))
    item["last_probe_ok"] = item.get("last_probe_ok")
    item["code"] = str(item.pop("reason_code") or "embedding_paused")
    item["label"] = str(item.pop("reason_label") or "")
    item["detail"] = str(item.pop("detail") or "")
    item["since"] = item.pop("paused_at")
    return item


def _failure_detail(exc: BaseException) -> dict:
    """异常 → 可落库的失败描述：渠道错误取归一化分类码/中文标签/HTTP 状态。

    ``pause`` 只认 llm.health 归一化异常的 ``pause`` 属性（鉴权/额度/限流/超时/
    5xx/模型不存在等渠道级失败）；回包校验失败（``EmbeddingResponseError`` 带
    ``code`` 无 ``pause``）与其它异常不暂停，只把原因写进作业。
    """
    info = getattr(exc, "info", None)
    code = getattr(exc, "error_code", None) or getattr(info, "error_code", None) \
        or getattr(exc, "code", None)
    label = str(getattr(info, "label", "") or "") if info is not None else ""
    http_status = getattr(exc, "http_status", None)
    if http_status is None and info is not None:
        http_status = getattr(info, "http_status", None)
    detail = str(getattr(info, "message", "") or "") if info is not None else ""
    return {
        "code": str(code or exc.__class__.__name__),
        "label": label,
        "http_status": http_status if isinstance(http_status, int) else None,
        "pause": bool(getattr(exc, "pause", False)),
        # 有没有走出分类（渠道错误才带 error_code/label）：非分类失败只记类名，
        # 不把 "RuntimeError" 之类塞进 error_code 冒充错误码。
        "classified": info is not None or getattr(exc, "error_code", None) is not None,
        "detail": detail[:300],
    }


def _error_text(detail: dict) -> str:
    """作业 error 文案：``<code>（<中文标签>）``；没有标签时只留 code。"""
    code = str(detail.get("code") or "unknown_error")
    label = str(detail.get("label") or "").strip()
    return f"{code}（{label}）" if label else code


class _JobCanceled(Exception):
    """作业已被更新的构建取代（superseded）：不再写状态、不再请求上游。"""


class _SpacePaused(Exception):
    """空间处于「已暂停」：本次构建停止，不向上游发请求；原因随异常携带。"""

    def __init__(self, pause: dict) -> None:
        super().__init__(str((pause or {}).get("code") or "embedding_paused"))
        self.pause = dict(pause or {})


def read_rerank_enabled(dsn: str, schema: str = "public") -> bool:
    """重排开关（retrieval_settings.rerank.enabled；缺席/读失败 = 出厂开启）。"""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            conn.execute(
                f'SET search_path TO "{schema}", public'
                if schema != "public" else 'SET search_path TO "public"'
            )
            row = conn.execute(
                "SELECT value FROM retrieval_settings WHERE key = %s",
                (_RERANK_KEY,),
            ).fetchone()
    except Exception:  # noqa: BLE001 — 设置读失败按出厂默认（检索不连坐）
        return True
    if row is None or not isinstance(row[0], dict):
        return True
    return bool(row[0].get("enabled", True))


class EmbeddingSpaceService:
    """向量空间管理面（构建/切换/作业/精排设置）；线程内单作业、进程内锁。"""

    def __init__(self, dsn: str, *, schema: str = "public", knowledge_store,
                 embedder=None, embedder_factory=None, batch_size: int = 1,
                 background: bool = True, rerank_status_fn=None,
                 embedder_enabled=None) -> None:
        if not _SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"非法 PostgreSQL schema 名: {schema!r}")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError(f"batch_size 必须是正整数：{batch_size!r}")
        self.dsn = dsn
        self.schema = schema
        self.knowledge_store = knowledge_store
        self.embedder = embedder
        self.embedder_factory = embedder_factory
        # 可选的当前启停闸（provider, model → 是否允许调用 embedding）：装配根按
        # 当前合并视图注入；停用/非法配置时所有取 embedder 与 store 的路径都拒绝，
        # 不复用缓存里的旧 embedder（不发上游请求）。缺席 = 总是允许（测试/手动）。
        self.embedder_enabled = embedder_enabled
        self.batch_size = int(batch_size)
        self.background = bool(background)
        self.rerank_status_fn = rerank_status_fn
        self._stores: dict[str, PgVectorStore] = {}
        self._stores_guard = threading.Lock()
        self._space_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # 模型可用性缓存（列表展示用）与「不可用」告警去重：同一空间/模型不再
        # 每次检索都刷一条 warning；热载换入/清缓存时失效重算。
        self._model_avail: dict[tuple[str, str], bool] = {}
        self._model_avail_guard = threading.Lock()
        self._unavailable_warned: set[str] = set()
        self._unavailable_warned_guard = threading.Lock()
        # 启动决策闸（只护「查在跑 + 取消 + 插入作业」这三步，毫秒级，绝不在
        # 持有时发上游请求）：并发点击「开始构建」不会各插一条作业。
        self._start_guard = threading.Lock()
        apply_migrations(dsn, schema)
        # 启动自愈：旧备份（没有 is_default 列）恢复后知识域可能没有默认标记，
        # 把最新 active 空间补为默认（幂等；已有默认时不改动）。
        ensure_default_knowledge_space(dsn, schema=schema)
        # 启动恢复：上一进程遗留的 queued/running 作业已无执行线程，收尾成
        # 可重试的失败态，避免空间永远停在「构建中」。
        self._recover_interrupted_jobs()

    def _recover_interrupted_jobs(self) -> None:
        """重启恢复：把上一进程遗留的 queued/running 作业落 failed 并恢复空间状态。

        - 作业 → failed（error_code=interrupted_by_restart，中文提示可重试）；
          已完成批次的向量原样保留，重试/重新切换按差集继续，不重复嵌入。
        - 构建作业留下的 building 空间 → failed（重试即可继续）；
        - 切换作业留下的 building 空间 → ready（空间本身已构建过，切换可重试）；
        - 没有对应作业却仍在 building 的知识域空间（旧版本遗留）→ failed。
        """
        with self._connect() as conn:
            with conn.transaction():
                rows = conn.execute(
                    """
                    UPDATE vector_space_jobs
                    SET status = 'failed', error = %s, error_code = %s,
                        updated_at = now()
                    WHERE status IN ('queued', 'running')
                    RETURNING job_id, space_id, kind
                    """,
                    (INTERRUPTED_ERROR_TEXT, INTERRUPTED_ERROR_CODE),
                ).fetchall()
                for job_id, space_id, kind in rows:
                    if str(kind or JOB_KIND_BUILD) == JOB_KIND_SWITCH:
                        conn.execute(
                            "UPDATE vector_spaces SET status = 'ready', "
                            "archived_at = NULL "
                            "WHERE space_id = %s AND domain = 'knowledge' "
                            "AND status = 'building'",
                            (str(space_id),),
                        )
                    else:
                        conn.execute(
                            "UPDATE vector_spaces SET status = 'failed' "
                            "WHERE space_id = %s AND domain = 'knowledge' "
                            "AND status = 'building'",
                            (str(space_id),),
                        )
                    logger.warning(
                        "向量空间作业因服务重启中断，已标记为可重试失败：job={} space={} kind={}",
                        job_id, space_id, kind,
                    )
                # 没有作业对应却停在 building 的知识域空间（旧版本同步切换遗留等）
                conn.execute(
                    """
                    UPDATE vector_spaces v SET status = 'failed'
                    WHERE v.domain = 'knowledge' AND v.status = 'building'
                      AND NOT EXISTS (
                          SELECT 1 FROM vector_space_jobs j
                          WHERE j.space_id = v.space_id
                            AND j.status IN ('queued', 'running')
                      )
                    """
                )

    def _embedder_allowed(self, provider: str, model: str) -> bool:
        """当前启停闸是否允许该 provider/model 调用 embedding（失败关闭）。"""
        if self.embedder_enabled is None:
            return True
        try:
            return bool(self.embedder_enabled(str(provider or ""), str(model or "")))
        except Exception:  # noqa: BLE001 — 判定失败按不可用（不发请求）
            return False

    def clear_stores(self) -> None:
        """清空按空间缓存的 PgVectorStore（其中引用着构造期/旧 embedder 实例）。"""
        with self._stores_guard:
            self._stores.clear()

    def set_embedder(self, client) -> None:
        """embedding 热载：更新默认注入 embedder 并清空 store 缓存（旧引用失效）。"""
        self.embedder = client
        with self._model_avail_guard:
            self._model_avail.clear()
        with self._unavailable_warned_guard:
            self._unavailable_warned.clear()
        self.clear_stores()

    def _warn_unavailable_once(self, space_id: str, message: str, *args) -> None:
        """同一空间的「模型不可用」告警只打一次（状态清空/热载后重新提示）。"""
        key = str(space_id)
        with self._unavailable_warned_guard:
            first = key not in self._unavailable_warned
            self._unavailable_warned.add(key)
        if first:
            logger.warning(message, *args)
        else:
            logger.debug(message, *args)

    def _model_available(self, info: dict) -> bool:
        """空间绑定的模型当前是否能装配（缓存到热载清缓存为止；不发网络请求）。"""
        provider = str(info.get("provider") or "unknown")
        model = str(info.get("model") or "")
        key = (provider, model)
        with self._model_avail_guard:
            if key in self._model_avail:
                return self._model_avail[key]
        ok = self._embedder_allowed(provider, model)
        if ok:
            try:
                ok = self._resolve_embedder(info) is not None
            except Exception:  # noqa: BLE001 — 装配失败按不可用
                ok = False
        with self._model_avail_guard:
            self._model_avail[key] = ok
        return ok

    # ------------------------------------------------------------------ 连接

    def _connect(self):
        import psycopg

        conn = psycopg.connect(self.dsn)
        conn.execute(
            f'SET search_path TO "{self.schema}", public'
            if self.schema != "public" else 'SET search_path TO "public"'
        )
        return conn

    def _space_lock(self, space_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._space_locks.setdefault(space_id, threading.Lock())

    def _space_domain(self, space_id: str) -> str | None:
        """空间所属的域（knowledge / conversation）；空间不存在为 None。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT domain FROM vector_spaces WHERE space_id = %s", (space_id,),
            ).fetchone()
        return str(row[0]) if row is not None else None

    # ------------------------------------------------------------------ 暂停（持久化）

    def _pause_row(self, space_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_PAUSE_KEYS)} FROM vector_space_pauses "
                "WHERE space_id = %s",
                (str(space_id),),
            ).fetchone()
        return _pause_dict(row) if row is not None else None

    def pause(self, space_id: str) -> dict | None:
        """该空间当前的暂停状态（无 = None）。"""
        return self._pause_row(str(space_id))

    def pause_for_model(self, provider: str, model: str) -> dict | None:
        """按模型找暂停状态：维度探测之前也要先拦住（探测本身就是一次上游请求）。"""
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_PAUSE_KEYS)} FROM vector_space_pauses "
                "WHERE provider = %s AND model = %s ORDER BY paused_at DESC LIMIT 1",
                (str(provider or ""), str(model or "")),
            ).fetchone()
        return _pause_dict(row) if row is not None else None

    def active_pause(self) -> dict | None:
        """知识域当前 active 空间的暂停状态（上传钩子/启动补嵌/逐库重建的闸）。

        active 空间缺席、读失败一律返回 None：闸只用于「已知暂停」这一确定事实，
        不把读取失败伪造成暂停（否则会静默停掉补嵌）。
        """
        try:
            active = self.active_space()
        except Exception:  # noqa: BLE001 — 读失败不当成暂停
            return None
        if not active:
            return None
        return self._pause_row(str(active["space_id"]))

    def _record_pause(self, space: dict, detail: dict, *, probe: bool = False) -> dict:
        """落暂停：原因码/标签/HTTP 状态/安全摘要；probe=True 时同时记检测结果。"""
        space_id = str(space["space_id"])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO vector_space_pauses(
                    space_id, provider, model, reason_code, reason_label,
                    http_status, detail, paused_at, last_probe_at, last_probe_ok
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, now(),
                    CASE WHEN %s::boolean THEN now() ELSE NULL END,
                    CASE WHEN %s::boolean THEN false ELSE NULL END
                )
                ON CONFLICT (space_id) DO UPDATE SET
                    provider = EXCLUDED.provider,
                    model = EXCLUDED.model,
                    reason_code = EXCLUDED.reason_code,
                    reason_label = EXCLUDED.reason_label,
                    http_status = EXCLUDED.http_status,
                    detail = EXCLUDED.detail,
                    paused_at = now(),
                    last_probe_at = EXCLUDED.last_probe_at,
                    last_probe_ok = EXCLUDED.last_probe_ok
                """,
                (space_id, str(space.get("provider") or "unknown"),
                 str(space["model"]), str(detail.get("code") or "upstream_error"),
                 str(detail.get("label") or ""), detail.get("http_status"),
                 str(detail.get("detail") or "")[:300], bool(probe), bool(probe)),
            )
        logger.warning(
            "向量空间已暂停（不再自动请求上游）：space={} model={} 原因={}",
            space_id, space.get("model"), _error_text(detail),
        )
        return self._pause_row(space_id) or {}

    def _clear_pause(self, space_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM vector_space_pauses WHERE space_id = %s", (str(space_id),))

    # ------------------------------------------------------------------ 读面

    def active_space(self) -> dict | None:
        """知识域默认空间（is_default active，回退最新 active）。"""
        return load_active_space(self.dsn, schema=self.schema)

    def effective_space(self, library_id: str | None) -> dict | None:
        """知识库的有效向量空间（唯一解析入口）：恒为知识域默认空间。

        向量模型配置托管后全库共用同一模型，按库绑定（``knowledge_libraries.
        embedding_space_id``）已下线——遗留的非空值不参与解析（启动对账会统一置
        NULL，写面拒绝新绑定）。保留签名与 ``None`` 语义（无默认空间 = 失败关闭，
        调用方按「向量腿缺席」处理）供既有读写面使用。
        """
        del library_id  # 单模型：所有库继承默认空间
        return self.active_space()

    def bindable_space(self, space_id: str) -> dict | None:
        """按库绑定已下线：任何空间都不可绑定（恒 None，调用方据此 400）。"""
        del space_id
        return None

    def activate_space(self, space_id: str) -> dict | None:
        """把已构建（ready）或已 active 的知识域空间激活为可写（绑定/切换用）。"""
        sid = str(space_id or "").strip()
        if not sid:
            return None
        with self._connect() as conn:
            conn.execute(
                "UPDATE vector_spaces SET status = 'active', archived_at = NULL "
                "WHERE space_id = %s AND domain = 'knowledge' "
                "AND status IN ('ready', 'active')",
                (sid,),
            )
        return load_space(self.dsn, schema=self.schema, space_id=sid)

    def space_in_use(self, space_id: str) -> bool:
        """空间是否仍在使用（统一保护口径，与 PgVectorStore.set_status 一致）。

        命中任一条件即受保护、拒绝归档（409 space_in_use）：
        - 被任一知识库显式绑定（embedding_space_id = space）；
        - 是知识域的默认空间（is_default=true）：所有未绑定库都继承它，且它承担
          新建/未知库的回退目标，永远不能归档。
        """
        sid = str(space_id or "").strip()
        if not sid:
            return False
        with self._connect() as conn:
            bound = conn.execute(
                "SELECT 1 FROM knowledge_libraries "
                "WHERE embedding_space_id = %s LIMIT 1",
                (sid,),
            ).fetchone()
            if bound is not None:
                return True
            default = conn.execute(
                "SELECT 1 FROM vector_spaces "
                "WHERE space_id = %s AND domain = 'knowledge' AND is_default LIMIT 1",
                (sid,),
            ).fetchone()
            if default is not None:
                return True
        return False

    def store_for_space(self, space_id: str) -> PgVectorStore | None:
        """按空间取缓存 store；embedder 不可用/空间缺失返回 None（检索降级）。"""
        try:
            return self.vector_store(str(space_id))
        except Exception as exc:  # noqa: BLE001 — 检索/补嵌降级（调用方决定是否报错）
            self._warn_unavailable_once(
                str(space_id), "向量空间 {} 的向量存储不可用：{!r}", space_id, exc)
            return None

    def embedder_for_space(self, space_id: str):
        """按空间身份解析 embedder（缺席= None）。"""
        info = load_space(self.dsn, schema=self.schema, space_id=str(space_id))
        if info is None:
            return None
        try:
            return self._resolve_embedder(info)
        except Exception:  # noqa: BLE001 — 模型装配失败按不可用
            return None

    def cleanup_unreferenced_library_vectors(self, library_id: str, *,
                                             keep_space_id: str | None = None) -> int:
        """重建成功后清理无人引用的旧空间（全量清向量并归档）。

        「无引用」= 不是默认空间、没有被任何知识库显式绑定（与 space_in_use
        同一口径）。其他库仍绑定/继承的空间、目标空间 ``keep_space_id``、正在
        构建或在跑的作业目标空间（vector_space_jobs / knowledge_index_jobs
        queued/running）一律不动，避免影响异步重建。对无引用且原为 active 的
        旧空间清空残留向量后归档为 archived（ready 的空空间保留以便随后绑定）
        。返回清掉的向量行数。
        """
        _ = library_id  # 清理范围按空间判定：无引用空间全量清理，不留其他库残留
        with self._connect() as conn:
            spaces = [
                (str(row[0]), str(row[1]))
                for row in conn.execute(
                    "SELECT space_id, status FROM vector_spaces "
                    "WHERE domain = 'knowledge'"
                ).fetchall()
            ]
            busy: set[str] = set()
            try:
                busy.update(
                    str(row[0]) for row in conn.execute(
                        "SELECT DISTINCT space_id FROM knowledge_index_jobs "
                        "WHERE status IN ('queued', 'running')"
                    ).fetchall()
                )
                busy.update(
                    str(row[0]) for row in conn.execute(
                        "SELECT DISTINCT space_id FROM vector_space_jobs "
                        "WHERE status IN ('queued', 'running')"
                    ).fetchall()
                )
            except Exception:  # noqa: BLE001 — 作业表不可读时保守不清
                return 0
        deleted = 0
        for sid, status in spaces:
            if keep_space_id is not None and sid == str(keep_space_id):
                continue
            # 只清理失去最后绑定后仍为 active 的旧空间（清空后归档）；ready 已完成
            # 构建的空间、building/archived/failed 空间及其既有向量原样保留。
            if status != "active":
                continue
            if sid in busy:
                continue
            if self.space_in_use(sid):
                continue
            with self._connect() as conn:
                result = conn.execute(
                    "DELETE FROM knowledge_chunk_vectors WHERE space_id = %s",
                    (sid,),
                )
                deleted += int(result.rowcount or 0)
                conn.execute(
                    "UPDATE vector_spaces SET status = 'archived', "
                    "archived_at = now(), is_default = false "
                    "WHERE space_id = %s AND domain = 'knowledge' "
                    "AND status = 'active' AND is_default = false",
                    (sid,),
                )
        return deleted

    def rerank_enabled(self) -> bool:
        return read_rerank_enabled(self.dsn, self.schema)

    def list_spaces(self) -> dict:
        default = self.active_space()
        default_id = default["space_id"] if default is not None else None
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {', '.join(_SPACE_KEYS)}
                FROM vector_spaces
                WHERE domain = 'knowledge'
                ORDER BY created_at, space_id
                """
            ).fetchall()
            counts = dict(conn.execute(
                "SELECT space_id, count(*) FROM knowledge_chunk_vectors GROUP BY space_id"
            ).fetchall())
            jobs = conn.execute(
                f"""
                SELECT DISTINCT ON (space_id) {', '.join(_JOB_KEYS)}
                FROM vector_space_jobs
                ORDER BY space_id, created_at DESC, job_id DESC
                """
            ).fetchall()
            pauses = conn.execute(
                f"SELECT {', '.join(_PAUSE_KEYS)} FROM vector_space_pauses"
            ).fetchall()
            bindings: dict[str, list[str]] = {}
            binding_names: dict[str, list[str]] = {}
            try:
                binding_rows = conn.execute(
                    "SELECT library_id, name, embedding_space_id "
                    "FROM knowledge_libraries "
                    "WHERE embedding_space_id IS NOT NULL ORDER BY library_id"
                ).fetchall()
            except Exception:  # noqa: BLE001 — 库表不可读时按无绑定展示
                binding_rows = []
            for library_id, name, space_id in binding_rows:
                key = str(space_id)
                bindings.setdefault(key, []).append(str(library_id))
                binding_names.setdefault(key, []).append(
                    str(name or library_id))
        by_space = {_job_dict(row)["space_id"]: _job_dict(row) for row in jobs}
        pause_by_space = {item["space_id"]: item for item in map(_pause_dict, pauses)}
        spaces = []
        for row in rows:
            item = _space_dict(row)
            item["chunks"] = int(counts.get(item["space_id"], 0))
            item["job"] = by_space.get(item["space_id"])
            # 已暂停 = 停止自动重试，等待手动「检测」（前端据此禁用开始构建并显示原因）
            item["pause"] = pause_by_space.get(item["space_id"])
            bound = list(bindings.get(item["space_id"], []))
            item["libraries"] = bound
            item["library_names"] = list(binding_names.get(item["space_id"], []))
            item["library_count"] = len(bound)
            # 默认空间以 effective 解析结果为准（旧数据无标记时按最新 active 回退）
            item["is_default"] = bool(item["space_id"] == default_id)
            # 模型渠道已移除/停用或装配失败：列表显式标出，避免静默降级成关键词检索
            item["model_available"] = self._model_available(item)
            spaces.append(item)
        return {
            # active_space_id 保留旧键但语义收窄为「默认空间」；default_space_id 是新键
            "default_space_id": default_id,
            "active_space_id": default_id,
            "spaces": spaces,
            "rerank": self.get_rerank(),
            "remote_egress": {"enabled": True, "notice": REMOTE_EGRESS_NOTICE},
        }

    def job(self, job_id: str) -> dict:
        item = self._load_job(str(job_id))
        if item is None:
            raise KeyError(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=item["space_id"])
        # 暂停状态随作业一起给出：客户端不必再拉一次空间清单就能显示原因
        item["pause"] = self._pause_row(item["space_id"])
        return item

    def _load_job(self, job_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_JOB_KEYS)} FROM vector_space_jobs WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        return _job_dict(row) if row is not None else None

    def _running_job(self, space_id: str, *, exclude: str | None = None,
                     kind: str | None = None) -> str | None:
        sql = (
            "SELECT job_id FROM vector_space_jobs "
            "WHERE space_id = %s AND status IN ('queued', 'running')"
        )
        params: list = [space_id]
        if exclude is not None:
            sql += " AND job_id <> %s"
            params.append(exclude)
        if kind is not None:
            sql += " AND kind = %s"
            params.append(str(kind))
        sql += " LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return str(row[0]) if row is not None else None

    def _running_switch_job(self, *, exclude: str | None = None,
                            space_id: str | None = None) -> str | None:
        """在跑的切换作业（默认全库查：切换同一时间只允许一个，避免默认空间竞态）。"""
        sql = (
            "SELECT job_id FROM vector_space_jobs "
            "WHERE kind = %s AND status IN ('queued', 'running')"
        )
        params: list = [JOB_KIND_SWITCH]
        if exclude is not None:
            sql += " AND job_id <> %s"
            params.append(exclude)
        if space_id is not None:
            sql += " AND space_id = %s"
            params.append(str(space_id))
        sql += " LIMIT 1"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return str(row[0]) if row is not None else None

    def _vector_map(self, space_id: str) -> dict[str, dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT v.chunk_key, v.text, vector_dims(v.embedding),
                       v.doc_id, d.library_id
                FROM knowledge_chunk_vectors v
                LEFT JOIN knowledge_documents d ON d.doc_id = v.doc_id
                WHERE v.space_id = %s
                """,
                (space_id,),
            ).fetchall()
        return {
            str(key): {
                "text": str(text),
                "dims": int(dims) if dims is not None else None,
                "doc_id": str(doc_id or ""),
                "library_id": (str(library_id) if library_id else None),
            }
            for key, text, dims, doc_id, library_id in rows
        }

    def vector_store(self, space_id: str, *, embedder=None) -> PgVectorStore:
        """按 space_id 取（并缓存）PgVectorStore；缺 embedder 时按模型解析。

        缓存命中前先按当前启停闸校验：空间所属模型被停用/配置非法时清掉缓存并
        拒绝（不回用旧 embedder）；显式传入 embedder 且与缓存不同则换入新 store。"""
        space_id = str(space_id)
        with self._stores_guard:
            cached = self._stores.get(space_id)
        if embedder is None and cached is not None:
            # 缓存命中前按当前启停闸校验（用缓存 store 自己记的空间身份，不再多查库）
            cached_space = getattr(cached, "space", None)
            provider = str(getattr(cached_space, "provider", "") or "unknown")
            model = str(getattr(cached_space, "model", "") or "")
            if self._embedder_allowed(provider, model):
                return cached
            with self._stores_guard:
                self._stores.pop(space_id, None)
            raise ValueError("embedder_unavailable")
        if embedder is not None and cached is not None and cached.embedder is embedder:
            return cached
        info = load_space(self.dsn, schema=self.schema, space_id=space_id)
        if info is None:
            raise KeyError(space_id)
        provider = str(info.get("provider") or "unknown")
        model = str(info["model"])
        if embedder is None:
            if not self._embedder_allowed(provider, model):
                with self._stores_guard:
                    self._stores.pop(space_id, None)
                raise ValueError("embedder_unavailable")
            client = self._resolve_embedder(info)
            if client is None:
                raise ValueError("embedder_unavailable")
        else:
            client = embedder
        space = VectorSpace(
            provider=provider,
            model=model,
            dimensions=int(info["dimensions"]),
            metric=str(info.get("metric") or "cosine"),
            normalization=str(info.get("normalization") or "none"),
            preprocess_version=str(info.get("preprocess_version") or "v1"),
        )
        store = PgVectorStore(
            self.dsn, schema=self.schema, space=space, embedder=client,
            space_id=space_id,
        )
        with self._stores_guard:
            self._stores[space_id] = store
        return store

    def recall_store(self) -> PgVectorStore | None:
        """查询期动态 active 空间（无 active / embedder 缺席或停用 = None → 向量腿缺席）。"""
        active = self.active_space()
        if active is None:
            return None
        try:
            return self.vector_store(active["space_id"])
        except Exception:  # noqa: BLE001 — 动态装配失败/已停用降级 BM25（不拖垮检索）
            return None

    def _make_embedder(self, provider: str, model: str,
                       dimensions: int | None = None):
        """按 provider/model 装配 embedder；停用/非法 → None；工厂缺席 = 唯一注入实例。"""
        if not self._embedder_allowed(provider, model):
            return None
        if self.embedder_factory is not None:
            return self.embedder_factory(provider, model, dimensions)
        return self.embedder

    @staticmethod
    def _probe_dimensions(client) -> int:
        """模型维度探测：客户端自述优先，缺席时以探针文本请求一次观测维度。

        维度由模型固定（本应用不做维度剪裁），故构建面不再要求用户手填。
        """
        declared = getattr(client, "dim", None)
        if declared is not None:
            return int(declared)
        vectors = client.embed(["dimension_probe"])
        if not vectors or not vectors[0]:
            raise RuntimeError("embedding_dimension_unavailable")
        return len(vectors[0])

    def _resolve_embedder(self, space: dict):
        dims = int(space["dimensions"])
        model = str(space.get("model") or "")
        client = self._make_embedder(
            str(space.get("provider") or "unknown"), model, dims,
        )
        if client is None:
            return None
        declared = getattr(client, "dim", None)
        if declared is not None and int(declared) != dims:
            return None
        client_model = str(getattr(client, "model", "") or "")
        if client_model and model and client_model != model:
            return None
        return client

    # ------------------------------------------------------------------ 构建

    def start_build(self, payload: dict | None) -> dict:
        """登记并启动构建作业；返回作业 + 空间。

        ``batch_size`` 只影响这一个作业（不参与空间身份）：同参数重复点击 = 幂等
        （返回既有在跑作业），参数变了 = 取消旧作业、新作业从已完成进度继续。
        该模型/空间已暂停时直接拒绝（``embedding_paused``），一次上游请求都不发。
        """
        payload = dict(payload or {})
        model = str(payload.get("model") or "").strip()
        if not model:
            raise ValueError("invalid_model")
        provider = str(payload.get("provider") or "").strip()
        if not provider:
            provider = str(getattr(self.embedder, "provider", "") or "unknown")
        # 暂停检查在维度探测之前：探测本身就是一次真实 embedding 请求。
        if self.pause_for_model(provider, model) is not None:
            raise ValueError("embedding_paused")
        dimensions = payload.get("dimensions")
        if dimensions is None:
            # 维度随模型固定：构建面自动探测，不再由用户选择/传入。
            client = self._make_embedder(provider, model)
            if client is None:
                raise ValueError("embedder_unavailable")
            try:
                dimensions = self._probe_dimensions(client)
            except Exception as exc:  # noqa: BLE001 — 探测失败 = 维度未知，拒绝构建
                # 维度未知时还没有空间身份（space_id 由 dimensions 派生），暂停
                # 没有可挂靠的行，也无法用 .../probe 解除；因此这里只报错不落暂停
                # （用户每次点击才会发这一次探测，不是后台自动重试）。
                raise ValueError("dimensions_unavailable") from exc
        if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions <= 0:
            raise ValueError("invalid_dimensions")
        batch_size = payload.get("batch_size", self.batch_size)
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("invalid_batch_size")
        space = VectorSpace(
            provider=provider,
            model=model,
            dimensions=dimensions,
            metric=str(payload.get("metric") or "cosine"),
            normalization=str(payload.get("normalization") or "none"),
            preprocess_version=str(payload.get("preprocess_version") or "v1"),
        )
        space_id = space.space_id
        existing = load_space(self.dsn, schema=self.schema, space_id=space_id)
        if existing is not None and existing["status"] == "archived":
            raise ValueError("space_archived")
        if self._resolve_embedder({**space.__dict__, "space_id": space_id}) is None:
            raise ValueError("embedder_unavailable")
        if self._pause_row(space_id) is not None:
            raise ValueError("embedding_paused")

        with self._start_guard:
            running = self._running_job(space_id)
            if running is not None:
                job = self._load_job(running)
                if job is not None and job.get("kind") == JOB_KIND_SWITCH:
                    # 切换作业在跑时同一个空间不能再开构建（避免两边同时写/校验）
                    raise ValueError("job_running")
                if job is not None and int(job["batch_size"]) == int(batch_size):
                    # 幂等：同空间同批大小的重复点击（含并发点击）不重复启动
                    item = self.job(running)
                    item["space"] = load_space(
                        self.dsn, schema=self.schema, space_id=space_id)
                    return item
                # 批大小变了（或旧作业参数不同）：安全取代——旧作业落 canceled，
                # 其在飞批次结束后看到状态即退出；已入库的向量保留给新作业复用。
                self._cancel_running_jobs(space_id, reason="已被新的构建取代")

            self._ensure_space_row(space, existing)
            job_id = "vsj_" + uuid.uuid4().hex
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO vector_space_jobs(
                        job_id, space_id, status, processed, total, batch_size, kind
                    ) VALUES (%s, %s, 'queued', 0, 0, %s, %s)
                    """,
                    (job_id, space_id, int(batch_size), JOB_KIND_BUILD),
                )
        self._spawn(job_id)
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    def _cancel_running_jobs(self, space_id: str, *, reason: str,
                             kind: str = JOB_KIND_BUILD) -> int:
        """把该空间在排队/在跑的作业落 canceled（不删向量、不动空间状态）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "UPDATE vector_space_jobs SET status = 'canceled', error = %s, "
                "error_code = 'canceled_by_new_build', updated_at = now() "
                "WHERE space_id = %s AND kind = %s "
                "AND status IN ('queued', 'running') "
                "RETURNING job_id",
                (str(reason), str(space_id), str(kind)),
            ).fetchall()
        return len(rows)

    def _ensure_space_row(self, space: VectorSpace, existing: dict | None) -> None:
        if existing is None:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO vector_spaces(
                        space_id, provider, model, dimensions, metric,
                        normalization, preprocess_version, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'building')
                    ON CONFLICT (space_id) DO NOTHING
                    """,
                    (space.space_id, space.provider, space.model, space.dimensions,
                     space.metric, space.normalization, space.preprocess_version),
                )
            return
        actual = (
            str(existing.get("provider") or ""), str(existing["model"]),
            int(existing["dimensions"]), str(existing.get("metric") or ""),
            str(existing.get("normalization") or ""),
            str(existing.get("preprocess_version") or ""),
        )
        if actual != space.identity():
            raise ValueError("space_identity_mismatch")
        if existing["status"] != "active":
            self._set_status(space.space_id, "building")

    def _set_status(self, space_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE vector_spaces
                SET status = %s,
                    archived_at = CASE WHEN %s = 'archived' THEN now() ELSE NULL END,
                    is_default = CASE WHEN %s = 'archived' AND domain = 'knowledge'
                                      THEN false ELSE is_default END
                WHERE space_id = %s
                """,
                (status, status, status, space_id),
            )

    def _spawn(self, job_id: str) -> None:
        if not self.background:
            return
        threading.Thread(
            target=self._run_job_safely, args=(job_id,), daemon=True,
        ).start()

    def _run_job_safely(self, job_id: str) -> None:
        try:
            self.run_job(job_id)
        except Exception:  # noqa: BLE001 — 后台线程不得外抛（作业表已记 failed）
            pass

    def run_job(self, job_id: str) -> dict:
        """同步执行构建/重试作业；失败落 failed 并返回（不向上抛业务失败）。"""
        job = self._load_job(str(job_id))
        if job is None:
            raise KeyError(job_id)
        if job["status"] in ("ready", "canceled"):
            return self.job(job_id)
        space_id = job["space_id"]
        with self._space_lock(space_id):
            job = self._load_job(str(job_id))
            if job is None:
                raise KeyError(job_id)
            # 排队期间被新构建取代：不改成 running，也不动空间状态
            if job["status"] in ("ready", "canceled"):
                return self.job(job_id)
            self._update_job(job_id, status="running", error=None, error_code=None)
            space = load_space(self.dsn, schema=self.schema, space_id=space_id)
            if space is None:
                return self._fail_job(job_id, space_id, "space_missing")
            if str(job.get("kind") or JOB_KIND_BUILD) == JOB_KIND_SWITCH:
                return self._run_switch(job_id, space)
            if space["status"] == "archived":
                return self._fail_job(job_id, space_id, "space_archived")
            if space["status"] != "active":
                self._set_status(space_id, "building")
            try:
                return self._run_build(job_id, space)
            except _JobCanceled:
                return self.job(job_id)  # 已被新构建取代：保持 canceled，不写 failed
            except _SpacePaused as exc:
                return self._fail_paused_job(
                    job_id, space_id, exc.pause,
                    keep_active=space["status"] == "active",
                )
            except Exception as exc:  # noqa: BLE001 — 作业失败可重试（不激活）
                detail = _failure_detail(exc)
                if detail["pause"]:
                    pause = self._record_pause(space, detail)
                    return self._fail_paused_job(
                        job_id, space_id, pause,
                        keep_active=space["status"] == "active",
                    )
                return self._fail_job(
                    job_id, space_id, exc.__class__.__name__,
                    keep_active=space["status"] == "active",
                    error_code=str(detail["code"]) if detail["classified"] else None,
                )

    def _library_bindings(self, conn) -> dict[str, str | None]:
        """知识库 → 显式绑定空间（NULL = 继承默认空间；无行 = 未绑定旧库）。

        读不到绑定关系时必须失败关闭（不能按「全部未绑定」把其他空间的库正文
        发给目标空间模型商）。
        """
        try:
            rows = conn.execute(
                "SELECT library_id, embedding_space_id FROM knowledge_libraries"
            ).fetchall()
        except Exception as exc:  # noqa: BLE001 — 失败关闭，不猜测绑定关系
            raise RuntimeError("library_bindings_unavailable") from exc
        return {
            str(lib): (str(space) if space else None)
            for lib, space in rows
        }

    @staticmethod
    def _library_in_target(library_id, bindings: dict, space_id: str, *,
                           target_is_default: bool) -> bool:
        """该库的有效空间是否就是目标空间（逐库 embedding 的正文外发边界）。

        默认空间目标：未绑定库（NULL/无库行）+ 显式绑定目标空间的库；
        非默认空间目标：只有显式绑定它的库（新建空空间可为 0，绑定后按库重建）。
        显式绑定其他空间的库一律排除——不能把它的正文发给不相关的模型服务商。
        """
        bound = bindings.get(str(library_id or "").strip())
        if target_is_default:
            return bound is None or bound == str(space_id)
        return bound == str(space_id)

    def _target_rows(self, rows, bindings: dict, space_id: str, *,
                     target_is_default: bool) -> list[dict]:
        return [
            row for row in rows
            if self._library_in_target(
                row.get("library_id"), bindings, space_id,
                target_is_default=target_is_default)
        ]

    def _stale_keys(self, existing: dict, expected: dict, bindings: dict,
                    space_id: str, *, target_is_default: bool) -> list[str]:
        """目标空间里应清理的残留键：只含属于目标空间负责库（或孤儿）的向量。"""
        stale = set(existing) - set(expected)
        out: list[str] = []
        for key in sorted(stale):
            library_id = (existing.get(key) or {}).get("library_id")
            if library_id is None:
                out.append(key)  # 文档行已删的孤儿向量：无库归属，按残留清理
                continue
            if self._library_in_target(
                    library_id, bindings, space_id,
                    target_is_default=target_is_default):
                out.append(key)
        return out

    def _run_build(self, job_id: str, space: dict) -> dict:
        space_id = space["space_id"]
        dims = int(space["dimensions"])
        target_is_default = bool(space.get("is_default"))
        embedder = self._resolve_embedder(space)
        if embedder is None:
            return self._fail_job(job_id, space_id, "embedder_unavailable")
        pause = self._pause_row(space_id)
        if pause is not None:
            raise _SpacePaused(pause)

        # 先读已有向量，再取 chunk 快照：清理（existing - expected）只会碰「取快照
        # 之前就在库」的向量。快照之后才写入的向量（上传钩子的 reindex、仍绑定本
        # 空间的日记索引器）永远不在 existing 里，不会被误当残留清掉；代价至多是
        # 窗口内写入的键被冗余补嵌一次（upsert 幂等）。顺序反过来会让两次读取之间
        # 落库的有效向量落进 existing - expected。
        existing = self._vector_map(space_id)
        with self._connect() as conn:
            bindings = self._library_bindings(conn)
        rows = self._target_rows(
            list(self.knowledge_store.iter_chunks()), bindings, space_id,
            target_is_default=target_is_default)
        expected = {
            chunk_key(row["doc_id"], row["version"], row["seq"]): row for row in rows
        }
        missing = [
            (key, row) for key, row in expected.items()
            if key not in existing
            or existing[key]["text"] != str(row["text"])
            or existing[key]["dims"] != dims
        ]
        total = len(expected)
        processed = total - len(missing)
        self._update_job(job_id, total=total, processed=processed)

        if missing:
            store = self.vector_store(space_id, embedder=embedder)
            batch_size = max(1, int(self._load_job(job_id)["batch_size"]))
            original_batch = getattr(embedder, "batch_size", None)
            if original_batch is not None and int(original_batch) != batch_size:
                embedder.batch_size = batch_size
            try:
                for start in range(0, len(missing), batch_size):
                    # 每批开始前的一次复查：被新构建取代（canceled）、已暂停或绑定模型
                    # 被停用都在这里停手，不会再有第二批请求发往上游。
                    self._check_before_batch(
                        job_id, space_id,
                        provider=str(space.get("provider") or "unknown"),
                        model=str(space.get("model") or ""))
                    batch = missing[start:start + batch_size]
                    try:
                        vectors = embedder.embed(
                            [str(row["text"]) for _key, row in batch])
                    except Exception as exc:  # noqa: BLE001 — 渠道级失败 = 暂停，其余照常上抛
                        detail = _failure_detail(exc)
                        if detail["pause"]:
                            raise _SpacePaused(
                                self._record_pause(space, detail)) from exc
                        raise
                    if len(vectors) != len(batch):
                        raise RuntimeError("embedding_count_mismatch")
                    chunks = [
                        self._chunk_payload(key, row, space_id) for key, row in batch
                    ]
                    store.upsert(chunks, vectors)
                    processed += len(batch)
                    self._update_job(job_id, processed=processed)
            finally:
                if original_batch is not None and int(original_batch) != batch_size:
                    try:
                        embedder.batch_size = original_batch
                    except Exception:  # noqa: BLE001 — 还原失败不影响作业结果
                        pass

        # 最后一批之后、把空间标 ready 之前再确认一次：被取代的旧作业不得把空间
        # 状态改成 ready（新作业还在跑）；停用/暂停同样不得落 ready。
        self._check_before_batch(
            job_id, space_id,
            provider=str(space.get("provider") or "unknown"),
            model=str(space.get("model") or ""))
        if not self._validate_space(space_id, dims, expected):
            return self._fail_job(job_id, space_id, "validation_failed")

        latest = load_space(self.dsn, schema=self.schema, space_id=space_id) or space
        if latest["status"] == "active":
            # 作业在空间已激活期间运行（重试/补建）：与 switch() 对称，立即清掉
            # 不再对应当前 chunk 的残留向量，不能指望还有下一次切换来做这件事——
            # 这个空间此刻已经在被实时检索使用。只清属于目标空间负责库的残留：
            # 显式绑定其他空间的库的向量不被改动。
            with self._connect() as conn:
                bindings_now = self._library_bindings(conn)
            stale_keys = self._stale_keys(
                existing, expected, bindings_now, space_id,
                target_is_default=bool(latest.get("is_default")))
            if stale_keys:
                with self._connect() as conn:
                    conn.execute(
                        "DELETE FROM knowledge_chunk_vectors "
                        "WHERE space_id = %s AND chunk_key = ANY(%s)",
                        (space_id, stale_keys),
                    )
        self._update_job(job_id, status="ready", processed=total, total=total, error=None)
        if latest["status"] not in ("active", "archived"):
            # 构建期间空间被归档（例如直接 SQL/并发）：保持 archived 只读，
            # 不能把归档空间改回 ready
            self._set_status(space_id, "ready")
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    @staticmethod
    def _chunk_payload(key: str, row: dict, space_id: str) -> dict:
        metadata = dict(row.get("metadata") or {})
        metadata.update({
            "doc_id": str(row["doc_id"]),
            "version": int(row["version"]),
            "seq": int(row["seq"]),
            "chunk_index": int(row["seq"]),
            "filename": str(row.get("filename") or ""),
            "source": "knowledge",
            "space_id": space_id,
        })
        return {
            "chunk_key": key,
            "doc_id": str(row["doc_id"]),
            "version": int(row["version"]),
            "seq": int(row["seq"]),
            "text": str(row["text"]),
            "metadata": metadata,
        }

    def _validate_space(self, space_id: str, dims: int, expected: dict) -> bool:
        existing = self._vector_map(space_id)
        for key, row in expected.items():
            item = existing.get(key)
            if item is None:
                return False
            if item["text"] != str(row["text"]) or item["dims"] != dims:
                return False
        return True

    def _update_job(self, job_id: str, **fields) -> None:
        if not fields:
            return
        assignments = ", ".join(f"{key} = %s" for key in fields)
        params = list(fields.values()) + [job_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE vector_space_jobs SET {assignments}, updated_at = now() "
                "WHERE job_id = %s",
                params,
            )

    def _check_before_batch(self, job_id: str, space_id: str, *,
                            provider: str | None = None,
                            model: str | None = None) -> None:
        """批间复查（一次查询 + 启停闸）：作业仍须是 running、空间未暂停且空间
        绑定的模型仍允许调用，否则立刻停手（暂停口径）。

        取消（被新构建取代）、暂停与模型停用都必须在「下一批请求之前」生效——
        这是「暂停/停用后不发请求 / 不出现两个构建抢上游」的落点。
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT j.status, p.space_id
                FROM vector_space_jobs j
                LEFT JOIN vector_space_pauses p ON p.space_id = j.space_id
                WHERE j.job_id = %s
                """,
                (str(job_id),),
            ).fetchone()
        if row is None or str(row[0]) != "running":
            raise _JobCanceled(str(job_id))
        if row[1] is not None:
            raise _SpacePaused(self._pause_row(space_id) or {"code": "embedding_paused"})
        if provider is None or model is None:
            info = load_space(self.dsn, schema=self.schema, space_id=space_id) or {}
            if provider is None:
                provider = str(info.get("provider") or "unknown")
            if model is None:
                model = str(info.get("model") or "")
        if not self._embedder_allowed(provider, model):
            raise _SpacePaused({"code": "embedder_unavailable", "label": "模型不可用"})

    def _fail_job(self, job_id: str, space_id: str, error: str, *,
                  keep_active: bool = False, error_code: str | None = None) -> dict:
        """失败落 failed；building 空间同步置 failed（active 保持原状态）。"""
        self._update_job(job_id, status="failed", error=str(error), error_code=error_code)
        if not keep_active:
            info = load_space(self.dsn, schema=self.schema, space_id=space_id)
            if info is not None and info["status"] != "archived":
                self._set_status(space_id, "failed")
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    def _fail_paused_job(self, job_id: str, space_id: str, pause: dict, *,
                         keep_active: bool = False) -> dict:
        """已暂停导致作业停下：error 写明分类原因，作业不可自动重试（retry 会拒绝）。"""
        code = str((pause or {}).get("code") or "embedding_paused")
        return self._fail_job(
            job_id, space_id, _error_text({"code": code,
                                           "label": (pause or {}).get("label")}),
            keep_active=keep_active, error_code=code,
        )

    def retry(self, job_id: str) -> dict:
        job = self._load_job(str(job_id))
        if job is None:
            raise KeyError(job_id)
        if job["status"] != "failed":
            raise ValueError("not_retryable")
        kind = str(job.get("kind") or JOB_KIND_BUILD)
        other = self._running_job(job["space_id"], exclude=str(job_id))
        if other is not None:
            raise ValueError("job_running")
        if kind == JOB_KIND_SWITCH:
            # 切换同一时间只允许一个（不限空间），避免默认空间竞态
            if self._running_switch_job(exclude=str(job_id)) is not None:
                raise ValueError("job_running")
        else:
            info = load_space(self.dsn, schema=self.schema, space_id=job["space_id"])
            if info is not None and info["status"] == "archived":
                raise ValueError("space_archived")
        # 暂停期间拒绝重试：先手动「检测」通过（POST .../probe），否则又会打上游
        if self._pause_row(str(job["space_id"])) is not None:
            raise ValueError("embedding_paused")
        with self._connect() as conn:
            conn.execute(
                "UPDATE vector_space_jobs SET status = 'queued', error = NULL, "
                "error_code = NULL, updated_at = now() WHERE job_id = %s",
                (job_id,),
            )
        self._spawn(str(job_id))
        return self.job(job_id)

    # ------------------------------------------------------------------ 启动对账

    RECONCILE_CANCEL_CODE = "canceled_by_reconcile"

    def reconcile_configured(self, embedder, *, provider: str | None = None,
                             model: str | None = None) -> dict:
        """启动对账：配置的 embedding 模型（embedder 自述）vs 知识域默认向量空间。

        embedding/重排模型是配置托管（只在 models.yaml 维护、改绑 = 改文件 + 重启），
        多空间并存与手动「构建 → 切换」失去存在理由，本方法把「换模型」收口成一个
        动作（装配根在启动期后台线程调用一次；幂等，重启中断可重来）：

        - 一致（默认空间身份 == 配置模型身份）：``noop``——向量与增量补嵌照旧；
        - 不一致（更换模型 / 维度变化）：单事务清空 ``knowledge_chunk_vectors``
          （知识 + 日记 + 图库备注向量都在这张表）、按库绑定全部置 NULL、归档
          其他知识域空间、清掉知识域暂停记录；目标空间落 ``ready`` 后登记
          **切换作业**（复用既有机制：全量差集嵌入 → 校验 → 设默认并激活；
          渠道级失败暂停、进度可查、重启中断可重试）。旧向量不保留——是否备份
          由用户自理（备份功能在设置页）。
        - 首次安装（知识域没有任何空间）：只建不清，同样走切换作业。

        维度探测失败（服务商未就绪/密钥错）：``skipped``——不清不建，向量腿降级
        关键词检索，下次启动再对账。返回摘要供日志/测试：
        ``{action, space_id, previous_space_id, cleared_vectors, cleared_bindings,
        job_id, reason?, error?}``，``action`` ∈ noop / rebuild / skipped。
        """
        provider = str(provider or getattr(embedder, "provider", "") or "").strip() \
            or "unknown"
        model = str(model or getattr(embedder, "model", "") or "").strip()
        if embedder is None or not model:
            logger.warning(
                "向量空间启动对账跳过：embedding 模型未配置或装配失败"
                "（向量检索降级关键词检索）")
            return {"action": "skipped", "reason": "embedder_unconfigured"}
        try:
            dimensions = self._probe_dimensions(embedder)
        except Exception as exc:  # noqa: BLE001 — 探测失败 = 本次不对账（下次启动重试）
            logger.warning(
                "向量空间启动对账跳过：embedding 维度探测失败（{}）——不清不建，"
                "向量检索降级关键词检索，下次启动重试", _error_text(_failure_detail(exc)))
            return {"action": "skipped", "reason": "dimension_probe_failed",
                    "error": exc.__class__.__name__}
        target = VectorSpace(provider=provider, model=model, dimensions=dimensions)
        target_id = target.space_id
        current = self.active_space()
        if current is not None and str(current["space_id"]) == target_id:
            logger.info(
                "向量空间启动对账：默认空间与配置模型一致（{}/{}），无需重建", provider, model)
            return {"action": "noop", "space_id": target_id,
                    "previous_space_id": target_id}
        wiped = self._reconcile_wipe(target_id)
        self._reconcile_stage_target(target)
        self.clear_stores()  # 旧空间的 store 缓存引用着旧模型身份，全部失效
        summary = {
            "action": "rebuild",
            "space_id": target_id,
            "provider": provider,
            "model": model,
            **wiped,
        }
        try:
            job = self.start_switch(target_id)
        except ValueError as exc:
            # 理论上不会发生（启动期无在跑作业）；发生时清场已落盘、空间已 ready，
            # 用户可在设置页重试切换/或下次启动再对账。
            logger.warning(
                "向量空间启动对账：切换作业未能启动（{}），空间已就绪为 ready，"
                "请在设置页重试或重启服务", exc)
            summary["error"] = str(exc)
            return summary
        summary["job_id"] = job.get("job_id")
        if wiped["had_previous"]:
            logger.warning(
                "embedding 模型已更换（{} → {}/{}）：已清空 {} 条向量、{} 个按库绑定，"
                "后台重新嵌入全部知识/日记片段（旧向量不保留；需要留底请提前用备份功能）",
                wiped["previous_label"], provider, model,
                wiped["cleared_vectors"], wiped["cleared_bindings"])
        else:
            logger.info(
                "首次构建知识向量空间（{}/{}）：后台全量嵌入", provider, model)
        return summary

    def _reconcile_wipe(self, target_id: str) -> dict:
        """对账清场（单事务，只碰知识域）：清全部知识向量、按库绑定置 NULL、
        取消旧空间在跑作业、归档其他知识域空间、清知识域暂停记录。

        对话原文域的向量与空间按模型自动分空间（recall/store），不受影响。返回
        ``{had_previous, previous_space_id, previous_label, cleared_vectors,
        cleared_bindings}``。
        """
        with self._connect() as conn:
            with conn.transaction():
                default_row = conn.execute(
                    "SELECT space_id, provider, model FROM vector_spaces "
                    "WHERE domain = 'knowledge' AND is_default AND status = 'active' "
                    "LIMIT 1"
                ).fetchone()
                had_previous = conn.execute(
                    "SELECT 1 FROM vector_spaces WHERE domain = 'knowledge' LIMIT 1"
                ).fetchone() is not None
                cleared = conn.execute("DELETE FROM knowledge_chunk_vectors").rowcount
                bindings = conn.execute(
                    "UPDATE knowledge_libraries SET embedding_space_id = NULL "
                    "WHERE embedding_space_id IS NOT NULL"
                ).rowcount
                conn.execute(
                    "UPDATE vector_space_jobs SET status = 'canceled', error = %s, "
                    "error_code = %s, updated_at = now() "
                    "WHERE space_id <> %s AND status IN ('queued', 'running')",
                    ("embedding 模型已更换（启动对账清场）", self.RECONCILE_CANCEL_CODE,
                     target_id),
                )
                conn.execute(
                    "UPDATE vector_spaces SET status = 'archived', "
                    "archived_at = COALESCE(archived_at, now()), is_default = false "
                    "WHERE domain = 'knowledge' AND space_id <> %s "
                    "AND status <> 'archived'",
                    (target_id,),
                )
                conn.execute(
                    "DELETE FROM vector_space_pauses WHERE space_id IN "
                    "(SELECT space_id FROM vector_spaces WHERE domain = 'knowledge')"
                )
        previous_id = str(default_row[0]) if default_row is not None else None
        previous_label = (
            f"{default_row[1]}/{default_row[2]}" if default_row is not None else "无")
        return {
            "had_previous": had_previous,
            "previous_space_id": previous_id,
            "previous_label": previous_label,
            "cleared_vectors": int(cleared or 0),
            "cleared_bindings": int(bindings or 0),
        }

    def _reconcile_stage_target(self, space: VectorSpace) -> None:
        """目标空间落 ``ready``（0 向量）：切换作业负责嵌入与校验，成功后才设为
        默认并激活——失败/中断时空间停在 ready，可重试。归档过的同身份空间在此
        复活（archived_at 清空）。"""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO vector_spaces(
                    space_id, provider, model, dimensions, metric,
                    normalization, preprocess_version, status, is_default
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'ready', false)
                ON CONFLICT (space_id) DO UPDATE SET
                    status = 'ready', archived_at = NULL, is_default = false
                """,
                (space.space_id, space.provider, space.model, space.dimensions,
                 space.metric, space.normalization, space.preprocess_version),
            )

    # ------------------------------------------------------------------ 切换

    def start_switch(self, space_id: str, payload: dict | None = None) -> dict:
        """登记并启动「切换默认空间」后台作业，立即返回作业（不阻塞请求）。

        目标空间不存在或非知识域 → KeyError；已是默认空间 → 返回已完成作业；
        构建中/失败 → ValueError("space_not_ready")；有排队/运行中的构建或切换
        作业 → ValueError("job_running")。补齐、清理残留与设为默认都在后台作业
        里完成；进度与结果经 ``job()`` 与 ``list_spaces()`` 的 ``job`` 字段查看。
        """
        space_id = str(space_id)
        target = load_space(self.dsn, schema=self.schema, space_id=space_id)
        if target is None or self._space_domain(space_id) != "knowledge":
            raise KeyError(space_id)
        if target["status"] == "active" and bool(target.get("is_default")):
            existing = self._latest_job(space_id)
            if existing is not None and existing.get("kind") == JOB_KIND_SWITCH:
                return existing
            return {
                "job_id": None, "space_id": space_id, "kind": JOB_KIND_SWITCH,
                "status": "ready", "processed": 0, "total": 0,
                "batch_size": self.batch_size, "error": None, "error_code": None,
                "pause": None, "space": target,
            }
        if target["status"] in ("building", "failed"):
            raise ValueError("space_not_ready")
        payload = dict(payload or {})
        batch_size = payload.get("batch_size", self.batch_size)
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("invalid_batch_size")
        with self._start_guard:
            running_switch = self._running_switch_job()
            if running_switch is not None:
                job = self._load_job(running_switch)
                if job is not None and str(job.get("space_id")) == space_id:
                    return self.job(running_switch)  # 幂等：同一空间重复点击
                raise ValueError("job_running")
            if self._running_job(space_id) is not None:
                raise ValueError("job_running")
            job_id = "vsw_" + uuid.uuid4().hex
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO vector_space_jobs(
                        job_id, space_id, status, processed, total, batch_size, kind
                    ) VALUES (%s, %s, 'queued', 0, 0, %s, %s)
                    """,
                    (job_id, space_id, int(batch_size), JOB_KIND_SWITCH),
                )
        self._spawn(job_id)
        item = self.job(job_id)
        item["space"] = load_space(self.dsn, schema=self.schema, space_id=space_id)
        return item

    def _latest_job(self, space_id: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {', '.join(_JOB_KEYS)} FROM vector_space_jobs "
                "WHERE space_id = %s ORDER BY created_at DESC, job_id DESC LIMIT 1",
                (str(space_id),),
            ).fetchone()
        return _job_dict(row) if row is not None else None

    def switch(self, space_id: str) -> dict:
        """同步切换默认空间（兼容内部/测试调用）：登记切换作业并当场跑完。

        失败时按旧口径抛出 ValueError（``embedding_paused`` / ``space_not_ready`` /
        ``embedder_unavailable``）或 RuntimeError("switch_failed")。
        """
        job = self.start_switch(space_id)
        if job.get("status") != "ready":
            job = self.run_job(job["job_id"])
        if job.get("status") != "ready":
            code = str(job.get("error_code") or "")
            error = str(job.get("error") or "")
            if code == "embedding_paused" or error == "embedding_paused":
                raise ValueError("embedding_paused")
            if error in ("space_not_ready", "embedder_unavailable"):
                raise ValueError(error)
            raise RuntimeError("switch_failed")
        space = load_space(self.dsn, schema=self.schema, space_id=str(space_id))
        return {"active_space_id": str(space_id), "default_space_id": str(space_id),
                "space": space, "embedded": int(job.get("processed") or 0)}

    def _run_switch(self, job_id: str, target: dict) -> dict:
        """后台执行「切换默认空间」作业：补齐差集并校验，成功后才设为默认并激活。

        逐库 embedding 后知识域可同时有多个 active 空间：旧默认空间只有没有任何
        知识库显式绑定时才归档，被绑定的旧默认保持 active（否则绑定库写不进去）；
        其他 active 空间（被库绑定的）一律保持原状。
        """
        space_id = str(target["space_id"])
        if target["status"] in ("building", "failed"):
            return self._fail_job(job_id, space_id, "space_not_ready", keep_active=True)

        # 读取顺序同 _run_build：先已有向量、后 chunk 快照，快照之后写入目标空间的
        # 向量（仍绑定它的日记索引器等）不会进入下面的残留集合。switch 后目标是
        # 默认空间：只处理未绑定库 + 显式绑定目标空间的库（绑定其他空间的库排除，
        # 不把它的正文发给目标空间模型商、也不改动它的向量）。
        dims = int(target["dimensions"])
        provider_name = str(target.get("provider") or "unknown")
        model_name = str(target.get("model") or "")
        existing = self._vector_map(space_id)
        with self._connect() as conn:
            bindings = self._library_bindings(conn)
        rows = self._target_rows(
            list(self.knowledge_store.iter_chunks()), bindings, space_id,
            target_is_default=True)
        expected = {
            chunk_key(row["doc_id"], row["version"], row["seq"]): row for row in rows
        }
        missing = [
            (key, row) for key, row in expected.items()
            if key not in existing
            or existing[key]["text"] != str(row["text"])
            or existing[key]["dims"] != dims
        ]
        embedded = 0
        total = len(missing)
        previous_status = target["status"]
        self._update_job(job_id, total=total, processed=0)
        if missing:
            # 暂停期间不补齐：切换本身也会向上游发请求，先要人工「检测」通过
            pause = self._pause_row(space_id)
            if pause is not None:
                return self._fail_paused_job(
                    job_id, space_id, pause, keep_active=True)
            embedder = self._resolve_embedder(target)
            if embedder is None:
                return self._fail_job(
                    job_id, space_id, "embedder_unavailable",
                    keep_active=True, error_code="embedder_unavailable")
            if previous_status != "active":
                self._set_status(space_id, "building")
            batch_size = max(1, int(self._load_job(job_id)["batch_size"]))
            original_batch = getattr(embedder, "batch_size", None)
            try:
                if original_batch is not None and int(original_batch) != batch_size:
                    embedder.batch_size = batch_size
                store = self.vector_store(space_id, embedder=embedder)
                for start in range(0, total, batch_size):
                    # 补齐途中被标暂停（例如另一条构建失败）或模型被停用：立即停手
                    pause = self._pause_row(space_id)
                    if pause is not None:
                        raise _SpacePaused(pause)
                    if not self._embedder_allowed(provider_name, model_name):
                        raise _SpacePaused({
                            "code": "embedder_unavailable", "label": "模型不可用"})
                    batch = missing[start:start + batch_size]
                    vectors = embedder.embed(
                        [str(row["text"]) for _key, row in batch]
                    )
                    if len(vectors) != len(batch):
                        raise RuntimeError("embedding_count_mismatch")
                    store.upsert(
                        [self._chunk_payload(key, row, space_id) for key, row in batch],
                        vectors,
                    )
                    embedded += len(batch)
                    self._update_job(job_id, processed=embedded)
                if not self._embedder_allowed(provider_name, model_name):
                    raise _SpacePaused({
                        "code": "embedder_unavailable", "label": "模型不可用"})
                if not self._validate_space(space_id, dims, expected):
                    raise RuntimeError("validation_failed")
            except _SpacePaused as exc:  # 暂停期间不补嵌：还原状态，绝不激活
                if previous_status != "active":
                    self._set_status(space_id, previous_status)
                return self._fail_paused_job(
                    job_id, space_id, exc.pause, keep_active=True)
            except Exception as exc:  # noqa: BLE001 — 失败还原状态，绝不激活
                if previous_status != "active":
                    self._set_status(space_id, previous_status)
                detail = _failure_detail(exc)
                if detail["pause"]:
                    pause = self._record_pause(target, detail)
                    return self._fail_paused_job(
                        job_id, space_id, pause, keep_active=True)
                return self._fail_job(
                    job_id, space_id, "switch_failed", keep_active=True,
                    error_code=str(detail["code"]) if detail["classified"] else None)
            finally:
                if original_batch is not None and int(original_batch) != batch_size:
                    try:
                        embedder.batch_size = original_batch
                    except Exception:  # noqa: BLE001 — 还原失败不影响作业结果
                        pass

        # 目标空间可能是在上次归档之后，才有文档被删除或在同版本下收缩 chunk 数：
        # 这些向量仍留在目标空间里（归档空间只读，不会被日常删除面触达），必须在
        # 激活前清掉，否则重新激活的空间会把已删/已替换的内容当作当前内容返回。
        # 仍匹配当前 chunk 的向量不受影响（归档空间“保留以便快速切回”的语义不变）；
        # 绑定其他空间的库的向量不属于本空间，不清理。
        stale_keys = self._stale_keys(
            existing, expected, bindings, space_id, target_is_default=True)
        try:
            with self._connect() as conn:
                with conn.transaction():
                    if stale_keys:
                        conn.execute(
                            "DELETE FROM knowledge_chunk_vectors "
                            "WHERE space_id = %s AND chunk_key = ANY(%s)",
                            (space_id, stale_keys),
                        )
                    self._promote_default(conn, space_id)
        except Exception as exc:  # noqa: BLE001 — 失败还原状态，绝不激活
            if previous_status != "active":
                self._set_status(space_id, previous_status)
            detail = _failure_detail(exc)
            return self._fail_job(
                job_id, space_id, "switch_failed", keep_active=True,
                error_code=str(detail["code"]) if detail["classified"] else None)
        self._update_job(
            job_id, status="ready", processed=total, total=total,
            error=None, error_code=None)
        return self.job(job_id)

    def _promote_default(self, conn, space_id: str) -> None:
        """在事务内把 space_id 设为知识域默认空间（旧默认按绑定决定去留）。

        旧默认仍是 active 且没有任何知识库显式绑定时才归档；被库绑定的旧默认
        保持 active（只清 is_default），否则绑定库会写不进只读空间。其他域
        （如对话域）的默认/active 空间不受影响。
        """
        previous = conn.execute(
            "SELECT space_id, status FROM vector_spaces "
            "WHERE domain = 'knowledge' AND is_default AND space_id <> %s",
            (space_id,),
        ).fetchall()
        for old_id, old_status in previous:
            old_sid = str(old_id)
            bound = conn.execute(
                "SELECT 1 FROM knowledge_libraries "
                "WHERE embedding_space_id = %s LIMIT 1",
                (old_sid,),
            ).fetchone()
            if str(old_status) == "active" and bound is None:
                conn.execute(
                    "UPDATE vector_spaces SET is_default = false, status = 'archived', "
                    "archived_at = now() WHERE space_id = %s",
                    (old_sid,),
                )
            else:
                conn.execute(
                    "UPDATE vector_spaces SET is_default = false WHERE space_id = %s",
                    (old_sid,),
                )
                if bound is not None and str(old_status) == "active":
                    logger.info(
                        "旧默认向量空间 {} 仍被知识库绑定，保持 active", old_sid)
        conn.execute(
            "UPDATE vector_spaces SET status = 'active', archived_at = NULL, "
            "is_default = true WHERE space_id = %s AND domain = 'knowledge'",
            (space_id,),
        )

    # ------------------------------------------------------------------ 手动检测

    def probe(self, space_id: str) -> dict:
        """对空间绑定的模型发一条最小 embedding 请求（手动「检测」）。

        - 成功：解除该空间的暂停（返回 ``ok=True``、``resumed`` 表示此前确在暂停），
          之后用户可以继续「开始构建 / 重试 / 切换」；
        - 失败：保持暂停并把原因更新为这次失败（超时/鉴权/限流等分类），
          返回 ``ok=False`` 与原因，不抛业务异常（检测结果不是服务端故障）。

        检测请求走 ``retry_session``：暂停/冷却期间也要真的发这一次，否则
        「检测」永远不可能通过。除这一条探针外不再发任何请求。
        """
        space_id = str(space_id)
        space = load_space(self.dsn, schema=self.schema, space_id=space_id)
        if space is None or self._space_domain(space_id) != "knowledge":
            raise KeyError(space_id)
        if int(space["dimensions"]) <= 0:
            raise ValueError("invalid_dimensions")
        paused_before = self._pause_row(space_id) is not None
        client = self._resolve_embedder(space)
        if client is None:
            detail = {"code": "embedder_unavailable", "label": "模型不可用",
                      "http_status": None,
                      "detail": "该空间绑定的 embedding 模型当前无法装配"}
            return self._probe_result(space, False, None, detail, paused_before)
        try:
            from src.llm import health as llm_health  # 局部导入：仅为绕过冷却窗口

            with llm_health.retry_session():
                vectors = client.embed([PROBE_TEXT])
        except Exception as exc:  # noqa: BLE001 — 检测失败是结果，不是服务端故障
            detail = _failure_detail(exc)
            detail["pause"] = True  # 检测失败一律保持/进入暂停
            return self._probe_result(space, False, None, detail, paused_before)
        dims = len(vectors[0]) if vectors and vectors[0] else 0
        if dims <= 0 or dims != int(space["dimensions"]):
            detail = {"code": "embedding_dimension_mismatch", "label": "维度与空间不一致",
                      "http_status": None,
                      "detail": f"空间 {space['dimensions']} 维，模型本次返回 {dims} 维"}
            return self._probe_result(space, False, dims, detail, paused_before)
        self._clear_pause(space_id)
        logger.info("向量空间检测通过，已解除暂停：space={} model={}",
                    space_id, space.get("model"))
        return self._probe_result(space, True, dims, None, paused_before)

    def _probe_result(self, space: dict, ok: bool, dims: int | None,
                      detail: dict | None, paused_before: bool) -> dict:
        space_id = str(space["space_id"])
        pause = None
        if detail is not None:
            pause = self._record_pause(space, detail, probe=True)
        latest = load_space(self.dsn, schema=self.schema, space_id=space_id) or space
        return {
            "space_id": space_id,
            "ok": bool(ok),
            "dimensions": dims,
            "resumed": bool(ok and paused_before),
            "pause": pause,
            "reason": None if ok else {
                "code": str((detail or {}).get("code") or "embedding_probe_failed"),
                "label": str((detail or {}).get("label") or ""),
                "detail": str((detail or {}).get("detail") or ""),
            },
            "space": latest,
        }

    # ------------------------------------------------------------------ 重排设置

    def get_rerank(self) -> dict:
        """重排设置 + 运行状态（GET /config/rerank）。

        `enabled` = 设置页开关（PG retrieval_settings）；`state` = 重排器真实状态
        （enabled / cooldown / failed_last / unconfigured / off），`reason` 说明
        为什么没在重排（如未绑定重排模型、协议未配置、模型类别不符），`error` 是
        最近一次失败的错误码与原因，`retry_at`/`cooldown_seconds` 是恢复时间——
        错误不只落日志，管理面可读。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM retrieval_settings WHERE key = %s",
                (_RERANK_KEY,),
            ).fetchone()
        enabled = True
        if row is not None and isinstance(row[0], dict):
            enabled = bool(row[0].get("enabled", True))
        out: dict = {"enabled": enabled, "source": "database", "model": None,
                     "protocol": None, "state": None, "reason": None,
                     "error": None, "retry_at": None, "cooldown_seconds": 0.0,
                     "available": False}
        if self.rerank_status_fn is not None:
            try:
                status = self.rerank_status_fn() or {}
                state = status.get("rerank")
                out.update(
                    model=status.get("rerank_model"),
                    protocol=status.get("rerank_protocol"),
                    state=state,
                    reason=status.get("rerank_reason"),
                    error=status.get("rerank_error"),
                    retry_at=status.get("rerank_retry_at"),
                    available=(state == "enabled" and enabled),
                )
            except Exception:  # noqa: BLE001 — 观测失败不拖垮设置面
                out["error"] = {"code": "status_unreadable",
                                "message": "重排状态读取失败", "at": None}
        return out

    def set_rerank(self, payload: dict | None) -> dict:
        payload = dict(payload or {})
        if "enabled" in payload:
            value = payload["enabled"]
        elif "rerank" in payload:
            value = payload["rerank"]
        else:
            raise ValueError("invalid_rerank")
        if not isinstance(value, bool):
            raise ValueError("invalid_rerank")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO retrieval_settings(key, value, updated_at)
                VALUES (%s, %s, now())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value, updated_at = now()
                """,
                (_RERANK_KEY, Jsonb({"enabled": value})),
            )
        return self.get_rerank()
