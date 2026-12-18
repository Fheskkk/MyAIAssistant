"""soul/render.py —— render_full() → str：三部分全文拼接，不截尾、不降级。

拼接顺序（冻结）：identity.md → values.md → relationship.md。
段落粒度 = 空行分隔的块；非空段落之间以一个空行（两个换行符）拼接，与写入侧
段落切分同口径。容量限制在写入侧（operations.FILE_CAPACITY），渲染侧永远
全文注入，没有预算、降级序或 clipped。

占位符在渲染期替换：{{ai_name}}/{{user_name}} 换成名称记录里的当前值；
存档正文本身永远是占位符形态（写入侧 placeholders.to_placeholders 保证）。

失败策略：账本读不到，或三个文件里任一个状态是 unreadable，就返回本进程
上一次成功的渲染结果（report state='stale'，记一条警告）；从未成功过则返回
空串（state='unavailable'，记错误日志）。missing 的文件按空文本处理，计入
read_errors，只警告一次。

渲染结果按 state/soul_versions.json 与三个灵魂文件的 os.stat 签名
（st_mtime_ns、st_ctime_ns、st_size、st_ino）加名称记录缓存：签名命中就直接
返回缓存文本，不再解析账本。
"""

from __future__ import annotations

import os
from pathlib import Path

from loguru import logger

from src.soul import placeholders

# 拼接顺序（接口契约冻结：identity + values + relationship，三部分到底）。
FILE_ORDER: tuple[str, ...] = ("identity.md", "values.md", "relationship.md")

_LAST_REPORTS: dict[str, dict] = {}
_LAST_TEXTS: dict[str, str] = {}
_LAST_SIGNATURES: dict[str, tuple] = {}
_WARNED_MISSING: set[tuple[str, str]] = set()
_WARNED_STALE: set[str] = set()


def _file_signature(path: Path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


def _capacity(name: str) -> int:
    from src.soul.operations import FILE_CAPACITY
    return FILE_CAPACITY[name]


class SoulRenderer:
    """soul/*.md 渲染器（器官自渲染：kernel 只拿全量字符串）。"""

    def __init__(self, soul_dir: Path, *, names_provider=None) -> None:
        self._soul_dir = Path(soul_dir)
        if names_provider is None:
            from src.soul.operations import _default_names_provider
            names_provider = _default_names_provider(self._soul_dir.parent)
        self._names_provider = names_provider

    def render_full(self) -> str:
        text, report = self.render_with_report()
        _LAST_REPORTS[str(self._soul_dir.absolute())] = {**report, 'observation': 'actual_render'}
        return text

    def last_report(self):
        return _LAST_REPORTS.get(str(self._soul_dir.absolute()))

    def render_with_report(self, *, view=None, overrides=None):
        from src.storage import governance as durable
        key = str(self._soul_dir.absolute())
        names = self._names_provider()
        cache_key = None
        if view is None and overrides is None:
            ledger_path = self._soul_dir.parent / 'state' / 'soul_versions.json'
            signature = (_file_signature(ledger_path),
                         *(_file_signature(self._soul_dir / name) for name in FILE_ORDER),
                         names.ai_name, names.user_name)
            cache_key = signature
            if key in _LAST_TEXTS and _LAST_SIGNATURES.get(key) == signature:
                return _LAST_TEXTS[key], _LAST_REPORTS.get(key, {'state': 'ok'})
        try:
            from src.soul.operations import committed_view
            view = committed_view(self._soul_dir.parent) if view is None else view
        except durable.StateUnreadable:
            return self._fallback(key, reason='state_unreadable')
        if any(state['state'] == 'unreadable' for state in view['file_states'].values()):
            return self._fallback(key, reason='state_unreadable')
        files = {item['file']: item for item in view['files']}
        for name, body in (overrides or {}).items():
            version = 'preview-' + durable.digest(body)
            from src.soul.operations import paragraphs
            files[name] = {'version': version, 'paragraphs': paragraphs(body, version), 'content': body}
        read_errors = []
        parts = []
        for name in FILE_ORDER:
            item = files.get(name)
            if item is None or view['file_states'].get(name.removesuffix('.md'), {}).get('state') == 'missing':
                missing_key = (key, name)
                if missing_key not in _WARNED_MISSING:
                    logger.warning('灵魂文件缺失，按空文本渲染：{}', name)
                    _WARNED_MISSING.add(missing_key)
                read_errors.append({'file': name, 'state': 'missing'})
                if item is None:
                    continue
            blocks = [p['content'] for p in item['paragraphs'] if p['content'].strip()]
            if blocks:
                parts.append('\n\n'.join(blocks))
        text = placeholders.render_placeholders('\n\n'.join(parts), names)
        report = dict(state='ok', rendered_hash=durable.digest(text),
            file_versions={n: files[n]['version'] for n in FILE_ORDER if n in files},
            files=[{'file': n, 'chars': len(files[n]['content']), 'capacity': _capacity(n)}
                   for n in FILE_ORDER if n in files],
            total_chars=sum(len(files[n]['content']) for n in FILE_ORDER if n in files),
            read_errors=read_errors,
            names=dict(ai_name=names.ai_name, user_name=names.user_name,
                       revision=names.revision, state=names.state))
        if cache_key is not None:
            _LAST_TEXTS[key] = text
            _LAST_SIGNATURES[key] = cache_key
            _LAST_REPORTS[key] = report
            _WARNED_STALE.discard(key)
        return text, report

    def _fallback(self, key, *, reason):
        if key in _LAST_TEXTS:
            if key not in _WARNED_STALE:
                logger.warning('灵魂渲染失败，回退到上一次成功渲染：{}（{}）', key, reason)
                _WARNED_STALE.add(key)
            report = {**_LAST_REPORTS.get(key, {}), 'state': 'stale'}
            return _LAST_TEXTS[key], report
        logger.error('灵魂渲染失败且无历史成功渲染：{}（{}）', key, reason)
        report = dict(state='unavailable', rendered_hash=None, file_versions={}, files=[],
                      total_chars=0, read_errors=[{'file': None, 'state': reason}], names=None)
        return '', report
