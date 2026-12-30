"""storage/diary_source.py ——日记来源账本与版本快照原语（外部只读输入 + diary_versions 账本）。

日记目录是外部只读输入；每篇日记按原文摘要（source_version）在 diary_versions 账本里登记
来源、原文快照，以及各消费方（目前只有 soul）的领取/提交/搁置状态。账本读写经
storage.governance（域锁 + 原子落盘）。

- list_diary_sources：列出日记目录里的 .md 来源（含账本里已登记但源文件缺失的）及其消费状态；
  needs_consumer 判断某消费方是否还有待处理工作；
- claim_diary：先把当前原文存成快照，再领取一次稳定的 transition（调用方持有自己的消费锁）；
  save_diary_transition / park_diary_transition 提交或搁置它（*_async 版本在账本锁争用时
  等待重试）；
- read_diary_snapshot / list_diary_assets：读取快照原文与快照清单；
- diary_snapshot_evidence：按快照原文给出来源区间与标题区间，供提炼引用证据；含非法 UTF-8 的
  整行与 frontmatter 不进来源区间。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from pathlib import Path

from src.storage import governance as durable


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('invalid_source_version')
    return value


def _snapshot_path(source_path, source_version):
    durable.relative_parts(source_path)
    return f'diary_versions/{durable.digest(source_path)}/{_version(source_version)}.bin'


def read_diary_snapshot(root, *, source_path, source_version, ledger=None):
    relative = _snapshot_path(source_path, source_version)
    result = dict(state='missing', source_path=source_path, source_version=source_version,
                  raw_bytes=None, byte_length=None, error=None)
    state = ledger if ledger is not None else durable.read_state(root, 'diary_versions')
    asset = state.get('assets', {}).get(relative, {})
    if asset.get('state') == 'restricted':
        return {**result, 'state': 'restricted', 'error': 'restricted_source'}
    try:
        raw = durable.read_bytes(root, relative)
    except FileNotFoundError:
        return result
    except (OSError, durable.StateUnreadable):
        return {**result, 'state': 'corrupt', 'error': 'unsafe_asset'}
    if durable.digest(raw) != source_version:
        return {**result, 'state': 'corrupt', 'error': 'hash_mismatch'}
    return {**result, 'state': 'available', 'raw_bytes': raw, 'byte_length': len(raw)}


def list_diary_assets(root, *, source_path=None, source_version=None):
    if source_path is not None:
        durable.relative_parts(source_path)
    if source_version is not None:
        _version(source_version)
    state = durable.read_state(root, 'diary_versions')
    items = []
    for relative, asset in state.get('assets', {}).items():
        if source_path is not None and source_path != asset['source_path']:
            continue
        if source_version is not None and source_version != asset['source_version']:
            continue
        read = read_diary_snapshot(root, source_path=asset['source_path'],
                                   source_version=asset['source_version'], ledger=state)
        items.append({**asset, 'relative_path': relative, 'state': read['state']})
    return {'items': items}


def _consumer_default():
    return dict(committed_transition_id=None, committed_source_version=None,
                pending_transition_id=None, status='pending', outcome=None)


def list_diary_sources(diary_dir, *, root):
    import os
    from datetime import date
    diary_dir = Path(diary_dir)
    ledger = durable.read_state(root, 'diary_versions')
    known = ledger.get('sources', {})
    paths, errors = set(known), []
    def walk_error(_error):
        errors.append({'source_path': None, 'code': 'unreadable'})
    # os.walk never follows directory links; descriptor reads reject replacement races.
    for base, dirs, files in os.walk(diary_dir, followlinks=False, onerror=walk_error):
        for name in list(dirs):
            path = Path(base) / name
            if path.is_symlink():
                dirs.remove(name)
                errors.append({'source_path': path.relative_to(diary_dir).as_posix(), 'code': 'unsafe'})
        for name in files:
            if name.endswith('.md'):
                paths.add((Path(base) / name).relative_to(diary_dir).as_posix())
    sources = []
    for path in paths:
        record = known.get(path, {})
        version, read_state, snapshot_state = None, 'readable', 'not_captured'
        try:
            durable.relative_parts(path)
            raw = durable.read_bytes(diary_dir, path)
            version = durable.digest(raw)
            read = read_diary_snapshot(
                root, source_path=path, source_version=version, ledger=ledger)
            snapshot_state = read['state'] if read['state'] != 'missing' else 'not_captured'
        except FileNotFoundError:
            read_state = 'missing'
        except (ValueError, durable.StateUnreadable):
            read_state = 'unsafe'
        except OSError as exc:
            import errno
            read_state = 'unsafe' if exc.errno in (errno.ELOOP, errno.ENOTDIR) else 'unreadable'
        if read_state != 'readable':
            errors.append({'source_path': path, 'code': read_state})
        stem = Path(path).stem
        sort_date = None
        try:
            if re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?', stem):
                sort_date = date.fromisoformat(stem + '-01' if len(stem) == 7 else stem).isoformat()
        except ValueError:
            pass
        consumers = {name: {**_consumer_default(), **record.get(name, {})}
                     for name in ('soul',)}
        sources.append(dict(source_path=path, source_version=version, read_state=read_state,
                            sort_date=sort_date, snapshot_state=snapshot_state, consumers=consumers))
    sources.sort(key=lambda item: (item['sort_date'] is None, item['sort_date'] or '', item['source_path']))
    return {'sources': sources, 'errors': errors}


def needs_consumer(source: dict, consumer: str) -> bool:
    """该消费方是否还有待处理工作：pending 过渡、未提交的新版本，或搁置版本已变化。

    搁置（parked）版本与当前版本相同时视为「暂不需要」——连续失败 3 次后的同一版本
    不会被反复领取；日记内容一旦变化（source_version 变化），搁置自动解除，照常重领。
    """
    state = (source.get('consumers') or {}).get(consumer) or {}
    if state.get('pending_transition_id'):
        return True
    if state.get('committed_source_version') == source.get('source_version'):
        return False
    parked = state.get('parked_source_version')
    if parked is not None and parked == source.get('source_version'):
        return False
    return True


def claim_diary(root, diary_dir, source_path, consumer):
    """Capture first, then claim a stable transition. Caller holds its consumer lock."""
    if consumer not in ('soul',):
        raise ValueError('invalid_consumer')
    with durable.domain_lock(root, 'diary_versions'):
        ledger = durable.read_state(root, 'diary_versions')
        record = ledger.setdefault('sources', {}).setdefault(source_path, {})
        state = record.setdefault(consumer, _consumer_default())
        pending = state.get('pending_transition_id')
        if pending:
            return ledger['transitions'][pending]
        raw = durable.read_bytes(diary_dir, source_path)
        version = durable.digest(raw)
        if state['committed_source_version'] == version:
            return None
        relative = _snapshot_path(source_path, version)
        asset = ledger.setdefault('assets', {}).get(relative)
        if asset and asset.get('state') == 'restricted':
            raise durable.StateUnreadable('restricted_source')
        durable.write_bytes(root, relative, raw)
        if durable.digest(durable.read_bytes(root, relative)) != version:
            raise durable.StateUnreadable('snapshot_corrupt')
        ledger['assets'][relative] = dict(asset_id=durable.digest(relative), kind='diary_snapshot',
            source_path=source_path, source_version=version, sha256=version,
            byte_length=len(raw), state='available', references=[])
        durable.write_state(root, 'diary_versions', ledger)
        durable.stage('diary', 'snapshot_published')
        transition_id = durable.identity([consumer, source_path, state['committed_transition_id'], version])
        transition = dict(transition_id=transition_id, source_path=source_path,
                          source_version=version, previous_version=state['committed_source_version'],
                          previous_transition_id=state['committed_transition_id'], consumer=consumer,
                          status='running', outcome=None)
        ledger.setdefault('transitions', {})[transition_id] = transition
        state.update(pending_transition_id=transition_id, status='running', outcome=None)
        durable.write_state(root, 'diary_versions', ledger)
        durable.stage('diary', 'transition_claimed', transition_id=transition_id)
        return transition


async def claim_diary_async(root, diary_dir, source_path, consumer):
    """异步领取：多个领取方并行时（如时钟与手动档），账本 flock 争用改等待重试。

    claim 的临界区是同步短事务；在同一事件循环里不能用阻塞 sleep 等锁
    （持锁方无法被调度释放），因此按 async_domain_lock 同款轮询让出控制权。
    """
    while True:
        try:
            return claim_diary(root, diary_dir, source_path, consumer)
        except BlockingIOError:
            await asyncio.sleep(0.05)


def save_diary_transition(root, transition, *, committed=False):
    with durable.domain_lock(root, 'diary_versions'):
        ledger = durable.read_state(root, 'diary_versions')
        key = transition['transition_id']
        current = ledger['sources'][transition['source_path']][transition['consumer']]
        if current['pending_transition_id'] != key:
            if committed and current['committed_transition_id'] == key:
                return
            raise ValueError('version_conflict')
        ledger['transitions'][key] = transition
        current.update(status=transition['status'], outcome=transition.get('outcome'))
        if committed:
            check = read_diary_snapshot(root, source_path=transition['source_path'],
                                        source_version=transition['source_version'])
            if check['state'] != 'available':
                raise durable.StateUnreadable('source_unavailable')
            current.update(committed_transition_id=key, committed_source_version=transition['source_version'],
                           pending_transition_id=None, status='committed')
            current.pop('parked_source_version', None)
            current.pop('parked_error', None)
            current.pop('parked_at', None)
            current.pop('parked_rules_revision', None)
        durable.write_state(root, 'diary_versions', ledger)
    if committed:
        durable.stage('diary', 'consumer_committed', transition_id=key)


async def save_diary_transition_async(root, transition, *, committed=False):
    """异步落账（口径同 claim_diary_async：并行管道争用账本锁时等待重试）。"""
    while True:
        try:
            return save_diary_transition(root, transition, committed=committed)
        except BlockingIOError:
            await asyncio.sleep(0.05)


def park_diary_transition(root, transition, *, error, rules_revision=None):
    """同一单元连续失败达到上限：把这篇日记的当前版本搁置（不是提交）。

    清空 pending_transition_id、记录 parked_source_version = 本次失败的版本，状态记
    'parked'、error 留痕；needs_consumer 对相同版本返回 False（不再被领取），版本一变
    （日记内容改了）视图里的 source_version 跟着变，needs_consumer 自动重新放行
    （即“再臂”，不需要额外的解除动作）。原文仍在原文库/快照里，只是本消费者暂不再处理。
    ``rules_revision`` 给出时记下搁置时的规则修订号，供规则升级后自动解除旧搁置。
    """
    with durable.domain_lock(root, 'diary_versions'):
        ledger = durable.read_state(root, 'diary_versions')
        key = transition['transition_id']
        current = ledger['sources'][transition['source_path']][transition['consumer']]
        if current['pending_transition_id'] != key:
            raise ValueError('version_conflict')
        transition.update(status='parked', outcome='parked', error=error)
        ledger['transitions'][key] = transition
        current.update(status='parked', outcome='parked', pending_transition_id=None,
                       parked_source_version=transition['source_version'],
                       parked_error=error,
                       parked_at=datetime.now(timezone.utc).isoformat())
        if rules_revision is not None:
            current['parked_rules_revision'] = int(rules_revision)
        durable.write_state(root, 'diary_versions', ledger)
    durable.stage('diary', 'consumer_parked', transition_id=key)


async def park_diary_transition_async(root, transition, *, error, rules_revision=None):
    """异步落账（口径同 save_diary_transition_async）。"""
    while True:
        try:
            return park_diary_transition(
                root, transition, error=error, rules_revision=rules_revision)
        except BlockingIOError:
            await asyncio.sleep(0.05)


def _parked_error(ledger: dict, source_path: str, state: dict, consumer: str) -> str | None:
    """取搁置原因：新账本直接读 consumer 的 parked_error；旧账本回查最后一次搁置过渡。"""
    error = state.get('parked_error')
    if isinstance(error, str) and error:
        return error
    version = state.get('parked_source_version')
    for transition in ledger.get('transitions', {}).values():
        if not isinstance(transition, dict):
            continue
        if (transition.get('source_path') == source_path
                and transition.get('consumer') == consumer
                and transition.get('source_version') == version
                and transition.get('status') == 'parked'):
            code = transition.get('last_error') or transition.get('error')
            if isinstance(code, str) and code:
                return code
    return None


def _parse_parked_at(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _parked_revision_outdated(state: dict, rules_revision) -> bool:
    """搁置时记录的规则修订号是否早于当前修订号（旧账本没有该字段按更早处理）。"""
    if rules_revision is None:
        return False
    stored = state.get('parked_rules_revision')
    if isinstance(stored, bool) or not isinstance(stored, int):
        return True
    return stored < int(rules_revision)


def auto_rearm_parked(root, *, error_codes, cooldown_seconds: float,
                      now: datetime | None = None, consumer: str = 'soul',
                      rules_revision=None) -> list[str]:
    """把搁置的日记重新放行（解除搁置，等下一轮重新领取）。

    ``error_codes`` = 允许自动重试的搁置原因（模型配置/服务暂时性问题）；
    确定性内容失败（如 plan_rejected）不在其中，保持搁置直到日记内容变化。
    同一篇再次搁置后有 ``cooldown_seconds`` 冷却，避免每轮重复失败烧调用；
    旧账本（没有 parked_at / parked_error）按可立即重试处理一次。
    另：``rules_revision`` 给出当前规则修订号时，搁置时记录着更早修订号（或旧账本
    没有修订号）的搁置也解除一次，让按已修复的流程规则重新评估（确定性内容失败
    同样适用）；按当前修订号重新搁置后不会再次因修订号被解除。
    """
    allowed = {str(code) for code in (error_codes or ()) if str(code)}
    if not allowed and rules_revision is None:
        return []
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    with durable.domain_lock(root, 'diary_versions'):
        ledger = durable.read_state(root, 'diary_versions')
        rearmed: list[str] = []
        for source_path, record in (ledger.get('sources') or {}).items():
            if not isinstance(record, dict):
                continue
            state = record.get(consumer)
            if not isinstance(state, dict) or not state.get('parked_source_version'):
                continue
            if not _parked_revision_outdated(state, rules_revision):
                error = _parked_error(ledger, str(source_path), state, consumer)
                if error not in allowed:
                    continue
                parked_at = _parse_parked_at(state.get('parked_at'))
                if parked_at is not None:
                    elapsed = (moment - parked_at).total_seconds()
                    if elapsed < max(0.0, float(cooldown_seconds)):
                        continue
            state.pop('parked_source_version', None)
            state.pop('parked_error', None)
            state.pop('parked_at', None)
            state.pop('parked_rules_revision', None)
            state.update(status='pending', outcome=None)
            rearmed.append(str(source_path))
        if rearmed:
            durable.write_state(root, 'diary_versions', ledger)
    return rearmed


async def auto_rearm_parked_async(root, *, error_codes, cooldown_seconds: float,
                                  now: datetime | None = None,
                                  consumer: str = 'soul',
                                  rules_revision=None) -> list[str]:
    """异步面：账本锁争用时等待重试（口径同 claim_diary_async）。"""
    while True:
        try:
            return auto_rearm_parked(
                root, error_codes=error_codes, cooldown_seconds=cooldown_seconds,
                now=now, consumer=consumer, rules_revision=rules_revision)
        except BlockingIOError:
            await asyncio.sleep(0.05)


def diary_snapshot_evidence(raw, *, source_path, source_version):
    """Exact raw coordinates, excluding whole invalid LF lines and frontmatter."""
    original = raw.decode('utf-8', 'surrogateescape')
    spans, offset = [], 0
    frontmatter = original.startswith('---\n') or original.startswith('---\r\n')
    for index, match in enumerate(re.finditer(r'[^\n]*\n|[^\n]+$', original)):
        line = match.group()
        end = offset + len(line)
        if frontmatter:
            if index and line.strip() in ('---', '...'):
                frontmatter = False
        elif not any(0xDC80 <= ord(char) <= 0xDCFF for char in line):
            if spans and spans[-1]['source_end'] == offset:
                spans[-1]['text'] += line
                spans[-1]['source_end'] = end
            else:
                spans.append(dict(text=line, source_start=offset, source_end=end))
        offset = end
    return {'source_path': source_path, 'source_version': source_version,
            'coordinate_system': 'utf8-surrogateescape-char-v1',
            'source_spans': spans, 'heading_spans': _heading_spans(original)}

# 索引 ATX 标题（包括空标题边界）；只保留证据，不在读取层推断日期。
_HEADING_PATTERN = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t\r\n]|$)")
_FENCE_PATTERN = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _heading_spans(original: str) -> list[dict]:
    """同快照标题/不可信边界，含已消费部分，供重启与硬切续段恢复上下文。

    围栏中的 ATX 行不是标题；围栏状态从完整快照恢复，不从增量/好行拼接猜测。
    坏 LF 行不能救回任何前缀；可能损坏围栏边界时阻断标题证据至 EOF，不能把
    后续代码示例提升为标题。其余坏行含 # 时沿用不可信标题边界的保守口径。
    好行的新标题（包括无日期标题）都替换旧标题，不跨新分节寻找更早日期。
    """
    headings = []
    fence = None  # (字符, 开启长度)；未关闭围栏延续到 EOF
    uncertain_fence = False
    offset = 0
    for match in re.finditer(r"[^\n]*\n|[^\n]+$", original):
        line = match.group()
        if any(0xDC80 <= ord(char) <= 0xDCFF for char in line):
            if "`" in line or "~" in line:
                uncertain_fence = True
            if uncertain_fence or (fence is None and "#" in line):
                headings.append({"source_start": offset, "source_end": offset + len(line),
                                 "text": None})
        elif not uncertain_fence:
            local = offset
            # Markdown 行只按 CR/LF 分割；VT、Unicode 行分隔符等仍是行内字符。
            for part_match in re.finditer(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", line):
                part = part_match.group()
                boundary = _FENCE_PATTERN.fullmatch(part.removesuffix("\n").removesuffix("\r"))
                if fence is not None:
                    if boundary:
                        run, suffix = boundary.groups()
                        if (run[0] == fence[0] and len(run) >= fence[1]
                                and not suffix.strip(" \t")):
                            fence = None
                elif boundary and (boundary[1][0] == "~" or "`" not in boundary[2]):
                    fence = (boundary[1][0], len(boundary[1]))
                elif _HEADING_PATTERN.match(part):
                    headings.append({"source_start": local, "source_end": local + len(part),
                                     "text": part})
                local += len(part)
        offset += len(line)
    return headings
