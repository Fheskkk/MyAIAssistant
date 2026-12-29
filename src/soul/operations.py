"""Versioned, optimistic, intent-first soul operations: written by the refiner, read by the /soul pages.

The ledger's complete revision is the read barrier: publishing several files is
not a commit. Until the final durable record, readers use the prior full bodies.
"""
from __future__ import annotations

import copy
import difflib
import re
from pathlib import Path

from src.events import new_event
from src.soul import placeholders
from src.storage import governance as durable
from src.storage.reader import iter_events

FILES = ('identity.md', 'values.md', 'relationship.md')
PROMPT_VERSION = 'soul-refine-v3'
FILE_CAPACITY = {'identity.md': 1200, 'values.md': 1600, 'relationship.md': 3200}

# design B7（2026-12-13 用户决定：改名只走设置）：'refine' 写入的正文里，
# “名字：”/“用户名：”这两行的值必须恰是占位符（允许两侧空格和一个尾随句号），
# 否则拒绝——避免改名请求绕过 to_placeholders() 的“当前名字原文换占位符”规则，
# 直接写死一个新名字。冒号可全角可半角；两侧允许空格；值允许一个尾随句号“。”。
_NAME_LINE_RE = re.compile(r'^[ \t]*名字[：:][ \t]*(\S.*?)[ \t]*$', re.MULTILINE)
_USER_NAME_LINE_RE = re.compile(r'^[ \t]*用户名[：:][ \t]*(\S.*?)[ \t]*$', re.MULTILINE)


def _check_name_lines(text, file):
    """「名字：」/「用户名：」行的值必须恰是占位符（允许尾随句号），否则抛出
    SoulRejection('invalid_content', {'reason': 'name_line', 'file': file})。"""
    from src.soul.placeholders import AI_NAME_TOKEN, USER_NAME_TOKEN

    for pattern, token in ((_NAME_LINE_RE, AI_NAME_TOKEN), (_USER_NAME_LINE_RE, USER_NAME_TOKEN)):
        for match in pattern.finditer(text):
            value = match.group(1)
            if value != token and value != token + '。':
                raise SoulRejection('invalid_content', {'reason': 'name_line', 'file': file})


class SoulRejection(ValueError):
    """校验拒绝：code 是稳定错误码，detail 是补充信息（字典或 None）。"""

    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail

    def __str__(self):
        return self.code


def _default_names_provider(root):
    def provider():
        from src.brand.names import read_names
        return read_names(root)
    return provider


def paragraphs(text, version, metadata=None):
    result = []
    # Preserve every character in each nonblank block, including line endings.
    for match in re.finditer(r'\S[^\n]*(?:\n(?![ \t]*\r?\n)[^\n]*)*', text):
        start, end = match.span()
        content = text[start:end]
        target = dict(version=version, start=start, end=end, text_hash=durable.digest(content),
                      coordinate_system='unicode-char-v1')
        meta = (metadata or {}).get(f'{start}:{end}:{target["text_hash"]}', {})
        heading = next((line for line in content.splitlines() if re.match(r'^#{1,6}\s', line)), None)
        result.append(dict(target=target, heading=heading, content=content,
                           lineage=meta.get('lineage', 'unknown'),
                           added_refs=meta.get('added_refs', []), inherited_refs=meta.get('inherited_refs', [])))
    if not text:
        result.append(dict(target=dict(version=version, start=0, end=0,
                           text_hash=durable.digest(''), coordinate_system='unicode-char-v1'),
                           heading=None, content='', lineage='unknown', added_refs=[], inherited_refs=[]))
    return result


def _key(target):
    return f'{target["start"]}:{target["end"]}:{target["text_hash"]}'


_BLANK_SEP_RE = re.compile(r'\r?\n[ \t]*\r?\n')


def _widen_remove_span(body, start, end):
    """design B8：remove 额外吞掉一个相邻空行分隔符，使剩余段落之间仍恰好空一行
    （优先吞掉后面的分隔符；是最后一段时吞掉前面的，CRLF 正文同样处理）。段落
    正则本身不含分隔空行，所以这里按原文直接扫描 end 之后/start 之前的空白。"""
    after = _BLANK_SEP_RE.match(body, end)
    if after:
        return start, after.end()
    before = None
    for match in _BLANK_SEP_RE.finditer(body, 0, start):
        if match.end() == start:
            before = match
    if before:
        return before.start(), end
    return start, end


