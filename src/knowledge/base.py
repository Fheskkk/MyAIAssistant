"""knowledge/base.py ——知识库：长期 collection、三档处理与手术。

 我是：知识面的语义层——collection 命名、分档路由、摘要生产与清理都在
知识域；底层原语全部经构造注入的 PG 知识集合面（PgKnowledgeCollections）。
我不是：
上传协议面（multipart 归 adapters/web）、不是工具注册表（file_search 的
REGISTRY 写入经 storage/extension 装配槽由 tools 侧完成——knowledge→tools
无 import 边）。

collection 名面（冻结 + 本实现大文件扩展）：
- knowledge_permanent          长期知识库（全部资料的归宿）
- knowledge_file_{kb_id}       大文件专属 collection（file_search 只检它，
                               "只在该文件的 collection 检索"字面）

单时间线下不再有会话临时资料作用域（session: 作用域、promote 与 drop_session
已下线）；历史 scope='session' 行由迁移 020 归为普通 permanent 资料。

三档处理（判据 = doc.text 字符数，阈值来自 knowledge.yaml `knowledge:` 段）：
- 小（< small_tier_max_chars，默认 4K）：全文进待注入态（不进任何 collection）；
  kb_id 为 None（不进库无身份）；
- 中（small - large）：结构化摘要（标题层级+首句，纯规则不调 LLM）进待注入态 +
  全文入库（permanent collection）；kb_id 真值；
- 大（> large_tier_min_chars，默认 20K）：同中档 + 全文入专属 collection +
  按需注册 file_search 工具（经 storage/extension 槽位）。

待注入态（injected 接线缝）：小档全文与中/大档摘要是"不进库（小）或不便
全量检索（中/大摘要）也要进 injected 段"的注入源——存实例内存态，
经 ContextBuilder 的 pending_source 并入辐条②。上限 pending_limit 封顶防
上下文洪泛。

大文件全文的**双域落库**定策：scope collection（合并检索可见）+ 专属
collection（file_search 的检索域，结构化隔离）。DELETE 手术双域摘除。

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

    公开面：add / ingest / search / pending_injections / delete / meta。
    构造面在 collections 之外收敛两条可注入端口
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

    def add(self, doc: _file_parser.ParsedDoc, scope: str = "permanent") -> str:
        """入库（add(doc, scope='permanent') -> kb_id）。

        单时间线下只有长期库：scope 仅接受 'permanent'（缺省），会话临时作用域
        已下线（传入 session: 等其它值明确拒绝）。全文切片入 permanent
        collection，metadata 携 source/scope/kb_id。
        """
        raw = str(scope or "permanent").strip()
        if raw != "permanent":
            raise ValueError(
                f"add 的 scope 仅支持 'permanent'（会话临时作用域已下线）：{scope!r}"
            )
        kb_id = _new_kb_id()
        chunks = self._chunker.chunk(doc)
        self._add_chunks(PERMANENT_COLLECTION, kb_id, chunks, doc, "permanent")
        self._register(kb_id, doc, "permanent", MODE_INDEXED, chunks=len(chunks),
                       collection=PERMANENT_COLLECTION,
                       scope_collection=PERMANENT_COLLECTION)
        return kb_id

    def ingest(self, doc: _file_parser.ParsedDoc, scope="permanent",
               filename: str = "", *, extra_metadata: dict | None = None
               ) -> tuple[str | None, str]:
        """上传三档路由（上传 API 的"分档路由"落点）→ (kb_id, mode)。

        单时间线下只有长期库（scope 缺省/空串 = permanent；其它值明确拒绝）。
        小档：全文进待注入态，**不写任何 collection**（kb_id=None——不进库
        无身份）；中/大档：全文入库（大档入专属 collection）+ 摘要进待注入态
        + 大档触发 file_search 按需注册。
        extra_metadata（图片资料支路，可选）：条目级附加键——原样并入
        每个 chunk metadata（加法，不改既有键语义；不传 = 不加附加键）；携带时
        跳过小档待注入态直接入库（图片条目的存在意义是可检索文本——caption
        恒进索引，与对话摄取口径不同）。
        """
        raw = str(scope or "permanent").strip()
        if raw != "permanent":
            raise ValueError(
                f"ingest 的 scope 仅支持 'permanent'（会话临时作用域已下线）：{scope!r}"
            )
        scope_key = "permanent"
        text = str(doc.text or "")
        n = len(text)
        if n < self._config.small_tier_max_chars and extra_metadata is None:
            self._remember_pending(doc, None, MODE_INJECTED,
                                   text, kind="fulltext")
            return None, MODE_INJECTED

        kb_id = _new_kb_id()
        chunks = self._chunker.chunk(doc)
        scope_collection = PERMANENT_COLLECTION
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
        self._remember_pending(doc, kb_id, mode,
                               structured_summary(
                                   doc, self._config.summary_max_sections,
                                   max_chars=self._config.summary_max_chars,
                               ),
                               kind="summary")
        return kb_id, mode

    def _remember_pending(self, doc: _file_parser.ParsedDoc, kb_id: str | None,
                          mode: str, text: str, kind: str) -> None:
        """待注入态登记（不进库的注入源；洪泛封顶——超出淘汰最旧）。"""
        self._pending.append(
            {
                "kind": kind,
                "kb_id": kb_id,
                "title": str(doc.title),
                "mode": mode,
                "scope": "permanent",
                "text": text,
            }
        )
        if len(self._pending) > self._config.pending_limit:
            self._pending = self._pending[-self._config.pending_limit:]

    def pending_injections(self) -> list[Chunk]:
        """待注入态 → Chunk（ContextBuilder 的 pending_source 并入辐条②，不经集合面检索）。

        单时间线全局池：全部条目属于 default 库内容（metadata.scope='permanent'），
        ContextBuilder 在 default 库未授权时不注入（见 kernel/context.py 的
        ``_gate_pending``）。
        """
        out: list[Chunk] = []
        for item in self._pending:
            out.append(
                Chunk(
                    content=item["text"],
                    metadata={
                        "source": "knowledge",
                        "scope": "permanent",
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

    def search(self, query, k: int = 5, filters=None) -> list[Chunk]:
        """合并检索（knowledge_permanent 长期库）。

        过滤能力面：`filters={"library_id": ...}` 限定逻辑库
        （只落检索层能力面，**不给模型开放 library_id 参数**）。
        缺省 None = 不加过滤（全库）。检索只读——缺席 collection 不凭空创建。
        """
        where = _normalize_filters(filters)
        searcher = self._searcher
        if where:
            return searcher.search(str(query or ""), max(1, int(k)), filters=where)
        return searcher.search(str(query or ""), max(1, int(k)))

    # ------------------------------------------------------------- 手术与元信息

    def delete(self, kb_id) -> None:
        """删除资料（DELETE /knowledge/files/{doc_id}）。未知 kb_id → KeyError。

        手术面：scope collection 内按 kb_id 条件摘除切片（合并检索不再命中）
        + 大档专属 collection 整体摘除（file_search 不再检出）——双域落库的
        对偶双域摘除。历史遗留 session 作用域行已由迁移归为普通资料，同样
        走这条用户删除路径，不存在会误删其它永久资料的特殊分支。"""
        key = str(kb_id or "")
        info = self._registry.get(key)
        if info is None:
            lookup = getattr(self._collections, "describe", None)
            info = lookup(key) if callable(lookup) else None
        if info is None:
            raise KeyError(f"未知资料 kb_id：{key}")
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

        长期保存的大文件按其文档的 library_id 过滤已授权库——候选集过滤发生在这里
        （结果文本进模型之前），不在渲染阶段才摘除；授权对象不可用（装配未
        就绪/读取失败）时，一律不可检索（失败关闭）。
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
        """按文档 library_id 过滤大文件专属 collection。

        全部大文件资料（历史会话临时件已由迁移归为普通资料）都按文档的
        library_id 过滤：授权对象经 ``storage.extension.library_access()``
        运行期现查；对象缺席、库查询异常、授权查询异常 → 该文档不可检索
        （失败关闭）。
        """
        if not names:
            return names
        doc_ids = [name[len(_FILE_COLLECTION_PREFIX):] for name in names]
        library_ids = self._library_ids_of(doc_ids)
        access = extension_slot.library_access()
        out = []
        for name, doc_id in zip(names, doc_ids):
            library_id = library_ids.get(doc_id)
            if access is None or library_id is None:
                continue  # 授权对象缺席 / 库查询失败或缺行：不可检索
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
