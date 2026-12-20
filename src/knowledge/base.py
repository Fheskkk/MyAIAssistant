"""knowledge/base.py ——知识库：长期/临时 collection、三档处理、迁移与手术。

 我是：知识面的语义层——collection 命名、分档路由、摘要生产、迁移与清理都在
知识域；底层原语全部经构造注入的 PG 知识集合面（PgKnowledgeCollections）。
我不是：
上传协议面（multipart 归 adapters/web）、不是工具注册表（file_search 的
REGISTRY 写入经 storage/extension 装配槽由 tools 侧完成——knowledge→tools
无 import 边）。

collection 名面（冻结 + 本实现大文件扩展）：
- knowledge_permanent          长期知识库（promote 的归宿，drop 不波及）
- knowledge_session_{sid}      会话临时知识库（session 结束 drop，隔离硬边界）
- knowledge_file_{kb_id}       大文件专属 collection（file_search 只检它，
                               "只在该文件的 collection 检索"字面）

三档处理（判据 = doc.text 字符数，阈值来自 knowledge.yaml `knowledge:` 段）：
- 小（< small_tier_max_chars，默认 4K）：全文进待注入态（不进任何 collection）；
  kb_id 为 None（不进库无身份）；
- 中（small - large）：结构化摘要（标题层级+首句，纯规则不调 LLM）进待注入态 +
  全文入库（scope collection）；kb_id 真值；
- 大（> large_tier_min_chars，默认 20K）：同中档 + 全文入专属 collection +
  按需注册 file_search 工具（经 storage/extension 槽位）。

待注入态（injected 接线缝）：小档全文与中/大档摘要是"不进库（小）或不便
全量检索（中/大摘要）也要进 injected 段"的注入源——存实例内存态，
经 ContextBuilder 的 pending_source 并入辐条②。存活语义：不随检索消耗，session 结束
（drop_session）随会话清理；上限 pending_limit 封顶防上下文洪泛。

大文件全文的**双域落库**定策：scope collection（合并检索可见）+ 专属
collection（file_search 的检索域，结构化隔离）。DELETE 手术双域摘除；
promote 迁移 scope collection 内切片（专属域就地保留，kb_id 不变）。

 硬边界：本模块零事件写入、零记忆写入；
共享数据类型 Chunk 定义在 common/chunk。
"""

from __future__ import annotations

import uuid

from loguru import logger

from src.knowledge.chunking import structured_summary
from src.knowledge.config import KnowledgeConfig, load_knowledge_config
from src.knowledge.names import (
    _FILE_COLLECTION_PREFIX,
    MODE_FILE_SEARCH,
    MODE_INDEXED,
    MODE_INJECTED,
    PERMANENT_COLLECTION,
    file_collection,
    session_collection,
)
from src.knowledge.ports import (
    CollectionSearchPort,
    DefaultChunker,
)
from src.common.chunk import Chunk
from src.storage import extension as extension_slot
from src.storage import file_parser as _file_parser  # 模块名导入（ParsedDoc 经属性访问）


def _new_kb_id() -> str:
    """资料身份 ID（前缀防呆精神：kb_ + 随机 hex；URL 与 collection
    名双安全——hex 无连字符，knowledge_file_{kb_id} 恒为合法 collection 名）。"""
    return f"kb_{uuid.uuid4().hex}"


def _normalize_filters(filters) -> dict:
    """检索 metadata 过滤归一：mapping → 浅拷贝；其余/空 → {}。"""
    if filters is None:
        return {}
    try:
        return {str(key): value for key, value in dict(filters).items()}
    except (TypeError, ValueError):
        return {}