def _physical(root, name):
    try:
        return durable.read_bytes(root, 'soul/' + name).decode('utf-8'), 'readable'
    except FileNotFoundError:
        return '', 'missing'
    except (OSError, UnicodeError, durable.StateUnreadable):
        return '', 'unreadable'


def committed_view(root):
    """Optimistic read barrier over the entire multi-file committed revision."""
    for _ in range(8):
        ledger = durable.read_state(root, 'soul_versions')
        view = _committed_view(root, ledger)
        if ledger == durable.read_state(root, 'soul_versions'):
            return view
    raise durable.StateUnreadable('state_unreadable')


def _committed_view(root, ledger):
    """External changes remain unknown; reads never adopt them as history."""
    files = []
    states = {}
    operations = ledger.get('operations', {})
    pending = next((op for op in operations.values() if op['status'] == 'pending'), None)
    for name in FILES:
        body, state = _physical(root, name)
        meta = {}
        record = ledger.get('current', {}).get(name)
        if pending and name in pending['before_bodies']:
            body = pending['before_bodies'][name]
            version = pending['before_versions'][name]
            state = 'readable'
            meta = pending.get('before_metadata', {}).get(name, {})
        elif record and durable.digest(body) == record['content_hash'] and state != 'unreadable':
            version = record['version']
            meta = record.get('metadata', {})
        else:
            version = 'external-' + durable.identity([name, state, durable.digest(body),
                         record.get('version') if record else None])
        states[name.removesuffix('.md')] = {'state': state,
            'error': 'state_unreadable' if state == 'unreadable' else None}
        files.append(dict(key=name.removesuffix('.md'), path='data/soul/' + name, file=name,
                          content=body, content_hash=durable.digest(body), version=version,
                          mtime=None, paragraphs=paragraphs(body, version, meta)))
    return {'files': files, 'file_states': states}


def _valid_seq(value):
    """操作序号：正整数才算数；缺失（空账本没有计数器）或不合法（手改账本）一律视为没有序号。

    只认 ``type(value) is int``：bool 是 int 的子类，True 不能当序号 1；字符串、浮点数、
    列表、None、0 和负数同样不算。"""
    return value if type(value) is int and value >= 1 else None


def _next_seq(ledger):
    """给即将入账的操作分配序号（调用方已持有 soul_operations 锁）。

    取账本计数器 operation_seq 与各操作 seq 里见过的最大值再加 1，所以即使有操作后来
    被移出账本，序号也不会被重用；空账本两者都没有，从 1 起。
    """
    seen = [_valid_seq(ledger.get('operation_seq'))]
    seen += [_valid_seq(op.get('seq')) for op in ledger.get('operations', {}).values()]
    ledger['operation_seq'] = max((n for n in seen if n), default=0) + 1
    return ledger['operation_seq']


def _newest_first(operations):
    """已完成的操作，从新到旧。

    账本落盘时键按字母序排列，字典顺序不代表时间；每条操作首次入账时盖上序号 seq
    （从 pending 到 completed 不变），序号大者在前，序号相同按 request_id 定序。
    """
    done = [(key, op) for key, op in operations.items() if op['status'] == 'completed']
    done.sort(key=lambda entry: (entry[1]['seq'], entry[0]), reverse=True)
    return [op for _key, op in done]