class KnowledgeBase:
    """知识库（KnowledgeBase(collections)——collections 为 PG 知识集合面，构造注入）。

    公开面：add / ingest / search / promote / drop_session /
    pending_injections / delete / meta。构造面在 collections 之外收敛两条可注入端口
    （关键字-only；默认实现见 ports.py）：
    - config=KnowledgeConfig：生效配置（缺席 = 构造期装载 knowledge.yaml）；
    - chunker=：切块策略（默认 DefaultChunker(config)）；
    - searcher=：检索器（默认 CollectionSearchPort(collections)）。
    知识 chunk 的向量由检索层补嵌，本域不做嵌入调用。
    """

    def __init__(self, collections, *, config: KnowledgeConfig | None = None,
                 chunker=None, searcher=None) -> None:
        self._collections = collections
        self._config = config if config is not None else load_knowledge_config()
        self._chunker = chunker if chunker is not None else DefaultChunker(self._config)
        self._searcher = searcher if searcher is not None else CollectionSearchPort(collections)
        self._registry: dict[str, dict] = {}   # kb_id → 元信息（GET/DELETE 的权威面）
        self._pending: list[dict] = []         # 待注入态（小档全文 / 中大档摘要）
        # file_search 后端登记（闭包绑定自身——tools 运行期经装配槽解引用，
        # knowledge→tools 无 import 边）
        extension_slot.set_file_search_backend(self._file_search_text)

    # ------------------------------------------------------------- 装配投影

    @property
    def collections(self):
        """底层 PG 知识集合面（装配根复用同一实例）。"""
        return self._collections

    @property
    def config(self) -> KnowledgeConfig:
        """本实例生效配置（构造期快照，只读）。"""
        return self._config

    # ------------------------------------------------------------- 作用域归一

    @staticmethod
    def _normalize_scope(scope, session_id=None) -> tuple[str, str | None]:
        """scope 归一 → (scope_key, sid)。契约形态 "permanent" | f"session:{sid}"；
        ingest 的宽容面（缺省/未识别一律按长期）；"session" + session_id（上传表单
        的两字段形态）归一为会话作用域。"""
        raw = str(scope or "permanent").strip()
        if raw.startswith("session:"):
            sid = raw.split(":", 1)[1].strip()
            return (f"session:{sid}", sid) if sid else ("permanent", None)
        if raw == "session":
            sid = str(session_id or "").strip()
            return (f"session:{sid}", sid) if sid else ("permanent", None)
        return "permanent", None  # permanent 与未识别值：缺省长期

    # ------------------------------------------------------------- 入库

    def _add_chunks(self, collection: str, kb_id: str, chunks: list[str],
                    doc: _file_parser.ParsedDoc, scope_key: str,
                    filename: str = "", *, extra: dict | None = None) -> None:
        metadatas = [
            {
                "source": "knowledge",
                "scope": scope_key,
                "kb_id": kb_id,
                "title": str(doc.title),
                "filename": str(filename),
                "chunk_index": i,
            }
            for i in range(len(chunks))
        ]
        if extra:  # 条目级附加键（图片资料的资产引用/来源/尺寸）——
            for meta in metadatas:  # 加法并入每个 chunk metadata，不改既有键语义
                meta.update(extra)
        self._collections.add_documents(collection, [f"{kb_id}#{i}" for i in range(len(chunks))],
                                   chunks, metadatas)

    def _register(self, kb_id: str, doc: _file_parser.ParsedDoc, scope_key: str,
                  mode: str,
                  filename: str = "", chunks: int = 0, collection: str = "",
                  scope_collection: str = "") -> None:
        self._registry[kb_id] = {
            "kb_id": kb_id,
            "title": str(doc.title),
            "filename": str(filename),
            "scope": scope_key,
            "mode": mode,
            "chars": len(doc.text or ""),
            "chunks": int(chunks),
            "collection": collection,
            "scope_collection": scope_collection,
        }

    def add(self, doc: _file_parser.ParsedDoc, scope) -> str:
        """入库（冻结契约：add(doc, scope) -> kb_id）。

        scope ∈ {"permanent", f"session:{sid}"}（严格面——契约两形态之外
        ValueError）；全文切片入对应 scope collection，metadata 携 source/
        scope/kb_id（来源可区分面）。条数（切片数）随 registry 记账，promote
        以此迁移。
        """
        raw = str(scope or "").strip()
        if raw != "permanent" and not raw.startswith("session:"):
            raise ValueError(
                f"add 的 scope 须为 'permanent' 或 'session:<sid>' 形态：{scope!r}"
            )
        scope_key, sid = self._normalize_scope(raw)
        kb_id = _new_kb_id()
        chunks = self._chunker.chunk(doc)
        collection = PERMANENT_COLLECTION if scope_key == "permanent" else session_collection(sid)
        self._add_chunks(collection, kb_id, chunks, doc, scope_key)
        self._register(kb_id, doc, scope_key, MODE_INDEXED, chunks=len(chunks),
                       collection=collection, scope_collection=collection)
        return kb_id

    def ingest(self, doc: _file_parser.ParsedDoc, scope="permanent", session_id=None,
               filename: str = "", *, extra_metadata: dict | None = None
               ) -> tuple[str | None, str]:
        """上传三档路由（上传 API 的"分档路由"落点）→ (kb_id, mode)。

        小档：全文进待注入态，**不写任何 collection**（kb_id=None——不进库
        无身份）；中/大档：全文入库（大档入专属 collection）+ 摘要进待注入态
        + 大档触发 file_search 按需注册。scope 宽容归一（缺省长期）；解析失败
        已由 file_parser 降级，本方法没有解析失败面。
        extra_metadata（图片资料支路，可选）：条目级附加键——原样并入
        每个 chunk metadata（加法，不改既有键语义；不传 = 不加附加键）；携带时
        跳过小档待注入态直接入库（图片条目的存在意义是可检索文本——caption
        恒进索引，与对话摄取口径不同）。
        """
        scope_key, sid = self._normalize_scope(scope, session_id)
        text = str(doc.text or "")
        n = len(text)
        if n < self._config.small_tier_max_chars and extra_metadata is None:
            self._remember_pending(doc, None, MODE_INJECTED, scope_key, sid,
                                   text, kind="fulltext")
            return None, MODE_INJECTED

        kb_id = _new_kb_id()
        chunks = self._chunker.chunk(doc)
        scope_collection = (PERMANENT_COLLECTION if scope_key == "permanent"
                            else session_collection(sid))
        if n > self._config.large_tier_min_chars:
            # 大档双域落库：scope collection（合并检索可见）+ 专属 collection
            # （file_search 检索域，结构化隔离）——见模块 docstring 双域定策
            self._add_chunks(scope_collection, kb_id, chunks, doc, scope_key,
                             filename, extra=extra_metadata)
            self._add_chunks(file_collection(kb_id), kb_id, chunks, doc, scope_key,
                             filename, extra=extra_metadata)
            self._register(kb_id, doc, scope_key, MODE_FILE_SEARCH, filename,
                           chunks=len(chunks), collection=file_collection(kb_id),
                           scope_collection=scope_collection)
            # 旧 file_search 工具已下线：大文件检索统一走
            # knowledge_search(scope="files")，这里不再按需注册工具。
            mode = MODE_FILE_SEARCH
        else:
            self._add_chunks(scope_collection, kb_id, chunks, doc, scope_key,
                             filename, extra=extra_metadata)
            self._register(kb_id, doc, scope_key, MODE_INDEXED, filename,
                           chunks=len(chunks), collection=scope_collection)
            mode = MODE_INDEXED
        self._remember_pending(doc, kb_id, mode, scope_key, sid,
                               structured_summary(
                                   doc, self._config.summary_max_sections,
                                   max_chars=self._config.summary_max_chars,
                               ),
                               kind="summary")
        return kb_id, mode

    def _remember_pending(self, doc: _file_parser.ParsedDoc, kb_id: str | None,
                          mode: str,
                          scope_key: str, sid: str | None, text: str, kind: str) -> None:
        """待注入态登记（不进库的注入源；洪泛封顶——超出淘汰最旧）。"""
        self._pending.append(
            {
                "kind": kind,
                "kb_id": kb_id,
                "title": str(doc.title),
                "mode": mode,
                "scope": scope_key,
                "session_id": sid,
                "text": text,
            }
        )
        if len(self._pending) > self._config.pending_limit:
            self._pending = self._pending[-self._config.pending_limit:]

    def pending_injections(self, session_id: str | None = None) -> list[Chunk]:
        """待注入态 → Chunk（ContextBuilder 的 pending_source 并入辐条②，不经集合面检索）。

        会话过滤：带 session_id 时只并入（全局件 ∪ 该会话件）；不带 session_id
        → 全量并入——单用户随身语义下宁多注不漏注。

        待注入态不只是会话附件——scope='permanent'（不带会话
        作用域的上传）的小档全文与中/大档摘要也在其中，属于 default 库内容。
        ``Chunk.metadata['scope']``（'permanent' | 'session:<sid>'）是
        ContextBuilder 对 default 库授权门禁的判据：本会话附件不经门禁，其余条目
        在 default 库未授权时不注入——改动 scope 的取值形态须同步
        kernel/context.py 的 ``_gate_pending``。
        """
        out: list[Chunk] = []
        for item in self._pending:
            item_sid = item["session_id"]
            if session_id is not None and item_sid is not None and item_sid != session_id:
                continue
            out.append(
                Chunk(
                    content=item["text"],
                    metadata={
                        "source": "knowledge",
                        "scope": item["scope"],
                        "kb_id": item["kb_id"] or "",
                        "title": item["title"],
                        "injected": item["kind"],
                    },
                )
            )
        return out

    def refine_pending_summary(self, title: str, text: str) -> bool:
        """A8：用模型摘要替换最近一条同标题的待注入摘要（成功 = True）。

        只改待注入态（进程内），不动已入库 collection、不落事件、不改数据库；
        找不到对应条目/文本空白 → False（调用方保留规则摘要）。文本按
        `summary_max_chars` 截断（injected 预算保护，与规则摘要同口径）。
        """
        body = str(text or "").strip()
        if not body:
            return False
        target = None
        for item in reversed(self._pending):
            if item.get("kind") == "summary" and str(item.get("title") or "") == str(title):
                target = item
                break
        if target is None:
            return False
        target["text"] = body[: self._config.summary_max_chars]
        return True

    def search(self, query, k: int = 5, session_id=None,
               filters=None) -> list[Chunk]:
        """合并检索（knowledge_permanent + 当前会话
        knowledge_session_{sid}，来源经 metadata.scope 可区分）。

        会话绑定缝：kw `session_id`；缺省 = 纯长期库检索（"换会话命中消失"的
        语义面：临时件不在 permanent，plain 检索天然不命中）。检索只读——缺席
        collection 不凭空创建（"未用会话 collection 不凭空存在"）。

        过滤能力面：`filters={"library_id": ...}` 限定逻辑库
        （只落检索层能力面，**不给模型开放 library_id 参数**）。
        缺省 None = 不加过滤（全库）。
        """
        which = str(session_id or "").strip() or None
        where = _normalize_filters(filters)
        searcher = self._searcher
        if where:
            return searcher.search(
                str(query or ""), max(1, int(k)), which, filters=where
            )
        return searcher.search(str(query or ""), max(1, int(k)), which)

    # ------------------------------------------------------------- 迁移与清理

    def promote(self, sid) -> int:
        """临时→长期迁移（promote(sid) -> 条数）。

        - 会话 collection 全量条目 upsert 进 knowledge_permanent（id 保持，
          scope 改写 permanent）→ 删除会话 collection；空/未知会话 → 0；
        - 会话期大文件（registry 记账）：专属 collection 就地保留（kb_id 不
          变，file_search 域不变），registry 再归属 permanent——条数计入。
        - registry 指针同步：scope_collection（与中档件的 collection）随迁移
          改指 knowledge_permanent——源会话 collection 已删，手术目标面必须
          跟随迁移归宿，否则 DELETE 打在缺席 collection 上被幂等静默吞噬。
        返回值 = 迁移切片数 + 再归属件数（只锁 int ≥1 / 空会话 0）。
        """
        which = str(sid or "").strip()
        source = session_collection(which)
        entries = self._collections.collection_all(source)
        count = 0
        if entries:
            self._collections.add_documents(
                PERMANENT_COLLECTION,
                [e["id"] for e in entries],
                [e["document"] for e in entries],
                [{**e["metadata"], "scope": "permanent"} for e in entries],
            )
            self._collections.delete_collection(source)
            count += len(entries)
            logger.bind(session_id=which).info(
                "知识库 promote：{} 条切片迁入长期库", len(entries)
            )
        scope_key = f"session:{which}"
        stale_collection = session_collection(which)
        for info in self._registry.values():
            if info.get("scope") == scope_key:
                info["scope"] = "permanent"
                # 指针同步：源会话 collection 已随迁移删除。三种注册形态的
                # scope_collection 要么是旧会话名（add/大档）要么是空串兜底值
                # （ingest 中档）——都是陈旧值，一律改指迁移归宿；collection
                # 守卫式改写，使大档专属 collection 天然不在改写面。
                info["scope_collection"] = PERMANENT_COLLECTION
                if info.get("collection") == stale_collection:
                    info["collection"] = PERMANENT_COLLECTION
                count += 1
        return count

    def drop_session(self, sid) -> None:
        """会话结束清理（契约）：删除会话 collection 与该会话的大文件专属
        collection、清待注入态与会话件 registry 记账。幂等（重复 drop 不炸）；
        已 promote 条目 scope 已归 permanent，不受波及。"""
        which = str(sid or "").strip()
        scope_key = f"session:{which}"
        self._collections.delete_collection(session_collection(which))
        stale = [
            kb_id
            for kb_id, info in self._registry.items()
            if info.get("scope") == scope_key
        ]
        for kb_id in stale:
            if self._registry[kb_id].get("collection", "").startswith(_FILE_COLLECTION_PREFIX):
                self._collections.delete_collection(file_collection(kb_id))
            del self._registry[kb_id]
        self._pending = [
            item
            for item in self._pending
            if not (item["session_id"] == which and item["scope"] == scope_key)
        ]
        logger.bind(session_id=which).info(
            "知识库会话清理：临时 collection 与 {} 件会话资料已删除", len(stale)
        )

    # ------------------------------------------------------------- 手术与元信息

    def delete(self, kb_id) -> None:
        """删除长期库资料（DELETE /files/{kb_id} 仅长期库）。未知 kb_id →
        KeyError（web 410）；会话临时件 → PermissionError（web 403，临时件随
        会话清理或 promote，不走手术）。

        手术面：scope collection 内按 kb_id 条件摘除切片（合并检索不再命中）
        + 大档专属 collection 整体摘除（file_search 不再检出）——双域落库的
        对偶双域摘除。"""
        key = str(kb_id or "")
        info = self._registry.get(key)
        if info is None:
            lookup = getattr(self._collections, "describe", None)
            info = lookup(key) if callable(lookup) else None
        if info is None:
            raise KeyError(f"未知资料 kb_id：{key}")
        if info.get("scope") != "permanent":
            raise PermissionError("仅长期库资料可删除（临时件随会话清理）")
        self._collections.delete_documents(
            str(info.get("scope_collection") or PERMANENT_COLLECTION),
            where={"kb_id": key},
        )
        collection = str(info.get("collection") or "")
        if collection.startswith(_FILE_COLLECTION_PREFIX):
            self._collections.delete_collection(collection)  # 大文件专属域整摘
        self._registry.pop(key, None)
        logger.bind(kb_id=key).info("知识库资料已删除（用户手术权）：{}", info.get("title"))

    def meta(self, kb_id) -> dict | None:
        """资料元信息（GET /files/{kb_id}）；未知/已删 → None（web 410）。

        进程内登记表优先；PG 集合面持久化后，重启亦经 `describe` 恢复身份。
        """
        key = str(kb_id or "")
        info = self._registry.get(key)
        if info is not None:
            return dict(info)
        lookup = getattr(self._collections, "describe", None)
        return lookup(key) if callable(lookup) else None

    # ------------------------------------------------------------- file_search 后端

    def _file_search_text(self, query, kb_id=None) -> str:
        """file_search 工具的检索后端（tools 经装配槽回调）。

        kb_id 在场 → 只检该文件专属 collection（"只在该文件的 collection
        检索"字面）；缺席 → 枚举全部大文件 collection 合并检索（LLM 未带
        形参的降级面，单文件场景等价）。返回纯文本（tool_result：str，8K
        截断归执行边界）。

        长期保存的大文件（文档 scope 不是
        'session'）按其文档的 library_id 过滤已授权库——候选集过滤发生在这里
        （结果文本进模型之前），不在渲染阶段才摘除；授权对象不可用（装配未
        就绪/读取失败）时，长期大文件一律不可检索（失败关闭）。会话大文件
        附件（scope='session'）同样有专属 collection，也在本工具的检索域里，
        但它是用户自己的会话附件而不是库内容：文档行虽落在 default 库，却不
        受库授权开关约束，始终保留。
        """
        q = str(query or "").strip()
        if not q:
            return "（file_search：query 为空，未执行检索）"
        if kb_id:
            targets = [file_collection(str(kb_id))]
        else:
            targets = sorted(
                name
                for name in self._collections.collection_names()
                if name.startswith(_FILE_COLLECTION_PREFIX)
            )
        targets = self._filter_authorised_file_collections(targets)
        if not targets:
            return "（file_search：当前没有已入库、且已授权检索的大文件资料）"
        lines: list[str] = []
        for name in targets:
            for hit in self._collections.query_collection(name, q, self._config.file_search_k):
                title = (hit.get("metadata") or {}).get("title") or name
                lines.append(f"【{title}】{hit['document']}")
        if not lines:
            return "（file_search：未检索到相关内容）"
        return "\n\n".join(lines[: self._config.file_search_k * 2])

    def _filter_authorised_file_collections(self, names: list[str]) -> list[str]:
        """按文档作用域与 library_id 过滤大文件专属 collection。

        - 会话附件（文档 scope='session'）无条件保留：它不是库内容，授权开关
          管的是长期知识库——会话大文件的文档行落在 default 库，若也按库过滤，
          default 库被撤销或授权对象缺席时，用户刚上传的附件就搜不到了；
        - 其余（长期）大文件按文档的 library_id 过滤：授权对象经
          ``storage.extension.library_access()`` 运行期现查（装配早于 main
          补登记也成立）；对象缺席、库查询异常、授权查询异常 → 该文档不可检索
          （失败关闭：没有授权对象，或它本身坏了，都等价于"长期大文件一律不可
          检索"）；
        - 文档不在 knowledge_documents 表里（缺行），或作用域查询异常/读面缺失
          （无法判定是不是会话附件）→ 不可检索。
        """
        if not names:
            return names
        doc_ids = [name[len(_FILE_COLLECTION_PREFIX):] for name in names]
        scope_lookup = getattr(self._collections, "scopes_for", None)
        if not callable(scope_lookup):
            return []
        try:
            scopes = dict(scope_lookup(doc_ids) or {})
        except Exception as exc:  # noqa: BLE001 — 作用域查询异常 = 零候选（失败关闭）
            logger.warning("file_search 文档作用域查询异常（按零候选处理）：{!r}", exc)
            return []
        gated = [doc_id for doc_id in doc_ids if scopes.get(doc_id) not in (None, "session")]
        library_ids = self._library_ids_of(gated)
        access = extension_slot.library_access() if gated else None
        out = []
        for name, doc_id in zip(names, doc_ids):
            scope = scopes.get(doc_id)
            if scope is None:
                continue  # 文档不在 knowledge_documents 表里：同未授权处理
            if scope == "session":
                out.append(name)  # 会话附件：不是库内容，不经库授权
                continue
            library_id = library_ids.get(doc_id)
            if access is None or library_id is None:
                continue  # 授权对象缺席 / 库查询失败或缺行：长期大文件不可检索
            try:
                if access.is_authorised(library_id):
                    out.append(name)
            except Exception as exc:  # noqa: BLE001 — 授权查询异常 = 本条不可检索
                logger.warning("file_search 授权查询异常（按未授权处理）：library_id={} {!r}",
                               library_id, exc)
        return out

    def _library_ids_of(self, doc_ids: list[str]) -> dict:
        """长期大文件的 ``{doc_id: library_id}``；读面缺失/查询异常 = 空映射
        （这些文档按缺行处理，不可检索）。"""
        if not doc_ids:
            return {}
        lookup = getattr(self._collections, "library_ids_for", None)
        if not callable(lookup):
            return {}
        try:
            return dict(lookup(doc_ids) or {})
        except Exception as exc:  # noqa: BLE001 — 查询异常 = 零候选（失败关闭）
            logger.warning("file_search 库授权查询异常（按零候选处理）：{!r}", exc)
            return {}