class SoulOperations:
    def __init__(self, writer, *, root=None, names_provider=None):
        self.writer = writer
        self.root = Path(root if root is not None else writer.root)
        self._names_provider = names_provider or _default_names_provider(self.root)

    def view(self):
        from src.soul.render import SoulRenderer
        view = committed_view(self.root)
        renderer = SoulRenderer(self.root / 'soul', names_provider=self._names_provider)
        _text, report = renderer.render_with_report(view=view)
        names = self._names_provider()
        for file in view['files']:
            file['chars'] = len(file['content'])
            file['capacity'] = FILE_CAPACITY[file['file']]
        return {**view, 'names': dict(ai_name=names.ai_name, user_name=names.user_name,
                revision=names.revision, state=names.state),
                'render': {**report, 'observation': 'preview'},
                'last_injection': renderer.last_report(), 'status': {}}

    def status(self, request_id):
        operation = durable.read_state(self.root, 'soul_versions').get('operations', {}).get(request_id)
        return self._result(operation) if operation else None

    @staticmethod
    def _result(op):
        return {key: copy.deepcopy(op.get(key)) for key in (
            'request_id', 'status', 'before_versions', 'after_versions', 'error', 'retryable')}

    def _prepare(self, request, *, actor='refine', allowed_refs=()):
        # actor 只是 submit 记入账本与事件的审计标签；校验规则只有演化（refine）这一套。
        if not isinstance(request, dict):
            raise ValueError('invalid_content')
        rewrites = request.get('rewrites')
        expected = request.get('expected_versions')
        maximum = 8
        if not isinstance(rewrites, list) or not 1 <= len(rewrites) <= maximum or not isinstance(expected, dict):
            raise ValueError('invalid_content')
        names = self._names_provider()
        view = committed_view(self.root)
        files = {f['file']: f for f in view['files']}
        touched = {rw.get('file') for rw in rewrites if isinstance(rw, dict)}
        if not touched <= set(FILES) or not touched:
            raise ValueError('invalid_target')
        if set(expected) != touched:
            raise ValueError('invalid_target')
        for name in touched:
            if view['file_states'][name[:-3]]['state'] == 'unreadable':
                raise durable.StateUnreadable('state_unreadable')
            if expected[name] != files[name]['version']:
                return {'status': 'conflict', 'error': 'version_conflict'}
        edits = {name: [] for name in touched}
        metadata = {}
        normalized = []
        for rw in rewrites:
            if not isinstance(rw, dict) or rw.get('file') not in FILES:
                raise ValueError('invalid_target')
            name = rw['file']
            target = rw.get('target')
            candidates = files[name]['paragraphs']
            selected = next((p for p in candidates if p['target'] == target), None)
            if selected is None:
                raise ValueError('invalid_locator')
            action, text, reason = rw.get('action'), rw.get('new_text'), rw.get('reason')
            is_remove = action == 'remove'
            if action not in ('replace', 'append', 'remove'):
                raise ValueError('invalid_content')
            if action in ('replace', 'remove') and selected['heading'] is not None \
                    and selected['content'].strip() == selected['heading'].strip():
                raise SoulRejection('invalid_target', {'reason': 'heading_paragraph', 'file': name})
            content_limit = 2000
            if is_remove:
                if not isinstance(text, str) or text.strip() or len(text) > content_limit:
                    raise ValueError('invalid_content')
            elif not isinstance(text, str) or not text.strip() or len(text) > content_limit:
                raise ValueError('invalid_content')
            try:
                text.encode('utf-8', 'strict')
            except UnicodeError:
                raise ValueError('invalid_content') from None
            text = placeholders.to_placeholders(text, names)
            # design B7：改名只走设置，演化写面不允许写死一个具体名字；
            # to_placeholders 已经把“当前名字”原文换成占位符，这里只拦截换完
            # 之后仍不是占位符的值（写了一个新名字、或改名请求）。
            _check_name_lines(text, name)
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError('invalid_content')
            refs = rw.get('added_refs', [])
            inherited = rw.get('inherited_refs', [])
            if not isinstance(refs, list) or any(ref not in allowed_refs for ref in refs):
                raise ValueError('invalid_source')
            from src.storage.source_evidence import read_source
            for ref in refs:
                read_source(self.root, ref)
            if not isinstance(inherited, list):
                raise ValueError('invalid_source')
            inherited_unknown = False
            for ref in inherited:
                origin = ref.get('from', {}) if isinstance(ref, dict) else {}
                old = files.get(origin.get('file'), {})
                parent = next((p for p in old.get('paragraphs', []) if p['target'] == origin.get('target')), None)
                if parent is None:
                    raise ValueError('invalid_source')
                known = parent['added_refs'] + [r for group in parent['inherited_refs'] for r in group['source_refs']]
                if not isinstance(ref.get('source_refs'), list) or any(r not in known for r in ref['source_refs']):
                    raise ValueError('invalid_source')
                inherited_unknown |= parent['lineage'] != 'known'
            start, end = target['start'], target['end']
            if is_remove:
                # 多吞一个相邻空行分隔符，剩余段落之间仍恰好空一行（design B8）。
                start, end = _widen_remove_span(files[name]['content'], start, end)
            if any(not (end <= a or start >= b) or start == a for a, b, *_ in edits[name]):
                raise ValueError('invalid_locator')
            replacement = text if action in ('replace', 'remove') else selected['content'] + '\n\n' + text
            # 替换来源不明（mixed/unknown）的旧段落：新段落保留来源不明标记
            # （mixed = 有新来源，但旧内容来源无法追溯），不被静默当作来源已知。
            replace_unknown = action == 'replace' and selected['lineage'] != 'known'
            lineage = 'mixed' if (inherited_unknown or replace_unknown) else 'known'
            if not refs and not inherited:
                lineage = 'unknown'
            if action == 'append':
                # Append does not rewrite or relabel the existing anchor paragraph.
                start = end
                replacement = ('\n\n' if selected['content'] else '') + text
            edits[name].append((start, end, replacement, dict(lineage=lineage, added_refs=refs, inherited_refs=inherited)))
            normalized.append(dict(file=name, target=target, action=action, new_text=text, reason=reason,
                                   added_refs=refs, inherited_refs=inherited))
        after, diffs = {}, []
        for name in touched:
            body = files[name]['content']
            # Track unchanged blocks by exact shifted positions, not by equal text.
            ranges, shift = [], 0
            for start, end, replacement, meta in sorted(edits[name]):
                ranges.append((start + shift, start + shift + len(replacement), meta))
                shift += len(replacement) - (end - start)
            for start, end, replacement, _meta in sorted(edits[name], reverse=True):
                body = body[:start] + replacement + body[end:]
            after[name] = body
            if len(body) > FILE_CAPACITY[name] and len(body) > len(files[name]['content']):
                raise SoulRejection('capacity_exceeded', {'file': name, 'before_chars': len(files[name]['content']),
                    'after_chars': len(body), 'capacity': FILE_CAPACITY[name]})
            mapped = {}
            for p in paragraphs(body, ''):
                a, b = p['target']['start'], p['target']['end']
                changed = next((meta for start, end, meta in ranges if a >= start and b <= end), None)
                if changed is None:
                    for old in files[name]['paragraphs']:
                        oa, ob = old['target']['start'], old['target']['end']
                        if any(not (ob <= start or oa >= end) for start, end, *_ in edits[name]):
                            continue
                        delta = sum(len(text) - (end - start) for start, end, text, _ in edits[name] if end <= oa)
                        if a == oa + delta and b == ob + delta and p['content'] == old['content']:
                            changed = {k: old[k] for k in ('lineage', 'added_refs', 'inherited_refs')}
                            break
                if changed:
                    mapped[_key(p['target'])] = changed
            metadata[name] = mapped
            diffs.append({'file': name, 'diff': ''.join(difflib.unified_diff(
                files[name]['content'].splitlines(True), body.splitlines(True), fromfile=name, tofile=name))})
        normalized.sort(key=lambda rw: (rw['file'], rw['target']['start']))
        before = {name: files[name]['content'] for name in touched}
        fingerprint = durable.identity(dict(rewrites=normalized, expected_versions=expected,
                                             before=before, after=after))
        return dict(status='ready', preview_hash=fingerprint, diffs=diffs, error=None,
                    rewrites=normalized, before_bodies=before, after_bodies=after, metadata=metadata,
                    before_versions=dict(expected), before_metadata={name: {
                        _key(p['target']): {k: p[k] for k in ('lineage', 'added_refs', 'inherited_refs')}
                        for p in files[name]['paragraphs']} for name in touched})

    def preview(self, request, *, actor='refine', allowed_refs=()):
        result = self._prepare(request, actor=actor, allowed_refs=allowed_refs)
        if result['status'] != 'ready':
            return {**result, 'preview_hash': None, 'diffs': [], 'render': None}
        from src.soul.render import SoulRenderer
        renderer = SoulRenderer(self.root / 'soul', names_provider=self._names_provider)
        _text, report = renderer.render_with_report(overrides=result['after_bodies'])
        return {k: result[k] for k in ('status', 'preview_hash', 'diffs', 'error')} | {
            'render': {**report, 'observation': 'preview'}}

    async def submit(self, request, *, actor='refine', trigger='nightly', allowed_refs=()):
        request_id = request.get('request_id') if isinstance(request, dict) else None
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise ValueError('invalid_content')
        fingerprint = durable.identity([request, actor, trigger])
        async with durable.async_domain_lock(self.root, 'soul_operations'):
            ledger = durable.read_state(self.root, 'soul_versions')
            operations = ledger.setdefault('operations', {})
            if request_id in operations:
                op = operations[request_id]
                if op['fingerprint'] != fingerprint:
                    return {**self._result(op), 'status': 'conflict', 'error': 'request_id_reused', 'retryable': False}
                if op['status'] == 'pending':
                    await self._finish(ledger, op)
                return self._result(op)
            if any(op['status'] == 'pending' for op in operations.values()):
                return dict(request_id=request_id, status='conflict', error='version_conflict',
                            before_versions={}, after_versions={}, retryable=True)
            prepared = self._prepare(request, actor=actor, allowed_refs=allowed_refs)
            if prepared['status'] != 'ready':
                return dict(request_id=request_id, status='conflict', error=prepared['error'],
                            before_versions={}, after_versions={}, retryable=False)
            if prepared['preview_hash'] != request.get('preview_hash'):
                raise ValueError('preview_mismatch')
            op = {**prepared, 'request_id': request_id, 'fingerprint': fingerprint, 'actor': actor,
                  'trigger': trigger, 'status': 'pending', 'retryable': True,
                  'prompt_version': PROMPT_VERSION, 'intent_id': None,
                  # 入账时盖上的操作序号（从 pending 到 completed 不变）：落盘账本的键按
                  # request_id 排序，不保留先后，history() 的从新到旧顺序靠它。
                  'seq': _next_seq(ledger),
                  'after_versions': {name: 'soul-' + durable.identity([request_id, name, body])
                                     for name, body in prepared['after_bodies'].items()}}
            operations[request_id] = op
            durable.write_state(self.root, 'soul_versions', ledger)
            await self._finish(ledger, op)
            return self._result(op)

    async def _finish(self, ledger, op):
        request_id = op['request_id']
        # All targets are checked before any target is replaced.
        for name, before in op['before_bodies'].items():
            body, state = _physical(self.root, name)
            if state == 'unreadable' or body not in (before, op['after_bodies'][name]):
                op.update(error='external_change', retryable=False)
                durable.write_state(self.root, 'soul_versions', ledger)
                return  # remain pending: keep the complete old revision visible
        events = list(iter_events(self.root))
        intent = next((ev for ev in events if ev.type == 'soul_rewrite_intent'
                       and ev.payload.get('request_id') == request_id), None)
        if intent is None:
            intent = new_event('soul_rewrite_intent', None, rewrites=op['rewrites'],
                base_sha={n: durable.digest(t) for n, t in op['before_bodies'].items()},
                result_sha={n: durable.digest(t) for n, t in op['after_bodies'].items()},
                cursor_to=None, model='controlled', request_id=request_id,
                actor=op['actor'], trigger=op['trigger'], prompt_version=PROMPT_VERSION)
            await self.writer.append(intent)
        op['intent_id'] = intent.event_id
        durable.write_state(self.root, 'soul_versions', ledger)
        durable.stage('soul', 'intent_written', request_id=request_id)
        for name, body in op['after_bodies'].items():
            current, state = _physical(self.root, name)
            if state == 'unreadable' or current not in (op['before_bodies'][name], body):
                op.update(error='external_change', retryable=False)
                durable.write_state(self.root, 'soul_versions', ledger)
                return
            if current != body or state == 'missing':
                durable.write_bytes(self.root, 'soul/' + name, body.encode('utf-8'))
            durable.stage('soul', 'file_published', request_id=request_id)
            version = op['after_versions'][name]
            durable.write_bytes(self.root, 'soul_versions/' + version + '.txt', body.encode('utf-8'))
            before_version = op['before_versions'][name]
            durable.write_bytes(self.root, 'soul_versions/' + before_version + '.txt',
                                op['before_bodies'][name].encode('utf-8'))
            durable.stage('soul', 'version_published', request_id=request_id)
        done = {ev.payload.get('rewrite_index') for ev in events if ev.type == 'soul_rewritten'
                and ev.payload.get('intent_id') == intent.event_id}
        for index, rw in enumerate(op['rewrites']):
            if index not in done:
                await self.writer.append(new_event('soul_rewritten', None, file=rw['file'],
                    section='', change_summary=rw['reason'], model='controlled',
                    request_id=request_id, intent_id=intent.event_id, rewrite_index=index,
                    prompt_version=PROMPT_VERSION, before_version=op['before_versions'][rw['file']],
                    after_version=op['after_versions'][rw['file']], actor=op['actor'], trigger=op['trigger']))
        current = ledger.setdefault('current', {})
        for name, body in op['after_bodies'].items():
            current[name] = dict(version=op['after_versions'][name], content_hash=durable.digest(body),
                                 metadata=op['metadata'][name])
        op.update(status='completed', error=None, retryable=False)
        durable.write_state(self.root, 'soul_versions', ledger)
        durable.stage('soul', 'completed', request_id=request_id)

    async def recover(self):
        async with durable.async_domain_lock(self.root, 'soul_operations'):
            ledger = durable.read_state(self.root, 'soul_versions')
            for op in ledger.get('operations', {}).values():
                if op['status'] == 'pending':
                    await self._finish(ledger, op)

    def history(self, *, file=None, limit=20, cursor=None):
        if file is not None and file not in FILES:
            raise ValueError('invalid_target')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid_content')
        # 整个调用只读、解析一次账本（账本随操作数增长：150 条约 4.4 MB）；条目只为请求的
        # 这一页构造——每条要按版本取一份正文，不能为翻页前后的几百条都做。
        ledger = durable.read_state(self.root, 'soul_versions')
        entries = [(op, name, version)
                   for op in _newest_first(ledger.get('operations', {}))
                   for name, version in op['after_versions'].items()
                   if file is None or file == name]
        start = 0
        if cursor:
            positions = [i for i, (_op, _name, version) in enumerate(entries)
                         if durable.identity(version) == cursor]
            if not positions:
                raise ValueError('invalid_cursor')
            start = positions[0] + 1
        page = [self._history_item(ledger, op, name, version)
                for op, name, version in entries[start:start + limit]]
        return {'items': page, 'next_cursor': durable.identity(page[-1]['version']) if page and start + limit < len(entries) else None}

    def _history_item(self, ledger, op, name, version):
        detail = self._version_detail(ledger, version)
        return dict(version=version, file=name, request_id=op['request_id'], intent_id=op['intent_id'],
            actor=op['actor'], trigger=op['trigger'], reason=[rw['reason'] for rw in op['rewrites'] if rw['file'] == name],
            prompt_version=op['prompt_version'], before_version=op['before_versions'][name], after_version=version,
            source_refs=[ref for meta in op['metadata'][name].values() for ref in meta.get('added_refs', [])],
            body_state=detail['body_state'], diff=detail['diff'])

    def history_version(self, version):
        return self._version_detail(durable.read_state(self.root, 'soul_versions'), version)

    def _version_detail(self, ledger, version):
        """在已读出的账本里按版本取详情（正文快照文件另读）；账本由调用方读一次、多次复用。"""
        for op in ledger.get('operations', {}).values():
            for name, candidate in op['after_versions'].items():
                if version == candidate and op['status'] == 'completed':
                    restrictions = ledger.get('restricted_versions', [])
                    state, body = 'available', None
                    if version in restrictions or op['before_versions'][name] in restrictions:
                        state = 'restricted'
                    else:
                        try:
                            body = durable.read_bytes(self.root, 'soul_versions/' + version + '.txt').decode('utf-8')
                        except (OSError, UnicodeError):
                            state = 'unavailable'
                    return dict(version=version, file=name, body_state=state, content=body,
                                diff=next((d['diff'] for d in op['diffs'] if d['file'] == name), None) if state == 'available' else None,
                                request_id=op['request_id'], actor=op['actor'], trigger=op['trigger'])
        return None
